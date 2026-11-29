"""Test: API error responses are uniform across all routes.

Catches bug family #3: 422 returned {"detail":[...]} while handlers
returned {"error":"msg"} - external tools couldn't parse errors uniformly.

Runs fully in-process through Starlette's TestClient so the suite is
deterministic and does not depend on a live deployment. Set
MW_INTEGRATION_URL to exercise an external instance instead.
"""
import os
import pathlib
import warnings

import pytest
from fastapi.testclient import TestClient

from backend.main import app

BASE = os.environ.get("MW_INTEGRATION_URL", "").rstrip("/")
BACKEND = pathlib.Path(__file__).resolve().parents[2] / "backend"

# The TestClient emits a Starlette deprecation warning about httpx; it is
# environmental noise, not an application warning.
pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(scope="module")
def client():
    if BASE:
        pytest.skip("Use the integration parametrization when MW_INTEGRATION_URL is set")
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
    for route_module in ("routes.py", "push_routes.py", "notifications.py"):
        assert "error_response" in (BACKEND / route_module).read_text()


def test_no_raw_jsonresponse_error_in_handlers():
    """No JSONResponse({"error":...}) outside error_response definition."""
    for i, line in enumerate((BACKEND / "push_routes.py").read_text().splitlines(), 1):
        if 'JSONResponse({"error"' in line:
            pytest.fail(f"push_routes.py:{i} uses raw JSONResponse error instead of error_response()")
