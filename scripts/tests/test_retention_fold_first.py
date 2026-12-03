"""Fold-first retention: the fold is the only owner of raw-row deletion.

Retention is row-based; the fold is period-based. At
``retention_days == raw_detail_window_seconds`` a row purge deterministically
deleted rows whose period had not folded yet (and every period behind a
persistent refusal). With folding enabled, raw rows leave only inside the
verified chunk transaction; the age bounds still prune cold chunks. The tests
here pin that boundary and the folding-disabled opt-out's historical delete.
"""
import time

import _cold_helpers as h
from test_history_retention import DAY, _ages, _record

from backend import cold_db, coldstore, db
from backend.config import reload_config


def test_fold_enabled_retention_never_deletes_an_unfolded_raw_row(
        fresh_db, monkeypatch):
    """retention == raw window: a due-but-unfolded period stays raw."""
    reload_config()
    h.configure(monkeypatch, window=30 * DAY)
    now = time.time()
    key = "Retention::fold-first"
    start = float(int((now - 60 * DAY) // 86_400) * 86_400)
    h.seed({key: [h.record(start + 60), h.record(start + 120)]})

    # This cutoff would delete the first row if raw age deletion still ran,
    # and the period is complete, so only the fold may move it.
    deleted = db.delete_old_results(
        start + 90, db.cache_stamp(), archived_cutoff_epoch=None)

    assert deleted == 0
    assert h.raw_count(key) == 2, "retention deleted a row the fold never encoded"
    assert h.chunk_count() == 0

    # The fold still moves it, and then the same bound prunes the chunk.
    assert h.fold()["chunks"] == 1
    assert h.raw_count(key) == 0
    assert db.delete_old_results(
        start + 86_400, db.cache_stamp(), archived_cutoff_epoch=None) == 2
    assert h.chunk_count() == 0


def test_fold_enabled_retention_skips_raw_rows_for_an_archived_model(
        fresh_db, monkeypatch):
    """Archived retention shorter than the window cannot delete raw history."""
    reload_config()
    h.configure(monkeypatch, window=30 * DAY)
    now = time.time()
    key = "Retention::fold-first-archived"
    start = float(int((now - 60 * DAY) // 86_400) * 86_400)
    h.seed({key: [h.record(start + 60), h.record(start + 120)]})
    db.upsert_model_state(key, {"status": "online", "first_ts_epoch": start + 60})
    db.set_archived({key}, True, "manual")
    db.commit()

    deleted = db.delete_old_results(
        None, db.cache_stamp(), archived_cutoff_epoch=now - 40 * DAY)

    assert deleted == 0
    assert h.raw_count(key) == 2, "archived retention ate unfoldable raw rows"
    assert h.chunk_count() == 0


def test_a_persistent_fold_refusal_keeps_its_raw_rows_through_retention(
        fresh_db, monkeypatch):
    """A refused period must survive until it is repaired and folded."""
    reload_config()
    h.configure(monkeypatch, window=30 * DAY)
    now = time.time()
    key = "Retention::fold-first-refused"
    start = float(int((now - 60 * DAY) // 86_400) * 86_400)
    h.seed({key: [h.record(start + 60), h.record(start + 120)]})
    real_encode = coldstore.encode_verified
    refuse = {"on": True}

    def flaky(rows, model_key, test_type, **kwargs):
        if refuse["on"]:
            raise coldstore.ColdEncodingError("forced refusal")
        return real_encode(rows, model_key, test_type, **kwargs)

    monkeypatch.setattr(coldstore, "encode_verified", flaky)

    assert h.fold()["chunks"] == 0
    assert h.raw_count(key) == 2
    assert cold_db.cold_fold_refusals()

    cutoff = start + 90
    assert db.delete_old_results(
        cutoff, db.cache_stamp(), archived_cutoff_epoch=None) == 0
    assert h.raw_count(key) == 2, "retention deleted a refused fold group"

    # Repair the refusal and retry past its backoff: the chunk is written,
    # and only then does the retention bound remove it.
    refuse["on"] = False
    retry_at = cold_db.cold_fold_refusals()[0]["next_retry_epoch"] + 1
    assert h.fold(now=retry_at)["chunks"] == 1
    assert h.raw_count(key) == 0
    assert db.delete_old_results(
        start + 86_400, db.cache_stamp(), archived_cutoff_epoch=None) == 2
    assert h.chunk_count() == 0


def test_folding_disabled_keeps_the_raw_age_delete(fresh_db, monkeypatch):
    """The documented non-lossless opt-out still purges raw rows by age."""
    reload_config()
    h.configure(monkeypatch, window=None)
    now = time.time()
    key = "Retention::no-fold"
    h.seed({key: [_record(now - 90 * DAY), _record(now - 10 * DAY)]})

    deleted = db.delete_old_results(
        now - 30 * DAY, db.cache_stamp(), archived_cutoff_epoch=None)

    assert deleted == 1
    assert _ages(key) == [10.0]
