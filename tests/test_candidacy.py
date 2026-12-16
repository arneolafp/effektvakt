"""Tester for kandidatregisteret.

Scenarioene er ikke oppfunnet. De er tilstanden på installasjonen 8. november 2026
kl. 10:47, da vakten rapporterte syv kuttede trinn og bokførte 9,49 kW
spart mens bare stua faktisk trakk effekt.
"""

from datetime import datetime, timedelta, timezone

import pytest
from effektvakt_candidacy import (
    ACTION_FLOOR,
    ACTION_OFF,
    ACTION_REDUCE,
    CLIMATE,
    DEFAULT_MAX_OPERATIONS,
    REASON_ALREADY_OFF,
    REASON_BELOW_FLOOR,
    REASON_BUDGET_SPENT,
    REASON_IDLE,
    REASON_NO_DRAW,
    REASON_NO_METER,
    REASON_OBSERVE_ONLY,
    REASON_OK,
    REASON_STALE_METER,
    REASON_UNAVAILABLE,
    SWITCH,
    CandidateRegister,
    LoadObservation,
    PowerWindow,
    cut_cost,
)

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 11, 8, 10, 47, tzinfo=TZ)


def feed(register, obs, samples, start=NOW, step=60):
    """Mat registeret med en serie målinger, og returner siste kandidatur."""
    result = None
    for index, watts in enumerate(samples):
        moment = start + timedelta(seconds=index * step)
        observation = LoadObservation(**{**obs, "watts": watts, "watts_reported_at": moment})
        result = register.update(moment, [observation])[obs["stage"]]
    return result


class TestPowerWindow:
    def test_maximum_over_window(self):
        window = PowerWindow(window_seconds=300)
        for index, watts in enumerate([0, 800, 0, 0]):
            window.add(NOW + timedelta(seconds=index * 60), watts)
        # En PWM-dipp til null skal ikke skjule at ovnen trekker 800 W.
        assert window.maximum() == 800

    def test_old_samples_fall_out(self):
        window = PowerWindow(window_seconds=120)
        window.add(NOW, 3000)
        window.add(NOW + timedelta(seconds=300), 0)
        assert window.sample_count == 1
        assert window.maximum() == 0

    def test_empty_returns_default(self):
        assert PowerWindow().maximum(default=-1) == -1


class TestPwmThermostat:
    """En panelovn som styrer effekten med sitt eget relé."""

    def test_dipping_to_zero_stays_a_candidate(self):
        register = CandidateRegister()
        obs = {
            "stage": "Soverom",
            "kind": CLIMATE,
            "measured_temp": 18.0,
            "baseline_setpoint": 20.0,
            "effective_setpoint": 20.0,
            "comfort_floor": 10.0,
        }
        # Av-halvdelen av ovnens egen syklus kommer sist.
        result = feed(register, obs, [800, 0, 800, 0, 0])
        assert result.eligible
        assert result.available_kw == pytest.approx(0.8)

    def test_hysteresis_does_not_flip_on_noise(self):
        register = CandidateRegister()
        obs = {
            "stage": "Soverom",
            "kind": CLIMATE,
            "measured_temp": 18.0,
            "baseline_setpoint": 20.0,
            "comfort_floor": 10.0,
        }
        # Faller inn i båndet mellom EXIT_W og ENTER_W: låsen skal holde.
        assert feed(register, obs, [800]).eligible
        result = feed(register, obs, [75], start=NOW + timedelta(seconds=600))
        assert result.eligible, "75 W er i båndet, kandidaturet skal ikke slippe"

    def test_below_exit_threshold_releases(self):
        register = CandidateRegister()
        obs = {
            "stage": "Soverom",
            "kind": CLIMATE,
            "measured_temp": 18.0,
            "baseline_setpoint": 20.0,
            "comfort_floor": 10.0,
        }
        assert feed(register, obs, [800]).eligible
        result = feed(register, obs, [10], start=NOW + timedelta(seconds=600))
        assert not result.eligible
        assert result.reason == REASON_IDLE


class TestTheSixKilowattPhantom:
    """De fem trinnene som ble bokført som kuttet, men trakk null watt."""

    def _register(self):
        return CandidateRegister()

    def test_idle_room_above_setpoint_is_not_a_candidate(self):
        # VK gang: MV 22,1 mot SP 20. Allerede i ro. Senking sparer ingenting.
        register = self._register()
        result = feed(
            register,
            {
                "stage": "VK gang",
                "kind": CLIMATE,
                "priority": 45,
                "configured_kw": 1.05,
                "hvac_action": "idle",
                "measured_temp": 22.1,
                "baseline_setpoint": 20.0,
                "effective_setpoint": 20.0,
                "comfort_floor": 15.0,
            },
            [0, 0, 0],
        )
        assert not result.eligible
        assert result.reason == REASON_IDLE
        assert result.available_kw == 0.0

    def test_asking_for_heat_but_drawing_nothing_is_flagged_apart(self):
        # Panelovn kontor: MV 5,7, SP 10, hvac_action heating, 0 W i et døgn.
        # Ovnen er slått av på pluggen. Dette er en feil, ikke en kandidat,
        # og den fortjener sin egen grunn.
        register = self._register()
        result = feed(
            register,
            {
                "stage": "Panelovn kontor",
                "kind": CLIMATE,
                "priority": 16,
                "configured_kw": 1.0,
                "hvac_action": "heating",
                "measured_temp": 5.7,
                "baseline_setpoint": 10.0,
                "effective_setpoint": 10.0,
                "comfort_floor": 5.0,
            },
            [0, 0, 0],
        )
        assert not result.eligible
        assert result.reason == REASON_NO_DRAW
        assert result.available_kw == 0.0

    def test_switch_already_off_is_not_a_candidate(self):
        # VVB ble slått av kl. 09:00. Vakten «kuttet» den kl. 10:30.
        register = self._register()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    stage="VVB",
                    kind=SWITCH,
                    priority=10,
                    configured_kw=1.99,
                    switch_on=False,
                    watts=0.0,
                    watts_reported_at=NOW,
                )
            ],
        )["VVB"]
        assert not result.eligible
        assert result.reason == REASON_ALREADY_OFF

    def test_setpoint_at_floor_and_idle_is_not_a_candidate(self):
        # Soverom og Hannah i morges: grunnlinje 10, gulv 10, og i ro.
        # Måleren avgjør, ikke settpunktet.
        register = self._register()
        result = feed(
            register,
            {
                "stage": "Hannah varmeovn",
                "kind": CLIMATE,
                "configured_kw": 0.79,
                "hvac_action": "idle",
                "measured_temp": 10.6,
                "baseline_setpoint": 10.0,
                "effective_setpoint": 10.0,
                "comfort_floor": 10.0,
            },
            [0],
        )
        assert not result.eligible
        assert result.reason == REASON_IDLE

    def test_setpoint_at_floor_but_drawing_is_still_a_candidate(self):
        """Hannah kl. 12:03: settpunkt 10, gulv 10, og 799 W i veggen.

        Ingen settpunktskriving kan senke den, men `hvac_mode: off` kan
        stoppe den. Lovlig - men den dyreste lasten i huset, fordi rommet
        ligger under gulvet sitt og ikke har noe på bok.
        """
        register = self._register()
        result = feed(
            register,
            {
                "stage": "Hannah varmeovn",
                "kind": CLIMATE,
                "priority": 20,
                "configured_kw": 0.8,
                "hvac_action": "heating",
                "measured_temp": 9.5,
                "baseline_setpoint": 10.0,
                "effective_setpoint": 10.0,
                "comfort_floor": 10.0,
            },
            [799.0],
        )
        assert result.eligible
        assert result.cut_action == ACTION_OFF
        assert result.available_kw == pytest.approx(0.799)
        assert result.hold_seconds == 0.0, "ingen reserve under gulvet"

    def test_only_the_living_room_survives(self):
        """Hele oppstillingen: syv trinn inn, ett reelt kandidat ut."""
        register = CandidateRegister()
        ladder = [
            LoadObservation(
                stage="VVB", kind=SWITCH, priority=10, configured_kw=1.99,
                switch_on=False, watts=0.0, watts_reported_at=NOW,
            ),
            LoadObservation(
                stage="Panelovn kontor", kind=CLIMATE, priority=16, configured_kw=1.0,
                hvac_action="heating", measured_temp=5.7, baseline_setpoint=10.0,
                effective_setpoint=10.0, comfort_floor=5.0,
                watts=0.0, watts_reported_at=NOW,
            ),
            LoadObservation(
                stage="Hannah varmeovn", kind=CLIMATE, priority=20, configured_kw=0.79,
                hvac_action="idle", measured_temp=10.6, baseline_setpoint=10.0,
                effective_setpoint=10.0, comfort_floor=10.0,
                watts=0.0, watts_reported_at=NOW,
            ),
            LoadObservation(
                stage="Soverom varmeovn", kind=CLIMATE, priority=25, configured_kw=0.96,
                hvac_action="idle", measured_temp=11.6, baseline_setpoint=10.0,
                effective_setpoint=10.0, comfort_floor=10.0,
                watts=0.0, watts_reported_at=NOW,
            ),
            LoadObservation(
                stage="VK yttergang", kind=CLIMATE, priority=40, configured_kw=0.26,
                hvac_action="idle", measured_temp=20.0, baseline_setpoint=18.0,
                effective_setpoint=15.0, comfort_floor=12.0,
                watts=0.0, watts_reported_at=NOW,
            ),
            LoadObservation(
                stage="VK gang", kind=CLIMATE, priority=45, configured_kw=1.05,
                hvac_action="idle", measured_temp=22.1, baseline_setpoint=20.0,
                effective_setpoint=17.0, comfort_floor=15.0,
                watts=0.0, watts_reported_at=NOW,
            ),
            LoadObservation(
                stage="VK stue", kind=CLIMATE, priority=48, configured_kw=3.6,
                measured_temp=20.5, baseline_setpoint=22.0,
                effective_setpoint=19.0, comfort_floor=18.0,
                watts=3471.0, watts_reported_at=NOW,
            ),
        ]
        result = register.update(NOW, ladder)

        eligible = [c.stage for c in result.values() if c.eligible]
        assert eligible == ["VK stue"]

        # Den gamle vakten bokførte 9,49 kW her.
        assert register.total_available_kw() == pytest.approx(3.471)


class TestStaleMeter:
    def test_frozen_meter_falls_back_to_intent(self):
        # Laderens effektsensor sto fast i et døgn. En bryter som er på
        # antas å trekke konfigurert effekt, men flagget som antatt.
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    stage="Lader",
                    kind=SWITCH,
                    priority=49,
                    configured_kw=1.4,
                    switch_on=True,
                    watts=1394.9,
                    watts_reported_at=NOW - timedelta(hours=24),
                )
            ],
        )["Lader"]
        assert result.eligible
        assert result.presumed
        assert result.reason == REASON_STALE_METER
        assert result.available_kw == pytest.approx(1.4)

    def test_no_meter_at_all_uses_intent(self):
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    stage="Ukjent ovn",
                    kind=CLIMATE,
                    configured_kw=1.2,
                    hvac_action="heating",
                    measured_temp=15.0,
                    baseline_setpoint=20.0,
                    comfort_floor=10.0,
                )
            ],
        )["Ukjent ovn"]
        assert result.eligible
        assert result.presumed
        assert result.reason == REASON_NO_METER
        assert result.available_kw == pytest.approx(1.2)

    def test_no_meter_and_idle_is_not_a_candidate(self):
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    stage="Ukjent ovn",
                    kind=CLIMATE,
                    hvac_action="idle",
                    measured_temp=21.0,
                    baseline_setpoint=20.0,
                    comfort_floor=10.0,
                )
            ],
        )["Ukjent ovn"]
        assert not result.eligible
        assert result.reason == REASON_IDLE

    def test_climate_without_hvac_action_trusts_the_meter(self):
        # climate.vk_stue eksponerer ikke hvac_action. Da er måleren
        # det eneste signalet, og den må være nok.
        register = CandidateRegister()
        result = feed(
            register,
            {
                "stage": "VK stue",
                "kind": CLIMATE,
                "measured_temp": 20.5,
                "baseline_setpoint": 22.0,
                "comfort_floor": 18.0,
            },
            [3471.0],
        )
        assert result.eligible
        assert result.reason == REASON_OK


class TestVerbLadder:
    """Hvilket verb som faktisk stopper lasten - tre trinn, ikke et valg."""

    def test_warm_room_near_setpoint_is_nudged(self):
        # MV 20,5 mot SP 22: senking til 19 havner under målt verdi og
        # stopper varmen. Ingen grunn til å slå av en varmekabel i betong.
        register = CandidateRegister()
        result = feed(
            register,
            {
                "stage": "VK stue",
                "kind": CLIMATE,
                "measured_temp": 20.5,
                "baseline_setpoint": 22.0,
                "effective_setpoint": 22.0,
                "comfort_floor": 18.0,
                "reduce_degrees": 3.0,
            },
            [3471.0],
        )
        assert result.cut_action == ACTION_REDUCE
        assert not result.hard_off_required

    def test_nudge_that_misses_falls_back_to_the_floor(self):
        # Senking til 19 biter ikke på MV 18,5, men gulvet på 18 gjør det.
        # Fortsatt en settpunktskriving, altså fortsatt frostsikker.
        register = CandidateRegister()
        result = feed(
            register,
            {
                "stage": "VK bad",
                "kind": CLIMATE,
                "measured_temp": 18.5,
                "baseline_setpoint": 22.0,
                "effective_setpoint": 22.0,
                "comfort_floor": 18.0,
                "reduce_degrees": 3.0,
            },
            [1368.0],
        )
        assert result.cut_action == ACTION_FLOOR
        assert not result.hard_off_required

    def test_cold_cabin_at_the_floor_needs_hvac_off(self):
        """Kaldstarten: installasjonen har stått på 10 grader, «Hjemme» setter 20.

        Verken senking til 17 eller klemming til gulvet på 10 stopper en ovn
        i et 10-graders rom. Bare `hvac_mode: off` gjør det.
        """
        register = CandidateRegister()
        result = feed(
            register,
            {
                "stage": "VK stue",
                "kind": CLIMATE,
                "measured_temp": 10.0,
                "baseline_setpoint": 20.0,
                "effective_setpoint": 20.0,
                "comfort_floor": 10.0,
                "reduce_degrees": 3.0,
            },
            [3500.0],
        )
        assert result.eligible
        assert result.cut_action == ACTION_OFF
        assert result.hard_off_required

    def test_off_is_only_needed_in_a_narrow_band(self):
        """Gulvet dekker mer enn man tror, så `off` eksponerer lite frost.

        ACTION_OFF krever MV i [gulv − FLOOR_GRACE, gulv + EFFECT_BAND].
        Over det holder gulvklemmen; under det er rommet vernet.
        """
        register = CandidateRegister()
        base = {
            "kind": CLIMATE,
            "baseline_setpoint": 20.0,
            "effective_setpoint": 20.0,
            "comfort_floor": 15.0,
            "reduce_degrees": 3.0,
        }
        verbs = {}
        for index, mv in enumerate([19.0, 16.0, 15.0, 13.0]):
            result = feed(
                register,
                {**base, "stage": f"rom{index}", "measured_temp": mv},
                [1000.0],
            )
            verbs[mv] = result.cut_action if result.eligible else result.reason

        assert verbs[19.0] == ACTION_REDUCE   # 17 < 19
        assert verbs[16.0] == ACTION_FLOOR    # 17 biter ikke, 15 gjør det
        assert verbs[15.0] == ACTION_OFF      # på gulvet, ingenting biter
        assert verbs[13.0] == REASON_BELOW_FLOOR  # falt gjennom, vernet

    def test_switch_loads_are_always_off(self):
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    stage="VVB", kind=SWITCH, switch_on=True,
                    watts=1990.0, watts_reported_at=NOW,
                )
            ],
        )["VVB"]
        assert result.cut_action == ACTION_OFF


class TestStaleTemperature:
    """Kontoret 8. november: MV frosset på 5,69 i to og en halv time.

    Termostaten holdt pluggen på ut fra den døde avlesningen mens rommet
    faktisk lå på 14,4. Uten ferskhetssjekk ville registeret trodd at
    rommet lå under gulvet og valgt feil verb på feil grunnlag.
    """

    OFFICE = {
        "stage": "Panelovn kontor",
        "kind": CLIMATE,
        "priority": 16,
        "configured_kw": 1.0,
        "hvac_action": "heating",
        "measured_temp": 5.69,
        "baseline_setpoint": 10.0,
        "effective_setpoint": 10.0,
        # climate.panelovn_kontor har min_temp 5, så gulvet ligger der.
        "comfort_floor": 5.0,
    }

    def test_frozen_temperature_is_not_trusted(self):
        register = CandidateRegister()
        stale = NOW - timedelta(hours=2, minutes=30)
        result = register.update(
            NOW,
            [
                LoadObservation(
                    **self.OFFICE,
                    measured_temp_reported_at=stale,
                    watts=1000.0,
                    watts_reported_at=NOW,
                )
            ],
        )["Panelovn kontor"]
        assert result.eligible
        assert not result.temp_trusted
        assert result.reserve_c is None

    def test_frozen_temperature_keeps_the_verb_gentle(self):
        """Uten pålitelig MV velges det mildeste inngrepet.

        MV 5,69 mot gulv 5 ville ellers gitt ACTION_OFF på et rom som i
        virkeligheten lå på 14,4 — godt over målet. Og å klemme til
        gulvet på manglende informasjon er overreaksjon: biter ikke
        senkingen, oppdager vakten det neste tick.
        """
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    **self.OFFICE,
                    measured_temp_reported_at=NOW - timedelta(hours=2, minutes=30),
                    watts=1000.0,
                    watts_reported_at=NOW,
                )
            ],
        )["Panelovn kontor"]
        assert result.cut_action == ACTION_REDUCE
        assert not result.hard_off_required

    def test_frozen_temperature_does_not_trigger_floor_protection(self):
        """MV 5,69 mot gulv 10 er 4,3 under - men tallet er ikke sant."""
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    **self.OFFICE,
                    measured_temp_reported_at=NOW - timedelta(hours=2, minutes=30),
                    watts=1000.0,
                    watts_reported_at=NOW,
                )
            ],
        )["Panelovn kontor"]
        assert result.reason != REASON_BELOW_FLOOR

    def test_frozen_temperature_ranks_last(self):
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    **self.OFFICE,
                    measured_temp_reported_at=NOW - timedelta(hours=2, minutes=30),
                    watts=1000.0,
                    watts_reported_at=NOW,
                ),
                LoadObservation(
                    stage="VK gang", kind=CLIMATE, priority=45,
                    measured_temp=22.1, measured_temp_reported_at=NOW,
                    baseline_setpoint=20.0, comfort_floor=15.0,
                    watts=600.0, watts_reported_at=NOW,
                ),
            ],
        )
        order = [c.stage for c in register.rank(result)]
        # Gangen har høyere prioritet, men kjent reserve. Kontoret er ukjent
        # og havner bakerst selv om prioriteten er lavere.
        assert order == ["VK gang", "Panelovn kontor"]

    def test_recovered_temperature_with_dead_meter_reads_idle(self):
        """Kontoret etter at BLE-proxyen ble flyttet, 8. november kl. 12:02.

        MV kom tilbake på 14,5 og termostaten gikk til `idle` og slo av
        pluggen selv. Effektmåleren er fortsatt 26 timer død. Da må
        intensjonen bære avgjørelsen, og svaret er at det ikke er noe å
        hente - ikke et antatt kilowatt.
        """
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    **{
                        **self.OFFICE,
                        "measured_temp": 14.5,
                        "hvac_action": "idle",
                    },
                    measured_temp_reported_at=NOW - timedelta(seconds=20),
                    watts=0.0,
                    watts_reported_at=NOW - timedelta(hours=26),
                )
            ],
        )["Panelovn kontor"]
        assert result.temp_trusted
        assert not result.eligible
        assert result.reason == REASON_IDLE
        assert result.available_kw == 0.0

    def test_fresh_temperature_is_trusted(self):
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    **{**self.OFFICE, "measured_temp": 14.4},
                    measured_temp_reported_at=NOW - timedelta(seconds=30),
                    watts=1000.0,
                    watts_reported_at=NOW,
                )
            ],
        )["Panelovn kontor"]
        assert result.temp_trusted
        assert result.reserve_c == pytest.approx(9.4)
        # Med sann MV på 14,4 holder en vanlig senking til 7.
        assert result.cut_action == ACTION_REDUCE

    def test_missing_timestamp_is_trusted(self):
        """Ikke alle kilder har tidsstempel. Da er verdien det vi har."""
        register = CandidateRegister()
        result = feed(
            register,
            {
                "stage": "VK stue",
                "kind": CLIMATE,
                "measured_temp": 20.5,
                "baseline_setpoint": 22.0,
                "comfort_floor": 18.0,
            },
            [3471.0],
        )
        assert result.temp_trusted

    def test_stale_marker_reaches_the_attributes(self):
        register = CandidateRegister()
        register.update(
            NOW,
            [
                LoadObservation(
                    **self.OFFICE,
                    measured_temp_reported_at=NOW - timedelta(hours=3),
                    watts=1000.0,
                    watts_reported_at=NOW,
                )
            ],
        )
        assert register.as_dict()["Panelovn kontor"]["mv_frosset"] is True


class TestReserveAndRanking:
    def test_reserve_is_measured_against_the_floor(self):
        register = CandidateRegister()
        result = feed(
            register,
            {
                "stage": "VK gang",
                "kind": CLIMATE,
                "measured_temp": 22.1,
                "baseline_setpoint": 20.0,
                "comfort_floor": 15.0,
                "cooling_rate_c_per_h": 1.0,
            },
            [600.0],
        )
        assert result.reserve_c == pytest.approx(7.1)
        assert result.hold_seconds == pytest.approx(7.1 * 3600)

    def test_room_at_the_floor_is_legal_but_last_in_line(self):
        """Kaldstarten: ingen oppspart varme, men fortsatt kuttbar.

        Dette er tilstanden på hele installasjonen når «Hjemme» settes etter en uke
        på 10 grader. Var dette en avvisning, hadde vakten ingenting å ta.
        """
        register = CandidateRegister()
        cold = feed(
            register,
            {
                "stage": "Soverom varmeovn",
                "kind": CLIMATE,
                "priority": 2,
                "measured_temp": 10.2,
                "baseline_setpoint": 20.0,
                "comfort_floor": 10.0,
            },
            [800.0],
        )
        assert cold.eligible
        # Gulvet på 10 ligger under MV 10,2, så klemming holder - ingen
        # grunn til å slå av frostsikringen.
        assert cold.cut_action == ACTION_FLOOR

        warm = feed(
            register,
            {
                "stage": "VK gang",
                "kind": CLIMATE,
                "priority": 2,
                "measured_temp": 22.0,
                "baseline_setpoint": 20.0,
                "comfort_floor": 15.0,
            },
            [600.0],
            start=NOW + timedelta(seconds=600),
        )
        # Samme prioritet, men rommet med varme på bok er mye billigere.
        assert cold.cut_cost > warm.cut_cost

    def test_room_that_fell_through_the_floor_is_protected(self):
        # Froste- og muggvernet: badet har falt godt under sitt gulv.
        register = CandidateRegister()
        result = feed(
            register,
            {
                "stage": "VK bad",
                "kind": CLIMATE,
                "measured_temp": 15.0,
                "baseline_setpoint": 22.0,
                "comfort_floor": 18.0,
            },
            [1368.0],
        )
        assert not result.eligible
        assert result.reason == REASON_BELOW_FLOOR

    def test_cheap_cuts_rank_first(self):
        """Lav prioritet med mye varme på bok før høy prioritet uten."""
        register = CandidateRegister()
        register.update(
            NOW,
            [
                LoadObservation(
                    stage="Soverom", kind=CLIMATE, priority=2,
                    measured_temp=20.0, baseline_setpoint=20.0, comfort_floor=10.0,
                    cooling_rate_c_per_h=1.0, watts=800.0, watts_reported_at=NOW,
                ),
                LoadObservation(
                    stage="VK stue", kind=CLIMATE, priority=9,
                    measured_temp=20.5, baseline_setpoint=22.0, comfort_floor=18.0,
                    cooling_rate_c_per_h=0.5, watts=3471.0, watts_reported_at=NOW,
                ),
            ],
        )
        order = [c.stage for c in register.rank()]
        assert order == ["Soverom", "VK stue"]

    def test_cut_cost_rewards_reserve_and_punishes_priority(self):
        assert cut_cost(2, 10 * 3600) < cut_cost(9, 10 * 3600)
        assert cut_cost(9, 10 * 3600) < cut_cost(9, 1 * 3600)

    def test_cut_cost_survives_zero_hold(self):
        assert cut_cost(10, 0.0) > 0


class TestSwitchBudget:
    def test_budget_is_per_clock_hour(self):
        register = CandidateRegister()
        obs = LoadObservation(
            stage="VK stue", kind=CLIMATE, measured_temp=20.0,
            baseline_setpoint=22.0, comfort_floor=15.0,
            watts=3400.0, watts_reported_at=NOW,
        )
        assert register.update(NOW, [obs])["VK stue"].eligible

        for _ in range(DEFAULT_MAX_OPERATIONS):
            register.note_action("VK stue", NOW)

        spent = register.update(NOW, [obs])["VK stue"]
        assert not spent.eligible
        assert spent.reason == REASON_BUDGET_SPENT

        # Ny klokketime, nytt budsjett.
        later = NOW.replace(hour=11, minute=5)
        fresh = LoadObservation(**{**obs.__dict__, "watts_reported_at": later})
        assert register.update(later, [fresh])["VK stue"].eligible

    def test_operations_are_counted_per_stage(self):
        register = CandidateRegister()
        register.note_action("VVB", NOW)
        assert register.operations("VVB") == 1
        assert register.operations("Lader") == 0


class TestObserveOnly:
    """Varmepumpen: måles, telles, aldri kuttes.

    Den trakk ~1,1 kW av et tak på 4,5 den 6. november - nesten en fjerdedel
    av timen - uten at vakten visste at den fantes.
    """

    def _pump(self, **extra):
        return LoadObservation(
            stage="Varmepumpe",
            kind=CLIMATE,
            observe_only=True,
            priority=1,
            configured_kw=1.2,
            hvac_action="heating",
            measured_temp=22.0,
            measured_temp_reported_at=NOW,
            baseline_setpoint=22.0,
            comfort_floor=16.0,
            **extra,
        )

    def test_never_eligible_even_when_drawing_hard(self):
        register = CandidateRegister()
        result = register.update(
            NOW, [self._pump(watts=1150.0, watts_reported_at=NOW)]
        )["Varmepumpe"]
        assert not result.eligible
        assert result.reason == REASON_OBSERVE_ONLY
        assert result.available_kw == 0.0, "ingenting å frigjøre"

    def test_draw_is_still_measured(self):
        register = CandidateRegister()
        register.update(NOW, [self._pump(watts=1150.0, watts_reported_at=NOW)])
        assert register.last["Varmepumpe"].observed_kw == pytest.approx(1.15)
        assert register.total_committed_kw() == pytest.approx(1.15)
        assert register.total_available_kw() == 0.0

    def test_never_ranked(self):
        register = CandidateRegister()
        register.update(
            NOW,
            [
                self._pump(watts=1150.0, watts_reported_at=NOW),
                LoadObservation(
                    stage="VK stue", kind=CLIMATE, priority=48,
                    measured_temp=20.5, measured_temp_reported_at=NOW,
                    baseline_setpoint=22.0, comfort_floor=18.0,
                    watts=3471.0, watts_reported_at=NOW,
                ),
            ],
        )
        assert [c.stage for c in register.rank()] == ["VK stue"]

    def test_the_budget_adds_up(self):
        """Hele poenget: skille «hva rår jeg over» fra «hva skjer»."""
        register = CandidateRegister()
        register.update(
            NOW,
            [
                self._pump(watts=1150.0, watts_reported_at=NOW),
                LoadObservation(
                    stage="VK stue", kind=CLIMATE, priority=48,
                    measured_temp=20.5, measured_temp_reported_at=NOW,
                    baseline_setpoint=22.0, comfort_floor=18.0,
                    watts=3471.0, watts_reported_at=NOW,
                ),
            ],
        )
        assert register.total_committed_kw() == pytest.approx(1.15)
        assert register.total_available_kw() == pytest.approx(3.471)
        assert register.total_observed_kw() == pytest.approx(4.621)

    def test_dead_clamp_falls_back_to_configured(self):
        """Uten klemme i dag er anslaget alt vi har - men det er flagget."""
        register = CandidateRegister()
        result = register.update(
            NOW,
            [self._pump(watts=0.0, watts_reported_at=NOW - timedelta(hours=5))],
        )["Varmepumpe"]
        assert result.presumed
        assert result.observed_kw == pytest.approx(1.2)

    def test_rejected_loads_still_report_their_draw(self):
        """Avvisning skal ikke skjule effekten, ellers ryker budsjettet.

        Hannah er over brytebudsjettet, men trekker fortsatt 799 W.
        """
        register = CandidateRegister()
        obs = LoadObservation(
            stage="Hannah varmeovn", kind=CLIMATE, priority=20,
            hvac_action="heating", measured_temp=9.5,
            measured_temp_reported_at=NOW, baseline_setpoint=10.0,
            comfort_floor=10.0, watts=799.0, watts_reported_at=NOW,
            max_operations=1,
        )
        register.update(NOW, [obs])
        register.note_action("Hannah varmeovn", NOW)
        spent = register.update(NOW, [obs])["Hannah varmeovn"]
        assert not spent.eligible
        assert spent.reason == REASON_BUDGET_SPENT
        assert spent.available_kw == 0.0
        assert spent.observed_kw == pytest.approx(0.799)


class TestHousekeeping:
    def test_unavailable_load_is_rejected_first(self):
        register = CandidateRegister()
        result = register.update(
            NOW,
            [
                LoadObservation(
                    stage="VK bad", kind=CLIMATE, available=False,
                    watts=1368.0, watts_reported_at=NOW,
                )
            ],
        )["VK bad"]
        assert not result.eligible
        assert result.reason == REASON_UNAVAILABLE

    def test_removed_loads_are_forgotten(self):
        """Trappa er subentries i UI-et: laster kommer og går."""
        register = CandidateRegister()
        obs = LoadObservation(
            stage="Gammel ovn", kind=SWITCH, switch_on=True,
            watts=900.0, watts_reported_at=NOW,
        )
        register.update(NOW, [obs])
        register.note_action("Gammel ovn", NOW)
        assert register.operations("Gammel ovn") == 1

        later = NOW + timedelta(minutes=1)
        register.update(
            later,
            [
                LoadObservation(
                    stage="Ny ovn", kind=SWITCH, switch_on=True,
                    watts=900.0, watts_reported_at=later,
                )
            ],
        )
        assert "Gammel ovn" not in register.last
        assert register.operations("Gammel ovn") == 0

    def test_as_dict_is_serialisable_for_attributes(self):
        register = CandidateRegister()
        register.update(
            NOW,
            [
                LoadObservation(
                    stage="VK stue", kind=CLIMATE, priority=9,
                    measured_temp=20.5, baseline_setpoint=22.0, comfort_floor=18.0,
                    watts=3471.0, watts_reported_at=NOW,
                )
            ],
        )
        dumped = register.as_dict()["VK stue"]
        assert dumped["kvalifisert"] is True
        assert dumped["grunn"] == REASON_OK
        assert dumped["tilgjengelig_kw"] == pytest.approx(3.471)
        assert "reserve_c" in dumped

    def test_empty_ladder_is_harmless(self):
        register = CandidateRegister()
        assert register.update(NOW, []) == {}
        assert register.total_available_kw() == 0.0
        assert register.rank() == []


class TestExternalSetpoint:
    """Badet: settpunktet er et styresignal fra `bad_varme.yaml`, ikke en
    komforttemperatur.

    `climate.vk_bad` brukes som kontaktor. Hysteresen i HA skriver 28 for
    «på» og 8 for «av», på hver rapport fra badets BLE-sensor. Alt vakten
    skriver blir overskrevet innen minuttet.
    """

    BATHROOM = {
        "stage": "VK bad",
        "kind": CLIMATE,
        # MV kommer fra badets egen sensor, ikke fra termostaten — den står
        # i gangen og meldte 20,9 mens badet lå på 20,6.
        "measured_temp": 20.6,
        "baseline_setpoint": 28.0,
        "effective_setpoint": 28.0,
        "comfort_floor": 18.0,
        "reduce_degrees": 3.0,
    }

    def test_an_externally_held_setpoint_is_cut_by_switching_off(self):
        register = CandidateRegister()
        result = feed(
            register, {**self.BATHROOM, "external_setpoint": True}, [536.0]
        )
        assert result.eligible
        assert result.cut_action == ACTION_OFF
        assert result.hard_off_required

    def test_without_the_flag_the_same_load_gets_a_setpoint_write(self):
        """Kontrollen som viser at det er flagget som utgjør forskjellen.

        28 − 3 = 25 biter ikke på MV 20,6, så verbtrappa faller til gulvet
        og skriver 18 — som `bad_varme.yaml` overskriver med 28 på neste
        sensorrapport. Det er skrivekrigen, og den er hele poenget.
        """
        register = CandidateRegister()
        result = feed(register, self.BATHROOM, [536.0])
        assert result.cut_action == ACTION_FLOOR

    def test_the_comfort_floor_still_protects_the_room(self):
        """`av` slår av termostatens egen frostsikring, så gulvet må stå."""
        register = CandidateRegister()
        result = feed(
            register,
            {**self.BATHROOM, "external_setpoint": True, "measured_temp": 16.0},
            [536.0],
        )
        assert not result.eligible
        assert result.reason == REASON_BELOW_FLOOR

    def test_off_is_chosen_even_when_the_temperature_cannot_be_trusted(self):
        """Her gjelder *ikke* regelen om mildeste inngrep.

        Ellers velger registeret en senking når MV er ukjent, fordi en
        senking er reversibel og billig. Men når settpunktet eies utenfra
        biter ingen senking uansett hvor fersk MV er, så en senking er bare
        en skriving som taper. Reserven blir ukjent, og lasten rangeres
        sist — det er der forsiktigheten ligger.
        """
        register = CandidateRegister()
        stale = NOW - timedelta(hours=2)
        observation = LoadObservation(
            **{
                **self.BATHROOM,
                "external_setpoint": True,
                "measured_temp_reported_at": stale,
                "watts": 536.0,
                "watts_reported_at": NOW,
            }
        )
        result = register.update(NOW, [observation])["VK bad"]
        assert not result.temp_trusted
        assert result.cut_action == ACTION_OFF
        assert result.hold_seconds == 0
