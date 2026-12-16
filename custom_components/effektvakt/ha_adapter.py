"""Adapter that lets PeakGuard run against Home Assistant.

PeakGuard reaches the outside world through exactly five methods. It was
written against AppDaemon's Hass API; this class implements the same five
against HA's core, which is all the porting amounted to.

Service calls are scheduled on the event loop rather than awaited, because
PeakGuard is synchronous. That is fine here: nothing in the control loop
depends on a call having completed — the guard re-reads state on the next tick
and re-asserts if something did not take.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Callable

from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class HomeAssistantAdapter:
    """The five methods PeakGuard needs, backed by hass."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self.status: dict[str, Any] = {}
        self._status_listeners: list[Callable[[], None]] = []

    # -- reads ---------------------------------------------------------

    def get_state(self, entity_id: str, attribute: str | None = None, **_: Any) -> Any:
        state = self._hass.states.get(entity_id)
        if state is None:
            return None
        if attribute:
            return state.attributes.get(attribute)
        return state.state

    def last_reported(self, entity_id: str) -> datetime | None:
        """Når entiteten sist meldte fra seg — ikke sist den endret verdi.

        En sjette metode, og den eneste som er lagt til siden porteringen.
        Grunnen er at en verdi uten alder ikke kan vurderes: fire av ni
        effektmålere på installasjonen stod frosne 8. november, to av dem i et
        døgn, og alle leste et plausibelt tall. `last_changed` duger ikke —
        en sensor som rapporterer samme verdi i det uendelige er fersk, mens
        en frosset sensor ser uendret ut. Kallere behandler metoden som
        valgfri, så AppDaemon-API-et uten den fungerer fortsatt.
        """
        state = self._hass.states.get(entity_id)
        if state is None:
            return None
        return getattr(state, "last_reported", None) or state.last_updated

    # -- writes --------------------------------------------------------

    def turn_on(self, entity_id: str, **_: Any) -> None:
        self._fire("homeassistant", "turn_on", {"entity_id": entity_id})

    def turn_off(self, entity_id: str, **_: Any) -> None:
        self._fire("homeassistant", "turn_off", {"entity_id": entity_id})

    def call_service(self, service: str, **data: Any) -> None:
        """AppDaemon spells services 'domain/service'; HA wants them split."""
        domain, _, name = service.partition("/")
        if not name:
            _LOGGER.error("Effektvakt: ugyldig tjenestekall %s", service)
            return
        self._fire(domain, name, dict(data))

    def _fire(self, domain: str, service: str, data: dict[str, Any]) -> None:
        self._hass.async_create_task(
            self._hass.services.async_call(domain, service, data, blocking=False)
        )

    # -- status --------------------------------------------------------

    def set_state(self, _entity_id: str, **kwargs: Any) -> None:
        """PeakGuard publishes its status here.

        Under AppDaemon this wrote an entity directly. An integration should
        not do that, so the payload is kept and the status sensor renders it.
        """
        self.status = {
            "state": kwargs.get("state"),
            "attributes": kwargs.get("attributes", {}),
        }
        for notify in self._status_listeners:
            notify()

    def add_status_listener(self, notify: Callable[[], None]) -> Callable[[], None]:
        self._status_listeners.append(notify)

        def remove() -> None:
            if notify in self._status_listeners:
                self._status_listeners.remove(notify)

        return remove
