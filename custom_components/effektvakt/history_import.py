"""Henter månedens døgntopper fra Home Assistants egen statistikk.

Sensoren for effektleddet begynner tom og bygger seg opp fra første hele time.
Men timesforbruket finnes allerede: enhver energisensor med `state_class:
total_increasing` får langtidsstatistikk, og den slettes ikke slik vanlig
historikk gjør. Da er det ingen grunn til å starte blindt.

Importen tar bare døgn som er høyere enn det som allerede står — den kan
aldri senke et grunnlag som er målt live.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .metering import DayPeak, complete_days, daily_peaks_from_hours

_LOGGER = logging.getLogger(__name__)


def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Første øyeblikk i måneden, og nå. Begge i lokal tid."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, now


def _local_hours(rows: list[dict]) -> list[tuple[datetime, float]]:
    """Statistikkrader → (lokal tid, kWh). Rader vi ikke forstår hoppes over."""
    hours: list[tuple[datetime, float]] = []

    for row in rows:
        change = row.get("change")
        if change is None:
            continue

        start = row.get("start")
        if isinstance(start, (int, float)):
            moment = dt_util.utc_from_timestamp(start)
        elif isinstance(start, datetime):
            moment = start
        else:
            continue

        hours.append((dt_util.as_local(moment), float(change)))

    return hours


async def async_import_month(
    hass: HomeAssistant, statistic_id: str, now: datetime, hour_offset: int = -1
) -> tuple[dict[str, DayPeak], set[str]]:
    """Les månedens timesstatistikk.

    Returnerer døgntoppene og hvilke døgn kilden har levert ferdig. Et
    nettselskap som publiserer dagen etter har ikke dagens timer, og et
    halvferdig døgn skal ikke kunne overskrive noe.

    Recorder importeres her inne, ikke på modulnivå. Modulen lastes når
    integrasjonen settes opp, og en tung import i hendelsesløkka er noe
    nyere Home Assistant med rette klager på. Her kjører den bare når
    tjenesten faktisk kalles.
    """
    # pylint: disable=import-outside-toplevel
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period

    # Hentes en time ekstra bakover, slik at forskyvningen ikke mister den
    # første timen i måneden.
    start, end = month_bounds(now)
    start = start + timedelta(hours=min(hour_offset, 0))

    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"change"},
    )

    rows = stats.get(statistic_id) or []
    if not rows:
        _LOGGER.warning(
            "Effektvakt: ingen timesstatistikk for %s i perioden %s–%s",
            statistic_id,
            start.isoformat(),
            end.isoformat(),
        )
    hours = _local_hours(rows)
    if hour_offset:
        hours = [(start + timedelta(hours=hour_offset), kwh) for start, kwh in hours]
    return daily_peaks_from_hours(hours), complete_days(hours)
