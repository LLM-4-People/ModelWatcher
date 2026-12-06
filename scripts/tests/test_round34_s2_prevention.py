"""Round-34 S2 prevention: durability, retention, and cold-metadata fixes.

Every finding case targets a v1.2.9 defect and passes with the round-34 S2
owner fixes; the controls pin the healthy fast paths those fixes must keep.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time

import _cold_helpers as h
import _round34_s2_helpers as s
import pytest
from _round29_helpers import DAY
from _round29_helpers import entry as _entry_factory
from _round29_helpers import seed_state as _seed_state

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry

MAX = s.MAX


# ── Destructive retention and archive prune ────────────────────────────────


def test_retention_keeps_readable_rows_newer_than_cutoff(
        fresh_db, tmp_path, monkeypatch, caplog):
    """A merge chunk ending before the cutoff can still hold newer rows."""
    key = "R34::retention-merge"
    start = s.fold(key, monkeypatch, offsets=(0, 18 * 3600))
    s.shift_period(key, -DAY)
    db.close()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        db.init(tmp_path / "test.db")
    audit = "\n".join(r.getMessage() for r in caplog.records)
    print(f"meta={s.chunk_meta(key)} before="
          f"{[r['request_id'] for r in s.decoded(key)]}")
    deleted = db.delete_old_results(start + 12 * 3600, db.cache_stamp())
    after = [r["request_id"] for r in s.decoded(key)]
    print(f"deleted={deleted} chunks={s.chunk_count(key)} after={after}")
    assert "readable payload" in audit, "the merge shape was not accepted"
    assert s.chunk_count(key) == 1, "retention deleted the whole merge chunk"
    assert after == ["c1"], "retention deleted the row newer than its cutoff"
    assert deleted == 1
    assert s.raw_count(key) == 0


def test_retention_control_deletes_a_fully_expired_merge_chunk(
        fresh_db, tmp_path, monkeypatch):
    """The same unprovable chunk is still deleted when every row is old."""
    key = "R34::retention-control-expired"
    start = s.fold(key, monkeypatch, offsets=(0, 18 * 3600))
    s.shift_period(key, -DAY)
    db.close()
    db.init(tmp_path / "test.db")
    deleted = db.delete_old_results(start + 2 * DAY, db.cache_stamp())
    assert deleted == 2
    assert s.chunk_count(key) == 0


def test_retention_deletes_old_rows_under_a_later_stored_period(
        fresh_db, tmp_path, monkeypatch):
    """A stored start after the cutoff must not hide older readable rows."""
    key = "R34::retention-later-period"
    start = s.fold(key, monkeypatch, offsets=(0, 18 * 3600))
    s.shift_period(key, +DAY)
    db.close()
    db.init(tmp_path / "test.db")
    deleted = db.delete_old_results(start + 12 * 3600, db.cache_stamp())
    after = [r["request_id"] for r in s.decoded(key)]
    assert deleted == 1, "retention did not delete the row older than cutoff"
    assert after == ["c1"]


@pytest.mark.parametrize("shift,success_off", [
    (DAY, 3600),                 # stored period after the raw success (N1)
    (-DAY, 12 * 3600),           # stored period before the raw success (N3)
])
def test_archive_prune_keeps_old_and_drops_new_rows_under_an_advisory_period(
        fresh_db, tmp_path, monkeypatch, shift, success_off):
    """Archive prune deletes rows newer than the last success, never older."""
    key = f"R34::archive-{int(shift)}"
    start = s.fold(key, monkeypatch, offsets=(0, 18 * 3600),
                   available=False, success=False)
    s.shift_period(key, shift)
    db.close()
    db.init(tmp_path / "test.db")
    db.insert_result(key, h.record(start + success_off, request_id="success"))
    db.commit()
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    out = db.prune_trailing_failures_and_set_archived({key}, "auto")
    after = [r["request_id"] for r in s.decoded(key)]
    assert s.chunk_count(key) == 1, "archive prune deleted the whole chunk"
    assert after == ["c0"], "archive prune deleted/missed the wrong row"
    assert out.get(key) == 1


# ── Windowed readers on an accepted period-change merge ────────────────────


def test_period_change_merge_is_served_in_windowed_range(
        fresh_db, tmp_path, monkeypatch):
    key = "R34::merge-window"
    start = s.fold(key, monkeypatch)
    s.shift_period(key, -DAY)
    db.close()
    db.init(tmp_path / "test.db")
    all_time = db.query_time_range(key, "benchmark", start - 3600)
    windowed = db.query_time_range(key, "benchmark", start + 3600)
    finals = db.get_model_history(key, 10, since=start + 3600, finals_only=True)
    retries = db.get_model_history(key, 10, since=start + 3600)
    assert all_time == (start, start + 18 * 3600)
    assert windowed == (start + 6 * 3600, start + 18 * 3600), (
        "a windowed range lost the readable out-of-period rows")
    assert [r["request_id"] for r in finals] == ["c3", "c2", "c1"]
    assert [r["request_id"] for r in retries] == ["c3", "c2", "c1"]


@pytest.mark.parametrize("raw_floor", [False, True])
def test_last_success_beyond_the_stored_period(
        fresh_db, tmp_path, monkeypatch, raw_floor):
    """A cold success past the period must beat the raw floor, not hide."""
    key = f"R34::cold-last-success-{int(raw_floor)}"
    start = s.fold(key, monkeypatch)
    s.shift_period(key, -DAY)
    db.close()
    db.init(tmp_path / "test.db")
    if raw_floor:
        db.insert_result(key, h.record(start + 3600, request_id="raw-1h"))
        db.commit()
    last = db.load_all_last_successful_benchmarks(model_keys={key})[key]
    print(f"floor={raw_floor} last={last.get('request_id')}")
    assert last["request_id"] == "c3"
    assert last["ts_epoch"] == start + 18 * 3600


def test_advisory_bound_window_control(fresh_db, tmp_path, monkeypatch):
    """An in-period advisory lie with an in-period payload still serves windows."""
    key = "R34::advisory-window"
    start = s.fold(key, monkeypatch, offsets=(0, 60, 120))
    s.poison(key, "max_success_ts", 0.0)
    db.close()
    db.init(tmp_path / "test.db")
    assert db.query_time_range(key, "benchmark", start + 1) == (
        start + 60, start + 120)


def test_strict_geometry_still_refuses_boot(fresh_db, tmp_path, monkeypatch):
    """Advisory timestamps must not relax period/row-count/id geometry."""
    key = "R34::strict-geometry"
    s.fold(key, monkeypatch, offsets=(0, 60))
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET row_count = 'many' WHERE model_key = ?",
            (key,))
    coldstore.clear_cache()
    db.close()
    with pytest.raises(RuntimeError, match="row_count"):
        db.init(tmp_path / "test.db")


# ── Rollover rebase and the write-sequence CAS ─────────────────────────────


def test_rebase_drop_persists_and_keeps_later_writes(fresh_db, monkeypatch):
    """A dropped MAX-1 row must not wedge the rebased survivor or later writes."""
    key = "R34::rebase-drop"
    now, entry, batcher = s.seq_fixture(key, monkeypatch, seq=MAX - 2)
    asyncio.run(db.record_result_async(
        key, s.poison_row(now, 1), True, st.model_cache))
    asyncio.run(db.record_result_async(
        key, h.record(now + 2, request_id="good"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    first = db.get_all_model_states()[key]
    first_rows = sorted(r["request_id"] for r in db.get_model_history(key, 10))
    asyncio.run(db.record_result_async(
        key, h.record(now + 3, request_id="after"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    assert batcher.pending_count() == 0
    assert first["total_tests"] == 2
    assert first_rows == ["base", "good"]
    assert state["total_tests"] == entry["total_tests"] == 3
    assert state["write_seq"] == entry["_write_seq"]


def test_multi_drop_rebase_generalizes(fresh_db, monkeypatch):
    """Several dropped advancing rows must still let the rebased survivor win."""
    key = "R34::rebase-multi"
    now, entry, batcher = s.seq_fixture(key, monkeypatch, seq=MAX - 3)
    for i in range(3):
        asyncio.run(db.record_result_async(
            key, s.poison_row(now, i), True, st.model_cache))
    asyncio.run(db.record_result_async(
        key, h.record(now + 10, request_id="good"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    rows = sorted(r["request_id"] for r in db.get_model_history(key, 10))
    assert state["total_tests"] == entry["total_tests"] == 2
    assert state["write_seq"] == entry["_write_seq"]
    assert rows == ["base", "good"]


def test_rebase_with_two_staged_rows(fresh_db, monkeypatch):
    """Two rows staged across the rebase must commit every counter/sequence."""
    key = "R34::rebase-two"
    now, entry, batcher = s.seq_fixture(key, monkeypatch, seq=MAX - 2)
    for i in range(2):
        asyncio.run(db.record_result_async(
            key, h.record(now + i, request_id=f"n{i}"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    assert state["total_tests"] == entry["total_tests"] == 3
    assert state["write_seq"] == entry["_write_seq"]


@pytest.mark.parametrize("seq,writes", [(MAX - 1, 1), (MAX - 2, 2)])
def test_sequence_headroom_control(fresh_db, monkeypatch, seq, writes):
    key = f"R34::seq-control-{seq}"
    now, entry, batcher = s.seq_fixture(key, monkeypatch, seq=seq)
    for i in range(writes):
        asyncio.run(db.record_result_async(
            key, h.record(now + i, request_id=f"next{i}"), True,
            st.model_cache))
        assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    assert state["total_tests"] == entry["total_tests"]
    assert state["write_seq"] == entry["_write_seq"]


def test_counter_ceiling_control(fresh_db, monkeypatch):
    key = "R34::counter-control"
    now, entry, batcher = s.seq_fixture(key, monkeypatch, seq=2, total=MAX - 1)
    for i in range(2):
        asyncio.run(db.record_result_async(
            key, h.record(now + i, request_id=f"n{i}"), True, st.model_cache))
    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    assert state["total_tests"] == entry["total_tests"] == MAX


def test_purge_between_drop_commit_and_apply_keeps_counters(
        fresh_db, monkeypatch):
    """A purge after the batch commit must own the post-apply projection."""
    s.configure(monkeypatch)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    key = "R34::drop-purge-apply"
    now = time.time()
    base = h.record(now - 10 * DAY, request_id="base")
    db.insert_result(key, base)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": base["ts_epoch"],
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=base["ts_epoch"], total_tests=1,
        total_success=1, uptime_pct=100.0,
        recent_history=[db._history_record(base)])
    entry["_write_seq"] = 1
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    asyncio.run(db.record_result_async(
        key, s.poison_row(now, 1), True, st.model_cache))
    asyncio.run(db.record_result_async(
        key, h.record(now + 2, request_id="good"), True, st.model_cache))
    real_run_write = db.run_write
    purged = {"done": False}

    async def gated_run_write(fn, *args, **kwargs):
        result = await real_run_write(fn, *args, **kwargs)
        if not purged["done"] and getattr(fn, "__func__", None) is \
                db.WriteBatcher._flush_batch:
            purged["done"] = True
            db.delete_old_results(now - 5 * DAY, db.cache_stamp())
        return result

    monkeypatch.setattr(db, "run_write", gated_run_write)
    assert asyncio.run(batcher.flush()) is True
    state = db.get_all_model_states()[key]
    live = st.model_cache[key]
    assert state["total_tests"] == live["total_tests"]
    assert state["write_seq"] == live["_write_seq"]
    assert [r["request_id"] for r in db.get_model_history(key, 20)] == ["good"]


# ── Generation-refused restore and post-commit sync guards ─────────────────


def test_inflight_write_restore_uses_the_replacement_projection(
        fresh_db, tmp_path, monkeypatch):
    """A generation-refused write must not restore A's snapshot over B's cache."""
    key = "R34::inflight-restore"
    _now, result = s.inflight_refusal(key, tmp_path, monkeypatch)
    live = st.model_cache[key]
    print(f"result={result} status={live['status']!r} "
          f"total={live['total_tests']} seq={live['_write_seq']}")
    assert result == (None, None, None, None)
    assert live["status"] == "offline", "restored the retired A projection"
    assert live["total_tests"] == 8
    assert live["_write_seq"] == 9


def test_adoption_generation_refusal_leaves_the_rebuilt_projection(
        fresh_db, tmp_path, monkeypatch):
    """A re-created entry's adoption refused by init must not restore A."""
    key = "R34::adoption-restore"
    _a, b_path, now, _a_rows = s.two_db_scenario(tmp_path, monkeypatch, key)
    st.model_cache[key] = s.recreated_entry(key)
    real_read = db._read_adoption_snapshot

    def gated_read(model_key):
        snapshot = real_read(model_key)
        db.init(b_path)
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", gated_read)
    result = asyncio.run(db.record_result_async(
        key, h.record(now, request_id="next"), True, st.model_cache))
    live = st.model_cache[key]
    print(f"result={result} status={live['status']!r} "
          f"total={live['total_tests']} seq={live.get('_write_seq')}")
    assert result == (None, None, None, None)
    assert live["status"] == "offline", "restored the retired A projection"
    assert live["total_tests"] == 8
    assert live["_write_seq"] == 9


def test_inflight_restore_does_not_wedge_the_next_replacement_write(
        fresh_db, tmp_path, monkeypatch):
    """A restored older sequence must not block B's next durable state write."""
    key = "R34::inflight-wedge"
    now, _result = s.inflight_refusal(key, tmp_path, monkeypatch)
    asyncio.run(db.record_result_async(
        key, h.record(now + 1, request_id="b-next"), True, st.model_cache))
    state = db.get_all_model_states()[key]
    live = st.model_cache[key]
    print(f"after next: durable={state['total_tests']}/{state['write_seq']} "
          f"cache={live['total_tests']}/{live['_write_seq']}")
    assert state["total_tests"] == 9
    assert state["write_seq"] == 10
    assert state["total_tests"] == live["total_tests"]


def test_same_generation_failed_write_still_rolls_back(fresh_db, monkeypatch):
    """The generation fix must keep the ordinary failed-write compensation."""
    key = "R34::failed-write-control"
    now, entry, _batcher = s.seq_fixture(key, monkeypatch, seq=1)

    async def refuse(*_args, **_kwargs):
        return False

    monkeypatch.setattr(db, "_persist_record", refuse)
    monkeypatch.setattr(db, "write_batcher", None)
    result = asyncio.run(db.record_result_async(
        key, h.record(now, request_id="refused"), True, st.model_cache))
    assert result == (None, None, None, None)
    assert entry["total_tests"] == 1
    assert entry["_write_seq"] == 1
    assert [r["request_id"] for r in entry["recent_history"]] == ["base"]
    assert entry["testing_benchmark"] is False


def test_adoption_epoch_failure_does_not_restore_purged_rows(
        fresh_db, monkeypatch):
    """Two purges during the adoption retry must not resurrect deleted rows."""
    s.configure(monkeypatch)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    key = "R34::adoption-purge"
    now = time.time()
    old = [h.record(now - days * DAY, request_id=f"old{days}")
           for days in (10, 9)]
    recent = h.record(now - 60, request_id="recent")
    rows = [*old, recent]
    h.seed({key: rows})
    _seed_state(key, rows, uptime=100.0, extra={
        "first_ts_epoch": old[0]["ts_epoch"], "write_seq": 1,
    })
    entry = _entry_factory(key, rows, seq=False)
    entry["first_ts_epoch"] = old[0]["ts_epoch"]
    real_read = db._read_adoption_snapshot
    calls = {"n": 0}

    def gated_read(model_key):
        snapshot = real_read(model_key)
        calls["n"] += 1
        cutoff = now - (9.5 if calls["n"] == 1 else 8.5) * DAY
        assert db.delete_old_results(cutoff, db.cache_stamp()) == 1
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", gated_read)
    result = asyncio.run(db.record_result_async(
        key, h.record(now, request_id="next"), True, st.model_cache))
    live = st.model_cache[key]
    ids = [r.get("request_id") for r in live.get("recent_history", [])]
    print(f"result={result} calls={calls['n']} cache ids={ids} "
          f"durable ids={[r['request_id'] for r in db.get_model_history(key, 20)]}")
    assert result == (None, None, None, None)
    assert "old10" not in ids and "old9" not in ids, (
        "the failed adoption restored purged rows")


def test_prune_sync_after_init_does_not_touch_the_replacement(
        fresh_db, tmp_path, monkeypatch):
    """A prune committed to A must not project into B after a re-entrant init."""
    s.configure(monkeypatch)
    key = "R34::prune-sync"
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    rows = [h.record(start + 60 * i, request_id=f"c{i}") for i in range(2)]
    h.seed({key: rows})
    assert h.fold(now=now)["rows"] == 2
    db.insert_result(key, h.record(now - DAY, request_id="fail",
                                   available=False, success=False))
    db.commit()
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": start,
        "total_tests": 3, "total_success": 2, "write_seq": 3,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=start, total_tests=3,
        total_success=2, uptime_pct=100.0, recent_history=[])
    entry["_write_seq"] = 3
    st.model_cache[key] = entry
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    b_path = tmp_path / "b.db"
    real_sync = db._sync_after_prune

    def gated_sync(*args, **kwargs):
        db.init(b_path)
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(db, "_sync_after_prune", gated_sync)
    db.prune_trailing_failures_and_set_archived({key}, "auto")
    live = st.model_cache[key]
    print(f"after prune+init: total={live['total_tests']} "
          f"success={live['total_success']} status={live['status']!r} "
          f"start={live['first_ts_epoch']!r} seq={live.get('_write_seq')}")
    assert live["total_tests"] == 0, "A's prune projection leaked into B"
    assert live["total_success"] == 0
    assert live["status"] == "unknown"
    assert live["first_ts_epoch"] is None


def test_retention_sync_after_init_does_not_touch_the_replacement(
        fresh_db, tmp_path, monkeypatch):
    """A retention delete committed to A must not filter B's cache."""
    s.configure(monkeypatch)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    key = "R34::retention-sync"
    now = time.time()
    b_path = tmp_path / "b.db"
    b_rows = [h.record(now - 120 + i, request_id=f"b{i}") for i in range(3)]
    db.init(b_path)
    h.seed({key: b_rows})
    _seed_state(key, b_rows, uptime=50.0, status="offline", extra={
        "first_ts_epoch": b_rows[0]["ts_epoch"], "write_seq": 1,
    })
    db.close()
    db.init(tmp_path / "a.db")
    old = [h.record(now - days * DAY, request_id=f"old{days}")
           for days in (10, 9, 8)]
    recent = h.record(now - 60, request_id="recent")
    rows = [*old, recent]
    h.seed({key: rows})
    _seed_state(key, rows, uptime=100.0, extra={
        "status": "online", "first_ts_epoch": old[0]["ts_epoch"],
        "total_tests": 4, "total_success": 4, "write_seq": 1,
        "uptime_pct": 100.0,
    })
    entry = _entry_factory(key, rows, uptime=100.0)
    entry["first_ts_epoch"] = old[0]["ts_epoch"]
    entry["_write_seq"] = 1
    real_sync = db._sync_after_retention

    def gated_sync(*args, **kwargs):
        db.init(b_path)
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(db, "_sync_after_retention", gated_sync)
    assert db.delete_old_results(now + 1, db.cache_stamp()) == 4
    live = st.model_cache[key]
    print(f"after retention+init: total={live['total_tests']} "
          f"status={live['status']!r} start={live['first_ts_epoch']!r} "
          f"history={len(live['recent_history'])}")
    assert live["total_tests"] == 3, "A's retention projection leaked into B"
    assert live["status"] == "offline"
    assert live["first_ts_epoch"] == b_rows[0]["ts_epoch"]
    assert len(live["recent_history"]) == 3


# ── Boot-audit payload residency and pending-retry memo ────────────────────


def test_boot_audit_does_not_keep_eight_payloads_resident(
        fresh_db, tmp_path, monkeypatch, caplog):
    import shutil
    import tracemalloc

    heavy = tmp_path / "heavy.db"
    control = tmp_path / "control.db"
    s.big_undecodable_store(heavy, monkeypatch)
    db.close()
    shutil.copyfile(heavy, control)
    with sqlite3.connect(control) as conn:
        conn.execute(
            "UPDATE cold_chunks SET max_success_ts = period_start + 60")
        conn.commit()
    with sqlite3.connect(heavy) as conn:
        payload = conn.execute(
            "SELECT SUM(length(payload)) FROM cold_chunks").fetchone()[0]
    tracemalloc.start()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        db.init(heavy)
    _cur, heavy_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    db.close()
    tracemalloc.start()
    db.init(control)
    _cur, control_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    db.close()
    text = "\n".join(r.getMessage() for r in caplog.records)
    delta = heavy_peak - control_peak
    print(f"payload={payload} heavy={heavy_peak} control={control_peak} "
          f"delta={delta}")
    assert "8 undecodable" in text
    assert delta < payload // 4, (
        "boot audit kept every suspicious payload resident")


def test_boot_audit_readable_payloads_are_hydrated_one_at_a_time(
        fresh_db, tmp_path, monkeypatch):
    import shutil
    import tracemalloc

    heavy = tmp_path / "readable-heavy.db"
    control = tmp_path / "readable-control.db"
    reload_config()
    db.init(heavy)
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY), batch=8)
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    keys = [f"R34::audit-readable-{i}" for i in range(8)]
    h.seed({key: [h.record(start + i, request_id=f"r{i}",
                           error=os.urandom(1000).hex())
                  for i in range(400)]
            for key in keys})
    assert h.fold(now=now)["rows"] == 400 * len(keys)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET max_success_ts = 0 "
            "WHERE model_key LIKE 'R34::audit-readable-%'")
    db.close()
    coldstore.clear_cache()
    shutil.copyfile(heavy, control)
    with sqlite3.connect(control) as conn:
        conn.execute(
            "UPDATE cold_chunks SET max_success_ts = period_start + 60")
        conn.commit()
    with sqlite3.connect(heavy) as conn:
        payload = conn.execute(
            "SELECT SUM(length(payload)) FROM cold_chunks").fetchone()[0]
    tracemalloc.start()
    db.init(heavy)
    _cur, heavy_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    db.close()
    tracemalloc.start()
    db.init(control)
    _cur, control_peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    db.close()
    one = payload / 8
    delta = heavy_peak - control_peak
    print(f"readable payload={payload} one={one:.0f} heavy={heavy_peak} "
          f"control={control_peak} delta={delta}")
    assert delta < 8 * one, (
        "readable boot audit held every sampled payload plus the document")


def test_boot_audit_tolerates_an_undecodable_suspicious_chunk(
        fresh_db, tmp_path, monkeypatch, caplog):
    key = "R34::audit-undecodable"
    s.fold(key, monkeypatch, offsets=(0, 60, 120))
    s.poison(key, "max_success_ts", 0.0)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET payload = ? WHERE model_key = ?",
            (b"not-a-payload", key))
    coldstore.clear_cache()
    db.close()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        db.init(tmp_path / "test.db")
    assert s.chunk_count(key) == 1
    assert "undecodable" in "\n".join(r.getMessage() for r in caplog.records)


def test_boot_audit_samples_at_most_eight_chunks(fresh_db, tmp_path,
                                                 monkeypatch, caplog):
    for i in range(9):
        key = f"R34::audit-bound-{i}"
        s.fold(key, monkeypatch, offsets=(0, 60))
        s.poison(key, "max_success_ts", 0.0)
    db.close()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        db.init(tmp_path / "test.db")
    assert "9 chunk(s)" in "\n".join(r.getMessage() for r in caplog.records)


def test_reinit_rebuilds_the_pending_retry_memo(fresh_db, tmp_path,
                                                monkeypatch):
    s.configure(monkeypatch)
    key = "R34::pending-retry"
    now = time.time()
    path = tmp_path / "b.db"
    db.init(path)
    row = h.record(now - 60, request_id="retry-1")
    row.update({"retry_attempt": 1, "retry_total": 2})
    h.seed({key: [row]})
    _seed_state(key, [row], uptime=100.0, extra={
        "first_ts_epoch": row["ts_epoch"], "write_seq": 1,
    })
    st.model_cache[key] = make_cache_entry(
        status="online", recent_history=[db._history_record(row)])
    db.init(path)
    live = st.model_cache[key]
    print(f"pending={live.get('_pending_retry')!r} rows="
          f"{[r.get('request_id') for r in live['recent_history']]}")
    assert live.get("_pending_retry") == {
        "attempt": 1, "total": 2, "test_type": "benchmark"}
    assert [r["request_id"] for r in live["recent_history"]] == ["retry-1"]


@pytest.mark.parametrize("attempt,total,age", [
    (2, 2, 60),                    # completed retry: no memo
    (1, 2, 10 * DAY),              # expired retry: no memo
])
def test_reinit_pending_retry_negative_controls(
        fresh_db, tmp_path, monkeypatch, attempt, total, age):
    s.configure(monkeypatch)
    key = f"R34::pending-retry-control-{attempt}-{int(age)}"
    now = time.time()
    path = tmp_path / "b.db"
    db.init(path)
    row = h.record(now - age, request_id="row")
    row.update({"retry_attempt": attempt, "retry_total": total})
    h.seed({key: [row]})
    _seed_state(key, [row], uptime=100.0, extra={
        "first_ts_epoch": row["ts_epoch"], "write_seq": 1,
    })
    st.model_cache[key] = make_cache_entry(
        status="online", recent_history=[db._history_record(row)])
    db.init(path)
    assert st.model_cache[key].get("_pending_retry") is None


# ── Round-33 reload/purge controls ─────────────────────────────────────────


def test_reload_persist_refuses_a_full_purge(fresh_db, monkeypatch):
    config_mod, now = s.reload_fixture(monkeypatch, "R34::reload-full")
    epoch = db.history_purge_generation()
    trends, reliability = config_mod._analysis_maps()
    assert db.delete_old_results(now + 1, db.cache_stamp()) == 4
    asyncio.run(config_mod._persist_reload_analysis(
        trends, reliability, analysis_epoch=epoch))
    state = db.get_all_model_states()["R34::reload-full"]
    assert state["trends_json"] is None
    assert state["reliability_score"] is None


def test_reload_persist_writes_fresh_maps_after_a_purge_control(
        fresh_db, monkeypatch):
    config_mod, now = s.reload_fixture(monkeypatch, "R34::reload-fresh")
    assert db.delete_old_results(now - 9.5 * DAY, db.cache_stamp()) == 1
    epoch = db.history_purge_generation()
    trends, reliability = config_mod._analysis_maps()
    asyncio.run(config_mod._persist_reload_analysis(
        trends, reliability, analysis_epoch=epoch))
    state = db.get_all_model_states()["R34::reload-fresh"]
    assert state["reliability_score"] == 100.0
    assert (state["trends_json"] is not None) == (
        trends.get("R34::reload-fresh") is not None)
