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
    MAX_REQUEST_ID_LEN,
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
# match its column's partition is dropped, never coerced. The text budgets are
# UTF-8 bytes, the same unit as the writer and the history admission owner.
_RESULT_TEXT_LIMITS = {
    "model_key": MAX_MODEL_KEY_LEN,
    "provider": MAX_PROVIDER_TEXT_LEN,
    "timestamp": 64,
    "finish_reason": 64,
    "degraded_reason": 64,
    "error": MAX_SINGLE_LINE_LEN,
    "test_type": 32,
    "request_id": MAX_REQUEST_ID_LEN,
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
# One upper bound for a served timestamp: SQLite stores an overflow literal
# (``9e999``) as a REAL ``Inf`` and a restore/import can carry it, so the type
# partition alone admits a value no reader can use. A real epoch is far below
# this bound (year ~31,700,000); the legacy ``0`` sentinel is handled
# separately by the retention predicate.
TS_EPOCH_MAX = 1_000_000_000_000_000.0


def usable_ts(value) -> bool:
    """True for a Python timestamp every reader may serve.

    The Python twin of ``_ts_epoch_sql_guard``: numeric (not bool), finite,
    non-negative, and below :data:`TS_EPOCH_MAX`. ``0`` is the legacy unknown
    sentinel and stays admissible; a non-finite REAL and an out-of-range value
    are not timestamps. Cold chunk metadata uses this same contract at its
    decode/summary boundary so a poisoned bound cannot reach the chart math.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        # Avoid float conversion for an arbitrary-precision integer an import
        # or bit rot can carry; the range test is exact.
        return 0 <= value < TS_EPOCH_MAX
    return math.isfinite(value) and 0 <= value < TS_EPOCH_MAX


def numeric_result_columns() -> frozenset[str]:
    """Every result column whose stored value must be numeric to aggregate.

    The read projection drops a wrong-typed value; the SQL chart readers need
    the same partition as a ``typeof`` guard, because SQLite coerces TEXT into
    ``AVG``/``MIN``/``MAX`` (and ``round()`` then raises). One owner for both.
    """
    return _RESULT_INT_COLUMNS | _RESULT_FLOAT_COLUMNS


def _ts_epoch_sql_guard(column: str) -> str:
    """The one usable-timestamp predicate (type, finiteness, range).

    ``0`` stays admissible: it is the legacy unknown-start sentinel, and rows
    an old writer stamped at 0 are still chartable at the zero bound. What the
    predicate rejects is a value no timestamp can be: a non-numeric cell, a
    negative epoch, or an overflow to REAL ``Inf``.
    """
    return (
        f"typeof({column}) IN {_NUMERIC_SQL_TYPES} "
        f"AND {column} >= 0 AND {column} < {TS_EPOCH_MAX:.0f}"
    )


def usable_ts_sql(column: str) -> str:
    """The SQL twin of :func:`usable_ts` for one stored timestamp column.

    Selection, the raw data-start scan, and the destructive cold prune all
    consume the same timestamp contract; each must reject the values the Python
    reader rejects (wrong type, negative, ``Inf``, out of range). They pass the
    column name, never a value, so this is the one SQL expression owner rather
    than a second predicate next to every caller.
    """
    return _ts_epoch_sql_guard(column)


def unservable_ts_sql() -> str:
    """Rows no reader can ever serve: wrong type, negative, or out of range.

    Retention uses this to reclaim imported/bit-rotted timestamps. The legacy
    ``ts_epoch = 0`` sentinel is deliberately *outside* the predicate: it is
    unknown, not poison, and an old row may legitimately carry it.
    """
    return (
        f"typeof(ts_epoch) NOT IN {_NUMERIC_SQL_TYPES} "
        f"OR ts_epoch < 0 OR ts_epoch >= {TS_EPOCH_MAX:.0f}"
    )


def numeric_sql_guard(column: str) -> str:
    """The SQL predicate for one numeric result column (owner-checked).

    Used in a chart reader's ``WHERE`` (for ``ts_epoch``) and inside the
    aggregate guard built by ``numeric_sql_value``. A timestamp additionally
    has to be finite and in range: SQLite stores an overflow literal as a REAL
    ``Inf``, which the type partition alone admits but no reader can use.
    """
    if column not in numeric_result_columns():
        raise ValueError(f"{column!r} is not a numeric result column")
    if column == "ts_epoch":
        return _ts_epoch_sql_guard(column)
    return f"typeof({column}) IN {_NUMERIC_SQL_TYPES}"


def numeric_sql_value(column: str) -> str:
    """SQL value of *column* when stored numeric, else NULL.

    Wrap it in whatever aggregate the reader needs - ``AVG(...)``, ``MIN``,
    ``MAX`` - so one bad cell is ignored instead of crashing or coercing the
    whole bucket.
    """
    return f"CASE WHEN {numeric_sql_guard(column)} THEN {column} END"


# Text retained in a cached/served row (``db._history_record`` keeps these two):
# a restored or legacy row can hold the pre-fix 2,048-byte error and 1,020-byte
# request_id, and SQLite materialises the full string before Python's read
# projection can clip it. One builder turns the same byte limits into a SELECT
# expression, so the loader never creates the long Python string at all.
_SQL_BOUNDED_TEXT_COLUMNS = frozenset(("error", "request_id"))


def bounded_text_sql(column: str) -> str:
    """SELECT expression for one retained text column, bounded in UTF-8 bytes.

    An overlong stored value is cut to ``limit // 4`` characters: UTF-8 uses at
    most four bytes per code point, so that prefix is at most ``limit`` bytes
    and never splits a code point. A value already inside the budget takes the
    ``ELSE`` branch untouched, so a legal new row is byte-identical to the
    column. The exact byte budget is still applied by ``_project_text`` on the
    result; this expression only stops SQLite from handing Python a legacy
    string the loader would immediately discard, which measured 484.1 MiB at
    the 93 x 720 shape even after the read clip became byte-based.
    """
    if column not in _SQL_BOUNDED_TEXT_COLUMNS:
        raise ValueError(f"{column!r} is not a retained result text column")
    limit = _RESULT_TEXT_LIMITS[column]
    return (
        f"CASE WHEN length(CAST({column} AS BLOB)) > {limit} "
        f"THEN substr({column}, 1, {limit // 4}) ELSE {column} END AS {column}"
    )


def sql_projection(columns) -> str:
    """A SELECT list that applies ``bounded_text_sql`` to every retained text column.

    The one joiner for both history read paths (the startup/RAM loader and the
    exactness history page), so a new read cannot select ``error`` or
    ``request_id`` unbounded by forgetting the expression.
    """
    return ", ".join(
        bounded_text_sql(column) if column in _SQL_BOUNDED_TEXT_COLUMNS else column
        for column in columns
    )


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
