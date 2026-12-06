"""Shared fixtures for the round-34 S2 prevention module (not collected).

The test module stays under the test-file size cap; the builders that create a
folded merge chunk, a rollover batch, or a two-database re-init live here.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time

import _cold_helpers as h
from _round29_helpers import DAY
from _round29_helpers import entry as _entry_factory
from _round29_helpers import seed_state as _seed_state

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry

MAX = 2 ** 63 - 1


def configure(monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 2 * DAY)
    monkeypatch.setattr(st.c, "archived_retention_days", None)
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", False)
    monkeypatch.setattr(st.c, "uptime_window", 7 * DAY)


def fold(key, monkeypatch, offsets=(0, 6 * 3600, 12 * 3600, 18 * 3600),
         **row_extra):
    """Fold one chunk with rows spread across a one-day period."""
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY))
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    h.seed({key: [h.record(start + off, request_id=f"c{i}", **row_extra)
                  for i, off in enumerate(offsets)]})
    assert h.fold(now=now)["rows"] == len(offsets)
    return start


def shift_period(key, delta):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET period_start = period_start + ? "
            "WHERE model_key = ?", (delta, key))
    coldstore.clear_cache()


def chunk_meta(key):
    with db._ReadConn() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT period_start, period_seconds, row_count, min_ts, max_ts, "
            "max_success_ts, length(payload) AS payload_len FROM cold_chunks "
            "WHERE model_key = ?", (key,)).fetchall()]


def chunk_count(key):
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM cold_chunks WHERE model_key = ?", (key,)
        ).fetchone()[0]


def decoded(key):
    out = []
    with db._ReadConn() as conn:
        cols = cold_db.cold_columns(conn)
        for meta in coldstore.overlapping_chunks(
                conn, cold_db.COLD_KIND, model_key=key, finals_only=False):
            full = coldstore.get_chunk(
                conn, cold_db.COLD_KIND, key, meta["test_type"],
                meta["period_start"])
            out.extend(cold_db._decode_chunk(conn, full, cols))
    return out


def raw_count(key):
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM test_results WHERE model_key = ?", (key,)
        ).fetchone()[0]


def poison(key, column, value):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            f"UPDATE cold_chunks SET {column} = ? WHERE model_key = ?",
            (value, key))
    coldstore.clear_cache()


def seq_fixture(key, monkeypatch, *, seq, total=1):
    """Seed durable/cache write_seq and one base row; return a fresh batcher."""
    configure(monkeypatch)
    now = time.time()
    base = h.record(now - 120, request_id="base")
    db.insert_result(key, base)
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": base["ts_epoch"],
        "total_tests": total, "total_success": total, "write_seq": seq,
        "uptime_pct": 100.0,
    })
    db.commit()
    entry = make_cache_entry(
        status="online", first_ts_epoch=base["ts_epoch"],
        total_tests=total, total_success=total, uptime_pct=100.0,
        recent_history=[db._history_record(base)])
    entry["_write_seq"] = seq
    st.model_cache[key] = entry
    batcher = db.WriteBatcher(flush_interval=3600, max_buffer=200,
                              max_pending=200)
    monkeypatch.setattr(db, "write_batcher", batcher)
    return now, entry, batcher


def poison_row(now, i):
    row = h.record(now + i, request_id=f"poison{i}")
    row["retry_count"] = 10 ** 30
    return row


def two_db_scenario(tmp_path, monkeypatch, key):
    """Populate B (offline/8/seq9), then open A (online/3/seq5) with its cache."""
    configure(monkeypatch)
    a_path = tmp_path / "a.db"
    b_path = tmp_path / "b.db"
    now = time.time()
    b_rows = [h.record(now - 60 + i, request_id=f"b{i}") for i in range(8)]
    db.init(b_path)
    h.seed({key: b_rows})
    db.upsert_model_state(key, {
        "status": "offline", "first_ts_epoch": b_rows[0]["ts_epoch"],
        "total_tests": 8, "total_success": 1, "write_seq": 9,
        "uptime_pct": 12.5,
    })
    db.commit()
    db.close()
    db.init(a_path)
    a_rows = [h.record(now - 120 + i, request_id=f"a{i}") for i in range(3)]
    h.seed({key: a_rows})
    db.upsert_model_state(key, {
        "status": "online", "first_ts_epoch": a_rows[0]["ts_epoch"],
        "total_tests": 5, "total_success": 5, "write_seq": 5,
        "uptime_pct": 100.0, "reliability_score": 88.0,
        "trends_json": json.dumps({"speed_score": {
            "direction": "up", "change": 3.0, "unit": "tps",
            "data_points": 12}, "since_ts": a_rows[0]["ts_epoch"]}),
    })
    db.commit()
    return a_path, b_path, now, a_rows


def recreated_entry(key):
    """A cache entry without the projection marker, so the first write adopts."""
    return _entry_factory(key, [], seq=False)


def inflight_refusal(key, tmp_path, monkeypatch):
    """Refuse one in-flight write by re-initializing B during its await."""
    _a, b_path, now, a_rows = two_db_scenario(tmp_path, monkeypatch, key)
    entry = _entry_factory(key, a_rows, seq=False)
    entry["_write_seq"] = 5
    entry["status"] = "online"
    entry["reliability_score"] = 88.0
    st.model_cache[key] = entry
    real_run_write = db.run_write
    swapped = {"done": False}

    async def gated(fn, *args, **kwargs):
        if not swapped["done"]:
            swapped["done"] = True
            db.init(b_path)
        return await real_run_write(fn, *args, **kwargs)

    monkeypatch.setattr(db, "run_write", gated)
    monkeypatch.setattr(db, "write_batcher", None)
    result = asyncio.run(db.record_result_async(
        key, h.record(now, request_id="next"), True, st.model_cache))
    return now, result


def big_undecodable_store(path, monkeypatch):
    """One large folded chunk copied to 8 keys, every decode failing early."""
    reload_config()
    db.init(path)
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=2 * DAY, period=int(DAY))
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    key = "R34::audit-source"
    text = os.urandom(1000).hex()
    h.seed({key: [h.record(start + i, request_id=f"r{i}", error=text)
                  for i in range(5000)]})
    assert h.fold(now=now)["rows"] == 5000
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET max_success_ts = 0 WHERE model_key = ?",
            (key,))
    db.close()
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT * FROM cold_chunks WHERE model_key = ?",
                           (key,)).fetchone()
        names = [d[0] for d in conn.execute(
            "SELECT * FROM cold_chunks LIMIT 0").description]
        values = dict(zip(names, row, strict=False))
        for i in range(1, 8):
            values["model_key"] = f"R34::audit-{i}"
            conn.execute(
                f"INSERT INTO cold_chunks ({','.join(names)}) VALUES "
                f"({','.join('?' for _ in names)})",
                tuple(values[name] for name in names))
        conn.execute("UPDATE cold_chunks SET payload_len = -1")
        conn.commit()
    coldstore.clear_cache()


def reload_fixture(monkeypatch, key):
    from backend import config as config_mod
    configure(monkeypatch)
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "uptime_window", 30 * DAY)
    now = time.time()
    old = [h.record(now - days * DAY, request_id=f"old{days}")
           for days in (10, 9, 8)]
    recent = h.record(now - 60, request_id="recent")
    rows = [*old, recent]
    h.seed({key: rows})
    trend = {"speed_score": {"direction": "up", "change": 3.0,
                             "unit": "tps", "data_points": 12},
             "since_ts": old[0]["ts_epoch"]}
    _seed_state(key, rows, uptime=100.0, extra={
        "status": "online", "first_ts_epoch": old[0]["ts_epoch"],
        "total_tests": 4, "total_success": 4, "write_seq": 1,
        "uptime_pct": 100.0, "reliability_score": 88.0,
        "trends_json": json.dumps(trend),
    })
    entry = _entry_factory(key, rows, uptime=100.0, trends=dict(trend),
                           reliability=88.0)
    entry["first_ts_epoch"] = old[0]["ts_epoch"]
    entry["_write_seq"] = 1
    st.model_cache[key] = entry
    return config_mod, now
