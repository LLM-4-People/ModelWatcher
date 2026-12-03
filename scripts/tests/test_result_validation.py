"""Regression tests for provider-controlled result fields (round-8 A1-1).

Every value exercised here is something a provider response can put into a
benchmark/health record: OpenAI ``completion_tokens_details.reasoning_tokens``
or a top-level ``reasoning_tokens``, the Anthropic ``output_tokens`` inference,
and ``choices[0].finish_reason`` / ``delta.stop_reason``. Before the canonical
normalizer, a JSON integer of ``10**30`` wedged SQLite and every later batch
flush, a lone surrogate made orjson raise so ``/api/metrics`` answered 500 for
every client, and a 20 MB string was stored and re-served on every poll.

The assertions are deliberately about storage/serialisation, not about the
exact rewritten value: a field may be kept, coerced, bounded, or dropped, but
the record and the cache payload must always be storable and serialisable.
"""

import asyncio
import json
import logging
import math

import httpx
import orjson
import pytest
from _config_helpers import configured as _loaded_config  # noqa: F401 - pytest fixture

import backend.state as st
from backend import config, db, streaming
from backend.metrics import ensure_model
from backend.state import strip_internal

_MODEL_KEY = "TestProv::model-x"
_PROVIDER = {
    "name": "TestProv",
    "api_url": "https://api.example.com/v1",
    "api_key": "k",
    "model_id": "model-x",
}
_ANTHROPIC = {**_PROVIDER, "api_url": "https://api.anthropic.com/v1", "model_id": "claude-x"}


# ── provider vectors ────────────────────────────────────────────────────────

_PROVIDER_VECTORS = [
    ("reasoning_tokens", 10**30),
    ("reasoning_tokens", -(10**30)),
    ("reasoning_tokens", math.inf),
    ("reasoning_tokens", -math.inf),
    ("reasoning_tokens", math.nan),
    ("reasoning_tokens", -5),
    ("reasoning_tokens", "10"),
    ("reasoning_tokens", True),
    ("reasoning_tokens", [1, 2]),
    ("reasoning_tokens", {"n": 1}),
    ("completion_tokens", 10**30),
    ("completion_tokens", "12"),
    ("completion_tokens", math.inf),
    ("tps", 10**30),
    ("tps", math.nan),
    ("tps", math.inf),
    ("ttft_ms", 10**30),
    ("ttft_ms", 10**400),
    ("ttft_ms", -1.0),
    ("finish_reason", "\ud800"),
    ("finish_reason", "stop\x1b[31m\n2099-01-01 00:00:00,000 ERROR forged"),
    ("finish_reason", "x" * 200_000),
    ("finish_reason", ["stop"]),
    ("finish_reason", {"why": "stop"}),
    ("finish_reason", 10**30),
    ("error", "boom\x1b[31m\n2099-01-01 ERROR forged"),
    ("error", "\ud800"),
    ("error_trace", "\ud800"),
    ("request_id", "\ud800"),
    ("request_id", "req\n2099-01-01 ERROR forged"),
    ("degraded_reason", "x\n2099-01-01 ERROR forged"),
]


def _is_storable_scalar(value) -> bool:
    if value is None or isinstance(value, (bool, str)):
        return True
    if isinstance(value, int):
        return -(2**63) <= value <= 2**63 - 1
    if isinstance(value, float):
        return math.isfinite(value)
    return False


@pytest.mark.parametrize(("field", "value"), _PROVIDER_VECTORS,
                         ids=[f"{f}:{type(v).__name__}:{i}" for i, (f, v) in
                              enumerate(_PROVIDER_VECTORS)])
def test_every_provider_result_vector_is_storable(fresh_db, field, value):
    """A hostile field is normalized; the record still reaches SQLite/orjson."""
    ensure_model(_MODEL_KEY)
    record = streaming.make_result(
        available=True, success=True, test_type=st.TEST_BENCHMARK,
        timestamp="2026-11-30T00:00:00Z", ts_epoch=1.0, **{field: value},
    )

    assert _is_storable_scalar(record[field]), (
        f"{field} kept an unstorable {type(record[field]).__name__}: {record[field]!r:.80}")
    # Both storage layers must accept the whole record.
    orjson.dumps(record)
    asyncio.run(db.record_result_async(_MODEL_KEY, record, True, st.model_cache))

    rows = db.get_model_history(_MODEL_KEY, limit=5)
    assert len(rows) == 1, "the record did not reach SQLite"

    last = st.model_cache[_MODEL_KEY]["last_test"]
    orjson.dumps(strip_internal(last))

    if field == "finish_reason":
        stored = last.get("finish_reason")
        assert stored is None or len(stored) <= 64
        assert "\n" not in (stored or "")
    if field == "reasoning_tokens":
        stored = last.get("reasoning_tokens")
        assert stored is None or _is_storable_scalar(stored)


def test_finish_reason_keeps_a_real_value_and_newline_becomes_a_space():
    record = streaming.make_result(finish_reason="stop")

    assert record["finish_reason"] == "stop"
    cleaned = streaming.make_result(finish_reason="stop\nforged")
    assert cleaned["finish_reason"] == "stop forged"


def test_error_trace_keeps_its_line_breaks():
    """A stored traceback is diagnostic text: flattening it ruined the artifact.

    Round-12 L7: every text field went through ``single_line``, so the only
    consumer (an operator reading SQLite) saw one unreadable line.
    """
    trace = ('Traceback (most recent call last):\n'
             '  File "x.py", line 1, in <module>\n'
             "ValueError: boom")

    out = streaming.normalize_result({"error_trace": trace})

    assert out["error_trace"] == trace
    assert out["error_trace"].count("\n") == 2


def test_error_trace_strips_controls_but_not_newlines():
    raw = "a\nb\rc\x00d\x1be\u2028f\ud800g\t"

    assert streaming.normalize_result({"error_trace": raw})["error_trace"] == "a\nbcdefg"
    # CRLF collapses to LF rather than becoming a second kind of line break.
    assert streaming.normalize_result(
        {"error_trace": "a\r\nb"})["error_trace"] == "a\nb"


def test_error_trace_is_bounded_to_its_own_budget():
    from backend.security import MAX_ERROR_TRACE_LEN

    stored = streaming.normalize_result(
        {"error_trace": "line of a trace\n" * 2500})["error_trace"]

    assert len(stored) == MAX_ERROR_TRACE_LEN
    assert stored.startswith("line of a trace\n")


def test_only_the_trace_keeps_line_breaks():
    """The multi-line rule is one field's exception, not a widening."""
    out = streaming.normalize_result({
        "error": "boom\n2099-01-01 ERROR forged",
        "finish_reason": "stop\n2099-01-01 ERROR forged",
        "degraded_reason": "x\nforged",
        "request_id": "req\n2099-01-01 ERROR forged",
    })

    assert "\n" not in out["error"]
    assert "\n" not in out["finish_reason"]
    assert "\n" not in out["degraded_reason"]
    assert "\n" not in out["request_id"]


def test_a_bad_field_never_discards_the_whole_result():
    """One unusable provider value must not blind the model's monitoring."""
    record = streaming.make_result(
        available=True, success=True, tps=42.5, ttft_ms=120.0,
        reasoning_tokens=10**30, finish_reason={"why": "stop"},
    )

    assert record["available"] is True and record["success"] is True
    assert record["tps"] == 42.5 and record["ttft_ms"] == 120.0
    assert record["reasoning_tokens"] is None
    assert record["finish_reason"] is None


def test_healthy_and_poisoned_results_both_persist_with_healthy_metrics_intact(
        fresh_db):
    """The poison row must not damage or block the healthy one."""
    ensure_model(_MODEL_KEY)
    healthy = streaming.make_result(
        available=True, success=True, test_type=st.TEST_BENCHMARK,
        timestamp="2026-11-30T00:00:00Z", ts_epoch=1.0,
        tps=42.0, ttft_ms=100.0, completion_tokens=50, token_count=50,
    )
    poison = streaming.make_result(
        available=True, success=True, test_type=st.TEST_BENCHMARK,
        timestamp="2026-11-30T00:00:01Z", ts_epoch=2.0,
        finish_reason="\ud800", reasoning_tokens=10**30,
    )

    asyncio.run(db.record_result_async(_MODEL_KEY, healthy, True, st.model_cache))
    asyncio.run(db.record_result_async(_MODEL_KEY, poison, True, st.model_cache))

    rows = db.get_model_history(_MODEL_KEY, limit=10)
    assert len(rows) == 2
    assert {row["tps"] for row in rows if row.get("tps") is not None} == {42.0}


def test_metrics_endpoint_stays_200_after_a_raw_poisoned_record(fresh_db):
    """The real route must serialize the published cache, not answer 500.

    The record bypasses ``make_result`` deliberately: the writer is the other
    producer boundary, and it must normalize before publishing to the cache.
    """
    from backend.main import app

    key = st.model_registry[0]["id"]
    ensure_model(key)
    raw = {
        "timestamp": "2026-11-30T00:00:00Z", "ts_epoch": 1.0,
        "available": True, "success": True, "test_type": st.TEST_BENCHMARK,
        "reasoning_tokens": 10**30, "finish_reason": "\ud800",
    }
    asyncio.run(db.record_result_async(key, raw, True, st.model_cache))

    async def fetch():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.get("/api/metrics")

    response = asyncio.run(fetch())
    assert response.status_code == 200
    assert "\ud800" not in response.text


# ── the real SSE path (OpenAI) ──────────────────────────────────────────────


class _Resp:
    def __init__(self, chunks, status_code=200, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class _Ctx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _Client:
    def __init__(self, resp):
        self._resp = resp

    def stream(self, *args, **kwargs):
        return _Ctx(self._resp)


def _sse(obj) -> bytes:
    return ("data: " + json.dumps(obj) + "\n\n").encode()


def _run_stream(monkeypatch, provider, resp):
    config.reload_config()
    monkeypatch.setattr(st, "get_http_client", lambda: _Client(resp))
    return asyncio.run(streaming.stream_test(provider, "hi"))


def test_openai_reasoning_tokens_gigantic_is_dropped_and_result_survives(monkeypatch):
    resp = _Resp([
        _sse({"choices": [{"delta": {"content": "hello"}}]}),
        _sse({"choices": [{"delta": {}}], "usage": {
            "completion_tokens": 10,
            "completion_tokens_details": {"reasoning_tokens": 10**30},
        }}),
        b"data: [DONE]\n\n",
    ])

    result = _run_stream(monkeypatch, _PROVIDER, resp)

    assert result["success"] is True and result["available"] is True
    assert result["reasoning_tokens"] is None
    orjson.dumps(result)


def test_overflowing_completion_tokens_falls_back_and_still_records_a_row(
        fresh_db, monkeypatch):
    """``10**400`` raised from ``math.isfinite`` and lost the whole result.

    The function's contract is "reject an unusable usage field and let the
    caller fall back"; the end-to-end proof is that the stream completes, uses
    the local token accounting, and the row is stored (pre-fix ``run_test``
    classified the OverflowError as an internal error and recorded nothing).
    """
    key = _MODEL_KEY
    resp = _Resp([
        _sse({"choices": [{"delta": {"content": "hello "}}]}),
        _sse({"choices": [{"delta": {"content": "world"}}]}),
        _sse({"choices": [{"delta": {}}],
              "usage": {"completion_tokens": 10**400}}),
        b"data: [DONE]\n\n",
    ])

    result = _run_stream(monkeypatch, _PROVIDER, resp)

    assert result["success"] is True and result["available"] is True
    assert result["completion_tokens"] is None, "an unstorable usage field must be dropped"
    # Two content chunks -> the chunk fallback keeps the measurement usable.
    assert result["token_count"] == 2
    assert result["tps"] is not None
    result["timestamp"] = "2026-11-30T00:00:00Z"
    result["ts_epoch"] = 1.0
    result["test_type"] = st.TEST_BENCHMARK
    ensure_model(key)  # _run_stream's reload_config prunes a pre-seeded entry

    asyncio.run(db.record_result_async(key, result, True, st.model_cache))

    rows = db.get_model_history(key, limit=5)
    assert len(rows) == 1, "the fallback result did not reach SQLite"
    # The served projection drops None fields; the rejected usage value is not
    # a fabricated measurement on the row.
    assert "completion_tokens" not in rows[0]
    assert rows[0]["token_count"] == 2


def test_openai_finish_reason_number_and_surrogate_are_dropped(monkeypatch):
    for bad in (10**30, "\ud800", ["stop"], {"why": "stop"}):
        resp = _Resp([
            _sse({"choices": [{"delta": {"content": "hello"}, "finish_reason": bad}]}),
            b"data: [DONE]\n\n",
        ])
        result = _run_stream(monkeypatch, _PROVIDER, resp)

        assert result["success"] is True
        assert result["finish_reason"] is None
        orjson.dumps(result)


def test_anthropic_huge_output_tokens_cannot_wedge_the_inference(monkeypatch):
    """Anthropic infers reasoning as raw output_tokens - answer_tokens."""
    resp = _Resp([
        _sse({"type": "message_start", "message": {"usage": {
            "input_tokens": 4, "output_tokens": 10**30}}}),
        _sse({"type": "content_block_start", "index": 0,
              "content_block": {"type": "thinking"}}),
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "thinking_delta", "thinking": "hmm"}}),
        _sse({"type": "content_block_start", "index": 1,
              "content_block": {"type": "text"}}),
        _sse({"type": "content_block_delta", "index": 1,
              "delta": {"type": "text_delta", "text": "hello there"}}),
        _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
              "usage": {"output_tokens": 10**30}}),
        _sse({"type": "message_stop"}),
    ])

    result = _run_stream(monkeypatch, _ANTHROPIC, resp)

    assert result["success"] is True
    # The provider number is unusable, so the local reasoning-text estimate is
    # the only count left - never the 10**30.
    assert result["reasoning_tokens"] is None or result["reasoning_tokens"] < 100
    orjson.dumps(result)


def test_anthropic_surrogate_stop_reason_is_dropped(monkeypatch):
    resp = _Resp([
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "hello"}}),
        _sse({"type": "message_delta", "delta": {"stop_reason": "\ud800"}}),
        _sse({"type": "message_stop"}),
    ])

    result = _run_stream(monkeypatch, _ANTHROPIC, resp)

    assert result["success"] is True
    assert result["finish_reason"] is None
    orjson.dumps(result)


# ── A1-9: the same text rule governs the log line ───────────────────────────


def test_finish_reason_cannot_forge_a_second_log_record(caplog):
    """One record, no forged timestamped second line."""
    forged = "length\n2099-01-01 00:00:00,000 ERROR forged finish_reason"

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        streaming.compute_stream_metrics(
            model_label="P::m", is_anthropic=False, api_token_limit=100,
            start=0.0, end=1.0, first_token_time=None, last_token_time=None,
            token_times=[], chunk_tokens=[], answer_token_estimate=0,
            reasoning_token_estimate=0, answer_token_count=0,
            reasoning_token_count_observed=0,
            usage_info=None, usage_source=None, finish_reason=forged,
            error=None, error_trace=None, status_code=200,
            stream_error_after_tokens=False, thinking_start_time=None,
            thinking_end_time=None, network_rtt_ms=None, raw_chunks_log=[],
        )

    records = [r for r in caplog.records if "No tokens received" in r.getMessage()]
    assert len(records) == 1, caplog.records
    assert "\n" not in records[0].getMessage()
    assert "ERROR forged" in records[0].getMessage()
    # The forged prefix is inside the one record, not a second one.
    assert not any("2099-01-01" in r.getMessage() and "No tokens" not in r.getMessage()
                   for r in caplog.records)


def test_raw_chunk_log_cannot_forge_a_second_record(caplog):
    forged = '{"choices":[{"delta":{"content":"x\u2028 2099 ERROR forged"}}]}'

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        streaming.compute_stream_metrics(
            model_label="P::m", is_anthropic=False, api_token_limit=100,
            start=0.0, end=1.0, first_token_time=None, last_token_time=None,
            token_times=[], chunk_tokens=[], answer_token_estimate=0,
            reasoning_token_estimate=0, answer_token_count=0,
            reasoning_token_count_observed=0,
            usage_info=None, usage_source=None, finish_reason="stop",
            error=None, error_trace=None, status_code=200,
            stream_error_after_tokens=False, thinking_start_time=None,
            thinking_end_time=None, network_rtt_ms=None,
            raw_chunks_log=[forged],
        )

    message = next(r.getMessage() for r in caplog.records
                   if "No tokens received" in r.getMessage())
    assert "\u2028" not in message
    assert len(message.splitlines()) == 1
