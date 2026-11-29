"""Security boundaries that were bypassed before.

Each test names the failure it prevents: an unauthenticated prefs update that
muted a victim's subscription, an audit history read that materialised every
suites blob, a log line that a client could split, an unbounded stored pref, a
client error body that made the server scan a megabyte of text, and a rate-limit
flood that evicted a victim's bucket.
"""
import asyncio
import base64
import logging
import unicodedata

import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.testclient import TestClient

import backend.db_probe as db_probe
import backend.db_push as db_push
import backend.push_routes as push_routes
from backend.config import reload_config
from backend.schemas import MAX_CLIENT_ERROR_TEXT_LEN, PushUpdatePrefsBody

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
    monkeypatch.setattr(push_routes, "_prefs_update_times", {})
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
