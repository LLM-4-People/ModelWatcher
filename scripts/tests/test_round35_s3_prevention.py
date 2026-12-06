"""Round-35 S3 prevention: one served-asset identity feeds both deploy signals.

S3-R35-1: ``/api/deploy-version`` and the service-worker fingerprint cache used
a newest-``st_mtime`` scalar, while the served ``?v=`` identity already carried
size and ctime. An mtime+size-preserving ``app.js`` replacement (``cp -p``,
``rsync -t``, a reproducible build) therefore served the new immutable bytes
while the 60 s poll stayed bit-identical, so an open SPA took ``adopt`` and kept
the old bundle.

S3-R35-1b: the same scalar only walked ``FRONTEND_DIR``, so a served built CSS
outside it (``MW_BUILT_CSS_PATH``, image ``/opt/frontend/tailwind.min.css``)
changed its own ``?v=`` without moving either deploy signal.

The one owner is ``routes._frontend_asset_stamp()``: a numeric digest over the
sorted ``(key, mtime_ns, size, ctime_ns)`` identity of every served asset,
including the stylesheet ``routes._built_css_path()`` actually serves. The
fingerprint cache uses the same value, so both signals move together. An
unchanged tree is stable; a chmod-only ctime change may reload once (the
accepted, documented consequence of the metadata identity).
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_round34_s3_prevention import (
    _index_js_version,
    _replace_same_identity,
    _reset_asset_caches,
)

from backend import main as backend_main
from backend import routes
from backend import state as st

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def private_frontend(tmp_path, monkeypatch):
    """A private frontend tree; no live service or deployment path is read."""
    frontend = tmp_path / "frontend"
    shutil.copytree(ROOT / "frontend", frontend)
    monkeypatch.setattr(st, "FRONTEND_DIR", frontend)
    monkeypatch.setattr(st, "BUILT_CSS_PATH", frontend / "tailwind.min.css")
    _reset_asset_caches()
    try:
        yield frontend
    finally:
        _reset_asset_caches()


def _deploy_version(client: TestClient) -> float:
    response = client.get("/api/deploy-version")
    assert response.status_code == 200, response.text
    value = response.json()["version"]
    assert isinstance(value, float) and not isinstance(value, bool), value
    return value


def _index_version(client: TestClient, rel: str) -> str:
    prefix = re.escape(st.c.static_url_prefix)
    match = re.search(rf"{prefix}/{re.escape(rel)}\?v=([0-9a-f]+)", client.get("/").text)
    assert match, f"the index carries no versioned {rel}"
    return match.group(1)


def _set_mtime(path: Path, epoch: int) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, epoch * 1_000_000_000))


def test_same_size_replacement_moves_deploy_version_url_and_fingerprint(private_frontend):
    """S3-R35-1: an mtime+size-preserving JS replacement moves both signals."""
    client = TestClient(backend_main.app)
    app_js = private_frontend / "js" / "app.js"
    _set_mtime(app_js, 1_700_000_000)

    before_url = _index_js_version(client, "app.js")
    before_version = _deploy_version(client)
    before_fingerprint = routes._asset_fingerprint()

    _replace_same_identity(app_js, b"Entry point.", b"Entry point!")

    after_url = _index_js_version(client, "app.js")
    after_version = _deploy_version(client)
    after_fingerprint = routes._asset_fingerprint()

    assert after_url != before_url, (
        "the served app.js ?v= did not change for the replacement")
    assert after_version != before_version, (
        "the deploy poll did not move for a replacement the served URL saw: "
        f"before={before_version!r} after={after_version!r}")
    assert after_fingerprint != before_fingerprint, (
        "the SW fingerprint cache kept the old hash after the replacement")
    assert routes._asset_fingerprint_cache[0] == routes._frontend_asset_stamp()


def test_served_css_outside_frontend_dir_moves_both_signals(private_frontend, tmp_path, monkeypatch):
    """S3-R35-1b: the stylesheet the route serves is part of the identity."""
    outside = tmp_path / "opt" / "frontend" / "tailwind.min.css"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"/* outside bundle */\n.keep{color:red}\n")
    monkeypatch.setattr(st, "BUILT_CSS_PATH", outside)
    _reset_asset_caches()

    client = TestClient(backend_main.app)
    before_css_url = _index_version(client, "tailwind.min.css")
    before_version = _deploy_version(client)
    before_fingerprint = routes._asset_fingerprint()

    _replace_same_identity(outside, b"color:red", b"color:tan")

    after_css_url = _index_version(client, "tailwind.min.css")
    after_version = _deploy_version(client)
    after_fingerprint = routes._asset_fingerprint()

    assert after_css_url != before_css_url, (
        "the served outside CSS ?v= did not change for the replacement")
    assert after_version != before_version, (
        "the deploy poll ignored the stylesheet the CSS route serves: "
        f"before={before_version!r} after={after_version!r}")
    assert after_fingerprint != before_fingerprint, (
        "the SW fingerprint cache ignored the served outside stylesheet")


def test_deleting_a_non_newest_asset_moves_deploy_version(private_frontend):
    """S3-R35-1: a deletion invisible to max(mtime) must still move the stamp."""
    client = TestClient(backend_main.app)
    for path in private_frontend.rglob("*"):
        if path.is_file():
            _set_mtime(path, 1_700_000_000)
    # Ensure the deleted module is not the newest file, so the old
    # newest-mtime-only stamp cannot move.
    _set_mtime(private_frontend / "js" / "app.js", 1_700_000_010)
    target = private_frontend / "js" / "utils.js"
    _set_mtime(target, 1_699_999_000)

    before_url = _index_js_version(client, "app.js")
    before_version = _deploy_version(client)
    before_fingerprint = routes._asset_fingerprint()

    target.unlink()

    after_url = _index_js_version(client, "app.js")
    after_version = _deploy_version(client)
    after_fingerprint = routes._asset_fingerprint()

    assert after_url != before_url, (
        "the JS tree identity did not see the deleted non-newest module")
    assert after_version != before_version, (
        "a non-newest deletion left the deploy poll bit-identical: "
        f"before={before_version!r} after={after_version!r}")
    assert after_fingerprint != before_fingerprint, (
        "the SW fingerprint cache kept a file that no longer exists")


def test_future_dated_mtime_cannot_pin_the_stamp(private_frontend):
    """A future-dated file must not hide a later same-size replacement."""
    client = TestClient(backend_main.app)
    app_js = private_frontend / "js" / "app.js"
    _set_mtime(app_js, 1_900_000_000)  # 2030, beyond the test clock

    before_url = _index_js_version(client, "app.js")
    before_version = _deploy_version(client)

    _replace_same_identity(app_js, b"Entry point.", b"Entry point!")

    assert _index_js_version(client, "app.js") != before_url
    assert _deploy_version(client) != before_version, (
        "a future-dated mtime pinned the deploy stamp across a replacement")


def test_unchanged_tree_is_stable_across_three_polls(private_frontend):
    """A stable tree must not trigger the deploy reload on every poll."""
    client = TestClient(backend_main.app)
    values = [_deploy_version(client) for _ in range(3)]
    assert values[0] == values[1] == values[2], values
    assert routes._asset_fingerprint() == routes._asset_fingerprint()


def test_normal_mtime_change_still_moves_both_signals(private_frontend):
    """The ordinary deploy shape (a newer, changed file) keeps working."""
    client = TestClient(backend_main.app)
    page = private_frontend / "index.html"
    before_version = _deploy_version(client)
    before_fingerprint = routes._asset_fingerprint()
    before_cache_key = routes._asset_fingerprint_cache[0]

    page.write_text(page.read_text() + "\n")
    _set_mtime(page, int(page.stat().st_mtime) + 5)

    assert _deploy_version(client) != before_version
    assert routes._asset_fingerprint() != before_fingerprint
    assert routes._asset_fingerprint_cache[0] != before_cache_key


def test_chmod_only_metadata_change_moves_the_stamp(private_frontend):
    """The documented ctime consequence: a chmod may reload once."""
    client = TestClient(backend_main.app)
    page = private_frontend / "index.html"
    before_version = _deploy_version(client)
    before_mode = page.stat().st_mode

    os.chmod(page, 0o600)
    try:
        assert _deploy_version(client) != before_version
    finally:
        os.chmod(page, before_mode)
