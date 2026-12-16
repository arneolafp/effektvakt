"""Tests for the measurement logic that replaced the YAML helper chain."""

from datetime import datetime, timedelta, timezone

import pytest
from effektvakt_metering import (
    STEP_5,
    DayPeak,
    MonthlyPeaks,
    OvershootLearner,
    STEP_10,
    STEP_AUTO,
    HourlyEnergy,
    PowerSmoother,
    complete_days,
    daily_peaks_from_hours,
    headroom_for_today,
    resolve_ceiling,
    resolve_limit,
)

TZ = timezone(timedelta(hours=2))


class TestResolveLimit:
    def test_explicit_steps_minus_margin(self):
        now = datetime(2026, 1, 5, 12, 0, tzinfo=TZ)
        assert resolve_limit(STEP_5, 0.5, now) == 4.5
        assert resolve_limit(STEP_10, 0.5, now) == 9.5

    def test_auto_picks_5_in_summer_and_10_in_winter(self):
        assert resolve_limit(STEP_AUTO, 0.5, datetime(2026, 7, 1, tzinfo=TZ)) == 4.5
        assert resolve_limit(STEP_AUTO, 0.5, datetime(2026, 1, 1, tzinfo=TZ)) == 9.5

    def test_auto_boundaries_are_april_and_october(self):
        assert resolve_limit(STEP_AUTO, 0.0, datetime(2026, 3, 31, tzinfo=TZ)) == 10.0
        assert resolve_limit(STEP_AUTO, 0.0, datetime(2026, 4, 1, tzinfo=TZ)) == 5.0
        assert resolve_limit(STEP_AUTO, 0.0, datetime(2026, 9, 30, tzinfo=TZ)) == 5.0
        assert resolve_limit(STEP_AUTO, 0.0, datetime(2026, 10, 1, tzinfo=TZ)) == 10.0

    def test_margin_can_never_drive_the_limit_to_zero(self):
        now = datetime(2026, 7, 1, tzinfo=TZ)
        assert resolve_limit(STEP_5, 99.0, now) == 0.5


class TestPowerSmoother:
    def test_mean_of_window(self):
        s = PowerSmoother(window_seconds=120)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        for i, watts in enumerate([1000, 2000, 3000]):
            s.add(now + timedelta(seconds=i * 10), watts)
        assert s.mean() == pytest.approx(2000.0)

    def test_old_samples_fall_out(self):
        s = PowerSmoother(window_seconds=60)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        s.add(now, 9000)
        s.add(now + timedelta(seconds=90), 1000)
        assert s.sample_count == 1
        assert s.mean() == pytest.approx(1000.0)

    def test_a_single_spike_barely_moves_a_full_window(self):
        s = PowerSmoother(window_seconds=120)
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        for i in range(12):
            s.add(now + timedelta(seconds=i * 10), 2000)
        s.add(now + timedelta(seconds=120), 20000)
        # A lone 20 kW blip lifts the mean by well under half
        assert s.mean() < 3600

    def test_empty_returns_default(self):
        assert PowerSmoother().mean(default=123.0) == 123.0


class TestHourlyEnergy:
    def test_first_update_only_starts_the_clock(self):
        e = HourlyEnergy()
        assert e.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ), 5000) == 0.0

    def test_integrates_power_over_time(self):
        e = HourlyEnergy()
        now = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        e.update(now, 3600)
        # 3.6 kW for 10 minutes = 0.6 kWh
        assert e.update(now + timedelta(minutes=10), 3600) == pytest.approx(0.6)

    def test_resets_on_the_hour_and_keeps_only_the_new_slice(self):
        e = HourlyEnergy()
        start = datetime(2026, 1, 5, 18, 50, tzinfo=TZ)
        e.update(start, 3600)
        e.update(start + timedelta(minutes=5), 3600)
        assert e.value == pytest.approx(0.3)

        # Crossing into 19:00, five minutes past the boundary
        e.update(datetime(2026, 1, 5, 19, 5, tzinfo=TZ), 3600)
        assert e.value == pytest.approx(0.3)  # 3.6 kW * 5 min, not the carried 0.3 + more

    def test_reset_also_triggers_across_midnight(self):
        e = HourlyEnergy()
        e.update(datetime(2026, 1, 5, 23, 55, tzinfo=TZ), 3600)
        e.update(datetime(2026, 1, 5, 23, 59, tzinfo=TZ), 3600)
        before = e.value
        e.update(datetime(2026, 1, 6, 0, 1, tzinfo=TZ), 3600)
        assert e.value < before

    def test_seed_restores_across_restart(self):
        e = HourlyEnergy()
        now = datetime(2026, 1, 5, 18, 30, tzinfo=TZ)
        e.seed(1.25, now)
        assert e.value == 1.25
        assert e.update(now + timedelta(minutes=10), 3600) == pytest.approx(1.85)

    def test_clock_going_backwards_does_not_subtract(self):
        e = HourlyEnergy()
        now = datetime(2026, 1, 5, 18, 30, tzinfo=TZ)
        e.update(now, 3600)
        e.update(now + timedelta(minutes=5), 3600)
        before = e.value
        e.update(now + timedelta(minutes=4), 3600)
        assert e.value == before


class TestMonthlyPeaks:
    """The capacity tariff bills the average of the three highest hours on
    three different days. The different-days rule is the whole point."""

    def _at(self, day, hour=12):
        return datetime(2026, 1, day, hour, tzinfo=TZ)

    def test_average_of_three_different_days(self):
        p = MonthlyPeaks()
        p.update(self._at(1), 4.0)
        p.update(self._at(2), 6.0)
        p.update(self._at(3), 8.0)
        assert p.average() == pytest.approx(6.0)

    def test_three_peaks_on_one_day_count_once(self):
        """Three expensive hours the same evening is one day, not three."""
        p = MonthlyPeaks()
        p.update(self._at(1, 18), 9.0)
        p.update(self._at(1, 19), 9.0)
        p.update(self._at(1, 20), 9.0)
        assert p.days_counted == 1
        assert p.average() == pytest.approx(9.0)

    def test_only_the_highest_hour_of_a_day_counts(self):
        p = MonthlyPeaks()
        p.update(self._at(1, 8), 2.0)
        p.update(self._at(1, 18), 7.0)
        p.update(self._at(1, 22), 3.0)
        assert p.average() == pytest.approx(7.0)

    def test_a_running_hour_does_not_lower_the_day(self):
        """The current hour grows from zero; it must not erase the day's peak."""
        p = MonthlyPeaks()
        p.update(self._at(1, 18), 7.0)
        p.update(self._at(1, 19), 0.1)
        assert p.average() == pytest.approx(7.0)

    def test_only_the_top_three_days_count(self):
        p = MonthlyPeaks()
        for day, value in enumerate([1.0, 9.0, 2.0, 8.0, 7.0], start=1):
            p.update(self._at(day), value)
        assert p.average() == pytest.approx((9.0 + 8.0 + 7.0) / 3)

    def test_fewer_than_three_days_averages_what_exists(self):
        p = MonthlyPeaks()
        p.update(self._at(1), 4.0)
        p.update(self._at(2), 6.0)
        assert p.average() == pytest.approx(5.0)

    def test_nothing_measured_yet_is_none_not_zero(self):
        assert MonthlyPeaks().average() is None

    def test_new_month_starts_over(self):
        p = MonthlyPeaks()
        p.update(datetime(2026, 1, 31, 20, tzinfo=TZ), 9.0)
        p.update(datetime(2026, 2, 1, 8, tzinfo=TZ), 1.0)
        assert p.days_counted == 1
        assert p.average() == pytest.approx(1.0)

    def test_top_days_are_reported_with_dates(self):
        p = MonthlyPeaks()
        p.update(self._at(5), 3.0)
        p.update(self._at(9), 5.0)
        day, peak = p.top_days()[0]
        assert (day, peak.kwh) == ("2026-01-09", 5.0)


class TestMonthlyPeaksRestore:
    def test_restores_this_months_days(self):
        p = MonthlyPeaks()
        p.restore(
            {
                "2026-01-03": {"kwh": 5.0, "hour": 8},
                "2026-01-07": {"kwh": 7.0, "hour": 18},
            },
            datetime(2026, 1, 9, tzinfo=TZ),
        )
        assert p.average() == pytest.approx(6.0)

    def test_drops_days_from_a_previous_month(self):
        """A reboot on the 1st must not carry last month's peaks into the bill."""
        p = MonthlyPeaks()
        p.restore(
            {
                "2025-12-20": {"kwh": 9.0, "hour": 17},
                "2026-01-01": {"kwh": 2.0, "hour": 9},
            },
            datetime(2026, 1, 1, 6, tzinfo=TZ),
        )
        assert p.days_counted == 1
        assert p.average() == pytest.approx(2.0)

    def test_restored_days_survive_further_updates(self):
        p = MonthlyPeaks()
        p.restore({"2026-01-03": {"kwh": 5.0, "hour": 8}}, datetime(2026, 1, 9, tzinfo=TZ))
        p.update(self._at_day(9), 1.0)
        assert p.days_counted == 2
        assert p.average() == pytest.approx(3.0)

    def _at_day(self, day):
        return datetime(2026, 1, day, 12, tzinfo=TZ)


class TestPeakHours:
    """Which hour a day's peak fell in is what you can act on."""

    def _at(self, day, hour):
        return datetime(2026, 1, day, hour, tzinfo=TZ)

    def test_records_the_hour_of_the_peak(self):
        p = MonthlyPeaks()
        p.update(self._at(1, 8), 2.0)
        p.update(self._at(1, 18), 7.0)
        _, peak = p.top_days()[0]
        assert (peak.kwh, peak.hour) == (7.0, 18)

    def test_a_later_bigger_hour_takes_over(self):
        p = MonthlyPeaks()
        p.update(self._at(1, 8), 5.0)
        p.update(self._at(1, 20), 6.0)
        assert p.top_days()[0][1].hour == 20

    def test_a_tie_keeps_the_earlier_hour(self):
        p = MonthlyPeaks()
        p.update(self._at(1, 8), 5.0)
        p.update(self._at(1, 20), 5.0)
        assert p.top_days()[0][1].hour == 8

    def test_period_reads_as_a_clock_range(self):
        p = MonthlyPeaks()
        p.update(self._at(1, 18), 4.0)
        assert p.top_days()[0][1].period == "18–19"

    def test_period_wraps_at_midnight(self):
        p = MonthlyPeaks()
        p.update(self._at(1, 23), 4.0)
        assert p.top_days()[0][1].period == "23–00"

    def test_round_trip_through_restore_keeps_the_hour(self):
        p = MonthlyPeaks()
        p.update(self._at(3, 18), 7.0)
        again = MonthlyPeaks()
        again.restore(p.as_dict(), self._at(9, 12))
        assert again.top_days()[0][1].hour == 18

    def test_old_format_without_hours_still_restores(self):
        """A bare number from an earlier version keeps its value, loses its hour."""
        p = MonthlyPeaks()
        p.restore({"2026-01-03": 5.0}, self._at(9, 12))
        day, peak = p.top_days()[0]
        assert (peak.kwh, peak.hour) == (5.0, -1)

    def test_garbage_in_stored_data_is_skipped_not_fatal(self):
        p = MonthlyPeaks()
        p.restore(
            {"2026-01-03": {"kwh": "tull"}, "2026-01-04": {"kwh": 3.0, "hour": 7}},
            self._at(9, 12),
        )
        assert p.days_counted == 1


class TestAbsorb:
    """Importing history must never lower what was measured live."""

    def _at(self, day, hour):
        return datetime(2026, 1, day, hour, tzinfo=TZ)

    def test_takes_in_days_not_measured_yet(self):
        p = MonthlyPeaks()
        p.update(self._at(5, 18), 4.0)
        taken = p.absorb({"2026-01-03": DayPeak(6.0, 19)})
        assert taken == 1
        assert p.days_counted == 2
        assert p.average() == pytest.approx(5.0)

    def test_a_higher_imported_value_wins(self):
        p = MonthlyPeaks()
        p.update(self._at(3, 8), 2.0)
        p.absorb({"2026-01-03": DayPeak(6.0, 19)})
        assert p.top_days()[0][1].kwh == 6.0

    def test_a_lower_imported_value_is_ignored(self):
        """Live measurement is the better source; an import must not overwrite it."""
        p = MonthlyPeaks()
        p.update(self._at(3, 18), 7.0)
        taken = p.absorb({"2026-01-03": DayPeak(2.0, 4)})
        assert taken == 0
        assert p.top_days()[0][1] == DayPeak(7.0, 18)

    def test_reimporting_the_same_value_corrects_the_hour(self):
        """Fixing how history is read leaves the kWh identical and only moves
        the hour. Strict inequality skipped every day and the correction
        silently did nothing."""
        p = MonthlyPeaks()
        p.absorb({"2026-01-11": DayPeak(5.32, 5)})
        taken = p.absorb({"2026-01-11": DayPeak(5.32, 4, suspect=True)})
        assert taken == 1
        assert p.top_days()[0][1].hour == 4
        assert p.top_days()[0][1].suspect is True

    def test_import_brings_the_hour_with_it(self):
        p = MonthlyPeaks()
        p.absorb({"2026-01-03": DayPeak(6.0, 19)})
        assert p.top_days()[0][1].hour == 19

    def test_absorbing_nothing_changes_nothing(self):
        p = MonthlyPeaks()
        p.update(self._at(3, 8), 2.0)
        assert p.absorb({}) == 0
        assert p.days_counted == 1


class TestDailyPeaksFromHours:
    """Turning hourly consumption into one peak per day."""

    def _h(self, day, hour):
        return datetime(2026, 9, day, hour, tzinfo=TZ)

    def test_highest_hour_of_each_day(self):
        peaks = daily_peaks_from_hours([
            (self._h(14, 8), 1.4),
            (self._h(14, 18), 3.09),
            (self._h(14, 22), 1.9),
            (self._h(15, 7), 2.2),
        ])
        assert peaks["2026-09-14"] == DayPeak(3.09, 18)
        assert peaks["2026-09-15"] == DayPeak(2.2, 7)

    def test_a_late_evening_hour_belongs_to_that_day(self):
        """23:00 local is that day, not the next -- the tariff day is local."""
        peaks = daily_peaks_from_hours([(self._h(14, 23), 4.0)])
        assert list(peaks) == ["2026-09-14"]
        assert peaks["2026-09-14"].hour == 23

    def test_negative_changes_are_not_consumption(self):
        """A meter that resets or rolls back produces negatives; skip them."""
        peaks = daily_peaks_from_hours([
            (self._h(14, 3), -5.0),
            (self._h(14, 9), 1.0),
        ])
        assert peaks["2026-09-14"] == DayPeak(1.0, 9)

    def test_zero_hours_do_not_create_a_day(self):
        assert daily_peaks_from_hours([(self._h(14, 3), 0.0)]) == {}

    def test_none_values_are_skipped(self):
        assert daily_peaks_from_hours([(self._h(14, 3), None)]) == {}

    def test_empty_input_is_empty_output(self):
        assert daily_peaks_from_hours([]) == {}

    def test_result_feeds_straight_into_absorb(self):
        p = MonthlyPeaks()
        p.absorb(daily_peaks_from_hours([
            (self._h(11, 19), 3.5),
            (self._h(14, 18), 3.09),
            (self._h(17, 18), 4.2),
        ]))
        assert p.average() == pytest.approx((4.2 + 3.5 + 3.09) / 3)
        assert p.top_days()[0] == ("2026-09-17", DayPeak(4.2, 18))


class TestHeadroomForToday:
    """The limit should know what is already burned into the month's basis."""

    def test_a_loaded_month_leaves_less_room(self):
        """5.32 and 4.80 already counted: today may reach 4.88, not 5.00."""
        assert headroom_for_today(5.0, [5.32, 4.80, 4.55, 4.25]) == pytest.approx(4.88)

    def test_a_calm_month_leaves_room_above_the_step(self):
        """Today could go to 11 before the average reached 5 -- so the step,
        not the tariff, is what actually binds. The caller takes the min."""
        assert headroom_for_today(5.0, [2.0, 2.0, 2.0, 1.5]) == pytest.approx(11.0)

    def test_fewer_days_than_counted_averages_over_one_more(self):
        # Two days at 4.0; a third at x gives (8 + x) / 3 <= 5 -> x <= 7
        assert headroom_for_today(5.0, [4.0, 4.0]) == pytest.approx(7.0)

    def test_an_empty_month_allows_the_full_target(self):
        assert headroom_for_today(5.0, []) == pytest.approx(5.0)

    def test_an_already_lost_month_stops_constraining(self):
        """Past saving: returning 0 would shed everything for the rest of the
        month to no purpose. The step takes over instead."""
        assert headroom_for_today(5.0, [9.0, 9.0, 9.0]) is None

    def test_a_lost_month_with_too_few_days_also_stops_constraining(self):
        assert headroom_for_today(5.0, [12.0]) is None

    def test_order_of_the_input_does_not_matter(self):
        a = headroom_for_today(5.0, [4.55, 5.32, 4.80])
        b = headroom_for_today(5.0, [5.32, 4.80, 4.55])
        assert a == b

    def test_only_the_counted_days_constrain(self):
        """A long tail of small days changes nothing."""
        loaded = [5.32, 4.80, 4.55]
        assert headroom_for_today(5.0, loaded) == pytest.approx(
            headroom_for_today(5.0, loaded + [0.5] * 20)
        )

    def test_the_ten_step_leaves_far_more_room(self):
        assert headroom_for_today(10.0, [5.32, 4.80, 4.55]) == pytest.approx(19.88)


class TestLastCompletedHour:
    """A finished hour is a number that cannot change; the running one can."""

    def test_nothing_completed_at_the_start(self):
        e = HourlyEnergy()
        e.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ), 3600)
        assert e.last_completed is None

    def test_the_finished_hour_is_kept_when_the_clock_rolls(self):
        e = HourlyEnergy()
        start = datetime(2026, 1, 5, 18, 0, tzinfo=TZ)
        e.update(start, 3600)
        e.update(start + timedelta(minutes=30), 3600)
        e.update(datetime(2026, 1, 5, 19, 10, tzinfo=TZ), 3600)

        # A whole hour at 3.6 kW is 3.6 kWh: the half hour measured directly,
        # plus the half hour up to the boundary that the roll adds.
        assert e.last_completed == pytest.approx(3.6)
        assert e.value == pytest.approx(0.6)            # only the new slice

    def test_it_updates_again_on_the_next_roll(self):
        e = HourlyEnergy()
        e.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ), 3600)
        e.update(datetime(2026, 1, 5, 18, 30, tzinfo=TZ), 3600)
        e.update(datetime(2026, 1, 5, 19, 5, tzinfo=TZ), 3600)
        assert e.last_completed == pytest.approx(3.6)

        # 19:00-19:05 still at 3.6 kW, then 7.2 kW for the rest of the hour
        e.update(datetime(2026, 1, 5, 19, 30, tzinfo=TZ), 7200)
        e.update(datetime(2026, 1, 5, 20, 5, tzinfo=TZ), 7200)
        assert e.last_completed == pytest.approx(0.3 + 3.0 + 3.6)

    def test_the_stretch_up_to_the_boundary_is_not_lost(self):
        """A full hour at constant power must read as a full hour."""
        e = HourlyEnergy()
        e.update(datetime(2026, 1, 5, 18, 0, tzinfo=TZ), 3600)
        # Ticks every 20 minutes, none landing exactly on the hour
        e.update(datetime(2026, 1, 5, 18, 20, tzinfo=TZ), 3600)
        e.update(datetime(2026, 1, 5, 18, 40, tzinfo=TZ), 3600)
        e.update(datetime(2026, 1, 5, 19, 0, 20, tzinfo=TZ), 3600)
        # 3.6 kW for the whole hour is 3.6 kWh -- not 3.58 or whatever the
        # last twenty seconds would have cost.
        assert e.last_completed == pytest.approx(3.6, abs=0.001)


class TestInternalImports:
    """Modules that need Home Assistant cannot be imported here, so a name
    imported from a module that does not define it goes unnoticed until it
    lands as an ImportError at setup -- taking the whole integration down.

    That happened: coordinator.py imported resolve_ceiling, a string replace
    meant to add it had silently matched nothing, every test still passed, and
    the integration failed to load.
    """

    PURE = {
        "metering": "effektvakt_metering",
        "resolver": "effektvakt_resolver",
        "writer": "effektvakt_writer",
        "peak_guard": "effektvakt_peak_guard",
    }

    def _wanted(self):
        import ast
        from pathlib import Path

        pkg = (
            Path(__file__).resolve().parents[1] / "custom_components" / "effektvakt"
        )
        found: list[tuple[str, str, str]] = []
        for path in sorted(pkg.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module in self.PURE:
                    for alias in node.names:
                        found.append((path.name, node.module, alias.name))
        return found

    def test_the_scan_actually_finds_imports(self):
        """Guards against the check passing because it looked at nothing."""
        found = self._wanted()
        assert len(found) > 5
        assert any(m == "metering" for _, m, _ in found)

    def test_every_imported_name_exists(self):
        import importlib

        missing = [
            f"{src} imports {name} from {module}, which does not define it"
            for src, module, name in self._wanted()
            if not hasattr(importlib.import_module(self.PURE[module]), name)
        ]
        assert not missing, chr(10).join(missing)

    def test_resolve_ceiling_is_the_step_without_margin(self):
        now = datetime(2026, 1, 5, tzinfo=TZ)
        assert resolve_ceiling(STEP_5, now) == 5.0
        assert resolve_ceiling(STEP_10, now) == 10.0
        assert resolve_ceiling(STEP_AUTO, now) == 10.0
        assert resolve_ceiling(STEP_AUTO, datetime(2026, 7, 1, tzinfo=TZ)) == 5.0


class TestOvershootLearner:
    """The allowance measures what the guard fails to stop in time."""

    def test_nothing_learned_yet_adds_nothing(self):
        assert OvershootLearner().allowance == 0.0

    def test_an_overshoot_is_the_amount_past_the_limit(self):
        lrn = OvershootLearner()
        assert lrn.record(limit=4.5, hour_total=4.72) == pytest.approx(0.22)
        assert lrn.allowance == pytest.approx(0.22)

    def test_staying_under_the_limit_is_no_overshoot(self):
        lrn = OvershootLearner()
        assert lrn.record(limit=4.5, hour_total=4.1) == 0.0
        assert lrn.allowance == 0.0

    def test_it_rises_immediately_on_a_worse_hour(self):
        """One surprise is enough. Averaging it in would under-protect."""
        lrn = OvershootLearner()
        lrn.record(4.5, 4.6)
        lrn.record(4.5, 4.9)
        assert lrn.allowance == pytest.approx(0.4)

    def test_it_only_falls_when_the_bad_hour_ages_out(self):
        lrn = OvershootLearner(window=3)
        lrn.record(4.5, 5.0)          # 0.5
        assert lrn.allowance == pytest.approx(0.5)
        lrn.record(4.5, 4.55)         # 0.05
        lrn.record(4.5, 4.55)
        assert lrn.allowance == pytest.approx(0.5)   # still in the window
        lrn.record(4.5, 4.55)         # pushes the 0.5 out
        assert lrn.allowance == pytest.approx(0.05)

    def test_a_pathological_hour_cannot_run_away_with_it(self):
        lrn = OvershootLearner(cap=2.0)
        lrn.record(4.5, 20.0)
        assert lrn.allowance == 2.0

    def test_samples_are_inspectable(self):
        lrn = OvershootLearner()
        lrn.record(4.5, 4.7)
        lrn.record(4.5, 4.6)
        assert lrn.samples == [0.2, 0.1]

    def test_survives_a_restart(self):
        lrn = OvershootLearner()
        lrn.restore([0.1, 0.35, 0.05])
        assert lrn.allowance == pytest.approx(0.35)

    def test_restore_ignores_junk(self):
        lrn = OvershootLearner()
        lrn.restore([0.1, "tull", None, 0.2])
        assert lrn.samples == [0.1, 0.2]


class TestMissedReadings:
    """A zero hour followed by a large one is a lost meter reading, not a peak."""

    def _h(self, day, hour):
        return datetime(2026, 9, day, hour, tzinfo=TZ)

    def test_an_hour_after_a_zero_hour_is_flagged(self):
        peaks = daily_peaks_from_hours([
            (self._h(11, 3), 2.24),
            (self._h(11, 4), 0.0),
            (self._h(11, 5), 5.32),
            (self._h(11, 6), 1.82),
        ])
        assert peaks["2026-09-11"].kwh == 5.32
        assert peaks["2026-09-11"].suspect is True

    def test_a_normal_peak_is_not_flagged(self):
        peaks = daily_peaks_from_hours([
            (self._h(10, 14), 1.81),
            (self._h(10, 15), 4.80),
            (self._h(10, 16), 1.80),
        ])
        assert peaks["2026-09-10"].suspect is False

    def test_the_value_is_kept_as_measured(self):
        """The grid company has the true split; guessing could go either way."""
        peaks = daily_peaks_from_hours([
            (self._h(11, 4), 0.0),
            (self._h(11, 5), 5.32),
        ])
        assert peaks["2026-09-11"].kwh == 5.32

    def test_order_of_input_does_not_matter(self):
        unsorted = [
            (self._h(11, 5), 5.32),
            (self._h(11, 3), 2.24),
            (self._h(11, 4), 0.0),
        ]
        assert daily_peaks_from_hours(unsorted)["2026-09-11"].suspect is True

    def test_a_zero_two_hours_earlier_does_not_flag(self):
        peaks = daily_peaks_from_hours([
            (self._h(11, 3), 0.0),
            (self._h(11, 4), 1.0),
            (self._h(11, 5), 5.32),
        ])
        assert peaks["2026-09-11"].suspect is False

    def test_the_flag_survives_a_restart(self):
        p = MonthlyPeaks()
        p.absorb(daily_peaks_from_hours([
            (self._h(11, 4), 0.0),
            (self._h(11, 5), 5.32),
        ]))
        again = MonthlyPeaks()
        again.restore(p.as_dict(), self._h(17, 12))
        assert again.top_days()[0][1].suspect is True


class TestHourOffsetEffect:
    """A HAN-port meter publishes its register just after the hour, so Home
    Assistant books each reading one hour late. Verified against Elhub for
    11 September 2026: eight consecutive hours match with a -1 shift, to
    three decimals.
    """

    def _shift(self, hours, offset):
        return [(start + timedelta(hours=offset), kwh) for start, kwh in hours]

    def test_the_shift_moves_the_peak_to_the_hour_it_happened(self):
        # As Home Assistant recorded it
        as_recorded = [
            (datetime(2026, 9, 11, 3, tzinfo=TZ), 2.24),
            (datetime(2026, 9, 11, 4, tzinfo=TZ), 3.588),
            (datetime(2026, 9, 11, 5, tzinfo=TZ), 1.740),
        ]
        shifted = daily_peaks_from_hours(self._shift(as_recorded, -1))
        # Elhub says the 3.588 belongs to 03-04, not 04-05
        assert shifted["2026-09-11"].hour == 3
        assert shifted["2026-09-11"].period == "03–04"

    def test_without_the_shift_the_hour_is_wrong(self):
        as_recorded = [
            (datetime(2026, 9, 11, 4, tzinfo=TZ), 3.588),
        ]
        assert daily_peaks_from_hours(as_recorded)["2026-09-11"].hour == 4

    def test_a_shift_can_move_an_hour_into_the_previous_day(self):
        """Midnight readings belong to the day that ended."""
        recorded = [(datetime(2026, 9, 12, 0, tzinfo=TZ), 4.0)]
        shifted = daily_peaks_from_hours(self._shift(recorded, -1))
        assert list(shifted) == ["2026-09-11"]
        assert shifted["2026-09-11"].hour == 23


class TestSetDay:
    """Correcting from an authoritative source must be able to lower a value."""

    def _at(self, day, hour=12):
        return datetime(2026, 9, day, hour, tzinfo=TZ)

    def test_a_correction_can_lower_a_measured_day(self):
        p = MonthlyPeaks()
        p.update(self._at(11, 4), 5.32)
        p.set_day("2026-09-11", DayPeak(3.588, 3))
        assert p.top_days()[0][1].kwh == pytest.approx(3.588)

    def test_absorb_by_contrast_never_lowers(self):
        p = MonthlyPeaks()
        p.update(self._at(11, 4), 5.32)
        p.absorb({"2026-09-11": DayPeak(3.588, 3)})
        assert p.top_days()[0][1].kwh == pytest.approx(5.32)

    def test_a_correction_clears_the_suspect_mark(self):
        p = MonthlyPeaks()
        p.absorb({"2026-09-11": DayPeak(5.32, 4, suspect=True)})
        p.set_day("2026-09-11", DayPeak(3.588, 3, suspect=False))
        assert p.top_days()[0][1].suspect is False

    def test_correcting_the_phantom_lowers_the_whole_basis(self):
        """The real September numbers, with 11 September taken from Elhub."""
        p = MonthlyPeaks()
        p.absorb({
            "2026-09-11": DayPeak(5.32, 4, suspect=True),
            "2026-09-10": DayPeak(4.80, 14),
            "2026-09-12": DayPeak(4.55, 14),
            "2026-09-15": DayPeak(4.25, 21),
        })
        assert p.average() == pytest.approx((5.32 + 4.80 + 4.55) / 3)

        p.set_day("2026-09-11", DayPeak(3.588, 3))
        assert p.average() == pytest.approx((4.80 + 4.55 + 4.25) / 3)


class TestAuthoritativeReplace:
    """Switching to the grid company's own figures must be able to lower."""

    def test_replace_overwrites_a_higher_value(self):
        p = MonthlyPeaks()
        p.absorb({"2026-09-11": DayPeak(5.32, 4, suspect=True)})
        taken = p.absorb({"2026-09-11": DayPeak(3.588, 3)}, replace=True)
        assert taken == 1
        assert p.top_days()[0][1] == DayPeak(3.588, 3)

    def test_without_replace_the_lower_value_is_refused(self):
        p = MonthlyPeaks()
        p.absorb({"2026-09-11": DayPeak(5.32, 4)})
        assert p.absorb({"2026-09-11": DayPeak(3.588, 3)}) == 0

    def test_replace_still_adds_days_it_has_not_seen(self):
        p = MonthlyPeaks()
        p.absorb({"2026-09-10": DayPeak(4.8, 14)}, replace=True)
        assert p.days_counted == 1

    def test_switching_source_rebuilds_the_whole_basis(self):
        """What happens when Elvia's figures arrive: ours were inflated by a
        lost reading, and theirs are the ones that get billed."""
        ours = MonthlyPeaks()
        ours.absorb({
            "2026-09-10": DayPeak(4.80, 14),
            "2026-09-11": DayPeak(5.32, 4, suspect=True),
            "2026-09-12": DayPeak(4.55, 14),
            "2026-09-15": DayPeak(4.25, 21),
        })
        assert ours.average() == pytest.approx((5.32 + 4.80 + 4.55) / 3)

        ours.absorb({
            "2026-09-10": DayPeak(4.80, 14),
            "2026-09-11": DayPeak(3.588, 3),
            "2026-09-12": DayPeak(4.55, 14),
            "2026-09-15": DayPeak(4.25, 21),
        }, replace=True)
        assert ours.average() == pytest.approx((4.80 + 4.55 + 4.25) / 3)


class TestCompleteDays:
    """A source that publishes the day after cannot have today's hours."""

    def _hours(self, day, count, start_hour=0):
        return [
            (datetime(2026, 9, day, start_hour + i, tzinfo=TZ), 1.0)
            for i in range(count)
        ]

    def test_a_full_day_counts_as_complete(self):
        assert complete_days(self._hours(10, 24)) == {"2026-09-10"}

    def test_a_part_day_does_not(self):
        assert complete_days(self._hours(17, 9)) == set()

    def test_a_spring_forward_day_still_counts(self):
        """23 hours is a whole day when the clocks go forward."""
        assert complete_days(self._hours(29, 23)) == {"2026-09-29"}

    def test_it_separates_finished_days_from_today(self):
        hours = self._hours(16, 24) + self._hours(17, 9)
        assert complete_days(hours) == {"2026-09-16"}

    def test_nothing_in_nothing_out(self):
        assert complete_days([]) == set()
