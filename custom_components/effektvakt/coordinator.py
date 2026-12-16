"""Drives the guard: measure, compute the limit, let PeakGuard decide."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    CONF_INTERVAL,
    CONF_MARGIN,
    CONF_MIN_SHED,
    CONF_POWER_SOURCE,
    CONF_RESTORE_MARGIN,
    CONF_SETTLE,
    CONF_SMOOTHING,
    CONF_STEP,
    DEFAULT_INTERVAL,
    DEFAULT_MARGIN,
    DEFAULT_MIN_SHED,
    DEFAULT_RESTORE_MARGIN,
    DEFAULT_SETTLE,
    DEFAULT_SMOOTHING,
)
from .ha_adapter import HomeAssistantAdapter
from .metering import (
    MIN_LIMIT,
    STEP_AUTO,
    HourlyEnergy,
    MonthlyPeaks,
    OvershootLearner,
    PowerSmoother,
    floor_from_counted_days,
    headroom_for_today,
    resolve_ceiling,
    resolve_limit,
)
from .peak_guard import PeakGuard
from .resolver import SetpointResolver
from .writer import SetpointWriter

_LOGGER = logging.getLogger(__name__)

# The guard reads its inputs off the state machine rather than being handed
# values directly. That is what let the logic move over from AppDaemon
# untouched, tests and all. Entities register their real id once created —
# see bind(): HA appends a suffix when an id is taken, and the YAML package
# still owns some of these names during migration.


class EffektvaktCoordinator:
    """One tick: read power, update meters, run the guard."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.adapter = HomeAssistantAdapter(hass)

        options = entry.options
        self.power_source: str | None = options.get(CONF_POWER_SOURCE)
        self.step: str = options.get(CONF_STEP, STEP_AUTO)
        self.margin: float = float(options.get(CONF_MARGIN, DEFAULT_MARGIN))
        self.interval: int = int(options.get(CONF_INTERVAL, DEFAULT_INTERVAL))

        self.smoother = PowerSmoother(
            float(options.get(CONF_SMOOTHING, DEFAULT_SMOOTHING))
        )
        self.energy = HourlyEnergy()
        # Det nettleias effektledd faktisk prises ut fra.
        self.tariff_peaks = MonthlyPeaks()

        # Én skriver til klimaentitetene, uansett hvor mange lag som vil noe.
        # Effektvakta er foreløpig det eneste laget; prisstyring kan meldes
        # inn her senere uten at noen av dem trenger å vite om den andre.
        self.resolver = SetpointResolver()
        self.writer = SetpointWriter(self.adapter)

        self.guard = PeakGuard(
            self.adapter,
            {
                # Placeholders; the entities bind their real ids on creation.
                "power_entity": "",
                "hour_energy_entity": "",
                "limit_entity": "",
                "enabled_entity": "",
                "ladder_entity": "",
                "restore_margin_kwh": float(
                    options.get(CONF_RESTORE_MARGIN, DEFAULT_RESTORE_MARGIN)
                ),
                "min_shed_seconds": float(options.get(CONF_MIN_SHED, DEFAULT_MIN_SHED)),
                "settle_seconds": float(options.get(CONF_SETTLE, DEFAULT_SETTLE)),
                "stages": [],
            },
            self.resolver,
        )

        # Regnes ut med én gang, ikke først ved neste tick. Entitetene lages
        # før løkka starter, og en grense på 0 gjør at alt ser ut til å ligge
        # over den — varselsensoren slo ut på ingenting ved hver omstart.
        self.limit: float = resolve_limit(
            self.step, self.margin, dt_util.as_local(dt_util.utcnow())
        )
        self.limit_reason: str = "trinn"
        # Måler hva vakten ikke rekker å stoppe. Brukerens sikkerhetsmargin
        # er en preferanse; dette er en egenskap ved anlegget.
        self.learner = OvershootLearner()
        self.reaction_allowance: float = 0.0
        self._hour_tested_at: float | None = None
        self._hour: tuple | None = None

        # Høyeste AVSLUTTEDE time i dag. Den løpende holdes utenfor: tar man
        # den med, løfter timen sin egen grense mens den vokser, og grensen
        # slutter å være en grense.
        self.today_peak: float = 0.0
        self._peak_day: str | None = None
        self.smoothed_watts: float = 0.0
        self._listeners: list[Any] = []
        self._unsub = None

    # -- lifecycle -----------------------------------------------------

    @callback
    def async_start(self) -> None:
        self._unsub = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=self.interval)
        )
        # async_track_time_interval venter et helt intervall før første kall.
        # Uten dette står entitetene på startverdier i opptil 20 sekunder
        # etter hver omstart.
        self._async_tick()

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def refresh(self) -> None:
        """Kjør en tick nå. Brukes når trinn eller margin endres fra UI-et,
        så grensen ikke henger etter til neste intervall."""
        self._async_tick()

    @callback
    def bind(self, role: str, entity_id: str) -> None:
        """An entity announcing which id it actually got."""
        self.guard.bind_entities(**{role: entity_id})

    def add_listener(self, notify) -> Any:
        self._listeners.append(notify)

        def remove() -> None:
            if notify in self._listeners:
                self._listeners.remove(notify)

        return remove

    # -- the tick ------------------------------------------------------

    @callback
    def _async_tick(self, now: datetime | None = None) -> None:
        now = dt_util.as_local(now or dt_util.utcnow())
        try:
            self._measure(now)
            # Entities publish first, so the guard reads this tick's numbers
            # off the state machine rather than the previous tick's.
            for notify in self._listeners:
                notify()
            self.guard.update(now)
            # Vakten har meldt inn eller sluppet ønsker. Nå settes resultatet.
            self.writer.apply(self.guard.resolve_targets())
        except Exception:  # noqa: BLE001 - a bad tick must not kill the timer
            _LOGGER.exception("Effektvakt: feil i kontrolløkka")

    def _measure(self, now: datetime) -> None:
        self.limit, self.limit_reason = self._resolve_limit(now)

        watts = self._read_power()
        if watts is None:
            # No reading: hold the last smoothed value rather than counting
            # the gap as zero consumption.
            return

        self.smoother.add(now, watts)
        self.smoothed_watts = self.smoother.mean()

        hour = (now.date(), now.hour)
        self.energy.update(now, watts)
        if self._hour is not None and hour != self._hour:
            self._learn_from_completed_hour()
        self._hour = hour

        self._track_today_peak(now)
        self.tariff_peaks.update(now, self.energy.value)
        self._note_if_tested()

    def _note_if_tested(self) -> None:
        """Merk timen som prøvet første gang prognosen bryter grensen.

        Grensen som gjaldt i det øyeblikket er den vakten forsøkte å holde,
        og det er den overskytelsen måles mot.
        """
        if self.limit <= 0 or self._hour_tested_at is not None:
            return
        if self.projected > self.limit:
            self._hour_tested_at = self.limit

    def _learn_from_completed_hour(self) -> None:
        """Lær av timen som nettopp gikk, men bare hvis vakten ble prøvet."""
        if self._hour_tested_at is None or self.energy.last_completed is None:
            return
        self.learner.record(self._hour_tested_at, self.energy.last_completed)
        self._hour_tested_at = None

    def _track_today_peak(self, now: datetime) -> None:
        day = now.date().isoformat()
        if self._peak_day != day:
            self._peak_day = day
            self.today_peak = 0.0
        if self.energy.last_completed is not None:
            self.today_peak = max(self.today_peak, self.energy.last_completed)


    def _resolve_limit(self, now: datetime) -> tuple[float, str]:
        """Grensen vakten styrer mot, og hva som bestemte den.

        Fire hensyn, i tur:

        1. **Trinnet** — nettleias tak, minus det brukeren har bedt om i
           sikkerhetsmargin og det vakten har lært at den ikke rekker å stoppe.
        2. **Effektleddet** — hvor høyt dagens topp kan gå før snittet av de
           tre høyeste passerer trinnet. Strammer når måneden er tung.
        3. **Gratissonen** — under tredje tellende døgn endrer dagen ingenting
           uansett. Å styre lavere gir fra seg komfort uten å kjøpe noe.
        4. **Dagens topp** — er den allerede satt, er resten av døgnet gratis
           opp til den.
        """
        ceiling = resolve_ceiling(self.step, now)
        self.reaction_allowance = self.learner.allowance
        total = self.margin + self.reaction_allowance

        step_limit = max(ceiling - total, 0.5)

        today = now.date().isoformat()
        others = [
            peak.kwh
            for day, peak in self.tariff_peaks.as_peaks().items()
            if day != today
        ]

        cap = headroom_for_today(ceiling, others)
        if cap is None:
            limit, reason = step_limit, "trinn"
        else:
            tariff_limit = max(cap - total, MIN_LIMIT)
            limit, reason = (
                (tariff_limit, "effektledd")
                if tariff_limit < step_limit
                else (step_limit, "trinn")
            )

        # Gratissonen. Reaksjonspåslaget trekkes fra også her: treffer vi
        # tredjeplassen på nesen og sluker litt til, er den ikke gratis lenger.
        # Brukerens margin hører derimot ikke hjemme her — under grensen
        # finnes det ingen konsekvens å beskytte seg mot.
        displaced = floor_from_counted_days(others)
        if displaced is not None:
            floor = min(max(displaced - self.reaction_allowance, 0.0), ceiling)
            if floor > limit:
                limit, reason = floor, "gratissone"

        if self.today_peak > limit:
            return self.today_peak, "dagens topp"
        return limit, reason

    def _read_power(self) -> float | None:
        if not self.power_source:
            return None
        state = self.hass.states.get(self.power_source)
        if state is None or state.state in ("unknown", "unavailable", None):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    # -- derived values the entities publish ---------------------------

    @property
    def energy_this_hour(self) -> float:
        return round(self.energy.value, 3)

    @property
    def hours_remaining(self) -> float:
        return self.guard.hours_remaining(dt_util.as_local(dt_util.utcnow()))

    @property
    def projected(self) -> float:
        return round(self.energy.value + (self.smoothed_watts / 1000.0) * self.hours_remaining, 2)

    @property
    def available_watts(self) -> float:
        headroom = self.limit - self.energy.value
        return round(max(headroom / max(self.hours_remaining, 1 / 60), 0.0) * 1000, 0)

    @property
    def over_limit(self) -> bool:
        """Sant når timen ligger an til å bryte grensen.

        Uten en gyldig grense felles ingen dom. Å melde «problem» fordi vi
        ennå ikke vet hva grensen er, er verre enn å tie.
        """
        if self.limit <= 0:
            return False
        return self.projected > self.limit
