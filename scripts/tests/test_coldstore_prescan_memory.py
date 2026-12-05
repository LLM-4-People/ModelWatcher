"""Memory-bounded cold prescan: structural skeleton and the string budget.

Reproductions this module locks:

* the previous slow path materialised ~3.2M string-replacement pieces from a
  legal 64k-row string chunk (VmHWM +545 MB, over the 512 MB container);
* a 64k x 52-text chunk parses to a ~500-730 MB object graph even when the
  structural token budget is satisfied;
* the empty-string separator bomb must stop at the separator budget, not after
  copying the whole payload.

The string cap is shared with ``encode_rows`` so a fold cannot store a chunk
the reader refuses.
"""
from __future__ import annotations

import hashlib
import sqlite3
import time
import tracemalloc
import zlib

import _cold_helpers as h
import pytest

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config

DAY = 86_400.0
KEY = "Prescan::model"


def _meta(raw: bytes, *, row_count: int, stored_cap: int = 0,
          period_start: float = 0.0) -> dict:
    payload = zlib.compress(raw, 9)
    return {
        "kind": coldstore.KIND_TEST_RESULT,
        "model_key": KEY,
        "test_type": "benchmark",
        "period_start": period_start,
        "period_seconds": int(DAY),
        "encoding_version": coldstore.ENCODING_VERSION,
        "codec": "zlib",
        "payload": payload,
        "payload_len": len(payload),
        "payload_sha256": hashlib.sha256(raw).digest(),
        "row_count": row_count,
        "decode_row_cap": stored_cap,
        "min_ts": None,
        "max_ts": None,
        "max_success_ts": None,
        "min_id": 0,
        "max_id": 0,
    }


def _text_document(rows: int, values: int, cell: bytes = b'"x"') -> tuple:
    """A conforming v2 document with ``values`` string cells per row."""
    columns = ("id", "ts_epoch", "timestamp", "provider",
               *(f"t{index}" for index in range(values)))
    inner = b",".join([cell] * values)
    body = [b"[" + str(index + 1).encode() + b',0.0,"t",null,' + inner + b"]"
            for index in range(rows)]
    raw = (
        b'{"v":2,"cols":[' + b",".join(
            b'"' + name.encode() + b'"' for name in columns) + b'],"rows":['
        + b",".join(body) + b"]}"
    )
    return raw, columns


def _refused_before_parse(monkeypatch, meta, columns, match):
    parsed = []

    def sentinel(data):
        parsed.append(len(data))
        raise AssertionError("orjson.loads was reached")

    monkeypatch.setattr(coldstore.orjson, "loads", sentinel)
    with pytest.raises(coldstore.ColdChunkCorrupt, match=match):
        coldstore.decode_chunk(meta, columns)
    assert parsed == []


def test_a_wide_text_document_is_refused_before_parse_with_small_peak(
        fresh_db, monkeypatch):
    """64k x 52 text is 3.4M strings, ~500-730 MB if parsed; refuse first."""
    raw, columns = _text_document(64_000, 52)
    meta = _meta(raw, row_count=64_000, stored_cap=64_000)
    tracemalloc.start()
    try:
        with pytest.raises(coldstore.ColdChunkCorrupt, match="string budget"):
            coldstore._prescan_document(raw, meta, columns)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024, f"prescan peak {peak / 2**20:.1f} MiB"
    _refused_before_parse(monkeypatch, meta, columns, "string budget")


def test_the_empty_string_bomb_stops_on_the_separator_budget(
        fresh_db, monkeypatch):
    """Early exit must happen while the skeleton is still small."""
    raw = (
        b'{"v":2,"cols":["id"],"rows":[[' + b",".join(
            [b'""'] * 13_600_000) + b"]]}"
    )
    assert 40_000_000 < len(raw) < st.MAX_DECODE_BYTES
    meta = _meta(raw, row_count=1, stored_cap=1_000_000)
    tracemalloc.start()
    try:
        with pytest.raises(coldstore.ColdChunkCorrupt,
                           match=r"string budget|separator budget"):
            coldstore._prescan_document(raw, meta, ())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024, f"prescan peak {peak / 2**20:.1f} MiB"
    _refused_before_parse(monkeypatch, meta, (),
                          "string budget|separator budget")


def test_one_long_trace_with_many_quotes_is_one_string(fresh_db):
    """The quote screen must not turn escaped quotes into many strings."""
    trace = b'\\"' * 3_500_000
    raw = (b'{"v":2,"cols":["id","ts_epoch","timestamp","provider",'
           b'"error_trace"],"rows":[[1,0.0,"t",null,"' + trace + b'"]]}')
    meta = _meta(raw, row_count=1)
    tracemalloc.start()
    try:
        coldstore._prescan_document(raw, meta, ())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024, f"prescan peak {peak / 2**20:.1f} MiB"


def test_encode_refuses_a_chunk_over_the_string_cap(fresh_db):
    """A fold must not store a chunk its own reader refuses."""
    columns = ("id", "ts_epoch", "timestamp", "provider",
               *(f"t{index}" for index in range(50)))
    rows = []
    for index in range(64_000):
        row = {"id": index + 1, "ts_epoch": 1_700_000_000.0 + index,
               "timestamp": "t", "provider": "P"}
        for name in columns[4:]:
            row[name] = "text-value"
        rows.append(row)
    with pytest.raises(coldstore.ColdEncodingError,
                       match="string cold-chunk cap") as excinfo:
        coldstore.encode_verified(
            rows, KEY, "benchmark", columns=columns, codec="zlib", level=9)
    assert "metrics.cold_fold_max_rows" in str(excinfo.value)


def test_a_realistic_all_text_twenty_thousand_chunk_decodes(fresh_db):
    """The default 20k-row period with every text column filled still fits."""
    reload_config()
    start = 1_700_000_000.0
    columns = ("id", "ts_epoch", "timestamp", "provider",
               *(f"t{index}" for index in range(50)))
    rows = []
    for index in range(20_000):
        row = {"id": index + 1, "ts_epoch": start + index,
               "timestamp": "t", "provider": "P"}
        for name in columns[4:]:
            row[name] = "text-value"
        rows.append(row)
    chunk = coldstore.encode_rows(
        rows, KEY, "benchmark", columns=columns, codec="zlib", level=9)
    chunk["period_start"] = start
    chunk["period_seconds"] = int(DAY)
    decoded = coldstore.decode_chunk(chunk, columns)
    assert len(decoded) == 20_000
    assert decoded[-1]["t49"] == "text-value"


@pytest.fixture
def folded(fresh_db, monkeypatch):
    reload_config()
    cold_db.reset_generation()
    h.configure(monkeypatch, window=30 * DAY)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    start = float(int((time.time() - 40 * DAY) // DAY) * DAY)
    h.seed({KEY: [h.record(start + 60 * index) for index in range(3)]})
    assert h.fold()["rows"] == 3
    return start


def _legacy_cold_store(tmp_path, drop: str) -> sqlite3.Connection:
    """A current schema with one geometry column removed (pre-migration)."""
    conn = sqlite3.connect(tmp_path / f"legacy_{drop}.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA_SQL)
    conn.execute(f"ALTER TABLE cold_chunks DROP COLUMN {drop}")
    present = [row[1] for row in conn.execute("PRAGMA table_info(cold_chunks)")]
    values = {
        "kind": "test_result", "model_key": "P::legacy",
        "test_type": "benchmark", "period_start": 0.0,
        "period_seconds": 86_400, "codec": "zlib", "encoding_version": 1,
        "row_count": 7, "decode_row_cap": 7, "min_ts": 0.0, "max_ts": 60.0,
        "min_id": 1, "max_id": 7, "max_success_ts": None,
        "payload_len": 1, "payload_sha256": b"x", "payload": b"x",
    }
    names = [name for name in values if name in present]
    conn.execute(
        f"INSERT INTO cold_chunks ({','.join(names)}) "
        f"VALUES ({','.join('?' for _ in names)})",
        [values[name] for name in names],
    )
    return conn


@pytest.mark.parametrize("drop", ["decode_row_cap", "min_id"])
def test_boot_geometry_tolerates_a_pre_migration_table(tmp_path, drop):
    """Pre-v42 boot must not select a column the migration has not added yet.

    ``db._stored_cold_periods`` runs this before ``migrations.run_migrations``;
    an unconditional ``decode_row_cap`` (or any dropped optional geometry)
    raised ``OperationalError: no such column`` and broke every v1.1.x upgrade.
    """
    conn = _legacy_cold_store(tmp_path, drop)
    try:
        cold_db.validate_stored_cold_geometry(conn)
        assert db._stored_cold_periods(conn) == (86_400,)
    finally:
        conn.close()


@pytest.mark.parametrize("statement,params,strict", [
    ("decode_row_cap = ?", ("x",), True),
    ("min_ts = ?", ("x",), False),
])
def test_boot_geometry_covers_every_field(folded, statement, params, strict):
    """The boot scan selects every field, refusing only damaged geometry.

    A TEXT ``decode_row_cap`` leaves the reader without a provable row ceiling,
    so boot still refuses with the documented restore remedy. A stored
    timestamp bound is advisory metadata instead: a TEXT ``min_ts`` is UNKNOWN
    under ``coldstore.chunk_bound_state`` (S2-33-02 / S2-N1), so the same scan
    must accept the chunk and its payload must still decode and serve.
    """
    with db._write_lock:
        db._write_conn.execute(
            f"UPDATE cold_chunks SET {statement} WHERE model_key = ?",
            (*params, KEY))
        db._write_conn.commit()
    if strict:
        with (db._ReadConn() as conn,
              pytest.raises(RuntimeError, match="unreadable") as excinfo):
            cold_db.validate_stored_cold_geometry(conn)
        assert "Restore the pre-upgrade database pair" in str(excinfo.value)
        return
    with db._ReadConn() as conn:
        cold_db.validate_stored_cold_geometry(conn)
        chunk = conn.execute(
            "SELECT * FROM cold_chunks WHERE model_key = ?", (KEY,)
        ).fetchone()
        assert coldstore.chunk_bound_state(chunk, "min_ts") == (
            coldstore.BOUND_UNKNOWN)
        decoded = coldstore.decode_chunk(chunk, cold_db.cold_columns(conn))
    assert len(decoded) == 3
