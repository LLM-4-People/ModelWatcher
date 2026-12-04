"""`verify_cold_store.py --dry-run` reports a refused group instead of raising.

A row the fold refuses (a non-finite metric, an out-of-range value) made
``_dry_run`` raise an unhandled ``ColdStoreError``: the operator's one read-only
preflight died with a traceback instead of naming the period that stops the
fold. These tests call the function itself, not the CLI process, so the
behaviour is pinned where it lives.
"""
import importlib.util
import time
from pathlib import Path

import _cold_helpers as h

from backend import db
from backend import state as st
from backend.config import reload_config

KEY = "Cold::model"


def _old_periods(days: float, count: int = 3) -> list[float]:
    start = float(int((time.time() - days * h.DAY) // 86_400) * 86_400)
    return [start + i * 86_400 for i in range(count)]


def _verify_module():
    script = (Path(__file__).resolve().parents[2]
              / "scripts" / "util" / "verify_cold_store.py")
    spec = importlib.util.spec_from_file_location(
        "verify_cold_store_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dry_run() -> int:
    module = _verify_module()
    conn = module._open_read_only(Path(db._db_path))
    try:
        code = module._dry_run(
            conn, int(st.c.raw_detail_window_seconds),
            int(st.c.cold_chunk_period_seconds), st.c.cold_codec,
            int(st.c.cold_codec_level),
        )
    finally:
        conn.close()
    return code


def test_dry_run_returns_zero_for_a_clean_due_period(
        fresh_db, monkeypatch, capsys):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = _old_periods(40, count=1)[0]
    h.seed({KEY: [h.record(start + 60 * index) for index in range(3)]})

    code = _dry_run()

    out = capsys.readouterr().out
    assert code == 0, out
    assert "verified=ok" in out
    assert "Traceback" not in out


def test_dry_run_reports_a_refused_group_and_checks_the_rest(
        fresh_db, monkeypatch, capsys):
    """A refused row is one named FAIL line; other groups are still checked."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    good = _old_periods(42, count=1)[0]
    bad = _old_periods(41, count=1)[0]
    h.seed({
        "Dry::good": [h.record(good + 60 * index) for index in range(2)],
        "Dry::bad": [h.record(bad + 60, tps=float("inf"))],
    })
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE test_results SET tps = ? WHERE model_key = ?",
            (float("inf"), "Dry::bad"))
        db._write_conn.commit()

    code = _dry_run()

    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL Dry::bad benchmark period=" in out
    assert "non-finite" in out
    assert "Dry::good" in out and "verified=ok" in out, (
        "one refused group stopped the other groups from being checked")
    assert "1 failure(s)" in out
    assert "Traceback" not in out


def test_dry_run_accepts_a_non_canonical_timestamp(
        fresh_db, monkeypatch, capsys):
    """A `Z` spelling used to make the preflight raise (and the fold refuse)."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = _old_periods(40, count=1)[0]
    text = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start + 60))
    h.seed({KEY: [h.record(start + 60, timestamp=text)]})

    code = _dry_run()

    out = capsys.readouterr().out
    assert code == 0, out
    assert "verified=ok" in out
    assert "Traceback" not in out
