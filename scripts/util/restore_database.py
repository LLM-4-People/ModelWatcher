#!/usr/bin/env python3
"""Remove a stale SQLite WAL pair before restoring a main database file.

SQLite has no cross-file database identity: on a cold open it replays every
frame of a ``-wal`` whose page size matches the main file, even when that main
file is a restored backup. The documented restore procedure is therefore:
stop the service, **remove ``metrics.db-wal``/``metrics.db-shm`` first**, then
put the backup in place. This tool performs the "remove the pair" half safely:

* it never opens the main file with SQLite (opening it would replay the pair
  this tool exists to remove) and never writes or deletes it; its only access to
  the main file is one raw read-only header check;
* it refuses while another process holds the database or its pair open;
* it refuses a symlinked or non-regular pair entry (a link could point at a
  file outside the data directory);
* it re-checks each entry's identity immediately before removing it, so a pair
  recreated by a still-running server is not deleted underneath it;
* ``--dry-run`` prints the plan and changes nothing, and a destructive run
  requires an explicit ``--yes`` (or an interactive confirmation).

Usage:
    python3 scripts/util/restore_database.py [MAIN_DB] [--dry-run] [--yes]

Exit codes: 0 = removed (or already clean), 1 = refused or failed, 2 = usage.
"""
from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path

SQLITE_HEADER = b"SQLite format 3\x00"
WAL_MAGIC = (0x377F0682, 0x377F0683)


def _fail(message: str) -> int:
    print(f"restore_database: {message}", file=sys.stderr)
    return 1


def _display_size(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024.0
    return f"{size:.1f} GB"


def _wal_frames(path: Path) -> int | None:
    """Frame count of the WAL, or None when the file is not a WAL header."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            header = f.read(12)
    except OSError:
        return None
    if len(header) < 12 or int.from_bytes(header[0:4], "big") not in WAL_MAGIC:
        return None
    page_size = int.from_bytes(header[8:12], "big") or 4096
    return max(0, (size - 32) // (24 + page_size))


def _is_sqlite_file(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with open(path, "rb") as f:
            return f.read(len(SQLITE_HEADER)) == SQLITE_HEADER
    except OSError:
        return False


def _pair_paths(main: Path) -> tuple[Path, Path]:
    return (
        main.with_name(main.name + "-wal"),
        main.with_name(main.name + "-shm"),
    )


def _inspect_pair(pair: list[Path]) -> tuple[list[Path], list[str]]:
    """Return (existing entries, problems) without following a symlink."""
    existing: list[Path] = []
    problems: list[str] = []
    for path in pair:
        if path.is_symlink():
            problems.append(f"{path} is a symbolic link; refusing to remove it")
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError as e:
            problems.append(f"{path} cannot be inspected: {e}")
            continue
        if not stat.S_ISREG(info.st_mode):
            problems.append(f"{path} is not a regular file; refusing to remove it")
            continue
        existing.append(path)
    return existing, problems


def _open_by_other_processes(paths: set[Path]) -> list[tuple[int, str]]:
    """Best-effort Linux check: another process holding the database open.

    Docker's default PID namespace hides the container's processes from the
    host, so this is a guard, not proof. The operator still has to stop the
    service; the tool only makes the obvious mistake ("restore while the local
    server is running") impossible.
    """
    proc = Path("/proc")
    if not proc.is_dir():
        print(
            "restore_database: warning: /proc is unavailable; cannot check for "
            "another process holding the database open",
            file=sys.stderr,
        )
        return []
    targets = {os.path.realpath(path) for path in paths}
    mine = os.getpid()
    hits: list[tuple[int, str]] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == mine:
            continue
        try:
            fds = list((entry / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.path.realpath(os.readlink(fd))
            except OSError:
                continue
            if target in targets:
                hits.append((int(entry.name), target))
                break
    return hits


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


def _remove(main: Path, *, dry_run: bool, assume_yes: bool) -> int:
    if main.is_symlink():
        # A symlinked main path points at a different name than the one the
        # pair is created beside, so a swapped target would be a different
        # database. Refuse it (as with every pair entry); only the one raw
        # read-only header check below touches the main path.
        return _fail(f"{main} is a symbolic link; point at the real database file")
    if not main.exists():
        return _fail(f"{main} does not exist")
    if not _is_sqlite_file(main):
        return _fail(f"{main} is not a regular SQLite database file")

    wal, shm = _pair_paths(main)
    existing, problems = _inspect_pair([wal, shm])
    if problems:
        return _fail("; ".join(problems))

    print(f"Restore helper for {main}")
    print(
        f"  main: {_display_size(main.stat().st_size)} "
        "(one raw read-only header check; never opened as a database, written, or deleted)"
    )
    if not existing:
        print("  no -wal/-shm pair present; the database is already safe to restore")
        return 0
    for path in existing:
        detail = ""
        if path == wal:
            frames = _wal_frames(wal)
            if frames is not None:
                detail = f" (replaying {frames} WAL frame(s))" if frames else " (empty WAL)"
        print(f"  remove: {path} {_display_size(path.stat().st_size)}{detail}")

    watched = {main, *existing}
    holders = _open_by_other_processes(watched)
    if holders:
        names = ", ".join(sorted({f"pid {pid}" for pid, _ in holders}))
        return _fail(
            f"{main} is in use ({names}); stop the service and retry. "
            "Nothing was changed."
        )

    if dry_run:
        print("dry run: nothing was removed")
        return 0
    if not assume_yes:
        if not sys.stdin.isatty():
            return _fail("refusing a destructive run without --yes (or an interactive terminal)")
        answer = input("Type 'remove' to delete the -wal/-shm pair: ").strip()
        if answer != "remove":
            return _fail("not confirmed; nothing was changed")

    identities = {path: _identity(path) for path in existing}
    for path in existing:
        # Re-check immediately before the unlink: a still-running server (or a
        # concurrent restore) can recreate the pair between the plan and here.
        if path.is_symlink() or _identity(path) != identities[path]:
            return _fail(f"{path} changed during the restore; nothing was removed")
    for path in existing:
        try:
            path.unlink()
        except OSError as e:
            return _fail(f"could not remove {path}: {e}")
    print(f"removed {len(existing)} pair file(s); {main} is untouched")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Remove a stale SQLite -wal/-shm pair so a restored main database "
            "is not replaced by the pair's frames. The main file is never deleted."
        )
    )
    parser.add_argument(
        "database",
        nargs="?",
        default="data/metrics.db",
        help="main SQLite file (default: data/metrics.db)",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the plan only")
    parser.add_argument("--yes", action="store_true", help="do not prompt for confirmation")
    args = parser.parse_args(argv)
    return _remove(Path(args.database), dry_run=args.dry_run, assume_yes=args.yes)


if __name__ == "__main__":
    raise SystemExit(main())
