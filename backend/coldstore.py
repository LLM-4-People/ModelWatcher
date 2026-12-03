"""Cold chunk store: every folded test result, compressed without loss.

Rows older than ``metrics.raw_detail_window_seconds`` leave ``test_results``
and become one compressed chunk per ``(model_key, test_type, period)``. The
chunk keeps every stored column, the row id (the history cursor identity), and
the exact ``timestamp`` text; only ``provider`` is omitted because it is
``parse_model_key(model_key)[0]`` by the same rule ``db._record_to_row`` used to
write it.

This module owns the encoding, the decoded-chunk cache, and the DDL. It imports
only ``backend.state``, stdlib, and ``orjson`` - the writer connection and lock
are passed in by ``backend.db`` - so it adds no import edge and stays outside
the database layer's dependency cycle.

``encoding_version`` 1 payload::

    {"v": 1, "cols": ["id", "model_key", ..., "_t"], "rows": [[...], ...]}

``cols`` is the subset of ``("id", *_RESULT_COLUMNS)`` that has at least one
non-null value; ``provider`` never appears and ``timestamp`` is spelled ``_t``,
holding the microsecond delta between the stored timestamp and
``round(ts_epoch * 1_000_000)``. The writer takes two clock reads that differ by
a few microseconds and neither is derivable from the other, so the delta is
what makes the text round-trip byte for byte.
"""

import hashlib
import lzma
import math
import threading
import zlib
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

import orjson

import backend.state as st
from backend.state import c, parse_model_key, utc_now_iso

KIND_TEST_RESULT = "test_result"
ENCODING_VERSION = 1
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

# One decoded row costs at most this many bytes: every text column is already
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
# Absolute ceiling for the row property a stored chunk may declare. Even a
# hostile or corrupted ``decode_row_cap`` cannot raise the decode budget past
# this: at 8 KiB per row it bounds one decode to 8 GiB of declared width, and
# the byte cap check still refuses the payload before inflation allocates it.
# ``state.MAX_DECODE_ROWS`` is the one owner; this alias exists only for the
# module-local readers and the tests that import the private name.
_MAX_DECODE_ROWS = st.MAX_DECODE_ROWS
# Every metadata column a chunk advertises, verified against the decoded rows.
_METADATA_FIELDS = (
    "row_count", "min_ts", "max_ts", "min_id", "max_id", "max_success_ts",
)


def decoded_limits() -> tuple[int, int]:
    """``(row cap, decoded byte cap)`` for one chunk payload under live config.

    The row cap is the configured nominal ceiling times ``(1 + max_retries)``:
    retry attempts are stored rows too, and a health check on an outage path
    can contribute one row per attempt, so a legitimate period can exceed the
    validator's nominal ``period / health_interval`` estimate. The byte cap is
    the nominal ceiling times the schema's bounded row width, so a hostile
    expansion is bounded by the same document value the validator proved the
    nominal period fits, while the extra retry rows stay well inside it at the
    real ~383-byte row size.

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
    # The absolute ceiling is absolute: a document that skips the validator's
    # live-cap check (folding disabled) must not hand a stored chunk a decode
    # budget above it. The byte cap keeps its nominal-ceiling derivation.
    return (
        min(nominal * (1 + max(0, retries)), _MAX_DECODE_ROWS),
        min(nominal * _DECODED_ROW_BYTES, _MAX_DECODE_ROWS * _DECODED_ROW_BYTES),
    )


def stored_decode_row_cap(meta) -> int:
    """The validated row ceiling a chunk was written under (0 when absent).

    This is a stored property, not live configuration: a payload is always
    accompanied by the ceiling its writer promised, so lowering
    ``cold_fold_max_rows``/``max_retries`` never invalidates intact data. A
    value above the absolute ceiling is corruption, not a budget.
    """
    value = _get(meta, "decode_row_cap")
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ColdChunkCorrupt(
            f"chunk decode_row_cap {value!r} is not a non-negative integer")
    if value > _MAX_DECODE_ROWS:
        raise ColdChunkCorrupt(
            f"chunk decode_row_cap {value} exceeds the {_MAX_DECODE_ROWS} "
            "absolute ceiling")
    return value


def chunk_limits(meta) -> tuple[int, int]:
    """``(row cap, decoded byte cap)`` for one stored chunk.

    The effective row ceiling is the larger of the live cap and the chunk's
    own recorded ceiling; the byte cap is that same row count times the
    bounded row width. A legal config reduction therefore still reads every
    chunk written before it, while a fresh chunk records the live ceiling so
    new writes are bounded by the current document.
    """
    live_rows, _ = decoded_limits()
    effective_rows = max(live_rows, stored_decode_row_cap(meta))
    return effective_rows, effective_rows * _DECODED_ROW_BYTES


class ColdStoreError(Exception):
    """Base class for every refusal this module raises."""


class ColdEncodingError(ColdStoreError):
    """A batch cannot be stored without loss; the rows must stay raw."""


class ColdVerifyError(ColdStoreError):
    """The decoded chunk does not reproduce the rows it was built from."""


class ColdChunkCorrupt(ColdStoreError):
    """A stored chunk cannot be decoded (digest, shape, or codec)."""


# ── Timestamp arithmetic ───────────────────────────────────────────────────


def _datetime_to_us(value: datetime) -> int:
    """Exact integer microseconds since the epoch (no float round trip)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    return (
        (value.toordinal() - _UNIX_EPOCH.toordinal()) * 86_400
        + value.hour * 3_600 + value.minute * 60 + value.second
    ) * 1_000_000 + value.microsecond


def _parse_stamp(text) -> datetime:
    if not isinstance(text, str) or not text:
        raise ColdEncodingError(f"timestamp is not a string: {text!r}")
    try:
        return datetime.fromisoformat(text)
    except ValueError as e:
        raise ColdEncodingError(f"timestamp is not ISO 8601: {text!r}") from e


def _timestamp_delta(ts_epoch, timestamp) -> int:
    """Microseconds between the stored text and ``round(ts_epoch * 1e6)``."""
    if not isinstance(ts_epoch, (int, float)) or not math.isfinite(ts_epoch):
        raise ColdEncodingError(f"ts_epoch is not a finite number: {ts_epoch!r}")
    return _datetime_to_us(_parse_stamp(timestamp)) - round(ts_epoch * 1_000_000)


def _stamp_from_delta(ts_epoch, delta) -> str:
    """Reconstruct the text through the one timestamp formatter."""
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


def summarize(rows, columns=None) -> dict:
    """Metadata a chunk advertises, computed from its rows.

    ``min_ts``/``max_ts`` cover final rows only: every bucketed reader, the
    chart range query, and the range/trend builders filter retry attempts, so
    the bounds describe exactly the rows those readers see. A chunk holding
    only retry rows therefore has NULL bounds while its period still bounds it.
    ``max_success_ts`` covers every reachable+successful row (retries
    included), which is the archive prune's cutoff definition. The id range
    spans every row.
    """
    final_ts = []
    success_ts = None
    min_id = max_id = None
    for row in rows:
        row_id = _get(row, "id")
        if row_id is not None:
            min_id = row_id if min_id is None else min(min_id, row_id)
            max_id = row_id if max_id is None else max(max_id, row_id)
        ts = _get(row, "ts_epoch")
        if ts is None:
            continue
        if _get(row, "available") and _get(row, "success"):
            success_ts = ts if success_ts is None else max(success_ts, ts)
        if _get(row, "retry_attempt") is None:
            final_ts.append(ts)
    return {
        "row_count": len(rows),
        "min_ts": min(final_ts) if final_ts else None,
        "max_ts": max(final_ts) if final_ts else None,
        "min_id": min_id,
        "max_id": max_id,
        "max_success_ts": success_ts,
    }


def _payload_columns(rows, columns) -> list[str]:
    """Column subset with at least one non-null value; provider always omitted."""
    used = []
    for col in columns:
        if col == "provider":
            continue
        if col == "timestamp":
            used.append("_t")
            continue
        if any(_get(row, col) is not None for row in rows):
            used.append(col)
    return used


def encode_rows(rows, model_key: str, test_type: str, *, columns,
                codec: str, level: int, row_cap: int | None = None) -> dict:
    """Encode one chunk. Returns its chunk metadata plus ``payload`` bytes.

    A stored value orjson cannot represent (a BLOB in a folded column from an
    import or a restored database) is a data-shaped refusal, not a bug in the
    fold: it becomes ``ColdEncodingError`` so the caller's per-group savepoint
    rolls back only that period and records a bounded refusal.

    ``row_cap`` is the promise a rewrite inherits (a merge or trim of an
    existing chunk), so a legal configuration reduction cannot make the
    rebuilt payload fail its own verification.
    """
    if not rows:
        raise ColdEncodingError("refusing to encode an empty chunk")
    encoder = _CODECS.get(codec)
    if encoder is None:
        raise ColdEncodingError(f"unknown codec {codec!r}")
    _check_finite(rows, columns)
    cols = _payload_columns(rows, columns)
    try:
        body = []
        for row in rows:
            body.append([
                _timestamp_delta(_get(row, "ts_epoch"), _get(row, "timestamp"))
                if col == "_t" else _get(row, col)
                for col in cols
            ])
        raw = orjson.dumps({"v": ENCODING_VERSION, "cols": cols, "rows": body})
    except (TypeError, ValueError, OverflowError, UnicodeError) as exc:
        raise ColdEncodingError(
            f"{model_key} {test_type}: a stored value cannot be encoded "
            f"({type(exc).__name__})") from exc
    payload = encoder(raw, level)
    live_cap, _ = decoded_limits()
    # The promise this payload is readable under. A live configuration above
    # the absolute ceiling is still honoured at read time (the live cap
    # participates in the max), but the stored property itself never exceeds
    # the ceiling a corrupted value could abuse.
    promised = max(len(rows), live_cap, int(row_cap or 0))
    return {
        "kind": KIND_TEST_RESULT,
        "model_key": model_key,
        "test_type": test_type,
        "codec": codec,
        "encoding_version": ENCODING_VERSION,
        "decode_row_cap": min(_MAX_DECODE_ROWS, promised),
        "payload_len": len(payload),
        "payload_sha256": hashlib.sha256(raw).digest(),
        "payload": payload,
        **summarize(rows),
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


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    return (not isinstance(value, bool)
            and isinstance(value, (int, float))
            and math.isfinite(value))


def _same_metadata(left, right) -> bool:
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    return left == right


def _document_rows(document, columns, meta) -> tuple[list, list]:
    """Validate the payload's outer shape and return ``(cols, raw_rows)``."""
    if not isinstance(document, dict):
        raise ColdChunkCorrupt(
            f"payload document is a {type(document).__name__}, not an object")
    if document.get("v") != ENCODING_VERSION:
        raise ColdChunkCorrupt(
            f"payload version {document.get('v')!r} disagrees")
    cols = document.get("cols")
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
    if "_t" not in cols:
        raise ColdChunkCorrupt("payload columns are missing the timestamp delta")
    if "provider" in cols or "timestamp" in cols:
        raise ColdChunkCorrupt(
            "payload carries a column the encoding reconstructs")
    raw_rows = document.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ColdChunkCorrupt("payload rows are missing")
    row_cap, _ = chunk_limits(meta)
    if len(raw_rows) > row_cap:
        raise ColdChunkCorrupt(
            f"payload row count {len(raw_rows)} exceeds the {row_cap} row cap")
    return cols, raw_rows


def _decode_row(values, cols, columns, model_key, test_type, provider) -> dict:
    """Validate one row's width, values, and identity, and build its dict."""
    if not isinstance(values, list):
        raise ColdChunkCorrupt(
            f"payload row is a {type(values).__name__}, not a list")
    if len(values) != len(cols):
        raise ColdChunkCorrupt(
            f"row width {len(values)} disagrees with {len(cols)} columns")
    stored = dict.fromkeys(columns)
    stored["model_key"] = model_key
    stored["provider"] = provider
    stored["test_type"] = test_type
    delta = None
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
            if not _is_number(value):
                raise ColdChunkCorrupt("row ts_epoch is not a finite number")
            stored["ts_epoch"] = value
        else:
            stored[col] = value
    if stored.get("ts_epoch") is None:
        raise ColdChunkCorrupt("row is missing its timestamp")
    stored["timestamp"] = _stamp_from_delta(stored["ts_epoch"], delta)
    return stored


def _verify_metadata(meta, rows) -> None:
    """Recompute every metadata claim from the decoded rows.

    The readers that trust these columns (chart range edges, the archive prune
    cutoff, the newest-slot loaders) never see the payload, so a forged bound
    must be refused here, where a tolerant path can quarantine it and an
    exactness path can raise.
    """
    summary = summarize(rows)
    for field in _METADATA_FIELDS:
        if not _same_metadata(_get(meta, field), summary[field]):
            raise ColdChunkCorrupt(
                f"chunk metadata {field}={_get(meta, field)!r} disagrees "
                f"with the decoded rows ({summary[field]!r})")
    period_start = _get(meta, "period_start")
    period_seconds = _get(meta, "period_seconds")
    if _is_number(period_start) and _is_number(period_seconds):
        low = float(period_start)
        high = low + float(period_seconds)
        for field in ("min_ts", "max_ts", "max_success_ts"):
            value = _get(meta, field)
            if value is not None and not (low <= value < high):
                raise ColdChunkCorrupt(
                    f"chunk metadata {field}={value!r} lies outside its period")
        min_ts, max_ts = summary["min_ts"], summary["max_ts"]
        if min_ts is not None and max_ts is not None and min_ts > max_ts:
            raise ColdChunkCorrupt("chunk min_ts is after max_ts")


def _decode_document(document, meta, columns) -> list[dict]:
    """Validate the payload's shape and cross-check it against the chunk row.

    A digest proves the bytes were not altered, not that they describe a usable
    chunk: a top-level array, a row of the wrong width, a string timestamp, or
    metadata that disagrees with the rows all reached readers as an
    ``AttributeError``/``TypeError`` (quarantine caught only ``ColdStoreError``)
    or as a wrong answer. Every check here raises ``ColdChunkCorrupt``, which is
    the one class both the tolerant and the exactness paths understand.
    """
    cols, raw_rows = _document_rows(document, columns, meta)
    declared_count = _get(meta, "row_count")
    if not _is_int(declared_count) or declared_count != len(raw_rows):
        raise ColdChunkCorrupt(
            f"chunk row_count {declared_count!r} disagrees with "
            f"{len(raw_rows)} decoded row(s)")
    model_key = _get(meta, "model_key")
    test_type = _get(meta, "test_type")
    if not isinstance(model_key, str) or not model_key:
        raise ColdChunkCorrupt("chunk model_key is not a non-empty string")
    if not isinstance(test_type, str) or not test_type:
        raise ColdChunkCorrupt("chunk test_type is not a non-empty string")
    provider = parse_model_key(model_key)[0]
    rows = [
        _decode_row(values, cols, columns, model_key, test_type, provider)
        for values in raw_rows
    ]
    _verify_metadata(meta, rows)
    return rows


def decode_chunk(meta, columns) -> list[dict]:
    """Decode one chunk into the full stored-row shape, in stored order."""
    version = _get(meta, "encoding_version")
    if version != ENCODING_VERSION:
        raise ColdChunkCorrupt(f"unsupported encoding_version {version!r}")
    try:
        document = orjson.loads(_decompress(meta))
    except ColdChunkCorrupt:
        raise
    except Exception as e:
        raise ColdChunkCorrupt("payload is not valid JSON") from e
    try:
        return _decode_document(document, meta, columns)
    except ColdChunkCorrupt:
        raise
    except Exception as e:
        # Any conversion failure is a corrupt chunk too: callers on the
        # tolerant path quarantine it, and an exactness reader must not serve
        # a half-decoded page.
        raise ColdChunkCorrupt(
            f"payload shape is invalid ({type(e).__name__})") from e


def encode_verified(rows, model_key: str, test_type: str, *, columns,
                    codec: str, level: int, project=None,
                    row_cap: int | None = None) -> dict:
    """Encode, decode, and compare every field of every row.

    The comparison is the fold's whole safety argument: a chunk may only
    replace raw rows after its own payload reproduces them. ``project`` is the
    database's ``_row_to_dict``, so the served shape is proved too, not only
    the stored columns. Any mismatch raises and the caller rolls back.
    ``row_cap`` carries a rewrite's inherited promise (see ``encode_rows``).
    """
    chunk = encode_rows(rows, model_key, test_type, columns=columns,
                        codec=codec, level=level, row_cap=row_cap)
    decoded = decode_chunk(chunk, columns)
    if len(decoded) != len(rows):
        raise ColdVerifyError(
            f"{model_key} {test_type}: {len(rows)} rows encoded, "
            f"{len(decoded)} decoded")
    for index, (raw, cold) in enumerate(zip(rows, decoded, strict=True)):
        for col in columns:
            if _get(raw, col) != cold.get(col):
                raise ColdVerifyError(
                    f"{model_key} {test_type} id={_get(raw, 'id')}: "
                    f"column {col} {_get(raw, col)!r} != {cold.get(col)!r}")
        if project is not None and project(dict(raw)) != project(cold):
            raise ColdVerifyError(
                f"{model_key} {test_type} id={_get(raw, 'id')}: "
                "projected row differs after the round trip")
        if index and cold["ts_epoch"] < decoded[index - 1]["ts_epoch"]:
            raise ColdVerifyError("decoded rows are not in (ts_epoch, id) order")
    return chunk


# ── Chunk table access (caller owns the connection and lock) ───────────────


def overlapping_chunks(conn, kind: str, *, model_key: str | None = None,
                       test_type: str | None = None,
                       since: float | None = None,
                       until: float | None = None,
                       finals_only: bool = True,
                       oldest_first: bool = False) -> list:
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
            where.append("max_ts >= ?")
            params.append(since)
        if until is not None:
            where.append("min_ts <= ?")
            params.append(until)
    else:
        if since is not None:
            where.append("period_start + period_seconds > ?")
            params.append(since)
        if until is not None:
            where.append("period_start <= ?")
            params.append(until)
    order = "period_start ASC" if oldest_first else "period_start DESC"
    # Iterate instead of fetchall(): the reconcile path runs on a connection
    # that refuses to materialise a query, and the chunk metadata list is small
    # enough that the only cost of streaming is the list we build anyway.
    return list(conn.execute(
        f"SELECT {', '.join(METADATA_COLUMNS)} FROM cold_chunks "
        f"WHERE {' AND '.join(where)} ORDER BY {order}",
        params,
    ))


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
    "min_ts, max_ts, min_id, max_id, max_success_ts, payload_len, "
    "payload_sha256, payload) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_UPDATE_SQL = (
    "UPDATE cold_chunks SET period_seconds = ?, codec = ?, encoding_version = ?, "
    "row_count = ?, decode_row_cap = ?, min_ts = ?, max_ts = ?, "
    "min_id = ?, max_id = ?, max_success_ts = ?, payload_len = ?, "
    "payload_sha256 = ?, payload = ? "
    "WHERE kind = ? AND model_key = ? AND test_type = ? AND period_start = ?"
)


def _insert_params(chunk) -> tuple:
    return (
        chunk["kind"], chunk["model_key"], chunk["test_type"],
        chunk["period_start"], chunk["period_seconds"], chunk["codec"],
        chunk["encoding_version"], chunk["row_count"], chunk["decode_row_cap"],
        chunk["min_ts"], chunk["max_ts"], chunk["min_id"], chunk["max_id"],
        chunk["max_success_ts"], chunk["payload_len"],
        chunk["payload_sha256"], chunk["payload"],
    )


def _update_params(chunk) -> tuple:
    return (
        chunk["period_seconds"], chunk["codec"], chunk["encoding_version"],
        chunk["row_count"], chunk["decode_row_cap"], chunk["min_ts"],
        chunk["max_ts"], chunk["min_id"], chunk["max_id"],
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
    and re-verified, and the table row is replaced. Returns ``inserted`` or
    ``merged``.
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
    merged = {_get(row, "id"): row for row in decode_chunk(existing, columns)}
    for row in rows:
        merged[_get(row, "id")] = row
    # ``encode_verified`` requires the decoded rows in ``(ts_epoch, id)``
    # order. Sorting by id alone let a stray raw row with an older timestamp
    # but a newer id sit at the end, so every merge of it raised and the group
    # backed off forever while its raw row stayed.
    ordered = sorted(
        merged.values(),
        key=lambda row: (_get(row, "ts_epoch"), _get(row, "id")),
    )
    rebuilt = encode_verified(
        ordered, chunk["model_key"], chunk["test_type"], columns=columns,
        codec=codec, level=level, project=project,
        row_cap=int(existing["decode_row_cap"] or 0),
    )
    # The merge inherits both promises: the chunk that is already stored was
    # legally readable under its own ceiling, and the new batch under the live
    # one. Lowering either config afterwards must not invalidate the result.
    rebuilt["decode_row_cap"] = max(
        int(rebuilt["decode_row_cap"]),
        int(existing["decode_row_cap"] or 0),
    )
    rebuilt["period_start"] = chunk["period_start"]
    rebuilt["period_seconds"] = chunk["period_seconds"]
    conn.execute(_UPDATE_SQL, _update_params(rebuilt))
    invalidate(*_identity(rebuilt))
    return "merged"


def replace_chunk_rows(conn, chunk, rows, *, columns, codec: str,
                       level: int, project=None) -> int:
    """Replace one chunk's contents with ``rows`` (delete when empty).

    Used by the retention and archive prunes, which remove a trailing slice of
    one period. Returns the number of rows removed.
    """
    removed = int(chunk["row_count"] or 0) - len(rows)
    if not rows:
        delete_chunk(conn, chunk)
        return removed
    rebuilt = encode_verified(
        rows, chunk["model_key"], chunk["test_type"], columns=columns,
        codec=codec, level=level, project=project,
        row_cap=int(chunk["decode_row_cap"] or 0),
    )
    # A trim only removes rows; it never lowers the ceiling the surviving
    # payload was promised under (the chunk may still exceed a reduced live
    # config, and its replacement must remain readable).
    rebuilt["decode_row_cap"] = max(
        int(rebuilt["decode_row_cap"]),
        int(chunk["decode_row_cap"] or 0),
    )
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

# One decoded row costs a dict plus its values; the estimate charges the
# payload twice and 2 KiB per row so a chunk counts at its real order of
# magnitude rather than its compressed size.
_ROW_BYTES_ESTIMATE = 2048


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
    """Decode through the bounded cache (0 MB disables it)."""
    store = cache()
    key = store.key(chunk)
    rows = store.get(key)
    if rows is not None:
        return rows
    rows = decode_chunk(chunk, columns)
    payload_len = _get(chunk, "payload_len")
    stored_bytes = payload_len if _is_int(payload_len) else 0
    size = len(rows) * _ROW_BYTES_ESTIMATE + stored_bytes * 2
    store.put(key, rows, size)
    return rows
