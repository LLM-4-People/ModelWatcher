"""HTTP contract: 405 headers, shared provider filter, gzip negotiation, CSS serving.

Every case here runs against the real app in-process on the throwaway data dir
from ``conftest.py``. The pre-fix tree failed all four families:

- a 405 dropped the ``Allow`` header Starlette had already computed;
- ``/api/providers`` and ``/api/metrics`` parsed the same ``providers`` filter
  differently (``"A, B"`` and ``","``);
- ``Accept-Encoding: GZIP`` got gzip from the pre-compressed cache path and
  identity from the compression middleware;
- a missing built stylesheet raised ``FileNotFoundError`` on a public route,
  and a stale one was served without any signal.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import shutil
import socket
import sys
import time
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from backend.main import app

STATIC_PREFIX = "/frontend"


def _client() -> TestClient:
    return TestClient(app)


# ── 405 forwards the Allow header the raise site computed ───────────────────


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/config"),
    ("OPTIONS", "/health"),
])
def test_method_not_allowed_carries_allow(method, path):
    """RFC 9110 requires Allow on a 405; Starlette already put it in exc.headers."""
    response = _client().request(method, path)
    assert response.status_code == 405
    assert response.json() == {"error": "Method Not Allowed"}
    allow = response.headers.get("allow")
    assert allow is not None, "a 405 without Allow is not a valid HTTP response"
    assert "GET" in {token.strip().upper() for token in allow.split(",")}


# ── One provider-filter normaliser, two documented empty-value contracts ────

FILTER_CASES = ["none", "empty", "comma", "spaces", "pair_spaced", "pair_tight",
                "duplicate", "second_padded"]


def _filter_case(case, first, second):
    """(raw query value, expected provider set) for one documented shape."""
    if case == "none":
        return None, {first, second}
    if case == "empty":
        return "", {first, second}
    if case == "comma":
        return ",", {first, second}
    if case == "spaces":
        return " , ", {first, second}
    if case == "pair_spaced":
        return f"{first}, {second}", {first, second}
    if case == "pair_tight":
        return f"{first},{second}", {first, second}
    if case == "duplicate":
        return f"{first},{first}", {first}
    if case == "second_padded":
        return f" {second} ", {second}
    raise AssertionError(case)


def _seed_registry_providers():
    """Replace model_cache with one online model per configured provider."""
    from backend import state as st
    from backend.metrics import make_cache_entry

    names = sorted({entry["provider"] for entry in st.model_registry})
    assert len(names) >= 2, "the contract test needs two configured providers"
    saved_models = dict(st.model_cache)
    saved_metrics = dict(st.metrics_cache)
    st.model_cache.clear()
    for name in names:
        st.model_cache[f"{name}::filter-contract"] = make_cache_entry(
            status="online",
            last_test={"success": True, "tps": 1.0},
            last_benchmark_epoch=1.0,
            first_ts_epoch=1.0,
            recent_history=[],
        )
    st.invalidate_metrics_cache()
    return names, saved_models, saved_metrics


def _restore(saved_models, saved_metrics):
    from backend import state as st

    st.model_cache.clear()
    st.model_cache.update(saved_models)
    st.metrics_cache.clear()
    st.metrics_cache.update(saved_metrics)


@pytest.mark.parametrize("case", FILTER_CASES)
def test_provider_filter_is_shared_across_endpoints(fresh_db, case):
    """Both routes trim tokens, drop empties, and read an empty selection as all."""
    names, saved_models, saved_metrics = _seed_registry_providers()
    try:
        raw, expected = _filter_case(case, names[0], names[1])

        params = {} if raw is None else {"providers": raw}
        client = _client()
        providers_body = client.get("/api/providers", params=params).json()
        metrics_body = client.get("/api/metrics", params=params).json()

        summary_selected = set(metrics_body["providers"])
        model_selected = {key.split("::")[0] for key in metrics_body
                          if key not in ("providers", "_snapshot_ts")}

        assert set(providers_body) == expected, (case, raw)
        assert summary_selected == expected, (case, raw)
        assert model_selected == expected, (case, raw)
    finally:
        _restore(saved_models, saved_metrics)


def test_detail_providers_keeps_its_summaries_only_contract(fresh_db):
    """The normaliser is shared, but an explicitly empty detail filter stays []."""
    names, saved_models, saved_metrics = _seed_registry_providers()
    first, second = names[0], names[1]
    try:
        client = _client()
        for empty in ("", ","):
            body = client.get("/api/metrics", params={"detail_providers": empty}).json()
            assert set(body) == {"providers", "_snapshot_ts"}, empty
            assert set(body["providers"]) == set(names), empty

        spaced = client.get(
            "/api/metrics", params={"detail_providers": f"{first}, {second}"}).json()
        tight = client.get(
            "/api/metrics", params={"detail_providers": f"{first},{second}"}).json()
        spaced_models = {key for key in spaced if key not in ("providers", "_snapshot_ts")}
        tight_models = {key for key in tight if key not in ("providers", "_snapshot_ts")}
        assert spaced_models == tight_models
        assert spaced_models == {
            f"{first}::filter-contract", f"{second}::filter-contract",
        }
        # detail filters per-model data only; summaries keep the provider filter.
        assert set(spaced["providers"]) == set(names)
    finally:
        _restore(saved_models, saved_metrics)


# ── Gzip selection agrees on both compression paths ─────────────────────────


def _asgi_get(path: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
    """Call the app directly so the wire bytes are observed, not decoded."""
    raw_path, _, query = path.partition("?")
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": raw_path,
        "raw_path": raw_path.encode(), "query_string": query.encode(),
        "headers": [(name.lower().encode(), value.encode())
                    for name, value in headers.items()]
        + [(b"host", b"testserver")],
        "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    }
    sent: dict = {"status": None, "headers": {}, "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
            sent["headers"] = {
                key.decode().lower(): value.decode()
                for key, value in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            sent["body"] += message.get("body", b"")

    asyncio.run(app(scope, receive, send))
    return sent["status"], sent["headers"], sent["body"]


@pytest.fixture
def warm_caches():
    """Make both gzip paths deterministic for the negotiated-coding matrix."""
    from backend import routes
    from backend import state as st

    saved = dict(st.metrics_cache)
    saved_config = dict(routes._config_cache)
    st.invalidate_metrics_cache()
    st.metrics_cache["data"] = None
    routes._config_cache.update({"body": None, "expires": 0.0})
    try:
        yield
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._config_cache.update(saved_config)


def test_config_invalidation_shares_the_publication_lock():
    """A reload landing inside the CAS window must not be lost.

    `get_config` compares and publishes under `RESPONSE_CACHE_LOCK`. A bare
    invalidation write could land after the comparison evaluated true and be
    overwritten by the older body for the full 10 s TTL. The one invalidator
    now takes the same lock, which this test observes as a block.
    """
    import threading

    from backend import routes
    from backend import state as st

    saved_cache = dict(routes._config_cache)
    started = threading.Event()
    finished = threading.Event()

    def invalidate():
        started.set()
        routes.invalidate_config_cache()
        finished.set()

    try:
        routes._config_cache.update({"body": ("OLD", "etag"), "expires": 123.0})
        with st.RESPONSE_CACHE_LOCK:
            thread = threading.Thread(target=invalidate)
            thread.start()
            assert started.wait(5), "the invalidator never started"
            assert not finished.wait(0.2), (
                "the config invalidation did not wait for the cache lock")
        thread.join(5)
        assert finished.is_set(), "the invalidator did not finish after the unlock"
        assert routes._config_cache["expires"] == 0
        assert routes._config_cache["body"] == ("OLD", "etag"), (
            "invalidation must not clear the published pair")
    finally:
        routes._config_cache.update(saved_cache)


def test_config_cache_publishes_one_body_etag_pair(monkeypatch):
    """Round-12 L8: raw/etag were separate keys, so a reader could pair them.

    Thread A pauses inside ``compute_etag`` after its raw body is published;
    thread B publishes a different ``app_name``; A resumes and serves. With
    separate keys A's ETag described B's body and the cache was left mixed.
    Every served body must carry its own ETag, and the published pair must
    agree after both threads finish.
    """
    import threading

    from backend import http_utils, routes
    from backend import state as st

    class _Request:
        class _Headers:
            @staticmethod
            def getlist(_name):
                return []

            @staticmethod
            def get(_name, _default=""):
                return _default

        headers = _Headers()

    saved_name = st.c.app_name
    saved_cache = dict(routes._config_cache)
    real_etag = http_utils.compute_etag
    entered = threading.Event()
    release = threading.Event()
    paused = []
    a_thread = []

    def pausing_etag(body):
        if threading.current_thread() is a_thread[0] and not paused:
            paused.append(True)
            entered.set()
            release.wait(5)
        return real_etag(body)

    served = {}

    def run_a():
        routes._config_cache["expires"] = 0.0
        response = routes.get_config(_Request())
        served["A"] = (response.body, response.headers["etag"])

    monkeypatch.setattr(routes, "compute_etag", pausing_etag)
    try:
        st.c.app_name = "BUILD-A"
        routes._config_cache.update({"body": None, "expires": 0.0})
        thread = threading.Thread(target=run_a)
        a_thread.append(thread)
        thread.start()
        assert entered.wait(5), "thread A never reached compute_etag"

        st.c.app_name = "BUILD-B"
        routes._config_cache["expires"] = 0.0
        response_b = routes.get_config(_Request())
        served["B"] = (response_b.body, response_b.headers["etag"])

        release.set()
        thread.join(5)
        assert not thread.is_alive()
        published = routes._config_cache["body"]
    finally:
        release.set()
        st.c.app_name = saved_name
        routes._config_cache.update(saved_cache)

    for name, (body, etag) in served.items():
        assert json.loads(body)["app_name"] in {"BUILD-A", "BUILD-B"}
        assert etag == real_etag(body), f"thread {name} served a foreign ETag"
    raw, etag = published
    assert etag == real_etag(raw), "the published (body, etag) pair mixes generations"


@pytest.mark.parametrize("path", ["/api/config", "/api/metrics"])
@pytest.mark.parametrize("accept", ["gzip", "GZIP", "Gzip"])
def test_gzip_accept_spellings_use_the_same_coding(warm_caches, path, accept):
    """The shared parser accepts any case; both paths must then emit gzip."""
    status, headers, wire = _asgi_get(path, {"Accept-Encoding": accept})
    assert status == 200
    assert headers.get("content-encoding") == "gzip", (accept, headers)
    assert headers.get("vary") == "Accept-Encoding", headers
    decoded = gzip.decompress(wire)
    assert decoded.startswith(b"{"), "the wire body must be valid gzip JSON"
    json.loads(decoded)


@pytest.mark.parametrize("path", ["/api/config", "/api/metrics"])
def test_gzip_q_zero_is_identity_on_both_paths(warm_caches, path):
    status, headers, wire = _asgi_get(path, {"Accept-Encoding": "gzip;q=0"})
    assert status == 200
    assert "content-encoding" not in headers, headers
    assert wire.startswith(b"{"), "an explicit refusal must get identity bytes"
    json.loads(wire)
    assert headers.get("vary") == "Accept-Encoding", headers


# ── Built CSS: 404 when absent, one warning when stale ──────────────────────


def _fake_frontend(tmp_path: Path) -> tuple[Path, Path]:
    frontend = tmp_path / "frontend"
    (frontend / "js").mkdir(parents=True)
    for rel, text in (("index.html", "<html></html>"),
                      ("input.css", "/* input */"),
                      ("tokens.css", "/* tokens */"),
                      ("js/app.js", "// app")):
        (frontend / rel).write_text(text)
    return frontend, tmp_path / "tailwind.min.css"


def _point_stylesheet_at(monkeypatch, frontend: Path, artifact: Path):
    import backend.routes as routes
    import backend.state as st

    monkeypatch.setattr(st, "FRONTEND_DIR", frontend)
    monkeypatch.setattr(st, "BUILT_CSS_PATH", artifact)
    if hasattr(routes, "_css_stale_key"):
        # Reset the one-warning memo without requiring it on an older tree.
        monkeypatch.setattr(routes, "_css_stale_key", None)


def _css_logs(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING and "Built CSS" in record.getMessage()]


def test_missing_built_css_is_a_404(monkeypatch, tmp_path, caplog):
    """A static asset that was never built is a 404, not an unhandled exception."""
    frontend, artifact = _fake_frontend(tmp_path)
    _point_stylesheet_at(monkeypatch, frontend, artifact)
    caplog.set_level(logging.ERROR, logger="modelwatcher")

    # TestClient re-raises server exceptions, so a FileNotFoundError fails here.
    response = _client().get(f"{STATIC_PREFIX}/tailwind.min.css")
    assert response.status_code == 404
    assert response.json() == {"error": "Built CSS not found"}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], caplog.text


def test_fresh_built_css_serves_without_warning(monkeypatch, tmp_path, caplog):
    frontend, artifact = _fake_frontend(tmp_path)
    artifact.write_bytes(b"/* fresh bundle */")
    os.utime(artifact, (3_000_000, 3_000_000))
    for source in frontend.rglob("*"):
        if source.is_file():
            os.utime(source, (2_000_000, 2_000_000))
    _point_stylesheet_at(monkeypatch, frontend, artifact)
    caplog.set_level(logging.WARNING, logger="modelwatcher")

    for _ in range(2):
        response = _client().get(f"{STATIC_PREFIX}/tailwind.min.css")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/css")
        assert response.content == b"/* fresh bundle */"
    assert _css_logs(caplog) == []


def test_stale_built_css_warns_once_until_rebuilt(monkeypatch, tmp_path, caplog):
    """One warning per observed mtime pair, naming the artifact and the rebuild."""
    frontend, artifact = _fake_frontend(tmp_path)
    artifact.write_bytes(b"/* stale bundle */")
    os.utime(artifact, (1_000_000, 1_000_000))
    for source in frontend.rglob("*"):
        if source.is_file():
            os.utime(source, (2_000_000, 2_000_000))
    _point_stylesheet_at(monkeypatch, frontend, artifact)
    caplog.set_level(logging.WARNING, logger="modelwatcher")

    for _ in range(3):
        response = _client().get(f"{STATIC_PREFIX}/tailwind.min.css")
        assert response.status_code == 200
        assert response.content == b"/* stale bundle */"

    warnings = _css_logs(caplog)
    assert len(warnings) == 1, warnings
    assert "tailwind.min.css" in warnings[0]
    assert "npm run build:css" in warnings[0]

    # Rebuilding the artifact changes the key; the warning must not fire again.
    os.utime(artifact, (3_000_000, 3_000_000))
    caplog.clear()
    for _ in range(2):
        assert _client().get(f"{STATIC_PREFIX}/tailwind.min.css").status_code == 200
    assert _css_logs(caplog) == []


def test_built_css_revalidates_with_an_etag(monkeypatch, tmp_path):
    """The ~56 KB bundle must answer a conditional GET like every JS module.

    ``built_css`` returned a bare ``Response``, so it carried no validator:
    with ``Cache-Control: no-cache`` every page load re-downloaded the whole
    stylesheet while ``/frontend/js/app.js`` answered 304.
    """
    frontend, artifact = _fake_frontend(tmp_path)
    artifact.write_bytes(b"/* bundle v1 */")
    os.utime(artifact, (3_000_000, 3_000_000))
    for source in frontend.rglob("*"):
        if source.is_file():
            os.utime(source, (2_000_000, 2_000_000))
    _point_stylesheet_at(monkeypatch, frontend, artifact)

    client = _client()
    first = client.get(f"{STATIC_PREFIX}/tailwind.min.css")
    assert first.status_code == 200
    assert first.content == b"/* bundle v1 */"
    etag = first.headers.get("etag")
    assert etag, "the built stylesheet must carry a validator"

    second = client.get(f"{STATIC_PREFIX}/tailwind.min.css",
                        headers={"If-None-Match": etag})
    assert second.status_code == 304
    assert second.content == b""
    for header in ("content-type", "content-length", "content-encoding"):
        assert header not in second.headers, (header, dict(second.headers))

    artifact.write_bytes(b"/* bundle v2 */")
    third = client.get(f"{STATIC_PREFIX}/tailwind.min.css",
                       headers={"If-None-Match": etag})
    assert third.status_code == 200
    assert third.content == b"/* bundle v2 */"
    assert third.headers["etag"] != etag, "a changed bundle must change its ETag"


# ── Chart buckets serve `ts`, never the internal cell start ─────────────────


# ── Conditional GET: RFC 9110 weak comparison, lists, `*`, repeated lines ───
#
# Both app-owned conditional responses compared the header with ``==``, so
# ``W/"etag"``, ``*``, a comma list, and a repeated field line all returned 200
# while a static FileResponse answered 304. ``etag_matches`` is the one owner.


def _etag_vectors(etag: str):
    """(header value, matches?) from RFC 9110 §13.1.2 and §8.8.3.2."""
    return [
        (etag, True),
        (f"W/{etag}", True),
        (f'"x", {etag}', True),
        (f'"x" , {etag}', True),
        (f'W/"x", W/{etag}', True),
        ("*", True),
        (f'"a,b", {etag}', True),          # a comma inside quotes is etagc
        (f'"dead", {etag}', True),         # two field lines joined by the caller
        (etag.strip('"'), False),          # unquoted: invalid member
        ("not-an-etag", False),
        ("", False),
        (f"w/{etag}", False),              # lowercase w/ is not the weak marker
        (etag[:-1], False),                # unbalanced quote
        ('""', False),
        (f'"{etag}"', False),              # double-quoted quotes: invalid
    ]


@pytest.mark.parametrize(("value", "expected"), _etag_vectors('"abc"'))
def test_etag_matches_vectors(value, expected):
    from backend.http_utils import etag_matches

    assert etag_matches(value, '"abc"') is expected


def _first_etag(client, path):
    response = client.get(path, headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200, (path, response.text)
    return response.headers["etag"]


# `*` and repeated field lines are parsed by our helper only. StaticFiles uses
# its own version-dependent parser, so it is covered by the vectors whose
# behaviour every supported Starlette agrees on.
_NEGOTIATED_PATHS = ["/api/providers", f"{STATIC_PREFIX}/js/app.js"]
_STATIC_ETAG_VECTORS = (0, 1, 2, 3, 4, 6, 8, 9, 11, 13, 14)


@pytest.mark.parametrize("path", _NEGOTIATED_PATHS)
def test_etag_match_vectors_over_http(path, fresh_db):
    if path == "/api/providers":
        # The body is built from the database. Force a rebuild so the case
        # cannot depend on a providers_cache another test warmed earlier (a
        # cold run used to fail with "database is closed" before the first
        # request could read the registry rows).
        from backend import state as st

        st.invalidate_providers_cache()
    client = _client()
    etag = _first_etag(client, path)
    for value, expected in _etag_vectors(etag):
        status = client.get(path, headers={"If-None-Match": value}).status_code
        assert status == (304 if expected else 200), (path, value, status)


@pytest.mark.parametrize("index", _STATIC_ETAG_VECTORS)
def test_static_asset_etag_semantics_are_the_control(index):
    """Starlette's FileResponse is the reference the app-owned helpers match."""
    client = _client()
    path = f"{STATIC_PREFIX}/icon-32.png"
    etag = _first_etag(client, path)
    value, expected = _etag_vectors(etag)[index]
    status = client.get(path, headers={"If-None-Match": value}).status_code
    assert status == (304 if expected else 200), (value, status)


@pytest.mark.parametrize("path", _NEGOTIATED_PATHS)
def test_repeated_if_none_match_field_lines_are_combined(path, fresh_db):
    if path == "/api/providers":
        from backend import state as st

        st.invalidate_providers_cache()
    client = _client()
    etag = _first_etag(client, path)
    response = client.get(path, headers=[
        ("If-None-Match", '"deadbeef"'),
        ("If-None-Match", etag),
    ])
    assert response.status_code == 304, response.text


@pytest.mark.parametrize("path", _NEGOTIATED_PATHS)
def test_200_and_304_agree_on_the_representation_headers(path, fresh_db):
    """RFC 9110 §15.4.5: a 304 carries the ETag/Vary/Cache-Control of the 200."""
    if path == "/api/providers":
        from backend import state as st

        st.invalidate_providers_cache()
    client = _client()
    identity = client.get(path, headers={"Accept-Encoding": "identity"})
    gzipped = client.get(path, headers={"Accept-Encoding": "gzip"})
    conditional = client.get(path, headers={"If-None-Match": identity.headers["etag"]})
    assert conditional.status_code == 304
    for header in ("etag", "vary", "cache-control"):
        assert conditional.headers.get(header) == identity.headers.get(header), (path, header)
    # §15.4.5 also asks a 304 not to generate representation metadata: the
    # media type, length and coding describe the 200's entity, not the cache
    # validator, and the static mount has always omitted them.
    for absent in ("content-type", "content-length", "content-encoding"):
        assert absent not in conditional.headers, (path, absent)
    assert conditional.headers["vary"] == "Accept-Encoding"
    assert conditional.content == b"", "a 304 must carry no body"
    # The identity ETag describes both codings; gzip only changes the body.
    assert gzipped.status_code == 200
    assert gzipped.headers["etag"] == identity.headers["etag"]
    assert gzipped.headers["vary"] == "Accept-Encoding"


def test_js_304_keeps_vary_when_the_200_was_gzipped():
    """Regression: the hand-built JS 304 emitted no Vary while the 200 had one."""
    client = _client()
    path = f"{STATIC_PREFIX}/js/app.js"
    gz = client.get(path, headers={"Accept-Encoding": "gzip"})
    assert gz.status_code == 200
    assert gz.headers.get("content-encoding") == "gzip"
    conditional = client.get(path, headers={"If-None-Match": gz.headers["etag"]})
    assert conditional.status_code == 304
    assert conditional.headers.get("vary") == "Accept-Encoding"
    assert conditional.headers.get("cache-control") == gz.headers.get("cache-control")
    assert conditional.content == b""


# ── Collection mode rejects model-only parameters by presence ───────────────


MODEL_ONLY_CASES = {
    "since": "1",
    "until": "2",
    "before": "1",
    "before_id": "1",
    "buckets": "4",
    "limit": "5",
    "sort": "-time",
    "view": "speed",
    "test_type": "health",
}


@pytest.mark.parametrize(("name", "value"), sorted(MODEL_ONLY_CASES.items()))
def test_model_only_parameter_without_model_is_a_400(name, value):
    """A filter the server silently ignored is indistinguishable from no data."""
    response = _client().get("/api/metrics", params={name: value})
    assert response.status_code == 400, response.text
    assert response.json() == {"error": f"{name} parameter requires model parameter"}


@pytest.mark.parametrize("name", ["view", "test_type", "sort"])
def test_bogus_model_only_value_without_model_is_still_a_mode_error(name):
    """Presence decides, so a bogus enum cannot slip through in collection mode."""
    response = _client().get("/api/metrics", params={name: "bogus"})
    assert response.status_code == 400
    assert response.json() == {"error": f"{name} parameter requires model parameter"}


@pytest.mark.parametrize("shape", [
    {},
    {"providers": "DeepSeek"},
    {"providers": "DeepSeek", "detail_providers": "DeepSeek"},
    {"card_buckets": "1"},
    {"providers": "DeepSeek", "card_buckets": "1"},
    {"detail_providers": ""},
])
def test_frontend_collection_query_shapes_stay_200(fresh_db, shape):
    """`fetchProviderMetrics` sends only providers/detail_providers/card_buckets."""
    response = _client().get("/api/metrics", params=shape)
    assert response.status_code == 200, (shape, response.text)


@pytest.mark.parametrize("response_type", ["history", "modal"])
def test_single_model_shapes_are_unaffected_by_the_mode_rule(fresh_db, response_type):
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    key = "Api::mode-contract"
    model_cache[key] = make_cache_entry(
        recent_history=[{
            "ts_epoch": 1000.0, "test_type": "benchmark", "available": True,
            "success": True, "degraded": False, "tps": 50.0, "ttft_ms": 100.0,
        }],
        first_ts_epoch=1000.0,
        _scores_version=1,
    )
    try:
        response = _client().get(
            f"/api/metrics?model={key}&type={response_type}&test_type=benchmark&view=speed&buckets=4")
    finally:
        model_cache.pop(key, None)
    assert response.status_code == 200, response.text


# ── card_buckets is an enforced enum; detail_providers has a length bound ───


def test_card_buckets_accepts_only_the_documented_value(fresh_db):
    client = _client()
    allowed = client.get("/api/metrics", params={"card_buckets": "1"})
    assert allowed.status_code == 200
    for value in ("0", "2", "true", "01", ""):
        response = client.get("/api/metrics", params={"card_buckets": value})
        assert response.status_code == 400, (value, response.text)
        assert response.json() == {"error": "Invalid card_buckets"}


def test_detail_providers_has_the_shared_length_bound(fresh_db):
    from backend.state import MAX_PROVIDER_FILTER_LEN

    client = _client()
    assert client.get(
        "/api/metrics", params={"detail_providers": "A" * MAX_PROVIDER_FILTER_LEN}
    ).status_code == 200
    response = client.get(
        "/api/metrics", params={"detail_providers": "A" * (MAX_PROVIDER_FILTER_LEN + 1)})
    assert response.status_code == 400
    assert response.json() == {"error": "Invalid detail_providers"}


def test_audit_since_without_model_is_a_400(fresh_db):
    client = _client()
    response = client.get("/api/audit", params={"since": "4102444800"})
    assert response.status_code == 400
    assert response.json() == {"error": "since parameter requires model parameter"}
    assert client.get("/api/audit?model=NoSuch::model&since=1").status_code == 200


# ── An all-archived provider has no live summary, but keeps its models ──────


def test_all_archived_provider_is_omitted_from_the_live_summary(fresh_db):
    """The `providers` sibling is live-only; `/api/providers` is the registry."""
    from backend import state as st
    from backend.metrics import make_cache_entry

    grouped: dict[str, list[str]] = {}
    for entry in st.model_registry:
        grouped.setdefault(entry["provider"], []).append(entry["id"])
    name, keys = next((provider, ids) for provider, ids in sorted(grouped.items())
                      if len(ids) == 1)
    key = keys[0]
    saved_entry = st.model_cache.get(key)
    saved_metrics = dict(st.metrics_cache)
    saved_archived = dict(st._archived_model_keys)
    st.model_cache[key] = make_cache_entry(status="unknown", recent_history=[])
    st._archived_model_keys[key] = "auto"
    st.invalidate_metrics_cache()
    st.invalidate_providers_cache()
    try:
        client = _client()
        body = client.get("/api/metrics", params={"providers": name}).json()
        assert name not in body["providers"], (
            "an all-archived provider must not get a zero-live summary entry")
        assert body[key]["status"] == "unknown"
        assert body[key]["archived"] is True
        assert body[key]["archived_by"] == "auto"

        registry = client.get("/api/providers", params={"providers": name}).json()
        models = {model["id"]: model for model in registry[name]["models"]}
        assert key in models, "/api/providers must still list the archived model"
        assert models[key]["archived"] is True
        assert models[key]["archived_by"] == "auto"
    finally:
        if saved_entry is None:
            st.model_cache.pop(key, None)
        else:
            st.model_cache[key] = saved_entry
        st.metrics_cache.clear()
        st.metrics_cache.update(saved_metrics)
        st._archived_model_keys.clear()
        st._archived_model_keys.update(saved_archived)
        st.invalidate_providers_cache()


# ── Transport caps: 1 MiB inclusive, connection cap exempts /livez ──────────


def test_request_body_cap_is_inclusive():
    from backend.middleware import BODY_TOO_LARGE_413_MESSAGE
    from backend.state import MAX_REQUEST_BODY_BYTES

    assert MAX_REQUEST_BODY_BYTES == 1_048_576, (
        "docs/API.md publishes this exact cap; update both together")
    client = _client()
    accepted = client.post(
        "/api/client-error", content=b"x" * MAX_REQUEST_BODY_BYTES,
        headers={"Content-Type": "application/json"})
    assert accepted.status_code == 422, "a body at the cap must reach the parser"
    rejected = client.post(
        "/api/client-error", content=b"x" * (MAX_REQUEST_BODY_BYTES + 1),
        headers={"Content-Type": "application/json"})
    assert rejected.status_code == 413
    assert rejected.json() == {"error": BODY_TOO_LARGE_413_MESSAGE}
    assert rejected.headers.get("x-content-type-options") == "nosniff"
    assert rejected.headers.get("connection") == "close", (
        "a rejected body may be unread; the connection must not be reused")


def _asgi_scope(headers):
    """The minimal HTTP scope the body limiter reads."""
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/client-error",
        "raw_path": b"/api/client-error",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


def _asgi_exchange(headers, body, *, chunk=65536):
    """Run one request through the real body limiter and a fake inner app.

    Returns ``(status, headers, payload, inner_calls, inner_bytes,
    receive_calls)``. The receive stream is chunked so the limiter sees the
    same ``more_body`` sequence a server produces, and the inner app is never
    reached on a rejection. ``headers`` is the response header map with
    lowercase byte names; ``receive_calls`` counts the middleware's reads.
    """
    from backend.middleware import RequestSizeLimitMiddleware

    seen = {"calls": 0, "bytes": 0, "receives": 0}

    async def inner(scope, receive, send):
        seen["calls"] += 1
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            seen["bytes"] += len(message.get("body", b""))
            if not message.get("more_body", False):
                break
        await JSONResponse({"ok": True})(scope, receive, send)

    pieces = [body[i:i + chunk] for i in range(0, len(body), chunk)]
    if not pieces:
        pieces = [b""]

    async def receive():
        seen["receives"] += 1
        piece = pieces.pop(0)
        return {"type": "http.request", "body": piece,
                "more_body": bool(pieces)}

    messages = []

    async def send(message):
        messages.append(message)

    asyncio.run(RequestSizeLimitMiddleware(inner)(
        _asgi_scope(headers), receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    response_headers = {
        name.lower(): value for name, value in start.get("headers", [])
    }
    payload = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return (start["status"], response_headers, payload, seen["calls"],
            seen["bytes"], seen["receives"])


def _run_rejection(headers, receive, *, timeout=5.0):
    """Run the limiter against a caller-supplied receive; return its answer.

    Returns ``(status, headers, payload, inner_calls, receive_calls)``. The
    receive is counted before it is awaited, so a stalled or failing stream is
    attributed to the drain. The wrapped run has its own outer timeout so a
    regression in the drain deadline fails instead of hanging the suite.
    """
    from backend.middleware import RequestSizeLimitMiddleware

    seen = {"calls": 0, "receives": 0}

    async def inner(scope, receive, send):
        seen["calls"] += 1

    async def counted_receive():
        seen["receives"] += 1
        return await receive()

    messages = []

    async def send(message):
        messages.append(message)

    async def run():
        await RequestSizeLimitMiddleware(inner)(
            _asgi_scope(headers), counted_receive, send)

    asyncio.run(asyncio.wait_for(run(), timeout))
    start = next(m for m in messages if m["type"] == "http.response.start")
    response_headers = {
        name.lower(): value for name, value in start.get("headers", [])
    }
    payload = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return (start["status"], response_headers, payload, seen["calls"],
            seen["receives"])


def test_te_cl_pair_is_rejected_before_the_handler():
    """Both framing headers are ambiguous; never trust the smaller one.

    h11 frames the body chunked but leaves the false ``Content-Length`` in the
    ASGI scope, and the old loop ``break``ed on the first CL. That forwarded a
    2 MiB body whose declared length was 2 (the wire-level test below proves
    the 200). RFC 9112 §6.3 requires the pair to be rejected, and rejecting it
    with 400 also removes the CL.TE request-smuggling primitive that merely
    capping the stream would leave in place. The rejection also drains a
    bounded prefix so the documented JSON body survives the close, but the
    bytes are never forwarded and the bound is fixed.
    """
    from backend import middleware
    from backend.state import MAX_REQUEST_BODY_BYTES

    body = b'{"message":"x","pad":"' + b"p" * (2 * 1024 * 1024) + b'"}'
    over_cap = len(body)
    assert over_cap > MAX_REQUEST_BODY_BYTES
    drain_bound = (
        MAX_REQUEST_BODY_BYTES + middleware._DRAIN_SLACK_BYTES + 65535) // 65536

    status, response_headers, payload, calls, read, receives = _asgi_exchange(
        [(b"content-length", b"2"), (b"transfer-encoding", b"chunked")],
        body)
    assert status == 400, (
        f"ambiguous framing was forwarded to the inner app ({status})")
    assert response_headers.get(b"connection") == b"close"
    assert json.loads(payload) == {
        "error": middleware.AMBIGUOUS_FRAMING_400_MESSAGE}
    assert calls == 0, "the inner app must not see an ambiguous request"
    assert read == 0, "the pair's body must never reach the inner app"
    assert 0 < receives <= drain_bound, (
        "only the bounded close-clean drain may read an ambiguous body")

    # Negative controls: these must keep their existing answers.
    status, response_headers, payload, calls, _, receives = _asgi_exchange(
        [(b"transfer-encoding", b"chunked")], body)
    assert status == 413
    assert response_headers.get(b"connection") == b"close"
    assert json.loads(payload) == {
        "error": middleware.BODY_TOO_LARGE_413_MESSAGE}
    assert calls == 0 and receives > 0, "the stream is counted to cap+1"
    # The counting loop reads until cap+1 (at most cap//chunk + 1 messages in
    # this fixture); only the drain that follows is capped separately.
    assert receives <= (MAX_REQUEST_BODY_BYTES // 65536 + 1) + drain_bound, (
        "the streamed-body drain is bounded")

    status, response_headers, payload, calls, _, receives = _asgi_exchange(
        [(b"content-length", str(over_cap).encode())], body)
    assert status == 413
    assert response_headers.get(b"connection") == b"close"
    assert json.loads(payload) == {
        "error": middleware.BODY_TOO_LARGE_413_MESSAGE}
    assert calls == 0 and read == 0, "a declared over-cap body is not forwarded"
    assert 0 < receives <= drain_bound, (
        "the declared over-cap body is drained only up to the fixed bound")

    at_cap = b"x" * MAX_REQUEST_BODY_BYTES
    status, response_headers, payload, calls, read, receives = _asgi_exchange(
        [(b"content-length", str(len(at_cap)).encode())], at_cap)
    assert status == 200, "a truthful at-cap body is forwarded"
    assert response_headers.get(b"connection") != b"close", (
        "a forwarded response must keep keep-alive")
    assert json.loads(payload) == {"ok": True}
    assert calls == 1 and read == len(at_cap) and receives > 0


@pytest.mark.parametrize("case", [
    "disconnect", "transport-error", "non-request", "stalled",
    "expect-continue",
])
def test_rejected_body_drain_survives_every_failure_mode(case):
    """A failed drain never replaces the rejection with an exception.

    A disconnect, a transport error, an unexpected ASGI message, and a client
    that stops mid-body all leave the same 413 with ``Connection: close``. A
    ``100-continue`` client is never read at all: soliciting its body would
    defeat the refusal and a conforming client has not sent it yet.
    """
    from backend import middleware
    from backend.state import MAX_REQUEST_BODY_BYTES

    headers = [(b"content-length", str(MAX_REQUEST_BODY_BYTES + 1).encode())]

    if case == "disconnect":
        async def receive():
            return {"type": "http.disconnect"}
        expected_receives = 1
    elif case == "transport-error":
        async def receive():
            raise ConnectionResetError("peer gone")
        expected_receives = 1
    elif case == "non-request":
        async def receive():
            return {"type": "http.response.start", "status": 500,
                    "headers": []}
        expected_receives = 1
    elif case == "stalled":
        async def receive():
            await asyncio.Event().wait()
        expected_receives = 1
    else:
        headers.append((b"expect", b"100-continue"))

        async def receive():
            raise AssertionError("receive must not run for 100-continue")
        expected_receives = 0

    started = time.monotonic()
    status, response_headers, payload, calls, receives = _run_rejection(
        headers, receive)
    elapsed = time.monotonic() - started

    assert status == 413, case
    assert response_headers.get(b"connection") == b"close", case
    assert json.loads(payload) == {
        "error": middleware.BODY_TOO_LARGE_413_MESSAGE}, case
    assert calls == 0, case
    assert receives == expected_receives, case
    assert elapsed < 2.0, f"{case}: the drain deadline must bound the wait"


@pytest.mark.parametrize("case", ["declared", "cl-te"])
def test_rejected_body_drain_stops_at_the_fixed_byte_bound(case):
    """An endless body is read only up to cap+slack, never once more.

    The bound is the declared length for a declared over-cap body and the
    request cap plus ``_DRAIN_SLACK_BYTES`` for an unknown length (the
    ambiguous pair); the clamp is what keeps a hostile endless body from
    turning the close-clean drain into an unbounded read.
    """
    from backend import middleware
    from backend.state import MAX_REQUEST_BODY_BYTES

    if case == "declared":
        headers = [(b"content-length",
                    str(MAX_REQUEST_BODY_BYTES + 1).encode())]
        budget = MAX_REQUEST_BODY_BYTES + 1
        status_expected = 413
        error = middleware.BODY_TOO_LARGE_413_MESSAGE
    else:
        headers = [(b"content-length", b"2"),
                   (b"transfer-encoding", b"chunked")]
        budget = MAX_REQUEST_BODY_BYTES + middleware._DRAIN_SLACK_BYTES
        status_expected = 400
        error = middleware.AMBIGUOUS_FRAMING_400_MESSAGE

    async def receive():
        return {"type": "http.request", "body": b"x" * 65536,
                "more_body": True}

    status, response_headers, payload, calls, receives = _run_rejection(
        headers, receive)
    assert status == status_expected, case
    assert response_headers.get(b"connection") == b"close", case
    assert json.loads(payload) == {"error": error}, case
    assert calls == 0, case
    assert receives == (budget + 65535) // 65536, (
        case, receives, "the drain must stop exactly at the byte bound")


@pytest.mark.parametrize("case,headers,body,expected_status,expected_bytes", [
    pytest.param(
        "identical-duplicate-cl",
        [(b"content-length", b"5"), (b"content-length", b"5")],
        b"12345", 200, 5, id="identical-duplicate-cl"),
    pytest.param(
        "identical-cl-list",
        [(b"content-length", b"5, 5")],
        b"12345", 200, 5, id="identical-cl-list"),
    pytest.param(
        "conflicting-duplicate-cl",
        [(b"content-length", b"2"),
         (b"content-length", b"2097152")],
        b"x" * 2_097_152, 400, 0, id="conflicting-duplicate-cl"),
    pytest.param(
        "conflicting-cl-list",
        [(b"content-length", b"5, 6")],
        b"123456", 400, 0, id="conflicting-cl-list"),
    pytest.param(
        "malformed-cl-list",
        [(b"content-length", b"5, nope")],
        b"12345", 400, 0, id="malformed-cl-list"),
    pytest.param(
        "malformed-single-cl",
        [(b"content-length", b"nope")],
        b"12345", 200, 5, id="malformed-single-cl"),
    pytest.param(
        "te-identity", [(b"transfer-encoding", b"identity")],
        b"abcd", 400, 0, id="te-identity"),
    pytest.param(
        "te-gzip", [(b"transfer-encoding", b"gzip")],
        b"abcd", 400, 0, id="te-gzip"),
    pytest.param(
        "te-chunked-gzip", [(b"transfer-encoding", b"chunked, gzip")],
        b"abcd", 400, 0, id="te-chunked-gzip"),
    pytest.param(
        "te-gzip-chunked", [(b"transfer-encoding", b"gzip, chunked")],
        b"abcd", 400, 0, id="te-gzip-chunked"),
    pytest.param(
        "te-double-chunked", [(b"transfer-encoding", b"chunked, chunked")],
        b"abcd", 400, 0, id="te-double-chunked"),
    pytest.param(
        "te-chunked-under-cap", [(b"transfer-encoding", b"chunked")],
        b"abcd", 200, 4, id="te-chunked-under-cap"),
])
def test_framing_edges_are_parsed_at_the_lowest_choke_point(
    case, headers, body, expected_status, expected_bytes
):
    """One framing decision covers duplicate CL and unsupported TE.

    Identical duplicate/lists are one length; disagreeing values and any
    transfer coding other than a single ``chunked`` are refused before the
    body is read and answer ``Connection: close``. The legacy single
    malformed CL still takes the bounded byte-count path.
    """
    from backend import middleware

    status, response_headers, payload, calls, read, receives = _asgi_exchange(
        headers, body)
    assert status == expected_status, (case, status, payload[:80])
    if expected_status == 200:
        assert response_headers.get(b"connection") != b"close", case
        assert json.loads(payload) == {"ok": True}
        assert calls == 1 and read == expected_bytes, case
        assert receives > 0, case
        return
    assert response_headers.get(b"connection") == b"close", case
    assert calls == 0 and read == 0 and receives == 0, case
    if case in ("conflicting-duplicate-cl", "conflicting-cl-list",
                "malformed-cl-list"):
        assert json.loads(payload) == {
            "error": middleware.AMBIGUOUS_FRAMING_400_MESSAGE}
    else:
        assert json.loads(payload) == {
            "error": middleware.UNSUPPORTED_TRANSFER_ENCODING_400_MESSAGE}


def test_multi_value_content_length_over_the_int_digit_limit_is_rejected():
    """A decimal token past the int-conversion limit is malformed framing.

    The token passes ``isdigit()`` but ``int()`` refuses it once it exceeds
    ``sys.get_int_max_str_digits()``. The old multi-value path swallowed that
    ValueError and rebuilt an empty list, hiding the failure; the request must
    still be refused before the body is read.
    """
    from backend import middleware

    limit = sys.get_int_max_str_digits()
    assert limit > 0, "the interpreter must enforce the decimal digit limit"
    overlong = b"9" * (limit + 1)

    status, response_headers, payload, calls, read, receives = _asgi_exchange(
        [(b"content-length", overlong + b", 5")], b"12345")
    assert status == 400
    assert response_headers.get(b"connection") == b"close"
    assert json.loads(payload) == {
        "error": middleware.AMBIGUOUS_FRAMING_400_MESSAGE}
    assert calls == 0 and read == 0 and receives == 0, (
        "an unconvertible multi-value length is refused before reading")

    # The 400 is identical either way, so pin the visibility directly: the
    # conversion failure must be re-raised with its cause, not replaced by an
    # empty list that only happens to hit the length-mismatch check.
    with pytest.raises(
            ValueError, match="conflicting or malformed") as raised:
        middleware._parse_content_length([overlong, b"5"])
    assert isinstance(raised.value.__cause__, ValueError), (
        "the int-conversion failure must stay visible in the cause chain")


_GET_LIVEZ = b"GET /livez HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"


def _raw_request(port, method, path, headers=(), body=b""):
    """One raw HTTP/1.1 request with no Connection header (keep-alive default)."""
    return b"\r\n".join([
        f"{method} {path} HTTP/1.1".encode(),
        f"Host: 127.0.0.1:{port}".encode(),
        *headers,
    ]) + b"\r\n\r\n" + body


def _chunked(payload):
    """Frame ``payload`` as one or more chunked-transfer data chunks."""
    framed = bytearray()
    for i in range(0, len(payload), 65536):
        piece = payload[i:i + 65536]
        framed += f"{len(piece):x}".encode() + b"\r\n" + piece + b"\r\n"
    framed += b"0\r\n\r\n"
    return bytes(framed)


def _parse_response(data):
    """Parse one HTTP/1.1 response; return ``(status, headers, body, rest)``."""
    head, _, remainder = data.partition(b"\r\n\r\n")
    assert head, f"no response headers in {data[:80]!r}"
    lines = head.split(b"\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers[name.strip().lower().decode("latin-1")] = (
            value.strip().decode("latin-1"))
    length = int(headers.get("content-length", "0"))
    assert len(remainder) >= length, (
        f"short response body: {len(remainder)} < {length}")
    return (lines[0].decode("latin-1"), headers, remainder[:length],
            remainder[length:])


def _read_until_close(port, request):
    """Send a request and read until the server closes; return ``(data, closed)``.

    No ``shutdown(SHUT_WR)`` is issued: the client must not supply the EOF that
    makes the server close. ``closed`` is false only when the socket stayed
    open until the read timeout, which is the regression this guards.
    """
    import contextlib
    import threading

    received = bytearray()
    state = {"closed": False}

    def reader(sock):
        try:
            while True:
                data = sock.recv(65536)
                if not data:
                    state["closed"] = True
                    return
                received.extend(data)
        except TimeoutError:
            return
        except (ConnectionResetError, BrokenPipeError):
            state["closed"] = True

    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.settimeout(3.0)
        thread = threading.Thread(target=reader, args=(sock,), daemon=True)
        thread.start()
        with contextlib.suppress(OSError):
            sock.sendall(request)
        thread.join(timeout=10)
        assert not thread.is_alive(), "server never finished the rejection"
    return bytes(received), state["closed"]


def test_te_cl_pair_is_rejected_on_the_wire_under_h11(tmp_path):
    """Pinned uvicorn h11 must answer 400 and close the connection.

    The direct ASGI table proves the middleware decision with a 2 MiB stream;
    this runs the real ``backend.main:app`` over a real listener because h11
    is the one shipped parser that leaves both framing headers in the scope.
    The request carries no ``Connection`` header, so the close must come from
    the app (RFC 9112 §6.1). A pipelined GET after the body must never be
    served; the same test covers the 413 rejections and proves a normal
    under-cap request still keeps keep-alive for a second request.
    """
    import subprocess
    import sys
    import time
    import urllib.request

    pytest.importorskip("uvicorn")
    pytest.importorskip("h11")

    root = Path(__file__).resolve().parents[2]
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "audits.yaml").write_text("{}\n", encoding="utf-8")
    for stem in ("app", "models"):
        shutil.copyfile(root / "config" / f"{stem}.yaml.example",
                        config_dir / f"{stem}.yaml")

    env = dict(os.environ)
    env.update({
        "MW_DATA_DIR": str(tmp_path / "data"),
        "MW_DISABLE_TESTS": "1",
        "MW_APP_YAML": str(config_dir / "app.yaml"),
        "MW_MODELS_YAML": str(config_dir / "models.yaml"),
        "MW_AUDITS_YAML": str(config_dir / "audits.yaml"),
        "PYTHONPATH": str(root) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""),
    })
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    log_path = tmp_path / "uvicorn.log"
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "backend.main:app",
             "--host", "127.0.0.1", "--port", str(port), "--http", "h11",
             "--log-level", "warning"],
            cwd=str(root), env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 40
            while True:
                try:
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/livez", timeout=1) as ready:
                        if ready.status == 200:
                            break
                except OSError:
                    pass
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(
                        "uvicorn did not start:\n"
                        + log_path.read_text(encoding="utf-8"))
                time.sleep(0.1)

            from backend import middleware
            from backend.state import MAX_REQUEST_BODY_BYTES

            def rejected(request, expected_status, label):
                raw, closed = _read_until_close(port, request)
                status, headers, body, rest = _parse_response(raw)
                assert status == expected_status, (label, status, raw[:200])
                assert closed, f"{label}: connection was left open"
                assert not rest, (
                    f"{label}: a pipelined request was served: {rest[:80]!r}")
                assert headers.get("connection") == "close", label
                return headers, body

            # 1. Pair + a pipelined GET after the chunked terminator. The
            # request has no Connection header, so the app's 400 must close.
            pair = _raw_request(
                port, "POST", "/api/client-error",
                [b"Content-Length: 2", b"Transfer-Encoding: chunked",
                 b"Content-Type: application/json"],
                _chunked(b'{"message":"x"}') + _GET_LIVEZ)
            _, body = rejected(pair, "HTTP/1.1 400 Bad Request", "pair")
            assert json.loads(body) == {
                "error": middleware.AMBIGUOUS_FRAMING_400_MESSAGE}

            # 2. Chunked body over the cap, with a pipelined GET after its
            # terminator. 413 must close and leave the GET unserved.
            over_cap = b"x" * (MAX_REQUEST_BODY_BYTES + 1)
            chunked_over = _raw_request(
                port, "POST", "/api/client-error",
                [b"Transfer-Encoding: chunked",
                 b"Content-Type: application/json"],
                _chunked(over_cap) + _GET_LIVEZ)
            _, body = rejected(
                chunked_over, "HTTP/1.1 413 Content Too Large", "chunked-over")
            assert json.loads(body) == {
                "error": middleware.BODY_TOO_LARGE_413_MESSAGE}

            # 3. A truthful over-cap Content-Length is refused from the
            # header. A headers-only request still gets the JSON body: the
            # bounded drain waits for a body that never comes and then answers.
            # The response still closes so any later body bytes cannot be
            # parsed as a new request.
            declared_over = _raw_request(
                port, "POST", "/api/client-error",
                [f"Content-Length: {MAX_REQUEST_BODY_BYTES + 1}".encode(),
                 b"Content-Type: application/json"])
            _, body = rejected(
                declared_over, "HTTP/1.1 413 Content Too Large", "declared-over")
            assert json.loads(body) == {
                "error": middleware.BODY_TOO_LARGE_413_MESSAGE}

            # 4. A truthful under-cap body is forwarded and keeps keep-alive:
            # a second request on the same socket must still be served.
            buffered = bytearray()

            def read_one(sock):
                while b"\r\n\r\n" not in buffered:
                    data = sock.recv(65536)
                    assert data, "connection closed during a healthy request"
                    buffered.extend(data)
                head, _, remainder = bytes(buffered).partition(b"\r\n\r\n")
                buffered.clear()
                buffered.extend(remainder)
                length = 0
                for line in head.split(b"\r\n")[1:]:
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                while len(buffered) < length:
                    data = sock.recv(65536)
                    assert data, "connection closed before a healthy body"
                    buffered.extend(data)
                body = bytes(buffered[:length])
                del buffered[:length]
                status = head.split(b"\r\n", 1)[0].decode("latin-1")
                return status, body

            with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
                sock.settimeout(10)
                sock.sendall(_raw_request(
                    port, "POST", "/api/client-error",
                    [b"Content-Length: 15",
                     b"Content-Type: application/json"],
                    b'{"message":"x"}'))
                status, body = read_one(sock)
                assert status == "HTTP/1.1 200 OK", status
                assert json.loads(body) == {"ok": True}
                # A normal chunked under-cap request is still forwarded and
                # keeps the connection usable.
                sock.sendall(_raw_request(
                    port, "POST", "/api/client-error",
                    [b"Transfer-Encoding: chunked",
                     b"Content-Type: application/json"],
                    _chunked(b'{"message":"x"}')))
                status, body = read_one(sock)
                assert status == "HTTP/1.1 200 OK", status
                assert json.loads(body) == {"ok": True}
                sock.sendall(_raw_request(port, "GET", "/livez"))
                status, body = read_one(sock)
                assert status == "HTTP/1.1 200 OK", status
                assert json.loads(body) == {"status": "alive"}
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


def test_bucketed_charts_do_not_serve_bucket_ts(fresh_db):
    """The builder strips `bucket_ts`; the reference must not promise it.

    ``build_chart_response`` reads the health table for its cross-type overlay,
    so the database must be open (a read after close is refused).
    """
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    history = [{
        "ts_epoch": 1000.0 + i * 100,
        "_ts_epoch": 1000.0 + i * 100,
        "test_type": "benchmark",
        "available": True,
        "success": True,
        "degraded": False,
        "tps": 10.0 + i,
        "ttft_ms": 500.0 + i,
        "raw_p99_itl_ms": 50.0 + i,
        "chunk_token_ratio": 1.2,
        "stall_count": i % 3,
        "effective_itl_tail_ratio": 2.0,
        "consistency_score": 80.0,
        "speed_score": 70.0,
        "token_count": 100,
    } for i in range(12)]
    key = "Api::bucket-contract"
    model_cache[key] = make_cache_entry(
        status="online",
        last_test={"success": True, "tps": 5.0},
        last_benchmark_epoch=history[-1]["ts_epoch"],
        first_ts_epoch=history[0]["ts_epoch"],
        recent_history=history,
    )
    client = _client()
    try:
        for shape in ("card", "modal"):
            response = client.get(
                f"/api/metrics?model={key}&type={shape}&view=speed&buckets=4")
            assert response.status_code == 200, response.text
            buckets = response.json()["buckets"]
            assert buckets, shape
            assert all("bucket_ts" not in bucket for bucket in buckets), shape
    finally:
        model_cache.pop(key, None)

    doc = (Path(__file__).resolve().parents[2] / "docs" / "API.md").read_text()
    assert "bucket_ts" not in doc, "docs/API.md promises a field the server strips"
