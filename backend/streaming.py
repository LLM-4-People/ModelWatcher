"""SSE parsing, provider parsers, streaming tests, and metrics computation.

Anthropic (/messages, content_block events) and OpenAI-compatible (Bearer auth, choices[0].delta) paths;
tiktoken (o200k_base) counts cross-validate provider usage, and a missing encoding falls back to chunk
counts. ITL metrics divide per-chunk gaps by per-chunk token counts.
"""

import asyncio
import json
import math
import re
import time
import uuid
from array import array
from collections.abc import Sequence
from dataclasses import dataclass, field

import httpx
import tiktoken

import backend.state as st
from backend.security import (
    MAX_ERROR_TRACE_LEN,
    MAX_REQUEST_ID_LEN,
    MAX_SINGLE_LINE_LEN,
    bound_diagnostic_text,
    bound_provider_text,
    clip_utf8_bytes,
    extract_stream_error,
    format_api_error,
    is_internal_error,
    safe_internal_error,
    scrub_pii,
    scrub_urls,
    single_line,
)
from backend.state import TEST_BENCHMARK, TEST_HEALTH, THINK_END, c, get_provider_jitter, log, update_provider_rtt
from backend.stats import (
    compute_consistency_score,
    compute_speed_score,
    compute_stall_metrics,
    empty_stall_metrics,
    percentile,
)


def _load_encoder() -> tiktoken.Encoding | None:
    try:
        return tiktoken.get_encoding("o200k_base")
    except Exception as exc:
        return log.error("tiktoken o200k_base is unavailable (cache: %s): %s. Pre-seed it on offline hosts: TIKTOKEN_CACHE_DIR=%s python -c \"import tiktoken; tiktoken.get_encoding('o200k_base')\"", st.TIKTOKEN_CACHE_DIR or "tiktoken's default cache", single_line(str(exc)), st.TIKTOKEN_CACHE_DIR or "tiktoken's default cache")


_enc = _load_encoder()


def _count_tokens(text: str) -> int:
    return len(_enc.encode_ordinary(text)) if _enc is not None else 0


# ── SSE event iterator ───────────────────────────────────────────────────────

class StreamStalledError(Exception):
    pass


class _SSELineNormalizer:
    """Normalize WHATWG SSE line terminators (CR, LF, and CRLF) to LF.

    A piece boundary can split a CRLF pair, so a trailing CR is withheld until
    the next piece proves whether it began CRLF or was a lone CR. The carried
    byte was already charged to the stream budget when its own piece arrived,
    so it is not counted twice.
    """

    __slots__ = ("_pending_cr",)

    def __init__(self) -> None:
        self._pending_cr = False

    def feed(self, piece: bytes) -> bytes:
        data = b"\r" + piece if self._pending_cr else piece
        self._pending_cr = data.endswith(b"\r")
        if self._pending_cr:
            data = data[:-1]
        if b"\r" not in data:
            return data
        return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

    def flush(self) -> bytes:
        """Release a trailing lone CR as the line terminator it is."""
        if not self._pending_cr:
            return b""
        self._pending_cr = False
        return b"\n"


async def aiter_sse_events(resp, activity_timeout: float = 30, frame_tracker: dict | None = None, deadline: float | None = None, arrival: list[float] | None = None):
    """Iterate over SSE events from an httpx streaming response.

    Yields (event_name, data_str) tuples. If frame_tracker is provided (a
    mutable dict), populates it with frame-level batch tracking data for
    computing frame_batch_pct after the stream completes.

    deadline: optional monotonic time at which the total request should time
    out. When reached, processes any remaining buffer and raises
    asyncio.TimeoutError. Takes priority over per-chunk activity_timeout.

    arrival: optional single-element list. Its element is set to the monotonic
    time of the transport read that completed the event, immediately before the
    event is yielded. Token counting runs after that point, so it is outside the
    timestamp window the caller also uses to measure ITL.

    Decoding is incremental (``state.iter_decoded_pieces``): a compressed wire
    read cannot allocate its whole expansion before the budget is charged, and a
    body below the read size is delivered as it arrives instead of being buffered
    until EOF. Every decoded piece counts against ``testing.max_stream_bytes``
    before it is buffered or parsed. Bytes, not events: an endless
    comment/whitespace line and a decompressed expansion bomb are bounded by the
    same budget, and the per-token state retained downstream scales with the
    bytes that pass here. CR, LF, and CRLF all terminate a line; a CRLF pair
    split across two pieces is still one newline.
    """
    event_name = None
    data_lines = []
    event_cap = c.max_event_bytes
    stream_cap = c.max_stream_bytes
    stream_bytes = 0
    # Bound application granularity: a peer may hand us one multi-megabyte
    # chunk, and extending it before the tail check would peak at the chunk size
    # instead of the event cap. The decoder also caps each decoded piece.
    read_size = max(1, min(event_cap, 64 * 1024))
    normalizer = _SSELineNormalizer()
    read_at = time.monotonic()

    def _stamp() -> None:
        if arrival is not None:
            arrival[0] = read_at

    buf = bytearray()
    if frame_tracker is not None:
        frame_tracker.setdefault("tokens_in_multi_event_chunks", 0)
        frame_tracker["_pending_tokens"] = 0
        frame_tracker["_chunk_event_count"] = 0

    ait = st.iter_decoded_pieces(resp, read_size).__aiter__()
    while True:
        # Respect both activity_timeout and total deadline; deadline wins.
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Total deadline reached - flush remaining buffer before aborting.
                buf.extend(normalizer.flush())
                if buf.strip():
                    remaining_text = buf.decode("utf-8", errors="replace")
                    for ev_name, ev_data in _parse_sse_text(remaining_text, event_name, data_lines):
                        if frame_tracker is not None:
                            frame_tracker["_chunk_event_count"] += 1
                        _stamp()
                        yield (ev_name, ev_data)
                raise TimeoutError()
            effective_timeout = min(activity_timeout, remaining)
        else:
            effective_timeout = activity_timeout

        try:
            chunk = await asyncio.wait_for(ait.__anext__(), timeout=effective_timeout)
        except StopAsyncIteration:
            # Flush remaining buffer on stream end.
            buf.extend(normalizer.flush())
            if buf.strip():
                remaining = buf.decode("utf-8", errors="replace")
                for ev_name, ev_data in _parse_sse_text(remaining, event_name, data_lines):
                    _stamp()
                    yield (ev_name, ev_data)
            break
        except TimeoutError:
            # Per-chunk activity timeout - flush remaining buffer before stalling.
            buf.extend(normalizer.flush())
            if buf.strip():
                remaining_text = buf.decode("utf-8", errors="replace")
                for ev_name, ev_data in _parse_sse_text(remaining_text, event_name, data_lines):
                    if frame_tracker is not None:
                        frame_tracker["_chunk_event_count"] += 1
                    _stamp()
                    yield (ev_name, ev_data)
            # Re-raise as deadline timeout if the deadline was the trigger.
            if deadline is not None and time.monotonic() >= deadline:
                raise
            raise StreamStalledError(
                f"No data received for {activity_timeout}s - stream stalled"
            ) from None

        # Arrival timestamp of this decoded piece, taken before any parsing or
        # tokenization so both stay outside the measured inter-token interval.
        read_at = time.monotonic()

        # Track events per transport chunk. Reset both counters before the
        # pieces of one chunk are processed: a piece boundary is not a chunk
        # boundary, so batching attribution must not change just because a
        # large chunk was sliced for memory.
        if frame_tracker is not None:
            frame_tracker["_chunk_event_count"] = 0
            frame_tracker["_pending_tokens"] = 0

        # Bound application granularity too: a custom response object (or a
        # transport that hands back a whole buffered body) may ignore the
        # decode-piece cap.
        for piece in (chunk[i:i + read_size] for i in range(0, len(chunk), read_size)):
            # Total-volume budget: checked before the piece reaches the buffer,
            # so a flood of legal-sized events (or bytes that form no event at
            # all) is rejected at the cap instead of being retained until the
            # request deadline. `piece` is already sliced to read_size, so this
            # counter cannot be skipped by one huge transport chunk.
            stream_bytes += len(piece)
            if stream_bytes > stream_cap:
                raise ProviderProtocolError(f"SSE stream exceeds {stream_cap} bytes")

            piece = normalizer.feed(piece)

            # An unterminated event already at the cap cannot be followed by
            # this piece. The bound admits the two-byte terminator a legal
            # event of exactly `event_cap` content may still be waiting for:
            # the first `\n` can sit in the tail and the second can arrive in
            # this piece, so `len(buf)` is not the content length. A
            # terminator can also straddle the join (the tail ends with the
            # first `\n`, this piece starts with the second): that event
            # drains before the tail is measured, so its bytes must not count
            # against the pre-copy bound either. The exact cap is applied
            # below, after assembly, and to the unresolved tail. Rejecting
            # before the copy keeps one huge chunk near the cap instead of at
            # the chunk size.
            joins_terminator = buf.endswith(b"\n") and piece.startswith(b"\n")
            if (not joins_terminator and b"\n\n" not in piece
                    and len(buf) + len(piece) > event_cap + 2):
                raise ProviderProtocolError(f"SSE event exceeds {event_cap} bytes")

            buf.extend(piece)

            # Split on \n\n boundaries. One event may not exceed the configured
            # cap: an event is a token batch, and an endless line is a provider
            # fault.
            start = 0
            while (end := buf.find(b"\n\n", start)) != -1:
                if end - start > event_cap:
                    raise ProviderProtocolError(f"SSE event exceeds {event_cap} bytes")
                event_text = bytes(buf[start:end]).decode("utf-8", errors="replace")
                start = end + 2
                for ev_name, ev_data in _parse_sse_text(event_text, None, []):
                    if frame_tracker is not None:
                        frame_tracker["_chunk_event_count"] += 1
                    _stamp()
                    yield (ev_name, ev_data)
            if start:
                del buf[:start]
            # The unterminated tail is one incomplete event. Measure its
            # content exactly as the assembly check does: a trailing newline
            # can be the first half of a split terminator, so it is not
            # content. Reject an over-cap line instead of growing the buffer
            # for the whole testing.timeout window.
            tail_content = len(buf) - (1 if buf.endswith(b"\n") else 0)
            if tail_content > event_cap:
                raise ProviderProtocolError(f"SSE event exceeds {event_cap} bytes")

        # After processing every piece of this transport chunk: if >=2 events
        # were found, tokens recorded during them count as batched.
        if frame_tracker is not None and frame_tracker["_chunk_event_count"] >= 2:
            frame_tracker["tokens_in_multi_event_chunks"] += frame_tracker.get("_pending_tokens", 0)
            frame_tracker["_pending_tokens"] = 0


def _parse_sse_text(text: str, event_name_init=None, data_lines_init=None):
    """Parse complete SSE event text (between \\n\\n boundaries) into events.

    Yields (event_name, data_str) tuples for each complete event found.
    Since text is already split on \\n\\n boundaries, each call processes one
    complete event - we always flush at the end.
    """
    event_name = event_name_init
    data_lines = list(data_lines_init) if data_lines_init else []

    for line in text.split("\n"):
        line = line.rstrip("\r")

        if not line:
            # Internal blank line within the block - flush accumulated event
            if data_lines:
                yield (event_name, "\n".join(data_lines))
            event_name = None
            data_lines = []
            continue

        if line.startswith(":"):
            continue

        if line.startswith("event:"):
            event_name = line[len("event:"):].strip()
            continue

        if line.startswith("data:"):
            data_str = line[len("data:"):].strip()
            if data_str == "[DONE]":
                if data_lines:
                    yield (event_name, "\n".join(data_lines))
                event_name = None
                data_lines = []
                yield ("done", "[DONE]")
                continue
            data_lines.append(data_str)
            continue

        if line.startswith(" ") and data_lines:
            data_lines[-1] += "\n" + line[1:]
            continue

    # Flush any remaining event data (no trailing blank line in this block)
    if data_lines:
        yield (event_name, "\n".join(data_lines))


# ── Think→answer boundary ────────────────────────────────────────────────────

def split_thinking(content: str | None, reasoning: str | None, thinking_ended: bool):
    """Split a streaming delta that may contain the think->answer boundary.

    Some OpenAI-compatible providers (e.g. Qwen) send reasoning and content
    in the same delta field, separated by THINK_END (12 literal newlines - not
    configurable, not a regex). Returns (content, reasoning, thinking_ended)
    with the boundary resolved. Only called for OpenAI providers; Anthropic
    uses explicit content_block_start type transitions.
    """
    if thinking_ended and reasoning is not None and content is None:
        content = reasoning
        reasoning = None

    if reasoning is not None and THINK_END in reasoning:
        before, after = reasoning.split(THINK_END, 1)
        reasoning = before if before else None
        content = after if after else content
        thinking_ended = True

    if content is not None and THINK_END in content and not reasoning:
        before, after = content.split(THINK_END, 1)
        reasoning = before if before else None
        content = after if after else None
        if content is not None and content.strip() == "":
            content = None
        thinking_ended = True

    return content, reasoning, thinking_ended


# ── Provider-specific parsers ────────────────────────────────────────────────

# A provider response whose *shape* is unreadable is a provider failure, not a
# bug in this code. Raising a dedicated type lets ``stream_test`` convert it
# into the normal failure/degraded record path (which owns the retry policy and
# status effect) without broadening ``is_internal_error``, which must keep
# classifying real AttributeError/TypeError code bugs as internal.
class ProviderProtocolError(Exception):
    """A provider response had a shape this system cannot read."""


# A finish/stop reason is one token such as "stop" or "end_turn"; anything
# longer is not a reason, and the stored value is re-served on every poll.
_MAX_FINISH_REASON_LEN = 64


def _coerce_finish_reason(value) -> str | None:
    """Normalize a provider finish/stop reason to one bounded safe line.

    Providers normally send a string, but a gateway can echo a JSON number, a
    list, a dict, or a multi-megabyte string. Only text can be a reason; the
    value is bounded and stripped of line-splitting characters here, so the
    stored result and every log line that prints it share one rule.
    """
    if not isinstance(value, str):
        log.warning("Ignoring non-string finish_reason (%s)", type(value).__name__)
        return None
    return single_line(value, _MAX_FINISH_REASON_LEN) or None


def _require_dict(value, what: str) -> dict:
    """Return ``value`` as a dict or raise a constant-message protocol error."""
    if not isinstance(value, dict):
        raise ProviderProtocolError(f"malformed {what}")
    return value


def _optional_dict(value, what: str) -> dict:
    """Treat null as "absent"; any other non-dict is a protocol error."""
    if value is None:
        return {}
    return _require_dict(value, what)


# The one vocabulary for OpenAI-compatible reasoning text, in precedence order.
# Adapters spell the same field differently (vLLM/DeepSeek ``reasoning_content``,
# Qwen ``thinking_content``, OpenRouter ``reasoning``), and the streaming parser
# (``choices[0].delta``) and the capability probe (``choices[0].message``) read
# the same constructed objects. A field added here therefore reaches both; a
# field read by only one of them is the drift `test_probe_metadata` guards.
REASONING_FIELDS: tuple[str, ...] = ("reasoning_content", "thinking_content", "reasoning")


def first_reasoning_value(source: dict):
    """The first truthy reasoning value in ``REASONING_FIELDS`` order.

    When no field is truthy the last field's value is returned, exactly as the
    ``a or b or c`` chain it replaces did: an empty string stays an empty
    string (not ``None``), and a non-string value is returned so the streaming
    parser can warn about it instead of silently dropping it.
    """
    value = None
    for name in REASONING_FIELDS:
        value = source.get(name)
        if value:
            return value
    return value


def _apply_anthropic_delta(result: dict, delta: dict) -> None:
    """Copy one content_block_delta's payload into a parsed result.

    Text/thinking must be strings: a number or object there cannot be appended
    to the answer stream, so it is a protocol error rather than a silent skip.
    """
    delta_type = delta.get("type", "")
    result["delta_type"] = delta_type
    if delta_type == "text_delta":
        text = delta.get("text")
        if not isinstance(text, (str, type(None))):
            raise ProviderProtocolError("malformed text")
        if text is not None:
            result["content"] = text
    elif delta_type == "thinking_delta":
        thinking = delta.get("thinking")
        if not isinstance(thinking, (str, type(None))):
            raise ProviderProtocolError("malformed thinking")
        if thinking is not None:
            result["reasoning"] = thinking


def parse_anthropic_event(event_name, chunk) -> dict:
    """Parse an Anthropic SSE event into a normalized result dict.

    Handles message_start, content_block_start/delta/stop, message_delta,
    message_stop, error, and ping events. Returns a dict with content,
    reasoning, finish_reason, usage_update, and flags for stream end/errors.
    Raises ``ProviderProtocolError`` for an unreadable shape (``message``,
    ``content_block``, or ``delta`` that is not an object, non-string text, a
    non-object ``usage``), which the caller records as a provider failure.
    """
    result = {
        "content": None,
        "reasoning": None,
        "finish_reason": None,
        "usage_update": None,
        "is_stream_end": False,
        "is_error": False,
        "block_type_start": None,
        "block_index": None,
        "delta_type": None,
    }

    chunk_type = chunk.get("type", "") if isinstance(chunk, dict) else ""

    if event_name == "error" or chunk_type == "error":
        result["is_error"] = True
        return result

    if event_name == "ping" or chunk_type == "ping":
        return result

    if chunk_type == "message_start":
        msg = _optional_dict(chunk.get("message"), "message")
        usage = msg.get("usage")
        if usage:
            _require_dict(usage, "usage")
            result["usage_update"] = ("message_start", usage)
        return result

    if chunk_type == "content_block_start":
        block = _optional_dict(chunk.get("content_block"), "content_block")
        idx = chunk.get("index")
        result["block_type_start"] = block.get("type")
        result["block_index"] = idx
        return result

    if chunk_type == "content_block_delta":
        delta = _optional_dict(chunk.get("delta"), "delta")
        result["block_index"] = chunk.get("index")
        _apply_anthropic_delta(result, delta)
        return result

    if chunk_type == "content_block_stop":
        return result

    if chunk_type == "message_delta":
        delta = _optional_dict(chunk.get("delta"), "delta")
        stop_reason = delta.get("stop_reason")
        if stop_reason:
            result["finish_reason"] = _coerce_finish_reason(stop_reason)
        usage = chunk.get("usage")
        if usage:
            _require_dict(usage, "usage")
            result["usage_update"] = ("message_delta", usage)
        return result

    if chunk_type == "message_stop":
        result["is_stream_end"] = True
        return result

    return result


def parse_openai_chunk(chunk) -> dict:
    """Parse an OpenAI-compatible SSE chunk into a normalized result dict.

    Extracts content, reasoning (from the shared ``REASONING_FIELDS``
    vocabulary), finish_reason, and usage from choices[0].delta.
    Handles both inline usage (with choices) and final usage (without).
    Raises ``ProviderProtocolError`` for an unreadable shape (``choices`` that
    is not a list of objects, a non-object ``delta``/``usage``, or non-string
    ``content``). A non-string reasoning field is optional metadata: it is
    ignored with a warning instead of failing a response that did answer.
    """
    result = {
        "content": None,
        "reasoning": None,
        "finish_reason": None,
        "usage_update": None,
        "is_stream_end": False,
        "is_error": False,
    }

    if not isinstance(chunk, dict):
        return result

    if chunk.get("error"):
        result["is_error"] = True
        return result

    choices = chunk.get("choices")
    if choices:
        if not isinstance(choices, list):
            raise ProviderProtocolError("malformed choices")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ProviderProtocolError("malformed choice")
        delta = _optional_dict(choice.get("delta"), "delta")
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise ProviderProtocolError("malformed content")
            result["content"] = content
        reasoning = first_reasoning_value(delta)
        if reasoning is not None:
            if isinstance(reasoning, str):
                result["reasoning"] = reasoning
            else:
                log.warning("Ignoring non-string reasoning field (%s)", type(reasoning).__name__)
        fr = choice.get("finish_reason")
        if fr:
            result["finish_reason"] = _coerce_finish_reason(fr)

    usage = chunk.get("usage")
    if usage:
        _require_dict(usage, "usage")
        has_choices = bool(choices)
        result["usage_update"] = ("final_usage" if not has_choices else "inline_usage", usage)

    return result


# ── Result dict factory ──────────────────────────────────────────────────────

# SQLite stores signed 64-bit integers and orjson refuses anything outside that
# range ("Integer exceeds 64-bit range"). One bound for every provider-sourced
# numeric that may reach a result row: a value outside it is not a measurement.
_RESULT_INT_MAX = 2**63 - 1

# Counts are integer-valued; every other numeric result field is a duration,
# rate, ratio, or score. ``bool`` is rejected by ``_finite_number`` because
# ``True`` would otherwise become a token count of 1.
_RESULT_COUNT_FIELDS = frozenset({
    "token_count", "completion_tokens", "reasoning_tokens", "chunk_token_max",
    "stall_count", "hiccup_count", "burst_arrivals", "stall_clusters",
})
_RESULT_FLOAT_FIELDS = frozenset({
    "ts_epoch", "ttft_ms", "tps", "tpot_ms", "total_latency_ms", "chunk_token_ratio",
    "chunk_token_cv", "raw_max_itl_ms", "raw_median_itl_ms", "raw_avg_itl_ms",
    "raw_p99_itl_ms", "effective_median_itl_ms", "effective_avg_itl_ms",
    "effective_p99_itl_ms", "effective_itl_tail_ratio", "network_rtt_ms",
    "network_jitter_ms", "burst_arrival_pct", "shrinkage_factor",
    "thinking_duration_ms", "consistency_score", "speed_score",
    "stall_first_pct", "stall_last_pct", "stall_ratio",
})
# Per-field budget for the text result fields, in UTF-8 **bytes** (the same
# unit as the history admission owner: a 512-character budget stored 2,048
# bytes of four-byte text). ``finish_reason`` is one token; ``request_id`` is
# provider-supplied and already validated at extraction, and is re-applied here
# so no other producer can publish a surrogate or newline. ``error_trace`` is
# stored diagnostic text, not a log line, so it is the one field normalized by
# ``bound_diagnostic_text`` (below) instead.
_RESULT_TEXT_LIMITS = {
    "error": MAX_SINGLE_LINE_LEN,
    "finish_reason": _MAX_FINISH_REASON_LEN,
    "degraded_reason": 32,
    "request_id": MAX_REQUEST_ID_LEN,
    "test_type": 16,
}
_RESULT_BOOL_FIELDS = frozenset({
    "available", "success", "degraded", "itl_reliable",
    "effective_itl_tail_ratio_estimated",
})


def _finite_number(value, *, integer: bool = False):
    """One numeric contract for provider-sourced result fields.

    Returns a finite, non-negative int/float within SQLite's integer range, or
    ``None`` when the value cannot be a measurement (bool, string, list, dict,
    NaN, +/-inf, negative, or outside the storage range).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if integer:
        try:
            value = int(value)
        except (OverflowError, ValueError):
            return None
    else:
        try:
            if not math.isfinite(value):
                return None
        except OverflowError:
            # An int too large for a float (JSON accepts arbitrary precision)
            # is not a measurement either.
            return None
    if value < 0 or value > _RESULT_INT_MAX:
        return None
    return value


def normalize_result(record: dict) -> dict:
    """Make one result record storable, serialisable, and safe to log.

    ``reasoning_tokens`` and ``finish_reason`` are provider-controlled (OpenAI
    usage details/top level and ``choices[0].finish_reason``, Anthropic
    ``output_tokens`` and ``delta.stop_reason``). A JSON integer of ``10**30``
    wedged SQLite and every later batch flush; a lone surrogate wedged orjson
    and made ``/api/metrics`` answer 500; a 20 MB string was stored and
    re-served on every poll. Every other numeric here is computed locally, and
    is validated anyway so a future producer cannot publish an unstorable row.

    A bad value is normalized to ``None`` (or coerced to its real type) with a
    logged warning, never by discarding the whole result: one unusable field
    must not blind the model's monitoring. Only values that cannot be expressed
    at all are dropped, and those fields are non-essential metadata.

    This is the factory half of the contract; the writer applies the same rule
    again before publishing a record that did not come through ``make_result``
    (see the deferred db/scheduler contract in the round-8 report).
    """
    for name in _RESULT_COUNT_FIELDS:
        raw = record.get(name)
        if raw is None:
            continue
        value = _finite_number(raw, integer=True)
        if value is None:
            log.warning("normalize_result: dropping unusable %s (%s)", name, type(raw).__name__)
        record[name] = value
    for name in _RESULT_FLOAT_FIELDS:
        raw = record.get(name)
        if raw is None:
            continue
        value = _finite_number(raw)
        if value is None:
            log.warning("normalize_result: dropping unusable %s (%s)", name, type(raw).__name__)
        record[name] = value
    for name, limit in _RESULT_TEXT_LIMITS.items():
        raw = record.get(name)
        if raw is None:
            continue
        if not isinstance(raw, str):
            log.warning("normalize_result: dropping unusable %s (%s)", name, type(raw).__name__)
            record[name] = None
            continue
        value = bound_provider_text(raw, limit)
        if not value:
            log.warning("normalize_result: dropping unusable %s (%s)", name, type(raw).__name__)
            value = None
        record[name] = value
    # A trace is stored diagnostic text, not a log line: it keeps its line
    # breaks so the operator reading SQLite sees the traceback the producer
    # wrote. ``bound_diagnostic_text`` still drops every control/format
    # character and applies the same budget.
    raw_trace = record.get("error_trace")
    if raw_trace is not None:
        value = (bound_diagnostic_text(raw_trace, MAX_ERROR_TRACE_LEN)
                 if isinstance(raw_trace, str) else None)
        if not value:
            log.warning("normalize_result: dropping unusable error_trace (%s)",
                        type(raw_trace).__name__)
        record["error_trace"] = value
    for name in _RESULT_BOOL_FIELDS:
        raw = record.get(name)
        if raw is None or isinstance(raw, bool):
            continue
        log.warning("normalize_result: coercing non-boolean %s (%s)", name, type(raw).__name__)
        record[name] = bool(raw)
    return record


def make_result(**overrides) -> dict:
    """Build a result dict with sensible defaults, overridden by keyword args.

    Single factory for all test result dicts - ensures every field exists
    so downstream code can safely .get() any key without KeyError checks.
    Every record is normalized before it is returned, so no caller can publish
    a value SQLite or orjson rejects.
    """
    base = {
        # Reachability, independent of benchmark success: True only when the
        # provider answered the request. ``success`` says the benchmark
        # completed; a reasoning-only 200 fails the benchmark (success=False)
        # but the endpoint is demonstrably reachable (available=True). Callers
        # that know the HTTP outcome override this; the default is "no answer".
        "available": False,
        "success": False,
        "error": None,
        "error_trace": None,
        "ttft_ms": None,
        "tps": None,
        "tpot_ms": None,
        "total_latency_ms": None,
        "token_count": None,
        "completion_tokens": None,
        "reasoning_tokens": None,
        "chunk_token_ratio": None,
        "chunk_token_cv": None,
        "chunk_token_max": None,
        "finish_reason": None,
        "stall_count": None,
        "hiccup_count": None,
        "raw_max_itl_ms": None,
        "raw_median_itl_ms": None,
        "raw_avg_itl_ms": None,
        "raw_p99_itl_ms": None,
        "effective_median_itl_ms": None,
        "effective_avg_itl_ms": None,
        "effective_p99_itl_ms": None,
        "effective_itl_tail_ratio": None,
        "effective_itl_tail_ratio_estimated": False,
        "network_rtt_ms": None,
        "network_jitter_ms": None,
        "burst_arrivals": None,
        "burst_arrival_pct": None,
        "shrinkage_factor": None,
        "thinking_duration_ms": None,
        "itl_reliable": None,
        "degraded": False,
        "degraded_reason": None,
        "test_type": TEST_BENCHMARK,
        "request_id": None,
        "consistency_score": None,
        "speed_score": None,
        "stall_first_pct": None,
        "stall_last_pct": None,
        "stall_clusters": 0,
        "stall_ratio": None,
    }
    base.update(overrides)
    return normalize_result(base)


# A provider error body is only parsed for a template code and a request id;
# 8 KiB is plenty for both, and anything beyond it is hostile noise (a 64 MB
# body used to be buffered in full before the first 2 KB were used).
_MAX_ERROR_BODY_BYTES = 8192

# Fields kept for health check results (everything else is deleted by
# strip_health_metrics - health checks with max_tokens=10 produce
# unreliable TPS, ITL, stall, and batching metrics).
_HEALTH_KEEP = frozenset({
    "available", "success", "error", "error_trace", "ttft_ms",
    "token_count", "completion_tokens", "total_latency_ms", "network_rtt_ms",
    "degraded", "degraded_reason", "test_type", "finish_reason",
    "network_jitter_ms", "shrinkage_factor",
    "consistency_score", "speed_score", "request_id",
    # Internal retry control consumed by scheduler._should_retry before any
    # record is written. It has no SQLite column and is stripped from every
    # API/WS payload by state.strip_internal(), but the health strip runs first.
    "retryable",
})


def strip_health_metrics(record: dict) -> dict:
    """Delete metrics that aren't meaningful for health checks.

    Uses del (not None assignment) for consistency with strip_internal() -
    deleted keys go into SQLite as NULL and are stripped at the API boundary.
    """
    for key in list(record.keys()):
        if key.startswith("_") or key in _HEALTH_KEEP:
            continue
        del record[key]
    return record


# >20 tok/chunk is implausible unless tiktoken confirms heavy batching (>=3).
_IMPLAUSIBLE_RATIO = 20
_BATCHING_CONFIRM_MIN = 3

# ── Token counting ───────────────────────────────────────────────────────────

def extract_completion_tokens(usage_info: dict | None, is_anthropic: bool, max_tokens: int | None = None) -> int:
    """Extract and validate completion token count from provider usage info.

    Provider-reported completion_tokens are frequently unreliable. Rejects
    non-object usage, a non-numeric/bool/NaN/inf value, a value outside
    SQLite's integer range (an int of ``10**400`` is not a measurement and
    ``math.isfinite`` would raise on it), None, <=0, and values exceeding
    max_tokens * 1.2 (implausible). Returns None for rejected values so callers
    fall back to tiktoken/chunk count - a sloppy usage field degrades the token
    estimate, it does not fail the test.
    """
    if max_tokens is None:
        max_tokens = c.benchmark_target_tokens
    if not isinstance(usage_info, dict):
        return None
    field = "output_tokens" if is_anthropic else "completion_tokens"
    raw = usage_info.get(field)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        log.warning("Ignoring non-numeric %s (%s) - falling back to local token count",
                    field, type(raw).__name__)
        return None
    # ``math.isfinite(10**400)`` raises OverflowError (an int is converted to
    # float first), which escaped the stream as an internal error and recorded
    # no row at all - the opposite of this function's "reject and fall back"
    # contract. ``_finite_number`` rejects an over-range int without converting
    # it to float; the bool/NaN/inf/negative cases keep the same answer.
    count = _finite_number(raw, integer=True)
    if count is None or count <= 0:
        return None
    if max_tokens > 0 and count > max_tokens * 1.2:
        return None
    return count


# ── Network RTT ──────────────────────────────────────────────────────────────

def calc_network_rtt_ms(
    connect_start: float | None,
    connect_end: float | None,
    tls_start: float | None,
    tls_end: float | None,
) -> float | None:
    """Compute network RTT from TCP connect + TLS handshake times.

    Returns TCP+TLS when both available, otherwise whichever is present
    (partial-data fallback). None when neither is available.
    """
    connect_ms = round((connect_end - connect_start) * 1000, 1) if connect_start and connect_end else None
    tls_ms = round((tls_end - tls_start) * 1000, 1) if tls_start and tls_end else None
    if connect_ms is not None and tls_ms is not None:
        return round(connect_ms + tls_ms, 1)
    if connect_ms is not None:
        return connect_ms
    if tls_ms is not None:
        return tls_ms
    return None


# ── Metrics computation: sub-functions ────────────────────────────────────────

@dataclass
class _TokenCounts:
    completion_tokens: int | None
    per_chunk_tokens: Sequence[int]
    tiktoken_total: int
    answer_token_estimate: int
    reasoning_token_estimate: int
    chunk_token_ratio: float | None
    chunk_token_cv: float | None
    chunk_token_max: int | None
    token_count_for_tps: int


def _validate_token_counts(
    model_label: str,
    is_anthropic: bool,
    api_token_limit: int,
    chunk_tokens: Sequence[int],
    answer_token_estimate: int,
    reasoning_token_estimate: int,
    usage_info: dict | None,
    usage_source: str | None,
) -> _TokenCounts:
    completion_tokens = extract_completion_tokens(usage_info, is_anthropic, api_token_limit)
    chunk_count = len(chunk_tokens)

    # Anthropic message_start usage is often incomplete (output_tokens <= 2) when
    # no message_delta follows - fall back to chunk count.
    if is_anthropic and usage_source == "message_start" and completion_tokens is not None and completion_tokens <= 2:
        log.info(
            "%s: only message_start usage available (output_tokens=%d) - likely incomplete, "
            "falling back to chunk_count=%d",
            model_label, completion_tokens, chunk_count,
        )
        completion_tokens = None

    # extract_completion_tokens guarantees >0 for non-None values, so no <=0 check needed here.
    # The per-chunk counts and the answer/reasoning estimates were accumulated
    # by _StreamState.record_token() when each chunk arrived; the raw text is no
    # longer retained, and these values are its exact token accounting.
    per_chunk_tokens = chunk_tokens
    tiktoken_total = sum(chunk_tokens) if chunk_tokens else 0

    avg_tok_per_chunk = tiktoken_total / chunk_count if tiktoken_total > 0 and chunk_count else 0.0

    if completion_tokens is not None and chunk_count > 0:
        ratio = completion_tokens / chunk_count
        if ratio > _IMPLAUSIBLE_RATIO:
            if avg_tok_per_chunk >= _BATCHING_CONFIRM_MIN:
                log.info(
                    "%s: completion_tokens=%d vs chunk_count=%d (ratio=%.1f) - "
                    "heavy batching confirmed by tiktoken (%.1f tok/chunk)",
                    model_label, completion_tokens, chunk_count, ratio, avg_tok_per_chunk,
                )
            else:
                log.warning(
                    "%s: completion_tokens=%d vs chunk_count=%d (ratio=%.1f) - "
                    "implausibly high, tiktoken (%s) does not confirm, falling back to chunk_count",
                    model_label, completion_tokens, chunk_count, ratio,
                    f"{avg_tok_per_chunk:.1f} tok/chunk" if tiktoken_total else "N/A",
                )
                completion_tokens = None

    chunk_token_ratio = round(avg_tok_per_chunk, 2) if avg_tok_per_chunk > 0 else None
    if chunk_token_ratio and chunk_token_ratio > c.batching_log_threshold:
        log.debug(
            "%s: provider batches %.1f tok/chunk (chunks=%d, tiktoken_total=%d) - "
            "ITL metrics adjusted per-chunk",
            model_label, chunk_token_ratio, chunk_count, tiktoken_total,
        )

    chunk_token_cv = None
    chunk_token_max = max(per_chunk_tokens) if per_chunk_tokens else None
    if len(per_chunk_tokens) >= 2 and avg_tok_per_chunk > 0:
        _var = sum((n - avg_tok_per_chunk) ** 2 for n in per_chunk_tokens) / len(per_chunk_tokens)
        chunk_token_cv = round((_var ** 0.5) / avg_tok_per_chunk, 3)

    token_count_for_tps = completion_tokens if completion_tokens else tiktoken_total if tiktoken_total else chunk_count

    return _TokenCounts(
        completion_tokens=completion_tokens,
        per_chunk_tokens=per_chunk_tokens,
        tiktoken_total=tiktoken_total,
        answer_token_estimate=answer_token_estimate,
        reasoning_token_estimate=reasoning_token_estimate,
        chunk_token_ratio=chunk_token_ratio,
        chunk_token_cv=chunk_token_cv,
        chunk_token_max=chunk_token_max,
        token_count_for_tps=token_count_for_tps,
    )


@dataclass
class _ITLStats:
    stall_count: int
    hiccup_count: int
    raw_max_itl_ms: float | None
    raw_median_itl_ms: float | None
    raw_avg_itl_ms: float | None
    raw_p99_itl_ms: float | None
    effective_median_itl_ms: float | None
    effective_avg_itl_ms: float | None
    effective_p99_itl_ms: float | None
    effective_itl_tail_ratio: float | None
    effective_itl_tail_ratio_estimated: bool
    itl_reliable: bool
    burst_arrivals: int
    burst_arrival_pct: float
    shrinkage_factor: float | None
    stall_metrics: dict


def _round_itl_ms(value: float | None) -> float | None:
    """Round an ITL millisecond summary without erasing sub-millisecond signal.

    At or above 1 ms one decimal is enough. Below it, three decimals keep a
    0.005 or 0.02 ms median visible; rounding those to 0.0 destroyed the
    headlined value for very fast providers. This is the single rule for every
    ITL millisecond field returned by ``_compute_itl_statistics``.
    """
    if value is None:
        return None
    return round(value, 1) if abs(value) >= 1.0 else round(value, 3)


def _itl_reliability_shrinkage(raw_shrinkage: float | None,
                               effective_shrinkage: float | None) -> float | None:
    """The shrinkage estimate that gates ``itl_reliable``.

    The flag certifies the raw ITL tile, whose values are never adjusted, so
    the raw estimate is the gate input. The effective estimate is used only
    when the raw one cannot be formed; this branch is not reachable from a
    real stream (effective gaps are raw gaps divided by at least one token,
    so their window is never estimable while the raw window is not), which is
    why the precedence is locked here as a unit.
    """
    return raw_shrinkage if raw_shrinkage is not None else effective_shrinkage


def _compute_itl_statistics(
    model_label: str,
    token_times: Sequence[float],
    tc: _TokenCounts,
    test_type: str,
    network_rtt_ms: float | None,
    network_jitter_ms: float | None,
    chunk_count: int,
) -> _ITLStats:
    _is_health = test_type == TEST_HEALTH

    raw_itls = [(token_times[i] - token_times[i - 1]) * 1000 for i in range(1, len(token_times))]

    # Local n_k division: divide each inter-chunk gap by the token count of the
    # SECOND chunk in the pair (the one arriving at the end of the gap). This
    # gives per-token ITL instead of per-chunk ITL - critical when providers
    # batch multiple tokens per SSE event. Without this, batched providers
    # would show artificially inflated ITL/stall counts.
    effective_itls = raw_itls
    if tc.per_chunk_tokens and raw_itls:
        _local_itls = []
        for k in range(len(raw_itls)):
            n_k = tc.per_chunk_tokens[k + 1]
            _local_itls.append(raw_itls[k] / n_k if n_k > 0 else raw_itls[k])
        effective_itls = _local_itls

    _raw_itls_pos: list[float] = [itl for itl in raw_itls if itl > 0]
    _raw_median = 0.0
    if _raw_itls_pos:
        _sraw = sorted(_raw_itls_pos)
        _rmid = len(_sraw) // 2
        _raw_median = _sraw[_rmid] if len(_sraw) % 2 else (_sraw[_rmid - 1] + _sraw[_rmid]) / 2

    # Artifact floor: gaps this small belong to the event loop coalescing
    # multiple SSE chunks in one tick, or to a proxy/CDN buffering. A fixed
    # 1 ms floor misclassifies genuinely fast providers (e.g. local vLLM at
    # ~0.8 ms/token) as 100% burst arrivals, so scale the floor with the
    # observed median, capped at 1 ms and floored at 0.05 ms. The cap at half
    # the median is essential: a 0.05 ms floor above a 0.02 ms median filters
    # every real sample out (median None, 100% "bursts"). Stall detection
    # below keeps using the unfiltered ITLs.
    if _is_health:
        _artifact_floor_ms = 0.0
    elif _raw_median > 0:
        _artifact_floor_ms = min(
            1.0, max(0.05, _raw_median * 0.05), _raw_median * 0.5
        )
    else:
        _artifact_floor_ms = 0.05

    # A high burst rate strongly suggests proxy/CDN buffering is distorting
    # timing. Health checks have too few ITLs (max_tokens=10) for burst analysis.
    if _is_health or not raw_itls:
        burst_arrivals = 0
        burst_arrival_pct = 0.0
    else:
        _burst_count = sum(1 for itl in raw_itls if itl < _artifact_floor_ms)
        burst_arrivals = _burst_count
        burst_arrival_pct = round(_burst_count / len(raw_itls) * 100, 1)

    effective_stall_threshold = c.stall_visible_ms
    if network_jitter_ms and network_jitter_ms > 0:
        effective_stall_threshold = c.stall_visible_ms + round(network_jitter_ms)
    elif network_rtt_ms and network_rtt_ms > 0:
        effective_stall_threshold = c.stall_visible_ms + round(network_rtt_ms * 0.5)

    stall_count = 0
    raw_max_itl_ms = 0.0
    for itl in raw_itls:
        if itl > effective_stall_threshold:
            stall_count += 1
        if itl > raw_max_itl_ms:
            raw_max_itl_ms = itl

    stall_metrics = compute_stall_metrics(raw_itls, effective_stall_threshold, chunk_count) if not _is_health else empty_stall_metrics()

    # Adaptive hiccup threshold: hiccup_multiplier x raw median (default 3x).
    # Falls back to config stall_hiccup_ms when median is 0 (no ITLs or all zero).
    hiccup_threshold = c.hiccup_multiplier * _raw_median if _raw_median > 0 else c.stall_hiccup_ms
    hiccup_count = sum(1 for itl in _raw_itls_pos if itl > hiccup_threshold)

    raw_stat_itls = [itl for itl in raw_itls if itl > _artifact_floor_ms]
    stat_itls = [itl for itl in effective_itls if itl > _artifact_floor_ms]

    raw_median_itl_ms: float | None = None
    raw_p99_itl_ms = None
    raw_avg_itl_ms = None
    raw_max_itl_ms_out: float | None = None
    effective_itl_tail_ratio: float | None = None
    effective_itl_tail_ratio_estimated = False
    shrinkage_factor: float | None = None
    _raw_shrinkage: float | None = None
    _eff_shrinkage: float | None = None
    _raw_p99: float | None = None
    _eff_p99: float | None = None
    _eff_p99_adjusted: float | None = None
    _eff_median: float | None = None
    _eff_avg: float | None = None
    effective_median_itl_ms: float | None = None
    effective_avg_itl_ms: float | None = None
    effective_p99_itl_ms: float | None = None

    if raw_stat_itls:
        raw_avg_itl_ms = _round_itl_ms(sum(raw_stat_itls) / len(raw_stat_itls))
        sorted_raw = sorted(raw_stat_itls)
        mid = len(sorted_raw) // 2
        raw_median_itl_ms = sorted_raw[mid] if len(sorted_raw) % 2 else (sorted_raw[mid - 1] + sorted_raw[mid]) / 2

        _raw_p99 = _round_itl_ms(percentile(sorted_raw, 99))

        jitter_source = network_jitter_ms
        if jitter_source and jitter_source > 0 and len(raw_stat_itls) >= 10 and raw_median_itl_ms > 0:
            var_observed = sum((x - raw_median_itl_ms) ** 2 for x in raw_stat_itls) / len(raw_stat_itls)
            var_noise = jitter_source ** 2
            var_signal = max(0, var_observed - var_noise)
            _raw_shrinkage = var_signal / (var_signal + var_noise) if (var_signal + var_noise) > 0 else 0.0

        # The raw family is the observation: stall/hiccup detection and the
        # adaptive threshold read the unadjusted gaps, so a shrunk "Max ITL
        # (raw)" could sit below the threshold that produced a stall. The noise
        # correction ships only in effective_* (see shrinkage_factor below).
        raw_p99_itl_ms = _raw_p99
        raw_max_itl_ms_out = _round_itl_ms(raw_max_itl_ms)

    if stat_itls:
        _eff_sorted = sorted(stat_itls)
        _eff_mid = len(_eff_sorted) // 2
        _eff_median = _eff_sorted[_eff_mid] if len(_eff_sorted) % 2 else (_eff_sorted[_eff_mid - 1] + _eff_sorted[_eff_mid]) / 2
        _eff_avg = _round_itl_ms(sum(stat_itls) / len(stat_itls))
        _eff_p99 = _round_itl_ms(percentile(_eff_sorted, 99))

        jitter_source = network_jitter_ms
        if jitter_source and jitter_source > 0 and len(stat_itls) >= 10 and _eff_median > 0:
            var_observed = sum((x - _eff_median) ** 2 for x in stat_itls) / len(stat_itls)
            var_noise = jitter_source ** 2
            var_signal = max(0, var_observed - var_noise)
            _eff_shrinkage = var_signal / (var_signal + var_noise) if (var_signal + var_noise) > 0 else 0.0

        if _eff_shrinkage is not None and _eff_median > 0 and len(stat_itls) >= 10:
            _adjusted_eff = [_eff_median + _eff_shrinkage * (itl - _eff_median) for itl in stat_itls]
            _sorted_adjusted_eff = sorted(_adjusted_eff)
            _eff_p99_adjusted = _round_itl_ms(percentile(_sorted_adjusted_eff, 99))
            if _eff_median >= 1.0:
                effective_itl_tail_ratio = round(_eff_p99_adjusted / _eff_median, 2)
            elif _eff_avg is not None and _eff_avg > 0:
                effective_itl_tail_ratio = round(_eff_p99_adjusted / _eff_avg, 2)
                effective_itl_tail_ratio_estimated = True
            else:
                effective_itl_tail_ratio = None
        else:
            if _eff_median >= 1.0:
                effective_itl_tail_ratio = round(_eff_p99 / _eff_median, 2)
            elif _eff_avg is not None and _eff_avg > 0:
                effective_itl_tail_ratio = round(_eff_p99 / _eff_avg, 2)
                effective_itl_tail_ratio_estimated = True
            else:
                effective_itl_tail_ratio = None

        if effective_itl_tail_ratio is not None:
            effective_itl_tail_ratio = min(effective_itl_tail_ratio, 100.0)

        if _eff_shrinkage is not None and _eff_median > 0 and len(stat_itls) >= 10:
            effective_median_itl_ms = _round_itl_ms(_eff_median)
            effective_avg_itl_ms = _round_itl_ms(_eff_median + _eff_shrinkage * (_eff_avg - _eff_median))
            effective_p99_itl_ms = _eff_p99_adjusted
        else:
            effective_median_itl_ms = _round_itl_ms(_eff_median) if _eff_median else None
            effective_avg_itl_ms = _round_itl_ms(_eff_avg) if _eff_avg else None
            effective_p99_itl_ms = _round_itl_ms(_eff_p99) if _eff_p99 else None

    if raw_max_itl_ms_out is None:
        raw_max_itl_ms_out = _round_itl_ms(raw_max_itl_ms) if raw_itls else None

    # Two estimates, two different purposes - never collapse them.
    # ``shrinkage_factor`` is the published correction the effective_* family
    # actually applies, so it keeps the effective-first/raw-fallback sourcing.
    # ``itl_reliable`` certifies the RAW ITL tile (raw median/P99), which is
    # never adjusted, so its gate reads the raw estimate instead: effective
    # gaps are raw gaps divided by tokens-per-chunk, and a batched provider's
    # effective variance can fall below the network noise even when the raw
    # gaps are trustworthy. The effective estimate is the gate's fallback only
    # when the raw one cannot be formed.
    shrinkage_factor = _eff_shrinkage if _eff_shrinkage is not None else _raw_shrinkage
    itl_reliability_shrinkage = _itl_reliability_shrinkage(_raw_shrinkage, _eff_shrinkage)

    _SHRINKAGE_MIN = 0.01
    _shrinkage_ok = (itl_reliability_shrinkage is None
                     or itl_reliability_shrinkage > _SHRINKAGE_MIN)
    # The gate reads the published value (the one the tile prints): 0.9996 ms
    # rounds to 1.0, so gating on the unrounded median left a published 1.0
    # without its ✓. The rounded value is the single authority for both.
    itl_reliable = bool(raw_median_itl_ms is not None and _round_itl_ms(raw_median_itl_ms) >= 1.0
                        and len(raw_stat_itls) >= 10
                        and burst_arrival_pct < 30 and _shrinkage_ok)

    return _ITLStats(
        stall_count=stall_count,
        hiccup_count=hiccup_count,
        raw_max_itl_ms=raw_max_itl_ms_out,
        raw_median_itl_ms=_round_itl_ms(raw_median_itl_ms),
        raw_avg_itl_ms=raw_avg_itl_ms,
        raw_p99_itl_ms=raw_p99_itl_ms,
        effective_median_itl_ms=effective_median_itl_ms,
        effective_avg_itl_ms=effective_avg_itl_ms,
        effective_p99_itl_ms=effective_p99_itl_ms,
        effective_itl_tail_ratio=effective_itl_tail_ratio,
        effective_itl_tail_ratio_estimated=effective_itl_tail_ratio_estimated,
        itl_reliable=itl_reliable,
        burst_arrivals=burst_arrivals,
        burst_arrival_pct=burst_arrival_pct,
        shrinkage_factor=shrinkage_factor,
        stall_metrics=stall_metrics,
    )


def _infer_reasoning_tokens(
    model_label: str,
    is_anthropic: bool,
    usage_info: dict | None,
    answer_token_estimate: int,
    reasoning_token_estimate: int,
    reasoning_token_count_observed: int,
) -> int | None:
    """Resolve the published reasoning-token count, provider usage first.

    The two provider spellings are consulted in precedence order (the usage
    details count, then the top-level count), each normalized before use. A
    ``0`` is treated as absent when the stream delivered reasoning deltas: some
    OpenAI-compatible gateways materialize the details object with a ``0``
    default, so a positive sibling spelling from the same response is a better
    measurement than a text estimate. When every candidate is absent, unusable,
    or discarded, the local estimate decides (``None`` when that estimate is
    also 0, so ``_reasoning_count_text`` names the deltas as chunks instead of
    printing "0 reasoning tokens"). A genuine ``0`` (no reasoning deltas) is a
    real measurement and wins at its precedence position.
    """
    reasoning_tokens: int | None = None
    zero_discarded = False
    if isinstance(usage_info, dict) and not is_anthropic:
        details = usage_info.get("completion_tokens_details") or {}
        candidates = (
            details.get("reasoning_tokens") if isinstance(details, dict) else None,
            usage_info.get("reasoning_tokens"),
        )
        for candidate in candidates:
            if candidate is None:
                continue
            # Property of the provider payload, not of this system: a bool,
            # string, list, NaN, or a JSON integer beyond int64 is not a token
            # count. An unusable spelling is skipped, never shadowing a sibling.
            normalized = _finite_number(candidate, integer=True)
            if normalized is None:
                log.warning(
                    "%s: ignoring unusable reasoning_tokens (%s)",
                    model_label, type(candidate).__name__,
                )
                continue
            if normalized == 0 and reasoning_token_count_observed > 0:
                # The one provider value that can contradict the stream: a zero
                # beside reasoning deltas is a reporting gap, not a count. Treat
                # it as absent and keep consulting the sibling spelling.
                zero_discarded = True
                continue
            reasoning_tokens = normalized
            break

    if zero_discarded:
        # At most one override line per result, and the delta wording stays
        # with _reasoning_count_text(), the one renderer of a delta count.
        log.info(
            "%s: ignoring provider reasoning_tokens=0 - %s arrived",
            model_label, _reasoning_count_text(None, reasoning_token_count_observed),
        )

    if is_anthropic and reasoning_tokens is None and isinstance(usage_info, dict) and answer_token_estimate > 0:
        output_tokens_total = _finite_number(usage_info.get("output_tokens"), integer=True)
        if output_tokens_total and output_tokens_total > answer_token_estimate:
            inferred = output_tokens_total - answer_token_estimate
            if inferred > 0:
                reasoning_tokens = inferred
                log.info(
                    "%s: inferred %d reasoning tokens from Anthropic usage (output_tokens=%d - answer_tokens=%d)",
                    model_label, inferred, output_tokens_total, answer_token_estimate,
                )
    if reasoning_tokens is None and reasoning_token_estimate > 0:
        reasoning_tokens = reasoning_token_estimate

    return reasoning_tokens


def _reasoning_count_text(
    reasoning_tokens: int | None,
    reasoning_token_count_observed: int,
) -> str:
    """The one rendering of how much reasoning arrived before no answer.

    ``reasoning_token_count_observed`` counts reasoning *deltas*, not tokens, so
    it may only be printed with the word "chunk(s)". The computed token count is
    the only number that may be called "token(s)".
    """
    if reasoning_tokens is not None:
        noun = "token" if reasoning_tokens == 1 else "tokens"
        return f"{reasoning_tokens} reasoning {noun}"
    noun = "chunk" if reasoning_token_count_observed == 1 else "chunks"
    return f"{reasoning_token_count_observed} reasoning {noun}"


def _check_no_answer(
    model_label: str,
    answer_token_count: int,
    reasoning_token_count_observed: int,
    reasoning_tokens: int | None,
    finish_reason: str | None,
    error: str | None,
    test_type: str,
    ttft_ms: float,
    network_rtt_ms: float | None,
    network_jitter_ms: float | None,
    thinking_duration_ms: float | None,
) -> dict | None:
    if answer_token_count == 0 and reasoning_token_count_observed > 0:
        progress = _reasoning_count_text(reasoning_tokens, reasoning_token_count_observed)
        if finish_reason in ("length", "max_tokens"):
            log.info(
                "%s: hit token ceiling while thinking (%s, 0 answer) - recording as success",
                model_label, progress,
            )
        elif test_type == TEST_HEALTH:
            log.info(
                "%s: health check - reasoning-only response (%s, 0 answer, finish_reason=%s) - model is alive",
                model_label, progress,
                single_line(finish_reason, _MAX_FINISH_REASON_LEN) if isinstance(finish_reason, str) else finish_reason,
            )
        else:
            cause = "stream error during thinking" if error else "stopped without answering"
            log.warning(
                "%s: 0 answer tokens after %s - %s",
                model_label, progress, cause,
            )
            return make_result(
                available=True,
                error=f"No answer produced ({cause}; {progress}, 0 answer)",
                reasoning_tokens=reasoning_tokens,
                network_rtt_ms=network_rtt_ms,
                network_jitter_ms=network_jitter_ms,
                finish_reason=finish_reason,
                thinking_duration_ms=thinking_duration_ms,
                ttft_ms=ttft_ms,
            )
    return None


# ── Metrics computation ──────────────────────────────────────────────────────

def compute_stream_metrics(
    model_label: str,
    is_anthropic: bool,
    api_token_limit: int,
    start: float,
    end: float,
    first_token_time: float | None,
    last_token_time: float | None,
    token_times: Sequence[float],
    chunk_tokens: Sequence[int],
    answer_token_estimate: int,
    reasoning_token_estimate: int,
    answer_token_count: int,
    reasoning_token_count_observed: int,
    usage_info: dict | None,
    usage_source: str | None,
    finish_reason: str | None,
    error: str | None,
    error_trace: str | None,
    status_code: int | None,
    stream_error_after_tokens: bool,
    thinking_start_time: float | None,
    thinking_end_time: float | None,
    network_rtt_ms: float | None,
    raw_chunks_log: list[str],
    test_type: str = TEST_BENCHMARK,
    network_jitter_ms: float | None = None,
) -> dict:
    """Compute all benchmark metrics from streaming state.

    Returns a result dict via make_result(). TTFT is adjusted by subtracting
    network_rtt_ms (TCP+TLS) for cross-provider comparison. TPS uses
    token_count_for_tps (provider-reported, tiktoken, or chunk count fallback).
    No-answer detection: reasoning-only responses are success for health checks
    and length/max_tokens finish_reason, failure otherwise.
    """
    total_ms = (end - start) * 1000
    chunk_count = len(chunk_tokens)
    _is_health = test_type == TEST_HEALTH
    # The endpoint answered iff it returned a 200 and delivered at least one
    # stream chunk. A 4xx/5xx, a connect failure, a timeout, or a stall before
    # the first chunk is unreachable for uptime/status purposes. Reasoning-only
    # responses do deliver chunks, so _check_no_answer can fail the benchmark
    # without publishing the endpoint as down.
    available = status_code == 200 and first_token_time is not None

    thinking_duration_ms = None
    if thinking_start_time is not None and thinking_end_time is not None:
        thinking_duration_ms = round((thinking_end_time - thinking_start_time) * 1000, 1)

    if (error and not stream_error_after_tokens) or first_token_time is None or last_token_time is None:
        log_func = log.warning if first_token_time is None else log.info
        if first_token_time is None:
            log_func(
                "No tokens received from %s - status=%s, finish_reason=%s, chunks_parsed=%d, "
                "total=%.1fms, last_raw_chunks=%s",
                model_label, status_code,
                single_line(finish_reason, _MAX_FINISH_REASON_LEN) if isinstance(finish_reason, str) else finish_reason,
                chunk_count,
                total_ms,
                scrub_urls(scrub_pii(str(raw_chunks_log[-5:])), 512) if raw_chunks_log else "(none)",
            )
        else:
            log_func(
                "Incomplete timing data from %s - first_token=%s, last_token=%s, chunks=%d, error=%s",
                model_label, first_token_time, last_token_time, chunk_count,
                single_line(error) if isinstance(error, str) else error,
            )
        return make_result(
            available=available,
            error=error or "No tokens received",
            error_trace=error_trace,
            network_rtt_ms=network_rtt_ms,
            network_jitter_ms=network_jitter_ms,
            finish_reason=finish_reason,
        )

    raw_ttft_ms = (first_token_time - start) * 1000
    gen_time_s = (last_token_time - first_token_time)

    # Near-zero gen_time with multiple chunks is a timestamping anomaly - treat
    # as zero to prevent absurdly high TPS.
    if gen_time_s < 0.001 and chunk_count > 1:
        log.info(
            "%s: gen_time_s=%.6fs with %d chunks - possible timestamping anomaly, treating as zero",
            model_label, gen_time_s, chunk_count,
        )
        gen_time_s = 0.0

    tc = _validate_token_counts(
        model_label, is_anthropic, api_token_limit, chunk_tokens,
        answer_token_estimate, reasoning_token_estimate, usage_info, usage_source,
    )

    if network_rtt_ms and network_rtt_ms > 0:
        ttft_ms = round(max(0, raw_ttft_ms - network_rtt_ms), 1)
    else:
        ttft_ms = round(raw_ttft_ms, 1)

    tps = None
    if gen_time_s > 0:
        tps = round(tc.token_count_for_tps / gen_time_s, 1)
    elif tc.token_count_for_tps and total_ms > 0:
        if network_rtt_ms and network_rtt_ms > 0:
            adjusted_total_ms = max(0, total_ms - network_rtt_ms)
            tps = round(tc.token_count_for_tps / (adjusted_total_ms / 1000), 2) if adjusted_total_ms > 0 else None
        else:
            tps = round(tc.token_count_for_tps / (total_ms / 1000), 2)
        log.info(
            "%s: batch response (%d chunks, %d tokens in %.1fms) - TPS from total latency",
            model_label, chunk_count, tc.completion_tokens or tc.tiktoken_total or chunk_count, total_ms,
        )

    tpot_ms = None
    if gen_time_s > 0 and tc.token_count_for_tps > 1:
        tpot_ms = round(gen_time_s / (tc.token_count_for_tps - 1) * 1000, 2)

    # Wall-clock request duration. Previously this summed an RTT-adjusted TTFT
    # with an unadjusted generation time, producing a number that matched
    # neither the wall clock nor a fully network-free latency.
    total_latency_ms = round(total_ms, 1)

    itl = _compute_itl_statistics(
        model_label, token_times, tc, test_type,
        network_rtt_ms, network_jitter_ms, chunk_count,
    )

    reasoning_tokens = _infer_reasoning_tokens(
        model_label, is_anthropic, usage_info,
        tc.answer_token_estimate, tc.reasoning_token_estimate, reasoning_token_count_observed,
    )

    no_answer = _check_no_answer(
        model_label, answer_token_count, reasoning_token_count_observed,
        reasoning_tokens, finish_reason, error, test_type, ttft_ms,
        network_rtt_ms, network_jitter_ms, thinking_duration_ms,
    )
    if no_answer is not None:
        return no_answer

    _result_partial = {
        "available": available,
        "success": True,
        "error": error if stream_error_after_tokens else None,
        "error_trace": error_trace if stream_error_after_tokens else None,
        "ttft_ms": ttft_ms,
        "tps": tps,
        "tpot_ms": tpot_ms,
        "total_latency_ms": total_latency_ms,
        "token_count": chunk_count,
        "completion_tokens": tc.completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "finish_reason": finish_reason,
        "chunk_token_ratio": tc.chunk_token_ratio,
        "chunk_token_cv": tc.chunk_token_cv,
        "chunk_token_max": tc.chunk_token_max,
        "stall_count": itl.stall_count,
        "hiccup_count": itl.hiccup_count,
        "raw_max_itl_ms": itl.raw_max_itl_ms,
        "raw_median_itl_ms": itl.raw_median_itl_ms,
        "raw_avg_itl_ms": itl.raw_avg_itl_ms,
        "raw_p99_itl_ms": itl.raw_p99_itl_ms,
        "effective_median_itl_ms": itl.effective_median_itl_ms,
        "effective_avg_itl_ms": itl.effective_avg_itl_ms,
        "effective_p99_itl_ms": itl.effective_p99_itl_ms,
        "effective_itl_tail_ratio": itl.effective_itl_tail_ratio,
        "effective_itl_tail_ratio_estimated": itl.effective_itl_tail_ratio_estimated,
        "itl_reliable": itl.itl_reliable,
        "network_rtt_ms": network_rtt_ms,
        "network_jitter_ms": network_jitter_ms,
        "burst_arrivals": itl.burst_arrivals,
        "burst_arrival_pct": itl.burst_arrival_pct,
        "shrinkage_factor": itl.shrinkage_factor,
        "thinking_duration_ms": thinking_duration_ms,
        "degraded": stream_error_after_tokens,
        "degraded_reason": "stream_error" if stream_error_after_tokens else None,
        "stall_first_pct": itl.stall_metrics["stall_first_pct"],
        "stall_last_pct": itl.stall_metrics["stall_last_pct"],
        "stall_clusters": itl.stall_metrics["stall_clusters"],
        "stall_ratio": itl.stall_metrics["stall_ratio"],
    }
    if not _is_health:
        _result_partial["consistency_score"] = compute_consistency_score(_result_partial)
        _result_partial["speed_score"] = compute_speed_score(_result_partial)

    return make_result(**_result_partial)


# ── Request ID extraction ────────────────────────────────────────────────────

# Fallback for raw (possibly truncated) HTTP error bodies that are not valid
# JSON. The structured walk below is preferred because it returns the real
# string instead of JSON-escaped text.
# A request id is retained in every recent-history record, so its budget is
# UTF-8 bytes. The regex can only bound characters; the accepted value is
# clipped to the byte budget by the shared helper.
_REQUEST_ID_MAX_BYTES = MAX_REQUEST_ID_LEN
_REQUEST_ID_RE = re.compile(
    rf'"(?:id|request_id|req_id|request-id)"\s*:\s*"([^"]{{1,{_REQUEST_ID_MAX_BYTES}}})"',
    re.IGNORECASE,
)

_REQUEST_ID_KEYS = ("request_id", "req_id", "request-id")


def _clean_request_id(candidate) -> str | None:
    """Validate a provider request id before it can reach SQLite or orjson.

    ``json.loads`` accepts lone surrogates (``"req\\ud800id"``); sqlite3 then
    raises ``UnicodeEncodeError`` on insert and orjson raises ``TypeError``.
    A failed batch write is re-queued, so one bad id stopped every model from
    persisting until restart.

    A candidate must be a string, non-empty after surrounding whitespace is
    stripped (interior newlines are kept), and UTF-8 encodable. Accepted values
    are clipped to ``_REQUEST_ID_MAX_BYTES`` UTF-8 bytes without splitting a
    code point. Non-strings and unusable values return ``None``.
    """
    if not isinstance(candidate, str):
        return None
    candidate = candidate.strip()
    if not candidate:
        return None
    try:
        candidate.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return clip_utf8_bytes(candidate, _REQUEST_ID_MAX_BYTES)


# A request id is best-effort metadata, so its walk stops at a small depth even
# though the document itself is provider-controlled. Without the bound a ~3 KB
# body of nested arrays raised RecursionError, which classified the whole
# failure as an internal bug and dropped its row.
_REQUEST_ID_MAX_DEPTH = 32


def _scan_request_id(value, depth: int = 0) -> tuple[str | None, bool, bool]:
    """Walk parsed JSON for a usable request id.

    Returns ``(id, saw_key, truncated)``. ``saw_key`` is set only by a present,
    non-empty string request-id value that failed validation (a lone surrogate):
    that is the one shape the raw-body fallback would resurrect as escaped text.
    ``None``, numeric, and empty-string values leave the fallback available, so
    a sibling ``"id"`` can still supply the completion id.

    ``truncated`` is a distinct outcome from "no id key": the walk stopped at
    ``_REQUEST_ID_MAX_DEPTH`` before visiting the whole document. An id below
    that bound is simply unknown, and the raw-body fallback cannot prove it is
    safe, so ``_extract_request_id`` must return ``None`` instead of regexing
    the body (which would return an escaped lone surrogate verbatim).

    Bare ``id`` is deliberately ignored here: in SSE chunks it is the OpenAI
    completion id, not a request id.
    """
    if depth >= _REQUEST_ID_MAX_DEPTH:
        # A scalar at the bound loses nothing; a container was not inspected.
        return None, False, isinstance(value, (dict, list))
    if isinstance(value, dict):
        saw_key = False
        truncated = False
        for key in _REQUEST_ID_KEYS:
            if key in value:
                raw = value[key]
                found = _clean_request_id(raw)
                if found:
                    return found, True, False
                if isinstance(raw, str) and raw.strip():
                    saw_key = True
        for nested in value.values():
            if not isinstance(nested, (dict, list)):
                continue
            found, nested_saw, nested_truncated = _scan_request_id(nested, depth + 1)
            if found:
                return found, True, False
            saw_key = saw_key or nested_saw
            truncated = truncated or nested_truncated
        return None, saw_key, truncated
    if isinstance(value, list):
        saw_key = False
        truncated = False
        for nested in value:
            if not isinstance(nested, (dict, list)):
                continue
            found, nested_saw, nested_truncated = _scan_request_id(nested, depth + 1)
            if found:
                return found, True, False
            saw_key = saw_key or nested_saw
            truncated = truncated or nested_truncated
        return None, saw_key, truncated
    return None, False, False


def _find_request_id(value) -> str | None:
    """Return the first usable request id in a parsed JSON structure."""
    return _scan_request_id(value)[0]


def _extract_request_id(body: str) -> str | None:
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError, RecursionError):
        parsed = None
    if parsed is not None:
        found, saw_key, truncated = _scan_request_id(parsed)
        if found:
            return found
        if saw_key or truncated:
            # Either the structured id exists but is unusable (surrogate,
            # empty, ...), or the depth bound stopped the walk before it could
            # prove there is none. Do not let the raw-text fallback return its
            # escaped form in either case.
            return None
    m = _REQUEST_ID_RE.search(body[:2000])
    return _clean_request_id(m.group(1)) if m else None


def _extract_request_id_from_chunk(chunk: dict) -> str | None:
    """Extract the real request-id string from a parsed SSE chunk.

    Reads the parsed structure (including a nested ``error`` object) instead of
    regexing ``json.dumps(chunk)``: the serialized form escapes non-ASCII and
    quotes (``réq-1`` -> ``r\\u00e9q-1``, ``a"b`` -> ``a\\"b``) and returned the
    escaped text as the id. Returns ``str | None``, never a Match object.
    """
    if not isinstance(chunk, dict) or not chunk:
        return None
    return _find_request_id(chunk)


# ── Streaming test execution ─────────────────────────────────────────────────

@dataclass
class _StreamState:
    """Mutable streaming state accumulated across SSE events for one test run.

    Per-chunk token counts are computed when a chunk arrives and only the counts
    are retained: the raw answer/reasoning text was previously kept in three
    lists and re-tokenized at the end, so per-request memory scaled with the
    provider's output instead of with the configured stream budget.
    ``chunk_tokens`` stays aligned with ``token_times``; both use compact
    ``array`` storage because the smallest legal SSE delta (47 B) still spends
    a slot at the shipped 8 MiB budget (~178k chunks): a list cost 40.2 B per
    chunk and 7.2 MB per stream, the arrays cost ~12.6 B and ~2.2 MB with
    identical arithmetic. ``answer_token_estimate``/``reasoning_token_estimate``
    are the same sums the end-of-stream pass used to compute from the text.
    """
    first_token_time: float | None = None
    last_token_time: float | None = None
    # 'I' holds any per-chunk count a max_event_bytes-sized delta can produce
    # (a 1 MiB event cannot encode 2**32 BPE tokens). 'H' would be 2 B smaller
    # but overflows above 65,535.
    chunk_tokens: array = field(default_factory=lambda: array("I"))
    token_times: array = field(default_factory=lambda: array("d"))
    answer_token_estimate: int = 0
    reasoning_token_estimate: int = 0
    answer_token_count: int = 0
    reasoning_token_count_observed: int = 0
    thinking_start_time: float | None = None
    thinking_end_time: float | None = None
    _anthropic_current_thinking: bool = False
    _frame_tracker: dict | None = None

    def record_token(self, text: str, is_reasoning: bool, at: float | None = None):
        """Record one delta. ``at`` is its transport arrival time.

        Callers that have it (the SSE reader does) pass the time the event
        arrived; tokenizing this text must not move the timestamp that the next
        inter-token interval is measured against.
        """
        now = time.monotonic() if at is None else at
        if self.first_token_time is None:
            self.first_token_time = now
        self.last_token_time = now
        counted = _count_tokens(text)
        self.chunk_tokens.append(counted)
        self.token_times.append(now)
        if self._frame_tracker is not None:
            self._frame_tracker["_pending_tokens"] += 1
        if is_reasoning:
            self.reasoning_token_estimate += counted
            self.reasoning_token_count_observed += 1
            if self.thinking_start_time is None:
                self.thinking_start_time = now
        else:
            self.answer_token_estimate += counted
            self.answer_token_count += 1
            if self._anthropic_current_thinking:
                self._anthropic_current_thinking = False
                if self.thinking_end_time is None:
                    self.thinking_end_time = now
            if self.thinking_start_time is not None and self.thinking_end_time is None:
                self.thinking_end_time = now


def _endpoint_url(base_url: str, endpoint: str) -> str:
    """Join an API base with its endpoint path through the one URL owner."""
    return st.join_endpoint(base_url, endpoint)


def _build_stream_request(
    provider: dict, prompt: str, test_type: str
) -> tuple[str, dict, dict, int, bool, int]:
    """Build URL, request body, and headers for a streaming test.

    Returns (url, body, headers, api_token_limit, is_anthropic, request_timeout).
    Anthropic uses x-api-key + /messages; OpenAI uses Bearer + /chat/completions.
    Health checks use health_max_tokens and skip thinking params and logprobs.
    """
    base_url = provider["api_url"]
    # Defense-in-depth: bare hostnames are invalid but some providers ship
    # them - normalizing to https:// prevents httpx crashes.
    if base_url and "://" not in base_url:
        base_url = f"https://{base_url}"
    api_key = provider.get("api_key", "")
    model_id = provider.get("model_id", "?")
    is_health = test_type == TEST_HEALTH
    is_anthropic = "anthropic" in base_url.lower()

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    for k, v in provider.get("headers", {}).items():
        headers[k] = v

    # Per-request timeout: health checks get the same timeout as benchmarks.
    request_timeout = c.test_timeout

    # Per-provider/per-model request options (deep-merged: model overrides provider).
    req_opts = {**provider.get("request_options", {})}
    model_opts = provider.get("_model_request_options")
    if model_opts:
        req_opts.update(model_opts)
    token_param = req_opts.get("token_param", "both")

    # Optional per-model/per-provider max_tokens override. Applied to BOTH
    # health and benchmark requests - reasoning models need a larger output
    # budget than the default health_max_tokens (10) to emit an answer, and
    # NanoGPT-style gateways refuse to run them with tiny ceilings
    # (empty_response). A positive override wins over the per-test-type default.
    req_max_tokens = req_opts.get("max_tokens")
    if is_health:
        max_tokens = req_max_tokens if req_max_tokens else c.health_max_tokens
        api_token_limit = max_tokens
    elif is_anthropic and c.anthropic_thinking_budget:
        max_tokens = req_max_tokens if req_max_tokens else c.benchmark_target_tokens
        # budget_tokens must be < max_tokens, hence min(target-1, budget)
        api_token_limit = max_tokens + min(max_tokens - 1, c.anthropic_thinking_budget)
    else:
        max_tokens = req_max_tokens if req_max_tokens else c.benchmark_target_tokens
        api_token_limit = max_tokens

    if is_anthropic:
        headers["x-api-key"] = api_key
        headers.pop("Authorization", None)
        url = _endpoint_url(base_url, "/messages")
        body = {
            "model": model_id,
            "max_tokens": max_tokens,
            "stream": True,
            "messages": [{"role": "user", "content": prompt}],
        }
        if not is_health and c.anthropic_thinking_budget:
            body["thinking"] = {
                "type": "enabled",
                "budget_tokens": min(max_tokens - 1, c.anthropic_thinking_budget),
            }
    else:
        url = _endpoint_url(base_url, "/chat/completions")
        body = {
            "model": model_id,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
        }
        if token_param != "legacy":
            body["max_completion_tokens"] = max_tokens
        if token_param != "completion":
            body["max_tokens"] = max_tokens
        if req_opts.get("stream_options", True):
            body["stream_options"] = {"include_usage": True}
        if not is_health and req_opts.get("logprobs", True):
            body["logprobs"] = True

    return url, body, headers, api_token_limit, is_anthropic, request_timeout


async def stream_test(provider: dict, prompt: str, test_type: str = TEST_BENCHMARK):
    """Execute a streaming completion test against a provider and return raw metrics.

    test_type "benchmark" runs a full streaming test with all metrics;
    "health" runs a lightweight check (health_max_tokens, no thinking params,
    no logprobs) that only verifies reachability and measures TTFT. Uses a
    fresh TCP+TLS connection per request (http2=False, max_keepalive=0) so
    httpx trace events always fire for RTT measurement. Returns a result dict
    via make_result(); frame_batch_pct is added when frame tracking is active.
    """
    from backend.state import get_http_client

    provider_name = provider.get("name", "?")
    model_id = provider.get("model_id", "?")
    model_label = f"{provider_name}::{model_id}"
    is_health = test_type == TEST_HEALTH

    url, body, headers, api_token_limit, is_anthropic, request_timeout = _build_stream_request(provider, prompt, test_type)

    connect_start = None
    connect_end = None
    tls_start = None
    tls_end = None

    async def trace_handler(event_type, event_info):
        nonlocal connect_start, connect_end, tls_start, tls_end
        now = time.monotonic()
        if event_type == "connection.connect_tcp.started":
            connect_start = now
        elif event_type == "connection.connect_tcp.complete":
            connect_end = now
        elif event_type == "connection.start_tls.started":
            tls_start = now
        elif event_type == "connection.start_tls.complete":
            tls_end = now

    ss = _StreamState(_frame_tracker={} if not is_health else None)

    usage_info = None
    usage_source = None
    finish_reason = None
    error = None
    error_trace = None
    status_code = None
    _raw_chunks_log: list[str] = []
    _stream_error_after_tokens = False
    _thinking_ended = False
    # A deterministic protocol/budget breach: retrying re-downloads the same
    # bytes (and, before the bounded decoder, the same peak allocation) on every
    # attempt. Consumed by scheduler._should_retry and stripped at the wire.
    _terminal_error = False
    # Single-element out-parameter: aiter_sse_events writes each event's
    # transport arrival time here before yielding it.
    _arrival = [0.0]
    # Per-request UUID sent as X-Request-ID so gateways/proxies can echo it
    # back. Used as fallback when the provider doesn't return its own.
    _our_request_id = str(uuid.uuid4())
    headers["X-Request-ID"] = _our_request_id
    _request_id = None  # provider's request ID, if returned in headers/body

    start = time.monotonic()

    try:
        req_ext = {"trace": trace_handler}
        client = get_http_client()
        stream_deadline = time.monotonic() + request_timeout
        # httpx read/write timeouts are large safety nets so they never fire
        # before our own deadline/activity_timeout logic - we manage timeouts ourselves.
        httpx_safety = max(request_timeout * 2, c.stream_activity_timeout * 3)
        async with client.stream("POST", url, json=body, headers=headers,
                                 extensions=req_ext,
                                 timeout=httpx.Timeout(connect=float(c.http_connect_timeout),
                                                       read=httpx_safety,
                                                       write=httpx_safety,
                                                       pool=30)) as resp:
                status_code = resp.status_code
                _request_id = _clean_request_id(
                    resp.headers.get("x-request-id")
                    or resp.headers.get("request-id")
                    or resp.headers.get("x-stainless-request-id")
                )
                if status_code != 200:
                    body_text = (await st.read_capped_body(resp, _MAX_ERROR_BODY_BYTES, truncate=True)).decode("utf-8", errors="replace")
                    error, error_trace = format_api_error(status_code, body_text)
                    if not _request_id:
                        _request_id = _extract_request_id(body_text)
                    network_rtt = calc_network_rtt_ms(connect_start, connect_end, tls_start, tls_end)
                    update_provider_rtt(provider_name, network_rtt)
                    jitter = get_provider_jitter(provider_name)
                    return make_result(
                        available=False,
                        error=error,
                        error_trace=error_trace,
                        network_rtt_ms=network_rtt,
                        network_jitter_ms=jitter,
                        test_type=test_type,
                        request_id=_request_id or _our_request_id,
                    )

                async for event_name, data_str in aiter_sse_events(resp, activity_timeout=c.stream_activity_timeout, frame_tracker=ss._frame_tracker, deadline=stream_deadline, arrival=_arrival):
                    event_at = _arrival[0]
                    if event_name == "done":
                        break

                    try:
                        chunk = json.loads(data_str)
                    except (json.JSONDecodeError, RecursionError):
                        log.warning("Bad SSE chunk skipped from %s (len=%d)", model_label, len(data_str))
                        continue

                    if not isinstance(chunk, dict):
                        continue

                    _raw_chunks_log.append(data_str[:120])
                    if len(_raw_chunks_log) > 20:
                        _raw_chunks_log = _raw_chunks_log[-20:]

                    try:
                        parsed = (parse_anthropic_event(event_name, chunk)
                                  if is_anthropic else parse_openai_chunk(chunk))
                    except ProviderProtocolError as exc:
                        # A structurally unreadable response is the provider's
                        # failure. Constant message: nothing from the payload
                        # may reach the stored error or the log line. Retrying
                        # cannot change a deterministic shape error.
                        log.warning("%s: malformed provider response (%s)", model_label, exc)
                        error = "Malformed provider response"
                        _terminal_error = True
                        break

                    if parsed["is_error"]:
                        error, error_trace = extract_stream_error(chunk, is_anthropic=is_anthropic)
                        if not _request_id:
                            _request_id = _extract_request_id_from_chunk(chunk)
                        break

                    if is_anthropic and parsed.get("block_type_start") == "thinking":
                        ss._anthropic_current_thinking = True
                        if ss.thinking_start_time is None:
                            ss.thinking_start_time = time.monotonic()

                    content = parsed.get("content")
                    reasoning = parsed.get("reasoning")

                    if not is_anthropic:
                        content, reasoning, _thinking_ended = split_thinking(
                            content, reasoning, _thinking_ended,
                        )

                    if reasoning is not None and reasoning != "":
                        ss.record_token(reasoning, True, event_at)
                    if content is not None and content != "":
                        ss.record_token(content, False, event_at)

                    if parsed.get("usage_update") is not None:
                        src, usage_data = parsed["usage_update"]
                        if src in ("final_usage", "message_delta") or usage_info is None:
                            usage_info = usage_data
                            usage_source = src

                    if parsed.get("finish_reason"):
                        finish_reason = parsed["finish_reason"]

                    if parsed.get("is_stream_end"):
                        break

    except TimeoutError:
        log.warning("%s: request timed out", model_label)
        error = "Request timed out"
    except StreamStalledError as e:
        log.warning("%s: stream stalled", model_label)
        error = safe_internal_error(e)
    except httpx.TimeoutException:
        log.warning("%s: request timed out (httpx safety)", model_label)
        error = "Request timed out"
    except (httpx.DecodingError, UnicodeError) as e:
        # A body whose Content-Encoding this client cannot decode (e.g. brotli
        # without the optional dependency) or bytes that are not UTF-8 text is
        # a provider/wire failure. Left to the generic handler it was an
        # AttributeError-class "internal" error: no row, no retry, status stays
        # online. It must become a durable failure with a safe message.
        log.warning("%s: undecodable provider response (%s)", model_label, type(e).__name__)
        error = safe_internal_error(e)
        _terminal_error = isinstance(e, httpx.DecodingError)
    except asyncio.CancelledError:
        log.debug("stream_test cancelled for %s", model_label)
        raise
    except Exception as e:
        # During shutdown, httpx client closure causes exceptions that are
        # not provider errors - convert to CancelledError so run_test's cleanup
        # handles them instead of recording a spurious failure.
        if st._shutting_down:
            log.debug("stream_test aborted for %s during shutdown", model_label)
            raise asyncio.CancelledError() from None
        if is_internal_error(e):
            log.error("stream_test internal error for %s: %s", model_label,
                      scrub_urls(str(e), 512))
            raise
        if isinstance(e, ProviderProtocolError):
            # The iterator rejected the stream shape or a configured budget.
            # The same bytes will fail the same way on a retry.
            _terminal_error = True
        log.warning("stream_test failed for %s: %s", model_label,
                    scrub_urls(scrub_pii(str(e)), 200))
        error = safe_internal_error(e)

    if error and len(ss.chunk_tokens) > 0:
        _stream_error_after_tokens = True

    end = time.monotonic()

    if ss.thinking_start_time is not None and ss.thinking_end_time is None and ss.reasoning_token_count_observed > 0:
        ss.thinking_end_time = end
    network_rtt = calc_network_rtt_ms(connect_start, connect_end, tls_start, tls_end)

    update_provider_rtt(provider_name, network_rtt)
    jitter = get_provider_jitter(provider_name)

    result = compute_stream_metrics(
        model_label=model_label,
        is_anthropic=is_anthropic,
        api_token_limit=api_token_limit,
        start=start,
        end=end,
        first_token_time=ss.first_token_time,
        last_token_time=ss.last_token_time,
        token_times=ss.token_times,
        chunk_tokens=ss.chunk_tokens,
        answer_token_estimate=ss.answer_token_estimate,
        reasoning_token_estimate=ss.reasoning_token_estimate,
        answer_token_count=ss.answer_token_count,
        reasoning_token_count_observed=ss.reasoning_token_count_observed,
        usage_info=usage_info,
        usage_source=usage_source,
        finish_reason=finish_reason,
        error=error,
        error_trace=error_trace,
        status_code=status_code,
        stream_error_after_tokens=_stream_error_after_tokens,
        thinking_start_time=ss.thinking_start_time,
        thinking_end_time=ss.thinking_end_time,
        network_rtt_ms=network_rtt,
        raw_chunks_log=_raw_chunks_log,
        test_type=test_type,
        network_jitter_ms=jitter,
    )
    result["test_type"] = test_type
    if _terminal_error:
        # Internal retry control: consumed by scheduler._should_retry, kept by
        # strip_health_metrics, and stripped from every API/WS payload by
        # state.strip_internal. It has no SQLite column.
        result["retryable"] = False

    if ss._frame_tracker is not None:
        total_tokens_recorded = len(ss.chunk_tokens)
        batched = ss._frame_tracker.get("tokens_in_multi_event_chunks", 0)
        if total_tokens_recorded > 0 and batched > 0:
            result["frame_batch_pct"] = round(batched / total_tokens_recorded * 100, 1)
        else:
            result["frame_batch_pct"] = 0.0

    result["request_id"] = _request_id or _our_request_id

    return result
