"""Tests for PeakGuard (effektvakt)."""

from datetime import datetime, timedelta, timezone

import pytest

from effektvakt_peak_guard import PeakGuard
from effektvakt_resolver import SetpointResolver
from effektvakt_writer import SetpointWriter

TZ = timezone(timedelta(hours=2))


class FakeApp:
    """Minimal stand-in for the AppDaemon Hass API."""

    def __init__(self, states: dict, attributes: dict | None = None) -> None:
        self.states = states
        self.attributes = attributes or {}
        self.calls: list[tuple] = []
        self.published: list[tuple] = []

    def get_state(self, entity, attribute=None, **kwargs):
        if attribute:
            return self.attributes.get((entity, attribute))
        return self.states.get(entity, "unknown")

    def set_ladder(self, entity, stages, state="1"):
        self.states[entity] = state
        self.attributes[(entity, "stages")] = stages

    def turn_on(self, entity, **kwargs):
        self.calls.append(("turn_on", entity))
        self.states[entity] = "on"

    def turn_off(self, entity, **kwargs):
        self.calls.append(("turn_off", entity))
        self.states[entity] = "off"

    def call_service(self, service, **kwargs):
        entity = kwargs.get("entity_id")
        temperature = kwargs.get("temperature")
        self.calls.append((service, entity, temperature))
        self.attributes[(entity, "temperature")] = temperature

    def set_state(self, entity, **kwargs):
        self.published.append((entity, kwargs))
        self.states[entity] = kwargs.get("state")


@pytest.fixture
def states():
    return {
        "input_boolean.effektvakt_aktiv": "on",
        "sensor.effektvakt_grense": "4.5",
        "sensor.effekt_denne_timen": "0.0",
        "sensor.active_power_import_q1_q4": "2000",
        "switch.ladet": "on",
        "switch.vvb": "on",
        "sensor.ladet_power": "1400",
        "climate.vk_stue": "heat",
        "input_number.stue_sp": "21",
        "input_number.effektvakt_reduksjon": "3",
    }


@pytest.fixture
def attributes():
    return {("climate.vk_stue", "temperature"): 21.0}


@pytest.fixture
def config():
    return {
        "power_entity": "sensor.active_power_import_q1_q4",
        "hour_energy_entity": "sensor.effekt_denne_timen",
        "limit_entity": "sensor.effektvakt_grense",
        "enabled_entity": "input_boolean.effektvakt_aktiv",
        "restore_margin_kwh": 0.3,
        "min_shed_seconds": 300,
        "settle_seconds": 60,
        "stages": [
            {
                "name": "Elbillader",
                "type": "switch",
                "entity": "switch.ladet",
                "power_entity": "sensor.ladet_power",
                "power_kw": 3.6,
            },
            {"name": "VVB", "type": "switch", "entity": "switch.vvb", "power_kw": 2.0},
            {
                "name": "Gulvvarme",
                "type": "climate",
                "entities": ["climate.vk_stue"],
                "power_kw": 1.5,
                "reduce_degrees": "input_number.effektvakt_reduksjon",
                "min_temp": 10,
                "setpoints": {"climate.vk_stue": "input_number.stue_sp"},
            },
        ],
    }


def guard(states, attributes, config):
    app = FakeApp(states, attributes)
    return PeakGuard(app, config, SetpointResolver()), app


def target_for(g, entity, base):
    """What the resolver says the entity should be at, given its base."""
    return g.resolver.resolve(entity, base).target


class TestProjection:
    def test_projects_rest_of_hour(self, states, attributes, config):
        g, _ = guard(states, attributes, config)
        states["sensor.effekt_denne_timen"] = "1.0"
        states["sensor.active_power_import_q1_q4"] = "4000"
        # 15 minutes in: 1.0 kWh used + 4 kW * 0.75 h = 4.0
        assert g.projected_kwh(datetime(2026, 1, 5, 18, 15, tzinfo=TZ)) == pytest.approx(4.0)

    def test_late_in_hour_projection_is_mostly_measured(self, states, attributes, config):
        g, _ = guard(states, attributes, config)
        states["sensor.effekt_denne_timen"] = "4.0"
        states["sensor.active_power_import_q1_q4"] = "6000"
        # 5 minutes left: 4.0 + 6 * 1/12 = 4.5, not 10
        assert g.projected_kwh(datetime(2026, 1, 5, 18, 55, tzinfo=TZ)) == pytest.approx(4.5)

    def test_hours_remaining_never_collapses_to_zero(self, states, attributes, config):
        g, _ = guard(states, attributes, config)
        assert g.hours_remaining(datetime(2026, 1, 5, 18, 59, 59, tzinfo=TZ)) > 0


class TestShedding:
    def test_sheds_charger_first(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        assert ("turn_off", "switch.ladet") in app.calls
        assert ("turn_off", "switch.vvb") not in app.calls
        assert g.is_shed("switch.ladet")

    def test_sheds_one_stage_per_tick(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)

        g.update(now)
        # Still over, but inside the settle window — no second cut yet
        g.update(now + timedelta(seconds=20))
        assert [c for c in app.calls if c[0] == "turn_off"] == [("turn_off", "switch.ladet")]

        # After the settle window the next stage goes
        g.update(now + timedelta(seconds=90))
        assert ("turn_off", "switch.vvb") in app.calls

    def test_skips_already_off_stage_without_burning_a_tick(self, states, attributes, config):
        states["switch.ladet"] = "off"
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"

        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        # Charger was already off, so VVB is cut in the same tick
        assert ("turn_off", "switch.vvb") in app.calls

    def test_climate_stage_reduces_setpoint(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"

        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        assert g.resolver.holds("effektvakt", "climate.vk_stue")
        assert target_for(g, "climate.vk_stue", 21.0) == 18.0

    def test_climate_reduction_respects_min_temp(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        states["input_number.stue_sp"] = "11"
        states["input_number.effektvakt_reduksjon"] = "5"
        attributes[("climate.vk_stue", "temperature")] = 11.0
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"

        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        assert target_for(g, "climate.vk_stue", 11.0) == 10.0

    def test_no_shedding_when_under_limit(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "2000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        assert not any(c[0] == "turn_off" for c in app.calls)


class TestReassert:
    def test_holds_shed_switch_down_if_something_turns_it_on(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(now)

        # Another automation flips it back on
        states["switch.ladet"] = "on"
        g.update(now + timedelta(seconds=20))
        assert app.calls.count(("turn_off", "switch.ladet")) == 2


class TestRestore:
    def test_restores_when_headroom_returns(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(now)
        assert g.is_shed("switch.ladet")

        # Big load disappears; charger draws 1.4 kW measured
        states["sensor.active_power_import_q1_q4"] = "500"
        states["sensor.effekt_denne_timen"] = "0.2"
        g.update(now + timedelta(seconds=400))

        assert ("turn_on", "switch.ladet") in app.calls
        assert not g.is_shed("switch.ladet")

    def test_holds_shed_for_minimum_time(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(now)

        states["sensor.active_power_import_q1_q4"] = "500"
        g.update(now + timedelta(seconds=120))  # past settle, inside min_shed
        assert not any(c[0] == "turn_on" for c in app.calls)

    def test_does_not_restore_when_load_would_not_fit(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(now)

        # Headroom is only 0.9 kWh; restoring 1.4 kW for ~0.9 h does not fit
        states["sensor.active_power_import_q1_q4"] = "3500"
        g.update(now + timedelta(seconds=400))
        assert not any(c[0] == "turn_on" for c in app.calls)

    def test_restore_uses_live_setpoint_not_stale_snapshot(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        g, app = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(now)
        assert g.is_shed("climate.vk_stue")

        # The heating blueprint raises the room setpoint while we hold it down
        states["input_number.stue_sp"] = "23"
        states["sensor.active_power_import_q1_q4"] = "200"
        g.update(now + timedelta(seconds=400))

        # Released: the room is the blueprint's again, at whatever it now says
        assert not g.resolver.holds("effektvakt", "climate.vk_stue")
        assert g.resolve_targets()["climate.vk_stue"].untouched


class TestStagePower:
    def test_prefers_measured_over_configured(self, states, attributes, config):
        g, _ = guard(states, attributes, config)
        charger = g.stages[0]
        # Configured 3.6 kW, but the meter says 1.4
        assert g.stage_power_kw(charger) == pytest.approx(1.4)

    def test_remembers_measured_value_while_shed(self, states, attributes, config):
        g, _ = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(now)

        states["sensor.ladet_power"] = "0"  # switched off, draws nothing now
        assert g.stage_power_kw(g.stages[0]) == pytest.approx(1.4)

    def test_falls_back_to_configured_without_sensor(self, states, attributes, config):
        g, _ = guard(states, attributes, config)
        assert g.stage_power_kw(g.stages[1]) == pytest.approx(2.0)

    def test_unavailable_sensor_does_not_read_as_zero(self, states, attributes, config):
        states["sensor.ladet_power"] = "unavailable"
        g, _ = guard(states, attributes, config)
        assert g.stage_power_kw(g.stages[0]) == pytest.approx(3.6)


class TestDisabled:
    def test_releases_everything_when_switched_off(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(now)
        assert g.is_shed("switch.ladet")

        states["input_boolean.effektvakt_aktiv"] = "off"
        g.update(now + timedelta(seconds=30))

        assert ("turn_on", "switch.ladet") in app.calls
        assert not g.is_shed("switch.ladet")

    def test_no_limit_sensor_means_no_control(self, states, attributes, config):
        states["sensor.effektvakt_grense"] = "unknown"
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        assert not any(c[0] == "turn_off" for c in app.calls)


class TestPublish:
    """AppDaemon drops falsy kwargs, so `state` must never be a bare 0."""

    def test_state_is_non_empty_string_when_nothing_shed(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "1000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        entity, kwargs = app.published[-1]
        assert entity == "sensor.effektvakt_status"
        assert kwargs["state"] == "0"
        assert isinstance(kwargs["state"], str)
        assert kwargs["state"], "falsy state would be dropped and HA answers 400"

    def test_state_counts_shed_stages(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "7000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        _, kwargs = app.published[-1]
        assert kwargs["state"] == "1"
        assert kwargs["attributes"]["shed"] == ["Elbillader"]

    def test_publishes_the_numbers_the_dashboard_reads(self, states, attributes, config):
        g, app = guard(states, attributes, config)
        states["sensor.effekt_denne_timen"] = "0.5"
        states["sensor.active_power_import_q1_q4"] = "2000"
        g.update(datetime(2026, 1, 5, 18, 20, tzinfo=TZ))

        _, kwargs = app.published[-1]
        attrs = kwargs["attributes"]
        assert attrs["limit_kwh"] == 4.5
        assert attrs["used_this_hour_kwh"] == 0.5
        assert attrs["power_kw"] == 2.0
        assert attrs["minutes_remaining"] == 40


LADDER = "sensor.effektvakt_trapp"


def ladder_config(config):
    config = dict(config)
    config["ladder_entity"] = LADDER
    return config


class TestLadderFromIntegration:
    """The UI-built ladder replaces the apps.yaml one, but never removes it."""

    def test_falls_back_to_yaml_when_entity_missing(self, states, attributes, config):
        g, _ = guard(states, attributes, ladder_config(config))
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        assert [s.name for s in g.stages] == ["Elbillader", "VVB", "Gulvvarme"]

    def test_falls_back_when_entity_unavailable(self, states, attributes, config):
        g, app = guard(states, attributes, ladder_config(config))
        app.states[LADDER] = "unavailable"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        assert [s.name for s in g.stages] == ["Elbillader", "VVB", "Gulvvarme"]

    def test_adopts_published_ladder(self, states, attributes, config):
        g, app = guard(states, attributes, ladder_config(config))
        app.set_ladder(LADDER, [
            {"name": "Lader", "type": "switch", "entities": ["switch.ladet"],
             "power_kw": 3.6, "power_entities": ["sensor.ladet_power"]},
            {"name": "Varme", "type": "climate", "entities": ["climate.vk_stue"],
             "power_kw": 1.5, "reduce_degrees": 3, "min_temp": 10,
             "setpoints": {"climate.vk_stue": "input_number.stue_sp"}},
        ], state="2")

        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        assert [s.name for s in g.stages] == ["Lader", "Varme"]
        assert g.stages[0].power_entities == ["sensor.ladet_power"]
        assert g.stages[1].setpoints == {"climate.vk_stue": "input_number.stue_sp"}

    def test_empty_ladder_is_honoured_when_entity_is_live(self, states, attributes, config):
        """Deleting every load in the UI means shed nothing — not fall back."""
        g, app = guard(states, attributes, ladder_config(config))
        app.set_ladder(LADDER, [], state="0")
        states["sensor.active_power_import_q1_q4"] = "9000"

        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        assert g.stages == []
        assert not any(c[0] == "turn_off" for c in app.calls)

    def test_editing_the_ladder_releases_held_loads(self, states, attributes, config):
        """A switch we turned off must not be stranded when its stage vanishes."""
        g, app = guard(states, attributes, ladder_config(config))
        app.set_ladder(LADDER, [
            {"name": "Lader", "type": "switch", "entities": ["switch.ladet"], "power_kw": 3.6},
        ], state="1")
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(now)
        assert g.is_shed("switch.ladet")

        # User removes the charger from the ladder entirely
        app.set_ladder(LADDER, [
            {"name": "VVB", "type": "switch", "entities": ["switch.vvb"], "power_kw": 2.0},
        ], state="1")
        g.update(now + timedelta(seconds=20))

        assert ("turn_on", "switch.ladet") in app.calls
        assert not g.is_shed("switch.ladet")

    def test_unchanged_ladder_is_not_rebuilt(self, states, attributes, config):
        """Re-reading the same ladder must not release loads every tick."""
        g, app = guard(states, attributes, ladder_config(config))
        app.set_ladder(LADDER, [
            {"name": "Lader", "type": "switch", "entities": ["switch.ladet"], "power_kw": 3.6},
        ], state="1")
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(now)
        g.update(now + timedelta(seconds=20))

        assert g.is_shed("switch.ladet")
        assert not any(c[0] == "turn_on" for c in app.calls)

    def test_status_reports_the_ladder_and_its_source(self, states, attributes, config):
        g, app = guard(states, attributes, ladder_config(config))
        app.set_ladder(LADDER, [
            {"name": "Lader", "type": "switch", "entities": ["switch.ladet"], "power_kw": 3.6},
        ], state="1")
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        _, kwargs = app.published[-1]
        assert kwargs["attributes"]["ladder_source"] == LADDER
        assert kwargs["attributes"]["ladder"][0]["name"] == "Lader"
        assert kwargs["attributes"]["ladder"][0]["entities"] == ["switch.ladet"]


class TestResolverIntegration:
    """The guard states what it needs; the resolver decides and explains."""

    def test_holding_follows_a_moving_base(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        g, _ = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        # Base 21 -> 18. The schedule drops the room to 17; the cut follows.
        assert target_for(g, "climate.vk_stue", 21.0) == 18.0
        assert target_for(g, "climate.vk_stue", 17.0) == 14.0

    def test_the_cut_is_binding(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        g, _ = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        # Another layer wanting it warmer cannot undo a peak cut
        g.resolver.request("pris", "climate.vk_stue", 4.0)
        assert target_for(g, "climate.vk_stue", 21.0) == 18.0

    def test_disabling_the_guard_releases_every_room(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        g, _ = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(now)
        assert g.resolver.holds("effektvakt", "climate.vk_stue")

        states["input_boolean.effektvakt_aktiv"] = "off"
        g.update(now + timedelta(seconds=30))
        assert not g.resolver.holds("effektvakt", "climate.vk_stue")

    def test_status_explains_each_room(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        _, kwargs = app.published[-1]
        forklaring = kwargs["attributes"]["setpoint"]["climate.vk_stue"]
        assert "21 grunnlinje" in forklaring
        assert "effektvakt" in forklaring
        assert forklaring.endswith("= 18")

    def test_guard_no_longer_writes_to_climate_itself(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        assert not any(c[0] == "climate/set_temperature" for c in app.calls)


class TestUnavailableEntities:
    """A dead device frees no power, and must not absorb the guard's attention."""

    def test_unavailable_switch_is_skipped_for_the_next_stage(self, states, attributes, config):
        states["switch.ladet"] = "unavailable"
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"

        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        # The charger is gone, so VVB is cut in the same tick rather than
        # burning the settle window on a device that draws nothing.
        assert ("turn_off", "switch.ladet") not in app.calls
        assert ("turn_off", "switch.vvb") in app.calls

    def test_unavailable_climate_is_not_held(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        states["climate.vk_stue"] = "unavailable"
        g, _ = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"

        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        assert not g.resolver.holds("effektvakt", "climate.vk_stue")

    def test_unavailable_climate_is_not_written_to(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        states["climate.vk_stue"] = "unavailable"
        g, _ = guard(states, attributes, config)
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        assert "climate.vk_stue" not in g.resolve_targets()

    def test_status_names_what_is_offline(self, states, attributes, config):
        states["climate.vk_stue"] = "unavailable"
        g, app = guard(states, attributes, config)
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        _, kwargs = app.published[-1]
        gulvvarme = [t for t in kwargs["attributes"]["ladder"] if t["name"] == "Gulvvarme"][0]
        assert gulvvarme["unavailable_entities"] == ["climate.vk_stue"]

    def test_a_returning_device_is_used_again(self, states, attributes, config):
        states["switch.ladet"] = "unavailable"
        g, app = guard(states, attributes, config)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(now)
        assert ("turn_off", "switch.ladet") not in app.calls

        # Zigbee comes back
        states["switch.ladet"] = "on"
        g.stages[0].shed = False
        g.update(now + timedelta(seconds=90))
        assert ("turn_off", "switch.ladet") in app.calls


class TestHonestAccounting:
    """Steg 2: vakten slutter å tro at et settpunktskriv er et effektkutt.

    Oppstillingen er installasjonens tilstand 8. november 2026 kl. 12:03, da vakten
    rapporterte åtte kuttede trinn og bokførte 10,94 kW mens reell styrbar
    takhøyde var 1,34.
    """

    def test_no_op_cut_does_not_mark_the_stage_shed(self, states, attributes, config):
        """Et trinn som alt er av skal ikke bokføres som kuttet."""
        states["switch.ladet"] = "off"
        states["sensor.ladet_power"] = "0"
        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        lader = next(s for s in g.stages if s.name == "Elbillader")
        assert not lader.shed, "allerede av er ikke et kutt"

    def test_idle_climate_is_not_counted_as_savings(self, states, attributes, config):
        """Rommet ligger over settpunkt og trekker ingenting."""
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        states["sensor.ladet_power"] = "0"
        states["sensor.vk_stue_power"] = "0"
        attributes[("climate.vk_stue", "current_temperature")] = 22.3
        attributes[("climate.vk_stue", "hvac_action")] = "idle"
        config["stages"][2]["power_entities"] = ["sensor.vk_stue_power"]

        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        _, kwargs = app.published[-1]
        assert kwargs["attributes"]["controllable_kw"] == 0.0
        trapp = {row["name"]: row for row in kwargs["attributes"]["ladder"]}
        assert trapp["Gulvvarme"]["reason"] == "i ro"
        assert not trapp["Gulvvarme"]["shed"]

    def test_status_reports_what_it_can_and_cannot_touch(
        self, states, attributes, config
    ):
        attributes[("climate.vk_stue", "current_temperature")] = 21.5
        config["stages"].append(
            {
                "name": "Varmepumpe",
                "type": "climate",
                "entities": ["climate.vp"],
                "power_entity": "sensor.vp_power",
                "power_kw": 1.2,
                "observe_only": True,
            }
        )
        states["climate.vp"] = "heat"
        states["sensor.vp_power"] = "1150"

        g, app = guard(states, attributes, config)
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        _, kwargs = app.published[-1]
        assert kwargs["attributes"]["committed_kw"] == pytest.approx(1.15)
        trapp = {row["name"]: row for row in kwargs["attributes"]["ladder"]}
        assert trapp["Varmepumpe"]["reason"] == "bare målt"
        assert "handling" not in trapp["Varmepumpe"], "pumpa skal aldri kuttes"

    def test_observe_only_load_is_never_shed(self, states, attributes, config):
        config["stages"].insert(
            0,
            {
                "name": "Varmepumpe",
                "type": "switch",
                "entity": "switch.vp",
                "power_entity": "sensor.vp_power",
                "power_kw": 1.2,
                "observe_only": True,
            },
        )
        states["switch.vp"] = "on"
        states["sensor.vp_power"] = "1150"

        g, app = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "20000"
        for minute in range(0, 12, 2):
            g.update(datetime(2026, 1, 5, 18, minute, tzinfo=TZ))

        assert ("turn_off", "switch.vp") not in app.calls
        pumpe = next(s for s in g.stages if s.name == "Varmepumpe")
        assert not pumpe.shed


class TestRestoreNoLongerStalls:
    """Den store lasten skal ikke blokkere gjenoppretting av de små.

    8. november sto syv trinn kuttet med 7,5 kW ledig, fordi stuas 3,4 kW
    ikke fikk plass i takhøyden og `_restore_last` gjorde `return`.
    """

    def test_small_stage_comes_back_when_the_big_one_cannot(
        self, states, attributes, config
    ):
        config["stages"] = [
            {
                "name": "Stor last",
                "type": "switch",
                "entity": "switch.stor",
                "power_kw": 6.0,
            },
            {
                "name": "Liten last",
                "type": "switch",
                "entity": "switch.liten",
                "power_kw": 0.2,
            },
        ]
        states["switch.stor"] = "on"
        states["switch.liten"] = "on"

        g, app = guard(states, attributes, config)

        # Kutt begge mens timen er trang.
        states["sensor.active_power_import_q1_q4"] = "20000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        g.update(datetime(2026, 1, 5, 18, 2, tzinfo=TZ))
        assert all(s.shed for s in g.stages), "begge skal være kuttet"

        # Timen letner, men ikke nok til å romme den store.
        states["sensor.active_power_import_q1_q4"] = "2000"
        states["sensor.effekt_denne_timen"] = "3.3"
        g.update(datetime(2026, 1, 5, 18, 40, tzinfo=TZ))

        stor = next(s for s in g.stages if s.name == "Stor last")
        liten = next(s for s in g.stages if s.name == "Liten last")
        assert stor.shed, "6 kW passer ikke i takhøyden"
        assert not liten.shed, "0,2 kW passer, og skal ikke blokkeres av den store"

    def test_min_shed_on_one_stage_does_not_block_another(
        self, states, attributes, config
    ):
        config["stages"] = [
            {"name": "A", "type": "switch", "entity": "switch.a", "power_kw": 0.2},
            {"name": "B", "type": "switch", "entity": "switch.b", "power_kw": 0.2},
        ]
        states["switch.a"] = "on"
        states["switch.b"] = "on"
        g, app = guard(states, attributes, config)

        states["sensor.active_power_import_q1_q4"] = "20000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        g.update(datetime(2026, 1, 5, 18, 2, tzinfo=TZ))

        # A ble kuttet 18:00, B 18:02. Ved 18:06 er B først i LIFO, men har
        # bare stått 240 s av 300. A har stått 360 s.
        states["sensor.active_power_import_q1_q4"] = "1000"
        g.update(datetime(2026, 1, 5, 18, 6, tzinfo=TZ))

        a = next(s for s in g.stages if s.name == "A")
        assert not a.shed, "A har stått min_shed og skal slippes"


class TestVerbLadderInPractice:
    """Kaldstarten: installasjonen på 10 grader, «Hjemme» setter 20."""

    def _cold(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        states["sensor.ladet_power"] = "0"
        states["input_number.stue_sp"] = "20"
        states["sensor.vk_stue_power"] = "3500"
        attributes[("climate.vk_stue", "temperature")] = 20.0
        attributes[("climate.vk_stue", "current_temperature")] = 10.0
        attributes[("climate.vk_stue", "hvac_action")] = "heating"
        config["stages"][2]["power_entities"] = ["sensor.vk_stue_power"]
        config["stages"][2]["min_temp"] = 10
        return guard(states, attributes, config)

    def test_cold_room_is_switched_off_not_nudged(self, states, attributes, config):
        g, app = self._cold(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        res = g.resolver.resolve("climate.vk_stue", 20.0)
        assert res.mode == "off", "en senking til 17 stopper ingenting på 10 grader"
        stue = next(s for s in g.stages if s.name == "Gulvvarme")
        assert stue.cut_action == "av"

    def test_warm_room_is_nudged_not_switched_off(self, states, attributes, config):
        g, app = self._cold(states, attributes, config)
        attributes[("climate.vk_stue", "current_temperature")] = 21.0
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        res = g.resolver.resolve("climate.vk_stue", 20.0)
        assert res.mode is None, "rommet er over settpunkt, senking biter"
        assert res.target == pytest.approx(17.0)

    def test_an_off_hold_is_released_before_frost(self, states, attributes, config):
        """Frostgrensen gjelder uansett hva prognosen sier."""
        g, app = self._cold(states, attributes, config)
        g.max_off_seconds = 600
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        stue = next(s for s in g.stages if s.name == "Gulvvarme")
        assert stue.shed and stue.cut_action == "av"

        # Timen er fortsatt like trang, men holdet har vart for lenge.
        g.update(datetime(2026, 1, 5, 18, 11, tzinfo=TZ))
        assert not stue.shed, "av-hold skal slippes selv når timen er trang"
        assert g.resolver.resolve("climate.vk_stue", 20.0).mode is None

    def test_a_lowered_setpoint_is_not_force_released(
        self, states, attributes, config
    ):
        """Et senket settpunkt er frostsikkert og trenger ingen grense."""
        g, app = self._cold(states, attributes, config)
        attributes[("climate.vk_stue", "current_temperature")] = 21.0
        g.max_off_seconds = 600
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        stue = next(s for s in g.stages if s.name == "Gulvvarme")
        assert stue.shed and stue.cut_action == "senk"

        g.update(datetime(2026, 1, 5, 18, 11, tzinfo=TZ))
        assert stue.shed, "en senking kan stå"

    def test_switch_loads_are_not_force_released(self, states, attributes, config):
        """Laderen skal ikke slippes av en frostgrense den ikke angår."""
        g, app = guard(states, attributes, config)
        g.max_off_seconds = 600
        states["sensor.active_power_import_q1_q4"] = "20000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))
        lader = next(s for s in g.stages if s.name == "Elbillader")
        assert lader.shed

        g.update(datetime(2026, 1, 5, 18, 11, tzinfo=TZ))
        assert lader.shed, "en bryter har ingen frostsikring å miste"


class TestExternalRegulator:
    """Badet: termostaten står i gangen, og settpunktet eies av
    `bad_varme.yaml`.

    Scenarioet bruker stua som stand-in, fordi riggen alt har den koblet
    opp. Poenget er ikke rommet, men at de to feltene endrer utfallet.
    """

    def _rigged(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        states["sensor.ladet_power"] = "0"
        states["input_number.stue_sp"] = "20"
        states["sensor.vk_stue_power"] = "3500"
        attributes[("climate.vk_stue", "temperature")] = 20.0
        attributes[("climate.vk_stue", "hvac_action")] = "heating"
        config["stages"][2]["power_entities"] = ["sensor.vk_stue_power"]
        config["stages"][2]["min_temp"] = 10
        return config

    def test_temperature_is_read_from_the_configured_source(
        self, states, attributes, config
    ):
        """De to kildene er satt til å være uenige, og verbet skiller dem.

        Termostaten melder 10 grader — det ville gitt `av`. Den konfigurerte
        sensoren melder 21, som er over settpunkt, og da biter en senking.
        Blir utfallet en senking, ble sensoren lest.
        """
        self._rigged(states, attributes, config)
        attributes[("climate.vk_stue", "current_temperature")] = 10.0
        states["sensor.stue_termometer"] = "21.0"
        config["stages"][2]["temp_entity"] = "sensor.stue_termometer"

        g, _ = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        res = g.resolver.resolve("climate.vk_stue", 20.0)
        assert res.mode is None, "sensoren sier 21, og da biter en senking"
        assert res.target == pytest.approx(17.0)

    def test_an_unreadable_source_is_unknown_not_cold(self, states, attributes, config):
        """En sensor som ikke kan leses må bli None, ikke 0,0.

        Ble den 0,0, ville registeret trodd rommet lå under gulvet og
        avvist lasten med `under_gulv` — altså nektet å kutte et rom som
        egentlig er varmt.
        """
        self._rigged(states, attributes, config)
        attributes[("climate.vk_stue", "current_temperature")] = 21.0
        config["stages"][2]["temp_entity"] = "sensor.finnes_ikke"

        g, _ = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        stue = next(s for s in g.stages if s.name == "Gulvvarme")
        assert stue.shed, "ukjent temperatur skal ikke blokkere et kutt"

    def test_an_external_setpoint_is_cut_with_hvac_off(
        self, states, attributes, config
    ):
        """Samme varme rom som ellers får en senking, kuttes nå med av.

        21 grader mot settpunkt 20: en senking til 17 ville bitt. Den blir
        likevel ikke valgt, fordi eieren av settpunktet skriver sitt eget
        tilbake innen minuttet.
        """
        self._rigged(states, attributes, config)
        attributes[("climate.vk_stue", "current_temperature")] = 21.0
        config["stages"][2]["external_setpoint"] = True

        g, _ = guard(states, attributes, config)
        states["sensor.active_power_import_q1_q4"] = "9000"
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        assert g.resolver.resolve("climate.vk_stue", 20.0).mode == "off"
        stue = next(s for s in g.stages if s.name == "Gulvvarme")
        assert stue.cut_action == "av"

    def test_the_published_ladder_carries_both_fields(
        self, states, attributes, config
    ):
        """Den levende veien: trappa kommer fra integrasjonens sensor.

        Uten dette virker feltene bare fra apps.yaml, og installasjonen styres fra
        UI-et.
        """
        self._rigged(states, attributes, config)
        config["ladder_entity"] = "sensor.effektvakt_trapp"
        g, app = guard(states, attributes, config)
        app.set_ladder(
            "sensor.effektvakt_trapp",
            [
                {
                    "name": "VK bad",
                    "type": "climate",
                    "entities": ["climate.vk_bad"],
                    "power_kw": 0.54,
                    "min_temp": 18,
                    "temp_entity": "sensor.bad_temperatur",
                    "external_setpoint": True,
                }
            ],
        )
        g.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ))

        bad = next(s for s in g.stages if s.name == "VK bad")
        assert bad.temp_entity == "sensor.bad_temperatur"
        assert bad.external_setpoint is True


class TestLadderEditReleasesAClimateLoad:
    """Stua 8. november: vakten holdt den på 19, trappa ble endret i UI-et,
    holdet ble sluppet — og 22 ble aldri skrevet tilbake.

    Rommet ble stående parkert på 19 uten at noe holdt det der. De eksisterende
    trappeendringstestene dekker bare brytere, der `turn_on` er hele
    gjenopprettingen. En klimalast må få grunnlinja skrevet, og det skjer i
    writeren — altså utenfor vakten. Derfor kobles de sammen her, slik
    `coordinator._async_tick` gjør det.
    """

    def _rigged(self, states, attributes, config):
        states["switch.ladet"] = "off"
        states["switch.vvb"] = "off"
        states["sensor.ladet_power"] = "0"
        states["input_number.stue_sp"] = "22"
        states["sensor.vk_stue_power"] = "3500"
        attributes[("climate.vk_stue", "temperature")] = 22.0
        attributes[("climate.vk_stue", "current_temperature")] = 21.7
        attributes[("climate.vk_stue", "hvac_action")] = "heating"
        return ladder_config(config)

    @staticmethod
    def _varme(min_temp=10):
        return {
            "name": "Varme",
            "type": "climate",
            "entities": ["climate.vk_stue"],
            "power_kw": 3.5,
            "power_entities": ["sensor.vk_stue_power"],
            "reduce_degrees": 3,
            "min_temp": min_temp,
            "setpoints": {"climate.vk_stue": "input_number.stue_sp"},
        }

    def test_a_reshed_after_a_ladder_edit_is_still_booked_as_shed(
        self, states, attributes, config
    ):
        """Invarianten: ligger det et ønske på rommet, er trinnet kuttet.

        Etter trappeendringen kutter vakten på nytt — timen er like trang.
        Men settpunktet står alt på 19, så `_hold` svarer «ingenting endret
        seg», og `stage.shed` ble stående False. Et trinn som ikke er bokført
        som kuttet blir aldri gjenopprettet, og rommet står igjen på 19 med
        et bindende ønske ingen vet om.
        """
        g, app = guard(states, attributes, self._rigged(states, attributes, config))
        writer = SetpointWriter(app)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)

        def tick(moment):
            g.update(moment)
            writer.apply(g.resolve_targets())

        app.set_ladder(LADDER, [self._varme()], state="1")
        states["sensor.active_power_import_q1_q4"] = "9000"
        tick(now)
        assert ("climate/set_temperature", "climate.vk_stue", 19.0) in app.calls

        # Brukeren endrer lasten i UI-et mens holdet står. Timen er like
        # trang, så vakten skal kutte på nytt — og bokføre det.
        app.set_ladder(LADDER, [self._varme(min_temp=18)], state="1")
        tick(now + timedelta(seconds=20))
        assert g.resolver.holds("effektvakt", "climate.vk_stue")
        assert g.is_shed("climate.vk_stue"), (
            "et rom med et ønske på seg må være bokført som kuttet"
        )

        # Timen løsner. Nå skal rommet tilbake til 22.
        states["sensor.active_power_import_q1_q4"] = "500"
        states["sensor.vk_stue_power"] = "0"
        for minute in range(1, 8):
            tick(now + timedelta(minutes=minute))

        assert not g.is_shed("climate.vk_stue")
        assert not g.resolver.holds("effektvakt", "climate.vk_stue")
        assert app.calls[-1] == ("climate/set_temperature", "climate.vk_stue", 22.0)
