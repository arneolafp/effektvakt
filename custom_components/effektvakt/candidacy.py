"""Kandidatregisteret: hvor er det noe å hente, akkurat nå.

Free of Home Assistant imports so it can be unit tested without a running
HA, same seam as metering.py and peak_guard.py. The HA layer builds the
LoadObservation objects; nothing in this module knows an entity id, and the
ladder is passed in as data. Add or remove a load in the UI and this module
follows without a change.

Hvorfor dette er et *løpende* register, og ikke en sjekk på kuttetidspunktet:
vakten pleide å oppdage nyttelose kutt sekvensielt, ett tick av gangen, mens
timen rant ut. 6. november 2026 bokførte den 9,49 kW spart mens den faktisk
sparte 3,44 - fem av syv «kuttede» trinn trakk null watt, fordi målt verdi
allerede lå over settpunktet og ovnene sto i ro. Med registeret vet vakten
hva som finnes i det øyeblikket prognosen krysser grensen, og kan ta én
beslutning i stedet for ni oppdagelser.

Rangordenen mellom signalene er det viktigste her: **måleren har forrang.**
En termostat som ber om varme til en ovn som er slått av på pluggen melder
`hvac_action: heating` i det uendelige. Brukes den som kandidatbevis, bokfører
vakten en sparing som ikke finnes. Intensjon brukes bare når måleren mangler
eller er frosset.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime

SWITCH = "switch"
CLIMATE = "climate"

# Termostatene pulsbreddemodulerer selv: en panelovn på 0,8 kW styrer
# effekten ved å slå sitt eget relé av og på. Leser du øyeblikkseffekt i
# av-halvdelen av dens egen syklus, konkluderer du feil. Derfor et vindu, og
# derfor *maks* over vinduet heller enn snittet.
WINDOW_SECONDS = 300.0

# Schmitt-trigger. Asymmetrisk med vilje: et rom som ligger på vippen mellom
# MV og SP skal ikke flippe kandidatur med målestøyen, for da thrasher vakten.
ENTER_W = 100.0
EXIT_W = 50.0

# Over dette regnes effektmålingen som frosset. Laderens effektsensor sto
# fast på 1394,9 i et døgn etter en HA-omstart; uten denne sjekken ville
# vakten trodd at laderen trakk 1,4 kW med bilen frakoblet.
STALE_SECONDS = 600.0

# Temperaturen tåler mer slark enn effekten: et BLE-termometer melder
# sjeldnere enn en effektmåler, og et rom endrer seg langsomt. Men den må
# ha *en* grense, for MV styrer både rangeringen og verbvalget.
#
# Kontoret 8. november er tilfellet: `sensor.bluetooth_proxy_kontor_temperatur`
# sto fast på 5,69 i to og en halv time mens rommet faktisk var 14,4.
# Termostaten holdt pluggen på ut fra den døde avlesningen. Uten denne
# sjekken ville registeret trodd at rommet lå ni grader under gulvet og
# valgt ACTION_OFF på et rom som ikke trengte noe som helst.
TEMP_STALE_SECONDS = 1800.0

# Hvor langt *under* komfortgulvet et rom må ha falt før vakten nekter å
# røre det. Merk at dette ikke er en port på oppspart varme: et kaldt rom
# som varmes mot settpunkt faller ikke når du pauser det, det slutter bare
# å klatre. Hadde reserven vært en port, ville ingen last vært kandidat
# 6. november - alle rom lå på ~10 grader med gulv på 10, og vakten ville
# vært handlingslammet i nettopp det tilfellet den finnes for. Reserven
# styrer derfor *rangeringen*, ikke adgangen. Denne grensen er bare
# froste- og muggvernet.
FLOOR_GRACE = 1.0
# En settpunktsenking stopper varmen bare hvis det nye settpunktet faktisk
# havner under målt verdi. Marginen hindrer at vi tror den biter på vippen.
EFFECT_BAND = 0.1

# Brytninger per enhet per klokketime. Termostatene skriver settpunkt til
# flash, og reléene sliter på kontaktene når de brytes under last. Budsjettet
# binder bare i timer der vakten faktisk jobber, så fire er rikelig innenfor
# utholdenheten - det er de korte syklusene som sliter, ikke antallet i seg selv.
DEFAULT_MAX_OPERATIONS = 4
DEFAULT_COOLING_RATE = 1.0         # grader/time, konservativt; per rom i konfig
DEFAULT_DEFERRAL_SECONDS = 3600.0  # for brytere, som ikke har temperatur

# Verbet vakten bør bruke på denne lasten. En trapp, ikke et valg.
#
# `av` er riktig i kaldstarten - et rom på 10 grader med settpunkt 20 lar seg
# ikke stoppe av noen senking - men det er bevisst det *siste* trinnet, fordi
# `hvac_mode: off` slår av termostatens egen frostsikring. Med et senket
# settpunkt er verste utfall et rom på 17 grader; med `off` er verste utfall
# et rom som står av til noen oppdager det. Derfor må den som armerer `av`
# også garantere en øvre grense for hvor lenge, og gjenopprette ved omstart.
ACTION_REDUCE = "senk"
ACTION_FLOOR = "til_gulv"
ACTION_OFF = "av"

REASON_OK = "ok"
REASON_UNAVAILABLE = "utilgjengelig"
REASON_ALREADY_OFF = "allerede av"
REASON_IDLE = "i ro"
REASON_NO_DRAW = "ber om varme, trekker ingenting"
REASON_STALE_METER = "måler frosset"
REASON_NO_METER = "ingen måler"
REASON_BELOW_FLOOR = "under gulvet"
REASON_BUDGET_SPENT = "brytebudsjett brukt"
REASON_OBSERVE_ONLY = "bare målt"


class PowerWindow:
    """Rullerende vindu av effektmålinger for én last.

    Maks over vinduet, ikke snitt: poenget er å finne ut om lasten *kan*
    trekke effekt, og en PWM-dipp til null betyr ikke at den er i ro.
    """

    def __init__(self, window_seconds: float = WINDOW_SECONDS) -> None:
        self.window_seconds = window_seconds
        self._samples: deque[tuple[datetime, float]] = deque()

    def add(self, now: datetime, watts: float) -> None:
        self._samples.append((now, watts))
        self._trim(now)

    def _trim(self, now: datetime) -> None:
        cutoff = now.timestamp() - self.window_seconds
        while self._samples and self._samples[0][0].timestamp() < cutoff:
            self._samples.popleft()

    @property
    def sample_count(self) -> int:
        return len(self._samples)

    def maximum(self, default: float = 0.0) -> float:
        if not self._samples:
            return default
        return max(watts for _, watts in self._samples)


@dataclass(frozen=True)
class LoadObservation:
    """Alt registeret trenger å vite om én last, denne tikken.

    Bygges av HA-laget. Felter som ikke kan leses sendes som None, og
    registeret velger da et annet signal heller enn å gjette.
    """

    stage: str
    kind: str = SWITCH
    available: bool = True
    priority: int = 50
    configured_kw: float = 1.5

    # Måles og telles i budsjettet, men kuttes aldri. Varmepumpen er
    # tilfellet: kompressoren tåler ikke sykling, så den skal aldri i
    # trappa - men den trakk ~1,1 kW av et tak på 4,5 den 6. november uten
    # at vakten visste det. Uten denne posten svarer registeret på «hvor
    # mye kan jeg fjerne» og ikke på «hvor mye av timen rår jeg over».
    observe_only: bool = False

    # Brytere
    switch_on: bool | None = None

    # Måling
    watts: float | None = None
    watts_reported_at: datetime | None = None

    # Klima
    hvac_action: str | None = None
    measured_temp: float | None = None       # MV
    measured_temp_reported_at: datetime | None = None
    baseline_setpoint: float | None = None   # SP grunnlinje, ikke det vakten skrev
    effective_setpoint: float | None = None  # det som står nå
    comfort_floor: float = 10.0
    reduce_degrees: float = 3.0

    # Settpunktet eies av en annen regulator, som skriver det om igjen så
    # fort vakten rører det. Badet er tilfellet: `bad_varme.yaml` bruker
    # `climate.vk_bad` som kontaktor og skriver 28 for «på» og 8 for «av»,
    # på hver rapport fra badets BLE-sensor. Tallet er et styresignal, ikke
    # en komforttemperatur, og en senking til 25 betyr ingenting.
    #
    # For slike laster er `av` det eneste verbet som biter, og det biter
    # nettopp fordi den andre regulatoren bare kaller `set_temperature`:
    # en avslått termostat tar imot sine 28 uten å varme, ingen av dem
    # skriver mer, og skrivekrigen oppstår aldri. Uten dette flagget
    # havner de to i en runde per minutt i det uendelige.
    external_setpoint: bool = False

    cooling_rate_c_per_h: float = DEFAULT_COOLING_RATE
    deferral_seconds: float = DEFAULT_DEFERRAL_SECONDS
    max_operations: int = DEFAULT_MAX_OPERATIONS


@dataclass(frozen=True)
class Candidacy:
    """Svaret for én last: er det noe å hente, hvor mye, og hva koster det."""

    stage: str
    eligible: bool
    reason: str
    # Hva et kutt ville frigjøre. Null når lasten ikke kan kuttes.
    available_kw: float = 0.0
    # Hva lasten trekker nå, uansett om den kan kuttes. Settes også på
    # avviste laster, så budsjettet kan gjøres opp selv om trappa er tom.
    observed_kw: float = 0.0
    # Sann når available_kw er antatt fra konfigurasjon heller enn målt.
    presumed: bool = False
    reserve_c: float | None = None
    hold_seconds: float | None = None
    cut_cost: float | None = None
    # Hvilket verb som faktisk stopper denne lasten: ACTION_REDUCE,
    # ACTION_FLOOR eller ACTION_OFF. Brytere er alltid ACTION_OFF.
    cut_action: str = ACTION_OFF
    # Falsk når MV ikke kan stoles på. Da er reserven ukjent, lasten
    # rangeres sist, og verbet holdes på settpunktsiden.
    temp_trusted: bool = True
    operations_this_hour: int = 0

    @property
    def hard_off_required(self) -> bool:
        """Sann når ingen settpunktskriving vil stoppe lasten."""
        return self.cut_action == ACTION_OFF

    def as_dict(self) -> dict:
        out: dict = {
            "kvalifisert": self.eligible,
            "grunn": self.reason,
            "tilgjengelig_kw": round(self.available_kw, 3),
        }
        if self.observed_kw:
            out["målt_kw"] = round(self.observed_kw, 3)
        if self.presumed:
            out["antatt"] = True
        if self.reserve_c is not None:
            out["reserve_c"] = round(self.reserve_c, 2)
        if self.hold_seconds is not None:
            out["holdetid_s"] = round(self.hold_seconds)
        if self.cut_cost is not None:
            out["kuttekostnad"] = round(self.cut_cost, 2)
        if self.eligible:
            out["handling"] = self.cut_action
        if not self.temp_trusted:
            out["mv_frosset"] = True
        if self.operations_this_hour:
            out["brytninger"] = self.operations_this_hour
        return out


def cut_cost(priority: float, hold_seconds: float) -> float:
    """Hva det koster å ta denne lasten. Lavest kuttes først.

    Prioritet delt på hvor lenge lasten tåler å være nede. Et rom med mye
    varme på bok og lav prioritet er billig; stua rett under settpunkt er dyr.
    """
    hours = max(hold_seconds, 60.0) / 3600.0
    return priority / hours


class CandidateRegister:
    """Holder effektvinduer, kandidatur-låser og brytebudsjett per last."""

    def __init__(
        self,
        window_seconds: float = WINDOW_SECONDS,
        stale_seconds: float = STALE_SECONDS,
        temp_stale_seconds: float = TEMP_STALE_SECONDS,
    ) -> None:
        self.window_seconds = window_seconds
        self.stale_seconds = stale_seconds
        self.temp_stale_seconds = temp_stale_seconds
        self._windows: dict[str, PowerWindow] = {}
        self._drawing: dict[str, bool] = {}
        self._operations: dict[str, int] = {}
        self._hour: tuple[int, int, int, int] | None = None
        self._last: dict[str, Candidacy] = {}

    # ------------------------------------------------------------------
    def note_action(self, stage: str, now: datetime) -> None:
        """Meld inn at vakten faktisk brøt denne lasten."""
        self._roll_hour(now)
        self._operations[stage] = self._operations.get(stage, 0) + 1

    def operations(self, stage: str) -> int:
        return self._operations.get(stage, 0)

    def _roll_hour(self, now: datetime) -> None:
        stamp = (now.year, now.month, now.day, now.hour)
        if self._hour != stamp:
            self._hour = stamp
            self._operations = {}

    def _window(self, stage: str) -> PowerWindow:
        window = self._windows.get(stage)
        if window is None:
            window = PowerWindow(self.window_seconds)
            self._windows[stage] = window
        return window

    def forget(self, stages: set[str]) -> None:
        """Rydd bort laster som ikke lenger finnes i trappa."""
        for store in (self._windows, self._drawing, self._operations, self._last):
            for stage in list(store):
                if stage not in stages:
                    del store[stage]

    # ------------------------------------------------------------------
    def update(
        self, now: datetime, observations: list[LoadObservation]
    ) -> dict[str, Candidacy]:
        """Én runde. Returnerer kandidatur per last."""
        self._roll_hour(now)
        self.forget({obs.stage for obs in observations})

        result: dict[str, Candidacy] = {}
        for obs in observations:
            if obs.watts is not None:
                self._window(obs.stage).add(now, obs.watts)
            result[obs.stage] = self._assess(now, obs)
        self._last = result
        return result

    @property
    def last(self) -> dict[str, Candidacy]:
        return dict(self._last)

    def _fresh(self, now: datetime, obs: LoadObservation) -> bool:
        """Er effektmålingen til å stole på?"""
        if obs.watts is None:
            return False
        if obs.watts_reported_at is None:
            # Ingen tidsstempel å vurdere; stol på verdien.
            return True
        age = (now - obs.watts_reported_at).total_seconds()
        return age <= self.stale_seconds

    def _temp_trusted(self, now: datetime, obs: LoadObservation) -> bool:
        """Er MV til å stole på?"""
        if obs.measured_temp is None:
            return False
        if obs.measured_temp_reported_at is None:
            # Ingen tidsstempel å vurdere; stol på verdien.
            return True
        age = (now - obs.measured_temp_reported_at).total_seconds()
        return age <= self.temp_stale_seconds

    def _drawing_latch(self, stage: str, window_max: float) -> bool:
        """Schmitt-trigger på vindusmaks."""
        latched = self._drawing.get(stage, False)
        if window_max >= ENTER_W:
            latched = True
        elif window_max <= EXIT_W:
            latched = False
        self._drawing[stage] = latched
        return latched

    def _assess(self, now: datetime, obs: LoadObservation) -> Candidacy:
        ops = self._operations.get(obs.stage, 0)

        if not obs.available:
            return Candidacy(
                stage=obs.stage,
                eligible=False,
                reason=REASON_UNAVAILABLE,
                operations_this_hour=ops,
            )

        # Målerens dom først. Den avgjør ikke bare kandidaturet, men også
        # hva lasten trekker - og det tallet skal følge med selv når lasten
        # avvises, ellers kan ikke budsjettet gjøres opp.
        fresh = self._fresh(now, obs)
        presumed = not fresh
        if fresh:
            window_max = self._window(obs.stage).maximum()
            drawing = self._drawing_latch(obs.stage, window_max)
            observed_kw = window_max / 1000.0 if drawing else 0.0
        else:
            # Måleren mangler eller er frosset. Da er intensjon det eneste
            # vi har, og tallet er et anslag som verifiseringen må prøve.
            drawing = self._intends_to_draw(obs)
            observed_kw = obs.configured_kw if drawing else 0.0

        def no(reason: str) -> Candidacy:
            return Candidacy(
                stage=obs.stage,
                eligible=False,
                reason=reason,
                observed_kw=observed_kw,
                presumed=presumed,
                operations_this_hour=ops,
            )

        if obs.observe_only:
            # Telles, aldri kuttes. Ingen rangering, ingen verb.
            return no(REASON_OBSERVE_ONLY)

        if obs.kind == SWITCH and obs.switch_on is False:
            return no(REASON_ALREADY_OFF)

        reserve_c: float | None = None
        hold_seconds = obs.deferral_seconds
        temp_trusted = True

        if obs.kind == CLIMATE:
            # Her sto det en gang en port: «settpunktet står allerede på
            # gulvet, altså ingenting å hente». Den var riktig da senking
            # var eneste verktøy, men verb-trappa gjorde den feil - en last
            # som trekker strøm kan stoppes med `hvac_mode: off` selv om
            # settpunktet ikke kan flyttes. Hannah-ovnen 8. november er
            # tilfellet: settpunkt 10, gulv 10, og 799 W i veggen.
            #
            # Porten var også overflødig: settpunkt på gulvet *og* trekker
            # strøm betyr at MV ligger under gulvet, og det er nettopp det
            # FLOOR_GRACE nedenfor avgjør.
            temp_trusted = self._temp_trusted(now, obs)
            if temp_trusted:
                reserve_c = obs.measured_temp - obs.comfort_floor
                if reserve_c < -FLOOR_GRACE:
                    # Rommet har falt gjennom gulvet. Det trenger varme, ikke
                    # mindre av den.
                    return no(REASON_BELOW_FLOOR)
                rate = max(obs.cooling_rate_c_per_h, 0.01)
                # Null reserve gir null holdetid, som cut_cost klemmer til
                # gulvet sitt. Lasten blir da den dyreste i trappa - lovlig,
                # men sist i køen.
                hold_seconds = max(reserve_c, 0.0) / rate * 3600.0
            else:
                # Ukjent MV: vi kan verken regne reserve eller avgjøre om et
                # verb biter. Da rangeres lasten sist heller enn å gjette,
                # og froste-vernet kan ikke brukes - derfor holdes verbet
                # også på settpunktsiden nedenfor.
                hold_seconds = 0.0

        if ops >= obs.max_operations:
            return no(REASON_BUDGET_SPENT)

        if not drawing:
            # Her skiller vi de to måtene å trekke null watt på. Den andre
            # er en feil som ellers blir stående i årevis.
            return no(
                REASON_NO_DRAW if obs.hvac_action == "heating" else REASON_IDLE
            )

        if presumed:
            reason = (
                REASON_STALE_METER
                if obs.watts_reported_at is not None
                else REASON_NO_METER
            )
        else:
            reason = REASON_OK

        action = self._cut_action(obs, temp_trusted)

        return Candidacy(
            stage=obs.stage,
            eligible=True,
            reason=reason,
            available_kw=observed_kw,
            observed_kw=observed_kw,
            presumed=presumed,
            reserve_c=reserve_c,
            hold_seconds=hold_seconds,
            cut_cost=cut_cost(obs.priority, hold_seconds),
            cut_action=action,
            temp_trusted=temp_trusted,
            operations_this_hour=ops,
        )

    @staticmethod
    def _intends_to_draw(obs: LoadObservation) -> bool:
        """Siste utvei når måleren ikke kan brukes: hva lasten *vil*.

        Merk at dette aldri overprøver en fersk måling - det er bare
        fallbacken. Kontoret 8. november er grunnen til at rangordenen må
        være slik: termostaten meldte `heating` på en ovn uten strøm.
        """
        if obs.kind == SWITCH:
            return bool(obs.switch_on)
        return obs.hvac_action != "idle"

    @staticmethod
    def _cut_action(obs: LoadObservation, temp_trusted: bool) -> str:
        """Hvilket verb som faktisk stopper lasten.

        En trapp, og `av` er bevisst siste trinn: `hvac_mode: off` slår av
        termostatens egen frostsikring, så den skal bare brukes når ingen
        settpunktskriving kan bite.
        """
        if obs.kind == SWITCH:
            return ACTION_OFF

        if obs.external_setpoint:
            # Settpunkttrappa hoppes over med vilje. Den hviler på at et
            # skrevet settpunkt står, og her står det ikke: eieren skriver
            # sitt eget tilbake innen minuttet. Frostsikringen som `av` slår
            # av erstattes av to ting — `max_off_seconds` i vakten, som
            # garanterer at holdet slippes, og den andre regulatoren, som tar
            # over i samme øyeblikk termostaten slås på igjen.
            #
            # Dette er en bro, ikke en endestasjon: hysteresen i HA finnes
            # bare fordi termostaten ikke har en føler i rommet sitt. Får
            # den en, blir settpunktet et settpunkt og trappa over gjelder
            # også her. Flagget blir likevel stående for VVB-en og andre
            # laster som styres utenfra.
            return ACTION_OFF

        if not temp_trusted or obs.baseline_setpoint is None:
            # Uten pålitelig MV kan vi ikke vite om noe biter. Da velges det
            # *mildeste* inngrepet, ikke det sterkeste: å klemme et rom til
            # gulvet på manglende informasjon er overreaksjon, og det er slik
            # man får folk til å skru av vakten. Biter ikke senkingen, ser
            # vakten det neste tick fordi lasten fortsatt trekker — og går
            # videre til neste kandidat. Registeret gjør nettopp det billig.
            return ACTION_REDUCE

        mv = obs.measured_temp
        lowered = max(obs.baseline_setpoint - obs.reduce_degrees, obs.comfort_floor)
        if lowered < mv - EFFECT_BAND:
            return ACTION_REDUCE
        if obs.comfort_floor < mv - EFFECT_BAND:
            return ACTION_FLOOR
        return ACTION_OFF

    # ------------------------------------------------------------------
    def rank(self, candidacies: dict[str, Candidacy] | None = None) -> list[Candidacy]:
        """Kvalifiserte laster, billigste kutt først."""
        source = self._last if candidacies is None else candidacies
        eligible = [c for c in source.values() if c.eligible]
        return sorted(eligible, key=lambda c: (c.cut_cost or 0.0, c.stage))

    def total_available_kw(
        self, candidacies: dict[str, Candidacy] | None = None
    ) -> float:
        """Hele den styrbare takhøyden.

        Dette er tallet vakten manglet 6. november: trengte den å fjerne
        1,7 kWh, kunne den sagt «dette går» eller «dette går ikke» med en
        gang, i stedet for å oppdage svaret ett minutt av gangen.
        """
        source = self._last if candidacies is None else candidacies
        return sum(c.available_kw for c in source.values() if c.eligible)

    def total_committed_kw(
        self, candidacies: dict[str, Candidacy] | None = None
    ) -> float:
        """Den delen av timen vakten ikke rår over.

        Varmepumpen og andre `observe_only`-laster. Fredag var dette ~1,1 kW
        av et tak på 4,5 - nesten en fjerdedel, og usynlig for vakten. Uten
        dette tallet kan den ikke svare på om en time er mulig i det hele
        tatt, bare på hva den har å gi.
        """
        source = self._last if candidacies is None else candidacies
        return sum(
            c.observed_kw
            for c in source.values()
            if c.reason == REASON_OBSERVE_ONLY
        )

    def total_observed_kw(
        self, candidacies: dict[str, Candidacy] | None = None
    ) -> float:
        """Alt som måles, kuttbart eller ikke."""
        source = self._last if candidacies is None else candidacies
        return sum(c.observed_kw for c in source.values())

    def as_dict(
        self, candidacies: dict[str, Candidacy] | None = None
    ) -> dict[str, dict]:
        source = self._last if candidacies is None else candidacies
        return {stage: c.as_dict() for stage, c in source.items()}
