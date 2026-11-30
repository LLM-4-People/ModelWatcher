"""Measurement accuracy and unit invariants.

These tests lock the semantics that dashboard numbers depend on: tier
boundaries, trend direction, status ownership, token validation, tooltip
units, and sorting. Each one encodes a defect that was observed in the code
or the API contract.
"""
import asyncio
import base64
import time

import pytest

from backend import db
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.notifications import _fmt_metric_value
from backend.state import THINK_END, c, model_cache, strip_internal
from backend.stats import (
    CARD_VIEW_METRICS,
    _median_trend,
    _merge_declared_and_probe,
    _sliding_medianCompare,
    bench_only,
    cached_card_buckets,
    cached_range_scores,
    compute_bucketed_history,
    compute_trends,
    find_critical_metrics,
    tier_idx,
)
from backend.streaming import (
    _compute_itl_statistics,
    _TokenCounts,
    compute_stream_metrics,
    extract_completion_tokens,
    split_thinking,
    strip_health_metrics,
)
from backend.validation import validate_push_key


def _record_for_db(ts, *, tps=50.0, ttft=100.0, test_type="benchmark", retry_attempt=None):
    record = {
        "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": test_type,
        "available": True,
        "success": True,
        "degraded": False,
        "tps": tps,
        "ttft_ms": ttft,
    }
    if retry_attempt is not None:
        record["retry_attempt"] = retry_attempt
        record["retry_total"] = 1
    return record


def test_strip_internal_preserves_falsy_values_and_does_not_mutate():
    source = {
        "a": 1,
        "b": None,
        "zero": 0,
        "false": False,
        "empty": "",
        "id": 9,
        "rn": 2,
        "error_trace": "trace",
        "_ts_epoch": 1.0,
        "trends_json": "{}",
    }
    cleaned = strip_internal(source)

    assert cleaned == {"a": 1, "zero": 0, "false": False, "empty": ""}
    # The caller's record must not be modified.
    assert source["error_trace"] == "trace"
    assert source["id"] == 9


@pytest.mark.parametrize(
    "value, thresholds, higher_is_better, expected",
    [
        (100, [100, 50, 30, 15, 0], True, 0),
        (99.9, [100, 50, 30, 15, 0], True, 1),
        (50, [100, 50, 30, 15, 0], True, 1),
        (49.9, [100, 50, 30, 15, 0], True, 2),
        (1000, [1000, 3000, 5000, 10000, 0], False, 1),
        (999.9, [1000, 3000, 5000, 10000, 0], False, 0),
        (5000, [1000, 3000, 5000, 10000, 0], False, 3),
        (None, [100, 50, 30, 15, 0], True, -1),
        (10, [], True, -1),
    ],
)
def test_tier_idx_boundaries(value, thresholds, higher_is_better, expected):
    assert tier_idx(value, thresholds, higher_is_better) == expected


def test_parse_sort_time_is_ascending_without_conflicting_clause():
    assert db.parse_sort("time") == "ts_epoch ASC, id ASC"
    assert "DESC" not in db.parse_sort("time")


def test_parse_sort_unknown_falls_back_to_newest_first():
    assert db.parse_sort("nonsense") == "ts_epoch DESC, id DESC"


def test_notification_units():
    assert _fmt_metric_value("burst_arrival_pct", 30.0).endswith("30.0%")
    assert _fmt_metric_value("effective_itl_tail_ratio", 4.2).endswith("4.2×")
    assert _fmt_metric_value("chunk_token_ratio", 3.0).endswith("3.0×")
    assert _fmt_metric_value("stall_count", 2) == "Stalls: 2"


@pytest.mark.parametrize(
    "usage, is_anthropic, max_tokens, expected",
    [
        ({"completion_tokens": 500}, False, 1000, 500),
        ({"output_tokens": 500}, True, 1000, 500),
        ({"completion_tokens": 0}, False, 1000, None),
        ({"completion_tokens": -1}, False, 1000, None),
        ({"completion_tokens": 1201}, False, 1000, None),
        ({"completion_tokens": 1200}, False, 1000, 1200),
        (None, False, 1000, None),
        ({}, False, 1000, None),
    ],
)
def test_completion_token_validation(usage, is_anthropic, max_tokens, expected):
    assert extract_completion_tokens(usage, is_anthropic, max_tokens) == expected


def test_split_thinking_reasoning_boundary():
    content, reasoning, ended = split_thinking(None, f"reasoning{THINK_END}answer", False)
    assert (content, reasoning, ended) == ("answer", "reasoning", True)


def test_split_thinking_promotes_reasoning_after_boundary():
    content, reasoning, ended = split_thinking(None, "late reasoning", True)
    assert (content, reasoning, ended) == ("late reasoning", None, True)


def test_split_thinking_content_only_boundary():
    content, reasoning, ended = split_thinking(f"reasoning{THINK_END}answer", None, False)
    assert (content, reasoning, ended) == ("answer", "reasoning", True)


def test_split_thinking_whitespace_answer_is_none():
    content, reasoning, ended = split_thinking(f"reasoning{THINK_END}   ", None, False)
    assert content is None
    assert reasoning == "reasoning"
    assert ended is True


@pytest.mark.parametrize(
    "old_source, test_type, available, degraded, retry, expected",
    [
        (None, "benchmark", True, False, None, ("online", None)),
        (None, "benchmark", True, True, None, ("degraded", "benchmark")),
        (None, "benchmark", False, False, None, ("error", None)),
        # A clean health success must not clear benchmark-owned degradation.
        ("benchmark", "health", True, False, None, ("degraded", "benchmark")),
        ("health", "health", True, False, None, ("online", None)),
        (None, "health", False, False, None, ("error", None)),
        # Retries always degrade, and a health retry preserves benchmark ownership.
        (None, "benchmark", False, False, 0, ("degraded", "benchmark")),
        ("benchmark", "health", False, False, 1, ("degraded", "benchmark")),
        ("health", "health", False, False, 1, ("degraded", "health")),
        # Reachable but not successful (reasoning-only 200) is not downtime.
        (None, "benchmark", True, False, None, ("online", None)),
    ],
)
def test_status_machine(old_source, test_type, available, degraded, retry, expected):
    assert db._derive_status_from_result(
        old_source, test_type, available, degraded, retry
    ) == expected


def test_compute_trends_improving_when_records_are_oldest_first():
    reload_config()
    records = [
        {"ts_epoch": i, "test_type": "benchmark", "available": True, "tps": 10 + i * 8}
        for i in range(12)
    ]
    trends = compute_trends(records)
    assert trends["tps"]["direction"] == "improving"


def test_compute_trends_degrading_when_tps_falls():
    reload_config()
    records = [
        {"ts_epoch": i, "test_type": "benchmark", "available": True, "tps": 100 - i * 8}
        for i in range(12)
    ]
    trends = compute_trends(records)
    assert trends["tps"]["direction"] == "degrading"


@pytest.mark.parametrize(
    "baseline, recent, hib, threshold, direction, change",
    [
        # Higher-is-better: the raw delta is already the improvement sign.
        ([10.0] * 5, [100.0] * 5, True, 5.0, "improving", 90.0),
        ([100.0] * 5, [10.0] * 5, True, 5.0, "degrading", -90.0),
        # Lower-is-better: the sign follows the improvement direction, not the
        # raw metric movement. Rising TTFT is degrading and negative.
        ([100.0] * 5, [1000.0] * 5, False, 500.0, "degrading", -900.0),
        ([1000.0] * 5, [100.0] * 5, False, 500.0, "improving", 900.0),
    ],
)
def test_sliding_median_change_is_sign_aware(baseline, recent, hib, threshold,
                                             direction, change):
    """trendDelta renders the sign; an absolute change was wrong for TTFT."""
    result = _sliding_medianCompare(baseline, recent, hib, threshold)
    assert result["direction"] == direction
    assert result["change"] == change


@pytest.mark.parametrize(
    "declared, probe, expected",
    [
        # A declared rich string survives a positive probe verdict.
        ("budget:4096", {"success": True, "thinking": True}, "budget:4096"),
        # The probe fills an absent declaration.
        (None, {"success": True, "thinking": True}, "enabled"),
        # A false verdict is evidence of absence and vetoes a declaration.
        ("enabled", {"success": True, "thinking": False}, None),
        ("budget:4096", {"success": True, "thinking": False}, None),
        # A failed probe has no verdict and cannot veto.
        ("budget:4096", {"success": False, "thinking": False}, "budget:4096"),
        # Nothing declared, nothing observed.
        (None, None, None),
    ],
)
def test_declared_thinking_string_survives_probe_merge(declared, probe, expected):
    mi = {"thinking": declared} if declared is not None else {}
    entry = _merge_declared_and_probe(mi, probe)
    assert entry.get("thinking") == expected


def test_compute_trends_reliability_badge_has_a_direction():
    """Reliability is a model_state column, not a test_results column.

    Regression: it was left in the column-driven loop only, so the branch never
    ran and ui_trends() shipped no reliability arrow, permanently.
    """
    reload_config()
    records = [
        {
            "ts_epoch": i,
            "test_type": "benchmark",
            "available": True,
            "degraded": i < 9,
            "tps": 40.0,
            "ttft_ms": 500.0,
            "consistency_score": 40.0 + i,
            "speed_score": 40.0 + i,
        }
        for i in range(12)
    ]
    trends = compute_trends(records)
    assert {"consistency_score", "speed_score", "reliability_score", "since_ts"} <= set(trends)
    assert trends["reliability_score"]["direction"] == "improving"


def test_bench_only_drops_health_checks_and_retry_attempts():
    """Retries are diagnostic rows, not measurements for scores/trends/charts."""
    records = [
        {"test_type": "benchmark", "retry_attempt": None, "tps": 10},
        {"test_type": "benchmark", "retry_attempt": 0, "tps": 999},
        {"test_type": "health", "retry_attempt": None, "ttft_ms": 10},
        {"test_type": "health", "retry_attempt": 1, "ttft_ms": 10},
    ]
    assert bench_only(records) == [records[0]]


def test_modal_range_query_excludes_retry_attempts(fresh_db):
    """A short SQL range must not score partial retries.

    The history table keeps retries (it is a diagnostic log); scores, trends,
    and charts use finals only.
    """
    reload_config()
    now = 10_000.0
    for i in range(3):
        db.insert_result("P::finals", _record_for_db(now - 30 + i * 10, tps=10.0 + i))
    db.insert_result(
        "P::finals",
        _record_for_db(now - 5, tps=999.0, retry_attempt=0),
    )
    db.commit()

    rows = db.get_model_history(
        "P::finals", 50, test_type="benchmark", since=now - 100,
        columns=("ts_epoch", "tps", "retry_attempt"), sort="time", finals_only=True,
    )
    assert [r["tps"] for r in rows] == [10.0, 11.0, 12.0]
    assert all(r.get("retry_attempt") is None for r in rows)

    # The history table keeps its previous behaviour: retries are visible.
    from backend.stats import build_history_response

    key = "P::finals"
    model_cache[key] = make_cache_entry()
    try:
        history = build_history_response(
            key, limit=50, test_type="benchmark", since=now - 100,
        )
        assert any(r.get("retry_attempt") == 0 for r in history["history"])
    finally:
        model_cache.pop(key, None)


def test_sql_and_ram_buckets_describe_the_same_final_record_set(fresh_db):
    """RAM charts plotted retries that the SQL path already excluded."""
    reload_config()
    now = time.time()
    for i in range(4):
        db.insert_result("P::buckets", _record_for_db(now - 40 + i * 10, tps=20.0 + i, ttft=100.0 + i))
    db.insert_result(
        "P::buckets",
        _record_for_db(now - 1, tps=999.0, ttft=9999.0, retry_attempt=0),
    )
    db.commit()

    recent = db.load_all_recent_history(limit=50)["P::buckets"]
    finals = [r for r in recent if r.get("retry_attempt") is None]
    ram = compute_bucketed_history(finals, 4, "card", "speed")

    lo_hi = db.query_time_range("P::buckets", "benchmark", now - 100)
    bucket_width = (lo_hi[1] - lo_hi[0]) / 4
    sql = db.query_bucketed_history(
        "P::buckets", now - 100, bucket_width, "benchmark", "card", "speed",
    )

    assert sum(b["count"] for b in ram) == 4
    assert sum(b["count"] for b in sql) == 4
    # Internal empty buckets carry no rate; both paths must still describe the
    # same four available finals.
    assert sum(round(b["available_rate"] * b["count"]) for b in ram if b["count"]) == 4
    assert sum(round(b["available_rate"] * b["count"]) for b in sql if b["count"]) == 4
    assert max(b.get("tps") or 0 for b in ram) < 999.0
    assert max(b.get("tps") or 0 for b in sql) < 999.0


def test_card_buckets_do_not_compute_a_dead_health_view():
    """Card payloads carried a duplicate benchmark-TTFT 'health' view nobody reads."""
    assert "health" not in CARD_VIEW_METRICS
    reload_config()
    entry = make_cache_entry(
        recent_history=[
            {"ts_epoch": 1000.0 + i, "test_type": "benchmark", "available": True,
             "degraded": False, "tps": 10.0, "ttft_ms": 100.0,
             "raw_p99_itl_ms": 20.0, "chunk_token_ratio": 1.0,
             "consistency_score": 80.0, "speed_score": 90.0}
            for i in range(5)
        ],
        _scores_version=1,
    )
    buckets = cached_card_buckets(entry)
    assert set(buckets) == {"shared", "speed", "consistency", "scores"}


def test_itl_artifact_floor_stays_below_observed_median():
    """A 0.02 ms median was filtered to None with 100% 'burst arrivals'.

    Stall detection must keep using the unfiltered ITLs (10 s gap still counts).
    """
    reload_config()
    token_times = [i * 0.00002 for i in range(30)] + [0.00058 + 10.0]
    tc = _TokenCounts(
        completion_tokens=31,
        per_chunk_tokens=[1] * 31,
        tiktoken_total=31,
        answer_token_estimate=31,
        reasoning_token_estimate=0,
        chunk_token_ratio=1.0,
        chunk_token_cv=0.0,
        chunk_token_max=1,
        token_count_for_tps=31,
    )
    stats = _compute_itl_statistics(
        "fixture", token_times, tc, "benchmark", None, None, 31,
    )
    assert stats.raw_median_itl_ms is not None
    assert stats.burst_arrival_pct < 100
    assert stats.stall_count == 1


@pytest.mark.parametrize("expected_ms", [0.005, 0.02, 0.05, 0.5, 3.0])
def test_itl_summary_rounding_preserves_sub_millisecond_signal(expected_ms):
    """round(x, 1) turned a 0.005 or 0.02 ms median into 0.0.

    Every ITL millisecond summary follows one rule: 1 decimal at or above
    1 ms, 3 decimals below it.
    """
    reload_config()
    token_times = [i * expected_ms / 1000 for i in range(40)]
    tc = _TokenCounts(
        completion_tokens=40,
        per_chunk_tokens=[1] * 40,
        tiktoken_total=40,
        answer_token_estimate=40,
        reasoning_token_estimate=0,
        chunk_token_ratio=1.0,
        chunk_token_cv=0.0,
        chunk_token_max=1,
        token_count_for_tps=40,
    )
    stats = _compute_itl_statistics(
        "fixture", token_times, tc, "benchmark", None, None, 40,
    )
    assert stats.raw_median_itl_ms == expected_ms
    assert stats.raw_avg_itl_ms == expected_ms
    assert stats.raw_p99_itl_ms == expected_ms
    assert stats.effective_median_itl_ms == expected_ms
    assert stats.effective_avg_itl_ms == expected_ms
    assert stats.effective_p99_itl_ms == expected_ms


def _scored_records(n, *, start=0):
    return [
        {
            "ts_epoch": 1000.0 + start + i,
            "test_type": "benchmark",
            "available": True,
            "success": True,
            "degraded": False,
            "tps": 40.0,
            "ttft_ms": 500.0,
            "consistency_score": 60.0 + i,
            "speed_score": 60.0 + i,
        }
        for i in range(n)
    ]


@pytest.mark.parametrize("n", [6, 7, 8, 9])
def test_all_three_score_trends_share_one_sample_floor(n):
    """n=8 dropped only the reliability arrow: its window floor was 3, not 2."""
    reload_config()
    trends = compute_trends(_scored_records(n))
    assert {"consistency_score", "speed_score", "reliability_score"} <= set(trends)


def test_range_score_and_bucket_share_one_exact_record_scope(fresh_db):
    """One modal response used to carry two R values for the same records.

    The range badge read 1-dp availability (85.7) while the bucket read the
    exact count (85.714...), and ``tier_continuous_score`` interpolates, so the
    same cell published 51.7 and 51.8. Both now derive availability from the
    exact record counts, and a stale 1-dp entry uptime cannot leak into the card
    badge either.
    """
    from backend.stats import build_chart_response

    reload_config()
    now = time.time()
    records = _scored_records(4)
    for i, record in enumerate(records):
        record["ts_epoch"] = now - 50 + i
    key = "P::range"
    model_cache[key] = make_cache_entry(
        recent_history=records,
        uptime_pct=50.0,  # a stale 24 h value: not part of this range's score
        first_ts_epoch=records[0]["ts_epoch"],
        _scores_version=1,
    )
    try:
        payload = build_chart_response(
            key, since=now - 50, buckets=1, detail="modal",
            test_type="benchmark", view="scores",
        )
        assert payload["scores"]["reliability"] == 100.0
        assert payload["buckets"][0]["reliability_score"]["avg"] == 100.0

        # Every record is available, so the card's own window says 100 too. The
        # old badge borrowed the entry's 1-dp uptime and said 25.
        card = cached_range_scores(model_cache[key])
        assert card["reliability"] == 100.0

        # Exact counts, not a rounded percentage: 6/7 in one cell is 51.8 on
        # both the range badge and the bucket.
        records = _scored_records(7)
        for i, record in enumerate(records):
            record["ts_epoch"] = now - 50  # one cell: 7 checks, 6 available
            record["available"] = i < 6
        model_cache[key]["recent_history"] = records
        model_cache[key]["_scores_version"] += 1
        cell = build_chart_response(
            key, since=now - 50, buckets=1, detail="modal",
            test_type="benchmark", view="scores",
        )
        assert cell["scores"]["reliability"] == 51.8
        assert cell["buckets"][0]["reliability_score"]["avg"] == 51.8
    finally:
        model_cache.pop(key, None)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_validate_push_key_rejects_appended_junk():
    valid = _b64(b"A" * 16)
    assert validate_push_key(valid, 16, "auth") is None
    assert validate_push_key(valid + "!!!!", 16, "auth") is not None


def test_validate_push_key_rejects_padding_in_the_middle():
    assert validate_push_key("QUFB=QUFB", 16, "auth") is not None


def test_validate_push_key_length_and_prefix():
    assert validate_push_key(_b64(b"A" * 15), 16, "auth") is not None
    # A 65-byte blob that does not start with 0x04 is not an uncompressed point.
    assert validate_push_key(_b64(b"\x05" + b"A" * 64), 65, "p256dh") is not None


# ── Tier schema count ──────────────────────────────────────────────────────
#
# color_thresholds.tiers owns the number of quality tiers; config validation
# requires every metric's threshold list to carry one entry per tier. Score
# resolution, the critical-tier index, and the frontend score bands must derive
# that count instead of assuming the shipped five.

def _tier_schema(count: int) -> dict:
    return {
        "tiers": [
            {"label": f"T{i}", "color": "accent-400"} for i in range(count)
        ],
        "tps": {
            "higher_is_better": True,
            "thresholds": [round(100 - i * 100 / (count - 1), 2) for i in range(count)],
        },
    }


@pytest.mark.parametrize("count", [4, 6])
def test_tier_count_drives_score_resolution(count):
    """The score denominator is the configured tier count, not a literal five.

    The new ``count`` argument is what makes the owner explicit: the old
    signature accepted only the threshold list, so this call is a TypeError
    there (and ``tier_count`` does not exist at all).
    """
    from backend.stats import tier_continuous_score, tier_count

    ct = _tier_schema(count)
    thresholds = ct["tps"]["thresholds"]

    assert tier_count(ct) == count
    assert tier_continuous_score(thresholds[0], thresholds, True, count=count) == 1.0
    assert tier_continuous_score(0, thresholds, True, count=count) == 0.0
    # One boundary below the best tier is exactly one tier step down.
    assert tier_continuous_score(
        thresholds[1], thresholds, True, count=count,
    ) == round(1 - 1 / (count - 1), 4)


def test_tier_count_reads_the_configured_schema():
    from backend.stats import tier_count

    reload_config()
    assert tier_count() == len(c.color_thresholds["tiers"])


@pytest.mark.parametrize("count", [4, 6])
def test_critical_tier_is_the_last_configured_tier(count):
    ct = _tier_schema(count)
    thresholds = ct["tps"]["thresholds"]

    assert find_critical_metrics(
        {"success": True, "degraded": False, "tps": 0.0}, ct,
    ) == ["tps"]
    assert find_critical_metrics(
        {"success": True, "degraded": False, "tps": thresholds[0]}, ct,
    ) == []


def test_critical_tier_ignores_a_threshold_list_shorter_than_the_schema():
    """The critical index comes from tiers, not len(thresholds).

    Config validation normally rejects this shape, but the resolver must not
    call a metric-critical result at index 3 when the schema's last tier is 4.
    """
    ct = {
        "tiers": [{"label": f"T{i}", "color": "accent-400"} for i in range(5)],
        "tps": {"higher_is_better": True, "thresholds": [100, 50, 30, 0]},
    }
    assert find_critical_metrics(
        {"success": True, "degraded": False, "tps": 0.0}, ct,
    ) == []


def test_tier_continuous_score_rejects_a_mismatched_count():
    from backend.stats import tier_continuous_score

    with pytest.raises(ValueError):
        tier_continuous_score(50, [100, 50, 0], True, count=4)


# ── Provider trend aggregate: arrow and number describe one movement ────────

def _trend(direction, change, unit="pts"):
    return {"direction": direction, "change": change, "unit": unit, "data_points": 1}


@pytest.mark.parametrize(
    "trends, direction, change",
    [
        # The reported defect: mean of signed deltas was +3.4 with a
        # majority-vote degrading arrow. The median is -1.0 (degrading).
        ([_trend("improving", 10.0), _trend("improving", 10.0),
          _trend("degrading", -1.0), _trend("degrading", -1.0),
          _trend("degrading", -1.0)], "degrading", -1.0),
        ([_trend("improving", 1.0), _trend("improving", 2.0),
          _trend("improving", 4.0)], "improving", 2.0),
        ([_trend("degrading", -1.0), _trend("degrading", -3.0),
          _trend("degrading", -5.0)], "degrading", -3.0),
        # A zero median is stable, and its signed change is zero.
        ([_trend("degrading", -2.0), _trend("improving", 2.0)], "stable", 0.0),
        # Sub-unit deltas round to a zero integer change: direction is derived
        # from the reported 0, not the raw negative median. Reporting
        # "degrading" beside "0" was an arrow/number contradiction.
        ([_trend("stable", -0.1), _trend("stable", -0.2)], "stable", 0.0),
    ],
)
def test_provider_signed_trend_is_the_median_and_agrees_with_its_arrow(
    trends, direction, change,
):
    out = _median_trend(trends, signed=True)
    assert out["direction"] == direction
    assert out["change"] == change
    # The one invariant the UI relies on: the arrow never contradicts the
    # printed number.
    expected_sign = 1 if out["direction"] == "improving" else (-1 if out["direction"] == "degrading" else 0)
    actual_sign = (out["change"] > 0) - (out["change"] < 0)
    assert actual_sign == expected_sign


def test_provider_magnitude_trend_keeps_the_majority_direction_and_mean_size():
    """Reliability ships a distance, not a sign; it must stay magnitude-based."""
    out = _median_trend([
        _trend("improving", 2.0),
        _trend("improving", 4.0),
        _trend("degrading", 10.0),
    ], signed=False)
    assert out["direction"] == "improving"
    # "pts" is an integer unit, so the mean magnitude keeps the existing
    # integer display precision.
    assert out["change"] == 5.0


# ── Availability is reachability, not benchmark success ────────────────────

def _reasoning_only(test_type="benchmark"):
    """A 200 stream that delivered 40 reasoning chunks and no answer text."""
    start = 1_000.0
    token_times = [start + 0.1 + i * 0.02 for i in range(40)]
    return compute_stream_metrics(
        model_label="P::reasoning",
        is_anthropic=False,
        api_token_limit=1000,
        start=start,
        end=start + 1.0,
        first_token_time=token_times[0],
        last_token_time=token_times[-1],
        token_times=token_times,
        tokens=["r"] * 40,
        answer_texts=[],
        reasoning_texts=["r"] * 40,
        answer_token_count=0,
        reasoning_token_count_observed=40,
        usage_info=None,
        usage_source=None,
        finish_reason="stop",
        error=None,
        error_trace=None,
        status_code=200,
        stream_error_after_tokens=False,
        thinking_start_time=start + 0.05,
        thinking_end_time=token_times[-1],
        network_rtt_ms=None,
        raw_chunks_log=[],
        test_type=test_type,
    )


def test_reasoning_only_stream_is_available_but_not_successful():
    result = _reasoning_only("benchmark")
    assert result["available"] is True
    assert result["success"] is False
    assert "No answer produced" in (result["error"] or "")


def test_reasoning_only_health_check_is_alive_and_keeps_available():
    result = _reasoning_only("health")
    assert result["success"] is True
    assert result["available"] is True
    kept = strip_health_metrics(dict(result))
    assert kept["available"] is True


def test_reachability_without_a_200_is_unavailable():
    result = compute_stream_metrics(
        model_label="P::down",
        is_anthropic=False,
        api_token_limit=1000,
        start=1_000.0,
        end=1_001.0,
        first_token_time=None,
        last_token_time=None,
        token_times=[],
        tokens=[],
        answer_texts=[],
        reasoning_texts=[],
        answer_token_count=0,
        reasoning_token_count_observed=0,
        usage_info=None,
        usage_source=None,
        finish_reason=None,
        error="Request timed out",
        error_trace=None,
        status_code=None,
        stream_error_after_tokens=False,
        thinking_start_time=None,
        thinking_end_time=None,
        network_rtt_ms=None,
        raw_chunks_log=[],
        test_type="benchmark",
    )
    assert result["available"] is False
    assert result["success"] is False


def test_reasoning_only_result_does_not_persist_as_an_outage(fresh_db):
    reload_config()
    key = "P::reasoning-persist"
    model_cache[key] = make_cache_entry()
    try:
        result = _reasoning_only("benchmark")
        ts = time.time()
        record = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "_ts_epoch": ts,
            "ts_epoch": ts,
            "available": result["available"],
            "test_type": "benchmark",
            **result,
        }
        asyncio.run(db.record_result_async(key, record, result["available"], model_cache))

        assert model_cache[key]["status"] != "error"
        rows = db.get_model_history(key, 10)
        assert rows and rows[0]["available"] is True
        assert rows[0]["success"] is False
    finally:
        model_cache.pop(key, None)
