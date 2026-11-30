"""Contract gates for boundaries that have broken before.

Each test names the failure it prevents, so a future change that reintroduces the
failure fails here instead of in production.
"""
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


def test_import_graph_invariants_hold():
    """No top-level cycles, no leaf imports, no peer route imports."""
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
    """A 100 000-char id was accepted and stored verbatim."""
    from backend.streaming import _REQUEST_ID_MAX_LEN, _extract_request_id, _extract_request_id_from_chunk

    value = _extract_request_id_from_chunk({"request_id": "x" * 100_000})
    assert value is not None
    assert len(value) == _REQUEST_ID_MAX_LEN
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
    from backend.http_utils import single_line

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
    """The frontend's normal poll is byte-identical to the stripped full body.

    It must reuse st.metrics_cache["stripped_raw"]/["stripped_etag"] instead of
    serialising and storing a second ~850 KB copy in the filtered cache.
    """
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
    })
    try:
        client = TestClient(backend_main.app)
        first = client.get("/api/metrics?providers=P,Q")
        assert first.status_code == 200
        assert first.content == st.metrics_cache["stripped_raw"]
        assert first.headers["etag"] == st.metrics_cache["stripped_etag"]
        assert b"card_buckets" not in first.content
        assert routes._filtered_metrics_cache == {}, \
            "the all-provider poll must not be duplicated into the filtered cache"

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

    raw_headers = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": b"",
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


def test_asset_fingerprint_follows_the_frontend_tree(tmp_path, monkeypatch):
    """Regression: the SW cache version froze for the life of the process."""
    import os
    from pathlib import Path as PathCls

    from backend import routes
    from backend import state as st

    (tmp_path / "a.js").write_text("one")
    (tmp_path / "b.css").write_text("two")
    monkeypatch.setattr(st, "FRONTEND_DIR", tmp_path)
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
        newer = routes._frontend_tree_mtime() + 5
        os.utime(css, (newer, newer))
        assert routes._asset_fingerprint() != first
        assert routes._asset_fingerprint_cache[0] == routes._frontend_tree_mtime()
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
