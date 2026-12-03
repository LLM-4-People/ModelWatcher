"""Stored TEXT is decoded with replacement, not refused, at the connection.

sqlite3's default text factory raises ``OperationalError: Could not decode to
UTF-8`` inside ``fetch`` - before ``coltypes.stored_record_projection()`` can
see the row. A restored, imported, or bit-rotted cell could therefore refuse
startup and every history/chart request for that model. Every app connection
now shares one replacement decoder, and the projection sanitizes the result.
"""
from __future__ import annotations

import sqlite3
import time

from _config_helpers import loaded_config as _loaded_config  # noqa: F401 - pytest fixture

from backend import db


def _insert_raw_error_row(path, model_key: str) -> float:
    """Write the invalid UTF-8 encoding of U+D800 into a TEXT cell."""
    ts = time.time()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "INSERT INTO test_results "
            "(model_key, provider, ts_epoch, timestamp, available, success, "
            " test_type, error, degraded) "
            "VALUES (?, 'Provider', ?, ?, 1, 1, 'benchmark', "
            "        CAST(x'eda080' AS TEXT), 0)",
            (model_key, ts, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))),
        )
        conn.commit()
    finally:
        conn.close()
    return ts


def test_every_app_connection_uses_the_replacement_text_factory():
    conn = db._connect(":memory:")
    try:
        value = conn.execute("SELECT CAST(x'eda080' AS TEXT)").fetchone()[0]
    finally:
        conn.close()
    assert isinstance(value, str)
    assert value.endswith("\ufffd"), repr(value)


def test_invalid_utf8_in_a_stored_text_cell_is_replaced_not_fatal(fresh_db):
    # The loaders enumerate result rows, not the registry, so a literal key is
    # enough and the test does not depend on which registry fixture ran.
    key = "Provider::decoding"
    _insert_raw_error_row(fresh_db._db_path, key)

    recent = db.load_all_recent_history()
    latest = db.load_all_last_benchmark_results()
    page = db.get_model_history(key, limit=10)

    assert recent.get(key), "the startup loader dropped the row"
    assert key in latest
    assert page, "the history page returned nothing"
    for record in (recent[key][0], latest[key], page[0]):
        assert "\ufffd" in record["error"], record.get("error")
        assert "\x00" not in record["error"]
