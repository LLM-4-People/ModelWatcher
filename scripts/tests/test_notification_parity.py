"""Every delivery channel must select the same subscriber for one event.

Push, the WebSocket filter, and the in-app history are three views of one
subscriber preference set. Each used to make its own decision:

* push derived a recovery-grounding anchor from the row's ``created_at`` while
  history (and WS) had no anchor at all (NOTIF-05);
* a naive ``enabled_at`` was read in the server's local timezone by the
  subscriber filter but as UTC by the history parser (NOTIF-06);
* a split recovery or a metric recovery could be dropped by the *status*
  cooldown, which is not its gate (NOTIF-01);
* a webhook ignored a parent ``recovered: false`` for split events (NOTIF-02);
* a transient push failure deleted a live subscription (NOTIF-03);
* history scope and prefs could come from an arbitrary row of a multi-row
  client (NOTIF-04).

The table-driven test below is the contract: for a pref matrix x every event
type, the three channels must answer identically. The targeted tests pin the
absolute outcomes that prevent a vacuously-equal matrix.
"""
from __future__ import annotations

import asyncio
import base64
import os
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest

import backend.db_push as db_push
import backend.notifications as notifications
import backend.push_service as push_service
import backend.state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.websocket import ws_mgr

NOW = time.time()
MODEL_KEY = "Parity::m"
# The auth proof is a 16-byte subscription secret; this placeholder still has
# to be a valid canonical spelling for the authority read to prove the row.
PARITY_AUTH = base64.urlsafe_b64encode(b"parity-secret-01").decode().rstrip("=")

EVENTS = (
    "offline",
    "recovered",
    "recovered_offline",
    "recovered_degraded",
    "partially_recovered",
    "degraded",
    "degraded_tps",
    "recovered_tps",
    "degraded_ttft",
    "recovered_ttft",
    "provider_changed",
    "model_changed",
)

_RECOVERY_EVENTS = {
    "recovered",
    "recovered_offline",
    "recovered_degraded",
    "partially_recovered",
    "recovered_tps",
    "recovered_ttft",
}
_METRIC_DEGRADED = {"degraded_tps", "degraded_ttft"}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def _event_degradation(event_type: str) -> dict:
    if event_type in _RECOVERY_EVENTS:
        return {"degraded_since": NOW - 7200, "prev_tier": 3, "current_tier": 1,
                "degraded_tier": 2}
    if event_type in _METRIC_DEGRADED:
        return {"degraded_since": NOW - 7200, "prev_tier": 0, "current_tier": 3,
                "degraded_tier": 2}
    return {"degraded_since": NOW - 7200, "prev_status": "online",
            "new_status": "error"}


def _prefs(**overrides) -> dict:
    prefs = {
        "enabled": True,
        "offline": True,
        "recovered": True,
        "recovered_offline": True,
        "recovered_degraded": True,
        "degraded": True,
        "degraded_tps": True,
        "recovered_tps": True,
        "degraded_ttft": True,
        "recovered_ttft": True,
        "provider_changed": True,
        "model_changed": True,
        "providers": [],
        "enabled_at": _iso(NOW - 86400),
    }
    prefs.update(overrides)
    return prefs


# (label, prefs, created_at, degradation override)
MATRIX = (
    ("baseline", _prefs(), NOW - 7200, None),
    ("master off", _prefs(enabled=False), NOW - 7200, None),
    ("offline off", _prefs(offline=False), NOW - 7200, None),
    ("recovered parent off", _prefs(recovered=False), NOW - 7200, None),
    ("recovered_offline off", _prefs(recovered_offline=False), NOW - 7200, None),
    ("recovered_degraded off", _prefs(recovered_degraded=False), NOW - 7200, None),
    ("degraded parent off", _prefs(degraded=False), NOW - 7200, None),
    ("degraded_tps off", _prefs(degraded_tps=False), NOW - 7200, None),
    ("recovered_tps off", _prefs(recovered_tps=False), NOW - 7200, None),
    ("degraded_ttft off", _prefs(degraded_ttft=False), NOW - 7200, None),
    ("recovered_ttft off", _prefs(recovered_ttft=False), NOW - 7200, None),
    ("provider_changed off", _prefs(provider_changed=False), NOW - 7200, None),
    ("model_changed off", _prefs(model_changed=False), NOW - 7200, None),
    ("provider allow one match", _prefs(providers=["Parity"]), NOW - 7200, None),
    ("provider allow one mismatch", _prefs(providers=["Other"]), NOW - 7200, None),
    ("provider allow many unknown", _prefs(providers=["A", "B"]), NOW - 7200, None),
    # Out-of-window outage with no stored anchor: the outage began before the
    # subscriber existed, so every channel must ground the recovery out.
    ("enabled_at absent, out of window", _prefs(enabled_at=None), NOW - 500,
     {"degraded_since": NOW - 1000}),
    ("enabled_at future", _prefs(enabled_at=_iso(NOW + 3600)), NOW - 7200, None),
    ("enabled_at naive", _prefs(
        enabled_at=datetime.fromtimestamp(NOW - 86400, UTC).replace(tzinfo=None).isoformat()),
     NOW - 7200, None),
    ("tier 2 degraded current 0", _prefs(degraded_tps_tier=2, degraded_ttft_tier=2),
     NOW - 7200, {"current_tier": 0}),
    ("tier 2 degraded current 2", _prefs(degraded_tps_tier=2, degraded_ttft_tier=2),
     NOW - 7200, {"current_tier": 2}),
    ("tier 4 degraded current 3", _prefs(degraded_tps_tier=4, degraded_ttft_tier=4),
     NOW - 7200, {"current_tier": 3}),
    ("tier 4 degraded current 4", _prefs(degraded_tps_tier=4, degraded_ttft_tier=4),
     NOW - 7200, {"current_tier": 4}),
)


class _FakeWS:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(text)


@pytest.fixture
def world(fresh_db, monkeypatch):
    """One isolated notification world; no real push, webhook, or WS."""
    reload_config()
    monkeypatch.setattr(st, "_background_tasks", set())
    monkeypatch.setattr(st.c, "notif_enabled", True)
    monkeypatch.setattr(st.c, "notif_in_app_enabled", True)
    monkeypatch.setattr(st.c, "notif_in_app_history_size", 50)
    monkeypatch.setattr(st.c, "notif_in_app_api_response_cap", 50)
    monkeypatch.setattr(st.c, "notif_in_app_retention_days", 30)
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 0)
    monkeypatch.setattr(st.c, "notif_metric_cooldown_seconds", 0)
    monkeypatch.setattr(st.c, "notif_events", {
        "offline": True, "recovered": True, "degraded": True,
        "degraded_tps": True, "recovered_tps": True,
        "degraded_ttft": True, "recovered_ttft": True,
        "provider_changed": True, "model_changed": True,
    })
    monkeypatch.setattr(st.c, "notif_webhooks", [])
    monkeypatch.setattr(st.c, "notif_push_dispatch_concurrency", 2)
    monkeypatch.setattr(st.c, "notif_push_dispatch_timeout", 5.0)
    monkeypatch.setattr(notifications, "_notif_history", type(notifications._notif_history)())
    monkeypatch.setattr(notifications, "_STATUS_NOTIF_COOLDOWN", {})
    monkeypatch.setattr(notifications, "_METRIC_NOTIF_COOLDOWN", {})
    monkeypatch.setattr(push_service, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    return fresh_db


# ── The three real channel paths ────────────────────────────────────────────


def _push_decision(monkeypatch, prefs, created_at, event_type, degradation) -> bool:
    sent = []
    sub = {
        "endpoint": "https://push.example/parity",
        "keys": {"p256dh": "x", "auth": "y"},
        "prefs": prefs,
        "created_at": created_at,
    }

    def fake_webpush(**kwargs):
        sent.append(kwargs["subscription_info"]["endpoint"])

    monkeypatch.setattr(push_service, "push_subscribers", lambda: [sub])
    monkeypatch.setattr(st, "webpush", fake_webpush, raising=False)
    asyncio.run(push_service.send_push(
        "t", "b", event_type=event_type, model_key=MODEL_KEY,
        degradation=degradation))
    return bool(sent)


def _ws_decision(prefs, event_type, degradation) -> bool:
    ws = _FakeWS()
    ws_mgr.connections = [ws]
    ws_mgr._prefs = {ws: prefs}
    try:
        asyncio.run(ws_mgr.broadcast(
            {"type": "notification"},
            filter_fn=lambda p: push_service.should_notify(
                p, event_type, MODEL_KEY, degradation)))
    finally:
        ws_mgr.connections = []
        ws_mgr._prefs = {}
    return bool(ws.sent)


def _history_decision(prefs, created_at, event_type, degradation, client_id) -> bool:
    db_push.upsert_push_sub(
        f"https://push.example/{client_id}", "p", PARITY_AUTH, client_id, prefs,
        created_at, created_at)
    notifications._notif_history.clear()
    entry = {
        "id": "n1",
        "timestamp": datetime.now(UTC).isoformat(),
        "model_key": MODEL_KEY,
        "event_type": event_type,
        "message": "m",
        "body": "b",
    }
    for key, value in (degradation or {}).items():
        if key != "event_type" and value is not None:
            entry[key] = value
    notifications._notif_history.append(entry)
    payload = notifications.build_notifications_payload(client_id=client_id, auth=PARITY_AUTH)
    return bool(payload["history"])


def _three_channels(monkeypatch, prefs, created_at, event_type, degradation,
                    client_id):
    return (
        _push_decision(monkeypatch, prefs, created_at, event_type, degradation),
        _ws_decision(prefs, event_type, degradation),
        _history_decision(prefs, created_at, event_type, degradation, client_id),
    )


async def _drain():
    """Wait for the notification dispatcher's tracked fire-and-forget tasks."""
    pending = [task for task in st._background_tasks if not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ── The parity contract ─────────────────────────────────────────────────────


def test_three_channels_select_the_same_subscribers(world, monkeypatch):
    mismatches = []
    for index, (label, prefs, created_at, override) in enumerate(MATRIX):
        for event_type in EVENTS:
            degradation = {**_event_degradation(event_type), **(override or {})}
            decisions = _three_channels(
                monkeypatch, prefs, created_at, event_type, degradation,
                f"c_parity_{index}_{event_type}")
            if len(set(decisions)) != 1:
                mismatches.append((label, event_type, decisions))
    assert not mismatches, (
        "push/WS/history disagreed for (case, event, (push, ws, history)): "
        f"{mismatches[:12]}")


def test_baseline_delivers_and_the_master_switch_suppresses_every_event(world,
                                                                        monkeypatch):
    """Anchor the matrix: it must not be equal because everything is dropped."""
    baseline = MATRIX[0][1]
    off = MATRIX[1][1]
    for event_type in EVENTS:
        degradation = _event_degradation(event_type)
        assert _three_channels(
            monkeypatch, baseline, NOW - 7200, event_type, degradation,
            f"c_base_{event_type}") == (True, True, True), event_type
        assert _three_channels(
            monkeypatch, off, NOW - 7200, event_type, degradation,
            f"c_off_{event_type}") == (False, False, False), event_type


def test_split_recovery_obeys_a_parent_false_on_every_channel(world, monkeypatch):
    """A parent ``recovered: false`` must suppress all three split events."""
    for event_type in ("recovered_offline", "recovered_degraded",
                       "partially_recovered"):
        prefs = _prefs(recovered=False)
        # The split keys are unconfigured here, so each must inherit the parent.
        for split in ("recovered_offline", "recovered_degraded",
                      "partially_recovered"):
            prefs.pop(split, None)
        assert _three_channels(
            monkeypatch, prefs, NOW - 7200, event_type,
            _event_degradation(event_type), f"c_split_{event_type}") == (
                False, False, False), event_type


def test_metric_recovery_within_the_status_cooldown_reaches_every_channel(
        world, monkeypatch):
    """A metric recovery is gated by the metric cooldown, never the status one.

    The status cooldown is armed by a real status event immediately before the
    recovery. Pre-fix the dispatcher dropped it before any channel ran, and the
    metric state machine had already cleared ``tps_degraded_since``, so the
    recovery could never be emitted again.
    """
    key = "Parity::cooldown-recovery"
    anchor = _iso(NOW - 86400)
    prefs = _prefs(enabled_at=anchor)
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 120)
    monkeypatch.setattr(st.c, "notif_in_app_enabled", True)
    st.model_cache[key] = make_cache_entry(recent_history=[
        {"success": True, "test_type": "benchmark", "tps": 90.0, "ttft_ms": 500.0},
        {"success": True, "test_type": "benchmark", "tps": 20.0, "ttft_ms": 4000.0},
    ])
    sent = []
    sub = {"endpoint": "https://push.example/cooldown", "keys": {},
           "prefs": prefs, "created_at": NOW - 86400}
    monkeypatch.setattr(push_service, "push_subscribers", lambda: [sub])
    monkeypatch.setattr(st, "webpush",
                        lambda **kwargs: sent.append(kwargs["subscription_info"]["endpoint"]),
                        raising=False)
    ws = _FakeWS()
    ws_mgr.connections = [ws]
    ws_mgr._prefs = {ws: prefs}
    try:
        async def scenario():
            await notifications.notify_status_change(
                key, "recovered", 99.0,
                degradation={"prev_status": "error", "new_status": "online"})
            await _drain()
            before = (len(notifications._notif_history), len(sent), len(ws.sent))
            initial = notifications.check_tps_degradation(key, 20.0)
            assert initial and initial["event_type"] == "degraded_tps"
            st.model_cache[key]["recent_history"].append(
                {"success": True, "test_type": "benchmark", "tps": 90.0,
                 "ttft_ms": 500.0})
            recovery = notifications.check_tps_degradation(key, 90.0)
            assert recovery and recovery["event_type"] == "recovered_tps"
            await notifications.notify_status_change(
                key, "recovered_tps", 99.0, degradation=recovery)
            await _drain()
            return before, (len(notifications._notif_history), len(sent), len(ws.sent))

        before, after = asyncio.run(scenario())
    finally:
        ws_mgr.connections = []
        ws_mgr._prefs = {}

    assert after == tuple(value + 1 for value in before), (
        f"(history, push, ws) did not each gain the recovery: {before} -> {after}")


def test_metric_initial_after_a_status_event_reaches_every_channel(world,
                                                                   monkeypatch):
    """A recent status event must not gate a metric degradation alert."""
    key = "Parity::cooldown-initial"
    prefs = _prefs(enabled_at=_iso(NOW - 86400))
    monkeypatch.setattr(st.c, "notif_status_cooldown_seconds", 120)
    st.model_cache[key] = make_cache_entry(recent_history=[
        {"success": True, "test_type": "benchmark", "tps": 90.0, "ttft_ms": 500.0},
        {"success": True, "test_type": "benchmark", "tps": 20.0, "ttft_ms": 4000.0},
    ])
    sent = []
    sub = {"endpoint": "https://push.example/cooldown-initial", "keys": {},
           "prefs": prefs, "created_at": NOW - 86400}
    monkeypatch.setattr(push_service, "push_subscribers", lambda: [sub])
    monkeypatch.setattr(st, "webpush",
                        lambda **kwargs: sent.append(kwargs["subscription_info"]["endpoint"]),
                        raising=False)
    ws = _FakeWS()
    ws_mgr.connections = [ws]
    ws_mgr._prefs = {ws: prefs}
    try:
        async def scenario():
            await notifications.notify_status_change(
                key, "recovered", 99.0,
                degradation={"prev_status": "error", "new_status": "online"})
            await _drain()
            before = (len(notifications._notif_history), len(sent), len(ws.sent))
            initial = notifications.check_tps_degradation(key, 20.0)
            assert initial and initial["event_type"] == "degraded_tps"
            await notifications.notify_status_change(
                key, "degraded_tps", 0.0, degradation=initial)
            await _drain()
            return before, (len(notifications._notif_history), len(sent), len(ws.sent))

        before, after = asyncio.run(scenario())
    finally:
        ws_mgr.connections = []
        ws_mgr._prefs = {}

    assert after == tuple(value + 1 for value in before), (
        f"(history, push, ws) did not each gain the degradation: {before} -> {after}")


# ── Webhook is the fourth channel and shares the parent resolution ─────────


@pytest.mark.parametrize("event_type,events,expected", [
    ("recovered_offline", {"recovered": False}, False),
    ("recovered_degraded", {"recovered": False}, False),
    ("partially_recovered", {"recovered": False}, False),
    ("recovered_offline", {"recovered": False, "recovered_offline": True}, True),
    ("recovered_degraded", {"recovered": False, "recovered_degraded": True}, True),
    ("partially_recovered", {"recovered": False, "recovered_degraded": True}, True),
    ("recovered_offline", {"recovered": True, "recovered_offline": False}, False),
    ("recovered_degraded", {"recovered": True, "recovered_degraded": False}, False),
    ("partially_recovered", {"recovered": True, "recovered_degraded": False}, False),
    ("offline", {"recovered": False, "offline": True}, True),
    ("offline", {"recovered": False, "offline": False}, False),
])
def test_webhook_resolves_a_split_event_through_its_parent(
        world, monkeypatch, event_type, events, expected):
    calls = []

    async def fake_send(webhook_cfg, payload):
        calls.append(payload)

    monkeypatch.setattr(notifications, "send_webhook", fake_send)
    monkeypatch.setattr(st.c, "notif_webhooks", [{
        "name": "w", "url": "https://example.invalid/hook", "events": events,
    }])

    async def scenario():
        notifications._dispatch_webhooks(
            event_type, MODEL_KEY, "Parity", "m", None,
            {"prev_status": "online", "new_status": "degraded"})
        pending = [task for task in st._background_tasks if not task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    asyncio.run(scenario())
    assert bool(calls) is expected


# ── NOTIF-03: only a dead status (or local key material) kills a row ───────


class _Resp:
    def __init__(self, status):
        self.status_code = status
        self.text = ""


class _PushError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.response = _Resp(status) if status is not None else None


@pytest.mark.parametrize("status,message,dead", [
    (410, "gone", True),
    (404, "gone", True),
    (403, "gone", True),
    (401, "gone", True),
    (500, "server error", False),
    (500, "invalid p256dh", False),
    (500, "missing keys", False),
    (500, "missing endpoint", False),
    (429, "slow down", False),
    (429, "invalid p256dh", False),
    (429, "missing keys", False),
    (None, "invalid p256dh", True),
    (None, "missing keys", True),
    (None, "missing endpoint", True),
    (None, "boom", False),
])
def test_dead_subscription_is_decided_by_the_response_status(status, message, dead):
    """A 500/429 whose text mentions a key phrase is transient, not dead."""
    assert push_service.is_dead_push_sub(_PushError(message, status)) is dead


@pytest.mark.parametrize("status,message,removed", [
    (410, "gone", True),
    (404, "gone", True),
    (403, "gone", True),
    (401, "gone", True),
    (500, "invalid p256dh", False),
    (500, "missing keys", False),
    (429, "invalid p256dh", False),
    (429, "missing keys", False),
])
def test_transient_delivery_failure_keeps_the_subscription(
        world, monkeypatch, status, message, removed):
    endpoint = f"https://push.example/dead-{status}-{message.replace(' ', '-')}"
    db_push.upsert_push_sub(endpoint, "p", "a", "c_dead", {"enabled": True},
                            1.0, time.time())
    row = db_push.get_push_sub_on_write(endpoint)
    assert row is not None

    def failing_webpush(**kwargs):
        raise _PushError(message, status)

    monkeypatch.setattr(push_service, "push_subscribers", lambda: [row])
    monkeypatch.setattr(st, "webpush", failing_webpush, raising=False)
    # The fan-out discovers the dead endpoint; the coroutine that owns a loop
    # deletes it on the db-owned executor (see push_service.send_push).
    asyncio.run(push_service.send_push("t", "b", event_type="offline",
                                       model_key=MODEL_KEY))
    assert (db_push.get_push_sub_on_write(endpoint) is None) is removed


# ── NOTIF-04: newest row for prefs, first row for history scope ────────────


@pytest.mark.parametrize("old_first", [True, False])
def test_history_scope_is_the_first_subscription_and_prefs_are_the_newest(
        world, old_first):
    """A resubscribe must not hide earlier history, and must govern prefs.

    Two rows are allowed per client. Pre-fix the arbitrary row supplied both
    the scope and the filter; a stale enabled row could show notifications the
    subscriber had already disabled, and a newer row's ``created_at`` could
    hide earlier history.
    """
    now = time.time()
    client_id = f"c_multi_{old_first}"
    old_created = now - 10 * 86400
    notifications._notif_history.clear()
    notifications._notif_history.append({
        "id": "n_old", "timestamp": _iso(now - 3600), "model_key": MODEL_KEY,
        "event_type": "offline", "message": "m", "body": "b",
    })
    rows = [
        ("https://push.example/old", {"enabled": True}, old_created, old_created),
        ("https://push.example/new", {"enabled": False}, now, now),
    ]
    if not old_first:
        rows.reverse()
    for endpoint, prefs, created_at, last_active in rows:
        db_push.upsert_push_sub(endpoint, "p", PARITY_AUTH, client_id, prefs,
                                created_at, last_active)

    newest = db_push.get_push_sub_by_client(client_id)
    assert newest["endpoint"] == "https://push.example/new", (
        "prefs must come from the most recently active row")
    assert db_push.get_push_authority(client_id, PARITY_AUTH)[1] == old_created, (
        "history scope must be the proven key material's first subscription")
    assert notifications.build_notifications_payload(
        client_id=client_id, auth=PARITY_AUTH)["history"] == [], (
        "the newest proven row's disabled prefs must filter history")


def test_a_resubscribe_does_not_hide_earlier_history(world):
    now = time.time()
    client_id = "c_resubscribe"
    old_created = now - 10 * 86400
    notifications._notif_history.clear()
    notifications._notif_history.append({
        "id": "n_mid", "timestamp": _iso(now - 3600), "model_key": MODEL_KEY,
        "event_type": "offline", "message": "m", "body": "b",
    })
    db_push.upsert_push_sub("https://push.example/old", "p", PARITY_AUTH, client_id,
                            {"enabled": True}, old_created, old_created)
    db_push.upsert_push_sub("https://push.example/new", "p", PARITY_AUTH, client_id,
                            {"enabled": True}, now, now)
    payload = notifications.build_notifications_payload(client_id=client_id, auth=PARITY_AUTH)
    assert [entry["id"] for entry in payload["history"]] == ["n_mid"], (
        "a newer row with the same proven auth hid history from before it")


# ── Bounded storage: a new endpoint vs an existing endpoint at the cap ─────


def test_new_endpoint_at_the_cap_is_refused_without_evicting_recent_rows(world):
    """A full table refuses a stranger; it never sacrifices an active row."""
    now = time.time()
    for i in range(3):
        db_push.upsert_push_sub(f"https://push.example/recent-{i}", "p", "a",
                                f"c_recent_{i}", {"enabled": True}, now, now)
    db_push.upsert_push_sub("https://push.example/victim", "p", "a", "c_cap",
                            {"enabled": True}, now, now)
    before = {row["endpoint"] for row in db_push.all_push_subs()}
    status = db_push.upsert_push_sub_bounded(
        "https://push.example/newcomer", "p", "a", "c_new", {"enabled": True},
        now, now, max_per_client=5, max_total=4, retention_days=30)
    assert status == db_push.PUSH_SUBSCRIBE_FULL
    assert {row["endpoint"] for row in db_push.all_push_subs()} == before


def test_existing_endpoint_is_admitted_over_a_lowered_cap_and_updated(world):
    """A re-subscribe is not a new subscriber, and it updates one row."""
    now = time.time()
    for i in range(3):
        db_push.upsert_push_sub(f"https://push.example/recent-{i}", "p", "a",
                                f"c_recent_{i}", {"enabled": True}, now, now)
    endpoint = "https://push.example/victim"
    db_push.upsert_push_sub(endpoint, "old-p", "a", "c_cap",
                            {"enabled": True}, now, now)
    status = db_push.upsert_push_sub_bounded(
        endpoint, "new-p", "b", "c_cap", {"enabled": False}, now + 1, now + 1,
        max_per_client=5, max_total=2, retention_days=30)
    assert status == db_push.PUSH_SUBSCRIBE_OK
    rows = [row for row in db_push.all_push_subs() if row["endpoint"] == endpoint]
    assert len(rows) == 1, "a re-subscribe duplicated the row"
    assert rows[0]["keys"]["p256dh"] == "new-p"
    assert rows[0]["prefs"]["enabled"] is False
    assert rows[0]["created_at"] == now, "a re-subscribe rewrote created_at"
    assert rows[0]["prefs"]["enabled_at"] == _iso(now)


# ── NOTIF-05: the grounding anchor is persisted once, at subscribe ────────


def test_subscribe_persists_enabled_at_from_created_at(world):
    created = NOW - 3600
    db_push.upsert_push_sub("https://push.example/anchor", "p", "a", "c_anchor",
                            {"enabled": True}, created, created)
    stored = db_push.get_push_sub_by_client("c_anchor")
    assert stored["prefs"]["enabled_at"] == _iso(created)

    # A resubscribe keeps the durable created_at (and therefore the anchor).
    db_push.upsert_push_sub("https://push.example/anchor", "p2", "a2", "c_anchor",
                            {"enabled": True}, time.time(), time.time())
    stored = db_push.get_push_sub_by_client("c_anchor")
    assert stored["created_at"] == created
    assert stored["prefs"]["enabled_at"] == _iso(created)


def test_an_explicit_enabled_at_is_preserved_and_bounded_paths_agree(world):
    explicit = "2020-01-01T00:00:00+00:00"
    db_push.upsert_push_sub("https://push.example/explicit", "p", "a", "c_exp",
                            {"enabled": True, "enabled_at": explicit}, 1.0, 1.0)
    assert db_push.get_push_sub_by_client("c_exp")["prefs"]["enabled_at"] == explicit

    created = NOW - 7200
    db_push.upsert_push_sub_bounded(
        "https://push.example/bounded", "p", "a", "c_bnd", {"enabled": True},
        created, created, max_per_client=5, max_total=100, retention_days=30)
    assert db_push.get_push_sub_by_client("c_bnd")["prefs"]["enabled_at"] == _iso(created)


def test_missing_enabled_at_grounds_identically_on_three_channels(world,
                                                                  monkeypatch):
    """The legacy created_at fallback must not be push-only."""
    created = NOW - 500
    degradation = {"degraded_since": NOW - 1000, "prev_tier": 3,
                   "current_tier": 1, "degraded_tier": 2}
    prefs = _prefs()
    prefs.pop("enabled_at")
    assert _three_channels(monkeypatch, prefs, created, "recovered_tps",
                           degradation, "c_legacy_anchor") == (False, False, False)


# ── NOTIF-06: one instant, one parser, one timezone ───────────────────────


def test_enabled_at_spellings_ground_the_same_instant_under_a_foreign_tz(
        world, monkeypatch):
    """Naive means UTC; it must not be read in the server's local timezone."""
    instant = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)
    degradation = {"degraded_since": instant.timestamp() - 1800,
                   "prev_tier": 3, "current_tier": 1, "degraded_tier": 2}
    spellings = [
        instant.isoformat().replace("+00:00", "Z"),
        instant.astimezone(timezone(timedelta(hours=2))).isoformat(),
        instant.replace(tzinfo=None).isoformat(),
    ]
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Berlin"
    time.tzset()
    try:
        decisions = [
            push_service.should_notify(
                _prefs(enabled_at=spelling), "recovered_tps", MODEL_KEY,
                degradation)
            for spelling in spellings
        ]
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()
    assert decisions == [False, False, False], (
        f"one instant produced different grounding decisions: {decisions}")


def test_invalid_instants_still_raise_value_error(world):
    with pytest.raises(ValueError):
        st.parse_instant("not-a-date")
    with pytest.raises(ValueError):
        notifications.build_notifications_payload(since="not-a-date")
