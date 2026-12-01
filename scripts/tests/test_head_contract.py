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
import re
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.routing import APIRoute
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from backend import http_utils, push_routes, routes
from backend.main import app
from backend.middleware import HeadMethodMiddleware

ROOT = Path(__file__).resolve().parents[2]
MAIN_SOURCE = (ROOT / "backend" / "main.py").read_text(encoding="utf-8")

# One representation, two methods: every header that describes the entity or
# its transfer. `content-security-policy` is included because HEAD must publish
# the same policy; only the per-request nonce is erased before comparison
# (`_representation`), so a policy change cannot hide behind the nonce.
COMPARED_HEADERS = (
    "content-type", "etag", "vary", "cache-control",
    "content-encoding", "content-length",
)
_CSP_HEADER = "content-security-policy"
_CSP_NONCE_RE = re.compile(r"'nonce-[^']*'")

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
    # A dict sends one field line; a sequence of pairs can repeat a field, which
    # RFC 9110 permits and `If-None-Match` must join.
    items = headers.items() if isinstance(headers, dict) else (headers or ())
    for name, value in items:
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


def _representation(response):
    """The headers one entity must publish identically for GET and HEAD."""
    values = {name: response["headers"].get(name) for name in COMPARED_HEADERS}
    policy = response["headers"].get(_CSP_HEADER)
    values[_CSP_HEADER] = _CSP_NONCE_RE.sub("'nonce-*'", policy) if policy else None
    return values


def _representation_diffs(get, head):
    left, right = _representation(get), _representation(head)
    return [name for name in left if left[name] != right[name]]


def _assert_same_representation(get, head, path=""):
    """GET and HEAD agree on status and representation, and HEAD has no content."""
    assert get["status"] == head["status"], (
        f"{path}: GET {get['status']} HEAD {head['status']}")
    diffs = _representation_diffs(get, head)
    assert not diffs, (
        f"{path}: header diffs {diffs}: "
        f"GET {_representation(get)} HEAD {_representation(head)}")
    _assert_head_is_content_free(head)


@pytest.fixture
def built_css(tmp_path, monkeypatch):
    """Point the CSS route at a real artifact; the deployment path may be absent."""
    import backend.state as st

    artifact = tmp_path / "tailwind.min.css"
    artifact.write_bytes(b"/* head-contract bundle */\n")
    monkeypatch.setattr(st, "BUILT_CSS_PATH", artifact)
    return artifact


# ── Every GET surface answers HEAD with the GET representation ──────────────

# One probe per GET-serving pattern in the built app; the coverage test below
# fails until a new GET route is listed. The contract is parity, not success, so
# a probe may legitimately answer non-200 in the test app (`/health` is 503
# while the scheduler is idle, `/api/vapid-key` 503 until VAPID keys exist).
MATRIX = (
    "/",
    "/sw.js",
    "/api/metrics",
    "/api/config",
    "/api/providers",
    "/api/model-info",
    "/api/audit",
    "/api/deploy-version",
    "/api/notifications",
    "/api/push/validate",
    "/api/vapid-key",
    "/health",
    "/livez",
    "/frontend/js/app.js",
    "/frontend/manifest.json",
    "/frontend/tailwind.min.css",
    "/frontend/icon-32.png",
    "/api/docs",
    "/api/openapi.json",
    "/api/redoc",
    "/docs/oauth2-redirect",
)

# Only a pattern that cannot be requested literally needs a concrete probe: a
# literal path is its own probe, so there is no second hand-kept list to drift.
_PROBE_PATHS = {
    # `{filepath:path}` names a module under frontend/js; any real module works.
    "/frontend/js/{filepath:path}": "/frontend/js/app.js",
    # A mount serves its whole subtree; probe an asset it actually holds.
    "/frontend": "/frontend/icon-32.png",
}


def _get_surface_probes() -> dict[str, str | None]:
    """Map every GET-serving route pattern to the probe MATRIX must carry.

    A ``Mount`` has no ``methods``; the only mount this app may add is a
    static-file subtree, which serves GET/HEAD for every file under it. Any
    other mount is reported as unmapped, so a new sub-application cannot slip
    past the coverage gate without a decision about how to probe it.
    """
    probes: dict[str, str | None] = {}
    for route in app.router.routes:
        if isinstance(route, Mount):
            probes[route.path] = (
                _PROBE_PATHS.get(route.path)
                if isinstance(route.app, StaticFiles) else None
            )
        elif "GET" in (getattr(route, "methods", None) or ()):
            pattern = route.path
            # A literal path is its own probe; a templated pattern must name a
            # concrete request, or the probe would request the braces literally
            # and compare two responses that never exercise the handler.
            probes[pattern] = (
                _PROBE_PATHS.get(pattern) if "{" in pattern else pattern
            )
    return probes


def test_matrix_covers_every_get_route_in_the_app():
    """Every GET pattern is exercised, and every probe names a real route.

    The route set is derived from ``app.router.routes`` (never hand-kept), so a
    new GET route fails this test until its probe is in MATRIX. The reverse
    check rejects a stale or misspelled MATRIX entry, which would otherwise
    compare two 404s and pass while testing nothing.
    """
    probes = _get_surface_probes()
    listed = set(MATRIX)
    exercised = {probe for probe in probes.values() if probe is not None}
    unmapped = sorted(pattern for pattern, probe in probes.items() if probe is None)
    missing = sorted(
        f"{pattern} -> {probe}" for pattern, probe in probes.items()
        if probe is not None and probe not in listed
    )
    stale = sorted(listed - exercised)
    assert not unmapped, (
        "no probe path for these GET patterns; add one to _PROBE_PATHS: "
        + ", ".join(unmapped)
    )
    assert not missing, (
        "GET route(s) serve HEAD with no MATRIX entry: " + "; ".join(missing)
    )
    assert not stale, (
        "MATRIX probes that name no GET route pattern: " + ", ".join(stale)
    )


@pytest.mark.parametrize("path", MATRIX)
def test_head_matches_get_on_every_get_surface(path, fresh_db, built_css):
    """HEAD == GET in status and representation headers, with zero content."""
    get, head = _pair(path)
    assert get["status"] == head["status"], (
        f"{path}: GET {get['status']} HEAD {head['status']}")
    diffs = _representation_diffs(get, head)
    assert not diffs, (
        f"{path}: GET {_representation(get)} HEAD {_representation(head)}")
    _assert_head_is_content_free(head)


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
        _assert_same_representation(get, head, path)


def test_explicit_conditional_head_returns_the_get_status(fresh_db):
    """A HEAD with If-None-Match must reach the same conditional path as GET."""
    for path in ("/api/providers", "/frontend/js/app.js"):
        first, _ = _pair(path)
        etag = first["headers"]["etag"]
        get_304 = _call("GET", path, headers={"If-None-Match": etag})
        head_304 = _call("HEAD", path, headers={"If-None-Match": etag})
        assert get_304["status"] == head_304["status"] == 304, path
        assert get_304["body"] == b"", path
        _assert_same_representation(get_304, head_304, path)


# ── A parameterized route: HEAD mirrors every status, not just 200 ─────────


@pytest.fixture
def cached_model(fresh_db):
    """A registered model with an empty cache entry, for single-model reads.

    ``ensure_model`` only touches the in-memory cache: no provider request is
    made, so the probe is deterministic and in-process.
    """
    import backend.state as st
    from backend.metrics import ensure_model

    key = st.model_registry[0]["id"]
    previous = st.model_cache.get(key)
    ensure_model(key)
    try:
        yield key
    finally:
        if previous is None:
            st.model_cache.pop(key, None)
        else:
            st.model_cache[key] = previous


def test_parameterized_route_head_mirrors_get_at_every_status(cached_model):
    """One route, every outcome: HEAD keeps the status, headers, and no body.

    ``type=history`` is the stable single-model representation: card/modal
    compute ``range_start`` from wall-clock time, so two GETs (let alone GET and
    HEAD) are not byte-identical and content-length parity cannot be asserted.
    """
    import backend.state as st

    model = quote(cached_model, safe="")
    cases = (
        (f"/api/metrics?model={model}&type=history", 200),
        ("/api/metrics?model=Missing::model", 404),
        ("/api/metrics?buckets=0", 422),
        ("/api/metrics?type=card", 400),
        ("/api/push/validate?client_id=" + "x" * (st.MAX_CLIENT_ID_LEN + 1), 422),
    )
    for path, expected in cases:
        get, head = _pair(path)
        assert get["status"] == head["status"] == expected, path
        _assert_same_representation(get, head, path)


# ── Conditional GET: one predicate, every selector shape, both methods ─────


CONDITIONAL_SURFACES = (
    "/api/providers",          # etag_response (cached JSON)
    "/frontend/js/app.js",     # etag_response (rewritten module)
    "/frontend/icon-32.png",   # ConditionalStaticFiles mount
)


def test_conditional_head_matches_get_for_each_selector_shape(fresh_db):
    """A repeated field line and ``*`` select the entity for HEAD exactly as GET."""
    for path in CONDITIONAL_SURFACES:
        first = _call("GET", path)
        assert first["status"] == 200, path
        etag = first["headers"]["etag"]
        vectors = (
            ("single", [("If-None-Match", etag)], 304),
            ("weak", [("If-None-Match", f"W/{etag}")], 304),
            ("repeated-match-second",
             [("If-None-Match", '"deadbeef"'), ("If-None-Match", etag)], 304),
            ("repeated-match-first",
             [("If-None-Match", etag), ("If-None-Match", '"deadbeef"')], 304),
            ("star", [("If-None-Match", "*")], 304),
            ("non-match", [("If-None-Match", '"deadbeef"')], 200),
        )
        for label, headers, expected in vectors:
            get = _call("GET", path, headers=headers)
            head = _call("HEAD", path, headers=headers)
            assert get["status"] == head["status"] == expected, (path, label)
            if expected == 304:
                assert get["body"] == b"", (path, label)
            _assert_same_representation(get, head, f"{path} {label}")


# ── Compression negotiation: HEAD mirrors the negotiated representation ────


GZIP_SURFACES = (
    "/api/metrics",        # pre-compressed cache path (gzip_body)
    "/api/providers",      # shared etag_response + GZipMiddleware
    "/api/config",         # shared etag_response + GZipMiddleware
    "/frontend/js/app.js", # file-backed response compressed by middleware
)


def test_head_gzip_matches_get_and_q_zero_keeps_identity(fresh_db):
    """HEAD carries the coding GET negotiated; ``gzip;q=0`` stays identity."""
    for path in GZIP_SURFACES:
        identity = _call("GET", path, headers={"Accept-Encoding": "identity"})
        assert identity["status"] == 200, path
        assert identity["headers"].get("content-encoding") is None, path
        assert identity["headers"]["content-length"] == str(len(identity["body"])), path

        gzip_get = _call("GET", path, headers={"Accept-Encoding": "gzip"})
        gzip_head = _call("HEAD", path, headers={"Accept-Encoding": "gzip"})
        assert gzip_get["status"] == gzip_head["status"] == 200, path
        assert gzip_get["headers"].get("content-encoding") == "gzip", path
        assert gzip_get["headers"]["content-length"] == str(len(gzip_get["body"])), path
        assert gzip_get["headers"]["etag"] == identity["headers"]["etag"], path
        _assert_same_representation(gzip_get, gzip_head, path)

        declined_get = _call("GET", path, headers={"Accept-Encoding": "gzip;q=0"})
        declined_head = _call("HEAD", path, headers={"Accept-Encoding": "gzip;q=0"})
        assert declined_get["status"] == declined_head["status"] == 200, path
        assert declined_get["headers"].get("content-encoding") is None, path
        assert declined_get["headers"].get("content-length") == (
            identity["headers"].get("content-length")), path
        assert declined_get["headers"]["etag"] == identity["headers"]["etag"], path
        _assert_same_representation(declined_get, declined_head, path)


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
    get_allow, get_405 = _allow("GET", "/api/push/subscribe")
    head_allow, head_405 = _allow("HEAD", "/api/push/subscribe")
    assert head_allow == get_allow == "DELETE, POST", (
        "HEAD is rewritten to GET; the union still applies")
    _assert_same_representation(get_405, head_405, "405 /api/push/subscribe")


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
    _assert_same_representation(get_413, head_413, "413")

    import backend.state as st

    monkeypatch.setattr(st.c, "max_connections", 0)
    get_503 = response("GET", "/health")
    head_503 = response("HEAD", "/health")
    assert get_503["status"] == head_503["status"] == 503
    _assert_same_representation(get_503, head_503, "503")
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
    _assert_same_representation(get, head, "500")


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
