"""Database integrity invariants.

Each test locks a defect that was observed in the persistence layer:
transaction boundaries (including audit/probe writes), cancellation-safe
flushes, batcher capacity, one-shot migrations and their postconditions,
lifetime counters, durable degradation state, deterministic "latest row"
selection, connection lifecycle, and index shape.
"""
import asyncio
import logging
import shutil
import sqlite3
import threading
import time

import pytest
from _config_helpers import loaded_config as _loaded_config  # noqa: F401 - pytest fixture
from _registry_fixtures import register_models

from backend import db, migrations, storage
from backend import state as st
from backend.config import reload_config
from backend.metrics import ensure_model, make_cache_entry
from backend.state import model_cache


def _enable_deletion(monkeypatch):
    """Opt this module's mechanism tests into the pre-round-12 deletions.

    They pin the prune/purge transactions themselves; the shipped defaults
    (archive and registry omission keep every row) are covered by
    ``test_retention_policy.py``.
    """
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    monkeypatch.setattr(st.c, "purge_removed_models", True)


def _state_kwargs(status="online", total_tests=1, total_success=1):
    return {
        "status": status,
        "degraded_source": None,
        "uptime_pct": 100.0,
        "total_tests": total_tests,
        "total_success": total_success,
        "first_ts_epoch": 1000.0,
        "reliability_score": None,
        "trends_json": None,
    }


def _record(ts, *, test_type="benchmark", available=True, success=True,
            retry_attempt=None, **extra):
    rec = {
        "test_type": test_type,
        "available": available,
        "success": success,
        "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "ttft_ms": 100.0,
        "tps": 50.0,
    }
    if retry_attempt is not None:
        rec["retry_attempt"] = retry_attempt
        rec["retry_total"] = 1
    rec.update(extra)
    return rec


def _count_rows(path, table="test_results"):
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


# ── Write transaction boundaries ───────────────────────────────────────────


def test_flush_failure_rolls_back_and_retry_inserts_once(fresh_db, monkeypatch):
    """A failed batch must not leave its rows behind for the retry to duplicate."""
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    batcher.add("P::m", _record(1000.0), _state_kwargs())

    real_upsert = db.upsert_model_state
    calls = {"n": 0}

    def flaky_upsert(model_key, state_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated write failure")
        return real_upsert(model_key, state_kwargs)

    monkeypatch.setattr(db, "upsert_model_state", flaky_upsert)

    async def scenario():
        await batcher.flush()
        assert len(batcher._rows) == 1
        assert fresh_db._write_conn.in_transaction is False
        await batcher.flush()
        assert batcher._rows == []

    asyncio.run(scenario())
    assert _count_rows(fresh_db._db_path) == 1


def test_failed_insert_result_leaves_no_open_transaction(fresh_db):
    """A failed statement must roll back, not wait for an unrelated commit()."""
    bad = _record(1000.0, ttft_ms=object())
    with pytest.raises(sqlite3.ProgrammingError):
        fresh_db.insert_result("P::m", bad)
    assert fresh_db._write_conn.in_transaction is False
    assert _count_rows(fresh_db._db_path) == 0


def test_persist_failure_cannot_be_published_by_later_commit(fresh_db, monkeypatch):
    """insert_result + upsert_model_state are one unit: no half-applied row."""
    monkeypatch.setattr(db, "write_batcher", None)

    def boom(model_key, state_kwargs):
        raise RuntimeError("simulated upsert failure")

    monkeypatch.setattr(db, "upsert_model_state", boom)
    ok = asyncio.run(db._persist_record("P::m", _record(1000.0), _state_kwargs()))
    assert ok is False
    fresh_db.commit()  # unrelated later commit must not publish the insert
    assert _count_rows(fresh_db._db_path) == 0


# ── Cancellation-safe writes ───────────────────────────────────────────────


def _blocking_execute(monkeypatch, started, release):
    real_execute = db._execute_write

    def blocking_execute(sql, params=()):
        if "INSERT INTO model_state" in sql:
            started.set()
            assert release.wait(5), "write was never released"
        return real_execute(sql, params)

    monkeypatch.setattr(db, "_execute_write", blocking_execute)


def _slow_execute(monkeypatch, started, sleep_s=0.4, fail=False):
    """Make the model_state upsert occupy *sleep_s* seconds in the executor.

    Runs in the to_thread worker, so the event loop stays free to deliver
    cancellations while the write is genuinely in flight. With fail=True the
    statement raises afterwards, exercising the requeue path.
    """
    real_execute = db._execute_write

    def slow_execute(sql, params=()):
        if "INSERT INTO model_state" in sql:
            started.set()
            time.sleep(sleep_s)
            if fail:
                raise sqlite3.OperationalError("injected write failure")
        return real_execute(sql, params)

    monkeypatch.setattr(db, "_execute_write", slow_execute)


def _wait_started(started):
    async def poll():
        for _ in range(500):
            if started.is_set():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("write thread never started")
    return poll()


def test_flush_cancellation_completes_the_batch(fresh_db, monkeypatch):
    """Cancelling flush mid-write must still persist (or requeue) the batch."""
    monkeypatch.setattr(db, "write_batcher", None)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    batcher.add("P::m", _record(1000.0), _state_kwargs())

    started, release = threading.Event(), threading.Event()
    _blocking_execute(monkeypatch, started, release)

    async def scenario():
        task = asyncio.create_task(batcher.flush())
        await _wait_started(started)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert batcher._rows == []
    assert _count_rows(fresh_db._db_path) == 1


def test_double_cancellation_requeues_a_failed_batch(fresh_db, monkeypatch, caplog):
    """A second cancel during the drain must not abandon the buffered batch.

    Regression: the drain awaited the executor future unshielded, so a second
    CancelledError escaped before flush() could re-queue - the batch was gone
    from memory and absent from disk. main._shutdown cancels pending tasks once
    per drain round, and a write can occupy SQLite's 5 s busy_timeout, so the
    second cancel genuinely lands mid-drain.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    batcher.add("P::m", _record(1000.0), _state_kwargs())

    started = threading.Event()
    _slow_execute(monkeypatch, started, sleep_s=0.4, fail=True)

    async def scenario():
        task = asyncio.create_task(batcher.flush())
        await _wait_started(started)
        task.cancel()                      # ~5 % into the write
        await asyncio.sleep(0.008)         # ~2 % later, still writing
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        asyncio.run(scenario())

    added = 1
    assert len(batcher._rows) + _count_rows(fresh_db._db_path) == added
    assert batcher._consecutive_failures == 1, "failed batch must be re-queued"
    assert any("re-queued for retry" in r.getMessage() for r in caplog.records)


def test_double_cancellation_reports_a_failed_immediate_write(fresh_db, monkeypatch, caplog):
    """The drain must read an already-decided exception without awaiting again."""
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    model_cache.clear()
    entry = make_cache_entry()
    model_cache["P::m"] = entry

    started = threading.Event()
    _slow_execute(monkeypatch, started, sleep_s=0.4, fail=True)

    async def scenario():
        task = asyncio.create_task(
            db.record_result_async("P::m", _record(1000.0), True, model_cache)
        )
        await _wait_started(started)
        task.cancel()
        await asyncio.sleep(0.008)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        asyncio.run(scenario())

    assert _count_rows(fresh_db._db_path) == 0
    assert entry["total_tests"] == 0 and entry["recent_history"] == []
    # The durable outcome is decided and logged before cancellation propagates.
    assert any("draining after cancellation" in r.getMessage() for r in caplog.records)
    assert any("cache rolled back" in r.getMessage() for r in caplog.records)


def test_double_cancellation_successful_write_inserts_once(fresh_db, monkeypatch):
    """Two cancels during a successful write: exactly one durable row, no duplicate."""
    monkeypatch.setattr(db, "write_batcher", None)
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    batcher.add("P::m", _record(1000.0), _state_kwargs())

    started = threading.Event()
    _slow_execute(monkeypatch, started, sleep_s=0.4)

    async def scenario():
        task = asyncio.create_task(batcher.flush())
        await _wait_started(started)
        task.cancel()
        await asyncio.sleep(0.008)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert batcher._rows == []
    assert _count_rows(fresh_db._db_path) == 1


def test_persist_record_cancellation_completes_the_write(fresh_db, monkeypatch):
    """The immediate (non-batched) path must not abandon an in-flight write."""
    monkeypatch.setattr(db, "write_batcher", None)
    started, release = threading.Event(), threading.Event()
    _blocking_execute(monkeypatch, started, release)

    async def scenario():
        task = asyncio.create_task(
            db._persist_record("P::m", _record(1000.0), _state_kwargs())
        )
        await _wait_started(started)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert _count_rows(fresh_db._db_path) == 1


# ── Shutdown interleaving ──────────────────────────────────────────────────


def test_close_waits_for_inflight_write(fresh_db, monkeypatch):
    """close() must not close the connection under a thread that holds the lock."""
    monkeypatch.setattr(db, "write_batcher", None)
    started, release, close_done = threading.Event(), threading.Event(), threading.Event()
    _blocking_execute(monkeypatch, started, release)

    def writer():
        asyncio.run(db._persist_record("P::m", _record(1000.0), _state_kwargs()))

    write_thread = threading.Thread(target=writer)
    write_thread.start()
    assert started.wait(5)

    def closer():
        fresh_db.close()
        close_done.set()

    close_thread = threading.Thread(target=closer)
    close_thread.start()
    assert close_done.wait(0.2) is False, "close() ran while a write held the lock"

    release.set()
    write_thread.join(5)
    close_thread.join(5)
    assert close_done.is_set()
    assert fresh_db._write_conn is None
    assert _count_rows(fresh_db._db_path) == 1


def test_write_after_close_fails_loudly(fresh_db):
    fresh_db.close()
    with pytest.raises(sqlite3.ProgrammingError):
        fresh_db.insert_result("P::m", _record(1000.0))
    with pytest.raises(sqlite3.ProgrammingError):
        fresh_db.upsert_model_state("P::m", _state_kwargs())


# ── Counter semantics ──────────────────────────────────────────────────────


def test_counters_identical_through_runtime_and_recompute(fresh_db, monkeypatch):
    """Final results count, retries do not; success = endpoint reachable."""
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    now = time.time()
    fixture = [
        _record(now - 40, test_type="benchmark", available=True, success=True),
        _record(now - 30, test_type="health", available=True, success=False),
        _record(now - 20, test_type="benchmark", available=False, success=False,
                retry_attempt=0),
        _record(now - 10, test_type="benchmark", available=False, success=False),
    ]

    runtime_key = "Runtime::counters"
    model_cache.pop(runtime_key, None)
    model_cache[runtime_key] = make_cache_entry()

    async def run_runtime():
        await db.record_result_async(
            runtime_key, dict(fixture[0]), True, model_cache
        )
        await db.record_result_async(
            runtime_key, dict(fixture[1]), True, model_cache
        )
        await db.record_retry_async(runtime_key, dict(fixture[2]), model_cache)
        await db.record_result_async(
            runtime_key, dict(fixture[3]), False, model_cache
        )

    asyncio.run(run_runtime())
    runtime_counters = (
        model_cache[runtime_key]["total_tests"],
        model_cache[runtime_key]["total_success"],
    )
    assert runtime_counters == (3, 2)

    recompute_key = "Recompute::counters"
    model_cache.pop(recompute_key, None)
    model_cache[recompute_key] = make_cache_entry()
    # Lifetime counters are owned by the write path. Seed the row as a write
    # would have left it; _recompute_model_state must preserve those values
    # (a prune/retention delete cannot shrink the recorded history) while
    # deriving status and uptime from the surviving rows.
    db.upsert_model_state(recompute_key, _state_kwargs("unknown", *runtime_counters))
    db.commit()
    for rec in fixture:
        db.insert_result(recompute_key, dict(rec))
    db.commit()
    recomputed = db._recompute_model_state(recompute_key, db._write_conn)
    db.commit()
    assert recomputed[:2] == runtime_counters

    db.reconcile_model_state()
    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        rows = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT model_key, total_tests, total_success FROM model_state"
            )
        }
    finally:
        conn.close()
    assert rows[runtime_key] == runtime_counters
    assert rows[recompute_key] == runtime_counters

    model_cache.pop(runtime_key, None)
    model_cache.pop(recompute_key, None)


# ── Reconcile memory shape ─────────────────────────────────────────────────


class _StreamOnlyCursor:
    """Cursor proxy that fails if a full-table result is materialised."""

    def __init__(self, cursor, sql):
        self._cursor = cursor
        self._sql = sql

    def __iter__(self):
        return iter(self._cursor)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        raise AssertionError(f"fetchall() materialised a streaming query: {self._sql}")


class _StreamOnlyConnection:
    # ``_cold_rows()`` treats a connection already inside a transaction as
    # caller-owned; this fake is not, so the bridge takes its own snapshot.
    in_transaction = False

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        return _StreamOnlyCursor(self._conn.execute(sql, params), sql)

    def close(self):
        self._conn.close()


def test_reconcile_streams_rows_without_fetchall(fresh_db, monkeypatch):
    """Reconcile must replay the cursor, not materialise every result row."""
    reload_config()
    now = time.time()
    key = "Replay::ties"
    register_models(key)
    rows = [
        _record(now - 50, available=True, success=True),
        _record(now - 40, test_type="health", available=False, success=False),
        _record(now - 30, available=False, success=False, retry_attempt=0),
        # Equal timestamps: id order decides, matching the previous replay.
        _record(now - 20, available=False, success=False),
        _record(now - 20, available=True, success=False),
        _record(now - 10, available=True, success=True),
    ]
    # No state row: reconcile must create one for a model that has results.
    for rec in rows:
        db.insert_result(key, dict(rec))
    db.commit()

    db_rows = sqlite3.connect(str(fresh_db._db_path))
    db_rows.row_factory = sqlite3.Row
    try:
        replay = db_rows.execute(
            "SELECT test_type, available, degraded, retry_attempt FROM test_results "
            "WHERE model_key = ? ORDER BY ts_epoch ASC, id ASC", (key,)
        ).fetchall()
    finally:
        db_rows.close()

    # No state row yet: reconcile must create it and derive the counters from
    # the replayed rows (the only case where it owns the counter definition).
    expected_status, expected_source = "unknown", None
    expected_tests = expected_success = 0
    for row in replay:
        expected_status, expected_source = db._derive_status_from_result(
            expected_source, row["test_type"],
            bool(row["available"]), bool(row["degraded"]), row["retry_attempt"],
        )
        inc_tests, inc_success = db._counter_increments(
            row["retry_attempt"], bool(row["available"])
        )
        expected_tests += inc_tests
        expected_success += inc_success

    stream_conn = _StreamOnlyConnection(sqlite3.connect(str(fresh_db._db_path)))
    stream_conn._conn.row_factory = sqlite3.Row
    monkeypatch.setattr(db, "_read_conn", lambda *a, **k: stream_conn)
    monkeypatch.setattr(db, "_return_read_conn", lambda conn, discard=False, **kwargs: conn.close())
    db.reconcile_model_state()

    assert (expected_status, expected_source) == ("online", None)

    check = sqlite3.connect(str(fresh_db._db_path))
    try:
        state = check.execute(
            "SELECT status, degraded_source, total_tests, total_success "
            "FROM model_state WHERE model_key = ?", (key,)
        ).fetchone()
    finally:
        check.close()
    assert state == (expected_status, expected_source, expected_tests, expected_success)
    assert (expected_tests, expected_success) == (5, 3)


# ── Startup bulk-load selection ────────────────────────────────────────────


def test_successful_benchmarks_require_success(fresh_db):
    """A newer reachable-but-failed benchmark must not replace the last success."""
    db.insert_result("P::m", _record(1000.0, available=True, success=True,
                                     request_id="older-success"))
    db.insert_result("P::m", _record(2000.0, available=True, success=False,
                                     request_id="newer-failure"))
    db.commit()
    latest = db.load_all_last_successful_benchmarks()["P::m"]
    assert latest["request_id"] == "older-success"


@pytest.mark.parametrize("test_type", ["benchmark", "health"])
def test_successful_loaders_select_final_rows_only(fresh_db, monkeypatch, test_type):
    """A retry row must never win the startup success slot.

    Runtime advances ``last_success_test``/``last_success_epoch`` and
    ``last_health_success_epoch`` from final records only (``record_retry_async``
    treats a retry as a diagnostic), but the loaders filtered only
    ``available = 1 AND success = 1``. An available+successful retry newer than
    the final degraded-but-completed success then became ``last_success_test``
    after a restart - a slot the running process could never have set. A model
    whose only success is a retry must not appear at all.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    now = time.time()
    final_ts = now - 200
    retry_ts = now - 100
    seeded = f"Loader::{test_type}-seeded"
    retry_only = f"Loader::{test_type}-retry-only"

    def row(ts, request_id, *, retry=None, degraded=False):
        return _record(ts, test_type=test_type, available=True, success=True,
                       retry_attempt=retry, degraded=degraded,
                       request_id=request_id)

    # (b) a final degraded-but-completed success, then (a) a newer retry success.
    db.insert_result(seeded, row(final_ts, "final", degraded=True))
    db.insert_result(seeded, row(retry_ts, "retry", retry=1))
    # (c) a model whose only success is a retry.
    db.insert_result(retry_only, row(retry_ts, "retry-only", retry=1))
    db.commit()

    loader = (db.load_all_last_successful_benchmarks if test_type == "benchmark"
              else db.load_all_last_successful_health_results)
    loaded = loader()
    assert set(loaded) == {seeded}
    assert loaded[seeded]["request_id"] == "final"
    assert loaded[seeded].get("retry_attempt") is None
    assert loaded[seeded]["ts_epoch"] == pytest.approx(final_ts)

    # The runtime path, same sequence: the final record owns the success slot,
    # the retry never advances it, and a retry-only model has no slot at all.
    model_cache[seeded] = make_cache_entry()
    model_cache[retry_only] = make_cache_entry()
    try:
        asyncio.run(db.record_result_async(
            seeded, row(final_ts, "final", degraded=True), True, model_cache,
        ))
        asyncio.run(db.record_retry_async(
            seeded, row(retry_ts, "retry", retry=1), model_cache,
        ))
        asyncio.run(db.record_retry_async(
            retry_only, row(retry_ts, "retry-only", retry=1), model_cache,
        ))

        entry = model_cache[seeded]
        if test_type == "benchmark":
            assert entry["last_success_test"]["request_id"] == "final"
            assert entry["last_success_epoch"] == pytest.approx(loaded[seeded]["ts_epoch"])
            assert model_cache[retry_only]["last_success_test"] is None
            assert model_cache[retry_only]["last_success_epoch"] is None
        else:
            assert entry["last_health_success_epoch"] == pytest.approx(loaded[seeded]["ts_epoch"])
            assert model_cache[retry_only]["last_health_success_epoch"] is None
    finally:
        model_cache.pop(seeded, None)
        model_cache.pop(retry_only, None)


def test_latest_row_tie_breaks_by_newest_id(fresh_db):
    """Equal timestamps resolve to the row inserted last, deterministically."""
    db.insert_result("P::m", _record(1000.0, available=True, success=True,
                                     request_id="first"))
    db.insert_result("P::m", _record(1000.0, available=True, success=False,
                                     request_id="second"))
    db.commit()
    latest = db.load_all_last_benchmark_results()["P::m"]
    assert latest["request_id"] == "second"


def test_recent_history_is_bounded_and_oldest_first(fresh_db):
    """Per-model cap/time window, oldest-first, without a full-table window sort."""
    reload_config()
    now = time.time()
    for i in range(5):
        db.insert_result("A::m", _record(now - 50 + i * 10, request_id=f"a{i + 1}"))
    for i in range(2):
        db.insert_result("B::m", _record(now - 30 + i * 10, request_id=f"b{i + 1}"))
    db.insert_result(
        "A::old",
        _record(now - db.c.recent_history_seconds - 10, request_id="too-old"),
    )
    db.commit()

    history = db.load_all_recent_history(limit=3)
    assert [r["request_id"] for r in history["A::m"]] == ["a3", "a4", "a5"]
    assert [r["request_id"] for r in history["B::m"]] == ["b1", "b2"]
    assert "A::old" not in history


# ── Migrations: atomicity and one-shot safety ──────────────────────────────


def _fresh_schema_conn(path):
    conn = sqlite3.connect(str(path))
    conn.executescript(db.SCHEMA_SQL)
    return conn


def test_migration_dml_and_version_commit_atomically(tmp_path, monkeypatch):
    conn = _fresh_schema_conn(tmp_path / "atomic.db")

    def boom(c):
        c.execute(
            "INSERT INTO model_info (model_key, provider, model_id) VALUES ('P::m', 'P', 'm')"
        )
        raise RuntimeError("simulated crash between DML and version insert")

    monkeypatch.setattr(migrations, "_MIGRATIONS", [(1, "boom", boom)])
    with pytest.raises(RuntimeError):
        migrations.run_migrations(conn)

    assert conn.execute("SELECT COUNT(*) FROM model_info").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == 0
    assert conn.in_transaction is False

    def succeed(c):
        c.execute(
            "INSERT INTO model_info (model_key, provider, model_id) VALUES ('P::ok', 'P', 'ok')"
        )

    monkeypatch.setattr(migrations, "_MIGRATIONS", [(1, "ok", succeed)])
    migrations.run_migrations(conn)
    assert conn.execute("SELECT COUNT(*) FROM model_info").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE version = 1"
    ).fetchone()[0] == 1
    conn.close()


def test_v14_rerun_preserves_real_zeros(tmp_path):
    """After v14, 0 means "known unsupported"; a re-run must not null it."""
    conn = _fresh_schema_conn(tmp_path / "supports.db")
    migrations.run_migrations(conn)

    # Write legitimate zeros *after* the migration first applied.
    conn.execute(
        "INSERT INTO model_info (model_key, provider, model_id, "
        "supports_vision, supports_tools, supports_cache) "
        "VALUES ('P::m', 'P', 'm', 0, 0, 0)"
    )
    conn.execute("DELETE FROM schema_migrations WHERE version = 14")
    conn.commit()

    migrations.run_migrations(conn)
    row = conn.execute(
        "SELECT supports_vision, supports_tools, supports_cache FROM model_info"
    ).fetchone()
    assert row == (0, 0, 0)
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE version = 14"
    ).fetchone()[0] == 1
    conn.close()


def test_v18_rerun_preserves_real_zeros(tmp_path):
    conn = _fresh_schema_conn(tmp_path / "structured.db")
    migrations.run_migrations(conn)

    conn.execute(
        "INSERT INTO model_info (model_key, provider, model_id, "
        "supports_structured_output) VALUES ('P::m', 'P', 'm', 0)"
    )
    conn.execute("DELETE FROM schema_migrations WHERE version = 18")
    conn.commit()

    migrations.run_migrations(conn)
    assert conn.execute(
        "SELECT supports_structured_output FROM model_info"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE version = 18"
    ).fetchone()[0] == 1
    conn.close()


def test_v27_rerun_preserves_normalized_thinking(tmp_path):
    """'enabled' is TEXT; an unguarded re-run would null it as a legacy value."""
    conn = _fresh_schema_conn(tmp_path / "thinking.db")
    migrations.run_migrations(conn)

    conn.execute(
        "INSERT INTO model_info (model_key, provider, model_id, thinking) "
        "VALUES ('P::m', 'P', 'm', 'enabled')"
    )
    conn.execute("DELETE FROM schema_migrations WHERE version = 27")
    conn.commit()

    migrations.run_migrations(conn)
    assert conn.execute(
        "SELECT thinking FROM model_info"
    ).fetchone()[0] == "enabled"
    assert conn.execute(
        "SELECT COUNT(*) FROM schema_migrations WHERE version = 27"
    ).fetchone()[0] == 1
    conn.close()


# ── Index shape ────────────────────────────────────────────────────────────


def test_provider_index_dropped_and_replay_index_kept(fresh_db):
    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        names = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='test_results'"
            )
        }
    finally:
        conn.close()
    assert "idx_results_provider_ts" not in names
    assert "idx_results_model_ts_asc" in names


def test_replay_order_uses_ascending_index(fresh_db):
    for i in range(100):
        fresh_db.insert_result("P::m", _record(1000.0 + i))
    fresh_db.commit()
    plan = fresh_db._write_conn.execute(
        "EXPLAIN QUERY PLAN SELECT model_key, test_type, available, degraded, retry_attempt "
        "FROM test_results ORDER BY model_key ASC, ts_epoch ASC, id ASC"
    ).fetchall()
    detail = " ".join(row[-1] for row in plan)
    assert "idx_results_model_ts_asc" in detail
    assert "TEMP B-TREE" not in detail.upper()


# ── Transaction failure boundaries (multi-statement writers) ───────────────


class _StatementFailingConnection:
    """Proxy that raises on a chosen statement, after earlier ones executed."""

    def __init__(self, conn, fail_on):
        self._conn = conn
        self._fail_on = fail_on
        self._failed = False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, sql, params=()):
        if not self._failed and self._fail_on(sql):
            self._failed = True
            raise sqlite3.OperationalError("simulated disk I/O error")
        return self._conn.execute(sql, params)


class _CommitFailingConnection:
    """Proxy whose first commit() fails after the rows were executed."""

    def __init__(self, conn, failures=1):
        self._conn = conn
        self._remaining = failures

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def commit(self):
        if self._remaining > 0:
            self._remaining -= 1
            raise sqlite3.OperationalError("simulated disk I/O error")
        return self._conn.commit()


class _PartialExecutemanyConnection:
    """Proxy that applies the first row of executemany(), then fails."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def executemany(self, sql, seq):
        rows = list(seq)
        self._conn.executemany(sql, rows[:1])
        raise sqlite3.OperationalError("simulated disk I/O error")


def _table_count(path, table, where="", params=()):
    sql = f"SELECT COUNT(*) FROM {table}"
    if where:
        sql += f" WHERE {where}"
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def test_failed_commit_rolls_back_and_a_retried_batch_does_not_duplicate(fresh_db, monkeypatch):
    """A commit() failure left the transaction open; flush requeued and duplicated."""
    reload_config()
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    batcher.add("P::m1", _record(1000.0, request_id="m1"), _state_kwargs())
    batcher.add("P::m2", _record(1001.0, request_id="m2"), _state_kwargs())
    monkeypatch.setattr(db, "_write_conn", _CommitFailingConnection(fresh_db._write_conn))

    async def scenario():
        await batcher.flush()
        # An unrelated later commit on the same connection must publish nothing.
        db.upsert_provider("P")
        assert _count_rows(fresh_db._db_path) == 0
        await batcher.flush()

    asyncio.run(scenario())
    assert _count_rows(fresh_db._db_path) == 2
    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        assert [r[0] for r in conn.execute(
            "SELECT request_id FROM test_results ORDER BY request_id"
        )] == ["m1", "m2"]
    finally:
        conn.close()


def test_delete_removed_entries_failure_rolls_back_every_table(fresh_db, monkeypatch):
    """A failing second DELETE used to leave both models deleted for readers."""
    _enable_deletion(monkeypatch)
    db.insert_result("Gone::a", _record(1000.0))
    db.insert_result("Gone::b", _record(1001.0))
    db.upsert_model_state("Gone::a", _state_kwargs())
    db.upsert_model_state("Gone::b", _state_kwargs())
    db.commit()

    monkeypatch.setattr(
        db, "_write_conn",
        _StatementFailingConnection(
            fresh_db._write_conn,
            lambda sql: sql.startswith("DELETE FROM audit_results"),
        ),
    )
    with pytest.raises(sqlite3.OperationalError):
        db.delete_removed_entries(set(), set())

    assert _table_count(fresh_db._db_path, "model_state") == 2
    assert _table_count(fresh_db._db_path, "test_results") == 2


def test_delete_old_results_failure_keeps_retained_rows(fresh_db, monkeypatch):
    """The DELETE ran before the first_ts_epoch UPDATE failed; rollback must undo it."""
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    db.insert_result("P::m", _record(1000.0))
    # The start repair runs only for a model whose stored start the purge could
    # have deleted (below the cutoff): that is the UPDATE this test makes fail.
    db.upsert_model_state("P::m", _state_kwargs())
    db.commit()
    monkeypatch.setattr(
        db, "_write_conn",
        _StatementFailingConnection(
            fresh_db._write_conn,
            lambda sql: sql.startswith("UPDATE model_state"),
        ),
    )
    with pytest.raises(sqlite3.OperationalError):
        db.delete_old_results(2000.0, db.cache_stamp())
    assert _table_count(fresh_db._db_path, "test_results") == 1


def test_reconcile_failure_keeps_previous_status(fresh_db, monkeypatch):
    """Reconcile's bulk reset ran before the per-model update failed."""
    register_models("P::m")
    db.insert_result("P::m", _record(1000.0, available=True, success=True))
    db.upsert_model_state("P::m", _state_kwargs("error", 9, 0))
    db.commit()

    monkeypatch.setattr(
        db, "_write_conn",
        _StatementFailingConnection(
            fresh_db._write_conn,
            lambda sql: sql.startswith("UPDATE model_state SET status = ?"),
        ),
    )
    with pytest.raises(sqlite3.OperationalError):
        db.reconcile_model_state()

    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        assert conn.execute(
            "SELECT status, total_tests FROM model_state WHERE model_key = 'P::m'"
        ).fetchone() == ("error", 9)
    finally:
        conn.close()


def test_set_archived_failure_archives_nothing(fresh_db, monkeypatch):
    """A half-applied executemany must not archive only some requested models."""
    monkeypatch.setattr(db, "_write_conn", _PartialExecutemanyConnection(fresh_db._write_conn))
    with pytest.raises(sqlite3.OperationalError):
        db.set_archived({"A::m", "B::m"}, True, "manual")
    assert db.load_all_archived() == {}


def test_prune_failure_rolls_back_the_archive_flag(fresh_db, monkeypatch):
    """The trailing DELETE and the flag share one transaction."""
    _enable_deletion(monkeypatch)
    db.insert_result("P::m", _record(1000.0, available=True, success=True))
    db.insert_result("P::m", _record(2000.0, available=False, success=False))
    db.upsert_model_state("P::m", _state_kwargs())
    db.commit()

    monkeypatch.setattr(
        db, "_write_conn",
        _StatementFailingConnection(
            fresh_db._write_conn,
            lambda sql: sql.startswith("UPDATE model_state SET total_tests"),
        ),
    )
    with pytest.raises(sqlite3.OperationalError):
        db.prune_trailing_failures_and_set_archived({"P::m"}, "manual")
    assert _table_count(fresh_db._db_path, "test_results") == 2
    assert db.load_all_archived() == {}, "the flag was committed without its prune"


# ── Archive ordering ───────────────────────────────────────────────────────


def test_archive_flushes_buffered_rows_before_pruning(fresh_db, monkeypatch):
    """A result still buffered when the archive decision is made must not survive the prune.

    Regression: the prune reads durable rows only, and
    apply_auto_archive archived+pruned without flushing the write batcher, so a
    failure accepted just before the decision landed after the prune and stayed
    forever (and the cache was never re-synced).
    """
    reload_config()
    from backend import scheduler
    from backend import state as st

    _enable_deletion(monkeypatch)
    key = "P::m"
    st.model_registry.append({"id": key, "provider": "P", "model_id": "m", "name": "m"})
    st._archived_model_keys.pop(key, None)
    st.model_cache[key] = make_cache_entry(status="error", degraded_since=time.time() - 10_000)
    monkeypatch.setattr(st.c, "auto_archive_enabled", True, raising=False)
    monkeypatch.setattr(st.c, "auto_archive_offline_duration", 1, raising=False)

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    monkeypatch.setattr(db, "write_batcher", batcher)

    now = time.time()
    db.insert_result(key, _record(now - 10, available=True, success=True))
    db.commit()
    # Failures accepted before the archive decision but not yet durable.
    batcher.add(key, _record(now, available=False, success=False), _state_kwargs("error"))

    asyncio.run(scheduler.apply_auto_archive())

    assert batcher._rows == [], "the archive path must flush the buffered rows"
    assert key in st._archived_model_keys
    assert _table_count(fresh_db._db_path, "test_results") == 1, \
        "the trailing failure must be pruned after the flush"
    ce = st.model_cache[key]
    assert (ce["total_tests"], ce["total_success"]) == (1, 1)
    assert ce["last_test"]["success"] is True
    assert ce["status"] == "online"


def test_archive_without_prior_success_leaves_history_untouched(fresh_db, monkeypatch):
    """A buffered failure for a never-successful model stays: prune has no cutoff."""
    reload_config()
    from backend import scheduler
    from backend import state as st

    key = "P::never"
    st.model_registry.append({"id": key, "provider": "P", "model_id": "never", "name": "never"})
    st._archived_model_keys.pop(key, None)
    st.model_cache[key] = make_cache_entry(status="error", degraded_since=time.time() - 10_000)
    monkeypatch.setattr(st.c, "auto_archive_enabled", True, raising=False)
    monkeypatch.setattr(st.c, "auto_archive_offline_duration", 1, raising=False)

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    monkeypatch.setattr(db, "write_batcher", batcher)
    batcher.add(key, _record(time.time(), available=False, success=False), _state_kwargs("error"))

    asyncio.run(scheduler.apply_auto_archive())

    assert batcher._rows == []
    assert _table_count(fresh_db._db_path, "test_results") == 1


def test_manual_archive_holds_the_batcher_barrier(fresh_db, monkeypatch):
    """The manual archive path shares the auto-archive sequence.

    Regression: ``apply_db_changes`` called ``set_archived`` + ``prune`` with no
    barrier (auto-archive already flushed), so a failure accepted just before
    the decision landed after the prune and survived it forever.
    """
    import backend.config as config_mod
    from backend import state as st

    reload_config()
    _enable_deletion(monkeypatch)
    key = "Manual::archive"
    now = time.time()
    db.insert_result(key, _record(now - 10))
    db.commit()

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    monkeypatch.setattr(db, "write_batcher", batcher)
    batcher.add(key, _record(now, available=False, success=False), _state_kwargs("error", 2, 1))

    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry(
        status="error",
        total_tests=2,
        total_success=1,
        first_ts_epoch=now - 10,
        recent_history=[
            _record(now - 10),
            _record(now, available=False, success=False),
        ],
    )
    monkeypatch.setattr(config_mod, "model_registry", [
        {"id": key, "provider": "Manual", "model_id": "archive", "name": "archive", "archived": True},
    ])
    monkeypatch.setattr(config_mod, "models_cfg", {"providers": []})
    try:
        asyncio.run(config_mod.apply_db_changes({"added": [], "removed": []}))

        assert batcher.buffered_count() == 0, "the manual archive path must flush first"
        assert db.load_all_archived() == {key: "manual"}
        assert st._archived_model_keys.get(key) == "manual"
        assert _table_count(fresh_db._db_path, "test_results") == 1, \
            "the trailing failure must be pruned after the barrier flush"
        ce = model_cache[key]
        stored = db.get_all_model_states()[key]
        assert ce["status"] == stored["status"] == "online"
        assert ce["total_tests"] == stored["total_tests"] == 2
    finally:
        model_cache.pop(key, None)
        st._archived_model_keys.pop(key, None)


def test_manual_directive_on_archived_model_updates_owner_without_pruning(fresh_db, monkeypatch):
    """An already-archived key only records ``archived_by='manual'``.

    Re-pruning every reload would rescan the same retained rows; the shared
    sequence handles only newly archived keys.
    """
    import backend.config as config_mod
    from backend import state as st

    reload_config()
    key = "Manual::already"
    now = time.time()
    db.insert_result(key, _record(now - 10))
    db.insert_result(key, _record(now, available=False, success=False))
    db.upsert_model_state(key, _state_kwargs("error", 2, 1))
    db.set_archived({key}, True, "auto")
    db.commit()

    pruned = []

    async def _record_archive(keys, source):
        pruned.append(set(keys))
        return set(keys)

    monkeypatch.setattr(db, "archive_models", _record_archive)
    monkeypatch.setattr(config_mod, "model_registry", [
        {"id": key, "provider": "Manual", "model_id": "already", "name": "already", "archived": True},
    ])
    monkeypatch.setattr(config_mod, "models_cfg", {"providers": []})
    try:
        asyncio.run(config_mod.apply_db_changes({"added": [], "removed": []}))

        assert db.load_all_archived() == {key: "manual"}
        assert st._archived_model_keys.get(key) == "manual"
        assert pruned == [], "an already-archived model must not be re-pruned"
        assert _table_count(fresh_db._db_path, "test_results") == 2
    finally:
        st._archived_model_keys.pop(key, None)


def test_failed_archive_persist_leaves_history_and_flag_untouched(fresh_db, monkeypatch):
    """A failed archive must not leave the prune committed on its own.

    Pre-fix the prune and the flag were two transactions. A persist failure (or
    a cancellation delivered between them) deleted the trailing failures, left
    ``archived = 0``, and still logged "nothing archived". One transaction now
    owns both effects, so a forced failure rolls the prune back too and the next
    attempt archives atomically.
    """
    reload_config()
    from backend import state as st

    _enable_deletion(monkeypatch)
    monkeypatch.setattr(st, "_archived_model_keys", {})
    key = "P::archive-atomic"
    now = time.time()
    db.insert_result(key, _record(now - 20))
    db.insert_result(key, _record(now - 10, available=False, success=False))
    db.insert_result(key, _record(now, available=False, success=False))
    db.upsert_model_state(key, _state_kwargs("error", 3, 1))
    db.commit()

    monkeypatch.setattr(db, "write_batcher", None)
    real_set_archived = db._set_archived_locked

    def fail_persist(*_args, **_kwargs):
        raise RuntimeError("simulated archived-state persist failure")

    monkeypatch.setattr(db, "_set_archived_locked", fail_persist)

    assert asyncio.run(db.archive_models({key}, "manual")) == set()
    assert db.load_all_archived() == {}, "the flag must not be left archived alone"
    assert db.is_archiving(key) is False, "a failed archive must release the reservation"
    assert st._archived_model_keys == {}, "memory must not publish an archive that failed"
    assert _table_count(fresh_db._db_path, "test_results") == 3, \
        "the prune committed without its archived flag"

    monkeypatch.setattr(db, "_set_archived_locked", real_set_archived)
    assert asyncio.run(db.archive_models({key}, "manual")) == {key}
    assert db.load_all_archived() == {key: "manual"}
    assert db.is_archiving(key) is False
    assert _table_count(fresh_db._db_path, "test_results") == 1


def test_archive_reservation_blocks_dispatch_until_the_prune_finishes(fresh_db, monkeypatch):
    """The reservation is taken before the barrier flush and the prune.

    Pre-fix the busy check ran before the flush and the archived map was only
    updated at the end, so a model that became due inside the prune window was
    dispatched; its failing result landed after the prune and survived the
    archive forever, while the prune's cache sync then disagreed with the DB.
    """
    from backend import scheduler
    from backend import state as st

    reload_config()
    _enable_deletion(monkeypatch)
    key = "P::reserve"
    now = time.time()
    db.insert_result(key, _record(now - 10))
    db.insert_result(key, _record(now, available=False, success=False))
    db.upsert_model_state(key, _state_kwargs("error", 2, 1))
    db.commit()
    monkeypatch.setattr(db, "write_batcher", None)

    entered, release = threading.Event(), threading.Event()
    real_archive = db.prune_trailing_failures_and_set_archived

    def gated_archive(keys, source):
        entered.set()
        assert release.wait(10), "test release timed out"
        return real_archive(keys, source)

    monkeypatch.setattr(db, "prune_trailing_failures_and_set_archived", gated_archive)
    monkeypatch.setattr(st, "model_registry",
                        [{"id": key, "provider": "P", "model_id": "reserve", "name": "reserve"}])
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(st, "_archived_model_keys", {})
    model_cache[key] = make_cache_entry(
        status="error", total_tests=2, total_success=1,
        first_ts_epoch=now - 10,
        recent_history=[_record(now - 10), _record(now, available=False, success=False)],
    )

    async def scenario():
        task = asyncio.create_task(db.archive_models({key}, "manual"))
        assert await asyncio.to_thread(entered.wait, 10), "archive never reached the prune"
        assert db.is_archiving(key) is True
        # A reservation is not an archive: the projection stays live until the
        # durable flag exists.
        assert key not in st._archived_model_keys
        assert key not in scheduler._iter_undispatched_models()
        assert key not in scheduler._due_tests("health")
        # A due list computed before the reservation is also skipped.
        assert scheduler._dispatch_due([key]) == 0
        assert key not in st.running_health and key not in st.running_tests
        release.set()
        return await task

    try:
        assert asyncio.run(scenario()) == {key}
        assert db.is_archiving(key) is False
        assert db.load_all_archived() == {key: "manual"}
        assert st._archived_model_keys == {key: "manual"}, \
            "the projection must be published with the durable flag, before release"
        assert _table_count(fresh_db._db_path, "test_results") == 1, \
            "no result may land after the prune for a reserved key"
        stored = db.get_all_model_states()[key]
        ce = model_cache[key]
        assert (ce["total_tests"], ce["status"]) == (stored["total_tests"], stored["status"])
    finally:
        release.set()
        model_cache.pop(key, None)


def test_cancelled_archive_drains_the_worker_and_publishes_before_raising(fresh_db, monkeypatch):
    """Cancellation waits for the durable unit and never leaves DB/memory split.

    Pre-fix the prune ran in one ``to_thread`` await and the flag write in a
    second. A cancellation delivered between them deleted history and never
    archived, and released the reservation while the worker kept running. One
    drained call now commits (or rolls back) both effects before the
    reservation is released, and the archived projection is published before
    the ``CancelledError`` propagates (NF-3).
    """
    reload_config()
    from backend import state as st

    _enable_deletion(monkeypatch)
    monkeypatch.setattr(st, "_archived_model_keys", {})
    key = "P::cancel-archive"
    now = time.time()
    db.insert_result(key, _record(now - 20))
    db.insert_result(key, _record(now, available=False, success=False))
    db.upsert_model_state(key, _state_kwargs("error", 2, 1))
    db.commit()
    monkeypatch.setattr(db, "write_batcher", None)

    entered, release = threading.Event(), threading.Event()
    real_archive = db.prune_trailing_failures_and_set_archived

    def gated(keys, source):
        entered.set()
        assert release.wait(10), "test release timed out"
        return real_archive(keys, source)

    monkeypatch.setattr(db, "prune_trailing_failures_and_set_archived", gated)

    async def scenario():
        task = asyncio.create_task(db.archive_models({key}, "manual"))
        assert await asyncio.to_thread(entered.wait, 10), "archive never reached the worker"
        task.cancel()
        await asyncio.sleep(0.05)
        assert db.is_archiving(key) is True, \
            "the reservation was released while the worker was still pending"
        assert st._archived_model_keys.get(key) is None
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(scenario())
        assert db.load_all_archived() == {key: "manual"}, \
            "a drained archive must commit both effects"
        assert st._archived_model_keys == {key: "manual"}, \
            "memory must be published before the cancellation propagates"
        assert _table_count(fresh_db._db_path, "test_results") == 1
        assert db.is_archiving(key) is False
    finally:
        release.set()
        st._archived_model_keys.pop(key, None)
        model_cache.pop(key, None)


def test_cancelled_archive_that_cannot_persist_keeps_the_raced_record(fresh_db, monkeypatch):
    """A result queued behind a cancelled archive survives a failed persist.

    Direct-write path only: the scheduler never dispatches a reserved key, so
    this is the write path a shutdown-drain or an in-flight test could still
    reach. Pre-fix the prune committed alone (5 rows -> 2, archived 0) while
    the reservation had already been released. The single transaction rolls
    back the prune as well, so the queued row and the flag stay truthful.

    The record is issued while the prune is parked, and the one write thread
    is the archive's: it must not complete inside the archive's durable unit.
    That is the positive ordering assertion; the ~10 s wait the old shape
    spent on a permanent deadlock is now a 5 s hang guard the pass never
    depends on.
    """
    reload_config()
    from backend import state as st

    monkeypatch.setattr(st, "_archived_model_keys", {})
    key = "P::cancel-raced"
    now = time.time()
    db.insert_result(key, _record(now - 30))
    db.insert_result(key, _record(now - 10, available=False, success=False))
    db.upsert_model_state(key, _state_kwargs("error", 2, 1))
    db.commit()
    monkeypatch.setattr(db, "write_batcher", None)

    entered, release = threading.Event(), threading.Event()
    real_archive = db.prune_trailing_failures_and_set_archived

    def gated(keys, source):
        entered.set()
        assert release.wait(5), "test release timed out"
        return real_archive(keys, source)

    monkeypatch.setattr(db, "prune_trailing_failures_and_set_archived", gated)

    def fail_persist(*_args, **_kwargs):
        raise RuntimeError("simulated archived-state persist failure")

    monkeypatch.setattr(db, "_set_archived_locked", fail_persist)
    model_cache[key] = make_cache_entry(
        status="error", total_tests=2, total_success=1, first_ts_epoch=now - 30,
    )

    async def scenario():
        task = asyncio.create_task(db.archive_models({key}, "auto"))
        assert await asyncio.to_thread(entered.wait, 5), "archive never reached the worker"
        task.cancel()
        await asyncio.sleep(0.05)
        assert db.is_archiving(key) is True
        # Issued while the archive is cancelled and its prune is still parked.
        # It must not complete: the one write thread is the archive's, so the
        # record cannot join the archive's durable unit.
        record_task = asyncio.create_task(db.record_result_async(
            key, _record(now, available=False, success=False), False, model_cache
        ))
        await asyncio.sleep(0.1)
        assert not record_task.done(), \
            "the record write ran inside the archive's durable unit"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await record_task
        assert _table_count(fresh_db._db_path, "test_results") == 3

    try:
        asyncio.run(scenario())
        assert _table_count(fresh_db._db_path, "test_results") == 3, \
            "the failed transaction deleted the queued row"
        assert db.load_all_archived() == {}
        assert st._archived_model_keys == {}
        assert db.is_archiving(key) is False
    finally:
        release.set()
        model_cache.pop(key, None)


def test_running_test_defers_the_archive_and_survives_the_barrier(fresh_db, monkeypatch):
    """A test in flight when the archive starts is deferred, not pruned under.

    Pre-fix the barrier flush came first and the busy check second: a result
    recorded during the flush for a key already in ``running_*`` was persisted,
    the prune then ran over it, and the archive flag was set anyway (or the
    cache sync raced the buffered write). The reservation subtracts every
    running key synchronously, so that key is deferred before the flush while
    the other candidates still archive normally.
    """
    from backend import state as st

    reload_config()
    _enable_deletion(monkeypatch)
    busy, steady = "P::busy", "P::steady"
    now = time.time()
    for key in (busy, steady):
        db.insert_result(key, _record(now - 120))
        db.insert_result(key, _record(now - 60, available=False, success=False))
        db.upsert_model_state(key, _state_kwargs("error", 2, 1))
    db.commit()

    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=100)
    monkeypatch.setattr(db, "write_batcher", batcher)
    real_flush = db.WriteBatcher._flush_batch.__get__(batcher, db.WriteBatcher)
    entered, release = threading.Event(), threading.Event()

    def gated_flush(batch):
        entered.set()
        assert release.wait(10), "test release timed out"
        return real_flush(batch)

    batcher._flush_batch = gated_flush
    monkeypatch.setattr(st, "running_health", {busy})
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for key in (busy, steady):
        model_cache[key] = make_cache_entry(
            status="error", total_tests=2, total_success=1, first_ts_epoch=now - 120,
            recent_history=[_record(now - 120), _record(now - 60, available=False, success=False)],
        )

    async def scenario():
        # A result the in-flight steady model already recorded, still buffered
        # when the archive starts: the barrier flush has something to deliver.
        await db.record_result_async(
            steady, _record(now - 30, test_type="health", available=False, success=False),
            False, model_cache)
        task = asyncio.create_task(db.archive_models({busy, steady}, "manual"))
        assert await asyncio.to_thread(entered.wait, 10), "barrier flush never entered"
        # The busy test completes during the barrier flush.
        await db.record_result_async(
            busy, _record(now - 30, test_type="health", available=False, success=False),
            False, model_cache)
        st.running_health.discard(busy)
        release.set()
        archived = await task
        await batcher.flush()
        return archived

    try:
        assert asyncio.run(scenario()) == {steady}, "the running key must be deferred"
        assert db.load_all_archived() == {steady: "manual"}
        assert st._archived_model_keys == {steady: "manual"}, \
            "only the archived candidate is published"
        assert db.is_archiving(busy) is False and db.is_archiving(steady) is False
        assert _table_count(fresh_db._db_path, "test_results", "model_key = ?", (busy,)) == 3, \
            "the deferred model keeps every result (it is not archived)"
        assert _table_count(fresh_db._db_path, "test_results", "model_key = ?", (steady,)) == 1, \
            "the archived candidate's trailing failures are pruned"
        stored = db.get_all_model_states()
        for key in (busy, steady):
            ce = model_cache[key]
            assert (ce["total_tests"], ce["status"]) == (
                stored[key]["total_tests"], stored[key]["status"]), key
        assert model_cache[busy]["total_tests"] == 3
    finally:
        release.set()
        for key in (busy, steady):
            model_cache.pop(key, None)


# ── Startup bulk-load shape ────────────────────────────────────────────────


def test_load_all_last_returns_one_newest_row_per_model_without_rn(fresh_db):
    """The ROW_NUMBER window scanned every row; per-model LIMIT 1 must agree."""
    db.insert_result("A::m", _record(1000.0, request_id="a-old"))
    db.insert_result("A::m", _record(2000.0, request_id="a-new"))
    db.insert_result("B::m", _record(3000.0, test_type="health", request_id="b-health"))
    db.insert_result("C::m", _record(4000.0, request_id="c-first"))
    db.insert_result("C::m", _record(4000.0, request_id="c-second"))
    db.commit()

    results = db.load_all_last_results()
    assert set(results) == {"A::m", "B::m", "C::m"}
    assert results["A::m"]["request_id"] == "a-new"
    assert results["B::m"]["request_id"] == "b-health"
    assert results["C::m"]["request_id"] == "c-second"
    assert all("rn" not in row for row in results.values())

    benchmarks = db.load_all_last_benchmark_results()
    assert set(benchmarks) == {"A::m", "C::m"}
    assert benchmarks["C::m"]["request_id"] == "c-second"

    plan = " ".join(
        row[-1] for row in fresh_db._write_conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM test_results "
            "WHERE model_key = ? AND test_type = ? "
            "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
            ("A::m", "benchmark"),
        )
    )
    assert "TEMP B-TREE" not in plan.upper()


def test_recent_history_row_shape_satisfies_every_consumer(fresh_db):
    """recent_history is a projection; every RAM consumer must still find its keys.

    Consumers: calc_uptime_pct (available, retry_attempt, ts_epoch), bench_only
    and compute_trends (test_type, retry_attempt, degraded, tps, ttft_ms,
    stall_count, raw_p99_itl_ms, effective_itl_tail_ratio, chunk_token_ratio,
    consistency_score, speed_score, available, ts_epoch), range_scores, the RAM
    chart bucket path, notifications (success, tps, ttft_ms), and
    _sync_cache_after_prune (success, error, ttft_ms). last_test is loaded in
    full from its own per-model query, so critical_metrics stays out.
    """
    from backend.stats import (
        bench_only,
        cached_card_buckets,
        compute_trends,
        find_critical_metrics,
        range_scores,
    )

    reload_config()
    now = time.time()
    for i in range(8):
        db.insert_result("P::hist", _record(
            now - 80 + i * 10, tps=5.0 if i == 0 else 40.0 + i * 10,
            ttft_ms=321.0, stall_count=20 if i == 0 else 2,
            raw_p99_itl_ms=600.0 if i == 0 else 55.0,
            effective_itl_tail_ratio=2.5, chunk_token_ratio=1.5,
            consistency_score=80.0 + i, speed_score=77.0,
            raw_median_itl_ms=100.0, raw_max_itl_ms=5000.0,
            chunk_token_cv=2.0, burst_arrival_pct=60.0,
            critical_metrics=["tps"], request_id=f"fin{i}",
        ))
    db.insert_result("P::hist", _record(
        now - 10, test_type="health", available=False, success=False,
        request_id="health", error="HTTP 500",
    ))
    db.insert_result("P::hist", _record(
        now - 5, tps=999.0, retry_attempt=0, retry_total=1,
    ))
    db.commit()

    rows = db.load_all_recent_history(limit=50)["P::hist"]
    final = next(r for r in rows if r.get("request_id") == "fin0")
    assert "critical_metrics" not in final
    assert {
        "ts_epoch", "test_type", "available", "success", "degraded",
        "tps", "ttft_ms", "stall_count", "raw_p99_itl_ms",
        "raw_median_itl_ms", "raw_max_itl_ms",
        "effective_itl_tail_ratio", "chunk_token_ratio",
        "chunk_token_cv", "burst_arrival_pct",
        "consistency_score", "speed_score", "request_id",
    } <= set(final)
    assert "tps" in find_critical_metrics(final)

    finals = bench_only(rows)
    assert [r.get("request_id") for r in finals] == [f"fin{i}" for i in range(8)]
    assert compute_trends(finals)["tps"]["direction"] == "improving"
    assert range_scores(finals, reliability_records=finals)["consistency"] == 83.5

    entry = make_cache_entry(recent_history=rows, _scores_version=1)
    buckets = cached_card_buckets(entry)
    assert sum(b["count"] for b in buckets["shared"]) == 8

    health = next(r for r in rows if r.get("request_id") == "health")
    assert health["success"] is False
    assert health["error"] == "HTTP 500"


def test_pruned_last_test_is_reloaded_in_full(fresh_db, monkeypatch):
    """last_test must keep its full field set after the trimmed history prune."""
    reload_config()
    _enable_deletion(monkeypatch)
    now = time.time()
    db.insert_result("P::prune", _record(
        now - 20, available=True, success=True, critical_metrics=["tps"],
        request_id="last-success",
    ))
    db.insert_result("P::prune", _record(now - 10, available=False, success=False))
    db.upsert_model_state("P::prune", _state_kwargs())
    db.commit()

    key = "P::prune"
    model_cache[key] = make_cache_entry(
        recent_history=db.load_all_recent_history(limit=50)[key],
    )
    try:
        db.prune_trailing_failures_and_set_archived({key}, "manual")
        last_test = model_cache[key]["last_test"]
        assert last_test["request_id"] == "last-success"
        assert last_test["critical_metrics"] == ["tps"]
        assert "timestamp" in last_test
    finally:
        model_cache.pop(key, None)


# ── Failed write + cancellation ────────────────────────────────────────────


def test_cancelled_failed_write_rolls_cache_counters_back(fresh_db, monkeypatch):
    """A failed write used to leave cache counters ahead of the durable state."""
    reload_config()
    monkeypatch.setattr(db, "write_batcher", None)

    async def failed_drain(fn, *args):
        return False, True

    monkeypatch.setattr(db, "run_write", failed_drain)
    key = "P::cancel"
    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry()
    model_cache[key]["testing_benchmark"] = True
    try:
        async def scenario():
            with pytest.raises(asyncio.CancelledError):
                await db.record_result_async(
                    key, _record(1000.0), True, model_cache,
                )

        asyncio.run(scenario())
        entry = model_cache[key]
        assert (entry["total_tests"], entry["total_success"]) == (0, 0)
        assert entry["recent_history"] == []
        assert entry["status"] == "unknown"
        # The test is over even though its durable write failed.
        assert entry["testing_benchmark"] is False
        assert _count_rows(fresh_db._db_path) == 0
    finally:
        model_cache.pop(key, None)


def test_failed_write_compensation_preserves_a_concurrent_retention_update(
    fresh_db, monkeypatch
):
    """A failed write must undo only its own keys, not a committed purge.

    Pre-fix a whole-entry restore rewound ``first_ts_epoch`` to a start that
    named a deleted row and moved ``_scores_version`` backwards, so the range
    memos advertised data retention had removed. The staged compare-and-restore
    leaves the purge's start and memo version alone while counters, history and
    the writer sequence still roll back.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    now = time.time()
    key = "P::compensation"
    model_cache.pop(key, None)
    history = [_record(now - 3 * 3600), _record(now - 2 * 3600), _record(now - 60)]
    model_cache[key] = make_cache_entry(
        status="online", total_tests=8, total_success=8,
        first_ts_epoch=now - 20 * 86400, recent_history=list(history),
    )
    with db._write_lock, db._write_transaction():
        for ts in (now - 20 * 86400, now - 10 * 86400):
            db._write_conn.execute(
                db._INSERT_SQL, db._record_to_row(key, _record(ts))
            )
        for record in history:
            db._write_conn.execute(db._INSERT_SQL, db._record_to_row(key, record))
        db._write_conn.execute(
            "INSERT INTO model_state (model_key, status, total_tests, total_success,"
            " first_ts_epoch, archived, write_seq, updated_at)"
            " VALUES (?, 'online', 8, 8, ?, 0, 0, ?)",
            (key, now - 20 * 86400, now),
        )
    db.commit()

    gate = asyncio.Event()

    async def gated_failed_persist(*_args, **_kwargs):
        await gate.wait()
        return False

    monkeypatch.setattr(db, "_persist_record", gated_failed_persist)
    adopted_history = db.load_all_recent_history()[key]

    async def scenario():
        task = asyncio.ensure_future(db.record_result_async(
            key, _record(now, available=False, success=False), False, model_cache,
        ))
        await asyncio.sleep(0.05)
        # Retention commits while the write is awaiting its durable outcome.
        await asyncio.to_thread(db.delete_old_results, now - 15 * 86400, db.cache_stamp())
        purged = {
            "first_ts_epoch": model_cache[key]["first_ts_epoch"],
            "scores_version": model_cache[key]["_scores_version"],
        }
        gate.set()
        await task
        return purged

    try:
        purged = asyncio.run(scenario())
        entry = model_cache[key]
        assert purged["first_ts_epoch"] == pytest.approx(now - 10 * 86400)
        assert purged["scores_version"] >= 1
        assert entry["first_ts_epoch"] == pytest.approx(purged["first_ts_epoch"]), \
            "the rollback reintroduced a start that names no surviving row"
        assert entry["_scores_version"] >= purged["scores_version"], \
            "the rollback moved the memo version backwards"
        assert (entry["total_tests"], entry["total_success"]) == (8, 8)
        assert entry["status"] == "online"
        assert entry["_write_seq"] == 0
        assert entry["recent_history"] == adopted_history, \
            "the appended record survived the rollback"
        assert entry["first_ts_epoch"] == pytest.approx(
            db.get_all_model_states()[key]["first_ts_epoch"]
        )
    finally:
        model_cache.pop(key, None)


def test_close_refuses_reentrancy_and_bounds_a_wedged_writer(fresh_db, monkeypatch):
    """RLock let a lock-holding thread close mid-transaction and hang shutdown."""
    db._write_lock.acquire()
    try:
        with pytest.raises(RuntimeError):
            db.close()
        assert db._write_conn is not None
    finally:
        db._write_lock.release()

    monkeypatch.setattr(db, "_CLOSE_LOCK_TIMEOUT_SECS", 0.05)
    held, release = threading.Event(), threading.Event()

    def holder():
        with db._write_lock:
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    try:
        with pytest.raises(RuntimeError):
            db.close()
    finally:
        release.set()
        thread.join(5)
    assert db._write_conn is not None


# ── first_ts_epoch: a real start, never a minted sentinel ──────────────────


def test_retry_as_first_record_persists_a_real_first_ts(fresh_db, monkeypatch):
    """A brand-new model's first durable write can be a retry.

    It used to store 0 and ``upsert_model_state``'s COALESCE kept it forever;
    0 reads as 1970, so every chart/history range was ineligible after a
    restart. The retry path now owns the start timestamp like any write.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    key = "Fresh::retry-first"
    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry()
    ts = time.time()
    try:
        asyncio.run(db.record_retry_async(
            key, _record(ts, available=False, success=False, retry_attempt=0), model_cache
        ))
        asyncio.run(db.record_result_async(
            key, _record(ts, available=True, success=True), True, model_cache
        ))

        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            stored = conn.execute(
                "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (key,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert stored == pytest.approx(ts)
        assert model_cache[key]["first_ts_epoch"] == pytest.approx(ts)
    finally:
        model_cache.pop(key, None)


def test_recreated_cache_entry_adopts_the_durable_state(fresh_db, monkeypatch):
    """A mid-process re-created entry must not freeze at write_seq 0.

    ``main._startup`` stamps ``_write_seq`` when it builds an entry; an entry
    created later (cache cleanup, reload, fixture) has no marker and adopts its
    durable row on the first write. Restoring only the sequence would let the
    write through but stamp the row with the recreated entry's lifetime counters
    (0 + 1) and status ("unknown"), shrinking the recorded totals and losing the
    outage the transition is measured from. The entry adopts the durable
    projection, and a genuinely new model still starts at 0 and writes normally.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    now = time.time()
    key = "Durability::recreated"
    since = now - 3600
    model_cache.pop(key, None)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT OR REPLACE INTO model_state (model_key, status, degraded_source, "
            "degraded_since, uptime_pct, total_tests, total_success, first_ts_epoch, "
            "archived, write_seq, updated_at) "
            "VALUES (?, 'degraded', 'benchmark', ?, 96.0, 100, 100, ?, 0, 100, ?)",
            (key, since, now - 10 * 86400, now),
        )
    db.commit()
    try:
        persisted = db.get_persisted_state(key)
        assert persisted["write_seq"] == 100
        # Prior measurements inside the uptime/recent-history window. The
        # re-added entry must adopt them, or its first write computes uptime
        # from the single new row and persists 100%.
        for index, available in enumerate((True, True, False, True)):
            db.insert_result(
                key,
                _record(now - 1800 + index * 300, available=available,
                        success=available),
            )
        db.commit()
        model_cache[key] = make_cache_entry()  # re-created: no _write_seq
        # A clean health success cannot clear benchmark-owned degradation, so the
        # seeded previous status is what keeps the model degraded and grounded.
        asyncio.run(db.record_result_async(
            key, _record(now, test_type="health", available=True, success=True),
            True, model_cache,
        ))

        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            stored = conn.execute(
                "SELECT status, degraded_source, degraded_since, total_tests, "
                "total_success, write_seq, first_ts_epoch, uptime_pct "
                "FROM model_state WHERE model_key = ?", (key,),
            ).fetchone()
            rows = conn.execute(
                "SELECT COUNT(*) FROM test_results WHERE model_key = ?", (key,),
            ).fetchone()[0]
        finally:
            conn.close()
        assert rows == 5
        assert model_cache[key]["_write_seq"] == 101
        assert stored[5] == 101, "the state update was rejected by the ordering guard"
        assert stored[0] == model_cache[key]["status"] == "degraded"
        assert stored[1] == "benchmark"
        assert stored[2] == since
        assert (stored[3], stored[4]) == (
            model_cache[key]["total_tests"], model_cache[key]["total_success"],
        ) == (101, 101), "lifetime counters shrank to the recreated entry's count"
        assert stored[6] == pytest.approx(now - 10 * 86400, abs=2)
        # Four of the five in-window checks were reachable (3 prior + the new
        # health success); the adopted history is what makes this the SQL
        # window rate instead of a one-record 100%.
        assert stored[7] == 80.0, "adoption lost the re-added model's prior checks"
        assert len(model_cache[key]["recent_history"]) == 5

        # A restart-equivalent reconcile reads the same window back from SQL.
        model_cache.pop(key, None)
        db.reconcile_model_state()
        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            reconciled = conn.execute(
                "SELECT uptime_pct FROM model_state WHERE model_key = ?", (key,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert reconciled == 80.0, "a restart disagrees with the adopted uptime"

        # A genuinely new model has no durable row: it starts at 0, the read
        # returns nothing, and the first write lands normally.
        fresh = "Durability::brand-new"
        model_cache.pop(fresh, None)
        assert db.get_persisted_state(fresh) is None
        model_cache[fresh] = make_cache_entry()
        asyncio.run(db.record_result_async(
            fresh, _record(now, available=True, success=True), True, model_cache,
        ))
        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            fresh_row = conn.execute(
                "SELECT status, total_tests, total_success, write_seq FROM model_state "
                "WHERE model_key = ?", (fresh,),
            ).fetchone()
        finally:
            conn.close()
        assert fresh_row == ("online", 1, 1, 1)
        assert model_cache[fresh]["_write_seq"] == 1
    finally:
        model_cache.pop(key, None)
        model_cache.pop("Durability::brand-new", None)


def test_unconsumed_startup_snapshot_entry_still_adopts(fresh_db, monkeypatch):
    """A recreated entry adopts its row even when the startup snapshot is unused.

    ``get_all_model_states()`` is not a side channel anymore: the startup
    loader stamps ``_write_seq`` when it BUILDS the entry, and an entry without
    that marker reads its durable row before writing. Pre-fix the global
    snapshot was consumed exactly once, so a model popped and recreated (a
    reload whose orphan purge failed, then re-added) wrote 1/0/"error" over
    500/480/"degraded" and reset the outage start to now.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    now = time.time()
    key = "Durability::unconsumed"
    since = now - 3600
    model_cache.pop(key, None)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT OR REPLACE INTO model_state (model_key, status, degraded_source, "
            "degraded_since, uptime_pct, total_tests, total_success, first_ts_epoch, "
            "archived, write_seq, updated_at) "
            "VALUES (?, 'degraded', 'benchmark', ?, 96.0, 500, 480, ?, 0, 500, ?)",
            (key, since, now - 10 * 86400, now),
        )
    db.commit()

    assert db.get_all_model_states()[key]["write_seq"] == 500
    model_cache.pop(key, None)
    ensure_model(key)
    assert "_write_seq" not in model_cache[key], "the entry must not claim a projection"

    asyncio.run(db.record_result_async(
        key, _record(now, available=False, success=False), False, model_cache,
    ))

    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        stored = conn.execute(
            "SELECT status, degraded_source, degraded_since, total_tests, "
            "total_success, write_seq, first_ts_epoch "
            "FROM model_state WHERE model_key = ?", (key,),
        ).fetchone()
    finally:
        conn.close()
    assert stored[0] == "error"
    assert stored[1] is None
    assert stored[2] == pytest.approx(since), "the outage start was reset to now"
    assert (stored[3], stored[4]) == (501, 480), "lifetime counters were overwritten"
    assert stored[5] == 501
    assert stored[6] == pytest.approx(now - 10 * 86400, abs=2)
    model_cache.pop(key, None)


def test_adoption_read_failure_fails_the_write_and_the_next_write_adopts(
    fresh_db, monkeypatch
):
    """A read that cannot be established must fail the write, not report success.

    Pre-fix the exception was logged and swallowed; the write staged 1/0,
    reported a success tuple, and inserted its result row while the ordering
    guard silently dropped every ``model_state`` update. The durable row froze
    at 500/480 until the cache climbed past it. Now the read is retried once,
    then the write fails before staging: no row and no cache claim; the next
    write adopts 500 and lands 501/481.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    now = time.time()
    key = "Durability::read-failure"
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, "
            "total_tests, total_success, first_ts_epoch, archived, write_seq, updated_at) "
            "VALUES (?, 'degraded', 'benchmark', ?, 500, 480, ?, 0, 500, ?)",
            (key, now - 100, now - 9000, now),
        )
        db._write_conn.execute(db._INSERT_SQL, db._record_to_row(
            key, _record(now - 50, available=True, success=True)))
    db.commit()

    model_cache.pop(key, None)
    ensure_model(key)
    calls = {"n": 0}
    real_read = db._read_adoption_snapshot

    def broken_read(_key):
        calls["n"] += 1
        raise OSError("simulated read failure")

    monkeypatch.setattr(db, "_read_adoption_snapshot", broken_read)
    try:
        out = asyncio.run(db.record_result_async(
            key, _record(now, available=False, success=False), False, model_cache,
        ))
    finally:
        monkeypatch.setattr(db, "_read_adoption_snapshot", real_read)

    assert out == (None, None, None, None), f"write claimed success: {out}"
    assert calls["n"] == 2, "the adoption read was not retried exactly once"
    stored = db.get_all_model_states()[key]
    assert (stored["total_tests"], stored["total_success"], stored["write_seq"]) == (
        500, 480, 500,
    ), "durable state changed without an adopted write"
    assert model_cache[key].get("_write_seq", 0) == 0, \
        "the cache kept a sequence the DB never accepted"
    assert _table_count(fresh_db._db_path, "test_results") == 1, \
        "a rejected result row was still inserted"

    out = asyncio.run(db.record_result_async(
        key, _record(now + 1, available=True, success=True), True, model_cache,
    ))
    assert out is not None
    stored = db.get_all_model_states()[key]
    assert (stored["total_tests"], stored["total_success"], stored["write_seq"]) == (
        501, 481, 501,
    ), "the next write did not adopt the durable 500"
    assert _table_count(fresh_db._db_path, "test_results") == 2
    model_cache.pop(key, None)


def test_legacy_zero_first_ts_is_repaired_and_reloads_ranges(fresh_db):
    """A legacy ``first_ts_epoch = 0`` row converges on the real start.

    The repaired value is a usable epoch: a cache entry built from it (plus the
    reloaded history) has eligible ranges, while the 0 sentinel has none.
    """
    from backend import stats

    reload_config()
    now = time.time()
    key = "Legacy::zero"
    register_models(key)
    for days in (10, 5):
        db.insert_result(key, _record(now - days * 86400))
    db.insert_result(key, _record(now - 3600))
    db.upsert_model_state(key, {**_state_kwargs(), "first_ts_epoch": 0})
    db.commit()

    db.reconcile_model_state()

    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        repaired = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (key,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert repaired == pytest.approx(now - 10 * 86400, abs=2)

    # Reload exactly as _startup does: the persisted start plus the in-window
    # history.
    history = db.load_all_recent_history(limit=50)[key]
    entry = make_cache_entry(
        first_ts_epoch=repaired,
        last_benchmark_epoch=history[-1]["ts_epoch"],
        recent_history=history,
        _scores_version=1,
    )
    assert stats._compute_available_ranges(entry)
    assert stats._compute_history_ranges(entry)

    entry["first_ts_epoch"] = 0
    entry["_scores_version"] = 2  # bypass the per-version memo
    assert stats._compute_available_ranges(entry) == []
    entry["_scores_version"] = 3
    assert stats._compute_history_ranges(entry) == []


# ── Audit/probe writes share the test-result transaction boundary ──────────


def test_audit_and_probe_writes_roll_back_a_failed_commit(fresh_db, monkeypatch):
    """A failed commit must not be published by the next unrelated writer.

    These four functions used raw execute()+commit(), so a failed commit left
    the shared connection's transaction open and the rows were published (or
    discarded) by whatever wrote next.
    """
    from backend import db_probe

    reload_config()
    model_cache.clear()
    db_probe.insert_audit_result("P::m", {"ts_epoch": 1000.0, "suites": []})
    db_probe.insert_probe_result("P::m", {"ts_epoch": 1000.0})

    def audit_count():
        return _table_count(fresh_db._db_path, "audit_results")

    def probe_count():
        return _table_count(fresh_db._db_path, "probe_results")

    cases = [
        ("insert_audit_result", lambda: db_probe.insert_audit_result(
            "P::m", {"ts_epoch": 2000.0, "suites": []}), audit_count, 1),
        ("insert_probe_result", lambda: db_probe.insert_probe_result(
            "P::m", {"ts_epoch": 2000.0}), probe_count, 1),
        ("delete_old_audit_results", lambda: db_probe.delete_old_audit_results(3000.0),
         audit_count, 1),
        ("delete_old_probe_results", lambda: db_probe.delete_old_probe_results(3000.0),
         probe_count, 1),
    ]
    for name, call, count, expected in cases:
        real = fresh_db._write_conn
        monkeypatch.setattr(db, "_write_conn", _CommitFailingConnection(real))
        with pytest.raises(sqlite3.OperationalError):
            call()
        assert real.in_transaction is False, f"{name} left the transaction open"
        # An unrelated later insert + commit must publish nothing from the
        # failed call (the exact case the shared boundary exists for).
        db.insert_result("P::after", _record(3000.0))
        db.commit()
        assert count() == expected, f"{name} rows changed on a later commit"
        monkeypatch.setattr(db, "_write_conn", real)


# ── Push writers share the same transaction boundary ──────────────────────


def test_push_writers_roll_back_a_failed_commit(fresh_db, monkeypatch):
    """A failed commit must not be published by the next unrelated writer.

    These four functions used raw execute()+commit(), so a failed commit left
    the shared connection's transaction open and a later writer published (or
    discarded) the write the caller was told had failed.
    """
    from backend import db_push

    reload_config()
    now = time.time()
    db_push.upsert_push_sub("https://push.example/one", "k", "a", "c_1", {}, now, now)
    db_push.upsert_push_sub("https://push.example/two", "k", "a", "c_1", {}, now, now)
    assert _table_count(fresh_db._db_path, "push_subscriptions") == 2

    cases = [
        ("upsert_push_sub", lambda: db_push.upsert_push_sub(
            "https://push.example/three", "k", "a", "c_2", {}, now, now)),
        ("delete_push_sub", lambda: db_push.delete_push_sub("https://push.example/one")),
        ("delete_push_subs_by_client", lambda: db_push.delete_push_subs_by_client("c_1", "a")),
        ("delete_stale_push_subs", lambda: db_push.delete_stale_push_subs(-1)),
    ]
    for name, call in cases:
        real = fresh_db._write_conn
        monkeypatch.setattr(db, "_write_conn", _CommitFailingConnection(real))
        with pytest.raises(sqlite3.OperationalError):
            call()
        assert real.in_transaction is False, f"{name} left the transaction open"
        # An unrelated later writer commits on the shared connection.
        db.upsert_provider("Unrelated")
        assert _table_count(fresh_db._db_path, "push_subscriptions") == 2, \
            f"{name} rows changed on a later unrelated commit"
        monkeypatch.setattr(db, "_write_conn", real)


# ── Lifetime counters are owned by the write path ──────────────────────────


def test_lifetime_counters_survive_retention_and_reconcile(fresh_db, monkeypatch):
    """Retention purges rows, not the model's recorded history.

    Reconcile used to recompute the counters from surviving rows, so the same
    model reported smaller totals after the first restart following a purge.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    key = "Lifetime::counters"
    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry()
    now = time.time()
    try:
        async def record_all():
            for i in range(6):
                available = i % 2 == 0
                await db.record_result_async(
                    key, _record(now - 600 + i * 100, available=available, success=True),
                    available, model_cache,
                )

        asyncio.run(record_all())
        assert (model_cache[key]["total_tests"], model_cache[key]["total_success"]) == (6, 3)

        assert db.delete_old_results(now - 300, db.cache_stamp()) == 3
        db.reconcile_model_state()

        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            stored = conn.execute(
                "SELECT total_tests, total_success FROM model_state WHERE model_key = ?",
                (key,),
            ).fetchone()
            surviving = conn.execute(
                "SELECT COUNT(*) FROM test_results WHERE model_key = ?", (key,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert surviving == 3
        assert stored == (6, 3)
    finally:
        model_cache.pop(key, None)


def test_restart_after_a_full_purge_keeps_lifetime_counters(fresh_db, monkeypatch):
    """The production failure: every row purged, the totals zeroed on restart.

    Retention deletes rows; ``total_tests``/``total_success`` are lifetime
    values owned by the write path. A startup ``reconcile_model_state`` that
    recounted the survivors (or zeroed a model with no surviving row) left 44
    archived production models at ``total_tests = 0`` with no way to recover
    the totals. This purges EVERY row - not a subset - reopens the database,
    and runs the startup reconcile.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    key = "Lifetime::full-purge"
    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry()
    now = time.time()

    def state_row():
        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            return conn.execute(
                "SELECT total_tests, total_success, status FROM model_state "
                "WHERE model_key = ?",
                (key,),
            ).fetchone()
        finally:
            conn.close()

    try:
        async def record_all():
            for i in range(4):
                available = i != 2
                await db.record_result_async(
                    key, _record(now - 600 + i * 100, available=available, success=True),
                    available, model_cache,
                )

        asyncio.run(record_all())
        assert (model_cache[key]["total_tests"], model_cache[key]["total_success"]) == (4, 3)

        # All four rows, so the durable state is exactly the production shape:
        # a state row whose counters exist and whose results do not.
        assert db.delete_old_results(now + 1, db.cache_stamp()) == 4
        assert _count_rows(fresh_db._db_path) == 0
        # The purge recomputes status from the survivors: no row survives, so
        # the durable projection is "unknown" (the same answer a restart
        # reaches), while the lifetime counters are untouched.
        assert state_row() == (4, 3, "unknown")

        # Restart-equivalent: reopen the file, then run the startup reconcile.
        db.close()
        db.init(fresh_db._db_path)
        assert state_row() == (4, 3, "unknown"), \
            "the counters must be durable, not only in the cache"
        db.reconcile_model_state()

        total, success, status = state_row()
        assert (total, success) == (4, 3), (
            "a restart after retention purged every row changed the lifetime "
            "counters: reconcile must keep total_tests/total_success from "
            "model_state, never recount surviving rows or zero a model with no "
            "surviving result"
        )
        assert status == "unknown", (
            "a model with no surviving result must project as unknown, not as a "
            "phantom error/online state"
        )
    finally:
        model_cache.pop(key, None)


def test_a_zero_result_archived_model_cannot_gain_updated_at_alone(fresh_db, monkeypatch):
    """The impossible production signature: archived, no rows, `updated_at` set.

    ``updated_at`` is stamped only by the result path (``upsert_model_state``),
    which writes the lifetime counter in the same statement. The 44 archived
    production models carried ``total_tests = 0`` *and* a non-NULL
    ``updated_at``: they had been tested, their rows aged out, and a startup
    reconcile then zeroed the totals. Guard: a result write must stamp
    ``updated_at`` and the counter together, and an archive must stamp neither.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    key = "Archive::never-tested"
    model_cache.pop(key, None)

    def state_row():
        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            return conn.execute(
                "SELECT status, archived, total_tests, total_success, updated_at "
                "FROM model_state WHERE model_key = ?",
                (key,),
            ).fetchone()
        finally:
            conn.close()

    try:
        # Archiving a never-tested model creates a state row with no result
        # write, so there is no timestamp and no count to stamp.
        db.set_archived({key}, True, "manual")
        status, archived, total, success, updated_at = state_row()
        assert (status, archived, total, success) == ("unknown", 1, 0, 0)
        assert updated_at is None, (
            "the archive path must not stamp updated_at: that column is the "
            "result write's marker, and stamping it without a counter recreates "
            "the impossible archived signature"
        )

        model_cache[key] = make_cache_entry()
        recorded = asyncio.run(db.record_result_async(
            key, _record(time.time(), available=False, success=False), False, model_cache,
        ))
        assert recorded[0] is not None, "the failing result was not persisted"

        status, archived, total, success, updated_at = state_row()
        message = (
            "a result write must stamp updated_at and the counter together: "
            "total_tests=0 with a non-NULL updated_at is the impossible archived "
            "signature the production models carried"
        )
        assert (total, success) == (1, 0), message
        assert updated_at is not None, message
        assert archived == 1, "a result write must not clear the archived flag"
    finally:
        model_cache.pop(key, None)


# ── db.init() owns the connection lifecycle ────────────────────────────────


def test_init_switches_paths_and_closes_the_previous_database(tmp_path):
    """A second init() used to leak the writer and keep serving the old file."""
    a = tmp_path / "first.db"
    b = tmp_path / "second.db"

    def file_of(conn):
        return conn.execute("PRAGMA database_list").fetchone()[2]

    db.close()
    try:
        db.init(a)
        db.upsert_provider("OnlyInA", api_url="https://a.example")
        db.commit()
        with db._ReadConn() as conn:
            assert file_of(conn).endswith("first.db")

        db.init(b)

        assert file_of(db._write_conn).endswith("second.db")
        with db._ReadConn() as conn:
            assert file_of(conn).endswith("second.db")
        assert db.get_provider("OnlyInA") is None
    finally:
        db.close()


def test_page_size_change_vacuums_once_and_reports_the_actual_value(tmp_path, caplog):
    """A WAL database converges on the page size without a VACUUM per boot.

    ``PRAGMA page_size`` and the ``VACUUM`` that applies it are both no-ops
    while the file is in WAL mode, so the old code re-ran a no-op VACUUM and
    logged the constant on every boot. The converging path gets one VACUUM on
    a 4 KiB WAL file - the same pass also adopts ``auto_vacuum=INCREMENTAL`` -
    and the startup line reports the sizes actually in use.
    """
    path = tmp_path / "pages.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("CREATE TABLE marker (x INTEGER NOT NULL)")
        conn.execute("INSERT INTO marker VALUES (1)")
        conn.commit()
        assert conn.execute("PRAGMA page_size").fetchone()[0] == 4096
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    finally:
        conn.close()

    db.close()
    try:
        with caplog.at_level(logging.INFO, logger="modelwatcher"):
            db.init(path)
            assert db._write_conn.execute("PRAGMA page_size").fetchone()[0] == 16384
            assert db._write_conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
            db.init(path)
    finally:
        db.close()

    vacuum_logs = [
        r for r in caplog.records
        if "VACUUMed database to apply layout change" in r.getMessage()
    ]
    init_logs = [
        r for r in caplog.records if "Database initialized" in r.getMessage()
    ]
    assert len(vacuum_logs) == 1, "a converged database must not be VACUUMed again"
    assert len(init_logs) == 2
    assert all("page_size=16384" in r.getMessage() for r in init_logs), \
        "the startup line must report the actual page size"

    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute("PRAGMA page_size").fetchone()[0] == 16384
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("SELECT COUNT(*) FROM marker").fetchone()[0] == 1
    finally:
        conn.close()


def _build_wal_database(path, page_size, rows):
    """A committed WAL-mode database, checkpointed so only the main file holds data."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(f"PRAGMA page_size = {page_size}")
        conn.execute("CREATE TABLE marker (x INTEGER NOT NULL)")
        conn.executemany(
            "INSERT INTO marker VALUES (?)", [(i,) for i in range(rows)])
        conn.commit()
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def test_restored_main_file_beside_a_stale_wal_names_all_three_paths(tmp_path):
    """A restore that leaves the previous ``-wal``/``-shm`` must fail actionably.

    Replacing ``metrics.db`` while the old pair remains makes SQLite report
    ``database disk image is malformed``. The boot error must name the three
    paths and the repair, must not delete anything, and must refuse *before*
    SQLite checkpoints the stale frames into the restored file, so removing the
    pair lets the same file boot.
    """
    backup = tmp_path / "backup.db"
    live = tmp_path / "metrics.db"
    _build_wal_database(backup, 16384, rows=600)
    _build_wal_database(live, 4096, rows=600)

    # A live pair with frames the backup main file never saw.
    writer = sqlite3.connect(str(live))
    writer.execute("CREATE TABLE IF NOT EXISTS more (x INTEGER)")
    writer.executemany("INSERT INTO more VALUES (?)", [(i,) for i in range(300)])
    writer.commit()
    wal = live.with_name(live.name + "-wal")
    shm = live.with_name(live.name + "-shm")
    assert wal.stat().st_size > 0
    stale_wal = tmp_path / "stale-wal"
    stale_shm = tmp_path / "stale-shm"
    shutil.copy2(wal, stale_wal)
    shutil.copy2(shm, stale_shm)
    writer.close()

    # The accident: restore the backup main file, leave the old pair behind.
    shutil.copy2(backup, live)
    shutil.copy2(stale_wal, wal)
    shutil.copy2(stale_shm, shm)

    db.close()
    with pytest.raises(RuntimeError) as caught:
        db.init(live)
    message = str(caught.value)
    for name in ("metrics.db", "metrics.db-wal", "metrics.db-shm"):
        assert name in message, message
    assert "restored or replaced" in message
    assert "moved or removed together" in message
    assert "describe the previous database" in message
    # Fail closed: the pair is left exactly where it is for the operator.
    assert wal.exists() and shm.exists()

    # Removing the pair is the whole repair: the restored file boots and keeps
    # its own rows (nothing was checkpointed into it by the failed attempt).
    wal.unlink()
    shm.unlink()
    db.init(live)
    try:
        assert db._write_conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert db._write_conn.execute(
            "SELECT COUNT(*) FROM marker").fetchone()[0] == 600
    finally:
        db.close()


def test_malformed_database_without_a_wal_pair_names_only_the_file(tmp_path):
    """A corrupt file with no pair must not be blamed on a WAL it does not have."""
    path = tmp_path / "metrics.db"
    path.write_bytes(b"not a sqlite database\n" * 5000)
    db.close()
    with pytest.raises(RuntimeError) as caught:
        db.init(path)
    message = str(caught.value)
    assert str(path) in message
    assert "not a usable SQLite database" in message
    assert "-wal" not in message and "-shm" not in message, message


_BOOT_CLASSIFIER_CASES = [
    pytest.param(sqlite3.SQLITE_BUSY, "is in use", False, id="busy"),
    pytest.param(sqlite3.SQLITE_LOCKED, "is in use", False, id="locked"),
    pytest.param(sqlite3.SQLITE_READONLY, "cannot be written", False, id="readonly"),
    pytest.param(sqlite3.SQLITE_IOERR, "I/O or filesystem error", False, id="ioerr"),
    pytest.param(sqlite3.SQLITE_CANTOPEN, "I/O or filesystem error", False, id="cantopen"),
    pytest.param(sqlite3.SQLITE_FULL, "disk or process memory is exhausted", False, id="full"),
    pytest.param(sqlite3.SQLITE_NOMEM, "disk or process memory is exhausted", False, id="nomem"),
    pytest.param(sqlite3.SQLITE_CORRUPT, "not a usable SQLite database", True, id="corrupt"),
    pytest.param(sqlite3.SQLITE_NOTADB, "not a usable SQLite database", True, id="notadb"),
    pytest.param(0x7F, "not a usable SQLite database", True, id="unknown"),
    pytest.param(None, "not a usable SQLite database", True, id="no-code"),
]


@pytest.mark.parametrize("code,expected,destructive", _BOOT_CLASSIFIER_CASES)
def test_boot_classifier_keeps_destructive_advice_off_a_healthy_file(
    tmp_path, code, expected, destructive
):
    """A resource error is not evidence that the database file is damaged.

    The classifier's docstring promises the restore/remove advice only for a
    malformed/not-a-database error (or an unknown code); ``SQLITE_FULL`` and
    ``SQLITE_NOMEM`` used to fall through to it, so a full disk during
    first-boot schema creation told the operator to delete the file.
    """
    exc = sqlite3.OperationalError("synthetic sqlite failure")
    if code is not None:
        exc.sqlite_errorcode = code
    message = str(storage.database_boot_error(tmp_path / "boot.db", exc))

    assert expected in message, message
    phrase = "restore it from a backup or remove it"
    if destructive:
        assert phrase in message, message
    else:
        assert phrase not in message, message
        assert "remove" not in message and "restore" not in message, message
        assert "not a usable SQLite database" not in message, message


def test_a_real_sqlite_full_keeps_the_destructive_advice_off(tmp_path):
    """The synthetic code matches the message SQLite actually raises.

    ``PRAGMA max_page_count`` forces a real ``SQLITE_FULL`` (primary code 13)
    while the file is still a valid database, which is exactly the boot-time
    disk-full case the classifier must not call damaged.
    """
    path = tmp_path / "full.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("PRAGMA max_page_count = 5")
        conn.execute("CREATE TABLE payload (blob BLOB)")
        with pytest.raises(sqlite3.OperationalError) as caught:
            for _ in range(50):
                conn.execute("INSERT INTO payload VALUES (randomblob(4000))")
    finally:
        conn.close()

    assert getattr(caught.value, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
    message = str(storage.database_boot_error(path, caught.value))
    assert "disk or process memory is exhausted" in message, message
    assert "The file was not changed" in message, message
    assert "restore" not in message and "remove" not in message, message


def test_read_conn_reports_a_connect_failure_not_an_unbound_local(
    monkeypatch, caplog, tmp_path
):
    """connect() raising left ``conn`` unbound; the handler logged the wrong error.

    The database stays *open*: ``_read_conn`` now refuses to run after
    ``close()`` (it would otherwise create a new database file), so the connect
    failure must be exercised on a live instance with an empty pool.
    """
    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    db.close()
    db.init(tmp_path / "connect_failure.db")
    try:
        # Empty the read pool so _read_conn must call connect().
        with db._read_pool_lock:
            while db._read_pool:
                db._read_pool.pop().close()
        monkeypatch.setattr(sqlite3, "connect", boom)
        with (
            caplog.at_level(logging.WARNING, logger="modelwatcher"),
            pytest.raises(sqlite3.OperationalError, match="unable to open database file"),
        ):
            db._read_conn()
    finally:
        db.close()

    assert not [
        r for r in caplog.records if "Failed to close failed read connection" in r.getMessage()
    ]
    assert not any(
        r.exc_info and isinstance(r.exc_info[1], UnboundLocalError) for r in caplog.records
    )


# ── Cleanup scan: O(rows), not O(rows x registered models) ─────────────────


def test_cleanup_scan_uses_a_set_difference_and_stays_linear(fresh_db):
    """The fact-table scan must not evaluate a NOT IN parameter list per row."""
    reload_config()
    conn = fresh_db._write_conn
    conn.execute(
        "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
        "available, success, test_type) "
        "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 100000) "
        "SELECT 'P::m' || (n % 50), 'P', n, '2026-01-01T00:00:00Z', 1, 1, 'benchmark' FROM c"
    )
    conn.commit()

    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        removed = fresh_db.delete_removed_entries({f"P::m{i}" for i in range(50)}, {"P"})
    finally:
        conn.set_trace_callback(None)

    assert removed["results"] == 0
    assert not any("NOT IN" in sql and "test_results" in sql for sql in statements), \
        "the cleanup scan still evaluates a per-row parameter list"


# ── degraded_since is durable ──────────────────────────────────────────────


def test_degraded_since_round_trips_and_clears_on_recovery(fresh_db, monkeypatch):
    """The outage start must survive a restart, and recovery must clear it.

    It lived only in memory, so startup re-derived it from the last benchmark
    (usually an older success) and auto-archive fired immediately.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    key = "Degraded::since"
    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry()
    started = time.time()
    try:
        asyncio.run(db.record_result_async(
            key, _record(1000.0, available=False, success=False), False, model_cache
        ))
        started_cache = model_cache[key]["degraded_since"]
        assert started_cache is not None
        assert started <= started_cache <= time.time()

        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            stored = conn.execute(
                "SELECT degraded_since FROM model_state WHERE model_key = ?", (key,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert stored == pytest.approx(started_cache)

        # A restart loads the persisted value, not a synthesized one.
        states = db.get_all_model_states()
        reloaded = make_cache_entry(degraded_since=states[key].get("degraded_since"))
        assert reloaded["degraded_since"] == pytest.approx(started_cache)

        asyncio.run(db.record_result_async(
            key, _record(2000.0, available=True, success=True), True, model_cache
        ))
        assert model_cache[key]["degraded_since"] is None

        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            cleared = conn.execute(
                "SELECT degraded_since FROM model_state WHERE model_key = ?", (key,)
            ).fetchone()[0]
        finally:
            conn.close()
        assert cleared is None
    finally:
        model_cache.pop(key, None)


def test_prune_keeps_the_recomputed_degraded_since_in_the_cache(fresh_db, monkeypatch):
    """The cache must carry the outage start the recompute persisted.

    History: clean success -> degraded benchmark -> health success -> failure.
    Only the failure is trailing, so the prune removes it; the surviving rows
    still establish benchmark-owned degradation. The cache sync used to null
    degraded_since unconditionally, so cache and model_state disagreed.
    """
    reload_config()
    _enable_deletion(monkeypatch)
    monkeypatch.setattr(db, "write_batcher", None)
    key = "Prune::degraded-since"
    now = time.time()
    rows = [
        _record(now - 30),
        _record(now - 20, degraded=True),
        _record(now - 10, test_type="health"),
        _record(now, available=False, success=False),
    ]
    for rec in rows:
        db.insert_result(key, rec)
    db.upsert_model_state(key, {
        "status": "error",
        "degraded_source": "benchmark",
        "degraded_since": None,
        "uptime_pct": 100.0,
        "total_tests": 4,
        "total_success": 3,
        "first_ts_epoch": now - 30,
        "reliability_score": None,
        "trends_json": None,
    })
    db.commit()

    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry(
        status="error",
        degraded_source="benchmark",
        degraded_since=now - 20,
        tps_degraded_since=now - 15,
        ttft_degraded_since=now - 14,
        total_tests=4,
        total_success=3,
        first_ts_epoch=now - 30,
        recent_history=[dict(rec) for rec in rows],
    )
    try:
        assert db.prune_trailing_failures_and_set_archived({key}, "manual") == {key: 1}
        ce = model_cache[key]
        stored = db.get_all_model_states()[key]
        assert stored["status"] == "degraded"
        assert stored["degraded_source"] == "benchmark"
        assert stored["degraded_since"] is not None
        assert ce["status"] == stored["status"]
        assert ce["degraded_source"] == stored["degraded_source"]
        assert ce["degraded_since"] == pytest.approx(stored["degraded_since"])
        # Metric-level tracking is what the removed failures had set.
        assert ce["tps_degraded_since"] is None
        assert ce["ttft_degraded_since"] is None
    finally:
        model_cache.pop(key, None)


# ── Latest-audit selection: heavy suites read once per model ───────────────


class _CountingCursor:
    """Cursor proxy that records (sql, row count) for each materialised result."""

    def __init__(self, cursor, sql, stats):
        self._cursor = cursor
        self._sql = sql
        self._stats = stats

    def fetchall(self):
        rows = self._cursor.fetchall()
        self._stats.append((self._sql, len(rows)))
        return rows

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _CountingConnection:
    def __init__(self, conn, stats):
        self._conn = conn
        self._stats = stats

    def execute(self, sql, params=()):
        return _CountingCursor(self._conn.execute(sql, params), sql, self._stats)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_latest_audit_selection_reads_suites_once_per_model(fresh_db, monkeypatch):
    """Winners are picked over (model_key, id) before the heavy blob is read.

    The old query carried ``a.*`` (including ``suites_json``) through the
    window over every historical row. sqlite3 does not expose internal
    temp-B-tree reads, so the observable contract is: no statement mixes the
    window with ``suites_json``, and the suites-bearing statement returns
    exactly one row per model (read once, not once per historical row).
    """
    from backend import db_probe

    payload = "x" * 4000
    models = 5
    history = 20
    for m in range(models):
        for i in range(history):
            db_probe.insert_audit_result(f"P::m{m}", {
                "ts_epoch": 1000.0 + i,
                "passed": 1,
                "total": 1,
                "pass_rate": 1.0,
                "success": True,
                "suites": [{"blob": payload}],
            })
    # Equal timestamps: the newest id must win, matching db._load_all_last.
    db_probe.insert_audit_result("P::tie", {"ts_epoch": 5000.0, "suites": [{"blob": "first"}]})
    db_probe.insert_audit_result("P::tie", {"ts_epoch": 5000.0, "suites": [{"blob": "second"}]})

    stats: list[tuple[str, int]] = []
    real_conn = db._read_conn()
    monkeypatch.setattr(db, "_read_conn", lambda *a, **k: _CountingConnection(real_conn, stats))
    monkeypatch.setattr(db, "_return_read_conn", lambda conn=None, discard=False, **kwargs: None)
    try:
        latest = db_probe.get_latest_audit_results()
    finally:
        real_conn.close()

    assert set(latest) == {f"P::m{m}" for m in range(models)} | {"P::tie"}
    assert latest["P::m0"]["ts_epoch"] == 1000.0 + history - 1
    assert latest["P::m0"]["suites"][0]["blob"] == payload
    assert latest["P::tie"]["suites"][0]["blob"] == "second"

    assert not any("ROW_NUMBER" in sql and "suites_json" in sql for sql, _ in stats), \
        "suites_json is still carried through the winner window"
    suites_reads = [n for sql, n in stats if "suites_json" in sql]
    assert suites_reads == [len(latest)], f"suites_json rows read: {suites_reads}"
    assert sum(n for _, n in stats) == 2 * len(latest)


# ── Card views: stats owns the metric list the SQL reader uses ─────────────


def test_card_view_sql_metrics_are_derived_from_stats(fresh_db, monkeypatch):
    """One owner for a card view's metric set.

    ``stats.CARD_VIEW_METRICS`` drives the RAM aggregator and this SQL reader;
    the SQL reader used to restate the lists, so a change in stats silently
    split the two paths.
    """
    from backend import stats

    reload_config()
    key = "Views::owner"
    db.insert_result(key, _record(
        1000.0, tps=50.0, ttft_ms=100.0, raw_p99_itl_ms=80.0,
        chunk_token_ratio=2.0, consistency_score=80.0, speed_score=90.0,
        stall_count=1,
    ))
    db.commit()

    base = {"bucket_ts", "ts", "available_rate", "degraded_rate", "count",
            "failure_count", "degraded_count"}
    for view, fields in stats.CARD_VIEW_METRICS.items():
        bucket = db.query_bucketed_history(key, 0.0, 3600.0, view=view)[0]
        # The shared population fields (rates, count, exact marker counts) are
        # not view metrics; everything else must come from the stats map.
        metrics = {
            key_.removesuffix("_band_low").removesuffix("_band_high")
            for key_ in bucket if key_ not in base
        }
        assert metrics == set(fields), \
            f"{view}: SQL {sorted(metrics)} != stats {sorted(fields)}"

    # The owner is live: a field added to the stats map must reach the SQL path.
    monkeypatch.setitem(
        stats.CARD_VIEW_METRICS, "speed",
        (*stats.CARD_VIEW_METRICS["speed"], "stall_count"),
    )
    bucket = db.query_bucketed_history(key, 0.0, 3600.0, view="speed")[0]
    assert bucket["stall_count"] == pytest.approx(1.0)
    assert bucket["stall_count_band_low"] == pytest.approx(1.0)
    assert bucket["stall_count_band_high"] == pytest.approx(1.0)


# ── Retention reconciles the cached start and the range memos ──────────────


def test_retention_reconciles_the_cached_start_and_range_memos(fresh_db, monkeypatch):
    """Deleting old rows re-derives the start in SQLite only, pre-fix.

    The cache kept ``first_ts_epoch`` at the deleted start, so
    ``/api/metrics`` served a ``data_start_epoch`` no retained row reaches and
    the range memos kept offering ranges the data no longer spans.
    """
    from backend import stats

    reload_config()
    monkeypatch.setattr(db, "write_batcher", None)
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    key = "Retention::start"
    now = time.time()
    old_ts, recent_ts = now - 10 * 86400, now - 3600
    db.insert_result(key, _record(old_ts, consistency_score=80.0, speed_score=90.0))
    db.insert_result(key, _record(recent_ts, consistency_score=80.0, speed_score=90.0))
    db.upsert_model_state(key, {
        "status": "online",
        "degraded_source": None,
        "degraded_since": None,
        "uptime_pct": 100.0,
        "total_tests": 2,
        "total_success": 2,
        "first_ts_epoch": old_ts,
        "reliability_score": 90.0,
        "trends_json": None,
    })
    db.commit()

    model_cache.pop(key, None)
    model_cache[key] = make_cache_entry(
        status="online",
        total_tests=2,
        total_success=2,
        first_ts_epoch=old_ts,
        last_benchmark_epoch=recent_ts,
        recent_history=[_record(recent_ts, consistency_score=80.0, speed_score=90.0)],
    )
    try:
        stale_ranges = stats._compute_available_ranges(model_cache[key])
        assert stale_ranges, "the stale start must have offered some range"

        assert db.delete_old_results(now - 5 * 86400, db.cache_stamp()) == 1
        with db._ReadConn() as conn:
            db_start = conn.execute(
                "SELECT MIN(ts_epoch) FROM test_results WHERE model_key = ?", (key,)
            ).fetchone()[0]
        stored_start = db.get_all_model_states()[key]["first_ts_epoch"]
        ce = model_cache[key]
        assert ce["first_ts_epoch"] == db_start == stored_start

        summary = stats.build_summary_response()[key]
        assert summary["data_start_epoch"] == db_start
        assert summary["available_ranges"] == stats._compute_available_ranges_uncached(
            {**ce, "first_ts_epoch": db_start}
        )
        assert summary["available_ranges"] != stale_ranges
    finally:
        model_cache.pop(key, None)


# ── SQL buckets use the RAM cell index, including its boundary snap ─────────


def test_sql_cell_index_snaps_like_the_ram_grid(fresh_db):
    """A timestamp a few ulps below a cell origin belongs to that cell.

    ``stats._cell_index`` snaps within 1e-6 of an integer; the SQL readers used
    plain FLOOR(ts/width), so 699.9999995 at width 1 was cell 700 in RAM and
    cell 699 in SQL. Every bucketed reader shares one SQL fragment now.
    """
    from backend import stats

    key = "Buckets::snap"
    width = 1.0
    boundary = 699.9999995
    assert stats._cell_index(boundary, width) == 700
    db.insert_result(key, _record(boundary))
    db.insert_result(key, _record(700.5))
    db.insert_result(key, _record(boundary, available=False, success=False))
    db.insert_result(key, _record(boundary, test_type="health"))
    db.commit()

    ram_ts = stats._bucket_ts(boundary, width)
    card = db.query_bucketed_history(key, 0.0, width)
    assert [b["bucket_ts"] for b in card] == [ram_ts]
    assert card[0]["count"] == 3

    modal = db.query_bucketed_history(key, 0.0, width, detail="modal")
    assert [b["bucket_ts"] for b in modal] == [ram_ts]

    for health in (
        db.query_bucketed_health(key, 0.0, width, flat=True),
        db.query_bucketed_health(key, 0.0, width),
    ):
        assert [b["bucket_ts"] for b in health] == [ram_ts]
        assert health[0]["count"] == 1

    markers = db.query_markers_bucketed(key, "benchmark", 0.0, 10000.0, width)
    assert [m["bucket_ts"] for m in markers] == [ram_ts]
    assert markers[0]["failure_count"] == 1

    # The pre-fix expression is still one cell lower; this pins the tolerance.
    with db._ReadConn() as conn:
        old_cell = conn.execute(
            "SELECT FLOOR(ts_epoch / ?) * ? FROM test_results WHERE model_key = ? LIMIT 1",
            (width, width, key),
        ).fetchone()[0]
    assert old_cell == ram_ts - width


# ── legacy seq-0 durability ─────────────────────────────────────────────────


def test_seq_zero_durable_row_is_still_adopted(fresh_db, monkeypatch):
    """A pre-v36 ``write_seq = 0`` row is durable, not absent.

    The seeding guard used to require a positive durable sequence, so a model
    whose row predates migration v36 was recreated at 0/0, "unknown", and no
    outage start - then the first write stamped those values over 750 recorded
    tests. The row owns the counters, status, degradation and start; only the
    sequence starts at 1 because 0 is the migration default, not a number that
    ever described a write.
    """
    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    now = time.time()
    key = "Durability::seq-zero"
    since = now - 3600
    model_cache.pop(key, None)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT OR REPLACE INTO model_state (model_key, status, degraded_source, "
            "degraded_since, uptime_pct, total_tests, total_success, first_ts_epoch, "
            "archived, write_seq, updated_at) "
            "VALUES (?, 'degraded', 'benchmark', ?, 97.5, 750, 700, ?, 0, 0, ?)",
            (key, since, now - 10 * 86400, now),
        )
    db.commit()
    try:
        model_cache[key] = make_cache_entry()  # re-created: no _write_seq
        asyncio.run(db.record_result_async(
            key, _record(now, test_type="health", available=True, success=True),
            True, model_cache,
        ))

        conn = sqlite3.connect(str(fresh_db._db_path))
        try:
            stored = conn.execute(
                "SELECT status, degraded_source, degraded_since, total_tests, "
                "total_success, write_seq, first_ts_epoch "
                "FROM model_state WHERE model_key = ?", (key,),
            ).fetchone()
        finally:
            conn.close()
        assert stored[0] == model_cache[key]["status"] == "degraded"
        assert stored[1] == "benchmark"
        assert stored[2] == pytest.approx(since)
        assert (stored[3], stored[4]) == (751, 701)
        assert (model_cache[key]["total_tests"], model_cache[key]["total_success"]) == (751, 701)
        assert stored[5] == model_cache[key]["_write_seq"] == 1, (
            "a seq-0 row must advance to 1, not stay at the migration default"
        )
        assert stored[6] == pytest.approx(now - 10 * 86400, abs=2)
    finally:
        model_cache.pop(key, None)


# ── NULL-safe archived retention ────────────────────────────────────────────


def test_null_archived_key_cannot_disable_all_retention(fresh_db, monkeypatch):
    """``NOT IN`` is NULL-sensitive: one NULL archived key nulls the predicate.

    A ``model_state`` row with ``model_key IS NULL`` and ``archived = 1`` (a
    pre-v36 row that an old migration left behind) made
    ``model_key NOT IN (SELECT model_key ...)`` evaluate to NULL for every row,
    so no live row was ever purged again. Excluding NULL keys from the subquery
    makes the same predicate total, and the test/audit/probe purges all share
    it.
    """
    import inspect

    from backend import db_probe

    reload_config()
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    now = time.time()
    live, archived = "Retention::live", "Retention::archived"
    day = 86400.0
    for key, ages in ((live, (200, 10)), (archived, (200, 100))):
        for age in ages:
            db.insert_result(key, _record(now - age * day))
        state = _state_kwargs(total_tests=len(ages), total_success=len(ages))
        state["first_ts_epoch"] = min(now - age * day for age in ages)
        db.upsert_model_state(key, state)
        db_probe.insert_audit_result(key, {
            "ts_epoch": now - 200 * day, "passed": 1, "total": 1,
            "pass_rate": 1.0, "success": True, "duration_ms": 5, "error": None,
        })
        db_probe.insert_probe_result(key, {
            "ts_epoch": now - 200 * day, "provider": "P",
            "success": True, "duration_ms": 5,
        })
    db.commit()
    db.set_archived({archived}, True, "manual")
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT INTO model_state (model_key, archived, write_seq) VALUES (NULL, 1, 0)"
        )
    db.commit()

    cutoff = now - 90 * day
    plan = None
    with db._ReadConn() as conn:
        plan = " ".join(
            str(r[3]) for r in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM test_results "
                f"WHERE ts_epoch < ? AND {db.NOT_ARCHIVED_SQL}", (cutoff,),
            ).fetchall()
        )
    assert "idx_results_epoch" in plan, plan

    assert db.delete_old_results(cutoff, db.cache_stamp()) == 1
    assert db_probe.delete_old_audit_results(cutoff)["deleted"] == 1
    assert db_probe.delete_old_probe_results(cutoff)["deleted"] == 1

    with db._ReadConn() as conn:
        ages = {
            key: sorted(
                round((now - r["ts_epoch"]) / day) for r in conn.execute(
                    "SELECT ts_epoch FROM test_results WHERE model_key = ?", (key,),
                ).fetchall()
            )
            for key in (live, archived)
        }
        audit = conn.execute(
            "SELECT COUNT(*) FROM audit_results WHERE model_key = ?", (archived,)
        ).fetchone()[0]
        probe = conn.execute(
            "SELECT COUNT(*) FROM probe_results WHERE model_key = ?", (archived,)
        ).fetchone()[0]
        start = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (live,)
        ).fetchone()[0]
    assert ages == {live: [10.0], archived: [100.0, 200.0]}
    assert (audit, probe) == (1, 1), "archived retention covers every per-model table"
    assert start == pytest.approx(now - 10 * day, abs=2)

    # One owner: all three age purges read the same predicate.
    assert "model_key IS NOT NULL" in db.NOT_ARCHIVED_SQL
    for fn in (
        db.delete_old_results,
        db_probe.delete_old_audit_results,
        db_probe.delete_old_probe_results,
    ):
        assert "NOT_ARCHIVED_SQL" in inspect.getsource(fn)


# ── A3-4/A3-5: one 4-column type index, declared by SCHEMA_SQL ─────────────


def test_type_index_has_the_id_tiebreak_and_serves_both_plans(fresh_db):
    """The per-type index must serve (ts_epoch DESC, id DESC), not fall back."""
    for i in range(200):
        fresh_db.insert_result("P::m", _record(1000.0 + i, test_type="benchmark"))
        fresh_db.insert_result("P::m", _record(1000.0 + i * 0.5, test_type="health"))
    fresh_db.commit()

    assert fresh_db.type_index_columns(fresh_db._write_conn) == fresh_db.TYPE_INDEX_COLUMNS
    assert fresh_db.type_index_matches(fresh_db._write_conn)

    latest = fresh_db._write_conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM test_results "
        "WHERE model_key = ? AND test_type = ? ORDER BY ts_epoch DESC, id DESC LIMIT 1",
        ("P::m", "benchmark"),
    ).fetchall()
    detail = " ".join(row[-1] for row in latest)
    assert db.TYPE_INDEX_NAME in detail, detail
    assert "TEMP B-TREE" not in detail.upper(), detail

    page = fresh_db._write_conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM test_results "
        "WHERE model_key = ? AND test_type = ? AND retry_attempt IS NULL AND ts_epoch >= ? "
        "ORDER BY ts_epoch DESC, id DESC LIMIT 2000",
        ("P::m", "benchmark", 0.0),
    ).fetchall()
    detail = " ".join(row[-1] for row in page)
    assert db.TYPE_INDEX_NAME in detail, detail
    assert "TEMP B-TREE" not in detail.upper(), detail


def test_v37_type_index_migrates_to_the_tiebreak_shape(fresh_db, tmp_path):
    """A database that recorded v37 (3-column index) converges on boot."""
    for i in range(20):
        fresh_db.insert_result("P::m", _record(1000.0 + i))
    fresh_db.commit()
    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        conn.execute(f"DROP INDEX IF EXISTS {db.TYPE_INDEX_NAME}")
        conn.execute(
            "CREATE INDEX idx_results_model_type_ts ON test_results "
            "(model_key, test_type, ts_epoch DESC)"
        )
        conn.execute("DELETE FROM schema_migrations WHERE version >= 38")
        conn.execute("ALTER TABLE model_state DROP COLUMN last_result_id")
        conn.commit()
        assert db.type_index_columns(conn) == (
            ("model_key", 0), ("test_type", 0), ("ts_epoch", 1),
        )
    finally:
        conn.close()

    db.close()
    db.init(fresh_db._db_path)
    assert db.type_index_matches(db._write_conn)
    conn = sqlite3.connect(str(fresh_db._db_path))
    try:
        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        }
        cols = {row[1] for row in conn.execute("PRAGMA table_info(model_state)")}
    finally:
        conn.close()
    assert {38, 39} <= versions
    assert "last_result_id" in cols


def test_generated_schema_indexes_match_a_booted_database(fresh_db, tmp_path):
    """SCHEMA_SQL alone (the scale generator) must own the query indexes."""
    generated = tmp_path / "generated.db"
    conn = sqlite3.connect(str(generated))
    try:
        conn.executescript(db.SCHEMA_SQL)
        db.drop_unused_indexes(conn)
        db.ensure_type_index(conn)
        conn.commit()
        generated_indexes = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='test_results'"
            )
        }
        # The generated file plans the per-type read with the type index.
        for i in range(50):
            conn.execute(
                "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
                "available, success, test_type) VALUES (?, ?, ?, ?, 1, 1, ?)",
                ("P::m", "P", 1000.0 + i, "x", "benchmark"),
            )
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM test_results "
            "WHERE model_key = ? AND test_type = ? ORDER BY ts_epoch DESC, id DESC LIMIT 1",
            ("P::m", "benchmark"),
        ).fetchall()
    finally:
        conn.close()

    booted = sqlite3.connect(str(fresh_db._db_path))
    try:
        booted_indexes = {
            row[0] for row in booted.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='test_results'"
            )
        }
    finally:
        booted.close()
    assert generated_indexes == booted_indexes
    detail = " ".join(row[-1] for row in plan)
    assert db.TYPE_INDEX_NAME in detail, detail


def test_migrations_define_each_callable_exactly_once():
    """Guard the duplicate-definition class (F811-class), independent of ruff."""
    import ast
    from pathlib import Path

    source = Path(migrations.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = [node.name for node in tree.body if isinstance(node, ast.FunctionDef)]
    duplicates = {name for name in names if names.count(name) > 1}
    assert duplicates == set(), duplicates
    for _, _, fn in migrations._MIGRATIONS:
        assert names.count(fn.__name__) == 1, fn.__name__
    assert [version for version, _, _ in migrations._MIGRATIONS] == sorted(
        version for version, _, _ in migrations._MIGRATIONS
    )


# ── A3-6: the replay watermark ─────────────────────────────────────────────


def _watermark(model_key):
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT last_result_id FROM model_state WHERE model_key = ?", (model_key,)
        ).fetchone()
    return row["last_result_id"] if row else None


def _latest_id(model_key):
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT id FROM test_results WHERE model_key = ? "
            "ORDER BY ts_epoch DESC, id DESC LIMIT 1", (model_key,)
        ).fetchone()
    return row["id"] if row else None


def test_write_watermark_matches_the_newest_result(fresh_db):
    key = "Watermark::write"
    model_cache[key] = make_cache_entry()
    try:
        for i in range(3):
            asyncio.run(db.record_result_async(
                key, _record(1000.0 + i), True, model_cache,
            ))
        assert _watermark(key) == _latest_id(key)
        assert _watermark(key) is not None
    finally:
        model_cache.pop(key, None)


def test_reconcile_replays_only_models_whose_watermark_moved(fresh_db, monkeypatch):
    """Trusted state stays; a corrupted/stale model is repaired on its own."""
    now = time.time()
    trusted = "Watermark::trusted"
    stale = "Watermark::stale"
    register_models(trusted, stale)
    for i in range(30):
        fresh_db.insert_result(trusted, _record(now - 3600 + i * 10))
        fresh_db.insert_result(stale, _record(now - 3600 + i * 10))
    fresh_db.commit()
    fresh_db.reconcile_model_state()  # creates both rows + watermarks

    # Corrupt one model's status and move only its watermark: exactly that
    # model must be replayed. The trusted model keeps a marker status no
    # replay could derive.
    with fresh_db._write_lock, fresh_db._write_transaction():
        fresh_db._write_conn.execute(
            "UPDATE model_state SET status = 'degraded', last_result_id = 0 "
            "WHERE model_key = ?", (stale,),
        )
        fresh_db._write_conn.execute(
            "UPDATE model_state SET status = 'error' WHERE model_key = ?", (trusted,),
        )

    calls = []
    real_read_conn = db._ReadConn

    class _TracingConnection:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=()):
            if ("FROM test_results WHERE model_key = ?" in sql
                    and "ORDER BY ts_epoch ASC, id ASC" in sql):
                calls.append(params[0])
            return self._conn.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    class _TracingReadConn:
        def __enter__(self):
            self._ctx = real_read_conn()
            return _TracingConnection(self._ctx.__enter__())

        def __exit__(self, *exc):
            return self._ctx.__exit__(*exc)

    monkeypatch.setattr(db, "_ReadConn", _TracingReadConn)
    fresh_db.reconcile_model_state()

    assert calls == [stale], calls
    with fresh_db._ReadConn() as conn:
        statuses = dict(conn.execute(
            "SELECT model_key, status FROM model_state WHERE model_key IN (?, ?)",
            (trusted, stale),
        ).fetchall())
    assert statuses[trusted] == "error", "a trusted model was replayed"
    assert statuses[stale] == "online", "the flagged model was not repaired"


def test_reconcile_full_flag_repairs_every_model(fresh_db):
    key = "Watermark::full"
    register_models(key)
    for i in range(5):
        fresh_db.insert_result(key, _record(1000.0 + i))
    fresh_db.commit()
    fresh_db.reconcile_model_state()
    with fresh_db._write_lock, fresh_db._write_transaction():
        fresh_db._write_conn.execute(
            "UPDATE model_state SET status = 'error' WHERE model_key = ?", (key,),
        )
    fresh_db.reconcile_model_state()  # watermark matches: trusted
    with fresh_db._ReadConn() as conn:
        assert conn.execute(
            "SELECT status FROM model_state WHERE model_key = ?", (key,)
        ).fetchone()[0] == "error"
    fresh_db.reconcile_model_state(full=True)
    with fresh_db._ReadConn() as conn:
        assert conn.execute(
            "SELECT status FROM model_state WHERE model_key = ?", (key,)
        ).fetchone()[0] == "online"


def test_reconcile_empty_uptime_window_is_none(fresh_db):
    key = "Watermark::old"
    register_models(key)
    old = time.time() - 10 * 86400
    for i in range(5):
        fresh_db.insert_result(key, _record(old + i))
    fresh_db.commit()
    fresh_db.reconcile_model_state()
    with fresh_db._ReadConn() as conn:
        row = conn.execute(
            "SELECT uptime_pct, first_ts_epoch FROM model_state WHERE model_key = ?", (key,)
        ).fetchone()
    assert row["uptime_pct"] is None
    assert row["first_ts_epoch"] == pytest.approx(old, abs=1)
