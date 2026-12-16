"""Measurement logic, free of Home Assistant imports so it can be unit tested.

Replaces the chain that used to live in packages/solutions/effektvakt.yaml:
a statistics sensor for smoothing, a Riemann integral for energy, and a
utility meter to reset it every hour.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

STEP_5 = "5"
STEP_10 = "10"
STEP_AUTO = "auto"

# Norwegian capacity tariff steps, in kWh consumed within one clock hour.
STEPS = {STEP_5: 5.0, STEP_10: 10.0}

# Summer tariff period for the automatic choice: April through September.
SUMMER_MONTHS = range(4, 10)


def resolve_ceiling(step: str, now: datetime) -> float:
    """The tariff step itself, without any margin. Auto picks by season."""
    if step == STEP_AUTO:
        return STEPS[STEP_5] if now.month in SUMMER_MONTHS else STEPS[STEP_10]
    return STEPS.get(step, STEPS[STEP_10])


def resolve_limit(step: str, margin: float, now: datetime) -> float:
    """Effective limit the guard steers at: chosen step minus safety margin."""
    return max(resolve_ceiling(step, now) - margin, 0.5)


class PowerSmoother:
    """Rolling mean of instantaneous power over a time window.

    The projection multiplies current power by the rest of the hour, so a
    ten-second spike must not read as a cut-worthy trend.
    """

    def __init__(self, window_seconds: float = 120.0) -> None:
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

    def mean(self, default: float = 0.0) -> float:
        if not self._samples:
            return default
        return sum(watts for _, watts in self._samples) / len(self._samples)


class HourlyEnergy:
    """Energy consumed so far in the current clock hour, in kWh.

    Integrates power over time and resets on the hour, which is the period
    the capacity tariff is measured over.
    """

    def __init__(self) -> None:
        self.value = 0.0
        # Sluttverdien for timen som nettopp gikk. Døgnet bokføres på sin
        # høyeste time, så en avsluttet time er et tall som ikke kan endres —
        # i motsetning til den løpende, som fortsatt vokser.
        self.last_completed: float | None = None
        self._last: datetime | None = None

    def seed(self, value: float, at: datetime) -> None:
        """Restore a value carried across a restart."""
        self.value = max(value, 0.0)
        self._last = at

    def update(self, now: datetime, watts: float) -> float:
        """Add the energy drawn since the previous update. Returns kWh this hour."""
        previous, self._last = self._last, now

        if previous is None:
            return self.value

        if (now.hour, now.date()) != (previous.hour, previous.date()):
            # Timen rullet. Målingen deles på timeskillet: det som ble brukt
            # før skillet tilhører timen som gikk, resten den nye.
            boundary = now.replace(minute=0, second=0, microsecond=0)

            # Uten dette forsvant strekket fra forrige måling til timeskillet
            # helt — opptil ett tick per time, alltid i minus. Og det er
            # nettopp den avsluttede timen som havner i avgiftsgrunnlaget.
            before = max((boundary - previous).total_seconds(), 0.0)
            self.value += (watts / 1000.0) * (before / 3600.0)
            self.last_completed = self.value

            after = max((now - boundary).total_seconds(), 0.0)
            self.value = (watts / 1000.0) * (after / 3600.0)
            return self.value

        seconds = (now - previous).total_seconds()
        if seconds <= 0:
            return self.value

        self.value += (watts / 1000.0) * (seconds / 3600.0)
        return self.value


@dataclass(frozen=True)
class DayPeak:
    """Døgnets høyeste time: hvor mye, og når."""

    kwh: float
    hour: int
    # Sann når timen ser ut til å ha arvet forbruk fra en tapt avlesning.
    suspect: bool = False

    @property
    def period(self) -> str:
        return f"{self.hour:02d}–{(self.hour + 1) % 24:02d}"


class MonthlyPeaks:
    """Grunnlaget nettleias effektledd faktisk prises ut fra.

    De fleste nettselskap bruker snittet av de **tre høyeste timesforbrukene
    på tre ulike døgn** i måneden. Døgnregelen er hele poenget: uten den ville
    tre dyre timer samme kveld talt tre ganger, og du ville betalt for en topp
    du bare hadde én gang.

    Derfor holdes én verdi per døgn — døgnets høyeste time — og snittet tas
    over de tre største av dem.
    """

    def __init__(self, count: int = 3) -> None:
        self.count = count
        self._peaks: dict[str, DayPeak] = {}
        self._month: tuple[int, int] | None = None

    def update(self, now: datetime, hour_energy: float) -> None:
        """Meld inn forbruket for timen som går nå."""
        month = (now.year, now.month)
        if self._month != month:
            self._month = month
            self._peaks = {}

        day = now.date().isoformat()
        current = self._peaks.get(day)
        # Streng ulikhet: ved uavgjort beholdes den første timen. Den løpende
        # timen vokser fra null, så den overtar først når den faktisk er størst.
        if current is None or hour_energy > current.kwh:
            self._peaks[day] = DayPeak(kwh=hour_energy, hour=now.hour)

    @property
    def days_counted(self) -> int:
        return len(self._peaks)

    def top_days(self) -> list[tuple[str, DayPeak]]:
        """De tellende døgnene, høyeste først."""
        ranked = sorted(self._peaks.items(), key=lambda kv: (-kv[1].kwh, kv[0]))
        return ranked[: self.count]

    def average(self) -> float | None:
        """Snittet av de tellende døgnene, eller None før noe er målt.

        Tidlig i måneden finnes færre enn tre døgn. Da snittes det over det
        som finnes — samme praksis som nettselskapene, og bedre enn å late
        som verdien er null.
        """
        top = self.top_days()
        if not top:
            return None
        return sum(peak.kwh for _, peak in top) / len(top)

    def highest(self) -> tuple[str, DayPeak] | None:
        """Månedens høyeste enkelttime, med døgnet den tilhørte.

        Utledes av de samme døgnverdiene som effektleddet. Å telle den
        separat ga to tall som kunne peke hver sin vei — og gjorde det:
        importen fylte det ene og ikke det andre.
        """
        if not self._peaks:
            return None
        return max(self._peaks.items(), key=lambda kv: kv[1].kwh)

    def as_peaks(self) -> dict[str, DayPeak]:
        return dict(self._peaks)

    def as_dict(self) -> dict[str, dict[str, float]]:
        return {
            day: {"kwh": peak.kwh, "hour": peak.hour, "suspect": peak.suspect}
            for day, peak in self._peaks.items()
        }

    def absorb(self, peaks: dict[str, DayPeak], replace: bool = False) -> int:
        """Ta inn døgnverdier utenfra og behold den høyeste per døgn.

        Brukt til å hente inn historikk fra HA sin egen statistikk. I
        motsetning til restore() kaster den ingenting: et døgn tas bare inn
        hvis verdien er minst like høy som den som allerede står, slik at en
        import aldri kan senke et grunnlag som er målt live.

        **Like store verdier tas inn.** Rettes en feil i hvordan historikken
        tolkes — for eksempel at måleren bokfører timen for sent — er kWh
        nøyaktig den samme, og bare timen endrer seg. Med streng ulikhet ville
        importen hoppet over hvert eneste døgn og rettingen aldri skjedd.

        `replace` overstyrer hele forsiktigheten. Det er for å bytte til en
        autoritativ kilde: nettselskapets egne timesverdier er fasit, også når
        de er lavere enn det vi selv har målt. En tapt avlesning gjør vårt tall
        for høyt, ikke for lavt, og da er det nettopp de lavere verdiene som
        er de riktige.
        """
        taken = 0
        for day, peak in peaks.items():
            current = self._peaks.get(day)
            if replace or current is None or peak.kwh >= current.kwh:
                self._peaks[day] = peak
                taken += 1
        return taken

    def set_day(self, day: str, peak: DayPeak) -> None:
        """Overstyr ett døgn med en verifisert verdi.

        I motsetning til absorb() kan denne senke. Den er til for tilfellet
        der Home Assistants egen statistikk er gal — en tapt avlesning slår
        to timer sammen — og nettselskapets tall er fasit. Da skal fasit inn,
        også når den er lavere enn det vi selv har målt.
        """
        self._peaks[day] = peak

    def restore(self, peaks: dict, now: datetime) -> None:
        """Hent tilbake døgnverdier etter omstart, men bare denne månedens.

        Tåler også det gamle formatet der hvert døgn var et bart tall uten
        time. Da mangler timen, og den rapporteres som ukjent i stedet for at
        hele måneden kastes.
        """
        month = f"{now.year:04d}-{now.month:02d}"
        self._month = (now.year, now.month)
        restored: dict[str, DayPeak] = {}

        for day, value in peaks.items():
            if not isinstance(day, str) or not day.startswith(month):
                continue
            if isinstance(value, dict):
                try:
                    restored[day] = DayPeak(
                        kwh=float(value["kwh"]),
                        hour=int(value.get("hour", -1)),
                        suspect=bool(value.get("suspect", False)),
                    )
                except (KeyError, TypeError, ValueError):
                    continue
            else:
                try:
                    restored[day] = DayPeak(kwh=float(value), hour=-1)
                except (TypeError, ValueError):
                    continue

        self._peaks = restored


# Et døgn har 24 timer, 23 når klokka stilles fram og 25 når den stilles
# tilbake. Færre enn 23 betyr at kilden ikke er ferdig med døgnet.
COMPLETE_DAY_HOURS = 23


def complete_days(hours: Iterable[tuple[datetime, float]]) -> set[str]:
    """Døgn kilden har levert ferdig.

    Et nettselskap som publiserer dagen etter har ikke dagens timer, og kan
    midt i publiseringen ha bare noen av gårsdagens. Et halvferdig døgn ser ut
    som et lavt døgn, og skal ikke få overskrive en topp som er målt riktig.
    """
    seen: dict[str, int] = {}
    for start, _ in hours:
        day = start.date().isoformat()
        seen[day] = seen.get(day, 0) + 1
    return {day for day, count in seen.items() if count >= COMPLETE_DAY_HOURS}


def daily_peaks_from_hours(hours: Iterable[tuple[datetime, float]]) -> dict[str, DayPeak]:
    """Gjør timesforbruk om til én topp per døgn.

    Tar (lokalt starttidspunkt, kWh) og returnerer døgnets høyeste time.
    Tidspunktene må være konvertert til lokal tid før de kommer hit: døgnet
    nettleia regner på er lokalt, så en topp 23:30 norsk tid hører til den
    dagen og ikke gårsdagen.

    Ikke-positive verdier hoppes over. En energiteller som nullstilles eller
    rulles tilbake gir negative endringer, og de er ikke forbruk.

    **Tapte avlesninger merkes.** En time på null rett før en stor time er
    signaturen på at telleren ikke ble lest: to timers forbruk havner samlet
    på den andre, og den ser ut som en topp den aldri var. Timen blir stående
    med verdien sin — måleren hos nettselskapet har den riktige fordelingen,
    og vi kan ikke gjette oss til den — men den merkes som mistenkelig så den
    ikke leses som et faktum.
    """
    peaks: dict[str, DayPeak] = {}
    previous_was_zero = False

    for start, kwh in sorted(hours, key=lambda pair: pair[0]):
        if kwh is None:
            continue
        if kwh <= 0:
            previous_was_zero = kwh == 0
            continue

        day = start.date().isoformat()
        current = peaks.get(day)
        if current is None or kwh > current.kwh:
            peaks[day] = DayPeak(
                kwh=float(kwh), hour=start.hour, suspect=previous_was_zero
            )
        previous_was_zero = False

    return peaks


# Under denne gir det ikke mening å stramme videre. Er måneden allerede tapt,
# hjelper det ingen å kutte alt som finnes resten av den.
MIN_LIMIT = 1.0


def floor_from_counted_days(other_days: list[float], count: int = 3) -> float | None:
    """Toppen som ikke koster noe: tredjeplassen blant de andre døgnene.

    Alt under den faller utenfor grunnlaget, og effektleddet blir det samme
    uansett. Å styre lavere er å gi fra seg komfort uten å kjøpe én kWh
    beskyttelse — marginen har ingenting å beskytte mot der.
    """
    others = sorted(other_days, reverse=True)
    if len(others) < count:
        return None
    return others[count - 1]


def headroom_for_today(
    target: float, other_days: list[float], count: int = 3
) -> float | None:
    """Hvor høyt dagens topp kan gå uten at effektleddet passerer target.

    En flat grense tar ikke hensyn til hva som allerede ligger i grunnlaget.
    Har to døgn brent seg fast på 5,3 og 4,8, er det mindre å gå på i dag enn
    et trinn på 5 skulle tilsi — og i en rolig måned er det mer.

    `other_days` er døgntoppene for alle andre døgn enn i dag.

    Returnerer None når dagens topp ikke kan flytte snittet. Det skjer i to
    tilfeller, og begge betyr at trinnet alene setter grensen:

    - Dagen ville ikke nådd opp blant de tellende uansett.
    - Måneden er allerede over target. Da er den tapt, og å stramme videre
      hjelper ingen — det ville bare fått vakten til å kutte alt, resten av
      måneden, til ingen nytte.
    """
    others = sorted(other_days, reverse=True)

    if len(others) < count:
        # Færre døgn enn som telles: dagen blir med i snittet uansett hvor
        # lav den er, og snittet tas over ett døgn mer enn det som finnes.
        divisor = len(others) + 1
        cap = target * divisor - sum(others)
        return cap if cap > 0 else None

    head = others[: count - 1]
    displaced = others[count - 1]
    cap = target * count - sum(head)

    if cap <= displaced:
        return None

    return cap


class OvershootLearner:
    """Måler hvor mye vakten rekker å sluke før et kutt biter.

    Dette er ikke brukerens sikkerhetsmargin — den er en preferanse om hvor
    mye komfort man vil gi avkall på. Dette er en egenskap ved anlegget:
    glattingen ligger to minutter etter, det kuttes ett trinn av gangen med
    pause imellom, og alt som brukes i mellomtiden er allerede bokført.

    **Bare timer der vakten faktisk ble prøvet teller.** De aller fleste timer
    kommer aldri i nærheten av grensen, og en overskytelse på null der betyr
    ikke at vakten er god — bare at den ikke ble testet. Lærte den av dem,
    ville påslaget krympe mot null på ren stillhet, og første gang det gjaldt
    sto den naken.

    Rullende maks over de siste prøvede timene. Det gir asymmetrien saken
    krever: påslaget hopper opp med én gang ved en ny overskytelse, og faller
    først når den gamle toppen faller ut av vinduet. For mye påslag koster litt
    komfort i noen timer. For lite koster et helt effekttrinn i tretti dager,
    og det kan ikke angres.
    """

    def __init__(self, window: int = 10, cap: float = 2.0) -> None:
        self.window = window
        self.cap = cap
        self._tested: deque[float] = deque(maxlen=window)

    def record(self, limit: float, hour_total: float) -> float:
        """Meld inn en time der vakten ble prøvet. Returnerer overskytelsen."""
        overshoot = max(hour_total - limit, 0.0)
        self._tested.append(overshoot)
        return overshoot

    @property
    def allowance(self) -> float:
        if not self._tested:
            return 0.0
        return min(max(self._tested), self.cap)

    @property
    def samples(self) -> list[float]:
        return [round(v, 3) for v in self._tested]

    def restore(self, samples: list[float]) -> None:
        self._tested = deque(
            (float(v) for v in samples if isinstance(v, (int, float))),
            maxlen=self.window,
        )
