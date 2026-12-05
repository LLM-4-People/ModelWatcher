"""The API reference documents every cause the handlers can actually emit.

The OpenAPI 400 descriptions and ``docs/API.md`` used to name a subset of the
reachable causes: ``/api/metrics`` omitted ``Invalid view``/``Invalid
test_type``/``Invalid sort`` and the mode rules, while the push routes omitted
the endpoint-grammar causes. A client generated from the docs treated a real
400 as an unknown failure.

The cause tables live next to the validators (``routes.METRICS_PARAM_ERRORS``,
``routes.AUDIT_PARAM_ERRORS``, ``push_routes.PUSH_REQUEST_ERRORS`` including
``push_service.PUSH_ENDPOINT_ERRORS``). These tests drive the branches, assert
the emitted messages are a subset of the published table, and assert the table
is documented - plus a negative control so the subset check cannot pass
vacuously. They also pin the transport limits (body cap, connection cap,
``/livez`` exemption) and the two archive/provider sentences.
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

import _cold_helpers as h
import pytest
from fastapi.testclient import TestClient
from starlette.responses import HTMLResponse

from backend import db, middleware, routes
from backend import main as backend_main
from backend import state as st
from backend.main import app
from backend.metrics import make_cache_entry
from backend.validation import canonical_b64url

ROOT = Path(__file__).resolve().parents[2]
API_DOC = ROOT / "docs" / "API.md"
CONFIG_DOC = ROOT / "docs" / "CONFIGURATION.md"


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def _section(heading: str) -> str:
    """A heading's body, stopping at the next heading of the same or higher level."""
    text = API_DOC.read_text(encoding="utf-8")
    start = text.index(heading) + len(heading)
    match = re.search(r"\n#{1,3} ", text[start:])
    return text[start:start + match.start()] if match else text[start:]


def _client() -> TestClient:
    return TestClient(app)


def _error(client, method: str, path: str, **kwargs) -> str:
    response = client.request(method, path, **kwargs)
    assert response.status_code == 400, (method, path, response.status_code, response.text)
    body = response.json()
    assert set(body) == {"error"}, body
    return body["error"]


# ── /api/metrics: every 400 branch is driven and documented ─────────────────


def _drive_window_refusal(monkeypatch) -> str:
    """Drive the one data-shaped 400: a window over the hard row ceiling.

    The ceiling is not a query-grammar rule, so it cannot be reached with a
    parameter value. One real model with two rows and a one-row budget reaches
    the same builder branch (and the same message owner) without seeding the
    production bound's 250k rows.
    """
    key = st.model_registry[0]["id"]
    previous = st.model_cache.get(key)
    st.model_cache[key] = make_cache_entry(first_ts_epoch=1_000.0)
    try:
        db.insert_result(key, h.record(1_000.0))
        db.insert_result(key, h.record(1_060.0))
        db.commit()
        monkeypatch.setattr(st, "MAX_WINDOW_ROWS", 1)
        return _error(_client(), "GET", "/api/metrics",
                      params={"model": key, "type": "modal",
                              "test_type": "benchmark"})
    finally:
        if previous is None:
            st.model_cache.pop(key, None)
        else:
            st.model_cache[key] = previous


def _drive_metrics_causes(monkeypatch) -> set[str]:
    client = _client()
    emitted = set()
    for params in (
        {"type": "bogus"},
        {"type": "history"},
        {"model": ""},
        {"model": "X", "type": "modal", "test_type": "bogus"},
        {"model": "X", "type": "modal", "view": "bogus"},
        {"model": "X", "type": "modal", "since": "10", "until": "5"},
        {"model": "X", "type": "card", "test_type": "health"},
        {"model": "X", "type": "modal", "view": "health", "test_type": "benchmark"},
        {"model": "X", "type": "history", "sort": "bogus"},
        {"card_buckets": "2"},
        {"detail_providers": "A" * 513},
    ):
        emitted.add(_error(client, "GET", "/api/metrics", params=params))
    for name, value in (
        ("since", "1"), ("until", "2"), ("before", "1"), ("before_id", "1"),
        ("buckets", "4"), ("limit", "5"), ("sort", "-time"),
        ("view", "speed"), ("test_type", "health"),
    ):
        emitted.add(_error(client, "GET", "/api/metrics", params={name: value}))
    emitted.add(_drive_window_refusal(monkeypatch))
    return emitted


def _metrics_documented(message: str) -> bool:
    section = _section("### GET /api/metrics")
    if message.endswith(" parameter requires model parameter"):
        name = message.split(" ", 1)[0]
        return f"`{name}`" in section and "<name> parameter requires model parameter" in section
    return f"`{message}`" in section


def test_metrics_400_causes_are_published_and_documented(fresh_db, monkeypatch):
    emitted = _drive_metrics_causes(monkeypatch)
    assert emitted, "the cause driver found no branch"

    assert emitted <= routes.METRICS_PARAM_ERRORS, (
        f"undocumented handler messages: {sorted(emitted - routes.METRICS_PARAM_ERRORS)}")
    missing = sorted(message for message in routes.METRICS_PARAM_ERRORS
                     if not _metrics_documented(message))
    assert not missing, f"docs/API.md does not document these causes: {missing}"


def test_metrics_cause_contract_has_a_negative_control():
    """A fabricated message is in neither the table nor the docs.

    The subset assertion above is meaningful only if an invented cause is
    rejected by the same predicate; otherwise the test would pass for any text.
    """
    fabricated = "Invalid frobnicator"
    assert fabricated not in routes.METRICS_PARAM_ERRORS
    assert not _metrics_documented(fabricated)
    assert not _metrics_documented("invalid type"), "the check is case-sensitive"


# ── /api/audit: `since` is single-model-only ────────────────────────────────


def test_audit_400_causes_are_published_and_documented(fresh_db):
    emitted = {
        _error(_client(), "GET", "/api/audit", params={"since": "4102444800"}),
        _error(_client(), "GET", "/api/audit", params={"model": ""}),
    }
    assert emitted == routes.AUDIT_PARAM_ERRORS
    section = _section("### GET /api/audit")
    for message in routes.AUDIT_PARAM_ERRORS:
        assert f"`{message}`" in section, message


# ── Push: endpoint grammar, client_id and key causes ────────────────────────


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _valid_keys() -> tuple[str, dict[str, str]]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP256R1())
    p256dh = _b64url(private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    return p256dh, {"p256dh": p256dh, "auth": _b64url(b"0123456789abcdef")}


def _drive_push_causes(fresh_db, monkeypatch) -> set[str]:
    from backend import push_routes, push_service

    p256dh, keys = _valid_keys()
    good_endpoint = "https://fcm.googleapis.com/fcm/send/docs-contract"
    big_client = "c_" + "a" * 200
    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    client = _client()
    emitted = set()

    # Adapter field checks that the request schemas normally satisfy first:
    # call the validators directly, because these messages are reachable from
    # the handler and must be documented even though a non-string body is a 422.
    from backend import push_routes as pr

    for bad in (5, None, ["x"]):
        assert pr._validate_endpoint_str(bad).body == b'{"error":"Invalid endpoint type"}'
        assert pr._validate_client_id_str(bad).body == b'{"error":"Invalid client_id type"}'
    emitted.update({"Invalid endpoint type", "Invalid client_id type"})

    emitted.add(_error(client, "POST", "/api/push/test", json={"endpoint": "https://evil.example/x"}))
    emitted.add(_error(client, "POST", "/api/push/test", json={
        "endpoint": "https://fcm.googleapis.com:/x"}))
    emitted.add(_error(client, "POST", "/api/push/test", json={
        "endpoint": "https://" + "a" * 2100}))
    emitted.add(_error(client, "POST", "/api/push/test", json={
        "endpoint": "https://fcm.googleapis.com/x\x00y"}))
    emitted.add(_error(client, "POST", "/api/push/test", json={
        "endpoint": "https://fcm.googleapis.com/\u2028"}))
    emitted.add(_error(client, "POST", "/api/push/test", json={"endpoint": good_endpoint}))

    emitted.add(_error(client, "DELETE", "/api/push/subscribe", json={}))
    emitted.add(_error(client, "DELETE", "/api/push/subscribe", json={
        "client_id": big_client, "endpoint": good_endpoint}))
    emitted.add(_error(client, "PUT", "/api/push/preferences", json={"prefs": {}}))
    emitted.add(_error(client, "PUT", "/api/push/preferences", json={
        "client_id": big_client, "endpoint": good_endpoint, "prefs": {}}))

    emitted.add(_error(client, "POST", "/api/push/subscribe", json={
        "endpoint": "http://x/y", "keys": keys, "client_id": "c_00000001"}))
    emitted.add(_error(client, "POST", "/api/push/subscribe", json={
        "endpoint": good_endpoint, "keys": {"p256dh": "", "auth": "bad"},
        "client_id": "c_00000001"}))
    emitted.add(_error(client, "POST", "/api/push/subscribe", json={
        "endpoint": good_endpoint, "keys": {"p256dh": p256dh, "auth": "!!!"},
        "client_id": "c_00000001"}))
    emitted.add(_error(client, "POST", "/api/push/subscribe", json={
        "endpoint": good_endpoint, "keys": keys, "client_id": ""}))

    # Key causes that only the key validator produces. The published table is a
    # mirror of validation.validate_push_key's wording, so drive every branch
    # of the real validator instead of trusting the mirror.
    from backend.validation import validate_push_key

    for label, expected_bytes in (("p256dh", 65), ("auth", 16)):
        emitted.add(validate_push_key("", expected_bytes, label))
        emitted.add(validate_push_key("A" * 257, expected_bytes, label))
        emitted.add(validate_push_key("!!!", expected_bytes, label))
        emitted.add(validate_push_key(_b64url(b"abc"), expected_bytes, label))
    emitted.add(validate_push_key(_b64url(b"\x00" + b"\x00" * 64), 65, "p256dh"))
    emitted.add(validate_push_key(_b64url(b"\x04" + b"\x00" * 64), 65, "p256dh"))
    assert None not in emitted
    return emitted


def _push_documented(message: str) -> bool:
    section = _section("### Push request validation")
    if message in section:
        return True
    # The key family is documented with a <label> placeholder for p256dh/auth.
    normalized = message.replace("p256dh", "<label>").replace("auth", "<label>")
    return f"`{normalized}`" in section


def test_push_400_causes_are_published_and_documented(fresh_db, monkeypatch):
    from backend.push_routes import PUSH_REQUEST_ERRORS

    emitted = _drive_push_causes(fresh_db, monkeypatch)
    assert emitted, "the cause driver found no branch"
    assert emitted <= PUSH_REQUEST_ERRORS, (
        f"undocumented handler messages: {sorted(emitted - PUSH_REQUEST_ERRORS)}")
    missing = sorted(message for message in PUSH_REQUEST_ERRORS
                     if not _push_documented(message))
    assert not missing, f"docs/API.md does not document these causes: {missing}"


def test_every_push_write_refusal_is_documented():
    """Each push writer's 500 has its own message; the reference names all three.

    The preferences route's refusal was absent from ``docs/API.md`` while its
    OpenAPI description already declared it, so a reader of the reference could
    not know a prefs write can 500. Pin the message owners into their sections.
    """
    from backend import push_routes

    documented = {
        "### POST /api/push/subscribe": push_routes.ERR_SAVE_SUB_FAILED,
        "### DELETE /api/push/subscribe": push_routes.ERR_REMOVE_SUB_FAILED,
        "### PUT /api/push/preferences": push_routes.ERR_UPDATE_PREFS_FAILED,
    }
    for heading, message in documented.items():
        section = " ".join(_section(heading).split())
        assert message in section, f"{heading} does not document {message!r}"
        assert "`500`" in section or "500" in section, heading


def test_push_cause_contract_has_a_negative_control():
    from backend.push_routes import PUSH_REQUEST_ERRORS

    fabricated = "Invalid frobnicator"
    assert fabricated not in PUSH_REQUEST_ERRORS
    assert not _push_documented(fabricated)
    assert not _push_documented("invalid push endpoint origin")


# ── Transport limits are published and owned by the middleware ──────────────


def test_transport_limits_section_documents_the_enforced_values():
    from backend import middleware
    from backend.state import MAX_REQUEST_BODY_BYTES

    section = _section("### Transport limits")
    assert MAX_REQUEST_BODY_BYTES == 1_048_576
    for token in ("413", "Request body too large", "1,048,576", "1,048,577",
                  "503", "Server overloaded", "/livez", "exempt"):
        assert token in section, token

    assert b"Request body too large" in middleware._BODY_TOO_LARGE.body
    assert "Server overloaded - too many concurrent connections" in (
        (ROOT / "backend" / "middleware.py").read_text(encoding="utf-8"))
    assert "LIVENESS_PATH" in (ROOT / "backend" / "middleware.py").read_text(encoding="utf-8")


def test_served_push_contract_declares_the_proof_and_the_source_bucket():
    """S3-2/S7-1: the machine-readable contract names the proof and the bucket.

    Neither read route declared ``X-Push-Auth``, so a generated client could
    not send the proof the handler reads, and every served rate-limit sentence
    said "per IP" although the bucket is one IPv4 address or one IPv6 /64.
    """
    spec = _client().get("/api/openapi.json").json()["paths"]
    for path in ("/api/notifications", "/api/push/validate"):
        parameters = spec[path]["get"].get("parameters", [])
        assert any(
            parameter.get("in") == "header"
            and parameter.get("name", "").lower() == "x-push-auth"
            for parameter in parameters
        ), f"{path} does not declare X-Push-Auth: {parameters!r}"

    for method, path in (
        ("post", "/api/push/subscribe"),
        ("delete", "/api/push/subscribe"),
        ("put", "/api/push/preferences"),
        ("get", "/api/notifications"),
        ("post", "/api/client-error"),
    ):
        description = spec[path][method]["description"]
        assert "per client source (IPv4 address or IPv6 /64)" in description, (
            method, path, description)
        assert "per IP" not in description, (method, path, description)

    assert "X-Push-Auth" in spec["/api/notifications"]["get"]["description"]
    assert "X-Push-Auth" in spec["/api/push/validate"]["get"]["description"]


def test_published_push_auth_examples_pass_the_route_validator():
    """S3-R33-5: a copied example must reproduce the documented authority.

    The route owns the 16-byte ``canonical_b64url`` contract, so the docs gate
    uses that same validator instead of a second length check. The ``"auth":
    "..."`` shape sketch is not an example and is excluded.
    """
    text = API_DOC.read_text(encoding="utf-8")
    header_values = re.findall(r"X-Push-Auth:\s*([A-Za-z0-9_=-]+)", text)
    body_values = re.findall(r'"auth":\s*"([^"]+)"', text)
    values = [value for value in header_values + body_values if value != "..."]
    assert len(values) >= 4, values
    for value in values:
        canonical, error = canonical_b64url(value, 16, "auth")
        assert error is None, (value, error)
        assert canonical == value, (value, canonical)


def test_push_validate_documents_the_enforced_client_id_bound():
    """The 422 bound is one fact: it must not drift between code and docs."""
    from backend.state import MAX_CLIENT_ID_LEN

    text = API_DOC.read_text(encoding="utf-8")
    assert f"exceeds {MAX_CLIENT_ID_LEN} characters" in text
    assert f"{MAX_CLIENT_ID_LEN}-character bound" in text
    description = app.openapi()["paths"]["/api/push/validate"]["get"]["description"]
    assert f"longer than {MAX_CLIENT_ID_LEN} characters" in description


def test_transport_section_is_in_the_table_of_contents():
    text = API_DOC.read_text(encoding="utf-8")
    assert "[Transport limits](#transport-limits)" in text
    assert "### Transport limits" in text


# ── Response-shape claims: archived providers and the provider-name grammar ─


def test_all_archived_provider_omission_is_documented():
    flat = _flat(API_DOC)
    assert "A provider with no live (non-archived) models is **omitted from this map**" in flat
    assert "/api/providers` remains the full registry" in flat


def test_provider_name_contract_documents_the_separator_and_padding():
    flat = _flat(CONFIG_DOC)
    assert "`::` is rejected because it is the model-key separator" in flat
    assert "leading or trailing whitespace is rejected" in flat
    assert "Model ids themselves may contain `::`" in flat


def test_documented_conditional_get_contract():
    flat = _flat(API_DOC)
    for phrase in ("weak comparison", "If-None-Match", "repeated `If-None-Match` field lines",
                   "an empty body"):
        assert phrase in flat, phrase


@pytest.mark.parametrize("path", ["/api/providers", "/frontend/js/app.js"])
def test_documented_304_has_no_body(path, fresh_db):
    # A database-backed endpoint must run against an open database: reads after
    # close() are refused instead of implicitly recreating the file.
    client = _client()
    first = client.get(path, headers={"Accept-Encoding": "identity"})
    assert first.status_code == 200
    second = client.get(path, headers={"If-None-Match": first.headers["etag"]})
    assert second.status_code == 304
    assert second.content == b""


# ── the parser-level body 400 is documented on every body route ─────────────

PARSE_BODY_400 = "There was an error parsing the body"
BODY_ROUTES = (
    ("post", "/api/push/subscribe"),
    ("put", "/api/push/preferences"),
    ("post", "/api/push/test"),
    ("post", "/api/client-error"),
)


def test_every_body_route_documents_the_parser_level_400():
    """FastAPI answers an undecodable body before the handler runs, so that 400
    is not a handler cause; the endpoint lists must not deny it exists."""
    from backend import main

    assert PARSE_BODY_400 in main._BODY_PARSE_400, "the shared sentence lost the literal"
    assert PARSE_BODY_400 in _flat(API_DOC), "the global Error format rule lost the literal"
    spec = _client().get("/api/openapi.json").json()
    for method, path in BODY_ROUTES:
        description = spec["paths"][path][method]["responses"]["400"]["description"]
        assert PARSE_BODY_400 in description, (path, description)


def test_api_md_qualifies_both_body_400_lists_with_the_global_rule():
    push = _section("### Push request validation")
    assert "the JSON parser cannot decode" in push and "#conventions" in push
    client_error = _section("### POST /api/client-error")
    assert "parser-level `400`" in client_error and "#conventions" in client_error


# ── Docs assets: SRI pins the bytes, the CSP still pins the one origin ──────

DOCS_PAGE_PATHS = (middleware.DOCS_SWAGGER_PATH, middleware.DOCS_REDOC_PATH)
_ASSET_TAG_RE = re.compile(r"<(?:script|link)\b[^>]*>", re.IGNORECASE)
_SRI_DIGEST_RE = re.compile(r"sha384-[A-Za-z0-9+/]{64}")


def _cdn_tags(body: str) -> list[str]:
    return [tag for tag in _ASSET_TAG_RE.findall(body) if "cdn.jsdelivr.net" in tag]


@pytest.mark.parametrize("path", DOCS_PAGE_PATHS)
def test_docs_page_pins_every_cdn_asset_with_one_sri_attribute(path):
    """Each CDN script/stylesheet is exactly one tag with one sha384 digest.

    Without SRI the CSP pins only the origin: a CDN compromise or a
    republished npm version at the same path ran unpinned. The test uses the
    shipped digest constants (verified against the live assets once); it never
    fetches the network.
    """
    response = _client().get(path)
    assert response.status_code == 200, path
    tags = _cdn_tags(response.text)
    expected = backend_main._DOCS_PAGE_ASSETS[path]
    assert len(tags) == len(expected), (path, tags)
    for url in expected:
        digest = backend_main.DOCS_ASSET_INTEGRITY[url]
        assert _SRI_DIGEST_RE.fullmatch(digest), (url, digest)
        matching = [tag for tag in tags if f'"{url}"' in tag]
        assert len(matching) == 1, (path, url)
        tag = matching[0]
        assert tag.count("integrity=") == 1, tag
        assert f'integrity="{digest}"' in tag, tag
        assert 'crossorigin="anonymous"' in tag, tag
    # One integrity attribute per CDN tag, with none left over on inline tags.
    assert response.text.count("integrity=") == len(expected), path


@pytest.mark.parametrize("path", DOCS_PAGE_PATHS)
def test_docs_csp_still_allows_only_the_pinned_cdn_origin(path):
    """The origin stays pinned; SRI adds the byte-level pin on top.

    ``connect-src`` also carries the configured websocket origins, so only
    the directives that can load the docs assets are compared.
    """
    csp = _client().get(path).headers["content-security-policy"]
    directives = {
        name: value.split()
        for name, _, value in (
            segment.strip().partition(" ") for segment in csp.split(";"))
    }
    for directive in ("script-src", "style-src"):
        origins = {source for source in directives.get(directive, [])
                   if source.startswith("http")}
        assert origins == {middleware._DOCS_CDN_ORIGIN}, (directive, csp)
    assert directives["default-src"] == ["'self'"], csp
    for url in backend_main._DOCS_PAGE_ASSETS[path]:
        assert url.startswith(middleware._DOCS_CDN_ORIGIN + "/"), url


def test_sri_step_fails_closed_when_the_page_lost_an_asset():
    page = HTMLResponse("<html><head></head></html>")
    with pytest.raises(RuntimeError, match="missing its pinned assets"):
        backend_main._apply_docs_sri(page, (middleware.SWAGGER_UI_CSS_URL,))


def test_sri_step_fails_closed_when_a_digest_is_missing(monkeypatch):
    url = middleware.REDOC_JS_URL
    page = HTMLResponse(f'<html><head><script src="{url}"></script></head></html>')
    monkeypatch.delitem(backend_main.DOCS_ASSET_INTEGRITY, url)
    with pytest.raises(RuntimeError, match="without a pinned digest"):
        backend_main._apply_docs_sri(page, (url,))


def test_sri_step_refuses_an_undeclared_cross_origin_asset():
    page = HTMLResponse(
        '<html><head><script src="https://evil.example/x.js"></script></head></html>')
    with pytest.raises(RuntimeError, match="without a pinned digest"):
        backend_main._apply_docs_sri(page, ())


def test_docs_route_fails_closed_when_a_digest_is_missing(monkeypatch):
    """A missing digest is a 500 at the route, never a page without SRI."""
    monkeypatch.delitem(backend_main.DOCS_ASSET_INTEGRITY, middleware.SWAGGER_UI_JS_URL)
    with pytest.raises(RuntimeError, match="without a pinned digest"):
        _client().get(middleware.DOCS_SWAGGER_PATH)
