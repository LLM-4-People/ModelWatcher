"""Statistical computations: composite scores, trends, and bucketed history aggregation.

All scoring and trend logic lives here. tier_idx() is the single source of
truth for tier resolution - imported by streaming.py, metrics.py, and
notifications.py. API response builders (summary, chart, history) also live
here since they aggregate the same statistical primitives.
"""

import math
import time
from dataclasses import dataclass

import backend.cold_db as cold_db
import backend.state as st
from backend.state import (
    CARD_BUCKETS,
    CHART_VIEWS,
    TEST_AUDIT,
    TEST_BENCHMARK,
    TEST_HEALTH,
    TEST_PROBE,
    WINDOW_TOO_LARGE_ERROR,
    c,
    log,
    normalize_thinking,
    parse_model_key,
)

# ── Helpers ──────────────────────────────────────────────────────────────────

def lightweight_audit(ar: dict | None) -> dict | None:
    """Strip suites from audit result for summary/polling responses.

    Cards only need top-level ``total``/``pass_rate``/``success``/``duration_ms``.
    The cache always stores the full result; this is only removed at the
    /api/metrics collection-response boundary to reduce polling payload.
    The modal lazy-loads full suites with evals via ``/api/audit?model=X``,
    which serves the ``latest`` from model_cache (no DB hit).
    """
    if not ar:
        return None
    if "suites" not in ar:
        return ar
    return {k: v for k, v in ar.items() if k != "suites"}


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def percentile(sorted_vals: list[float], p: float) -> float | None:
    """Compute the p-th percentile (0-100) using linear interpolation.

    Values must be pre-sorted ascending.
    Returns None for empty lists. For single values, returns the value.
    Shared by stats.py and streaming.py.
    """
    if not sorted_vals:
        return None
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    k = (p / 100) * (n - 1)
    lo = int(k)
    hi = lo + 1
    if hi >= n:
        return sorted_vals[lo]
    frac = k - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


# ── Display precision (what is printed is what is classified) ──────────────
#
# The console prints every metric at a fixed precision and classifies that same
# printed number (frontend/js/format.js::displayValue). A raw 999.6 ms printed
# "1000ms" while the tier was read from 999.6, so a notification showed an
# Excellent label above a Good number. This is the single backend owner of "the
# number the console shows": notification text prints it and tier_idx reads it,
# so the printed token and its tier cannot disagree.
_DISPLAY_SPEC = {
    "tps": {"dec": 1},
    "uptime": {"dec": 1},
    # The latency family prints through one spec (milliseconds at 0.1, real
    # sub-millisecond signal, 999.96 pinned below the 1000 ms unit boundary),
    # mirroring format.js::_fmtMs.
    "raw_p99_itl_ms": {"dec": 1, "sub_ms": True, "unit_at": 1000.0},
    "raw_median_itl_ms": {"dec": 1, "sub_ms": True, "unit_at": 1000.0},
    "raw_max_itl_ms": {"dec": 1, "sub_ms": True, "unit_at": 1000.0},
    "ttft": {"dec": 1, "sub_ms": True, "unit_at": 1000.0},
    "chunk_token_ratio": {"dec": 1},
    "effective_itl_tail_ratio": {"dec": 1},
    "stall_count": {"dec": 0},
    # Stored at 1 dp: rounding it to 0 would print 49.9 as "50" and reclassify
    # a Bad result as Critical at the 50 threshold.
    "burst_arrival_pct": {"dec": 1},
    "chunk_token_cv": {"dec": 2},
}


def display_value(metric: str, raw, dec: int | None = None):
    """The number the console prints for ``metric`` (mirror of the frontend).

    Rounding is half-up like JavaScript's ``Math.round`` (Python's built-in
    ``round`` is half-even), so the two implementations print the same token.
    Sub-millisecond ITL/TTFT keep their raw value (0.02 ms is real signal), and
    a value just below a unit boundary is pinned below it instead of printing
    the next unit (999.96 -> 999.9, never "1000.0").
    """
    if raw is None:
        return None
    n = float(raw)
    if not math.isfinite(n):
        return raw
    spec = _DISPLAY_SPEC.get(metric, {})
    digits = spec.get("dec") if dec is None else dec
    if digits is None:
        return n
    if digits == 0:
        return float(math.floor(n + 0.5))
    if spec.get("sub_ms") and n != 0 and abs(n) < 1:
        return n
    scale = 10 ** digits
    scaled = n * scale
    if not math.isfinite(scaled):
        # A finite value too large to scale must pass through unchanged instead
        # of raising OverflowError from math.floor(inf). The frontend's
        # format.js::displayValue carries the matching guard, so both sides
        # print the raw finite value for the same input.
        return n
    rounded = math.floor(scaled + 0.5) / scale
    unit_at = spec.get("unit_at")
    if unit_at is not None and rounded >= unit_at and n < unit_at:
        rounded = unit_at - 1 / scale
    return rounded


# ── Tier resolution (shared by metrics.py + notifications.py) ───────────────

def tier_idx(value: float, thresholds: list, higher_is_better: bool,
             metric: str | None = None) -> int:
    """Return the tier index for a value given thresholds and direction.

    Iterates thresholds; for higher_is_better, the first threshold where
    value >= threshold hits. For lower_is_better, the first where value < threshold.
    Falls through to len(thresholds) - 1 (worst tier) if nothing hits.
    Returns -1 for empty thresholds or None value.

    ``metric`` names the configured metric (the color_thresholds key) and makes
    the predicate read ``display_value`` - the number the console prints. Every
    caller that classifies a configured metric passes it; omitting it means the
    caller has no display spec (a generic threshold list) and the raw value is
    classified unchanged.
    """
    if value is None or not thresholds:
        return -1
    if metric is not None:
        value = display_value(metric, value)
    for i, th in enumerate(thresholds):
        if higher_is_better and value >= th:
            return i
        if not higher_is_better and value < th:
            return i
    return len(thresholds) - 1


def tier_count(color_thresholds: dict | None = None) -> int:
    """Number of configured quality tiers.

    ``color_thresholds.tiers`` is the sole owner of the schema count. Config
    validation requires every metric's threshold list to carry exactly one entry
    per tier, so tier indices and score denominators derive from this count
    instead of a fixed literal or a metric's own list length.
    """
    ct = color_thresholds or c.color_thresholds
    return len(ct.get("tiers", ()))


def tier_continuous_score(value: float, thresholds: list, higher_is_better: bool,
                          count: int, metric: str | None = None) -> float | None:
    """Continuous [0,1] score from piecewise linear interpolation over tier breakpoints.

    1.0 = best possible value, 0.0 = worst possible. Each threshold[i] maps to
    score = 1.0 - i/(count-1) for hib, or 1.0 - (i+1)/(count-1) for lib (since
    lib tier_idx at threshold[i] is i+1), where ``count`` is the configured tier
    count. Values between thresholds are linearly interpolated. Values beyond
    range are clamped.

    ``count`` is the configured tier count from the schema owner; a mismatch
    with the metric's threshold list is a configuration error and raises.

    ``metric`` has the same meaning as in ``tier_idx``: naming the configured
    metric makes the interpolation read ``display_value`` (the printed number),
    so a value that prints onto a boundary scores that boundary's tier.
    Callers scoring an exact count pass no metric and keep the raw value.

    Boundary semantics match tier_idx: >= for hib, < for lib.
    For lower_is_better, a sentinel 0 in the last position (e.g. TTFT
    [1000,3000,5000,10000,0]) means the worst tier has no finite upper bound -
    values at or beyond the second-to-last threshold receive score 0.0.
    """
    if value is None or not thresholds or len(thresholds) < 2:
        return None
    if metric is not None:
        value = display_value(metric, value)

    n = len(thresholds)
    if count != n:
        raise ValueError(f"tier count {count} does not match {n} thresholds")
    denom = count - 1

    def _lerp(lo_score, hi_score, frac):
        return round(lo_score + frac * (hi_score - lo_score), 4)

    if higher_is_better:
        if value >= thresholds[0]:
            return 1.0
        if value < thresholds[-1]:
            return 0.0
        for i in range(n - 1):
            upper = thresholds[i]
            lower = thresholds[i + 1]
            if upper >= value > lower:
                band = upper - lower
                if band == 0:
                    return round(1.0 - i / denom, 4)
                frac = (value - lower) / band
                return _lerp(1.0 - (i + 1) / denom, 1.0 - i / denom, frac)
    else:
        if value < thresholds[0]:
            return 1.0
        has_sentinel = n >= 2 and thresholds[-1] <= 0 < thresholds[-2]
        if has_sentinel:
            if value >= thresholds[-2]:
                return 0.0
            for i in range(n - 2):
                lo_th = thresholds[i]
                hi_th = thresholds[i + 1]
                if lo_th <= value < hi_th:
                    band = hi_th - lo_th
                    if band == 0:
                        return round(1.0 - (i + 1) / denom, 4)
                    frac = (value - lo_th) / band
                    return _lerp(1.0 - (i + 1) / denom, 1.0 - (i + 2) / denom, frac)
        else:
            if value >= thresholds[-1]:
                return 0.0
            for i in range(n - 1):
                lo_th = thresholds[i]
                hi_th = thresholds[i + 1]
                if lo_th <= value < hi_th:
                    band = hi_th - lo_th
                    if band == 0:
                        return round(1.0 - (i + 1) / denom, 4)
                    frac = (value - lo_th) / band
                    return _lerp(1.0 - (i + 1) / denom, 1.0 - (i + 2) / denom, frac)

    return round(1.0 - tier_idx(value, thresholds, higher_is_better) / denom, 4)


# ── Per-test stall position metrics ────────────────────────────────────────

def compute_stall_metrics(raw_itls: list[float], effective_stall_threshold: float,
                          chunk_count: int) -> dict:
    """Compute stall position and clustering metrics from raw ITLs.

    Positions are gap-end positions: gap ``i`` ends at ``(i+1)/n`` of the
    stream, so the final gap reads 100%. ``stall_ratio`` is the share of
    inter-token gaps that were stalls (not a share of generation time).
    Returns dict with: stall_first_pct, stall_last_pct, stall_clusters, stall_ratio.
    """
    if not raw_itls or chunk_count < 2:
        return {"stall_first_pct": None, "stall_last_pct": None,
                "stall_clusters": 0, "stall_ratio": None}

    # Identify stall indices (0-based among ITLs, which = chunk gaps)
    stall_indices = [i for i, itl in enumerate(raw_itls) if itl > effective_stall_threshold]
    stall_count = len(stall_indices)

    if stall_count == 0:
        return {"stall_first_pct": None, "stall_last_pct": None,
                "stall_clusters": 0, "stall_ratio": 0.0}

    # Position percentages: where in the stream stalls occur. Gap i sits between
    # chunk i and chunk i+1, so it ends at (i+1)/n of the stream: a stall in the
    # last gap reads 100% (the help's documented end), and a stall in the first
    # gap of four reads 25%. A single-gap stream is 100% either way.
    total_gaps = len(raw_itls)
    first_pct = round((stall_indices[0] + 1) / total_gaps * 100, 1)
    last_pct = round((stall_indices[-1] + 1) / total_gaps * 100, 1)

    # Clusters: consecutive stall gaps separated by non-stall gaps
    clusters = 1
    for k in range(1, len(stall_indices)):
        if stall_indices[k] != stall_indices[k - 1] + 1:
            clusters += 1

    # Stall ratio: fraction of total gaps that are stalls
    ratio = round(stall_count / total_gaps, 3)

    return {
        "stall_first_pct": first_pct,
        "stall_last_pct": last_pct,
        "stall_clusters": clusters,
        "stall_ratio": ratio,
    }


def empty_stall_metrics() -> dict:
    return {"stall_first_pct": None, "stall_last_pct": None,
            "stall_clusters": 0, "stall_ratio": None}


# ── Composite scores (0-100) ────────────────────────────────────────────────

def _weighted_tier_score(record: dict, metrics_map: dict[str, str],
                         weights: dict[str, float],
                         color_thresholds: dict | None = None) -> float | None:
    """Compute a weighted score from 0-100 using continuous tier interpolation.

    metrics_map: {result_key: threshold_metric_name}
    weights: {result_key: weight}
    Returns None if fewer than 2 components have valid data.
    """
    ct = color_thresholds or c.color_thresholds
    count = tier_count(ct)

    weighted_sum = 0.0
    weight_sum = 0.0
    valid = 0

    for rkey, metric_name in metrics_map.items():
        value = record.get(rkey)
        if value is None:
            continue
        w = weights.get(rkey, 0)
        if w == 0:
            continue
        cfg = ct.get(metric_name, {})
        thresholds = cfg.get("thresholds", [])
        if not thresholds:
            continue
        # No invented default: config validation guarantees the flag on every
        # configured metric, so a missing key is a config defect, not a guess.
        hib = cfg["higher_is_better"]
        # Score the number the tile prints, exactly as tier_idx classifies it.
        score = tier_continuous_score(value, thresholds, hib, count, metric=metric_name)
        if score is None:
            continue
        weighted_sum += w * score
        weight_sum += w
        valid += 1

    if valid < 2:
        return None
    return round(weighted_sum / weight_sum * 100, 1)


_CONSISTENCY_METRICS = {
    "stall_count": "stall_count",
    "effective_itl_tail_ratio": "effective_itl_tail_ratio",
    "chunk_token_ratio": "chunk_token_ratio",
    "burst_arrival_pct": "burst_arrival_pct",
}

_SPEED_METRICS = {
    "ttft_ms": "ttft",
    "tps": "tps",
}


def compute_consistency_score(record: dict, color_thresholds: dict | None = None) -> float | None:
    """Compute consistency score (0-100) for a test result.

    Returns None for failed/degraded results or <2 valid components.
    """
    if not record.get("success") or record.get("degraded"):
        return None
    weights = c.scores_consistency_weights
    score = _weighted_tier_score(record, _CONSISTENCY_METRICS, weights, color_thresholds)
    if score is not None:
        log.debug("consistency: stalls=%s tail=%.2f batch=%.2f burst=%s → %.1f",
                   record.get("stall_count"), record.get("effective_itl_tail_ratio") or 0,
                   record.get("chunk_token_ratio") or 0, record.get("burst_arrival_pct"), score)
    return score


def compute_speed_score(record: dict, color_thresholds: dict | None = None) -> float | None:
    """Compute speed score (0-100) for a test result.

    Returns None for failed results or <2 valid components.
    """
    if not record.get("success"):
        return None
    weights = c.scores_speed_weights
    score = _weighted_tier_score(record, _SPEED_METRICS, weights, color_thresholds)
    if score is not None:
        log.debug("speed: ttft=%.0f tps=%.1f → %.1f",
                   record.get("ttft_ms", 0), record.get("tps", 0), score)
    return score


def _reliability_formula(avail_score: float, quality: float) -> float:
    """Apply the shared reliability formula: avail_score × (avail_w + quality_w × quality) × 100."""
    avail_weight = c.scores_reliability_avail_weight
    quality_weight = c.scores_reliability_quality_weight
    reliability = avail_score * (avail_weight + quality_weight * quality) * 100
    return round(min(max(reliability, 0), 100), 1)


def _availability_rate(records: list[dict]) -> float | None:
    """Exact available/total fraction for exactly these records (None empty).

    Reliability is a continuous interpolation, so the exact ratio is the input;
    the 1-dp percentage used to be fed in and a single cell could publish R 51.7
    on the range badge while the same cell's line said 51.8.
    """
    if not records:
        return None
    return sum(1 for r in records if r.get("available")) / len(records)


def entry_reliability(entry: dict, color_thresholds: dict | None = None) -> float | None:
    """R for one cache entry from its current history.

    The single scalar owner for the write path, the startup analysis, and the
    config refresh. Scope is every final check (``final_checks``): benchmark
    and health, availability and quality from the same list.
    """
    ct = color_thresholds or c.color_thresholds
    history = final_checks(entry.get("recent_history", []))
    if len(history) < c.min_data_points_score:
        return None
    return compute_range_reliability(history, color_thresholds=ct)


def compute_reliability_score(model_key: str, color_thresholds: dict | None = None) -> float | None:
    """Compute reliability score (0-100) for a model from its recent history.

    reliability = avail_score × (avail_w + quality_w × quality) × 100
    where avail_score is continuous interpolation of the exact availability
    share within its tier band and quality = 1 - degradation_rate. Both terms
    describe the same list: every final check (benchmark + health) in the card
    window. The old implementation paired all-check availability with a
    benchmark-only quality, so the score disagreed with its own chart line.

    Delegates the formula to ``entry_reliability`` so this lookup and
    ``refresh_entry_analysis`` cannot compute two different scalars for the
    same entry.
    """
    from backend.state import model_cache
    entry = model_cache.get(model_key)
    if not entry:
        return None

    result = entry_reliability(entry, color_thresholds)
    if result is not None:
        history = final_checks(entry.get("recent_history", []))
        degraded_count = sum(1 for r in history if r.get("degraded"))
        log.debug("reliability: %s avail=%.4f quality=%.3f degraded=%d/%d -> %.1f",
                  model_key, _availability_rate(history), 1 - degraded_count / len(history),
                  degraded_count, len(history), result)
    return result


def compute_range_reliability(records: list[dict], *,
                              color_thresholds: dict | None = None,
                              min_points: int | None = None) -> float | None:
    """Reliability for exactly the record set passed in.

    The caller owns the window (24 h card, selected modal range, one bucket
    cell, one trend half) and passes **every final check** in it: benchmark and
    health, availability and quality from that one list. Availability is the
    exact available/total count, never a rounded percentage, so this function
    and ``_bucket_reliability`` return the same R for the same records.

    ``min_points`` overrides the scoring floor only for trend windows, which
    use the smaller trend minimum (see ``compute_trends``).
    """
    ct = color_thresholds or c.color_thresholds
    floor = c.min_data_points_score if min_points is None else min_points
    rate = _availability_rate(records)
    if len(records) < floor or rate is None:
        return None

    uptime_cfg = ct.get("uptime", {})
    thresholds = uptime_cfg.get("thresholds", [])
    if not thresholds:
        return None
    hib = uptime_cfg["higher_is_better"]
    avail_score = tier_continuous_score(rate * 100, thresholds, hib, tier_count(ct))
    if avail_score is None:
        return None

    degraded_count = sum(1 for r in records if r.get("degraded"))
    quality = 1.0 - (degraded_count / len(records))

    return _reliability_formula(avail_score, quality)


# ── Trends (test-count-based) ───────────────────────────────────────────────

def final_checks(records: list[dict]) -> list[dict]:
    """Every final check (benchmark + health), no retry attempts.

    The R-scope policy: reliability answers "did the endpoint serve usable
    checks", so a clean health check is a success and a degraded health check
    lowers quality exactly like a degraded benchmark. Charts and speed/consistency
    stay benchmark-only through ``bench_only``.
    """
    return [r for r in records if r.get("retry_attempt") is None]


def bench_only(records: list[dict]) -> list[dict]:
    """Filter to benchmark FINAL results only (no health checks, no retries).

    This is the single policy point for everything derived from recent_history:
    scores, trends, and RAM chart buckets must describe the same record set as
    the SQL bucket/history queries, which already filter ``retry_attempt IS NULL``.
    Retry attempts remain available in the raw history table.
    """
    return [
        r for r in records
        if r.get("test_type", "benchmark") == "benchmark"
        and r.get("retry_attempt") is None
    ]

# Record-level metrics only: every name here must be a column of test_results,
# because range queries select exactly this list. ``reliability_score`` is a
# model_state aggregate, not a record field, and never produced a trend.
_TREND_METRICS = [
    "tps", "ttft_ms", "stall_count", "raw_p99_itl_ms",
    "effective_itl_tail_ratio", "chunk_token_ratio",
    "consistency_score", "speed_score",
    "available",
]

# The UI reads only these three score trends (dom.js score badges). Shipping the
# full per-metric trend map was half of the collection payload.
_UI_TREND_METRICS = ("consistency_score", "speed_score", "reliability_score")

_TREND_HIB = {
    "tps": True, "ttft_ms": False, "stall_count": False,
    "raw_p99_itl_ms": False, "effective_itl_tail_ratio": False,
    "chunk_token_ratio": False, "consistency_score": True,
    "speed_score": True, "available": True, "reliability_score": True,
}

_TREND_UNITS = {
    "tps": "t/s", "ttft_ms": "ms", "stall_count": "",
    "raw_p99_itl_ms": "ms", "effective_itl_tail_ratio": "\u00d7",
    "chunk_token_ratio": "\u00d7", "consistency_score": "pts",
    "speed_score": "pts", "available": "pp", "reliability_score": "pts",
}

_TREND_THRESHOLDS = {
    "tps": 5.0, "ttft_ms": 500.0, "stall_count": 1.0,
    "raw_p99_itl_ms": 20.0, "effective_itl_tail_ratio": 0.5,
    "chunk_token_ratio": 0.5, "consistency_score": 5.0,
    "speed_score": 5.0, "available": 5.0, "reliability_score": 5.0,
}

_TREND_BINARY = frozenset({"available"})

# Published precision of each trend metric's ``change``. This is the one owner
# of the precision decision, and it matches the frontend's trendDelta rendering
# (format.js _TREND_UNIT_DECIMALS): pts/pp print one decimal, native ms/t/s/x
# units print two. The direction is computed from the value after this exact
# rounding, never from a more precise copy, so a surface cannot print
# ``improving +5.0`` beside ``stable 5.0`` for the same data. Model and provider
# call the same helper with the metric's entry here, so they cannot diverge.
_TREND_DECIMALS = {
    "tps": 2, "ttft_ms": 2, "stall_count": 2, "raw_p99_itl_ms": 2,
    "effective_itl_tail_ratio": 2, "chunk_token_ratio": 2,
    "consistency_score": 1, "speed_score": 1, "available": 1,
    "reliability_score": 1,
}


def _publish_trend_change(delta: float, threshold: float,
                          decimals: int) -> tuple[float, str]:
    """Round a trend delta once, then classify that exact published value.

    The returned ``change`` and ``direction`` are derived from the same
    number, so the printed magnitude and the arrow always agree: ``stable`` iff
    ``abs(change) < threshold`` at this precision. A delta that rounds onto the
    threshold (``4.95`` at one decimal) is improving/degrading with a printed
    threshold-sized change, not a stable trend printing the same threshold.
    """
    published = round(delta, decimals)
    if abs(published) < threshold:
        return published, "stable"
    return published, ("improving" if published > 0 else "degrading")


def _score_trend_entry(metric: str, baseline: float, recent: float,
                       data_points: int) -> dict:
    """Build one trend entry from the two window values.

    ``change`` is the magnitude; the direction carries the sign (the provider
    aggregation expects that convention for the score trends). Both come from
    ``_publish_trend_change`` at the metric's published precision.
    """
    delta = recent - baseline
    threshold = _TREND_THRESHOLDS.get(metric, 5.0)
    decimals = _TREND_DECIMALS.get(metric, 1)
    change, direction = _publish_trend_change(delta, threshold, decimals)
    return {
        "direction": direction,
        "change": abs(change),
        "unit": _TREND_UNITS.get(metric, ""),
        "data_points": data_points,
    }

# Columns needed by range_scores() + compute_trends(); keeps chart requests from
# SELECT * (which pulled error text and unused metrics for up to 2000 rows).
_RANGE_RECORD_COLUMNS = tuple(dict.fromkeys((
    "ts_epoch", "test_type", "available", "degraded", *_TREND_METRICS,
)))


def _sliding_medianCompare(baseline: list[float], recent: list[float],
                            hib: bool, threshold: float,
                            decimals: int = 2) -> dict | None:
    """Compare medians of baseline (75% window) vs recent (25% window).

    Returns {direction, change} or None if insufficient data. ``change`` is
    sign-aware: positive means improving, negative means degrading, whatever
    the metric's unit. ``higher_is_better`` decides the sign, so a rising TTFT
    (lower-is-better) reports a negative change while a rising TPS reports a
    positive one. The frontend renders the sign from this value.

    ``decimals`` is the metric's published precision (``_TREND_DECIMALS``);
    direction and change are derived from the same rounded number.
    """
    bl_med = _median(baseline)
    rc_med = _median(recent)
    if bl_med is None or rc_med is None:
        return None

    delta = rc_med - bl_med
    if not hib:
        delta = -delta

    change, direction = _publish_trend_change(delta, threshold, decimals)
    return {"direction": direction, "change": change}


def _first_epoch(records: list[dict]) -> float | None:
    """First timestamp of an oldest-first record list (None for an empty list)."""
    if not records:
        return None
    first = records[0]
    return first.get("_ts_epoch") or first.get("ts_epoch")


def compute_trends(records: list[dict], color_thresholds: dict | None = None,
                   *, reliability_records: list[dict] | None = None) -> dict[str, dict]:
    """Compute trend direction and absolute change using 75/25 sliding median.

    Splits records: first 75% = baseline (stable reference), last 25% = recent
    (current state). Compares median of each window per metric.

    ``records`` are benchmark finals (the metric windows). ``reliability_records``
    is the all-check list for the R trend (benchmark + health); the R halves are
    split independently over that list so its share of health checks cannot
    distort the benchmark metric windows. Defaults to ``records`` for callers
    that only have one list. Each list must be oldest-first.

    R is gated by its own (all-check) sample counts, not by the benchmark count:
    C/S describe benchmark windows, R describes every final check, so a model
    with a handful of benchmarks still has a reliability trend when its check
    halves support one. The map may therefore carry ``reliability_score`` alone.

    Returns {metric: {"direction": "improving"|"degrading"|"stable",
                       "change": float, "unit": str, "data_points": int}}
    Plus "since_ts" = start of the records behind the map: the first benchmark,
    or the earlier first check when an R trend is present (its data starts
    there). A map with no trend carries no since_ts.
    """
    min_pts = c.min_data_points_trend
    # The configured minimum applies per window; keep a floor of 2 so a single
    # sample can never masquerade as a trend.
    min_recent = max(2, int(c.min_data_points_trend))
    n = len(records)
    rel_records = records if reliability_records is None else reliability_records

    first_bench = _first_epoch(records)
    first_check = _first_epoch(rel_records)

    trends: dict[str, dict] = {}

    # Reliability is a model_state aggregate, not a test_results column, so it
    # cannot participate in the column-driven loop below (selecting it from
    # test_results raised "no such column"). Its gate is the all-check list, and
    # its halves split that list independently, so the health share cannot
    # distort the benchmark metric windows.
    if len(rel_records) >= min_pts:
        rel_split = max(1, int(len(rel_records) * 0.75))
        bl_r_recs = rel_records[:rel_split]
        rc_r_recs = rel_records[rel_split:]
        bl_r = (
            compute_range_reliability(bl_r_recs, color_thresholds=color_thresholds,
                                      min_points=min_recent)
            if len(bl_r_recs) >= min_recent else None
        )
        rc_r = (
            compute_range_reliability(rc_r_recs, color_thresholds=color_thresholds,
                                      min_points=min_recent)
            if len(rc_r_recs) >= min_recent else None
        )
        if bl_r is not None and rc_r is not None:
            trends["reliability_score"] = _score_trend_entry(
                "reliability_score", bl_r, rc_r, len(rc_r_recs),
            )

    # The "Since ..." line describes the data behind the arrows: an R trend
    # starts at the first check, which can precede the first benchmark.
    if "reliability_score" in trends and first_check is not None:
        stamps = [t for t in (first_bench, first_check) if t is not None]
        since_ts = min(stamps)
    else:
        since_ts = first_bench

    split = max(1, int(n * 0.75))
    baseline_recs = records[:split]
    recent_recs = records[split:]

    if n < min_pts or len(baseline_recs) < min_recent or len(recent_recs) < min_recent:
        # Too few benchmark samples for the metric windows; R (computed above
        # from its own list) may still stand. A lone since_ts with no arrow
        # would render a "Since ..." line under an empty badge, so it is only
        # attached when the map carries a trend.
        if trends and since_ts is not None:
            trends["since_ts"] = since_ts
        return trends

    log.debug("trends: n=%d split=%d/%d since=%s", n, len(baseline_recs), len(recent_recs),
              (since_ts and time.strftime("%Y-%m-%d %H:%M", time.gmtime(since_ts))) or "?")

    for metric in _TREND_METRICS:
        threshold = _TREND_THRESHOLDS.get(metric, 5.0)
        hib = _TREND_HIB.get(metric, True)
        unit = _TREND_UNITS.get(metric, "")

        if metric in _TREND_BINARY:
            bl_vals = [bool(r.get("available")) for r in baseline_recs if r.get("available") is not None]
            rc_vals = [bool(r.get("available")) for r in recent_recs if r.get("available") is not None]
            if not bl_vals or not rc_vals:
                continue
            bl_rate = sum(bl_vals) / len(bl_vals) * 100
            rc_rate = sum(rc_vals) / len(rc_vals) * 100
            trends[metric] = _score_trend_entry(
                metric, bl_rate, rc_rate, len(rc_vals),
            )
            continue

        bl_vals = [r[metric] for r in baseline_recs if r.get(metric) is not None]
        rc_vals = [r[metric] for r in recent_recs if r.get(metric) is not None]
        if len(bl_vals) < min_pts or len(rc_vals) < min_recent:
            continue

        result = _sliding_medianCompare(
            bl_vals, rc_vals, hib, threshold, _TREND_DECIMALS.get(metric, 2),
        )
        if result is None:
            continue

        trends[metric] = {
            "direction": result["direction"],
            "change": result["change"],
            "unit": unit,
            "data_points": len(rc_vals),
        }

    if since_ts is not None:
        trends["since_ts"] = since_ts

    log.debug("trends: computed %d metrics: %s", len({k: v for k, v in trends.items() if k != "since_ts"}),
              ", ".join(f"{k}={v['direction']}" for k, v in sorted(trends.items()) if k != "since_ts"))

    return trends


def entry_trends(entry: dict) -> dict | None:
    """Recompute one cache entry's trends from its own history, or None.

    The metric windows are benchmark finals (``bench_only``); the reliability
    trend splits the all-check list (``final_checks``) so a health check moves
    R without distorting TPS/TTFT. Every recompute site - the write path, the
    startup load, and a retention-window reload - goes through this helper, so
    the persisted R trend can never be benchmark-only at one of them.

    Returns ``None`` when the entry has no record at all (the caller keeps the
    trend map it already had). A model with only health checks returns an
    R-only map when its check halves support a trend, because R's scope is
    every final check; an empty dict is a real answer for a window too small
    to describe.
    """
    history = entry.get("recent_history", [])
    bench = bench_only(history)
    checks = final_checks(history)
    if not bench and not checks:
        return None
    return compute_trends(bench, reliability_records=checks)


def refresh_entry_analysis(entry: dict) -> None:
    """Recompute one entry's score analysis after a score-config change.

    ``config.reload_config()`` is the only writer of ``color_thresholds`` and
    the score weights. The score/card/range memos are keyed by
    ``_scores_version``, which a config edit does not touch, and the persisted
    R/trends are threshold-dependent - so the reload path calls this one owner
    instead of leaving the dashboard on the old config until the next result.

    It bumps the memo version, drops every cached derived answer (scores and
    card buckets), recomputes R through ``entry_reliability``, and replaces the
    trend map only when ``entry_trends`` produces one (a model with no records
    keeps the map it had, exactly like the write path). The recent-history trim
    stays with the caller: this helper answers "same records, new config".
    """
    entry["_scores_version"] = entry.get("_scores_version", 0) + 1
    entry["_cached_scores"] = None
    entry["_cached_scores_version"] = None
    entry["_card_buckets"] = None
    entry["_card_buckets_version"] = None
    entry["reliability_score"] = entry_reliability(entry)
    trends = entry_trends(entry)
    if trends is not None:
        entry["trends"] = trends
    # Publish the two assignments together: a commit point on the write
    # executor must never pair the old score with the new trend map.
    from backend.db import _publish_state_projection
    _publish_state_projection(entry)


# ── Bucketed history aggregation ───────────────────────────────────────────

CARD_VIEW_METRICS = {
    "speed": ["tps", "ttft_ms"],
    "consistency": ["raw_p99_itl_ms", "chunk_token_ratio"],
    "scores": ["consistency_score", "speed_score"],
}


def round_bucket_value(value: float | None, field: str | None = None) -> float | None:
    """Round a bucket aggregate to the console's display precision.

    Shared by the RAM aggregator and the SQL readers so the two paths emit the
    same number for the same records. ``field`` is the bucket's result field
    (``tps``, ``ttft_ms``, ...); the existing ``RESULT_KEY_TO_THRESHOLD`` map
    names the configured metric it prints through, and ``display_value`` then
    owns the rounding - half-up like the frontend, with the latency family's
    sub-millisecond signal and unit-boundary pin. A plain ``round(value, 1)``
    was half-even and printed 999.96 as 1000.0 ("1.00s") beside a tile that
    printed "999.9ms", and 29.95 as 29.9 beside a tile that printed "30.0".

    A field with no classified metric (the composite score pair) still rounds
    at the console's one-decimal precision through the same owner, so it cannot
    fall back to Python's half-even rule.
    """
    if value is None:
        return None
    metric = RESULT_KEY_TO_THRESHOLD.get(field) if field else None
    if metric is not None:
        return display_value(metric, value)
    return display_value(field or "", value, 1)


def round_bucket_rate(value: float | None) -> float | None:
    """Round a published bucket availability/degradation rate to 3 decimals.

    Only the emitted rate is rounded. Reliability is derived from the exact
    counts on both the RAM and SQL paths, so rounding the rate before the score
    formula (as the RAM path used to) shifted R by a tenth of a point and made
    the two paths disagree for the same records. The exact marker counts ship
    beside the rate (see ``_publish_exact_counts``): a 3-dp ratio cannot carry a
    count once a cell holds more than 2000 finals.
    """
    return None if value is None else round(value, 3)


def _publish_exact_counts(bucket: dict, available_rate: float | None,
                          degraded_rate: float | None) -> None:
    """Give a SQL bucket the exact integer marker counts beside its rates.

    Pass the reader's **exact** (pre-rounding) rates. The native
    ``failure_count``/``degraded_count`` fields win when the reader provides
    them; otherwise the count is recovered from ``available / count``, which is
    lossless for any realistic cell. The published 3-dp rate is never the
    source - it is the rounded value this function exists to compensate for.
    """
    count = int(bucket.get("count") or 0)
    if count <= 0:
        return
    if bucket.get("failure_count") is None and available_rate is not None:
        bucket["failure_count"] = count - round(available_rate * count)
    if bucket.get("degraded_count") is None and degraded_rate is not None:
        bucket["degraded_count"] = round(degraded_rate * count)


def _bucket_stats(vals: list[float], field: str) -> dict | None:
    """Centre and observed band for one metric in one time cell.

    One aggregation policy for every bucketed chart path - card sparkline,
    modal RAM buckets, and the SQL long-range queries: the arithmetic mean is
    the plotted centre and the observed minimum/maximum are the band. The
    card path used a median while the modal and SQL paths used a mean, so the
    same records quoted two different TPS values for the same interval and a
    batch-response outlier could plot above the top of its own band.

    ``field`` selects the display spec (``round_bucket_value``). Centre and both
    bands use that one rule, so a band edge cannot print a number the tile never
    shows. ``None`` for an empty list.
    """
    if not vals:
        return None
    return {
        "avg": round_bucket_value(_mean(vals), field),
        "band_low": round_bucket_value(min(vals), field),
        "band_high": round_bucket_value(max(vals), field),
    }


def _aggregate_card_bucket(records: list[dict], bucket_start: float,
                            view: str = "speed") -> dict:
    """Flat metrics for card mini-charts, view-aware.

    When view="all", returns shared fields plus all view-specific fields
    in a single dict (for dedup multi-view precomputation).
    Otherwise returns only shared + the requested view's fields.
    """
    n = len(records)
    avail_count = sum(1 for r in records if r.get("available"))
    degraded_count = sum(1 for r in records if r.get("degraded"))
    mean_ts = _mean_ts(records) or bucket_start
    # Exact rates own the reliability score; the rounded rate is only the wire
    # value (see round_bucket_rate).
    available_rate = avail_count / n if n else 0
    degraded_rate = degraded_count / n if n else 0

    shared: dict = {
        "ts": mean_ts,
        "bucket_ts": bucket_start,
        "available_rate": round_bucket_rate(available_rate),
        "degraded_rate": round_bucket_rate(degraded_rate),
        "count": n,
        # Exact marker counts. The 3-dp rate cannot carry a count once a cell
        # holds more than 2000 finals (1/2501 publishes 1.0), so the integers
        # own the marker derivation and the rate is only a wire value.
        "failure_count": n - avail_count,
        "degraded_count": degraded_count,
    }

    views = CARD_VIEW_METRICS if view == "all" else {view: CARD_VIEW_METRICS.get(view, CARD_VIEW_METRICS["speed"])}
    per_view: dict[str, dict] = {}
    for vname, fields in views.items():
        vdata: dict = {}
        for field in fields:
            vals = [r[field] for r in records if r.get(field) is not None]
            stats = _bucket_stats(vals, field)
            vdata[field] = stats["avg"] if stats else None
            if stats and vname != "scores":
                vdata[field + "_band_low"] = stats["band_low"]
                vdata[field + "_band_high"] = stats["band_high"]
        if vname == "scores":
            vdata["reliability_score"] = _bucket_reliability(available_rate, degraded_rate)
        per_view[vname] = vdata

    if view == "all":
        result = dict(shared)
        for vname, vdata in per_view.items():
            result[vname] = vdata
        return result

    result = dict(shared)
    result.update(per_view.get(view, {}))
    return result


def _bucket_reliability(available_rate: float, degraded_rate: float,
                        color_thresholds: dict | None = None) -> float | None:
    """Compute reliability score from pre-aggregated bucket rates.

    Same formula as compute_range_reliability but works with rates
    instead of record lists - for bucket-level aggregation.
    """
    ct = color_thresholds or c.color_thresholds
    uptime_pct = available_rate * 100
    uptime_cfg = ct.get("uptime", {})
    thresholds = uptime_cfg.get("thresholds", [])
    if not thresholds:
        return None
    hib = uptime_cfg["higher_is_better"]
    avail_score = tier_continuous_score(uptime_pct, thresholds, hib, tier_count(ct))
    if avail_score is None:
        return None
    quality = 1.0 - degraded_rate
    return _reliability_formula(avail_score, quality)


def _reliability_from_counts(counts: dict, min_points: int | None = None) -> float | None:
    """R from exact ``(count, available, degraded)`` totals.

    The caller owns the record window; this only applies the score floor and
    the shared formula, so a count read and a record list of the same checks
    produce the same number.
    """
    n = int(counts.get("count") or 0)
    floor = c.min_data_points_score if min_points is None else min_points
    if n <= 0 or n < floor:
        return None
    return _bucket_reliability(counts["available"] / n, counts["degraded"] / n)


def _exact_reliability_trend(counts: dict, trends: dict) -> dict:
    """Add the exact all-check R trend to a modal chart's ``trends``.

    The benchmark record fetch is capped at ``history_query_limit``; this split
    describes every final check, so R's arrow does not shrink with the cap. A
    window too small for the trend floor contributes no arrow: the old capped
    fallback could not produce one either (an empty recent half means a single
    final check). ``since_ts`` names the oldest final check when R has a trend.
    """
    floor = max(2, int(c.min_data_points_trend))
    baseline = _reliability_from_counts(counts["baseline"], floor)
    recent = _reliability_from_counts(counts["recent"], floor)
    if baseline is None or recent is None:
        return trends
    trends = dict(trends or {})
    trends["reliability_score"] = _score_trend_entry(
        "reliability_score", baseline, recent, counts["recent"]["count"],
    )
    stamps = [t for t in (trends.get("since_ts"), counts.get("first_ts")) if t is not None]
    if stamps:
        trends["since_ts"] = min(stamps)
    return trends


def _finalize_sql_buckets(bucket_data: list[dict], detail: str, view: str) -> list[dict]:
    """Publish exact marker counts and one rounded rate for SQL buckets.

    R is computed from the exact rates before rounding, so the SQL and RAM
    paths agree. A card bucket publishes R only in the scores view (the RAM
    aggregator's per-view field set); the modal carries it in its shared shape.
    """
    for b in bucket_data:
        exact_ar = b.get("available_rate")
        exact_dr = b.get("degraded_rate")
        _publish_exact_counts(b, exact_ar, exact_dr)
        rv = _bucket_reliability(exact_ar, exact_dr or 0) if exact_ar is not None else None
        b["available_rate"] = round_bucket_rate(exact_ar)
        b["degraded_rate"] = round_bucket_rate(exact_dr)
        if detail == "modal":
            b["reliability_score"] = {"avg": rv} if rv is not None else None
        elif view == "scores":
            b["reliability_score"] = rv
    return bucket_data


def _aggregate_modal_bucket(records: list[dict], bucket_start: float,
                            view: str = "speed") -> dict:
    """Nested metrics with mean/min/max for modal full charts.

    Same aggregation policy as the card and SQL paths: arithmetic mean centre,
    observed minimum/maximum band. The field set is the one the SQL reader
    publishes (``tps``, ``ttft_ms``, ``raw_p99_itl_ms``, ``chunk_token_ratio``,
    ``stall_count``, ``effective_itl_tail_ratio``, ``consistency_score``,
    ``speed_score``, ``reliability_score``), so a bucket's shape never depends
    on whether its range was served from RAM or SQL.
    """
    def _pstats(key):
        return _bucket_stats([r[key] for r in records if r.get(key) is not None], key)

    avail_count = sum(1 for r in records if r.get("available"))
    degraded_count = sum(1 for r in records if r.get("degraded"))
    n = len(records)
    mean_ts = _mean_ts(records) or bucket_start
    # Exact rates own the reliability score; the rounded rate is only the wire
    # value (see round_bucket_rate).
    available_rate = avail_count / n if n else 0
    degraded_rate = degraded_count / n if n else 0

    base: dict = {
        "ts": mean_ts,
        "bucket_ts": bucket_start,
        "available_rate": round_bucket_rate(available_rate),
        "degraded_rate": round_bucket_rate(degraded_rate),
        "count": n,
        "failure_count": n - avail_count,
        "degraded_count": degraded_count,
    }

    base["tps"] = _pstats("tps")
    base["ttft_ms"] = _pstats("ttft_ms")
    base["raw_p99_itl_ms"] = _pstats("raw_p99_itl_ms")
    base["chunk_token_ratio"] = _pstats("chunk_token_ratio")
    base["stall_count"] = _pstats("stall_count")
    base["effective_itl_tail_ratio"] = _pstats("effective_itl_tail_ratio")
    cs_vals = [r["consistency_score"] for r in records if r.get("consistency_score") is not None]
    ss_vals = [r["speed_score"] for r in records if r.get("speed_score") is not None]
    # Composite scores publish through the same display rule as every other
    # bucket metric (half-up, one decimal). A plain ``round(mean, 1)`` is
    # half-even, so a cell mean of 50.25 published 50.2 here while the SQL
    # reader's ``round_bucket_value`` published 50.3 for the same records.
    base["consistency_score"] = (
        {"avg": round_bucket_value(_mean(cs_vals), "consistency_score")}
        if cs_vals else None
    )
    base["speed_score"] = (
        {"avg": round_bucket_value(_mean(ss_vals), "speed_score")}
        if ss_vals else None
    )
    base["reliability_score"] = {"avg": _bucket_reliability(available_rate, degraded_rate)} if records else None

    return base


def _mean_ts(records: list[dict]) -> float | None:
    """Mean timestamp of records in a bucket (for more accurate bucket positioning)."""
    if not records:
        return None
    ts_vals = [r.get("_ts_epoch") or r.get("ts_epoch") for r in records]
    ts_vals = [t for t in ts_vals if t]
    return _mean(ts_vals) if ts_vals else None


# One tolerance for the bucket grid: RAM grouping and the SQL readers both snap
# a value within this fraction of a cell to the nearest integer cell. It lives
# here, next to the index function, and ``db._cell_params`` imports it, so the
# two paths cannot drift.
CELL_SNAP = 1e-6


def _cell_index(ts: float, bucket_width: float) -> int:
    """The absolute bucket-grid cell that owns ``ts``.

    The single owner of "which cell is this timestamp in" for every bucketed
    path: RAM grouping, SQL ``FLOOR(ts_epoch / width + CELL_SNAP)``, marker
    attachment, and the cross-type TTFT join all compare these integer indices.
    A timestamp that is on a cell boundary belongs to the cell that starts
    there. Double arithmetic makes ``index * width / width`` land a few ulps
    below the integer, so a value within ``CELL_SNAP`` of a cell origin snaps
    to that cell. The boundary case (exactly one tolerance below the origin) is
    excluded by the strict comparison above, so the fallback adds the same
    tolerance before flooring; that is bit-for-bit the SQL expression
    ``FLOOR(ts_epoch / ? + ?)``, which resolved the endpoint upward.
    """
    q = ts / bucket_width
    nearest = round(q)
    if abs(q - nearest) < CELL_SNAP:
        return int(nearest)
    return math.floor(q + CELL_SNAP)


def _bucket_ts(ts: float, bucket_width: float) -> float:
    """Absolute bucket origin: the exact grid coordinate of the owning cell.

    ``cell * width`` is the same number the cell's records were indexed with,
    so two series can only disagree if they disagree about the index.
    """
    return _cell_index(ts, bucket_width) * bucket_width


def _bucket_params(data_start: float, data_end: float, num_buckets: int) -> tuple[float, float, float]:
    """Compute chart_start, chart_end, bucket_width from data endpoints.

    The chart fits the data with no padding, but ``chart_start`` is aligned to
    the absolute bucket grid (epoch 0) owned by ``_cell_index`` so RAM buckets
    and SQL ``FLOOR(ts_epoch / width)`` buckets agree cell-for-cell. The
    alignment can snap a few ulps above the earliest timestamp; bucket
    membership therefore uses the cell index, never ``ts >= chart_start``.
    Degenerate single-point data gets a minimum 1s range.
    """
    data_range = data_end - data_start
    if data_range <= 0:
        data_range = 1
    bucket_width = data_range / num_buckets if num_buckets > 0 else 1
    return _bucket_ts(data_start, bucket_width), data_end, bucket_width


def _trim_empty_buckets(buckets: list[dict]) -> list[dict]:
    """Remove leading and trailing empty buckets to avoid wasted chart space."""
    if not buckets:
        return buckets
    first_data = None
    last_data = None
    for i, b in enumerate(buckets):
        if b.get("count"):
            if first_data is None:
                first_data = i
            last_data = i
    if first_data is None:
        return buckets  # All empty
    return buckets[first_data:last_data + 1]


def _filter_no_primary(bucket_data: list[dict]) -> list[dict]:
    """Keep buckets that contain records, even when the view's metric is absent.

    A failed health check or a failed benchmark has ``count > 0`` and no
    metrics. Dropping those buckets erased outage markers (the health view is
    the only one with marker datasets) and stopped the x-domain at the last
    success. Bucket existence is owned by record count, not by a metric; the
    datasets render a gap for the missing value. Every call site filters on the
    same rule, so there is one predicate rather than one per bucket shape.
    """
    return [b for b in bucket_data if (b.get("count") or 0) > 0]


def _merge_marker_counts(bucket: dict, failure_count: int, degraded_count: int) -> None:
    """Fold cross-type failure/degraded counts into one bucket in-place.

    Adjusts count, the rates, and the exact integer counts. Degraded results
    count as available. The existing counts are read from the exact published
    integers when present; the rate reconstruction is only a fallback for a
    partial fixture, because a 3-dp rate loses a count above 2000 finals.
    """
    if failure_count <= 0 and degraded_count <= 0:
        return
    old_count = bucket.get("count") or 0
    old_avail = bucket.get("available_rate")
    old_degr_rate = bucket.get("degraded_rate") or 0.0
    if old_count == 0 or old_avail is None:
        old_avail = 1.0
    old_failure = bucket.get("failure_count")
    if old_failure is None:
        old_failure = round((1 - old_avail) * old_count)
    old_degraded = bucket.get("degraded_count")
    if old_degraded is None:
        old_degraded = round(old_degr_rate * old_count)
    old_success = old_count - old_failure
    new_count = old_count + failure_count + degraded_count
    new_success = old_success + degraded_count  # degraded results ARE available
    new_degraded = old_degraded + degraded_count
    bucket["count"] = new_count
    bucket["failure_count"] = old_failure + failure_count
    bucket["degraded_count"] = new_degraded
    bucket["available_rate"] = min(new_success / new_count, 1.0) if new_count > 0 else 0.0
    bucket["degraded_rate"] = min(new_degraded / new_count, 1.0) if new_count > 0 else 0.0


def _bucket_start(bucket: dict, bucket_width: float) -> float:
    """Absolute start of the bucket's cell.

    Buckets built in RAM and by SQL both carry an exact ``bucket_ts``. The
    fallback keeps older/partial fixtures working by deriving the cell from
    ``ts``.
    """
    bts = bucket.get("bucket_ts")
    return bts if bts is not None else _bucket_ts(bucket["ts"], bucket_width)


def _containing_bucket(bucket_data: list[dict], bucket_ts: float,
                       bucket_width: float) -> dict | None:
    """The bucket that owns the cell containing ``bucket_ts``.

    Compares integer cell indices on both sides; a bucket's own start may be
    any float, but the index it belongs to is exact. This linear scan is the
    single-item lookup; the attach passes build one cell map and use it for
    every item (see ``_bucket_cell_map``).
    """
    target = _cell_index(bucket_ts, bucket_width)
    for bucket in bucket_data:
        if _cell_index(_bucket_start(bucket, bucket_width), bucket_width) == target:
            return bucket
    return None


def _bucket_cell_map(bucket_data: list[dict], bucket_width: float) -> dict[int, dict]:
    """One ``cell_index -> bucket`` map for a whole attach pass.

    Calling ``_containing_bucket`` once per marker/cross item rescanned the
    bucket list per item (O(buckets x items)). The map is built once and the
    marker pass inserts the buckets it appends, so lookup stays O(1).
    """
    return {
        _cell_index(_bucket_start(bucket, bucket_width), bucket_width): bucket
        for bucket in bucket_data
    }


def _overlay_until(data_until: float | None, bucket_width: float,
                   until: float | None) -> float | None:
    """Inclusive upper bound for cross-type reads: the newest primary cell end.

    The overlay belongs to the plotted cells, not to the newest primary record:
    a health TTFT or benchmark failure inside the last cell is part of that
    cell even when it sits after the newest primary timestamp. The bound is the
    end of the newest primary cell (exclusive) stepped one ulp back, because
    every SQL reader compares ``ts_epoch <= ?`` and a record exactly at the next
    cell's origin must not be pulled in. A user-selected ``until`` still caps it.
    """
    if not data_until or bucket_width <= 0:
        return until
    cell_end = (_cell_index(data_until, bucket_width) + 1) * bucket_width
    bound = math.nextafter(cell_end, -math.inf)
    return min(bound, until) if until is not None else bound


def _cell_check_counts(records: list[dict], bucket_width: float) -> dict[int, tuple[int, int, int]]:
    """Per-cell ``(count, available_count, degraded_count)`` for final checks.

    The scores view's R is computed from every final check in the cell; this is
    the RAM half of that count map, sharing the cell grid with the SQL reader
    (``db.query_bucketed_reliability``) so both paths publish the same R.
    """
    counts: dict[int, list[int]] = {}
    for record in records:
        if record.get("retry_attempt") is not None:
            continue
        ts = record.get("_ts_epoch") or record.get("ts_epoch")
        if not ts:
            continue
        cell = _cell_index(ts, bucket_width)
        bucket = counts.setdefault(cell, [0, 0, 0])
        bucket[0] += 1
        if record.get("available"):
            bucket[1] += 1
        if record.get("degraded"):
            bucket[2] += 1
    return {cell: (values[0], values[1], values[2]) for cell, values in counts.items()}


def _apply_scores_reliability(bucket_data: list[dict],
                              cell_counts: dict[int, tuple[int, int, int]],
                              bucket_width: float, detail: str) -> None:
    """Publish the scores view's per-cell R and its all-check population.

    ``cell_counts`` is the exact count map for the cell grid; a bucket without
    an entry keeps whatever its primary records produced. The scores view plots
    two populations on one grid: its C/S points come from benchmark records,
    while R covers every final check in the same cell. The R population is
    published as explicit ``check_*`` integers so ``count`` keeps its one
    meaning ("records in the plotted series") on every view, and the payload is
    exactly reconcilable: R == ``_bucket_reliability`` of the check counts.
    The shape follows the bucket detail (flat for cards, nested avg for the
    modal).
    """
    for bucket in bucket_data:
        counts = cell_counts.get(_cell_index(_bucket_start(bucket, bucket_width), bucket_width))
        if not counts or counts[0] <= 0:
            continue
        count, available, degraded = counts
        reliability = _bucket_reliability(available / count, degraded / count)
        checks = {
            "check_count": count,
            "check_failure_count": count - available,
            "check_degraded_count": degraded,
        }
        if detail == "card":
            # The all-views precomputation nests each view under its name; the
            # single-view builder uses flat fields.
            scores_view = bucket.get("scores")
            if isinstance(scores_view, dict):
                scores_view["reliability_score"] = reliability
                scores_view.update(checks)
            else:
                bucket["reliability_score"] = reliability
                bucket.update(checks)
        else:
            bucket["reliability_score"] = {"avg": reliability} if reliability is not None else None
            bucket.update(checks)


def _attach_markers(bucket_data: list[dict], markers: list[dict],
                    bucket_width: float) -> None:
    """Merge cross-type marker counts into chart buckets in-place.

    Marker cells are attached by containment: a cell whose ``bucket_ts`` falls
    in an existing bucket's ``[start, start + width)`` updates that bucket. A
    benchmark failure in a cell with no health record used to be dropped
    because only existing health buckets were visited; such a cell now
    materialises a marker-only bucket (count/rates, no metrics) so the outage
    is visible.
    """
    if not markers:
        return
    added = False
    cells = _bucket_cell_map(bucket_data, bucket_width)
    for m in markers:
        if m["failure_count"] <= 0 and m["degraded_count"] <= 0:
            continue
        cell = _cell_index(m["bucket_ts"], bucket_width)
        bts = cell * bucket_width
        target = cells.get(cell)
        if target is not None:
            _merge_marker_counts(target, m["failure_count"], m["degraded_count"])
            continue
        bucket = {"ts": bts, "bucket_ts": bts, "count": 0, "available_rate": None,
                  "degraded_rate": None}
        _merge_marker_counts(bucket, m["failure_count"], m["degraded_count"])
        bucket_data.append(bucket)
        cells[cell] = bucket
        added = True
    if added:
        bucket_data.sort(key=lambda b: b["ts"])


def _attach_cross_ttft(bucket_data: list[dict], model_key: str,
                       since: float, until: float, bucket_width: float,
                       detail: str, cross_type: str, db, read=None) -> None:
    """Merge cross-type TTFT into primary ttft_ms.

    Where primary ttft_ms is null, fills from cross-type TTFT (gap-fill).
    Where primary ttft_ms exists, widens the observed band to include
    cross-type TTFT values - TTFT is TTFT regardless of source.

    Both series are joined by integer cell index on the same absolute grid the
    SQL aggregation uses (see ``_cell_index``). The benchmark query is bounded
    by ``until`` exactly like the health query, so a benchmark after the
    selected range cannot expand a bucket. ``read`` is the chart response's one
    materialization, so the cross-type read is a sub-query of the same snapshot
    rather than a second cold materialization.

    cross_type: "benchmark" -> query benchmark TTFT (for health view);
                "health"    -> query health TTFT (for speed view).
    """
    if not bucket_data or bucket_width <= 0:
        return
    if cross_type == "benchmark":
        cross_buckets = db.query_bucketed_history(model_key, since, bucket_width,
                                                   "benchmark", detail, "speed", until=until,
                                                   read=read)
    else:
        cross_buckets = db.query_bucketed_health(model_key, since, bucket_width,
                                                   flat=(detail == "card"), until=until,
                                                   read=read)
    if not cross_buckets:
        return
    cross_map: dict[int, dict] = {}
    for cb in cross_buckets:
        cell = _cell_index(cb.get("bucket_ts", cb["ts"]), bucket_width)
        ttft = cb.get("ttft_ms")
        if ttft is not None:
            # ttft_ms may be a nested dict (modal) or a scalar (card).
            if isinstance(ttft, dict):
                c_low = ttft.get("band_low")
                c_high = ttft.get("band_high")
                c_avg = ttft.get("avg")
            else:
                c_low = cb.get("ttft_ms_band_low")
                c_high = cb.get("ttft_ms_band_high")
                c_avg = ttft
            cross_map[cell] = {
                "ttft_ms": c_avg if isinstance(ttft, dict) else ttft,
                "ttft_ms_band_low": c_low,
                "ttft_ms_band_high": c_high,
            }
    cells = _bucket_cell_map(bucket_data, bucket_width)
    for cell, cross in cross_map.items():
        b = cells.get(_cell_index(cell * bucket_width, bucket_width))
        if b is None:
            continue

        if b.get("ttft_ms") is None:
            # Gap-fill: no primary TTFT - use cross-type.
            c_avg = cross["ttft_ms"]
            c_low = cross.get("ttft_ms_band_low", c_avg)
            c_high = cross.get("ttft_ms_band_high", c_avg)
            if detail == "modal":
                b["ttft_ms"] = {"avg": c_avg, "band_low": c_low, "band_high": c_high}
            else:
                b["ttft_ms"] = c_avg
                b["ttft_ms_band_low"] = c_low
                b["ttft_ms_band_high"] = c_high
        elif detail == "card":
            # Range-enhance: widen the existing band with the cross-type band.
            c_low = cross.get("ttft_ms_band_low")
            c_high = cross.get("ttft_ms_band_high")
            if c_low is not None:
                existing_low = b.get("ttft_ms_band_low")
                if existing_low is None:
                    b["ttft_ms_band_low"] = c_low
                else:
                    b["ttft_ms_band_low"] = round_bucket_value(
                        min(existing_low, c_low), "ttft_ms")
            if c_high is not None:
                existing_high = b.get("ttft_ms_band_high")
                if existing_high is None:
                    b["ttft_ms_band_high"] = c_high
                else:
                    b["ttft_ms_band_high"] = round_bucket_value(
                        max(existing_high, c_high), "ttft_ms")
        elif detail == "modal":
            existing = b.get("ttft_ms")
            if isinstance(existing, dict):
                c_low = cross.get("ttft_ms_band_low")
                c_high = cross.get("ttft_ms_band_high")
                if c_low is not None:
                    e_low = existing.get("band_low")
                    existing["band_low"] = (
                        round_bucket_value(min(e_low, c_low), "ttft_ms")
                        if e_low is not None else c_low)
                if c_high is not None:
                    e_high = existing.get("band_high")
                    existing["band_high"] = (
                        round_bucket_value(max(e_high, c_high), "ttft_ms")
                        if e_high is not None else c_high)




def compute_bucketed_history(records: list[dict], buckets: int,
                              detail: str = "card", view: str = "speed") -> list[dict]:
    """Aggregate records into time buckets from RAM (recent_history).

    Buckets use the absolute epoch-0 grid returned by ``_bucket_params`` so
    they line up with SQL buckets and the cross-type overlay. Enough cells are
    emitted to cover the newest record after aligning the start downward;
    records are never clamped into the last bucket.

    detail: "card" (flat metrics, ``<field>_band_low``/``<field>_band_high``)
    or "modal" (nested ``{avg, band_low, band_high}``).
    view: "speed", "consistency", "scores", or "health" - controls which
    metrics are aggregated. Returns buckets trimmed of leading/trailing empties.

    Population contract: a bucket's ``count``/rates/marker counts describe the
    records passed in (benchmarks for every card view). The scores view is the
    one exception: its R and ``check_*`` counts describe every final check in
    the same cell, published through ``_apply_scores_reliability``. R points
    therefore exist only at cells that carry the passed-in records; a cell with
    checks but no benchmark is not emitted (residual N2), and the range badge is
    all-check while this line is benchmark-cell-only.
    """
    if not records or buckets <= 0:
        return []

    ts_vals = [r.get("_ts_epoch", r.get("ts_epoch", 0)) for r in records
                if r.get("_ts_epoch") or r.get("ts_epoch")]
    if not ts_vals:
        return []

    chart_start, _, bucket_width = _bucket_params(min(ts_vals), max(ts_vals), buckets)
    if bucket_width <= 0:
        return []

    # Group records by absolute cell index: floor(ts / width). chart_start is
    # aligned to the same grid, so base_idx turns that into a list offset. This
    # is the identical grid SQL aggregates on; RAM and SQL therefore cannot
    # disagree about which cell a record belongs to. Membership is the integer
    # cell index, never the raw timestamp: aligning chart_start to the grid can
    # snap it a few ulps *above* the earliest record, and a ``ts < chart_start``
    # filter silently dropped that record while SQL kept it.
    bucket_map: dict[int, list[dict]] = {}
    base_idx = _cell_index(chart_start, bucket_width)
    last_data = 0
    for r in records:
        ts = r.get("_ts_epoch") or r.get("ts_epoch") or 0
        idx = _cell_index(ts, bucket_width) - base_idx
        if idx < 0:
            continue
        bucket_map.setdefault(idx, []).append(r)
        last_data = max(last_data, idx)

    agg_fn = _aggregate_card_bucket if detail == "card" else _aggregate_modal_bucket
    is_all = detail == "card" and view == "all"
    fields = CARD_VIEW_METRICS if is_all else {view: CARD_VIEW_METRICS.get(view, CARD_VIEW_METRICS["speed"])}
    result = []
    first_data = min(bucket_map.keys()) if bucket_map else 0
    for i in range(max(buckets, last_data + 1)):
        # Exact grid coordinate of the cell: index * width, never re-rounded.
        bucket_start = (base_idx + i) * bucket_width
        recs = bucket_map.get(i, [])
        if recs:
            result.append(agg_fn(recs, bucket_start, view))
        elif first_data <= i <= last_data:
            # Internal empty bucket (between data points) - emit for x-axis continuity
            empty: dict = {"ts": bucket_start, "bucket_ts": bucket_start, "count": 0,
                           "available_rate": None, "degraded_rate": None}
            if detail == "modal":
                for field in ("tps", "ttft_ms", "raw_p99_itl_ms",
                              "chunk_token_ratio", "stall_count",
                              "effective_itl_tail_ratio", "consistency_score",
                              "speed_score", "reliability_score"):
                    empty[field] = None
            elif is_all:
                for vname, vfields in fields.items():
                    vempty: dict = {}
                    for field in vfields:
                        vempty[field] = None
                        if vname != "scores":
                            vempty[field + "_band_low"] = None
                            vempty[field + "_band_high"] = None
                    if vname == "scores":
                        vempty["reliability_score"] = None
                    empty[vname] = vempty
            else:
                for vname, vfields in fields.items():
                    for field in vfields:
                        empty[field] = None
                        if vname != "scores":
                            empty[field + "_band_low"] = None
                            empty[field + "_band_high"] = None
                    if vname == "scores":
                        empty["reliability_score"] = None
            result.append(empty)

    return _trim_empty_buckets(result)


# ── Score assembly helpers ──────────────────────────────────────────────────

def range_scores(records: list[dict], *, reliability_records: list[dict]) -> dict:
    """Compute scores from a range-specific set of records.

    consistency/speed come from median of per-test scores in range records.
    ``reliability_records`` owns the R scope and must describe the same window:
    the card passes every final check in its window, the modal passes every
    final check in the selected range. It is a required keyword so no caller can
    silently fall back to a benchmark-only quality next to an all-check
    availability (the incoherence finding 50 removed).
    """
    c_vals = [r["consistency_score"] for r in records if r.get("consistency_score") is not None] if records else []
    s_vals = [r["speed_score"] for r in records if r.get("speed_score") is not None] if records else []
    # The range badge is a bucket-family aggregate, so it publishes through the
    # one display rule (half-up) instead of Python's half-even ``round``: the
    # same six records must print one number on the badge, the card bucket, and
    # the RAM/SQL modal buckets.
    consistency = round_bucket_value(_median(c_vals), "consistency_score") if c_vals else None
    speed = round_bucket_value(_median(s_vals), "speed_score") if s_vals else None
    reliability = compute_range_reliability(reliability_records) if reliability_records else None
    return {
        "consistency": consistency,
        "speed": speed,
        "reliability": reliability,
    }


def _versioned_memo(entry: dict, *, version_key: str, value_key: str, compute,
                    token_key: str | None = None, token=None):
    """Serve a value memoized against ``_scores_version`` (and an optional token).

    The version is captured **before** ``compute()`` reads the entry: a writer
    that bumps ``_scores_version`` while the computation runs (every recorded
    result, retention delete, prune) must not have its bump absorbed by a memo
    tagged with the version read afterwards. When the version changed during
    the compute the result is returned but not stored - the next read
    recomputes from the current inputs.

    ``token`` carries a second key component for the two range memos (the
    wall-clock minute they were computed in), so the same discipline covers
    every memo with one implementation.
    """
    version = entry.get("_scores_version", 0)
    if (entry.get(version_key) == version
            and (token_key is None or entry.get(token_key) == token)
            and entry.get(value_key) is not None):
        return entry[value_key]
    result = compute()
    if entry.get("_scores_version", 0) == version:
        entry[value_key] = result
        entry[version_key] = version
        if token_key is not None:
            entry[token_key] = token
    return result


def cached_range_scores(entry: dict) -> dict:
    """range_scores from recent_history with version-based caching.

    Returns cached scores when _scores_version matches, otherwise recomputes.
    C/S stay benchmark-only; R is scoped to every final check in the card
    window (see ``final_checks``), matching the scores line's cell formula.
    """
    history = entry.get("recent_history", [])
    return _versioned_memo(
        entry,
        version_key="_cached_scores_version",
        value_key="_cached_scores",
        compute=lambda: range_scores(
            bench_only(history),
            reliability_records=final_checks(history),
        ),
    )


_SHARED_KEYS = frozenset(("ts", "available_rate", "degraded_rate", "count",
                          "failure_count", "degraded_count"))
# Card charts are benchmark-only: the card views are the chart-view vocabulary
# minus the modal-only health dataset. Ordered and derived from the one owner
# (state.CHART_VIEWS) so a view cannot be named here that routes rejects.
_CARD_BUCKET_VIEWS = tuple(v for v in CHART_VIEWS if v in CARD_VIEW_METRICS)


def _split_card_buckets(combined: list[dict]) -> dict:
    """Split all-views bucket list into deduplicated {shared, speed, ...} structure.

    Each combined bucket has shared keys at top level + per-view dicts under
    view-name keys. This extracts shared once, per-view metrics separately.
    """
    if not combined:
        return {}
    shared_list: list[dict] = []
    view_lists: dict[str, list[dict]] = {v: [] for v in _CARD_BUCKET_VIEWS}
    for bucket in combined:
        shared_item: dict = {}
        for k in _SHARED_KEYS:
            if k in bucket:
                shared_item[k] = bucket[k]
        shared_list.append(shared_item)
        for vname in _CARD_BUCKET_VIEWS:
            vdata = bucket.get(vname)
            view_lists[vname].append(vdata if vdata else {})
    return {"shared": shared_list, **view_lists}


def cached_card_buckets(entry: dict) -> dict:
    """Card chart buckets with version-based caching.

    Returns deduplicated {shared: [...], speed: [...], consistency: [...],
    scores: [...]} for the three card chart views.
    Shared fields (ts, available_rate, degraded_rate, count, failure_count,
    degraded_count) appear once in the "shared" array; per-view metrics appear
    under each view key. Card charts are benchmark-only, so no health key is
    emitted. ``shared`` keeps that benchmark-only population in every view;
    ``count`` always means "records in the plotted series".

    The scores view plots two populations on one grid: C/S from the benchmark
    records, R from every final check in the same cell. R's population is
    published inside the scores view as the exact ``check_count`` /
    ``check_failure_count`` / ``check_degraded_count`` integers, so
    R == ``_bucket_reliability`` of those counts and the shared rates are not
    repurposed. R points exist only at benchmark-bearing cells: a health-only
    cell is not emitted, and a benchmark cell with no check in it keeps the R
    of its benchmark records (residual N2: the badge is all-check, the line is
    benchmark-cell-only).
    """
    return _versioned_memo(
        entry,
        version_key="_card_buckets_version",
        value_key="_card_buckets",
        compute=lambda: _compute_card_buckets(entry),
    )


def _compute_card_buckets(entry: dict) -> dict:
    history = entry.get("recent_history", [])
    bench = bench_only(history) if history else []
    if not bench:
        return {}
    combined = compute_bucketed_history(bench, CARD_BUCKETS, "card", "all")
    combined = _filter_no_primary(combined)

    bench_ts = [r.get("_ts_epoch") or r.get("ts_epoch") or 0 for r in bench]
    bench_ts = [ts for ts in bench_ts if ts]
    if bench_ts:
        _, _, width = _bucket_params(min(bench_ts), max(bench_ts), CARD_BUCKETS)
        _apply_scores_reliability(combined, _cell_check_counts(history, width), width, "card")
    return _split_card_buckets(combined)


# ── Critical metrics detection ──────────────────────────────────────────────

RESULT_KEY_TO_THRESHOLD = {
    "tps": "tps",
    "ttft_ms": "ttft",
    "stall_count": "stall_count",
    "raw_p99_itl_ms": "raw_p99_itl_ms",
    "raw_median_itl_ms": "raw_median_itl_ms",
    "raw_max_itl_ms": "raw_max_itl_ms",
    "effective_itl_tail_ratio": "effective_itl_tail_ratio",
    "chunk_token_ratio": "chunk_token_ratio",
    "burst_arrival_pct": "burst_arrival_pct",
    "chunk_token_cv": "chunk_token_cv",
}

THRESHOLD_TO_RESULT_KEY = {v: k for k, v in RESULT_KEY_TO_THRESHOLD.items()}


def find_critical_metrics(result: dict, color_thresholds: dict | None = None) -> list[str]:
    """Return the threshold metric names at the Critical (last) tier.

    Only checks successful results that are not already degraded -
    critical-tier results represent real measurements, not transient errors.
    Returns a list of metric names (e.g., ["tps", "stall_count"]) at the
    last configured tier index; empty list means no critical metrics.
    """
    if not result.get("success") or result.get("degraded"):
        return []
    ct = color_thresholds or c.color_thresholds
    if not ct:
        return []
    last_tier = tier_count(ct) - 1
    if last_tier < 0:
        return []
    critical = []
    for rkey, metric_name in RESULT_KEY_TO_THRESHOLD.items():
        value = result.get(rkey)
        if value is None:
            continue
        metric_cfg = ct.get(metric_name, {})
        thresholds = metric_cfg.get("thresholds", [])
        if not thresholds:
            continue
        # No invented fallback: a configured metric always declares its
        # direction, and a missing key must fail loudly instead of silently
        # classifying with the wrong one.
        hib = metric_cfg["higher_is_better"]
        idx = tier_idx(value, thresholds, hib, metric=metric_name)
        if idx == last_tier:
            critical.append(metric_name)
    return critical


def _trend_sample(t: object, unit: str) -> tuple[str, float, int] | None:
    """Validate one stored trend entry; ``None`` when it cannot be aggregated.

    A durable trend map can predate a shape change or be hand-edited. A bad
    entry must be skipped, never raise from the provider aggregate: direction
    must be known, ``change`` a finite real number (not a bool or a string),
    ``data_points`` a real integer (not a bool or a float spelling), and a
    non-empty unit must agree with the map's unit. The producer stores an int,
    so ``4.0`` is a foreign shape, not a measurement.
    """
    if not isinstance(t, dict):
        return None
    direction = t.get("direction")
    if not isinstance(direction, str) or direction not in (
            "improving", "degrading", "stable"):
        return None
    trend_unit = t.get("unit")
    if trend_unit and (not isinstance(trend_unit, str) or trend_unit != unit):
        return None
    change = t.get("change")
    if (isinstance(change, bool) or not isinstance(change, (int, float))
            or not math.isfinite(change)):
        return None
    points = t.get("data_points")
    if isinstance(points, bool) or not isinstance(points, int):
        return None
    return direction, float(change), max(0, points)


def _median_trend(trends: list[dict], *, signed: bool,
                  metric: str | None = None) -> dict | None:
    """Aggregate per-model trend dicts into one provider-level trend.

    Two conventions exist in ``compute_trends`` and this is the one place that
    reconciles them:

    - ``signed`` metrics (consistency/speed, from the sliding-median compare)
      carry a sign-aware ``change``: negative always means degrading. The
      aggregate reports the MEDIAN of those signed deltas and derives
      ``direction`` from that median after applying the same published-precision
      rounding the UI prints (``_publish_trend_change``), so a median every model
      calls stable cannot become an improving arrow through rounding or float
      representation, and a median that prints +5.0 cannot read stable.
    - magnitude metrics (reliability) carry a distance only. The aggregate keeps
      the majority direction and reports the mean magnitude; a published mean
      below the threshold describes no trend and reads stable. "Majority" is a
      strict majority over **all valid models**, stable votes included: two of
      three models calling a provider stable must not become an improving arrow.
      The frontend takes the sign from the direction, so arrow and number agree.

    ``metric`` selects the threshold from ``_TREND_THRESHOLDS`` (the sub-unit
    score default without it); ``data_points`` is the summed sample count of the
    windows, the same unit as the per-model field. None when no usable trend.
    """
    if not trends:
        return None
    improving = degrading = 0
    valid = 0
    samples = 0
    unit = trends[0].get("unit", "") if isinstance(trends[0], dict) else ""
    if not isinstance(unit, str):
        unit = ""
    changes: list[float] = []
    for t in trends:
        sample = _trend_sample(t, unit)
        if sample is None:
            continue
        direction, change, points = sample
        if direction == "improving":
            improving += 1
        elif direction == "degrading":
            degrading += 1
        changes.append(change)
        valid += 1
        samples += points
    if not valid:
        return None
    threshold = _TREND_THRESHOLDS.get(metric, 5.0) if metric else 5.0
    decimals = _TREND_DECIMALS.get(metric, 1) if metric else 1

    if signed:
        median = _median(changes)
        # The direction and the displayed magnitude come from the same rounded
        # number (the provider prints scores at one decimal). A median in
        # [4.95, 5.0) therefore publishes improving 5.0 instead of stable 5.0,
        # and a unanimous model set cannot disagree with its provider.
        change, direction = _publish_trend_change(median, threshold, decimals)
    else:
        mean = _mean([abs(c) for c in changes])
        # Strict majority over every valid model, not a plurality among the
        # models that moved: stable votes are votes, so a 2-stable/1-improving
        # provider must not wear an improving arrow. A genuine tie stays stable
        # at the mean distance (the documented round-10 behaviour).
        if improving * 2 > valid:
            direction = "improving"
        elif degrading * 2 > valid:
            direction = "degrading"
        else:
            direction = "stable"
        change, published = _publish_trend_change(mean, threshold, decimals)
        if published == "stable":
            # A mean whose published magnitude is below the threshold
            # describes no movement, whatever the majority vote says; rounding
            # it up printed "stable, ±5" for a 4.6 delta.
            direction = "stable"
    # data_points is a sample count at both levels: the provider aggregate
    # carries the sum of the per-model trend windows behind it, never the
    # number of contributing models (which has its own field, ``total``).
    return {"direction": direction, "change": change, "unit": unit, "data_points": samples}


# Score trends whose per-model ``change`` is sign-aware. Reliability ships a
# magnitude (an absolute point delta), so it is aggregated by majority + mean.
_SIGNED_TREND_METRICS = frozenset(("consistency_score", "speed_score"))


_PROVIDER_SCORE_TRENDS = ("consistency_score", "speed_score", "reliability_score")

# The test types whose in-flight state is visible on a card, in precedence
# order. Health checks are deliberately absent: the UI never pulses, badges, or
# counts a health run (``testing && testing_type !== 'health'``), because health
# checks are frequent, tiny, and would make the fleet look permanently busy.
_TESTING_PRECEDENCE = (TEST_BENCHMARK, TEST_HEALTH, TEST_AUDIT, TEST_PROBE)
_VISIBLE_TESTING_TYPES = frozenset((TEST_BENCHMARK, TEST_AUDIT, TEST_PROBE))


def _testing_type(entry: dict) -> str | None:
    """The test type this entry is currently running, or None.

    The single owner of "which test type is this model running" for the API:
    ``build_summary_response`` publishes it as ``testing_type`` and
    ``compute_provider_summaries`` counts it. Precedence follows the documented
    order (benchmark > health > audit > probe), so a model running two types
    reports the one the UI must show first.
    """
    for test_type in _TESTING_PRECEDENCE:
        if entry.get(f"testing_{test_type}"):
            return test_type
    return None


def _trend_map(entry: dict) -> dict:
    """The mapping shape a cached or loaded trend value must have."""
    trends = entry.get("trends") or {}
    return trends if isinstance(trends, dict) else {}


def _trend_since_ts(trends: dict):
    """A numeric ``since_ts`` from a trend map, or None for a foreign value."""
    ts = trends.get("since_ts")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return ts
    return None


def compute_provider_summaries(
    providers: list[str] | None = None,
    pre_accumulated: dict[str, list[tuple[dict, dict | None]]] | None = None,
) -> dict[str, dict]:
    """Compute per-provider aggregated summaries from model_cache.

    Returns {provider_name: {scores, trends, since_ts, counts, total}}.
    scores are the median of per-model scores; trends are the aggregate of
    per-model score trends (see ``_median_trend``: median of signed deltas for
    consistency/speed, majority direction with mean magnitude for reliability);
    since_ts is the earliest trend window start across models; counts are
    {online, degraded, error, testing}; total is the model count. ``testing``
    counts the models the UI shows as testing - a benchmark, audit, or probe in
    flight, health checks excluded - through ``_testing_type``.

    pre_accumulated: if provided (from build_summary_response's main loop),
    skip iterating model_cache and use this data instead.
    """
    if pre_accumulated is not None:
        grouped = pre_accumulated
    else:
        from backend.state import _archived_model_keys, model_cache

        grouped = {}
        for k, entry in model_cache.items():
            pname, _ = parse_model_key(k)
            if providers and pname not in providers:
                continue
            if k in _archived_model_keys:
                continue
            grouped.setdefault(pname, []).append((entry, cached_range_scores(entry)))

    result = {}
    for pname, entries in grouped.items():
        cs, ss, rs = [], [], []
        ct, st_t, rt = [], [], []
        online = degraded = error = testing = 0
        since_ts = None

        for entry, scores in entries:
            status = entry.get("status", "unknown")
            if status == "online":
                online += 1
            elif status == "degraded":
                degraded += 1
            elif status == "error":
                error += 1
            if _testing_type(entry) in _VISIBLE_TESTING_TYPES:
                testing += 1
            if scores:
                if scores.get("consistency") is not None:
                    cs.append(scores["consistency"])
                if scores.get("speed") is not None:
                    ss.append(scores["speed"])
                if scores.get("reliability") is not None:
                    rs.append(scores["reliability"])
            trends = _trend_map(entry)
            for key, arr in (("consistency_score", ct), ("speed_score", st_t), ("reliability_score", rt)):
                t = trends.get(key)
                if isinstance(t, dict) and t.get("direction"):
                    arr.append(t)
            ts = _trend_since_ts(trends)
            if ts is not None and (since_ts is None or ts < since_ts):
                since_ts = ts

        agg_scores = {}
        if cs:
            agg_scores["consistency"] = _median(cs)
        if ss:
            agg_scores["speed"] = _median(ss)
        if rs:
            agg_scores["reliability"] = _median(rs)

        agg_trends = {}
        for key, arr in zip(_PROVIDER_SCORE_TRENDS, (ct, st_t, rt), strict=False):
            mt = _median_trend(arr, signed=key in _SIGNED_TREND_METRICS, metric=key)
            if mt:
                agg_trends[key] = mt

        summary: dict = {"counts": {"online": online, "degraded": degraded, "error": error, "testing": testing}, "total": len(entries)}
        if agg_scores:
            summary["scores"] = agg_scores
        if agg_trends:
            summary["trends"] = ui_trends(agg_trends)
        if since_ts is not None:
            summary["since_ts"] = since_ts
        result[pname] = summary

    return result


# ── API response builders ───────────────────────────────────────────────────

def ui_trends(trends: dict | None) -> dict:
    """Project the stored trend map onto the keys the UI renders.

    The full map is kept in memory and in the database; only the three score
    trends are consumed by cards, provider headers, and the modal.
    """
    if not trends or not isinstance(trends, dict):
        return {}
    projected = {
        k: trends[k] for k in _UI_TREND_METRICS
        if isinstance(trends.get(k), dict)
    }
    # "Since ..." is rendered from the same map; it is a timestamp, not a trend.
    since_ts = _trend_since_ts(trends)
    if since_ts is not None:
        projected["since_ts"] = since_ts
    return projected


def _compute_available_ranges(entry: dict) -> list[str]:
    """Return the eligible time ranges, memoized per score version and minute.

    Eligibility depends on the data (version) and on wall-clock age, so the cache
    key carries both. Without this, every cache rebuild rescanned recent_history
    once per range for every model.
    """
    return _versioned_memo(
        entry,
        version_key="_ranges_version",
        value_key="_ranges_cache",
        compute=lambda: _compute_available_ranges_uncached(entry),
        token_key="_ranges_bucket",
        token=int(time.time() // 60),
    )


def _compute_available_ranges_uncached(entry: dict) -> list[str]:
    """Compute which time ranges have data for this model.

    Returns a list of range keys from c.time_ranges that are eligible:
    - Range duration >= 4× benchmark_interval (meaningful resolution)
    - Data spans at least the range duration (data_start_epoch check)
    - Range window reaches the last benchmark (a model with no benchmark has
      no chart range at all: the old truthiness guard skipped this test and
      advertised phantom 24h-90d pills for a model with zero benchmark rows)
    - At least 2 benchmark records in the window (for ranges within recent_history)
    - The terminal "All" range whenever data and a benchmark exist: a full
      history plot is legal even when it is old or has one point.
    """
    ranges = c.time_ranges
    if not ranges:
        return []
    data_start = entry.get("first_ts_epoch")
    if not data_start:
        return []
    min_sec = c.benchmark_interval * 4
    now = time.time()
    last_bench = entry.get("last_benchmark_epoch")
    data_age = now - data_start
    rh = entry.get("recent_history", [])
    rh_secs = c.recent_history_seconds
    bench_rh = bench_only(rh) if rh else []
    result = []
    for r in ranges:
        secs = r.get("seconds")
        if not secs:
            # The open-ended "All" entry (seconds absent/null) has no window to
            # measure; it is appended once below, after the data test.
            continue
        if secs < min_sec:
            continue
        if data_age < secs:
            continue
        if not last_bench or (now - last_bench) >= secs:
            continue
        if rh and rh_secs and secs <= rh_secs:
            range_start = now - secs
            bench_count = sum(1 for rec in bench_rh if rec.get("ts_epoch", 0) >= range_start)
            if bench_count < 2:
                continue
        result.append(r["key"])
    if last_bench is not None and "max" not in result:
        result.append("max")
    return result


def _compute_history_ranges(entry: dict) -> list[str]:
    """Return the eligible history ranges, memoized per score version and minute.

    Separate cache from ``_compute_available_ranges``: chart eligibility and
    history eligibility answer different questions, so one model can legitimately
    have a range in one list and not the other. Same version+bucket discipline so
    a rebuild or a passing minute refreshes the answer without rescanning.
    """
    return _versioned_memo(
        entry,
        version_key="_history_ranges_version",
        value_key="_history_ranges_cache",
        compute=lambda: _compute_history_ranges_uncached(entry),
        token_key="_history_ranges_bucket",
        token=int(time.time() // 60),
    )


def _compute_history_ranges_uncached(entry: dict) -> list[str]:
    """Compute which time ranges can hold a useful history table for this model.

    History is a table, not a plot: a 4h window holding one benchmark is a
    complete answer, while a chart of that window has one point. So this
    deliberately drops the chart's resolution floor (>= 4 benchmark intervals),
    its multi-sample requirement, and its full-span test. A window is valid as
    long as it contains at least one row, which is exactly the activity rule
    below: the latest activity (benchmark or health, so the Health tab is
    covered) falls inside it. Gating on data age made a one-row, 2-day-old model
    offer no window at all, and made a 3d window over 2d of data "ineligible"
    even though its table is complete.

    The terminal "All" range is always offered once any data exists, so an
    archived/old model can still show its retained history.
    """
    ranges = c.time_ranges
    if not ranges:
        return []
    data_start = entry.get("first_ts_epoch")
    if not data_start:
        return []
    now = time.time()
    last_activity = max(entry.get("last_benchmark_epoch") or 0,
                        entry.get("last_health_epoch") or 0)
    result = []
    for r in ranges:
        secs = r.get("seconds")
        if not secs:
            # Open-ended "All" entry; appended once below when data exists.
            continue
        if (now - last_activity) >= secs:
            continue
        result.append(r["key"])
    if "max" not in result:
        result.append("max")
    return result


ARCHIVED_LAST_TEST_DROP = frozenset(("degraded", "degraded_reason", "critical_metrics"))


def archived_last_test(record: dict | None) -> dict | None:
    """The one archived card-record shape: measurements without presentation.

    An archived model is a retained historical record, so the numbers stay (the
    modal metric grid reads them) while the degradation *presentation* group
    goes: ``degraded``, ``degraded_reason`` and ``critical_metrics`` are what a
    card turns into a "Degraded" badge, a tooltip and the accessible
    description. The REST collection builder and the scheduler's WS result
    envelope both call this, so the two transports publish one record shape.
    """
    if not isinstance(record, dict):
        return record
    return {key: value for key, value in record.items()
            if key not in ARCHIVED_LAST_TEST_DROP}


def _status_projection(model_key: str, entry: dict) -> dict:
    """The one current-status projection for every /api/metrics shape.

    An archived model is a retained historical record, not a live endpoint: it
    reports ``status: "unknown"`` and never exposes degradation or error
    metadata. The collection, chart, and history builders all call this, so the
    same model can never be ``unknown`` in one shape and ``error`` in another.
    Non-archived models get just the cached status; their metadata is added by
    the collection builder, which owns the field set.
    """
    from backend.state import ARCHIVED_BY_VALUES, _archived_model_keys

    if model_key in _archived_model_keys:
        projected = {"status": "unknown", "archived": True}
        source = _archived_model_keys.get(model_key)
        # ``archived_by`` is a stored string: only the two known sources are
        # served. A corrupt/imported value ('manual\nFORGED', an int, an
        # object) is omitted rather than echoed to every /api/metrics client.
        if isinstance(source, str) and source in ARCHIVED_BY_VALUES:
            projected["archived_by"] = source
        return projected
    return {"status": entry.get("status", "unknown")}


def _summary_entry(entry: dict, projection: dict, scores: dict | None,
                   is_archived: bool, testing_type: str | None,
                   include_card_buckets: bool) -> dict:
    """The per-model collection entry, with archived presentation projected.

    One dict shape for every model: the numeric measurements always stay, the
    presentation group (degradation, health error, testing) is conditional, and
    an archived model replaces the group with its source.
    """
    lt = entry.get("last_test") or {}
    if is_archived:
        lt = archived_last_test(lt)
    d = {
        "status": projection["status"],
        "testing": False if is_archived else testing_type is not None,
        "uptime_pct": entry.get("uptime_pct"),
        "last_benchmark_epoch": entry.get("last_benchmark_epoch"),
        "last_success_epoch": entry.get("last_success_epoch"),
        "data_start_epoch": entry.get("first_ts_epoch"),
        "available_ranges": _compute_available_ranges(entry),
        "history_ranges": _compute_history_ranges(entry),
        "health_enabled": c.health_enabled,
        "health_ts_epoch": entry.get("last_health_epoch"),
        "health_success": entry.get("last_health_success"),
        "health_ttft_ms": entry.get("last_health_ttft_ms"),
        "health_request_id": entry.get("last_health_request_id"),
        "health_success_epoch": entry.get("last_health_success_epoch"),
        "scores": scores,
        "trends": ui_trends(entry.get("trends", {})),
        "last_test": lt,
        "last_audit_result": lightweight_audit(entry.get("last_audit_result")),
        "last_audit_epoch": entry.get("last_audit_epoch"),
    }
    if is_archived:
        d.update({key: projection[key] for key in ("archived", "archived_by") if key in projection})
    he = entry.get("last_health_error")
    if he is not None and not is_archived:
        d["health_error"] = he
    ds = entry.get("degraded_source")
    if ds is not None and not is_archived:
        d["degraded_source"] = ds
    dgs = entry.get("degraded_since")
    if dgs is not None and not is_archived:
        d["degraded_since"] = dgs
    tds = entry.get("tps_degraded_since")
    if tds is not None and not is_archived:
        d["tps_degraded_since"] = tds
    ttftds = entry.get("ttft_degraded_since")
    if ttftds is not None and not is_archived:
        d["ttft_degraded_since"] = ttftds
    if testing_type is not None and not is_archived:
        d["testing_type"] = testing_type
    if include_card_buckets and not is_archived:
        d["card_buckets"] = cached_card_buckets(entry)
    return d


def build_summary_response(providers: list[str] | None = None, detail_providers: list[str] | None = None, include_card_buckets: bool = False) -> dict:
    """Build collection-mode metrics response (no history arrays).

    Returns {model_key: {status, testing, testing_type, scores, trends,
    last_test, card_buckets, ...}, "providers": {name: {scores, trends,
    since_ts, counts, total}}, "_snapshot_ts": <server build time>}, filtered
    by provider names if specified.

    providers controls which provider summaries are returned (and per-model
    data when detail_providers is not set). detail_providers, if set (even
    empty), limits per-model data to those providers so collapsed/deferred
    providers get headers/scores without the per-model payload; pass
    detail_providers=[] for summaries-only (no per-model data at all).
    last_success_test is excluded - not used by cards or modal.

    ``_snapshot_ts`` is the client's one ordering fact for two copies of this
    body and for a live WS event, which carries the same server clock as
    ``_ts_epoch``. It is taken before any entry is read, so a payload can never
    claim to be newer than the state it describes; both sides then compare
    server time only, never the browser clock.
    """
    from backend.state import model_cache

    snapshot_ts = time.time()
    safe = {}
    model_filter = detail_providers if detail_providers is not None else providers
    skip_models = detail_providers is not None and not detail_providers
    provider_accum: dict[str, list[tuple[dict, dict | None]]] = {}
    for k, entry in list(model_cache.items()):
        pname, _ = parse_model_key(k)
        projection = _status_projection(k, entry)
        is_archived = bool(projection.get("archived"))
        in_provider_filter = not providers or pname in providers
        in_model_filter = not model_filter or pname in model_filter
        scores = cached_range_scores(entry) if (in_model_filter and not skip_models) or in_provider_filter else None
        if in_provider_filter and not is_archived:
            provider_accum.setdefault(pname, []).append((entry, scores))
        if skip_models or not in_model_filter:
            continue
        testing_type = _testing_type(entry)
        safe[k] = _summary_entry(
            entry, projection, scores, is_archived, testing_type,
            include_card_buckets,
        )
    safe["providers"] = compute_provider_summaries(providers, pre_accumulated=provider_accum)
    safe["_snapshot_ts"] = snapshot_ts
    return safe


@dataclass(frozen=True)
class ChartReadPlan:
    """One chart request's frozen read shape.

    The cross-layer contract between ``routes.get_metrics`` (admission) and
    ``build_chart_response`` (execution). ``wide`` is a property, not a stored
    field: it is derived from the same two facts the builder keys its read on,
    so no plan can claim one admission shape while the builder opens another.
    ``detail`` only shapes the response; it never selects the read.

    ``records`` is the only snapshot of ``recent_history``: a result write trims
    the live list, so the builder filters this tuple instead of re-reading the
    entry. It is the entire in-memory record set the RAM branch may aggregate;
    a wide plan (uncovered, or the SQL-only health view) stores no copy because
    it never aggregates it. The builder derives ``range_records`` and
    ``all_records`` from this tuple with the shared in-range/``bench_only``/
    ``final_checks`` predicates, so plan creation does no per-record filtering
    on the event loop.
    """

    model_key: str
    since: float
    until: float | None
    detail: str
    test_type: str
    history_covers: bool
    is_health_view: bool
    records: tuple[dict, ...]

    @property
    def wide(self) -> bool:
        """The page-less whole-window read shape, derived, never stored."""
        return self.is_health_view or not self.history_covers

    def require_request(self, model_key: str, detail: str, test_type: str,
                        until: float | None) -> None:
        """Raise when this plan was built for a different request.

        ``since`` is deliberately not compared: the plan stores the resolved
        default (card = oldest ``recent_history``, modal = ``first_ts_epoch``),
        which legitimately differs from the caller's raw argument.
        """
        if self.model_key != model_key:
            raise ValueError("chart read plan belongs to a different model")
        if self.detail != detail:
            raise ValueError("chart read plan was built for a different detail")
        if self.test_type != test_type:
            raise ValueError("chart read plan was built for a different test type")
        if self.until != until:
            raise ValueError("chart read plan was built for a different until")


def plan_chart_read(model_key: str, since: float | None, until: float | None,
                    detail: str, test_type: str) -> ChartReadPlan | None:
    """Resolve one chart request's effective window and read shape.

    The single owner of the chart cost model. ``routes.get_metrics`` admits a
    request on ``plan.wide`` and passes the same plan to
    ``build_chart_response``, so the admission decision and the read the builder
    opens cannot disagree. ``wide`` means the page-less whole-window read
    (``db.chart_read``: cold metadata plus chunk decode under
    ``MAX_WINDOW_ROWS``), and it is owned by the data, not the request label:
    ``detail`` only shapes the response, so a ``type=card`` chart with a
    ``since`` older than ``recent_history`` costs exactly what the same modal
    costs. The health view stays wide because its bucketing is SQL-only today
    (see ``build_chart_response``), even when its rows are in
    ``recent_history``.

    Returns ``None`` when the model is not in ``model_cache``; the builder owns
    the 404 and the route takes no slot for it.
    """
    from backend.state import model_cache

    entry = model_cache.get(model_key)
    if not entry:
        return None

    now = time.time()
    if since is None or since <= 0:
        # Card charts default to the recent_history window (capped by
        # recent_history_seconds); modal charts to the model's full data range
        # (first_ts_epoch). A model with neither keeps the last-24h fallback.
        # A hot raise is repaired by the reload refill: the new default is the
        # refilled list's oldest record, so it follows the raised window's data
        # and stays a RAM read. Do not floor it at "now - window" - on a normal
        # cadence the trim usually starts a few minutes after that cutoff, and
        # the floor would turn default cards into gated wide reads.
        if detail == "card":
            recent = entry.get("recent_history", [])
            since = (recent[0].get("ts_epoch", recent[0].get("_ts_epoch", now))
                     if recent else now - 86400)
        else:
            since = entry.get("first_ts_epoch") or 0
    if since <= 0:
        since = now - 86400

    # Decide: RAM (recent_history covers the range) or SQL (range exceeds it)?
    # An uncovered decision cannot flip to covered by a trim (records only leave
    # the front), so only a covered RAM plan needs the frozen tuple.
    history = entry.get("recent_history", ())
    oldest = (history[0].get("ts_epoch", history[0].get("_ts_epoch", now))
              if history else None)
    history_covers = oldest is not None and oldest <= since
    is_health_view = test_type == "health"
    records = tuple(history) if history_covers and not is_health_view else ()
    return ChartReadPlan(
        model_key=model_key,
        since=since,
        until=until,
        detail=detail,
        test_type=test_type,
        history_covers=history_covers,
        is_health_view=is_health_view,
        records=records,
    )


def build_chart_response(model_key: str, since: float | None, buckets: int,
                         detail: str = "card", test_type: str = "benchmark",
                         view: str = "speed", until: float | None = None,
                         plan: ChartReadPlan | None = None) -> dict:
    """Build single-model chart data response with bucketed aggregation.

    Uses RAM-based bucketing for ranges within recent_history and SQL-based
    bucketing for ranges that exceed it (or for the SQL-only health view).
    view determines which metrics are aggregated ("speed", "consistency",
    "scores", "health"). until is an optional upper bound on ts_epoch for
    date-range filtering.

    ``plan`` is ``plan_chart_read``'s answer, used verbatim: the effective
    since, the coverage decision, and the snapshotted records are not recomputed
    when it is given. The route computes the plan once for admission and passes
    it here, so a concurrent recent_history trim cannot change the records or
    the read shape between the two layers. Direct callers omit it and get the
    same plan computed inside this call.
    """
    from backend import db
    from backend.state import model_cache

    entry = model_cache.get(model_key)
    if not entry:
        return {"error": "Model not found"}, 404

    if plan is None:
        plan = plan_chart_read(model_key, since, until, detail, test_type)
        if plan is None:
            return {"error": "Model not found"}, 404
    else:
        plan.require_request(model_key, detail, test_type, until)

    projection = _status_projection(model_key, entry)
    is_archived = bool(projection.get("archived"))

    since = plan.since
    until = plan.until
    history_covers = plan.history_covers
    is_health_view = plan.is_health_view
    # The plan's tuple is the one recent_history snapshot. Apply the in-range
    # and finals predicates here, on the worker thread, so plan creation stays a
    # cheap event-loop operation and the records the build sees cannot move.
    in_range = [r for r in plan.records
                if (r.get("_ts_epoch") or r.get("ts_epoch") or 0) >= since
                and (until is None or (r.get("_ts_epoch") or r.get("ts_epoch") or 0) <= until)]
    range_records = bench_only(in_range)
    all_records = final_checks(in_range)
    data_until = 0  # Max timestamp in chart data, for bounding cross-type markers
    bucket_width = 0

    # A SQL-backed response owns one read snapshot and one materialized cold row
    # set (``db.chart_read``): the primary range, the cross-type overlay, and
    # the reliability counts are sub-queries of it. A RAM-backed response takes
    # ``db.raw_read`` instead: its one overlay query runs on the same snapshot
    # but over raw rows only, so a covered range never looks at cold metadata.
    if plan.wide:
        read_scope = db.chart_read(model_key, since, until)
    else:
        # The RAM branch aggregates these in-memory records directly, so the
        # cold path's pre-decode ceiling never runs for it: apply the same one
        # hard bound here, before any bucketing or scoring touches the rows.
        # ``st`` is read at call time so the enforced policy is one attribute,
        # not a second import-time copy of the limit.
        if len(all_records) > st.MAX_WINDOW_ROWS:
            return {"error": WINDOW_TOO_LARGE_ERROR}, 400
        read_scope = db.raw_read(model_key, since, until)
    try:
        with read_scope as read:
            if is_health_view:
                # Health rows ARE appended to recent_history, but health
                # bucketing is SQL-only today (the exact rates and markers come
                # from the reader's queries), so this view is always wide. A RAM
                # health path would be a separate feature; the plan must not
                # pretend one exists.
                health_range = db.query_time_range(model_key, "health", since, until, read=read)
                _, _, bucket_width = _bucket_params(*health_range, buckets) if health_range else (0, 0, 1)
                bucket_data = db.query_bucketed_health(model_key, since, bucket_width, flat=(detail == "card"), until=until, read=read)
                # Exact marker counts come from the reader's exact (pre-rounding)
                # ratio. The rates themselves are rounded once, at the publication
                # boundary after the cross-type marker merge below, which recomputes
                # them from the exact counts; rounding here would let the merge publish
                # a raw 2/3 as 0.6666666666666666.
                for b in bucket_data:
                    _publish_exact_counts(b, b.get("available_rate"), b.get("degraded_rate"))
                bucket_data = _trim_empty_buckets(bucket_data)
                # No benchmark records are loaded here, so neither range value exists.
                scores = trends = None
                if health_range:
                    data_until = health_range[1]
            elif history_covers:
                # RAM-based bucketing (data-range-aware)
                ts_vals = [r.get("_ts_epoch") or r.get("ts_epoch") or 0 for r in range_records
                           if r.get("_ts_epoch") or r.get("ts_epoch")]
                # The requested count is the grid's cell count, not a hint: capping it
                # at the record count changed every cell width and made the RAM path
                # disagree with SQL on ts/count/bands/R for buckets > records. Both
                # paths honour the request; empty cells are omitted by the shared
                # filters, so a 20-bucket chart with 3 records still plots 3 points.
                effective_buckets = max(buckets, 1)
                if ts_vals:
                    _, _, bucket_width = _bucket_params(min(ts_vals), max(ts_vals), effective_buckets)
                    data_until = max(ts_vals)
                bucket_data = compute_bucketed_history(range_records, effective_buckets, detail, view)
                scores = range_scores(range_records, reliability_records=all_records)
                # Modal trends describe exactly this range. A range with no
                # benchmark rows has no range-scoped C/S window, so it must not
                # borrow the entry's card-window map; ``compute_trends`` still
                # computes the R trend from the in-range final checks.
                trends = (
                    compute_trends(range_records, reliability_records=all_records)
                    if detail == "modal" else {}
                )
                if view == "scores" and bucket_width > 0:
                    _apply_scores_reliability(
                        bucket_data, _cell_check_counts(all_records, bucket_width),
                        bucket_width, detail,
                    )
            else:
                # SQL-based bucketing - compute bucket width from actual data range
                bench_range = db.query_time_range(model_key, test_type or "benchmark", since, until, read=read)
                _, _, bucket_width = _bucket_params(*bench_range, buckets) if bench_range else (0, 0, 1)
                bucket_data = db.query_bucketed_history(model_key, since, bucket_width, test_type, detail, view, until=until, read=read)
                bucket_data = _trim_empty_buckets(bucket_data)
                # Published rates are rounded once; reliability is computed from the
                # exact SQL rates so the RAM and SQL paths agree on R.
                _finalize_sql_buckets(bucket_data, detail, view)
                # Also load raw benchmark records for C/S. That fetch is capped at
                # `history_query_limit`, but R's scope is every final check in the
                # range, so R and its trend come from the exact two-step count read
                # below (never from a same-size all-check record fetch that would be
                # discarded). The window is the newest finals; an ascending LIMIT
                # would describe the oldest rows of a long range.
                cap = c.history_query_limit
                range_records = db.get_model_history(
                    model_key, cap, test_type="benchmark", since=since, until=until,
                    columns=_RANGE_RECORD_COLUMNS, sort="-time", finals_only=True,
                    read=read,
                )
                range_records.reverse()
                counts = db.query_range_reliability(model_key, since, until, read=read)
                scores = range_scores(range_records, reliability_records=range_records)
                scores["reliability"] = _reliability_from_counts(counts)
                # Same rule on the SQL path: the card window's stored map describes
                # a different range. Only the range-scoped benchmark windows are
                # computed here; no rows means no C/S window, and the exact counts
                # below may still contribute the R trend alone.
                trends = (
                    compute_trends(range_records, reliability_records=[])
                    if detail == "modal" else {}
                )
                if detail == "modal":
                    # The R trend splits the exact all-check windows, so it describes
                    # the complete range even when the benchmark list is capped or
                    # absent. A window too small for the trend floor contributes no
                    # arrow (the capped-list fallback could not have produced one
                    # either: an empty recent window means a single final check).
                    trends = _exact_reliability_trend(counts, trends)
                if bench_range:
                    data_until = bench_range[1]
                if view == "scores" and bucket_width > 0:
                    # All-check cell counts from SQLite: the SQL half of the same map
                    # ``_cell_check_counts`` builds for RAM.
                    cell_counts = {
                        row["bucket_ts"]: (row["count"], row["available_count"], row["degraded_count"])
                        for row in db.query_bucketed_reliability(model_key, since, bucket_width, until=until, read=read)
                    }
                    cell_counts = {
                        _cell_index(bucket_ts, bucket_width): counts
                        for bucket_ts, counts in cell_counts.items()
                    }
                    _apply_scores_reliability(bucket_data, cell_counts, bucket_width, detail)

            # Attach cross-type overlay data, bounded by the newest plotted primary
            # cell (not the newest primary record) so a cross-type check inside the last
            # cell is included. A user-selected `until` still caps the bound.
            overlay_until = _overlay_until(data_until, bucket_width, until)
            if bucket_data and overlay_until and bucket_width > 0:
                since_val = since if since else 0
                if is_health_view:
                    bench_markers = db.query_markers_bucketed(model_key, "benchmark", since_val, overlay_until, bucket_width, read=read)
                    _attach_markers(bucket_data, bench_markers, bucket_width)
                    _attach_cross_ttft(bucket_data, model_key, since_val, overlay_until, bucket_width, detail, "benchmark", db, read=read)
                elif view == "speed":
                    _attach_cross_ttft(bucket_data, model_key, since_val, overlay_until, bucket_width, detail, "health", db, read=read)
    except cold_db.ColdWindowTooLarge:
        # The window is over the one hard safety ceiling, enforced by
        # ``_cold_rows`` before it decodes a chunk. Returning 400 costs one
        # indexed COUNT instead of the aggregation the ceiling exists to
        # avoid; the message owner is ``state`` so the published 400 cause
        # and the served sentence cannot drift.
        return {"error": WINDOW_TOO_LARGE_ERROR}, 400

    if is_health_view:
        # One publication boundary for health rates: the cross-type merge above
        # rewrites available/degraded from exact integer counts, so every
        # bucket leaves with the same 3-dp rate every other view publishes.
        for b in bucket_data:
            b["available_rate"] = round_bucket_rate(b.get("available_rate"))
            if b.get("degraded_rate") is not None:
                b["degraded_rate"] = round_bucket_rate(b["degraded_rate"])

    # Remove buckets without the primary metric for this view
    bucket_data = _filter_no_primary(bucket_data)

    # Strip internal bucket fields before sending to client
    for b in bucket_data:
        b.pop("bucket_ts", None)

    result = {
        "model_key": model_key,
        "status": projection["status"],
        "uptime_pct": entry.get("uptime_pct"),
        "scores": scores,
        "range_start": since,
        "buckets": bucket_data,
    }
    if is_archived:
        result.update({key: projection[key] for key in ("archived", "archived_by") if key in projection})
    ds = entry.get("degraded_source")
    if ds is not None and not is_archived:
        result["degraded_source"] = ds
    dgs = entry.get("degraded_since")
    if dgs is not None and not is_archived:
        result["degraded_since"] = dgs
    tds = entry.get("tps_degraded_since")
    if tds is not None and not is_archived:
        result["tps_degraded_since"] = tds
    ttftds = entry.get("ttft_degraded_since")
    if ttftds is not None and not is_archived:
        result["ttft_degraded_since"] = ttftds
    if detail == "modal":
        result["trends"] = ui_trends(trends)
    return result


def build_history_response(model_key: str, before: float | None = None,
                           limit: int = 50, test_type: str = "benchmark",
                           since: float | None = None, until: float | None = None,
                           sort: str | None = None,
                           before_id: int | None = None) -> dict:
    """Build raw history rows response for the detail table.

    Returns newest rows first with cursor-based pagination via the composite
    (before, before_id) pair. since/until bound ts_epoch for date-range
    filtering. sort applies server-side ordering (dash-prefix format). Fetches
    cap+1 rows to detect has_more without a second query.

    Pagination is a timeline operation: the cursor compares
    ``(ts_epoch, id)``, so supplying a cursor with a sort that adds another key
    (e.g. ``time,-tps``) is rejected with 400 rather than silently ignoring the
    extra keys or keying the cursor by them. ``before_id`` without ``before`` is
    also refused: on its own it cannot say which side of the page it points to.
    ``db.cursor_sort_error`` is the one rule; this builder owns the HTTP mapping.

    ``test_results.id`` is a SQLite rowid that ``_row_to_dict()`` strips as a
    DB-internal field. Pagination needs a deterministic cursor for rows sharing
    ``ts_epoch``, so ``get_model_history`` re-exposes it as ``row_id`` when the
    id column is requested (the column list below is the only place that does).
    """
    from backend import db
    from backend.state import model_cache

    cursor_error = db.cursor_sort_error(sort, before, before_id)
    if cursor_error:
        return {"error": cursor_error}, 400

    entry = model_cache.get(model_key)
    if not entry:
        return {"error": "Model not found"}, 404
    projection = _status_projection(model_key, entry)

    cap = min(limit, c.history_query_limit)
    # finals_only stays False: the history table is a diagnostic log and shows
    # retry attempts. Scores/trends/charts request finals only.
    try:
        rows = db.get_model_history(model_key, cap + 1, test_type=test_type,
                                    before=before, before_id=before_id,
                                    since=since, until=until, sort=sort,
                                    columns=db._HISTORY_TABLE_COLS, finals_only=False)
    except cold_db.ColdWindowTooLarge:
        # A non-time sort has no cursor, so the page budget cannot bound what
        # the bridge decodes: the whole-window ceiling refuses it instead of
        # decoding a model's history for 50 rows. Same message owner as the
        # chart refusal, so both surfaces print the server's one sentence.
        return {"error": WINDOW_TOO_LARGE_ERROR}, 400
    has_more = len(rows) > cap
    history = rows[:cap]

    # The provider is a fact of the model key, not of the page. Deriving it from
    # the first row answered `provider: null` for a registered model whenever its
    # page was empty (a test type with no rows yet) or its rows predated the
    # column, and the envelope could disagree with the registry entry the 404
    # check above just resolved. `parse_model_key` is the key grammar's owner.
    provider_name, _ = parse_model_key(model_key)
    for row in history:
        row.pop("provider", None)
        row.pop("model_key", None)

    response = {
        "provider": provider_name,
        "has_more": has_more,
        "history": history,
    }
    # An archived model has no live status; the envelope carries the same
    # unknown/archived projection as the collection and chart shapes. The rows
    # themselves are untouched historical measurements, not current status.
    if projection.get("archived"):
        response.update({key: projection[key] for key in ("status", "archived", "archived_by") if key in projection})
    return response


_MODEL_INFO_SUMMARY_FIELDS = (
    "supports_vision", "supports_tools", "supports_structured_output",
    "supports_cache", "thinking", "quantization",
    "context_window", "output_context", "param_count", "num_experts",
)


_PROBE_BOOL_FIELDS = frozenset((
    "supports_vision", "supports_tools", "supports_structured_output", "supports_cache",
))
_PROBE_STRING_FIELDS = frozenset((
    "served_by", "quantization", "engine_version", "served_model", "fp_server", "fp_features",
))


def _probe_has_evidence(probe) -> bool:
    """Whether a probe result carries observations that may override metadata.

    A failed probe parsed nothing, so every field it lacks is unknown rather
    than false. Rows are written with an explicit ``success`` flag; a missing
    flag (legacy row) is treated as evidence so an old successful probe keeps
    its meaning.
    """
    return bool(probe) and probe.get("success") is not False


def _canonical_thinking(model_info_thinking, probe) -> str | None:
    """Merge declared thinking with a probe verdict at its single owner.

    ``probe`` is the full probe result so a failed run can never veto a
    declared capability. A non-empty declared string (e.g. "budget:4096") is
    the baseline and survives a positive probe; the probe only fills when the
    declaration is absent. A probe ``False`` is evidence of absence and vetoes
    a declared value (represented as None, the codebase's disabled form).
    """
    declared = normalize_thinking(model_info_thinking)
    if _probe_has_evidence(probe):
        probe_thinking = probe.get("thinking")
        if probe_thinking is False:
            return None
        if probe_thinking is True and declared is None:
            return "enabled"
    return declared


def _merge_declared_and_probe(mi, probe, overrides=None) -> dict:
    """Single merge rule for stored observations and probe observations.

    The stored observation (``model_info_cache``) is the baseline and a probe
    observation may refine it: a positive tool call asserts tools, while a prose
    answer arrives as None and leaves the stored value intact. Probe-only
    strings fill gaps and never overwrite a stored value.

    ``overrides`` is ``models.registry_metadata_overrides(model_key)`` and is
    applied **last**: a metadata key models.yaml declares explicitly is the
    single authority for that fact, so neither the store nor a probe can
    republish the opposite value while the declaration is present. The overlay
    covers every key of the config metadata vocabulary, including prices (the
    summary vocabulary is a subset; the detail keeps all nine).
    """
    mi = mi or {}
    entry = {}
    for f in _MODEL_INFO_SUMMARY_FIELDS:
        v = mi.get(f)
        if v is None:
            continue
        if f in _PROBE_BOOL_FIELDS:
            entry[f] = bool(v)
        elif f != "thinking":
            entry[f] = v
    for f in (*_PROBE_STRING_FIELDS, "tensor_parallel"):
        v = mi.get(f)
        if v is not None:
            entry[f] = v

    canonical = _canonical_thinking(mi.get("thinking"), probe)
    if canonical is not None:
        entry["thinking"] = canonical

    if _probe_has_evidence(probe):
        for f in _PROBE_BOOL_FIELDS:
            pv = probe.get(f)
            if pv is not None:
                entry[f] = bool(pv)
        for f in (*_PROBE_STRING_FIELDS, "tensor_parallel"):
            pv = probe.get(f)
            if pv is not None and f not in entry:
                entry[f] = pv

    for f, v in (overrides or {}).items():
        entry[f] = bool(v) if f in _PROBE_BOOL_FIELDS else v
    return entry


def build_model_info_summary() -> dict:
    """Build lightweight capability summary for all models.

    Returns a dict keyed by model_key with fields needed for card capability
    badges and served-by info. Iterates the current registry (the sole
    membership owner), merges each model's stored observations with the latest
    probe result from model_cache, then applies the registry's explicit
    metadata overrides (the sole authority for a config fact) as the last step.
    A cache entry (or probe result) for a key the registry no longer contains is
    never published, so a retained durable row cannot outlive its model.
    Used by GET /api/model-info (no model param), ETag-cached; a registry sync
    invalidates that cache even when no metadata column moved.
    """
    from backend.models import registry_metadata_overrides
    from backend.state import model_cache, model_info_cache, model_registry

    result = {}
    for registered in model_registry:
        mk = registered.get("id")
        if not mk or mk in result:
            continue
        mc = model_cache.get(mk)
        probe = mc.get("last_probe_result") if mc else None
        entry = _merge_declared_and_probe(
            model_info_cache.get(mk), probe, registry_metadata_overrides(mk)
        )
        if entry:
            result[mk] = entry

    return result


def build_model_info_detail(model_key: str) -> dict | None:
    """Build full model_info detail for a single model.

    Returns a dict with all model_info fields plus the merged probe result and
    the registry's explicit metadata overrides applied last (all nine keys,
    including prices), or None if the key is not in the registry or the model
    has no stored metadata and no probe data. The registry is the sole
    membership owner: a retained durable row for a removed model must answer the
    route's 404 instead of being served. Used by GET /api/model-info?model=X -
    NOT cached (fresh per request). Probe history is fetched separately in the
    route handler when history=1.
    """
    from backend import model_info
    from backend.models import registry_metadata_overrides
    from backend.state import model_cache, model_info_cache, model_registry, strip_internal

    if not any(entry.get("id") == model_key for entry in model_registry):
        return None

    mi = model_info_cache.get(model_key, {})
    mc = model_cache.get(model_key)
    probe = mc.get("last_probe_result") if mc else None

    if not mi and not probe:
        return None

    merged = _merge_declared_and_probe(mi, probe, registry_metadata_overrides(model_key))
    latest = {**mi, **merged}
    # The serving half of the price bound: a hot code deploy never re-runs the
    # lifespan, so a cache filled before the bound existed (and a row the v41
    # repair has not reached) would otherwise be published from here. Applied
    # after the declaration overlay, so a config override is bounded by the
    # same rule; reported once per model and field, not once per request.
    model_info.bounded_prices(latest, model_key=model_key, warn_once=True)
    # A probe that positively observed no reasoning must clear the declared
    # claim even though the declared dict still contains it.
    if "thinking" not in merged:
        latest.pop("thinking", None)
    for f in _PROBE_BOOL_FIELDS:
        if latest.get(f) is not None:
            latest[f] = bool(latest[f])

    if _probe_has_evidence(probe):
        for f in ("reasoning_field", "system_fingerprint"):
            pv = probe.get(f)
            if pv is not None and f not in latest:
                latest[f] = pv

    return strip_internal(latest)
