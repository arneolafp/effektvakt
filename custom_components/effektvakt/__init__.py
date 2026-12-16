"""Effektvakt — holder timesforbruket under nettleiens effekttrinn.

Nettleien har en effektkomponent som beregnes ut fra de høyeste timesforbrukene
(kWh/h) i måneden. Går én eneste time over trinnet, betaler du for hele måneden
i det neste. Integrasjonen måler, regner ut hvor timen ligger an til å havne, og
kutter laster i prioritert rekkefølge når det trengs.

Kontrollogikken ligger i peak_guard.py. Den kjenner ikke Home Assistant — den
snakker med omverdenen gjennom fem metoder på en adapter, slik at den kan
testes uten en kjørende HA. Den ble opprinnelig skrevet for AppDaemon, og det
var nettopp den grenseflaten som gjorde flyttingen hit billig.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import EffektvaktCoordinator
from .history_import import async_import_month

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
]

type EffektvaktConfigEntry = ConfigEntry[EffektvaktCoordinator]

_LOGGER = logging.getLogger(__name__)

SERVICE_IMPORT_HISTORY = "import_history"
CONF_ENERGY_ENTITY = "energy_entity"
CONF_HOUR_OFFSET = "hour_offset"
CONF_REPLACE = "replace"

SERVICE_SET_DAY_PEAK = "set_day_peak"
CONF_DATE = "date"
CONF_KWH = "kwh"
CONF_HOUR = "hour"

SET_DAY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_DATE): cv.date,
        vol.Required(CONF_KWH): vol.Coerce(float),
        vol.Optional(CONF_HOUR, default=-1): vol.All(
            vol.Coerce(int), vol.Range(min=-1, max=23)
        ),
    }
)

IMPORT_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ENERGY_ENTITY): cv.entity_id,
        vol.Optional(CONF_HOUR_OFFSET, default=-1): vol.All(
            vol.Coerce(int), vol.Range(min=-2, max=2)
        ),
        vol.Optional(CONF_REPLACE, default=False): cv.boolean,
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: EffektvaktConfigEntry) -> bool:
    coordinator = EffektvaktCoordinator(hass, entry)
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Started after the platforms, so the entities exist and have told the
    # guard their ids before the first tick runs.
    coordinator.async_start()
    entry.async_on_unload(coordinator.async_stop)

    # Edits to the ladder or the settings should take effect without a restart.
    entry.async_on_unload(entry.add_update_listener(_async_reload))

    _async_register_services(hass)
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_IMPORT_HISTORY):
        return

    async def _import_history(call: ServiceCall) -> None:
        """Fyll inn månedens døgntopper fra langtidsstatistikken."""
        now = dt_util.as_local(dt_util.utcnow())
        peaks, complete = await async_import_month(
            hass,
            call.data[CONF_ENERGY_ENTITY],
            now,
            call.data[CONF_HOUR_OFFSET],
        )

        # Overskriving gjelder bare døgn kilden er ferdig med. Resten tas inn
        # forsiktig, så et halvferdig døgn ikke senker en riktig målt topp.
        whole = {day: peak for day, peak in peaks.items() if day in complete}
        partial = {day: peak for day, peak in peaks.items() if day not in complete}

        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is None:
                continue
            taken = coordinator.tariff_peaks.absorb(
                whole, replace=call.data[CONF_REPLACE]
            )
            taken += coordinator.tariff_peaks.absorb(partial)
            coordinator.refresh()
            _LOGGER.info(
                "Effektvakt: hentet %d av %d døgn fra %s",
                taken,
                len(peaks),
                call.data[CONF_ENERGY_ENTITY],
            )

    async def _set_day_peak(call: ServiceCall) -> None:
        """Legg inn en verifisert døgntopp, typisk hentet fra Elhub."""
        from .metering import DayPeak

        day = call.data[CONF_DATE].isoformat()
        peak = DayPeak(
            kwh=call.data[CONF_KWH], hour=call.data[CONF_HOUR], suspect=False
        )
        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is None:
                continue
            coordinator.tariff_peaks.set_day(day, peak)
            coordinator.refresh()
            _LOGGER.info("Effektvakt: %s satt til %.3f kWh", day, peak.kwh)

    hass.services.async_register(
        DOMAIN, SERVICE_IMPORT_HISTORY, _import_history, schema=IMPORT_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_DAY_PEAK, _set_day_peak, schema=SET_DAY_SCHEMA
    )


async def async_unload_entry(hass: HomeAssistant, entry: EffektvaktConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: EffektvaktConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
