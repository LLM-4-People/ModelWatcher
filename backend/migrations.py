"""Database schema migrations - version-tracked, ordered, idempotent.

Each migration is a numbered step that runs exactly once. The
``schema_migrations`` table records applied versions. On a fresh
database the full schema (``db.SCHEMA_SQL``) already contains all
current columns, so the probe-based column helpers silently skip the
ALTERs - only the version record is inserted.

Every migration runs inside one ``BEGIN IMMEDIATE`` transaction together
with its ``schema_migrations`` row, so a crash can never leave the DML
applied without the version record (or vice versa). Destructive data
migrations additionally record a marker in ``schema_migration_markers``
so a re-run cannot rewrite values that became meaningful after the
migration first ran.

To add a new migration:
    1. Append a ``(version, name, callable)`` entry to ``_MIGRATIONS``.
    2. If the migration adds columns, also add them to
       ``db.SCHEMA_SQL`` (for fresh-DB creation) and
       ``db._RESULT_COLUMNS`` (for test_results INSERT) as needed.
    3. That's it - ``run_migrations()`` picks it up automatically.
    4. Migrations must not call ``conn.commit()``; ``run_migrations()``
       owns the transaction boundary.
"""

import sqlite3
import time

from backend import coldstore
from backend.state import MAX_DECODE_ROWS, log, log_error

_SCHEMA_MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  REAL NOT NULL
);
"""

_SCHEMA_MARKERS_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migration_markers (
    marker      TEXT PRIMARY KEY,
    applied_at  REAL NOT NULL
);
"""

_MARKER_SUPPORTS_NULL = "model_info_supports_null"
_MARKER_STRUCTURED_OUTPUT = "model_info_structured_output"
_MARKER_THINKING_NORMALIZE = "thinking_normalize"


def _marker_applied(conn: sqlite3.Connection, marker: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM schema_migration_markers WHERE marker = ?", (marker,)
    ).fetchone() is not None


def _set_marker(conn: sqlite3.Connection, marker: str):
    conn.execute(
        "INSERT OR REPLACE INTO schema_migration_markers (marker, applied_at) VALUES (?, ?)",
        (marker, time.time()),
    )


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return the column names of *table* (the single PRAGMA probe used here)."""
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_columns(conn, table: str,
                      columns: list[tuple[str, str]],
                      label: str = ""):
    """Add missing columns one by one so a partially applied migration re-runs safely.

    ``conn.commit()`` is intentionally absent - run_migrations() wraps the
    migration and its version row in a single transaction.
    """
    existing = table_columns(conn, table)
    missing = [(name, col_type) for name, col_type in columns if name not in existing]
    if not missing:
        return
    for col_name, col_type in missing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
    names = ", ".join(c[0] for c in missing)
    log.info("Migrated %s: added %s column%s", table, names, f" ({label})" if label else "")


def _migration_test_type(conn: sqlite3.Connection):
    _migrate_columns(conn, "test_results",
                     [("test_type", "TEXT DEFAULT 'benchmark'")])


def _migration_first_ts_epoch(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_state",
                     [("first_ts_epoch", "REAL")])


def _migration_jitter_burst(conn: sqlite3.Connection):
    _migrate_columns(conn, "test_results",
                     [("network_jitter_ms", "REAL"),
                      ("burst_arrivals", "INTEGER"),
                      ("burst_arrival_pct", "REAL")])


def _migration_chunk_token_stats(conn: sqlite3.Connection):
    _migrate_columns(conn, "test_results",
                     [("chunk_token_cv", "REAL"),
                      ("chunk_token_max", "INTEGER")])


def _migration_itl_reliable(conn: sqlite3.Connection):
    _migrate_columns(conn, "test_results",
                     [("itl_reliable", "INTEGER DEFAULT 0")])


def _migration_scores_stall_detail(conn: sqlite3.Connection):
    _migrate_columns(conn, "test_results",
                     [("consistency_score", "REAL"),
                      ("speed_score", "REAL"),
                      ("stall_first_pct", "REAL"),
                      ("stall_last_pct", "REAL"),
                      ("stall_clusters", "INTEGER DEFAULT 0"),
                      ("stall_ratio", "REAL")])


def _migration_reliability_trends(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_state",
                     [("reliability_score", "REAL"),
                      ("trends_json", "TEXT")])


def _migration_degraded_source(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_state",
                     [("degraded_source", "TEXT")])


def _migration_frame_batch_pct(conn: sqlite3.Connection):
    _migrate_columns(conn, "test_results",
                     [("frame_batch_pct", "REAL")])


def _migration_effective_itl(conn: sqlite3.Connection):
    _migrate_columns(conn, "test_results",
                     [("effective_median_itl_ms", "REAL"),
                      ("effective_avg_itl_ms", "REAL"),
                      ("effective_p99_itl_ms", "REAL")])


def _migration_itl_renames(conn: sqlite3.Connection):
    """Rename the pre-``raw_*``/``effective_*`` ITL columns.

    Each rename is attempted independently so a partially renamed database can
    converge, but the migration asserts its postcondition: every result INSERT
    names all six target columns, so recording the version while any target is
    missing leaves ``test_results`` permanently unwritable. Raising here rolls
    the transaction back and keeps the version unrecorded.
    """
    targets = (
        "raw_max_itl_ms", "raw_median_itl_ms", "raw_avg_itl_ms", "raw_p99_itl_ms",
        "effective_itl_tail_ratio", "effective_itl_tail_ratio_estimated",
    )
    if all(col in table_columns(conn, "test_results") for col in targets):
        return
    for old_col, new_col in (
        ("max_itl_ms", "raw_max_itl_ms"),
        ("median_itl_ms", "raw_median_itl_ms"),
        ("avg_itl_ms", "raw_avg_itl_ms"),
        ("p99_itl_ms", "raw_p99_itl_ms"),
        ("itl_tail_ratio", "effective_itl_tail_ratio"),
        ("itl_tail_ratio_estimated", "effective_itl_tail_ratio_estimated"),
    ):
        if new_col in table_columns(conn, "test_results"):
            continue
        try:
            conn.execute(f"ALTER TABLE test_results RENAME COLUMN {old_col} TO {new_col}")
        except sqlite3.OperationalError as e:
            log.warning("Column rename %s -> %s skipped: %s", old_col, new_col, e)
    missing = [col for col in targets if col not in table_columns(conn, "test_results")]
    if missing:
        message = (
            "ITL column rename is incomplete; missing test_results column(s): "
            + ", ".join(missing)
        )
        log_error(message)
        raise RuntimeError(message)
    log.info("Migrated test_results: renamed ITL metric columns (max/median/avg/p99/tail_ratio)")


def _migration_model_info_metadata(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_info",
                     [("context_window", "INTEGER"),
                      ("output_context", "INTEGER"),
                      ("supports_cache", "INTEGER"),
                      ("supports_vision", "INTEGER"),
                      ("supports_tools", "INTEGER"),
                      ("input_price", "REAL"),
                      ("output_price", "REAL"),
                      ("cache_price", "REAL")])


def _migration_model_info_extra_rename(conn: sqlite3.Connection):
    """Rename the legacy ``extra`` column to ``description`` and verify it.

    A missing target column means the schema cannot satisfy the model_info
    writers; recording the version anyway would hide that permanently, so the
    postcondition raises and the version row is not written.
    """
    cols = table_columns(conn, "model_info")
    if "description" not in cols and "extra" in cols:
        conn.execute("ALTER TABLE model_info RENAME COLUMN extra TO description")
        log.info("Migrated model_info: renamed 'extra' to 'description'")
    if "description" not in table_columns(conn, "model_info"):
        message = "model_info rename is incomplete: no description column"
        log_error(message)
        raise RuntimeError(message)


def _migration_model_info_supports_null(conn: sqlite3.Connection):
    """One-shot: legacy 0 values in supports_* meant "unknown".

    After this migration, 0 means "known not supported" and is meaningful, so
    a re-run must not null it. The marker makes the rewrite one-shot: a retry
    after the version row was lost skips the DML and leaves real zeros intact.
    """
    if _marker_applied(conn, _MARKER_SUPPORTS_NULL):
        return
    try:
        conn.execute("UPDATE model_info SET supports_vision = NULL WHERE supports_vision = 0")
        conn.execute("UPDATE model_info SET supports_tools = NULL WHERE supports_tools = 0")
        conn.execute("UPDATE model_info SET supports_cache = NULL WHERE supports_cache = 0")
        _set_marker(conn, _MARKER_SUPPORTS_NULL)
    except Exception as e:
        log_error("model_info supports_* null migration failed", e)
        raise


def _migration_model_info_extended(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_info",
                     [("modalities", "TEXT"),
                      ("tokenizer", "TEXT"),
                      ("reasoning_price", "REAL"),
                      ("image_price", "REAL"),
                      ("created", "REAL"),
                      ("owner", "TEXT")])


def _migration_model_info_license(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_info",
                     [("license", "TEXT")])


def _migration_model_info_moe(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_info",
                     [("thinking", "TEXT"),
                      ("quantization", "TEXT"),
                      ("served_by", "TEXT"),
                      ("architecture", "TEXT"),
                      ("param_count", "TEXT")])


def _migration_model_info_structured_output(conn: sqlite3.Connection):
    """One-shot: legacy 0 in supports_structured_output meant "unknown".

    The marker protects real zeros written after the migration first ran, so
    a re-run cannot turn "known not supported" back into "unknown".
    """
    _migrate_columns(conn, "model_info",
                     [("supports_structured_output", "INTEGER")])
    if _marker_applied(conn, _MARKER_STRUCTURED_OUTPUT):
        return
    conn.execute("UPDATE model_info SET supports_structured_output = NULL WHERE supports_structured_output = 0")
    _set_marker(conn, _MARKER_STRUCTURED_OUTPUT)


def _migration_model_info_moe_detail(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_info",
                     [("num_experts", "INTEGER"),
                      ("num_experts_per_tok", "INTEGER"),
                      ("num_shared_experts", "INTEGER"),
                      ("moe_intermediate_size", "INTEGER")])


def _migration_request_id(conn: sqlite3.Connection):
    cols = [r[1] for r in conn.execute("PRAGMA table_info(test_results)").fetchall()]
    if "request_id" not in cols:
        conn.execute("ALTER TABLE test_results ADD COLUMN request_id TEXT")
        log.info("Migrated test_results: added request_id column")


def _migration_probe_results(conn: sqlite3.Connection):
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    if "probe_results" not in tables:
        # Individual statements, not executescript: the latter implicitly
        # commits and would break run_migrations()'s transaction boundary.
        conn.execute("""
            CREATE TABLE probe_results (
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
                error                       TEXT,
                duration_ms                 REAL,
                response_meta               TEXT
            )
        """)
        conn.execute("CREATE INDEX idx_probe_model_ts ON probe_results (model_key, ts_epoch DESC)")
        conn.execute("CREATE INDEX idx_probe_epoch ON probe_results (ts_epoch)")
        log.info("Migrated: created probe_results table")


def _migration_probe_add_success(conn: sqlite3.Connection):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(probe_results)").fetchall()}
    if "success" not in cols:
        conn.execute("ALTER TABLE probe_results ADD COLUMN success INTEGER NOT NULL DEFAULT 0")
        log.info("Migrated: added success column to probe_results")


def _migration_probe_fingerprint(conn: sqlite3.Connection):
    _migrate_columns(conn, "probe_results",
                     [("engine_version", "TEXT"),
                      ("tensor_parallel", "INTEGER"),
                      ("served_model", "TEXT")])
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, system_fingerprint FROM probe_results "
        "WHERE system_fingerprint IS NOT NULL AND (served_by IS NULL OR engine_version IS NULL)"
    ).fetchall()
    if rows:
        from backend.state import parse_fingerprint
        for row in rows:
            fp = parse_fingerprint(row["system_fingerprint"])
            if fp:
                engine = fp.get("engine")
                ev = fp.get("engine_version")
                tp = fp.get("tensor_parallel")
                sets = []
                vals = []
                if engine:
                    sets.append("served_by = ?")
                    vals.append(engine)
                if ev:
                    sets.append("engine_version = ?")
                    vals.append(ev)
                if tp is not None:
                    sets.append("tensor_parallel = ?")
                    vals.append(tp)
                if sets:
                    vals.append(row["id"])
                    conn.execute(
                        f"UPDATE probe_results SET {', '.join(sets)} WHERE id = ?", vals)
        log.info("Backfilled probe_results: parsed %d fingerprints", len(rows))
    conn.row_factory = None


def _migration_model_info_fingerprint(conn: sqlite3.Connection):
    _migrate_columns(conn, "model_info",
                     [("fingerprint", "TEXT"),
                      ("engine_version", "TEXT"),
                      ("tensor_parallel", "INTEGER"),
                      ("served_model", "TEXT")])
    from backend.state import parse_fingerprint
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT mi.model_key, pr.system_fingerprint, pr.served_by, "
        "pr.engine_version, pr.tensor_parallel, pr.served_model "
        "FROM model_info mi "
        "INNER JOIN (SELECT model_key, MAX(ts_epoch) AS max_ts FROM probe_results GROUP BY model_key) latest "
        "ON mi.model_key = latest.model_key "
        "INNER JOIN probe_results pr ON mi.model_key = pr.model_key AND pr.ts_epoch = latest.max_ts "
        "WHERE pr.system_fingerprint IS NOT NULL AND mi.fingerprint IS NULL"
    ).fetchall()
    if rows:
        for row in rows:
            sets = []
            vals = []
            if row["system_fingerprint"]:
                sets.append("fingerprint = ?")
                vals.append(row["system_fingerprint"])
            sb = row["served_by"]
            ev = row["engine_version"]
            tp = row["tensor_parallel"]
            sm = row["served_model"]
            fp = parse_fingerprint(row["system_fingerprint"])
            if fp:
                if not sb and fp.get("engine"):
                    sets.append("served_by = ?")
                    vals.append(fp["engine"])
                if not ev and fp.get("engine_version"):
                    sets.append("engine_version = ?")
                    vals.append(fp["engine_version"])
                if tp is None and fp.get("tensor_parallel") is not None:
                    sets.append("tensor_parallel = ?")
                    vals.append(fp["tensor_parallel"])
            if ev:
                sets.append("engine_version = ?")
                vals.append(ev)
            if tp is not None:
                sets.append("tensor_parallel = ?")
                vals.append(tp)
            if sm:
                sets.append("served_model = ?")
                vals.append(sm)
            if sets:
                vals.append(row["model_key"])
                conn.execute(f"UPDATE model_info SET {', '.join(sets)} WHERE model_key = ?", vals)
        log.info("Backfilled model_info: fingerprint data for %d models", len(rows))
    conn.row_factory = None


def _migration_fingerprint_backfill(conn: sqlite3.Connection):
    from backend.state import parse_fingerprint
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, system_fingerprint FROM probe_results "
        "WHERE system_fingerprint IS NOT NULL AND engine_version IS NULL"
    ).fetchall()
    if rows:
        for row in rows:
            fp = parse_fingerprint(row["system_fingerprint"])
            if fp:
                sets = []
                vals = []
                if fp.get("engine"):
                    sets.append("served_by = ?")
                    vals.append(fp["engine"])
                if fp.get("engine_version"):
                    sets.append("engine_version = ?")
                    vals.append(fp["engine_version"])
                if fp.get("tensor_parallel") is not None:
                    sets.append("tensor_parallel = ?")
                    vals.append(fp["tensor_parallel"])
                if sets:
                    vals.append(row["id"])
                    conn.execute(
                        f"UPDATE probe_results SET {', '.join(sets)} WHERE id = ?", vals)
        log.info("Backfilled probe_results fingerprints: %d rows", len(rows))
    mi_rows = conn.execute(
        "SELECT mi.model_key, pr.system_fingerprint, pr.served_by, "
        "pr.engine_version, pr.tensor_parallel, pr.served_model "
        "FROM model_info mi "
        "INNER JOIN (SELECT model_key, MAX(ts_epoch) AS max_ts FROM probe_results GROUP BY model_key) latest "
        "ON mi.model_key = latest.model_key "
        "INNER JOIN probe_results pr ON mi.model_key = pr.model_key AND pr.ts_epoch = latest.max_ts "
        "WHERE pr.system_fingerprint IS NOT NULL AND mi.fingerprint IS NULL"
    ).fetchall()
    if mi_rows:
        for row in mi_rows:
            sets = []
            vals = []
            if row["system_fingerprint"]:
                sets.append("fingerprint = ?")
                vals.append(row["system_fingerprint"])
            sb = row["served_by"]
            ev = row["engine_version"]
            tp = row["tensor_parallel"]
            sm = row["served_model"]
            fp = parse_fingerprint(row["system_fingerprint"])
            if fp:
                if not sb and fp.get("engine"):
                    sets.append("served_by = ?")
                    vals.append(fp["engine"])
                if not ev and fp.get("engine_version"):
                    sets.append("engine_version = ?")
                    vals.append(fp["engine_version"])
                if tp is None and fp.get("tensor_parallel") is not None:
                    sets.append("tensor_parallel = ?")
                    vals.append(fp["tensor_parallel"])
            if ev:
                sets.append("engine_version = ?")
                vals.append(ev)
            if tp is not None:
                sets.append("tensor_parallel = ?")
                vals.append(tp)
            if sm:
                sets.append("served_model = ?")
                vals.append(sm)
            if sets:
                vals.append(row["model_key"])
                conn.execute(f"UPDATE model_info SET {', '.join(sets)} WHERE model_key = ?", vals)
        log.info("Backfilled model_info fingerprints: %d models", len(mi_rows))
    conn.row_factory = None


def _migration_fp_substructure(conn: sqlite3.Connection):
    from backend.state import parse_fingerprint
    for table, cols in (
        ("probe_results", ("quantization TEXT", "fp_server TEXT", "fp_features TEXT")),
        ("model_info", ("fp_server TEXT", "fp_features TEXT")),
    ):
        for col_def in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_def}")
            except sqlite3.OperationalError as e:
                # Existing columns are expected on fresh and re-run schemas.
                if "duplicate column name" not in str(e).lower():
                    log_error(f"Adding {table}.{col_def.split()[0]} failed", e)
                    raise
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, system_fingerprint FROM probe_results "
        "WHERE system_fingerprint IS NOT NULL AND quantization IS NULL AND fp_server IS NULL"
    ).fetchall()
    if rows:
        for row in rows:
            fp = parse_fingerprint(row["system_fingerprint"])
            if fp:
                sets = []
                vals = []
                if fp.get("quantization"):
                    sets.append("quantization = ?")
                    vals.append(fp["quantization"])
                if fp.get("fp_server"):
                    sets.append("fp_server = ?")
                    vals.append(fp["fp_server"])
                if fp.get("fp_features"):
                    sets.append("fp_features = ?")
                    vals.append(fp["fp_features"])
                if sets:
                    vals.append(row["id"])
                    conn.execute(
                        f"UPDATE probe_results SET {', '.join(sets)} WHERE id = ?", vals)
        log.info("Backfilled probe_results fp sub-structure: %d rows", len(rows))
    mi_rows = conn.execute(
        "SELECT mi.model_key, pr.system_fingerprint "
        "FROM model_info mi "
        "INNER JOIN (SELECT model_key, MAX(ts_epoch) AS max_ts FROM probe_results GROUP BY model_key) latest "
        "ON mi.model_key = latest.model_key "
        "INNER JOIN probe_results pr ON mi.model_key = pr.model_key AND pr.ts_epoch = latest.max_ts "
        "WHERE pr.system_fingerprint IS NOT NULL AND mi.fp_server IS NULL"
    ).fetchall()
    if mi_rows:
        for row in mi_rows:
            fp = parse_fingerprint(row["system_fingerprint"])
            if fp:
                sets = []
                vals = []
                if fp.get("quantization"):
                    sets.append("quantization = ?")
                    vals.append(fp["quantization"])
                if fp.get("fp_server"):
                    sets.append("fp_server = ?")
                    vals.append(fp["fp_server"])
                if fp.get("fp_features"):
                    sets.append("fp_features = ?")
                    vals.append(fp["fp_features"])
                if sets:
                    vals.append(row["model_key"])
                    conn.execute(
                        f"UPDATE model_info SET {', '.join(sets)} WHERE model_key = ?", vals)
        log.info("Backfilled model_info fp sub-structure: %d models", len(mi_rows))
    conn.row_factory = None


def _migration_thinking_normalize(conn: sqlite3.Connection):
    """Normalize stale thinking values in model_info and probe_results.

    Older code stored model_info.thinking as TEXT '0'/'1'/'false'/'true'
    instead of NULL/'enabled', and probe_results.thinking as TEXT '0'/'1'
    instead of INTEGER 0/1. This migration cleans both tables.

    One-shot via marker: 'enabled' is itself TEXT, so an unguarded re-run
    would mistake it for a stale legacy value and null it.
    """
    if _marker_applied(conn, _MARKER_THINKING_NORMALIZE):
        return
    # Lossless transform: only collapse values that carry no meaning. 'enabled'
    # and any unrecognized non-empty value are preserved as-is - old code nulled
    # them, destroying a legitimate capability flag on a pre-v27 database.
    _THINKING_MAP = {"0": None, "false": None, "no": None, "disabled": None,
                     "none": None, "null": None, "": None,
                     "1": "enabled", "true": "enabled", "yes": "enabled"}
    conn.row_factory = None

    mi_rows = conn.execute("SELECT model_key, thinking FROM model_info WHERE thinking IS NOT NULL AND typeof(thinking) = 'text'").fetchall()
    fixed = 0
    for mk, tv in mi_rows:
        key = str(tv).strip().lower()
        nv = _THINKING_MAP[key] if key in _THINKING_MAP else str(tv).strip() or None
        if nv is None:
            conn.execute("UPDATE model_info SET thinking = NULL WHERE model_key = ?", (mk,))
        else:
            conn.execute("UPDATE model_info SET thinking = ? WHERE model_key = ?", (nv, mk))
        fixed += 1
    if fixed:
        log.info("Normalized model_info.thinking: %d rows", fixed)

    pr_rows = conn.execute("SELECT rowid, thinking FROM probe_results WHERE thinking IS NOT NULL AND typeof(thinking) = 'text'").fetchall()
    fixed_pr = 0
    for rid, tv in pr_rows:
        nv = 1 if str(tv).lower() in ("1", "true", "yes") else 0
        conn.execute("UPDATE probe_results SET thinking = ? WHERE rowid = ?", (nv, rid))
        fixed_pr += 1
    if fixed_pr:
        log.info("Normalized probe_results.thinking: %d rows", fixed_pr)
    _set_marker(conn, _MARKER_THINKING_NORMALIZE)


def _migration_drop_ping_jitter(conn: sqlite3.Connection):
    """Drop the ping_jitter_ms column (PING system removed)."""
    try:
        conn.execute("SELECT ping_jitter_ms FROM test_results LIMIT 1")
    except sqlite3.OperationalError:
        return
    conn.execute("ALTER TABLE test_results DROP COLUMN ping_jitter_ms")
    log.info("Dropped ping_jitter_ms column from test_results")


def _migration_archived_flag(conn: sqlite3.Connection):
    """Add archived column to model_state for persistent archive state."""
    _migrate_columns(conn, "model_state",
                     [("archived", "INTEGER NOT NULL DEFAULT 0")])


def _migration_archived_by(conn: sqlite3.Connection):
    """Track archive source: 'manual' (models.yaml) vs 'auto' (auto-archive)."""
    _migrate_columns(conn, "model_state",
                     [("archived_by", "TEXT")])


def _migration_degraded_since(conn: sqlite3.Connection):
    """Persist the degradation/outage start time on model_state.

    It was in-memory only, so a restart re-derived it from the last benchmark -
    usually an earlier success - and a fresh outage looked hours old: startup
    auto-archive then archived the model immediately and pruned the failures
    that documented the outage.
    """
    _migrate_columns(conn, "model_state",
                     [("degraded_since", "REAL")])


def _migration_write_seq(conn: sqlite3.Connection):
    """Add the monotonic per-model writer sequence to model_state.

    ``upsert_model_state`` uses it to reject a stale snapshot that commits after
    a newer one (the batcher's capacity fallback used to invert that order).
    Existing rows start at 0; the cache seeds from the stored value at startup.
    The ALTER raises if it cannot be applied, which fails ``db.init`` loudly
    instead of running without the guard.
    """
    _migrate_columns(conn, "model_state",
                     [("write_seq", "INTEGER NOT NULL DEFAULT 0")])


def _migration_type_index_tiebreak(conn: sqlite3.Connection):
    """Give the per-type index the ``id DESC`` cursor tiebreak.

    v32 created ``(model_key, test_type, ts_epoch DESC)``; ``id`` was then the
    ascending implicit rowid, so SQLite could not serve the history cursor
    ``(ts_epoch DESC, id DESC)`` and fell back to the mixed index, reading every
    row of the other test type. The end-state owner (``db.ensure_type_index``)
    drops and recreates only when the shape differs, so a fresh database whose
    SCHEMA_SQL already created the 4-column index is not rebuilt.
    """
    from backend import db as db_module

    db_module.ensure_type_index(conn)


def _migration_cold_chunks(conn: sqlite3.Connection):
    """Create the folded-history chunk table (pure DDL).

    The cold tier keeps every stored field of every test result older than the
    raw window, compressed per (model, test_type, period). The DDL is owned by
    ``backend.coldstore`` so a fresh database (``db.SCHEMA_SQL``) and an
    upgraded one cannot disagree; there is no DML here, so the migration and
    its ledger row commit together like any other.
    """
    for statement in coldstore.COLD_CHUNKS_DDL:
        conn.execute(statement)


def _migration_last_result_id(conn: sqlite3.Connection):
    """Exact per-model replay watermark for the startup reconciler.

    ``updated_at`` is a wall-clock heuristic that a same-second write or a
    manual edit makes ambiguous. ``last_result_id`` is written in the same
    transaction as the result row and its state upsert, so the reconciler can
    trust the persisted status/degradation for a model whose watermark names
    the newest result and replay only the models that actually changed. A
    database migrated here has no watermark yet, so the first post-migration
    boot reconciles every model once (the full-repair path), which is exactly
    what the old unconditional replay did.
    """
    _migrate_columns(conn, "model_state", [("last_result_id", "INTEGER")])


def _migration_drop_unused_indexes_final(conn: sqlite3.Connection):
    """Drop every index the query plans never choose.

    The shared end-state set lives in ``db.UNUSED_INDEXES`` (also enforced on
    every boot by ``db.init``); this ledger entry records the drop so an older
    database converges even if a later boot is skipped.
    """
    from backend import db as db_module

    db_module.drop_unused_indexes(conn)


def _migration_prune_archived_trailing(conn: sqlite3.Connection):
    """One-shot: prune trailing failed test_results for already-archived models.

    Models archived before the prune-on-archive feature was added still
    have their final run of failures in test_results. This deletes every
    test_result after each archived model's last successful test and
    recomputes model_state. Runs before model_cache is populated, so the
    cache loads from already-pruned data.
    """
    conn.row_factory = sqlite3.Row
    archived = [r["model_key"] for r in conn.execute(
        "SELECT model_key FROM model_state WHERE archived = 1"
    ).fetchall()]
    if not archived:
        conn.row_factory = None
        return

    from backend.db import _recompute_model_state

    total_deleted = 0
    for mk in archived:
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
        if cur.rowcount:
            total_deleted += cur.rowcount
            _recompute_model_state(mk, conn)

    if total_deleted:
        log.info("Pruned %d trailing failure(s) for archived models", total_deleted)
    conn.row_factory = None


def _migration_query_indexes(conn: sqlite3.Connection):
    """Indexes for the query shapes used by startup and chart requests.

    ``(model_key, test_type, ts_epoch DESC)`` lets the per-type "latest row"
    and history queries evaluate test_type in the index instead of touching
    the table for every index entry. ``(model_key, ts_epoch)`` serves the
    ascending replay in reconcile_model_state without a temp B-tree sort.
    """
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_results_model_type_ts "
        "ON test_results (model_key, test_type, ts_epoch DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_results_model_ts_asc "
        "ON test_results (model_key, ts_epoch)"
    )


def _migration_drop_unused_indexes(conn: sqlite3.Connection):
    """Drop idx_results_provider_ts: no backend query filters or sorts by provider.

    test_results reads are keyed by model_key or ts_epoch; provider is only a
    stored denormalized column. The index cost writes without serving a plan.
    ``idx_results_model_ts_asc`` is retained because it supplies the ordered
    scan for reconcile_model_state's (model_key, ts_epoch, id) replay.
    """
    conn.execute("DROP INDEX IF EXISTS idx_results_provider_ts")


def _migration_model_info_price_bounds(conn: sqlite3.Connection):
    """Null every stored model_info price the canonical contract rejects.

    ``extract_model_info`` has bounded a price at ingestion since the
    per-million fix, but that rule only guarded new values: a row written
    before it kept its price forever, and a model the provider no longer lists
    is never refetched, so ``/api/model-info`` published it. The live database
    held ``Umans::umans-glm-5.2`` at 1,400,000 / 4,400,000 per million. The
    reader now drops such a value and warns; this migration removes it from the
    row so a later build that reads the column directly cannot republish it.

    Only price columns are touched, the predicate matches a value still outside
    its inclusive bound (so a re-run is a no-op), and the postcondition proves
    none remains before ``run_migrations`` records the version.
    """
    from backend import model_info

    columns = table_columns(conn, "model_info")
    bounds = [
        (key, low, high)
        for key, low, high in model_info.PRICE_BOUNDS
        if key in columns
    ]
    if not bounds:
        return

    nulled = 0
    for key, low, high in bounds:
        cursor = conn.execute(
            f"UPDATE model_info SET {key} = NULL "
            f"WHERE {key} IS NOT NULL AND NOT ({key} >= ? AND {key} <= ?)",
            (low, high),
        )
        nulled += cursor.rowcount
    if nulled:
        log.info("Repaired model_info: nulled %d out-of-bound price value(s)", nulled)

    remaining = [
        key for key, low, high in bounds
        if conn.execute(
            f"SELECT 1 FROM model_info WHERE {key} IS NOT NULL "
            f"AND NOT ({key} >= ? AND {key} <= ?) LIMIT 1",
            (low, high),
        ).fetchone()
    ]
    if remaining:
        message = (
            "model_info price-bound repair is incomplete; still out of bound: "
            + ", ".join(remaining)
        )
        log_error(message)
        raise RuntimeError(message)


def _migration_cold_decode_row_cap(conn: sqlite3.Connection):
    """Record the row ceiling each stored chunk was written under.

    A chunk encoded under a larger ``metrics.cold_fold_max_rows`` /
    ``testing.max_retries`` must stay readable after a legal reduction, so the
    ceiling becomes a property of the stored payload instead of a live-only
    decode bound. Existing rows have no recorded promise: they were written
    under this build's predecessor, whose live cap was at least ``row_count``,
    so backfilling from ``row_count`` is the smallest promise that decodes
    them exactly. The postcondition is checked before the ledger row commits.
    """
    _migrate_columns(conn, "cold_chunks",
                     [("decode_row_cap", "INTEGER NOT NULL DEFAULT 0")])
    # A pre-v42 chunk with more rows than the absolute ceiling cannot be
    # decoded within the container budget, and backfilling its promise would
    # only hide that. Refuse the migration before writing anything: the
    # version row stays uncommitted, so the operator can export/rebuild or
    # restore the pre-upgrade database and retry.
    largest = conn.execute(
        "SELECT MAX(row_count) FROM cold_chunks").fetchone()[0]
    if largest is not None and int(largest) > MAX_DECODE_ROWS:
        message = (
            f"cold_chunks contains a chunk with row_count {int(largest)}, "
            f"above the {MAX_DECODE_ROWS}-row absolute decode ceiling; "
            "migration v42 cannot record a row promise the container can "
            "decode. Export and rebuild the cold tier, or restore the "
            "pre-upgrade database"
        )
        log_error(message)
        raise RuntimeError(message)
    conn.execute(
        "UPDATE cold_chunks SET decode_row_cap = row_count "
        "WHERE decode_row_cap < row_count"
    )
    remaining = conn.execute(
        "SELECT COUNT(*) FROM cold_chunks WHERE decode_row_cap < row_count"
    ).fetchone()[0]
    if remaining:
        message = (
            "cold_chunks decode_row_cap backfill is incomplete; "
            f"{remaining} row(s) still declare less than row_count"
        )
        log_error(message)
        raise RuntimeError(message)


def _migration_cold_encoding_v2(conn: sqlite3.Connection):
    """Marker for the cold payload encoding change (no DDL, no data rewrite).

    New cold chunks are written as encoding version 2 (literal ``timestamp``
    and ``provider``); version-1 chunks stay readable forever. Each payload is
    self-describing through ``cold_chunks.encoding_version``, so nothing needs
    rewriting here. The ledger entry is the point: ``refuse_future_schema()``
    makes a build that predates v2 decode refuse this database at boot instead
    of answering 500s for every v2 chunk it cannot read.
    """
    del conn  # marker only: no schema or row change


def _migration_cold_retry_bounds(conn: sqlite3.Connection):
    """Record retry-attempt extents on chunks and mark legacy bounds incomplete.

    v43 chunk bounds cover final rows (``min_ts``/``max_ts``) and successful
    rows (``max_success_ts``) only. A failed retry outside its chunk period
    therefore has no extent, and a geometry-only whole-chunk delete can remove
    a legal row the retention/archive contract must keep. New chunks record
    ``min_retry_ts``/``max_retry_ts`` and ``bounds_version = 1``; an existing
    chunk stays at 0, which the destructive prunes read as "retry extents not
    recorded" and decode before deleting. A rewrite (retention trim, merge)
    upgrades it, so the decode cost is paid once per legacy chunk.
    """
    _migrate_columns(conn, "cold_chunks", [
        ("min_retry_ts", "REAL"),
        ("max_retry_ts", "REAL"),
        ("bounds_version", "INTEGER NOT NULL DEFAULT 0"),
    ])


_MIGRATIONS: list[tuple[int, str, object]] = [
    (1,  "test_type",                   _migration_test_type),
    (2,  "first_ts_epoch",             _migration_first_ts_epoch),
    (3,  "jitter_burst",               _migration_jitter_burst),
    (4,  "chunk_token_stats",          _migration_chunk_token_stats),
    (5,  "itl_reliable",               _migration_itl_reliable),
    (6,  "scores_stall_detail",        _migration_scores_stall_detail),
    (7,  "reliability_trends",         _migration_reliability_trends),
    (8,  "degraded_source",            _migration_degraded_source),
    (9,  "frame_batch_pct",            _migration_frame_batch_pct),
    (10, "effective_itl",              _migration_effective_itl),
    (11, "itl_renames",                _migration_itl_renames),
    (12, "model_info_metadata",        _migration_model_info_metadata),
    (13, "model_info_extra_rename",    _migration_model_info_extra_rename),
    (14, "model_info_supports_null",   _migration_model_info_supports_null),
    (15, "model_info_extended",        _migration_model_info_extended),
    (16, "model_info_license",         _migration_model_info_license),
    (17, "model_info_moe",             _migration_model_info_moe),
    (18, "model_info_structured_output", _migration_model_info_structured_output),
    (19, "model_info_moe_detail",      _migration_model_info_moe_detail),
    (20, "request_id",                 _migration_request_id),
    (21, "probe_results",              _migration_probe_results),
    (22, "probe_add_success",          _migration_probe_add_success),
    (23, "probe_fingerprint",          _migration_probe_fingerprint),
    (24, "model_info_fingerprint",     _migration_model_info_fingerprint),
    (25, "fingerprint_backfill",       _migration_fingerprint_backfill),
    (26, "fp_substructure",            _migration_fp_substructure),
    (27, "thinking_normalize",          _migration_thinking_normalize),
    (28, "drop_ping_jitter",            _migration_drop_ping_jitter),
    (29, "archived_flag",               _migration_archived_flag),
    (30, "prune_archived_trailing",     _migration_prune_archived_trailing),
    (31, "archived_by",                 _migration_archived_by),
    (32, "query_indexes",               _migration_query_indexes),
    (33, "drop_unused_indexes",         _migration_drop_unused_indexes),
    # v33 was shipped while SCHEMA_SQL still created the index on the next
    # boot, so a database that recorded v33 can carry the index again. This
    # re-asserts the end state for those databases; it is idempotent.
    (34, "drop_unused_indexes_again",   _migration_drop_unused_indexes),
    (35, "degraded_since",              _migration_degraded_since),
    (36, "write_seq",                   _migration_write_seq),
    (37, "drop_unused_indexes_final",   _migration_drop_unused_indexes_final),
    (38, "type_index_tiebreak",         _migration_type_index_tiebreak),
    (39, "last_result_id",              _migration_last_result_id),
    (40, "cold_chunks",                 _migration_cold_chunks),
    (41, "model_info_price_bounds",     _migration_model_info_price_bounds),
    (42, "cold_decode_row_cap",         _migration_cold_decode_row_cap),
    (43, "cold_encoding_v2",            _migration_cold_encoding_v2),
    (44, "cold_retry_bounds",           _migration_cold_retry_bounds),
]

_LATEST_VERSION = _MIGRATIONS[-1][0]


def refuse_future_schema(conn: sqlite3.Connection) -> None:
    """Refuse a ledger newer than this build supports, before any DML.

    One rule with three call sites: ``db.init()`` asks on a read-only probe
    before the layout conversion (a hot journal defers that probe to the
    write-capable open), ``db._connect_for_layout()`` asks again on the
    write-capable setup connection before ``converge_layout`` can rewrite the
    recovered file, and ``run_migrations()`` asks before it applies a pending
    migration. A database with no ledger table yet (fresh file, or a schema
    older than the ledger) has nothing to refuse.
    """
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return
        raise
    newest = (row[0] if row else None) or 0
    # A build must refuse a schema it predates, before any migration DML.
    # Downgrading is never safe to guess: a newer migration may have dropped or
    # renamed a column, changed a representation, or added invariants the old
    # code cannot maintain. The zero-touch updater restores only the image, so
    # this path is reachable across a rollback that crosses a migration.
    if newest > _LATEST_VERSION:
        raise RuntimeError(
            f"database schema v{newest} is newer than this build supports "
            f"(v{_LATEST_VERSION}); the database was migrated by a newer "
            "release - run that release, or restore a pre-upgrade backup"
        )


def run_migrations(conn: sqlite3.Connection):
    """Run all pending schema migrations in version order.

    Called from db.init() on the setup connection after SCHEMA_SQL has
    executed, so all tables/indexes exist (possibly without all columns
    on upgraded databases). Each migration and its schema_migrations row run
    in one BEGIN IMMEDIATE transaction: a crash can never apply the DML
    without recording the version (which would re-run it later).
    """
    conn.execute(_SCHEMA_MIGRATIONS_TABLE)
    conn.execute(_SCHEMA_MARKERS_TABLE)
    refuse_future_schema(conn)

    applied = {
        row[0] for row in
        conn.execute("SELECT version FROM schema_migrations").fetchall()
    }

    any_run = False
    for version, name, fn in _MIGRATIONS:
        if version in applied:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            fn(conn)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, time.time()),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        log.info("Schema migration v%d applied: %s", version, name)
        any_run = True

    if not any_run:
        log.info("Schema up to date (v%d)", _LATEST_VERSION)
