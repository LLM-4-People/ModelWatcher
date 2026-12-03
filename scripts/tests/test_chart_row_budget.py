"""The one hard row ceiling on a chart or history read window.

A modal "Max" chart used to decode and aggregate every retained row:
``build_chart_response`` set ``since`` to the model's first row, ``chart_read``
opened one snapshot, ``_cold_rows`` decoded every overlapping chunk (the page
budget is skipped when ``page is None``), and the aggregation had no LIMIT. A
second path had the same hole: ``get_model_history`` builds a page budget only
for the cursor-time sorts, so ``sort=-tps`` decoded a whole window for 50 rows.

``state.MAX_WINDOW_ROWS`` is a fixed safety bound (not a config key), enforced
by ``cold_db._cold_rows`` after the snapshot is pinned and before the first
chunk is decoded. The RAM-covered chart path aggregates ``recent_history``
directly, so ``build_chart_response`` applies the same bound there before any
bucketing. These tests pin the contract:

* an oversized window is a 400 in the builders' existing single-model error
  shape, and the decode spy stays empty; the bridge decides on chunk metadata
  alone (``coldstore.METADATA_COLUMNS``), so the refusal reads no chunk payload
  either - ``test_round26_cold_io.py`` pins that with a payload-fetch count and
  a trace assertion;
* a RAM-covered window over the bound is refused before the bucketing helper
  runs, because a valid document can size ``recent_history`` above the ceiling;
* a cap just above the seeded total still serves the recorded matrix bytes, so
  the ceiling cannot move a number on a normal read;
* the history sort without a cursor is refused, while the timeline page under
  the same cap still answers;
* the count runs inside the bridge's one snapshot; and
* a raw-only window (no chunks at all) is refused too, so the bound does not
  depend on the fold having run.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import _chart_matrix as matrix
import _cold_helpers as h
import orjson
import pytest

from backend import cold_db, coldstore, db, stats
from backend import state as st
from backend.config import reload_config
from backend.metrics import make_cache_entry
from backend.state import model_cache

FIXTURE = json.loads(
    (Path(__file__).parent / "_chart_matrix_fixture.json").read_text(encoding="utf-8"))


@pytest.fixture
def chart_matrix(fresh_db, monkeypatch):
    """Eight models covering fully cold, partially cold, and RAM-only charts."""
    reload_config()
    matrix.prepare(monkeypatch)
    return matrix


def _window_rows(key: str) -> int:
    """The bridge's own estimate: whole overlapping chunks plus raw rows."""
    with db._ReadConn() as conn:
        chunks = coldstore.overlapping_chunks(
            conn, cold_db.COLD_KIND, model_key=key)
        return sum(chunk["row_count"] for chunk in chunks) + conn.execute(
            "SELECT COUNT(*) FROM test_results WHERE model_key = ?", (key,)
        ).fetchone()[0]


# ``WINDOW_TOO_LARGE_ERROR`` is derived from MAX_WINDOW_ROWS at import, so it
# names the published policy limit; the tests lower the enforced budget through
# the same one attribute to reach the refusal without seeding 250k rows.
_POLICY_LIMIT_TEXT = f"{st.MAX_WINDOW_ROWS:,}"


def test_an_oversized_chart_window_is_refused_before_any_decode(
        chart_matrix, monkeypatch):
    decoded: list[tuple] = []
    real_decode = coldstore.decode_cached

    def spy(chunk, columns):
        decoded.append((chunk["model_key"], chunk["test_type"], chunk["period_start"]))
        return real_decode(chunk, columns)

    monkeypatch.setattr(coldstore, "decode_cached", spy)
    monkeypatch.setattr(st, "MAX_WINDOW_ROWS", 10)

    result = stats.build_chart_response(
        "Matrix::m0", None, matrix.BUCKETS, "modal", "benchmark", "speed")

    assert isinstance(result, tuple), "a refusal is a (body, status) pair"
    body, status = result
    assert status == 400, result
    assert body == {"error": st.WINDOW_TOO_LARGE_ERROR}
    assert "buckets" not in body, "a refusal carries no chart data"
    assert "narrower time range" in body["error"]
    assert _POLICY_LIMIT_TEXT in body["error"], (
        "the message must name the hard limit, not just say the window is big")
    assert decoded == [], (
        "the ceiling must be decided before a single chunk is decoded; "
        f"decoded instead: {decoded}")


def test_the_typed_refusal_carries_the_rows_and_the_enforced_budget(chart_matrix):
    with (
        db._ReadConn() as conn,
        pytest.raises(cold_db.ColdWindowTooLarge) as info,
        cold_db._cold_rows(conn, model_key="Matrix::m0", row_budget=10),
    ):
        pass
    assert info.value.limit == 10
    assert info.value.rows > info.value.limit


def test_a_cap_above_the_window_still_serves_the_recorded_bytes(
        chart_matrix, monkeypatch):
    """The ceiling is a gate, not a sampling knob: under it, bytes are unchanged."""
    key = matrix.MODELS[0]
    total = _window_rows(key)
    assert total > 0
    monkeypatch.setattr(st, "MAX_WINDOW_ROWS", total + 1)

    body = stats.build_chart_response(
        key, None, matrix.BUCKETS, "modal", "benchmark", "speed")
    assert isinstance(body, dict), body
    raw = orjson.dumps(body)
    expected = FIXTURE["cases"]["Matrix::m0|benchmark|speed|all"]
    assert len(raw) == expected["bytes"], (
        f"the cap changed the response size: {len(raw)} vs {expected['bytes']}")
    assert hashlib.sha256(raw).hexdigest() == expected["sha256"], (
        "the cap changed a served number")


def _ram_records(key: str, since: float) -> list[dict]:
    """The rows the RAM chart branch would aggregate for one range."""
    history = model_cache[key]["recent_history"]
    in_range = [row for row in history if row["ts_epoch"] >= since]
    return stats.final_checks(in_range)


def test_a_ram_covered_chart_window_is_refused_before_bucketing(
        chart_matrix, monkeypatch):
    """The RAM branch aggregated ``recent_history`` with no ceiling at all.

    ``recent_history`` is sized from the document, and a valid one can exceed
    the ceiling (``history_cap(700d, 300s, 3600s) = 262,080``); a Max chart on
    a covered range therefore aggregated more than ``MAX_WINDOW_ROWS`` RAM rows
    while the cold path refused the same window before decoding. The refusal
    must be the shared 400, before any bucketing.
    """
    key = matrix.RAM_ONLY
    since = matrix.RANGES["raw"]
    records = _ram_records(key, since)
    assert len(records) > 1, "the RAM fixture must hold several in-range finals"
    assert model_cache[key]["recent_history"][0]["ts_epoch"] <= since, (
        "this test must take the RAM-covered branch")
    monkeypatch.setattr(st, "MAX_WINDOW_ROWS", len(records) - 1)

    bucketing: list[tuple] = []
    real_params = stats._bucket_params

    def spy(*args, **kwargs):
        bucketing.append(args)
        return real_params(*args, **kwargs)

    monkeypatch.setattr(stats, "_bucket_params", spy)

    result = stats.build_chart_response(
        key, since, matrix.BUCKETS, "modal", "benchmark", "speed")

    assert isinstance(result, tuple), "a refusal is a (body, status) pair"
    body, status = result
    assert status == 400, result
    assert body == {"error": st.WINDOW_TOO_LARGE_ERROR}
    assert "buckets" not in body, "a refusal carries no chart data"
    assert bucketing == [], (
        f"the RAM ceiling must be decided before bucketing; ran {bucketing}")


def test_a_cap_above_the_ram_window_still_serves_the_recorded_bytes(
        chart_matrix, monkeypatch):
    """Under the ceiling, the RAM path's bytes are exactly the recorded matrix."""
    key = matrix.RAM_ONLY
    since = matrix.RANGES["raw"]
    records = _ram_records(key, since)
    assert records, "the RAM fixture has no in-range finals"
    monkeypatch.setattr(st, "MAX_WINDOW_ROWS", len(records) + 1)

    body = stats.build_chart_response(
        key, since, matrix.BUCKETS, "modal", "benchmark", "speed")
    assert isinstance(body, dict), body
    raw = orjson.dumps(body)
    expected = FIXTURE["cases"]["Matrix::m7|benchmark|speed|raw"]
    assert len(raw) == expected["bytes"], (
        f"the RAM cap changed the response size: {len(raw)} vs {expected['bytes']}")
    assert hashlib.sha256(raw).hexdigest() == expected["sha256"], (
        "the RAM cap changed a served number")


def test_a_non_time_history_sort_is_refused_under_the_same_ceiling(
        chart_matrix, monkeypatch):
    monkeypatch.setattr(st, "MAX_WINDOW_ROWS", 10)

    with pytest.raises(cold_db.ColdWindowTooLarge) as info:
        db.get_model_history("Matrix::m0", 50, sort="tps")
    assert info.value.limit == 10

    refusal = stats.build_history_response(
        "Matrix::m0", limit=50, sort="tps")
    assert refusal == ({"error": st.WINDOW_TOO_LARGE_ERROR}, 400)

    # The cursor-time page keeps its direction-aware budget: the same cap does
    # not refuse a 50-row timeline page of a model that holds more rows.
    rows = db.get_model_history("Matrix::m0", 50, sort="-time")
    assert len(rows) == 50


def test_the_window_count_runs_inside_the_read_snapshot(chart_matrix, monkeypatch):
    """The count and the decode must see one snapshot, not two.

    A fold commits a period's chunk insert and raw delete in one transaction; a
    count outside the bridge's ``BEGIN DEFERRED`` could be taken before that
    commit while the decode sees it after, missing the period entirely (or the
    reverse, counting rows no decode will serve).
    """
    real_count = cold_db._window_row_count
    observed: list[bool] = []

    def spy(conn, **kwargs):
        observed.append(conn.in_transaction)
        return real_count(conn, **kwargs)

    monkeypatch.setattr(cold_db, "_window_row_count", spy)

    body = stats.build_chart_response(
        "Matrix::m0", None, matrix.BUCKETS, "modal", "benchmark", "speed")
    assert isinstance(body, dict), body
    assert observed, "the window count did not run"
    assert observed == [True], (
        f"every window count must run inside the bridge transaction: {observed}")


def test_a_raw_only_window_is_refused_too(chart_matrix, monkeypatch):
    """Folding disabled (or nothing folded yet) still has to obey the ceiling."""
    key = "Raw::only"
    base = 1_700_000_000.0
    rows = [h.record(base + index * 60.0) for index in range(5)]
    h.seed({key: rows})
    model_cache[key] = make_cache_entry(first_ts_epoch=base, recent_history=[])
    try:
        with db._ReadConn() as conn:
            assert coldstore.overlapping_chunks(
                conn, cold_db.COLD_KIND, model_key=key) == [], (
                "this model must exercise the raw-only branch")
        monkeypatch.setattr(st, "MAX_WINDOW_ROWS", 3)
        body, status = stats.build_chart_response(
            key, None, matrix.BUCKETS, "modal", "benchmark", "speed")
        assert status == 400, body
        assert body == {"error": st.WINDOW_TOO_LARGE_ERROR}
    finally:
        model_cache.pop(key, None)
