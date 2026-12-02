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
import copy
import json
import logging
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from backend import model_info

LOG = logging.getLogger("modelwatcher")
BACKEND = Path(__file__).resolve().parents[2] / "backend"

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


# ── R8-06: one owner for the HuggingFace base URL ──────────────────────────
#
# Five literals used to name the host: three module constants plus two inline
# URLs added later. A mirror, an enterprise endpoint, or a test server would
# have updated the constants and silently left the config/tokenizer fetches
# pointed at the public host. `_HF_BASE` is now the only literal; every
# endpoint is `_hf_url(<path template>)`, resolved at call time.


def test_the_huggingface_host_has_exactly_one_owner():
    """The host literal appears once, on `_HF_BASE`; paths carry no scheme."""
    offenders = [
        f"{path.name}:{line.strip()}"
        for path in sorted(BACKEND.glob("*.py"))
        if path.name != "model_info.py"
        for line in path.read_text(encoding="utf-8").splitlines()
        if "huggingface.co" in line
    ]
    assert not offenders, f"a second HuggingFace host literal: {offenders}"

    host_lines = [
        line.strip()
        for line in (BACKEND / "model_info.py").read_text(encoding="utf-8").splitlines()
        if "huggingface.co" in line
    ]
    assert host_lines == ['_HF_BASE = "https://huggingface.co"'], host_lines

    for template in (
        model_info._HF_SEARCH_PATH,
        model_info._HF_MODEL_PATH,
        model_info._HF_RAW_PATH,
    ):
        assert "://" not in template, template
    assert model_info._hf_url(model_info._HF_MODEL_PATH, model_id="org/model") == (
        "https://huggingface.co/api/models/org/model"
    )


class _HFHandler(BaseHTTPRequestHandler):
    """Serve the five HuggingFace endpoints the metadata pass reads."""

    def do_GET(self):
        self.server.requests.append(self.path)
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/api/models":
            body = [{"id": "fake/model"}]
        elif path == "/api/models/fake/model":
            body = {
                "id": "fake/model",
                "author": "fake",
                "card_data": {"license": "mit"},
                "siblings": [{"rfilename": "config.json"}],
            }
        elif path == "/fake/model/raw/main/config.json":
            body = {"max_position_embeddings": 8192}
        elif path == "/fake/model/raw/main/tokenizer_config.json":
            body = {"tokenizer_class": "LlamaTokenizer"}
        elif path == "/fake/model/raw/main/README.md":
            payload = b"---\nlicense: mit\n---\nA fake model for the test server."
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        else:
            self.send_response(404)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def test_every_huggingface_request_targets_the_single_base(monkeypatch):
    """Search, detail, README, config, and tokenizer all follow `_HF_BASE`."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HFHandler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(model_info, "_HF_BASE", base)

    async def scenario():
        async with httpx.AsyncClient(trust_env=False) as client:
            monkeypatch.setattr(model_info.st, "get_http_client", lambda: client)
            direct = await model_info._fetch_hf_for_model("fake/model", 5.0)
            model_info.clear_hf_cache()
            searched = await model_info._fetch_hf_for_model("fake-model", 5.0)
            return direct, searched

    try:
        direct, searched = asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert direct and direct.get("context_window") == 8192, direct
    assert direct.get("tokenizer") == "LlamaTokenizer", direct
    assert direct.get("license") == "mit", direct
    assert searched and searched.get("license") == "mit", searched

    paths = [urlsplit(path).path for path in server.requests]
    for expected in (
        "/api/models",                                  # search
        "/api/models/fake/model",                       # model detail
        "/fake/model/raw/main/config.json",             # config
        "/fake/model/raw/main/tokenizer_config.json",   # tokenizer
        "/fake/model/raw/main/README.md",               # README
    ):
        assert expected in paths, (expected, sorted(set(paths)))
    search_request = next(path for path in server.requests if urlsplit(path).path == "/api/models")
    assert "search=fake-model" in search_request, search_request
    assert all(path.startswith(("/api/models", "/fake/model/raw/main/"))
               for path in paths), sorted(set(paths))


# ── A models.yaml metadata override outranks every fetch path ──────────────


def test_an_explicit_metadata_override_outranks_a_provider_refresh(fresh_db, monkeypatch):
    """The registry entry is the sole authority at the published projection.

    ``model_info`` is the observation store. A ``models.yaml`` metadata value
    is never written into it, and an authoritative provider write for a declared
    key is refused: the durable row keeps what the provider/probe observed while
    ``stats.build_model_info_summary``/``build_model_info_detail`` overlay the
    declaration after the probe merge. A key the model does not declare still
    accepts fetched data.
    """
    from backend import models, stats
    from backend import state as st

    doc = {"providers": [{
        "name": "P",
        "api_url": "https://p.invalid/v1",
        "models": [
            {"id": "pinned", "supports_vision": False, "context_window": 1234},
            {"id": "free"},
        ],
    }]}
    saved_cfg = copy.deepcopy(st.models_cfg)
    saved_registry = copy.deepcopy(st.model_registry)
    saved_cache = copy.deepcopy(st.model_info_cache)
    try:
        # The observation an earlier fetch recorded before the declaration
        # existed. The writer refuses a declared key, so seed it first.
        fresh_db.update_model_info(
            "P::pinned", {"supports_vision": 1, "description": "observed"},
            overwrite=True,
        )

        st.models_cfg.clear()
        st.models_cfg.update(copy.deepcopy(doc))
        registry = models.build_model_registry()
        st.model_registry.clear()
        st.model_registry.extend(registry)
        models._rebuild_registry_index()
        models._rebuild_provider_index()
        st.model_info_cache.clear()
        st.model_info_cache.update(fresh_db.load_all_model_info())

        fetched = {
            "pinned": {"description": "pinned", "supports_vision": True,
                       "supports_tools": True, "context_window": 64000},
            "free": {"description": "free", "supports_vision": True,
                     "supports_tools": True, "context_window": 64000},
        }

        async def fake_fetch(_provider_name, _provider_cfg):
            return fetched

        async def no_enrich(_entries, _fields):
            return 0

        async def no_share(_entries):
            return 0

        monkeypatch.setattr(model_info, "fetch_provider_models", fake_fetch)
        monkeypatch.setattr(model_info, "_enrich_hf", no_enrich)
        monkeypatch.setattr(model_info, "_share_hf_descriptions", no_share)
        asyncio.run(model_info.fetch_all_model_info())

        info = fresh_db.load_all_model_info()
        pinned = info["P::pinned"]
        # The declaration is config, not an observation: the row keeps what the
        # provider observed (1, no context_window) and gains the undeclared
        # fields from this fetch.
        assert pinned["supports_vision"] == 1, pinned
        assert "context_window" not in pinned, pinned
        assert pinned["supports_tools"] == 1, pinned
        free = info["P::free"]
        assert free["supports_vision"] == 1, free
        assert free["context_window"] == 64000, free

        # The in-memory cache mirrors the row; it is not an effective view.
        assert st.model_info_cache["P::pinned"]["supports_vision"] == 1
        assert "context_window" not in st.model_info_cache["P::pinned"]

        # The published projection applies the declaration last.
        summary = stats.build_model_info_summary()["P::pinned"]
        assert summary["supports_vision"] is False, summary
        assert summary["context_window"] == 1234, summary
        assert summary["supports_tools"] is True, summary
        detail = stats.build_model_info_detail("P::pinned")
        assert detail["supports_vision"] is False, detail
        assert detail["context_window"] == 1234, detail

        # A HuggingFace fill-only write cannot replace the declaration either;
        # the undeclared field lands, the owned one is refused.
        wrote = asyncio.run(model_info._write_model_info_guarded(
            "P::pinned", {"license": "apache-2.0", "supports_vision": True}, overwrite=False))
        assert wrote is True
        pinned = fresh_db.load_all_model_info()["P::pinned"]
        assert pinned["supports_vision"] == 1, pinned
        assert pinned["license"] == "apache-2.0", pinned
        assert pinned["description"] == "pinned", pinned
        assert st.model_info_cache["P::pinned"]["supports_vision"] == 1
    finally:
        st.models_cfg.clear()
        st.models_cfg.update(saved_cfg)
        st.model_registry.clear()
        st.model_registry.extend(saved_registry)
        st.model_info_cache.clear()
        st.model_info_cache.update(saved_cache)
        models._rebuild_registry_index()
        models._rebuild_provider_index()


def test_the_probe_writer_mirrors_the_stored_row(fresh_db, monkeypatch):
    """A probe observation goes through the one persist+mirror helper.

    ``scheduler._run_probe_managed`` used to write ``db.update_model_info`` and
    then stamp the raw ``info_updates`` into ``model_info_cache``, so the cache
    advertised the probe's value while the durable row (and the declaration)
    said otherwise. It now uses ``model_info.write_model_info`` and the cache
    takes the returned row. A model without the override still accepts the
    observation.
    """
    from backend import models, probe, scheduler, stats
    from backend import state as st

    key = "P::pinned"
    doc = {"providers": [{
        "name": "P",
        "api_url": "https://p.invalid/v1",
        "models": [{"id": "pinned", "supports_vision": False}],
    }]}
    saved_cfg = copy.deepcopy(st.models_cfg)
    saved_registry = copy.deepcopy(st.model_registry)
    saved_cache = copy.deepcopy(st.model_info_cache)
    saved_metrics = copy.deepcopy(st.model_cache)

    async def fake_probe(_model_key):
        return {"success": True, "supports_vision": True, "supports_tools": True,
                "duration_ms": 1}

    try:
        fresh_db.update_model_info(
            key, {"supports_vision": 0, "description": "observed"}, overwrite=True)
        st.models_cfg.clear()
        st.models_cfg.update(copy.deepcopy(doc))
        registry = models.build_model_registry()
        st.model_registry.clear()
        st.model_registry.extend(registry)
        models._rebuild_registry_index()
        models._rebuild_provider_index()
        st.model_info_cache.clear()
        st.model_info_cache.update(fresh_db.load_all_model_info())
        st.model_cache[key] = {"last_probe_epoch": None}

        monkeypatch.setattr(probe, "run_probe_test", fake_probe)
        asyncio.run(scheduler._run_probe_managed(key))

        row = fresh_db.load_all_model_info()[key]
        assert row["supports_vision"] == 0, row
        assert row["supports_tools"] == 1, row
        assert st.model_info_cache[key]["supports_vision"] == 0
        assert st.model_info_cache[key]["supports_tools"] == 1
        assert stats.build_model_info_summary()[key]["supports_vision"] is False
        assert stats.build_model_info_detail(key)["supports_vision"] is False
        assert stats.build_model_info_summary()[key]["supports_tools"] is True
    finally:
        st.models_cfg.clear()
        st.models_cfg.update(saved_cfg)
        st.model_registry.clear()
        st.model_registry.extend(saved_registry)
        st.model_info_cache.clear()
        st.model_info_cache.update(saved_cache)
        st.model_cache.clear()
        st.model_cache.update(saved_metrics)
        models._rebuild_registry_index()
        models._rebuild_provider_index()
