"""Shared base for the integration's entities."""

from __future__ import annotations

from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .coordinator import EffektvaktCoordinator


class EffektvaktEntity(Entity):
    """Subscribes to the coordinator and tells the guard which id it got."""

    _attr_has_entity_name = False
    _attr_should_poll = False

    # Which input of the guard this entity feeds, if any.
    guard_role: str | None = None

    def __init__(self, coordinator: EffektvaktCoordinator, key: str) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{DOMAIN}_{key}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.guard_role:
            # Home Assistant has assigned the final entity_id by now. It may
            # differ from the obvious one if that was already taken, so the
            # guard is told what it actually became.
            self.coordinator.bind(self.guard_role, self.entity_id)
        self.async_on_remove(self.coordinator.add_listener(self.async_write_ha_state))
