"""The cold tier: read bridge, fold mechanics, and chunk rewrites.

``backend/db.py`` keeps the integration points - the writer transaction
``fold_cold_once()`` owns, the ``cold_fold_loop()`` executor pacing, the public
readers, retention orchestration, and ``init``/``close`` - and calls into this
module for everything that only the compressed tier knows how to do. At module
load it imports stdlib, ``backend.state``, and ``backend.coldstore`` only: the
writer connection, its lock, and the two cross-cutting callables (the served-row
projection and the log sanitizer) are arguments, so it adds no import edge and
can never form a cycle with ``db``. ``backend.security`` is imported lazily
inside ``_sanitize_text()`` (for ``single_line``), which is why it is not in
that load-time list.

Rows older than ``metrics.raw_detail_window_seconds`` - as it stood when the
period became due - are folded into one compressed chunk per
``(model_key, test_type, period)``. The window is a fold frontier, not a
storage guarantee: a period that was already due stays folded if a hot reload
later enlarges the window, and a period the retained history reaches can hold
rows that a raised ``recent_history``/``uptime_window`` now includes. The
window-aware readers therefore union the chunk with ``test_results`` through
``_cold_rows`` (``recent_history``, the uptime aggregate, the newest-slot
loaders, and every chart/history reader); when no chunk overlaps, the union is
the exact raw text and plan. The SQL text - and therefore the bucket, rounding,
and ordering semantics - does not change; only the rows it sees do.

The name is deliberate. ``cold_db`` sorts before ``db`` (and before every
importer) in path order, so a fast-forward writes this module before the module
that imports it. The deployment hot-reloads from a bind-mounted checkout while
a ``git pull`` lands, so the tree has to be importable at every intermediate
step; a ``db_cold.py`` would sort after ``db.py`` and leave a window where the
importer exists without its module.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections import deque

import backend.coldstore as coldstore
import backend.state as st
from backend.coltypes import usable_ts_sql

COLD_KIND = coldstore.KIND_TEST_RESULT
RAW_SOURCE = "test_results"


class ColdWindowTooLarge(Exception):
    """A read window holds more rows than the caller's latency budget allows.

    Raised by :func:`_cold_rows` before any chunk is decoded, so refusing a
    huge window costs one chunk-metadata scan plus one indexed ``COUNT``
    instead of the aggregation it avoids - no chunk payload is read.
    ``rows`` is the conservative estimate (every whole overlapping chunk plus
    the exact raw rows in the window) and ``limit`` the budget it exceeded.
    """

    def __init__(self, rows: int, limit: int):
        self.rows = rows
        self.limit = limit
        super().__init__(f"window holds {rows} rows (limit {limit})")


# One owner for every operation whose transient is priced by the container's
# single-chart term: a page-less chart build (``routes._run_window_read``), a
# timeline page whose selected chunk advertises more than
# ``state.MAX_PAGE_DECODE_BYTES``, the cold fold's encode/verify, and a
# straddler rewrite. It is process-wide and blocking because those operations
# run on worker threads (the shared model-read worker and the db-owned write
# executor); the async gate keeps its own 503/wait contract for whole-window
# route admission. Re-entrant rather than a bare ``BoundedSemaphore(1)``: a
# chart builder that adopts a re-created cache entry may reach a paged history
# read on the same worker thread, and a non-reentrant owner would deadlock
# against itself. Across threads the exclusive lock is exactly one operation
# at a time.
_HEAVY_CHUNK_OPERATION = threading.RLock()


@contextlib.contextmanager
def heavy_chunk_operation():
    """Serialize one heavy chunk operation across worker threads.

    Acquired inside the worker, never on the event loop: a chart holds it for
    the builder call, a heavy timeline page for its bridge fill, the cold fold
    for its encode/verify, and a straddler rewrite for its stage/replace. The
    ``finally`` release covers every exit, including an exception or a
    cancelled worker.
    """
    _HEAVY_CHUNK_OPERATION.acquire()
    try:
        yield
    finally:
        _HEAVY_CHUNK_OPERATION.release()


def _chunk_needs_heavy_admission(chunk) -> bool:
    """Whether this page's fill also takes the shared heavy-operation owner.

    The chunk's advertised decoded byte ceiling (``row_count`` x 8 KiB, clamped
    to the absolute ``state.MAX_DECODE_BYTES``) selects a page that should
    serialize with the cold fold: a legal 20k-row period decodes tens of MiB,
    while a normal daily chunk stays below ``state.MAX_PAGE_DECODE_BYTES``.
    This is no longer a memory-admission boundary - every timeline page is
    built on the one shared model-read worker (``state.WINDOW_READ_CONCURRENCY``),
    which bounds the per-thread decode arenas. The owner only keeps a heavy
    page from stacking a fold/chart transient on the DB write executor.
    """
    try:
        row_count = chunk["row_count"]
    except (IndexError, KeyError):
        row_count = None
    return (coldstore.decoded_bytes_for_rows(row_count)
            > st.MAX_PAGE_DECODE_BYTES)


# SQL spelling of coldstore.period_start(): FLOOR keeps a row that lands
# exactly on a boundary in the period that starts there.
_SQL_PERIOD = "FLOOR(ts_epoch / ?) * ?"

# The columns a chunk must carry: every column the live ``test_results`` has,
# in its order. That is ``("id", *_RESULT_COLUMNS)`` on a current database, but
# older databases keep legacy columns the INSERT never names (e.g.
# ``tps_estimated``); ``_row_to_dict`` serves every non-null column, so dropping
# them would silently change the history payload. Discovered once per
# generation from the table itself, never from a second hand-written list.
_columns_cache: tuple | None = None

# A group the fold cannot encode (a legacy non-finite value, an unusable
# timestamp, an id/ts order a backfill broke) is refused on its own savepoint
# so it cannot hold back every other period. The refusal is remembered in
# memory with exponential backoff - a restart clears it, so the row is retried
# once per process even if nobody fixes it - and each refusal logs one ERROR
# per backoff window instead of one per pass.
_REFUSAL_BASE_DELAY = 60.0
_REFUSAL_MAX_DELAY = 6 * 3600.0
_MAX_REFUSALS = 256
_refusals: dict[tuple, dict] = {}

# A chunk whose payload cannot be decoded on an aggregate, startup, or
# retention path is quarantined instead of refusing the whole operation: the
# reader skips it, one ERROR names the model/type/period/cause per database
# generation, and ``cold_corrupt_chunks()`` keeps the periods visible for an
# operator. Exactness readers (a history page, a chart range) still raise, so a
# damaged tier can never serve wrong rows silently. The view is per process and
# a restart clears it; ``verify_cold_store.py --audit`` re-derives it from disk.
_MAX_CORRUPT_ENTRIES = 256
_corrupt: dict[tuple, dict] = {}

# The last due group the rotating fold scan returned, as
# ``(period_start, model_key, test_type)``. The refusal registry is capped
# (``_MAX_REFUSALS``), so the select window (``batch + refusal_count()``) cannot
# see past a longer poisoned prefix; the scan resumes after this cursor and
# wraps when a window is short or empty. Per process, like the other two
# registries: a restart re-derives the due set from the rows themselves.
_fold_scan_after: tuple | None = None

# Both registries are shared by callables that run on different executors: the
# writer thread folds and prunes, the default executor runs the startup loaders
# and readers, and init/close reset a generation. One lock owns every mutation,
# eviction, skipped-counter update, and view snapshot; it is never held across
# SQLite work or a log call, so it cannot order against the writer lock.
_registry_lock = threading.Lock()


def cold_codec() -> tuple[str, int]:
    """The configured codec and compression level for every new chunk."""
    return st.c.cold_codec, st.c.cold_codec_level


def load_cold_columns(conn, lock) -> None:
    """Snapshot the stored column list once per connection generation."""
    global _columns_cache
    with lock:
        _columns_cache = tuple(
            row[1] for row in conn.execute("PRAGMA table_info(test_results)"))


def cold_columns(conn=None) -> tuple:
    """Every stored ``test_results`` column (see ``_columns_cache``).

    ``conn`` is the live-query fallback for a generation whose snapshot has not
    been taken yet; with neither a snapshot nor a connection the database is
    closed, the same refusal every other read of a closed database raises.
    """
    if _columns_cache is None and conn is not None:
        return tuple(row[1] for row in
                     conn.execute("PRAGMA table_info(test_results)"))
    if _columns_cache is None:
        raise sqlite3.ProgrammingError("database is closed")
    return _columns_cache


def reset_columns() -> None:
    """Forget the column snapshot (the connection generation is going away)."""
    global _columns_cache
    _columns_cache = None


def reset_generation() -> None:
    """Forget per-generation fold state: refusals, quarantines, scan cursor.

    All three name periods of one database file: retrying a refusal, keeping a
    quarantine, or resuming a rotation against the next file would describe
    chunks that are not there.
    """
    global _fold_scan_after
    with _registry_lock:
        _refusals.clear()
        _corrupt.clear()
        _fold_scan_after = None


def cold_corrupt_chunks() -> list[dict]:
    """Chunks quarantined on a tolerant path, with period, cause, and skips.

    Read-only operator view for the same policy the fold refusals expose: each
    entry names one ``(model, test type, period)`` whose payload could not be
    decoded, the sanitized cause, and how many tolerant passes skipped it. An
    exactness read of the same chunk still raises; this list says which periods
    an operator must repair or remove.
    """
    with _registry_lock:
        # A corrupt period may be text where a number is expected; sort the
        # rendered key so mixed types can never raise out of the operator view.
        entries = sorted(
            _corrupt.items(),
            key=lambda item: tuple(str(part) for part in item[0]),
        )
    return [dict(entry) for _key, entry in entries]


_STORED_GEOMETRY_COLUMNS = (
    "kind", "model_key", "test_type", "period_start", "period_seconds",
    "row_count", "decode_row_cap", "min_ts", "max_ts", "min_id", "max_id",
    "max_success_ts",
)


def validate_stored_cold_geometry(conn) -> None:
    """Refuse boot when stored chunk geometry cannot be decoded safely.

    The boot contract promises a ``RuntimeError`` naming the damaged chunk and
    the repair, never a raw ``ValueError``/``TypeError`` from ``int()`` or
    period arithmetic. ``db._stored_cold_periods`` calls this before it
    compares the configured period with the store; the validator raises
    ``ColdChunkCorrupt`` at the data boundary and this wrapper turns it into
    the documented boot refusal.

    The boot check runs before ``migrations.run_migrations()``, so a pre-v42
    store has no ``decode_row_cap`` column yet. Select only the geometry
    columns this database actually owns: ``validate_chunk_geometry`` already
    treats absent optional columns as allowed and ``stored_decode_row_cap``
    returns 0 when the cap is absent. A current table still selects and
    validates every field.
    """
    present = {
        row[1] for row in conn.execute("PRAGMA table_info(cold_chunks)")
    }
    columns = [name for name in _STORED_GEOMETRY_COLUMNS if name in present]
    if not columns:
        return
    rows = conn.execute(f"SELECT {', '.join(columns)} FROM cold_chunks")
    for row in rows:
        try:
            coldstore.validate_chunk_geometry(row)
            coldstore.stored_decode_row_cap(row)
        except coldstore.ColdChunkCorrupt as exc:
            raise RuntimeError(
                "cold_chunks chunk "
                f"{row['model_key']!r} {row['test_type']!r} "
                f"period={coldstore.period_label(row['period_start'])} is "
                f"unreadable: {exc}. Restore the pre-upgrade database pair or "
                "rebuild the cold tier from an export"
            ) from exc


def _bounded_cause(exc: Exception, sanitize) -> str:
    """One line naming a decode failure, bounded like every external message."""
    text = _sanitize_text(str(exc), 300, sanitize)
    return " ".join(text.split())[:300]


def _sanitize_text(text: str, limit: int = 300, sanitize=None) -> str:
    """One line of external text for a log record.

    Every caller may pass the database's ``single_line`` (the normal writer
    path does). ``cold_db``'s documented load-time edges are ``state`` and
    ``coldstore``, so the fallback resolves the shared rule lazily instead of
    adding a third edge. The rule is applied unconditionally, even when a
    caller supplies a sanitizer: a log sink must not depend on its caller's
    choice to be line-safe. A missing callable is never allowed to crash the
    sink, which is what passing ``sanitize=None`` from a tolerant read path
    used to do.
    """
    if sanitize is not None:
        text = sanitize(text, limit)
    from backend.security import single_line

    return single_line(text, limit)


def _log_key(value, sanitize=None) -> str:
    """A model key or test type rendered for exactly one log line."""
    return _sanitize_text(str(value), st.MAX_MODEL_KEY_LEN, sanitize)


def _quarantine_chunk(chunk, exc: Exception, sanitize=None) -> None:
    """Record one unreadable chunk and report it once per database generation.

    The one owner of the corrupt-chunk log line: repeated aggregate passes and
    restart-free retries must not flood the log with the same period. The
    counter still moves, so ``cold_corrupt_chunks()`` shows it is being hit.
    ``model_key``/``test_type`` are data read from disk: they are single-lined
    here so a key carrying a newline, ESC, NUL, or U+2028 cannot forge extra
    log lines. The period spelling is type-tolerant too: a TEXT period is
    exactly one of the corrupt values this records, and formatting it must not
    raise while trying to quarantine it.
    """
    key = (chunk["kind"], chunk["model_key"], chunk["test_type"],
           chunk["period_start"])
    with _registry_lock:
        entry = _corrupt.get(key)
        first_sighting = entry is None
        if first_sighting:
            if len(_corrupt) >= _MAX_CORRUPT_ENTRIES:
                # The oldest key is only a hint: an eviction from another
                # thread may already have removed it, so never pop it bare.
                oldest = next(iter(_corrupt), None)
                if oldest is not None:
                    _corrupt.pop(oldest, None)
            entry = {
                "model_key": key[1],
                "test_type": key[2],
                "period_start": key[3],
                "cause": _bounded_cause(exc, sanitize),
                "skipped": 0,
            }
            _corrupt[key] = entry
        entry["skipped"] += 1
    if first_sighting:
        # One line per damaged chunk per generation; logged outside the lock.
        st.log.error(
            "Cold chunk quarantined %s %s period=%s: %s",
            _log_key(entry["model_key"], sanitize),
            _log_key(entry["test_type"], sanitize),
            coldstore.period_label(entry["period_start"]), entry["cause"],
        )


def _decode_chunk(conn, chunk, columns):
    """Decode one selected chunk, reading its payload only on a cache miss.

    ``coldstore.overlapping_chunks`` returns metadata only, so every decode
    site hydrates its chunk here immediately before decoding it. The
    decoded-chunk cache is consulted first: a warm chunk is served without a
    payload read at all, and the cache key includes the payload digest, so a
    payload that changed behind unchanged metadata cannot reuse a warm decode.
    """
    store = coldstore.cache()
    if store.get(store.key(chunk)) is None:
        chunk = coldstore.hydrate_chunk(conn, chunk)
    return coldstore.decode_cached(chunk, columns)


def _iter_decoded_chunk(conn, chunk, columns):
    """Yield one chunk's rows without caching or materialising the list.

    The whole-window bridge and the retention/prune rewrites consume this: a
    full decoded chunk in the cache (or in a local list) held beside the next
    chunk's decode is what made a two-chunk window exceed the container. The
    payload is hydrated immediately before the decode, one chunk at a time.
    """
    meta = coldstore.hydrate_chunk(conn, chunk)
    return coldstore.decode_chunk_iter(meta, columns)


def _decode_or_quarantine(conn, chunk, columns, sanitize=None):
    """Decode for a tolerant reader; return None when the chunk is quarantined.

    The one owner of the startup/aggregate/retention policy: a corrupt payload
    is recorded and skipped, never raised. Exactness readers keep calling
    ``_decode_chunk`` directly so a damaged page cannot be served.
    ``ColdStoreError`` is the intended refusal vocabulary, but a payload only
    has to be *digest-valid* to reach here, so any conversion failure is a
    corrupt chunk too - catching ``Exception`` (never ``BaseException``) keeps
    a shape bug from refusing the boot without swallowing a cancellation.
    """
    try:
        return _decode_chunk(conn, chunk, columns)
    except Exception as exc:
        _quarantine_chunk(chunk, exc, sanitize)
        return None


def refusal_count() -> int:
    """Groups currently backed off (what the fold batch over-selects by)."""
    with _registry_lock:
        return len(_refusals)


def model_has_chunks(conn, model_key: str) -> bool:
    """Whether a model retains any cold chunk (a damaged one still counts)."""
    return conn.execute(
        "SELECT 1 FROM cold_chunks WHERE kind = ? AND model_key = ? LIMIT 1",
        (COLD_KIND, model_key),
    ).fetchone() is not None


def _raw_rows_are_newest(conn, where_sql, where_params, chunks,
                         window_until) -> bool:
    """True when every raw row of this page is newer than every chunk row.

    The normal fold frontier is "cold rows are older than raw rows", and a
    descending page may then return the raw rows alone. A refused fold group
    (or a manual backdate) breaks it: the raw rows it keeps can be older than
    a newer folded chunk, so the cheap path would return them and skip the
    folded rows. ``window_until`` caps a chunk's period end at the page's
    inclusive upper bound, because rows above the window cannot reach the page.
    """
    raw_min = conn.execute(
        f"SELECT MIN(ts_epoch) FROM test_results WHERE {where_sql}", where_params
    ).fetchone()[0]
    if raw_min is None:
        return True
    edge = max(
        chunk["period_start"] + chunk["period_seconds"]
        if window_until is None else
        min(chunk["period_start"] + chunk["period_seconds"], window_until)
        for chunk in chunks
    )
    return raw_min >= edge


def _remaining_edges(chunks, oldest_first: bool) -> list[float]:
    """Extreme extent of every chunk at or after each index (suffix min/max).

    Ascending pages need the oldest remaining start, descending pages the
    newest remaining end. Period lengths are per chunk, so an older chunk can
    reach past a newer one; the suffix arrays give the true edge in one pass.
    """
    edges = [0.0] * len(chunks)
    edge = None
    for index in range(len(chunks) - 1, -1, -1):
        chunk = chunks[index]
        extent = (
            chunk["period_start"] if oldest_first
            else chunk["period_start"] + chunk["period_seconds"]
        )
        edge = extent if edge is None else (
            min(edge, extent) if oldest_first else max(edge, extent)
        )
        edges[index] = edge
    return edges


def _page_is_full(conn, where_sql, where_params, boundary, side,
                  page_limit) -> bool:
    """Whether the union already holds ``page_limit`` rows past ``boundary``."""
    held = conn.execute(
        "SELECT COUNT(*) FROM (SELECT * FROM test_results "
        "UNION ALL SELECT * FROM temp.cold_rows) "
        f"WHERE {where_sql} AND ts_epoch {side} ?",
        (*where_params, boundary),
    ).fetchone()[0]
    return held >= page_limit


def _page_row_matches(row, since, until, finals_only: bool, *,
                      before=None, before_id=None, ascending: bool) -> bool:
    """Whether a decoded row satisfies the page's own row predicate.

    A paged reader's SQL predicate is built from model/test type (the chunk
    selection already proved both), the resolved inclusive time bounds, the
    direction-relative cursor, and - only for a finals reader - the retry
    exclusion. The decoded row's model/type identity is verified against the
    chunk metadata by the decoder, and ``ts_epoch`` is validated as a served
    timestamp, so these are the only row-level tests the temp-table row must
    pass before it can reach the final ``ORDER BY`` slice.

    The cursor must be reproduced exactly: ``until`` is already narrowed to the
    cursor by the caller, but its equality is inclusive. A chunk's newest
    ``page_limit`` rows would otherwise include the cursor row itself and the
    final strict predicate would return a short page. A lone ``before`` (no
    ``before_id``) is strict in SQL too, so a cursor-equal row is outside the
    page in both directions; the composite cursor compares the id only on the
    equal timestamp.
    """
    ts = row.get("ts_epoch")
    if ts is None:
        return False
    if since is not None and ts < since:
        return False
    if until is not None and ts > until:
        return False
    if before is not None:
        if ascending:
            if ts < before:
                return False
            if ts == before and (before_id is None
                                 or (row.get("id") or 0) <= before_id):
                return False
        else:
            if ts > before:
                return False
            if ts == before and (before_id is None
                                 or (row.get("id") or 0) >= before_id):
                return False
    return not finals_only or row.get("retry_attempt") is None


def _insert_paged_chunk(conn, chunk, columns, insert, decode_columns,
                        tolerant: bool, *, since, until, page_limit: int,
                        newest_first: bool, finals_only: bool,
                        before=None, before_id=None) -> bool:
    """Stream one paged-read chunk and insert at most ``page_limit`` rows.

    A page needs at most ``page_limit`` rows from any one chunk: the final
    ``ORDER BY (ts_epoch, id)`` slice can take no more, and a descending page's
    newest N global rows must be among each chunk's newest N rows. The chunk is
    still decoded to its end so the decoder's metadata verification (and a
    tolerant quarantine) completes; only the temp-table insert is bounded.
    Memory is the decoder's streaming document plus a ``page_limit``-sized
    deque - never the whole-chunk Python list the retired
    ``_insert_cached_chunk`` built.

    A tolerant read contributes either every row of a chunk or none, so the
    savepoint makes a late decode failure all-or-nothing exactly like
    :func:`_insert_streamed_chunk`. Returns ``False`` for a quarantined chunk;
    exactness errors propagate.
    """
    if tolerant:
        conn.execute("SAVEPOINT cold_fill_chunk")
    decoded = None
    try:
        store = coldstore.cache()
        cached = store.get(store.key(chunk))
        # A warm small-read cache is already the chunk's representation;
        # iterating it adds no list. A cold page streams instead of filling the
        # cache, which is what keeps a 20k chunk out of the heap.
        decoded = (iter(cached) if cached is not None
                   else _iter_decoded_chunk(conn, chunk, decode_columns))
        if newest_first:
            held: deque = deque(maxlen=page_limit)
            for row in decoded:
                if _page_row_matches(
                        row, since, until, finals_only, before=before,
                        before_id=before_id, ascending=False):
                    held.append(row)
            row_source = held
        else:
            def oldest_rows():
                held_count = 0
                for row in decoded:
                    if not _page_row_matches(
                            row, since, until, finals_only, before=before,
                            before_id=before_id, ascending=True):
                        continue
                    if held_count >= page_limit:
                        # Keep draining the decoder so its end-of-chunk
                        # metadata verification still runs.
                        continue
                    held_count += 1
                    yield row
            row_source = oldest_rows()

        conn.executemany(
            insert, ([row.get(col) for col in columns] for row in row_source))
    except BaseException as exc:
        if tolerant:
            conn.execute("ROLLBACK TO cold_fill_chunk")
            conn.execute("RELEASE cold_fill_chunk")
        decoded = None
        if tolerant and isinstance(exc, coldstore.ColdStoreError):
            _quarantine_chunk(chunk, exc)
            return False
        raise
    decoded = None
    if tolerant:
        conn.execute("RELEASE cold_fill_chunk")
    return True


def _insert_streamed_chunk(conn, chunk, columns, insert, decode_columns,
                           tolerant: bool) -> bool:
    """Insert one whole-window chunk row by row, never materialising its list.

    A tolerant read must contribute either every row of a chunk or none: a
    decode that fails on a later row has already inserted its earlier rows, so
    the savepoint makes the quarantine all-or-nothing. Returns ``False`` when
    a tolerant decode quarantined the chunk; exactness errors propagate.
    """
    if tolerant:
        conn.execute("SAVEPOINT cold_fill_chunk")
    decoded = None
    try:
        decoded = _iter_decoded_chunk(conn, chunk, decode_columns)
        conn.executemany(
            insert, ([row.get(col) for col in columns] for row in decoded))
    except BaseException as exc:
        if tolerant:
            conn.execute("ROLLBACK TO cold_fill_chunk")
            conn.execute("RELEASE cold_fill_chunk")
        decoded = None
        if tolerant and isinstance(exc, coldstore.ColdStoreError):
            _quarantine_chunk(chunk, exc)
            return False
        raise
    decoded = None
    if tolerant:
        conn.execute("RELEASE cold_fill_chunk")
    return True


def _raw_page_satisfies(conn, where_sql, where_params, page_limit, chunks,
                        window_until) -> bool:
    """Whether the raw rows alone already fill a descending page."""
    raw_held = conn.execute(
        f"SELECT COUNT(*) FROM test_results WHERE {where_sql}", where_params
    ).fetchone()[0]
    return raw_held >= page_limit and _raw_rows_are_newest(
        conn, where_sql, where_params, chunks, window_until)


def _create_cold_rows_table(conn) -> tuple[list[str], str]:
    """Create and index the temp table; return its columns and insert SQL."""
    conn.execute("CREATE TEMP TABLE cold_rows AS SELECT * FROM test_results WHERE 0")
    # Index before the rows arrive: the in-loop page-budget count queries the
    # union with the reader's ``model_key``/``ts_epoch`` predicate, so an index
    # created after the loop left every budget check scanning the temp table.
    conn.execute("CREATE INDEX temp.idx_cold_ts ON cold_rows (ts_epoch, id)")
    conn.execute(
        "CREATE INDEX temp.idx_cold_model_ts ON cold_rows (model_key, ts_epoch, id)"
    )
    columns = [row[1] for row in conn.execute("PRAGMA table_info(cold_rows)")]
    placeholders = ",".join("?" for _ in columns)
    return columns, (
        f"INSERT INTO temp.cold_rows ({','.join(columns)}) VALUES ({placeholders})"
    )


def _fill_cold_rows(conn, chunks, page, *, oldest_first: bool,
                    window_since=None, window_until=None,
                    finals_only: bool = False,
                    page_before=None, page_before_id=None,
                    tolerant: bool = False) -> bool:
    """Create ``temp.cold_rows``, stream ``chunks`` into it, stop at the page.

    Returns ``False`` when the raw rows alone provably satisfy a descending
    page, in which case nothing was created. ``page`` is the caller's
    ``(where_sql, params, limit)``; the count runs over the same union the page
    SELECT slices, so the bridge never spends its budget on rows the page
    excludes. A paged chunk is decoded by the one streaming decoder and at most
    ``limit`` matching rows are inserted, so a 50-row page never materialises
    the whole 20,000-row chunk or writes it to the temp table.

    The budget is direction-aware: a chunk is skipped only when the union
    already holds ``limit`` rows on the page's side of every undecoded chunk's
    extent - older than the oldest of their starts for an ascending page,
    newer than the newest of their ends for a descending one. Chunk periods are
    per chunk (a period change plus a backdated row leaves an older, longer
    chunk beside a newer, shorter one), so the extreme must be taken over all
    remaining chunks, not just the next one. Raw and decoded rows are counted
    together, so a refused fold group (whose raw rows can be older than a newer
    folded chunk) can neither hide a newer folded chunk from a descending page
    nor make an ascending page substitute the raw tail.

    A page whose selected chunk advertises more than
    ``state.MAX_PAGE_DECODE_BYTES`` takes the shared heavy-chunk-operation
    owner for the fill, so a heavy page cannot stack with the cold fold or a
    chart. That owner is no longer the memory boundary: every timeline page is
    built on one shared model-read worker, so pages cannot overlap regardless
    of chunk size; this branch only serializes a heavy decode with the fold.

    ``tolerant`` decodes what is readable and quarantines a damaged chunk
    instead of raising; the boot/hot-reload projections opt in (the startup
    repair, the startup/adoption history loaders, the SQL uptime aggregate,
    and the reload refill), while an exactness reader must fail rather than
    serve a page that silently lost rows.
    """
    where_sql, where_params, page_limit = page if page is not None else (None, (), 0)
    conn.execute("DROP TABLE IF EXISTS temp.cold_rows")
    if (page is not None and not oldest_first and _raw_page_satisfies(
            conn, where_sql, where_params, page_limit, chunks, window_until)):
        return False
    # Only a byte-cap page needs the fold/chart owner; the shared single-model
    # worker already serializes pages with each other and with charts.
    heavy = page is not None and any(
        _chunk_needs_heavy_admission(chunk) for chunk in chunks)
    with heavy_chunk_operation() if heavy else contextlib.nullcontext():
        columns, insert = _create_cold_rows_table(conn)
        # The true edge of what is still undecoded, for every stopping point.
        remaining_edge = _remaining_edges(chunks, oldest_first)
        # One chunk at a time, one row at a time: the streaming decoder's
        # parsed document is the only full-chunk representation live, and it is
        # released before the next chunk is hydrated. The decoded cache is
        # deliberately bypassed here: a cached full list beside the next decode
        # is the double-hold this loop exists to remove.
        decode_columns = cold_columns(conn)
        newest_first = not oldest_first
        for index, chunk in enumerate(chunks):
            if page is not None:
                inserted = _insert_paged_chunk(
                    conn, chunk, columns, insert, decode_columns, tolerant,
                    since=window_since, until=window_until,
                    page_limit=page_limit, newest_first=newest_first,
                    finals_only=finals_only, before=page_before,
                    before_id=page_before_id)
            else:
                inserted = _insert_streamed_chunk(
                    conn, chunk, columns, insert, decode_columns, tolerant)
            if not inserted or page is None or index + 1 >= len(chunks):
                continue
            # Enough already-held rows beyond the remaining chunks' extreme edge
            # means no undecoded chunk can contribute to this page.
            if _page_is_full(
                conn, where_sql, where_params, remaining_edge[index + 1],
                "<" if oldest_first else ">=", page_limit,
            ):
                break
    return True


def _window_row_count(conn, *, model_key, test_type, since, until) -> int:
    """Exact raw row count for one bridge window.

    Same predicates ``overlapping_chunks`` uses for the window (model, test
    type, ``[since, until]``), so the count and the chunk sum describe the same
    rows. Retry rows count too: the estimate is a latency bound, and a retry
    row is as expensive to aggregate as a final one.
    """
    conditions: list[str] = []
    params: list = []
    if model_key is not None:
        conditions.append("model_key = ?")
        params.append(model_key)
    if test_type is not None:
        conditions.append("test_type = ?")
        params.append(test_type)
    if since is not None:
        conditions.append("ts_epoch >= ?")
        params.append(since)
    if until is not None:
        conditions.append("ts_epoch <= ?")
        params.append(until)
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return conn.execute(
        f"SELECT COUNT(*) FROM test_results{where}", params
    ).fetchone()[0]


def _enforce_window_budget(conn, chunks, row_budget, *, model_key, test_type,
                           since, until) -> None:
    """Refuse a window that exceeds ``row_budget`` before decoding anything.

    The estimate counts every row of every overlapping chunk (a chunk a window
    cuts contributes all of it) plus the exact raw count for the same window.
    It is deliberately conservative and runs inside the caller's snapshot, so a
    fold commit cannot move a period between this count and the decode that
    follows. The raw count runs even when ``chunks`` is empty (folding
    disabled): what the ceiling bounds is the rows a read must aggregate, not
    the storage tier they live in.
    """
    rows = sum(chunk["row_count"] for chunk in chunks)
    rows += _window_row_count(
        conn, model_key=model_key, test_type=test_type, since=since, until=until,
    )
    if rows > row_budget:
        raise ColdWindowTooLarge(rows, row_budget)


@contextlib.contextmanager
def _pinned_read(conn, *, owns_transaction: bool = True):
    """Hold one read snapshot across a multi-statement tolerant scan.

    A tolerant reader selects chunk metadata and later hydrates each payload,
    and a chunk rewrite (a retention delete, an archive prune, a fold merge)
    can commit between those statements on an autocommit connection. The two
    reads would then describe different stores: a deleted chunk is hydrated as
    a ``ColdChunkCorrupt`` ("disappeared before its payload was read") and
    quarantined for a period that is merely gone, while a merged chunk pairs
    its new payload with the pre-merge metadata and is refused on the digest.
    ``BEGIN DEFERRED`` before the first statement pins both reads to one
    snapshot, so a committed rewrite is simply not visible until the next scan.

    Only a connection that is not already in a transaction is pinned: a
    caller-owned transaction (the archive prune, a migration, a reconcile
    write) already holds its snapshot and must not be committed here.
    ``owns_transaction=False`` is that explicit form. Never nest a second
    bridge on the pinned connection - the bridge's temp table has a fixed
    name; it detects the open transaction and adds no boundary of its own.
    """
    owns = bool(owns_transaction) and not conn.in_transaction
    if owns:
        try:
            conn.execute("BEGIN DEFERRED")
        except sqlite3.OperationalError as exc:
            if "within a transaction" not in str(exc):
                raise
            # ``in_transaction`` can be inaccurate behind a connection proxy
            # (the test doubles wrap ``_ReadConn``); SQLite's own refusal means
            # the snapshot already exists, which is exactly what this helper
            # wants. Never claim ownership of a transaction we did not start.
            owns = False
    try:
        yield conn
    except BaseException:
        if owns and conn.in_transaction:
            conn.rollback()
        raise
    finally:
        if owns and conn.in_transaction:
            conn.commit()


@contextlib.contextmanager
def _cold_rows(conn, *, model_key=None, test_type=None, since=None, until=None,
               finals_only=True, oldest_first=False, owns_transaction=True,
               page=None, tolerant=False, row_budget=None,
               page_before=None, page_before_id=None):
    """Yield the ``FROM`` source a reader should use: raw, or raw plus chunks.

    When no chunk can hold a row in the requested window the reader keeps its
    exact ``FROM test_results`` text (and plan). Otherwise the overlapping
    chunks are decoded into ``temp.cold_rows`` - whose schema is copied from
    the real table, so there is no second column list to drift - indexed on
    ``(ts_epoch, id)`` and ``(model_key, ts_epoch)``, and the reader sees the
    union. The temp table is dropped in ``finally``; it is also dropped on
    entry because pooled read connections outlive a crashed consumer.

    ``page`` is the caller's ``(where_sql, params, limit)``; see
    ``_fill_cold_rows``. Its budget is direction-aware and counts raw and cold
    rows together on the page's side of every undecoded chunk, so it does not
    rely on the fold frontier (a refused group can leave raw rows older than a
    newer folded chunk); only the descending fast path checks that frontier
    before trusting the raw rows alone. ``tolerant`` is the boot projection's
    policy: the startup repair, the startup/adoption history loaders, and the
    SQL uptime aggregate quarantine a damaged chunk and union what is readable.

    ``row_budget`` is the whole-window ceiling for readers with no page (a
    modal chart's Max range, a non-time history sort). After the snapshot is
    pinned and the chunk metadata selected, the whole overlapping chunk sum plus
    the exact raw count is compared against it and ``ColdWindowTooLarge`` is
    raised before the first decode. A paged read passes ``None``: its
    direction-aware page budget already bounds the decode to what the page
    needs.

    Never nest two bridges on one connection: the temp table name is fixed.

    The bridge is one snapshot, not two. A folding writer commits between the
    chunk lookup and the caller's query, and the reader must not observe that
    commit halfway: the period being folded has its raw rows deleted and its
    chunk inserted in one transaction, so a reader that selected chunks before
    the commit and queried rows after it used to lose that period from the
    page. When this call owns the transaction it therefore pins one snapshot
    (``_pinned_read``) *before* the metadata lookup and holds it through the
    caller's query; the caller's exit commits or rolls it back on every path.
    The one caller-owned transaction (prune/archive, migrations) passes
    ``owns_transaction=False`` and keeps its own boundary untouched; a
    connection that is already in a transaction (another pinned scan) is
    treated the same way.
    """
    with _pinned_read(conn, owns_transaction=owns_transaction):
        chunks = coldstore.overlapping_chunks(
            conn, COLD_KIND, model_key=model_key, test_type=test_type,
            since=since, until=until, finals_only=finals_only,
            oldest_first=oldest_first, tolerant=tolerant,
            on_corrupt=lambda row, exc: _quarantine_chunk(row, exc),
        )
        if row_budget is not None and page is None:
            _enforce_window_budget(
                conn, chunks, row_budget, model_key=model_key,
                test_type=test_type, since=since, until=until,
            )
        if not chunks or not _fill_cold_rows(
                conn, chunks, page, oldest_first=oldest_first,
                window_since=since, window_until=until,
                finals_only=finals_only, page_before=page_before,
                page_before_id=page_before_id, tolerant=tolerant):
            yield RAW_SOURCE
            return
        try:
            yield "(SELECT * FROM test_results UNION ALL SELECT * FROM temp.cold_rows)"
        finally:
            conn.execute("DROP TABLE IF EXISTS temp.cold_rows")


def _data_start_epoch(conn, model_key: str):
    """Oldest row of a model across raw and cold rows (the range owner)."""
    return _data_start_epoch_state(conn, model_key)[0]


def _data_start_epoch_state(conn, model_key: str) -> tuple:
    """Oldest row of a model and whether every needed chunk was readable.

    ``min_ts`` metadata covers final rows only, so the chunk that may hold the
    oldest row is decoded. A period holds one chunk **per test type**, and
    their ``min_ts`` can disagree (health every 300 s, benchmarks less often),
    so every chunk at that start is decoded and the minimum wins.

    Chunks are ordered by ``period_start``, but period lengths are per chunk:
    after a period change an older-start weekly chunk can hold only newer rows
    while a later-start daily chunk holds the oldest one. The scan therefore
    stops only when the suffix minimum period start of the remaining chunks is
    at or after the best row already found - never on "a different
    period_start" - so a later-start chunk is still decoded when it can win.

    Returns ``(best, complete)``. ``complete`` is False when a chunk this scan
    needed could not be decoded (it is quarantined): ``best`` is then only a
    lower bound, so a caller that already holds an exact stored start keeps it.

    The raw minimum and every chunk hydration share one pinned snapshot
    (``_pinned_read``): a retention delete between them would quarantine a
    chunk that is simply gone and report an incomplete start for an intact
    model. A caller already inside a transaction keeps its own boundary.
    """
    with _pinned_read(conn):
        # ``ts_epoch = 0`` is the retained legacy unknown sentinel, and a
        # corrupt TEXT/negative/Inf cell is not a timestamp either. Either one
        # used to become ``MIN`` and stop the chunk scan before the real cold
        # start, whose loss then disabled every range/chart window. The served
        # timestamp contract owns the raw half too; a model with no usable raw
        # start simply has none here.
        row = conn.execute(
            "SELECT MIN(CASE WHEN "
            f"{usable_ts_sql('ts_epoch')} AND ts_epoch > 0 "
            "THEN ts_epoch END) AS ts FROM test_results WHERE model_key = ?",
            (model_key,),
        ).fetchone()
        best = row["ts"] if row else None
        damaged = []

        def _note(row, exc):
            _quarantine_chunk(row, exc)
            damaged.append(row)

        chunks = coldstore.overlapping_chunks(
            conn, COLD_KIND, model_key=model_key, finals_only=False,
            oldest_first=True, tolerant=True, on_corrupt=_note,
        )
        complete = not damaged
        if chunks:
            remaining_start = _remaining_edges(chunks, oldest_first=True)
            for index, chunk in enumerate(chunks):
                if best is not None and remaining_start[index] >= best:
                    break
                decoded = _decode_or_quarantine(conn, chunk, cold_columns(conn))
                if decoded is None:
                    complete = False
                    continue
                # A hot-edited payload can carry a TEXT/0/out-of-range stamp;
                # only a served positive epoch may become the data start.
                stamps = [
                    r["ts_epoch"] for r in decoded
                    if r.get("ts_epoch") is not None
                    and coldstore.usable_ts(r["ts_epoch"])
                    and r["ts_epoch"] > 0
                ]
                if stamps:
                    best = min(stamps) if best is None else min(best, min(stamps))
    return best, complete


def _cold_scan_best(conn, model_key: str, test_type: str | None, slots: dict):
    """Newest cold row for each slot in ``slots``, decoded once per chunk.

    ``slots`` maps a caller name to ``(success_final, floor_ts)``. The scan
    streams each candidate chunk through :func:`_iter_decoded_chunk` and keeps
    only the winning row per slot, never the decoded list. A point decode
    therefore cannot fill the shared decoded cache or evict its warm entries,
    and two slot definitions over the same chunk share one decode.

    ``floor_ts`` is the raw candidate a slot must beat. ``success_final`` asks
    for the success-slot definition (reachable, successful, not a retry) and
    walks ``max_success_ts``; the any-slot uses the chunk's period end as its
    upper bound because ``max_ts`` covers final rows only and an interrupted
    retry can be newer than every final row in the chunk.

    The chunks are ordered by ``period_start``, but a period length is per
    chunk: after a ``cold_chunk_period_seconds`` change an older-start weekly
    chunk can reach past a newer-start daily one and hold the newer row. The
    scan may therefore stop only when the suffix maximum period end of every
    remaining chunk cannot beat the row already found - never on
    ``period_start`` alone - and only after a successful decode, so a
    quarantined newest chunk cannot hide the older readable ones. An advisory
    (accepted out-of-period) bound disables that proof for its slot.
    """
    found = dict.fromkeys(slots)
    chunks = coldstore.overlapping_chunks(
        conn, COLD_KIND, model_key=model_key, test_type=test_type,
        finals_only=False, tolerant=True,
        on_corrupt=lambda row, exc: _quarantine_chunk(row, exc),
    )
    if not chunks:
        return found
    remaining_edge = _remaining_edges(chunks, oldest_first=False)
    # A KNOWN or ABSENT bound is a period-bounded fact. An UNKNOWN (accepted
    # out-of-period/period-change merge) can hold a row past its period, so the
    # suffix period edge cannot stop the scan while one remains.
    uncertain_suffix = {}
    possible_suffix = {}
    for name, (success_final, _floor_ts) in slots.items():
        field = "max_success_ts" if success_final else "max_ts"
        flags = []
        possible = []
        for chunk in chunks:
            state = coldstore.chunk_bound_state(chunk, field)
            if success_final and state == coldstore.BOUND_ABSENT:
                flags.append(False)  # no success row can extend the scan
                possible.append(False)
            else:
                uncertain = state == coldstore.BOUND_UNKNOWN
                if not success_final:
                    # max_ts covers final rows only; a successful retry can
                    # sit outside the period and is signalled by an UNKNOWN
                    # max_success_ts. Its chunk can extend the any-slot scan
                    # even when the period end looks older (R-FC-S2-1).
                    uncertain = uncertain or (
                        coldstore.chunk_bound_state(
                            chunk, "max_success_ts")
                        == coldstore.BOUND_UNKNOWN)
                flags.append(uncertain)
                possible.append(True)
        suffix = [False] * (len(chunks) + 1)
        reachable = [False] * (len(chunks) + 1)
        for index in range(len(chunks) - 1, -1, -1):
            suffix[index] = suffix[index + 1] or flags[index]
            reachable[index] = reachable[index + 1] or possible[index]
        uncertain_suffix[name] = suffix
        possible_suffix[name] = reachable
    columns = cold_columns(conn)
    for index, chunk in enumerate(chunks):
        if all(
            not possible_suffix[name][index]
            or (best is not None
                and not uncertain_suffix[name][index]
                and remaining_edge[index] <= best[0][0])
            for name, best in found.items()
        ):
            # No remaining period-bounded chunk can hold a row after the
            # newest readable one of every slot.
            break
        period_end = chunk["period_start"] + chunk["period_seconds"]
        wanted = []
        for name, (success_final, floor_ts) in slots.items():
            if success_final:
                # max_success_ts covers every reachable+successful row
                # (retries included), so it is a valid upper bound for the
                # success slot; an ABSENT bound means no success row at all.
                state = coldstore.chunk_bound_state(chunk, "max_success_ts")
                if state == coldstore.BOUND_ABSENT:
                    continue
                bound = (chunk["max_success_ts"]
                         if state == coldstore.BOUND_KNOWN else period_end)
                provable = state != coldstore.BOUND_UNKNOWN
            else:
                # max_ts covers final rows only. An interrupted retry chain
                # can leave a retry row newer than every final row in the
                # chunk, so it is not an upper bound for the any-slot: only
                # the period end is. A retry-only newest period has a NULL
                # max_ts, which is likewise bounded by the period end. An
                # UNKNOWN max_success_ts says a successful retry may lie
                # outside that period, so neither the floor nor the suffix
                # period proof is decisive and the chunk is decoded
                # (R-FC-S2-1).
                state = coldstore.chunk_bound_state(chunk, "max_ts")
                bound = period_end
                provable = (
                    state != coldstore.BOUND_UNKNOWN
                    and coldstore.chunk_bound_state(
                        chunk, "max_success_ts") != coldstore.BOUND_UNKNOWN
                )
            if provable and floor_ts is not None and bound < floor_ts:
                # This chunk cannot beat the raw candidate. An older-start
                # chunk with a longer span still can, so keep scanning.
                continue
            wanted.append((name, success_final))
        if not wanted:
            continue
        # Merge only after a fully successful stream: a payload that fails
        # mid-decode is quarantined whole, exactly like the list decoder.
        local = {name: None for name, _ in wanted}
        try:
            for row in _iter_decoded_chunk(conn, chunk, columns):
                if row.get("ts_epoch") is None:
                    continue
                for name, success_final in wanted:
                    if success_final and not (
                        row.get("available") and row.get("success")
                        and row.get("retry_attempt") is None
                    ):
                        continue
                    score = (row["ts_epoch"], row.get("id") or 0)
                    if local[name] is None or score > local[name][0]:
                        local[name] = (score, row)
        except Exception as exc:
            _quarantine_chunk(chunk, exc)
            continue
        for name, best in local.items():
            if best is not None and (found[name] is None
                                     or best[0] > found[name][0]):
                found[name] = best
    return found


def _cold_last_row(conn, model_key: str, test_type: str | None = None, *,
                   success_final: bool = False, floor_ts=None):
    """Newest cold row for a model, streamed from the readable chunks.

    A point read keeps only the winning row: it never materialises or caches
    the decoded chunk. The benchmark and success-benchmark projections over
    one chunk share a single decode through :func:`_cold_last_pair`.
    """
    best = _cold_scan_best(
        conn, model_key, test_type,
        {"row": (success_final, floor_ts)},
    )["row"]
    return best[1] if best else None


def _cold_last_pair(conn, model_key: str, test_type: str, *,
                    floor_any=None, floor_success=None):
    """The any-slot and success-slot newest cold rows in one streamed pass.

    The adoption owner needs both projections of the same chunk; one decode
    serves them instead of decoding the payload once per slot.
    """
    best = _cold_scan_best(conn, model_key, test_type, {
        "any": (False, floor_any),
        "success": (True, floor_success),
    })
    return ((best["any"][1] if best["any"] else None),
            (best["success"][1] if best["success"] else None))


def _cold_edge(conn, chunks, edge: str, best, since, until):
    """Exact final-row min/max of the cold chunks inside ``[since, until]``.

    Chunks wholly inside the window contribute their stored bound. The one
    chunk the window cuts contributes only after a decode (its filtered
    extent is not derivable), and every chunk is considered: period lengths
    are per chunk, so an older-start weekly chunk can reach past a newer-start
    daily one and hold the newer edge. The scan stops only when the suffix
    extreme period bound of the remaining chunks cannot improve ``best`` - for
    ``min`` no remaining row can start before that suffix minimum
    ``period_start``, for ``max`` none can end after the suffix maximum period
    end. At most one decode per edge, and none when the window already proves
    the answer.
    """
    ordered = chunks if edge == "min" else list(reversed(chunks))
    bounds = _remaining_edges(ordered, oldest_first=(edge == "min"))
    # A chunk whose relevant extent is UNKNOWN (the accepted out-of-period or
    # period-change merge) can hold a row beyond its stored period. The suffix
    # period edge is then not a proof, so the early stop and the period-only
    # skip are disabled while one can still be reached.
    field = "min_ts" if edge == "min" else "max_ts"
    unknown = [
        coldstore.chunk_bound_state(chunk, field) == coldstore.BOUND_UNKNOWN
        for chunk in ordered
    ]
    unknown_suffix = [False] * (len(ordered) + 1)
    for index in range(len(ordered) - 1, -1, -1):
        unknown_suffix[index] = unknown_suffix[index + 1] or unknown[index]
    for index, chunk in enumerate(ordered):
        low_state = coldstore.chunk_bound_state(chunk, "min_ts")
        high_state = coldstore.chunk_bound_state(chunk, "max_ts")
        if (low_state == coldstore.BOUND_ABSENT
                or high_state == coldstore.BOUND_ABSENT):
            # NULL means the summary recorded no final row in this chunk; it
            # cannot contribute either edge.
            continue
        known = (low_state == coldstore.BOUND_KNOWN
                 and high_state == coldstore.BOUND_KNOWN)
        if known:
            low, high = chunk["min_ts"], chunk["max_ts"]
        else:
            # A non-NULL advisory bound is unknown, not absent. Decode it: the
            # period alone cannot prove which rows the readable payload holds.
            low = chunk["period_start"]
            high = low + chunk["period_seconds"]
        if edge == "min":
            if not unknown_suffix[index]:
                if best is not None and bounds[index] >= best:
                    return best
                if until is not None and bounds[index] > until:
                    return best
            if known and until is not None and low > until:
                continue
            if known and since is not None and high < since:
                continue
            if not known or (since is not None and low < since):
                stamps = [
                    r["ts_epoch"] for r in _decode_chunk(conn, chunk, cold_columns(conn))
                    if r.get("retry_attempt") is None and r.get("ts_epoch") is not None
                    and (since is None or r["ts_epoch"] >= since)
                    and (until is None or r["ts_epoch"] <= until)
                ]
                if stamps and (best is None or min(stamps) < best):
                    best = min(stamps)
                continue
            best = low if best is None else min(best, low)
        else:
            if not unknown_suffix[index]:
                if best is not None and bounds[index] <= best:
                    return best
                if since is not None and bounds[index] < since:
                    return best
            if known and since is not None and high < since:
                continue
            if known and until is not None and low > until:
                continue
            if not known or (until is not None and high > until):
                stamps = [
                    r["ts_epoch"] for r in _decode_chunk(conn, chunk, cold_columns(conn))
                    if r.get("retry_attempt") is None and r.get("ts_epoch") is not None
                    and (until is None or r["ts_epoch"] <= until)
                    and (since is None or r["ts_epoch"] >= since)
                ]
                if stamps and (best is None or max(stamps) > best):
                    best = max(stamps)
                continue
            best = high if best is None else max(best, high)
    return best


def _fold_due_groups(conn, window_start: float, period: int, limit: int,
                     after: tuple | None = None) -> list:
    """One window of complete periods still held as raw rows, oldest first.

    A period is complete when its end is at or before the raw window start;
    the frontier is derived from the rows themselves, so a crash before the
    commit simply leaves the same groups due on the next pass.

    ``after`` is the last group a previous pass returned, as
    ``(period_start, model_key, test_type)``: the row-value predicate continues
    through the exact total order the query sorts by, so the next window does
    not repeat the previous one. ``None`` starts at the beginning. The alias is
    usable in ``HAVING``; the grouped scan and its sort are unchanged.
    """
    params = [period, period, window_start, period, window_start]
    cursor_sql = ""
    if after is not None:
        cursor_sql = " AND (period_start, model_key, test_type) > (?, ?, ?)"
        params.extend(after)
    params.append(limit)
    return conn.execute(
        f"""
        SELECT model_key, test_type, {_SQL_PERIOD} AS period_start
        FROM test_results
        WHERE ts_epoch < ?
        GROUP BY model_key, test_type, period_start
        HAVING period_start + ? <= ?{cursor_sql}
        ORDER BY period_start ASC, model_key ASC, test_type ASC
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()


def next_fold_groups(conn, window_start: float, period: int, limit: int) -> list:
    """The next rotating window of due groups; wraps at the end of the walk.

    The selection limit is ``batch + refusal_count()``, bounded by the capped
    refusal registry (``_MAX_REFUSALS``). A permanently poisoned prefix longer
    than that cap would therefore fill every oldest window forever, and the
    groups behind it would never be attempted (A8R-1's second form). Resuming
    after the last group returned by the previous pass walks the whole due set:
    every group is selected within ``ceil(N / limit) + 1`` passes. An empty or
    short window resets the cursor to ``None`` so the next pass wraps to the
    oldest group, and a refused group's own backoff still suppresses its
    re-attempts until the delay expires.

    The cursor is process-local and cleared by :func:`reset_generation` on
    ``db.init``/``db.close``.
    """
    global _fold_scan_after
    with _registry_lock:
        after = _fold_scan_after
    groups = _fold_due_groups(conn, window_start, period, limit, after=after)
    last = groups[-1] if len(groups) == limit else None
    with _registry_lock:
        _fold_scan_after = (
            (last["period_start"], last["model_key"], last["test_type"])
            if last is not None else None
        )
    return groups


def assert_count_fits(count: int, model_key: str, test_type: str,
                      start) -> None:
    """Refuse a fold group of ``count`` rows the live configuration rejects.

    One owner of the fold's admission rule: ``_fold_group`` and the operator
    preflight (``verify_cold_store --dry-run``) both call this before encoding,
    so a period the fold permanently refuses can never be reported
    ``verified=ok``. The document promises one period fits this many rows
    (retry headroom included); the raw rows stay and the fold backs off. The
    count is passed, not the rows, so the fold never has to materialise the
    group just to admit it.
    """
    row_cap, _ = coldstore.decoded_limits()
    if count > row_cap:
        raise coldstore.ColdEncodingError(
            f"{model_key} {test_type} period={int(start)}: {count} row(s) "
            f"exceed the live {row_cap}-row fold cap")


def assert_group_fits(rows, model_key: str, test_type: str, start) -> None:
    """List-form wrapper for :func:`assert_count_fits` (tests, small callers)."""
    assert_count_fits(len(rows), model_key, test_type, start)


def _fold_group(conn, group, period: int, codec: str, level: int,
                project) -> tuple[int, int, bool]:
    """Move one (model, type, period) from raw rows into a verified chunk."""
    model_key, test_type = group["model_key"], group["test_type"]
    start = float(group["period_start"])
    bounds = (model_key, test_type, start, start + period)
    sql = (
        "SELECT * FROM test_results WHERE model_key = ? AND test_type = ? "
        "AND ts_epoch >= ? AND ts_epoch < ? ORDER BY ts_epoch ASC, id ASC"
    )
    count = conn.execute(
        "SELECT COUNT(*) FROM test_results WHERE model_key = ? "
        "AND test_type = ? AND ts_epoch >= ? AND ts_epoch < ?", bounds,
    ).fetchone()[0]
    if not count:
        return 0, 0, False
    assert_count_fits(count, model_key, test_type, start)
    # A re-openable cursor, not a fetchall(): encode_verified reads the rows
    # once for the payload, releases them, then verifies against a fresh
    # server-side cursor one row per decoded row. The encode/verify transient
    # is the operation the container prices at one chart, so it takes the
    # shared heavy owner; a concurrent chart or heavy page waits instead of
    # stacking a second unpriced term on top of it.
    rows = coldstore.ChunkRowSource(conn, sql, bounds)
    with heavy_chunk_operation():
        chunk = coldstore.encode_verified(
            rows, model_key, test_type, columns=cold_columns(conn),
            codec=codec, level=level, project=project,
        )
        chunk["period_start"] = start
        chunk["period_seconds"] = period
        action = coldstore.insert_or_merge_chunk(
            conn, chunk, rows, columns=cold_columns(conn), codec=codec, level=level,
            project=project,
        )
    merged = action == "merged"
    if merged:
        # Raw rows and a chunk for the same period should be impossible once a
        # fold committed; a merge means an earlier pass was interrupted (or a
        # manual insert). Say so instead of silently absorbing it.
        st.log.warning(
            "Cold chunk %s %s %s already held rows; merged %d stray raw row(s)",
            _log_key(model_key), _log_key(test_type),
            start, count,
        )
    deleted = conn.execute(
        "DELETE FROM test_results WHERE model_key = ? AND test_type = ? "
        "AND ts_epoch >= ? AND ts_epoch < ?", bounds,
    ).rowcount
    if deleted != count:
        st.log.error(
            "Cold fold %s %s %s encoded %d row(s) but deleted %d",
            _log_key(model_key), _log_key(test_type),
            start, count, deleted,
        )
    return deleted, count, merged


def _cold_fold_refusal_delay(attempts: int) -> float:
    """Backoff before a refused group is attempted again."""
    return min(_REFUSAL_BASE_DELAY * 2 ** (attempts - 1), _REFUSAL_MAX_DELAY)


def _record_cold_fold_refusal(key: tuple, exc: Exception, now_ts: float,
                              sanitize) -> None:
    """Remember one refused group, logging it once per backoff window."""
    message = _sanitize_text(str(exc), 300, sanitize)
    with _registry_lock:
        previous = _refusals.get(key)
        attempts = (previous["attempts"] if previous else 0) + 1
        delay = _cold_fold_refusal_delay(attempts)
        if previous is None and len(_refusals) >= _MAX_REFUSALS:
            oldest = min(_refusals, key=lambda k: _refusals[k]["next_retry_epoch"])
            _refusals.pop(oldest, None)
        _refusals[key] = {
            "model_key": key[0],
            "test_type": key[1],
            "period_start": key[2],
            "attempts": attempts,
            "next_retry_epoch": now_ts + delay,
            "last_error": message,
        }
    st.log.error(
        "Cold fold refused %s %s period=%s (attempt %d, next retry in %.0fs): %s",
        _log_key(key[0], sanitize), _log_key(key[1], sanitize),
        int(key[2]), attempts, delay, message,
    )


def cold_fold_refusals() -> list[dict]:
    """Groups the fold refused, with their attempts, retry time, and cause.

    Read-only view for operators and tests: a group listed here still has all
    its raw rows (nothing is skipped as if it had folded) and will be retried
    after ``next_retry_epoch``. The state is per process; a restart clears it.
    """
    with _registry_lock:
        entries = sorted(_refusals.items())
    return [dict(entry) for _key, entry in entries]


def _fold_one_group(conn, group, period: int, codec: str, level: int,
                    now_ts: float, project, sanitize) -> tuple | None:
    """Fold one group inside its own savepoint; refuse it on a cold error.

    Returns ``(deleted, encoded, merged)`` for a folded group, ``None`` when it
    was refused or still backs off. The savepoint is what keeps one poison
    period from rolling back every other period's fold in the same pass; any
    error that is not the store's own refusal still aborts the whole pass.
    """
    key = (group["model_key"], group["test_type"], float(group["period_start"]))
    with _registry_lock:
        refusal = _refusals.get(key)
        next_retry = refusal["next_retry_epoch"] if refusal is not None else None
    if next_retry is not None and next_retry > now_ts:
        return None
    conn.execute("SAVEPOINT cold_fold_group")
    try:
        outcome = _fold_group(conn, group, period, codec, level, project)
    except coldstore.ColdStoreError as exc:
        conn.execute("ROLLBACK TO cold_fold_group")
        conn.execute("RELEASE cold_fold_group")
        _record_cold_fold_refusal(key, exc, now_ts, sanitize)
        return None
    except BaseException:
        conn.execute("ROLLBACK TO cold_fold_group")
        conn.execute("RELEASE cold_fold_group")
        raise
    conn.execute("RELEASE cold_fold_group")
    with _registry_lock:
        _refusals.pop(key, None)
    return outcome


def _prune_candidates(conn, model_key: str, cutoff: float) -> list:
    """Chunk geometry candidates for one model's archive prune.

    The query does not trust the period arithmetic: SQLite orders TEXT/BLOB
    above every number, so a corrupt value used to fail the ``>`` predicate and
    vanish before ``validate_chunk_geometry`` could quarantine it. A
    non-numeric value is selected here and refused by the caller, which defers
    this model's prune and leaves the chunk for repair.
    """
    return list(conn.execute(
        "SELECT kind, model_key, test_type, period_start, period_seconds, "
        "row_count, min_ts, max_ts, min_retry_ts, max_retry_ts, "
        "bounds_version, max_success_ts FROM cold_chunks "
        "WHERE kind = ? AND model_key = ? "
        "AND (typeof(period_start) NOT IN ('real', 'integer') "
        "OR typeof(period_seconds) NOT IN ('real', 'integer') "
        "OR period_start + period_seconds > ? "
        f"OR {coldstore.unknown_bound_sql('min_ts')} "
        f"OR {coldstore.unknown_bound_sql('max_ts')} "
        f"OR {coldstore.unknown_bound_sql('max_success_ts')} "
        f"OR {coldstore.unknown_bound_sql('min_retry_ts')} "
        f"OR {coldstore.unknown_bound_sql('max_retry_ts')}) "
        "ORDER BY period_start ASC",
        (COLD_KIND, model_key, cutoff),
    ))


def _rewrite_cold_straddler(conn, full, cutoff: float, *, keep_le: bool,
                            codec: str, level: int, project,
                            tolerant: bool):
    """Stage one straddler's surviving rows and replace the chunk.

    ``keep_le`` keeps rows at or before the cutoff (archive prune); otherwise
    it keeps rows at or after it (retention purge). Returns the removed count,
    or ``None`` when a tolerant decode quarantined the chunk. A decode/staging
    failure is quarantined once; a rewrite/verification failure keeps its own
    path and always raises, so the caller's transaction rolls it back. When the
    staged survivors are the whole chunk, nothing is rewritten: the payload is
    already verified against the row and re-encoding it cannot change a fact.
    """
    staging = True
    try:
        # The rewrite runs the same decode/stage/encode/verify transient as
        # the fold; take the shared owner so it cannot stack with an admitted
        # chart or a heavy page. Re-entrant, so a caller already under it is
        # safe, and the write lock is still ordered before the heavy owner.
        with heavy_chunk_operation(), coldstore.staged_rows(
                conn,
                (row for row in _iter_decoded_chunk(
                    conn, full, cold_columns(conn))
                 if row.get("ts_epoch") is not None
                 and (row["ts_epoch"] <= cutoff if keep_le
                      else row["ts_epoch"] >= cutoff)),
                cold_columns(conn)) as kept:
            staging = False
            if len(kept) == int(full["row_count"] or 0):
                # Nothing expired. The decode already proved the payload
                # matches every non-advisory claim on the row, and re-encoding
                # the same rows yields the same payload and metadata. Replacing
                # it would only hold the writer and owner, rewrite the WAL, and
                # invalidate the decoded cache on every cleanup pass.
                return 0
            return coldstore.replace_chunk_rows(
                conn, full, kept, columns=cold_columns(conn), codec=codec,
                level=level, project=project,
            )
    except coldstore.ColdStoreError as exc:
        if staging:
            _quarantine_chunk(full, exc)
            if tolerant:
                return None
        raise
    except Exception as exc:
        if staging and tolerant:
            _quarantine_chunk(full, exc)
            return None
        raise


def _cold_prune_after(conn, model_key: str, cutoff: float, project) -> int:
    """Delete cold rows newer than ``cutoff`` (the archive prune's rule).

    Whole chunks after the cutoff disappear; the straddling chunk is decoded,
    trimmed, re-encoded, re-verified, and replaced. The caller owns the
    transaction, so a verification failure restores the chunk and the raw
    deletions together.

    Selection reads identity and accounting metadata only, never ``payload``.
    The pruned tail runs from the model's last success to the archive moment,
    and a long outage - or a manual ``archived: true`` - can stretch it across
    many periods; materialising every payload under the writer lock only to
    delete it was the same avoidable OOM ``_purge_cold`` removed. Whole chunks
    are deleted by identity first, and only the straddler (at most one per test
    type) fetches its payload, one chunk at a time.
    """
    chunks = _prune_candidates(conn, model_key, cutoff)
    codec, level = cold_codec()
    return _prune_cold_chunks(
        conn, chunks, cutoff, model_key=model_key, codec=codec, level=level,
        project=project,
    )


def _prune_cold_chunks(conn, chunks, cutoff, *, model_key, codec, level,
                       project) -> int:
    """Delete/trim the archive-prune candidate set, one payload at a time."""
    removed = 0
    expired = []
    for chunk in chunks:
        try:
            coldstore.validate_chunk_geometry(chunk)
        except coldstore.ColdStoreError as exc:
            # The caller's per-model savepoint defers this prune; record the
            # metadata-only quarantine once, then refuse that model cleanly
            # instead of crashing on period arithmetic.
            _quarantine_chunk(chunk, exc)
            raise
        if _chunk_bounds_provable(chunk) and chunk["period_start"] > cutoff:
            expired.append(chunk)
            continue
        if expired:
            # Delete what is already decided before the straddler's payload is
            # materialised, so the decoded cache holds only the chunk in hand.
            removed += coldstore.delete_chunks(conn, expired)
            expired.clear()
        full = coldstore.get_chunk(
            conn, COLD_KIND, model_key, chunk["test_type"], chunk["period_start"],
        )
        if full is None:
            # Nothing left to trim for this identity. The single-writer path
            # cannot race us, but a repaired/restored store can.
            continue
        removed += _rewrite_cold_straddler(
            conn, full, cutoff, keep_le=True, codec=codec, level=level,
            project=project, tolerant=False,
        )
    if expired:
        removed += coldstore.delete_chunks(conn, expired)
    return removed


def _retention_candidates(conn, max_bound) -> list:
    """Chunk geometry candidates for retention, corrupt values included.

    A TEXT/BLOB period sorts above every number and fails ``period_start <``
    silently; select it too, then let ``validate_chunk_geometry`` quarantine
    it. Retention must report a damaged chunk, never hide it from the operator
    by filtering it out of the candidate set.
    """
    return list(conn.execute(
        "SELECT kind, model_key, test_type, period_start, period_seconds, "
        "row_count, min_ts, max_ts, min_retry_ts, max_retry_ts, "
        "bounds_version, max_success_ts FROM cold_chunks "
        "WHERE kind = ? "
        "AND (typeof(period_start) NOT IN ('real', 'integer') "
        "OR period_start < ? "
        f"OR {coldstore.unknown_bound_sql('min_ts')} "
        f"OR {coldstore.unknown_bound_sql('max_ts')} "
        f"OR {coldstore.unknown_bound_sql('max_success_ts')} "
        f"OR {coldstore.unknown_bound_sql('min_retry_ts')} "
        f"OR {coldstore.unknown_bound_sql('max_retry_ts')}) "
        "ORDER BY period_start ASC",
        (COLD_KIND, max_bound),
    ))


def _purge_cold(conn, live_cutoff, archived_cutoff, project) -> int:
    """Apply the retention bounds to cold chunks (caller holds the transaction).

    A chunk wholly before its model's cutoff is deleted; one the cutoff cuts
    through is rewritten without the expired rows. Archived models use their
    own bound, exactly like ``test_results``; a ``None`` bound keeps that
    population untouched.

    The selection reads identity and accounting metadata only, never
    ``payload``: a multi-year store can hold hundreds of megabytes of expired
    payload in thousands of chunks, and materialising all of it under the
    writer lock only to delete it was an avoidable OOM. Whole chunks are
    batch-deleted by identity; only the chunks a cutoff actually cuts through
    fetch their payload (one ``get_chunk`` per straddler), which is at most one
    per model and test type.
    """
    bounds = [value for value in (live_cutoff, archived_cutoff) if value is not None]
    if not bounds:
        return 0
    archived = {
        row["model_key"] for row in conn.execute(
            "SELECT model_key FROM model_state WHERE archived = 1").fetchall()
    }
    chunks = _retention_candidates(conn, max(bounds))
    codec, level = cold_codec()
    return _purge_cold_chunks(
        conn, chunks, live_cutoff=live_cutoff,
        archived_cutoff=archived_cutoff, archived=archived, codec=codec,
        level=level, project=project,
    )


def _chunk_bounds_provable(chunk) -> bool:
    """True when the stored timestamp extents are facts for this chunk.

    A period-change/out-of-period merge leaves a readable payload whose rows
    can extend past ``period_start + period_seconds``. Its stored bounds are
    UNKNOWN under the shared bound contract, so the period alone cannot prove
    which rows a destructive delete would remove. Only a chunk whose non-NULL
    extents are all KNOWN (and whose final extents are both present) is safe to
    decide from geometry; anything else is decoded first.

    ``bounds_version`` gates the retry extents: a v43 chunk (0) never recorded
    them, so its absent columns are "unknown", never "absent", and it always
    takes the decode path. A v1 chunk proves the failed-retry shape either in
    period (KNOWN) or genuinely absent (NULL) before geometry may delete it.
    """
    if coldstore.chunk_bounds_version(chunk) < coldstore.BOUNDS_VERSION:
        # A v43 chunk recorded final and success extents only. Its absent
        # retry columns mean "not recorded", not "no retry rows", so geometry
        # cannot prove the whole chunk safe: decode before deleting.
        return False
    return (
        coldstore.chunk_bound_state(chunk, "min_ts") == coldstore.BOUND_KNOWN
        and coldstore.chunk_bound_state(chunk, "max_ts") == coldstore.BOUND_KNOWN
        and coldstore.chunk_bound_state(
            chunk, "max_success_ts") != coldstore.BOUND_UNKNOWN
        and coldstore.chunk_bound_state(
            chunk, "min_retry_ts") != coldstore.BOUND_UNKNOWN
        and coldstore.chunk_bound_state(
            chunk, "max_retry_ts") != coldstore.BOUND_UNKNOWN
    )


def _purge_cold_chunks(conn, chunks, *, live_cutoff, archived_cutoff, archived,
                       codec, level, project) -> int:
    """Apply retention to the candidate set, one straddler payload at a time."""
    removed = 0
    expired = []
    for chunk in chunks:
        try:
            coldstore.validate_chunk_geometry(chunk)
        except coldstore.ColdStoreError as exc:
            # One unreadable chunk must not abort retention for every other
            # model/chunk: record it and let the remaining deletes commit.
            _quarantine_chunk(chunk, exc)
            continue
        cutoff = archived_cutoff if chunk["model_key"] in archived else live_cutoff
        if cutoff is None:
            continue
        end = chunk["period_start"] + chunk["period_seconds"]
        if not _chunk_bounds_provable(chunk):
            # A readable accepted merge can hold rows past the stored period.
            # Never delete it on period geometry: decode and let the row slice
            # decide (an all-old payload still becomes an empty replacement,
            # which delete-on-empty owns). This is the destructive half of the
            # same advisory contract the readers use.
            if expired:
                removed += coldstore.delete_chunks(conn, expired)
                expired.clear()
            full = coldstore.get_chunk(
                conn, COLD_KIND, chunk["model_key"], chunk["test_type"],
                chunk["period_start"],
            )
            if full is None:
                continue
            trimmed = _rewrite_cold_straddler(
                conn, full, cutoff, keep_le=False, codec=codec, level=level,
                project=project, tolerant=True,
            )
            if trimmed is not None:
                removed += trimmed
            continue
        if end <= cutoff:
            expired.append(chunk)
            continue
        if chunk["period_start"] >= cutoff:
            continue
        # Materialise the straddler's payload one chunk at a time, and release
        # the whole-chunk deletes before rewriting so the decoded cache holds
        # only the chunk in hand.
        if expired:
            removed += coldstore.delete_chunks(conn, expired)
            expired.clear()
        full = coldstore.get_chunk(
            conn, COLD_KIND, chunk["model_key"], chunk["test_type"],
            chunk["period_start"],
        )
        if full is None:
            continue
        trimmed = _rewrite_cold_straddler(
            conn, full, cutoff, keep_le=False, codec=codec, level=level,
            project=project, tolerant=True,
        )
        if trimmed is not None:
            removed += trimmed
    if expired:
        removed += coldstore.delete_chunks(conn, expired)
    return removed
