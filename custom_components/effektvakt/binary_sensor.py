"""Varsel når timen ligger an til å bryte effekttrinnet."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import EffektvaktEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([WarningBinarySensor(entry.runtime_data)])


class WarningBinarySensor(EffektvaktEntity, BinarySensorEntity):
    """På når prognosen ligger over grensen.

    Varsler uavhengig av om vakten er armert, så den også er nyttig når du
    bare vil se på før du slår styringen på.
    """

    _attr_name = "Effektvarsel"
    _attr_icon = "mdi:flash-alert"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "warning")

    @property
    def is_on(self) -> bool:
        return self.coordinator.over_limit
