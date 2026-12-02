"""Streaming decode, timing, and deterministic-failure contracts.

Every test here encodes a reproduced defect at the decode/measurement boundary:

* T1  a compressed wire read allocated its whole expansion before the decoded
      byte budget was charged (~77 MB peak for an 8 MiB budget);
* T1b the same defect through ``state.read_capped_body`` (~148 MB for a 2 MB
      metadata body);
* T3  a deterministic protocol/budget breach was retried, re-downloading the
      same bytes ``1 + max_retries`` times (benchmark and health);
* T5  a spec-legal CR-only SSE stream was not parsed (events merged, "No
      tokens received");
* T6  ``compute_stream_metrics`` hard-coded ``available: True`` on the success
      path instead of the value it had just computed.

T2a (the removed ``aiter_bytes(chunk_size=64 KiB)`` buffering a whole stream)
lives in ``test_streaming_bounds.py``, where the old chunk_size assertion was.

T2b is deliberately not adopted as a latency gate: the auditor's pull-based
transport cannot produce an arrival earlier than the consumer's request, so
its measured inflation is an artifact of the fake (the queued/socket control
shows no inflation before or after the fix). The structural property that does
hold -- tokenization runs outside the timestamp window -- is pinned below.
"""
from __future__ import annotations

import asyncio
import json
import time
import tracemalloc
import zlib

import httpx
import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.state as st
from backend import scheduler, streaming
from backend.metrics import make_cache_entry
from scripts.tests._provider_fakes import Resp, StreamClient, sse

CAP = 1 << 20
STREAM_CAP = 8 << 20
PROVIDER = {"name": "Mock", "api_url": "https://mock.invalid/v1",
            "api_key": "k", "model_id": "mock-model", "_model_request_options": {}}


# ── helpers ──────────────────────────────────────────────────────────────────

class _Pieces(httpx.AsyncByteStream):
    def __init__(self, pieces, gap=0.0):
        self.pieces = pieces
        self.gap = gap

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece
            if self.gap:
                await asyncio.sleep(self.gap)


def _client(pieces, encoding=None, gap=0.0):
    def handler(request):
        headers = {"content-type": "text/event-stream"}
        if encoding:
            headers["content-encoding"] = encoding
        return httpx.Response(200, headers=headers, stream=_Pieces(pieces, gap))
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _consume(client):
    async def go():
        async with client.stream("POST", "https://mock.invalid", json={}) as resp:
            return [event async for event in streaming.aiter_sse_events(resp)]
    try:
        return asyncio.run(go())
    finally:
        asyncio.run(client.aclose())


def _drain(client):
    async def go():
        async with client.stream("POST", "https://mock.invalid", json={}) as resp:
            async for _event in streaming.aiter_sse_events(resp):
                pass
    try:
        asyncio.run(go())
    finally:
        asyncio.run(client.aclose())


def _gzip_bytes(block: bytes, mib: int) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    out = bytearray()
    for _ in range(mib):
        out += compressor.compress(block)
    out += compressor.flush()
    return bytes(out)


def _event(i: int = 0) -> bytes:
    return sse({"choices": [{"delta": {"content": "x"}, "index": i}]})


def _stream(resp):
    original = st.get_http_client
    st.get_http_client = lambda: StreamClient(resp)
    try:
        return asyncio.run(streaming.stream_test(dict(PROVIDER), "hi"))
    finally:
        st.get_http_client = original


# ── T1: compressed expansion cannot allocate before the budget sees it ───────

def test_compressed_expansion_cannot_allocate_past_the_decoded_piece_cap():
    block = _event() * ((1 << 20) // len(_event()))     # 1 MiB of legal events
    blob = _gzip_bytes(block, 64)                       # 64 MiB plaintext
    assert len(blob) > 65536
    st.c.max_event_bytes = CAP
    st.c.max_stream_bytes = STREAM_CAP

    # One 64 KiB wire read decodes to ~19 MiB pre-fix; httpx then copies it
    # through its ByteChunker before the budget is charged.
    client = _client([blob[:65536]], encoding="gzip")
    tracemalloc.start()
    try:
        with pytest.raises(streaming.ProviderProtocolError):
            _drain(client)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 8 * 65536, f"peak {peak} for a {CAP}-byte event cap"


def test_capped_body_reader_does_not_allocate_the_expansion():
    blob = _gzip_bytes(b"\0" * (1 << 20), 64)
    st.c.max_event_bytes = CAP

    async def go():
        client = _client([blob[:65536]], encoding="gzip")
        try:
            async with client.stream("POST", "https://mock.invalid", json={}) as resp:
                with pytest.raises(st.BodyTooLargeError):
                    await st.read_capped_body(resp, 2_000_000)
        finally:
            await client.aclose()

    tracemalloc.start()
    try:
        asyncio.run(go())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    # 2 MB retained body + one 64 KiB piece + zlib window, not the 148 MB
    # allocation a single decoded wire read used to make.
    assert peak < 8_000_000, f"peak {peak} for a 2 MB body cap"


@pytest.mark.parametrize("encoding", [None, "identity", "gzip", "deflate"])
def test_supported_codings_decode_identically(encoding):
    body = _event(0) + _event(1) + _event(2)
    if encoding == "gzip":
        encoded = _gzip_bytes(body, 1)
    elif encoding == "deflate":
        encoded = zlib.compress(body)
    else:
        encoded = body
    # Seven-byte wire pieces split the gzip header and the deflate stream, so
    # the incremental decoder is exercised across raw reads.
    pieces = [encoded[i:i + 7] for i in range(0, len(encoded), 7)]
    events = _consume(_client(pieces, encoding=encoding))
    assert [name for name, _ in events] == [None, None, None]
    assert [json.loads(data)["choices"][0]["index"] for _, data in events] == [0, 1, 2]


def test_an_unsupported_coding_is_refused_not_yielded_as_identity():
    client = _client([b"not-br-data"], encoding="br")
    async def go():
        async with client.stream("POST", "https://mock.invalid", json={}) as resp:
            with pytest.raises(httpx.DecodingError):
                [event async for event in streaming.aiter_sse_events(resp)]
    try:
        asyncio.run(go())
    finally:
        asyncio.run(client.aclose())


def test_shared_client_advertises_only_what_the_decoder_handles():
    client = st.get_http_client()
    try:
        tokens = {t.strip() for t in client.headers["accept-encoding"].split(",")}
    finally:
        asyncio.run(client.aclose())
        st.reset_http_client()
    assert tokens == {"gzip", "deflate"}
    assert tokens <= st._DECODABLE_CODINGS


# ── T3: a deterministic protocol breach is terminal ────────────────────────

@pytest.mark.parametrize(("test_type", "mid_stream"), [
    (st.TEST_BENCHMARK, False),
    (st.TEST_BENCHMARK, True),
    (st.TEST_HEALTH, False),
])
def test_a_deterministic_protocol_breach_is_not_retried(
        fresh_db, monkeypatch, test_type, mid_stream):
    key = next(entry["id"] for entry in st.model_registry
               if entry["provider"] == "Example OpenAI-Compatible")
    chunks = ([sse({"choices": [{"delta": {"content": "hello"}}]})]
              if mid_stream else [])
    chunks.append(b"x" * (64 * 1024))       # never forms an event
    client = StreamClient(Resp(chunks))

    saved_cache = dict(st.model_cache)
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    monkeypatch.setattr(st.c, "max_retries", 2)
    monkeypatch.setattr(st.c, "retry_delay", 0)
    monkeypatch.setattr(st.c, "max_event_bytes", 1024)
    monkeypatch.setattr(st.c, "max_stream_bytes", 16384)
    monkeypatch.setattr(st, "_shutting_down", False)
    monkeypatch.setattr(st, "running_tests", set())
    monkeypatch.setattr(st, "running_health", set())
    monkeypatch.setattr(scheduler, "_global_gate", None)
    monkeypatch.setattr(scheduler, "_provider_gates", {})
    st.model_cache.clear()
    st.model_cache[key] = make_cache_entry(status="online")
    try:
        result = asyncio.run(scheduler.run_test(key, test_type))
        history = fresh_db.get_model_history(key, 10, test_type=test_type)
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_cache)

    # Pre-fix: 1 + max_retries = 3 calls and 3 rows.
    assert client.streams == 1
    assert result.get("retryable") is False, result
    assert result["error"] == "Malformed response"
    assert len(history) == 1, [row.get("error") for row in history]
    if mid_stream:
        assert result["success"] is True
        assert result["degraded"] is True
        assert result["degraded_reason"] == "stream_error"


def test_the_retry_flag_is_internal_and_never_reaches_the_wire():
    assert st.strip_internal({"retryable": False, "error": "Malformed response"}) == {
        "error": "Malformed response"}


# ── T5: WHATWG SSE accepts CR, LF, and CRLF ────────────────────────────────

def test_cr_only_event_stream_is_parsed():
    st.c.max_event_bytes = CAP
    st.c.max_stream_bytes = STREAM_CAP
    event = b'data: {"a":1}'
    assert _consume(_client([event + b"\r\r" + event + b"\r\r"])) == [
        (None, '{"a":1}'), (None, '{"a":1}')]


def test_cr_only_events_reach_the_stream_parser_with_tokens():
    st.c.max_event_bytes = CAP
    st.c.max_stream_bytes = STREAM_CAP
    events = [b'data: {"choices":[{"delta":{"content":"x"}}]}\r\r'] * 2
    result = _stream(Resp(events))

    assert result["success"] is True, result
    assert result["available"] is True
    assert result["token_count"] == 2


def test_crlf_split_across_pieces_and_multiline_data_are_unchanged():
    st.c.max_event_bytes = CAP
    st.c.max_stream_bytes = STREAM_CAP
    # A CRLF pair split across two pieces is one terminator, not two lines.
    assert _consume(_client([b"data: a\r", b"\n", b"data: b\r", b"\n\r", b"\n"])) == [
        (None, "a\nb")]
    # A whole CRLF multi-line event joins its data lines with a newline.
    assert _consume(_client([b"data: a\r\ndata: b\r\n\r\n"])) == [(None, "a\nb")]


# ── T6: the success path reports the computed availability ─────────────────

def test_non_200_is_unavailable_on_the_success_path():
    result = streaming.compute_stream_metrics(
        model_label="Mock::m", is_anthropic=False, api_token_limit=100,
        start=0.0, end=1.0, first_token_time=0.1, last_token_time=0.9,
        token_times=[0.1, 0.5, 0.9], chunk_tokens=[2, 2, 2],
        answer_token_estimate=6, reasoning_token_estimate=0,
        answer_token_count=3, reasoning_token_count_observed=0,
        usage_info=None, usage_source=None, finish_reason="stop",
        error=None, error_trace=None, status_code=500,
        stream_error_after_tokens=False, thinking_start_time=None,
        thinking_end_time=None, network_rtt_ms=None, raw_chunks_log=[],
    )
    assert result["available"] is False


# ── Token timestamps: transport arrival, not tokenization completion ───────

def test_both_tokens_of_one_event_share_the_arrival_timestamp(monkeypatch):
    """Tokenizing one delta cannot become the next delta's arrival gap.

    The auditor's pull-based 100 KB ITL test is not adopted: no clock read can
    recover an arrival that does not exist before the consumer asks, and its
    queued/socket control shows no inflation before or after this change. This
    structural property is what the fix guarantees instead.
    """
    real_count = streaming._count_tokens

    def slow_count(text):
        time.sleep(0.05)
        return real_count(text)

    monkeypatch.setattr(streaming, "_count_tokens", slow_count)
    state = streaming._StreamState()
    arrival = 12.5
    state.record_token("reasoning", True, arrival)
    state.record_token("answer", False, arrival)

    assert list(state.token_times) == [arrival, arrival]
    assert state.last_token_time - state.first_token_time == 0.0


def test_stream_test_passes_the_transport_arrival_to_record_token(monkeypatch):
    seen = []
    original = streaming._StreamState.record_token

    def spy(self, text, is_reasoning, at=None):
        seen.append(at)
        return original(self, text, is_reasoning, at)

    monkeypatch.setattr(streaming._StreamState, "record_token", spy)
    result = _stream(Resp([sse({"choices": [{"delta": {"content": "hello"}}]})]))

    assert result["success"] is True
    assert seen and all(at is not None for at in seen)


# ── Stream state stays proportional to the byte budget, not to a list ──────

def test_stream_state_is_compact_at_the_shipped_byte_budget():
    """178,481 minimal deltas are what the 8 MiB budget admits (47 B each).

    Pre-fix the two lists retained 40.2 B per chunk (~7.2 MB per stream).
    ``array('d')`` + ``array('I')`` retain ~12.6 B (~2.25 MB): the literal
    "<2 MB" target is arithmetically unreachable without 'H', which overflows
    above 65,535 tokens in one legal 1 MiB delta. The metric arithmetic reads
    the same indexed values.
    """
    count = 178_481
    event = b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
    body = event * count
    assert len(body) < 8 * 1024 * 1024, len(body)
    st.c.max_event_bytes = CAP
    st.c.max_stream_bytes = STREAM_CAP

    state = streaming._StreamState()

    async def go():
        async for _name, data in streaming.aiter_sse_events(Resp([body])):
            parsed = streaming.parse_openai_chunk(json.loads(data))
            content = parsed.get("content")
            if content:
                state.record_token(content, False)

    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        asyncio.run(go())
        retained = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()

    assert len(state.chunk_tokens) == len(state.token_times) == count
    assert retained < 2_500_000, f"retained {retained} for {count} chunks"
