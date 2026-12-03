"""Mixed chunk periods: the newest/oldest row is not period order.

A ``cold_chunk_period_seconds`` change can leave a longer, older-start chunk
beside shorter, newer-start chunks. Row extents then disagree with
``period_start`` order: the weekly chunk can hold the newer row while the daily
chunk holds the older one. Every selector that stopped on the first period or
trusted the first/last chunk served the wrong slot. These tests pin the
per-chunk extent rule for the startup loaders, the data start, the served
ranges, and the chart bounds.
"""
import time

import _cold_helpers as h
import pytest

from backend import cold_db, db
from backend import state as st
from backend import stats as stats_mod
from backend.config import reload_config

KEY = "Mixed::model"
WEEK = 7 * h.DAY
DAY = h.DAY


def _week_boundary(before: float) -> float:
    return float(int(before // WEEK) * WEEK)


@pytest.fixture
def weekly_then_daily(fresh_db, monkeypatch):
    """A weekly chunk holding day 6 beside a daily chunk holding day 1.

    ``W`` is a real weekly boundary so the fold computes the same period start
    the production code does. The weekly period is folded first (rows on day 1
    and day 6); the period changes to daily, and a backdated row on day 1 is
    folded into its own daily chunk. The true newest row is the weekly chunk's
    day 6; the true oldest row is the daily chunk's day 1 (the weekly chunk
    starts earlier but has no row there).
    """
    reload_config()
    now = time.time()
    start = _week_boundary(now - 120 * DAY)
    weekly_rows = [h.record(start + 5 * DAY, tps=41.0),
                   h.record(start + 6 * DAY, tps=46.0)]
    h.configure(monkeypatch, window=30 * DAY, period=int(WEEK))
    h.seed({KEY: weekly_rows})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == 1

    daily = start + DAY + 3_600
    h.configure(monkeypatch, window=30 * DAY, period=86_400)
    h.seed({KEY: [h.record(daily, tps=31.0)]})
    assert h.fold()["chunks"] == 1
    return {"start": start, "daily": daily, "weekly_newest": start + 6 * DAY}


def test_every_last_loader_returns_the_true_union_max(weekly_then_daily):
    """No loader may stop on a newer-start chunk while an older one reaches."""
    expected = weekly_then_daily["weekly_newest"]
    for loader in (db.load_all_last_results,
                   db.load_all_last_benchmark_results,
                   db.load_all_last_successful_benchmarks):
        got = loader()[KEY]
        assert got["ts_epoch"] == expected, loader.__name__
        assert got["tps"] == 46.0
    assert db._last_successful_check(KEY, "benchmark")["ts_epoch"] == expected


def test_data_start_uses_the_per_chunk_extent(weekly_then_daily):
    """The oldest row is in the daily chunk, not the oldest-start chunk."""
    expected = weekly_then_daily["daily"]
    with db._ReadConn() as conn:
        start, complete = cold_db._data_start_epoch_state(conn, KEY)
    assert complete is True
    assert start == expected
    db.reconcile_model_state(full=True)
    with db._ReadConn() as conn:
        stored = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert stored == expected


def test_query_time_range_uses_the_per_chunk_extents(weekly_then_daily):
    low, high = db.query_time_range(KEY, "benchmark", 0)
    assert low == weekly_then_daily["daily"]
    assert high == weekly_then_daily["weekly_newest"]


def test_served_ranges_and_chart_bounds_use_the_true_start(
        weekly_then_daily, monkeypatch):
    """A range the wrong start excludes must stay eligible.

    The probe range's duration sits between the true start's age and the
    later start's age, so only an exact ``data_start_epoch`` admits it.
    """
    db.reconcile_model_state(full=True)
    h.rebuild_cache([KEY])
    now = time.time()
    true_age = now - weekly_then_daily["daily"]
    later_age = now - weekly_then_daily["weekly_newest"]
    probe = int((true_age + later_age) / 2)
    monkeypatch.setattr(st.c, "time_ranges", [
        {"key": "probe", "label": "probe", "seconds": probe},
        {"key": "max", "label": "All"},
    ])
    summary = stats_mod.build_summary_response()[KEY]
    assert summary["data_start_epoch"] == weekly_then_daily["daily"]
    assert "probe" in summary["available_ranges"]
    chart = stats_mod.build_chart_response(
        KEY, None, 10, "modal", "benchmark", "speed")
    assert "error" not in chart
    assert chart["range_start"] == weekly_then_daily["daily"]


def test_a_quarantined_newest_chunk_does_not_hide_the_newer_readable_slot(
        fresh_db, monkeypatch):
    """A corrupt newest chunk must not stop the scan before older chunks.

    Known blind spot: ``newest_period`` was set before the decode, so a
    quarantined newest chunk made the next, older chunk look "already passed".
    The state-less repair then created no row and both newest-value loaders
    answered empty while the success loader still found the older row.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY, period=86_400, batch=8)
    now = time.time()
    start = float(int((now - 120 * DAY) // 86_400) * 86_400)
    periods = [start + index * 86_400 for index in range(3)]
    h.seed({KEY: [h.record(period + 60, tps=40.0 + index)
                   for index, period in enumerate(periods)]})
    assert h.fold()["chunks"] == 3
    with db._write_lock:
        db._write_conn.execute(
            "DELETE FROM model_state WHERE model_key = ?", (KEY,))
        db._write_conn.execute(
            "UPDATE cold_chunks SET payload = X'00' WHERE model_key = ? "
            "AND period_start = ?", (KEY, periods[-1]))
        db._write_conn.commit()

    db.reconcile_model_state(full=True)
    with db._ReadConn() as conn:
        state = conn.execute(
            "SELECT status, first_ts_epoch FROM model_state WHERE model_key = ?",
            (KEY,)).fetchone()
    assert state is not None, "the repair created no state row"
    assert state["status"] == "online"
    assert state["first_ts_epoch"] == periods[0] + 60

    expected = periods[-2] + 60
    for loader in (db.load_all_last_results,
                   db.load_all_last_benchmark_results,
                   db.load_all_last_successful_benchmarks):
        got = loader()[KEY]
        assert got["ts_epoch"] == expected, loader.__name__
        assert got["tps"] == 41.0
