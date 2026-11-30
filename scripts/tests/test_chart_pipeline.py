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
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.state import model_cache
from backend.stats import (
    build_chart_response,
    build_history_response,
    build_summary_response,
    cached_card_buckets,
    cached_range_scores,
)


def _record(ts, *, test_type="benchmark", available=True, tps=50.0, ttft=100.0,
            consistency_score=None, request_id=None):
    record = {
        "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": available,
        "degraded": False,
        "tps": tps if available else None,
        "ttft_ms": ttft if available else None,
    }
    if consistency_score is not None:
        record["consistency_score"] = consistency_score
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
        p90s = [b.get("ttft_ms_p90") for b in body["buckets"]]

        assert max(v or 0 for v in p90s) == 999.0, body["buckets"]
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

        assert bucket["ttft_ms"]["p90"] == 50.0, body["buckets"]
    finally:
        model_cache.pop(key, None)


# ── G: RAM and SQL aggregate on one absolute grid ───────────────────────────

def _buckets_for_compare(buckets):
    """Drop the band-provenance label; everything else must match cell-for-cell."""
    return [{k: v for k, v in b.items() if k != "band_kind"} for b in buckets]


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

        ram_buckets = _buckets_for_compare(ram["buckets"])
        sql_buckets = _buckets_for_compare(sql["buckets"])

        assert [b["count"] for b in ram_buckets] == [2, 1, 1]
        assert [b["tps"]["avg"] for b in ram_buckets] == [15.0, 30.0, 40.0]
        assert len(ram_buckets) == len(sql_buckets) == 3
        for ram_b, sql_b in zip(ram_buckets, sql_buckets, strict=True):
            assert ram_b["count"] == sql_b["count"]
            assert ram_b["available_rate"] == sql_b["available_rate"]
            assert ram_b["degraded_rate"] == sql_b["degraded_rate"]
            assert ram_b["ts"] == pytest.approx(sql_b["ts"])
            # Bands are P10-P90 in RAM and min/max in SQL (band_kind says
            # which); the averages and the equal-valued TTFT band must agree.
            assert ram_b["tps"]["avg"] == pytest.approx(sql_b["tps"]["avg"])
            assert ram_b["ttft_ms"] == pytest.approx(sql_b["ttft_ms"])

        axis = [b["ts"] for b in ram_buckets]
        assert axis == sorted(axis)
        assert all(t0 <= ts <= t0 + 46 for ts in axis)
    finally:
        model_cache.pop(key, None)


def test_every_card_view_carries_band_kind(fresh_db):
    """chart-helpers reads s.band_kind; _SHARED_KEYS dropped it (proven None)."""
    reload_config()
    entry = make_cache_entry(
        recent_history=[
            _record(1000.0 + i, tps=10.0 + i, ttft=100.0 + i)
            for i in range(5)
        ],
        _scores_version=1,
    )
    buckets = cached_card_buckets(entry)

    assert set(buckets) == {"shared", "speed", "consistency", "scores"}
    assert len(buckets["shared"]) == 5
    for view in ("speed", "consistency", "scores"):
        assert len(buckets[view]) == len(buckets["shared"])
    assert all(item["band_kind"] == "p10p90" for item in buckets["shared"])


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


# ── J: a cursor requires a time-ordered sort ────────────────────────────────

def test_history_rejects_a_cursor_with_a_non_time_sort(fresh_db):
    reload_config()
    key = "Chart::cursor-sort"
    _install(key)
    try:
        db.insert_result(key, _record(1000, request_id="a"))
        db.insert_result(key, _record(1100, request_id="b"))
        db.commit()

        for cursor in ({"before": 1100.0}, {"before_id": 2}):
            body = build_history_response(key, limit=10, sort="-tps", **cursor)
            assert isinstance(body, tuple), body
            assert body[1] == 400
            assert "time sort" in body[0]["error"]

        # Both time directions remain valid pagination sorts.
        for sort in ("time", "-time"):
            body = build_history_response(key, before=1100.0, limit=10, sort=sort)
            assert isinstance(body, dict), body
    finally:
        model_cache.pop(key, None)


# ── M1: the score/trend window is the newest, not the oldest ───────────────

def test_range_trends_describe_the_newest_window(fresh_db):
    """2010 finals: an ascending LIMIT 2000 dropped rows 2001-2010.

    Row 1-10 tps=100, 11-1500 tps=50, 1501-1510 tps=10, 1511-1755 tps=10,
    1756-2000 tps=100, 2001-2010 tps=100. The oldest 2000 then look degrading
    (recent 1501-2000 median 10); the newest 2000 look improving (recent
    1511-2010 median 100), and since_ts starts at 11, not 1.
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
        assert body["trends"]["since_ts"] == 11.0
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
    assert stats._compute_history_ranges_uncached(recent) == ["4h", "12h", "24h", "3d"]

    chart = stats._compute_available_ranges_uncached(recent)
    assert "4h" not in chart and "12h" not in chart, chart
    assert "24h" in chart, chart

    stale = _range_entry(now, last_activity_ago=5 * 3600)
    history = stats._compute_history_ranges_uncached(stale)
    assert "4h" not in history, history
    assert "12h" in history and "24h" in history, history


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
        assert body[key]["history_ranges"] == ["4h", "12h", "24h", "3d"]
        assert "4h" not in body[key]["available_ranges"]
    finally:
        st.model_cache.pop(key, None)
