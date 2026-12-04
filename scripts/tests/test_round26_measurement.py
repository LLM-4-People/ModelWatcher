"""Round 26: reasoning-only failure counts and the published ITL gate.

A3-01 (Low): ``_StreamState.record_token`` counts reasoning *deltas* in
``reasoning_token_count_observed`` while ``_infer_reasoning_tokens`` computes
the token estimate. ``_check_no_answer`` printed the delta count as "N
reasoning tokens" in its finish=length / health log lines and in the persisted
failure ``error`` string, and the early failure ``make_result`` omitted
``reasoning_tokens``. A 3-delta stream with a 15-token estimate therefore
stored "3 reasoning tokens" and no count. The wording now has one owner
(``_reasoning_count_text``): the computed token count is called tokens, and a
delta count is only ever called chunks.

A3-02 (Low): ``_compute_itl_statistics`` publishes ``raw_median_itl_ms``
through ``_round_itl_ms`` (0.9996 -> 1.0) but gated ``itl_reliable`` on the
unrounded median, so a published 1.0 could lack the ✓. The gate now reads the
same rounded value the tile prints. The direction was already conservative:
no published value below 1.0 is certified.

Both tests drive the real functions; the pre-fix failure evidence is recorded
in the accompanying report (the pre-fix module was loaded from ``git show
HEAD:backend/streaming.py`` into a scratch module).

Round 27 A3-1 extends the same owner: a provider ``reasoning_tokens: 0`` beside
observed reasoning deltas is a reporting gap, not a measurement. It is treated
as absent, so a positive sibling spelling from the same response wins and the
estimate is only the last resort; a genuine zero (no reasoning arrived) stays
``0``.
"""
from __future__ import annotations

import logging

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

from backend.streaming import (
    _compute_itl_statistics,
    _infer_reasoning_tokens,
    _round_itl_ms,
    _TokenCounts,
    compute_stream_metrics,
)


def _reasoning_only(
    *,
    test_type: str = "benchmark",
    finish_reason: str = "stop",
    reasoning_token_estimate: int = 15,
    reasoning_token_count_observed: int = 3,
    usage_info: dict | None = None,
    error: str | None = None,
    stream_error_after_tokens: bool = False,
) -> dict:
    """A 200 stream that delivered three reasoning deltas and no answer text."""
    start = 1_000.0
    token_times = [start + 0.1 + i * 0.02 for i in range(reasoning_token_count_observed)]
    return compute_stream_metrics(
        model_label="P::reasoning",
        is_anthropic=False,
        api_token_limit=1000,
        start=start,
        end=start + 1.0,
        first_token_time=token_times[0],
        last_token_time=token_times[-1],
        token_times=token_times,
        chunk_tokens=[0] * reasoning_token_count_observed,
        answer_token_estimate=0,
        reasoning_token_estimate=reasoning_token_estimate,
        answer_token_count=0,
        reasoning_token_count_observed=reasoning_token_count_observed,
        usage_info=usage_info,
        usage_source=None,
        finish_reason=finish_reason,
        error=error,
        error_trace=None,
        status_code=200,
        stream_error_after_tokens=stream_error_after_tokens,
        thinking_start_time=start + 0.05,
        thinking_end_time=token_times[-1],
        network_rtt_ms=None,
        raw_chunks_log=[],
        test_type=test_type,
    )


# ── A3-01: the persisted failure names the computed count ──────────────────


def test_reasoning_only_failure_stores_the_estimated_token_count():
    """Three deltas with a 15-token estimate must not persist "3 tokens"."""
    result = _reasoning_only()

    assert result["success"] is False
    assert result["available"] is True
    assert result["reasoning_tokens"] == 15
    error = result["error"] or ""
    assert "No answer produced" in error
    assert "15 reasoning tokens" in error
    assert "3 reasoning tokens" not in error
    assert "3 reasoning chunks" not in error


def test_reasoning_only_failure_without_an_estimate_names_deltas_as_chunks():
    """No estimate exists, so the delta count may only be called chunks."""
    result = _reasoning_only(reasoning_token_estimate=0)

    assert result["success"] is False
    assert result["reasoning_tokens"] is None
    error = result["error"] or ""
    assert "3 reasoning chunks" in error
    assert "3 reasoning tokens" not in error
    assert "0 answer" in error


def test_reasoning_only_failure_prefers_provider_usage_over_the_delta_count():
    """Provider usage supplies the 15-token count while only 3 deltas arrived."""
    result = _reasoning_only(
        reasoning_token_estimate=0,
        usage_info={"reasoning_tokens": 15},
    )

    assert result["reasoning_tokens"] == 15
    error = result["error"] or ""
    assert "15 reasoning tokens" in error
    assert "3 reasoning tokens" not in error


@pytest.mark.parametrize(
    ("test_type", "finish_reason", "log_fragment"),
    [
        ("benchmark", "length", "hit token ceiling while thinking"),
        ("health", "stop", "health check - reasoning-only response"),
    ],
)
def test_successful_reasoning_only_branch_logs_the_estimated_tokens(
    caplog, test_type, finish_reason, log_fragment,
):
    """The finish=length and health log lines use the same count wording."""
    caplog.set_level(logging.INFO)
    result = _reasoning_only(test_type=test_type, finish_reason=finish_reason)

    assert result["success"] is True
    assert result["reasoning_tokens"] == 15
    assert f"{log_fragment} (15 reasoning tokens, 0 answer" in caplog.text
    assert "3 reasoning tokens" not in caplog.text


@pytest.mark.parametrize(
    ("test_type", "finish_reason"),
    [
        ("benchmark", "length"),
        ("health", "stop"),
    ],
)
def test_successful_reasoning_only_branch_without_an_estimate_names_chunks(
    caplog, test_type, finish_reason,
):
    """The same wording rule applies to every branch, not only the failure."""
    caplog.set_level(logging.INFO)
    result = _reasoning_only(
        test_type=test_type,
        finish_reason=finish_reason,
        reasoning_token_estimate=0,
    )

    assert result["success"] is True
    assert "3 reasoning chunks" in caplog.text
    assert "3 reasoning tokens" not in caplog.text


# ── A3-1 (round 27): a provider zero yields to observed reasoning ──────────


_ZERO_DETAILS = {"completion_tokens_details": {"reasoning_tokens": 0}}
_ZERO_TOP_LEVEL = {"reasoning_tokens": 0}
_ZERO_BOTH = {
    "completion_tokens_details": {"reasoning_tokens": 0},
    "reasoning_tokens": 0,
}
_ZERO_DETAILS_POSITIVE_SIBLING = {
    "completion_tokens_details": {"reasoning_tokens": 0},
    "reasoning_tokens": 15,
}


def _infer(
    usage_info=None,
    *,
    is_anthropic: bool = False,
    answer_token_estimate: int = 0,
    reasoning_token_estimate: int = 0,
    reasoning_token_count_observed: int = 0,
):
    return _infer_reasoning_tokens(
        "P::reasoning", is_anthropic, usage_info,
        answer_token_estimate, reasoning_token_estimate,
        reasoning_token_count_observed,
    )


@pytest.mark.parametrize(
    ("case", "kwargs", "expected", "override_expected", "invalid_expected"),
    [
        pytest.param(
            "details zero + deltas + estimate",
            {"usage_info": _ZERO_DETAILS, "reasoning_token_estimate": 15,
             "reasoning_token_count_observed": 3},
            15, True, 0, id="details-zero-estimate",
        ),
        pytest.param(
            "top-level zero + deltas + estimate",
            {"usage_info": _ZERO_TOP_LEVEL, "reasoning_token_estimate": 15,
             "reasoning_token_count_observed": 3},
            15, True, 0, id="top-level-zero-estimate",
        ),
        pytest.param(
            "both spellings zero + deltas + estimate",
            {"usage_info": _ZERO_BOTH, "reasoning_token_estimate": 15,
             "reasoning_token_count_observed": 3},
            15, True, 0, id="both-zero-estimate",
        ),
        pytest.param(
            "zero details + positive sibling beats the estimate",
            {"usage_info": _ZERO_DETAILS_POSITIVE_SIBLING, "reasoning_token_estimate": 9,
             "reasoning_token_count_observed": 3},
            15, True, 0, id="zero-details-positive-sibling",
        ),
        pytest.param(
            "both spellings zero + no estimate stays unpublished",
            {"usage_info": _ZERO_BOTH, "reasoning_token_count_observed": 3},
            None, True, 0, id="both-zero-no-estimate",
        ),
        pytest.param(
            "zero details + deltas + no estimate stays unpublished",
            {"usage_info": _ZERO_DETAILS, "reasoning_token_count_observed": 3},
            None, True, 0, id="zero-no-estimate",
        ),
        pytest.param(
            "zero + one delta + no estimate (singular wording)",
            {"usage_info": _ZERO_TOP_LEVEL, "reasoning_token_count_observed": 1},
            None, True, 0, id="zero-one-delta",
        ),
        pytest.param(
            "genuine zero with no deltas",
            {"usage_info": _ZERO_DETAILS, "reasoning_token_estimate": 15},
            0, False, 0, id="genuine-zero",
        ),
        pytest.param(
            "genuine zero wins over a positive sibling",
            {"usage_info": _ZERO_DETAILS_POSITIVE_SIBLING, "reasoning_token_estimate": 9},
            0, False, 0, id="genuine-zero-sibling",
        ),
        pytest.param(
            "positive details count",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": 12}},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            12, False, 0, id="details-positive",
        ),
        pytest.param(
            "positive details + top-level zero keeps the details count",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": 15},
                            "reasoning_tokens": 0},
             "reasoning_token_estimate": 9, "reasoning_token_count_observed": 3},
            15, False, 0, id="details-positive-top-zero",
        ),
        pytest.param(
            "positive top-level count",
            {"usage_info": {"reasoning_tokens": 12}, "reasoning_token_estimate": 15,
             "reasoning_token_count_observed": 3},
            12, False, 0, id="top-level-positive",
        ),
        pytest.param(
            "absent usage falls back to the estimate",
            {"usage_info": None, "reasoning_token_estimate": 15,
             "reasoning_token_count_observed": 3},
            15, False, 0, id="absent-usage",
        ),
        pytest.param(
            "absent usage and no estimate stays unpublished",
            {"usage_info": None, "reasoning_token_count_observed": 3},
            None, False, 0, id="absent-usage-no-estimate",
        ),
        pytest.param(
            "invalid details + positive top-level sibling",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": True},
                            "reasoning_tokens": 15},
             "reasoning_token_estimate": 9, "reasoning_token_count_observed": 3},
            15, False, 1, id="invalid-details-positive-sibling",
        ),
        pytest.param(
            "bool is not a count",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": True}},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            15, False, 1, id="invalid-bool",
        ),
        pytest.param(
            "string is not a count",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": "15"}},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            15, False, 1, id="invalid-string",
        ),
        pytest.param(
            "NaN is not a count",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": float("nan")}},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            15, False, 1, id="invalid-nan",
        ),
        pytest.param(
            "out-of-int64 is not a count",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": 10**30}},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            15, False, 1, id="invalid-overflow",
        ),
        pytest.param(
            "negative is not a count",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": -5}},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            15, False, 1, id="invalid-negative",
        ),
        pytest.param(
            "zero details + invalid top-level",
            {"usage_info": {"completion_tokens_details": {"reasoning_tokens": 0},
                            "reasoning_tokens": "15"},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            15, True, 1, id="zero-details-invalid-sibling",
        ),
        pytest.param(
            "non-dict details are ignored",
            {"usage_info": {"completion_tokens_details": "oops"},
             "reasoning_token_estimate": 15, "reasoning_token_count_observed": 3},
            15, False, 0, id="non-dict-details",
        ),
        pytest.param(
            "Anthropic inference is unchanged",
            {"is_anthropic": True, "usage_info": {"output_tokens": 20},
             "answer_token_estimate": 5, "reasoning_token_count_observed": 3},
            15, False, 0, id="anthropic-inference",
        ),
        pytest.param(
            "Anthropic ignores the OpenAI zero field",
            {"is_anthropic": True,
             "usage_info": {"output_tokens": 20, "completion_tokens_details": {"reasoning_tokens": 0}},
             "answer_token_estimate": 5, "reasoning_token_count_observed": 3},
            15, False, 0, id="anthropic-zero-field",
        ),
        pytest.param(
            "Anthropic falls back to the estimate",
            {"is_anthropic": True, "usage_info": None, "reasoning_token_estimate": 15,
             "reasoning_token_count_observed": 3},
            15, False, 0, id="anthropic-estimate",
        ),
    ],
)
def test_reasoning_token_arbitration_follows_the_one_zero_rule(
    caplog, case, kwargs, expected, override_expected, invalid_expected,
):
    """Provider counts in precedence order, with one zero exception.

    A provider ``0`` is treated as absent exactly when reasoning deltas
    arrived, so a positive sibling spelling still wins over the estimate; when
    every candidate is discarded the estimate decides (``None`` when it is
    also 0).
    """
    caplog.set_level(logging.INFO)

    assert _infer(**kwargs) == expected

    override = [
        record for record in caplog.records
        if record.levelno == logging.INFO
        and "ignoring provider reasoning_tokens=0" in record.getMessage()
    ]
    invalid = [
        record for record in caplog.records
        if "ignoring unusable reasoning_tokens" in record.getMessage()
    ]
    assert len(override) == int(override_expected), case
    assert len(invalid) == invalid_expected, case
    if override_expected:
        observed = kwargs["reasoning_token_count_observed"]
        noun = "chunk" if observed == 1 else "chunks"
        assert f"{observed} reasoning {noun} arrived" in override[0].getMessage()


def _mixed_stream(
    *,
    usage_info=None,
    reasoning_token_count_observed: int = 3,
    reasoning_token_estimate: int = 15,
) -> dict:
    """A 200 stream with reasoning deltas followed by an answer (success)."""
    start = 2_000.0
    chunk_tokens = [5] * reasoning_token_count_observed + [6]
    token_times = [start + 0.1 + i * 0.02 for i in range(len(chunk_tokens))]
    has_reasoning = reasoning_token_count_observed > 0
    return compute_stream_metrics(
        model_label="P::success",
        is_anthropic=False,
        api_token_limit=1000,
        start=start,
        end=start + 1.0,
        first_token_time=token_times[0],
        last_token_time=token_times[-1],
        token_times=token_times,
        chunk_tokens=chunk_tokens,
        answer_token_estimate=6,
        reasoning_token_estimate=reasoning_token_estimate,
        answer_token_count=1,
        reasoning_token_count_observed=reasoning_token_count_observed,
        usage_info=usage_info,
        usage_source=None,
        finish_reason="stop",
        error=None,
        error_trace=None,
        status_code=200,
        stream_error_after_tokens=False,
        thinking_start_time=start + 0.05 if has_reasoning else None,
        thinking_end_time=token_times[reasoning_token_count_observed - 1] if has_reasoning else None,
        network_rtt_ms=None,
        raw_chunks_log=[],
    )


def test_reasoning_only_failure_ignores_a_provider_zero_when_deltas_arrived():
    """The stored count and the persisted error both follow the observation."""
    result = _reasoning_only(usage_info=_ZERO_DETAILS)

    assert result["success"] is False
    assert result["reasoning_tokens"] == 15
    error = result["error"] or ""
    assert "15 reasoning tokens" in error
    assert "0 reasoning tokens" not in error


def test_reasoning_only_failure_top_level_zero_is_ignored_too():
    result = _reasoning_only(usage_info=_ZERO_TOP_LEVEL)

    assert result["reasoning_tokens"] == 15
    assert "15 reasoning tokens" in (result["error"] or "")


def test_reasoning_only_failure_prefers_a_positive_sibling_over_the_estimate():
    """A provider count from the same response beats the text estimate."""
    result = _reasoning_only(
        reasoning_token_estimate=9,
        usage_info=_ZERO_DETAILS_POSITIVE_SIBLING,
    )

    assert result["reasoning_tokens"] == 15
    error = result["error"] or ""
    assert "15 reasoning tokens" in error
    assert "9 reasoning tokens" not in error


def test_reasoning_only_failure_with_both_spellings_zero_uses_the_estimate():
    result = _reasoning_only(reasoning_token_estimate=15, usage_info=_ZERO_BOTH)

    assert result["reasoning_tokens"] == 15
    assert "15 reasoning tokens" in (result["error"] or "")


def test_reasoning_only_failure_provider_zero_without_an_estimate_names_chunks():
    """No estimate exists, so the delta count may only be called chunks."""
    result = _reasoning_only(reasoning_token_estimate=0, usage_info=_ZERO_DETAILS)

    assert result["reasoning_tokens"] is None
    error = result["error"] or ""
    assert "3 reasoning chunks" in error
    assert "0 reasoning tokens" not in error


def test_stream_error_during_thinking_ignores_a_provider_zero():
    """The persisted cause and its count both describe the observed stream."""
    result = _reasoning_only(
        usage_info=_ZERO_DETAILS,
        error="Connection reset",
        stream_error_after_tokens=True,
    )

    assert result["success"] is False
    assert result["reasoning_tokens"] == 15
    error = result["error"] or ""
    assert "stream error during thinking" in error
    assert "15 reasoning tokens" in error
    assert "0 reasoning tokens" not in error


@pytest.mark.parametrize(
    ("test_type", "finish_reason", "log_fragment"),
    [
        ("benchmark", "length", "hit token ceiling while thinking"),
        ("health", "stop", "health check - reasoning-only response"),
    ],
)
def test_successful_reasoning_only_branch_ignores_a_provider_zero(
    caplog, test_type, finish_reason, log_fragment,
):
    """The health and finish=length success branches read the same count."""
    caplog.set_level(logging.INFO)
    result = _reasoning_only(
        test_type=test_type, finish_reason=finish_reason, usage_info=_ZERO_DETAILS,
    )

    assert result["success"] is True
    assert result["reasoning_tokens"] == 15
    assert f"{log_fragment} (15 reasoning tokens, 0 answer" in caplog.text
    assert "0 reasoning tokens" not in caplog.text


def test_success_with_answer_stores_the_estimate_not_a_provider_zero():
    """The modal raw row renders the stored field: it must not print 0."""
    result = _mixed_stream(usage_info=_ZERO_DETAILS)

    assert result["success"] is True
    assert result["reasoning_tokens"] == 15


def test_success_with_answer_prefers_a_positive_sibling_over_the_estimate():
    result = _mixed_stream(
        usage_info=_ZERO_DETAILS_POSITIVE_SIBLING,
        reasoning_token_estimate=9,
    )

    assert result["success"] is True
    assert result["reasoning_tokens"] == 15


def test_genuine_provider_zero_without_reasoning_is_kept(caplog):
    """A non-reasoning model's honest 0 is a measurement, not a gap."""
    caplog.set_level(logging.INFO)
    result = _mixed_stream(
        usage_info=_ZERO_DETAILS,
        reasoning_token_count_observed=0,
        reasoning_token_estimate=0,
    )

    assert result["success"] is True
    assert result["reasoning_tokens"] == 0
    assert "ignoring provider reasoning_tokens=0" not in caplog.text


def test_genuine_provider_zero_wins_over_a_positive_sibling(caplog):
    """With no reasoning deltas the first provider spelling is the measurement."""
    caplog.set_level(logging.INFO)
    result = _mixed_stream(
        usage_info=_ZERO_DETAILS_POSITIVE_SIBLING,
        reasoning_token_count_observed=0,
        reasoning_token_estimate=9,
    )

    assert result["success"] is True
    assert result["reasoning_tokens"] == 0
    assert "ignoring provider reasoning_tokens=0" not in caplog.text


# ── A3-02: the ✓ certifies the number the tile prints ─────────────────────


def _itl_with_median(median_ms: float):
    """11 observed ITLs whose sorted median is ``median_ms``.

    Five gaps sit at half the target and six at the target, so the sixth of
    eleven sorted values is the target regardless of float noise; every gap
    stays well above the adaptive artifact floor, so burst percentage is 0.
    """
    gaps_ms = [median_ms / 2.0] * 5 + [median_ms] * 6
    token_times = [1_000.0]
    for gap_ms in gaps_ms:
        token_times.append(token_times[-1] + gap_ms / 1000.0)
    n = len(token_times)
    tc = _TokenCounts(
        completion_tokens=n,
        per_chunk_tokens=[1] * n,
        tiktoken_total=n,
        answer_token_estimate=n,
        reasoning_token_estimate=0,
        chunk_token_ratio=1.0,
        chunk_token_cv=0.0,
        chunk_token_max=1,
        token_count_for_tps=n,
    )
    stats = _compute_itl_statistics(
        "fixture", token_times, tc, "benchmark", None, None, n,
    )
    observed = sorted(
        (token_times[i] - token_times[i - 1]) * 1000
        for i in range(1, len(token_times))
    )
    return stats, observed[len(observed) // 2]


@pytest.mark.parametrize("median_ms", [0.99, 0.9995, 0.9996, 0.9999, 1.0])
def test_itl_reliability_certifies_the_published_median(median_ms):
    """A published 1.0 must carry the ✓; a published sub-1.0 must not.

    Pre-fix the gate read the unrounded median, so 0.9995-0.9999 ms (all
    published as 1.0) were left uncertified.
    """
    stats, observed_median = _itl_with_median(median_ms)
    published = stats.raw_median_itl_ms

    assert published == _round_itl_ms(observed_median)
    assert published == pytest.approx(median_ms, abs=0.01)
    # Other gate inputs (11 samples, 0% bursts, no jitter) are satisfiable, so
    # reliability follows the published median exactly.
    assert stats.burst_arrival_pct == 0.0
    if published >= 1.0:
        assert stats.itl_reliable is True
    else:
        assert stats.itl_reliable is False


def test_itl_reliability_sweep_certifies_at_least_one_published_one():
    """Guard the sweep itself: the 1.0 boundary is actually exercised."""
    published_and_reliable = [
        (stats.raw_median_itl_ms, stats.itl_reliable)
        for stats in (
            _itl_with_median(median)[0]
            for median in (0.9995, 0.9996, 0.9999, 1.0)
        )
    ]
    assert any(
        published == 1.0 and reliable
        for published, reliable in published_and_reliable
    )
    assert not any(
        published is not None and published < 1.0 and reliable
        for published, reliable in published_and_reliable
    )
