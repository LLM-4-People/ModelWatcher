"""Test: all rate limits come from config, none hardcoded.

Catches bug family #2: push_routes had subscribe=20, validate=30
hardcoded; routes had client-error=10 hardcoded - bypassing config.
"""
import pathlib
import threading
import time

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"


def test_no_hardcoded_rate_limits_in_push_routes():
    """push_routes.py should not have hardcoded numeric rate limits."""
    src = (BACKEND / "push_routes.py").read_text()
    # Find all check_rate_limit CALLS (not the def) and check they use c.notif_rate_limit_*
    for line in src.splitlines():
        if "check_rate_limit(" in line and "def check_rate_limit" not in line:
            assert "c.notif_rate_limit_" in line, \
                f"Hardcoded rate limit in push_routes.py: {line.strip()}"


def test_no_hardcoded_rate_limits_in_routes():
    """routes.py should not have hardcoded numeric rate limits."""
    src = (BACKEND / "routes.py").read_text()
    for line in src.splitlines():
        if "check_rate_limit(" in line and "def check_rate_limit" not in line:
            assert "st.c.notif_rate_limit_" in line, \
                f"Rate limit must read config via st.c in routes.py: {line.strip()}"


def test_config_has_all_rate_limit_keys():
    """config.py validates and loads all 5 rate-limit keys."""
    src = (BACKEND / "config.py").read_text()
    # Validation
    for key in ("prefs_per_minute", "push_test_per_minute",
                "subscribe_per_minute", "validate_per_minute",
                "client_error_per_minute"):
        assert f'"{key}"' in src, f"config.py missing validation for {key}"
    # Assignment to c
    for field in ("notif_rate_limit_prefs", "notif_rate_limit_push_test",
                  "notif_rate_limit_subscribe", "notif_rate_limit_validate",
                  "notif_rate_limit_client_error"):
        assert f"c.{field}" in src, f"config.py missing c.{field} assignment"


def test_rate_limit_key_bound_is_small():
    """Ten floats per entry at 1000 keys is ~0.5 MB, ~2.5 MB across all five dicts."""
    from backend import http_utils

    assert http_utils.RATE_LIMIT_MAX_KEYS == 1_000


def test_key_flood_keeps_hot_victim_and_global_bucket(monkeypatch):
    """A 5000-key flood must not evict a regularly seen key or the global bucket."""
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 1_000)
    buckets: dict[str, list[float]] = {}
    victim = "192.0.2.1"
    try:
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is None
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is None

        for i in range(5_000):
            http_utils.check_rate_limit(buckets, f"10.{i // 256}.{i % 256}.1", 60, 100)
            if i % 100 == 0:
                # Over-limit hits still refresh the key's LRU position.
                assert http_utils.check_rate_limit(buckets, victim, 60, 2) is not None

        assert len(buckets) <= 1_000
        assert victim in buckets, "a regularly seen key must survive the flood"
        assert http_utils.check_rate_limit(buckets, victim, 60, 2) is not None

        # Bucket-wide storage is outside the per-key dict, so it is unaffected.
        for _ in range(2):
            assert http_utils.check_rate_limit(
                buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 2) is None
        assert http_utils.check_rate_limit(
            buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 2) is not None
        assert len(buckets) <= 1_000
    finally:
        http_utils._global_buckets.pop(id(buckets), None)


def test_all_rate_limit_fields_exist_on_c():
    """All 5 rate-limit fields are accessible on the c namespace after load."""
    # We can't call reload_config without a real config, but we can verify
    # the field names are referenced in config.py
    src = (BACKEND / "config.py").read_text()
    for field in ("notif_rate_limit_prefs", "notif_rate_limit_push_test",
                  "notif_rate_limit_subscribe", "notif_rate_limit_validate",
                  "notif_rate_limit_client_error"):
        assert f"c.{field} = " in src, f"config.py does not assign c.{field}"


# ── /api/notifications history polling is rate-limited per IP ───────────────
#
# The history route was unauthenticated and unthrottled: a client could poll it
# in a tight loop and force the full history serialisation each time.


def test_notifications_history_is_rate_limited_per_ip(monkeypatch):
    """validate_per_minute + 1 requests from one IP is a 429; another IP is free."""
    from fastapi.testclient import TestClient

    from backend import http_utils, state
    from backend import main as backend_main

    monkeypatch.setattr(state.c, "notif_rate_limit_validate", 2)
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})

    client = TestClient(backend_main.app, client=("198.51.100.10", 5000))
    first = client.get("/api/notifications")
    second = client.get("/api/notifications")
    limited = client.get("/api/notifications")

    assert first.status_code == 200
    assert second.status_code == 200
    assert limited.status_code == 429
    assert limited.json() == {"error": "Rate limited"}

    # The undated response body is still the documented config + history shape.
    assert set(first.json()) == {"app_name", "enabled", "in_app", "history"}

    # The budget is keyed by client IP: a different caller is unaffected.
    other = TestClient(backend_main.app, client=("198.51.100.11", 5000))
    assert other.get("/api/notifications").status_code == 200


def test_notifications_and_push_validate_share_one_client_id_budget(fresh_db, monkeypatch):
    """Mixed traffic consumes one per-IP budget, not one budget per route.

    Both routes perform the same client_id -> subscription lookup, so an
    attacker could otherwise alternate between them for double the ceiling.
    """
    from fastapi.testclient import TestClient

    from backend import http_utils, push_routes, state
    from backend import main as backend_main

    monkeypatch.setattr(state.c, "notif_rate_limit_validate", 2)
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    monkeypatch.setattr(push_routes, "push_available", True)

    ip = ("198.51.100.20", 5000)
    client = TestClient(backend_main.app, client=ip)
    assert client.get("/api/notifications").status_code == 200
    assert client.get("/api/push/validate?client_id=c_deadbeef").status_code == 200
    mixed = client.get("/api/push/validate?client_id=c_deadbeef")
    assert mixed.status_code == 429
    assert mixed.json() == {"error": "Rate limited"}
    # The shared budget is exhausted for the other route too.
    assert client.get("/api/notifications").status_code == 429
    # A different IP still has its own full budget.
    other = TestClient(backend_main.app, client=("198.51.100.21", 5000))
    assert other.get("/api/notifications").status_code == 200
    assert other.get("/api/push/validate?client_id=c_deadbeef").status_code == 200


def test_client_id_lookup_budget_has_one_owner():
    """Both routes call the shared helper; neither keeps a private bucket."""
    from backend import routes

    routes_src = (BACKEND / "routes.py").read_text()
    push_src = (BACKEND / "push_routes.py").read_text()
    assert "check_client_id_lookup(request, st.c.notif_rate_limit_validate)" in routes_src
    assert "check_client_id_lookup(request, c.notif_rate_limit_validate)" in push_src
    assert "_notifications_times" not in routes_src
    assert "_validate_times" not in push_src
    assert not hasattr(routes, "_notifications_times")


def test_global_rate_limit_key_has_one_owner(monkeypatch):
    """`http_utils.GLOBAL_RATE_LIMIT_KEY` owns the bucket-wide key spelling.

    Regression: `handle_push_test` passed the literal `"_g"` while the owner
    defined the same name, so the two spellings could drift.
    """
    import asyncio

    from backend import http_utils, push_routes
    from backend.schemas import PushTestBody

    src = (BACKEND / "push_routes.py").read_text()
    assert '"_g"' not in src, "the global-bucket spelling is restated in push_routes.py"
    assert "GLOBAL_RATE_LIMIT_KEY" in src, "push_routes does not import the owner constant"

    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_routes.push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_push_test", 2)
    buckets: dict[str, list[float]] = {}
    monkeypatch.setattr(push_routes, "_push_test_times", buckets)

    def call():
        return asyncio.run(push_routes.handle_push_test(None, PushTestBody(endpoint="")))

    try:
        # Calls 1-2 pass the limiter and fail later (no endpoint/subscription).
        assert call().status_code == 400
        assert call().status_code == 400
        limited = call()
        assert limited.status_code == 429
        assert limited.body == b'{"error":"Rate limited - max test pushes per minute exceeded"}'
        # The limiter spent the bucket-wide store, not a per-key entry.
        assert id(buckets) in http_utils._global_buckets
        assert buckets == {}
    finally:
        http_utils._global_buckets.pop(id(buckets), None)


# ── Push fan-out has its own executor ──────────────────────────────────────
#
# `send_push` awaited `asyncio.to_thread(_send_push_sync)`, so the whole dispatch
# budget (20 s by default) occupied a default-executor worker that DB writes and
# metrics builds share, and `run_test` held the provider gate until it returned.


def test_push_dispatch_does_not_occupy_the_default_executor(monkeypatch):
    """24 slow notifications must not delay an unrelated `asyncio.to_thread` job.

    The default pool is pinned to two workers and the test waits until all 24
    deliveries are actually running: on a host with >= 24 default workers (or
    with a no-op delivery) the previous version passed without proving anything.
    """
    import asyncio
    import concurrent.futures
    import threading
    import time

    from backend import push_service
    from backend import state as st
    from backend.config import reload_config

    reload_config()
    # This test shuts the pools down at the end; shutdown is terminal, so use a
    # holder of its own instead of poisoning the module-global one.
    pools = push_service._PushPools()
    monkeypatch.setattr(push_service, "_push_pools", pools)
    monkeypatch.setattr(st.c, "notif_push_dispatch_concurrency", 24)
    monkeypatch.setattr(st.c, "notif_push_dispatch_timeout", 10)
    monkeypatch.setattr(push_service, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_service, "push_subscribers", lambda: [{
        "endpoint": "https://fcm.googleapis.com/fcm/send/one",
        "keys": {"p256dh": "x", "auth": "y"},
        "prefs": None,
    }])

    total_pushes = 24
    delivered = 0
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()

    def slow_webpush(**kwargs):
        nonlocal delivered
        with lock:
            delivered += 1
            if delivered == total_pushes:
                started.set()
        assert release.wait(10), "the test never released the deliveries"
        return True

    monkeypatch.setattr(st, "webpush", slow_webpush, raising=False)

    async def scenario():
        loop = asyncio.get_running_loop()
        default_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
        loop.set_default_executor(default_pool)
        try:
            pushes = [asyncio.create_task(push_service.send_push("t", "b"))
                      for _ in range(total_pushes)]
            all_started = await asyncio.wait_for(
                asyncio.to_thread(started.wait, 2), timeout=3)
            assert all_started, f"only {delivered} of {total_pushes} deliveries started"
            began = time.monotonic()
            await asyncio.wait_for(asyncio.to_thread(lambda: None), timeout=2)
            elapsed = time.monotonic() - began
            release.set()
            await asyncio.gather(*pushes)
            return elapsed
        finally:
            release.set()
            default_pool.shutdown(wait=False, cancel_futures=True)

    try:
        elapsed = asyncio.run(scenario())
    finally:
        push_service.shutdown_push_executor()

    assert delivered == total_pushes, (
        f"only {delivered} of {total_pushes} pushes were delivered")
    assert elapsed < 0.15, (
        f"a default-executor job waited {elapsed * 1000:.0f} ms while pushes ran")


# ── Race safety: one lock owns every bucket read-modify-write ───────────────
#
# The bucket dicts are shared by the event loop (async routes) and worker
# threads (sync routes such as /api/notifications). The old pop-then-insert
# pair left the key observably absent, so a racing caller took the "new key"
# branch and reset an exhausted window; _make_room's scan/evict could also
# raise "dictionary keys changed during iteration" at the 1000-key bound while
# another thread inserted. These cases pin the one lock that closes both.


class _ParkingStoreDict(dict):
    """dict that parks one store made while the tracked key is absent.

    Reproduces the old ``buckets.pop(key); buckets[key] = recent`` absence
    window deterministically: the parked caller holds the bucket mid-update
    until the test releases it, so a second caller runs exactly in the window
    the pop left open.
    """

    def __init__(self, *, reached, release):
        super().__init__()
        self._tracked_key = None
        self._reached = reached
        self._release = release
        self._parked = False

    def arm(self, key):
        """Start parking a store made while ``key`` is absent."""
        self._tracked_key = key

    def __setitem__(self, key, value):
        if key == self._tracked_key and key not in self and not self._parked:
            self._parked = True
            self._reached.set()
            assert self._release.wait(5), "the test never released the parked store"
        super().__setitem__(key, value)


def test_racing_caller_cannot_reset_an_exhausted_window():
    """A caller admitted during the old absence window reset the whole ceiling."""
    from backend import http_utils

    key = "192.0.2.26"
    reached, release = threading.Event(), threading.Event()
    buckets = _ParkingStoreDict(reached=reached, release=release)
    for _ in range(3):
        assert http_utils.check_rate_limit(buckets, key, 60, 3) is None
    ceiling = list(buckets[key])
    buckets.arm(key)

    outcomes = {}

    def over_limit_caller():
        outcomes["a"] = http_utils.check_rate_limit(buckets, key, 60, 3)

    first = threading.Thread(target=over_limit_caller)
    first.start()
    assert reached.wait(5), "caller A never reached its store"

    # A is inside its store with the key absent. B must answer from the
    # committed ceiling: pre-fix it ran in that window and was admitted.
    timer = threading.Timer(0.25, release.set)
    timer.start()
    try:
        outcomes["b"] = http_utils.check_rate_limit(buckets, key, 60, 3)
    finally:
        release.set()
        timer.cancel()
        first.join(5)

    assert not first.is_alive()
    assert outcomes["a"] is not None and outcomes["a"].status_code == 429
    assert outcomes["b"] is not None, (
        "the racing caller was admitted and reset the exhausted window")
    assert outcomes["b"].status_code == 429
    assert buckets[key] == ceiling, (
        "the exhausted window was replaced instead of kept")


class _ConcurrentItemsDict(dict):
    """dict whose items() scan reports and parks concurrent entrants."""

    def __init__(self, data):
        super().__init__(data)
        self._mutex = threading.Lock()
        self._entrants = 0
        self.max_entrants = 0
        self.first_inside = threading.Event()
        self.second_inside = threading.Event()
        self.release = threading.Event()

    def items(self):
        with self._mutex:
            self._entrants += 1
            self.max_entrants = max(self.max_entrants, self._entrants)
            if self._entrants == 1:
                self.first_inside.set()
            else:
                self.second_inside.set()
        try:
            snapshot = list(super().items())
            self.release.wait(5)
            yield from snapshot
        finally:
            with self._mutex:
                self._entrants -= 1


def test_bucket_bound_eviction_scan_is_serialized(monkeypatch):
    """Two new keys at the 1000-key bound must not scan/evict concurrently."""
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 1_000)
    now = time.monotonic()
    buckets = _ConcurrentItemsDict(
        {f"preloaded-{i}": [now] for i in range(1_000)})
    outcomes, errors = {}, []

    def hit(key):
        try:
            outcomes[key] = http_utils.check_rate_limit(buckets, key, 60, 5)
        except BaseException as exc:  # the regression is an escaped error
            errors.append(exc)

    first = threading.Thread(target=hit, args=("new-1",))
    first.start()
    assert buckets.first_inside.wait(5), "the eviction scan never started"

    second = threading.Thread(target=hit, args=("new-2",))
    second.start()
    try:
        overlapped = buckets.second_inside.wait(0.5)
    finally:
        buckets.release.set()
    first.join(5)
    second.join(5)

    assert not first.is_alive() and not second.is_alive()
    assert not errors, f"eviction scan raised: {errors!r}"
    assert buckets.max_entrants == 1, (
        f"{buckets.max_entrants} threads scanned the bucket dict concurrently "
        f"(second entrant during the first scan: {overlapped})")


class _ParkingGlobalBuckets(dict):
    """dict that parks one bucket-wide store while the test holds the caller."""

    def __init__(self):
        super().__init__()
        self.park_key = None
        self.reached = threading.Event()
        self.release = threading.Event()
        self._parked = False

    def __setitem__(self, key, value):
        if key == self.park_key and not self._parked:
            self._parked = True
            self.reached.set()
            assert self.release.wait(5), "the test never released the parked store"
        super().__setitem__(key, value)


def test_bucket_wide_update_is_atomic(monkeypatch):
    """Two concurrent bucket-wide hits read the same window; one must be 429."""
    from backend import http_utils

    buckets: dict[str, list[float]] = {}
    tracker = _ParkingGlobalBuckets()
    monkeypatch.setattr(http_utils, "_global_buckets", tracker)
    key = http_utils.GLOBAL_RATE_LIMIT_KEY
    for _ in range(4):
        assert http_utils.check_rate_limit(buckets, key, 60, 5) is None
    tracker.park_key = id(buckets)
    outcomes = {}

    def first_caller():
        outcomes["a"] = http_utils.check_rate_limit(buckets, key, 60, 5)

    first = threading.Thread(target=first_caller)
    first.start()
    assert tracker.reached.wait(5), "caller A never reached its store"

    timer = threading.Timer(0.25, tracker.release.set)
    timer.start()
    try:
        outcomes["b"] = http_utils.check_rate_limit(buckets, key, 60, 5)
    finally:
        tracker.release.set()
        timer.cancel()
        first.join(5)

    assert not first.is_alive()
    assert outcomes["a"] is None
    assert outcomes["b"] is not None, "a concurrent bucket-wide hit was lost"
    assert outcomes["b"].status_code == 429
    assert len(tracker[id(buckets)][1]) == 5


# ── Sequential contract unchanged ──────────────────────────────────────────


def test_sequential_contract_is_unchanged():
    """Five hits pass, the sixth is 429, and the stored window is the ceiling."""
    from backend import http_utils

    buckets: dict[str, list[float]] = {}
    for _ in range(5):
        assert http_utils.check_rate_limit(buckets, "198.51.100.26", 60, 5) is None
    limited = http_utils.check_rate_limit(buckets, "198.51.100.26", 60, 5)
    assert limited is not None and limited.status_code == 429
    assert limited.body == b'{"error":"Rate limited"}'
    assert len(buckets["198.51.100.26"]) == 5


def test_eviction_victim_is_still_the_least_recently_used(monkeypatch):
    """The locked pop/re-insert keeps the LRU order _make_room relies on."""
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 3)
    buckets: dict[str, list[float]] = {}
    for key in ("a", "b", "c"):
        http_utils.check_rate_limit(buckets, key, 60, 1)
    assert list(buckets) == ["a", "b", "c"]

    # An over-limit hit still re-inserts the key, so it is no longer the victim.
    assert http_utils.check_rate_limit(buckets, "a", 60, 1) is not None
    assert list(buckets) == ["b", "c", "a"]

    http_utils.check_rate_limit(buckets, "d", 60, 1)
    assert list(buckets) == ["c", "a", "d"]
