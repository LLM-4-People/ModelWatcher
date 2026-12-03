"""Stored audit JSON is data, not a boot precondition.

Reproduction: a single ``audit_results.suites_json`` row containing
``{not json`` made ``db_probe.get_latest_audit_results()`` raise during the
startup load, so the process could not boot. The same read also served a
non-list value verbatim, bypassing the writer's stored-JSON shape rule.
"""
from __future__ import annotations

import asyncio
import logging
import time
import unicodedata

import orjson
import pytest

import backend.db_probe as db_probe
from backend import db, routes, security
from backend.config import reload_config

KEY = "Audit::model"


@pytest.fixture
def stored_audit(fresh_db):
    reload_config()
    # The warning registry is per process; each test needs its own first read.
    # (A pre-fix tree has no registry at all - the read simply raises.)
    registry = getattr(db_probe, "_SUITES_DECODE_LOGGED", None)
    if registry is not None:
        registry.clear()
    with db._write_lock:
        db._write_conn.execute(
            "INSERT INTO audit_results (model_key, ts_epoch, passed, total, "
            "pass_rate, success, duration_ms, error, suites_json) "
            "VALUES (?, ?, 1, 1, 100.0, 1, 5, NULL, ?)",
            (KEY, time.time(), "{not json"),
        )
        db._write_conn.commit()
    return fresh_db


def _unsafe(text: str) -> bool:
    return any(unicodedata.category(ch) in security.UNSAFE_TEXT_CATEGORIES
               for ch in text)


def test_a_corrupt_audit_row_does_not_refuse_the_startup_load(stored_audit, caplog):
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        latest = db_probe.get_latest_audit_results()
    assert latest[KEY]["suites"] == []
    assert latest[KEY]["passed"] == 1
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert not _unsafe(errors[0]) and "\n" not in errors[0]

    # One line per cause, not one per read.
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        db_probe.get_latest_audit_results()
    assert [r for r in caplog.records if r.levelno == logging.ERROR] == []


def test_a_non_list_suites_value_is_not_served(stored_audit):
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE audit_results SET suites_json = ? WHERE model_key = ?",
            (orjson.dumps({"not": "a list"}).decode(), KEY),
        )
        db._write_conn.commit()
    assert db_probe.get_latest_audit_results()[KEY]["suites"] == []


def test_served_suites_reapply_the_stored_json_rule(stored_audit):
    stored = [{"name": "case", "detail": "a\u2028b\x00c", "nested": [1, 2.5]}]
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE audit_results SET suites_json = ? WHERE model_key = ?",
            (orjson.dumps(stored).decode(), KEY),
        )
        db._write_conn.commit()
    suites = db_probe.get_latest_audit_results()[KEY]["suites"]
    assert suites[0]["detail"] == "abc"
    assert not _unsafe(orjson.dumps(suites).decode())


def test_api_audit_answers_200_with_the_repaired_row(stored_audit):
    response = asyncio.run(routes.get_audit(None, None, 50, None))
    assert response.status_code == 200
    body = orjson.loads(response.body)
    assert body[KEY]["suites"] == []
