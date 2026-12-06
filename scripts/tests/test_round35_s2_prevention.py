"""Round-35 S2 prevention: retry extents gate every destructive cold delete.

Every case fails on the v1.2.10 tree for the mechanism in its docstring and
passes once schema v44 records ``min_retry_ts``/``max_retry_ts`` and the
archive/retention geometry proof requires them (S2-35-01), the rebuild stops
marking a state-less entry as adopted (S2-35-03), a no-op straddler pass does
not rewrite the payload (S2-35-04), and a retention purge reconciles a
cache-only adopted model's start and served history (NEW-1), and a queued
purge reconciles a cache-only adoption that landed after its queue-time stamp
(NEW-2) or while its transaction was open (A-NEW-3), including a durable
hot-add whose queue-time token had no known start (A-NEW-4).

The NEW-1 cases adopt a model with no ``model_state`` row (the hot-add path),
complete or block its exact repair, then run a retention purge that trims the
oldest rows of its only chunk: the cache start/window must move immediately,
the first durable write must carry that start, and the lifetime counters stay
the write path's. NEW-2 takes the scheduler's ``cache_stamp()`` before the
adoption and runs the purge with that stale token: the purge's post-commit
snapshot must still reconcile it, while an adoption that reads the already
post-purge rows must be left alone. A-NEW-3 installs the adoption while the
purge transaction is still open, after any pre-transaction snapshot but
before the commit and deletion-epoch bump; the post-commit snapshot taken
under the same lock as the bump must include it. The archive prune is not an
affected path: it deletes rows newer than the last success (the start cannot
move) and creates the state row in the same transaction, so its history
filter already iterates the pruned keys.
"""
from __future__ import annotations

import asyncio
import threading
import time

import _cold_helpers as h
import pytest
from _round29_helpers import DAY
from _round35_durability_helpers import (
    chunk_meta,
    configure_adoption,
    decoded,
    fold_chunk,
    mark_legacy,
    new_entry,
    raw_count,
    set_period_seconds,
    shift_period,
    shutdown_reads,
    store_chunk,
)

from backend import cold_db, coldstore, config, db, migrations
from backend import state as st
from backend.metrics import make_cache_entry
from backend.stats import build_summary_response

RETRY = {"available": False, "success": False, "retry_attempt": 1,
         "retry_total": 3}


@pytest.fixture(autouse=True)
def _clean_round35_cache():
    yield
    for key in [key for key in st.model_cache if key.startswith("R35::")]:
        st.model_cache.pop(key, None)
    db.cancel_adoption_repairs()
    coldstore.cache().clear()


# ── S2-35-01: destructive whole-chunk delete with a failed retry ───────────


def test_a_failed_retry_newer_than_the_retention_cutoff_survives(
        fresh_db, tmp_path, monkeypatch):
    """Retention may not delete the whole chunk when a retry is newer."""
    key = "R35::retention-failed-retry"
    start = fold_chunk(key, monkeypatch, [
        (7 * 3600, "final", {}),
        (18 * 3600, "retry", RETRY),
    ])
    shift_period(key, -12 * 3600)
    db.close()
    db.init(tmp_path / "test.db")   # the boot accepts the readable shape
    meta = chunk_meta(key)
    assert meta[0]["period_start"] == start - 12 * 3600
    assert meta[0]["row_count"] == 2
    assert meta[0]["min_ts"] == meta[0]["max_ts"] == start + 7 * 3600
    assert meta[0]["min_retry_ts"] == meta[0]["max_retry_ts"] == start + 18 * 3600
    assert meta[0]["bounds_version"] == 1
    assert "retry" in [row["request_id"] for row in db.get_model_history(key, 50)]

    deleted = db.delete_old_results(start + 15 * 3600, db.cache_stamp())
    after = [row["request_id"] for row in decoded(key)]
    assert deleted == 1, (
        f"retention deleted {deleted} row(s): the failed retry newer than "
        "the cutoff was destroyed")
    assert after == ["retry"]
    assert raw_count(key) == 0, "no raw copy of the deleted row exists"
    assert chunk_meta(key)[0]["bounds_version"] == 1


def test_a_failed_retry_older_than_the_archive_cutoff_survives(
        fresh_db, monkeypatch):
    """The archive prune may not delete a retry older than the last success."""
    key = "R35::archive-failed-retry"
    start = fold_chunk(key, monkeypatch, [
        (1 * 3600, "retry", RETRY),
        (7 * 3600, "final-fail", {"available": False, "success": False}),
    ])
    shift_period(key, 6 * 3600)
    meta = chunk_meta(key)
    assert meta[0]["period_start"] == start + 6 * 3600
    assert meta[0]["min_ts"] == meta[0]["max_ts"] == start + 7 * 3600
    assert meta[0]["max_success_ts"] is None
    db.insert_result(key, h.record(start + 2 * 3600, request_id="success"))
    db.commit()
    assert "retry" in [row["request_id"]
                       for row in db.get_model_history(key, 50)]

    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    outcome = db.prune_trailing_failures_and_set_archived({key}, "auto")
    after = [row["request_id"] for row in decoded(key)]
    assert outcome.get(key) == 1, (
        f"archive prune removed {outcome.get(key)} row(s): the failed retry "
        "older than the last success was destroyed")
    assert after == ["retry"]


@pytest.mark.parametrize(("specs", "cutoff_offset", "survivors"), [
    # A fully expired chunk still deletes by geometry.
    ([(1 * 3600, "old", {}), (7 * 3600, "newer", {})],
     2 * DAY, []),
    # A failed retry older than the retention cutoff still expires.
    ([(1 * 3600, "retry", RETRY), (7 * 3600, "final", {})],
     2 * 3600, ["final"]),
])
def test_retention_controls_still_remove_expired_rows(
        fresh_db, monkeypatch, specs, cutoff_offset, survivors):
    """The retry gate must not disable the legitimate destructive paths."""
    key = f"R35::retention-control-{cutoff_offset}-{len(specs)}"
    start = fold_chunk(key, monkeypatch, specs)
    deleted = db.delete_old_results(
        start + cutoff_offset, db.cache_stamp())
    assert [row["request_id"] for row in decoded(key)] == survivors
    assert deleted == len(specs) - len(survivors)


def test_an_archive_trailing_failed_retry_still_deletes(
        fresh_db, monkeypatch):
    """A retry newer than the last success is part of the pruned tail."""
    key = "R35::archive-trailing-retry"
    start = fold_chunk(key, monkeypatch, [
        (6 * 3600, "retry", RETRY),
        (7 * 3600, "final-fail", {"available": False, "success": False}),
    ])
    db.insert_result(key, h.record(start + 2 * 3600, request_id="success"))
    db.commit()
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    outcome = db.prune_trailing_failures_and_set_archived({key}, "auto")
    assert outcome.get(key) == 2
    assert decoded(key) == []


def test_a_v1_in_period_retry_chunk_still_deletes_from_geometry(
        fresh_db, monkeypatch):
    """A v1 chunk whose retry extents are KNOWN keeps the fast path."""
    key = "R35::geometry-fast-path"
    start = fold_chunk(key, monkeypatch, [
        (6 * 3600, "retry", RETRY), (7 * 3600, "final", {}),
    ])
    assert chunk_meta(key)[0]["bounds_version"] == 1
    decodes = []
    real_iter = cold_db._iter_decoded_chunk

    def forbidden(*args, **kwargs):
        decodes.append(1)
        return real_iter(*args, **kwargs)

    monkeypatch.setattr(cold_db, "_iter_decoded_chunk", forbidden)
    deleted = db.delete_old_results(start + 2 * DAY, db.cache_stamp())
    assert decodes == [], "a provable v1 chunk was needlessly decoded"
    assert deleted == 2
    assert chunk_meta(key) == []


def test_a_legacy_chunk_decodes_before_deleting_and_upgrades_on_rewrite(
        fresh_db, monkeypatch):
    """A v43 chunk has no retry extent: geometry may not decide its delete."""
    key = "R35::legacy-decode"
    start = fold_chunk(key, monkeypatch, [
        (7 * 3600, "final", {}), (18 * 3600, "retry", RETRY),
    ])
    shift_period(key, -12 * 3600)
    mark_legacy(key)
    assert chunk_meta(key)[0]["bounds_version"] == 0
    assert "retry" in [row["request_id"]
                       for row in db.get_model_history(key, 50)], (
        "a legacy v0 chunk's NULL retry columns quarantined its decode")
    deleted = db.delete_old_results(start + 15 * 3600, db.cache_stamp())
    after = [row["request_id"] for row in decoded(key)]
    assert deleted == 1
    assert after == ["retry"]
    rewritten = chunk_meta(key)[0]
    assert rewritten["bounds_version"] == 1
    assert rewritten["min_retry_ts"] == rewritten["max_retry_ts"] == (
        start + 18 * 3600)


def test_a_legacy_fully_expired_chunk_still_deletes(fresh_db, monkeypatch):
    key = "R35::legacy-expired"
    start = fold_chunk(key, monkeypatch, [
        (1 * 3600, "old", {}), (7 * 3600, "newer", {}),
    ])
    mark_legacy(key)
    assert db.delete_old_results(start + 2 * DAY, db.cache_stamp()) == 2
    assert chunk_meta(key) == []


def test_a_malformed_bounds_version_decodes_and_fails_closed(
        fresh_db, monkeypatch):
    """A wrong-typed contract cell reads as v0; the purge must not raise."""
    key = "R35::bad-bounds-version"
    start = fold_chunk(key, monkeypatch, [
        (7 * 3600, "final", {}), (18 * 3600, "retry", RETRY),
    ])
    shift_period(key, -12 * 3600)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET bounds_version = 'v1' WHERE model_key = ?",
            (key,))
    coldstore.clear_cache()
    deleted = db.delete_old_results(start + 15 * 3600, db.cache_stamp())
    assert deleted == 1
    assert [row["request_id"] for row in decoded(key)] == ["retry"]


# ── candidate selection: out-of-period retries are considered ──────────────


def test_retention_selects_a_chunk_whose_retry_precedes_its_period(
        fresh_db, monkeypatch):
    """A stale retry outside the stored period is still considered (leak)."""
    key = "R35::retention-selection-leak"
    start = fold_chunk(key, monkeypatch, [
        (7 * 3600, "final", {}), (1 * 3600, "retry", RETRY),
    ])
    shift_period(key, 6 * 3600, seconds=int(DAY))
    meta = chunk_meta(key)[0]
    assert meta["min_retry_ts"] == start + 1 * 3600
    deleted = db.delete_old_results(start + 5 * 3600, db.cache_stamp())
    assert deleted == 1
    assert [row["request_id"] for row in decoded(key)] == ["final"]


def test_archive_selects_a_chunk_whose_retry_follows_its_period(
        fresh_db, monkeypatch):
    """A retry after the shortened period is still considered (leak)."""
    key = "R35::archive-selection-leak"
    start = fold_chunk(key, monkeypatch, [
        (7 * 3600, "final-fail", {"available": False, "success": False}),
        (25 * 3600, "retry", RETRY),
    ], period=2 * int(DAY))
    set_period_seconds(key, DAY)
    db.insert_result(key, h.record(start + 24.5 * 3600, request_id="success"))
    db.commit()
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    outcome = db.prune_trailing_failures_and_set_archived({key}, "auto")
    assert outcome.get(key) == 1
    assert [row["request_id"] for row in decoded(key)] == ["final-fail"]


# ── S2-35-04: a no-op retention pass does not rewrite the merge chunk ──────


def test_a_noop_retention_pass_does_not_reencode_the_merge_chunk(
        fresh_db, monkeypatch):
    key = "R35::noop-rewrite"
    start = fold_chunk(key, monkeypatch, [
        (0, "old", {}), (18 * 3600, "tail", {}),
    ])
    shift_period(key, -DAY)
    calls = []
    real_replace = coldstore.replace_chunk_rows

    def spy(conn, chunk, rows, **kwargs):
        removed = real_replace(conn, chunk, rows, **kwargs)
        calls.append(removed)
        return removed

    monkeypatch.setattr(coldstore, "replace_chunk_rows", spy)
    first = db.delete_old_results(start + 12 * 3600, db.cache_stamp())
    second = db.delete_old_results(start + 12 * 3600, db.cache_stamp())
    assert first == 1 and calls == [1]
    assert second == 0
    assert [row["request_id"] for row in decoded(key)] == ["tail"]


# ── S2-35-03: a re-init must not mark a state-less entry as adopted ────────


def test_a_reinit_adopts_a_state_less_entry_on_its_first_write(
        fresh_db, tmp_path):
    key = "R35::reinit-state-less"
    now = time.time()
    rows = [h.record(now - 300 + index, request_id=f"seed{index}")
            for index in range(3)]
    h.seed({key: rows})
    assert db.get_all_model_states().get(key) is None
    st.model_cache[key] = make_cache_entry()

    db.close()
    db.init(tmp_path / "test.db")     # re-entrant init on the same file
    entry = st.model_cache[key]
    assert "_write_seq" not in entry, (
        "the rebuild marked a state-less entry as already adopted")
    old_start = min(row["ts_epoch"] for row in rows)

    async def main():
        await db.record_result_async(
            key, h.record(now + 10, request_id="new"), True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        shutdown_reads()
    state = db.get_all_model_states()[key]
    assert state["total_tests"] == 4, (
        f"the first write after re-init persisted total_tests="
        f"{state['total_tests']} instead of the 4 retained rows")
    assert state["first_ts_epoch"] == old_start
    db.reconcile_model_state()
    assert db.get_all_model_states()[key]["total_tests"] == 4
    db.reconcile_model_state(full=True)
    assert db.get_all_model_states()[key]["total_tests"] == 4


def test_a_reinit_keeps_the_zero_marker_for_an_empty_replacement(
        fresh_db, tmp_path):
    """The round-28/32 contract: an empty replacement still marks seq 0."""
    key = "R35::reinit-empty"
    st.model_cache[key] = make_cache_entry()
    db.close()
    db.init(tmp_path / "test.db")
    assert st.model_cache[key]["_write_seq"] == 0


def test_a_reinit_keeps_a_real_state_projection(fresh_db, tmp_path):
    key = "R35::reinit-state"
    now = time.time()
    h.seed({key: [h.record(now - 60, request_id="seed")]})
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 60,
        "total_tests": 1, "total_success": 1, "write_seq": 7,
    })
    db.commit()
    st.model_cache[key] = make_cache_entry()
    db.close()
    db.init(tmp_path / "test.db")
    entry = st.model_cache[key]
    assert entry["_write_seq"] == 7
    assert entry["total_tests"] == 1


def test_the_projection_marker_is_owned_by_one_helper(fresh_db):
    """The startup and re-init builders share the S2-35-03 marker rule."""
    stateful = make_cache_entry()
    db._install_projection_marker(
        stateful, {"write_seq": 5}, has_result=True, history=[])
    assert stateful["_write_seq"] == 5
    repaired = make_cache_entry()
    db._install_projection_marker(
        repaired, {"write_seq": "abc"}, has_result=True, history=[])
    assert repaired["_write_seq"] == 0
    retained = make_cache_entry()
    db._install_projection_marker(
        retained, {}, has_result=True, history=[])
    assert "_write_seq" not in retained
    empty = make_cache_entry()
    db._install_projection_marker(
        empty, {}, has_result=False, history=[])
    assert empty["_write_seq"] == 0


def test_schema_44_is_the_latest_ledger_entry(fresh_db):
    assert migrations._MIGRATIONS[-1][0] == 44
    assert migrations._LATEST_VERSION == 44
    with db._ReadConn() as conn:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(cold_chunks)")
        }
    assert {"min_retry_ts", "max_retry_ts", "bounds_version"} <= columns
    assert coldstore.BOUNDS_VERSION == 1


# ── NEW-1: a retention purge reconciles a cache-only state-less adoption ──

PURGE_STEP, PURGE_ROWS, PURGE_KEPT, PURGE_RETRY_EVERY = 60.0, 60, 30, 10


def _purge_fixture(key, now):
    """One folded health period with retries and a cutoff inside it (54 finals)."""
    first = now - (PURGE_ROWS + 30) * PURGE_STEP
    rows = []
    for index in range(PURGE_ROWS):
        retry = 1 if index % PURGE_RETRY_EVERY == 0 else None
        row = h.record(
            first + index * PURGE_STEP, test_type="health",
            available=retry is None, success=retry is None,
            retry_attempt=retry,
            retry_total=3 if retry is not None else None,
            request_id=f"row-{index}")
        row.update(model_key=key, provider="P", id=index + 1)
        rows.append(row)
    store_chunk(key, rows, first, period=PURGE_ROWS * PURGE_STEP,
                test_type="health")
    return first, first + (PURGE_KEPT - 0.5) * PURGE_STEP


def _force_exact_repair(monkeypatch):
    """Make the 60-row adoption exceed the bounded replay row budget."""
    monkeypatch.setattr(
        db, "_cold_uptime_row_budget", lambda window: 5, raising=False)


def _assert_boot_start(key, expected_start, expected_total):
    st.model_registry.append({"id": key})
    try:
        db.reconcile_model_state()
    finally:
        st.model_registry[:] = [
            row for row in st.model_registry if row.get("id") != key]
    boot = db.get_all_model_states()[key]
    assert boot["first_ts_epoch"] == expected_start, (
        "a served boot re-derived a different start", boot["first_ts_epoch"],
        expected_start)
    assert boot["total_tests"] == expected_total


def test_a_purge_after_the_repair_reconciles_the_state_less_entry(
        fresh_db, monkeypatch):
    """The completed exact repair does not exempt the entry from the purge."""
    key = "R35::purge-after-repair"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    entry = new_entry(key)
    expected_start = first + PURGE_KEPT * PURGE_STEP

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None, "the fixture did not schedule the repair"
        await task
        assert entry["_adoption_repair_pending"] is False
        assert entry["total_tests"] == 54, entry["total_tests"]
        deleted = await asyncio.to_thread(db.delete_old_results, cutoff, db.cache_stamp())
        exact = await asyncio.to_thread(db._exact_adoption_repair, key)
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert entry["first_ts_epoch"] == exact["first_ts_epoch"], (
            "the purge left the cache start at the pre-purge adoption value",
            entry["first_ts_epoch"], exact["first_ts_epoch"])
        assert entry["first_ts_epoch"] == expected_start
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"]), (
            "the purge left deleted measurements in the served history")
        assert len(entry["recent_history"]) == PURGE_KEPT
        assert entry["total_tests"] == 54, (
            "the purge shrank the adoption's lifetime counters")
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="next"), True, st.model_cache)
        return exact

    try:
        exact = asyncio.run(main())
    finally:
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == exact["first_ts_epoch"], (
        "the first durable write kept the pre-purge start",
        durable["first_ts_epoch"], exact["first_ts_epoch"])
    assert durable["total_tests"] == 55, durable["total_tests"]
    _assert_boot_start(key, expected_start, 55)


def test_a_purge_during_a_pending_repair_reconciles_the_start(
        fresh_db, monkeypatch):
    """The repair is retried and gated; the purge owns the start meanwhile."""
    key = "R35::purge-pending-repair"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    entry = new_entry(key)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    started = threading.Event()
    release = threading.Event()
    real_repair = db._exact_adoption_repair

    def gated_repair(model_key):
        started.set()
        assert release.wait(20), "the probe did not release the repair"
        return real_repair(model_key)

    monkeypatch.setattr(db, "_exact_adoption_repair", gated_repair)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        assert await asyncio.to_thread(started.wait, 20)
        deleted = await asyncio.to_thread(db.delete_old_results, cutoff, db.cache_stamp())
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert entry["first_ts_epoch"] == expected_start, (
            "the purge did not repair the start while the repair was pending",
            entry["first_ts_epoch"], expected_start)
        release.set()
        await task
        fresh = await asyncio.to_thread(db._exact_adoption_repair, key)
        assert entry["_adoption_repair_pending"] is False
        assert entry.get("_adoption_repair_failed") is None
        assert entry["first_ts_epoch"] == fresh["first_ts_epoch"]
        assert entry["total_tests"] == fresh["total_tests"], (
            "the retried repair did not install the exact survivor rescan",
            entry["total_tests"], fresh["total_tests"])
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="next"), True, st.model_cache)
        return fresh

    try:
        fresh = asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == fresh["first_ts_epoch"]
    assert durable["total_tests"] == fresh["total_tests"] + 1
    _assert_boot_start(key, expected_start, fresh["total_tests"] + 1)


def test_a_purge_while_a_write_is_in_flight_keeps_the_settle_exact(
        fresh_db, monkeypatch):
    """A staged first write persists the repaired start once it commits."""
    key = "R35::purge-in-flight"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    entry = new_entry(key)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    monkeypatch.setattr(db, "_ADOPTION_REPAIR_SETTLE_ATTEMPTS", 3, raising=False)
    started = threading.Event()
    release_scan = threading.Event()
    real_repair = db._exact_adoption_repair

    def gated_repair(model_key):
        started.set()
        assert release_scan.wait(20), "the probe did not release the scan"
        return real_repair(model_key)

    write_blocked = asyncio.Event()
    release_write = asyncio.Event()
    real_run_write = db.run_write

    async def gated_write(fn, *args, **kwargs):
        write_blocked.set()
        await release_write.wait()
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "_exact_adoption_repair", gated_repair)
    monkeypatch.setattr(db, "run_write", gated_write)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert await asyncio.to_thread(started.wait, 20)
        write = asyncio.create_task(db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="inflight"),
            True, st.model_cache))
        await write_blocked.wait()
        release_scan.set()
        await task
        assert entry["_adoption_repair_pending"] is True
        failed = entry.get("_adoption_repair_failed") or {}
        assert failed.get("reason") == "write in flight", failed
        deleted = await asyncio.to_thread(db.delete_old_results, cutoff, db.cache_stamp())
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert entry["first_ts_epoch"] == expected_start
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"])
        release_write.set()
        await write
        resumed = db._adoption_repairs.get(key)
        if resumed is not None:
            await resumed
        fresh = await asyncio.to_thread(real_repair, key)
        assert entry["_adoption_repair_pending"] is False
        assert entry.get("_adoption_repair_failed") is None
        assert entry["total_tests"] == fresh["total_tests"], (
            "the resumed repair did not settle to the exact rollup",
            entry["total_tests"], fresh["total_tests"])
        await db.record_result_async(
            key, h.record(now + 20, test_type="health", request_id="after"),
            True, st.model_cache)
        return fresh

    try:
        fresh = asyncio.run(main())
    finally:
        release_scan.set()
        release_write.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == fresh["first_ts_epoch"], (
        "the in-flight first write persisted the pre-purge start",
        durable["first_ts_epoch"], fresh["first_ts_epoch"])
    assert durable["total_tests"] == fresh["total_tests"] + 1
    _assert_boot_start(key, expected_start, fresh["total_tests"] + 1)


def test_a_first_write_that_commits_during_the_sync_keeps_the_start(
        fresh_db, monkeypatch):
    """A gap INSERT is repaired by the purge sync's own sequence CAS."""
    key = "R35::purge-sync-gap"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    entry = new_entry(key)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    reached = threading.Event()
    release = threading.Event()
    real_sync = db._sync_after_retention

    def gated_sync(*args, **kwargs):
        reached.set()
        assert release.wait(20), "the probe did not release the sync"
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(db, "_sync_after_retention", gated_sync)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        await task
        purge = asyncio.create_task(asyncio.to_thread(db.delete_old_results, cutoff, db.cache_stamp()))
        assert await asyncio.to_thread(reached.wait, 20)
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="gap"),
            True, st.model_cache)
        release.set()
        return await purge

    try:
        deleted = asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    assert deleted == PURGE_ROWS - PURGE_KEPT
    exact = db._exact_adoption_repair(key)
    durable = db.get_all_model_states()[key]
    assert entry["first_ts_epoch"] == exact["first_ts_epoch"]
    assert durable["first_ts_epoch"] == exact["first_ts_epoch"], (
        "the gap-inserted first row kept the adoption's pre-purge start",
        durable["first_ts_epoch"], exact["first_ts_epoch"])
    assert durable["total_tests"] == 55
    _assert_boot_start(key, expected_start, 55)


def test_a_state_row_keeps_the_durable_purge_projection(
        fresh_db, monkeypatch):
    """Control: a model with a ``model_state`` row keeps today's behavior."""
    key = "R35::purge-state-row"
    configure_adoption(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": first,
        "total_tests": 54, "total_success": 54,
    })
    db.commit()
    entry = new_entry(key)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        deleted = await asyncio.to_thread(db.delete_old_results, cutoff, db.cache_stamp())
        exact = await asyncio.to_thread(db._exact_adoption_repair, key)
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert entry["first_ts_epoch"] == exact["first_ts_epoch"] == (
            expected_start)
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"])
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="next"), True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == expected_start
    assert durable["total_tests"] == 55
    with db._ReadConn() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) FROM model_state WHERE model_key = ?",
            (key,)).fetchone()[0]
    assert rows == 1, "the purge fabricated a second state row"
    _assert_boot_start(key, expected_start, 55)


# ── NEW-2: a purge reconciles an adoption after its queue-time stamp ──────


def test_an_adoption_after_the_cache_stamp_is_reconciled(
        fresh_db, monkeypatch):
    """The purge's execution-time snapshot owns a late cache-only adoption."""
    key = "R35::purge-after-stamp"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    entry = new_entry(key)
    stamp = db.cache_stamp()      # the scheduler, before the adoption lands
    assert stamp[key] == (None, None), stamp[key]

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None, "the fixture did not schedule the repair"
        await task
        assert entry["first_ts_epoch"] == first
        totals = (entry["total_tests"], entry["total_success"])
        deleted = await asyncio.to_thread(
            db.delete_old_results, cutoff, stamp)
        exact = await asyncio.to_thread(db._exact_adoption_repair, key)
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert key not in db.get_all_model_states(), (
            "the purge fabricated a model_state row")
        assert entry["first_ts_epoch"] == exact["first_ts_epoch"] == (
            expected_start), (
            "the queued purge kept the late adoption's pre-purge start",
            entry["first_ts_epoch"], exact["first_ts_epoch"])
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"]), (
            "the queued purge left deleted measurements in the history")
        assert len(entry["recent_history"]) == PURGE_KEPT
        assert (entry["total_tests"], entry["total_success"]) == totals, (
            "the purge changed the adoption's lifetime counters")
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="next"),
            True, st.model_cache)
        return exact, totals

    try:
        exact, totals = asyncio.run(main())
    finally:
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == exact["first_ts_epoch"] == (
        expected_start), (
        "the first durable write kept the late adoption's pre-purge start",
        durable["first_ts_epoch"], exact["first_ts_epoch"])
    assert durable["total_tests"] == totals[0] + 1
    _assert_boot_start(key, expected_start, totals[0] + 1)


def test_an_adoption_after_the_purge_commit_stays_post_purge(
        fresh_db, monkeypatch):
    """An adoption that reads post-purge rows must not be repaired again."""
    key = "R35::purge-before-adoption"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    reached = threading.Event()
    release = threading.Event()
    real_sync = db._sync_after_retention

    def gated_sync(*args, **kwargs):
        reached.set()
        assert release.wait(20), "the probe did not release the purge sync"
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(db, "_sync_after_retention", gated_sync)
    stamp = db.cache_stamp()
    assert key not in stamp

    async def main():
        purge = asyncio.create_task(asyncio.to_thread(
            db.delete_old_results, cutoff, stamp))
        try:
            assert await asyncio.to_thread(reached.wait, 20)
            entry = new_entry(key)      # the purge transaction committed
            assert await db._seed_entry_from_db(key, entry)
            task = db._adoption_repairs.get(key)
            assert task is not None
            await task
        finally:
            release.set()
        deleted = await purge
        exact = await asyncio.to_thread(db._exact_adoption_repair, key)
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert entry["first_ts_epoch"] == exact["first_ts_epoch"] == (
            expected_start)
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"])
        assert len(entry["recent_history"]) == PURGE_KEPT
        assert entry["total_tests"] == exact["total_tests"]
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="next"),
            True, st.model_cache)
        return exact

    try:
        exact = asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == expected_start
    assert durable["total_tests"] == exact["total_tests"] + 1
    _assert_boot_start(key, expected_start, exact["total_tests"] + 1)


def test_a_late_adoption_with_a_first_write_in_flight_is_reconciled(
        fresh_db, monkeypatch):
    """The staged first write inherits the purge's repaired start."""
    key = "R35::late-purge-in-flight"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    entry = new_entry(key)
    stamp = db.cache_stamp()
    write_blocked = asyncio.Event()
    release_write = asyncio.Event()
    real_run_write = db.run_write

    async def gated_write(fn, *args, **kwargs):
        write_blocked.set()
        await release_write.wait()
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", gated_write)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        await task
        write = asyncio.create_task(db.record_result_async(
            key, h.record(now + 10, test_type="health",
                          request_id="late-inflight"),
            True, st.model_cache))
        await write_blocked.wait()
        deleted = await asyncio.to_thread(
            db.delete_old_results, cutoff, stamp)
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert entry["first_ts_epoch"] == expected_start, (
            "the queued purge did not repair the late adoption while its "
            "first write was in flight", entry["first_ts_epoch"])
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"])
        release_write.set()
        await write

    try:
        asyncio.run(main())
    finally:
        release_write.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == expected_start, (
        "the in-flight first write persisted the pre-purge start",
        durable["first_ts_epoch"])
    assert durable["total_tests"] == 55
    _assert_boot_start(key, expected_start, 55)


def test_a_late_adoption_with_a_first_write_in_the_sync_gap_is_repaired(
        fresh_db, monkeypatch):
    """A gap INSERT inherits the purge's start through its sequence CAS."""
    key = "R35::late-purge-sync-gap"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    entry = new_entry(key)
    stamp = db.cache_stamp()
    reached = threading.Event()
    release = threading.Event()
    real_sync = db._sync_after_retention

    def gated_sync(*args, **kwargs):
        reached.set()
        assert release.wait(20), "the probe did not release the purge sync"
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(db, "_sync_after_retention", gated_sync)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        await task
        purge = asyncio.create_task(asyncio.to_thread(
            db.delete_old_results, cutoff, stamp))
        try:
            assert await asyncio.to_thread(reached.wait, 20)
            await db.record_result_async(
                key, h.record(now + 10, test_type="health",
                              request_id="late-gap"),
                True, st.model_cache)
        finally:
            release.set()
        deleted = await purge
        assert deleted == PURGE_ROWS - PURGE_KEPT

    try:
        asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    exact = db._exact_adoption_repair(key)
    durable = db.get_all_model_states()[key]
    assert entry["first_ts_epoch"] == exact["first_ts_epoch"] == (
        expected_start)
    assert durable["first_ts_epoch"] == expected_start, (
        "the gap-inserted first row kept the pre-purge start",
        durable["first_ts_epoch"])
    assert durable["total_tests"] == 55
    _assert_boot_start(key, expected_start, 55)


# ── A-NEW-3: an adoption inside the open purge transaction ────────────────


@pytest.mark.parametrize("entry_present", [True, False])
def test_an_adoption_inside_the_open_purge_transaction_is_reconciled(
        fresh_db, monkeypatch, entry_present):
    """The post-commit snapshot includes an adoption the transaction missed.

    ``entry_present`` covers both shapes: an empty factory entry already in
    the cache when the purge starts (the old pre-transaction snapshot held
    ``(None, None)``) and an entry created only while the transaction is open
    (absent from every pre-transaction snapshot).
    """
    key = f"R35::purge-inside-transaction-{entry_present}"
    configure_adoption(monkeypatch)
    _force_exact_repair(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    reached = threading.Event()
    release = threading.Event()
    observed = {}
    real_purge_cold = cold_db._purge_cold

    def gated_purge_cold(conn, *args, **kwargs):
        observed["in_transaction"] = db._write_conn.in_transaction
        reached.set()
        assert release.wait(20), "the probe did not release the purge"
        return real_purge_cold(conn, *args, **kwargs)

    monkeypatch.setattr(cold_db, "_purge_cold", gated_purge_cold)
    entry = new_entry(key) if entry_present else None
    stamp = db.cache_stamp()
    if entry_present:
        assert stamp[key] == (None, None), stamp[key]
    else:
        assert key not in stamp

    async def main():
        nonlocal entry
        purge = asyncio.create_task(asyncio.to_thread(
            db.delete_old_results, cutoff, stamp))
        try:
            assert await asyncio.to_thread(reached.wait, 20)
            assert observed["in_transaction"] is True
            if entry is None:
                entry = new_entry(key)
            assert await db._seed_entry_from_db(key, entry)
            task = db._adoption_repairs.get(key)
            assert task is not None
            await task
            assert entry["first_ts_epoch"] == first
            totals = (entry["total_tests"], entry["total_success"])
        finally:
            release.set()
        deleted = await purge
        exact = await asyncio.to_thread(db._exact_adoption_repair, key)
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert key not in db.get_all_model_states(), (
            "the purge fabricated a model_state row")
        assert entry["first_ts_epoch"] == exact["first_ts_epoch"] == (
            expected_start), (
            "the open-transaction adoption kept its pre-purge start",
            entry["first_ts_epoch"], exact["first_ts_epoch"])
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"]), (
            "the purge left deleted measurements in the history")
        assert len(entry["recent_history"]) == PURGE_KEPT
        assert (entry["total_tests"], entry["total_success"]) == totals, (
            "the purge changed the adoption's lifetime counters")
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="next"),
            True, st.model_cache)
        return exact, totals, entry

    try:
        exact, totals, entry = asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == exact["first_ts_epoch"] == (
        expected_start), (
        "the first durable write kept the pre-purge start",
        durable["first_ts_epoch"], exact["first_ts_epoch"])
    assert durable["total_tests"] == totals[0] + 1
    _assert_boot_start(key, expected_start, totals[0] + 1)


# ── A-NEW-4: a durable hot-add inside the open purge transaction ──────────

DURABLE_TOTALS = PURGE_ROWS - len(range(0, PURGE_ROWS, PURGE_RETRY_EVERY))


@pytest.mark.parametrize("entry_present", [True, False])
def test_a_durable_hot_add_inside_the_open_purge_transaction_is_reconciled(
        fresh_db, monkeypatch, entry_present):
    """The durable filter uses the post-commit token for a late hot-add.

    ``entry_present`` is the empty factory entry already in the queue-time
    stamp (``(None, None)``); otherwise the entry is absent until the real
    ``config._publish_added_models`` hot-add creates it inside the open purge
    transaction. The queue-time start is unknown in both shapes, so the
    post-commit token must own the start and sequence repair.
    """
    key = f"R35::durable-purge-inside-transaction-{entry_present}"
    configure_adoption(monkeypatch)
    now = time.time()
    first, cutoff = _purge_fixture(key, now)
    expected_start = first + PURGE_KEPT * PURGE_STEP
    totals = (DURABLE_TOTALS, DURABLE_TOTALS)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": first,
        "total_tests": totals[0], "total_success": totals[1],
        "write_seq": 3,
    })
    db.commit()
    if entry_present:
        st.model_cache[key] = make_cache_entry()
    stamp = db.cache_stamp()
    if entry_present:
        assert stamp[key] == (None, None), stamp[key]
    else:
        assert key not in stamp

    reached = threading.Event()
    release = threading.Event()
    observed = {}
    real_purge_cold = cold_db._purge_cold

    def gated_purge_cold(conn, *args, **kwargs):
        observed["in_transaction"] = db._write_conn.in_transaction
        reached.set()
        assert release.wait(20), "the probe did not release the purge"
        return real_purge_cold(conn, *args, **kwargs)

    monkeypatch.setattr(cold_db, "_purge_cold", gated_purge_cold)

    async def main():
        purge = asyncio.create_task(asyncio.to_thread(
            db.delete_old_results, cutoff, stamp))
        try:
            assert await asyncio.to_thread(reached.wait, 20)
            assert observed["in_transaction"] is True
            await config._publish_added_models([key])
            entry = st.model_cache.get(key)
            assert entry is not None
            assert entry["first_ts_epoch"] == first
            assert entry["_write_seq"] == 3
        finally:
            release.set()
        deleted = await purge
        exact = await asyncio.to_thread(db._exact_adoption_repair, key)
        assert deleted == PURGE_ROWS - PURGE_KEPT
        assert entry["first_ts_epoch"] == exact["first_ts_epoch"] == (
            expected_start), (
            "the durable hot-add kept its pre-purge start",
            entry["first_ts_epoch"], exact["first_ts_epoch"])
        assert all(row["ts_epoch"] >= cutoff
                   for row in entry["recent_history"]), (
            "the purge left deleted measurements in the history")
        assert len(entry["recent_history"]) == PURGE_KEPT
        assert (entry["total_tests"], entry["total_success"]) == totals, (
            "the purge changed the durable lifetime counters")
        durable_after = await asyncio.to_thread(
            lambda: db.get_all_model_states()[key])
        assert entry["uptime_pct"] == durable_after["uptime_pct"] is not None, (
            "the purge recompute did not reach the durable hot-add",
            entry["uptime_pct"], durable_after["uptime_pct"])
        await db.record_result_async(
            key, h.record(now + 10, test_type="health", request_id="next"),
            True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["first_ts_epoch"] == expected_start
    assert (durable["total_tests"], durable["total_success"]) == (
        totals[0] + 1, totals[1] + 1)
    served = build_summary_response()[key]
    assert served["data_start_epoch"] == expected_start, (
        "the served summary kept the pre-purge start",
        served["data_start_epoch"], expected_start)
    _assert_boot_start(key, expected_start, totals[0] + 1)
