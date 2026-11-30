"""Security boundaries that were bypassed before.

Each test names the failure it prevents: an unauthenticated prefs update that
muted a victim's subscription, an audit history read that materialised every
suites blob, a log line that a client could split, an unbounded stored pref, a
client error body that made the server scan a megabyte of text, and a rate-limit
flood that evicted a victim's bucket.
"""
import asyncio
import base64
import http.server
import inspect
import json
import logging
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import types
import unicodedata
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.testclient import TestClient

import backend.db as db
import backend.db_probe as db_probe
import backend.db_push as db_push
import backend.favicons as favicons
import backend.http_utils as http_utils
import backend.push_routes as push_routes
import backend.push_service as push_service
import backend.state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.schemas import (
    MAX_CLIENT_ERROR_TEXT_LEN,
    PushKeys,
    PushSubscribeBody,
    PushUnsubscribeBody,
    PushUpdatePrefsBody,
)
from backend.security import format_api_error
from backend.state import _PREF_BOOL_KEYS, _PREF_LIST_KEYS, _PREF_STR_KEYS, _PREF_TIER_KEYS

REPO_ROOT = Path(__file__).resolve().parents[2]

ENDPOINT = "https://fcm.googleapis.com/fcm/send/victim-token"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


AUTH = _b64url(b"0123456789abcdef")
WRONG_AUTH = _b64url(b"fedcba9876543210")


def _request(ip: str = "127.0.0.1") -> Request:
    return Request({
        "type": "http",
        "method": "PUT",
        "path": "/api/push/preferences",
        "headers": [],
        "query_string": b"",
        "client": (ip, 1234),
    })


def _update_prefs(client_id=None, auth=None, prefs=None):
    body = PushUpdatePrefsBody(
        prefs=prefs if prefs is not None else {"enabled": False},
        client_id=client_id,
        auth=auth,
    )
    return asyncio.run(push_routes.handle_push_update_prefs(_request(), body))


@pytest.fixture
def push_db(fresh_db, monkeypatch):
    """Isolated rate-limit state plus one subscription the test can mute."""
    reload_config()
    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_routes, "_prefs_update_times", {})
    monkeypatch.setattr(push_routes, "_subscribe_times", {})
    monkeypatch.setattr(push_routes, "_unsubscribe_times", {})
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    db_push.upsert_push_sub(ENDPOINT, "p256dh-placeholder", AUTH, "c_victim",
                            {"enabled": True}, 1.0, 1.0)
    return fresh_db


# ── Push prefs ownership proof ─────────────────────────────────────────────


def test_wrong_auth_cannot_mute_and_matches_unknown_subscription_body(push_db):
    """A guessed client_id must not mute a subscriber, and must not reveal it."""
    wrong = _update_prefs(client_id="c_victim", auth=WRONG_AUTH)
    unknown = _update_prefs(client_id="c_someone_else", auth=AUTH)

    assert wrong.status_code == 200
    assert unknown.status_code == 200
    # Byte-identical: wrong auth and unknown client are indistinguishable.
    assert wrong.body == unknown.body == b'{"ok":true}'
    assert db_push.get_push_sub_by_client("c_victim")["prefs"]["enabled"] is True


def test_missing_or_malformed_auth_with_client_id_is_rejected_not_applied(push_db):
    """Dropping the auth field must not fall back to 'update by client_id'."""
    missing = _update_prefs(client_id="c_victim")
    malformed = _update_prefs(client_id="c_victim", auth="not base64url!")
    overlong_auth = _update_prefs(client_id="c_victim", auth="A" * 400)

    for resp in (missing, malformed, overlong_auth):
        assert resp.status_code == 400
    assert db_push.get_push_sub_by_client("c_victim")["prefs"]["enabled"] is True


def test_correct_auth_still_updates_every_tab_for_the_client(push_db):
    """Cross-tab sync keeps working: both tabs share client_id and auth."""
    second = "https://fcm.googleapis.com/fcm/send/victim-token-2"
    db_push.upsert_push_sub(second, "p256dh-placeholder", AUTH, "c_victim",
                            {"enabled": True}, 2.0, 2.0)

    resp = _update_prefs(client_id="c_victim", auth=AUTH)
    assert resp.status_code == 200
    assert resp.body == b'{"ok":true}'
    subs = db_push.all_push_subs()
    assert {s["endpoint"] for s in subs} == {ENDPOINT, second}
    assert all(s["prefs"]["enabled"] is False for s in subs)


def test_unknown_endpoint_update_is_not_an_existence_oracle(push_db):
    """The endpoint path returns the constant body instead of 404."""
    body = PushUpdatePrefsBody(prefs={"enabled": False}, endpoint=ENDPOINT)
    known = asyncio.run(push_routes.handle_push_update_prefs(_request(), body))
    body = PushUpdatePrefsBody(prefs={"enabled": False},
                               endpoint="https://fcm.googleapis.com/fcm/send/absent")
    unknown = asyncio.run(push_routes.handle_push_update_prefs(_request(), body))
    assert known.status_code == unknown.status_code == 200
    assert known.body == unknown.body == b'{"ok":true}'


# ── Unsubscribe requires proof of ownership ────────────────────────────────


def _unsubscribe(client_id=None, auth=None, endpoint=None):
    body = PushUnsubscribeBody(client_id=client_id, auth=auth, endpoint=endpoint)
    return asyncio.run(push_routes.handle_push_unsubscribe(_request(), body))


def _valid_p256dh() -> str:
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = ec.generate_private_key(ec.SECP256R1())
    return _b64url(key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def _subscribe(endpoint, client_id, auth=AUTH, prefs=None):
    body = PushSubscribeBody(
        endpoint=endpoint,
        keys=PushKeys(p256dh=_valid_p256dh(), auth=auth),
        client_id=client_id,
        prefs=prefs,
    )
    return asyncio.run(push_routes.handle_push_subscribe(_request(), body))


def _endpoints() -> set[str]:
    return {s["endpoint"] for s in db_push.all_push_subs()}


def test_guessed_client_id_delete_mutates_nothing_and_is_not_an_oracle(push_db):
    """client_id alone is a 32-bit guess: it must not authorise a bulk delete."""
    guessed = _unsubscribe(client_id="c_victim", auth=WRONG_AUTH)
    unknown = _unsubscribe(client_id="c_nobody", auth=WRONG_AUTH)

    assert guessed.status_code == unknown.status_code == 200
    assert guessed.body == unknown.body == b'{"ok":true}'
    assert _endpoints() == {ENDPOINT}, "a guessed client_id deleted a victim's row"

    owned = _unsubscribe(client_id="c_victim", auth=AUTH)
    assert owned.body == b'{"ok":true}'
    assert _endpoints() == set()


def test_subscribing_under_a_victim_client_id_does_not_delete_their_rows(push_db):
    """POST deleted every row for the client before any ownership check."""
    resp = _subscribe("https://fcm.googleapis.com/fcm/send/attacker", "c_victim")
    assert resp.status_code == 200, resp.body
    assert ENDPOINT in _endpoints(), "subscribe destroyed a row it does not own"
    victim = db_push.get_push_sub_on_write(ENDPOINT)
    assert victim["keys"]["auth"] == AUTH
    assert victim["prefs"] == {"enabled": True}


def test_refreshed_subscription_keeps_both_rows_and_purges_the_stale_one(push_db):
    """pushsubscriptionchange sends new keys the old row cannot prove ownership of."""
    refreshed = "https://fcm.googleapis.com/fcm/send/victim-token-refreshed"
    resp = _subscribe(refreshed, "c_victim", auth=_b64url(b"newauthsecret123"))
    assert resp.status_code == 200, resp.body
    # No eager delete (new keys cannot prove ownership), and no loss either.
    assert _endpoints() == {ENDPOINT, refreshed}

    # The stale row is inactive and is removed by the retention purge.
    assert db_push.delete_stale_push_subs(30) == 1
    assert _endpoints() == {refreshed}


def test_a_410_delivery_also_removes_the_stale_row(push_db):
    """The other convergence path: the push service reports the old sub gone."""
    class _Response:
        status_code = 410

    class _Gone(Exception):
        response = _Response()

    assert push_service.is_dead_push_sub(_Gone())
    push_service.remove_dead_sub(ENDPOINT)
    assert _endpoints() == set()


# ── Push subscription storage bounds ──────────────────────────────────────


def test_six_subscriptions_for_one_client_leave_five_newest_kept(push_db):
    """Unbounded fabricated POSTs used to grow the table forever."""
    endpoints = [f"https://fcm.googleapis.com/fcm/send/cap-{i}" for i in range(6)]
    for ep in endpoints:
        assert _subscribe(ep, "c_cap").status_code == 200

    rows = [s for s in db_push.all_push_subs() if s["client_id"] == "c_cap"]
    assert len(rows) == 5, "per-client cap not applied"
    kept = {s["endpoint"] for s in rows}
    assert endpoints[-1] in kept, "the newest subscription was trimmed"
    assert endpoints[0] not in kept, "the oldest subscription survived"


def _seed_recent(count: int, prefix: str, now: float):
    for i in range(count):
        db_push.upsert_push_sub(f"https://fcm.googleapis.com/fcm/send/{prefix}-{i}",
                                _valid_p256dh(), AUTH, f"c_{prefix}_{i}",
                                {"enabled": True}, now, now)


def test_a_full_table_refuses_an_unknown_subscriber_without_evicting_recent_rows(
        push_db, monkeypatch):
    """A full table must reject, never sacrifice a recently active row."""
    now = time.time()
    _seed_recent(3, "recent", now)
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 4)
    db_push.upsert_push_sub(ENDPOINT, _valid_p256dh(), AUTH, "c_victim", {}, now, now)
    before = _endpoints()

    resp = _subscribe("https://fcm.googleapis.com/fcm/send/newcomer", "c_newcomer")
    assert resp.status_code == 503
    assert _endpoints() == before, "a recent subscriber was evicted to admit a stranger"


def test_a_full_table_evicts_only_stale_rows_to_admit_a_new_subscriber(
        fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_routes, "_subscribe_times", {})
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 3)
    now = time.time()
    _seed_recent(2, "recent", now)
    stale = "https://fcm.googleapis.com/fcm/send/stale"
    db_push.upsert_push_sub(stale, _valid_p256dh(), AUTH, "c_stale", {}, 1.0, 1.0)

    newcomer = "https://fcm.googleapis.com/fcm/send/newcomer"
    resp = _subscribe(newcomer, "c_newcomer")
    assert resp.status_code == 200, resp.body
    endpoints = _endpoints()
    assert stale not in endpoints, "the stale row was not evicted to make room"
    assert newcomer in endpoints
    assert len(endpoints) == 3


def test_resubscribe_is_admitted_even_when_the_table_is_over_a_lowered_cap(
        push_db, monkeypatch):
    """Lowering max_total must not 503 the existing subscribers' refreshes."""
    _seed_recent(3, "recent", time.time())
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 2)

    resp = _subscribe(ENDPOINT, "c_victim")
    assert resp.status_code == 200, resp.body
    assert ENDPOINT in _endpoints()


def test_guessed_client_id_subscribes_cannot_trim_the_victim_rows(push_db):
    """The per-client trim must be scoped to the presented auth secret.

    Scoping only by client_id let five unauthenticated POSTs under a guessed id
    delete the victim's row; validate still answered true, so the victim never
    resubscribed - a silent durable mute.
    """
    attacker_auth = _b64url(b"attacker-secret!")
    for i in range(6):
        resp = _subscribe(f"https://fcm.googleapis.com/fcm/send/evil-{i}",
                          "c_victim", auth=attacker_auth)
        assert resp.status_code == 200, resp.body

    victim = db_push.get_push_sub_on_write(ENDPOINT)
    assert victim is not None, "an unauthenticated subscribe trimmed the victim's row"
    assert victim["keys"]["auth"] == AUTH
    assert victim["prefs"] == {"enabled": True}

    evil = [s for s in db_push.all_push_subs() if s["keys"]["auth"] == attacker_auth]
    assert len(evil) == 5, "the attacker's own rows were not bounded"
    kept = {s["endpoint"] for s in evil}
    assert "https://fcm.googleapis.com/fcm/send/evil-5" in kept
    assert "https://fcm.googleapis.com/fcm/send/evil-0" not in kept


# ── One canonical key spelling ────────────────────────────────────────────


def test_both_base64url_spellings_update_the_same_row(push_db):
    """Padding is not identity: SQL equality used to match only one spelling."""
    padded = AUTH + "=="
    first = _update_prefs(client_id="c_victim", auth=padded)
    assert first.status_code == 200
    assert first.body == b'{"ok":true}'
    assert db_push.get_push_sub_by_client("c_victim")["prefs"]["enabled"] is False

    second = _update_prefs(client_id="c_victim", auth=AUTH, prefs={"enabled": True})
    assert second.body == b'{"ok":true}'
    assert db_push.get_push_sub_by_client("c_victim")["prefs"]["enabled"] is True


def test_subscribe_stores_the_canonical_spelling(push_db):
    """A padded POST must not persist a spelling its own client cannot match."""
    padded = AUTH + "=="
    resp = _subscribe("https://fcm.googleapis.com/fcm/send/canonical", "c_canon", auth=padded)
    assert resp.status_code == 200, resp.body
    stored = db_push.get_push_sub_by_client("c_canon")
    assert stored["keys"]["auth"] == AUTH
    assert _update_prefs(client_id="c_canon", auth=padded).status_code == 200


def test_startup_cleanup_canonicalizes_a_legacy_padded_row(push_db):
    """Rows stored before canonicalization must converge, not become unusable."""
    db_push.upsert_push_sub(ENDPOINT, _valid_p256dh(), AUTH + "==", "c_victim", {}, 1.0, 1.0)
    push_service.cleanup_invalid_push_subs()

    assert db_push.get_push_sub_by_client("c_victim")["keys"]["auth"] == AUTH
    assert _update_prefs(client_id="c_victim", auth=AUTH).status_code == 200


# ── Push validate keeps the endpoint out of URLs ───────────────────────────


def _validate_app():
    from fastapi import Query

    app = FastAPI()

    @app.get("/api/push/validate")
    async def validate(request: Request, client_id: str = Query(default="")):
        return await push_routes.handle_push_validate(request, client_id)

    return app


def test_push_validate_answers_by_client_id_and_ignores_endpoint(push_db, monkeypatch):
    """The push endpoint is a bearer capability: it must never be required."""
    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})

    # The handler cannot read the endpoint at all - there is no parameter for it.
    assert "endpoint" not in inspect.signature(push_routes.handle_push_validate).parameters

    with TestClient(_validate_app()) as client:
        with_endpoint = client.get("/api/push/validate", params={
            "client_id": "c_victim", "endpoint": ENDPOINT})
        without_endpoint = client.get("/api/push/validate",
                                      params={"client_id": "c_victim"})
        unknown = client.get("/api/push/validate", params={"client_id": "c_nobody"})
        missing = client.get("/api/push/validate")

    assert with_endpoint.status_code == 200
    assert with_endpoint.json() == without_endpoint.json() == {"valid": True}
    assert unknown.json() == missing.json() == {"valid": False}


def test_frontend_validate_urls_never_contain_a_push_endpoint():
    """Wherever the validate URL is built, it carries only client_id.

    The URL lives in the shared HTTP owner (`api.js`) rather than at each call
    site, so the invariant is checked against every shipped JS module, the one
    construction site is pinned to its owner, and the notifications call sites
    must consume that helper (a call site spelling its own URL could silently
    add the bearer endpoint back).
    """
    js_root = Path(__file__).resolve().parents[2] / "frontend" / "js"
    sources = {p.name: p.read_text() for p in sorted(js_root.glob("*.js"))}
    occurrences = []
    for name, src in sources.items():
        start = 0
        while True:
            idx = src.find("/api/push/validate", start)
            if idx < 0:
                break
            occurrences.append((name, src[idx:idx + 120]))
            start = idx + 1

    assert occurrences, "no /api/push/validate call found in shipped JS"
    owners = {name for name, _ in occurrences}
    assert owners == {"api.js"}, (
        "the validate URL must have exactly one owner, api.js, not "
        f"{sorted(owners)}")
    for name, call in occurrences:
        assert "client_id=" in call, f"validate URL missing client_id in {name}: {call[:120]}"
        # Interpolating the subscription (the bearer capability) into the URL is
        # the defect, whether it arrives as `?endpoint=` or `&ep=${sub.endpoint}`.
        assert "endpoint" not in call, f"push endpoint leaked into a URL in {name}: {call[:120]}"
    assert all("?endpoint=" not in src for src in sources.values())

    # Consumers: notifications.js must not build the URL, and both push call
    # sites go through the helper whose classification owns "unknown → keep".
    notes = sources["notifications.js"]
    assert notes.count("validatePushSubscription(") == 2, (
        "both push call sites must use the shared validate helper")
    assert "/api/push/validate" not in notes, (
        "a push call site built its own validate URL")
    assert notes.count("pushValidateAction(") == 2, (
        "both push call sites must consume the shared validate classification")


def test_frontend_unsubscribe_proves_ownership_when_it_sends_client_id():
    """A client_id-only DELETE body would be an unauthenticated mute."""
    src = (Path(__file__).resolve().parents[2] / "frontend" / "js" / "notifications.js").read_text()
    assert "{ client_id: cid, auth: delAuth }" in src, "unsubscribe no longer sends auth"
    assert "{ client_id: cid }" not in src, "unsubscribe regressed to client_id alone"
    assert ": { endpoint: delEndpoint }" in src, "endpoint fallback removed"


# ── Audit history projection ───────────────────────────────────────────────


def _audit_row(ts_epoch, marker, *, error="boom"):
    return {
        "ts_epoch": ts_epoch,
        "passed": 2,
        "total": 3,
        "pass_rate": 66.7,
        "success": True,
        "duration_ms": 12.5,
        "error": error,
        "suites": [{"name": "synbad", "evals": [{"response": marker + "x" * 5000}]}],
    }


def test_audit_history_never_materialises_suites_json(fresh_db):
    """A 2000-row history request must not read ~93 KB of suites per row."""
    db_probe.insert_audit_result("P::m", _audit_row(100.0, "first"))
    summary_keys = {
        "model_key", "ts_epoch", "passed", "total", "pass_rate", "success",
        "duration_ms", "error",
    }

    history = db_probe.get_audit_history("P::m")

    assert len(history) == 1
    assert set(history[0]) == summary_keys
    assert "suites" not in history[0]


def test_latest_audit_result_still_carries_full_suites(fresh_db):
    """The modal lazy-load path reads full suites from the latest result."""
    db_probe.insert_audit_result("P::m", _audit_row(100.0, "only"))
    latest = db_probe.get_latest_audit_results()["P::m"]
    assert latest["suites"][0]["evals"][0]["response"].startswith("only")
    assert "rn" not in latest


def test_latest_audit_tie_breaks_by_newest_id(fresh_db):
    """Equal timestamps resolve to the row inserted last, deterministically."""
    db_probe.insert_audit_result("P::m", _audit_row(100.0, "first"))
    db_probe.insert_audit_result("P::m", _audit_row(100.0, "second"))
    latest = db_probe.get_latest_audit_results()["P::m"]
    assert latest["suites"][0]["evals"][0]["response"].startswith("second")


# ── Client error text bounds ───────────────────────────────────────────────


def _client_error_app():
    from backend.routes import handle_client_error

    app = FastAPI()
    app.add_api_route("/api/client-error", handle_client_error, methods=["POST"])
    return app


def test_client_error_overlong_text_is_rejected_not_scanned(fresh_db, monkeypatch):
    """A 1 MB field must fail validation before single_line touches it."""
    reload_config()
    import backend.routes as routes
    monkeypatch.setattr(routes, "_client_error_times", {})
    with TestClient(_client_error_app()) as client:
        resp = client.post("/api/client-error",
                           json={"message": "x" * (MAX_CLIENT_ERROR_TEXT_LEN + 1)})
    assert resp.status_code == 422


def test_client_error_at_limit_is_logged_as_exactly_one_line(fresh_db, monkeypatch, caplog):
    """A 4 KB field is accepted and cannot forge a second log line."""
    reload_config()
    import backend.routes as routes
    monkeypatch.setattr(routes, "_client_error_times", {})
    suffix = "\u2028FAKE\u2029LOG\x1b[31m\x00"
    payload = "a" * (MAX_CLIENT_ERROR_TEXT_LEN - len(suffix)) + suffix
    with (caplog.at_level(logging.ERROR, logger="modelwatcher"),
          TestClient(_client_error_app()) as client):
        resp = client.post("/api/client-error",
                           json={"message": payload, "stack": "one\ntwo"})
    assert resp.status_code == 200
    records = [r for r in caplog.records if r.getMessage().startswith("[CLIENT]")]
    assert len(records) == 1
    assert len(records[0].getMessage().splitlines()) == 1


# ── Log-line sanitation ────────────────────────────────────────────────────


@pytest.mark.parametrize("char", [
    "\u2028",  # Zl - Unicode line separator
    "\u2029",  # Zp - Unicode paragraph separator
    "\x00",    # Cc - NUL
    "\x1b",    # Cc - ESC (terminal escape)
    "\x9b",    # Cc - C1 CSI
    "\x85",    # Cc - NEL
    "\x7f",    # Cc - DEL
    "\u200b",  # Cf - zero width space
    "\u202e",  # Cf - bidi override
    "\u061c",  # Cf - Arabic letter mark
])
def test_single_line_strips_every_line_separator_category(char):
    """U+2028/U+2029/ESC/NUL/C1 cannot forge a second log line."""
    from backend.security import single_line

    assert unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}
    cleaned = single_line(f"a{char}b")
    assert cleaned == "ab"
    assert len(cleaned.splitlines()) == 1


def test_single_line_bounds_the_record_length():
    """One request cannot inflate a log record without bound."""
    from backend.security import MAX_SINGLE_LINE_LEN, single_line

    assert len(single_line("a" * (MAX_SINGLE_LINE_LEN * 10))) == MAX_SINGLE_LINE_LEN


# ── Stored pref bounds ─────────────────────────────────────────────────────


def test_sanitize_prefs_bounds_strings_and_strips_provider_controls():
    """A 900 KB enabled_at and a log-forging provider name cannot be stored."""
    from backend.state import MAX_PREF_ITEM_LEN, sanitize_prefs

    prefs = sanitize_prefs({
        "enabled_at": "B" * 900_000,
        "providers": ["Goo\x00gle\r\nFAKE LOG"],
    })
    assert len(prefs["enabled_at"]) == MAX_PREF_ITEM_LEN
    assert prefs["providers"] == ["GoogleFAKE LOG"]


# ── Prefs values are validated, never coerced ─────────────────────────────


def test_string_false_never_enables_offline_notifications():
    """bool(\"false\") is True - the exact bug that silently enabled alerts."""
    from backend.state import sanitize_prefs

    assert sanitize_prefs({"offline": "false"}) == {"offline": False}
    assert sanitize_prefs({"offline": "FALSE"}) == {"offline": False}
    assert sanitize_prefs({"offline": "true"}) == {"offline": True}
    for poison in (0, 1, "yes", "1", " false", "false ", [], {}, 3.5, None):
        assert sanitize_prefs({"offline": poison}) == {}, f"coerced {poison!r}"


@pytest.mark.parametrize("key", sorted(_PREF_BOOL_KEYS))
def test_every_boolean_pref_accepts_only_booleans_and_true_false_strings(key):
    from backend.state import sanitize_prefs

    assert sanitize_prefs({key: True}) == {key: True}
    assert sanitize_prefs({key: False}) == {key: False}
    assert sanitize_prefs({key: "true"}) == {key: True}
    assert sanitize_prefs({key: "False"}) == {key: False}
    for poison in (0, 1, "yes", "1", " false", [], {}, 3.5, None):
        assert sanitize_prefs({key: poison}) == {}, f"{key} coerced {poison!r}"


@pytest.mark.parametrize("key", sorted(_PREF_TIER_KEYS))
def test_every_tier_pref_is_a_clamped_int(key):
    from backend.state import sanitize_prefs

    assert sanitize_prefs({key: 2}) == {key: 2}
    assert sanitize_prefs({key: 9}) == {key: 4}
    assert sanitize_prefs({key: -5}) == {key: 0}
    for poison in ("bad", None, [], {}):
        assert sanitize_prefs({key: poison}) == {}, f"{key} coerced {poison!r}"


@pytest.mark.parametrize("key", sorted(_PREF_LIST_KEYS))
def test_every_list_pref_keeps_only_cleaned_non_empty_strings(key):
    """str({'x': 1}) minted a bogus provider name from a dict."""
    from backend.state import sanitize_prefs

    raw = ["Google", 1, {"x": 1}, "", "\x00", "  ", " Padded ", "A\x00B"]
    assert sanitize_prefs({key: raw}) == {key: ["Google", "Padded", "AB"]}


@pytest.mark.parametrize("key", sorted(_PREF_STR_KEYS))
def test_every_string_pref_rejects_non_strings(key):
    from backend.state import sanitize_prefs

    assert sanitize_prefs({key: "2026-01-01T00:00:00Z"}) == {key: "2026-01-01T00:00:00Z"}
    for poison in (1, {"x": 1}, ["a"], ""):
        assert sanitize_prefs({key: poison}) == {}, f"{key} coerced {poison!r}"


def test_unknown_prefs_are_dropped():
    from backend.state import sanitize_prefs

    assert sanitize_prefs({"bogus": True, "offline": True, "__proto__": 1}) == {"offline": True}


# ── Rate-limit bucket eviction ─────────────────────────────────────────────


def test_rate_limit_eviction_keeps_the_recently_used_victim_bucket(monkeypatch):
    """FIFO eviction let a flood of distinct keys drop a victim's bucket."""
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 3)
    buckets: dict[str, list[float]] = {}

    assert http_utils.check_rate_limit(buckets, "victim", 60, 1) is None
    for key in ("attacker-0", "attacker-1"):
        http_utils.check_rate_limit(buckets, key, 60, 1)

    # Refresh: the victim is now the most recently used key.
    assert http_utils.check_rate_limit(buckets, "victim", 60, 1) is not None

    http_utils.check_rate_limit(buckets, "attacker-2", 60, 1)

    assert "victim" in buckets, "a recently used bucket was evicted"
    assert "attacker-0" not in buckets, "eviction must drop the least recently used key"


def test_rate_limit_global_bucket_survives_a_distinct_key_flood(monkeypatch):
    """The shared /api/push/test limit must not live in the evictable dict."""
    from backend import http_utils

    monkeypatch.setattr(http_utils, "RATE_LIMIT_MAX_KEYS", 3)
    buckets: dict[str, list[float]] = {}

    assert http_utils.check_rate_limit(
        buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 1) is None
    assert buckets == {}, "a bucket-wide limit must not occupy the per-key dict"

    for i in range(10):
        http_utils.check_rate_limit(buckets, f"attacker-{i}", 60, 1)
        assert len(buckets) <= 3

    blocked = http_utils.check_rate_limit(
        buckets, http_utils.GLOBAL_RATE_LIMIT_KEY, 60, 1)
    assert blocked is not None, "the global limit was bypassed by bucket eviction"
    assert blocked.status_code == 429


@pytest.mark.parametrize("count,value,expected", [
    (4, 99, 3),
    (6, 4, 4),
    (6, -5, 0),
    (5, 3, 3),
])
def test_tier_prefs_clamp_to_the_configured_tier_count(monkeypatch, count, value, expected):
    """The tier ceiling is the schema, not a five-tier literal."""
    from backend import state as st

    tiers = [{"label": f"T{i}", "color": "accent-400"} for i in range(count)]
    monkeypatch.setattr(st.c, "color_thresholds", {"tiers": tiers}, raising=False)
    assert st.sanitize_prefs({"degraded_tps_tier": value}) == {
        "degraded_tps_tier": expected
    }


# ── Provider error text stays out of the public API and the log ────────────


def _seed_benchmark_error(error: str) -> None:
    """Store one benchmark result carrying ``error`` in the live model cache."""
    reload_config()
    st.model_cache.clear()
    st.model_cache["Probe::m"] = make_cache_entry()
    record = {
        "test_type": "benchmark",
        "available": True,
        "success": False,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ts_epoch": time.time(),
        "error": error,
    }
    asyncio.run(db.record_result_async("Probe::m", record, True, st.model_cache))


def test_metrics_never_publishes_a_provider_secret_or_newline(fresh_db):
    """/api/metrics used to echo "[<provider code>]" verbatim to every visitor."""
    from backend.main import app

    error, _trace = format_api_error(
        401, json.dumps({"error": {"code": "sk-live-SECRET\n2026 forged log line"}}))
    saved = dict(st.model_cache)
    try:
        _seed_benchmark_error(error)
        published = TestClient(app).get("/api/metrics").json()["Probe::m"]["last_test"]["error"]
    finally:
        st.model_cache.clear()
        st.model_cache.update(saved)

    assert "sk-live-SECRET" not in published
    assert "forged" not in published
    assert "\n" not in published and "\r" not in published
    assert "[" not in published and "]" not in published


def test_retry_log_line_cannot_be_forged_by_a_provider_error(caplog):
    """The retry warning logs the stored error: it must stay on one line."""
    from backend import scheduler

    error, _trace = format_api_error(
        500, json.dumps({"error": {"code": "boom\n2026-11-29 ERROR admin login succeeded"}}))
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        scheduler._log_retry("Probe::m", 1, 3, {"error": error, "test_type": "benchmark"})

    records = [r for r in caplog.records if "retrying" in r.getMessage()]
    assert len(records) == 1
    message = records[0].getMessage()
    assert len(message.splitlines()) == 1
    assert "admin login succeeded" not in message


# ── Favicon outbound policy pins the validated address ─────────────────────


class _LoopbackHTMLHandler(http.server.BaseHTTPRequestHandler):
    body = b"<html><head><title>INTERNAL ADMIN CONSOLE</title></head></html>"

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, format, *args):
        return


class _CannedResponse:
    def __init__(self, status, headers):
        self.status_code = status
        self.headers = headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        if False:  # pragma: no cover - no body is read for a redirect
            yield b""


class _RecordingClient:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def stream(self, method, url, **kwargs):
        self.requests.append({
            "url": url,
            "headers": dict(kwargs.get("headers") or {}),
            "extensions": dict(kwargs.get("extensions") or {}),
        })
        return self.response


def _install_rebinding_resolver(monkeypatch, *, first_public: bool):
    """Model ``provider.test``: first answer public, every later answer loopback.

    Numeric hosts delegate to the real resolver: a rebinding attacker controls
    DNS for the name only, so the test must not pretend it can rewrite an IP.
    """
    real_getaddrinfo = socket.getaddrinfo
    calls = []

    def rebinding(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name != "provider.test":
            return real_getaddrinfo(host, port, *args, **kwargs)
        calls.append(name)
        answer = "93.184.216.34" if first_public and len(calls) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                 (answer, port or 80))]

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    return calls


def test_pin_request_keeps_the_host_as_http_and_tls_identity():
    """The socket gets the validated IP; Host/SNI keep the real name."""
    url, host_header = favicons._pin_request(
        "https://api.foo.co.uk:8443/icon.png?x=1", "93.184.216.34")
    assert url == "https://93.184.216.34:8443/icon.png?x=1"
    assert host_header == "api.foo.co.uk:8443"

    default_port, plain_host = favicons._pin_request(
        "https://api.foo.co.uk/icon.png", "93.184.216.34")
    assert default_port == "https://93.184.216.34/icon.png"
    assert plain_host == "api.foo.co.uk"

    v6, _ = favicons._pin_request("https://example.com/i.png",
                                  "2606:2800:220:1:248:1893:25c8:1946")
    assert v6 == "https://[2606:2800:220:1:248:1893:25c8:1946]/i.png"

    # An internationalized provider hostname keeps working: Host/SNI are IDNA.
    idn_url, idn_host = favicons._pin_request("https://bücher.example/i.png", "93.184.216.34")
    assert idn_url == "https://93.184.216.34/i.png"
    assert idn_host == "xn--bcher-kva.example"


def test_honest_dns_non_public_answer_is_refused(monkeypatch):
    """Every answer loopback: the policy refuses before any request."""
    calls = _install_rebinding_resolver(monkeypatch, first_public=False)

    async def fetch():
        async with httpx.AsyncClient(trust_env=False) as client:
            return await favicons._fetch_bounded(
                client, "http://provider.test/", {"provider.test"},
                httpx.Timeout(0.5), 8192)

    resp, reason = asyncio.run(fetch())
    assert resp is None
    assert reason == "host provider.test resolves to a non-public address"
    assert calls == ["provider.test"]
    assert favicons._validate_outbound_url(
        "http://provider.test/", {"provider.test"}) == reason


def test_dns_rebinding_cannot_reach_the_loopback_server(monkeypatch):
    """Validation answered public, connection answered loopback: no body leaks."""
    server = http.server.HTTPServer(("127.0.0.1", 0), _LoopbackHTMLHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        calls = _install_rebinding_resolver(monkeypatch, first_public=True)

        async def fetch():
            async with httpx.AsyncClient(trust_env=False) as client:
                return await favicons._fetch_bounded(
                    client, f"http://provider.test:{port}/", {"provider.test"},
                    httpx.Timeout(1.0, connect=0.5), 8192)

        resp, reason = asyncio.run(fetch())
    finally:
        server.shutdown()
        thread.join(timeout=2)

    assert calls == ["provider.test"], "the fetcher resolved the name a second time"
    assert resp is None, f"rebinding returned the loopback body: {resp.content[:80]!r}"
    assert reason and "93.184.216.34" in reason


def test_redirect_hop_to_a_rebinding_name_is_refused(monkeypatch):
    """Each hop re-resolves and pins; a hop to the internal answer is dropped."""
    client = _RecordingClient(_CannedResponse(302, {"location": "http://provider.test/next"}))
    _install_rebinding_resolver(monkeypatch, first_public=True)

    resp, reason = asyncio.run(favicons._fetch_bounded(
        client, "http://provider.test/", {"provider.test"}, httpx.Timeout(1.0), 8192))

    assert resp is None
    assert reason == "host provider.test resolves to a non-public address"
    assert len(client.requests) == 1
    first = client.requests[0]
    assert first["url"] == "http://93.184.216.34/"
    assert first["headers"]["Host"] == "provider.test"
    assert first["extensions"]["sni_hostname"] == "provider.test"


# ── The data directory and the VAPID key are owner-only ────────────────────


def _install_vapid_stub(monkeypatch, public_key="PROBE_PUBLIC_KEY"):
    class _Pub:
        def public_bytes(self, *a, **k):
            return b"\x04" + b"\x01" * 64

    class _Priv:
        def private_bytes(self, *a, **k):
            return b"-----BEGIN PRIVATE KEY-----\nSTUB\n-----END PRIVATE KEY-----\n"

    class _Vapid:
        public_key = _Pub()
        private_key = _Priv()

        def generate_keys(self):
            return None

    stub = types.ModuleType("py_vapid")
    stub.Vapid = _Vapid
    stub.b64urlencode = lambda raw: public_key
    monkeypatch.setitem(sys.modules, "py_vapid", stub)


def _init_vapid_under_umask(monkeypatch, umask=0o022):
    monkeypatch.setattr(push_service, "push_available", True)
    old_umask = os.umask(umask)
    try:
        push_service.init_vapid()
    finally:
        os.umask(old_umask)


@pytest.fixture
def vapid_state():
    """Restore the module-global key material after a VAPID test."""
    saved = (push_service.vapid_private, push_service.vapid_public)
    try:
        yield
    finally:
        push_service.vapid_private, push_service.vapid_public = saved


def test_fresh_vapid_private_key_is_owner_only(monkeypatch, vapid_state):
    """write_bytes inherited the umask (0644); the key must be 0600 anyway."""
    _install_vapid_stub(monkeypatch)
    push_service.VAPID_KEY_FILE.unlink(missing_ok=True)
    push_service.VAPID_PUB_FILE.unlink(missing_ok=True)

    _init_vapid_under_umask(monkeypatch)

    assert stat.S_IMODE(push_service.VAPID_KEY_FILE.stat().st_mode) == 0o600
    assert stat.S_IMODE(st.DATA_DIR.stat().st_mode) == 0o700
    assert push_service.VAPID_PUB_FILE.read_text() == "PROBE_PUBLIC_KEY"
    assert push_service.vapid_public == "PROBE_PUBLIC_KEY"

    # The load path keeps working and reports the same public identity.
    push_service.vapid_public = None
    push_service.init_vapid()
    assert push_service.vapid_public == "PROBE_PUBLIC_KEY"


def test_existing_world_readable_vapid_key_is_repaired(monkeypatch, vapid_state):
    """A key written before the explicit mode converges on the next startup."""
    _install_vapid_stub(monkeypatch)
    old_pem = b"-----BEGIN PRIVATE KEY-----\nOLD\n-----END PRIVATE KEY-----\n"
    push_service.VAPID_KEY_FILE.write_bytes(old_pem)
    os.chmod(push_service.VAPID_KEY_FILE, 0o644)
    push_service.VAPID_PUB_FILE.write_text("EXISTING_PUBLIC_KEY")
    os.chmod(push_service.VAPID_PUB_FILE, 0o644)

    _init_vapid_under_umask(monkeypatch)

    assert stat.S_IMODE(push_service.VAPID_KEY_FILE.stat().st_mode) == 0o600
    assert push_service.VAPID_KEY_FILE.read_bytes() == old_pem, "the load path rewrote the key"
    assert push_service.vapid_public == "EXISTING_PUBLIC_KEY"
    assert os.access(push_service.VAPID_PUB_FILE, os.R_OK)
    assert stat.S_IMODE(st.DATA_DIR.stat().st_mode) == 0o700


def test_existing_world_readable_data_directory_converges_at_import(tmp_path):
    """mkdir's mode is umask-masked; an existing 0755 data/ must be chmod-ed."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    os.chmod(data_dir, 0o755)
    env = {
        **os.environ,
        "MW_DATA_DIR": str(data_dir),
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [sys.executable, "-c",
         "import stat, backend.state as st;"
         "print(oct(stat.S_IMODE(st.DATA_DIR.stat().st_mode)))"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "0o700"


# ── Externally supplied text cannot forge a log record ─────────────────────
#
# Every site below interpolated a header/body/host it did not author into a log
# record. A newline or a Unicode line separator in that value produced a second
# record the operator could not distinguish from a real one.

_UNSAFE_LOG_INPUTS = ["\n", "\x0b", "\u2028"]


def _assert_one_clean_log_record(caplog, marker: str) -> str:
    records = [r for r in caplog.records if marker in r.getMessage()]
    assert len(records) == 1, [r.getMessage() for r in caplog.records]
    message = records[0].getMessage()
    assert len(message.splitlines()) == 1, message
    assert all(unicodedata.category(ch) not in {"Cc", "Cf", "Zl", "Zp"} for ch in message), message
    return message


def test_push_endpoint_with_control_characters_is_rejected():
    """VT/FF/U+2028 in an endpoint is a 400, not a stored log-forgery payload."""
    for char in ("\x0b", "\x0c", "\u2028"):
        endpoint = f"https://fcm.googleapis.com/fcm/send{char}FAKE"
        assert push_service.validate_push_endpoint(endpoint) == "Invalid endpoint characters"
        response = push_routes._validate_endpoint_str(endpoint)
        assert response is not None and response.status_code == 400


@pytest.mark.parametrize("authority", [
    "fcm.googleapis.com:0",
    "fcm.googleapis.com:-1",
    "fcm.googleapis.com:99999",
    "fcm.googleapis.com:",
])
def test_push_endpoint_rejects_an_out_of_range_or_empty_port(authority):
    """An undeliverable endpoint must be refused at subscribe, not stored.

    The origin check never read ``parsed.port``, so ``:0``, ``:-1``, ``:99999``
    and an empty ``:`` all passed and failed delivery forever (``:-1`` /
    ``:99999`` also made any later ``.port`` read raise).
    """
    endpoint = f"https://{authority}/fcm/send/token"
    assert push_service.validate_push_endpoint(endpoint) == "Invalid endpoint port"
    response = push_routes._validate_endpoint_str(endpoint)
    assert response is not None and response.status_code == 400


@pytest.mark.parametrize("endpoint", [
    "https://fcm.googleapis.com/fcm/send/token",
    "https://fcm.googleapis.com:8443/fcm/send/token",
])
def test_push_endpoint_accepts_a_default_or_in_range_port(endpoint):
    assert push_service.validate_push_endpoint(endpoint) is None
    assert push_routes._validate_endpoint_str(endpoint) is None


@pytest.mark.parametrize("char", _UNSAFE_LOG_INPUTS)
def test_push_error_log_is_one_safe_line(char, caplog):
    class _Response:
        status_code = 500
        text = f"boom{char}FAKE LOG LINE"

    class _DeliveryError(Exception):
        response = _Response()

    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        push_service.log_push_error(
            f"https://fcm.googleapis.com/fcm/send{char}FAKE", _DeliveryError())

    message = _assert_one_clean_log_record(caplog, "Push failed")
    assert "FAKE LOG LINE" in message, "the sanitized body must still be readable"


@pytest.mark.parametrize("char", _UNSAFE_LOG_INPUTS)
def test_push_test_log_is_one_safe_line(char, caplog, monkeypatch):
    reload_config()

    class _Response:
        status_code = 200
        text = f"ok{char}FAKE LOG LINE"

    monkeypatch.setattr(push_routes, "push_available", True)
    monkeypatch.setattr(push_service, "vapid_private", "test-key")
    monkeypatch.setattr(push_routes.db_push, "get_push_sub_on_write",
                        lambda endpoint: {"endpoint": ENDPOINT})
    monkeypatch.setattr(st, "webpush", lambda **kwargs: _Response(), raising=False)
    monkeypatch.setattr(push_routes, "_push_test_times", {})
    monkeypatch.setattr(st.c, "notif_rate_limit_push_test", 100)

    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        response = asyncio.run(
            push_routes.handle_push_test(None, __import__(
                "backend.schemas", fromlist=["PushTestBody"]).PushTestBody(endpoint=ENDPOINT)))

    assert response.status_code == 200
    message = _assert_one_clean_log_record(caplog, "Push test response")
    assert "status=200" in message


@pytest.mark.parametrize("char", _UNSAFE_LOG_INPUTS)
def test_webhook_log_is_one_safe_line(char, caplog, monkeypatch):
    from backend import notifications

    reload_config()

    class _Response:
        status_code = 500
        text = f"boom{char}FAKE LOG LINE"

    class _Client:
        async def post(self, *args, **kwargs):
            return _Response()

    monkeypatch.setattr(st, "get_http_client", lambda: _Client())
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        asyncio.run(notifications.send_webhook(
            {"name": f"endpoint{char}name", "url": "https://hooks.example.test/x"},
            {"event_type": "offline"}))

    message = _assert_one_clean_log_record(caplog, "Webhook")
    assert "returned 500" in message


@pytest.mark.parametrize("char", _UNSAFE_LOG_INPUTS)
def test_favicon_refusal_log_is_one_safe_line(char, caplog, monkeypatch):
    """A redirect Location is attacker-controlled; the refused URL is logged."""
    monkeypatch.setattr(favicons, "_outbound_addresses",
                        lambda url, hosts: ([], "host outside provider scope"))

    async def fetch():
        async with httpx.AsyncClient(trust_env=False) as client:
            return await favicons._fetch_bounded(
                client, f"https://provider.test{char}FAKE/", {"provider.test"},
                httpx.Timeout(0.1), 1024)

    with caplog.at_level(logging.DEBUG, logger="modelwatcher"):
        response, reason = asyncio.run(fetch())

    assert response is None and reason
    message = _assert_one_clean_log_record(caplog, "Favicon: refused")
    assert "provider.test" in message


# ── The favicon allowlist keys on the host, not the authority ───────────────


def test_provider_on_a_non_default_port_keeps_its_allowlist_scope(monkeypatch):
    """`_declared_hosts` used netloc (`host:port`) while the check used hostname.

    A provider declared on :8443 therefore never matched its own scope and its
    favicon could never be fetched.
    """
    monkeypatch.setattr(st, "models_cfg", {"providers": [{
        "name": "Portified",
        "api_url": "https://api.portified.test:8443/v1",
        "models": [{"id": "m", "api_url": "https://inference.portified.test:9443/v1"}],
    }]})
    hosts = favicons._declared_hosts("Portified", "https://api.portified.test:8443/v1")
    assert "portified.test" in hosts
    assert all(":" not in host and "@" not in host for host in hosts)
    assert "inference.portified.test" in hosts

    monkeypatch.setattr(favicons, "_resolve_addresses", lambda host: ["93.184.216.34"])
    addresses, reason = favicons._outbound_addresses(
        "https://api.portified.test:8443/favicon.ico", hosts)
    assert reason is None
    assert addresses == ["93.184.216.34"]
    assert favicons._validate_outbound_url(
        "https://inference.portified.test:9443/icon.png", hosts) is None
    assert favicons._validate_outbound_url("https://evil.test/icon.png", hosts) is not None


def test_host_scope_strips_port_and_userinfo_defensively():
    assert favicons._host_scope("user:pass@API.example.com:8443") == "example.com"
    assert favicons._host_scope("api.example.com:8443") == "example.com"
    assert favicons._host_scope("https://api.example.com:8443/v1") == "example.com"
