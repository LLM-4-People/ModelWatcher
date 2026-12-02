"""Regression tests for provider-controlled resources and log sinks.

Round-8 A1 findings covered here: the favicon decompression bomb (a 202 KB
8000x8000 icon peaked at +732 MB under a 512 MB container limit), the stored-SVG
amplification, a metadata timeout that only bounded each read, URL log sinks
that kept credentials/control characters, and provider text forging a log
record.
"""

import asyncio
import json
import logging
import struct
import threading
import time
import unicodedata
import zlib
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from _config_helpers import configured as _loaded_config  # noqa: F401 - pytest fixture

import backend.state as st
from backend import favicons, model_info, notifications, probe, scheduler, security
from scripts.tests._provider_fakes import Ctx, Resp, StreamClient

_MODEL_KEY = "TestProv::model-x"
_PROVIDER = {
    "name": "TestProv",
    "api_url": "https://api.example.com/v1",
    "api_key": "k",
    "model_id": "model-x",
}


def _unsafe_chars(text: str) -> list[str]:
    return [ch for ch in text
            if unicodedata.category(ch) in security.UNSAFE_TEXT_CATEGORIES]


class _SilentWS:
    async def broadcast(self, *args, **kwargs):
        return None


# ═══════════════════════════════════════════════════════════════════════════
# A1-5 — favicon decompression bomb and stored-SVG amplification
# ═══════════════════════════════════════════════════════════════════════════


def _png_with_dimensions(width: int, height: int) -> bytes:
    """A valid PNG whose IHDR claims huge dimensions (no huge decode needed)."""
    from PIL import Image

    buf = BytesIO()
    Image.new("RGBA", (2, 2), (10, 20, 30, 255)).save(buf, "PNG")
    data = bytearray(buf.getvalue())
    struct.pack_into(">II", data, 16, width, height)
    crc = zlib.crc32(bytes(data[12:29])) & 0xFFFFFFFF
    struct.pack_into(">I", data, 29, crc)
    return bytes(data)


def _png(width: int, height: int) -> bytes:
    from PIL import Image

    buf = BytesIO()
    Image.new("RGBA", (width, height), (10, 20, 30, 255)).save(buf, "PNG")
    return buf.getvalue()


def test_legitimate_icon_is_still_processed():
    from PIL import Image

    processed = favicons._process_raster(_png(64, 64))

    assert processed is not None
    with Image.open(BytesIO(processed)) as img:
        assert img.size == (32, 32)


def test_decompression_bomb_is_rejected_from_the_header_before_decoding():
    content = _png_with_dimensions(8000, 8000)

    started = time.monotonic()
    assert favicons._process_raster(content) is None
    elapsed = time.monotonic() - started

    assert elapsed < 0.5, f"the 8000x8000 header took {elapsed:.2f}s - it decoded"
    # Pillow's own threshold is far above the header, so the module owns the cap.
    from PIL import Image
    assert Image.MAX_IMAGE_PIXELS > favicons._MAX_ICON_PIXELS


def test_oversized_but_allowed_raster_is_downscaled_and_source_closed(monkeypatch):
    opened = []
    real_open = st.Image.open

    def spy_open(*args, **kwargs):
        img = real_open(*args, **kwargs)
        opened.append(img)
        return img

    monkeypatch.setattr(st.Image, "open", spy_open)

    processed = favicons._process_raster(_png(1024, 1024))

    assert processed is not None
    assert opened and opened[0].fp is None, "the decoded source image was not closed"


def test_stored_svg_over_the_cap_is_skipped(tmp_path, monkeypatch):
    svg = (b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32">'
           + b"<rect/>" * 20_000 + b"</svg>")
    assert len(svg) > favicons._MAX_STORED_SVG_BYTES

    async def fake_fetch_icon(client, domain, timeout, provider_name, allowed_hosts):
        return favicons._Fetched(200, {}, svg, "https://p.test/icon.svg"), \
            "https://p.test/icon.svg", "T"

    monkeypatch.setattr(favicons, "_fetch_icon", fake_fetch_icon)
    monkeypatch.setattr(favicons, "FAVICON_DIR", tmp_path)
    monkeypatch.setattr(favicons.db, "upsert_provider", lambda *a, **k: None)

    result = asyncio.run(favicons.fetch_provider_favicon("P", "https://p.test"))

    assert result is None
    assert list(tmp_path.iterdir()) == []


def test_raster_processing_runs_off_the_event_loop(tmp_path, monkeypatch):
    threads = []

    def slow_process(content):
        threads.append(threading.current_thread().name)
        return b"processed"

    async def fake_fetch_icon(client, domain, timeout, provider_name, allowed_hosts):
        return favicons._Fetched(200, {}, _png(64, 64), "https://p.test/a.png"), \
            "https://p.test/a.png", "T"

    monkeypatch.setattr(favicons, "_process_raster", slow_process)
    monkeypatch.setattr(favicons, "_fetch_icon", fake_fetch_icon)
    monkeypatch.setattr(favicons, "FAVICON_DIR", tmp_path)
    monkeypatch.setattr(favicons.db, "upsert_provider", lambda *a, **k: None)

    asyncio.run(favicons.fetch_provider_favicon("P", "https://p.test"))

    assert threads and threads[0] != threading.main_thread().name


# ── A refused replacement must not destroy the icon already on disk ──────────

_SMALL_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect/></svg>'
_OVERSIZED_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32">'
                  + b"<rect/>" * 20_000 + b"</svg>")


def _fake_icon(monkeypatch, content: bytes, url: str = "https://p.test/icon") -> None:
    async def fake_fetch_icon(client, domain, timeout, provider_name, allowed_hosts):
        return favicons._Fetched(200, {}, content, url), url, "T"

    monkeypatch.setattr(favicons, "_fetch_icon", fake_fetch_icon)


def _capture_provider_rows(monkeypatch) -> list[dict]:
    rows: list[dict] = []

    def fake_upsert(provider_name, api_url=None, **kwargs):
        rows.append({"provider": provider_name, "api_url": api_url, **kwargs})

    monkeypatch.setattr(favicons.db, "upsert_provider", fake_upsert)
    return rows


def _cached_icon(tmp_path, provider: str, ext: str) -> Path:
    path = tmp_path / f"{favicons._provider_slug(provider)}{ext}"
    path.write_bytes(_png(64, 64) if ext == ".png" else _SMALL_SVG)
    return path


def test_oversized_svg_replacement_keeps_the_cached_icon(tmp_path, monkeypatch, fresh_db):
    provider = "KeepSvgProv"
    previous = _cached_icon(tmp_path, provider, ".png")
    previous_bytes = previous.read_bytes()
    assert len(_OVERSIZED_SVG) > favicons._MAX_STORED_SVG_BYTES
    _fake_icon(monkeypatch, _OVERSIZED_SVG, "https://p.test/icon.svg")
    rows = _capture_provider_rows(monkeypatch)
    monkeypatch.setattr(favicons, "FAVICON_DIR", tmp_path)

    result = asyncio.run(favicons.fetch_provider_favicon(provider, "https://p.test"))

    assert result is None
    assert favicons.provider_logo_path(provider) == previous
    assert previous.read_bytes() == previous_bytes
    # The refusal is a favicon outcome, not a logo loss: only the title is written.
    assert rows and rows[-1].get("logo_path") is None
    assert rows[-1].get("page_title") == "T"


def test_failed_raster_replacement_keeps_the_cached_icon(tmp_path, monkeypatch, fresh_db):
    provider = "KeepRasterProv"
    previous = _cached_icon(tmp_path, provider, ".png")
    previous_bytes = previous.read_bytes()
    _fake_icon(monkeypatch, _png_with_dimensions(8000, 8000), "https://p.test/icon.png")
    rows = _capture_provider_rows(monkeypatch)
    monkeypatch.setattr(favicons, "FAVICON_DIR", tmp_path)

    result = asyncio.run(favicons.fetch_provider_favicon(provider, "https://p.test"))

    assert result is None
    assert favicons.provider_logo_path(provider) == previous
    assert previous.read_bytes() == previous_bytes
    assert rows and rows[-1].get("logo_path") is None


def test_successful_svg_replaces_the_cached_png(tmp_path, monkeypatch, fresh_db):
    provider = "SvgOverPng"
    previous = _cached_icon(tmp_path, provider, ".png")
    _fake_icon(monkeypatch, _SMALL_SVG, "https://p.test/icon.svg")
    rows = _capture_provider_rows(monkeypatch)
    monkeypatch.setattr(favicons, "FAVICON_DIR", tmp_path)

    result = asyncio.run(favicons.fetch_provider_favicon(provider, "https://p.test"))

    svg_path = tmp_path / f"{favicons._provider_slug(provider)}.svg"
    assert result == svg_path.name
    assert favicons.provider_logo_path(provider) == svg_path
    assert not previous.exists()
    assert rows[-1].get("logo_path") == svg_path.name


def test_successful_raster_replaces_the_cached_svg(tmp_path, monkeypatch, fresh_db):
    provider = "PngOverSvg"
    previous = _cached_icon(tmp_path, provider, ".svg")
    _fake_icon(monkeypatch, _png(64, 64), "https://p.test/icon.png")
    rows = _capture_provider_rows(monkeypatch)
    monkeypatch.setattr(favicons, "FAVICON_DIR", tmp_path)

    result = asyncio.run(favicons.fetch_provider_favicon(provider, "https://p.test"))

    png_path = tmp_path / f"{favicons._provider_slug(provider)}.png"
    assert result == png_path.name
    assert favicons.provider_logo_path(provider) == png_path
    assert not previous.exists()
    assert rows[-1].get("logo_path") == png_path.name


# ═══════════════════════════════════════════════════════════════════════════
# A1-6 — the metadata budget covers every hop and the body read
# ═══════════════════════════════════════════════════════════════════════════


class _MetaResp:
    def __init__(self, chunks=None, status_code=200, headers=None, delay=0.0):
        self.status_code = status_code
        self.headers = headers or {}
        self.has_redirect_location = False
        self.next_request = None
        self.closed = False
        self._chunks = chunks or []
        self._delay = delay

    async def aiter_bytes(self):
        for chunk in self._chunks:
            if self._delay:
                await asyncio.sleep(self._delay)
            yield chunk

    async def aclose(self):
        self.closed = True


class _MetaClient:
    max_redirects = 20

    def __init__(self, responses):
        self._responses = list(responses)
        self.sent = []

    def build_request(self, method, url, **kwargs):
        return httpx.Request(method, url)

    async def send(self, request, **kwargs):
        self.sent.append(request)
        return self._responses.pop(0)


def test_metadata_total_budget_bounds_a_slow_drip():
    resp = _MetaResp([b"{", b"}", b" ", b" ", b" ", b" ", b" ", b" "], delay=0.35)
    client = _MetaClient([resp])

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(model_info._metadata_get(client, "https://api.example.com/v1/models", 0.5))
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, f"a per-read timeout let the drip run {elapsed:.2f}s"
    assert resp.closed is True


def test_metadata_redirect_chain_is_inside_the_same_budget():
    redirect = _MetaResp(status_code=302, headers={"location": "/next"})
    redirect.has_redirect_location = True
    redirect.next_request = httpx.Request("GET", "https://api.example.com/next")
    drip = _MetaResp([b"x"] * 8, delay=0.35)
    client = _MetaClient([redirect, drip])

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        asyncio.run(model_info._metadata_get(
            client, "https://api.example.com/v1/models", 0.5, follow_redirects=True))
    elapsed = time.monotonic() - started

    assert elapsed < 1.5
    assert redirect.closed is True and drip.closed is True


def test_metadata_slot_is_reusable_after_a_timeout():
    drip = _MetaResp([b"x"] * 8, delay=0.35)
    ok = _MetaResp([b'{"data": [{"id": "m1"}]}'])
    client = _MetaClient([drip, ok])

    with pytest.raises(TimeoutError):
        asyncio.run(model_info._metadata_get(client, "https://api.example.com/v1/models", 0.5))

    response = asyncio.run(model_info._metadata_get(
        client, "https://api.example.com/v1/models", 0.5))
    assert response.status_code == 200
    assert response.json() == {"data": [{"id": "m1"}]}


def test_normal_metadata_body_still_parses_through_the_budget():
    client = _MetaClient([_MetaResp([b'{"data": [{"id": "m1"}]}'])])

    response = asyncio.run(model_info._metadata_get(
        client, "https://api.example.com/v1/models", 5.0))

    assert response.json()["data"][0]["id"] == "m1"


# ═══════════════════════════════════════════════════════════════════════════
# A1-7 — URL log sinks never carry credentials or control characters
# ═══════════════════════════════════════════════════════════════════════════

_UNSAFE_URL_CHARS = ["\x1b", "\x07", "\x0b", "\x0c", "\x85", "\u2028",
                     "\u2029", "\u202e", "\u200b"]


@pytest.mark.parametrize("char", _UNSAFE_URL_CHARS)
def test_safe_url_removes_control_and_format_characters(char):
    rendered = security.safe_url(f"https://api.example.test/v1/{char}tail?key=SECRET")

    assert "SECRET" not in rendered
    assert not _unsafe_chars(rendered)
    assert "api.example.test" in rendered


def test_safe_url_still_strips_userinfo_and_fragment():
    rendered = security.safe_url("https://user:pass@api.x.test/v1?a=1#frag")

    assert rendered == "https://api.x.test/v1"


def test_favicon_refusal_log_uses_the_safe_url(caplog, monkeypatch):
    """A refused icon URL is a bearer path; the log may not keep it."""
    monkeypatch.setattr(favicons, "_outbound_addresses",
                        lambda url, allowed: ([], "address is not global"))

    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        fetched, reason = asyncio.run(favicons._fetch_bounded(
            None, "https://user:TOPSECRET@icons.example.test/a?token=SECRETQ",
            {"icons.example.test"}, 1.0, 1024))

    assert fetched is None and reason == "address is not global"
    message = next(r.getMessage() for r in caplog.records
                   if r.getMessage().startswith("Favicon: refused"))
    assert "TOPSECRET" not in message and "SECRETQ" not in message
    assert "icons.example.test" in message
    assert len(message.splitlines()) == 1


def test_webhook_without_a_name_logs_the_safe_url(caplog, monkeypatch):
    client = StreamClient(Resp([b"ok"]))
    monkeypatch.setattr(st, "get_http_client", lambda: client)

    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(notifications.send_webhook(
            {"url": "https://user:TOPSECRET@hooks.example.test/services/T?token=SECRETQ"},
            {"event_type": "offline"}))

    assert client.streams == 1
    message = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Webhook"))
    assert "TOPSECRET" not in message and "SECRETQ" not in message
    assert "hooks.example.test" in message
    assert len(message.splitlines()) == 1


def test_webhook_failed_without_a_name_logs_the_safe_url(caplog, monkeypatch):
    """The failure path must use the same safe-URL fallback as success.

    A missing ``name`` used to render ``?`` on this path, dropping the only
    useful identifier; the exception branch is a separate format string from
    the success branch, so it needs its own contract.
    """
    class _FailingClient:
        def stream(self, *args, **kwargs):
            raise httpx.ConnectError("boom")

    monkeypatch.setattr(st, "get_http_client", lambda: _FailingClient())

    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(notifications.send_webhook(
            {"url": "https://user:TOPSECRET@hooks.example.test/services/T?token=SECRETQ"},
            {"event_type": "offline"}))

    message = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Webhook"))
    assert "TOPSECRET" not in message and "SECRETQ" not in message
    assert "hooks.example.test" in message
    # The label is the URL's origin, never its path: a webhook path is the token.
    assert message.startswith("Webhook https://hooks.example.test ")
    assert len(message.splitlines()) == 1


# ═══════════════════════════════════════════════════════════════════════════
# A1-9 — provider text cannot forge a second log record
# ═══════════════════════════════════════════════════════════════════════════


def test_probe_metadata_cannot_forge_the_scheduler_log(fresh_db, monkeypatch, caplog):
    import backend.metrics as metrics

    forged = "real-model\n2099-01-01 00:00:00,000 WARNING forged too"

    class _HostileClient:
        def stream(self, *args, **kwargs):
            return Ctx(Resp([json.dumps({
                "model": forged,
                "system_fingerprint": "vllm-1.0",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            }).encode()], status_code=200))

    st.model_cache.clear()
    metrics.ensure_model(_MODEL_KEY)
    st.model_cache[_MODEL_KEY]["last_probe_epoch"] = None
    monkeypatch.setattr(st, "get_http_client", lambda: _HostileClient())
    monkeypatch.setattr(probe, "_provider_for", lambda mk: dict(_PROVIDER))
    monkeypatch.setattr(scheduler, "ws_mgr", _SilentWS())

    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(scheduler._run_probe_managed(_MODEL_KEY))

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Probe ")]
    assert len(lines) == 1, lines
    assert len(lines[0].splitlines()) == 1
    assert not any(line.startswith("2099-01-01") for line in lines)

    # The stored value is the same one-line rule.
    stored = st.model_cache[_MODEL_KEY]["last_probe_result"]
    assert "\n" not in stored["served_model"]

