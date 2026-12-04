"""Shared setup for the round-29 durability prevention suites.

Not a test module: pytest ignores it because the name starts with an
underscore. The two test modules are split under the test-file size cap; the
entry/seed builders live here so the two halves cannot drift.
"""
from __future__ import annotations

from backend import db
from backend import state as st
from backend.metrics import make_cache_entry

DAY = 86_400.0


def entry(key, rows, *, uptime=100.0, trends=None, reliability=None, seq=True):
    """Install a cache entry shaped like the startup loader's projection."""
    cache_entry = make_cache_entry(
        status="online",
        first_ts_epoch=rows[0]["ts_epoch"] if rows else None,
        total_tests=len(rows),
        total_success=sum(1 for r in rows if r.get("success")),
        recent_history=[db._history_record(dict(r)) for r in rows],
        last_test=db._history_record(dict(rows[-1])) if rows else None,
        last_benchmark_epoch=rows[-1]["ts_epoch"] if rows else None,
        last_success_test=db._history_record(dict(rows[-1])) if rows else None,
        last_success_epoch=rows[-1]["ts_epoch"] if rows else None,
        uptime_pct=uptime,
        trends=trends or {},
        reliability_score=reliability,
    )
    if seq:
        cache_entry["_write_seq"] = len(rows)
    st.model_cache[key] = cache_entry
    return cache_entry


def ids(cache_entry):
    return [r.get("request_id") for r in cache_entry.get("recent_history", [])]


def durable_ids(key, limit=50):
    return [r["request_id"] for r in db.get_model_history(key, limit)]


def seed_state(key, rows, *, uptime=100.0, status="online", extra=None):
    """Persist the lifetime/state projection a preceding result write owns."""
    db.upsert_model_state(key, {
        "status": status,
        "first_ts_epoch": rows[0]["ts_epoch"] if rows else None,
        "total_tests": len(rows),
        "total_success": sum(1 for r in rows if r.get("success")),
        "write_seq": len(rows),
        "uptime_pct": uptime,
        **(extra or {}),
    })
    db.commit()
