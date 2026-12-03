"""External input bounds and log safety at the HTTP/WS edges.

Every value here comes from a client or a provider and reaches a log line, the
event loop, or a stored/served response. Each test names the failure it
prevents so a future change that reintroduces it fails here.
"""
import asyncio
import base64
import logging
import os
import unicodedata

import pytest
from starlette.datastructures import Headers

import backend.state as st
from backend import config, push_routes, security, websocket

# ── WS rejected-origin log is one safe line ────────────────────────────────
#
# The rejection line formatted the client `Origin` header verbatim: ESC, BEL and
# C1 controls could drive a terminal or forge a second log record, and U+2028
# could split the line for anything that consumes it as text.


def test_rejected_websocket_origin_is_logged_as_one_safe_line(monkeypatch):
    # Raw header bytes: a str U+2028 cannot be encoded as latin-1, and a bare
    # 0x85 (C1 NEL) plus the UTF-8 spelling of U+0085 both arrive as headers.
    raw_origin = b"https://evil\x1b[2J\x07\x85\xc2\x85\xe2\x80\xa8.example"
    assert b"\x85" in raw_origin and b"\xe2\x80\xa8" in raw_origin

    records = []

    def capture(*args, **kwargs):
        records.append(args[0] % args[1:] if len(args) > 1 else args[0])

    monkeypatch.setattr(st.log, "warning", capture)
    monkeypatch.setattr(st.c, "allowed_ws_origins", ["https://good.example"],
                        raising=False)

    class _Client:
        host = "192.0.2.9"

    class _FakeWS:
        client = _Client()

        def __init__(self):
            self.headers = Headers(raw=[(b"origin", raw_origin)])
            self.closed = []

        async def accept(self):
            pass

        async def close(self, code=None, reason=None):
            self.closed.append((code, reason))

    ws = _FakeWS()
    asyncio.run(websocket.websocket_endpoint(ws))

    assert ws.closed == [(4403, "forbidden origin")]
    assert len(records) == 1, records
    line = records[0]
    unsafe = [ch for ch in line
              if unicodedata.category(ch) in security.UNSAFE_TEXT_CATEGORIES]
    assert not unsafe, f"the rejection log carries unsafe characters: {unsafe!r}"
    for forbidden in ("\x1b", "\x07", "\x85", "\u2028"):
        assert forbidden not in line
    assert len(line) <= security.MAX_SINGLE_LINE_LEN


# ── A non-200 stream error body is bounded before it is buffered ───────────
#
# `stream_test` did `(await resp.aread()).decode()[:2000]`: a 64 MB error body
# was fully buffered (~134 MB peak) to read a template code and a request id.


class _ErrorResp:
    status_code = 429

    def __init__(self, head: bytes, chunk: bytes, chunks: int):
        self.headers = {}
        self._head = head
        self._chunk = chunk
        self._chunks = chunks
        self.aread_calls = 0
        self.yielded = 0

    async def aread(self):
        self.aread_calls += 1
        return self._head + self._chunk * self._chunks

    async def aiter_bytes(self):
        self.yielded += len(self._head)
        yield self._head
        for _ in range(self._chunks):
            self.yielded += len(self._chunk)
            yield self._chunk

    async def aclose(self):
        pass


def test_stream_error_body_is_capped_and_still_yields_template_and_request_id(monkeypatch):
    from backend import streaming

    head = (b'{"error":{"code":"rate_limit_exceeded",'
            b'"request_id":"req-body-1","message":"')
    resp = _ErrorResp(head, b"x" * (1024 * 1024), 64)  # 64 MB after the head

    class _Ctx:
        async def __aenter__(self):
            return resp

        async def __aexit__(self, *exc):
            return False

    class _Client:
        def stream(self, *args, **kwargs):
            return _Ctx()

    config.reload_config()
    monkeypatch.setattr(st, "get_http_client", lambda: _Client())

    result = asyncio.run(streaming.stream_test(
        {"name": "P", "model_id": "m", "api_url": "https://x/v1", "api_key": "k"},
        "hi", test_type="benchmark"))

    assert result["error"] == "HTTP 429: Rate limit exceeded"
    assert result["request_id"] == "req-body-1", (
        "the request id near the start of the body must still be extracted")
    assert resp.aread_calls == 0, "the error body was buffered with aread()"
    assert resp.yielded <= streaming._MAX_ERROR_BODY_BYTES + 1024 * 1024, (
        f"the reader pulled {resp.yielded} bytes of a hostile error body")


# ── Config reload logs never print URL credentials ─────────────────────────
#
# A provider base URL may carry a query (Azure-style `?api-version=...`), so the
# configured value can itself be a credential carrier: `?api_key=SECRET`. It is
# accepted and preserved, and the reload must never print the value - only a
# validation failure that names the field may reach an operator, and that
# message prints the scheme, never the URL.


_MODELS_WITH_QUERY_SECRETS = """\
providers:
  - name: "LeakProv"
    api_url: "https://api.example/v1?api_key=SECRET"
    api_key: "k"
    provider_url: "https://provider.example/home"
    models:
      - id: "m1"
        api_url: "https://model.example/v1"
"""


def _reload_models(models_path):
    original = os.environ.get("MW_MODELS_YAML")
    try:
        os.environ["MW_MODELS_YAML"] = str(models_path)
        config.reload_config(log_changes=True)
        return st.models_cfg["providers"][0]["api_url"]
    finally:
        if original is None:
            os.environ.pop("MW_MODELS_YAML", None)
        else:
            os.environ["MW_MODELS_YAML"] = original
        config.reload_config()


def test_config_reload_never_logs_url_query_credentials(tmp_path, caplog):
    models_path = tmp_path / "models.yaml"
    models_path.write_text(_MODELS_WITH_QUERY_SECRETS, encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        applied_api_url = _reload_models(models_path)

    messages = [record.getMessage() for record in caplog.records]
    leaks = [message for message in messages if "SECRET" in message]
    assert not leaks, f"credentials reached the log: {leaks}"

    # The document spells the scheme, so normalization is an identity and the
    # query survives verbatim in the applied registry (the streaming client
    # preserves it). There is no "Normalized" line to leak.
    assert applied_api_url == "https://api.example/v1?api_key=SECRET"
    assert "Normalized provider URL:" not in "\n".join(messages)


def test_bare_host_provider_url_is_refused_without_echoing_its_query(tmp_path):
    """A bare host is no longer inferred, and the refusal prints no value."""
    models_path = tmp_path / "models.yaml"
    models_path.write_text(
        _MODELS_WITH_QUERY_SECRETS.replace(
            "https://api.example/v1", "api.example/v1"
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"providers\[0\]\.api_url") as excinfo:
        _reload_models(models_path)
    assert "SECRET" not in str(excinfo.value), "the rejected URL reached the error"


# ── Push endpoint: cheap length bound before any character scan ────────────
#
# `_validate_endpoint_str` scanned the whole value for unsafe characters before
# the length check, so a ~1 MB endpoint burned ~40 ms of event-loop CPU on every
# subscribe/unsubscribe/prefs/test request before being rejected.


def test_endpoint_length_is_checked_before_the_character_scan(monkeypatch):
    scanned = []
    real = push_routes.has_unsafe_text

    def spy(text):
        scanned.append(len(text))
        return real(text)

    monkeypatch.setattr(push_routes, "has_unsafe_text", spy)

    endpoint = "https://push.example.com/" + "a" * 1_000_000
    resp = push_routes._validate_endpoint_str(endpoint)
    assert resp.status_code == 400
    assert resp.body == b'{"error":"Endpoint too long"}'
    assert scanned == [], "a 1 MB endpoint was scanned before the cheap length bound"

    # The scan still guards values inside the accepted length.
    short = "https://push.example.com/\x1b"
    resp = push_routes._validate_endpoint_str(short)
    assert resp.status_code == 400
    assert resp.body == b'{"error":"Invalid endpoint characters"}'
    assert scanned == [len(short)]

    assert push_routes._validate_endpoint_str("https://fcm.googleapis.com/fcm/send/x") is None


# ── Startup cleanup evicts rows stored before the port guard ───────────────
#
# A subscription persisted with `:0`/`:99999` (or an empty `:`) was accepted by
# the old origin check and could never be delivered. The guard now rejects it at
# subscribe, but rows already in SQLite must converge before they accumulate.


def _canonical_push_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )

    def b64(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return b64(public), b64(b"0123456789abcdef")


def test_startup_cleanup_evicts_a_bad_port_subscription(fresh_db):
    from backend import db_push, push_service

    p256dh, auth = _canonical_push_key()
    bad = "https://fcm.googleapis.com:0/fcm/send/token"
    good = "https://fcm.googleapis.com/fcm/send/token"
    db_push.upsert_push_sub(bad, p256dh, auth, "c_bad", {}, 1.0, 1.0)
    db_push.upsert_push_sub(good, p256dh, auth, "c_good", {}, 1.0, 1.0)

    push_service.cleanup_invalid_push_subs()

    assert db_push.get_push_sub_by_client("c_bad") is None
    assert db_push.get_push_sub_by_client("c_good") is not None
