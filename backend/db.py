"""SQLite database layer - all persistence operations in one module.

Uses WAL mode for concurrent reads. Every durable write resolves through
``run_write()`` onto the db-owned single-thread executor; reads, CPU work, and
network stay on the event loop's default executor.
The storage layout (page size, auto_vacuum, checkpoints, planner stats, reclamation) lives in ``backend.storage``; the cold tier's read bridge, fold mechanics, and chunk rewrites live in ``backend.cold_db``, which receives this module's writer connection, lock, and served-row projection as arguments. This module owns the persistence API and the writer connection.
"""

import asyncio
import contextlib
import functools
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import orjson

import backend.cold_db as cold_db
import backend.coldstore as coldstore
import backend.state as st
import backend.stats as stats
import backend.storage as storage
from backend.batch import PeriodicBatcher
from backend.coltypes import (
    DB_INTERNAL_KEYS,
    TS_EPOCH_MAX,
    note_projection_drop,
    numeric_sql_guard,
    numeric_sql_value,
    sql_projection,
    stored_record_projection,
    unservable_ts_sql,
    usable_ts,
)
from backend.metrics import make_cache_entry
from backend.security import single_line
from backend.state import (
    ARCHIVED_BY_VALUES,
    DATA_DIR,
    MAX_MODEL_KEY_LEN,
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
    """Serialize a trend map for ``model_state.trends_json``.

    The column has one stored shape: a JSON object. A non-dict value is a
    corrupt/foreign row (the startup loader quarantines it too), so it is
    dropped rather than persisted back. An empty map serializes to NULL, which
    is how the persistence owners express "no trend".
    """
    if not isinstance(trends, dict) or not trends:
        if trends is not None and not isinstance(trends, dict):
            note_projection_drop("trends_json", trends, "a JSON object")
        return None
    return orjson.dumps(trends).decode()


def _trends_from_json(trends_json) -> dict:
    """Decode one stored ``trends_json`` cell to the served map shape."""
    if not trends_json:
        return {}
    try:
        parsed = orjson.loads(trends_json)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


_db_name = os.environ.get("MW_DB_NAME", "metrics.db")
SQLITE_PATH = DATA_DIR / _db_name
_db_path = SQLITE_PATH


# The success-slot contract shared by the startup loaders and post-delete projection.
_SUCCESS_FINAL_FILTER = (
    "test_type = ? AND available = 1 AND success = 1 AND retry_attempt IS NULL"
)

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
# _finish_cached_after_purge (success, error, ttft_ms).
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


def _history_record(record: dict) -> dict:
    """Project one result onto the cached ``recent_history`` shape.

    The live append path and ``load_all_recent_history`` both pass through it,
    so a record's shape cannot depend on whether it came from SQLite or a live
    test. Every value crosses the same stored-row contract as a served row
    (``stored_record_projection``) before the narrow column list is taken, so an
    imported or corrupted row cannot publish a string metric that
    ``stats.entry_trends``/``build_summary_response`` cannot sort. The
    projection is idempotent, so the already-normalized live record is
    validated again for free. None-valued fields are absent; availability
    flags are real booleans (both owned by the projection).
    """
    validated = stored_record_projection(record)
    projected = {}
    for key in _RECENT_HISTORY_COLS:
        value = validated.get(key)
        if value is not None:
            projected[key] = value
    return projected


def _history_ts(record: dict) -> float:
    """The epoch used by every recent_history window/trim comparison.

    A stored row's ``ts_epoch`` crosses the numeric contract at this boundary:
    a TEXT cell is read as unknown (0) instead of reaching a Python comparison
    that would raise or sort after every real row.
    """
    return _known_ts(record.get("ts_epoch")) or _known_ts(record.get("_ts_epoch")) or 0.0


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

# The two reachable cursor refusals. They live here, beside the rule that emits
# them, so ``routes.METRICS_PARAM_ERRORS`` publishes these exact strings instead
# of a second copy that could drift.
CURSOR_BEFORE_ID_ERROR = "Pagination requires before with before_id"
CURSOR_TIME_SORT_ERROR = "Pagination requires a time sort"


def history_sort_is_wide(sort: str | None) -> bool:
    """Whether a history sort is outside the timeline cursor order.

    The two cursor orders (``_CURSOR_ORDERS``) page on ``(ts_epoch, id)`` and
    carry a direction-aware decode budget. Any other sort has no cursor, so a
    reader must apply the whole-window ceiling instead. This is the one
    predicate for that split: route admission and the history builder both use
    it rather than comparing ``parse_sort()`` against the order set themselves.
    """
    order = parse_sort(sort) if sort else _DEFAULT_SORT
    return order not in _CURSOR_ORDERS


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
        return CURSOR_BEFORE_ID_ERROR
    if history_sort_is_wide(sort):
        return CURSOR_TIME_SORT_ERROR
    return None

_INSERT_SQL = (
    f"INSERT INTO test_results ({','.join(_RESULT_COLUMNS)}) "
    f"VALUES ({','.join('?' for _ in _RESULT_COLUMNS)})"
)


def _normalized_record(record: dict) -> dict:
    """Apply the canonical result validator before publishing one record.

    Retry records, exception-built failures, and future callers reach the
    writer without ``make_result()``'s normalization. The validator owns the
    storable/serialisable contract: an out-of-int64 integer used to wedge
    SQLite, a lone surrogate used to wedge orjson, and a huge string was
    stored and re-served. The import stays local to ``db``'s dependencies.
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
    needed at serve time. Every value also passes
    ``stored_record_projection``: the normal write path is already normalized,
    but an imported or corrupted row must not reach a response as a string
    metric or a log-forging archived value.
    """
    d = dict(row)
    cm = d.pop("critical_metrics", None)
    if cm is not None:
        try:
            d["critical_metrics"] = orjson.loads(cm)
        except Exception:
            note_projection_drop("critical_metrics", cm, "decodable JSON")
            d["critical_metrics"] = None
    d = stored_record_projection(d)
    # Strip DB-internal keys and null values - data from SQLite is ready to serve
    d = {k: v for k, v in d.items() if k not in DB_INTERNAL_KEYS and v is not None}
    return d


def _counter_increments(retry_attempt, available) -> tuple[int, int]:
    """Return (total_tests, total_success) increments for one persisted result.

    Only FINAL results count: retry attempts are diagnostic records and never
    contribute. Success means the endpoint was reachable (``available``),
    regardless of whether the benchmark completed. The write path owns the
    lifetime counters; ``reconcile_model_state`` uses this definition only to
    create a missing state row, so retention and restarts never shrink them.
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

SCHEMA_SQL = SCHEMA_SQL + coldstore.COLD_CHUNKS_SCHEMA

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
# A database generation is the lifetime of one writer connection: ``init`` and
# ``close`` replace it. A write submitted under an earlier generation must not
# touch the new connection (a worker can dequeue before a second ``init`` and
# re-read the module-global ``_write_conn`` after the swap), so the generation a
# worker was admitted under is recorded on its thread and every transaction
# helper refuses a mismatch. Only ``run_write`` sets an admission: a direct
# synchronous caller (a migration, a test, ``db.commit``) has none and is not
# generation checked.
_generation = 0
_write_admission = threading.local()
# One deletion epoch for the in-memory recent-history projection. The durable
# rows own the cache, but a config-reload refill reads a snapshot and then
# unions it (``merge_recent_history`` never removes rows), so a snapshot taken
# before a retention/archive/removed-model delete would resurrect a purged row.
# Every deleter advances this at its commit point while holding
# ``_cache_history_lock``: retention and archive move it after the transaction
# commits and before the writer lock is released (so a captured analysis write
# cannot slip into the window between commit and the cache sync); the
# removed-model delete moves it after its transaction. A refill captures the
# epoch before its read and merges only when it is unchanged inside that same
# lock. The lock is held only for the generation check and the list mutation -
# never across SQL, a durable write, or a read helper - and no path takes it
# before ``_write_lock``, so the event-loop refill cannot stall behind a commit
# or deadlock with the writer.
_cache_history_lock = threading.Lock()
_purge_generation = 0


def cache_history_lock() -> threading.Lock:
    """The lock that serializes a purge projection with a refill union."""
    return _cache_history_lock


def history_purge_generation() -> int:
    """The current deletion epoch for the cached recent-history window."""
    return _purge_generation


def database_generation() -> int:
    """The current writer-connection generation (for a multi-step sequence)."""
    return _generation


def _bump_purge_generation_locked() -> None:
    """Advance the deletion epoch. The caller holds ``_cache_history_lock``."""
    global _purge_generation
    _purge_generation += 1
# One lock owner for "the stored cold chunks and the live folding cap agree".
# The fold takes it *before* ``_write_lock`` for each group, and a hot reload
# takes it around its store read + apply, so a chunk cannot commit between the
# two. The fixed order is cap -> write: nothing may take ``_write_lock`` and
# then wait for this lock, or the two would deadlock. A plain Lock (not RLock)
# because neither holder re-enters it.
cold_cap_lock = threading.Lock()
# Durable writes run on this db-owned single thread, never the loop's default
# executor. Chart/history builders and metadata fetches share the default
# executor; a read burst there queued a 100-row commit behind 15-20 s of work.
# One worker is enough because ``_write_lock`` already serializes writers.
_write_executor: ThreadPoolExecutor | None = None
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
# One bounded recovery attempt per read: a checkout that already ran the drain
# must not re-enter it from the failing query's ``__exit__``.
_RECOVERY_RETRY_BACKOFF_SECS = 1.0
_RECOVERY_PENDING_MSG = "database is recovering from a WAL replacement"
_last_recovery_attempt = 0.0
# Lifecycle owner: True after close(), False again once init() starts opening.
# It is what separates "close() won the race" from "the writer could not be
# reopened" during WAL recovery (both used to look like ``_write_conn is None``)
# and what makes a read after shutdown fail loudly instead of creating a new
# database file. It starts closed: no connection exists before init().
_closed = True
# One ERROR per distinct reopen cause, not one per checkout: a restore window
# can last minutes and every API request reads.
_reopen_error: str | None = None


def _decode_text(raw: bytes) -> str:
    """Decode a stored TEXT cell without letting one bad byte refuse the read.

    sqlite3's default factory is strict UTF-8 and raises during ``fetch`` -
    before ``coltypes`` can project the row - so a restored, imported, or
    bit-rotted cell could refuse startup and every history/chart request for
    that model. Replacement decoding keeps the row readable, and the projection
    then single-lines and bounds the value like any other external text.
    """
    return raw.decode("utf-8", "replace")


class _RetiredWriteGeneration(Exception):
    """A write submitted under one database generation reached another one.

    The worker dequeued (or was descheduled before its lock phase) while
    ``init``/``close`` replaced the writer connection. Re-reading the
    module-global ``_write_conn`` there would commit the row into the next
    database, which is exactly what ``init``'s re-entrancy contract forbids.
    The write is refused and reported as failed; every durable caller already
    compensates (cache snapshot rollback, batcher requeue, scheduler retry).
    """


def _refuse_stale_generation():
    """Refuse a worker whose admitted database generation has been retired.

    Called by the transaction helpers before they touch ``_write_conn``. They
    run under ``_write_lock``, and every generation swap takes that lock, so
    the check and the connection identity cannot move apart. A caller with no
    admission is not generation checked: only ``run_write`` hands work across
    a swap.
    """
    admitted = getattr(_write_admission, "generation", None)
    if admitted is None or admitted == _generation:
        return
    raise _RetiredWriteGeneration(
        f"write admitted to database generation {admitted} but the live "
        f"generation is {_generation}"
    )


def _connect(path, **kwargs) -> sqlite3.Connection:
    """Open a database connection with the one text-decoding rule."""
    conn = sqlite3.connect(path, **kwargs)
    conn.text_factory = _decode_text
    return conn


def _open_write_conn():
    """Open the one long-lived writer. The caller owns ``_write_lock``."""
    global _write_conn, _wal_identity
    conn = _connect(str(_db_path), check_same_thread=False)
    _apply_pragmas(conn)
    conn.row_factory = sqlite3.Row
    _write_conn = conn
    _wal_identity = _wal_files_identity()


def _mmap_size(conn: sqlite3.Connection) -> int:
    """The effective SQLite mmap size after ``PRAGMA mmap_size`` was applied.

    SQLite clamps the request to its build/filesystem maximum and reports 0
    when mmap is unavailable; it does not raise. The admission bound below is
    only valid with mmap active, so the boot path reads the effective value
    instead of trusting the request.
    """
    row = conn.execute("PRAGMA mmap_size").fetchone()
    if row is None or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def _apply_pragmas(conn: sqlite3.Connection, *, read_only: bool = False, reduced: bool = False):
    """Set WAL mode, cache size, and busy timeout on a connection.

    read_only connections skip journal_mode/synchronous/wal_autocheckpoint (read-only).
    reduced=True uses smaller cache/mmap for transient resource pressure recovery.

    The normal path is a mmap contract, not a preference: the history admission
    prices the worst legal record against the container while SQLite's page
    cache is file-backed. A build or filesystem that reports ``mmap_size = 0``
    silently moves the 128 MiB heap page cache into anonymous memory, so the
    boot refuses with the dependency named instead of serving against a bound
    it cannot meet.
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
        # The cold bridge materialises a read window in a temp table;
        # on disk a wide read is bounded by the window, not by RAM.
        "PRAGMA temp_store = FILE",
        "PRAGMA foreign_keys = ON",
    ):
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            if "foreign_keys" in sql or "busy_timeout" in sql:
                raise
            log.warning("PRAGMA failed (reduced=%s): %s", reduced, sql)
    if _mmap_size(conn) > 0:
        return
    if read_only or reduced:
        log.warning(
            "SQLite mmap is unavailable on a %s connection; its page cache is "
            "anonymous, so the container history bound is not priced for this "
            "path",
            "read-only" if read_only else "reduced",
        )
        return
    # Lazy imports: db is the low-level owner and these admission/limit modules
    # must not become import-time requirements of it.
    from backend import config_validation, hostlimits

    raise RuntimeError(
        "SQLite cannot use memory-mapped I/O (PRAGMA mmap_size returned 0). "
        "Refusing to start: the history admission bound prices "
        f"{config_validation._HISTORY_WORST_RECORD_BYTES:,} B/record against "
        f"the {hostlimits.container_memory_mib()} MiB container on the "
        "assumption that SQLite's page cache is file-backed; without mmap the "
        "128 MiB heap page cache is anonymous and that bound is not valid. "
        "Enable mmap for the data directory or run a bounded no-mmap "
        "configuration."
    )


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


def _drain_readers() -> bool:
    """Close pooled readers and wait for checked-out ones to return.

    Returns False when a reader outlived the bounded wait; the caller keeps the
    current generation and the next checkout retries.
    """
    with _read_pool_lock:
        deadline = time.monotonic() + _CLOSE_LOCK_TIMEOUT_SECS
        while _read_active:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.error(
                    "DB WAL files replaced but %d read connection(s) are still "
                    "checked out - recovery deferred", _read_active)
                return False
            _read_idle.wait(remaining)
        while _read_pool:
            conn = _read_pool.pop()
            try:
                conn.close()
            except Exception as e:
                log_error("Failed to close read connection during WAL recovery", e)
    return True


def _checkpoint_replaced_wal() -> tuple[int, int, int] | None:
    """Checkpoint the orphaned WAL through the writer; None = deferred.

    The caller holds ``_write_lock`` and has verified a live writer. Only
    ``busy == 0`` with every frame copied is complete: closing after a partial
    checkpoint destroys frames past an external reader's mark.
    """
    try:
        busy, log_frames, checkpointed = _write_conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error as e:
        log.error(
            "DB WAL checkpoint during recovery failed (%s); keeping the writer "
            "and the orphaned WAL open - retrying on the next checkout", e)
        return None
    if busy or checkpointed != log_frames:
        log.error(
            "DB WAL checkpoint during recovery was incomplete (busy=%d, log=%d, "
            "checkpointed=%d): an external reader still holds the orphaned WAL - "
            "keeping the writer open, retrying on the next checkout",
            busy, log_frames, checkpointed)
        return None
    return busy, log_frames, checkpointed


def _reopen_writer() -> bool:
    """Open the replacement writer and publish the new generation.

    The caller holds ``_write_lock`` and has already checkpointed the orphaned
    WAL (or established that an earlier checkout did). On failure the WAL
    identity is left unchanged so the next checkout retries; the failure is
    logged once per distinct cause, not once per checkout.
    """
    global _wal_identity, _pool_generation, _reopen_error
    try:
        _open_write_conn()
    except Exception as e:
        cause = f"{type(e).__name__}: {e}"
        if _reopen_error != cause:
            _reopen_error = cause
            log_error(
                "WAL recovery reopen failed; retrying on the next checkout", e)
        return False
    _reopen_error = None
    _wal_identity = None
    _pool_generation += 1
    return True


def _reopen_after_wal_replacement() -> bool:
    """Recover from -wal/-shm files replaced under the running process.

    Drains checked-out readers, then checkpoints and truncates the orphaned WAL
    through the writer. True = the generation is coherent; False = do not use
    it (a reader is still checked out, the checkpoint is incomplete, the
    process is closing, or the writer could not be reopened - retried on the
    next checkout).
    """
    global _wal_identity, _recycling, _write_conn
    with _db_open_lock:
        now = _wal_files_identity()
        if not _wal_identity_changed(_wal_identity, now):
            _wal_identity = _merge_wal_identity(_wal_identity, now)
            return True
        old_identity = _wal_identity
        _recycling = True
        try:
            if not _drain_readers():
                return False
            with _write_lock:
                if _write_conn is None:
                    if _closed:
                        # close() won the race: never resurrect a writer for
                        # a database the process is shutting down.
                        return False
                    # An earlier checkout checkpointed the orphaned WAL and
                    # closed the writer, but reopening it failed. The frames
                    # are already in the main file, so retry the open only.
                    if not _reopen_writer():
                        return False
                    log.error(
                        "DB WAL/SHM files were replaced by another process (was %r, "
                        "now %r); reopened the writer after a deferred recovery",
                        old_identity, now)
                    return True
                triple = _checkpoint_replaced_wal()
                if triple is None:
                    return False
                busy, log_frames, checkpointed = triple
                try:
                    _write_conn.close()
                except Exception as e:
                    log_error("Failed to close writer during WAL recovery", e)
                _write_conn = None
                if not _reopen_writer():
                    return False
            log.error(
                "DB WAL/SHM files were replaced by another process (was %r, now %r); "
                "checkpointed the orphaned WAL (busy=%d, log=%d, checkpointed=%d) and "
                "reopened every connection", old_identity, now, busy, log_frames,
                checkpointed)
            return True
        finally:
            with _read_pool_lock:
                _recycling = False
                _read_idle.notify_all()


def _recover_if_wal_replaced() -> bool | None:
    """Checkout guard: None = no replacement, True = coherent, False = pending."""
    global _wal_identity, _last_recovery_attempt
    now = _wal_files_identity()
    before = _wal_identity
    if before is None:
        _wal_identity = now
        return None
    if not _wal_identity_changed(before, now):
        _wal_identity = _merge_wal_identity(before, now)
        return None
    try:
        return _reopen_after_wal_replacement()
    finally:
        _last_recovery_attempt = time.monotonic()


# model_state columns named by the unconditional writer statements: the
# adoption read (degraded_since), the state upsert (write_seq, last_result_id),
# and set_archived (archived_by). A recorded migration is one-shot, so a
# partial restore that keeps the ledger row but loses a column would boot
# "healthy" and then refuse every result write. SCHEMA_SQL owns the definitions;
# this tuple is only what the writer cannot run without.
_REQUIRED_MODEL_STATE_COLUMNS = (
    "degraded_since", "archived_by", "write_seq", "last_result_id",
)
_REQUIRED_COLD_CHUNK_COLUMNS = (
    "decode_row_cap", "min_retry_ts", "max_retry_ts", "bounds_version",
)
# The boot audit decodes at most this many suspicious chunks: a poisoned store
# must not turn startup into an unbounded payload scan. The refusal no longer
# depends on the sample (advisory metadata never refuses boot), so a cap only
# bounds the diagnostic work and the count in the log line.
_COLD_BOUND_AUDIT_CHUNKS = 8


def _close_quietly(conn):
    """Close the boot connection without masking the failure being raised."""
    if conn is not None:
        with contextlib.suppress(Exception):
            conn.close()


def _stored_cold_periods(conn) -> tuple[int, ...]:
    """Distinct ``cold_chunks.period_seconds`` values on ``conn``, sorted.

    The stored geometry is validated first: a TEXT ``period_start``/
    ``period_seconds``/``row_count`` used to skip the numeric guard and reach
    ``int()`` here as a raw ``ValueError`` (or crash an arithmetic caller
    later). ``cold_db.validate_stored_cold_geometry`` runs the one data-boundary
    validator and wraps its ``ColdChunkCorrupt`` in the documented boot
    ``RuntimeError`` naming the chunk and the repair, so ``db.init`` refuses a
    store it cannot decode instead of failing with an undocumented type error.

    The validator reads its rows by column name; the boot connection is the
    default tuple factory, so the factory is scoped to this call and restored
    (migrations manage their own factory the same way).
    """
    previous_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        cold_db.validate_stored_cold_geometry(conn)
        rows = conn.execute(
            "SELECT DISTINCT period_seconds FROM cold_chunks ORDER BY period_seconds"
        ).fetchall()
    finally:
        conn.row_factory = previous_factory
    return tuple(int(row[0]) for row in rows)


def _cold_bound_audit_query(conn) -> tuple[list[str], str]:
    """Metadata columns and predicate for the pre-migration bound audit.

    The audit runs before migrations, so a pre-v44 table has no retry extent
    columns yet. Select and match only the columns this file owns; the retry
    extents join the predicate once their columns exist.
    """
    present = {
        row[1] for row in conn.execute("PRAGMA table_info(cold_chunks)")
    }
    metadata = [name for name in coldstore.METADATA_COLUMNS if name in present]
    bounds = ["min_ts", "max_ts", "max_success_ts"]
    if "min_retry_ts" in present:
        bounds += ["min_retry_ts", "max_retry_ts"]
    where = " OR ".join(
        f"({name} IS NOT NULL AND ({name} < period_start "
        f"OR {name} >= period_start + period_seconds))"
        for name in bounds
    )
    return metadata, "FROM cold_chunks WHERE " + where


def _check_stored_cold_bounds(conn) -> None:
    """Report, but never refuse, advisory chunk timestamp bounds at boot.

    A stored timestamp bound outside its own period is UNKNOWN under the one
    bound contract: the payload's rows are the truth and the running readers
    decode against the chunk period. Refusing boot on that metadata turned a
    recoverable cell into a service that could not start, even though the
    payload decoded (S2-33-02 / S8-N1). The one genuinely structural case - a
    pre-guard period change that merged rows from a new sub-period into an
    existing chunk - is also readable: the readers serve its rows, so it must
    boot as well.

    This boot-time audit keeps the operator signal without a refusal. It
    selects the suspicious chunks by metadata, decodes a bounded sample, and
    logs one line distinguishing a merely advisory bound (the payload lies
    inside the period) from a readable payload whose rows really are outside
    the period and from a payload that cannot be decoded. Undecodable chunks
    are left to the existing tolerant quarantine path on read; nothing here
    raises, so a boot never depends on advisory metadata.
    """
    previous_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        metadata, suspicious_sql = _cold_bound_audit_query(conn)
        total = conn.execute(
            f"SELECT COUNT(*) {suspicious_sql}").fetchone()[0]
        if not total:
            return
        # Selection is metadata only; each suspicious payload is hydrated and
        # released one chunk at a time. A SELECT * here kept every sampled
        # payload resident for the whole audit, an avoidable boot-memory term
        # proportional to eight maximum decode documents.
        suspicious = conn.execute(
            f"SELECT {', '.join(metadata)} {suspicious_sql} "
            "ORDER BY kind, model_key, test_type, period_start LIMIT ?",
            (_COLD_BOUND_AUDIT_CHUNKS,),
        ).fetchall()
        columns = cold_db.cold_columns(conn)
        advisory = outside = undecodable = 0
        for chunk in suspicious:
            full = coldstore.get_chunk(
                conn, chunk["kind"], chunk["model_key"],
                chunk["test_type"], chunk["period_start"])
            if full is None:
                continue
            try:
                coldstore.validate_chunk_geometry(chunk)
                low = chunk["period_start"]
                high = low + chunk["period_seconds"]
                decoded_outside = any(
                    row.get("ts_epoch") is not None
                    and not (low <= row["ts_epoch"] < high)
                    for row in coldstore.decode_chunk_iter(full, columns))
            except coldstore.ColdStoreError:
                undecodable += 1
                continue
            finally:
                del full
            if decoded_outside:
                outside += 1
            else:
                advisory += 1
    finally:
        conn.row_factory = previous_factory
    log.warning(
        "cold_chunks has %d chunk(s) whose stored timestamp bounds lie outside "
        "their own period; %d sampled advisory bound(s), %d readable payload(s) "
        "whose rows also lie outside the period, %d undecodable. Advisory "
        "metadata never refuses boot: readers decode the payloads and the "
        "tolerant path quarantines an unreadable chunk on read",
        total, advisory, outside, undecodable,
    )


def _check_stored_cold_period(conn) -> None:
    """Refuse a boot whose configured chunk period differs from the store.

    ``cold_chunks`` identity is ``(kind, model_key, test_type, period_start)``;
    ``period_seconds`` is not in the key. A new sub-period can therefore share
    an already stored chunk's start, and the merge would write rows outside
    that chunk's period - a chunk every decode refuses, with the raw rows
    already deleted. The period is fixed for the process lifetime.

    Runs on the boot connection before migrations and the writer, so a
    config typo cannot advance the schema ledger and then refuse. A
    fresh/empty store or an unloaded config passes; the check is
    unconditional otherwise, because the stored period stays durable identity
    even while folding is disabled - a later hot reload may enable folding,
    and only this boot check can compare the document with the store.
    """
    period = getattr(c, "cold_chunk_period_seconds", None)
    if period is None:
        return
    stored = _stored_cold_periods(conn)
    configured = int(period)
    if not stored or stored == (configured,):
        return
    count = conn.execute("SELECT COUNT(*) FROM cold_chunks").fetchone()[0]
    stored_text = ", ".join(f"{value}s" for value in stored)
    if len(stored) == 1:
        remedy = (
            f"Restore the previous period ({stored_text}); changing it "
            "requires an empty or rebuilt cold tier")
    else:
        remedy = (
            "The store mixes periods; restore the pre-upgrade database or "
            "rebuild the cold tier from an export")
    raise RuntimeError(
        f"cold_chunks stores {count} chunk(s) with period(s) {stored_text} "
        f"but app.yaml configures metrics.cold_chunk_period_seconds = "
        f"{configured}s; the chunk period is part of the stored chunk identity "
        f"and is fixed for the process lifetime. {remedy}"
    )


def _bootstrap_schema(tmp: sqlite3.Connection, migrations):
    """Create/upgrade the schema on the boot connection, then close it.

    Runs inside ``init``'s ``DatabaseError`` handler, so a transient lock or an
    I/O failure during any of these stages (schema, migrations, the required
    column check, the planner-stat scan) gets the same classified boot message
    as the layout conversion instead of a raw traceback.
    """
    tmp.executescript(SCHEMA_SQL)
    # Durable-identity checks run before migrations: a config typo must not
    # advance the schema ledger and only then refuse the boot (rolling back to
    # the previous image across a migration requires the database pair). The
    # cold table exists from SCHEMA_SQL even on a pre-v40 file, so the checks
    # read an empty table there and pass.
    _check_stored_cold_period(tmp)
    _check_stored_cold_bounds(tmp)
    migrations.run_migrations(tmp)
    # A recorded version is trusted by the ledger, so the boot must also
    # verify the columns the unconditional writer statements name. Running
    # without one makes every model_state write fail (or tempts a silent
    # fallback); fail the boot with the repair instead.
    columns = migrations.table_columns(tmp, "model_state")
    missing = [col for col in _REQUIRED_MODEL_STATE_COLUMNS if col not in columns]
    if missing:
        raise RuntimeError(
            "model_state is missing required column(s) after migrations: "
            + ", ".join(missing)
            + " - every result write would fail; restore the database from a "
            "backup or re-run migrations against a repaired schema"
        )
    # Same trust boundary for the cold table: the chunk writer names
    # decode_row_cap unconditionally, and without it every fold fails.
    cold_columns = migrations.table_columns(tmp, "cold_chunks")
    cold_missing = [
        col for col in _REQUIRED_COLD_CHUNK_COLUMNS if col not in cold_columns
    ]
    if cold_missing:
        raise RuntimeError(
            "cold_chunks is missing required column(s) after migrations: "
            + ", ".join(cold_missing)
            + " - every cold fold would fail; restore the database from a "
            "backup or re-run migrations against a repaired schema"
        )
    # The drop migrations are one-shot; enforce the unused-index end state
    # on every boot so a database that recorded v33/v34 (or later recreated
    # one) converges without waiting for a new ledger version.
    drop_unused_indexes(tmp)
    # Same contract for the query indexes: the v38 ledger entry is one-shot,
    # and an older boot/manual rebuild can leave the 3-column type index
    # behind. One PRAGMA when the shape is right.
    if ensure_type_index(tmp):
        log.info("Rebuilt %s to the 4-column (ts_epoch DESC, id DESC) shape",
                 TYPE_INDEX_NAME)
    tmp.commit()
    refreshed = storage.converge_planner_stats(tmp)
    if refreshed:
        tmp.commit()
        log.info("Refreshed planner statistics: %s", ", ".join(refreshed))
    tmp.execute("PRAGMA optimize")
    tmp.close()


def _probe_wal_paths(path: Path) -> tuple[Path, Path]:
    """The ``-wal`` and ``-shm`` files SQLite would create for ``path``."""
    return (
        path.with_name(path.name + "-wal"),
        path.with_name(path.name + "-shm"),
    )


def _probe_sidecar_created(sidecar: Path, existed: bool,
                           keep_if_nonempty: bool) -> None:
    """Remove one sidecar this read-only probe created.

    The refused-boot contract says the directory is untouched, so a file that
    did not exist before the probe and still belongs to it is removed. The
    criterion is creation, not size: a SQLite ``-shm`` is 32 KiB even when
    empty. A created ``-wal`` with frames was written by another process and is
    left alone (the probe itself is read-only). A pre-existing file is never
    touched, and a symlink is never followed.
    """
    if existed:
        return
    try:
        if not sidecar.exists() or sidecar.is_symlink() or not sidecar.is_file():
            return
        if keep_if_nonempty and sidecar.stat().st_size:
            return
        sidecar.unlink()
    except OSError as e:
        # A failure to clean up must not mask the refusal (or the probe's own
        # classification); the operator's restore procedure still applies.
        log.warning("Could not remove %s created by the %s probe: %s",
                    sidecar.name, sidecar.parent, e)


def _discard_created_probe_pair(path: Path, had_wal: bool, had_shm: bool) -> None:
    """Remove only the WAL-pair halves this probe created."""
    wal, shm = _probe_wal_paths(path)
    _probe_sidecar_created(wal, had_wal, keep_if_nonempty=True)
    _probe_sidecar_created(shm, had_shm, keep_if_nonempty=False)


def _snapshot_probe_sidecar(sidecar: Path) -> bytes | None:
    """Capture one pre-existing sidecar's bytes the probe must not change.

    Only a regular file is captured; a symlink is never followed (the probe's
    read-only open would still target whatever it points at, but restoring
    through the link could write an unrelated file).
    """
    try:
        if sidecar.is_symlink() or not sidecar.is_file():
            return None
        return sidecar.read_bytes()
    except OSError as e:
        log.warning("Could not snapshot %s before the schema probe: %s",
                    sidecar.name, e)
        return None


def _restore_probe_sidecar(sidecar: Path, snapshot: bytes | None) -> None:
    """Put a pre-existing sidecar back byte-for-byte after a refused probe.

    A ``mode=ro`` open of a WAL holding frames rebuilds the WAL index in the
    existing ``-shm``. ``_discard_created_probe_pair`` only removes files the
    probe created, so the normal crash-pair shape (main + non-empty WAL +
    pre-existing SHM) would otherwise leave the restored directory changed.
    """
    if snapshot is None:
        return
    try:
        if sidecar.is_symlink():
            return
        if sidecar.is_file() and sidecar.read_bytes() == snapshot:
            return
        sidecar.write_bytes(snapshot)
    except OSError as e:
        log.warning("Could not restore %s after the schema probe: %s",
                    sidecar.name, e)


def _wal_has_frames(wal: Path) -> bool:
    """Whether an existing ``-wal`` can hold committed frames.

    An absent or zero-length WAL cannot, so an immutable open is complete.
    An unreadable/symlinked one is treated as holding frames (the conservative
    read-only path), where the probe's created sibling is still cleaned up.
    """
    try:
        if wal.is_symlink() or not wal.is_file():
            return True
        return wal.stat().st_size > 0
    except OSError:
        return True


def _refuse_future_schema(path: Path) -> None:
    """Ask ``migrations.refuse_future_schema`` before the file is written.

    A read-only URI connection is required: a normal connection can checkpoint
    (write) the pending WAL when it is the last one to close, which would
    rewrite the main file before the refusal. The check runs before
    ``storage.converge_layout`` so an older build cannot VACUUM a newer
    database into its own page size/auto_vacuum and only then refuse it. A
    file this probe cannot open is left to the main open, whose classifier owns
    the actionable message.

    A read-only open of a WAL-mode file creates its ``-wal``/``-shm`` pair, so
    the documented "the refusal writes nothing" contract would leave new files
    behind (and can rewrite a pre-existing empty ``-shm``). When no hot
    rollback journal needs recovery and the WAL is absent or zero-length, the
    probe opens ``immutable=1`` instead: there are no frames to read, and an
    immutable open creates or rewrites nothing. Only a WAL that holds frames
    forces ``mode=ro``; the one sibling that open creates is then removed by
    ``_discard_created_probe_pair``, and a pre-existing ``-shm`` it rewrites is
    restored byte-for-byte from a snapshot. A pre-existing file is never
    removed.
    """
    from backend import migrations

    if not path.exists():
        return
    wal, shm = _probe_wal_paths(path)
    had_wal, had_shm = wal.exists(), shm.exists()
    # A pre-existing SHM is rewritten by SQLite when the probe must use
    # ``mode=ro`` against a WAL holding frames. Snapshot it (and restore in
    # ``finally``) so a refused boot leaves the restored directory untouched;
    # a sidecar the probe creates is still removed by
    # ``_discard_created_probe_pair``.
    shm_snapshot = _snapshot_probe_sidecar(shm) if had_shm else None
    journal = path.with_name(path.name + "-journal")
    immutable = (
        not journal.exists()
        and not (had_wal and _wal_has_frames(wal))
    )
    mode = "mode=ro&immutable=1" if immutable else "mode=ro"
    try:
        uri = f"{path.resolve().as_uri()}?{mode}"
    except ValueError:  # pragma: no cover - non-absolute or malformed path
        uri = f"file:{path}?{mode}"
    probe = None
    try:
        probe = _connect(uri, uri=True)
        migrations.refuse_future_schema(probe)
    except sqlite3.DatabaseError as e:
        if storage.is_readonly_recovery(e):
            # This probe is read-only by construction, so the whole
            # SQLITE_READONLY family lands here: a hot rollback journal needs a
            # write-capable open to recover, and a read-only file or mount
            # cannot be probed either. The write-capable open in init() asks
            # the ledger rule again before converge_layout can rewrite the
            # file; this probe cannot, and its own failure is classified by
            # storage.database_boot_error().
            log.info(
                "Future-schema probe skipped for %s: a read-only open cannot "
                "recover a pending journal or write a read-only database (%s)",
                path, e)
            return
        raise
    finally:
        _close_quietly(probe)
        _discard_created_probe_pair(path, had_wal, had_shm)
        _restore_probe_sidecar(shm, shm_snapshot)


def _shutdown_write_executor():
    """Retire the db-owned write executor; queued writes are cancelled.

    ``wait=False`` keeps shutdown bounded. ``_close_locked`` calls this outside
    ``_write_lock`` and ``_db_open_lock``, after it has closed and dropped the
    writer: a queued function may still start, acquire the lock, and fail
    against the retired connection, which is the intended bounded outcome -
    ``run_write`` observes that cancellation/failure and reports the write
    as failed, so nothing is silently lost.
    """
    global _write_executor
    executor, _write_executor = _write_executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


def _begin_generation(path: Path):
    """Start a fresh connection generation and its dedicated write thread.

    The generation is bumped under ``_write_lock`` *before* the path, executor,
    and connection are swapped: a worker that dequeued under the previous
    generation then reaches its first transaction helper with a stale admission
    and is refused instead of committing into the new file. The lock also waits
    out a write that is already inside its transaction, which finishes against
    the old (already closed by ``init``) connection.
    """
    global _db_path, _wal_identity, _last_recovery_attempt, _pool_generation
    global _closed, _write_executor, _generation
    # Repairs belong to the retired file's rows; cancel before the swap.
    cancel_adoption_repairs()
    _shutdown_write_executor()
    with _write_lock:
        _generation += 1
    _db_path = path
    _wal_identity = None
    _last_recovery_attempt = 0.0
    _pool_generation += 1
    _closed = False
    # One worker is enough because ``_write_lock`` already serializes every
    # writer. A dedicated thread keeps a chart/history burst on the loop's
    # default executor from queueing ahead of a commit (measured 15-20 s).
    _write_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mw-db-write")


def _connect_for_layout(path: Path):
    """Open the boot connection after refusing a future schema.

    The read-only probe cannot recover a pending rollback journal (and cannot
    read a read-only file or mount), so the ledger rule is asked again on the
    write-capable connection: that open recovers the journal before
    ``converge_layout``'s VACUUM can rewrite a database this build must refuse.
    A failed refusal closes the setup connection instead of leaking it.
    """
    from backend import migrations

    _refuse_future_schema(path)
    conn = _connect(str(path))
    try:
        migrations.refuse_future_schema(conn)
    except BaseException:
        _close_quietly(conn)
        raise
    return conn


def _open_database_projection(served: set[str]) -> dict:
    """Load every replacement-database projection map the rebuild needs.

    One owner for the loader set shared with the startup builder, so a
    re-entrant ``init`` cannot adopt one field from the old file by forgetting
    a loader here. ``probe_epochs`` uses the scheduler's own restart rule.
    """
    from backend import db_probe

    last_health_success = load_all_last_successful_health_results(
        model_keys=served)
    probes = db_probe.get_latest_probe_results()
    probe_epochs: dict[str, float] = {}
    if probes:
        from backend.scheduler import probe_epoch_for_attempt
        probe_epochs = {
            model_key: probe_epoch_for_attempt(
                row.get("ts_epoch"), row.get("success") is not False)
            for model_key, row in probes.items()
        }
    return {
        "states": get_all_model_states(),
        "last_results": load_all_last_results(model_keys=served),
        "last_benchmarks": load_all_last_benchmark_results(model_keys=served),
        "last_successes": load_all_last_successful_benchmarks(
            model_keys=served),
        "last_health": load_all_last_health_results(model_keys=served),
        "last_health_success": last_health_success,
        "recent": load_all_recent_history(model_keys=served),
        "audits": db_probe.get_latest_audit_results(),
        "probes": probes,
        "probe_epochs": probe_epochs,
    }


def _pending_retry_memo(latest: dict | None) -> dict | None:
    """The interrupted-retry resume memo for one latest result row.

    One owner for the startup loader and the re-entrant rebuild: a retry that
    stopped between attempts is resumed immediately only when the last row is
    an unfinished retry inside the test type's schedule.
    """
    if not latest:
        return None
    attempt = latest.get("retry_attempt")
    total = latest.get("retry_total")
    if not attempt or not total or attempt >= total:
        return None
    ts = latest.get("ts_epoch") or 0
    test_type = latest.get("test_type", TEST_BENCHMARK)
    interval, _ = st.test_type_schedule(test_type)
    if (time.time() - ts) > interval:
        return None
    return {"attempt": attempt, "total": total, "test_type": test_type}


def _install_projection_marker(entry: dict, state: dict, *,
                               has_result: bool, history) -> None:
    """Install ``_write_seq`` only when the entry may claim a durable sequence.

    Presence of the marker means this entry's sequence is the durable one. A
    state row (even a malformed one, whose sequence reads as 0) supplies that
    claim. A model with retained rows but no state row has no durable sequence,
    so omitting the marker lets ``_seed_entry_from_db`` adopt the retained
    projection before the first write. Only an empty replacement - no state
    row, no retained result, and no history - keeps the factory 0 marker.
    """
    if state:
        entry["_write_seq"] = _bounded_int(state.get("write_seq"), "write_seq")
    elif not has_result and not history:
        entry["_write_seq"] = 0


def _rebuilt_cache_entry(model_key: str, projection: dict) -> dict:
    """Build one cache entry from the replacement database's projection.

    ``model_state`` owns status/uptime/outage/trends/reliability/counters/
    start/sequence; the startup loaders own the last benchmark/health/audit/
    probe slots and the recent-history window. ``make_cache_entry`` starts
    every memo/bookkeeping field and testing flag at its factory value, so
    nothing from the retired entry can survive. An empty replacement yields
    the factory defaults.
    """
    state = projection["states"].get(model_key, {})
    has_result = model_key in projection["last_results"]
    benchmark = projection["last_benchmarks"].get(model_key)
    success = projection["last_successes"].get(model_key)
    health = projection["last_health"].get(model_key)
    health_success = projection["last_health_success"].get(model_key)
    audit = projection["audits"].get(model_key)
    history = projection["recent"].get(model_key, [])
    clean_health = bool(
        health and health.get("available") and health.get("success"))
    entry = make_cache_entry(
        status=(state.get("status", "unknown") if has_result else "unknown"),
        degraded_source=state.get("degraded_source"),
        degraded_since=_known_ts(state.get("degraded_since")),
        uptime_pct=state.get("uptime_pct") if has_result else None,
        last_test=benchmark,
        last_success_test=success,
        last_success_epoch=(success or {}).get("ts_epoch"),
        last_benchmark_epoch=(benchmark or {}).get("ts_epoch"),
        last_health_epoch=(health or {}).get("ts_epoch"),
        last_health_success=(clean_health if health else None),
        last_health_error=(health.get("error")
                           if health and not clean_health else None),
        last_health_ttft_ms=(health or {}).get("ttft_ms"),
        last_health_request_id=(health or {}).get("request_id"),
        last_health_success_epoch=(health_success or {}).get("ts_epoch"),
        last_audit_epoch=(audit or {}).get("ts_epoch"),
        last_audit_result=audit,
        last_probe_epoch=projection["probe_epochs"].get(model_key),
        last_probe_result=projection["probes"].get(model_key),
        first_ts_epoch=_known_ts(state.get("first_ts_epoch")),
        total_tests=state.get("total_tests", 0),
        total_success=state.get("total_success", 0),
        recent_history=history,
        reliability_score=state.get("reliability_score"),
        trends=_trends_from_json(state.get("trends_json")),
        _scores_version=len(history),
    )
    # ``_write_seq`` is the projection marker: presence means this entry's
    # sequence is the durable one. A model with retained rows but no state row
    # has no durable sequence, so 0 is not an adoption (S2-35-03).
    _install_projection_marker(
        entry, state, has_result=has_result, history=history)
    memo = _pending_retry_memo(projection["last_results"].get(model_key))
    if memo is not None:
        entry["_pending_retry"] = memo
    return entry


def _reset_cache_projection_after_open() -> None:
    """Rebuild every served cache entry from the database generation opened.

    ``init`` is re-entrant. The cache may still hold every projection field -
    status, outage state, uptime, trends, reliability, last-run slots, history,
    and counters - from the file that was just retired. Resetting only the
    counters/sequence left the retired status/analysis served and persisted
    into the replacement (S2-33-06). ``_open_database_projection`` loads the
    replacement's maps, ``_rebuilt_cache_entry`` rebuilds each entry in place,
    and ``_publish_state_projection`` installs the new sequence. Normal startup
    opens before the cache is populated, so this is a no-op there.
    """
    if not model_cache:
        return
    projection = _open_database_projection(set(model_cache))
    for model_key, entry in list(model_cache.items()):
        entry.clear()
        entry.update(_rebuilt_cache_entry(model_key, projection))
        _publish_state_projection(entry)
    invalidate_metrics_cache()
    update_healthy_model_count()


def init(db_path: Path | None = None):
    """Open the database, set PRAGMAs, create tables. Call once at startup.

    Re-entrant: a second call releases the previous database first, so no old
    write connection or pooled reader survives into the new file. Holds
    ``_db_open_lock`` for the whole body: it, ``close()``, and WAL recovery are
    the only paths that replace the connection generation.
    """
    global _write_conn, _closed, _reopen_error
    from backend import migrations

    with _db_open_lock:
        path = db_path or SQLITE_PATH
        # ``_close_locked`` is the body ``close()`` runs under this same lock.
        # The lifecycle flag is cleared only after that teardown, so a reader
        # can never observe "open" while the previous file is still live.
        if _write_conn is not None or _read_pool:
            _close_locked()
        _begin_generation(path)
        try:
            _reopen_error = None
            # A fresh database (or a test's re-init) must not inherit archive
            # reservations or deferrals from the previous file.
            with _archiving_lock:
                _archiving_keys.clear()
                _deferred_archives.clear()
            # Cold-fold refusals and quarantines name periods of the previous
            # file, never this one.
            cold_db.reset_generation()
            path.parent.mkdir(parents=True, exist_ok=True)
            # The previous database's WAL pair. Captured before the open because
            # a failing read can remove it (SQLite checkpoints/deletes on
            # journal mode change) before it reports the corruption.
            had_wal_pair = any(
                path.with_name(path.name + suffix).exists()
                for suffix in ("-wal", "-shm")
            )

            tmp = None
            try:
                # A WAL pair that describes a different database is refused
                # from the raw headers, before SQLite can apply its frames to
                # (and checkpoint them into) the main file.
                storage.check_wal_pair(path)
                # The ledger's future-schema rule runs before any layout
                # convergence: refusing after the VACUUM would leave the newer
                # file physically rewritten by the older build.
                tmp = _connect_for_layout(path)
                current_ps, auto_vacuum = storage.converge_layout(tmp)
                _apply_pragmas(tmp)
                _bootstrap_schema(tmp, migrations)
            except sqlite3.DatabaseError as e:
                # A lock, I/O failure, or malformed file must never be reported
                # as the other; fail closed and never unlink anything here.
                _close_quietly(tmp)
                raise storage.database_boot_error(
                    path, e, had_wal_pair=had_wal_pair) from e
            except BaseException:
                # A refused future schema or a missing column (RuntimeError)
                # must not leak the setup connection for the process lifetime.
                _close_quietly(tmp)
                raise

            with _write_lock:
                try:
                    _open_write_conn()
                except sqlite3.DatabaseError as e:
                    raise storage.database_boot_error(
                        path, e, had_wal_pair=had_wal_pair) from e
            cold_db.load_cold_columns(_write_conn, _write_lock)
            _reset_cache_projection_after_open()
            log.info("Database initialized: %s (page_size=%d, auto_vacuum=%d)",
                     path, current_ps, auto_vacuum)
        except BaseException:
            # A refused/failed boot is a closed lifecycle, not a zombie: a read
            # after it must not open (or create) a database the writer never
            # accepted. Set before re-raising so no caller can observe "open".
            _closed = True
            _shutdown_write_executor()
            raise


def maintain_storage(deleted: dict[str, int] | None = None):
    """Bound storage growth after cleanup (see ``backend.storage``).

    The writer connection is captured *before* the generation check, so the two
    orders a swap can take are both safe: a swap that lands first makes the
    admitted generation stale and refuses this pass, while a swap that lands
    after the capture leaves the retired (closed) connection in hand and its
    first statement fails. Neither order can reach the new file.
    """
    conn = _write_conn
    _refuse_stale_generation()
    return storage.maintain_storage(conn, _write_lock, deleted)


def close():
    """Close database connections cleanly. Call at shutdown.

    Takes ``_db_open_lock`` so it cannot interleave with ``init`` or a WAL
    recovery - the other two paths that replace the connection generation. A
    recovery that acquired ``_write_lock`` between the writer teardown and the
    pool teardown used to resurrect a writer after close.
    """
    with _db_open_lock:
        _close_locked()


def _close_locked():
    """The close body. The caller holds ``_db_open_lock``.

    Bounded wait: a wedged writer must not hang shutdown forever. Reentrancy
    from a thread that already holds ``_write_lock`` is refused - RLock would
    otherwise let that thread close the connection mid-transaction and lose
    the pending writes.
    """
    global _write_conn, _wal_identity, _pool_generation, _closed, _generation
    # Scheduled repairs read the database being closed; cancel them before the
    # writer/read pool teardown. Their generation guard would refuse the apply
    # anyway, but cancellation keeps the task from waiting on a dead pool.
    cancel_adoption_repairs()
    # The column snapshot and the refusals describe the database generation
    # being closed: a later init on another file must not inherit either.
    cold_db.reset_columns()
    cold_db.reset_generation()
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
        # Atomic with the writer teardown: a recovery that takes _write_lock
        # sees the closed lifecycle instead of reopening a writer whose
        # process is shutting down. The bump makes a worker that dequeued
        # under this generation fail its first transaction helper instead of
        # re-reading a writer that a following init() may already have opened.
        _closed = True
        _generation += 1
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
    # Outside both locks: a queued write may still be waiting for _write_lock,
    # and it can only fail now. Cancelling it keeps close() bounded.
    _shutdown_write_executor()
    # Decoded chunks belong to the database generation that just closed; a
    # re-init or a test's next database must not be served cached rows.
    coldstore.clear_cache()


def _read_conn(*, register: bool = False) -> sqlite3.Connection:
    """Get a read connection from the persistent pool.

    Pooled connections are validated per checkout. Before checkout, a replaced
    -wal/-shm file triggers a full-generation reopen (``SELECT 1`` cannot see
    that condition). A still-unhealed replacement is not handed out: the query
    would fail with a raw ``disk I/O error`` after a second drain, so it raises
    the explicit recovery message instead. After ``close()`` every read fails
    loudly: ``sqlite3.connect`` would otherwise create a new empty database at
    the configured path.

    ``register`` counts the checkout in ``_read_active`` *while the pool lock is
    held*: ``_drain_readers`` closes the pool under that same lock, so it
    cannot observe zero readers while a connection has already left the pool.
    ``_ReadConn`` passes it; direct callers that hand the connection back with
    ``_return_read_conn`` keep the unregistered form and must pass the
    generation they captured before the checkout.
    """
    global _read_active
    if _closed:
        raise sqlite3.ProgrammingError("database is closed")
    status = _recover_if_wal_replaced()
    if status is False:
        raise sqlite3.OperationalError(_RECOVERY_PENDING_MSG)
    with _read_pool_lock:
        while _recycling:
            _read_idle.wait()
        # The entry check can pass just before close() sets the flag and then
        # wait here for the pool lock. Re-check after the wait: close() drains
        # the pool, and a later _connect would recreate a 0-byte database at a
        # path that was moved or removed during shutdown.
        if _closed:
            raise sqlite3.ProgrammingError("database is closed")
        while _read_pool:
            conn = _read_pool.pop()
            try:
                conn.execute("SELECT 1").fetchone()
                if register:
                    _read_active += 1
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
            if _closed:
                raise sqlite3.ProgrammingError("database is closed")
            try:
                conn = _connect(str(_db_path), check_same_thread=False)
                _apply_pragmas(conn, read_only=True, reduced=reduced)
                conn.row_factory = sqlite3.Row
                if register:
                    _read_active += 1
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


def _return_read_conn(
    conn: sqlite3.Connection | None, *, discard: bool = False, gen: int,
):
    """Return a read connection to the pool.

    The generation tag is compared here, inside the pool lock, and nowhere
    else: a recovery can complete between the caller's bookkeeping and this
    call, bumping ``_pool_generation`` after the caller would have compared it.
    Pooling a connection from the replaced generation is the defect that left
    ``SELECT 1`` passing (it never touches the pager) and the next real query
    failing with ``disk I/O error``. A discarded, errored, recycling,
    stale-generation, or post-close connection is closed instead of pooled:
    after ``close()`` a late return would otherwise be served to the next
    ``init()``.
    """
    if conn is None:
        return
    with _read_pool_lock:
        if (not discard and gen == _pool_generation and not _recycling
                and not _closed and _write_conn is not None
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
        # The checkout registers itself before it leaves the pool lock, so the
        # drain can never see zero readers while this connection is held.
        self._gen = _pool_generation
        self._conn = _read_conn(register=True)
        return self._conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        # The generation comparison belongs to ``_return_read_conn``: a reopen
        # can complete after this exit's bookkeeping, so comparing here would
        # read the generation before that bump and pool the stale connection.
        global _read_active
        discard = self._discard or exc_type is not None
        conn, self._conn = self._conn, None
        with _read_pool_lock:
            if _read_active > 0:
                _read_active -= 1
            _read_idle.notify_all()
        _return_read_conn(conn, discard=discard, gen=self._gen)
        if (isinstance(exc_val, sqlite3.OperationalError)
                and "disk I/O error" in str(exc_val)
                and time.monotonic() - _last_recovery_attempt
                > _RECOVERY_RETRY_BACKOFF_SECS):
            # A replacement can land between the checkout identity check and
            # the query. Recover now so the next read is coherent; this one
            # still reports the error (the connection is already returned).
            # The checkout's own attempt already ran the bounded drain, so the
            # backoff keeps one failed read to one attempt.
            try:
                _recover_if_wal_replaced()
            except Exception as e:
                log_error("WAL replacement recovery failed", e)
        return False


class ChartRead:
    """One chart response's read snapshot and materialized cold row set.

    ``conn`` and ``source`` are the connection and ``FROM`` source every
    sub-query of one response reads; ``source`` is ``test_results`` when no
    cold chunk overlaps the window and the raw-plus-cold union otherwise.
    Holding both here, instead of re-opening a bridge per sub-query, is what
    makes a chart response decode each overlapping chunk once and read one
    snapshot.
    """

    __slots__ = ("conn", "model_key", "since", "source", "until")

    def __init__(self, conn, source, model_key, since, until):
        self.conn = conn
        self.source = source
        self.model_key = model_key
        self.since = since
        self.until = until


@contextlib.contextmanager
def chart_read(model_key: str, since: float | None, until: float | None = None):
    """Yield the one :class:`ChartRead` a chart response uses.

    Every sub-query of one chart build - the primary range, the cross-type
    overlay, the range/total reliability counts, and the capped record fetch
    for C/S - passes this object instead of opening its own read connection and
    cold bridge. The window is the caller's full request range: every
    sub-query's own bounds are at or inside it (the overlay bound is the newest
    plotted cell end, capped by ``until``), so one materialization covers all
    of them and no sub-query can silently fall back to raw rows.

    The transaction boundaries are ``cold_db._cold_rows``'s: ``BEGIN DEFERRED``
    before the chunk lookup pins one snapshot through the whole response, and
    the exit commits or rolls it back on success, error, and cancellation. The
    scope is synchronous and is opened and closed inside the one thread call
    that builds the response; it is never held across an ``await`` or a
    request.

    The window is also where the hard row ceiling is enforced: a chart's Max
    range has no page cursor, so ``cold_db._cold_rows`` counts the whole window
    before decoding and raises ``ColdWindowTooLarge``; the builder maps that to
    a 400. A window inside the ceiling costs one indexed ``COUNT`` extra.
    """
    with _ReadConn() as conn:
        if conn.in_transaction:
            # A pooled reader must never carry a previous request's snapshot
            # into this response; the bridge can only own its own boundary
            # when the connection starts outside a transaction.
            conn.rollback()
        with cold_db._cold_rows(
                conn, model_key=model_key, since=since, until=until,
                finals_only=True, owns_transaction=True,
                row_budget=st.MAX_WINDOW_ROWS) as source:
            yield ChartRead(conn, source, model_key, since, until)


@contextlib.contextmanager
def raw_read(model_key: str, since: float | None, until: float | None = None):
    """Yield a :class:`ChartRead` that reads raw rows only.

    A chart whose range ``recent_history`` already covers is served from RAM,
    but its cross-type overlay is still one SQL read. This scope opens one read
    connection and one ``BEGIN DEFERRED`` snapshot and yields ``test_results``
    as the source; it never queries ``cold_chunks``.

    The window is the current RAM cache's, not a storage guarantee: the fold
    frontier follows the raw window in force when a period became due, so after
    a reload raises ``recent_history`` above that frontier a row the cache holds
    can be chunk-only here. This path stays raw-only by design - the round-26
    memory bound and the one-pass contract require a RAM-covered range not to
    decode chunks - and the primary series comes from the RAM cache, so only
    this overlay can be short in that configuration.
    """
    with _ReadConn() as conn:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN DEFERRED")
        try:
            yield ChartRead(conn, cold_db.RAW_SOURCE, model_key, since, until)
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            if conn.in_transaction:
                conn.commit()


@contextlib.contextmanager
def _chart_source(read, *, model_key, test_type=None, since=None, until=None,
                  finals_only=True, page=None, oldest_first=False,
                  row_budget=None, page_before=None, page_before_id=None):
    """Yield ``(conn, source)`` for one reader, reusing a chart read if given.

    A chart response passes its single :class:`ChartRead`, so every reader runs
    against the one materialized set and the one snapshot. A standalone caller
    keeps its own pooled connection and cold bridge exactly as before, which
    also keeps the cheap raw-only and metadata-edge paths for callers that are
    not a chart build. ``row_budget`` reaches ``_cold_rows`` only on the
    standalone path: a reused chart read already enforced it for its window.
    """
    if read is not None:
        yield read.conn, read.source
        return
    with _ReadConn() as conn, cold_db._cold_rows(
            conn, model_key=model_key, test_type=test_type, since=since,
            until=until, finals_only=finals_only, page=page,
            oldest_first=oldest_first, row_budget=row_budget,
            page_before=page_before, page_before_id=page_before_id) as source:
        yield conn, source


# ── Write transaction boundaries ───────────────────────────────────────────


def _execute_write(sql: str, params=()) -> sqlite3.Cursor:
    """Execute one write statement, rolling back if it fails.

    A failed statement must never leave its implicit transaction open - a later
    unrelated commit() would publish a write the caller was told had failed.
    Callers hold ``_write_lock``, and the generation check runs before the
    connection is even read, so a retired worker cannot touch the new file.
    """
    _refuse_stale_generation()
    conn = _write_conn
    if conn is None:
        raise sqlite3.ProgrammingError("database write connection is closed")
    try:
        return conn.execute(sql, params)
    except BaseException:
        conn.rollback()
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
    ``commit()``. SQLite raises on ``SQLITE_FULL``/``SQLITE_IOERR``/
    ``SQLITE_BUSY`` while leaving the transaction open, so without the rollback
    the next commit would publish the failed rows and a retry would duplicate
    them. Callers hold ``_write_lock``; the generation check runs before the
    connection is read, so a worker admitted under a retired generation is
    refused rather than writing into the connection a second ``init`` opened.
    """
    _refuse_stale_generation()
    conn = _write_conn
    if conn is None:
        raise sqlite3.ProgrammingError("database write connection is closed")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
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


def _admitted_write(call, generation: int):
    """Wrap one submitted write with the database generation it was admitted to.

    The admission is thread-local: the db-owned executor has one worker, and
    the value is set and restored around exactly one call, so a later write on
    the same thread cannot inherit it. ``__name__``/``__qualname__`` are copied
    from the target because executor recorders (and profilers) identify the
    submitted callable by them.
    """
    def admitted():
        previous = getattr(_write_admission, "generation", None)
        _write_admission.generation = generation
        try:
            return call()
        finally:
            _write_admission.generation = previous

    target = getattr(call, "func", call)
    admitted.__name__ = getattr(target, "__name__", "run_write")
    admitted.__qualname__ = getattr(target, "__qualname__", admitted.__name__)
    return admitted


async def run_write(fn, *args, _expected_generation: int | None = None, **kwargs):
    """Run a blocking durable write on the db-owned executor without abandoning it.

    Returns ``(result, cancelled)``. The write reaches its commit or rollback
    before this returns. Repeated cancellation cannot abandon the drain: every
    ``CancelledError`` is recorded and the same future is re-shielded, so a
    shutdown loop that cancels once per round still learns the durable outcome.
    The pending write is bounded by SQLite's own busy/statement timeout.

    This is the one owner of "a durable write runs here". The dedicated
    single-thread executor is the whole point: the loop's default executor also
    runs chart/history builders and metadata fetches, and a read burst there
    queued a commit behind 15-20 s of unrelated work. One worker is enough
    because ``_write_lock`` already serializes writers. Every durable writer
    submits through this function - results (insert + state upsert, buffered
    batcher and archive prune), audit/probe rows and retention purges, push
    subscription writes, registry/archive/config sync, model and provider
    metadata, trend persistence, and storage maintenance. Reads, CPU work, and
    network calls stay on the loop's default executor through
    ``asyncio.to_thread``; the boot sequence (``init``: migrations and layout
    VACUUM) and ``close`` own the executor's lifetime, so they cannot run on it.

    ``_expected_generation`` is for a sequence that began earlier - an async
    result/retry path that adopted durable state across an ``await``, a reload
    that flushed a batcher before writing its analysis. The generation is
    captured when that sequence starts and passed here, so a re-entrant
    ``init``/``close`` in between refuses the write instead of committing into
    the replacement database. A caller may also set it on the target callable
    (``fn._expected_generation``), which lets a multi-step sequence keep the
    submission call shape unchanged. Omitted, the current generation is
    captured at submission as before.

    The generation is recorded on the worker thread for the call. If
    ``init``/``close`` replace the writer before the worker reaches its
    transaction, the helper refuses the write (reported as a failure) instead of
    committing into the new database.
    """
    if _expected_generation is None:
        _expected_generation = getattr(fn, "_expected_generation", None)
    generation = _generation if _expected_generation is None else _expected_generation
    executor = _write_executor
    if executor is None:
        log_error("Write refused: the database write executor is closed", False)
        return False, False
    loop = asyncio.get_running_loop()
    try:
        call = functools.partial(fn, *args, **kwargs) if (args or kwargs) else fn
        fut = asyncio.ensure_future(loop.run_in_executor(
            executor, _admitted_write(call, generation)))
    except RuntimeError as e:
        # A close can retire the executor between the read above and submit().
        log_error("Write refused: the database write executor is shut down", e)
        return False, False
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
            if isinstance(e, _RetiredWriteGeneration):
                # The next generation already owns the writer; this is a
                # refused write, not a store failure, so no traceback.
                log.warning("Write refused: %s", e)
            elif cancelled:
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
# The two lifetime counters are additive: a later write's value is this write's
# staged value plus its own increment, so compensation subtracts the delta.
_ADDITIVE_COUNTER_KEYS = frozenset(("total_tests", "total_success"))


def _snapshot_cache_entry(entry: dict) -> dict:
    """Capture the entry's pre-write view before staging a result."""
    return dict(entry)


def _staged_cache_entry(entry: dict) -> dict:
    """Capture the write-owned values after staging and before the await."""
    return {key: entry.get(key) for key in _WRITE_OWNED_KEYS}


def _compensate_cache_entry(entry: dict, snapshot: dict, staged: dict, appended):
    """Undo this write's changes, per key, without clobbering other owners.

    Durable state is authoritative: if SQLite rejected the result, the cache
    must not claim it was recorded. A whole-entry restore would revert keys
    another owner changed while this write awaited, so each write-owned key is
    restored only when this write changed it and its staged value is current.

    The lifetime counters are additive, so a later surviving row of the same
    model may already have overwritten this row's staged value (a dropped-first
    batch): the dropped increment is subtracted from the later total instead of
    being skipped. That is what lets the later row's durable projection be
    re-derived from the surviving window.

    The appended history record is removed by identity. ``_scores_version``
    never decreases (a bump is harmless; a rewind would serve stale answers).
    The projection is republished after the restore, so a commit point that
    snapshots this entry on the write executor can never persist the failed
    write's values.
    """
    for key in _WRITE_OWNED_KEYS:
        old = snapshot.get(key)
        staged_value = staged.get(key)
        if staged_value == old:
            continue
        current = entry.get(key)
        if (key in _ADDITIVE_COUNTER_KEYS
                # A later write built on this row's increment, so equality with
                # the staged value is not required: subtract this row's delta.
                and isinstance(old, int) and not isinstance(old, bool)
                and isinstance(staged_value, int)
                and not isinstance(staged_value, bool)
                and isinstance(current, int) and not isinstance(current, bool)
                and staged_value > old and current > staged_value):
            entry[key] = current - (staged_value - old)
            continue
        if current != staged_value:
            continue
        entry[key] = old
    if appended is not None:
        _unstage_history_record(entry, appended)
        entry["recent_history"] = [
            record for record in entry.get("recent_history", []) if record is not appended
        ]
    _publish_state_projection(entry)


def _refresh_compensated_analysis(entry: dict, model_key: str) -> None:
    """Recompute the served analysis from the entry's surviving window.

    A dropped row can leave counters that a later same-batch row overwrote and
    an uptime/trend map computed while the dropped record was still in the
    window. After compensation removes it, the one analysis owner recomputes
    from the corrected history so the commit point can persist exactly what the
    cache serves.
    """
    entry["uptime_pct"] = _entry_uptime_pct(entry)
    stats.refresh_entry_analysis(entry)
    _publish_state_projection(entry)


def _post_drop_lifetime_projection(durable, records) -> tuple:
    """The post-drop ``(total_tests, total_success, first_ts_epoch)``.

    One owner for the arithmetic shared by the private compensated cache view
    and the batch commit point. ``durable`` is the committed lifetime
    projection; ``records`` are the staged history rows that survive the
    batch. Additive counters cannot be repaired from a dropped row's own
    snapshot: two overlapping drops each staged the other's increment, so the
    second snapshot no longer describes the live total. The durable row plus
    the rows that are still staged is the only authoritative basis, and it
    covers a drop staged while an earlier batch was in flight.

    The counters use the one saturating increment owner, so the cache view and
    the row ``upsert_model_state`` persists agree even at the storable ceiling.
    The start is monotone over surviving history: a dropped first record must
    not restore the pre-write ``None`` when a later record is durable.
    """
    total_tests = _bounded_int(durable[0], "total_tests")
    total_success = _bounded_int(durable[1], "total_success")
    start = _known_ts(durable[2])
    for record in records:
        inc_tests, inc_success = _counter_increments(
            record.get("retry_attempt"), record.get("available"))
        total_tests = _saturating_increment(
            total_tests, inc_tests, "total_tests")
        total_success = _saturating_increment(
            total_success, inc_success, "total_success")
        ts = _known_ts(record.get("ts_epoch"))
        if ts is not None and (start is None or ts < start):
            start = ts
    return total_tests, total_success, start


def _reconcile_lifetime_projection(entry: dict, durable, records) -> None:
    """Re-derive the lifetime projection from durable state plus staged rows.

    One owner for the post-drop counter/start repair (S2-32-05/-06/-08).
    ``durable`` is ``(total_tests, total_success, first_ts_epoch)`` read from
    the live database for this model; ``records`` are the staged history rows
    that survive the batch. The arithmetic is shared with the batch commit
    point (``_post_drop_lifetime_projection``), so the private cache view and
    the persisted row cannot disagree.
    """
    total_tests, total_success, start = _post_drop_lifetime_projection(
        durable, records)
    entry["total_tests"] = total_tests
    entry["total_success"] = total_success
    entry["first_ts_epoch"] = start
    _bump_entry_versions(entry)
    _publish_state_projection(entry)


def _staged_history_records(entry: dict) -> list:
    """The entry's staged (not yet durable) records, in served order."""
    return [record for record in entry.get("recent_history", [])
            if _is_staged_history(entry, record)]



def _compensated_entry_copy(model_key: str, drops: list) -> dict | None:
    """A private entry view with every dropped row's effect removed.

    The batched commit point runs on the write executor, so it must not mutate
    the event loop's live entry. ``drops`` carries ``(appended record,
    compensation tokens)`` in staging order. Drops are applied newest-first:
    the newest dropped row's staged value is still the current total, so its
    restore lands on the previous drop's staged value and the next restore can
    run. Staging-order compensation left the older drop's increment behind when
    both snapshots overlapped (S2-32-05); the caller additionally re-derives
    the lifetime counters from durable state plus the surviving batch rows.
    Returns ``None`` when the model has no live entry.
    """
    entry = model_cache.get(model_key)
    if entry is None:
        return None
    repaired = dict(entry)
    repaired["recent_history"] = list(entry.get("recent_history") or [])
    staged_history = entry.get(_STAGED_HISTORY_KEY)
    if isinstance(staged_history, set):
        repaired[_STAGED_HISTORY_KEY] = set(staged_history)
    for appended, compensation in reversed(drops):
        snapshot, staged_cache, _test_type = compensation
        _compensate_cache_entry(repaired, snapshot, staged_cache, appended)
    _refresh_compensated_analysis(repaired, model_key)
    return repaired


def _rollback_failed_write(entry, snapshot, staged, appended, test_type,
                           model_key: str | None = None):
    """Compensate a write the durable store rejected and end its test state.

    Shared by both record paths (immediate failure and a cancellation whose
    drain reported failure) so the compensation, the testing flag, and the
    cache/healthy-count invalidation cannot drift between them. When the model
    key is known, the analysis is re-derived from the surviving history after
    the failed record is removed.
    """
    _compensate_cache_entry(entry, snapshot, staged, appended)
    if model_key is not None:
        _refresh_compensated_analysis(entry, model_key)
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


# ── Cold tier: fold (chunk mechanics live in backend.cold_db) ──────────────
#
# The read bridge, the per-period encoder, the refusal bookkeeping, and the
# chunk rewrites are owned by ``backend.cold_db``; this module owns the
# transaction they run in, the executor pacing, and the persistence API that
# surrounds them.
#
# A full batch means more periods are due; drain the backlog without waiting
# for the next cleanup interval, but yield the event loop between passes.
_COLD_FOLD_BACKLOG_DELAY = 0.5
# The rotating scan can select a full window that is entirely refused (a
# poisoned prefix longer than the capped refusal registry). Waiting the whole
# cleanup interval for the next window would make one rotation take hours, so a
# full selection that folded fewer than a batch retries after the first refusal
# backoff instead: prompt enough to walk the prefix, slow enough not to spin.
_COLD_FOLD_ROTATE_DELAY = 60.0


def _cold_fold_disabled() -> dict:
    return {"enabled": False, "chunks": 0, "rows": 0, "merged": 0}


def select_cold_fold_groups(now: float | None = None) -> dict:
    """Select the due fold groups on one read snapshot, outside the writer.

    On a large raw backlog the ``GROUP BY``/``ORDER BY`` scan takes seconds.
    ``cold_fold_loop`` runs this function on the loop's default executor, not
    on the single-thread write executor, so result writes stay admitted while
    the scan runs; the fold transactions themselves are a separate write pass.
    Each selected group is re-read inside its own transaction, so a group that
    vanished or stopped being foldable between selection and the transaction
    contributes nothing (``cold_db._fold_one_group`` returns 0).

    The raw window is read here, at selection time, and is deliberately not
    re-checked inside the fold transactions. A hot reload that enlarges the
    window between the scan and a group's transaction therefore does not unfold
    the selected period: it was due when it was chosen, the fold is lossless
    (every column round-trips, and the window-aware readers union the chunk),
    and a reader asking for the now-larger window still gets the rows. The
    window is a fold frontier, not a storage guarantee, so nothing is rejected
    for that race.

    Returns ``{"enabled", "groups", "limit", "now"}``. A disabled tier or a
    closed store returns ``enabled: False`` and no groups. The window rotates:
    the selection resumes after the last group a previous pass returned, so a
    poisoned prefix longer than the capped refusal registry cannot hide the
    groups behind it forever (``cold_db.next_fold_groups`` owns the cursor).
    """
    now_ts = time.time() if now is None else now
    if _write_conn is None:
        return {"enabled": False, "groups": [], "limit": 0, "now": now_ts}
    window = c.raw_detail_window_seconds
    if window is None:
        return {"enabled": False, "groups": [], "limit": 0, "now": now_ts}
    period = int(c.cold_chunk_period_seconds)
    window_start = now_ts - window
    batch = int(c.cold_fold_batch_chunks)
    # A backed-off group would otherwise occupy a batch slot on every pass and
    # keep ``chunks`` below the batch, which makes cold_fold_loop fall back to
    # the cleanup cadence and throttles a backlog. Over-select by the whole
    # bounded refusal registry, not by one batch, and rotate: the registry is
    # capped at ``cold_db._MAX_REFUSALS`` (256), so without the cursor a
    # poisoned prefix longer than the cap filled every oldest window forever.
    # ``next_fold_groups`` resumes after the previous window and wraps when the
    # walk ends, so the effective reach is the whole due set.
    limit = batch + cold_db.refusal_count()
    with _ReadConn() as conn:
        groups = cold_db.next_fold_groups(conn, window_start, period, limit)
    return {"enabled": True, "groups": groups, "limit": limit, "now": now_ts}


def fold_cold_groups(selection: dict) -> dict:
    """Fold the groups one selection pass found, one transaction per group.

    Runs on the db-owned write executor. A group takes ``cold_cap_lock`` before
    ``_write_lock`` (the one lock order, cap -> write): a hot reload reads the
    stored chunk shape and applies a candidate cap while holding the same lock,
    so a chunk committed here cannot slip between that read and its apply. A
    refused group rolls back alone; earlier commits survive, and a direct
    ``_write_lock`` waiter is released between groups. Returns
    ``{"enabled", "chunks", "rows", "merged"}``.
    """
    if not selection.get("enabled"):
        return _cold_fold_disabled()
    if _write_conn is None or c.raw_detail_window_seconds is None:
        return _cold_fold_disabled()
    groups = selection.get("groups") or []
    selected_now = selection.get("now")
    now_ts = time.time() if selected_now is None else float(selected_now)
    period = int(c.cold_chunk_period_seconds)
    codec, level = cold_db.cold_codec()
    chunks = rows_deleted = merged = 0
    for group in groups:
        with cold_cap_lock, _write_lock, _write_transaction():
            outcome = cold_db._fold_one_group(
                _write_conn, group, period, codec, level, now_ts,
                project=_row_to_dict, sanitize=single_line,
            )
            if not outcome:
                continue
            deleted, encoded, was_merged = outcome
            if not encoded:
                continue
            chunks += 1
            rows_deleted += deleted
            merged += int(was_merged)
    if rows_deleted:
        maintain_storage({"test_results": rows_deleted, "cold_chunks": chunks})
        log.info(
            "Cold fold: %d chunk(s), %d row(s) moved, %d merged",
            chunks, rows_deleted, merged,
        )
    return {"enabled": True, "chunks": chunks, "rows": rows_deleted,
            "merged": merged}


def fold_cold_once(now: float | None = None) -> dict:
    """One synchronous fold pass: select, then fold. Used by tests/tools.

    The background loop splits the two phases so the selection scan does not
    occupy the write executor; a direct caller uses this composition.
    """
    return fold_cold_groups(select_cold_fold_groups(now))


def max_cold_chunk_row_count() -> int:
    """Largest ``cold_chunks.row_count`` on disk, or 0 when the tier is empty.

    Read-only observability for the configuration guard: a live
    ``metrics.cold_fold_max_rows`` reduction below this value is legal for
    reads (each chunk carries its own decode ceiling), but it means the
    document no longer describes the data already stored. The coordinator
    refuses such a reload rather than letting the next fold refuse every
    period. Never raises for an empty or closed database.
    """
    return _max_cold_chunk_column("row_count")


def max_cold_chunk_decode_rows() -> int:
    """Largest stored ``cold_chunks.decode_row_cap``, or 0 when empty.

    The decode ceiling each stored payload promised, for the same config guard
    and for operators: this is what a reduction must not silently invalidate.
    """
    return _max_cold_chunk_column("decode_row_cap")


def _max_cold_chunk_column(column: str) -> int:
    """``MAX(column)`` over the cold store; 0 when there is nothing to report."""
    if column not in ("row_count", "decode_row_cap"):
        raise ValueError(f"unsupported cold_chunks column {column!r}")
    if _write_conn is None:
        return 0
    with _ReadConn() as conn:
        row = conn.execute(
            f"SELECT MAX({column}) FROM cold_chunks WHERE kind = ?",
            (cold_db.COLD_KIND,),
        ).fetchone()
    value = row[0] if row is not None else None
    return int(value) if value else 0


async def cold_fold_loop():
    """Drain due periods between cleanups, then follow the raw window.

    Two phases per pass: the due-group scan runs on the default executor (a
    read snapshot), then the fold transactions run on the db-owned write
    executor. Splitting them is what keeps result writes admitted during a
    seconds-long backlog scan; the scan itself never touches the writer. The
    scheduler stays responsive because neither phase runs on the event loop.
    """
    while not st._shutting_down:
        try:
            selection = await asyncio.to_thread(select_cold_fold_groups)
        except Exception as e:  # a scan failure must not kill the tracked task
            log_error("Cold fold selection failed", e)
            selection = None
        if st._shutting_down:
            break
        if isinstance(selection, dict):
            result, cancelled = await run_write(fold_cold_groups, selection)
            if cancelled or st._shutting_down:
                break
        else:
            cancelled = False
            result = None
        groups = selection.get("groups") if isinstance(selection, dict) else None
        limit = selection.get("limit") if isinstance(selection, dict) else 0
        full_window = (bool(limit) and isinstance(groups, list)
                       and len(groups) >= limit)
        if not isinstance(result, dict):
            delay = c.cleanup_interval  # a refused pass: retry at cleanup cadence
        elif (result.get("chunks") or 0) >= c.cold_fold_batch_chunks:
            delay = _COLD_FOLD_BACKLOG_DELAY
        elif full_window:
            # The window was full but folded less than a batch: rotate through
            # the refused prefix instead of stalling for the cleanup interval.
            delay = _COLD_FOLD_ROTATE_DELAY
        else:
            delay = c.cleanup_interval
        await asyncio.sleep(delay)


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


def _write_seq_cas(column: str = "write_seq") -> str:
    """The one type-robust expression for a stored writer sequence.

    Only a stored INTEGER the writer can advance and persist without relying
    on a rebase is a sequence this writer may order against: ``0 .. MAX-3``.
    A foreign/edited TEXT/REAL, a negative cell, and the last two storable
    values (``MAX-1``/``MAX``, where the next ``+1`` cannot be persisted) read
    as 0. ``MAX-2`` also reads as 0: it is the last value from which a normal
    ``+1`` can be persisted, but a batch that dropped the ``MAX-1`` row and
    rebased its survivor to 1 must still be able to replace it, or a flush that
    returned True silently loses the row's state. Casting a numeric TEXT
    spelling would honour a magnitude the next write can never pass, and a
    near-ceiling row could not repair itself. ``_next_write_seq`` rebases the
    cache to 1 before producing ``MAX-1``; this normalization is the write-lock
    half of that one repair, so the rebased snapshot is accepted and the durable
    row is rewritten (S2-33-03, S2-34-03).
    """
    return (
        f"CASE WHEN typeof({column}) = 'integer' AND {column} >= 0 "
        f"AND {column} <= {_SQLITE_INT_MAX - 3} THEN {column} ELSE 0 END"
    )


def _write_seq_repair_sql(column: str = "write_seq") -> str:
    """Write a stored sequence back as an INTEGER with writer headroom.

    The repair half of ``_write_seq_cas``: the stored value when it is already
    a usable integer, otherwise 0. Reusing the CAS expression keeps the
    comparison and the rewrite on the same contract.
    """
    return _write_seq_cas(column)


def _analysis_update_sql() -> str:
    """The analysis half of the ON CONFLICT update, selected per writer.

    A result write owns the analysis the commit point just chose, so it must be
    able to write an explicit NULL (a purge clear). ``persist_trends`` and any
    other partial caller omit the flag and keep the COALESCE that never clears
    a column they did not compute.
    """
    return (
        "reliability_score = excluded.reliability_score, "
        "trends_json = excluded.trends_json"
    )


def upsert_model_state(model_key: str, state_kwargs: dict):
    """Insert or update model state row. Must be called from thread executor.

    ``archived``/``archived_by`` are excluded from the ON CONFLICT update; they
    belong exclusively to ``set_archived()``. ``write_seq`` is the per-model
    monotonic writer sequence, and its ``WHERE`` clause makes snapshot order -
    not commit order - decide which row survives.

    A result writer tags ``_analysis_owned`` because its caller chose the
    analysis at the commit point (the live projection or the purge decision);
    that writer assigns the two analysis columns directly so a clear is
    expressible. A partial writer keeps COALESCE, which preserves a column it
    did not compute.
    """
    if _write_conn is None:
        log_error(f"upsert_model_state: DB write connection is None for {model_key}")
        raise sqlite3.ProgrammingError("database write connection is closed")
    now = time.time()
    # The writer's own arithmetic (``+1`` on the sequence and lifetime
    # counters) must never meet a foreign magnitude it cannot store. Applying
    # the load-boundary contract here as well keeps a hot-edited/hot-cached
    # impossible value from failing the whole batch; the durable repair then
    # records the same reset.
    tt = _bounded_int(state_kwargs.get("total_tests", 0), "total_tests")
    ts_ok = _bounded_int(state_kwargs.get("total_success", 0), "total_success")
    seq = _bounded_int(state_kwargs.get("write_seq", 0), "write_seq")
    last_result_id = state_kwargs.get("last_result_id")
    if state_kwargs.get("_analysis_owned"):
        analysis_sql = _analysis_update_sql()
    else:
        analysis_sql = (
            "reliability_score = COALESCE(excluded.reliability_score, "
            "model_state.reliability_score), "
            "trends_json = COALESCE(excluded.trends_json, "
            "model_state.trends_json)"
        )
    with _write_lock:
        _execute_write(
            "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, uptime_pct, total_tests, total_success, first_ts_epoch, reliability_score, trends_json, archived, write_seq, last_result_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?) "
            "ON CONFLICT (model_key) DO UPDATE SET "
            "status = excluded.status, degraded_source = excluded.degraded_source, "
            "degraded_since = excluded.degraded_since, uptime_pct = excluded.uptime_pct, "
            "total_tests = excluded.total_tests, total_success = excluded.total_success, "
            "first_ts_epoch = CASE WHEN model_state.first_ts_epoch IS NULL "
            "OR typeof(model_state.first_ts_epoch) NOT IN ('integer', 'real') "
            "OR model_state.first_ts_epoch <= 0 "
            "THEN COALESCE(?, excluded.first_ts_epoch) "
            "ELSE model_state.first_ts_epoch END, "
            f"{analysis_sql}, "
            "last_result_id = COALESCE(excluded.last_result_id, model_state.last_result_id), "
            "write_seq = excluded.write_seq, updated_at = excluded.updated_at "
            "WHERE excluded.write_seq >= "
            f"{_write_seq_cas('model_state.write_seq')}",
            (model_key, state_kwargs["status"], state_kwargs.get("degraded_source"),
             state_kwargs.get("degraded_since"), state_kwargs.get("uptime_pct"), tt, ts_ok,
             state_kwargs.get("first_ts_epoch"), state_kwargs.get("reliability_score"),
             state_kwargs.get("trends_json"), seq, last_result_id, now,
             state_kwargs.get("first_ts_fallback")),
        )


def set_archived(model_keys: set[str], archived: bool, source: str | None = None) -> bool:
    """Set the archived flag for multiple models, persisting to SQLite.

    ``source`` (``'manual'`` or ``'auto'``) is stored in ``archived_by``;
    unarchiving always clears it. Missing state rows are created with status
    ``'unknown'``. Must run in the thread executor. The archive sequence uses
    ``prune_trailing_failures_and_set_archived`` so the flag shares the prune's
    transaction.

    Returns ``True`` only after the durable write committed, ``False`` when
    there was nothing to write (empty set) or the write connection is closed.
    A caller that claims an archive state in memory must use this signal, so
    memory cannot follow a write the database never received.
    """
    if not model_keys or _write_conn is None:
        return False
    with _write_lock, _write_transaction():
        _set_archived_locked(model_keys, archived, source, _write_conn)
    return True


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


class PruneOutcome(dict):
    """Deleted-row counts plus the models whose prune had to be skipped.

    A dict subclass so every existing caller and assertion keeps the counts;
    ``skipped`` tells ``archive_models`` which candidates must stay deferred
    (their raw delete and state recompute were rolled back) instead of being
    published as archived.
    """

    __slots__ = ("skipped",)

    def __init__(self, counts, skipped=()):
        super().__init__(counts)
        self.skipped = set(skipped)


def prune_trailing_failures_and_set_archived(model_keys, source: str) -> dict[str, int]:
    """Prune trailing failures (when opted in) and archive in ONE transaction.

    Archiving is a durable decision with two effects: the trailing failures are
    replaced by the last success when ``auto_archive.prune_failures`` is
    ``true``, and the model is marked archived. Two transactions let a failed
    or cancelled second step leave the first one committed - history deleted,
    model never archived - so the archive path spends one lock hold and one
    commit on both. The prune defaults to ``false``: archiving then persists
    the flag only and deletes no row (raw or cold), because the trailing
    failures are the record of why the model went offline. Either way the
    cache sync runs after the commit (it reads history and computes scores) and
    only when the whole unit succeeded. Must be called from the thread
    executor.

    A model whose prune needs an unreadable cold chunk is skipped on its own
    savepoint: its raw delete and state recompute roll back, the other models
    in the batch still commit, and ``PruneOutcome.skipped`` names it so the
    caller can defer exactly that candidate instead of failing the batch.
    """
    if not model_keys:
        return {}
    if _write_conn is None:
        # A no-op here would look like "nothing to prune" and let the caller
        # publish an archived projection the database never accepted.
        raise sqlite3.ProgrammingError("database write connection is closed")
    # One read: a concurrent reload must not split this archive between the two
    # behaviours.
    prune_failures = st.c.auto_archive_prune_failures
    with _write_lock:
        # Capture after the writer lock: init() cannot swap the connection
        # under it, so a pre-lock re-init retires A before the capture and the
        # prune's legitimate sync is not skipped as a stale generation
        # (A-FC-S2-1). The between-commit-and-sync guard below remains.
        generation = _generation
        with _write_transaction():
            # Start the transaction before the first savepoint: a SAVEPOINT
            # opened outside one becomes the transaction, and releasing it
            # would commit each model's prune before the archived flag is
            # written.
            _write_conn.execute("BEGIN IMMEDIATE")
            if prune_failures:
                deleted, cutoffs, recompute, skipped = (
                    _prune_trailing_failures_locked(model_keys, _write_conn))
            else:
                deleted, cutoffs, recompute, skipped = {}, {}, {}, set()
            if cutoffs:
                # The durable analysis repair runs on this transaction, not only
                # in the post-commit cache sync: a crash between commit and sync
                # would leave a map over the pruned trailing failures for the
                # next boot to reload and re-persist. The commit-point sync
                # persists a fresh map when a complete RAM window survived.
                _repair_analysis_after_delete(
                    _write_conn, cutoffs, pruned_after=True)
            archived = set(model_keys) - skipped
            if archived:
                _set_archived_locked(archived, True, source, _write_conn)
        # Move the deletion epoch after the commit and before the writer lock
        # is released: a persist_trends caller holding maps captured before this
        # prune must see the epoch move and refuse them, even in the window
        # before the post-commit cache sync. This is the one bump for this
        # purge; the sync below must not advance it a second time, or one prune
        # would exhaust a retrying refill's budget. A call that pruned nothing
        # must not bump: a racing no-op retry would otherwise look like a new
        # delete.
        if cutoffs:
            with _cache_history_lock:
                _bump_purge_generation_locked()
    _sync_after_prune(deleted, cutoffs, recompute, generation=generation)
    if skipped:
        st.log.warning(
            "%s-archive: skipped %d model(s) whose cold data could not prove "
            "a safe success cutoff: %s",
            single_line(str(source), 32), len(skipped),
            ", ".join(sorted(single_line(str(key), MAX_MODEL_KEY_LEN)
                             for key in skipped)),
        )
    return PruneOutcome(deleted, skipped)


def _prune_one_model_locked(conn, model_key):
    """Prune one model's trailing failures on the caller's transaction.

    Returns ``(deleted, last_ts, recompute)`` or ``None`` when the model has no
    successful result (nothing to prune). An unreadable cold chunk raises
    ``ColdStoreError``; the caller's savepoint restores the raw delete.
    """
    row = conn.execute(
        f"SELECT MAX({numeric_sql_value('ts_epoch')}) AS last_ts FROM test_results "
        "WHERE model_key = ? AND available = 1 AND success = 1",
        (model_key,),
    ).fetchone()
    cold = conn.execute(
        "SELECT MAX(max_success_ts) AS last_ts FROM cold_chunks "
        "WHERE kind = ? AND model_key = ?", (cold_db.COLD_KIND, model_key),
    ).fetchone()
    # A non-NULL max_success_ts its own period cannot prove is UNKNOWN, never
    # "no cold success": MAX() can hide the poisoned chunk behind another
    # chunk's finite value, and the cutoff then falls back to an older raw
    # success. The prune deletes whole chunks after its cutoff without
    # decoding them, so an unknown bound must fail closed. The caller's
    # per-model savepoint skips this model and the rest of the archive batch
    # still commits. The predicate is period-aware: a usable epoch 0 or a
    # value below ``period_start`` cannot be a cutoff for this chunk either.
    poisoned = conn.execute(
        "SELECT 1 FROM cold_chunks WHERE kind = ? AND model_key = ? AND "
        f"{coldstore.unknown_bound_sql('max_success_ts')} LIMIT 1",
        (cold_db.COLD_KIND, model_key),
    ).fetchone()
    if poisoned is not None:
        raise coldstore.ColdStoreError(
            f"{model_key}: a cold chunk has a max_success_ts its own period "
            "cannot prove (non-NULL UNKNOWN); refusing to prune on an unknown "
            "success cutoff"
        )
    stamps = [value for value in (
        row["last_ts"] if row else None,
        cold["last_ts"] if cold and usable_ts(cold["last_ts"]) else None,
    ) if value is not None]
    last_ts = max(stamps) if stamps else None
    if last_ts is None:
        return None
    cur = conn.execute(
        "DELETE FROM test_results WHERE model_key = ? AND ts_epoch > ?",
        (model_key, last_ts),
    )
    # The success row may itself be cold: whole chunks after the cutoff go,
    # the straddling chunk is rewritten, and both effects commit with the
    # raw delete because the caller owns this transaction.
    n = cur.rowcount + cold_db._cold_prune_after(
        conn, model_key, last_ts, project=_row_to_dict)
    if not n:
        return 0, last_ts, None
    return n, last_ts, _recompute_model_state(model_key, conn)


def _prune_trailing_failures_locked(model_keys, conn) -> tuple:
    """Delete trailing failures and recompute state on a caller-owned transaction.

    One savepoint per model: a corrupt chunk the prune must rewrite defers only
    that candidate, so the rest of an archive batch still commits. The
    quarantine owner already logged the damaged chunk once; this pass returns
    the skipped keys instead of repeating the cause.
    """
    deleted: dict[str, int] = {}
    cutoffs: dict[str, float] = {}
    recompute: dict[str, tuple] = {}
    skipped: set[str] = set()
    for mk in model_keys:
        conn.execute("SAVEPOINT archive_prune")
        try:
            outcome = _prune_one_model_locked(conn, mk)
        except coldstore.ColdStoreError:
            conn.execute("ROLLBACK TO archive_prune")
            conn.execute("RELEASE archive_prune")
            skipped.add(mk)
            continue
        except BaseException:
            conn.execute("ROLLBACK TO archive_prune")
            conn.execute("RELEASE archive_prune")
            raise
        conn.execute("RELEASE archive_prune")
        if outcome is None:
            continue
        n, last_ts, state = outcome
        if n:
            deleted[mk] = n
            cutoffs[mk] = last_ts
            recompute[mk] = state
    return deleted, cutoffs, recompute, skipped


def _sync_after_prune(deleted, cutoffs, recompute, *, generation=None):
    """Sync in-memory cache after a committed archive prune.

    Safe without a barrier because archived models have no concurrent writers.
    The purge's history filter runs under ``_cache_history_lock`` after the
    delete already advanced the deletion epoch at commit: a reload refill that
    read its snapshot before this delete must either merge before the filter
    (which then removes the pruned rows) or observe the new epoch and skip.
    The last-run/analysis rebuild runs after the lock - it reads durable rows
    and must not stall the refill.

    The prune transaction already cleared the durable analysis for every pruned
    model and advanced the epoch once, before releasing the writer lock. This
    half recomputes the analysis from the filtered RAM window when one
    survived (a cold-only entry has none: its columns stay cleared) and
    persists that map with the entry's own sequence as the CAS, the same owner
    retention uses. It must not bump the epoch again.

    A sync failure must not turn a committed prune+flag into "nothing
    archived": the durable decision already exists, and the next reload
    reconciles the cache. Each model is isolated and logged.
    """
    if not cutoffs:
        return
    if generation is not None and _generation != generation:
        log.warning(
            "Archive prune committed to database generation %s, but the live "
            "generation is %s; the replacement cache owns its projection",
            generation, _generation,
        )
        return
    stamps: dict[str, int | None] = {}
    persist_analysis: dict[str, bool] = {}
    with _cache_history_lock:
        for mk, last_ts in cutoffs.items():
            entry = model_cache.get(mk)
            _filter_cached_history(mk, last_ts, keep_newer=False)
            if entry is not None:
                stamps[mk] = entry.get("_write_seq")
                # A non-empty filtered window is a complete RAM projection (the
                # startup loader fills it); an empty one is cold-only, whose
                # durable columns the transaction just cleared.
                persist_analysis[mk] = bool(entry.get("recent_history"))
    for mk, last_ts in cutoffs.items():
        try:
            _finish_cached_after_purge(
                mk, last_ts, recompute.get(mk), keep_newer=False,
                expected_seq=stamps.get(mk),
                persist_analysis=persist_analysis.get(mk, False),
                generation=generation,
            )
        except Exception as e:
            log_error(f"Cache sync after pruning archived model {mk} failed", e)
            continue
        log.info(
            "Archived model %s: pruned %d trailing row(s) after the last "
            "success at %.3f", mk, deleted[mk], cutoffs[mk],
        )


def load_all_archived() -> dict[str, str | None]:
    """Return {model_key: archived_by} for all archived=1 rows.

    ``archived_by`` is 'manual', 'auto', or None (rows archived before the
    source-tracking migration). A stored value outside that allowlist is
    corruption: membership (the archive decision) is preserved but the source
    becomes None, so the served projection can only ever publish an approved
    word. Must be called from thread executor.
    """
    with _ReadConn() as conn:
        return {
            r["model_key"]: (
                r["archived_by"] if r["archived_by"] in ARCHIVED_BY_VALUES else None
            )
            for r in conn.execute(
                "SELECT model_key, archived_by FROM model_state WHERE archived = 1"
            ).fetchall()
        }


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
# Archive directives a sequence had to defer (an in-flight test, a failed
# barrier flush, a failed prune/persist), keyed by model and remembering the
# source. The scheduler's retry step owns the next attempt; without it a manual
# ``archived: true`` was silently dropped until another YAML edit or restart.
_deferred_archives: dict[str, str] = {}
_MAX_DEFERRED_ARCHIVES = 1024
# One event-loop lock serializes archive-intent application: a config reload's
# reconciliation and the deferred retry cannot interleave. Without it a retry
# that had already reserved a key archived it after the reload applied
# ``archived: false``, so the operator's escape hatch silently lost. Serialized,
# either the retry finishes first (the reload's unarchive then wins) or it
# starts after the clear (the empty map makes it a no-op). Created once:
# ``asyncio.Lock`` is not loop-bound until contention, like WriteBatcher's.
_archive_intent_lock = asyncio.Lock()
# Bumped whenever a reload withdraws the pending intent. A retry that is
# already past its snapshot drops its keys on a change instead of re-deferring
# them - re-deferring would recreate the directive the reload removed.
_archive_intent_generation = 0


def archive_intent_lock() -> asyncio.Lock:
    """The one lock serializing reload reconciliation and the deferred retry."""
    return _archive_intent_lock


def defer_archives(model_keys, source: str) -> None:
    """Remember archive keys whose sequence could not persist yet (bounded).

    Runs under ``_archiving_lock`` so a deferral recorded from a sequence's
    ``finally`` cannot race the retry that reads it. Registry-sized in
    practice; a hostile growth keeps the newest entries.
    """
    if not model_keys:
        return
    with _archiving_lock:
        for key in model_keys:
            _deferred_archives[key] = source
        while len(_deferred_archives) > _MAX_DEFERRED_ARCHIVES:
            del _deferred_archives[next(iter(_deferred_archives))]


def clear_deferred_archives() -> None:
    """Drop pending archive deferrals (a reload re-derives intent from YAML).

    Also bumps the intent generation: a retry that is already past its pending
    snapshot must drop those keys, never re-defer them, because the reload just
    removed the directive that produced them.
    """
    global _archive_intent_generation
    with _archiving_lock:
        _deferred_archives.clear()
        _archive_intent_generation += 1


async def retry_deferred_archives() -> dict[str, str]:
    """Retry archive directives deferred while their model was busy.

    The one retry owner for both sources: ``archive_models`` records a deferral
    (config reload or auto-archive) and this re-runs the same shared sequence
    before the next dispatch. Keys no longer in the registry are dropped -
    ``set_archived`` would otherwise create a ``model_state`` row for a model
    the config removed - as are keys already archived.

    Runs under ``archive_intent_lock()`` so a reload that applies
    ``archived: false`` cannot interleave with the sequence; a pending
    generation change (a clear outside that lock) drops the remaining keys
    instead of re-deferring them. Returns ``{model_key: source}`` for the keys
    archived by this pass, so the caller can announce the same batch over the
    one WS ``archive`` shape.
    """
    async with _archive_intent_lock:
        with _archiving_lock:
            pending = dict(_deferred_archives)
            generation = _archive_intent_generation
        if not pending:
            return {}
        registered = {entry["id"] for entry in model_registry}
        runnable = {
            key: source for key, source in pending.items()
            if key in registered and key not in st._archived_model_keys
        }
        with _archiving_lock:
            for key in set(pending) - set(runnable):
                _deferred_archives.pop(key, None)
        archived: dict[str, str] = {}
        for source in sorted(set(runnable.values())):
            keys = {key for key, src in runnable.items() if src == source}
            if generation != _archive_intent_generation:
                # Intent was withdrawn while this pass was in flight: drop,
                # never re-defer (the reload re-derives intent from YAML).
                with _archiving_lock:
                    for key in keys:
                        _deferred_archives.pop(key, None)
                continue
            archived.update(dict.fromkeys(await archive_models(keys, source), source))
        with _archiving_lock:
            if generation != _archive_intent_generation:
                # A clear landed during the last sequence: the reload owns the
                # remaining keys, so drop what this pass re-deferred.
                for key in runnable:
                    _deferred_archives.pop(key, None)
            else:
                for key in archived:
                    _deferred_archives.pop(key, None)
        if not archived:
            return {}
        # ``archive_models`` publishes the returned keys; the explicit update keeps
        # the retry owner's contract independent of that internal detail.
        st.publish_archived_models(archived)
        st.invalidate_metrics_cache()
        st.invalidate_providers_cache()
        st.log.info(
            "Retried deferred archive for %d model(s): %s",
            len(archived), ", ".join(sorted(archived)))
        return archived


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

    The prune is a read-modify-write over durable rows, so every accepted
    result must be on disk first (a buffered row would land with pre-prune
    counters). Pruning and persisting the flag are one transaction, so a
    failure or cancellation cannot leave failures deleted while the model
    stays live; the next reload or scheduler cycle retries.

    In-flight tests are excluded by reserving keys *synchronously* before the
    barrier flush (a reserved key is not dispatched) and then re-checking the
    live ``running_*`` sets. Deferring persists nothing. ``run_write`` drains
    the durable call, so cancellation waits for commit or rollback before the
    reservation is released and the archived projection is published.

    Returns the keys that were archived.
    """
    if not model_keys:
        return set()
    keys = _reserve_archiving(set(model_keys))
    # The prune sequence begins here; a re-entrant init/close during the
    # barrier flush must refuse the write instead of pruning the new database.
    generation = _generation
    # A key skipped by the reservation is either running or owned by another
    # sequence; recording it is harmless (the retry drops keys that became
    # archived) and keeps a running test's deferral visible to the retry owner.
    defer_archives(set(model_keys) - keys, source)
    if not keys:
        return set()
    try:
        if write_batcher is not None and not await write_batcher.flush():
            st.log.warning("%s-archive deferred: write batcher flush failed", source)
            defer_archives(keys, source)
            return set()
        # A direct ``run_test`` call can still start after the reservation;
        # its result would land after the prune, so it is deferred too.
        deferred = keys & _running_model_keys()
        if deferred:
            _release_archiving(deferred)
            keys -= deferred
            defer_archives(deferred, source)
        if not keys:
            return set()
        result, cancelled = await run_write(
            prune_trailing_failures_and_set_archived, keys, source,
            _expected_generation=generation,
        )
        if result is False:
            # run_write already logged the exception; the transaction
            # rolled back both effects.
            st.log_error(
                f"{source}-archive: trailing-failure prune / archived-state persist "
                "failed; nothing archived"
            )
            defer_archives(keys, source)
            if cancelled:
                raise asyncio.CancelledError from None
            return set()
        # A model whose prune needed an unreadable cold chunk was rolled back
        # on its own savepoint: it is deferred for a later retry, not published
        # as archived, while the rest of the batch keeps its committed flag.
        skipped = set(getattr(result, "skipped", ())) & set(keys)
        archived = set(keys) - skipped
        if skipped:
            defer_archives(skipped, source)
            st.log.warning(
                "%s-archive: deferred %d model(s) whose cold chunk could not be "
                "pruned: %s",
                source, len(skipped), ", ".join(sorted(skipped)),
            )
        # Publish before the reservation is released: the scheduler must never
        # see a key that is neither reserved nor archived. Running before the
        # cancellation is re-raised keeps DB and memory in agreement.
        st.publish_archived_models(dict.fromkeys(sorted(archived), source))
        if cancelled:
            raise asyncio.CancelledError from None
        return archived
    finally:
        # Every exit hands the keys back, after any in-flight worker drained.
        _release_archiving(keys)


def _recompute_model_state(model_key: str, conn) -> tuple:
    """Recalculate model_state status, degradation start, and uptime.

    Lifetime counters are owned by the write path and read back, never
    recomputed, so pruning cannot shrink them. The status replay and the
    uptime aggregate read the same bridge source: a period folded under a
    smaller historical window can be inside the configured uptime window after
    a raise, and a raw-only denominator would persist a wrong percentage. The
    replay already materializes every chunk of the model, so the aggregate adds
    no second decode.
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
    with cold_db._cold_rows(conn, model_key=model_key, finals_only=False,
                            owns_transaction=False) as source:
        cursor = conn.execute(
            f"SELECT id, test_type, available, degraded, retry_attempt, ts_epoch "
            f"FROM {source} WHERE model_key = ? AND {_TS_EPOCH_GUARD} "
            f"ORDER BY ts_epoch ASC, id ASC",
            (model_key,),
        )
        for r in cursor:
            old_status = status
            status, degraded_source = _derive_status_from_result(
                degraded_source,
                r["test_type"], bool(r["available"]), bool(r["degraded"]),
                r["retry_attempt"],
            )
            degraded_since = _replay_degraded_since(
                degraded_since, old_status, status, _known_ts(r["ts_epoch"])
            )
            last_result_id = r["id"]
        w = c.uptime_window
        cutoff = time.time() - w
        urow = conn.execute(
            f"SELECT SUM(available) AS ok, COUNT(*) AS total FROM {source} "
            f"WHERE model_key = ? AND ts_epoch > ? AND retry_attempt IS NULL "
            f"AND {_TS_EPOCH_GUARD}",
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


def _last_successful_check(model_key: str, test_type: str) -> dict | None:
    """Newest successful final check of one type (the success-slot owner).

    The raw winner and the cold hydration share one pinned snapshot
    (``cold_db._pinned_read``), so a delete or merge committed between the two
    statements cannot quarantine a live chunk or pair stale metadata with a
    merged payload.
    """
    with _ReadConn() as conn, cold_db._pinned_read(conn):
        row = conn.execute(
            f"SELECT * FROM test_results WHERE model_key = ? AND {_SUCCESS_FINAL_FILTER} "
            f"AND {_TS_EPOCH_GUARD} "
            "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
            (model_key, test_type),
        ).fetchone()
        best = _row_to_dict(row) if row is not None else None
        best_ts = _known_ts(best.get("ts_epoch")) if best else None
        if best_ts is None:
            best = None
        # A chunk holding the newest available+successful row may still be
        # older than this raw winner - then its max_success_ts is below the
        # floor and nothing is decoded. A fully-folded model has no raw winner
        # and falls back into the chunk that names max_success_ts.
        cold = cold_db._cold_last_row(
            conn, model_key, test_type, success_final=True, floor_ts=best_ts,
        )
        if cold is not None:
            cold_ts = _known_ts(cold.get("ts_epoch"))
            if cold_ts is not None:
                candidate = (cold_ts, cold.get("id") or 0)
                current = ((best_ts, best.get("id") or 0)
                           if best is not None else None)
                if current is None or candidate > current:
                    best = _row_to_dict(cold)
        return best


def _keep_cached_run_slot(cached_ts, row_ts, floor_ts) -> bool:
    """True when a cached last-run slot must survive the retention refresh.

    ``floor_ts`` is the purge cutoff in the retention direction (``None`` for
    the archive prune, which must be free to lower a slot to the surviving
    row). A cached slot at or after the cutoff names a row the purge kept: if
    the durable read does not show it, the result is still buffered in the
    write batcher and the cache is the only copy. A cached slot before the
    cutoff names a row the purge deleted and is re-derived.
    """
    if floor_ts is None or cached_ts is None or cached_ts < floor_ts:
        return False
    return row_ts is None or row_ts < cached_ts


def _refresh_last_run_projection(model_key: str, ce: dict, floor_ts: float | None = None):
    """Re-derive the newest benchmark/health slots from the surviving rows.

    One owner for every post-delete projection: the archive prune removes
    trailing failures (success slots survive) while retention can remove the
    newest row itself. Both must serve a surviving measurement or a cleared
    slot, never a row that is gone. The startup loaders are the contract.

    ``floor_ts`` scopes the monotonic rule to the retention direction: a
    cached slot newer than the row read (or newer than the cutoff when no row
    remains) is a buffered write the purge could not see, and is kept. The
    archive prune passes no floor and still lowers a slot to the surviving row.
    """
    def kept(cached, row):
        return _keep_cached_run_slot(
            _known_ts(cached), _known_ts(row.get("ts_epoch")) if row else None,
            floor_ts,
        )

    last_b = get_model_history(model_key, 1, test_type=TEST_BENCHMARK)
    row_b = last_b[0] if last_b else None
    if not kept(ce.get("last_benchmark_epoch"), row_b):
        ce["last_test"] = row_b
        ce["last_benchmark_epoch"] = row_b.get("ts_epoch") if row_b else None
    good_b = _last_successful_check(model_key, TEST_BENCHMARK)
    if not kept(ce.get("last_success_epoch"), good_b):
        ce["last_success_test"] = good_b
        ce["last_success_epoch"] = good_b.get("ts_epoch") if good_b else None
    last_h = get_model_history(model_key, 1, test_type=TEST_HEALTH)
    h = last_h[0] if last_h else None
    if not kept(ce.get("last_health_epoch"), h):
        if h:
            ok = bool(h.get("available") and h.get("success"))
            ce["last_health_epoch"] = h.get("ts_epoch")
            ce["last_health_success"] = ok
            ce["last_health_error"] = h.get("error") if not ok else None
            ce["last_health_ttft_ms"] = h.get("ttft_ms")
            ce["last_health_request_id"] = h.get("request_id")
        else:
            ce["last_health_epoch"] = None
            ce["last_health_success"] = None
            ce["last_health_error"] = None
            ce["last_health_ttft_ms"] = None
            ce["last_health_request_id"] = None
    good_h = _last_successful_check(model_key, TEST_HEALTH)
    if not kept(ce.get("last_health_success_epoch"), good_h):
        ce["last_health_success_epoch"] = good_h.get("ts_epoch") if good_h else None


def _effective_purge_cutoff(cutoff_epoch: float) -> float:
    """The newest cutoff an audit/probe purge could have used for a model.

    Archived rows are pruned by ``metrics.archived_retention_days``, which can
    be a shorter window than the live one, so a cached slot between the two
    cutoffs may still name a row the purge deleted. Taking the newer cutoff
    keeps the clear guard correct for either branch; a null archived bound
    means archived rows were never touched, so the live cutoff is the only one.
    """
    archived = archived_retention_cutoff()
    return cutoff_epoch if archived is None else max(cutoff_epoch, archived)


def _project_latest_slot(ce: dict, result_key: str, epoch_key: str, row,
                         cutoff_ts: float) -> bool:
    """Apply the one retention projection rule to a cached audit/probe slot.

    Returns True when the cache changed. Replacing whenever the value merely
    differed let a durable snapshot that predates a completion install the
    older row, so a replacement needs ``row.ts_epoch >= cached.ts_epoch``. The
    ``row is None`` branch is what the purge normally produces: clear a slot
    whose cached timestamp is older than the purge cutoff, and leave one at or
    after it (a just-completed run whose row the snapshot predates).
    """
    cached = ce.get(result_key)
    cached_ts = _known_ts(ce.get(epoch_key))
    if row is not None:
        row_ts = _known_ts(row.get("ts_epoch"))
        if row_ts is not None and cached_ts is not None and row_ts < cached_ts:
            return False
        if cached == row and cached_ts == row_ts:
            return False
        ce[result_key] = row
        ce[epoch_key] = row.get("ts_epoch")
        return True
    if cached is None and cached_ts is None:
        return False
    if cached_ts is not None and cached_ts >= cutoff_ts:
        return False
    ce[result_key] = None
    ce[epoch_key] = None
    return True


def refresh_audit_projection(cutoff_epoch: float, model_keys=None) -> bool:
    """Reconcile cached audit slots with the durable newest audit row.

    Retention deletes ``audit_results`` rows in ``db_probe`` and used to leave
    ``last_audit_result``/``last_audit_epoch`` serving a purged row (the audit
    modal's ``latest`` and ``/api/metrics.last_audit_epoch``). One read of the
    winner set covers every affected model; a model with no surviving row has
    its slot cleared, matching what the startup loader would produce.
    ``cutoff_epoch`` is the purge cutoff the caller used, so a completion that
    landed after the snapshot is not wiped.
    """
    from backend import db_probe

    latest = db_probe.get_latest_audit_results()
    keys = set(model_cache) if model_keys is None else set(model_keys)
    cutoff = _effective_purge_cutoff(cutoff_epoch)
    changed = False
    for mk in keys:
        ce = model_cache.get(mk)
        if ce is None:
            continue
        if _project_latest_slot(
            ce, "last_audit_result", "last_audit_epoch", latest.get(mk), cutoff
        ):
            changed = True
    if changed:
        invalidate_metrics_cache()
    return changed


def refresh_probe_projection(cutoff_epoch: float, model_keys=None) -> bool:
    """Reconcile cached probe slots with the durable newest probe row.

    ``last_probe_result`` feeds the ``/api/model-info`` capability summary, so a
    purged probe must not keep advertising capabilities no stored row supports.
    The model-info response cache is invalidated with the metrics cache. The
    same cutoff/snapshot rule as ``refresh_audit_projection`` applies.
    """
    from backend import db_probe

    latest = db_probe.get_latest_probe_results()
    keys = set(model_cache) if model_keys is None else set(model_keys)
    cutoff = _effective_purge_cutoff(cutoff_epoch)
    changed = False
    for mk in keys:
        ce = model_cache.get(mk)
        if ce is None:
            continue
        if _project_latest_slot(
            ce, "last_probe_result", "last_probe_epoch", latest.get(mk), cutoff
        ):
            changed = True
    if changed:
        invalidate_metrics_cache()
        st.invalidate_model_info_response_cache()
    return changed


def _filter_cached_history(model_key: str, cutoff_ts: float,
                           *, keep_newer: bool) -> bool:
    """Drop cached history rows a committed purge removed.

    ``keep_newer`` picks the direction: the archive prune deletes rows *after*
    its last success (keep ``<=``), retention deletes rows *before* its cutoff
    (keep ``>=``). Pure in-memory mutation - the caller owns
    ``_cache_history_lock`` when the deletion epoch is involved and never holds
    it across SQL. Returns True when the list changed.

    A staged record is always kept, exactly like ``_trim_history`` and
    ``merge_recent_history``: it is not durable yet, so the committed delete
    cannot have removed it, and its insert commits a moment later. Filtering
    it here left the served window missing a row the next flush made durable.
    """
    ce = model_cache.get(model_key)
    if ce is None:
        return False
    rh = ce.get("recent_history", [])
    if not rh:
        return False
    kept = [
        r for r in rh
        if _is_staged_history(ce, r)
        or (_history_ts(r) >= cutoff_ts if keep_newer
            else _history_ts(r) <= cutoff_ts)
    ]
    if len(kept) == len(rh):
        return False
    ce["recent_history"] = kept
    return True


def _stored_analysis_columns(conn, model_key: str) -> tuple[str | None, float | None]:
    """The durable analysis decision as stored column values.

    One reader for the purge's keep-or-clear answer. ``_persisted_analysis``
    parses it for the served entry; the result writer re-binds the exact stored
    shape when its row was staged before the purge. A non-object ``trends_json``
    is corrupt and reads as a clear, the same rule ``_serialize_trends``
    applies. A missing state row is an explicit clear.
    """
    row = conn.execute(
        "SELECT trends_json, reliability_score FROM model_state "
        "WHERE model_key = ?",
        (model_key,),
    ).fetchone()
    if row is None:
        return None, None
    trends = row["trends_json"]
    if trends is not None:
        try:
            parsed = orjson.loads(trends)
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            note_projection_drop("trends_json", trends, "a JSON object")
            trends = None
    return trends, _finite_float(row["reliability_score"], "reliability_score")


def _persisted_analysis(model_key: str) -> tuple[dict, float | None]:
    """The durable analysis decision for one model, as served/durable equality.

    Read after the delete transaction committed, so it is exactly the
    keep-or-clear answer the transaction wrote. A cold-only entry cannot
    recompute the map from its empty RAM window; installing this answer is what
    keeps the served card equal to the durable row (the round-29 persistence
    rule kept the column but recomputed the served entry from nothing).
    """
    if _write_conn is None:
        return {}, None
    with _ReadConn() as conn:
        trends_json, reliability = _stored_analysis_columns(conn, model_key)
    return _trends_from_json(trends_json), reliability


def _apply_purge_recompute(model_key: str, ce: dict, recompute_info,
                           *, staged: bool) -> None:
    """Apply the transaction's post-delete projection to the served entry.

    With a staged (buffered) record the transaction read committed rows only:
    its lifetime counters and status replay are one write behind the entry, so
    those stay staged-inclusive and only the bounded uptime is re-derived from
    the filtered window. Without one the tuple is the complete answer.
    """
    total, ok, status, dsrc, uptime, degraded_since = recompute_info
    if staged:
        ram_uptime = calc_uptime_pct(model_key)
        ce["uptime_pct"] = uptime if ram_uptime is None else ram_uptime
        return
    ce["total_tests"] = total
    ce["total_success"] = ok
    ce["status"] = status
    ce["degraded_source"] = dsrc
    ce["uptime_pct"] = uptime
    # The recompute is the owner of the outage start: replaying the surviving
    # rows can still leave a real degraded_since (a degraded benchmark before
    # the pruned failures). Unconditionally clearing it made the cache disagree
    # with model_state and lost recovery grounding.
    ce["degraded_since"] = degraded_since


def _finish_cached_after_purge(model_key: str, cutoff_ts: float, recompute_info,
                               *, keep_newer: bool, expected_seq: int | None = None,
                               persist_analysis: bool = False,
                               generation: int | None = None):
    """Rebuild the last-run/analysis projection after a purged history filter.

    Runs outside ``_cache_history_lock``: ``_refresh_last_run_projection`` and
    the reliability/trend recompute read durable rows, so holding the cache
    lock here would stall the event-loop refill behind SQL (or deadlock with a
    writer waiting for ``_write_lock``). The history list was filtered under
    the lock; this half only derives answers from it.

    ``expected_seq`` is the retention stamp's writer sequence. When it is
    given, the transaction's ``recompute_info`` is applied only if the entry
    still carries that sequence: a result staged after the purge has already
    advanced the counters, and the older snapshot must not overwrite them.

    A staged (buffered, not yet durable) record makes the transaction's
    snapshot incomplete: it read committed rows only, so its lifetime counters
    and status replay are one write behind the entry. The entry's staged
    counters are kept and its bounded uptime is re-derived from the filtered
    window (the same RAM basis the write path uses); the commit point then
    persists this live projection instead of the pre-purge staging snapshot.

    ``persist_analysis`` is true only when the purge left a complete RAM
    projection to persist (surviving cached rows, or no row at all). An empty
    RAM window can mean the history is entirely folded into cold chunks: the
    transaction's keep-or-clear decision then owns the analysis, and this
    function installs exactly that decision into the served entry instead of
    recomputing an empty map over nothing. A staged entry is never persisted
    here; its flush owns the commit-point projection.
    """
    if generation is not None and _generation != generation:
        log.warning(
            "Purge sync for %s skipped: database generation moved (%s -> %s)",
            model_key, generation, _generation,
        )
        return
    ce = model_cache.get(model_key)
    if ce is None:
        return
    _refresh_last_run_projection(
        model_key, ce, cutoff_ts if keep_newer else None
    )
    staged = bool(_staged_history_ids(ce))
    if recompute_info and (
            expected_seq is None or ce.get("_write_seq") == expected_seq):
        _apply_purge_recompute(model_key, ce, recompute_info, staged=staged)
    # Metric-level degradation tracking was set by the failures the prune
    # removed; the recompute does not model it, so it starts over.
    ce["tps_degraded_since"] = None
    ce["ttft_degraded_since"] = None
    # Recompute trends + reliability from the surviving window. R's scope is
    # every final check that survived, the same list the persisted score uses.
    # A cold-only entry has no window to recompute from, so it mirrors the
    # durable decision instead (S2-2's served half).
    if persist_analysis:
        ce["trends"] = entry_trends(ce) or {}
        ce["reliability_score"] = compute_reliability_score(model_key)
    else:
        ce["trends"], ce["reliability_score"] = _persisted_analysis(model_key)
    if (persist_analysis and not staged and expected_seq is not None
            and ce.get("_write_seq") == expected_seq):
        # The purge repaired this projection; persist it with the same
        # sequence CAS so a newer committed write keeps its own analysis. This
        # is the partial-purge half of the S2-4 owner: an empty recompute is
        # written as an explicit NULL, not silently omitted. A staged entry is
        # excluded: its map describes rows that are not durable yet, and the
        # commit point persists it there.
        persist_trends(
            {model_key: _serialize_trends(ce["trends"])},
            {model_key: ce["reliability_score"]},
            {model_key: expected_seq},
        )
    _bump_entry_versions(ce)
    _publish_state_projection(ce)


def commit():
    """Commit the current transaction. Must be called from thread executor.

    A worker admitted under a retired generation is refused rather than
    committing whatever the connection a following ``init`` opened has staged.
    The check runs under ``_write_lock``, the same lock every generation swap
    takes, so a swap cannot land between the check and the commit.
    """
    with _write_lock:
        _refuse_stale_generation()
        if _write_conn is None:
            log_error("commit: DB write connection is None")
            return
        _write_conn.commit()


def _trend_map_since(trends_json):
    """The ``since_ts`` of one serialized trend map, or None when unknown."""
    if not trends_json:
        return None
    try:
        parsed = orjson.loads(trends_json)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    return _known_ts(parsed.get("since_ts"))


def _update_model_analysis(conn, guard, column: str, model_key: str, value):
    """Update one analysis column, guarded by the shared sequence CAS."""
    expected = guard.get(model_key)
    if expected is None:
        conn.execute(
            f"UPDATE model_state SET {column} = ? WHERE model_key = ?",
            (value, model_key),
        )
        return
    # The same type-robust CAS owner as ``upsert_model_state``: a TEXT
    # sequence must not win the comparison, and a successful guarded update
    # pays the column back as an integer.
    conn.execute(
        f"UPDATE model_state SET {column} = ?, "
        f"write_seq = {_write_seq_repair_sql()} "
        f"WHERE model_key = ? AND {_write_seq_cas()} <= ?",
        (value, model_key, expected),
    )


def persist_trends(trends_map: dict[str, str | None],
                   reliability_map: dict[str, float | None] | None = None,
                   write_seq_guard: dict[str, int | None] | None = None,
                   *, captured_epoch: int | None = None):
    """Batch-update trends_json and optionally reliability_score in model_state.

    trends_map: {model_key: trends_json_string or None (clear the column)}
    reliability_map: {model_key: reliability_score or None (clear it)} (optional)
    write_seq_guard: optional {model_key: expected write_seq}; an update is
      skipped when the row has advanced past it. A guarded caller owns the
      projection it just recomputed and is written as given.
    captured_epoch: the deletion/purge epoch observed when these maps were
      collected. A retention/archive delete that committed since then makes
      them stale; the write is refused so the delete's own clear/fresh
      recompute is not overwritten.

    Inside this write transaction the durable store is re-checked: a proven
    full purge clears both columns for every key in either map regardless of
    ``since_ts``/value; a map whose ``since_ts`` predates the stored start, or
    cannot prove one (absent/0), is stale and its trend column is cleared.
    This is the decision ``_repair_analysis_after_delete`` owns, applied at the
    one write owner.
    """
    if _write_conn is None or not (trends_map or reliability_map):
        return
    guard = write_seq_guard or {}
    with _write_lock, _write_transaction():
        if (captured_epoch is not None
                and captured_epoch != history_purge_generation()):
            # A delete committed after collection; never overwrite its decision.
            return
        keys = set(trends_map)
        if reliability_map:
            keys.update(reliability_map)
        for mk in keys:
            row = _write_conn.execute(
                "SELECT first_ts_epoch FROM model_state WHERE model_key = ?",
                (mk,),
            ).fetchone()
            if row is None:
                continue
            has_rows = _model_has_retained_rows(_write_conn, mk)
            start = _known_ts(row["first_ts_epoch"])
            value = trends_map.get(mk) if mk in trends_map else None
            since = _trend_map_since(value) if value is not None else None
            if guard.get(mk) is not None:
                # A commit-point caller passed its expected sequence: it owns
                # the projection it just recomputed. Write exactly what it
                # decided; the captured-map heuristics below are for callers
                # that collected maps before an await.
                if mk in trends_map:
                    _update_model_analysis(
                        _write_conn, guard, "trends_json", mk, value)
                if reliability_map is not None and mk in reliability_map:
                    _update_model_analysis(
                        _write_conn, guard, "reliability_score", mk,
                        reliability_map[mk])
                continue
            if not has_rows:
                # A full purge (no retained row) leaves both columns cleared
                # for every key in either map, including reliability-only and
                # absent/0-since maps.
                _update_model_analysis(
                    _write_conn, guard, "trends_json", mk, None)
                if reliability_map is not None and mk in reliability_map:
                    _update_model_analysis(
                        _write_conn, guard, "reliability_score", mk, None)
                continue
            if mk in trends_map:
                # An unprovable start (absent/0) may name a deleted row;
                # clearing it is the fail-closed decision.
                stale_map = (since is None
                             or (start is not None and since < start))
                _update_model_analysis(
                    _write_conn, guard, "trends_json", mk,
                    None if stale_map else value)
            if reliability_map is not None and mk in reliability_map:
                _update_model_analysis(
                    _write_conn, guard, "reliability_score", mk,
                    reliability_map[mk])


# ── Test results: read ─────────────────────────────────────────────────────


def get_resume_attempt(model_key: str, max_age: float, test_type: str = TEST_BENCHMARK) -> int:
    """Return the 0-indexed attempt to resume from for an interrupted retry cycle.

    Returns 0 when the newest record is a final result, when there are no
    records, or when the last retry is older than *max_age*. Only retry records
    of ``test_type`` are considered. Transient DB errors log a warning and
    return 0 so the test proceeds.

    Raw rows only, by invariant: a retry interrupt can only concern the run in
    flight, which is always inside the raw window.
    """
    try:
        with _ReadConn() as conn:
            row = conn.execute(
                f"SELECT MAX({numeric_sql_value('ts_epoch')}) AS t FROM test_results "
                "WHERE model_key = ? AND retry_attempt IS NULL AND test_type = ?",
                (model_key, test_type),
            ).fetchone()
            last_final = row["t"] if row and row["t"] else 0

            row = conn.execute(
                f"SELECT MAX(retry_attempt) AS ra, "
                f"MAX({numeric_sql_value('ts_epoch')}) AS t "
                "FROM test_results "
                "WHERE model_key = ? AND retry_attempt IS NOT NULL AND ts_epoch > ? "
                f"AND test_type = ? AND {_TS_EPOCH_GUARD}",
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


def _history_predicate(*, model_key, test_type, since, until, before,
                       before_id, finals_only, ascending):
    """The WHERE text, its params, and the bridge window for one history page.

    ``before`` is the direction-relative cursor, so the window a reader must
    decode follows the sort direction: an ascending page only needs periods
    after the cursor and a descending one only periods before it. Without that
    an ascending page selected (and, before the budget moved to the bridge,
    stopped on) the oldest chunk while every eligible row sat in a newer one.

    The numeric ``ts_epoch`` contract is part of the base predicate: a TEXT
    cell sorts after every number in SQLite, so it passed a numeric ``>=``
    bound and was then dropped by the served-row projection, leaving a history
    row with no timestamp. One guard here covers the page, its cursor, and the
    bridge's page budget (``get_model_history`` is the predicate's only caller).
    """
    conditions = ["model_key = ?", _TS_EPOCH_GUARD]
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
    lower, upper = since, until
    if before is not None:
        if ascending:
            lower = before if lower is None else max(lower, before)
        else:
            upper = before if upper is None else min(upper, before)
    return " AND ".join(conditions), params, lower, upper


def get_model_history(model_key: str, limit: int = 500,
                      test_type: str | None = None,
                      since: float | None = None,
                      until: float | None = None,
                      before: float | None = None,
                      before_id: int | None = None,
                      columns: tuple | None = None,
                      sort: str | None = None,
                      finals_only: bool = False,
                      read: ChartRead | None = None) -> list[dict]:
    """Get recent test results for a model, newest-first by default.

    Filters: test_type, since (>=), until (<=), before (< for cursor
    pagination). The page cursor is composite (``before``, ``before_id``), so
    rows sharing a timestamp neither skip nor repeat; ``before`` is
    direction-relative, matching the time direction of ``sort``. ``columns``
    selects specific columns; ``sort`` is whitelist-validated (dash-prefix for
    descending). ``finals_only`` excludes retry attempts so scores/trends/
    charts cannot be biased by partial retries; the history table leaves it
    False so retries stay visible.
    """
    order = parse_sort(sort) if sort else _DEFAULT_SORT
    ascending = "ts_epoch ASC" in order
    where, params, lower, upper = _history_predicate(
        model_key=model_key, test_type=test_type, since=since, until=until,
        before=before, before_id=before_id, finals_only=finals_only,
        ascending=ascending,
    )
    select = (sql_projection(columns) if columns
              else sql_projection((*_RESULT_COLUMNS, "id")))
    keep_row_id = bool(columns) and "id" in columns
    # The page predicate is built once: the bridge spends its decode budget on
    # exactly these rows and the final SELECT slices them, so the two cannot
    # disagree about which rows a page contains. A non-time sort has no cursor,
    # so it also has no direction-aware page budget: the bridge's whole-window
    # ceiling stands in for it (`sort=-tps` over Max used to decode every chunk
    # for a 50-row page).
    page = (where, tuple(params), limit) if order in _CURSOR_ORDERS else None
    row_budget = st.MAX_WINDOW_ROWS if page is None else None
    params.append(limit)
    with _chart_source(
            read, model_key=model_key, test_type=test_type, since=lower,
            until=upper, finals_only=False, page=page,
            oldest_first=ascending, row_budget=row_budget,
            page_before=before, page_before_id=before_id) as (conn, source):
        rows = conn.execute(
            f"SELECT {select} FROM {source} WHERE {where} ORDER BY {order} LIMIT ?",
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
                     until: float | None = None,
                     read: ChartRead | None = None) -> tuple[float, float] | None:
    """Return (min_ts_epoch, max_ts_epoch) for a model's test results since `since`.
    If until is specified, only return results with ts_epoch <= until.
    Returns None if no results found.

    A fully-folded model has no raw row left, so the bounds come from the cold
    chunk metadata too. ``min_ts``/``max_ts`` describe final rows (the same
    rows this query filters), and only the chunk the window cuts is decoded to
    find the exact filtered edge. Without the cold arm an all-time chart of an
    archived model reported ``data_until = 0`` and plotted nothing.

    ``read`` is the chart response's one materialization: its union already
    holds every cold row of the window, so its own MIN/MAX is the exact answer
    and the metadata edge scan is skipped (that scan is what makes a
    standalone call cheap).
    """
    until_clause = "AND ts_epoch <= ?" if until is not None else ""
    until_args: tuple = (until,) if until is not None else ()

    def _bounds(conn, source):
        row = conn.execute(
            f"SELECT MIN(ts_epoch) AS mn, MAX(ts_epoch) AS mx "
            f"FROM {source} WHERE model_key = ? AND ts_epoch >= ? "
            f"AND test_type = ? AND retry_attempt IS NULL "
            f"AND {_TS_EPOCH_GUARD} {until_clause}",
            (model_key, since, test_type, *until_args)).fetchone()
        mn = row["mn"] if row else None
        mx = row["mx"] if row else None
        return mn, mx

    if read is not None:
        mn, mx = _bounds(read.conn, read.source)
        if mn is not None and mx is not None:
            return (mn, mx)
        return None
    with _ReadConn() as conn:
        mn, mx = _bounds(conn, cold_db.RAW_SOURCE)
        chunks = coldstore.overlapping_chunks(
            conn, cold_db.COLD_KIND, model_key=model_key, test_type=test_type,
            since=since, until=until, oldest_first=True,
        )
        if chunks:
            mn = cold_db._cold_edge(conn, chunks, "min", mn, since, until)
            mx = cold_db._cold_edge(conn, chunks, "max", mx, since, until)
        if mn is not None and mx is not None:
            return (mn, mx)
        return None


def _sql_bucket_stats(row, prefix: str) -> dict | None:
    """Shape one modal SQL bucket metric with the shared aggregation policy.

    Centre is the arithmetic mean, band is the observed min/max, and every
    value is rounded by ``round_bucket_value(..., prefix)`` so the RAM path
    emits the same display number for the same records (``prefix`` names the
    field, which is how the display rule finds the metric).
    """
    avg = row[prefix + "_avg"]
    if avg is None:
        return None
    return {
        "avg": round_bucket_value(avg, prefix),
        "band_low": round_bucket_value(row[prefix + "_band_low"], prefix),
        "band_high": round_bucket_value(row[prefix + "_band_high"], prefix),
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
# 1-in-2501 failure cannot vanish). The timestamp aggregate carries the same
# numeric guard as the metric columns: a TEXT ``ts_epoch`` is not a point in
# time, and AVG would otherwise coerce or raise.
_BUCKET_RATE_COLS = f"""
                {_SQL_CELL} AS bucket_ts,
                AVG({numeric_sql_value('ts_epoch')}) AS ts,
                SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                SUM(CASE WHEN available THEN 0 ELSE 1 END) AS failure_count,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count,
                COUNT(*) AS count"""
# The chart readers exclude a TEXT timestamp from the window entirely. SQLite
# orders TEXT after every number, so ``ts_epoch >= ?`` admitted it and the cell
# formula plotted it at epoch 0. The guard is derived from the one numeric
# column owner (``coltypes``), never a second literal list.
_TS_EPOCH_GUARD = numeric_sql_guard("ts_epoch")
# The modal's plotted metrics. Card views come from ``stats.CARD_VIEW_METRICS``
# through ``_card_view_fields``; this tuple is the modal's field list, and every
# aggregate is wrapped by ``coltypes.numeric_sql_value`` at build time.
_MODAL_METRIC_FIELDS = (
    "tps", "ttft_ms", "raw_p99_itl_ms", "chunk_token_ratio", "stall_count",
    "effective_itl_tail_ratio", "consistency_score", "speed_score",
)
_MODAL_BANDLESS_METRICS = frozenset(("consistency_score", "speed_score"))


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
                            until: float | None = None,
                            read: ChartRead | None = None) -> list[dict]:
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
    until_clause = "AND ts_epoch <= ?" if until is not None else ""
    until_args: tuple = (until,) if until is not None else ()
    with _chart_source(
            read, model_key=model_key, test_type=test_type, since=since,
            until=until) as (conn, source):
        if detail == "card":
            base_cols = _BUCKET_RATE_COLS
            # Same field list, same band rule as the RAM aggregator: scores are
            # a single composite value (no observed min/max band).
            fields = _card_view_fields(view)
            select_parts: list[str] = []
            for field in fields:
                value = numeric_sql_value(field)
                select_parts.append(f"AVG({value}) AS {field}")
                if view != "scores":
                    select_parts.append(f"MIN({value}) AS {field}_band_low")
                    select_parts.append(f"MAX({value}) AS {field}_band_high")
            extra = (", " + ", ".join(select_parts)) if select_parts else ""
            rows = conn.execute(f"""
                SELECT
                    {base_cols}
                    {extra}
                FROM {source}
                WHERE model_key = ? AND ts_epoch >= ? AND test_type = ? AND retry_attempt IS NULL
                    AND {_TS_EPOCH_GUARD}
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
                for field in fields:
                    # The field names the metric whose display rule rounds the
                    # centre and both band edges (see round_bucket_value).
                    b[field] = round_bucket_value(r[field], field)
                    if view != "scores":
                        b[field + "_band_low"] = round_bucket_value(
                            r[field + "_band_low"], field,
                        )
                        b[field + "_band_high"] = round_bucket_value(
                            r[field + "_band_high"], field,
                        )
                result.append(b)
            return result
        else:  # modal
            select_parts = []
            for field in _MODAL_METRIC_FIELDS:
                value = numeric_sql_value(field)
                select_parts.append(f"AVG({value}) AS {field}_avg")
                if field not in _MODAL_BANDLESS_METRICS:
                    select_parts.append(f"MIN({value}) AS {field}_band_low")
                    select_parts.append(f"MAX({value}) AS {field}_band_high")
            metric_sql = ", ".join(select_parts)
            rows = conn.execute(f"""
                SELECT
                    {_BUCKET_RATE_COLS},
                    {metric_sql},
                    COUNT(*) AS count
                FROM {source}
                WHERE model_key = ? AND ts_epoch >= ? AND test_type = ? AND retry_attempt IS NULL
                    AND {_TS_EPOCH_GUARD}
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
                    "consistency_score": {"avg": round_bucket_value(r["consistency_score_avg"], "consistency_score")} if r["consistency_score_avg"] is not None else None,
                    "speed_score": {"avg": round_bucket_value(r["speed_score_avg"], "speed_score")} if r["speed_score_avg"] is not None else None,
                    "available_rate": r["available_rate"],
                    "degraded_rate": r["degraded_rate"],
                    "failure_count": r["failure_count"],
                    "degraded_count": r["degraded_count"],
                    "count": r["count"],
                }
                result.append(bucket)
            return result


def query_bucketed_health(model_key: str, since: float, bucket_width: float,
                            flat: bool = False, until: float | None = None,
                            read: ChartRead | None = None) -> list[dict]:
    """SQL-based bucketed aggregation for health check results.

    Same policy as the benchmark buckets (mean centre, observed min/max band,
    display precision). flat=True returns scalar ttft_ms with band fields;
    flat=False returns nested {avg, band_low, band_high}. until: optional
    upper bound on ts_epoch (reduces the query for large ranges).
    """
    if bucket_width <= 0:
        return []
    until_clause = "AND ts_epoch <= ?" if until is not None else ""
    until_args: tuple = (until,) if until is not None else ()
    with _chart_source(
            read, model_key=model_key, test_type="health", since=since,
            until=until) as (conn, source):
        if flat:
            ttft = numeric_sql_value("ttft_ms")
            rows = conn.execute(f"""
                SELECT
                    {_SQL_CELL} AS bucket_ts,
                    AVG({numeric_sql_value('ts_epoch')}) AS ts,
                    AVG({ttft}) AS ttft_ms,
                    MIN({ttft}) AS ttft_ms_band_low,
                    MAX({ttft}) AS ttft_ms_band_high,
                    SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                    SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                    SUM(CASE WHEN available THEN 0 ELSE 1 END) AS failure_count,
                    SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count,
                    COUNT(*) AS count
                FROM {source}
                WHERE model_key = ? AND ts_epoch >= ? AND test_type = 'health' AND retry_attempt IS NULL
                    AND {_TS_EPOCH_GUARD}
                    {until_clause}
                GROUP BY bucket_ts
                ORDER BY bucket_ts ASC
            """, (*_cell_params(bucket_width), model_key, since, *until_args)).fetchall()
            return [
                {"bucket_ts": r["bucket_ts"], "ts": r["ts"],
                 "ttft_ms": round_bucket_value(r["ttft_ms"], "ttft_ms"),
                 "ttft_ms_band_low": round_bucket_value(r["ttft_ms_band_low"], "ttft_ms"),
                 "ttft_ms_band_high": round_bucket_value(r["ttft_ms_band_high"], "ttft_ms"),
                 "available_rate": r["available_rate"],
                 "degraded_rate": r["degraded_rate"],
                 "failure_count": r["failure_count"],
                 "degraded_count": r["degraded_count"],
                 "count": r["count"]}
                for r in rows
            ]
        ttft = numeric_sql_value("ttft_ms")
        rows = conn.execute(f"""
            SELECT
                {_SQL_CELL} AS bucket_ts,
                AVG({numeric_sql_value('ts_epoch')}) AS ts,
                AVG({ttft}) AS ttft_ms_avg,
                MIN({ttft}) AS ttft_ms_band_low,
                MAX({ttft}) AS ttft_ms_band_high,
                SUM(CASE WHEN available THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS available_rate,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) * 1.0 / COUNT(*) AS degraded_rate,
                SUM(CASE WHEN available THEN 0 ELSE 1 END) AS failure_count,
                SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count,
                COUNT(*) AS count
            FROM {source}
            WHERE model_key = ? AND ts_epoch >= ? AND test_type = 'health' AND retry_attempt IS NULL
                AND {_TS_EPOCH_GUARD}
                {until_clause}
            GROUP BY bucket_ts
            ORDER BY bucket_ts ASC
        """, (*_cell_params(bucket_width), model_key, since, *until_args)).fetchall()
        return [
            {"bucket_ts": r["bucket_ts"], "ts": r["ts"],
             "ttft_ms": {
                 "avg": round_bucket_value(r["ttft_ms_avg"], "ttft_ms"),
                 "band_low": round_bucket_value(r["ttft_ms_band_low"], "ttft_ms"),
                 "band_high": round_bucket_value(r["ttft_ms_band_high"], "ttft_ms"),
             } if r["ttft_ms_avg"] is not None else None,
             "available_rate": r["available_rate"],
             "degraded_rate": r["degraded_rate"],
             "failure_count": r["failure_count"],
             "degraded_count": r["degraded_count"],
             "count": r["count"]}
            for r in rows
        ]


def query_markers_bucketed(model_key: str, test_type: str, since: float,
                           until: float, bucket_width: float,
                           read: ChartRead | None = None) -> list[dict]:
    """Bucketed failure/degraded marker counts for cross-type chart overlay.

    Returns only buckets with failures or degraded results (HAVING clause).
    """
    if bucket_width <= 0 or until is None:
        return []
    with _chart_source(
            read, model_key=model_key, test_type=test_type, since=since,
            until=until) as (conn, source):
        rows = conn.execute(f"""
            SELECT {_SQL_CELL} AS bucket_ts,
                   SUM(CASE WHEN NOT available THEN 1 ELSE 0 END) AS failure_count,
                   SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count
            FROM {source}
            WHERE model_key = ? AND ts_epoch >= ? AND ts_epoch <= ?
                  AND test_type = ? AND retry_attempt IS NULL
                  AND {_TS_EPOCH_GUARD}
            GROUP BY bucket_ts
            HAVING failure_count > 0 OR degraded_count > 0
            ORDER BY bucket_ts ASC
        """, (*_cell_params(bucket_width), model_key, since, until, test_type)).fetchall()
        return [dict(r) for r in rows]


def query_bucketed_reliability(model_key: str, since: float, bucket_width: float,
                                until: float | None = None,
                                read: ChartRead | None = None) -> list[dict]:
    """Exact per-cell counts of every final check (benchmark + health).

    The scores view's R is scoped to all final checks; this is the SQL half of
    that cell map (the RAM half is ``stats._cell_check_counts``). Counts are
    integers so reliability is computed from exact rates on both paths, and the
    cell grid is the shared ``_SQL_CELL``. Returns
    ``[{bucket_ts, count, available_count, degraded_count}]`` ordered by time.
    """
    if bucket_width <= 0:
        return []
    until_clause = "AND ts_epoch <= ?" if until is not None else ""
    until_args: tuple = (until,) if until is not None else ()
    with _chart_source(
            read, model_key=model_key, since=since, until=until) as (conn, source):
        rows = conn.execute(f"""
            SELECT {_SQL_CELL} AS bucket_ts,
                   COUNT(*) AS count,
                   SUM(CASE WHEN available THEN 1 ELSE 0 END) AS available_count,
                   SUM(CASE WHEN degraded THEN 1 ELSE 0 END) AS degraded_count
            FROM {source}
            WHERE model_key = ? AND ts_epoch >= ? AND retry_attempt IS NULL
                AND {_TS_EPOCH_GUARD}
                {until_clause}
            GROUP BY bucket_ts
            ORDER BY bucket_ts ASC
        """, (*_cell_params(bucket_width), model_key, since, *until_args)).fetchall()
        return [dict(r) for r in rows]


def _baseline_counts(conn, where: str, params: tuple, n: int, totals,
                     source: str = cold_db.RAW_SOURCE) -> dict:
    """Counts for the first ``max(1, n*3//4)`` finals in (ts_epoch, id) order.

    The trend's baseline window: the 75% split ``stats.compute_trends`` applies
    (including its floor of one). One boundary seek names the last baseline row,
    then one conditional aggregate counts the baseline; a window that is all
    baseline (n == 1) reuses the totals instead of reading the boundary.
    ``source`` is the raw table or the raw-plus-cold union the caller's other
    aggregates already read, so the split and the totals describe one dataset.
    """
    k = max(1, n * 3 // 4)
    if k >= n:
        return {
            "count": n,
            "available": int(totals["available"]),
            "degraded": int(totals["degraded"]),
        }
    boundary = conn.execute(f"""
        SELECT ts_epoch, id FROM {source} {where}
        ORDER BY ts_epoch ASC, id ASC LIMIT 1 OFFSET ?
    """, (*params, k - 1)).fetchone()
    agg = conn.execute(f"""
        SELECT COUNT(*) AS count,
               COALESCE(SUM(CASE WHEN available THEN 1 ELSE 0 END), 0) AS available,
               COALESCE(SUM(CASE WHEN degraded THEN 1 ELSE 0 END), 0) AS degraded
        FROM {source} {where}
          AND (ts_epoch < ? OR (ts_epoch = ? AND id <= ?))
    """, (*params, boundary["ts_epoch"], boundary["ts_epoch"], boundary["id"])).fetchone()
    return {
        "count": int(agg["count"]),
        "available": int(agg["available"]),
        "degraded": int(agg["degraded"]),
    }


def query_range_reliability(model_key: str, since: float,
                            until: float | None = None,
                            read: ChartRead | None = None) -> dict:
    """Exact all-final counts for a range and the trend's 75/25 split.

    The modal record fetch is capped at ``metrics.history_query_limit``, so R
    must not be computed from those rows. One indexed aggregate gives exact
    totals and the boundary ``k = max(1, n*3//4)``; one ``(ts_epoch, id)``
    seek plus a conditional aggregate gives the baseline, and the recent
    window is totals minus baseline. Ties split in ``stats.compute_trends``
    order; unavailable/degraded rows are counted, never filtered. Returns
    ``{count, available, degraded, first_ts, baseline, recent}`` with integer
    counts; the caller owns the score formula.
    """
    until_clause = "AND ts_epoch <= ?" if until is not None else ""
    until_args: tuple = (until,) if until is not None else ()
    where = (
        "WHERE model_key = ? AND ts_epoch >= ? AND retry_attempt IS NULL "
        f"AND {_TS_EPOCH_GUARD} "
        f"{until_clause}"
    )
    params = (model_key, since, *until_args)
    with _chart_source(
            read, model_key=model_key, since=since, until=until) as (conn, source):
        totals = conn.execute(f"""
            SELECT COUNT(*) AS count,
                   COALESCE(SUM(CASE WHEN available THEN 1 ELSE 0 END), 0) AS available,
                   COALESCE(SUM(CASE WHEN degraded THEN 1 ELSE 0 END), 0) AS degraded,
                   MIN(ts_epoch) AS first_ts
            FROM {source} {where}
        """, params).fetchone()
        n = int(totals["count"])
        baseline = (
            _baseline_counts(conn, where, params, n, totals, source)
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


def _cold_uptime_row_budget(window: float) -> int:
    """Row ceiling for one model's cold uptime aggregate.

    The bridge counts every row of every overlapping chunk, and a window that
    cuts a chunk pays for that whole chunk. The ceiling is therefore the
    window's own nominal row count plus two boundary periods, with retry
    headroom (retries share a period and are decoded before the SQL filters
    them). That is far above any store the document can produce, so a refusal
    means the configured windows and the stored periods disagree - not that a
    normal aggregate is slow.
    """
    period = float(c.cold_chunk_period_seconds)
    finals = st.history_cap(window, c.health_interval, c.benchmark_interval,
                            c.health_enabled)
    per_period = st.history_cap(period, c.health_interval, c.benchmark_interval,
                                c.health_enabled)
    periods = math.ceil(max(window, 0.0) / period) + 2
    return max(1, int((finals + periods * per_period) * (1 + int(c.max_retries))))


def _entry_uptime_pct(entry: dict, window: float | None = None) -> float | None:
    """Rolling uptime from one entry's recent_history (the cache fast path)."""
    w = window if window is not None else c.uptime_window
    cutoff = time.time() - w
    rh = list(entry.get("recent_history", []))
    in_window = [
        r for r in rh
        if _known_ts(r.get("ts_epoch")) is not None
        and _history_ts(r) > cutoff
        and r.get("retry_attempt") is None
    ]
    if not in_window:
        return None
    ok = sum(1 for r in in_window if r.get("available"))
    return round(ok * 100.0 / len(in_window), 1)


def _uptime_pct_state(model_key: str, window: float | None = None,
                      conn=None) -> tuple[float | None, bool]:
    """Compute rolling uptime and report whether the cold bridge refused.

    Returns ``(value, refused)``. ``refused`` is True only when the configured
    window exceeded ``_cold_uptime_row_budget``: the value is then the raw-only
    fallback (an undercount), not "no rows". The reconcile owner keeps the
    persisted value on that signal instead of clearing a served model's uptime;
    a plain ``None`` still means the window genuinely held no rows.
    """
    entry = model_cache.get(model_key)
    if entry:
        return _entry_uptime_pct(entry, window), False

    # SQL fallback (startup / reconcile - model not yet in cache)
    if conn is None:
        return None, False
    w = window if window is not None else c.uptime_window
    cutoff = time.time() - w
    where = (
        "model_key = ? AND ts_epoch > ? AND retry_attempt IS NULL "
        f"AND {_TS_EPOCH_GUARD}"
    )
    params = (model_key, cutoff)
    refused = False
    try:
        with cold_db._cold_rows(
                conn, model_key=model_key, since=cutoff, finals_only=False,
                row_budget=_cold_uptime_row_budget(w), tolerant=True) as source:
            row = conn.execute(
                f"SELECT SUM(available) AS ok, COUNT(*) AS total FROM {source} "
                f"WHERE {where}", params,
            ).fetchone()
    except cold_db.ColdWindowTooLarge as e:
        refused = True
        log.error(
            "Cold uptime window refused for %s (window=%.0fs, %d row(s) > "
            "%d-row budget) - falling back to raw rows; uptime may undercount",
            single_line(model_key, MAX_MODEL_KEY_LEN), w, e.rows, e.limit,
        )
        row = conn.execute(
            f"SELECT SUM(available) AS ok, COUNT(*) AS total FROM test_results "
            f"WHERE {where}", params,
        ).fetchone()
    if not row or not row["total"]:
        return None, refused
    return round(row["ok"] * 100.0 / row["total"], 1), refused


def calc_uptime_pct(model_key: str, window: float | None = None, conn=None) -> float | None:
    """Compute rolling uptime percentage.

    Reads from model_cache recent_history when available (fast path).
    Falls back to SQL when the model isn't cached (startup, reconcile).

    The SQL fallback unions the cold tier through the read bridge. A period
    folded under a smaller historical raw window can sit inside the configured
    uptime window once that window is raised, and a raw-only aggregate would
    silently drop those checks. With no overlapping chunk the bridge yields the
    exact ``test_results`` text. A window the bridge's row budget refuses is
    logged and answered from the raw rows: this is a startup/reconcile
    projection, so a refusal must neither abort the boot nor invent rows.
    ``_uptime_pct_state`` is the same projection with the refusal distinguished
    from "no rows" for the reconcile write. A damaged chunk is quarantined and
    skipped (a corrupt chunk degrades a tolerant path; it never refuses one), so
    this projection undercounts by that chunk's rows until an operator repairs
    it.
    """
    return _uptime_pct_state(model_key, window=window, conn=conn)[0]


# ── Model state ────────────────────────────────────────────────────────────




def batch_sync_registry(entries: list[dict], providers_cfg: list[dict]):
    """Upsert the provider and model identity rows for the whole registry.

    Runs on the db-owned write executor through ``run_write`` from the config
    reload, which is what keeps the reload's writes ordered with the result
    writer.
    Registry entries may carry optional metadata fields (context_window,
    supports_vision, etc.) from models.yaml, but this sync deliberately does
    not persist them: ``model_info`` is the observation store (provider API,
    HuggingFace, probe) and ``models.registry_metadata_overrides()`` is the
    sole authority for a config fact, overlaid at the published projection by
    ``stats.build_model_info_summary``/``build_model_info_detail``. Writing the
    declaration here is what left a removed override in the store forever.
    A sync changes that projection, so it invalidates the /api/model-info
    response cache even though no metadata column moved.
    """
    if _write_conn is None:
        return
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
            _write_conn.execute(
                "INSERT INTO model_info (model_key, provider, model_id, display_name, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (model_key) DO UPDATE SET "
                "provider = excluded.provider, model_id = excluded.model_id, "
                "display_name = COALESCE(excluded.display_name, model_info.display_name), "
                "updated_at = excluded.updated_at",
                (entry["id"], provider_name, entry["model_id"], entry["name"], time.time()),
            )
    st.invalidate_model_info_response_cache()


def load_all_model_info() -> dict[str, dict]:
    """Load all model_info rows into a dict keyed by model_key.

    Only includes metadata fields (context_window, pricing, capabilities).
    Called at startup to populate model_info_cache.

    A stored price the canonical contract rejects
    (``model_info._CANONICAL_NUMERIC_BOUNDS``) is dropped here, not only at
    ingestion: a row written before the per-million fix kept its value, and a
    model the provider no longer lists is never refetched, so
    ``/api/model-info`` served it forever. This is the one loader behind
    ``model_info_cache``, so the drop covers the summary and the detail
    projection. One WARNING per model names the row and the dropped fields -
    enough to find it without printing the rest of its metadata. The durable
    copy is repaired by migration v41.
    """
    from backend import model_info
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
            model_info.bounded_prices(info, model_key=mk)
            if info:
                result[mk] = info
        return result


def update_model_info(model_key: str, info: dict, overwrite: bool = False,
                      force: frozenset[str] | tuple[str, ...] = ()):
    """Upsert observed metadata fields for a model_info row (thread-safe).

    ``model_info`` is the **observation store**. A metadata key the model's
    registry entry declares explicitly is owned by the configuration and is
    never written here: ``models.registry_metadata_overrides()`` supplies it at
    the published projection (``stats.build_model_info_summary`` and
    ``build_model_info_detail``), so the row can neither retain a removed
    override nor let a provider/probe observation contradict the declaration.
    ``overwrite=True`` replaces stored observations (provider API, probe),
    ``overwrite=False`` fills only NULL columns (HuggingFace enrichment).

    ``force`` names fields whose caller has decided a replacement is intended
    even for a fill-only write (``_share_hf_descriptions`` swapping an HF
    placeholder description). It is bounded to ``MODEL_INFO_FIELDS`` and never
    reopens the registry-owned path.

    Returns the attempted fields as the row actually stores them (a bool column
    stays 0/1, ``last_fetched_at`` is included), or ``None`` when nothing was
    attempted. A returned value is therefore what a restart would load; a
    fill-only write that the COALESCE rule ignored reports the stored value,
    not the attempted one. Called through ``run_write`` from ``model_info.py``
    and ``scheduler.py``.
    """
    from backend.models import registry_metadata_overrides
    from backend.state import MODEL_INFO_BOOL_FIELDS, MODEL_INFO_FIELDS

    if _write_conn is None or not info:
        return None
    overrides = registry_metadata_overrides(model_key)
    forced = frozenset(force) & MODEL_INFO_FIELDS
    attempted = {
        k: v for k, v in info.items()
        if k in MODEL_INFO_FIELDS and v is not None and k not in overrides
    }
    display_name = attempted.pop("display_name", None)
    if not attempted and display_name is None:
        return None
    provider = info.get("provider", "")
    model_id = info.get("model_id") or parse_model_key(model_key)[1]
    with _write_lock, _write_transaction():
        sets = []
        for k in attempted:
            if overwrite or k in forced:
                sets.append(f"{k} = excluded.{k}")
            elif k in MODEL_INFO_BOOL_FIELDS:
                sets.append(f"{k} = COALESCE(NULLIF(model_info.{k}, 0), excluded.{k})")
            else:
                sets.append(f"{k} = COALESCE(model_info.{k}, excluded.{k})")
        if display_name is not None:
            # display_name is the prefix column (see the INSERT): never repeat
            # it in the dynamic column list, where SQLite would accept the
            # duplicate and bind the prefix value.
            if overwrite or "display_name" in forced:
                sets.append("display_name = excluded.display_name")
            else:
                sets.append("display_name = COALESCE(model_info.display_name, excluded.display_name)")
        cols = list(attempted)
        insert_cols = ["model_key", "provider", "model_id", "display_name", *cols, "last_fetched_at", "updated_at"]
        placeholders = ", ".join("?" * len(insert_cols))
        returning = [*cols, "display_name", "last_fetched_at"]
        now = time.time()
        row = _write_conn.execute(
            f"INSERT INTO model_info ({', '.join(insert_cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT (model_key) DO UPDATE SET {', '.join(sets)}, "
            "last_fetched_at = excluded.last_fetched_at, updated_at = excluded.updated_at "
            f"RETURNING {', '.join(returning)}",
            (
                model_key, provider, model_id,
                display_name if display_name is not None else model_id,
                *attempted.values(), now, now,
            ),
        ).fetchone()
    return {k: row[k] for k in returning}


_SQLITE_INT_MAX = 2 ** 63 - 1
# ``model_state`` numeric columns and the shape each one stores. The bulk
# loader, the adoption snapshot, and the boot repair share this one list, so a
# foreign cell cannot be normalized by one reader and trusted by another.
_STATE_INTEGER_COLUMNS = ("write_seq", "total_tests", "total_success")
_STATE_FLOAT_COLUMNS = ("reliability_score", "uptime_pct")
_STATE_EPOCH_COLUMNS = ("first_ts_epoch", "degraded_since")
# ``last_result_id`` is a nullable rowid: invalid/zero reads as "no watermark"
# (NULL), never as rowid 0.
_STATE_ROWID_COLUMN = "last_result_id"
_STATE_NUMERIC_COLUMNS = (
    *_STATE_INTEGER_COLUMNS, *_STATE_FLOAT_COLUMNS, *_STATE_EPOCH_COLUMNS,
    _STATE_ROWID_COLUMN,
)


def _bounded_int(value, column: str) -> int:
    """Coerce one stored integer cell to SQLite's storable integer range.

    Only a stored INTEGER is a value the writer can order and persist. A
    foreign/edited TEXT or REAL cell reads as 0 - never raises, never coerces a
    numeric spelling, and never poisons the writer's counter arithmetic. A
    negative integer reads as 0. A Python integer above ``_SQLITE_INT_MAX`` is
    not storable as an INTEGER at all; the writer's own arithmetic saturates
    before producing it (``_saturating_increment``/``_next_write_seq``), so
    such a cell is foreign and reads as 0. The previous "no room for +1" reset
    made ``MAX-1`` a landmine: the first write produced ``MAX``, this function
    returned 0, and the CAS then refused the state update forever (S2-33-03).
    """
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, int):
        note_projection_drop(column, value, "an integer")
        return 0
    if value < 0 or value > _SQLITE_INT_MAX:
        note_projection_drop(column, value, "a bounded integer")
        return 0
    return value


# ``model_state`` counters are lifetime values: at the storable ceiling they
# saturate instead of wrapping to zero (zeroing would lose the whole lifetime
# count). One owner for the produced increment so staging, the commit-point
# projection, and the drop repair cannot disagree with ``_bounded_int``.
_COUNTER_CEILINGS_LOGGED: set[str] = set()


def _saturating_increment(value, increment: int, column: str) -> int:
    """Add one accepted result's increment to a lifetime counter, saturating.

    ``value`` may be a cache counter (an int the event loop just produced) or a
    durable cell; both are normalized by ``_bounded_int`` first. A produced
    value above ``_SQLITE_INT_MAX`` is saturated to the ceiling with one log
    per column, never silently reset: the flush then persists exactly the
    cache's value and the lifetime total stays truthful.
    """
    current = _bounded_int(value, column)
    if increment <= 0:
        return current
    produced = current + increment
    if produced <= _SQLITE_INT_MAX:
        return produced
    if column not in _COUNTER_CEILINGS_LOGGED:
        _COUNTER_CEILINGS_LOGGED.add(column)
        log.warning(
            "%s reached SQLite's storable integer ceiling (%d); further "
            "increments saturate instead of wrapping to zero",
            column, _SQLITE_INT_MAX,
        )
    return _SQLITE_INT_MAX


def _finite_float(value, column: str) -> float | None:
    """Coerce one stored REAL cell to a finite float, or None when unusable."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        note_projection_drop(column, value, "a finite number")
        return None
    if not math.isfinite(number):
        note_projection_drop(column, value, "a finite number")
        return None
    return number


def _normalize_state_row(row) -> dict:
    """Apply the numeric contract to one ``model_state`` row.

    The one projection shared by ``get_all_model_states`` (the startup loader's
    boundary) and ``_persisted_state_row`` (the adoption/read boundary). A row
    cell that is not the column's stored type becomes the safe default instead
    of escaping into the cache, where it used to refuse boot (``int('abc')``)
    or crash the next write (``str + int``). Non-numeric columns pass through.
    """
    state = dict(row)
    for column in _STATE_EPOCH_COLUMNS:
        if column in state:
            state[column] = _known_ts(state[column])
    for column in _STATE_INTEGER_COLUMNS:
        if column in state:
            state[column] = _bounded_int(state[column], column)
    for column in _STATE_FLOAT_COLUMNS:
        if column in state:
            state[column] = _finite_float(state[column], column)
    if _STATE_ROWID_COLUMN in state:
        raw = state[_STATE_ROWID_COLUMN]
        rowid = None if raw is None else _bounded_int(raw, _STATE_ROWID_COLUMN)
        state[_STATE_ROWID_COLUMN] = rowid or None
    return state


def get_all_model_states() -> dict[str, dict]:
    """Get all model states as {model_key: {status, uptime_pct, ...}}.

    The startup loader that builds cache entries from this map is also the
    owner of their ``_write_seq`` projection: it stamps the durable sequence
    onto each entry, so the ordering guard survives a restart. An entry built
    outside that loader stays unprojected and adopts the row on its first
    write (``_seed_entry_from_db``).

    Every numeric column passes through ``_normalize_state_row`` here: this is
    the bulk trust boundary for a restored/imported/edited store, so a TEXT
    ``write_seq`` cannot refuse boot and a TEXT counter cannot crash the first
    write. The durable row itself is repaired by ``_repair_state_numerics`` in
    the boot reconcile.
    """
    with _ReadConn() as conn:
        rows = conn.execute("SELECT * FROM model_state").fetchall()
        return {r["model_key"]: _normalize_state_row(r) for r in rows}


# ── Startup bulk load ──────────────────────────────────────────────────────

def _result_model_keys(conn, cutoff: float | None = None):
    """Stream the distinct model keys that have rows in either tier.

    One owner for "which models have results", shared by ``_load_all_last()``,
    ``load_all_recent_history()`` and the reconcile discovery scan. Streaming
    (not ``fetchall``) keeps the reconcile contract: it may only walk the
    cursor. The cold arm is what keeps a fully-folded model from disappearing
    at startup - without it a model whose every row is in a chunk looks
    orphaned and loses its status and ``first_ts_epoch`` on each boot.
    ``cutoff`` limits discovery to models with rows at/after that epoch (the
    recent-history window). The cold arm is still needed there: a period folded
    under a smaller historical raw window can hold rows a raised
    ``recent_history`` now includes, and ``max_ts`` names it.
    """
    if cutoff is None:
        cursor = conn.execute(
            "SELECT model_key FROM test_results UNION "
            "SELECT model_key FROM cold_chunks WHERE kind = ?",
            (cold_db.COLD_KIND,),
        )
    else:
        cursor = conn.execute(
            "SELECT model_key FROM test_results WHERE ts_epoch >= ? UNION "
            "SELECT model_key FROM cold_chunks WHERE kind = ? AND max_ts >= ?",
            (cutoff, cold_db.COLD_KIND, cutoff),
        )
    for row in cursor:
        yield row["model_key"]


def _model_keys_with_results(conn, cutoff: float | None = None) -> list[str]:
    """Model keys that have result rows in either tier (list form)."""
    return list(_result_model_keys(conn, cutoff))


def _scan_last_winners(conn, keys, condition: str, params: tuple,
                       cold_test_type: str | None,
                       cold_success: bool) -> dict[str, dict]:
    """Per-key raw winner plus cold candidate on one pinned connection."""
    result: dict[str, dict] = {}
    for model_key in keys:
        row = conn.execute(
            f"SELECT * FROM test_results WHERE model_key = ? {condition} "
            f"AND {_TS_EPOCH_GUARD} "
            "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
            (model_key, *params),
        ).fetchone()
        best = _row_to_dict(row) if row is not None else None
        best_ts = _known_ts(best.get("ts_epoch")) if best else None
        if best_ts is None:
            best = None
        cold = cold_db._cold_last_row(
            conn, model_key, cold_test_type, success_final=cold_success,
            floor_ts=best_ts,
        )
        if cold is not None:
            cold_ts = _known_ts(cold.get("ts_epoch"))
            if cold_ts is not None:
                candidate = (cold_ts, cold.get("id") or 0)
                current = ((best_ts, best.get("id") or 0)
                           if best is not None else None)
                if current is None or candidate > current:
                    best = _row_to_dict(cold)
        if best is not None:
            result[model_key] = best
    return result


def _load_all_last(where_clause: str = "", params: tuple = (), *,
                   cold_test_type: str | None = None,
                   cold_success: bool = False,
                   model_keys: set[str] | None = None,
                   conn=None) -> dict[str, dict]:
    """Get the most recent result per model with optional WHERE filter.

    One indexed ``ORDER BY ts_epoch DESC, id DESC LIMIT 1`` per model instead
    of a ``ROW_NUMBER()`` window over every row in the table. The id tie-break
    is preserved, so rows sharing a timestamp still resolve to the one inserted
    last. The old window also materialised an ``rn`` column that no consumer
    used.

    ``model_keys`` is the served key set at a boot boundary. ``None`` keeps the
    unfiltered discovery used by tests and diagnostics; a multi-key set
    intersects the distinct scan before the first per-model query, so retained
    rows for models removed from ``models.yaml`` are never loaded. A one-key set
    (the adoption owner) queries that key directly instead of scanning every
    distinct key. The discovery primitive itself stays unfiltered because
    reconcile still needs every persisted key.

    ``cold_test_type``/``cold_success`` describe the same filter for the cold
    tier: the newest chunk row is compared with the raw winner only when the
    metadata says it can win, so a folded model keeps its slot and a normal
    model decodes nothing. ``cold_success`` is the success-slot definition
    (reachable, successful, not a retry).

    The raw winner and every cold hydration share one pinned snapshot
    (``cold_db._pinned_read``): a retention delete between the metadata lookup
    and the decode would otherwise quarantine a chunk that is simply gone and
    report no newest row for an intact model. ``conn`` lets the adoption read
    run its four projections on the one snapshot it already pinned.
    """
    condition = f"AND {where_clause}" if where_clause else ""
    served = None if model_keys is None else set(model_keys)

    def scan(conn) -> dict[str, dict]:
        # The one-key adoption path never needs the fleet-wide discovery scan.
        keys = (served if served is not None and len(served) == 1
                else _model_keys_with_results(conn))
        if served is not None:
            keys = [model_key for model_key in keys if model_key in served]
        return _scan_last_winners(
            conn, keys, condition, params, cold_test_type, cold_success)

    if conn is not None:
        return scan(conn)
    with _ReadConn() as read_conn, cold_db._pinned_read(read_conn):
        return scan(read_conn)


def load_all_last_results(*, model_keys: set[str] | None = None) -> dict[str, dict]:
    """Get the most recent result per model in one query."""
    return _load_all_last(model_keys=model_keys)


def load_all_last_health_results(*, model_keys: set[str] | None = None) -> dict[str, dict]:
    """Get the most recent health check result per model."""
    return _load_all_last("test_type = ?", ('health',), cold_test_type="health",
                          model_keys=model_keys)


def load_all_last_benchmark_results(*, model_keys: set[str] | None = None) -> dict[str, dict]:
    """Get the most recent benchmark result per model."""
    return _load_all_last("test_type = ?", ('benchmark',),
                          cold_test_type="benchmark", model_keys=model_keys)


def load_all_last_successful_benchmarks(*, model_keys: set[str] | None = None) -> dict[str, dict]:
    """Get the most recent successful *final* benchmark per model.

    A benchmark is successful only when it was both reachable and completed;
    reachability alone (available=1) is not enough. Retry attempts are
    diagnostics, not results: the runtime success slot is advanced by the final
    record only (``_should_retry``/``record_retry_async`` never touch it), so a
    loader that let an available+successful retry win would seed a restart with
    a ``last_success_test`` the running process could never produce.
    """
    return _load_all_last(_SUCCESS_FINAL_FILTER, ('benchmark',),
                          cold_test_type="benchmark", cold_success=True,
                          model_keys=model_keys)


def load_all_last_successful_health_results(*, model_keys: set[str] | None = None) -> dict[str, dict]:
    """Get the most recent successful *final* health check per model.

    Same contract as the benchmark success slot: retry attempts never win it.
    """
    return _load_all_last(_SUCCESS_FINAL_FILTER, ('health',),
                          cold_test_type="health", cold_success=True,
                          model_keys=model_keys)


def load_recent_history_for_model(model_key: str, *, limit: int | None = None,
                                  cutoff: float | None = None,
                                  conn=None) -> list[dict]:
    """One model's in-memory recent-history window, oldest-first.

    The single projection and query shared by the startup bulk loader and the
    durable-adoption path (``_seed_entry_from_db``): a cache entry recreated
    mid-process must see the same records the startup loader would have built
    it with, or its first uptime calculation would count only the new row and
    report 100%.

    The window is read through the cold bridge: a period folded under a smaller
    historical raw window stays folded, so after ``metrics.recent_history`` is
    raised it can hold rows this window includes. ``page`` hands the bridge the
    reader's own predicate so it decodes only the chunks this newest-first
    slice needs, and no overlapping chunk yields the exact ``test_results``
    text (and plan) unchanged.

    The bridge is tolerant here because this is the cache projection, not a
    served history page: a damaged chunk is quarantined (visible in
    ``cold_db.cold_corrupt_chunks()``) and its period is absent from
    ``recent_history`` until repaired. That is an accepted undercount; the
    exactness history page (``get_model_history``) still raises instead of
    serving a partial answer. This one loader also serves the durable-adoption
    path, where raising would refuse a re-created entry's writes.
    """
    if limit is None:
        limit = _effective_history_cap()
    if cutoff is None:
        cutoff = time.time() - c.recent_history_seconds
    select = sql_projection(_RECENT_HISTORY_COLS)
    where = f"model_key = ? AND ts_epoch >= ? AND {_TS_EPOCH_GUARD}"
    params = (model_key, cutoff)

    def _read(reader):
        with cold_db._cold_rows(
                reader, model_key=model_key, since=cutoff, finals_only=False,
                page=(where, params, limit), tolerant=True) as source:
            return reader.execute(
                f"SELECT {select} FROM {source} WHERE {where} "
                "ORDER BY ts_epoch DESC, id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()

    if conn is None:
        with _ReadConn() as reader:
            rows = _read(reader)
    else:
        rows = _read(conn)
    # recent_history is oldest-first; the query walks newest-first.
    return [_history_record(dict(r)) for r in reversed(rows)]


def load_all_recent_history(limit: int | None = None, *,
                            model_keys: set[str] | None = None) -> dict[str, list[dict]]:
    """Get the last N test results per model (benchmarks + health).

    Includes every test type so ``recent_history`` covers the configured
    duration; both the count cap and time window apply. One indexed query per
    model (``model_key, ts_epoch DESC``) avoids materialising the table, and
    only ``_RECENT_HISTORY_COLS`` are selected because in-memory consumers
    never read the other columns.

    ``model_keys`` is the served key set the caller actually holds (the boot
    registry, or ``set(model_cache)`` on a hot refill). ``None`` keeps the
    unfiltered loader for tests and diagnostics. The distinct scan stays the
    one discovery owner; an O(1) set intersection drops retained keys for
    models removed from ``models.yaml`` before their first history query, so
    their rows stay on disk without occupying the served process's heap.

    Each model's window comes from ``load_recent_history_for_model``, so a
    period that was folded before ``metrics.recent_history`` was raised is
    unioned back in when it overlaps the requested window.
    """
    if limit is None:
        limit = _effective_history_cap()
    cutoff = time.time() - c.recent_history_seconds
    served = None if model_keys is None else set(model_keys)
    result: dict[str, list[dict]] = {}
    with _ReadConn() as conn:
        discovered = _model_keys_with_results(conn, cutoff)
        if served is None:
            selected = discovered
        else:
            selected = [mk for mk in discovered if mk in served]
            skipped = len(discovered) - len(selected)
            if skipped:
                log.info(
                    "History loader skipped %d retained model key(s) with no "
                    "registry entry; their rows stay durable but are not loaded",
                    skipped,
                )
        for mk in selected:
            result[mk] = load_recent_history_for_model(
                mk, limit=limit, cutoff=cutoff, conn=conn)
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

    ``metrics.archived_retention_days`` is the one policy: ``null`` keeps
    archived history forever, a positive day count bounds it. A non-finite or
    non-positive value (including an ``inf`` cutoff from ``1e308 * 86400``) is
    treated as "keep forever" with one warning, never as "prune everything".
    The key is required in ``app.yaml``, so it is read directly.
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


def _entry_lost_newest(ce: dict, cutoff_ts: float) -> bool:
    """True when a cached last-run timestamp names a row the cutoff removed."""
    timestamps = (
        ce.get("last_benchmark_epoch"),
        (ce.get("last_test") or {}).get("ts_epoch"),
        ce.get("last_success_epoch"),
        (ce.get("last_success_test") or {}).get("ts_epoch"),
        ce.get("last_health_epoch"),
        ce.get("last_health_success_epoch"),
    )
    return any(
        ts is not None and ts < cutoff_ts
        for ts in (_known_ts(value) for value in timestamps)
    )


def _cache_token_map() -> dict[str, tuple]:
    """The retention compare-and-set token for the current ``model_cache``."""
    return {
        mk: (entry.get("first_ts_epoch"), entry.get("_write_seq"))
        for mk, entry in model_cache.items()
    }


def cache_stamp() -> dict[str, tuple]:
    """Snapshot the retention compare-and-set token where the dict is owned.

    Called on the event loop, never from a worker thread: iterating the live
    ``model_cache`` from the executor raises ``RuntimeError: dictionary changed
    size during iteration`` when a model is inserted (first dispatch) or
    removed (config reload) mid-iteration, aborting the whole cleanup cycle.
    The returned mapping is ``{model_key: (first_ts_epoch, _write_seq)}``.

    This token describes the cache when the cleanup *queues* its write. The
    purge also snapshots the cache after that write commits
    (``_post_commit_cache_stamp``), because an adoption can complete in
    between. A durable model keeps this queue-time token when its start is
    known, so the transaction's older projection cannot overwrite a write
    staged after it; an absent or start-less token falls back to the
    post-commit observation.
    """
    return _cache_token_map()


def _post_commit_cache_stamp() -> dict[str, tuple]:
    """Snapshot the cache token after a purge commits (caller holds the lock).

    ``cache_stamp()`` runs on the event loop before ``run_write`` queues the
    purge, so an entry adopted while that write waits - or while its
    transaction is open - is absent from it, or carries the empty factory
    token. The caller holds ``_cache_history_lock`` across the deletion-epoch
    bump and this copy, so no adoption can install a pre-purge projection in
    between: one that installs later either observed the new epoch and read
    post-purge rows, or captured an older epoch and retries at install. This
    token is the expected ``first_ts_epoch``/``_write_seq`` for every
    cache-only adopted key, and the fallback for a durable model whose
    queue-time token has no known start; the lock is never held across the SQL
    derivation, which stays on the write executor under ``_write_lock`` so no
    durable write can interleave after the commit.
    """
    return _cache_token_map()


def _reclaim_unservable_raw_rows(conn) -> int:
    """Delete raw rows no reader can ever serve (caller owns the txn).

    A restored/imported ``ts_epoch`` can be a TEXT cell or a REAL ``Inf``. The
    read predicate hides it everywhere, but the age cutoff (``ts_epoch < ?``)
    is false for ``Inf``, so without this delete such a row would be immortal.
    The legacy ``0`` sentinel is not poison and is kept by the predicate.
    """
    return conn.execute(
        f"DELETE FROM test_results WHERE {unservable_ts_sql()}"
    ).rowcount


def _purge_expired_raw_rows(conn, cutoff_epoch, archived_cutoff_epoch) -> int:
    """Raw age deletes for the folding-disabled opt-out (caller owns the txn).

    With folding enabled this is never called: raw rows leave only inside the
    fold's verified chunk transaction. The two predicates and their
    ``NOT_ARCHIVED_SQL`` boundary are unchanged from the historical purge.
    """
    deleted = 0
    if cutoff_epoch is not None:
        deleted = conn.execute(
            f"DELETE FROM test_results WHERE ts_epoch < ? AND {NOT_ARCHIVED_SQL}",
            (cutoff_epoch,),
        ).rowcount
    if archived_cutoff_epoch is not None:
        deleted += conn.execute(
            "DELETE FROM test_results WHERE ts_epoch < ? AND model_key IN ("
            "  SELECT model_key FROM model_state "
            "  WHERE archived = 1 AND model_key IS NOT NULL)",
            (archived_cutoff_epoch,),
        ).rowcount
    return deleted


def delete_old_results(cutoff_epoch: float | None,
                       cache_stamp: dict[str, tuple],
                       archived_cutoff_epoch: float | None = None) -> int:
    """Delete cold history past either retention bound; the two are independent.

    With folding enabled (``metrics.raw_detail_window_seconds`` is not
    ``None``) raw ``test_results`` rows are **never** deleted here: the fold is
    the only owner of that delete, and it removes a period only inside the
    transaction that stores and verifies its chunk. Age-based deletion would
    race the period-based fold - at ``retention_days == raw window`` it always
    won - and a refused fold would silently lose the rows it never encoded.
    The bounds still apply to ``cold_chunks`` through ``_purge_cold``, so data
    beyond retention is removed after it has been encoded; a period the fold
    keeps refusing stays raw until an operator repairs it.

    With folding disabled (``raw_detail_window_seconds: null``) the raw rows
    are the only tier, so this is the documented lossy opt-out and both
    cutoffs delete them exactly as before.

    ``cutoff_epoch`` bounds **live** models and comes from
    ``metrics.retention_days``; ``None`` is that setting's "keep every row
    forever" opt-out and skips the live delete entirely.
    ``archived_cutoff_epoch`` bounds **archived** models (retained history):
    the default ``None`` resolves ``metrics.archived_retention_days`` here, and
    an explicit epoch overrides the policy (tests). ``NOT_ARCHIVED_SQL``
    selects live models.

    ``cache_stamp`` (from ``db.cache_stamp()``) is the durable-model CAS token
    when its start is known; an absent or start-less token uses the post-commit
    snapshot taken under the history lock with the deletion-epoch bump
    (``_post_commit_cache_stamp``), like the cache-only half. The count includes
    cold rows removed from chunks, so storage maintenance sees the whole purge.

    The durable rows own the projection: after a delete, ``first_ts_epoch`` is
    re-derived from the oldest survivor (and cleared when none survives), and
    every model that lost its newest benchmark/health row is refreshed through
    ``_finish_cached_after_purge`` (which also owns the ``_bump_entry_versions``
    memo drop), so cards, ranges, and the modal never describe a purged row.
    A cache-only adoption with no ``model_state`` row is part of the same
    repair (``_rederive_state_less_starts_after_purge`` derives its start from
    the committed store and the sync installs it); nothing deleted means no
    repair, sync, or ETag invalidation.
    """
    if _write_conn is None:
        return 0
    with _write_lock:
        # Capture the generation only after the writer lock is held: init()
        # cannot swap the connection under this lock, so a re-init that lands
        # while this call waits retires the old connection before the capture.
        # A capture before the lock would describe A while the purge runs on B,
        # and the post-commit guard would then skip B's legitimate sync
        # (A-FC-S2-1). The between-commit-and-sync guard below remains.
        generation = _generation
        with _write_transaction():
            (deleted, archived_cutoff_epoch, before, starts, incomplete,
             recompute) = _purge_old_results_locked(
                cutoff_epoch, archived_cutoff_epoch)
            if not deleted:
                return 0
        # Same epoch ordering as the archive prune: advance the deletion epoch
        # after the commit and before releasing the writer lock, so a captured
        # reload map cannot overwrite the delete's decision. The same lock
        # covers the post-commit snapshot: no adoption can install a pre-purge
        # projection between them (A-NEW-3).
        with _cache_history_lock:
            _bump_purge_generation_locked()
            state_less_stamp = _post_commit_cache_stamp()
        # Still under the writer lock on the single write executor: the store
        # is the committed delete; the cache lock is not held across this SQL.
        state_less = _rederive_state_less_starts_after_purge(
            state_less_stamp, cutoff_epoch, starts, incomplete)
    changed, synced = _sync_after_retention(
        starts, before, cutoff_epoch, archived_cutoff_epoch, cache_stamp,
        incomplete, recompute, generation=generation, state_less=state_less,
        state_less_stamp=state_less_stamp,
    )
    if deleted or changed or synced:
        invalidate_metrics_cache()
    return deleted


def _purge_old_results_locked(cutoff_epoch, archived_cutoff_epoch):
    """Delete past either bound and derive the durable post-purge projection.

    The caller holds ``_write_lock`` and the write transaction, which is what
    makes the fold policy and the archived bound sample the mode in force at
    delete time. Returns ``(deleted, archived_cutoff, before, starts,
    incomplete, recompute)``; nothing deleted returns empty projections. The
    cache-only state-less starts are derived after the commit from the
    post-commit snapshot, not here: an adoption can install while this
    transaction is open (see ``_post_commit_cache_stamp``).
    """
    # The fold policy and the archived bound are sampled at delete time, under
    # the writer lock that owns the delete. A purge can wait an arbitrary time
    # for this lock while a reload applies a new
    # ``raw_detail_window_seconds``; sampling before the wait made the lossy
    # no-fold branch delete raw rows that a now-enabled fold owns.
    if archived_cutoff_epoch is None:
        archived_cutoff_epoch = archived_retention_cutoff()
    fold_owns_raw = getattr(c, "raw_detail_window_seconds", None) is not None
    # An unservable timestamp is not history: it can never be read, charted,
    # or selected by the age cutoff, so retention reclaims it in either fold
    # mode before applying the normal raw policy.
    deleted = _reclaim_unservable_raw_rows(_write_conn)
    if not fold_owns_raw:
        deleted += _purge_expired_raw_rows(
            _write_conn, cutoff_epoch, archived_cutoff_epoch)
    # The cold tier is history, not an exemption: the same two bounds apply
    # to chunks (whole chunks before the bound are dropped, the one the
    # bound cuts through is rewritten). Committed with any raw deletes, so
    # a failed rewrite leaves both tiers untouched.
    deleted += cold_db._purge_cold(
        _write_conn, cutoff_epoch, archived_cutoff_epoch, project=_row_to_dict)
    if not deleted:
        return 0, archived_cutoff_epoch, {}, {}, set(), {}
    before, starts, incomplete = _rederive_starts_after_purge(
        cutoff_epoch, archived_cutoff_epoch)
    # The purge owns the rolling projection: recompute status, outage start,
    # and uptime from the survivors inside this transaction for every model
    # whose durable start moved (the models that lost rows), then hand the
    # tuples to the cache sync so card and row agree.
    recompute: dict[str, tuple] = {}
    for mk, (start, _archived) in starts.items():
        if mk in incomplete or before.get(mk) == start:
            continue
        try:
            recompute[mk] = _recompute_model_state(mk, _write_conn)
        except coldstore.ColdStoreError:
            # A damaged chunk the start scan did not need is still unreadable
            # to the full replay. Skip this model exactly like an incomplete
            # start scan: its cache history must not be filtered and its
            # stored projection stays until a boot or operator repair can
            # read it. One quarantine is already logged by the decode owner;
            # retention must not abort.
            incomplete.add(mk)
    return deleted, archived_cutoff_epoch, before, starts, incomplete, recompute


def _rederive_starts_after_purge(live_cutoff=None, archived_cutoff=None
                                 ) -> tuple[dict, dict, set[str]]:
    """Repair the data start after a delete, inside the purge transaction.

    Returns ``(before, starts, incomplete)``: the pre-purge durable starts, the
    post-repair ``{model_key: (first_ts_epoch, archived)}`` projection, and the
    models whose cold start scan hit a quarantined chunk. The caller holds
    ``_write_lock`` and has already deleted at least one row.

    Only a model whose stored start row the purge could have deleted is
    repaired: its start is ``NULL``, the legacy ``0`` sentinel, or below the
    cutoff that applied to it. Every other model keeps its stored value - the
    data start is exact (``reconcile_model_state`` wrote it) and chunk metadata
    only proves a lower bound, so re-deriving all of them from ``min_ts`` moved
    an untouched model's start by up to one period whenever any other model was
    purged. A model whose decode fails keeps its stored start and logs once;
    retention must not be blocked by one unreadable chunk. That model is also
    returned in ``incomplete``: its cache history must not be filtered by the
    cutoff, because rows the quarantine kept durable would be dropped from RAM.
    """
    rows = _write_conn.execute(
        "SELECT model_key, first_ts_epoch, archived FROM model_state"
    ).fetchall()
    before = {r["model_key"]: r["first_ts_epoch"] for r in rows}
    incomplete: set[str] = set()
    for row in rows:
        model_key, stored_raw = row["model_key"], row["first_ts_epoch"]
        # ``test_results.ts_epoch`` has a numeric contract; a foreign/corrupt
        # start must never be compared with a cutoff or carried into the next
        # pass. Repair it to NULL here, inside the purge transaction, so the
        # next pass heals instead of raising.
        stored = _known_ts(stored_raw)
        if stored_raw is not None and stored is None:
            _write_conn.execute(
                "UPDATE model_state SET first_ts_epoch = NULL WHERE model_key = ?",
                (model_key,),
            )
        cutoff = archived_cutoff if row["archived"] else live_cutoff
        if stored is not None and (cutoff is None or stored >= cutoff):
            continue
        exact, complete = cold_db._data_start_epoch_state(_write_conn, model_key)
        exact = _known_ts(exact)
        if not complete:
            # A quarantined chunk is the only remaining evidence for this
            # start (the quarantine owner logged it once): keep the stored
            # value rather than replace it with a partial lower bound.
            incomplete.add(model_key)
            continue
        if exact != stored:
            _write_conn.execute(
                "UPDATE model_state SET first_ts_epoch = ? WHERE model_key = ?",
                (exact, model_key),
            )
    state_rows = _write_conn.execute(
        "SELECT model_key, first_ts_epoch, archived FROM model_state"
    ).fetchall()
    starts = {r["model_key"]: (r["first_ts_epoch"], r["archived"]) for r in state_rows}
    _clear_stale_analysis_after_purge(before, starts)
    return before, starts, incomplete


def _rederive_state_less_starts_after_purge(stamp, live_cutoff, starts,
                                            incomplete):
    """Derive the post-purge start of a cache-only adopted model.

    A hot-added model is adopted as a cache entry with no ``model_state`` row
    until its first write (``_seed_entry_from_db``), so
    ``_rederive_starts_after_purge`` cannot repair it. Its cached
    ``first_ts_epoch`` is the exact adoption start (the boot/repair contract),
    so a value below the live cutoff is the evidence that this delete can have
    removed its oldest rows. The post-purge start comes from the same
    retained-row owner the durable path uses
    (``cold_db._data_start_epoch_state``). The derivation runs after the
    commit, while the caller still holds ``_write_lock``: the single write
    executor cannot interleave another durable write, so it sees exactly the
    committed store, and no second start formula exists. An archived
    state-less model cannot exist (the flag lives on ``model_state``), so only
    ``live_cutoff`` applies.

    ``stamp`` is the post-commit snapshot taken under ``_cache_history_lock``
    with the deletion-epoch bump, not the scheduler's queue-time
    ``cache_stamp``: an adoption that installed while the write waited or
    while the transaction was open is included, and one that installs after
    the snapshot either observed the new epoch and read post-purge rows or
    retries at install. That observed ``first_ts_epoch`` is also the cache
    sync's compare-and-set expectation.

    Returns ``{model_key: exact_start}`` for the entries the cache sync must
    reconcile; a model whose scan hits a quarantined chunk joins
    ``incomplete`` instead, because its post-purge start is only a lower bound
    and filtering its RAM window would drop a row the purge left durable.
    Models that are not in ``stamp`` (no cache owner) or that already carry a
    state row are left to the durable path.
    """
    if stamp is None or live_cutoff is None:
        return {}
    derived: dict[str, float | None] = {}
    for model_key, (start, _seq) in stamp.items():
        if model_key in starts:
            continue
        cached = _known_ts(start)
        if cached is None or cached >= live_cutoff:
            continue
        exact, complete = cold_db._data_start_epoch_state(
            _write_conn, model_key)
        exact = _known_ts(exact)
        if not complete:
            incomplete.add(model_key)
            continue
        if exact != cached:
            derived[model_key] = exact
    return derived


def _model_has_retained_rows(conn, model_key: str) -> bool:
    """Whether raw or cold rows still exist for one model (purge transaction)."""
    return conn.execute(
        "SELECT 1 FROM test_results WHERE model_key = ? "
        "UNION ALL "
        "SELECT 1 FROM cold_chunks WHERE kind = ? AND model_key = ? LIMIT 1",
        (model_key, cold_db.COLD_KIND, model_key),
    ).fetchone() is not None


def _repair_analysis_after_delete(conn, model_keys, *, pruned_after: bool) -> int:
    """Clear durable analysis a committed delete invalidated (delete transaction).

    The one post-delete analysis owner for both production deleters, run on
    the delete's own transaction so a crash/restart cannot reload a map that
    names deleted rows and re-persist it.

    ``pruned_after`` selects the direction:

    * retention (``False``) deletes rows *before* its cutoff. Its evidence is a
      data start that moved: a map whose ``since_ts`` predates the new start
      begins on a deleted row, so ``trends_json`` is cleared; the
      ``reliability_score`` stays because R's scope is the surviving checks
      (a partial purge is not proof that the score is false).
    * archive prune (``True``) deletes rows *after* the last success. Any map
      or score whose window started at or before the cutoff may include the
      deleted trailing failures (``since_ts`` bounds only the start, never the
      end), so both columns are cleared. The post-commit sync recomputes a
      fresh map when a complete RAM window survived; a cold-only survivor
      stays cleared rather than serve a map over rows that no longer exist.

    A model with no surviving raw/cold row is an explicit full clear in both
    directions. A non-object stored map is corrupt and is cleared the same way.
    """
    cleared = 0
    for model_key in model_keys:
        row = conn.execute(
            "SELECT first_ts_epoch, trends_json, reliability_score "
            "FROM model_state WHERE model_key = ?",
            (model_key,),
        ).fetchone()
        if row is None or (row["trends_json"] is None
                           and row["reliability_score"] is None):
            continue
        has_rows = _model_has_retained_rows(conn, model_key)
        if not has_rows or pruned_after:
            clear_trends = clear_reliability = True
        else:
            clear_trends = False
            clear_reliability = False
            start = _known_ts(row["first_ts_epoch"])
            if row["trends_json"] is not None:
                try:
                    parsed = orjson.loads(row["trends_json"])
                except Exception:
                    parsed = None
                if not isinstance(parsed, dict):
                    clear_trends = True
                else:
                    since = _known_ts(parsed.get("since_ts"))
                    if since is not None:
                        clear_trends = start is not None and since < start
        if not (clear_trends or clear_reliability):
            continue
        sets = []
        if clear_trends:
            sets.append("trends_json = NULL")
        if clear_reliability:
            sets.append("reliability_score = NULL")
        conn.execute(
            f"UPDATE model_state SET {', '.join(sets)} WHERE model_key = ?",
            (model_key,),
        )
        cleared += 1
    return cleared


def _clear_stale_analysis_after_purge(before: dict, starts: dict) -> int:
    """Retention's caller: a moved/cleared start is its delete evidence."""
    changed = {
        mk for mk, (start, _archived) in starts.items()
        if before.get(mk) != start or start is None
    }
    if not changed:
        return 0
    return _repair_analysis_after_delete(
        _write_conn, changed, pruned_after=False)


def _retention_start(ce: dict, durable_start, cutoff_ts):
    """The data start after a retention purge, keeping a buffered writer's row.

    The durable read cannot see a result still buffered in the write batcher,
    so a start that only follows it would advertise "no data" for a model that
    has one. Candidates are the durable start, the cached start when the purge
    kept it, and the surviving cached history rows; the true start is their
    minimum. A cached start before the cutoff names a purged row and is not a
    candidate.
    """
    if cutoff_ts is None:
        return durable_start
    candidates = [_known_ts(durable_start)]
    cached = _known_ts(ce.get("first_ts_epoch"))
    if cached is not None and cached >= cutoff_ts:
        candidates.append(cached)
    candidates.extend(
        ts for ts in (_history_ts(r) for r in ce.get("recent_history", ()))
        if ts >= cutoff_ts
    )
    known = [ts for ts in candidates if ts is not None]
    return min(known) if known else None


def _sync_after_retention(starts, before, cutoff_epoch, archived_cutoff_epoch,
                          stamp, incomplete=frozenset(), recompute=None, *,
                          generation=None, state_less=None,
                          state_less_stamp=None):
    """Reconcile the cache after a committed retention purge.

    Two independent domains decide a repair. The purge's own evidence - a model
    whose durable start moved (``changed``) or whose cached newest slot names a
    row below the cutoff (``lost``) - says it lost rows; the history filter and
    last-run refresh always run for that model, even when a newer write staged
    after ``cache_stamp()`` (``keep_newer`` preserves the staged row). The
    start timestamp is a separate compare-and-set: only the timestamp component
    of the stamp is compared, because a result write advances ``_write_seq``
    without moving a non-NULL start; if a different owner already moved it, it
    is left alone.

    ``recompute`` is the purge transaction's ``{model_key: tuple}`` projection
    (``_recompute_model_state``) for the models that lost rows. It is applied
    only when the cache entry's writer sequence still equals the pre-purge
    stamp: a result staged after the stamp owns newer counters and must not be
    overwritten by the transaction's older snapshot.

    ``state_less`` is the purge's ``{model_key: post-purge start}`` for
    cache-only adopted models (no ``model_state`` row, so the durable loop
    above never visits them), derived from the post-commit snapshot; a first
    write that committed after the transaction is repaired through its own
    sequence CAS. ``state_less_stamp`` is also the fallback token for a
    durable model whose queue-time stamp has no known start; a queue-time
    start that is known keeps winning.

    The history filter and the deletion-epoch bump run under
    ``_cache_history_lock`` so a reload refill cannot union its pre-delete
    snapshot after the filter. The SQL/last-run/analysis half runs after the
    lock (it reads durable rows and must not stall the event-loop refill).
    Filtering only models with delete evidence also avoids dropping a survivor
    from RAM when a quarantined cold chunk prevented the durable delete.

    ``starts`` is the projection captured inside the purge transaction - the
    archive flag there is the one the DELETEs used, so it chooses the cutoff
    even when an archive sequence archived the model while this sync was
    waiting. ``before`` is the pre-purge durable start (used only for the
    change count), and the durable start is re-read after the commit because a
    result write can land in between.
    """
    if generation is not None and _generation != generation:
        log.warning(
            "Retention committed to database generation %s, but the live "
            "generation is %s; the replacement cache owns its projection",
            generation, _generation,
        )
        return 0, 0
    changed = {mk: start for mk, (start, _a) in starts.items() if before.get(mk) != start}
    durable_starts = {mk: start for mk, (start, _a) in starts.items()}
    durable_seqs: dict[str, int] = {}
    with _write_lock:
        if _write_conn is not None:
            rows = _write_conn.execute(
                "SELECT model_key, first_ts_epoch, write_seq FROM model_state"
            ).fetchall()
            durable_starts = {
                row["model_key"]: row["first_ts_epoch"] for row in rows}
            durable_seqs = {
                row["model_key"]: row["write_seq"] for row in rows}
    synced, repairs, start_repairs = _filter_cached_after_retention(
        starts, changed, durable_starts, durable_seqs, cutoff_epoch,
        archived_cutoff_epoch, stamp, incomplete, recompute, state_less,
        state_less_stamp if state_less_stamp is not None else stamp,
    )
    _apply_state_less_start_repairs(start_repairs, cutoff_epoch, generation)
    for mk, cut, info, stamp_seq, persist_analysis in repairs:
        try:
            _finish_cached_after_purge(
                mk, cut, info, keep_newer=True, expected_seq=stamp_seq,
                persist_analysis=persist_analysis, generation=generation)
        except Exception as e:
            log_error(f"Cache sync after retention purge for {mk} failed", e)
            ce = model_cache.get(mk)
            if ce is not None:
                _bump_entry_versions(ce)
    return len(changed), synced


def _apply_state_less_start_repairs(start_repairs, cutoff, generation):
    """Persist retained starts on first rows that committed in the sync gap."""
    if not start_repairs or (
            generation is not None and _generation != generation):
        return
    for mk, start, expected_seq in start_repairs:
        try:
            _repair_state_less_start_after_purge(
                mk, start, expected_seq, cutoff)
        except Exception as e:
            log_error(
                f"Cache sync after retention purge for {mk} failed to "
                "persist the retained start", e)


def _repair_state_less_start_after_purge(model_key, start, expected_seq,
                                         cutoff):
    """Persist the retained start on a state-less model's gap-inserted row.

    A cache-only adoption has no ``model_state`` row for the purge transaction
    to repair. When its first write commits between that transaction and this
    post-commit sync, its INSERT stores the pre-purge adoption start, which
    names a measurement the purge deleted. The sync owns the retained start;
    the update is guarded by the write sequence this read observed (a newer
    committed write keeps its own value) and by the cutoff (a stored start
    that already names a surviving row is never lowered).
    """
    if start is None or _write_conn is None:
        return False
    with _write_lock, _write_transaction():
        cur = _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = ? "
            "WHERE model_key = ? AND write_seq = ? "
            "AND (first_ts_epoch IS NULL "
            "OR typeof(first_ts_epoch) NOT IN ('integer', 'real') "
            "OR first_ts_epoch <= 0 OR first_ts_epoch < ?)",
            (start, model_key, expected_seq, cutoff),
        )
        return cur.rowcount > 0


def _retention_start_token(model_key, stamp, observed_stamp):
    """The start/sequence CAS token for one durable model's cache repair.

    A queue-time token with a known start stays authoritative: a write staged
    after the scheduler captured it owns that start, so the purge must not
    overwrite it. When the queue-time key is absent or has no known start (an
    empty factory entry, a model created during the wait or transaction, or a
    non-timestamp sentinel), the post-commit snapshot is the only observation
    of the adoption's start and sequence; it becomes the expectation. A later
    write that moved the cache start away from the chosen token is unowned and
    left to its own commit point.
    """
    queued = stamp.get(model_key, (None, None))
    if _known_ts(queued[0]) is not None:
        return queued
    return (observed_stamp or {}).get(model_key, (None, None))


def _filter_cached_after_retention(starts, changed, durable_starts,
                                   durable_seqs, cutoff_epoch,
                                   archived_cutoff_epoch, stamp, incomplete,
                                   recompute, state_less=None,
                                   state_less_stamp=None):
    """Filter the cache under the deletion-epoch lock; return its repairs.

    The caller re-read the durable starts (and their writer sequences) after
    the commit. This half owns the in-memory start repair, the history filter,
    the recompute-vs-staged check, and the cache-only reconciliation with
    ``state_less_stamp``; the durable/SQL finish work runs after the lock.

    Each durable model's token comes from ``_retention_start_token``: a known
    queue-time start wins; an absent/start-less one uses the post-commit
    observation, which also supplies its recompute/analysis sequence.
    """
    synced = 0
    repairs: list[tuple[str, float, tuple | None, int | None, bool]] = []
    with _cache_history_lock:
        for mk, (_start, archived) in starts.items():
            if mk not in durable_starts:
                # The row was removed between the purge and this read; the
                # registry cleanup owns the entry now.
                continue
            if mk in incomplete:
                # A quarantined chunk kept rows the purge could not remove. A
                # cutoff filter or a tolerant last-run read would drop a
                # survivor from RAM; leave this model to the startup rebuild.
                continue
            ce = model_cache.get(mk)
            if ce is None:
                continue
            cut = archived_cutoff_epoch if archived else cutoff_epoch
            lost = cut is not None and _entry_lost_newest(ce, cut)
            start_lost = mk in changed
            if not (start_lost or lost):
                # The purge deleted nothing this cache row can name (or a
                # quarantined chunk kept the row durable): leave it untouched.
                continue
            token = _retention_start_token(mk, stamp, state_less_stamp)
            owns_start_ts = ce.get("first_ts_epoch") == token[0]
            # A committed result write between the purge transaction and this
            # sync re-read has already moved the durable start; that owner's
            # value wins. A staged (buffered) write does not appear in the
            # re-read, so the purge still repairs a start the buffered row
            # inherited.
            newer_start = durable_starts[mk] != starts[mk][0]
            if owns_start_ts and not newer_start:
                ce["first_ts_epoch"] = _retention_start(
                    ce, durable_starts[mk], cut)
            synced += 1
            if cut is None:
                _bump_entry_versions(ce)
                continue
            _filter_cached_history(mk, cut, keep_newer=True)
            # An empty window with a durable start is a cold-only model: its
            # durable map still describes retained chunks, so the empty RAM
            # recompute must not overwrite it. A non-NULL cached window or a
            # NULL start (no survivors) is complete evidence.
            persist_analysis = (
                bool(ce.get("recent_history")) or durable_starts[mk] is None)
            # The transaction's recompute is valid only for the writer
            # sequence the chosen token observed. A write staged after it has
            # already advanced ``_write_seq`` and owns newer counters.
            info = (recompute or {}).get(mk)
            if info is not None and ce.get("_write_seq") != token[1]:
                info = None
            repairs.append((mk, cut, info, token[1], persist_analysis))
        # The delete advanced the deletion epoch at commit, before releasing
        # ``_write_lock``. That bump already invalidates a refill that read a
        # pre-delete snapshot, and it covers a purge that found no cached
        # entry; a second bump here would make one purge look like two.
        state_synced, state_repairs, start_repairs = (
            _filter_state_less_after_retention(
                state_less, incomplete, durable_starts, durable_seqs,
                cutoff_epoch,
                state_less_stamp if state_less_stamp is not None else stamp))
        synced += state_synced
        repairs.extend(state_repairs)
    return synced, repairs, start_repairs


def _filter_state_less_after_retention(state_less, incomplete, durable_starts,
                                       durable_seqs, cutoff_epoch, stamp):
    """Reconcile the transaction's cache-only adopted starts (lock owner).

    Called with ``_cache_history_lock`` held. ``stamp`` is the post-commit
    token for these keys (``_post_commit_cache_stamp``), taken under this lock
    with the deletion-epoch bump: an adoption that installed while the purge
    waited or while its transaction was open has only that observed
    start/sequence. A start that moved before this install belongs to a newer
    owner and is left alone; a first write staged after the snapshot keeps its
    own counters and history, and a committed one is repaired through the
    durable sequence CAS below.

    Returns its ``(synced, repairs, start_repairs)`` for the caller to merge
    and finish after the lock. A quarantined chunk keeps rows durable, so the
    cut cannot prove a RAM drop. A key that gained a row since the transaction
    is the gap-inserted first write: its INSERT names the pre-purge adoption
    start, so it is collected for the caller's sequence-CAS repair.
    """
    synced = 0
    repairs: list[tuple[str, float, tuple | None, int | None, bool]] = []
    start_repairs: list[tuple[str, float | None, int]] = []
    for mk, exact in (state_less or {}).items():
        if mk in incomplete:
            continue
        ce = model_cache.get(mk)
        if ce is None:
            continue
        stamp_start, stamp_seq = stamp.get(mk, (None, None))
        if ce.get("first_ts_epoch") != stamp_start:
            # The exact repair or a first write already moved it; that owner's
            # value is newer than the transaction's derivation.
            continue
        cut = cutoff_epoch
        if cut is None:
            continue
        durable_start = _known_ts(durable_starts.get(mk))
        durable_seq = durable_seqs.get(mk)
        if durable_start is not None and durable_start < cut:
            # The gap-inserted row's start names the pre-purge adoption
            # snapshot, not a retained row; it is not a start candidate.
            durable_start = None
        retained = exact if exact is not None else durable_start
        ce["first_ts_epoch"] = _retention_start(ce, retained, cut)
        synced += 1
        _filter_cached_history(mk, cut, keep_newer=True)
        if mk in durable_seqs and durable_start is None:
            start_repairs.append((mk, ce["first_ts_epoch"], durable_seq))
        repairs.append((
            mk, cut, None, stamp_seq, bool(ce.get("recent_history")),
        ))
    return synced, repairs, start_repairs


def delete_removed_entries(registered_model_keys: set[str], registered_provider_names: set[str]) -> dict:
    """Delete DB rows for models and providers no longer in the registry.

    A model may have rows in some tables but not others, so the stale set is
    the union across every per-model table, including the cold chunks: a
    removed model must not keep compressed history its registry entry cannot
    address. Each table contributes
    ``SELECT DISTINCT model_key`` (one indexed pass) and the difference is
    computed in Python; the SQL ``NOT IN (?, ...)`` form made the scan
    O(rows x models) under the write lock. The read and deletes share one
    transaction, so the stale set cannot change between them.

    Deletion is opt-in. ``metrics.purge_removed_models`` defaults to
    ``false``: a registry omission (a typo, a temporarily commented entry) is
    configuration drift, not a retention decision, so every per-model row is
    kept and only the provider metadata cache - a TTL cache, not a
    measurement - is pruned. With ``true`` the historical behaviour returns
    and the unregistered models' rows are deleted. Both shapes return the same
    counts; the disabled shape reports zero model/result/info deletions so the
    callers' logs stay truthful.
    """
    if _write_conn is None:
        return {"models": 0, "results": 0, "providers": 0, "model_info": 0}
    # One read: a concurrent reload must not split this call between the two
    # behaviours.
    purge_models = st.c.purge_removed_models
    with _write_lock, _write_transaction():
        observed: set[str] = set()
        for table in ("model_state", "model_info", "test_results", "cold_chunks",
                      "audit_results", "probe_results"):
            rows = _write_conn.execute(f"SELECT DISTINCT model_key FROM {table}").fetchall()
            observed.update(row["model_key"] for row in rows if row["model_key"])
        stale = observed - registered_model_keys

        model_count = 0
        result_count = 0
        info_count = 0
        if purge_models:
            for k in stale:
                _write_conn.execute("DELETE FROM model_state WHERE model_key = ?", (k,))
                r = _write_conn.execute("DELETE FROM test_results WHERE model_key = ?", (k,))
                # The decoded-chunk cache is keyed by (model, type, period), not by
                # existence in the table: a bulk removal would otherwise keep every
                # removed model's payloads resident until LRU eviction.
                coldstore.invalidate_model(cold_db.COLD_KIND, k)
                cold = _write_conn.execute(
                    "DELETE FROM cold_chunks WHERE kind = ? AND model_key = ?",
                    (cold_db.COLD_KIND, k))
                _write_conn.execute("DELETE FROM audit_results WHERE model_key = ?", (k,))
                _write_conn.execute("DELETE FROM probe_results WHERE model_key = ?", (k,))
                i = _write_conn.execute("DELETE FROM model_info WHERE model_key = ?", (k,))
                model_count += 1
                result_count += r.rowcount + cold.rowcount
                info_count += i.rowcount
        elif stale:
            st.log.info(
                "Orphan purge disabled (metrics.purge_removed_models: false): "
                "kept every row for %d unregistered model(s)",
                len(stale),
            )

        # Stale providers
        stale_providers = [row["name"] for row in
                           _write_conn.execute("SELECT name FROM providers").fetchall()
                           if row["name"] not in registered_provider_names]
        provider_count = 0
        for name in stale_providers:
            _write_conn.execute("DELETE FROM providers WHERE name = ?", (name,))
            provider_count += 1
    if model_count:
        # Every ``test_results`` row for a removed model is gone. Bump the
        # deletion epoch after the commit (there is no history projection to
        # filter - the reload pops the cache entries) so a refill that read its
        # snapshot before this delete cannot union the removed history back
        # into an entry the reload is about to drop.
        with _cache_history_lock:
            _bump_purge_generation_locked()
    if stale:
        # A removed model is no longer served; stop its scheduled exact repair
        # promptly (the task's identity/generation guard is the correctness
        # boundary, this is cleanup).
        cancel_adoption_repairs(stale)
    return {"models": model_count, "results": result_count, "providers": provider_count, "model_info": info_count}


def _replay_model_state(conn, model_key: str, tolerant: bool = False,
                        row_budget: int | None = None) -> tuple[str, str | None, float | None, int, int]:
    """Derive one model's status, source, outage start, and counters from rows.

    The exact runtime rules in ``(ts_epoch, id)`` order: retry attempts set
    degradation with the retry type as source, a later final result resolves it,
    and ``degraded_since`` is replayed so a restart cannot reinterpret an old
    successful benchmark as the outage start.

    ``tolerant`` replays only the rows a damaged chunk can still prove (the
    reconcile repair for a state-less model); the default keeps an unreadable
    chunk fatal so an exact replay never silently drops rows.

    ``row_budget`` is the optional whole-window ceiling for a caller that must
    not pay for an unbounded lifetime replay on a request path. The bridge
    raises ``ColdWindowTooLarge`` before the first decode; the adoption owner
    then installs its bounded projection and schedules the exact background
    repair instead.
    """
    status, degraded_source = "unknown", None
    degraded_since = None
    total = success = 0
    with cold_db._cold_rows(
        conn, model_key=model_key, finals_only=False, tolerant=tolerant,
        row_budget=row_budget,
    ) as source:
        cursor = conn.execute(
            f"SELECT test_type, available, degraded, retry_attempt, ts_epoch "
            f"FROM {source} WHERE model_key = ? AND {_TS_EPOCH_GUARD} "
            "ORDER BY ts_epoch ASC, id ASC",
            (model_key,),
        )
        for result in cursor:
            old_status = status
            status, degraded_source = _derive_status_from_result(
                degraded_source,
                result["test_type"],
                bool(result["available"]),
                bool(result["degraded"]),
                result["retry_attempt"],
            )
            degraded_since = _replay_degraded_since(
                degraded_since, old_status, status, _known_ts(result["ts_epoch"]),
            )
            inc_tests, inc_success = _counter_increments(
                result["retry_attempt"], bool(result["available"])
            )
            total += inc_tests
            success += inc_success
    return status, degraded_source, degraded_since, total, success


def _bounded_no_state_replay(conn, model_key: str, newest, history=None):
    """Bounded state-less projection when the lifetime replay is too large.

    The adoption path may not scan a model's entire cold history on the
    config-reload request (a legal 100k-row store costs seconds; a million rows
    much more). Status/source/outage are replayed from the recent in-memory
    window - the same runtime rules, bounded by ``MAX_WINDOW_ROWS`` - falling
    back to the newest readable row when the window is empty. ``history`` lets
    the adoption owner reuse the window it already loaded on the same pinned
    snapshot instead of decoding it a second time. ``total_tests`` is
    provisional: exact raw finals plus each cold chunk's ``row_count`` (which
    also counts any retry rows the chunk holds).

    A cold chunk does not advertise its success count, so ``total_success``
    counts raw successes only here. That is a transient undercount, never a
    silent final answer: the caller schedules ``_exact_adoption_repair`` on the
    shared worker, which streams the whole history and installs the exact
    counters and uptime. The write path still owns the durable counters.
    """
    rows = (load_recent_history_for_model(model_key, conn=conn)
            if history is None else history)
    status, degraded_source = "unknown", None
    degraded_since = None
    for row in rows:
        old_status = status
        status, degraded_source = _derive_status_from_result(
            degraded_source,
            row.get("test_type"),
            bool(row.get("available")),
            bool(row.get("degraded")),
            row.get("retry_attempt"),
        )
        degraded_since = _replay_degraded_since(
            degraded_since, old_status, status, _known_ts(row.get("ts_epoch")),
        )
    if not rows and newest is not None:
        status, degraded_source = _derive_status_from_result(
            None,
            newest.get("test_type"),
            bool(newest.get("available")),
            bool(newest.get("degraded")),
            newest.get("retry_attempt"),
        )
        degraded_since = (
            _known_ts(newest.get("ts_epoch"))
            if status in ("error", "degraded") else None)
    raw = conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN retry_attempt IS NULL THEN 1 "
        "ELSE 0 END), 0) AS total, "
        "COALESCE(SUM(CASE WHEN retry_attempt IS NULL AND available THEN 1 "
        "ELSE 0 END), 0) AS success "
        f"FROM test_results WHERE model_key = ? AND {_TS_EPOCH_GUARD}",
        (model_key,),
    ).fetchone()
    cold_rows = conn.execute(
        "SELECT COALESCE(SUM(row_count), 0) FROM cold_chunks "
        "WHERE kind = ? AND model_key = ?",
        (cold_db.COLD_KIND, model_key),
    ).fetchone()[0]
    total = int(raw["total"] or 0) + int(cold_rows or 0)
    success = int(raw["success"] or 0)
    if int(cold_rows or 0):
        log.warning(
            "Bounded state-less adoption for %s: %d cold row(s) counted for "
            "the provisional total_tests (chunk metadata includes any retry "
            "rows); cold successes are not advertised and stay unprojected "
            "until the exact background repair completes",
            single_line(model_key, MAX_MODEL_KEY_LEN), int(cold_rows),
        )
    return status, degraded_source, degraded_since, total, success


def _reconcile_read(conn, full):
    """Read phase: decide trust, replay only models whose watermark moved.

    Returns ``(persisted, result_models, replay, starts, uptimes)``. Candidates
    are O(models). A model with results but no state row is a repair case, so
    its discovery scan runs only for a full repair or the first boot after
    migration v39.

    The normal pass fully reads only keys the registry serves. A persisted key
    no registry entry owns (a removed model whose rows are retained) is decided
    from raw/chunk metadata without decoding a payload: it stays in
    ``result_models`` so the write phase does not orphan its status/watermark,
    and its persisted values are passed through unchanged. ``full=True`` still
    walks every key, including retained ones, as the operator repair.

    The newest row and the data start are union facts. Reading only
    ``test_results`` made a fully-cold model look orphaned on every boot: its
    status was reset to ``unknown`` and its ``first_ts_epoch`` cleared, so the
    dashboard advertised no data for a model whose history is all in chunks.

    One pinned snapshot (``cold_db._pinned_read``) covers the whole scan: every
    model's newest row, replay union, and data start must describe the same
    store. A retention delete or fold merge committing between a metadata
    lookup and its hydration would otherwise quarantine a live chunk or pair
    stale metadata with a merged payload for this pass.
    """
    replay: dict[str, tuple] = {}
    starts: dict[str, float] = {}
    uptimes: dict[str, float | None] = {}
    persisted: dict[str, dict] = {}
    result_models: list[str] = []
    served = {entry["id"] for entry in model_registry if entry.get("id")}
    with cold_db._pinned_read(conn):
        for row in conn.execute(
            "SELECT model_key, last_result_id, first_ts_epoch, uptime_pct FROM model_state"
        ):
            # The replay decision compares/uses these cells; a foreign TEXT
            # value must be normalized here (one owner) rather than raising
            # inside ``int(stored_id)`` or copying a poisoned start forward.
            persisted[row["model_key"]] = _normalize_state_row({
                "last_result_id": row["last_result_id"],
                "first_ts_epoch": row["first_ts_epoch"],
                "uptime_pct": row["uptime_pct"],
            })
        candidates = set(persisted)
        candidates.update(entry["id"] for entry in model_registry if entry.get("id"))
        repair_discovery = full or not any(
            state["last_result_id"] is not None for state in persisted.values()
        )
        if repair_discovery:
            candidates.update(_result_model_keys(conn))
        for model_key in candidates:
            state = persisted.get(model_key)
            if model_key in served or full:
                found = _reconcile_model_read(conn, model_key, state, full)
            elif state is not None:
                # Retained, unserved key: decide from metadata only. Decoding
                # its newest/oldest chunks costs two full decodes per model at
                # boot (~0.72 s/model at 20k rows) and the dashboard serves
                # none of it. ``full=True`` is the operator repair path.
                found = _reconcile_retained_read(conn, model_key, state)
            else:
                # An unregistered result key with no persisted projection: not
                # served and not a repair candidate in a normal boot.
                continue
            if found is None:
                continue
            replay_row, first, uptime = found
            result_models.append(model_key)
            if replay_row is not None:
                replay[model_key] = replay_row
            if first is not None:
                starts[model_key] = first
            uptimes[model_key] = uptime
    return persisted, result_models, replay, starts, uptimes


def _reconcile_retained_read(conn, model_key, state):
    """No-decode decision for a persisted key the registry does not serve.

    A removed model's rows and ``model_state`` row stay durable
    (``metrics.purge_removed_models: false``), but nothing serves them until the
    key is re-added. The normal reconcile must not decode their chunks just to
    re-derive a projection the write phase cannot change: it only needs to know
    whether any retained row still exists, so a genuinely empty row is still
    orphaned and a retained one is kept byte-for-byte. The existence probe uses
    the raw index and the chunk metadata (``cold_chunks``), never a payload.

    Returning the persisted bounds/uptime makes ``_reconcile_write_row``'s
    compare a no-op, so ``status``, ``degraded_source``, ``last_result_id``,
    ``first_ts_epoch``, and ``uptime_pct`` all survive exactly as stored. A
    re-add adopts that row through the normal startup/adoption path, and
    ``full=True`` remains the operator repair that walks every key.
    """
    raw = conn.execute(
        "SELECT 1 FROM test_results WHERE model_key = ? "
        f"AND {_TS_EPOCH_GUARD} LIMIT 1",
        (model_key,),
    ).fetchone()
    if raw is None and not cold_db.model_has_chunks(conn, model_key):
        return None
    return None, state["first_ts_epoch"], state["uptime_pct"]


def _reconcile_model_read(conn, model_key, state, full,
                          replay_row_budget=None, overflow=None,
                          bounded_history=None):
    """Newest union fact, replay decision, start, and uptime for one model.

    Returns ``None`` when neither tier retains a readable row for this model
    and there is no persisted projection (it is genuinely orphaned, or every
    row it has is quarantined and there is nothing to create). A quarantined
    chunk makes the newest row unknowable: a persisted watermark is then
    trusted - no replay, stored start kept - so one damaged payload cannot
    orphan a model or refuse the boot. A replay that hits a damaged chunk in
    its union is trusted for the same reason, while the state-less repair
    derives its row from the rows that are still readable.

    ``replay_row_budget`` bounds a state-less replay on a request path. When
    the lifetime history exceeds it, the bounded recent-window projection is
    installed instead and ``overflow`` (a caller-owned list) receives the
    reason, so the caller can schedule the exact background repair. Boot
    passes neither and keeps the exact unbounded operator path.
    """
    latest = conn.execute(
        "SELECT * FROM test_results WHERE model_key = ? "
        f"AND {_TS_EPOCH_GUARD} "
        "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
        (model_key,),
    ).fetchone()
    latest_row = _row_to_dict(latest) if latest is not None else None
    best = ((latest["ts_epoch"], latest["id"]) if latest is not None else None)
    newest_row = latest_row
    cold = cold_db._cold_last_row(conn, model_key)
    if cold is not None:
        cold_ts = _known_ts(cold.get("ts_epoch"))
        if cold_ts is not None:
            candidate = (cold_ts, cold.get("id") or 0)
            if best is None or candidate > best:
                best = candidate
                newest_row = cold
    if best is None and not cold_db.model_has_chunks(conn, model_key):
        return None
    first, complete = cold_db._data_start_epoch_state(conn, model_key)
    first = _known_ts(first)
    if not complete and state is not None:
        # The exact start was established earlier; a damaged chunk cannot
        # prove anything newer than its period, so keep the stored value. A
        # TEXT stored start is not a value: _known_ts drops it so the repair
        # can clear it instead of copying it forward.
        first = _known_ts(state["first_ts_epoch"])
    if best is None:
        if state is None:
            # No readable row and no persisted projection: there is nothing a
            # created-row repair could derive from, so the model is skipped
            # exactly like the pre-cold ``best is None`` case. The chunks stay
            # quarantined and a later boot repairs the row once readable.
            return None
        # Every retained row sits in an unreadable chunk: keep the persisted
        # projection, but refresh the bounded values as far as they are known.
        uptime, refused = _uptime_pct_state(model_key, conn=conn)
        if refused:
            uptime = state["uptime_pct"]
        return None, first, uptime
    stored_id = state["last_result_id"] if state else None
    stale = (
        full
        or state is None
        or stored_id is None
        or int(stored_id) != int(best[1])
    )
    replay_row = None
    if stale:
        try:
            replay_row = (*_replay_model_state(
                conn, model_key, row_budget=replay_row_budget), best[1])
        except cold_db.ColdWindowTooLarge:
            if state is not None or replay_row_budget is None:
                raise
            # The adoption owner asked for a bounded replay and the lifetime
            # history is larger than the budget. Install the documented
            # bounded projection instead of scanning it all on the reload
            # request; the exact background repair recomputes the counters.
            if overflow is not None:
                overflow.append("lifetime")
            replay_row = (
                *_bounded_no_state_replay(
                    conn, model_key, newest_row, history=bounded_history),
                best[1],
            )
        except coldstore.ColdStoreError:
            # The replay union hit a quarantined chunk. A persisted row keeps
            # its status, source, and outage start (the write path owns them)
            # until the period is readable; a state-less model is repaired from
            # the rows that are readable rather than refused, because the
            # created-row branch has no other shape to consume.
            if state is None:
                if replay_row_budget is not None:
                    # The tolerant replay would walk the whole lifetime too;
                    # keep the request bounded and let the exact repair stream
                    # the readable rows in the background.
                    if overflow is not None:
                        overflow.append("unreadable")
                    replay_row = (
                        *_bounded_no_state_replay(
                            conn, model_key, newest_row,
                            history=bounded_history),
                        best[1],
                    )
                else:
                    replay_row = (
                        *_replay_model_state(conn, model_key, tolerant=True),
                        best[1],
                    )
    uptime, refused = _uptime_pct_state(model_key, conn=conn)
    if refused and state is not None:
        # The bridge refused the window (a legal near-cap chunk), so the SQL
        # value is a raw-only undercount. Keep the persisted value the write
        # path owns instead of clearing it; "no rows" still returns None.
        uptime = state["uptime_pct"]
    elif refused and state is None and overflow is not None:
        # The state-less adoption serves this raw-only value only until the
        # exact background repair installs the full-window aggregate.
        overflow.append("uptime")
    return replay_row, first, uptime


def _reconcile_write_row(model_key, exists, state, replay_row, start, uptime_pct):
    """Write one model's created/reconciled/trusted row; return the outcome.

    A created row derives its status and lifetime counters from the replay. A
    missing replay means there was nothing readable to create from (or the row
    vanished between the phases), so the state stays absent instead of raising
    - never index a row that may be absent. An existing row keeps its stored
    counters; without a replay it keeps the persisted status/source/outage
    start (the write path owns them) and only refreshes the bounded values.
    """
    if not exists:
        if replay_row is None:
            log.warning(
                "No readable result row for %s; leaving its state absent",
                model_key,
            )
            return "skipped"
        status, degraded_source, degraded_since, total, success, latest_id = replay_row
        start = _known_ts(start)
        _write_conn.execute(
            "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, "
            "uptime_pct, total_tests, total_success, first_ts_epoch, last_result_id, "
            "archived, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (model_key, status, degraded_source, degraded_since, uptime_pct,
             total, success, start, latest_id, time.time()),
        )
        return "created"
    if replay_row is not None:
        status, degraded_source, degraded_since, _, _, latest_id = replay_row
        _write_conn.execute(
            "UPDATE model_state SET status = ?, degraded_source = ?, degraded_since = ?, "
            "uptime_pct = ?, first_ts_epoch = ?, last_result_id = ? WHERE model_key = ?",
            (status, degraded_source, degraded_since, uptime_pct, start,
             latest_id, model_key),
        )
        return "reconciled"
    if (state is None
            or state["uptime_pct"] != uptime_pct
            or state["first_ts_epoch"] != start):
        _write_conn.execute(
            "UPDATE model_state SET uptime_pct = ?, first_ts_epoch = ? "
            "WHERE model_key = ?",
            (uptime_pct, start, model_key),
        )
    return "trusted"


def _state_numeric_repairs(row) -> dict:
    """The columns on one stored row that violate the numeric contract."""
    normalized = _normalize_state_row(row)
    repairs: dict = {}
    for column in _STATE_NUMERIC_COLUMNS:
        if column not in normalized:
            continue
        old, new = row[column], normalized[column]
        if new is None:
            if old is not None:
                repairs[column] = None
        elif isinstance(new, float):
            # An INTEGER holding the same number is already a usable value.
            if not isinstance(old, (int, float)) or isinstance(old, bool) or old != new:
                repairs[column] = new
        elif not isinstance(old, int) or isinstance(old, bool) or old != new:
            repairs[column] = new
    return repairs


def _repair_state_numerics() -> int:
    """Normalize every ``model_state`` numeric cell at boot (caller's txn).

    The read boundary (``_normalize_state_row``) already hands the loader safe
    values, but the durable row must be repaired too: a TEXT ``write_seq`` in
    the store would keep the snapshot-ordering guard behind until the next
    write replaces it, and a counter/score cell would stay poisoned forever.
    Runs inside the reconcile transaction, before the cache is built.
    """
    if _write_conn is None:
        return 0
    rows = _write_conn.execute(
        "SELECT model_key, " + ", ".join(_STATE_NUMERIC_COLUMNS) +
        " FROM model_state"
    ).fetchall()
    repaired = 0
    for row in rows:
        repairs = _state_numeric_repairs(row)
        if not repairs:
            continue
        assignments = ", ".join(f"{column} = ?" for column in repairs)
        _write_conn.execute(
            f"UPDATE model_state SET {assignments} WHERE model_key = ?",
            (*repairs.values(), row["model_key"]),
        )
        repaired += 1
    if repaired:
        log.warning(
            "Normalized invalid numeric cell(s) on %d model_state row(s)",
            repaired,
        )
    return repaired


def _reconcile_write(persisted, result_models, replay, starts, uptimes):
    """Write phase: one transaction for orphans, replays, creates, refreshes.

    Existing rows keep stored lifetime counters; a created row derives them from the replay.
    """
    result_model_set = set(result_models)
    with _write_lock, _write_transaction():
        _repair_state_numerics()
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
        outcomes = {"created": 0, "reconciled": 0, "trusted": 0}
        for model_key in result_models:
            outcome = _reconcile_write_row(
                model_key,
                model_key in existing,
                persisted.get(model_key),
                replay.get(model_key),
                starts.get(model_key),
                uptimes.get(model_key),
            )
            if outcome in outcomes:
                outcomes[outcome] += 1
        created = outcomes["created"]
        reconciled = outcomes["reconciled"]
        trusted = outcomes["trusted"]
        # A model with no retained rows has no data start/summary either.
        cur = _write_conn.execute(
            "UPDATE model_state SET first_ts_epoch = NULL "
            "WHERE first_ts_epoch IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM test_results WHERE model_key = model_state.model_key) "
            "AND NOT EXISTS (SELECT 1 FROM cold_chunks WHERE kind = ? "
            "                AND model_key = model_state.model_key)",
            (cold_db.COLD_KIND,),
        )
        if cur.rowcount:
            log.info("Cleared first_ts_epoch for %d models with no retained rows", cur.rowcount)
    return orphaned, reconciled, created, trusted


def reconcile_model_state(full: bool = False):
    """Bring model_state status/degradation in line with actual test_results.

    A model is replayed only when its durable state may be stale: no state
    row, no ``last_result_id`` watermark, or a watermark that does not name
    the newest ``(ts_epoch, id)`` result. Trusted models keep their persisted
    status and ``degraded_since``; bounded uptime and ``first_ts_epoch`` are
    re-derived for every model from indexed reads. ``full=True`` forces the
    replay for every model (the repair path). Reads use a pooled reader and
    the write phase is one transaction, so startup never leaves a half-applied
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
    """Insert or update a provider row (through ``run_write`` from favicons)."""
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
    """The live in-memory recent_history cap (formula owned by state.history_cap)."""
    return st.history_cap(c.recent_history_seconds, c.health_interval,
                          c.benchmark_interval, c.health_enabled)


def _extract_ts(record: dict) -> float:
    """Timestamp from a record; epoch 0 is real, only ``None`` is missing."""
    ts = record.get("_ts_epoch")
    ts = record.get("ts_epoch") if ts is None else ts
    return float(time.time() if ts is None else ts)


_STAGED_HISTORY_KEY = "_staged_history"


def _staged_history_ids(entry: dict) -> set:
    """The staged-record identity set of one entry (empty when none)."""
    staged = entry.get(_STAGED_HISTORY_KEY)
    return staged if isinstance(staged, set) else frozenset()


def _is_staged_history(entry: dict, record) -> bool:
    """Whether a served record is staged (not durable yet).

    The one predicate every history window owner consults: a cutoff must never
    drop a record whose insert is still buffered, because it becomes durable a
    moment later and nothing re-appends it afterwards.
    """
    return record is not None and id(record) in _staged_history_ids(entry)


def _stage_history_record(entry: dict, record: dict) -> None:
    """Register one appended record as staged (not durable yet).

    ``id()`` is the record's identity: the projection dict stays referenced by
    ``recent_history`` until commit or compensation, so its id cannot be
    reused while staged. One set per entry is the single staged-record owner
    shared by the trim, the refill merge, the direct commit, and the batcher.
    """
    staged = entry.get(_STAGED_HISTORY_KEY)
    if not isinstance(staged, set):
        staged = set()
        entry[_STAGED_HISTORY_KEY] = staged
    staged.add(id(record))


def _unstage_history_record(entry: dict, record) -> None:
    """Clear a staged record once it committed or was removed."""
    staged = entry.get(_STAGED_HISTORY_KEY)
    if not isinstance(staged, set) or record is None:
        return
    staged.discard(id(record))
    if not staged:
        entry.pop(_STAGED_HISTORY_KEY, None)


def _drop_staged_history_record(model_key: str, record) -> None:
    """Remove a record the durable sink refused or dropped, by identity."""
    if record is None:
        return
    entry = model_cache.get(model_key)
    if entry is None:
        return
    _unstage_history_record(entry, record)
    rh = entry.get("recent_history") or []
    kept = [r for r in rh if r is not record]
    if len(kept) != len(rh):
        entry["recent_history"] = kept
        _bump_entry_versions(entry)


def _append_history(entry, record):
    """Append a staged test record to recent_history, without the trim.

    The stored dict is the shared ``_history_record`` projection (the loader's
    shape too) and is returned so a failed write can remove exactly this record
    by identity. It is registered in the entry's staged set until it becomes
    durable; ``_trim_history`` and ``merge_recent_history`` count only
    committed records toward the cap/cutoff, so a commit-point trim cannot
    evict a durable row because of a staged record that later fails. The
    projection is trimmed only after the durable commit.
    """
    cached = _history_record(record)
    entry["recent_history"].append(cached)
    _stage_history_record(entry, cached)
    _bump_entry_versions(entry)
    return cached


def _trim_history(entry) -> bool:
    """Apply the count and time caps to a committed recent_history window.

    The one cap owner, called after a direct commit and by
    ``WriteBatcher.flush()`` after the batched transaction commits - never on
    the staging path. Only committed records count toward the cap and cutoff;
    staged records are always kept. Returns True when the list changed.
    """
    rh = entry.get("recent_history")
    if not rh:
        return False
    staged_ids = _staged_history_ids(entry)
    cap = _effective_history_cap()
    committed = [r for r in rh if id(r) not in staged_ids]
    kept = committed[-cap:] if len(committed) > cap else committed
    # Trim committed records older than the configured window; a staged
    # record is never dropped by the cutoff (its durable insert may still be
    # pending with a deliberately late timestamp).
    cutoff = time.time() - c.recent_history_seconds
    kept = [r for r in kept if _history_ts(r) >= cutoff]
    keep_ids = {id(r) for r in kept}
    trimmed = [r for r in rh if id(r) in staged_ids or id(r) in keep_ids]
    if len(trimmed) == len(rh):
        return False
    entry["recent_history"] = trimmed
    _bump_entry_versions(entry)
    return True


def _commit_staged_history(entry: dict, record) -> bool:
    """Unstage one now-durable record and apply the cap/cutoff trim."""
    _unstage_history_record(entry, record)
    return _trim_history(entry)


def _history_identity(record: dict) -> tuple:
    """Duplicate key for one projected recent-history record.

    ``recent_history`` carries no row id (``_RECENT_HISTORY_COLS`` is the
    projection), so two copies of the same durable row are exactly equal on
    every projected field. Taking the fields in column order gives a stable,
    hashable key without inventing an identity column the cache does not have.
    """
    return tuple(record.get(key) for key in _RECENT_HISTORY_COLS)


def merge_recent_history(entry, records):
    """Union the startup loader's durable window into a live recent-history list.

    The one owner of the hot-reload refill: a raised ``recent_history`` (or cap)
    trims the live list but cannot recover a period that was folded under the
    old raw window, so ``config._persist_reload_analysis`` re-reads the startup
    projection and merges it here. Both sides pass through ``_history_record``,
    so the duplicate identity is the projected record itself
    (``_history_identity``); a row already live is not appended twice.

    The union is sorted oldest-first and bounded by the same live cap and
    cutoff as ``_trim_history``, but only committed records count toward the
    cap/cutoff: a record staged by the write path is always kept, so a refill
    cannot evict it (or a durable row because of it) before its commit.
    """
    merged = list(entry.get("recent_history") or [])
    seen = {_history_identity(record) for record in merged}
    for record in records:
        identity = _history_identity(record)
        if identity not in seen:
            seen.add(identity)
            merged.append(record)
    merged.sort(key=_history_ts)
    staged_ids = _staged_history_ids(entry)
    committed = [r for r in merged if id(r) not in staged_ids]
    cap = _effective_history_cap()
    kept = committed[-cap:] if len(committed) > cap else committed
    cutoff = time.time() - c.recent_history_seconds
    kept = [r for r in kept if _history_ts(r) >= cutoff]
    keep_ids = {id(r) for r in kept}
    entry["recent_history"] = [
        r for r in merged if id(r) in staged_ids or id(r) in keep_ids
    ]
    _bump_entry_versions(entry)


def _derive_status_from_result(
    old_degraded_source: str | None,
    test_type: str,
    available: bool,
    degraded: bool,
    retry_attempt: int | None = None,
) -> tuple[str, str | None]:
    """Derive (new_status, degraded_source) from a test result.

    Health checks cannot clear benchmark-owned degradation. Retry records
    always set degraded, except a health retry preserves an existing
    benchmark-owned source so a later health success cannot clear it.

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
        note_projection_drop("ts_epoch", value, "a finite epoch")
        return None
    if not math.isfinite(ts) or ts >= TS_EPOCH_MAX:
        note_projection_drop("ts_epoch", value, "a finite epoch")
        return None
    return ts if ts > 0 else None


def _persisted_state_row(conn, model_key: str) -> dict | None:
    """Read and normalize one state row on a caller-owned connection."""
    row = conn.execute(
        "SELECT write_seq, status, degraded_source, degraded_since, "
        "total_tests, total_success, first_ts_epoch, uptime_pct, "
        "reliability_score, trends_json FROM model_state WHERE model_key = ?",
        (model_key,),
    ).fetchone()
    if not row:
        return None
    # The same numeric contract as the bulk loader: a foreign TEXT cell must
    # not escape this boundary (adoption's int()/max() and the first write's
    # counter arithmetic both consume these values).
    return _normalize_state_row(row)


def get_persisted_state(model_key: str) -> dict | None:
    """Read one model's durable state projection (None when no row exists).

    These are exactly the fields ``_build_state_kwargs`` stamps, so a cache
    entry that was recreated mid-process can adopt the row's view before it
    writes. One indexed primary-key lookup.
    """
    if _write_conn is None:
        return None
    with _ReadConn() as conn:
        return _persisted_state_row(conn, model_key)


def _adoption_pair_slots(conn, model_key: str, test_type: str) -> tuple:
    """One test type's any-slot and success-slot boot winners.

    The two slots describe the same candidate chunk; ``_cold_last_pair``
    decodes it once and keeps only the two winning rows, so adoption no longer
    decodes a legal 20k chunk twice and never inserts a decoded list into the
    shared cache.
    """
    def raw(condition: str, params: tuple):
        where = f"AND {condition}" if condition else ""
        row = conn.execute(
            f"SELECT * FROM test_results WHERE model_key = ? {where} "
            f"AND {_TS_EPOCH_GUARD} "
            "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
            (model_key, *params),
        ).fetchone()
        best = _row_to_dict(row) if row is not None else None
        best_ts = _known_ts(best.get("ts_epoch")) if best else None
        return (best if best_ts is not None else None), best_ts

    any_row, any_ts = raw("test_type = ?", (test_type,))
    success_row, success_ts = raw(_SUCCESS_FINAL_FILTER, (test_type,))
    cold_any, cold_success = cold_db._cold_last_pair(
        conn, model_key, test_type,
        floor_any=any_ts, floor_success=success_ts,
    )

    def pick(cold, best):
        if cold is None:
            return best
        cold_ts = _known_ts(cold.get("ts_epoch"))
        if cold_ts is None:
            return best
        candidate = (cold_ts, cold.get("id") or 0)
        current = ((_known_ts(best.get("ts_epoch")), best.get("id") or 0)
                   if best is not None else None)
        if current is None or candidate > current:
            return _row_to_dict(cold)
        return best

    return pick(cold_any, any_row), pick(cold_success, success_row)


def _newest_result(*rows):
    """The newest of the per-type any-slot winners (the boot ``last_results``).

    Boot takes the newest row across every test type; each type's any slot is
    already the newest raw-or-cold row for that type, so the maximum of those
    slots is the same row without a second fleet/cold scan.
    """
    best = None
    for row in rows:
        if row is None:
            continue
        ts = _known_ts(row.get("ts_epoch"))
        if ts is None:
            continue
        candidate = (ts, row.get("id") or 0)
        if best is None or candidate > best[0]:
            best = (candidate, row)
    return best[1] if best else None


def _adoption_last_slots(conn, model_key: str) -> dict:
    """The boot winner projections for one key on a caller's snapshot.

    Every candidate is keyed: each test type's cold pair shares one streamed
    decode, the audit/probe getters pass ``model_keys`` so a hot add never runs
    the unfiltered fleet scan, and ``last`` (the raw/cold newest row the boot
    ``_pending_retry`` memo is derived from) is the max of the two any slots.
    """
    from backend import db_probe

    benchmark, success_benchmark = _adoption_pair_slots(
        conn, model_key, 'benchmark')
    health, success_health = _adoption_pair_slots(conn, model_key, 'health')
    return {
        "benchmark": benchmark,
        "success_benchmark": success_benchmark,
        "health": health,
        "success_health": success_health,
        "last": _newest_result(benchmark, health),
        "audit": db_probe.get_latest_audit_results(
            model_keys={model_key}, conn=conn).get(model_key),
        "probe": db_probe.get_latest_probe_results(
            model_keys={model_key}, conn=conn).get(model_key),
    }


def _read_adoption_snapshot(model_key: str):
    """Durable state row, recent-history window, and last-result slots.

    One read on the shared single-model worker under the heavy-chunk owner: the
    state row owns counters, status, outage start, and the write sequence; the
    history window is what makes the first post-adoption ``calc_uptime_pct()``
    fast path agree with the SQL window; and the last-result projections are
    what a boot would show for the last test/health/success/audit/probe slots
    (plus the raw newest row the pending-retry memo derives from). ``persisted``
    is ``None`` when the model has no state row, but the history window, slots,
    and the boot reconcile's bounded one-model projection are still returned so
    a hot-added model with retained rows shows them before its first write.

    All projections read one pinned snapshot. Two autocommit reads could pair
    a pre-delete state row with a post-delete history window when a purge
    commits between them; the adoption's deletion-epoch check would then have
    nothing to compare against.

    The chunk winner projections stream (``_cold_last_pair``/``_cold_last_row``)
    and retain only the winning rows: a point decode must not fill or flush the
    shared decoded cache. The no-state lifetime replay is bounded by the uptime
    row budget; a larger history installs the documented bounded projection and
    sets ``repair_needed`` so the caller schedules the exact streaming repair
    instead of leaving the undercount in place.
    """
    if _write_conn is None:
        return None, None
    with cold_db.heavy_chunk_operation(), _ReadConn() as conn, \
            cold_db._pinned_read(conn):
        persisted = _persisted_state_row(conn, model_key)
        slots = _adoption_last_slots(conn, model_key)
        history = load_recent_history_for_model(model_key, conn=conn)
        snapshot = {
            "history": history,
            "slots": slots,
            "no_state": None,
            "repair_needed": False,
        }
        if persisted is None:
            # The boot reconcile's one-model decision: the all-time data start
            # and the replayed status/counters, not history[0]/newest-row
            # guesses. A destroyed model keeps its history window if the
            # replay cannot read anything. The lifetime replay is bounded here
            # because this runs on the config-reload request.
            overflow: list[str] = []
            replay = _reconcile_model_read(
                conn, model_key, None, False,
                replay_row_budget=_cold_uptime_row_budget(c.uptime_window),
                overflow=overflow,
                bounded_history=history,
            )
            if replay is not None:
                snapshot["no_state"] = (replay[0], replay[1], replay[2])
            snapshot["repair_needed"] = bool(overflow)
            if overflow:
                log.warning(
                    "State-less adoption for %s served a bounded projection "
                    "(%s); the exact counter/uptime repair is scheduled",
                    single_line(model_key, MAX_MODEL_KEY_LEN),
                    ",".join(sorted(set(overflow))),
                )
        return persisted, snapshot


def _install_adoption_slots(entry: dict, slots: dict) -> None:
    """Install the boot's last benchmark/health/success/audit/probe slots."""
    benchmark = slots.get("benchmark")
    health = slots.get("health")
    success_benchmark = slots.get("success_benchmark")
    success_health = slots.get("success_health")
    audit = slots.get("audit")
    probe = slots.get("probe")
    entry["last_test"] = benchmark
    entry["last_benchmark_epoch"] = (
        _known_ts(benchmark.get("ts_epoch")) if benchmark else None)
    entry["last_success_test"] = success_benchmark
    entry["last_success_epoch"] = (
        _known_ts(success_benchmark.get("ts_epoch"))
        if success_benchmark else None)
    entry["last_health_epoch"] = (
        _known_ts(health.get("ts_epoch")) if health else None)
    health_ok = bool(health and health.get("available")
                     and health.get("success"))
    entry["last_health_success"] = health_ok if health else None
    entry["last_health_error"] = (
        health.get("error") if health and not health_ok else None)
    entry["last_health_ttft_ms"] = health.get("ttft_ms") if health else None
    entry["last_health_request_id"] = (
        health.get("request_id") if health else None)
    entry["last_health_success_epoch"] = (
        _known_ts(success_health.get("ts_epoch"))
        if success_health else None)
    # The boot projection's audit/probe slots are part of the same durable
    # winner set; a re-created entry must not serve no last audit/probe (and
    # make the scheduler treat both as immediately due) until the first run.
    entry["last_audit_epoch"] = (
        _known_ts(audit.get("ts_epoch")) if audit else None)
    entry["last_audit_result"] = audit
    probe_ts = _known_ts(probe.get("ts_epoch")) if probe else None
    if probe_ts is not None:
        from backend.scheduler import probe_epoch_for_attempt
        entry["last_probe_epoch"] = probe_epoch_for_attempt(
            probe_ts, probe.get("success") is not False)
    else:
        entry["last_probe_epoch"] = None
    entry["last_probe_result"] = probe
    # The interrupted-retry resume memo is derived by the one startup/rebuild
    # owner; a hot add must adopt it from the same raw newest row.
    memo = _pending_retry_memo(slots.get("last"))
    if memo is not None:
        entry["_pending_retry"] = memo
    else:
        entry.pop("_pending_retry", None)


def _install_no_state_projection(entry: dict, replay) -> None:
    """Install the boot replay's state-less status/counters/start/uptime."""
    entry["_write_seq"] = 0
    if replay is None:
        return
    if len(replay) == 3:
        replay_row, start, uptime = replay
    else:  # a caller with the old two-part projection
        replay_row, start = replay
        uptime = None
    entry["first_ts_epoch"] = _known_ts(start)
    # Preserve the reconcile's uptime aggregate instead of discarding work
    # already paid for; the first write recomputes it from the same window.
    entry["uptime_pct"] = uptime
    if replay_row is None:
        return
    (entry["status"], entry["degraded_source"], entry["degraded_since"],
     entry["total_tests"], entry["total_success"], _) = replay_row


def _apply_adoption_snapshot(entry: dict, persisted: dict | None,
                             snapshot) -> None:
    """Install one validated durable snapshot into a re-created cache entry.

    One owner for every durable slot a boot would project: state/counters and
    the last benchmark/health/success rows, not only history and status. A
    re-created entry must not serve "last test: —" or plan a chart from
    ``now - 86400`` while a restart shows the retained result.
    """
    if isinstance(snapshot, dict):
        history = snapshot.get("history") or []
        slots = snapshot.get("slots") or {}
        no_state = snapshot.get("no_state")
    else:  # a bare history list from a caller/test that owns one projection
        history, slots, no_state = snapshot or [], {}, None
    _install_adoption_slots(entry, slots)
    if not persisted:
        _install_no_state_projection(entry, no_state)
        # A model with retained rows but no state row (the row was cleared, or
        # the model was hot-added between the result write and its boot
        # repair) still gets the window the same model would show after a
        # restart; the first write recomputes uptime from it.
        entry["recent_history"] = history
        entry["_scores_version"] = len(history)
        _publish_state_projection(entry)
        return
    entry["_write_seq"] = persisted.get("write_seq") or 0
    # Counters are lifetime values owned by the write path: a row can only be
    # ahead of an entry that has not written since it was created, and the
    # recorded totals must never shrink. ``_bounded_int`` keeps the same
    # numeric contract here that the loader applied to the row.
    entry["total_tests"] = max(
        _bounded_int(entry.get("total_tests"), "total_tests"),
        persisted.get("total_tests") or 0,
    )
    entry["total_success"] = max(
        _bounded_int(entry.get("total_success"), "total_success"),
        persisted.get("total_success") or 0,
    )
    entry["status"] = persisted.get("status") or entry.get("status") or "unknown"
    entry["degraded_source"] = persisted.get("degraded_source")
    entry["degraded_since"] = persisted.get("degraded_since")
    entry["uptime_pct"] = persisted.get("uptime_pct")
    start = _known_ts(persisted.get("first_ts_epoch"))
    if start is not None:
        entry["first_ts_epoch"] = start
    # The result writer assigns the analysis columns directly (S2-R31-1), so a
    # re-created entry must start from the durable decision, not from the
    # factory's empty map: the first health retry does not recompute it.
    entry["trends"] = _trends_from_json(persisted.get("trends_json"))
    entry["reliability_score"] = _finite_float(
        persisted.get("reliability_score"), "reliability_score")
    # Replace, not merge: an unprojected entry cannot own a buffered row (the
    # first write stamps ``_write_seq`` before its durable await), so the
    # durable window is the complete truth for this entry.
    entry["recent_history"] = history or []
    entry["_scores_version"] = len(entry["recent_history"])
    # Publish the adopted projection: a commit point that snapshots this model
    # on the write executor must not pair the new sequence with a half-applied
    # status/counter set.
    _publish_state_projection(entry)


async def _seed_entry_from_db(model_key: str, entry: dict,
                              expected_generation: int | None = None) -> bool:
    """Adopt the durable state row before a cache entry's first write.

    The presence of ``_write_seq`` is the projection marker. An entry created
    later (cache cleanup, registry reload, test fixture) has no marker, so it
    reads the row before writing: adopting only the sequence would stamp the
    row with the recreated entry's lifetime counters (0 + 1), status
    ("unknown"), and lost outage start. The same read adopts the recent-history
    window and the four last-result slots through the startup loaders; without
    it a removed-then-re-added model (kept by
    ``metrics.purge_removed_models: false``) recomputed uptime from the single
    new row, persisted 100% over the SQL window's real rate, and served "last
    test: —" until its next scheduled run.

    ``expected_generation`` is the generation captured at the top of the
    caller's async sequence. A re-entrant ``init``/``close`` during the read
    means the snapshot describes the old file: return False before mutating
    the entry, so B's cache never carries A's counters or history.

    The read is a deletion-epoch compare-and-set, like the reload refill. The
    epoch is captured before the pinned read and re-checked under
    ``_cache_history_lock`` before any field is touched, so a purge committed
    during the read cannot be resurrected: retry once from a fresh read, then
    refuse. The marker is re-checked after the await too, because a concurrent
    first writer for the same hot-added model may have staged while this read
    was in flight.

    Returns False when the read cannot be established after one retry; the
    caller then fails the write before staging. An absent state row adopts
    sequence 0, the retained history window, and the boot reconcile's replayed
    status/counters/start (empty when no rows remain). When that replay was
    bounded, the exact counter/uptime repair is scheduled on the shared worker
    instead of leaving the bounded undercount in place.
    """
    if "_write_seq" in entry:
        return True
    for attempt in range(2):
        epoch = history_purge_generation()
        try:
            # The read runs on the one shared single-model worker (the same
            # pool as charts/pages) under the heavy-chunk owner, not on the
            # loop's default executor: the default thread's allocator arena
            # would persist beside the chart and stack an unpriced term.
            from backend import routes
            loop = asyncio.get_running_loop()
            persisted, snapshot = await loop.run_in_executor(
                routes._model_read_executor(),
                _read_adoption_snapshot, model_key,
            )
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
            continue
        if expected_generation is not None and _generation != expected_generation:
            return False
        # A concurrent first writer passed the pre-read marker check and
        # staged while this read was in flight. Its sequence/counters/history
        # are newer than this snapshot; leave them and let its write proceed.
        if "_write_seq" in entry:
            return True
        repair = False
        with _cache_history_lock:
            if history_purge_generation() != epoch:
                # A purge filtered the cache and advanced the deletion epoch
                # after this snapshot was read. Applying it would resurrect
                # deleted rows; retry from a fresh read.
                continue
            _apply_adoption_snapshot(entry, persisted, snapshot)
            if isinstance(snapshot, dict) and snapshot.get("repair_needed"):
                repair = True
                entry["_adoption_repair_pending"] = True
                entry.pop("_adoption_repair_failed", None)
        if repair:
            _schedule_adoption_repair(model_key, entry)
        return True
    log_error(
        f"_seed_entry_from_db: deletion epoch kept moving for {model_key}; "
        "adoption write refused",
        False,
    )
    return False


# ── Bounded state-less adoption: exact background repair ───────────────────
#
# The config-reload request must not replay a model's whole cold history (see
# ``_bounded_no_state_replay``). Its counters are then exact for raw rows and
# provisional for folded rows. This owner streams the exact lifetime counters
# and rolling uptime on the shared model-read worker, without retaining the
# history: one chunk is decoded at a time and accumulated into scalars.
#
# One repair task per model (coalesced), cancelled on removal/re-init and
# generation/purge guarded so a retired snapshot is never installed. A failed
# or unreadable repair is logged and marked on the entry, never reported as an
# empty success.
_ADOPTION_REPAIR_ATTEMPTS = 2
_ADOPTION_REPAIR_RETRY_SECS = 1.0
# A result write stages its sequence before the repair can run, then commits a
# few milliseconds later. The repair waits in short passes for the cache and
# durable sequences to agree; a write slower than this keeps the pending flag
# set instead of installing a projection the rollup cannot prove.
_ADOPTION_REPAIR_SETTLE_ATTEMPTS = 200
_ADOPTION_REPAIR_SETTLE_SECS = 0.01
_adoption_repairs: dict[str, asyncio.Task] = {}
_adoption_repair_entries: dict[str, dict] = {}


def _chunks_are_chronological(conn, model_key: str) -> bool:
    """Whether a sequential oldest-first chunk stream is globally ordered.

    ``_stream_model_rollup`` merges one chunk at a time with the raw cursor.
    That is exact when chunk periods are disjoint and every row is proven to
    sit inside its period. An advisory (accepted out-of-period) bound breaks
    the proof, so the caller takes the bridge fallback whose SQL owns the
    order.
    """
    chunks = coldstore.overlapping_chunks(
        conn, cold_db.COLD_KIND, model_key=model_key, finals_only=False,
        oldest_first=True,
    )
    previous_end = None
    for chunk in chunks:
        for field in ("min_ts", "max_ts"):
            if coldstore.chunk_bound_state(chunk, field) == coldstore.BOUND_UNKNOWN:
                return False
        start = chunk["period_start"]
        end = start + chunk["period_seconds"]
        if previous_end is not None and start < previous_end:
            return False
        previous_end = end if previous_end is None else max(previous_end, end)
    return True


def _stream_model_rollup(conn, model_key: str) -> dict:
    """Exact counters, status, and rolling uptime without retaining rows.

    Raw rows and cold chunks are merged in ``(ts_epoch, id)`` order, one chunk
    decoded at a time; only scalar accumulators live across the scan. A chunk
    that cannot be decoded is quarantined and marks the rollup incomplete, so
    the caller keeps the bounded projection instead of installing a silent
    undercount. A payload whose rows are not in ``(ts_epoch, id)`` order is
    reported as ``ordered=False`` so the caller replays it through the bridge,
    whose SQL owns the global order.
    """
    cutoff = time.time() - c.uptime_window
    status, degraded_source, degraded_since = "unknown", None, None
    total = success = 0
    uptime_total = uptime_ok = 0
    first_ts = None
    complete = True

    def apply(row) -> None:
        nonlocal status, degraded_source, degraded_since, total, success
        nonlocal uptime_total, uptime_ok, first_ts
        ts = _known_ts(row.get("ts_epoch"))
        if ts is None:
            return
        if first_ts is None or ts < first_ts:
            first_ts = ts
        old_status = status
        status, degraded_source = _derive_status_from_result(
            degraded_source,
            row.get("test_type"),
            bool(row.get("available")),
            bool(row.get("degraded")),
            row.get("retry_attempt"),
        )
        degraded_since = _replay_degraded_since(
            degraded_since, old_status, status, ts)
        if row.get("retry_attempt") is None:
            total += 1
            if row.get("available"):
                success += 1
            if ts > cutoff:
                uptime_total += 1
                if row.get("available"):
                    uptime_ok += 1

    columns = cold_db.cold_columns(conn)
    chunks = coldstore.overlapping_chunks(
        conn, cold_db.COLD_KIND, model_key=model_key, finals_only=False,
        oldest_first=True,
    )
    raw_cursor = conn.execute(
        "SELECT test_type, available, degraded, retry_attempt, ts_epoch, id "
        f"FROM test_results WHERE model_key = ? AND {_TS_EPOCH_GUARD} "
        "ORDER BY ts_epoch ASC, id ASC",
        (model_key,),
    )

    def next_raw():
        row = raw_cursor.fetchone()
        return dict(row) if row is not None else None

    def raw_key(row):
        return (_known_ts(row["ts_epoch"]) or 0.0, row["id"] or 0)

    def cold_key(row):
        return (_known_ts(row.get("ts_epoch")) or 0.0, row.get("id") or 0)

    raw_row = next_raw()
    ordered = True
    last_cold = None
    for chunk in chunks:
        try:
            for row in cold_db._iter_decoded_chunk(conn, chunk, columns):
                chunk_key = cold_key(row)
                # This streaming merge assumes the payload itself is ordered.
                # A rewrite, import, or corrupted chunk that carries rows out
                # of order is replayed by the bridge fallback instead, whose
                # SQL owns the global order.
                if last_cold is not None and chunk_key < last_cold:
                    ordered = False
                last_cold = chunk_key
                while raw_row is not None and raw_key(raw_row) < chunk_key:
                    apply(raw_row)
                    raw_row = next_raw()
                apply(row)
        except Exception as exc:
            cold_db._quarantine_chunk(chunk, exc)
            complete = False
            break
    if complete:
        while raw_row is not None:
            apply(raw_row)
            raw_row = next_raw()
    uptime_pct = (
        round(uptime_ok * 100.0 / uptime_total, 1)
        if uptime_total else None)
    return {
        "status": status,
        "degraded_source": degraded_source,
        "degraded_since": degraded_since,
        "total_tests": total,
        "total_success": success,
        "uptime_pct": uptime_pct,
        "first_ts_epoch": first_ts,
        "complete": complete,
        "ordered": ordered,
    }


def _bridge_model_rollup(conn, model_key: str) -> dict:
    """Bridge-based exact fallback for an advisory-bound history.

    The bridge materialises the union in ``temp.cold_rows`` (one chunk decoded
    at a time), but its SQL owns the global order, so an accepted
    out-of-period merge cannot be replayed out of order.
    """
    status, degraded_source, degraded_since, total, success = \
        _replay_model_state(conn, model_key)
    cutoff = time.time() - c.uptime_window
    with cold_db._cold_rows(
            conn, model_key=model_key, since=cutoff,
            finals_only=False) as sql_source:
        row = conn.execute(
            "SELECT SUM(available) AS ok, COUNT(*) AS n "
            f"FROM {sql_source} WHERE model_key = ? AND ts_epoch > ? "
            f"AND retry_attempt IS NULL AND {_TS_EPOCH_GUARD}",
            (model_key, cutoff),
        ).fetchone()
    uptime_pct = (
        round(row["ok"] * 100.0 / row["n"], 1)
        if row and row["n"] else None)
    return {
        "status": status,
        "degraded_source": degraded_source,
        "degraded_since": degraded_since,
        "total_tests": total,
        "total_success": success,
        "uptime_pct": uptime_pct,
        "first_ts_epoch": None,
        "complete": True,
    }


def _durable_write_seq_in(conn, model_key: str) -> int:
    """The durable writer sequence inside an open read snapshot."""
    row = conn.execute(
        "SELECT write_seq FROM model_state WHERE model_key = ?",
        (model_key,),
    ).fetchone()
    return 0 if row is None else _bounded_int(row["write_seq"], "write_seq")


def _durable_write_seq(model_key: str) -> int | None:
    """One cheap durable sequence read for the repair's settle loop.

    ``None`` means the store is closed and the caller must stop. An absent row
    reads as sequence 0: a state-less adoption starts there and a first write
    creates the row with sequence 1.
    """
    if _write_conn is None:
        return None
    with _ReadConn() as conn:
        return _durable_write_seq_in(conn, model_key)


def _exact_adoption_repair(model_key: str) -> dict | None:
    """Run one exact streaming repair on the shared model-read worker.

    The durable ``model_state.write_seq`` is read in the same pinned snapshot
    as the rows. A repair may install the rollup only when the cache's staged
    sequence equals that durable value: a write that staged but has not
    committed (or has failed and rolled back) makes the two disagree, and the
    rollup read here may not contain that row.
    """
    if _write_conn is None:
        return None
    with cold_db.heavy_chunk_operation(), _ReadConn() as conn, \
            cold_db._pinned_read(conn):
        if _chunks_are_chronological(conn, model_key):
            rollup = _stream_model_rollup(conn, model_key)
            if not rollup.get("ordered", True):
                rollup = _bridge_model_rollup(conn, model_key)
        else:
            rollup = _bridge_model_rollup(conn, model_key)
        rollup["durable_seq"] = _durable_write_seq_in(conn, model_key)
        return rollup


def _mark_adoption_repair_failed(model_key: str, entry: dict, exc,
                                 *, reason: str = "error") -> None:
    current = model_cache.get(model_key)
    if current is None or current is entry:
        entry["_adoption_repair_pending"] = False
        entry["_adoption_repair_failed"] = {
            "reason": reason,
            "error": (type(exc).__name__ if isinstance(exc, BaseException)
                      else str(exc)),
            "at": time.time(),
        }
    log_error(
        f"adoption repair for {model_key} failed ({reason}); the bounded "
        "projection stays until a later retry",
        exc if isinstance(exc, BaseException) else False,
    )


def _adoption_repair_unsettled(model_key: str, entry: dict, passes: int) -> None:
    """Leave the bounded projection pending after a write did not settle.

    The counters may not be installed: the rollup cannot prove a write that
    may still commit. The pending flag stays set so the write's own settle
    point re-arms the repair, and the entry carries a visible "write in
    flight" reason so the provisional projection is never read as exact.
    """
    current = model_cache.get(model_key)
    if current is None or current is entry:
        entry["_adoption_repair_pending"] = True
        entry["_adoption_repair_failed"] = {
            "reason": "write in flight",
            "error": f"waited {passes} settle pass(es) for an in-flight write",
            "at": time.time(),
        }
        _publish_state_projection(entry)
    log_error(
        f"adoption repair for {model_key} waited {passes} pass(es) for an "
        "in-flight write; the bounded projection stays pending until the "
        "write settles",
        False,
    )


def _maybe_resume_adoption_repair(model_key: str, entry: dict) -> None:
    """Re-arm an exact repair that a write's settle interrupted.

    The repair only installs when the cache and durable sequences agree. A
    write that outlived the repair's settle budget leaves the pending flag
    set; the write's own settle point calls this to start a fresh pass, so the
    overcount is not persisted forever. Coalesces onto a live task.
    """
    if not entry.get("_adoption_repair_pending"):
        return
    task = _adoption_repairs.get(model_key)
    if task is not None and not task.done():
        return
    _schedule_adoption_repair(model_key, entry)


async def _adoption_repair_task(model_key: str, entry: dict, generation: int,
                                seq_at_start, start_at_start) -> None:
    """Coalesced exact repair: one task per model, generation purged.

    Ownership is decided against the durable ``model_state.write_seq`` read in
    the rollup's snapshot, not against the scheduling-time ``seq_at_start``.
    A result write stages its sequence synchronously before this task can run,
    so the scheduling view can never distinguish an in-flight write from a
    committed newer one. When the cache sequence equals the durable one, the
    streamed rollup is the exact lifetime projection and replaces the bounded
    provisional counters, which counted every folded row including retries
    (A-FC-S1-1). When they disagree, a write is staged or in flight: the task
    waits for it to settle and re-reads, so a commit is included and a
    rollback leaves the entry exact. ``_adoption_repair_pending`` stays set
    until a pass actually installs, so a slow write leaves a visible pending
    repair instead of a silently cleared one. The exact start is installed
    only while the entry still carries the scheduling-time ``start_at_start``;
    a purge sync or committed write that moved it wins.
    """
    loop = asyncio.get_running_loop()
    from backend import routes

    attempt = 0
    settle = 0
    while True:
        purge_epoch = history_purge_generation()
        try:
            rollup = await loop.run_in_executor(
                routes._model_read_executor(),
                _exact_adoption_repair, model_key,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _generation != generation:
                return
            attempt += 1
            if attempt >= _ADOPTION_REPAIR_ATTEMPTS:
                _mark_adoption_repair_failed(model_key, entry, exc)
                return
            await asyncio.sleep(_ADOPTION_REPAIR_RETRY_SECS)
            continue
        if _generation != generation:
            return
        moved = False
        unsettled = False
        with _cache_history_lock:
            if _generation != generation:
                return
            if history_purge_generation() != purge_epoch:
                # The durable rows moved after the snapshot: re-read.
                moved = True
            elif model_cache.get(model_key) is not entry:
                # Removed or replaced (a re-init/rebuild owns the new view).
                return
            elif rollup is None:
                _mark_adoption_repair_failed(
                    model_key, entry, "database closed", reason="closed")
                return
            elif not rollup.get("complete", True):
                _mark_adoption_repair_failed(
                    model_key, entry, "unreadable chunk", reason="incomplete")
                return
            elif entry.get("_write_seq") == int(
                    rollup.get("durable_seq") or 0):
                # The cache is the durable projection: the rollup's counters
                # are exact, including any row a racing write committed. A
                # write that committed after scheduling still owns
                # status/uptime/outage, so only the counters are replaced.
                committed_newer = entry.get("_write_seq") != seq_at_start
                entry["total_tests"] = _bounded_int(
                    int(rollup["total_tests"]), "total_tests")
                entry["total_success"] = _bounded_int(
                    int(rollup["total_success"]), "total_success")
                if not committed_newer:
                    if rollup["status"] != "unknown":
                        entry["status"] = rollup["status"]
                        entry["degraded_source"] = rollup["degraded_source"]
                    entry["degraded_since"] = rollup["degraded_since"]
                    entry["uptime_pct"] = rollup["uptime_pct"]
                    start = _known_ts(rollup.get("first_ts_epoch"))
                    if start is not None and entry.get("first_ts_epoch") == start_at_start:
                        entry["first_ts_epoch"] = start
                entry["_adoption_repair_pending"] = False
                entry.pop("_adoption_repair_failed", None)
                _publish_state_projection(entry)
                return
            else:
                # A result write has staged (or a newer one committed after
                # the snapshot). Do not touch either counter: the rollup may
                # not contain the in-flight row. Wait for the settle, then
                # re-read so a committed row is included and a rolled-back one
                # leaves the exact projection.
                settle += 1
                if settle >= _ADOPTION_REPAIR_SETTLE_ATTEMPTS:
                    _adoption_repair_unsettled(model_key, entry, settle)
                    return
                unsettled = True
        if moved:
            attempt += 1
            if attempt >= _ADOPTION_REPAIR_ATTEMPTS:
                # The epoch moved every attempt; keep the bounded projection.
                _mark_adoption_repair_failed(
                    model_key, entry, "history purge moved during repair",
                    reason="purge")
                return
            await asyncio.sleep(_ADOPTION_REPAIR_RETRY_SECS)
            continue
        if unsettled:
            while True:
                await asyncio.sleep(_ADOPTION_REPAIR_SETTLE_SECS)
                if _generation != generation:
                    return
                try:
                    current = await loop.run_in_executor(
                        routes._model_read_executor(),
                        _durable_write_seq, model_key,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _mark_adoption_repair_failed(model_key, entry, exc)
                    return
                if _generation != generation:
                    return
                if current is None:
                    _mark_adoption_repair_failed(
                        model_key, entry, "database closed", reason="closed")
                    return
                with _cache_history_lock:
                    if model_cache.get(model_key) is not entry:
                        return
                    if entry.get("_write_seq") == current:
                        break
                settle += 1
                if settle >= _ADOPTION_REPAIR_SETTLE_ATTEMPTS:
                    _adoption_repair_unsettled(model_key, entry, settle)
                    return
            # The cache and durable sequences agree: re-read the rollup now
            # that a committed row is visible (or a rolled-back one is gone).
            continue


def _forget_adoption_repair(model_key: str, task: asyncio.Task) -> None:
    if _adoption_repairs.get(model_key) is task:
        _adoption_repairs.pop(model_key, None)
        _adoption_repair_entries.pop(model_key, None)


def _schedule_adoption_repair(model_key: str, entry: dict) -> bool:
    """Start (or coalesce onto) the exact repair for one adopted model."""
    # Captured in the same synchronous step that installed the snapshot, so a
    # later write is distinguishable from the projection the repair read. The
    # start is part of that snapshot: only an unchanged value proves the
    # repair still owns it.
    seq_at_start = entry.get("_write_seq")
    start_at_start = _known_ts(entry.get("first_ts_epoch"))
    task = _adoption_repairs.get(model_key)
    if task is not None and not task.done():
        if _adoption_repair_entries.get(model_key) is entry:
            return True
        # A replacement entry (cache cleanup followed by a re-add) must not
        # wait behind a task whose identity guard will refuse its result.
        task.cancel()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log_error(
            f"adoption repair for {model_key} could not be scheduled: no "
            "running event loop",
            False,
        )
        return False
    task = loop.create_task(
        _adoption_repair_task(
            model_key, entry, _generation, seq_at_start, start_at_start),
        name=f"adoption-repair:{model_key}",
    )
    _adoption_repairs[model_key] = task
    _adoption_repair_entries[model_key] = entry
    task.add_done_callback(
        lambda finished: _forget_adoption_repair(model_key, finished))
    return True


def cancel_adoption_repairs(model_keys=None) -> None:
    """Cancel scheduled exact repairs (one model, a set, or all).

    Safe from any thread: cancellation is scheduled on the task's own loop.
    The task's generation/identity guards also refuse to apply a stale result,
    so this is prompt cleanup rather than the correctness boundary.
    """
    keys = list(_adoption_repairs) if model_keys is None else list(model_keys)
    for model_key in keys:
        task = _adoption_repairs.pop(model_key, None)
        _adoption_repair_entries.pop(model_key, None)
        if task is None or task.done():
            continue
        loop = task.get_loop()
        if loop.is_closed():
            continue
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(task.cancel)


def _next_write_seq(model_key: str, entry: dict) -> int:
    """Advance the per-model writer sequence for one accepted record.

    The sequence is an ordering token, not a lifetime count: at ``MAX-1`` it
    cannot be advanced and persisted (the next value ``MAX`` has no ``+1`` the
    CAS can order), so it rebases to 1 in the same state write. The write-lock
    half (``_write_seq_cas``) treats a stored ``MAX-2``/``MAX-1``/``MAX`` as 0:
    ``MAX-2`` is the last value a dropped ``MAX-1`` row's rebase must be able
    to replace, or the rebased survivor loses the CAS while the flush reports
    success. The durable row is repaired in that commit; an older staged
    snapshot has a larger sequence and could only win if a batch older than the
    rebase committed later, which the batcher's single serialized flush order
    excludes. Never clamp to 0: zero is not an ordering position, and a flush
    that reports success must persist the value the cache shows
    (S2-33-03, S2-34-03).
    """
    current = int(entry.get("_write_seq") or 0)
    if not 0 <= current < _SQLITE_INT_MAX - 1:
        log.warning(
            "%s: write_seq %d is outside the usable ordering range; "
            "rebasing to 1",
            single_line(str(model_key), MAX_MODEL_KEY_LEN), current,
        )
        current = 0
    seq = current + 1
    entry["_write_seq"] = seq
    return seq



def _build_state_kwargs(entry: dict, new_status: str, degraded_source: str | None,
                         uptime_pct: float | None,
                         first_ts_epoch: float | None = None,
                         first_ts_fallback: float | None = None) -> dict:
    """Build the state_kwargs dict for upsert_model_state (shared by both writers).

    ``first_ts_epoch`` is the cache entry's start (or an explicit override). On
    an INSERT that value is stored, so a state-less adoption keeps its retained
    start; the commit point re-reads it from the live entry, because a
    retention purge can repair the adoption's start while the row is staged.
    ``first_ts_fallback`` is the row's own timestamp, used only by the
    ON CONFLICT branch when the durable start is NULL/invalid: a retention
    purge that removed the old first row clears it, and the new row is then the
    first survivor (round-10 F5). The CASE keeps an existing real value.
    ``write_seq`` comes from the cache entry and is restored with the entry if
    the write fails.

    ``_purge_epoch`` is the deletion epoch this snapshot was staged under; the
    commit point compares it with the live epoch to detect a purge that landed
    while the row was buffered.
    """
    return {
        "status": new_status,
        "uptime_pct": uptime_pct,
        "total_tests": entry.get("total_tests", 0),
        "total_success": entry.get("total_success", 0),
        "first_ts_epoch": _known_ts(first_ts_epoch) or _known_ts(entry.get("first_ts_epoch")),
        "first_ts_fallback": _known_ts(first_ts_fallback),
        "degraded_since": entry.get("degraded_since"),
        "reliability_score": entry.get("reliability_score"),
        "trends_json": _serialize_trends(entry.get("trends")),
        "degraded_source": degraded_source,
        "write_seq": int(entry.get("_write_seq") or 0),
        "_purge_epoch": history_purge_generation(),
    }


# The state fields the commit point persists. The row's own sequence,
# watermark, and timestamps stay its own; these are the bounded/analysis half
# a purge repair can change while the row is buffered. ``first_ts_epoch`` is
# refreshed from the live entry in the same owner because the purge repairs a
# state-less adoption's start after its first write stages, and a first INSERT
# must persist that retained value. The upsert's NULL-only CASE still keeps an
# existing durable start (round-10 F5), so the refresh decides only the row a
# write creates.
_STATE_PROJECTION_KEYS = (
    "status", "degraded_source", "degraded_since", "uptime_pct",
    "total_tests", "total_success", "trends", "reliability_score",
)
# The published projection: one dict reference swapped atomically after every
# complete mutation. A commit-point reader takes one reference and gets a
# consistent snapshot, never a mix of two mutations in progress.
_STATE_PROJECTION_KEY = "_state_projection"


def _publish_state_projection(entry: dict) -> None:
    """Publish one complete state projection for the commit-point reader."""
    projection = {key: entry.get(key) for key in _STATE_PROJECTION_KEYS}
    projection["write_seq"] = entry.get("_write_seq")
    entry[_STATE_PROJECTION_KEY] = projection


def _live_state_projection(entry: dict, expected_seq: int) -> dict | None:
    """The last complete projection this entry published, or None.

    The commit point runs on the write executor while the event loop may stage
    a newer result or a purge/score refresh may finish. Every mutator publishes
    a new immutable dict after its changes, so reading the reference once
    yields one coherent projection instead of a mix of two. The snapshot's
    sequence must still be this row's; a newer sequence means the row no longer
    owns the entry and its staging snapshot must stand.
    """
    if expected_seq is None:
        return None
    projection = entry.get(_STATE_PROJECTION_KEY)
    if not isinstance(projection, dict):
        return None
    if (projection.get("write_seq") != expected_seq
            or entry.get("_write_seq") != expected_seq):
        return None
    return projection


def _refresh_state_kwargs_from_entry(model_key: str, state_kwargs: dict,
                                     *, live_seq: int | None = None,
                                     entry: dict | None = None) -> bool:
    """Replace a staged snapshot's bounded/analysis half at the commit point.

    A result staged before a retention/archive delete keeps its own row and
    sequence, but the purge may have repaired the cache after ``state_kwargs``
    was built. Persisting the staging snapshot then wrote the pre-purge
    uptime/trends/R over the repaired row (round-30 S2-1). When this row's
    model still owns the live entry, the commit point persists the live
    projection.

    ``live_seq`` is the model's highest *surviving* sequence in the current
    batch. A batch is one transaction, so an earlier row of the same model may
    safely persist the projection the final row will leave behind: without it,
    the earlier row's pre-purge trend map landed first and the final row's
    empty map could not clear it. The row's own sequence, watermark, and row
    data stay its own. ``entry`` overrides the live cache lookup with a private
    view (the batched commit point's compensated copy) so a dropped earlier row
    cannot land its counters.

    When a newer write owns the entry, the counters/status half stays on this
    row's staging snapshot (sequence equality is the ownership rule) but the
    analysis half does not: if the deletion epoch moved since staging, the
    purge's decision is current. The delete transaction already wrote that
    decision to ``model_state`` (the one durable owner), so the commit point
    reads it back and writes the exact stored value - including an explicit
    NULL for a clear. Reading the durable decision, rather than the entry's
    mutable ``trends``, keeps a post-purge but still-uncommitted write's map
    from leaking into this row.

    The commit point owns the analysis for every result row, including the
    no-purge case where the staging snapshot stands: it tags ``_analysis_owned``
    so the upsert may write an explicit NULL instead of COALESCE-preserving an
    older map.

    Returns True when the commit point replaced any staged field.
    """
    state_kwargs["_analysis_owned"] = True
    entry = model_cache.get(model_key) if entry is None else entry
    own_seq = state_kwargs.get("write_seq")
    projection = None
    if entry is not None and own_seq is not None:
        owner = own_seq if live_seq is None else live_seq
        if own_seq <= owner:
            projection = _live_state_projection(entry, owner)
    if projection is not None:
        state_kwargs.update({
            "status": projection["status"],
            "degraded_source": projection["degraded_source"],
            "degraded_since": projection["degraded_since"],
            "uptime_pct": projection["uptime_pct"],
            "total_tests": projection["total_tests"],
            "total_success": projection["total_success"],
            # The entry is the post-purge start owner: a purge repairs a
            # state-less adoption's start after this row was staged, and a
            # first INSERT must carry it. The upsert's NULL-only CASE still
            # keeps an existing durable start (round-10 F5), so this only
            # decides the row a write creates.
            "first_ts_epoch": _known_ts(entry.get("first_ts_epoch")),
            "trends_json": _serialize_trends(projection["trends"]),
            "reliability_score": projection["reliability_score"],
        })
        return True
    staged_epoch = state_kwargs.get("_purge_epoch")
    if staged_epoch is None or staged_epoch == history_purge_generation():
        return False
    if _write_conn is None:
        return False
    state_kwargs["trends_json"], state_kwargs["reliability_score"] = (
        _stored_analysis_columns(_write_conn, model_key)
    )
    return True


def _restore_after_generation_change(generation, operation: str,
                                     model_key: str) -> bool:
    """Report a generation change without restoring a retired projection.

    A re-entrant ``init``/``close`` during the adoption read or the durable
    await means this sequence belongs to the retired database. ``init`` has
    already rebuilt the entry in place from the replacement's projection; the
    pre-adoption snapshot describes A (or a re-created empty entry), so putting
    it back would overwrite B's authoritative status/counters/history and can
    wedge B's later writes with A's lower sequence (S2-34-04). Every refusal
    path returns before applying its snapshot, so there is nothing to undo.
    Returns True when the generation moved.
    """
    if _generation == generation:
        return False
    invalidate_metrics_cache()
    update_healthy_model_count()
    log.warning(
        "%s %s: database generation changed during the write (admitted %s, "
        "live %s); the replacement projection is left in place",
        operation, model_key, generation, _generation,
    )
    return True


async def _persist_record(model_key: str, record: dict, state_kwargs: dict,
                          generation: int | None = None,
                          staged_record: dict | None = None,
                          compensation: tuple[dict, dict, str] | None = None):
    """Shared persist logic: batcher or immediate write.

    Returns ``"buffered"`` when the batcher accepted the row, ``True`` when the
    synchronous transaction committed, and ``False`` on failure. The caller
    trims the cache projection only for a committed result: ``"buffered"`` is
    not durable yet, so trimming there would drop a durable record if the later
    flush fails. ``staged_record`` is the appended ``recent_history`` identity;
    the batcher carries it to the commit point so the flush can unstage exactly
    the rows it committed (and drop the ones it refused). ``compensation`` is
    the direct sink's rollback token triple, carried so a batched row dropped
    for its own values compensates the cache the same way.

    ``generation`` is the database generation the caller's write sequence
    began under; it is passed to both sinks. The batcher tags the row so a
    flush after a re-entrant init drops it instead of committing into the new
    file, and ``run_write`` refuses a sequence that began on the old file.

    The insert and the model_state upsert share one transaction, and the
    executor write is awaited to completion even under cancellation. A batcher
    rejection means capacity is exhausted, so the row takes the synchronous
    path: it persists now or reports failure and the caller rolls the cache
    back. Published state never claims a result the store refused.
    """
    if write_batcher is not None:
        status = write_batcher.add(
            model_key, record, state_kwargs, generation, staged_record,
            compensation)
        if status == "flush_now":
            create_task(write_batcher.flush(), name="write-batcher-flush")
        if status != "rejected":
            return "buffered"
    if _write_conn is None:
        log_error(f"_persist_record: DB write connection is None for {model_key}")
        return False
    def _write():
        with _write_lock, _write_transaction():
            rid = insert_result(model_key, record)
            if rid is not None:
                state_kwargs["last_result_id"] = rid
            # A purge may have repaired the cache while this write awaited;
            # persist the live projection when this row still owns it.
            _refresh_state_kwargs_from_entry(model_key, state_kwargs)
            upsert_model_state(model_key, state_kwargs)
        return True
    # Carry the sequence's generation on the callable: the submission call
    # shape stays stable for a monkeypatched/embedded run_write, while the
    # real owner still admits the write to the generation this sequence began
    # under.
    _write._expected_generation = generation
    try:
        ok, cancelled = await run_write(_write)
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

# ``(cache snapshot, staged cache view, test type)``: the direct sink's
# rollback tokens, carried with a buffered row so the flush can compensate it.
_BatchCompensation = tuple[dict, dict, str]
_BatchItem = tuple[str, tuple, dict, int, dict | None, _BatchCompensation | None]

# Shutdown's final flush is the last chance for accepted rows. Retry a
# transient SQLite/IO failure a bounded number of times with a short backoff;
# a broadcaster must not use this (it would duplicate notifications), so the
# retry lives in WriteBatcher._final_flush only.
_STOP_FLUSH_ATTEMPTS = 3
_STOP_FLUSH_BACKOFF_SECONDS = 0.05


def _batch_latest_sequences(batch) -> dict[str, int]:
    """The highest *surviving* writer sequence per model in one taken batch.

    A flush is one transaction, so the latest surviving row of a model leaves
    the committed projection; earlier rows of the same model persist it too, so
    a pre-delete staging snapshot cannot land an analysis the final row's empty
    map would not clear. A row marked ``_dropped`` never reaches the store, so
    its sequence must not own the projection: the earlier good row would then
    persist counters that include the dropped row.
    """
    latest: dict[str, int] = {}
    for model_key, _row, skw, _tag, _staged, _comp in batch:
        if skw.get("_dropped"):
            continue
        seq = skw.get("write_seq")
        if seq is not None and (
                model_key not in latest or seq > latest[model_key]):
            latest[model_key] = seq
    return latest


def _durable_lifetime_projection(model_key: str) -> tuple:
    """Read one model's committed lifetime projection on the write connection."""
    row = _write_conn.execute(
        "SELECT total_tests, total_success, first_ts_epoch FROM model_state "
        "WHERE model_key = ?", (model_key,),
    ).fetchone()
    if row is None:
        return 0, 0, None
    return (
        _bounded_int(row["total_tests"], "total_tests"),
        _bounded_int(row["total_success"], "total_success"),
        row["first_ts_epoch"],
    )


def _attach_durable_markers(items: list[_BatchItem]) -> None:
    """Stamp each item's state kwargs with its model's committed projection.

    The flush runs after the transaction committed and applies this marker to
    the live cache entry: durable totals plus the rows still staged after the
    batch are the only correct post-drop projection (S2-32-05/-06). One read
    per affected model, shared by every row of that model.
    """
    markers = {
        model_key: _durable_lifetime_projection(model_key)
        for model_key in {item[0] for item in items}
    }
    for model_key, _row, skw, _tag, _staged, _comp in items:
        skw["_durable_after_batch"] = markers[model_key]


def _batch_insert_rows(current: list[_BatchItem]):
    """Insert every row first, collecting drops, ids, and per-model groups."""
    drops: dict[str, list] = {}
    inserted: dict[str, list[int]] = {}
    groups: dict[str, list[_BatchItem]] = {}
    order: list[str] = []
    for item in current:
        model_key, row, skw, _tag, staged, comp = item
        if model_key not in groups:
            groups[model_key] = []
            order.append(model_key)
        groups[model_key].append(item)
        try:
            cur = _write_conn.execute(_INSERT_SQL, row)
        except BaseException as e:
            if not _is_row_storage_error(e):
                raise
            skw["_dropped"] = True
            log_error(
                f"WriteBatcher: dropped unstorable result for {model_key} "
                f"({type(e).__name__}): {e}"
            )
            if staged is not None and comp is not None:
                drops.setdefault(model_key, []).append((staged, comp))
            continue
        if cur.lastrowid is not None:
            rowid = int(cur.lastrowid)
            skw["last_result_id"] = rowid
            inserted.setdefault(model_key, []).append(rowid)
    return drops, inserted, groups, order


def _batch_repaired_copies(drops, groups) -> tuple[dict, dict]:
    """Private post-drop views and commit-point projections per dropped model.

    The copy removes the dropped records and is then re-derived from the
    committed lifetime projection plus the surviving batch rows, never from a
    dropped row's overlapping snapshot. Only the write executor touches it.

    The projection is also computed independently of ``model_cache``: a model
    can be removed or re-created while its result batch is buffered, and the
    commit point must still persist the counters of the rows it actually
    stored (S2-33-04). A missing/re-created entry must not discard that
    arithmetic.
    """
    repaired: dict[str, dict | None] = {}
    projections: dict[str, tuple] = {}
    for model_key, model_drops in drops.items():
        durable = _durable_lifetime_projection(model_key)
        surviving_records = [
            item[4] for item in groups[model_key]
            if not item[2].get("_dropped") and item[4] is not None
        ]
        projections[model_key] = _post_drop_lifetime_projection(
            durable, surviving_records)
        copy = _compensated_entry_copy(model_key, model_drops)
        if copy is not None:
            _reconcile_lifetime_projection(copy, durable, surviving_records)
        repaired[model_key] = copy
    return repaired, projections


def _proven_batch_rebase_base(group, latest_surviving, has_drops):
    """The durable sequence a dropped-row rebase may safely replace.

    A batch that dropped every row that advanced the cache to ``MAX-1`` wraps
    its survivor to 1 while the durable row still holds the batch's starting
    sequence. The first item's compensation snapshot is the cache view before
    this batch staged anything, so equality with the durable value proves no
    other writer advanced the row since; the commit may reset that stale tail
    and let the rebased survivor persist (S2-34-03). Anything else is a stale
    batch or a newer writer and must not be reset.
    """
    if not has_drops or latest_surviving is None:
        return None
    item = group[0] if group else None
    compensation = item[5] if item is not None else None
    snapshot = compensation[0] if compensation is not None else None
    base = snapshot.get("_write_seq") if isinstance(snapshot, dict) else None
    if not isinstance(base, int) or base < 0:
        return None
    row = _write_conn.execute(
        "SELECT write_seq FROM model_state WHERE model_key = ?",
        (item[0],),
    ).fetchone()
    durable = row["write_seq"] if row is not None else None
    if not isinstance(durable, int):
        return None
    if latest_surviving < durable and base == durable:
        return durable
    return None


def _persist_batch_model(model_key, group, *, latest_seq, repaired, projections,
                         inserted):
    """Persist one model's surviving rows under a per-model savepoint.

    Returns ``(committed_in_group, failure_drops)``. A state-upsert failure
    rolls the savepoint back, deletes this model's inserted result rows, and
    returns its compensation list so the cache is repaired and the rows are
    never requeued. A connection-level error escapes so the batch is restored.
    """
    survivors = [item for item in group if not item[2].get("_dropped")]
    if not survivors:
        return 0, None
    committed = 0
    _write_conn.execute("SAVEPOINT batch_state")
    try:
        has_drops = any(item[2].get("_dropped") for item in group)
        rebase_base = _proven_batch_rebase_base(
            group, latest_seq.get(model_key), has_drops)
        if rebase_base is not None:
            # The dropped rows consumed the durable tail before the survivor
            # rebased; reset the stale base inside this savepoint so the
            # survivor's sequence can be persisted atomically with its row.
            _write_conn.execute(
                "UPDATE model_state SET write_seq = 0 "
                "WHERE model_key = ? AND write_seq = ?",
                (model_key, rebase_base),
            )
        for _mk, _row, skw, _tag, _staged, _comp in survivors:
            # The row may have been staged before a retention/archive delete.
            # When its sequence is the batch's final surviving one for the
            # model, the commit point persists the cache's repaired projection
            # instead of the pre-delete staging snapshot.
            _refresh_state_kwargs_from_entry(
                model_key, skw, live_seq=latest_seq.get(model_key),
                entry=repaired.get(model_key))
            # The post-drop lifetime projection is derived from durable state
            # plus the surviving batch rows, not from the live cache entry: a
            # model removed/re-created while this batch was buffered must still
            # persist the rows it actually stored. Status/analysis stay on the
            # row's staged snapshot (``_refresh_state_kwargs_from_entry``).
            projection = projections.get(model_key)
            if projection is not None:
                (skw["total_tests"], skw["total_success"],
                 skw["first_ts_epoch"]) = projection
            upsert_model_state(model_key, skw)
            skw["_committed"] = True
            committed += 1
    except BaseException as e:
        if not _is_row_storage_error(e):
            raise
        _write_conn.execute("ROLLBACK TO batch_state")
        _write_conn.execute("RELEASE batch_state")
        # The savepoint covers this model's state writes only; its result rows
        # were inserted before it opened, so remove them explicitly to keep
        # state and rows consistent.
        rowids = inserted.get(model_key) or []
        if rowids:
            _write_conn.executemany(
                "DELETE FROM test_results WHERE id = ?",
                [(rowid,) for rowid in rowids],
            )
        for _mk, _row, skw, _tag, _staged, _comp in group:
            skw["_dropped"] = True
            skw.pop("_committed", None)
        log_error(
            f"WriteBatcher: dropped model {model_key}'s "
            f"{len(group)} row(s) - its state upsert failed "
            f"({type(e).__name__}): {e}"
        )
        return 0, [
            (item[4], item[5]) for item in group
            if item[4] is not None and item[5] is not None
        ]
    _write_conn.execute("RELEASE batch_state")
    return committed, None


def _insert_batch_rows(current: list[_BatchItem]) -> tuple[int, int]:
    """Insert one batch's live rows and persist each survivor's state.

    Runs inside the caller's write transaction. Every insert is attempted
    before any ``model_state`` upsert, so a row SQLite refuses is already known
    when ``_batch_latest_sequences`` chooses the projection owner: a dropped
    row's sequence must not make an earlier good row persist counters that
    include it. A surviving row's watermark and state land in the same
    transaction as its result, so the startup reconciler can trust the state.

    A state-upsert failure is isolated per model through a savepoint: its rows
    are removed and marked dropped (the flush then compensates the cache and
    never requeues them), while other models' rows and state still commit. A
    connection-level error is re-raised so the caller restores the whole batch.

    Returns ``(dropped, persisted)``.
    """
    drops, inserted, groups, order = _batch_insert_rows(current)
    latest_seq = _batch_latest_sequences(current)
    repaired, projections = _batch_repaired_copies(drops, groups)
    persisted = 0
    for model_key in order:
        committed, failure_drops = _persist_batch_model(
            model_key, groups[model_key], latest_seq=latest_seq,
            repaired=repaired, projections=projections,
            inserted=inserted,
        )
        persisted += committed
        if failure_drops is not None:
            drops[model_key] = failure_drops
    if drops:
        # The flush applies these to the live entry after it unstages committed
        # rows and removes dropped ones; they include models whose state
        # upsert was isolated above (no state survives those rows).
        _attach_durable_markers(
            [item for item in current if item[0] in drops]
        )
    return len(current) - persisted, persisted


class WriteBatcher(PeriodicBatcher):
    """Buffers SQLite INSERT + upsert operations and flushes them in a single transaction.

    ``model_cache`` is updated immediately; only persistence is deferred,
    flushed every ``_flush_interval`` seconds or at ``_max_buffer`` rows. That
    replaces N lock+INSERT+upsert+commit cycles with one batch. Capacity is a
    hard bound: ``max_pending`` counts buffered plus in-flight rows, ``add()``
    reports ``buffered``/``flush_now``/``rejected``, and a rejected row is
    never appended (the caller falls back to a synchronous write).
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
        self._rows: list[_BatchItem] = []
        self._in_flight = 0
        self._buf_lock = threading.Lock()
        # Rows refused because the database generation they were accepted under
        # was retired by a re-entrant init/close. One ERROR per flush names the
        # drop count; this counter is the operator's cumulative view.
        self._stale_generation_drops = 0
        # One in-flight flush at a time. The take must be ordered with the
        # transaction: two overlapping flushes both hold a snapshot, and the
        # older batch can reach its (lock-serialized) transaction last,
        # overwriting model_state with pre-prune counters/status. asyncio.Lock
        # is not loop-bound until contention, so it can be created once here.
        self._flush_lock = asyncio.Lock()
        self._consecutive_failures = 0
        self._rejections = 0

    def add(self, model_key: str, record: dict, state_kwargs: dict,
            generation: int | None = None,
            staged_record: dict | None = None,
            compensation: tuple[dict, dict, str] | None = None) -> str:
        """Buffer a write. Called after cache has been updated.

        Returns ``flush_now`` when the buffer reached ``max_buffer``,
        ``buffered`` when it was accepted below the trigger, and ``rejected``
        when the row cannot be built or appending would exceed ``max_pending``
        (nothing is appended). Thread-safe: protected by _buf_lock.

        ``compensation`` carries the same ``(cache snapshot, staged cache
        view, test type)`` tokens the direct sink passes to
        ``_rollback_failed_write``. A row the flush drops for its own values
        runs that rollback at the commit point; a caller without the tokens
        (a test or a pre-cache write) keeps the history-record-only cleanup.

        ``generation`` is the database generation the caller's write sequence
        began under (``db._generation`` captured at the top of
        ``record_result_async``/``record_retry_async``). It is stored with the
        row and checked by ``_flush_batch``: reading the live global here would
        stamp a row that an adoption read from the old database with the *new*
        generation and commit it into the new one. Only a direct caller that
        has no async prelude omits it.

        ``staged_record`` is the appended ``recent_history`` identity this row
        will make durable; the flush unstages exactly it after commit and drops
        it when the row is refused, so a commit-point trim never counts a
        record that never reached SQLite.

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
        tag = _generation if generation is None else generation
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
            self._rows.append(
                (model_key, row, state_kwargs, tag, staged_record, compensation))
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
                flush_generation = _generation
                ok, cancelled = await run_write(self._flush_batch, batch)
                if ok:
                    snap.commit()  # committed: restoring now would duplicate rows
                    # The commit is the only moment a staged history record
                    # becomes durable. Unstage exactly the records this batch
                    # committed, drop the records it refused (stale generation
                    # or unstorable), and only then trim each affected model.
                    # Trimming before unstaging would count this batch's rows
                    # as staged and let a later failed write evict a durable
                    # row.
                    self._apply_committed_batch(batch, flush_generation)
                    with self._buf_lock:
                        self._in_flight -= len(batch)
                        self._consecutive_failures = 0
                        self._rejections = 0
                else:
                    snap.restore()
                if cancelled:
                    raise asyncio.CancelledError from None
                return ok

    def _apply_committed_batch(self, batch, flush_generation: int) -> None:
        """Apply one committed batch's cache effects (event loop, after commit).

        A re-entrant ``init`` between the commit and this pass retired the
        database this batch was written to. The replacement cache was already
        rebuilt from the new file's projection; every marker, drop
        compensation, unstage, stale repair, and trim in this batch belongs to
        the old file and must not touch it (S2-33-05). Refuse the whole pass,
        not only the history trim: rows taken after ``init`` carry the new
        generation and go through the next flush normally.
        """
        if _generation != flush_generation:
            log.warning(
                "Committed batch for a retired database generation (%d -> %d) "
                "was not applied to the replacement cache",
                flush_generation, _generation,
            )
            return
        committed_models: set[str] = set()
        drops_by_model: dict[str, list] = {}
        stale_models: set[str] = set()
        reconcile_models: dict[str, tuple] = {}
        for model_key, _row, skw, _tag, staged, compensation in batch:
            marker = skw.pop("_durable_after_batch", None)
            if marker is not None:
                reconcile_models[model_key] = marker
            committed = skw.pop("_committed", False)
            dropped = skw.pop("_dropped", False)
            stale = skw.pop("_stale", False)
            if committed:
                committed_models.add(model_key)
                entry = model_cache.get(model_key)
                if entry is not None:
                    _unstage_history_record(entry, staged)
            elif dropped and not stale and compensation is not None:
                # The row's own values were refused. Collect the per-model
                # drops so they are compensated newest-first in one pass, not
                # from each row's overlapping staging snapshot.
                drops_by_model.setdefault(model_key, []).append(
                    (staged, compensation))
            else:
                # A stale-generation row belongs to the replacement database's
                # cache: its record is dropped and the projection is re-derived
                # from that database.
                _drop_staged_history_record(model_key, staged)
                if stale:
                    stale_models.add(model_key)
        self._reconcile_dropped_projection(drops_by_model, reconcile_models)
        self._reconcile_stale_projection(stale_models, reconcile_models)
        for model_key in committed_models:
            entry = model_cache.get(model_key)
            if entry is not None:
                _trim_history(entry)
                # The flush is this batch's settle point: a repair that
                # waited on the staged sequence can now install its exact
                # counters from the committed projection.
                _maybe_resume_adoption_repair(model_key, entry)

    def _reconcile_dropped_projection(self, drops_by_model, reconcile_models):
        """One newest-first compensation pass per model, then re-derive."""
        for model_key, model_drops in drops_by_model.items():
            entry = model_cache.get(model_key)
            if entry is None:
                for staged, _compensation in model_drops:
                    _drop_staged_history_record(model_key, staged)
                continue
            for staged, (snapshot, staged_cache, _test_type) in reversed(
                    model_drops):
                _compensate_cache_entry(entry, snapshot, staged_cache, staged)
            for _staged, (_snap, _view, test_type) in model_drops:
                entry["testing_health" if test_type == TEST_HEALTH
                      else "testing_benchmark"] = False
            _refresh_compensated_analysis(entry, model_key)
            marker = reconcile_models.get(model_key)
            if marker is not None:
                _reconcile_lifetime_projection(
                    entry, marker, _staged_history_records(entry))
            invalidate_metrics_cache()
            update_healthy_model_count()

    def _reconcile_stale_projection(self, stale_models, reconcile_models):
        """Repair a stale-generation drop from the replacement database."""
        for model_key in stale_models:
            entry = model_cache.get(model_key)
            marker = reconcile_models.get(model_key)
            if entry is None or marker is None:
                continue
            _refresh_compensated_analysis(entry, model_key)
            _reconcile_lifetime_projection(
                entry, marker, _staged_history_records(entry))

    def buffered_count(self) -> int:
        with self._buf_lock:
            return len(self._rows)

    async def _final_flush(self) -> bool:
        """Retry the shutdown flush a bounded number of times.

        A single transient ``OSError``/SQLite busy at shutdown used to leave
        every accepted row in memory and ``db.close`` then discarded it. The
        rows are already served and counted in the cache, so losing them is
        bounded but real data loss. The retry lives here, not in the shared
        ``PeriodicBatcher.stop``, because retrying ``BroadcastBatcher`` would
        duplicate notifications. Returns True only when a flush committed.
        """
        for attempt in range(_STOP_FLUSH_ATTEMPTS):
            if await self.flush():
                return True
            if attempt + 1 < _STOP_FLUSH_ATTEMPTS:
                await asyncio.sleep(_STOP_FLUSH_BACKOFF_SECONDS * (attempt + 1))
        return False

    def pending_models(self, limit: int = 12) -> list[str]:
        """A bounded, stable list of model keys with buffered rows (for logs)."""
        keys: list[str] = []
        seen: set[str] = set()
        with self._buf_lock:
            for item in self._rows:
                model_key = item[0]
                if model_key in seen:
                    continue
                seen.add(model_key)
                keys.append(model_key)
                if len(keys) >= limit:
                    break
        return keys

    def pending_count(self) -> int:
        """Buffered rows plus rows a flush has taken but not yet committed."""
        with self._buf_lock:
            return len(self._rows) + self._in_flight

    def is_saturated(self) -> bool:
        """True when ``add()`` would reject: the durable store is at capacity."""
        with self._buf_lock:
            return len(self._rows) + self._in_flight >= self._max_pending

    def stale_generation_drops(self) -> int:
        """Rows refused because their accepted database generation was retired."""
        with self._buf_lock:
            return self._stale_generation_drops

    def _take_rows(self) -> list[_BatchItem]:
        """Take the whole buffer; rows added during the flush land in the new one.

        The taken rows stay counted as pending until the flush commits or
        restores them, so capacity bounds the real outstanding work.
        """
        with self._buf_lock:
            batch, self._rows = self._rows, []
            self._in_flight += len(batch)
            return batch

    def _requeue(self, batch: list[_BatchItem]):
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

    def _flush_batch(self, batch: list[_BatchItem]) -> bool:
        """Execute batched writes under _write_lock. Must run in thread executor.

        Rows are partitioned by the database generation they were accepted
        under. A re-entrant ``init``/``close`` retires the rows buffered for the
        old database: they are dropped with one ERROR and a counter, never
        written into the replacement file and never re-queued (re-queueing
        would retry them forever). The partition is read under ``_write_lock``,
        the same lock every generation swap takes, so the live generation
        cannot move between the check and the insert.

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
        stale = 0
        try:
            # A previous attempt may have set its markers before its
            # transaction rolled back; only this attempt's outcome may carry
            # them into the flush's unstage/compensate pass.
            for _mk, _row, skw, _tag, _staged, _comp in batch:
                for marker in ("_committed", "_dropped", "_stale",
                               "_durable_after_batch"):
                    skw.pop(marker, None)
            with _write_lock, _write_transaction():
                live = _generation
                current = []
                for item in batch:
                    if item[3] == live:
                        current.append(item)
                    else:
                        item[2]["_stale"] = True
                stale = len(batch) - len(current)
                dropped, _persisted = _insert_batch_rows(current)
                if stale:
                    # The replacement database's committed projection is the
                    # only basis for repairing a stale row's staged counters.
                    _attach_durable_markers(
                        [item for item in batch if item[3] != live])
            if stale:
                with self._buf_lock:
                    self._stale_generation_drops += stale
                log_error(
                    f"WriteBatcher: dropped {stale} result row(s) buffered under "
                    f"a retired database generation; the live generation is "
                    f"{_generation} - re-init discards the buffered window "
                    f"({self._stale_generation_drops} dropped total)"
                )
            if dropped:
                log_error(
                    f"WriteBatcher: {dropped} unstorable result(s) dropped in one flush; "
                    f"{len(batch) - dropped - stale} healthy row(s) persisted"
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
    # The generation is the one this whole sequence began under. Capturing it
    # at the top (before the adoption await) is what lets a re-entrant
    # init/close refuse the row instead of committing it into the replacement
    # database; reading the global inside the sink would stamp this sequence
    # with the new database's generation.
    generation = _generation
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
    if not await _seed_entry_from_db(model_key, entry, generation):
        _restore_after_generation_change(
            generation, "record_result_async", model_key)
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
    tt = _saturating_increment(entry.get("total_tests", 0), inc_tests,
                               "total_tests")
    ts_ok = _saturating_increment(entry.get("total_success", 0), inc_success,
                                  "total_success")

    ts = _extract_ts(record)
    record["ts_epoch"] = ts
    stripped = strip_internal(record)
    appended = _append_history(entry, stripped)
    _next_write_seq(model_key, entry)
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
    # Publish the staged projection: every write-owned state field above is now
    # set, so the commit point's consistent-snapshot reader can trust it.
    _publish_state_projection(entry)

    status_changed = old_status != new_status
    invalidate_metrics_cache()
    if status_changed:
        update_healthy_model_count()

    state_kwargs = _build_state_kwargs(
        entry, new_status, degraded_source, uptime_pct, first_ts_fallback=ts)
    staged = _staged_cache_entry(entry)

    try:
        persisted = await _persist_record(model_key, record, state_kwargs, generation, staged_record=appended, compensation=(cache_snapshot, staged, test_type))
    except _WriteFailedCancelled:
        if _generation != generation:
            _restore_after_generation_change(
                generation, "record_result_async", model_key)
        else:
            _rollback_failed_write(entry, cache_snapshot, staged, appended, test_type, model_key)
        log_error(f"record_result_async {model_key}: write failed during cancellation, cache rolled back")
        raise asyncio.CancelledError from None
    if _generation != generation:
        _restore_after_generation_change(
            generation, "record_result_async", model_key)
        return None, None, None, None
    if not persisted:
        _rollback_failed_write(entry, cache_snapshot, staged, appended, test_type, model_key)
        log_error(f"record_result_async {model_key}: write failed, cache rolled back")
        _maybe_resume_adoption_repair(model_key, entry)
        return None, None, None, None
    if persisted is True:
        # The direct transaction committed; only now is the cap/cutoff trim
        # safe. A buffered row is trimmed by WriteBatcher.flush() after commit.
        _commit_staged_history(entry, appended)

    _maybe_resume_adoption_repair(model_key, entry)
    changed = _status_change_event(old_status, new_status)
    return uptime_pct, changed, old_status, degraded_since


async def record_retry_async(model_key: str, record: dict, model_cache: dict):
    """Insert a retry record and mark the model degraded until the final attempt resolves."""
    entry = model_cache.get(model_key)
    if not entry:
        log.warning("record_retry_async: %s not in cache", model_key)
        return None, None, None, None
    # Same pre-submit admission as record_result_async: capture the generation
    # before the adoption read and carry it through both sinks.
    generation = _generation
    # Same normalization contract as record_result_async: a retry record is
    # published to the cache and buffered for SQLite too.
    record = _normalized_record(record)
    # Same adoption contract as record_result_async: the durable row owns the
    # counters/status/outage start and is read before the snapshot is stamped.
    if not await _seed_entry_from_db(model_key, entry, generation):
        _restore_after_generation_change(
            generation, "record_retry_async", model_key)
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
    appended = _append_history(entry, stripped)
    _next_write_seq(model_key, entry)
    entry["status"] = new_status
    entry["degraded_source"] = degraded_source
    inc_tests, inc_success = _counter_increments(rec.get("retry_attempt"), bool(rec.get("available")))
    entry["total_tests"] = _saturating_increment(
        entry.get("total_tests", 0), inc_tests, "total_tests")
    entry["total_success"] = _saturating_increment(
        entry.get("total_success", 0), inc_success, "total_success")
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
    # Same publication point as record_result_async: the staged state
    # projection is complete, so the flush may snapshot it consistently.
    _publish_state_projection(entry)

    status_changed = old_status != new_status
    invalidate_metrics_cache()
    if status_changed:
        update_healthy_model_count()

    state_kwargs = _build_state_kwargs(
        entry, new_status, degraded_source, uptime_pct, first_ts_fallback=ts)
    staged = _staged_cache_entry(entry)

    try:
        persisted = await _persist_record(model_key, rec, state_kwargs, generation, staged_record=appended, compensation=(cache_snapshot, staged, test_type))
    except _WriteFailedCancelled:
        if _generation != generation:
            _restore_after_generation_change(
                generation, "record_retry_async", model_key)
        else:
            _rollback_failed_write(entry, cache_snapshot, staged, appended, test_type, model_key)
        log_error(f"record_retry_async {model_key}: write failed during cancellation, cache rolled back")
        raise asyncio.CancelledError from None
    if _generation != generation:
        _restore_after_generation_change(
            generation, "record_retry_async", model_key)
        return None, None, None, None
    if not persisted:
        _rollback_failed_write(entry, cache_snapshot, staged, appended, test_type, model_key)
        log_error(f"record_retry_async {model_key}: write failed, cache rolled back")
        _maybe_resume_adoption_repair(model_key, entry)
        return None, None, None, None
    if persisted is True:
        _commit_staged_history(entry, appended)

    _maybe_resume_adoption_repair(model_key, entry)
    changed = _status_change_event(old_status, new_status)
    if record.get("retry_attempt") is not None and new_status == "degraded" and old_status not in ("unknown", "degraded"):
        changed = "degraded"
    return uptime_pct, changed, old_status, degraded_since


