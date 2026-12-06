"""Shared builders for the round-35 durability prevention modules.

The modules stay under the test-file size cap; the fold/retry fixture, the
period-shift shape the boot accepts, and the state-less overcount fixture live
here so the S2 (cold metadata) and S1 (adoption repair) cases agree on one
construction.
"""
from __future__ import annotations

import asyncio
import time

import _cold_helpers as h
from _round29_helpers import DAY

from backend import cold_db, coldstore, db, routes
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry


def fold_chunk(key, monkeypatch, specs, *, period=int(DAY), window=2 * DAY):
    """Fold one chunk through the production path; return the period start.

    ``specs`` is ``[(offset_seconds, request_id, extra_kwargs), ...]``.
    """
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=window, period=period)
    now = time.time()
    start = float(int((now - 10 * DAY) // DAY) * DAY)
    rows = [h.record(start + off, request_id=rid, **extra)
            for off, rid, extra in specs]
    h.seed({key: rows})
    assert h.fold(now=now)["rows"] == len(rows)
    return start


def shift_period(key, delta_start, *, seconds=None):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET period_start = period_start + ?"
            + (", period_seconds = ?" if seconds is not None else "")
            + " WHERE model_key = ?",
            ((delta_start, seconds, key) if seconds is not None
             else (delta_start, key)))
    coldstore.clear_cache()


def mark_legacy(key):
    """Rewrite a chunk row to the v43 contract (retry extents not recorded)."""
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET bounds_version = 0, min_retry_ts = NULL, "
            "max_retry_ts = NULL WHERE model_key = ?", (key,))
    coldstore.clear_cache()


def set_period_seconds(key, seconds):
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE cold_chunks SET period_seconds = ? WHERE model_key = ?",
            (int(seconds), key))
    coldstore.clear_cache()


def chunk_meta(key):
    with db._ReadConn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT period_start, period_seconds, row_count, min_ts, max_ts, "
            "max_success_ts, min_retry_ts, max_retry_ts, bounds_version, "
            "length(payload) AS payload_len, hex(payload_sha256) AS sha "
            "FROM cold_chunks WHERE model_key = ?", (key,)).fetchall()]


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
    return h.raw_count(key)


def configure_adoption(monkeypatch):
    """Point the adoption fixtures at the bounded replay and direct sink."""
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 2 * DAY)
    monkeypatch.setattr(st.c, "uptime_window", 2 * DAY)
    monkeypatch.setattr(db, "write_batcher", None)


def store_chunk(key, rows, start, period, test_type="health"):
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
    chunk = coldstore.encode_rows(
        rows, key, test_type, columns=columns, codec="zlib", level=1)
    chunk["period_start"] = start
    chunk["period_seconds"] = int(period)
    with db._write_lock:
        db._write_conn.execute(coldstore._INSERT_SQL,
                               coldstore._insert_params(chunk))
        db.commit()
    return chunk


def seed_rows(key, rows):
    with db._write_lock, db._write_transaction():
        for row in rows:
            db.insert_result(key, db._normalized_record(row))
    db.commit()


def seed_folded_history(key, now, chunks=2, rows_per_chunk=5_000, raw_rows=5):
    """Folded health chunks with 10% retry rows plus raw finals.

    Returns the bounded total (every chunk ``row_count`` plus raw rows) and
    the exact lifetime counters (retry rows excluded).
    """
    step = 1.0
    first_ts = now - (chunks * rows_per_chunk + raw_rows + 100) * step
    total = retries = 0
    for chunk_index in range(chunks):
        rows = []
        first = chunk_index * rows_per_chunk
        for offset in range(rows_per_chunk):
            retry = 1 if offset % 10 == 0 else None
            row = h.record(first_ts + (first + offset) * step,
                           test_type="health", retry_attempt=retry,
                           retry_total=3 if retry is not None else None)
            row.update(model_key=key, provider="P", id=first + offset + 1)
            rows.append(row)
            retries += int(retry is not None)
        store_chunk(key, rows, first_ts + first * step, rows_per_chunk,
                    "health")
        total += len(rows)
    raw = []
    for index in range(raw_rows):
        row = h.record(first_ts + (total + index) * step, test_type="health")
        row.update(model_key=key, provider="P", id=100_000 + index)
        raw.append(row)
    seed_rows(key, raw)
    return {"bounded": total + raw_rows, "exact": total - retries + raw_rows,
            "retries": retries, "raw": raw_rows, "total": total}


def new_entry(key):
    entry = make_cache_entry()
    st.model_cache[key] = entry
    return entry


def shutdown_reads():
    asyncio.run(routes.shutdown_model_reads())
