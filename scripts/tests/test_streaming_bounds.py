"""Provider-controlled SSE assembly and JSON nesting stay bounded.

A5-4: the SSE buffer was an immutable ``bytes`` copied twice per chunk with no
cap, so a provider that never ends an event grew it for the whole request
window (33.6 MB input -> 67 MB peak, 5.9 s). It is now a bytearray with
per-chunk CRLF normalization, and one event above ``testing.max_event_bytes``
is a provider protocol failure.

A5-3: ``json.loads`` and the request-id walker recurse over provider-controlled
nesting. ``RecursionError`` was classified as an internal code bug, so the
failure row (and a stream that already delivered tokens) was dropped. Each
provider parse boundary now treats it like any other malformed chunk. A walk
that stops at its depth bound is a third outcome (``truncated``), so the
raw-body regex can never resurrect an escaped id from an unvisited branch.

The memory residual is closed too: decoded transport pieces are bounded to
``min(max_event_bytes, 64 KiB)`` before assembly (``state.iter_decoded_pieces``),
and the unterminated tail is checked before a piece is copied into the buffer, so
one huge transport chunk peaks near the event cap instead of at the chunk size.
"""
from __future__ import annotations

import asyncio
import copy
import gzip
import json
import random
import time
import tracemalloc
import zlib
from pathlib import Path

import httpx
import pytest
import yaml
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.state as st
from backend import config_validation, scheduler, streaming
from backend.metrics import make_cache_entry
from scripts.tests._provider_fakes import Resp, StreamClient, sse

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "config" / "app.yaml.example"

PROVIDER = {"name": "Mock", "api_url": "https://mock.invalid/v1",
            "api_key": "k", "model_id": "mock-model"}

DEEP_CHUNK = b"data: " + b"[" * 50_000 + b"]" * 50_000 + b"\n\n"
DEEP_BODY = b"[" * 5_000 + b"]" * 5_000


class _Endless:
    """A response that streams one repeated chunk up to ``total`` bytes."""

    def __init__(self, chunk: bytes, total: int):
        self.chunk = chunk
        self.total = total
        self.sent = 0
        self.status_code = 200
        self.headers: dict = {}

    async def aiter_bytes(self):
        while self.sent < self.total:
            self.sent += len(self.chunk)
            yield self.chunk


class _Chunks:
    def __init__(self, chunks):
        self.chunks = chunks

    async def aiter_bytes(self):
        for chunk in self.chunks:
            yield chunk


def _collect(resp, cap: int | None = None):
    if cap is not None:
        st.c.max_event_bytes = cap
    return asyncio.run(_consume(resp))


async def _consume(resp):
    return [event async for event in streaming.aiter_sse_events(resp)]


def _count_events(resp, cap: int):
    """Drain a stream without retaining an event, so only the buffer memory counts."""
    st.c.max_event_bytes = cap

    async def consume():
        count = 0
        async for _event in streaming.aiter_sse_events(resp):
            count += 1
        return count

    return asyncio.run(consume())


def _stream(resp):
    client = StreamClient(resp)
    original = st.get_http_client
    st.get_http_client = lambda: client
    try:
        return asyncio.run(streaming.stream_test(dict(PROVIDER), "hi"))
    finally:
        st.get_http_client = original


# ═══════════════════════════════════════════════════════════════════════════
# A5-4 - bounded assembly, per-event cap, CRLF across chunk boundaries
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("delimiter", [False, True])
def test_oversized_event_is_rejected_at_the_cap(delimiter):
    """No-delimiter input and one oversized complete event are both faults."""
    cap = 1024 * 1024
    total = 32 * 1024 * 1024
    chunk = b"x" * 65536
    resp = _Chunks([b"data: " + chunk * 32 + b"\n\n"]) if delimiter else _Endless(chunk, total)

    tracemalloc.start()
    started = time.monotonic()
    try:
        with pytest.raises(streaming.ProviderProtocolError,
                           match=rf"SSE event exceeds {cap} bytes"):
            _collect(resp, cap)
        elapsed = time.monotonic() - started
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    if not delimiter:
        assert resp.sent <= cap + 4 * len(chunk), (
            f"read {resp.sent} bytes for a {cap}-byte event cap")
        assert peak < 2 * cap, (
            f"peak {peak} is not near the {cap}-byte cap; the buffer copy is back")
        assert elapsed < 5, f"{elapsed:.2f}s to reject a {cap}-byte event"
    else:
        assert peak < 3 * cap, f"peak {peak} for one {2 * cap}-byte chunk"


@pytest.mark.parametrize(("cap", "rejected"), [(1024, True), (2048, False)])
def test_complete_event_cap_covers_an_overrun_in_the_delimiter_piece(cap, rejected):
    """The pre-copy guard is skipped when the delimiter arrives with the overrun.

    A first piece below the cap and a second piece carrying both the remaining
    bytes and ``\\n\\n`` never reaches the unterminated-tail guard, so only the
    complete-event cap can reject the 1,105-byte event. The same event is legal
    at 2048, which proves the cap, not the chunk shape, decides.
    """
    chunks = [b"data: " + b"x" * 900, b"y" * 200 + b"\n\n"]
    if rejected:
        with pytest.raises(streaming.ProviderProtocolError,
                           match=rf"SSE event exceeds {cap} bytes"):
            _collect(_Chunks(chunks), cap)
    else:
        assert _collect(_Chunks(chunks), cap) == [(None, "x" * 900 + "y" * 200)]


# ── The per-event cap is monotonic at its own boundary ──────────────────────
#
# The pre-buffer guard counted the first `\n` of a split `\n\n` terminator as
# event content, so with a 1024-byte cap a 1023-byte event was rejected while
# 1022 and 1024 were accepted, and a 1024-byte event delivered one byte at a
# time was rejected. The guard now admits the two-byte terminator a legal
# event may still be waiting for; the content check after assembly (and for
# the unresolved tail) remains the exact cap.


def _block(content_bytes: int) -> bytes:
    """One SSE event whose complete block (delimiter excluded) is *content_bytes*."""
    return b"data: " + b"x" * (content_bytes - len(b"data: ")) + b"\n\n"


@pytest.mark.parametrize("length", [1022, 1023, 1024])
@pytest.mark.parametrize("delivery", ["whole", "byte-at-a-time"])
def test_a_legal_event_at_the_cap_assembles_at_every_chunk_alignment(length, delivery):
    data = _block(length)
    chunks = (
        [data[i:i + 1] for i in range(len(data))]
        if delivery == "byte-at-a-time" else [data]
    )

    assert _collect(_Chunks(chunks), 1024) == [
        (None, "x" * (length - len(b"data: ")))
    ]


@pytest.mark.parametrize("delivery", ["whole", "byte-at-a-time"])
def test_one_byte_over_the_event_cap_is_rejected_at_every_alignment(delivery):
    data = _block(1025)
    chunks = (
        [data[i:i + 1] for i in range(len(data))]
        if delivery == "byte-at-a-time" else [data]
    )

    with pytest.raises(streaming.ProviderProtocolError,
                       match=r"SSE event exceeds 1024 bytes"):
        _collect(_Chunks(chunks), 1024)


@pytest.mark.parametrize(
    "delivery",
    ["whole", "first-byte", "after-first-newline", "byte-at-a-time"],
)
def test_consecutive_cap_sized_events_assemble_at_every_alignment(delivery):
    """A terminator straddling the join drains the first event, not the second.

    The pre-copy bound counted the first event's tail plus the second event's
    bytes as one unterminated event when the first ``\\n`` sat in the buffer and
    the second arrived in the piece. Both events are exactly at the cap, so
    neither may be rejected and neither may be truncated.
    """
    first = _block(1024)
    second = b"data: " + b"y" * (1024 - len(b"data: ")) + b"\n\n"
    data = first + second
    if delivery == "whole":
        chunks = [data]
    elif delivery == "first-byte":
        chunks = [data[:1], data[1:]]
    elif delivery == "after-first-newline":
        # Ends the first chunk after the first half of the split terminator.
        chunks = [data[:1025], data[1025:]]
    else:
        chunks = [data[i:i + 1] for i in range(len(data))]

    assert _collect(_Chunks(chunks), 1024) == [
        (None, "x" * (1024 - len(b"data: "))),
        (None, "y" * (1024 - len(b"data: "))),
    ]


@pytest.mark.parametrize(
    "data",
    [
        b"data: " + b"x" * (1025 - len(b"data: ")),
        b"x" * 1025,
    ],
    ids=["data-line", "no-prefix"],
)
def test_an_unterminated_line_past_the_cap_is_rejected(data):
    """A stream that ends without ``\\n\\n`` is still bounded by the content cap."""
    with pytest.raises(streaming.ProviderProtocolError,
                       match=r"SSE event exceeds 1024 bytes"):
        _collect(_Chunks([data]), 1024)


def test_many_small_events_stream_past_the_single_event_cap():
    """The cap bounds one event, not the total bytes of a legitimate stream."""
    cap = 64 * 1024
    event = b"data: " + b"x" * 1020 + b"\n\n"
    events = _collect(_Chunks([event] * 4096), cap)

    assert len(events) == 4096
    assert events[0] == (None, "x" * 1020)


@pytest.mark.parametrize(("chunks", "expected"), [
    ([b"data: hello\r", b"\n\r\n"], [(None, "hello")]),
    ([b"data: a\r", b"\ndata: b\r\n\r\n"], [(None, "a\nb")]),
    ([b"data: x\r\r", b"\n\r\n"], [(None, "x")]),
    ([b"data: split\r", b"\ndata: line\r\n\r\n"], [(None, "split\nline")]),
])
def test_crlf_split_across_chunks_matches_whole_stream_normalization(chunks, expected):
    """A CRLF pair split across two aiter_bytes chunks still normalizes once."""
    assert _collect(_Chunks(chunks)) == expected


def test_capped_stream_is_a_durable_malformed_response():
    """The cap reaches the stored result as a provider failure, not a crash."""
    st.c.max_event_bytes = 4096
    result = _stream(_Endless(b"x" * 1024, 64 * 1024))

    assert result["success"] is False
    assert result["available"] is False
    assert result["error"] == "Malformed response"


# ═══════════════════════════════════════════════════════════════════════════
# A5-4 - config key contract
# ═══════════════════════════════════════════════════════════════════════════


def _example() -> dict:
    return yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))


def test_example_declares_the_production_default_and_reaches_state():
    assert _example()["testing"]["max_event_bytes"] == 1_048_576
    assert st.c.max_event_bytes == 1_048_576


@pytest.mark.parametrize("value", [0, -1, 1023])
def test_max_event_bytes_below_the_floor_is_rejected(value):
    doc = copy.deepcopy(_example())
    doc["testing"]["max_event_bytes"] = value
    with pytest.raises(ValueError, match=rf"max_event_bytes must be >= 1024 \(got {value}\)"):
        config_validation.validate_app_config(doc)


@pytest.mark.parametrize("value", [True, 1024.0, "1048576"])
def test_max_event_bytes_must_be_an_integer(value):
    doc = copy.deepcopy(_example())
    doc["testing"]["max_event_bytes"] = value
    with pytest.raises(ValueError, match=r"testing\.max_event_bytes must be an integer"):
        config_validation.validate_app_config(doc)


def test_max_event_bytes_is_required():
    doc = copy.deepcopy(_example())
    del doc["testing"]["max_event_bytes"]
    with pytest.raises(ValueError, match=r"testing\.max_event_bytes is required"):
        config_validation.validate_app_config(doc)


# ═══════════════════════════════════════════════════════════════════════════
# A5-3 - provider JSON nesting cannot suppress the result
# ═══════════════════════════════════════════════════════════════════════════


def test_deep_sse_chunk_after_tokens_is_skipped_and_result_survives():
    """A chunk json.loads cannot parse is provider noise, not our crash."""
    resp = Resp([sse({"choices": [{"delta": {"content": "hello"}}]}),
                 DEEP_CHUNK,
                 b"data: [DONE]\n\n"])
    result = _stream(resp)

    assert result["success"] is True
    assert result["available"] is True
    assert result["token_count"] == 1
    assert result["error"] is None


def test_deep_error_body_yields_the_safe_status_message():
    """The request-id scan and format_api_error both stop at the depth bound."""
    result = _stream(Resp([DEEP_BODY], status_code=500))

    assert result["success"] is False
    assert result["available"] is False
    assert result["error"] == "HTTP 500: Internal server error"


def test_deep_stream_error_chunk_is_a_durable_failure():
    """A parseable error chunk with deep nested data must not raise."""
    deep = b"[" * 1500 + b"]" * 1500
    chunk = (b'data: {"error":{"code":"api_error","message":"boom"},'
             b'"nested":' + deep + b"}\n\n")
    result = _stream(Resp([chunk]))

    assert result["success"] is False
    assert result["available"] is False
    assert result["error"] == "Stream error: Server error [api_error]"


def test_request_id_scan_is_bounded_on_a_deep_error_body():
    body = "[" * 1500 + "]" * 1500
    assert streaming._extract_request_id(body) is None


def test_deep_chunk_does_not_drop_the_run_test_row(fresh_db, monkeypatch):
    """End to end: a token arrives, the deep chunk is skipped, one row lands."""
    key = next(entry["id"] for entry in st.model_registry
               if entry["provider"] == "Example OpenAI-Compatible")
    client = StreamClient(Resp([
        sse({"choices": [{"delta": {"content": "hello"}}]}),
        DEEP_CHUNK,
        b"data: [DONE]\n\n",
    ]))
    saved_cache = dict(st.model_cache)
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    monkeypatch.setattr(st.c, "max_retries", 0)
    monkeypatch.setattr(st, "_shutting_down", False)
    monkeypatch.setattr(st, "running_tests", set())
    monkeypatch.setattr(st, "running_health", set())
    monkeypatch.setattr(scheduler, "_global_gate", None)
    monkeypatch.setattr(scheduler, "_provider_gates", {})
    st.model_cache.clear()
    st.model_cache[key] = make_cache_entry(status="online")
    try:
        result = asyncio.run(scheduler.run_test(key))
        history = fresh_db.get_model_history(key, 10)
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_cache)

    assert result["success"] is True, result
    assert len(history) == 1, f"expected exactly one durable row, got {len(history)}"
    assert history[0]["success"] is True
    assert history[0]["token_count"] == 1


# ═══════════════════════════════════════════════════════════════════════════
# A5-3 residual - depth truncation is a third outcome, not "no id key"
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(("depth", "expected"), [
    (30, "req-30"),
    (31, "req-31"),
    (32, None),
    (40, None),
])
def test_request_id_scan_distinguishes_depth_truncation(depth, expected):
    """A key above the bound is found; a truncated walk is unknown, not absent."""
    body = '{"a":' * depth + f'{{"request_id":"req-{depth}"}}' + "}" * depth
    found, _saw_key, truncated = streaming._scan_request_id(json.loads(body))

    if expected is None:
        assert found is None
        assert truncated is True, "a depth-limited walk must not look like a clean miss"
    else:
        assert found == expected
        assert truncated is False
    assert streaming._extract_request_id(body) == expected


def test_escaped_id_at_the_depth_bound_is_never_resurrected():
    """Depth 32 used to return the escaped spelling through the regex fallback."""
    body = '{"a":' * 32 + '{"request_id":"req\\ud800"}' + "}" * 32
    assert streaming._scan_request_id(json.loads(body)) == (None, False, True)
    assert streaming._extract_request_id(body) is None


def test_escaped_id_above_the_depth_bound_is_still_rejected():
    """The saw_key guard (depth 31) and the truncated guard (depth 32) agree."""
    body = '{"a":' * 31 + '{"request_id":"req\\ud800"}' + "}" * 31
    assert streaming._scan_request_id(json.loads(body)) == (None, True, False)
    assert streaming._extract_request_id(body) is None


# ═══════════════════════════════════════════════════════════════════════════
# A5-4 residual - one transport chunk can no longer set the memory peak
# ═══════════════════════════════════════════════════════════════════════════


class _Pieces(httpx.AsyncByteStream):
    """A real httpx stream that yields each piece as it is produced."""

    def __init__(self, pieces, gap=0.0):
        self.pieces = pieces
        self.gap = gap

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece
            if self.gap:
                await asyncio.sleep(self.gap)


def _real_client(pieces, gap=0.0):
    def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_Pieces(pieces, gap),
        )
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_first_event_arrives_before_a_64_kib_read_accumulates():
    """The removed ``aiter_bytes(chunk_size=64 KiB)`` buffered a whole stream.

    ``chunk_size`` is an output size: httpx accumulates decoded bytes in a
    ``BytesIO`` and yields only at that size or EOF. A 1.5 KiB benchmark body
    (``target_total_tokens`` ~4k) was therefore delivered in one flush at EOF,
    so TTFT equalled the stream duration and every ITL was ~0. This is the only
    test that exercises httpx's real buffering; the other streaming fixtures
    yield their own chunks and cannot see it.
    """
    pieces = [sse({"choices": [{"delta": {"content": "x"}}]}) for _ in range(20)]
    st.c.max_event_bytes = 1024 * 1024
    st.c.max_stream_bytes = 8 * 1024 * 1024
    client = _real_client(pieces, gap=0.005)

    original = st.get_http_client
    st.get_http_client = lambda: client
    try:
        result = asyncio.run(streaming.stream_test(dict(PROVIDER), "hi"))
    finally:
        st.get_http_client = original
        asyncio.run(client.aclose())

    total = result["total_latency_ms"]
    # ~100 ms of transport time. Pre-fix TTFT tracked the EOF flush (~total);
    # the arrival timestamp of the first event must be a fraction of it.
    assert result["ttft_ms"] < total * 0.5, (result["ttft_ms"], total)
    assert result["raw_median_itl_ms"] > 2.5, result["raw_median_itl_ms"]


def test_one_huge_chunk_is_sliced_before_the_buffer_grows():
    """33 MiB yielded as one chunk must peak near the cap, not at the chunk."""
    cap = 1024 * 1024
    chunk = b"x" * (33 * 1024 * 1024)  # allocated before tracing starts
    resp = _Chunks([chunk])

    tracemalloc.start()
    started = time.monotonic()
    try:
        with pytest.raises(streaming.ProviderProtocolError,
                           match=rf"SSE event exceeds {cap} bytes"):
            _collect(resp, cap)
        elapsed = time.monotonic() - started
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak <= cap + 256 * 1024, (
        f"peak {peak} for a {cap}-byte cap; the 33 MiB chunk was copied")
    assert elapsed < 5, f"{elapsed:.2f}s to reject one huge chunk"


def test_a_delimiter_rich_huge_chunk_is_sliced_before_the_buffer_grows():
    """1.8 MB of complete events in one chunk must not be copied whole.

    The pre-copy guard is skipped when the piece already contains ``\\n\\n``,
    so a chunk made of complete events took the ``buf.extend`` path: without
    slicing, the peak followed the chunk instead of the 1 MiB event cap. The
    old huge-chunk fixture had no delimiter and only exercised the pre-copy
    guard.
    """
    cap = 1024 * 1024
    chunk = b"data: x\n\n" * 200_000  # allocated before tracing starts
    resp = _Chunks([chunk])

    tracemalloc.start()
    try:
        count = _count_events(resp, cap)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert count == 200_000
    assert peak <= cap + 256 * 1024, (
        f"peak {peak} for a delimiter-rich {len(chunk)}-byte chunk; "
        "the whole chunk was copied before its events were drained")


# ═══════════════════════════════════════════════════════════════════════════
# A5-4 residual - chunking fuzz: huge chunks, tiny chunks, delimiter splits
# ═══════════════════════════════════════════════════════════════════════════


def _whole_stream_reference(stream: bytes):
    """An independent whole-stream parse, with no chunker involved."""
    text = stream.replace(b"\r\n", b"\n").decode("utf-8", errors="replace")
    out = []
    for block in text.split("\n\n"):
        out.extend(streaming._parse_sse_text(block))
    return out


def _fuzz_stream(rng: random.Random) -> bytes:
    parts = []
    for i in range(rng.randint(1, 40)):
        eol = "\r\n" if rng.random() < 0.5 else "\n"
        payload = "".join(rng.choice("abcXYZ 0123") for _ in range(rng.randint(0, 80)))
        lines = []
        if rng.random() < 0.25:
            lines.append(f"event: e{i}")
        if rng.random() < 0.1:
            lines.append(f": comment {i}")
        lines.append(f"data: {payload}")
        if rng.random() < 0.3:
            lines.append(f"data: tail{i}")
        parts.append(eol.join(lines))
        parts.append(eol * 2)
    return "".join(parts).encode("utf-8")


def _fuzz_chunks(stream: bytes, rng: random.Random) -> list[bytes]:
    chunks = []
    i = 0
    while i < len(stream):
        r = rng.random()
        if r < 0.08 and len(stream) - i > 70_000:
            # One oversized multi-event chunk, well beyond the 64 KiB read size.
            end = min(len(stream), i + rng.randint(70_000, 200_000))
        elif r < 0.55:
            end = min(len(stream), i + rng.randint(1, 7))
        else:
            end = min(len(stream), i + rng.randint(1, 300))
        chunks.append(stream[i:end])
        i = end
    if rng.random() < 0.2:
        chunks.insert(rng.randrange(len(chunks) + 1), b"")
    return chunks


def test_chunking_fuzz_matches_the_whole_stream_parse():
    """Huge/small/empty chunks and CRLF boundaries cannot change the events."""
    cap = 1024 * 1024
    for seed in range(100):
        rng = random.Random(seed)
        stream = _fuzz_stream(rng)
        reference = _whole_stream_reference(stream)
        whole = _collect(_Chunks([stream]), cap)
        assert whole == reference, f"seed {seed}: whole-stream parse drifted"

        chunks = _fuzz_chunks(stream, rng)
        got = _collect(_Chunks(chunks), cap)
        assert got == reference, (
            f"seed {seed}: chunking changed the parse\n"
            f"chunks={[len(c) for c in chunks]!r}\n"
            f"got={got!r}\nref={reference!r}")
        # A 1-byte split is the most adversarial delimiter boundary.
        one_byte = [stream[i:i + 1] for i in range(len(stream))]
        assert _collect(_Chunks(one_byte), cap) == reference, (
            f"seed {seed}: 1-byte split changed the parse")


# ═══════════════════════════════════════════════════════════════════════════
# Truncated compressed transport bodies are refused, not served short
# ═══════════════════════════════════════════════════════════════════════════


class _RawChunks:
    """A wire-level response: coded bytes plus the header naming the coding."""

    def __init__(self, chunks, coding: str):
        self._chunks = chunks
        self.headers = {"content-encoding": coding}
        self.status_code = 200

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


def _wire(payload: bytes, coding: str, cut: int = 0) -> _RawChunks:
    body = payload[:len(payload) - cut] if cut else payload
    # Split so the decoder spans several reads, as a real socket does.
    step = max(1, len(body) // 3)
    return _RawChunks([body[i:i + step] for i in range(0, len(body), step)], coding)


def _drain(resp) -> bytes:
    async def consume():
        return b"".join([piece async for piece in st.iter_decoded_pieces(resp, 64 * 1024)])

    return asyncio.run(consume())


def test_a_complete_gzip_body_decodes_to_the_exact_plaintext():
    plain = b"data: hello\n\n" * 100
    coded = gzip.compress(plain)
    assert _drain(_wire(coded, "gzip")) == plain


@pytest.mark.parametrize("coding", ["gzip", "deflate"])
def test_a_truncated_compressed_body_is_refused(coding):
    plain = b"data: hello\n\n" * 100
    compress = gzip.compress if coding == "gzip" else zlib.compress
    coded = compress(plain)
    # Cut into the deflate payload, not only the trailer: the decoder must not
    # publish the bytes it could inflate before the stream ended.
    truncated = _wire(coded, coding, cut=max(9, len(coded) // 4))

    with pytest.raises(httpx.DecodingError, match="truncated"):
        _drain(truncated)

    # The same refusal reaches read_capped_body's parser mode, so a JSON body
    # cut mid-stream can never be parsed as complete.
    with pytest.raises(httpx.DecodingError, match="truncated"):
        asyncio.run(st.read_capped_body(_wire(coded, coding, cut=max(9, len(coded) // 4)),
                                        1024 * 1024))


def test_a_truncated_identity_body_is_not_flagged_as_truncated():
    """Only a coded stream carries an end marker; identity is length-bounded."""
    assert _drain(_wire(b"data: ok\n\n", "identity")) == b"data: ok\n\n"
