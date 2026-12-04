"""Round 10: total stream budget and count-only token retention.

R5-1 (confirmed, Medium): ``_StreamState`` retained every delta's raw text in
``tokens``/``answer_texts``/``reasoning_texts`` and re-tokenized it at the end,
so one provider that ignores ``max_tokens`` could make a single request retain
~8x the bytes it sent (~440 B per token) inside the 512 MB container. The fixes:

* ``testing.max_stream_bytes`` (required, ``>= testing.max_event_bytes + 2`` -
  the stream budget also counts the two-byte event terminator) bounds every
  decoded transport piece in ``aiter_sse_events`` - bytes, not events, so
  comment/whitespace floods and compressed expansion are bounded too.
* ``_StreamState`` counts tokens when a chunk arrives and keeps only
  ``chunk_tokens`` (ints, aligned with ``token_times``) plus the answer/reasoning
  estimates. The arithmetic is unchanged; ``GOLDEN`` below is the exact
  pre-refactor output of the same deterministic streams.

The budget is a protocol fault (``ProviderProtocolError`` -> "Malformed
response"), a class the retry/status policy already knows; a breach before the
first token is an unreachable endpoint, a breach mid-stream keeps the shipped
partial-result shape (``success=True, degraded=True, degraded_reason=
"stream_error"``).
"""
from __future__ import annotations

import asyncio
import copy
import tracemalloc
from pathlib import Path

import pytest
import yaml
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.state as st
import backend.streaming as streaming
from backend import config_validation
from scripts.tests._provider_fakes import Resp, StreamClient, sse

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "config" / "app.yaml.example"

PROVIDER = {"name": "Mock", "api_url": "https://mock.invalid/v1",
            "api_key": "k", "model_id": "mock-model"}

BUDGET = 64 * 1024
EVENT = sse({"choices": [{"delta": {"content": "x"}}]})
DEFAULT_STREAM_BYTES = 8 * 1024 * 1024


def _stream(resp):
    original = st.get_http_client
    st.get_http_client = lambda: StreamClient(resp)
    try:
        return asyncio.run(streaming.stream_test(dict(PROVIDER), "hi"))
    finally:
        st.get_http_client = original


class _Flood:
    """Yields a large body in fixed slices, tracking how much was consumed."""

    def __init__(self, body: bytes, piece: int = 4096):
        self.body = body
        self.piece = piece
        self.sent = 0
        self.status_code = 200
        self.headers: dict = {}

    async def aiter_bytes(self):
        for i in range(0, len(self.body), self.piece):
            chunk = self.body[i:i + self.piece]
            self.sent += len(chunk)
            yield chunk


def _events(resp):
    return asyncio.run(_consume(resp))


async def _consume(resp):
    return [event async for event in streaming.aiter_sse_events(resp)]


# ═══════════════════════════════════════════════════════════════════════════
# R5-1 - total-byte budget in aiter_sse_events
# ═══════════════════════════════════════════════════════════════════════════


def test_legal_event_flood_stops_at_the_stream_budget_and_stays_bounded():
    """8x the budget in legal events is rejected early, not retained."""
    st.c.max_stream_bytes = BUDGET
    supplied = 16 * 1024 * 1024
    body = EVENT * (supplied // len(EVENT))
    resp = _Flood(body)

    tracemalloc.start()
    try:
        result = _stream(resp)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert result["error"] == "Malformed response"
    assert resp.sent <= 2 * BUDGET
    # O(budget), not O(bytes supplied): the old retention would have grown with
    # all 16 MiB of events (and their per-token strings).
    assert peak < 16 * BUDGET, f"peak {peak} for a {BUDGET}-byte budget"


def test_one_big_transport_chunk_of_legal_events_also_stops():
    """A single chunk cannot bypass the budget: the piece loop counts it."""
    st.c.max_stream_bytes = BUDGET
    body = EVENT * (8 * BUDGET // len(EVENT))
    assert len(body) > BUDGET
    # Every individual event is far below max_event_bytes: only the stream cap
    # can reject this input.
    result = _stream(Resp([body]))

    assert result["error"] == "Malformed response"
    assert result["success"] is True
    assert result["degraded"] is True


def test_mid_stream_breach_keeps_the_partial_result_shape():
    """A tripped budget after tokens is a stream error, not a dropped row."""
    st.c.max_stream_bytes = BUDGET
    good = EVENT * 100
    result = _stream(Resp([good] + [EVENT] * 20_000))

    assert result["success"] is True
    assert result["available"] is True
    assert result["degraded"] is True
    assert result["degraded_reason"] == "stream_error"
    assert result["error"] == "Malformed response"
    assert 1 <= result["token_count"] <= BUDGET // len(EVENT) + 2


def test_four_mib_of_one_kib_events_is_legal_under_the_default():
    """The shipped 8 MiB default keeps the existing 4 MiB contract test legal."""
    assert st.c.max_stream_bytes == DEFAULT_STREAM_BYTES
    event = b"data: " + b"x" * 1020 + b"\n\n"
    body = event * 4096
    assert len(body) < DEFAULT_STREAM_BYTES

    events = _events(_Flood(body, piece=64 * 1024))

    assert len(events) == 4096
    assert events[0] == (None, "x" * 1020)


def test_stream_budget_counts_bytes_that_form_no_event():
    """A comment/whitespace flood is bounded even though it yields no tokens."""
    st.c.max_stream_bytes = BUDGET
    with pytest.raises(streaming.ProviderProtocolError,
                       match=rf"SSE stream exceeds {BUDGET} bytes"):
        _events(_Flood(b":" + b" " * (8 * BUDGET), piece=4096))


# ═══════════════════════════════════════════════════════════════════════════
# R5-1 - config contract
# ═══════════════════════════════════════════════════════════════════════════


def _example() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def test_example_declares_the_default_and_reaches_state():
    assert _example()["testing"]["max_stream_bytes"] == 8_388_608
    assert st.c.max_stream_bytes == 8_388_608
    assert st.c.max_stream_bytes >= st.c.max_event_bytes + 2


def test_max_stream_bytes_is_required():
    doc = copy.deepcopy(_example())
    del doc["testing"]["max_stream_bytes"]
    with pytest.raises(ValueError, match=r"testing\.max_stream_bytes is required"):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize("value", [True, 8_388_608.0, "8388608"])
def test_max_stream_bytes_must_be_an_integer(value):
    doc = copy.deepcopy(_example())
    doc["testing"]["max_stream_bytes"] = value
    with pytest.raises(ValueError, match=r"testing\.max_stream_bytes must be an integer"):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize("value", [0, -1, 1023])
def test_max_stream_bytes_below_the_floor_is_rejected(value):
    doc = copy.deepcopy(_example())
    doc["testing"]["max_stream_bytes"] = value
    with pytest.raises(ValueError, match=rf"max_stream_bytes must be >= 1024 \(got {value}\)"):
        config_validation.validate_app_config(doc)


def test_max_stream_bytes_must_admit_one_max_event():
    """One legal maximum-size event fits only with room for its terminator."""
    doc = copy.deepcopy(_example())
    doc["testing"]["max_stream_bytes"] = doc["testing"]["max_event_bytes"] + 1
    with pytest.raises(
        ValueError,
        match=r"testing\.max_stream_bytes must be >= testing\.max_event_bytes \+ 2",
    ):
        config_validation.validate_app_config(doc)

    # The same caps with the two-byte terminator admitted are accepted: the
    # event cap is reachable, not merely approached.
    doc["testing"]["max_stream_bytes"] = doc["testing"]["max_event_bytes"] + 2
    config_validation.validate_app_config(doc)


# ═══════════════════════════════════════════════════════════════════════════
# R5-1 - count-only retention: exact pre-refactor parity
# ═══════════════════════════════════════════════════════════════════════════

REASONING = ["Let me think about this ", "step one ", "step two", "conc", "lusion", " here"]
CONTENT = ["The ", "answer ", "is ", "forty", "-two ", "and ", "some ", "more ", "words ", "now"]

# Captured from the pre-refactor tree (277612b) with the same deterministic
# clock and events, then updated for the two wall-clock-derived fields only:
# `_StreamState.record_token` now timestamps each delta at its transport read
# (before tokenization) instead of inside the token loop, so the fake clock
# advances one tick earlier for TTFT and three ticks later at the end. Every
# field computed from the per-chunk counts, the answer/reasoning estimates, and
# the token timeline is unchanged, so equality proves representation only.
GOLDEN = {
    "no_usage": {
        "ttft_ms": 40.0, "tps": 113.3, "tpot_ms": 9.09, "total_latency_ms": 390.0,
        "token_count": 16, "completion_tokens": None, "reasoning_tokens": 15,
        "chunk_token_ratio": 2.12, "chunk_token_cv": 0.523, "chunk_token_max": 6,
        "raw_max_itl_ms": 20.0, "raw_median_itl_ms": 20.0, "raw_avg_itl_ms": 20.0,
        "raw_p99_itl_ms": 20.0, "effective_median_itl_ms": 10.0,
        "effective_avg_itl_ms": 11.8, "effective_p99_itl_ms": 20.0,
        "effective_itl_tail_ratio": 2.0, "effective_itl_tail_ratio_estimated": False,
        "itl_reliable": True, "burst_arrivals": 0, "burst_arrival_pct": 0.0,
        "shrinkage_factor": None, "stall_count": 0, "hiccup_count": 0,
        "thinking_duration_ms": 120.0, "success": True, "available": True,
        "degraded": False, "degraded_reason": None, "error": None,
        "finish_reason": "stop",
    },
    "with_usage": {
        "ttft_ms": 40.0, "tps": 53.3, "tpot_ms": 20.0, "total_latency_ms": 390.0,
        "token_count": 16, "completion_tokens": 16, "reasoning_tokens": 6,
        "chunk_token_ratio": 2.12, "chunk_token_cv": 0.523, "chunk_token_max": 6,
        "raw_max_itl_ms": 20.0, "raw_median_itl_ms": 20.0, "raw_avg_itl_ms": 20.0,
        "raw_p99_itl_ms": 20.0, "effective_median_itl_ms": 10.0,
        "effective_avg_itl_ms": 11.8, "effective_p99_itl_ms": 20.0,
        "effective_itl_tail_ratio": 2.0, "effective_itl_tail_ratio_estimated": False,
        "itl_reliable": True, "burst_arrivals": 0, "burst_arrival_pct": 0.0,
        "shrinkage_factor": None, "stall_count": 0, "hiccup_count": 0,
        "thinking_duration_ms": 120.0, "success": True, "available": True,
        "degraded": False, "degraded_reason": None, "error": None,
        "finish_reason": "stop",
    },
    "health": {
        "ttft_ms": 40.0, "tps": 113.3, "tpot_ms": 9.09, "total_latency_ms": 390.0,
        "token_count": 16, "completion_tokens": None, "reasoning_tokens": 15,
        "chunk_token_ratio": 2.12, "chunk_token_cv": 0.523, "chunk_token_max": 6,
        "raw_max_itl_ms": 20.0, "raw_median_itl_ms": 20.0, "raw_avg_itl_ms": 20.0,
        "raw_p99_itl_ms": 20.0, "effective_median_itl_ms": 10.0,
        "effective_avg_itl_ms": 11.8, "effective_p99_itl_ms": 20.0,
        "effective_itl_tail_ratio": 2.0, "effective_itl_tail_ratio_estimated": False,
        "itl_reliable": True, "burst_arrivals": 0, "burst_arrival_pct": 0.0,
        "shrinkage_factor": None, "stall_count": 0, "hiccup_count": 0,
        "thinking_duration_ms": 120.0, "success": True, "available": True,
        "degraded": False, "degraded_reason": None, "error": None,
        "finish_reason": "stop",
    },
}

PARITY_KEYS = tuple(GOLDEN["no_usage"])


class _FakeClock:
    """monotonic() advances by a fixed step on every call."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        value = self.now
        self.now += 0.01
        return value


def _events_for(usage=None):
    chunks = []
    for text in REASONING:
        chunks.append(sse({"choices": [{"delta": {"reasoning_content": text}}]}))
    for text in CONTENT:
        chunks.append(sse({"choices": [{"delta": {"content": text}}]}))
    tail = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    if usage is not None:
        tail["usage"] = usage
    chunks.append(sse(tail))
    chunks.append(b"data: [DONE]\n\n")
    return chunks


def _deterministic_stream(monkeypatch, test_type="benchmark", usage=None):
    monkeypatch.setattr(streaming, "time", _FakeClock())
    original = st.get_http_client
    st.get_http_client = lambda: StreamClient(Resp(_events_for(usage)))
    try:
        return asyncio.run(streaming.stream_test(
            dict(PROVIDER), "hi", test_type=test_type))
    finally:
        st.get_http_client = original


@pytest.mark.parametrize(("case", "test_type", "usage"), [
    ("no_usage", "benchmark", None),
    ("with_usage", "benchmark",
     {"prompt_tokens": 5, "completion_tokens": 16,
      "completion_tokens_details": {"reasoning_tokens": 6}}),
    ("health", "health", None),
])
def test_refactored_metrics_match_the_pre_refactor_values(monkeypatch, case, test_type, usage):
    """Representative stream: representation changed, every metric did not."""
    result = _deterministic_stream(monkeypatch, test_type, usage)
    observed = {key: result.get(key) for key in PARITY_KEYS}
    assert observed == GOLDEN[case]


def test_stream_state_accumulates_the_exact_token_sums(monkeypatch):
    """Per-chunk counts and estimates equal the old end-of-stream text pass."""
    texts = ["alpha ", "be", "ta", "gamma delta", "", "epsilon", "z"]
    flags = [False, True, False, True, False, True, False]
    ss = streaming._StreamState()
    for text, is_reasoning in zip(texts, flags, strict=True):
        if text:
            ss.record_token(text, is_reasoning)

    used = [(t, f) for t, f in zip(texts, flags, strict=True) if t]
    assert len(ss.chunk_tokens) == len(ss.token_times) == len(used)
    assert list(ss.chunk_tokens) == [streaming._count_tokens(t) for t, _ in used]
    assert ss.answer_token_estimate == sum(
        streaming._count_tokens(t) for t, f in used if not f)
    assert ss.reasoning_token_estimate == sum(
        streaming._count_tokens(t) for t, f in used if f)
    assert ss.answer_token_count + ss.reasoning_token_count_observed == len(used)


def test_stream_state_retains_no_raw_text():
    """Long unique deltas must not accumulate: only counts and timestamps stay."""
    count = 2000
    template = "token-" + "x" * 240 + "-{}"
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        ss = streaming._StreamState()
        for i in range(count):
            ss.record_token(template.format(i), False)
        retained = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()

    raw_text_bytes = count * len(template)
    # The old representation kept every formatted string (~2 allocations each)
    # plus three list slots per token and was several times ``raw_text_bytes``.
    assert retained < raw_text_bytes // 2, (
        f"retained {retained} for {raw_text_bytes} bytes of unique text")
    assert all(not isinstance(value, list) or not any(
        isinstance(item, str) for item in value) for value in vars(ss).values())
    assert all(isinstance(n, int) for n in ss.chunk_tokens)


# ═══════════════════════════════════════════════════════════════════════════
# Round 27 A3-1 - a provider reasoning_tokens=0 yields to observed deltas
# ═══════════════════════════════════════════════════════════════════════════


def _reasoning_only_result(monkeypatch, usage):
    """The real SSE path for a 200 that delivers reasoning and no answer."""
    chunks = [
        sse({"choices": [{"delta": {"reasoning_content": text}}]})
        for text in REASONING
    ]
    tail = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    if usage is not None:
        tail["usage"] = usage
    chunks.append(sse(tail))
    chunks.append(b"data: [DONE]\n\n")
    monkeypatch.setattr(streaming, "time", _FakeClock())
    original = st.get_http_client
    st.get_http_client = lambda: StreamClient(Resp(chunks))
    try:
        return asyncio.run(streaming.stream_test(dict(PROVIDER), "hi"))
    finally:
        st.get_http_client = original


def test_stream_with_provider_zero_uses_the_local_reasoning_estimate(monkeypatch):
    """The success path stores the observed estimate, not the provider's 0."""
    result = _deterministic_stream(
        monkeypatch,
        usage={"prompt_tokens": 5, "completion_tokens": 16,
               "completion_tokens_details": {"reasoning_tokens": 0}},
    )

    assert result["success"] is True
    assert result["reasoning_tokens"] == GOLDEN["no_usage"]["reasoning_tokens"]


def test_stream_reasoning_only_failure_with_provider_zero_keeps_the_estimate(monkeypatch):
    """The failure row and its persisted error both follow the observation."""
    result = _reasoning_only_result(
        monkeypatch,
        {"prompt_tokens": 5, "completion_tokens": 16,
         "completion_tokens_details": {"reasoning_tokens": 0}},
    )

    assert result["success"] is False
    assert result["available"] is True
    assert result["reasoning_tokens"] == GOLDEN["no_usage"]["reasoning_tokens"]
    error = result["error"] or ""
    assert "15 reasoning tokens" in error
    assert "0 reasoning tokens" not in error
