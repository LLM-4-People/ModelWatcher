"""Trust boundaries around stored results and cold chunks.

Reproductions this module locks (all observed before the fixes):

* a 156 KB lzma payload expanded to 1 GiB and allocated ~2.1 GiB of RSS before
  any validation;
* a digest-valid top-level array or a string ``ts_epoch`` raised
  ``AttributeError``/``TypeError`` through the startup reconcile (the boot
  ended with ``FATAL: startup state reconciliation did not commit``);
* chunk metadata drove range and archive decisions without ever being compared
  with the rows it described, and a payload's own ``model_key`` overwrote the
  chunk's key;
* a stored string metric was served by history, and ``archived_by`` was echoed
  verbatim;
* model keys carrying newlines/ESC/NUL forged extra log lines.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import lzma
import re
import time
import tracemalloc
import unicodedata
import zlib
from datetime import UTC, datetime
from pathlib import Path

import _cold_helpers as h
import orjson
import pytest
from _registry_fixtures import register_models

from backend import cold_db, coldstore, coltypes, db, security, stats
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry

KEY = "Harden::model"
DAY = 86_400.0


def _seed_and_fold(key: str, monkeypatch, *, rows: int = 6):
    reload_config()
    cold_db.reset_generation()
    h.configure(monkeypatch, window=30 * DAY)
    # The shipped ceiling is 5000; a test-only 100 makes the row/byte caps
    # reachable without a 40 MB payload while still exercising the same rule.
    # Retry headroom is exercised separately.
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    start = float(int((time.time() - 40 * DAY) // DAY) * DAY)
    h.seed({key: [h.record(start + 60 * i, tps=30.0 + i, ttft_ms=100.0 + i)
                  for i in range(rows)]})
    assert h.fold()["rows"] == rows
    return start


@pytest.fixture
def folded(fresh_db, monkeypatch):
    start = _seed_and_fold(KEY, monkeypatch)
    register_models(KEY)
    return start


def _chunk(key: str = KEY) -> dict:
    with db._ReadConn() as conn:
        return dict(conn.execute(
            "SELECT * FROM cold_chunks WHERE model_key = ?", (key,)
        ).fetchone())


def _store_payload(chunk: dict, raw: bytes) -> None:
    payload = zlib.compress(raw, 9)
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE cold_chunks SET payload = ?, payload_len = ?, payload_sha256 = ? "
            "WHERE kind = ? AND model_key = ? AND test_type = ? AND period_start = ?",
            (payload, len(payload), hashlib.sha256(raw).digest(),
             chunk["kind"], chunk["model_key"], chunk["test_type"],
             chunk["period_start"]),
        )
        db._write_conn.commit()
    coldstore.clear_cache()


def _mutate_document(mutator=None, *, document=None, key: str = KEY) -> dict:
    chunk = _chunk(key)
    doc = orjson.loads(zlib.decompress(chunk["payload"]))
    if document is not None:
        doc = document
    elif mutator is not None:
        mutator(doc)
    _store_payload(chunk, orjson.dumps(doc))
    return chunk


def _tamper_metadata(statement: str, params=(), key: str = KEY) -> None:
    with db._write_lock:
        changed = db._write_conn.execute(
            f"UPDATE cold_chunks SET {statement} WHERE model_key = ?",
            (*params, key),
        ).rowcount
        db._write_conn.commit()
    assert changed == 1
    coldstore.clear_cache()


def _assert_refused(chunk: dict) -> None:
    with pytest.raises(coldstore.ColdStoreError):
        coldstore.decode_chunk(chunk, cold_db.cold_columns())


# ── 1. Decompression bombs ─────────────────────────────────────────────────


def _bomb_meta(codec: str, size: int = 1 << 30) -> dict:
    """A digest-correct payload whose decoded form is ``size`` zero bytes."""
    digest = hashlib.sha256()
    block = b"\0" * (1 << 20)
    parts = []
    if codec == "lzma":
        compressor = lzma.LZMACompressor(preset=0)
        for _ in range(size >> 20):
            digest.update(block)
            parts.append(compressor.compress(block))
        parts.append(compressor.flush())
    else:
        compressor = zlib.compressobj(9)
        for _ in range(size >> 20):
            digest.update(block)
            parts.append(compressor.compress(block))
        parts.append(compressor.flush())
    payload = b"".join(parts)
    return {
        "kind": coldstore.KIND_TEST_RESULT,
        "model_key": KEY,
        "test_type": "benchmark",
        "period_start": 0.0,
        "period_seconds": int(DAY),
        "encoding_version": coldstore.ENCODING_VERSION,
        "codec": codec,
        "payload": payload,
        "payload_len": len(payload),
        "payload_sha256": digest.digest(),
        "row_count": 1,
        "min_ts": 0.0,
        "max_ts": 0.0,
        "min_id": 1,
        "max_id": 1,
        "max_success_ts": None,
    }


@pytest.mark.parametrize("codec", ["zlib", "lzma"])
def test_compression_bomb_is_refused_before_it_expands(fresh_db, monkeypatch, codec):
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)  # 800 KiB decoded cap
    monkeypatch.setattr(st.c, "max_retries", 0)
    meta = _bomb_meta(codec)
    root_cap, byte_cap = coldstore.decoded_limits()
    assert (root_cap, byte_cap) == (100, 100 * 8192)

    tracemalloc.start()
    try:
        with pytest.raises(coldstore.ColdChunkCorrupt, match="cap"):
            coldstore.decode_chunk(meta, ())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 16 * 1024 * 1024, (
        f"a {len(meta['payload'])}-byte {codec} payload expanded to "
        f"{peak / 2**20:.1f} MiB before the cap was checked")


def test_payload_len_must_match_the_stored_bytes(folded):
    chunk = _chunk()
    tampered = dict(chunk)
    tampered["payload_len"] = len(chunk["payload"]) - 1
    _assert_refused(tampered)


def test_retry_rows_are_admitted_within_the_row_cap(fresh_db, monkeypatch):
    """A failed check stores one row per attempt; the cap must admit them."""
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 3)
    assert coldstore.decoded_limits() == (400, 100 * 8192)
    monkeypatch.setattr(st.c, "max_retries", 0)
    assert coldstore.decoded_limits() == (100, 100 * 8192)


def test_the_read_budget_is_capped_at_the_absolute_ceiling(fresh_db, monkeypatch):
    """A document that skips the validator cannot raise a read above the ceiling.

    The live-cap check is skipped when folding is disabled (no new chunk can
    be produced), but stored chunks are still read. Without the clamps, a valid
    ``cold_fold_max_rows: 2000000`` handed every read a 2,000,000-row /
    16 GB budget instead of the container-safe row and byte ceilings.
    """
    # ``c`` is populated by ``reload_config()``; without it the attribute does
    # not exist and the test only passes when an earlier test happened to load
    # the document. Reload here so the test is order-independent.
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 2_000_000)
    monkeypatch.setattr(st.c, "max_retries", 0)
    assert coldstore.decoded_limits() == (
        st.MAX_DECODE_ROWS, st.MAX_DECODE_BYTES)
    meta = {"decode_row_cap": 1_000_000}
    assert coldstore.chunk_limits(meta) == (
        st.MAX_DECODE_ROWS, st.MAX_DECODE_BYTES)


def _stored_payload(raw: bytes, *, row_count: int, stored_cap: int = 0,
                    period_start: float = 0.0) -> dict:
    """A digest-valid metadata row around already-encoded ``raw`` bytes."""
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


def test_a_sub_cap_array_bomb_is_refused_before_it_parses(
        fresh_db, monkeypatch):
    """A digest-valid top-level array under the byte cap must not be parsed.

    ``orjson`` used to build the whole 19-million-element list (~533 MiB RSS)
    before the shape check refused it. The structural pre-scan refuses on the
    first non-whitespace byte, so only the inflated bytes are allocated.
    """
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 5000)
    monkeypatch.setattr(st.c, "max_retries", 3)
    raw = b"[" + b"0," * (4 * 1024 * 1024) + b"0]"
    assert len(raw) < coldstore.decoded_limits()[1]
    meta = _stored_payload(raw, row_count=1)

    tracemalloc.start()
    try:
        with pytest.raises(coldstore.ColdChunkCorrupt,
                           match="not a JSON object"):
            coldstore.decode_chunk(meta, ())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 32 * 1024 * 1024, (
        f"the {len(raw)}-byte array was materialised ({peak / 2**20:.1f} MiB)")


def test_a_many_row_object_bomb_is_refused_before_it_parses(
        fresh_db, monkeypatch):
    """A forged 1M-row promise is clamped to the absolute row ceiling.

    The object is small enough to inflate under the byte cap, but a conforming
    row per declared row used to build a million output dicts. The pre-scan
    sees more row containers than the clamped cap allows and refuses first.
    """
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 5000)
    monkeypatch.setattr(st.c, "max_retries", 3)
    rows = 100_000
    raw = orjson.dumps({
        "v": coldstore.ENCODING_VERSION,
        "cols": ["id", "ts_epoch", "timestamp", "provider"],
        "rows": [[1, 0.0, "1970-01-01T00:00:00+00:00", None]] * rows,
    })
    meta = _stored_payload(raw, row_count=rows, stored_cap=1_000_000)
    assert coldstore.chunk_limits(meta) == (
        st.MAX_DECODE_ROWS, st.MAX_DECODE_BYTES)

    tracemalloc.start()
    try:
        with pytest.raises(coldstore.ColdChunkCorrupt,
                           match=r"container budget|structural tokens"):
            coldstore.decode_chunk(meta, ())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 32 * 1024 * 1024, (
        f"the {rows}-row object was materialised ({peak / 2**20:.1f} MiB)")


def _assert_refused_before_parse(monkeypatch, meta, match):
    """``decode_chunk`` must raise before ``orjson.loads`` is ever called."""
    parsed = []

    def sentinel(raw):
        parsed.append(len(raw))
        raise AssertionError("orjson.loads was reached")

    monkeypatch.setattr(coldstore.orjson, "loads", sentinel)
    with pytest.raises(coldstore.ColdChunkCorrupt, match=match):
        coldstore.decode_chunk(meta, ())
    assert parsed == [], "the payload was handed to orjson before the refusal"


def test_extra_top_level_keys_are_refused_before_the_parse(fresh_db, monkeypatch):
    """Millions of extra top-level keys fit the old row*width token budget.

    The conforming shape has exactly one outer object with three keys and no
    nested object. Counting the braces/colons after string removal makes that
    invariant exact; the old comma/open budget let a ~30 MB one-row document
    build a multi-million-entry dict and OOM the container.
    """
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 5000)
    monkeypatch.setattr(st.c, "max_retries", 3)
    raw = (
        b'{"v":2,"cols":["id","ts_epoch","timestamp","provider"],'
        b'"rows":[[1,0.0,"1970-01-01T00:00:00+00:00",null]]'
        + b',"a":0' * 1_000_000 + b"}"
    )
    assert len(raw) < st.MAX_DECODE_BYTES
    meta = _stored_payload(raw, row_count=1, stored_cap=1_000_000)

    _assert_refused_before_parse(monkeypatch, meta, "not exactly one")


def test_a_single_row_of_empty_strings_is_refused_before_the_parse(
        fresh_db, monkeypatch):
    """One row with millions of empty strings is bounded before it is parsed.

    ``row_cap * (2*width + 2)`` admitted ~6.7M separators, i.e. ~330 MB of
    Python string objects plus the list. This document carries 13.6M string
    values, so the shared ``MAX_DECODE_STRINGS`` budget is the *first* bound it
    crosses; the derived separator budget remains the second structural bound
    for a document with fewer, longer values. Either refusal must happen in
    the pre-scan, before ``orjson.loads`` materialises anything.
    """
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 5000)
    monkeypatch.setattr(st.c, "max_retries", 3)
    raw = (
        b'{"v":2,"cols":["id","ts_epoch","timestamp","provider"],'
        b'"rows":[[' + b",".join([b'""'] * 13_600_000) + b"]]}"
    )
    assert 40_000_000 < len(raw) < st.MAX_DECODE_BYTES
    meta = _stored_payload(raw, row_count=1, stored_cap=1_000_000)

    _assert_refused_before_parse(
        monkeypatch, meta, r"string budget|separator budget|arrays")


def test_a_legal_twenty_thousand_row_trace_chunk_still_decodes(fresh_db):
    """The pre-scan must accept the shipped default's 40 MB trace chunk.

    ``cold_fold_max_rows: 5000`` x four retry attempts is the live 20,000-row
    cap, and a legitimate row can carry a 2,000-byte trace; rejecting this
    chunk would reject data the documented 40 MB cap admits.
    """
    reload_config()
    start = 1_700_000_000.0
    rows = [dict(h.record(start + index, error_trace="x" * 1900),
                 id=index + 1) for index in range(20_000)]
    chunk = coldstore.encode_rows(
        rows, "Legal::trace", "benchmark", columns=cold_db.cold_columns(),
        codec="zlib", level=9,
    )
    chunk["period_start"] = start
    chunk["period_seconds"] = int(DAY)
    assert len(zlib.decompress(chunk["payload"])) < st.MAX_DECODE_BYTES

    raw = zlib.decompress(chunk["payload"])
    effective_rows, byte_cap = coldstore.chunk_limits(chunk)
    assert effective_rows == 20_000
    assert len(raw) <= byte_cap

    decoded = coldstore.decode_chunk(chunk, cold_db.cold_columns())

    assert len(decoded) == 20_000
    assert decoded[0]["error_trace"] == "x" * 1900
    assert decoded[-1]["id"] == rows[-1]["id"]


def test_an_over_byte_cap_payload_is_refused_at_encode(fresh_db):
    """A write must not store a chunk its own reader will refuse.

    The live cap admits 20,000 rows; the byte ceiling is the separate 40.96 MB
    bound. Twenty thousand rows carrying a 2,000-byte trace exceed it, and
    storing that chunk would strand its rows once the cache is cleared.
    """
    reload_config()
    start = 1_700_000_000.0
    rows = [dict(h.record(start + index, error_trace="x" * 2000),
                 id=index + 1) for index in range(20_000)]
    with pytest.raises(coldstore.ColdEncodingError,
                       match="40960000-byte cold-chunk cap") as excinfo:
        coldstore.encode_rows(
            rows, "Legal::over", "benchmark", columns=cold_db.cold_columns(),
            codec="zlib", level=9,
        )
    assert "20000 row(s) in this batch" in str(excinfo.value)
    assert "metrics.cold_fold_max_rows" in str(excinfo.value)


@pytest.mark.parametrize("trace_len, fits", [(64_000, True), (65_500, False)])
def test_encode_admits_exactly_what_the_reader_can_decode(
        fresh_db, monkeypatch, trace_len, fits):
    """Write/read byte-budget parity, including an inherited row promise.

    ``row_cap=100000`` makes the stored promise above the absolute ceiling, so
    the effective budget is the clamped absolute one; with a small test-only
    byte ceiling the same predicate decides encode and decode.
    """
    reload_config()
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    monkeypatch.setattr(coldstore, "_MAX_DECODE_BYTES", 64 * 1024)
    start = 1_700_000_000.0
    rows = [dict(h.record(start, error_trace="x" * trace_len), id=1)]
    columns = cold_db.cold_columns()
    effective_rows, byte_cap = coldstore.chunk_limits(
        {"decode_row_cap": 100_000})
    assert effective_rows == st.MAX_DECODE_ROWS
    assert byte_cap == 64 * 1024

    try:
        chunk = coldstore.encode_rows(
            rows, "Parity::m", "benchmark", columns=columns, codec="zlib",
            level=9, row_cap=100_000,
        )
    except coldstore.ColdEncodingError as exc:
        assert not fits, exc
        assert f"{byte_cap}-byte cold-chunk cap" in str(exc)
        # The same document built by hand is refused by the reader too.
        raw = coldstore.orjson.dumps({
            "v": coldstore.ENCODING_VERSION,
            "cols": ["id", "ts_epoch", "timestamp", "provider", "error_trace"],
            "rows": [[1, start, st.utc_now_iso(
                datetime.fromtimestamp(start, UTC)), None, "x" * trace_len]],
        })
        meta = _stored_payload(raw, row_count=1, stored_cap=100_000)
        with pytest.raises(coldstore.ColdChunkCorrupt, match="cap"):
            coldstore.decode_chunk(meta, columns)
        return
    assert fits
    assert len(coldstore.decode_chunk(chunk, columns)) == 1


@pytest.mark.parametrize("row_count", [5_000, 20_000, 50_000])
def test_legal_row_counts_still_decode(fresh_db, row_count):
    """The new separator/brace checks must not reject conforming chunks."""
    reload_config()
    start = 1_700_000_000.0
    rows = [dict(h.record(start + index), id=index + 1)
            for index in range(row_count)]
    chunk = coldstore.encode_rows(
        rows, "Legal::rows", "benchmark", columns=cold_db.cold_columns(),
        codec="zlib", level=9,
    )
    chunk["period_start"] = start
    chunk["period_seconds"] = int(DAY)

    decoded = coldstore.decode_chunk(chunk, cold_db.cold_columns())

    assert len(decoded) == row_count
    assert decoded[0]["id"] == 1
    assert decoded[-1]["id"] == row_count


def test_a_legal_sixty_four_thousand_by_fifty_one_chunk_decodes(fresh_db):
    """The absolute row ceiling with a full numeric row still passes."""
    reload_config()
    columns = ("id", "ts_epoch", "timestamp", "provider", *(
        f"m{index}" for index in range(47)))
    numeric = b",".join([b"0"] * 47)

    def row(index: int) -> bytes:
        return (b"[" + str(index + 1).encode() + b",0.0,\"t\",null,"
                + numeric + b"]")

    raw = (
        b'{"v":2,"cols":[' + b",".join(
            b'"' + name.encode() + b'"' for name in columns) + b'],"rows":['
        + b",".join(row(index) for index in range(64_000)) + b"]}"
    )
    meta = _stored_payload(raw, row_count=64_000, stored_cap=64_000)
    meta["min_ts"] = 0.0
    meta["max_ts"] = 0.0
    meta["min_id"] = 1
    meta["max_id"] = 64_000

    decoded = coldstore.decode_chunk(meta, columns)

    assert len(decoded) == 64_000
    assert decoded[-1]["id"] == 64_000
    assert decoded[-1]["m46"] == 0


def test_truncated_compressed_payload_is_refused(folded):
    chunk = _chunk()
    tampered = dict(chunk)
    tampered["payload"] = bytes(chunk["payload"])[:-4]
    tampered["payload_len"] = len(tampered["payload"])
    _assert_refused(tampered)


# ── 2. Shape-invalid documents ─────────────────────────────────────────────


def _set_row(document, column, value, row=0):
    index = document["cols"].index(column)
    document["rows"][row][index] = value


def _set_or_add_column(document, column, values):
    """Write a column the encoder omitted (all its original values were null)."""
    if column in document["cols"]:
        index = document["cols"].index(column)
        for row, value in zip(document["rows"], values, strict=True):
            row[index] = value
        return
    document["cols"].append(column)
    for row, value in zip(document["rows"], values, strict=True):
        row.append(value)


def _drop_timestamp(document):
    index = document["cols"].index("timestamp")
    document["cols"].pop(index)
    for row in document["rows"]:
        row.pop(index)


SHAPE_CASES = {
    "top_level_array": lambda doc: ["not", "an", "object"],
    "rows_not_a_list": lambda doc: doc.__setitem__("rows", {"row": []}),
    "row_not_a_list": lambda doc: doc["rows"].__setitem__(0, "row"),
    "wrong_width": lambda doc: doc["rows"][0].append(0),
    "unknown_column": lambda doc: (
        doc["cols"].append("not_a_column"),
        [row.append("x") for row in doc["rows"]],
    ),
    "duplicate_column": lambda doc: (
        doc["cols"].append("tps"),
        [row.append(1.0) for row in doc["rows"]],
    ),
    "string_ts_epoch": lambda doc: _set_row(doc, "ts_epoch", "1700000000.5"),
    "string_row_id": lambda doc: _set_row(doc, "id", "1"),
    "container_value": lambda doc: _set_row(doc, "tps", [1.0]),
    "non_finite_ts": lambda doc: _set_row(doc, "ts_epoch", float("inf")),
    "missing_timestamp": _drop_timestamp,
}


@pytest.mark.parametrize("case", sorted(SHAPE_CASES))
def test_shape_invalid_payload_quarantines_on_a_tolerant_path(folded, case):
    mutator = SHAPE_CASES[case]
    if case == "top_level_array":
        _mutate_document(document=mutator(None))
    else:
        _mutate_document(mutator)

    # Exactness: a page must fail instead of serving a shorter document.
    with pytest.raises(coldstore.ColdStoreError):
        db.get_model_history(KEY, 10)

    # Tolerant: startup reconciliation records the chunk and keeps going.
    result, cancelled = asyncio.run(db.run_write(db.reconcile_model_state))
    assert (result, cancelled) == (None, False), (
        "a digest-valid but shape-invalid chunk used to make run_write return "
        "False, which the startup turns into a FATAL boot refusal")
    assert cold_db.cold_corrupt_chunks(), "the damaged chunk must be reported"


def _corrupt_payload(key: str = KEY) -> dict:
    """Replace one folded chunk's bytes so every decode raises."""
    chunk = _chunk(key)
    with db._write_lock:
        changed = db._write_conn.execute(
            "UPDATE cold_chunks SET payload = X'00' WHERE kind = ? AND "
            "model_key = ? AND test_type = ? AND period_start = ?",
            (chunk["kind"], chunk["model_key"], chunk["test_type"],
             chunk["period_start"]),
        ).rowcount
        db._write_conn.commit()
    assert changed == 1
    coldstore.clear_cache()
    return chunk


def _prepare_corrupt_boot(fresh_db, monkeypatch):
    """The startup order: fold, durable row, empty cache, then corrupt bytes.

    The raw row makes the tolerant SQL uptime answer visibly different from
    the quarantined chunk's rows (it is an unavailable check, so the readable
    answer is 0.0 rather than "no data"). Both windows are widened so the
    folded 40-day-old period is inside the loader and uptime reads.
    """
    _seed_and_fold(KEY, monkeypatch)
    now = time.time()
    h.seed({KEY: [h.record(now - 60, available=False, success=False)]})
    db.reconcile_model_state(full=True)
    st.model_cache.clear()
    chunk = _corrupt_payload()
    cold_db.reset_generation()
    coldstore.clear_cache()
    monkeypatch.setattr(st.c, "recent_history_seconds", 60 * DAY)
    monkeypatch.setattr(st.c, "uptime_window", 60 * DAY)
    return now, chunk


def test_a_corrupt_chunk_does_not_refuse_the_startup_history_loaders(
        fresh_db, monkeypatch):
    """The cache projection is tolerant; the served history page stays exact."""
    now, chunk = _prepare_corrupt_boot(fresh_db, monkeypatch)
    cutoff = now - 60 * DAY

    with pytest.raises(coldstore.ColdStoreError):
        db.get_model_history(KEY, 10)

    loaded = db.load_recent_history_for_model(KEY, cutoff=cutoff)
    assert [row["ts_epoch"] for row in loaded] == [pytest.approx(now - 60)]
    assert loaded[0]["available"] is False

    bulk = db.load_all_recent_history()
    assert [row["ts_epoch"] for row in bulk[KEY]] == [pytest.approx(now - 60)]
    assert any(entry["period_start"] == chunk["period_start"]
               for entry in cold_db.cold_corrupt_chunks()), (
        "the loader skipped the damaged period without recording it")


def test_a_corrupt_chunk_does_not_refuse_startup_reconciliation(
        fresh_db, monkeypatch):
    """A boot write must answer from readable rows instead of raising."""
    _now, chunk = _prepare_corrupt_boot(fresh_db, monkeypatch)

    db.reconcile_model_state(full=True)  # must not raise (main.py turns it FATAL)
    assert any(entry["period_start"] == chunk["period_start"]
               for entry in cold_db.cold_corrupt_chunks())

    with db._ReadConn() as conn:
        assert db.calc_uptime_pct(KEY, conn=conn) == 0.0, (
            "the uptime aggregate did not answer from the readable raw row")
    assert db.get_all_model_states()[KEY]["uptime_pct"] == 0.0


def test_declared_row_count_is_capped_and_checked(folded):
    # A payload may not declare more rows than the configured ceiling, even
    # before its metadata is compared.
    def many_rows(doc):
        row = list(doc["rows"][0])
        doc["rows"] = [list(row) for _ in range(101)]

    _mutate_document(many_rows)
    with pytest.raises(coldstore.ColdStoreError, match="row cap"):
        coldstore.decode_chunk(_chunk(), cold_db.cold_columns())


# ── 2b. The decode cap is a property of the stored chunk ──────────────────
# A chunk written under a larger ``cold_fold_max_rows``/``max_retries`` must
# stay readable after a legal reduction. The stored ``decode_row_cap`` owns
# that promise; the live value only participates through ``max``.


def test_cold_cap_helpers_report_empty_and_populated_store(fresh_db, monkeypatch):
    reload_config()
    assert db.max_cold_chunk_row_count() == 0
    assert db.max_cold_chunk_decode_rows() == 0

    _seed_and_fold_blob_free(KEY, monkeypatch)
    assert db.max_cold_chunk_row_count() == 6
    live_rows, _ = coldstore.decoded_limits()
    assert db.max_cold_chunk_decode_rows() == max(6, live_rows)
    with db._ReadConn() as conn:
        stored = conn.execute(
            "SELECT decode_row_cap FROM cold_chunks WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert stored == db.max_cold_chunk_decode_rows()


def _seed_and_fold_blob_free(key: str, monkeypatch) -> float:
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=30 * DAY)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    start = float(int((time.time() - 40 * DAY) // DAY) * DAY)
    h.seed({key: [h.record(start + 60 * i) for i in range(6)]})
    assert h.fold()["rows"] == 6
    return start


def test_a_legal_reduction_still_decodes_stored_chunks(fresh_db, monkeypatch):
    """Lowering both cap knobs must not make an intact chunk unreadable."""
    reload_config()
    cold_db.reset_generation()
    coldstore.clear_cache()
    h.configure(monkeypatch, window=30 * DAY)
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 5000)
    monkeypatch.setattr(st.c, "max_retries", 3)
    start = float(int((time.time() - 41 * DAY) // DAY) * DAY)
    # 500 health rows exceed the reduced live cap (100) but fit the original
    # 5,000 x (1 + 3) promise.
    h.seed({KEY: [h.record(start + 60 * i, test_type="health",
                           ttft_ms=100.0 + i) for i in range(500)]})
    assert h.fold()["rows"] == 500
    with db._ReadConn() as conn:
        before = dict(conn.execute(
            "SELECT payload, payload_len, payload_sha256, row_count, "
            "decode_row_cap FROM cold_chunks WHERE model_key = ?", (KEY,)
        ).fetchone())
    assert before["row_count"] == 500
    assert before["decode_row_cap"] == 5000 * (1 + 3)

    # Legal B: both knobs drop below the stored chunk's row count.
    monkeypatch.setattr(st.c, "cold_fold_max_rows", 100)
    monkeypatch.setattr(st.c, "max_retries", 0)
    assert coldstore.decoded_limits() == (100, 100 * 8192)
    coldstore.clear_cache()

    rows = db.get_model_history(KEY, 1000, test_type="health")
    assert len(rows) == 500, "an intact chunk became unreadable after a reduction"
    assert cold_db.cold_corrupt_chunks() == []
    with db._ReadConn() as conn:
        after = dict(conn.execute(
            "SELECT payload, payload_len, payload_sha256, row_count, "
            "decode_row_cap FROM cold_chunks WHERE model_key = ?", (KEY,)
        ).fetchone())
    assert after == before, "a read rewrote the chunk"

    # A NEW group under B is still refused by the live encode cap; the stored
    # property only protects data that was already written.
    p2 = start + DAY
    h.seed({KEY: [h.record(p2 + 60 * i, test_type="health", ttft_ms=200.0)
                  for i in range(150)]})
    assert h.fold()["chunks"] == 0
    assert h.chunk_count() == 1
    assert h.raw_count(KEY) == 150
    refusals = cold_db.cold_fold_refusals()
    assert len(refusals) == 1
    assert "live 100-row fold cap" in refusals[0]["last_error"]

    # A stray raw row in the already-folded period still MERGES under B (the
    # rewrite inherits the stored promise), and retention still trims the
    # chunk instead of refusing the purge.
    h.seed({KEY: [h.record(start + 30_060, test_type="health", ttft_ms=300.0)]})
    assert h.fold()["chunks"] == 1
    with db._ReadConn() as conn:
        merged = conn.execute(
            "SELECT row_count, decode_row_cap FROM cold_chunks WHERE model_key = ?",
            (KEY,)).fetchone()
    assert tuple(merged) == (501, 5000 * (1 + 3))
    assert h.raw_count(KEY) == 150
    assert db.delete_old_results(
        start + 90, db.cache_stamp(), archived_cutoff_epoch=None) == 2
    with db._ReadConn() as conn:
        trimmed = conn.execute(
            "SELECT row_count, decode_row_cap FROM cold_chunks WHERE model_key = ?",
            (KEY,)).fetchone()
    assert tuple(trimmed) == (499, 5000 * (1 + 3))


def test_a_stored_decode_row_cap_above_the_absolute_ceiling_is_clamped(folded):
    """An above-ceiling promise is clamped, not treated as corruption.

    ``encode_rows`` promised ``max(len(rows), live_cap, inherited)``: an intact
    3-row chunk written under a 25k x 4 config carries 100,000, which the new
    absolute ceiling must still read. Only the effective budget is clamped;
    the payload's own row count is validated separately.
    """
    _tamper_metadata("decode_row_cap = ?",
                     (coldstore._MAX_DECODE_ROWS + 100_000,))
    chunk = _chunk()
    assert coldstore.stored_decode_row_cap(chunk) == st.MAX_DECODE_ROWS
    assert coldstore.chunk_limits(chunk) == (
        st.MAX_DECODE_ROWS, st.MAX_DECODE_BYTES)
    rows = coldstore.decode_chunk(chunk, cold_db.cold_columns())
    assert len(rows) == 6
    assert len(db.get_model_history(KEY, 10)) == 6
    assert cold_db.cold_corrupt_chunks() == []


def test_the_absolute_decode_ceiling_has_one_owner():
    """The ceiling is a state constant; no module restates the literal.

    ``coldstore._MAX_DECODE_ROWS`` stays as a module-local alias because the
    tests import the private name, but it must read ``state.MAX_DECODE_ROWS``.
    The migration backfill and the config validator import the same constant.
    """
    assert coldstore._MAX_DECODE_ROWS == st.MAX_DECODE_ROWS
    assert coldstore._MAX_DECODE_BYTES == st.MAX_DECODE_BYTES
    backend = Path(coldstore.__file__).resolve().parent
    numeric_assignments = [
        (path.name, line.strip())
        for path in sorted(backend.glob("*.py"))
        for line in path.read_text(encoding="utf-8").splitlines()
        if re.match(r"\s*_?MAX_DECODE_(?:ROWS|BYTES)\s*=\s*[0-9_]+\s*(?:#.*)?$",
                    line)
    ]
    assert numeric_assignments == [
        ("state.py", "MAX_DECODE_ROWS = 64_000"),
        ("state.py", "MAX_DECODE_BYTES = 40_960_000"),
    ], (
        "the decode ceiling literals must be assigned only in state.py: "
        f"{numeric_assignments}"
    )


def test_row_count_metadata_must_match_the_rows(folded):
    _tamper_metadata("row_count = ?", (999,))
    _assert_refused(_chunk())


def test_integer_outside_sqlite_range_is_refused_before_the_bridge(folded):
    """A digest-valid scalar still has to be bindable by the read bridge.

    ``orjson`` cannot emit an integer above the signed 64-bit range, so a
    hostile payload is built with the stdlib encoder. Before the range check,
    ``get_model_history`` bound this value into the temporary cold table and
    raised ``OverflowError`` - a crash outside the ``ColdStoreError`` contract,
    not a quarantined chunk.
    """
    chunk = _chunk()
    doc = orjson.loads(zlib.decompress(chunk["payload"]))
    _set_row(doc, "tps", 2 ** 63)
    _store_payload(chunk, json.dumps(doc).encode())
    with pytest.raises(coldstore.ColdStoreError, match="SQLite range"):
        db.get_model_history(KEY, 10)


# ── 3. Metadata and identity are verified against the payload ─────────────


@pytest.mark.parametrize("statement,params", [
    ("min_id = ?", (0,)),
    ("max_id = ?", (10**6,)),
])
def test_tampered_id_metadata_is_refused_not_served(folded, statement, params):
    _tamper_metadata(statement, params)
    _assert_refused(_chunk())
    with pytest.raises(coldstore.ColdStoreError):
        db.get_model_history(KEY, 10)


@pytest.mark.parametrize("statement,params", [
    ("min_ts = ?", (0.0,)),
    ("max_ts = ?", (9e18,)),
    ("max_success_ts = ?", (0.0,)),
])
def test_advisory_timestamp_metadata_is_served(folded, statement, params):
    """A stored timestamp bound outside its period is advisory, not corrupt.

    The payload's rows are the truth (the round-33 one-bound contract): a
    usable but out-of-period bound or an out-of-range value must be decoded,
    not hide a readable chunk.
    """
    _tamper_metadata(statement, params)
    chunk = _chunk()
    assert len(list(coldstore.decode_chunk_iter(
        chunk, cold_db.cold_columns()))) == 6
    assert len(db.get_model_history(KEY, 10)) == 6


def _audit_read_only() -> int:
    """Call the shipped ``--audit`` implementation against the fixture DB."""
    script = (Path(__file__).resolve().parents[2]
              / "scripts" / "util" / "verify_cold_store.py")
    spec = importlib.util.spec_from_file_location(
        "verify_cold_store_geometry_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    conn = module._open_read_only(Path(db._db_path))
    try:
        return module._audit(conn)
    finally:
        conn.close()


@pytest.mark.parametrize("statement,params", [
    ("period_start = ?", ("x",)),
    ("period_seconds = ?", ("x",)),
    ("row_count = ?", ("many",)),
    ("row_count = ?", (-1,)),
])
def test_non_numeric_geometry_is_refused_at_every_boundary(
        folded, statement, params, capsys):
    """TEXT geometry must reach the designed refusal, never a raw crash.

    The selected metadata is used for period arithmetic and row sum before a
    payload is decoded; ``_verify_metadata`` only checked the bounds when both
    period values were already numeric, so a TEXT value skipped the only
    inspection and crashed history/chart/retention instead of raising
    ``ColdStoreError``.
    """
    _tamper_metadata(statement, params)
    chunk = _chunk()

    with pytest.raises(coldstore.ColdStoreError):
        coldstore.validate_chunk_geometry(chunk)
    with pytest.raises(coldstore.ColdStoreError):
        coldstore.decode_chunk(chunk, cold_db.cold_columns())
    # Exactness readers propagate the designed class, not TypeError/ValueError.
    with pytest.raises(coldstore.ColdStoreError):
        db.get_model_history(KEY, 10)
    with pytest.raises(coldstore.ColdStoreError):
        db.query_bucketed_history(
            KEY, 0.0, 60.0, test_type="benchmark")

    # A tolerant startup scan quarantines the chunk and reports an incomplete
    # data start instead of crashing on the metadata.
    with db._ReadConn() as conn:
        _best, complete = cold_db._data_start_epoch_state(conn, KEY)
    assert complete is False
    quarantined = cold_db.cold_corrupt_chunks()
    assert any(entry["period_start"] == chunk["period_start"]
               for entry in quarantined), quarantined

    # The real audit prints one bounded FAIL and exits 1.
    assert _audit_read_only() == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "period=" in out
    assert "Traceback" not in out
    assert "0 failure(s)" not in out


@pytest.mark.parametrize("statement,params", [
    ("min_ts = ?", ("x",)),
    ("max_ts = ?", ("x",)),
])
def test_text_timestamp_metadata_is_advisory(folded, statement, params, capsys):
    """A TEXT timestamp bound is UNKNOWN, not structural corruption.

    Only the period/row-count/id geometry still refuses. The readable payload
    is decoded, served, and the shipped audit does not report it as a failure.
    """
    _tamper_metadata(statement, params)
    chunk = _chunk()
    assert len(list(coldstore.decode_chunk_iter(
        chunk, cold_db.cold_columns()))) == 6
    assert len(db.get_model_history(KEY, 10)) == 6
    assert _audit_read_only() == 0
    out = capsys.readouterr().out
    assert "0 failure(s)" in out, out


def test_retention_skips_a_text_period_instead_of_crashing(folded):
    """A TEXT ``period_seconds`` aborted ``delete_old_results`` with TypeError."""
    chunk = _chunk()
    _tamper_metadata("period_seconds = ?", ("x",))
    removed = db.delete_old_results(
        float(chunk["period_start"]) + 1, db.cache_stamp(),
        archived_cutoff_epoch=None)
    assert removed >= 0
    assert any(entry["period_start"] == chunk["period_start"]
               for entry in cold_db.cold_corrupt_chunks())


def test_boot_wraps_bad_geometry_in_the_documented_runtime_error(folded):
    """Boot promises a RuntimeError naming the chunk and the repair."""
    _tamper_metadata("period_seconds = ?", ("x",))
    with db._ReadConn() as conn:
        with pytest.raises(RuntimeError, match="unreadable"):
            cold_db.validate_stored_cold_geometry(conn)
        with pytest.raises(RuntimeError, match="Restore the pre-upgrade"):
            cold_db.validate_stored_cold_geometry(conn)


def test_a_retagged_payload_cannot_serve_another_model(folded):
    def retag(doc):
        index = doc["cols"].index("model_key")
        for row in doc["rows"]:
            row[index] = "Harden::other"

    _mutate_document(retag)
    _assert_refused(_chunk())
    latest = db.load_all_last_benchmark_results()
    assert KEY not in latest
    assert "Harden::other" not in latest, "the chunk key, never the payload, names the model"


def test_a_payload_test_type_must_agree_with_the_chunk(folded):
    def reclassify(doc):
        index = doc["cols"].index("test_type")
        for row in doc["rows"]:
            row[index] = "health"

    _mutate_document(reclassify)
    with pytest.raises(coldstore.ColdStoreError, match="test_type"):
        coldstore.decode_chunk(_chunk(), cold_db.cold_columns())


def test_cache_identity_includes_metadata_so_a_tampered_row_re_decodes(folded):
    chunk = _chunk()
    assert len(coldstore.decode_cached(chunk, cold_db.cold_columns())) == 6
    _tamper_metadata("min_id = ?", (0,))
    with pytest.raises(coldstore.ColdStoreError):
        coldstore.decode_cached(_chunk(), cold_db.cold_columns())


# ── 4. Served rows: strings, JSON, archived_by ─────────────────────────────


def test_a_stored_string_metric_is_dropped_not_served(folded):
    """A TEXT metric must not reach history or crash the SQL chart aggregate.

    The SQL readers aggregate the numeric partition only (``coltypes`` owns the
    guard), so a poisoned bucket is empty rather than a ``ValueError`` from
    ``AVG``/``MAX``. The old version never reached the aggregate: without a
    ``model_cache`` entry both builders returned ``({"error": ...}, 404)`` and
    its ``"error" not in (dict, 404)`` assertion was true for every status.
    """
    coltypes._projection_drops.clear()
    chunk = _chunk()
    poisoned_ts = chunk["period_start"] + 300.0

    def stringify(doc):
        tps = doc["cols"].index("tps")
        ts = doc["cols"].index("ts_epoch")
        for row in doc["rows"]:
            if row[ts] == poisoned_ts:
                row[tps] = "not-a-float"

    _mutate_document(stringify)

    rows = db.get_model_history(KEY, 10)
    bad = [row for row in rows if row["ts_epoch"] == poisoned_ts]
    assert bad, "the row itself is still served"
    assert "tps" not in bad[0], "a non-numeric metric must not reach the client"

    key = KEY
    st.model_cache[key] = make_cache_entry(
        status="online",
        first_ts_epoch=chunk["min_ts"],
        recent_history=[],
        total_tests=6,
        total_success=6,
        _write_seq=6,
    )
    try:
        since = chunk["period_start"] - DAY
        # ``since`` is outside recent_history, so both builders take the SQL
        # aggregate path the poisoned chunk is decoded into.
        card = stats.build_chart_response(
            key, since, 12, "card", "benchmark", "speed")
        modal = stats.build_chart_response(
            key, since, 12, "modal", "benchmark", "speed")
        history = stats.build_history_response(key, test_type="benchmark")
        for name, response in (("card", card), ("modal", modal),
                               ("history", history)):
            assert isinstance(response, dict), f"{name} returned an error tuple"
            assert "error" not in response, f"{name}: {response.get('error')}"

        assert len(card["buckets"]) == 6
        assert sorted(
            bucket["tps"] for bucket in card["buckets"]
            if bucket["tps"] is not None
        ) == [30.0, 31.0, 32.0, 33.0, 34.0]
        assert any(bucket["tps"] is None for bucket in card["buckets"]), (
            "the poisoned bucket must publish no tps value")
        assert len(modal["buckets"]) == 6
        assert sorted(
            bucket["tps"]["avg"] for bucket in modal["buckets"]
            if bucket["tps"] is not None
        ) == [30.0, 31.0, 32.0, 33.0, 34.0]
        assert any(bucket["tps"] is None for bucket in modal["buckets"])
    finally:
        st.model_cache.pop(key, None)


def test_raw_text_metric_and_timestamp_are_ignored_by_the_sql_chart(fresh_db):
    """The SQL guard is in the stored-row path too, not only the cold carrier.

    A raw row with a TEXT ``tps`` used to crash ``MAX``/``round``; a TEXT
    ``ts_epoch`` used to be admitted into the cell formula and plotted at epoch
    0. Both are excluded by the same ``coltypes`` numeric guards.
    """
    reload_config()
    coltypes._projection_drops.clear()
    key = "Harden::raw-string"
    now = time.time()
    rows = [h.record(now - 300 + 60 * index, tps=40.0 + index)
            for index in range(3)]
    h.seed({key: rows})
    db.insert_result(key, h.record(now - 120, tps="not-a-float"))
    bad_ts = h.record(now - 60, tps=99.0)
    row_id = db.insert_result(key, bad_ts)
    with db._write_lock, db._write_transaction():
        db._write_conn.execute(
            "UPDATE test_results SET ts_epoch = 'not-a-time' WHERE id = ?",
            (row_id,))
    db.upsert_model_state(key, {
        "status": "online",
        "first_ts_epoch": rows[0]["ts_epoch"],
        "total_tests": 5,
        "total_success": 5,
    })
    db.commit()
    st.model_cache[key] = make_cache_entry(
        status="online",
        first_ts_epoch=rows[0]["ts_epoch"],
        recent_history=[],
        total_tests=5,
        total_success=5,
        _write_seq=5,
    )
    try:
        since = rows[0]["ts_epoch"] - 1
        card = stats.build_chart_response(
            key, since, 12, "card", "benchmark", "speed")
        modal = stats.build_chart_response(
            key, since, 12, "modal", "benchmark", "speed")
        assert isinstance(card, dict) and "error" not in card, card
        assert isinstance(modal, dict) and "error" not in modal, modal
        # Three good rows plus the poisoned-metric row (which publishes no
        # tps); the text timestamp is excluded before the bucket formula sees
        # it, so it contributes no fourth bucket.
        assert len(card["buckets"]) == 4
        assert sorted(
            bucket["tps"] for bucket in card["buckets"]
            if bucket["tps"] is not None
        ) == [40.0, 41.0, 42.0]
        assert any(bucket["tps"] is None for bucket in card["buckets"])
    finally:
        st.model_cache.pop(key, None)


def test_recent_history_loader_applies_the_stored_row_projection(fresh_db):
    """The startup loader must validate exactly like a history page.

    A stored TEXT value in a REAL column used to reach ``recent_history``
    unprojected: ``stats.entry_trends``/``build_summary_response`` then raised
    ``TypeError`` on the mixed sort, aborting the lifespan analysis and the
    collection payload.
    """
    reload_config()
    coltypes._projection_drops.clear()
    key = "Harden::recent"
    now = time.time()
    rows = [h.record(now - 300 + 60 * i, tps=40.0 + i) for i in range(5)]
    h.seed({key: rows[:-1]})
    poison = dict(rows[-1])
    poison["consistency_score"] = "not-a-number"
    # ``insert_result`` is the raw writer: an import/restore bypasses the
    # record validator the same way.
    db.insert_result(key, poison)
    db.commit()

    recent = db.load_all_recent_history()[key]
    assert len(recent) == 5
    assert "consistency_score" not in recent[-1], (
        "a stored string metric must not reach recent_history")
    assert recent[-1]["tps"] == 44.0
    assert recent[-2]["consistency_score"] == 80.0, "numeric metrics are kept"

    entry = make_cache_entry(
        status="online",
        recent_history=recent,
        last_test=recent[-1],
        last_benchmark_epoch=rows[-1]["ts_epoch"],
        first_ts_epoch=rows[0]["ts_epoch"],
        total_tests=5,
        total_success=5,
        _scores_version=5,
    )
    st.model_cache[key] = entry

    trends = stats.entry_trends(entry)
    assert trends is None or isinstance(trends, dict)
    body = stats.build_summary_response()
    assert key in body and "scores" in body[key]


def test_text_from_storage_is_single_lined(folded):
    def poison(doc):
        count = len(doc["rows"])
        _set_or_add_column(doc, "error", ["boom\nFORGED\x00\x1b\u2028tail"] + [None] * (count - 1))
        _set_or_add_column(doc, "critical_metrics",
                           [orjson.dumps(["tps\nFORGED", "stall_count"]).decode()]
                           + [None] * (count - 1))

    _mutate_document(poison)
    row = next(r for r in db.get_model_history(KEY, 10)
               if r["ts_epoch"] == _chunk()["min_ts"])
    assert row["error"] == "boom FORGEDtail"
    assert row["critical_metrics"] == ["tps FORGED", "stall_count"]


def test_archived_by_outside_the_allowlist_is_not_served(folded):
    db.set_archived([KEY], True, "manual")
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE model_state SET archived_by = ? WHERE model_key = ?",
            ("manual\nFORGED\x00", KEY))
        db._write_conn.commit()

    st._archived_model_keys[KEY] = db.load_all_archived()[KEY]
    assert st._archived_model_keys[KEY] is None, "membership kept, source neutralised"
    projection = stats._status_projection(KEY, {"status": "unknown"})
    assert projection["archived"] is True
    assert "archived_by" not in projection

    # Defense in depth: a warm in-memory map is validated at the projection.
    st._archived_model_keys[KEY] = "manual\nFORGED"
    assert "archived_by" not in stats._status_projection(KEY, {})
    st._archived_model_keys[KEY] = "auto"
    assert stats._status_projection(KEY, {})["archived_by"] == "auto"


# ── 5. Log sinks ───────────────────────────────────────────────────────────


def _unsafe(text: str) -> bool:
    return any(unicodedata.category(ch) in security.UNSAFE_TEXT_CATEGORIES
               for ch in text)


def _errors(caplog, needle: str) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING and needle in record.getMessage()]


def test_quarantine_log_is_one_safe_line(folded, caplog):
    cold_db.reset_generation()
    poison_key = "Evil\n::model\x00"
    chunk = {"kind": coldstore.KIND_TEST_RESULT, "model_key": poison_key,
             "test_type": "bench\nmark", "period_start": 0.0}
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        cold_db._quarantine_chunk(chunk, Exception("boom\nFORGED"))
    lines = _errors(caplog, "quarantined")
    assert len(lines) == 1
    assert not _unsafe(lines[0]) and "\n" not in lines[0]


def test_fold_refusal_log_is_one_safe_line(folded, caplog):
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="modelwatcher"):
        cold_db._record_cold_fold_refusal(
            ("Evil\n::model\x00", "bench\nmark", 0.0),
            Exception("boom\nFORGED\x1b"), time.time(), None)
    lines = _errors(caplog, "Cold fold refused")
    assert len(lines) == 1
    assert not _unsafe(lines[0]) and "\n" not in lines[0]


def test_corrupt_critical_metrics_json_logs_once_for_every_row(fresh_db, caplog):
    """A page of corrupt JSON is one bounded line, not one traceback per row."""
    reload_config()
    coltypes._projection_drops.clear()
    key = "Harden::corrupt"
    now = time.time()
    rows = []
    for i in range(5):
        row = h.record(now - 300 + 60 * i, tps=40.0 + i)
        row["critical_metrics"] = ["tps"]
        rows.append(row)
    h.seed({key: rows})
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE test_results SET critical_metrics = '{not json' WHERE model_key = ?",
            (key,),
        )
        db._write_conn.commit()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        served = db.get_model_history(key, 10)

    assert len(served) == 5, "the rows are still served"
    assert all("critical_metrics" not in row for row in served)
    lines = _errors(caplog, "critical_metrics")
    assert len(lines) == 1, f"expected one bounded cause line, got {len(lines)}"
    assert not _unsafe(lines[0]) and "\n" not in lines[0]
    assert len(lines[0]) <= security.MAX_SINGLE_LINE_LEN
    assert "{not json" not in lines[0], "the raw payload is never logged"


def test_archive_prune_log_is_one_safe_line(fresh_db, monkeypatch, caplog):
    key = "Evil\n::model\x00"
    _seed_and_fold(key, monkeypatch, rows=3)
    # The prune is opt-in (`auto_archive.prune_failures: false` ships): this
    # test is about the prune's log line, so it must ask for the prune.
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True, raising=False)
    # Damage the only chunk so the prune must skip this candidate and log it.
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE cold_chunks SET payload = X'00' WHERE model_key = ?", (key,))
        db._write_conn.commit()
    coldstore.clear_cache()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="modelwatcher"):
        outcome = db.prune_trailing_failures_and_set_archived({key}, "manual")
    assert outcome.skipped == {key}
    lines = _errors(caplog, "skipped")
    assert len(lines) == 1
    assert not _unsafe(lines[0]) and "\n" not in lines[0]
