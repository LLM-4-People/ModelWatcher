"""Round-30 S8-1: the stored-text budgets are UTF-8 bytes, not characters.

``security.single_line``/``bound_diagnostic_text`` were character budgets, and
the history admission owner priced the resulting text as if one character were
one byte. A provider string of 512 four-byte characters was legal, stored 2,048
bytes in ``error``, and reached 544.7 MiB of clean 93 x 720 startup RSS before a
cache or chart. These cases pin the byte contract at the sink, at the stored
row, and on a legacy/restored row whose 2,048-byte text predates the fix.
"""
from __future__ import annotations

import time

import pytest

from backend import coltypes, db, security, streaming

KEY = "R30::text-bytes"
EMOJI = "\U0001f600"


def _read_stored(key: str) -> tuple[int | None, int | None, int | None]:
    with db._ReadConn() as conn:
        row = conn.execute(
            "SELECT length(CAST(error AS BLOB)), "
            "length(CAST(request_id AS BLOB)), "
            "length(CAST(error_trace AS BLOB)) "
            "FROM test_results WHERE model_key = ? "
            "ORDER BY ts_epoch DESC LIMIT 1", (key,)).fetchone()
    return (row[0], row[1], row[2]) if row else (None, None, None)


def test_the_clip_helper_is_total_and_never_splits_a_code_point():
    """One UTF-8-safe clip: byte budget, valid prefix, no lone-surrogate raise."""
    assert security.clip_utf8_bytes(EMOJI * 512, 512) == EMOJI * 128
    assert len(security.clip_utf8_bytes(EMOJI * 512, 512).encode()) == 512
    # 511 ASCII bytes plus a four-byte code point: the code point does not fit
    # and is dropped whole, never split into undecodable bytes.
    assert security.clip_utf8_bytes("a" * 511 + EMOJI, 512) == "a" * 511
    # A lone surrogate is unstorable (sqlite3 and orjson reject it); the clip
    # drops it instead of raising on the error-trace path.
    assert security.clip_utf8_bytes("a\ud800b", 512) == "ab"


def test_single_line_and_stored_diagnostic_text_are_byte_bounded():
    error = security.single_line(EMOJI * 512)
    assert len(error) == 128 and len(error.encode()) == 512
    assert security.single_line("E" * 512) == "E" * 512
    assert security.single_line("E" * 513) == "E" * 512

    trace = security.bound_diagnostic_text(EMOJI * 2000,
                                          security.MAX_ERROR_TRACE_LEN)
    assert len(trace) == 500 and len(trace.encode()) == 2000
    trace.encode("utf-8")  # valid UTF-8, not a split code point

    # Every sink that renders provider text uses the same byte budget.
    assert len(security.sanitize_json_text({"k": EMOJI * 512}, 512)["k"]) == 128
    assert len(streaming._clean_request_id(EMOJI * 300)) == 64
    assert len(streaming._clean_request_id(EMOJI * 300).encode()) == 256


def test_a_lone_surrogate_in_a_provider_trace_is_dropped_not_raised():
    """``format_api_error`` parses a trace the provider can poison with \\ud800."""
    message, trace = security.format_api_error(
        400, '{"error":{"stack_trace":"x\\ud800y"}}')
    assert message == "HTTP 400: Bad request"
    assert trace == "xy"
    assert security.bound_diagnostic_text("a\ud800b", 2000) == "ab"
    assert streaming._clean_request_id("\ud800-id") is None


def test_the_writer_stores_and_serves_the_byte_budget(fresh_db):
    """512/256 four-byte characters become 512/256 bytes, stored and served."""
    now = time.time()
    record = db._normalized_record({
        "ts_epoch": now, "timestamp": "", "test_type": "benchmark",
        "available": True, "success": False, "degraded": False,
        "error": EMOJI * 512,
        "request_id": EMOJI * 255,
        "error_trace": EMOJI * 2000,
        "ttft_ms": 99.9,
    })
    assert len(record["error"].encode()) == 512
    assert len(record["request_id"].encode()) == 256
    assert len(record["error_trace"].encode()) == 2000
    db.insert_result(KEY, record)
    db.commit()

    error_bytes, request_bytes, trace_bytes = _read_stored(KEY)
    assert error_bytes <= security.MAX_SINGLE_LINE_LEN
    assert request_bytes <= security.MAX_REQUEST_ID_LEN
    assert trace_bytes <= security.MAX_ERROR_TRACE_LEN

    for rows in (db.get_model_history(KEY, 10),
                 db.load_recent_history_for_model(KEY)):
        served = rows[-1] if rows else {}
        assert len(served["error"].encode()) <= security.MAX_SINGLE_LINE_LEN
        assert len(served["request_id"].encode()) <= security.MAX_REQUEST_ID_LEN
        served["error"].encode("utf-8")


def test_a_legal_maximum_row_is_served_unchanged(fresh_db):
    """The exact 512/256-byte legal row survives both loaders byte for byte."""
    error = "E" * security.MAX_SINGLE_LINE_LEN
    request_id = "R" * security.MAX_REQUEST_ID_LEN
    trace = "T" * security.MAX_ERROR_TRACE_LEN
    record = db._normalized_record({
        "ts_epoch": time.time(), "timestamp": "", "test_type": "benchmark",
        "available": True, "success": False, "degraded": False,
        "error": error, "request_id": request_id, "error_trace": trace,
        "ttft_ms": 99.9,
    })
    db.insert_result(KEY + "::max", record)
    db.commit()

    assert coltypes._RESULT_TEXT_LIMITS["error"] == security.MAX_SINGLE_LINE_LEN
    assert coltypes._RESULT_TEXT_LIMITS["request_id"] == security.MAX_REQUEST_ID_LEN
    assert _read_stored(KEY + "::max") == (
        security.MAX_SINGLE_LINE_LEN,
        security.MAX_REQUEST_ID_LEN,
        security.MAX_ERROR_TRACE_LEN,
    )
    for rows in (db.get_model_history(KEY + "::max", 10),
                 db.load_recent_history_for_model(KEY + "::max")):
        served = rows[-1]
        assert served["error"] == error
        assert served["request_id"] == request_id


def test_a_legacy_overlong_row_is_bounded_by_the_sql_projection(fresh_db):
    """A pre-fix 2,048-byte row never becomes a long Python string on read.

    The row is inserted raw (the legacy/restored shape, bypassing the writer).
    The SQL projection cuts it to ``limit // 4`` characters before SQLite hands
    it to Python, so the served value is never the old 2,048-byte string.
    """
    now = time.time()
    db.insert_result(KEY + "::legacy", {
        "ts_epoch": now, "timestamp": "", "test_type": "benchmark",
        "available": True, "success": False, "degraded": False,
        "error": EMOJI * 512,          # 2,048 bytes pre-fix
        "request_id": EMOJI * 255,     # 1,020 bytes pre-fix
        "error_trace": EMOJI * 2000,   # 8,000 bytes pre-fix
        "ttft_ms": 99.9,
    })
    # A legacy ASCII row that is over budget but under 512 characters: a
    # Python-only clip would serve all 512, so its shorter served length proves
    # the SQL branch ran before materialisation.
    db.insert_result(KEY + "::legacy-ascii", {
        "ts_epoch": now + 1, "timestamp": "", "test_type": "benchmark",
        "available": True, "success": True, "degraded": False,
        "error": "E" * 600,
        "ttft_ms": 99.9,
    })
    db.commit()

    for loader in (db.load_recent_history_for_model,
                   lambda key, **_kwargs: db.get_model_history(key, 10)):
        rows = loader(KEY + "::legacy")
        served = rows[-1]
        assert len(served["error"].encode()) <= security.MAX_SINGLE_LINE_LEN
        assert len(served["request_id"].encode()) <= security.MAX_REQUEST_ID_LEN
        served["error"].encode("utf-8")

        ascii_rows = loader(KEY + "::legacy-ascii")
        ascii_error = ascii_rows[-1]["error"]
        assert len(ascii_error) <= security.MAX_SINGLE_LINE_LEN // 4
        assert len(ascii_error.encode()) <= security.MAX_SINGLE_LINE_LEN


def test_the_bounded_sql_projection_covers_the_two_retained_columns():
    """One builder from the read-contract byte limits; other columns refuse."""
    for column in ("error", "request_id"):
        sql = coltypes.bounded_text_sql(column)
        limit = coltypes._RESULT_TEXT_LIMITS[column]
        assert f"length(CAST({column} AS BLOB)) > {limit}" in sql
        assert f"substr({column}, 1, {limit // 4})" in sql
        assert f"END AS {column}" in sql
    with pytest.raises(ValueError, match="not a retained result text column"):
        coltypes.bounded_text_sql("model_key")


def test_the_default_history_projection_keeps_every_table_column(fresh_db):
    """Replacing ``SELECT *`` must not silently narrow a served history row."""
    now = time.time()
    record = {
        "ts_epoch": now, "timestamp": "2026-01-01T00:00:00Z",
        "test_type": "benchmark",
        "ttft_ms": 1.0, "tps": 1.0, "itl_reliable": True,
        "tpot_ms": 1.0, "total_latency_ms": 1.0,
        "token_count": 1, "completion_tokens": 1, "reasoning_tokens": 1,
        "chunk_token_ratio": 1.0, "chunk_token_cv": 1.0,
        "chunk_token_max": 1, "finish_reason": "stop",
        "stall_count": 0, "hiccup_count": 0,
        "raw_max_itl_ms": 1.0, "raw_median_itl_ms": 1.0,
        "raw_avg_itl_ms": 1.0, "raw_p99_itl_ms": 1.0,
        "effective_median_itl_ms": 1.0, "effective_avg_itl_ms": 1.0,
        "effective_p99_itl_ms": 1.0, "effective_itl_tail_ratio": 1.0,
        "effective_itl_tail_ratio_estimated": True,
        "network_rtt_ms": 1.0, "thinking_duration_ms": 1.0,
        "degraded": False, "degraded_reason": "d",
        "critical_metrics": ["m"], "retry_attempt": 0, "retry_total": 1,
        "retry_count": 0, "error": "e", "error_trace": "trace",
        "consistency_score": 1.0, "speed_score": 1.0,
        "stall_first_pct": 1.0, "stall_last_pct": 1.0,
        "stall_clusters": 0, "stall_ratio": 1.0,
        "network_jitter_ms": 1.0, "burst_arrivals": 0,
        "burst_arrival_pct": 1.0, "shrinkage_factor": 1.0,
        "frame_batch_pct": 1.0, "request_id": "r",
        "available": True, "success": True,
    }
    db.insert_result(KEY + "::full", db._normalized_record(record))
    db.commit()
    rows = db.get_model_history(KEY + "::full", 1)
    assert rows, "the full-column row was not served"
    served = rows[0]
    expected = set(db._RESULT_COLUMNS) - {"error_trace"}
    assert set(served) == expected, (
        f"default history projection lost {sorted(expected - set(served))} / "
        f"added {sorted(set(served) - expected)}")
