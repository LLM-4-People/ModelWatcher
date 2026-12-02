"""The same uniform-error contract against an explicitly provided instance.

These cases are the only ones that may disappear when ``MW_INTEGRATION_URL``
is set: they are marked ``integration`` and skip together when it is unset.
Without a staging URL the in-process matrix in ``test_api_errors.py`` always
runs, which is what CI and a local run exercise in full.

No staging instance is configured in this repository; set the variable to a
disposable deployment.
"""
import httpx
import pytest
from _integration import INTEGRATION, INTEGRATION_URL, REQUIRES_URL

pytestmark = [INTEGRATION, REQUIRES_URL]

CASES = [
    ("/api/metrics?type=invalid", 400),
    ("/api/nonexistent", 404),
    ("/api/audit?model=" + "x" * 300, 422),
]


@pytest.mark.parametrize(("path", "expected"), CASES)
def test_uniform_error_shape_from_the_instance(path, expected):
    response = httpx.get(f"{INTEGRATION_URL}{path}", timeout=10.0)
    assert response.status_code == expected, (path, response.text)
    body = response.json()
    assert "error" in body, (path, body)
    assert "detail" not in body, (path, body)
