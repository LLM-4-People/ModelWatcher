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

from backend import cold_db, coldstore, db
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


class _NoFetchAllCursor:
    """A cursor that refuses materialisation of the whole chunk query."""

    def __init__(self, cursor):
        self._cursor = cursor

    def __iter__(self):
        return iter(self._cursor)

    def fetchall(self):
        raise AssertionError(
            "the audit must iterate the chunk cursor, not fetchall() it")

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _NoFetchAllConn:
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        cursor = self._conn.execute(sql, params)
        if "FROM cold_chunks" in sql and "SELECT *" in sql:
            return _NoFetchAllCursor(cursor)
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_audit_streams_the_chunk_cursor(fresh_db, monkeypatch, capsys):
    """``--audit`` must release each payload before reading the next."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = _old_periods(40, count=1)[0]
    h.seed({KEY: [h.record(start + 60 * index) for index in range(4)]})
    assert h.fold()["rows"] == 4

    def forbidden(*_args, **_kwargs):
        raise AssertionError("--audit materialised a decoded chunk list")

    # Neither the list decoder nor a list() over the iterator may pass: only
    # the row-by-row streaming loop keeps the audit's memory bounded.
    monkeypatch.setattr(coldstore, "decode_chunk", forbidden)
    real_chunk_iter = coldstore.decode_chunk_iter
    monkeypatch.setattr(
        coldstore, "decode_chunk_iter",
        lambda meta, columns: h.StreamOnlyIterator(
            real_chunk_iter(meta, columns)))

    module = _verify_module()
    conn = module._open_read_only(Path(db._db_path))
    try:
        code = module._audit(_NoFetchAllConn(conn))
    finally:
        conn.close()

    out = capsys.readouterr().out
    assert code == 0, out
    assert "1 chunk(s), 4 row(s)" in out
    assert "0 failure(s)" in out


def test_dry_run_reports_a_group_above_the_live_row_cap(
        fresh_db, monkeypatch, capsys):
    """The preflight must apply the fold's admission rule, not only encode.

    ``encode_rows`` records the chunk's own promise as ``max(rows, live_cap)``,
    so a 150-row period under a 100-row cap encodes and verifies even though
    the fold refuses it forever. The shared admission helper makes the
    preflight report the same named refusal and exit 1.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    start = _old_periods(40, count=1)[0]
    h.seed({KEY: [h.record(start + 60 * index) for index in range(101)]})

    fold = h.fold()
    assert fold["chunks"] == 0
    assert "live 100-row fold cap" in cold_db.cold_fold_refusals()[0]["last_error"]

    code = _dry_run()

    out = capsys.readouterr().out
    assert code == 1, out
    assert "FAIL" in out and "exceed the live 100-row fold cap" in out
    assert "verified=ok" not in out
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
