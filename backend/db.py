"""SQLite database layer - all persistence operations in one module.

Uses WAL mode for concurrent reads, single writer via asyncio.to_thread().
No other module should import sqlite3 directly.
"""

import asyncio
import contextlib
import os
import sqlite3
import threading
import time
from pathlib import Path

import orjson

import backend.state as st
import backend.stats as stats
from backend.batch import PeriodicBatcher
from backend.state import (
    DATA_DIR,
    TEST_BENCHMARK,
    TEST_HEALTH,
    c,
    create_task,
    invalidate_metrics_cache,
    log,
    log_error,
    model_cache,
    parse_model_key,
    strip_internal,
    update_healthy_model_count,
)
from backend.stats import (
    RESULT_KEY_TO_THRESHOLD,
    compute_reliability_score,
    entry_trends,
    round_bucket_value,
)


def _serialize_trends(trends) -> str | None:
    return orjson.dumps(trends).decode() if trends else None


_db_name = os.environ.get("MW_DB_NAME", "metrics.db")
SQLITE_PATH = DATA_DIR / _db_name
_PAGE_SIZE = 16384
_db_path = SQLITE_PATH

_DB_INTERNAL = frozenset(("error_trace", "id", "rn", "trends_json"))

# ── Result record → column mapping ─────────────────────────────────────────

_RESULT_COLUMNS = (
    "model_key", "provider", "ts_epoch", "timestamp",
    "available", "success",
    "ttft_ms", "tps", "itl_reliable",
    "tpot_ms", "total_latency_ms",
    "token_count", "completion_tokens", "reasoning_tokens",
    "chunk_token_ratio", "chunk_token_cv", "chunk_token_max", "finish_reason",
    "stall_count", "hiccup_count",
    "raw_max_itl_ms", "raw_median_itl_ms", "raw_avg_itl_ms",
    "raw_p99_itl_ms", "effective_median_itl_ms", "effective_avg_itl_ms", "effective_p99_itl_ms",
    "effective_itl_tail_ratio", "effective_itl_tail_ratio_estimated",
    "network_rtt_ms", "thinking_duration_ms",
    "degraded", "degraded_reason", "critical_metrics",
    "retry_attempt", "retry_total", "retry_count",
    "error", "error_trace",
    "test_type",
    "consistency_score", "speed_score",
    "stall_first_pct", "stall_last_pct", "stall_clusters", "stall_ratio",
    "network_jitter_ms", "burst_arrivals", "burst_arrival_pct",
    "shrinkage_factor",
    "frame_batch_pct",
    "request_id",
)

_HISTORY_TABLE_COLS = (
    "id", "model_key", "provider", "ts_epoch", "timestamp",
    "test_type",
    *RESULT_KEY_TO_THRESHOLD.keys(),
    "effective_itl_tail_ratio_estimated",
    "network_jitter_ms",
    "available", "success", "degraded", "degraded_reason",
    "critical_metrics",
    "retry_attempt", "retry_total",
    "error",
    "request_id",
)

# Columns consumed from a recent_history entry. Every RAM consumer reads only
# these: uptime (available, retry_attempt, ts_epoch), bench_only/compute_trends
# /range_scores (test_type, retry_attempt, degraded, tps, ttft_ms, stall_count,
# raw_p99_itl_ms, effective_itl_tail_ratio, chunk_token_ratio,
# consistency_score, speed_score, available, ts_epoch),
# find_critical_metrics (raw_median_itl_ms, raw_max_itl_ms, chunk_token_cv,
# burst_arrival_pct), the RAM chart path, and the health re-derivation in
# _sync_cache_after_prune (success, error, ttft_ms).
# critical_metrics is intentionally absent: it is heavy JSON and no
# recent_history consumer reads it (last_test is loaded in full from its own
# per-model query).
_RECENT_HISTORY_COLS = (
    "ts_epoch", "test_type", "available", "success", "degraded",
    "retry_attempt", "tps", "ttft_ms", "stall_count",
    "raw_p99_itl_ms", "raw_median_itl_ms", "raw_max_itl_ms",
    "effective_itl_tail_ratio", "chunk_token_ratio",
    "chunk_token_cv", "burst_arrival_pct",
    "consistency_score", "speed_score", "error", "request_id",
)

_SORT_COLUMNS = {
    "time": "ts_epoch",
    "ttft": "ttft_ms",
    "tps": "tps",
    "stalls": "stall_count",
    "p99": "raw_p99_itl_ms",
    "batch": "chunk_token_ratio",
    "tail": "effective_itl_tail_ratio",
}

_DEFAULT_SORT = "ts_epoch DESC, id DESC"


def sort_keys() -> tuple[str, ...]:
    """Ordered history sort keys - the one owner of what `sort` accepts.

    The route validates against this tuple and the OpenAPI parameter
    description is generated from it, so a key cannot be accepted by one layer
    and silently replaced by the default order in ``parse_sort()``.
    """
    return tuple(_SORT_COLUMNS)


def parse_sort(sort_param: str) -> str:
    clauses = []
    for field in sort_param.split(","):
        field = field.strip()
        if not field:
            continue
        desc = field.startswith("-")
        key = field.lstrip("-")
        col = _SORT_COLUMNS.get(key)
        if col:
            clauses.append(f"{col} {'DESC' if desc else 'ASC'}")
    if not clauses:
        return _DEFAULT_SORT
    if not any(clause.startswith("ts_epoch ") for clause in clauses):
        clauses.append("ts_epoch DESC")
    # Rows can share a timestamp; id is the deterministic tiebreak, in the
    # same direction as time, so the composite history cursor never skips or
    # repeats a row.
    ts_clause = next(clause for clause in clauses if clause.startswith("ts_epoch "))
    clauses.append("id ASC" if ts_clause.endswith(" ASC") else "id DESC")
    return ", ".join(clauses)


# The only orders whose cursor is ``(ts_epoch, id)``. ``parse_sort`` appends
# secondary keys *before* the id tiebreak, so a multi-key time sort would page
# on a tuple the SQL predicate does not compare.
_CURSOR_ORDERS = frozenset((_DEFAULT_SORT, "ts_epoch ASC, id ASC"))


def cursor_sort_error(sort: str | None, before: float | None,
                      before_id: int | None) -> str | None:
    """Return why a history cursor cannot be applied, or None when it can.

    The single rule next to ``parse_sort``: a cursor may only page the timeline
    order (``ts_epoch`` plus the id tiebreak, both directions), and ``before_id``
    is meaningless without ``before``. A lone ``before`` keeps the historical
    timestamp-only filter. The response builder maps a returned message to 400.
    """
    if before is None and before_id is None:
        return None
    if before_id is not None and before is None:
        return "Pagination requires before with before_id"
    order = parse_sort(sort) if sort else _DEFAULT_SORT
    if order not in _CURSOR_ORDERS:
        return "Pagination requires a time sort"
    return None

_INSERT_SQL = (
    f"INSERT INTO test_results ({','.join(_RESULT_COLUMNS)}) "
    f"VALUES ({','.join('?' for _ in _RESULT_COLUMNS)})"
)


def _record_to_row(model_key: str, record: dict) -> tuple:
    """Convert a result dict to a row tuple matching _RESULT_COLUMNS.

    Required booleans (available, success, degraded) default to 0 when missing;
    optional booleans (itl_reliable, effective_itl_tail_ratio_estimated) default
    to NULL so strip_internal() removes them from health records at serve time.
    """
    provider = parse_model_key(model_key)[0]
    row = []
    for col in _RESULT_COLUMNS:
        if col == "model_key":
            row.append(model_key)
        elif col == "provider":
            row.append(provider)
        elif col == "ts_epoch":
            row.append(_extract_ts(record))
        elif col in ("critical_metrics",):
            val = record.get(col)
            row.append(orjson.dumps(val).decode() if val is not None else None)
        elif col in ("available", "success", "degraded"):
            val = record.get(col)
            row.append(int(val) if val is not None else 0)
        elif col == "stall_clusters" or col in ("itl_reliable", "effective_itl_tail_ratio_estimated"):
            val = record.get(col)
            row.append(int(val) if val is not None else None)
        else:
            row.append(record.get(col))
    return tuple(row)


def _row_to_dict(row: sqlite3.Row) -> dict:
    """Convert a sqlite3.Row to a dict, decoding JSON columns.

    Strips DB-internal fields (error_trace, id, rn) and null-valued fields
    so data from SQLite is already in its final form - no post-processing
    needed at serve time.
    """
    d = dict(row)
    cm = d.pop("critical_metrics", None)
    if cm is not None:
        try:
            d["critical_metrics"] = orjson.loads(cm)
        except Exception as e:
            log_error("Corrupt critical_metrics JSON in DB, setting to None", e)
            d["critical_metrics"] = None
    # Convert integer booleans back to bool for API compatibility
    for key in ("available", "success", "degraded",
                "itl_reliable", "effective_itl_tail_ratio_estimated"):
        if key in d and d[key] is not None:
            v = d[key]
            d[key] = bool(int(v)) if isinstance(v, str) else bool(v)
    # Strip DB-internal keys and null values - data from SQLite is ready to serve
    d = {k: v for k, v in d.items() if k not in _DB_INTERNAL and v is not None}
    return d


def _counter_increments(retry_attempt, available) -> tuple[int, int]:
    """Return (total_tests, total_success) increments for one persisted result.

    Counter definition for the lifetime totals: a test is a FINAL result
    record. Retry attempts are stored as separate records for diagnosis and
    never contribute to the per-model totals. A test counts as successful when
    the endpoint was reachable (``available``), regardless of whether the
    benchmark itself completed.

    The runtime write path owns these counters. ``reconcile_model_state`` uses
    this same definition only when it must create a state row for a model that
    has results but no row yet; existing rows keep their stored lifetime values
    so retention and restarts never shrink them.
    """
    if retry_attempt is not None:
        return 0, 0
    return 1, 1 if available else 0


# ── Schema ──────────────────────────────────────────────────────────────────

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS test_results (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    model_key               TEXT NOT NULL,
    provider                TEXT NOT NULL,
    ts_epoch                REAL NOT NULL,
    timestamp               TEXT NOT NULL,
    available               INTEGER NOT NULL,
    success                 INTEGER NOT NULL,
    ttft_ms                 REAL,
    tps                     REAL,
    itl_reliable            INTEGER DEFAULT 0,
    tpot_ms                 REAL,
    total_latency_ms        REAL,
    token_count             INTEGER,
    completion_tokens       INTEGER,
    reasoning_tokens        INTEGER,
    chunk_token_ratio       REAL,
    chunk_token_cv          REAL,
    chunk_token_max         INTEGER,
    finish_reason           TEXT,
    stall_count             INTEGER,
    hiccup_count            INTEGER,
    raw_max_itl_ms          REAL,
    raw_median_itl_ms       REAL,
    raw_avg_itl_ms          REAL,
    raw_p99_itl_ms          REAL,
    effective_median_itl_ms  REAL,
    effective_avg_itl_ms    REAL,
    effective_p99_itl_ms    REAL,
    effective_itl_tail_ratio REAL,
    effective_itl_tail_ratio_estimated INTEGER DEFAULT 0,
    network_rtt_ms          REAL,
    thinking_duration_ms    REAL,
    degraded                INTEGER DEFAULT 0,
    degraded_reason         TEXT,
    critical_metrics        TEXT,
    retry_attempt           INTEGER,
    retry_total             INTEGER,
    retry_count             INTEGER,
    error                   TEXT,
    error_trace             TEXT,
    test_type               TEXT DEFAULT 'benchmark',
    consistency_score       REAL,
    speed_score             REAL,
    stall_first_pct         REAL,
    stall_last_pct          REAL,
    stall_clusters          INTEGER DEFAULT 0,
    stall_ratio             REAL,
    network_jitter_ms       REAL,
    burst_arrivals          INTEGER,
    burst_arrival_pct       REAL,
    shrinkage_factor        REAL,
    frame_batch_pct         REAL,
    request_id              TEXT
);

CREATE INDEX IF NOT EXISTS idx_results_epoch ON test_results (ts_epoch);

CREATE TABLE IF NOT EXISTS model_state (
    model_key       TEXT PRIMARY KEY,
    status          TEXT NOT NULL DEFAULT 'unknown',
    degraded_source TEXT,
    degraded_since  REAL,
    uptime_pct      REAL,
    total_tests     INTEGER NOT NULL DEFAULT 0,
    total_success   INTEGER NOT NULL DEFAULT 0,
    first_ts_epoch  REAL,
    reliability_score REAL,
    trends_json     TEXT,
    archived        INTEGER NOT NULL DEFAULT 0,
    archived_by     TEXT,
    write_seq       INTEGER NOT NULL DEFAULT 0,
    updated_at      REAL
);

CREATE TABLE IF NOT EXISTS providers (
    name            TEXT PRIMARY KEY,
    api_url         TEXT,
    page_title      TEXT,
    logo_path       TEXT,
    last_fetched_at REAL,
    extra           TEXT
);

CREATE TABLE IF NOT EXISTS model_info (
    model_key       TEXT PRIMARY KEY,
    provider        TEXT NOT NULL,
    model_id        TEXT NOT NULL,
    display_name    TEXT,
    context_window  INTEGER,
    output_context  INTEGER,
    supports_cache  INTEGER,
    supports_vision INTEGER,
    supports_tools  INTEGER,
    supports_structured_output INTEGER,
    input_price     REAL,
    output_price    REAL,
    cache_price     REAL,
    description     TEXT,
    modalities      TEXT,
    tokenizer       TEXT,
    reasoning_price REAL,
    image_price     REAL,
    created         REAL,
    owner           TEXT,
    license         TEXT,
    thinking        TEXT,
    quantization    TEXT,
    served_by       TEXT,
    architecture    TEXT,
    param_count     TEXT,
    num_experts     INTEGER,
    num_experts_per_tok INTEGER,
    num_shared_experts  INTEGER,
    moe_intermediate_size INTEGER,
    last_fetched_at REAL,
    updated_at      REAL,
    fingerprint     TEXT,
    engine_version  TEXT,
    tensor_parallel INTEGER,
    served_model    TEXT,
    fp_server       TEXT,
    fp_features     TEXT
);

CREATE INDEX IF NOT EXISTS idx_model_info_provider ON model_info (provider);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint        TEXT PRIMARY KEY,
    p256dh          TEXT NOT NULL,
    auth            TEXT NOT NULL,
    client_id       TEXT NOT NULL,
    prefs           TEXT NOT NULL,
    created_at      REAL NOT NULL,
    last_active     REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_push_client ON push_subscriptions (client_id);

CREATE TABLE IF NOT EXISTS audit_results (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    model_key       TEXT NOT NULL,
    ts_epoch        REAL NOT NULL,
    passed          INTEGER NOT NULL,
    total           INTEGER NOT NULL,
    pass_rate       REAL NOT NULL,
    success         INTEGER NOT NULL DEFAULT 1,
    duration_ms     REAL,
    error           TEXT,
    suites_json     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_model_ts ON audit_results (model_key, ts_epoch DESC);
CREATE INDEX IF NOT EXISTS idx_audit_epoch ON audit_results (ts_epoch);

CREATE TABLE IF NOT EXISTS probe_results (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    model_key                   TEXT NOT NULL,
    ts_epoch                    REAL NOT NULL,
    provider                    TEXT NOT NULL,
    success                     INTEGER NOT NULL DEFAULT 0,
    supports_vision             INTEGER,
    supports_tools              INTEGER,
    supports_structured_output  INTEGER,
    supports_cache              INTEGER,
    thinking                    INTEGER,
    reasoning_field             TEXT,
    system_fingerprint          TEXT,
    served_by                   TEXT,
    engine_version              TEXT,
    tensor_parallel             INTEGER,
    served_model                TEXT,
    quantization                TEXT,
    fp_server                   TEXT,
    fp_features                 TEXT,
    error                       TEXT,
    duration_ms                 REAL,
    response_meta               TEXT
);

CREATE INDEX IF NOT EXISTS idx_probe_model_ts ON probe_results (model_key, ts_epoch DESC);
CREATE INDEX IF NOT EXISTS idx_probe_epoch ON probe_results (ts_epoch);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  REAL NOT NULL
);
"""

# Indexes no query plan chooses (V3 measured both against the live copy and the
# read shapes this module issues): they cost writes and disk without serving a
# plan. One declaration owns the end state; the boot repair, migration v37, and
# the scale-test generator all consume it instead of restating the list.
UNUSED_INDEXES = (
    "idx_results_provider_ts",
    "idx_results_model_ts",
)


def drop_unused_indexes(conn: sqlite3.Connection) -> None:
    """Drop every index in ``UNUSED_INDEXES``. Idempotent; safe on every boot.

    A recorded drop migration is one-shot, but an older schema (or a manual
    rebuild) can recreate the index after the ledger says otherwise. Running
    this on every boot and re-entrant init enforces the absence invariant, not
    a particular query plan.
    """
    for name in UNUSED_INDEXES:
        conn.execute(f"DROP INDEX IF EXISTS {name}")


# Durable per-model writer sequence, published by ``get_all_model_states()``
# (the startup loader that populates the cached model_state fields). A cache
# entry seeds its counter from this once, so a restart never restarts the
# ordering guard at 0 - the first post-restart write would be rejected by it.
_persisted_write_seq: dict[str, int] = {}


# ── Connection management ───────────────────────────────────────────────────

_write_conn: sqlite3.Connection | None = None
_write_lock = threading.RLock()
_READ_POOL_SIZE = 2
_read_pool: list[sqlite3.Connection] = []
_read_pool_lock = threading.Lock()
# Shutdown must stay bounded even if a writer is wedged. A lock wait longer
# than this is a bug, not a normal slow write.
_CLOSE_LOCK_TIMEOUT_SECS = 5.0


def _apply_pragmas(conn: sqlite3.Connection, *, read_only: bool = False, reduced: bool = False):
    """Set WAL mode, cache size, and busy timeout on a connection.

    read_only connections skip journal_mode/synchronous/wal_autocheckpoint (read-only).
    reduced=True uses smaller cache/mmap for transient resource pressure recovery.
    """
    if not read_only:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint = 5000")
    cache = -16384 if reduced else -131072
    mmap = 268435456 if reduced else 4294967296
    for sql in (
        f"PRAGMA cache_size = {cache}",
        f"PRAGMA mmap_size = {mmap}",
        "PRAGMA busy_timeout = 5000",
        "PRAGMA temp_store = MEMORY",
        "PRAGMA foreign_keys = ON",
    ):
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            if "foreign_keys" in sql or "busy_timeout" in sql:
                raise
            log.warning("PRAGMA failed (reduced=%s): %s", reduced, sql)


def init(db_path: Path | None = None):
    """Open the database, set PRAGMAs, create tables. Call once at startup.

    Re-entrant by contract: a second call releases the previous database
    first. Without that, the old write connection leaked and every pooled
    reader kept serving the old file while writes went to the new one.
    """
    global _write_conn, _db_path
    from backend import migrations

    path = db_path or SQLITE_PATH
    if _write_conn is not None or _read_pool:
        close()
    _db_path = path
    # A fresh database (or a test's re-init) must not inherit reservations or
    # writer-sequence seeds from the previous file.
    with _archiving_lock:
        _archiving_keys.clear()
    _persisted_write_seq.clear()
    path.parent.mkdir(parents=True, exist_ok=True)

    tmp = sqlite3.connect(str(path))
    cur = tmp.execute("PRAGMA page_size")
    current_ps = cur.fetchone()[0]
    if current_ps != _PAGE_SIZE:
        tmp.execute(f"PRAGMA page_size = {_PAGE_SIZE}")
        tmp.execute("VACUUM")
        log.info("VACUUMed database to apply page_size change: %d -> %d", current_ps, _PAGE_SIZE)
    _apply_pragmas(tmp)

    tmp.executescript(SCHEMA_SQL)
    migrations.run_migrations(tmp)
    # The write-ordering guard is unconditional in upsert_model_state: running
    # without the column would make every model_state write fail (or, worse,
    # tempt a silent fallback that keeps the race). Fail the boot instead.
    if "write_seq" not in migrations.table_columns(tmp, "model_state"):
        raise RuntimeError(
            "model_state.write_seq is missing after migrations - the write-ordering guard cannot run")
    # The drop migrations are one-shot; enforce the unused-index end state on
    # every boot so a database that recorded v33/v34 (or later recreated one)
    # converges without waiting for a new ledger version.
    drop_unused_indexes(tmp)
    tmp.commit()
    tmp.execute("PRAGMA optimize")
    tmp.close()

    _write_conn = sqlite3.connect(str(path), check_same_thread=False)
    _apply_pragmas(_write_conn)
    _write_conn.row_factory = sqlite3.Row
    log.info("Database initialized: %s (page_size=%d)", path, _PAGE_SIZE)


def close():
    """Close database connections cleanly. Call at shutdown.

    Bounded wait: a wedged writer must not hang shutdown forever. Reentrancy
    from a thread that already holds ``_write_lock`` is refused - RLock would
    otherwise let that thread close the connection mid-transaction and lose
    the pending writes.
    """
    global _write_conn
    is_owned = getattr(_write_lock, "_is_owned", None)
    if callable(is_owned) and is_owned():
        log_error("db.close: called while the write lock is already held by this thread - refusing to close mid-transaction")
        raise RuntimeError("db.close cannot run while the write lock is held by the caller")
    if not _write_lock.acquire(timeout=_CLOSE_LOCK_TIMEOUT_SECS):
        log_error(f"db.close: timed out after {_CLOSE_LOCK_TIMEOUT_SECS:.1f}s waiting for in-flight writes")
        raise RuntimeError("db.close timed out waiting for in-flight writes")
    try:
        if _write_conn:
            try:
                _write_conn.execute("PRAGMA optimize")
                _write_conn.close()
            except Exception as e:
                log_error("DB shutdown close failed", e)
            _write_conn = None
    finally:
        _write_lock.release()
    with _read_pool_lock:
        while _read_pool:
            conn = _read_pool.pop()
            try:
                conn.close()
            except Exception as e:
                log_error("DB read connection close failed", e)


def _read_conn() -> sqlite3.Connection:
    """Get a read connection from the persistent pool.

    Uses a small pool of long-lived connections. In WAL mode, readers never
    block writers and vice versa. Each connection gets a fresh snapshot by
    beginning a new transaction on first use after checkout.

    Validates pooled connections with a lightweight PRAGMA before returning
    them - broken connections (from disk I/O errors, etc.) are discarded
    and a fresh one is created.

    On I/O errors during new connection creation, retries once with reduced
    PRAGMA settings (smaller cache/mmap) to handle transient resource pressure.
    """
    with _read_pool_lock:
        while _read_pool:
            conn = _read_pool.pop()
            try:
                conn.execute("SELECT 1").fetchone()
                return conn
            except sqlite3.OperationalError:
                try:
                    conn.close()
                except Exception as e:
                    log_error("Failed to close broken read connection", e)
                continue
    for attempt in range(2):
        reduced = attempt > 0
        conn = None
        try:
            conn = sqlite3.connect(str(_db_path), check_same_thread=False)
            _apply_pragmas(conn, read_only=True, reduced=reduced)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.OperationalError:
            # conn is unbound when connect() itself raised; closing it blindly
            # masked the real "unable to open database file" with an
            # UnboundLocalError, so operators saw a syntax-level failure.
            if conn is not None:
                try:
                    conn.close()
                except Exception as e:
                    log_error("Failed to close failed read connection", e)
            if reduced:
                raise
            log.warning("Read connection failed with default PRAGMAs, retrying reduced")
    raise sqlite3.OperationalError("Read connection failed with reduced PRAGMAs")


def _return_read_conn(conn: sqlite3.Connection | None, *, discard: bool = False):
    """Return a read connection to the pool.

    If *discard* is True (or conn is None), the connection is closed instead
    of pooled - used when the connection hit an error and may be in a bad state.
    After ``close()`` (``_write_conn is None``) nothing is pooled either: a
    connection returned late would otherwise be served to the next ``init()``.
    """
    if conn is None:
        return
    if discard:
        try:
            conn.close()
        except Exception as e:
            log_error("Failed to close discarded read connection", e)
        return
    with _read_pool_lock:
        if _write_conn is not None and len(_read_pool) < _READ_POOL_SIZE:
            _read_pool.append(conn)
            return
    conn.close()


class _ReadConn:
    """Context manager for pooled read connections. Replaces try/finally boilerplate."""

    __slots__ = ("_conn", "_discard")

    def __init__(self, discard: bool = False):
        self._conn: sqlite3.Connection | None = None
        self._discard = discard

    def __enter__(self) -> sqlite3.Connection:
        self._conn = _read_conn()
        return self._conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        discard = self._discard or exc_type is not None
        _return_read_conn(self._conn, discard=discard)
        self._conn = None
        return False


# ── Write transaction boundaries ───────────────────────────────────────────


def _execute_write(sql: str, params=()) -> sqlite3.Cursor:
    """Execute one write statement, rolling back if it fails.

    A failed statement must never leave its implicit transaction open - a later
    unrelated commit() would publish a write the caller was told had failed.
    Callers hold ``_write_lock``.
    """
    if _write_conn is None:
        raise sqlite3.ProgrammingError("database write connection is closed")
    try:
        return _write_conn.execute(sql, params)
    except BaseException:
        _write_conn.rollback()
        raise


@contextlib.contextmanager
def _write_transaction():
    """One explicit transaction boundary per logical write.

    Commits on success and rolls back on any exception, including a failed
    ``commit()`` itself. SQLite raises on ``SQLITE_FULL``/``SQLITE_IOERR``/
    ``SQLITE_BUSY`` while leaving the transaction open; without the rollback
    the next commit (or an unrelated writer) would publish the "failed" rows,
    and a retried batch would duplicate them.
    Callers hold ``_write_lock`` so no other writer can join the transaction.
    """
    if _write_conn is None:
        raise sqlite3.ProgrammingError("database write connection is closed")
    try:
        yield _write_conn
        _write_conn.commit()
    except BaseException:
        _write_conn.rollback()
        raise


def _drain_outcome(fut: asyncio.Future):
    """Read an already-decided executor outcome without awaiting it again."""
    if fut.cancelled():  # pragma: no cover - shield prevents this
        return False
    exc = fut.exception()
    if exc is not None:
        log_error("Write failed while draining after cancellation", exc)
        return False
    return fut.result()


async def _await_write(fn, *args):
    """Run a blocking write in the executor without abandoning it on cancel.

    Returns ``(result, cancelled)``. The write always reaches its commit or
    rollback before this returns - cancellation cannot drop a batch that was
    already removed from the buffer. Callers decide how to handle a failed
    write and re-raise cancellation afterwards.

    Repeated cancellation cannot abandon the drain: every ``CancelledError`` is
    recorded and the drain is re-shielded on the same future, so a shutdown
    loop that cancels a task once per round still learns the durable outcome.
    The loop only re-arms while ``fut`` is pending, and the pending write is
    bounded by SQLite's own busy/statement timeout - no spin, no unbounded
    retry. Durable outcome decided, then cancellation propagates.
    """
    fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    cancelled = False
    while True:
        try:
            return await asyncio.shield(fut), cancelled
        except asyncio.CancelledError:
            cancelled = True
            if fut.done():
                # The durable outcome is already decided. Read it without
                # awaiting again, so a later cancellation cannot skip the
                # caller's re-queue / rollback path.
                return _drain_outcome(fut), cancelled
            # Still writing: re-shield the same future and keep waiting.
            continue
        except Exception as e:
            if cancelled:
                log_error("Write failed while draining after cancellation", e)
            else:
                log_error("Write failed", e)
            return False, cancelled


class _WriteFailedCancelled(Exception):
    """A durable write failed while the caller was being cancelled."""


def _snapshot_cache_entry(entry: dict) -> dict:
    """Snapshot per-result cache state so a rejected durable write can be undone.

    The shallow copy plus a copied recent_history is enough: record_result_async
    / record_retry_async only mutate the entry's own keys and append to the list.
    """
    snapshot = dict(entry)
    snapshot["recent_history"] = list(entry.get("recent_history", []))
    return snapshot


def _restore_cache_entry(entry: dict, snapshot: dict):
    """Roll the cache entry back to a pre-write snapshot.

    Invariant: durable state is authoritative. If SQLite rejected the result,
    the cache must not keep counters/status/history that claim it was recorded.
    """
    entry.clear()
    entry.update(snapshot)


def _bump_entry_versions(entry: dict):
    """Drop memoized derived answers after a durable data change.

    ``_scores_version`` gates the score, card-bucket and range memos
    (``_compute_available_ranges`` / ``_compute_history_ranges`` compare it),
    so one bump is what a changed history/start timestamp has to do - a caller
    that forgets it keeps serving an answer computed from data that is gone.
    """
    entry["_scores_version"] = entry.get("_scores_version", 0) + 1
    entry["_cached_scores"] = None
    entry["_card_buckets"] = None


# ── Test results: write ────────────────────────────────────────────────────

def insert_result(model_key: str, record: dict):
    """Insert a test result row. Must be called from thread executor.

    A failure rolls back the statement's transaction and re-raises: a result
    the caller was told failed must never be left for a later commit to publish.
    """
    if _write_conn is None:
        log_error(f"insert_result: DB write connection is None - result DROPPED for {model_key}")
        raise sqlite3.ProgrammingError("database write connection is closed")
    with _write_lock:
        _execute_write(_INSERT_SQL, _record_to_row(model_key, record))


def upsert_model_state(model_key: str, state_kwargs: dict):
    """Insert or update model state row. Must be called from thread executor.

    The ``archived``/``archived_by`` columns are intentionally excluded from
    the ON CONFLICT UPDATE SET - they are managed exclusively by
    ``set_archived()`` so test-result writes never clobber the archive state.

    ``write_seq`` is the per-model monotonic writer sequence (stamped by
    ``_build_state_kwargs`` from the cache entry). The ``WHERE`` clause makes
    the snapshot's sequence - not commit order - decide: a batch taken before a
    newer record can never overwrite what that newer record wrote, whichever
    transaction reaches SQLite first.
    """
    if _write_conn is None:
        log_error(f"upsert_model_state: DB write connection is None for {model_key}")
        raise sqlite3.ProgrammingError("database write connection is closed")
    now = time.time()
    tt = state_kwargs.get("total_tests", 0)
    ts_ok = state_kwargs.get("total_success", 0)
    seq = state_kwargs.get("write_seq", 0)
    with _write_lock:
        _execute_write(
            "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, uptime_pct, total_tests, total_success, first_ts_epoch, reliability_score, trends_json, archived, write_seq, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?) "
            "ON CONFLICT (model_key) DO UPDATE SET "
            "status = excluded.status, degraded_source = excluded.degraded_source, "
            "degraded_since = excluded.degraded_since, uptime_pct = excluded.uptime_pct, "
            "total_tests = excluded.total_tests, total_success = excluded.total_success, "
            "first_ts_epoch = CASE WHEN model_state.first_ts_epoch IS NULL "
            "OR model_state.first_ts_epoch <= 0 THEN excluded.first_ts_epoch "
            "ELSE model_state.first_ts_epoch END, "
            "reliability_score = COALESCE(excluded.reliability_score, model_state.reliability_score), "
            "trends_json = COALESCE(excluded.trends_json, model_state.trends_json), "
            "write_seq = excluded.write_seq, updated_at = excluded.updated_at "
            "WHERE excluded.write_seq >= model_state.write_seq",
            (model_key, state_kwargs["status"], state_kwargs.get("degraded_source"),
             state_kwargs.get("degraded_since"), state_kwargs.get("uptime_pct"), tt, ts_ok,
             state_kwargs.get("first_ts_epoch"), state_kwargs.get("reliability_score"),
             state_kwargs.get("trends_json"), seq, now),
        )


def set_archived(model_keys: set[str], archived: bool, source: str | None = None):
    """Set the archived flag for multiple models, persisting to SQLite.

    ``source`` records HOW the model was archived - ``'manual'`` (models.yaml
    directive) or ``'auto'`` (scheduler auto-archive) - into ``archived_by``.
    When unarchiving (``archived=False``), ``archived_by`` is always cleared
    regardless of the ``source`` argument.

    Creates model_state rows if they don't exist (with default status='unknown').
    Must be called from thread executor.
    """
    if not model_keys or _write_conn is None:
        return
    val = 1 if archived else 0
    src = source if archived else None
    with _write_lock, _write_transaction():
        _write_conn.executemany(
            "INSERT INTO model_state (model_key, archived, archived_by) VALUES (?, ?, ?) "
            "ON CONFLICT (model_key) DO UPDATE SET archived = excluded.archived, "
            "archived_by = excluded.archived_by",
            [(k, val, src) for k in model_keys],
        )


def load_all_archived() -> dict[str, str | None]:
    """Return {model_key: archived_by} for all archived=1 rows.

    ``archived_by`` is 'manual', 'auto', or None (rows archived before the
    source-tracking migration).  Must be called from thread executor.
    """
    with _ReadConn() as conn:
        return {r["model_key"]: r["archived_by"] for r in conn.execute(
            "SELECT model_key, archived_by FROM model_state WHERE archived = 1"
        ).fetchall()}


def prune_trailing_failures(model_keys: set[str]) -> dict[str, int]:
    """Delete trailing failed test_results after each model's last success.

    For each model, finds the most recent successful test (available=1 AND
    success=1) and deletes every test_result with a strictly later timestamp,
    trimming the final run of failures that preceded archiving while
    preserving the full successful history.  Models without any successful
    test are left untouched.

    Recalculates model_state status, degradation start, and uptime for affected
    models (lifetime counters are preserved, not recomputed) and syncs the
    in-memory model_cache so unarchiving later shows correct data immediately.
    Must be called from the thread executor.
    Returns {model_key: deleted_count}.
    """
    if not model_keys or _write_conn is None:
        return {}
    deleted: dict[str, int] = {}
    cutoffs: dict[str, float] = {}
    recompute: dict[str, tuple] = {}
    with _write_lock, _write_transaction():
        for mk in model_keys:
            row = _write_conn.execute(
                "SELECT MAX(ts_epoch) AS last_ts FROM test_results "
                "WHERE model_key = ? AND available = 1 AND success = 1",
                (mk,),
            ).fetchone()
            last_ts = row["last_ts"] if row else None
            if last_ts is None:
                continue
            cur = _write_conn.execute(
                "DELETE FROM test_results WHERE model_key = ? AND ts_epoch > ?",
                (mk, last_ts),
            )
            n = cur.rowcount
            if n:
                deleted[mk] = n
                cutoffs[mk] = last_ts
        if deleted:
            for mk in deleted:
                recompute[mk] = _recompute_model_state(mk, _write_conn)
    # Sync in-memory cache (safe: archived models have no concurrent writers)
    for mk, last_ts in cutoffs.items():
        _sync_cache_after_prune(mk, last_ts, recompute.get(mk))
        log.info("Pruned %d trailing failure(s) for archived model %s", deleted[mk], mk)
    return deleted


def _running_model_keys() -> set[str]:
    """Every model key currently dispatched or running for any test type.

    Read through the state module so a rebound set (tests, or a future
    lifecycle change) is still the one consulted at call time.
    """
    return st.running_tests | st.running_health | st.running_audit | st.running_probe


# ── Archive reservations ───────────────────────────────────────────────────
#
# One in-memory owner for "this key is being archived". The reservation is
# taken in a synchronous section *before* the barrier flush and cleared in
# ``finally``, so the scheduler cannot dispatch a test whose result would land
# after the prune. A reservation is not an archive: the archived projection is
# only published once the durable flag exists (at the end of ``archive_models``).
_archiving_keys: set[str] = set()
_archiving_lock = threading.Lock()


def is_archiving(model_key: str) -> bool:
    """True while ``archive_models`` holds a reservation for this model."""
    with _archiving_lock:
        return model_key in _archiving_keys


def _reserve_archiving(model_keys: set[str]) -> set[str]:
    """Reserve every key not already reserved and not currently running.

    Runs synchronously (no await) so the running-set check and the reservation
    are one atomic decision against dispatch. A key already reserved by another
    archive sequence is skipped: that sequence owns the outcome.
    """
    with _archiving_lock:
        keys = model_keys - _running_model_keys() - _archiving_keys
        _archiving_keys.update(keys)
        return keys


def _release_archiving(model_keys: set[str]) -> None:
    with _archiving_lock:
        _archiving_keys.difference_update(model_keys)


async def archive_models(model_keys, source: str) -> set[str]:
    """Archive models in one durable sequence: reserve, flush, prune, persist.

    The prune is a read-modify-write over durable rows, so every result
    accepted before this decision must be on disk first; a row still buffered
    lands afterwards with pre-prune counters. The prune also runs *before*
    ``set_archived``: if it fails, nothing is archived, so the next reload or
    scheduler cycle retries instead of leaving an archived-but-unpruned model
    whose trailing failures can never be removed.

    A test in flight is not a candidate: its result would land after the prune
    and never be re-pruned. The keys are therefore reserved *synchronously*
    before the barrier flush - a reserved key is excluded from dispatch
    (``scheduler._iter_undispatched_models``) - and then the busy check runs
    against live ``running_*`` sets. Re-checking only after the flush was the
    round-6 bug: a test dispatched inside that window was never seen. Deferring
    persists nothing, so a later call retries.

    Returns the keys that were archived (the caller updates in-memory state
    only for those).
    """
    if not model_keys:
        return set()
    keys = _reserve_archiving(set(model_keys))
    if not keys:
        return set()
    try:
        if write_batcher is not None and not await write_batcher.flush():
            st.log.warning("%s-archive deferred: write batcher flush failed", source)
            return set()
        # A direct ``run_test`` call (not the scheduler) can still start after
        # the reservation. It is not a candidate for this sequence either: its
        # result would land after the prune.
        deferred = keys & _running_model_keys()
        if deferred:
            _release_archiving(deferred)
            keys -= deferred
        if not keys:
            return set()
        try:
            await asyncio.to_thread(prune_trailing_failures, keys)
        except Exception as e:
            st.log_error(f"{source}-archive: trailing-failure prune failed; nothing archived", e)
            return set()
        try:
            await asyncio.to_thread(set_archived, keys, True, source)
        except Exception as e:
            st.log_error(f"{source}-archive: failed to persist archived state; nothing archived", e)
            return set()
        # Publish the archived projection only now that the durable flag exists,
        # and still before the reservation is released: the scheduler must never
        # see a window where the key is neither reserved nor archived. The
        # caller's own map update is idempotent.
        st._archived_model_keys.update(dict.fromkeys(sorted(keys), source))
        return keys
    finally:
        # Every exit - deferral, failure, cancellation - hands the keys back.
        _release_archiving(keys)


def _recompute_model_state(model_key: str, conn) -> tuple:
    """Recalculate model_state status, degradation start, and uptime.

    Lifetime counters are owned by the write path and are deliberately read
    back, not recomputed: pruning trailing failures (or any retention delete)
    must not shrink ``total_tests``/``total_success``. The stored values are
    returned so the in-memory cache keeps the same lifetime numbers.

    Uses SQL directly for uptime (not calc_uptime_pct) because the in-memory
    recent_history may still hold stale entries at call time.
    """
    # Called from migrations v30, which can run before v35 has added the
    # degraded_since column. Write it only when the column exists.
    from backend.migrations import table_columns

    stored = conn.execute(
        "SELECT total_tests, total_success FROM model_state WHERE model_key = ?",
        (model_key,),
    ).fetchone()
    total = stored[0] if stored else 0
    ok = stored[1] if stored else 0
    status, degraded_source = "unknown", None
    degraded_since = None
    for r in conn.execute(
        "SELECT test_type, available, degraded, retry_attempt, ts_epoch FROM test_results "
        "WHERE model_key = ? ORDER BY ts_epoch ASC, id ASC",
        (model_key,),
    ):
        old_status = status
        status, degraded_source = _derive_status_from_result(
            degraded_source,
            r["test_type"], bool(r["available"]), bool(r["degraded"]),
            r["retry_attempt"],
        )
        degraded_since = _replay_degraded_since(
            degraded_since, old_status, status, r["ts_epoch"]
        )
    w = c.uptime_window
    cutoff = time.time() - w
    urow = conn.execute(
        "SELECT SUM(available) AS ok, COUNT(*) AS total FROM test_results "
        "WHERE model_key = ? AND ts_epoch > ? AND retry_attempt IS NULL",
        (model_key, cutoff),
    ).fetchone()
    uptime = round(urow["ok"] * 100.0 / urow["total"], 1) if urow and urow["total"] else None
    sets = [
        "total_tests = ?", "total_success = ?", "status = ?",
        "degraded_source = ?", "uptime_pct = ?",
    ]
    params: list = [total, ok, status, degraded_source, uptime]
    if "degraded_since" in table_columns(conn, "model_state"):
        sets.append("degraded_since = ?")
        params.append(degraded_since)
    params.append(model_key)
    conn.execute(
        f"UPDATE model_state SET {', '.join(sets)} WHERE model_key = ?",
        params,
    )
    return total, ok, status, degraded_source, uptime, degraded_since


def _sync_cache_after_prune(model_key: str, cutoff_ts: float, recompute_info):
    """Sync in-memory model_cache after trailing failures were pruned from DB."""
    ce = model_cache.get(model_key)
    if ce is None:
        return
    # Filter recent_history to remove pruned entries
    rh = ce.get("recent_history", [])
    if rh:
        ce["recent_history"] = [
            r for r in rh
            if (r.get("ts_epoch") or r.get("_ts_epoch") or 0) <= cutoff_ts
        ]
    # Re-derive last_test from the durable row, not the trimmed recent_history
    # projection: cards/modal read the full last_test field set (timing detail,
    # critical_metrics, request_id), and recent_history now selects only the
    # columns its own consumers need.
    last_b = get_model_history(model_key, 1, test_type=TEST_BENCHMARK, finals_only=True)
    if last_b:
        ce["last_test"] = last_b[0]
        ce["last_benchmark_epoch"] = last_b[0].get("ts_epoch")
    else:
        ce["last_test"] = None
        ce["last_benchmark_epoch"] = None
    # last_success_test is at or before cutoff - unchanged
    # Re-derive health fields from pruned history
    health_rh = [r for r in ce["recent_history"] if r.get("test_type") == TEST_HEALTH]
    if health_rh:
        last_h = health_rh[-1]
        ce["last_health_epoch"] = last_h.get("ts_epoch") or last_h.get("_ts_epoch")
        ok_h = bool(last_h.get("available", False) and last_h.get("success", False))
        ce["last_health_success"] = ok_h
        ce["last_health_error"] = last_h.get("error") if not ok_h else None
        ce["last_health_ttft_ms"] = last_h.get("ttft_ms")
    else:
        ce["last_health_epoch"] = None
        ce["last_health_success"] = None
        ce["last_health_error"] = None
        ce["last_health_ttft_ms"] = None
    # Counters + status + uptime from DB recompute
    if recompute_info:
        total, ok, status, dsrc, uptime, degraded_since = recompute_info
        ce["total_tests"] = total
        ce["total_success"] = ok
        ce["status"] = status
        ce["degraded_source"] = dsrc
        ce["uptime_pct"] = uptime
        # The recompute is the owner of the outage start: replaying the
        # surviving rows can still leave a real degraded_since (a degraded
        # benchmark before the pruned failures). Unconditionally clearing it
        # made the cache disagree with model_state and lost recovery grounding.
        ce["degraded_since"] = degraded_since
    # Metric-level degradation tracking was set by the failures the prune
    # removed; the recompute does not model it, so it starts over.
    ce["tps_degraded_since"] = None
    ce["ttft_degraded_since"] = None
    # Recompute trends + reliability from pruned history. R's scope is every
    # final check that survived, the same list the persisted score uses.
    ce["trends"] = entry_trends(ce) or {}
    ce["reliability_score"] = compute_reliability_score(model_key)
    _bump_entry_versions(ce)


def commit():
    """Commit the current transaction. Must be called from thread executor."""
    with _write_lock:
        if _write_conn is None:
            log_error("commit: DB write connection is None")
            return
        _write_conn.commit()


def persist_trends(trends_map: dict[str, str], reliability_map: dict[str, float] | None = None):
    """Batch-update trends_json and optionally reliability_score in model_state.

    trends_map: {model_key: trends_json_string}
    reliability_map: {model_key: reliability_score} (optional)
    Must be called from thread executor.
    """
    if _write_conn is None or not trends_map:
        return
    with _write_lock, _write_transaction():
        for mk, tj in trends_map.items():
            _write_conn.execute(
                "UPDATE model_state SET trends_json = ? WHERE model_key = ?",
                (tj, mk),
            )
        if reliability_map:
            for mk, rs in reliability_map.items():
                _write_conn.execute(
                    "UPDATE model_state SET reliability_score = ? WHERE model_key = ?",
                    (rs, mk),
                )


# ── Test results: read ─────────────────────────────────────────────────────


def get_resume_attempt(model_key: str, max_age: float, test_type: str = TEST_BENCHMARK) -> int:
    """Return the 0-indexed attempt to resume from for an interrupted retry cycle.

    Returns 0 (start fresh) if the last record is a final result, if there are
    no records, or if the last retry is older than *max_age* seconds.  Returns
    the next attempt index (equal to retry_attempt of the last retry record)
    when a recent interrupted retry cycle is detected.

    Only considers retry records matching the given test_type.
    On transient DB errors (disk I/O, locked), logs a warning and returns 0
    so the test can proceed rather than being silently abandoned.
    """
    try:
        with _ReadConn() as conn:
            row = conn.execute(
                "SELECT MAX(ts_epoch) AS t FROM test_results "
                "WHERE model_key = ? AND retry_attempt IS NULL AND test_type = ?",
                (model_key, test_type),
            ).fetchone()
            last_final = row["t"] if row and row["t"] else 0

            row = conn.execute(
                "SELECT MAX(retry_attempt) AS ra, MAX(ts_epoch) AS t "
                "FROM test_results "
                "WHERE model_key = ? AND retry_attempt IS NOT NULL AND ts_epoch > ? AND test_type = ?",
                (model_key, last_final, test_type),
            ).fetchone()
            if not row or row["ra"] is None:
                return 0
            if row["t"] is not None and (time.time() - row["t"]) > max_age:
                return 0
            return row["ra"]
    except sqlite3.OperationalError as e:
        log.warning("get_resume_attempt DB error for %s (starting fresh): %s", model_key, e)
        return 0


def get_model_history(model_key: str, limit: int = 500,
                      test_type: str | None = None,
                      since: float | None = None,
                      until: float | None = None,
                      before: float | None = None,
                      before_id: int | None = None,
                      columns: tuple | None = None,
                      sort: str | None = None,
                      finals_only: bool = False) -> list[dict]:
    """Get recent test results for a model, newest-first by default.

    Filters: test_type, since (>=), until (<=), before (< for cursor pagination).
    The page cursor is composite: ``before`` is the last row's ts_epoch and
    ``before_id`` its row id. Rows sharing a timestamp are ordered by id, so
    ``(ts_epoch, id)`` is the only cursor that can paginate them without
    skipping or repeating. When only ``before`` is supplied the historical
    timestamp-only filter is kept. The predicate follows the time direction of
    ``sort`` so ascending and descending walks both work.
    columns selects specific columns; sort applies whitelist-validated ordering
    (dash-prefix for descending, e.g. '-tps'). finals_only excludes retry
    attempts - scores/trends/charts use it so partial retries cannot bias them;
    the history table leaves it False so retries stay visible.
    """
    order = parse_sort(sort) if sort else _DEFAULT_SORT
    ascending = "ts_epoch ASC" in order
    conditions = ["model_key = ?"]
    params: list = [model_key]
    if test_type:
        conditions.append("test_type = ?")
        params.append(test_type)
    if finals_only:
        conditions.append("retry_attempt IS NULL")
    if since is not None:
        conditions.append("ts_epoch >= ?")
        params.append(since)
    if until is not None:
        conditions.append("ts_epoch <= ?")
        params.append(until)
    if before is not None:
        if before_id is not None:
            if ascending:
                conditions.append("(ts_epoch > ? OR (ts_epoch = ? AND id > ?))")
            else:
                conditions.append("(ts_epoch < ? OR (ts_epoch = ? AND id < ?))")
            params.extend([before, before, before_id])
        else:
            conditions.append("ts_epoch > ?" if ascending else "ts_epoch < ?")
            params.append(before)
    where = " AND ".join(conditions)
    params.append(limit)
    select = ", ".join(columns) if columns else "*"
    keep_row_id = bool(columns) and "id" in columns
    with _ReadConn() as conn:
        rows = conn.execute(
            f"SELECT {select} FROM test_results WHERE {where} ORDER BY {order} LIMIT ?",
            params,
        ).fetchall()
        result = []
        for row in rows:
            item = _row_to_dict(row)
            if keep_row_id:
                # _row_to_dict strips the SQLite rowid as a DB-internal field.
                # History pagination needs it as a stable cursor for rows that
                # share ts_epoch, so re-expose it under an explicit name.
                item["row_id"] = row["id"]
            result.append(item)
        return result


def query_time_range(model_key: str, test_type: str, since: float,
                     until: float | None = None) -> tuple[float, float] | None:
    """Return (min_ts_epoch, max_ts_epoch) for a model's test results since `since`.
    If until is specified, only return results with ts_epoch <= until.
    Returns None if no results found."""
    until_clause = "AND ts_epoch <= ?" if until else ""
    until_args: tuple = (until,) if until else ()
    with _ReadConn() as conn:
        row = conn.execute(
            f"SELECT MIN(ts_epoch) AS mn, MAX(ts_epoch) AS mx "
            f"FROM test_results WHERE model_key = ? AND ts_epoch >= ? "
            f"AND test_type = ? AND retry_attempt IS NULL {until_clause}",
            (model_key, since, test_type, *until_args)).fetchone()
        if row and row["mn"] is not None and row["mx"] is not None:
            return (row["mn"], row["mx"])
        return None


def _sql_bucket_stats(row, prefix: str) -> dict | None:
    """Shape one modal SQL bucket metric with the shared aggregation policy.

    Centre is the arithmetic mean, band is the observed min/max, and every
    value is rounded by ``round_bucket_value`` so the RAM path emits the same
    numbers for the same records.
    """
    avg = row[prefix + "_avg"]
    if avg is None:
        return None
    return {
        "avg": round_bucket_value(avg),
        "band_low": round_bucket_value(row[prefix + "_band_low"]),
        "band_high": round_bucket_value(row[prefix + "_band_high"]),
    }


# SQL spelling of stats._cell_index(): a timestamp within a millionth of a cell
# origin belongs to that cell, so a value a few ulps below an integer (e.g.
# 699.9999995 at width 1) groups with cell 700 on both the RAM and the SQL
# path. One fragment for every bucketed/marker query - repeating the formula
# per query is how the two paths drifted in the first place. The tolerance is
# ``stats.CELL_SNAP`` (owned next to ``stats._cell_index``), not a second copy.
_SQL_CELL = "FLOOR(ts_epoch / ? + ?) * ?"


def _cell_params(bucket_width: float) -> tuple[float, float, float]:
    """Parameters for ``_SQL_CELL``: width, the shared snap tolerance, width."""
    return (bucket_width, stats.CELL_SNAP, bucket_width)


def _card_view_fields(view: str) -> tuple[str, ...]:
    """Metric field names for one card view.

    ``stats.CARD_VIEW_METRICS`` is the one owner: the RAM aggregator
    (``_aggregate_card_bucket``) and this SQL reader both build from it, so a
    view cannot contain different metrics depending on which path served it.
    The health view is deliberately absent from the stats map (card charts are
    benchmark-only), so its single field is declared here.
    """
    if view == "health":
        return ("ttft_ms",)
    return tuple(stats.CARD_VIEW_METRICS.get(view, stats.CARD_VIEW_METRICS["speed"]))


def query_bucketed_history(model_key: str, since: float, bucket_width: float,
                            test_type: str = "benchmark",
                            detail: str = "card",
                            view: str = "speed",
                            until: float | None = None) -> list[dict]:
    """SQL-based bucketed aggregation for ranges exceeding recent_history.

    One aggregation policy for every bucketed path (see
    ``stats.round_bucket_value``): the arithmetic mean is the centre and the
    observed minimum/maximum are the band (``*_band_low``/``*_band_high``).
    Values are rounded to the console's display precision in Python so the
    RAM and SQL paths emit identical numbers for the same records.
    detail: "card" (flat metrics) or "modal" (nested avg/band_low/band_high).
    view: a card view key owned by ``stats.CARD_VIEW_METRICS`` ("speed",
          "consistency", "scores"), plus the modal-only "health".
    until: optional upper bound on ts_epoch.
    Returns list of bucket dicts ordered by time ASC.
    """
    if bucket_width <= 0:
        return []
    until_clause = "AND ts_epoch <= ?" if until else ""
    until_args: tuple = (until,) if until else ()
    with _ReadConn() as conn:
        if detail == "card":
            base_cols = f"""
                {_SQL_CELL} AS bucket_ts,
                AVG(ts_epoch) AS ts,
                SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                COUNT(*) AS count"""
            # Same field list, same band rule as the RAM aggregator: scores are
            # a single composite value (no observed min/max band).
            fields = _card_view_fields(view)
            select_parts: list[str] = []
            aliases: list[str] = []
            for field in fields:
                select_parts.append(f"AVG({field}) AS {field}")
                aliases.append(field)
                if view != "scores":
                    select_parts.append(f"MIN({field}) AS {field}_band_low")
                    select_parts.append(f"MAX({field}) AS {field}_band_high")
                    aliases.extend((f"{field}_band_low", f"{field}_band_high"))
            extra = (", " + ", ".join(select_parts)) if select_parts else ""
            rows = conn.execute(f"""
                SELECT
                    {base_cols}
                    {extra}
                FROM test_results
                WHERE model_key = ? AND ts_epoch >= ? AND test_type = ? AND retry_attempt IS NULL
                    {until_clause}
                GROUP BY bucket_ts
                ORDER BY bucket_ts ASC
            """, (*_cell_params(bucket_width), model_key, since, test_type, *until_args)).fetchall()
            result = []
            for r in rows:
                b = {"bucket_ts": r["bucket_ts"], "ts": r["ts"],
                     "available_rate": r["available_rate"],
                     "degraded_rate": r["degraded_rate"],
                     "count": r["count"]}
                for alias in aliases:
                    b[alias] = round_bucket_value(r[alias])
                result.append(b)
            return result
        else:  # modal
            rows = conn.execute(f"""
                SELECT
                    {_SQL_CELL} AS bucket_ts,
                    AVG(ts_epoch) AS ts,
                    AVG(tps) AS tps_avg, MIN(tps) AS tps_band_low, MAX(tps) AS tps_band_high,
                    AVG(ttft_ms) AS ttft_ms_avg, MIN(ttft_ms) AS ttft_ms_band_low, MAX(ttft_ms) AS ttft_ms_band_high,
                    AVG(raw_p99_itl_ms) AS raw_p99_itl_ms_avg, MIN(raw_p99_itl_ms) AS raw_p99_itl_ms_band_low, MAX(raw_p99_itl_ms) AS raw_p99_itl_ms_band_high,
                    AVG(chunk_token_ratio) AS chunk_token_ratio_avg,
                    MIN(chunk_token_ratio) AS chunk_token_ratio_band_low,
                    MAX(chunk_token_ratio) AS chunk_token_ratio_band_high,
                    AVG(stall_count) AS stall_count_avg,
                    MIN(stall_count) AS stall_count_band_low,
                    MAX(stall_count) AS stall_count_band_high,
                    AVG(effective_itl_tail_ratio) AS effective_itl_tail_ratio_avg,
                    MIN(effective_itl_tail_ratio) AS effective_itl_tail_ratio_band_low,
                    MAX(effective_itl_tail_ratio) AS effective_itl_tail_ratio_band_high,
                    AVG(consistency_score) AS consistency_score_avg,
                    AVG(speed_score) AS speed_score_avg,
                    SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                    SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                    COUNT(*) AS count
                FROM test_results
                WHERE model_key = ? AND ts_epoch >= ? AND test_type = ? AND retry_attempt IS NULL
                    {until_clause}
                GROUP BY bucket_ts
                ORDER BY bucket_ts ASC
            """, (*_cell_params(bucket_width), model_key, since, test_type, *until_args)).fetchall()
            result = []
            for r in rows:
                bucket = {
                    "bucket_ts": r["bucket_ts"],
                    "ts": r["ts"],
                    "tps": _sql_bucket_stats(r, "tps"),
                    "ttft_ms": _sql_bucket_stats(r, "ttft_ms"),
                    "raw_p99_itl_ms": _sql_bucket_stats(r, "raw_p99_itl_ms"),
                    "chunk_token_ratio": _sql_bucket_stats(r, "chunk_token_ratio"),
                    "stall_count": _sql_bucket_stats(r, "stall_count"),
                    "effective_itl_tail_ratio": _sql_bucket_stats(r, "effective_itl_tail_ratio"),
                    "consistency_score": {"avg": round_bucket_value(r["consistency_score_avg"])} if r["consistency_score_avg"] is not None else None,
                    "speed_score": {"avg": round_bucket_value(r["speed_score_avg"])} if r["speed_score_avg"] is not None else None,
                    "available_rate": r["available_rate"],
                    "degraded_rate": r["degraded_rate"],
                    "count": r["count"],
                }
                result.append(bucket)
            return result


def query_bucketed_health(model_key: str, since: float, bucket_width: float,
                            flat: bool = False, until: float | None = None) -> list[dict]:
    """SQL-based bucketed aggregation for health check results.

    Same aggregation policy as the benchmark buckets: arithmetic mean centre,
    observed minimum/maximum band (``*_band_low``/``*_band_high``), rounded to
    the console's display precision.
    flat=True returns scalar ttft_ms with band_low/band_high fields.
    flat=False returns nested {avg, band_low, band_high} (for modal charts).
    until: optional upper bound on ts_epoch (reduces query for large ranges).
    """
    if bucket_width <= 0:
        return []
    until_clause = "AND ts_epoch <= ?" if until else ""
    until_args: tuple = (until,) if until else ()
    with _ReadConn() as conn:
        if flat:
            rows = conn.execute(f"""
                SELECT
                    {_SQL_CELL} AS bucket_ts,
                    AVG(ts_epoch) AS ts,
                    AVG(ttft_ms) AS ttft_ms,
                    MIN(ttft_ms) AS ttft_ms_band_low,
                    MAX(ttft_ms) AS ttft_ms_band_high,
                    SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                    COUNT(*) AS count
                FROM test_results
                WHERE model_key = ? AND ts_epoch >= ? AND test_type = 'health' AND retry_attempt IS NULL
                    {until_clause}
                GROUP BY bucket_ts
                ORDER BY bucket_ts ASC
            """, (*_cell_params(bucket_width), model_key, since, *until_args)).fetchall()
            return [
                {"bucket_ts": r["bucket_ts"], "ts": r["ts"],
                 "ttft_ms": round_bucket_value(r["ttft_ms"]),
                 "ttft_ms_band_low": round_bucket_value(r["ttft_ms_band_low"]),
                 "ttft_ms_band_high": round_bucket_value(r["ttft_ms_band_high"]),
                 "available_rate": r["available_rate"], "count": r["count"]}
                for r in rows
            ]
        rows = conn.execute(f"""
            SELECT
                {_SQL_CELL} AS bucket_ts,
                AVG(ts_epoch) AS ts,
                AVG(ttft_ms) AS ttft_ms_avg,
                MIN(ttft_ms) AS ttft_ms_band_low,
                MAX(ttft_ms) AS ttft_ms_band_high,
                SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                COUNT(*) AS count
            FROM test_results
            WHERE model_key = ? AND ts_epoch >= ? AND test_type = 'health' AND retry_attempt IS NULL
                {until_clause}
            GROUP BY bucket_ts
            ORDER BY bucket_ts ASC
        """, (*_cell_params(bucket_width), model_key, since, *until_args)).fetchall()
        return [
            {"bucket_ts": r["bucket_ts"], "ts": r["ts"],
             "ttft_ms": {
                 "avg": round_bucket_value(r["ttft_ms_avg"]),
                 "band_low": round_bucket_value(r["ttft_ms_band_low"]),
                 "band_high": round_bucket_value(r["ttft_ms_band_high"]),
             } if r["ttft_ms_avg"] is not None else None,
             "available_rate": r["available_rate"],
             "count": r["count"]}
            for r in rows
        ]


def query_markers_bucketed(model_key: str, test_type: str, since: float,
                           until: float, bucket_width: float) -> list[dict]:
    """Bucketed failure/degraded marker counts for cross-type chart overlay.

    Returns only buckets with failures or degraded results (HAVING clause).
    """
    if bucket_width <= 0 or not until:
        return []
    with _ReadConn() as conn:
        rows = conn.execute(f"""
            SELECT {_SQL_CELL} AS bucket_ts,
                   SUM(CASE WHEN NOT available THEN 1 ELSE 0 END) AS failure_count,
                   SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count
            FROM test_results
            WHERE model_key = ? AND ts_epoch >= ? AND ts_epoch <= ?
                  AND test_type = ? AND retry_attempt IS NULL
            GROUP BY bucket_ts
            HAVING failure_count > 0 OR degraded_count > 0
            ORDER BY bucket_ts ASC
        """, (*_cell_params(bucket_width), model_key, since, until, test_type)).fetchall()
        return [dict(r) for r in rows]


def query_bucketed_reliability(model_key: str, since: float, bucket_width: float,
                                until: float | None = None) -> list[dict]:
    """Exact per-cell counts of every final check (benchmark + health).

    The scores view's R is scoped to all final checks; this is the SQL half of
    that cell map (the RAM half is ``stats._cell_check_counts``). Counts are
    integers so reliability is computed from exact rates on both paths, and the
    cell grid is the shared ``_SQL_CELL``. Returns
    ``[{bucket_ts, count, available_count, degraded_count}]`` ordered by time.
    """
    if bucket_width <= 0:
        return []
    until_clause = "AND ts_epoch <= ?" if until else ""
    until_args: tuple = (until,) if until else ()
    with _ReadConn() as conn:
        rows = conn.execute(f"""
            SELECT {_SQL_CELL} AS bucket_ts,
                   COUNT(*) AS count,
                   SUM(CASE WHEN available THEN 1 ELSE 0 END) AS available_count,
                   SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count
            FROM test_results
            WHERE model_key = ? AND ts_epoch >= ? AND retry_attempt IS NULL
                {until_clause}
            GROUP BY bucket_ts
            ORDER BY bucket_ts ASC
        """, (*_cell_params(bucket_width), model_key, since, *until_args)).fetchall()
        return [dict(r) for r in rows]


def query_range_reliability(model_key: str, since: float,
                            until: float | None = None) -> dict:
    """Exact all-final counts for a range and the trend's 75/25 split.

    The response-level reliability score and its trend must describe every
    final check in the requested range. The record fetch behind the modal is
    capped at ``metrics.history_query_limit`` rows, so R used to be computed
    from the newest cap only (2600 finals scored as the newest 2000). One
    indexed scan returns the totals plus the two windows a trend needs, split
    by row number exactly like ``stats.compute_trends`` (first
    ``max(1, int(n * 3 / 4))`` rows, ordered by ``(ts_epoch, id)``).

    Returns ``{count, available, degraded, baseline: {...}, recent: {...}}``
    with integer counts; the caller owns the score formula.
    """
    until_clause = "AND ts_epoch <= ?" if until is not None else ""
    until_args: tuple = (until,) if until is not None else ()
    with _ReadConn() as conn:
        row = conn.execute(f"""
            WITH finals AS (
                SELECT COALESCE(available, 0) AS available,
                       COALESCE(degraded, 0) AS degraded,
                       ROW_NUMBER() OVER (ORDER BY ts_epoch ASC, id ASC) AS rn,
                       COUNT(*) OVER () AS n
                FROM test_results
                WHERE model_key = ? AND ts_epoch >= ? AND retry_attempt IS NULL
                    {until_clause}
            )
            SELECT
                COUNT(*) AS count,
                COALESCE(SUM(available), 0) AS available,
                COALESCE(SUM(degraded), 0) AS degraded,
                COALESCE(SUM(CASE WHEN rn <= MAX(1, n * 3 / 4) THEN 1 ELSE 0 END), 0) AS baseline_count,
                COALESCE(SUM(CASE WHEN rn <= MAX(1, n * 3 / 4) AND available THEN 1 ELSE 0 END), 0) AS baseline_available,
                COALESCE(SUM(CASE WHEN rn <= MAX(1, n * 3 / 4) AND degraded THEN 1 ELSE 0 END), 0) AS baseline_degraded,
                COALESCE(SUM(CASE WHEN rn > MAX(1, n * 3 / 4) THEN 1 ELSE 0 END), 0) AS recent_count,
                COALESCE(SUM(CASE WHEN rn > MAX(1, n * 3 / 4) AND available THEN 1 ELSE 0 END), 0) AS recent_available,
                COALESCE(SUM(CASE WHEN rn > MAX(1, n * 3 / 4) AND degraded THEN 1 ELSE 0 END), 0) AS recent_degraded
            FROM finals
        """, (model_key, since, *until_args)).fetchone()
    return {
        "count": int(row["count"]),
        "available": int(row["available"]),
        "degraded": int(row["degraded"]),
        "baseline": {
            "count": int(row["baseline_count"]),
            "available": int(row["baseline_available"]),
            "degraded": int(row["baseline_degraded"]),
        },
        "recent": {
            "count": int(row["recent_count"]),
            "available": int(row["recent_available"]),
            "degraded": int(row["recent_degraded"]),
        },
    }


def calc_uptime_pct(model_key: str, window: float | None = None, conn=None) -> float | None:
    """Compute rolling uptime percentage.

    Reads from model_cache recent_history when available (fast path).
    Falls back to SQL when the model isn't cached (startup, reconcile).
    """
    entry = model_cache.get(model_key)
    if entry:
        w = window if window is not None else c.uptime_window
        cutoff = time.time() - w
        rh = list(entry.get("recent_history", []))
        in_window = [r for r in rh if (r.get("ts_epoch") or 0) > cutoff and r.get("retry_attempt") is None]
        if not in_window:
            return None
        ok = sum(1 for r in in_window if r.get("available"))
        return round(ok * 100.0 / len(in_window), 1)

    # SQL fallback (startup / reconcile - model not yet in cache)
    if conn is None:
        return None
    w = window if window is not None else c.uptime_window
    cutoff = time.time() - w
    row = conn.execute(
        "SELECT SUM(available) AS ok, COUNT(*) AS total FROM test_results "
        "WHERE model_key = ? AND ts_epoch > ? AND retry_attempt IS NULL",
        (model_key, cutoff),
    ).fetchone()
    if not row or not row["total"]:
        return None
    return round(row["ok"] * 100.0 / row["total"], 1)


# ── Model state ────────────────────────────────────────────────────────────




def batch_sync_registry(entries: list[dict], providers_cfg: list[dict]):
    """Upsert provider and model_info rows for the entire registry in one transaction.

    Called via asyncio.to_thread() from config reload to ensure thread safety.
    Registry entries may include optional metadata fields (context_window,
    supports_vision, etc.) from models.yaml - these take precedence over
    API-fetched values since COALESCE keeps existing non-NULL values.
    """
    from backend.state import MODEL_INFO_FIELDS
    if _write_conn is None:
        return
    _META_COLS = sorted(MODEL_INFO_FIELDS - {"display_name"})
    with _write_lock, _write_transaction():
        provider_urls = {p.get("name"): p.get("provider_url") or p.get("api_url", "") for p in providers_cfg}
        for entry in entries:
            provider_name = entry["provider"]
            if provider_name in provider_urls:
                _write_conn.execute(
                    "INSERT INTO providers (name, api_url) VALUES (?, ?) "
                    "ON CONFLICT (name) DO UPDATE SET api_url = COALESCE(excluded.api_url, providers.api_url)",
                    (provider_name, provider_urls[provider_name]),
                )
            meta = {k: entry.get(k) for k in _META_COLS if entry.get(k) is not None}
            if meta:
                cols = ["model_key", "provider", "model_id", "display_name", *list(meta.keys()), "updated_at"]
                placeholders = ", ".join(["?"] * len(cols))
                col_str = ", ".join(cols)
                update_parts = [
                    "provider = excluded.provider",
                    "model_id = excluded.model_id",
                    "display_name = COALESCE(excluded.display_name, model_info.display_name)",
                    "updated_at = excluded.updated_at",
                ]
                for k in meta:
                    update_parts.append(f"{k} = COALESCE(excluded.{k}, model_info.{k})")
                update_str = ", ".join(update_parts)
                values = [entry["id"], provider_name, entry["model_id"], entry["name"]]
                values.extend(meta[k] for k in meta)
                values.append(time.time())
                _write_conn.execute(
                    f"INSERT INTO model_info ({col_str}) VALUES ({placeholders}) "
                    f"ON CONFLICT (model_key) DO UPDATE SET {update_str}",
                    values,
                )
            else:
                _write_conn.execute(
                    "INSERT INTO model_info (model_key, provider, model_id, display_name, updated_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (model_key) DO UPDATE SET "
                    "provider = excluded.provider, model_id = excluded.model_id, "
                    "display_name = COALESCE(excluded.display_name, model_info.display_name), "
                    "updated_at = excluded.updated_at",
                    (entry["id"], provider_name, entry["model_id"], entry["name"], time.time()),
                )


def load_all_model_info() -> dict[str, dict]:
    """Load all model_info rows into a dict keyed by model_key.

    Only includes metadata fields (context_window, pricing, capabilities).
    Called at startup to populate model_info_cache.
    """
    from backend.state import MODEL_INFO_FIELDS, normalize_thinking
    with _ReadConn() as conn:
        rows = conn.execute("SELECT * FROM model_info").fetchall()
        result = {}
        _META = MODEL_INFO_FIELDS | {"last_fetched_at"}
        for row in rows:
            d = dict(row)
            mk = d.get("model_key")
            if not mk:
                continue
            info = {}
            for k in _META:
                v = d.get(k)
                if v is not None:
                    if k == "thinking":
                        v = normalize_thinking(v)
                    if v is not None:
                        info[k] = v
            if info:
                result[mk] = info
        return result


def update_model_info(model_key: str, info: dict, overwrite: bool = False):
    """Upsert metadata fields for a model_info row (thread-safe).

    Uses INSERT ... ON CONFLICT to handle models that don't yet have a
    model_info row (e.g. probe-only models not yet populated by model_info.py).

    overwrite=True:  unconditionally sets all provided fields (provider API - authoritative).
    overwrite=False: only fills NULL columns via COALESCE (HuggingFace - supplementary).
    Called via asyncio.to_thread() from model_info.py and scheduler.py.
    """
    from backend.state import MODEL_INFO_BOOL_FIELDS, MODEL_INFO_FIELDS
    if _write_conn is None or not info:
        return
    filtered = {k: v for k, v in info.items() if k in MODEL_INFO_FIELDS and v is not None}
    if not filtered:
        return
    provider = info.get("provider", "")
    model_id = info.get("model_id") or parse_model_key(model_key)[1]
    display_name = info.get("display_name", model_id)
    with _write_lock, _write_transaction():
        sets = []
        for k in filtered:
            if overwrite:
                sets.append(f"{k} = excluded.{k}")
            elif k in MODEL_INFO_BOOL_FIELDS:
                sets.append(f"{k} = COALESCE(NULLIF(model_info.{k}, 0), excluded.{k})")
            else:
                sets.append(f"{k} = COALESCE(model_info.{k}, excluded.{k})")
        cols = list(filtered.keys())
        sql = (
            f"INSERT INTO model_info (model_key, provider, model_id, display_name, {', '.join(cols)}, last_fetched_at, updated_at) "
            f"VALUES (?, ?, ?, ?, {', '.join('?' * len(cols))}, ?, ?) "
            f"ON CONFLICT (model_key) DO UPDATE SET {', '.join(sets)}, "
            f"last_fetched_at = excluded.last_fetched_at, updated_at = excluded.updated_at"
        )
        now = time.time()
        values = [model_key, provider, model_id, display_name, *list(filtered.values()), now, now]
        _write_conn.execute(sql, values)


def get_all_model_states() -> dict[str, dict]:
    """Get all model states as {model_key: {status, uptime_pct, ...}}.

    Also publishes each row's durable ``write_seq`` for the cache entries the
    startup loader builds next: a writer seeds its counter from it exactly once
    (``_seed_write_seq``), so the ordering guard survives a restart instead of
    rejecting the first post-restart result.
    """
    with _ReadConn() as conn:
        rows = conn.execute("SELECT * FROM model_state").fetchall()
        states = {r["model_key"]: dict(r) for r in rows}
    _persisted_write_seq.clear()
    _persisted_write_seq.update(
        {mk: int(row.get("write_seq") or 0) for mk, row in states.items()}
    )
    return states


# ── Startup bulk load ──────────────────────────────────────────────────────

def _model_keys_with_results(conn, cutoff: float | None = None) -> list[str]:
    """Model keys that have test_results rows (single owner for iteration).

    Shared by ``_load_all_last()`` and ``load_all_recent_history()`` so "which
    models to iterate" is defined in exactly one place. ``cutoff`` limits the
    list to models with rows at/after that epoch (recent-history window).
    """
    if cutoff is None:
        rows = conn.execute("SELECT DISTINCT model_key FROM test_results").fetchall()
    else:
        rows = conn.execute(
            "SELECT DISTINCT model_key FROM test_results WHERE ts_epoch >= ?",
            (cutoff,),
        ).fetchall()
    return [r["model_key"] for r in rows]


def _load_all_last(where_clause: str = "", params: tuple = ()) -> dict[str, dict]:
    """Get the most recent result per model with optional WHERE filter.

    One indexed ``ORDER BY ts_epoch DESC, id DESC LIMIT 1`` per model instead
    of a ``ROW_NUMBER()`` window over every row in the table. The id tie-break
    is preserved, so rows sharing a timestamp still resolve to the one inserted
    last. The old window also materialised an ``rn`` column that no consumer
    used.
    """
    condition = f"AND {where_clause}" if where_clause else ""
    result: dict[str, dict] = {}
    with _ReadConn() as conn:
        for model_key in _model_keys_with_results(conn):
            row = conn.execute(
                f"SELECT * FROM test_results WHERE model_key = ? {condition} "
                "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
                (model_key, *params),
            ).fetchone()
            if row is not None:
                result[model_key] = _row_to_dict(row)
    return result


def load_all_last_results() -> dict[str, dict]:
    """Get the most recent result per model in one query."""
    return _load_all_last()


def load_all_last_health_results() -> dict[str, dict]:
    """Get the most recent health check result per model."""
    return _load_all_last("test_type = ?", ('health',))


def load_all_last_benchmark_results() -> dict[str, dict]:
    """Get the most recent benchmark result per model."""
    return _load_all_last("test_type = ?", ('benchmark',))


def load_all_last_successful_benchmarks() -> dict[str, dict]:
    """Get the most recent successful *final* benchmark per model.

    A benchmark is successful only when it was both reachable and completed;
    reachability alone (available=1) is not enough. Retry attempts are
    diagnostics, not results: the runtime success slot is advanced by the final
    record only (``_should_retry``/``record_retry_async`` never touch it), so a
    loader that let an available+successful retry win would seed a restart with
    a ``last_success_test`` the running process could never produce.
    """
    return _load_all_last(
        "test_type = ? AND available = 1 AND success = 1 AND retry_attempt IS NULL",
        ('benchmark',),
    )


def load_all_last_successful_health_results() -> dict[str, dict]:
    """Get the most recent successful *final* health check per model.

    Same contract as the benchmark success slot: retry attempts never win it.
    """
    return _load_all_last(
        "test_type = ? AND available = 1 AND success = 1 AND retry_attempt IS NULL",
        ('health',),
    )


def load_all_recent_history(limit: int | None = None) -> dict[str, list[dict]]:
    """Get the last N test results per model (benchmarks + health).

    Includes all test types so recent_history covers the configured duration.
    Enforces both count cap and time window (recent_history_seconds).

    One indexed query per model (``model_key, ts_epoch DESC``) instead of a
    window function over every row in the window: SQLite never materialises
    the whole table to rank rows, and each model's rows are bounded by *limit*.
    Selects only ``_RECENT_HISTORY_COLS`` - the 52-column row dict (and its
    critical_metrics JSON decode) is not needed for in-memory consumers.
    """
    if limit is None:
        limit = _effective_history_cap()
    cutoff = time.time() - c.recent_history_seconds
    result: dict[str, list[dict]] = {}
    select = ", ".join(_RECENT_HISTORY_COLS)
    with _ReadConn() as conn:
        model_keys = _model_keys_with_results(conn, cutoff)
        for mk in model_keys:
            rows = conn.execute(
                f"SELECT {select} FROM test_results "
                "WHERE model_key = ? AND ts_epoch >= ? "
                "ORDER BY ts_epoch DESC, id DESC LIMIT ?",
                (mk, cutoff, limit),
            ).fetchall()
            # recent_history is oldest-first; the query walks newest-first.
            result[mk] = [_row_to_dict(r) for r in reversed(rows)]
    return result


# ── Retention ──────────────────────────────────────────────────────────────

# Archived models are retained history, not a live measurement stream: every
# age purge must skip them. One predicate, shared by the test/audit/probe
# purges, so no table can quietly outlive the exemption.
NOT_ARCHIVED_SQL = (
    "model_key NOT IN (SELECT model_key FROM model_state "
    "WHERE archived = 1 AND model_key IS NOT NULL)"
)


def delete_old_results(cutoff_epoch: float) -> int:
    """Delete live models' test results older than cutoff. Returns count deleted.

    Archived models are exempt: archiving exists to preserve their history, and
    purging it after ``metrics.retention_days`` defeated that. The authoritative
    ``model_state.archived`` predicate is used, not the in-memory dict, so a
    restart or an in-flight archive cannot change the answer.

    The durable rows own a model's start timestamp, so the in-memory projection
    is reconciled here: ``build_summary_response`` serves ``first_ts_epoch`` as
    ``data_start_epoch`` and both range helpers memoize from it, so a stale
    cached start kept offering ranges the retained rows no longer span until the
    next restart. A live model whose last row is purged gets ``first_ts_epoch =
    NULL`` instead of keeping a start that names no row; an archived model's
    oldest row survives, so its value is never rewritten.
    """
    if _write_conn is None:
        return 0
    with _write_lock, _write_transaction():
        cur = _write_conn.execute(
            f"DELETE FROM test_results WHERE ts_epoch < ? AND {NOT_ARCHIVED_SQL}",
            (cutoff_epoch,),
        )
        before = {r["model_key"]: r["first_ts_epoch"] for r in _write_conn.execute(
            "SELECT model_key, first_ts_epoch FROM model_state"
        ).fetchall()}
        # Re-derive first_ts_epoch from the oldest surviving result. The
        # ``<= 0`` arm repairs the legacy sentinel: an old writer stored 0 when
        # the start was unknown, and 0 reads as 1970 (every chart/history range
        # then fails its data_start check). Archived rows keep their oldest row,
        # so they are excluded from the rewrite.
        _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = ("
            "  SELECT MIN(ts_epoch) FROM test_results WHERE model_key = model_state.model_key"
            ") WHERE archived = 0"
            "  AND (first_ts_epoch IS NULL OR first_ts_epoch <= 0 OR first_ts_epoch < ?)"
            "  AND EXISTS (SELECT 1 FROM test_results WHERE model_key = model_state.model_key)",
            (cutoff_epoch,),
        )
        # A model with no surviving rows has no data start. Leaving the old
        # value advertised ranges for data that no longer exists (an empty
        # model kept ``data_start_epoch`` from before its purge).
        _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = NULL"
            " WHERE first_ts_epoch IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM test_results WHERE model_key = model_state.model_key)"
        )
        starts = {r["model_key"]: r["first_ts_epoch"] for r in _write_conn.execute(
            "SELECT model_key, first_ts_epoch FROM model_state"
        ).fetchall()}
        deleted = cur.rowcount
    changed = {mk: start for mk, start in starts.items() if before.get(mk) != start}
    synced = 0
    for mk, start in starts.items():
        ce = model_cache.get(mk)
        if ce is None or ce.get("first_ts_epoch") == start:
            continue
        ce["first_ts_epoch"] = start
        _bump_entry_versions(ce)
        synced += 1
    if deleted or changed or synced:
        invalidate_metrics_cache()
    return deleted


def delete_removed_entries(registered_model_keys: set[str], registered_provider_names: set[str]) -> dict:
    """Delete DB rows for models and providers no longer in the registry.

    Scans every per-model table for stale model keys and removes them from all
    such tables. A model may have rows in some tables but not others (e.g.
    after a partial cleanup), so the stale set is the union across all tables
    rather than trusting a single source. Returns counts of deleted rows.

    Each table contributes ``SELECT DISTINCT model_key`` (served by the table's
    model_key index, one pass, no per-row parameter comparison) and the
    difference is computed in Python. The SQL ``NOT IN (?, ... x registered)``
    form made the fact-table scan O(rows x registered models) and held the
    write lock for its whole duration; this stays O(rows) while the read and
    the deletes below still share one transaction, so the stale set cannot
    change between them.
    """
    if _write_conn is None:
        return {"models": 0, "results": 0, "providers": 0, "model_info": 0}
    with _write_lock, _write_transaction():
        observed: set[str] = set()
        for table in ("model_state", "model_info", "test_results", "audit_results", "probe_results"):
            rows = _write_conn.execute(f"SELECT DISTINCT model_key FROM {table}").fetchall()
            observed.update(row["model_key"] for row in rows if row["model_key"])
        stale = observed - registered_model_keys

        model_count = 0
        result_count = 0
        info_count = 0
        for k in stale:
            _write_conn.execute("DELETE FROM model_state WHERE model_key = ?", (k,))
            r = _write_conn.execute("DELETE FROM test_results WHERE model_key = ?", (k,))
            _write_conn.execute("DELETE FROM audit_results WHERE model_key = ?", (k,))
            _write_conn.execute("DELETE FROM probe_results WHERE model_key = ?", (k,))
            i = _write_conn.execute("DELETE FROM model_info WHERE model_key = ?", (k,))
            model_count += 1
            result_count += r.rowcount
            info_count += i.rowcount

        # Stale providers
        stale_providers = [row["name"] for row in
                           _write_conn.execute("SELECT name FROM providers").fetchall()
                           if row["name"] not in registered_provider_names]
        provider_count = 0
        for name in stale_providers:
            _write_conn.execute("DELETE FROM providers WHERE name = ?", (name,))
            provider_count += 1

        return {"models": model_count, "results": result_count, "providers": provider_count, "model_info": info_count}


def reconcile_model_state():
    """Derive model_state status and degradation state from actual test_results.

    Replays retained results in timestamp/id order so retry and
    degradation-source rules match runtime behavior exactly. The replay streams
    the cursor and retains only per-model derived state (constant memory).

    ``total_tests``/``total_success`` are lifetime counters owned by the write
    path: an existing row keeps its stored values, because retention deleting
    old rows must not shrink the model's recorded history. They are computed
    from the replay only when a model has results but no state row yet (the
    row is then created). ``degraded_since`` is replayed from the same rows so
    a restart cannot reinterpret an old successful benchmark as the outage
    start.
    Called at startup to prevent stale statuses from appearing.
    """
    if _write_conn is None:
        return

    # Replay is read-only: do it on a pooled reader, outside the write lock,
    # so startup does not block requests or writes while it runs. The write
    # lock is taken only for the model_state updates below.
    status_by_model: dict[str, tuple[str, str | None]] = {}
    degraded_since_by_model: dict[str, float | None] = {}
    totals_by_model: dict[str, tuple[int, int]] = {}
    with _ReadConn() as conn:
        for result in conn.execute("""
            SELECT model_key, test_type, available, degraded, retry_attempt, ts_epoch
            FROM test_results
            ORDER BY model_key ASC, ts_epoch ASC, id ASC
        """):
            model_key = result["model_key"]
            old_status, old_source = status_by_model.get(model_key, ("unknown", None))
            new_status, new_source = _derive_status_from_result(
                old_source,
                result["test_type"],
                bool(result["available"]),
                bool(result["degraded"]),
                result["retry_attempt"],
            )
            status_by_model[model_key] = (new_status, new_source)
            degraded_since_by_model[model_key] = _replay_degraded_since(
                degraded_since_by_model.get(model_key),
                old_status,
                new_status,
                result["ts_epoch"],
            )
            inc_tests, inc_success = _counter_increments(
                result["retry_attempt"], bool(result["available"])
            )
            total, success = totals_by_model.get(model_key, (0, 0))
            totals_by_model[model_key] = (total + inc_tests, success + inc_success)

    with _write_lock, _write_transaction():
        cur = _write_conn.execute("""
            UPDATE model_state SET status = 'unknown', degraded_source = NULL,
                                   degraded_since = NULL, uptime_pct = NULL
            WHERE model_key NOT IN (SELECT DISTINCT model_key FROM test_results)
        """)
        orphaned = cur.rowcount

        existing = {
            row["model_key"]
            for row in _write_conn.execute("SELECT model_key FROM model_state").fetchall()
        }
        reconciled = 0
        created = 0
        for model_key, (status, degraded_source) in status_by_model.items():
            degraded_since = degraded_since_by_model.get(model_key)
            uptime_pct = calc_uptime_pct(model_key, conn=_write_conn)
            if model_key in existing:
                cur = _write_conn.execute(
                    "UPDATE model_state SET status = ?, degraded_source = ?, degraded_since = ?, "
                    "uptime_pct = ? WHERE model_key = ?",
                    (status, degraded_source, degraded_since, uptime_pct, model_key),
                )
                reconciled += cur.rowcount
            else:
                # A model with results but no state row: the only case where
                # the counters are derived here instead of owned by the write
                # path. first_ts_epoch is filled by the backfill below.
                total, success = totals_by_model[model_key]
                _write_conn.execute(
                    "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, "
                    "uptime_pct, total_tests, total_success, first_ts_epoch, archived, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)",
                    (model_key, status, degraded_source, degraded_since, uptime_pct,
                     total, success, time.time()),
                )
                created += 1

        # Backfill the start timestamp. The durable rows own it, so this is a
        # repair, not an append-only fill: a value that names no surviving row
        # (a purge that ran before the start was reconciled, or the legacy 0
        # sentinel) converges on MIN(ts_epoch), and a model with no rows loses
        # its start instead of advertising ranges for data that is gone.
        cur = _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = sub.min_ts "
            "FROM (SELECT model_key, MIN(ts_epoch) AS min_ts FROM test_results GROUP BY model_key) sub "
            "WHERE model_state.model_key = sub.model_key "
            "AND (model_state.first_ts_epoch IS NULL OR model_state.first_ts_epoch != sub.min_ts)"
        )
        if cur.rowcount:
            log.info("Backfilled first_ts_epoch for %d models", cur.rowcount)
        cur = _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = NULL "
            "WHERE first_ts_epoch IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM test_results WHERE model_key = model_state.model_key)"
        )
        if cur.rowcount:
            log.info("Cleared first_ts_epoch for %d models with no retained rows", cur.rowcount)
    total = orphaned + reconciled + created
    if total:
        log.info("Reconciled %d model_state rows (%d orphaned, %d replayed, %d created)",
                 total, orphaned, reconciled, created)


# ── Provider metadata ──────────────────────────────────────────────────────

def upsert_provider(name: str, api_url: str | None = None, page_title: str | None = None,
                    logo_path: str | None = None, last_fetched_at: float | None = None, extra: dict | None = None):
    """Insert or update a provider row."""
    if _write_conn is None:
        return
    with _write_lock, _write_transaction():
        _write_conn.execute(
            "INSERT INTO providers (name, api_url, page_title, logo_path, last_fetched_at, extra) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (name) DO UPDATE SET "
            "api_url = COALESCE(excluded.api_url, providers.api_url), "
            "page_title = COALESCE(excluded.page_title, providers.page_title), "
            "logo_path = COALESCE(excluded.logo_path, providers.logo_path), "
            "last_fetched_at = COALESCE(excluded.last_fetched_at, providers.last_fetched_at), "
            "extra = COALESCE(excluded.extra, providers.extra)",
            (name, api_url, page_title, logo_path, last_fetched_at,
             orjson.dumps(extra).decode() if extra else None),
        )


def get_provider(name: str) -> dict | None:
    """Get a provider row by name."""
    with _ReadConn() as conn:
        row = conn.execute("SELECT * FROM providers WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None


def get_providers_batch(names: list[str]) -> dict[str, dict]:
    """Get multiple provider rows by name in a single query."""
    if not names:
        return {}
    with _ReadConn() as conn:
        placeholders = ",".join("?" * len(names))
        rows = conn.execute(f"SELECT * FROM providers WHERE name IN ({placeholders})", names).fetchall()
        return {row["name"]: dict(row) for row in rows}


def providers_needing_fetch(ttl_seconds: float) -> list[str]:
    """Return provider names where metadata is stale or missing.

    ``ttl_seconds`` is mandatory: the cache lifetime is owned by
    ``metrics.provider_fetch_ttl`` and every caller passes it, so no code
    default can silently disagree with the configured value.
    """
    cutoff = time.time() - ttl_seconds
    with _ReadConn() as conn:
        rows = conn.execute(
            "SELECT name FROM providers WHERE last_fetched_at IS NULL OR last_fetched_at < ?",
            (cutoff,),
        ).fetchall()
        return [r["name"] for r in rows]


# ── Async wrappers ─────────────────────────────────────────────────────────


def _effective_history_cap() -> int:
    """Compute recent_history cap to cover recent_history_seconds at both test intervals.

    Cap = (seconds / health_interval + seconds / benchmark_interval) * 1.2 buffer.
    """
    window = c.recent_history_seconds
    health_entries = window / max(c.health_interval, 1) if c.health_enabled else 0
    bench_entries = window / max(c.benchmark_interval, 1)
    return int((health_entries + bench_entries) * 1.2) or 1


def _extract_ts(record: dict) -> float:
    """Extract timestamp from a record dict, falling back to current time."""
    return float(record.get("_ts_epoch") or record.get("ts_epoch") or time.time())


def _append_history(entry, record):
    """Append a test record to recent_history with count + time cap enforcement."""
    entry["recent_history"].append(record)
    cap = _effective_history_cap()
    if len(entry["recent_history"]) > cap:
        entry["recent_history"] = entry["recent_history"][-cap:]
    # Trim records older than the configured window
    cutoff = time.time() - c.recent_history_seconds
    rh = entry["recent_history"]
    if rh:
        oldest = rh[0].get("ts_epoch", rh[0].get("_ts_epoch", 0))
        if oldest < cutoff:
            entry["recent_history"] = [r for r in rh if (r.get("ts_epoch") or r.get("_ts_epoch") or 0) >= cutoff]
    _bump_entry_versions(entry)


def _derive_status_from_result(
    old_degraded_source: str | None,
    test_type: str,
    available: bool,
    degraded: bool,
    retry_attempt: int | None = None,
) -> tuple[str, str | None]:
    """Derive (new_status, degraded_source) from a test result.

    Health checks cannot clear benchmark-owned degradation - a clean health success
    preserves a benchmark-owned degraded state. Retry records always set degraded
    status, except a health retry preserves an existing benchmark-owned source so a
    later health success doesn't incorrectly clear benchmark degradation.

    ``available`` is reachability, not benchmark success: a 200 response that
    produced only reasoning is reachable, so it must not become ``error``.
    """
    if retry_attempt is not None:
        if old_degraded_source == TEST_BENCHMARK and test_type == TEST_HEALTH:
            return "degraded", TEST_BENCHMARK
        return "degraded", test_type
    if test_type == TEST_HEALTH:
        benchmark_owns = old_degraded_source == TEST_BENCHMARK
        if available and not degraded:
            if benchmark_owns:
                return "degraded", TEST_BENCHMARK
            return "online", None
        if available and degraded:
            if benchmark_owns:
                return "degraded", TEST_BENCHMARK
            return "degraded", test_type
        if not available:
            if benchmark_owns:
                return "error", TEST_BENCHMARK
            return "error", None
    if available:
        return ("degraded", test_type) if degraded else ("online", None)
    return "error", None


def _status_change_event(old_status: str, new_status: str) -> str | None:
    """Map a status transition to a notification event name.

    error→degraded yields "recovered" (partial improvement triggers a
    partially_recovered notification). record_retry_async overrides this to
    "degraded" so retries that cause degradation always notify as degraded.
    """
    if old_status == new_status or old_status == "unknown":
        return None
    if new_status == "online":
        return "recovered"
    if new_status == "degraded":
        return "recovered" if old_status == "error" else "degraded"
    if new_status == "error":
        return "offline"
    return None


def _track_degraded_since(entry: dict, new_status: str, old_status: str) -> float | None:
    """Track degradation start time for recovery grounding. Returns degraded_since if recovered."""
    if new_status in ("error", "degraded") and old_status not in ("error", "degraded"):
        entry["degraded_since"] = time.time()
        return None
    if new_status == "online":
        ds = entry.get("degraded_since")
        entry["degraded_since"] = None
        return ds
    return None


def _replay_degraded_since(current: float | None, old_status: str,
                           new_status: str, ts: float) -> float | None:
    """Replay ``_track_degraded_since`` from persisted rows, using row time.

    The runtime version stamps ``time.time()``; a replay must use the result's
    own ``ts_epoch`` instead, so a restart reconstructs the outage start from
    the failure that began it. A failure enters the outage, a success clears
    it, and an unchanged error/degraded state keeps the start it already had.
    """
    if new_status in ("error", "degraded") and old_status not in ("error", "degraded"):
        return ts
    if new_status == "online":
        return None
    return current


def _known_ts(value) -> float | None:
    """Return a usable epoch timestamp, or None for a missing/poisoned value.

    ``0`` (and any non-positive value) has never been a real test timestamp: it
    is the sentinel an old writer minted when the first record was unknown. It
    must read as "unknown" so ``COALESCE`` can fill the real value later instead
    of pinning 1970 forever, which disabled every chart/history range.
    """
    if value is None:
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    return ts if ts > 0 else None


def _seed_write_seq(model_key: str, entry: dict) -> None:
    """Seed the cache entry's writer sequence from the durable value, once.

    ``get_all_model_states()`` publishes the persisted ``model_state.write_seq``;
    consuming it here keeps a restart from resetting the counter to 0, which
    would make the first post-restart result fail the ordering guard and be
    silently discarded by ``upsert_model_state``. A model added at runtime has
    no persisted row and legitimately starts at 0.
    """
    if "_write_seq" not in entry:
        entry["_write_seq"] = _persisted_write_seq.pop(model_key, 0)


def get_persisted_state(model_key: str) -> dict | None:
    """Read one model's durable state projection (None when no row exists).

    These are exactly the fields ``_build_state_kwargs`` stamps, so a cache
    entry that was recreated mid-process can adopt the row's view before it
    writes. One indexed primary-key lookup.
    """
    if _write_conn is None:
        return None
    with _ReadConn() as conn:
        row = conn.execute(
            "SELECT write_seq, status, degraded_source, degraded_since, "
            "total_tests, total_success, first_ts_epoch "
            "FROM model_state WHERE model_key = ?",
            (model_key,),
        ).fetchone()
    return dict(row) if row else None


async def _seed_entry_from_db(model_key: str, entry: dict) -> None:
    """Adopt the durable state row for a cache entry recreated mid-process.

    ``_seed_write_seq`` consumes the startup snapshot exactly once. An entry
    created later (cache cleanup, a registry reload, a test fixture) starts at
    0 while its ``model_state`` row can be far ahead. Restoring the sequence
    alone would let the next write through but stamp it with the recreated
    entry's lifetime counters (0 + 1, shrinking durable totals) and status
    ("unknown", losing the previous status the transition is measured from and
    the outage start). The row owns all of it, so the entry adopts the row
    before the write snapshot is stamped. Only the entry's zero sequence pays
    for the one indexed read; a genuinely new model has no row and still starts
    at 0. A row written before migration v36 has ``write_seq = 0`` and is still
    a real row: the sequence simply starts at 1 on this write.
    """
    if int(entry.get("_write_seq") or 0) != 0 or _write_conn is None:
        return
    try:
        persisted = await asyncio.to_thread(get_persisted_state, model_key)
    except Exception as e:
        log_error(f"_seed_entry_from_db: read failed for {model_key}", e)
        return
    if not persisted:
        return
    entry["_write_seq"] = int(persisted.get("write_seq") or 0)
    # Counters are lifetime values owned by the write path: a row can only be
    # ahead of an entry that has not written since it was created, and the
    # recorded totals must never shrink.
    entry["total_tests"] = max(
        int(entry.get("total_tests") or 0), int(persisted.get("total_tests") or 0)
    )
    entry["total_success"] = max(
        int(entry.get("total_success") or 0), int(persisted.get("total_success") or 0)
    )
    entry["status"] = persisted.get("status") or entry.get("status") or "unknown"
    entry["degraded_source"] = persisted.get("degraded_source")
    entry["degraded_since"] = persisted.get("degraded_since")
    start = _known_ts(persisted.get("first_ts_epoch"))
    if start is not None:
        entry["first_ts_epoch"] = start


def _next_write_seq(entry: dict) -> int:
    """Advance the per-model writer sequence for one accepted record."""
    seq = int(entry.get("_write_seq") or 0) + 1
    entry["_write_seq"] = seq
    return seq



def _build_state_kwargs(entry: dict, new_status: str, degraded_source: str | None,
                         uptime_pct: float | None,
                         first_ts_epoch: float | None = None) -> dict:
    """Build the state_kwargs dict for upsert_model_state (shared by record_result/retry).

    ``first_ts_epoch`` is the real timestamp or None - never a minted sentinel.
    ``upsert_model_state``'s COALESCE then keeps the existing real value and
    fills it on the next write when this one is unknown.

    ``write_seq`` comes from the cache entry (advanced by ``_next_write_seq``)
    and is restored with the entry if the durable write fails.
    """
    return {
        "status": new_status,
        "uptime_pct": uptime_pct,
        "total_tests": entry.get("total_tests", 0),
        "total_success": entry.get("total_success", 0),
        "first_ts_epoch": _known_ts(first_ts_epoch) or _known_ts(entry.get("first_ts_epoch")),
        "degraded_since": entry.get("degraded_since"),
        "reliability_score": entry.get("reliability_score"),
        "trends_json": _serialize_trends(entry.get("trends")),
        "degraded_source": degraded_source,
        "write_seq": int(entry.get("_write_seq") or 0),
    }


async def _persist_record(model_key: str, record: dict, state_kwargs: dict):
    """Shared persist logic: batcher or immediate write. Returns True on success.

    The insert and the model_state upsert share one transaction, and the
    executor write is awaited to completion even if the caller is cancelled.

    A batcher rejection means the durable store is at capacity: the row is not
    buffered, so it takes the synchronous path below. That either persists it
    now or reports the failure, and the caller rolls the cache back - published
    state can never claim a result the durable store refused.
    """
    if write_batcher is not None:
        status = write_batcher.add(model_key, record, state_kwargs)
        if status == "flush_now":
            create_task(write_batcher.flush(), name="write-batcher-flush")
        if status != "rejected":
            return True
    if _write_conn is None:
        log_error(f"_persist_record: DB write connection is None for {model_key}")
        return False
    def _write():
        with _write_lock, _write_transaction():
            insert_result(model_key, record)
            upsert_model_state(model_key, state_kwargs)
        return True
    try:
        ok, cancelled = await _await_write(_write)
    except Exception as e:
        log_error(f"_persist_record: write failed for {model_key}", e)
        return False
    if cancelled:
        if not ok:
            log_error(f"_persist_record: write failed while cancellation was pending for {model_key}")
            raise _WriteFailedCancelled
        raise asyncio.CancelledError from None
    return ok


# ── Write batcher: buffers SQLite writes, flushes periodically ──────────────

class WriteBatcher(PeriodicBatcher):
    """Buffers SQLite INSERT + upsert operations and flushes them in a single transaction.

    model_cache is updated immediately (hot reads must be fast).
    Only the SQLite persistence is deferred - flushed every `_flush_interval` seconds
    or when `_max_buffer` rows are buffered, whichever comes first.

    This dramatically reduces _write_lock contention at high volume: instead of
    N separate lock+INSERT+upsert+commit cycles, we do one lock+executemany+N-upserts+commit.

    Capacity is a hard bound: ``max_pending`` counts buffered rows plus the rows
    a flush has taken but not yet committed or restored. ``add()`` reports
    ``buffered``, ``flush_now`` or ``rejected``; a rejected row is never
    appended, so a persistent write failure cannot grow memory without limit.
    The caller (``_persist_record``) turns a rejection into a synchronous write,
    which either succeeds or fails the result and rolls the cache back.
    """

    def __init__(self, flush_interval: float = 2.0, max_buffer: int = 200,
                 max_pending: int | None = None):
        super().__init__(flush_interval)
        self._max_buffer = max_buffer
        # The flush trigger is the minimum capacity: a cap below it would
        # reject rows the trigger is meant to accept.
        self._max_pending = max(
            int(max_pending if max_pending is not None else max_buffer), max_buffer
        )
        self._rows: list[tuple[str, tuple, dict]] = []
        self._in_flight = 0
        self._buf_lock = threading.Lock()
        # One in-flight flush at a time. The take must be ordered with the
        # transaction: two overlapping flushes both hold a snapshot, and the
        # older batch can reach its (lock-serialized) transaction last,
        # overwriting model_state with pre-prune counters/status. asyncio.Lock
        # is not loop-bound until contention, so it can be created once here.
        self._flush_lock = asyncio.Lock()
        self._consecutive_failures = 0
        self._rejections = 0

    def add(self, model_key: str, record: dict, state_kwargs: dict) -> str:
        """Buffer a write. Called after cache has been updated.

        Returns ``flush_now`` when the buffer reached ``max_buffer``,
        ``buffered`` when it was accepted below the trigger, and ``rejected``
        when appending would exceed ``max_pending`` (nothing is appended).
        Thread-safe: protected by _buf_lock.
        """
        row = _record_to_row(model_key, record)
        with self._buf_lock:
            pending = len(self._rows) + self._in_flight
            if pending >= self._max_pending:
                self._rejections += 1
                # Every rejection is a lost-result signal. Log the first one
                # after a healthy period and then sparsely, so a persistent
                # outage stays visible without flooding the log per result.
                if self._rejections == 1 or self._rejections % 100 == 0:
                    log_error(
                        f"WriteBatcher: buffer at capacity ({pending}/{self._max_pending}) - "
                        f"rejected result for {model_key} ({self._rejections} rejected)"
                    )
                return "rejected"
            self._rows.append((model_key, row, state_kwargs))
            return "flush_now" if len(self._rows) >= self._max_buffer else "buffered"

    async def flush(self) -> bool:
        """Flush the buffer to SQLite in a single transaction.

        Returns True when the buffer is empty or the transaction committed,
        False when the write failed and the rows were restored. The snapshot
        (``FlushSnapshot``, shared with BroadcastBatcher) claims the buffer
        before the first await and restores it if this flush does not reach its
        commit point - the transaction commit - so a concurrent add is never
        lost and a cancelled flush hands its rows back. A failed write re-queues
        through the same restore path; a committed flush never replays (replay
        would duplicate rows).

        ``_flush_lock`` serializes overlapping callers (periodic loop,
        ``flush_now``, the archive barrier, ``stop()``): a waiting flush takes
        its own snapshot only after the previous one finished, so snapshot
        order equals commit order. An older batch can therefore never overwrite
        the model_state a newer one just committed.
        """
        async with self._flush_lock:
            with self.flush_snapshot(self._take_rows, self._requeue) as snap:
                batch = snap.items
                if not batch:
                    return True
                ok, cancelled = await _await_write(self._flush_batch, batch)
                if ok:
                    snap.commit()  # committed: restoring now would duplicate rows
                    with self._buf_lock:
                        self._in_flight -= len(batch)
                        self._consecutive_failures = 0
                        self._rejections = 0
                else:
                    snap.restore()
                if cancelled:
                    raise asyncio.CancelledError from None
                return ok

    def buffered_count(self) -> int:
        with self._buf_lock:
            return len(self._rows)

    def pending_count(self) -> int:
        """Buffered rows plus rows a flush has taken but not yet committed."""
        with self._buf_lock:
            return len(self._rows) + self._in_flight

    def is_saturated(self) -> bool:
        """True when ``add()`` would reject: the durable store is at capacity."""
        with self._buf_lock:
            return len(self._rows) + self._in_flight >= self._max_pending

    def _take_rows(self) -> list[tuple[str, tuple, dict]]:
        """Take the whole buffer; rows added during the flush land in the new one.

        The taken rows stay counted as pending until the flush commits or
        restores them, so capacity bounds the real outstanding work.
        """
        with self._buf_lock:
            batch, self._rows = self._rows, []
            self._in_flight += len(batch)
            return batch

    def _requeue(self, batch: list[tuple[str, tuple, dict]]):
        """Put a batch back after a failed flush, preserving ordering.

        Restored rows predate anything added while the flush was in flight, so
        they are prepended instead of appended. Appending reversed the buffer
        order and gave newer rows a lower SQLite id than the re-queued ones.
        """
        log_error(f"WriteBatcher: flush failed, {len(batch)} rows re-queued for retry")
        with self._buf_lock:
            self._in_flight -= len(batch)
            self._rows[:0] = batch
            self._consecutive_failures += 1
            if self._consecutive_failures >= 5:
                log.critical("WriteBatcher: %d consecutive flush failures, %d rows buffered - possible disk/SQLite issue",
                             self._consecutive_failures, len(self._rows))

    def _flush_batch(self, batch: list[tuple[str, tuple, dict]]) -> bool:
        """Execute batched writes under _write_lock. Must run in thread executor."""
        if _write_conn is None:
            log_error("WriteBatcher._flush_batch: DB write connection is None")
            return False
        try:
            with _write_lock, _write_transaction():
                _write_conn.executemany(_INSERT_SQL, [row for _, row, _ in batch])
                for model_key, _, skw in batch:
                    upsert_model_state(model_key, skw)
            return True
        except Exception as e:
            log_error("WriteBatcher._flush_batch error", e)
            return False


# Singleton - created in init(), started/stopped by main.py lifespan
write_batcher: WriteBatcher | None = None


async def record_result_async(model_key: str, record: dict, available: bool,
                               model_cache: dict) -> tuple[float | None, str | None, str | None, float | None]:
    """Full record_result flow: SQLite insert + cache update + uptime + model_state upsert.

    Returns (uptime_pct, status_changed, prev_status, degraded_since).
    """
    entry = model_cache.get(model_key)
    if not entry:
        log.warning("record_result_async: %s not in cache - result dropped", model_key)
        return None, None, None, None
    _seed_write_seq(model_key, entry)
    # An entry recreated after the startup load starts at 0 while its durable
    # row may be ahead; adopt it before the write snapshot is stamped, so a
    # failed write rolls back to the seeded value rather than to zero.
    await _seed_entry_from_db(model_key, entry)
    cache_snapshot = _snapshot_cache_entry(entry)

    old_status = entry["status"]
    old_degraded_source = entry.get("degraded_source")
    test_type = record.get("test_type", TEST_BENCHMARK)

    degraded = bool(record.get("degraded", False))
    new_status, degraded_source = _derive_status_from_result(
        old_degraded_source, test_type, available, degraded,
    )

    inc_tests, inc_success = _counter_increments(record.get("retry_attempt"), available)
    tt = entry.get("total_tests", 0) + inc_tests
    ts_ok = entry.get("total_success", 0) + inc_success

    ts = _extract_ts(record)
    record["ts_epoch"] = ts
    stripped = strip_internal(record)
    _append_history(entry, stripped)
    _next_write_seq(entry)
    entry["status"] = new_status
    entry["degraded_source"] = degraded_source
    entry["total_tests"] = tt
    entry["total_success"] = ts_ok
    if test_type == TEST_HEALTH:
        entry["testing_health"] = False
    else:
        entry["testing_benchmark"] = False

    uptime_pct = calc_uptime_pct(model_key)
    entry["uptime_pct"] = uptime_pct

    if _known_ts(entry.get("first_ts_epoch")) is None:
        entry["first_ts_epoch"] = ts

    if test_type == TEST_BENCHMARK:
        entry["last_test"] = stripped
        entry["last_benchmark_epoch"] = ts
        if available and record.get("success", False):
            entry["last_success_test"] = stripped
            entry["last_success_epoch"] = ts
        entry["reliability_score"] = compute_reliability_score(model_key)
        entry["trends"] = entry_trends(entry) or {}
    else:
        entry["last_health_epoch"] = ts
        entry["last_health_success"] = available and record.get("success", False)
        entry["last_health_error"] = record.get("error") if not (available and record.get("success", False)) else None
        entry["last_health_ttft_ms"] = record.get("ttft_ms")
        entry["last_health_request_id"] = record.get("request_id")
        if available and record.get("success", False):
            entry["last_health_success_epoch"] = ts

    _lt = entry.get("last_test") or {}
    if new_status == "error" and _lt.get("degraded"):
        entry["last_test"] = {**_lt, "degraded": False}

    degraded_since = _track_degraded_since(entry, new_status, old_status)

    status_changed = old_status != new_status
    invalidate_metrics_cache()
    if status_changed:
        update_healthy_model_count()

    state_kwargs = _build_state_kwargs(entry, new_status, degraded_source, uptime_pct, first_ts_epoch=ts)

    try:
        persisted = await _persist_record(model_key, record, state_kwargs)
    except _WriteFailedCancelled:
        _restore_cache_entry(entry, cache_snapshot)
        entry["testing_health" if test_type == TEST_HEALTH else "testing_benchmark"] = False
        invalidate_metrics_cache()
        update_healthy_model_count()
        log_error(f"record_result_async {model_key}: write failed during cancellation, cache rolled back")
        raise asyncio.CancelledError from None
    if not persisted:
        _restore_cache_entry(entry, cache_snapshot)
        entry["testing_health" if test_type == TEST_HEALTH else "testing_benchmark"] = False
        invalidate_metrics_cache()
        update_healthy_model_count()
        log_error(f"record_result_async {model_key}: write failed, cache rolled back")
        return None, None, None, None

    changed = _status_change_event(old_status, new_status)
    return uptime_pct, changed, old_status, degraded_since


async def record_retry_async(model_key: str, record: dict, model_cache: dict):
    """Insert a retry record and mark the model degraded until the final attempt resolves."""
    entry = model_cache.get(model_key)
    if not entry:
        log.warning("record_retry_async: %s not in cache", model_key)
        return None, None, None, None
    _seed_write_seq(model_key, entry)
    # An entry recreated after the startup load starts at 0 while its durable
    # row may be ahead; adopt it before the write snapshot is stamped, so a
    # failed write rolls back to the seeded value rather than to zero.
    await _seed_entry_from_db(model_key, entry)
    cache_snapshot = _snapshot_cache_entry(entry)

    old_status = entry["status"]
    test_type = record.get("test_type", TEST_BENCHMARK)
    new_status, degraded_source = _derive_status_from_result(
        entry.get("degraded_source"), test_type,
        bool(record.get("available")), bool(record.get("degraded")),
        record.get("retry_attempt"),
    )

    rec = dict(record)
    ts = _extract_ts(rec)
    rec["ts_epoch"] = ts
    stripped = strip_internal(rec)
    _append_history(entry, stripped)
    _next_write_seq(entry)
    entry["status"] = new_status
    entry["degraded_source"] = degraded_source
    inc_tests, inc_success = _counter_increments(rec.get("retry_attempt"), bool(rec.get("available")))
    entry["total_tests"] = entry.get("total_tests", 0) + inc_tests
    entry["total_success"] = entry.get("total_success", 0) + inc_success
    uptime_pct = calc_uptime_pct(model_key)
    entry["uptime_pct"] = uptime_pct
    # The retry path can be a brand-new model's first durable write, exactly
    # like record_result_async - it owns the start timestamp just the same.
    if _known_ts(entry.get("first_ts_epoch")) is None:
        entry["first_ts_epoch"] = ts
    if test_type == TEST_BENCHMARK:
        entry["last_test"] = stripped
        entry["last_benchmark_epoch"] = ts
        entry["reliability_score"] = compute_reliability_score(model_key)
        entry["trends"] = entry_trends(entry) or {}
    else:
        entry["last_health_epoch"] = ts
        entry["last_health_success"] = False
        entry["last_health_error"] = record.get("error")
        entry["last_health_ttft_ms"] = record.get("ttft_ms")
        entry["last_health_request_id"] = record.get("request_id")

    degraded_since = _track_degraded_since(entry, new_status, old_status)

    status_changed = old_status != new_status
    invalidate_metrics_cache()
    if status_changed:
        update_healthy_model_count()

    state_kwargs = _build_state_kwargs(entry, new_status, degraded_source, uptime_pct)

    try:
        persisted = await _persist_record(model_key, rec, state_kwargs)
    except _WriteFailedCancelled:
        _restore_cache_entry(entry, cache_snapshot)
        entry["testing_health" if test_type == TEST_HEALTH else "testing_benchmark"] = False
        invalidate_metrics_cache()
        update_healthy_model_count()
        log_error(f"record_retry_async {model_key}: write failed during cancellation, cache rolled back")
        raise asyncio.CancelledError from None
    if not persisted:
        _restore_cache_entry(entry, cache_snapshot)
        entry["testing_health" if test_type == TEST_HEALTH else "testing_benchmark"] = False
        invalidate_metrics_cache()
        update_healthy_model_count()
        log_error(f"record_retry_async {model_key}: write failed, cache rolled back")
        return None, None, None, None

    changed = _status_change_event(old_status, new_status)
    if record.get("retry_attempt") is not None and new_status == "degraded" and old_status not in ("unknown", "degraded"):
        changed = "degraded"
    return uptime_pct, changed, old_status, degraded_since


