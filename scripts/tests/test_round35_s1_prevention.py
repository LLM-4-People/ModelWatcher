"""Round-35 S1 prevention: the exact adoption repair owns the first write.

Every case fails on the v1.2.10 tree for the mechanism in its docstring and
passes once the repair compares the cache sequence with the durable
``model_state.write_seq`` from the rollup's snapshot (S2-35-02 / R35-S1-1),
waits out an in-flight write, and installs the exact rollup without a
monotonic max or a provisional delta.
"""
from __future__ import annotations

import asyncio
import threading
import time

import _cold_helpers as h
import pytest
from _round35_durability_helpers import (
    configure_adoption,
    new_entry,
    seed_folded_history,
    shutdown_reads,
)

from backend import db
from backend import state as st


@pytest.fixture(autouse=True)
def _clean_round35_cache():
    yield
    for key in [key for key in st.model_cache if key.startswith("R35::")]:
        st.model_cache.pop(key, None)
    db.cancel_adoption_repairs()


def _gated_repair(monkeypatch, entry, started, release, observed):
    real_repair = db._exact_adoption_repair

    def gated(model_key):
        observed["seq_at_read"] = entry.get("_write_seq")
        started.set()
        assert release.wait(10), "the test did not release the repair"
        return real_repair(model_key)

    monkeypatch.setattr(db, "_exact_adoption_repair", gated)


# ── 1. a racing write with folded retries ─────────────────────────────────


def test_a_gated_race_with_folded_retries_keeps_the_exact_counters(
        fresh_db, monkeypatch):
    key = "R35::gated"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    started = threading.Event()
    release = threading.Event()
    observed = {}
    _gated_repair(monkeypatch, entry, started, release, observed)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        assert await asyncio.to_thread(started.wait, 10)
        await db.record_result_async(
            key, {**h.record(now + 10, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache)
        release.set()
        await task
        assert entry["_adoption_repair_pending"] is False
        await db.record_result_async(
            key, {**h.record(now + 20, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    db.reconcile_model_state()
    boot = db.get_all_model_states()[key]
    expected = fixture["exact"] + 2
    assert observed["seq_at_read"] == 0
    assert entry["total_tests"] == expected, (
        "the cache kept the folded-retry overcount after the repair")
    assert entry["total_success"] == expected
    assert durable["total_tests"] == expected
    assert boot["total_tests"] == expected


@pytest.mark.parametrize("trial", [1, 2, 3])
def test_a_natural_race_with_folded_retries_is_exact(
        fresh_db, monkeypatch, trial):
    """The normal first-write ordering, without test-only gating."""
    key = f"R35::natural{trial}"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        await db.record_result_async(
            key, {**h.record(now + 10, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache)
        if task is not None:
            await task
        await db.record_result_async(
            key, {**h.record(now + 20, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    db.reconcile_model_state()
    boot = db.get_all_model_states()[key]
    expected = fixture["exact"] + 2
    assert entry["total_tests"] == expected
    assert entry["total_success"] == expected
    assert durable["total_tests"] == expected
    assert boot["total_tests"] == expected


# ── 2. the first write that triggers the adoption ─────────────────────────


def test_the_normal_first_write_installs_exact_plus_one(
        fresh_db, monkeypatch):
    key = "R35::first-write"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    started = threading.Event()
    release = threading.Event()
    observed = {}
    _gated_repair(monkeypatch, entry, started, release, observed)

    async def main():
        write = asyncio.create_task(db.record_result_async(
            key, {**h.record(now + 10, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache))
        assert await asyncio.to_thread(started.wait, 10)
        for _ in range(500):
            if entry.get("_write_seq", 0) >= 1:
                break
            await asyncio.sleep(0.01)
        assert entry["_write_seq"] == 1
        release.set()
        task = db._adoption_repairs.get(key)
        if task is not None:
            await task
        await write
        assert entry["total_tests"] == fixture["exact"] + 1
        assert entry["_adoption_repair_pending"] is False
        await db.record_result_async(
            key, {**h.record(now + 20, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["total_tests"] == fixture["exact"] + 2, (
        "the next write persisted the bounded overcount instead of exact")


# ── 3. a failed first write leaves the exact projection ───────────────────


def test_a_failed_first_write_leaves_the_exact_projection(
        fresh_db, monkeypatch):
    key = "R35::failed-write"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    monkeypatch.setattr(
        db, "_ADOPTION_REPAIR_SETTLE_ATTEMPTS", 5, raising=False)
    gate = asyncio.Event()
    release = asyncio.Event()
    real_run_write = db.run_write
    real_upsert = db.upsert_model_state

    async def gated_write(fn, *args, **kwargs):
        gate.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return await real_run_write(fn, *args, **kwargs)

    def failing_upsert(*args, **kwargs):
        raise OSError("injected durable state failure")

    monkeypatch.setattr(db, "run_write", gated_write)

    async def main():
        write = asyncio.create_task(db.record_result_async(
            key, {**h.record(now, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache))
        await gate.wait()
        task = db._adoption_repairs.get(key)
        if task is not None:
            await task
        monkeypatch.setattr(db, "upsert_model_state", failing_upsert)
        release.set()
        result = await write
        monkeypatch.setattr(db, "upsert_model_state", real_upsert)
        task = db._adoption_repairs.get(key)
        if task is not None and not task.done():
            await task
        assert result[0] is None, "the injected write did not fail"
        assert entry["total_tests"] == fixture["exact"], (
            f"the failed first write kept {entry['total_tests']} instead of "
            f"the exact {fixture['exact']}")
        assert entry["_adoption_repair_pending"] is False
        await db.record_result_async(
            key, {**h.record(now + 30, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        release.set()
        db.upsert_model_state = real_upsert
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["total_tests"] == fixture["exact"] + 1


# ── 4. retry-only and newer-status writes ─────────────────────────────────


def test_a_retry_only_write_keeps_the_exact_counters(fresh_db, monkeypatch):
    key = "R35::retry-write"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    started = threading.Event()
    release = threading.Event()
    observed = {}
    _gated_repair(monkeypatch, entry, started, release, observed)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        assert await asyncio.to_thread(started.wait, 10)
        await db.record_retry_async(
            key, {**h.record(now + 10, test_type="health",
                             available=False, retry_attempt=1,
                             retry_total=2),
                  "model_key": key, "provider": "P"},
            st.model_cache)
        release.set()
        await task

    try:
        asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    assert entry["total_tests"] == fixture["exact"]
    assert entry["total_success"] == fixture["exact"]
    assert entry["_adoption_repair_pending"] is False


def test_a_newer_error_write_owns_status_and_uptime_but_not_counters(
        fresh_db, monkeypatch):
    key = "R35::new-write"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    started = threading.Event()
    release = threading.Event()
    observed = {}
    _gated_repair(monkeypatch, entry, started, release, observed)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        assert await asyncio.to_thread(started.wait, 10)
        result = await db.record_result_async(
            key, {**h.record(now + 10, test_type="health",
                             available=False, success=False),
                  "model_key": key, "provider": "P"},
            False, st.model_cache)
        release.set()
        await task
        return result

    try:
        returned = asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    assert entry["total_tests"] == fixture["exact"] + 1
    assert entry["total_success"] == fixture["exact"]
    assert entry["status"] == "error"
    assert entry["uptime_pct"] == returned[0]


# ── 5. a successful retry against the smaller S2 fixture ──────────────────


def test_a_failed_write_on_the_small_fixture_never_keeps_a_phantom(
        fresh_db, monkeypatch):
    """The real-repair S2 mini shape: one final + one retry, failed write."""
    key = "R35::small-failed"
    configure_adoption(monkeypatch)
    now = time.time()
    final = h.record(now - 120, request_id="final-1")
    retry = h.record(now - 60, request_id="retry-1",
                     retry_attempt=1, retry_total=2)
    h.seed({key: [final, retry]})
    entry = new_entry(key)
    entry.update({
        "status": "online", "total_tests": 2, "total_success": 2,
        "recent_history": [db._history_record(final),
                           db._history_record(retry)],
        "first_ts_epoch": final["ts_epoch"], "uptime_pct": 100.0,
        "_write_seq": 0,
    })
    monkeypatch.setattr(
        db, "_ADOPTION_REPAIR_SETTLE_ATTEMPTS", 5, raising=False)
    scan_started = threading.Event()
    release_scan = threading.Event()
    write_blocked = asyncio.Event()
    release_upsert = asyncio.Event()
    real_repair = db._exact_adoption_repair
    real_upsert = db.upsert_model_state

    def gated_repair(model_key):
        scan_started.set()
        assert release_scan.wait(10), "the test did not release the scan"
        return real_repair(model_key)

    async def gated_write(fn, *args, **kwargs):
        write_blocked.set()
        await release_upsert.wait()
        return await fn(*args, **kwargs)

    def failing_upsert(*args, **kwargs):
        raise OSError("injected durable state failure")

    monkeypatch.setattr(db, "_exact_adoption_repair", gated_repair)
    monkeypatch.setattr(db, "run_write", gated_write)

    async def main():
        assert db._schedule_adoption_repair(key, entry)
        assert await asyncio.to_thread(scan_started.wait, 10)
        write = asyncio.create_task(db.record_result_async(
            key, h.record(now, request_id="staged-final"), True,
            st.model_cache))
        await write_blocked.wait()
        release_scan.set()
        await asyncio.sleep(0.2)
        monkeypatch.setattr(db, "upsert_model_state", failing_upsert)
        release_upsert.set()
        await write
        task = db._adoption_repairs.get(key)
        if task is not None and not task.done():
            await task
        assert entry["total_tests"] == 1, (
            "the failed write left a phantom or the bounded overlap")
        monkeypatch.setattr(db, "upsert_model_state", real_upsert)
        await db.record_result_async(
            key, h.record(now + 1, request_id="later-final"), True,
            st.model_cache)

    try:
        asyncio.run(main())
    finally:
        release_scan.set()
        release_upsert.set()
        db.upsert_model_state = real_upsert
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    finals = [row["request_id"] for row in db.get_model_history(key, 30)
              if row.get("retry_attempt") is None]
    assert durable["total_tests"] == len(finals) == 2
    assert durable["total_success"] == 2
