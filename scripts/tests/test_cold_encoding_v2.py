"""Cold payload encoding v2: literal ``timestamp`` and ``provider``.

The v1 format reconstructed ``timestamp`` from ``ts_epoch`` plus a microsecond
delta and derived ``provider`` from the model key. Any other accepted ISO
spelling (``Z``, an offset, a naive value, a space separator, fewer fractional
digits) or an imported provider that differed from the key prefix failed
``encode_verified`` and pinned the whole ``(model, type, period)`` group to the
raw tier forever, defeating age retention.

Version 2 stores both columns literally. Version-1 chunks stay readable and
must decode byte-identically; a merge or retention trim of one re-encodes it as
v2. The schema marker (v43) makes a build that predates v2 refuse the database
at boot instead of failing every v2 chunk read.

These tests cover the format, both decoders, the fold/merge path, and the
shape rules that keep a payload honest about which version it is.
"""
from __future__ import annotations

import hashlib
import random
import time
import zlib
from datetime import UTC, datetime, timedelta, timezone

import _cold_helpers as h
import orjson
import pytest

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config

DAY = 86_400.0
KEY = "Enc2::model"
UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The v1 decoder's output for the fixture document below, captured from the
# pre-v2 build. Non-null fields only; every other stored column is NULL.
V1_GOLDEN = [
    {
        "id": 7,
        "model_key": "F::m",
        "ts_epoch": 1000.0,
        "available": 1,
        "success": 0,
        "provider": "F",
        "test_type": "benchmark",
        "timestamp": "1970-01-01T00:16:40.000004+00:00",
    },
    {
        "id": 9,
        "model_key": "F::m",
        "ts_epoch": 1060.5,
        "available": 0,
        "success": 0,
        "tps": 42.5,
        "error": "boom",
        "provider": "F",
        "test_type": "benchmark",
        "timestamp": "1970-01-01T00:17:40.498777+00:00",
    },
]
V1_DOCUMENT = {
    "v": 1,
    "cols": ["id", "model_key", "ts_epoch", "_t", "available", "success",
             "tps", "error"],
    "rows": [
        [7, "F::m", 1000.0, 4, 1, 0, None, None],
        [9, "F::m", 1060.5, -1223, 0, 0, 42.5, "boom"],
    ],
}


# ── Fixture builders ───────────────────────────────────────────────────────


def _v1_delta(ts_epoch: float, stamp: str) -> int:
    """The historical ``_t`` value: stored instant minus ``round(ts*1e6)``."""
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    elapsed = moment - UNIX_EPOCH
    micros = (
        (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000
        + elapsed.microseconds
    )
    return micros - round(ts_epoch * 1_000_000)


def _v1_document(rows, columns) -> bytes:
    """The pre-v2 encoder's payload bytes for ``rows`` (provider omitted)."""
    cols = []
    for col in columns:
        if col == "provider":
            continue
        if col == "timestamp":
            cols.append("_t")
            continue
        if any(row.get(col) is not None for row in rows):
            cols.append(col)
    body = []
    for row in rows:
        values = []
        for col in cols:
            if col == "_t":
                values.append(_v1_delta(row["ts_epoch"], row["timestamp"]))
            else:
                values.append(row.get(col))
        body.append(values)
    return orjson.dumps({"v": 1, "cols": cols, "rows": body})


def _chunk(document: bytes, rows, key: str, test_type: str, *,
           version: int, period_start: float = 0.0,
           period_seconds: int = int(DAY), codec: str = "zlib") -> dict:
    payload = zlib.compress(document, 9) if codec == "zlib" else document
    return {
        "kind": coldstore.KIND_TEST_RESULT,
        "model_key": key,
        "test_type": test_type,
        "period_start": period_start,
        "period_seconds": period_seconds,
        "codec": codec,
        "encoding_version": version,
        "decode_row_cap": 0,
        "payload": payload,
        "payload_len": len(payload),
        "payload_sha256": hashlib.sha256(document).digest(),
        **coldstore.summarize(rows),
    }


def _v1_chunk() -> dict:
    """The fully-populated legacy fixture chunk (metadata matches its rows)."""
    raw = orjson.dumps(V1_DOCUMENT)
    chunk = _chunk(raw, [], "F::m", "benchmark", version=1,
                   period_seconds=int(DAY))
    chunk.update({
        "row_count": 2,
        "min_ts": 1000.0,
        "max_ts": 1060.5,
        "min_id": 7,
        "max_id": 9,
        "max_success_ts": None,
    })
    return chunk


def _non_null(row) -> dict:
    return {key: value for key, value in row.items() if value is not None}


def _old_start(days_ago: float, period: float = DAY) -> float:
    return float(int((time.time() - days_ago * DAY) // period) * period)


def _columns() -> tuple:
    return cold_db.cold_columns(db._write_conn)


def _store_v1(chunk: dict, rows) -> None:
    """Persist a hand-built v1 chunk through the store's own insert writer."""
    with db._write_lock, db._write_transaction():
        action = coldstore.insert_or_merge_chunk(
            db._write_conn, chunk, rows, columns=_columns(), codec="zlib",
            level=9, project=db._row_to_dict,
        )
    assert action == "inserted"
    coldstore.clear_cache()


# ── 1. Every accepted spelling and any provider round-trip ────────────────


def _spellings(instant: datetime) -> dict[str, str]:
    return {
        "canonical": instant.isoformat(),
        "z_millis": instant.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        "offset": instant.astimezone(timezone(timedelta(hours=2))).isoformat(),
        "naive": instant.replace(tzinfo=None).isoformat(),
        "space": instant.strftime("%Y-%m-%d %H:%M:%S.%f+00:00"),
    }


def test_every_legal_spelling_folds_and_serves_its_exact_text(
        fresh_db, monkeypatch):
    """The fold is total over accepted spellings; the served text is verbatim."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    instant = datetime(2026, 11, 1, 1, 0, 0, 287000, tzinfo=UTC)
    spellings = _spellings(instant)
    start = _old_start(40)
    rows = [h.record(start + 60 * index, timestamp=text, tps=40.0 + index)
            for index, text in enumerate(spellings.values())]
    h.seed({KEY: rows})
    assert h.fold()["chunks"] == 1
    assert h.raw_count(KEY) == 0
    assert cold_db.cold_fold_refusals() == []
    with db._ReadConn() as conn:
        chunk = conn.execute(
            "SELECT encoding_version FROM cold_chunks WHERE model_key = ?",
            (KEY,)).fetchone()
    assert chunk["encoding_version"] == coldstore.ENCODING_VERSION == 2

    served = db.get_model_history(KEY, 100, sort="time")
    assert sorted(row["timestamp"] for row in served) == sorted(spellings.values()), (
        "a folded row's stored spelling was rewritten")
    assert {row["timestamp"] for row in served} == set(spellings.values())
    for text in spellings.values():
        assert st.parse_instant(text) == instant, (
            f"the same instant spelled {text!r} parsed differently")
    assert cold_db.cold_corrupt_chunks() == []


def test_a_provider_that_differs_from_the_model_key_round_trips(
        fresh_db, monkeypatch):
    """An imported provider is not derivable from the key, so v2 stores it."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = _old_start(40)
    rows = [h.record(start + 60 * index, provider="Imported Provider",
                     tps=40.0 + index) for index in range(3)]
    h.seed({KEY: rows})
    # ``db.insert_result`` derives provider from the key (that is the writer's
    # rule); an import can store any value. Rewrite the column the way an
    # external import would land, then fold it.
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE test_results SET provider = ? WHERE model_key = ?",
            ("Imported Provider", KEY))
        db._write_conn.commit()
    assert h.fold()["chunks"] == 1
    assert cold_db.cold_fold_refusals() == []
    served = db.get_model_history(KEY, 100, sort="time")
    assert [row["provider"] for row in served] == ["Imported Provider"] * 3


def test_a_null_provider_round_trips_as_a_null(fresh_db):
    """A stored NULL stays NULL; the guard is about the column, not the value."""
    reload_config()
    columns = _columns()
    rows = [dict(h.record(1000.0), id=1, model_key="N::m", provider=None)]
    chunk = coldstore.encode_verified(
        rows, "N::m", "benchmark", columns=columns, codec="zlib", level=9,
        project=db._row_to_dict)
    decoded = coldstore.decode_chunk(chunk, columns)
    assert decoded[0]["provider"] is None
    assert (db._row_to_dict(decoded[0])
            == db._row_to_dict(dict(rows[0])))


def test_a_table_without_a_provider_column_round_trips_without_the_key(
        fresh_db):
    """The stored table owns ``provider``; without it no key may appear."""
    reload_config()
    with db._write_lock:
        db._write_conn.execute(
            "CREATE TABLE no_provider_results AS "
            "SELECT * FROM test_results WHERE 0")
        db._write_conn.execute(
            "ALTER TABLE no_provider_results DROP COLUMN provider")
        columns = tuple(row[1] for row in db._write_conn.execute(
            "PRAGMA table_info(no_provider_results)"))
        assert "provider" not in columns
        rows = [
            dict(h.record(1000.0 + index * 60), id=100 + index,
                 model_key="NP::m")
            for index in range(2)
        ]
        names = ",".join(columns)
        marks = ",".join("?" for _ in columns)
        db._write_conn.executemany(
            f"INSERT INTO no_provider_results ({names}) VALUES ({marks})",
            [[row.get(col) for col in columns] for row in rows],
        )
        db._write_conn.commit()
    with db._ReadConn() as conn:
        raw = conn.execute(
            "SELECT * FROM no_provider_results ORDER BY id").fetchall()
    assert len(raw) == 2

    chunk = coldstore.encode_verified(
        raw, "NP::m", "benchmark", columns=columns, codec="zlib", level=9,
        project=db._row_to_dict)
    decoded = coldstore.decode_chunk(chunk, columns)

    assert [dict(row) for row in raw] == decoded
    assert all("provider" not in row for row in decoded)
    assert ([db._row_to_dict(dict(row)) for row in raw]
            == [db._row_to_dict(row) for row in decoded])


# ── 2. Version 1 stays readable byte-for-byte ─────────────────────────────


def test_v1_fixture_decodes_byte_identically(fresh_db):
    """The historical document decodes to the pre-v2 build's exact row dicts."""
    reload_config()
    chunk = _v1_chunk()
    columns = _columns()
    rows = coldstore.decode_chunk(chunk, columns)
    assert [_non_null(row) for row in rows] == V1_GOLDEN
    assert all(set(row) == set(columns) for row in rows)
    # A v1 chunk never spells the literal columns.
    assert "timestamp" not in V1_DOCUMENT["cols"]
    assert "provider" not in V1_DOCUMENT["cols"]


@pytest.mark.parametrize("bad_version", [True, 1.0, "1", None])
def test_a_payload_version_must_be_a_real_integer(fresh_db, bad_version):
    """``True == 1`` and ``1.0 == 1`` used to pass the equality check."""
    reload_config()
    columns = _columns()
    assert len(coldstore.decode_chunk(_v1_chunk(), columns)) == 2

    document = orjson.loads(orjson.dumps(V1_DOCUMENT))
    if bad_version is None:
        document.pop("v")
        # A missing ``v`` also loses a top-level colon; the structural
        # pre-scan refuses the shape before the version check can speak.
        match = "not an integer|exactly one"
    else:
        document["v"] = bad_version
        match = "not an integer"
    with pytest.raises(coldstore.ColdChunkCorrupt, match=match):
        coldstore.decode_chunk(_with_payload(_v1_chunk(), document), columns)


def test_a_stored_v1_chunk_still_serves_the_same_rows(fresh_db):
    """The v1 compatibility anchor runs through the real read bridge."""
    reload_config()
    columns = _columns()
    rows = [
        dict(h.record(1000.0), id=100, provider="F", timestamp=h.stamp(1000.0)),
        dict(h.record(1060.5), id=200, provider="F",
             timestamp=h.stamp(1060.5), tps=42.5),
    ]
    v1 = _chunk(_v1_document(rows, columns), rows, "F::m", "benchmark",
                version=1)
    _store_v1(v1, rows)

    served = db.get_model_history("F::m", 10, sort="time")
    expected = [db._row_to_dict(dict(row)) for row in
                coldstore.decode_chunk(v1, columns)]
    assert served == expected
    assert [row["ts_epoch"] for row in served] == [1000.0, 1060.5]
    assert all(row["timestamp"] == h.stamp(ts)
               for row, ts in zip(served, (1000.0, 1060.5), strict=True))


def test_a_v1_chunk_survives_the_v43_marker_and_a_v2_chunk_is_served(
        fresh_db, monkeypatch):
    """Both versions read side by side on a database at the v43 ledger."""
    reload_config()
    with db._ReadConn() as conn:
        version = conn.execute(
            "SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert version >= 43

    columns = _columns()
    old_rows = [dict(h.record(1000.0), id=100, provider="F",
                     timestamp=h.stamp(1000.0))]
    _store_v1(_chunk(_v1_document(old_rows, columns), old_rows, "F::m",
                     "benchmark", version=1), old_rows)

    h.configure(monkeypatch, window=30 * h.DAY)
    start = _old_start(40)
    new_rows = [h.record(start + 60 * index, tps=41.0 + index)
                for index in range(2)]
    h.seed({"F::m": new_rows})
    assert h.fold()["chunks"] == 1
    with db._ReadConn() as conn:
        versions = {
            row[0] for row in conn.execute(
                "SELECT DISTINCT encoding_version FROM cold_chunks")
        }
    assert versions == {1, 2}
    served = db.get_model_history("F::m", 100, sort="time")
    assert [row["ts_epoch"] for row in served] == [
        1000.0, start, start + 60]
    assert served[0]["timestamp"] == h.stamp(1000.0)


# ── 3. New encodes are v2; a merge rewrites v1 as v2 ──────────────────────


def test_a_fresh_encode_is_v2(fresh_db):
    reload_config()
    columns = _columns()
    rows = [dict(h.record(1000.0, provider="F"), id=1)]
    chunk = coldstore.encode_rows(
        rows, "F::m", "benchmark", columns=columns, codec="zlib", level=9,
    )
    assert chunk["encoding_version"] == 2
    document = orjson.loads(zlib.decompress(chunk["payload"]))
    assert document["v"] == 2
    assert "timestamp" in document["cols"]
    assert "provider" in document["cols"]
    assert "_t" not in document["cols"]
    decoded = coldstore.decode_chunk(chunk, columns)
    assert decoded[0]["timestamp"] == rows[0]["timestamp"]
    assert decoded[0]["provider"] == "F"


def test_merging_a_v1_chunk_with_raw_rows_produces_a_v2_chunk_without_loss(
        fresh_db, monkeypatch):
    """The stray-row merge decodes v1 and re-encodes the union as v2."""
    reload_config()
    columns = _columns()
    key = "F::m"
    period = _old_start(40)
    old_rows = [
        dict(h.record(period + 60), id=100, provider="F",
             timestamp=h.stamp(period + 60), tps=10.0),
        dict(h.record(period + 120), id=200, provider="F",
             timestamp=h.stamp(period + 120), tps=11.0),
    ]
    _store_v1(_chunk(_v1_document(old_rows, columns), old_rows, key,
                     "benchmark", version=1, period_start=period),
              old_rows)

    h.configure(monkeypatch, window=30 * h.DAY)
    stray = h.record(period + 180, tps=12.0)
    db.insert_result(key, stray)
    db.commit()
    assert h.fold()["chunks"] == 1
    assert h.raw_count(key) == 0

    with db._ReadConn() as conn:
        merged = conn.execute(
            "SELECT encoding_version, row_count FROM cold_chunks "
            "WHERE model_key = ?", (key,)).fetchone()
    assert merged["encoding_version"] == 2
    assert merged["row_count"] == 3
    served = db.get_model_history(key, 10, sort="time")
    assert [row["ts_epoch"] for row in served] == [
        period + 60, period + 120, period + 180]
    assert [row["tps"] for row in served] == [10.0, 11.0, 12.0]
    assert served[0]["timestamp"] == old_rows[0]["timestamp"]
    assert served[1]["timestamp"] == old_rows[1]["timestamp"]
    assert served[2]["timestamp"] == stray["timestamp"]


def test_a_retention_trim_rewrites_a_v1_chunk_as_v2(fresh_db, monkeypatch):
    """A cutoff that cuts a v1 chunk decodes it and stores the survivors as v2."""
    reload_config()
    columns = _columns()
    key = "F::trim"
    period = _old_start(40)
    old_rows = [
        dict(h.record(period + 60 * index), id=100 + index, provider="F",
             timestamp=h.stamp(period + 60 * index), tps=10.0 + index)
        for index in range(3)
    ]
    _store_v1(_chunk(_v1_document(old_rows, columns), old_rows, key,
                     "benchmark", version=1, period_start=period),
              old_rows)
    # Warm the decoded cache with the v1 chunk: the rewrite must invalidate it.
    with db._ReadConn() as conn:
        stored = conn.execute("SELECT * FROM cold_chunks").fetchone()
    assert len(coldstore.decode_cached(stored, columns)) == 3

    h.configure(monkeypatch, window=30 * h.DAY)
    removed = db.delete_old_results(
        period + 120, db.cache_stamp(), archived_cutoff_epoch=None)

    assert removed == 2
    with db._ReadConn() as conn:
        chunk = conn.execute(
            "SELECT encoding_version, row_count FROM cold_chunks").fetchone()
    assert (chunk["encoding_version"], chunk["row_count"]) == (2, 1)
    served = db.get_model_history(key, 10, sort="time")
    assert [row["ts_epoch"] for row in served] == [period + 120]
    assert served[0]["timestamp"] == old_rows[2]["timestamp"]
    assert served[0]["tps"] == 12.0


# ── 4. The verification gate still refuses real loss ──────────────────────


def test_v2_round_trips_a_generated_batch(fresh_db):
    """A mixed batch of spellings/providers/null patterns survives the gate."""
    reload_config()
    columns = _columns()
    rng = random.Random(27)
    base = 1_790_000_000.0
    rows = []
    for index in range(2000):
        ts = base + index * 60 + (index % 1_000_000) / 1_000_000
        moment = datetime.fromtimestamp(ts, UTC)
        text = rng.choice([
            moment.isoformat(),
            moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            moment.astimezone(timezone(timedelta(hours=-5))).isoformat(),
            moment.replace(tzinfo=None).isoformat(),
            moment.strftime("%Y-%m-%d %H:%M:%S.%f+00:00"),
        ])
        rows.append(h.record(
            ts, timestamp=text, id=1000 + index, model_key="Prop::m",
            provider="Imported" if index % 3 == 0 else "Prop",
            tps=None if index % 7 == 0 else index + 0.5,
            ttft_ms=None if index % 11 == 0 else 100.0 + index,
        ))
    chunk = coldstore.encode_verified(
        rows, "Prop::m", "benchmark", columns=columns, codec="zlib", level=9,
        project=db._row_to_dict,
    )
    decoded = coldstore.decode_chunk(chunk, columns)
    assert [row["timestamp"] for row in decoded] == [row["timestamp"] for row in rows]
    assert [row["provider"] for row in decoded] == [row["provider"] for row in rows]
    assert [row["tps"] for row in decoded] == [row["tps"] for row in rows]
    assert chunk["encoding_version"] == 2


def test_encode_verified_refuses_a_different_field_value(fresh_db, monkeypatch):
    reload_config()
    columns = _columns()
    rows = [dict(h.record(1000.0), id=1, model_key="V::m"),
            dict(h.record(1060.0), id=2, model_key="V::m")]
    real_decode = coldstore.decode_chunk_iter

    def shifted(meta, decode_columns):
        for index, row in enumerate(real_decode(meta, decode_columns)):
            if index == 0:
                row["tps"] = (row.get("tps") or 0.0) + 1.0
            yield row

    monkeypatch.setattr(coldstore, "decode_chunk_iter", shifted)
    with pytest.raises(coldstore.ColdVerifyError, match="column tps"):
        coldstore.encode_verified(
            rows, "V::m", "benchmark", columns=columns, codec="zlib", level=9)


def test_encode_verified_refuses_a_corrupt_payload(fresh_db, monkeypatch):
    reload_config()
    columns = _columns()
    rows = [dict(h.record(1000.0), id=1, model_key="V::m")]
    real_encode = coldstore.encode_rows

    def corrupt(*args, **kwargs):
        chunk = real_encode(*args, **kwargs)
        payload = bytearray(chunk["payload"])
        payload[0] ^= 0xFF
        chunk["payload"] = bytes(payload)
        return chunk

    monkeypatch.setattr(coldstore, "encode_rows", corrupt)
    with pytest.raises(coldstore.ColdChunkCorrupt):
        coldstore.encode_verified(
            rows, "V::m", "benchmark", columns=columns, codec="zlib", level=9)


def test_a_v2_encode_refuses_an_unusable_literal_timestamp(fresh_db):
    reload_config()
    columns = _columns()
    row = dict(h.record(1000.0, timestamp="not-a-date"), id=1)
    # v2 stores text verbatim, so an arbitrary string is legal.
    chunk = coldstore.encode_rows(
        [row], "V::m", "benchmark", columns=columns, codec="zlib", level=9)
    assert coldstore.decode_chunk(chunk, columns)[0]["timestamp"] == "not-a-date"

    for bad in (None, 1234, ""):
        broken = dict(row)
        broken["timestamp"] = bad
        with pytest.raises(coldstore.ColdEncodingError, match="timestamp"):
            coldstore.encode_rows(
                [broken], "V::m", "benchmark", columns=columns,
                codec="zlib", level=9)


# ── 5. Per-version shape rules and the rollback gate ──────────────────────


def _payload(meta: dict) -> dict:
    return orjson.loads(zlib.decompress(meta["payload"]))


def _with_payload(meta: dict, document) -> dict:
    raw = orjson.dumps(document)
    tampered = dict(meta)
    tampered["payload"] = zlib.compress(raw, 9)
    tampered["payload_len"] = len(tampered["payload"])
    tampered["payload_sha256"] = hashlib.sha256(raw).digest()
    return tampered


@pytest.mark.parametrize(
    ("column", "value"),
    [("timestamp", h.stamp(1000.0)), ("provider", "F")],
)
def test_v1_document_cannot_carry_the_reconstructed_columns(fresh_db, column, value):
    reload_config()
    columns = _columns()
    document = orjson.loads(orjson.dumps(V1_DOCUMENT))
    document["cols"].append(column)
    for values in document["rows"]:
        values.append(value)
    chunk = _chunk(orjson.dumps(document), [], "F::m", "benchmark", version=1)
    chunk["row_count"] = 2
    chunk["min_ts"] = 1000.0
    chunk["max_ts"] = 1060.5
    chunk["min_id"] = 7
    chunk["max_id"] = 9
    chunk["max_success_ts"] = None
    with pytest.raises(coldstore.ColdChunkCorrupt, match="reconstructs"):
        coldstore.decode_chunk(chunk, columns)


def test_v2_document_cannot_carry_the_v1_delta(fresh_db):
    reload_config()
    columns = _columns()
    rows = [dict(h.record(1000.0), id=1)]
    chunk = coldstore.encode_rows(
        rows, "F::m", "benchmark", columns=columns, codec="zlib", level=9)
    document = _payload(chunk)
    document["cols"].append("_t")
    for values in document["rows"]:
        values.append(0)
    with pytest.raises(coldstore.ColdChunkCorrupt, match="v1 timestamp delta"):
        coldstore.decode_chunk(_with_payload(chunk, document), columns)


def test_a_payload_version_must_agree_with_the_chunk_metadata(fresh_db):
    reload_config()
    columns = _columns()
    rows = [dict(h.record(1000.0), id=1)]
    chunk = coldstore.encode_rows(
        rows, "F::m", "benchmark", columns=columns, codec="zlib", level=9)
    mislabelled = dict(chunk)
    mislabelled["encoding_version"] = 1
    with pytest.raises(coldstore.ColdChunkCorrupt,
                       match="disagrees with the chunk metadata"):
        coldstore.decode_chunk(mislabelled, columns)


def test_a_v2_document_requires_a_string_timestamp_and_provider(fresh_db):
    reload_config()
    columns = _columns()
    rows = [dict(h.record(1000.0), id=1)]
    chunk = coldstore.encode_rows(
        rows, "F::m", "benchmark", columns=columns, codec="zlib", level=9)
    document = _payload(chunk)
    index = document["cols"].index("timestamp")
    document["rows"][0][index] = None
    with pytest.raises(coldstore.ColdChunkCorrupt, match="timestamp"):
        coldstore.decode_chunk(_with_payload(chunk, document), columns)

    document = _payload(chunk)
    index = document["cols"].index("provider")
    document["rows"][0][index] = 42
    with pytest.raises(coldstore.ColdChunkCorrupt, match="provider"):
        coldstore.decode_chunk(_with_payload(chunk, document), columns)

    # A conforming encoder always emits `provider` when the table owns the
    # column, even when every value is NULL. Dropping it is a forged payload,
    # not a legal shape: the decoder would otherwise fall back to the key.
    document = _payload(chunk)
    index = document["cols"].index("provider")
    for values in document["rows"]:
        del values[index]
    del document["cols"][index]
    with pytest.raises(coldstore.ColdChunkCorrupt,
                       match="missing the stored provider"):
        coldstore.decode_chunk(_with_payload(chunk, document), columns)


def test_a_v1_only_build_refuses_a_v2_chunk(fresh_db, monkeypatch):
    """The rollback hazard: an old decoder must fail closed on a v2 chunk."""
    reload_config()
    columns = _columns()
    chunk = coldstore.encode_rows(
        [h.record(1000.0)], "F::m", "benchmark", columns=columns,
        codec="zlib", level=9)
    monkeypatch.setattr(coldstore, "SUPPORTED_ENCODING_VERSIONS", (1,))
    with pytest.raises(coldstore.ColdChunkCorrupt,
                       match="unsupported encoding_version 2"):
        coldstore.decode_chunk(chunk, columns)
