"""Template encoding and static-asset version contracts.

Three confirmed defects are pinned here:

- Config display text was spliced raw into four syntaxes. An ``app.name`` with
  quotes, ``</script>``, markup, or ``&`` produced invalid manifest JSON, an
  unparsable service worker, a truncated inline script, and an injected
  element. Each destination now encodes its own values exactly once.
- Placeholders were substituted sequentially, so a configured value containing a
  later token was expanded a second time (a name of ``__APP_DESCRIPTION__``
  rendered the description as the page title). Each destination is now one
  single-pass substitution over its vocabulary; inserted text is never rescanned.
- The Inter font's CSS ``url(...)`` and the service worker's icon/badge were
  the only page-referenced long-cached assets without a ``?v=`` hash, and
  ``.woff2`` fell back to ``application/octet-stream`` because the container
  image has no mime database.
"""
from __future__ import annotations

import html as html_lib
import json
import re
from pathlib import Path

import pytest
from _frontend_harness import run_node_script
from fastapi.testclient import TestClient

import backend.routes as routes
import backend.state as st
from backend.main import app

HOSTILE_NAME = 'Acme\'s "Dash" </script><b>bold</b> & R&D'
HOSTILE_DESC = 'R&D <b>bold</b> "quoted" & \'single\' </script>'
INLINE_SCRIPT_RE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S)


@pytest.fixture
def client(fresh_db):
    return TestClient(app)


@pytest.fixture
def hostile(monkeypatch):
    monkeypatch.setattr(st.c, "app_name", HOSTILE_NAME)
    monkeypatch.setattr(st.c, "app_description", HOSTILE_DESC)
    return HOSTILE_NAME, HOSTILE_DESC


# One parse-only node step for a served script. `node --check` compiles a
# script without running it; `vm.Script` is that same compile step, so the
# suite's one node runner (`_frontend_harness.run_node_script`) owns the call,
# its shared budget, and its require_node() skip instead of a second invocation
# here. Compiling is the assertion: nothing in the served script is executed.
_PARSE_ONLY = r"""
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
const [path] = process.argv.slice(2);
new vm.Script(readFileSync(path, 'utf-8'), { filename: path });
"""


def _node_check(tmp_path: Path, source: str, name: str) -> None:
    """Parse one served script with node; execution is not implied by parsing."""
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    checker = tmp_path / "_parse_only.mjs"
    checker.write_text(_PARSE_ONLY, encoding="utf-8")
    run_node_script(checker, args=[str(path)])


def _unescape_page(markup: str, pattern: str) -> str:
    match = re.search(pattern, markup, re.S)
    assert match, f"the page no longer carries {pattern!r}"
    return html_lib.unescape(match.group(1))


# ── Defect 1: one encoder per destination ───────────────────────────────────


def test_manifest_stays_valid_json_and_round_trips_the_raw_strings(client, hostile):
    name, desc = hostile
    response = client.get(f"{st.c.static_url_prefix}/manifest.json")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    data = json.loads(response.text)
    assert data["name"] == name
    assert data["short_name"] == name
    assert data["description"] == desc


def test_manifest_icons_keep_their_per_file_version(client):
    data = json.loads(client.get(f"{st.c.static_url_prefix}/manifest.json").text)
    prefix = st.c.static_url_prefix
    assert data["icons"]
    for icon in data["icons"]:
        url, sep, version = icon["src"].partition("?v=")
        assert sep, f"manifest icon is not versioned: {icon['src']}"
        assert url.startswith(prefix + "/"), icon["src"]
        assert version == routes._file_version(url[len(prefix) + 1:]), icon["src"]


def test_service_worker_parses_and_keeps_the_raw_name_and_versioned_icons(
        tmp_path, client, hostile):
    name, _ = hostile
    body = client.get("/sw.js").text
    # The whole quoted literal is replaced, so the escaped name is JS data.
    literal = re.search(r"data\.title \|\| (\"(?:[^\"\\]|\\.)*\")", body)
    assert literal, "the push fallback title moved or lost its JSON literal"
    assert json.loads(literal.group(1)) == name
    _node_check(tmp_path, body, "served-sw.js")

    prefix = st.c.static_url_prefix
    for icon in ("icon-192.png", "badge-96.png"):
        match = re.search(
            re.escape(f"{prefix}/{icon}") + r"\?v=([0-9a-f]{16})", body)
        assert match, f"{icon} is not versioned in the service worker"
        assert match.group(1) == routes._file_version(icon), icon


def test_the_page_escapes_text_and_attributes_once(client, hostile):
    name, desc = hostile
    page = client.get("/").text

    assert _unescape_page(page, r"<title>(.*?)</title>") == name
    assert _unescape_page(
        page, r'<meta name="description" content="([^"]*)"') == desc
    assert _unescape_page(page, r"<h1[^>]*>(.*?)</h1>") == name

    # One escape pass: the raw strings are HTML, never an element or entity text.
    assert "<b>bold</b>" not in page
    assert "&lt;b&gt;bold&lt;/b&gt;" in page
    assert "R&amp;D" in page
    assert "R&amp;amp;D" not in page, "the display text was escaped twice"

    # The social-card URL is an attribute too, and stays absolute + versioned.
    og_image = _unescape_page(
        page, r'<meta property="og:image" content="([^"]*)"')
    assert og_image.startswith("https://") and "?v=" in og_image


def test_every_inline_page_script_parses_and_cannot_close_its_element(
        tmp_path, client, hostile):
    name, _ = hostile
    page = client.get("/").text
    scripts = INLINE_SCRIPT_RE.findall(page)
    assert len(scripts) >= 2, "the FOUC and globals inline scripts are gone"
    for index, script in enumerate(scripts):
        assert "</script" not in script.lower(), (
            f"inline script {index} contains a raw closing tag")
        _node_check(tmp_path, script, f"inline-{index}.js")

    literal = re.search(r"window\.__APP_NAME__=(\"(?:[^\"\\]|\\.)*\");", page)
    assert literal, "the injected globals script lost its app name"
    assert json.loads(literal.group(1)) == name


# ── Defect 2: each configured value is substituted exactly once ────────────

# A configured value equal to a placeholder token must survive as that literal.
# Sequential ``.replace()`` passes expanded it again (the page title rendered the
# description; the service worker printed the asset fingerprint).
RE_EXPANSION_TOKENS = ("__APP_DESCRIPTION__", "__SITE_URL__", "__CACHE_VERSION__")


@pytest.mark.parametrize("token", RE_EXPANSION_TOKENS)
def test_a_configured_name_is_never_expanded_twice(
        monkeypatch, tmp_path, client, token):
    monkeypatch.setattr(st.c, "app_name", token)

    page = client.get("/").text
    title = html_lib.unescape(
        re.search(r"<title>(.*?)</title>", page, re.S).group(1))
    assert title == token, "the page title expanded a token inside the name"
    assert f'<meta property="og:title" content="{token}">' in page

    manifest = json.loads(
        client.get(f"{st.c.static_url_prefix}/manifest.json").text)
    assert manifest["name"] == token
    assert manifest["short_name"] == token

    body = client.get("/sw.js").text
    literal = re.search(r"data\.title \|\| (\"(?:[^\"\\]|\\.)*\")", body)
    assert literal, "the push fallback title moved or lost its JSON literal"
    assert json.loads(literal.group(1)) == token
    # The cache version is substituted in the same pass and never rescanned.
    cache_name = re.search(r"const CACHE_NAME = '([^']*)'", body).group(1)
    assert re.fullmatch(r"mw-shell-[0-9a-f]{16}", cache_name), cache_name
    _node_check(tmp_path, body, "token-sw.js")


# ── Defect 3: every page-referenced long-cached asset is versioned ─────────


def test_every_page_css_url_is_versioned_by_its_own_file(client):
    page = client.get("/").text
    prefix = st.c.static_url_prefix
    urls = [url for _quote, url in re.findall(r"""url\((['"])([^'"]+)\1\)""", page)
            if url.startswith(prefix + "/")]
    assert urls, "the page no longer references an asset through CSS url()"
    assert any(url.partition("?v=")[0].endswith(".woff2") for url in urls), (
        "the Inter font url is gone")
    for url in urls:
        path, sep, version = url.partition("?v=")
        assert sep, f"CSS url is not versioned: {url}"
        assert version == routes._file_version(path[len(prefix) + 1:]), url


def test_woff2_media_type_does_not_depend_on_the_host_mime_database(client, monkeypatch):
    """The slim image has no /etc/mime.types; the app must own this one type."""
    monkeypatch.setattr("starlette.responses.guess_type", lambda *a, **k: (None, None))
    response = client.get(
        f"{st.c.static_url_prefix}/fonts/inter-latin-wght-normal.woff2")
    assert response.status_code == 200
    assert response.headers["content-type"] == "font/woff2"
