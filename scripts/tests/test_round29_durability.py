"""Round-29 scope-2 durability tests, part 1 (S2-1..S2-3).

The adoption read now participates in the purge deletion epoch, staged history
records are not counted by a commit-point trim, and retention recomputes the
rolling projection from the survivors. The S2-4..S2-8 cases live in
``test_round29_projection.py``; both modules share ``_round29_helpers.py`` so
the two halves cannot drift.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time

import _cold_helpers as h
from _record_fixture import benchmark_record as _record
from _round29_helpers import (
    DAY,
)
from _round29_helpers import (
    durable_ids as _durable_ids,
)
from _round29_helpers import (
    entry as _entry,
)
from _round29_helpers import (
    ids as _ids,
)
from _round29_helpers import (
    seed_state as _seed_state,
)

from backend import db
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry

# ── S2-1: adoption vs retention/archive purge ──────────────────────────────


def test_adoption_read_retries_when_a_retention_purge_commits(
        fresh_db, monkeypatch):
    """A purge during the adoption read must not restore the purged start."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::adoption-retention"
    now = time.time()
    old = h.record(now - 7200, request_id="old", available=False)
    mid = h.record(now - 600, request_id="mid")
    new = h.record(now - 30, request_id="new")
    h.seed({key: [old, mid]})
    _seed_state(key, [old, mid], uptime=50.0)
    st.model_cache[key] = make_cache_entry()  # re-added model: no marker
    entry = st.model_cache[key]

    real_read = db._read_adoption_snapshot
    purged = []

    def read_then_purge(model_key):
        snapshot = real_read(model_key)   # pre-delete state + history
        purged.append(db.delete_old_results(now - 3600, db.cache_stamp()))
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", read_then_purge)
    try:
        asyncio.run(db.record_result_async(key, new, True, st.model_cache))
    finally:
        monkeypatch.setattr(db, "_read_adoption_snapshot", real_read)

    state = db.get_all_model_states()[key]
    assert purged and purged[0] == 1 and all(d == 0 for d in purged[1:]), purged
    assert entry["first_ts_epoch"] >= now - 3600, "the adoption restored the purged start"
    assert _ids(entry) == ["mid", "new"], _ids(entry)
    assert state["uptime_pct"] == 100.0, (
        "the post-adoption write persisted uptime over purged rows")
    trend_map = json.loads(state["trends_json"] or "{}")
    assert trend_map.get("since_ts") is None or trend_map["since_ts"] >= now - 3600, (
        f"the persisted trend map names the purged start: {trend_map}")


def test_adoption_read_does_not_resurrect_a_full_purge(fresh_db, monkeypatch):
    """A fully purged start must stay NULL, not be re-written from RAM."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::adoption-full"
    now = time.time()
    old = h.record(now - 7200, request_id="old", available=False)
    new = h.record(now - 30, request_id="new")
    h.seed({key: [old]})
    _seed_state(key, [old], uptime=0.0, status="error")
    st.model_cache[key] = make_cache_entry()
    entry = st.model_cache[key]

    real_read = db._read_adoption_snapshot
    purged = []

    def read_then_purge(model_key):
        snapshot = real_read(model_key)
        purged.append(db.delete_old_results(now - 3600, db.cache_stamp()))
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", read_then_purge)
    try:
        asyncio.run(db.record_result_async(key, new, True, st.model_cache))
    finally:
        monkeypatch.setattr(db, "_read_adoption_snapshot", real_read)

    state = db.get_all_model_states()[key]
    assert purged and purged[0] == 1 and all(d == 0 for d in purged[1:]), purged
    assert entry["first_ts_epoch"] is None or entry["first_ts_epoch"] >= now - 60, (
        "the pre-purge start survived in the cache")
    assert state["uptime_pct"] == 100.0, state["uptime_pct"]
    trend_map = json.loads(state["trends_json"] or "{}")
    assert trend_map.get("since_ts") is None or trend_map["since_ts"] >= now - 60, (
        f"the persisted trend map names the purged row: {trend_map}")


def test_adoption_read_observes_an_archived_bound_purge(fresh_db, monkeypatch):
    """The archived cutoff path is the same adoption/purge race."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::adoption-archived"
    now = time.time()
    old = h.record(now - 7200, request_id="old", available=False)
    mid = h.record(now - 600, request_id="mid")
    new = h.record(now - 30, request_id="new")
    h.seed({key: [old, mid]})
    _seed_state(key, [old, mid], uptime=50.0)
    db.set_archived({key}, True, source="manual")
    st.model_cache[key] = make_cache_entry()
    entry = st.model_cache[key]

    real_read = db._read_adoption_snapshot
    purged = []

    def read_then_purge(model_key):
        snapshot = real_read(model_key)
        purged.append(db.delete_old_results(
            None, db.cache_stamp(), archived_cutoff_epoch=now - 3600))
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", read_then_purge)
    try:
        asyncio.run(db.record_result_async(key, new, True, st.model_cache))
    finally:
        monkeypatch.setattr(db, "_read_adoption_snapshot", real_read)

    assert purged and purged[0] == 1 and all(d == 0 for d in purged[1:]), purged
    assert entry["first_ts_epoch"] >= now - 3600, entry["first_ts_epoch"]
    assert _ids(entry) == ["mid", "new"], _ids(entry)
    state = db.get_all_model_states()[key]
    assert state["uptime_pct"] == 100.0, state["uptime_pct"]


def test_a_second_purge_during_adoption_refuses_the_write(fresh_db, monkeypatch):
    """Two moving purge epochs must refuse, never install a stale snapshot."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    key = "R29::adoption-double-purge"
    now = time.time()
    old1 = h.record(now - 7200, request_id="old1", available=False)
    old2 = h.record(now - 5400, request_id="old2", available=False)
    mid = h.record(now - 600, request_id="mid")
    h.seed({key: [old1, old2, mid]})
    _seed_state(key, [old1, old2, mid], uptime=33.3)
    st.model_cache[key] = make_cache_entry()
    entry = st.model_cache[key]

    real_read = db._read_adoption_snapshot
    cutoffs = iter([now - 6300, now - 3600])
    purged = []

    def read_then_purge(model_key):
        snapshot = real_read(model_key)
        purged.append(db.delete_old_results(next(cutoffs), db.cache_stamp()))
        return snapshot

    monkeypatch.setattr(db, "_read_adoption_snapshot", read_then_purge)
    try:
        outcome = asyncio.run(db.record_result_async(
            key, h.record(now - 10, request_id="new"), True, st.model_cache))
    finally:
        monkeypatch.setattr(db, "_read_adoption_snapshot", real_read)

    assert outcome == (None, None, None, None), outcome
    assert purged == [1, 1], purged
    assert "_write_seq" not in entry, "a refused adoption kept a sequence"
    # The refused adoption must not restore the pre-purge snapshot over the
    # purge's own cache repair (S2-34-05): the purged rows stay absent and the
    # surviving projection is the durable one.
    cached_ids = [r.get("request_id") for r in entry["recent_history"]]
    assert "old1" not in cached_ids and "old2" not in cached_ids
    assert entry["total_tests"] == 3
    assert (entry.get("last_success_test") or {}).get("request_id") == "mid"
    assert "new" not in _durable_ids(key), "a refused adoption wrote its result"


# ── S2-2: staged history is not counted by a commit-point trim ─────────────


def test_a_flush_trim_does_not_count_a_staged_failed_write(fresh_db, monkeypatch):
    """A capacity-rejected sync write fails after the flush's trim counted it.

    Production shape: two results are in flight (max_pending=2), the third is
    rejected by ``add()`` and takes the synchronous fallback, whose insert
    fails after the flush has already trimmed.
    """
    reload_config()
    monkeypatch.setattr(st.c, "recent_history_seconds", 10 ** 9)
    key = "R29::staged-flush"
    now = time.time()
    base = [h.record(now - 300 + i, request_id=rid)
            for i, rid in enumerate(["A", "B", "C"])]
    h.seed({key: base})
    _seed_state(key, base)
    entry = _entry(key, base)
    monkeypatch.setattr(db, "_effective_history_cap", lambda: 3)

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=2, max_pending=2)
    monkeypatch.setattr(db, "write_batcher", batcher)

    committed = threading.Event()
    release_flush = threading.Event()
    allow_fail = threading.Event()
    real_flush_batch = db.WriteBatcher._flush_batch

    def gated_flush(self, batch):
        ok = real_flush_batch(self, batch)
        committed.set()
        assert release_flush.wait(10), "flush was never released"
        return ok

    def failing_insert(model_key, record):
        assert allow_fail.wait(10), "failed insert was never released"
        raise sqlite3.OperationalError("simulated disk failure")

    monkeypatch.setattr(db.WriteBatcher, "_flush_batch", gated_flush)
    monkeypatch.setattr(db, "insert_result", failing_insert)

    async def scenario():
        for rid in ("D1", "D2"):
            await db.record_result_async(
                key, h.record(now - 60, request_id=rid), True, st.model_cache)
        # The second add hit max_buffer and scheduled the flush.
        while not committed.is_set():
            await asyncio.sleep(0.01)
        # Both batch rows are in flight == max_pending -> add() rejects D3 and
        # it enters the synchronous fallback, which will fail.
        write_task = asyncio.create_task(db.record_result_async(
            key, h.record(now - 20, request_id="D3"), True, st.model_cache))
        await asyncio.sleep(0.05)
        assert _ids(entry)[-1] == "D3", _ids(entry)
        release_flush.set()
        while batcher.pending_count() != 0:
            await asyncio.sleep(0.01)
        allow_fail.set()
        return await write_task

    asyncio.run(scenario())

    durable = _durable_ids(key)
    assert _ids(entry) == ["C", "D1", "D2"], (
        f"the failed staged write evicted a durable row: {_ids(entry)}")
    assert set(durable) == {"A", "B", "C", "D1", "D2"}, durable


def test_the_refill_merge_keeps_a_staged_record_and_the_durable_cap(
        fresh_db, monkeypatch):
    """The union must not let a staged record displace a committed one."""
    reload_config()
    monkeypatch.setattr(st.c, "recent_history_seconds", 10 ** 9)
    key = "R29::staged-merge"
    now = time.time()
    rows = [h.record(now - 300 + i, request_id=rid)
            for i, rid in enumerate(["A", "B"])]
    entry = _entry(key, rows)
    monkeypatch.setattr(db, "_effective_history_cap", lambda: 2)
    staged = db._history_record(h.record(now - 10, request_id="D"))
    entry["recent_history"].append(staged)
    db._stage_history_record(entry, staged)

    db.merge_recent_history(entry, [dict(r) for r in rows])

    assert _ids(entry) == ["A", "B", "D"], _ids(entry)
    assert db._STAGED_HISTORY_KEY in entry


def test_a_staged_record_older_than_the_cutoff_is_kept(fresh_db, monkeypatch):
    """A late-timestamped staged row must not be dropped by the cutoff."""
    reload_config()
    now = time.time()
    entry = make_cache_entry(recent_history=[])
    committed = db._history_record(h.record(now - 30, request_id="recent"))
    staged = db._history_record(h.record(now - 10_000, request_id="late"))
    entry["recent_history"] = [staged, committed]
    db._stage_history_record(entry, staged)
    monkeypatch.setattr(st.c, "recent_history_seconds", 60)

    db._trim_history(entry)

    assert _ids(entry) == ["late", "recent"], _ids(entry)


def test_a_dropped_batch_row_is_removed_from_the_served_window(fresh_db):
    """A row the durable sink drops is not left behind as a phantom record."""
    reload_config()
    monkeypatch_key = "R29::staged-drop"
    now = time.time()
    entry = _entry(monkeypatch_key, [])
    poison = _record(now, request_id="poison")
    poison["reasoning_tokens"] = 10 ** 30   # outside int64: sqlite refuses it
    staged = db._append_history(entry, poison)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    batcher.add(monkeypatch_key, poison, {"status": "online", "total_tests": 1,
                                          "total_success": 1, "write_seq": 1},
                db._generation, staged)
    assert asyncio.run(batcher.flush()) is True
    assert _ids(entry) == [], _ids(entry)
    assert db._STAGED_HISTORY_KEY not in entry


# ── S2-3: retention refreshes the rolling projection ───────────────────────


def test_retention_recomputes_uptime_from_surviving_rows(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::uptime-partial"
    now = time.time()
    rows = [h.record(now - 7200 + i, request_id=f"f{i}", available=False)
            for i in range(3)]
    rows.append(h.record(now - 60, request_id="ok"))
    h.seed({key: rows})
    _seed_state(key, rows, uptime=25.0)
    entry = _entry(key, rows, uptime=25.0)

    deleted = db.delete_old_results(now - 3600, db.cache_stamp())
    state = db.get_all_model_states()[key]
    assert deleted == 3
    assert entry["uptime_pct"] == 100.0, "card uptime names deleted failures"
    assert state["uptime_pct"] == 100.0, "model_state uptime names deleted failures"
    assert db.calc_uptime_pct(key) == 100.0


def test_a_full_retention_purge_clears_uptime(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::uptime-full"
    now = time.time()
    rows = [h.record(now - 7200 + i, request_id=f"f{i}", available=False)
            for i in range(2)]
    h.seed({key: rows})
    _seed_state(key, rows, uptime=0.0, status="error")
    entry = _entry(key, rows, uptime=0.0)

    deleted = db.delete_old_results(now - 3600, db.cache_stamp())
    state = db.get_all_model_states()[key]
    assert deleted == 2
    assert entry["uptime_pct"] is None
    assert state["uptime_pct"] is None
    assert state["status"] == "unknown"
    assert entry["status"] == "unknown"


def test_an_archived_bound_purge_recomputes_uptime(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    key = "R29::uptime-archived"
    now = time.time()
    rows = [h.record(now - 7200 + i, request_id=f"f{i}", available=False)
            for i in range(2)]
    rows.append(h.record(now - 60, request_id="ok"))
    h.seed({key: rows})
    _seed_state(key, rows, uptime=33.3)
    db.set_archived({key}, True, source="auto")
    entry = _entry(key, rows, uptime=33.3)

    deleted = db.delete_old_results(
        None, db.cache_stamp(), archived_cutoff_epoch=now - 3600)
    state = db.get_all_model_states()[key]
    assert deleted == 2
    assert entry["uptime_pct"] == 100.0
    assert state["uptime_pct"] == 100.0


def test_a_staged_write_is_not_clobbered_by_the_purge_recompute(
        fresh_db, monkeypatch):
    """The transaction tuple applies only to the sequence the stamp observed."""
    reload_config()
    key = "R29::uptime-staged"
    rows = [h.record(1000.0 + i, request_id=f"r{i}") for i in range(3)]
    entry = _entry(key, rows)
    entry["_write_seq"] = 9
    entry["total_tests"] = 3
    entry["total_success"] = 3
    entry["uptime_pct"] = 75.0

    db._finish_cached_after_purge(
        key, 1000.0, (0, 0, "unknown", None, None, None),
        keep_newer=True, expected_seq=8)

    assert entry["total_tests"] == 3
    assert entry["total_success"] == 3
    assert entry["uptime_pct"] == 75.0, "the purge clobbered a newer staged write"
    assert entry["status"] == "online"


