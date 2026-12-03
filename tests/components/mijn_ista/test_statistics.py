"""Tests for the daily statistics built from estimates and meter readings."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from mijn_ista_api import MijnIstaConnectionError

from custom_components.mijn_ista.const import CONF_UPDATE_INTERVAL
from custom_components.mijn_ista.coordinator import MijnIstaCoordinator, _parse_customer
from custom_components.mijn_ista.statistics import (
    _estimates,
    build_daily_series,
    record,
    statistic_ids,
    StatisticsWriter,
    first_changed,
)

from .conftest import MOCK_AVG_VALUES, MOCK_MONTH_VALUES, MOCK_USER_VALUES


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    """Override: these tests never load the integration, and the real-recorder
    test needs the recorder set up before ``hass``."""
    return


def _svc(**kw):
    base = {"obs": {}, "finals": {}, "readings": {}, "totals": {}}
    base.update(kw)
    return base


def _days(series, start, end):
    """Values per day between start and end (inclusive) as {iso: (conf, prov)}."""
    out = {}
    for d, c, p in zip(series.days, series.confirmed, series.provisional):
        if start <= d <= end:
            out[d.isoformat()] = (round(c, 4), round(p, 4))
    return out


# ── estimates ───────────────────────────────────────────────────────────────


class TestEstimates:
    def test_daily_differences_from_month_to_date(self):
        # Value seen on day D covers the days before D.
        svc = _svc(obs={"2026-12": {"2026-12-02": 0.1, "2026-12-03": 0.25}})
        est = _estimates(svc, date(2026, 12, 2))
        assert est[date(2026, 12, 1)] == (pytest.approx(0.1), True)
        assert est[date(2026, 12, 2)] == (pytest.approx(0.15), True)
        assert date(2026, 12, 3) not in est

    def test_gap_is_spread_evenly_and_marked_unobserved(self):
        svc = _svc(obs={"2026-12": {"2026-12-02": 0.1, "2026-12-05": 0.4}})
        est = _estimates(svc, date(2026, 12, 4))
        for day in (2, 3, 4):
            assert est[date(2026, 12, day)] == (pytest.approx(0.1), False)

    def test_last_day_of_month_is_imputed_when_final_adds_nothing(self):
        # ista closes the month at the last value it published, so the last
        # day would otherwise be zero.
        obs = {f"2026-11-{d:02d}": 0.1 * (d - 1) for d in range(2, 31)}
        svc = _svc(obs={"2026-11": obs}, finals={"2026-11": 2.9})
        est = _estimates(svc, date(2026, 12, 2))
        assert est[date(2026, 11, 30)] == (pytest.approx(0.1), False)

    def test_month_without_observations_is_spread_flat(self):
        svc = _svc(finals={"2025-02": 2.8})
        est = _estimates(svc, date(2026, 12, 2))
        assert est[date(2025, 2, 1)][0] == pytest.approx(0.1)
        assert len([d for d in est if d.month == 2]) == 28

    def test_unchanged_value_spreads_next_change(self):
        # 16 Nov: nothing published; 17 Nov: two days at once.
        svc = _svc(obs={"2026-11": {
            "2026-11-15": 1.0, "2026-11-16": 1.0, "2026-11-17": 1.2,
        }})
        est = _estimates(svc, date(2026, 11, 16))
        assert est[date(2026, 11, 15)][0] == pytest.approx(0.1)
        assert est[date(2026, 11, 16)][0] == pytest.approx(0.1)

    def test_carried_over_and_impossible_values_are_ignored(self):
        # Early October still shows September's 0.25; 0.9 exceeds October's
        # own total. Neither may inflate October.
        svc = _svc(
            obs={"2026-10": {"2026-10-02": 0.25, "2026-10-03": 0.9, "2026-10-04": 0.06}},
            finals={"2026-09": 0.25, "2026-10": 0.62},
        )
        est = _estimates(svc, date(2026, 11, 2))
        october = sum(v for d, (v, _) in est.items() if d.month == 10)
        assert october == pytest.approx(0.62)
        assert est[date(2026, 10, 1)][0] == pytest.approx(0.02)

    def test_downward_revision_is_spread_not_zero(self):
        svc = _svc(obs={"2026-12": {
            "2026-12-02": 0.2, "2026-12-03": 0.19, "2026-12-04": 0.4,
        }})
        est = _estimates(svc, date(2026, 12, 3))
        assert est[date(2026, 12, 2)][0] == pytest.approx(0.1)
        assert est[date(2026, 12, 3)][0] == pytest.approx(0.1)


# ── reconciliation with meter readings ──────────────────────────────────────


class TestBuildDailySeries:
    def test_interval_scaled_to_meter_and_rest_provisional(self):
        obs = {"2026-12": {f"2026-12-{d:02d}": 0.1 * (d - 1) for d in range(2, 11)}}
        # Meter: 0 on Jan 1 is implicit; reading valid at the start of 6 Dec.
        readings = {"2026": {"2026-12-01": 10.0, "2026-12-06": 10.6}}
        svc = _svc(obs=obs, readings=readings)
        series = build_daily_series(svc, date(2026, 12, 10))
        days = _days(series, date(2026, 12, 1), date(2026, 12, 9))
        # 1–5 Dec: estimates 0.1/day scaled to the meter's 0.6 → 0.12/day.
        for d in range(1, 6):
            assert days[f"2026-12-{d:02d}"] == (0.12, 0.0)
        # 6–9 Dec: after the last reading, raw estimate, provisional.
        for d in range(6, 10):
            assert days[f"2026-12-{d:02d}"] == (0.0, 0.1)

    def test_confirmed_interval_sums_to_meter_delta(self):
        obs = {"2026-12": {"2026-12-02": 0.05, "2026-12-03": 0.2, "2026-12-04": 0.24}}
        readings = {"2026": {"2026-12-01": 5.0, "2026-12-04": 5.5}}
        series = build_daily_series(_svc(obs=obs, readings=readings), date(2026, 12, 4))
        conf = _days(series, date(2026, 12, 1), date(2026, 12, 3))
        assert sum(c for c, _ in conf.values()) == pytest.approx(0.5)
        # Shape of the estimates is kept: 0.05 : 0.15 : 0.04
        assert conf["2026-12-02"][0] == pytest.approx(0.5 * 0.15 / 0.24, abs=1e-4)

    def test_year_total_closes_previous_year(self):
        readings = {"2025": {"2025-12-24": 20.0}}
        svc = _svc(
            finals={"2025-12": 2.5},
            readings=readings,
            totals={"2025": 20.3},
        )
        series = build_daily_series(svc, date(2026, 1, 5))
        last_week = _days(series, date(2025, 12, 24), date(2025, 12, 31))
        assert sum(c for c, _ in last_week.values()) == pytest.approx(0.3)
        assert all(p == 0.0 for _, p in last_week.values())

    def test_no_data_gives_empty_series(self):
        series = build_daily_series(_svc(), date(2026, 12, 4))
        assert series.days == []

    def test_never_beyond_yesterday(self):
        svc = _svc(obs={"2026-12": {"2026-12-04": 0.3}})
        series = build_daily_series(svc, date(2026, 12, 3))
        assert series.days[-1] == date(2026, 12, 2)


# ── recording a fetch ───────────────────────────────────────────────────────


class TestRecord:
    def test_api_dates_in_day_month_year_format(self):
        from custom_components.mijn_ista.statistics import _d

        assert _d("30-11-2026") == date(2026, 11, 30)
        assert _d("2026-11-30T00:00:00") == date(2026, 11, 30)
        assert _d("") is None
        assert _d("garbage") is None

    def test_record_from_parsed_customer(self):
        customer = _parse_customer(
            MOCK_USER_VALUES["Cus"][0], MOCK_MONTH_VALUES, MOCK_AVG_VALUES
        )
        history: dict = {}
        record(history, customer, date(2024, 11, 20))
        heating = history["1"]
        # Running month: boundary is the day after EDate, capped at today.
        assert heating["obs"]["2024-11"] == {"2024-11-20": 4.2}
        assert heating["finals"]["2024-10"] == 3.8
        # EsDate is inclusive → reading valid from the next day.
        assert heating["readings"]["2024"] == {"2025-01-01": 42.5}
        assert heating["readings"]["2023"] == {"2024-01-01": 48.0}
        assert heating["totals"]["2023"] == 48.0

    def test_record_keeps_earlier_observations(self):
        customer = _parse_customer(
            MOCK_USER_VALUES["Cus"][0], MOCK_MONTH_VALUES, MOCK_AVG_VALUES
        )
        history: dict = {"1": _svc(obs={"2024-11": {"2024-11-05": 1.0}})}
        record(history, customer, date(2024, 11, 20))
        assert history["1"]["obs"]["2024-11"]["2024-11-05"] == 1.0


# ── statistic ids and writing ───────────────────────────────────────────────


def test_statistic_ids_are_valid():
    from homeassistant.components.recorder.statistics import valid_statistic_id

    daily, prov = statistic_ids("ABCD1234-0000", "Verwarming")
    assert daily == "mijn_ista:abcd1234_heating_daily"
    assert prov == "mijn_ista:abcd1234_heating_provisional"
    assert valid_statistic_id(daily) and valid_statistic_id(prov)


async def test_writer_rows(hass: HomeAssistant):
    hass.config.components.add("recorder")
    customer = _parse_customer(
        MOCK_USER_VALUES["Cus"][0], MOCK_MONTH_VALUES, MOCK_AVG_VALUES
    )
    history = {
        "1": _svc(
            obs={"2024-11": {"2024-11-02": 0.1, "2024-11-03": 0.3}},
            readings={"2024": {"2024-11-02": 40.0}},
        )
    }
    writer = StatisticsWriter(hass)
    with patch.object(writer, "_load", AsyncMock(return_value={})), patch(
        "homeassistant.components.recorder.statistics.async_add_external_statistics"
    ) as add:
        await writer.async_write(customer, history, date(2024, 11, 3))
    assert add.call_count == 2
    meta, rows = add.call_args_list[0].args[1:]
    assert meta["statistic_id"] == "mijn_ista:test_cui_heating_daily"
    assert meta["unit_of_measurement"] == "GJ"
    assert meta["unit_class"] == "energy"
    # Rows sit at local midnight and carry a running sum.
    assert dt_util.as_local(rows[-1]["start"]).hour == 0
    assert rows[-1]["sum"] >= rows[0]["sum"]
    assert add.call_args_list[1].args[2][-1]["sum"] == pytest.approx(0.2)


def test_first_changed():
    days = [date(2026, 12, d) for d in (1, 2, 3)]
    written = {days[0]: 1.0, days[1]: 2.0, days[2]: 3.0}
    assert first_changed(days, [1.0, 2.0, 3.0], written) is None
    assert first_changed(days, [1.0, 2.5, 3.5], written) == 1
    assert first_changed(days + [date(2026, 12, 4)], [1.0, 2.0, 3.0, 4.0], written) == 3


async def test_history_saved_only_when_changed(hass: HomeAssistant, hass_storage):
    from custom_components.mijn_ista.statistics import HistoryStore

    store = HistoryStore(hass, "entry-1", "user@example.com")
    await store.async_load()
    store.customer("cuid")["x"] = 1
    assert await store.async_save() is True
    assert await store.async_save() is False
    store.customer("cuid")["x"] = 2
    assert await store.async_save() is True


# ── coordinator: retry and stale data ───────────────────────────────────────


class TestCoordinatorResilience:
    @pytest.fixture
    def api(self):
        api = MagicMock()
        api.authenticate = AsyncMock()
        api.get_user_values = AsyncMock(return_value=MOCK_USER_VALUES)
        api.get_month_values = AsyncMock(return_value=MOCK_MONTH_VALUES)
        api.get_consumption_averages = AsyncMock(return_value=MOCK_AVG_VALUES)
        return api

    @pytest.fixture
    def entry(self):
        entry = MagicMock()
        entry.data = {}
        entry.options = {CONF_UPDATE_INTERVAL: 2}
        entry.entry_id = "test-entry-id"
        return entry

    async def test_retry_once_on_connection_error(self, hass, api, entry):
        api.get_user_values = AsyncMock(
            side_effect=[MijnIstaConnectionError("dns"), MOCK_USER_VALUES]
        )
        coord = MijnIstaCoordinator(hass, entry, api)
        result = await coord._async_update_data()
        assert "test-cuid-abc123" in result
        assert api.get_user_values.await_count == 2

    async def test_keeps_last_data_when_update_fails(self, hass, api, entry):
        coord = MijnIstaCoordinator(hass, entry, api)
        coord.data = await coord._async_update_data()
        api.get_user_values = AsyncMock(side_effect=MijnIstaConnectionError("dns"))
        assert await coord._async_update_data() is coord.data

    async def test_raises_when_last_data_too_old(self, hass, api, entry):
        coord = MijnIstaCoordinator(hass, entry, api)
        coord.data = await coord._async_update_data()
        coord._last_success = dt_util.utcnow() - timedelta(hours=25)
        api.get_user_values = AsyncMock(side_effect=MijnIstaConnectionError("dns"))
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()

    async def test_months_history_option(self, hass, api, entry):
        entry.options = {CONF_UPDATE_INTERVAL: 2, "months_history": 36}
        coord = MijnIstaCoordinator(hass, entry, api)
        assert coord.months_history == 36


async def test_writer_with_real_recorder(recorder_mock, hass: HomeAssistant):
    """The recorder accepts the rows; unchanged data writes nothing, a change
    writes only from that day, and a restart does not rewrite anything."""
    from homeassistant.components.recorder.statistics import statistics_during_period
    from homeassistant.components.recorder import get_instance
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )

    customer = _parse_customer(
        MOCK_USER_VALUES["Cus"][0], MOCK_MONTH_VALUES, MOCK_AVG_VALUES
    )
    obs = {"2024-11-12": 0.1, "2024-11-13": 0.3, "2024-11-14": 0.35}
    history = {
        "1": _svc(obs={"2024-11": obs}, readings={"2024": {"2024-11-13": 40.0}})
    }
    today = date(2024, 11, 14)
    writer = StatisticsWriter(hass)
    assert await writer.async_write(customer, history, today) > 300
    await async_wait_recording_done(hass)

    # Same data again: nothing is written.
    assert await writer.async_write(customer, history, today) == 0

    # A new provisional day: only that day's rows (2 series × 1 day).
    obs["2024-11-15"] = 0.5
    assert await writer.async_write(customer, history, date(2024, 11, 15)) == 2
    await async_wait_recording_done(hass)

    # After a restart the writer reads back from the recorder: nothing to write.
    restarted = StatisticsWriter(hass)
    assert await restarted.async_write(customer, history, date(2024, 11, 15)) == 0

    start = dt_util.as_utc(dt_util.start_of_local_day(date(2024, 11, 10)))
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        None,
        {"mijn_ista:test_cui_heating_provisional"},
        "day",
        None,
        {"change"},
    )
    daily = {
        dt_util.as_local(dt_util.utc_from_timestamp(r["start"])).date().isoformat(): r["change"]
        for r in stats["mijn_ista:test_cui_heating_provisional"]
    }
    assert daily["2024-11-13"] == pytest.approx(0.05)
    assert daily["2024-11-14"] == pytest.approx(0.15)
