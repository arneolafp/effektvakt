"""Bryteren som armerer effektvakta."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .entity import EffektvaktEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([GuardSwitch(entry.runtime_data)])


class GuardSwitch(EffektvaktEntity, SwitchEntity, RestoreEntity):
    """Av betyr at vakten måler og varsler, men aldri rører en last.

    Defaulter til av. Å begynne å kutte laster av seg selv rett etter
    installasjon er ikke noe en integrasjon skal gjøre uten at noen har sagt ja.
    """

    _attr_name = "Effektvakt"
    _attr_icon = "mdi:transmission-tower"
    guard_role = "enabled"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "enabled")
        self._attr_is_on = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            self._attr_is_on = last.state == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._attr_is_on = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._attr_is_on = False
        self.async_write_ha_state()
