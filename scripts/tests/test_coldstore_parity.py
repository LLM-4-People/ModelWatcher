"""Parity: the union path must produce the raw path's exact numbers.

Every aggregation keeps its SQL text and changes only its ``FROM`` source; a
fold therefore may not move a bucket boundary, change a rounding, reorder a
tie, or drop a marker. The direct test below runs the same statement over
``test_results`` and over the raw-plus-cold union, so a difference is named at
the SQL level rather than hidden behind a response builder.
"""
import time

import _cold_helpers as h
import pytest

from backend import cold_db, db
from backend.config import reload_config

KEY = "Parity::model"
OLD = 40 * h.DAY
WIDTH = 3_600.0


def _seed() -> float:
    now = time.time()
    start = float(int((now - OLD) // 86_400) * 86_400)
    rows = []
    for minute in range(0, 300, 7):
        rows.append(h.record(start + minute * 60, tps=40.0 + minute % 13,
                             ttft_ms=90.0 + minute % 17,
                             stall_count=minute % 3,
                             raw_p99_itl_ms=30.0 + minute % 11,
                             chunk_token_ratio=1.1 + minute % 5 / 10,
                             effective_itl_tail_ratio=1.5 + minute % 4 / 10))
    rows.append(h.record(start + 400 * 60, available=False, success=False,
                         error="HTTP 429: Rate limit exceeded"))
    rows.append(h.record(start + 420 * 60, degraded=True,
                         degraded_reason="critical_tier", tps=4.0,
                         critical_metrics=["tps"]))
    for minute in range(0, 240, 5):
        rows.append(h.record(start + minute * 60 + 30, test_type="health",
                             ttft_ms=180.0 + minute % 23))
    h.seed({KEY: rows})
    return start


def _bucket_snapshot(start: float) -> dict:
    since = start
    until = start + 86_400
    return {
        "range": db.query_time_range(KEY, "benchmark", since, until),
        "health_range": db.query_time_range(KEY, "health", since, until),
        "card_speed": db.query_bucketed_history(
            KEY, since, WIDTH, "benchmark", "card", "speed", until=until),
        "card_consistency": db.query_bucketed_history(
            KEY, since, WIDTH, "benchmark", "card", "consistency", until=until),
        "card_scores": db.query_bucketed_history(
            KEY, since, WIDTH, "benchmark", "card", "scores", until=until),
        "modal_speed": db.query_bucketed_history(
            KEY, since, WIDTH, "benchmark", "modal", "speed", until=until),
        "health_flat": db.query_bucketed_health(
            KEY, since, WIDTH, flat=True, until=until),
        "health_modal": db.query_bucketed_health(
            KEY, since, WIDTH, flat=False, until=until),
        "markers": db.query_markers_bucketed(
            KEY, "benchmark", since, until, WIDTH),
        "reliability_buckets": db.query_bucketed_reliability(
            KEY, since, WIDTH, until=until),
        "reliability_range": db.query_range_reliability(KEY, since, until),
        "history_card": db.query_bucketed_history(
            KEY, since, WIDTH, "health", "card", "speed", until=until),
    }


@pytest.fixture
def parity(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = _seed()
    return start


def test_every_aggregation_matches_before_and_after_the_fold(parity, monkeypatch):
    before = _bucket_snapshot(parity)
    result = h.fold()
    assert result["rows"] > 0
    assert h.raw_count(KEY) == 0, "the whole old period must be folded"
    after = _bucket_snapshot(parity)
    for name in before:
        assert after[name] == before[name], f"{name} changed across the fold"


def test_time_range_edge_inside_a_chunk(parity, monkeypatch):
    """A window that starts mid-chunk must not report the chunk's start."""
    since = parity + 600          # inside the folded period
    until = parity + 5_400        # inside the folded period
    expected = db.query_time_range(KEY, "benchmark", since, until)
    h.fold()
    current = db.query_time_range(KEY, "benchmark", since, until)
    assert current == expected
    assert current is not None
    low, high = current
    assert low >= since and high <= until
    assert low > parity, "the chunk's own start leaked into a bounded window"


def test_sql_over_raw_equals_sql_over_the_cold_union(parity, monkeypatch):
    """The same statement, both sources, bucket by bucket."""
    sql = """
        SELECT FLOOR(ts_epoch / ? + ?) * ? AS bucket,
               COUNT(*) AS count,
               AVG(tps) AS avg_tps,
               MIN(ttft_ms) AS lo, MAX(ttft_ms) AS hi,
               SUM(CASE WHEN available THEN 0 ELSE 1 END) AS failures
        FROM {source}
        WHERE model_key = ? AND ts_epoch >= ? AND test_type = ?
              AND retry_attempt IS NULL
        GROUP BY bucket ORDER BY bucket
    """
    params = (*db._cell_params(WIDTH), KEY, parity, "benchmark")
    with db._ReadConn() as conn:
        raw = [tuple(row) for row in conn.execute(
            sql.format(source="test_results"), params)]
    h.fold()
    with db._ReadConn() as conn, cold_db._cold_rows(
        conn, model_key=KEY, test_type="benchmark", since=parity,
    ) as source:
        assert source != "test_results", "the bridge must see the chunk"
        union = [tuple(row) for row in conn.execute(
            sql.format(source=source), params)]
        partial = [tuple(row) for row in conn.execute(
            sql.format(source="temp.cold_rows"), params)]
    assert union == raw
    assert partial == raw, "the chunk alone must carry the whole folded period"
