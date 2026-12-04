"""S3-R31-4: client-error coordinates are bounded before they reach a log line.

``ClientErrorBody.line``/``col`` were unbounded integers, so a 4,300-digit
value was parsed, accepted, and joined into one ``[CLIENT]`` WARNING record
(~8.7 KB against ~90 B normally). The schema now bounds both coordinates to a
signed 32-bit non-negative value; the oversized report is a 422 that never
reaches the handler.
"""
from __future__ import annotations

import json
import logging

import pytest
from _config_helpers import configured as _configured  # noqa: F401 - pytest fixture
from fastapi import FastAPI
from pydantic import ValidationError
from starlette.testclient import TestClient

from backend.config import reload_config
from backend.schemas import MAX_CLIENT_ERROR_COORD, MAX_CLIENT_ERROR_TEXT_LEN, ClientErrorBody

DIGITS_4300 = "9" * 4300


def _app():
    from backend.routes import handle_client_error

    app = FastAPI()
    app.add_api_route("/api/client-error", handle_client_error, methods=["POST"])
    return app


@pytest.fixture
def client_error_env(fresh_db, monkeypatch):
    reload_config()
    import backend.routes as routes

    monkeypatch.setattr(routes, "_client_error_times", {})
    return fresh_db


@pytest.mark.parametrize(("field", "value"), [
    ("line", -1),
    ("line", MAX_CLIENT_ERROR_COORD + 1),
    ("col", -1),
    ("col", MAX_CLIENT_ERROR_COORD + 1),
    ("line", json.loads(DIGITS_4300)),
])
def test_client_error_coordinates_are_bounded(field, value):
    with pytest.raises(ValidationError):
        ClientErrorBody(message="m", **{field: value})


def test_the_coordinate_bound_is_the_signed_32_bit_maximum():
    assert MAX_CLIENT_ERROR_COORD == 2**31 - 1
    model = ClientErrorBody(
        message="m", line=MAX_CLIENT_ERROR_COORD, col=0,
        source="app.js", stack="", type="error", url="", ua="")
    assert model.line == MAX_CLIENT_ERROR_COORD and model.col == 0


def test_a_4300_digit_coordinate_is_a_422_with_no_client_record(
        client_error_env, caplog):
    raw = (
        '{"message":"size-probe","source":"app.js","line":'
        f"{DIGITS_4300}" + ',"col":' + f"{DIGITS_4300}" + "}"
    ).encode()
    assert len(raw) > 8600

    with (caplog.at_level(logging.WARNING, logger="modelwatcher"),
          TestClient(_app()) as client):
        response = client.post(
            "/api/client-error", content=raw,
            headers={"content-type": "application/json"})

    assert response.status_code == 422, response.text
    records = [record for record in caplog.records
               if "[CLIENT]" in record.getMessage()]
    assert records == [], "an invalid coordinate still wrote a client log record"


def test_a_normal_report_writes_one_small_record(client_error_env, caplog):
    payload = {
        "message": "m" * MAX_CLIENT_ERROR_TEXT_LEN,
        "source": "a" * MAX_CLIENT_ERROR_TEXT_LEN,
        "line": MAX_CLIENT_ERROR_COORD,
        "col": MAX_CLIENT_ERROR_COORD,
        "stack": "s" * MAX_CLIENT_ERROR_TEXT_LEN,
        "type": "error",
        "url": "u" * MAX_CLIENT_ERROR_TEXT_LEN,
        "ua": "g" * MAX_CLIENT_ERROR_TEXT_LEN,
    }

    with (caplog.at_level(logging.WARNING, logger="modelwatcher"),
          TestClient(_app()) as client):
        response = client.post("/api/client-error", json=payload)

    assert response.status_code == 200, response.text
    records = [record for record in caplog.records
               if record.getMessage().startswith("[CLIENT]")]
    assert len(records) == 1, [record.getMessage()[:80] for record in records]
    composed = records[0].getMessage()
    # scrub_urls bounds each text field to MAX_SINGLE_LINE_LEN (512 bytes); the
    # coordinates add at most 21 characters, so the record stays small.
    assert len(composed.encode()) < 4096, len(composed.encode())
    assert f":{MAX_CLIENT_ERROR_COORD}:{MAX_CLIENT_ERROR_COORD}" in composed
