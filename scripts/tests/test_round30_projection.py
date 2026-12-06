"""Round-30 scope-2 durability tests, part 2 (S2-2, S2-5, S2-6, S2-7).

* S2-2: a cold-only model's served analysis mirrors the durable keep/clear
  decision the purge transaction made, before and after a reload.
* S2-5: every served reader applies the numeric ``ts_epoch`` contract (the
  history page and the retry-resume lookup were the last unguarded range).
* S2-6: ``model_state`` numeric cells are normalized at the bulk-load boundary
  and repaired in the store, so a text cell cannot refuse boot or crash the
  next write.
* S2-7: a refused future-schema boot creates (and leaves) no WAL pair.

S2-1, S2-3, and S2-4 live in ``test_round30_durability.py``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _registry_fixtures import register_models
from _round29_helpers import (
    DAY,
)

from backend import db, migrations
from backend import main as main_mod
from backend import state as st
from backend import stats as stats_mod
from backend.config import _analysis_maps, reload_config
from backend.metrics import make_cache_entry

ROOT = Path(__file__).resolve().parents[2]


def _record(ts, request_id, *, available=True, success=None):
    return {
        "ts_epoch": float(ts),
        "timestamp": "x",
        "test_type": "benchmark",
        "available": available,
        "success": available if success is None else success,
        "degraded": False,
        "ttft_ms": 100.0,
        "tps": 40.0,
        "consistency_score": 80.0,
        "speed_score": 70.0,
        "request_id": request_id,
    }


def _assert_served_matches_durable(entry, state):
    durable_map = json.loads(state["trends_json"] or "{}")
    assert entry["trends"] == durable_map, (
        f"served trends {entry['trends']} != durable {durable_map}")
    assert entry["reliability_score"] == state["reliability_score"], (
        f"served R {entry['reliability_score']} != durable "
        f"{state['reliability_score']}")


# ── S2-2: a cold-only retention pass mirrors the durable decision ───────────


def _cold_only_fixture(key, monkeypatch, *, map_points_at):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 30 * DAY)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    now = time.time()
    base = float(int((now - 40 * DAY) // DAY) * DAY)
    p1 = [_record(base + 60, "p1a"), _record(base + 3600, "p1b")]
    p2 = [_record(base + DAY + 60, "p2a"),
          _record(base + DAY + 3600, "p2b")]
    for row in [*p1, *p2]:
        db.insert_result(key, dict(row))
    db.commit()
    folded = db.fold_cold_once(now)
    with db._ReadConn() as conn:
        raw_left = conn.execute(
            "SELECT COUNT(*) FROM test_results").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM cold_chunks").fetchone()[0]
    assert raw_left == 0 and chunks == 2, (folded, raw_left, chunks)

    stored = {
        "speed_score": {"direction": "up", "change": 1.0,
                        "unit": "tps", "data_points": 2},
        "since_ts": (p2[0]["ts_epoch"] if map_points_at == "surviving"
                     else p1[0]["ts_epoch"]),
    }
    db.upsert_model_state(key, {
        "status": "online",
        "first_ts_epoch": p1[0]["ts_epoch"],
        "total_tests": 4, "total_success": 4, "write_seq": 4,
        "uptime_pct": 100.0, "reliability_score": 66.0,
        "trends_json": json.dumps(stored),
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=p1[0]["ts_epoch"],
        total_tests=4, total_success=4, recent_history=[],
        trends=dict(stored), reliability_score=66.0, _write_seq=4,
        last_test=db._history_record(dict(p2[-1])),
        last_benchmark_epoch=p2[-1]["ts_epoch"],
        last_success_test=db._history_record(dict(p2[-1])),
        last_success_epoch=p2[-1]["ts_epoch"],
    )
    st.model_cache[key] = entry
    return now, base, p1, p2, entry, stored


def _reload_cold_only_entry(key):
    """Rebuild the entry the way ``main._startup`` does (durable columns)."""
    state = db.get_all_model_states()[key]
    entry = make_cache_entry(
        status=state["status"],
        first_ts_epoch=state["first_ts_epoch"],
        total_tests=state["total_tests"],
        total_success=state["total_success"],
        recent_history=[],
        reliability_score=state["reliability_score"],
        _write_seq=state["write_seq"],
    )
    main_mod._load_entry_trends(key, state, entry, set())
    st.model_cache[key] = entry
    return entry


@pytest.mark.parametrize(
    ("map_points_at", "expect_kept"),
    [("surviving", True), ("deleted", False)],
    ids=["map-names-a-surviving-row", "map-names-a-deleted-row"],
)
def test_a_cold_only_retention_pass_mirrors_the_durable_analysis(
        fresh_db, monkeypatch, map_points_at, expect_kept):
    """Served map/score == the transaction's keep-or-clear decision."""
    key = "R30::s2-2"
    _now, base, _p1, p2, entry, stored = _cold_only_fixture(
        key, monkeypatch, map_points_at=map_points_at,
    )

    deleted = db.delete_old_results(base + DAY, db.cache_stamp())
    durable = db.get_all_model_states()[key]
    assert deleted == 2
    assert durable["first_ts_epoch"] == p2[0]["ts_epoch"]
    if expect_kept:
        assert json.loads(durable["trends_json"])["since_ts"] == p2[0]["ts_epoch"]
        assert durable["reliability_score"] == 66.0
    else:
        assert durable["trends_json"] is None, (
            "the transaction did not clear the map that names the deleted row")
        assert durable["reliability_score"] == 66.0, (
            "a partial purge must keep the score (R's scope is surviving checks)")
    _assert_served_matches_durable(entry, durable)

    # A reload re-loads the durable columns; the reload's analysis owner must
    # not rewrite or drop the decision.
    reloaded = _reload_cold_only_entry(key)
    _assert_served_matches_durable(reloaded, durable)
    trends, reliability = _analysis_maps()
    db.persist_trends(trends, reliability)
    after_reload = db.get_all_model_states()[key]
    assert ((json.loads(after_reload["trends_json"])
             if after_reload["trends_json"] else None)
            == (json.loads(durable["trends_json"])
                if durable["trends_json"] else None))
    assert after_reload["reliability_score"] == durable["reliability_score"]
    _assert_served_matches_durable(reloaded, after_reload)
    assert stored["since_ts"] is not None  # the fixture seeded a map


# ── S2-5: every served reader applies the numeric ts_epoch contract ─────────


def _insert_text_ts(key, ts_value, *, request_id, retry_attempt=None):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT INTO test_results (model_key, provider, ts_epoch, timestamp, "
            "available, success, degraded, test_type, retry_attempt, request_id) "
            "VALUES (?, 'R30', ?, '2026-01-01T00:00:00Z', 1, 1, 0, "
            "'benchmark', ?, ?)",
            (key, ts_value, retry_attempt, request_id),
        )


def test_the_history_page_ignores_a_text_timestamp(fresh_db):
    """A TEXT ts_epoch must not be served as a row with no time."""
    reload_config()
    key = "R30::s2-5-history"
    now = time.time()
    db.insert_result(key, _record(now - 60, "ok"))
    db.insert_result(key, _record(now - 120, "bad"))
    db.commit()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE test_results SET ts_epoch = 'not-a-number' "
            "WHERE model_key = ? AND request_id = 'bad'", (key,))
    st.model_cache[key] = make_cache_entry(status="online")

    rows = db.get_model_history(key, 50, since=now - 3600)
    assert [row["request_id"] for row in rows] == ["ok"], rows
    assert all(isinstance(row.get("ts_epoch"), (int, float)) for row in rows)

    body = stats_mod.build_history_response(key, since=now - 3600)
    assert [row["request_id"] for row in body["history"]] == ["ok"], body
    assert all("ts_epoch" in row for row in body["history"]), body


def test_the_resume_lookup_ignores_a_text_timestamp(fresh_db):
    """The retry-resume range must not treat a TEXT cell as the newest retry."""
    reload_config()
    key = "R30::s2-5-resume"
    now = time.time()
    db.insert_result(key, _record(now - 60, "final"))
    db.commit()
    _insert_text_ts(key, "not-a-number", request_id="retry-text",
                    retry_attempt=3)

    assert db.get_resume_attempt(key, max_age=10 ** 9) == 0


# ── S2-6: model_state numeric trust boundary ────────────────────────────────


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        ("write_seq", 0),
        ("total_tests", 0),
        ("total_success", 0),
        ("reliability_score", None),
        # The boot reconcile re-derives the bounded uptime and the replay
        # watermark from the readable row; either way they are valid numbers.
        ("uptime_pct", "finite"),
        ("last_result_id", "rowid"),
    ],
)
def test_every_model_state_numeric_cell_is_normalized(
        fresh_db, monkeypatch, column, expected):
    """A text cell must not refuse boot or crash the next write."""
    reload_config()
    key = "R30::s2-6"
    register_models(key)
    now = time.time()
    db.insert_result(key, _record(now - 60, "base"))
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 60,
        "total_tests": 1, "total_success": 1, "write_seq": 1,
        "uptime_pct": 100.0, "reliability_score": 90.0,
    })
    db.commit()
    with db._write_lock, db._write_transaction():
        # ``last_result_id`` is normally set by the writer; seed it so the
        # boot reconcile's watermark comparison reads the corrupt cell.
        db._write_conn.execute(
            "UPDATE model_state SET last_result_id = 1 WHERE model_key = ?",
            (key,))
        db._write_conn.execute(
            f"UPDATE model_state SET {column} = 'abc' WHERE model_key = ?",
            (key,))

    # Boot: the reconcile repairs the store before the loader reads it.
    db.reconcile_model_state()
    state = db.get_all_model_states()[key]
    if expected == "finite":
        assert isinstance(state[column], float) and math.isfinite(state[column])
    elif expected == "rowid":
        assert isinstance(state[column], int), state[column]
        assert state[column] > 0
    else:
        assert state[column] == expected, (
            f"the loader handed {column}={state[column]!r} to the cache")
    assert isinstance(state["write_seq"], int)
    assert isinstance(state["total_tests"], int)
    assert isinstance(state["total_success"], int)

    # First write after boot: no exception, and the durable row is repaired.
    monkeypatch.setattr(db, "write_batcher", None)
    entry = make_cache_entry(
        status=state["status"], uptime_pct=state["uptime_pct"],
        total_tests=state["total_tests"], total_success=state["total_success"],
        first_ts_epoch=state["first_ts_epoch"], recent_history=[],
        _write_seq=int(state["write_seq"] or 0),
    )
    st.model_cache[key] = entry
    asyncio.run(db.record_result_async(
        key, _record(now, "next"), True, st.model_cache))

    final = db.get_all_model_states()[key]
    assert isinstance(final["write_seq"], int) and final["write_seq"] >= 1, final
    assert isinstance(final["total_tests"], int), final
    assert final["total_tests"] == state["total_tests"] + 1, final
    assert final["total_success"] == state["total_success"] + 1, final
    if column in ("reliability_score", "uptime_pct"):
        assert final[column] is None or isinstance(final[column], float), final
    if column == "last_result_id":
        assert isinstance(final["last_result_id"], int), final


def test_the_adoption_path_normalizes_a_text_sequence(fresh_db, monkeypatch):
    """A re-created entry must adopt a TEXT write_seq, not raise int('abc')."""
    reload_config()
    key = "R30::s2-6-adopt"
    now = time.time()
    db.insert_result(key, _record(now - 60, "base"))
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": now - 60,
        "total_tests": 1, "total_success": 1, "write_seq": "abc",
    })
    db.commit()
    monkeypatch.setattr(db, "write_batcher", None)
    st.model_cache[key] = make_cache_entry()  # no projection marker

    asyncio.run(db.record_result_async(
        key, _record(now, "next"), True, st.model_cache))

    final = db.get_all_model_states()[key]
    assert final["write_seq"] == 1, (
        f"the durable sequence was not repaired: {final['write_seq']!r}")
    assert final["total_tests"] == 2
    assert final["total_success"] == 2


_BOOT_PROBE = '''\
"""Seed TEXT model_state cells, then run the real startup path."""
import asyncio
import time

from backend.config import reload_config

reload_config()
from backend import db
from backend import state as st

db.init()
mk = st.model_registry[0]["id"]
now = time.time()
db.insert_result(mk, {
    "ts_epoch": now - 60, "timestamp": "x", "test_type": "benchmark",
    "available": True, "success": True, "degraded": False,
    "request_id": "seed",
})
db.upsert_model_state(mk, {
    "status": "online", "first_ts_epoch": now - 60,
    "total_tests": "abc", "total_success": 1, "write_seq": "abc",
})
db.commit()
db.close()

import backend.main as main


async def run():
    await main._startup()
    print("STARTUP COMPLETE")
    entry = st.model_cache[mk]
    print("LOADED", repr(entry.get("total_tests")),
          repr(entry.get("_write_seq")))
    await db.record_result_async(mk, {
        "ts_epoch": time.time(), "timestamp": "x",
        "test_type": "benchmark", "available": True, "success": True,
        "degraded": False, "request_id": "next",
    }, True, st.model_cache)
    print("WRITE COMPLETE")
    await main._shutdown()


asyncio.run(run())
'''


def test_a_text_state_cell_does_not_refuse_startup(tmp_path):
    """The real startup path completes and the first write repairs the row."""
    script = tmp_path / "boot_probe.py"
    script.write_text(_BOOT_PROBE, encoding="utf-8")
    env = dict(os.environ)
    env["MW_DATA_DIR"] = str(tmp_path / "data")
    env["MW_DISABLE_TESTS"] = "1"
    env["PYTHONPATH"] = str(ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "STARTUP COMPLETE" in result.stdout, output
    assert "WRITE COMPLETE" in result.stdout, output
    assert "ValueError" not in output and "TypeError" not in output, output


# ── S2-7: a refused future-schema boot leaves no WAL pair ──────────────────


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _make_future_db(path: Path) -> None:
    db.init(path)
    db.close()
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO schema_migrations (version, name, applied_at) "
        "VALUES (?, 'from-a-newer-release', ?)", (migrations._LATEST_VERSION + 1, time.time(),))
    conn.commit()
    conn.close()


def _directory_state(path: Path) -> tuple:
    return (path.stat().st_size, _sha(path),
            sorted(p.name for p in path.parent.iterdir()))


def test_a_future_schema_refusal_creates_no_wal_pair(tmp_path):
    """The refusal contract: the main file and the directory are untouched."""
    reload_config()
    path = tmp_path / "future.db"
    _make_future_db(path)
    before = _directory_state(path)
    with pytest.raises(RuntimeError) as excinfo:
        db.init(path)
    message = str(excinfo.value)
    after = _directory_state(path)
    assert "newer than this build supports" in message
    assert "restore a pre-upgrade backup" in message
    assert before == after, (
        f"the refused open changed the database directory: {before} -> {after}")


def test_a_pre_existing_wal_pair_survives_the_refusal(tmp_path):
    """A pair that holds frames is read for the ledger and never unlinked."""
    reload_config()
    path = tmp_path / "future-pair.db"
    _make_future_db(path)
    writer = sqlite3.connect(path)
    try:
        # Keep the committed ledger rows in a live WAL so the probe must read
        # the pair (``immutable=1`` would miss it). The WAL is not checkpointed
        # while this connection holds it.
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) "
            "VALUES (?, 'still-newer', ?)", (migrations._LATEST_VERSION + 2, time.time(),))
        writer.commit()
        before = _directory_state(path)
        assert (tmp_path / "future-pair.db-wal").exists()
        with pytest.raises(RuntimeError) as excinfo:
            db.init(path)
        after = _directory_state(path)
        assert (tmp_path / "future-pair.db-wal").exists(), (
            "the refusal unlinked a pre-existing WAL")
        assert before[0] == after[0] and before[1] == after[1], (
            "the refusal rewrote the main file")
    finally:
        writer.close()
    assert "newer than this build supports" in str(excinfo.value)
