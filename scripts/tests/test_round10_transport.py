"""Round-10 R2 prevention tests: one HTTP transport contract per resource.

Each test names the defect it prevents:

- **R2-1** - the ETag helper built its 304 with ``media_type``, so ``/api/*`` and
  ``/frontend/js/*.js`` answered a 304 carrying ``Content-Type`` while the static
  mount answered one without it. RFC 9110 §15.4.5 says a 304 SHOULD NOT generate
  representation metadata; the app now answers one 304 shape everywhere.
- **R2-3** - the static mount served second spellings of the same URL
  (``//``, ``.``, a trailing slash) and the raw templates behind them. A raw
  ``index.html``/``sw.js``/``manifest.json`` shipped unsubstituted placeholders,
  a raw ``js/app.js`` shipped imports without ``?v=``, and ``/frontend/js/app.js/``
  received the 30-day asset policy although its body depends on every module.
- **R2-5** - the model-key contract text promised a handler 400 for an over-long
  key (FastAPI's declared ``max_length`` answers 422 first) and a NUL check that
  never existed, while ``/api/deploy-version`` documented its float as a string.
- **R2-6** - ``client_id`` had two grammars: a newline/RLO/TAB was a 200 on
  ``/api/notifications`` and a 400 on ``/api/push/validate``, and NUL reported
  two different causes. One grammar now answers both routes.
- **R2-7** - a malformed JSON body published Pydantic's ``json_invalid`` byte
  offset as a field name (``Invalid 15: ...``), and a non-object body printed a
  bare sentence with no subject.

Alias paths are driven through raw ASGI: ``httpx`` normalises ``.``/``..``
segments before sending, so ``TestClient`` cannot request the spelling the
mount used to accept.
"""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import backend.http_utils as http_utils
import backend.push_routes as push_routes
import backend.push_service as push_service
import backend.state as st
from backend.main import app

STATIC_PREFIX = st.c.static_url_prefix
MOUNT_ASSET = f"{STATIC_PREFIX}/icon-32.png"

# Every surface whose conditional GET is built by ``http_utils.etag_response``
# (the mount is the control: it owns its 304 through ``NotModifiedResponse``).
ETAGGED_PATHS = (
    "/api/config",
    "/api/providers",
    "/api/model-info",
    "/api/metrics",
    f"{STATIC_PREFIX}/js/app.js",
)

# One resource, one URL. Each entry was a 200 before the mount guard.
ALIAS_PATHS = (
    f"{STATIC_PREFIX}/index.html",
    f"{STATIC_PREFIX}/sw.js",
    f"{STATIC_PREFIX}/manifest.json/",
    f"{STATIC_PREFIX}//manifest.json",
    f"{STATIC_PREFIX}//js/app.js",
    f"{STATIC_PREFIX}/js//app.js",
    f"{STATIC_PREFIX}/js/./app.js",
    f"{STATIC_PREFIX}/js/app.js/",
    f"{STATIC_PREFIX}/./index.html",
)

CANONICAL_ASSETS = (
    f"{STATIC_PREFIX}/icon-32.png",
    f"{STATIC_PREFIX}/icon-48.png",
    f"{STATIC_PREFIX}/icon-192.png",
    f"{STATIC_PREFIX}/icon-512.png",
    f"{STATIC_PREFIX}/icon-maskable-512.png",
    f"{STATIC_PREFIX}/badge-96.png",
    f"{STATIC_PREFIX}/og-image.jpg",
    f"{STATIC_PREFIX}/fonts/inter-latin-wght-normal.woff2",
    f"{STATIC_PREFIX}/js/vendor/chart.umd.min.js",
    f"{STATIC_PREFIX}/js/vendor/chartjs-adapter-date-fns.bundle.min.js",
    f"{STATIC_PREFIX}/js/app.js",
    f"{STATIC_PREFIX}/manifest.json",
    f"{STATIC_PREFIX}/input.css",
    f"{STATIC_PREFIX}/tokens.css",
)


@pytest.fixture
def client(fresh_db):
    """The real app with an initialised (empty) database."""
    return TestClient(app)


@pytest.fixture
def built_css(tmp_path, monkeypatch):
    """Point the CSS route at a real artifact; the deployment path may be absent."""
    artifact = tmp_path / "tailwind.min.css"
    artifact.write_bytes(b"/* round-10 bundle */\n")
    monkeypatch.setattr(st, "BUILT_CSS_PATH", artifact)
    return artifact


def _raw_get(path: str) -> dict:
    """Drive the ASGI app with the exact ``path`` string (no client normalising)."""
    raw_path, _, query = path.partition("?")
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": raw_path,
        "raw_path": raw_path.encode(), "query_string": query.encode(),
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80), "state": {},
    }
    sent = {"status": None, "headers": {}, "body": b""}
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        # Never replay the request: a file response streams while it waits for
        # a disconnect, so a replayed one makes it spin.
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
            sent["headers"] = {key.decode().lower(): value.decode()
                               for key, value in message.get("headers", [])}
        elif message["type"] in ("http.response.body", "http.response.pathsend"):
            sent["body"] += message.get("body", b"")

    asyncio.run(asyncio.wait_for(app(scope, receive, send), 20))
    return sent


# ── R2-1: one 304 shape for every conditional GET ───────────────────────────


@pytest.mark.parametrize("path", (*ETAGGED_PATHS, MOUNT_ASSET))
def test_304_carries_no_representation_metadata(client, path):
    """A 304 carries ETag/Vary/cache headers only - never the entity's type."""
    first = client.get(path, headers={"Accept-Encoding": "identity"})
    assert first.status_code == 200, (path, first.text)
    assert first.headers.get("content-type"), f"{path}: the 200 lost its media type"
    etag = first.headers["etag"]

    conditional = client.get(path, headers={"If-None-Match": etag,
                                           "Accept-Encoding": "gzip"})
    assert conditional.status_code == 304, (path, conditional.text)
    assert conditional.content == b"", f"{path}: a 304 carried a body"
    assert conditional.headers["etag"] == etag, path
    assert conditional.headers["vary"] == "Accept-Encoding", path
    assert conditional.headers.get("cache-control"), path
    for absent in ("content-type", "content-length", "content-encoding"):
        assert absent not in conditional.headers, (
            f"{path}: the 304 published representation metadata {absent!r}")


def test_200_identity_and_gzip_still_negotiate(client):
    """Dropping the 304's media type must not touch the two 200 responses."""
    identity = client.get(MOUNT_ASSET, headers={"Accept-Encoding": "identity"})
    assert identity.status_code == 200
    js_identity = client.get(f"{STATIC_PREFIX}/js/app.js",
                             headers={"Accept-Encoding": "identity"})
    assert js_identity.status_code == 200
    assert js_identity.headers.get("content-type") == "application/javascript"
    assert js_identity.headers.get("content-length") == str(len(js_identity.content))

    js_gzip = client.get(f"{STATIC_PREFIX}/js/app.js",
                         headers={"Accept-Encoding": "gzip"})
    assert js_gzip.status_code == 200
    assert js_gzip.headers.get("content-type") == "application/javascript"
    if js_gzip.headers.get("content-encoding") == "gzip":
        # TestClient decodes the body but keeps the compressed Content-Length,
        # so the observable contract is "smaller on the wire, same entity".
        assert int(js_gzip.headers["content-length"]) <= len(js_identity.content)


# ── R2-3: one URL spelling per asset; no raw template is reachable ──────────


@pytest.mark.parametrize("path", ALIAS_PATHS)
def test_non_canonical_asset_urls_are_404_not_aliases(path):
    response = _raw_get(path)
    assert response["status"] == 404, (path, response["status"])
    assert "location" not in response["headers"], path
    assert response["body"] == b'{"error":"Not Found"}', (path, response["body"])
    assert response["headers"]["content-type"].startswith("application/json"), path
    assert response["headers"]["cache-control"] == "no-cache", path


@pytest.mark.parametrize("path", CANONICAL_ASSETS)
def test_canonical_asset_urls_still_serve(client, path):
    response = client.get(path, headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200, (path, response.text)
    assert response.content, path


def test_canonical_built_css_still_serves(client, built_css):
    response = client.get(f"{STATIC_PREFIX}/tailwind.min.css",
                          headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200
    assert response.content == built_css.read_bytes()


def test_hashed_asset_url_is_still_immutable(client):
    """The canonical generated URL is immutable; an unvalidated version is not.

    The mount now resolves ``?v=`` against the file's content version, so the
    test must ask for the URL the generator emits (a fixed bogus value is the
    S3-5 defect, covered by ``test_round32_s3_findings.py``).
    """
    from backend import routes

    response = client.get(routes.static_asset_url("icon-32.png"),
                          headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_the_mount_root_still_redirects(client):
    response = client.get(STATIC_PREFIX, follow_redirects=False)
    assert response.status_code == 307
    assert urlsplit(response.headers["location"]).path == f"{STATIC_PREFIX}/"


def test_no_html_under_the_static_prefix_carries_the_asset_policy(client):
    """The immutable policy is for validated assets, never for a document."""
    responses = [(response.status_code, dict(response.headers))
                 for response in (
                     client.get(path, headers={"Accept-Encoding": "identity"})
                     for path in (*CANONICAL_ASSETS, f"{STATIC_PREFIX}/index.html"))]
    responses += [(raw["status"], raw["headers"]) for raw in map(_raw_get, ALIAS_PATHS)]
    for status, headers in responses:
        content_type = headers.get("content-type", "")
        cache_control = headers.get("cache-control", "")
        assert not (content_type.startswith("text/html") and "immutable" in cache_control), (
            status, content_type, cache_control)


# ── R2-5: the model-key contract is the enforced one ────────────────────────

MODEL_ROUTES = ("/api/metrics", "/api/model-info", "/api/audit")


@pytest.mark.parametrize("path", MODEL_ROUTES)
def test_explicitly_empty_model_is_the_handler_400(client, path):
    response = client.get(path, params={"model": ""})
    assert response.status_code == 400, (path, response.text)
    assert response.json() == {"error": "Invalid model"}, path


@pytest.mark.parametrize("path", MODEL_ROUTES)
def test_over_long_model_is_the_declared_422_bound(client, path):
    response = client.get(path, params={"model": "x" * (st.MAX_MODEL_KEY_LEN + 1)})
    assert response.status_code == 422, (
        f"{path}: the length bound is FastAPI's declared 422, not a handler 400")
    body = response.json()
    assert set(body) == {"error"}, body
    for clause in ("Invalid model", str(st.MAX_MODEL_KEY_LEN)):
        assert clause in body["error"], (path, body)


@pytest.mark.parametrize(("path", "status", "body"), [
    ("/api/metrics", 404, {"error": "Model not found"}),
    ("/api/model-info", 404, {"error": "Model not found"}),
    ("/api/audit", 200, {"latest": None, "history": []}),
])
def test_nul_model_key_is_the_routes_unknown_key_answer(client, path, status, body):
    """A control-character key is not a published 400: it is simply unknown.

    A configured model id may legally contain one (``models.yaml`` only checks a
    non-empty string), so a query-level 400 would make a listed model
    unaddressable while the registry still shows it.
    """
    response = client.get(path, params={"model": "\x00"})
    assert response.status_code == status, (path, response.text)
    assert response.json() == body, path


def test_model_info_400_description_names_only_reachable_causes():
    description = app.openapi()["paths"]["/api/model-info"]["get"][
        "responses"]["400"]["description"]
    assert "empty" in description
    assert str(st.MAX_MODEL_KEY_LEN) in description
    assert "422" in description
    assert "MAX_MODEL_KEY_LEN" not in description
    assert "NUL" not in description


def test_deploy_version_is_documented_as_a_number(client):
    response = client.get("/api/deploy-version")
    assert response.status_code == 200
    version = response.json()["version"]
    assert isinstance(version, float) and not isinstance(version, bool), version

    operation = app.openapi()["paths"]["/api/deploy-version"]["get"]
    assert "as a number" in operation["description"]
    assert "as a string" not in operation["description"]
    schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/DeployVersion"}, schema
    assert "number" in str(app.openapi()["components"]["schemas"]["DeployVersion"])


# ── R2-6: one client_id grammar for both routes ─────────────────────────────

# ``client_id`` spellings as they appear in a query string. The percent
# escapes are deliberate: ``%ED%A0%80`` is invalid UTF-8 and Starlette decodes
# it with ``errors="replace"`` before the handler, exactly like a browser.
CLIENT_ID_VECTORS = (
    ("nul", "%00"),
    ("lf", "%0A"),
    ("rlo", "%E2%80%AE"),
    ("line-separator", "%E2%80%A8"),
    ("tab", "%09"),
    ("invalid-utf8", "%ED%A0%80"),
    ("64", "c_" + "a" * 62),
    ("65", "c_" + "a" * 63),
    ("valid", "c_abcd1234"),
    ("empty", ""),
)


@pytest.fixture
def push_grammar(monkeypatch):
    """Push available, a fresh shared budget, and a ceiling high enough to probe."""
    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(st.c, "notif_rate_limit_validate", 1000)
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})


@pytest.mark.parametrize(("label", "value"), CLIENT_ID_VECTORS)
def test_both_routes_answer_one_client_id_grammar(client, push_grammar, label, value):
    history = client.get(f"/api/notifications?client_id={value}")
    validate = client.get(f"/api/push/validate?client_id={value}")
    assert history.status_code == validate.status_code, (
        label, history.status_code, history.text, validate.status_code, validate.text)
    if history.status_code == 400:
        assert history.json() == validate.json(), (label, history.text, validate.text)
        assert history.json()["error"] in push_service.PUSH_CLIENT_ID_ERRORS, label


def test_client_id_causes_have_one_owner_and_one_description():
    description = app.openapi()["paths"]["/api/notifications"]["get"][
        "responses"]["400"]["description"]
    for cause in push_routes.PUSH_VALIDATE_ERRORS:
        assert f"`{cause}`" in description, cause
    assert "push_routes.PUSH_VALIDATE_ERRORS" in description
    # The grammar has one owner; the adapter's names are aliases of it.
    for name in ("ERR_NULL_BYTES", "ERR_CLIENT_ID_TYPE", "ERR_CLIENT_ID_TOO_LONG",
                 "ERR_CLIENT_ID_CHARS"):
        assert getattr(push_routes, name) in push_service.PUSH_CLIENT_ID_ERRORS, name
    assert push_routes.ERR_CLIENT_ID_CHARS == push_service.ERR_CLIENT_ID_CHARS
    assert push_routes.ERR_NULL_BYTES == push_service.ERR_NULL_BYTES


def test_shared_budget_counts_a_grammar_rejection(fresh_db, monkeypatch):
    """A rejected client_id still spends one lookup, on either route.

    The budget is consumed before the field rule, so alternating a malformed
    value between history and validate cannot turn the grammar into a free
    probe of the shared allowance.
    """
    monkeypatch.setattr(st.c, "notif_rate_limit_validate", 2)
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    monkeypatch.setattr(push_routes, "push_available", True)

    client = TestClient(app, client=("198.51.100.22", 5000))
    bad = "c_bad%1B"
    assert client.get(f"/api/notifications?client_id={bad}").status_code == 400
    assert client.get(f"/api/push/validate?client_id={bad}").status_code == 400

    limited = client.get("/api/notifications")
    assert limited.status_code == 429
    assert limited.json() == {"error": "Rate limited"}
