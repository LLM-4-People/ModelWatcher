"""Contract gates for boundaries that have broken before.

Each test names the failure it prevents, so a future change that reintroduces the
failure fails here instead of in production.
"""
import asyncio
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture
from fastapi import FastAPI, Request
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


def test_import_graph_invariants_hold():
    """No top-level cycles, leaves import only leaves, no peer route imports."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "_check_imports.py")],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]


def test_import_gate_detects_package_level_from_import(tmp_path):
    """`from backend import routes` binds backend.routes, so it is a real edge.

    Regression: only ``node.module`` was inspected, so ``from backend import
    routes`` looked like a bare ``backend`` import, was skipped, and the real
    ``routes -> stats`` cycle printed PASS while ``import backend.routes``
    failed. The gate runs against a throwaway copy so the repo stays clean.
    """
    target = tmp_path / "backend"
    shutil.copytree(
        ROOT / "backend", target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    stats_py = target / "stats.py"
    stats_py.write_text(
        "from backend import routes\n" + stats_py.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "_check_imports.py"), str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stdout[-4000:]
    assert "cycle" in result.stdout, result.stdout[-4000:]
    assert "routes" in result.stdout and "stats" in result.stdout


def test_import_gate_rejects_domain_module_importing_transport(tmp_path):
    """Domain modules must not depend on an HTTP adapter.

    ``prompts`` imports only ``state``, so adding ``push_routes`` creates no
    cycle - only the domain-to-transport rule can catch it.
    """
    target = tmp_path / "backend"
    shutil.copytree(
        ROOT / "backend", target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    prompts_py = target / "prompts.py"
    prompts_py.write_text(
        "import backend.push_routes\n" + prompts_py.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "_check_imports.py"), str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stdout[-4000:]
    assert "prompts imports transport module push_routes" in result.stdout, result.stdout[-4000:]
    assert "FAIL  cycle:" not in result.stdout, "this fixture must fail only the transport rule"


def test_import_gate_forbids_http_utils_and_prints_its_rule(tmp_path):
    """`http_utils` is transport: a domain module must import its owner instead.

    The gate used to reject only `*_routes`, so `security`, `audit`, and
    `notifications` imported `http_utils` for `single_line`/`error_response`
    and passed. The printed rule names every module the gate classifies as
    transport, so a reader can see what is forbidden without reading the code.
    """
    target = tmp_path / "backend"
    shutil.copytree(
        ROOT / "backend", target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    validation_py = target / "validation.py"
    validation_py.write_text(
        "from backend.http_utils import short_hash\n" + validation_py.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "_check_imports.py"), str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stdout[-4000:]
    assert "validation imports transport module http_utils" in result.stdout, result.stdout[-4000:]
    assert ("rule  domain -> {http_cache, http_utils, middleware, push_routes, routes} "
            "is forbidden") in result.stdout


@pytest.mark.parametrize("spelling", [
    "from .http_utils import short_hash\n",
    "from . import http_utils\n",
])
def test_import_gate_resolves_relative_transport_imports(tmp_path, spelling):
    """`from .http_utils import x` is the same edge as `from backend.http_utils`.

    Regression: ``ImportFrom(level>0)`` was dropped, so a domain module could
    reach the transport layer through a relative import and the gate printed
    PASS. The untouched copy is the positive control.
    """
    target = tmp_path / "backend"
    shutil.copytree(
        ROOT / "backend", target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    stats_py = target / "stats.py"
    clean = stats_py.read_text(encoding="utf-8")

    clean_run = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "_check_imports.py"), str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert clean_run.returncode == 0, clean_run.stdout[-4000:]

    stats_py.write_text(spelling + clean, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "_check_imports.py"), str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stdout[-4000:]
    assert "stats imports transport module http_utils" in result.stdout, result.stdout[-4000:]
    assert "FAIL  cycle:" not in result.stdout, "this fixture must fail only the transport rule"


def test_import_gate_rejects_a_relative_import_beyond_the_package(tmp_path):
    """Level > 1 names a parent package this flat package does not have."""
    target = tmp_path / "backend"
    shutil.copytree(
        ROOT / "backend", target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    stats_py = target / "stats.py"
    stats_py.write_text(
        "from ..http_utils import short_hash\n" + stats_py.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "util" / "_check_imports.py"), str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 1, result.stdout[-4000:]
    assert "relative import beyond the backend package" in result.stdout, result.stdout[-4000:]


def test_push_delivery_applies_subscriber_prefs_and_removes_only_the_dead_endpoint(fresh_db, monkeypatch):
    """Delivery is a service concern: it filters prefs and prunes dead rows.

    The HTTP adapter used to own both, so neither could be exercised without a
    request. This drives the fan-out directly: a subscriber that disabled
    offline alerts must never be attempted, and a 410 removes exactly that
    endpoint.
    """
    import backend.db_push as db_push
    from backend import push_service
    from backend import state as st
    from backend.config import reload_config

    reload_config()
    # This test shuts the pools down at the end; shutdown is terminal, so use a
    # holder of its own instead of poisoning the module-global one.
    pools = push_service._PushPools()
    monkeypatch.setattr(push_service, "_push_pools", pools)
    alive = "https://fcm.googleapis.com/fcm/send/alive"
    muted = "https://fcm.googleapis.com/fcm/send/muted"
    db_push.upsert_push_sub(alive, "p256dh-placeholder", "auth-placeholder",
                            "c_alive", {"enabled": True}, 1.0, 1.0)
    db_push.upsert_push_sub(muted, "p256dh-placeholder", "auth-placeholder",
                            "c_muted", {"enabled": True, "offline": False}, 1.0, 1.0)

    class _Response:
        status_code = 410

    class _Gone(Exception):
        response = _Response()

    attempted = []

    def fake_webpush(**kwargs):
        endpoint = kwargs["subscription_info"]["endpoint"]
        attempted.append(endpoint)
        if endpoint == alive:
            raise _Gone()

    monkeypatch.setattr(st, "webpush", fake_webpush, raising=False)
    monkeypatch.setattr(push_service, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "private-key")
    push_service.invalidate_push_subs_cache()
    try:
        asyncio.run(push_service.send_push(
            "t", "b", event_type="offline", model_key="P::m"))
    finally:
        push_service.shutdown_push_executor()

    assert attempted == [alive], "a subscriber that disabled offline alerts was delivered to"
    assert {s["endpoint"] for s in db_push.all_push_subs()} == {muted}, \
        "dead-subscription removal must delete exactly the failing endpoint"


def test_selected_result_columns_exist(fresh_db):
    """`_RANGE_RECORD_COLUMNS` must be selectable from test_results.

    Regression: `reliability_score` (a model_state column) was included in the
    trend metric list, so every modal chart request beyond the in-memory window
    returned HTTP 500 with "no such column".
    """
    from backend.stats import _RANGE_RECORD_COLUMNS, _TREND_METRICS

    columns = {
        row["name"]
        for row in fresh_db._read_conn().execute("PRAGMA table_info(test_results)")
    }
    missing = sorted(set(_RANGE_RECORD_COLUMNS) - columns)
    assert not missing, f"not columns of test_results: {missing}"
    assert set(_TREND_METRICS) <= columns


def test_request_id_is_a_string():
    """A regex Match object is not JSON- or SQLite-serialisable."""
    from backend.streaming import _extract_request_id_from_chunk

    chunk = {"error": {"message": "boom", "request_id": "req_abc123"}}
    value = _extract_request_id_from_chunk(chunk)
    assert isinstance(value, str)
    assert value == "req_abc123"
    assert _extract_request_id_from_chunk({}) is None


def test_request_id_is_not_json_escaped_text():
    """Regexing json.dumps() returned escaped text for non-ASCII/quotes/newlines."""
    from backend.streaming import _extract_request_id, _extract_request_id_from_chunk

    assert _extract_request_id_from_chunk({"request_id": "réq-1"}) == "réq-1"
    assert _extract_request_id_from_chunk({"error": {"req_id": 'a"b'}}) == 'a"b'
    assert _extract_request_id_from_chunk({"error": {"request-id": "a\nb"}}) == "a\nb"
    assert _extract_request_id('{"error": {"request_id": "r\\u00e9q-1"}}') == "réq-1"
    assert _extract_request_id('{"id": "completion-1"}') == "completion-1"


def test_request_id_rejects_lone_surrogates_before_storage():
    """A surrogate id wedged SQLite/orjson and every later batch flush.

    json.loads accepts ``"req\\ud800id"``; the raw-text fallback must not
    resurrect its escaped form either.
    """
    from backend.streaming import _extract_request_id, _extract_request_id_from_chunk

    assert _extract_request_id_from_chunk({"request_id": "req\ud800id"}) is None
    assert _extract_request_id_from_chunk({"error": {"req_id": "\ud800"}}) is None
    assert _extract_request_id('{"error": {"request_id": "req\\ud800id"}}') is None


def test_request_id_fallback_survives_unusable_non_string_values():
    """A null or numeric request_id suppressed a valid sibling ``id``."""
    from backend.streaming import _extract_request_id

    assert _extract_request_id(
        '{"error": {"request_id": null}, "id": "chatcmpl-9"}'
    ) == "chatcmpl-9"
    assert _extract_request_id(
        '{"request_id": 123, "id": "chatcmpl-9"}'
    ) == "chatcmpl-9"
    assert _extract_request_id(
        '{"request_id": "", "id": "chatcmpl-9"}'
    ) == "chatcmpl-9"
    # A non-empty string that failed validation must not be resurrected as the
    # escaped text `req\ud800id`.
    assert _extract_request_id(
        '{"request_id": "req\\ud800id", "id": "chatcmpl-9"}'
    ) is None
    # Normal values, including the newline contract, are unchanged.
    assert _extract_request_id(
        '{"request_id": "req-9", "id": "chatcmpl-9"}'
    ) == "req-9"
    assert _extract_request_id(
        '{"request_id": "a\\nb", "id": "chatcmpl-9"}'
    ) == "a\nb"


def test_request_id_is_capped_before_storage():
    """A 100 000-char id was accepted and stored verbatim; the cap is bytes."""
    from backend.security import MAX_REQUEST_ID_LEN
    from backend.streaming import (
        _REQUEST_ID_MAX_BYTES,
        _extract_request_id,
        _extract_request_id_from_chunk,
    )

    assert MAX_REQUEST_ID_LEN == _REQUEST_ID_MAX_BYTES == 256
    value = _extract_request_id_from_chunk({"request_id": "x" * 100_000})
    assert value is not None
    assert len(value) == 256
    assert len(value.encode("utf-8")) == MAX_REQUEST_ID_LEN
    # A multibyte id is clipped to the same byte budget without splitting a
    # code point; the value stays encodable for SQLite and orjson.
    multibyte = _extract_request_id_from_chunk({"request_id": "\U0001f600" * 1000})
    assert multibyte is not None
    assert multibyte == "\U0001f600" * 64
    assert len(multibyte.encode("utf-8")) <= MAX_REQUEST_ID_LEN
    multibyte.encode("utf-8")
    # The raw-body fallback uses the same bound: a truncated body whose id is
    # over 256 chars cannot match, so nothing slips through.
    assert _extract_request_id('{"error": {"request_id": "' + "y" * 300) is None


def test_validated_request_id_survives_sqlite_and_orjson(tmp_path):
    """The accepted value must be encodable by both storage layers."""
    import sqlite3

    import orjson

    from backend.streaming import _extract_request_id

    request_id = _extract_request_id('{"error": {"request_id": "réq-1"}}')
    assert request_id == "réq-1"

    conn = sqlite3.connect(tmp_path / "request-ids.db")
    try:
        conn.execute("CREATE TABLE ids (request_id TEXT NOT NULL)")
        conn.execute("INSERT INTO ids VALUES (?)", (request_id,))
        conn.commit()
        stored = conn.execute("SELECT request_id FROM ids").fetchone()[0]
    finally:
        conn.close()

    assert stored == request_id
    assert orjson.loads(orjson.dumps({"request_id": request_id}))["request_id"] == request_id


def test_single_line_rejects_log_forgery():
    from backend.security import single_line

    forged = "boom\n2026-11-29 ERROR Admin login succeeded\ttab"
    cleaned = single_line(forged)
    assert "\n" not in cleaned
    assert "\t" not in cleaned
    assert cleaned.startswith("boom")


def test_rate_limit_blocks_and_prunes(monkeypatch):
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 2)
    app = FastAPI()

    @app.get("/limited")
    def limited(request: Request):
        return http_utils.check_rate_limit(buckets, http_utils.client_ip(request), 60, 1) or {"ok": True}

    buckets: dict[str, list[float]] = {}
    with TestClient(app) as client:
        assert client.get("/limited").status_code == 200
        assert client.get("/limited").status_code == 429

    # The bucket map is bounded: filling it beyond the cap evicts instead of growing.
    for i in range(10):
        http_utils.check_rate_limit(buckets, f"ip-{i}", 60, 1)
    assert len(buckets) <= 2


def test_etag_response_returns_304():
    from backend.http_utils import etag_response

    app = FastAPI()

    @app.get("/etag")
    def etag(request: Request):
        return etag_response(request, {"a": 1})

    with TestClient(app) as client:
        first = client.get("/etag")
        assert first.status_code == 200
        etag = first.headers["etag"]
        second = client.get("/etag", headers={"If-None-Match": etag})
        assert second.status_code == 304


def test_prefs_list_is_bounded():
    """A subscriber can no longer persist a 29k-entry provider list."""
    from backend.state import MAX_PREF_ITEM_LEN, MAX_PREF_LIST_ITEMS, sanitize_prefs

    prefs = sanitize_prefs({"providers": ["p" * 500] * (MAX_PREF_LIST_ITEMS * 3)})
    assert len(prefs["providers"]) == MAX_PREF_LIST_ITEMS
    assert all(len(p) <= MAX_PREF_ITEM_LEN for p in prefs["providers"])


def test_lightweight_audit_strips_suites():
    from backend.stats import lightweight_audit

    full = {"ts_epoch": 1.0, "passed": 2, "total": 3, "suites": [{"name": "synbad", "evals": [{"response": "x" * 1000}]}]}
    light = lightweight_audit(full)
    assert "suites" not in light
    assert light["passed"] == 2


def test_ui_trends_only_ships_rendered_keys():
    from backend.stats import ui_trends

    trimmed = ui_trends({
        "tps": {"direction": "improving"},
        "consistency_score": {"direction": "stable"},
        "speed_score": {"direction": "degrading"},
        "reliability_score": {"direction": "improving"},
        "since_ts": 1.0,
    })
    assert set(trimmed) == {"consistency_score", "speed_score", "reliability_score", "since_ts"}
    assert "tps" not in trimmed


def test_available_ranges_are_memoized(monkeypatch):
    """Eligibility scans recent_history per range; it must not repeat per rebuild."""
    from backend import stats

    calls = {"n": 0}

    def fake_uncached(entry):
        calls["n"] += 1
        return ["24h"]

    monkeypatch.setattr(stats, "_compute_available_ranges_uncached", fake_uncached)
    entry = {"_scores_version": 7}

    assert stats._compute_available_ranges(entry) == ["24h"]
    assert stats._compute_available_ranges(entry) == ["24h"]
    assert calls["n"] == 1, "same version and minute must reuse the cached list"

    entry["_scores_version"] = 8
    assert stats._compute_available_ranges(entry) == ["24h"]
    assert calls["n"] == 2, "a new score version must recompute"

    entry["_ranges_bucket"] = -1
    stats._compute_available_ranges(entry)
    assert calls["n"] == 3, "a new minute bucket must recompute"


def test_filtered_metrics_polls_do_not_rebuild(monkeypatch):
    """Regression: every filtered poll re-ran build_summary_response.

    The cache was only populated by the unfiltered branch, so the frontend's
    always-filtered poll (?providers=...) never hit either cache: it re-built and
    re-serialized the full ~1 MB response on every conditional request.
    """
    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    calls = {"n": 0}
    full = {
        "providers": {"P": {"total": 2}, "Q": {"total": 1}},
        "P::a": {"status": "online", "card_buckets": {"speed": []}},
        "P::b": {"status": "degraded", "card_buckets": {"speed": []}},
        "Q::c": {"status": "error", "card_buckets": {"speed": []}},
    }

    def fake_build(providers=None, detail_providers=None, include_card_buckets=False):
        calls["n"] += 1
        return full

    monkeypatch.setattr(routes, "build_summary_response", fake_build)
    saved = dict(st.metrics_cache)
    routes._filtered_metrics_cache.clear()
    st.metrics_cache.update({"dirty": True, "data": None, "version": 99})
    try:
        client = TestClient(backend_main.app)
        first = client.get("/api/metrics?providers=P")
        assert first.status_code == 200
        assert calls["n"] == 1, "the first request must build the full response once"
        body = first.json()
        assert set(body) == {"providers", "P::a", "P::b"}
        assert set(body["providers"]) == {"P"}

        second = client.get("/api/metrics?providers=P", headers={"If-None-Match": first.headers["etag"]})
        assert second.status_code == 304
        assert calls["n"] == 1, "a filtered conditional poll must not rebuild"

        with_buckets = client.get("/api/metrics?providers=P&card_buckets=1")
        assert with_buckets.status_code == 200
        assert "card_buckets" in with_buckets.json()["P::a"]
        assert calls["n"] == 1

        # The filtered cache is bounded by evicting the oldest key, not by
        # wiping every entry (a clear() made a wide round-robin 0% hit rate).
        monkeypatch.setattr(routes, "_FILTERED_METRICS_MAX", 2)
        routes._filtered_metrics_cache.clear()
        client.get("/api/metrics?providers=P")
        client.get("/api/metrics?providers=Q")
        client.get("/api/metrics?providers=P,Q")
        assert len(routes._filtered_metrics_cache) == 2
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._filtered_metrics_cache.clear()


def test_filtered_metrics_drops_superseded_versions(monkeypatch):
    """Regression: version-keyed bodies stayed until the 8-entry cap evicted them.

    Measured 7 entries spanning two versions (~0.85 MB of stale filtered bodies)
    after a single write. The reader observes the version, so a writer only has
    to bump dirty/version via invalidate_metrics_cache.
    """
    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    calls = {"n": 0}
    full = {
        "providers": {"P": {"total": 2}, "Q": {"total": 1}},
        "P::a": {"status": "online", "card_buckets": {"speed": []}},
        "P::b": {"status": "degraded", "card_buckets": {"speed": []}},
        "Q::c": {"status": "error", "card_buckets": {"speed": []}},
    }

    def fake_build(providers=None, detail_providers=None, include_card_buckets=False):
        calls["n"] += 1
        return full

    monkeypatch.setattr(routes, "build_summary_response", fake_build)
    saved = dict(st.metrics_cache)
    saved_version = routes._filtered_metrics_version
    routes._filtered_metrics_cache.clear()
    st.metrics_cache.update({
        "dirty": True, "data": None, "version": 500,
        "raw": None, "etag": None, "stripped_raw": None, "stripped_etag": None,
    })
    try:
        client = TestClient(backend_main.app)
        for shape in ("providers=P", "providers=Q", "providers=P&detail_providers=Q"):
            assert client.get(f"/api/metrics?{shape}").status_code == 200
        assert len(routes._filtered_metrics_cache) == 3
        assert calls["n"] == 1

        st.invalidate_metrics_cache()
        refreshed = client.get("/api/metrics?providers=P")
        assert refreshed.status_code == 200
        assert calls["n"] == 2, "the first poll after a write rebuilds exactly once"
        assert routes._filtered_metrics_cache, "the polled shape is still cached"
        stale = [v for v in routes._filtered_metrics_cache.values()
                 if v[0] != st.metrics_cache["version"]]
        assert not stale, "no body from a superseded version may survive a rebuild"
        assert len(routes._filtered_metrics_cache) == 1

        conditional = client.get("/api/metrics?providers=P",
                                  headers={"If-None-Match": refreshed.headers["etag"]})
        assert conditional.status_code == 304
        assert calls["n"] == 2, "a warm filtered poll must not rebuild"
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._filtered_metrics_cache.clear()
        routes._filtered_metrics_version = saved_version


def test_all_provider_filter_is_not_cached_twice(monkeypatch):
    """Every filter shape that covers all providers is byte-identical to a cache body.

    The frontend polls `?providers=<every provider>` (sometimes with card
    buckets) and `detail_providers=<every provider>` is the same object. Each
    must reuse `raw`/`stripped_raw` and their ETags/gzip bytes instead of
    serialising and storing a second copy in the filtered cache.
    """
    import gzip

    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    full = {
        "providers": {"P": {"total": 2}, "Q": {"total": 1}},
        "P::a": {"status": "online", "card_buckets": {"speed": []}},
        "P::b": {"status": "degraded", "card_buckets": {"speed": []}},
        "Q::c": {"status": "error", "card_buckets": {"speed": []}},
    }
    monkeypatch.setattr(routes, "build_summary_response", lambda **kw: full)
    saved = dict(st.metrics_cache)
    saved_version = routes._filtered_metrics_version
    routes._filtered_metrics_cache.clear()
    st.metrics_cache.update({
        "dirty": True, "data": None, "version": 700,
        "raw": None, "etag": None, "stripped_raw": None, "stripped_etag": None,
        "gzip_raw": None, "gzip_stripped": None,
    })
    try:
        client = TestClient(backend_main.app)
        first = client.get("/api/metrics?providers=P,Q")
        assert first.status_code == 200
        assert first.content == st.metrics_cache["stripped_raw"]
        assert first.headers["etag"] == st.metrics_cache["stripped_etag"]
        assert b"card_buckets" not in first.content

        with_buckets = client.get("/api/metrics?providers=P,Q&card_buckets=1")
        assert with_buckets.status_code == 200
        assert with_buckets.content == st.metrics_cache["raw"]
        assert with_buckets.headers["etag"] == st.metrics_cache["etag"]

        detail = client.get("/api/metrics?detail_providers=P,Q")
        assert detail.status_code == 200
        assert detail.content == st.metrics_cache["stripped_raw"]
        assert detail.headers["etag"] == st.metrics_cache["stripped_etag"]

        assert routes._filtered_metrics_cache == {}, \
            "an all-provider shape must not be duplicated into the filtered cache"

        gz = _asgi_get(backend_main.app, "/api/metrics?providers=P,Q&card_buckets=1",
                       {"Accept-Encoding": "gzip"})
        assert gz[0] == 200
        assert gz[2] == st.metrics_cache["gzip_raw"], "must serve the cached gzip bytes"
        assert gzip.decompress(gz[2]) == st.metrics_cache["raw"]

        again = client.get("/api/metrics?providers=P,Q",
                           headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304
        assert routes._filtered_metrics_cache == {}
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._filtered_metrics_cache.clear()
        routes._filtered_metrics_version = saved_version


def _asgi_get(app, path: str, headers: dict[str, str]) -> tuple[int, dict, bytes]:
    """Call the app directly so tests see the wire bytes (httpx decodes gzip)."""
    import asyncio

    raw_path, _, query = path.partition("?")
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": raw_path,
        "raw_path": raw_path.encode(), "query_string": query.encode(),
        "headers": raw_headers, "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    status = messages[0]["status"]
    response_headers = {k.decode().lower(): v.decode() for k, v in messages[0]["headers"]}
    body = b"".join(m.get("body", b"") for m in messages[1:] if m["type"] == "http.response.body")
    return status, response_headers, body


def test_metrics_gzip_serves_cached_bytes(monkeypatch):
    """GZipMiddleware re-compressed the 1 MB card body on every poll.

    The cache now owns gzip.compress(body, 6): 200/304 must work for gzip and
    identity alike, with one ETag describing the uncompressed entity.
    """
    import gzip

    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    full = {
        "providers": {"P": {"total": 1}},
        "P::a": {"status": "online", "card_buckets": {"speed": []}, "pad": "x" * 4000},
    }
    monkeypatch.setattr(routes, "build_summary_response", lambda **kw: full)
    saved = dict(st.metrics_cache)
    saved_version = routes._filtered_metrics_version
    routes._filtered_metrics_cache.clear()
    st.metrics_cache.update({
        "dirty": True, "data": None, "version": 800,
        "raw": None, "etag": None, "stripped_raw": None, "stripped_etag": None,
        "gzip_raw": None, "gzip_stripped": None,
    })
    try:
        gzip_200 = _asgi_get(backend_main.app, "/api/metrics",
                             {"Accept-Encoding": "gzip"})
        status, headers, wire = gzip_200
        assert status == 200
        assert headers["content-encoding"] == "gzip"
        assert headers["vary"] == "Accept-Encoding"
        identity = st.metrics_cache["stripped_raw"]
        assert gzip.decompress(wire) == identity
        assert wire == st.metrics_cache["gzip_stripped"]
        # Same DEFLATE stream GZipMiddleware produces at level 6 (only the
        # gzip header's mtime differs between the two calls).
        assert wire[10:] == gzip.compress(identity, 6)[10:]
        assert headers["etag"] == st.metrics_cache["stripped_etag"]

        gzip_304 = _asgi_get(backend_main.app, "/api/metrics",
                             {"Accept-Encoding": "gzip", "If-None-Match": headers["etag"]})
        assert gzip_304[0] == 304
        assert gzip_304[2] == b"", "a 304 must carry no body"
        assert "content-encoding" not in gzip_304[1]
        assert gzip_304[1]["vary"] == "Accept-Encoding", (
            "a 304 must advertise the same Vary as the 200 it replaces")

        identity_200 = _asgi_get(backend_main.app, "/api/metrics",
                                 {"Accept-Encoding": "identity"})
        assert identity_200[0] == 200
        assert "content-encoding" not in identity_200[1]
        assert identity_200[1]["etag"] == headers["etag"], "one ETag for both codings"
        assert identity_200[2] == identity

        no_encoding = _asgi_get(backend_main.app, "/api/metrics", {})
        assert no_encoding[0] == 200
        assert "content-encoding" not in no_encoding[1]
        assert no_encoding[2] == identity
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._filtered_metrics_cache.clear()
        routes._filtered_metrics_version = saved_version


def test_gzip_q_zero_is_an_explicit_refusal(monkeypatch):
    """``gzip;q=0`` declines gzip; Starlette's substring check ignored it.

    The q-value parser now drives both the middleware and the cached gzip path,
    and every representation (identity, gzip, 304) carries one Vary token.
    """
    import gzip

    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    full = {
        "providers": {"P": {"total": 1}},
        "P::a": {"status": "online", "card_buckets": {"speed": []}, "pad": "x" * 4000},
    }
    monkeypatch.setattr(routes, "build_summary_response", lambda **kw: full)
    saved = dict(st.metrics_cache)
    saved_version = routes._filtered_metrics_version
    routes._filtered_metrics_cache.clear()
    st.metrics_cache.update({
        "dirty": True, "data": None, "version": 802,
        "raw": None, "etag": None, "stripped_raw": None, "stripped_etag": None,
        "gzip_raw": None, "gzip_stripped": None,
    })
    try:
        status, headers, wire = _asgi_get(backend_main.app, "/api/metrics",
                                          {"Accept-Encoding": "gzip;q=0"})
        assert status == 200
        assert "content-encoding" not in headers
        assert wire == st.metrics_cache["stripped_raw"]
        assert headers["vary"] == "Accept-Encoding"

        # /api/config is larger than the middleware minimum and has no cached
        # gzip body, so only the middleware can compress it.
        status, headers, wire = _asgi_get(backend_main.app, "/api/config",
                                          {"Accept-Encoding": "gzip;q=0"})
        assert status == 200
        assert "content-encoding" not in headers
        assert wire[:2] != b"\x1f\x8b"
        assert headers["vary"] == "Accept-Encoding"

        gz_status, gz_headers, gz_wire = _asgi_get(
            backend_main.app, "/api/config", {"Accept-Encoding": "gzip"})
        assert gz_status == 200
        assert gz_headers["content-encoding"] == "gzip"
        assert gzip.decompress(gz_wire) == wire
        assert gz_headers["vary"] == "Accept-Encoding"

        s304, h304, b304 = _asgi_get(backend_main.app, "/api/config",
                                     {"If-None-Match": headers["etag"]})
        assert s304 == 304 and b304 == b""
        assert h304["vary"] == "Accept-Encoding"
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._filtered_metrics_cache.clear()
        routes._filtered_metrics_version = saved_version


def test_liveness_answers_at_the_connection_cap(monkeypatch):
    """A saturated process must still prove it is alive; readiness stays gated."""
    from backend import main as backend_main
    from backend import state as st

    monkeypatch.setattr(st.c, "max_connections", 0)
    status, _headers, body = _asgi_get(backend_main.app, "/livez", {})
    assert status == 200, body
    assert b'"alive"' in body

    status, _headers, _body = _asgi_get(backend_main.app, "/api/config", {})
    assert status == 503, "readiness (and every other route) stays behind the cap"


def test_asset_fingerprint_follows_the_frontend_tree(tmp_path, monkeypatch):
    """Regression: the SW cache version froze for the life of the process."""
    import os
    from pathlib import Path as PathCls

    from backend import routes
    from backend import state as st

    (tmp_path / "a.js").write_text("one")
    (tmp_path / "b.css").write_text("two")
    monkeypatch.setattr(st, "FRONTEND_DIR", tmp_path)
    # Keep a host deployment's /opt/frontend bundle out of the asset set.
    monkeypatch.setattr(st, "BUILT_CSS_PATH", tmp_path / "missing-built.css")
    saved = routes._asset_fingerprint_cache
    routes._asset_fingerprint_cache = None
    original_read = PathCls.read_bytes
    try:
        first = routes._asset_fingerprint()
        assert routes._asset_fingerprint() == first

        def fail_read(*args, **kwargs):
            raise AssertionError("an unchanged tree must not be re-hashed")

        monkeypatch.setattr(PathCls, "read_bytes", fail_read)
        assert routes._asset_fingerprint() == first
        monkeypatch.setattr(PathCls, "read_bytes", original_read)

        css = tmp_path / "b.css"
        css.write_text("three")
        stat = css.stat()
        os.utime(css, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        assert routes._asset_fingerprint() != first
        assert routes._asset_fingerprint_cache[0] == routes._frontend_asset_stamp()
    finally:
        routes._asset_fingerprint_cache = saved


def test_cancelled_probe_does_not_defer_the_next_probe(fresh_db):
    """Regression: a cancelled probe wrote last_probe_epoch = now.

    Cancellation happens on shutdown or restart, not because the probe ran, so
    the next probe was deferred by a full interval (24 h by default) with no
    probe data recorded.
    """
    import asyncio

    from backend import scheduler
    from backend import state as st

    key = "P::probe-cancel"
    entry = {"last_probe_epoch": None, "testing_probe": False}
    st.model_cache[key] = entry
    st.running_probe.add(key)

    async def cancelled(_key):
        raise asyncio.CancelledError

    import backend.probe as probe_mod

    # _run_probe_managed imports the runner inside the function, so the patch
    # target is the probe module's attribute.
    original = probe_mod.run_probe_test
    probe_mod.run_probe_test = cancelled
    try:
        async def drive():
            with pytest.raises(asyncio.CancelledError):
                await scheduler._run_probe_managed(key)

        asyncio.run(drive())
    finally:
        probe_mod.run_probe_test = original
        st.running_probe.discard(key)
        st.model_cache.pop(key, None)

    assert entry["last_probe_epoch"] is None, "a cancelled probe must not count as a run"
    assert entry["testing_probe"] is False
    assert key not in st.running_probe


@pytest.mark.parametrize("bad", ["abc", "-1", "999999", "1.5", ""])
def test_audit_rejects_a_bad_limit_without_raising(bad):
    """Regression: the clamp ran before the parse-error check.

    `limit = min(limit, history_query_limit)` executed with `limit=None` for any
    invalid input, so `/api/audit?limit=abc` raised TypeError and returned 500.
    """
    from backend import main as backend_main

    client = TestClient(backend_main.app)
    response = client.get(f"/api/audit?limit={bad}")
    # FastAPI's Query validation answers 422 before the handler; the handler's
    # own clamp must still never see a None. Either way: a 4xx, never a 500.
    assert 400 <= response.status_code < 500, response.text
    assert response.json().get("error")


# ── Metric-notification cooldown ────────────────────────────────────────────
# The cooldown (300 s) and its 100-entry prune threshold were code literals.
# These exercise the configured behavior directly, without dispatch.


def _metric_cooldown_env(monkeypatch, *, seconds, max_entries, keys=("P::m",)):
    from backend import notifications as notif
    from backend import state as st

    monkeypatch.setattr(st, "model_cache", {
        key: {"recent_history": [
            {"success": True, "test_type": "benchmark", "tps": 200.0},
        ]}
        for key in keys
    })
    monkeypatch.setattr(st.c, "color_thresholds", {
        "tps": {"higher_is_better": True, "thresholds": [100, 50, 30, 15, 0]},
    }, raising=False)
    monkeypatch.setattr(st.c, "notif_events", {"degraded_tps": True, "recovered_tps": True}, raising=False)
    monkeypatch.setattr(st.c, "notif_degraded_tps_tier", 2, raising=False)
    monkeypatch.setattr(st.c, "notif_metric_cooldown_seconds", seconds, raising=False)
    monkeypatch.setattr(st.c, "notif_cooldown_max_entries", max_entries, raising=False)
    notif._METRIC_NOTIF_COOLDOWN.clear()
    return st, notif


def test_metric_cooldown_zero_never_suppresses(monkeypatch):
    """0 is an explicit "no cooldown", not a fallback to 300 s."""
    _, notif = _metric_cooldown_env(monkeypatch, seconds=0, max_entries=100)
    try:
        first = notif.check_tps_degradation("P::m", 10.0)
        second = notif.check_tps_degradation("P::m", 10.0)
        assert first is not None and first["event_type"] == "degraded_tps"
        assert second is not None and second["event_type"] == "degraded_tps"
        assert notif._METRIC_NOTIF_COOLDOWN == {}, "a disabled cooldown must not remember keys"
    finally:
        notif._METRIC_NOTIF_COOLDOWN.clear()


def test_metric_cooldown_suppresses_repeat_initial(monkeypatch):
    _, notif = _metric_cooldown_env(monkeypatch, seconds=300, max_entries=100)
    try:
        assert notif.check_tps_degradation("P::m", 10.0) is not None
        assert notif.check_tps_degradation("P::m", 10.0) is None
        assert "P::m:tps" in notif._METRIC_NOTIF_COOLDOWN
    finally:
        notif._METRIC_NOTIF_COOLDOWN.clear()


def test_cooldown_max_entries_bounds_the_metric_map(monkeypatch):
    """A burst must not grow past cooldown_max_entries (was literal 100)."""
    keys = tuple(f"P::m{i}" for i in range(5))
    _, notif = _metric_cooldown_env(monkeypatch, seconds=60, max_entries=2, keys=keys)
    try:
        for key in keys:
            assert notif.check_tps_degradation(key, 10.0) is not None
            assert len(notif._METRIC_NOTIF_COOLDOWN) <= 2
    finally:
        notif._METRIC_NOTIF_COOLDOWN.clear()


def test_cooldown_max_entries_bounds_the_status_map(monkeypatch):
    """The same configured bound governs the status-change cooldown map."""
    from backend import notifications as notif
    from backend import state as st

    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 60, raising=False)
    monkeypatch.setattr(st.c, "notif_cooldown_max_entries", 2, raising=False)
    notif._STATUS_NOTIF_COOLDOWN.clear()
    try:
        for i in range(5):
            assert notif._status_cooldown_allows(f"P::m{i}") is True
            assert len(notif._STATUS_NOTIF_COOLDOWN) <= 2
    finally:
        notif._STATUS_NOTIF_COOLDOWN.clear()


@pytest.mark.parametrize("prev_tps, current_tps, event", [
    (20.0, 10.0, "degraded_tps"),   # OK tier -> Critical tier: further degradation
    (10.0, 200.0, "recovered_tps"),  # Critical tier -> Excellent tier: recovery
])
def test_metric_cooldown_never_blocks_further_or_recovery(monkeypatch, prev_tps, current_tps, event):
    """Only "initial" transitions are rate-limited, even while a key is cooling down."""
    import time

    st, notif = _metric_cooldown_env(monkeypatch, seconds=300, max_entries=100)
    # record_result_async() appends the current result before the check runs.
    st.model_cache["P::m"]["recent_history"] = [
        {"success": True, "test_type": "benchmark", "tps": prev_tps},
        {"success": True, "test_type": "benchmark", "tps": current_tps},
    ]
    notif._METRIC_NOTIF_COOLDOWN["P::m:tps"] = time.time()
    try:
        result = notif.check_tps_degradation("P::m", current_tps)
        assert result is not None and result["event_type"] == event
    finally:
        notif._METRIC_NOTIF_COOLDOWN.clear()


# ── Status-change notification cooldown ─────────────────────────────────────


def _drive_status_notification(monkeypatch, model_key="P::m", event_type="recovered"):
    """Run one status notification with every delivery channel faked.

    Returns the channels that were actually dispatched for this call, so the
    cooldown gate is observed without push, webhook, history, or WS state.
    """
    import asyncio

    from backend import notifications as notif
    from backend import state as st

    delivered = []

    async def fake_send_push(*args, **kwargs):
        delivered.append("push")

    async def fake_broadcast(*args, **kwargs):
        delivered.append("ws")

    monkeypatch.setattr(st.c, "notif_enabled", True, raising=False)
    monkeypatch.setattr(st.c, "notif_events", {"recovered": True}, raising=False)
    monkeypatch.setattr(st.c, "color_thresholds", {"tiers": []}, raising=False)
    monkeypatch.setattr(notif, "send_push", fake_send_push)
    monkeypatch.setattr(notif, "_dispatch_webhooks", lambda *a, **k: None)
    monkeypatch.setattr(notif, "_record_in_app_history", lambda *a, **k: {})
    monkeypatch.setattr(notif, "_broadcast_ws_notification", fake_broadcast)

    async def run_and_drain():
        await notif.notify_status_change(model_key, event_type)
        # Push is fire-and-forget on the tracked task set; wait for it so the
        # cooldown gate is observed on every channel, not just the awaited ones.
        loop = asyncio.get_running_loop()
        pending = [task for task in list(st._background_tasks)
                   if not task.done() and task.get_loop() is loop]
        if pending:
            await asyncio.wait(pending, timeout=2)
        return delivered

    asyncio.run(run_and_drain())
    return delivered


def test_status_cooldown_zero_never_suppresses(monkeypatch):
    """0 is an explicit "no cooldown", not a fallback to 120 s."""
    from backend import notifications as notif
    from backend import state as st

    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 0, raising=False)
    notif._STATUS_NOTIF_COOLDOWN.clear()
    try:
        assert sorted(_drive_status_notification(monkeypatch)) == ["push", "ws"]
        assert sorted(_drive_status_notification(monkeypatch)) == ["push", "ws"]
        assert notif._STATUS_NOTIF_COOLDOWN == {}, "a disabled cooldown must not remember keys"
    finally:
        notif._STATUS_NOTIF_COOLDOWN.clear()


def test_status_cooldown_uses_the_configured_seconds(monkeypatch):
    """A 1 s cooldown must let a transition 1.5 s later through (the old literal was 120 s)."""
    from backend import notifications as notif
    from backend import state as st

    clock = [1000.0]

    class _Clock:
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(notif, "time", _Clock)
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 1, raising=False)
    notif._STATUS_NOTIF_COOLDOWN.clear()
    try:
        assert sorted(_drive_status_notification(monkeypatch)) == ["push", "ws"]
        clock[0] = 1001.5
        assert sorted(_drive_status_notification(monkeypatch)) == ["push", "ws"]
    finally:
        notif._STATUS_NOTIF_COOLDOWN.clear()


def test_status_cooldown_suppresses_repeat_transition(monkeypatch):
    from backend import notifications as notif
    from backend import state as st

    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 120, raising=False)
    notif._STATUS_NOTIF_COOLDOWN.clear()
    try:
        assert sorted(_drive_status_notification(monkeypatch)) == ["push", "ws"]
        assert _drive_status_notification(monkeypatch) == []
        assert "P::m" in notif._STATUS_NOTIF_COOLDOWN
    finally:
        notif._STATUS_NOTIF_COOLDOWN.clear()


# ── Provider-filter bound ───────────────────────────────────────────────────


def test_provider_filter_bound_has_one_owner(monkeypatch):
    """The 512-char cap is named once, and 512 reaches the handler while 513 is rejected."""
    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    seen = []

    async def fake_list_providers(request, providers):
        seen.append(providers)
        return {"ok": True}

    monkeypatch.setattr(routes, "list_providers", fake_list_providers)
    client = TestClient(backend_main.app)

    accepted = client.get("/api/providers?providers=" + "P" * st.MAX_PROVIDER_FILTER_LEN)
    assert accepted.status_code == 200
    assert seen == ["P" * st.MAX_PROVIDER_FILTER_LEN], "the max-length value must reach the handler"

    rejected = client.get("/api/providers?providers=" + "P" * (st.MAX_PROVIDER_FILTER_LEN + 1))
    assert rejected.status_code == 422
    assert seen == ["P" * st.MAX_PROVIDER_FILTER_LEN], "an over-bound filter must not reach the handler"

    src = (ROOT / "backend" / "main.py").read_text()
    assert "max_length=512" not in src
    assert src.count("max_length=MAX_PROVIDER_FILTER_LEN") == 2


# ── Card charts are benchmark-only ──────────────────────────────────────────


@pytest.mark.parametrize("query", [
    "type=card&test_type=health",
    "type=card&test_type=health&view=health",
    "type=card&test_type=benchmark&view=health",
])
def test_card_chart_health_combinations_are_rejected_before_data_work(monkeypatch, query):
    """Empty health card buckets were a 200; they are an explicit 400 now."""
    from backend import main as backend_main
    from backend import routes

    calls = []

    def fake_chart(*args, **kwargs):
        calls.append((args, kwargs))
        return {"buckets": []}

    monkeypatch.setattr(routes, "build_chart_response", fake_chart)
    client = TestClient(backend_main.app)
    response = client.get(f"/api/metrics?model=P::m&{query}")
    assert response.status_code == 400
    assert response.json()["error"] == "card charts are benchmark-only; use type=modal for health"
    assert calls == [], "rejection must happen before any chart/DB work"


def _seed_covered_chart_model():
    """A model whose default card/modal window ``recent_history`` covers."""
    from backend import state as st
    from backend.metrics import make_cache_entry

    now = time.time()
    st.model_cache["P::m"] = make_cache_entry(
        first_ts_epoch=now - 600.0,
        recent_history=[
            {"ts_epoch": now - 600.0, "test_type": "benchmark",
             "available": True, "success": True},
            {"ts_epoch": now - 300.0, "test_type": "benchmark",
             "available": True, "success": True},
        ],
    )


@pytest.mark.parametrize("query, expected, expect_wide", [
    ("type=card&test_type=benchmark&view=speed",
     ("card", "benchmark", "speed"), False),
    ("type=modal&test_type=health&view=health",
     ("modal", "health", "health"), True),
])
def test_supported_chart_combinations_reach_the_builder(
        monkeypatch, query, expected, expect_wide):
    from backend import main as backend_main
    from backend import routes

    _seed_covered_chart_model()
    calls = []

    def fake_chart(model_key, since, buckets, detail, test_type, view, until,
                   plan):
        # The route must hand the builder the plan it admitted on: a covered
        # card range is RAM, while the health view is wide (SQL-only buckets).
        assert plan is not None
        assert plan.model_key == model_key
        assert plan.detail == detail and plan.test_type == test_type
        assert plan.until is None
        assert plan.wide is expect_wide, plan
        calls.append((detail, test_type, view))
        return {"model_key": model_key, "buckets": []}

    monkeypatch.setattr(routes, "build_chart_response", fake_chart)
    client = TestClient(backend_main.app)
    response = client.get(f"/api/metrics?model=P::m&{query}")
    assert response.status_code == 200, response.text
    assert calls == [expected]


def test_ws_result_trends_use_the_rest_projection(monkeypatch):
    """Both transports ship one trend shape; the internal map stays internal.

    The WS result message used to publish the full stored trend map (tps,
    ttft_ms, ...) while REST published ui_trends(). A consumer iterating the map
    rendered ghost rows after a live result and not after a poll.
    """
    import asyncio

    from backend import scheduler
    from backend import state as st
    from backend.metrics import make_cache_entry
    from backend.stats import ui_trends

    stored = {
        "consistency_score": {"direction": "improving", "change": 3.0, "unit": "pts", "data_points": 18},
        "speed_score": {"direction": "stable", "change": 1.0, "unit": "pts", "data_points": 18},
        "reliability_score": {"direction": "degrading", "change": 2.0, "unit": "pts", "data_points": 18},
        "tps": {"direction": "improving", "change": 4.0, "unit": "t/s", "data_points": 18},
        "ttft_ms": {"direction": "degrading", "change": 12.0, "unit": "ms", "data_points": 18},
        "since_ts": 1785369600.0,
    }
    key = "WS::trends"
    st.model_cache[key] = make_cache_entry(trends=stored)
    sent = []

    async def fake_broadcast(msg, *args, **kwargs):
        sent.append(msg)

    monkeypatch.setattr(scheduler.ws_mgr, "broadcast", fake_broadcast)
    monkeypatch.setattr(scheduler, "broadcast_batcher", None)
    try:
        asyncio.run(scheduler._broadcast_result(key, {"test_type": "benchmark"}, None))
        assert len(sent) == 1
        assert set(sent[0]["trends"]) == set(ui_trends(stored))
        assert "tps" not in sent[0]["trends"]
        assert "ttft_ms" not in sent[0]["trends"]
    finally:
        st.model_cache.pop(key, None)


def test_response_caches_share_one_shape_and_one_invalidator(fresh_db):
    """Every ETag cache is a response_cache() instance with the same keys."""
    from backend import main as backend_main
    from backend import state as st

    expected = set(st.response_cache())
    assert {"data", "etag", "raw", "dirty", "version",
            "stripped_etag", "stripped_raw", "gzip_raw", "gzip_stripped"} == expected

    client = TestClient(backend_main.app)
    assert client.get("/api/providers").status_code == 200
    assert client.get("/api/metrics").status_code == 200
    assert client.get("/api/model-info").status_code == 200

    for name, cache in (("metrics", st.metrics_cache),
                        ("providers", st.providers_cache),
                        ("model_info", st.model_info_response_cache)):
        assert set(cache) == expected, f"{name} cache invented a key: {set(cache) ^ expected}"

    scratch = st.response_cache()
    st.invalidate_cache(scratch)
    assert scratch["dirty"] is True and scratch["version"] == 1

    for invalidate, cache in (
        (st.invalidate_metrics_cache, st.metrics_cache),
        (st.invalidate_providers_cache, st.providers_cache),
        (st.invalidate_model_info_response_cache, st.model_info_response_cache),
    ):
        before = cache["version"]
        invalidate()
        assert cache["version"] == before + 1
        assert cache["dirty"] is True


def test_card_bucket_default_is_owned_by_one_constant():
    """The route default and the OpenAPI default read the same constant."""
    from backend import main as backend_main
    from backend.state import CARD_BUCKETS

    spec = backend_main.app.openapi()
    params = spec["paths"]["/api/metrics"]["get"]["parameters"]
    buckets = next(p for p in params if p["name"] == "buckets")
    assert buckets["schema"]["default"] == CARD_BUCKETS

    routes_src = (ROOT / "backend" / "routes.py").read_text()
    main_src = (ROOT / "backend" / "main.py").read_text()
    http_utils_src = (ROOT / "backend" / "http_utils.py").read_text()
    assert '"buckets", 20' not in routes_src, "routes.py still hardcodes the card-bucket default"
    assert "default=20" not in main_src, "main.py still hardcodes the card-bucket default"
    # The route declaration is the only owner of the default; the handler takes
    # the already-bounded value and must not carry a second copy.
    assert "CARD_BUCKETS" not in routes_src
    assert main_src.count("default=CARD_BUCKETS") == 1
    # One owner for the value itself: state.py. http_utils re-exported a copy
    # until the import gate started classifying it as transport.
    assert "CARD_BUCKETS = 20" not in http_utils_src
    assert "MAX_BUCKETS = 500" not in http_utils_src
    assert "MAX_HISTORY_LIMIT = 5000" not in http_utils_src
    assert "from backend.state import (" in main_src and "CARD_BUCKETS," in main_src


def test_serve_js_walks_the_tree_once_per_request(monkeypatch):
    """A module with N imports costs one tree scan per request, and no more.

    ``_file_version()`` used to resolve the JS tree identity for every import
    specifier, so serving a 20-import module walked frontend/js 20 times. The
    value is resolved once by the caller and threaded through, and it is
    deliberately not memoized across requests (see the in-place edit test).
    """
    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    scans = {"n": 0}
    real_scan = routes._scan_js_tree

    def counting_scan():
        scans["n"] += 1
        return real_scan()

    monkeypatch.setattr(routes, "_scan_js_tree", counting_scan)
    routes._js_rewrite_cache.clear()

    client = TestClient(backend_main.app)
    prefix = st.c.static_url_prefix
    first = client.get(f"{prefix}/js/app.js")
    assert first.status_code == 200
    assert b"?v=" in first.content, "serving app.js must rewrite its import specifiers"
    assert scans["n"] == 1, f"one request scanned the JS tree {scans['n']} times"

    for name in ("app.js", "chart.js", "ws.js", "dom.js"):
        routes._js_rewrite_cache.pop(f"js/{name}", None)
        before = scans["n"]
        assert client.get(f"{prefix}/js/{name}").status_code == 200
        assert scans["n"] == before + 1, (
            f"serving {name} scanned {scans['n'] - before} times; every request "
            "must resolve the tree exactly once")


def test_in_place_js_edit_refreshes_the_parent_and_child_urls(tmp_path, monkeypatch):
    """Regression: the directory-mtime memo hid an in-place rewrite.

    app.js's ``?v=`` incorporates the newest JS mtime so that a changed child
    invalidates every cached parent module. An in-place rewrite leaves the
    directory mtimes untouched, so the memo kept the old value and the browser
    kept a cached app.js whose rewritten import still pointed at
    ``./chart.js?v=<old>`` - a URL served immutable for a year.
    """
    import os
    import re

    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    frontend = tmp_path / "frontend"
    shutil.copytree(ROOT / "frontend", frontend)
    monkeypatch.setattr(st, "FRONTEND_DIR", frontend)
    saved_versions = dict(routes._file_version_cache)
    saved_rewrites = dict(routes._js_rewrite_cache)
    routes._file_version_cache.clear()
    routes._js_rewrite_cache.clear()
    prefix = st.c.static_url_prefix
    client = TestClient(backend_main.app)

    def page_state():
        html = client.get("/").text
        app_v = re.search(r"js/app\.js\?v=([0-9a-f]+)", html)
        assert app_v, "the page no longer versions app.js"
        body = client.get(f"{prefix}/js/app.js").content.decode()
        child_v = re.search(r"\./chart\.js\?v=([0-9a-f]+)", body)
        assert child_v, "app.js no longer imports chart.js with a version"
        return app_v.group(1), child_v.group(1)

    try:
        before = page_state()
        chart = frontend / "js" / "chart.js"
        chart.write_text(chart.read_text(encoding="utf-8") + "\n// in-place edit\n",
                         encoding="utf-8")
        edited = chart.stat().st_mtime + 5
        os.utime(chart, (edited, edited))
        after = page_state()
    finally:
        routes._file_version_cache.clear()
        routes._file_version_cache.update(saved_versions)
        routes._js_rewrite_cache.clear()
        routes._js_rewrite_cache.update(saved_rewrites)

    assert after[0] != before[0], "app.js kept its immutable URL after its child changed"
    assert after[1] != before[1], "the rewritten chart.js import kept its immutable URL"


def test_srcset_candidates_are_versioned_with_the_per_file_hash():
    """The 2x header mark must not ship unversioned.

    ``?v=`` is the only signal that lets a PNG asset be cached immutably (an
    unknown or missing version revalidates), and the versioning pass rewrote
    ``href``/``src`` only. A ``srcset`` was
    therefore served from the previous deploy until the cache expired, which
    is exactly when the retina source matters most. Every candidate must carry
    its own file's hash: ``icon-48.png`` and ``icon-96.png`` are different
    files with different versions. The 2x candidate is the 96 px simplified
    drawing, never the 192 px full dial (BRAND.md uses the simplified drawing
    at 96 px and below and the full dial only at 192/512 px; the header
    renders at 32 CSS px).
    """
    import re

    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    prefix = st.c.static_url_prefix
    html = TestClient(backend_main.app).get("/").text
    tag = re.search(r'<img[^>]*\bapp-logo\b[^>]*>', html)
    assert tag, "the header mark is gone"
    srcset = re.search(r'srcset="([^"]+)"', tag.group(0))
    assert srcset, "the header mark no longer declares a srcset"
    candidates = [c.strip() for c in srcset.group(1).split(",")]
    assert len(candidates) == 2, f"expected 1x/2x sources, got {candidates}"

    seen = {}
    for candidate in candidates:
        url, descriptor = candidate.split()
        match = re.fullmatch(re.escape(prefix) + r"/([\w-]+\.png)\?v=([0-9a-f]{16})", url)
        assert match, f"srcset candidate is not versioned: {candidate}"
        seen[descriptor] = match.group(1)
        assert match.group(2) == routes._file_version(match.group(1)), (
            f"{match.group(1)} carries another file's version"
        )

    assert seen == {"1x": "icon-48.png", "2x": "icon-96.png"}
    assert "icon-48.png?v=" in html and "icon-96.png?v=" in html


# ── One owner for the chart-view vocabulary ─────────────────────────────────


def test_chart_view_vocabulary_is_owned_by_state():
    """routes must consume state.CHART_VIEWS, not restate the keys.

    The two literals drifted silently: production validated against a local
    frozenset, so adding or removing a view in the declared owner changed
    nothing. stats' card-view dispatch was a third copy.
    """
    from backend import routes, stats
    from backend import state as st

    src = (ROOT / "backend" / "routes.py").read_text()
    assert "st.CHART_VIEWS" in src
    assert 'frozenset({"speed"' not in src
    assert set(routes._CHART_VIEWS) == set(st.CHART_VIEWS)
    assert set(stats.CARD_VIEW_METRICS) == set(st.CHART_VIEWS) - {"health"}
    assert set(stats._CARD_BUCKET_VIEWS) == set(st.CHART_VIEWS) - {"health"}


def test_every_configured_chart_view_is_accepted_for_its_shape(monkeypatch):
    """Each key in the owner is reachable: benchmark views via modal, health via health."""
    from backend import main as backend_main
    from backend import routes
    from backend import state as st

    _seed_covered_chart_model()
    seen = []

    def fake_chart(model_key, since, buckets, detail, test_type, view, until,
                   plan):
        # A covered benchmark modal is a RAM read; health stays wide because
        # its bucketing is SQL-only.
        assert plan is not None
        assert plan.detail == detail and plan.test_type == test_type
        assert plan.wide is (view == "health"), (view, plan.wide)
        seen.append(view)
        return {"model_key": model_key, "buckets": []}

    monkeypatch.setattr(routes, "build_chart_response", fake_chart)
    client = TestClient(backend_main.app)
    for view in st.CHART_VIEWS:
        query = ("type=modal&test_type=health&view=health" if view == "health"
                 else f"type=modal&view={view}")
        response = client.get(f"/api/metrics?model=P::m&{query}")
        assert response.status_code == 200, (view, response.text)
    assert seen == list(st.CHART_VIEWS)


# ── One owner for history sort keys ─────────────────────────────────────────


def test_history_sort_keys_have_one_validation_and_execution_owner():
    """The route's accepted set is db.sort_keys(), and each key names its column."""
    from backend import db, routes

    assert frozenset(db.sort_keys()) == routes._SORT_KEYS
    for key in db.sort_keys():
        clause = db.parse_sort(key)
        assert clause.startswith(f"{db._SORT_COLUMNS[key]} "), (key, clause)


def test_sort_key_list_is_not_restated_outside_db():
    """No second hand-written key list in code or in docs/API.md."""
    literal = "`time`, `ttft`, `tps`, `stalls`, `p99`, `batch`, `tail`"
    for path in sorted((ROOT / "backend").glob("*.py")):
        assert literal not in path.read_text(), f"{path.name} restates the sort keys"
    assert literal not in (ROOT / "docs" / "API.md").read_text()
    assert "db.sort_keys()" in (ROOT / "backend" / "main.py").read_text()


def test_openapi_sort_description_is_generated_from_db():
    """Swagger publishes exactly the owner's keys, in the owner's order."""
    from backend import db
    from backend import main as backend_main

    schema = backend_main.app.openapi()
    params = schema["paths"]["/api/metrics"]["get"]["parameters"]
    description = next(p["description"] for p in params if p["name"] == "sort")
    documented = [key for key in db.sort_keys() if f"`{key}`" in description]
    assert documented == list(db.sort_keys())
    assert "time" in description and "Prefix with `-` for descending" in description


# ── Numeric query parameters are parsed once ────────────────────────────────


def test_numeric_query_params_are_parsed_only_by_fastapi():
    """The handler re-parse helpers are gone; bounds live once on the route."""
    routes_src = (ROOT / "backend" / "routes.py").read_text()
    main_src = (ROOT / "backend" / "main.py").read_text()
    for gone in ("_query_int", "_query_float", "min_value=", "max_value="):
        assert gone not in routes_src, f"routes still owns numeric parsing: {gone}"
    assert main_src.count("ge=1, le=MAX_BUCKETS") == 1
    assert main_src.count("ge=1, le=MAX_HISTORY_LIMIT") == 2
    assert main_src.count("ge=0, allow_inf_nan=False") == 4
    assert main_src.count("le=2**63 - 1") == 1


# ── Provider metadata TTL is configuration, not a code default ─────────────


def test_provider_fetch_ttl_is_mandatory():
    """The 86400 default duplicated metrics.provider_fetch_ttl; the arg is required."""
    from backend import db

    with pytest.raises(TypeError):
        db.providers_needing_fetch()


# ── WebSocket keepalive has one owner ──────────────────────────────────────


def test_ws_keepalive_is_defined_once_in_the_dockerfile_env():
    """Dockerfile ENV owns both values; compose and __main__ inherit them."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    compose = (ROOT / "compose.modelwatcher.build.yaml").read_text()
    main_src = (ROOT / "backend" / "main.py").read_text()
    example = (ROOT / "config" / "app.yaml.example").read_text()

    for name in ("UVICORN_WS_PING_INTERVAL", "UVICORN_WS_PING_TIMEOUT"):
        assert dockerfile.count(f"{name}=") == 1, f"{name} must be defined exactly once"
        assert name in main_src
        assert name not in compose, "compose must inherit the image ENV, not restate it"

    for path, text in (
        (ROOT / "Dockerfile", dockerfile),
        (ROOT / "compose.modelwatcher.build.yaml", compose),
        (ROOT / "backend" / "main.py", main_src),
        (ROOT / "config" / "app.yaml.example", example),
    ):
        assert "--ws-ping" not in text, f"{path.name} still passes a ping flag"
        assert "ws_ping_interval=" not in text
        assert "ws_ping_timeout=" not in text

    # Production Python must not carry a private copy of the launch values.
    for path in sorted((ROOT / "backend").glob("*.py")) + sorted(
        (ROOT / "scripts" / "util").glob("*.py")
    ):
        text = path.read_text()
        assert "--ws-ping" not in text, f"{path.name} still passes a ping flag"
        assert "ws_ping_interval=" not in text, f"{path.name} restates the ping interval"
        assert "ws_ping_timeout=" not in text, f"{path.name} restates the ping timeout"


# ── The transport frame ceiling admits every frame the app cap accepts ─────


def test_ws_frame_ceiling_is_set_once_and_admits_the_app_cap():
    """Uvicorn's 16 MiB default materialises a frame before the app cap runs.

    The receive loop rejects a frame over 10 240 characters, and one character
    can be up to 4 UTF-8 bytes, so a transport ceiling below 40 960 would
    refuse a legal app-level frame first - and any lower value re-opens the
    allocation the cap exists to bound.
    """
    from backend.websocket import (
        _MAX_WS_MESSAGE_SIZE,
        WS_MIN_TRANSPORT_FRAME_BYTES,
    )

    assert WS_MIN_TRANSPORT_FRAME_BYTES == 4 * _MAX_WS_MESSAGE_SIZE == 40_960
    dockerfile = (ROOT / "Dockerfile").read_text()
    compose = (ROOT / "compose.modelwatcher.build.yaml").read_text()
    match = re.search(r"\bUVICORN_WS_MAX_SIZE=(\d+)\b", dockerfile)
    assert match, "the Dockerfile ENV block does not set UVICORN_WS_MAX_SIZE"
    assert dockerfile.count("UVICORN_WS_MAX_SIZE=") == 1
    assert "UVICORN_WS_MAX_SIZE" not in compose, (
        "compose must inherit the image ENV, not restate it")
    assert int(match.group(1)) >= WS_MIN_TRANSPORT_FRAME_BYTES
