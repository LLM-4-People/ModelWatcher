"""Cold chunk store: every folded test result, compressed without loss.

Rows older than ``metrics.raw_detail_window_seconds`` are folded out of
``test_results`` into one compressed chunk per ``(model_key, test_type,
period)``. The window is a fold frontier, not a reader guarantee: a period that
was due when selected stays folded if the window is raised later, and the
window-aware readers union raw rows with the chunks. The chunk keeps every
stored column and the row id (the history cursor identity).

Encoding version 2 stores ``timestamp`` and ``provider`` literally, so any
accepted timestamp spelling and any stored provider round-trip. Version 1
(legacy, read-only) omitted ``provider`` - derived from the model key the way
``db._record_to_row`` writes it - and spelled ``timestamp`` as ``_t``, a
microsecond delta from ``round(ts_epoch * 1_000_000)``.

This module owns the encoding, the decoded-chunk cache, and the DDL. It imports
``backend.state``, ``backend.coltypes`` (the shared stored-value contract),
stdlib, and ``orjson`` - the writer connection and lock are passed in by
``backend.db`` - so it adds no import edge and stays outside the database
layer's dependency cycle.

``encoding_version`` 2 payload (the only shape new chunks are written in)::

    {"v": 2, "cols": ["id", "model_key", ..., "timestamp", "provider"], ...}

``cols`` is the subset of ``("id", *_RESULT_COLUMNS)`` that has at least one
non-null value, plus ``timestamp`` and (when the stored table has it)
``provider`` always: both are exact stored values, not something derivable
from ``ts_epoch`` or the model key, so storing them literally is what makes the
fold total over an import.

``encoding_version`` 1 payload (legacy; still decoded byte-identically)::

    {"v": 1, "cols": ["id", "model_key", ..., "_t"], "rows": [[...], ...]}

``provider`` never appears and ``timestamp`` is spelled ``_t``, holding the
microsecond delta between the stored timestamp and
``round(ts_epoch * 1_000_000)``. That delta could only reproduce the canonical
``utc_now_iso()`` spelling, which is why any other accepted spelling was
permanently refused; no chunk is written in this shape any more, and a build
that predates v2 refuses the v43 schema marker at boot.
"""

import contextlib
import hashlib
import lzma
import math
import tempfile
import threading
import zlib
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

import orjson

import backend.state as st
from backend.coltypes import usable_ts, usable_ts_sql
from backend.state import c, parse_model_key, utc_now_iso

KIND_TEST_RESULT = "test_result"
# The payload version new chunks are written in. Version 2 stores ``timestamp``
# and ``provider`` literally; version 1 is legacy and read-only.
ENCODING_VERSION = 2
# Every payload version this build can decode. A chunk whose metadata names a
# version outside this tuple is refused (including a v2 chunk read by a build
# that predates it, which is why migration v43 records the format change).
SUPPORTED_ENCODING_VERSIONS = (1, 2)
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The one owner of the cold schema. ``db.SCHEMA_SQL`` embeds it for a fresh
# database and migration v40 executes it for an existing one, so the two can
# never drift.
COLD_CHUNKS_DDL = (
    """
CREATE TABLE IF NOT EXISTS cold_chunks (
    kind                TEXT NOT NULL,
    model_key           TEXT NOT NULL,
    test_type           TEXT NOT NULL,
    period_start        REAL NOT NULL,
    period_seconds      INTEGER NOT NULL,
    codec               TEXT NOT NULL,
    encoding_version    INTEGER NOT NULL,
    row_count           INTEGER NOT NULL,
    -- Row ceiling this payload was written under. A legal future reduction of
    -- metrics.cold_fold_max_rows / testing.max_retries must not make an intact
    -- chunk unreadable, so the decoder honours the larger of the live cap and
    -- this stored property. Backfilled from row_count by migration v42.
    decode_row_cap      INTEGER NOT NULL DEFAULT 0,
    min_ts              REAL,
    max_ts              REAL,
    -- Bounds over retry-attempt rows (ts only). NULL means the chunk proved it
    -- holds no retry row; a value its own period cannot prove is UNKNOWN and
    -- keeps the destructive prunes on the decode path. Legacy chunks carry
    -- bounds_version 0 so an absent value is "not recorded", never "none".
    min_retry_ts        REAL,
    max_retry_ts        REAL,
    -- 1 when every row shape's extent is recorded on this row. 0 is the v43
    -- legacy contract (finals + successes only): never delete from geometry.
    bounds_version      INTEGER NOT NULL DEFAULT 0,
    min_id              INTEGER NOT NULL,
    max_id              INTEGER NOT NULL,
    max_success_ts      REAL,
    payload_len         INTEGER NOT NULL,
    payload_sha256      BLOB NOT NULL,
    payload             BLOB NOT NULL,
    PRIMARY KEY (kind, model_key, test_type, period_start)
) WITHOUT ROWID
""",
    """
CREATE INDEX IF NOT EXISTS idx_cold_overlap
    ON cold_chunks (kind, model_key, test_type, max_ts)
""",
)
COLD_CHUNKS_SCHEMA = "".join(statement + ";" for statement in COLD_CHUNKS_DDL)

# Every stored column except the payload, in table order. ``overlapping_chunks``
# selects exactly this tuple, so a window decision (the whole-window row budget,
# the page budget) never materialises a payload it may not decode. The list is
# verified against ``PRAGMA table_info(cold_chunks)`` by
# ``scripts/tests/test_round26_cold_io.py``, because a column added to the DDL
# but not here would be silently absent from every selected chunk.
METADATA_COLUMNS = (
    "kind",
    "model_key",
    "test_type",
    "period_start",
    "period_seconds",
    "codec",
    "encoding_version",
    "row_count",
    "decode_row_cap",
    "min_ts",
    "max_ts",
    "min_retry_ts",
    "max_retry_ts",
    "bounds_version",
    "min_id",
    "max_id",
    "max_success_ts",
    "payload_len",
    "payload_sha256",
)

_CODECS = {
    "zlib": lambda data, level: zlib.compress(data, level),
    "lzma": lambda data, level: lzma.compress(data, preset=level),
}

# The decoder's pre-parse width budget per row: every text column is already
# bounded (``error`` 512, ``error_trace`` 2000, ``request_id`` 256,
# ``model_key`` 256, ``timestamp`` ~32, the rest are numbers), so a legitimate
# encoded row measures well under 4 KiB even with a full trace. The ceiling is
# deliberately generous; its only job is to bound a hostile expansion.
_DECODED_ROW_BYTES = 8 * 1024
# The read bridge binds decoded values into a table whose columns are
# SQLite INTEGERs; a Python int outside this range raises OverflowError at
# execute time, before the served-row projection can drop it.
_SQLITE_INT_MIN = -(2 ** 63)
_SQLITE_INT_MAX = 2 ** 63 - 1
# ``metrics.cold_fold_max_rows`` is document-owned; its floor is owned by
# ``state.COLD_FOLD_MAX_ROWS_FLOOR``. A process that decodes before config is
# loaded (a unit test calling this module directly) uses that floor instead of
# inventing a second default.
_ROW_CAP_FLOOR = st.COLD_FOLD_MAX_ROWS_FLOOR
# Absolute ceilings for the row property a stored chunk may declare. Even a
# hostile or corrupted ``decode_row_cap`` cannot raise the decode budget past
# these: at 8 KiB per row the byte ceiling bounds one decode to ~40 MB of
# declared width, and the row ceiling bounds the parsed/output dict count.
# ``state.MAX_DECODE_ROWS``/``MAX_DECODE_BYTES`` are the one owners; these
# aliases exist only for the module-local readers and the tests that import
# the private names.
_MAX_DECODE_ROWS = st.MAX_DECODE_ROWS
_MAX_DECODE_BYTES = st.MAX_DECODE_BYTES
_MAX_DECODE_STRINGS = st.MAX_DECODE_STRINGS
# The stored table's column count (``id`` plus ``_RESULT_COLUMNS``). A direct
# ``decode_chunk(meta, ())`` caller (the audit-style probes and unit tests)
# passes no table snapshot; the structural budget must not collapse to zero
# just because the caller could not name the width. Production always passes
# ``cold_columns()`` (53 today), and a future wider schema only enlarges the
# real width. Kept as a floor, not the measured width.
_DEFAULT_DOCUMENT_WIDTH = 53
# A linear find-based scanner yields JSON string spans without the regex
# engine's per-repetition backtracking state: a 7 MB legal trace of escaped
# quotes made the regex path allocate ~445 MB, while this scanner is O(1) in
# string length. Brackets/commas inside a text value cannot consume the
# structural budget; an unbalanced quote (invalid JSON) leaves the remainder
# counted as structure, which refuses rather than admits.
_BACKSLASH = 0x5C
# Metadata contract version. v1 records the retry extents (``min_retry_ts`` /
# ``max_retry_ts``) beside the final/success extents; v43 chunks (0) never
# recorded them, so their absent retry columns are unknown, not "no retries".
BOUNDS_VERSION = 1
# Every metadata column a chunk advertises, verified against the decoded rows.
_METADATA_FIELDS = (
    "row_count", "min_ts", "max_ts", "min_id", "max_id", "max_success_ts",
)
# The extents that only a bounds_version >= 1 chunk advertises.
_RETRY_METADATA_FIELDS = ("min_retry_ts", "max_retry_ts")
# The stored timestamp bounds. Every non-NULL value the chunk's own period
# cannot prove (wrong type, out of the served range, or outside
# ``[period_start, period_start + period_seconds)``) is advisory: the payload's
# rows are the truth. Readers decode against the period; the destructive prune
# fails closed. Only an absent (NULL) bound is a fact.
_TS_METADATA_FIELDS = (
    "min_ts", "max_ts", "max_success_ts", "min_retry_ts", "max_retry_ts",
)


def decoded_limits() -> tuple[int, int]:
    """``(row cap, decoded byte cap)`` for one chunk payload under live config.

    The row cap is the configured nominal ceiling times ``(1 + max_retries)``:
    retry attempts are stored rows too, and a health check on an outage path
    can contribute one row per attempt, so a legitimate period can exceed the
    validator's nominal ``period / health_interval`` estimate. The byte cap is
    the nominal ceiling times the schema's bounded row width. Both are clamped
    to the absolute container-safe ceilings: a document that skips the
    validator's live-cap check (folding disabled) must not hand a stored chunk
    an 8 GiB byte budget.

    Reads use :func:`chunk_limits` instead: the live value alone would make a
    legal reduction unread a chunk that was written under a larger ceiling.
    """
    try:
        nominal = int(c.cold_fold_max_rows)
    except (AttributeError, TypeError, ValueError):
        nominal = 0
    if nominal < 1:
        nominal = _ROW_CAP_FLOOR
    try:
        retries = int(c.max_retries)
    except (AttributeError, TypeError, ValueError):
        retries = 0
    return (
        min(nominal * (1 + max(0, retries)), _MAX_DECODE_ROWS),
        min(nominal * _DECODED_ROW_BYTES, _MAX_DECODE_BYTES),
    )


def stored_decode_row_cap(meta) -> int:
    """The validated row ceiling a chunk was written under (0 when absent).

    This is a stored property, not live configuration: a payload is always
    accompanied by the ceiling its writer promised, so lowering
    ``cold_fold_max_rows``/``max_retries`` never invalidates intact data. A
    value above the absolute ceiling is clamped, not corruption: an intact
    small chunk written under a since-lowered config (or a legacy 25k x 4
    deployment) must stay readable, and its own ``row_count`` is validated
    separately against the effective cap.
    """
    value = _get(meta, "decode_row_cap")
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ColdChunkCorrupt(
            f"chunk decode_row_cap {value!r} is not a non-negative integer")
    return min(value, _MAX_DECODE_ROWS)


def decoded_bytes_for_rows(row_count) -> int:
    """Worst-case decoded width of one chunk with ``row_count`` rows.

    The read admissions compare this against a per-operation byte term; the
    live configuration's fold cap is deliberately not consulted, because it
    describes what a future fold may write, not this chunk's rows. A forged or
    missing row count is treated as the absolute row ceiling, so admission
    stays conservative. The result is clamped to the decoder's actual absolute
    byte cap (``state.MAX_DECODE_BYTES``): a chunk can never advertise more
    decoded width than ``chunk_limits`` will admit.
    """
    try:
        count = int(row_count)
    except (TypeError, ValueError):
        count = _MAX_DECODE_ROWS
    if count <= 0:
        return 0
    return min(min(count, _MAX_DECODE_ROWS) * _DECODED_ROW_BYTES,
               _MAX_DECODE_BYTES)


def chunk_limits(meta) -> tuple[int, int]:
    """``(row cap, decoded byte cap)`` for one stored chunk.

    The effective row ceiling is the larger of the live cap and the chunk's
    own recorded ceiling, clamped to the absolute ceiling; the byte cap is
    that same row count times the bounded row width, clamped to the absolute
    byte ceiling. A legal config reduction therefore still reads every chunk
    written before it, while a forged stored promise cannot raise the parse
    budget past the container-safe bound.
    """
    live_rows, _ = decoded_limits()
    effective_rows = min(
        max(live_rows, stored_decode_row_cap(meta)), _MAX_DECODE_ROWS)
    return effective_rows, min(
        effective_rows * _DECODED_ROW_BYTES, _MAX_DECODE_BYTES)


class ColdStoreError(Exception):
    """Base class for every refusal this module raises."""


class ColdEncodingError(ColdStoreError):
    """A batch cannot be stored without loss; the rows must stay raw."""


class ColdVerifyError(ColdStoreError):
    """The decoded chunk does not reproduce the rows it was built from."""


class ColdChunkCorrupt(ColdStoreError):
    """A stored chunk cannot be decoded (digest, shape, or codec)."""


# ── Timestamp arithmetic (v1 decode only) ──────────────────────────────────


def _stamp_from_delta(ts_epoch, delta) -> str:
    """Reconstruct a v1 row's text through the one timestamp formatter.

    Version 1 never stored the text: it stored the microsecond delta from
    ``round(ts_epoch * 1e6)``, and decoding spells the instant through
    ``utc_now_iso()``. That is why only the canonical ``+00:00`` spelling ever
    survived a v1 round trip; version 2 stores the text literally and never
    calls this. The delta stays an integer exactly so the old payloads keep
    decoding byte for byte.
    """
    moment = _UNIX_EPOCH + timedelta(
        microseconds=round(ts_epoch * 1_000_000) + int(delta)
    )
    return utc_now_iso(moment)


# ── Encoding ───────────────────────────────────────────────────────────────


def period_start(epoch: float, period_seconds: int) -> float:
    """Start of the UTC-aligned period holding ``epoch`` (floor division)."""
    return float(math.floor(epoch / period_seconds) * period_seconds)


def _get(row, col):
    try:
        return row[col]
    except (IndexError, KeyError):
        return None


def _check_finite(rows, columns) -> None:
    """Refuse NaN/Infinity: ``orjson`` would silently publish them as null."""
    for row in rows:
        for col in columns:
            value = _get(row, col)
            if isinstance(value, float) and not math.isfinite(value):
                raise ColdEncodingError(
                    f"non-finite float in column {col} for id {_get(row, 'id')}"
                )
            if col == "ts_epoch" and value is not None and not usable_ts(value):
                raise ColdEncodingError(
                    f"timestamp outside the served range for id {_get(row, 'id')}"
                )


class _RowSummary:
    """Incremental form of :func:`summarize`.

    One owner for the metadata arithmetic: the streaming decoder updates this
    while yielding rows, so it can verify the chunk's claims without ever
    materialising the decoded list.
    """

    __slots__ = (
        "max_id", "max_retry_ts", "max_success_ts", "max_ts", "min_id",
        "min_retry_ts", "min_ts", "row_count",
    )

    def __init__(self):
        self.row_count = 0
        self.min_ts = None
        self.max_ts = None
        self.min_retry_ts = None
        self.max_retry_ts = None
        self.min_id = None
        self.max_id = None
        self.max_success_ts = None

    def add(self, row) -> None:
        self.row_count += 1
        row_id = _get(row, "id")
        if row_id is not None:
            self.min_id = row_id if self.min_id is None else min(
                self.min_id, row_id)
            self.max_id = row_id if self.max_id is None else max(
                self.max_id, row_id)
        ts = _get(row, "ts_epoch")
        if ts is None or not usable_ts(ts):
            return
        if _get(row, "available") and _get(row, "success"):
            self.max_success_ts = ts if self.max_success_ts is None else max(
                self.max_success_ts, ts)
        if _get(row, "retry_attempt") is None:
            self.min_ts = ts if self.min_ts is None else min(self.min_ts, ts)
            self.max_ts = ts if self.max_ts is None else max(self.max_ts, ts)
        else:
            # Retry attempts are excluded from min_ts/max_ts because the
            # bucketed readers filter them. The destructive prunes must still
            # prove every row's extent, so retries get their own owner fields.
            self.min_retry_ts = (
                ts if self.min_retry_ts is None else min(self.min_retry_ts, ts))
            self.max_retry_ts = (
                ts if self.max_retry_ts is None else max(self.max_retry_ts, ts))

    def as_dict(self) -> dict:
        return {
            "row_count": self.row_count,
            "min_ts": self.min_ts,
            "max_ts": self.max_ts,
            "min_retry_ts": self.min_retry_ts,
            "max_retry_ts": self.max_retry_ts,
            "bounds_version": BOUNDS_VERSION,
            "min_id": self.min_id,
            "max_id": self.max_id,
            "max_success_ts": self.max_success_ts,
        }


def summarize(rows, columns=None) -> dict:
    """Metadata a chunk advertises, computed from its rows.

    ``min_ts``/``max_ts`` cover final rows only: every bucketed reader, the
    chart range query, and the range/trend builders filter retry attempts, so
    the bounds describe exactly the rows those readers see. A chunk holding
    only retry rows therefore has NULL bounds while its period still bounds it.
    ``max_success_ts`` covers every reachable+successful row (retries
    included), which is the archive prune's cutoff definition. The id range
    spans every row. ``min_retry_ts``/``max_retry_ts`` cover retry-attempt
    rows, which no other timestamp bound covers; the destructive prunes need
    them to prove a chunk can be decided from geometry alone.
    """
    summary = _RowSummary()
    for row in rows:
        summary.add(row)
    return summary.as_dict()


def _check_literal_columns(rows, cols, model_key, test_type) -> None:
    """Refuse a row whose literal ``timestamp``/``provider`` cannot round-trip.

    Both are stored verbatim in a v2 payload and validated by the decoder, so
    checking them here names the field and the row id instead of surfacing as a
    round-trip mismatch after the whole chunk was built. ``provider`` may be
    NULL (a legacy/imported row); ``timestamp`` is ``NOT NULL`` in the schema
    and is required by the format.
    """
    for row in rows:
        stamp = _get(row, "timestamp")
        if not isinstance(stamp, str) or not stamp:
            raise ColdEncodingError(
                f"{model_key} {test_type} id={_get(row, 'id')}: timestamp is "
                f"not a non-empty string: {stamp!r}")
        if "provider" in cols:
            provider = _get(row, "provider")
            if provider is not None and not isinstance(provider, str):
                raise ColdEncodingError(
                    f"{model_key} {test_type} id={_get(row, 'id')}: provider "
                    f"is not a string: {provider!r}")


def _compress_stream(codec: str, level: int, source) -> tuple[bytes, bytes, int]:
    """Compress a seekable JSON file, hashing and counting it in one pass.

    Returns ``(payload, sha256_digest, raw_len)``. The raw document never has to
    be resident: the caller writes it to an anonymous temp file and this reads
    it in bounded blocks, so neither the row batch, the ``body`` list, nor the
    full uncompressed bytes coexist with the compressed payload.
    """
    digest = hashlib.sha256()
    compressor = (zlib.compressobj(level) if codec == "zlib"
                  else lzma.LZMACompressor(preset=level))
    payload = bytearray()
    total = 0
    source.seek(0)
    while True:
        block = source.read(1024 * 1024)
        if not block:
            break
        total += len(block)
        digest.update(block)
        payload += compressor.compress(block)
    payload += compressor.flush()
    return bytes(payload), digest.digest(), total


def _encode_raw_body(columns, cols, rows, codec: str, level: int) -> tuple:
    """Write the final v2 document to a temp file from full column-value rows.

    ``rows`` yields each row's array in ``columns`` order (a second pass over a
    re-openable source, or the spool of a one-shot iterable). This pass projects
    each array onto ``cols`` and writes the document incrementally; the
    compressed payload and one row array are the only live representations.
    """
    positions = [columns.index(col) for col in cols]
    with tempfile.TemporaryFile() as raw:
        raw.write(b'{"v":' + str(ENCODING_VERSION).encode()
                  + b',"cols":' + orjson.dumps(cols) + b',"rows":[')
        first = True
        for values in rows:
            selected = [values[index] for index in positions]
            if not first:
                raw.write(b",")
            raw.write(orjson.dumps(selected))
            first = False
        raw.write(b"]}")
        raw.flush()
        return _compress_stream(codec, level, raw)


def _row_reader(rows):
    """A re-openable row iterator for the two-pass encode, or ``None``.

    Production fold/merge sources and the test/API list form can be iterated
    twice; a caller's one-shot generator falls back to a disk spool instead of
    being materialised.
    """
    if isinstance(rows, ChunkRowSource):
        return rows.open
    if isinstance(rows, (list, tuple)):
        return lambda: iter(rows)
    return None


def _scan_rows(rows, columns, model_key: str, test_type: str):
    """Validate, summarise, and discover the payload columns in one pass."""
    used: set[str] = set()
    summary = _RowSummary()
    string_values = 0
    count = 0
    for row in rows:
        count += 1
        _check_finite((row,), columns)
        # The table's own provider column decides whether provider is an exact
        # stored value here; a column absent from the table is not required
        # (the v1 shape reconstructs it).
        _check_literal_columns((row,), columns, model_key, test_type)
        values = [_get(row, col) for col in columns]
        try:
            # Prove every value is encodable before the document pass writes
            # anything (a BLOB in a folded column is a refusal, not a crash).
            orjson.dumps(values)
        except (TypeError, ValueError, OverflowError, UnicodeError) as exc:
            raise ColdEncodingError(
                f"{model_key} {test_type}: a stored value cannot be encoded "
                f"({type(exc).__name__})") from exc
        string_values += sum(1 for value in values if isinstance(value, str))
        for col, value in zip(columns, values, strict=True):
            if value is not None:
                used.add(col)
        summary.add(row)
    return used, string_values, summary, count


def _column_values(rows, columns):
    """Yield each row's values in ``columns`` order (the document pass)."""
    for row in rows:
        yield [_get(row, col) for col in columns]


@contextlib.contextmanager
def _spooled_temp_file():
    """An anonymous temporary file whose lifetime the caller's stack owns."""
    with tempfile.TemporaryFile() as handle:
        yield handle


def _scan_spooled_rows(rows, columns, model_key, test_type, stack):
    """Spool a one-shot iterable to disk, scan it, and return its body rows."""
    spool = stack.enter_context(_spooled_temp_file())

    def spooled_rows():
        for row in rows:
            values = [_get(row, col) for col in columns]
            spool.write(orjson.dumps(values))
            spool.write(b"\n")
            yield row

    used, string_values, summary, count = _scan_rows(
        spooled_rows(), columns, model_key, test_type)
    spool.seek(0)
    return (used, string_values, summary, count,
            (orjson.loads(line) for line in spool))


def _checked_payload_columns(columns, used, string_values, model_key,
                             test_type) -> list[str]:
    """Pick the stored columns and refuse a document over the decode caps."""
    cols = [col for col in columns
            if col in ("timestamp", "provider") or col in used]
    if "timestamp" not in cols:
        raise ColdEncodingError(
            f"{model_key} {test_type}: the stored columns have no timestamp")
    # Same string count the reader's prescan will see: the three top-level
    # keys, every column name, and every stored string value. A chunk over
    # this cap would be refused on every decode, so never write it.
    string_values += 3 + len(cols)
    if string_values > _MAX_DECODE_STRINGS:
        raise ColdEncodingError(
            f"{model_key} {test_type}: {string_values} stored string "
            f"value(s) exceed the {_MAX_DECODE_STRINGS}-string cold-chunk "
            "cap; lower metrics.cold_fold_max_rows/testing.max_retries, "
            "shorten stored text, or reduce the period"
        )
    return cols


def encode_rows(rows, model_key: str, test_type: str, *, columns,
                codec: str, level: int, row_cap: int | None = None) -> dict:
    """Encode one chunk as a streamed document. Returns metadata plus payload.

    A stored value orjson cannot represent (a BLOB in a folded column from an
    import or a restored database) is a data-shaped refusal, not a bug in the
    fold: it becomes ``ColdEncodingError`` so the caller's per-group savepoint
    rolls back only that period and records a bounded refusal.

    The batch, the ``body`` list, and the full uncompressed document are never
    resident together. A re-openable source is scanned once (validate,
    summarise, discover the used columns) and written once directly to an
    anonymous temp file; the compressed payload and one row are the only live
    representations. A one-shot iterable is spooled to disk on the scan pass so
    it is never materialised in memory. One legal 20,000-row worst-text chunk
    used to add ~126 MiB VmHWM; it now measures ~54 MiB.

    ``row_cap`` is the promise a rewrite inherits (a merge or trim of an
    existing chunk), so a legal configuration reduction cannot make the
    rebuilt payload fail its own verification.
    """
    if codec not in _CODECS:
        raise ColdEncodingError(f"unknown codec {codec!r}")
    reader = _row_reader(rows)
    with contextlib.ExitStack() as stack:
        if reader is not None:
            used, string_values, summary, count = _scan_rows(
                reader(), columns, model_key, test_type)
            body_rows = _column_values(reader(), columns)
        else:
            (used, string_values, summary, count,
             body_rows) = _scan_spooled_rows(
                rows, columns, model_key, test_type, stack)
        if not count:
            raise ColdEncodingError("refusing to encode an empty chunk")
        cols = _checked_payload_columns(
            columns, used, string_values, model_key, test_type)
        try:
            payload, digest, raw_len = _encode_raw_body(
                columns, cols, body_rows, codec, level)
        except ColdEncodingError:
            raise
        except (TypeError, ValueError, OverflowError, UnicodeError) as exc:
            raise ColdEncodingError(
                f"{model_key} {test_type}: a stored value cannot be encoded "
                f"({type(exc).__name__})") from exc
    live_cap, _ = decoded_limits()
    # The promise this payload is readable under. A live configuration above
    # the absolute ceiling is still honoured at read time (the live cap
    # participates in the max), but the stored property itself never exceeds
    # the ceiling a corrupted value could abuse.
    promised = max(count, live_cap, int(row_cap or 0))
    stored_cap = min(_MAX_DECODE_ROWS, promised)
    # Write/read budget parity: the reader will refuse this exact payload
    # through chunk_limits(), so refuse to store it. Otherwise a live config
    # that admits N rows (e.g. 20,000 x three attempts = 60,000) could encode
    # a raw document over the 40,960,000-byte ceiling; the fold would report
    # success, but every read after a cache clear would refuse the chunk and
    # the raw rows are gone. One predicate, the same one the reader uses.
    effective_rows, byte_cap = chunk_limits({"decode_row_cap": stored_cap})
    if raw_len > byte_cap:
        raise ColdEncodingError(
            f"{model_key} {test_type}: encoded payload is {raw_len} byte(s), "
            f"over the {byte_cap}-byte cold-chunk cap for {effective_rows} "
            f"row(s) ({count} row(s) in this batch). Lower "
            "metrics.cold_fold_max_rows/testing.max_retries, shorten the "
            "chunk period, or reduce stored text"
        )
    return {
        "kind": KIND_TEST_RESULT,
        "model_key": model_key,
        "test_type": test_type,
        "codec": codec,
        "encoding_version": ENCODING_VERSION,
        "decode_row_cap": stored_cap,
        "payload_len": len(payload),
        "payload_sha256": digest,
        "payload": payload,
        **summary.as_dict(),
    }


def _inflate(codec: str, payload: bytes, cap: int) -> bytes:
    """Decompress with a hard output cap; refuse an over-cap or truncated stream.

    Plain ``zlib.decompress``/``lzma.decompress`` materialise the whole
    expansion before any check: a 156 KB lzma payload expanded to 1 GiB and
    allocated ~2.1 GiB of RSS, an OOM kill under the deployed 512 MB container.
    Both inflaters accept ``max_length``, so the output never grows past
    ``cap + 1`` bytes and the +1 is what proves the ceiling was crossed.
    """
    try:
        if codec == "zlib":
            inflater = zlib.decompressobj()
            raw = inflater.decompress(payload, cap + 1)
            pending = bool(inflater.unconsumed_tail)
        else:
            inflater = lzma.LZMADecompressor()
            raw = inflater.decompress(payload, max_length=cap + 1)
            # ``needs_input`` is False when the output limit stopped the
            # decoder with more expansion still pending.
            pending = not inflater.needs_input
    except (zlib.error, lzma.LZMAError, EOFError, ValueError) as exc:
        raise ColdChunkCorrupt(f"payload does not decompress as {codec}") from exc
    if len(raw) > cap or pending:
        raise ColdChunkCorrupt(
            f"decoded payload exceeds the {cap}-byte cold-chunk cap")
    if inflater.unused_data:
        raise ColdChunkCorrupt(
            f"payload has trailing bytes after the {codec} stream")
    if not inflater.eof:
        raise ColdChunkCorrupt(f"payload is a truncated {codec} stream")
    return raw


def _decompress(meta) -> bytes:
    """Decode one payload under the byte cap, length check, and digest."""
    codec = _get(meta, "codec")
    if codec not in _CODECS:
        raise ColdChunkCorrupt(f"unknown codec {codec!r}")
    payload = _get(meta, "payload")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ColdChunkCorrupt("payload is not a byte string")
    payload = bytes(payload)
    declared_len = _get(meta, "payload_len")
    if (isinstance(declared_len, bool) or not isinstance(declared_len, int)
            or declared_len != len(payload)):
        raise ColdChunkCorrupt(
            f"payload length {len(payload)} disagrees with payload_len "
            f"{declared_len!r}")
    _, byte_cap = chunk_limits(meta)
    if len(payload) > byte_cap:
        # Compressed data larger than its own decoded ceiling cannot be a
        # legitimate chunk; refuse before spending the inflate budget on it.
        raise ColdChunkCorrupt(
            f"payload is larger than its {byte_cap}-byte decoded cap")
    raw = _inflate(codec, payload, byte_cap)
    expected = _get(meta, "payload_sha256")
    if expected is None or hashlib.sha256(raw).digest() != bytes(expected):
        raise ColdChunkCorrupt("payload digest does not match the stored sha256")
    return raw


def _iter_json_string_spans(raw: bytes):
    """Yield ``(start, end)`` for every JSON string, in linear time/space.

    A quote closes a string only when it is preceded by an even number of
    backslashes; the inner ``find`` loop consumes escaped quotes without
    materialising a match object or a regex backtracking stack. An
    unterminated string ends the scan, leaving the tail as structure (which a
    valid payload never has and the caller's counts will refuse).
    """
    position = 0
    size = len(raw)
    while position < size:
        start = raw.find(b'"', position)
        if start < 0:
            return
        search = start + 1
        while True:
            end = raw.find(b'"', search)
            if end < 0:
                return
            back = end - 1
            while back >= search and raw[back] == _BACKSLASH:
                back -= 1
            if (end - 1 - back) % 2 == 0:
                yield start, end + 1
                position = end + 1
                break
            search = end + 1


def _structural_separator_budget(max_rows: int, width: int) -> int:
    """Maximum structural commas + openers a conforming document may hold.

    The encoded shape is fixed: an outer object with exactly three keys, a
    ``cols`` array, and a ``rows`` array of row arrays of scalars. For ``R``
    rows and ``W`` columns the exact maxima are ``R*W + W`` commas (two
    top-level, ``W-1`` between columns, ``R-1`` between rows, and ``R*(W-1)``
    inside rows) and ``R+2`` openers. Bounding their sum by ``R <= max_rows``
    gives this expression, which is at least the exact maximum for every
    ``W >= 1``; the ``4*W + 8`` term leaves room for the fixed overhead.
    """
    return max_rows * (width + 1) + 4 * width + 8


def _enforce_separator_budget(opens: int, commas: int, open_cap: int,
                              budget: int) -> None:
    if opens > open_cap:
        raise ColdChunkCorrupt(
            f"payload opens {opens} arrays, over the {open_cap}-container "
            "budget for its row cap")
    if opens + commas > budget:
        raise ColdChunkCorrupt(
            f"payload declares {opens + commas} commas/openers, over the "
            f"{budget}-separator budget for its row cap and column width")


def _structural_scan(raw: bytes, open_cap: int, budget: int) -> bytearray:
    """Copy the gaps between strings into a budget-bounded skeleton.

    The output is bounded by the separator budget, and the budget is enforced
    per gap so a hostile empty-string document stops after ~budget bytes
    instead of copying the whole payload or building per-string pieces.
    """
    stripped = bytearray()
    position = opens = commas = 0
    for strings, (start, end) in enumerate(
            _iter_json_string_spans(raw), 1):
        if strings > _MAX_DECODE_STRINGS:
            raise ColdChunkCorrupt(
                f"payload carries over {_MAX_DECODE_STRINGS} JSON string "
                "values, over the container-safe cold-chunk string budget; "
                "lower metrics.cold_fold_max_rows/testing.max_retries, "
                "shorten stored text, or reduce the period"
            )
        gap = raw[position:start]
        if len(gap) == 1:
            # The overwhelming majority of gaps are the single separator
            # between two values; avoid two C-call dispatch costs per gap.
            if gap == b",":
                commas += 1
            elif gap == b"[":
                opens += 1
        elif gap:
            opens += gap.count(b"[")
            commas += gap.count(b",")
        if opens > open_cap or opens + commas > budget:
            _enforce_separator_budget(opens, commas, open_cap, budget)
        stripped += gap
        position = end
    tail = raw[position:]
    if tail:
        opens += tail.count(b"[")
        commas += tail.count(b",")
    _enforce_separator_budget(opens, commas, open_cap, budget)
    stripped += tail
    return stripped


def _prescan_document(raw: bytes, meta, columns) -> None:
    """Refuse an oversized JSON shape before ``orjson`` builds its node graph.

    The byte cap bounds inflated bytes, not the parsed representation: a
    38 MiB array of zeros parses to a ~533 MiB Python list, one row can carry
    millions of empty strings, and a small object can declare a million row
    dicts. The document shape is fixed (``{"v", "cols", "rows"}``), so a
    byte-level scan can prove a document cannot fit the row/width budget
    without copying the payload: strings are skipped with a linear find-based
    scanner and the structural bytes in each gap are counted by ranged
    ``bytes.count`` calls.

    Outside strings the grammar is exact: one outer ``{`` and ``}``, and
    exactly three ``:`` for the three top-level keys. Any extra key or nested
    object changes those counts (a brace or colon inside a string can only
    raise the raw counts), so the raw fast path may accept without scanning
    only when every count is already exact. Commas/openers inside strings can
    only lower the structural counts, so a raw count within the separator
    budget is a sound fast accept too.
    """
    head = raw.lstrip()[:1]
    if head != b"{":
        raise ColdChunkCorrupt(
            f"payload document starts with {head!r}, not a JSON object")
    row_cap, _ = chunk_limits(meta)
    width = max(len(columns), _DEFAULT_DOCUMENT_WIDTH)
    open_cap = row_cap + 2
    budget = _structural_separator_budget(row_cap, width)

    # A brace or colon inside a string would push the raw count above the
    # structural minimum, so exact raw counts prove there are none; commas and
    # openers inside strings can only lower the structural count.
    if (raw.count(b"{") == 1 and raw.count(b"}") == 1
            and raw.count(b":") == 3
            and raw.count(b"[") <= open_cap
            and raw.count(b",") + raw.count(b"[") <= budget
            # Every JSON string has two quotes, so this cheap screen cannot
            # undercount; a long trace with many escaped quotes falls through
            # to the streaming string-span scan, which counts actual strings.
            and raw.count(b'"') <= 2 * _MAX_DECODE_STRINGS):
        return
    stripped = _structural_scan(raw, open_cap, budget)
    braces = (stripped.count(b"{"), stripped.count(b"}"),
              stripped.count(b":"))
    if braces != (1, 1, 3):
        raise ColdChunkCorrupt(
            "payload is not exactly one {v, cols, rows} object: "
            f"{braces[0]}/{braces[1]}/{braces[2]} braces/colons")


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    return (not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value))


# The three states of one stored chunk timestamp bound. ``NULL`` means the
# summary recorded no row for that field (absent); a value that is a served
# timestamp **and** lies inside the chunk's own period is an exact fact
# (known); any other non-NULL value - a TEXT cell, a negative epoch, a
# non-finite REAL, or a usable epoch outside ``[period_start,
# period_start + period_seconds)`` - cannot be proved by this chunk and is
# unknown. Readers must decode an unknown bound against the period instead of
# treating it as a real fact or as "no rows"; the destructive prune fails
# closed on it.
BOUND_ABSENT = "absent"
BOUND_KNOWN = "known"
BOUND_UNKNOWN = "unknown"


def bound_state(value, period_start, period_seconds) -> str:
    """Classify one stored cold bound into the absent/known/unknown contract.

    One owner for the timestamp-bound contract. A bound is KNOWN only when it
    is a served timestamp **and** the chunk's own period can contain it. The
    legacy ``0`` sentinel and a positive value below ``period_start`` are
    usable numbers but not facts about this chunk: a modern period cannot
    contain epoch 0, and a bound before the period's first row is impossible.
    Treating either as KNOWN let the archive prune use it as a cutoff and
    delete the readable chunk.
    """
    if value is None:
        return BOUND_ABSENT
    if not usable_ts(value):
        return BOUND_UNKNOWN
    if not (_is_number(period_start) and _is_int(period_seconds)
            and period_seconds > 0):
        # A caller without a provable period cannot promote the value to a
        # fact; fail closed and let the reader decode the payload.
        return BOUND_UNKNOWN
    if not (period_start <= value < period_start + period_seconds):
        return BOUND_UNKNOWN
    return BOUND_KNOWN


def chunk_bound_state(meta, field: str) -> str:
    """The period-aware state of one chunk's stored timestamp bound."""
    return bound_state(
        _get(meta, field), _get(meta, "period_start"),
        _get(meta, "period_seconds"))


def chunk_bounds_version(meta) -> int:
    """One chunk's metadata contract version; a malformed cell is 0.

    A v43 row has no column (0). A wrong-typed value cannot prove the retry
    extents either, so it reads as 0 and the destructive prunes decode.
    """
    value = _get(meta, "bounds_version")
    return value if _is_int(value) else 0


def _outside_period_sql(column: str) -> str:
    """SQL: a usable bound its own chunk period cannot contain.

    The one SQL twin of the period half of :func:`bound_state`. It is only
    true for a non-NULL, in-range number; a wrong-typed/negative/non-finite
    value is already UNKNOWN through ``usable_ts_sql``.
    """
    return (f"({usable_ts_sql(column)} AND ({column} < period_start "
            f"OR {column} >= period_start + period_seconds))")


def unknown_bound_sql(column: str) -> str:
    """SQL predicate for the UNKNOWN state of one stored bound.

    The SQL twin of ``chunk_bound_state(...) == BOUND_UNKNOWN``: unusable or
    outside the chunk's own period. The destructive archive prune uses it to
    fail closed without decoding every chunk's payload; readers use
    ``chunk_bound_state`` so a non-NULL advisory bound is decoded rather than
    skipped.
    """
    return (f"{column} IS NOT NULL AND (NOT ({usable_ts_sql(column)}) "
            f"OR {_outside_period_sql(column)})")


def period_label(value) -> str:
    """One bounded, single-line spelling of a period for logs and reports.

    Metadata is read from disk and may be text where a number is expected.
    A formatter must never raise on the corrupt value it is reporting: a
    numeric period keeps the operator's familiar integer spelling, and any
    other value is rendered through a bounded ``repr``.
    """
    if _is_number(value):
        return f"{value:.0f}"
    text = "".join(repr(value).split())
    return text[:64]


def validate_chunk_geometry(meta) -> None:
    """Validate the stored chunk geometry before any caller does arithmetic.

    Every window/retention/newest decision trusts these columns; a TEXT
    period or row count used to skip ``_verify_metadata``'s numeric guard and
    then crash history, charts, boot, quarantine, or the retention purge with
    a raw ``TypeError``/``ValueError`` instead of the designed
    ``ColdChunkCorrupt``. Optional columns are allowed to be absent (a
    metadata-only selection may not fetch them) but must be the right type
    when present.
    """
    period_start = _get(meta, "period_start")
    if period_start is not None and not _is_number(period_start):
        raise ColdChunkCorrupt(
            f"chunk period_start {period_start!r} is not a finite number")
    period_seconds = _get(meta, "period_seconds")
    if period_seconds is not None and (
            not _is_int(period_seconds) or period_seconds <= 0):
        raise ColdChunkCorrupt(
            f"chunk period_seconds {period_seconds!r} is not a positive "
            "integer")
    row_count = _get(meta, "row_count")
    if row_count is not None and (not _is_int(row_count) or row_count < 0):
        raise ColdChunkCorrupt(
            f"chunk row_count {row_count!r} is not a non-negative integer")
    # Timestamp bounds are advisory metadata, never chunk geometry: the
    # payload's rows are the truth and the readers decode them. A wrong type,
    # an out-of-range number, and a usable value outside this chunk's own
    # period all classify as UNKNOWN (``chunk_bound_state``); refusing here
    # hid a readable chunk from every window. Only the period/row-count/id
    # geometry below is strict.
    for field in ("min_id", "max_id"):
        value = _get(meta, field)
        if value is not None and not _is_int(value):
            raise ColdChunkCorrupt(
                f"chunk {field} {value!r} is not an integer or null")


def _same_metadata(left, right) -> bool:
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    return left == right


def _validate_document_header(payload_version, cols, columns, version) -> None:
    """Validate the payload's version and column set (shared by both forms).

    The document's own ``v`` must agree with the chunk metadata's
    ``encoding_version``: a payload rewritten into another version without its
    row metadata is ambiguous, and the two must never be read as a mixture.
    The column rules are per version: v1 spells the timestamp as ``_t`` and
    reconstructs ``provider``; v2 stores both literally and requires
    ``provider`` in the payload whenever the table snapshot owns the column.
    """
    if not _is_int(payload_version):
        raise ColdChunkCorrupt(
            f"payload version {payload_version!r} is not an integer")
    if payload_version != version:
        raise ColdChunkCorrupt(
            f"payload version {payload_version!r} disagrees with the chunk "
            f"metadata ({version!r})")
    if not isinstance(cols, list) or not cols:
        raise ColdChunkCorrupt("payload columns are missing")
    known = set(columns) | {"_t"}
    for col in cols:
        if not isinstance(col, str) or col not in known:
            raise ColdChunkCorrupt(f"payload names an unknown column {col!r}")
    if len(set(cols)) != len(cols):
        raise ColdChunkCorrupt("payload repeats a column name")
    if "id" not in cols:
        raise ColdChunkCorrupt("payload columns are missing the row id")
    if version == 1:
        if "_t" not in cols:
            raise ColdChunkCorrupt(
                "payload columns are missing the timestamp delta")
        if "provider" in cols or "timestamp" in cols:
            raise ColdChunkCorrupt(
                "payload carries a column the encoding reconstructs")
    else:
        if "timestamp" not in cols:
            raise ColdChunkCorrupt(
                "payload columns are missing the stored timestamp")
        if "_t" in cols:
            raise ColdChunkCorrupt(
                "payload carries a v1 timestamp delta in a v2 document")
        if "provider" in columns and "provider" not in cols:
            # A conforming v2 encoder always emits the column when the table
            # owns it (even when every value is NULL), so an omission is a
            # forged payload: decoding it would silently fall back to the
            # provider derived from the model key. A legacy table without the
            # column legitimately omits it and must still round-trip.
            raise ColdChunkCorrupt(
                "payload columns are missing the stored provider")


def _document_rows(document, columns, meta, version) -> tuple[list, list]:
    """Validate the payload's outer shape and return ``(cols, raw_rows)``."""
    if not isinstance(document, dict):
        raise ColdChunkCorrupt(
            f"payload document is a {type(document).__name__}, not an object")
    payload_version = document.get("v")
    cols = document.get("cols")
    _validate_document_header(payload_version, cols, columns, version)
    raw_rows = document.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ColdChunkCorrupt("payload rows are missing")
    row_cap, _ = chunk_limits(meta)
    if len(raw_rows) > row_cap:
        raise ColdChunkCorrupt(
            f"payload row count {len(raw_rows)} exceeds the {row_cap} row cap")
    return cols, raw_rows


def _decode_row(values, cols, columns, model_key, test_type, provider,
                version) -> dict:
    """Validate one row's width, values, and identity, and build its dict."""
    if not isinstance(values, list):
        raise ColdChunkCorrupt(
            f"payload row is a {type(values).__name__}, not a list")
    if len(values) != len(cols):
        raise ColdChunkCorrupt(
            f"row width {len(values)} disagrees with {len(cols)} columns")
    stored = dict.fromkeys(columns)
    stored["model_key"] = model_key
    if "provider" in columns:
        # Only a table that owns the column gets the key. Deriving it for a
        # table without ``provider`` used to add a field the raw row never had,
        # so ``encode_verified(project=db._row_to_dict)`` refused the group.
        stored["provider"] = provider
    stored["test_type"] = test_type
    delta = None
    timestamp = None
    literal_provider = None
    provider_carried = "provider" in cols
    for col, value in zip(cols, values, strict=True):
        if isinstance(value, (list, dict)):
            # Every stored column is a SQLite scalar (or NULL); the cold read
            # bridge binds these values straight into the table's column
            # types. A container is not bindable, so a digest-valid payload
            # carrying one used to raise sqlite3.ProgrammingError from a read
            # path that only catches ColdStoreError.
            raise ColdChunkCorrupt(
                f"payload column {col!r} carries a {type(value).__name__}, "
                "not a stored scalar")
        if (isinstance(value, int) and not isinstance(value, bool)
                and not (_SQLITE_INT_MIN <= value <= _SQLITE_INT_MAX)):
            # SQLite INTEGER is signed 64-bit (a REAL can hold a larger float,
            # but a Python int in this range is not bindable at all).
            raise ColdChunkCorrupt(
                f"payload column {col!r} integer is outside the SQLite range")
        if col == "_t":
            if not _is_int(value):
                raise ColdChunkCorrupt("timestamp delta is not an integer")
            delta = value
        elif col == "timestamp":
            if not isinstance(value, str) or not value:
                raise ColdChunkCorrupt(
                    "payload timestamp is not a non-empty string")
            timestamp = value
        elif col == "provider":
            if value is not None and not isinstance(value, str):
                raise ColdChunkCorrupt("payload provider is not a string")
            literal_provider = value
        elif col == "model_key":
            if value != model_key:
                raise ColdChunkCorrupt(
                    "payload model_key disagrees with the chunk key")
        elif col == "test_type":
            if value != test_type:
                raise ColdChunkCorrupt(
                    "payload test_type disagrees with the chunk metadata")
        elif col == "id":
            if not _is_int(value):
                raise ColdChunkCorrupt("row id is not an integer")
            stored["id"] = value
        elif col == "ts_epoch":
            if not usable_ts(value):
                raise ColdChunkCorrupt("row ts_epoch is not a served timestamp")
            stored["ts_epoch"] = value
        else:
            stored[col] = value
    if stored.get("ts_epoch") is None:
        raise ColdChunkCorrupt("row is missing its timestamp")
    if version == 1:
        if delta is None:
            raise ColdChunkCorrupt("row is missing its timestamp delta")
        stored["timestamp"] = _stamp_from_delta(stored["ts_epoch"], delta)
    else:
        if timestamp is None:
            raise ColdChunkCorrupt("row is missing its stored timestamp")
        stored["timestamp"] = timestamp
        if provider_carried:
            stored["provider"] = literal_provider
    return stored


def _verify_summary(meta, summary) -> None:
    """Recompute every metadata claim from an accumulated row summary.

    The readers that trust these columns (chart range edges, the archive prune
    cutoff, the newest-slot loaders) never see the payload, so a KNOWN or
    ABSENT bound must agree with the decoded rows here, where a tolerant path
    can quarantine it and an exactness path can raise. A UNKNOWN timestamp
    bound is advisory and is not compared: the payload is the truth. The
    retry extents are compared only for a ``bounds_version >= 1`` chunk; a
    legacy row never recorded them, so its absent columns are not a claim.
    """
    for field in _METADATA_FIELDS:
        stored = _get(meta, field)
        if (field in _TS_METADATA_FIELDS
                and chunk_bound_state(meta, field) == BOUND_UNKNOWN):
            # An advisory timestamp bound (wrong type, out-of-range, or
            # outside this chunk's own period) is not a claim to compare: the
            # payload's rows are what every reader serves. An absent bound is
            # still a fact ("no row of that kind") and must match the decoded
            # summary exactly.
            continue
        if not _same_metadata(stored, summary[field]):
            raise ColdChunkCorrupt(
                f"chunk metadata {field}={_get(meta, field)!r} disagrees "
                f"with the decoded rows ({summary[field]!r})")
    if chunk_bounds_version(meta) >= BOUNDS_VERSION:
        # A legacy v43 row never recorded the retry extents: comparing its
        # absent columns to the payload would quarantine every old chunk. A
        # v1 row must prove them (in-period or genuinely absent).
        for field in _RETRY_METADATA_FIELDS:
            if chunk_bound_state(meta, field) == BOUND_UNKNOWN:
                continue
            if not _same_metadata(_get(meta, field), summary[field]):
                raise ColdChunkCorrupt(
                    f"chunk metadata {field}={_get(meta, field)!r} disagrees "
                    f"with the decoded rows ({summary[field]!r})")
    min_ts, max_ts = summary["min_ts"], summary["max_ts"]
    if min_ts is not None and max_ts is not None and min_ts > max_ts:
        raise ColdChunkCorrupt("chunk min_ts is after max_ts")


def _verify_metadata(meta, rows) -> None:
    """Verify metadata against a materialised row list (the list-form path)."""
    _verify_summary(meta, summarize(rows))


def _iter_validated_rows(cols, raw_rows, meta, columns, version, *,
                         row_cap: int | None = None):
    """Decode and validate one document's rows, one row dict at a time.

    Shared by the materialised (``orjson`` object) and streamed (byte-span)
    document forms, so both check the same identity, declared count, row cap,
    and metadata summary. The generator must be exhausted for the final
    count/summary comparison; every production consumer does.
    """
    model_key = _get(meta, "model_key")
    test_type = _get(meta, "test_type")
    if not isinstance(model_key, str) or not model_key:
        raise ColdChunkCorrupt("chunk model_key is not a non-empty string")
    if not isinstance(test_type, str) or not test_type:
        raise ColdChunkCorrupt("chunk test_type is not a non-empty string")
    provider = parse_model_key(model_key)[0]
    summary = _RowSummary()
    decoded = 0
    for values in raw_rows:
        decoded += 1
        if row_cap is not None and decoded > row_cap:
            raise ColdChunkCorrupt(
                f"payload row count exceeds the {row_cap} row cap")
        row = _decode_row(values, cols, columns, model_key, test_type,
                          provider, version)
        summary.add(row)
        yield row
    if not decoded:
        raise ColdChunkCorrupt("payload rows are missing")
    declared_count = _get(meta, "row_count")
    if not _is_int(declared_count) or declared_count != decoded:
        raise ColdChunkCorrupt(
            f"chunk row_count {declared_count!r} disagrees with "
            f"{decoded} decoded row(s)")
    _verify_summary(meta, summary.as_dict())


def _iter_decoded_rows(document, meta, columns, version):
    """Validate a materialised document and yield one decoded row at a time."""
    cols, raw_rows = _document_rows(document, columns, meta, version)
    yield from _iter_validated_rows(cols, raw_rows, meta, columns, version)


_JSON_WS = b" \t\r\n"


def _skip_ws(raw: bytes, index: int) -> int:
    size = len(raw)
    while index < size and raw[index] in _JSON_WS:
        index += 1
    return index


def _trim_end(raw: bytes, start: int, end: int) -> int:
    while end > start and raw[end - 1] in _JSON_WS:
        end -= 1
    return end


def _top_level_members(raw: bytes):
    """Yield ``(key, value_start, value_end)`` for the payload object's keys.

    A bounded byte scanner over the fixed outer object, not a JSON parser: it
    skips string spans with the same linear scanner the prescan uses and tracks
    bracket depth, so the ``rows`` array can be streamed without materialising
    it. The prescan has already proved the object has exactly three top-level
    keys and no nested objects; this scanner preserves the same refusal for a
    malformed shape.
    """
    size = len(raw)
    index = _skip_ws(raw, 0)
    if index >= size or raw[index] != 0x7B:
        raise ColdChunkCorrupt(
            f"payload document starts with {raw[index:index + 1]!r}, not a JSON object")
    index += 1
    depth = 1
    member_start = index
    colon = None
    spans = _iter_json_string_spans(raw)
    span = next(spans, None)
    while index < size:
        if span is not None and index == span[0]:
            index = span[1]
            span = next(spans, None)
            continue
        ch = raw[index]
        if ch in (0x7B, 0x5B):  # { [
            depth += 1
        elif ch in (0x7D, 0x5D):  # } ]
            depth -= 1
            if depth == 0:
                if colon is None:
                    raise ColdChunkCorrupt("payload member has no value")
                if _skip_ws(raw, index + 1) != size:
                    raise ColdChunkCorrupt(
                        "payload has trailing bytes after the outer object")
                yield _payload_member(raw, member_start, colon, index)
                return
        elif ch == 0x3A and depth == 1 and colon is None:  # :
            colon = index
        elif ch == 0x2C and depth == 1:  # ,
            if colon is None:
                raise ColdChunkCorrupt("payload member has no value")
            yield _payload_member(raw, member_start, colon, index)
            member_start = index + 1
            colon = None
        index += 1
    raise ColdChunkCorrupt("payload is not valid JSON")


def _payload_member(raw: bytes, start: int, colon: int, end: int):
    """Decode one top-level member's key and return its trimmed value span."""
    try:
        key = orjson.loads(raw[start:colon].strip())
    except Exception as e:
        raise ColdChunkCorrupt("payload is not valid JSON") from e
    if not isinstance(key, str):
        raise ColdChunkCorrupt("payload member key is not a string")
    value_start = _skip_ws(raw, colon + 1)
    value_end = _trim_end(raw, value_start, end)
    return key, value_start, value_end


def _iter_row_spans(raw: bytes, start: int, end: int):
    """Yield each element's byte span from the row array ``[start:end]``.

    Every element must be a JSON array of scalars; the scanner tracks nested
    brackets so a forged nested value is handed to ``_decode_row`` and refused
    there (the structural prescan bounds how many there can be). The array
    grammar is enforced here: a comma is required exactly between elements,
    and a leading, doubled, or trailing comma is a corrupt payload rather than
    a silently skipped span.
    """
    depth = 0
    element_start = None
    expect_element = True
    have_element = False
    index = start
    spans = _iter_json_string_spans(raw)
    span = next(spans, None)
    while span is not None and span[0] < start:
        span = next(spans, None)
    while index < end:
        if span is not None and index == span[0]:
            index = span[1]
            span = next(spans, None)
            continue
        ch = raw[index]
        if depth == 0:
            if ch != 0x5B:  # [
                raise ColdChunkCorrupt("payload rows array is malformed")
            depth = 1
        elif ch == 0x5B:  # [
            if depth == 1:
                if not expect_element:
                    raise ColdChunkCorrupt(
                        "payload rows array is missing a comma")
                element_start = index
                expect_element = False
            depth += 1
        elif ch == 0x5D:  # ]
            if depth == 1:
                if have_element and expect_element:
                    raise ColdChunkCorrupt(
                        "payload rows array has a trailing comma")
                return
            depth -= 1
            if depth == 1:
                yield element_start, index + 1
                element_start = None
                have_element = True
                expect_element = False
        elif depth == 1:
            if ch in _JSON_WS:
                pass
            elif ch == 0x2C:  # ,
                if not have_element:
                    raise ColdChunkCorrupt(
                        "payload rows array has a leading comma")
                if expect_element:
                    raise ColdChunkCorrupt(
                        "payload rows array has a doubled comma")
                expect_element = True
            else:
                raise ColdChunkCorrupt("payload row is not a JSON array")
        index += 1
    raise ColdChunkCorrupt("payload rows array is unterminated")


def _row_values(raw: bytes, start: int, end: int):
    """Parse one row span with the same parser a materialised document uses."""
    try:
        return orjson.loads(raw[start:end])
    except Exception as e:
        raise ColdChunkCorrupt("payload is not valid JSON") from e


def _iter_streamed_document_rows(raw: bytes, meta, columns, version):
    """Stream a v2/v1 payload from its bytes without a full node graph.

    The ``cols``/``v`` members are parsed normally (both are tiny); the ``rows``
    array is walked as byte spans and each row is parsed on its own. The
    inflated document stays resident (it is bounded by ``MAX_DECODE_BYTES``),
    but the parsed Python list of every row never does. Verification of the
    declared count and advertised metadata is the same final check as the
    materialised form.
    """
    fields: dict = {}
    rows_span = None
    for key, value_start, value_end in _top_level_members(raw):
        if key == "rows":
            rows_span = (value_start, value_end)
            continue
        try:
            fields[key] = orjson.loads(raw[value_start:value_end])
        except Exception as e:
            raise ColdChunkCorrupt("payload is not valid JSON") from e
    if rows_span is None:
        raise ColdChunkCorrupt("payload rows are missing")
    cols = fields.get("cols")
    _validate_document_header(fields.get("v"), cols, columns, version)
    if raw[rows_span[0]:rows_span[0] + 1] != b"[":
        raise ColdChunkCorrupt("payload rows are missing")
    row_cap, _ = chunk_limits(meta)
    rows = (
        _row_values(raw, start, end)
        for start, end in _iter_row_spans(raw, rows_span[0], rows_span[1])
    )
    yield from _iter_validated_rows(
        cols, rows, meta, columns, version, row_cap=row_cap)


def _decode_document(document, meta, columns, version) -> list[dict]:
    """Validate the payload's shape and cross-check it against the chunk row.

    The list form of :func:`_iter_decoded_rows`, kept for callers that truly
    need every row resident. The streaming form is what the fold, the read
    bridge, and the audit use.
    """
    return list(_iter_decoded_rows(document, meta, columns, version))


def decode_chunk_iter(meta, columns):
    """Yield one chunk's stored-row dicts, in stored order, one at a time.

    Both payload versions are accepted, and the document's own version must
    equal the chunk metadata's. The geometry is validated and the raw document
    structurally pre-scanned before any parse, so an audit or a bridge read
    refuses a hostile payload for the same reason as ``decode_chunk``. The
    inflated bytes stay live while the row spans are read; the parsed document
    (every row as a Python list) is never built. A page can therefore stop
    inserting after its limit while the decoder still drains and verifies the
    chunk.
    """
    validate_chunk_geometry(meta)
    version = _get(meta, "encoding_version")
    if isinstance(version, bool) or version not in SUPPORTED_ENCODING_VERSIONS:
        raise ColdChunkCorrupt(f"unsupported encoding_version {version!r}")
    try:
        raw = _decompress(meta)
        _prescan_document(raw, meta, columns)
    except ColdChunkCorrupt:
        raise
    except Exception as e:
        raise ColdChunkCorrupt("payload is not valid JSON") from e
    try:
        yield from _iter_streamed_document_rows(raw, meta, columns, version)
    except ColdChunkCorrupt:
        raise
    except Exception as e:
        # Any conversion failure is a corrupt chunk too: callers on the
        # tolerant path quarantine it, and an exactness reader must not serve
        # a half-decoded page.
        raise ColdChunkCorrupt(
            f"payload shape is invalid ({type(e).__name__})") from e
    finally:
        del raw


def decode_chunk(meta, columns) -> list[dict]:
    """Decode one chunk into the full stored-row shape, in stored order.

    The list form of :func:`decode_chunk_iter`, for small/one-row consumers and
    tests. Every heavy path (fold verification, the read bridge, the audit)
    consumes the iterator so a whole decoded chunk is never materialised.
    """
    return list(decode_chunk_iter(meta, columns))


class ChunkRowSource:
    """A re-openable server-side source for one chunk's raw rows.

    ``encode_verified`` reads it once to build the payload and opens a second
    cursor to verify the decode one row at a time, so the raw row list and the
    parsed document are never resident together. The SQL and parameters are
    supplied by the caller (the fold group, the dry-run preflight); this class
    only re-executes them on the same connection and transaction.
    """

    def __init__(self, conn, sql: str, params=()):
        self._conn = conn
        self._sql = sql
        self._params = tuple(params)

    def open(self):
        return self._conn.execute(self._sql, self._params)

    def __iter__(self):
        return iter(self.open())

    def __len__(self):
        return int(self._conn.execute(
            f"SELECT COUNT(*) FROM ({self._sql})", self._params,
        ).fetchone()[0])


@contextlib.contextmanager
def staged_rows(conn, rows, columns, *, replace: bool = False):
    """Stage ``rows`` in a temp table and yield a re-openable row source.

    Merge and retention-trim rewrites have no original table to re-read: the
    rows are a transformation of one chunk. Materialising them as a Python
    list put the whole decoded/merged set back beside the parsed verification
    document. The temp table gives ``encode_verified`` the same one-row-at-a-
    time source it uses for the fold, so only the encode batch is resident.
    ``replace`` keeps the newest copy of a duplicated id (a raw row wins over
    the existing chunk row), which is the merge rule.
    """
    conn.execute("DROP TABLE IF EXISTS temp.cold_rewrite_rows")
    conn.execute(
        "CREATE TEMP TABLE cold_rewrite_rows AS "
        "SELECT * FROM test_results WHERE 0")
    placeholders = ",".join("?" for _ in columns)
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    insert = (
        f"{verb} INTO cold_rewrite_rows ({','.join(columns)}) "
        f"VALUES ({placeholders})"
    )
    if replace:
        conn.execute(
            "CREATE UNIQUE INDEX cold_rewrite_id ON cold_rewrite_rows (id)")
    try:
        conn.executemany(
            insert, ([_get(row, col) for col in columns] for row in rows))
        yield ChunkRowSource(
            conn,
            "SELECT * FROM temp.cold_rewrite_rows "
            "ORDER BY ts_epoch ASC, id ASC",
        )
    finally:
        conn.execute("DROP TABLE IF EXISTS temp.cold_rewrite_rows")


def encode_verified(rows, model_key: str, test_type: str, *, columns,
                    codec: str, level: int, project=None,
                    row_cap: int | None = None) -> dict:
    """Encode, decode, and compare every field of every row.

    The comparison is the fold's whole safety argument: a chunk may only
    replace raw rows after its own payload reproduces them. ``project`` is the
    database's ``_row_to_dict``, so the served shape is proved too, not only
    the stored columns. Any mismatch raises and the caller rolls back.

    ``rows`` is either a sequence (tests and tiny rewrites) or a
    :class:`ChunkRowSource`. A source is consumed once by the streaming encoder
    (which spools the document, never the row batch), then re-opened for the
    one-row-at-a-time verification; the raw rows and the parsed document are
    never resident together. A list from the caller cannot be released by this
    function but is already the caller's representation.

    ``row_cap`` carries a rewrite's inherited promise (see ``encode_rows``).
    """
    source = rows if isinstance(rows, ChunkRowSource) else None
    chunk = encode_rows(rows, model_key, test_type, columns=columns,
                        codec=codec, level=level, row_cap=row_cap)
    encoded_count = int(chunk["row_count"])
    cursor = source.open() if source is not None else iter(rows)
    decoded = 0
    previous_ts = None
    try:
        for cold in decode_chunk_iter(chunk, columns):
            try:
                raw = next(cursor)
            except StopIteration:
                raise ColdVerifyError(
                    f"{model_key} {test_type}: {encoded_count} rows encoded, "
                    f"{decoded} decoded") from None
            for col in columns:
                if _get(raw, col) != cold.get(col):
                    raise ColdVerifyError(
                        f"{model_key} {test_type} id={_get(raw, 'id')}: "
                        f"column {col} {_get(raw, col)!r} != {cold.get(col)!r}")
            if project is not None and project(dict(raw)) != project(cold):
                raise ColdVerifyError(
                    f"{model_key} {test_type} id={_get(raw, 'id')}: "
                    "projected row differs after the round trip")
            if previous_ts is not None and cold["ts_epoch"] < previous_ts:
                raise ColdVerifyError(
                    "decoded rows are not in (ts_epoch, id) order")
            previous_ts = cold["ts_epoch"]
            decoded += 1
        if next(cursor, None) is not None:
            raise ColdVerifyError(
                f"{model_key} {test_type}: {encoded_count} rows encoded, "
                f"more raw rows remain after {decoded} decoded")
    finally:
        close = getattr(cursor, "close", None)
        if close is not None:
            close()
    if decoded != encoded_count:
        raise ColdVerifyError(
            f"{model_key} {test_type}: {encoded_count} rows encoded, "
            f"{decoded} decoded")
    return chunk


# ── Chunk table access (caller owns the connection and lock) ───────────────


def overlapping_chunks(conn, kind: str, *, model_key: str | None = None,
                       test_type: str | None = None,
                       since: float | None = None,
                       until: float | None = None,
                       finals_only: bool = True,
                       oldest_first: bool = False,
                       tolerant: bool = False,
                       on_corrupt=None) -> list:
    """Chunks that may hold a row inside ``[since, until]``.

    ``finals_only`` selects on the final-row extents (``min_ts``/``max_ts``),
    which is what every bucketed reader filters. The retry-inclusive readers
    page whole periods instead, because a retry row can sit outside the final
    extents. Selection is metadata only (:data:`METADATA_COLUMNS`, every column
    except ``payload``): a caller that will decode a chunk fetches its payload
    through :func:`hydrate_chunk` immediately before the decode, so deciding
    that a window is too large - or that a page is already full - costs no
    payload bytes. How many chunks a page decodes is decided by the bridge,
    which counts the rows the page's own predicate accepts (a chunk's
    ``row_count`` says nothing about that).

    Every selected row's geometry is validated here, before any caller can do
    period arithmetic or sum ``row_count``. An exactness caller gets
    ``ColdChunkCorrupt``; a tolerant caller (``tolerant=True``) receives the
    readable rows and may pass ``on_corrupt(row, exc)`` to record a
    metadata-only quarantine.
    """
    where = ["kind = ?"]
    params: list = [kind]
    if model_key is not None:
        where.append("model_key = ?")
        params.append(model_key)
    if test_type is not None:
        where.append("test_type = ?")
        params.append(test_type)
    if finals_only:
        where.append("max_ts IS NOT NULL")
        if since is not None:
            # A bound is a fact only when it is KNOWN for this chunk's own
            # period. Include every advisory value (wrong type, out of range,
            # epoch 0 or below the period) so the readable payload is decoded
            # and filtered, exactly like the decode-time advisory contract.
            where.append(
                f"(NOT ({usable_ts_sql('max_ts')}) "
                f"OR {_outside_period_sql('max_ts')} OR max_ts >= ?)")
            params.append(since)
        if until is not None:
            where.append(
                f"(NOT ({usable_ts_sql('min_ts')}) "
                f"OR {_outside_period_sql('min_ts')} OR min_ts <= ?)")
            params.append(until)
    else:
        if since is not None:
            # The retry-inclusive readers cannot select on the final extents.
            # A non-NULL UNKNOWN max_ts is the accepted out-of-period merge's
            # signal; an UNKNOWN max_success_ts is the same signal when the
            # only out-of-period row is a successful retry. Include both so
            # the decoder filters the readable payload instead of letting the
            # stored period hide rows past its end (R-FC-S2-1).
            where.append(
                "(period_start + period_seconds > ? "
                f"OR {unknown_bound_sql('max_ts')} "
                f"OR {unknown_bound_sql('max_success_ts')})")
            params.append(since)
        if until is not None:
            where.append(
                f"(period_start <= ? OR {unknown_bound_sql('min_ts')} "
                f"OR {unknown_bound_sql('max_success_ts')})")
            params.append(until)
    order = "period_start ASC" if oldest_first else "period_start DESC"
    # Iterate instead of fetchall(): the reconcile path runs on a connection
    # that refuses to materialise a query, and the chunk metadata list is small
    # enough that the only cost of streaming is the list we build anyway.
    rows = conn.execute(
        f"SELECT {', '.join(METADATA_COLUMNS)} FROM cold_chunks "
        f"WHERE {' AND '.join(where)} ORDER BY {order}",
        params,
    )
    selected = []
    for row in rows:
        try:
            validate_chunk_geometry(row)
        except ColdChunkCorrupt as exc:
            if not tolerant:
                raise
            if on_corrupt is not None:
                on_corrupt(row, exc)
            continue
        selected.append(row)
    return selected


def get_chunk(conn, kind: str, model_key: str, test_type: str, start):
    return conn.execute(
        "SELECT * FROM cold_chunks WHERE kind = ? AND model_key = ? "
        "AND test_type = ? AND period_start = ?",
        (kind, model_key, test_type, start),
    ).fetchone()


def _identity(chunk) -> tuple:
    return (chunk["kind"], chunk["model_key"], chunk["test_type"],
            chunk["period_start"])


def _has_column(row, name: str) -> bool:
    """Whether a chunk row carries ``name`` (a mapping or an ``sqlite3.Row``)."""
    keys = getattr(row, "keys", None)
    if callable(keys):
        return name in keys()
    return _get(row, name) is not None


def chunk_payload(conn, chunk):
    """The stored payload of one chunk, selected by its identity.

    ``chunk`` may be a metadata-only row from :func:`overlapping_chunks` or a
    full row; only the identity columns are read. Returns ``None`` when the
    period no longer exists, which a caller on an exactness path treats as a
    corrupt/unusable chunk and a tolerant path quarantines.
    """
    row = conn.execute(
        "SELECT payload FROM cold_chunks WHERE kind = ? AND model_key = ? "
        "AND test_type = ? AND period_start = ?", _identity(chunk),
    ).fetchone()
    return None if row is None else row[0]


def hydrate_chunk(conn, chunk):
    """Return ``chunk`` with ``payload`` present, fetching it only if absent.

    A row that already carries a payload (``get_chunk``, an encoder result, a
    fixture built from either) is returned unchanged, so the fold, merge, and
    rewrite paths keep their full rows. A metadata-only selection gains the
    payload as a plain dict; the decode and cache helpers read it through
    ``_get`` and treat both shapes the same.
    """
    if _has_column(chunk, "payload"):
        return chunk
    payload = chunk_payload(conn, chunk)
    if payload is None:
        raise ColdChunkCorrupt(
            "chunk disappeared before its payload was read: "
            f"{_get(chunk, 'model_key')!r} {_get(chunk, 'test_type')!r} "
            f"period={_get(chunk, 'period_start')!r}")
    if isinstance(chunk, dict):
        return {**chunk, "payload": payload}
    hydrated = dict(chunk)
    hydrated["payload"] = payload
    return hydrated


_INSERT_SQL = (
    "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
    "period_seconds, codec, encoding_version, row_count, decode_row_cap, "
    "min_ts, max_ts, min_retry_ts, max_retry_ts, bounds_version, "
    "min_id, max_id, max_success_ts, payload_len, "
    "payload_sha256, payload) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_UPDATE_SQL = (
    "UPDATE cold_chunks SET period_seconds = ?, codec = ?, encoding_version = ?, "
    "row_count = ?, decode_row_cap = ?, min_ts = ?, max_ts = ?, "
    "min_retry_ts = ?, max_retry_ts = ?, bounds_version = ?, "
    "min_id = ?, max_id = ?, max_success_ts = ?, payload_len = ?, "
    "payload_sha256 = ?, payload = ? "
    "WHERE kind = ? AND model_key = ? AND test_type = ? AND period_start = ?"
)


def _insert_params(chunk) -> tuple:
    return (
        chunk["kind"], chunk["model_key"], chunk["test_type"],
        chunk["period_start"], chunk["period_seconds"], chunk["codec"],
        chunk["encoding_version"], chunk["row_count"], chunk["decode_row_cap"],
        chunk["min_ts"], chunk["max_ts"], chunk["min_retry_ts"],
        chunk["max_retry_ts"], chunk["bounds_version"],
        chunk["min_id"], chunk["max_id"],
        chunk["max_success_ts"], chunk["payload_len"],
        chunk["payload_sha256"], chunk["payload"],
    )


def _update_params(chunk) -> tuple:
    return (
        chunk["period_seconds"], chunk["codec"], chunk["encoding_version"],
        chunk["row_count"], chunk["decode_row_cap"], chunk["min_ts"],
        chunk["max_ts"], chunk["min_retry_ts"], chunk["max_retry_ts"],
        chunk["bounds_version"], chunk["min_id"], chunk["max_id"],
        chunk["max_success_ts"], chunk["payload_len"],
        chunk["payload_sha256"], chunk["payload"],
        chunk["kind"], chunk["model_key"], chunk["test_type"],
        chunk["period_start"],
    )


def insert_or_merge_chunk(conn, chunk: dict, rows, *, columns, codec: str,
                          level: int, project=None) -> str:
    """Insert a chunk, or merge stray raw rows into the chunk already there.

    Coexistence means an earlier fold left rows behind (or a merge ran twice).
    The existing rows are decoded, the new rows are appended (a duplicate id
    keeps the raw copy, which was read last), the merged chunk is re-encoded
    and re-verified, and the table row is replaced. A legacy v1 chunk is
    decoded by its own version and the replacement is written as v2. Returns
    ``inserted`` or ``merged``.
    """
    existing = get_chunk(conn, chunk["kind"], chunk["model_key"],
                         chunk["test_type"], chunk["period_start"])
    if existing is None:
        conn.execute(_INSERT_SQL, _insert_params(chunk))
        return "inserted"
    # The period is durable identity, not per-chunk metadata to rewrite: a
    # shorter period can share an old chunk's ``period_start``, and merging
    # would put rows outside the new period into a chunk whose row advertises
    # that new period (every read then refuses the bound). Refuse and leave the
    # raw rows for the operator; the boot/reload guard is what prevents a new
    # configuration from reaching this state.
    existing_period = int(existing["period_seconds"] or 0)
    new_period = int(chunk["period_seconds"] or 0)
    if existing_period and new_period and existing_period != new_period:
        raise ColdEncodingError(
            f"{chunk['model_key']} {chunk['test_type']} "
            f"period_start={int(chunk['period_start'])} already holds a "
            f"{existing_period}s chunk, but the new period is {new_period}s; "
            "the chunk period is durable identity and a merge would mix rows "
            "outside the new period. Restore the previous period; changing it "
            "requires an empty or rebuilt cold tier"
        )
    # Existing rows decode one at a time into a staging table; the raw rows
    # then replace their ids. ``encode_verified`` reads the ordered temp table
    # as a source, so no Python list of the merged set is ever resident. The
    # ordering is still ``(ts_epoch, id)``: sorting by id alone let a stray raw
    # row with an older timestamp but a newer id sit at the end, so every merge
    # of it raised and the group backed off forever while its raw row stayed.
    def merged_rows():
        yield from decode_chunk_iter(existing, columns)
        yield from rows

    with staged_rows(
            conn, merged_rows(), columns, replace=True) as ordered:
        rebuilt = encode_verified(
            ordered, chunk["model_key"], chunk["test_type"], columns=columns,
            codec=codec, level=level, project=project,
            row_cap=int(existing["decode_row_cap"] or 0),
        )
    # The merge inherits both promises: the chunk that is already stored was
    # legally readable under its own ceiling, and the new batch under the live
    # one. Lowering either config afterwards must not invalidate the result;
    # the absolute ceiling still bounds what a rewrite may promise.
    rebuilt["decode_row_cap"] = min(_MAX_DECODE_ROWS, max(
        int(rebuilt["decode_row_cap"]),
        int(existing["decode_row_cap"] or 0),
    ))
    rebuilt["period_start"] = chunk["period_start"]
    rebuilt["period_seconds"] = chunk["period_seconds"]
    conn.execute(_UPDATE_SQL, _update_params(rebuilt))
    invalidate(*_identity(rebuilt))
    return "merged"


def replace_chunk_rows(conn, chunk, rows, *, columns, codec: str,
                       level: int, project=None) -> int:
    """Replace one chunk's contents with ``rows`` (delete when empty).

    Used by the retention and archive prunes, which remove a trailing slice of
    one period. ``rows`` is a sequence or a :class:`ChunkRowSource` over the
    staging table, so a large surviving slice is not materialised in Python.
    Returns the number of rows removed.
    """
    count = len(rows)
    removed = int(chunk["row_count"] or 0) - count
    if not count:
        delete_chunk(conn, chunk)
        return removed
    rebuilt = encode_verified(
        rows, chunk["model_key"], chunk["test_type"], columns=columns,
        codec=codec, level=level, project=project,
        row_cap=int(chunk["decode_row_cap"] or 0),
    )
    # A trim only removes rows; it never lowers the ceiling the surviving
    # payload was promised under (the chunk may still exceed a reduced live
    # config, and its replacement must remain readable). The absolute ceiling
    # still bounds what the rewrite may promise.
    rebuilt["decode_row_cap"] = min(_MAX_DECODE_ROWS, max(
        int(rebuilt["decode_row_cap"]),
        int(chunk["decode_row_cap"] or 0),
    ))
    rebuilt["period_start"] = chunk["period_start"]
    rebuilt["period_seconds"] = chunk["period_seconds"]
    conn.execute(_UPDATE_SQL, _update_params(rebuilt))
    invalidate(*_identity(rebuilt))
    return removed


def delete_chunks(conn, chunks) -> int:
    """Delete chunk rows and their cache entries; returns the rows removed.

    One statement for the whole list, so retention does not pay a transaction
    round-trip per expired chunk. ``delete_chunk`` is the single-chunk form.
    """
    identities = [_identity(chunk) for chunk in chunks]
    if not identities:
        return 0
    conn.executemany(
        "DELETE FROM cold_chunks WHERE kind = ? AND model_key = ? "
        "AND test_type = ? AND period_start = ?", identities,
    )
    for identity in identities:
        invalidate(*identity)
    return sum(int(chunk["row_count"] or 0) for chunk in chunks)


def delete_chunk(conn, chunk) -> int:
    """Delete one chunk row and its cache entry; returns its row count."""
    return delete_chunks(conn, [chunk])


# ── Decoded-chunk cache ────────────────────────────────────────────────────

# The decoded-cache charge is a retained-memory estimate, not an RSS cap: a
# decoded row is a dict whose slots scale with the stored schema width, plus
# distinct string objects (their headers and bytes) and numeric values. A
# single 2 KiB constant undercharged the widest legal shape by ~1.8x (round-29
# S8-2: 20k x 53 full-field charged 40.2 MiB, retained 72.0 MiB). The base
# stays at 2 KiB (the documented narrow-row figure), the width term covers the
# dict slots, and the string term covers the decoded values' own storage; the
# payload is charged twice as before. Streaming whole-window reads bypass the
# cache, so this estimate covers only the decoded lists that remain cacheable.
_ROW_BYTES_ESTIMATE = 2048
_ROW_BYTES_PER_COLUMN = 28
_STRING_BYTES_OVERHEAD = 49


def _decoded_cache_bytes(rows, payload_len) -> int:
    """Conservative retained bytes for one decoded chunk.

    One owner for both the cache limit and the charge compared against it:
    callers and tests must never hand-copy a second per-row figure. The
    width term is the measured dict-slot cost above the 2 KiB base; the string
    term adds each distinct decoded string's header and contents, so a chunk
    carrying long traces is charged for them even though its compressed
    ``payload_len`` is small. Every term is a conservative over-estimate of a
    CPython allocation, which makes ``cold_cache_mb`` a real upper bound on
    retained decoded rows.
    """
    width = string_count = string_bytes = 0
    for row in rows:
        width = max(width, len(row))
        for value in row.values():
            if isinstance(value, str):
                string_count += 1
                string_bytes += len(value)
    stored_bytes = payload_len if _is_int(payload_len) else 0
    return (
        len(rows) * (_ROW_BYTES_ESTIMATE + _ROW_BYTES_PER_COLUMN * width)
        + string_count * _STRING_BYTES_OVERHEAD
        + string_bytes
        + stored_bytes * 2
    )


class _ChunkCache:
    """Bounded LRU of decoded chunks, keyed by identity + payload digest.

    Published only after a complete decode, invalidated on rewrite/delete, and
    cleared by ``db.close()``. Callers must treat the returned list as
    immutable: it is shared between readers.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._entries: OrderedDict = OrderedDict()
        self._bytes = 0
        self._limit = 0

    def configure(self, megabytes: int) -> None:
        limit = max(0, int(megabytes)) * 1024 * 1024
        with self._lock:
            if limit == self._limit:
                return
            self._limit = limit
            while self._entries and self._bytes > self._limit:
                _, (_, old_size) = self._entries.popitem(last=False)
                self._bytes -= old_size

    @staticmethod
    def key(chunk) -> tuple:
        """Cache identity includes every metadata field the row carries.

        The digest names the payload, not the columns beside it: metadata
        tampering (a forged ``min_ts``, ``row_count``, or ``max_success_ts``)
        keeps the digest, so a digest-only key would serve a cached decode and
        skip ``decode_chunk``'s cross-check. Including the metadata tuple makes
        any change a miss, so the next read re-decodes and refuses it.
        """
        digest = _get(chunk, "payload_sha256")
        if not isinstance(digest, (bytes, bytearray, memoryview)):
            digest = b""
        return (
            _get(chunk, "kind"), _get(chunk, "model_key"),
            _get(chunk, "test_type"), _get(chunk, "period_start"),
            _get(chunk, "encoding_version"), bytes(digest),
            _get(chunk, "payload_len"), _get(chunk, "row_count"),
            _get(chunk, "decode_row_cap"),
            _get(chunk, "min_ts"), _get(chunk, "max_ts"),
            _get(chunk, "min_retry_ts"), _get(chunk, "max_retry_ts"),
            _get(chunk, "bounds_version"),
            _get(chunk, "min_id"), _get(chunk, "max_id"),
            _get(chunk, "max_success_ts"),
        )

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[0]

    def put(self, key, rows, size: int) -> None:
        with self._lock:
            if self._limit <= 0:
                return
            if size > self._limit:
                # A single decode larger than the whole cache can never be
                # served from it without flushing every warm entry (the old
                # insert-then-evict loop did exactly that, including evicting
                # the just-inserted over-limit entry). Refuse the entry and
                # leave the warm cache intact; the caller already owns the
                # decoded list and a point reader must not cache one.
                return
            if key in self._entries:
                self._bytes -= self._entries[key][1]
                del self._entries[key]
            self._entries[key] = (rows, size)
            self._bytes += size
            while self._entries and self._bytes > self._limit:
                _, (_, old_size) = self._entries.popitem(last=False)
                self._bytes -= old_size

    def invalidate(self, kind: str, model_key: str, test_type: str,
                   period_start: float) -> None:
        prefix = (kind, model_key, test_type, period_start)
        with self._lock:
            for key in [k for k in self._entries if k[:4] == prefix]:
                _, size = self._entries.pop(key)
                self._bytes -= size

    def invalidate_model(self, kind: str, model_key: str) -> None:
        """Drop every decoded chunk of one model (a bulk removal has no periods)."""
        prefix = (kind, model_key)
        with self._lock:
            for key in [k for k in self._entries if k[:2] == prefix]:
                _, size = self._entries.pop(key)
                self._bytes -= size

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0

    def usage(self) -> tuple[int, int]:
        with self._lock:
            return len(self._entries), self._bytes


_CACHE = _ChunkCache()


def cache() -> _ChunkCache:
    """The process-wide cache, configured from ``metrics.cold_cache_mb``."""
    _CACHE.configure(c.cold_cache_mb)
    return _CACHE


def invalidate(kind: str, model_key: str, test_type: str,
               period_start: float) -> None:
    _CACHE.invalidate(kind, model_key, test_type, period_start)


def invalidate_model(kind: str, model_key: str) -> None:
    """Drop every cached decode of one model (see ``_ChunkCache.invalidate_model``)."""
    _CACHE.invalidate_model(kind, model_key)


def clear_cache() -> None:
    _CACHE.clear()


def decode_cached(chunk, columns) -> list[dict]:
    """Decode through the bounded cache (0 MB disables it).

    The charge comes from :func:`_decoded_cache_bytes`, so a wide or
    string-heavy chunk is charged for the rows it actually retains. A
    whole-window bridge read streams through :func:`decode_chunk_iter` and
    bypasses this function; only small paged consumers cache a full list.
    """
    store = cache()
    key = store.key(chunk)
    rows = store.get(key)
    if rows is not None:
        return rows
    rows = decode_chunk(chunk, columns)
    store.put(key, rows, _decoded_cache_bytes(rows, _get(chunk, "payload_len")))
    return rows
