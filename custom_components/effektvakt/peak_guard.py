"""Effektvakt — keeps the hourly grid peak below the capacity tariff step.

Norwegian grid tariffs (nettleie) bill a monthly capacity component based on
the highest hourly consumption (kWh/h) recorded during the month. The steps
are "up to 5 kWh" and "up to 10 kWh" — a single hour above 5 kWh moves the
whole month into the more expensive step.

The guard projects where the running clock hour will land:

    projected = energy_used_this_hour + current_power_kw * hours_remaining

and sheds loads in priority order while the projection is above the limit,
restoring them as soon as there is room again. Shedding happens one stage per
tick so the effect of each cut is measured before the next one is made.

Stage power is read from a live power sensor when the load has one; otherwise
the configured estimate is used. A measured value is remembered while the load
runs, so the guard knows what restoring it would actually cost.

The ladder can come from two places. When `ladder_entity` points at the
effektvakt integration's sensor, the stages are read from its attributes on
every tick, so edits made in the UI take effect without restarting AppDaemon.
When that entity is missing or unavailable the stages configured in apps.yaml
are used unchanged — so the guard keeps working if the integration is not
installed, fails to load, or is removed.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .candidacy import (
    ACTION_FLOOR,
    ACTION_OFF,
    ACTION_REDUCE,
    Candidacy,
    CandidateRegister,
    LoadObservation,
)
from .resolver import MODE_OFF

if TYPE_CHECKING:
    from .ha_adapter import HomeAssistantAdapter
    from .resolver import Resolution, SetpointResolver

log = logging.getLogger(__name__)

SWITCH = "switch"
CLIMATE = "climate"

# Navnet vakten melder ønskene sine inn under i resolveren.
LAYER = "effektvakt"

# Never project with less than this much of the hour left — avoids a division
# blowing up into an absurd "available power" in the final seconds.
MIN_REMAINING_SECONDS = 30


@dataclass
class ShedStage:
    """One step in the shedding ladder, shed as a unit."""

    name: str
    kind: str
    entities: list[str]
    power_kw: float = 1.0
    power_entities: list[str] = field(default_factory=list)
    reduce_degrees: float | str = 3.0
    min_temp: float = 10.0
    setpoints: dict[str, str] = field(default_factory=dict)

    # Hvor romtemperaturen leses, når klimaentitetens egen måling ikke er
    # rommet. `climate.vk_bad` er tilfellet: termostaten står i gangen og
    # melder gangluft, mens badet måles av en BLE-sensor. Uten dette feltet
    # ville gulvvernet beskyttet feil rom. Tom betyr «bruk entitetens egen
    # current_temperature», som er riktig for de åtte andre.
    temp_entity: str | None = None
    # Settpunktet eies av en annen regulator. Se LoadObservation.
    external_setpoint: bool = False

    # Prioritet fra trappa. Rekkefølgen i lista koder den også, men
    # kandidatregisteret trenger tallet for å regne kuttekostnad.
    priority: int = 50
    # Grader per time rommet faller når varmen står av. Styrer hvor lenge
    # lasten tåler å være nede, og dermed hvor tidlig den velges.
    cooling_rate_c_per_h: float = 1.0
    # Måles og telles i budsjettet, men kuttes aldri. Varmepumpen.
    observe_only: bool = False
    # Brytninger per klokketime. Termostatene skriver settpunkt til flash.
    max_operations: int = 4

    shed: bool = False
    shed_at: datetime | None = None
    # Verbet som ble brukt da trinnet ble kuttet. Huskes fordi et kuttet
    # trinn trekker null watt og dermed ikke har noe kandidatur å lese det
    # av — og fordi re-assertion må gjenta *samme* inngrep, ikke et nytt.
    cut_action: str = ACTION_REDUCE
    # Setpoints captured at shed time for climate entities without an
    # input_number to read the intended value back from.
    snapshots: dict[str, float] = field(default_factory=dict)


class PeakGuard:
    """Sheds and restores loads to hold the hourly peak under a limit."""

    def __init__(
        self,
        app: HomeAssistantAdapter,
        config: dict[str, Any],
        resolver: SetpointResolver,
    ) -> None:
        self._app = app
        # Vakten skriver ikke lenger til klimaentitetene selv. Den melder inn
        # bindende ønsker, og resolveren avgjør sammen med de andre lagene.
        self.resolver = resolver
        self._power_entity: str = config["power_entity"]
        self._energy_entity: str = config["hour_energy_entity"]
        self._limit_entity: str = config["limit_entity"]
        self._enabled_entity: str | None = config.get("enabled_entity")
        self._status_entity: str = config.get("status_entity", "sensor.effektvakt_status")

        # How far under the limit we must be before restoring, so a load is not
        # switched back on the moment the projection dips below the line.
        self.restore_margin_kwh = float(config.get("restore_margin_kwh", 0.3))
        # Minimum time a stage stays shed once cut.
        self.min_shed_seconds = float(config.get("min_shed_seconds", 300))
        # Quiet period after any action, so the meter can catch up.
        self.settle_seconds = float(config.get("settle_seconds", 60))
        # Øvre grense for hvor lenge en last får stå helt av.
        #
        # Dette er frostsikringen. `hvac_mode: off` slår av termostatens
        # egen, så en last som står av uten tilsyn er den ene måten denne
        # vakten kan gjøre skade. Grensen gjelder uansett hva prognosen
        # sier: når den nås, slippes lasten og må fortjene et nytt kutt.
        self.max_off_seconds = float(config.get("max_off_seconds", 1800))

        # Løpende vurdering av hvor det er noe å hente. Erstatter det gamle
        # `measured_kw`, som aldri forfalt: en last som hadde trukket 3,4 kW
        # én gang meldte inn 3,4 kW for alltid, og prognosen regnet med en
        # sparing som ikke fantes.
        self.candidates = CandidateRegister()
        self._candidacies: dict[str, Candidacy] = {}

        # Ladder built from apps.yaml. Replaced at runtime when the
        # integration publishes one, and kept as the fallback otherwise.
        self.stages: list[ShedStage] = [
            self._build_stage(cfg) for cfg in config.get("stages", [])
        ]
        self._ladder_entity: str | None = config.get("ladder_entity")
        self._ladder_signature: str | None = None
        self._last_action: datetime | None = None

    @staticmethod
    def _build_stage(cfg: dict[str, Any]) -> ShedStage:
        entities = cfg.get("entities") or [cfg["entity"]]
        power_entities = cfg.get("power_entities")
        if power_entities is None:
            single = cfg.get("power_entity")
            power_entities = [single] if single else []
        return ShedStage(
            name=cfg["name"],
            kind=cfg.get("type", SWITCH),
            entities=list(entities),
            power_kw=float(cfg.get("power_kw", 1.0)),
            power_entities=list(power_entities),
            reduce_degrees=cfg.get("reduce_degrees", 3.0),
            min_temp=float(cfg.get("min_temp", 10.0)),
            setpoints=dict(cfg.get("setpoints", {})),
            priority=int(cfg.get("priority", 50)),
            cooling_rate_c_per_h=float(cfg.get("cooling_rate_c_per_h", 1.0)),
            observe_only=bool(cfg.get("observe_only", False)),
            max_operations=int(cfg.get("max_operations", 4)),
            temp_entity=cfg.get("temp_entity") or None,
            external_setpoint=bool(cfg.get("external_setpoint", False)),
        )

    # ------------------------------------------------------------------
    # State readers
    # ------------------------------------------------------------------

    def _get_float(self, entity: str, default: float = 0.0) -> float:
        try:
            return float(self._app.get_state(entity))
        except (ValueError, TypeError):
            return default

    def _resolve(self, value: float | int | str, default: float) -> float:
        """Resolve a config value that may be a number or an entity reference."""
        if isinstance(value, str) and value.startswith("input_number."):
            return self._get_float(value, default)
        try:
            return float(value)
        except (ValueError, TypeError):
            return default

    def bind_entities(
        self,
        power: str | None = None,
        energy: str | None = None,
        limit: str | None = None,
        enabled: str | None = None,
        ladder: str | None = None,
    ) -> None:
        """Point the guard at the entities it should read.

        Set after the entities exist rather than at construction, because Home
        Assistant decides the final entity_id — it appends a suffix if the id
        is already taken, and hardcoding would then read the wrong entity.
        """
        if power:
            self._power_entity = power
        if energy:
            self._energy_entity = energy
        if limit:
            self._limit_entity = limit
        if enabled:
            self._enabled_entity = enabled
        if ladder is not None:
            self._ladder_entity = ladder or None
            self._ladder_signature = None

    def is_enabled(self) -> bool:
        if not self._enabled_entity:
            return True
        return self._app.get_state(self._enabled_entity) == "on"

    @property
    def power_kw(self) -> float:
        return self._get_float(self._power_entity, 0.0) / 1000.0

    @property
    def energy_this_hour(self) -> float:
        return self._get_float(self._energy_entity, 0.0)

    @property
    def limit_kwh(self) -> float:
        return self._get_float(self._limit_entity, 0.0)

    @staticmethod
    def hours_remaining(now: datetime) -> float:
        elapsed = now.minute * 60 + now.second
        return max(3600 - elapsed, MIN_REMAINING_SECONDS) / 3600.0

    def projected_kwh(self, now: datetime) -> float:
        """Where this clock hour lands if consumption continues as it is now."""
        return self.energy_this_hour + self.power_kw * self.hours_remaining(now)

    def _measure(self, stage: ShedStage) -> float | None:
        """Summed live draw of this stage, or None if it cannot be measured.

        Unavailable sensors are skipped rather than counted as zero, so a
        partly-offline stage does not look idle.
        """
        total = 0.0
        seen = False
        for entity in stage.power_entities:
            value = self._get_float(entity, -1.0)
            if value >= 0:
                total += value / 1000.0
                seen = True
        return total if seen else None

    def stage_power_kw(self, stage: ShedStage) -> float:
        """Hva trinnet trekker, eller ville trukket om det ble gjenopprettet.

        Hentes fra kandidatregisteret, som holder et rullerende vindu per
        last. Et trinn som står kuttet melder null — og det er riktig: det
        *trekker* ingenting. Hva det ville kostet å slippe det er et annet
        spørsmål, og svaret er `restore_cost_kw`.
        """
        candidacy = self._candidacies.get(stage.name)
        if candidacy is not None and candidacy.observed_kw > 0.05:
            return candidacy.observed_kw
        live = self._measure(stage)
        if live is not None and live > 0.05:
            return live
        return stage.power_kw

    def restore_cost_kw(self, stage: ShedStage) -> float:
        """Hva det ville koste å slippe et kuttet trinn.

        Et kuttet trinn trekker null, så målingen kan ikke svare på dette.
        Den konfigurerte verdien er det eneste ærlige anslaget — og nettopp
        fordi det *er* et anslag skal det ikke blokkere gjenoppretting av
        andre trinn. Se `_restore_last`.
        """
        return stage.power_kw

    def _observe(self, now: datetime) -> list[LoadObservation]:
        """Bygg øyeblikksbildet kandidatregisteret vurderer.

        Dette er det ene stedet som oversetter fra HA til registerets verden.
        Bytter kilden en gang — MQTT, et unified namespace — er det bare denne
        metoden som endres.
        """
        observations: list[LoadObservation] = []
        for stage in self.stages:
            entity = stage.entities[0] if stage.entities else None
            watts = self._measure(stage)
            measured_temp, temp_source = self._measured_temp(stage, entity)
            observations.append(
                LoadObservation(
                    stage=stage.name,
                    kind=stage.kind,
                    available=all(self.is_available(e) for e in stage.entities),
                    priority=stage.priority,
                    configured_kw=stage.power_kw,
                    observe_only=stage.observe_only,
                    switch_on=self._switch_on(stage),
                    watts=None if watts is None else watts * 1000.0,
                    watts_reported_at=self._reported_at(stage.power_entities),
                    hvac_action=self._attr(entity, "hvac_action"),
                    measured_temp=measured_temp,
                    # Alderen tas fra samme sted som verdien. Er `temp_entity`
                    # satt, er det sensoren som må være fersk — ikke
                    # klimaentiteten, som godt kan melde fra seg av andre
                    # grunner mens temperaturkilden står stille.
                    measured_temp_reported_at=self._reported_at([temp_source]),
                    baseline_setpoint=self._baseline(stage, entity),
                    effective_setpoint=self._current_target(entity) if entity else None,
                    comfort_floor=stage.min_temp,
                    reduce_degrees=self._resolve(stage.reduce_degrees, 3.0),
                    external_setpoint=stage.external_setpoint,
                    cooling_rate_c_per_h=stage.cooling_rate_c_per_h,
                    max_operations=stage.max_operations,
                )
            )
        return observations

    def _switch_on(self, stage: ShedStage) -> bool | None:
        if stage.kind != SWITCH:
            return None
        return any(self._app.get_state(e) == "on" for e in stage.entities)

    def _attr(self, entity: str | None, attribute: str) -> Any:
        if not entity:
            return None
        return self._app.get_state(entity, attribute=attribute)

    def _attr_float(self, entity: str | None, attribute: str) -> float | None:
        try:
            return float(self._attr(entity, attribute))
        except (TypeError, ValueError):
            return None

    def _state_float(self, entity: str) -> float | None:
        """Som _get_float, men uten en standardverdi å lyve med.

        Registeret skiller mellom «kaldt» og «vet ikke», så en sensor som
        ikke kan leses må bli None og ikke 0.0.
        """
        try:
            return float(self._app.get_state(entity))
        except (TypeError, ValueError):
            return None

    def _measured_temp(
        self, stage: ShedStage, entity: str | None
    ) -> tuple[float | None, str | None]:
        """MV for lasten, og hvilken entitet den kom fra.

        Kilden returneres sammen med verdien slik at ferskheten vurderes på
        det som faktisk målte — ikke på en entitet som tilfeldigvis står
        ved siden av.
        """
        if stage.temp_entity:
            return self._state_float(stage.temp_entity), stage.temp_entity
        return self._attr_float(entity, "current_temperature"), entity

    def _baseline(self, stage: ShedStage, entity: str | None) -> float | None:
        """Grunnlinja, uten å fange vårt eget kutt som «normalen»."""
        if stage.kind != CLIMATE or not entity:
            return None
        return self._intended_target(stage, entity)

    def _reported_at(self, entities: list[str | None]) -> datetime | None:
        """Alderen på den ferskeste kilden bak et signal.

        Valgfri adapterevne: AppDaemon-API-et har den ikke, og da faller
        registeret tilbake på «ingen tidsstempel», som betyr at verdien tas
        for god fisk. Det er samme oppførsel som før denne endringen.
        """
        reader = getattr(self._app, "last_reported", None)
        if reader is None:
            return None
        stamps = [reader(e) for e in entities if e]
        stamps = [s for s in stamps if s is not None]
        return max(stamps) if stamps else None

    def is_available(self, entity: str) -> bool:
        """Om entiteten faktisk er i live.

        En utilgjengelig enhet frigjør ingen effekt om vi «kutter» den, og et
        tjenestekall mot den feiler bare. Verre: uten denne sjekken teller et
        kutt mot en død enhet som utført, og vakten bruker ventetiden sin på
        den i stedet for å gå videre til en last som faktisk trekker strøm.
        """
        state = self._app.get_state(entity)
        return state not in (None, "unavailable", "unknown")

    def is_shed(self, entity: str) -> bool:
        """True if the guard is currently holding this entity down."""
        return any(stage.shed and entity in stage.entities for stage in self.stages)

    # ------------------------------------------------------------------
    # Control loop
    # ------------------------------------------------------------------

    def _sync_stages(self) -> None:
        """Adopt the ladder published by the integration, if there is one.

        Falls back silently to the apps.yaml ladder when the entity is absent
        or unavailable, so a broken or uninstalled integration can never leave
        the guard without a ladder.
        """
        if not self._ladder_entity:
            return

        state = self._app.get_state(self._ladder_entity)
        if state in (None, "unknown", "unavailable"):
            return

        raw = self._app.get_state(self._ladder_entity, attribute="stages")
        if not isinstance(raw, list):
            return

        signature = json.dumps(raw, sort_keys=True, default=str)
        if signature == self._ladder_signature:
            return

        # The ladder changed under us. Release whatever we hold first, so no
        # switch is left off with nothing tracking it. The next tick sheds
        # again if the limit still calls for it.
        self._release_all()
        self.stages = [self._build_stage(cfg) for cfg in raw]
        self._ladder_signature = signature
        log.info(
            "Effektvakt: trapp hentet fra %s (%d trinn: %s)",
            self._ladder_entity,
            len(self.stages),
            ", ".join(stage.name for stage in self.stages) or "ingen",
        )

    def update(self, now: datetime) -> None:
        """One control tick: shed, restore, or hold."""
        self._sync_stages()
        self._candidacies = self.candidates.update(now, self._observe(now))

        if not self.is_enabled():
            self._release_all()
            self._publish(now)
            return

        limit = self.limit_kwh
        if limit <= 0:
            log.warning("Effektvakt: ingen gyldig grense fra %s", self._limit_entity)
            self._release_all()
            self._publish(now)
            return

        # Frostsikringen først, og uavhengig av prognosen: en last som har
        # stått av for lenge slippes selv om timen fortsatt er trang.
        self._release_expired_offs(now)

        projected = self.projected_kwh(now)

        if projected > limit:
            self._shed_next(now, projected, limit)
        elif projected < limit - self.restore_margin_kwh:
            self._restore_last(now, projected, limit)

        self._reassert()
        self._publish(now)

    def _release_expired_offs(self, now: datetime) -> None:
        """Slipp laster som har stått helt av lenger enn tillatt.

        Gjelder bare `hvac_mode: off`-hold. Et senket settpunkt er frostsikkert
        og kan stå; et avslått apparat kan ikke.
        """
        expired = [
            stage
            for stage in self.stages
            if stage.shed
            and stage.shed_at is not None
            and self._is_switched_off(stage)
            and (now - stage.shed_at).total_seconds() >= self.max_off_seconds
        ]
        if not expired:
            return

        # Ett inngrep per tick, som ellers i løkka. Den som har stått
        # lengst slippes først.
        stage = min(expired, key=lambda s: s.shed_at)
        log.warning(
            "Effektvakt: %s har stått av i %.0f s — slipper for frostens skyld",
            stage.name,
            (now - stage.shed_at).total_seconds(),
        )
        self._restore(stage)
        self._last_action = now

    def _is_switched_off(self, stage: ShedStage) -> bool:
        """Om vakten har slått av en termostats egen frostsikring.

        Gjelder *bare* klima med ACTION_OFF. En bryter har ingen frostsikring
        å miste, og en tvangsslipp av laderen hvert halvtime ville opphevet
        hele hensikten med å kutte den — legionella og ladefrist styres
        andre steder, av noe som kjenner sine egne frister.
        """
        return stage.kind == CLIMATE and stage.cut_action == ACTION_OFF

    def _in_settle(self, now: datetime) -> bool:
        if self._last_action is None:
            return False
        return (now - self._last_action).total_seconds() < self.settle_seconds

    def _shed_next(self, now: datetime, projected: float, limit: float) -> None:
        """Cut the highest-priority stage that is still running."""
        if self._in_settle(now):
            return

        by_name = {stage.name: stage for stage in self.stages}
        for candidacy in self.candidates.rank(self._candidacies):
            stage = by_name.get(candidacy.stage)
            if stage is None or stage.shed:
                continue
            if self._shed(stage, now, candidacy):
                self._last_action = now
                self.candidates.note_action(stage.name, now)
                log.info(
                    "Effektvakt: kuttet %s med «%s» (%.2f kW, prognose %.2f > "
                    "grense %.2f kWh)",
                    stage.name,
                    candidacy.cut_action,
                    candidacy.available_kw,
                    projected,
                    limit,
                )
                return

        # Ingen kandidater. Dette er den meldingen som manglet 6. november:
        # vakten gikk ned hele trappa og oppdaget ett minutt av gangen at det
        # ikke var noe å hente. Nå sier den det med en gang, og sier hvorfor.
        log.warning(
            "Effektvakt: prognose %.2f kWh over grense %.2f, men ingen styrbar "
            "last. Bundet opp: %.2f kW. Avvist: %s",
            projected,
            limit,
            self.candidates.total_committed_kw(self._candidacies),
            ", ".join(
                f"{c.stage} ({c.reason})"
                for c in self._candidacies.values()
                if not c.eligible
            )
            or "ingen",
        )

    def _restore_last(self, now: datetime, projected: float, limit: float) -> None:
        """Bring back the most recently shed stage, if it fits in the headroom."""
        if self._in_settle(now):
            return

        hours = self.hours_remaining(now)
        # Ekte LIFO: sist kuttet, først tilbake. Før steg 2 var dette
        # omvendt *konfigurasjonsrekkefølge*, som sammenfalt med kuttrekke-
        # følgen så lenge trappa ble gått ovenfra. Nå velges kuttene etter
        # kostnad, og da må gjenopprettingen følge tidspunktet i stedet.
        shed_stages = sorted(
            (s for s in self.stages if s.shed),
            key=lambda s: s.shed_at or now,
            reverse=True,
        )
        for stage in shed_stages:
            if stage.shed_at is not None:
                held = (now - stage.shed_at).total_seconds()
                if held < self.min_shed_seconds:
                    # Dette trinnet har ikke stått lenge nok. Et *annet* kan
                    # likevel være klart, så vi går videre i stedet for å
                    # gi opp hele runden.
                    continue
            cost = self.restore_cost_kw(stage) * hours
            if projected + cost > limit - self.restore_margin_kwh:
                # Denne passer ikke i takhøyden. Mindre laster lenger ned kan
                # fortsatt passe — og her sto det `return`, som er grunnen til
                # at hele installasjonen kunne stå kald med 7,5 kW ledig fordi stuas
                # 3,4 kW ikke fikk plass.
                continue
            self._restore(stage)
            self._last_action = now
            self.candidates.note_action(stage.name, now)
            log.info(
                "Effektvakt: gjenopprettet %s (prognose %.2f + %.2f under grense %.2f kWh)",
                stage.name,
                projected,
                cost,
                limit,
            )
            return

    def _reassert(self) -> None:
        """Hold shed stages down even if something else turns them back on."""
        for stage in self.stages:
            if not stage.shed:
                continue
            if stage.kind == SWITCH:
                for entity in stage.entities:
                    if self._app.get_state(entity) == "on":
                        log.info("Effektvakt: holder %s av", entity)
                        self._app.turn_off(entity)
            else:
                # Ønsket meldes inn på nytt hvert tick, så en endret
                # senking eller grunnlinje slår gjennom.
                for entity in stage.entities:
                    self._hold(stage, entity, stage.cut_action)

    # ------------------------------------------------------------------
    # Stage actions
    # ------------------------------------------------------------------

    def _shed(
        self, stage: ShedStage, now: datetime, candidacy: Candidacy | None = None
    ) -> bool:
        """Kutt et trinn. Returnerer om noe faktisk ble endret.

        Merk at `stage.shed` bare settes når kuttet virket. Før dette satte
        den seg uansett, og da bokførte vakten trinn som «kuttet» uten å ha
        rørt dem — 8. november hevdet den 10,94 kW mens reell styrbar
        takhøyde var 1,34.
        """
        changed = False
        if stage.kind == SWITCH:
            for entity in stage.entities:
                if not self.is_available(entity):
                    continue
                if self._app.get_state(entity) != "off":
                    self._app.turn_off(entity)
                    changed = True
        else:
            action = candidacy.cut_action if candidacy else ACTION_REDUCE
            for entity in stage.entities:
                if self._hold(stage, entity, action):
                    changed = True
                elif self.resolver.holds(LAYER, entity):
                    # `_hold` meldte inn ønsket, men svarte «ingenting endret
                    # seg» fordi settpunktet alt sto der. Ønsket er like fullt
                    # i kraft, og da *må* trinnet bokføres som kuttet: et trinn
                    # som ikke er bokført blir aldri gjenopprettet, og rommet
                    # blir stående senket med et bindende ønske ingen vet om.
                    #
                    # Stua 8. november kom hit. Trappa ble endret mens holdet
                    # sto, alle hold ble sluppet, vakten kuttet på nytt i samme
                    # tikk — og fordi settpunktet alt var 19 ble trinnet aldri
                    # merket. Rommet sto på 19 i en halvtime mens statusen
                    # meldte at ingenting var kuttet.
                    changed = True

        if changed:
            stage.shed = True
            stage.shed_at = now
            if stage.kind != SWITCH:
                stage.cut_action = candidacy.cut_action if candidacy else ACTION_REDUCE
        return changed

    def _restore(self, stage: ShedStage) -> None:
        if stage.kind == SWITCH:
            for entity in stage.entities:
                self._app.turn_on(entity)
        else:
            for entity in stage.entities:
                self.resolver.release(LAYER, entity)

        stage.shed = False
        stage.shed_at = None
        stage.cut_action = ACTION_REDUCE
        stage.snapshots.clear()

    def _release_all(self) -> None:
        for stage in self.stages:
            if stage.shed:
                log.info("Effektvakt: deaktivert, slipper %s", stage.name)
                self._restore(stage)
        self._last_action = None

    def _intended_target(self, stage: ShedStage, entity: str) -> float | None:
        """The setpoint this zone should have when the guard is not interfering.

        Read live from the room's setpoint input_number when configured, so a
        restore picks up whatever the heating blueprint decided in the meantime.
        Falls back to the value captured when the stage was shed.
        """
        setpoint_entity = stage.setpoints.get(entity)
        if setpoint_entity:
            value = self._get_float(setpoint_entity, -999.0)
            if value > -900:
                return value

        if entity in stage.snapshots:
            return stage.snapshots[entity]

        current = self._current_target(entity)
        if current is not None:
            stage.snapshots[entity] = current
        return current

    def _hold(self, stage: ShedStage, entity: str, action: str) -> bool:
        """Meld inn et bindende ønske om å dempe rommet.

        Bindende fordi et kutt for å holde effekttrinnet ikke skal kunne
        oppheves av et lag som vil ha varmere.

        Hvilket *verb* som meldes inn kommer fra kandidatregisteret, og det er
        her den opprinnelige feilen satt: en senking på tre grader stopper
        ingenting i et rom som ligger under settpunktet uansett. Installasjonen sto på
        10 grader, «Hjemme» satte 20, og 17 var fortsatt full pådrag.
        """
        if not self.is_available(entity):
            return False

        base = self._intended_target(stage, entity)
        if base is None:
            return False

        if action == ACTION_OFF:
            self.resolver.request(
                LAYER, entity, 0.0, binding=True, mode=MODE_OFF
            )
            # Et av-ønske endrer alltid noe, med mindre vi alt holder det.
            return True

        if action == ACTION_FLOOR:
            # Rett til gulvet i ett steg. Fortsatt en settpunktskriving, og
            # dermed frostsikker, men den sterkeste av dem.
            offset = stage.min_temp - base
        else:
            offset = -self._resolve(stage.reduce_degrees, 3.0)

        self.resolver.request(
            LAYER, entity, offset, binding=True, floor=stage.min_temp
        )

        current = self._current_target(entity)
        target = self.resolver.resolve(entity, base).target
        return current is None or abs(current - target) >= 0.05

    def resolve_targets(self) -> dict[str, Resolution]:
        """Hva hver klimaentitet skal stå på, med begrunnelse.

        Grunnlinja slås opp her fordi det er her kunnskapen om hvilken
        settpunkt-hjelper som hører til hvilket rom ligger.
        """
        targets: dict[str, Resolution] = {}
        for stage in self.stages:
            if stage.kind != CLIMATE:
                continue
            for entity in stage.entities:
                if not self.is_available(entity):
                    continue
                base = self._intended_target(stage, entity)
                if base is not None:
                    targets[entity] = self.resolver.resolve(entity, base)
        return targets

    def _current_target(self, entity: str) -> float | None:
        try:
            return float(self._app.get_state(entity, attribute="temperature"))
        except (ValueError, TypeError):
            return None

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def _publish(self, now: datetime) -> None:
        """Expose guard state to HA as a sensor for the dashboard."""
        shed_names = [stage.name for stage in self.stages if stage.shed]
        icon = "mdi:transmission-tower-off" if shed_names else "mdi:transmission-tower"
        try:
            self._app.set_state(
                self._status_entity,
                # str(), not int: AppDaemon drops falsy values before building the
                # REST payload, so a bare 0 would leave out `state` entirely and
                # HA answers 400 Bad Request — exactly in the normal case where
                # nothing is shed.
                state=str(len(shed_names)),
                attributes={
                    "friendly_name": "Effektvakt status",
                    "icon": icon,
                    "shed": shed_names,
                    "projected_kwh": round(self.projected_kwh(now), 2),
                    "limit_kwh": round(self.limit_kwh, 2),
                    "used_this_hour_kwh": round(self.energy_this_hour, 2),
                    "power_kw": round(self.power_kw, 2),
                    "minutes_remaining": 60 - now.minute,
                    # De to tallene vakten manglet 6. november. «Styrbar» er
                    # hva den faktisk kan fjerne; «bundet» er den delen av
                    # timen den ikke rår over, som varmepumpen. Uten dem kan
                    # den ikke svare på om en time er mulig i det hele tatt.
                    "controllable_kw": round(
                        self.candidates.total_available_kw(self._candidacies), 2
                    ),
                    "committed_kw": round(
                        self.candidates.total_committed_kw(self._candidacies), 2
                    ),
                    "ladder": [
                        {
                            "name": stage.name,
                            "shed": stage.shed,
                            "estimated_kw": round(self.stage_power_kw(stage), 2),
                            "entities": stage.entities,
                            "unavailable_entities": [
                                e for e in stage.entities if not self.is_available(e)
                            ],
                            **self._candidacy_attrs(stage),
                        }
                        for stage in self.stages
                    ],
                    "candidates": self.candidates.as_dict(self._candidacies),
                    "ladder_source": self._ladder_entity or "apps.yaml",
                    "setpoint": {
                        entity: res.explanation
                        for entity, res in self.resolve_targets().items()
                        if not res.untouched
                    },
                },
            )
        except Exception:  # noqa: BLE001 - reporting must never break control
            log.debug("Effektvakt: kunne ikke publisere status", exc_info=True)

    def _candidacy_attrs(self, stage: ShedStage) -> dict:
        """Hvorfor dette trinnet er — eller ikke er — noe å hente på.

        Dette er linja som ville gjort de 6 kW fantomsparing synlige med ett
        blikk, i stedet for noe man måtte regne seg fram til i ettertid.
        """
        candidacy = self._candidacies.get(stage.name)
        if candidacy is None:
            return {}
        attrs: dict = {"reason": candidacy.reason}
        if candidacy.eligible:
            attrs["handling"] = candidacy.cut_action
        if stage.shed:
            attrs["kuttet_med"] = stage.cut_action
        if candidacy.presumed:
            attrs["antatt"] = True
        if not candidacy.temp_trusted:
            attrs["mv_frosset"] = True
        return attrs

    def get_status(self, now: datetime) -> dict:
        """Return current status for debugging/MCP."""
        return {
            "enabled": self.is_enabled(),
            "limit_kwh": self.limit_kwh,
            "energy_this_hour": self.energy_this_hour,
            "power_kw": self.power_kw,
            "projected_kwh": round(self.projected_kwh(now), 2),
            "hours_remaining": round(self.hours_remaining(now), 3),
            "stages": [
                {
                    "name": stage.name,
                    "shed": stage.shed,
                    "estimated_kw": round(self.stage_power_kw(stage), 2),
                    "entities": stage.entities,
                }
                for stage in self.stages
            ],
        }
