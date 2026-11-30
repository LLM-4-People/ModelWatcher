"""Security boundaries that were bypassed before.

Each test names the failure it prevents: an unauthenticated prefs update that
muted a victim's subscription, an audit history read that materialised every
suites blob, a log line that a client could split, an unbounded stored pref, a
client error body that made the server scan a megabyte of text, and a rate-limit
flood that evicted a victim's bucket.
"""
import asyncio
import base64
import inspect
import logging
import time
import unicodedata
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.testclient import TestClient

import backend.db_probe as db_probe
import backend.db_push as db_push
import backend.push_routes as push_routes
import backend.push_service as push_service
from backend.config import reload_config
from backend.schemas import (
    MAX_CLIENT_ERROR_TEXT_LEN,
    PushKeys,
    PushSubscribeBody,
    PushUnsubscribeBody,
    PushUpdatePrefsBody,
)
from backend.state import _PREF_BOOL_KEYS, _PREF_LIST_KEYS, _PREF_STR_KEYS, _PREF_TIER_KEYS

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
    monkeypatch.setattr(push_routes, "_validate_times", {})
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
    monkeypatch.setattr(push_routes, "_validate_times", {})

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
    """A grep of the JS must show every validate URL carries only client_id."""
    src = (Path(__file__).resolve().parents[2] / "frontend" / "js" / "notifications.js").read_text()
    occurrences = []
    start = 0
    while True:
        idx = src.find("/api/push/validate", start)
        if idx < 0:
            break
        occurrences.append(src[idx:idx + 200])
        start = idx + 1

    assert len(occurrences) >= 2, "expected initPush and _isPushActive validate calls"
    for call in occurrences:
        url = call.split("`")[0] if "`" in call else call.split("'")[0]
        assert "client_id=" in url, f"validate URL missing client_id: {url}"
        assert "endpoint=" not in url, f"push endpoint leaked into a URL: {url}"
    assert "?endpoint=" not in src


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
    from backend.http_utils import single_line

    assert unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}
    cleaned = single_line(f"a{char}b")
    assert cleaned == "ab"
    assert len(cleaned.splitlines()) == 1


def test_single_line_bounds_the_record_length():
    """One request cannot inflate a log record without bound."""
    from backend.http_utils import MAX_SINGLE_LINE_LEN, single_line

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
