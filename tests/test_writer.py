"""Tests for the only thing that writes climate setpoints."""

import pytest
from effektvakt_resolver import Resolution, SetpointResolver
from effektvakt_writer import SetpointWriter


class FakeApp:
    def __init__(self, temps=None):
        self.temps = temps or {}
        # Bare settpunkt-skrivinger, slik de eldre testene forventer.
        self.calls = []
        # Alt, i rekkefølge — modusskifter må kunne stedfestes relativt
        # til settpunktskrivingen.
        self.order = []
        self.modes = {}

    def get_state(self, entity, attribute=None, **kw):
        if attribute == "temperature":
            return self.temps.get(entity)
        return None

    def call_service(self, service, **kw):
        entity = kw["entity_id"]
        if "temperature" in kw:
            self.calls.append((service, entity, kw["temperature"]))
            self.order.append((service, entity, kw["temperature"]))
            self.temps[entity] = kw["temperature"]
        else:
            mode = kw.get("hvac_mode")
            self.order.append((service, entity, mode))
            self.modes[entity] = mode

    @property
    def mode_calls(self):
        return [c for c in self.order if c[0] == "climate/set_hvac_mode"]

    @property
    def temperature_calls(self):
        return [c for c in self.order if c[0] == "climate/set_temperature"]


@pytest.fixture
def setup():
    app = FakeApp({"climate.stue": 21.0})
    return SetpointWriter(app), SetpointResolver(), app


class TestWriting:
    def test_writes_the_resolved_target(self, setup):
        w, r, app = setup
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        assert app.calls == [("climate/set_temperature", "climate.stue", 18.0)]

    def test_untouched_entities_are_left_alone(self, setup):
        w, r, app = setup
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        assert app.calls == []

    def test_no_repeat_write_when_already_there(self, setup):
        w, r, app = setup
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        res = {"climate.stue": r.resolve("climate.stue", 21.0)}
        w.apply(res)
        w.apply(res)
        assert len(app.calls) == 1

    def test_rewrites_when_the_base_moves(self, setup):
        w, r, app = setup
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        w.apply({"climate.stue": r.resolve("climate.stue", 17.0)})
        assert [c[2] for c in app.calls] == [18.0, 14.0]

    def test_reasserts_after_someone_else_overwrites(self, setup):
        w, r, app = setup
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        res = {"climate.stue": r.resolve("climate.stue", 21.0)}
        w.apply(res)
        app.temps["climate.stue"] = 22.0  # another system writes
        w.apply(res)
        assert [c[2] for c in app.calls] == [18.0, 18.0]


class TestHandback:
    def test_releasing_writes_the_base_once(self, setup):
        """The bug the scene snapshot caused: a room left sitting reduced."""
        w, r, app = setup
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        assert w.held == {"climate.stue"}

        r.release("effektvakt", "climate.stue")
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})

        assert [c[2] for c in app.calls] == [18.0, 21.0]
        assert w.held == frozenset()

    def test_handback_uses_the_current_base_not_the_old_one(self, setup):
        """Whatever the heating control decided meanwhile is what wins."""
        w, r, app = setup
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})

        r.release("effektvakt", "climate.stue")
        w.apply({"climate.stue": r.resolve("climate.stue", 23.0)})
        assert app.calls[-1][2] == 23.0

    def test_no_handback_write_for_a_room_never_held(self, setup):
        w, r, app = setup
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        assert app.calls == []

    def test_handback_happens_only_once(self, setup):
        w, r, app = setup
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        r.release("effektvakt", "climate.stue")
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        assert len(app.calls) == 2


class TestUnknownState:
    def test_writes_when_current_temperature_is_unreadable(self, setup):
        w, r, app = setup
        app.temps.clear()
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        w.apply({"climate.stue": r.resolve("climate.stue", 21.0)})
        assert app.calls[0][2] == 18.0


class TestHvacModeHolds:
    """Writer er fortsatt eneste skriver — også av modus."""

    def test_off_resolution_sets_hvac_mode(self):
        app = FakeApp()
        w = SetpointWriter(app)
        w.apply(
            {
                "climate.stue": Resolution(
                    target=20.0, base=20.0, layers=("effektvakt",),
                    explanation="av", mode="off",
                )
            }
        )
        assert ("climate/set_hvac_mode", "climate.stue", "off") in app.mode_calls
        assert "climate.stue" in w.switched_off

    def test_setpoint_is_not_written_while_off(self):
        """Å skrive settpunkt til en avslått enhet sliter flash for intet."""
        app = FakeApp()
        w = SetpointWriter(app)
        w.apply(
            {
                "climate.stue": Resolution(
                    target=17.0, base=20.0, layers=("effektvakt",),
                    explanation="av", mode="off",
                )
            }
        )
        assert app.temperature_calls == []

    def test_off_is_written_once_not_every_tick(self):
        app = FakeApp()
        w = SetpointWriter(app)
        res = {
            "climate.stue": Resolution(
                target=20.0, base=20.0, layers=("effektvakt",),
                explanation="av", mode="off",
            )
        }
        w.apply(res)
        w.apply(res)
        w.apply(res)
        assert len(app.mode_calls) == 1

    def test_release_turns_it_back_on_before_writing_the_setpoint(self):
        """Rekkefølgen er poenget: grunnlinja må ha et sted å virke."""
        app = FakeApp()
        w = SetpointWriter(app)
        w.apply(
            {
                "climate.stue": Resolution(
                    target=20.0, base=20.0, layers=("effektvakt",),
                    explanation="av", mode="off",
                )
            }
        )
        app.order.clear()
        w.apply({"climate.stue": Resolution(target=20.0, base=20.0)})

        assert app.order[0][0] == "climate/set_hvac_mode"
        assert app.order[0][2] == "heat"
        assert app.order[1][0] == "climate/set_temperature"
        assert "climate.stue" not in w.switched_off

    def test_downgrade_from_off_to_a_nudge_turns_it_on_first(self):
        app = FakeApp()
        w = SetpointWriter(app)
        w.apply(
            {
                "climate.stue": Resolution(
                    target=20.0, base=20.0, layers=("effektvakt",),
                    explanation="av", mode="off",
                )
            }
        )
        app.order.clear()
        w.apply(
            {
                "climate.stue": Resolution(
                    target=17.0, base=20.0, layers=("effektvakt",),
                    explanation="senk",
                )
            }
        )
        assert app.order[0][2] == "heat"
        assert ("climate/set_temperature", "climate.stue", 17.0) in app.order
        assert "climate.stue" not in w.switched_off

    def test_never_turns_on_something_it_did_not_turn_off(self):
        app = FakeApp()
        w = SetpointWriter(app)
        # Holdt med en senking, aldri slått av.
        w.apply(
            {
                "climate.stue": Resolution(
                    target=17.0, base=20.0, layers=("effektvakt",),
                    explanation="senk",
                )
            }
        )
        app.order.clear()
        w.apply({"climate.stue": Resolution(target=20.0, base=20.0)})
        assert not any(c[0] == "climate/set_hvac_mode" for c in app.order)


def test_mode_off_constant_matches_the_resolver():
    """Verdien er protokoll mellom to moduler. Den skal ikke drive fra hverandre."""
    import effektvakt_resolver
    import effektvakt_writer

    assert effektvakt_writer.MODE_OFF == effektvakt_resolver.MODE_OFF
