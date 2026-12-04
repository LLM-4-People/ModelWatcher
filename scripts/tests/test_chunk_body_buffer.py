"""S3-1: the unknown-length request buffer is one allocation, not one per message.

``_buffer_unknown_length`` counts a chunked (or otherwise length-less) body to
the 1 MiB cap before replaying it. The pre-fix loop appended each ASGI
``http.request`` message's ``bytes`` to a list and joined at the end. A slow
chunked client can force one small message per event-loop wake (measured: 3,820
messages from 4,000 two-byte writes), so the 1 MiB cap cost ~22 MiB of object
overhead and the advertised byte cap was not the memory bound.

These tests drive the real middleware with a synthetic receive stream: the
2-byte case is the measured worst case, the cap must still refuse at cap+1, and
the replayed bytes must reach the inner app unchanged.
"""
from __future__ import annotations

import asyncio
import json
import tracemalloc

import pytest
from fastapi.responses import JSONResponse


class _ChunkedStream:
    """A receive stream that yields the body in ``chunk``-byte ASGI messages.

    The bytes are sliced on demand, never pre-materialised: a fixture that built
    all 524,288 pieces before starting the trace would hide the very
    per-message overhead this test measures.
    """

    def __init__(self, body: bytes, chunk: int = 2):
        self._body = body
        self._chunk = chunk
        self._pos = 0

    async def __call__(self):
        if self._pos >= len(self._body):
            return {"type": "http.request", "body": b"", "more_body": False}
        piece = self._body[self._pos:self._pos + self._chunk]
        self._pos += len(piece)
        return {"type": "http.request", "body": piece,
                "more_body": self._pos < len(self._body)}


def _scope():
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/client-error",
        "raw_path": b"/api/client-error",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"transfer-encoding", b"chunked")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


def _run(body: bytes, chunk: int = 2) -> tuple[list[dict], dict]:
    """Run the limiter; return the sent messages and what the inner app saw."""
    from backend.middleware import RequestSizeLimitMiddleware

    received = []
    seen = {"calls": 0}

    async def inner(scope, receive, send):
        seen["calls"] += 1
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            # Keep the reference, not a copy: a join or bytearray growth here
            # would add its own 1 MiB to the traced peak.
            received.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        await JSONResponse({"ok": True})(scope, receive, send)

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    asyncio.run(RequestSizeLimitMiddleware(inner)(
        _scope(), _ChunkedStream(body, chunk), send))
    return sent, {"calls": seen["calls"], "parts": received}


def _peak_mb(body: bytes, chunk: int = 2) -> tuple[float, list[dict], dict]:
    tracemalloc.start()
    try:
        sent, seen = _run(body, chunk)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak / (1024 * 1024), sent, seen


def test_a_1_mib_body_in_2_byte_messages_peaks_below_4_mib():
    """The byte cap is the memory bound; the pre-fix path cost 63.1 MiB.

    ``bytes(bytearray)`` adds one temporary copy of the body, so ~2 MiB is the
    expected floor. The pre-fix list cost 22.0 MiB by itself and ``bytes.join``
    of 524,288 two-byte pieces added a ~40 MiB workspace, for 63.1 MiB at the
    cap. Anything near that means per-message objects are retained again.
    """
    from backend.state import MAX_REQUEST_BODY_BYTES

    body = b"x" * MAX_REQUEST_BODY_BYTES
    peak_mb, sent, seen = _peak_mb(body)

    assert peak_mb < 4.0, (
        f"1 MiB in 2-byte messages peaked at {peak_mb:.1f} MiB")
    assert seen["calls"] == 1, "an at-cap body must reach the inner app"
    assert seen["parts"] == [body], "the replayed body must be byte-identical"
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 200


def test_the_cap_is_enforced_while_the_bytearray_grows():
    """A body over the cap is still refused from the growing buffer.

    The cap check moved from a running ``total`` to ``len(buffer) + len(body)``
    so the buffer, not a separate counter, is the bound. This pins the refusal
    at cap+1 and proves the inner app never sees a byte.
    """
    from backend import middleware
    from backend.state import MAX_REQUEST_BODY_BYTES

    body = b"x" * (MAX_REQUEST_BODY_BYTES + 1)
    peak_mb, sent, seen = _peak_mb(body)

    assert peak_mb < 4.0, f"over-cap 2-byte stream peaked at {peak_mb:.1f} MiB"
    assert seen["calls"] == 0, "an over-cap body must not reach the inner app"
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    headers = {name.lower(): value for name, value in start.get("headers", [])}
    assert headers.get(b"connection") == b"close"
    payload = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert json.loads(payload) == {
        "error": middleware.BODY_TOO_LARGE_413_MESSAGE}


@pytest.mark.parametrize("chunk", [1, 3, 16, 1024])
def test_every_reasonable_message_size_stays_below_the_memory_bar(chunk):
    """The one-buffer fix must not be tuned for the 2-byte case only."""
    from backend.state import MAX_REQUEST_BODY_BYTES

    body = b"x" * MAX_REQUEST_BODY_BYTES
    peak_mb, _sent, seen = _peak_mb(body, chunk)

    assert peak_mb < 4.0, (
        f"{chunk}-byte messages peaked at {peak_mb:.1f} MiB")
    assert seen["calls"] == 1
    assert seen["parts"] == [body]
