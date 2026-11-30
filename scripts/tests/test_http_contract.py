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
        model_selected = {key.split("::")[0] for key in metrics_body if key != "providers"}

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
            assert set(body) == {"providers"}, empty
            assert set(body["providers"]) == set(names), empty

        spaced = client.get(
            "/api/metrics", params={"detail_providers": f"{first}, {second}"}).json()
        tight = client.get(
            "/api/metrics", params={"detail_providers": f"{first},{second}"}).json()
        spaced_models = {key for key in spaced if key != "providers"}
        tight_models = {key for key in tight if key != "providers"}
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
    routes._config_cache.update({"raw": None, "etag": None, "expires": 0.0})
    try:
        yield
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._config_cache.update(saved_config)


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


# ── Chart buckets serve `ts`, never the internal cell start ─────────────────


def test_bucketed_charts_do_not_serve_bucket_ts():
    """The builder strips `bucket_ts`; the reference must not promise it."""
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
