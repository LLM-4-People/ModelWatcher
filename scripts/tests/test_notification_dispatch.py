"""Notification delivery must not block the result pipeline or the pools.

Push is the only notification channel with a network budget. It is dispatched
fire-and-forget through the tracked task set (the webhook contract), so a
``BroadcastBatcher.flush`` returns and a test releases its concurrency gates
without waiting for the fan-out. Rebuilding the shared push pools (a hot reload
of ``notifications.push.dispatch_concurrency``) may only affect new
notifications: a live fan-out keeps delivering and queued dispatch work drains.
"""
import asyncio
import importlib
import threading
import time

import pytest

import backend.push_service as push_service
from backend import db, notifications
from backend import scheduler as sch
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry


class _FakeWS:
    def __init__(self):
        self.messages = []

    async def broadcast(self, msg, filter_fn=None):
        self.messages.append(msg)


async def _drain_background_tasks(timeout: float = 5.0):
    pending = [task for task in st._background_tasks if not task.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


def _blocked_push(monkeypatch):
    """Replace the delivered fan-out with one that blocks on an Event."""
    started, release = threading.Event(), threading.Event()
    calls = []

    def blocked(*args, **kwargs):
        calls.append((args, kwargs))
        started.set()
        assert release.wait(10), "the test never released the push"

    monkeypatch.setattr(push_service, "_send_push_sync", blocked)
    return started, release, calls


@pytest.fixture(autouse=True)
def fresh_push_pools(request, monkeypatch):
    """Give every test its own pool holder.

    ``shutdown()`` is terminal by contract, so a test that shuts the pools down
    (the delivery/shutdown tests below) can no longer rely on the accidental
    revival the next submission used to perform.

    Tests marked ``real_push_pools`` deliberately drive the process-global
    holder: the shared-state fixture in ``conftest.py`` owns restoring or
    replacing a holder that one of them closes.
    """
    if request.node.get_closest_marker("real_push_pools"):
        yield
        return
    pools = push_service._PushPools()
    monkeypatch.setattr(push_service, "_push_pools", pools)
    yield
    pools.shutdown()


@pytest.fixture
def notif_env(fresh_db, monkeypatch):
    """One isolated notification world: fake WS, no webhooks, no history."""
    reload_config()
    ws = _FakeWS()
    monkeypatch.setattr(sch, "ws_mgr", ws)
    monkeypatch.setattr(st, "_background_tasks", set())
    monkeypatch.setattr(st.c, "notif_enabled", True)
    monkeypatch.setattr(
        st.c, "notif_events", {**st.c.notif_events, "offline": True, "recovered": True})
    monkeypatch.setattr(st.c, "notif_in_app_enabled", False)
    monkeypatch.setattr(st.c, "notif_webhooks", [])
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 0)
    monkeypatch.setattr(notifications, "_notif_history",
                        type(notifications._notif_history)())
    return ws


# ── A result batch does not wait for push delivery ─────────────────────────


def test_broadcast_flush_does_not_wait_for_push_delivery(notif_env, monkeypatch):
    """``BroadcastBatcher.flush`` used to await five models' push fan-outs.

    The next ``result_batch`` waited behind them for the whole dispatch budget.
    Now the flush returns after the broadcast, the push task is tracked, and a
    second batch is delivered while the first fan-out is still blocked.
    """
    started, release, calls = _blocked_push(monkeypatch)
    key = "Notify::flush"
    st.model_cache[key] = make_cache_entry(
        status="error", uptime_pct=50.0, degraded_since=time.time() - 100)
    batcher = sch.BroadcastBatcher(flush_interval=3600)
    batcher.add(
        key,
        {"type": "result", "model": key, "uptime_pct": 50.0,
         "record": {"test_type": "benchmark"}, "status": "error"},
        changed="offline",
        degradation={"prev_status": "online", "new_status": "error"},
    )

    async def scenario():
        flush = asyncio.create_task(batcher.flush())
        assert await asyncio.to_thread(started.wait, 5), "push was never dispatched"
        assert flush.done(), "flush waited for the push fan-out"
        assert release.is_set() is False
        assert any(task.get_name() == f"push:{key}" for task in st._background_tasks), \
            "the fire-and-forget push must be tracked for shutdown"

        batcher.add("Notify::second",
                    {"type": "result", "model": "Notify::second"}, changed=None)
        await asyncio.wait_for(batcher.flush(), 2)
        kinds = [message["type"] for message in notif_env.messages]
        assert kinds == ["result_batch", "result_batch"]
        assert release.is_set() is False

        release.set()
        await _drain_background_tasks()
        return len(calls)

    try:
        assert asyncio.run(scenario()) == 1
    finally:
        release.set()
        st.model_cache.pop(key, None)


# ── A test releases both gates before the push fan-out ─────────────────────


def test_run_test_does_not_hold_the_gates_for_push_delivery(notif_env, monkeypatch):
    """``notify_status_change`` awaited ``send_push`` inside the gate scope.

    A slow push therefore held the global and the provider gate for the whole
    ``dispatch_timeout``. With the delivery scheduled instead of awaited,
    ``run_test`` returns and both gates are free while the fan-out is blocked.
    """
    started, release, calls = _blocked_push(monkeypatch)
    provider = "NotifyProv"
    key = f"{provider}::m"
    monkeypatch.setattr(st, "model_registry", [
        {"id": key, "provider": provider, "model_id": "m", "name": "m"},
    ])
    monkeypatch.setattr(st, "_archived_model_keys", {})
    for name in ("running_tests", "running_health", "running_audit", "running_probe"):
        monkeypatch.setattr(st, name, set())
    monkeypatch.setattr(st.c, "max_concurrent_tests", 4)
    monkeypatch.setattr(sch, "_global_gate", None)
    monkeypatch.setattr(sch, "_provider_gates", {})
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    monkeypatch.setattr(sch, "get_provider_for", lambda model_key: {
        "name": provider,
        "api_url": "https://notify.example/v1",
        "api_key": "",
        "headers": {},
        "model_id": "m",
        "concurrent_models": 1,
    })
    monkeypatch.setattr(sch, "get_provider_concurrency", lambda name: 1)

    async def fake_stream(provider_cfg, prompt, test_type=st.TEST_BENCHMARK):
        return {
            "success": True,
            "available": True,
            "test_type": test_type,
            "ttft_ms": 50.0,
            "tps": 100.0,
            "token_count": 1000,
            "completion_tokens": 1000,
            "stall_count": 0,
        }

    monkeypatch.setattr(sch, "stream_test", fake_stream)
    st.model_cache[key] = make_cache_entry(
        status="error", degraded_since=time.time() - 60)

    async def scenario():
        result = await asyncio.wait_for(
            sch.run_test(key, test_type=st.TEST_HEALTH), 5)
        assert await asyncio.to_thread(started.wait, 5), "the notification did not reach push"
        assert release.is_set() is False
        counters = (
            sch._get_global_gate().active,
            sch._get_provider_gate(provider).active,
        )
        release.set()
        await _drain_background_tasks()
        return result, counters

    try:
        result, counters = asyncio.run(scenario())
    finally:
        release.set()
        st.model_cache.pop(key, None)

    assert result.get("success") is True
    assert counters == (0, 0), "run_test held a gate for the push dispatch budget"
    assert len(calls) == 1


# ── Notification dispatch makes no blocking read on the loop ───────────────


def test_status_notification_does_not_read_subscribers_on_the_loop(
        notif_env, monkeypatch):
    """The INFO line's ``push_subs=`` count was a blocking SQLite read.

    The count existed only for one log field, and a cold subscriber cache turned
    it into a 51 ms file read on the scheduler loop. The fan-out re-reads the
    same snapshot on its dispatch thread and logs sent/skipped/failed there, so
    the loop must make no such call at all.
    """
    from backend import db_push

    loop_thread = threading.main_thread()
    calls = []

    def all_push_subs():
        calls.append(threading.current_thread().name)
        if threading.current_thread() is loop_thread:
            raise AssertionError("all_push_subs ran on the event-loop thread")
        return []

    monkeypatch.setattr(db_push, "all_push_subs", all_push_subs)
    monkeypatch.setattr(push_service, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    monkeypatch.setattr(st, "webpush", lambda *a, **k: True, raising=False)
    push_service.invalidate_push_subs_cache()
    key = "Notify::loop"
    st.model_cache[key] = make_cache_entry(status="error")

    async def scenario():
        await asyncio.wait_for(notifications.notify_status_change(key, "offline"), 5)
        await _drain_background_tasks()

    try:
        asyncio.run(scenario())
    finally:
        st.model_cache.pop(key, None)

    assert [entry["event_type"] for entry in notifications._notif_history] == ["offline"], (
        "the notification never reached the history channel")
    assert calls, "the push fan-out never read the subscriber snapshot"
    assert set(calls) == {calls[0]} and calls[0] != loop_thread.name, (
        f"the subscriber snapshot was read on the loop: {calls}")


# ── A pool rebuild retires, never cancels, live work ──────────────────────


def test_push_pool_shutdown_is_terminal(monkeypatch):
    """A submission after shutdown must raise, not revive the holder.

    ``shutdown_push_executor`` is the only intentional cancel path, and the
    holder rebuilt a pool whenever the slot was empty - so any late submit
    silently restarted a non-daemon pool after the process began shutting down.
    """
    pools = push_service._PushPools()
    reload_config()
    assert pools.submit(lambda: "ok").result() == "ok"

    pools.shutdown()
    assert pools._pools["delivery"][0] is None
    with pytest.raises(RuntimeError, match="push pools are shut down"):
        pools.submit(lambda: "ok")
    assert pools._pools["delivery"][0] is None, "the late submit recreated the pool"

    pools.shutdown()  # idempotent: a second shutdown is a no-op


@pytest.mark.real_push_pools
def test_the_process_global_push_pool_can_be_closed():
    """Close the real module-global holder, exactly like ``main._shutdown``."""
    push_service.shutdown_push_executor()
    assert push_service._push_pools._closed is True


REGISTRY_PROBE = "R12::isolation-probe"
REGISTRY_MUTATED_NAME = "__r12_registry_restore_probe__"


def test_the_shared_state_fixture_sees_a_registry_mutation():
    """First half of the registry-isolation pair; the next test asserts its absence.

    ``test_db_integrity.py`` appends probe models to the process registry and
    the old fixture restored only the caches, so the entry survived into the
    next module. Here the append and an entry-content rewrite must be undone
    before the partner test runs.
    """
    from backend import state as st

    reload_config()
    st.model_registry.append(
        {"id": REGISTRY_PROBE, "provider": "R12", "model_id": "isolation-probe",
         "name": REGISTRY_MUTATED_NAME})
    st.model_registry[0]["name"] = REGISTRY_MUTATED_NAME
    assert any(entry["id"] == REGISTRY_PROBE for entry in st.model_registry)


def test_the_shared_state_fixture_restored_the_registry():
    """Second half: membership and entry content are back to the pre-test snapshot."""
    from backend import state as st

    leaked = [entry["id"] for entry in st.model_registry if entry["id"] == REGISTRY_PROBE]
    mutated = [entry["id"] for entry in st.model_registry
               if entry.get("name") == REGISTRY_MUTATED_NAME]
    assert not leaked and not mutated, (
        "the registry leaked between tests "
        f"(appended={leaked}, rewritten={mutated}); restore membership and "
        "entry content around every test")


@pytest.mark.real_push_pools
def test_a_later_test_starts_with_a_usable_push_pool():
    """The isolation fixture must replace the closed process-global holder.

    Fails without it: ``_push_pools`` is still the terminal holder the previous
    test closed, so every submit raises ``push pools are shut down``.
    """
    reload_config()
    assert push_service._push_pools._closed is False, (
        "a test inherited the terminal pool holder a shutdown closed")
    assert push_service._push_pools.submit(lambda: "ok").result() == "ok"


def test_concurrency_rebuild_does_not_cancel_a_live_fanout(monkeypatch, caplog):
    """A hot reload of ``dispatch_concurrency`` must only affect new fan-outs.

    The old getter shut the previous delivery pool down with
    ``cancel_futures=True`` from inside an unrelated fan-out: queued deliveries
    were cancelled, the fan-out waited out the whole budget and logged them
    unfinished, and a later submit could raise "cannot schedule new futures".
    """
    import logging

    reload_config()
    monkeypatch.setattr(push_service, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_service, "should_notify",
                        lambda prefs, event_type, model_key, degradation=None: True)
    monkeypatch.setattr(push_service, "log_push_error", lambda *a, **k: None)
    local = threading.local()
    delivered = {}
    lock = threading.Lock()

    def subscriber_count():
        label, count = local.label
        return [{"endpoint": f"https://push.example/{label}/{i}", "keys": {}} for i in range(count)]

    def deliver(subscription_info, **kwargs):
        label = subscription_info["endpoint"].split("/")[-2]
        time.sleep(0.05)
        with lock:
            delivered.setdefault(label, []).append(subscription_info["endpoint"])
        return True

    monkeypatch.setattr(push_service, "push_subscribers", subscriber_count)
    monkeypatch.setattr(st, "webpush", deliver, raising=False)

    def fanout(label, count):
        local.label = (label, count)
        started = time.monotonic()
        push_service._send_push_sync(
            "title", "body", tag="tag", event_type="offline", model_key="P::m")
        return time.monotonic() - started, len(delivered.get(label, []))

    monkeypatch.setattr(st.c, "notif_push_dispatch_concurrency", 4)
    monkeypatch.setattr(st.c, "notif_push_dispatch_timeout", 2.0)
    out_a, out_b = {}, {}

    try:
        with caplog.at_level(logging.WARNING, logger="modelwatcher"):
            thread_a = threading.Thread(target=lambda: out_a.update(
                {"a": fanout("a", 12)}), name="fanout-a")
            thread_a.start()
            deadline = time.monotonic() + 5
            while not delivered.get("a") and time.monotonic() < deadline:
                time.sleep(0.005)
            assert delivered.get("a"), "the first fan-out never started"
            # Hot reload while A is still delivering; a second fan-out starts.
            st.c.notif_push_dispatch_concurrency = 2
            thread_b = threading.Thread(target=lambda: out_b.update(
                {"b": fanout("b", 4)}), name="fanout-b")
            thread_b.start()
            thread_a.join(10)
            thread_b.join(10)
    finally:
        push_service.shutdown_push_executor()

    elapsed_a, count_a = out_a["a"]
    _elapsed_b, count_b = out_b["b"]
    assert count_a == 12, "the rebuild cancelled queued deliveries of a live fan-out"
    assert elapsed_a < 1.5, f"the fan-out stalled out the budget ({elapsed_a:.2f}s)"
    assert count_b == 4
    assert "unfinished" not in caplog.text, "the fan-out reported unfinished futures"
    assert "budget" not in caplog.text, "the fan-out exhausted its dispatch budget"


def test_dispatch_pool_rebuild_runs_queued_notifications(monkeypatch):
    """One-worker dispatch pool: queued work must survive a resize.

    The rebuild used to shut the old pool down with ``cancel_futures=True``, so
    the second notification was cancelled before it ever ran.
    """
    reload_config()
    monkeypatch.setattr(st.c, "notif_push_dispatch_concurrency", 1)
    gate = threading.Event()
    order = []

    def first():
        gate.wait(5)
        order.append("first")

    def second():
        order.append("second")

    async def scenario():
        loop = asyncio.get_running_loop()
        f1 = push_service._push_pools.run_in_executor(loop, first)
        await asyncio.sleep(0.05)  # first occupies the only worker
        f2 = push_service._push_pools.run_in_executor(loop, second)
        await asyncio.sleep(0.05)  # second is queued behind it
        st.c.notif_push_dispatch_concurrency = 2
        await push_service._push_pools.run_in_executor(loop, lambda: None)
        gate.set()
        await asyncio.wait_for(asyncio.gather(f1, f2), 5)
        return f1.cancelled(), f2.cancelled()

    try:
        cancelled = asyncio.run(scenario())
    finally:
        gate.set()
        push_service.shutdown_push_executor()

    assert order == ["first", "second"], "the rebuild cancelled queued dispatch work"
    assert cancelled == (False, False)


def test_notification_ids_are_unique_across_process_boots():
    """Ids are read-state keys, so a restart must not reuse one a client saw.

    Regression: the counter restarted at 1 in every process, so a new ``n1``
    could be suppressed as already read by the previous process and a push
    delivered while a tab was closed could be missed from the history merge.
    """
    first = {notifications._next_notification_id() for _ in range(32)}
    assert len(first) == 32, "the in-process counter repeated an id"
    for nid in first:
        assert isinstance(nid, str)
        assert nid.startswith("n")
        assert len(nid) <= 64, f"notification id is unbounded: {nid!r}"

    reloaded = importlib.reload(notifications)
    second = {reloaded._next_notification_id() for _ in range(32)}
    assert len(second) == 32, "the reloaded counter repeated an id"
    assert first.isdisjoint(second), "a notification id survived a process boot"


# ── The status cooldown governs status events only ─────────────────────────


_METRIC_SEED = [
    {"success": True, "test_type": "benchmark", "tps": 90.0, "ttft_ms": 500.0},
    {"success": True, "test_type": "benchmark", "tps": 20.0, "ttft_ms": 4000.0},
]


@pytest.fixture
def cooldown_env(notif_env, monkeypatch):
    """A notification world with both cooldowns active and delivery isolated."""
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 120)
    monkeypatch.setattr(st.c, "notif_metric_cooldown_seconds", 0)
    monkeypatch.setattr(notifications, "_STATUS_NOTIF_COOLDOWN", {})
    monkeypatch.setattr(notifications, "_METRIC_NOTIF_COOLDOWN", {})
    # The gate is what these tests exercise; delivery is covered separately.
    monkeypatch.setattr(notifications, "_dispatch_push", lambda *a, **k: None)
    return notif_env


def _history_count():
    return len(notifications._notif_history)


def test_metric_events_do_not_arm_or_consult_the_status_cooldown(cooldown_env):
    """A metric initial/recovery must not be throttled as a status change.

    ``notify_status_change`` ran every non-offline event through
    ``_status_cooldown_allows``. A metric recovery here arms the map, so the
    next metric transition inside the window was dropped - and because the
    metric state machine clears ``*_degraded_since`` when it emits a recovery,
    the dropped recovery never fired again.
    """
    key = "Cooldown::metric"
    st.model_cache[key] = make_cache_entry(recent_history=list(_METRIC_SEED))

    initial = notifications.check_tps_degradation(key, 20.0)
    assert initial and initial["event_type"] == "degraded_tps"
    asyncio.run(notifications.notify_status_change(
        key, "degraded_tps", 99.0, degradation=initial))
    first = _history_count()

    st.model_cache[key]["recent_history"].append(
        {"success": True, "test_type": "benchmark", "tps": 90.0, "ttft_ms": 500.0})
    recovery = notifications.check_tps_degradation(key, 90.0)
    assert recovery and recovery["event_type"] == "recovered_tps"
    asyncio.run(notifications.notify_status_change(
        key, "recovered_tps", 99.0, degradation=recovery))
    second = _history_count()

    assert first == 1, "the initial metric alert was dropped"
    assert second == 2, "the metric recovery was lost behind the status cooldown"
    assert key not in notifications._STATUS_NOTIF_COOLDOWN, (
        "a metric event armed the status cooldown")


def test_metric_initial_after_a_status_event_is_not_gated(cooldown_env):
    """A recent *status* event must not suppress a metric degradation alert."""
    key = "Cooldown::after-status"
    st.model_cache[key] = make_cache_entry(recent_history=list(_METRIC_SEED))

    asyncio.run(notifications.notify_status_change(
        key, "recovered", 99.0,
        degradation={"prev_status": "error", "new_status": "online"}))
    before = _history_count()
    assert key in notifications._STATUS_NOTIF_COOLDOWN, (
        "the status event must still arm its own cooldown")
    initial = notifications.check_tps_degradation(key, 20.0)
    asyncio.run(notifications.notify_status_change(
        key, "degraded_tps", 0.0, degradation=initial))
    after = _history_count()

    assert after == before + 1, "a status cooldown swallowed a metric degradation"


def test_rapid_status_flap_is_still_throttled(cooldown_env):
    """Only status events may be throttled by the status cooldown."""
    key = "Cooldown::flap"
    for _ in range(2):
        asyncio.run(notifications.notify_status_change(
            key, "recovered", 99.0,
            degradation={"prev_status": "error", "new_status": "online"}))
    assert _history_count() == 1, "the second status flap bypassed the status cooldown"


def test_offline_still_bypasses_the_status_cooldown(cooldown_env):
    """Offline is not part of the throttled status family by design."""
    key = "Cooldown::offline"
    for _ in range(2):
        asyncio.run(notifications.notify_status_change(
            key, "offline", 0.0,
            degradation={"prev_status": "online", "new_status": "error"}))
    assert _history_count() == 2, "offline was throttled by the status cooldown"


# ── A recovery into degraded is worded as such, not "Recovered" ────────────


def _subscriber(**overrides) -> dict:
    prefs = {"enabled": True, "recovered": True, "recovered_offline": True,
             "providers": [],
             "enabled_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                         time.gmtime(time.time() - 86400))}
    prefs.update(overrides)
    return prefs


def test_recovery_into_degraded_is_titled_partially_recovered(
        notif_env, monkeypatch):
    """error→degraded was titled "Recovered" while its body said Degraded.

    ``event_type``/delivery stay ``recovered_offline`` (the ``recovered``
    parent, the subscriber toggle, and grounding keep their meaning); the
    title and the in-app type chip say "Partially Recovered" through the
    server-owned ``display_type``.
    """
    key = "Notify::partial-recovery"
    monkeypatch.setattr(db, "write_batcher", None)
    monkeypatch.setattr(sch, "broadcast_batcher", None)
    monkeypatch.setattr(notifications, "_dispatch_push", lambda *a, **k: None)
    ts = time.time()
    st.model_cache[key] = make_cache_entry(
        status="error", degraded_since=ts - 600)
    record = {
        "test_type": "benchmark", "available": True, "success": True,
        "degraded": True, "degraded_reason": "critical_tier",
        "critical_metrics": ["tps"], "tps": 5.0, "ttft_ms": 9000.0,
        "stall_count": 20, "ts_epoch": ts,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
    }

    async def scenario():
        uptime, changed, prev_status, degraded_since = await db.record_result_async(
            key, dict(record), True, st.model_cache)
        assert (changed, prev_status) == ("recovered", "error")
        await sch._broadcast_result(
            key, dict(record), uptime, changed, prev_status, degraded_since)

    try:
        asyncio.run(scenario())
        entry = notifications._notif_history[-1]
    finally:
        st.model_cache.pop(key, None)

    assert entry["event_type"] == "recovered_offline", entry
    assert entry["display_type"] == "partially_recovered", entry
    assert entry["message"].endswith("Partially Recovered"), entry["message"]
    assert "Current: Degraded" in entry["body"], entry["body"]

    degradation = {"degraded_since": ts - 600, "prev_status": "error",
                   "new_status": "degraded", "prev_tier": 3,
                   "current_tier": 1, "degraded_tier": 2}
    parent_off = _subscriber(recovered=False)
    for split in ("recovered_offline", "recovered_degraded", "partially_recovered"):
        parent_off.pop(split, None)
    assert push_service.should_notify(
        _subscriber(), "recovered_offline", key, degradation)
    assert not push_service.should_notify(
        parent_off, "recovered_offline", key, degradation), (
            "the coarse recovered toggle no longer gates the split event")
    assert not push_service.should_notify(
        _subscriber(recovered=True, recovered_offline=False),
        "recovered_offline", key, degradation), (
            "an explicit recovered_offline:false no longer gates the split event")

    notifications._notif_history.clear()
    monkeypatch.setitem(st.c.notif_events, "recovered", False)
    asyncio.run(notifications.notify_status_change(
        key, "partially_recovered", 50.0, degradation=degradation))
    assert not notifications._notif_history, (
        "config recovered:false no longer suppresses the split recovery")


# ── Webhook event toggles inherit the parent recovery key ─────────────────


def _drain_webhooks(monkeypatch, event_type, events):
    calls = []

    async def fake_send(webhook_cfg, payload):
        calls.append(payload)

    monkeypatch.setattr(notifications, "send_webhook", fake_send)
    monkeypatch.setattr(st.c, "notif_webhooks", [{
        "name": "w", "url": "https://example.invalid/hook", "events": events,
    }])

    async def scenario():
        notifications._dispatch_webhooks(
            event_type, "P::m", "P", "m", None,
            {"prev_status": "online", "new_status": "degraded"})
        pending = [task for task in st._background_tasks if not task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(scenario())
    return calls


@pytest.mark.parametrize("event_type,events,expected", [
    ("recovered_offline", {"recovered": False}, 0),
    ("recovered_degraded", {"recovered": False}, 0),
    ("partially_recovered", {"recovered": False}, 0),
    ("recovered_offline", {"recovered": False, "recovered_offline": True}, 1),
    ("recovered_degraded", {"recovered": False, "recovered_degraded": True}, 1),
    ("partially_recovered", {"recovered": False, "recovered_degraded": True}, 1),
    ("recovered_offline", {"recovered": True, "recovered_offline": False}, 0),
    ("recovered_degraded", {"recovered": True, "recovered_degraded": False}, 0),
    ("partially_recovered", {"recovered": True, "recovered_degraded": False}, 0),
    ("offline", {"recovered": False, "offline": True}, 1),
    ("offline", {"recovered": False, "offline": False}, 0),
])
def test_webhook_event_toggle_inherits_the_recovery_parent(
        notif_env, monkeypatch, event_type, events, expected):
    """``events.get(event_type, True)`` defaulted an unconfigured split to True.

    A webhook configured with the coarse ``recovered: false`` still received
    every split recovery. The split key wins when configured; otherwise the
    event inherits its parent.
    """
    assert len(_drain_webhooks(monkeypatch, event_type, events)) == expected
