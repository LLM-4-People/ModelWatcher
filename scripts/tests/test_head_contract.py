"""HEAD is mandatory for every GET resource, and a 405 names every method served.

RFC 9110 §9.1: "All general-purpose servers MUST support the methods GET and
HEAD." §9.3.2: a HEAD response must carry the same header fields as the GET
response, without content. The pre-fix tree answered HEAD with 405 on every
FastAPI GET route, and the static mount shadowed the templated ``/frontend/*``
GETs (different media type, ETag, and template state), while a 405 kept only the
first partial route match, so ``/api/push/subscribe`` advertised ``POST`` and
dropped its ``DELETE`` sibling.

These checks use raw ASGI on purpose: ``httpx`` discards HEAD bodies, so a
content frame leaking out of the application is invisible through
``TestClient``. The receive helper delivers one ``http.request`` and then blocks;
replaying ``http.request`` forever makes ``FileResponse``'s disconnect listener
spin.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

from backend import http_utils, push_routes, routes
from backend.main import app
from backend.middleware import HeadMethodMiddleware

ROOT = Path(__file__).resolve().parents[2]
MAIN_SOURCE = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")

# One representation, two methods: every header that describes the entity or
# its transfer. `content-security-policy` is excluded because its nonce is
# per-request by design.
COMPARED_HEADERS = (
    "content-type", "etag", "vary", "cache-control",
    "content-encoding", "content-length",
)

PUSH_OPERATIONS = (
    ("/api/push/subscribe", "post"),
    ("/api/push/subscribe", "delete"),
    ("/api/push/preferences", "put"),
    ("/api/push/test", "post"),
    ("/api/push/validate", "get"),
)


async def _request(method, path, *, headers=None, content_length=None,
                   application=None, allow_raise=False):
    """Drive the ASGI app once and return status, headers, body, and frames.

    ``allow_raise`` exists for the unhandled-500 path: ``ServerErrorMiddleware``
    always re-raises after the registered handler's response has been sent.
    """
    raw_path, _, query = path.partition("?")
    request_headers = [(b"host", b"testserver")]
    for name, value in (headers or {}).items():
        request_headers.append((name.lower().encode(), value.encode()))
    if content_length is not None:
        request_headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": raw_path,
        "raw_path": raw_path.encode(), "query_string": query.encode(),
        "headers": request_headers, "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80), "state": {},
    }
    sent = {"status": None, "headers": {}, "body": b"", "content": [], "raised": False}
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        # Never replay http.request: FileResponse streams the file while it
        # waits for a disconnect, so a replayed request makes it spin.
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
            sent["headers"] = {
                key.decode().lower(): value.decode()
                for key, value in message.get("headers", [])
            }
        elif message["type"] in ("http.response.body", "http.response.pathsend"):
            body = message.get("body", b"")
            sent["content"].append((message["type"], body))
            sent["body"] += body

    try:
        await asyncio.wait_for((application or app)(scope, receive, send), 20)
    except Exception:
        if not allow_raise or sent["status"] is None:
            raise
        sent["raised"] = True
    return sent


def _call(method, path, **kwargs):
    return asyncio.run(_request(method, path, **kwargs))


def _pair(path, **kwargs):
    return _call("GET", path, **kwargs), _call("HEAD", path, **kwargs)


def _assert_head_is_content_free(head):
    assert head["body"] == b"", "HEAD must carry no content at the ASGI boundary"
    for frame_type, body in head["content"]:
        assert frame_type == "http.response.body", frame_type
        assert body == b"", "a HEAD body frame carried content"


@pytest.fixture
def built_css(tmp_path, monkeypatch):
    """Point the CSS route at a real artifact; the deployment path may be absent."""
    import backend.state as st

    artifact = tmp_path / "tailwind.min.css"
    artifact.write_bytes(b"/* head-contract bundle */\n")
    monkeypatch.setattr(st, "BUILT_CSS_PATH", artifact)
    return artifact


# ── Every GET surface answers HEAD with the GET representation ──────────────

MATRIX = (
    "/",
    "/sw.js",
    "/api/metrics",
    "/api/config",
    "/api/providers",
    "/api/model-info",
    "/frontend/js/app.js",
    "/frontend/manifest.json",
    "/frontend/tailwind.min.css",
    "/frontend/icon-32.png",
    "/api/docs",
    "/api/openapi.json",
    "/api/redoc",
)


def test_head_matches_get_on_every_get_surface(fresh_db, built_css):
    """HEAD == GET in status and representation headers, with zero content."""
    problems = []
    for path in MATRIX:
        get, head = _pair(path)
        diffs = [name for name in COMPARED_HEADERS
                 if get["headers"].get(name) != head["headers"].get(name)]
        if get["status"] != head["status"] or diffs or head["body"] != b"":
            problems.append(
                f"{path}: GET {get['status']}/{len(get['body'])}B "
                f"HEAD {head['status']}/{len(head['body'])}B header-diffs={diffs}")
        _assert_head_is_content_free(head)
    assert not problems, "\n".join(problems)


def test_get_is_not_changed_by_the_head_owner(fresh_db, built_css):
    """The shim must be invisible to GET: same status, real content."""
    get, _ = _pair("/api/metrics")
    assert get["status"] == 200
    assert get["body"].startswith(b"{")
    assert get["headers"]["content-length"] == str(len(get["body"]))

    page, _ = _pair("/")
    assert page["status"] == 200
    assert b"<html" in page["body"].lower()


def test_404_head_matches_get(fresh_db):
    """The static mount used to shadow serve_js for HEAD and change the 404 shape."""
    for path in ("/api/metrics?model=NoSuch::model",
                 "/frontend/js/no-such-module.js"):
        get, head = _pair(path)
        assert get["status"] == head["status"] == 404, path
        for name in COMPARED_HEADERS:
            assert get["headers"].get(name) == head["headers"].get(name), (path, name)
        assert head["body"] == b"", path


def test_explicit_conditional_head_returns_the_get_status(fresh_db):
    """A HEAD with If-None-Match must reach the same conditional path as GET."""
    for path in ("/api/providers", "/frontend/js/app.js"):
        first, _ = _pair(path)
        etag = first["headers"]["etag"]
        get_304 = _call("GET", path, headers={"If-None-Match": etag})
        head_304 = _call("HEAD", path, headers={"If-None-Match": etag})
        assert get_304["status"] == head_304["status"] == 304, path
        for name in ("etag", "vary", "cache-control", "content-type"):
            assert get_304["headers"].get(name) == head_304["headers"].get(name), (path, name)
        assert head_304["body"] == b"", path
        _assert_head_is_content_free(head_304)


# ── 405 Allow: every sibling route, deterministic order ─────────────────────


def _allow(method, path):
    response = _call(method, path)
    assert response["status"] == 405, (method, path, response["status"])
    return response["headers"].get("allow"), response


def test_405_allow_is_the_union_of_sibling_routes():
    """Starlette keeps only the first partial match; the handler must union."""
    assert _allow("GET", "/api/push/subscribe")[0] == "DELETE, POST"
    assert _allow("PUT", "/api/push/subscribe")[0] == "DELETE, POST"
    assert _allow("PATCH", "/api/push/subscribe")[0] == "DELETE, POST"
    assert _allow("GET", "/api/push/preferences")[0] == "PUT"
    assert _allow("GET", "/api/push/test")[0] == "POST"
    allow, response = _allow("HEAD", "/api/push/subscribe")
    assert allow == "DELETE, POST", "HEAD is rewritten to GET; the union still applies"
    _assert_head_is_content_free(response)


def test_405_allow_reports_head_for_a_get_resource():
    """F1 makes HEAD real for every GET route, so it belongs in Allow."""
    assert _allow("DELETE", "/api/config")[0] == "GET, HEAD"
    assert _allow("POST", "/frontend/icon-32.png")[0] == "GET, HEAD"


def test_405_allow_unions_two_synthetic_routes_in_sorted_order():
    """A path served by two routes reports both, sorted, with no duplicates."""

    def noop():
        return None

    first = APIRoute("/__allow-union", noop, methods=["PATCH"], include_in_schema=False)
    second = APIRoute("/__allow-union", noop, methods=["DELETE"], include_in_schema=False)
    app.router.routes.extend([first, second])
    try:
        assert _allow("GET", "/__allow-union")[0] == "DELETE, PATCH"
        allow, response = _allow("HEAD", "/__allow-union")
        assert allow == "DELETE, PATCH"
        _assert_head_is_content_free(response)
    finally:
        for route in (first, second):
            app.router.routes.remove(route)

    # The synthetic path is gone; the router must not remember it.
    response = _call("GET", "/__allow-union")
    assert response["status"] == 404


# ── Transport responses keep their status and lose their content ────────────


def test_head_413_and_503_keep_the_middleware_status_without_content(monkeypatch):
    def response(method, path, **kwargs):
        return _call(method, path, **kwargs)

    for method in ("GET", "HEAD"):
        oversized = response(method, "/api/client-error", content_length=2 * 1024 * 1024)
        assert oversized["status"] == 413, method
        assert oversized["headers"]["content-type"].startswith("application/json")
    get_413 = response("GET", "/api/client-error", content_length=2 * 1024 * 1024)
    head_413 = response("HEAD", "/api/client-error", content_length=2 * 1024 * 1024)
    for name in COMPARED_HEADERS:
        assert get_413["headers"].get(name) == head_413["headers"].get(name), name
    _assert_head_is_content_free(head_413)

    import backend.state as st

    monkeypatch.setattr(st.c, "max_connections", 0)
    get_503 = response("GET", "/health")
    head_503 = response("HEAD", "/health")
    assert get_503["status"] == head_503["status"] == 503
    for name in COMPARED_HEADERS:
        assert get_503["headers"].get(name) == head_503["headers"].get(name), name
    _assert_head_is_content_free(head_503)
    # The liveness exemption is independent of the method.
    assert response("HEAD", "/livez")["status"] == 200


def test_head_500_has_no_body_because_the_owner_is_outside_server_error():
    """A user middleware leaves the unhandled-500 body in place (measured 33 B)."""

    async def boom():
        raise RuntimeError("head-contract boom")

    route = APIRoute("/__head-contract-boom", boom, methods=["GET"], include_in_schema=False)
    app.router.routes.append(route)
    try:
        get = _call("GET", "/__head-contract-boom", allow_raise=True)
        head = _call("HEAD", "/__head-contract-boom", allow_raise=True)
    finally:
        app.router.routes.remove(route)

    assert get["status"] == head["status"] == 500
    assert get["body"] == b'{"error":"Internal Server Error"}'
    assert get["raised"] is True and head["raised"] is True
    for name in COMPARED_HEADERS:
        assert get["headers"].get(name) == head["headers"].get(name), name
    _assert_head_is_content_free(head)


# ── The shim itself ─────────────────────────────────────────────────────────


def _shim_run(inner, scope):
    seen = []
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        seen.append(message)

    asyncio.run(HeadMethodMiddleware(inner)(scope, receive, send))
    return seen


def test_head_shim_converts_pathsend_and_every_body_frame_to_empty():
    """A pathsend-capable server would otherwise still transfer the file."""

    async def inner(scope, receive, send):
        assert scope["method"] == "GET"
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-length", b"7"), (b"x-test", b"1")]})
        await send({"type": "http.response.pathsend", "path": "/tmp/head-contract"})
        await send({"type": "http.response.body", "body": b"tail", "more_body": False})

    seen = _shim_run(inner, {"type": "http", "method": "HEAD", "headers": [], "state": {}})
    assert [message["type"] for message in seen] == [
        "http.response.start", "http.response.body", "http.response.body",
    ]
    assert seen[0]["headers"] == [(b"content-length", b"7"), (b"x-test", b"1")]
    assert all(message["body"] == b"" for message in seen[1:])
    assert seen[1]["more_body"] is False and seen[2]["more_body"] is False


def test_head_shim_preserves_more_body_and_the_outer_scope():
    """Streaming stays streaming for the server; the client's scope is untouched."""
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope["method"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        await send({"type": "http.response.body", "body": b"b", "more_body": False})

    scope = {"type": "http", "method": "HEAD", "headers": [], "state": {}}
    seen = _shim_run(inner, scope)
    assert calls == ["GET"]
    assert scope["method"] == "HEAD", "uvicorn's access log must still name HEAD"
    assert [(message.get("body"), message.get("more_body")) for message in seen[1:]] == [
        (b"", True), (b"", False),
    ]


def test_head_shim_passes_non_http_and_non_head_scopes_through():
    calls = []

    async def inner(scope, receive, send):
        calls.append((scope["type"], scope.get("method")))

    middleware = HeadMethodMiddleware(inner)
    for scope in ({"type": "lifespan"}, {"type": "websocket", "method": "HEAD"},
                  {"type": "http", "method": "GET"}):
        asyncio.run(middleware(scope, None, None))
    assert calls == [("lifespan", None), ("websocket", "HEAD"), ("http", "GET")]


# ── OpenAPI publishes every cause the handlers can emit ─────────────────────


def _openapi():
    return app.openapi()


def _response_description(schema, path, method, status):
    return schema["paths"][path][method]["responses"][status]["description"]


def test_openapi_400_descriptions_enumerate_every_metrics_and_audit_cause():
    """The generated document must quote the handler-owned cause tables."""
    schema = _openapi()
    metrics = _response_description(schema, "/api/metrics", "get", "400")
    for cause in routes.METRICS_PARAM_ERRORS:
        assert f"`{cause}`" in metrics, f"/api/metrics 400 omits {cause!r}"

    audit = _response_description(schema, "/api/audit", "get", "400")
    for cause in routes.AUDIT_PARAM_ERRORS:
        assert f"`{cause}`" in audit, f"/api/audit 400 omits {cause!r}"


def test_openapi_400_descriptions_enumerate_every_push_cause():
    schema = _openapi()
    published = " ".join(
        _response_description(schema, path, method, "400")
        for path, method in PUSH_OPERATIONS
    )
    for cause in push_routes.PUSH_REQUEST_ERRORS:
        assert f"`{cause}`" in published, f"push 400 descriptions omit {cause!r}"


def test_openapi_400_cause_lists_have_a_negative_control():
    """The subset checks are meaningful only if invented text is rejected."""
    schema = _openapi()
    descriptions = [
        _response_description(schema, "/api/metrics", "get", "400"),
        _response_description(schema, "/api/audit", "get", "400"),
        *(_response_description(schema, path, method, "400")
          for path, method in PUSH_OPERATIONS),
    ]
    fabricated = "Invalid frobnicator"
    assert fabricated not in routes.METRICS_PARAM_ERRORS
    assert fabricated not in push_routes.PUSH_REQUEST_ERRORS
    assert all(f"`{fabricated}`" not in text for text in descriptions)
    assert not any("invalid type" in text for text in descriptions), "the check is exact"


def test_openapi_before_cursor_is_direction_relative():
    """A cursor follows the active sort; "before" alone was false for `time`."""
    schema = _openapi()
    params = {item["name"]: item for item in schema["paths"]["/api/metrics"]["get"]["parameters"]}
    description = params["before"]["description"]
    for token in ("older", "newer", "`-time`", "`time`"):
        assert token in description, (token, description)
    assert "return rows before this timestamp" not in description


def test_api_docs_before_row_is_direction_relative():
    """The reference's `before` row must not repeat the unconditional claim."""
    doc = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    row = next(line for line in doc.splitlines() if line.startswith("| `before` |"))
    for token in ("older", "newer", "descending", "ascending"):
        assert token in row, (token, row)
    assert "return rows before this timestamp" not in row


def test_openapi_documents_the_enforced_metric_filter_values():
    """card_buckets/detail_providers are 400 rules, not schema-only hints."""
    from backend.state import MAX_PROVIDER_FILTER_LEN

    params = {
        item["name"]: item["description"]
        for item in _openapi()["paths"]["/api/metrics"]["get"]["parameters"]
    }
    assert "Invalid card_buckets" in params["card_buckets"]
    assert "Invalid detail_providers" in params["detail_providers"]
    assert str(MAX_PROVIDER_FILTER_LEN) in params["detail_providers"]


def test_openapi_documents_audit_since_as_single_model_only():
    params = {
        item["name"]: item["description"]
        for item in _openapi()["paths"]["/api/audit"]["get"]["parameters"]
    }
    assert "without `model`" in params["since"]
    assert "since parameter requires model parameter" in params["since"]


# ── One owner for the compression level ─────────────────────────────────────


def test_compression_level_is_owner_imported_not_a_second_literal():
    assert isinstance(http_utils.GZIP_COMPRESS_LEVEL, int)
    assert "compresslevel=GZIP_COMPRESS_LEVEL" in MAIN_SOURCE
    assert "compresslevel=6" not in MAIN_SOURCE
