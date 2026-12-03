"""Regression tests for probe, audit, favicon, and model-metadata defects.

Every test is named after the failure it prevents. Network is never used:
probe and provider fetches get an injected fake HTTP client, and the audit
tests drive the parser or a fake subprocess directly.
"""

import ast
import asyncio
import json
import pathlib
import re
import time
import unicodedata
from urllib.parse import urlparse

import httpx
import pytest
from _registry_fixtures import register_models

import backend.state as st
from backend import (
    audit,
    config,
    db_probe,
    favicons,
    model_info,
    probe,
    routes,
    scheduler,
    security,
    stats,
    streaming,
)

_PROVIDER = {
    "name": "TestProv",
    "api_url": "https://api.example.com/v1",
    "api_key": "test-key",
    "model_id": "test-model",
}
_MODEL_KEY = "TestProv::test-model"
_ANTHROPIC_PROVIDER = {**_PROVIDER, "api_url": "https://api.anthropic.com/v1"}


class _Resp:
    def __init__(self, status_code: int, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        if text:
            self.content = text.encode()
        elif payload is not None:
            self.content = json.dumps(payload).encode()
        else:
            self.content = b""
        self.headers = {}
        self.has_redirect_location = False
        self.next_request = None

    def json(self):
        if self._payload is None:
            raise ValueError("no json payload")
        return self._payload

    async def aiter_bytes(self):
        if self.content:
            yield self.content

    async def aclose(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Request:
    """Stand-in for httpx.Request as its owner uses it (url + build kwargs)."""

    def __init__(self, method, url, kwargs):
        self.method = method
        self.url = url
        self.kwargs = kwargs


class _FakeClient:
    """Stand-in for the shared httpx client used by metadata and probe tests.

    Metadata requests stream through ``build_request``/``send`` so the real
    ``read_capped_body`` path is exercised; probes use ``stream`` for the same
    reason (the probe body must never be buffered unbounded), and ``_Resp`` is
    its own context manager.
    """

    max_redirects = 20

    def __init__(self, handler):
        self._handler = handler

    async def post(self, url, **kwargs):
        return self._handler(url, kwargs)

    async def get(self, url, **kwargs):
        return self._handler(url, kwargs)

    def stream(self, method, url, **kwargs):
        return self._handler(url, kwargs)

    def build_request(self, method, url, **kwargs):
        return _Request(method, url, kwargs)

    async def send(self, request, **kwargs):
        return self._handler(str(request.url), request.kwargs)


class _SilentWS:
    """Stand-in WS manager for the scheduler's probe/audit broadcast."""

    async def broadcast(self, *args, **kwargs):
        return None


def _install_probe(monkeypatch, handler, errors=None, provider=None):
    """Point the probe at a deterministic fake transport."""
    client = _FakeClient(handler)
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    provider = _PROVIDER if provider is None else provider
    monkeypatch.setattr(probe, "_provider_for", lambda model_key: provider)
    monkeypatch.setattr(st.c, "test_timeout", 5, raising=False)
    monkeypatch.setattr(st.c, "probe_max_tokens", 32, raising=False)
    if errors is not None:
        monkeypatch.setattr(probe, "log_error", lambda msg, exc=None: errors.append((msg, exc)))


# ── FIX 1: a totally failed probe is not a success ───────────────────────────


def test_failed_probe_http_503_is_not_recorded_as_success(monkeypatch):
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(503, {"error": {"message": "account secret"}}))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is False
    assert "503" in result["error"]
    assert "account secret" not in result["error"]
    assert result["thinking"] is None
    assert result["supports_tools"] is None


def test_failed_probe_exception_is_not_recorded_as_success(monkeypatch):
    errors = []

    def boom(url, kwargs):
        raise RuntimeError("connection details with key test-key")

    _install_probe(monkeypatch, boom, errors)

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is False
    assert result["error"]
    assert errors, "the transport exception must still be logged"


# ── FIX 2: no evidence -> no thinking opinion, runtime and DB ─────────────────


def test_uninformative_probe_keeps_declared_thinking_runtime_and_db(monkeypatch, fresh_db):
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(503, {}))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))
    assert result["thinking"] is None

    model_info_cache = {_MODEL_KEY: {"thinking": "enabled"}}
    model_cache = {_MODEL_KEY: {"last_probe_result": st.strip_internal(result)}}
    monkeypatch.setattr(st, "model_info_cache", model_info_cache)
    monkeypatch.setattr(st, "model_cache", model_cache)
    register_models(_MODEL_KEY)

    assert stats.build_model_info_summary()[_MODEL_KEY]["thinking"] == "enabled"
    assert stats.build_model_info_detail(_MODEL_KEY)["thinking"] == "enabled"

    result["ts_epoch"] = time.time()
    db_probe.insert_probe_result(_MODEL_KEY, result)
    loaded = db_probe.get_latest_probe_results()[_MODEL_KEY]
    assert loaded["success"] is False
    assert "thinking" not in loaded

    model_cache[_MODEL_KEY]["last_probe_result"] = loaded
    assert stats.build_model_info_summary()[_MODEL_KEY]["thinking"] == "enabled"
    assert stats.build_model_info_detail(_MODEL_KEY)["thinking"] == "enabled"


# ── FIX 3: a prose answer must not clear declared tool support ────────────────


def test_probe_prose_answer_keeps_declared_tools(monkeypatch, fresh_db):
    prose = {"choices": [{"message": {"content": "It is noon."}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, prose))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is True
    assert result["supports_tools"] is None
    assert "supports_tools" not in scheduler._probe_info_updates(result)
    assert scheduler._probe_info_updates({"supports_tools": True})["supports_tools"] is True
    assert "supports_tools" not in scheduler._probe_info_updates({"supports_tools": False})

    monkeypatch.setattr(st, "model_info_cache", {_MODEL_KEY: {"supports_tools": 1}})
    monkeypatch.setattr(
        st, "model_cache", {_MODEL_KEY: {"last_probe_result": st.strip_internal(result)}}
    )
    register_models(_MODEL_KEY)
    assert stats.build_model_info_summary()[_MODEL_KEY]["supports_tools"] is True
    assert stats.build_model_info_detail(_MODEL_KEY)["supports_tools"] is True

    result["ts_epoch"] = time.time()
    db_probe.insert_probe_result(_MODEL_KEY, result)

    from backend import db

    db.update_model_info(_MODEL_KEY, {"supports_tools": 1}, overwrite=True)
    db.update_model_info(_MODEL_KEY, scheduler._probe_info_updates(result), overwrite=True)
    assert bool(db.load_all_model_info()[_MODEL_KEY]["supports_tools"]) is True


# ── FIX 4: non-finite / negative metadata cannot abort a provider fetch ───────


def _install_provider_fetch(monkeypatch, payload):
    def handler(url, kwargs):
        if url.endswith("/models"):
            return _Resp(200, payload)
        return _Resp(404, {})

    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(handler))
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    monkeypatch.setattr(st, "model_registry", [
        {"id": "P::bad", "provider": "P", "model_id": "bad", "name": "bad"},
        {"id": "P::good", "provider": "P", "model_id": "good", "name": "good"},
    ])


def test_nan_inf_negative_metadata_are_dropped_and_sibling_survives(monkeypatch):
    payload = {
        "data": [
            {
                "id": "bad",
                "context_length": -4096,
                "max_output_tokens": "inf",
                "pricing": {"prompt": "NaN", "completion": float("inf")},
            },
            {
                "id": "good",
                "context_length": 8192,
                "pricing": {"prompt": 0.0000005, "completion": 0.0000015},
            },
        ]
    }
    _install_provider_fetch(monkeypatch, payload)

    result = asyncio.run(
        model_info.fetch_provider_models("P", {"api_url": "https://api.example.com/v1", "api_key": "k"})
    )

    assert "context_window" not in result.get("bad", {})
    assert "output_context" not in result.get("bad", {})
    assert "input_price" not in result.get("bad", {})
    assert "output_price" not in result.get("bad", {})
    assert result["good"]["context_window"] == 8192
    assert result["good"]["input_price"] == 0.5
    assert result["good"]["output_price"] == 1.5


def test_per_model_parse_failure_is_logged_and_sibling_survives(monkeypatch):
    payload = {
        "data": [
            {"id": "bad", "context_length": 4096},
            {"id": "good", "context_length": 8192},
        ]
    }
    _install_provider_fetch(monkeypatch, payload)

    real_parse = model_info.parse_model_object
    errors = []

    def flaky_parse(obj):
        if obj.get("id") == "bad":
            raise ValueError("bad price")
        return real_parse(obj)

    monkeypatch.setattr(model_info, "parse_model_object", flaky_parse)
    monkeypatch.setattr(model_info, "log_error", lambda msg, exc=None: errors.append((msg, exc)))

    result = asyncio.run(
        model_info.fetch_provider_models("P", {"api_url": "https://api.example.com/v1", "api_key": "k"})
    )

    assert result["good"]["context_window"] == 8192
    assert any("bad" in msg for msg, _ in errors)


# ── FIX 5b: every metadata request spends the configured budget ───────────────
# Regression: `_fetch_per_model_details` accepted a `timeout` and issued its
# requests with a hardcoded 10 s; the Ollama and HuggingFace calls repeated the
# same literal, so `server.http_connect_timeout` governed only the listing.


def test_per_model_detail_requests_use_the_passed_timeout(monkeypatch):
    seen = []

    def handler(url, kwargs):
        seen.append(kwargs.get("timeout"))
        return _Resp(200, {"id": url.rsplit("/", 1)[-1], "context_length": 8192})

    monkeypatch.setattr(st, "model_registry", [
        {"id": "P::m1", "provider": "P", "model_id": "m1", "name": "m1"},
        {"id": "P::m2", "provider": "P", "model_id": "m2", "name": "m2"},
    ])

    result = {}
    asyncio.run(model_info._fetch_per_model_details(
        _FakeClient(handler), "https://api.example.com/v1", {}, 42, "P", result))

    assert len(seen) == 2, f"expected one detail request per model, got {seen}"
    assert set(seen) == {42}, f"detail requests ignored the configured timeout: {seen}"
    assert result["m1"]["context_window"] == 8192
    assert result["m2"]["context_window"] == 8192


def test_huggingface_requests_use_the_configured_timeout(monkeypatch):
    seen = []

    def handler(url, kwargs):
        seen.append(kwargs.get("timeout"))
        return _Resp(200, {"id": "org/model"})

    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(handler))

    asyncio.run(model_info._fetch_hf_model("org/model", 42))

    assert seen, "the HuggingFace fetch issued no request"
    assert set(seen) == {42}, f"HuggingFace requests ignored the configured timeout: {seen}"


def test_model_info_has_no_hardcoded_request_timeout():
    source = pathlib.Path(model_info.__file__).read_text(encoding="utf-8")
    assert not re.search(r"timeout\s*=\s*[0-9]", source), \
        "a metadata request hardcodes its timeout instead of spending the configured budget"
    # One bounded request path owns `timeout=`, the body cap, and the response
    # rebuild; no call site issues its own client.get/post.
    assert source.count("client.build_request(") == 1, "a request bypasses the timeout owner"
    assert source.count("client.send(") == 1, "a request bypasses the streaming owner"
    assert "client.get(" not in source, "a GET bypasses the bounded request path"
    assert "client.post(" not in source, "a POST bypasses the bounded request path"


# ── Metadata bodies are bounded before they are buffered ────────────────────
#
# `_metadata_get`/`_metadata_post` returned `client.get/post(...)`, which
# buffers any body: a 14 MB provider listing cost ~130 MB of peak RSS and the
# POST paths (Ollama show, model_info_url) had the same hole. One streaming
# reader now refuses (JSON parser mode) or truncates (bounded text) at the cap.


class _CountingStream(httpx.AsyncByteStream):
    """Streaming body that records how many bytes the reader actually pulled."""

    def __init__(self, payload: bytes, chunk: int = 8 * 1024):
        self.payload = payload
        self._chunk = chunk
        self.yielded = 0

    async def __aiter__(self):
        for offset in range(0, len(self.payload), self._chunk):
            piece = self.payload[offset:offset + self._chunk]
            self.yielded += len(piece)
            yield piece


class _CappedTransport(httpx.MockTransport):
    """Mock transport that hands each request a fresh counting stream."""

    def __init__(self, payload: bytes, chunk: int = 8 * 1024):
        self.payload = payload
        self.chunk = chunk
        self.streams = []
        super().__init__(self._handle)

    def _handle(self, request):
        stream = _CountingStream(self.payload, self.chunk)
        self.streams.append(stream)
        return httpx.Response(
            200, stream=stream,
            headers={
                "content-type": "application/json",
                "content-length": str(len(self.payload)),
                "transfer-encoding": "chunked",
            },
        )


def test_metadata_get_refuses_an_oversized_json_body():
    payload = (b'{"data":[{"id":"m","description":"'
               + b"D" * (st.MAX_METADATA_BODY_BYTES + 1_000_000) + b'"}]}')

    async def scenario():
        transport = _CappedTransport(payload)
        async with httpx.AsyncClient(transport=transport) as client:
            models = await model_info._fetch_list_endpoint(client, "https://p/models", {}, 5)
        return models, transport

    models, transport = asyncio.run(scenario())

    assert models == []
    assert transport.streams[0].yielded < len(payload), (
        "the oversized body was fully consumed")


def test_metadata_post_refuses_an_oversized_body():
    payload = (b'{"model":"m","description":"'
               + b"D" * (st.MAX_METADATA_BODY_BYTES + 1_000_000) + b'"}')

    async def scenario():
        transport = _CappedTransport(payload)
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(st.BodyTooLargeError):
                await model_info._metadata_post(client, "https://p/show", 5,
                                                json={"model": "m"})
        return transport

    transport = asyncio.run(scenario())

    assert transport.streams[0].yielded < len(payload), (
        "the oversized body was fully consumed")


def test_metadata_bounded_text_mode_returns_at_most_the_cap():
    """The HF README consumes ``resp.text``; it gets a bounded prefix, not a raise."""
    payload = b"R" * (st.MAX_METADATA_BODY_BYTES + 1_000_000)

    async def scenario():
        transport = _CappedTransport(payload)
        async with httpx.AsyncClient(transport=transport) as client:
            resp = await model_info._metadata_get(
                client, "https://p/readme", 5, truncate=True)
        return resp, transport

    resp, transport = asyncio.run(scenario())

    assert len(resp.content) == st.MAX_METADATA_BODY_BYTES
    assert len(resp.text) == st.MAX_METADATA_BODY_BYTES
    assert transport.streams[0].yielded < len(payload)
    # The streamed bytes are already decoded: the wire-encoding headers are
    # dropped, and the rebuilt response states its real (capped) length.
    assert resp.headers["content-length"] == str(st.MAX_METADATA_BODY_BYTES)
    assert "transfer-encoding" not in resp.headers
    assert resp.headers["content-type"] == "application/json"


def test_metadata_normal_body_still_parses_through_the_capped_reader():
    payload = b'{"data":[{"id":"ok","name":"OK"}]}'

    async def scenario():
        transport = _CappedTransport(payload)
        async with httpx.AsyncClient(transport=transport) as client:
            models = await model_info._fetch_list_endpoint(client, "https://p/models", {}, 5)
            resp = await model_info._metadata_post(client, "https://p/show", 5,
                                                   json={"model": "ok"})
        return models, resp, transport

    models, resp, transport = asyncio.run(scenario())

    assert [m["id"] for m in models] == ["ok"]
    assert resp.json() == {"data": [{"id": "ok", "name": "OK"}]}
    assert [stream.yielded for stream in transport.streams] == [len(payload)] * 2, (
        "a small body must be read in full")


def test_metadata_follows_redirects_without_buffering_the_redirect_body():
    """HF listing/README URLs redirect; httpx's own follower calls aread()."""
    final = b'{"id":"org/model","license":"mit"}'
    streams = []

    def handler(request):
        if str(request.url).endswith("/api/models/org/model"):
            redirect_stream = _CountingStream(b"X" * 1_000_000)
            streams.append(redirect_stream)
            return httpx.Response(
                302, headers={"location": "https://hf.example/final"},
                stream=redirect_stream)
        final_stream = _CountingStream(final)
        streams.append(final_stream)
        return httpx.Response(200, stream=final_stream)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await model_info._metadata_get(
                client, "https://hf.example/api/models/org/model", 5,
                follow_redirects=True)

    resp = asyncio.run(scenario())

    assert resp.json() == {"id": "org/model", "license": "mit"}
    assert streams[0].yielded == 0, "the redirect body was buffered"
    assert streams[-1].yielded == len(final)


# ── FIX 5: boolean parsing matrix has an unknown state ───────────────────────


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "enabled", " TRUE "])
def test_as_bool_true_set(value):
    assert model_info._as_bool(value) is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "disabled", " False "])
def test_as_bool_false_set(value):
    assert model_info._as_bool(value) is False


@pytest.mark.parametrize("value", ["unknown", "", "maybe", None])
def test_as_bool_unknown_is_none(value):
    assert model_info._as_bool(value) is None


# ── FIX 6: provider-name wire contract and favicon filename safety ───────────


@pytest.mark.parametrize(
    ("name", "rule"),
    [
        ("A,B", "no comma"),
        ("A*", "no glob metacharacters"),
        ("..", "no parent traversal"),
        ("A\x00B", "no control characters"),
        ("A/B", "no path separators"),
        ("", "empty"),
    ],
)
def test_provider_name_contract_rejects_unsafe_names(name, rule):
    cfg = {"providers": [{"name": name, "api_url": "https://x.example", "models": [{"id": "m"}]}]}
    with pytest.raises(ValueError, match=rule):
        config._validate_models_cfg(cfg)


def test_provider_name_contract_accepts_real_names_with_spaces():
    names = ["Kimi Coding Plan", "OpenCode Go", "Nano GPT v1.2"]
    cfg = {
        "providers": [
            {"name": name, "api_url": "https://x.example", "models": [{"id": f"m{i}"}]}
            for i, name in enumerate(names)
        ]
    }
    config._validate_models_cfg(cfg)


def test_favicon_slug_collision_escape_and_glob(monkeypatch, tmp_path):
    favicon_dir = tmp_path / "favicons"
    favicon_dir.mkdir()
    monkeypatch.setattr(favicons, "FAVICON_DIR", favicon_dir)

    assert favicons._provider_slug("A B") != favicons._provider_slug("A_B")
    assert not set(favicons._provider_slug("Z*")) & {"*", "?"}

    with pytest.raises(ValueError):
        favicons._favicon_path("../escaped", ".svg")

    other = favicon_dir / "other.svg"
    other.write_bytes(b"<svg/>")
    target = favicons._favicon_path(favicons._provider_slug("A B"), ".svg")
    target.write_bytes(b"<svg/>")
    favicons._remove_cached_icons(favicons._provider_slug("A B"))
    assert other.is_file(), "deleting one provider's icon must not touch another's"
    assert not target.exists()


# ── FIX 7: every failed audit persists a real error and is logged ────────────


def test_empty_synbad_output_has_a_real_error():
    result = audit._parse_synbad_output("", "")
    assert result["success"] is False
    assert result["error"] == "no parseable output"


def test_crashed_synbad_output_reports_stderr_tail():
    result = audit._parse_synbad_output("", "Traceback (most recent call last):\nRuntimeError: boom\n")
    assert result["success"] is False
    assert "RuntimeError: boom" in result["error"]


def test_synbad_failures_block_names_failed_evals():
    stdout = "Running evals/a... ✅ passed\n2/3 evals passed. Failures:\n- evals/b\n"
    result = audit._parse_synbad_output(stdout, "")
    assert result["success"] is False
    assert result["error"] == "evals/b"
    assert {"name": "evals/b", "passed": False} in result["evals"]


def test_failed_audit_is_logged(monkeypatch, tmp_path):
    bin_path = tmp_path / "synbad"
    bin_path.write_text("")
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(bin_path))
    monkeypatch.setattr(audit, "_get_synbad_version", lambda: "test")
    monkeypatch.setattr(
        st.c, "audit_suites",
        {"synbad": {"stream": True, "count": 1, "skip_reasoning": True, "url": ""}},
        raising=False,
    )
    monkeypatch.setattr(st.c, "test_timeout", 5, raising=False)

    class _Stream:
        """asyncio.StreamReader stand-in: the bounded reader calls ``read(n)``."""

        def __init__(self, data: bytes):
            self._data = data

        async def read(self, n: int = -1) -> bytes:
            data, self._data = self._data, b""
            return data

    class _Proc:
        # Mirrors asyncio.subprocess.Process: returncode is None while running
        # and is set once the child is killed/reaped. The suite reads both
        # streams through the bounded reader, so the fake exposes them.
        returncode = None
        pid = 4242
        stdout = _Stream(b"")
        stderr = _Stream(b"boom")

        def kill(self):
            self.returncode = -9

        async def wait(self):
            self.returncode = 0
            return 0

    async def fake_exec(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(audit.asyncio, "create_subprocess_exec", fake_exec)

    warnings = []

    class _Log:
        def warning(self, msg, *args):
            warnings.append(msg % args if args else msg)

        def debug(self, *args, **kwargs):
            return None

    monkeypatch.setattr(st, "log", _Log())

    result = asyncio.run(
        audit._run_synbad_suite({"api_key": "k", "api_url": "https://x.example"}, "m", "P::m")
    )

    assert result["error"] and "boom" in result["error"]
    matches = [w for w in warnings if "audit failed" in w]
    assert len(matches) == 1, warnings


# ── FIX 8: SVG validation, probe tie-break, declared served_by ───────────────


def test_is_svg_requires_an_svg_root():
    assert favicons._is_svg(b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>')
    assert not favicons._is_svg(b'<?xml version="1.0"?><Error><message>not found</message></Error>')
    assert not favicons._is_svg(b"not xml")


def test_latest_probe_results_break_timestamp_ties_by_newest_id(fresh_db):
    ts = time.time()
    db_probe.insert_probe_result(
        "P::m", {"ts_epoch": ts, "provider": "P", "success": True, "supports_tools": False}
    )
    db_probe.insert_probe_result(
        "P::m", {"ts_epoch": ts, "provider": "P", "success": True, "supports_tools": True}
    )

    latest = db_probe.get_latest_probe_results()["P::m"]

    assert latest["supports_tools"] is True


def test_provider_declared_served_by_reaches_summary_and_detail(monkeypatch):
    monkeypatch.setattr(st, "model_info_cache", {_MODEL_KEY: {"served_by": "vllm", "thinking": "enabled"}})
    monkeypatch.setattr(st, "model_cache", {})
    register_models(_MODEL_KEY)

    assert stats.build_model_info_summary()[_MODEL_KEY]["served_by"] == "vllm"
    assert stats.build_model_info_detail(_MODEL_KEY)["served_by"] == "vllm"


def test_empty_string_metadata_never_sets_a_field():
    info = model_info.extract_model_info(
        {"name": "", "details.family": "", "description": "", "context_length": 4096}
    )
    assert info == {"context_window": 4096}


# ── FIX 9: malformed listing id cannot abort the provider fetch ──────────────


def test_non_string_listing_id_is_skipped_and_sibling_metadata_lands(monkeypatch):
    payload = {
        "data": [
            {"id": 12345},
            {"id": "good", "context_length": 8192},
        ]
    }
    _install_provider_fetch(monkeypatch, payload)
    warnings = []
    monkeypatch.setattr(model_info.log, "warning", lambda *a, **k: warnings.append(a))

    result = asyncio.run(
        model_info.fetch_provider_models("P", {"api_url": "https://api.example.com/v1", "api_key": "k"})
    )

    assert result["good"]["context_window"] == 8192
    matches = [w for w in warnings if "non-string id" in w[0]]
    assert len(matches) == 1, warnings


def test_model_id_from_obj_never_coerces_non_strings():
    assert model_info._model_id_from_obj({"id": 12345}) == ""
    assert model_info._model_id_from_obj({"id": {"nested": 1}}) == ""
    assert model_info._model_id_from_obj({"name": ["a"]}) == ""
    assert model_info._model_id_from_obj({"id": None, "name": "ok"}) == "ok"
    assert model_info._model_id_from_obj({"id": "models/m"}) == "m"


def test_provider_model_id_is_bounded_and_safe_in_the_fallback_log(monkeypatch):
    """A hostile listing id must not reach a log line or a result key raw.

    The per-model fallback logged `_model_id_from_obj(match)` verbatim; the id
    also becomes a result/registry key and is served back to clients.
    """
    hostile = "evil\x1b[2J\x07\x85\u2028id-" + "X" * 5000
    records = []

    def handler(url, kwargs):
        if url.endswith("/only/models"):
            return _Resp(200, [{"id": hostile, "name": "Model"}])
        return _Resp(404, {})

    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(handler))
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    monkeypatch.setattr(st, "model_registry", [{
        "id": "P::m", "provider": "P", "model_id": "m", "name": "m",
        "api_url": "https://sub.example.com/only",
    }])
    monkeypatch.setattr(
        model_info.log, "debug",
        lambda *a, **k: records.append(a[0] % a[1:] if len(a) > 1 else a[0]))

    result = asyncio.run(model_info.fetch_provider_models(
        "P", {"api_url": "https://api.example.com/v1", "api_key": "k"}))

    fallback = [r for r in records if "Per-model fallback" in r]
    assert len(fallback) == 1, records
    unsafe = [ch for ch in fallback[0]
              if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"}]
    assert not unsafe, f"the fallback log carries unsafe characters: {unsafe!r}"
    assert len(fallback[0]) <= security.MAX_SINGLE_LINE_LEN

    assert len(model_info._model_id_from_obj({"id": hostile})) <= st.MAX_MODEL_KEY_LEN
    assert result, "the sibling model must still be parsed"
    assert all(len(key) <= st.MAX_MODEL_KEY_LEN for key in result)


# ── FIX 10: probe history tie-break is newest-id at the limit ────────────────


def test_probe_history_limit_breaks_timestamp_ties_by_newest_id(fresh_db):
    ts = time.time()
    db_probe.insert_probe_result("P::m", {"ts_epoch": ts, "provider": "P", "success": True, "served_by": "old"})
    db_probe.insert_probe_result("P::m", {"ts_epoch": ts, "provider": "P", "success": True, "served_by": "new"})

    history = db_probe.get_probe_history("P::m", 1)

    assert history[-1]["served_by"] == "new"
    assert db_probe.get_latest_probe_results()["P::m"]["served_by"] == "new"


# ── FIX 11: a null reasoning key is not an observed reasoning verdict ────────


def test_null_reasoning_key_does_not_assert_thinking(monkeypatch):
    null_reasoning = {"choices": [{"message": {"content": "hi", "reasoning": None}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, null_reasoning))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is False
    assert result["reasoning_field"] is None
    assert "thinking" not in scheduler._probe_info_updates(result)


def _probe_kind(kwargs) -> str:
    """Which capability probe a request body belongs to.

    All three probes hit the same endpoint, so a fake that answers every
    request identically cannot exercise per-probe behaviour. This is the
    discriminator that lets a handler answer tools, json_mode, and vision
    differently.
    """
    body = kwargs.get("json", {}) or {}
    content = (body.get("messages") or [{}])[0].get("content")
    if isinstance(content, list):
        return "vision"
    if "response_format" in body:
        return "json"
    if "tools" in body:
        return "tools"
    return "unknown"


def _per_probe_handler(payloads: dict):
    return lambda url, kwargs: _Resp(200, payloads[_probe_kind(kwargs)])


def test_reasoning_only_in_the_vision_response_asserts_thinking(monkeypatch):
    """Every probe response is inspected, not just tools and json_mode.

    A model that reveals its reasoning field only on the image request used to
    publish thinking=False beside response_meta.reasoning_field="reasoning":
    the badge disappeared, a declared thinking value was vetoed, and the audit
    ran with --skip-reasoning.
    """
    _install_probe(monkeypatch, _per_probe_handler({
        "tools": {"choices": [{"message": {"content": "It is noon."}}]},
        "json": {"choices": [{"message": {"content": '{"ok": true}'}}]},
        "vision": {"choices": [{"message": {"content": "MW7X", "reasoning": "step 1"}}]},
    }))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is True
    assert result["reasoning_field"] == "reasoning"
    assert result["response_meta"]["reasoning_field"] == "reasoning"
    assert scheduler._probe_info_updates(result)["thinking"] == "enabled"


def test_no_reasoning_in_any_response_still_asserts_false(monkeypatch):
    """False remains a real verdict: every response was inspected and none carried it."""
    _install_probe(monkeypatch, _per_probe_handler({
        "tools": {"choices": [{"message": {"content": "It is noon."}}]},
        "json": {"choices": [{"message": {"content": '{"ok": true}'}}]},
        "vision": {"choices": [{"message": {"content": "MW7X"}}]},
    }))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is False
    assert result["reasoning_field"] is None
    assert "thinking" not in scheduler._probe_info_updates(result)


def test_json_probe_rate_limit_keeps_declared_structured_output(monkeypatch):
    """A transient 4xx is not evidence that the request shape was rejected.

    The JSON probe answered False for every 4xx, so a 429 on that one request
    overwrote the declared capability, hid the badge, and left a durable
    supports_structured_output=false row.
    """
    def handler(url, kwargs):
        kind = _probe_kind(kwargs)
        if kind == "json":
            return _Resp(429, {"error": {"message": "slow down"}})
        content = "It is noon." if kind == "tools" else "MW7X"
        return _Resp(200, {"choices": [{"message": {"content": content}}]})

    _install_probe(monkeypatch, handler)

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is True
    assert result["supports_structured_output"] is None
    assert "supports_structured_output" not in scheduler._probe_info_updates(result)
    declared = {"supports_structured_output": 1}
    assert stats._merge_declared_and_probe(declared, result)["supports_structured_output"] is True


@pytest.mark.parametrize(
    "status, expected",
    [
        (400, False),
        (422, False),
        (401, None),
        (403, None),
        (404, None),
        (408, None),
        (429, None),
    ],
)
def test_json_probe_verdict_follows_the_status_meaning(status, expected):
    """400/422 reject the shape; the other 4xx describe the account or the moment."""
    client = _FakeClient(lambda url, kwargs: _Resp(status, {"error": {"message": "no"}}))

    verdict, resp, code = asyncio.run(
        probe._probe_json_mode(client, "https://api.example.com/v1", {}, "test-model",
                               5, 32, False, "both")
    )

    assert (verdict, resp, code) == (expected, None, status)


def test_present_reasoning_text_asserts_thinking(monkeypatch):
    observed = {"choices": [{"message": {"content": "hi", "reasoning": "thinking..."}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, observed))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is True
    assert result["reasoning_field"] == "reasoning"


# ── FIX 12: probe history keeps the tri-state boolean verdict ────────────────


def test_model_info_history_keeps_thinking_false(fresh_db, monkeypatch):
    import orjson

    monkeypatch.setattr(st, "model_info_cache", {_MODEL_KEY: {"context_window": 8192}})
    monkeypatch.setattr(st, "model_cache", {_MODEL_KEY: {"status": "unknown"}})
    register_models(_MODEL_KEY)
    db_probe.insert_probe_result(_MODEL_KEY, {"ts_epoch": time.time(), "provider": "P",
                                              "success": True, "thinking": False})

    response = asyncio.run(routes.get_model_info(None, model=_MODEL_KEY, history=1))
    rows = orjson.loads(response.body)["history"]

    assert rows and rows[-1]["thinking"] is False


# ── FIX 13: a failed probe backs off briefly, a success waits a full interval ─


def _run_probe(monkeypatch, outcome, seeded=None):
    """Drive _run_probe_managed with a canned probe outcome."""
    config.reload_config()  # real c.probe_interval / c.probe_retry_backoff
    scheduler._DISPATCH_BACKOFF.clear()
    st.model_cache.clear()
    st.model_info_cache.clear()
    st.model_cache[_MODEL_KEY] = {
        "status": "online",
        "last_probe_epoch": seeded,
        "last_probe_result": {"marker": "old-probe"} if seeded is not None else None,
    }

    async def _probe(mk):
        if isinstance(outcome, Exception):
            raise outcome
        return dict(outcome)

    monkeypatch.setattr(probe, "run_probe_test", _probe)
    monkeypatch.setattr(scheduler, "ws_mgr", _SilentWS())
    asyncio.run(scheduler._run_probe_managed(_MODEL_KEY))
    return st.model_cache[_MODEL_KEY]


def test_restart_never_seeds_an_epoch_for_a_crash():
    """A crash writes no row, so a restart seeds nothing and retries immediately."""
    import backend.main as main

    assert main._probe_epoch_from_row(None) is None


def test_failed_probe_schedules_the_short_retry_backoff(fresh_db, monkeypatch):
    entry = _run_probe(monkeypatch, {"success": False, "error": "no probe responses (HTTP 503)"})
    ts = entry["last_probe_result"]["ts_epoch"]
    interval, backoff = st.c.probe_interval, st.c.probe_retry_backoff

    # Exactly one backoff after the attempt - not immediately, not a full interval.
    assert (entry["last_probe_epoch"] + interval) - ts == pytest.approx(backoff)

    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == []
    assert scheduler._next_due_in(st.TEST_PROBE, [_MODEL_KEY]) == pytest.approx(backoff, abs=5)

    # Simulate the backoff elapsing.
    entry["last_probe_epoch"] -= backoff + 1
    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == [_MODEL_KEY]
    # The failed attempt is still the visible result.
    assert entry["last_probe_result"]["success"] is False
    assert "503" in entry["last_probe_result"]["error"]


def test_successful_probe_schedules_the_full_interval(fresh_db, monkeypatch):
    entry = _run_probe(monkeypatch, {"success": True, "thinking": True, "provider": "TestProv"})
    ts = entry["last_probe_result"]["ts_epoch"]
    interval = st.c.probe_interval

    assert (entry["last_probe_epoch"] + interval) - ts == pytest.approx(interval)
    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == []
    assert scheduler._next_due_in(st.TEST_PROBE, [_MODEL_KEY]) == pytest.approx(interval, abs=5)

    entry["last_probe_epoch"] -= interval - 60
    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == []


def test_crashed_probe_does_not_own_a_schedule_slot(fresh_db, monkeypatch):
    """A run that produced no result (raise) must not advance or create an epoch."""
    entry = _run_probe(monkeypatch, RuntimeError("boom"), seeded=222.0)

    assert entry["last_probe_epoch"] == 222.0
    # The previous observation is untouched: a crash is not a probe result.
    assert entry["last_probe_result"] == {"marker": "old-probe"}
    assert db_probe.get_probe_history(_MODEL_KEY, 5) == []
    # No durable result, so the model gets the bounded no-progress backoff
    # instead of staying instantly due (which would re-dispatch every cycle).
    entry["last_probe_epoch"] = None
    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == []
    assert 0 < scheduler._next_due_in(st.TEST_PROBE, [_MODEL_KEY]) <= scheduler._MIN_LOOP_WAIT
    scheduler._DISPATCH_BACKOFF.pop((_MODEL_KEY, st.TEST_PROBE))
    assert scheduler._due_tests(st.TEST_PROBE, [_MODEL_KEY]) == [_MODEL_KEY]


def test_restart_seeds_the_same_schedule_as_a_live_run(monkeypatch):
    import backend.main as main

    interval = st.c.probe_interval
    backoff = st.c.probe_retry_backoff
    ok = {"success": True, "ts_epoch": 1234.5}
    failed = {"success": False, "ts_epoch": 1234.5, "error": "no probe responses"}

    assert main._probe_epoch_from_row(ok) == 1234.5
    assert main._probe_epoch_from_row(failed) == 1234.5 - interval + backoff
    # A legacy row (no success flag) keeps its meaning.
    assert main._probe_epoch_from_row({"ts_epoch": 9.0}) == 9.0
    assert main._probe_epoch_from_row(None) is None
    # The seeded position schedules the retry one backoff after the attempt.
    assert (main._probe_epoch_from_row(failed) + interval) - 1234.5 == backoff


# ── FIX 14: outbound fetches are validated per hop and capped ────────────────


class _Stream:
    """Fake httpx response/stream pair that records every requested URL."""

    def __init__(self, fetch, url):
        self._fetch = fetch
        self.url = url
        self.status_code = fetch.status
        self.headers = dict(fetch.headers)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        for chunk in self._fetch.chunks:
            yield chunk


class _Fetch:
    def __init__(self, status=200, headers=None, chunks=()):
        self.status = status
        self.headers = headers or {}
        self.chunks = list(chunks)


class _TrapClient:
    """Records requested URLs; serves canned responses per URL.

    ``_fetch_bounded`` connects to the validated IP (pinning) and keeps the
    real host in ``Host``/``sni_hostname``, so the fake maps a pinned request
    back to the logical URL it represents before serving the canned response.
    """

    def __init__(self, routes):
        self.routes = routes
        self.requested = []

    @staticmethod
    def _logical_url(url, headers):
        host = next((v for k, v in (headers or {}).items() if k.lower() == "host"), None)
        if not host:
            return url
        parsed = urlparse(url)
        logical = f"{parsed.scheme}://{host}{parsed.path}"
        return f"{logical}?{parsed.query}" if parsed.query else logical

    def stream(self, method, url, **kwargs):
        logical = self._logical_url(url, kwargs.get("headers"))
        self.requested.append(logical)
        if logical not in self.routes:
            raise AssertionError(f"unexpected request to {logical}")
        return _Stream(self.routes[logical], logical)


def _allow_public(monkeypatch):
    """Resolve every hostname to a public address, unless a test wants otherwise."""
    def _resolve(host):
        if host in ("127.0.0.1", "localhost", "169.254.169.254", "10.0.0.5", "::1", "fd00::1"):
            return [host]
        return ["93.184.216.34"]
    monkeypatch.setattr(favicons, "_resolve_addresses", _resolve)


def _run_async(coro):
    return asyncio.run(coro)


def test_outbound_validator_rejects_internal_targets(monkeypatch):
    _allow_public(monkeypatch)
    allowed = {"example.com"}
    bad = [
        "file:///etc/passwd",
        "ftp://example.com/icon.png",
        "data:image/png;base64,AAAA",
        "http://127.0.0.1/icon.png",
        "http://localhost/icon.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/icon.png",
        "http://[::1]/icon.png",
        "http://[fd00::1]/icon.png",
        "http://evil.example.net/icon.png",
        "http://example.com@10.0.0.5/icon.png",
        "/relative.png",
    ]
    for url in bad:
        print(url, "->", favicons._validate_outbound_url(url, allowed))
        assert favicons._validate_outbound_url(url, allowed) is not None
    assert favicons._validate_outbound_url("https://example.com/icon.png", allowed) is None
    assert favicons._validate_outbound_url("https://api.example.com/i.png", allowed) is None


def test_outbound_validator_rejects_ipv4_mapped_loopback(monkeypatch):
    monkeypatch.setattr(favicons, "_resolve_addresses", lambda host: ["::ffff:127.0.0.1"])
    assert favicons._validate_outbound_url("http://example.com/i.png", {"example.com"})


def test_outbound_validator_fails_closed_on_unresolvable_host(monkeypatch):
    def _boom(host):
        raise OSError("no dns")
    monkeypatch.setattr(favicons, "_resolve_addresses", _boom)
    assert favicons._validate_outbound_url("https://example.com/i.png", {"example.com"})


def test_icon_href_to_internal_host_is_never_fetched(monkeypatch):
    _allow_public(monkeypatch)
    monkeypatch.setattr(st, "models_cfg", {"providers": []})
    html = b'<html><head><link rel="icon" href="http://127.0.0.1:9000/secret.png"></head></html>'
    client = _TrapClient({
        "https://example.com": _Fetch(headers={"content-type": "text/html"}, chunks=[html]),
        "https://example.com/favicon.ico": _Fetch(status=404),
    })
    fetched, url, _title = _run_async(favicons._fetch_icon(client, "https://example.com",
                                                           httpx.Timeout(1.0), "P", {"example.com"}))
    print("requested:", client.requested, "| icon:", url)
    assert fetched is None and url is None
    assert not any("127.0.0.1" in u for u in client.requested)


def test_homepage_redirect_to_private_host_is_rejected(monkeypatch):
    _allow_public(monkeypatch)
    client = _TrapClient({
        "https://example.com": _Fetch(status=302, headers={"location": "http://169.254.169.254/latest/"}),
    })
    html, final = _run_async(favicons._fetch_homepage(client, "https://example.com",
                                                      httpx.Timeout(1.0), {"example.com"}))
    print("requested:", client.requested)
    assert html is None and final is None
    assert not any("169.254" in u for u in client.requested)


def test_icon_redirect_to_private_host_is_rejected(monkeypatch):
    _allow_public(monkeypatch)
    html = b'<html><head><link rel="icon" href="/fav.png"></head></html>'
    client = _TrapClient({
        "https://example.com": _Fetch(headers={"content-type": "text/html"}, chunks=[html]),
        "https://example.com/fav.png": _Fetch(status=302, headers={"location": "http://10.0.0.5/x.png"}),
        "https://example.com/favicon.ico": _Fetch(status=404),
    })
    fetched, _url, _title = _run_async(favicons._fetch_icon(client, "https://example.com",
                                                            httpx.Timeout(1.0), "P", {"example.com"}))
    print("requested:", client.requested)
    assert fetched is None
    assert not any("10.0.0.5" in u for u in client.requested)


def test_same_host_icon_still_works_and_oversized_body_is_cut(monkeypatch):
    _allow_public(monkeypatch)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    html = b'<html><head><link rel="icon" href="/fav.png"></head></html>'
    client = _TrapClient({
        "https://example.com": _Fetch(headers={"content-type": "text/html"}, chunks=[html]),
        "https://example.com/fav.png": _Fetch(headers={"content-type": "image/png"}, chunks=[png]),
    })
    fetched, url, _title = _run_async(favicons._fetch_icon(client, "https://example.com",
                                                           httpx.Timeout(1.0), "P", {"example.com"}))
    assert fetched is not None and url == "https://example.com/fav.png"
    assert favicons._looks_like_icon(fetched)

    # A 2 MB stream never grows past the cap: the reader stops at _MAX_ICON_BYTES.
    big = _TrapClient({
        "https://example.com/favicon.ico": _Fetch(headers={"content-type": "image/png"},
                                                  chunks=[b"\x89PNG" + b"x" * 65536] * 32),
    })
    resp, reason = _run_async(favicons._fetch_bounded(big, "https://example.com/favicon.ico",
                                                      {"example.com"}, httpx.Timeout(1.0),
                                                      favicons._MAX_ICON_BYTES))
    print("capped ->", resp, reason)
    assert resp is None and "cap" in reason


def test_root_url_drops_only_the_endpoint_label():
    assert favicons.root_url("https://api.foo.co.uk/v1") == "https://foo.co.uk"
    assert favicons.root_url("https://www.foo.co.uk/") == "https://foo.co.uk"
    assert favicons.root_url("https://api.deepseek.com/v1") == "https://deepseek.com"
    assert favicons.root_url("https://nano-gpt.com/api/v1") == "https://nano-gpt.com"
    assert favicons.root_url("https://inference.api.novita.ai/v3") == "https://inference.api.novita.ai"


def test_prune_orphan_favicons_removes_only_vanished_providers(tmp_path, monkeypatch):
    monkeypatch.setattr(favicons, "FAVICON_DIR", tmp_path)
    live_slug = favicons._provider_slug("Live Prov")
    dead_slug = favicons._provider_slug("Dead Prov")
    live = tmp_path / f"{live_slug}.svg"
    dead = tmp_path / f"{dead_slug}.png"
    unrelated = tmp_path / "notes.txt"
    lookalike = tmp_path / "logo.svg"  # unrelated file, no slug-hash suffix
    for p in (live, dead, unrelated, lookalike):
        p.write_bytes(b"x")
    favicons._logo_data_cache.clear()
    favicons._logo_data_cache["Live Prov"] = (1.0, "data:image/svg+xml;base64,AA")
    favicons._logo_data_cache["Dead Prov"] = (1.0, "data:image/png;base64,AA")

    removed = favicons.prune_orphan_favicons(["Live Prov"])
    print("dir after:", sorted(x.name for x in tmp_path.iterdir()))

    assert removed == 1
    assert live.exists() and not dead.exists()
    assert unrelated.exists() and lookalike.exists()
    assert "Live Prov" in favicons._logo_data_cache
    assert "Dead Prov" not in favicons._logo_data_cache


def test_subdomain_redirect_inside_provider_scope_is_allowed(monkeypatch):
    _allow_public(monkeypatch)
    chain = {
        "https://example.com": _Fetch(status=302, headers={"location": "https://app.example.com/home"}),
        "https://app.example.com/home": _Fetch(headers={"content-type": "text/html"},
                                               chunks=[b"<html><head><title>X</title></head></html>"]),
    }
    client = _TrapClient(chain)
    html, final = _run_async(favicons._fetch_homepage(client, "https://example.com",
                                                      httpx.Timeout(1.0), {"example.com"}))
    assert html and final == "https://app.example.com/home"
    # A lookalike suffix is still out of scope.
    assert favicons._validate_outbound_url("https://example.com.evil.net/i.png", {"example.com"})


# ── FIX 14: only usable reasoning values assert thinking ─────────────────────


@pytest.mark.parametrize("field", probe.REASONING_FIELDS)
@pytest.mark.parametrize("value", ["", "   ", 0, False, {}, [], 1.5])
def test_inert_reasoning_value_never_asserts_thinking(monkeypatch, field, value):
    """Presence is not evidence: only non-blank text proves reasoning.

    An empty string, whitespace, zero, False, a container, or a float used to
    pass the `is not None` check and set thinking=True (which then flipped
    model_info.thinking to 'enabled' and audit skip_reasoning).
    """
    body = {"choices": [{"message": {"content": "hi", field: value}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, body))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is False
    assert result["reasoning_field"] is None
    assert "thinking" not in scheduler._probe_info_updates(result)


def test_reasoning_whitespace_after_valid_text_still_counts(monkeypatch):
    body = {"choices": [{"message": {"content": "hi", "reasoning": "  step 1  "}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, body))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is True
    assert result["reasoning_field"] == "reasoning"


def test_reasoning_tokens_need_a_positive_finite_number():
    def resp(tokens):
        return {"choices": [{"message": {"content": "hi"}}],
                "usage": {"completion_tokens_details": {"reasoning_tokens": tokens}}}

    for tokens in (0, -1, True, False, float("nan"), float("inf"), "5", None):
        assert probe._detect_reasoning(resp(tokens)) is None, tokens
    assert probe._detect_reasoning(resp(3)) == "hidden"


# ── A boolean cache count is not evidence ───────────────────────────────────
#
# `bool` is an `int` subclass, so `prompt_cache_hit_tokens: true` satisfied
# `isinstance(v, (int, float)) and v > 0` and claimed `supports_cache=true`.
# The same explicit bool rejection the reasoning-token count applies now covers
# every cache spelling, and a malformed flag writes no response metadata either.


@pytest.mark.parametrize(
    "resp, is_anthropic",
    [
        ({"usage": {"cache_read_input_tokens": True}}, True),
        ({"usage": {"cache_creation_input_tokens": True}}, True),
        ({"usage": {"prompt_tokens_details": {"cached_tokens": True}}}, False),
        ({"usage": {"cache_read_input_tokens": True}}, False),
        ({"usage": {"prompt_cache_hit_tokens": True}}, False),
    ],
    ids=[
        "anthropic-cache-read",
        "anthropic-cache-creation",
        "openai-cached-tokens",
        "cache-read",
        "deepseek-prompt-cache-hit",
    ],
)
def test_a_boolean_cache_count_is_not_evidence(resp, is_anthropic):
    assert probe._detect_cache(resp, is_anthropic) is None


@pytest.mark.parametrize(
    "resp, is_anthropic",
    [
        ({"usage": {"cache_read_input_tokens": 7}}, True),
        ({"usage": {"prompt_tokens_details": {"cached_tokens": 7}}}, False),
        ({"usage": {"prompt_cache_hit_tokens": 7}}, False),
    ],
    ids=["anthropic", "openai", "deepseek"],
)
def test_a_positive_cache_count_is_evidence(resp, is_anthropic):
    assert probe._detect_cache(resp, is_anthropic) is True


def test_a_cache_count_beyond_float_range_is_checked_without_overflow():
    """A JSON integer past float range is positive, not an OverflowError.

    ``math.isfinite`` converts an int to float and raises for a 400-digit value,
    which would turn a provider-supplied count into an internal probe error.
    """
    assert probe._positive_count_observed(10**400) is True
    assert probe._detect_cache({"usage": {"prompt_cache_hit_tokens": 10**400}}) is True


@pytest.mark.parametrize(
    "resp, is_anthropic",
    [
        ({"usage": {"cache_read_input_tokens": True}}, True),
        ({"usage": {"prompt_tokens_details": {"cached_tokens": True}}}, False),
        ({"usage": {"prompt_cache_hit_tokens": True}}, False),
    ],
    ids=["anthropic", "openai", "deepseek"],
)
def test_response_meta_omits_a_boolean_cache_count(resp, is_anthropic):
    assert probe._extract_response_meta(resp, is_anthropic) == {}


# ── FIX 16: the probe reads the streaming parser's reasoning vocabulary ──────
#
# `thinking_content` is reasoning to `streaming.parse_openai_chunk`, but the
# probe only looked at `reasoning`/`reasoning_content`. A model whose reasoning
# arrives in that field was reported thinking=False: a declared Thinking badge
# was vetoed and the audit ran with --skip-reasoning. Both modules now read one
# vocabulary (`streaming.REASONING_FIELDS`), and these tests fail if a future
# field is recognized by only one of them.


@pytest.mark.parametrize("kind", ["tools", "json", "vision"])
def test_thinking_content_only_reasoning_asserts_thinking(monkeypatch, kind):
    """A response whose only reasoning spelling is `thinking_content` counts."""
    payloads = {
        "tools": {"choices": [{"message": {"content": "It is noon."}}]},
        "json": {"choices": [{"message": {"content": '{"ok": true}'}}]},
        "vision": {"choices": [{"message": {"content": "MW7X"}}]},
    }
    payloads[kind]["choices"][0]["message"]["thinking_content"] = "step by step"
    _install_probe(monkeypatch, _per_probe_handler(payloads))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is True
    assert result["reasoning_field"] == "thinking_content"
    assert result["response_meta"]["reasoning_field"] == "thinking_content"
    assert scheduler._probe_info_updates(result)["thinking"] == "enabled"


def test_vision_answer_delivered_in_thinking_content_still_counts(monkeypatch):
    """The image text can arrive in the field the model also uses for reasoning."""
    _install_probe(monkeypatch, _per_probe_handler({
        "tools": {"choices": [{"message": {"content": "It is noon."}}]},
        "json": {"choices": [{"message": {"content": '{"ok": true}'}}]},
        "vision": {"choices": [{"message": {
            "content": "I cannot display images.",
            "thinking_content": f"The label reads {probe._VISION_SECRET}.",
        }}]},
    }))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["supports_vision"] is True


# ── Anthropic vision text inside a thinking block ────────────────────────────
#
# The Anthropic vision parser read only `type == "text"` blocks while the
# OpenAI branch swept every reasoning field. A gateway that delivers the image
# description inside a `thinking` block was reported supports_vision=False, and
# `_probe_info_updates` persisted that clear over a declared capability in the
# same response that reported thinking=True. The `thinking` text joins the
# inspected text; `redacted_thinking` stays unread because its text is withheld
# (its `data` field is an opaque provider payload, not model output).

_THINKING_SECRET = f"The label reads {probe._VISION_SECRET}."
_THINKING_REFUSAL = "I cannot inspect images."


def _anthropic_vision_result(monkeypatch, content):
    """Run the probe against an Anthropic provider whose vision answer is `content`."""
    _install_probe(
        monkeypatch,
        _per_probe_handler({
            "tools": {"content": [{"type": "text", "text": "It is noon."}]},
            "json": {"content": [{"type": "text", "text": '{"ok": true}'}]},
            "vision": {"content": content, "stop_reason": "end_turn"},
        }),
        provider=_ANTHROPIC_PROVIDER,
    )
    return asyncio.run(probe.run_probe_test(_MODEL_KEY))


def test_anthropic_vision_answer_in_thinking_block_counts(monkeypatch):
    content = [
        {"type": "thinking", "thinking": _THINKING_SECRET, "signature": "sig"},
        {"type": "text", "text": ""},
    ]

    result = _anthropic_vision_result(monkeypatch, content)
    inspected = probe._vision_response_text({"content": content}, True)

    assert result["supports_vision"] is True
    assert scheduler._probe_info_updates(result)["supports_vision"] is True
    assert probe._VISION_SECRET.lower() in inspected


def test_anthropic_vision_answer_in_thinking_only_counts(monkeypatch):
    content = [{"type": "thinking", "thinking": _THINKING_SECRET, "signature": "sig"}]

    result = _anthropic_vision_result(monkeypatch, content)
    inspected = probe._vision_response_text({"content": content}, True)

    assert result["supports_vision"] is True
    assert scheduler._probe_info_updates(result)["supports_vision"] is True
    assert probe._VISION_SECRET.lower() in inspected


def test_anthropic_thinking_refusal_with_text_refusal_stays_negative(monkeypatch):
    content = [
        {"type": "thinking", "thinking": _THINKING_REFUSAL, "signature": "sig"},
        {"type": "text", "text": "I cannot display images."},
    ]

    result = _anthropic_vision_result(monkeypatch, content)
    inspected = probe._vision_response_text({"content": content}, True)

    assert result["supports_vision"] is False
    assert scheduler._probe_info_updates(result)["supports_vision"] is False
    assert probe._VISION_SECRET.lower() not in inspected


def test_anthropic_redacted_thinking_data_is_never_read_as_vision(monkeypatch):
    redacted_payload = f"opaque-{probe._VISION_SECRET}-redacted"
    content = [
        {"type": "redacted_thinking", "data": redacted_payload, "thinking": _THINKING_SECRET},
        {"type": "text", "text": "I cannot display images."},
    ]

    result = _anthropic_vision_result(monkeypatch, content)
    inspected = probe._vision_response_text({"content": content}, True)

    assert result["supports_vision"] is False
    assert scheduler._probe_info_updates(result)["supports_vision"] is False
    assert probe._VISION_SECRET.lower() not in inspected
    assert "opaque" not in inspected


@pytest.mark.parametrize(
    "block",
    [
        {"type": "thinking"},
        {"type": "thinking", "thinking": None},
        {"type": "thinking", "thinking": ["MW7X"]},
    ],
    ids=["missing", "null", "non-string"],
)
def test_anthropic_thinking_without_a_text_payload_is_not_vision(monkeypatch, block):
    """A missing or non-string `thinking` value is not inspected and cannot count."""
    content = [block, {"type": "text", "text": "I cannot display images."}]

    result = _anthropic_vision_result(monkeypatch, content)

    assert result["supports_vision"] is False
    assert scheduler._probe_info_updates(result)["supports_vision"] is False


def test_anthropic_text_block_with_the_secret_still_counts(monkeypatch):
    content = [{"type": "text", "text": _THINKING_SECRET}]

    result = _anthropic_vision_result(monkeypatch, content)

    assert result["supports_vision"] is True
    assert scheduler._probe_info_updates(result)["supports_vision"] is True


def test_anthropic_redacted_only_vision_response_makes_no_claim(monkeypatch):
    """Withheld text is not evidence that the model cannot see the image.

    A `redacted_thinking` block is inspectable (it proves the response is real)
    but its content is opaque, so the vision probe must leave the capability
    undecided instead of writing a durable `supports_vision=false` clear.
    """
    content = [{"type": "redacted_thinking", "data": f"opaque-{probe._VISION_SECRET}-redacted"}]

    result = _anthropic_vision_result(monkeypatch, content)

    assert result["supports_vision"] is None
    # The block is still reasoning evidence for the shared detection; only the
    # vision verdict stays undecided.
    assert result["thinking"] is True
    assert "supports_vision" not in scheduler._probe_info_updates(result)


def test_anthropic_empty_text_block_makes_no_vision_claim(monkeypatch):
    """An inspectable body whose only text is empty proves nothing either."""
    content = [{"type": "text", "text": "   "}]

    result = _anthropic_vision_result(monkeypatch, content)

    assert result["supports_vision"] is None
    assert "supports_vision" not in scheduler._probe_info_updates(result)


def test_probe_reads_the_streaming_parser_reasoning_vocabulary():
    """One owner: the probe imports the parser's vocabulary, it does not fork it."""
    assert probe.REASONING_FIELDS is streaming.REASONING_FIELDS


def test_streaming_parser_reads_no_reasoning_field_outside_the_vocabulary():
    """A new direct `delta.get("...")` in the parser must join the vocabulary."""
    tree = ast.parse(pathlib.Path(streaming.__file__).read_text(encoding="utf-8"))
    parser = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "parse_openai_chunk"
    )
    delta_keys = set()
    for node in ast.walk(parser):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "delta"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            delta_keys.add(node.args[0].value)

    assert "content" in delta_keys, "the parser no longer reads `delta.get`; update this guard"
    assert delta_keys - {"content"} <= set(streaming.REASONING_FIELDS), (
        f"parse_openai_chunk reads a reasoning field outside REASONING_FIELDS: "
        f"{sorted(delta_keys - {'content'} - set(streaming.REASONING_FIELDS))}"
    )


@pytest.mark.parametrize("field", probe.REASONING_FIELDS)
def test_every_vocabulary_field_is_reasoning_to_both_consumers(field):
    """Adding a field to the vocabulary obliges both readers to understand it."""
    message = {"content": "hi", field: "step by step"}
    resp = {"choices": [{"message": message}]}

    assert probe._detect_reasoning(resp) == field
    assert probe._extract_response_meta(resp, False)["reasoning_field"] == field
    assert "step by step" in probe._vision_response_text(resp, False)
    assert streaming.parse_openai_chunk(
        {"choices": [{"delta": {field: "step by step"}}]}
    )["reasoning"] == "step by step"


# ── FIX 15: a degenerate 200 payload is not a capability verdict ─────────────

_DEGENERATE_PAYLOADS = [{}, {"choices": []}, {"choices": [{}]}]


@pytest.mark.parametrize("payload", _DEGENERATE_PAYLOADS)
def test_degenerate_200_payload_keeps_every_capability_undecided(monkeypatch, payload):
    """An empty 200 proves nothing; it must not become a negative verdict."""
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, payload))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["supports_vision"] is None
    assert result["supports_structured_output"] is None
    assert result["supports_tools"] is None
    assert result["thinking"] is None
    assert scheduler._probe_info_updates(result) == {}


def test_degenerate_200_payload_does_not_clear_declared_capabilities(monkeypatch, fresh_db):
    from backend import db

    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, {}))
    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    db.update_model_info(_MODEL_KEY, {"supports_vision": 1, "supports_structured_output": 1},
                         overwrite=True)
    db.update_model_info(_MODEL_KEY, scheduler._probe_info_updates(result), overwrite=True)

    row = db.load_all_model_info()[_MODEL_KEY]
    assert bool(row["supports_vision"]) is True
    assert bool(row["supports_structured_output"]) is True


@pytest.mark.parametrize(
    ("content", "expected"),
    [("", None), ("I cannot see any image.", False)],
    ids=["empty-answer", "readable-refusal"],
)
def test_inspectable_non_answer_is_a_real_negative_verdict(monkeypatch, content, expected):
    """Only readable text can assert a negative; an empty answer claims nothing.

    A parsed message that fails the probe with readable prose is evidence, so
    False is allowed. An empty answer carries no readable text: it withholds
    its evidence exactly like a `redacted_thinking` block, and the probe must
    make no capability claim instead of writing a durable clear.
    """
    body = {"choices": [{"message": {"content": content}}]}
    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, body))

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["supports_vision"] is expected
    assert result["supports_structured_output"] is False
    if expected is None:
        assert "supports_vision" not in scheduler._probe_info_updates(result)
    else:
        assert scheduler._probe_info_updates(result)["supports_vision"] is False


# ── Anthropic content blocks: degenerate payloads and redacted reasoning ─────
#
# The Anthropic branch of `_inspectable_payload` accepted any `content` list,
# including `[]` and `[{}]`. A broken proxy answering 200 with an empty message
# therefore proved "no reasoning", "no vision", and "no structured output" at
# once, and `_probe_info_updates` wrote those clears over declared
# capabilities. Separately, `redacted_thinking` is a reasoning block whose
# text the provider withheld; treating it as "no reasoning" vetoed a declared
# Thinking value exactly like the degenerate payload did.

_ANTHROPIC_DEGENERATE_PAYLOADS = [
    {"content": []},
    {"content": [{}]},
    {"content": [{"foo": "bar"}]},
    {"content": ["text"]},
    {"content": "It is noon."},
    {},
]


@pytest.mark.parametrize(
    "payload",
    _ANTHROPIC_DEGENERATE_PAYLOADS,
    ids=["empty-content", "empty-block", "unknown-block", "non-dict-block",
         "content-not-a-list", "no-content-key"],
)
def test_degenerate_anthropic_200_leaves_every_capability_undecided(monkeypatch, payload):
    """A blockless Anthropic 200 proves nothing and must write no capability."""
    _install_probe(
        monkeypatch, lambda url, kwargs: _Resp(200, payload), provider=_ANTHROPIC_PROVIDER
    )

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["success"] is True
    assert result["supports_vision"] is None
    assert result["supports_structured_output"] is None
    assert result["thinking"] is None
    assert scheduler._probe_info_updates(result) == {}


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "text", "text": "It is noon."}],
        [{}, {"type": "text", "text": "It is noon."}],
    ],
    ids=["text-block", "text-block-beside-an-empty-one"],
)
def test_anthropic_text_block_is_a_real_negative_verdict(monkeypatch, content):
    """One genuine block is inspectable; the absent signals are then real negatives."""
    _install_probe(
        monkeypatch, lambda url, kwargs: _Resp(200, {"content": content}),
        provider=_ANTHROPIC_PROVIDER,
    )

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["supports_vision"] is False
    assert result["supports_structured_output"] is False
    assert result["thinking"] is False
    updates = scheduler._probe_info_updates(result)
    assert updates["supports_vision"] is False
    assert updates["supports_structured_output"] is False
    assert "thinking" not in updates


def test_anthropic_redacted_thinking_block_is_reasoning(monkeypatch):
    """A redacted block is reasoning; it must not veto a declared Thinking value.

    The provider withheld the reasoning text, not the fact that the model
    reasons. `reasoning_field` names the block type, like the OpenAI branch
    names the message field it read.
    """
    body = {
        "content": [{"type": "redacted_thinking", "data": "opaque-redacted-payload"}],
        "stop_reason": "end_turn",
    }
    _install_probe(
        monkeypatch, lambda url, kwargs: _Resp(200, body), provider=_ANTHROPIC_PROVIDER
    )

    result = asyncio.run(probe.run_probe_test(_MODEL_KEY))

    assert result["thinking"] is True
    assert result["reasoning_field"] == "redacted_thinking"
    assert scheduler._probe_info_updates(result)["thinking"] == "enabled"

    monkeypatch.setattr(st, "model_info_cache", {_MODEL_KEY: {"thinking": "enabled"}})
    monkeypatch.setattr(
        st, "model_cache", {_MODEL_KEY: {"last_probe_result": st.strip_internal(result)}}
    )
    register_models(_MODEL_KEY)
    assert stats.build_model_info_detail(_MODEL_KEY)["thinking"] == "enabled"


# ── FIX 16: provider metadata strings are bounded at every layer ─────────────


def test_extract_response_meta_truncates_every_provider_string():
    huge = "x" * 500_000
    meta = probe._extract_response_meta({
        "model": huge,
        "system_fingerprint": huge,
        "choices": [{"finish_reason": huge, "message": {"content": "hi"}}],
    })

    assert len(meta["response_model"]) == st.MAX_PROBE_META_LEN
    assert len(meta["system_fingerprint"]) == st.MAX_PROBE_META_LEN
    assert len(meta["finish_reason"]) == st.MAX_PROBE_META_LEN


def test_insert_probe_result_truncates_at_the_256_boundary(fresh_db):
    exact = "a" * st.MAX_PROBE_META_LEN
    over = "b" * (st.MAX_PROBE_META_LEN + 1)
    db_probe.insert_probe_result("P::m", {
        "ts_epoch": time.time(), "provider": "P", "success": True,
        "system_fingerprint": exact, "served_model": over,
        "response_meta": {"response_model": over},
    })

    latest = db_probe.get_latest_probe_results()["P::m"]

    assert latest["system_fingerprint"] == exact
    assert len(latest["served_model"]) == st.MAX_PROBE_META_LEN
    assert len(latest["response_meta"]["response_model"]) == st.MAX_PROBE_META_LEN


def test_probe_history_cannot_amplify_oversized_metadata(fresh_db, monkeypatch):
    import orjson

    huge = "S" * 500_000
    for i in range(3):
        db_probe.insert_probe_result("P::m", {
            "ts_epoch": time.time() + i, "provider": "P", "success": True,
            "system_fingerprint": huge, "served_model": huge,
            "response_meta": {"system_fingerprint": huge, "response_model": huge},
        })
    monkeypatch.setattr(st, "model_info_cache", {"P::m": {"context_window": 8192}})
    monkeypatch.setattr(st, "model_cache", {})
    register_models("P::m")

    response = asyncio.run(routes.get_model_info(None, model="P::m", history=1))
    rows = orjson.loads(response.body)["history"]

    assert len(response.body) < 20_000
    assert all(len(r["system_fingerprint"]) == st.MAX_PROBE_META_LEN for r in rows)


# ── M1: provider numerics beyond int64 cannot break the probe publish ────────

_HOSTILE_FINGERPRINT = "vllm-1-tp" + "9" * 30 + "-abcdef123"


def _hostile_probe_payload() -> dict:
    """A 200 response whose numerics exceed SQLite/orjson's signed 64-bit range.

    Both ingestion paths are in one payload: ``usage`` feeds ``response_meta``
    and ``system_fingerprint`` feeds ``parse_fingerprint().tensor_parallel``.
    """
    return {
        "model": "served-model",
        "system_fingerprint": _HOSTILE_FINGERPRINT,
        "usage": {"prompt_tokens_details": {"cached_tokens": 10**30}},
        "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
    }


def test_extract_response_meta_cannot_mint_a_number_beyond_int64():
    import orjson

    cases = (
        ("cached_tokens",
         {"model": "m", "usage": {"prompt_tokens_details": {"cached_tokens": 10**30}}}, False),
        ("cache_read_input_tokens",
         {"model": "m", "usage": {"cache_read_input_tokens": 10**30}}, True),
    )
    for key, resp, is_anthropic in cases:
        meta = probe._extract_response_meta(resp, is_anthropic)
        orjson.dumps(meta)  # TypeError "Integer exceeds 64-bit range" before the fix
        assert meta[key] is None, f"{key} survived ingestion unbounded"


def test_hostile_probe_numerics_publish_one_serialisable_sanitised_result(fresh_db, monkeypatch):
    """The exact object ``_run_probe_managed`` publishes must serialise.

    Before the fix the live ``probe_result`` broadcast raised TypeError (so no
    capability update ever reached a client) and the tensor-parallel degree made
    the metadata write raise, which also left the probe schedule unadvanced.
    """
    import orjson

    _install_probe(monkeypatch, lambda url, kwargs: _Resp(200, _hostile_probe_payload()))
    config.reload_config()
    scheduler._DISPATCH_BACKOFF.clear()
    st.model_cache.clear()
    st.model_info_cache.clear()
    st.model_cache[_MODEL_KEY] = {
        "status": "online", "last_probe_epoch": None, "last_probe_result": None,
    }
    published = []

    class _RecordingWS:
        async def broadcast(self, msg):
            published.append(msg)

    monkeypatch.setattr(scheduler, "ws_mgr", _RecordingWS())

    asyncio.run(scheduler._run_probe_managed(_MODEL_KEY))

    assert published, "the probe result was never published"
    message = published[0]
    assert message["type"] == "probe_result"
    result = message["result"]
    orjson.dumps(message)  # the whole frame must survive orjson
    orjson.dumps(st.strip_internal(result))

    assert result["response_meta"]["cached_tokens"] is None
    assert "tensor_parallel" not in result
    assert st.model_cache[_MODEL_KEY]["last_probe_epoch"] is not None

    stored = db_probe.get_latest_probe_results()[_MODEL_KEY]
    assert stored["response_meta"] == result["response_meta"]
    assert "tensor_parallel" not in stored


def test_insert_probe_result_sanitises_the_callers_object_before_a_refused_write(monkeypatch):
    """The publish contract holds even when the row is dropped."""
    import orjson

    from backend import db

    monkeypatch.setattr(db, "_write_conn", None)
    result = {"ts_epoch": 1.0, "response_meta": {"cached_tokens": 10**30}}

    assert db_probe.insert_probe_result("P::m", result) is False

    assert result["response_meta"] == {"cached_tokens": None}
    orjson.dumps(result)  # the caller's dict is publishable, not only the row


# ── FIX 17: URL logs never carry credentials or query secrets ───────────────


def test_safe_url_strips_userinfo_query_and_fragment():
    rendered = security.safe_url("https://user:pass@api.x.test/v1/chat?key=SECRET123#frag")

    assert rendered == "https://api.x.test/v1/chat"
    assert "SECRET123" not in rendered
    assert "user" not in rendered


def test_safe_url_is_bounded():
    assert len(security.safe_url(f"https://api.x.test/{'a' * 5000}")) == security.MAX_LOG_URL_LEN


def test_list_fetch_failure_log_never_contains_query_secrets(monkeypatch):
    class _Boom:
        async def get(self, url, **kwargs):
            raise RuntimeError("boom")

    errors = []
    monkeypatch.setattr(model_info, "log_error",
                        lambda msg, exc=None: errors.append(msg))

    asyncio.run(model_info._fetch_list_endpoint(
        _Boom(), "https://api.x.test/v1/models?key=SECRET123", {}, 5))

    assert errors
    assert all("SECRET123" not in msg for msg in errors)
    matches = [msg for msg in errors if "api.x.test/v1/models" in msg]
    assert len(matches) == 1, errors


# ── FIX 18: an empty transform result is not a declaration ──────────────────


def test_empty_modality_list_is_not_a_declaration():
    assert model_info._list_join([]) is None
    assert model_info.extract_model_info({"modalities": []}) == {}
    assert model_info.extract_model_info({"modalities": [""]}) == {}


def test_empty_modality_list_keeps_the_declared_value(fresh_db):
    from backend import db

    db.update_model_info("P::m", {"modalities": "text, image"}, overwrite=True)
    db.update_model_info("P::m", model_info.extract_model_info({"modalities": []}),
                         overwrite=True)

    assert db.load_all_model_info()["P::m"]["modalities"] == "text, image"


# ── FIX 19: numeric metadata never overflows or mints booleans ──────────────


def test_param_count_rejects_non_finite_and_absurd_inputs():
    assert model_info._param_count_from_str("1e999") is None
    assert model_info._param_count_from_str("nan") is None
    assert model_info._param_count_from_str("inf") is None
    assert model_info._param_count_from_str("9" * 400) is None
    assert model_info._param_count_from_str("7.6B") == "7.6B"
    assert model_info._param_count_from_str("7000000000") == "7B"


def test_numeric_param_count_outside_the_bound_is_dropped_not_formatted():
    """A provider number is bounded before int(); 10**400 raises in _fmt_params.

    ``math.isfinite(10**400)`` raises too, so the bound must be an int-space
    comparison. A 10**300 count would otherwise become a 292-character display
    string that is stored and served by /api/model-info.
    """
    for total in (10**400, 10**300, 10**16, 0, -5, True, False,
                  float("nan"), float("inf"), "1e12"):
        assert "param_count" not in model_info.extract_model_info({"total_params": total}), total
    assert model_info.extract_model_info({"total_params": 10**12})["param_count"] == "1.0T"
    assert model_info.extract_model_info({"total_params": 1_500_000_000})["param_count"] == "1.5B"


def test_hf_safetensors_total_outside_the_bound_is_dropped(monkeypatch):
    for total, expected in ((10**400, None), (10**300, None), (10**12, "1.0T")):
        payload = {"id": "org/model", "safetensors": {"total": total}}
        monkeypatch.setattr(
            st, "get_http_client",
            lambda payload=payload: _FakeClient(lambda url, kwargs: _Resp(200, payload)),
        )
        result = asyncio.run(model_info._fetch_hf_model("org/model", 5))
        assert result.get("param_count") == expected, total


def test_boolean_context_length_is_not_a_number():
    assert model_info.extract_model_info({"context_length": True}) == {}
    assert model_info.extract_model_info({"context_length": False}) == {}
    assert model_info.extract_model_info({"context_length": 8192}) == {"context_window": 8192}


def test_overflowing_parameter_size_does_not_drop_the_model(monkeypatch):
    """A bad count is dropped field-by-field, never the whole model's metadata."""
    payload = {"data": [{"id": "good", "details": {"parameter_size": "1e999"},
                         "context_length": 8192}]}
    _install_provider_fetch(monkeypatch, payload)

    result = asyncio.run(
        model_info.fetch_provider_models("P", {"api_url": "https://api.example.com/v1", "api_key": "k"})
    )

    assert result["good"]["context_window"] == 8192
    assert "param_count" not in result["good"]


# ── FIX 20: one malformed listing entry warns once, not once per URL ────────


def test_one_malformed_entry_warns_once_across_listing_urls(monkeypatch):
    payload = {"data": [{"id": 12345}]}
    calls = []

    def handler(url, kwargs):
        calls.append(url)
        return _Resp(200, payload)

    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(handler))
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    monkeypatch.setattr(st, "model_registry", [])
    warnings = []
    monkeypatch.setattr(model_info.log, "warning", lambda *a, **k: warnings.append(a))

    asyncio.run(model_info.fetch_provider_models(
        "P", {"api_url": "https://nano-gpt.example/v1", "api_key": "k"}))

    assert len([u for u in calls if "/models" in u]) == 2
    matches = [w for w in warnings if "non-string id" in w[0]]
    assert len(matches) == 1, warnings


# ── HuggingFace enrichment is bounded and remembers a miss ─────────────────
#
# `_hf_candidates` expanded every dash prefix across 33 org prefixes: 462 URLs
# for one long dashed model name. A 404 was never remembered, so every restart
# and config reload repeated the whole sequence per unresolved model, and the
# per-request timeout was not a total budget for the loop.


def _install_hf_404(monkeypatch):
    calls = []

    def handler(url, kwargs):
        calls.append(url)
        return _Resp(404)

    monkeypatch.setattr(st, "get_http_client", lambda: _FakeClient(handler))
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    return calls


def test_hf_candidates_are_capped_with_the_bare_name_first():
    long_id = "some-provider-a-very-long-model-name-that-has-many-dashes-v2-turbo-0421"
    candidates = model_info._hf_candidates(long_id)
    assert len(candidates) == model_info._HF_MAX_CANDIDATES
    assert candidates[0] == long_id, "the bare id must stay the first candidate"


def test_enrich_hf_second_run_makes_zero_requests(monkeypatch):
    calls = _install_hf_404(monkeypatch)
    entries = [{"id": "TestProv::hf-miss-model", "model_id":
                "a-very-long-unresolved-model-name-with-many-dashes-v9"}]
    model_info.clear_hf_cache()
    try:
        first = asyncio.run(model_info._enrich_hf(entries, model_info._HF_FIELDS))
        first_calls = len(calls)
        assert first == 0
        assert first_calls >= 1, (
            "the first run made no request at all - a zero-request test proves nothing")
        miss_key = model_info._normalize_hf_key(entries[0]["model_id"])
        assert miss_key in model_info._hf_miss_cache, (
            "the resolved 404 was not remembered; the second run's 'zero calls' "
            "would only mean enrichment did nothing")
        assert first_calls <= model_info._HF_MAX_CANDIDATES + 1, (
            f"one model probed {first_calls} URLs")

        second = asyncio.run(model_info._enrich_hf(entries, model_info._HF_FIELDS))
        assert second == 0
        assert len(calls) == first_calls, (
            "a remembered miss must not be re-probed on the next enrichment run")
    finally:
        model_info.clear_hf_cache()


def test_hf_miss_cache_expires(monkeypatch):
    """A remembered miss is a TTL cache, not a permanent verdict.

    Enrichment is best-effort and can fail on a transient network error; a
    process-lifetime negative entry would hide the model's metadata until the
    next restart even after the network recovered.
    """
    calls = _install_hf_404(monkeypatch)
    entries = [{"id": "TestProv::ttl-miss", "model_id": "ttl-miss-model-v1"}]
    monkeypatch.setattr(model_info, "_HF_MISS_TTL_S", 0.0)
    model_info.clear_hf_cache()
    try:
        assert asyncio.run(model_info._enrich_hf(entries, model_info._HF_FIELDS)) == 0
        first_calls = len(calls)
        assert first_calls > 0
        assert asyncio.run(model_info._enrich_hf(entries, model_info._HF_FIELDS)) == 0
        assert len(calls) > first_calls, "an expired miss must be probed again"
    finally:
        model_info.clear_hf_cache()


def test_hf_budget_timeout_is_not_cached_as_a_miss(monkeypatch):
    """A timeout is transient; only a completed miss may be remembered."""
    class _StalledClient:
        max_redirects = 20

        def build_request(self, method, url, **kwargs):
            return _Request(method, url, kwargs)

        async def send(self, request, **kwargs):
            await asyncio.sleep(30)

    monkeypatch.setattr(st, "get_http_client", lambda: _StalledClient())
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    monkeypatch.setattr(model_info, "_HF_CANDIDATE_BUDGET_S", 0.1)
    model_info.clear_hf_cache()
    try:
        assert asyncio.run(model_info._fetch_hf_for_model("stalled-cache-model", 5.0)) is None
        assert model_info._hf_miss_cache == {}, "a timeout must not become a negative cache entry"
    finally:
        model_info.clear_hf_cache()


def test_hf_candidate_loop_has_a_total_budget(monkeypatch):
    """The per-request timeout does not bound a client that ignores it."""
    class _StalledClient:
        max_redirects = 20

        def build_request(self, method, url, **kwargs):
            return _Request(method, url, kwargs)

        async def send(self, request, **kwargs):
            await asyncio.sleep(30)

    monkeypatch.setattr(st, "get_http_client", lambda: _StalledClient())
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    monkeypatch.setattr(model_info, "_HF_CANDIDATE_BUDGET_S", 0.2)
    model_info.clear_hf_cache()
    started = time.monotonic()
    try:
        result = asyncio.run(model_info._fetch_hf_for_model("stalled-model", 5.0))
    finally:
        model_info.clear_hf_cache()
    elapsed = time.monotonic() - started
    assert result is None
    assert elapsed < 2.0, f"candidate loop ran {elapsed:.1f}s despite a 0.2s budget"


# ── Provider title/description are bounded at ingestion ────────────────────
#
# A 400 KB <title> and a 300 KB description were stored in SQLite and served to
# every dashboard client through /api/providers and /api/model-info.


def test_provider_text_is_truncated_at_metadata_ingestion(fresh_db):
    import json

    from backend import db, stats

    long_description = "D" * 300_000
    info = model_info.extract_model_info({
        "description": long_description,
        "display_name": "N" * 300_000,
    })
    assert len(info["description"]) == st.MAX_PROVIDER_TEXT_LEN
    assert len(info["display_name"]) == st.MAX_PROVIDER_TEXT_LEN

    title = favicons._extract_title("<title>" + "T" * 400_000 + "</title>")
    assert len(title) == st.MAX_PROVIDER_TEXT_LEN

    key = "TestProv::bounded-text"
    register_models(key)
    asyncio.run(asyncio.to_thread(db.update_model_info, key, info, True))
    stored = asyncio.run(asyncio.to_thread(db.load_all_model_info))[key]
    assert len(stored["description"]) == st.MAX_PROVIDER_TEXT_LEN

    st.model_info_cache[key] = stored
    try:
        detail = stats.build_model_info_detail(key)
        assert detail is not None
        payload = json.dumps(detail)
        assert len(detail["description"]) <= st.MAX_PROVIDER_TEXT_LEN
        assert "D" * (st.MAX_PROVIDER_TEXT_LEN + 1) not in payload
    finally:
        st.model_info_cache.pop(key, None)


# ── Every free-text metadata field is bounded, not just description ─────────
#
# Only description/display_name were bounded: owner, license, tokenizer,
# served_by, architecture, modalities, and quantization reached SQLite and every
# API response at 200 KB. The bounded set is now derived from the schema, so a
# new string field is covered without editing a second list.

_NAMED_TEXT_FIELDS = frozenset({
    "architecture", "license", "modalities", "owner", "quantization",
    "served_by", "tokenizer",
})


def _text_rule_paths():
    """(canonical, provider path) for every text-producing metadata rule."""
    numeric = set(model_info._CANONICAL_NUMERIC_BOUNDS)
    boolean = set(st.MODEL_INFO_BOOL_FIELDS)
    return [
        (rule.canonical, rule.pattern)
        for rule in model_info._RULES + model_info._SUFFIX_RULES
        if rule.canonical in st.MODEL_INFO_FIELDS
        and rule.canonical not in numeric
        and rule.canonical not in boolean
    ]


_TEXT_RULE_PATHS = _text_rule_paths()


def _nested(path: str, value):
    node = value
    for part in reversed(path.split(".")):
        node = {part: node}
    return node


def test_text_rule_set_covers_every_field_that_used_to_survive():
    assert {canonical for canonical, _ in _TEXT_RULE_PATHS} >= _NAMED_TEXT_FIELDS


@pytest.mark.parametrize(
    ("canonical", "path"), _TEXT_RULE_PATHS,
    ids=[f"{c}:{p}" for c, p in _TEXT_RULE_PATHS])
def test_every_text_metadata_rule_is_bounded(canonical, path):
    info = model_info.parse_model_object(_nested(path, "X" * 200_000))
    value = info.get(canonical)
    assert value is None or (
        isinstance(value, str) and len(value) <= st.MAX_PROVIDER_TEXT_LEN
    ), f"{canonical} from {path} escaped the producer bound"


@pytest.mark.parametrize("canonical", sorted(_NAMED_TEXT_FIELDS))
def test_named_text_metadata_field_is_truncated_to_the_cap(canonical):
    path = next(p for c, p in _TEXT_RULE_PATHS if c == canonical)
    info = model_info.parse_model_object(_nested(path, "X" * 200_000))
    assert len(info[canonical]) == st.MAX_PROVIDER_TEXT_LEN


def test_bounded_free_text_reaches_sqlite_and_every_served_shape(fresh_db):
    """The producer bound holds through persistence and both API shapes."""
    from backend import db, stats

    big = "X" * 200_000
    raw = {}
    for _canonical, path in _TEXT_RULE_PATHS:
        raw.update(_nested(path, big))
    info = model_info.parse_model_object(raw)
    for field in _NAMED_TEXT_FIELDS | {"description", "display_name"}:
        assert field in info, f"{field} was not produced by the rule set"
        assert len(info[field]) <= st.MAX_PROVIDER_TEXT_LEN
    # `thinking` accepts any non-boolean string (normalize_thinking), so the
    # producer bound must cover it even though no FieldRule path emits one.
    assert len(model_info._bound_text_fields({"thinking": big})["thinking"]) == (
        st.MAX_PROVIDER_TEXT_LEN)

    key = "TestProv::bounded-free-text"
    register_models(key)
    asyncio.run(asyncio.to_thread(db.update_model_info, key, info, True))
    stored = asyncio.run(asyncio.to_thread(db.load_all_model_info))[key]
    for name, value in stored.items():
        if isinstance(value, str):
            assert len(value) <= st.MAX_PROVIDER_TEXT_LEN, name

    st.model_info_cache[key] = stored
    try:
        summary = stats.build_model_info_summary()[key]
        for name, value in summary.items():
            if isinstance(value, str):
                assert len(value) <= st.MAX_PROVIDER_TEXT_LEN, name
        assert len(summary["quantization"]) == st.MAX_PROVIDER_TEXT_LEN

        detail = stats.build_model_info_detail(key)
        assert detail is not None
        for name, value in detail.items():
            if isinstance(value, str):
                assert len(value) <= st.MAX_PROVIDER_TEXT_LEN, name
        assert len(detail["served_by"]) == st.MAX_PROVIDER_TEXT_LEN
    finally:
        st.model_info_cache.pop(key, None)
