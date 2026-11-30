"""History retention and eligibility: archived history survives, old data is reachable.

Pre-fix behaviour, reproduced with the batch probe:

- ``delete_old_results`` purged every row older than ``metrics.retention_days``
  with no archive exemption, so an archived model's 200-day-old history vanished
  on the next cleanup, and a model whose rows were all purged kept a
  ``first_ts_epoch`` that named no row (phantom range eligibility);
- the config ended at 90d and both range helpers required the latest activity
  to fall inside the window, so a model last active 100-200 days ago had no
  range at all; the frontend's ``max``/All special case was unreachable.
"""
import time

import pytest

from backend import db, db_probe
from backend import stats as stats_mod
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.state import c, model_cache
from backend.stats import (
    _compute_available_ranges_uncached,
    _compute_history_ranges_uncached,
    build_chart_response,
    build_history_response,
)

DAY = 86400.0


def _record(ts, *, test_type="benchmark", available=True):
    return {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": available,
        "degraded": False,
        "ttft_ms": 100.0 if available else None,
        "tps": 50.0 if available else None,
        "consistency_score": 80.0,
        "speed_score": 70.0,
        "request_id": f"r{ts}",
    }


def _state(model_key, first_ts, *, total=1):
    db.upsert_model_state(model_key, {
        "status": "online",
        "uptime_pct": 100.0,
        "total_tests": total,
        "total_success": total,
        "first_ts_epoch": first_ts,
    })


def _first_ts(model_key):
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (model_key,)
        ).fetchone()
    return row["first_ts_epoch"] if row else None


def _ages(model_key):
    now = time.time()
    with db._ReadConn() as conn:
        rows = conn.execute(
            "SELECT ts_epoch FROM test_results WHERE model_key = ? ORDER BY ts_epoch",
            (model_key,),
        ).fetchall()
    return [round((now - row["ts_epoch"]) / DAY, 1) for row in rows]


def _install(key, *, first_ts, last_bench=None, last_health=None):
    model_cache[key] = make_cache_entry(
        first_ts_epoch=first_ts,
        last_benchmark_epoch=last_bench,
        last_health_epoch=last_health,
        recent_history=[],
        uptime_pct=100.0,
        _scores_version=1,
    )


# ── 65: retention is a live-model operation ─────────────────────────────────

def test_retention_keeps_archived_history_and_clears_dead_starts(fresh_db):
    reload_config()
    now = time.time()
    archived = "Retention::archived"
    live = "Retention::live"

    for key, offsets in ((archived, (200, 100)), (live, (200, 100, 10))):
        for off in offsets:
            db.insert_result(key, _record(now - off * DAY))
        _state(key, now - max(offsets) * DAY, total=len(offsets))
    db.set_archived({archived}, True, "manual")
    db.commit()

    db_probe.insert_audit_result(archived, {"ts_epoch": now - 200 * DAY, "suites": []})
    db_probe.insert_audit_result(live, {"ts_epoch": now - 200 * DAY, "suites": []})
    db_probe.insert_probe_result(archived, {"ts_epoch": now - 200 * DAY})
    db_probe.insert_probe_result(live, {"ts_epoch": now - 200 * DAY})

    _install(archived, first_ts=now - 200 * DAY, last_bench=now - 100 * DAY)
    _install(live, first_ts=now - 200 * DAY, last_bench=now - 10 * DAY)

    deleted = db.delete_old_results(now - 90 * DAY)

    # Archived history is the point of archiving: both rows survive.
    assert _ages(archived) == [200.0, 100.0]
    assert _first_ts(archived) == pytest.approx(now - 200 * DAY, abs=2)
    # A live model loses its old rows and its start follows the survivors.
    assert _ages(live) == [10.0]
    assert _first_ts(live) == pytest.approx(now - 10 * DAY, abs=2)
    assert deleted >= 2

    # The in-memory projection follows the durable start, so the memoized range
    # lists stop advertising windows whose rows were purged.
    assert model_cache[live]["first_ts_epoch"] == pytest.approx(now - 10 * DAY, abs=2)
    assert "7d" not in _compute_history_ranges_uncached(model_cache[live])
    assert "14d" in _compute_history_ranges_uncached(model_cache[live])
    assert _compute_history_ranges_uncached(model_cache[archived]) == ["max"]
    assert _compute_available_ranges_uncached(model_cache[archived]) == ["max"]

    # Audit and probe history obey the same exemption.
    db_probe.delete_old_audit_results(now - 90 * DAY)
    db_probe.delete_old_probe_results(now - 90 * DAY)
    with db._ReadConn() as conn:
        audit_archived = conn.execute(
            "SELECT COUNT(*) FROM audit_results WHERE model_key = ?", (archived,)
        ).fetchone()[0]
        audit_live = conn.execute(
            "SELECT COUNT(*) FROM audit_results WHERE model_key = ?", (live,)
        ).fetchone()[0]
        probe_archived = conn.execute(
            "SELECT COUNT(*) FROM probe_results WHERE model_key = ?", (archived,)
        ).fetchone()[0]
        probe_live = conn.execute(
            "SELECT COUNT(*) FROM probe_results WHERE model_key = ?", (live,)
        ).fetchone()[0]
    assert (audit_archived, probe_archived) == (1, 1)
    assert (audit_live, probe_live) == (0, 0)

    # Unarchiving returns the model to retention; the next purge deletes the
    # old rows and the start is cleared rather than naming a vanished row.
    db.set_archived({archived}, False)
    db.delete_old_results(now - 90 * DAY)
    assert _ages(archived) == []
    assert _first_ts(archived) is None
    model_cache[archived]["first_ts_epoch"] = None
    model_cache[archived]["_scores_version"] += 1
    assert _compute_available_ranges_uncached(model_cache[archived]) == []
    assert _compute_history_ranges_uncached(model_cache[archived]) == []


def test_retention_clears_first_ts_when_no_rows_survive(fresh_db):
    reload_config()
    now = time.time()
    key = "Retention::empty"
    db.insert_result(key, _record(now - 200 * DAY))
    _state(key, now - 200 * DAY)
    db.commit()
    _install(key, first_ts=now - 200 * DAY, last_bench=now - 200 * DAY)

    db.delete_old_results(now - 90 * DAY)

    assert _ages(key) == []
    assert _first_ts(key) is None
    assert model_cache[key]["first_ts_epoch"] is None
    assert model_cache[key]["_scores_version"] == 2, "the range memo was not invalidated"
    assert _compute_available_ranges_uncached(model_cache[key]) == []
    assert _compute_history_ranges_uncached(model_cache[key]) == []


def test_startup_repair_reconciles_first_ts_and_clears_empty_models(fresh_db):
    """A stale start (or one naming no row) must converge on the retained rows."""
    reload_config()
    now = time.time()
    repaired = "Retention::repair"
    empty = "Retention::no-rows"
    db.insert_result(repaired, _record(now - 10 * DAY))
    db.insert_result(repaired, _record(now - 5 * DAY))
    _state(repaired, now - 200 * DAY, total=2)
    _state(empty, now - 100 * DAY)
    db.commit()

    db.reconcile_model_state()

    assert _first_ts(repaired) == pytest.approx(now - 10 * DAY, abs=2)
    assert _first_ts(empty) is None


# ── 66: a terminal All range and old/archived eligibility ───────────────────

def test_archived_model_with_old_rows_offers_all_time(fresh_db):
    reload_config()
    now = time.time()
    key = "Retention::old"
    db.insert_result(key, _record(now - 200 * DAY))
    db.insert_result(key, _record(now - 100 * DAY))
    db.commit()

    entry = {
        "first_ts_epoch": now - 200 * DAY,
        "last_benchmark_epoch": now - 100 * DAY,
        "last_health_epoch": now - 100 * DAY,
        "_scores_version": 1,
        "recent_history": [],
    }
    assert _compute_history_ranges_uncached(entry) == ["max"]
    assert _compute_available_ranges_uncached(entry) == ["max"]

    # A no-since history query returns the 200-day-old rows; no window is needed.
    model_cache[key] = make_cache_entry(**entry)
    body = build_history_response(key, since=None, limit=10)
    assert isinstance(body, dict), body
    ages = sorted(round((now - row["ts_epoch"]) / DAY, 0) for row in body["history"])
    assert ages == [100.0, 200.0]
    assert body["has_more"] is False
    model_cache.pop(key, None)


def test_history_ranges_need_only_one_row_in_the_window():
    """A one-row, 2-day-old model offers 3d-90d, not an empty list."""
    reload_config()
    now = time.time()
    entry = {
        "first_ts_epoch": now - 2 * DAY,
        "last_benchmark_epoch": now - 2 * DAY,
        "last_health_epoch": None,
        "_scores_version": 1,
        "recent_history": [{"ts_epoch": now - 2 * DAY, "test_type": "benchmark"}],
    }
    history = _compute_history_ranges_uncached(entry)
    assert history == ["3d", "7d", "14d", "30d", "90d", "max"], history
    # No phantom chart ranges: a chart needs the resolution/recency rules.
    assert _compute_available_ranges_uncached(entry) == ["max"]


def test_no_benchmark_means_no_chart_range():
    """`last_bench=None` used to skip the recency test and advertise 24h-90d."""
    reload_config()
    now = time.time()
    entry = {
        "first_ts_epoch": now - 100 * DAY,
        "last_benchmark_epoch": None,
        "last_health_epoch": None,
        "_scores_version": 1,
        "recent_history": [],
    }
    assert _compute_available_ranges_uncached(entry) == []
    # The table still reaches the retained data (health/older rows).
    assert _compute_history_ranges_uncached(entry) == ["max"]


def test_null_seconds_and_an_absent_max_entry_are_tolerated(monkeypatch):
    """The config may omit the terminal entry, and `max` carries no seconds."""
    reload_config()
    now = time.time()
    entry = {
        "first_ts_epoch": now - 100 * DAY,
        "last_benchmark_epoch": now - 10 * DAY,
        "last_health_epoch": now - 10 * DAY,
        "_scores_version": 1,
        "recent_history": [],
    }
    monkeypatch.setattr(stats_mod.c, "time_ranges", [
        {"key": "4h", "label": "4h", "seconds": 14400},
        {"key": "max", "label": "All", "seconds": None},
    ])
    assert _compute_history_ranges_uncached(entry) == ["max"]
    assert _compute_available_ranges_uncached(entry) == ["max"]

    # A config that does not name the terminal range still cannot raise, and the
    # server lists the semantic key the frontend special-cases.
    monkeypatch.setattr(stats_mod.c, "time_ranges", [
        {"key": "4h", "label": "4h", "seconds": 14400},
    ])
    assert _compute_history_ranges_uncached(entry) == ["max"]
    assert _compute_available_ranges_uncached(entry) == ["max"]


def test_old_data_keeps_the_card_and_modal_response_shape(fresh_db):
    reload_config()
    now = time.time()
    key = "Retention::shape"
    db.insert_result(key, _record(now - 200 * DAY))
    db.insert_result(key, _record(now - 100 * DAY))
    db.commit()
    model_cache[key] = make_cache_entry(
        first_ts_epoch=now - 200 * DAY,
        last_benchmark_epoch=now - 100 * DAY,
        recent_history=[],
        _scores_version=1,
    )
    try:
        card = build_chart_response(key, None, 20, "card", "benchmark", "scores")
        modal = build_chart_response(key, None, 20, "modal", "benchmark", "scores")
        common = {"model_key", "status", "uptime_pct", "scores", "range_start", "buckets"}
        assert set(card) == common
        assert set(modal) == common | {"trends"}
        assert card["buckets"] == [] or all("bucket_ts" not in b for b in card["buckets"])
    finally:
        model_cache.pop(key, None)


# ── A3-1: archived retention is bounded by its own key ─────────────────────

def test_archived_retention_cutoff_contract(monkeypatch):
    """``null`` keeps forever; extreme values cannot prune everything."""
    reload_config()
    saved = c.archived_retention_days
    try:
        c.archived_retention_days = None
        assert db.archived_retention_cutoff() is None
        c.archived_retention_days = 30
        cutoff = db.archived_retention_cutoff(now=1_000_000.0)
        assert cutoff == pytest.approx(1_000_000.0 - 30 * DAY)
        # A huge finite day count overflows the epoch cutoff; treating that as
        # -inf would delete every archived row, so it must mean "keep".
        for value in (1e308, 1.7e308, 0, -5, float("nan"), float("inf"), "bogus"):
            c.archived_retention_days = value
            assert db.archived_retention_cutoff(now=1_000_000.0) is None, value
    finally:
        c.archived_retention_days = saved


def test_archived_retention_cutoff_has_no_hidden_default(monkeypatch):
    """The key is required config: a missing attribute must fail, not hide."""
    reload_config()
    monkeypatch.delattr(c, "archived_retention_days")
    with pytest.raises(AttributeError):
        db.archived_retention_cutoff()


def test_configured_archived_retention_prunes_only_old_archived_rows(
    fresh_db, monkeypatch,
):
    reload_config()
    now = time.time()
    archived = "Retention::bounded-archived"
    live = "Retention::bounded-live"

    for off in (700, 200, 30):
        db.insert_result(archived, _record(now - off * DAY))
    _state(archived, now - 700 * DAY, total=3)
    db.set_archived({archived}, True, "manual")
    for off in (700, 30, 10):
        db.insert_result(live, _record(now - off * DAY))
    _state(live, now - 700 * DAY, total=3)
    for table, insert in (
        ("audit_results", lambda ts: db_probe.insert_audit_result(archived, {"ts_epoch": ts, "suites": []})),
        ("probe_results", lambda ts: db_probe.insert_probe_result(archived, {"ts_epoch": ts})),
    ):
        insert(now - 700 * DAY)
        insert(now - 100 * DAY)
        assert table  # both tables covered below
    db.commit()

    _install(archived, first_ts=now - 700 * DAY, last_bench=now - 100 * DAY)
    _install(live, first_ts=now - 700 * DAY, last_bench=now - 10 * DAY)

    monkeypatch.setattr(c, "archived_retention_days", 365)
    try:
        db.delete_old_results(now - 90 * DAY)
        assert _ages(archived) == [200.0, 30.0]
        # The archived start follows the oldest surviving row, so its range
        # eligibility no longer advertises history that was pruned.
        assert _first_ts(archived) == pytest.approx(now - 200 * DAY, abs=2)
        assert model_cache[archived]["first_ts_epoch"] == pytest.approx(now - 200 * DAY, abs=2)
        # Live retention is unchanged by the archived bound.
        assert _ages(live) == [30.0, 10.0]
        assert _first_ts(live) == pytest.approx(now - 30 * DAY, abs=2)

        db_probe.delete_old_audit_results(now - 90 * DAY)
        db_probe.delete_old_probe_results(now - 90 * DAY)
        with db._ReadConn() as conn:
            for table in ("audit_results", "probe_results"):
                rows = conn.execute(
                    f"SELECT ts_epoch FROM {table} WHERE model_key = ? ORDER BY ts_epoch",
                    (archived,),
                ).fetchall()
                assert len(rows) == 1, (table, rows)
                assert now - rows[0]["ts_epoch"] == pytest.approx(100 * DAY, abs=2)
    finally:
        monkeypatch.undo()


def test_null_archived_retention_keeps_every_archived_row(fresh_db):
    reload_config()
    assert c.archived_retention_days is None
    now = time.time()
    key = "Retention::unbounded-archived"
    for off in (900, 500, 200):
        db.insert_result(key, _record(now - off * DAY))
    _state(key, now - 900 * DAY, total=3)
    db.set_archived({key}, True, "auto")
    db.commit()
    _install(key, first_ts=now - 900 * DAY, last_bench=now - 200 * DAY)

    db.delete_old_results(now - 90 * DAY)

    assert _ages(key) == [900.0, 500.0, 200.0]
    assert _first_ts(key) == pytest.approx(now - 900 * DAY, abs=2)
    assert _compute_available_ranges_uncached(model_cache[key]) == ["max"]
