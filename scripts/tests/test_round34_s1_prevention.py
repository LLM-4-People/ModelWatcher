"""Round-34 S1 prevention: adoption decode/cache, slots, bounded repair, fold.

Every deterministic case fails on the v1.2.9 tree for the mechanism named in
its docstring and passes once the round-34 S1 fixes land:

* S1-1: a hot-add's benchmark/success point decode streams the chunk exactly
  once on the shared model-read worker under the heavy owner, never fills or
  flushes the decoded cache, and an over-limit decoded list is refused instead
  of evicting the warm cache.
* S1-2 = S8-F3: a hot entry adopts the boot's audit/probe slots and the
  shared pending-retry memo, not only the four original last-result slots.
* S1-3: a state-less 100k-row model adopts under a request bound and an exact,
  memory-bounded streaming repair installs the lifetime counters and uptime;
  removal/re-init cancels the repair and a failure is visible.
* A-R34-S1-1: the any-slot floor skip uses the chunk period end, so a newer
  interrupted retry is not hidden behind an older raw final.
* S1-4: the chart reserve does not claim to price the fold's write-executor
  arena, and the measured legal same-DB fold+chart guard lives in
  ``test_history_budget_rss.py``; this module pins the capacity is unchanged
  and that the production write budget refuses the over-budget text shape.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time

import _cold_helpers as h
import pytest

from backend import cold_db, coldstore, config, config_validation, db, db_probe, routes, scheduler
from backend import state as st
from backend.metrics import make_cache_entry

DAY = 86_400.0
KEY = "P::slotcold"
MiB = 1024 * 1024


# ── fixtures and helpers ───────────────────────────────────────────────────


def _seed_rows(key: str, rows) -> None:
    with db._write_lock, db._write_transaction():
        for row in rows:
            db.insert_result(key, db._normalized_record(row))
    db.commit()


def _store_chunk(key: str, rows, start: float, period: int,
                 test_type: str) -> dict:
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
    chunk = coldstore.encode_rows(
        rows, key, test_type, columns=columns, codec="zlib", level=1)
    chunk["period_start"] = start
    chunk["period_seconds"] = int(period)
    with db._write_lock:
        db._write_conn.execute(coldstore._INSERT_SQL,
                               coldstore._insert_params(chunk))
        db.commit()
    return chunk


def _prefill_cache() -> tuple[int, int]:
    store = coldstore.cache()
    store.clear()
    for index in range(64):
        identity = (coldstore.KIND_TEST_RESULT, f"J::pad{index}",
                    "benchmark", 0.0, 2, b"d" * 8, 1, 500, 20000,
                    0.0, 0.0, 0, 0, None)
        store.put(identity, [{"pad": "x" * 32}], MiB)
    return store.usage()


def _seed_slotcold_fixture() -> dict:
    """One persisted model with recent health rows, a 20k cold chunk, and rows.

    The 20k chunk is the legal 512-byte error / 256-byte request_id shape, so
    its decoded cache charge exceeds the shipped 64 MiB limit.
    """
    now = float(int(time.time() // 300) * 300)
    old = float(int((now - 40 * DAY) // DAY) * DAY)
    _seed_rows(KEY, [
        {**h.record(now - (720 - index) * 220.0, test_type="health"),
         "model_key": KEY}
        for index in range(720)
    ])
    chunk_rows = []
    for index in range(20_000):
        row = h.record(old + index * 4.0, test_type="benchmark")
        row.update(model_key=KEY, provider="P", id=500_000 + index + 1,
                   error="x" * 512, request_id="r" * 256)
        chunk_rows.append(row)
    chunk = _store_chunk(KEY, chunk_rows, old, int(DAY), "benchmark")
    db.upsert_model_state(KEY, {
        "status": "online", "first_ts_epoch": old, "last_result_id": 520_000,
        "total_tests": 20_720, "total_success": 20_720, "write_seq": 520_000,
    })
    db.commit()
    db_probe.insert_audit_result(KEY, {
        "ts_epoch": now - 3600.0, "passed": 5, "total": 6,
        "pass_rate": 83.3, "success": True, "duration_ms": 1200.0,
        "suites": [{"name": "demo"}],
    })
    db_probe.insert_probe_result(KEY, {
        "ts_epoch": now - 1800.0, "provider": "P", "success": True,
        "supports_vision": True, "supports_tools": True,
        "duration_ms": 800.0,
    })
    return {"now": now, "old": old, "chunk": chunk}


def _seed_long_history(chunks: int = 20, rows_per_chunk: int = 5_000) -> int:
    """A state-less health history inside the 24 h uptime window.

    ``chunks * rows_per_chunk`` cold rows are spread over less than a day, so
    the exact repair can prove a non-empty uptime; the lifetime row count far
    exceeds the adoption replay budget. A handful of raw rows interleave with
    and follow the chunks so the streaming repair's raw/cold merge is
    exercised, not only a cold-only scan.
    """
    now = time.time()
    step = 0.8
    first_ts = now - chunks * rows_per_chunk * step
    for chunk_index in range(chunks):
        rows = []
        first = chunk_index * rows_per_chunk
        for offset in range(rows_per_chunk):
            ts = first_ts + (first + offset) * step
            row = h.record(ts, test_type="health")
            row.update(model_key=KEY, provider="P", id=first + offset + 1)
            rows.append(row)
        _store_chunk(KEY, rows, first_ts + first * step,
                     int(rows_per_chunk * step), "health")
    raw_rows = []
    for index in range(10):
        ts = first_ts + (2_500 + index * rows_per_chunk + 0.5) * step
        raw_rows.append({**h.record(ts, test_type="health"),
                         "model_key": KEY, "provider": "P"})
    for index in range(10):
        ts = first_ts + (chunks * rows_per_chunk + index) * step
        raw_rows.append({**h.record(ts, test_type="health"),
                         "model_key": KEY, "provider": "P"})
    _seed_rows(KEY, raw_rows)
    return chunks * rows_per_chunk + len(raw_rows)


def _boot_entry(key: str) -> dict:
    """The replacement/boot projection built from the same durable loaders."""
    return db._rebuilt_cache_entry(key, db._open_database_projection({key}))


def _run_adoption(entry: dict, *, wait_repair: bool = True):
    """Run the adoption on one loop; optionally await its scheduled repair."""
    async def main():
        ok = await db._seed_entry_from_db(KEY, entry)
        task = db._adoption_repairs.get(KEY)
        if wait_repair and task is not None:
            await task
        return ok, task

    try:
        return asyncio.run(main())
    finally:
        asyncio.run(routes.shutdown_model_reads())


@pytest.fixture(autouse=True)
def _clean_state():
    yield
    st.model_cache.pop(KEY, None)
    db.cancel_adoption_repairs()
    coldstore.cache().clear()


# ── S1-1: one streamed decode, shared worker, cache untouched ─────────────


def test_a_hot_adoption_streams_one_decode_on_the_shared_worker(fresh_db):
    config.reload_config()
    _seed_slotcold_fixture()
    entry = make_cache_entry()
    streamed = []
    materialised = []
    heavy = []
    real_iter = coldstore.decode_chunk_iter
    real_decode = coldstore.decode_chunk
    real_heavy = cold_db.heavy_chunk_operation

    def iter_spy(chunk, columns):
        streamed.append((threading.current_thread().name,
                         chunk["model_key"], chunk["test_type"],
                         int(chunk["row_count"])))
        return real_iter(chunk, columns)

    def decode_spy(chunk, columns):
        materialised.append((threading.current_thread().name,
                             chunk["model_key"], chunk["test_type"]))
        return real_decode(chunk, columns)

    @contextlib.contextmanager
    def heavy_spy():
        heavy.append(threading.current_thread().name)
        with real_heavy():
            yield

    cache_before = _prefill_cache()
    coldstore.decode_chunk_iter = iter_spy
    coldstore.decode_chunk = decode_spy
    cold_db.heavy_chunk_operation = heavy_spy
    try:
        ok, task = _run_adoption(entry)
    finally:
        coldstore.decode_chunk_iter = real_iter
        coldstore.decode_chunk = real_decode
        cold_db.heavy_chunk_operation = real_heavy

    assert ok is True
    assert task is None, "a persisted adoption must not schedule a repair"
    # Exactly one streamed decode of the legal 20k chunk, on the one shared
    # model-read worker; the success slot reuses that same pass.
    assert streamed == [("mw-model-read_0", KEY, "benchmark", 20_000)], streamed
    assert materialised == [], materialised
    assert heavy, "the adoption decode did not take the heavy owner"
    assert set(heavy) == {"mw-model-read_0"}, heavy
    assert entry["last_test"]["ts_epoch"] == entry["last_success_test"]["ts_epoch"]
    # A decoded list over the 64 MiB limit must neither be inserted nor evict
    # the warm cache.
    assert coldstore.cache().usage() == cache_before == (64, 64 * MiB)


def test_an_over_limit_decode_never_flushes_the_warm_cache(fresh_db):
    config.reload_config()
    store = coldstore.cache()
    cache_before = _prefill_cache()
    limit = 64 * MiB
    identity = (coldstore.KIND_TEST_RESULT, "J::huge", "benchmark", 0.0, 2,
                b"e" * 8, 1, 20000, 20000, 0.0, 0.0, 0, 0, None)
    store.put(identity, [{"pad": "y" * 32}], limit + 1)
    assert store.get(identity) is None
    assert store.usage() == cache_before


# ── S1-2 = S8-F3: audit/probe/retry slots equal boot ──────────────────────


def test_a_hot_entry_adopts_every_boot_slot_including_audit_probe_retry(fresh_db):
    config.reload_config()
    info = _seed_slotcold_fixture()
    # An unfinished retry is the newest overall row; boot resumes it, so the
    # hot entry must install the same memo.
    _seed_rows(KEY, [{
        **h.record(info["now"] - 60.0, test_type="benchmark",
                   available=False, success=False, retry_attempt=1,
                   retry_total=3),
        "model_key": KEY,
    }])
    boot = _boot_entry(KEY)
    assert boot["_pending_retry"] == {"attempt": 1, "total": 3,
                                      "test_type": "benchmark"}
    assert boot["last_audit_epoch"] is not None
    assert boot["last_probe_epoch"] is not None

    entry = make_cache_entry()
    ok, task = _run_adoption(entry)
    assert ok is True and task is None
    fields = (
        "status", "degraded_source", "degraded_since", "uptime_pct",
        "last_test", "last_benchmark_epoch", "last_success_test",
        "last_success_epoch", "last_health_epoch", "last_health_success",
        "last_health_error", "last_health_ttft_ms", "last_health_request_id",
        "last_health_success_epoch", "last_audit_epoch", "last_audit_result",
        "last_probe_epoch", "last_probe_result", "first_ts_epoch",
        "total_tests", "total_success", "recent_history", "trends",
        "reliability_score", "_write_seq", "_scores_version",
        "_pending_retry",
    )
    mismatched = {field: (boot.get(field), entry.get(field))
                  for field in fields if boot.get(field) != entry.get(field)}
    assert not mismatched, mismatched

    # The scheduler sees the same due answer: an adopted audit/probe slot must
    # not make either test immediately due.
    st.model_cache[KEY] = entry
    probe_hot = scheduler._due_tests(st.TEST_PROBE, [KEY])
    st.model_cache[KEY] = dict(boot)
    probe_boot = scheduler._due_tests(st.TEST_PROBE, [KEY])
    assert probe_hot == probe_boot == []
    st.model_cache[KEY] = entry


# ── A-R34-S1-1: the any-slot period-end bound sees a newer retry ──────────


def test_the_any_slot_and_adoption_serve_a_newer_retry_over_an_older_final(
        fresh_db):
    config.reload_config()
    now = float(int(time.time() // 300) * 300)
    old = float(int((now - 40 * DAY) // DAY) * DAY)
    final = h.record(old + 100.0, test_type="benchmark")
    final.update(model_key=KEY, provider="P", id=1)
    retry = h.record(old + 200.0, test_type="benchmark",
                     available=True, success=True, retry_attempt=1,
                     retry_total=3)
    retry.update(model_key=KEY, provider="P", id=2)
    chunk = _store_chunk(KEY, [final, retry], old, 1_000, "benchmark")
    assert chunk["max_ts"] == old + 100.0
    assert chunk["max_success_ts"] == old + 200.0
    raw = h.record(old + 150.0, test_type="benchmark")
    raw.update(model_key=KEY, provider="P")
    _seed_rows(KEY, [raw])
    db.upsert_model_state(KEY, {
        "status": "online", "first_ts_epoch": old, "last_result_id": 3,
        "total_tests": 2, "total_success": 2, "write_seq": 3,
    })
    db.commit()

    any_row = db.load_all_last_benchmark_results(model_keys={KEY})[KEY]
    last_row = db.load_all_last_results(model_keys={KEY})[KEY]
    success_row = db.load_all_last_successful_benchmarks(
        model_keys={KEY})[KEY]
    # The any-slot is the newest persisted row, including a retry; the
    # success slot still excludes retries by its own definition.
    assert any_row["ts_epoch"] == old + 200.0
    assert any_row["retry_attempt"] == 1
    assert last_row["ts_epoch"] == old + 200.0
    assert success_row["ts_epoch"] == old + 150.0

    entry = make_cache_entry()
    ok, task = _run_adoption(entry)
    assert ok is True and task is None
    assert entry["last_test"]["ts_epoch"] == old + 200.0
    assert entry["last_test"]["retry_attempt"] == 1
    assert entry["last_success_test"]["ts_epoch"] == old + 150.0


# ── S1-3: bounded request path + exact streaming repair ───────────────────


def _assert_bounded_request(request_decodes: int) -> None:
    # The request path may decode the newest and oldest candidate chunks (and
    # a paged history chunk), but it must not walk the whole 20-chunk history.
    assert request_decodes <= 4, request_decodes


def test_a_state_less_100k_history_adopts_bounded_then_repairs_exactly(fresh_db):
    config.reload_config()
    seeded = _seed_long_history()
    entry = make_cache_entry()
    st.model_cache[KEY] = entry
    streamed = []
    replay_budgets = []
    real_iter = coldstore.decode_chunk_iter
    real_replay = db._replay_model_state

    def iter_spy(chunk, columns):
        streamed.append(chunk["model_key"])
        return real_iter(chunk, columns)

    def replay_spy(conn, model_key, tolerant=False, row_budget=None):
        replay_budgets.append(row_budget)
        return real_replay(conn, model_key, tolerant=tolerant,
                           row_budget=row_budget)

    coldstore.decode_chunk_iter = iter_spy
    db._replay_model_state = replay_spy
    try:
        async def main():
            ok = await db._seed_entry_from_db(KEY, entry)
            request_decodes = len(streamed)
            bounded = (entry["total_tests"], entry["total_success"],
                       entry["_adoption_repair_pending"])
            task = db._adoption_repairs.get(KEY)
            assert task is not None, "the bounded projection scheduled no repair"
            await task
            return ok, request_decodes, bounded

        try:
            ok, request_decodes, bounded = asyncio.run(main())
        finally:
            asyncio.run(routes.shutdown_model_reads())
    finally:
        coldstore.decode_chunk_iter = real_iter
        db._replay_model_state = real_replay

    assert ok is True
    assert bounded == (seeded, 20, True), bounded
    _assert_bounded_request(request_decodes)
    # The request path must enter the replay owner and have it refuse on the
    # row budget; an empty list would make the all() below vacuously true.
    assert replay_budgets, "the adoption never attempted the budgeted replay"
    assert all(budget is not None for budget in replay_budgets), replay_budgets
    # The exact repair eventually installs the true lifetime counters and the
    # full-window uptime; the transient undercount is not the final answer.
    assert entry["total_tests"] == seeded
    assert entry["total_success"] == seeded
    assert entry["uptime_pct"] == 100.0
    assert entry["_adoption_repair_pending"] is False
    assert "_adoption_repair_failed" not in entry
    assert entry["status"] == "online"


def test_a_state_less_repair_replaces_the_folded_retry_overcount(
        fresh_db, monkeypatch):
    """The exact repair must shrink a bounded total that counted folded retries."""
    config.reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 2 * DAY)
    monkeypatch.setattr(st.c, "uptime_window", 2 * DAY)
    monkeypatch.setattr(db, "write_batcher", None)
    now = time.time()
    step = 1.0
    first_ts = now - 10_000 * step
    total = retries = 0
    for chunk_index in range(2):
        rows = []
        first = chunk_index * 5_000
        for offset in range(5_000):
            retry = 1 if offset % 10 == 0 else None
            row = h.record(first_ts + (first + offset) * step,
                           test_type="health", retry_attempt=retry,
                           retry_total=3 if retry is not None else None)
            row.update(model_key=KEY, provider="P",
                       id=first + offset + 1)
            rows.append(row)
            retries += int(retry is not None)
        _store_chunk(KEY, rows, first_ts + first * step, 5_000, "health")
        total += len(rows)
    raw = []
    for index in range(5):
        row = h.record(first_ts + (total + index) * step,
                       test_type="health")
        row.update(model_key=KEY, provider="P", id=100_000 + index)
        raw.append(row)
    _seed_rows(KEY, raw)
    entry = make_cache_entry()
    st.model_cache[KEY] = entry

    async def main():
        assert await db._seed_entry_from_db(KEY, entry)
        task = db._adoption_repairs.get(KEY)
        assert task is not None
        bounded = entry["total_tests"]
        await task
        repaired = (entry["total_tests"], entry["total_success"],
                    entry["uptime_pct"])
        await db.record_result_async(
            KEY, {**h.record(now + 10, test_type="health"),
                  "model_key": KEY, "provider": "P"},
            True, st.model_cache)
        return bounded, repaired

    try:
        bounded, repaired = asyncio.run(main())
    finally:
        asyncio.run(routes.shutdown_model_reads())
    exact = total - retries + len(raw)
    state = db.get_all_model_states()[KEY]
    assert bounded == total + len(raw), bounded
    assert repaired == (exact, exact, 100.0), (
        "the repair kept the retry overcount or a bounded uptime")
    assert entry["total_tests"] == exact + 1
    assert entry["total_success"] == exact + 1
    assert entry["_adoption_repair_pending"] is False
    assert "_adoption_repair_failed" not in entry
    assert state["total_tests"] == exact + 1, (
        "the next write persisted the bounded retry overcount")


def test_a_repair_keeps_the_status_and_uptime_of_a_newer_write(
        fresh_db, monkeypatch):
    """The exact counters land, but a result write that raced it owns status."""
    config.reload_config()
    seeded = _seed_long_history(chunks=5, rows_per_chunk=5_000)
    entry = make_cache_entry()
    st.model_cache[KEY] = entry
    started = threading.Event()
    release = threading.Event()
    real_repair = db._exact_adoption_repair

    def gated_repair(model_key):
        started.set()
        assert release.wait(5), "the test did not release the repair"
        return real_repair(model_key)

    monkeypatch.setattr(db, "_exact_adoption_repair", gated_repair)

    async def main():
        assert await db._seed_entry_from_db(KEY, entry)
        task = db._adoption_repairs.get(KEY)
        assert task is not None
        assert await asyncio.to_thread(started.wait, 5)
        # Simulate a committed write that staged while the repair reads: the
        # cache and the durable sequence must move together, or the repair
        # correctly reads it as an in-flight write and waits instead of
        # installing the counters.
        entry["_write_seq"] = 1
        entry["status"] = "error"
        entry["degraded_source"] = "benchmark"
        entry["uptime_pct"] = 42.0
        db.upsert_model_state(KEY, {
            "status": "error",
            "degraded_source": "benchmark",
            "uptime_pct": 42.0,
            "first_ts_epoch": entry.get("first_ts_epoch"),
            "total_tests": entry["total_tests"],
            "total_success": entry["total_success"],
            "write_seq": 1,
        })
        db.commit()
        release.set()
        await task

    try:
        asyncio.run(main())
    finally:
        release.set()
        asyncio.run(routes.shutdown_model_reads())
    assert entry["total_tests"] == seeded
    assert entry["total_success"] == seeded
    assert entry["status"] == "error"
    assert entry["degraded_source"] == "benchmark"
    assert entry["uptime_pct"] == 42.0
    assert entry["_adoption_repair_pending"] is False


def test_an_out_of_order_chunk_repair_uses_the_ordered_bridge(
        fresh_db, monkeypatch):
    """The streaming repair falls back when a payload is not (ts, id)-sorted."""
    config.reload_config()
    now = time.time()
    start = float(int((now - 3600) // 100) * 100)
    rows = []
    for ts, available, row_id in ((start + 30, False, 3),
                                  (start + 10, True, 1),
                                  (start + 20, True, 2)):
        row = h.record(ts, test_type="health")
        row.update(model_key=KEY, provider="P", id=row_id,
                   available=available, success=available)
        rows.append(row)
    _store_chunk(KEY, rows, start, 100, "health")
    calls = []
    real_bridge = db._bridge_model_rollup

    def bridge(conn, model_key):
        calls.append(model_key)
        return real_bridge(conn, model_key)

    monkeypatch.setattr(db, "_bridge_model_rollup", bridge)
    rollup = db._exact_adoption_repair(KEY)
    assert calls == [KEY], "an unordered payload must use the bridge fallback"
    assert rollup["total_tests"] == 3
    assert rollup["total_success"] == 2
    assert rollup["status"] == "error", rollup


def test_removing_a_model_cancels_its_scheduled_repair(fresh_db):
    config.reload_config()
    _seed_long_history(chunks=5, rows_per_chunk=5_000)
    entry = make_cache_entry()

    async def main():
        assert await db._seed_entry_from_db(KEY, entry)
        task = db._adoption_repairs.get(KEY)
        assert task is not None
        bounded_success = entry["total_success"]
        # A config reload pops the cache entry before its repair lands; the
        # task's identity guard must refuse to apply it.
        st.model_cache.pop(KEY, None)
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return task, bounded_success

    try:
        _, bounded_success = asyncio.run(main())
    finally:
        asyncio.run(routes.shutdown_model_reads())
    assert entry["total_success"] == bounded_success
    assert entry["total_success"] < entry["total_tests"]
    assert entry["_adoption_repair_pending"] is True


def test_a_reinitialized_database_cancels_the_repair(fresh_db, monkeypatch):
    config.reload_config()
    _seed_long_history(chunks=5, rows_per_chunk=5_000)
    entry = make_cache_entry()
    st.model_cache[KEY] = entry
    generation = db._generation

    async def main():
        assert await db._seed_entry_from_db(KEY, entry)
        task = db._adoption_repairs.get(KEY)
        assert task is not None
        bounded_success = entry["total_success"]
        monkeypatch.setattr(db, "_generation", generation + 1)
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return task, bounded_success

    try:
        _, bounded_success = asyncio.run(main())
    finally:
        monkeypatch.setattr(db, "_generation", generation)
        asyncio.run(routes.shutdown_model_reads())
    assert entry["total_success"] == bounded_success
    assert entry["total_success"] < entry["total_tests"]
    assert entry["_adoption_repair_pending"] is True


def test_a_failed_repair_is_visible_not_an_empty_success(fresh_db, monkeypatch,
                                                         caplog):
    config.reload_config()
    _seed_long_history(chunks=5, rows_per_chunk=5_000)
    entry = make_cache_entry()
    st.model_cache[KEY] = entry

    def boom(_model_key):
        raise RuntimeError("repair boom")

    monkeypatch.setattr(db, "_exact_adoption_repair", boom)

    async def main():
        assert await db._seed_entry_from_db(KEY, entry)
        task = db._adoption_repairs.get(KEY)
        assert task is not None
        await task

    try:
        asyncio.run(main())
    finally:
        asyncio.run(routes.shutdown_model_reads())
    assert entry["_adoption_repair_pending"] is False
    failure = entry.get("_adoption_repair_failed")
    assert failure is not None, "a failed repair left no visible marker"
    assert failure["reason"] == "error"
    assert failure["error"] == "RuntimeError"
    assert "adoption repair for" in caplog.text


# ── S1-4: the chart reserve does not price the fold ───────────────────────


def test_the_chart_reserve_does_not_claim_to_price_the_fold():
    # The fold's measured arena is a separate owner guarded at runtime, not
    # silently folded into the admission arithmetic. The additive adoption
    # term is a different measured transient and does move the 512 MiB bound
    # from 91 to 55 models.
    assert config_validation._history_reserved_mib(64) == (
        config_validation._HISTORY_BASELINE_MIB
        + config_validation._HISTORY_MAX_CHART_MIB
        + config_validation._HISTORY_MAX_ADOPT_MIB + 64)
    assert config_validation._history_worst_model_limit(720, 64, 512) == 55
    assert config_validation._HISTORY_MAX_FOLD_MIB == 71
    assert config_validation._HISTORY_MAX_ADOPT_MIB == 71
    # A second fold term would reserve another 71 MiB; the owner has only the
    # adoption term, even though both measured transients happen to be 71 MiB.
    assert (config_validation._history_reserved_mib(64)
            != config_validation._HISTORY_MAX_FOLD_MIB
            + config_validation._HISTORY_MAX_ADOPT_MIB
            + config_validation._HISTORY_BASELINE_MIB
            + config_validation._HISTORY_MAX_CHART_MIB + 64)


def test_the_write_budget_refuses_the_over_budget_chart_text(fresh_db):
    """The 4x-budget text shape is clipped before it can become a chunk.

    ``normalize_result`` clips ``error``/``request_id`` to 512/256 UTF-8
    bytes; a 4-byte character cannot buy four times the budget. The fold can
    therefore never encode the over-budget worst-text chart from the legal
    write path; the measured legal fold+chart guard is the relevant bound.
    """
    config.reload_config()
    now = time.time()
    row = h.record(now, test_type="benchmark")
    row.update(model_key=KEY, provider="P",
               error="\U0001f600" * 512,
               request_id="\U0001f600" * 255)
    db.insert_result(KEY, db._normalized_record(row))
    db.commit()
    with db._ReadConn() as conn:
        stored = conn.execute(
            "SELECT MAX(length(CAST(error AS BLOB))), "
            "MAX(length(CAST(request_id AS BLOB))) FROM test_results "
            "WHERE model_key = ?", (KEY,)).fetchone()
    assert tuple(stored) == (512, 256)
