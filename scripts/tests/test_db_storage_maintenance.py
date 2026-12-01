"""Storage-layout convergence and bounded post-purge maintenance.

These tests pin the behaviour the production audit asked for:

* a fresh database starts in ``auto_vacuum=INCREMENTAL``;
* an existing database converts exactly once and a later boot does not rewrite
  the file;
* a purge that frees pages is reclaimed in bounded ``incremental_vacuum``
  passes, only when the configured freelist percentage is crossed, and a
  setting of ``0`` disables reclamation;
* a busy writer logs once and the next cycle retries;
* a large purge refreshes ``sqlite_stat1`` so the planner estimate moves back
  toward the actual row count.

Every database is synthetic and lives under the test's temporary directory.
"""
import hashlib
import logging
import re
import sqlite3
import threading
import time

import pytest

import backend.db as db
import backend.state as st
import backend.storage as storage
from backend.config import reload_config


@pytest.fixture(scope="session", autouse=True)
def _loaded_config():
    """``maintain_storage`` reads the configured freelist percentage."""
    reload_config()


def _hash(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _total_size(path):
    """Database plus WAL: the footprint a purge can reclaim before a checkpoint."""
    total = path.stat().st_size
    wal = path.with_name(path.name + "-wal")
    if wal.exists():
        total += wal.stat().st_size
    return total


def _pragmas(conn):
    return {
        name: conn.execute(f"PRAGMA {name}").fetchone()[0]
        for name in ("page_size", "page_count", "freelist_count", "auto_vacuum")
    }


def _counts(conn):
    return {
        table: conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        for table in ("test_results", "audit_results", "probe_results", "model_state")
    }


def _make_bloat(conn, rows, checkpoint=True):
    conn.execute("CREATE TABLE bloat(payload BLOB)")
    conn.executemany(
        "INSERT INTO bloat(payload) VALUES (zeroblob(16000))",
        [() for _ in range(rows)],
    )
    conn.commit()
    conn.execute("DELETE FROM bloat")
    conn.commit()
    if checkpoint:
        # Move the inserted/deleted pages into the main file so a size
        # comparison measures the database, not an unchecked WAL.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    db.close()
    path = tmp_path / "metrics.db"
    db.init(path)
    storage._maintenance_error = None
    storage._checkpoint_pending = False
    yield path
    db.close()
    storage._maintenance_error = None
    storage._checkpoint_pending = False


def test_fresh_database_starts_in_incremental_auto_vacuum(tmp_path, caplog):
    db.close()
    path = tmp_path / "new.db"
    try:
        with caplog.at_level(logging.INFO, logger="modelwatcher"):
            db.init(path)
        assert db._write_conn.execute("PRAGMA auto_vacuum").fetchone()[0] == storage.AUTO_VACUUM_MODE
        logs = [r.getMessage() for r in caplog.records if "auto_vacuum" in r.getMessage()]
        assert any("new database" in line for line in logs), logs
    finally:
        db.close()


def test_existing_database_converts_once_and_stays(tmp_path, caplog):
    """First boot VACUUMs once (layout); the next boot leaves the file byte-identical."""
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA page_size = 16384")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA auto_vacuum = 0")
        conn.execute("CREATE TABLE marker(x INTEGER NOT NULL)")
        conn.execute("INSERT INTO marker VALUES (1)")
        conn.commit()
    finally:
        conn.close()

    db.close()
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        db.init(path)
    db.close()
    first_hash = _hash(path)
    first_logs = [r.getMessage() for r in caplog.records if "VACUUMed" in r.getMessage()]
    assert len(first_logs) == 1, first_logs
    assert "layout change" in first_logs[0]
    assert "auto_vacuum 0 -> 2" in first_logs[0]

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        db.init(path)
    db.close()
    second_hash = _hash(path)
    second_logs = [r.getMessage() for r in caplog.records if "VACUUMed" in r.getMessage()]
    assert not second_logs, second_logs
    assert first_hash == second_hash
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == storage.AUTO_VACUUM_MODE
        assert conn.execute("SELECT COUNT(*) FROM marker").fetchone()[0] == 1
    finally:
        conn.close()


def _make_layout_db(path, page_size, auto_vacuum, rows=2000):
    """A committed database with the requested header layout and a WAL pair."""
    conn = sqlite3.connect(str(path))
    try:
        # Both pragmas must be set before the first table exists; a WAL file
        # ignores them, so the journal switch comes last.
        conn.execute(f"PRAGMA page_size = {page_size}")
        conn.execute(f"PRAGMA auto_vacuum = {auto_vacuum}")
        conn.execute("CREATE TABLE marker(x INTEGER NOT NULL)")
        conn.executemany(
            "INSERT INTO marker VALUES (?)", [(i,) for i in range(rows)])
        conn.commit()
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    probe = sqlite3.connect(str(path))
    try:
        assert (
            probe.execute("PRAGMA page_size").fetchone()[0],
            probe.execute("PRAGMA auto_vacuum").fetchone()[0],
        ) == (page_size, auto_vacuum), "the fixture did not build the requested layout"
    finally:
        probe.close()
    return path


@pytest.mark.parametrize(
    ("page_size", "auto_vacuum", "expected_vacuums"),
    [
        (4096, 0, 1),
        (storage.PAGE_SIZE, storage.AUTO_VACUUM_MODE, 0),
        (storage.PAGE_SIZE, 0, 1),
        (4096, storage.AUTO_VACUUM_MODE, 1),
    ],
)
def test_layout_converges_with_exactly_one_vacuum(
    tmp_path, page_size, auto_vacuum, expected_vacuums
):
    """A file wrong in both settings must be rewritten once, not twice.

    ``db.init`` used to call a page-size owner and an ``auto_vacuum`` owner in
    sequence, so a legacy file wrong in both paid two full VACUUMs (measured
    2.17-3.52 s vs ~1.1-1.6 s for one pass on 328-820 MB). One owner reads both
    settings and rewrites the file at most once; an already-converged file is
    not touched at all.
    """
    path = _make_layout_db(tmp_path / "layout.db", page_size, auto_vacuum)
    conn = sqlite3.connect(str(path))
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        assert storage.converge_layout(conn) == (
            storage.PAGE_SIZE, storage.AUTO_VACUUM_MODE)
        vacuums = [s for s in trace if s.strip().upper() == "VACUUM"]
        assert len(vacuums) == expected_vacuums, trace
        assert conn.execute("PRAGMA page_size").fetchone()[0] == storage.PAGE_SIZE
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == storage.AUTO_VACUUM_MODE
        # WAL restoration belongs to the caller's pragma path; a conversion
        # switched to the rollback journal for its one pass, while an already
        # converged file was never touched.
        expected_journal = "delete" if expected_vacuums else "wal"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == expected_journal
        assert conn.execute("SELECT COUNT(*) FROM marker").fetchone()[0] == 2000

        trace.clear()
        assert storage.converge_layout(conn) == (
            storage.PAGE_SIZE, storage.AUTO_VACUUM_MODE)
        assert not [s for s in trace if s.strip().upper() == "VACUUM"], \
            "a converged file must not be VACUUMed again"
    finally:
        conn.set_trace_callback(None)
        conn.close()


class _VacuumFails:
    """A connection proxy whose VACUUM dies like a kill before it commits."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if sql.strip().upper() == "VACUUM":
            raise sqlite3.OperationalError("interrupted")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_layout_conversion_commits_only_at_the_single_vacuum(tmp_path):
    """Nothing changes until the one VACUUM: a crash before it loses no state."""
    path = _make_layout_db(tmp_path / "crash.db", 4096, 0)
    conn = sqlite3.connect(str(path))
    try:
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            storage.converge_layout(_VacuumFails(conn))
    finally:
        conn.close()

    # The pre-VACUUM pragmas are not a partial conversion: the file still has
    # its old layout and every committed row, and the next boot converges.
    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute("PRAGMA page_size").fetchone()[0] == 4096
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM marker").fetchone()[0] == 2000
        assert storage.converge_layout(conn) == (
            storage.PAGE_SIZE, storage.AUTO_VACUUM_MODE)
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM marker").fetchone()[0] == 2000
    finally:
        conn.close()


def test_zero_disables_reclamation(fresh_db, monkeypatch, caplog):
    conn = db._write_conn
    _make_bloat(conn, 500)
    before = _pragmas(conn)
    size_before = fresh_db.stat().st_size
    monkeypatch.setattr(st.c, "vacuum_freelist_pct", 0)
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        result = db.maintain_storage()
    assert result == {"analyzed": [], "reclaimed_pages": 0}
    assert _pragmas(conn) == before
    assert fresh_db.stat().st_size == size_before
    assert not [r for r in caplog.records if "Storage maintenance" in r.getMessage()]


def test_low_trigger_reclaims_in_bounded_passes(fresh_db, monkeypatch):
    conn = db._write_conn
    _make_bloat(conn, 2000)
    before = _pragmas(conn)
    counts = _counts(conn)
    size_before = fresh_db.stat().st_size
    monkeypatch.setattr(st.c, "vacuum_freelist_pct", 20)

    result = db.maintain_storage()
    assert result is not None
    limit = min(before["freelist_count"], max(1, before["page_count"] * 20 // 100))
    # The cap is binding in this fixture (freelist >> 20% of the file), so a
    # pass that reclaims every free page or a fixed 100 pages cannot pass.
    assert limit > 0, before
    assert before["freelist_count"] > limit, before
    assert result["reclaimed_pages"] == limit, (result, limit)
    after = _pragmas(conn)
    assert after["page_count"] < before["page_count"]
    assert after["freelist_count"] < before["freelist_count"]
    assert fresh_db.stat().st_size < size_before
    assert _counts(conn) == counts
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    # Repeated cleanup cycles drain the rest without ever exceeding the bound.
    for _ in range(20):
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        if free * 100 < 20 * pages:
            break
        step = db.maintain_storage()
        assert step is not None
        assert step["reclaimed_pages"] <= max(1, pages * 20 // 100)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert _counts(conn) == counts


def test_the_pct_trigger_is_a_percentage_of_the_file_not_a_page_count(
    fresh_db, monkeypatch,
):
    """40 free pages of a 68-page file is 58%, so pct=50 reclaims.

    A small file is the trap: comparing free *pages* with the configured
    percentage (40 < 50) skipped reclamation forever, while the documented
    share of the file (58%) had long crossed the trigger. The fixture keeps
    free pages below the percentage while their share stays above it.
    """
    conn = db._write_conn
    _make_bloat(conn, 40)
    before = _pragmas(conn)
    assert before["page_count"] < 100, before
    assert before["freelist_count"] < 50, before
    assert before["freelist_count"] * 100 // before["page_count"] >= 50, before
    monkeypatch.setattr(st.c, "vacuum_freelist_pct", 50)

    result = db.maintain_storage()
    assert result is not None
    assert result["reclaimed_pages"] > 0, result
    assert result["freelist"] < before["freelist_count"], result
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_busy_writer_logs_once_and_next_cycle_retries(fresh_db, monkeypatch, caplog):
    conn = db._write_conn
    _make_bloat(conn, 1000)
    monkeypatch.setattr(st.c, "vacuum_freelist_pct", 20)
    monkeypatch.setattr(storage, "LOCK_TIMEOUT_SECS", 0.02)
    storage._maintenance_error = None

    ready = threading.Event()

    def hold():
        with db._write_lock:
            ready.set()
            time.sleep(0.15)

    holder = threading.Thread(target=hold)
    holder.start()
    ready.wait()
    try:
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            assert db.maintain_storage() is None
            assert db.maintain_storage() is None
        busy = [r for r in caplog.records if "write lock busy" in r.getMessage()]
        assert len(busy) == 1, [r.getMessage() for r in busy]
    finally:
        holder.join()

    result = db.maintain_storage()
    assert result is not None
    assert result["reclaimed_pages"] > 0
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_deferred_checkpoint_retries_without_a_new_vacuum(fresh_db, monkeypatch):
    """A reader can defer the file truncation; the next cycle still applies it."""
    conn = db._write_conn
    # Open the reader before the purge: its WAL snapshot marker is then older
    # than every incremental-vacuum frame, so the passive checkpoint cannot
    # advance the header and the file truncation must be deferred.
    reader = sqlite3.connect(fresh_db)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    try:
        _make_bloat(conn, 1000, checkpoint=False)
        monkeypatch.setattr(st.c, "vacuum_freelist_pct", 100)
        first = db.maintain_storage()
        assert first is not None
        # The logical file shrank, but the reader's snapshot holds the WAL.
        assert storage._checkpoint_pending is True
        size_deferred = _total_size(fresh_db)
    finally:
        reader.execute("COMMIT")
        reader.close()

    # Freelist is already drained; this pass exists only to finish the
    # checkpoint the previous pass deferred.
    second = db.maintain_storage()
    assert second is not None
    assert storage._checkpoint_pending is False
    assert _total_size(fresh_db) < size_deferred / 2
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_large_purge_refreshes_planner_estimate(fresh_db, monkeypatch):
    conn = db._write_conn
    before_actual = 10000
    conn.executemany(
        "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
        "available, success) VALUES ('m', 'p', ?, 't', 1, 1)",
        [(float(i),) for i in range(before_actual)],
    )
    conn.commit()
    conn.execute('ANALYZE "test_results"')
    conn.commit()
    assert storage._planner_stat_estimate(conn, "test_results") == before_actual

    conn.execute("DELETE FROM test_results WHERE ts_epoch >= 500")
    conn.commit()
    actual = conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0]
    assert actual == 500
    monkeypatch.setattr(st.c, "vacuum_freelist_pct", 0)
    result = db.maintain_storage({"test_results": before_actual - actual})
    assert result is not None
    estimate = storage._planner_stat_estimate(conn, "test_results")
    assert abs(estimate - actual) <= max(1, actual // 100), (estimate, actual)
    assert "test_results" in result["analyzed"]


def test_boot_refreshes_a_planner_estimate_after_a_massive_purge(tmp_path):
    """The boot end state, not which internal call performs the ANALYZE.

    10,000 rows, ANALYZE, then purge 95%: the next boot must leave
    ``sqlite_stat1`` within 1% of the 500 surviving rows. A boot that trusts
    the previous database's statistics leaves the planner estimating 10,000
    and choosing plans for a table twenty times larger than it is.
    """
    path = tmp_path / "boot-stats.db"
    db.close()
    db.init(path)
    try:
        conn = db._write_conn
        conn.executemany(
            "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
            "available, success) VALUES ('m', 'p', ?, 't', 1, 1)",
            [(float(i),) for i in range(10_000)],
        )
        conn.commit()
        conn.execute('ANALYZE "test_results"')
        conn.commit()
        assert storage._planner_stat_estimate(conn, "test_results") == 10_000
        conn.execute("DELETE FROM test_results WHERE ts_epoch >= 500")
        conn.commit()
        db.close()

        db.init(path)
        conn = db._write_conn
        actual = conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0]
        estimate = storage._planner_stat_estimate(conn, "test_results")
    finally:
        db.close()

    assert actual == 500
    assert estimate is not None
    assert abs(estimate - actual) <= max(1, actual // 100), (estimate, actual)


def test_deferred_checkpoint_reports_the_truncate_triple(fresh_db, monkeypatch, caplog):
    """A busy WAL reset must say busy/log/checkpointed, not just "busy"."""
    conn = db._write_conn
    reader = sqlite3.connect(str(fresh_db), isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    try:
        # Pin the reader's mark before these frames exist, then leave the WAL
        # non-empty so the TRUNCATE cannot reset it.
        _make_bloat(conn, 1000, checkpoint=False)
        monkeypatch.setattr(st.c, "vacuum_freelist_pct", 100)
        storage._maintenance_error = None
        storage._checkpoint_pending = False
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            db.maintain_storage()
        lines = [
            r.getMessage() for r in caplog.records
            if "WAL checkpoint busy" in r.getMessage()
        ]
        assert len(lines) == 1, lines
        match = re.search(r"busy=(\d+), log=(\d+), checkpointed=(\d+)", lines[0])
        assert match, lines[0]
        busy, log_frames, checkpointed = (int(g) for g in match.groups())
        assert busy != 0, lines[0]
        assert checkpointed < log_frames, lines[0]
        assert "file truncation deferred to the next cleanup" in lines[0]
        assert storage._checkpoint_pending is True
    finally:
        reader.execute("COMMIT")
        reader.close()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        second = db.maintain_storage()
    assert second is not None
    assert storage._checkpoint_pending is False
    wal = fresh_db.with_name(fresh_db.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0, "the released WAL must truncate"
    assert not [
        r for r in caplog.records if "WAL checkpoint busy" in r.getMessage()
    ], "a completed checkpoint must not log again"


def test_missing_stats_table_is_skipped_with_one_warning(fresh_db, caplog):
    """A table absent from a partial restore must not raise at boot."""
    conn = db._write_conn
    conn.execute("DROP TABLE audit_results")
    conn.executemany(
        "INSERT INTO probe_results (model_key, provider, ts_epoch, success) "
        "VALUES ('P::m', 'P', ?, 1)",
        [(float(i),) for i in range(5)],
    )
    conn.commit()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        refreshed = storage.converge_planner_stats(conn)
    assert refreshed == ["probe_results"], refreshed
    warnings = [
        r for r in caplog.records
        if "audit_results" in r.getMessage() and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "does not exist" in warnings[0].getMessage()
    assert not any(r.exc_info for r in warnings), "an expected absence has no traceback"
