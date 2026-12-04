"""Round-14 transport contracts: declared push statuses and the parse-400 owner.

F3: every status a push handler can answer with must be declared by its own
OpenAPI operation. ``DELETE /api/push/subscribe`` and
``PUT /api/push/preferences`` answered 500 when the durable store refused the
write, while their operations declared only 400/429 - a generated client could
not know the status was possible. The 500 descriptions are now generated from
the same constants the handlers return, and the coverage test drives every
failure branch instead of trusting a hand-written status list.

F4: the framework's parser-level 400 is not a handler cause. Its wording has
one owner (``main.BODY_PARSE_400_MESSAGE``); the test drives a real undecodable
body on every body route and requires the answer to equal that owner, so a
framework reword fails here instead of silently rotting the OpenAPI and
``docs/API.md`` sentences. A schema violation stays a 422 and is never
described as a parse failure.
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

import backend.db as db
import backend.db_push as db_push
import backend.main as main
import backend.push_routes as push_routes
import backend.push_service as push_service
from backend import state as st
from backend.http_utils import error_response
from backend.schemas import (
    PushKeys,
    PushSubscribeBody,
    PushTestBody,
    PushUnsubscribeBody,
    PushUpdatePrefsBody,
)

ROOT = Path(__file__).resolve().parents[2]
AUTH = base64.urlsafe_b64encode(b"0123456789abcdef").decode().rstrip("=")
_RATE_BUCKETS = ("_subscribe_times", "_unsubscribe_times", "_prefs_update_times",
                 "_push_test_times")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _valid_p256dh() -> str:
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    key = ec.generate_private_key(ec.SECP256R1())
    return _b64(key.public_key().public_bytes(
        Encoding.X962, PublicFormat.UncompressedPoint))


def _request(ip: str = "127.0.0.1") -> Request:
    return Request({
        "type": "http",
        "method": "POST",
        "path": "/api/push",
        "headers": [],
        "query_string": b"",
        "client": (ip, 1234),
    })


def _declared(method: str, path: str) -> set[str]:
    return set(main.app.openapi()["paths"][path][method]["responses"])


def _status(response) -> int:
    return getattr(response, "status_code", 200)


def _assert_declared(method: str, path: str, response, expected: int) -> None:
    """The handler's answer is the expected one AND its operation declares it."""
    status = _status(response)
    assert status == expected, (method, path, status, getattr(response, "body", response))
    declared = _declared(method, path)
    assert str(status) in declared, (
        f"{method.upper()} {path} answers {status} but declares {sorted(declared)}")
    if status >= 400:
        body = json.loads(response.body)
        assert set(body) == {"error"}, body
        assert isinstance(body["error"], str) and body["error"]


async def _refused_write(*_args, **_kwargs):
    """A durable write the store refused (shutdown or a failed transaction)."""
    return False, False


def _write_returning(value):
    async def fake(*_args, **_kwargs):
        return value, False

    return fake


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def push_state(monkeypatch):
    """A push adapter that can reach every branch without a live database."""
    monkeypatch.setattr(push_routes, "push_available", True)
    for name in _RATE_BUCKETS:
        monkeypatch.setattr(push_routes, name, {})
    return monkeypatch


# ── F3: every reachable failure status is declared on its operation ─────────


def test_push_subscribe_declares_every_status_it_returns(push_state):
    monkeypatch = push_state
    path, method = "/api/push/subscribe", "post"
    good = {"endpoint": "https://fcm.googleapis.com/fcm/send/x",
            "keys": PushKeys(p256dh=_valid_p256dh(), auth=AUTH),
            "client_id": "c_00000001"}

    def call(**overrides):
        body = PushSubscribeBody(**{**good, **overrides})
        return _run(push_routes.handle_push_subscribe(_request(), body))

    _assert_declared(method, path, call(endpoint="http://plain.example/x"), 400)

    with monkeypatch.context() as patch:
        patch.setattr(push_routes, "check_rate_limit",
                      lambda *_a, **_k: error_response("Rate limited", 429))
        _assert_declared(method, path, call(), 429)

    with monkeypatch.context() as patch:
        patch.setattr(db, "run_write", _write_returning(db_push.PUSH_SUBSCRIBE_CONFLICT))
        _assert_declared(method, path, call(), 409)

    with monkeypatch.context() as patch:
        patch.setattr(db, "run_write", _write_returning(db_push.PUSH_SUBSCRIBE_FULL))
        _assert_declared(method, path, call(), 503)

    with monkeypatch.context() as patch:
        patch.setattr(db, "run_write", _refused_write)
        refused = call()
    _assert_declared(method, path, refused, 500)
    assert json.loads(refused.body) == {"error": push_routes.ERR_SAVE_SUB_FAILED}

    with monkeypatch.context() as patch:
        patch.setattr(push_routes, "push_available", False)
        _assert_declared(method, path, call(), 503)


def test_push_unsubscribe_declares_every_status_it_returns(push_state):
    monkeypatch = push_state
    path, method = "/api/push/subscribe", "delete"

    def call(**fields):
        return _run(push_routes.handle_push_unsubscribe(
            _request(), PushUnsubscribeBody(**fields)))

    _assert_declared(method, path, call(), 400)

    with monkeypatch.context() as patch:
        patch.setattr(push_routes, "check_rate_limit",
                      lambda *_a, **_k: error_response("Rate limited", 429))
        _assert_declared(method, path, call(client_id="c_00000001", auth=AUTH), 429)

    with monkeypatch.context() as patch:
        patch.setattr(db, "run_write", _refused_write)
        refused = call(client_id="c_00000001", auth=AUTH)
    _assert_declared(method, path, refused, 500)
    assert json.loads(refused.body) == {"error": push_routes.ERR_REMOVE_SUB_FAILED}


def test_push_preferences_declares_every_status_it_returns(push_state):
    monkeypatch = push_state
    path, method = "/api/push/preferences", "put"

    def call(**fields):
        return _run(push_routes.handle_push_update_prefs(
            _request(), PushUpdatePrefsBody(**fields)))

    _assert_declared(method, path, call(prefs={}), 400)

    with monkeypatch.context() as patch:
        patch.setattr(push_routes, "check_rate_limit",
                      lambda *_a, **_k: error_response("Rate limited", 429))
        _assert_declared(method, path,
                         call(prefs={}, client_id="c_00000001", auth=AUTH), 429)

    with monkeypatch.context() as patch:
        patch.setattr(db, "run_write", _refused_write)
        refused = call(prefs={}, client_id="c_00000001", auth=AUTH)
    _assert_declared(method, path, refused, 500)
    assert json.loads(refused.body) == {"error": push_routes.ERR_UPDATE_PREFS_FAILED}


def test_push_test_declares_every_status_it_returns(push_state):
    monkeypatch = push_state
    path, method = "/api/push/test", "post"
    monkeypatch.setattr(push_service, "vapid_private", "test-key")

    def call(endpoint=""):
        return _run(push_routes.handle_push_test(_request(), PushTestBody(endpoint=endpoint)))

    _assert_declared(method, path, call(""), 400)

    with monkeypatch.context() as patch:
        patch.setattr(push_routes, "check_rate_limit",
                      lambda *_a, **_k: error_response("Rate limited", 429))
        _assert_declared(method, path, call("https://fcm.googleapis.com/fcm/send/x"), 429)

    with monkeypatch.context() as patch:
        patch.setattr(push_routes, "push_available", False)
        _assert_declared(method, path, call("https://fcm.googleapis.com/fcm/send/x"), 503)

    def unreachable(**_kwargs):
        raise ConnectionError("push service unreachable")

    with monkeypatch.context() as patch:
        patch.setattr(db_push, "get_push_sub_on_write",
                      lambda endpoint: {"endpoint": endpoint, "keys": {}})
        patch.setattr(st, "webpush", unreachable, raising=False)
        failed = call("https://fcm.googleapis.com/fcm/send/x")
    _assert_declared(method, path, failed, 502)
    assert json.loads(failed.body) == {"error": push_routes.ERR_DELIVERY_FAILED}


def test_push_validate_declares_every_status_it_returns(push_state):
    monkeypatch = push_state
    path, method = "/api/push/validate", "get"

    bad = _run(push_routes.handle_push_validate(_request(), "c_a\x00b"))
    _assert_declared(method, path, bad, 400)

    with monkeypatch.context() as patch:
        patch.setattr(push_routes, "check_client_id_lookup",
                      lambda *_a, **_k: error_response("Rate limited", 429))
        limited = _run(push_routes.handle_push_validate(_request(), "c_00000001"))
    _assert_declared(method, path, limited, 429)


def test_vapid_key_declares_its_unavailable_status(push_state):
    push_state.setattr(push_routes, "push_available", False)
    _assert_declared("get", "/api/vapid-key", push_routes.handle_vapid_key(), 503)


def test_the_declared_status_set_has_a_negative_control():
    """A fabricated status is not declared, so the coverage check is not vacuous."""
    assert "418" not in _declared("delete", "/api/push/subscribe")
    assert "500" in _declared("delete", "/api/push/subscribe")
    assert "500" in _declared("put", "/api/push/preferences")
    assert "500" not in _declared("post", "/api/push/test")


def test_push_status_descriptions_name_the_handler_message():
    """A declared status's wording is generated from the handler's constant."""
    spec = main.app.openapi()
    cases = (
        ("post", "/api/push/subscribe", "500", push_routes.ERR_SAVE_SUB_FAILED),
        ("delete", "/api/push/subscribe", "500", push_routes.ERR_REMOVE_SUB_FAILED),
        ("put", "/api/push/preferences", "500", push_routes.ERR_UPDATE_PREFS_FAILED),
        ("post", "/api/push/test", "502", push_routes.ERR_DELIVERY_FAILED),
        ("post", "/api/push/test", "503", push_routes.ERR_PUSH_UNAVAILABLE),
        ("post", "/api/push/subscribe", "409", push_routes.ERR_ENDPOINT_CONFLICT),
        ("post", "/api/push/subscribe", "429", push_routes.ERR_SOURCE_SUB_LIMIT),
        ("post", "/api/push/subscribe", "503", push_routes.ERR_SUB_LIMIT),
        ("get", "/api/vapid-key", "503", push_routes.ERR_PUSH_UNAVAILABLE),
    )
    for method, path, status, message in cases:
        description = spec["paths"][path][method]["responses"][status]["description"]
        assert message in description, (method, path, status, description)


# ── F4: the parser-level 400 has one owner and is not a schema failure ──────

_PARSE_PROBE = b'{"probe": ' + b"9" * 5000 + b"}"
_BODY_ROUTES = (
    ("post", "/api/client-error"),
    ("post", "/api/push/subscribe"),
    ("post", "/api/push/test"),
    ("put", "/api/push/preferences"),
)


@pytest.mark.parametrize("method,path", _BODY_ROUTES)
def test_an_undecodable_body_is_the_documented_parse_400(method, path):
    client = TestClient(main.app)
    response = client.request(method, path, content=_PARSE_PROBE,
                              headers={"content-type": "application/json"})
    assert response.status_code == 400, (path, response.status_code, response.text)
    assert response.json() == {"error": main.BODY_PARSE_400_MESSAGE}
    description = main.app.openapi()["paths"][path][method]["responses"]["400"]["description"]
    assert main.BODY_PARSE_400_MESSAGE in description, (path, description)
    assert "not a handler cause" in description, (path, description)


def test_the_parse_400_wording_has_one_owner():
    """No backend module restates the framework's message."""
    literal = main.BODY_PARSE_400_MESSAGE
    hits = [
        f"{path.name}:{number}"
        for path in (ROOT / "backend").glob("*.py")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if literal in line
    ]
    assert len(hits) == 1, hits
    assert hits[0].startswith("main.py:"), hits


def test_a_schema_violation_is_not_described_as_a_parse_failure():
    client = TestClient(main.app)
    response = client.post("/api/client-error", json={"message": 5})
    assert response.status_code == 422
    assert "Invalid message" in response.json()["error"]
    assert main.BODY_PARSE_400_MESSAGE not in response.json()["error"]
    # The parse sentence is attached to the 400 declaration only; the 422
    # declaration describes schema validation and must not claim it.
    for method, path in _BODY_ROUTES:
        responses = main.app.openapi()["paths"][path][method]["responses"]
        assert main.BODY_PARSE_400_MESSAGE not in responses["422"].get("description", ""), path
