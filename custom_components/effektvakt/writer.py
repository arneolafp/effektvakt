"""Den ene som faktisk skriver til klimaentitetene.

Lagene melder ønsker til resolveren, resolveren regner ut svaret, og denne
setter det. Ingen andre i effektvakta kaller `climate.set_temperature`.

Den holder rede på hvilke entiteter den har rørt, fordi overgangen tilbake
krever en skriving: når siste lag slipper et rom, må grunnlinja settes én
gang. Uten det ville rommet blitt stående på den senkede verdien, som er
nøyaktig feilen scene-snapshotet i Norgespris gjorde.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .resolver import MODE_OFF

if TYPE_CHECKING:
    from .resolver import Resolution

log = logging.getLogger(__name__)

# Under denne forskjellen er det ikke verdt et tjenestekall.
DEADBAND = 0.05



# Modusen entiteter settes tilbake til når et av-hold slippes. Alle åtte
# klimaenhetene på installasjonen har «heat» i hvac_modes; en enhet uten den blir
# stående av, og det er en konfigurasjonsfeil vi logger heller enn gjetter på.
RESUME_MODE = "heat"


class SetpointWriter:
    """Setter resolverens svar på klimaentitetene."""

    def __init__(self, app: Any) -> None:
        self._app = app
        # Entiteter vi holder akkurat nå. Brukes til å oppdage at et rom er
        # gitt tilbake, som er det eneste tilfellet som krever en ekstra
        # skriving.
        self._held: set[str] = set()
        # Entiteter vi har slått av. Holdes separat fra `_held`, fordi det å
        # slippe et av-hold krever en ekstra skriving av modus før
        # settpunktet kan settes — og fordi vi aldri skal slå på igjen noe vi
        # ikke selv slo av.
        self._switched_off: set[str] = set()

    @property
    def held(self) -> frozenset[str]:
        return frozenset(self._held)

    @property
    def switched_off(self) -> frozenset[str]:
        return frozenset(self._switched_off)

    def apply(self, resolutions: dict[str, Resolution]) -> int:
        """Skriv det som har endret seg. Returnerer antall skrivinger."""
        writes = 0
        for entity, resolution in resolutions.items():
            if resolution.untouched:
                if entity in self._held:
                    # Gitt tilbake. Slå på igjen før settpunktet skrives —
                    # ellers havner grunnlinja i en avslått enhet og rommet
                    # står kaldt med riktig tall i displayet.
                    if entity in self._switched_off:
                        self._set_mode(entity, RESUME_MODE)
                        writes += 1
                        self._switched_off.discard(entity)
                    # Sett grunnlinja én gang, så eieren av rommet kan styre
                    # videre fra riktig verdi.
                    if self._write(entity, resolution.base):
                        writes += 1
                    log.info(
                        "Effektvakt: slipper %s tilbake på %g",
                        entity,
                        resolution.base,
                    )
                    self._held.discard(entity)
                continue

            if resolution.mode == MODE_OFF:
                # Settpunktet skrives *ikke* her. Enheten skal gjenopptas på
                # `target` når holdet slippes, og å skrive det nå ville bare
                # slite flash på en enhet som ikke varmer uansett.
                if entity not in self._switched_off:
                    self._set_mode(entity, MODE_OFF)
                    writes += 1
                    self._switched_off.add(entity)
                    log.info("Effektvakt: %s → %s", entity, resolution.explanation)
                self._held.add(entity)
                continue

            # Et tidligere av-hold er nedgradert til en senking. Slå på igjen
            # først, så settpunktet har et sted å virke.
            if entity in self._switched_off:
                self._set_mode(entity, RESUME_MODE)
                writes += 1
                self._switched_off.discard(entity)

            if self._write(entity, resolution.target):
                writes += 1
                log.info("Effektvakt: %s → %s", entity, resolution.explanation)
            self._held.add(entity)
        return writes

    def _set_mode(self, entity: str, mode: str) -> None:
        self._app.call_service(
            "climate/set_hvac_mode", entity_id=entity, hvac_mode=mode
        )

    def _write(self, entity: str, target: float) -> bool:
        current = self._current(entity)
        if current is not None and abs(current - target) < DEADBAND:
            return False
        self._app.call_service(
            "climate/set_temperature",
            entity_id=entity,
            temperature=round(target, 1),
        )
        return True

    def _current(self, entity: str) -> float | None:
        try:
            return float(self._app.get_state(entity, attribute="temperature"))
        except (TypeError, ValueError):
            return None
