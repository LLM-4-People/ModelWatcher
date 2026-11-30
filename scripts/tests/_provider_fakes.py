"""Minimal provider HTTP fakes shared by the trust-boundary test modules.

Not a test module (no ``test_`` prefix): it exists so the streaming, probe, and
metadata boundary tests use one definition of "a response this client reads"
instead of three drifting copies.
"""

import json


class Resp:
    """A minimal streaming HTTP response (status, headers, byte iterator)."""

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


class Ctx:
    """The async context manager ``httpx.AsyncClient.stream`` returns."""

    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        close = getattr(self._resp, "aclose", None)
        if close is not None:
            await close()
        return False


class StreamClient:
    """A client whose ``stream`` returns one canned response."""

    def __init__(self, resp):
        self._resp = resp
        self.streams = 0

    def stream(self, *args, **kwargs):
        self.streams += 1
        return Ctx(self._resp)


def sse(obj) -> bytes:
    """Encode one dict as an SSE ``data:`` event."""
    return ("data: " + json.dumps(obj) + "\n\n").encode()
