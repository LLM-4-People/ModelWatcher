"""External text must not leak a URL capability through any backend log sink.

The first fixes covered webhooks and push delivery. This module now also
guards every other provider/client/subprocess sink: exception tracebacks
through ``log_error``, push-test response bodies, WebSocket origins, client
error reports, raw stream diagnostics, audit stderr, model metadata, probe
metadata, configured webhook names, and the batcher loop. ``url_origin`` is
the one origin renderer and ``scrub_urls`` the one free-text scrubber; both
live in ``security.py`` beside ``safe_url`` and ``single_line``.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import traceback
import types
import unicodedata

import httpx
import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture

import backend.audit as audit
import backend.batch as batch
import backend.model_info as model_info
import backend.notifications as notifications
import backend.probe as probe
import backend.push_routes as push_routes
import backend.push_service as push_service
import backend.routes as routes
import backend.scheduler as scheduler
import backend.state as st
import backend.streaming as streaming
import backend.websocket as websocket
from backend import security
from backend.metrics import make_cache_entry
from backend.schemas import ClientErrorBody, PushTestBody

WEBHOOK_URL = "https://hooks.example.test/services/T000/B000/SECRETTOKEN"
ORIGIN = "https://hooks.example.test"
SECRET_PARTS = ("SECRETTOKEN", "T000", "B000")

# The full capability, including the credentials and query a transport error or
# an upstream error page can echo back.
CAPABILITY_URL = (
    "https://user:TOPSECRET@hooks.example.test"
    "/services/T000/B000/SECRET123?token=QUERYSECRET#frag"
)
LEAK_PARTS = (
    "SECRET123", "T000", "B000", "/services",
    "QUERYSECRET", "token=", "TOPSECRET", "user:", "#frag",
)


# ── url_origin: one renderer for a URL's identity ──────────────────────────


@pytest.mark.parametrize(("url", "expected"), [
    (WEBHOOK_URL, ORIGIN),
    ("https://user:TOPSECRET@hooks.example.test/services/T/B/SECRET?token=x#frag",
     "https://hooks.example.test"),
    ("https://hooks.example.test:8443/services/SECRET", "https://hooks.example.test:8443"),
    ("https://[2001:db8::1]:8443/fcm/send/SECRET", "https://[2001:db8::1]:8443"),
    ("https://hooks.example.test", "https://hooks.example.test"),
    ("HTTPS://HOOKS.EXAMPLE.TEST/SECRET", "https://hooks.example.test"),
])
def test_url_origin_keeps_only_the_origin(url, expected):
    origin = security.url_origin(url)
    assert origin == expected
    for secret in (*SECRET_PARTS, "TOPSECRET", "token=x"):
        assert secret not in origin
    assert "@" not in origin


@pytest.mark.parametrize("value", [
    None, 12345, b"https://hooks.example.test/x", "", "not a URL",
    "https://[::1",              # malformed IPv6 authority
    "https://host:99999/x",      # port out of range
    "/services/SECRET",          # no scheme/host
])
def test_url_origin_never_raises_and_uses_a_stable_placeholder(value):
    assert security.url_origin(value) == "<invalid url>"
    assert security.url_origin(value, "invalid-endpoint") == "invalid-endpoint"


def test_url_origin_is_bounded_and_one_safe_line():
    origin = security.url_origin("https://" + "a" * 5000 + "/services/SECRET")
    assert len(origin) <= security.MAX_LOG_URL_LEN
    assert all(unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
               for ch in origin), origin


def test_ep_origin_keeps_its_documented_values():
    """The push helper now delegates, so its published renderings are unchanged."""
    assert push_service.ep_origin(
        "https://user:TOPSECRET@fcm.googleapis.com/fcm/send/token"
    ) == "https://fcm.googleapis.com"
    assert push_service.ep_origin(
        "https://[2001:db8::1]:8443/fcm/send/token"
    ) == "https://[2001:db8::1]:8443"
    assert push_service.ep_origin("https://[::1") == "invalid-endpoint"
    assert push_service.ep_origin(None) == "invalid-endpoint"
    for value in ("https://user:TOPSECRET@fcm.googleapis.com/x", WEBHOOK_URL):
        assert push_service.ep_origin(value) == security.url_origin(value, "invalid-endpoint")


# ── send_webhook: no log line carries the URL path ─────────────────────────


class _FakeResponse:
    def __init__(self, status_code: int, body: bytes = b"", *,
                 read_exc: BaseException | None = None, drip: bool = False):
        self.status_code = status_code
        self._body = body
        self._read_exc = read_exc
        self._drip = drip
        self.closed = False

    async def aiter_bytes(self):
        if self._read_exc is not None:
            raise self._read_exc
        if self._drip:
            await asyncio.sleep(10)
        if self._body:
            yield self._body

    async def aclose(self):
        self.closed = True


class _StreamContext:
    def __init__(self, *, response=None, exc=None):
        self._response = response
        self._exc = exc

    async def __aenter__(self):
        if self._exc is not None:
            raise self._exc
        return self._response

    async def __aexit__(self, *exc_info):
        return False


class _FakeClient:
    def __init__(self, *, status_code=200, body=b"", exc=None,
                 read_exc=None, drip=False):
        self._status_code = status_code
        self._body = body
        self._exc = exc
        self._read_exc = read_exc
        self._drip = drip

    def stream(self, *args, **kwargs):
        return _StreamContext(
            response=_FakeResponse(self._status_code, self._body,
                                   read_exc=self._read_exc, drip=self._drip),
            exc=self._exc)


def _webhook_messages(caplog, client):
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(notifications.send_webhook({"url": WEBHOOK_URL}, {"x": 1}))
    return [record.getMessage() for record in caplog.records
            if "Webhook" in record.getMessage()]


@pytest.mark.parametrize(("client", "expected_fragment"), [
    (_FakeClient(status_code=200), "delivered (200)"),
    (_FakeClient(status_code=400, body=b'{"error":"forbidden"}'), "returned 400"),
    (_FakeClient(exc=RuntimeError("connection dropped")), "failed: connection dropped"),
])
def test_webhook_logs_never_carry_the_url_path(caplog, monkeypatch, client,
                                               expected_fragment):
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    messages = _webhook_messages(caplog, client)
    assert messages, "the outcome must still be logged"
    assert any(expected_fragment in message for message in messages), messages
    for message in messages:
        for secret in SECRET_PARTS:
            assert secret not in message, message
        assert ORIGIN in message, "the origin is the label and must be present"


def test_named_webhook_still_logs_its_name(caplog, monkeypatch):
    """The origin is only the nameless fallback; a configured name wins."""
    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(status_code=200))
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(notifications.send_webhook(
            {"url": WEBHOOK_URL, "name": "Ops alerts"}, {"x": 1}))
    messages = [record.getMessage() for record in caplog.records
                if "Webhook" in record.getMessage()]
    assert messages and "Ops alerts" in messages[0]
    for secret in SECRET_PARTS:
        assert all(secret not in message for message in messages)


# ── scrub_urls: the exception/body sink, not only the label ─────────────────


def _record_text(record) -> str:
    """Everything a log record can publish, not just its formatted message.

    A formatter uses ``exc_text`` when it is set and only formats ``exc_info``
    otherwise; mirror that precedence so the helper observes what a handler
    would emit.
    """
    text = f"{record.getMessage()} {record.args!r}"
    if record.exc_text:
        text += record.exc_text
    elif record.exc_info:
        text += "".join(traceback.format_exception(*record.exc_info))
    if record.stack_info:
        text += record.stack_info
    return text


def test_scrub_urls_replaces_each_url_with_its_origin():
    text = f"failed to connect to {CAPABILITY_URL} after 3 tries"
    assert security.scrub_urls(text) == (
        "failed to connect to https://hooks.example.test after 3 tries")
    assert security.scrub_urls("HTTPS://USER:PASS@HOST.EXAMPLE/x?q=1") == (
        "https://host.example")


def test_scrub_urls_handles_multiple_urls_and_prose_punctuation():
    text = (f"first https://u:p@a.example/x?q=1, then "
            f"({CAPABILITY_URL}).")
    assert security.scrub_urls(text) == (
        "first https://a.example, then (https://hooks.example.test).")


def test_scrub_urls_leaves_non_url_text_untouched():
    text = "plain text, mailto:user@example.com, ftp://host/x"
    assert security.scrub_urls(text) == text


def test_scrub_urls_is_bounded_and_one_line():
    assert len(security.scrub_urls("x" * 1000, 50)) <= 50
    assert security.scrub_urls(f"a\n{CAPABILITY_URL}\nb") == (
        "a https://hooks.example.test b")


def test_scrub_urls_non_string_has_no_text():
    assert security.scrub_urls(None) == ""
    assert security.scrub_urls(b"https://host/x") == ""


def test_scrub_urls_malformed_url_uses_the_placeholder():
    assert security.scrub_urls("bad https://[::1/x") == "bad <invalid url>"


@pytest.mark.parametrize("value", [
    "https://\u2028\u202e/x",
    "https://\x00/x",
    "https://\u200b/x",
    "https:// \u2028/x",
    "https://\u2028\u202e:8443/x",
    "https://\u2028\u202e:0/x",
    "https:// \u2028:443/x",
], ids=["zl-pd", "nul", "zwsp", "space-zl", "port-8443", "port-0", "space-port"])
def test_url_origin_placeholder_for_all_unsafe_hosts(value):
    """A host that single_line empties names no endpoint; a port cannot save it."""
    assert security.url_origin(value) == "<invalid url>"
    assert push_service.ep_origin(value) == "invalid-endpoint"


@pytest.mark.parametrize(("value", "expected"), [
    ("https://ho\u2028st.example/x", "https://host.example"),
    ("https://BÜCHER.example/x", "https://bücher.example"),
    ("HTTPS://HOOKS.EXAMPLE.TEST/x", "https://hooks.example.test"),
    ("https://hooks.example.test./x", "https://hooks.example.test."),
    ("https://[2001:db8::1]:8443/x", "https://[2001:db8::1]:8443"),
])
def test_url_origin_still_parses_a_sanitized_host(value, expected):
    assert security.url_origin(value) == expected
    assert push_service.ep_origin(value) == security.url_origin(
        value, "invalid-endpoint")


# ── five outcomes, every record, a URL in the exception or the body ─────────


SCENARIOS = [
    pytest.param(lambda: _FakeClient(status_code=200), None,
                 "delivered (200)", None, id="success"),
    pytest.param(
        lambda: _FakeClient(status_code=400,
                            body=f"see {CAPABILITY_URL}".encode()),
        None, "returned 400", None, id="400-body-echoes-the-url"),
    pytest.param(lambda: _FakeClient(status_code=400, drip=True), 0.05,
                 "exceeded its", None, id="timeout"),
    pytest.param(
        lambda: _FakeClient(exc=httpx.ConnectError(
            f"failed to connect to {CAPABILITY_URL}")),
        None, "failed:", "ConnectError", id="connection-error-echoes-the-url"),
    pytest.param(
        lambda: _FakeClient(status_code=400, read_exc=httpx.ReadError(
            f"reset while reading {CAPABILITY_URL}")),
        None, "failed:", "ReadError", id="read-failure-echoes-the-url"),
]


@pytest.mark.parametrize(("make_client", "timeout", "outcome", "klass"), SCENARIOS)
def test_webhook_scenarios_never_log_the_capability(
        caplog, monkeypatch, make_client, timeout, outcome, klass):
    client = make_client()
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    if timeout is not None:
        monkeypatch.setattr(st.c, "notif_webhook_timeout", timeout)

    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(notifications.send_webhook({"url": CAPABILITY_URL}, {"x": 1}))

    webhook_records = [r for r in caplog.records
                       if "Webhook" in r.getMessage()]
    assert webhook_records, "the outcome must still be logged"
    blob = "\n".join(_record_text(r) for r in caplog.records)
    assert "hooks.example.test" in blob, blob
    assert outcome in blob, blob
    for token in LEAK_PARTS:
        assert token not in blob, (token, blob)
    if klass is not None:
        assert klass in blob, (klass, blob)


# ── log_push_error: the upstream body is the same URL sink ─────────────────

PUSH_ENDPOINT = "https://push.example/abc/ENDPOINTSECRET"
PUSH_BODY_URL = (
    "https://user:TOPSECRET@push.example/abc/SECRET?token=QUERYSECRET"
)


class _PushResponse:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text


class _PushDeliveryError(Exception):
    def __init__(self, response):
        self.response = response


def _push_error_records(caplog, body: str):
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        push_service.log_push_error(
            PUSH_ENDPOINT, _PushDeliveryError(_PushResponse(400, body)),
            "Push failed")
    return list(caplog.records)


def test_push_error_body_url_is_scrubbed_to_its_origin(caplog):
    """The endpoint and an echoed request URL keep only their origins."""
    records = _push_error_records(caplog, f"see {PUSH_BODY_URL} for details")
    blob = "\n".join(_record_text(r) for r in records)
    assert "Push failed" in blob
    assert "status=400" in blob
    assert "https://push.example" in blob
    assert "for details" in blob, "non-URL body text must stay readable"
    for token in ("/abc", "ENDPOINTSECRET", "SECRET", "TOPSECRET",
                  "token=", "user:"):
        assert token not in blob, (token, blob)


def test_push_error_non_url_body_is_untouched(caplog):
    body = "ordinary upstream text, no link"
    records = _push_error_records(caplog, body)
    blob = "\n".join(_record_text(r) for r in records)
    assert f"body={body}" in blob, blob


# ── PII in formatting args: the filter, not each sink, owns the rule ────────
#
# These sinks pass an upstream body or origin as a ``%s`` argument and only
# applied ``scrub_urls``. A provider that echoes an Authorization header (or a
# client that puts a key shape in Origin) therefore left the token in the
# record. The one log filter now scrubs every string message/arg.

BEARER_JWT = "eyJhbGciOiJFUzI1NiJ9.eyJhdWQiOiJ4In0.c2ln"
BEARER = f"Bearer {BEARER_JWT}"
ANTHROPIC_KEY = "sk-ant-SECRETVALUE1234567890"


def test_push_error_body_token_is_pii_scrubbed(caplog):
    """A push response body can echo the Authorization header it rejected."""
    records = _push_error_records(
        caplog, f"bad request: Authorization: {BEARER}")
    blob = "\n".join(_record_text(r) for r in records)
    assert "Push failed" in blob and "status=400" in blob
    assert BEARER_JWT not in blob, blob
    assert "Bearer ****" in blob, blob
    assert "bad request" in blob, "non-token body text stays readable"


def test_webhook_error_body_token_is_pii_scrubbed(caplog, monkeypatch):
    """A webhook 4xx body is external text with the same token risk."""
    client = _FakeClient(
        status_code=400,
        body=f'{{"error":"bad Authorization: {BEARER}"}}'.encode())
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    messages = _webhook_messages(caplog, client)
    blob = "\n".join(messages)
    assert "returned 400" in blob
    assert BEARER_JWT not in blob, blob
    assert "Bearer ****" in blob, blob


def test_ws_forbidden_origin_token_is_pii_scrubbed(caplog, monkeypatch):
    """A non-URL Origin is not a capability but can still be a leaked key."""
    class _TokenOriginWS:
        def __init__(self):
            self.headers = {"origin": ANTHROPIC_KEY}
            self.client = types.SimpleNamespace(host="203.0.113.9")
            self.closed = []

        async def accept(self):
            pass

        async def close(self, code=None, reason=None):
            self.closed.append((code, reason))

    monkeypatch.setattr(websocket, "is_allowed_origin", lambda origin: False)
    ws = _TokenOriginWS()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        asyncio.run(websocket.websocket_endpoint(ws))

    assert ws.closed == [(4403, "forbidden origin")]
    blob = "\n".join(_record_text(r) for r in caplog.records)
    assert "forbidden origin" in blob
    assert ANTHROPIC_KEY not in blob, blob
    assert "sk-ant-****" in blob, blob


def test_client_error_report_tokens_are_pii_scrubbed(caplog, monkeypatch):
    """This also closes the accepted /api/client-error residual from round 29."""
    monkeypatch.setattr(routes, "_client_error_times", {})
    body = ClientErrorBody(
        message=f"boom {ANTHROPIC_KEY} and {BEARER}",
        stack=f"at handler ({BEARER})",
        type="error",
        url="/app.js",
        ua=f"UA {ANTHROPIC_KEY}",
    )

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        response = asyncio.run(routes.handle_client_error(_ClientRequest(), body))

    assert response.status_code == 200
    blob = "\n".join(_record_text(r) for r in caplog.records)
    assert "[CLIENT]" in blob
    assert ANTHROPIC_KEY not in blob, blob
    assert BEARER_JWT not in blob, blob
    assert "sk-ant-****" in blob and "Bearer ****" in blob, blob


# ── the remaining external sinks: one URL rule at every owner ──────────────
#
# The webhook and push-delivery sinks were fixed first. This block covers the
# other places where provider/client/subprocess text reaches a log line, and
# the logging-layer choke point for exception tracebacks.

def _blob(records) -> str:
    return "\n".join(_record_text(record) for record in records)


def _assert_no_capability(blob: str, *, host: str = "hooks.example.test") -> None:
    assert host in blob, blob
    for token in LEAK_PARTS:
        assert token not in blob, (token, blob)


def test_log_error_scrubs_urls_in_the_message_and_traceback(caplog):
    """``log_error`` is the systemic R1: str(exc) lives inside the traceback."""
    err = httpx.ConnectError(f"failed to connect to {CAPABILITY_URL}")
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        st.log_error(f"background task failed for {CAPABILITY_URL}", err)

    record = caplog.records[-1]
    assert record.exc_info is not None, "the structured traceback must survive"
    blob = _record_text(record)
    assert "background task failed" in blob
    assert "ConnectError" in blob
    _assert_no_capability(blob)
    # The formatter path (what a handler actually emits) uses exc_text too.
    assert "https://hooks.example.test" in caplog.text
    for token in LEAK_PARTS:
        assert token not in caplog.text, (token, caplog.text)


def test_push_test_response_body_url_is_scrubbed(caplog, monkeypatch):
    """The success path of /api/push/test logged the upstream body raw."""
    class _Response:
        status_code = 200
        text = f"ok {PUSH_BODY_URL} done"

    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_routes.db_push, "get_push_sub_on_write",
                        lambda endpoint: {"endpoint": endpoint})
    monkeypatch.setattr(st, "webpush", lambda **kwargs: _Response(), raising=False)
    monkeypatch.setattr(push_routes, "_push_test_times", {})
    monkeypatch.setattr(st.c, "notif_rate_limit_push_test", 100)

    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        response = asyncio.run(push_routes.handle_push_test(
            None, PushTestBody(
                endpoint="https://fcm.googleapis.com/fcm/send/ENDPOINTSECRET")))

    assert response.status_code == 200
    blob = _blob(caplog.records)
    assert "Push test response" in blob
    assert "status=200" in blob
    assert "https://push.example" in blob
    assert "done" in blob, "non-URL body text stays readable"
    for token in ("/abc", "ENDPOINTSECRET", "SECRET", "TOPSECRET", "token=", "user:"):
        assert token not in blob, (token, blob)


class _RejectWS:
    def __init__(self):
        self.headers = {"origin": CAPABILITY_URL}
        self.client = types.SimpleNamespace(host="203.0.113.9")
        self.closed = []

    async def accept(self):
        pass

    async def close(self, code=None, reason=None):
        self.closed.append((code, reason))


def test_ws_forbidden_origin_url_is_scrubbed(caplog, monkeypatch):
    """An Origin header is a URL; only its identity belongs in the log."""
    monkeypatch.setattr(websocket, "is_allowed_origin", lambda origin: False)
    ws = _RejectWS()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        asyncio.run(websocket.websocket_endpoint(ws))

    assert ws.closed == [(4403, "forbidden origin")]
    blob = _blob(caplog.records)
    assert "forbidden origin" in blob
    _assert_no_capability(blob)


class _ClientRequest:
    client = types.SimpleNamespace(host="203.0.113.9")


def test_client_error_report_urls_are_scrubbed(caplog, monkeypatch):
    """Every free-text field of a client report can embed a URL."""
    monkeypatch.setattr(routes, "_client_error_times", {})
    body = ClientErrorBody(
        message=f"boom while loading {CAPABILITY_URL}",
        source=CAPABILITY_URL,
        line=10,
        col=2,
        stack=f"at handler ({CAPABILITY_URL})",
        type="error",
        url=CAPABILITY_URL,
        ua=f"UA {CAPABILITY_URL}",
    )

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        response = asyncio.run(routes.handle_client_error(_ClientRequest(), body))

    assert response.status_code == 200
    blob = _blob(caplog.records)
    assert "[CLIENT]" in blob
    assert "boom while loading" in blob
    assert "at handler" in blob
    _assert_no_capability(blob)


class _RaisingClient:
    def stream(self, *args, **kwargs):
        raise httpx.ConnectError(f"failed to connect to {CAPABILITY_URL}")


def test_stream_test_failure_url_is_scrubbed(caplog, monkeypatch):
    monkeypatch.setattr(st, "get_http_client", lambda: _RaisingClient())
    provider = {
        "api_url": "https://api.example.test/v1",
        "api_key": "test-key",
        "model_id": "model",
        "headers": {},
    }
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        result = asyncio.run(streaming.stream_test(provider, "hi"))

    assert result["success"] is False
    blob = _blob(caplog.records)
    assert "stream_test failed" in blob
    _assert_no_capability(blob)


class _RawChunkStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        # Valid JSON (so it is recorded) with no token; the URL fits inside the
        # 120-character raw-chunk diagnostic.
        yield (b'data: {"note":"' + CAPABILITY_URL.encode()
               + b'","choices":[{"delta":{}}]}\n\n')


def test_stream_no_token_log_scrubs_raw_chunk_url(caplog, monkeypatch):
    """The 'last_raw_chunks' diagnostic is provider text, URL included."""
    def handler(request):
        return httpx.Response(
            200, stream=_RawChunkStream(),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10)
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    provider = {
        "api_url": "https://api.example.test/v1",
        "api_key": "test-key",
        "model_id": "model",
        "headers": {},
    }
    try:
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            asyncio.run(streaming.stream_test(provider, "hi"))
    finally:
        asyncio.run(client.aclose())

    blob = _blob(caplog.records)
    assert "No tokens received" in blob
    _assert_no_capability(blob)


def test_run_test_exception_url_is_scrubbed(caplog, monkeypatch):
    """run_test's availability-error warning is a separate sink from streaming."""
    key = st.model_registry[0]["id"]
    st.model_cache.clear()
    st.model_cache[key] = make_cache_entry(status="online")
    monkeypatch.setattr(st, "running_tests", set())
    monkeypatch.setattr(st, "running_health", set())
    monkeypatch.setattr(st, "_shutting_down", False)
    monkeypatch.setattr(st.c, "max_retries", 0)
    monkeypatch.setattr(scheduler, "_global_gate", None)
    monkeypatch.setattr(scheduler, "_provider_gates", {})
    monkeypatch.setattr(scheduler.db, "get_resume_attempt", lambda *a, **k: 0)

    async def fake_record(*args, **kwargs):
        return 100.0, None, None, None

    monkeypatch.setattr(scheduler.db, "record_result_async", fake_record)

    def boom(*args, **kwargs):
        raise httpx.ConnectError(f"failed to connect to {CAPABILITY_URL}")

    monkeypatch.setattr(scheduler, "stream_test", boom)

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        asyncio.run(scheduler.run_test(key))

    blob = _blob(caplog.records)
    assert "Test failed for" in blob
    _assert_no_capability(blob)


def test_audit_error_keeps_only_the_origin():
    """SynBad stderr is stored and logged; its URL is a provider capability."""
    cleaned = audit._clean_audit_error(f"HTTP 401 from {CAPABILITY_URL}")
    assert cleaned == "HTTP 401 from https://hooks.example.test"
    for token in LEAK_PARTS:
        assert token not in cleaned, (token, cleaned)


def test_model_info_provider_size_log_is_scrubbed(caplog):
    """parameter_size is provider text that can be a URL-shaped value."""
    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        assert model_info._param_count_from_str(CAPABILITY_URL) == CAPABILITY_URL

    blob = _blob(caplog.records)
    assert "parameter_size" in blob
    _assert_no_capability(blob)


class _SilentWS:
    async def broadcast(self, *args, **kwargs):
        return None


def test_probe_capability_log_scrubs_metadata_url(caplog, monkeypatch):
    """served_model/engine metadata is provider text, not a URL to print."""
    key = st.model_registry[0]["id"]
    st.model_cache.clear()
    st.model_cache[key] = make_cache_entry(status="online")
    monkeypatch.setattr(st, "running_probe", set())
    monkeypatch.setattr(scheduler.db_probe, "insert_probe_result",
                        lambda *a, **k: True)
    monkeypatch.setattr(scheduler.db, "update_model_info",
                        lambda *a, **k: None)

    async def fake_probe(model_key):
        return {"success": True, "served_model": CAPABILITY_URL,
                "duration_ms": 1.0}

    monkeypatch.setattr(probe, "run_probe_test", fake_probe)
    monkeypatch.setattr(scheduler, "ws_mgr", _SilentWS())

    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(scheduler._run_probe_managed(key))

    blob = _blob(caplog.records)
    assert "Probe " in blob
    assert "served_model=" in blob
    _assert_no_capability(blob)


def test_webhook_configured_name_with_url_is_scrubbed(caplog, monkeypatch):
    """A configured webhook name is free text and can embed a URL too."""
    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(status_code=200))
    with caplog.at_level(logging.INFO, logger="modelwatcher"):
        asyncio.run(notifications.send_webhook(
            {"url": WEBHOOK_URL, "name": CAPABILITY_URL}, {"x": 1}))

    blob = _blob(caplog.records)
    assert "delivered" in blob
    _assert_no_capability(blob)


def test_model_info_created_at_log_is_scrubbed(caplog, monkeypatch):
    """HuggingFace createdAt is provider text and can be URL-shaped."""
    class _Response:
        status_code = 200
        text = ""

        def json(self):
            return {"id": "org/model", "createdAt": CAPABILITY_URL,
                    "siblings": []}

    class _Missing:
        status_code = 404
        text = ""

        def json(self):
            return {}

    async def fake_get(client, url, timeout, **kwargs):
        if url == model_info._hf_url(model_info._HF_MODEL_PATH, model_id="org/model"):
            return _Response()
        return _Missing()

    monkeypatch.setattr(model_info, "_metadata_get", fake_get)
    monkeypatch.setattr(st, "get_http_client", lambda: object())

    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        asyncio.run(model_info._fetch_hf_model("org/model", 5))

    blob = _blob(caplog.records)
    assert "createdAt" in blob
    _assert_no_capability(blob)


class _BoomBatcher(batch.PeriodicBatcher):
    async def flush(self):
        raise httpx.ConnectError(f"failed to connect to {CAPABILITY_URL}")


def test_batch_loop_error_traceback_is_scrubbed(caplog):
    """The batcher used to put str(e) in the message, bypassing exc_text."""
    async def run():
        batcher = _BoomBatcher(0.01)
        batcher.start()
        await asyncio.sleep(0.05)
        batcher._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await batcher._task

    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        asyncio.run(run())

    blob = _blob(caplog.records)
    assert "loop error" in blob
    assert "ConnectError" in blob
    _assert_no_capability(blob)


# ── R5-3: a separator in provider text cannot forge a traceback line ────────
# ``_ScrubExceptionUrls`` used str.splitlines(), which also breaks on U+2028,
# U+2029, vertical tab, form feed, NEL, carriage return and the C0 separators.
# Each became a real newline before single_line() ran, so a provider string
# could publish a second log line. The filter now splits on the record
# boundary ("\n") only; every other separator reaches single_line() as content.

_FORGED_SEPARATORS = ("\u2028", "\u2029", "\v", "\f", "\x85", "\r", "\x1c")


@pytest.mark.parametrize("sep", _FORGED_SEPARATORS)
def test_traceback_separators_cannot_forge_a_line(caplog, sep):
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        try:
            raise RuntimeError(f"x{sep}FORGED model=x")
        except RuntimeError as exc:
            st.log_error("probe", exc)

    record = next(r for r in caplog.records if r.exc_text)
    assert not any(line.startswith("FORGED") for line in record.exc_text.split("\n"))
    # Dropped as a separator, not as content: the marker still explains itself.
    assert "FORGED" in record.exc_text
    # The formatter publishes exc_text verbatim, so it cannot forge either.
    assert not any(
        line.startswith("FORGED") for line in logging.Formatter().format(record).split("\n"))


def test_traceback_shape_is_unchanged_for_normal_separators(caplog):
    """Plain, chained, multi-line, and URL-scrubbed tracebacks keep their shape."""
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        try:
            try:
                raise ValueError(f"inner {CAPABILITY_URL}")
            except ValueError as inner:
                raise RuntimeError("outer boom") from inner
        except RuntimeError as exc:
            raw = "".join(traceback.format_exception(*sys.exc_info()))
            st.log_error("probe", exc)

    record = next(r for r in caplog.records if r.exc_text)
    lines = record.exc_text.split("\n")
    # One record boundary per LF: format_exception's trailing LF is the only
    # element dropped, exactly like the shipped splitlines() rendering.
    assert len(lines) == len(raw.split("\n")) - 1
    assert lines[0] == "Traceback (most recent call last):"
    assert any("The above exception was the direct cause" in line for line in lines)
    assert any("ValueError: inner" in line for line in lines)
    assert lines[-1] == "RuntimeError: outer boom"
    _assert_no_capability(record.exc_text)
    assert "https://hooks.example.test" in record.exc_text


def test_form_feed_in_a_message_stays_one_line(caplog):
    """splitlines() used to cut the final 'RuntimeError: bo/om' line in half."""
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        try:
            exec(compile("raise RuntimeError('bo\\fom')", "<probe>", "exec"))
        except RuntimeError as exc:
            st.log_error("probe", exc)

    record = next(r for r in caplog.records if r.exc_text)
    assert record.exc_text.split("\n")[-1] == "RuntimeError: boom"
    assert not any(line == "om" for line in record.exc_text.split("\n"))
