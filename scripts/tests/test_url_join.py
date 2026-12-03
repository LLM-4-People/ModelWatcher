"""One URL-join owner for API bases that carry a query string.

Every consumer that appends an endpoint path to a provider's ``api_url`` used
to concatenate the raw string, so ``https://host/v1?api-version=2024`` became
``https://host/v1?api-version=2024/chat/completions``. These tests pin the one
shared helper and each consumer that builds a request URL: the streaming
endpoint (already covered in ``test_measurement_units.py``) plus the probe,
model-metadata, and audit paths. No network is used: probe and metadata calls
get a fake HTTP transport, and the SynBad child is faked or never spawned.
"""

import asyncio
import json

import httpx
import pytest

import backend.state as st
from backend import audit, model_info, probe

# ── state.join_endpoint: one owner for path + query joining ─────────────────


@pytest.mark.parametrize(
    ("base", "endpoint", "query", "expected"),
    [
        # Bare host and trailing slash.
        ("https://api.example.com", "/chat/completions", None,
         "https://api.example.com/chat/completions"),
        ("https://api.example.com/", "/chat/completions", None,
         "https://api.example.com/chat/completions"),
        # Path prefix, with and without a trailing slash.
        ("https://api.example.com/v1", "/chat/completions", None,
         "https://api.example.com/v1/chat/completions"),
        ("https://api.example.com/v1/", "/chat/completions", None,
         "https://api.example.com/v1/chat/completions"),
        # A base query is preserved verbatim, after the appended path.
        ("https://api.example.com/v1?api-version=2024-01", "/chat/completions", None,
         "https://api.example.com/v1/chat/completions?api-version=2024-01"),
        # Extra mapping with and without a base query; mapping order is kept.
        ("https://api.example.com/v1", "/models", {"detailed": "true"},
         "https://api.example.com/v1/models?detailed=true"),
        ("https://api.example.com/v1?api-version=2024-01", "/models",
         {"detailed": "true", "b": "2"},
         "https://api.example.com/v1/models?api-version=2024-01&detailed=true&b=2"),
        # A raw query string is normalized once inside the helper.
        ("https://api.example.com/v1", "/models", "?detailed=true",
         "https://api.example.com/v1/models?detailed=true"),
        ("https://api.example.com/v1?api-version=2024-01", "/models",
         "detailed=true",
         "https://api.example.com/v1/models?api-version=2024-01&detailed=true"),
        # A fragment is never part of a request target.
        ("https://api.example.com/v1?api-version=2024-01#frag",
         "/chat/completions", None,
         "https://api.example.com/v1/chat/completions?api-version=2024-01"),
        # An empty base is returned unchanged instead of raising.
        ("", "/models", None, ""),
    ],
)
def test_join_endpoint_appends_to_the_path_and_keeps_the_query(
        base, endpoint, query, expected):
    assert st.join_endpoint(base, endpoint, query=query) == expected


def test_join_endpoint_does_not_double_encode_a_mapping():
    joined = st.join_endpoint(
        "https://api.example.com/v1",
        "/models",
        query={"filter": "a b&c"},
    )
    assert joined == "https://api.example.com/v1/models?filter=a+b%26c"


# ── Probe: all four request kinds use the shared join ───────────────────────


class _ProbeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload
        self._content = json.dumps(payload).encode()

    def json(self):
        return self._payload

    async def aiter_bytes(self):
        yield self._content

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _ProbeClient:
    def __init__(self, payload):
        self._payload = payload
        self.urls = []

    def stream(self, method, url, **kwargs):
        self.urls.append(url)
        return _ProbeResponse(self._payload)


@pytest.mark.parametrize(
    ("base", "is_anthropic", "expected"),
    [
        ("https://api.example.com/v1?api-version=2024-01", False,
         "https://api.example.com/v1/chat/completions?api-version=2024-01"),
        ("https://api.anthropic.example/v1?api-version=2024-01", True,
         "https://api.anthropic.example/v1/messages?api-version=2024-01"),
        ("https://api.example.com/v1", False,
         "https://api.example.com/v1/chat/completions"),
    ],
)
def test_probe_requests_join_the_endpoint_after_a_query_bearing_base(
        base, is_anthropic, expected):
    payload = (
        {"content": [{"type": "text", "text": '{"ok": true}'}]}
        if is_anthropic
        else {"choices": [{"message": {"content": '{"ok": true}'}}]}
    )
    client = _ProbeClient(payload)

    async def run():
        return await asyncio.gather(
            probe._probe_tools(client, base, {}, "m", 5, 16, is_anthropic, "both"),
            probe._probe_vision(client, base, {}, "m", 5, 16, is_anthropic, "both"),
            probe._probe_json_mode(client, base, {}, "m", 5, 16, is_anthropic, "both"),
        )

    asyncio.run(run())

    assert client.urls == [expected, expected, expected]


# ── Model metadata: listing, detailed listing, detail, alternates, fallback ─


class _MetaResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = {}
        self.has_redirect_location = False
        self.next_request = None
        self._content = json.dumps(payload).encode() if payload is not None else b""

    def json(self):
        return self._payload

    async def aiter_bytes(self):
        yield self._content

    async def aclose(self):
        pass


class _MetaClient:
    """The ``build_request``/``send`` pair ``_metadata_request`` drives."""

    max_redirects = 20

    def __init__(self, handler):
        self._handler = handler
        self.requests = []

    def build_request(self, method, url, **kwargs):
        request = httpx.Request(method, url)
        self.requests.append(str(request.url))
        return request

    async def send(self, request, **kwargs):
        response = self._handler(str(request.url))
        if asyncio.iscoroutine(response):
            response = await response
        return response


def _install_metadata(monkeypatch, handler):
    client = _MetaClient(handler)
    monkeypatch.setattr(st, "get_http_client", lambda: client)
    monkeypatch.setattr(st.c, "http_connect_timeout", 5, raising=False)
    return client


def _list_then_detail(url):
    path = url.split("?", 1)[0]
    if path.endswith("/models"):
        return _MetaResponse(200, {"data": [{"id": "m1", "context_length": 4096}]})
    return _MetaResponse(200, {"id": "m1", "context_length": 8192})


def test_model_listing_and_detail_preserve_the_base_query(monkeypatch):
    monkeypatch.setattr(st, "model_registry", [
        {"id": "P::m1", "provider": "P", "model_id": "m1", "name": "m1"},
    ])
    client = _install_metadata(monkeypatch, _list_then_detail)

    result = asyncio.run(model_info.fetch_provider_models(
        "P",
        {"api_url": "https://api.example.com/v1?api-version=2024-01", "api_key": "k"},
    ))

    assert "https://api.example.com/v1/models?api-version=2024-01" in client.requests
    assert ("https://api.example.com/v1/models/m1?api-version=2024-01"
            in client.requests)
    assert result["m1"]["context_window"] == 4096


def test_model_detailed_listing_preserves_the_base_query(monkeypatch):
    monkeypatch.setattr(st, "model_registry", [])
    client = _install_metadata(
        monkeypatch,
        lambda url: _MetaResponse(200, {"data": [{"id": "m1", "context_length": 4096}]}),
    )

    asyncio.run(model_info.fetch_provider_models(
        "P",
        {"api_url": "https://nano-gpt.example/v1?api-version=2024-01", "api_key": "k"},
    ))

    assert client.requests == [
        "https://nano-gpt.example/v1/models?api-version=2024-01&detailed=true",
        "https://nano-gpt.example/v1/models?api-version=2024-01",
    ]


def test_model_alternate_and_ollama_show_paths_keep_the_base_query(monkeypatch):
    monkeypatch.setattr(st, "model_registry", [
        {"id": "Ollama::m1", "provider": "Ollama", "model_id": "m1", "name": "m1"},
    ])
    client = _install_metadata(
        monkeypatch,
        lambda url: _MetaResponse(200, {"data": [{"id": "m1", "context_length": 4096}]})
        if url.split("?", 1)[0].endswith(("/models", "/api/tags"))
        else _MetaResponse(200, {"id": "m1", "context_length": 8192}),
    )

    asyncio.run(model_info.fetch_provider_models(
        "Ollama",
        {"api_url": "https://ollama.example/v1?api-version=2024-01", "api_key": "k"},
    ))

    assert "https://ollama.example/v1/models?api-version=2024-01" in client.requests
    assert "https://ollama.example/api/tags?api-version=2024-01" in client.requests
    assert "https://ollama.example/api/show?api-version=2024-01" in client.requests


def test_model_per_model_fallback_keeps_the_model_api_query(monkeypatch):
    monkeypatch.setattr(st, "model_registry", [
        {
            "id": "P::fallback",
            "provider": "P",
            "model_id": "fallback",
            "name": "fallback",
            "api_url": "https://model.example/v1?key=abc",
        },
    ])

    def handler(url):
        if url.startswith("https://model.example/"):
            return _MetaResponse(
                200, {"data": [{"id": "fallback", "context_length": 8192}]}
            )
        return _MetaResponse(404)

    client = _install_metadata(monkeypatch, handler)

    result = asyncio.run(model_info.fetch_provider_models(
        "P", {"api_url": "https://api.example.com/v1", "api_key": "k"},
    ))

    assert result["fallback"]["context_window"] == 8192
    assert "https://model.example/v1/models?key=abc" in client.requests
    # The no-query provider base stays exactly as it was.
    assert "https://api.example.com/v1/models" in client.requests


# ── Audit: a query-bearing base is skipped, a clean base is passed through ──


def _audit_provider(api_url):
    return {"name": "Provider One", "api_key": "k", "api_url": api_url}


class _Stream:
    def __init__(self, data=b""):
        self._data = data

    async def read(self, n=-1):
        data, self._data = self._data, b""
        return data


class _Proc:
    returncode = None
    pid = 4242
    stdout = _Stream()
    stderr = _Stream()

    def kill(self):
        self.returncode = -9

    async def wait(self):
        self.returncode = 0
        return 0


@pytest.mark.parametrize("base", [
    "https://api.example.com/v1?api-version=2024-01",
    "https://api.example.com/v1?",   # empty query: still not path text
])
def test_audit_skips_a_query_bearing_base_with_one_provider_named_warning(
        monkeypatch, tmp_path, base):
    bin_path = tmp_path / "synbad"
    bin_path.write_text("")
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(bin_path))
    monkeypatch.setattr(st.c, "audit_suites", {}, raising=False)
    monkeypatch.setattr(st.c, "test_timeout", 5, raising=False)

    async def must_not_spawn(*args, **kwargs):
        raise AssertionError(f"the audit runner spawned with a query-bearing base: {args}")

    monkeypatch.setattr(audit.asyncio, "create_subprocess_exec", must_not_spawn)

    warnings = []

    class _Log:
        def warning(self, msg, *args):
            warnings.append(msg % args if args else msg)

        def debug(self, *args, **kwargs):
            return None

    monkeypatch.setattr(st, "log", _Log())

    result = asyncio.run(audit._run_synbad_suite(
        _audit_provider(base), "m", "P::m",
    ))

    assert result["success"] is False
    assert "query" in result["error"]
    assert len(warnings) == 1, warnings
    assert "Provider One" in warnings[0]
    assert "audit runner cannot carry" in warnings[0]
    assert "api.example.com" not in warnings[0]


def test_audit_clean_base_is_passed_to_synbad_unchanged(monkeypatch, tmp_path):
    bin_path = tmp_path / "synbad"
    bin_path.write_text("")
    monkeypatch.setattr(audit, "_SYNBAD_BIN", str(bin_path))
    monkeypatch.setattr(audit, "_get_synbad_version", lambda: "test")
    monkeypatch.setattr(st.c, "audit_suites", {}, raising=False)
    monkeypatch.setattr(st.c, "test_timeout", 5, raising=False)

    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _Proc()

    monkeypatch.setattr(audit.asyncio, "create_subprocess_exec", fake_exec)

    asyncio.run(audit._run_synbad_suite(
        _audit_provider("https://api.example.com/v1/"), "m", "P::m",
    ))

    assert len(calls) == 1
    cmd = calls[0]
    assert "--base-url" in cmd
    assert cmd[cmd.index("--base-url") + 1] == "https://api.example.com/v1"
