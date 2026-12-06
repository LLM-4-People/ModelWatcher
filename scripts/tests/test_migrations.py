"""Database migration invariants.

A fresh database must reach the latest schema version, create the query
indexes the startup/chart paths depend on, and be idempotent on a second run.
Renaming migrations assert their postcondition before the version row is
written, so a skipped rename cannot be recorded as success.
"""
import sqlite3

import pytest

from backend import migrations


def test_fresh_db_reaches_latest_version(fresh_db):
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        assert version == migrations._LATEST_VERSION
    finally:
        conn.close()


def test_query_indexes_exist(fresh_db):
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        names = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='test_results'"
            )
        }
    finally:
        conn.close()
    assert "idx_results_model_type_ts" in names
    assert "idx_results_model_ts_asc" in names


def test_migrations_are_idempotent(fresh_db):
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        before = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        migrations.run_migrations(conn)
        after = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert before == after == len(migrations._MIGRATIONS)
    finally:
        conn.close()


def _test_result_index_names(path) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='test_results'"
            )
        }
    finally:
        conn.close()


def test_fresh_schema_omits_unused_indexes(fresh_db):
    """The schema must not recreate an index production deliberately drops.

    ``idx_results_model_ts`` cost 6.8 MiB on the live copy and no query chose
    it; keeping it in ``SCHEMA_SQL`` meant every fresh database (and every
    scale-test database) started with the cost back.
    """
    names = _test_result_index_names(fresh_db._db_path)
    assert "idx_results_model_ts" not in names
    assert "idx_results_provider_ts" not in names
    assert "idx_results_model_type_ts" in names
    assert "idx_results_model_ts_asc" in names


@pytest.mark.parametrize("recorded_through", [33, 34, 37])
def test_boot_drops_unused_indexes_whatever_the_ledger_records(tmp_path, recorded_through):
    """Absence is enforced every boot, not only by the one-shot drop migrations.

    A database that recorded the drop while the schema still recreated the
    index carries it forever (the live copy did). The ledger is truncated at
    each interesting version, the index is recreated, and the next ``db.init``
    must converge.
    """
    from backend import db

    path = tmp_path / f"ledger-{recorded_through}.db"
    db.init(path)
    try:
        with db._write_lock, db._write_transaction():
            db._write_conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_results_provider_ts "
                "ON test_results (provider, ts_epoch DESC)")
            db._write_conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_results_model_ts "
                "ON test_results (model_key, ts_epoch DESC)")
            db._write_conn.execute(
                "DELETE FROM schema_migrations WHERE version > ?", (recorded_through,))
    finally:
        db.close()

    db.init(path)
    try:
        names = _test_result_index_names(path)
        versions = {
            row[0] for row in db._write_conn.execute(
                "SELECT version FROM schema_migrations").fetchall()
        }
    finally:
        db.close()

    assert "idx_results_model_ts" not in names
    assert "idx_results_provider_ts" not in names
    assert migrations._LATEST_VERSION in versions


def test_unused_indexes_stay_absent_across_repeated_boots(tmp_path):
    """A re-entrant init re-asserts the end state, not just the first boot."""
    from backend import db

    path = tmp_path / "boot-twice.db"
    db.init(path)
    try:
        with db._write_lock, db._write_transaction():
            db._write_conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_results_model_ts "
                "ON test_results (model_key, ts_epoch DESC)")
    finally:
        db.close()

    for _ in range(2):
        db.init(path)
        try:
            assert "idx_results_model_ts" not in _test_result_index_names(path)
        finally:
            db.close()


def test_v27_preserves_a_legitimate_enabled_thinking_value(fresh_db):
    """The first v27 run nulled 'enabled' because the map had no identity entry.

    Simulate a pre-v27 database: the row exists with 'enabled' and neither the
    v27 version record nor its marker is present. Unknown non-empty values are
    preserved too; only empty/meaningless legacy values collapse to NULL.
    """
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        conn.execute(
            "INSERT INTO model_info (model_key, provider, model_id, thinking) "
            "VALUES ('P::enabled', 'P', 'enabled', 'enabled')"
        )
        conn.execute(
            "INSERT INTO model_info (model_key, provider, model_id, thinking) "
            "VALUES ('P::custom', 'P', 'custom', 'budget:2048')"
        )
        conn.execute(
            "INSERT INTO model_info (model_key, provider, model_id, thinking) "
            "VALUES ('P::empty', 'P', 'empty', '')"
        )
        conn.execute("DELETE FROM schema_migrations WHERE version = 27")
        conn.execute("DELETE FROM schema_migration_markers WHERE marker = 'thinking_normalize'")
        conn.commit()

        migrations.run_migrations(conn)
        values = dict(conn.execute(
            "SELECT model_key, thinking FROM model_info"
        ).fetchall())
    finally:
        conn.close()
    assert values["P::enabled"] == "enabled"
    assert values["P::custom"] == "budget:2048"
    assert values["P::empty"] is None


# ── Renames assert their postcondition before the version is recorded ──────


def _migrated_conn(tmp_path, name="legacy.db"):
    """A full-schema database with every migration applied."""
    from backend import db

    conn = sqlite3.connect(str(tmp_path / name))
    conn.executescript(db.SCHEMA_SQL)
    migrations.run_migrations(conn)
    return conn


def test_partial_itl_schema_fails_without_recording_v11(tmp_path):
    """A skipped rename used to be recorded as success.

    Every result INSERT names the six renamed columns, so recording v11 while
    any target is missing left ``test_results`` permanently unwritable while
    the app otherwise looked healthy.
    """
    conn = _migrated_conn(tmp_path)
    dropped = (
        "raw_max_itl_ms", "raw_median_itl_ms", "raw_avg_itl_ms", "raw_p99_itl_ms",
        "effective_itl_tail_ratio", "effective_itl_tail_ratio_estimated",
    )
    try:
        for col in dropped:
            conn.execute(f"ALTER TABLE test_results DROP COLUMN {col}")
        conn.execute("DELETE FROM schema_migrations WHERE version = 11")
        conn.commit()

        with pytest.raises(RuntimeError, match="ITL column rename"):
            migrations.run_migrations(conn)

        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        }
        assert 11 not in versions
        assert conn.in_transaction is False
    finally:
        conn.close()


def test_partial_model_info_schema_fails_without_recording_v13(tmp_path):
    conn = _migrated_conn(tmp_path, "model_info.db")
    try:
        conn.execute("ALTER TABLE model_info DROP COLUMN description")
        conn.execute("DELETE FROM schema_migrations WHERE version = 13")
        conn.commit()

        with pytest.raises(RuntimeError, match="model_info rename"):
            migrations.run_migrations(conn)

        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        }
        assert 13 not in versions
        assert conn.in_transaction is False
    finally:
        conn.close()


# ── v35 persists the degradation start ─────────────────────────────────────


def test_v35_adds_degraded_since_to_a_legacy_schema(tmp_path):
    conn = _migrated_conn(tmp_path, "degraded.db")
    try:
        conn.execute("ALTER TABLE model_state DROP COLUMN degraded_since")
        conn.execute("DELETE FROM schema_migrations WHERE version = 35")
        conn.commit()

        migrations.run_migrations(conn)

        assert "degraded_since" in migrations.table_columns(conn, "model_state")
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 35"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_v36_adds_write_seq_to_a_legacy_schema(tmp_path):
    """The ordering guard needs its column; a failed ALTER must fail the boot.

    ``upsert_model_state`` names the column unconditionally, so recording v36
    without it would leave every model_state write failing at runtime. The
    migration is probe-guarded (idempotent) and its absence fails loudly.
    """
    conn = _migrated_conn(tmp_path, "write_seq.db")
    try:
        conn.execute("ALTER TABLE model_state DROP COLUMN write_seq")
        conn.execute("DELETE FROM schema_migrations WHERE version = 36")
        conn.commit()

        migrations.run_migrations(conn)

        assert "write_seq" in migrations.table_columns(conn, "model_state")
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 36"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_v42_backfills_the_stored_decode_row_cap(tmp_path):
    """A pre-v42 chunk's promise starts at its own row count.

    Dropping the column and re-running the ledger must recreate it, fill every
    existing row, and record the version in the same transaction. The decoder
    may then raise the effective cap by the live one, never lower it.
    """
    conn = _migrated_conn(tmp_path, "decode_cap.db")
    try:
        conn.execute(
            "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
            "period_seconds, codec, encoding_version, row_count, min_ts, max_ts, "
            "min_id, max_id, max_success_ts, payload_len, payload_sha256, payload) "
            "VALUES ('test_result', 'P::legacy', 'benchmark', 0, 86400, 'zlib', 1, "
            "7, 0, 60, 1, 7, 60, 1, X'00', X'00')"
        )
        conn.execute("ALTER TABLE cold_chunks DROP COLUMN decode_row_cap")
        conn.execute("DELETE FROM schema_migrations WHERE version = 42")
        conn.commit()

        assert "decode_row_cap" not in migrations.table_columns(conn, "cold_chunks")
        migrations.run_migrations(conn)

        assert "decode_row_cap" in migrations.table_columns(conn, "cold_chunks")
        assert conn.execute(
            "SELECT decode_row_cap FROM cold_chunks WHERE model_key = 'P::legacy'"
        ).fetchone()[0] == 7
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 42"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_v42_refuses_an_incomplete_backfill(tmp_path):
    """The postcondition runs before the version row commits."""
    conn = _migrated_conn(tmp_path, "decode_cap_bad.db")
    try:
        conn.execute(
            "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
            "period_seconds, codec, encoding_version, row_count, min_ts, max_ts, "
            "min_id, max_id, max_success_ts, payload_len, payload_sha256, payload) "
            "VALUES ('test_result', 'P::legacy', 'benchmark', 0, 86400, 'zlib', 1, "
            "7, 0, 60, 1, 7, 60, 1, X'00', X'00')"
        )
        conn.execute("ALTER TABLE cold_chunks DROP COLUMN decode_row_cap")
        conn.execute("DELETE FROM schema_migrations WHERE version = 42")
        # Stand in for a partial backfill: the migration's UPDATE succeeds but
        # the row's promise is reverted before the postcondition reads it.
        conn.execute(
            "CREATE TRIGGER decode_cap_revert "
            "AFTER UPDATE OF decode_row_cap ON cold_chunks "
            "BEGIN UPDATE cold_chunks SET decode_row_cap = 0 "
            "WHERE kind = NEW.kind AND model_key = NEW.model_key "
            "AND test_type = NEW.test_type AND period_start = NEW.period_start; END"
        )
        conn.commit()

        with pytest.raises(RuntimeError, match="backfill is incomplete"):
            migrations.run_migrations(conn)

        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        }
        assert 42 not in versions
        assert conn.in_transaction is False
    finally:
        conn.close()


def test_v42_refuses_a_chunk_above_the_absolute_ceiling(tmp_path):
    """A legacy chunk above the ceiling cannot be backfilled to an unreadable cap.

    ``row_count = 1_000_001`` would record ``decode_row_cap = 1_000_001``,
    which every reader refuses as corruption. The migration refuses before the
    UPDATE and records nothing, so the operator can export/rebuild or restore
    the pre-upgrade database and retry.
    """
    from backend.state import MAX_DECODE_ROWS

    conn = _migrated_conn(tmp_path, "decode_cap_ceiling.db")
    try:
        conn.execute(
            "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
            "period_seconds, codec, encoding_version, row_count, min_ts, max_ts, "
            "min_id, max_id, max_success_ts, payload_len, payload_sha256, payload) "
            "VALUES ('test_result', 'P::legacy', 'benchmark', 0, 86400, 'zlib', 1, "
            "?, 0, 60, 1, 7, 60, 1, X'00', X'00')",
            (MAX_DECODE_ROWS + 1,),
        )
        conn.execute("ALTER TABLE cold_chunks DROP COLUMN decode_row_cap")
        conn.execute("DELETE FROM schema_migrations WHERE version = 42")
        conn.commit()

        with pytest.raises(RuntimeError) as excinfo:
            migrations.run_migrations(conn)

        message = str(excinfo.value)
        assert str(MAX_DECODE_ROWS + 1) in message, message
        assert f"{MAX_DECODE_ROWS}-row absolute decode ceiling" in message, message
        assert "restore the pre-upgrade database" in message, message
        assert "decode_row_cap" not in migrations.table_columns(conn, "cold_chunks")
        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        }
        assert 42 not in versions
        assert conn.in_transaction is False
    finally:
        conn.close()


def test_v42_backfills_a_chunk_exactly_at_the_absolute_ceiling(tmp_path):
    """The ceiling itself is legal: ``decode_row_cap`` may equal it."""
    from backend.state import MAX_DECODE_ROWS

    conn = _migrated_conn(tmp_path, "decode_cap_exact.db")
    try:
        conn.execute(
            "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
            "period_seconds, codec, encoding_version, row_count, min_ts, max_ts, "
            "min_id, max_id, max_success_ts, payload_len, payload_sha256, payload) "
            "VALUES ('test_result', 'P::legacy', 'benchmark', 0, 86400, 'zlib', 1, "
            "?, 0, 60, 1, 7, 60, 1, X'00', X'00')",
            (MAX_DECODE_ROWS,),
        )
        conn.execute("ALTER TABLE cold_chunks DROP COLUMN decode_row_cap")
        conn.execute("DELETE FROM schema_migrations WHERE version = 42")
        conn.commit()

        migrations.run_migrations(conn)

        assert conn.execute(
            "SELECT decode_row_cap FROM cold_chunks WHERE model_key = 'P::legacy'"
        ).fetchone()[0] == MAX_DECODE_ROWS
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 42"
        ).fetchone()[0] == 1
    finally:
        conn.close()


# ── v43: the cold payload encoding marker ─────────────────────────────────


def test_v43_cold_encoding_marker_is_recorded_once(fresh_db):
    """A marker-only migration: no DDL, one ledger row, idempotent on re-run."""
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        row = conn.execute(
            "SELECT name FROM schema_migrations WHERE version = 43").fetchone()
        assert row == ("cold_encoding_v2",)
        before = conn.execute(
            "SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        migrations.run_migrations(conn)
        after = conn.execute(
            "SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert before == after == len(migrations._MIGRATIONS)
        assert after == migrations._LATEST_VERSION
    finally:
        conn.close()


def test_v44_cold_retry_bounds_adds_the_three_columns(fresh_db):
    """Schema v44 records retry extents and marks new chunks bounds_version 1."""
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        row = conn.execute(
            "SELECT name FROM schema_migrations WHERE version = 44").fetchone()
        assert row == ("cold_retry_bounds",)
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(cold_chunks)")
        }
        assert {"min_retry_ts", "max_retry_ts",
                "bounds_version"} <= columns
        migrations.run_migrations(conn)
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == len(
                migrations._MIGRATIONS)
    finally:
        conn.close()


def test_v44_adds_the_columns_without_backfilling_a_legacy_chunk(tmp_path):
    """The migration is additive: an existing v43 chunk stays at version 0."""
    conn = _migrated_conn(tmp_path, "retry_bounds.db")
    try:
        conn.execute(
            "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
            "period_seconds, codec, encoding_version, row_count, min_ts, max_ts, "
            "min_retry_ts, max_retry_ts, bounds_version, min_id, max_id, "
            "max_success_ts, payload_len, payload_sha256, payload) "
            "VALUES ('test_result', 'P::legacy', 'benchmark', 0, 86400, 'zlib', "
            "2, 2, 0, 60, NULL, NULL, 0, 1, 2, 60, 1, X'00', X'00')"
        )
        for column in ("bounds_version", "max_retry_ts", "min_retry_ts"):
            conn.execute(f"ALTER TABLE cold_chunks DROP COLUMN {column}")
        conn.execute("DELETE FROM schema_migrations WHERE version = 44")
        conn.commit()

        assert "bounds_version" not in migrations.table_columns(
            conn, "cold_chunks")
        migrations.run_migrations(conn)

        assert {"min_retry_ts", "max_retry_ts",
                "bounds_version"} <= migrations.table_columns(
                    conn, "cold_chunks")
        row = conn.execute(
            "SELECT bounds_version, min_retry_ts, max_retry_ts "
            "FROM cold_chunks WHERE model_key = 'P::legacy'").fetchone()
        assert row == (0, None, None), (
            "the migration backfilled a legacy chunk instead of leaving it "
            "to the first rewrite")
        assert conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 44"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_a_recorded_v44_without_its_columns_refuses_boot(tmp_path):
    """A partial restore that keeps the ledger row cannot fold silently."""
    from backend import db

    path = tmp_path / "partial-v44.db"
    db.init(path)
    db.close()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("ALTER TABLE cold_chunks DROP COLUMN min_retry_ts")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(RuntimeError) as excinfo:
        db.init(path)
    assert "cold_chunks is missing required column(s) after migrations" in str(
        excinfo.value)
    assert "min_retry_ts" in str(excinfo.value)


def test_a_pre_v44_boot_audits_bounds_without_the_retry_columns(tmp_path):
    """The boot audit runs before migrations; it must not select absent columns."""
    from backend import db

    path = tmp_path / "pre-v44-audit.db"
    db.init(path)
    db.close()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "INSERT INTO cold_chunks (kind, model_key, test_type, period_start, "
            "period_seconds, codec, encoding_version, row_count, min_ts, max_ts, "
            "min_id, max_id, max_success_ts, payload_len, payload_sha256, payload) "
            "VALUES ('test_result', 'P::legacy', 'benchmark', 0, 86400, 'zlib', "
            "2, 1, -5, -5, 1, 1, NULL, 1, X'00', X'00')"
        )
        for column in ("bounds_version", "max_retry_ts", "min_retry_ts"):
            conn.execute(f"ALTER TABLE cold_chunks DROP COLUMN {column}")
        conn.execute("DELETE FROM schema_migrations WHERE version = 44")
        conn.commit()
    finally:
        conn.close()

    db.init(path)
    try:
        assert {"min_retry_ts", "max_retry_ts",
                "bounds_version"} <= migrations.table_columns(
                    db._write_conn, "cold_chunks")
        assert db._write_conn.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = 44"
        ).fetchone()[0] == 1
    finally:
        db.close()


def test_a_previous_build_refuses_the_current_ledger(fresh_db, monkeypatch):
    """An image without the newest migration must fail the boot, not serve 500s.

    Simulate the previous build by pinning its ceiling one below the current
    ledger: the same ``refuse_future_schema()`` rule that every boot asks must
    name the current ledger and stop before any DML.
    """
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        latest = migrations._LATEST_VERSION
        monkeypatch.setattr(migrations, "_LATEST_VERSION", latest - 1)
        with pytest.raises(RuntimeError) as excinfo:
            migrations.refuse_future_schema(conn)
        message = str(excinfo.value)
        assert (f"database schema v{latest} is newer than this build supports "
                f"(v{latest - 1})") in message
        assert "newer release" in message
    finally:
        conn.close()


def test_db_init_upgrades_a_v35_database_to_write_seq(tmp_path):
    """The deployment is at v35; db.init must add the column before serving."""
    from backend import db

    path = tmp_path / "v35.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(db.SCHEMA_SQL)
        migrations.run_migrations(conn)
        conn.execute("ALTER TABLE model_state DROP COLUMN write_seq")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 36")
        conn.commit()
    finally:
        conn.close()

    db.init(path)
    try:
        assert "write_seq" in migrations.table_columns(db._write_conn, "model_state")
        versions = {
            row[0] for row in db._write_conn.execute(
                "SELECT version FROM schema_migrations").fetchall()
        }
    finally:
        db.close()
    assert {36, 37} <= versions


def test_v30_recompute_tolerates_a_pre_v35_schema(tmp_path):
    """v30 runs before v35 on a legacy database and calls _recompute_model_state.

    Referencing ``degraded_since`` there without a column probe would make the
    upgrade fail before v35 could add it.
    """
    from backend.config import reload_config

    reload_config()
    conn = _migrated_conn(tmp_path, "pre_v30.db")
    try:
        # Rewind to a pre-v30 database (v29 recorded, no degraded_since).
        conn.execute("ALTER TABLE model_state DROP COLUMN degraded_since")
        conn.execute("DELETE FROM schema_migrations WHERE version >= 30")
        conn.execute(
            "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
            "available, success, test_type) VALUES "
            "('P::archived', 'P', 1000.0, '2026-01-01T00:00:00Z', 1, 1, 'benchmark')"
        )
        conn.execute(
            "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
            "available, success, test_type) VALUES "
            "('P::archived', 'P', 2000.0, '2026-01-01T00:00:01Z', 0, 0, 'benchmark')"
        )
        conn.execute(
            "INSERT INTO model_state (model_key, status, archived, total_tests, total_success) "
            "VALUES ('P::archived', 'error', 1, 2, 1)"
        )
        conn.commit()

        migrations.run_migrations(conn)

        versions = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        assert migrations._LATEST_VERSION in versions
        assert "degraded_since" in migrations.table_columns(conn, "model_state")
        # v30 pruned the trailing failure and recomputed status from what remains.
        assert conn.execute(
            "SELECT COUNT(*) FROM test_results WHERE model_key = 'P::archived'"
        ).fetchone()[0] == 1
    finally:
        conn.close()
