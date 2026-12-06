"""Round-10 durability prevention tests (R1 findings F2-F9).

Every test here fails on the pre-fix code (`277612b`) and pins the owner-level
fix:

* F2 - a transient writer-reopen failure during WAL-replacement recovery used
  to wedge every later read/write with "database is recovering from a WAL
  replacement" until a restart;
* F3 - a manual ``archived: true`` directive deferred by an in-flight test was
  dropped silently and never retried;
* F4 - a database whose ledger is newer than this build was accepted;
* F5 - retention's post-commit cache sync wrote a stale ``first_ts_epoch`` /
  ``archived`` snapshot over a newer writer's value;
* F6 - the maintenance WAL reset was unreachable with ``vacuum_freelist_pct: 0``
  (or a below-trigger freelist);
* F7 - a transient SQLITE_BUSY during layout conversion was reported as a
  restored/corrupt database with "move or remove" advice;
* F8 - a read after ``close()`` reopened (and could create) the database file;
* F9 - audit/probe retention purges left the cached latest slot pointing at a
  row that no longer exists.

F1 deliberately adds no restart epoch: it misses the primary accident (a
backup taken after the last clean stop) and adds a false-refusal window. The
accepted pair is reported at boot; the procedure lives in the docs.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from _config_helpers import loaded_config as _loaded_config  # noqa: F401 - pytest fixture
from _record_fixture import benchmark_record as _record

from backend import config, db, db_probe, migrations, scheduler, storage
from backend import state as st
from backend.metrics import make_cache_entry

DAY = 86400.0


def _empty_read_pool():
    with db._read_pool_lock:
        while db._read_pool:
            db._read_pool.pop().close()


def _first_ts(model_key):
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?",
            (model_key,),
        ).fetchone()
    return row["first_ts_epoch"] if row else None


REPO_ROOT = Path(__file__).resolve().parents[2]


# ── F1: a replayed same-page-size pair must be visible at boot ─────────────


def test_same_page_size_stale_wal_is_replayed_and_warns(tmp_path, caplog):
    """A same-page-size WAL is replayed by SQLite; the boot must say so.

    This is the documented (and unavoidable) behaviour: SQLite has no
    cross-file database identity, so the only defence is the operator removing
    the pair before a restore. One WARNING naming all three paths is what makes
    that accident visible without pretending to prevent it.
    """
    path = tmp_path / "stale.db"
    child = """
import os, sys, time
from pathlib import Path
from backend import db
db.init(Path(sys.argv[1]))
db.insert_result("F1::model", {
    "ts_epoch": time.time(), "timestamp": "t", "test_type": "benchmark",
    "available": True, "success": True, "ttft_ms": 100.0, "tps": 50.0,
    "provider": "F1", "request_id": "replayed",
})
db.commit()
os._exit(0)
"""
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    subprocess.run(
        [sys.executable, "-c", child, str(path)],
        check=True, env=env, capture_output=True, timeout=120,
    )
    wal = Path(str(path) + "-wal")
    assert wal.exists() and wal.stat().st_size > 32, "the child left no WAL frames"

    db.close()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        db.init(path)
    try:
        assert any(
            r["request_id"] == "replayed"
            for r in db.get_model_history("F1::model", 10)
        ), "the accepted pair must be replayed, not refused"
        warnings = [
            r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING
            and "was not stopped cleanly" in r.getMessage()
        ]
        assert len(warnings) == 1, [r.getMessage() for r in caplog.records]
        message = warnings[0]
        assert str(path) in message
        assert str(wal) in message
        assert str(path) + "-shm" in message
        assert "replaying" in message
        assert "remove the pair first" in message
    finally:
        db.close()


# ── F2: transient reopen failure during WAL-replacement recovery ────────────


def test_f2_transient_reopen_failure_must_not_wedge_the_pool(
    fresh_db, tmp_path, monkeypatch, caplog
):
    """One failed reopen must be retried on the next checkout, not wedge forever."""
    model = "F2::model"
    db_path = str(tmp_path / "test.db")
    now = time.time()
    for i in range(3):
        db.insert_result(model, _record(now - 30 + i, request_id=f"before-{i}"))
        db.commit()
    assert os.path.exists(db_path + "-wal")

    # Warm the pool so a pre-incident connection keeps the orphaned WAL open.
    db._return_read_conn(db._read_conn(), gen=db._pool_generation)

    # The restore/backup accident: the open pair is renamed aside, the writer
    # keeps committing to the orphaned WAL, and new connections see the new
    # (empty) pair through a stale shm header.
    os.rename(db_path + "-wal", db_path + "-wal.hidden")
    os.rename(db_path + "-shm", db_path + "-shm.hidden")
    for i in range(3):
        db.insert_result(model, _record(now + i, request_id=f"after-{i}"))
        db.commit()
    _empty_read_pool()

    real_open = db._open_write_conn
    failures = {"left": 1}

    def flaky_open():
        if failures["left"]:
            failures["left"] -= 1
            # What a FUSE/restore/permission transient looks like to sqlite3.
            raise sqlite3.OperationalError("database is locked")
        real_open()

    monkeypatch.setattr(db, "_open_write_conn", flaky_open)

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        # The bounded attempt runs and fails; this checkout reports pending -
        # not "database is closed" (that is the post-shutdown state only).
        with pytest.raises(sqlite3.OperationalError) as excinfo:
            db.get_model_history(model, 100)
        assert "recovering from a WAL replacement" in str(excinfo.value)
        assert "database is closed" not in str(excinfo.value)
    assert failures["left"] == 0, "one checkout must make exactly one bounded attempt"

    # The next checkout retries the reopen (the orphaned WAL was already
    # checkpointed before the writer closed) and serves the coherent generation.
    rows = db.get_model_history(model, 100)
    assert len(rows) == 6
    assert {r["request_id"] for r in rows} == {
        "before-0", "before-1", "before-2", "after-0", "after-1", "after-2",
    }
    assert db._write_conn is not None
    assert failures["left"] == 0, "the reopen was not retried"
    assert any(
        "WAL recovery reopen failed; retrying on the next checkout"
        in record.getMessage()
        for record in caplog.records
    ), [r.getMessage() for r in caplog.records]

    # The recovered writer is usable: the next result is durable and readable.
    db.insert_result(model, _record(now + 10, request_id="after-recovery"))
    db.commit()
    assert any(r["request_id"] == "after-recovery" for r in db.get_model_history(model, 100))
    _empty_read_pool()


# ── F8: reads after close() must not reopen/create the file ────────────────


def test_f8_read_after_close_must_not_recreate_the_database(tmp_path):
    db.close()
    path = tmp_path / "closed.db"
    db.init(path)
    db.insert_result("F8::model", _record(time.time(), request_id="only"))
    db.commit()
    db.close()
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(str(path) + suffix)
    assert not path.exists()

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db.get_model_history("F8::model", 10)
    assert not path.exists(), "a read after close() recreated the database file"


# ── F3: a deferred manual archive must be visible and converge ─────────────


def _install_single_model_registry(model_key: str, *, archived: bool):
    from backend import models

    st.model_registry.clear()
    st.model_registry.append({
        "id": model_key,
        "provider": "Round10",
        "model_id": "m",
        "name": "m",
        "archived": archived,
    })
    st.models_cfg.clear()
    st.models_cfg.update({
        "providers": [{
            "name": "Round10",
            "api_url": "https://round10.example/v1",
            "models": [{"id": "m"}],
        }],
    })
    models._rebuild_registry_index()


def test_f3_manual_archive_deferral_is_pending_and_converges(fresh_db, caplog):
    """An in-flight test defers the archive; the retry owner converges it.

    A deferral is a normal in-progress condition, not a database-sync failure:
    the reload must keep reporting success (at startup ``False`` is fatal) while
    the directive is retried on the next scheduler cycle.
    """
    model = "Round10::m"
    config.reload_config()
    try:
        _install_single_model_registry(model, archived=True)
        st.running_tests.add(model)

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="modelwatcher"):
            ok = asyncio.run(config.apply_db_changes({"added": [], "removed": []}))

        assert ok is True, "a normal deferral must not be reported as a sync failure"
        assert model not in db.load_all_archived()
        assert db._deferred_archives.get(model) == "manual"
        assert any(
            "deferred while a test is in flight" in r.getMessage()
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

        # The scheduler's next cycle (retry before dispatch) converges it.
        st.running_tests.discard(model)
        assert asyncio.run(db.retry_deferred_archives()) == {model: "manual"}
        assert db.load_all_archived() == {model: "manual"}
        assert st._archived_model_keys.get(model) == "manual"
        assert model not in db._deferred_archives
        assert scheduler._is_dispatchable(model) is False

        # Idempotent: nothing pending on the next cycle.
        assert asyncio.run(db.retry_deferred_archives()) == {}
        assert db.load_all_archived() == {model: "manual"}
    finally:
        st.running_tests.discard(model)
        st._archived_model_keys.pop(model, None)
        db.clear_deferred_archives()
        config.reload_config()


def test_f3_deferred_archive_for_a_removed_model_is_dropped(fresh_db):
    """A key removed from the registry must not be retried (set_archived
    would create a model_state row for a model that no longer exists)."""
    db.defer_archives({"Gone::model"}, "manual")
    assert "Gone::model" in db._deferred_archives
    assert asyncio.run(db.retry_deferred_archives()) == {}
    assert "Gone::model" not in db._deferred_archives
    assert db.load_all_archived() == {}


# ── F4: a newer schema must be refused ────────────────────────────────────


def test_f4_future_schema_must_be_refused_before_any_migration(tmp_path):
    path = tmp_path / "future.db"
    db.close()
    db.init(path)
    db.close()

    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) "
            "VALUES (999, 'from-a-newer-release', 0)"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError) as excinfo:
        db.init(path)
    message = str(excinfo.value)
    assert "999" in message
    assert str(migrations._LATEST_VERSION) in message
    assert "newer release" in message
    assert db._write_conn is None

    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute(
            "SELECT MAX(version) FROM schema_migrations"
        ).fetchone()[0] == 999
    finally:
        conn.close()
    db.close()


# ── F5: retention must not clear a newer writer's first_ts_epoch ──────────


def test_f5_retention_sync_must_not_clear_a_newer_first_ts(fresh_db, monkeypatch):
    # Raw age deletion is the documented folding-disabled opt-out.
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    model = "F5::model"
    now = time.time()
    old = now - 200 * DAY
    db.insert_result(model, _record(old, request_id="old"))
    db.commit()
    db.upsert_model_state(model, {
        "status": "online",
        "first_ts_epoch": old,
        "total_tests": 1,
        "total_success": 1,
    })
    db.commit()
    entry = make_cache_entry(
        status="online",
        first_ts_epoch=old,
        last_benchmark_epoch=old,
        recent_history=[_record(old, request_id="old")],
    )
    st.model_cache[model] = entry

    reached = threading.Event()
    release = threading.Event()
    real_sync = db._sync_after_retention
    calls = {"count": 0}

    def gated_sync(*args, **kwargs):
        # Signature-agnostic: the pre-fix function took four arguments, the
        # fixed one carries the compare-and-set stamp as a fifth.
        calls["count"] += 1
        reached.set()
        assert release.wait(10), "the test never released the retention sync"
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(db, "_sync_after_retention", gated_sync)

    outcome = {}

    def purge():
        outcome["deleted"] = db.delete_old_results(now - 90 * DAY, db.cache_stamp())

    worker = threading.Thread(target=purge)
    worker.start()
    try:
        assert reached.wait(10), "delete_old_results never reached the cache sync"
        # A result write commits after the purge transaction but before the
        # cache sync: it owns a newer durable start and a newer cache value.
        asyncio.run(db.record_result_async(
            model, _record(now, request_id="new"), True, st.model_cache
        ))
    finally:
        release.set()
        worker.join(10)

    assert not worker.is_alive()
    assert calls["count"] == 1
    assert outcome["deleted"] == 1
    # The purge must not replace the value the newer writer owns. The writer
    # bumped _write_seq, which is the CAS token even though its cache start
    # stayed at the last surviving start it knew; the durable row carries the
    # new record's timestamp. What must never happen is the purge's stale
    # ``None`` landing on top of the writer.
    assert entry["first_ts_epoch"] is not None, (
        "the purge sync cleared a newer writer's first_ts_epoch"
    )
    assert entry["first_ts_epoch"] == pytest.approx(old, abs=2)
    assert entry.get("_write_seq") == 1
    assert _first_ts(model) == pytest.approx(now, abs=2)
    assert entry["last_benchmark_epoch"] == pytest.approx(now, abs=2)


# ── F6: the maintenance WAL reset is independent of reclamation ────────────


def test_f6_maintenance_must_truncate_the_wal_with_vacuum_disabled(
    fresh_db, monkeypatch
):
    conn = db._write_conn
    wal = db._db_path.with_name(db._db_path.name + "-wal")
    storage._maintenance_error = None
    storage._checkpoint_pending = False
    monkeypatch.setattr(st.c, "vacuum_freelist_pct", 0)

    conn.execute("CREATE TABLE bloat(payload BLOB)")
    conn.executemany(
        "INSERT INTO bloat(payload) VALUES (zeroblob(16000))",
        [() for _ in range(300)],
    )
    conn.commit()
    conn.execute("DELETE FROM bloat")
    conn.commit()
    assert wal.exists() and wal.stat().st_size > 1_000_000, (
        wal.stat().st_size if wal.exists() else None
    )

    result = db.maintain_storage()

    assert result == {"analyzed": [], "reclaimed_pages": 0}
    assert not wal.exists() or wal.stat().st_size == 0, (
        f"vacuum_freelist_pct: 0 left the WAL at {wal.stat().st_size} bytes"
    )
    assert storage._checkpoint_pending is False
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


# ── F7: a transient lock is not a corrupt/restored database ───────────────


def test_f7_locked_layout_conversion_must_not_advise_removing_the_database(
    tmp_path,
):
    db.close()
    path = tmp_path / "locked.db"
    writer = sqlite3.connect(str(path))
    try:
        # Legacy layout: layout convergence has real work to do (journal mode
        # switch + VACUUM), which is what a concurrent reader blocks.
        writer.execute("PRAGMA page_size = 4096")
        writer.execute("CREATE TABLE marker(v TEXT, extra TEXT)")
        writer.executemany(
            "INSERT INTO marker(v, extra) VALUES (?, ?)",
            [("x", str(i)) for i in range(500)],
        )
        writer.commit()
        assert writer.execute("PRAGMA page_size").fetchone()[0] == 4096

        reader = sqlite3.connect(str(path), isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM marker").fetchone()
        try:
            with pytest.raises(RuntimeError) as excinfo:
                db.init(path)
            message = str(excinfo.value)
            assert "in use" in message or "locked" in message, message
            assert "moved or removed" not in message, message
            assert "not a usable SQLite" not in message, message
        finally:
            reader.execute("COMMIT")
            reader.close()

        # The file was never damaged: it boots as soon as the reader leaves.
        db.init(path)
        assert db._write_conn.execute(
            "SELECT COUNT(*) FROM marker"
        ).fetchone()[0] == 500
        assert db._write_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        db.close()
        writer.close()


# ── F9: audit/probe purges reconcile the cached latest slot ───────────────


def test_f9_audit_probe_retention_must_sync_the_cached_latest(fresh_db):
    model = "F9::model"
    now = time.time()
    db.set_archived({model}, True, "manual")
    db_probe.insert_audit_result(model, {"ts_epoch": now - 30 * DAY, "suites": []})
    db_probe.insert_audit_result(model, {"ts_epoch": now - 1 * DAY, "suites": []})
    db_probe.insert_probe_result(model, {
        "ts_epoch": now - 30 * DAY,
        "supports_vision": True,
    })
    assert db_probe.get_latest_audit_results()[model]["ts_epoch"] == pytest.approx(
        now - 1 * DAY, abs=1
    )

    st.model_cache.clear()
    entry = make_cache_entry(
        last_audit_result={"ts_epoch": now - 30 * DAY, "suites": []},
        last_audit_epoch=now - 30 * DAY,
        last_probe_result={"ts_epoch": now - 30 * DAY, "supports_vision": True},
        last_probe_epoch=now - 30 * DAY,
    )
    st.model_cache[model] = entry

    # Archived rows are pruned only by their own bound: both purge owners get
    # the same explicit cutoff here (the scheduler resolves it internally).
    archived_cut = now - 10 * DAY
    purged_audit = db_probe.delete_old_audit_results(now, archived_cut)
    purged_probe = db_probe.delete_old_probe_results(now, archived_cut)
    assert purged_audit == {"deleted": 1, "models": {model}}
    assert purged_probe == {"deleted": 1, "models": {model}}

    st.metrics_cache["dirty"] = False
    changed = db.refresh_audit_projection(archived_cut, purged_audit["models"])
    changed_probe = db.refresh_probe_projection(archived_cut, purged_probe["models"])

    assert changed is True and changed_probe is True
    assert st.metrics_cache["dirty"] is True, "the metrics ETag body must be invalidated"
    # The audit slot is replaced by the surviving newest durable row...
    assert entry["last_audit_result"] is not None
    assert entry["last_audit_epoch"] == pytest.approx(now - 1 * DAY, abs=1)
    assert entry["last_audit_result"]["ts_epoch"] == pytest.approx(now - 1 * DAY, abs=1)
    # ...and a probe whose only row is gone is cleared, not served forever.
    assert entry["last_probe_result"] is None
    assert entry["last_probe_epoch"] is None

    # Idempotent: an unchanged durable projection reports no change.
    st.metrics_cache["dirty"] = False
    assert db.refresh_audit_projection(archived_cut, purged_audit["models"]) is False
    assert db.refresh_probe_projection(archived_cut, purged_probe["models"]) is False
    assert st.metrics_cache["dirty"] is False
    assert entry["last_audit_epoch"] == pytest.approx(now - 1 * DAY, abs=1)
    assert entry["last_probe_result"] is None


# ── F2/F8 lifecycle invariants ────────────────────────────────────────────


def test_lifecycle_closed_flag_and_closed_read(tmp_path, monkeypatch):
    """_closed is True at rest, cleared by init(), set by close() under the lock."""
    import backend.storage as storage

    db.close()
    assert db._closed is True
    assert db._write_conn is None

    seen = {}
    real_check = storage.check_wal_pair

    def probe(path):
        # The flag is cleared before the file is opened, so no reader can see
        # "open" while the previous generation is still live.
        seen["closed"] = db._closed
        real_check(path)

    monkeypatch.setattr(storage, "check_wal_pair", probe)
    path = tmp_path / "lifecycle.db"
    db.init(path)
    assert seen.get("closed") is False
    assert db._closed is False
    db.close()
    assert db._closed is True
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        db._read_conn()
    assert path.exists(), "a read after close() must not remove or recreate the file"


# ── F1 restore tool: pair removal is the mandatory half of the procedure ───

RESTORE_TOOL = REPO_ROOT / "scripts" / "util" / "restore_database.py"


def _make_sqlite(path: Path):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE marker(v TEXT)")
        conn.execute("INSERT INTO marker VALUES ('main')")
        conn.commit()
    finally:
        conn.close()


def _make_pair(path: Path, frames: int = 2) -> tuple[Path, Path]:
    wal = Path(str(path) + "-wal")
    shm = Path(str(path) + "-shm")
    header = (0x377F0682).to_bytes(4, "big") + (3007000).to_bytes(4, "big")
    header += (4096).to_bytes(4, "big") + b"\x00" * 20
    wal.write_bytes(header + b"\x00" * (24 + 4096) * frames)
    shm.write_bytes(b"\x00" * 100)
    return wal, shm


def _run_restore(*args, timeout=60):
    return subprocess.run(
        [sys.executable, str(RESTORE_TOOL), *args],
        capture_output=True, text=True, timeout=timeout,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
    )


def test_restore_tool_removes_only_the_pair(tmp_path):
    main = tmp_path / "metrics.db"
    _make_sqlite(main)
    before = main.read_bytes()
    wal, shm = _make_pair(main)

    result = _run_restore(str(main), "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "remove" in result.stdout and str(wal) in result.stdout
    assert not wal.exists() and not shm.exists()
    assert main.exists() and main.read_bytes() == before, "the main file must be untouched"


def test_restore_tool_dry_run_changes_nothing(tmp_path):
    main = tmp_path / "metrics.db"
    _make_sqlite(main)
    before = main.read_bytes()
    wal, shm = _make_pair(main)

    result = _run_restore(str(main), "--dry-run", "--yes")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "dry run" in result.stdout
    assert "one raw read-only header check" in result.stdout
    assert "never touched by this tool" not in result.stdout
    assert wal.exists() and shm.exists()
    assert main.read_bytes() == before

    # The documented claim matches the one raw read: no SQLite open (which would
    # replay the pair), no write, no delete -- but not "never opened" either.
    tool_text = RESTORE_TOOL.read_text()
    deployment_text = (REPO_ROOT / "docs" / "DEPLOYMENT.md").read_text()
    for text in (tool_text, deployment_text):
        assert "one raw read-only header check" in text
        assert "never deletes or opens the main database file" not in text
        assert "It never opens or deletes the main file" not in text


def test_restore_tool_refuses_a_symlinked_pair(tmp_path):
    main = tmp_path / "metrics.db"
    _make_sqlite(main)
    target = tmp_path / "elsewhere.bin"
    target.write_bytes(b"not a pair")
    wal = Path(str(main) + "-wal")
    wal.symlink_to(target)
    shm = Path(str(main) + "-shm")
    shm.write_bytes(b"\x00" * 16)

    result = _run_restore(str(main), "--yes")

    assert result.returncode == 1
    assert "symbolic link" in result.stderr
    assert wal.is_symlink() and target.exists()
    assert shm.exists() and main.exists()


def test_restore_tool_refuses_while_the_database_is_open(tmp_path):
    main = tmp_path / "metrics.db"
    _make_sqlite(main)
    wal, shm = _make_pair(main)
    holder = sqlite3.connect(str(main))
    try:
        result = _run_restore(str(main), "--yes")
    finally:
        holder.close()

    assert result.returncode == 1
    assert "in use" in result.stderr
    assert wal.exists() and shm.exists() and main.exists()


def test_restore_tool_missing_pair_and_non_sqlite_are_reported(tmp_path):
    main = tmp_path / "metrics.db"
    _make_sqlite(main)
    clean = _run_restore(str(main), "--yes")
    assert clean.returncode == 0
    assert "already safe" in clean.stdout

    text = tmp_path / "not-a-database.db"
    text.write_text("hello")
    refused = _run_restore(str(text), "--yes")
    assert refused.returncode == 1
    assert "not a regular SQLite database" in refused.stderr
