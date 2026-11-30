"""A3-3: the /api/metrics full-body gzip coding is filled lazily.

The default poll serves the *stripped* projection, so a rebuild used to spend
~12 ms at 200 models compressing a full card body that the poll never sends
(only ``card_buckets=1`` asks for it). The cache now keeps the full identity
body and the stripped pair eager, and fills the full body's coding on first
demand.

These cases pin the cache state after a rebuild, the one-eager-compression
budget, the lazy fill and its reuse, invalidation, and the negotiation contract
(one identity ETag, ``Vary``, empty 304, ``gzip;q=0``) that the lazy path must
not change for either representation.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from backend.main import app

FULL = {
    "providers": {"P": {"total": 2}, "Q": {"total": 1}},
    "P::a": {"status": "online", "card_buckets": {"speed": [1, 2]}, "pad": "x" * 2000},
    "P::b": {"status": "degraded", "card_buckets": {"speed": [3]}, "pad": "y" * 2000},
    "Q::c": {"status": "error"},
}
FULL_PATH = "/api/metrics?card_buckets=1"
STRIPPED_PATH = "/api/metrics"


@pytest.fixture
def summary(monkeypatch):
    """Deterministic summary plus an isolated, dirty metrics cache."""
    from backend import routes
    from backend import state as st

    monkeypatch.setattr(routes, "build_summary_response", lambda **kwargs: FULL)
    saved = dict(st.metrics_cache)
    saved_filtered_version = routes._filtered_metrics_version
    routes._filtered_metrics_cache.clear()
    st.metrics_cache.clear()
    st.metrics_cache.update({
        "data": None, "etag": None, "raw": None, "dirty": True, "version": 500,
        "stripped_etag": None, "stripped_raw": None,
        "gzip_raw": None, "gzip_stripped": None,
    })
    try:
        yield FULL
    finally:
        st.metrics_cache.clear()
        st.metrics_cache.update(saved)
        routes._filtered_metrics_cache.clear()
        routes._filtered_metrics_version = saved_filtered_version


@pytest.fixture
def compress_calls(monkeypatch):
    """Record the size of every ``gzip.compress`` call (the eager/lazy budget)."""
    calls: list[int] = []
    original = gzip.compress

    def counting(data, *args, **kwargs):
        calls.append(len(data))
        return original(data, *args, **kwargs)

    monkeypatch.setattr(gzip, "compress", counting)
    return calls


def _get(path: str, encoding: str, **headers):
    return TestClient(app).get(path, headers={"Accept-Encoding": encoding, **headers})


def test_rebuild_compresses_only_the_stripped_coding(summary, compress_calls):
    from backend import state as st

    response = _get(STRIPPED_PATH, "gzip")

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    # The response the poll asked for is ready...
    assert st.metrics_cache["gzip_stripped"] is not None
    assert gzip.decompress(st.metrics_cache["gzip_stripped"]) == st.metrics_cache["stripped_raw"]
    # ...and the full body's coding, which the poll never serves, was not built.
    assert st.metrics_cache["gzip_raw"] is None
    assert compress_calls == [len(st.metrics_cache["stripped_raw"])], (
        "a rebuild must compress exactly the stripped body, once"
    )
    # The full identity body is still cached for card_buckets=1.
    assert st.metrics_cache["raw"] and st.metrics_cache["etag"]
    assert st.metrics_cache["etag"] != st.metrics_cache["stripped_etag"]


def test_first_full_body_request_fills_the_lazy_coding(summary, compress_calls):
    from backend import state as st

    _get(STRIPPED_PATH, "gzip")
    assert st.metrics_cache["gzip_raw"] is None
    eager = list(compress_calls)

    full = _get(FULL_PATH, "gzip")
    assert full.status_code == 200
    assert full.headers["content-encoding"] == "gzip"
    assert full.content == st.metrics_cache["raw"]
    assert st.metrics_cache["gzip_raw"] is not None
    assert gzip.decompress(st.metrics_cache["gzip_raw"]) == st.metrics_cache["raw"]
    assert compress_calls == [*eager, len(st.metrics_cache["raw"])]

    filled = st.metrics_cache["gzip_raw"]
    again = _get(FULL_PATH, "gzip")
    assert again.status_code == 200
    assert again.headers["content-encoding"] == "gzip"
    assert again.content == st.metrics_cache["raw"]
    assert compress_calls == [*eager, len(st.metrics_cache["raw"])], (
        "a second full-body request must reuse the cached coding"
    )
    assert st.metrics_cache["gzip_raw"] is filled


def test_identity_full_body_request_does_not_fill_the_lazy_coding(summary, compress_calls):
    """Only a client that actually accepts gzip pays for the coding."""
    from backend import state as st

    _get(STRIPPED_PATH, "identity")
    identity = _get(FULL_PATH, "identity")
    assert identity.status_code == 200
    assert "content-encoding" not in identity.headers
    assert identity.content == st.metrics_cache["raw"]
    assert st.metrics_cache["gzip_raw"] is None
    assert compress_calls == [len(st.metrics_cache["stripped_raw"])]


def test_rebuild_clears_a_filled_coding_and_never_serves_stale_bytes(
        summary, monkeypatch, compress_calls):
    from backend import routes
    from backend import state as st

    _get(STRIPPED_PATH, "gzip")
    _get(FULL_PATH, "gzip")
    old_raw = st.metrics_cache["raw"]
    old_gzip = st.metrics_cache["gzip_raw"]
    assert old_gzip is not None

    updated = dict(summary)
    updated["P::a"] = {**summary["P::a"], "status": "degraded"}
    monkeypatch.setattr(routes, "build_summary_response", lambda **kwargs: updated)

    st.invalidate_metrics_cache()
    _get(STRIPPED_PATH, "gzip")  # the poll rebuilds the superseded body
    assert st.metrics_cache["raw"] != old_raw
    assert st.metrics_cache["gzip_raw"] is None, (
        "the previous body's coding must not survive a rebuild"
    )

    refilled = _get(FULL_PATH, "gzip")
    assert refilled.content == st.metrics_cache["raw"]
    assert refilled.content != old_raw
    assert json.loads(refilled.content)["P::a"]["status"] == "degraded"
    assert st.metrics_cache["gzip_raw"] is not old_gzip
    assert gzip.decompress(st.metrics_cache["gzip_raw"]) == st.metrics_cache["raw"]


@pytest.mark.parametrize("path,body_key", [
    (STRIPPED_PATH, "stripped_raw"),
    (FULL_PATH, "raw"),
])
def test_negotiation_contract_is_unchanged_for_both_codings(summary, path, body_key):
    from backend import state as st

    identity = _get(path, "identity")
    gzipped = _get(path, "gzip")
    refused = _get(path, "gzip;q=0")
    body = st.metrics_cache[body_key]

    for response in (identity, refused):
        assert response.status_code == 200
        assert "content-encoding" not in response.headers
        assert response.content == body
        assert response.headers["vary"] == "Accept-Encoding"

    assert gzipped.status_code == 200
    assert gzipped.headers["content-encoding"] == "gzip"
    assert gzipped.headers["vary"] == "Accept-Encoding"
    assert gzipped.content == body

    etag = identity.headers["etag"]
    assert gzipped.headers["etag"] == etag, "one identity ETag describes both codings"
    assert refused.headers["etag"] == etag

    not_modified = _get(path, "gzip", **{"If-None-Match": etag})
    assert not_modified.status_code == 304
    assert not_modified.content == b""
    assert "content-encoding" not in not_modified.headers
    assert not_modified.headers["vary"] == "Accept-Encoding"
    assert not_modified.headers["etag"] == etag


def test_filtered_provider_request_serves_correct_bytes(summary, compress_calls):
    """A subset filter never touches the full-body cache coding."""
    from backend import state as st

    identity = _get("/api/metrics?providers=P", "identity")
    payload = json.loads(identity.content)
    assert set(payload) == {"providers", "P::a", "P::b"}
    assert payload["providers"] == {"P": summary["providers"]["P"]}
    assert "card_buckets" not in payload["P::a"]
    assert st.metrics_cache["gzip_raw"] is None

    gzipped = _get("/api/metrics?providers=P", "gzip")
    assert gzipped.status_code == 200
    # No cached coding exists for a filtered body: the middleware compresses it,
    # and the decoded bytes and the ETag are the identity representation's.
    assert gzipped.headers["content-encoding"] == "gzip"
    assert gzipped.content == identity.content
    assert gzipped.headers["etag"] == identity.headers["etag"]
    assert st.metrics_cache["gzip_raw"] is None

    with_buckets = _get("/api/metrics?providers=P&card_buckets=1", "gzip")
    bucket_payload = json.loads(with_buckets.content)
    assert bucket_payload["P::a"]["card_buckets"] == summary["P::a"]["card_buckets"]
    assert "Q::c" not in bucket_payload


@pytest.mark.parametrize("path", ["/api/config", "/frontend/js/app.js", "/frontend/tokens.css"])
def test_other_representations_keep_their_negotiation(path):
    """The shared ETag/Vary contract is unchanged for API, JS, and static files.

    ``routes.serve_js`` and the JSON routes answer the full matrix (304 keeps
    ``Vary``); StaticFiles owns its own 304 headers, so the static case checks
    the parts it answers (one ETag, ``gzip;q=0`` identity).
    """
    identity = _get(path, "identity")
    gzipped = _get(path, "gzip")
    refused = _get(path, "gzip;q=0")

    assert identity.status_code == gzipped.status_code == refused.status_code == 200
    assert identity.content == gzipped.content == refused.content
    assert "content-encoding" not in identity.headers
    assert "content-encoding" not in refused.headers
    etag = identity.headers["etag"]
    assert gzipped.headers["etag"] == etag
    assert identity.headers["vary"] == "Accept-Encoding"

    if path.startswith("/frontend/tokens.css"):
        return
    assert gzipped.headers["content-encoding"] == "gzip"
    not_modified = _get(path, "gzip", **{"If-None-Match": etag})
    assert not_modified.status_code == 304
    assert not_modified.content == b""
    assert not_modified.headers["vary"] == "Accept-Encoding"


def test_lazy_fill_never_reuses_a_coding_for_another_body():
    """A queued fill must compress its own body, not adopt a rebuilt generation.

    A rebuild can publish between a request's snapshot and its fill. The fill
    may only reuse or store a coding while the cache still holds the exact body
    it was asked about; otherwise it compresses that body for this response and
    leaves the cache's newer generation untouched.
    """
    from backend import http_cache, http_utils
    from backend import state as st

    cache = st.response_cache()
    body_a = b'{"generation":"a"}'
    body_b = b'{"generation":"b"}'
    cache.update({"raw": body_a, "etag": '"a"',
                  "gzip_raw": gzip.compress(body_a, http_utils.GZIP_COMPRESS_LEVEL)})

    returned = asyncio.run(http_cache.ensure_full_gzip(cache, asyncio.Lock(), body_b))
    assert gzip.decompress(returned) == body_b
    assert gzip.decompress(cache["gzip_raw"]) == body_a, (
        "the other generation's cached coding must not be replaced"
    )


class _RacingCache(dict):
    """Cache double: one invalidation lands during publication.

    The publisher's ``cache.update(fields)`` triggers ``state.invalidate_cache``
    (``dirty=True`` + version bump) before the publisher derives the dirty flag,
    exactly the window the shared ``RESPONSE_CACHE_LOCK`` covers. The lock is
    re-entrant, so the same-thread interposition is legal; a non-re-entrant lock
    would deadlock here instead of silently overwriting the invalidation.
    """

    def __init__(self, source: dict):
        super().__init__(source)
        self.armed = False

    def update(self, *args, **kwargs):
        super().update(*args, **kwargs)
        if self.armed:
            self.armed = False
            from backend import state as st
            st.invalidate_cache(self)


def test_publish_keeps_an_invalidation_that_lands_during_publication():
    """Regression: the publisher used to overwrite a concurrent invalidation.

    An invalidation lands between the publisher's ``cache.update(fields)`` and
    its dirty derivation. The dirty flag and the version bump now share
    ``state.RESPONSE_CACHE_LOCK`` with the publication, so the publisher reads
    the advanced version and publishes ``dirty=True``.
    """
    from backend import http_cache
    from backend import state as st

    cache = _RacingCache(st.response_cache())
    cache.update({"version": 7, "dirty": False})
    cache.armed = True

    http_cache.rebuild_metrics_body(cache, FULL, version=7)

    assert cache["version"] == 8, "the invalidation must have landed"
    assert cache["dirty"] is True, (
        "an invalidation that lands inside the publication must survive"
    )
    assert gzip.decompress(cache["gzip_stripped"]) == cache["stripped_raw"]


def test_invalidation_cannot_land_between_the_version_read_and_the_dirty_store():
    """The worst gap: a writer attempts the invalidation after the version read.

    The publisher pauses inside its critical section after reading ``version``;
    the writer calls ``state.invalidate_cache()`` and must wait for
    ``RESPONSE_CACHE_LOCK``. Without the shared lock the writer would land in
    the gap and the publisher would overwrite it with ``dirty=False`` (the
    pre-fix run printed ``version=8 dirty=False``; with the lock it is
    ``dirty=True``).
    """
    from backend import http_cache
    from backend import state as st

    class GapCache(dict):
        def __init__(self, source):
            super().__init__(source)
            self.read_done = threading.Event()
            self.write_done = threading.Event()
            self.armed = True

        def get(self, key, default=None):
            value = super().get(key, default)
            if key == "version" and self.armed:
                self.armed = False
                self.read_done.set()
                # The writer runs here if the lock does not serialize it.
                self.write_done.wait(0.5)
            return value

    cache = GapCache(st.response_cache())
    cache.update({"version": 7, "dirty": False})
    cache.armed = True

    def writer():
        cache.read_done.wait(2.0)
        st.invalidate_cache(cache)
        cache.write_done.set()

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        http_cache.rebuild_metrics_body(cache, FULL, version=7)
    finally:
        thread.join(5)
    assert not thread.is_alive(), "the writer must finish once the lock is released"
    assert cache["version"] == 8
    assert cache["dirty"] is True, (
        "the invalidation must not be overwritten by the publisher's dirty store"
    )


def test_all_response_caches_invalidate_under_the_state_lock():
    """One lock owner: every response cache inherits ``RESPONSE_CACHE_LOCK``.

    The three caches are ``response_cache()`` instances, and their invalidators
    delegate to ``invalidate_cache()``, which now bumps the version and sets the
    dirty flag inside the lock a publisher holds. The blocking assertion proves
    the invalidator really waits for that lock.
    """
    from backend import http_cache
    from backend import state as st

    assert http_cache.RESPONSE_CACHE_LOCK is st.RESPONSE_CACHE_LOCK
    caches = {
        "metrics": (st.metrics_cache, st.invalidate_metrics_cache),
        "providers": (st.providers_cache, st.invalidate_providers_cache),
        "model_info": (st.model_info_response_cache, st.invalidate_model_info_response_cache),
    }
    saved = {name: dict(cache) for name, (cache, _) in caches.items()}
    entered = threading.Event()
    finished = threading.Event()

    def invalidate_metrics():
        entered.set()
        st.invalidate_metrics_cache()
        finished.set()

    thread = threading.Thread(target=invalidate_metrics, daemon=True)
    try:
        for name, (cache, invalidate) in caches.items():
            assert set(cache) == set(st.response_cache()), name
            before = cache["version"]
            invalidate()
            assert cache["version"] == before + 1, name
            assert cache["dirty"] is True, name

        with st.RESPONSE_CACHE_LOCK:
            thread.start()
            assert entered.wait(2.0), "the invalidator thread must start"
            assert not finished.wait(0.1), (
                "invalidate_cache must wait for RESPONSE_CACHE_LOCK"
            )
        assert finished.wait(2.0), (
            "the invalidator must finish once the publication lock is released"
        )
    finally:
        thread.join(2)
        for name, (cache, _) in caches.items():
            cache.clear()
            cache.update(saved[name])


def test_concurrent_invalidations_are_never_overwritten_by_a_publish():
    """Cross-thread: no publish may report clean after an invalidation landed."""
    from backend import http_cache
    from backend import state as st

    cache = st.response_cache()
    stale = {"providers": {"P": {"total": 1}}, "P::a": {"status": "online"}}

    # Deterministic clean case first: with no writer a publish is current.
    with st.RESPONSE_CACHE_LOCK:
        captured = cache["version"]
    http_cache.rebuild_metrics_body(cache, stale, version=captured)
    with st.RESPONSE_CACHE_LOCK:
        assert cache["dirty"] is False
        assert cache["version"] == captured
    initial_version = captured

    stop = threading.Event()

    def writer():
        while not stop.is_set():
            st.invalidate_cache(cache)

    threads = [threading.Thread(target=writer, daemon=True) for _ in range(4)]
    deadline = time.monotonic() + 10
    last_version = initial_version
    try:
        for thread in threads:
            thread.start()
        for _ in range(200):
            assert time.monotonic() < deadline, "the publish loop exceeded its bound"
            with st.RESPONSE_CACHE_LOCK:
                captured = cache["version"]
            http_cache.rebuild_metrics_body(cache, stale, version=captured)
            with st.RESPONSE_CACHE_LOCK:
                is_dirty, last_version = cache["dirty"], cache["version"]
            if not is_dirty:
                assert last_version == captured, (
                    "a publish reported clean while an invalidation advanced the version"
                )
    finally:
        stop.set()
        for thread in threads:
            thread.join(5)
    assert not any(thread.is_alive() for thread in threads), "writers must stop"

    with st.RESPONSE_CACHE_LOCK:
        final_version, final_dirty = cache["version"], cache["dirty"]
    assert final_version > initial_version, "the writers must have invalidated"
    if final_version != last_version:
        assert final_dirty is True, (
            "an invalidation that landed after the last publish must stay visible"
        )


def test_new_generation_with_identical_bytes_recompresses_once(compress_calls):
    """Byte-identical rebuilds are still new generations (identity, not equality).

    Every rebuild clears ``gzip_raw``, so a same-bytes body cannot be paired
    with the previous generation's coding: the first full-body gzip request
    after the rebuild fills it again.
    """
    from backend import http_cache
    from backend import state as st

    cache = st.response_cache()
    http_cache.rebuild_metrics_body(cache, FULL, version=0)
    first_body = cache["raw"]
    assert cache["gzip_raw"] is None
    asyncio.run(http_cache.ensure_full_gzip(cache, asyncio.Lock(), first_body))
    assert cache["gzip_raw"] is not None
    first_fills = sum(1 for size in compress_calls if size == len(first_body))

    http_cache.rebuild_metrics_body(cache, FULL, version=cache["version"])

    assert cache["raw"] is not first_body, "a rebuild publishes a new body object"
    assert cache["raw"] == first_body, "the serialised bytes are identical"
    assert cache["gzip_raw"] is None, "the previous generation's coding is cleared"
    asyncio.run(http_cache.ensure_full_gzip(cache, asyncio.Lock(), cache["raw"]))
    second_fills = sum(1 for size in compress_calls if size == len(cache["raw"]))
    assert second_fills == first_fills + 1


def test_queued_fill_never_publishes_a_superseded_generation():
    """A request queued on generation N must not store its coding into N+1."""
    from backend import http_cache
    from backend import state as st

    cache = st.response_cache()
    http_cache.rebuild_metrics_body(cache, FULL, version=0)
    body_a = cache["raw"]
    updated = {**FULL, "P::a": {**FULL["P::a"], "status": "degraded"}}
    http_cache.rebuild_metrics_body(cache, updated, version=cache["version"])
    body_b = cache["raw"]
    assert body_b is not body_a
    assert cache["gzip_raw"] is None

    queued = asyncio.run(http_cache.ensure_full_gzip(cache, asyncio.Lock(), body_a))
    assert gzip.decompress(queued) == body_a
    assert cache["gzip_raw"] is None, (
        "a superseded request's coding must not be published for the new generation"
    )

    current = asyncio.run(http_cache.ensure_full_gzip(cache, asyncio.Lock(), body_b))
    assert gzip.decompress(current) == body_b
    assert cache["gzip_raw"] is not None


def test_both_codings_use_the_shared_compression_level(summary, monkeypatch):
    """The level has one owner: ``http_utils.GZIP_COMPRESS_LEVEL``.

    Nothing in ``http_cache`` pins a literal, so changing the owner changes the
    eager stripped coding and the lazy full coding together; the middleware
    wiring must import the same constant (reported to its owner).
    """
    from backend import http_cache, http_utils
    from backend import state as st

    assert http_cache.http_utils is http_utils

    st.invalidate_metrics_cache()
    _get(STRIPPED_PATH, "identity")
    stripped = st.metrics_cache["stripped_raw"]
    baseline = st.metrics_cache["gzip_stripped"][10:]
    assert baseline == gzip.compress(stripped, http_utils.GZIP_COMPRESS_LEVEL)[10:]
    assert baseline != gzip.compress(stripped, 1)[10:], (
        "the fixture must discriminate between compression levels"
    )

    monkeypatch.setattr(http_utils, "GZIP_COMPRESS_LEVEL", 1)
    st.invalidate_metrics_cache()
    _get(STRIPPED_PATH, "gzip")
    assert st.metrics_cache["gzip_stripped"][10:] == gzip.compress(stripped, 1)[10:]

    full = _get(FULL_PATH, "gzip")
    assert full.status_code == 200
    raw = st.metrics_cache["raw"]
    assert st.metrics_cache["gzip_raw"][10:] == gzip.compress(raw, 1)[10:]


def test_emptied_cache_is_rebuilt_before_a_representation_is_chosen(summary):
    """A missing cache entry rebuilds; it must never reach ``_snapshot``."""
    from backend import state as st

    st.metrics_cache.clear()
    stripped = _get(STRIPPED_PATH, "identity")
    assert stripped.status_code == 200
    assert st.metrics_cache["data"] is not None
    assert stripped.content == st.metrics_cache["stripped_raw"]

    full = _get(FULL_PATH, "identity")
    assert full.status_code == 200
    assert full.content == st.metrics_cache["raw"]


def test_snapshot_error_names_the_missing_representation():
    """Pin the invariant's failure mode: a missing body is a loud error."""
    from backend import http_cache

    with pytest.raises(RuntimeError, match="response cache has no raw to serve"):
        http_cache._snapshot({}, http_cache._FULL_FIELDS)
    with pytest.raises(RuntimeError, match="response cache has no stripped_raw to serve"):
        http_cache._snapshot({"raw": b"{}", "etag": '"x"'},
                             http_cache._STRIPPED_FIELDS)


async def _asgi_get(path: str, headers: dict[str, str]):
    """Call the real app in one loop so concurrency is real, not simulated."""
    raw_path, _, query = path.partition("?")
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": raw_path,
        "raw_path": raw_path.encode(), "query_string": query.encode(),
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
        "client": ("127.0.0.1", 1234), "server": ("testserver", 80),
    }
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    status = messages[0]["status"]
    response_headers = {k.decode().lower(): v.decode() for k, v in messages[0]["headers"]}
    body = b"".join(m.get("body", b"") for m in messages[1:]
                    if m["type"] == "http.response.body")
    return status, response_headers, body


def test_full_gzip_request_does_not_hold_or_reenter_the_rebuild_lock(
        summary, monkeypatch, compress_calls):
    """The fill runs after the rebuild's ``async with``; it must never re-enter.

    ``asyncio.Lock`` is not re-entrant: a fill called while the caller still
    held the rebuild lock would wait forever. The request is bounded by
    ``wait_for`` so a regression fails instead of hanging the suite.
    """
    from backend import http_cache
    from backend import state as st

    observed = {}
    original = http_cache.full_body_response

    async def spy(request, cache, lock):
        observed["locked_at_entry"] = lock.locked()
        return await original(request, cache, lock)

    monkeypatch.setattr(http_cache, "full_body_response", spy)
    st.invalidate_metrics_cache()

    status, headers, wire = asyncio.run(
        asyncio.wait_for(_asgi_get(FULL_PATH, {"accept-encoding": "gzip"}), timeout=10))

    assert status == 200
    assert headers["content-encoding"] == "gzip"
    assert observed["locked_at_entry"] is False, (
        "the route must not call the full-body path while holding the rebuild lock"
    )
    assert gzip.decompress(wire) == st.metrics_cache["raw"]
    eager = [len(st.metrics_cache["stripped_raw"]), len(st.metrics_cache["raw"])]
    assert compress_calls == eager, "the rebuild compresses the stripped coding; the fill once"

    second = _get(FULL_PATH, "gzip")
    assert second.content == st.metrics_cache["raw"]
    assert compress_calls == eager, "a second request reuses the cached coding"


def test_two_concurrent_full_gzip_requests_compress_once(summary, compress_calls):
    """Two queued fills share one compression and one pair of bytes.

    A rebuild cannot publish between them: the fill holds the rebuild lock.
    """
    from backend import state as st

    _get(STRIPPED_PATH, "identity")  # rebuild; gzip_raw stays None
    eager = list(compress_calls)

    async def both():
        return await asyncio.gather(
            _asgi_get(FULL_PATH, {"accept-encoding": "gzip"}),
            _asgi_get(FULL_PATH, {"accept-encoding": "gzip"}),
        )

    first, second = asyncio.run(asyncio.wait_for(both(), timeout=10))

    assert first[0] == second[0] == 200
    etag = st.metrics_cache["etag"]
    assert first[1]["etag"] == second[1]["etag"] == etag
    assert first[2] == second[2] == st.metrics_cache["gzip_raw"]
    assert gzip.decompress(first[2]) == st.metrics_cache["raw"]
    assert compress_calls == [*eager, len(st.metrics_cache["raw"])], (
        "concurrent fills must compress the full body exactly once"
    )
