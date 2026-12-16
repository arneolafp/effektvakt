"""Tests for the setpoint resolver."""

import pytest
from effektvakt_resolver import MODE_OFF, SetpointResolver


@pytest.fixture
def r():
    return SetpointResolver()


class TestUntouched:
    def test_no_requests_leaves_the_owner_alone(self, r):
        res = r.resolve("climate.stue", 21.0)
        assert res.untouched
        assert res.target == 21.0

    def test_releasing_the_last_layer_hands_it_back(self, r):
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        assert not r.resolve("climate.stue", 21.0).untouched
        r.release("effektvakt", "climate.stue")
        assert r.resolve("climate.stue", 21.0).untouched
        assert r.entities == ()


class TestLayers:
    def test_single_layer_shifts_the_base(self, r):
        r.request("effektvakt", "climate.stue", -3.0)
        assert r.resolve("climate.stue", 21.0).target == 18.0

    def test_offsets_add_up(self, r):
        r.request("pris", "climate.stue", -2.0)
        r.request("annet", "climate.stue", 1.0)
        assert r.resolve("climate.stue", 21.0).target == 20.0

    def test_base_moving_carries_through(self, r):
        """The base is read live, so a schedule change is picked up."""
        r.request("effektvakt", "climate.stue", -3.0)
        assert r.resolve("climate.stue", 21.0).target == 18.0
        assert r.resolve("climate.stue", 17.0).target == 14.0

    def test_layers_are_reported(self, r):
        r.request("pris", "climate.stue", -2.0)
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        assert r.resolve("climate.stue", 21.0).layers == ("effektvakt", "pris")

    def test_entities_are_independent(self, r):
        r.request("effektvakt", "climate.stue", -3.0)
        assert r.resolve("climate.gang", 21.0).untouched


class TestBinding:
    def test_a_binding_cut_cannot_be_undone_by_a_boost(self, r):
        """The whole point: a peak cut is a ceiling, not a vote."""
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        r.request("pris", "climate.stue", 5.0)
        assert r.resolve("climate.stue", 21.0).target == 18.0

    def test_a_binding_ceiling_subsumes_a_smaller_wish(self, r):
        """Price wants 19, the peak guard demands at most 18. 18 satisfies both."""
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        r.request("pris", "climate.stue", -2.0)
        assert r.resolve("climate.stue", 21.0).target == 18.0

    def test_a_deeper_ordinary_cut_goes_below_the_ceiling(self, r):
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        r.request("pris", "climate.stue", -6.0)
        assert r.resolve("climate.stue", 21.0).target == 15.0

    def test_two_ceilings_take_the_lower_and_do_not_stack(self, r):
        """A ceiling is not a contribution: -2 and -5 mean -5, never -7."""
        r.request("a", "climate.stue", -2.0, binding=True)
        r.request("b", "climate.stue", -5.0, binding=True)
        assert r.resolve("climate.stue", 21.0).target == 16.0


class TestFloor:
    def test_floor_clamps_the_result(self, r):
        r.request("effektvakt", "climate.stue", -10.0, floor=8.0)
        assert r.resolve("climate.stue", 12.0).target == 8.0

    def test_highest_floor_wins(self, r):
        """Merging loads with different limits must take the safest one."""
        r.request("a", "climate.vp", -10.0, floor=8.0)
        r.request("b", "climate.vp", -10.0, floor=16.0)
        assert r.resolve("climate.vp", 20.0).target == 16.0

    def test_floor_beats_a_binding_ceiling(self, r):
        r.request("effektvakt", "climate.vp", -6.0, binding=True, floor=16.0)
        assert r.resolve("climate.vp", 20.0).target == 16.0


class TestExplanation:
    def test_names_every_layer_and_the_result(self, r):
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        text = r.resolve("climate.stue", 21.0).explanation
        assert "21 grunnlinje" in text
        assert "effektvakt" in text and "bindende" in text
        assert text.endswith("= 18")

    def test_says_when_the_floor_decided(self, r):
        r.request("effektvakt", "climate.vp", -10.0, floor=16.0)
        assert "klemt mot gulv 16" in r.resolve("climate.vp", 20.0).explanation

    def test_untouched_says_so(self, r):
        assert "uendret" in r.resolve("climate.stue", 21.0).explanation


class TestLayerLifecycle:
    def test_release_layer_clears_every_entity(self, r):
        for room in ("stue", "gang", "bad"):
            r.request("effektvakt", f"climate.{room}", -3.0)
        r.request("pris", "climate.stue", -1.0)

        r.release_layer("effektvakt")

        assert r.entities == ("climate.stue",)
        assert r.layers_on("climate.stue") == ("pris",)

    def test_holds_reports_what_a_layer_is_keeping(self, r):
        r.request("effektvakt", "climate.stue", -3.0)
        assert r.holds("effektvakt", "climate.stue")
        assert not r.holds("pris", "climate.stue")

    def test_repeating_a_request_replaces_it(self, r):
        r.request("effektvakt", "climate.stue", -3.0)
        r.request("effektvakt", "climate.stue", -5.0)
        assert r.resolve("climate.stue", 21.0).target == 16.0
        assert r.layers_on("climate.stue") == ("effektvakt",)

    def test_releasing_an_unheld_entity_is_harmless(self, r):
        r.release("effektvakt", "climate.ukjent")
        assert r.entities == ()


class TestLadderOrdering:
    """Documents the rule the ladder builder in sensor.py sorts by.

    Grouping key is (priority, 0 for switch / 1 for climate). At equal
    priority a switch is shed before a heater, because turning off a charger
    costs nobody anything and a cold room does. Sorting on the type name
    instead put "climate" first, which was exactly backwards.
    """

    def test_switch_sorts_before_climate_at_equal_priority(self):
        keys = [(20, 1), (20, 0), (10, 1), (50, 0)]
        assert sorted(keys) == [(10, 1), (20, 0), (20, 1), (50, 0)]

    def test_priority_still_dominates_type(self):
        keys = [(30, 0), (20, 1)]
        assert sorted(keys)[0] == (20, 1)


class TestOffMode:
    """Et av-ønske er absolutt, og kan ikke oppheves av et varmere lag."""

    def test_off_sets_the_mode(self):
        r = SetpointResolver()
        r.request("effektvakt", "climate.stue", 0.0, binding=True, mode=MODE_OFF)
        res = r.resolve("climate.stue", 21.0)
        assert res.mode == MODE_OFF

    def test_target_survives_as_the_resume_value(self):
        """Enheten skal gjenopptas på noe. Settpunktet beholdes."""
        r = SetpointResolver()
        r.request("effektvakt", "climate.stue", 0.0, binding=True, mode=MODE_OFF)
        assert r.resolve("climate.stue", 21.0).target == pytest.approx(21.0)

    def test_a_warmer_layer_cannot_cancel_it(self):
        r = SetpointResolver()
        r.request("effektvakt", "climate.stue", 0.0, binding=True, mode=MODE_OFF)
        r.request("komfort", "climate.stue", 4.0)
        assert r.resolve("climate.stue", 21.0).mode == MODE_OFF

    def test_releasing_the_layer_clears_it(self):
        r = SetpointResolver()
        r.request("effektvakt", "climate.stue", 0.0, binding=True, mode=MODE_OFF)
        r.release("effektvakt", "climate.stue")
        assert r.resolve("climate.stue", 21.0).mode is None

    def test_a_plain_lowering_does_not_set_the_mode(self):
        r = SetpointResolver()
        r.request("effektvakt", "climate.stue", -3.0, binding=True)
        assert r.resolve("climate.stue", 21.0).mode is None

    def test_the_explanation_says_av_and_where_it_resumes(self):
        r = SetpointResolver()
        r.request("effektvakt", "climate.stue", 0.0, binding=True, mode=MODE_OFF)
        text = r.resolve("climate.stue", 21.0).explanation
        assert "= av (effektvakt)" in text
        assert "gjenopptas på 21" in text
