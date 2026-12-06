"""Readers: every union consumer, including the dangerous fully-cold cases.

A model with no raw row left used to look orphaned: ``_reconcile_read`` found
no newest row, cleared ``first_ts_epoch``, and reset the status on every boot;
the loaders reported no history; the history table paginated nothing. These
tests pin the union behaviour, the prune/retention chunk rewrites, and the
per-connection temp table the bridge creates.
"""
import subprocess
import sys
import threading
import time
from pathlib import Path

import _cold_helpers as h
import pytest

from backend import cold_db, coldstore, db
from backend import state as st
from backend.config import reload_config
from backend.state import model_cache

KEY = "Cold::model"
OTHER = "Cold::other"


def _old_periods(days: float, count: int = 3) -> list[float]:
    start = float(int((time.time() - days * h.DAY) // 86_400) * 86_400)
    return [start + i * 86_400 for i in range(count)]


@pytest.fixture
def fully_cold(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    periods = _old_periods(120)
    rows = []
    for index, start in enumerate(periods):
        rows.append(h.record(start + 60, tps=40.0 + index))
        rows.append(h.record(start + 120, test_type="health", ttft_ms=200.0))
    h.seed({KEY: rows})
    db.reconcile_model_state(full=True)
    result = h.fold()
    assert result["chunks"] == len(periods) * 2
    assert h.raw_count(KEY) == 0
    h.rebuild_cache([KEY])
    return {"periods": periods, "fold": result}


def test_query_time_range_reads_the_chunks(fully_cold):
    low, high = db.query_time_range(KEY, "benchmark", 0)
    assert low == fully_cold["periods"][0] + 60
    assert high == fully_cold["periods"][-1] + 60
    health = db.query_time_range(KEY, "health", 0)
    assert health == (fully_cold["periods"][0] + 120,
                      fully_cold["periods"][-1] + 120)


def test_loaders_see_a_fully_cold_model(fully_cold):
    last = db.load_all_last_results()[KEY]
    assert last["test_type"] == "health"
    assert last["ts_epoch"] == fully_cold["periods"][-1] + 120
    assert db.load_all_last_benchmark_results()[KEY]["tps"] == 42.0
    assert db.load_all_last_health_results()[KEY]["ttft_ms"] == 200.0
    assert db.load_all_last_successful_benchmarks()[KEY]["tps"] == 42.0
    assert db.load_all_last_successful_health_results()[KEY]["request_id"]
    with db._ReadConn() as conn:
        assert KEY in db._model_keys_with_results(conn)


def test_last_successful_check_prefers_the_final_row(fully_cold):
    start = fully_cold["periods"][-1]
    # A retry row newer than the last final success must not win the slot.
    h.seed({KEY: [
        h.record(start + 600, available=True, success=True),
        h.record(start + 660, available=True, success=True, degraded=True,
                 retry_attempt=1, retry_total=3),
    ]})
    h.fold()
    best = db._last_successful_check(KEY, "benchmark")
    assert best["ts_epoch"] == start + 600
    assert best.get("retry_attempt") is None


def test_reconcile_does_not_orphan_a_fully_cold_model(fully_cold):
    with db._ReadConn() as conn:
        before = tuple(conn.execute(
            "SELECT status, first_ts_epoch, last_result_id FROM model_state "
            "WHERE model_key = ?", (KEY,)).fetchone())
    db.reconcile_model_state(full=True)
    with db._ReadConn() as conn:
        after = tuple(conn.execute(
            "SELECT status, first_ts_epoch, last_result_id FROM model_state "
            "WHERE model_key = ?", (KEY,)).fetchone())
    assert after == before
    assert after[0] == "online"
    assert after[1] == fully_cold["periods"][0] + 60
    assert after[2] is not None


def test_a_fully_cold_old_model_offers_only_all_time(fully_cold):
    from backend import stats as stats_mod

    summary = stats_mod.build_summary_response()[KEY]
    assert summary["data_start_epoch"] == fully_cold["periods"][0] + 60
    assert summary["history_ranges"] == ["max"]
    assert summary["available_ranges"] == ["max"]


def test_prune_across_a_chunk_boundary(fully_cold, monkeypatch):
    monkeypatch.setattr(st.c, "auto_archive_prune_failures", True)
    start = fully_cold["periods"][-1]
    db.upsert_model_state(KEY, {"status": "degraded",
                                "first_ts_epoch": fully_cold["periods"][0] + 60})
    db.commit()
    # Same final success, then three trailing failures inside the same chunk.
    h.seed({KEY: [
        h.record(start + 900, available=True, success=True),
        *[h.record(start + 960 + 60 * i, available=False, success=False)
          for i in range(3)],
    ]})
    h.fold()
    # The public prune wrapper is the production archive owner: the cold
    # rewrite and the archive flag commit in the same transaction, and the
    # cache sync runs only after that commit.
    deleted = db.prune_trailing_failures_and_set_archived({KEY}, "manual")
    assert deleted[KEY] == 3
    with db._ReadConn() as conn:
        archived = conn.execute(
            "SELECT archived, archived_by FROM model_state WHERE model_key = ?",
            (KEY,)).fetchone()
    assert tuple(archived) == (1, "manual")
    with db._ReadConn() as conn, cold_db._cold_rows(conn, model_key=KEY) as source:
        rows = [tuple(row) for row in conn.execute(
            f"SELECT ts_epoch, available FROM {source} WHERE model_key = ? "
            "ORDER BY ts_epoch", (KEY,))]
    assert rows[-1][0] == start + 900
    assert all(row[1] for row in rows)


def test_retention_rewrites_chunks_and_keeps_first_ts(fully_cold):
    periods = fully_cold["periods"]
    cutoff = periods[0] + 90  # inside the first chunk: only its 60 s row expires
    deleted = db.delete_old_results(cutoff, db.cache_stamp(),
                                    archived_cutoff_epoch=None)
    assert deleted == 1
    with db._ReadConn() as conn:
        counts = dict(conn.execute(
            "SELECT period_start, row_count FROM cold_chunks WHERE model_key = ?",
            (KEY,)).fetchall())
        first = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert counts[periods[0]] == 1, "the chunk was rewritten, not dropped"
    assert first == periods[0] + 120, "first_ts includes the chunk's survivors"


def test_archived_cutoff_applies_to_chunks(fully_cold):
    periods = fully_cold["periods"]
    db.set_archived({KEY}, True, "manual")
    db.commit()
    cutoff = periods[1] + 90
    db.delete_old_results(None, db.cache_stamp(), archived_cutoff_epoch=cutoff)
    with db._ReadConn() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM cold_chunks WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert left >= 1
    low, _ = db.query_time_range(KEY, "benchmark", 0)
    assert low >= cutoff


def test_delete_removed_entries_deletes_chunks(fully_cold, monkeypatch):
    monkeypatch.setattr(st.c, "purge_removed_models", True)
    assert h.chunk_count() > 0
    result = db.delete_removed_entries(set(), {"Cold"})
    assert result["models"] == 1
    assert h.chunk_count() == 0
    assert h.raw_count(KEY) == 0


def test_two_concurrent_bridges_do_not_share_rows(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    start = _old_periods(40, count=1)[0]
    h.seed({KEY: [h.record(start + 60 * i) for i in range(4)],
            OTHER: [h.record(start + 60 + 60 * i) for i in range(3)]})
    h.fold()
    barrier = threading.Barrier(2, timeout=10)
    seen, errors = {}, []

    def worker(key):
        try:
            with db._ReadConn() as conn, cold_db._cold_rows(
                conn, model_key=key, finals_only=False,
            ) as source:
                barrier.wait()
                seen[key] = {row[0] for row in conn.execute(
                    f"SELECT model_key FROM {source}")}
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(key,))
               for key in (KEY, OTHER)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors, errors
    assert seen[KEY] == {KEY}
    assert seen[OTHER] == {OTHER}


def test_a_raising_read_leaves_no_temp_table(fully_cold):
    with pytest.raises(RuntimeError), db._ReadConn() as conn, cold_db._cold_rows(conn, model_key=KEY) as source:
        assert conn.execute(
            "SELECT name FROM sqlite_temp_master WHERE name = 'cold_rows'"
        ).fetchone() is not None
        assert "cold_rows" in source
        raise RuntimeError("consumer failed")
    with db._ReadConn() as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_temp_master WHERE name = 'cold_rows'"
        ).fetchone() is None


def test_a_completed_read_leaves_no_temp_table(fully_cold):
    with db._ReadConn() as conn, cold_db._cold_rows(conn, model_key=KEY):
        pass
    with db._ReadConn() as conn:
        assert conn.execute(
            "SELECT name FROM sqlite_temp_master WHERE name = 'cold_rows'"
        ).fetchone() is None


def test_no_chunk_yields_the_plain_table(fresh_db):
    with db._ReadConn() as conn, cold_db._cold_rows(conn, model_key="none") as source:
        assert source == "test_results"
        assert conn.execute(
            "SELECT name FROM sqlite_temp_master WHERE name = 'cold_rows'"
        ).fetchone() is None


def test_cache_budget_zero_still_decodes(fresh_db, monkeypatch):
    reload_config()
    start = _old_periods(40, count=1)[0]
    h.configure(monkeypatch, window=30 * h.DAY, cache_mb=0)
    h.seed({KEY: [h.record(start + 60 * i) for i in range(3)]})
    h.fold()
    with db._ReadConn() as conn:
        chunk = conn.execute("SELECT * FROM cold_chunks").fetchone()
        rows = coldstore.decode_cached(chunk, cold_db.cold_columns())
    assert len(rows) == 3
    assert coldstore.cache().usage() == (0, 0)
    assert model_cache is not None


def _verify_tool(*args) -> subprocess.CompletedProcess:
    script = Path(__file__).resolve().parents[2] / "scripts" / "util" / "verify_cold_store.py"
    return subprocess.run(
        [sys.executable, str(script), *args, "--db", str(db._db_path)],
        capture_output=True, text=True, timeout=180,
    )


def test_verify_tool_audits_a_folded_database(fully_cold):
    result = _verify_tool("--audit")
    assert result.returncode == 0, result.stderr
    assert "0 failure(s)" in result.stdout
    assert "chunk(s)" in result.stdout


def test_verify_tool_reports_a_corrupted_chunk(fully_cold):
    with db._write_lock:
        db._write_conn.execute("UPDATE cold_chunks SET payload = X'00'")
        db._write_conn.commit()
    result = _verify_tool("--audit")
    assert result.returncode == 1, result.stdout
    assert "FAIL" in result.stdout


def test_purge_keeps_a_retry_only_oldest_chunk_as_the_start(fresh_db, monkeypatch):
    """``min_ts`` covers finals only; the start must not skip a retry chunk."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    periods = _old_periods(120, count=2)
    p1, p2 = periods
    h.seed({KEY: [
        # The model's oldest period holds retry attempts only: the run's final
        # result landed after midnight, in the next period.
        h.record(p1 + 60, retry_attempt=1, retry_total=3),
        h.record(p1 + 120, retry_attempt=2, retry_total=3),
        h.record(p2 + 60, tps=41.0),
        h.record(p2 + 120, tps=42.0),
    ]})
    h.fold()
    db.reconcile_model_state(full=True)
    deleted = db.delete_old_results(p1 + 90, db.cache_stamp(),
                                    archived_cutoff_epoch=None)
    assert deleted == 1
    with db._ReadConn() as conn:
        first = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
        left = conn.execute(
            "SELECT min_ts, row_count FROM cold_chunks WHERE model_key = ? "
            "AND period_start = ?", (KEY, p1)).fetchone()
    assert left["min_ts"] is None and left["row_count"] == 1
    assert first is not None and first <= p1 + 120, first


def test_paging_past_a_cursor_inside_a_chunk_fills_the_page(fresh_db, monkeypatch):
    """A cursor in a chunk must not spend the decode budget on ineligible rows.

    The page budget counts whole chunks. When the cursor sits inside the newest
    chunk, that chunk contributes almost no eligible row, and counting its full
    ``row_count`` stopped the selection there: the page returned fewer rows than
    the limit and ``has_more`` read false while older chunks still held rows.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    periods = _old_periods(120)
    rows = [h.record(start + 60 * i, tps=40.0 + i)
            for start in periods for i in range(5)]
    h.seed({KEY: rows})
    db.reconcile_model_state(full=True)
    assert h.fold()["rows"] == len(rows)
    assert h.raw_count(KEY) == 0

    columns = db._HISTORY_TABLE_COLS
    pages, before, before_id = [], None, None
    while True:
        page = db.get_model_history(
            KEY, limit=4, test_type="benchmark", columns=columns,
            before=before, before_id=before_id)
        if not page:
            break
        pages.append(page)
        before = page[-1]["ts_epoch"]
        before_id = page[-1]["row_id"]
        if len(page) < 4:
            break
    assert [len(page) for page in pages] == [4, 4, 4, 3], [len(p) for p in pages]
    walked = [row["ts_epoch"] for page in pages for row in page]
    assert walked == sorted((row["ts_epoch"] for row in rows), reverse=True)
    assert len(set(walked)) == len(rows)


def test_recompute_does_not_commit_a_caller_owned_transaction(fresh_db, monkeypatch):
    """The cold bridge must never commit the transaction it was handed.

    ``_recompute_model_state`` runs inside the prune's transaction and inside
    migration v30's transaction on a connection that is neither the writer nor
    a pooled reader. The bridge used to decide "commit the temp rows" from
    ``conn is not _write_conn``; on a migration connection that published half
    the migration. The ownership is now an explicit parameter.
    """
    import sqlite3

    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    periods = _old_periods(120, count=2)
    h.seed({KEY: [h.record(start + 60) for start in periods]})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == 2

    ts = periods[-1] + 300
    conn = sqlite3.connect(str(db._db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(db._INSERT_SQL, db._record_to_row(KEY, h.record(ts)))
        db._recompute_model_state(KEY, conn)
        with db._ReadConn() as reader:
            visible = reader.execute(
                "SELECT COUNT(*) FROM test_results WHERE ts_epoch = ?", (ts,)
            ).fetchone()[0]
        assert visible == 0, "the bridge committed the caller's transaction"
        conn.commit()
        with db._ReadConn() as reader:
            visible = reader.execute(
                "SELECT COUNT(*) FROM test_results WHERE ts_epoch = ?", (ts,)
            ).fetchone()[0]
        assert visible == 1
    finally:
        conn.close()


def _paging_rows(periods, per_period=5):
    return [h.record(start + 60 * (i + 1), tps=40.0 + i)
            for start in periods for i in range(per_period)]


def test_ascending_pages_walk_a_fully_cold_model(fresh_db, monkeypatch):
    """The cursor must bound the decoded window in the sort direction.

    The bridge used to select cold chunks from ``since`` alone, so an ascending
    page stopped on the oldest chunk: the second page came back short with
    ``has_more`` false, and a cursor on a period boundary returned nothing.
    """
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    periods = _old_periods(120)
    rows = _paging_rows(periods)
    h.seed({KEY: rows})
    db.reconcile_model_state(full=True)
    assert h.fold()["rows"] == len(rows)
    assert h.raw_count(KEY) == 0

    expected = [row["ts_epoch"] for row in rows]
    walked, before, before_id = [], None, None
    columns = db._HISTORY_TABLE_COLS
    while True:
        page = db.get_model_history(KEY, limit=4, test_type="benchmark",
                                    columns=columns, sort="time",
                                    before=before, before_id=before_id)
        if not page:
            break
        walked.extend(row["ts_epoch"] for row in page)
        before, before_id = page[-1]["ts_epoch"], page[-1]["row_id"]
        if len(page) < 4:
            break
    assert walked == expected

    boundary = db.get_model_history(KEY, limit=4, columns=columns, sort="time",
                                    before=periods[1], before_id=0)
    assert len(boundary) == 4, "a cursor on a period boundary lost the page"
    assert boundary[0]["ts_epoch"] > periods[1]


def test_a_dated_descending_walk_with_a_deep_cursor_is_complete(fresh_db, monkeypatch):
    """``until`` plus a cursor must select periods before the cursor, not before ``until``."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    periods = _old_periods(200, count=5)
    rows = _paging_rows(periods, per_period=20)
    h.seed({KEY: rows})
    assert h.fold()["rows"] == len(rows)
    until = periods[3] + 1000
    expected = sorted((r["ts_epoch"] for r in rows if r["ts_epoch"] <= until),
                      reverse=True)

    watched, before, before_id = [], None, None
    while True:
        page = db.get_model_history(
            KEY, limit=10, sort="-time", until=until, before=before,
            before_id=before_id, columns=db._HISTORY_TABLE_COLS)
        if not page:
            break
        watched.extend(row["ts_epoch"] for row in page)
        if len(page) < 10:
            break
        before, before_id = page[-1]["ts_epoch"], page[-1]["row_id"]
    assert watched == expected


def test_a_finals_only_page_is_not_budgeted_by_retry_rows(fresh_db, monkeypatch):
    """A retry-heavy chunk must not satisfy the page budget by itself."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    p1, p2 = _old_periods(120, count=2)
    h.seed({KEY: [
        *[h.record(p1 + 60 * (i + 1), tps=40.0 + i) for i in range(60)],
        *[h.record(p2 + 10 + i, retry_attempt=1, retry_total=3)
          for i in range(95)],
        *[h.record(p2 + 2000 + 60 * i, tps=41.0 + i) for i in range(5)],
    ]})
    pre = db.get_model_history(KEY, 50, sort="-time", finals_only=True)
    assert len(pre) == 50
    h.fold()
    post = db.get_model_history(KEY, 50, sort="-time", finals_only=True)
    assert len(post) == 50
    assert [row["ts_epoch"] for row in post] == [row["ts_epoch"] for row in pre]


def test_the_data_start_uses_every_test_type_of_the_oldest_period(fresh_db, monkeypatch):
    """One period holds one chunk per test type; the earlier row wins."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    p = _old_periods(120, count=2)[0]
    h.seed({KEY: [
        h.record(p + 90, test_type="benchmark"),
        h.record(p + 30, test_type="health", ttft_ms=200.0),
        h.record(p + h.DAY + 60, test_type="benchmark"),
        h.record(p + h.DAY + 120, test_type="health", ttft_ms=210.0),
    ]})
    db.reconcile_model_state(full=True)
    assert h.fold()["chunks"] == 4
    with db._ReadConn() as conn:
        assert cold_db._data_start_epoch(conn, KEY) == p + 30
    db.reconcile_model_state(full=True)
    with db._ReadConn() as conn:
        stored = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert stored == p + 30


def test_a_purge_of_one_model_does_not_move_another_models_start(fresh_db, monkeypatch):
    """Only the model whose start row the purge deleted is repaired."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    other = "Cold::purged"
    p = _old_periods(120, count=2)[0]
    h.seed({
        KEY: [h.record(p + 30, retry_attempt=1, retry_total=3),
              h.record(p + 90),
              h.record(p + h.DAY + 60)],
        other: [h.record(p + 10)],
    })
    db.reconcile_model_state(full=True)
    h.fold()
    db.reconcile_model_state(full=True)
    assert db.delete_old_results(p + 20, db.cache_stamp(),
                                 archived_cutoff_epoch=None) == 1
    with db._ReadConn() as conn:
        starts = {row[0]: row[1] for row in conn.execute(
            "SELECT model_key, first_ts_epoch FROM model_state")}
    assert starts[KEY] == p + 30, "an unrelated purge moved this model's start"
    assert starts[other] is None


def test_a_purge_inside_a_retry_only_chunk_keeps_an_exact_start(fresh_db, monkeypatch):
    """A repaired start decodes the oldest period instead of a metadata bound."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    p1, p2 = _old_periods(120, count=2)
    h.seed({KEY: [
        h.record(p1 + 60, retry_attempt=1, retry_total=3),
        h.record(p1 + 120, retry_attempt=2, retry_total=3),
        h.record(p2 + 60, tps=41.0),
        h.record(p2 + 120, tps=42.0),
    ]})
    db.reconcile_model_state(full=True)
    h.fold()
    db.reconcile_model_state(full=True)
    assert db.delete_old_results(p1 + 90, db.cache_stamp(),
                                 archived_cutoff_epoch=None) == 1
    with db._ReadConn() as conn:
        stored = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert stored == p1 + 120


def test_a_corrupt_oldest_chunk_does_not_block_retention(fresh_db, monkeypatch):
    """An unreadable chunk keeps its model's stored start; the purge still commits."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    p1, p2 = _old_periods(120, count=2)
    h.seed({KEY: [h.record(p1 + 60), h.record(p2 + 60)]})
    db.reconcile_model_state(full=True)
    db.upsert_model_state(KEY, {"status": "online", "first_ts_epoch": p1 + 60})
    db.commit()
    h.fold()
    with db._write_lock:
        db._write_conn.execute(
            "UPDATE cold_chunks SET payload = X'00' WHERE period_start = ?", (p2,))
        db._write_conn.commit()
    # A second model proves the purge still ran for its own rows.
    h.seed({"Cold::fine": [h.record(p1 + 120)]})
    h.fold()
    deleted = db.delete_old_results(p2, db.cache_stamp(),
                                    archived_cutoff_epoch=None)
    assert deleted >= 1
    with db._ReadConn() as conn:
        stored = conn.execute(
            "SELECT first_ts_epoch FROM model_state WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
        left = conn.execute(
            "SELECT COUNT(*) FROM test_results WHERE model_key = ?", (KEY,)
        ).fetchone()[0]
    assert stored == p1 + 60, "a refused decode must keep the stored start"
    assert left == 0, "the purge itself still committed"


def test_a_retry_only_newest_cold_period_wins_the_loader(fresh_db, monkeypatch):
    """The raw query has no retry filter, so the cold arm must not either."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    p1, p2 = _old_periods(120, count=2)
    retry_ts = p2 + 5
    h.seed({KEY: [h.record(p1 + 5),
                  h.record(retry_ts, retry_attempt=1, retry_total=3)]})
    pre = db.load_all_last_benchmark_results()[KEY]
    assert pre["ts_epoch"] == retry_ts
    h.fold()
    post = db.load_all_last_benchmark_results()[KEY]
    assert post["ts_epoch"] == retry_ts
    assert post["retry_attempt"] == 1


def test_verify_tool_reports_a_database_without_the_cold_tier(fresh_db, monkeypatch):
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    h.seed({KEY: [h.record(_old_periods(120, count=1)[0] + 60)]})
    h.fold()
    with db._write_lock:
        db._write_conn.execute("DROP TABLE cold_chunks")
        db._write_conn.commit()
    result = _verify_tool("--audit")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "no cold tier" in result.stdout


def test_delete_removed_entries_evicts_decoded_chunks(fully_cold, monkeypatch):
    monkeypatch.setattr(st.c, "purge_removed_models", True)
    coldstore.cache().clear()
    # The paged bridge and the point readers stream and deliberately do not
    # fill the small-read cache. Warm it through the cache owner directly:
    # eviction on delete is what this test pins, not which reader filled it.
    with db._ReadConn() as conn:
        columns = cold_db.cold_columns(conn)
        chunk = coldstore.hydrate_chunk(conn, dict(conn.execute(
            "SELECT * FROM cold_chunks WHERE model_key = ? LIMIT 1",
            (KEY,)).fetchone()))
    assert coldstore.decode_cached(chunk, columns)
    assert coldstore.cache().usage()[0] > 0
    db.delete_removed_entries(set(), {"Cold"})
    assert coldstore.cache().usage() == (0, 0)


def test_query_range_reliability_counts_final_checks_only(fresh_db, monkeypatch):
    """R's scope is every final check: a retry attempt is not a check."""
    reload_config()
    h.configure(monkeypatch, window=30 * h.DAY)
    p = _old_periods(120, count=1)[0]
    finals = [h.record(p + 60 * (i + 1)) for i in range(3)]
    retries = [h.record(p + 30 + 60 * i, retry_attempt=1, retry_total=3)
               for i in range(4)]
    h.seed({KEY: [*finals, *retries]})
    for label in ("pre-fold", "post-fold"):
        counts = db.query_range_reliability(KEY, p)
        assert counts["count"] == 3, label
        assert counts["first_ts"] == p + 60, label
        assert counts["baseline"]["count"] + counts["recent"]["count"] == 3, label
        h.fold()


def test_the_temp_table_follows_the_connection_policy(fresh_db):
    """The bridge's temp table is on disk, not in RAM (MEDIUM-6)."""
    with db._ReadConn() as conn:
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 1


# ── Quarantine registry synchronisation (round 12, round 2) ─────────────────
# _quarantine_chunk() runs on the write executor and on the default executor,
# and reset_generation() runs on init/close; the view iterated the live dict.


class _EvictingMap(dict):
    """Simulates another thread evicting the chosen key before ``pop()``."""
    raced = False

    def pop(self, key, *default):
        if not self.raced:
            self.raced = True
            super().pop(key, None)  # the other thread's eviction
        return super().pop(key, *default)


def _chunk(period_start: float) -> dict:
    return {"kind": cold_db.COLD_KIND, "model_key": "Race::model",
            "test_type": "benchmark", "period_start": float(period_start)}


def test_a_registry_eviction_race_cannot_raise(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(cold_db, "_MAX_CORRUPT_ENTRIES", 1)
    registry = _EvictingMap()
    monkeypatch.setattr(cold_db, "_corrupt", registry)

    cold_db._quarantine_chunk(_chunk(0), RuntimeError("first"))
    cold_db._quarantine_chunk(_chunk(86_400), RuntimeError("second"))

    assert registry.raced, "the injected eviction must have run"
    assert len(registry) == 1


def test_a_quarantine_storm_stays_bounded_and_safe(fresh_db, monkeypatch):
    reload_config()
    monkeypatch.setattr(cold_db, "_MAX_CORRUPT_ENTRIES", 4)
    cold_db.reset_generation()
    errors: list[BaseException] = []

    def storm(tid: int) -> None:
        try:
            for index in range(400):
                cold_db._quarantine_chunk(
                    _chunk(tid * 10_000 + index), RuntimeError("boom"))
        except BaseException as exc:
            errors.append(exc)

    def churn() -> None:
        try:
            for _ in range(400):
                cold_db.cold_corrupt_chunks()
                cold_db.reset_generation()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=storm, args=(tid,)) for tid in range(4)]
    threads.append(threading.Thread(target=churn))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(cold_db.cold_corrupt_chunks()) <= 4


# ── Round 27: the windows are a fold frontier, not a storage guarantee ─────


def test_raising_the_windows_unions_the_folded_rows(fresh_db, monkeypatch):
    """A period folded under a smaller window stays readable after a raise.

    Folding under a 3-day raw window and then raising ``recent_history`` and
    ``uptime_window`` to 6 days puts the chunk-only rows inside the served
    window. The recent-history loaders and the uptime SQL fallback must union
    the chunk; a raw-only read silently reports no history and no uptime.
    """
    reload_config()
    h.configure(monkeypatch, window=3 * h.DAY)
    monkeypatch.setattr(st.c, "recent_history_seconds", 2 * h.DAY)
    monkeypatch.setattr(st.c, "uptime_window", h.DAY)
    key = "Cold::raised"
    start = float(int((time.time() - 5 * h.DAY) // 86_400) * 86_400)
    h.seed({key: [
        h.record(start + 60),
        h.record(start + 120, available=False, success=False),
    ]})
    assert h.fold()["chunks"] == 1
    assert h.raw_count(key) == 0

    monkeypatch.setattr(st.c, "raw_detail_window_seconds", 7 * h.DAY)
    monkeypatch.setattr(st.c, "recent_history_seconds", 6 * h.DAY)
    monkeypatch.setattr(st.c, "uptime_window", 6 * h.DAY)
    cutoff = time.time() - 6 * h.DAY

    rows = db.load_recent_history_for_model(key, cutoff=cutoff)
    assert [row["ts_epoch"] for row in rows] == [start + 60, start + 120]
    assert [row["ts_epoch"] for row in db.load_all_recent_history()[key]] == [
        start + 60, start + 120,
    ]
    with db._ReadConn() as conn:
        assert db.calc_uptime_pct(key, conn=conn) == 50.0
