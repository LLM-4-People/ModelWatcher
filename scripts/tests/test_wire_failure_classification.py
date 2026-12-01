"""A peer that breaks the connection is a provider failure, not a code bug.

``security._MODEL_AVAILABILITY_EXCEPTIONS`` is the shared vocabulary that
decides whether a stream exception becomes a durable failure record or is
re-raised as an internal bug. It was missing the httpx wire failures, so a
provider that closed the connection mid-body raised out of ``stream_test``:
``run_test`` dropped the test, no row/retry/status change/alert happened, and
the model stayed "online".

The same vocabulary must keep our own request-construction bug internal:
``httpx.LocalProtocolError`` means this code built an invalid request.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

import backend.scheduler as sch
import backend.state as st
import backend.streaming as streaming
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.security import (
    _KNOWN_EXCEPTION_MESSAGES,
    _MODEL_AVAILABILITY_EXCEPTIONS,
    format_api_error,
    is_internal_error,
    safe_internal_error,
)

PROVIDER = {"name": "Mock", "api_url": "https://mock.invalid/v1",
            "api_key": "k", "model_id": "mock-model"}

WIRE_FAILURES = {
    "RemoteProtocolError": "Connection closed",
    "ReadError": "Connection reset",
    "WriteError": "Connection failed",
    "NetworkError": "Network error",
    "CloseError": "Connection closed",
    "ProxyError": "Proxy connection failed",
    "ProtocolError": "Protocol error",
    # Not a TransportError in httpx, but the same class of failure: the body
    # arrived and this client cannot decode it.
    "DecodingError": "Malformed response",
}

# The two httpx transport classes that describe *our* side of the exchange:
# a request this code built wrong, or a scheme this configuration cannot speak.
# They must stay internal so a provider is never blamed for our bug.
INTERNAL_TRANSPORT_ERRORS = frozenset({"LocalProtocolError", "UnsupportedProtocol"})


def _exported_transport_errors() -> dict[str, type]:
    """Every ``httpx.TransportError`` subclass the installed package exports.

    Derived from the installed hierarchy, not a hardcoded list: an httpx
    release that adds a transport class makes the contract test fail instead of
    silently classifying that failure as an internal code bug.
    """
    found: dict[str, type] = {}
    stack = [httpx.TransportError]
    while stack:
        for subclass in stack.pop().__subclasses__():
            if not subclass.__module__.startswith("httpx"):
                continue
            if getattr(httpx, subclass.__name__, None) is not subclass:
                continue
            found[subclass.__name__] = subclass
            stack.append(subclass)
    return found


@pytest.fixture(autouse=True)
def _configured():
    """Populate ``c`` from the suite's temporary config copies."""
    reload_config()


@pytest.mark.parametrize(("name", "message"), WIRE_FAILURES.items())
def test_httpx_wire_failures_are_provider_failures(name, message):
    exc = getattr(httpx, name)("peer broke the connection")
    assert is_internal_error(exc) is False, (
        f"{name} is a wire failure; classifying it internal drops the test")
    assert safe_internal_error(exc) == message


def test_every_exported_httpx_transport_error_is_classified():
    """The vocabulary covers the installed hierarchy, not a remembered list."""
    exported = _exported_transport_errors()
    for expected in ("RemoteProtocolError", "ReadError", "WriteError",
                     "NetworkError", "CloseError", "ProxyError",
                     "ProtocolError", "TimeoutException"):
        assert expected in exported, (
            f"the derivation missed {expected}; it must see the real hierarchy")
    unclassified = sorted(
        name for name in exported
        if name not in _MODEL_AVAILABILITY_EXCEPTIONS
        and name not in INTERNAL_TRANSPORT_ERRORS)
    assert not unclassified, (
        "these httpx transport failures would be classified as internal code "
        f"bugs and drop their result row: {unclassified}")
    overlap = sorted(INTERNAL_TRANSPORT_ERRORS & _MODEL_AVAILABILITY_EXCEPTIONS)
    assert not overlap, f"explicitly-internal classes listed as availability: {overlap}"


def test_local_protocol_and_unsupported_protocol_stay_internal():
    """Our own malformed request or unsupported scheme is a code/config bug."""
    for cls in (httpx.LocalProtocolError, httpx.UnsupportedProtocol):
        exc = cls("bad request line")
        assert is_internal_error(exc) is True, cls.__name__
        assert safe_internal_error(exc) == "Internal error"


def test_provider_protocol_error_is_a_provider_failure():
    exc = streaming.ProviderProtocolError("malformed choices")
    assert is_internal_error(exc) is False
    assert safe_internal_error(exc) == "Malformed response"


def test_every_availability_exception_has_a_public_message():
    """The frozenset and its message map stay one closed vocabulary."""
    missing = sorted(name for name in _MODEL_AVAILABILITY_EXCEPTIONS
                     if name not in _KNOWN_EXCEPTION_MESSAGES)
    assert not missing, f"availability exceptions without a safe message: {missing}"
    for name in _MODEL_AVAILABILITY_EXCEPTIONS:
        synthetic = type(name, (Exception,), {})("boom")
        assert is_internal_error(synthetic) is False, name
        assert safe_internal_error(synthetic) != "Internal error", name


# json.loads recurses per nesting level, so this body raises RecursionError
# from the parser rather than JSONDecodeError.
DEEP_JSON_BODY = "[" * 50_000 + "]" * 50_000


@pytest.mark.parametrize(("status", "expected"), [
    (400, "HTTP 400: Bad request"),
    (200, "HTTP 200: Request error"),
    (500, "HTTP 500: Internal server error"),
])
def test_deeply_nested_error_body_is_a_malformed_body(status, expected, caplog):
    """A body the parser cannot read is the provider's failure, not our crash.

    Left uncaught, the RecursionError escaped ``format_api_error`` and was
    classified as an internal error, dropping the failure record. It must take
    the same status-code fallback as any other malformed body and no provider
    text may reach the returned message.
    """
    body = DEEP_JSON_BODY + "SECRET-MARKER"
    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        message, trace = format_api_error(status, body)
    assert message == expected
    assert trace is None
    assert "SECRET-MARKER" not in message and "[" not in message
    assert any("Unparseable API error body" in record.getMessage()
               for record in caplog.records)


class _SseThenBroken(httpx.AsyncByteStream):
    """The response started, delivered a non-token chunk, then the peer reset."""

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{}}]}\n\n'
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body")


def _broken_client() -> httpx.AsyncClient:
    def handler(request):
        return httpx.Response(200, stream=_SseThenBroken(),
                              headers={"content-type": "text/event-stream"})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10)


def test_remote_protocol_error_mid_body_is_a_durable_failure(monkeypatch):
    client = _broken_client()
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    try:
        result = asyncio.run(streaming.stream_test(dict(PROVIDER), "hi"))
    finally:
        asyncio.run(client.aclose())
    assert result["available"] is False
    assert result["success"] is False
    assert result["error"] == "Connection closed", (
        "the stored failure must be the safe provider message, not 'Internal error'")


def test_run_test_persists_one_error_row_for_a_wire_failure(fresh_db, monkeypatch):
    """The end-to-end requirement: one durable row and status "error"."""
    key = st.model_registry[0]["id"]
    client = _broken_client()
    saved_cache = dict(st.model_cache)
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    monkeypatch.setattr(st.c, "max_retries", 0)
    monkeypatch.setattr(st, "_shutting_down", False)
    monkeypatch.setattr(st, "running_tests", set())
    monkeypatch.setattr(st, "running_health", set())
    monkeypatch.setattr(sch, "_global_gate", None)
    monkeypatch.setattr(sch, "_provider_gates", {})
    # Mutate the shared dict in place: db/metrics bind the object at import, so
    # rebinding the name would split the cache in two.
    st.model_cache.clear()
    st.model_cache[key] = make_cache_entry(status="online")
    try:
        result = asyncio.run(sch.run_test(key))
        history = fresh_db.get_model_history(key, 10)
        status = st.model_cache[key]["status"]
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved_cache)
        asyncio.run(client.aclose())

    assert result["error"] == "Connection closed", result
    assert result["available"] is False
    assert len(history) == 1, f"expected exactly one durable row, got {len(history)}"
    row = history[0]
    assert row["test_type"] == st.TEST_BENCHMARK
    assert row["available"] is False
    assert row["success"] is False
    assert row["error"] == "Connection closed"
    assert status == "error"
