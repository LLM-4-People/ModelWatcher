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

_CODECS = {
    "zlib": lambda data, level: zlib.compress(data, level),
    "lzma": lambda data, level: lzma.compress(data, preset=level),
}
_DECODERS = {
    "zlib": zlib.decompress,
    "lzma": lzma.decompress,
}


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
                codec: str = "zlib", level: int = 9) -> dict:
    """Encode one chunk. Returns its chunk metadata plus ``payload`` bytes."""
    if not rows:
        raise ColdEncodingError("refusing to encode an empty chunk")
    encoder = _CODECS.get(codec)
    if encoder is None:
        raise ColdEncodingError(f"unknown codec {codec!r}")
    _check_finite(rows, columns)
    cols = _payload_columns(rows, columns)
    body = []
    for row in rows:
        body.append([
            _timestamp_delta(_get(row, "ts_epoch"), _get(row, "timestamp"))
            if col == "_t" else _get(row, col)
            for col in cols
        ])
    raw = orjson.dumps({"v": ENCODING_VERSION, "cols": cols, "rows": body})
    payload = encoder(raw, level)
    return {
        "kind": KIND_TEST_RESULT,
        "model_key": model_key,
        "test_type": test_type,
        "codec": codec,
        "encoding_version": ENCODING_VERSION,
        "payload_len": len(payload),
        "payload_sha256": hashlib.sha256(raw).digest(),
        "payload": payload,
        **summarize(rows),
    }


def _decompress(meta) -> bytes:
    codec = _get(meta, "codec")
    decoder = _DECODERS.get(codec)
    if decoder is None:
        raise ColdChunkCorrupt(f"unknown codec {codec!r}")
    try:
        raw = decoder(_get(meta, "payload"))
    except Exception as e:
        raise ColdChunkCorrupt(f"payload does not decompress as {codec}") from e
    expected = _get(meta, "payload_sha256")
    if expected is not None and hashlib.sha256(raw).digest() != bytes(expected):
        raise ColdChunkCorrupt("payload digest does not match the stored sha256")
    return raw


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
    if document.get("v") != ENCODING_VERSION:
        raise ColdChunkCorrupt(f"payload version {document.get('v')!r} disagrees")
    cols = document.get("cols")
    if not isinstance(cols, list) or "id" not in cols:
        raise ColdChunkCorrupt("payload columns are missing the row id")
    model_key = _get(meta, "model_key")
    provider = parse_model_key(model_key)[0]
    rows = []
    for values in document.get("rows", ()):
        stored = dict.fromkeys(columns)
        stored["model_key"] = model_key
        stored["provider"] = provider
        stored["test_type"] = _get(meta, "test_type")
        if len(values) != len(cols):
            raise ColdChunkCorrupt(
                f"row width {len(values)} disagrees with {len(cols)} columns")
        for col, value in zip(cols, values, strict=True):
            if col == "_t":
                stored["timestamp"] = _stamp_from_delta(stored["ts_epoch"], value)
            else:
                stored[col] = value
        rows.append(stored)
    return rows


def encode_verified(rows, model_key: str, test_type: str, *, columns,
                    codec: str = "zlib", level: int = 9, project=None) -> dict:
    """Encode, decode, and compare every field of every row.

    The comparison is the fold's whole safety argument: a chunk may only
    replace raw rows after its own payload reproduces them. ``project`` is the
    database's ``_row_to_dict``, so the served shape is proved too, not only
    the stored columns. Any mismatch raises and the caller rolls back.
    """
    chunk = encode_rows(rows, model_key, test_type, columns=columns,
                        codec=codec, level=level)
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
    extents. Selection is metadata only; how many chunks a page decodes is
    decided by the bridge, which counts the rows the page's own predicate
    accepts (a chunk's ``row_count`` says nothing about that).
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
        f"SELECT * FROM cold_chunks WHERE {' AND '.join(where)} ORDER BY {order}",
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


_INSERT_SQL = (
    "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
    "period_seconds, codec, encoding_version, row_count, min_ts, max_ts, "
    "min_id, max_id, max_success_ts, payload_len, payload_sha256, payload) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_UPDATE_SQL = (
    "UPDATE cold_chunks SET period_seconds = ?, codec = ?, encoding_version = ?, "
    "row_count = ?, min_ts = ?, max_ts = ?, min_id = ?, max_id = ?, "
    "max_success_ts = ?, payload_len = ?, payload_sha256 = ?, payload = ? "
    "WHERE kind = ? AND model_key = ? AND test_type = ? AND period_start = ?"
)


def _insert_params(chunk) -> tuple:
    return (
        chunk["kind"], chunk["model_key"], chunk["test_type"],
        chunk["period_start"], chunk["period_seconds"], chunk["codec"],
        chunk["encoding_version"], chunk["row_count"], chunk["min_ts"],
        chunk["max_ts"], chunk["min_id"], chunk["max_id"],
        chunk["max_success_ts"], chunk["payload_len"],
        chunk["payload_sha256"], chunk["payload"],
    )


def _update_params(chunk) -> tuple:
    return (
        chunk["period_seconds"], chunk["codec"], chunk["encoding_version"],
        chunk["row_count"], chunk["min_ts"], chunk["max_ts"], chunk["min_id"],
        chunk["max_id"], chunk["max_success_ts"], chunk["payload_len"],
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
    merged = {_get(row, "id"): row for row in decode_chunk(existing, columns)}
    for row in rows:
        merged[_get(row, "id")] = row
    ordered = [merged[key] for key in sorted(merged)]
    rebuilt = encode_verified(
        ordered, chunk["model_key"], chunk["test_type"], columns=columns,
        codec=codec, level=level, project=project,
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
    )
    rebuilt["period_start"] = chunk["period_start"]
    rebuilt["period_seconds"] = chunk["period_seconds"]
    conn.execute(_UPDATE_SQL, _update_params(rebuilt))
    invalidate(*_identity(rebuilt))
    return removed


def delete_chunk(conn, chunk) -> int:
    """Delete one chunk row and its cache entry; returns its row count."""
    conn.execute(
        "DELETE FROM cold_chunks WHERE kind = ? AND model_key = ? "
        "AND test_type = ? AND period_start = ?", _identity(chunk),
    )
    invalidate(*_identity(chunk))
    return int(chunk["row_count"] or 0)


# ── Decoded-chunk cache ────────────────────────────────────────────────────

# One decoded row costs a dict plus its values; the estimate charges the
# payload twice and 1 KiB per row so a chunk counts at its real order of
# magnitude rather than its compressed size.
_ROW_BYTES_ESTIMATE = 1024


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
        digest = _get(chunk, "payload_sha256") or b""
        return (
            _get(chunk, "kind"), _get(chunk, "model_key"),
            _get(chunk, "test_type"), _get(chunk, "period_start"),
            _get(chunk, "encoding_version"), bytes(digest)[:8],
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
    size = len(rows) * _ROW_BYTES_ESTIMATE + int(_get(chunk, "payload_len") or 0) * 2
    store.put(key, rows, size)
    return rows
