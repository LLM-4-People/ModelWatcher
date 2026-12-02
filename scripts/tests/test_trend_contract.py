"""Trend contract: R's own gate, one threshold rule, and the "Since" start.

Each test encodes a reproduced round-8 defect:

- the reliability trend was gated by the benchmark count even though R is
  scoped to every final check, so 2-4 benchmarks plus 40 health checks lost the
  arrow entirely;
- the provider aggregate rounded the median to an integer *before* deriving the
  direction, so three models whose movement every one of them called stable
  (+4.6, below the 5-point threshold) aggregated to "improving 5";
- ``since_ts`` was the first benchmark while the R data started at the first
  check, so the "Since ..." line preceded the records behind the R arrow.
"""
import time

import pytest

from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.state import c, model_cache
from backend.stats import (
    _median_trend,
    bench_only,
    compute_provider_summaries,
    compute_range_reliability,
    compute_trends,
    entry_trends,
    final_checks,
    ui_trends,
)

T0 = 1_700_000_000.0


def _record(ts, *, test_type="benchmark", available=True, degraded=False,
            tps=100.0, ttft=200.0, consistency_score=80.0, speed_score=85.0):
    return {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": available,
        "success": available,
        "degraded": degraded,
        "tps": tps if available else None,
        "ttft_ms": ttft if available else None,
        "stall_count": 0 if available else None,
        "raw_p99_itl_ms": 20.0 if available else None,
        "chunk_token_ratio": 1.5 if available else None,
        "effective_itl_tail_ratio": 2.0 if available else None,
        "consistency_score": consistency_score,
        "speed_score": speed_score,
    }


def _half_sizes(n):
    split = max(1, int(n * 0.75))
    return split, n - split


def _halves_qualify(n):
    floor = max(2, int(c.min_data_points_trend))
    baseline, recent = _half_sizes(n)
    return n >= c.min_data_points_trend and baseline >= floor and recent >= floor


def _mixed_history(benchmarks, now=T0):
    """``benchmarks`` clean benchmarks, then 40 health checks (25 failing)."""
    records = [_record(now + i * 10) for i in range(benchmarks)]
    records += [
        _record(now + 100 + i * 5, test_type="health", available=i < 15)
        for i in range(40)
    ]
    records.sort(key=lambda r: r["ts_epoch"])
    return records


# ── A7-03: the R trend has its own (all-check) gate ─────────────────────────

@pytest.mark.parametrize("benchmarks", [0, 2, 3, 4, 5])
def test_r_trend_is_gated_by_the_all_check_halves_not_the_benchmark_count(benchmarks):
    """2-4 benchmarks + 40 checks lost the arrow although R's halves qualified.

    R is scoped to every final check (``final_checks``); C/S are benchmark
    windows (``bench_only``). One gate on the benchmark count contradicted R's
    own scope, so the two populations now answer independently.
    """
    reload_config()
    records = _mixed_history(benchmarks)
    bench = bench_only(records)
    checks = final_checks(records)
    trends = compute_trends(bench, reliability_records=checks)

    assert ("reliability_score" in trends) is _halves_qualify(len(checks)), trends
    if "reliability_score" in trends:
        r_trend = trends["reliability_score"]
        assert r_trend["direction"] == "degrading", r_trend
        assert r_trend["unit"] == "pts"
        assert r_trend["data_points"] == _half_sizes(len(checks))[1]

    metric_keys = {"tps", "ttft_ms", "consistency_score", "speed_score", "available"}
    assert bool(metric_keys & set(trends)) is _halves_qualify(len(bench)), trends
    assert ("consistency_score" in trends) is _halves_qualify(len(bench)), trends

    # "Since" is the first record behind the map: the checks start before the
    # benchmarks when there are none, and the benchmarks are first otherwise.
    assert trends["since_ts"] == records[0]["ts_epoch"]


def test_entry_trends_returns_an_r_only_map_for_a_health_only_history():
    """A model with no benchmark at all still has a reliability trend."""
    reload_config()
    checks = [_record(T0 + i * 10, test_type="health", available=i < 6) for i in range(8)]
    entry = make_cache_entry(recent_history=checks, _scores_version=1)
    trends = entry_trends(entry)
    assert set(trends) == {"reliability_score", "since_ts"}, trends
    assert trends["reliability_score"]["direction"] == "degrading"
    assert trends["since_ts"] == T0
    assert ui_trends(trends)["reliability_score"] == trends["reliability_score"]


def test_entry_trends_is_none_only_without_any_record():
    """None means "no data at all"; a too-small window is an empty map."""
    reload_config()
    assert entry_trends(make_cache_entry(recent_history=[])) is None
    one_check = make_cache_entry(
        recent_history=[_record(T0, test_type="health")], _scores_version=1,
    )
    assert entry_trends(one_check) == {}
    one_benchmark = make_cache_entry(
        recent_history=[_record(T0)], _scores_version=1,
    )
    assert entry_trends(one_benchmark) == {}


# ── N3: since_ts follows the data behind the arrow ─────────────────────────

def test_since_ts_is_the_first_check_when_checks_precede_benchmarks():
    reload_config()
    checks = [_record(T0 + i * 10, test_type="health", available=i < 5) for i in range(8)]
    benchmarks = [_record(T0 + 1000 + i * 10) for i in range(10)]
    records = sorted(checks + benchmarks, key=lambda r: r["ts_epoch"])
    trends = compute_trends(bench_only(records), reliability_records=final_checks(records))
    assert "reliability_score" in trends
    assert trends["since_ts"] == T0, "R's data starts at the first check"


def test_since_ts_stays_the_first_benchmark_when_benchmarks_come_first():
    reload_config()
    benchmarks = [_record(T0 + i * 10) for i in range(10)]
    checks = [_record(T0 + 1000 + i * 10, test_type="health", available=i < 5) for i in range(8)]
    records = sorted(benchmarks + checks, key=lambda r: r["ts_epoch"])
    trends = compute_trends(bench_only(records), reliability_records=final_checks(records))
    assert "reliability_score" in trends
    assert trends["since_ts"] == T0, "the benchmark window still starts the map"


def test_a_window_too_small_for_any_trend_has_no_lone_since():
    """"Since ..." describes the arrows; with no trend it must not be emitted."""
    reload_config()
    records = [_record(T0), _record(T0 + 10, test_type="health")]
    trends = compute_trends(bench_only(records), reliability_records=final_checks(records))
    assert trends == {}


# ── A7-04 / N1: one threshold rule for model and provider ──────────────────

def _trend(direction, change, unit="pts"):
    return {"direction": direction, "change": change, "unit": unit, "data_points": 3}


@pytest.mark.parametrize("unit", ["pts", "pp"])
@pytest.mark.parametrize(
    "delta", [4.4, 4.6, 4.9, 5.0, 5.1, -4.4, -4.6, -4.9, -5.0, -5.1],
)
def test_provider_signed_direction_uses_the_configured_threshold(delta, unit):
    """+4.6 from every model is stable, not "improving 5" (A7-04).

    A single model compares its delta with ``_TREND_THRESHOLDS`` (5.0 for the
    score trends); the provider must apply the same rule to the unrounded
    median, never to an integer-rounded copy of it.
    """
    model_direction = "stable" if abs(delta) < 5.0 else (
        "improving" if delta > 0 else "degrading"
    )
    out = _median_trend(
        [_trend(model_direction, delta, unit)] * 3,
        signed=True, metric="consistency_score",
    )
    assert out["direction"] == model_direction, (delta, out)
    assert out["change"] == delta
    assert out["unit"] == unit


def test_provider_signed_median_keeps_a_sub_threshold_majority():
    """2 x +4.9 and 1 x -4.9 is a +4.9 median, still below the threshold."""
    out = _median_trend(
        [_trend("stable", 4.9), _trend("stable", 4.9), _trend("stable", -4.9)],
        signed=True, metric="consistency_score",
    )
    assert out["direction"] == "stable"
    assert out["change"] == 4.9


@pytest.mark.parametrize("changes", [[4.6, 4.6, 4.6], [4.4, 4.6, 4.9]])
def test_provider_magnitude_below_threshold_reads_stable(changes):
    """N1: a 4.6-point mean printed "stable, change 5" after integer rounding."""
    out = _median_trend(
        [_trend("stable", value) for value in changes], signed=False,
        metric="reliability_score",
    )
    assert out["direction"] == "stable", out
    assert out["change"] == round(sum(changes) / len(changes), 1)
    assert out["change"] < 5.0


def test_provider_magnitude_above_threshold_keeps_the_majority_direction():
    out = _median_trend(
        [_trend("improving", 6.0), _trend("improving", 8.0), _trend("degrading", 10.0)],
        signed=False, metric="reliability_score",
    )
    assert out["direction"] == "improving"
    assert out["change"] == 8.0


@pytest.mark.parametrize(
    "directions, distances, expected",
    [
        # Two of three models call the provider stable; the one mover must not
        # set the arrow (pre-fix: "improving 5.3").
        (["stable", "stable", "improving"], [4.9, 4.9, 6.0], "stable"),
        # Three of four improving is a strict majority of every valid model.
        (["improving"] * 3 + ["stable"], [6.0, 6.5, 7.0, 4.0], "improving"),
        # 2/2: no strict majority, the documented stable-at-mean-distance state.
        (["improving", "improving", "degrading", "degrading"],
         [6.0, 6.5, 6.0, 6.5], "stable"),
        # All stable stays stable whatever the mean distance.
        (["stable", "stable"], [6.0, 6.0], "stable"),
        # A 2-improving / 1-degrading / 1-stable set is a plurality, not a
        # majority, and must not read improving.
        (["improving", "improving", "degrading", "stable"],
         [6.0, 6.5, 6.0, 4.0], "stable"),
    ],
)
def test_provider_magnitude_direction_needs_a_majority_of_all_valid_models(
    directions, distances, expected,
):
    """Stable votes are votes: ``improving > valid/2`` or stable.

    The magnitude aggregate counted stable models in the mean but not in the
    vote, so a single mover pulled the whole provider arrow.
    """
    trends = [
        _trend(direction, distance)
        for direction, distance in zip(directions, distances, strict=True)
    ]
    out = _median_trend(trends, signed=False, metric="reliability_score")
    assert out["direction"] == expected, out
    assert out["change"] == round(sum(distances) / len(distances), 1)
    assert out["data_points"] == 3 * len(trends)



def test_provider_direction_equals_a_unanimous_model_direction():
    """Every model says stable (+4.6); the provider arrow must agree."""
    reload_config()
    provider = "TrendContract"
    keys = []
    try:
        for index in range(3):
            key = f"{provider}::m{index}"
            records = [
                _record(T0 + i * 60, consistency_score=80.0 if i < 7 else 84.6)
                for i in range(10)
            ]
            entry = make_cache_entry(recent_history=records, status="online",
                                     _scores_version=1)
            entry["trends"] = entry_trends(entry)
            assert entry["trends"]["consistency_score"] == {
                "direction": "stable", "change": 4.6, "unit": "pts", "data_points": 3,
            }, entry["trends"]
            model_cache[key] = entry
            keys.append(key)

        summary = compute_provider_summaries([provider])[provider]
        aggregate = summary["trends"]["consistency_score"]
        assert aggregate["direction"] == "stable", aggregate
        assert aggregate["change"] == 4.6, aggregate
        assert aggregate["data_points"] == 9, aggregate
    finally:
        for key in keys:
            model_cache.pop(key, None)


def test_r_halves_are_scored_with_the_trend_floor_not_the_scoring_floor():
    """The R trend's windows use ``min_data_points_trend`` exactly once.

    A guard the halves cannot satisfy has to be the only reason a half is
    rejected; pinning the independent values here keeps the trend's arithmetic
    visible rather than inferred from a direction.
    """
    reload_config()
    checks = [_record(T0 + i * 10, test_type="health", available=i < 5) for i in range(8)]
    split = _half_sizes(len(checks))[0]
    baseline, recent = checks[:split], checks[split:]
    expected = compute_range_reliability(
        baseline, min_points=max(2, int(c.min_data_points_trend)),
    )
    entry = make_cache_entry(recent_history=checks, _scores_version=1)
    trend = entry_trends(entry)["reliability_score"]
    assert trend["change"] == round(abs(compute_range_reliability(
        recent, min_points=max(2, int(c.min_data_points_trend)),
    ) - expected), 1)
