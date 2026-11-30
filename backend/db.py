"""SQLite database layer - all persistence operations in one module.

Uses WAL mode for concurrent reads, single writer via asyncio.to_thread().
No other module should import sqlite3 directly.
"""

import asyncio
import contextlib
import math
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
    model_registry,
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


def _normalized_record(record: dict) -> dict:
    """Apply the canonical result validator before publishing one record.

    The streaming path builds results through ``make_result()`` (which already
    normalizes), but a retry record, an exception-built failure, and any future
    caller reach the writer directly. The validator is the one owner of the
    storable/serialisable contract: a provider-controlled integer outside the
    int64 range wedged SQLite and every later batch flush, a lone surrogate
    wedged orjson and made ``/api/metrics`` answer 500 for every client, and a
    20 MB string was stored and re-served. The import is local so ``db`` keeps
    its documented module dependencies.
    """
    from backend.streaming import normalize_result

    return normalize_result(record)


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
-- Query indexes are the migration v32 end state, owned here so a database
-- generated from SCHEMA_SQL (scripts/util/scale_test_db.py) plans exactly like
-- a booted one without running migrations. idx_results_model_type_ts carries
-- the (ts_epoch, id) cursor tiebreak (v38): the old 3-column shape left `id`
-- as the ascending implicit rowid, so SQLite could not serve the per-type
-- latest/history ORDER BY and fell back to the mixed index, reading and
-- discarding every row of the other test type.
CREATE INDEX IF NOT EXISTS idx_results_model_type_ts
    ON test_results (model_key, test_type, ts_epoch DESC, id DESC);
-- Serves the ascending replay/scan for one model without a temp B-tree.
CREATE INDEX IF NOT EXISTS idx_results_model_ts_asc
    ON test_results (model_key, ts_epoch);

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
    last_result_id  INTEGER,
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


# The per-type index end state: ``id DESC`` is the last key so the history
# cursor order ``(ts_epoch DESC, id DESC)`` is fully served by the index.
# Without it, `id` is the ascending implicit rowid, SQLite cannot serve the
# tiebreak, and every per-type read falls back to the mixed model/ts index,
# reading (and discarding) every row of the other test type.
TYPE_INDEX_NAME = "idx_results_model_type_ts"
TYPE_INDEX_COLUMNS = (
    ("model_key", 0),
    ("test_type", 0),
    ("ts_epoch", 1),
    ("id", 1),
)
_TYPE_INDEX_SQL = (
    f"CREATE INDEX {TYPE_INDEX_NAME} ON test_results "
    "(model_key, test_type, ts_epoch DESC, id DESC)"
)


def type_index_columns(conn: sqlite3.Connection) -> tuple[tuple[str, int], ...]:
    """Key columns of ``TYPE_INDEX_NAME`` as ``(name, desc)`` (empty if absent).

    ``PRAGMA index_xinfo`` row: seqno, cid, name, desc, coll, key. Only
    ``key = 1`` rows are the declared keys; the trailing rowid entry is the
    implicit auxiliary column, not part of the shape.
    """
    rows = conn.execute(f"PRAGMA index_xinfo({TYPE_INDEX_NAME})").fetchall()
    return tuple((row[2], row[3]) for row in rows if row[5])


def type_index_matches(conn: sqlite3.Connection) -> bool:
    return type_index_columns(conn) == TYPE_INDEX_COLUMNS


def ensure_type_index(conn: sqlite3.Connection) -> bool:
    """Converge ``idx_results_model_type_ts`` on the 4-column end state.

    Idempotent and cheap when the shape is already right (one PRAGMA), so the
    boot path never rebuilds the index SCHEMA_SQL or migration v38 just
    created. It exists because a recorded migration is one-shot: a database
    that recorded v38 while the old 3-column index was recreated by an older
    boot (or a manual rebuild) must converge on the next start. Returns True
    when the index was rebuilt.
    """
    if type_index_matches(conn):
        return False
    conn.execute(f"DROP INDEX IF EXISTS {TYPE_INDEX_NAME}")
    conn.execute(_TYPE_INDEX_SQL)
    return True


# ── Connection management ───────────────────────────────────────────────────

_write_conn: sqlite3.Connection | None = None
_write_lock = threading.RLock()
_READ_POOL_SIZE = 2
_read_pool: list[sqlite3.Connection] = []
_read_pool_lock = threading.Lock()
# Shutdown must stay bounded even if a writer is wedged. A lock wait longer
# than this is a bug, not a normal slow write.
_CLOSE_LOCK_TIMEOUT_SECS = 5.0

# ── WAL replacement guard ───────────────────────────────────────────────────
# SQLite keeps one WAL-index node per database file per *process* and frees it
# only when the last connection closes. If another process renames/deletes the
# -wal/-shm files (a direct DB client, a backup/restore, an out-of-namespace
# tool), existing connections keep reading the old files while every NEW
# connection in this process opens the new (empty) WAL through the stale shm
# header and short-reads frames: SQLITE_IOERR "disk I/O error". The pool then
# serves one coherent connection and fails every other read forever.
# Detect the replacement by file identity, checkpoint the orphaned WAL through
# the still-valid writer, then close every connection (so SQLite drops the
# stale node) and open one fresh generation.
_db_open_lock = threading.Lock()
_read_active = 0
_read_idle = threading.Condition(_read_pool_lock)
_recycling = False
_wal_identity: tuple | None = None
_pool_generation = 0


def _open_write_conn():
    """Open the one long-lived writer. The caller owns ``_write_lock``."""
    global _write_conn, _wal_identity
    conn = sqlite3.connect(str(_db_path), check_same_thread=False)
    _apply_pragmas(conn)
    conn.row_factory = sqlite3.Row
    _write_conn = conn
    _wal_identity = _wal_files_identity()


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


def _wal_files_identity() -> tuple:
    """(st_dev, st_ino) of the WAL and its shared-memory index per file.

    ``None`` means the file does not exist yet (the WAL is created on the
    first write), which is initialization, not replacement.
    """
    ident = []
    for suffix in ("-wal", "-shm"):
        try:
            st = os.stat(str(_db_path) + suffix)
            ident.append((st.st_dev, st.st_ino))
        except FileNotFoundError:
            ident.append(None)
    return tuple(ident)


def _wal_identity_changed(before: tuple | None, now: tuple) -> bool:
    """True when a file this process opened was replaced or removed.

    A file that appears for the first time is adopted: the WAL and its index
    are created lazily, so a missing-to-present transition is normal.
    """
    if before is None:
        return False
    return any(
        old is not None and new != old
        for old, new in zip(before, now, strict=True)
    )


def _merge_wal_identity(before: tuple | None, now: tuple) -> tuple:
    if before is None:
        return now
    return tuple(
        new if new is not None else old
        for old, new in zip(before, now, strict=True)
    )


def _reopen_after_wal_replacement():
    """Recover from -wal/-shm files replaced under the running process.

    Drains checked-out readers (SQLite frees its process-wide WAL-index node
    only at zero connections), checkpoints the orphaned WAL through the writer
    that still has it open, then closes every connection and opens one fresh
    generation. Bounded: a stuck reader defers recovery instead of blocking
    shutdown or a request forever.
    """
    global _wal_identity, _recycling, _pool_generation, _write_conn
    with _db_open_lock:
        now = _wal_files_identity()
        if not _wal_identity_changed(_wal_identity, now):
            _wal_identity = _merge_wal_identity(_wal_identity, now)
            return
        old_identity = _wal_identity
        _recycling = True
        try:
            with _read_pool_lock:
                deadline = time.monotonic() + _CLOSE_LOCK_TIMEOUT_SECS
                while _read_active:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        log.error(
                            "DB WAL files replaced but %d read connection(s) are still "
                            "checked out - recovery deferred", _read_active)
                        return
                    _read_idle.wait(remaining)
                while _read_pool:
                    conn = _read_pool.pop()
                    try:
                        conn.close()
                    except Exception as e:
                        log_error("Failed to close read connection during WAL recovery", e)
            with _write_lock:
                if _write_conn is None:
                    # close() won the race: never resurrect a writer for a
                    # database the process is shutting down.
                    return
                # The writer still holds the orphaned WAL: checkpoint it before
                # closing so results recorded after the replacement are kept.
                try:
                    _write_conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                except sqlite3.Error as e:
                    log.error("DB WAL checkpoint during recovery failed: %s", e)
                try:
                    _write_conn.close()
                except Exception as e:
                    log_error("Failed to close writer during WAL recovery", e)
                _write_conn = None
                _open_write_conn()
            _wal_identity = None
            _pool_generation += 1
            log.error(
                "DB WAL/SHM files were replaced by another process (was %r, now %r); "
                "checkpointed the orphaned WAL and reopened every connection",
                old_identity, now)
        finally:
            with _read_pool_lock:
                _recycling = False
                _read_idle.notify_all()


def _recover_if_wal_replaced():
    """Cheap checkout-time guard: recover when the WAL files changed identity."""
    global _wal_identity
    now = _wal_files_identity()
    before = _wal_identity
    if before is None:
        _wal_identity = now
        return
    if not _wal_identity_changed(before, now):
        _wal_identity = _merge_wal_identity(before, now)
        return
    _reopen_after_wal_replacement()


def init(db_path: Path | None = None):
    """Open the database, set PRAGMAs, create tables. Call once at startup.

    Re-entrant by contract: a second call releases the previous database
    first. Without that, the old write connection leaked and every pooled
    reader kept serving the old file while writes went to the new one.

    Holds ``_db_open_lock`` for the whole body, exactly like WAL recovery: the
    two are the only paths that replace the connection generation, and a
    reader that observed a replaced WAL during a re-init must not close and
    reopen the writer underneath it.
    """
    global _write_conn, _db_path, _wal_identity, _pool_generation
    from backend import migrations

    with _db_open_lock:
        path = db_path or SQLITE_PATH
        if _write_conn is not None or _read_pool:
            close()
        _db_path = path
        _wal_identity = None
        _pool_generation += 1
        # A fresh database (or a test's re-init) must not inherit archive
        # reservations from the previous file.
        with _archiving_lock:
            _archiving_keys.clear()
        path.parent.mkdir(parents=True, exist_ok=True)

        tmp = sqlite3.connect(str(path))
        current_ps = _apply_page_size(tmp)
        _apply_pragmas(tmp)

        tmp.executescript(SCHEMA_SQL)
        migrations.run_migrations(tmp)
        # The write-ordering guard is unconditional in upsert_model_state:
        # running without the column would make every model_state write fail
        # (or, worse, tempt a silent fallback that keeps the race). Fail the
        # boot instead.
        if "write_seq" not in migrations.table_columns(tmp, "model_state"):
            raise RuntimeError(
                "model_state.write_seq is missing after migrations - the write-ordering guard cannot run")
        # The drop migrations are one-shot; enforce the unused-index end state
        # on every boot so a database that recorded v33/v34 (or later recreated
        # one) converges without waiting for a new ledger version.
        drop_unused_indexes(tmp)
        # Same contract for the query indexes: the v38 ledger entry is
        # one-shot, and an older boot/manual rebuild can leave the 3-column
        # type index behind. One PRAGMA when the shape is right.
        if ensure_type_index(tmp):
            log.info("Rebuilt %s to the 4-column (ts_epoch DESC, id DESC) shape",
                     TYPE_INDEX_NAME)
        tmp.commit()
        tmp.execute("PRAGMA optimize")
        tmp.close()

        with _write_lock:
            _open_write_conn()
    log.info("Database initialized: %s (page_size=%d)", path, current_ps)


def _apply_page_size(conn: sqlite3.Connection) -> int:
    """Converge a database file on ``_PAGE_SIZE``; return the resulting value.

    ``page_size`` is only honoured before the first table is created or by the
    ``VACUUM`` that follows it, and SQLite ignores both while the file is in
    WAL mode. A database created by an older build is WAL on disk, so the old
    code re-ran a no-op ``VACUUM`` and logged the constant on every boot.
    Switch to the rollback journal, apply the size, vacuum, and let
    ``_apply_pragmas`` restore WAL. A second boot sees the target size and does
    nothing. A size that still does not apply is a boot failure, not a warning:
    every page-size assumption downstream would be false.
    """
    current = conn.execute("PRAGMA page_size").fetchone()[0]
    if current == _PAGE_SIZE:
        return current
    if conn.execute("PRAGMA page_count").fetchone()[0] > 0:
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(f"PRAGMA page_size = {_PAGE_SIZE}")
        conn.execute("VACUUM")
        vacuumed = True
    else:
        # Empty file: the pragma takes effect for the schema created next.
        conn.execute(f"PRAGMA page_size = {_PAGE_SIZE}")
        vacuumed = False
    applied = conn.execute("PRAGMA page_size").fetchone()[0]
    if applied != _PAGE_SIZE:
        raise RuntimeError(
            f"database page_size is {applied}; refusing to run with {_PAGE_SIZE} expected"
        )
    if vacuumed:
        log.info("VACUUMed database to apply page_size change: %d -> %d", current, applied)
    else:
        log.info("Database page_size set for a new database: %d -> %d", current, applied)
    return applied


def close():
    """Close database connections cleanly. Call at shutdown.

    Bounded wait: a wedged writer must not hang shutdown forever. Reentrancy
    from a thread that already holds ``_write_lock`` is refused - RLock would
    otherwise let that thread close the connection mid-transaction and lose
    the pending writes.
    """
    global _write_conn, _wal_identity, _pool_generation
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
        # A connection checked out before this close belongs to the old
        # generation: _return_read_conn closes it instead of pooling it.
        _wal_identity = None
        _pool_generation += 1


def _read_conn() -> sqlite3.Connection:
    """Get a read connection from the persistent pool.

    Uses a small pool of long-lived connections. In WAL mode, readers never
    block writers and vice versa. Each connection gets a fresh snapshot by
    beginning a new transaction on first use after checkout.

    Before checkout, detects -wal/-shm files replaced by another process and
    reopens the whole generation (see _reopen_after_wal_replacement). The
    ``SELECT 1`` validation cannot see that condition: it never touches the
    database or the WAL.

    On I/O errors during new connection creation, retries once with reduced
    PRAGMA settings (smaller cache/mmap) to handle transient resource pressure.
    """
    _recover_if_wal_replaced()
    with _read_pool_lock:
        while _recycling:
            _read_idle.wait()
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

    If *discard* is True, ``_recycling`` is in progress, or conn is None, the
    connection is closed instead of pooled - used when the connection hit an
    error and may be in a bad state, or when a WAL recovery must free every
    process-wide node. After ``close()`` (``_write_conn is None``) nothing is
    pooled either: a connection returned late would otherwise be served to the
    next ``init()``. A connection checked out before a reopen is discarded by
    ``_ReadConn`` through its generation tag.
    """
    if conn is None:
        return
    with _read_pool_lock:
        if (not discard and not _recycling and _write_conn is not None
                and len(_read_pool) < _READ_POOL_SIZE):
            _read_pool.append(conn)
            return
    try:
        conn.close()
    except Exception as e:
        log_error("Failed to close discarded read connection", e)


class _ReadConn:
    """Context manager for pooled read connections. Replaces try/finally boilerplate."""

    __slots__ = ("_conn", "_discard", "_gen")

    def __init__(self, discard: bool = False):
        self._conn: sqlite3.Connection | None = None
        self._discard = discard
        self._gen = 0

    def __enter__(self) -> sqlite3.Connection:
        # Capture the generation BEFORE checkout: a recovery that runs during
        # the checkout makes this connection belong to the old generation even
        # though it was just opened, and it must not be pooled into the new one.
        self._gen = _pool_generation
        self._conn = _read_conn()
        global _read_active
        with _read_pool_lock:
            _read_active += 1
        return self._conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        # A reopen while this connection was checked out makes it part of the
        # old generation: close it instead of pooling it into the new one.
        global _read_active
        discard = self._discard or exc_type is not None or self._gen != _pool_generation
        conn, self._conn = self._conn, None
        with _read_pool_lock:
            if _read_active > 0:
                _read_active -= 1
            _read_idle.notify_all()
        _return_read_conn(conn, discard=discard)
        if (isinstance(exc_val, sqlite3.OperationalError)
                and "disk I/O error" in str(exc_val)):
            # A replacement can land between the checkout identity check and
            # the query. Recover now so the next read is coherent; this one
            # still reports the error (the connection is already returned).
            try:
                _recover_if_wal_replaced()
            except Exception as e:
                log_error("WAL replacement recovery failed", e)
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


def _is_row_storage_error(exc: BaseException) -> bool:
    """True when one result row's values cannot be stored, not the store itself.

    The batch flusher isolates these (log + drop the row) and re-raises the
    rest, so an ``OperationalError``/closed-connection/failed-commit restores
    the whole batch for retry while a poisoned row cannot stop every later
    flush. sqlite3 reports an unusable bound value as ``InterfaceError``, a
    plain ``ProgrammingError`` ("Error binding parameter N"), ``DataError``, or
    a Python ``OverflowError`` for an integer outside int64.
    """
    if isinstance(exc, sqlite3.OperationalError):
        return False
    if isinstance(exc, sqlite3.ProgrammingError):
        return "binding parameter" in str(exc).lower()
    return isinstance(exc, (
        OverflowError, ValueError, TypeError, UnicodeError,
        sqlite3.InterfaceError, sqlite3.DataError, sqlite3.IntegrityError,
    ))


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


# The cache keys a result write owns. A failed write compensates only these:
# ``first_ts_epoch`` and ``_scores_version`` are also written by retention, a
# config reload trims history, and audits/probes own their epochs, so a
# whole-entry restore would revert work that committed while the write awaited.
_WRITE_OWNED_KEYS = frozenset({
    "_write_seq",
    "status",
    "degraded_source",
    "degraded_since",
    "total_tests",
    "total_success",
    "uptime_pct",
    "first_ts_epoch",
    "testing_health",
    "testing_benchmark",
    "last_test",
    "last_benchmark_epoch",
    "last_success_test",
    "last_success_epoch",
    "reliability_score",
    "trends",
    "last_health_epoch",
    "last_health_success",
    "last_health_error",
    "last_health_ttft_ms",
    "last_health_request_id",
    "last_health_success_epoch",
})


def _snapshot_cache_entry(entry: dict) -> dict:
    """Capture the entry's pre-write view before staging a result."""
    return dict(entry)


def _staged_cache_entry(entry: dict) -> dict:
    """Capture the write-owned values after staging and before the await."""
    return {key: entry.get(key) for key in _WRITE_OWNED_KEYS}


def _compensate_cache_entry(entry: dict, snapshot: dict, staged: dict, appended):
    """Undo this write's changes, per key, without clobbering other owners.

    Invariant: durable state is authoritative. If SQLite rejected the result,
    the cache must not keep counters/status/history claiming it was recorded.
    A whole-entry restore also reverts keys another owner changed while this
    write awaited (retention re-derives ``first_ts_epoch``/``_scores_version``,
    a reload trims history), so each write-owned key is restored only when this
    write changed it and its staged value is still current. The appended
    history record is removed by identity, preserving a concurrent append or
    trim. ``_scores_version`` never decreases: a memo-busting bump is harmless,
    a rewind would serve an answer computed from data that is gone.
    """
    for key in _WRITE_OWNED_KEYS:
        old = snapshot.get(key)
        staged_value = staged.get(key)
        if staged_value == old:
            continue
        if entry.get(key) != staged_value:
            continue
        entry[key] = old
    if appended is not None:
        entry["recent_history"] = [
            record for record in entry.get("recent_history", []) if record is not appended
        ]
    entry["_cached_scores"] = None
    entry["_card_buckets"] = None


def _rollback_failed_write(entry, snapshot, staged, appended, test_type):
    """Compensate a write the durable store rejected and end its test state.

    Shared by both record paths (immediate failure and a cancellation whose
    drain reported failure) so the compensation, the testing flag, and the
    cache/healthy-count invalidation cannot drift between them.
    """
    _compensate_cache_entry(entry, snapshot, staged, appended)
    entry["testing_health" if test_type == TEST_HEALTH else "testing_benchmark"] = False
    invalidate_metrics_cache()
    update_healthy_model_count()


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

def insert_result(model_key: str, record: dict) -> int:
    """Insert a test result row and return its id. Must run in thread executor.

    A failure rolls back the statement's transaction and re-raises: a result
    the caller was told failed must never be left for a later commit to publish.
    The returned row id is the model's exact replay watermark (stored in the
    same transaction by ``upsert_model_state``).
    """
    if _write_conn is None:
        log_error(f"insert_result: DB write connection is None - result DROPPED for {model_key}")
        raise sqlite3.ProgrammingError("database write connection is closed")
    with _write_lock:
        cur = _execute_write(_INSERT_SQL, _record_to_row(model_key, record))
        return int(cur.lastrowid)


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
    last_result_id = state_kwargs.get("last_result_id")
    with _write_lock:
        _execute_write(
            "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, uptime_pct, total_tests, total_success, first_ts_epoch, reliability_score, trends_json, archived, write_seq, last_result_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?) "
            "ON CONFLICT (model_key) DO UPDATE SET "
            "status = excluded.status, degraded_source = excluded.degraded_source, "
            "degraded_since = excluded.degraded_since, uptime_pct = excluded.uptime_pct, "
            "total_tests = excluded.total_tests, total_success = excluded.total_success, "
            "first_ts_epoch = CASE WHEN model_state.first_ts_epoch IS NULL "
            "OR model_state.first_ts_epoch <= 0 THEN excluded.first_ts_epoch "
            "ELSE model_state.first_ts_epoch END, "
            "reliability_score = COALESCE(excluded.reliability_score, model_state.reliability_score), "
            "trends_json = COALESCE(excluded.trends_json, model_state.trends_json), "
            "last_result_id = COALESCE(excluded.last_result_id, model_state.last_result_id), "
            "write_seq = excluded.write_seq, updated_at = excluded.updated_at "
            "WHERE excluded.write_seq >= model_state.write_seq",
            (model_key, state_kwargs["status"], state_kwargs.get("degraded_source"),
             state_kwargs.get("degraded_since"), state_kwargs.get("uptime_pct"), tt, ts_ok,
             state_kwargs.get("first_ts_epoch"), state_kwargs.get("reliability_score"),
             state_kwargs.get("trends_json"), seq, last_result_id, now),
        )


def set_archived(model_keys: set[str], archived: bool, source: str | None = None):
    """Set the archived flag for multiple models, persisting to SQLite.

    ``source`` records HOW the model was archived - ``'manual'`` (models.yaml
    directive) or ``'auto'`` (scheduler auto-archive) - into ``archived_by``.
    When unarchiving (``archived=False``), ``archived_by`` is always cleared
    regardless of the ``source`` argument.

    Creates model_state rows if they don't exist (with default status='unknown').
    Must be called from thread executor. The archive sequence itself uses
    ``prune_trailing_failures_and_set_archived`` so the flag shares the prune's
    transaction.
    """
    if not model_keys or _write_conn is None:
        return
    with _write_lock, _write_transaction():
        _set_archived_locked(model_keys, archived, source, _write_conn)


def _set_archived_locked(model_keys, archived: bool, source: str | None, conn):
    """Write the archived flag on a caller-owned transaction."""
    val = 1 if archived else 0
    src = source if archived else None
    conn.executemany(
        "INSERT INTO model_state (model_key, archived, archived_by) VALUES (?, ?, ?) "
        "ON CONFLICT (model_key) DO UPDATE SET archived = excluded.archived, "
        "archived_by = excluded.archived_by",
        [(k, val, src) for k in model_keys],
    )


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
    with _write_lock, _write_transaction():
        deleted, cutoffs, recompute = _prune_trailing_failures_locked(
            model_keys, _write_conn
        )
    _sync_after_prune(deleted, cutoffs, recompute)
    return deleted


def prune_trailing_failures_and_set_archived(model_keys, source: str) -> dict[str, int]:
    """Prune trailing failures and archive the same models in ONE transaction.

    Archiving is a durable decision with two effects: the trailing failures are
    replaced by the last success, and the model is marked archived. Two
    transactions let a failed or cancelled second step leave the first one
    committed - history deleted, model never archived - so the archive path
    spends one lock hold and one commit on both. The cache sync runs after the
    commit (it reads history and computes scores) and only when the whole unit
    succeeded. Must be called from the thread executor.
    """
    if not model_keys:
        return {}
    if _write_conn is None:
        # A no-op here would look like "nothing to prune" and let the caller
        # publish an archived projection the database never accepted.
        raise sqlite3.ProgrammingError("database write connection is closed")
    with _write_lock, _write_transaction():
        deleted, cutoffs, recompute = _prune_trailing_failures_locked(
            model_keys, _write_conn
        )
        _set_archived_locked(model_keys, True, source, _write_conn)
    _sync_after_prune(deleted, cutoffs, recompute)
    return deleted


def _prune_trailing_failures_locked(model_keys, conn) -> tuple[dict, dict, dict]:
    """Delete trailing failures and recompute state on a caller-owned transaction."""
    deleted: dict[str, int] = {}
    cutoffs: dict[str, float] = {}
    recompute: dict[str, tuple] = {}
    for mk in model_keys:
        row = conn.execute(
            "SELECT MAX(ts_epoch) AS last_ts FROM test_results "
            "WHERE model_key = ? AND available = 1 AND success = 1",
            (mk,),
        ).fetchone()
        last_ts = row["last_ts"] if row else None
        if last_ts is None:
            continue
        cur = conn.execute(
            "DELETE FROM test_results WHERE model_key = ? AND ts_epoch > ?",
            (mk, last_ts),
        )
        n = cur.rowcount
        if n:
            deleted[mk] = n
            cutoffs[mk] = last_ts
    for mk in deleted:
        recompute[mk] = _recompute_model_state(mk, conn)
    return deleted, cutoffs, recompute


def _sync_after_prune(deleted, cutoffs, recompute):
    """Sync in-memory cache after a committed prune (safe: archived models
    have no concurrent writers).

    A sync failure must not turn a committed prune+flag into "nothing
    archived": the durable decision already exists, and the next reload
    reconciles the cache. Each model is isolated and logged.
    """
    for mk, last_ts in cutoffs.items():
        try:
            _sync_cache_after_prune(mk, last_ts, recompute.get(mk))
        except Exception as e:
            log_error(f"Cache sync after pruning archived model {mk} failed", e)
            continue
        log.info("Pruned %d trailing failure(s) for archived model %s", deleted[mk], mk)


def load_all_archived() -> dict[str, str | None]:
    """Return {model_key: archived_by} for all archived=1 rows.

    ``archived_by`` is 'manual', 'auto', or None (rows archived before the
    source-tracking migration).  Must be called from thread executor.
    """
    with _ReadConn() as conn:
        return {r["model_key"]: r["archived_by"] for r in conn.execute(
            "SELECT model_key, archived_by FROM model_state WHERE archived = 1"
        ).fetchall()}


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
    """Archive models in one durable sequence: reserve, flush, prune+persist.

    The prune is a read-modify-write over durable rows, so every result
    accepted before this decision must be on disk first; a row still buffered
    lands afterwards with pre-prune counters. Pruning and persisting the flag
    are one transaction (``prune_trailing_failures_and_set_archived``): a
    failure or cancellation cannot leave the trailing failures deleted while
    the model stays live, so the next reload or scheduler cycle simply retries.

    A test in flight is not a candidate: its result would land after the prune
    and never be re-pruned. The keys are therefore reserved *synchronously*
    before the barrier flush - a reserved key is excluded from dispatch
    (``scheduler._iter_undispatched_models``) - and then the busy check runs
    against live ``running_*`` sets. Re-checking only after the flush was the
    round-6 bug: a test dispatched inside that window was never seen. Deferring
    persists nothing, so a later call retries.

    The durable call is drained with ``_await_write``: a cancellation waits
    for the transaction's commit or rollback before the reservation is released
    and before the cancellation propagates, so the worker can never outlive the
    in-memory "being archived" marker. The archived projection is published as
    soon as the commit is known and before the cancellation is re-raised.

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
        result, cancelled = await _await_write(
            prune_trailing_failures_and_set_archived, keys, source
        )
        if result is False:
            # _await_write already logged the exception. Nothing durable
            # changed: the transaction rolled back both effects.
            st.log_error(
                f"{source}-archive: trailing-failure prune / archived-state persist "
                "failed; nothing archived"
            )
            if cancelled:
                raise asyncio.CancelledError from None
            return set()
        # Publish the archived projection only now that the durable flag exists,
        # and still before the reservation is released: the scheduler must never
        # see a window where the key is neither reserved nor archived. A
        # cancellation delivered after the commit must not leave DB archived
        # and memory unset, so this runs before the cancellation is re-raised.
        st._archived_model_keys.update(dict.fromkeys(sorted(keys), source))
        if cancelled:
            raise asyncio.CancelledError from None
        return keys
    finally:
        # Every exit - deferral, failure, cancellation - hands the keys back,
        # and only after _await_write has drained any in-flight worker.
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
    last_result_id = None
    for r in conn.execute(
        "SELECT id, test_type, available, degraded, retry_attempt, ts_epoch FROM test_results "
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
        last_result_id = r["id"]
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
    if "last_result_id" in table_columns(conn, "model_state"):
        sets.append("last_result_id = ?")
        params.append(last_result_id)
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
    if _write_conn is None or not (trends_map or reliability_map):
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


def refresh_score_caches() -> int:
    """Recompute every cached model's scores after a score-config change.

    ``config.reload_config()`` is the only writer of ``c.color_thresholds``
    and the score weights. ``stats.refresh_entry_analysis`` is the one owner
    of the per-entry refresh; this function adds the durable half (persist the
    fresh R/trends) and one collection-cache invalidation. Invalidation alone
    leaves the badge, the chart line, and ``model_state`` describing different
    configs until the next result write.

    Returns the number of cache entries refreshed (0 when the cache is empty,
    e.g. the module-level ``reload_config()`` before startup).
    """
    if not model_cache:
        return 0
    from backend.stats import refresh_entry_analysis

    trends_map: dict[str, str] = {}
    reliability_map: dict[str, float] = {}
    for model_key, entry in list(model_cache.items()):
        # One owner for the per-entry analysis refresh; this function only adds
        # the durable half and the collection cache invalidation.
        refresh_entry_analysis(entry)
        serialized = _serialize_trends(entry.get("trends"))
        if serialized is not None:
            trends_map[model_key] = serialized
        if entry.get("reliability_score") is not None:
            reliability_map[model_key] = entry["reliability_score"]
    persist_trends(trends_map, reliability_map)
    invalidate_metrics_cache()
    return len(model_cache)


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
    timestamp-only filter is kept. ``before`` is direction-relative: it means
    *older than* for a descending (``-time``) page and *newer than* for an
    ascending (``time``) page, following the order the cursor was read in. The
    predicate follows the time direction of ``sort`` so ascending and
    descending walks both work.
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

# One bucket projection shared by the card and modal statements: the cell
# centre, the rate denominators, and the exact marker counts published beside
# the rounded rates (the marker numerator is the pre-rounding count, so a
# 1-in-2501 failure cannot vanish).
_BUCKET_RATE_COLS = f"""
                {_SQL_CELL} AS bucket_ts,
                AVG(ts_epoch) AS ts,
                SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                SUM(CASE WHEN available THEN 0 ELSE 1 END) AS failure_count,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count,
                COUNT(*) AS count"""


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
            base_cols = _BUCKET_RATE_COLS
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
                     "failure_count": r["failure_count"],
                     "degraded_count": r["degraded_count"],
                     "count": r["count"]}
                for alias in aliases:
                    b[alias] = round_bucket_value(r[alias])
                result.append(b)
            return result
        else:  # modal
            rows = conn.execute(f"""
                SELECT
                    {_BUCKET_RATE_COLS},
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
                    "failure_count": r["failure_count"],
                    "degraded_count": r["degraded_count"],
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
                    SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                    SUM(CASE WHEN available THEN 0 ELSE 1 END) AS failure_count,
                    SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count,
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
                 "available_rate": r["available_rate"],
                 "degraded_rate": r["degraded_rate"],
                 "failure_count": r["failure_count"],
                 "degraded_count": r["degraded_count"],
                 "count": r["count"]}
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
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                SUM(CASE WHEN available THEN 0 ELSE 1 END) AS failure_count,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count,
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
             "degraded_rate": r["degraded_rate"],
             "failure_count": r["failure_count"],
             "degraded_count": r["degraded_count"],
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


def _baseline_counts(conn, where: str, params: tuple, n: int, totals) -> dict:
    """Counts for the first ``max(1, n*3//4)`` finals in (ts_epoch, id) order.

    The trend's baseline window: the 75% split ``stats.compute_trends`` applies
    (including its floor of one). One boundary seek names the last baseline row,
    then one conditional aggregate counts the baseline; a window that is all
    baseline (n == 1) reuses the totals instead of reading the boundary.
    """
    k = max(1, n * 3 // 4)
    if k >= n:
        return {
            "count": n,
            "available": int(totals["available"]),
            "degraded": int(totals["degraded"]),
        }
    boundary = conn.execute(f"""
        SELECT ts_epoch, id FROM test_results {where}
        ORDER BY ts_epoch ASC, id ASC LIMIT 1 OFFSET ?
    """, (*params, k - 1)).fetchone()
    agg = conn.execute(f"""
        SELECT COUNT(*) AS count,
               COALESCE(SUM(CASE WHEN available THEN 1 ELSE 0 END), 0) AS available,
               COALESCE(SUM(CASE WHEN degraded THEN 1 ELSE 0 END), 0) AS degraded
        FROM test_results {where}
          AND (ts_epoch < ? OR (ts_epoch = ? AND id <= ?))
    """, (*params, boundary["ts_epoch"], boundary["ts_epoch"], boundary["id"])).fetchone()
    return {
        "count": int(agg["count"]),
        "available": int(agg["available"]),
        "degraded": int(agg["degraded"]),
    }


def query_range_reliability(model_key: str, since: float,
                            until: float | None = None) -> dict:
    """Exact all-final counts for a range and the trend's 75/25 split.

    The response-level reliability score and its trend must describe every
    final check in the requested range. The record fetch behind the modal is
    capped at ``metrics.history_query_limit`` rows, so R used to be computed
    from the newest cap only (2600 finals scored as the newest 2000).

    Two-step exact computation instead of ``ROW_NUMBER()`` over every row
    (which forced SQLite to sort the whole window through a temp B-tree - 19 ms
    at 18k finals, 82 ms at 76k):

    1. one aggregate over the indexed window gives the exact totals and the
       75/25 boundary row number ``k = max(1, n*3//4)``;
    2. the boundary row is read with ``ORDER BY (ts_epoch, id) LIMIT 1
       OFFSET k-1`` (one index seek), and the baseline is one conditional
       aggregate over ``(ts_epoch, id) <= boundary``. The recent window is
       totals - baseline.

    The ``(ts_epoch, id)`` tiebreak is the same order ``stats.compute_trends``
    uses, so a tie group straddling the boundary splits at exactly the row that
    order names. Counts are byte-identical to the window query (verified over
    tie/NULL/odd/all-fail fixtures), and unavailable/degraded records are
    counted, never filtered.

    Returns ``{count, available, degraded, first_ts, baseline: {...},
    recent: {...}}`` with integer counts; the caller owns the score formula.
    """
    until_clause = "AND ts_epoch <= ?" if until is not None else ""
    until_args: tuple = (until,) if until is not None else ()
    where = (
        "WHERE model_key = ? AND ts_epoch >= ? AND retry_attempt IS NULL "
        f"{until_clause}"
    )
    params = (model_key, since, *until_args)
    with _ReadConn() as conn:
        totals = conn.execute(f"""
            SELECT COUNT(*) AS count,
                   COALESCE(SUM(CASE WHEN available THEN 1 ELSE 0 END), 0) AS available,
                   COALESCE(SUM(CASE WHEN degraded THEN 1 ELSE 0 END), 0) AS degraded,
                   MIN(ts_epoch) AS first_ts
            FROM test_results {where}
        """, params).fetchone()
        n = int(totals["count"])
        baseline = (
            _baseline_counts(conn, where, params, n, totals)
            if n else {"count": 0, "available": 0, "degraded": 0}
        )
    return {
        "count": n,
        "available": int(totals["available"]),
        "degraded": int(totals["degraded"]),
        "first_ts": totals["first_ts"],
        "baseline": baseline,
        "recent": {
            "count": n - baseline["count"],
            "available": int(totals["available"]) - baseline["available"],
            "degraded": int(totals["degraded"]) - baseline["degraded"],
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

    The startup loader that builds cache entries from this map is also the
    owner of their ``_write_seq`` projection: it stamps the durable sequence
    onto each entry, so the ordering guard survives a restart. An entry built
    outside that loader stays unprojected and adopts the row on its first
    write (``_seed_entry_from_db``).
    """
    with _ReadConn() as conn:
        rows = conn.execute("SELECT * FROM model_state").fetchall()
        return {r["model_key"]: dict(r) for r in rows}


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


# One warning per process for an unusable archived-retention value (see
# archived_retention_cutoff); the scheduler calls it hourly.
_archived_retention_warned = False


def archived_retention_cutoff(now: float | None = None) -> float | None:
    """Epoch before which archived rows may be pruned, or None to keep them.

    ``metrics.archived_retention_days`` is the one policy for archived history:
    round 7 exempted archived models from ``retention_days`` (archiving exists
    to preserve history) but left the exemption unbounded, so an archived
    model's "All time" chart scanned forever. ``null`` (the default) keeps the
    round-7 behaviour; a positive day count bounds it. The key is required in
    ``app.yaml`` (``reload_config()`` always sets ``c.archived_retention_days``),
    so it is read directly - a missing attribute is a config bug that must fail
    loudly, not a silent "keep forever" default.

    A value whose day count or computed cutoff is not finite is treated as
    "keep forever" with one warning: ``1e308 * 86400`` overflows to ``inf`` and
    a ``-inf`` cutoff would prune *every* archived row, which is the one
    failure mode a retention bound must never have. A non-positive count is
    likewise ignored (a 0-day bound would mean "delete history").
    """
    global _archived_retention_warned
    days = c.archived_retention_days
    if days is None:
        return None
    try:
        days = float(days)
    except (TypeError, ValueError):
        if not _archived_retention_warned:
            _archived_retention_warned = True
            log.warning(
                "archived_retention_days is not a number (%r) - keeping archived history",
                days,
            )
        return None
    if not math.isfinite(days) or days <= 0:
        if not _archived_retention_warned:
            _archived_retention_warned = True
            log.warning(
                "archived_retention_days=%r is not a positive finite day count - "
                "keeping archived history", days,
            )
        return None
    cutoff = (time.time() if now is None else now) - days * 86400
    if not math.isfinite(cutoff):
        if not _archived_retention_warned:
            _archived_retention_warned = True
            log.warning(
                "archived_retention_days=%r overflows the epoch cutoff - "
                "keeping archived history", days,
            )
        return None
    return cutoff


def delete_old_results(cutoff_epoch: float,
                       archived_cutoff_epoch: float | None = None) -> int:
    """Delete live results older than cutoff, and archived rows past their bound.

    Live models keep ``metrics.retention_days``. Archived models are exempt
    from that window (archiving preserves history), but only up to
    ``metrics.archived_retention_days`` when it is configured; with the key
    unset/``null`` every archived row is retained, exactly as round 7 shipped.
    ``archived_cutoff_epoch`` overrides the configured cutoff for callers that
    already resolved one (tests); ``None`` resolves it here.

    The durable rows own a model's start timestamp, so the in-memory projection
    is reconciled here: ``build_summary_response`` serves ``first_ts_epoch`` as
    ``data_start_epoch`` and both range helpers memoize from it, so a stale
    cached start kept offering ranges the retained rows no longer span until the
    next restart. A model whose oldest surviving row moved gets the new
    ``MIN(ts_epoch)``; a model with no rows left gets ``NULL`` instead of a start
    that names nothing.
    """
    if _write_conn is None:
        return 0
    if archived_cutoff_epoch is None:
        archived_cutoff_epoch = archived_retention_cutoff()
    with _write_lock, _write_transaction():
        cur = _write_conn.execute(
            f"DELETE FROM test_results WHERE ts_epoch < ? AND {NOT_ARCHIVED_SQL}",
            (cutoff_epoch,),
        )
        deleted = cur.rowcount
        if archived_cutoff_epoch is not None:
            cur = _write_conn.execute(
                "DELETE FROM test_results WHERE ts_epoch < ? AND model_key IN ("
                "  SELECT model_key FROM model_state "
                "  WHERE archived = 1 AND model_key IS NOT NULL)",
                (archived_cutoff_epoch,),
            )
            deleted += cur.rowcount
        before = {r["model_key"]: r["first_ts_epoch"] for r in _write_conn.execute(
            "SELECT model_key, first_ts_epoch FROM model_state"
        ).fetchall()}
        # Re-derive the start from the oldest surviving result for EVERY model
        # whose value no longer names one - including an archived model whose
        # rows just crossed its retention bound. The ``<= 0`` arm repairs the
        # legacy sentinel: an old writer stored 0 when the start was unknown,
        # and 0 reads as 1970 (every chart/history range then fails its
        # data_start check).
        _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = sub.min_ts "
            "FROM (SELECT model_key, MIN(ts_epoch) AS min_ts FROM test_results "
            "      GROUP BY model_key) sub "
            "WHERE model_state.model_key = sub.model_key "
            "AND (model_state.first_ts_epoch IS NULL OR model_state.first_ts_epoch <= 0 "
            "     OR model_state.first_ts_epoch != sub.min_ts)"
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


def _replay_model_state(conn, model_key: str) -> tuple[str, str | None, float | None, int, int]:
    """Derive one model's status, source, outage start, and counters from rows.

    The exact runtime rules in ``(ts_epoch, id)`` order: retry attempts set
    degradation with the retry type as source, a later final result resolves it,
    and ``degraded_since`` is replayed so a restart cannot reinterpret an old
    successful benchmark as the outage start.
    """
    status, degraded_source = "unknown", None
    degraded_since = None
    total = success = 0
    for result in conn.execute(
        "SELECT test_type, available, degraded, retry_attempt, ts_epoch "
        "FROM test_results WHERE model_key = ? "
        "ORDER BY ts_epoch ASC, id ASC",
        (model_key,),
    ):
        old_status = status
        status, degraded_source = _derive_status_from_result(
            degraded_source,
            result["test_type"],
            bool(result["available"]),
            bool(result["degraded"]),
            result["retry_attempt"],
        )
        degraded_since = _replay_degraded_since(
            degraded_since, old_status, status, result["ts_epoch"],
        )
        inc_tests, inc_success = _counter_increments(
            result["retry_attempt"], bool(result["available"])
        )
        total += inc_tests
        success += inc_success
    return status, degraded_source, degraded_since, total, success


def _reconcile_read(conn, full: bool):
    """Read phase: decide trust, replay only models whose watermark moved.

    Returns ``(persisted, result_models, replay, starts, uptimes)``.
    Candidates are O(models): every state row plus every registered model. A
    model with results but no state row is a repair case (the write path stamps
    both in one transaction), so its discovery scan runs only for an explicit
    full repair or the first boot after migration v39 (no watermark anywhere).
    """
    replay: dict[str, tuple] = {}
    starts: dict[str, float] = {}
    uptimes: dict[str, float | None] = {}
    persisted: dict[str, dict] = {}
    result_models: list[str] = []
    for row in conn.execute(
        "SELECT model_key, last_result_id, first_ts_epoch, uptime_pct FROM model_state"
    ):
        persisted[row["model_key"]] = {
            "last_result_id": row["last_result_id"],
            "first_ts_epoch": row["first_ts_epoch"],
            "uptime_pct": row["uptime_pct"],
        }
    candidates = set(persisted)
    candidates.update(entry["id"] for entry in model_registry if entry.get("id"))
    repair_discovery = full or not any(
        state["last_result_id"] is not None for state in persisted.values()
    )
    if repair_discovery:
        for row in conn.execute("SELECT DISTINCT model_key FROM test_results"):
            candidates.add(row["model_key"])
    for model_key in candidates:
        latest = conn.execute(
            "SELECT id FROM test_results WHERE model_key = ? "
            "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
            (model_key,),
        ).fetchone()
        if latest is None:
            # No retained results: nothing to replay or measure. A state row
            # for this model is treated as orphaned below.
            continue
        result_models.append(model_key)
        latest_id = latest["id"]
        state = persisted.get(model_key)
        stored_id = state["last_result_id"] if state else None
        stale = (
            full
            or state is None
            or stored_id is None
            or int(stored_id) != int(latest_id)
        )
        if stale:
            status, degraded_source, degraded_since, total, success = (
                _replay_model_state(conn, model_key)
            )
            replay[model_key] = (
                status, degraded_source, degraded_since, total, success, latest_id,
            )
        first = conn.execute(
            "SELECT MIN(ts_epoch) AS mn FROM test_results WHERE model_key = ?",
            (model_key,),
        ).fetchone()
        if first and first["mn"] is not None:
            starts[model_key] = first["mn"]
        uptimes[model_key] = calc_uptime_pct(model_key, conn=conn)
    return persisted, result_models, replay, starts, uptimes


def _reconcile_write(persisted, result_models, replay, starts, uptimes):
    """Write phase: one transaction for orphans, replays, creates, refreshes.

    Existing rows keep their stored lifetime counters (the write path owns
    them); counters are derived from the replay only when a row is created.
    ``write_seq`` is not repaired here and is never claimed to be.
    """
    result_model_set = set(result_models)
    with _write_lock, _write_transaction():
        orphaned = 0
        for model_key, state in persisted.items():
            if model_key in result_model_set:
                continue
            if (state["last_result_id"] is None
                    and state["first_ts_epoch"] is None
                    and state["uptime_pct"] is None):
                continue
            cur = _write_conn.execute(
                "UPDATE model_state SET status = 'unknown', degraded_source = NULL, "
                "degraded_since = NULL, uptime_pct = NULL, last_result_id = NULL "
                "WHERE model_key = ?",
                (model_key,),
            )
            orphaned += cur.rowcount

        existing = {
            row["model_key"]
            for row in _write_conn.execute("SELECT model_key FROM model_state").fetchall()
        }
        reconciled = 0
        created = 0
        trusted = 0
        for model_key in result_models:
            state = persisted.get(model_key)
            start = starts.get(model_key)
            uptime_pct = uptimes.get(model_key)
            if model_key not in existing:
                status, degraded_source, degraded_since, total, success, latest_id = replay[model_key]
                _write_conn.execute(
                    "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, "
                    "uptime_pct, total_tests, total_success, first_ts_epoch, last_result_id, "
                    "archived, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                    (model_key, status, degraded_source, degraded_since, uptime_pct,
                     total, success, start, latest_id, time.time()),
                )
                created += 1
                continue
            if model_key in replay:
                status, degraded_source, degraded_since, _, _, latest_id = replay[model_key]
                _write_conn.execute(
                    "UPDATE model_state SET status = ?, degraded_source = ?, degraded_since = ?, "
                    "uptime_pct = ?, first_ts_epoch = ?, last_result_id = ? WHERE model_key = ?",
                    (status, degraded_source, degraded_since, uptime_pct, start,
                     latest_id, model_key),
                )
                reconciled += 1
                continue
            # Trusted watermark: keep the persisted status/source/outage start
            # (the write path owns them) and refresh only the bounded values
            # that move with the clock/retention.
            trusted += 1
            if (state is None
                    or state["uptime_pct"] != uptime_pct
                    or state["first_ts_epoch"] != start):
                _write_conn.execute(
                    "UPDATE model_state SET uptime_pct = ?, first_ts_epoch = ? "
                    "WHERE model_key = ?",
                    (uptime_pct, start, model_key),
                )
        # A model with no retained rows has no data start/summary either.
        cur = _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = NULL "
            "WHERE first_ts_epoch IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM test_results WHERE model_key = model_state.model_key)"
        )
        if cur.rowcount:
            log.info("Cleared first_ts_epoch for %d models with no retained rows", cur.rowcount)
    return orphaned, reconciled, created, trusted


def reconcile_model_state(full: bool = False):
    """Bring model_state status/degradation in line with actual test_results.

    The write path persists status, ``degraded_since``, uptime and a
    ``last_result_id`` watermark in the same transaction as every result, so
    an unconditional replay of the whole table on every boot was redundancy
    proportional to retained rows: 8 s at 200 models / 3.6M rows, ~3.5 min at
    the documented 5,000-model scale, before readiness.

    A model is replayed only when its durable state may be stale: no state
    row, no watermark (a database migrated to v39), or a watermark that does
    not name the newest ``(ts_epoch, id)`` result. Trusted models keep their
    persisted status/degraded_since; bounded uptime and ``first_ts_epoch`` are
    still re-derived for every model from the surviving rows (both are indexed
    reads, not a replay). ``full=True`` forces the replay for every model (the
    repair path; migration v39's first boot runs it implicitly because every
    watermark is NULL).

    Reads use a pooled reader (no write lock) and the write phase is one
    transaction, so startup neither blocks requests nor leaves a half-applied
    repair.
    """
    if _write_conn is None:
        return
    with _ReadConn() as conn:
        persisted, result_models, replay, starts, uptimes = _reconcile_read(conn, full)
    orphaned, reconciled, created, trusted = _reconcile_write(
        persisted, result_models, replay, starts, uptimes,
    )
    total = orphaned + reconciled + created
    if total or trusted:
        log.info(
            "Reconciled %d model_state rows (%d orphaned, %d replayed, %d created, "
            "%d trusted by watermark%s)",
            total, orphaned, reconciled, created, trusted,
            "" if not full else ", full repair",
        )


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


async def _seed_entry_from_db(model_key: str, entry: dict) -> bool:
    """Adopt the durable state row before a cache entry's first write.

    The presence of ``_write_seq`` is the projection marker. ``main._startup``
    stamps it from ``model_state`` when it builds the entry, and every entry
    this function adopts keeps it. An entry created later (cache cleanup, a
    registry reload, a test fixture) has no marker, so it reads the row before
    its first write: restoring only the sequence would let the write through
    but stamp the row with the recreated entry's lifetime counters (0 + 1,
    shrinking durable totals), status ("unknown"), and lost outage start. The
    row owns all of it.

    Returns False when the read could not be established after one retry. The
    caller must then fail the write before staging: a snapshot stamped without
    adoption is silently dropped by the ordering guard for as many writes as
    it takes the cache to catch up, so reporting success would be a lie. An
    absent row is a successful adoption of nothing: the entry starts at
    write_seq = 0 and its first write lands normally.
    """
    if "_write_seq" in entry:
        return True
    persisted = None
    for attempt in range(2):
        try:
            persisted = await asyncio.to_thread(get_persisted_state, model_key)
            break
        except Exception as e:
            if attempt == 0:
                log_error(
                    f"_seed_entry_from_db: read failed for {model_key} - retrying", e
                )
            else:
                log_error(
                    f"_seed_entry_from_db: adoption read failed for {model_key}; "
                    "write refused",
                    e,
                )
                return False
    if not persisted:
        entry["_write_seq"] = 0
        return True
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
    return True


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
            rid = insert_result(model_key, record)
            if rid is not None:
                state_kwargs["last_result_id"] = rid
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
        when the row cannot be built or appending would exceed ``max_pending``
        (nothing is appended). Thread-safe: protected by _buf_lock.

        ``_record_to_row`` runs before the lock and can raise for a
        provider-controlled value it cannot serialise (``critical_metrics`` is
        JSON-encoded here). A raise must not propagate out of ``add()``: the
        cache was already published, and the caller's only correct answer is
        the synchronous fallback, which fails the result and rolls the cache
        back instead of wedging every later flush with the same row.
        """
        try:
            row = _record_to_row(model_key, record)
        except (TypeError, ValueError, OverflowError, UnicodeError) as e:
            log_error(
                f"WriteBatcher: result for {model_key} cannot be converted to a row "
                f"({type(e).__name__}) - rejected"
            )
            return "rejected"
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
        """Execute batched writes under _write_lock. Must run in thread executor.

        Row isolation: one permanently unstorable row (a poisoned
        provider-controlled value that survived validation) is logged and
        dropped instead of failing the whole batch forever. A connection-level
        error (``OperationalError``, a closed database, a failed commit) still
        escapes to the ``except`` below, so the batch is restored and retried -
        only the row's own values can make a row unstoreable.
        """
        if _write_conn is None:
            log_error("WriteBatcher._flush_batch: DB write connection is None")
            return False
        dropped = 0
        try:
            with _write_lock, _write_transaction():
                for model_key, row, skw in batch:
                    try:
                        cur = _write_conn.execute(_INSERT_SQL, row)
                    except BaseException as e:
                        if not _is_row_storage_error(e):
                            raise
                        dropped += 1
                        log_error(
                            f"WriteBatcher: dropped unstorable result for {model_key} "
                            f"({type(e).__name__}): {e}"
                        )
                        continue
                    # The watermark and the result row land in one transaction,
                    # so the startup reconciler can trust this model's state.
                    if cur.lastrowid is not None:
                        skw["last_result_id"] = int(cur.lastrowid)
                    upsert_model_state(model_key, skw)
            if dropped:
                log_error(
                    f"WriteBatcher: {dropped} unstorable result(s) dropped in one flush; "
                    f"{len(batch) - dropped} healthy row(s) persisted"
                )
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
    # Normalize before the cache publish: the cache and the batched write are
    # two sinks for the same record, and a provider-controlled value that
    # SQLite/orjson cannot store (a 10**30 integer, a lone surrogate, a 20 MB
    # string) used to poison every later flush and every /api/metrics response.
    record = _normalized_record(record)
    # An entry recreated after the startup load is behind its durable row;
    # adopt it before the write snapshot is stamped, so a failed write rolls
    # back to the seeded value rather than to zero. A read that cannot be
    # established fails the write before staging: the ordering guard would
    # silently drop the state for every write until the cache caught up.
    if not await _seed_entry_from_db(model_key, entry):
        log_error(
            f"record_result_async {model_key}: durable adoption failed; result not recorded"
        )
        return None, None, None, None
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
    else:
        entry["last_health_epoch"] = ts
        entry["last_health_success"] = available and record.get("success", False)
        entry["last_health_error"] = record.get("error") if not (available and record.get("success", False)) else None
        entry["last_health_ttft_ms"] = record.get("ttft_ms")
        entry["last_health_request_id"] = record.get("request_id")
        if available and record.get("success", False):
            entry["last_health_success_epoch"] = ts

    # R's scope is every final check (benchmark + health) and the R trend
    # splits that same list, so the recompute runs for BOTH test types - after
    # the branch above, which owns the type-specific last-run fields. A
    # health-only write used to leave the persisted score and the arrow at the
    # last benchmark's values while the badge showed the live 14.3.
    entry["reliability_score"] = compute_reliability_score(model_key)
    fresh_trends = entry_trends(entry)
    if fresh_trends is not None:
        entry["trends"] = fresh_trends

    _lt = entry.get("last_test") or {}
    if new_status == "error" and _lt.get("degraded"):
        entry["last_test"] = {**_lt, "degraded": False}

    degraded_since = _track_degraded_since(entry, new_status, old_status)

    status_changed = old_status != new_status
    invalidate_metrics_cache()
    if status_changed:
        update_healthy_model_count()

    state_kwargs = _build_state_kwargs(entry, new_status, degraded_source, uptime_pct, first_ts_epoch=ts)
    staged = _staged_cache_entry(entry)

    try:
        persisted = await _persist_record(model_key, record, state_kwargs)
    except _WriteFailedCancelled:
        _rollback_failed_write(entry, cache_snapshot, staged, stripped, test_type)
        log_error(f"record_result_async {model_key}: write failed during cancellation, cache rolled back")
        raise asyncio.CancelledError from None
    if not persisted:
        _rollback_failed_write(entry, cache_snapshot, staged, stripped, test_type)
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
    # Same normalization contract as record_result_async: a retry record is
    # published to the cache and buffered for SQLite too.
    record = _normalized_record(record)
    # Same adoption contract as record_result_async: the durable row owns the
    # counters/status/outage start and is read before the snapshot is stamped.
    if not await _seed_entry_from_db(model_key, entry):
        log_error(
            f"record_retry_async {model_key}: durable adoption failed; record not recorded"
        )
        return None, None, None, None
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
    staged = _staged_cache_entry(entry)

    try:
        persisted = await _persist_record(model_key, rec, state_kwargs)
    except _WriteFailedCancelled:
        _rollback_failed_write(entry, cache_snapshot, staged, stripped, test_type)
        log_error(f"record_retry_async {model_key}: write failed during cancellation, cache rolled back")
        raise asyncio.CancelledError from None
    if not persisted:
        _rollback_failed_write(entry, cache_snapshot, staged, stripped, test_type)
        log_error(f"record_retry_async {model_key}: write failed, cache rolled back")
        return None, None, None, None

    changed = _status_change_event(old_status, new_status)
    if record.get("retry_attempt") is not None and new_status == "degraded" and old_status not in ("unknown", "degraded"):
        changed = "degraded"
    return uptime_pct, changed, old_status, degraded_since


