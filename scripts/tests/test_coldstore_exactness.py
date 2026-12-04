"""Exactness: a chunk may only replace raw rows after proving it reproduces them.

Covers the fold's safety gate (byte-for-byte comparison, abort on a tampered
payload, nothing deleted), the decoder's digest/version checks, the refusal of
non-finite floats (``orjson`` would turn them into ``null`` without a word),
and the legacy v1 microsecond-delta decode that makes a historical chunk's two
writer clock reads round-trip exactly.
"""
import hashlib
import time
import zlib
from datetime import UTC, datetime, timedelta

import _cold_helpers as h
import orjson
import pytest

from backend import cold_db, coldstore, db
from backend.config import reload_config

KEY = "Exact::model"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@pytest.fixture
def old_rows(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = float(int((time.time() - 40 * h.DAY) // 86_400) * 86_400)
    rows = [h.record(start + 60 * i, tps=30.0 + i) for i in range(6)]
    h.seed({KEY: rows})
    return start


def _tampering_encoder(monkeypatch, *, recompute_digest: bool):
    original = coldstore.encode_rows

    def encoded(rows, model_key, test_type, *, columns, codec="zlib", level=9,
                row_cap=None):
        chunk = original(rows, model_key, test_type, columns=columns,
                         codec=codec, level=level, row_cap=row_cap)
        document = orjson.loads(zlib.decompress(chunk["payload"]))
        index = document["cols"].index("ttft_ms")
        document["rows"][0][index] = float(document["rows"][0][index]) + 1.0
        raw = orjson.dumps(document)
        chunk["payload"] = zlib.compress(raw, level)
        # The tamper stays the only difference from a valid chunk: recompute
        # the declared length so the digest check (not the length guard) is the
        # refusal this fixture exercises.
        chunk["payload_len"] = len(chunk["payload"])
        if recompute_digest:
            chunk["payload_sha256"] = hashlib.sha256(raw).digest()
        return chunk

    monkeypatch.setattr(coldstore, "encode_rows", encoded)


def test_verify_gate_refuses_the_group_and_deletes_nothing(old_rows, monkeypatch):
    _tampering_encoder(monkeypatch, recompute_digest=True)
    assert db.fold_cold_once()["rows"] == 0
    assert h.chunk_count() == 0
    assert h.raw_count(KEY) == 6, "a refused group keeps every raw row"
    assert [r["attempts"] for r in cold_db.cold_fold_refusals()] == [1]


def test_digest_mismatch_refuses_the_group_and_deletes_nothing(old_rows, monkeypatch):
    _tampering_encoder(monkeypatch, recompute_digest=False)
    assert db.fold_cold_once()["rows"] == 0
    assert h.chunk_count() == 0
    assert h.raw_count(KEY) == 6, "a refused group keeps every raw row"
    assert "digest" in cold_db.cold_fold_refusals()[0]["last_error"]


def test_a_crash_before_commit_leaves_no_chunk_and_no_deletes(old_rows, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("simulated crash after encoding")

    monkeypatch.setattr(coldstore, "insert_or_merge_chunk", boom)
    with pytest.raises(RuntimeError):
        db.fold_cold_once()
    assert h.chunk_count() == 0
    assert h.raw_count(KEY) == 6


def test_decode_detects_a_corrupted_payload(old_rows):
    assert h.fold()["rows"] == 6
    with db._ReadConn() as conn:
        chunk = conn.execute("SELECT * FROM cold_chunks").fetchone()
    payload = bytearray(chunk["payload"])
    payload[0] ^= 0xFF
    tampered = dict(chunk)
    tampered["payload"] = bytes(payload)
    with pytest.raises(coldstore.ColdChunkCorrupt):
        coldstore.decode_chunk(tampered, cold_db.cold_columns())


def test_decode_refuses_an_unknown_encoding_version(old_rows):
    assert h.fold()["rows"] == 6
    with db._ReadConn() as conn:
        chunk = conn.execute("SELECT * FROM cold_chunks").fetchone()
    tampered = dict(chunk)
    tampered["encoding_version"] = coldstore.ENCODING_VERSION + 1
    with pytest.raises(coldstore.ColdChunkCorrupt):
        coldstore.decode_chunk(tampered, cold_db.cold_columns())


def test_a_non_finite_float_refuses_only_its_group(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = float(int((time.time() - 40 * h.DAY) // 86_400) * 86_400)
    h.seed({KEY: [h.record(start + 60 * i) for i in range(3)]})
    # The writer's validator drops an unusable number before storage; write the
    # infinity straight into the column so the fold meets what SQLite keeps.
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE test_results SET ttft_ms = ? WHERE model_key = ?",
            (float("inf"), KEY),
        )
        db._write_conn.commit()
    with db._write_lock, pytest.raises(coldstore.ColdEncodingError,
                                       match="non-finite"):
        coldstore.encode_rows(
            db._write_conn.execute(
                "SELECT * FROM test_results WHERE model_key = ?", (KEY,)
            ).fetchall(),
            KEY, "benchmark", columns=cold_db.cold_columns(),
            codec=cold_db.cold_codec()[0], level=cold_db.cold_codec()[1],
        )
    assert db.fold_cold_once()["chunks"] == 0
    assert h.chunk_count() == 0
    assert h.raw_count(KEY) == 3
    refusals = cold_db.cold_fold_refusals()
    assert len(refusals) == 1
    assert "non-finite" in refusals[0]["last_error"]
    assert refusals[0]["model_key"] == KEY
    # The next pass inside the backoff window must not retry (or log) it.
    assert db.fold_cold_once()["chunks"] == 0
    assert [r["attempts"] for r in cold_db.cold_fold_refusals()] == [1]


def test_v1_payload_fixture_decodes(fresh_db):
    """A stored v1 document (the historical shape) still decodes."""
    document = {
        "v": 1,
        "cols": ["id", "model_key", "ts_epoch", "_t", "available", "success"],
        "rows": [[7, "F::m", 1000.0, 4, 1, 0]],
    }
    raw = orjson.dumps(document)
    payload = zlib.compress(raw, 9)
    chunk = {
        "kind": coldstore.KIND_TEST_RESULT,
        "model_key": "F::m",
        "test_type": "benchmark",
        "period_start": 0.0,
        "encoding_version": 1,
        "codec": "zlib",
        "payload": payload,
        "payload_len": len(payload),
        "payload_sha256": hashlib.sha256(raw).digest(),
        "row_count": 1,
        "min_ts": 1000.0,
        "max_ts": 1000.0,
        "min_id": 7,
        "max_id": 7,
        "max_success_ts": None,
    }
    rows = coldstore.decode_chunk(chunk, cold_db.cold_columns())
    assert rows[0]["id"] == 7
    assert rows[0]["provider"] == "F"
    assert rows[0]["timestamp"] == h.stamp(1000.0 + 0.000004)
    assert rows[0]["success"] == 0


# ── v1 timestamp arithmetic (legacy decode only) ───────────────────────────
#
# Version 1 stored ``_t``, the microsecond delta between the stored text and
# ``round(ts_epoch * 1e6)``, and reconstructed the text through
# ``utc_now_iso()``. The encoder no longer writes that shape, but the decoder
# must reproduce it byte-identically forever, so its arithmetic stays pinned
# here with a test-local encoder for the fixture documents.

def _v1_delta(ts_epoch, stamp: str) -> int:
    """The v1 ``_t`` value for a stored text and its ``ts_epoch``."""
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    elapsed = moment - EPOCH
    micros = (
        (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000
        + elapsed.microseconds
    )
    return micros - round(ts_epoch * 1_000_000)


@pytest.mark.parametrize("delta", [0, 1, -1, 4, -4, 25, -25, 1223, -1223])
def test_v1_timestamp_delta_round_trips(delta):
    """Two clock reads: the delta is the only thing that keeps the text exact."""
    base = 1_790_000_000.123456
    stamp = h.stamp(base + delta / 1_000_000)
    assert _v1_delta(base, stamp) == delta
    assert coldstore._stamp_from_delta(base, delta) == stamp


def test_v1_timestamp_delta_property_over_100k_pairs():
    """Every microsecond phase and the observed drift range round-trip."""
    drifts = (0, 1, -1, 3, 4, 5, 12, 25, -25, 1200, -1200)
    base = 1_790_000_000.0
    for index in range(100_000):
        ts = base + (index % 86_400) + (index % 1_000_000) / 1_000_000
        delta = drifts[index % len(drifts)]
        stamp = h.stamp(ts + delta / 1_000_000)
        stored = _v1_delta(ts, stamp)
        assert coldstore._stamp_from_delta(ts, stored) == stamp
        assert stored == round((ts + delta / 1_000_000) * 1_000_000) - round(ts * 1_000_000)


def test_v1_microsecond_zero_is_stored_without_a_fraction():
    ts = 1_790_000_000.0
    stamp = h.stamp(ts)
    assert "." not in stamp
    assert coldstore._stamp_from_delta(ts, _v1_delta(ts, stamp)) == stamp


def test_the_v1_delta_cannot_spell_a_non_canonical_text():
    """A non-UTC text spelling cannot round-trip through v1; the gate caught it."""
    ts = 1_790_000_000.25
    stamp = "2026-09-21T11:33:20.250000+02:00"
    delta = _v1_delta(ts, stamp)
    assert coldstore._stamp_from_delta(ts, delta) != stamp


def test_epoch_alignment_is_floor_based():
    period = 86_400
    assert coldstore.period_start(0, period) == 0.0
    assert coldstore.period_start(86_400, period) == 86_400.0
    assert coldstore.period_start(86_399.999, period) == 0.0
    assert coldstore.period_start(86_400.000001, period) == 86_400.0


def test_stamp_formatter_is_the_state_owner():
    """Reconstruction goes through ``utc_now_iso`` (one formatter, one spelling)."""
    moment = EPOCH + timedelta(microseconds=1_790_000_000_000_004)
    assert coldstore._stamp_from_delta(1_790_000_000.0, 4) == moment.isoformat()
    assert h.stamp(1_790_000_000.0) == (EPOCH + timedelta(
        microseconds=1_790_000_000_000_000)).isoformat()


# ── Page budget direction (round 12) ───────────────────────────────────────
#
# ``_fill_cold_rows`` used to count the newest raw rows against every page's
# budget and to trust "raw rows alone fill the page" in both directions. An
# ascending page therefore returned the raw tail instead of the oldest folded
# rows, and a descending page after a refused fold group returned the old raw
# rows and skipped the newer folded chunk. The budget is now counted on the
# page's side of the next undecoded chunk, raw and cold rows together.


@pytest.fixture
def paged(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    return time.time()


def _period(now: float, days_ago: float) -> float:
    return float(int((now - days_ago * h.DAY) // 86_400) * 86_400)


def _walk(key: str, sort: str, page: int) -> list[float]:
    """Every page through the composite cursor; returns the ts order."""
    stamps: list[float] = []
    before = before_id = None
    while True:
        rows = db.get_model_history(
            key, page, sort=sort, columns=("id", "ts_epoch"),
            before=before, before_id=before_id,
        )
        stamps.extend(row["ts_epoch"] for row in rows)
        if len(rows) < page:
            return stamps
        before, before_id = rows[-1]["ts_epoch"], rows[-1]["row_id"]


def test_a_fully_cold_model_walks_ascending_and_descending_without_gaps(paged):
    key = "Exact::fully-cold"
    periods = [_period(paged, days) for days in (43, 42, 41)]
    expected = [p + 60 * i for p in periods for i in range(3)]
    h.seed({key: [h.record(ts) for ts in expected]})
    assert h.fold()["chunks"] == 3
    assert h.raw_count(key) == 0

    assert _walk(key, "time", 2) == expected
    assert _walk(key, "-time", 2) == list(reversed(expected))


def test_a_mixed_raw_and_cold_model_walks_both_directions(paged):
    key = "Exact::mixed"
    periods = [_period(paged, days) for days in (42, 41)]
    cold = [p + 60 * i for p in periods for i in range(3)]
    raw = [paged - 120, paged - 60, paged]
    h.seed({key: [h.record(ts) for ts in cold + raw]})
    assert h.fold()["chunks"] == 2
    assert h.raw_count(key) == 3
    expected = sorted(cold + raw)

    assert _walk(key, "time", 2) == expected
    assert _walk(key, "-time", 2) == list(reversed(expected))


def test_ascending_pages_return_the_oldest_folded_rows_not_the_raw_tail(paged):
    """The raw rows are the newest, so no ascending page may start with them."""
    key = "Exact::ascending"
    p1, p2 = _period(paged, 42), _period(paged, 41)
    h.seed({key: [h.record(p1 + 60 * i) for i in range(2)]
                 + [h.record(p2 + 60 * i) for i in range(4)]
                 + [h.record(paged - 60)]})
    assert h.fold()["chunks"] == 2

    assert _walk(key, "time", 1) == sorted(
        [p1, p1 + 60] + [p2 + 60 * i for i in range(4)] + [paged - 60]
    )
    # The audit's concrete page: limit 3 must not substitute the raw row.
    page = db.get_model_history(key, 3, sort="time")
    assert [row["ts_epoch"] for row in page] == [p1, p1 + 60, p2]


def test_a_refused_group_does_not_hide_a_newer_folded_chunk(paged):
    """A refused old period leaves raw rows older than a folded newer chunk.

    The descending fast path used to return those raw rows because they filled
    the page, skipping the newer chunk entirely.
    """
    key = "Exact::refused"
    p1, p2 = _period(paged, 42), _period(paged, 41)
    h.seed({key: [h.record(p1 + 60 * i, tps=float("inf"))
                  for i in range(5)]
                 + [h.record(p2 + 60 * i) for i in range(3)]})
    folded = h.fold()
    assert folded["chunks"] == 1 and h.raw_count(key) == 5
    assert cold_db.cold_fold_refusals()

    expected = sorted([p1 + 60 * i for i in range(5)]
                      + [p2 + 60 * i for i in range(3)])
    assert _walk(key, "-time", 2) == list(reversed(expected))
    assert _walk(key, "time", 2) == expected
    assert [row["ts_epoch"] for row in db.get_model_history(key, 3)] == [
        p2 + 120, p2 + 60, p2,
    ]


# ── Mixed chunk periods (round 12, round 2) ────────────────────────────────
#
# ``period_seconds`` is stored per chunk, so changing
# ``cold_chunk_period_seconds`` and restoring a backdated raw row leaves an
# older, longer chunk beside a newer, shorter one. Period starts ascending no
# longer order period ends, and the page budget used to stop at the *next*
# chunk's end - skipping a newer row that sat in the longer older chunk. The
# stop rule now takes the true extreme over every remaining chunk.

_WEEK = 7 * h.DAY


def _week(now: float, days_ago: float) -> float:
    return float(int((now - days_ago * h.DAY) // _WEEK) * _WEEK)


def _fold_all(monkeypatch) -> int:
    monkeypatch.setattr(h.c, "cold_fold_batch_chunks", 64)
    total = 0
    for _ in range(8):
        chunks = h.fold()["chunks"]
        total += chunks
        if not chunks:
            return total
    raise AssertionError("the fold did not drain in eight passes")


def _pairs(rows) -> list[tuple]:
    return [(row["ts_epoch"], row["row_id"]) for row in rows]


def _walk_pairs(key: str, sort: str, page: int, since=None,
                until=None) -> list[tuple]:
    """Every page through the composite cursor; every page but the last is full."""
    pairs: list[tuple] = []
    before = before_id = None
    while True:
        rows = db.get_model_history(
            key, page, sort=sort, columns=("id", "ts_epoch"),
            since=since, until=until, before=before, before_id=before_id,
        )
        assert len(rows) <= page, "a page may never exceed its limit"
        pairs.extend(_pairs(rows))
        if len(rows) < page:
            return pairs
        before, before_id = rows[-1]["ts_epoch"], rows[-1]["row_id"]


def test_a_longer_older_chunk_is_not_skipped_by_a_descending_page(paged, monkeypatch):
    """The exact layout: 7-day chunk at T..T+7d holds T+6.8d; 1-day chunks at T+5d/T+6d."""
    key = "Exact::period-change"
    base = _week(paged, 45)
    monkeypatch.setattr(h.c, "cold_chunk_period_seconds", _WEEK)
    newest = base + 6.8 * h.DAY
    h.seed({key: [h.record(newest)]})
    assert _fold_all(monkeypatch) == 1
    monkeypatch.setattr(h.c, "cold_chunk_period_seconds", h.DAY)
    short = [base + 5 * h.DAY + 3600, base + 6 * h.DAY + 3600]
    h.seed({key: [h.record(ts) for ts in short]})
    assert _fold_all(monkeypatch) == 2
    expected = sorted([*short, newest])

    page = db.get_model_history(key, 1)
    assert [row["ts_epoch"] for row in page] == [newest], (
        "the descending page must reach the row in the longer older chunk"
    )
    assert _walk_pairs(key, "-time", 1) == [
        (ts, row_id) for ts, row_id in _pairs(db.get_model_history(
            key, 100, sort="-time", columns=("id", "ts_epoch")))
    ]
    assert [ts for ts, _row_id in _walk_pairs(key, "-time", 1)] == list(reversed(expected))
    assert [ts for ts, _row_id in _walk_pairs(key, "time", 1)] == expected


# (name, phases, raw rows at ``paged + offset``); phases are (period, rows).
_FUZZ_CASES = [
    ("long-only", [(_WEEK, [(6.8 * h.DAY, "benchmark")])], []),
    ("period-change", [
        (_WEEK, [(6.8 * h.DAY, "benchmark")]),
        (h.DAY, [(5 * h.DAY + 60, "benchmark"), (6 * h.DAY + 60, "benchmark")]),
    ], []),
    ("many-short", [
        (_WEEK, [(6.8 * h.DAY, "benchmark")]),
        (h.DAY, [(i * h.DAY + 60, "benchmark") for i in range(1, 7)]),
    ], []),
    ("short-before", [
        (_WEEK, [(6.8 * h.DAY, "benchmark")]),
        (h.DAY, [(h.DAY + 60, "benchmark")]),
    ], []),
    ("long-low", [
        (_WEEK, [(0.5 * h.DAY, "benchmark")]),
        (h.DAY, [(5 * h.DAY + 60, "benchmark"), (6 * h.DAY + 60, "benchmark")]),
    ], []),
    ("two-long", [
        (_WEEK, [(6.8 * h.DAY, "benchmark"), (-6.2 * h.DAY, "benchmark")]),
        (h.DAY, [(5 * h.DAY + 60, "benchmark")]),
    ], []),
    ("three-day", [
        (3 * h.DAY, [(2.9 * h.DAY, "benchmark"), (5.9 * h.DAY, "benchmark")]),
        (h.DAY, [(4 * h.DAY + 60, "benchmark")]),
    ], []),
    ("two-day", [
        (2 * h.DAY, [(5.9 * h.DAY, "benchmark")]),
        (h.DAY, [(h.DAY + 60, "benchmark"), (4 * h.DAY + 60, "benchmark")]),
    ], []),
    ("six-hour", [
        (_WEEK, [(6.8 * h.DAY, "benchmark")]),
        (6 * 3600, [(5 * h.DAY + 300, "benchmark"), (6 * h.DAY + 300, "benchmark")]),
    ], []),
    ("two-types", [
        (_WEEK, [(6.8 * h.DAY, "benchmark"), (6.2 * h.DAY, "health")]),
        (h.DAY, [(5 * h.DAY + 60, "health"), (5 * h.DAY + 120, "benchmark")]),
    ], []),
    ("raw-newest", [
        (_WEEK, [(6.8 * h.DAY, "benchmark")]),
        (h.DAY, [(5 * h.DAY + 60, "benchmark")]),
    ], [(-180, "benchmark"), (-60, "benchmark")]),
    ("duplicate-stamp", [
        (_WEEK, [(0.5 * h.DAY, "benchmark")]),
        (h.DAY, [(5 * h.DAY + 60, "benchmark")]),
    ], [(-60, "benchmark"), (-(45 * h.DAY) + 5 * h.DAY + 60, "benchmark")]),
]


def _seed_fuzz_case(key: str, paged: float, case, monkeypatch) -> list[float]:
    """Run the case's fold phases, then leave its raw rows; returns every stamp."""
    _name, phases, raw = case
    base = _week(paged, 45)
    stamps: list[float] = []
    for period, rows in phases:
        monkeypatch.setattr(h.c, "cold_chunk_period_seconds", period)
        h.seed({key: [h.record(base + off, test_type=tt) for off, tt in rows]})
        _fold_all(monkeypatch)
        stamps.extend(base + off for off, _tt in rows)
    if raw:
        h.seed({key: [h.record(paged + off, test_type=tt) for off, tt in raw]})
        stamps.extend(paged + off for off, _tt in raw)
    return sorted(stamps)


@pytest.mark.parametrize("case", _FUZZ_CASES, ids=[case[0] for case in _FUZZ_CASES])
def test_mixed_period_page_walks_match_the_brute_force_window(
        paged, monkeypatch, case):
    """Twelve layouts: both directions, exact page sizes, no skip or repeat."""
    key = f"Exact::fuzz::{case[0]}"
    expected = _seed_fuzz_case(key, paged, case, monkeypatch)
    oracle = _pairs(db.get_model_history(
        key, 5000, sort="time", columns=("id", "ts_epoch")))
    assert sorted(ts for ts, _row_id in oracle) == expected, "the seed layout drifted"

    for page in (1, 2, 3, 7):
        assert _walk_pairs(key, "time", page) == oracle
        assert _walk_pairs(key, "-time", page) == list(reversed(oracle))

    base = _week(paged, 45)
    since, until = base + 3 * h.DAY, base + 6.5 * h.DAY
    window = _pairs(db.get_model_history(
        key, 5000, sort="time", since=since, until=until,
        columns=("id", "ts_epoch")))
    assert _walk_pairs(key, "time", 2, since=since, until=until) == window
    assert _walk_pairs(key, "-time", 2, since=since, until=until) == list(
        reversed(window))


# ── Mutation-audit prevention: chunk metadata and payload identity ─────────
# These predicates are invisible on a normal success-only chunk: `and`/`or`
# agree when every row succeeds, `min`/`max` agree when ids happen to ascend,
# a wrong-width row is usually caught by the decoder's generic wrapper, and the
# provider skip is only exercised when the stored row carries one.

def test_max_success_ts_requires_both_reachable_and_successful(paged, monkeypatch):
    """A reachable-but-failed row is not a success, and must not extend the prune.

    The archive prune uses ``max_success_ts`` as its cutoff. ``or`` would let a
    stream-error/reasoning-only row preserve the trailing failures the prune
    exists to remove.
    """
    key = "Exact::success-metadata"
    period = _period(paged, 41)
    h.seed({key: [
        h.record(period + 60, tps=42.0),
        h.record(period + 120, available=True, success=False,
                 error="stream error during thinking"),
    ]})
    assert h.fold()["chunks"] == 1
    with db._ReadConn() as conn:
        chunk = conn.execute("SELECT * FROM cold_chunks").fetchone()
    assert chunk["max_success_ts"] == period + 60
    assert chunk["row_count"] == 2

    monkeypatch.setattr(h.c, "auto_archive_prune_failures", True)
    db.prune_trailing_failures_and_set_archived({key}, "auto")
    assert [
        row["ts_epoch"]
        for row in db.get_model_history(key, 10, sort="time",
                                        columns=("id", "ts_epoch"))
    ] == [period + 60]


def test_min_id_is_the_smallest_row_id_not_the_largest(fresh_db):
    """Ids need not follow timestamps, so the advertised range must use min/max."""
    reload_config()
    rows = [
        dict(h.record(1000.0), id=10),
        dict(h.record(2000.0), id=30),
        dict(h.record(3000.0), id=20),
    ]
    columns = ("id", "ts_epoch", "timestamp", "available", "success",
               "retry_attempt")
    chunk = coldstore.encode_rows(
        rows, "Meta::ids", "benchmark", columns=columns, codec="zlib", level=9,
    )
    assert (chunk["min_id"], chunk["max_id"]) == (10, 30)


def test_a_row_of_the_wrong_width_is_a_named_corruption(paged):
    """The width check must name the row disagreement, not a generic unpack fail.

    ``decode_chunk`` wraps any conversion exception as ``ColdChunkCorrupt``, so
    the class alone is not enough: the width branch is the diagnostic that says
    which invariant broke, and a disabled branch degrades to "payload shape is
    invalid (ValueError)".
    """
    key = "Exact::row-width"
    period = _period(paged, 41)
    columns = cold_db.cold_columns(db._write_conn)
    rows = [dict(h.record(period + 60), id=1),
            dict(h.record(period + 120), id=2)]
    chunk = coldstore.encode_rows(
        rows, key, "benchmark", columns=columns, codec="zlib", level=9,
    )
    document = orjson.loads(zlib.decompress(chunk["payload"]))
    document["rows"][0].pop()
    raw = orjson.dumps(document)
    chunk["payload"] = zlib.compress(raw, 9)
    chunk["payload_len"] = len(chunk["payload"])
    chunk["payload_sha256"] = hashlib.sha256(raw).digest()
    with pytest.raises(coldstore.ColdChunkCorrupt, match="row width"):
        coldstore.decode_chunk(chunk, columns)


def test_v2_carries_the_stored_provider_literally(paged):
    """Version 2 stores the provider instead of deriving it from the key.

    ``parse_model_key``'s prefix is what the writer uses, but an imported row
    can carry any provider. Storing it literally makes the fold total over that
    row; version 1 reconstructed it and refused the group forever.
    """
    key = "Exact::provider"
    period = _period(paged, 41)
    columns = cold_db.cold_columns(db._write_conn)
    rows = [dict(h.record(period + 60), id=1, provider="Different Display Name")]
    chunk = coldstore.encode_rows(
        rows, key, "benchmark", columns=columns, codec="zlib", level=9,
    )
    document = orjson.loads(zlib.decompress(chunk["payload"]))
    assert document["v"] == 2
    assert "provider" in document["cols"]
    assert "timestamp" in document["cols"]
    decoded = coldstore.decode_chunk(chunk, columns)
    assert decoded[0]["provider"] == "Different Display Name"
    assert decoded[0]["provider"] != key.split("::", 1)[0]


def test_a_raw_row_at_the_chunk_edge_takes_the_descending_fast_path(
        paged, monkeypatch):
    """``raw_min == edge`` is still "raw rows are newest".

    The chunk's period end is exclusive, so a raw row starting exactly there is
    newer than every folded row. ``>=`` returns the raw page without decoding;
    ``>`` decodes a chunk it cannot need. The answer is identical either way,
    so the observable contract is the decode count.
    """
    key = "Exact::raw-edge"
    period = _period(paged, 41)
    h.seed({key: [h.record(period + 60)]})
    assert h.fold()["chunks"] == 1
    edge = period + 86_400
    h.seed({key: [h.record(edge)]})
    coldstore.cache().clear()
    decoded = []
    original = coldstore.decode_cached

    def counting(chunk, columns):
        decoded.append(chunk["period_start"])
        return original(chunk, columns)

    monkeypatch.setattr(coldstore, "decode_cached", counting)
    rows = db.get_model_history(key, 1)

    assert [row["ts_epoch"] for row in rows] == [edge]
    assert decoded == [], "a page whose raw rows are newest decoded a chunk"


def test_a_chunk_ending_exactly_at_the_cutoff_is_deleted_without_a_decode(
        fresh_db, monkeypatch):
    """A period ending exactly at the cutoff is wholly expired, not a straddler.

    ``period_end <= cutoff`` deletes the chunk by identity; ``<`` decodes it,
    finds no surviving row, and deletes it too. The rows and the returned count
    are identical, so the contract is that the boundary chunk takes the
    metadata-only path.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    now = time.time()
    key = "Purge::edge"
    start = float(int((now - 40 * h.DAY) // 86_400) * 86_400)
    h.seed({key: [h.record(start + 60), h.record(start + 120)]})
    assert h.fold()["chunks"] == 1
    decoded = []
    original = coldstore.get_chunk

    def counting(*args, **kwargs):
        decoded.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(coldstore, "get_chunk", counting)
    deleted = db.delete_old_results(
        start + 86_400, db.cache_stamp(),
    )

    assert deleted == 2
    assert h.chunk_count() == 0
    assert decoded == [], "a chunk ending at the cutoff was decoded"
