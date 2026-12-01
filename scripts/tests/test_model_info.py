"""Logging discipline for expected external metadata failures.

A wrong-name certificate, a DNS blip, a closed connection, or the metadata
budget expiring is an environment condition, not a defect in this process. One
enrichment pass can try hundreds of URLs (64 models x 12 HuggingFace candidates,
plus every provider's listing), and every one of them used to print a full
traceback at ERROR. These tests drive the real funnel with a fake transport, so
the classification table, the one-WARNING-per-request rule, the no-traceback
rule, the candidate loop continuing, and the origin-only redaction are exercised
as code.
"""
import asyncio
import logging
import ssl

import httpx
import pytest

from backend import model_info

LOG = logging.getLogger("modelwatcher")

# The exact shape the host produced on the production container.
TLS_MESSAGE = (
    "CERTIFICATE_VERIFY_FAILED: certificate verify failed: Hostname mismatch, "
    "certificate is not valid for 'huggingface.co'"
)

HF_URL = "https://huggingface.co/api/models/org/model?key=SECRET123"
OTHER_URL = "https://api.example.test/v1/models"


class _FakeClient:
    """The two httpx.AsyncClient calls ``_metadata_request`` makes, no network."""

    max_redirects = 20

    def __init__(self, handler):
        self._handler = handler
        self.requests: list[str] = []

    def build_request(self, method, url, **kwargs):
        request = httpx.Request(method, url)
        self.requests.append(str(request.url))
        return request

    async def send(self, request, **kwargs):
        return await self._handler(request)


async def _fail_connect(request):
    raise httpx.ConnectError(TLS_MESSAGE, request=request)


def _raise(exc_class, request):
    """Raise ``exc_class`` the way the class's constructor requires."""
    if issubclass(exc_class, httpx.HTTPError):
        return exc_class(TLS_MESSAGE, request=request)
    return exc_class(TLS_MESSAGE)


def _records(caplog, *, level=None):
    return [
        record for record in caplog.records
        if record.name == LOG.name and (level is None or record.levelno == level)
    ]


@pytest.fixture(autouse=True)
def _isolated_state():
    """No pass may leak between tests; the HF caches are process-wide."""
    assert model_info._metadata_failed_origins.get() is None
    model_info.clear_hf_cache()
    yield
    model_info._metadata_failed_origins.set(None)
    model_info.clear_hf_cache()


# ── One WARNING per failed request, never a traceback ──────────────────────
#
# The table is the contract: every class here means "this endpoint/host is
# unreachable right now". A fake transport raises it through the real funnel;
# the funnel prints one line and propagates the original exception, so the
# caller's fallback still runs.

_CLASSIFIED = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    ssl.SSLCertVerificationError,
)


@pytest.mark.parametrize("exc_class", _CLASSIFIED, ids=lambda c: c.__name__)
def test_a_classified_failure_is_one_warning_without_a_traceback(exc_class, caplog):
    async def handler(request):
        raise _raise(exc_class, request)

    client = _FakeClient(handler)

    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        result = asyncio.run(
            model_info._fetch_list_endpoint(client, HF_URL, {}, 5))

    assert result == []
    records = _records(caplog)
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in records]
    message = warnings[0].getMessage()
    # Origin, not path/query: the query here is a credential-shaped string.
    assert "https://huggingface.co" in message, message
    assert "/api/models" not in message and "SECRET123" not in message, message
    assert exc_class.__name__ in message, message
    assert "model list" in message, message
    assert [r for r in records if r.levelno >= logging.ERROR] == []
    assert all(r.exc_info is None for r in records), "an expected failure got a traceback"


def test_metadata_request_is_self_contained_and_warns_directly(caplog):
    """The real funnel entrypoint must resolve every symbol it references.

    Regression for a live partial save: ``_metadata_host()`` was deleted from
    the module while ``_metadata_request()`` still called it, so import
    succeeded and every metadata fetch raised ``NameError`` at call time. This
    calls the real function directly (no monkeypatched helper) through a fake
    transport, so a missing module-level reference surfaces here immediately.
    """
    client = _FakeClient(_fail_connect)

    with caplog.at_level(logging.DEBUG, logger=LOG.name), pytest.raises(httpx.ConnectError):
        asyncio.run(model_info._metadata_request(
            client, "GET", HF_URL, 5, kind="model list"))

    records = _records(caplog)
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in records]
    message = warnings[0].getMessage()
    assert "https://huggingface.co" in message, message
    assert "model list request failed (ConnectError)" in message, message
    assert all(r.exc_info is None for r in records)
    assert [r for r in records if r.levelno >= logging.ERROR] == []


def test_every_failed_request_gets_its_own_line_and_nothing_is_retried(caplog):
    """No dedup, no breaker: three attempts produce three lines and three sends."""
    client = _FakeClient(_fail_connect)

    async def scenario():
        for _ in range(3):
            assert await model_info._fetch_list_endpoint(client, HF_URL, {}, 5) == []

    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        asyncio.run(scenario())

    warnings = [r.getMessage() for r in _records(caplog, level=logging.WARNING)]
    assert len(warnings) == 3, warnings
    assert len(client.requests) == 3, "a failed request was retried or skipped"
    assert len(set(warnings)) == 1, "the same request produced different lines"


def test_the_budget_timeout_is_one_warning_and_closes_the_response(caplog):
    """A drip under the whole-call budget is environmental: one line, no traceback."""
    response = _SlowResponse()

    async def handler(request):
        return response

    client = _FakeClient(handler)

    with caplog.at_level(logging.DEBUG, logger=LOG.name), \
            pytest.raises(TimeoutError):
        asyncio.run(
            model_info._metadata_get(client, OTHER_URL, 0.05, kind="model list"))

    assert response.closed, "the timed-out response was not closed"
    records = _records(caplog)
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in records]
    message = warnings[0].getMessage()
    assert "https://api.example.test" in message, message
    assert "TimeoutError" in message, message
    assert "request budget" in message, message
    assert all(r.exc_info is None for r in records)
    assert [r for r in records if r.levelno >= logging.ERROR] == []


class _SlowResponse:
    """A stream that never yields before the budget expires, and records closing."""

    status_code = 200
    has_redirect_location = False

    def __init__(self):
        self.closed = False
        self.headers: dict[str, str] = {}

    async def aiter_bytes(self):
        await asyncio.sleep(30)
        yield b"x"

    async def aclose(self):
        self.closed = True


def test_a_programming_error_keeps_its_error_traceback(caplog):
    """An exception outside the table is a defect, not an environmental condition."""

    async def handler(request):
        raise RuntimeError("metadata bug")

    client = _FakeClient(handler)

    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert asyncio.run(
            model_info._fetch_list_endpoint(client, OTHER_URL, {}, 5)) == []

    records = _records(caplog)
    errors = [r for r in records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, [r.getMessage() for r in records]
    assert "list endpoint fetch failed" in errors[0].getMessage()
    assert errors[0].exc_info, "an internal error lost its traceback"
    assert errors[0].exc_info[1].__class__ is RuntimeError
    assert [r for r in records if r.levelno == logging.WARNING] == []


def test_the_warning_never_carries_the_path_or_a_query_credential(caplog):
    """A provider key can ride in ``?key=``; only the origin may reach a log line."""
    url = "https://api.example.test/v1/models?key=secret"

    async def handler(request):
        # The upstream message itself echoes the full URL, path and key included.
        raise httpx.ConnectError(f"cannot reach {url}", request=request)

    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert asyncio.run(
            model_info._fetch_list_endpoint(_FakeClient(handler), url, {}, 5)) == []

    warnings = [r.getMessage() for r in _records(caplog, level=logging.WARNING)]
    assert len(warnings) == 1, warnings
    message = warnings[0]
    assert "https://api.example.test" in message, message
    assert "key=secret" not in message, message
    assert "/v1/models" not in message, message


# ── The candidate loop continues after a failure ───────────────────────────


def test_two_failed_candidates_then_a_success_return_the_value(monkeypatch, caplog):
    """A model with several candidate ids tries the next one; no abort, no retry."""
    sent = {"n": 0}

    async def handler(request):
        sent["n"] += 1
        if sent["n"] <= 2:
            raise httpx.ConnectError(TLS_MESSAGE, request=request)
        return httpx.Response(
            200, json={"id": "probe-org/probe", "siblings": []}, request=request)

    client = _FakeClient(handler)
    monkeypatch.setattr(model_info.st, "get_http_client", lambda: client)
    monkeypatch.setattr(model_info.st.c, "http_connect_timeout", 5, raising=False)

    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        result = asyncio.run(
            model_info._fetch_hf_for_model("probe-org/probe-model-v1", 5.0))

    assert result is not None, "the candidate loop aborted after a transport failure"
    assert result["owner"] == "probe-org"
    warnings = [r.getMessage() for r in _records(caplog, level=logging.WARNING)]
    assert len(warnings) == 2, warnings
    assert all("HF model request failed" in w for w in warnings), warnings
    assert [r for r in _records(caplog) if r.levelno >= logging.ERROR] == []
    assert sent["n"] >= 3, "the successful candidate was never attempted"


# ── Adjacent expected failures keep their own shape ────────────────────────


def test_an_undecodable_body_is_one_warning_not_an_error(caplog):
    """A malformed 200 is the peer's fault: one line, no ERROR traceback."""

    async def handler(request):
        return httpx.Response(200, content=b"{not json", request=request)

    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert asyncio.run(
            model_info._fetch_list_endpoint(_FakeClient(handler), HF_URL, {}, 5)) == []

    records = _records(caplog)
    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, [r.getMessage() for r in records]
    message = warnings[0].getMessage()
    assert "JSONDecodeError" in message and "model list" in message, message
    assert "https://huggingface.co" in message, message
    assert all(r.exc_info is None for r in records)
    assert [r for r in records if r.levelno >= logging.ERROR] == []


def test_a_transport_failure_is_not_remembered_as_missing_metadata(monkeypatch):
    """A network failure says nothing about the model: no negative cache entry."""
    client = _FakeClient(_fail_connect)
    monkeypatch.setattr(model_info.st, "get_http_client", lambda: client)
    monkeypatch.setattr(model_info.st.c, "http_connect_timeout", 5, raising=False)

    async def scenario():
        with model_info._metadata_pass():
            return await model_info._fetch_hf_for_model("org/a-model-name-v1", 5.0)

    assert asyncio.run(scenario()) is None
    assert model_info._hf_miss_cache == {}, (
        "a transport failure was remembered as 'this model has no metadata'")
