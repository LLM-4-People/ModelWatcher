"""Round-34 S2 follow-up prevention: pre-lock purge init and retry-only merges.

These pin the three fixcheck-A regressions that the first S2 wave missed:

* a re-entrant ``init`` that lands after a purge call but before its writer
  lock must not leave the replacement cache describing deleted rows;
* a boot-accepted merge whose only out-of-period row is a retry must be served
  by retry-inclusive history and the any-slot, not hidden by the in-period
  final extent.
"""
from __future__ import annotations

import time

import _cold_helpers as h
from _round29_helpers import entry as _entry_factory
from _round29_helpers import seed_state

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config

DAY = 86_400.0
KEY = "R34F::preroll-init"


class _Gate:
    """Run one action before the wrapped lock's first acquisition."""

    def __init__(self, real, action):
        self.real = real
        self.action = action
        self.done = False

    def __enter__(self):
        if not self.done:
            self.done = True
            self.action()
        return self.real.__enter__()

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self.real, name)


def _seed(path, now, old_days):
    db.close()
    db.init(path)
    old = [h.record(now - days * DAY, request_id=f"old{days}")
           for days in old_days]
    recent = h.record(now - 60, request_id="recent")
    rows = [*old, recent]
    h.seed({KEY: rows})
    seed_state(KEY, rows, uptime=100.0, extra={
        "first_ts_epoch": old[0]["ts_epoch"],
        "total_tests": len(rows), "total_success": len(rows),
        "write_seq": 1,
    })
    return rows


def test_init_before_the_retention_lock_still_syncs_the_replacement(
        fresh_db, tmp_path, monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", None)
    monkeypatch.setattr(st.c, "uptime_window", 7 * DAY)
    now = time.time()
    b_path = tmp_path / "b.db"
    _seed(b_path, now, (10, 9, 8))
    db.close()
    a_rows = _seed(tmp_path / "a.db", now, (10, 9))
    entry = _entry_factory(KEY, a_rows, uptime=100.0)
    entry["_write_seq"] = 1
    st.model_cache[KEY] = entry
    real_lock = db._write_lock
    monkeypatch.setattr(db, "_write_lock",
                        _Gate(real_lock, lambda: db.init(b_path)))
    deleted = db.delete_old_results(now + 1, db.cache_stamp())
    live = st.model_cache[KEY]
    ids = [r.get("request_id") for r in live.get("recent_history", [])]
    durable = [r["request_id"] for r in db.get_model_history(KEY, 20)]
    print(f"deleted={deleted} cache_ids={ids} durable_ids={durable}")
    assert deleted == 4
    assert ids == [], "the replacement cache served a row the purge deleted"
    assert durable == []


def test_init_before_the_archive_lock_still_syncs_the_replacement(
        fresh_db, tmp_path, monkeypatch):
    reload_config()
    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 2 * DAY)
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    now = time.time()
    b_path = tmp_path / "b.db"

    def seed(path):
        db.close()
        db.init(path)
        ok = h.record(now - 7200, request_id="success")
        bad = h.record(now - 3600, request_id="failure",
                       available=False, success=False)
        h.seed({KEY: [ok, bad]})
        seed_state(KEY, [ok, bad], uptime=50.0, status="offline", extra={
            "first_ts_epoch": ok["ts_epoch"], "total_tests": 2,
            "total_success": 1, "write_seq": 2,
        })
        return [ok, bad]

    seed(b_path)
    db.close()
    a_rows = seed(tmp_path / "a.db")
    entry = _entry_factory(KEY, a_rows, uptime=50.0)
    entry["_write_seq"] = 2
    st.model_cache[KEY] = entry
    real_lock = db._write_lock
    monkeypatch.setattr(db, "_write_lock",
                        _Gate(real_lock, lambda: db.init(b_path)))
    out = db.prune_trailing_failures_and_set_archived({KEY}, "auto")
    live = st.model_cache[KEY]
    ids = [r.get("request_id") for r in live.get("recent_history", [])]
    durable = [r["request_id"] for r in db.get_model_history(KEY, 20)]
    print(f"outcome={dict(out)} cache_ids={ids} durable_ids={durable}")
    assert out[KEY] == 1
    assert ids == ["success"], (
        "the replacement cache served the trailing failure the prune deleted")
    assert durable == ["success"]


def test_an_out_of_period_retry_is_served_by_history_and_the_any_slot(
        fresh_db, tmp_path):
    """A retry outside an in-period final extent is still a readable row."""
    reload_config()
    now = float(int(time.time() // 300) * 300)
    base = float(int((now - 10 * DAY) // DAY) * DAY)
    period_start = base - DAY
    final = h.record(period_start + 100.0, request_id="final")
    final.update(model_key=KEY, provider="FC", id=1)
    retry_ts = base + 18 * 3600
    retry = h.record(retry_ts, request_id="retry", retry_attempt=1,
                     retry_total=2)
    retry.update(model_key=KEY, provider="FC", id=2)
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
    chunk = coldstore.encode_rows([final, retry], KEY, "benchmark",
                                  columns=columns, codec="zlib", level=1)
    chunk["period_start"] = period_start
    chunk["period_seconds"] = int(DAY)
    with db._write_lock:
        db._write_conn.execute(coldstore._INSERT_SQL,
                               coldstore._insert_params(chunk))
        db.commit()
    # A raw final between the stored period and the newer retry gives the
    # any-slot a floor to beat without decoding.
    db.insert_result(KEY, h.record(base + 12 * 3600, request_id="raw"))
    db.commit()
    db.close()
    db.init(tmp_path / "test.db")
    with db._ReadConn() as conn:
        meta = dict(conn.execute(
            "SELECT period_start, period_seconds, min_ts, max_ts, "
            "max_success_ts, row_count FROM cold_chunks WHERE model_key = ?",
            (KEY,)).fetchone())
    history_all = db.get_model_history(KEY, 10, since=base + 3600,
                                       finals_only=False)
    any_row = db.load_all_last_benchmark_results(model_keys={KEY})[KEY]
    print(f"meta={meta} history_all="
          f"{[r['request_id'] for r in history_all]} any={any_row['request_id']}")
    assert [r["request_id"] for r in history_all] == ["retry", "raw"], (
        "retry-inclusive history missed the readable out-of-period retry")
    assert any_row["request_id"] == "retry"
