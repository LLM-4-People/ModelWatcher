"""Stored-row trust boundary: the column-type contract every read applies.

The module name sorts before ``db.py`` so the hot-reloaded checkout stays
importable at every step of a ``git pull`` (path order writes ``coltypes``
before its importer); see ``cold_db.py`` for the same rule.

The write path validates a record before it is stored (``streaming.normalize_result``),
but a database can also arrive from an import, a restore, or bit rot. This
module owns the read half: a column whose stored value is not the declared type
is dropped from the served row instead of being coerced (``bool("false")`` is
``True`` and ``round()`` on a string is a 500), text is single-lined and
bounded, and a non-finite number is never published. The first sighting of each
distinct cause logs one bounded line, so a page of poisoned rows cannot flood
the log.

``backend.db._row_to_dict()`` and ``backend.db._history_record()`` are the
callers: every history page, startup loader, live append, and cold-bridge read
passes through the projection. ``note_projection_drop()`` exposes the same
bounded registry for a value that cannot be decoded at all. The module imports
only ``state.py`` and ``security.py``, so it adds no cycle.
"""
import math
import threading

from backend.security import (
    MAX_SINGLE_LINE_LEN,
    bound_provider_text,
    single_line,
)
from backend.state import MAX_MODEL_KEY_LEN, MAX_PROVIDER_TEXT_LEN, log

# Columns that never leave the persistence layer: the traceback, SQLite
# rowid, the ROW_NUMBER artifact, and the internal trend map.
DB_INTERNAL_KEYS = frozenset(("error_trace", "id", "rn", "trends_json"))

# ── Type partitions ────────────────────────────────────────────────────────
#
# The read boundary's type contract for ``test_results``: a value that does not
# match its column's partition is dropped, never coerced.
_RESULT_TEXT_LIMITS = {
    "model_key": MAX_MODEL_KEY_LEN,
    "provider": MAX_PROVIDER_TEXT_LEN,
    "timestamp": 64,
    "finish_reason": 64,
    "degraded_reason": 64,
    "error": MAX_SINGLE_LINE_LEN,
    "test_type": 32,
    "request_id": 256,
}
_RESULT_INT_COLUMNS = frozenset((
    "token_count", "completion_tokens", "reasoning_tokens", "chunk_token_max",
    "stall_count", "hiccup_count", "retry_attempt", "retry_total",
    "retry_count", "stall_clusters", "burst_arrivals",
))
_RESULT_FLOAT_COLUMNS = frozenset((
    "ts_epoch", "ttft_ms", "tps", "tpot_ms", "total_latency_ms",
    "chunk_token_ratio", "chunk_token_cv", "raw_max_itl_ms",
    "raw_median_itl_ms", "raw_avg_itl_ms", "raw_p99_itl_ms",
    "effective_median_itl_ms", "effective_avg_itl_ms", "effective_p99_itl_ms",
    "effective_itl_tail_ratio", "network_rtt_ms", "thinking_duration_ms",
    "consistency_score", "speed_score", "stall_first_pct", "stall_last_pct",
    "stall_ratio", "network_jitter_ms", "burst_arrival_pct",
    "shrinkage_factor", "frame_batch_pct",
))
_RESULT_BOOL_COLUMNS = frozenset((
    "available", "success", "degraded", "itl_reliable",
    "effective_itl_tail_ratio_estimated",
))
# The one public numeric owner: the chart SQL readers must not repeat these
# column lists (a metric added here without its SQL guard would serve text as
# number again). ``_RESULT_FLOAT_COLUMNS`` includes ``ts_epoch``.
_NUMERIC_SQL_TYPES = "('integer', 'real')"


def numeric_result_columns() -> frozenset[str]:
    """Every result column whose stored value must be numeric to aggregate.

    The read projection drops a wrong-typed value; the SQL chart readers need
    the same partition as a ``typeof`` guard, because SQLite coerces TEXT into
    ``AVG``/``MIN``/``MAX`` (and ``round()`` then raises). One owner for both.
    """
    return _RESULT_INT_COLUMNS | _RESULT_FLOAT_COLUMNS


def numeric_sql_guard(column: str) -> str:
    """The SQL predicate for one numeric result column (owner-checked).

    Used in a chart reader's ``WHERE`` (for ``ts_epoch``) and inside the
    aggregate guard built by ``numeric_sql_value``.
    """
    if column not in numeric_result_columns():
        raise ValueError(f"{column!r} is not a numeric result column")
    return f"typeof({column}) IN {_NUMERIC_SQL_TYPES}"


def numeric_sql_value(column: str) -> str:
    """SQL value of *column* when stored numeric, else NULL.

    Wrap it in whatever aggregate the reader needs - ``AVG(...)``, ``MIN``,
    ``MAX`` - so one bad cell is ignored instead of crashing or coercing the
    whole bucket.
    """
    return f"CASE WHEN {numeric_sql_guard(column)} THEN {column} END"
# One bounded registry of drop causes: a page of 2000 poisoned rows must not
# produce 2000 log lines, but the first sighting of each cause is reported.
_MAX_PROJECTION_DROPS = 512
_projection_drops: set[tuple[str, str, str]] = set()
_projection_lock = threading.Lock()


def _note_projection_drop(column: str, value, expected: str) -> None:
    """Report one distinct dropped-field cause, never a per-row flood."""
    cause = (str(column), type(value).__name__, expected)
    with _projection_lock:
        if cause in _projection_drops:
            return
        if len(_projection_drops) >= _MAX_PROJECTION_DROPS:
            return
        _projection_drops.add(cause)
    log.warning(
        "Stored result field %s expected %s, got %s - dropped from the served row",
        single_line(str(column), 64), expected, type(value).__name__,
    )


def note_projection_drop(column: str, value, expected: str) -> None:
    """Report a dropped stored value from outside the type projection.

    ``_row_to_dict`` uses this when a JSON column cannot be decoded at all
    (rather than holding the wrong type). The cause still lands in the one
    bounded registry, so a page of poisoned rows yields one line instead of one
    traceback per row; the value itself is never logged.
    """
    _note_projection_drop(column, value, expected)


def _project_bool(column: str, value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    _note_projection_drop(column, value, "a boolean")
    return None


def _project_int(column: str, value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    _note_projection_drop(column, value, "an integer")
    return None


def _project_float(column: str, value):
    if (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value)):
        return value
    _note_projection_drop(column, value, "a finite number")
    return None


def _project_text(column: str, value):
    if not isinstance(value, str):
        _note_projection_drop(column, value, "text")
        return None
    text = bound_provider_text(value, _RESULT_TEXT_LIMITS[column])
    if not text and column in ("model_key", "provider", "test_type"):
        _note_projection_drop(column, value, "non-empty text")
        return None
    return text


def _project_json(column: str, value):
    if value is None:
        return None
    if not isinstance(value, list):
        _note_projection_drop(column, value, "a JSON list")
        return None
    if not all(isinstance(item, str) for item in value):
        _note_projection_drop(column, value, "a list of strings")
        return None
    # The writer stores metric names, but a restored row may carry any text.
    # This list is served in tooltips and notification bodies, so each item
    # obeys the same single-line rule as every other stored string.
    return [single_line(item, 64) for item in value]


def stored_record_projection(record: dict) -> dict:
    """Validate one stored result row before it leaves the database.

    The read half of the result contract. Each column is checked against the
    type its writer produces; a value that fails is dropped (never coerced) and
    the first sighting of that cause logs one bounded line. Unknown columns are
    legacy or future shape, so they keep only scalar JSON values with text
    sanitized - a container cannot leak through as a metric.
    """
    projected = {}
    for key, value in record.items():
        if key in DB_INTERNAL_KEYS:
            continue
        if value is None:
            projected[key] = None
        elif key == "critical_metrics":
            projected[key] = _project_json(key, value)
        elif key in _RESULT_BOOL_COLUMNS:
            projected[key] = _project_bool(key, value)
        elif key in _RESULT_INT_COLUMNS:
            projected[key] = _project_int(key, value)
        elif key in _RESULT_FLOAT_COLUMNS:
            projected[key] = _project_float(key, value)
        elif key in _RESULT_TEXT_LIMITS:
            projected[key] = _project_text(key, value)
        elif isinstance(value, (bool, int)) or (
                isinstance(value, float) and math.isfinite(value)):
            projected[key] = value
        elif isinstance(value, str):
            projected[key] = single_line(value, MAX_PROVIDER_TEXT_LEN)
        else:
            _note_projection_drop(key, value, "a finite JSON scalar")
    return projected
