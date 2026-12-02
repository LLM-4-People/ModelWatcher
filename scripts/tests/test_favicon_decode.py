"""Favicon/HTML bodies are decoded incrementally under the size cap.

``favicons._fetch_bounded`` is the provider-body reader outside
``state.read_capped_body`` and ``aiter_sse_events`` (homepage HTML and icons).
It used ``httpx.Response.aiter_bytes()``, which decodes a complete wire read
before slicing it: one 33 KiB gzip read expanded to 32 MiB before
``_MAX_ICON_BYTES`` was charged. The reader now spends
``state.iter_decoded_pieces()`` and checks the cap against decoded bytes before
retaining a piece, exactly like the other two readers.

Pre-fix, the compressed body here peaks above 32 MiB; post-fix it stays under
a few decoded pieces. The legitimate-icon case is the positive control: the
same gzip path must still decode and be accepted under the cap.
"""
from __future__ import annotations

import asyncio
import tracemalloc
import zlib

import httpx
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

from backend import favicons

CAP = favicons._MAX_ICON_BYTES


class _Pieces(httpx.AsyncByteStream):
    def __init__(self, pieces):
        self.pieces = pieces

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece


def _client(blob: bytes, content_type: str) -> httpx.AsyncClient:
    def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": content_type, "content-encoding": "gzip"},
            stream=_Pieces([blob]),
        )
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _gzip(block: bytes, repeats: int = 1) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    out = bytearray()
    for _ in range(repeats):
        out += compressor.compress(block)
    out += compressor.flush()
    return bytes(out)


def _allow_public(monkeypatch):
    monkeypatch.setattr(favicons, "_resolve_addresses", lambda host: ["93.184.216.34"])


def _fetch(client, cap: int):
    return asyncio.run(favicons._fetch_bounded(
        client, "https://example.com/favicon.ico", {"example.com"},
        httpx.Timeout(2.0), cap))


def test_compressed_body_over_the_cap_is_rejected_without_expanding_it(monkeypatch):
    _allow_public(monkeypatch)
    # 32 MiB of decoded bytes in ~33 KiB of wire bytes: one raw read expands
    # past the 500 KB cap by 64x.
    blob = _gzip(b"x" * (1 << 20), repeats=32)
    assert len(blob) < 64 * 1024
    client = _client(blob, "image/png")

    tracemalloc.start()
    try:
        fetched, reason = _fetch(client, CAP)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        asyncio.run(client.aclose())

    assert fetched is None
    assert reason == "body exceeds size cap"
    # Retained body (<= cap + one piece) + zlib window + httpx pieces, not the
    # 32 MiB decoded read (pre-fix peak was above 32 MiB).
    assert peak < 4_000_000, f"peak {peak} for a {CAP}-byte decoded cap"


def test_a_legitimate_compressed_icon_under_the_cap_still_processes(monkeypatch):
    _allow_public(monkeypatch)
    icon = b"\x89PNG\r\n\x1a\n" + b"icon-bytes" * 12
    client = _client(_gzip(icon), "image/png")

    try:
        fetched, reason = _fetch(client, CAP)
    finally:
        asyncio.run(client.aclose())

    assert reason is None
    assert fetched is not None
    assert fetched.status_code == 200
    assert fetched.content == icon
    assert favicons._looks_like_icon(fetched) is True
