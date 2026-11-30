"""Database path performance invariants (round-8 A3 findings).

These lock the *shape* of the expensive paths, not wall-clock numbers:

- A3-6: startup ``reconcile_model_state`` must read O(models) rows, not O(all
  retained rows). 10x history must not multiply the work.
- A3-2: the exact range reliability is a two-step indexed split (totals ->
  boundary -> baseline), not a ``ROW_NUMBER()`` sort over the whole window.
- A3-4: the per-type index serves the ``(ts_epoch DESC, id DESC)`` cursor with
  no temp B-tree.

A generous wall-clock ceiling is asserted too, but the row/statement counts are
the authority: they do not depend on the machine running the suite.
"""
import time

from backend import db
from backend.config import reload_config


def _record(ts, *, test_type="benchmark", available=True, success=True,
            degraded=False):
    return {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": success,
        "degraded": degraded,
        "ttft_ms": 100.0,
        "tps": 50.0,
    }


def _seed(key, count, *, start=1_000_000.0, step=30.0):
    """Insert ``count`` finals for ``key`` in one transaction; return newest id."""
    with db._write_lock, db._write_transaction():
        for i in range(count):
            db.insert_result(key, _record(start + i * step))
    with db._ReadConn() as conn:
        return conn.execute(
            "SELECT MAX(id) FROM test_results WHERE model_key = ?", (key,)
        ).fetchone()[0]


def _seed_current_state(key, count, *, start=1_000_000.0, step=30.0):
    """50k rows plus the state row a real write path would have left."""
    latest = _seed(key, count, start=start, step=step)
    now = time.time()
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "INSERT INTO model_state (model_key, status, degraded_source, degraded_since, "
            "uptime_pct, total_tests, total_success, first_ts_epoch, reliability_score, "
            "trends_json, archived, write_seq, last_result_id, updated_at) "
            "VALUES (?, 'online', NULL, NULL, 100.0, ?, ?, ?, NULL, NULL, 0, ?, ?, ?)",
            (key, count, count, start, count, latest, now),
        )
    return latest


class _CountingCursor:
    def __init__(self, cursor, counter, sql):
        self._cursor = cursor
        self._counter = counter
        self._sql = sql

    def _count(self, rows):
        if "FROM test_results" in self._sql:
            self._counter[0] += len(rows)
        return rows

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is not None:
            self._count([row])
        return row

    def fetchall(self):
        return self._count(self._cursor.fetchall())

    def __iter__(self):
        for row in self._cursor:
            self._count([row])
            yield row


class _CountingConnection:
    def __init__(self, conn, counter):
        self._conn = conn
        self._counter = counter

    def execute(self, sql, params=()):
        return _CountingCursor(self._conn.execute(sql, params), self._counter, sql)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _count_reconcile_reads(monkeypatch):
    counter = [0]
    real_read_conn = db._ReadConn

    class _ReadConn:
        def __enter__(self):
            self._ctx = real_read_conn()
            return _CountingConnection(self._ctx.__enter__(), counter)

        def __exit__(self, *exc):
            return self._ctx.__exit__(*exc)

    monkeypatch.setattr(db, "_ReadConn", _ReadConn)
    return counter


def _latest_result_rows_read(fresh_db, monkeypatch, key, count):
    reload_config()
    # End the history at "now" so the bounded uptime window really reads its
    # 24h tail: the read count must stay flat as the retained history grows.
    now = time.time()
    _seed_current_state(key, count, start=now - count * 30.0 - 60.0)
    counter = _count_reconcile_reads(monkeypatch)
    started = time.perf_counter()
    db.reconcile_model_state()
    elapsed = time.perf_counter() - started
    return counter[0], elapsed


def test_reconcile_reads_models_not_retained_rows(fresh_db, monkeypatch):
    """50k rows with a current watermark: the replay reads a bounded number."""
    key = "Perf::reconcile"
    reads, elapsed = _latest_result_rows_read(fresh_db, monkeypatch, key, 50_000)

    # O(models): one latest-id probe + MIN(ts_epoch) + the bounded uptime
    # aggregate, i.e. a handful of returned rows - never one row per retained
    # result (50k). A trusted model is not replayed at all.
    assert reads <= 10, f"{reads} result rows read for one current model"
    assert elapsed < 1.0, elapsed


def test_ten_times_history_does_not_grow_reconcile_reads(fresh_db, monkeypatch):
    """5k vs 50k rows for the same current state: same bounded read count."""
    small_key = "Perf::reconcile-small"
    large_key = "Perf::reconcile-large"
    small_reads, _ = _latest_result_rows_read(fresh_db, monkeypatch, small_key, 5_000)
    large_reads, _ = _latest_result_rows_read(fresh_db, monkeypatch, large_key, 50_000)

    # Same 24h tail, 10x the retained history. The second call also re-probes
    # the first model, so the cost is per MODEL, not per retained row: the
    # delta is exactly one model's constant, and neither run reads rows.
    assert small_reads <= 5, small_reads
    assert large_reads - small_reads == small_reads, (small_reads, large_reads)
    assert large_reads <= 10, large_reads


def test_exact_range_reliability_is_index_only(fresh_db):
    """The two-step split has no window sort and a bounded statement count."""
    reload_config()
    key = "Perf::exact-r"
    n = 20_000
    with db._write_lock, db._write_transaction():
        for i in range(n):
            db.insert_result(key, _record(
                1_000_000.0 + i * 10,
                available=(i % 5 != 0), degraded=(i % 101 == 0),
            ))

    with db._ReadConn() as conn:
        plans = []
        for sql in (
            "SELECT COUNT(*) FROM test_results WHERE model_key = ? AND ts_epoch >= ? "
            "AND retry_attempt IS NULL",
            "SELECT ts_epoch, id FROM test_results WHERE model_key = ? AND ts_epoch >= ? "
            "AND retry_attempt IS NULL ORDER BY ts_epoch ASC, id ASC LIMIT 1 OFFSET ?",
        ):
            plan = " ".join(
                row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + sql,
                                                (key, 0.0) if "LIMIT" not in sql else (key, 0.0, 100))
            )
            plans.append(plan)
        for plan in plans:
            assert "TEMP B-TREE" not in plan.upper(), plan
            assert "test_results" in plan

        started = time.perf_counter()
        counts = db.query_range_reliability(key, 0.0)
        elapsed = time.perf_counter() - started

    assert counts["count"] == n
    assert counts["baseline"]["count"] == n * 3 // 4
    assert counts["recent"]["count"] == n - n * 3 // 4
    # Two aggregates + one boundary seek, not one sort per row.
    assert elapsed < 0.25, elapsed


def test_type_index_plan_on_a_large_per_type_read(fresh_db):
    """20k mixed rows: the per-type latest/history reads use the 4-col index."""
    reload_config()
    key = "Perf::type-index"
    with db._write_lock, db._write_transaction():
        for i in range(10_000):
            db.insert_result(key, _record(1_000_000.0 + i, test_type="benchmark"))
            db.insert_result(key, _record(1_000_000.0 + i + 0.5, test_type="health"))

    latest = fresh_db._write_conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM test_results "
        "WHERE model_key = ? AND test_type = ? ORDER BY ts_epoch DESC, id DESC LIMIT 1",
        (key, "benchmark"),
    ).fetchall()
    detail = " ".join(row[-1] for row in latest)
    assert db.TYPE_INDEX_NAME in detail
    assert "TEMP B-TREE" not in detail.upper()

    started = time.perf_counter()
    rows = db.get_model_history(key, 2000, test_type="benchmark", finals_only=True)
    elapsed = time.perf_counter() - started
    assert len(rows) == 2000
    assert elapsed < 0.25, elapsed


def _uptime_work(fresh_db, key):
    """VM progress ticks for one uptime aggregate (a scan-size proxy)."""
    with db._ReadConn() as conn:
        ticks = [0]

        def _tick():
            ticks[0] += 1
            return 0

        conn.set_progress_handler(_tick, 100)
        try:
            value = db.calc_uptime_pct(key, conn=conn)
        finally:
            conn.set_progress_handler(None, 0)
    return value, ticks[0]


def test_uptime_recompute_reads_only_the_window(fresh_db):
    """50k retained rows must not make the bounded uptime scan 10x bigger."""
    reload_config()
    now = time.time()
    small = "Perf::uptime-small"
    large = "Perf::uptime-large"
    _seed(small, 5_000, start=now - 5_000 * 30.0 - 60.0)
    _seed(large, 50_000, start=now - 50_000 * 30.0 - 60.0)

    small_value, small_ticks = _uptime_work(fresh_db, small)
    large_value, large_ticks = _uptime_work(fresh_db, large)

    assert small_value == 100.0 == large_value
    assert small_ticks > 0
    # Same 24h window, 10x retained history: the scan stays bounded.
    assert large_ticks <= small_ticks * 1.5 + 5, (small_ticks, large_ticks)
