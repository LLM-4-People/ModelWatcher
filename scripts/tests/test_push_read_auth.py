"""S3-R31-3: push reads require the subscription auth proof.

``POST /api/push/subscribe`` accepts any ``client_id`` and inserts a row. The
history filter and ``/api/push/validate`` used to elect the newest row for that
client_id, so a guessed id plus an attacker row could mute history and keep
validate true (existing-row prefs; no-row created_at scope). The reads now take
the subscription's auth secret in ``X-Push-Auth`` and only a row matching
``(client_id, auth)`` supplies prefs, scope, or a true answer.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture
from starlette.requests import Request

import backend.db_push as db_push
import backend.http_utils as http_utils
import backend.notifications as notifications
import backend.push_routes as push_routes
from backend.config import reload_config
from backend.schemas import PushKeys, PushSubscribeBody

MODEL_KEY = "OpenAI::gpt-test"

VICTIM_AUTH = base64.urlsafe_b64encode(b"victim-secret-01").decode().rstrip("=")
ATTACKER_AUTH = base64.urlsafe_b64encode(b"attack-secret-01").decode().rstrip("=")
SECOND_AUTH = base64.urlsafe_b64encode(b"second-secret-01").decode().rstrip("=")
WRONG_AUTH = base64.urlsafe_b64encode(b"wrong--secret-01").decode().rstrip("=")

# The standard P-256 generator point: the route requires an uncompressed point.
P256DH = base64.urlsafe_b64encode(bytes.fromhex(
    "04"
    "6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"
    "4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"
)).decode().rstrip("=")


def _request(path: str, headers: dict[str, str] | None = None) -> Request:
    raw = [(name.lower().encode(), value.encode())
           for name, value in (headers or {}).items()]
    return Request({
        "type": "http", "method": "GET", "path": path, "headers": raw,
        "query_string": b"", "client": ("127.0.0.1", 1234),
    })


def _subscribe(endpoint: str, client_id: str, auth: str, prefs: dict | None):
    body = PushSubscribeBody(
        endpoint=endpoint,
        keys=PushKeys(p256dh=P256DH, auth=auth),
        client_id=client_id,
        prefs=prefs,
    )
    return asyncio.run(push_routes.handle_push_subscribe(
        _request("/api/push/subscribe"), body))


def _history_entry(identifier: str, timestamp: float) -> dict:
    from datetime import UTC, datetime

    return {
        "id": identifier,
        "timestamp": datetime.fromtimestamp(timestamp, tz=UTC).isoformat(),
        "model_key": MODEL_KEY,
        "event_type": "offline",
        "message": "m",
        "body": "b",
    }


def _payload(client_id: str, auth: str | None) -> dict:
    return notifications.build_notifications_payload(
        client_id=client_id, auth=auth)


def _validate(client_id: str, auth: str | None):
    headers = {"X-Push-Auth": auth} if auth is not None else None
    return asyncio.run(push_routes.handle_push_validate(
        _request("/api/push/validate", headers), client_id))


@pytest.fixture
def push_world(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(push_routes, "push_available", True)
    for name in ("_subscribe_times", "_unsubscribe_times", "_prefs_update_times"):
        monkeypatch.setattr(push_routes, name, {})
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_source", 100, raising=False)
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 100)
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_client", 5)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_subscribe", 1000)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_validate", 1000)
    notifications._notif_history.clear()
    return fresh_db


def _endpoint(tag: str) -> str:
    return f"https://fcm.googleapis.com/fcm/send/{tag}"


def test_an_unproven_row_cannot_mute_history_or_validate(push_world):
    now = time.time()
    victim = _endpoint("victim")
    attacker = _endpoint("attacker")
    assert _subscribe(victim, "c_victim", VICTIM_AUTH,
                      {"enabled": True, "offline": True}).status_code == 200
    attacker_response = _subscribe(attacker, "c_victim", ATTACKER_AUTH,
                                   {"enabled": False})
    assert attacker_response.status_code == 200, attacker_response.body
    # The attacker's row is now the newest row, but it is not an authority.
    assert db_push.get_push_sub_by_client("c_victim")["endpoint"] == attacker

    notifications._notif_history.append(_history_entry("n1", now + 1))

    assert [n["id"] for n in _payload("c_victim", VICTIM_AUTH)["history"]] == ["n1"], (
        "the proven victim prefs were hijacked by an attacker row")
    assert [n["id"] for n in _payload("c_victim", None)["history"]] == ["n1"], (
        "a guessed client_id without proof filtered history")
    assert _payload("c_victim", ATTACKER_AUTH)["history"] == [], (
        "the attacker's own proof must govern only its own row")

    assert _validate("c_victim", None) == {"valid": False}
    assert _validate("c_victim", WRONG_AUTH) == {"valid": False}
    assert _validate("c_victim", VICTIM_AUTH) == {"valid": True}
    assert _validate("c_victim", ATTACKER_AUTH) == {"valid": True}


def test_a_first_attacker_row_cannot_scope_history_for_a_client_with_no_row(push_world):
    now = time.time()
    notifications._notif_history.append(_history_entry("n_before", now - 60))

    assert _subscribe(_endpoint("first"), "c_new", ATTACKER_AUTH,
                      {"enabled": True, "offline": True}).status_code == 200

    assert [n["id"] for n in _payload("c_new", None)["history"]] == ["n_before"], (
        "an unproven first row muted history with its created_at")
    assert _payload("c_new", WRONG_AUTH)["history"], (
        "a wrong auth must not borrow the attacker row's scope")
    assert _payload("c_new", ATTACKER_AUTH)["history"] == [], (
        "the proven row's own created_at must scope its own history")
    assert _validate("c_new", None) == {"valid": False}
    assert _validate("c_new", ATTACKER_AUTH) == {"valid": True}


def test_a_second_device_proves_its_own_row_instead_of_electing_over_the_first(push_world):
    now = time.time()
    first = _endpoint("first-device")
    second = _endpoint("second-device")
    assert _subscribe(first, "c_multi", VICTIM_AUTH,
                      {"enabled": False}).status_code == 200
    notifications._notif_history.append(_history_entry("n1", now + 1))
    assert _subscribe(second, "c_multi", SECOND_AUTH,
                      {"enabled": True, "offline": True}).status_code == 200

    assert _payload("c_multi", VICTIM_AUTH)["history"] == [], (
        "the second device elected its permissive prefs over the first")
    assert [n["id"] for n in _payload("c_multi", SECOND_AUTH)["history"]] == ["n1"]
    assert _validate("c_multi", VICTIM_AUTH) == {"valid": True}
    assert _validate("c_multi", SECOND_AUTH) == {"valid": True}
    assert _validate("c_multi", None) == {"valid": False}


def test_a_rotated_resubscribe_with_the_same_auth_updates_in_place(push_world):
    endpoint = _endpoint("rotate")
    assert _subscribe(endpoint, "c_rotate", VICTIM_AUTH,
                      {"enabled": False}).status_code == 200
    assert _subscribe(endpoint, "c_rotate", VICTIM_AUTH,
                      {"enabled": True, "offline": True}).status_code == 200

    rows = [row for row in db_push.all_push_subs() if row["client_id"] == "c_rotate"]
    assert len(rows) == 1, "the same-auth resubscribe duplicated its row"
    assert rows[0]["prefs"]["enabled"] is True, "the resubscribe did not update prefs"
    notifications._notif_history.append(_history_entry("n1", time.time() + 1))
    assert [n["id"] for n in _payload("c_rotate", VICTIM_AUTH)["history"]] == ["n1"]


def test_no_row_or_no_proof_has_no_push_authority(push_world):
    notifications._notif_history.append(_history_entry("n1", time.time()))

    assert _payload("c_missing", None)["history"]
    assert _payload("c_missing", WRONG_AUTH)["history"]
    assert _validate("c_missing", None) == {"valid": False}
    assert _validate("c_missing", WRONG_AUTH) == {"valid": False}
    assert db_push.get_push_authority("c_missing", VICTIM_AUTH) == (None, None)
    assert db_push.get_push_authority("c_missing", "") == (None, None)
    assert db_push.get_push_authority("c_missing", "not base64!") == (None, None)


def test_the_http_routes_read_the_x_push_auth_header(push_world, caplog):
    from backend.routes import get_notifications

    assert _subscribe(_endpoint("victim"), "c_victim", VICTIM_AUTH,
                      {"enabled": False}).status_code == 200
    notifications._notif_history.append(_history_entry("n1", time.time() + 1))

    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        without = json.loads(get_notifications(
            _request("/api/notifications"), client_id="c_victim").body)
        with_proof = json.loads(get_notifications(
            _request("/api/notifications", {"X-Push-Auth": VICTIM_AUTH}),
            client_id="c_victim").body)
        assert [n["id"] for n in without["history"]] == ["n1"], (
            "the route filtered history without an ownership proof")
        assert with_proof["history"] == [], (
            "the route ignored X-Push-Auth and did not apply the proven prefs")

        assert _validate("c_victim", None) == {"valid": False}
        assert _validate("c_victim", VICTIM_AUTH) == {"valid": True}
    assert all(VICTIM_AUTH not in record.getMessage() for record in caplog.records), \
        "the subscription auth secret was logged"


def test_the_auth_proof_uses_a_constant_time_comparison(push_world, monkeypatch):
    from backend import validation

    assert _subscribe(_endpoint("victim"), "c_victim", VICTIM_AUTH,
                      {"enabled": True}).status_code == 200
    real = validation.hmac.compare_digest
    calls: list[tuple[str, str]] = []

    def spy(left, right):
        calls.append((left, right))
        return real(left, right)

    monkeypatch.setattr(validation.hmac, "compare_digest", spy)
    assert db_push.get_push_authority("c_victim", VICTIM_AUTH)[0] is not None
    assert db_push.get_push_authority("c_victim", WRONG_AUTH)[0] is None
    assert len(calls) == 2, "both the match and the miss must compare in constant time"
