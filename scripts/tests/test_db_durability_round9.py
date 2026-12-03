"""Round-9 durability regressions: WAL recovery, boot shape, retention, bounds.

Each test fails on the frozen round-9 base and passes on the fixed tree:

- F1: a partial WAL checkpoint (an external reader holds a read transaction)
  used to close the writer anyway, discard every committed frame past the
  reader's mark, and log that it checkpointed them.
- F2: a deferred recovery cost two 5 s drains and surfaced a raw disk I/O
  error; one read must make one bounded attempt and say recovery is pending.
- F3: a recorded migration version was trusted when its column was missing, so
  the boot "succeeded" and every later result write failed.
- F4: archived-retention purge left the deleted benchmark as ``last_test`` /
  ``last_benchmark_epoch`` and advertised a benchmark chart with no buckets.
- A3-02: ``until=0`` was treated as "absent" by four readers.
- A6-2: the live append path stored ~40 keys while the startup loader seeded
  20, so ``recent_history``'s shape depended on a restart.
"""
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time

import orjson
import pytest

from backend import db
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.state import c, model_cache, strip_internal

MODEL = "Round9::model"
DAY = 86400.0

# The A6 audit measured 488 B/record retained for the 20-column loader shape
# (tracemalloc, 144k records) and 420 B/record for the narrow projection.
# JSON is smaller than the retained Python objgraph, so 512 bytes is a real
# cap on the projected record without pinning a measurement to one build.
MAX_HISTORY_RECORD_JSON = 512


def _record(ts, *, test_type="benchmark", available=True, success=True,
            request_id="r", ttft_ms=100.0, tps=50.0):
    return {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": success,
        "degraded": False,
        "ttft_ms": ttft_ms,
        "tps": tps,
        "stall_count": 0,
        "raw_p99_itl_ms": 20.0,
        "raw_median_itl_ms": 10.0,
        "raw_max_itl_ms": 30.0,
        "effective_itl_tail_ratio": 1.5,
        "chunk_token_ratio": 1.0,
        "chunk_token_cv": 0.1,
        "burst_arrival_pct": 2.0,
        "consistency_score": 80.0,
        "speed_score": 70.0,
        "request_id": request_id,
        # Runtime-only fields: the projection must drop these.
        "total_latency_ms": 1234.5,
        "completion_tokens": 512,
        "chunk_token_max": 7,
        "itl_reliable": True,
        "critical_metrics": ["tps"],
    }


def _insert(key, *records):
    for record in records:
        db.insert_result(key, record)
    db.commit()


_READER_SCRIPT = r"""
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA busy_timeout = 5000")
conn.execute("BEGIN")
conn.execute("SELECT COUNT(*) FROM test_results").fetchone()
sys.stdout.write("ready\n")
sys.stdout.flush()
sys.stdin.read()
"""


_READER_READY_TIMEOUT = 10.0
_PIPE_READ_TIMEOUT = 2.0


def _read_pipe(stream, timeout, *, one_line: bool):
    """Read a pipe (one line or to EOF) with a deadline; None on timeout."""
    box = {}
    reader = stream.readline if one_line else stream.read

    def read():
        try:
            box["data"] = reader()
        except Exception as exc:  # surface nothing: the thread cannot raise
            box["error"] = exc

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    thread.join(timeout)
    return None if thread.is_alive() else box.get("data", "")


def _spawn_external_reader(db_path):
    """A second process holding a read transaction on the live WAL.

    Both the ready handshake and the diagnostic stderr read are bounded: a
    child that never reaches ``ready`` must fail the test, not block the suite
    on a pipe that never becomes readable.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", _READER_SCRIPT, str(db_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    )
    line = _read_pipe(proc.stdout, _READER_READY_TIMEOUT, one_line=True)
    if line is None or line.strip() != "ready":
        proc.kill()
        proc.wait(timeout=10)
        detail = _read_pipe(proc.stderr, _PIPE_READ_TIMEOUT, one_line=False)
        raise AssertionError(
            f"external reader did not report ready within "
            f"{_READER_READY_TIMEOUT:g}s: {detail or 'no stderr'}"
        )
    return proc


def _recovery_logs(caplog):
    return [r.getMessage() for r in caplog.records
            if "WAL" in r.getMessage() or "recover" in r.getMessage().lower()]


def test_external_reader_ready_wait_is_bounded(monkeypatch):
    """A child that never prints ``ready`` must fail within the deadline.

    The old helper called ``proc.stdout.readline()`` with no timeout, so a
    child that connected but hung before the handshake blocked the whole suite
    before the bounded ``proc.wait()`` was ever reached. The call runs in a
    worker so a regression fails this assertion instead of hanging the suite;
    the child exits on its own if the helper never kills it.
    """
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_READER_SCRIPT", "import time\ntime.sleep(5)\n")
    monkeypatch.setattr(module, "_READER_READY_TIMEOUT", 0.25)
    monkeypatch.setattr(module, "_PIPE_READ_TIMEOUT", 0.25)
    outcome = {}

    def call():
        started = time.monotonic()
        try:
            module._spawn_external_reader("unused.db")
        except AssertionError as exc:
            outcome["error"] = exc
            outcome["elapsed"] = time.monotonic() - started

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    worker.join(3.0)
    assert not worker.is_alive(), "the ready wait did not return within its bound"
    assert "did not report ready" in str(outcome.get("error"))
    assert outcome["elapsed"] < 3.0


def test_partial_checkpoint_never_discards_committed_frames(fresh_db, caplog):
    """F1: only a complete checkpoint may close the writer and claim success.

    The external reader keeps a read mark before B is committed, so a
    checkpoint can copy A's frames but not B's. Closing the writer at that
    point loses B permanently; the old code did exactly that and logged that it
    had checkpointed the orphaned WAL. The fix must keep the writer and the
    orphaned WAL open, report the partial triple, and lose nothing.
    """
    db_path = str(fresh_db._db_path)
    now = time.time()
    _insert(MODEL, _record(now - 2, request_id="A"))
    assert os.path.exists(db_path + "-wal")

    child = _spawn_external_reader(db_path)
    try:
        _insert(MODEL, _record(now - 1, request_id="B"))
        os.rename(db_path + "-wal", db_path + "-wal.orphan")
        os.rename(db_path + "-shm", db_path + "-shm.orphan")
        identity, generation = fresh_db._wal_identity, fresh_db._pool_generation

        with (
            caplog.at_level(logging.ERROR, logger="modelwatcher"),
            pytest.raises(sqlite3.OperationalError,
                          match="recovering from a WAL replacement"),
        ):
            fresh_db.get_model_history(MODEL, 100)

        messages = _recovery_logs(caplog)
        assert not any("checkpointed the orphaned WAL" in m for m in messages), \
            "a partial checkpoint must never claim success"
        assert any("recovery was incomplete" in m and "busy=" in m
                   for m in messages), messages
        assert fresh_db._wal_identity == identity, "the deferred identity must retry"
        assert fresh_db._pool_generation == generation, "the writer must stay open"
    finally:
        child.kill()
        child.wait(timeout=10)

    # The external reader is gone (SIGKILL, so it never checkpointed): the next
    # checkout retries and must recover every committed frame.
    rows = fresh_db.get_model_history(MODEL, 100)
    assert {r["request_id"] for r in rows} == {"A", "B"}
    assert any("checkpointed the orphaned WAL" in m and "busy=0" in m
               for m in _recovery_logs(caplog))


def test_deferred_recovery_is_one_bounded_wait(fresh_db, caplog):
    """F2: one checkout = one bounded drain, and an explicit pending error."""
    now = time.time()
    _insert(MODEL, _record(now, request_id="survivor"))
    with fresh_db._ReadConn() as conn:
        conn.execute("SELECT 1").fetchone()

    held = fresh_db._ReadConn()
    held.__enter__()
    db_path = str(fresh_db._db_path)
    os.rename(db_path + "-wal", db_path + "-wal.orphan")
    os.rename(db_path + "-shm", db_path + "-shm.orphan")
    identity, generation = fresh_db._wal_identity, fresh_db._pool_generation
    try:
        started = time.monotonic()
        with (
            caplog.at_level(logging.ERROR, logger="modelwatcher"),
            pytest.raises(sqlite3.OperationalError,
                          match="recovering from a WAL replacement"),
        ):
            fresh_db.get_model_history(MODEL, 10)
        elapsed = time.monotonic() - started
        deferred = [m for m in _recovery_logs(caplog) if "recovery deferred" in m]
        assert elapsed < fresh_db._CLOSE_LOCK_TIMEOUT_SECS * 1.5, \
            f"two drain timeouts: {elapsed:.2f}s"
        assert len(deferred) == 1, deferred
        assert fresh_db._wal_identity == identity
        assert fresh_db._pool_generation == generation
    finally:
        held.__exit__(None, None, None)

    assert len(fresh_db.get_model_history(MODEL, 10)) == 1


@pytest.mark.parametrize(
    "column", ["last_result_id", "degraded_since", "archived_by", "write_seq"]
)
def test_recorded_migrations_require_the_writer_columns(tmp_path, column):
    """F3: a recorded version is not proof that its column exists."""
    reload_config()
    path = tmp_path / f"shape-{column}.db"
    db.close()
    db.init(path)
    db.close()

    conn = sqlite3.connect(str(path))
    conn.execute(f"ALTER TABLE model_state DROP COLUMN {column}")
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match=column):
        db.init(path)
    db.close()


def test_archived_retention_clears_a_purged_last_test(fresh_db, monkeypatch):
    """F4: a deleted benchmark must not stay the card's last measurement."""
    from backend import stats

    reload_config()
    monkeypatch.setattr(c, "archived_retention_days", 10)
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(c, "raw_detail_window_seconds", None)
    now = time.time()
    key = "Retention::round9"
    old_bench, recent_health = now - 50 * DAY, now - DAY
    _insert(
        key,
        _record(old_bench, request_id="purged-benchmark"),
        _record(recent_health, test_type="health", request_id="surviving-health",
                ttft_ms=99.0),
    )
    db.upsert_model_state(key, {
        "status": "online", "degraded_source": None, "degraded_since": None,
        "uptime_pct": 100.0, "total_tests": 2, "total_success": 2,
        "first_ts_epoch": old_bench,
    })
    db.set_archived({key}, True, "auto")
    db.commit()

    purged = {"tps": 42.0, "ttft_ms": 123.0, "ts_epoch": old_bench,
              "available": True, "success": True, "test_type": "benchmark"}
    model_cache[key] = make_cache_entry(
        status="online", total_tests=2, total_success=2,
        first_ts_epoch=old_bench,
        last_test=purged, last_benchmark_epoch=old_bench,
        last_success_test=purged, last_success_epoch=old_bench,
        last_health_epoch=recent_health, last_health_success=True,
        last_health_ttft_ms=99.0, last_health_request_id="surviving-health",
        recent_history=[
            _record(old_bench, request_id="purged-benchmark"),
            _record(recent_health, test_type="health", request_id="surviving-health"),
        ],
    )
    try:
        db.delete_old_results(now - 3650 * DAY, db.cache_stamp())

        ce = model_cache[key]
        assert ce["last_test"] is None, "a purged benchmark is still the last test"
        assert ce["last_benchmark_epoch"] is None
        assert ce["last_success_test"] is None
        assert ce["last_success_epoch"] is None
        assert ce["last_health_epoch"] == pytest.approx(recent_health)
        assert ce["last_health_ttft_ms"] == 99.0
        assert stats._compute_available_ranges_uncached(ce) == []
        body = stats.build_chart_response(
            key, None, 30, detail="modal", test_type="benchmark", view="speed"
        )
        assert body["buckets"] == []
    finally:
        model_cache.pop(key, None)


def test_until_zero_bounds_every_reader(fresh_db):
    """A3-02: ``until=0`` is a bound, not "no bound"."""
    key = "Round9::until-zero"
    _insert(
        key,
        _record(1000.0, request_id="bench-ok"),
        _record(1000.0, available=False, success=False, request_id="bench-fail"),
        _record(2000.0, request_id="bench-late"),
        _record(1000.0, test_type="health", request_id="health-ok"),
        _record(2000.0, test_type="health", request_id="health-late"),
    )
    # insert_result normalizes an epoch-0 timestamp to "now"; these three rows
    # are the boundary itself, so place them at 0 directly.
    with db._write_lock:
        for request_id in ("bench-ok", "bench-fail", "health-ok"):
            db._write_conn.execute(
                "UPDATE test_results SET ts_epoch = 0 WHERE model_key = ? AND request_id = ?",
                (key, request_id),
            )
        db._write_conn.commit()

    assert db.query_time_range(key, "benchmark", 0.0, 0.0) == (0.0, 0.0)
    bench = db.query_bucketed_history(
        key, 0.0, 100.0, "benchmark", "modal", "speed", until=0.0
    )
    assert len(bench) == 1 and bench[0]["count"] == 2
    health = db.query_bucketed_health(key, 0.0, 100.0, until=0.0)
    assert len(health) == 1 and health[0]["count"] == 1
    markers = db.query_markers_bucketed(key, "benchmark", 0.0, 0.0, 100.0)
    assert len(markers) == 1 and markers[0]["failure_count"] == 1
    reliable = db.query_bucketed_reliability(key, 0.0, 100.0, until=0.0)
    assert sum(bucket["count"] for bucket in reliable) == 3
    assert db.query_range_reliability(key, 0.0, 0.0)["count"] == 3


def test_recent_history_has_one_shape_on_both_paths(fresh_db):
    """A6-2: a live append and a loader row must have the same key set."""
    reload_config()
    now = time.time()
    full = _record(now, request_id="shape")
    entry = make_cache_entry(recent_history=[], _scores_version=1)
    db._append_history(entry, full)
    appended = entry["recent_history"][0]

    _insert(MODEL, full)
    loaded = db.load_all_recent_history(limit=10)[MODEL][0]

    assert set(appended) == set(loaded), (
        f"runtime-only keys: {sorted(set(appended) - set(loaded))}; "
        f"loader-only keys: {sorted(set(loaded) - set(appended))}"
    )
    for field in ("available", "success", "degraded", "test_type", "ttft_ms",
                  "tps", "consistency_score", "speed_score", "ts_epoch"):
        assert field in appended, field
    assert len(orjson.dumps(appended)) <= MAX_HISTORY_RECORD_JSON
    assert "total_latency_ms" not in appended
    assert strip_internal(full) != appended, "the full runtime record was not projected"
