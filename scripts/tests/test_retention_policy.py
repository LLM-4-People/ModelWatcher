"""Deletion is opt-in: a registry omission and an archive preserve measurements.

Two automatic paths used to delete history even with the retention windows set
to ``null``:

* ``db.delete_removed_entries()`` hard-deleted ``test_results``,
  ``cold_chunks``, ``audit_results``, ``probe_results``, ``model_info``, and
  ``model_state`` for every model absent from the current registry. It runs on
  every config load and every hourly cleanup, so a typo in ``models.yaml``
  permanently destroyed that model's archive.
* ``db.prune_trailing_failures_and_set_archived()`` deleted every row after a
  model's last success when the model was archived, raw and cold alike, so the
  final failures that documented why the model went offline disappeared.

Both are now explicit opt-ins: ``metrics.purge_removed_models`` (default
``false``) keeps every per-model row and prunes only the provider metadata
cache, and ``auto_archive.prune_failures`` (default ``false``) archives without
deleting. Setting either to ``true`` restores the previous behaviour exactly.
"""
import asyncio
import copy
import sqlite3
import time

import _cold_helpers as h
import _config_helpers  # noqa: F401 - registers the temp config environment
import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

from backend import config, config_validation, db, db_probe
from backend import state as st

KEY = "Retention::kept"
DAY = 86_400.0

PER_MODEL_TABLES = (
    "model_state",
    "test_results",
    "cold_chunks",
    "audit_results",
    "probe_results",
    "model_info",
)


def _record(ts, *, test_type="benchmark", available=True, success=None, **extra):
    row = {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": available if success is None else success,
        "degraded": False,
        "ttft_ms": 100.0,
        "tps": 50.0,
        "consistency_score": 80.0,
        "speed_score": 70.0,
        "request_id": f"r{ts}",
    }
    row.update(extra)
    return row


def _old_start(days_ago: float) -> float:
    return float(int((time.time() - days_ago * DAY) // DAY) * DAY)


def _table_counts() -> dict[str, int]:
    with db._ReadConn() as conn:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in PER_MODEL_TABLES
        }


def _seed_model(key: str, now: float) -> None:
    """One row in every per-model table, including a folded cold chunk."""
    db.insert_result(key, _record(now - 60))
    db.upsert_model_state(key, {
        "status": "online",
        "uptime_pct": 100.0,
        "total_tests": 1,
        "total_success": 1,
        "first_ts_epoch": now - 60,
    })
    db.update_model_info(key, {
        "provider": "Retention",
        "model_id": key.split("::", 1)[1],
        "display_name": "Kept",
    })
    db_probe.insert_audit_result(key, {"ts_epoch": now - 60, "suites": []})
    db_probe.insert_probe_result(key, {"ts_epoch": now - 60})
    db.upsert_provider("Retention", api_url="https://retention.invalid/v1")
    db.commit()


def _fold_fixture(monkeypatch, key: str) -> dict:
    """Seed one old period and fold it through the production path."""
    h.configure(monkeypatch, window=30 * DAY)
    start = _old_start(120)
    h.seed({key: [
        h.record(start + 60),
        h.record(start + 120, test_type="health", ttft_ms=200.0),
    ]})
    result = h.fold()
    assert result["chunks"] == 2, result
    return {"periods": [start], "chunks": 2}


# ── 1. A registry omission is not a measurement deletion ────────────────────


def test_purge_disabled_keeps_every_per_model_table(fresh_db, monkeypatch):
    monkeypatch.setattr(st.c, "purge_removed_models", False, raising=False)
    now = time.time()
    _seed_model(KEY, now)
    _fold_fixture(monkeypatch, KEY)
    before = _table_counts()
    assert all(before.values()), before

    outcome = db.delete_removed_entries(set(), set())

    assert _table_counts() == before, "an unregistered model's rows were deleted"
    assert outcome == {"models": 0, "results": 0, "providers": 1, "model_info": 0}


def test_purge_disabled_still_prunes_provider_cache(fresh_db, monkeypatch):
    monkeypatch.setattr(st.c, "purge_removed_models", False, raising=False)
    _seed_model(KEY, time.time())
    assert db.get_provider("Retention") is not None

    outcome = db.delete_removed_entries(set(), set())

    assert db.get_provider("Retention") is None
    assert outcome["providers"] == 1


def test_purge_enabled_deletes_as_before(fresh_db, monkeypatch):
    monkeypatch.setattr(st.c, "purge_removed_models", True, raising=False)
    now = time.time()
    _seed_model(KEY, now)
    _fold_fixture(monkeypatch, KEY)
    before = _table_counts()

    outcome = db.delete_removed_entries(set(), set())

    after = _table_counts()
    assert all(after[table] == 0 for table in PER_MODEL_TABLES), (before, after)
    assert outcome["models"] == 1
    assert outcome["results"] == before["test_results"] + before["cold_chunks"]
    assert outcome["model_info"] == 1
    assert outcome["providers"] == 1


def test_re_added_model_restores_history_through_the_loaders(fresh_db, monkeypatch):
    """Keeping the rows is only useful if the startup loaders still find them."""
    monkeypatch.setattr(st.c, "purge_removed_models", False, raising=False)
    now = float(int(time.time() // 60) * 60)
    rows = [_record(now - 120, tps=41.0), _record(now - 60, tps=42.0)]
    for row in rows:
        db.insert_result(KEY, row)
    db.upsert_model_state(KEY, {"status": "online", "total_tests": 2,
                                "total_success": 2, "first_ts_epoch": now - 120})
    db.update_model_info(KEY, {"provider": "Retention", "model_id": "kept",
                               "display_name": "Kept"})
    db.commit()

    db.delete_removed_entries(set(), {"Retention"})

    last = db.load_all_last_benchmark_results()[KEY]
    assert last["ts_epoch"] == now - 60
    assert last["tps"] == 42.0
    history = db.load_all_recent_history()[KEY]
    assert [row["ts_epoch"] for row in history] == [now - 120, now - 60]
    assert db.load_all_model_info()[KEY]["display_name"] == "Kept"
    assert [row["ts_epoch"] for row in db.get_model_history(KEY, 10)] == [
        now - 60, now - 120,
    ]


# ── 2. Archiving is not a measurement deletion ───────────────────────────────


def _seed_trailing_failures(monkeypatch, key: str) -> dict:
    """Last success in an old folded period, then failures raw and cold."""
    h.configure(monkeypatch, window=30 * DAY)
    start = _old_start(120)
    h.seed({key: [
        h.record(start + 60, tps=55.0),
        h.record(start + 120, available=False, success=False),
        h.record(start + 180, available=False, success=False),
    ]})
    h.fold()
    db.insert_result(key, _record(time.time() - 7200, available=False, success=False))
    db.insert_result(key, _record(time.time() - 3600, available=False, success=False))
    db.upsert_model_state(key, {"status": "online", "total_tests": 1,
                                "total_success": 1, "first_ts_epoch": start + 60})
    db.commit()
    return {"start": start, "chunks": h.chunk_count(), "raw": h.raw_count(key)}


def _history_rows(key: str) -> list[dict]:
    return db.get_model_history(key, 100)


def test_prune_disabled_keeps_trailing_failures_raw_and_cold(fresh_db, monkeypatch):
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", False, raising=False)
    seeded = _seed_trailing_failures(monkeypatch, KEY)
    before = _history_rows(KEY)

    archived = asyncio.run(db.archive_models({KEY}, "manual"))

    assert archived == {KEY}
    assert db.load_all_archived() == {KEY: "manual"}
    assert h.chunk_count() == seeded["chunks"]
    assert h.raw_count(KEY) == seeded["raw"]
    assert _history_rows(KEY) == before, "archiving deleted trailing failures"


def test_prune_enabled_deletes_trailing_failures_raw_and_cold(fresh_db, monkeypatch):
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True, raising=False)
    seeded = _seed_trailing_failures(monkeypatch, KEY)

    archived = asyncio.run(db.archive_models({KEY}, "manual"))

    assert archived == {KEY}
    assert db.load_all_archived() == {KEY: "manual"}
    rows = _history_rows(KEY)
    assert [row["ts_epoch"] for row in rows] == [seeded["start"] + 60], rows
    assert all(row["available"] for row in rows)
    assert h.raw_count(KEY) == 0


class _FlagWriteFails:
    """Proxy that fails the executemany which persists the archived flag."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def executemany(self, sql, rows):
        if sql.startswith("INSERT INTO model_state"):
            raise sqlite3.OperationalError("simulated archived-flag failure")
        return self._conn.executemany(sql, rows)


@pytest.mark.parametrize("prune_failures", [False, True])
def test_a_failed_archive_keeps_rows_and_unarchived_state(
    fresh_db, monkeypatch, prune_failures,
):
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", prune_failures,
                        raising=False)
    now = time.time()
    db.insert_result(KEY, _record(now - 7200, available=True, success=True))
    db.insert_result(KEY, _record(now - 3600, available=False, success=False))
    db.upsert_model_state(KEY, {"status": "online", "total_tests": 1,
                                "total_success": 1, "first_ts_epoch": now - 7200})
    db.commit()
    before = _table_counts()

    monkeypatch.setattr(
        db, "_write_conn", _FlagWriteFails(fresh_db._write_conn)
    )
    archived = asyncio.run(db.archive_models({KEY}, "manual"))
    monkeypatch.setattr(db, "_write_conn", fresh_db._write_conn)

    assert archived == set()
    assert db.load_all_archived() == {}
    assert _table_counts() == before, "a failed archive left a partial delete"


# ── 3. The cold window is a whole number of periods ─────────────────────────


def _app_doc() -> dict:
    return copy.deepcopy(config._load_yaml("app.yaml"))


def test_cold_period_must_divide_the_raw_window():
    doc = _app_doc()
    doc["metrics"]["raw_detail_window_seconds"] = 259_200
    doc["metrics"]["cold_chunk_period_seconds"] = 86_401

    with pytest.raises(ValueError) as excinfo:
        config_validation.validate_app_config(doc)

    message = str(excinfo.value)
    assert "metrics.cold_chunk_period_seconds" in message
    assert "metrics.raw_detail_window_seconds" in message
    assert "divide" in message


def test_a_divisor_period_is_accepted():
    doc = _app_doc()
    doc["metrics"]["raw_detail_window_seconds"] = 259_200
    doc["metrics"]["cold_chunk_period_seconds"] = 86_400
    config_validation.validate_app_config(doc)


def test_a_null_raw_window_skips_the_divisibility_rule():
    doc = _app_doc()
    doc["metrics"]["raw_detail_window_seconds"] = None
    doc["metrics"]["cold_chunk_period_seconds"] = 86_401
    config_validation.validate_app_config(doc)
