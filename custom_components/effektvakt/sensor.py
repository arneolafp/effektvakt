"""Sensorene effektvakta måler, regner og rapporterer med."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .entity import EffektvaktEntity

from .const import (
    CONF_ENABLED,
    CONF_ENTITY,
    CONF_EXTERNAL_SETPOINT,
    CONF_MIN_TEMP,
    CONF_POWER_ENTITY,
    CONF_POWER_KW,
    CONF_PRIORITY,
    CONF_REDUCE_DEGREES,
    CONF_SETPOINT_ENTITY,
    CONF_TEMP_ENTITY,
    DEFAULT_MIN_TEMP,
    DEFAULT_POWER_KW,
    DEFAULT_PRIORITY,
    DEFAULT_REDUCE_DEGREES,
    DOMAIN,
    SUBENTRY_LOAD,
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [
            LadderSensor(coordinator, entry),
            LimitSensor(coordinator),
            SmoothedPowerSensor(coordinator),
            HourEnergySensor(coordinator),
            ProjectionSensor(coordinator),
            AvailableSensor(coordinator),
            MonthPeakSensor(coordinator),
            TariffPeakSensor(coordinator),
            StatusSensor(coordinator),
        ]
    )


class LadderSensor(EffektvaktEntity, SensorEntity):
    """Én sensor som bærer hele trappa i attributtene sine."""

    _attr_name = "Effektvakt trapp"
    _attr_icon = "mdi:format-list-numbered"
    guard_role = "ladder"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, "ladder")
        self._entry = entry

    def _loads(self) -> list[dict[str, Any]]:
        """Alle konfigurerte laster, uansett om de er aktivert."""
        return [
            dict(sub.data)
            for sub in self._entry.subentries.values()
            if sub.subentry_type == SUBENTRY_LOAD
        ]

    @property
    def native_value(self) -> int:
        return len(self.stages)

    @property
    def stages(self) -> list[dict[str, Any]]:
        """Bygg trappa: grupper på (prioritet, type), lavest prioritet kuttes først.

        Laster som deler prioritet kuttes som ett trinn. Deaktiverte laster
        hoppes over helt — de finnes ikke for vakten.
        """
        groups: dict[tuple[int, str], dict[str, Any]] = {}

        for load in self._loads():
            if not load.get(CONF_ENABLED, True):
                continue
            entity_id = load.get(CONF_ENTITY)
            if not entity_id:
                continue

            kind = "climate" if entity_id.startswith("climate.") else "switch"
            # Ved lik prioritet kuttes brytere først. En lader eller en
            # bereder koster ingen komfort å slå av; et rom blir kaldt.
            # Uten dette avgjorde alfabetisk rekkefølge på typenavnet, og
            # «climate» kom før «switch» — stikk i strid med hensikten.
            key = (int(load.get(CONF_PRIORITY, DEFAULT_PRIORITY)), 0 if kind == "switch" else 1)

            stage = groups.setdefault(
                key,
                {
                    "name": "",
                    "type": kind,
                    "priority": key[0],
                    "entities": [],
                    "power_entities": [],
                    "power_kw": 0.0,
                    "setpoints": {},
                    # Tryggeste valg når laster med ulike grenser slås sammen:
                    # minste senking og høyeste minimumstemperatur vinner.
                    "reduce_degrees": None,
                    "min_temp": None,
                    # Temperaturkilden er per entitet, men vakten leser MV
                    # fra det første trinnet uansett. Første ikke-tomme
                    # vinner, slik at en gruppe arver kilden til lasten som
                    # faktisk har en.
                    "temp_entity": None,
                    # Her vinner `any`: holder én last i gruppa settpunktet
                    # sitt fra en annen regulator, må hele trinnet kuttes
                    # med `av` — en settpunktskriving ville startet en
                    # skrivekrig på nettopp den lasten.
                    "external_setpoint": False,
                },
            )

            stage["entities"].append(entity_id)
            stage["power_kw"] += float(load.get(CONF_POWER_KW, DEFAULT_POWER_KW))

            if power_entity := load.get(CONF_POWER_ENTITY):
                stage["power_entities"].append(power_entity)

            if kind == "climate":
                if setpoint := load.get(CONF_SETPOINT_ENTITY):
                    stage["setpoints"][entity_id] = setpoint

                reduce_by = float(load.get(CONF_REDUCE_DEGREES, DEFAULT_REDUCE_DEGREES))
                current = stage["reduce_degrees"]
                stage["reduce_degrees"] = reduce_by if current is None else min(current, reduce_by)

                floor = float(load.get(CONF_MIN_TEMP, DEFAULT_MIN_TEMP))
                current = stage["min_temp"]
                stage["min_temp"] = floor if current is None else max(current, floor)

                if stage["temp_entity"] is None:
                    stage["temp_entity"] = load.get(CONF_TEMP_ENTITY) or None
                if load.get(CONF_EXTERNAL_SETPOINT):
                    stage["external_setpoint"] = True

        ordered = [groups[key] for key in sorted(groups)]
        for stage in ordered:
            stage["name"] = self._name_for(stage)
            if stage["reduce_degrees"] is None:
                stage["reduce_degrees"] = DEFAULT_REDUCE_DEGREES
            if stage["min_temp"] is None:
                stage["min_temp"] = DEFAULT_MIN_TEMP
        return ordered

    def _name_for(self, stage: dict[str, Any]) -> str:
        names = []
        for entity_id in stage["entities"]:
            state = self.hass.states.get(entity_id)
            names.append(state.name if state else entity_id)
        if len(names) <= 2:
            return " + ".join(names)
        return f"{names[0]} +{len(names) - 1}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        all_loads = self._loads()
        return {
            "stages": self.stages,
            "loads_total": len(all_loads),
            "loads_disabled": sum(1 for load in all_loads if not load.get(CONF_ENABLED, True)),
        }


class LimitSensor(EffektvaktEntity, SensorEntity):
    """Grensen vakten styrer mot: valgt trinn minus sikkerhetsmargin."""

    _attr_name = "Effektvakt grense"
    _attr_icon = "mdi:speedometer"
    _attr_native_unit_of_measurement = "kWh"
    guard_role = "limit"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "limit")

    @property
    def native_value(self) -> float:
        return round(self.coordinator.limit, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "trinn": self.coordinator.step,
            "sikkerhetsmargin": self.coordinator.margin,
            "reaksjonspåslag": round(self.coordinator.reaction_allowance, 3),
            "bestemt_av": self.coordinator.limit_reason,
            "målte_overskytelser": self.coordinator.learner.samples,
        }


class SmoothedPowerSensor(EffektvaktEntity, SensorEntity):
    """Glattet øyeblikkseffekt, så et kort rykk ikke leses som en trend."""

    _attr_name = "Effektvakt glattet"
    _attr_icon = "mdi:chart-bell-curve"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    guard_role = "power"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "smoothed")

    @property
    def native_value(self) -> float:
        return round(self.coordinator.smoothed_watts, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"antall_målinger": self.coordinator.smoother.sample_count}


class HourEnergySensor(EffektvaktEntity, SensorEntity, RestoreEntity):
    """Forbruk hittil i inneværende klokketime."""

    _attr_name = "Effektvakt denne timen"
    _attr_icon = "mdi:counter"
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    guard_role = "energy"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "hour_energy")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Carry the hour across a restart, so a reboot at :55 does not hand
        # the guard a near-empty hour and let it green-light everything.
        last = await self.async_get_last_state()
        if last is None or last.state in ("unknown", "unavailable"):
            return
        try:
            value = float(last.state)
        except (TypeError, ValueError):
            return
        now = dt_util.as_local(dt_util.utcnow())
        if last.last_updated is not None:
            restored_at = dt_util.as_local(last.last_updated)
            if (restored_at.hour, restored_at.date()) != (now.hour, now.date()):
                return  # from an earlier hour; that reading is spent
        self.coordinator.energy.seed(value, now)

    @property
    def native_value(self) -> float:
        return self.coordinator.energy_this_hour


class ProjectionSensor(EffektvaktEntity, SensorEntity):
    """Hvor timen havner hvis forbruket fortsetter som nå."""

    _attr_name = "Effektvakt prognose"
    _attr_icon = "mdi:chart-timeline-variant"
    _attr_native_unit_of_measurement = "kWh"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "projection")

    @property
    def native_value(self) -> float:
        return self.coordinator.projected

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"minutter_igjen": round(self.coordinator.hours_remaining * 60)}


class AvailableSensor(EffektvaktEntity, SensorEntity):
    """Hvor mye vi kan trekke resten av timen og fortsatt holde grensen."""

    _attr_name = "Effektvakt tilgjengelig"
    _attr_icon = "mdi:flash-outline"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "available")

    @property
    def native_value(self) -> float:
        return self.coordinator.available_watts


class StatusSensor(EffektvaktEntity, SensorEntity):
    """Antall kuttede trinn, med vaktens fulle status i attributtene."""

    _attr_name = "Effektvakt status"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "status")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.adapter.add_status_listener(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> int:
        try:
            return int(self.coordinator.adapter.status.get("state", 0))
        except (TypeError, ValueError):
            return 0

    @property
    def icon(self) -> str:
        return "mdi:transmission-tower-off" if self.native_value else "mdi:transmission-tower"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self.coordinator.adapter.status.get("attributes", {}))


class MonthPeakSensor(EffektvaktEntity, SensorEntity):
    """Månedens høyeste enkelttime.

    Utledes av de samme døgnverdiene som effektleddet, ikke av en egen
    teller. Da kan de to ikke lenger motsi hverandre — og det gjorde de:
    historikkimporten fylte effektleddet, mens denne bare kjente det den
    selv hadde målt siden forrige omstart.

    Merk at dette ikke er tallet du faktureres for. Nettleia bruker snittet
    av de tre høyeste på ulike døgn; dette er den verste enkelttimen, og en
    konservativ pekepinn.
    """

    _attr_name = "Effektvakt maks denne maneden"
    _attr_icon = "mdi:chart-bar"
    _attr_native_unit_of_measurement = "kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "month_peak")

    @property
    def native_value(self) -> float | None:
        highest = self.coordinator.tariff_peaks.highest()
        return None if highest is None else round(highest[1].kwh, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        highest = self.coordinator.tariff_peaks.highest()
        if highest is None:
            return {}
        day, peak = highest
        return {
            "dato": day,
            "periode": peak.period if peak.hour >= 0 else "ukjent",
            "mistenkelig": peak.suspect,
        }


class TariffPeakSensor(EffektvaktEntity, SensorEntity, RestoreEntity):
    """Snittet av de tre høyeste timene på tre ulike døgn denne måneden.

    Dette er grunnlaget nettleias effektledd prises ut fra — ikke den enkelte
    høyeste timen. Døgnregelen betyr at tre dyre timer samme kveld teller som
    én topp, ikke tre.

    state_class er measurement uten device_class: HA tillater ikke energy
    sammen med measurement, og uten state_class lagres ingen langtidsstatistikk.
    """

    _attr_name = "Effektvakt effektledd"
    _attr_icon = "mdi:chart-box-outline"
    _attr_native_unit_of_measurement = "kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "tariff_peak")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None:
            return
        days = last.attributes.get("dogn")
        if isinstance(days, dict):
            # restore() forkaster døgn fra forrige måned selv, så en omstart
            # den 1. drar ikke forrige måneds topper inn i denne regningen.
            self.coordinator.tariff_peaks.restore(
                days, dt_util.as_local(dt_util.utcnow())
            )

    @property
    def native_value(self) -> float | None:
        average = self.coordinator.tariff_peaks.average()
        return None if average is None else round(average, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        peaks = self.coordinator.tariff_peaks
        return {
            "tellende_dogn": [
                {
                    "dato": day,
                    "time": peak.hour,
                    "periode": peak.period if peak.hour >= 0 else "ukjent",
                    "kwh": round(peak.kwh, 3),
                    "mistenkelig": peak.suspect,
                }
                for day, peak in peaks.top_days()
            ],
            "mistenkelige_dogn": [
                day for day, peak in peaks.top_days() if peak.suspect
            ],
            "antall_dogn": peaks.days_counted,
            "dogn": peaks.as_dict(),
        }
