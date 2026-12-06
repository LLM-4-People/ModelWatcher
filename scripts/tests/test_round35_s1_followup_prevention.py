"""Round-35 S1 follow-up: settle, resume, purge, batcher, and burst paths.

These are the remaining production owners of the S2-35-02 fix: a purge during
the repair rescans, the write batcher installs at its commit point, a burst is
counted once, and a write that outlives the settle budget leaves a visible
pending repair that the write's own settle point re-arms.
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


def _gated_repair(monkeypatch, entry, started, release):
    real_repair = db._exact_adoption_repair

    def gated(model_key):
        started.set()
        assert release.wait(10), "the test did not release the repair"
        return real_repair(model_key)

    monkeypatch.setattr(db, "_exact_adoption_repair", gated)


def test_a_purge_during_the_repair_rescans_and_installs_the_survivors(
        fresh_db, monkeypatch):
    key = "R35::purge"
    configure_adoption(monkeypatch)
    now = time.time()
    seed_folded_history(key, now)
    entry = new_entry(key)
    started = threading.Event()
    release = threading.Event()
    _gated_repair(monkeypatch, entry, started, release)

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        assert await asyncio.to_thread(started.wait, 10)
        deleted = await asyncio.to_thread(
            db.delete_old_results, now - 4_000.0, db.cache_stamp())
        release.set()
        await task
        return deleted

    try:
        deleted = asyncio.run(main())
    finally:
        release.set()
        shutdown_reads()
    fresh = db._exact_adoption_repair(key)
    assert deleted > 0
    assert entry["_adoption_repair_pending"] is False
    assert entry.get("_adoption_repair_failed") is None, (
        "a legitimate purge was reported as a counter reset")
    assert entry["total_tests"] == fresh["total_tests"]
    assert entry["total_success"] == fresh["total_success"]


def test_the_batcher_flush_settles_the_repair_before_the_next_write(
        fresh_db, monkeypatch):
    key = "R35::batched"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)

    async def main():
        batcher = db.WriteBatcher(flush_interval=0.1, max_buffer=200)
        db.write_batcher = batcher
        batcher.start()
        try:
            assert await db._seed_entry_from_db(key, entry)
            task = db._adoption_repairs.get(key)
            assert task is not None
            await db.record_result_async(
                key, {**h.record(now + 10, test_type="health"),
                      "model_key": key, "provider": "P"},
                True, st.model_cache)
            assert entry["total_tests"] == fixture["bounded"] + 1
            assert await batcher.flush()
            await task
            assert entry["total_tests"] == fixture["exact"] + 1
            assert entry["_adoption_repair_pending"] is False
            await db.record_result_async(
                key, {**h.record(now + 20, test_type="health"),
                      "model_key": key, "provider": "P"},
                True, st.model_cache)
            assert await batcher.flush()
        finally:
            db.write_batcher = None
            await batcher.stop()

    try:
        asyncio.run(main())
    finally:
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert durable["total_tests"] == fixture["exact"] + 2
    assert durable["total_success"] == fixture["exact"] + 2


def test_a_burst_of_final_writes_is_counted_once(fresh_db, monkeypatch):
    key = "R35::burst"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    burst = 20

    async def main():
        assert await db._seed_entry_from_db(key, entry)
        task = db._adoption_repairs.get(key)
        assert task is not None
        writes = [asyncio.create_task(db.record_result_async(
            key, {**h.record(now + 10 + index, test_type="health"),
                  "model_key": key, "provider": "P",
                  "request_id": f"b{index}"},
            True, st.model_cache)) for index in range(burst)]
        await asyncio.gather(*writes)
        await task
        assert entry["total_tests"] == fixture["exact"] + burst
        assert entry["total_success"] == fixture["exact"] + burst
        assert entry["_adoption_repair_pending"] is False
        await db.record_result_async(
            key, {**h.record(now + 100, test_type="health"),
                  "model_key": key, "provider": "P", "request_id": "after"},
            True, st.model_cache)

    try:
        asyncio.run(main())
    finally:
        shutdown_reads()
    durable = db.get_all_model_states()[key]
    assert entry["total_tests"] == fixture["exact"] + burst + 1
    assert durable["total_tests"] == fixture["exact"] + burst + 1
    assert durable["total_success"] == fixture["exact"] + burst + 1


def test_a_write_in_flight_past_the_budget_resumes_on_its_settle(
        fresh_db, monkeypatch):
    key = "R35::in-flight"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    monkeypatch.setattr(
        db, "_ADOPTION_REPAIR_SETTLE_ATTEMPTS", 3, raising=False)
    gate = asyncio.Event()
    release = asyncio.Event()
    real_run_write = db.run_write

    async def gated_write(fn, *args, **kwargs):
        gate.set()
        await release.wait()
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", gated_write)

    async def main():
        write = asyncio.create_task(db.record_result_async(
            key, {**h.record(now + 10, test_type="health"),
                  "model_key": key, "provider": "P"},
            True, st.model_cache))
        await gate.wait()
        task = db._adoption_repairs.get(key)
        if task is not None:
            await task
        assert entry["_adoption_repair_pending"] is True
        failed = entry.get("_adoption_repair_failed") or {}
        assert failed.get("reason") == "write in flight", (
            "an unsettled write left no visible reason")
        release.set()
        await write
        task = db._adoption_repairs.get(key)
        if task is not None and not task.done():
            await task
        assert entry["total_tests"] == fixture["exact"] + 1
        assert entry["_adoption_repair_pending"] is False
        assert "_adoption_repair_failed" not in entry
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
    assert durable["total_tests"] == fixture["exact"] + 2


def test_a_failed_write_that_outlived_the_budget_also_resumes(
        fresh_db, monkeypatch):
    """The settle budget is not a reason to keep a failed write's phantom."""
    key = "R35::in-flight-failed"
    configure_adoption(monkeypatch)
    now = time.time()
    fixture = seed_folded_history(key, now)
    entry = new_entry(key)
    monkeypatch.setattr(
        db, "_ADOPTION_REPAIR_SETTLE_ATTEMPTS", 3, raising=False)
    gate = asyncio.Event()
    release = asyncio.Event()
    real_run_write = db.run_write
    real_upsert = db.upsert_model_state

    async def gated_write(fn, *args, **kwargs):
        gate.set()
        await release.wait()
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
        assert entry["_adoption_repair_pending"] is True
        monkeypatch.setattr(db, "upsert_model_state", failing_upsert)
        release.set()
        await write
        monkeypatch.setattr(db, "upsert_model_state", real_upsert)
        task = db._adoption_repairs.get(key)
        if task is not None and not task.done():
            await task
        assert entry["total_tests"] == fixture["exact"]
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
    assert db.get_all_model_states()[key]["total_tests"] == fixture["exact"] + 1
