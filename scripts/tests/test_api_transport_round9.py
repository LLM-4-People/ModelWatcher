"""Round-9 A2 prevention tests: transport contracts at the API edge.

Each test names the defect it prevents:

- Static assets bypassed the shared conditional-GET owner: ``If-None-Match: *``
  and repeated field lines returned 200, and a matched 304 lost the
  ``Vary: Accept-Encoding`` its 200 carried.
- Two ``/api/metrics`` cursor 400 causes were reachable but absent from
  ``routes.METRICS_PARAM_ERRORS``, the generated OpenAPI list, and
  ``docs/API.md`` - all three claimed to be exact.
- A present-but-empty ``type=`` was coerced to ``card`` although the published
  enum is ``card|modal|history``.
- A missing ``/frontend/js/*.js`` module answered a bare 404: no body, no
  content type, the only error outside the documented ``{"error": ...}`` shape.
- ``/api/push/validate`` documented ``client_id too long`` as a 400, but its
  declared ``Query(max_length=64)`` answers 422 first.

The published cause sets are asserted per endpoint: everything emitted is
published, everything published is documented, and a fabricated cause is
rejected by both.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.http_utils as http_utils
import backend.push_routes as push_routes
import backend.routes as routes
import backend.state as st
from backend.main import app
from backend.metrics import make_cache_entry

ROOT = Path(__file__).resolve().parents[2]
API_DOC = ROOT / "docs" / "API.md"
STATIC_PATH = f"{st.c.static_url_prefix}/icon-32.png"


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


@pytest.fixture
def cached_model(fresh_db):
    key = st.model_registry[0]["id"]
    previous = st.model_cache.get(key)
    st.model_cache[key] = make_cache_entry()
    try:
        yield key
    finally:
        if previous is None:
            st.model_cache.pop(key, None)
        else:
            st.model_cache[key] = previous


def _doc_section(heading: str) -> str:
    """The heading's body, up to the next heading of the same or higher level."""
    text = API_DOC.read_text(encoding="utf-8")
    start = text.index(heading) + len(heading)
    match = re.search(r"\n#{1,3} ", text[start:])
    return text[start:start + match.start()] if match else text[start:]


# ── A2-1: static assets use the shared conditional-GET owner ────────────────


def _static_etag(client) -> str:
    response = client.get(STATIC_PATH, headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200
    assert response.headers.get("vary") == "Accept-Encoding"
    return response.headers["etag"]


def _conditional_vectors():
    """(If-None-Match builder, must match) from RFC 9110 §13.1.2 / §8.8.3.2."""
    return [
        (lambda e: e, True),
        (lambda e: f"W/{e}", True),
        (lambda e: f'"deadbeef", {e}', True),
        (lambda e: f'W/"deadbeef" , W/{e}', True),
        (lambda e: "*", True),
        (lambda e: f'"a,b", {e}', True),   # a comma in a quoted tag is not a separator
        (lambda e: '"deadbeef"', False),
        (lambda e: f"w/{e}", False),       # lowercase w/ is not the weak marker
        (lambda e: e.strip('"'), False),   # unquoted member is invalid
        (lambda e: f'"{e}"', False),       # double-quoted quotes: invalid
    ]


@pytest.mark.parametrize(("build", "expected"), _conditional_vectors())
def test_static_asset_conditional_get_vectors(client, build, expected):
    etag = _static_etag(client)
    value = build(etag)
    response = client.get(STATIC_PATH, headers={"If-None-Match": value})
    assert response.status_code == (304 if expected else 200), (value, response.text)


def test_static_asset_repeated_field_lines_are_combined(client):
    """A header may legally repeat; only the first line used to be read."""
    etag = _static_etag(client)
    response = client.get(STATIC_PATH, headers=[
        ("If-None-Match", '"deadbeef"'),
        ("If-None-Match", etag),
    ])
    assert response.status_code == 304, response.text
    assert response.headers.get("vary") == "Accept-Encoding"


def test_static_asset_304_keeps_the_200_entity_headers(client):
    """RFC 9110 §15.4.5: the 304 carries the ETag/Vary/Cache-Control of the 200."""
    identity = client.get(STATIC_PATH, headers={"Accept-Encoding": "identity"})
    assert identity.status_code == 200
    conditional = client.get(STATIC_PATH,
                             headers={"If-None-Match": identity.headers["etag"]})
    assert conditional.status_code == 304
    for header in ("etag", "vary", "cache-control"):
        assert conditional.headers.get(header) == identity.headers.get(header), header
    assert conditional.headers["vary"] == "Accept-Encoding"
    assert conditional.content == b"", "a 304 must carry no body"


def test_static_asset_accept_encoding_keeps_one_representation(client):
    """A file is one entity whichever coding the delivery layer chooses.

    ``GZipMiddleware`` deliberately leaves ``http.response.pathsend`` alone,
    and a static PNG is already compressed (gzip made it 1046 -> 1069 bytes).
    Whether the ASGI server advertises that extension is a transport property,
    so the contract is the shared ETag/Vary and an empty 304 - not a coding the
    server must not apply. Dynamic-response gzip is covered separately.
    """
    identity = client.get(STATIC_PATH, headers={"Accept-Encoding": "identity"})
    negotiated = client.get(STATIC_PATH, headers={"Accept-Encoding": "gzip"})
    assert negotiated.status_code == 200
    assert negotiated.headers["etag"] == identity.headers["etag"], (
        "gzip and identity are one entity, so they share one ETag")
    assert negotiated.headers["vary"] == "Accept-Encoding"
    if negotiated.headers.get("content-encoding") == "gzip":
        assert len(negotiated.content) <= len(identity.content), (
            "a coding that grows an already-compressed file is not a win")
    conditional = client.get(STATIC_PATH,
                             headers={"Accept-Encoding": "gzip",
                                      "If-None-Match": identity.headers["etag"]})
    assert conditional.status_code == 304
    assert conditional.headers["etag"] == identity.headers["etag"]
    assert conditional.headers["vary"] == "Accept-Encoding"
    assert conditional.content == b"", "a 304 must carry no body"


def test_static_asset_non_match_returns_the_body(client):
    response = client.get(STATIC_PATH,
                          headers={"Accept-Encoding": "identity",
                                   "If-None-Match": '"deadbeef"'})
    assert response.status_code == 200
    assert response.content, "a non-matching If-None-Match must return the file"
    assert response.headers.get("content-length") == str(len(response.content))


def test_static_asset_head_matches_get_and_304(client):
    etag = _static_etag(client)
    for headers in ({"Accept-Encoding": "identity"}, {"Accept-Encoding": "identity",
                                                      "If-None-Match": etag}):
        get = client.get(STATIC_PATH, headers=headers)
        head = client.head(STATIC_PATH, headers=headers)
        assert get.status_code == head.status_code
        for header in ("etag", "vary", "cache-control", "content-type",
                       "content-length"):
            assert get.headers.get(header) == head.headers.get(header), header
        assert head.content == b""


def test_static_asset_keeps_the_date_based_conditional(client):
    """The shared ETag predicate must not drop ``If-Modified-Since``.

    Starlette still owns the date rule when no ``If-None-Match`` is present, and
    an If-None-Match that does not match must not fall through to it: RFC 9110
    §13.1.3 gives If-None-Match precedence.
    """
    first = client.get(STATIC_PATH, headers={"Accept-Encoding": "identity"})
    last_modified = first.headers["last-modified"]

    by_date = client.get(STATIC_PATH, headers={"If-Modified-Since": last_modified})
    assert by_date.status_code == 304
    assert by_date.headers.get("vary") == "Accept-Encoding"

    precedence = client.get(STATIC_PATH, headers={
        "If-None-Match": '"deadbeef"', "If-Modified-Since": last_modified})
    assert precedence.status_code == 200, (
        "a non-matching If-None-Match overrides a satisfied If-Modified-Since")


# ── A2-2: the cursor 400 causes are published ───────────────────────────────


def _metrics_error(client, params) -> str:
    response = client.get("/api/metrics", params=params)
    assert response.status_code == 400, (params, response.status_code, response.text)
    return response.json()["error"]


def test_metrics_cursor_causes_mirror_the_db_rule():
    """Every branch of ``db.cursor_sort_error`` is in the published table.

    The messages are owned by the rule; ``routes.METRICS_PARAM_ERRORS`` is the
    mirror the OpenAPI description and docs quote. Driving the real function
    keeps the mirror exact in both directions.
    """
    from backend.db import cursor_sort_error

    messages = {
        cursor_sort_error(None, None, None),
        cursor_sort_error(None, 1.0, None),
        cursor_sort_error("time", 1.0, 3),
        cursor_sort_error("-time", 1.0, 3),
        cursor_sort_error("tps", 1.0, 3),
        cursor_sort_error("time,tps", 1.0, 3),
        cursor_sort_error(None, None, 3),
    }
    declared = {message for message in messages if message}
    assert declared, "the cursor rule produced no message"
    assert declared <= routes.METRICS_PARAM_ERRORS, (
        f"unpublished cursor causes: {sorted(declared - routes.METRICS_PARAM_ERRORS)}")
    assert declared == {message for message in routes.METRICS_PARAM_ERRORS
                        if message.startswith("Pagination ")}, (
        "the published pagination causes must be exactly the rule's messages")


def test_metrics_cursor_400_causes_are_published(client, cached_model):
    emitted = {
        _metrics_error(client, {"model": cached_model, "type": "history",
                                "before": "1", "sort": "tps"}),
        _metrics_error(client, {"model": cached_model, "type": "history",
                                "before_id": "3"}),
    }
    assert emitted <= routes.METRICS_PARAM_ERRORS, (
        f"unpublished 400 causes: {sorted(emitted - routes.METRICS_PARAM_ERRORS)}")

    description = app.openapi()["paths"]["/api/metrics"]["get"]["responses"]["400"]["description"]
    section = _doc_section("### GET /api/metrics")
    for cause in emitted:
        assert f"`{cause}`" in description, f"OpenAPI 400 omits {cause!r}"
        assert f"`{cause}`" in section, f"docs/API.md 400 list omits {cause!r}"

    fabricated = "Pagination requires a frobnicator"
    assert fabricated not in description and fabricated not in section
    assert fabricated not in routes.METRICS_PARAM_ERRORS


# ── A2-3: an empty `type` is rejected, not coerced to card ──────────────────


def test_empty_type_is_rejected_in_single_model_mode(client, cached_model):
    response = client.get("/api/metrics", params={"model": cached_model, "type": ""})
    assert response.status_code == 400, (
        "`type=` is outside the published enum {card, modal, history} but returned "
        f"{response.status_code}")
    assert response.json() == {"error": "Invalid type"}


def test_absent_type_still_defaults_to_card(client, cached_model):
    """The negative control: only absence selects the card representation."""
    response = client.get("/api/metrics", params={"model": cached_model})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["model_key"] == cached_model
    assert "history" not in payload

    history = client.get("/api/metrics",
                         params={"model": cached_model, "type": "history"})
    assert history.status_code == 200
    assert set(history.json()) == {"provider", "has_more", "history"}


def test_empty_type_is_rejected_in_collection_mode(client):
    response = client.get("/api/metrics", params={"type": ""})
    assert response.status_code == 400
    assert response.json() == {"error": "Invalid type"}


# ── A2-4: a missing JS module uses the shared error body ────────────────────


@pytest.mark.parametrize("path", [
    "/frontend/js/no-such-module.js",
    "/frontend/js/not-a-module.txt",
])
def test_missing_js_module_uses_the_shared_error_body(client, path):
    response = client.get(path)
    assert response.status_code == 404
    assert response.headers.get("content-type", "").startswith("application/json")
    assert response.json() == {"error": "Not Found"}
    assert response.headers.get("cache-control") == "no-cache"


def test_every_file_404_uses_the_same_body(client):
    """The JS route and the mount are the two file-serving 404 families."""
    for path in ("/frontend/js/no-such-module.js", "/frontend/no-such.png",
                 "/no-such"):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.json() == {"error": "Not Found"}, path


def test_missing_js_module_head_matches_get(client):
    get = client.get("/frontend/js/no-such-module.js")
    head = client.head("/frontend/js/no-such-module.js")
    assert get.status_code == head.status_code == 404
    for header in ("content-type", "content-length", "cache-control"):
        assert get.headers.get(header) == head.headers.get(header), header
    assert head.content == b""


# ── A2-5: /api/push/validate publishes only its reachable 400 causes ────────


VALIDATE_DRIVERS = {
    push_routes.ERR_NULL_BYTES: "c\x00",
    push_routes.ERR_CLIENT_ID_CHARS: "c\x1b",
}


@pytest.fixture
def push_enabled(monkeypatch):
    # The route reads the module-level flag; the real delivery path is not used.
    monkeypatch.setattr(push_routes, "push_available", True)
    # The client-id lookup budget is shared and process-wide; start clean so the
    # suite cannot turn these probes into 429s.
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    return push_routes


def test_push_validate_published_causes_are_exactly_reachable(client, push_enabled):
    published = push_routes.PUSH_VALIDATE_ERRORS
    emitted = set()
    for cause, value in VALIDATE_DRIVERS.items():
        response = client.get("/api/push/validate", params={"client_id": value})
        assert response.status_code == 400, (cause, response.text)
        assert response.json() == {"error": cause}
        emitted.add(response.json()["error"])
    assert emitted == published, (sorted(emitted), sorted(published))

    # The shared table stays complete for the JSON-body routes, whose fields are
    # not query-bounded; only this endpoint's published set is narrower.
    assert push_routes.ERR_CLIENT_ID_TOO_LONG in push_routes.PUSH_REQUEST_ERRORS
    assert push_routes.ERR_CLIENT_ID_TOO_LONG not in published


def test_push_validate_overlong_client_id_is_the_declared_422_bound(client, push_enabled):
    response = client.get("/api/push/validate", params={"client_id": "c" * 65})
    assert response.status_code == 422, (
        "the declared Query(max_length=64) owns the bound; it is not a handler 400")
    body = response.json()
    assert set(body) == {"error"}
    assert "64" in body["error"]


def test_push_validate_documented_causes_match_the_published_table(client):
    section = _doc_section("### GET /api/push/validate")
    bullet = next(line for line in section.splitlines() if line.startswith("- `400`"))
    documented = {token for token in re.findall(r"`([^`]+)`", bullet)
                  if token in push_routes.PUSH_REQUEST_ERRORS}
    assert documented == push_routes.PUSH_VALIDATE_ERRORS, (
        sorted(documented), sorted(push_routes.PUSH_VALIDATE_ERRORS))
    assert push_routes.ERR_CLIENT_ID_TOO_LONG not in documented
    bound = next(line for line in section.splitlines() if line.startswith("- `422`"))
    assert "64" in bound, (
        "the over-length case must be documented as the declared 64-character "
        "422 bound, not as a handler 400")


def test_push_validate_openapi_400_is_the_per_endpoint_table():
    description = app.openapi()["paths"]["/api/push/validate"]["get"][
        "responses"]["400"]["description"]
    for cause in push_routes.PUSH_VALIDATE_ERRORS:
        assert f"`{cause}`" in description, cause
    assert f"`{push_routes.ERR_CLIENT_ID_TOO_LONG}`" not in description, (
        "the validate query bound answers 422, so its 400 list must not promise "
        "`client_id too long`")
    assert "push_routes.PUSH_VALIDATE_ERRORS" in description


def test_push_body_routes_keep_the_shared_cause_table():
    """Weakening the validate set must not narrow any body route's contract."""
    schema = app.openapi()
    for path, method in (("/api/push/subscribe", "post"),
                         ("/api/push/subscribe", "delete"),
                         ("/api/push/preferences", "put"),
                         ("/api/push/test", "post")):
        description = schema["paths"][path][method]["responses"]["400"]["description"]
        for cause in push_routes.PUSH_REQUEST_ERRORS:
            assert f"`{cause}`" in description, (path, method, cause)
