"""Audit and probe result persistence operations.

Split from backend.db - audit_results and probe_results tables are a
self-contained concern. Imports the shared write connection and lock
from backend.db.
"""

import threading
import time

import orjson

import backend.db as db
from backend.security import bound_provider_text, sanitize_json_text, single_line
from backend.state import MAX_PROBE_META_LEN, MAX_PROVIDER_TEXT_LEN, log

# A value that cannot be serialised/stored is row-specific: log it and let the
# caller's schedule advance (one unreadable audit must not re-dispatch every
# cycle). sqlite3 errors - locked, disk full, read-only - are environmental and
# must propagate so the scheduler retries instead of silently losing the row.
_DATA_SHAPED_EXCEPTIONS = (TypeError, ValueError, UnicodeError, OverflowError)


# ── Audit results ────────────────────────────────────────────────────────────

# Summary projection for history reads. ``suites_json`` is deliberately absent:
# one audit row can carry ~93 KB of eval JSON, and a 2000-row history request
# used to materialise hundreds of MB only to drop it at the API boundary.
_AUDIT_SUMMARY_COLUMNS = (
    "model_key", "ts_epoch", "passed", "total", "pass_rate", "success",
    "duration_ms", "error",
)
_AUDIT_SUMMARY_SELECT = ", ".join(_AUDIT_SUMMARY_COLUMNS)


def insert_audit_result(model_key: str, result: dict) -> bool:
    """Insert an audit result row. Called through ``db.run_write``.

    Uses the shared write transaction so a failed statement or commit cannot
    leave the connection's transaction open for the next unrelated writer to
    publish or discard these rows.

    ``suites`` carries provider-controlled eval response text. It is normalized
    in place before the write because the scheduler publishes this same dict to
    the WebSocket and the in-memory cache immediately after this call: the
    stored and served payload must be one sanitized object, not two spellings.

    Returns False for a row-specific failure (the payload itself could not be
    serialised) after logging it, so the caller's schedule still advances;
    environmental sqlite errors propagate so the run is retried.
    """
    if db._write_conn is None:
        log.error("insert_audit_result: DB write connection is None - result DROPPED for %s", model_key)
        return False
    suites = sanitize_json_text(result.get("suites", []), MAX_PROVIDER_TEXT_LEN)
    result["suites"] = suites
    raw_error = result.get("error")
    error = single_line(raw_error, MAX_PROVIDER_TEXT_LEN) if isinstance(raw_error, str) else None
    try:
        suites_json = orjson.dumps(suites).decode()
        with db._write_lock, db._write_transaction():
            db._execute_write(
                "INSERT INTO audit_results (model_key, ts_epoch, passed, total, pass_rate, success, duration_ms, error, suites_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (model_key, result["ts_epoch"],
                 result.get("passed", 0), result.get("total", 0), result.get("pass_rate", 0.0),
                 1 if result.get("success", False) else 0,
                 result.get("duration_ms"), error, suites_json),
            )
    except _DATA_SHAPED_EXCEPTIONS as e:
        log.error("insert_audit_result: %s payload is unstorable - row dropped (%s)",
                  model_key, type(e).__name__)
        return False
    return True


def get_audit_history(model_key: str, limit: int = 50, since: float | None = None) -> list[dict]:
    """Get audit result summaries for a model, oldest-first.

    Only summary columns are read, so the heavy ``suites_json`` blob is never
    materialised for history requests.
    """
    with db._ReadConn() as conn:
        conditions = ["model_key = ?"]
        params: list = [model_key]
        if since is not None:
            conditions.append("ts_epoch >= ?")
            params.append(since)
        where = " AND ".join(conditions)
        rows = conn.execute(
            f"SELECT {_AUDIT_SUMMARY_SELECT} FROM ("
            f"SELECT id, {_AUDIT_SUMMARY_SELECT} FROM audit_results WHERE {where} "
            f"ORDER BY ts_epoch DESC, id DESC LIMIT ?) "
            f"ORDER BY ts_epoch ASC, id ASC",
            (*params, limit),
        ).fetchall()
        return [_audit_row_to_dict(r) for r in rows]


def get_latest_audit_results(*, model_keys: set[str] | None = None,
                             conn=None) -> dict[str, dict]:
    """Get the most recent audit result per model, full suites included.

    Ties on ``ts_epoch`` resolve to the newest id, matching
    ``db._load_all_last`` so the same rule picks the latest row everywhere.

    Winner selection runs over ``(model_key, id)`` only; the heavy
    ``suites_json`` blob is fetched afterwards for the winning ids, so it is
    read once per model instead of being carried through the window for every
    historical row (audit history is retained for the whole retention window).

    ``model_keys`` is the bounded filter the hot-adoption owner passes (one
    key): it queries that key directly instead of scanning the fleet, so a
    hot add never pays the unfiltered window scan. ``None`` keeps the fleet
    loader used at boot and by diagnostics. ``conn`` lets a caller keep the
    read on a pinned snapshot.
    """
    def _read(c) -> dict[str, dict]:
        if model_keys is not None:
            keys = list(model_keys)
            if not keys:
                return {}
            rows = []
            for model_key in keys:
                row = c.execute(
                    f"SELECT id, {_AUDIT_SUMMARY_SELECT}, suites_json "
                    "FROM audit_results WHERE model_key = ? "
                    "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
                    (model_key,),
                ).fetchone()
                if row is not None:
                    rows.append(row)
            return {r["model_key"]: _audit_row_to_dict(r) for r in rows}
        winners = c.execute(
            "SELECT model_key, id FROM ("
            "SELECT model_key, id, ROW_NUMBER() OVER ("
            "PARTITION BY model_key ORDER BY ts_epoch DESC, id DESC"
            ") AS rn FROM audit_results) WHERE rn = 1"
        ).fetchall()
        if not winners:
            return {}
        ids = [row["id"] for row in winners]
        placeholders = ",".join("?" for _ in ids)
        rows = c.execute(
            f"SELECT id, {_AUDIT_SUMMARY_SELECT}, suites_json FROM audit_results "
            f"WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        return {r["model_key"]: _audit_row_to_dict(r) for r in rows}

    if conn is None:
        with db._ReadConn() as own:
            return _read(own)
    return _read(conn)


def _purge_rows(sql: str, params) -> dict:
    """Delete rows and return ``{"deleted": int, "models": set[str]}``.

    ``DELETE ... RETURNING model_key`` reports exactly which models lost a row
    in the same pass as the delete, so the caller can reconcile the cached
    latest slot without a second scan (SQLite 3.46 supports RETURNING).
    """
    rows = db._execute_write(sql, params).fetchall()
    return {
        "deleted": len(rows),
        "models": {row["model_key"] for row in rows if row["model_key"]},
    }


def _merge_purges(first: dict, second: dict) -> dict:
    return {
        "deleted": first["deleted"] + second["deleted"],
        "models": first["models"] | second["models"],
    }


def delete_old_audit_results(cutoff_epoch: float,
                             archived_cutoff_epoch: float | None = None) -> dict:
    """Delete live models' audit rows older than cutoff.

    Returns ``{"deleted": int, "models": set[str]}``. Live models lose rows
    older than ``cutoff_epoch``. Archived models are retained history
    (``db.NOT_ARCHIVED_SQL``) bounded by the same policy owner test results
    use: ``archived_cutoff_epoch=None`` resolves
    ``db.archived_retention_cutoff()``, which obeys
    ``metrics.archived_retention_days`` (``null`` keeps every archived row, a
    positive day count prunes past that bound). Pass an explicit epoch to
    override the policy for this call: rows older than it are deleted, so an
    epoch at or before the oldest archived row keeps every archived row for
    this pass, while a far-future epoch prunes all of them.
    """
    if db._write_conn is None:
        return {"deleted": 0, "models": set()}
    if archived_cutoff_epoch is None:
        archived_cutoff_epoch = db.archived_retention_cutoff()
    with db._write_lock, db._write_transaction():
        purged = _purge_rows(
            f"DELETE FROM audit_results WHERE ts_epoch < ? AND {db.NOT_ARCHIVED_SQL} "
            "RETURNING model_key",
            (cutoff_epoch,),
        )
        if archived_cutoff_epoch is not None:
            purged = _merge_purges(purged, _purge_rows(
                "DELETE FROM audit_results WHERE ts_epoch < ? AND model_key IN ("
                "  SELECT model_key FROM model_state "
                "  WHERE archived = 1 AND model_key IS NOT NULL) RETURNING model_key",
                (archived_cutoff_epoch,),
            ))
        return purged


def _audit_row_to_dict(row) -> dict:
    """Convert an audit row; only attach suites when the query selected them.

    ``suites_json`` is stored JSON that can arrive from an import or a damaged
    database, and the startup loader reads it for every model. An unguarded
    ``orjson.loads`` turned one malformed row into a boot refusal. A row that
    cannot be decoded (or whose ``suites`` is not the documented list) serves
    an empty suite list after one bounded log line, and the read re-applies the
    same shape/sanitisation rule the writer used so a non-list value or unsafe
    text is never published.
    """
    d = dict(row)
    d.pop("id", None)
    if "success" in d and d["success"] is not None:
        d["success"] = bool(d["success"])
    if "suites_json" in d:
        sj = d.pop("suites_json")
        d["suites"] = _stored_suites(sj, d.get("model_key"))
    return {k: v for k, v in d.items() if v is not None}


_SUITES_DECODE_LOGGED: set[tuple[str, str]] = set()
_SUITES_DECODE_LOCK = threading.Lock()


def _stored_suites(raw, model_key=None) -> list:
    """Read one stored ``suites_json`` value under the stored-JSON rule."""
    if not raw:
        return []
    try:
        parsed = orjson.loads(raw)
    except Exception as exc:
        _note_suites_drop("undecodable", model_key, exc)
        return []
    if not isinstance(parsed, list):
        _note_suites_drop("not a list", model_key, None)
        return []
    return sanitize_json_text(parsed, MAX_PROVIDER_TEXT_LEN)


def _note_suites_drop(cause: str, model_key, exc: Exception | None) -> None:
    """One line per cause per process: a page of bad rows is not a log flood."""
    key = (cause, str(model_key) if model_key is not None else "")
    with _SUITES_DECODE_LOCK:
        if key in _SUITES_DECODE_LOGGED or len(_SUITES_DECODE_LOGGED) >= 64:
            return
        _SUITES_DECODE_LOGGED.add(key)
    log.error(
        "Stored audit suites_json %s for model %s%s - serving an empty suite list",
        cause,
        single_line(str(model_key), MAX_PROVIDER_TEXT_LEN),
        f" ({type(exc).__name__})" if exc is not None else "",
    )


# ── Probe results ──────────────────────────────────────────────────────────────

def _cap_meta(value):
    """Bound and sanitize a provider-controlled string at the persistence boundary.

    Probe extraction already does this, but ``insert_probe_result`` is also
    called directly (startup replay, tests, future callers). A direct caller
    must not be able to store an unbounded or unstorable provider string: it is
    retained for the whole retention window, repeated in every history
    response, and would make sqlite3/orjson raise for every later write.
    """
    return bound_provider_text(value, MAX_PROBE_META_LEN)


def insert_probe_result(model_key: str, result: dict) -> bool:
    """Insert a probe result row. Called through ``db.run_write``.

    Uses the shared write transaction so a failed statement or commit cannot
    leave the connection's transaction open for the next unrelated writer to
    publish or discard this row.

    ``response_meta`` carries provider-controlled JSON (token counts, model
    names, fingerprints). It is normalized in place before the write because the
    scheduler publishes this same dict to the WebSocket and the in-memory cache
    immediately after this call: the stored and served payload must be one
    sanitized object, not two spellings. The write-back happens before the
    ``_write_conn`` check, so the contract also holds when the write is refused.

    Returns False for a row-specific failure (the payload itself could not be
    serialised) after logging it, so the caller's schedule still advances and
    the probe is not re-dispatched on every scheduler tick; environmental
    sqlite errors propagate so the run is retried.
    """
    rm = sanitize_json_text(result.get("response_meta"), MAX_PROBE_META_LEN)
    result["response_meta"] = rm
    if db._write_conn is None:
        log.error("insert_probe_result: DB write connection is None - result DROPPED for %s", model_key)
        return False
    try:
        # The same recursive shape rule as audit suites: response_meta is a
        # provider-controlled JSON object, so a nested surrogate, an integer
        # beyond int64, or an over-deep branch must not reach the TEXT column
        # (orjson would raise and the row, or the live broadcast, would be lost).
        rm_json = orjson.dumps(rm).decode() if rm else None
        with db._write_lock, db._write_transaction():
            db._execute_write(
                "INSERT INTO probe_results "
                "(model_key, ts_epoch, provider, success, supports_vision, supports_tools, "
                "supports_structured_output, supports_cache, thinking, reasoning_field, "
                "system_fingerprint, served_by, engine_version, tensor_parallel, served_model, "
                "quantization, fp_server, fp_features, "
                "error, duration_ms, response_meta) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (model_key, result.get("ts_epoch", time.time()),
                 _cap_meta(result.get("provider", "")),
                 1 if result.get("success") else 0,
                 1 if result.get("supports_vision") else (0 if result.get("supports_vision") is False else None),
                 1 if result.get("supports_tools") else (0 if result.get("supports_tools") is False else None),
                 1 if result.get("supports_structured_output") else (0 if result.get("supports_structured_output") is False else None),
                 1 if result.get("supports_cache") else (0 if result.get("supports_cache") is False else None),
                 1 if result.get("thinking") else (0 if result.get("thinking") is False else None),
                 _cap_meta(result.get("reasoning_field")),
                 _cap_meta(result.get("system_fingerprint")), _cap_meta(result.get("served_by")),
                 _cap_meta(result.get("engine_version")), _cap_meta(result.get("tensor_parallel")),
                 _cap_meta(result.get("served_model")),
                 _cap_meta(result.get("quantization")), _cap_meta(result.get("fp_server")),
                 _cap_meta(result.get("fp_features")),
                 _cap_meta(result.get("error")), result.get("duration_ms"), rm_json),
            )
    except _DATA_SHAPED_EXCEPTIONS as e:
        log.error("insert_probe_result: %s payload is unstorable - row dropped (%s)",
                  model_key, type(e).__name__)
        return False
    return True


def get_latest_probe_results(*, model_keys: set[str] | None = None,
                             conn=None) -> dict[str, dict]:
    """Get the most recent probe result per model.

    Ties on ``ts_epoch`` resolve to the newest id, matching
    ``db._load_all_last`` so the same rule picks the latest row everywhere.

    ``model_keys`` is the bounded one-key filter the hot-adoption owner uses;
    ``None`` keeps the fleet scan for boot and diagnostics. ``conn`` keeps the
    read on the caller's pinned snapshot.
    """
    def _read(c) -> dict[str, dict]:
        if model_keys is not None:
            keys = list(model_keys)
            if not keys:
                return {}
            rows = []
            for model_key in keys:
                row = c.execute(
                    "SELECT * FROM probe_results WHERE model_key = ? "
                    "ORDER BY ts_epoch DESC, id DESC LIMIT 1",
                    (model_key,),
                ).fetchone()
                if row is not None:
                    rows.append(row)
            return {r["model_key"]: _probe_row_to_dict(r) for r in rows}
        rows = c.execute(
            "SELECT * FROM ("
            "SELECT *, ROW_NUMBER() OVER ("
            "PARTITION BY model_key ORDER BY ts_epoch DESC, id DESC"
            ") AS rn FROM probe_results) WHERE rn = 1"
        ).fetchall()
        return {r["model_key"]: _probe_row_to_dict(r) for r in rows}

    if conn is None:
        with db._ReadConn() as own:
            return _read(own)
    return _read(conn)


def get_probe_history(model_key: str, limit: int = 20, since: float | None = None) -> list[dict]:
    """Get probe results for a model, oldest-first."""
    with db._ReadConn() as conn:
        conditions = ["model_key = ?"]
        params: list = [model_key]
        if since is not None:
            conditions.append("ts_epoch >= ?")
            params.append(since)
        where = " AND ".join(conditions)
        rows = conn.execute(
            f"SELECT * FROM (SELECT * FROM probe_results WHERE {where} "
            f"ORDER BY ts_epoch DESC, id DESC LIMIT ?) ORDER BY ts_epoch ASC, id ASC",
            (*params, limit),
        ).fetchall()
        return [_probe_row_to_dict(r) for r in rows]


def delete_old_probe_results(cutoff_epoch: float,
                             archived_cutoff_epoch: float | None = None) -> dict:
    """Delete live models' probe rows older than cutoff.

    Returns ``{"deleted": int, "models": set[str]}`` (the affected models come
    from ``DELETE ... RETURNING model_key`` in the same pass). Live models lose
    rows older than ``cutoff_epoch``. Archived models keep their probe history
    up to the configured ``metrics.archived_retention_days`` bound:
    ``archived_cutoff_epoch=None`` resolves that policy through
    ``db.archived_retention_cutoff()`` (``null`` keeps every archived row, a
    positive day count prunes past it). Pass an explicit epoch to override the
    policy for this call: rows older than it are deleted, so an epoch at or
    before the oldest archived row keeps every archived row for this pass,
    while a far-future epoch prunes all of them.
    """
    if db._write_conn is None:
        return {"deleted": 0, "models": set()}
    if archived_cutoff_epoch is None:
        archived_cutoff_epoch = db.archived_retention_cutoff()
    with db._write_lock, db._write_transaction():
        purged = _purge_rows(
            f"DELETE FROM probe_results WHERE ts_epoch < ? AND {db.NOT_ARCHIVED_SQL} "
            "RETURNING model_key",
            (cutoff_epoch,),
        )
        if archived_cutoff_epoch is not None:
            purged = _merge_purges(purged, _purge_rows(
                "DELETE FROM probe_results WHERE ts_epoch < ? AND model_key IN ("
                "  SELECT model_key FROM model_state "
                "  WHERE archived = 1 AND model_key IS NOT NULL) RETURNING model_key",
                (archived_cutoff_epoch,),
            ))
        return purged


def _probe_row_to_dict(row) -> dict:
    d = dict(row)
    d.pop("id", None)
    d.pop("rn", None)
    for k in ("success", "supports_vision", "supports_tools", "supports_structured_output", "supports_cache", "thinking"):
        if k in d and d[k] is not None:
            v = d[k]
            d[k] = bool(int(v)) if isinstance(v, str) else bool(v)
    rm = d.pop("response_meta", None)
    if rm:
        try:
            d["response_meta"] = orjson.loads(rm)
        except Exception:
            log.debug("Corrupt response_meta JSON in probe_results for %s", d.get("model_key", "?"))
    return {k: v for k, v in d.items() if v is not None}
