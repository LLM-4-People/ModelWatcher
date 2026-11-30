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


def test_recorded_drop_migration_is_reasserted(fresh_db):
    """A schema change that recreates a dropped index must be repaired.

    Regression: v33 dropped idx_results_provider_ts while the schema still
    created it, so the next boot recreated the index even though v33 was
    already recorded. A later migration must re-assert the end state for those
    databases.
    """
    conn = sqlite3.connect(fresh_db._db_path)
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_results_provider_ts "
                     "ON test_results (provider, ts_epoch DESC)")
        conn.execute("DELETE FROM schema_migrations WHERE version = 34")
        conn.commit()
        migrations.run_migrations(conn)
        names = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='test_results'"
            )
        }
        versions = {
            row[0] for row in conn.execute("SELECT version FROM schema_migrations")
        }
    finally:
        conn.close()
    assert "idx_results_provider_ts" not in names
    assert 34 in versions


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
    conn.executescript(db._SCHEMA_SQL)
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
