"""Round-26 durability prevention tests (A1-1, A1-2, A1-5).

Each case pins an owner-level fix:

* A1-1 - ``_refuse_future_schema`` opened the database read-only. A hot
  rollback journal cannot be recovered on a read-only connection, so the probe
  raised ``SQLITE_READONLY_ROLLBACK`` and the boot classifier advised
  restoring or removing the database. The probe now yields to the
  write-capable open, which recovers the journal and re-asks the ledger rule;
* A1-2 - ``scheduler.apply_auto_archive`` collected candidates and then
  awaited ``db.archive_models`` with no intent lock, so a reload that applied
  ``archived: false`` in that window was overwritten by the stale auto cycle;
* A1-5 - ``db._read_conn`` could pass its entry ``_closed`` check, wait for
  the pool lock, and then ``_connect`` a new empty database after ``close()``
  had drained the pool at a path that was moved or removed.

The shared registry/entry helpers live in ``test_round11_durability`` and are
imported, not copied, so a change to the seeded registry shape has one owner.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import subprocess
import sys
import threading
import time

import pytest
from _config_helpers import loaded_config as _loaded_config  # noqa: F401 - pytest fixture
from test_round11_durability import _install_single_model_registry

from backend import config, db, scheduler, storage
from backend import state as st
from backend.metrics import make_cache_entry

_HOT_JOURNAL_SEED = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("PRAGMA journal_mode = DELETE")
# One page of cache forces the uncommitted transaction to spill: a transaction
# that never writes a page leaves a zero-magic journal SQLite does not treat
# as hot, and the case would not reproduce.
conn.execute("PRAGMA cache_size = 1")
conn.execute("PRAGMA page_size = 4096")
conn.execute("PRAGMA auto_vacuum = 0")
conn.execute("CREATE TABLE seed (id INTEGER PRIMARY KEY, value TEXT)")
conn.executemany("INSERT INTO seed(value) VALUES (?)", [("committed",)] * 4000)
conn.commit()
conn.execute("BEGIN")
conn.executemany("INSERT INTO seed(value) VALUES (?)", [("uncommitted",)] * 4000)
os._exit(7)
"""

_HOT_JOURNAL_FUTURE_SCHEMA = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("PRAGMA journal_mode = DELETE")
conn.execute("PRAGMA cache_size = 1")
conn.execute("PRAGMA page_size = 4096")
conn.execute("PRAGMA auto_vacuum = 0")
conn.execute(
    "CREATE TABLE schema_migrations ("
    "version INTEGER PRIMARY KEY, name TEXT, applied_at REAL)"
)
conn.execute(
    "INSERT INTO schema_migrations VALUES (999, 'from-a-newer-release', 0)"
)
conn.commit()
conn.execute("BEGIN")
conn.executemany(
    "INSERT INTO schema_migrations VALUES (?, 'uncommitted', 0)",
    [(version,) for version in range(1000, 5000)],
)
os._exit(7)
"""


def _leave_hot_journal(path, script):
    """Run ``script`` so the process dies with an uncommitted transaction."""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 7, proc.stderr
    journal = path.with_name(path.name + "-journal")
    assert journal.exists(), "the subprocess left no hot journal"
    return journal


# ── A1-1: a hot journal is recovered, never reported as a damaged file ────


def test_a11_hot_journal_is_recovered_before_any_refusal(tmp_path, caplog):
    """The read-only ledger probe cannot roll back a hot journal.

    Pre-fix that ``SQLITE_READONLY_ROLLBACK`` fell through the boot classifier
    to the destructive ``restore it from a backup or remove it`` message. The
    probe must yield to the write-capable open, which recovers the journal
    before the layout conversion runs.
    """
    path = tmp_path / "hot.db"
    db.close()
    journal = _leave_hot_journal(path, _HOT_JOURNAL_SEED)
    try:
        with caplog.at_level(logging.INFO, logger="modelwatcher"):
            db.init(path)
        assert "read-only open cannot recover a pending journal" in caplog.text
        assert "restore it from a backup or remove it" not in caplog.text
        with db._ReadConn() as conn:
            rows = conn.execute("SELECT COUNT(*) FROM seed").fetchone()[0]
        assert rows == 4000, "the committed rows did not survive recovery"
        assert not journal.exists()
    finally:
        db.close()


def test_a11_hot_journal_cannot_hide_a_future_schema_from_the_layout(tmp_path):
    """The ledger rule still runs on the recovered database, before VACUUM."""
    path = tmp_path / "hot-future.db"
    db.close()
    journal = _leave_hot_journal(path, _HOT_JOURNAL_FUTURE_SCHEMA)
    try:
        with pytest.raises(RuntimeError) as excinfo:
            db.init(path)
        message = str(excinfo.value)
        assert "999" in message and "newer" in message
        assert "restore it from a backup or remove it" not in message
        assert db._closed is True
        assert db._write_conn is None

        conn = sqlite3.connect(str(path))
        try:
            # The write-capable probe recovered the journal and refused the
            # newer ledger before converge_layout could rewrite the file.
            assert conn.execute("PRAGMA page_size").fetchone()[0] == 4096
            assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        finally:
            conn.close()
        assert not journal.exists()
    finally:
        db.close()


def test_a11_readonly_boot_error_never_advises_removal(tmp_path):
    """A write-protected database names permissions, never deletion."""

    class _Readonly(sqlite3.OperationalError):
        sqlite_errorcode = 776  # SQLITE_READONLY_ROLLBACK

    message = str(storage.database_boot_error(
        tmp_path / "readonly.db", _Readonly("attempt to write a readonly database")
    ))
    assert "cannot be written" in message
    assert "mount" in message and "permissions" in message
    assert "remove" not in message and "restore" not in message


# ── A1-2: auto-archive cannot overwrite a reload's archived: false ────────


def test_a12_auto_archive_cannot_overwrite_a_reload_unarchive(
    fresh_db, monkeypatch
):
    """The auto owner shares the intent lock, so the reload's word is last.

    ``apply_auto_archive`` used to collect candidates and await
    ``db.archive_models`` with no lock: a reload that applied
    ``archived: false`` in that window was then overwritten by the stale auto
    sequence, and ``_recheck_eligible_entry`` refuses an archived directive, so
    the escape hatch stayed lost until another reload.

    The gate is the archive sequence's barrier flush: the candidate snapshot is
    already taken and the keys reserved, so the reload can apply its directive
    while the stale decision waits to be written. (Parking the prune itself
    would not reproduce the race: the reload's own durable writes queue behind
    it on the single-thread writer executor and would still land last.)
    """
    model = "R11::auto-race"
    config.reload_config()
    # A fresh lock: asyncio.Lock binds to the first loop that contends, and the
    # retry regression above already contended on the module-level lock in its
    # own loop.
    monkeypatch.setattr(db, "_archive_intent_lock", asyncio.Lock())
    try:
        _install_single_model_registry(model, archived=None)
        monkeypatch.setattr(st.c, "auto_archive_enabled", True, raising=False)
        monkeypatch.setattr(st.c, "auto_archive_offline_duration", 1, raising=False)
        st.model_cache[model] = make_cache_entry(
            status="error", degraded_since=time.time() - 10_000,
        )

        reached = threading.Event()
        release = threading.Event()

        class _GatedBatcher:
            async def flush(self):
                reached.set()
                return await asyncio.to_thread(release.wait, 10)

        monkeypatch.setattr(db, "write_batcher", _GatedBatcher())

        async def race():
            auto_task = asyncio.create_task(scheduler.apply_auto_archive())
            # The auto cycle has its candidate snapshot and is parked in the
            # shared sequence before the durable archive.
            assert await asyncio.to_thread(reached.wait, 10), (
                "auto-archive never reached the barrier flush"
            )
            # The operator adds archived: false while that cycle is parked.
            _install_single_model_registry(model, archived=False)
            reload_task = asyncio.create_task(
                config.apply_db_changes({"added": [], "removed": []})
            )
            # Give the reload time to reach the serialization point, then let
            # the auto cycle commit; the reload's unarchive must be last.
            await asyncio.sleep(0.25)
            release.set()
            return await auto_task, await reload_task

        _, reloaded = asyncio.run(race())

        assert reloaded is True
        assert db.load_all_archived() == {}
        assert model not in st._archived_model_keys
    finally:
        st._archived_model_keys.pop(model, None)
        config.reload_config()


# ── A1-5: a read during shutdown cannot recreate the database ─────────────


def test_a15_read_conn_after_close_does_not_recreate_the_database(
    tmp_path, monkeypatch
):
    """The reader re-checks the lifecycle after the pool-lock wait.

    A read that passes the entry ``_closed`` check and then waits for
    ``_read_pool_lock`` used to resume after ``close()`` drained the pool and
    ``_connect`` a new empty file at a path that was moved or removed.
    """
    path = tmp_path / "read-close.db"
    db.close()
    db.init(path)

    def close_and_remove():
        # The shutdown move/remove lands after _read_conn's first check but
        # before it takes the pool lock.
        db.close()
        path.unlink()
        return True

    monkeypatch.setattr(db, "_recover_if_wal_replaced", close_and_remove)
    try:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db._read_conn()
        assert not path.exists(), "the read recreated a 0-byte database"
    finally:
        db.close()


# ── A1-2 follow-up: a stale announcement cannot outlive the live map ──────


def test_a12_stale_archive_announcement_is_dropped(monkeypatch):
    """The live archive map filters the announcement it is about to send.

    Auto-archive released the intent lock before broadcasting. A reload in
    that gap unarchived the model and broadcast ``config_updated``; the later
    stale ``archive {key: "auto"}`` message then re-applied the archived
    projection on every connected page until the next poll. ``_announce_archived``
    now drops an archive entry the map no longer holds (and a restore entry it
    does hold).
    """
    sent = []

    class _WS:
        async def broadcast(self, message):
            sent.append(message)

    monkeypatch.setattr(scheduler, "ws_mgr", _WS())
    key = "R11::announce"
    try:
        st._archived_model_keys[key] = "auto"
        asyncio.run(scheduler._announce_archived({key: "auto"}))
        assert [m["models"] for m in sent] == [{key: "auto"}]

        # A reload unarchived it: the stale auto message must not resurrect it.
        st._archived_model_keys.pop(key, None)
        asyncio.run(scheduler._announce_archived({key: "auto"}))
        assert len(sent) == 1

        # A restore is equally stale while the map still holds the key.
        st._archived_model_keys[key] = "auto"
        asyncio.run(scheduler._announce_archived({key: False}))
        assert len(sent) == 1

        st._archived_model_keys.pop(key, None)
        asyncio.run(scheduler._announce_archived({key: False}))
        assert [m["models"] for m in sent] == [{key: "auto"}, {key: False}]
    finally:
        st._archived_model_keys.pop(key, None)
