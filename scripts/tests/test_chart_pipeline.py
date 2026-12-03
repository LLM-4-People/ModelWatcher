"""Chart pipeline regressions: bucket existence, origin, bounds, pagination.

Each test encodes a proven defect from the round-3 chart audit:

- failure-only buckets were deleted because the view's primary metric was
  absent, erasing outage markers and shortening the x-domain;
- RAM buckets were keyed from the first timestamp while SQL buckets (and the
  cross-type overlay) used the absolute epoch-0 grid;
- the health view's benchmark TTFT overlay ignored ``until``;
- history pages filtered ``ts_epoch < ?`` without an id tiebreak, so rows that
  shared a timestamp were skipped permanently.
"""
import time

import pytest

from backend import db
from backend import stats as stats_mod
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.state import c, model_cache
from backend.stats import (
    build_chart_response,
    build_history_response,
    build_summary_response,
    cached_card_buckets,
    cached_range_scores,
    compute_bucketed_history,
)


def _record(ts, *, test_type="benchmark", available=True, degraded=False,
            tps=50.0, ttft=100.0, consistency_score=None, speed_score=None,
            request_id=None, stall_count=0, tail=2.0):
    record = {
        "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": available,
        "degraded": degraded,
        "tps": tps if available else None,
        "ttft_ms": ttft if available else None,
        "stall_count": stall_count if available else None,
        "effective_itl_tail_ratio": tail if available else None,
    }
    if consistency_score is not None:
        record["consistency_score"] = consistency_score
    if speed_score is not None:
        record["speed_score"] = speed_score
    if request_id is not None:
        record["request_id"] = request_id
    return record


def _install(key, records=(), first_ts=None):
    model_cache[key] = make_cache_entry(
        recent_history=list(records),
        first_ts_epoch=first_ts,
        _scores_version=1,
    )


def _marker_count(bucket):
    """Mirror the frontend marker derivation from the shared fields."""
    return round((1 - bucket["available_rate"]) * bucket["count"])


# ── A: record-bearing buckets survive an absent primary metric ───────────────

def test_health_view_keeps_failure_only_bucket(fresh_db):
    reload_config()
    key = "Chart::health-failure"
    _install(key)
    try:
        db.insert_result(key, _record(1000, test_type="health", available=False,
                                      tps=None, ttft=None, request_id="failed"))
        db.insert_result(key, _record(1200, test_type="health", request_id="ok"))
        db.commit()

        body = build_chart_response(key, 1000, 2, "card", "health", "health", 1200)
        buckets = body["buckets"]

        assert len(buckets) == 2, buckets
        failed = [b for b in buckets if b["count"] == 1 and b["available_rate"] == 0.0]
        assert len(failed) == 1, buckets
        assert failed[0]["ttft_ms"] is None
        assert _marker_count(failed[0]) == 1
        # The retained bucket keeps the x-domain up to the selected range end.
        assert max(b["ts"] for b in buckets) == 1200.0
    finally:
        model_cache.pop(key, None)


@pytest.mark.parametrize("detail", ["card", "modal"])
def test_speed_view_keeps_failed_benchmark_bucket(fresh_db, detail):
    reload_config()
    key = f"Chart::speed-failure-{detail}"
    records = [_record(1000, tps=10.0, ttft=100.0),
               _record(1200, available=False, tps=None, ttft=None)]
    _install(key, records, first_ts=1000.0)
    try:
        body = build_chart_response(key, 1000, 2, detail, "benchmark", "speed", 1200)
        buckets = body["buckets"]

        assert len(buckets) == 2, buckets
        failed = [b for b in buckets if b["count"] == 1 and b["available_rate"] == 0.0]
        assert len(failed) == 1, buckets
        assert failed[0].get("tps") is None
    finally:
        model_cache.pop(key, None)


# ── B: one absolute bucket origin for RAM, SQL, and the overlay ──────────────

def test_absolute_grid_lets_cross_type_ttft_expand_the_right_bucket(fresh_db):
    """t0=1800 and width=1000: 1800 % 1000 = 800.

    The health TTFT at 2850 shares the absolute cell 2000 with the benchmark
    record at 2850. Keying RAM buckets from 1800 instead put that bucket at
    cell 3000, so the overlay missed it and p90 stayed 888 instead of 999.
    """
    reload_config()
    key = "Chart::grid"
    records = [_record(1800, tps=10.0, ttft=888.0),
               _record(2850, tps=20.0, ttft=888.0),
               _record(3750, tps=30.0, ttft=888.0),
               _record(5800, tps=40.0, ttft=888.0)]
    _install(key, records, first_ts=1800.0)
    try:
        db.insert_result(key, _record(2850, test_type="health", ttft=999.0))
        db.commit()

        body = build_chart_response(key, 1800, 4, "card", "benchmark", "speed", 5800)
        highs = [b.get("ttft_ms_band_high") for b in body["buckets"]]

        assert max(v or 0 for v in highs) == 999.0, body["buckets"]
    finally:
        model_cache.pop(key, None)


def test_benchmark_only_failure_cell_creates_a_health_marker(fresh_db):
    """A benchmark failure in a cell with no health record must still mark it."""
    reload_config()
    key = "Chart::marker-cell"
    _install(key)
    try:
        for ts in (1000, 1200):
            db.insert_result(key, _record(ts, test_type="health", ttft=100.0))
        # width=(1200-1000)/5=40 -> absolute cell 1120, health cells are 1000/1200.
        db.insert_result(key, _record(1150, test_type="benchmark", available=False,
                                      tps=None, ttft=None))
        db.commit()

        body = build_chart_response(key, 1000, 5, "card", "health", "health", 1200)
        buckets = body["buckets"]

        assert len(buckets) == 3, buckets
        marker = [b for b in buckets if b.get("ttft_ms") is None]
        assert len(marker) == 1, buckets
        assert marker[0]["count"] == 1
        assert marker[0]["available_rate"] == 0.0
        assert _marker_count(marker[0]) == 1
    finally:
        model_cache.pop(key, None)


# ── B2: bucket identity is an integer cell, not a rounded float ─────────────

@pytest.mark.parametrize("width", [368.875, 294.0, 1000 / 7, 421.5714])
def test_cross_type_health_ttft_lands_in_the_bucket_that_owns_its_cell(fresh_db, width):
    """A rounded RAM bucket start put a SQL cell origin outside its own bucket.

    ``compute_bucketed_history`` rounded ``bucket_ts`` to one decimal while the
    SQL grid (and therefore the cross-type join) used the exact cell origin, so
    a health TTFT could be dropped or attached one cell early. The cells here
    are derived from the computed width, and each health check sits half a cell
    after a benchmark, so its value must be the observed minimum of exactly the
    bucket whose ``[start, start + width)`` contains it.
    """
    reload_config()
    key = f"Chart::drift-{width!r}"
    base = 1_700_000_000.123
    cells = 8
    benchmark_ts = [base + i * width for i in range(cells + 1)]
    health_ts = [base + i * width + width / 2 for i in range(cells)]
    health_ttfts = [50.0 + i for i in range(cells)]
    bench = [_record(ts, tps=10.0, ttft=100.0, request_id=f"b{i}")
             for i, ts in enumerate(benchmark_ts)]
    for ts, ttft in zip(health_ts, health_ttfts, strict=True):
        db.insert_result(key, _record(ts, test_type="health", ttft=ttft))
    db.commit()
    _install(key, bench, first_ts=base)
    try:
        chart_start, _, computed_width = stats_mod._bucket_params(
            min(benchmark_ts), max(benchmark_ts), cells,
        )
        assert computed_width == pytest.approx(width, abs=1e-6)
        buckets = compute_bucketed_history(bench, cells, "modal", "speed")

        # Every cell origin addresses exactly its own bucket. This is the
        # invariant the 0.1s rounding broke.
        for i, bucket in enumerate(buckets):
            origin = chart_start + i * computed_width
            assert stats_mod._containing_bucket(buckets, origin, computed_width) is bucket

        stats_mod._attach_cross_ttft(
            buckets, key, min(benchmark_ts), max(benchmark_ts),
            computed_width, "modal", "health", db,
        )

        by_cell = {stats_mod._cell_index(b["bucket_ts"], computed_width): b for b in buckets}
        for ts, ttft in zip(health_ts, health_ttfts, strict=True):
            cell = stats_mod._cell_index(ts, computed_width)
            bucket = by_cell.get(cell)
            assert bucket is not None, f"no bucket owns cell {cell} (ts={ts})"
            band = bucket["ttft_ms"]
            assert band is not None, f"health TTFT lost for cell {cell}"
            assert band["band_low"] == ttft, (cell, band, ttft)
            assert band["band_low"] <= ttft <= band["band_high"]
    finally:
        model_cache.pop(key, None)


def test_every_bucket_origin_round_trips_through_the_containment_lookup():
    """A bucket must own its own cell for a range of non-integer widths."""
    reload_config()
    for width in (368.875, 294.0, 1000 / 7, 421.5714):
        buckets = [
            {"bucket_ts": (10_000 + i) * width, "ts": (10_000 + i) * width, "count": 1}
            for i in range(12)
        ]
        for i, bucket in enumerate(buckets):
            origin = bucket["bucket_ts"]
            assert stats_mod._containing_bucket(buckets, origin, width) is bucket, (width, i)
            assert stats_mod._cell_index(origin, width) == 10_000 + i


class _CrossBuckets:
    """Minimal DB adapter for the cross-type TTFT join (one query method)."""

    def __init__(self, buckets):
        self._buckets = buckets

    def query_bucketed_history(self, model_key, since, bucket_width, test_type,
                               detail, view, until=None, read=None):
        return self._buckets

    def query_bucketed_health(self, model_key, since, bucket_width, flat=False,
                              until=None, read=None):
        return self._buckets


def test_cross_type_ttft_band_edges_keep_the_display_precision():
    """A merged edge is the observed value at the console's precision.

    The overlay re-rounded the widened band with Python ``round(x, 1)``, so a
    0.25 ms health TTFT published 0.2 while the health view printed 0.25. The
    sub-millisecond signal the display spec preserves must survive the merge in
    both the flat card shape and the nested modal shape.
    """
    reload_config()
    width = 10.0
    start = 1000.0
    cross = [{
        "bucket_ts": start, "ts": start, "ttft_ms": 0.25,
        "ttft_ms_band_low": 0.25, "ttft_ms_band_high": 0.25,
    }]
    card = [{
        "bucket_ts": start, "ts": start, "ttft_ms": 5.0,
        "ttft_ms_band_low": 5.0, "ttft_ms_band_high": 5.0,
    }]
    stats_mod._attach_cross_ttft(
        card, "Chart::subms", start - width, start + width, width,
        "card", "health", _CrossBuckets(cross),
    )
    assert card[0]["ttft_ms_band_low"] == 0.25
    assert card[0]["ttft_ms_band_high"] == 5.0

    cross_modal = [{
        "bucket_ts": start, "ts": start,
        "ttft_ms": {"avg": 0.25, "band_low": 0.25, "band_high": 0.25},
    }]
    modal = [{
        "bucket_ts": start, "ts": start,
        "ttft_ms": {"avg": 5.0, "band_low": 5.0, "band_high": 5.0},
    }]
    stats_mod._attach_cross_ttft(
        modal, "Chart::subms", start - width, start + width, width,
        "modal", "health", _CrossBuckets(cross_modal),
    )
    assert modal[0]["ttft_ms"]["band_low"] == 0.25
    assert modal[0]["ttft_ms"]["band_high"] == 5.0
    assert stats_mod.display_value("ttft_ms", 0.25) == 0.25


def test_overlay_attach_work_is_linear_in_buckets_and_items(monkeypatch):
    """500 markers into 500 buckets is O(buckets x items) with a per-item scan.

    ``_containing_bucket`` walked the whole bucket list for every marker and
    every cross-type TTFT cell. The attach passes now build one cell map, so
    the scan count is linear in the number of buckets plus items.
    """
    reload_config()
    calls = {"cell": 0, "contain": 0}
    real_cell = stats_mod._cell_index
    real_contain = stats_mod._containing_bucket

    def cell(ts, width):
        calls["cell"] += 1
        return real_cell(ts, width)

    def contain(bucket_data, bucket_ts, bucket_width):
        calls["contain"] += 1
        return real_contain(bucket_data, bucket_ts, bucket_width)

    monkeypatch.setattr(stats_mod, "_cell_index", cell)
    monkeypatch.setattr(stats_mod, "_containing_bucket", contain)

    buckets = [
        {"ts": 10_000.0 + i, "bucket_ts": 10_000.0 + i, "count": 1}
        for i in range(500)
    ]
    markers = [
        {"bucket_ts": 10_000.0 + i, "failure_count": 1, "degraded_count": 0}
        for i in range(500)
    ]
    # Two markers in the same new cell must materialise ONE bucket: appended
    # buckets have to enter the lookup map for the rest of the pass.
    markers += [
        {"bucket_ts": 20_000.0, "failure_count": 1, "degraded_count": 0},
        {"bucket_ts": 20_000.0, "failure_count": 1, "degraded_count": 0},
    ]

    stats_mod._attach_markers(buckets, markers, 1.0)
    appended = [b for b in buckets if b.get("bucket_ts") == 20_000.0]
    assert len(appended) == 1, appended
    assert appended[0]["count"] == 2
    assert calls["contain"] == 0, "attach pass must not rescan per item"
    after_markers = calls["cell"]
    assert after_markers <= 4 * (500 + len(markers)), after_markers

    cross = [
        {"bucket_ts": 10_000.0 + i, "ts": 10_000.0 + i,
         "ttft_ms": {"avg": 100.0 + i, "band_low": 100.0 + i, "band_high": 100.0 + i}}
        for i in range(500)
    ]
    stats_mod._attach_cross_ttft(
        buckets, "Chart::linear", 9_000.0, 20_000.0, 1.0, "modal", "benchmark",
        _CrossBuckets(cross),
    )
    assert calls["contain"] == 0
    assert calls["cell"] - after_markers <= 4 * (500 + len(cross))
    assert calls["cell"] <= 4 * (500 + len(markers) + len(cross))


# ── B3: one aggregation policy for card, modal-RAM, and SQL buckets ─────────

def test_bucket_policy_is_identical_across_all_three_paths(fresh_db):
    """Card used a median, modal/SQL a mean, and RAM a P10-P90 band.

    The same skewed cell ([50 x5, 51 x5, 900]) must produce the same centre and
    the same observed min/max band in every path, and the centre must lie
    inside its own band.
    """
    reload_config()
    key = "Chart::one-policy"
    ts = 1_000_000.0
    values = [50.0] * 5 + [51.0] * 5 + [900.0]
    records = [_record(ts, tps=value, ttft=100.0 + value) for value in values]
    for record in records:
        db.insert_result(key, dict(record, request_id=f"r{record['tps']}"))
    db.commit()
    try:
        card_ram = compute_bucketed_history(records, 1, "card", "speed")[0]
        modal_ram = compute_bucketed_history(records, 1, "modal", "speed")[0]["tps"]
        card_sql = db.query_bucketed_history(key, ts - 1, 1.0, "benchmark", "card", "speed")[0]
        modal_sql = db.query_bucketed_history(key, ts - 1, 1.0, "benchmark", "modal", "speed")[0]["tps"]

        expected = round(sum(values) / len(values), 1)
        for centre in (card_ram["tps"], modal_ram["avg"], card_sql["tps"], modal_sql["avg"]):
            assert centre == expected
        for band in (modal_ram, modal_sql):
            assert band["band_low"] == 50.0
            assert band["band_high"] == 900.0
            assert band["band_low"] <= band["avg"] <= band["band_high"]
        assert card_ram["tps_band_low"] == card_sql["tps_band_low"] == 50.0
        assert card_ram["tps_band_high"] == card_sql["tps_band_high"] == 900.0
        assert "band_kind" not in card_ram and "band_kind" not in modal_ram
    finally:
        model_cache.pop(key, None)


@pytest.mark.parametrize(
    "detail, view, modal",
    [("card", "scores", False), ("modal", "speed", True)],
)
def test_bucket_rates_and_reliability_use_exact_counts_on_both_paths(
    fresh_db, detail, view, modal,
):
    """2 available (1 degraded) + 1 failed is R 33.8 on both paths.

    The RAM aggregators rounded ``available_rate``/``degraded_rate`` to 3 dp
    before ``_bucket_reliability`` while SQL fed exact rates, so the same cell
    published R 33.9 or 33.8 depending on which path served it. Reliability is
    now computed from the exact counts on both paths; only the wire rate is
    rounded (once, to 3 dp).
    """
    reload_config()
    key = f"Chart::exact-rates-{detail}"
    ts = 1_000_000.0
    rows = [
        _record(ts, tps=10.0, consistency_score=80.0, speed_score=70.0),
        _record(ts, tps=20.0, degraded=True, consistency_score=80.0, speed_score=70.0),
        _record(ts, available=False, tps=None, ttft=None),
    ]
    for row in rows:
        db.insert_result(key, row)
    db.commit()
    try:
        # RAM: recent_history covers the range.
        _install(key, rows, first_ts=ts)
        ram = build_chart_response(key, ts, 1, detail, "benchmark", view, ts)["buckets"][0]
        # SQL: the cached oldest record is newer than `since`, so history does
        # not cover the range and the response is built from SQLite.
        _install(key, rows[1:], first_ts=ts)
        sql = build_chart_response(key, ts - 1, 1, detail, "benchmark", view, ts)["buckets"][0]

        for bucket in (ram, sql):
            assert bucket["available_rate"] == 0.667, bucket
            assert bucket["degraded_rate"] == 0.333, bucket
            reliability = bucket["reliability_score"]
            if modal:
                reliability = reliability["avg"]
            assert reliability == 33.8, bucket
        assert ram["available_rate"] == sql["available_rate"]
        assert ram["degraded_rate"] == sql["degraded_rate"]
        assert ram["reliability_score"] == sql["reliability_score"]
    finally:
        model_cache.pop(key, None)


def test_modal_bucket_shape_is_identical_on_ram_and_sql_paths(fresh_db):
    """RAM omitted stall_count/effective_itl_tail_ratio; SQL emitted them.

    A modal bucket's field set must not depend on whether its range came from
    recent_history or SQLite, or the chart silently loses series after a range
    change.
    """
    reload_config()
    key = "Chart::modal-shape"
    ts = 2_000_000.0
    rows = [
        _record(ts, tps=10.0 + i, stall_count=i, tail=2.0 + i * 0.5)
        for i in range(3)
    ]
    for row in rows:
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, rows, first_ts=ts)
        ram = build_chart_response(key, ts, 1, "modal", "benchmark", "speed", ts)["buckets"][0]
        _install(key, rows[1:], first_ts=ts)
        sql = build_chart_response(key, ts - 1, 1, "modal", "benchmark", "speed", ts)["buckets"][0]

        assert set(ram) == set(sql), (sorted(ram), sorted(sql))
        for field in ("stall_count", "effective_itl_tail_ratio"):
            assert ram[field] == sql[field], field
            assert ram[field] is not None, field
        assert ram["stall_count"] == {"avg": 1.0, "band_low": 0.0, "band_high": 2.0}
        assert ram["effective_itl_tail_ratio"] == {
            "avg": 2.5, "band_low": 2.0, "band_high": 3.0,
        }
    finally:
        model_cache.pop(key, None)


# ── C: the benchmark TTFT overlay honours the selected range end ─────────────

def test_health_view_benchmark_ttft_respects_until(fresh_db):
    """A benchmark at 1250 sits after until=1200 but in the same 200s cell.

    Without ``until`` it expanded the health bucket's p90 from 50 to 777.
    """
    reload_config()
    key = "Chart::until"
    _install(key)
    try:
        db.insert_result(key, _record(1000, test_type="health", ttft=50.0))
        db.insert_result(key, _record(1200, test_type="health", ttft=50.0))
        db.insert_result(key, _record(1250, test_type="benchmark", tps=10.0, ttft=777.0))
        db.commit()

        body = build_chart_response(key, 1000, 1, "modal", "health", "health", 1200)
        bucket = next(b for b in body["buckets"] if b["ts"] == 1200.0)

        assert bucket["ttft_ms"]["band_high"] == 50.0, body["buckets"]
    finally:
        model_cache.pop(key, None)


def test_health_view_publishes_no_card_window_scores_or_trends(fresh_db, monkeypatch):
    """A range-scoped health response owned no range-scoped scores (round-12 L6).

    The health branch never loads the benchmark records ``range_scores`` /
    ``compute_trends`` need, yet it published ``cached_range_scores(entry)`` and
    the entry's stored trend map - the card window's values, for a different
    range. A modal health request whose ``since`` excludes that window must
    publish the explicit "not computed for this view" pair.
    """
    reload_config()
    key = "Chart::health-scores"
    _install(key, [_record(900_000, tps=50.0, ttft=100.0)], first_ts=1.0)
    model_cache[key]["trends"] = {
        "consistency_score": {"direction": "improving", "change": 1.0,
                              "unit": "score", "data_points": 8},
    }
    monkeypatch.setattr(stats_mod, "cached_range_scores",
                        lambda _entry: {"consistency": 1.0, "speed": 2.0, "reliability": 3.0})
    try:
        db.insert_result(key, _record(1000, test_type="health", tps=None))
        db.insert_result(key, _record(1200, test_type="health", tps=None))
        db.commit()

        body = build_chart_response(key, 1000, 2, "modal", "health", "health", 1200)

        assert body["scores"] is None, body["scores"]
        assert body["trends"] == {}, body["trends"]
    finally:
        model_cache.pop(key, None)


@pytest.mark.parametrize("path", ["ram", "sql"])
@pytest.mark.parametrize("window", ["empty", "health-only"])
def test_modal_benchmark_range_without_benchmarks_publishes_no_card_trends(
        fresh_db, path, window):
    """A benchmark modal range with no rows borrowed the card-window trend map.

    The RAM and SQL branches both fell back to ``entry["trends"]`` when
    ``range_records`` was empty, so a selected range with no benchmark rows
    (an empty window, or a window holding only health checks) published the
    card window's arrows and ``since_ts`` - values describing a different
    range. The range answer is ``{}`` for C/S; the exact in-range counts may
    still contribute the reliability trend alone (with its own ``since_ts``).
    """
    reload_config()
    key = f"Chart::trends-{path}-{window}"
    card_trends = {
        "consistency_score": {"direction": "improving", "change": 1.0,
                              "unit": "pts", "data_points": 8},
        "speed_score": {"direction": "degrading", "change": -2.0,
                        "unit": "pts", "data_points": 8},
        "since_ts": 500.0,
    }
    history = [_record(500, tps=50.0, ttft=100.0)]
    if path == "ram" and window == "health-only":
        history += [_record(1000 + i, test_type="health", tps=None, ttft=90.0)
                    for i in range(5)]
    _install(key, history if path == "ram" else [], first_ts=500.0)
    model_cache[key]["trends"] = dict(card_trends)
    try:
        if path == "sql" and window == "health-only":
            for i in range(5):
                db.insert_result(key, _record(1000 + i, test_type="health",
                                              tps=None, ttft=90.0))
            db.commit()

        body = build_chart_response(key, 1000.0, 4, "modal", "benchmark", "speed", 1200.0)
        trends = body["trends"]

        assert "consistency_score" not in trends, trends
        assert "speed_score" not in trends, trends
        assert trends.get("since_ts") != card_trends["since_ts"], trends
        if window == "empty":
            assert trends == {}, trends
        else:
            # The range has five final checks, enough for the exact R trend.
            assert set(trends) <= {"reliability_score", "since_ts"}, trends
            assert trends["since_ts"] == 1000.0, trends
            assert trends["reliability_score"]["direction"] == "stable", trends
    finally:
        model_cache.pop(key, None)


# ── G: RAM and SQL aggregate on one absolute grid ───────────────────────────

def test_ram_and_sql_share_one_absolute_grid(fresh_db):
    """t0 % 23 == 11; the same 4 records must bucket identically in both paths.

    The old RAM path started at min(ts) and produced counts [3, 1]; SQL's
    absolute FLOOR(ts/23)*23 grid produced [2, 1, 1]. Aligning RAM to epoch 0
    makes the counts, averages, and bands identical.
    """
    reload_config()
    key = "Chart::one-grid"
    t0 = 1_000_005.0
    assert t0 % 23 == 11
    points = [t0, t0 + 11, t0 + 12, t0 + 46]
    tps = [10.0, 20.0, 30.0, 40.0]
    rows = [_record(ts, tps=value, ttft=100.0) for ts, value in zip(points, tps, strict=True)]
    for row in rows:
        db.insert_result(key, row)
    db.commit()
    try:
        # Oldest RAM record == since -> the RAM path is used.
        _install(key, rows, first_ts=t0)
        ram = build_chart_response(key, t0, 2, "modal", "benchmark", "speed", t0 + 46)
        # Oldest RAM record is newer than since -> history does not cover; SQL path.
        _install(key, rows[1:], first_ts=t0)
        sql = build_chart_response(key, t0, 2, "modal", "benchmark", "speed", t0 + 46)

        ram_buckets = ram["buckets"]
        sql_buckets = sql["buckets"]

        assert [b["count"] for b in ram_buckets] == [2, 1, 1]
        assert [b["tps"]["avg"] for b in ram_buckets] == [15.0, 30.0, 40.0]
        assert len(ram_buckets) == len(sql_buckets) == 3
        for ram_b, sql_b in zip(ram_buckets, sql_buckets, strict=True):
            assert ram_b["count"] == sql_b["count"]
            assert ram_b["available_rate"] == sql_b["available_rate"]
            assert ram_b["degraded_rate"] == sql_b["degraded_rate"]
            assert ram_b["ts"] == pytest.approx(sql_b["ts"])
            # One aggregation policy: the centre and the observed band are
            # identical in RAM and SQL for the same records.
            assert ram_b["tps"]["avg"] == pytest.approx(sql_b["tps"]["avg"])
            assert ram_b["tps"]["band_low"] == pytest.approx(sql_b["tps"]["band_low"])
            assert ram_b["tps"]["band_high"] == pytest.approx(sql_b["tps"]["band_high"])
            assert ram_b["ttft_ms"] == pytest.approx(sql_b["ttft_ms"])

        axis = [b["ts"] for b in ram_buckets]
        assert axis == sorted(axis)
        assert all(t0 <= ts <= t0 + 46 for ts in axis)
    finally:
        model_cache.pop(key, None)


def test_ram_keeps_the_oldest_record_when_chart_start_snaps_up(fresh_db):
    """The earliest record must be a member of the cell that owns it.

    ``MIN / width`` is 700 - 5e-7, so ``_bucket_ts`` snaps ``chart_start`` up
    to 700 * width (1.2 s above MIN). The old ``ts < chart_start`` filter then
    dropped the oldest record from the RAM path while SQL kept it, so the same
    range described three records or two depending on where the data lived.
    """
    reload_config()
    key = "Chart::snap-boundary"
    minimum = 1.7e9
    width = minimum / (700 - 5e-7)
    maximum = minimum + 3 * width
    rows = [_record(minimum, tps=10.0),
            _record(minimum + width, tps=20.0),
            _record(maximum, tps=30.0)]

    chart_start, _, bucket_width = stats_mod._bucket_params(minimum, maximum, 3)
    assert chart_start > minimum, "fixture must exercise the snap-up"
    assert stats_mod._cell_index(minimum, bucket_width) == 700

    ram = compute_bucketed_history(rows, 3, "card", "speed")
    assert sum(b["count"] for b in ram) == len(rows), ram
    # The oldest record's cell is present (its bucket also holds the second
    # record when the snap puts them in one cell).
    oldest_cell = stats_mod._cell_index(minimum, bucket_width)
    owner = [b for b in ram if stats_mod._cell_index(b["bucket_ts"], bucket_width) == oldest_cell]
    assert owner and owner[0]["count"] >= 1, ram

    for row in rows:
        db.insert_result(key, row)
    db.commit()
    try:
        sql = db.query_bucketed_history(
            key, minimum, bucket_width, "benchmark", "card", "speed",
        )
        assert sum(b["count"] for b in sql) == len(rows), sql
        assert sum(b["count"] for b in ram) == sum(b["count"] for b in sql)
    finally:
        model_cache.pop(key, None)


def test_every_card_view_carries_the_same_band_fields(fresh_db):
    """One band vocabulary: observed min/max, in every card view, no band_kind."""
    reload_config()
    records = []
    for i in range(5):
        record = _record(1000.0 + i, tps=10.0 + i, ttft=100.0 + i)
        record["raw_p99_itl_ms"] = 20.0 + i
        record["chunk_token_ratio"] = 1.0 + i / 10
        records.append(record)
    entry = make_cache_entry(recent_history=records, _scores_version=1)
    buckets = cached_card_buckets(entry)

    assert set(buckets) == {"shared", "speed", "consistency", "scores"}
    assert len(buckets["shared"]) == 5
    for view in ("speed", "consistency", "scores"):
        assert len(buckets[view]) == len(buckets["shared"])
    for view, fields in (("speed", ("tps", "ttft_ms")), ("consistency", ("raw_p99_itl_ms", "chunk_token_ratio"))):
        for bucket in buckets[view]:
            for field in fields:
                assert field in bucket
                assert field + "_band_low" in bucket
                assert field + "_band_high" in bucket
                assert field + "_p10" not in bucket
                assert field + "_p90" not in bucket
    assert all("band_kind" not in item for item in buckets["shared"])


def test_card_scores_availability_includes_health_checks(fresh_db):
    """The R badge is all-checks scoped; each score bucket must use the same
    scope. Three clean benchmarks plus three failed health checks in the same
    cells gave badge R 25 above a 100-point line.
    """
    reload_config()
    records = [_record(1000.0 + i * 10, tps=50.0, ttft=100.0) for i in range(3)]
    records += [
        _record(1000.0 + i * 10, test_type="health", available=False, tps=None, ttft=None)
        for i in range(3)
    ]
    entry = make_cache_entry(recent_history=records, uptime_pct=50.0, _scores_version=1)
    buckets = cached_card_buckets(entry)
    badge = cached_range_scores(entry)

    # Shared rates (speed/consistency lines) stay benchmark-only.
    assert all(item["available_rate"] == 1.0 for item in buckets["shared"])
    assert all(view["tps"] is not None for view in buckets["speed"])

    # Each cell has 1 clean benchmark + 1 failed health -> 50 % availability.
    assert badge["reliability"] is not None
    assert all(
        view["reliability_score"] == pytest.approx(badge["reliability"])
        for view in buckets["scores"]
    )
    assert all(view["reliability_score"] < 100.0 for view in buckets["scores"])


# ── Scores buckets name the two populations they carry (A7-05) ──────────────

# Epoch aligned to the 60 s bucket width a one-bucket chart of this fixture
# produces, so the benchmark and its checks share one absolute cell.
_T0 = 1_000_020.0


def _scores_population_records():
    """Two clean benchmarks, five failed health checks in the first cell."""
    records = [
        _record(_T0, tps=10.0, consistency_score=80.0, speed_score=85.0),
        _record(_T0 + 60, tps=11.0, consistency_score=81.0, speed_score=86.0),
    ]
    records += [
        _record(_T0 + 10 + i * 10, test_type="health", available=False)
        for i in range(5)
    ]
    return records


def test_scores_bucket_publishes_the_check_population_beside_the_benchmark_count(fresh_db):
    """count 1 / rate 1.0 / R 8.3 mixed two populations in one bucket.

    The scores view plots C/S from the benchmark series and R from every final
    check in the cell. The R population now has its own exact integers, so the
    payload reconciles without repurposing ``count``.
    """
    reload_config()
    key = "Chart::scores-population"
    records = _scores_population_records()
    for record in records:
        db.insert_result(key, record)
    db.commit()
    try:
        _install(key, records, first_ts=_T0)
        ram = build_chart_response(key, _T0, 1, "modal", "benchmark", "scores")["buckets"]
        _install(key, [], first_ts=_T0)
        sql = build_chart_response(key, _T0, 1, "modal", "benchmark", "scores")["buckets"]

        for buckets in (ram, sql):
            bucket = next(b for b in buckets if b.get("check_count") == 6)
            assert bucket["count"] == 1, bucket          # benchmark series
            assert bucket["available_rate"] == 1.0
            assert bucket["degraded_rate"] == 0.0
            assert bucket["check_failure_count"] == 5
            assert bucket["check_degraded_count"] == 0
            assert bucket["reliability_score"]["avg"] == 8.3, bucket
            assert stats_mod._bucket_reliability(
                (bucket["check_count"] - bucket["check_failure_count"])
                / bucket["check_count"],
                bucket["check_degraded_count"] / bucket["check_count"],
            ) == bucket["reliability_score"]["avg"]

        # The card badge is the whole window: 2 of 7 finals available.
        _install(key, records, first_ts=_T0)
        assert cached_range_scores(model_cache[key])["reliability"] == 14.3
    finally:
        model_cache.pop(key, None)


def test_card_scores_publish_r_only_at_benchmark_cells():
    """N2 residual, pinned: the card R line is benchmark-cell-only.

    Benchmarks at 1000/1003 with five failed checks inside the first benchmark
    cell: that cell's R is the all-check 8.3, the second benchmark cell has no
    check and keeps its benchmark-only 100, and a health-only cell is not
    emitted at all.
    """
    reload_config()
    benchmarks = [
        _record(1000.0, tps=10.0, consistency_score=80.0, speed_score=85.0),
        _record(1003.0, tps=11.0, consistency_score=81.0, speed_score=86.0),
    ]
    checks = [
        _record(1000.0 + 0.007 * (i + 1), test_type="health", available=False)
        for i in range(5)
    ]
    entry = make_cache_entry(recent_history=benchmarks + checks, _scores_version=1)
    buckets = cached_card_buckets(entry)

    assert len(buckets["shared"]) == len(buckets["scores"]) == 2
    assert all(item["count"] == 1 for item in buckets["shared"])
    first, second = buckets["scores"]
    assert first["check_count"] == 6, first
    assert first["check_failure_count"] == 5
    assert first["reliability_score"] == 8.3, first
    assert second["check_count"] == 1, second
    assert second["reliability_score"] == 100.0, second


# ── A7-08: exact marker counts above the 3-dp rate's resolution ─────────────

_MARKER_FINALS = 2501


@pytest.mark.parametrize("detail", ["card", "modal"])
@pytest.mark.parametrize("failures, degraded", [(1, 2), (2, 0)])
def test_bucket_marker_counts_are_exact_in_a_large_cell(fresh_db, detail, failures, degraded):
    """1 failure + 2 degraded in 2,501 finals publishes 1.0 / 0.001.

    Reconstructing counts from the published 3-dp rates read 0 failures and 3
    degraded; the integer counts are exact on both paths.
    """
    reload_config()
    key = f"Chart::markers-{detail}-{failures}-{degraded}"
    ts = 1_000_000.0
    records = [
        _record(ts, available=i >= failures, degraded=failures <= i < failures + degraded,
                tps=20.0)
        for i in range(_MARKER_FINALS)
    ]
    for record in records:
        db.insert_result(key, record)
    db.commit()
    try:
        _install(key, records, first_ts=ts)
        ram = build_chart_response(key, ts, 1, detail, "benchmark", "speed", ts)["buckets"][0]
        _install(key, [], first_ts=ts)
        sql = build_chart_response(key, ts - 1, 1, detail, "benchmark", "speed", ts)["buckets"][0]

        for bucket in (ram, sql):
            assert bucket["count"] == _MARKER_FINALS, bucket
            assert bucket["available_rate"] == stats_mod.round_bucket_rate(
                (_MARKER_FINALS - failures) / _MARKER_FINALS
            ), "the published rate is the lossy one"
            assert bucket["failure_count"] == failures, bucket
            assert bucket["degraded_count"] == degraded, bucket
        assert ram["failure_count"] == sql["failure_count"]
        assert ram["degraded_count"] == sql["degraded_count"]
    finally:
        model_cache.pop(key, None)


def test_marker_merge_prefers_the_exact_published_counts():
    """The cross-type merge reconstructed counts from the rounded rate."""
    bucket = {"ts": 1.0, "count": _MARKER_FINALS, "available_rate": 1.0,
              "degraded_rate": 0.001, "failure_count": 1, "degraded_count": 2}
    stats_mod._merge_marker_counts(bucket, failure_count=1, degraded_count=0)
    assert bucket["count"] == _MARKER_FINALS + 1
    assert bucket["failure_count"] == 2, "a rate reconstruction would say 1"
    assert bucket["degraded_count"] == 2
    assert bucket["available_rate"] == pytest.approx((_MARKER_FINALS - 1) / (_MARKER_FINALS + 1))


def test_provider_testing_counts_every_visible_test_type_but_health():
    """A provider whose models only ran audit/probe showed testing: 0.

    The UI's visible rule is ``testing && testing_type !== 'health'``; the
    provider count must use the same rule as the card that shows the pulse.
    """
    reload_config()
    provider = "ChartTesting"
    fixtures = {
        "bench": {"testing_benchmark": True, "testing_health": True},
        "health": {"testing_health": True},
        "audit": {"testing_audit": True},
        "probe": {"testing_probe": True},
    }
    keys = []
    try:
        for suffix, flags in fixtures.items():
            key = f"{provider}::{suffix}"
            model_cache[key] = make_cache_entry(status="online", **flags)
            keys.append(key)
        idle = f"{provider}::idle"
        model_cache[idle] = make_cache_entry(status="online")
        keys.append(idle)

        body = build_summary_response(providers=[provider])
        assert body["providers"][provider]["counts"]["testing"] == 3, body["providers"]
        expected = {"bench": "benchmark", "health": "health",
                    "audit": "audit", "probe": "probe"}
        for suffix, test_type in expected.items():
            assert body[f"{provider}::{suffix}"]["testing_type"] == test_type
            assert body[f"{provider}::{suffix}"]["testing"] is True
        assert body[idle]["testing"] is False
        assert "testing_type" not in body[idle]
    finally:
        for key in keys:
            model_cache.pop(key, None)


# ── J: a cursor requires a time-ordered sort ────────────────────────────────

def test_history_rejects_a_cursor_with_a_non_time_sort(fresh_db):
    """The cursor compares (ts_epoch, id); every other order must be refused.

    ``parse_sort`` puts secondary keys before the id tiebreak, so ``time,-tps``
    pages on a tuple the SQL predicate never compares: rows sharing a timestamp
    are skipped/repeated and ``has_more`` lies. A lone ``before_id`` cannot say
    which side of the page it points to and used to repeat page 1.
    """
    reload_config()
    key = "Chart::cursor-sort"
    _install(key)
    try:
        db.insert_result(key, _record(1000, request_id="a"))
        db.insert_result(key, _record(1100, request_id="b"))
        db.commit()

        composite = {"before": 1100.0, "before_id": 2}
        for sort in ("-tps", "time,-tps", "time,tps"):
            for cursor in ({"before": 1100.0}, composite):
                body = build_history_response(key, limit=10, sort=sort, **cursor)
                assert isinstance(body, tuple), (sort, cursor, body)
                assert body[1] == 400
                assert "time sort" in body[0]["error"]

        body = build_history_response(key, limit=10, before_id=2)
        assert isinstance(body, tuple), body
        assert body[1] == 400
        assert "before" in body[0]["error"]

        # A lone timestamp cursor is still the legacy timestamp-only filter, and
        # both time directions remain valid composite pagination sorts.
        for sort in ("time", "-time"):
            body = build_history_response(key, before=1100.0, limit=10, sort=sort)
            assert isinstance(body, dict), body
            body = build_history_response(key, limit=10, sort=sort, **composite)
            assert isinstance(body, dict), (sort, body)
    finally:
        model_cache.pop(key, None)


# ── M1: the score/trend window is the newest, not the oldest ───────────────

def test_range_trends_describe_the_newest_window(fresh_db):
    """2010 finals: an ascending LIMIT 2000 dropped rows 2001-2010.

    Row 1-10 tps=100, 11-1500 tps=50, 1501-1510 tps=10, 1511-1755 tps=10,
    1756-2000 tps=100, 2001-2010 tps=100. The oldest 2000 then look degrading
    (recent 1501-2000 median 10); the newest 2000 look improving (recent
    1511-2010 median 100). ``since_ts`` is the start of the data behind the
    arrows: the R trend splits every final check in the range (exact counts),
    so it starts at row 1; the C/S benchmark window that the capped fetch
    describes starts at row 11.
    """
    reload_config()
    key = "Chart::window"
    model_cache[key] = make_cache_entry(first_ts_epoch=1.0, _scores_version=1)
    try:
        for i in range(1, 2011):
            if i <= 10 or i >= 1756:
                tps = 100.0
            elif i >= 1501:
                tps = 10.0
            else:
                tps = 50.0
            db.insert_result(key, _record(float(i), tps=tps, consistency_score=tps))
        db.commit()

        body = build_chart_response(key, 1.0, 20, "modal", "benchmark", "speed", 2010.0)
        # The R trend is exact over all 2010 finals, so its data starts at row 1
        # (N3: min of the benchmark and check starts when an R trend exists).
        assert body["trends"]["since_ts"] == 1.0
        assert "reliability_score" in body["trends"]
        assert body["trends"]["consistency_score"]["direction"] == "improving"
    finally:
        model_cache.pop(key, None)


def _walk_history(key, sort, *, since=None, until=None, limit=3):
    """Page a history walk, returning (request_ids, row_ids) in page order."""
    seen, row_ids, before, before_id = [], [], None, None
    for _ in range(20):
        body = build_history_response(
            key, before, limit, "benchmark", since, until, sort, before_id,
        )
        rows = body["history"]
        assert all("row_id" in row for row in rows)
        seen.extend(row["request_id"] for row in rows)
        row_ids.extend(row["row_id"] for row in rows)
        if not body["has_more"]:
            return seen, row_ids
        assert rows, "has_more with an empty page"
        before, before_id = rows[-1]["ts_epoch"], rows[-1]["row_id"]
    pytest.fail("history pagination never terminated")


def test_equal_timestamp_history_paginates_without_skips(fresh_db):
    """7 rows, 5 sharing ts=1000, paginated in both directions."""
    reload_config()
    key = "Chart::pagination"
    _install(key)
    try:
        for i, ts in enumerate((900.0, 900.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0)):
            db.insert_result(key, _record(ts, request_id=f"r{i}"))
        db.commit()

        expected = {f"r{i}" for i in range(7)}
        desc, desc_ids = _walk_history(key, None)
        asc, asc_ids = _walk_history(key, "time")

        assert set(desc) == expected and len(desc) == 7
        assert set(asc) == expected and len(asc) == 7
        assert desc == list(reversed(asc))
        assert len(set(desc_ids)) == 7 and len(set(asc_ids)) == 7
    finally:
        model_cache.pop(key, None)


def test_composite_cursor_keeps_before_since_and_until_together(fresh_db):
    """The cursor must not widen a bounded range."""
    reload_config()
    key = "Chart::pagination-range"
    _install(key)
    try:
        for i, ts in enumerate((900.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1100.0)):
            db.insert_result(key, _record(ts, request_id=f"r{i}"))
        db.commit()

        seen, _ = _walk_history(key, None, since=1000.0, until=1000.0, limit=2)

        assert set(seen) == {"r1", "r2", "r3", "r4", "r5"}
        assert len(seen) == 5
    finally:
        model_cache.pop(key, None)


# ── History ranges: a table window is not a chart window ────────────────────

_RANGE_FIXTURE = [
    {"key": "4h", "label": "4h", "seconds": 4 * 3600},
    {"key": "12h", "label": "12h", "seconds": 12 * 3600},
    {"key": "24h", "label": "24h", "seconds": 24 * 3600},
    {"key": "3d", "label": "3d", "seconds": 3 * 86400},
]


def _range_entry(now, *, last_activity_ago):
    """3 days of data, two benchmarks inside 24h, last activity ``last_activity_ago``."""
    return {
        "first_ts_epoch": now - 3 * 86400,
        "last_benchmark_epoch": now - last_activity_ago,
        "last_health_epoch": now - last_activity_ago,
        "recent_history": [
            {"ts_epoch": now - last_activity_ago, "test_type": "benchmark"},
            {"ts_epoch": now - last_activity_ago - 600, "test_type": "benchmark"},
        ],
        "_scores_version": 1,
    }


def test_history_ranges_do_not_inherit_the_chart_resolution_floor(monkeypatch):
    """Regression: the modal fed one list to chart pills and the history default,
    so the chart floor (4 x benchmark interval) rejected the configured 4h
    mobile history default whenever the interval was 4h or longer."""
    from backend import stats

    now = time.time()
    monkeypatch.setattr(stats.c, "time_ranges", _RANGE_FIXTURE)
    monkeypatch.setattr(stats.c, "benchmark_interval", 4 * 3600)
    monkeypatch.setattr(stats.c, "recent_history_seconds", 2 * 86400)

    recent = _range_entry(now, last_activity_ago=600)
    assert stats._compute_history_ranges_uncached(recent) == ["4h", "12h", "24h", "3d", "max"]

    chart = stats._compute_available_ranges_uncached(recent)
    assert "4h" not in chart and "12h" not in chart, chart
    assert "24h" in chart, chart

    stale = _range_entry(now, last_activity_ago=5 * 3600)
    history = stats._compute_history_ranges_uncached(stale)
    assert "4h" not in history, history
    assert "12h" in history and "24h" in history, history
    assert history[-1] == "max"


def test_history_ranges_are_memoized_independently(monkeypatch):
    """One cache slot per question: the chart answer must never stand in for the
    history answer, and each is reused only for its own version+bucket."""
    from backend import stats

    calls = {"chart": 0, "history": 0}

    def fake_chart(entry):
        calls["chart"] += 1
        return ["24h"]

    def fake_history(entry):
        calls["history"] += 1
        return ["4h"]

    monkeypatch.setattr(stats, "_compute_available_ranges_uncached", fake_chart)
    monkeypatch.setattr(stats, "_compute_history_ranges_uncached", fake_history)
    entry = {"_scores_version": 1}

    assert stats._compute_history_ranges(entry) == ["4h"]
    assert stats._compute_history_ranges(entry) == ["4h"]
    assert calls["history"] == 1
    assert stats._compute_available_ranges(entry) == ["24h"]
    assert stats._compute_available_ranges(entry) == ["24h"]
    assert calls["chart"] == 1, "history calls must not populate the chart cache"
    assert entry["_history_ranges_cache"] == ["4h"]
    assert entry["_ranges_cache"] == ["24h"]

    entry["_scores_version"] = 2
    assert stats._compute_history_ranges(entry) == ["4h"]
    assert calls["history"] == 2, "a new score version must recompute history ranges"


def test_metrics_ships_history_ranges_alongside_available_ranges(monkeypatch):
    """The frontend cannot choose a table window from the chart list alone."""
    from backend import state as st

    monkeypatch.setattr(st.c, "time_ranges", _RANGE_FIXTURE)
    monkeypatch.setattr(st.c, "benchmark_interval", 4 * 3600)
    monkeypatch.setattr(st.c, "recent_history_seconds", 2 * 86400)
    key = "Chart::ranges"
    st.model_cache[key] = make_cache_entry(**_range_entry(time.time(), last_activity_ago=600))
    try:
        body = build_summary_response()
        assert body[key]["history_ranges"] == ["4h", "12h", "24h", "3d", "max"]
        assert "4h" not in body[key]["available_ranges"]
    finally:
        st.model_cache.pop(key, None)


def test_provider_trend_data_points_counts_samples_not_models():
    """`data_points` is a sample count at both levels.

    Two models with 18 samples each must aggregate to 36 (the number of
    observations behind the provider trend), while ``total`` stays the model
    count. Reporting the number of models put two different units under one
    field name.
    """
    from backend import state as st
    from backend.stats import compute_provider_summaries

    trends = {
        "consistency_score": {"direction": "improving", "change": 3.0, "unit": "pts", "data_points": 18},
        "speed_score": {"direction": "stable", "change": 1.0, "unit": "pts", "data_points": 18},
        "reliability_score": {"direction": "degrading", "change": 2.0, "unit": "pts", "data_points": 18},
    }
    keys = ["TrendSum::one", "TrendSum::two"]
    try:
        for key in keys:
            st.model_cache[key] = make_cache_entry(trends=dict(trends))
        summary = compute_provider_summaries(providers=["TrendSum"])["TrendSum"]
        assert summary["total"] == 2
        for name in ("consistency_score", "speed_score", "reliability_score"):
            assert summary["trends"][name]["data_points"] == 36, summary["trends"][name]
    finally:
        for key in keys:
            st.model_cache.pop(key, None)


def test_archived_model_reports_unknown_in_every_metrics_shape(fresh_db):
    """One archive projection: collection, card, modal and history agree.

    The chart builders read the cache entry directly, so an archived model used
    to keep publishing its last live ``error`` status and degradation metadata
    while the collection reported ``unknown``.
    """
    from backend import state as st

    reload_config()
    key = "Chart::archived"
    st.model_cache[key] = make_cache_entry(
        status="error",
        degraded_source="benchmark",
        degraded_since=1799992800.0,
        tps_degraded_since=1799992900.0,
        ttft_degraded_since=1799993000.0,
        last_health_error="connection refused",
        last_test={"success": False, "degraded": True, "error": "boom"},
        first_ts_epoch=1799990000.0,
    )
    st._archived_model_keys[key] = "auto"
    try:
        collection = build_summary_response()[key]
        assert collection["status"] == "unknown"
        assert collection["archived"] is True
        assert collection["archived_by"] == "auto"
        for field in ("health_error", "degraded_source", "degraded_since",
                      "tps_degraded_since", "ttft_degraded_since"):
            assert field not in collection, field

        for detail in ("card", "modal"):
            body = build_chart_response(key, 1799990000.0, 4, detail,
                                        "benchmark", "speed", 1800000000.0)
            assert body["status"] == "unknown", (detail, body["status"])
            assert body["archived"] is True
            assert body["archived_by"] == "auto"
            for field in ("degraded_source", "degraded_since",
                          "tps_degraded_since", "ttft_degraded_since",
                          "health_error"):
                assert field not in body, (detail, field)

        history = build_history_response(key, None, 2, "benchmark")
        assert history["status"] == "unknown"
        assert history["archived"] is True
        assert history["archived_by"] == "auto"
        for field in ("degraded_source", "degraded_since", "health_error"):
            assert field not in history, field
    finally:
        st.model_cache.pop(key, None)
        st._archived_model_keys.pop(key, None)


# ── Memo tags describe the inputs they were computed from ──────────────────


_MEMO_SCENARIOS = (
    "scores",
    "card_buckets",
    "available_ranges",
    "history_ranges",
)


@pytest.mark.parametrize("name", _MEMO_SCENARIOS)
def test_memo_store_cannot_absorb_a_concurrent_version_bump(name, monkeypatch):
    """A bump during the compute must not be tagged onto the stale result.

    All four memos used to read ``_scores_version`` *after* computing, so a
    result recorded while the (worker-thread) rebuild ran bumped the version
    and the stale value was stored under the new tag: the next read served
    pre-write scores as current. The shared helper captures the version before
    the input snapshot and skips the store when it changed.
    """
    import threading

    reload_config()
    now = time.time()
    entry = make_cache_entry(
        _scores_version=1,
        uptime_pct=100.0,
        first_ts_epoch=now - 3 * 86400,
        last_benchmark_epoch=now - 60,
        last_health_epoch=now - 60,
        recent_history=[
            _record(now - 120, tps=10.0, ttft=100.0, consistency_score=40.0, speed_score=50.0),
            _record(now - 60, tps=20.0, ttft=90.0, consistency_score=60.0, speed_score=70.0),
        ],
    )
    if name in ("available_ranges", "history_ranges"):
        monkeypatch.setattr(stats_mod.c, "time_ranges", _RANGE_FIXTURE)
        monkeypatch.setattr(stats_mod.c, "benchmark_interval", 3600)
        monkeypatch.setattr(stats_mod.c, "recent_history_seconds", 2 * 86400)

    spec = {
        "scores": (
            stats_mod.cached_range_scores,
            "range_scores",
            "_cached_scores_version",
            lambda: stats_mod.range_scores(
                stats_mod.bench_only(entry["recent_history"]),
                reliability_records=stats_mod.final_checks(entry["recent_history"])),
        ),
        "card_buckets": (
            stats_mod.cached_card_buckets,
            "compute_bucketed_history",
            "_card_buckets_version",
            lambda: stats_mod._compute_card_buckets(entry),
        ),
        "available_ranges": (
            stats_mod._compute_available_ranges,
            "_compute_available_ranges_uncached",
            "_ranges_version",
            lambda: stats_mod._compute_available_ranges_uncached(entry),
        ),
        "history_ranges": (
            stats_mod._compute_history_ranges,
            "_compute_history_ranges_uncached",
            "_history_ranges_version",
            lambda: stats_mod._compute_history_ranges_uncached(entry),
        ),
    }[name]
    memo, dependency, version_key, fresh = spec

    real = getattr(stats_mod, dependency)
    entered, release = threading.Event(), threading.Event()
    calls = {"n": 0}

    def gated(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert release.wait(10), "test release timed out"
        return real(*args, **kwargs)

    monkeypatch.setattr(stats_mod, dependency, gated)
    result = {}

    def worker():
        result["value"] = memo(entry)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(5), "the memo never reached its computation"
        db._bump_entry_versions(entry)
        release.set()
        thread.join(10)
        assert not thread.is_alive()

        assert entry.get(version_key) != entry["_scores_version"], \
            "the pre-bump computation was published under the new version"

        expected = fresh()
        before = calls["n"]
        second = memo(entry)
        assert calls["n"] > before, "the next read accepted the stale memo"
        assert second == expected
        assert second == result["value"]
    finally:
        release.set()


# ── A7-01: the requested bucket count is the grid on both paths ─────────────

def _shape(bucket):
    """Comparable shape: population, exact markers, bands, check counts, R."""
    out = {
        "ts": round(bucket["ts"], 6),
        "count": bucket["count"],
        "failure_count": bucket.get("failure_count"),
        "degraded_count": bucket.get("degraded_count"),
        "check_count": bucket.get("check_count"),
        "check_failure_count": bucket.get("check_failure_count"),
        "check_degraded_count": bucket.get("check_degraded_count"),
        "reliability_score": (
            None if bucket.get("reliability_score") is None
            else round(bucket["reliability_score"]["avg"], 1)
        ),
    }
    for field in ("tps", "ttft_ms", "raw_p99_itl_ms", "chunk_token_ratio",
                  "stall_count", "effective_itl_tail_ratio"):
        value = bucket.get(field)
        out[field] = None if value is None else (
            round(value["avg"], 1), round(value["band_low"], 1), round(value["band_high"], 1),
        )
    return out


@pytest.mark.parametrize("bench_count,health_count,buckets", [
    (3, 120, 20),   # more buckets than records
    (3, 120, 60),   # the request the RAM path used to ignore entirely
    (6, 0, 6),      # buckets == records
    (6, 0, 2),      # buckets < records
    (1, 0, 20),     # one record
    (0, 0, 20),     # no records
])
def test_requested_bucket_count_is_one_grid(fresh_db, bench_count, health_count, buckets):
    """RAM used to cap the bucket count at the record count; SQL honoured it.

    For buckets > records the RAM path therefore chose a different cell width,
    so ts/count/exact markers/bands/R disagreed with SQL for the same records.
    Both paths must use the requested count; empty cells are omitted by the
    shared filters, not by rewriting the grid.
    """
    reload_config()
    key = f"Chart::grid-{bench_count}-{health_count}-{buckets}"
    t0 = 1_000_000.0
    records = [
        _record(t0 + i * 300, tps=10.0 + i, ttft=100.0 + i,
                consistency_score=80.0, speed_score=70.0)
        for i in range(bench_count)
    ]
    records += [
        _record(t0 + i * 5, test_type="health",
                available=(i % 4 != 0), tps=40.0, ttft=200.0 + i,
                degraded=(i % 9 == 0))
        for i in range(health_count)
    ]
    for row in records:
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, records, first_ts=t0)
        ram = build_chart_response(key, t0, buckets, "modal", "benchmark", "scores", t0 + 1000)
        # Empty history: the range no longer fits RAM, so the same request is
        # served by SQL.
        _install(key, [], first_ts=t0)
        sql = build_chart_response(key, t0, buckets, "modal", "benchmark", "scores", t0 + 1000)

        assert [_shape(b) for b in ram["buckets"]] == [_shape(b) for b in sql["buckets"]]
        # The published range R is the exact all-check value on both paths.
        assert ram["scores"]["reliability"] == sql["scores"]["reliability"]

        if bench_count == 1:
            assert len(ram["buckets"]) == 1
            # The requested grid is 20 cells wide, not min(20, 1) = 1 cell.
            _, _, width = stats_mod._bucket_params(t0, t0, buckets)
            assert width == pytest.approx(0.05)
        if bench_count == 0:
            assert ram["buckets"] == [] and sql["buckets"] == []
    finally:
        model_cache.pop(key, None)


def test_single_model_card_buckets_equal_the_collection(fresh_db):
    """`type=card` and the collection's `card_buckets` are one grid and shape."""
    from backend.state import CARD_BUCKETS

    reload_config()
    key = "Chart::card-parity"
    t0 = 2_000_000.0
    records = [
        _record(t0 + i * 120, tps=20.0 + i,
                available=(i % 5 != 0), degraded=(i % 7 == 0),
                consistency_score=80.0, speed_score=70.0)
        for i in range(40)
    ]
    records += [_record(t0 + i * 3, test_type="health", available=(i % 3 != 0))
                for i in range(80)]
    for row in records:
        db.insert_result(key, row)
    db.commit()
    try:
        _install(key, records, first_ts=t0)
        body = build_chart_response(key, t0, CARD_BUCKETS, "card", "benchmark", "scores", t0 + 5000)
        collection = cached_card_buckets(model_cache[key])
        assert len(body["buckets"]) == len(collection["shared"])
        for single, shared in zip(body["buckets"], collection["shared"], strict=True):
            assert single["ts"] == pytest.approx(shared["ts"])
            assert single["count"] == shared["count"]
            assert single["failure_count"] == shared["failure_count"]
            assert single["degraded_count"] == shared["degraded_count"]
            assert single["available_rate"] == shared["available_rate"]
            assert single["degraded_rate"] == shared["degraded_rate"]
    finally:
        model_cache.pop(key, None)


# ── A7-08 / A7-09 / A3-2: exact counts, health markers, exact R ─────────────

def test_bucket_marker_counts_are_exact_above_2000_finals(fresh_db):
    """2501 finals, 1 failure, 2 degraded: 3-dp rates cannot carry the counts."""
    reload_config()
    key = "Chart::marker-counts"
    t0 = 500_000.0
    for i in range(2501):
        db.insert_result(key, _record(
            t0 + i * 0.001,
            available=(i != 7),
            degraded=(i in (11, 12)),
        ))
    db.commit()
    try:
        _install(key, [], first_ts=t0)
        body = build_chart_response(key, t0, 1, "modal", "benchmark", "scores", t0 + 3)
        buckets = body["buckets"]
        # A 1-bucket request still groups on the absolute cell grid; the final
        # point can sit on the next boundary, so the population is the sum.
        assert sum(b["count"] for b in buckets) == 2501
        assert sum(b["failure_count"] for b in buckets) == 1
        assert sum(b["degraded_count"] for b in buckets) == 2
        assert sum(b["check_failure_count"] for b in buckets) == 1
        assert sum(b["check_degraded_count"] for b in buckets) == 2
        # The rounded rate alone reconstructs 0 failures / 3 degraded.
        assert all(b["available_rate"] == 1.0 for b in buckets)
        # Rate reconstruction says 0 failures; the exact integer says 1.
        assert sum(round((1 - b["available_rate"]) * b["count"]) for b in buckets) == 0
    finally:
        model_cache.pop(key, None)


def test_health_bucket_publishes_degraded_markers(fresh_db):
    """9 clean + 1 degraded health check: count 1, rate 0.1, R 97.5."""
    reload_config()
    key = "Chart::health-degraded"
    t0 = 700_000.0
    # One cell: the finding's fixture is 10 health finals at one timestamp.
    for i in range(10):
        db.insert_result(key, _record(
            t0, test_type="health", available=True,
            degraded=(i == 9), ttft=100.0,
        ))
    db.commit()
    try:
        _install(key, [_record(t0, test_type="health", available=True,
                               degraded=(i == 9), ttft=100.0) for i in range(10)],
                 first_ts=t0)
        body = build_chart_response(key, t0, 1, "card", "health", "health", t0 + 10)
        bucket = body["buckets"][0]
        assert bucket["degraded_count"] == 1
        assert bucket["degraded_rate"] == 0.1
        assert bucket["failure_count"] == 0
        assert bucket["count"] == 10
        assert bucket["ttft_ms"] == 100.0
        modal = build_chart_response(key, t0, 1, "modal", "health", "health", t0 + 10)
        mbucket = modal["buckets"][0]
        assert mbucket["degraded_count"] == 1
        assert mbucket["degraded_rate"] == 0.1
        # R counts the degraded check in its quality term. That value is the
        # card-window badge's, not a range-scoped health response's (round-12
        # L6: the health branch publishes neither scores nor trends).
        assert cached_range_scores(model_cache[key])["reliability"] == pytest.approx(97.5, abs=0.1)
        assert modal["scores"] is None, modal["scores"]
        assert modal["trends"] == {}, modal["trends"]
    finally:
        model_cache.pop(key, None)


def _reference_counts(rows):
    """Independent two-step split over an insertion-ordered row list."""
    ordered = sorted(rows, key=lambda r: r["ts_epoch"])
    n = len(ordered)
    k = max(1, n * 3 // 4)
    baseline = ordered[:k]
    recent = ordered[k:]
    def agg(part):
        return {
            "count": len(part),
            "available": sum(1 for r in part if r["available"]),
            "degraded": sum(1 for r in part if r["degraded"]),
        }
    return {"count": n, "available": agg(ordered)["available"],
            "degraded": agg(ordered)["degraded"],
            "baseline": agg(baseline), "recent": agg(recent)}


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 13, 17, 31, 40])
@pytest.mark.parametrize("tie_group,available_pattern", [
    (1, "alt"),      # unique timestamps
    (7, "alt"),      # every 7 rows share a timestamp
    (1, "none"),     # every final unavailable (all-fail range)
    (3, "degraded"), # ties + degraded
])
def test_exact_range_reliability_matches_the_window_reference(
    fresh_db, n, tie_group, available_pattern,
):
    """The two-step count split equals the row-numbered window result."""
    reload_config()
    key = f"Chart::exact-r-{n}-{tie_group}-{available_pattern}"
    t0 = 900_000.0
    rows = []
    for i in range(n):
        available = False if available_pattern == "none" else i % 3 != 0
        row = _record(
            t0 + (i // tie_group) * 10,
            available=available,
            degraded=(available_pattern == "degraded" and i % 4 == 0),
        )
        rows.append({**row, "available": available})
        db.insert_result(key, row)
    db.commit()
    try:
        counts = db.query_range_reliability(key, t0 - 1)
        expected = _reference_counts(rows)
        assert counts["count"] == expected["count"]
        assert counts["available"] == expected["available"]
        assert counts["degraded"] == expected["degraded"]
        assert counts["baseline"] == expected["baseline"]
        assert counts["recent"] == expected["recent"]
        if n == 1:
            # One final check has no recent window, so the exact R trend has no
            # arrow. This is the pinned choice for the old capped-list fallback:
            # that fallback could not produce a trend either (its recent half
            # was empty), so nothing is lost by dropping it.
            assert counts["recent"]["count"] == 0
            assert stats_mod._reliability_from_counts(counts["recent"], 2) is None
    finally:
        model_cache.pop(key, None)


def test_saturated_modal_range_never_fetches_an_untyped_history(fresh_db, monkeypatch):
    """R is exact from counts; the capped all-check record fetch is gone."""
    reload_config()
    key = "Chart::no-untyped-fetch"
    t0 = 1_500_000.0
    cap = c.history_query_limit
    for i in range(cap + 75):
        db.insert_result(key, _record(t0 + i, tps=10.0 + (i % 7), consistency_score=80.0))
    db.commit()
    calls = []
    real = db.get_model_history

    def spy(model_key, *args, **kwargs):
        calls.append(kwargs.get("test_type"))
        return real(model_key, *args, **kwargs)

    monkeypatch.setattr(db, "get_model_history", spy)
    try:
        _install(key, [], first_ts=t0)
        body = build_chart_response(key, t0, 20, "modal", "benchmark", "speed", t0 + cap + 100)
        assert calls, "the benchmark series still needs its capped fetch"
        assert None not in calls, "a test_type=None history fetch was issued"
        assert body["scores"]["reliability"] == pytest.approx(
            stats_mod._bucket_reliability(1.0, 0.0), abs=0.1,
        )
    finally:
        model_cache.pop(key, None)
