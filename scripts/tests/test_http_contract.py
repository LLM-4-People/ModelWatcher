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
from pathlib import Path

import pytest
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
    assert rejected.json() == {"error": "Request body too large"}
    assert rejected.headers.get("x-content-type-options") == "nosniff"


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
