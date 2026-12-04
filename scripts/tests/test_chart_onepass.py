"""One cold materialization per chart response, and the one Server-Timing owner.

The pre-fix builder issued up to six separate cold reads for one modal chart -
``query_time_range``, ``query_bucketed_history``, ``get_model_history``,
``query_range_reliability``, ``query_bucketed_reliability``, and the cross-type
TTFT query - and each one decoded the same chunks and rebuilt its own
``temp.cold_rows``. These tests pin the one-pass contract:

* a chart response reads one connection, one snapshot, and one materialized
  cold row set, and decodes each overlapping chunk exactly once;
* the response JSON is byte-identical to the matrix recorded from the parent
  commit (``_chart_matrix_fixture.json``);
* a corrupt chunk on the chart path still raises, and the checkout is released;
* a range ``recent_history`` already covers never looks at the cold tier; and
* ``Server-Timing: app;dur=<ms>`` is added once, on API responses only, for a
  200, a conditional 304, and HEAD, without changing gzip or the ETag.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import _chart_matrix as matrix
import pytest
from fastapi.testclient import TestClient

from backend import cold_db, coldstore, db, stats
from backend import state as st
from backend.config import reload_config
from backend.main import app

FIXTURE = json.loads(
    (Path(__file__).parent / "_chart_matrix_fixture.json").read_text(encoding="utf-8"))
TIMING_RE = re.compile(r"^app;dur=\d+\.\d$")
STATIC_PATH = f"{st.c.static_url_prefix}/icon-32.png"


@pytest.fixture
def chart_matrix(fresh_db, monkeypatch):
    """Eight models covering fully cold, partially cold, and RAM-only charts."""
    reload_config()
    matrix.prepare(monkeypatch)
    return matrix


class _ColdCounter:
    """Counts the cold tier's work for one response without production hooks."""

    def __init__(self, monkeypatch):
        self.decodes: list[tuple] = []
        self.hits = 0
        self.fills = 0
        self.overlaps = 0
        self.checkouts = 0
        store = coldstore.cache()
        real_decode = coldstore.decode_chunk_iter
        real_cached = coldstore.decode_cached
        real_fill = cold_db._fill_cold_rows
        real_overlap = coldstore.overlapping_chunks
        real_enter = db._ReadConn.__enter__

        def decode(meta, columns):
            self.decodes.append(
                (meta["model_key"], meta["test_type"], meta["period_start"]))
            return real_decode(meta, columns)

        def cached(chunk, columns):
            if store.get(store.key(chunk)) is not None:
                self.hits += 1
            return real_cached(chunk, columns)

        def fill(conn, chunks, page, **kwargs):
            self.fills += 1
            return real_fill(conn, chunks, page, **kwargs)

        def overlap(*args, **kwargs):
            self.overlaps += 1
            return real_overlap(*args, **kwargs)

        def enter(instance):
            self.checkouts += 1
            return real_enter(instance)

        monkeypatch.setattr(coldstore, "decode_chunk_iter", decode)
        monkeypatch.setattr(coldstore, "decode_cached", cached)
        monkeypatch.setattr(cold_db, "_fill_cold_rows", fill)
        monkeypatch.setattr(coldstore, "overlapping_chunks", overlap)
        monkeypatch.setattr(db._ReadConn, "__enter__", enter)


def _chunk_keys(key: str) -> set[tuple]:
    with db._ReadConn() as conn:
        return {
            (chunk["model_key"], chunk["test_type"], chunk["period_start"])
            for chunk in coldstore.overlapping_chunks(
                conn, cold_db.COLD_KIND, model_key=key)
        }


def test_chart_json_matches_the_parent_commit_fixture(chart_matrix):
    """The one-pass read may not move a number or a byte of the JSON."""
    expected = FIXTURE["cases"]
    actual = chart_matrix.matrix_hashes()
    assert set(actual) == set(expected), (
        "the matrix's case list changed; regenerate the fixture with "
        "scripts/tests/_chart_matrix.py at the parent commit")
    changed = sorted(
        f"{name}: recorded {expected[name]['sha256'][:12]} "
        f"({expected[name]['bytes']} B), now {actual[name]['sha256'][:12]} "
        f"({actual[name]['bytes']} B)"
        for name in expected if actual[name] != expected[name])
    assert not changed, "chart JSON changed:\n" + "\n".join(changed)


def test_one_chart_response_decodes_each_overlapping_chunk_once(chart_matrix, monkeypatch):
    """One checkout, one materialization, one decode per chunk, no repeats."""
    expected = _chunk_keys(matrix.FULLY_COLD)
    assert expected, "the fully cold model must own folded chunks"
    coldstore.clear_cache()
    counter = _ColdCounter(monkeypatch)
    body = stats.build_chart_response(
        matrix.FULLY_COLD, None, matrix.BUCKETS, "modal", "benchmark", "speed")
    assert body["buckets"], "the fully cold chart must plot rows"
    assert counter.checkouts == 1, (
        f"one chart response opened {counter.checkouts} read connections")
    assert counter.fills == 1, (
        f"one chart response materialized {counter.fills} cold row sets")
    assert len(counter.decodes) == len(set(counter.decodes)), (
        "a chunk was decoded twice in one response")
    assert set(counter.decodes) == expected, (
        "the materialized set must equal every chunk overlapping the window")
    assert counter.hits == 0, (
        "with one materialization no decode may come from a repeated cache hit")


def test_a_corrupt_chunk_still_raises_and_releases_the_snapshot(chart_matrix):
    """A damaged chunk is a failure, never a shorter chart."""
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE cold_chunks SET payload = X'00' WHERE model_key = ? "
            "AND period_start = (SELECT MIN(period_start) FROM cold_chunks "
            "WHERE model_key = ?)", (matrix.FULLY_COLD, matrix.FULLY_COLD))
        db._write_conn.commit()
    coldstore.clear_cache()
    with pytest.raises(coldstore.ColdChunkCorrupt):
        stats.build_chart_response(
            matrix.FULLY_COLD, None, matrix.BUCKETS, "modal", "benchmark", "scores")
    assert db._read_active == 0, "the failed read left its connection checked out"


def test_a_ram_covered_range_never_touches_the_cold_tier(chart_matrix, monkeypatch):
    """A range recent_history covers reads raw rows only, not cold metadata."""
    coldstore.clear_cache()
    counter = _ColdCounter(monkeypatch)
    body = stats.build_chart_response(
        matrix.RAM_ONLY, matrix.RANGES["raw"], matrix.BUCKETS,
        "modal", "benchmark", "speed")
    assert body["buckets"], "the RAM model must plot its recent rows"
    assert counter.decodes == []
    assert counter.hits == 0
    assert counter.fills == 0
    assert counter.overlaps == 0, (
        "a RAM-covered chart must not even query cold_chunks")
    assert counter.checkouts == 1


def test_a_chart_read_releases_its_snapshot_on_error(fresh_db):
    """The chart scope is per response: an error rolls it back and checks in."""
    with pytest.raises(RuntimeError), db.chart_read("Matrix::none", 0.0) as read:
        assert read.source == cold_db.RAW_SOURCE
        raise RuntimeError("caller failed inside the scope")
    assert db._read_active == 0


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def test_api_responses_carry_one_well_formed_server_timing_header(client, fresh_db):
    response = client.get("/api/deploy-version")
    assert response.status_code == 200
    timing = response.headers.get("server-timing")
    assert timing is not None and TIMING_RE.match(timing), timing


def test_a_conditional_304_and_head_still_carry_server_timing(client, fresh_db):
    first = client.get("/api/providers")
    assert first.status_code == 200
    etag = first.headers["etag"]
    assert TIMING_RE.match(first.headers["server-timing"])

    conditional = client.get("/api/providers", headers={"If-None-Match": etag})
    assert conditional.status_code == 304
    assert TIMING_RE.match(conditional.headers["server-timing"])
    assert conditional.headers["etag"] == etag

    head = client.head("/api/providers")
    assert head.status_code == 200
    assert TIMING_RE.match(head.headers["server-timing"])


def test_gzip_and_the_etag_are_unchanged_by_server_timing(client, fresh_db):
    identity = client.get("/api/providers", headers={"Accept-Encoding": "identity"})
    negotiated = client.get("/api/providers", headers={"Accept-Encoding": "gzip"})
    assert negotiated.status_code == 200
    assert negotiated.headers["etag"] == identity.headers["etag"]
    assert negotiated.headers.get("content-encoding") == "gzip"
    assert TIMING_RE.match(negotiated.headers["server-timing"])


def test_static_assets_do_not_carry_server_timing(client, fresh_db):
    for path in (STATIC_PATH, "/", "/sw.js"):
        response = client.get(path)
        assert response.status_code == 200, (path, response.status_code)
        assert "server-timing" not in response.headers, path
