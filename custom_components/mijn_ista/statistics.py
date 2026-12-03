"""Daily long-term statistics for mijn.ista.nl.

ista publishes two kinds of numbers:

* a month-to-date estimate per service, refreshed roughly once a day and
  running about a day behind, and
* real meter readings, published every few days to a week.

This module keeps a small history of both (the API only returns the latest
values) and turns them into two external statistics per service:

* ``<id>_daily``        days covered by meter readings: the daily estimates
                        scaled so that every interval between two readings
                        adds up exactly to the meter difference;
* ``<id>_provisional``  days after the last meter reading: the raw estimate.
                        These move to ``_daily`` once the next reading arrives.

Each day is written as one hourly row at local midnight, so a statistics
graph with ``period: day`` shows the day's consumption on the right date.
Statistics are running sums, so when a day changes every later row changes
too. Only rows from the first changed day on are written; normally that is
the last few days, or the interval since the previous meter reading.

The computation is a pure function (``build_daily_series``) so it can be
unit-tested without Home Assistant.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from datetime import date, datetime, time, timedelta
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SERVICE_NAME_TRANSLATIONS

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

_UNITS: dict[str, tuple[str, str]] = {
    # API unit → (HA unit, statistics unit class)
    "Gigajoule": ("GJ", "energy"),
    "kWh": ("kWh", "energy"),
    "m3": ("m³", "volume"),
    "m³": ("m³", "volume"),
}


# ── history store ───────────────────────────────────────────────────────────


def _d(value: str) -> date | None:
    """Parse an API date ('30-11-2026' or '2026-11-30T00:00:00') to a date."""
    if not value:
        return None
    text = value[:10]
    try:
        if len(text) == 10 and text[2] == "-" and text[5] == "-":
            return datetime.strptime(text, "%d-%m-%Y").date()
        return date.fromisoformat(text)
    except ValueError:
        return None


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def empty_history() -> dict[str, Any]:
    """Return an empty history structure.

    Per service id (as string):
      obs       {"YYYY-MM": {"YYYY-MM-DD": month_to_date}}  boundary = start of day
      finals    {"YYYY-MM": month_total}
      readings  {"YYYY": {"YYYY-MM-DD": year_to_date}}      boundary = start of day
      totals    {"YYYY": whole_year_total}
    """
    return {}


def record(history: dict[str, Any], customer: Any, today: date) -> None:
    """Add the observations from one successful fetch to ``history``."""
    current_key = f"{today.year}-{today.month:02d}"
    for sid in {s for me in customer.monthly for s in me.services} | set(
        customer.annual
    ):
        svc = history.setdefault(
            str(sid), {"obs": {}, "finals": {}, "readings": {}, "totals": {}}
        )

        for me in customer.monthly:
            msd = me.services.get(sid)
            if msd is None:
                continue
            key = f"{me.year}-{me.month:02d}"
            start = date(me.year, me.month, 1)
            if key >= current_key:
                # Running month: a month-to-date estimate. The value covers
                # up to and including EDate when the API reports one,
                # otherwise everything before today.
                ends = [
                    _d(dc.e_date)
                    for dc in msd.device_consumptions
                    if _d(dc.e_date)
                ]
                boundary = max(ends) + timedelta(days=1) if ends else today
                boundary = min(max(boundary, start + timedelta(days=1)), today)
                if boundary <= start:
                    continue
                svc["obs"].setdefault(key, {})[boundary.isoformat()] = (
                    msd.total_consumption
                )
            else:
                svc["finals"][key] = msd.total_consumption

        annual = customer.annual.get(sid)
        if annual is None:
            continue
        for meters, ytd in (
            (annual.cur_meters, annual.total_now),
            (annual.comp_meters, annual.total_previous),
        ):
            ends = [_d(m.end_date) for m in meters if _d(m.end_date)]
            begins = [_d(m.begin_date) for m in meters if _d(m.begin_date)]
            if not ends:
                continue
            # EsDate is inclusive: the reading is valid at the start of the
            # next day.
            boundary = max(ends) + timedelta(days=1)
            year = str(min(begins).year if begins else max(ends).year)
            svc["readings"].setdefault(year, {})[boundary.isoformat()] = ytd
        cur_year = today.year
        if annual.total_whole_previous:
            svc["totals"][str(cur_year - 1)] = annual.total_whole_previous


# ── series computation (pure) ───────────────────────────────────────────────


@dataclass
class DailySeries:
    """Daily values per service, ascending by day."""

    days: list[date]
    confirmed: list[float]
    provisional: list[float]


def _estimates(svc: dict[str, Any], last_day: date) -> dict[date, tuple[float, bool]]:
    """Daily estimates from month-to-date observations and month totals.

    Returns day → (value, observed). ``observed`` is False for days whose
    value is a spread or an imputation rather than a one-day difference.
    """
    out: dict[date, tuple[float, bool]] = {}
    months = sorted(set(svc["obs"]) | set(svc["finals"]))
    for key in months:
        y, m = (int(p) for p in key.split("-"))
        start = date(y, m, 1)
        end = _next_month(start)
        final = svc["finals"].get(key)
        prev_key = f"{(start - timedelta(days=1)).year}-{(start - timedelta(days=1)).month:02d}"
        prev_final = svc["finals"].get(prev_key)
        points: list[tuple[date, float, bool]] = [(start, 0.0, True)]
        for b, v in sorted(svc["obs"].get(key, {}).items()):
            # Early in a month the sensor can still show last month's total,
            # and nothing can exceed this month's own total: both are not
            # this month's month-to-date value.
            if prev_final is not None and abs(float(v) - prev_final) < 1e-9:
                continue
            if final is not None and float(v) > final + 1e-9:
                continue
            # An unchanged (or slightly revised-down) month-to-date value
            # means ista published nothing new that day, not that nothing
            # was used: skip it so the next increase is spread over the
            # missed days.
            if float(v) <= points[-1][1]:
                continue
            points.append((date.fromisoformat(b), float(v), True))
        if key in svc["finals"]:
            points.append((end, float(svc["finals"][key]), False))
        points.sort(key=lambda p: p[0])

        month_days: dict[date, tuple[float, bool]] = {}
        for (b0, v0, _), (b1, v1, trusted) in zip(points, points[1:]):
            span = (b1 - b0).days
            if span <= 0:
                continue
            diff = max(v1 - v0, 0.0)
            # A month total that equals the last estimate says nothing about
            # the remaining days; mark them for imputation.
            unknown = not trusted and diff == 0.0
            observed = trusted and span == 1
            for i in range(span):
                day = b0 + timedelta(days=i)
                if day > last_day:
                    break
                month_days[day] = (None if unknown else diff / span, observed)  # type: ignore[assignment]

        obs_vals = [v for v, o in month_days.values() if o and v is not None]
        fill = sum(obs_vals) / len(obs_vals) if obs_vals else 0.0
        for day, (v, o) in month_days.items():
            out[day] = (fill, False) if v is None else (v, o)
    return out


def _readings(svc: dict[str, Any], today: date) -> list[tuple[date, date, float, bool]]:
    """Meter intervals as (start, end_exclusive, delta, closed_year)."""
    intervals: list[tuple[date, date, float, bool]] = []
    for year_s, points in svc["readings"].items():
        year = int(year_s)
        pts: dict[date, float] = {date(year, 1, 1): 0.0}
        for b, v in points.items():
            pts[date.fromisoformat(b)] = float(v)
        total = svc["totals"].get(year_s)
        if total is not None:
            pts[date(year + 1, 1, 1)] = float(total)
        ordered = sorted(pts.items())
        for (b0, v0), (b1, v1) in zip(ordered, ordered[1:]):
            if b1 > b0:
                intervals.append((b0, b1, max(v1 - v0, 0.0), year < today.year))
    return intervals


def build_daily_series(svc: dict[str, Any], today: date) -> DailySeries:
    """Combine estimates and meter readings into confirmed/provisional days."""
    last_day = today - timedelta(days=1)
    est = _estimates(svc, last_day)
    intervals = _readings(svc, today)
    reading_days = [d for s, e, _, _ in intervals for d in (s, e - timedelta(days=1))]
    if not est and not reading_days:
        return DailySeries([], [], [])

    first = min(list(est) + reading_days)
    last = min(max(list(est) + reading_days), last_day)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]

    confirmed: dict[date, float] = {}
    covered_until: date | None = None
    for start, end, delta, _ in intervals:
        span = [start + timedelta(days=i) for i in range((end - start).days)]
        weights = [est.get(d, (0.0, False))[0] for d in span]
        total_w = sum(weights)
        for d, w in zip(span, weights):
            confirmed[d] = delta * (w / total_w if total_w > 0 else 1 / len(span))
        if covered_until is None or end > covered_until:
            covered_until = end

    conf: list[float] = []
    prov: list[float] = []
    for d in days:
        if d in confirmed:
            conf.append(confirmed[d])
            prov.append(0.0)
        elif covered_until is not None and d >= covered_until:
            # After the last meter reading: provisional estimate.
            conf.append(0.0)
            prov.append(est.get(d, (0.0, False))[0])
        else:
            # Before the first reading: ista's own month figures are final.
            conf.append(est.get(d, (0.0, False))[0])
            prov.append(0.0)
    return DailySeries(days, conf, prov)


# ── writing to the recorder ─────────────────────────────────────────────────


def statistic_ids(cuid: str, description: str) -> tuple[str, str]:
    """Return (daily_id, provisional_id) for one service."""
    def _slug(text: str) -> str:
        cleaned = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in text.lower())
        while "__" in cleaned:
            cleaned = cleaned.replace("__", "_")
        return cleaned.strip("_")

    name = _slug(SERVICE_NAME_TRANSLATIONS.get(description, description)) or "service"
    base = f"{DOMAIN}:{_slug(cuid[:8]) or 'property'}_{name}"
    return f"{base}_daily", f"{base}_provisional"


def _local_midnight_utc(d: date) -> datetime:
    return dt_util.as_utc(
        datetime.combine(d, time.min, tzinfo=dt_util.get_default_time_zone())
    )


def _cumulative(values: list[float]) -> list[float]:
    out: list[float] = []
    total = 0.0
    for v in values:
        total += v
        out.append(round(total, 6))
    return out


def first_changed(
    days: list[date], sums: list[float], written: dict[date, float]
) -> int | None:
    """Index of the first day whose running sum differs from what is stored.

    Statistics are a running sum, so a change on one day shifts every later
    row; everything from that day on has to be written, nothing before it.
    Returns None when nothing changed.
    """
    for i, (d, s) in enumerate(zip(days, sums)):
        old = written.get(d)
        if old is None or abs(old - s) > 1e-6:
            return i
    return None


class StatisticsWriter:
    """Writes the daily series, touching only rows that changed.

    It remembers what it last wrote per statistic. After a restart it reads
    the stored rows back from the recorder once (a read, not a write), so a
    restart does not rewrite the whole history either.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._written: dict[str, dict[date, float]] = {}

    async def _load(self, stat_id: str, since: date) -> dict[date, float]:
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            statistics_during_period,
        )

        stats = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            _local_midnight_utc(since),
            None,
            {stat_id},
            "hour",
            None,
            {"sum"},
        )
        out: dict[date, float] = {}
        for row in stats.get(stat_id, []):
            start = row["start"]
            when = (
                dt_util.utc_from_timestamp(start)
                if isinstance(start, (int, float))
                else start
            )
            if row.get("sum") is not None:
                out[dt_util.as_local(when).date()] = round(float(row["sum"]), 6)
        return out

    async def async_write(
        self, customer: Any, history: dict[str, Any], today: date
    ) -> int:
        """Write changed rows for every service; returns the number written."""
        if "recorder" not in self.hass.config.components:
            return 0
        from homeassistant.components.recorder.models import (  # noqa: PLC0415
            StatisticMeanType,
        )
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            async_add_external_statistics,
        )

        total_rows = 0
        for svc_info in customer.services:
            svc = history.get(str(svc_info.id))
            unit = _UNITS.get(svc_info.unit)
            if svc is None or unit is None:
                continue
            series = build_daily_series(svc, today)
            if not series.days:
                continue
            label = SERVICE_NAME_TRANSLATIONS.get(
                svc_info.description, svc_info.description
            )
            daily_id, prov_id = statistic_ids(customer.cuid, svc_info.description)
            for stat_id, name, values in (
                (daily_id, f"{label} daily", series.confirmed),
                (prov_id, f"{label} daily (provisional)", series.provisional),
            ):
                sums = _cumulative(values)
                if stat_id not in self._written:
                    self._written[stat_id] = await self._load(stat_id, series.days[0])
                written = self._written[stat_id]
                index = first_changed(series.days, sums, written)
                if index is None:
                    continue
                rows = [
                    {"start": _local_midnight_utc(d), "state": s, "sum": s}
                    for d, s in zip(series.days[index:], sums[index:])
                ]
                async_add_external_statistics(
                    self.hass,
                    {
                        "mean_type": StatisticMeanType.NONE,
                        "has_sum": True,
                        "name": name,
                        "source": DOMAIN,
                        "statistic_id": stat_id,
                        "unit_class": unit[1],
                        "unit_of_measurement": unit[0],
                    },
                    rows,
                )
                written.update(zip(series.days[index:], sums[index:]))
                total_rows += len(rows)
                _LOGGER.debug(
                    "mijn.ista.nl: wrote %d rows for %s from %s",
                    len(rows),
                    stat_id,
                    series.days[index],
                )
        return total_rows


class HistoryStore:
    """Persisted observation history for one mijn.ista.nl account.

    The file is keyed by a hash of the account (the config entry's unique
    id), not by the config entry, so removing and re-adding the integration
    keeps the history. The account name itself is not written to disk.
    """

    def __init__(
        self, hass: HomeAssistant, entry_id: str, account: str | None = None
    ) -> None:
        if not isinstance(account, str) or not account:
            account = None
        key = (
            hashlib.sha256(account.lower().encode()).hexdigest()[:16]
            if account
            else entry_id
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{key}.history"
        )
        # Files written before the history was keyed by account.
        self._legacy: Store[dict[str, Any]] | None = (
            Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.history")
            if account
            else None
        )
        self.data: dict[str, dict[str, Any]] | None = None
        self._saved: str | None = None
        self._from_legacy = False

    async def async_load(self) -> dict[str, dict[str, Any]]:
        if self.data is None:
            data = await self._store.async_load()
            self._from_legacy = False
            if data is None and self._legacy is not None:
                data = await self._legacy.async_load()
                self._from_legacy = data is not None
            self.data = data or {}
            # A file found under the old entry-keyed name still has to be
            # written under the new name once.
            self._saved = (
                self._fingerprint() if data is not None and not self._from_legacy else None
            )
        return self.data

    def _fingerprint(self) -> str:
        return hashlib.sha256(
            json.dumps(self.data, sort_keys=True).encode()
        ).hexdigest()

    def customer(self, cuid: str) -> dict[str, Any]:
        assert self.data is not None
        return self.data.setdefault(cuid, empty_history())

    async def async_save(self) -> bool:
        """Save only when the history changed since it was loaded or saved."""
        if self.data is None:
            return False
        fingerprint = self._fingerprint()
        if fingerprint == self._saved:
            return False
        await self._store.async_save(self.data)
        self._saved = fingerprint
        return True
