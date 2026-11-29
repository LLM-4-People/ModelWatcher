"""Database migration invariants.

A fresh database must reach the latest schema version, create the query
indexes the startup/chart paths depend on, and be idempotent on a second run.
"""
import sqlite3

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
