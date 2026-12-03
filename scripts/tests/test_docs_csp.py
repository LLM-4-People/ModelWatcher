"""The API documentation pages: pinned assets and a docs-only CSP.

Pre-fix, ``/api/docs`` and ``/api/redoc`` were the only ``text/html`` responses
without a ``Content-Security-Policy``, while the pages executed third-party code
from floating CDN majors (``swagger-ui-dist@5``, ``redoc@2``) and the Swagger
bootstrap was an inline ``<script>`` with no nonce. A CDN refresh therefore
changed the code the page ran, and the page had no policy to constrain it.

The contract these tests pin:

- both pages are HTML, carry a CSP, and ``/api/openapi.json`` stays JSON;
- every inline script carries the per-request nonce from the header, which
  rotates between requests;
- only the page's own bootstrap script is authorised: a hostile ``app.title``
  is escaped before FastAPI's builder sees it, and any other script the
  template might emit keeps no nonce and is blocked by the policy (fail
  closed, never a generic script authorizer);
- the only third-party origin is the pinned jsDelivr asset path, with an exact
  version (never a floating major), and the favicon is self-hosted;
- the app shell and service-worker policies are unchanged, so the docs policy
  did not leak into the rest of the app;
- ReDoc alone may create its search worker (``worker-src 'self' blob:``), a
  local blob of its own bundle; blocking it leaves search unfiltered;
- no page is granted ``'unsafe-eval'``. ReDoc renders and searches under the
  strict policy (verified in Chromium against redoc@2.5.4), so the Ajv
  ``new Function`` code path is not reachable in normal use.
"""
from __future__ import annotations

import html as html_lib
import json
import re

import pytest
from fastapi.openapi.docs import get_swagger_ui_html
from starlette.testclient import TestClient

import backend.routes as routes
from backend import main as backend_main
from backend import middleware
from backend import state as st
from backend.main import app

_NONCE_RE = re.compile(r"'nonce-([A-Za-z0-9_-]+)'")
_SCRIPT_TAG_RE = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
_SRC_ATTR_RE = re.compile(r"\bsrc\s*=", re.IGNORECASE)
_NONCE_ATTR_RE = re.compile(r'\bnonce="([^"]*)"', re.IGNORECASE)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_EXACT_VERSION_RE = re.compile(r"@\d+\.\d+\.\d+")
_ORIGIN_RE = re.compile(r"https://[A-Za-z0-9.\-]+")
_CDN_URL_RE = re.compile(r"https://cdn\.jsdelivr\.net[^\s\"'<>]*")
_FORBIDDEN_HOSTS = (
    "fastapi.tiangolo.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
)

DOCS_PAGES = (middleware.DOCS_SWAGGER_PATH, middleware.DOCS_REDOC_PATH)

# A configured app name that closes the title element and opens a script. The
# builder splices ``title`` raw, so this is an executable script unless the
# route escapes it and the nonce step refuses scripts it did not generate.
HOSTILE_TITLE = "</title><script>alert(1)</script>"
_DOCS_TITLE_SUFFIX = {
    middleware.DOCS_SWAGGER_PATH: " - Swagger UI",
    middleware.DOCS_REDOC_PATH: " - ReDoc",
}
_DOCS_INLINE_SCRIPTS = {
    # Swagger's bootstrap; ReDoc's template has no inline script here.
    middleware.DOCS_SWAGGER_PATH: 1,
    middleware.DOCS_REDOC_PATH: 0,
}
_OAUTH2_TITLE = "Swagger UI: OAuth2 Redirect"


@pytest.fixture(scope="module")
def client():
    """The built app; the docs routes touch no database, so no lifespan is needed."""
    return TestClient(app)


def _directives(header: str) -> dict[str, list[str]]:
    """Parse a CSP header into ``{directive: [source, ...]}``."""
    directives: dict[str, list[str]] = {}
    for segment in header.split(";"):
        segment = segment.strip()
        if not segment:
            continue
        name, _, value = segment.partition(" ")
        directives[name] = value.split()
    return directives


def _csp(response) -> str:
    return response.headers["content-security-policy"]


def _nonce(header: str) -> str:
    match = _NONCE_RE.search(header)
    assert match, header
    return match.group(1)


def _script_tags(html: str) -> list[str]:
    return [match.group(0) for match in _SCRIPT_TAG_RE.finditer(html)]


def _inline_scripts(html: str) -> list[str]:
    return [tag for tag in _script_tags(html) if not _SRC_ATTR_RE.search(tag)]


def _src_scripts(html: str) -> list[str]:
    return [tag for tag in _script_tags(html) if _SRC_ATTR_RE.search(tag)]


def _title_text(html: str) -> str:
    match = _TITLE_RE.search(html)
    assert match, "the page lost its <title>"
    return html_lib.unescape(match.group(1))


def _expected_app_policy(nonce_value: str) -> dict[str, list[str]]:
    """The one app policy, directive for directive.

    The nonce and base-uri are the only per-request / per-deployment values;
    everything else is the reviewed list. A dict (not a string) lets directive
    order change while adding or dropping a source still fails.
    """
    return {
        "default-src": ["'self'"],
        "script-src": ["'self'", f"'nonce-{nonce_value}'"],
        "style-src": ["'self'", "'unsafe-inline'"],
        "img-src": ["'self'", "data:"],
        "connect-src": ["'self'"],
        "font-src": ["'self'"],
        "manifest-src": ["'self'"],
        "worker-src": ["'self'"],
        "object-src": ["'none'"],
        "frame-ancestors": ["'self'"],
        "base-uri": [middleware._csp_base_uri()],
    }


def _expected_docs_policy(nonce_value: str, *, search_worker: bool = False) -> dict[str, list[str]]:
    policy = {
        "default-src": ["'self'"],
        "script-src": ["'self'", f"'nonce-{nonce_value}'", "https://cdn.jsdelivr.net"],
        "style-src": ["'self'", "'unsafe-inline'", "https://cdn.jsdelivr.net"],
        "img-src": ["'self'", "data:"],
        "connect-src": ["'self'"],
        "font-src": ["'self'"],
        "object-src": ["'none'"],
        "frame-ancestors": ["'self'"],
        "base-uri": [middleware._csp_base_uri()],
    }
    if search_worker:
        # ReDoc builds its local search index in a Blob worker; blocking it
        # leaves search unfiltered. Another docs page must not get this.
        policy["worker-src"] = ["'self'", "blob:"]
    return policy


# ── Both docs pages are HTML with a policy; OpenAPI stays JSON ──────────────


@pytest.mark.parametrize("path", DOCS_PAGES)
def test_docs_pages_are_html_with_a_content_security_policy(client, path):
    response = client.get(path)
    assert response.status_code == 200, path
    assert response.headers["content-type"].startswith("text/html"), path
    assert "content-security-policy" in response.headers, path
    assert len(response.headers.get_list("content-security-policy")) == 1, path
    # Served through the one security-header builder, not a bare HTMLResponse.
    assert response.headers["x-content-type-options"] == "nosniff", path
    assert response.headers["x-frame-options"] == "SAMEORIGIN", path
    assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin", path
    # A nonce is per request, so a shared cache must never pair this body with
    # another request's header.
    assert response.headers["cache-control"] == "no-cache, private", path


def test_openapi_document_stays_json_and_has_no_document_policy(client):
    response = client.get("/api/openapi.json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "text/html" not in response.headers["content-type"]
    assert "content-security-policy" not in response.headers
    schema = json.loads(response.content)
    assert schema["openapi"].startswith("3.")
    assert "/api/metrics" in schema["paths"]
    # The docs pages are HTML served outside the schema, exactly as FastAPI's
    # own (include_in_schema=False) docs routes were.
    assert "/api/docs" not in schema["paths"]
    assert "/api/redoc" not in schema["paths"]


# ── One nonce: the header's, on every inline script, rotated per request ────


@pytest.mark.parametrize("path", DOCS_PAGES)
def test_nonce_matches_every_inline_script_and_rotates(client, path):
    first, second = client.get(path), client.get(path)
    first_nonce, second_nonce = _nonce(_csp(first)), _nonce(_csp(second))
    assert first_nonce != second_nonce, "the nonce must be per request"

    for response, expected in ((first, first_nonce), (second, second_nonce)):
        inline = _inline_scripts(response.text)
        for tag in inline:
            match = _NONCE_ATTR_RE.search(tag)
            assert match, f"inline script without a nonce: {tag}"
            assert match.group(1) == expected, (tag, expected)
        # A `<script src>` is authorised by the pinned CDN origin, not a nonce.
        for tag in _src_scripts(response.text):
            assert not _NONCE_ATTR_RE.search(tag), tag

    # Swagger UI's bootstrap is inline, so it must actually be covered; ReDoc's
    # template has no inline script in this FastAPI version, so it is checked
    # only when one appears.
    if path == middleware.DOCS_SWAGGER_PATH:
        assert len(_inline_scripts(first.text)) >= 1


def test_swagger_oauth2_redirect_page_is_covered_too(client):
    """The popup kept by disabling FastAPI's docs_url still runs inline code."""
    response = client.get(middleware.DOCS_OAUTH2_REDIRECT_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    nonce = _nonce(_csp(response))
    inline = _inline_scripts(response.text)
    assert inline, "the redirect page is one inline script"
    for tag in inline:
        match = _NONCE_ATTR_RE.search(tag)
        assert match and match.group(1) == nonce, tag
    assert _directives(_csp(response)) == _expected_docs_policy(nonce)


# ── A hostile configured title is text, and only the bootstrap is authorised ─


@pytest.mark.parametrize("path", DOCS_PAGES)
def test_hostile_app_title_is_escaped_text_not_markup(monkeypatch, client, path):
    """``app.title`` reaches <title> escaped, and only the bootstrap is nonced.

    FastAPI's builders splice ``title`` unescaped, so the route owns the
    escape. If that regressed, this test's script-shape assertions fail; the
    nonce allow-list is the independent second defence (next test).
    """
    monkeypatch.setattr(app, "title", HOSTILE_TITLE)
    response = client.get(path)
    assert response.status_code == 200, path
    body = response.text
    nonce = _nonce(_csp(response))

    assert "<script>alert" not in body, "the title created a script element"
    assert HOSTILE_TITLE not in body, "the title reached the page as markup"

    inline = _inline_scripts(body)
    assert len(inline) == _DOCS_INLINE_SCRIPTS[path], inline
    for tag in inline:
        match = _NONCE_ATTR_RE.search(tag)
        assert match and match.group(1) == nonce, tag

    # The visible title is the configured name plus the page suffix.
    assert _title_text(body) == HOSTILE_TITLE + _DOCS_TITLE_SUFFIX[path]


def test_oauth2_redirect_page_carries_no_configured_text_and_one_bootstrap(
        monkeypatch, client):
    """The redirect template interpolates nothing, so a hostile title cannot reach it."""
    monkeypatch.setattr(app, "title", HOSTILE_TITLE)
    response = client.get(middleware.DOCS_OAUTH2_REDIRECT_PATH)
    assert response.status_code == 200
    body = response.text
    nonce = _nonce(_csp(response))

    assert HOSTILE_TITLE not in body
    assert "<script>alert" not in body
    inline = _inline_scripts(body)
    assert len(inline) == 1, inline
    match = _NONCE_ATTR_RE.search(inline[0])
    assert match and match.group(1) == nonce
    assert _title_text(body) == _OAUTH2_TITLE


def test_the_builder_splices_a_raw_title_and_the_nonce_step_refuses_extra_scripts():
    """The pre-fix shape, and the structural defence that closes it.

    Proves both halves directly: FastAPI's builder inserts the raw title (the
    defect the route's escape prevents), and ``_nonce_inline_scripts`` grants
    the nonce only to the reviewed bootstrap, so the injected script would be
    blocked by the docs CSP even if a template change reintroduced it.
    """
    page = get_swagger_ui_html(
        openapi_url="/api/openapi.json",
        title=f"{HOSTILE_TITLE} - Swagger UI",
    )
    body = page.body.decode("utf-8")
    assert "<script>alert(1)</script>" in body, (
        "the builder stopped splicing the title raw; retire the escape test only "
        "after confirming the nonce allow-list still covers the bootstrap")
    assert len(_inline_scripts(body)) == 2

    rewritten = backend_main._nonce_inline_scripts(
        page, "test-nonce", backend_main._DOCS_SWAGGER_BOOTSTRAP).body.decode("utf-8")
    tags = _inline_scripts(rewritten)
    assert len(tags) == 2
    nonced = [tag for tag in tags if _NONCE_ATTR_RE.search(tag)]
    assert len(nonced) == 1, nonced
    assert _NONCE_ATTR_RE.search(nonced[0]).group(1) == "test-nonce"
    assert any(tag.strip().lower() == "<script>" for tag in tags), (
        "the injected script was authorised by the nonce step")


# ── Assets: exact versions, one allowed origin, no third-party font/favicon ──


def test_docs_html_contacts_only_the_pinned_jsdelivr_assets(client):
    origins = set()
    for path in DOCS_PAGES:
        html = client.get(path).text
        origins.update(_ORIGIN_RE.findall(html))
        for host in _FORBIDDEN_HOSTS:
            assert host not in html, (path, host)
        # The favicon is this app's own icon, not FastAPI's CDN copy.
        assert f"{st.c.static_url_prefix}/icon-32.png" in html, path
        # Google Fonts is disabled rather than allow-listed.
        assert "Montserrat" not in html, path
    assert origins == {"https://cdn.jsdelivr.net"}


def test_docs_favicon_carries_its_content_hash(client):
    """Both docs pages serve the icon at the app shell's versioned URL.

    Without ``?v=`` the favicon kept a 30-day asset-cache entry across an icon
    change; the docs pages use the one versioned-URL owner in ``routes``.
    """
    version = routes._file_version("icon-32.png")
    expected = f"{st.c.static_url_prefix}/icon-32.png?v={version}"
    assert routes.static_asset_url("icon-32.png") == expected
    assert routes.static_asset_url("icon-32.png", "/mounted") == "/mounted" + expected

    for path in DOCS_PAGES:
        body = client.get(path).text
        match = re.search(
            r'<link rel="shortcut icon" href="([^"]*icon-32\.png[^"]*)"', body)
        assert match, f"{path} no longer references icon-32.png"
        assert html_lib.unescape(match.group(1)) == expected, path


def test_pinned_asset_urls_are_exact_versions_not_a_floating_major(client):
    exact = (
        (middleware.SWAGGER_UI_JS_URL, "swagger-ui-dist", "swagger-ui-bundle.js"),
        (middleware.SWAGGER_UI_CSS_URL, "swagger-ui-dist", "swagger-ui.css"),
        (middleware.REDOC_JS_URL, "redoc", "redoc.standalone.js"),
    )
    for url, package, filename in exact:
        assert _EXACT_VERSION_RE.search(url), url
        assert f"/npm/{package}@" in url, url
        assert url.endswith("/" + filename), url
        # A floating major is exactly the defect: `@5/` or `@2/`.
        assert not re.search(rf"/npm/{package}@\d+/", url), url

    swagger = client.get(middleware.DOCS_SWAGGER_PATH).text
    redoc = client.get(middleware.DOCS_REDOC_PATH).text
    assert middleware.SWAGGER_UI_JS_URL in swagger
    assert middleware.SWAGGER_UI_CSS_URL in swagger
    assert middleware.REDOC_JS_URL in redoc
    for html in (swagger, redoc):
        for url in _CDN_URL_RE.findall(html):
            assert _EXACT_VERSION_RE.search(url), url


# ── The docs policy is scoped: the app and SW policies are unchanged ────────


def _assert_app_policy(response):
    nonce = _nonce(_csp(response))
    directives = _directives(_csp(response))
    assert directives == _expected_app_policy(nonce)
    assert "https://cdn.jsdelivr.net" not in _csp(response)
    assert "'unsafe-eval'" not in _csp(response)


def test_app_shell_policy_is_unchanged(client):
    _assert_app_policy(client.get("/"))


def test_service_worker_policy_is_unchanged(client):
    _assert_app_policy(client.get("/sw.js"))


@pytest.mark.parametrize("path", DOCS_PAGES)
def test_docs_policy_is_not_the_app_policy(client, path):
    csp = _csp(client.get(path))
    directives = _directives(csp)
    assert directives == _expected_docs_policy(
        _nonce(csp), search_worker=path == middleware.DOCS_REDOC_PATH)
    # The docs policy adds the CDN and drops the sources only the app shell
    # needs, so the two lists cannot be the same object by accident. The search
    # worker is ReDoc's alone; Swagger UI and the redirect page keep the strict
    # app-level worker policy.
    assert "manifest-src" not in directives
    if path == middleware.DOCS_REDOC_PATH:
        assert directives["worker-src"] == ["'self'", "blob:"]
    else:
        assert "worker-src" not in directives


# ── No eval: ReDoc renders (and searches) under the strict policy ───────────


@pytest.mark.parametrize(
    "path", (*DOCS_PAGES, middleware.DOCS_OAUTH2_REDIRECT_PATH))
def test_no_docs_page_is_granted_unsafe_eval(client, path):
    """ReDoc's bundle embeds Ajv, but rendering/search never compiles a validator.

    Verified against redoc@2.5.4 in Chromium: with this exact policy the page
    renders and search returns results, with no CSP eval violation. If a future
    bundle demonstrably needs it, scope ``'unsafe-eval'`` to DOCS_REDOC_PATH
    only and split this assertion; never add it to the app policy.
    """
    csp = _csp(client.get(path))
    assert "'unsafe-eval'" not in csp
    assert "'unsafe-eval'" not in middleware._csp_for(path, "reference-nonce")
