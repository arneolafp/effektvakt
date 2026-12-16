"""Effekttrinn som entitet, ikke bare en innstilling.

Trinnet byttes med årstiden — 5 kWh om sommeren, 10 om vinteren når
varmebehovet gjør 5 urealistisk. Det er en knapp du skal nå fra dashbordet,
ikke noe du skal grave etter i oppsettsdialogen.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .entity import EffektvaktEntity
from .metering import STEP_5, STEP_10, STEP_AUTO

LABELS = {
    STEP_5: "Opp til 5 kWh",
    STEP_10: "Opp til 10 kWh",
    STEP_AUTO: "Auto (sesong)",
}
BY_LABEL = {label: step for step, label in LABELS.items()}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([StepSelect(entry.runtime_data)])


class StepSelect(EffektvaktEntity, SelectEntity, RestoreEntity):
    """Hvilket effekttrinn vakten styrer mot."""

    _attr_name = "Effektvakt trinn"
    _attr_icon = "mdi:stairs"
    _attr_options = list(LABELS.values())

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "step")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in BY_LABEL:
            self.coordinator.step = BY_LABEL[last.state]

    @property
    def current_option(self) -> str:
        return LABELS.get(self.coordinator.step, LABELS[STEP_AUTO])

    async def async_select_option(self, option: str) -> None:
        self.coordinator.step = BY_LABEL.get(option, STEP_AUTO)
        self.coordinator.refresh()
