"""Round-32 S2 prevention: each case must fail on 8fef938 (v1.2.7).

Cluster A pins the one timestamp-bound contract (selection, edge scan, success
slot, data start, prune fail-closed); cluster B the post-drop projection;
cluster C the state-integer boundary; the rest the shutdown retry, refused-boot
byte-identity, and the trend-persist purge guard.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import sqlite3
import time
from pathlib import Path

import _cold_helpers as h
import pytest
from _round29_helpers import DAY
from _round29_helpers import entry as _entry_factory
from _round29_helpers import seed_state as _seed_state

from backend import cold_db, coldstore, db, migrations
from backend import state as st
from backend import stats as stats_mod
from backend.config import reload_config
from backend.metrics import make_cache_entry


def _configure(monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 7 * DAY)


def _fixture(key, monkeypatch):
    _configure(monkeypatch)
    now = time.time()
    good = h.record(now - 120, request_id="base")
    db.insert_result(key, good)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": good["ts_epoch"],
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=good["ts_epoch"], total_tests=1,
        total_success=1, uptime_pct=100.0, recent_history=[])
    entry["_write_seq"] = 1
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    return now, entry, batcher


def _fold_fixture(key, monkeypatch, count=4):
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY))
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    h.seed({key: [h.record(start + 60 * i, request_id=f"c{i}")
                  for i in range(count)]})
    assert h.fold(now=now)["rows"] == count
    return now, start


def _decoded(key):
    out = []
    with db._ReadConn() as conn:
        cols = cold_db.cold_columns(conn)
        for meta in coldstore.overlapping_chunks(
                conn, cold_db.COLD_KIND, model_key=key, finals_only=False):
            full = coldstore.get_chunk(
                conn, cold_db.COLD_KIND, key, meta["test_type"],
                meta["period_start"])
            out.extend(cold_db._decode_chunk(conn, full, cols))
    return out


def _chunk_count(key):
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM cold_chunks WHERE model_key = ?", (key,)
        ).fetchone()[0]


def _poison(key, column, value):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            f"UPDATE cold_chunks SET {column} = ? WHERE model_key = ?",
            (value, key))
    coldstore.clear_cache()


# ── Cluster A: timestamp bound contract ───────────────────────────────────


@pytest.mark.parametrize("poison", [float("-inf"), float("inf")])
def test_poisoned_success_bound_makes_archive_prune_delete_successes(
        fresh_db, monkeypatch, poison):
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY))
    key = f"R32::prune-poison-{poison}"
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    h.seed({key: [h.record(start + 60 * i, request_id=f"new{i}")
                  for i in range(3)]})
    assert h.fold(now=now)["rows"] == 3
    db.insert_result(key, h.record(now - 20 * DAY, request_id="old-success"))
    db.commit()
    payload = _decoded(key)
    assert len(payload) == 3
    assert all(r["available"] and r["success"] for r in payload)
    _poison(key, "max_success_ts", poison)
    db.prune_trailing_failures_and_set_archived({key}, "auto")
    assert _chunk_count(key) == 1, "the newer successful cold rows were deleted"
    assert {r["request_id"] for r in _decoded(key)} == {"new0", "new1", "new2"}


def test_negative_inf_max_ts_hides_a_chunk_from_every_window(
        fresh_db, monkeypatch):
    key = "R32::inf-metadata-select"
    _now, start = _fold_fixture(key, monkeypatch)
    _poison(key, "max_ts", float("-inf"))
    _entry_factory(key, [])
    assert db.query_time_range(key, "benchmark", start - 3600) == (start, start + 180)
    body = stats_mod.build_chart_response(
        key, start - 3600, 12, "card", "benchmark", "speed")
    assert len(body.get("buckets", ())) == 4, body


def test_positive_inf_min_ts_with_until_hides_a_chunk(fresh_db, monkeypatch):
    key = "R32::inf-min-select"
    _now, start = _fold_fixture(key, monkeypatch)
    _poison(key, "min_ts", float("inf"))
    _entry_factory(key, [])
    assert db.query_time_range(
        key, "benchmark", start - 3600, until=start + 3600
    ) == (start, start + 180)
    body = stats_mod.build_chart_response(
        key, start - 3600, 12, "card", "benchmark", "speed",
        until=start + 3600)
    assert len(body.get("buckets", ())) == 4, body


@pytest.mark.parametrize("column,value", [
    ("max_ts", float("inf")), ("min_ts", float("-inf"))])
def test_included_but_unusable_bound_still_breaks_the_edge(
        fresh_db, monkeypatch, column, value):
    key = f"R32::inf-edge-{column}"
    _now, start = _fold_fixture(key, monkeypatch)
    _poison(key, column, value)
    _entry_factory(key, [])
    assert db.query_time_range(
        key, "benchmark", start - 3600, until=start + 3600
    ) == (start, start + 180)


def test_cold_edge_decodes_a_nonfinite_bound(fresh_db, monkeypatch):
    key = "R32::cold-edge"
    _now, start = _fold_fixture(key, monkeypatch)
    _poison(key, "max_ts", float("-inf"))
    with db._ReadConn() as conn:
        metas = coldstore.overlapping_chunks(
            conn, cold_db.COLD_KIND, model_key=key, finals_only=False)
        assert len(_decoded(key)) == 4
        got = cold_db._cold_edge(
            conn, metas, "max", None, start - 3600, start + 3600)
    assert got == start + 180, f"_cold_edge ignored the readable chunk: {got!r}"


@pytest.mark.parametrize("poison", [float("-inf"), float("inf")])
def test_poisoned_success_bound_hides_the_success_slot(
        fresh_db, monkeypatch, poison):
    key = f"R32::success-bound-{poison}"
    _fold_fixture(key, monkeypatch, count=3)
    assert db._last_successful_check(key, "benchmark") is not None
    _poison(key, "max_success_ts", poison)
    assert len(_decoded(key)) == 3
    assert db._last_successful_check(key, "benchmark") is not None


def test_text_ts_with_cold_chunk_does_not_break_boot_reconcile(
        fresh_db, monkeypatch):
    key = "R32::text-ts-cold"
    _now, start = _fold_fixture(key, monkeypatch, count=3)
    db.insert_result(key, h.record(time.time() - 30, request_id="raw"))
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE test_results SET ts_epoch = 'abc' WHERE model_key = ?", (key,))
    with db._ReadConn() as conn:
        best, complete = cold_db._data_start_epoch_state(conn, key)
    assert complete and best == start
    result, cancelled = asyncio.run(db.run_write(db.reconcile_model_state, True))
    # reconcile_model_state returns None on success; only False is a refusal.
    assert result is not False and not cancelled


def test_zero_sentinel_does_not_mask_the_real_cold_start(fresh_db, monkeypatch):
    key = "R32::zero-start"
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY))
    h.seed({key: [h.record(0.0, request_id="zero"),
                  *[h.record(start + 60 * i, request_id=f"z{i}") for i in range(3)]]})
    assert h.fold(now=now)["rows"] == 4
    with db._ReadConn() as conn:
        best, complete = cold_db._data_start_epoch_state(conn, key)
    assert complete and best == start


def test_negative_raw_start_does_not_mask_the_cold_start(fresh_db, monkeypatch):
    key = "R32::negative-start"
    _now, start = _fold_fixture(key, monkeypatch, count=3)
    db.insert_result(key, h.record(time.time() - 30, request_id="neg"))
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE test_results SET ts_epoch = -5.0 WHERE model_key = ?", (key,))
    with db._ReadConn() as conn:
        best, complete = cold_db._data_start_epoch_state(conn, key)
    assert complete and best == start


def test_infinite_raw_start_is_not_a_known_start(fresh_db, monkeypatch):
    _configure(monkeypatch)
    key = "R32::inf-start"
    db.insert_result(key, h.record(time.time() - 30, request_id="inf"))
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE test_results SET ts_epoch = ? WHERE model_key = ?",
            (float("inf"), key))
    with db._ReadConn() as conn:
        best, complete = cold_db._data_start_epoch_state(conn, key)
    assert best is None and complete


# ── Cluster B: drop compensation and projection reset ─────────────────────


def test_two_dropped_rows_in_one_batch_keep_counters_equal(
        fresh_db, monkeypatch):
    key = "R32::two-drops"
    now, entry, batcher = _fixture(key, monkeypatch)
    for tag in ("P1", "P2"):
        poison = h.record(now + (1 if tag == "P1" else 2), request_id=tag)
        poison["retry_count"] = 10 ** 30
        asyncio.run(db.record_result_async(key, poison, True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    rows = db.get_model_history(key, 50)
    assert entry["total_tests"] == len(rows)
    assert db.get_all_model_states()[key]["total_tests"] == len(rows)


def test_cross_batch_dropped_rows_reconcile_counters(fresh_db, monkeypatch):
    key = "R32::cross-batch-drop"
    now, entry, batcher = _fixture(key, monkeypatch)
    poison = h.record(now + 1, request_id="P1")
    poison["retry_count"] = 10 ** 30
    asyncio.run(db.record_result_async(key, poison, True, st.model_cache))
    real_run_write = db.run_write
    parked, release = asyncio.Event(), asyncio.Event()
    state = {"first": True}

    async def gated_run_write(fn, *args, **kwargs):
        if (state["first"]
                and getattr(fn, "__func__", None) is db.WriteBatcher._flush_batch):
            state["first"] = False
            parked.set()
            await release.wait()  # parks before the executor submission
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", gated_run_write)

    async def scenario():
        task = asyncio.create_task(batcher.flush())
        await asyncio.wait_for(parked.wait(), 5)
        second = h.record(now + 2, request_id="P2")
        second["retry_count"] = 10 ** 30
        await db.record_result_async(key, second, True, st.model_cache)
        release.set()
        assert await task is True

    try:
        asyncio.run(scenario())
    finally:
        release.set()
    assert asyncio.run(batcher.flush()) is True
    rows = db.get_model_history(key, 50)
    assert entry["total_tests"] == len(rows) == 1


def test_dropped_first_record_keeps_the_surviving_start(fresh_db, monkeypatch):
    _configure(monkeypatch)
    key = "R32::dropped-first-start"
    entry = make_cache_entry(status="unknown", recent_history=[])
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    now = time.time()
    poison = h.record(now - 10, request_id="P")
    poison["retry_count"] = 10 ** 30
    good = h.record(now, request_id="G")
    asyncio.run(db.record_result_async(key, poison, True, st.model_cache))
    asyncio.run(db.record_result_async(key, good, True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    assert entry["first_ts_epoch"] == state["first_ts_epoch"]


def test_stale_generation_drop_compensates_the_cache(fresh_db, tmp_path,
                                                     monkeypatch):
    key = "R32::stale-gen"
    now, entry, batcher = _fixture(key, monkeypatch)
    asyncio.run(db.record_result_async(
        key, h.record(now, request_id="old"), True, st.model_cache))
    db.init(tmp_path / "replacement.db")
    assert asyncio.run(batcher.flush()) is True
    assert entry["total_tests"] == 0


def _populated_entry(now: float) -> dict:
    """A cache entry carrying every field a previous database could own."""
    entry = make_cache_entry(
        status="online",
        degraded_source="http",
        degraded_since=now - 300,
        total_tests=7,
        total_success=5,
        first_ts_epoch=now - 7200,
        uptime_pct=99.0,
        last_test={"request_id": "old-bench"},
        last_success_test={"request_id": "old-success"},
        last_success_epoch=now - 600,
        last_benchmark_epoch=now - 600,
        last_health_epoch=now - 500,
        last_health_success=True,
        last_health_error=None,
        last_health_ttft_ms=120.0,
        last_health_request_id="old-health",
        last_health_success_epoch=now - 500,
        last_audit_epoch=now - 400,
        last_audit_result={"passed": 1},
        last_probe_epoch=now - 300,
        last_probe_result={"success": True},
        recent_history=[{"row_id": "old-1"}, {"row_id": "old-2"}],
        reliability_score=88.0,
        trends={"speed_score": {"direction": "up"}},
        _scores_version=4,
        _cached_scores={"consistency": 77},
        _card_buckets={"speed": [{"ts": now - 60}]},
    )
    entry["_write_seq"] = 9
    entry["testing_benchmark"] = True
    entry["testing_health"] = True
    entry["testing_audit"] = True
    entry["testing_probe"] = True
    entry["_pending_retry"] = {"attempt": 1, "total": 3}
    entry[db._STAGED_HISTORY_KEY] = {("old-1", 1)}
    db._publish_state_projection(entry)
    return entry


def test_a_reentrant_init_resets_every_cached_projection_field(fresh_db, tmp_path):
    """Re-opening must discard every field computed from the retired file.

    The stale-generation case above asserts only ``total_tests``. That leaves
    status, outage state, uptime, trends, reliability, the last-run slots,
    history/staged rows, first start, sequence, testing flags, score memo, card
    buckets, and the projector publication untested: each can survive while the
    suite stays green, and a reader then serves data that lives only in the old
    file.
    """
    key = "R32::reentrant-reset"
    now = time.time()
    entry = _populated_entry(now)
    st.model_cache[key] = entry

    db.init(tmp_path / "replacement.db")

    assert entry["status"] == "unknown"
    assert entry["uptime_pct"] is None
    assert entry["degraded_source"] is None
    assert entry["degraded_since"] is None
    assert entry["trends"] == {}
    assert entry["reliability_score"] is None
    assert entry["total_tests"] == 0
    assert entry["total_success"] == 0
    assert entry["first_ts_epoch"] is None
    assert entry["_write_seq"] == 0
    assert entry["recent_history"] == []
    assert db._STAGED_HISTORY_KEY not in entry
    assert entry["testing_benchmark"] is False
    assert entry["testing_health"] is False
    assert entry["testing_audit"] is False
    assert entry["testing_probe"] is False
    assert "_pending_retry" not in entry
    assert entry["_scores_version"] == 0
    assert entry["_cached_scores"] is None
    assert entry["_cached_scores_version"] == -1
    assert entry["_card_buckets"] is None
    assert entry["_card_buckets_version"] == -1
    for slot in ("last_test", "last_success_test", "last_success_epoch",
                 "last_benchmark_epoch", "last_health_epoch",
                 "last_health_success", "last_health_error",
                 "last_health_ttft_ms", "last_health_request_id",
                 "last_health_success_epoch", "last_audit_epoch",
                 "last_audit_result", "last_probe_epoch", "last_probe_result"):
        assert entry[slot] is None, slot
    projection = entry[db._STATE_PROJECTION_KEY]
    assert projection["total_tests"] == 0
    assert projection["total_success"] == 0
    assert projection["write_seq"] == 0
    assert db._live_state_projection(entry, 0) is projection


def test_a_reentrant_init_adopts_the_open_files_projection(
        fresh_db, tmp_path, monkeypatch):
    """The reset adopts the replacement's row and history, not always zero.

    A function that zeroed every field would pass the empty-replacement case
    and still break a re-init onto a file that already has this model's
    counters, start, sequence, status, outage, analysis, and last-run slots.
    """
    key = "R32::reentrant-row"
    replacement = tmp_path / "replacement.db"
    now = time.time()
    first = now - 3600
    db.init(replacement)
    row = h.record(now - 60, request_id="b-row")
    health = h.record(now - 50, test_type="health", request_id="b-health")
    health_bad = h.record(now - 30, test_type="health", available=False,
                          success=False, request_id="b-health-bad")
    h.seed({key: [row, health, health_bad]})
    trend = {"speed_score": {"direction": "up", "change": 3.0,
                             "unit": "tps", "data_points": 12},
             "since_ts": first}
    db.upsert_model_state(key, {
        "status": "offline",
        "degraded_source": "http",
        "degraded_since": now - 300,
        "total_tests": 3,
        "total_success": 2,
        "first_ts_epoch": first,
        "write_seq": 7,
        "uptime_pct": 66.0,
        "trends_json": json.dumps(trend),
        "reliability_score": 88.0,
    })
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT INTO audit_results (model_key, ts_epoch, passed, total, "
            "pass_rate, success, suites_json) VALUES (?, ?, 1, 1, 100.0, 1, '[]')",
            (key, now - 40))
        db._write_conn.execute(
            "INSERT INTO probe_results (model_key, ts_epoch, provider, success) "
            "VALUES (?, ?, 'test', 1)", (key, now - 30))

    entry = _populated_entry(now)
    st.model_cache[key] = entry

    db.init(replacement)

    assert entry["status"] == "offline"
    assert entry["degraded_source"] == "http"
    assert entry["degraded_since"] == now - 300
    assert entry["uptime_pct"] == 66.0
    assert entry["total_tests"] == 3
    assert entry["total_success"] == 2
    assert entry["first_ts_epoch"] == first
    assert entry["_write_seq"] == 7
    assert entry["trends"] == trend
    assert entry["reliability_score"] == 88.0
    assert [r["request_id"] for r in entry["recent_history"]] == [
        "b-row", "b-health", "b-health-bad"]
    assert entry["_scores_version"] == 3
    assert entry["last_test"]["request_id"] == "b-row"
    assert entry["last_benchmark_epoch"] == row["ts_epoch"]
    # The health slots come from their own loaders, not the benchmark row: a
    # newer failed health check owns the last-health slot while the older
    # success owns the health success epoch (S8-F4 guard).
    assert entry["last_health_epoch"] == health_bad["ts_epoch"]
    assert entry["last_health_success"] is False
    assert entry["last_health_request_id"] == "b-health-bad"
    assert entry["last_health_success_epoch"] == health["ts_epoch"]
    assert entry["last_audit_result"]["passed"] == 1
    assert entry["last_audit_epoch"] == now - 40
    assert entry["last_probe_result"]["success"] is True
    assert entry["last_probe_epoch"] == now - 30
    assert db._STAGED_HISTORY_KEY not in entry
    projection = entry[db._STATE_PROJECTION_KEY]
    assert projection["total_tests"] == 3
    assert projection["total_success"] == 2
    assert projection["write_seq"] == 7
    assert db._live_state_projection(entry, 7) is projection


# ── Cluster C: state integer contract ─────────────────────────────────────


def test_numeric_text_write_seq_repairs(fresh_db):
    key = "R32::cas-numeric-text"
    db.upsert_model_state(key, {
        "status": "online", "total_tests": 1, "total_success": 1,
        "write_seq": 1,
    })
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE model_state SET write_seq = '9223372036854775807' "
            "WHERE model_key = ?", (key,))
    db.upsert_model_state(key, {
        "status": "online", "total_tests": 2, "total_success": 2,
        "write_seq": 2,
    })
    db.commit()
    assert db.get_all_model_states()[key]["total_tests"] == 2


def test_numeric_text_sequence_at_int64_max_does_not_stall_writes(
        fresh_db, monkeypatch):
    key = "R32::cas-max-text"
    _configure(monkeypatch)
    db.upsert_model_state(key, {
        "status": "online", "total_tests": 1, "total_success": 1,
        "write_seq": 1, "first_ts_epoch": time.time() - 120,
    })
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE model_state SET write_seq = '9223372036854775807' "
            "WHERE model_key = ?", (key,))
    state = db.get_all_model_states()[key]
    entry = make_cache_entry(status="online",
                             first_ts_epoch=state["first_ts_epoch"],
                             total_tests=state["total_tests"],
                             total_success=state["total_success"])
    entry["_write_seq"] = int(state["write_seq"])
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    asyncio.run(db.record_result_async(
        key, h.record(time.time(), request_id="next"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    assert batcher.pending_count() == 0


def test_counter_at_int64_max_does_not_stall_writes(fresh_db, monkeypatch):
    key = "R32::counter-max"
    _configure(monkeypatch)
    db.upsert_model_state(key, {
        "status": "online", "total_tests": 1, "total_success": 1,
        "write_seq": 1, "first_ts_epoch": time.time() - 120,
    })
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE model_state SET total_tests = 9223372036854775807, "
            "write_seq = 2 WHERE model_key = ?", (key,))
    state = db.get_all_model_states()[key]
    entry = make_cache_entry(status="online",
                             first_ts_epoch=state["first_ts_epoch"],
                             total_tests=state["total_tests"],
                             total_success=state["total_success"])
    entry["_write_seq"] = int(state["write_seq"])
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    asyncio.run(db.record_result_async(
        key, h.record(time.time(), request_id="next"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    assert batcher.pending_count() == 0


def test_one_poisoned_model_does_not_roll_back_other_models(
        fresh_db, monkeypatch):
    _configure(monkeypatch)
    now = time.time()
    poison_key, healthy_key = "R32::state-poison", "R32::state-healthy"
    for key in (poison_key, healthy_key):
        db.upsert_model_state(key, {
            "status": "online", "total_tests": 1, "total_success": 1,
            "write_seq": 1, "first_ts_epoch": now - 120})
        entry = make_cache_entry(status="online", first_ts_epoch=now - 120,
                                 total_tests=1, total_success=1)
        entry["_write_seq"] = 1
        st.model_cache[key] = entry
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE model_state SET total_tests = 9223372036854775807, "
            "write_seq = 2 WHERE model_key = ?", (poison_key,))
    st.model_cache[poison_key]["total_tests"] = 9223372036854775807
    st.model_cache[poison_key]["_write_seq"] = 2
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    asyncio.run(db.record_result_async(
        poison_key, h.record(now, request_id="p"), True, st.model_cache))
    asyncio.run(db.record_result_async(
        healthy_key, h.record(now, request_id="h"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    assert batcher.pending_count() == 0
    assert len(db.get_model_history(healthy_key, 50)) == 1


def test_one_state_upsert_failure_is_isolated_per_model(fresh_db, monkeypatch):
    _configure(monkeypatch)
    now = time.time()
    poison_key, healthy_key = "R32::upsert-poison", "R32::upsert-healthy"
    entries = {}
    for key in (poison_key, healthy_key):
        db.upsert_model_state(key, {
            "status": "online", "total_tests": 1, "total_success": 1,
            "write_seq": 1, "first_ts_epoch": now - 120})
        entry = make_cache_entry(status="online", first_ts_epoch=now - 120,
                                 total_tests=1, total_success=1)
        entry["_write_seq"] = 1
        st.model_cache[key] = entry
        entries[key] = entry
    db.commit()
    real_upsert = db.upsert_model_state

    def flaky_upsert(model_key, state_kwargs):
        if model_key == poison_key:
            raise OverflowError("simulated unstorable state")
        real_upsert(model_key, state_kwargs)

    monkeypatch.setattr(db, "upsert_model_state", flaky_upsert)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    asyncio.run(db.record_result_async(
        poison_key, h.record(now, request_id="p"), True, st.model_cache))
    asyncio.run(db.record_result_async(
        healthy_key, h.record(now, request_id="h"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    assert batcher.pending_count() == 0
    assert len(db.get_model_history(healthy_key, 50)) == 1
    assert db.get_model_history(poison_key, 50) == []
    assert entries[poison_key]["total_tests"] == 1


# ── Standalone ────────────────────────────────────────────────────────────


def test_batcher_stop_retries_a_failed_final_flush(fresh_db, monkeypatch):
    key = "R32::stop-loss"
    now, _entry, batcher = _fixture(key, monkeypatch)
    asyncio.run(db.record_result_async(
        key, h.record(now, request_id="last"), True, st.model_cache))
    real = batcher._flush_batch
    calls = []

    def fail_once(batch):
        calls.append(len(batch))
        if len(calls) == 1:
            raise OSError("simulated transient I/O failure")
        return real(batch)

    monkeypatch.setattr(batcher, "_flush_batch", fail_once)
    assert asyncio.run(batcher.stop()) is True
    assert len(calls) >= 2 and batcher.pending_count() == 0


def test_shutdown_stop_treats_a_failed_final_flush_as_fatal(fresh_db, caplog):
    from backend import main

    class _StubBatcher:
        async def stop(self):
            return False

        def pending_count(self):
            return 3

        def pending_models(self):
            return ["R32::pending-a"]

    previous = db.write_batcher
    db.write_batcher = _StubBatcher()
    try:
        with (caplog.at_level(logging.CRITICAL, logger="modelwatcher"),
              pytest.raises(RuntimeError, match="3 accepted row")):
            asyncio.run(main._stop_write_batcher())
    finally:
        db.write_batcher = previous
    assert "R32::pending-a" in caplog.text
    assert "3 accepted row(s)" in caplog.text


def _future_db(path: Path) -> None:
    db.init(path)
    db.close()
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO schema_migrations (version, name, applied_at) "
        "VALUES (?, 'from-a-newer-release', ?)", (migrations._LATEST_VERSION + 1, time.time(),))
    conn.commit()
    conn.close()


def _snapshot(directory: Path):
    snap = {}
    for entry in sorted(directory.iterdir()):
        if entry.is_file() and not entry.is_symlink():
            snap[entry.name] = (entry.stat().st_size,
                                hashlib.sha256(entry.read_bytes()).hexdigest())
        else:
            snap[entry.name] = None
    return snap


def test_refused_boot_leaves_a_pre_existing_full_pair_untouched(tmp_path):
    source = tmp_path / "source.db"
    _future_db(source)
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) "
            "VALUES (?, 'still-newer', ?)", (migrations._LATEST_VERSION + 2, time.time(),))
        writer.commit()
        target = tmp_path / "restored.db"
        shutil.copy2(source, target)
        for suffix in ("-wal", "-shm"):
            shutil.copy2(source.with_name(source.name + suffix),
                         target.with_name(target.name + suffix))
    finally:
        writer.close()
    assert (tmp_path / "restored.db-wal").stat().st_size > 0
    before = _snapshot(tmp_path)
    with pytest.raises(RuntimeError):
        db.init(target)
    assert _snapshot(tmp_path) == before


def _reload_fixture(monkeypatch):
    from backend import config as config_mod
    _configure(monkeypatch)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R32::reload-resurrect"
    now = time.time()
    old = [h.record(now - days * DAY, request_id=f"old{days}")
           for days in (10, 9, 8)]
    recent = h.record(now - 60, request_id="recent")
    rows = [*old, recent]
    h.seed({key: rows})
    stale = {"speed_score": {"direction": "up", "change": 3.0,
                             "unit": "tps", "data_points": 12},
             "since_ts": old[0]["ts_epoch"]}
    _seed_state(key, rows, uptime=100.0, extra={
        "trends_json": json.dumps(stale), "reliability_score": 88.0,
        "first_ts_epoch": old[0]["ts_epoch"], "write_seq": 1,
    })
    entry = _entry_factory(key, rows, uptime=100.0, trends=dict(stale),
                           reliability=88.0)
    entry["first_ts_epoch"] = old[0]["ts_epoch"]
    entry["_write_seq"] = 1
    st.model_cache[key] = entry
    trends_map, reliability_map = config_mod._analysis_maps()
    assert trends_map.get(key) is not None
    return config_mod, key, now, trends_map, reliability_map


def test_reload_analysis_persist_cannot_resurrect_a_cleared_map(
        fresh_db, monkeypatch):
    config_mod, key, now, trends_map, reliability_map = _reload_fixture(
        monkeypatch)
    assert db.delete_old_results(now - DAY, db.cache_stamp()) == 3
    assert db.get_all_model_states()[key]["trends_json"] is None
    assert config_mod._persist_trends_captured(trends_map, reliability_map) is None
    assert db.get_all_model_states()[key]["trends_json"] is None


def test_reload_persist_interleaved_with_a_purge(fresh_db, monkeypatch):
    config_mod, key, now, trends_map, reliability_map = _reload_fixture(
        monkeypatch)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_flush():
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(batcher, "flush", blocked_flush)

    async def scenario():
        task = asyncio.create_task(config_mod._persist_reload_analysis(
            trends_map, reliability_map, refill=False))
        await started.wait()
        deleted = await asyncio.to_thread(
            db.delete_old_results, now - DAY, db.cache_stamp())
        assert deleted == 3
        assert db.get_all_model_states()[key]["trends_json"] is None
        release.set()
        await task

    asyncio.run(scenario())
    assert db.get_all_model_states()[key]["trends_json"] is None


def test_full_purge_persist_cannot_resurrect_a_cleared_map(
        fresh_db, monkeypatch):
    config_mod, key, now, trends_map, reliability_map = _reload_fixture(
        monkeypatch)
    assert db.delete_old_results(now + 1, db.cache_stamp()) == 4
    state = db.get_all_model_states()[key]
    assert state["first_ts_epoch"] is None and state["trends_json"] is None
    assert config_mod._persist_trends_captured(trends_map, reliability_map) is None
    assert db.get_all_model_states()[key]["trends_json"] is None
