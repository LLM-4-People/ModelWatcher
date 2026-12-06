"""Round-28 durability prevention tests (S1-1, S1-3, S1-4, S2-2 call site).

Every behavioral case here failed on the pre-fix tree, except the
concurrent-purge direction pin (which passes on both trees and exists so a
snapshot-restore fix cannot reintroduce a purged row).
They pin four independent owners:

* **S1-1 generation admission.** A buffered ``WriteBatcher`` row or an adoption
  read accepted under database A was committed into database B after a
  re-entrant ``db.init()``. The generation is now captured at the top of each
  async sequence, carried through ``_seed_entry_from_db``/``_persist_record``
  to both sinks, and a batcher flush drops rows whose generation was retired.
  A refused write leaves the replacement's rebuild in place, so B's cache never
  keeps A's counters or history and A's snapshot is not restored over it.
* **S1-3 retention CAS domains.** A result staged after ``cache_stamp()`` made
  the post-purge sync skip the whole model; the cache kept a deleted start and
  the chart plan kept a deleted record.
* **S1-4 failed-write history trim.** The staging path trimmed ``recent_history``
  before the commit, so a failed write dropped the oldest durable record.
* **S2-2 stored geometry at boot.** A TEXT chunk period reached ``int()`` as a
  raw ``ValueError`` instead of the documented boot ``RuntimeError``.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

import pytest
from _record_fixture import benchmark_record as _record

from backend import db, stats
from backend import state as st
from backend.metrics import make_cache_entry

DAY = 86_400.0


def _table_count(path, table: str) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _state_kwargs(ts: float, seq: int = 1) -> dict:
    return {
        "status": "online",
        "uptime_pct": 100.0,
        "total_tests": 1,
        "total_success": 1,
        "first_ts_epoch": ts,
        "write_seq": seq,
    }


# ── S1-1: pre-submit generation admission ─────────────────────────────────


def test_a_buffered_batch_accepted_before_reinit_is_dropped(
        fresh_db, tmp_path, monkeypatch, caplog):
    """A real batcher row accepted under A must not land in B."""
    key = "Round28::batcher"
    now = time.time()
    first_path = db._db_path
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200)
    monkeypatch.setattr(db, "write_batcher", batcher)

    assert batcher.add(key, _record(now), _state_kwargs(now)) == "buffered"
    accepted_generation = db._generation
    assert batcher._rows[0][3] == accepted_generation

    db.init(tmp_path / "second.db")
    assert db._generation != accepted_generation
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        assert asyncio.run(batcher.flush()) is True

    assert batcher.stale_generation_drops() == 1
    dropped = [
        record for record in caplog.records
        if record.levelno == logging.ERROR
        and "retired database generation" in record.getMessage()
    ]
    assert len(dropped) == 1, (
        "the stale row must be reported once, not re-queued")
    assert _table_count(db._db_path, "test_results") == 0
    assert _table_count(db._db_path, "model_state") == 0
    assert _table_count(first_path, "test_results") == 0, (
        "the buffered row was never committed to A either")


def test_a_reentrant_init_during_adoption_leaves_the_cache_unchanged(
        fresh_db, tmp_path, monkeypatch):
    """A generation-refused adoption must not leave A's projection in B."""
    key = "Round28::adoption"
    now = time.time()
    db.insert_result(key, _record(now - 120, request_id="a1"))
    db.insert_result(key, _record(now - 60, request_id="a2"))
    db.upsert_model_state(key, {
        "status": "online",
        "first_ts_epoch": now - 120,
        "total_tests": 2,
        "total_success": 2,
        "write_seq": 2,
    })
    db.commit()
    st.model_cache[key] = make_cache_entry()

    second = tmp_path / "second.db"
    real_read = db._read_adoption_snapshot

    def swap_after_read(model_key):
        snapshot = real_read(model_key)  # A's durable row and history
        db.init(second)
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", swap_after_read)
    outcome = asyncio.run(db.record_result_async(
        key, _record(now), True, st.model_cache))

    assert outcome == (None, None, None, None)
    entry = st.model_cache[key]
    # B's rebuild is authoritative: the refused adoption must not put A's
    # pre-call (or an empty snapshot) projection back over it (S2-34-04).
    assert entry["status"] == "unknown"
    assert entry["total_tests"] == 0
    assert entry["_write_seq"] == 0
    assert entry["recent_history"] == []
    assert _table_count(second, "test_results") == 0
    assert _table_count(second, "model_state") == 0


def test_the_coroutine_start_generation_reaches_the_batcher_tag(
        fresh_db, tmp_path, monkeypatch):
    """F1c: reading ``_generation`` inside ``add()`` would stamp B, not A."""
    key = "Round28::tag"
    now = time.time()
    accepted_generation = db._generation
    st.model_cache[key] = make_cache_entry(
        status="online", first_ts_epoch=now - 60, recent_history=[],
        _write_seq=1, total_tests=1, total_success=1)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    real_persist = db._persist_record
    second = tmp_path / "second.db"

    async def swap_then_persist(model_key, record, state_kwargs, generation=None,
                                staged_record=None, compensation=None):
        db.init(second)
        return await real_persist(
            model_key, record, state_kwargs, generation,
            staged_record=staged_record, compensation=compensation)

    monkeypatch.setattr(db, "_persist_record", swap_then_persist)
    outcome = asyncio.run(db.record_result_async(
        key, _record(now), True, st.model_cache))

    assert outcome == (None, None, None, None)
    assert batcher._rows, "the accepted row is buffered for the flush"
    assert batcher._rows[0][3] == accepted_generation, (
        "add() must receive the captured generation, not the live one")
    assert batcher._rows[0][3] != db._generation
    # B is empty; its rebuild (not A's staged entry) owns the cache.
    assert st.model_cache[key]["_write_seq"] == 0
    assert st.model_cache[key]["status"] == "unknown"
    assert st.model_cache[key]["recent_history"] == []

    assert asyncio.run(batcher.flush()) is True
    assert batcher.stale_generation_drops() == 1
    assert _table_count(second, "test_results") == 0
    assert _table_count(second, "model_state") == 0


def test_a_reentrant_init_before_the_sync_sink_refuses_the_write(
        fresh_db, tmp_path, monkeypatch):
    """The immediate (batcher-less) sink carries the captured generation."""
    key = "Round28::sync-sink"
    now = time.time()
    st.model_cache[key] = make_cache_entry(
        status="online", first_ts_epoch=now - 60, recent_history=[],
        _write_seq=1, total_tests=1, total_success=1)
    second = tmp_path / "second.db"
    real_persist = db._persist_record

    async def swap_then_persist(model_key, record, state_kwargs, generation=None,
                                staged_record=None, compensation=None):
        db.init(second)
        return await real_persist(
            model_key, record, state_kwargs, generation,
            staged_record=staged_record, compensation=compensation)

    monkeypatch.setattr(db, "_persist_record", swap_then_persist)
    outcome = asyncio.run(db.record_result_async(
        key, _record(now), True, st.model_cache))

    assert outcome == (None, None, None, None)
    # B is empty; the replacement rebuild is the authoritative projection.
    assert st.model_cache[key]["status"] == "unknown"
    assert st.model_cache[key]["total_tests"] == 0
    assert st.model_cache[key]["_write_seq"] == 0
    assert st.model_cache[key]["recent_history"] == []
    assert _table_count(second, "test_results") == 0
    assert _table_count(second, "model_state") == 0


def test_run_write_refuses_an_explicit_retired_generation(
        fresh_db, tmp_path):
    """A sequence that began on A must refuse after a re-entrant init(B)."""
    admitted = db._generation
    db.init(tmp_path / "second.db")

    def stale_write():
        with db._write_lock, db._write_transaction():
            return "stale"

    def live_write():
        with db._write_lock, db._write_transaction():
            return "live"

    assert asyncio.run(
        db.run_write(stale_write, _expected_generation=admitted)
    ) == (False, False)
    assert asyncio.run(
        db.run_write(live_write, _expected_generation=db._generation)
    ) == ("live", False)


# ── S1-3: retention CAS domains ───────────────────────────────────────────


def test_a_result_staged_after_the_stamp_cannot_skip_the_retention_sync(
        fresh_db, monkeypatch):
    """The purge deletes the old row; the staged write must not hide it."""
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "Round28::retention-race"
    now = time.time()
    old = _record(now - 200 * DAY, request_id="old", available=False)
    during = _record(now - 80 * DAY, request_id="during")
    new = _record(now, request_id="new")
    db.insert_result(key, old)
    db.insert_result(key, during)
    db.upsert_model_state(key, {
        "status": "online",
        "first_ts_epoch": old["ts_epoch"],
        "total_tests": 2,
        "total_success": 1,
        "write_seq": 2,
    })
    db.commit()
    st.model_cache[key] = make_cache_entry(
        status="online",
        first_ts_epoch=old["ts_epoch"],
        total_tests=2,
        total_success=1,
        recent_history=[db._history_record(old), db._history_record(during)],
        last_test=db._history_record(during),
        last_benchmark_epoch=during["ts_epoch"],
        last_success_test=db._history_record(during),
        last_success_epoch=during["ts_epoch"],
        _write_seq=2,
    )
    entry = st.model_cache[key]

    # The stamp is the event-loop token before the write stages.
    stamp = db.cache_stamp()
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    staged = asyncio.run(db.record_result_async(
        key, new, True, st.model_cache))
    assert staged[0] is not None
    assert batcher.pending_count() == 1
    assert entry["_write_seq"] != stamp[key][1], "the write advanced the seq"

    deleted = db.delete_old_results(now - 90 * DAY, stamp)
    assert deleted == 1

    # The durable start moved; the cache must follow even though the staged
    # write changed the sequence component of the CAS token.
    with db._ReadConn() as conn:
        durable_start = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?",
            (key,),
        ).fetchone()[0]
    assert entry["first_ts_epoch"] == durable_start
    assert entry["first_ts_epoch"] == pytest.approx(during["ts_epoch"])
    assert all(
        record["ts_epoch"] >= now - 90 * DAY for record in entry["recent_history"]
    ), "the cache kept a purged row"
    assert "old" not in [record["request_id"] for record in entry["recent_history"]]

    plan = stats.plan_chart_read(key, None, None, "card", "benchmark")
    assert plan is not None
    assert plan.since == pytest.approx(during["ts_epoch"])
    assert "old" not in [record["request_id"] for record in plan.records]

    # A second, no-op purge must not rewind the repaired projection.
    assert db.delete_old_results(now - 90 * DAY, db.cache_stamp()) == 0
    assert entry["first_ts_epoch"] == durable_start
    assert "old" not in [record["request_id"] for record in entry["recent_history"]]

    assert asyncio.run(batcher.flush()) is True
    assert entry["recent_history"][-1]["request_id"] == "new"


# ── S1-4: failed-write history mutation is reversible ─────────────────────


def _seed_capped_entry(key: str, records, *, cap: int):
    st.model_cache[key] = make_cache_entry(
        status="online",
        first_ts_epoch=records[0]["ts_epoch"],
        total_tests=len(records),
        total_success=sum(1 for record in records if record.get("success")),
        recent_history=[db._history_record(record) for record in records],
        last_test=db._history_record(records[-1]),
        last_benchmark_epoch=records[-1]["ts_epoch"],
        last_success_test=db._history_record(records[-1]),
        last_success_epoch=records[-1]["ts_epoch"],
        _write_seq=len(records),
    )
    return st.model_cache[key]


def test_a_failed_write_at_the_cap_keeps_the_durable_record(
        fresh_db, monkeypatch):
    """The staging path must not drop the oldest record before the commit."""
    key = "Round28::cap"
    now = time.time()
    records = [
        _record(now - 300, request_id="fail", available=False),
        _record(now - 200, request_id="ok1"),
        _record(now - 100, request_id="ok2"),
    ]
    for record in records:
        db.insert_result(key, record)
    db.upsert_model_state(key, {
        "status": "online",
        "first_ts_epoch": records[0]["ts_epoch"],
        "total_tests": 3,
        "total_success": 2,
        "write_seq": 3,
    })
    db.commit()
    entry = _seed_capped_entry(key, records, cap=3)
    monkeypatch.setattr(db, "_effective_history_cap", lambda: 3)
    monkeypatch.setattr(st.c, "recent_history_seconds", 10**9)

    real_insert = db.insert_result

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "insert_result", boom)
    outcome = asyncio.run(db.record_result_async(
        key, _record(now, request_id="recovered"), True, st.model_cache))
    assert outcome == (None, None, None, None)

    assert [record["request_id"] for record in entry["recent_history"]] == [
        "fail", "ok1", "ok2"], "the failed write dropped the oldest record"
    assert db.calc_uptime_pct(key) == 66.7

    monkeypatch.setattr(db, "insert_result", real_insert)
    success = asyncio.run(db.record_result_async(
        key, _record(now + 1, request_id="recovered"), True, st.model_cache))
    assert success[0] is not None
    assert [record["request_id"] for record in entry["recent_history"]] == [
        "ok1", "ok2", "recovered"], "the committed append must apply the cap"
    assert db.calc_uptime_pct(key) == 100.0


def test_a_failed_write_does_not_apply_the_cutoff_trim(
        fresh_db, monkeypatch):
    """The time-window trim belongs to the commit, like the count cap."""
    key = "Round28::cutoff"
    now = time.time()
    records = [
        _record(now - 7200, request_id="old", available=False),
        _record(now - 120, request_id="mid"),
        _record(now - 60, request_id="new"),
    ]
    for record in records:
        db.insert_result(key, record)
    db.upsert_model_state(key, {
        "status": "online",
        "first_ts_epoch": records[0]["ts_epoch"],
        "total_tests": 3,
        "total_success": 2,
        "write_seq": 3,
    })
    db.commit()
    entry = _seed_capped_entry(key, records, cap=100)
    monkeypatch.setattr(db, "_effective_history_cap", lambda: 100)
    monkeypatch.setattr(st.c, "recent_history_seconds", 3600)

    real_insert = db.insert_result

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "insert_result", boom)
    outcome = asyncio.run(db.record_result_async(
        key, _record(now, request_id="recovered"), True, st.model_cache))
    assert outcome == (None, None, None, None)
    assert [record["request_id"] for record in entry["recent_history"]] == [
        "old", "mid", "new"], "the failed write dropped an in-window record"

    monkeypatch.setattr(db, "insert_result", real_insert)
    success = asyncio.run(db.record_result_async(
        key, _record(now + 1, request_id="recovered"), True, st.model_cache))
    assert success[0] is not None
    assert [record["request_id"] for record in entry["recent_history"]] == [
        "mid", "new", "recovered"], "the committed append must trim the window"


# ── S2-2 call site: boot geometry ─────────────────────────────────────────


def test_boot_refuses_a_text_period_start_with_the_documented_error(tmp_path):
    """A TEXT chunk period is a boot refusal, never a raw ValueError."""
    path = tmp_path / "corrupt-geometry.db"
    db.close()
    db.init(path)
    try:
        with db._write_lock, db._write_transaction():
            db._write_conn.execute(
                "INSERT INTO cold_chunks (kind, model_key, test_type, "
                "period_start, period_seconds, codec, encoding_version, "
                "row_count, decode_row_cap, min_id, max_id, payload_len, "
                "payload_sha256, payload) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("fold", "Round28::boot", "benchmark", "x", 86400, "zlib",
                 2, 1, 1, 0, 0, 0, b"", b""),
            )
    finally:
        db.close()

    with pytest.raises(RuntimeError) as caught:
        db.init(path)
    message = str(caught.value)
    assert "cold_chunks chunk" in message
    assert "unreadable" in message
    assert "Restore the pre-upgrade database pair" in message


def test_a_failed_write_cannot_restore_a_row_a_concurrent_purge_deleted(
        fresh_db, monkeypatch):
    """The failure path removes only its own record; a purged row stays gone."""
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    key = "Round28::purge-direction"
    now = time.time()
    old = _record(now - 7200, request_id="old", available=False)
    mid = _record(now - 600, request_id="mid")
    db.insert_result(key, old)
    db.insert_result(key, mid)
    db.upsert_model_state(key, {
        "status": "online",
        "first_ts_epoch": old["ts_epoch"],
        "total_tests": 2,
        "total_success": 1,
        "write_seq": 2,
    })
    db.commit()
    entry = _seed_capped_entry(key, [old, mid], cap=100)
    assert db.delete_old_results(now - 3600, db.cache_stamp()) == 1
    assert [record["request_id"] for record in entry["recent_history"]] == ["mid"]

    real_insert = db.insert_result

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "insert_result", boom)
    outcome = asyncio.run(db.record_result_async(
        key, _record(now, request_id="recovered"), True, st.model_cache))
    assert outcome == (None, None, None, None)
    assert [record["request_id"] for record in entry["recent_history"]] == ["mid"], (
        "the failed-write compensation restored a row the purge deleted")
    assert entry["first_ts_epoch"] == pytest.approx(mid["ts_epoch"])
    monkeypatch.setattr(db, "insert_result", real_insert)
