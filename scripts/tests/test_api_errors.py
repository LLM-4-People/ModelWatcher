"""Test: API error responses are uniform across all routes.

Catches bug family #3: 422 returned {"detail":[...]} while handlers
returned {"error":"msg"} - external tools couldn't parse errors uniformly.

Runs fully in-process through Starlette's TestClient so the suite is
deterministic and does not depend on a live deployment. The optional
staging-instance contract lives in ``test_api_errors_integration.py`` and is
marked ``integration``; ``MW_INTEGRATION_URL`` never removes a case here.
"""
import json
import pathlib
import re
import unicodedata
import warnings

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.main import app
from backend.security import extract_stream_error, format_api_error

BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"
ROOT = pathlib.Path(__file__).resolve().parents[2]

# The TestClient emits a Starlette deprecation warning about httpx; it is
# environmental noise, not an application warning.
pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def _get_error(client, path):
    """Fetch a path that should error, return (status_code, body_dict)."""
    r = client.get(path)
    return r.status_code, r.json()


def test_400_handler_error_format(client):
    """Handler-level 400 returns {"error": "msg"}."""
    code, body = _get_error(client, "/api/metrics?type=invalid")
    assert code == 400
    assert "error" in body
    assert "detail" not in body


def test_422_validation_error_format(client):
    """FastAPI 422 validation returns {"error": "msg"} (not {"detail": [...]})."""
    code, body = _get_error(client, f"/api/audit?model={'x' * 300}")
    assert code == 422
    assert "error" in body
    assert "detail" not in body


def test_unparseable_body_is_the_shared_400_shape(client):
    """A body FastAPI's own parser rejects is a generic 400 in the shared shape.

    CPython's int-digit limit makes ``json.loads`` raise a plain ``ValueError``
    for a 5000-digit integer; FastAPI turns that into
    ``HTTPException(400, "There was an error parsing the body")`` and the app's
    hook maps it to ``{"error": string}``. That is outside the documented 422
    family, so it is pinned here: 400, one string field, and no echo of the
    submitted value.
    """
    content = b'{"message": ' + b"9" * 5000 + b"}"
    response = client.post("/api/client-error", content=content,
                           headers={"content-type": "application/json"})
    assert response.status_code == 400
    body = response.json()
    assert set(body) == {"error"}
    assert isinstance(body["error"], str) and body["error"]
    assert "9999" not in body["error"], "the rejected body must not be echoed"


def test_404_error_format(client):
    """404 returns {"error": "msg"} (not {"detail": "Not Found"})."""
    code, body = _get_error(client, "/api/nonexistent")
    assert code == 404
    assert "error" in body
    assert "detail" not in body


def test_400_empty_model(client):
    """Empty model param returns {"error": "msg"}."""
    code, body = _get_error(client, "/api/metrics?model=&type=card")
    assert code == 400
    assert "error" in body


def test_400_bad_since(client):
    """Bad 'since' param on /api/notifications returns {"error": "msg"}."""
    code, body = _get_error(client, "/api/notifications?since=not-a-date")
    assert code == 400
    assert "error" in body


def test_422_bad_float(client):
    """Bad float param on /api/metrics returns 422 with {"error": "msg"}."""
    code, body = _get_error(client, "/api/metrics?model=x&type=card&since=abc")
    assert code == 422
    assert "error" in body
    assert "detail" not in body


NUMERIC_QUERY_CASES = [
    "/api/metrics?model=x&type=card&buckets=0",
    "/api/metrics?model=x&type=card&buckets=-1",
    "/api/metrics?model=x&type=card&buckets=abc",
    "/api/metrics?model=x&type=card&buckets=501",
    "/api/metrics?model=x&type=history&limit=0",
    "/api/metrics?model=x&type=history&limit=5001",
    "/api/metrics?model=x&type=card&since=abc",
    "/api/metrics?model=x&type=history&before_id=0",
    "/api/audit?limit=abc",
    "/api/audit?since=abc",
]


@pytest.mark.parametrize("path", NUMERIC_QUERY_CASES)
def test_numeric_query_bounds_have_one_contract(client, path):
    """One parser, one contract: out-of-bound numerics are 422 ``{"error"}``.

    Regression: the route declared typed bounds (422) while the handler re-parsed
    the raw string (400). The same input therefore answered two different
    status/body contracts depending on which layer saw it, and the handler's
    error branches were unreachable over HTTP.
    """
    code, body = _get_error(client, path)
    assert code == 422, (path, code, body)
    assert set(body) == {"error"}, (path, body)
    assert body["error"], (path, body)


def test_client_error_endpoint_accepts_and_logs(client):
    """POST /api/client-error must return 200, not crash on an undefined name.

    Regression: the handler used a bare ``c`` instead of ``st.c`` for the
    configured rate limit, raising NameError on every report.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        r = client.post(
            "/api/client-error",
            json={
                "message": "regression probe",
                "source": "test_api_errors.py",
                "line": 1,
                "col": 1,
                "stack": "",
                "type": "error",
                "url": "/",
                "ua": "pytest",
            },
        )
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_client_error_endpoint_rejects_empty_message(client):
    """Empty client-error messages are rejected with the uniform error shape."""
    r = client.post("/api/client-error", json={"message": "   "})
    assert r.status_code == 400
    assert r.json() == {"error": "Missing message"}


def test_no_bare_dict_returns_in_push_handlers():
    """push_routes.py should not return bare dicts (should use orjson_response)."""
    text = (BACKEND / "push_routes.py").read_text()
    assert 'return {"ok": True}' not in text, "push_routes.py should use orjson_response, not bare dict returns"
    assert 'return {"ok": True,' not in text, "push_routes.py should use orjson_response, not bare dict returns"


def test_error_response_helper_exists():
    """The shared HTTP module owns error_response(); route modules import it."""
    shared = (BACKEND / "http_utils.py").read_text()
    assert "def error_response(" in shared
    for route_module in ("routes.py", "push_routes.py"):
        assert "error_response" in (BACKEND / route_module).read_text()
    # Domain modules return payloads and raise for invalid input; the adapter
    # maps that to an HTTP status, so notifications.py has no error_response.
    assert "error_response" not in (BACKEND / "notifications.py").read_text()


def test_no_raw_jsonresponse_error_in_handlers():
    """No JSONResponse({"error":...}) outside error_response definition."""
    for i, line in enumerate((BACKEND / "push_routes.py").read_text().splitlines(), 1):
        if 'JSONResponse({"error"' in line:
            pytest.fail(f"push_routes.py:{i} uses raw JSONResponse error instead of error_response()")


# ── Provider error tags are allowlisted, not echoed ────────────────────────
#
# error.code / error.type is provider-controlled text. It used to be appended
# verbatim as " [<tag>]" and published on the unauthenticated dashboard, in
# notification bodies, and in the retry log - so a provider could put a key, PII,
# or a newline there and have it served verbatim.

_UNSAFE_TAGS = [
    "sk-live-SECRETKEY1234567890",
    "bad\nFAKE LOG",
    "bad\r\nFAKE LOG",
    "bad\x00\x1b\x9b\x85line",
    "ACME-PII-1234",
    "Rate_Limit_Exceeded",  # same enum, wrong case: the allowlist is exact
]


def _assert_no_published_text(msg: str, tag: str) -> None:
    assert "[" not in msg and "]" not in msg, f"unknown tag emitted a bracket: {msg!r}"
    assert "sk-" not in msg
    assert tag not in msg
    assert "\n" not in msg and "\r" not in msg
    assert "\ufffd" not in msg
    assert all(unicodedata.category(ch) not in {"Cc", "Cf", "Zl", "Zp"} for ch in msg), msg


@pytest.mark.parametrize("tag", _UNSAFE_TAGS)
@pytest.mark.parametrize("field", ["code", "type"])
def test_unknown_provider_error_tag_is_never_published(field, tag):
    """Only the enum values in _ERROR_TEMPLATES may become a '[...]' tag."""
    msg, trace = format_api_error(401, json.dumps({"error": {field: tag}}))
    assert trace is None
    _assert_no_published_text(msg, tag)


@pytest.mark.parametrize("tag", _UNSAFE_TAGS)
def test_unknown_stream_error_tag_is_never_published(tag):
    """Stream errors use the same policy as HTTP errors."""
    msg, trace = extract_stream_error({"error": {"type": tag}})
    assert trace is None
    _assert_no_published_text(msg, tag)


@pytest.mark.parametrize("status,body,expected", [
    (429, {"code": "rate_limit_exceeded"},
     "HTTP 429: Rate limit exceeded [rate_limit_exceeded]"),
    (401, {"type": "authentication_error"},
     "HTTP 401: Authentication failed [authentication_error]"),
    (429, {"status": "RESOURCE_EXHAUSTED"},
     "HTTP 429: Rate limit exceeded [RESOURCE_EXHAUSTED]"),
    (429, {"code": 429}, "HTTP 429: Rate limit exceeded"),
])
def test_known_provider_error_tags_are_still_published(status, body, expected):
    """The allowlist keeps the operator-facing enum tags that are useful."""
    msg, trace = format_api_error(status, json.dumps({"error": body}))
    assert trace is None
    assert msg == expected


def test_known_stream_error_tag_is_still_published():
    msg, _ = extract_stream_error({"error": {"type": "overloaded_error"}})
    assert msg == "Stream error: Server overloaded [overloaded_error]"


@pytest.mark.parametrize("suffix,tagged", [
    ("\u2028", True),   # Zl: dropped by single_line, enum still recognizable
    ("\x00", True),     # Cc: dropped
    ("\x1b", True),     # Cc: dropped
    ("\u202e", True),   # Cf: dropped
    ("\n", False),      # whitespace control becomes a space, so the enum no longer matches
    ("\r", False),
    ("\t", False),
])
def test_provider_control_bytes_never_ride_along_with_a_known_enum(suffix, tagged):
    """single_line runs before the allowlist check, so no byte tags along."""
    msg, _ = format_api_error(429, json.dumps({"error": {"code": "rate_limit_exceeded" + suffix}}))
    expected = "HTTP 429: Rate limit exceeded" + (" [rate_limit_exceeded]" if tagged else "")
    assert msg == expected
    assert all(unicodedata.category(ch) not in {"Cc", "Cf", "Zl", "Zp"} for ch in msg)



# ── OpenAPI publishes the contract the handlers actually implement ──────────
#
# FastAPI generated its stock HTTPValidationError ({"detail": [...]}) for every
# operation with parameters, while _validation_exception_handler rewrote every
# 422 to {"error": ...}. A generated client (or Swagger "Try it out") read
# detail[0].msg and found nothing. main.py now rewrites the finished document at
# one choke point; no route can publish a different 422.


def _openapi_operations_with_422(schema):
    ops = []
    for path, item in schema["paths"].items():
        for method, operation in item.items():
            if not isinstance(operation, dict):
                continue
            if "422" in operation.get("responses", {}):
                ops.append((method.upper(), path, operation))
    return ops


def test_openapi_declares_the_error_object_for_every_422(client):
    schema = client.get("/api/openapi.json").json()

    assert "HTTPValidationError" not in json.dumps(schema), (
        "the served document still advertises FastAPI's detail[] shape")

    from backend.main import ErrorResponse

    assert schema["components"]["schemas"]["ErrorResponse"] == ErrorResponse.model_json_schema()

    operations = _openapi_operations_with_422(schema)
    assert len(operations) >= 10, operations
    for method, path, operation in operations:
        content = operation["responses"]["422"]["content"]["application/json"]["schema"]
        assert content == {"$ref": "#/components/schemas/ErrorResponse"}, (
            f"{method} {path} declares a different 422 body: {content}")


def test_real_422_body_validates_against_the_declared_model(client):
    """The declared schema and the emitted body are the same object."""
    from backend.main import ErrorResponse

    resp = client.get("/api/metrics?buckets=0")
    assert resp.status_code == 422
    body = resp.json()
    assert set(body) == {"error"}
    ErrorResponse.model_validate(body)
    assert "buckets" in body["error"]


def _openapi_error_responses(schema):
    """Yield ``(method, path, code, response)`` for every declared 4xx/5xx."""
    for path, item in schema["paths"].items():
        for method, operation in item.items():
            if not isinstance(operation, dict):
                continue
            for code, response in operation.get("responses", {}).items():
                if not isinstance(code, str) or not isinstance(response, dict):
                    continue
                if code in ("4XX", "5XX") or (
                        len(code) == 3 and code[0] in ("4", "5")
                        and code.isdigit()):
                    yield method.upper(), path, code, response


def test_openapi_declares_a_json_schema_for_every_error_response(client):
    """No declared 4xx/5xx may be content-less; the two status 503s differ."""
    schema = client.get("/api/openapi.json").json()
    from backend.main import ErrorResponse, StatusResponse

    components = schema["components"]["schemas"]
    assert components["ErrorResponse"] == ErrorResponse.model_json_schema()
    assert components["StatusResponse"] == StatusResponse.model_json_schema()

    error_ref = {"$ref": "#/components/schemas/ErrorResponse"}
    status_ref = {"$ref": "#/components/schemas/StatusResponse"}
    counts = {"ErrorResponse": 0, "StatusResponse": 0}
    for method, path, code, response in _openapi_error_responses(schema):
        content = response.get("content")
        assert content, f"{method} {path} {code} declares no response body"
        declared = content.get("application/json", {}).get("schema")
        assert isinstance(declared, dict), (
            f"{method} {path} {code} has no JSON schema: {content}")
        expected = (status_ref
                    if code == "503" and path.rstrip("/") in ("/health", "/livez")
                    else error_ref)
        assert declared == expected, (
            f"{method} {path} {code} declares {declared}, expected {expected}")
        counts[expected["$ref"].rsplit("/", 1)[-1]] += 1

    assert counts.get("StatusResponse") == 2, counts
    assert counts.get("ErrorResponse", 0) >= 39, counts


def test_the_error_schema_walk_preserves_existing_content():
    """A route's own schema is never overwritten; only content-less responses fill."""
    from backend.main import _install_error_response_schema

    synthetic = FastAPI()
    custom = {"type": "object", "properties": {"custom": {"type": "string"}}}

    @synthetic.get(
        "/custom",
        responses={400: {
            "description": "custom",
            "content": {"application/json": {"schema": custom}},
        }},
    )
    def _custom():
        return {"ok": True}

    @synthetic.get("/plain", responses={400: {"description": "plain"}})
    def _plain():
        return {"ok": True}

    @synthetic.get("/health", responses={503: {"description": "degraded"}})
    def _health():
        return {"status": "ok"}

    @synthetic.get("/other", responses={503: {"description": "unavailable"}})
    def _other():
        return {"status": "ok"}

    _install_error_response_schema(synthetic)
    paths = synthetic.openapi()["paths"]
    error_ref = {"$ref": "#/components/schemas/ErrorResponse"}
    status_ref = {"$ref": "#/components/schemas/StatusResponse"}

    assert paths["/custom"]["get"]["responses"]["400"]["content"][
        "application/json"]["schema"] == custom
    assert paths["/plain"]["get"]["responses"]["400"]["content"][
        "application/json"]["schema"] == error_ref
    assert paths["/health"]["get"]["responses"]["503"]["content"][
        "application/json"]["schema"] == status_ref
    assert paths["/other"]["get"]["responses"]["503"]["content"][
        "application/json"]["schema"] == error_ref


# ── A 422 names a field, never Pydantic's body offset ──────────────────────
#
# ``json_invalid`` puts the byte offset in ``loc``, so joining every loc part
# published ``Invalid 15: JSON decode error`` - a "field" that changed with the
# malformed input. A non-object body has no field part at all and printed the
# bare sentence with no subject. One builder now names the body instead.

_MALFORMED_BODIES = [
    (b"{", "Invalid request body:"),
    (b'{"message": "x"', "Invalid request body:"),
    (b"[]", "Invalid request body:"),
    (b"null", "Invalid request body:"),
    (b"42", "Invalid request body:"),
    (b'{"message": 123}', "Invalid message:"),
]


@pytest.mark.parametrize(("raw", "subject"), _MALFORMED_BODIES)
def test_malformed_body_422_names_the_body_not_an_offset(client, raw, subject):
    response = client.post("/api/client-error", content=raw,
                           headers={"content-type": "application/json"})
    assert response.status_code == 422, (raw, response.text)
    body = response.json()
    assert set(body) == {"error"}, (raw, body)
    assert isinstance(body["error"], str) and body["error"], (raw, body)
    assert subject in body["error"], (raw, body)
    assert not re.search(r"Invalid \d+", body["error"]), (
        raw, "the 422 published a loc offset as a field name", body)


def test_nested_body_field_422_keeps_its_path(client):
    """The field filter removes container/offset tokens, not real paths."""
    response = client.post("/api/push/subscribe", json={
        "endpoint": "https://fcm.googleapis.com/fcm/send/round10",
        "keys": {"p256dh": 1, "auth": "x"},
        "client_id": "c_abcd1234",
    })
    assert response.status_code == 422, response.text
    body = response.json()
    assert set(body) == {"error"}
    assert body["error"].startswith("Invalid keys.p256dh:"), body


def test_invalid_since_names_the_published_cause(client, monkeypatch):
    """The 400 and the OpenAPI description quote one owner-owned string."""
    from backend import http_utils, notifications

    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    response = client.get("/api/notifications", params={"since": "abc"})
    assert response.status_code == 400, response.text
    assert response.json() == {"error": notifications.ERR_SINCE}

    description = client.get("/api/openapi.json").json()[
        "paths"]["/api/notifications"]["get"]["responses"]["400"]["description"]
    assert notifications.ERR_SINCE in description


# ── before_id is a declared parameter and pages equal-timestamp rows ────────


def test_openapi_declares_before_id_for_history_pagination(client):
    schema = client.get("/api/openapi.json").json()
    params = {p["name"]: p for p in schema["paths"]["/api/metrics"]["get"]["parameters"]}

    assert "before_id" in params, "the composite cursor's second half is undeclared"
    assert "integer" in json.dumps(params["before_id"]["schema"])
    assert params["before_id"]["in"] == "query"


def test_history_pagination_cursor_pages_equal_timestamps(fresh_db):
    """A spec-driven page 2 must use (before, before_id) and lose no row."""
    from fastapi.testclient import TestClient

    from backend import db
    from backend.config import reload_config
    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    reload_config()
    key = "Api::pagination"
    model_cache[key] = make_cache_entry(first_ts_epoch=1800000000.0, _scores_version=1)
    try:
        for i in range(3):
            db.insert_result(key, {
                "ts_epoch": 1800000000.0,
                "timestamp": "2027-01-15T08:00:00Z",
                "test_type": "benchmark",
                "available": True,
                "success": True,
                "degraded": False,
                "tps": 50.0,
                "ttft_ms": 100.0,
                "request_id": f"same-{i}",
            })
        db.commit()

        http = TestClient(app)
        page1 = http.get(f"/api/metrics?model={key}&type=history&limit=2&test_type=benchmark").json()
        assert len(page1["history"]) == 2
        assert page1["has_more"] is True
        cursor = page1["history"][-1]

        # Timestamp-only cursors drop every remaining row that shares the epoch.
        timestamp_only = http.get(
            f"/api/metrics?model={key}&type=history&limit=2&test_type=benchmark"
            f"&before={cursor['ts_epoch']}").json()
        assert timestamp_only["history"] == []
        assert timestamp_only["has_more"] is False

        page2 = http.get(
            f"/api/metrics?model={key}&type=history&limit=2&test_type=benchmark"
            f"&before={cursor['ts_epoch']}&before_id={cursor['row_id']}").json()
        assert [row["request_id"] for row in page2["history"]] == ["same-0"]
        assert page2["has_more"] is False

        seen = {row["request_id"] for row in page1["history"]} | {row["request_id"] for row in page2["history"]}
        assert seen == {"same-0", "same-1", "same-2"}, "composite pagination dropped a row"
    finally:
        model_cache.pop(key, None)


# ── Every response, including an unhandled 500, carries the header policy ───


def _assert_security_headers(response):
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("x-frame-options") == "SAMEORIGIN"
    assert response.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert response.headers.get("cache-control") == "no-cache"


def test_unhandled_500_carries_security_headers():
    """ServerErrorMiddleware sits outside SecurityHeadersMiddleware.

    The global Exception handler therefore applies the shared builder itself;
    before that, an unhandled crash shipped zero security headers.
    """
    from fastapi.testclient import TestClient

    from backend.main import app as backend_app

    path = "/__contract_test/unhandled"

    def _boom():
        raise RuntimeError("boom")

    backend_app.add_api_route(path, _boom, methods=["GET"], include_in_schema=False)
    try:
        resp = TestClient(backend_app, raise_server_exceptions=False).get(path)
    finally:
        backend_app.router.routes[:] = [
            route for route in backend_app.router.routes
            if getattr(route, "path", None) != path
        ]

    assert resp.status_code == 500
    assert resp.json() == {"error": "Internal Server Error"}
    _assert_security_headers(resp)


def test_404_and_400_keep_security_headers(client):
    for path, expected in (("/api/nonexistent", 404), ("/api/metrics?type=invalid", 400)):
        resp = client.get(path)
        assert resp.status_code == expected
        _assert_security_headers(resp)


# ── The model param has one rule across the three endpoints ─────────────────


@pytest.mark.parametrize("path", [
    "/api/metrics?model=",
    "/api/audit?model=",
    "/api/model-info?model=",
])
def test_explicitly_empty_model_is_rejected_everywhere(client, path):
    resp = client.get(path)
    assert resp.status_code == 400
    assert resp.json() == {"error": "Invalid model"}


def test_model_info_absent_model_is_the_collection(client):
    resp = client.get("/api/model-info")
    assert resp.status_code == 200


# ── (type, test_type, view) acceptance matrix ───────────────────────────────


@pytest.mark.parametrize("response_type,test_type,view,expected", [
    ("card", "benchmark", "speed", 200),
    ("card", "health", "speed", 400),
    ("card", "benchmark", "health", 400),
    ("modal", "benchmark", "speed", 200),
    ("modal", "health", "health", 200),
    ("modal", "benchmark", "health", 400),
    ("history", "benchmark", "speed", 200),
    ("history", "health", "speed", 200),
    ("history", "health", "health", 200),
    ("history", "benchmark", "health", 400),
])
def test_metrics_acceptance_matrix(fresh_db, response_type, test_type, view, expected):
    """Card is benchmark-only; modal/history accept health; the health view needs health data."""
    from fastapi.testclient import TestClient

    from backend.metrics import make_cache_entry
    from backend.state import model_cache

    key = "Api::matrix"
    model_cache[key] = make_cache_entry(
        recent_history=[{
            "ts_epoch": 1000.0, "test_type": "benchmark", "available": True,
            "success": True, "degraded": False, "tps": 50.0, "ttft_ms": 100.0,
        }],
        first_ts_epoch=1000.0,
        _scores_version=1,
    )
    try:
        resp = TestClient(app).get(
            f"/api/metrics?model={key}&type={response_type}"
            f"&test_type={test_type}&view={view}&buckets=4")
    finally:
        model_cache.pop(key, None)

    assert resp.status_code == expected, resp.text
    if expected == 400:
        assert resp.json()["error"]


# ── docs/API.md states the enforced contract ────────────────────────────────


def test_api_doc_states_the_enforced_contract():
    """The reference and the code share one acceptance matrix and error shape."""
    text = (ROOT / "docs" / "API.md").read_text()
    assert "`modal` and `history` accept both" in text
    assert "`health` is modal-only and requires `test_type=health`" in text
    assert "silently clamped to it" in text
    assert "`before_id`" in text
    assert "ErrorResponse" in text
    assert "validate_per_minute" in text


def test_unknown_well_formed_model_key_is_a_404(client):
    """The documented 404 for an unknown model is real on both read shapes.

    `NoSuch::model` passes model-key validation (non-empty, within the length
    bound), so the miss is resolved by the response builder, not the validator.
    """
    for shape in ("card", "modal", "history"):
        code, body = _get_error(client, f"/api/metrics?model=NoSuch::model&type={shape}")
        assert code == 404, (shape, code, body)
        assert body == {"error": "Model not found"}


# ── The served OpenAPI document declares the 404 and the real causes ────────
#
# /api/metrics answered 404 for a well-formed unknown model while the route
# declared only 400, and the published 400 descriptions attributed request-body
# validation failures (422) to the handler. A generated client could not branch
# on either contract.


def test_openapi_declares_the_metrics_404(client):
    schema = client.get("/api/openapi.json").json()
    responses = schema["paths"]["/api/metrics"]["get"]["responses"]
    assert "404" in responses, sorted(responses)
    assert "Model not found" in responses["404"]["description"]
    # The declaration is true: the handler returns exactly that status.
    code, body = _get_error(client, "/api/metrics?model=NoSuch::model")
    assert code == 404
    assert body == {"error": "Model not found"}


def test_openapi_documents_blank_message_and_auth_causes(client):
    """400 descriptions name what the handler rejects, not 422 body failures."""
    schema = client.get("/api/openapi.json").json()
    client_error_400 = schema["paths"]["/api/client-error"]["post"]["responses"]["400"]
    assert "Blank message" in client_error_400["description"]
    assert "422" in client_error_400["description"]

    prefs_400 = schema["paths"]["/api/push/preferences"]["put"]["responses"]["400"]
    assert "auth" in prefs_400["description"]
    assert "422" in prefs_400["description"]

    # The split is real: a missing field and a non-object body are 422, while a
    # blank message is the handler's 400.
    assert client.post("/api/client-error", json={}).status_code == 422
    assert client.post("/api/client-error", json={"message": "   "}).status_code == 400
    prefs = client.put("/api/push/preferences", json={"prefs": "not-an-object"})
    assert prefs.status_code == 422, prefs.text


def test_openapi_says_until_is_inclusive(client):
    """`until` is enforced as `<=`; the parameter description said `before`."""
    schema = client.get("/api/openapi.json").json()
    params = schema["paths"]["/api/metrics"]["get"]["parameters"]
    until = next(p for p in params if p["name"] == "until")
    assert "at or before" in until["description"]
    assert "only results before" not in until["description"]


# ── `since` selects instants, not ISO spellings ─────────────────────────────
#
# The history filter compared ISO strings lexicographically, so `+05:00` and
# `-05:00` spellings of one instant landed on opposite sides of the cutoff and
# the same request returned a different number of entries.


def test_notifications_since_compares_instants_not_spellings(monkeypatch):
    from datetime import UTC, datetime, timedelta, timezone

    from backend import http_utils, notifications

    now = datetime.now(UTC).replace(microsecond=0)
    notifications._notif_history.clear()
    for i, age in enumerate((180, 120, 60)):
        notifications._notif_history.append({
            "id": i,
            "timestamp": (now - timedelta(seconds=age)).isoformat(),
            "model_key": "P::m",
            "event_type": "offline",
            "message": f"m{i}",
            "body": "",
        })
    cutoff = now - timedelta(seconds=90)
    spellings = {
        "utc": cutoff.isoformat(),
        "zulu": cutoff.isoformat().replace("+00:00", "Z"),
        "east": cutoff.astimezone(timezone(timedelta(hours=5))).isoformat(),
        "west": cutoff.astimezone(timezone(timedelta(hours=-5))).isoformat(),
    }
    monkeypatch.setattr(http_utils, "_CLIENT_ID_LOOKUP_TIMES", {})
    monkeypatch.setattr("backend.routes.check_client_id_lookup", lambda request, limit: None)
    client = TestClient(app)
    ids = {}
    try:
        for label, value in spellings.items():
            response = client.get("/api/notifications", params={"since": value})
            assert response.status_code == 200, (label, response.text)
            ids[label] = [n["id"] for n in response.json()["history"]]
    finally:
        notifications._notif_history.clear()
    assert {tuple(value) for value in ids.values()} == {(2,)}, (
        f"one instant must select one set of entries, got {ids}")


# ── Documented push status causes are the ones the handlers can produce ─────


def test_push_preference_400_causes_are_the_handlers_real_ones(client, fresh_db):
    """An out-of-range tier is clamped; the 400s are auth and target misses."""
    clamped = client.put("/api/push/preferences", json={
        "endpoint": "https://fcm.googleapis.com/fcm/send/contract",
        "prefs": {"degraded_tps_tier": 99},
    })
    assert clamped.status_code == 200, clamped.text
    assert clamped.json() == {"ok": True}

    missing_auth = client.put("/api/push/preferences", json={
        "client_id": "c_00000001", "prefs": {}})
    assert missing_auth.status_code == 400
    assert missing_auth.json() == {"error": "Missing auth key"}

    invalid_auth = client.put("/api/push/preferences", json={
        "client_id": "c_00000001", "auth": "!!!", "prefs": {}})
    assert invalid_auth.status_code == 400
    assert invalid_auth.json() == {"error": "Invalid auth key encoding"}

    no_target = client.put("/api/push/preferences", json={"prefs": {}})
    assert no_target.status_code == 400
    assert no_target.json() == {"error": "Missing endpoint and client_id"}

    description = client.get("/api/openapi.json").json()[
        "paths"]["/api/push/preferences"]["put"]["responses"]["400"]["description"]
    lowered = description.lower()
    assert "auth" in lowered and "endpoint" in lowered and "client_id" in lowered
    assert "out-of-range" not in lowered
    assert "invalid prefs values" not in lowered


def test_push_subscribe_503_names_the_table_full_cause(client, fresh_db, monkeypatch):
    """The handler's second 503 (storage cap) must be declared."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from backend import db_push, push_routes

    private_key = ec.generate_private_key(ec.SECP256R1())
    p256dh = base64.urlsafe_b64encode(
        private_key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
        )
    ).rstrip(b"=").decode()
    auth = base64.urlsafe_b64encode(b"0123456789abcdef").rstrip(b"=").decode()

    monkeypatch.setattr(db_push, "get_push_sub_on_write", lambda endpoint: None)
    monkeypatch.setattr(
        db_push, "upsert_push_sub_bounded",
        lambda *args, **kwargs: db_push.PUSH_SUBSCRIBE_FULL,
    )

    body = {
        "endpoint": "https://fcm.googleapis.com/fcm/send/contract",
        "keys": {"p256dh": p256dh, "auth": auth},
        "client_id": "c_00000002",
    }
    monkeypatch.setattr(push_routes, "push_available", False)
    unavailable = client.post("/api/push/subscribe", json=body)
    assert unavailable.status_code == 503
    assert unavailable.json() == {"error": "Push not available"}

    monkeypatch.setattr(push_routes, "push_available", True)
    response = client.post("/api/push/subscribe", json=body)
    assert response.status_code == 503
    assert response.json() == {"error": "Push subscription limit reached"}

    description = client.get("/api/openapi.json").json()[
        "paths"]["/api/push/subscribe"]["post"]["responses"]["503"]["description"]
    assert "max_total" in description or "table" in description.lower()
