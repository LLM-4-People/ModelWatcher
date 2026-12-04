"""SQLite storage-layout convergence and bounded maintenance.

This module owns the database file's physical layout - page size,
``auto_vacuum``, WAL checkpoints, planner statistics, and post-purge
reclamation - so ``backend.db`` stays a persistence module. It imports only
``backend.state`` and receives the writer connection and lock as arguments, so
it adds no backend import edge and never runs on the event loop.
"""

import contextlib
import sqlite3
from pathlib import Path

from backend.state import c, log, log_error

PAGE_SIZE = 16384
AUTO_VACUUM_MODE = 2  # INCREMENTAL
LOCK_TIMEOUT_SECS = 2.0
CHECKPOINT_TIMEOUT_MS = 250
ANALYZE_MIN_ROWS = 100
ANALYZE_MIN_PCT = 10
STATS_STALE_PCT = 25
STATS_MIN_DELTA = 10
STATS_TABLES = ("test_results", "cold_chunks", "audit_results", "probe_results", "model_state")
_maintenance_error: str | None = None
_checkpoint_pending = False


def converge_layout(conn: sqlite3.Connection) -> tuple[int, int]:
    """Converge ``page_size`` and ``auto_vacuum`` with at most one ``VACUUM``.

    Both settings are applied by the same ``VACUUM``: SQLite ignores a
    ``page_size`` change in WAL mode, so a file that is wrong in either (or
    both) switches to the rollback journal, takes both pragmas, and rewrites
    itself exactly once. The single ``VACUUM`` is the commit point - a crash
    before it leaves the previous file untouched, and a crash during it rolls
    back to that file - so the next boot simply retries. WAL is restored by the
    caller's pragma path (``db._apply_pragmas``) after this returns.

    A fresh file takes both pragmas for the schema created next, without a
    ``VACUUM``. A value that still does not apply is a boot failure, not a
    warning, because every downstream size assumption would be false. Returns
    the applied ``(page_size, auto_vacuum)``.
    """
    current_page_size, current_auto_vacuum = (
        conn.execute("PRAGMA page_size").fetchone()[0],
        conn.execute("PRAGMA auto_vacuum").fetchone()[0],
    )
    if current_page_size == PAGE_SIZE and current_auto_vacuum == AUTO_VACUUM_MODE:
        return current_page_size, current_auto_vacuum
    if conn.execute("PRAGMA page_count").fetchone()[0] == 0:
        # Empty file: both pragmas take effect for the schema created next.
        new_file = True
        conn.execute(f"PRAGMA page_size = {PAGE_SIZE}")
        conn.execute(f"PRAGMA auto_vacuum = {AUTO_VACUUM_MODE}")
    else:
        new_file = False
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute(f"PRAGMA page_size = {PAGE_SIZE}")
        conn.execute(f"PRAGMA auto_vacuum = {AUTO_VACUUM_MODE}")
        conn.execute("VACUUM")
    applied_page_size, applied_auto_vacuum = (
        conn.execute("PRAGMA page_size").fetchone()[0],
        conn.execute("PRAGMA auto_vacuum").fetchone()[0],
    )
    if applied_page_size != PAGE_SIZE:
        raise RuntimeError(
            f"database page_size is {applied_page_size}; refusing to run with "
            f"{PAGE_SIZE} expected"
        )
    if applied_auto_vacuum != AUTO_VACUUM_MODE:
        raise RuntimeError(
            f"database auto_vacuum is {applied_auto_vacuum}; refusing to run with "
            f"{AUTO_VACUUM_MODE} expected"
        )
    if new_file:
        log.info(
            "Database layout set for a new database: page_size %d -> %d, "
            "auto_vacuum %d -> %d", current_page_size, applied_page_size,
            current_auto_vacuum, applied_auto_vacuum)
    else:
        log.info(
            "VACUUMed database to apply layout change: page_size %d -> %d, "
            "auto_vacuum %d -> %d", current_page_size, applied_page_size,
            current_auto_vacuum, applied_auto_vacuum)
    return applied_page_size, applied_auto_vacuum


def is_readonly_recovery(exc: BaseException) -> bool:
    """True for the SQLITE_READONLY family (e.g. a hot journal on a read-only open)."""
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) == sqlite3.SQLITE_READONLY


def database_boot_error(
    path: Path,
    exc: sqlite3.DatabaseError,
    *,
    had_wal_pair: bool = False,
) -> RuntimeError:
    """The actionable boot error for a database SQLite cannot open or use.

    One classifier for the ``sqlite3.DatabaseError``s of ``db.init`` - the
    layout conversion, the schema/migrations SQL, the planner-stat scan, and
    the writer open - so the same failure cannot get two different messages
    depending on where it surfaced. A missing required column raises its own
    repair error (it is not a ``sqlite3.DatabaseError``) and keeps that
    message. A transient lock or I/O error is *not* a damaged file: telling
    the operator to remove it would destroy a healthy database, and a
    read-only database (including a hot journal the read-only probe cannot
    roll back) names the mount/permissions instead. A resource-exhaustion
    error (full disk or process memory) likewise says the file was not
    changed, because it is not evidence the file is unusable. Only a
    malformed/not-a-database error (or an unknown code) gets the restore/remove
    message.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    primary = code & 0xFF if isinstance(code, int) else None
    if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return RuntimeError(
            f"database {path} is in use: {exc}. Another process holds a lock "
            "on it; stop the other process and retry. Nothing was changed."
        )
    if is_readonly_recovery(exc):
        return RuntimeError(
            f"database {path} cannot be written: {exc}. Check the mount and "
            "filesystem permissions; the file itself was not changed."
        )
    if primary in (sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN):
        return RuntimeError(
            f"database {path} cannot be read or written: {exc}. This is an "
            "I/O or filesystem error, not a damaged database; check the mount "
            "and disk and retry. Nothing was changed."
        )
    if primary in (sqlite3.SQLITE_FULL, sqlite3.SQLITE_NOMEM):
        return RuntimeError(
            f"database {path} cannot be opened: {exc}. The disk or process "
            "memory is exhausted, so this is not a damaged database: free disk "
            "space or memory and retry. The file was not changed."
        )
    return database_open_error(path, exc, had_wal_pair=had_wal_pair)


def database_open_error(
    path: Path,
    exc: sqlite3.DatabaseError,
    *,
    had_wal_pair: bool = False,
) -> RuntimeError:
    """The actionable boot error for a database SQLite refuses to open.

    The one accident this names is a restored or replaced main file left beside
    the previous database's ``-wal``/``-shm``: the pair describes the old
    database, so SQLite reports ``database disk image is malformed`` (or
    ``file is not a database``) on the first read. ``had_wal_pair`` is the
    boot-time observation, because a failing open can remove the pair before it
    reports the error. Fail closed - never unlink a WAL or SHM file
    automatically - and tell the operator that the three files belong together.
    Without a pair the same file is simply not a usable database, and the
    message names only the file (no false WAL blame).
    """
    main = Path(path)
    wal = main.with_name(main.name + "-wal")
    shm = main.with_name(main.name + "-shm")
    if had_wal_pair or wal.exists() or shm.exists():
        return RuntimeError(
            f"database {main} cannot be opened: {exc}. A restored or replaced "
            f"database must be moved or removed together with its {wal} and "
            f"{shm} files: they describe the previous database, not this one."
        )
    return RuntimeError(
        f"database {main} cannot be opened: {exc}. The file is not a usable "
        f"SQLite database; restore it from a backup or remove it to create a "
        f"new database."
    )


_SQLITE_HEADER = b"SQLite format 3\x00"
_WAL_MAGIC = (0x377F0682, 0x377F0683)


def _read_prefix(path: Path, size: int) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(size)
    except OSError:
        return b""


def check_wal_pair(path: Path) -> None:
    """Refuse a definitively stale WAL; warn when a pair will be replayed.

    A WAL's header carries the page size its frames were written for, and a
    valid pair always matches its main file. A mismatch is definitive proof
    that the ``-wal``/``-shm`` describe a *previous* database - the restored
    main file accident. Refusing here, from the two raw headers, keeps the
    restored file intact: if SQLite opened it, closing the failed connection
    would checkpoint the stale frames into that file and destroy the very file
    the operator restored. The message is the same actionable one a failed open
    produces.

    A same-page-size pair cannot be distinguished from crash recovery: SQLite
    has no cross-file database identity and replays any WAL whose page size
    matches. That is accepted, but never silently - when the WAL holds frames
    one WARNING names all three paths so an operator who just restored a main
    file can stop before the replay replaces it.
    """
    main = Path(path)
    main_header = _read_prefix(main, 18)
    if len(main_header) < 18 or not main_header.startswith(_SQLITE_HEADER):
        # Not a readable SQLite file: let the open report it (and name the
        # file, not the WAL pair).
        return
    page_size = int.from_bytes(main_header[16:18], "big")
    if page_size == 1:  # The header's encoding for 65536 bytes.
        page_size = 65536
    if not 512 <= page_size <= 65536:
        return
    wal = main.with_name(main.name + "-wal")
    wal_header = _read_prefix(wal, 12)
    if len(wal_header) < 12:
        return
    if int.from_bytes(wal_header[0:4], "big") not in _WAL_MAGIC:
        return
    wal_page_size = int.from_bytes(wal_header[8:12], "big")
    if wal_page_size != page_size:
        raise database_open_error(
            main,
            sqlite3.DatabaseError(
                f"its WAL uses {wal_page_size}-byte pages while the database uses "
                f"{page_size}-byte pages"
            ),
            had_wal_pair=True,
        )
    # Same page size: SQLite will replay every frame. Count what is about to be
    # applied (header + one 24-byte frame header per page) and say so, because
    # a replayed WAL over a restored backup is otherwise indistinguishable
    # from crash recovery. The file may disappear between the stat and the
    # open; a missing WAL is initialization, not something to report.
    try:
        wal_size = wal.stat().st_size
    except OSError:
        return
    frames = max(0, (wal_size - 32) // (24 + page_size))
    if frames:
        shm = main.with_name(main.name + "-shm")
        log.warning(
            "Database %s was not stopped cleanly; replaying %d WAL frame(s) "
            "from %s (shm: %s) — if this main file was restored from a backup, "
            "stop now and remove the pair first",
            main, frames, wal, shm,
        )


def _planner_stat_estimate(conn: sqlite3.Connection, table: str) -> int | None:
    """The table's row estimate from ``sqlite_stat1``, or None when absent.

    ANALYZE writes one row per index and puts the table's row count in the
    first token of every one of them; an ``idx IS NULL`` row exists only for a
    table without indexes. Reading any row for the table therefore yields the
    estimate for every table shape.
    """
    try:
        row = conn.execute(
            "SELECT stat FROM sqlite_stat1 WHERE tbl = ? LIMIT 1",
            (table,),
        ).fetchone()
    except sqlite3.OperationalError:
        # sqlite_stat1 does not exist until the first ANALYZE.
        return None
    if not row or row[0] is None:
        return None
    try:
        return int(str(row[0]).split()[0])
    except (IndexError, TypeError, ValueError):
        return None


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone() is not None


def converge_planner_stats(conn: sqlite3.Connection) -> list[str]:
    """ANALYZE tables whose stored row estimate drifted materially.

    Retention deletes rows without updating ``sqlite_stat1``, so the planner
    can overestimate by several times and choose a worse join/index plan. One
    exact count per table (four tables, once per boot) decides whether a fresh
    ANALYZE is worth it; the work is bounded and never runs on the write path.
    A configured table that does not exist (a partial restore, a database from
    before the table was introduced) is skipped with one warning and the rest
    are still analyzed; its absence is an expected state, not a traceback.
    """
    refreshed = []
    for table in STATS_TABLES:
        if not _table_exists(conn, table):
            log.warning("Planner statistics: table %s does not exist; skipped", table)
            continue
        actual = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        estimate = _planner_stat_estimate(conn, table)
        if estimate is None:
            stale = actual > 0
        else:
            delta = abs(estimate - actual)
            stale = (
                delta >= STATS_MIN_DELTA
                and delta * 100 >= STATS_STALE_PCT * max(actual, 1)
            )
        if stale:
            conn.execute(f'ANALYZE "{table}"')
            refreshed.append(table)
    return refreshed


def _checkpoint_wal(conn: sqlite3.Connection) -> tuple[bool, tuple[int, int, int] | None]:
    """Reset the WAL; return ``(complete, (busy, log, checkpointed))``.

    A PASSIVE checkpoint copies frames and applies the database-file truncation
    without waiting, but it never resets the WAL: after a large purge the WAL
    can remain at its high-water mark. A TRUNCATE checkpoint resets it, so the
    footprint actually drops; it waits for readers, hence the short bounded
    busy timeout. Its row is the authoritative report - ``busy`` is nonzero
    when a reader still holds a frame, and the frame counts say how far the
    checkpoint got - so the caller can name all three in one deferred line.
    """
    conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    try:
        conn.execute(f"PRAGMA busy_timeout = {CHECKPOINT_TIMEOUT_MS}")
        checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.execute(f"PRAGMA busy_timeout = {previous}")
    if checkpoint is None:
        return False, None
    busy, log_frames, checkpointed = checkpoint[0], checkpoint[1], checkpoint[2]
    return (not busy and checkpointed >= log_frames), (busy, log_frames, checkpointed)


def _log_maintenance_once(message: str, exc: Exception | None = None):
    """Log a storage-maintenance failure once until a success or a new cause.

    Repeating the same busy/failure every cleanup cycle must not flood the log,
    but a different failure after it must not be swallowed: the last message is
    the suppression key, and every successful pass clears it.
    """
    global _maintenance_error
    if _maintenance_error == message:
        return
    _maintenance_error = message
    if exc is None:
        log.warning(message)
    else:
        log_error(message, exc)


def _freelist_pct(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """Return ``(page_count, free_pages, free percent rounded down)``."""
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    free = conn.execute("PRAGMA freelist_count").fetchone()[0]
    return page_count, free, (free * 100 // page_count) if page_count else 0


def _settle_checkpoint(conn: sqlite3.Connection) -> bool:
    """Complete the WAL reset, or record that the next cleanup must retry."""
    global _checkpoint_pending, _maintenance_error
    complete, triple = _checkpoint_wal(conn)
    if complete:
        _checkpoint_pending = False
        _maintenance_error = None
        return True
    _checkpoint_pending = True
    if triple is None:
        _log_maintenance_once(
            "Storage maintenance: WAL checkpoint busy; file truncation deferred "
            "to the next cleanup")
    else:
        busy, log_frames, checkpointed = triple
        _log_maintenance_once(
            "Storage maintenance: WAL checkpoint busy "
            f"(busy={busy}, log={log_frames}, checkpointed={checkpointed}); "
            "file truncation deferred to the next cleanup")
    return False


def _refresh_planner_stats(conn: sqlite3.Connection, deleted: dict[str, int] | None) -> list[str]:
    """ANALYZE tables whose purge removed a material fraction of their rows."""
    analyzed = []
    if not deleted:
        return analyzed
    for table in STATS_TABLES:
        removed = deleted.get(table) or 0
        if removed < ANALYZE_MIN_ROWS:
            continue
        remaining = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        if removed * 100 < ANALYZE_MIN_PCT * max(remaining, 1):
            continue
        conn.execute(f'ANALYZE "{table}"')
        analyzed.append(table)
    conn.commit()
    if analyzed:
        log.info("Refreshed planner statistics after purge: %s", ", ".join(analyzed))
    return analyzed


def _run_incremental_vacuum(conn: sqlite3.Connection, pages: int) -> dict:
    """Run one bounded pass; return ``page_size``, ``page_count`` and ``freelist``."""
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    # The pragma yields one row per step; execute() alone would stop at the
    # first row and reclaim a single page.
    conn.execute(f"PRAGMA incremental_vacuum({pages})").fetchall()
    conn.commit()
    return {
        "page_size": page_size,
        "page_count": conn.execute("PRAGMA page_count").fetchone()[0],
        "freelist": conn.execute("PRAGMA freelist_count").fetchone()[0],
    }


def _reclaim_if_due(conn: sqlite3.Connection, pct: int, analyzed: list[str]):
    """One bounded incremental-vacuum pass when the freelist crosses ``pct``."""
    global _maintenance_error
    empty = {"analyzed": analyzed, "reclaimed_pages": 0}
    if pct <= 0:
        _maintenance_error = None
        return empty
    page_count, free_before, free_pct = _freelist_pct(conn)
    # 100 means "reclaim whenever any page is free"; a strict percentage
    # comparison would require the whole file to be free and never fire.
    if page_count <= 0 or free_before <= 0 or (pct < 100 and free_pct < pct):
        _maintenance_error = None
        return empty
    if conn.execute("PRAGMA auto_vacuum").fetchone()[0] != AUTO_VACUUM_MODE:
        _log_maintenance_once(
            "Storage maintenance: auto_vacuum is not INCREMENTAL; "
            "reclamation skipped")
        return None
    # One pass is capped at pct% of the file, so a large freelist drains over
    # several cleanup cycles instead of blocking the writer once.
    limit = min(free_before, max(1, page_count * pct // 100))
    result = _run_incremental_vacuum(conn, limit)
    reclaimed = max(0, free_before - result["freelist"])
    log.info(
        "Storage maintenance: reclaimed %d pages (%.1f MB); "
        "freelist %d -> %d, page_count %d -> %d",
        reclaimed, reclaimed * result["page_size"] / (1024 * 1024),
        free_before, result["freelist"], page_count, result["page_count"],
    )
    return {
        "analyzed": analyzed,
        "reclaimed_pages": reclaimed,
        "page_count": result["page_count"],
        "freelist": result["freelist"],
    }


def maintain_storage(conn: sqlite3.Connection | None, lock, deleted: dict[str, int] | None = None):
    """Bound storage growth after cleanup: incremental vacuum + fresh stats.

    Runs on the writer thread under ``lock``; never on the event loop. The
    vacuum is one pass capped at ``c.vacuum_freelist_pct`` percent of the file
    (``0`` disables it), followed by a bounded WAL reset. A table whose purge
    removed a material fraction of its rows is re-analyzed. Failures log once
    and leave the database intact for the next cleanup to retry.
    """
    if not lock.acquire(timeout=LOCK_TIMEOUT_SECS):
        _log_maintenance_once(
            "Storage maintenance: write lock busy; retrying next cleanup")
        return None
    try:
        if conn is None:
            return None
        if conn.in_transaction:
            _log_maintenance_once(
                "Storage maintenance: write transaction open; retrying next cleanup")
            return None
        try:
            analyzed = _refresh_planner_stats(conn, deleted)
        except Exception as e:
            with contextlib.suppress(Exception):
                conn.rollback()
            _log_maintenance_once("Storage maintenance: statistics refresh failed", e)
            return None
        pending_at_entry = _checkpoint_pending
        result = _reclaim_if_due(conn, c.vacuum_freelist_pct, analyzed)
        # The WAL reset is its own step: a WAL grown by a bulk import or a
        # transient long reader must be reset on every pass, not only when a
        # vacuum is due (``vacuum_freelist_pct: 0`` disables reclamation, not
        # hygiene). Run it after the vacuum so the frames the vacuum just
        # created are included.
        settled = _settle_checkpoint(conn)
        if result is None:
            return None
        if pending_at_entry and not settled:
            return None
        return result
    except Exception as e:
        with contextlib.suppress(Exception):
            conn.rollback()
        _log_maintenance_once("Storage maintenance failed", e)
        return None
    finally:
        lock.release()
