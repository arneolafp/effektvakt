"""Én skriver per klimaentitet, med lagvise ønsker i stedet for skrivinger.

I dag skriver flere systemer rett til den samme klimaentiteten —
varmestyringen, prisstyringen, effektvakta — uten å vite om hverandre. Det er
opphavet til nesten hver eneste konflikt i oppsettet: snapshots som fanger en
midlertidig verdi som «normalen», og systemer som må skrive på nytt i loop for
å vinne.

Her leverer hvert lag et *ønske* i stedet. Resolveren regner ut ett resultat,
og kan gjøre rede for hvordan det ble slik.

To slags ønsker:

- **Vanlige** legges sammen. Vil prisstyringen ha 2 grader ned og et annet lag
  1 grad opp, blir summen 1 grad ned.
- **Bindende** er et tak, og summerer ikke. Effektvakta bruker dette: den ber
  ikke om «to grader ned», den krever «ikke over base minus to». To slike tak
  gir det laveste av dem, ikke summen — et tak er ikke et bidrag. Og et lag
  som vil ha varmere kan aldri oppheve det.
"""

from __future__ import annotations

from dataclasses import dataclass

# Et lag kan kreve at entiteten slås helt av, ikke bare senkes. Det er siste
# utvei i verb-trappa: en settpunktsenking stopper ikke en ovn i et rom som
# ligger under settpunktet uansett hvor langt ned du skriver.
MODE_OFF = "off"


@dataclass(frozen=True)
class Request:
    """Ett lags ønske for én entitet."""

    layer: str
    offset: float
    # Bindende ønsker setter et tak på base + offset, ikke bare et bidrag.
    binding: bool = False
    # Nedre grense laget krever. Høyeste grense blant aktive ønsker vinner.
    floor: float | None = None
    # MODE_OFF når laget krever at entiteten slås av. Et slikt ønske kan ikke
    # oppheves av et lag som vil ha varmere — det er alltid bindende i praksis.
    mode: str | None = None


@dataclass
class Resolution:
    """Hva entiteten skal stå på, og hvorfor."""

    target: float
    base: float
    layers: tuple[str, ...] = ()
    explanation: str = ""
    # MODE_OFF når et lag krever at entiteten slås av. `target` beholdes
    # likevel, fordi den er verdien entiteten skal gjenopptas på.
    mode: str | None = None

    @property
    def untouched(self) -> bool:
        """Sant når ingen lag rører entiteten, og eieren kan styre fritt."""
        return not self.layers


class SetpointResolver:
    """Samler ønsker per entitet og regner ut ett svar."""

    def __init__(self) -> None:
        self._requests: dict[str, dict[str, Request]] = {}

    # -- lagene melder inn ---------------------------------------------

    def request(
        self,
        layer: str,
        entity_id: str,
        offset: float,
        *,
        binding: bool = False,
        floor: float | None = None,
        mode: str | None = None,
    ) -> None:
        self._requests.setdefault(entity_id, {})[layer] = Request(
            layer=layer, offset=offset, binding=binding, floor=floor, mode=mode
        )

    def release(self, layer: str, entity_id: str) -> None:
        requests = self._requests.get(entity_id)
        if not requests:
            return
        requests.pop(layer, None)
        if not requests:
            del self._requests[entity_id]

    def release_layer(self, layer: str) -> None:
        """Slipp alt ett lag holder. Brukes når et lag slås av."""
        for entity_id in list(self._requests):
            self.release(layer, entity_id)

    def holds(self, layer: str, entity_id: str) -> bool:
        return layer in self._requests.get(entity_id, {})

    @property
    def entities(self) -> tuple[str, ...]:
        return tuple(self._requests)

    def layers_on(self, entity_id: str) -> tuple[str, ...]:
        return tuple(sorted(self._requests.get(entity_id, {})))

    # -- svaret --------------------------------------------------------

    def resolve(self, entity_id: str, base: float) -> Resolution:
        """Regn ut hva entiteten skal stå på, gitt grunnlinja."""
        requests = self._requests.get(entity_id)
        if not requests:
            return Resolution(target=base, base=base, explanation=f"{base:g} (uendret)")

        # Et av-ønske er absolutt. Det summerer ikke og kan ikke klemmes av et
        # gulv — gulvet gjelder settpunktet, og et avslått apparat har ikke noe
        # settpunkt å klemme. Frostsikringen ivaretas av den som ber om av,
        # ved at den aldri ber om det for et rom som har falt under gulvet.
        off = any(r.mode == MODE_OFF for r in requests.values())

        ordered = [requests[layer] for layer in sorted(requests)]

        # Bare vanlige ønsker bidrar til summen.
        target = base + sum(r.offset for r in ordered if not r.binding)

        # Bindende ønsker klemmer resultatet nedover. De legges bevisst ikke
        # til i summen: to tak på base−2 og base−5 skal gi base−5, ikke base−7.
        for r in ordered:
            if r.binding:
                target = min(target, base + r.offset)

        floors = [r.floor for r in ordered if r.floor is not None]
        floor = max(floors) if floors else None
        if floor is not None:
            target = max(target, floor)

        return Resolution(
            target=target,
            base=base,
            layers=tuple(r.layer for r in ordered),
            explanation=_explain(base, ordered, floor, target, off),
            mode=MODE_OFF if off else None,
        )


def _explain(
    base: float,
    requests: list[Request],
    floor: float | None,
    target: float,
    off: bool = False,
) -> str:
    """Én linje som forklarer tallet, for logg og feilsøking."""
    parts = [f"{base:g} grunnlinje"]
    for r in requests:
        sign = "+" if r.offset >= 0 else "−"
        kind = ", bindende" if r.binding else ""
        parts.append(f"{sign}{abs(r.offset):g} ({r.layer}{kind})")
    text = " ".join(parts)
    if floor is not None and target == floor:
        text += f" → klemt mot gulv {floor:g}"
    if off:
        layers = ", ".join(sorted({r.layer for r in requests if r.mode == MODE_OFF}))
        return f"{text} = av ({layers}), gjenopptas på {target:g}"
    return f"{text} = {target:g}"
