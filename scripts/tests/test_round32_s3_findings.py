"""Round-32 S3 prevention tests - every finding fails on the audited tree.

These are the round-32 S3 audit findings and the independent recheck's
corrections. Each finding is pinned by at least one test that fails on the
audited commit, plus guards for behavior that must survive the fix (NaN already
dropped, a wrong proof cannot trim). They are written against observable
contracts, not implementation details, so a correct fix anywhere in the owner
(tier sanitizer, served OpenAPI, WS admission lifecycle, push proof path,
static cache policy, address leaf, bind default) satisfies them.

The recheck corrected two audit directions and this module follows it, not the
audit:

- S3-6 is a documentation defect. The code contract is intentional: an
  absent/empty peer is the one shared ``raw:`` bucket, and each unparseable
  spelling is its own ``raw:<text>`` bucket. The leaf docstring must say so.
- S3-7's documentation edit belongs to the S6/S7 docs writers; the code fix is
  the bare-metal default host, pinned here together with the proxy requirement
  that makes the default safe.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import backend.db_push as db_push
import backend.http_utils as http_utils
import backend.push_routes as push_routes
import backend.state as st
import backend.websocket as ws_mod
from backend import main as backend_main
from backend import routes, validation
from backend.config import reload_config
from backend.http_utils import ip_bucket
from backend.main import app
from backend.middleware import _cache_policy
from backend.schemas import PushUpdatePrefsBody
from backend.state import sanitize_prefs
from backend.websocket import AdmissionReject, WSManager

ROOT = Path(__file__).resolve().parents[2]

VICTIM_AUTH = base64.urlsafe_b64encode(b"victim-secret-01").decode().rstrip("=")
WRONG_AUTH = base64.urlsafe_b64encode(b"wrong--secret-01").decode().rstrip("=")
# The standard P-256 generator point: the subscribe route requires an
# uncompressed point, so a random string would fail before the pref sanitizer.
P256DH = base64.urlsafe_b64encode(bytes.fromhex(
    "04"
    "6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"
    "4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"
)).decode().rstrip("=")

IMMUTABLE = "public, max-age=31536000, immutable"


# ── S3-1: non-finite push prefs are invalid input, not a 500 ─────────────────


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_nonfinite_pref_tiers_are_dropped_not_crashed(value):
    """A JSON non-finite tier must not raise ``OverflowError``/``ValueError``."""
    assert sanitize_prefs({"degraded_tps_tier": value}) == {}


@pytest.fixture
def push_world(fresh_db, monkeypatch):
    import backend.notifications as notifications

    reload_config()
    monkeypatch.setattr(push_routes, "push_available", True)
    for name in ("_subscribe_times", "_unsubscribe_times", "_prefs_update_times"):
        monkeypatch.setattr(push_routes, name, {})
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_source", 100, raising=False)
    monkeypatch.setattr(push_routes.c, "notif_push_max_total", 100)
    monkeypatch.setattr(push_routes.c, "notif_push_max_per_client", 5)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_subscribe", 1000)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_prefs", 1000)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_validate", 1000)
    monkeypatch.setattr(push_routes.c, "notif_rate_limit_client_error", 1000)
    notifications._notif_history.clear()
    return fresh_db


@pytest.mark.parametrize("literal", ["Infinity", "-Infinity", "1e400", "NaN"])
def test_nonfinite_pref_tiers_are_dropped_on_the_preferences_route(push_world, literal):
    """S3-1: PUT /api/push/preferences answers 200 and drops the tier."""
    body = ('{"prefs":{"degraded_tps_tier":' + literal
            + '},"client_id":"c_inf","auth":"' + VICTIM_AUTH + '"}')
    response = TestClient(app).put(
        "/api/push/preferences", content=body,
        headers={"Content-Type": "application/json"})
    assert response.status_code == 200, (literal, response.status_code, response.text)
    assert response.json() == {"ok": True}


def test_a_nonfinite_pref_tier_does_not_log_an_error(push_world, caplog):
    """S3-1: the constant 500 also emitted an unsuppressed ERROR traceback."""
    body = ('{"prefs":{"degraded_tps_tier":Infinity},"client_id":"c_inf",'
            '"auth":"' + VICTIM_AUTH + '"}')
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        response = TestClient(app).put(
            "/api/push/preferences", content=body,
            headers={"Content-Type": "application/json"})
    assert response.status_code == 200
    errors = [record.getMessage() for record in caplog.records
              if record.levelno >= logging.ERROR]
    assert not errors, f"a dropped pref tier logged an ERROR: {errors[:2]}"


@pytest.mark.parametrize("literal", ["Infinity", "-Infinity", "1e400", "NaN"])
def test_nonfinite_pref_tiers_are_dropped_on_the_subscribe_route(push_world, literal):
    """S3-1: POST /api/push/subscribe accepts the body and drops the tier."""
    tag = literal.replace("-", "n").lower()
    body = (
        '{"endpoint":"https://fcm.googleapis.com/fcm/send/' + tag
        + '","keys":{"p256dh":"' + P256DH + '","auth":"' + VICTIM_AUTH
        + '"},"client_id":"c_inf_sub","prefs":{"degraded_tps_tier":'
        + literal + '}}'
    )
    response = TestClient(app).post(
        "/api/push/subscribe", content=body,
        headers={"Content-Type": "application/json"})
    assert response.status_code == 200, (literal, response.status_code, response.text)
    assert response.json() == {"ok": True}


# ── S3-2 / S7-1: the served OpenAPI declares the proof and the source bucket ─


@pytest.mark.parametrize("path", ["/api/notifications", "/api/push/validate"])
def test_push_read_routes_publish_the_required_auth_header(path):
    """The served OpenAPI must declare the header the route actually reads."""
    params = app.openapi()["paths"][path]["get"].get("parameters", [])
    assert any(
        p.get("in") == "header" and p.get("name", "").lower() == "x-push-auth"
        for p in params
    ), f"{path} requires X-Push-Auth but its OpenAPI parameters are {params!r}"


def test_push_read_descriptions_require_the_proof_for_authority():
    """Preference, scope, and a true validate answer are proof-gated."""
    spec = app.openapi()["paths"]
    notifications = spec["/api/notifications"]["get"]["description"]
    validate = spec["/api/push/validate"]["get"]["description"]
    assert "X-Push-Auth" in notifications
    assert "unfiltered and unscoped" in notifications, notifications
    assert "X-Push-Auth" in validate
    assert "valid: false" in validate, validate


@pytest.mark.parametrize(("method", "path"), [
    ("post", "/api/push/subscribe"),
    ("delete", "/api/push/subscribe"),
    ("put", "/api/push/preferences"),
    ("get", "/api/notifications"),
    ("post", "/api/client-error"),
])
def test_every_address_keyed_push_operation_publishes_the_source_bucket(method, path):
    """The served rate-limit sentence names the real bucket, not a raw IP."""
    description = app.openapi()["paths"][path][method]["description"]
    assert "per client source" in description, (method, path, description)
    assert "IPv6 /64" in description, (method, path, description)
    assert "per IP" not in description, (method, path, description)


def test_the_http_route_threads_the_declared_header_to_the_proof(push_world):
    """FastAPI's declared parameter is the one source the handler reads."""
    import backend.notifications as notifications

    body = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/threaded",
        "keys": {"p256dh": P256DH, "auth": VICTIM_AUTH},
        "client_id": "c_threaded",
        "prefs": {"enabled": False},
    }
    client = TestClient(app)
    assert client.post("/api/push/subscribe", json=body).status_code == 200
    from datetime import UTC, datetime, timedelta

    notifications._notif_history.append({
        "id": "n1",
        "timestamp": (datetime.now(UTC) + timedelta(seconds=1)).isoformat(),
        "model_key": "OpenAI::gpt-test", "event_type": "offline",
        "message": "m", "body": "b",
    })
    with_proof = client.get("/api/notifications",
                            params={"client_id": "c_threaded"},
                            headers={"X-Push-Auth": VICTIM_AUTH})
    without_proof = client.get("/api/notifications",
                               params={"client_id": "c_threaded"})
    assert with_proof.status_code == 200
    assert with_proof.json()["history"] == [], (
        "the declared X-Push-Auth parameter was not threaded to the handler")
    assert [n["id"] for n in without_proof.json()["history"]] == ["n1"]
    notifications._notif_history.clear()


# ── S3-3: the drain is a deadline, not transport death ──────────────────────


class _CloseScriptWS:
    """A registered socket whose close drains at a scripted delay."""

    def __init__(self, *, close_delay: float = 0.0, send_delay: float = 1.0,
                 frames: list[dict] | None = None, host: str = "203.0.113.9"):
        self.client = SimpleNamespace(host=host)
        self.headers: dict[str, str] = {}
        self.close_delay = close_delay
        self.send_delay = send_delay
        self.frames = list(frames or [])
        self.closed: list[int] = []
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def send_text(self, _text: str):
        await asyncio.sleep(self.send_delay)

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append(code)
        if self.close_delay:
            await asyncio.sleep(self.close_delay)

    async def receive(self):
        if self.frames:
            return self.frames.pop(0)
        return {"type": "websocket.disconnect", "code": 1000}


def _fast_ws(monkeypatch, *, stalled: float = 0.2, send_timeout: float = 0.05):
    monkeypatch.setattr(ws_mod, "WS_TRANSPORT_CLOSE_TIMEOUT", 0.05)
    monkeypatch.setattr(ws_mod, "WS_STALLED_CLOSE_TIMEOUT", stalled, raising=False)
    monkeypatch.setattr(st.c, "ws_send_timeout", send_timeout, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections", 10, raising=False)
    monkeypatch.setattr(st.c, "ws_max_connections_per_ip", 1, raising=False)


def test_the_stalled_close_deadline_outlives_the_shipped_keepalive():
    """S3-3: the explicit stalled bound is longer than normal close + keepalive."""
    assert ws_mod.WS_STALLED_CLOSE_TIMEOUT > ws_mod.WS_TRANSPORT_CLOSE_TIMEOUT
    # Dockerfile: UVICORN_WS_PING_INTERVAL=30, UVICORN_WS_PING_TIMEOUT=90.
    assert ws_mod.WS_STALLED_CLOSE_TIMEOUT > 30 + 90


def test_drain_timeout_does_not_release_admission_while_close_is_still_pending(monkeypatch):
    """S3-3 (audit case): the drain must not free a slot the transport owns."""
    _fast_ws(monkeypatch)

    async def scenario():
        mgr = WSManager()
        ws = _CloseScriptWS(close_delay=0.5)
        assert await mgr.connect(ws, "203.0.113.9") is ws
        mgr._retire(ws, 1013, "send timeout")
        await asyncio.sleep(0.06)  # past WS_TRANSPORT_CLOSE_TIMEOUT
        assert mgr._charged() == 1, "admission was released while close() was still pending"
        assert mgr._charged_for("203.0.113.9") == 1

    asyncio.run(scenario())


def test_a_broadcast_timeout_keeps_the_source_charged_past_the_drain(monkeypatch):
    """S3-3 (R): a non-reading peer's same-source handshake is refused past 10 s."""
    _fast_ws(monkeypatch)

    async def scenario():
        mgr = WSManager()
        ws = _CloseScriptWS(close_delay=1.0, send_delay=1.0)
        assert await mgr.connect(ws, "203.0.113.9") is ws
        await mgr.broadcast({"type": "test"})
        assert mgr._charged() == 1
        await asyncio.sleep(0.06)  # the normal drain deadline
        assert mgr._charged_for("203.0.113.9") == 1
        replacement = _CloseScriptWS()
        assert await mgr.connect(
            replacement, "203.0.113.9",
        ) is AdmissionReject.MAX_CONNECTIONS_PER_IP, (
            "a replacement was admitted while the old socket's close was parked")
        assert not replacement.accepted, (
            "an over-cap handshake was accepted instead of answered with 403")
        assert mgr._charged() == 1

    asyncio.run(scenario())


def test_a_close_that_completes_after_the_drain_releases_at_the_stalled_deadline(monkeypatch):
    """S3-3 (R late success): a resumed close still releases, by the explicit bound."""
    _fast_ws(monkeypatch, stalled=0.2, send_timeout=0.5)

    async def scenario():
        mgr = WSManager()
        ws = _CloseScriptWS(close_delay=0.1)
        assert await mgr.connect(ws, "203.0.113.9") is ws
        mgr._begin_drain(ws)
        assert await mgr.close_bounded(ws, 1013, "test") is True
        # The normal timer already fired while close() was parked, so the
        # stalled deadline owns the release; the close success is a bound, not
        # an immediate free.
        await asyncio.sleep(0.05)
        assert mgr._charged() == 1
        await asyncio.sleep(0.15)
        assert mgr._charged() == 0, "the stalled-close deadline never released the slot"

    asyncio.run(scenario())


def test_an_endpoint_close_on_a_paused_transport_stays_charged_past_the_drain(monkeypatch):
    """S3-3 (E): the endpoint's 1009 path is an accepted close, not a free slot."""
    _fast_ws(monkeypatch)
    monkeypatch.setattr(ws_mod, "is_allowed_origin", lambda _origin: True)
    mgr = WSManager()
    monkeypatch.setattr(ws_mod, "ws_mgr", mgr)
    oversized = {"type": "websocket.receive", "bytes": b"x" * (10 * 1024 + 1)}

    async def scenario():
        ws = _CloseScriptWS(close_delay=1.0, frames=[oversized])
        await ws_mod.websocket_endpoint(ws)
        assert ws.closed == [1009]
        await asyncio.sleep(0.06)  # past WS_TRANSPORT_CLOSE_TIMEOUT
        assert mgr._charged_for("203.0.113.9") == 1, (
            "the endpoint's paused close released its admission slot")
        replacement = _CloseScriptWS()
        assert await mgr.connect(
            replacement, "203.0.113.9",
        ) is AdmissionReject.MAX_CONNECTIONS_PER_IP
        assert not replacement.accepted, (
            "an over-cap handshake was accepted instead of answered with 403")

    asyncio.run(scenario())


def test_a_successful_close_releases_at_the_normal_drain(monkeypatch):
    """S3-3 (N): close success clears pending, so the normal 10 s drain fires."""
    _fast_ws(monkeypatch, send_timeout=0.5)

    async def scenario():
        mgr = WSManager()
        ws = _CloseScriptWS(close_delay=0.01)
        assert await mgr.connect(ws, "203.0.113.9") is ws
        mgr._begin_drain(ws)
        assert await mgr.close_bounded(ws, 1013, "test") is True
        assert mgr._charged() == 1
        await asyncio.sleep(0.03)
        assert mgr._charged() == 1, "a successful close freed the slot before the drain"
        await asyncio.sleep(0.04)
        assert mgr._charged() == 0, "the normal drain never released a successful close"

    asyncio.run(scenario())


# ── S3-4: one constant-time proof owner for reads, writes, and the trim ─────


def _endpoint(tag: str) -> str:
    return f"https://fcm.googleapis.com/fcm/send/{tag}"


def _subscribe(endpoint: str, client_id: str, auth: str, prefs: dict | None):
    from test_push_read_auth import _subscribe as subscribe

    return subscribe(endpoint, client_id, auth, prefs)


def _spy_on_comparator(monkeypatch):
    real = validation.hmac.compare_digest
    calls: list[tuple[str, str]] = []

    def spy(left, right):
        calls.append((left, right))
        return real(left, right)

    monkeypatch.setattr(validation.hmac, "compare_digest", spy)
    return calls


def test_push_write_proof_uses_the_shared_constant_time_comparator(push_world, monkeypatch):
    """S3-4: PUT must compare the secret like the read path does."""
    assert _subscribe(
        _endpoint("victim"), "c_victim", VICTIM_AUTH, {"enabled": True}
    ).status_code == 200

    from test_push_read_auth import _request

    calls = _spy_on_comparator(monkeypatch)
    response = asyncio.run(push_routes.handle_push_update_prefs(
        _request("/api/push/preferences"),
        PushUpdatePrefsBody(
            prefs={"enabled": True}, client_id="c_victim", auth=VICTIM_AUTH,
        ),
    ))
    assert response.status_code == 200
    assert calls, "write proof compared the secret with SQL equality, not the constant-time comparator"


def test_push_delete_proof_uses_the_shared_constant_time_comparator(push_world, monkeypatch):
    """S3-4 (DELETE): the unsubscribe proof must compare in constant time."""
    from test_push_read_auth import _request

    from backend.schemas import PushUnsubscribeBody

    assert _subscribe(
        _endpoint("victim"), "c_victim", VICTIM_AUTH, {"enabled": True}
    ).status_code == 200

    calls = _spy_on_comparator(monkeypatch)
    response = asyncio.run(push_routes.handle_push_unsubscribe(
        _request("/api/push/subscribe"),
        PushUnsubscribeBody(client_id="c_victim", auth=VICTIM_AUTH),
    ))
    assert response.status_code == 200
    assert calls, "DELETE proof compared the secret with SQL equality, not the constant-time comparator"


def test_the_per_client_trim_uses_the_shared_constant_time_comparator(push_world, monkeypatch):
    """S3-4 extension: the third SQL secret predicate is the per-client trim."""
    for index in range(5):
        assert _subscribe(
            _endpoint(f"trim-{index}"), "c_trim", VICTIM_AUTH, {"enabled": True}
        ).status_code == 200

    calls = _spy_on_comparator(monkeypatch)
    assert _subscribe(
        _endpoint("trim-5"), "c_trim", VICTIM_AUTH, {"enabled": True}
    ).status_code == 200
    assert calls, "the trim compared the secret with SQL equality, not the constant-time comparator"
    rows = [row for row in db_push.all_push_subs() if row["client_id"] == "c_trim"]
    assert len(rows) == 5, "the trim removed the wrong number of rows"


def test_a_guessed_client_id_cannot_trim_another_subscribers_rows(push_world):
    """S3-4: a wrong proof mutes/updates/deletes nothing, including the trim."""
    for index in range(5):
        assert _subscribe(
            _endpoint(f"victim-{index}"), "c_trim", VICTIM_AUTH, {"enabled": True}
        ).status_code == 200
    assert _subscribe(
        _endpoint("attacker"), "c_trim", WRONG_AUTH, {"enabled": False}
    ).status_code == 200
    victim_rows = [
        row for row in db_push.all_push_subs()
        if row["client_id"] == "c_trim" and row["keys"]["auth"] == VICTIM_AUTH
    ]
    assert len(victim_rows) == 5, "a guessed client_id trimmed another subscriber's rows"


def test_push_writes_never_put_the_auth_secret_in_a_sql_predicate():
    """S3-4: SQL equality is not a secret comparison, so it must not appear."""
    source = (ROOT / "backend" / "db_push.py").read_text(encoding="utf-8")
    assert "client_id = ? AND auth = ?" not in source, (
        "db_push.py still compares the auth secret with SQL equality")


# ── S3-5: only a validated ?v= is immutable ─────────────────────────────────


def test_a_bogus_static_version_is_not_marked_immutable():
    """S3-5: an arbitrary ?v= value must not be granted the immutable policy."""
    path = f"{st.c.static_url_prefix}/js/app.js"
    assert _cache_policy(path, b"v=deadbeef") != IMMUTABLE.encode()


@pytest.mark.parametrize("rel", ["icon-32.png", "js/app.js"])
def test_only_the_matching_static_version_is_immutable(fresh_db, rel):
    """S3-5: the static handler validates the version; unknown/missing revalidates."""
    client = TestClient(app)
    canonical = routes.static_asset_url(rel)
    matching = client.get(canonical, headers={"Accept-Encoding": "identity"})
    assert matching.status_code == 200
    assert matching.headers["cache-control"] == IMMUTABLE, canonical

    for url in (
        f"{st.c.static_url_prefix}/{rel}?v=deadbeef",
        f"{st.c.static_url_prefix}/{rel}",
        f"{st.c.static_url_prefix}/{rel}?v=",
        f"{st.c.static_url_prefix}/{rel}?x=1&v={canonical.rsplit('v=', 1)[1]}",
    ):
        response = client.get(url, headers={"Accept-Encoding": "identity"})
        assert response.status_code == 200, url
        assert response.headers["cache-control"] == "no-cache", (
            f"{url} was not revalidated")


# ── S3-6: the leaf documents the raw-bucket contract it implements ──────────


def test_the_leaf_documents_the_raw_bucket_contract_it_implements():
    """S3-6: absent/empty is one shared ``raw:``; unparseable is per spelling.

    The recheck refuted the audit's code-change direction: the shipped code and
    its two tests intentionally keep an unparseable spelling as its own bucket.
    The defect is the self-contradictory docstring (and the docs that repeat
    it), not ``ip_bucket``.
    """
    assert ip_bucket(None) == ip_bucket("") == "raw:"
    assert ip_bucket("not-an-address") == "raw:not-an-address"
    assert ip_bucket("other-garbage") == "raw:other-garbage"
    assert ip_bucket("GARBAGE") == "raw:GARBAGE"
    doc = inspect.getdoc(ip_bucket) or ""
    assert "raw:<text>" in doc, "the leaf docstring does not name its per-spelling bucket"
    assert "absent" in doc and "empty" in doc
    assert "all unknown callers share one" not in doc, (
        "the docstring still claims unparseable spellings share one bucket")


# ── S3-7: the bare-metal default is loopback; the proxy stays required ──────


def test_the_bare_metal_default_binds_loopback_and_keeps_the_proxy_required():
    """S3-7: the direct runner must not publish the pre-header port by default."""
    assert backend_main.DEFAULT_HOST == "127.0.0.1"
    # Empty/whitespace HOST is unset, not uvicorn's all-interface "".
    assert backend_main._runner_bind_host({}) == "127.0.0.1"
    assert backend_main._runner_bind_host({"HOST": ""}) == "127.0.0.1"
    assert backend_main._runner_bind_host({"HOST": "   "}) == "127.0.0.1"
    assert backend_main._runner_bind_host({"HOST": "0.0.0.0"}) == "0.0.0.0"
    assert "host=_runner_bind_host()" in (
        ROOT / "backend" / "main.py").read_text(encoding="utf-8")

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--host ${HOST:-0.0.0.0}" in dockerfile, (
        "the container's explicit 0.0.0.0 bind changed with the bare-metal default")
    deployment = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "hard requirement" in deployment
    assert "must never be published directly" in deployment
