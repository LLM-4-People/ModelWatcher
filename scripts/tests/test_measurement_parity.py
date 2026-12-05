"""Measurement parity: printed values, one bucket grid, one R scope.

Each test encodes a defect reproduced on the pre-fix tree:

- cross-type overlay reads (health TTFT, benchmark failure markers) were bounded
  by the newest *primary record*, so a check inside the last plotted cell was
  dropped;
- notification text printed a value at a precision that reclassified it into a
  different tier than its label;
- the range badge fed 1-dp availability into a continuous interpolation while
  the bucket used the exact count, publishing two R values for one response;
- card R mixed all-check availability with benchmark-only quality (and the SQL
  card reader attached R to every view while RAM only emitted it in scores);
- the RAM snap rule and the SQL `FLOOR(... + CELL_SNAP)` disagreed by one cell.
"""
import asyncio
import json
import math
import re
import time
from pathlib import Path

import pytest
from _frontend_harness import run_node_script

from backend import db
from backend import stats as stats_mod
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.notifications import (
    _build_notif_body,
    _fmt_metric_value,
    _fmt_ms_number,
    _fmt_seconds,
    _fmt_tps,
    _fmt_ttft,
)
from backend.state import METRIC_LABELS, c, model_cache
from backend.stats import (
    CELL_SNAP,
    display_value,
    tier_idx,
)


def _record(ts, *, test_type="benchmark", available=True, degraded=False,
            tps=50.0, ttft=100.0, consistency_score=80.0, speed_score=70.0,
            stall_count=0, tail=2.0, p99=20.0, batching=1.5, request_id=None):
    rec = {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": True,
        "degraded": degraded,
        "tps": tps if available else None,
        "ttft_ms": ttft if available else None,
        "stall_count": stall_count if available else None,
        "raw_p99_itl_ms": p99 if available else None,
        "chunk_token_ratio": batching if available else None,
        "effective_itl_tail_ratio": tail if available else None,
        "consistency_score": consistency_score,
        "speed_score": speed_score,
        "request_id": request_id or f"{test_type}-{ts}",
    }
    return rec


def _install(key, rows, **overrides):
    model_cache[key] = make_cache_entry(
        recent_history=list(rows),
        first_ts_epoch=rows[0]["ts_epoch"] if rows else None,
        uptime_pct=100.0,
        _scores_version=1,
        **overrides,
    )


def _marker_count(bucket):
    return round((1 - bucket["available_rate"]) * bucket["count"])


# ── 47: the overlay belongs to the newest plotted cell, not the newest record ──

def test_cross_type_overlay_includes_records_inside_the_last_cell(fresh_db):
    """1000/1010 benchmarks, a health TTFT at 1019 in cell [1010,1020).

    The old bound was the newest primary record (1010), so the health TTFT was
    excluded from the band on the RAM and SQL speed paths; the health view lost
    a benchmark failure in the same cell.
    """
    reload_config()
    key = "Parity::overlay-ram"
    rows = [_record(1000.0, ttft=100.0), _record(1010.0, ttft=100.0)]
    health_row = _record(1019.0, test_type="health", ttft=900.0)
    for row in (*rows, health_row):
        db.insert_result(key, row)
    db.commit()
    try:
        # RAM: recent_history covers since=1000.
        _install(key, [*rows, health_row])
        ram = stats_mod.build_chart_response(key, 1000.0, 1, "card", "benchmark", "speed")
        assert ram["buckets"][-1]["ttft_ms_band_high"] == 900.0, ram["buckets"]

        # SQL: empty recent_history forces the reader.
        _install(key, [])
        sql = stats_mod.build_chart_response(key, 999.0, 1, "card", "benchmark", "speed")
        assert sql["buckets"][-1]["ttft_ms_band_high"] == 900.0, sql["buckets"]
    finally:
        model_cache.pop(key, None)

    key = "Parity::overlay-health"
    for row in (
        _record(1000.0, test_type="health", ttft=100.0),
        _record(1010.0, test_type="health", ttft=100.0),
        _record(1019.0, available=False, tps=None, ttft=None),
    ):
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, [])
        body = stats_mod.build_chart_response(key, 999.0, 1, "card", "health", "health")
        last = body["buckets"][-1]
        assert last["count"] == 2, body["buckets"]
        assert last["available_rate"] == 0.5, body["buckets"]
        assert _marker_count(last) == 1, body["buckets"]
    finally:
        model_cache.pop(key, None)


def test_overlay_bound_is_capped_by_the_user_until(fresh_db):
    """A health check after the selected range end stays out of the band."""
    reload_config()
    key = "Parity::overlay-until"
    for row in (
        _record(1000.0, ttft=100.0),
        _record(1010.0, ttft=100.0),
        _record(1019.0, test_type="health", ttft=900.0),
    ):
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, [])
        body = stats_mod.build_chart_response(
            key, 999.0, 1, "card", "benchmark", "speed", until=1015.0,
        )
        assert all(b.get("ttft_ms_band_high") == 100.0 for b in body["buckets"]), body
    finally:
        model_cache.pop(key, None)


# ── 48: the printed number and its tier label are one fact ────────────────────

_TPS_THRESHOLDS = [100, 50, 30, 15, 0]
_TTFT_THRESHOLDS = [1000, 3000, 5000, 10000, 0]


def _parse_printed_metric(text: str, metric: str) -> float:
    """Read the printed number back in the metric's own base unit."""
    token = text.split(" ")[0]
    if metric == "ttft":
        if token.endswith("ms"):
            return float(token[:-2])
        assert token.endswith("s"), token
        return float(token[:-1]) * 1000
    return float(token)


def _current_printed(body: str) -> str:
    """The 'Current: <value> (<Label>)' fragment's value and label."""
    marker = "Current: "
    assert marker in body, body
    rest = body.split(marker, 1)[1]
    value, label = rest.rsplit(" (", 1)
    return value.strip(), label.rstrip(")")


@pytest.mark.parametrize(
    "metric, thresholds, higher_is_better, value",
    [
        ("tps", _TPS_THRESHOLDS, True, 99.96),
        ("tps", _TPS_THRESHOLDS, True, 100.0),
        ("tps", _TPS_THRESHOLDS, True, 49.96),
        ("tps", _TPS_THRESHOLDS, True, 50.0),
        ("tps", _TPS_THRESHOLDS, True, 29.9),
        ("tps", _TPS_THRESHOLDS, True, 29.96),
        ("tps", _TPS_THRESHOLDS, True, 30.0),
        ("tps", _TPS_THRESHOLDS, True, 14.96),
        ("tps", _TPS_THRESHOLDS, True, 15.0),
        ("ttft", _TTFT_THRESHOLDS, False, 999.4),
        ("ttft", _TTFT_THRESHOLDS, False, 999.6),
        ("ttft", _TTFT_THRESHOLDS, False, 999.96),
        ("ttft", _TTFT_THRESHOLDS, False, 1000.0),
        ("ttft", _TTFT_THRESHOLDS, False, 2999.6),
        ("ttft", _TTFT_THRESHOLDS, False, 3000.0),
        ("ttft", _TTFT_THRESHOLDS, False, 4996.0),
        ("ttft", _TTFT_THRESHOLDS, False, 5000.0),
        ("ttft", _TTFT_THRESHOLDS, False, 9999.6),
        ("ttft", _TTFT_THRESHOLDS, False, 10000.0),
    ],
)
def test_notification_value_prints_at_the_tier_it_classifies(
    metric, thresholds, higher_is_better, value,
):
    """999.6ms printed "1000ms" (Excellent label, Good number); 4996 "5.0s"."""
    reload_config()
    labels = [t["label"] for t in c.color_thresholds["tiers"]]
    expected_tier = tier_idx(value, thresholds, higher_is_better, metric=metric)
    degradation = {
        "current_value": value,
        "current_tier": expected_tier,
        "prev_value": None,
        "prev_tier": None,
        "degraded_tier": 2,
    }
    body = _build_notif_body(f"degraded_{metric}", degradation, labels)
    printed, label = _current_printed(body)
    assert label == labels[expected_tier], (value, body)
    parsed = _parse_printed_metric(printed, metric)
    assert tier_idx(parsed, thresholds, higher_is_better, metric=metric) == expected_tier, (
        value, printed, label, body,
    )


def test_display_precision_pins_the_console_values():
    """The exact tokens the frontend prints for the same raw values."""
    assert display_value("ttft", 999.6) == 999.6
    assert display_value("ttft", 999.96) == 999.9
    assert display_value("ttft", 4996.0) == 4996.0
    assert display_value("tps", 29.96) == 30.0
    assert display_value("tps", 29.9) == 29.9
    assert _fmt_ttft(999.6) == "999.6ms"
    assert _fmt_ttft(4996.0) == "4.996s"
    assert _fmt_ttft(2999.6) == "2.9996s"
    assert _fmt_ttft(0.02) == "0.02ms"
    assert _fmt_tps(29.97) == "30.0 t/s"


def test_tier_idx_reads_the_displayed_value_when_the_metric_is_named():
    """29.97 prints 30.0 (OK); the predicate must not read the raw 29.97 (Bad)."""
    assert tier_idx(29.97, _TPS_THRESHOLDS, True) == 3  # no display spec: raw
    assert tier_idx(29.97, _TPS_THRESHOLDS, True, metric="tps") == 2
    assert tier_idx(999.6, _TTFT_THRESHOLDS, False, metric="ttft") == 0
    assert tier_idx(999.96, _TTFT_THRESHOLDS, False, metric="ttft") == 0


# ── 49/50: one record scope, exact counts, for badge and line ────────────────

@pytest.mark.parametrize(
    "available, total, degraded, expected",
    [
        (6, 7, 0, 51.8),
        (13, 14, 0, 69.6),
        (9, 16, 0, 29.5),
        (15, 16, 0, 71.9),
    ],
)
def test_range_reliability_is_the_exact_bucket_value(
    available, total, degraded, expected,
):
    """1-dp availability made the range badge 51.7 while its bucket said 51.8."""
    reload_config()
    records = [
        _record(1000.0, available=i < available, degraded=i < degraded)
        for i in range(total)
    ]
    scores = stats_mod.range_scores(records, reliability_records=records)
    bucket = stats_mod._bucket_reliability(available / total, degraded / total)
    assert scores["reliability"] == expected
    assert scores["reliability"] == bucket


def test_card_badge_and_scores_line_share_the_all_check_formula():
    """S1: 2 clean + 1 degraded benchmark + 60 clean health in one cell.

    The badge used all-check availability but benchmark-only quality, so it
    reported 91.7 while the cell line reported 99.6. One all-check list gives
    the same 99.6 to both.
    """
    reload_config()
    rows = [
        _record(1000.0),
        _record(1010.0),
        _record(1020.0, degraded=True),
    ] + [_record(1020.0 + i * 0.001, test_type="health", ttft=900.0) for i in range(60)]
    entry = make_cache_entry(recent_history=rows, uptime_pct=100.0, _scores_version=1)
    key = "Parity::card-s1"
    model_cache[key] = entry
    try:
        buckets = stats_mod.cached_card_buckets(entry)
        badge = stats_mod.cached_range_scores(entry)["reliability"]
        assert badge == 99.6
        assert buckets["scores"][-1]["reliability_score"] == 99.6
        # Persisted R uses the same list.
        assert stats_mod.compute_reliability_score(key) == 99.6
    finally:
        model_cache.pop(key, None)


def test_degraded_health_check_lowers_the_card_line_and_badge():
    """S2: a degraded health check is part of quality, not a free pass.

    The line cell was 87.5 while the benchmark-only badge stayed 100. The
    badge now describes the all-check list (93.8 over the window) and the cell
    line uses the cell's exact 1/2.
    """
    reload_config()
    rows = [
        _record(1000.0),
        _record(1010.0),
        _record(1020.0),
        _record(1000.0, test_type="health", degraded=True),
    ]
    entry = make_cache_entry(recent_history=rows, uptime_pct=100.0, _scores_version=1)
    key = "Parity::card-s2"
    model_cache[key] = entry
    try:
        buckets = stats_mod.cached_card_buckets(entry)
        assert buckets["scores"][0]["reliability_score"] == 87.5, buckets["scores"]
        assert stats_mod.cached_range_scores(entry)["reliability"] == 93.8
        assert stats_mod.compute_reliability_score(key) == 93.8
    finally:
        model_cache.pop(key, None)


def test_single_cell_badge_equals_its_line():
    """When the card window is one cell, badge and line are the same records."""
    reload_config()
    rows = [
        _record(1000.0),
        _record(1000.0),
        _record(1000.0, test_type="health", degraded=True),
        _record(1000.0, test_type="health", degraded=True),
    ]
    entry = make_cache_entry(recent_history=rows, uptime_pct=100.0, _scores_version=1)
    model_cache["Parity::card-one"] = entry
    try:
        buckets = stats_mod.cached_card_buckets(entry)
        assert len(buckets["scores"]) == 1, buckets
        badge = stats_mod.cached_range_scores(entry)["reliability"]
        assert badge == buckets["scores"][0]["reliability_score"] == 87.5
    finally:
        model_cache.pop("Parity::card-one", None)


def test_reliability_trend_uses_the_all_check_list():
    """The R trend must split every final check, not only benchmarks.

    Baseline: 3 clean benchmarks. Recent: 3 clean benchmarks plus 12 degraded
    health checks. Benchmark-only R is stable (100/100); the all-check list
    degrades because quality falls, and that is what the trend must report.
    """
    reload_config()
    baseline = [_record(1000.0 + i) for i in range(3)]
    recent = [_record(2000.0 + i) for i in range(3)]
    health = [
        _record(2000.0 + i * 0.001, test_type="health", degraded=True)
        for i in range(12)
    ]
    benchmarks = baseline + recent
    all_checks = benchmarks + health
    trends = stats_mod.compute_trends(benchmarks, reliability_records=all_checks)
    assert trends["reliability_score"]["direction"] == "degrading"
    # The old benchmark-only call would have reported no change at all.
    bench_only_trend = stats_mod.compute_trends(benchmarks)
    assert bench_only_trend["reliability_score"]["direction"] == "stable"


# ── 51: one per-view field set for RAM, SQL, and the collection ──────────────

@pytest.mark.parametrize("view", ["speed", "consistency", "scores"])
def test_card_view_field_set_is_path_independent(fresh_db, view):
    """SQL attached reliability_score to every card view; RAM only to scores."""
    reload_config()
    key = f"Parity::fields-{view}"
    rows = [
        _record(1000.0 + i, tps=10.0 + i, ttft=100.0 + i,
                consistency_score=70.0 + i, speed_score=60.0 + i)
        for i in range(4)
    ]
    for row in rows:
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, rows)
        ram = stats_mod.build_chart_response(
            key, 1000.0, 2, "card", "benchmark", view, 1003.0,
        )["buckets"][0]
        _install(key, rows[1:])  # oldest cached row is newer than `since` -> SQL
        sql = stats_mod.build_chart_response(
            key, 999.0, 2, "card", "benchmark", view, 1003.0,
        )["buckets"][0]
        assert set(ram) == set(sql), (view, sorted(ram), sorted(sql))
        if view == "scores":
            assert "reliability_score" in ram
        else:
            assert "reliability_score" not in ram, view
    finally:
        model_cache.pop(key, None)


# ── 52: one snap boundary for RAM and SQL ────────────────────────────────────

@pytest.mark.parametrize("k", [1, 2, 7, 10, 100])
def test_cell_index_matches_the_sql_endpoint(k):
    """A timestamp exactly CELL_SNAP below a cell origin belongs to that cell."""
    ts = k - CELL_SNAP
    assert stats_mod._cell_index(ts, 1.0) == k
    # The SQL expression that owns the same grid.
    assert math.floor(ts / 1.0 + CELL_SNAP) == k


def test_cell_index_keeps_the_400s_reachable_boundary_in_the_same_cell(fresh_db):
    """4h/36 buckets = width 400; ts 1759999999.9996 is q = k - 1e-6."""
    reload_config()
    width = 400.0
    ts = 1759999999.9996
    sql_cell = math.floor(ts / width + CELL_SNAP) * width
    assert sql_cell == 1760000000.0
    assert stats_mod._bucket_ts(ts, width) == sql_cell

    key = "Parity::cell-400"
    db.insert_result(key, _record(ts))
    db.commit()
    try:
        sql_bucket = db.query_bucketed_history(key, ts - 1, width, "benchmark", "card", "speed")[0]
        ram_bucket = stats_mod.compute_bucketed_history([_record(ts)], 1, "card", "speed")[0]
        # RAM's one-bucket grid derives width = 1s, so compare the cell function
        # used by the RAM aggregator directly at the SQL width instead.
        assert sql_bucket["bucket_ts"] == sql_cell
        assert stats_mod._cell_index(ts, width) == stats_mod._cell_index(sql_cell, width)
        assert ram_bucket["count"] == 1
    finally:
        model_cache.pop(key, None)


def test_cell_index_fuzz_matches_the_sql_formula():
    """3000 reachable boundaries: the mirrored formula must never disagree.

    The strict `<` and inclusive `<=` rules each failed in the floating-point
    window around the endpoint; only ``floor(q + CELL_SNAP)`` matched the SQL
    expression for every sample.
    """
    import random

    rng = random.Random(20261130)
    spans = [3600.0, 14400.0, 43200.0, 86400.0, 604800.0, 7776000.0]
    for _ in range(3000):
        span = rng.choice(spans)
        buckets = rng.randint(1, 66)
        width = span / buckets
        epoch = rng.choice([1_700_000_000.0, 1_760_000_000.0, 1_790_000_000.0])
        cell = int(epoch / width) + rng.randint(0, buckets)
        # A value within one snap tolerance below/above the cell origin.
        ts = cell * width - rng.choice([0.0, 1e-7, 5e-7, CELL_SNAP, 2 * CELL_SNAP])
        assert stats_mod._cell_index(ts, width) == math.floor(ts / width + CELL_SNAP)

# ── startup / reload: the persisted R trend is the all-check trend ───────────

def _trend_history(now):
    """Chronological benchmark finals with a degrading all-check R tail.

    Six clean benchmarks (three old, three recent) followed by twelve degraded
    health checks: the benchmark-only R trend is stable, the all-check trend is
    degrading. This is the map a restart must persist.
    """
    history = [_record(now - 5000 + i, request_id=f"b-old-{i}") for i in range(3)]
    history += [_record(now - 3000 + i, request_id=f"b-new-{i}") for i in range(3)]
    history += [
        _record(now - 1000 + i, test_type="health", degraded=True, request_id=f"h-{i}")
        for i in range(12)
    ]
    return history


def _expected_trends(history):
    return stats_mod.compute_trends(
        stats_mod.bench_only(history),
        reliability_records=stats_mod.final_checks(history),
    )


def test_startup_persists_the_all_check_r_trend(fresh_db, monkeypatch):
    """The restart computation used a benchmark-only R trend and persisted it."""
    import backend.main as main_mod

    monkeypatch.setattr(db, "write_batcher", None)
    reload_config()
    now = time.time()
    history = _trend_history(now)
    key = "Parity::startup-trend"
    # A real startup has the served window in SQLite, not only in the cache;
    # persist_trends uses that retained-row evidence to distinguish a stale
    # captured map from a reload with no rows.
    for row in history:
        db.insert_result(key, row)
    model_cache[key] = make_cache_entry(recent_history=history, _scores_version=len(history))
    db.upsert_model_state(key, {
        "status": "online", "uptime_pct": 100.0, "total_tests": len(history),
        "total_success": len(history), "first_ts_epoch": history[0]["ts_epoch"],
    })
    db.commit()

    expected = _expected_trends(history)
    benchmark_only = stats_mod.compute_trends(stats_mod.bench_only(history))
    assert expected["reliability_score"]["direction"] == "degrading"
    assert benchmark_only["reliability_score"]["direction"] == "stable"

    try:
        asyncio.run(main_mod._persist_startup_analysis())
        cached = model_cache[key]["trends"]["reliability_score"]
        assert cached == expected["reliability_score"]
        assert cached != benchmark_only["reliability_score"]
        with db._ReadConn() as conn:
            row = conn.execute(
                "SELECT trends_json FROM model_state WHERE model_key = ?", (key,),
            ).fetchone()
        persisted = json.loads(row["trends_json"])
        assert persisted["reliability_score"] == expected["reliability_score"]
        assert persisted["reliability_score"] != benchmark_only["reliability_score"]
    finally:
        model_cache.pop(key, None)


def test_config_reload_persists_the_all_check_r_trend(fresh_db):
    """The retention-window recompute must use the same all-check scope."""
    import backend.state as st

    reload_config()
    key = st.model_registry[0]["id"]
    history = _trend_history(time.time())
    entry = make_cache_entry(recent_history=history, _scores_version=len(history))
    model_cache[key] = entry
    expected = _expected_trends(history)
    try:
        # Force the changed-window branch that recomputes trends on reload.
        st.c.recent_history_seconds += 1
        reload_config()
        assert entry["trends"]["reliability_score"] == expected["reliability_score"]
        assert entry["trends"]["reliability_score"]["direction"] == "degrading"
    finally:
        model_cache.pop(key, None)


# ── modal R at the record cap: counts over the whole range ───────────────────

def _cap_series(total, now):
    """`total` finals, 10 s apart; every row outside the newest 2000 failed."""
    t0 = now - 3000
    failures = max(0, total - 2000)
    return t0, [
        _record(t0 + i * 10.0, available=i >= failures, request_id=f"cap-{i}")
        for i in range(total)
    ]


@pytest.mark.parametrize("total", [2000, 2100, 2600])
def test_modal_r_uses_exact_range_counts_at_the_record_cap(fresh_db, total):
    """2,600 finals scored as their newest 2,000: R 44.2 instead of 100.0."""
    reload_config()
    key = f"Parity::cap-{total}"
    t0, records = _cap_series(total, time.time())
    for rec in records:
        db.insert_result(key, rec)
    db.commit()
    since, until = t0 - 1, t0 + total * 10.0
    counts = db.query_range_reliability(key, since, until)
    assert counts["count"] == total
    assert counts["baseline"]["count"] + counts["recent"]["count"] == total
    assert db.query_range_reliability(key, since)["count"] == total, "open-ended range"
    model_cache[key] = make_cache_entry(
        first_ts_epoch=t0,
        last_benchmark_epoch=records[-1]["ts_epoch"],
        recent_history=[],
        _scores_version=1,
    )
    try:
        body = stats_mod.build_chart_response(
            key, since, 2, "modal", "benchmark", "scores", until,
        )
        exact = stats_mod.compute_range_reliability(records)
        capped = stats_mod.compute_range_reliability(records[-2000:])
        assert body["scores"]["reliability"] == exact
        if total > 2000:
            assert exact != capped, "fixture no longer distinguishes the capped list"
            assert body["scores"]["reliability"] != capped

        # The per-cell line still publishes the exact count for its own cell.
        width = stats_mod._bucket_params(
            records[0]["ts_epoch"], records[-1]["ts_epoch"], 2,
        )[2]
        assert body["buckets"]
        for bucket in body["buckets"]:
            cell = stats_mod._cell_index(bucket["ts"], width)
            cell_records = [
                r for r in records
                if stats_mod._cell_index(r["ts_epoch"], width) == cell
            ]
            expected_cell = stats_mod._bucket_reliability(
                sum(1 for r in cell_records if r["available"]) / len(cell_records),
                sum(1 for r in cell_records if r["degraded"]) / len(cell_records),
            )
            assert bucket["reliability_score"]["avg"] == expected_cell

        # The R trend also describes the full range, not the capped tail.
        full_trend = stats_mod.compute_trends(
            records, reliability_records=records,
        )["reliability_score"]
        assert body["trends"]["reliability_score"] == full_trend

        # RAM holds the same records; it must publish the same values.
        model_cache[key]["recent_history"] = records
        model_cache[key]["_scores_version"] += 1
        ram = stats_mod.build_chart_response(
            key, since, 2, "modal", "benchmark", "scores", until,
        )
        assert ram["scores"]["reliability"] == body["scores"]["reliability"]
        assert ram["trends"]["reliability_score"] == body["trends"]["reliability_score"]
    finally:
        model_cache.pop(key, None)


def test_display_value_never_raises_on_a_finite_huge_value():
    """Finite values above 1.8e307 made the scaled rounding raise OverflowError.

    ``math.floor(n * 10 + 0.5)`` receives inf for a finite ``n >= 1.8e307``,
    while the frontend's ``displayValue`` returned Infinity for the same input.
    The backend now returns the raw finite value (the frontend guard is the
    mirror), and non-finite inputs still pass through unchanged.
    """
    for metric in ("tps", "uptime", "ttft", "raw_p99_itl_ms"):
        for raw in (1e308, -1e308, 1.8e307, -1.8e307, 1.7e308, -1.7e308):
            assert display_value(metric, raw) == raw, (metric, raw)
    # The integer path (dec=0) must not raise either.
    assert display_value("stall_count", 1e308) == 1e308
    assert display_value("stall_count", -1e308) == -1e308
    for raw in (math.inf, -math.inf):
        assert display_value("tps", raw) is raw
    assert math.isnan(display_value("tps", math.nan))


# ── cross-language display contract ─────────────────────────────────────────

# One browser prelude for every executed format.js contract. The modules under
# test import state.js/utils.js, so only the browser globals they touch are
# stubbed; no production formatting rule is copied into the harness.
_FRONTEND_STUBS = r"""
const _storage = new Map();
globalThis.localStorage = {
  getItem: (k) => (_storage.has(k) ? _storage.get(k) : null),
  setItem: (k, v) => { _storage.set(k, String(v)); },
  removeItem: (k) => { _storage.delete(k); },
  clear: () => { _storage.clear(); },
};
globalThis.document = {
  addEventListener() {}, removeEventListener() {}, getElementById() { return null; },
  querySelectorAll() { return []; },
  documentElement: { classList: { toggle() {} } },
};
globalThis.window = {
  innerWidth: 1000, __APP_NAME__: 'test', __LOG_LEVEL__: 3,
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {},
                       addListener() {}, removeListener() {} }),
  addEventListener() {}, removeEventListener() {},
};
globalThis.requestAnimationFrame = (cb) => setTimeout(cb, 0);
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '#123456' });
"""

_DISPLAY_HARNESS = _FRONTEND_STUBS + r"""
const [formatUrl, payload] = process.argv.slice(2);
const { state } = await import(new URL('./state.js', formatUrl).href);
const { displayValue, _tierColor, TIER_TEXT } = await import(formatUrl);
const { table, config } = JSON.parse(payload);
state.colorThresholds = config;
const out = table.map(([metric, value]) => {
  const cls = _tierColor(metric, value);
  const tier = Object.keys(TIER_TEXT).find((k) => TIER_TEXT[k] === cls) ?? null;
  return { metric, value, shown: displayValue(metric, value), tier };
});
console.log(JSON.stringify(out));
"""

# Calls any exported format.js function by name with a JSON argument list, so
# each contract executes the production implementation it names.
_FORMAT_CALLS_HARNESS = _FRONTEND_STUBS + r"""
const [formatUrl, payload] = process.argv.slice(2);
const { calls, config } = JSON.parse(payload);
const { state } = await import(new URL('./state.js', formatUrl).href);
if (config) state.colorThresholds = config;
const F = await import(formatUrl);
const out = calls.map(([name, ...args]) => {
  const fn = F[name];
  if (typeof fn !== 'function') throw new Error(`format.js does not export ${name}`);
  return fn(...args);
});
console.log(JSON.stringify(out));
"""


def _format_in_js(tmp_path, calls, config=None):
    """Execute named format.js exports with JSON arguments; return their outputs."""
    harness = tmp_path / "format_calls.mjs"
    harness.write_text(_FORMAT_CALLS_HARNESS, encoding="utf-8")
    format_url = (
        Path(__file__).resolve().parents[2] / "frontend" / "js" / "format.js"
    ).as_uri()
    stdout = run_node_script(
        harness, args=[format_url, json.dumps({"calls": calls, "config": config})],
    )
    return json.loads(stdout)


def test_frontend_and_backend_display_value_agree(tmp_path):
    """The backend spec drifts from format.js unless a test executes both.

    The harness imports the real ``frontend/js/format.js`` (browser globals
    stubbed exactly like the chart-normalization harness), prints each value
    through ``displayValue`` and its tier through the real colour classifier,
    and the test compares both with ``stats.display_value`` and
    ``stats.tier_idx(..., metric=)``. The table lives here; no JS table is
    copied by hand.
    """
    reload_config()
    table = [
        ["ttft", 999.96], ["ttft", 999.6], ["ttft", 4996.0], ["ttft", 2999.6],
        ["ttft", 0.0], ["ttft", -1.0],
        ["tps", 29.97], ["tps", 29.9], ["tps", 99.96], ["tps", 0.0], ["tps", -0.4],
        ["raw_p99_itl_ms", 0.02], ["raw_p99_itl_ms", 0.4], ["raw_p99_itl_ms", 0.999],
        ["raw_p99_itl_ms", 999.96], ["raw_p99_itl_ms", -0.5],
        ["stall_count", 2.5], ["stall_count", -0.4],
        ["chunk_token_ratio", 1.45], ["effective_itl_tail_ratio", 2.05],
        # Every configured metric that has a display spec is reachable: these
        # four classify tier colours through `tier_idx(..., metric=)` and the
        # critical-metric tooltip, so their boundaries are swept too.
        ["raw_median_itl_ms", 14.96], ["raw_median_itl_ms", 24.96],
        ["raw_median_itl_ms", 999.96], ["raw_median_itl_ms", 0.02],
        ["raw_max_itl_ms", 199.96], ["raw_max_itl_ms", 499.96],
        ["raw_max_itl_ms", 999.96], ["raw_max_itl_ms", 0.4],
        ["burst_arrival_pct", 4.96], ["burst_arrival_pct", 29.96],
        ["burst_arrival_pct", 49.96], ["burst_arrival_pct", 100.0],
        ["chunk_token_cv", 0.096], ["chunk_token_cv", 0.296],
        ["chunk_token_cv", 1.235],
        ["uptime", 99.96], ["uptime", 94.96], ["uptime", 0.0],
    ]
    assert {metric for metric, _ in table} == set(stats_mod._DISPLAY_SPEC), (
        "every display spec needs an executed cross-language boundary case")
    harness = tmp_path / "display_contract.mjs"
    harness.write_text(_DISPLAY_HARNESS)
    format_url = (Path(__file__).resolve().parents[2] / "frontend" / "js" / "format.js").as_uri()
    stdout = run_node_script(
        harness, args=[format_url, json.dumps({"table": table, "config": c.color_thresholds})],
    )
    rows = json.loads(stdout)
    assert len(rows) == len(table)
    tiers = c.color_thresholds["tiers"]
    for row in rows:
        metric, value = row["metric"], row["value"]
        assert row["shown"] == pytest.approx(stats_mod.display_value(metric, value)), (
            metric, value, row,
        )
        cfg = c.color_thresholds[metric]
        idx = stats_mod.tier_idx(
            value, cfg["thresholds"], cfg["higher_is_better"], metric=metric,
        )
        expected = tiers[idx]["color"] if idx >= 0 else None
        assert row["tier"] == expected, (metric, value, row, idx)


# ── 53: bucket rounding is the display rule, not a second rounding ──────────

def test_bucket_value_is_the_tile_number_at_a_unit_boundary(fresh_db, tmp_path):
    """Pre-fix: 999.96 bucketed to 1000.0 and printed "1.00s" beside "999.9ms";
    29.95 bucketed to 29.9 (half-even) and printed "29.9 t/s" beside "30.0 t/s".

    Buckets now round through the field→metric mapping
    (``RESULT_KEY_TO_THRESHOLD``, the same owner ``find_critical_metrics`` uses),
    so the centre and the observed band print the tile's number on the RAM and
    SQL readers alike.
    """
    reload_config()
    key = "Parity::bucket-display"
    rows = [_record(1000.0, tps=29.95, ttft=999.96)]
    for row in rows:
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, rows)
        ram = stats_mod.build_chart_response(
            key, 1000.0, 1, "card", "benchmark", "speed",
        )["buckets"][0]
        _install(key, [])
        sql = stats_mod.build_chart_response(
            key, 999.0, 1, "card", "benchmark", "speed",
        )["buckets"][0]
        for bucket in (ram, sql):
            assert bucket["ttft_ms"] == display_value("ttft", 999.96) == 999.9, bucket
            assert bucket["tps"] == display_value("tps", 29.95) == 30.0, bucket
        out = _format_in_js(tmp_path, [
            ["fmtTTFT", ram["ttft_ms"]], ["fmtTTFT", 999.96],
            ["fmtTps", ram["tps"]], ["fmtTps", 29.95],
            ["fmtTTFT", sql["ttft_ms"]], ["fmtTps", sql["tps"]],
        ])
        assert out[0] == out[1], out
        assert out[2] == out[3], out
        assert out[4] == out[1], out
        assert out[5] == out[3], out
    finally:
        model_cache.pop(key, None)

    key = "Parity::bucket-band"
    band_rows = [
        _record(1000.0, tps=29.95, ttft=999.96),
        _record(1010.0, tps=29.95, ttft=999.96),
    ]
    for row in band_rows:
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, band_rows)
        ram = stats_mod.build_chart_response(
            key, 1000.0, 1, "card", "benchmark", "speed",
        )["buckets"][0]
        _install(key, [])
        sql = stats_mod.build_chart_response(
            key, 999.0, 1, "card", "benchmark", "speed",
        )["buckets"][0]
        calls = []
        for bucket in (ram, sql):
            for edge in ("band_low", "band_high"):
                assert bucket[f"ttft_ms_{edge}"] == display_value("ttft", 999.96) == 999.9, bucket
                assert bucket[f"tps_{edge}"] == display_value("tps", 29.95) == 30.0, bucket
                calls.append(["fmtTTFT", bucket[f"ttft_ms_{edge}"]])
                calls.append(["fmtTps", bucket[f"tps_{edge}"]])
        calls.extend((["fmtTTFT", 999.96], ["fmtTps", 29.95]))
        out = _format_in_js(tmp_path, calls)
        tile = out[-2:]
        for i in range(0, len(out) - 2, 2):
            assert out[i] == tile[0], out
            assert out[i + 1] == tile[1], out
    finally:
        model_cache.pop(key, None)


# ── 54: one display rule for the composite score family ─────────────────────

@pytest.mark.parametrize("field", ["consistency_score", "speed_score"])
def test_composite_score_publishes_one_number_on_every_path(fresh_db, field):
    """A `.x5` composite score printed 50.2 on RAM and the badge, 50.3 on SQL.

    Pre-fix ``_aggregate_modal_bucket`` and ``range_scores`` used Python's
    half-even ``round(…, 1)``, while the SQL reader and the card bucket use
    ``round_bucket_value`` (half-up). The fixture makes the first cell's
    two-record mean exactly 50.25 and the six-record median the same 50.25,
    so one response published a 50.2 range badge beside 50.3 buckets.
    """
    reload_config()
    key = f"Parity::score-round-{field}"
    # First cell: (50.0 + 50.5) / 2 == 50.25 exactly. Far records make the
    # six-record median (three middle values on each side) exactly 50.25 too.
    values = [50.0, 50.5, 50.25, 50.25, 50.25, 50.25]
    stamps = [1000.0, 1010.0, 50_000.0, 50_010.0, 50_020.0, 50_030.0]
    rows = [_record(ts, **{field: value}) for ts, value in zip(stamps, values, strict=True)]
    for row in rows:
        db.insert_result(key, row)
    db.commit()
    try:
        entry = make_cache_entry(
            recent_history=rows, first_ts_epoch=stamps[0], uptime_pct=100.0,
            _scores_version=1,
        )
        model_cache[key] = entry
        expected = stats_mod.round_bucket_value(50.25, field)
        assert expected == 50.3, "the display rule must round .x5 up"

        card = stats_mod.cached_card_buckets(entry)["scores"][0][field]
        badge_key = "consistency" if field == "consistency_score" else "speed"
        badge = stats_mod.cached_range_scores(entry)[badge_key]
        ram = stats_mod.build_chart_response(
            key, 1000.0, 6, "modal", "benchmark", "scores",
        )["buckets"][0][field]["avg"]

        entry["recent_history"] = []
        entry["_scores_version"] += 1
        sql = stats_mod.build_chart_response(
            key, 999.0, 6, "modal", "benchmark", "scores",
        )["buckets"][0][field]["avg"]

        assert (card, ram, sql, badge) == (expected, expected, expected, expected), (
            f"one composite score, four numbers: card={card} ram={ram} "
            f"sql={sql} badge={badge} expected={expected}"
        )
    finally:
        model_cache.pop(key, None)


# ── 54: one executed ms→s contract for the two formatting families ──────────
_MS_S_FORMAT_TABLE = [
    None, 0, 0.0004, 0.02, 0.4, 1, 1.25, 2.45, 29.95, 500,
    999.9, 999.96, 1000, 1000.04, 1234.5, 2999.6, 4996, 59999, 60000, 123456.7,
]


def test_frontend_and_backend_ms_formatters_agree(tmp_path):
    """The notification and dashboard ms/s formatters run on one table.

    Pre-fix the two families had only separate literal tests, and the inner
    ballooned value used Python's half-even ``round`` (1.25 -> "1.2", 29.95 ->
    "29.9") while format.js used ``Math.round`` ("1.3", "30.0"). The table also
    carries the unit boundary (999.96 -> "999.9ms", 1000/1000.04 -> seconds)
    and null.
    """
    calls = []
    expected = []
    for ms in _MS_S_FORMAT_TABLE:
        if ms is not None:
            calls.append(["_fmtMsNumber", ms])
            expected.append(_fmt_ms_number(ms))
            calls.append(["_fmtSeconds", ms / 1000.0])
            expected.append(_fmt_seconds(ms / 1000.0))
        calls.append(["_fmtMs", ms])
        expected.append(_fmt_ttft(ms) or "--")
    out = _format_in_js(tmp_path, calls)
    composed = []
    for call, value in zip(calls, out, strict=True):
        if call[0] == "_fmtMs":
            n, unit = value["n"], value["unit"]
            composed.append(f"{n}{unit}" if unit else n)
        else:
            composed.append(value)
    assert composed == expected, [
        (call, got, want)
        for call, got, want in zip(calls, composed, expected, strict=True)
        if got != want
    ]


def test_price_formatter_never_hides_or_inflates_a_price(tmp_path):
    """A nonzero price stays nonzero, and a sub-$1 price never prints as $1.

    Pre-fix: 0.999 -> "$1.00", 0.015 -> "$0.01" (33% low), 0.00004 and 1e-7
    -> "$0.0000" (a real price rendered as zero), -1 -> "$-1.00".
    """
    table = [
        (None, "--"),
        (0, "$0"),
        (0.006, "$0.006"),
        (0.06, "$0.06"),
        (0.15, "$0.15"),
        (1, "$1.00"),
        (4, "$4.00"),
        (99.9, "$99.90"),
        (100, "$100"),
        (10000, "$10000"),
        (0.5, "$0.50"),
        (0.001, "$0.001"),
        (0.999, "$0.999"),
        (0.015, "$0.015"),
        (0.00004, "$0.00004"),
        (5e-7, "$0.0000005"),
        (1e-7, "$0.0000001"),
        (-1, "--"),
    ]
    out = _format_in_js(tmp_path, [["fmtPrice", value] for value, _ in table])
    failures = [
        (value, got, expected)
        for (value, expected), got in zip(table, out, strict=True)
        if got != expected
    ]
    assert failures == [], failures
    pair = _format_in_js(tmp_path, [
        ["fmtPricePair", 0.15, 4],
        ["fmtPricePair", None, None],
    ])
    assert pair == ["$0.15/$4.00", ""]


def test_tier_scale_prints_through_the_shared_latency_formatter(tmp_path):
    """The TTFT tier legend used a raw threshold/1000; it must use fmtLatency."""
    reload_config()
    boundaries = c.color_thresholds["ttft"]["thresholds"]
    calls = [["tierScaleHTML", "ttft"]] + [["fmtLatency", v] for v in boundaries]
    out = _format_in_js(tmp_path, calls, config=c.color_thresholds)
    html, labels = out[0], out[1:]
    assert html.startswith("<br>")
    for boundary, label in zip(boundaries, labels, strict=True):
        if boundary:
            assert label in html, (boundary, label, html)
    last = max(boundaries)
    assert "\u2265" + labels[boundaries.index(last)] in html, html


# ── R9-04: one precision owner for every critical-metric token ──────────────

_CRITICAL_RECORD = {
    "tps": 47.3,
    "ttft_ms": 4996.0,
    "stall_count": 3,
    "raw_p99_itl_ms": 123.5,
    "raw_median_itl_ms": 18.1,
    "raw_max_itl_ms": 260.0,
    "effective_itl_tail_ratio": 3.04,
    "chunk_token_ratio": 2.04,
    "burst_arrival_pct": 52.3,
    "chunk_token_cv": 1.235,
}

_CRITICAL_HARNESS = _FRONTEND_STUBS + r"""
const [formatUrl, payload] = process.argv.slice(2);
const { record, labels, metrics, config } = JSON.parse(payload);
const { state } = await import(new URL('./state.js', formatUrl).href);
const F = await import(formatUrl);
state.colorThresholds = config;
state.metricLabels = labels;
const html = F.degradedDescHTML({
  ...record, degraded_reason: 'critical_tier', critical_metrics: metrics,
});
console.log(JSON.stringify(html));
"""


def test_notification_token_equals_the_card_tooltip_token(tmp_path):
    """The same critical metric cannot print two numbers on two surfaces.

    Runs the real ``format.js::degradedDescHTML`` for all ten
    ``RESULT_KEY_TO_THRESHOLD`` metrics and requires the notification token to
    equal the tooltip token. Pre-fix: burst "52.3%" vs "52%", CV "1.235" vs
    "1.24". The TPS sweep covers the half steps, where ``toFixed`` and
    ``displayValue`` disagree (50.05 printed "50.0" in the tooltip and "50.1"
    on the tile and in the notification).
    """
    reload_config()
    # ``find_critical_metrics`` publishes threshold metric names, and the card
    # tooltip switches on those names (mapping back to the record field).
    pairs = list(stats_mod.RESULT_KEY_TO_THRESHOLD.items())
    metrics = [name for _, name in pairs]
    harness = tmp_path / "critical_metric_contract.mjs"
    harness.write_text(_CRITICAL_HARNESS)
    format_url = (
        Path(__file__).resolve().parents[2] / "frontend" / "js" / "format.js"
    ).as_uri()

    def tooltip_lines(record, metric_names):
        stdout = run_node_script(
            harness, args=[format_url, json.dumps({
                "record": record,
                "labels": METRIC_LABELS,
                "metrics": metric_names,
                "config": c.color_thresholds,
            })],
        )
        html = json.loads(stdout)
        assert html.startswith("Critical metrics:<br>"), html
        # The tooltip appends its tier dot; the number token precedes it.
        return [
            re.sub(r"<span[^>]*>●</span>", "", line).strip()
            for line in html.split("<br>")[1:]
        ]

    lines = tooltip_lines(_CRITICAL_RECORD, metrics)
    assert len(lines) == len(pairs)
    for (rkey, metric_name), plain in zip(pairs, lines, strict=True):
        assert plain == _fmt_metric_value(
            metric_name, _CRITICAL_RECORD[rkey],
        ), (metric_name, plain)

    for tps in (29.95, 50.05, 100.05, 14.95):
        (plain,) = tooltip_lines({**_CRITICAL_RECORD, "tps": tps}, ["tps"])
        assert plain == _fmt_metric_value("tps", tps), (tps, plain)


def test_estimated_tail_ratio_prints_the_tooltip_marker(tmp_path):
    """An estimated tail ratio must print ``~`` on both surfaces.

    ``effective_itl_tail_ratio_estimated`` is set whenever the effective median
    is below 1 ms, so a Critical tail on a fast/batched provider reaches the
    notification path. The tooltip already prefixes ``~``; the formatter must
    read the same fact instead of printing a bare ``3.0×``.
    """
    reload_config()
    harness = tmp_path / "estimated_tail_contract.mjs"
    harness.write_text(_CRITICAL_HARNESS)
    format_url = (
        Path(__file__).resolve().parents[2] / "frontend" / "js" / "format.js"
    ).as_uri()
    record = {**_CRITICAL_RECORD, "effective_itl_tail_ratio_estimated": True}
    stdout = run_node_script(
        harness, args=[format_url, json.dumps({
            "record": record,
            "labels": METRIC_LABELS,
            "metrics": ["effective_itl_tail_ratio"],
            "config": c.color_thresholds,
        })],
    )
    html = json.loads(stdout)
    line = html.split("<br>")[1]
    plain = re.sub(r"<span[^>]*>●</span>", "", line).strip()
    expected = _fmt_metric_value("effective_itl_tail_ratio", 3.04, estimated=True)
    assert plain == expected, (line, plain, expected)
    assert "~3.0×" in plain
    # No other metric carries the estimate flag, so the marker never leaks.
    assert "~" not in _fmt_metric_value("chunk_token_ratio", 2.04, estimated=True)


def test_estimated_tail_ratio_reaches_the_notification_body(monkeypatch):
    """The record's estimate flag must survive into the scheduled body."""
    import backend.scheduler as sch

    reload_config()
    key = "Parity::estimated-tail"
    model_cache[key] = make_cache_entry(status="degraded")
    captured = []

    async def fake_broadcast(msg, *args, **kwargs):
        return None

    async def fake_dispatch(batch):
        captured.append(batch)

    monkeypatch.setattr(sch.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    monkeypatch.setattr(sch, "_dispatch_notifications", fake_dispatch)
    record = _record(time.time(), degraded=True, tail=3.04)
    record["degraded_reason"] = "critical_tier"
    record["critical_metrics"] = ["effective_itl_tail_ratio"]
    record["effective_itl_tail_ratio_estimated"] = True
    try:
        asyncio.run(sch._broadcast_result(key, record, 100.0, "degraded", "online"))
    finally:
        model_cache.pop(key, None)

    degradation = captured[0][key]["degradation"]
    assert degradation["effective_itl_tail_ratio_estimated"] is True
    labels = [t["label"] for t in c.color_thresholds["tiers"]]
    body = _build_notif_body("degraded", degradation, labels)
    assert "~3.0×" in body, body


def test_critical_metric_display_spec_covers_every_classified_key():
    """Every metric `find_critical_metrics` classifies has a display spec.

    Without a spec the tooltip's dot colour is read from the raw value while
    the li text is rounded, and the notification has no defined precision.
    """
    from backend.stats import _DISPLAY_SPEC

    reload_config()
    missing = [
        name for name in stats_mod.RESULT_KEY_TO_THRESHOLD.values()
        if name not in _DISPLAY_SPEC
    ]
    assert missing == [], f"no display spec for {missing}"


# ── Round 14: axis seconds are scale marks, not measurements ───────────────

def test_compact_axis_seconds_and_time_helpers_never_print_nan(tmp_path):
    """Two production formatters printed the wrong thing.

    ``fmtMsCompactPlain`` delegated to ``_fmtSeconds`` without a cap, so a
    consistency/health axis tick printed ``1.0598s``/``4.0949s`` four times
    over. ``timeAgo('not-a-date')`` printed ``NaNmo ago`` and a future epoch
    printed ``0s ago``. The axis keeps at most two decimals; the measurement
    formatter (``fmtTTFT``) still round-trips all four.
    """
    axis_values = [1000, 1059.8, 1500, 2000, 4094.9, 5999.9, 10000]
    calls = [
        ["fmtMsCompactPlain", 4094.9, 1],
        ["fmtTTFT", 4094.9],
        ["fmtMsCompactPlain", 1059.8, 1],
        ["timeAgo", "not-a-date"],
        ["timeAgo", None],
        ["timeAgo", "2099-01-01T00:00:00Z"],
        ["timeAgo", 9999999999999],
        ["timeAgo", "2020-01-01T00:00:00Z"],
        ["fmtSince", "not-a-date"],
        ["fmtSince", None],
        ["fmtSince", "2099-01-01T00:00:00Z"],
        *[["fmtMsCompactPlain", value, 1] for value in axis_values],
    ]
    out = _format_in_js(tmp_path, calls)

    assert out[0] == "4.09s", out[0]
    assert "4.0949" in out[1], out[1]
    assert out[2] == "1.06s", out[2]
    assert out[3] == "never", out[3]
    assert out[4] == "never", out[4]
    assert out[5] == "just now", out[5]
    assert out[6] == "just now", out[6]
    assert out[7].endswith(" ago") and "NaN" not in out[7], out[7]
    assert out[8] == "" and out[9] == "" and out[10] == "", out[8:11]

    for value, label in zip(axis_values, out[11:], strict=True):
        assert not re.search(r"\.\d{4}s", label), f"axis value {value} printed {label!r}"
        assert re.fullmatch(r"(?:\d+\.\d{2}|\d+)s", label), (value, label)
    assert not any(re.search(r"NaN|Invalid", str(value)) for value in out), out
