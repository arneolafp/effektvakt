"""Sikkerhetsmarginen som entitet, så den kan justeres fra dashbordet."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .entity import EffektvaktEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([MarginNumber(entry.runtime_data)])


class MarginNumber(EffektvaktEntity, NumberEntity, RestoreEntity):
    """Hvor trygt du vil ha det.

    Dette er en preferanse, ikke en teknisk størrelse: hvor mye komfort du er
    villig til å gi avkall på for å være sikker på å holde deg under trinnet.
    Man kan ikke styre mot 5,00 blank.

    Hva vakten ikke rekker å stoppe i tide er en annen sak. Det måler den selv
    og legger på i tillegg — du skal ikke behøve å gjette på det.
    """

    _attr_name = "Effektvakt sikkerhetsmargin"
    _attr_icon = "mdi:arrow-collapse-down"
    _attr_native_unit_of_measurement = "kWh"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 3.0
    _attr_native_step = 0.1
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "margin")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state in ("unknown", "unavailable"):
            return
        try:
            self.coordinator.margin = float(last.state)
        except (TypeError, ValueError):
            pass

    @property
    def native_value(self) -> float:
        return self.coordinator.margin

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.margin = value
        self.coordinator.refresh()
