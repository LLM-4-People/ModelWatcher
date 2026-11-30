"""Audit and probe result persistence operations.

Split from backend.db - audit_results and probe_results tables are a
self-contained concern. Imports the shared write connection and lock
from backend.db.
"""

import time

import orjson

import backend.db as db
from backend.state import MAX_PROBE_META_LEN, log

# ── Audit results ────────────────────────────────────────────────────────────

# Summary projection for history reads. ``suites_json`` is deliberately absent:
# one audit row can carry ~93 KB of eval JSON, and a 2000-row history request
# used to materialise hundreds of MB only to drop it at the API boundary.
_AUDIT_SUMMARY_COLUMNS = (
    "model_key", "ts_epoch", "passed", "total", "pass_rate", "success",
    "duration_ms", "error",
)
_AUDIT_SUMMARY_SELECT = ", ".join(_AUDIT_SUMMARY_COLUMNS)


def insert_audit_result(model_key: str, result: dict):
    """Insert an audit result row. Called via asyncio.to_thread.

    Uses the shared write transaction so a failed statement or commit cannot
    leave the connection's transaction open for the next unrelated writer to
    publish or discard these rows.
    """
    if db._write_conn is None:
        log.error("insert_audit_result: DB write connection is None - result DROPPED for %s", model_key)
        return
    suites_json = orjson.dumps(result.get("suites", [])).decode()
    with db._write_lock, db._write_transaction():
        db._execute_write(
            "INSERT INTO audit_results (model_key, ts_epoch, passed, total, pass_rate, success, duration_ms, error, suites_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (model_key, result["ts_epoch"],
             result.get("passed", 0), result.get("total", 0), result.get("pass_rate", 0.0),
             1 if result.get("success", False) else 0,
             result.get("duration_ms"), result.get("error"), suites_json),
        )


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


def get_latest_audit_results() -> dict[str, dict]:
    """Get the most recent audit result per model, full suites included.

    Ties on ``ts_epoch`` resolve to the newest id, matching
    ``db._load_all_last`` so the same rule picks the latest row everywhere.

    Winner selection runs over ``(model_key, id)`` only; the heavy
    ``suites_json`` blob is fetched afterwards for the winning ids, so it is
    read once per model instead of being carried through the window for every
    historical row (audit history is retained for the whole retention window).
    """
    with db._ReadConn() as conn:
        winners = conn.execute(
            "SELECT model_key, id FROM ("
            "SELECT model_key, id, ROW_NUMBER() OVER ("
            "PARTITION BY model_key ORDER BY ts_epoch DESC, id DESC"
            ") AS rn FROM audit_results) WHERE rn = 1"
        ).fetchall()
        if not winners:
            return {}
        ids = [row["id"] for row in winners]
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, {_AUDIT_SUMMARY_SELECT}, suites_json FROM audit_results "
            f"WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        return {r["model_key"]: _audit_row_to_dict(r) for r in rows}


def delete_old_audit_results(cutoff_epoch: float) -> int:
    """Delete live models' audit results older than cutoff. Returns count deleted.

    Archived models are retained history (db.NOT_ARCHIVED_SQL): the same
    exemption the test-result retention uses, so archiving preserves the whole
    record, not only one table.
    """
    if db._write_conn is None:
        return 0
    with db._write_lock, db._write_transaction():
        return db._execute_write(
            f"DELETE FROM audit_results WHERE ts_epoch < ? AND {db.NOT_ARCHIVED_SQL}",
            (cutoff_epoch,),
        ).rowcount


def _audit_row_to_dict(row) -> dict:
    """Convert an audit row; only attach suites when the query selected them."""
    d = dict(row)
    d.pop("id", None)
    if "success" in d and d["success"] is not None:
        d["success"] = bool(d["success"])
    if "suites_json" in d:
        sj = d.pop("suites_json")
        d["suites"] = orjson.loads(sj) if sj else []
    return {k: v for k, v in d.items() if v is not None}


# ── Probe results ──────────────────────────────────────────────────────────────

def _cap_meta(value):
    """Bound a provider-controlled string again at the persistence boundary.

    Probe extraction already truncates, but ``insert_probe_result`` is also
    called directly (startup replay, tests, future callers). A direct caller
    must not be able to store an unbounded provider string: it is retained for
    the whole retention window and repeated in every history response.
    """
    return value[:MAX_PROBE_META_LEN] if isinstance(value, str) else value


def _cap_meta_dict(meta):
    if not isinstance(meta, dict):
        return meta
    return {k: _cap_meta(v) for k, v in meta.items()}


def insert_probe_result(model_key: str, result: dict):
    """Insert a probe result row. Called via asyncio.to_thread.

    Uses the shared write transaction so a failed statement or commit cannot
    leave the connection's transaction open for the next unrelated writer to
    publish or discard this row.
    """
    if db._write_conn is None:
        log.error("insert_probe_result: DB write connection is None - result DROPPED for %s", model_key)
        return
    rm = result.get("response_meta")
    rm_json = orjson.dumps(_cap_meta_dict(rm)).decode() if rm else None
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


def get_latest_probe_results() -> dict[str, dict]:
    """Get the most recent probe result per model.

    Ties on ``ts_epoch`` resolve to the newest id, matching
    ``db._load_all_last`` so the same rule picks the latest row everywhere.
    """
    with db._ReadConn() as conn:
        rows = conn.execute(
            "SELECT * FROM ("
            "SELECT *, ROW_NUMBER() OVER ("
            "PARTITION BY model_key ORDER BY ts_epoch DESC, id DESC"
            ") AS rn FROM probe_results) WHERE rn = 1"
        ).fetchall()
        return {r["model_key"]: _probe_row_to_dict(r) for r in rows}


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


def delete_old_probe_results(cutoff_epoch: float) -> int:
    """Delete live models' probe results older than cutoff. Returns count deleted.

    Archived models keep their probe history too (db.NOT_ARCHIVED_SQL).
    """
    if db._write_conn is None:
        return 0
    with db._write_lock, db._write_transaction():
        return db._execute_write(
            f"DELETE FROM probe_results WHERE ts_epoch < ? AND {db.NOT_ARCHIVED_SQL}",
            (cutoff_epoch,),
        ).rowcount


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
