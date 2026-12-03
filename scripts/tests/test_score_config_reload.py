"""A score-config reload refreshes every memoized/persisted score answer.

``color_thresholds`` and the score weights decide R, the score memos and the
persisted ``reliability_score``/trends. The reload path used to refresh them
only when ``metrics.recent_history`` changed, so editing a threshold (or a
weight) left every entry serving the old number until the next recorded
result - up to one benchmark interval, or forever on an idle model.

These tests use a real ``reload_config()`` plus the async ``apply_db_changes``
post-apply path against a temporary app.yaml, not a direct helper call: the
wiring (both branches, in-memory refresh, the flushed durable write, one cache
invalidation) is the thing under test.
"""
from __future__ import annotations

import asyncio
import copy
import os
import pathlib
import shutil
import time

import orjson
import pytest
import yaml

from backend import config, stats
from backend import state as st
from backend.metrics import make_cache_entry

UPTIME_LINE = "    thresholds: [99, 95, 85, 50, 0]"
NEW_UPTIME_LINE = "    thresholds: [100, 97, 92, 70, 0]"
WEIGHTS_LINE = (
    "    weights: { stall_count: 0.35, effective_itl_tail_ratio: 0.30, "
    "chunk_token_ratio: 0.20, burst_arrival_pct: 0.15 }"
)


@pytest.fixture
def app_yaml(monkeypatch, tmp_path):
    """A writable app.yaml copy; teardown reloads the suite's template."""
    original = os.environ["MW_APP_YAML"]
    target = tmp_path / "app.yaml"
    shutil.copy(original, target)
    monkeypatch.setenv("MW_APP_YAML", str(target))
    try:
        yield target
    finally:
        os.environ["MW_APP_YAML"] = original
        config.reload_config()


def _rewrite(path: pathlib.Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _history(count=40, spacing=300.0):
    """Oldest-first benchmark finals with a non-perfect R."""
    now = time.time()
    records = []
    for i in range(count):
        ts = now - (count - i) * spacing
        records.append({
            "ts_epoch": ts,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "test_type": "benchmark",
            "available": i % 5 != 0,      # 32 of 40
            "success": i % 5 != 0,
            "degraded": i % 8 == 0,       # 5 of 40
            "tps": 40.0 + i,
            "ttft_ms": 100.0,
            "stall_count": 1,
            "raw_p99_itl_ms": 50.0,
            "consistency_score": 80.0,
            "speed_score": 90.0,
        })
    return records


def _seed(fresh_db):
    """A registered model with a primed memo and deliberately stale persisted R."""
    config.reload_config()
    key = st.model_registry[0]["id"]
    history = _history()
    entry = make_cache_entry(
        recent_history=history,
        first_ts_epoch=history[0]["ts_epoch"],
        reliability_score=1.0,
        trends={"reliability_score": {"direction": "stable", "change": 0.0}},
    )
    st.model_cache.clear()
    st.model_cache[key] = entry

    fresh_db.insert_result(key, {**history[-1], "timestamp": "x"})
    fresh_db.upsert_model_state(key, {
        "status": "online",
        "degraded_source": None,
        "uptime_pct": 80.0,
        "total_tests": 40,
        "total_success": 32,
        "first_ts_epoch": history[0]["ts_epoch"],
        "reliability_score": 1.0,
        "trends_json": '{"reliability_score": {"direction": "stable", "change": 0.0}}',
        "write_seq": 1,
    })
    fresh_db.commit()

    # Prime both memos so the reload has something real to invalidate. The
    # live score is the old-config answer; the persisted row is deliberately a
    # different (stale) number so the persistence half is observable.
    stats.cached_range_scores(entry)
    stats.cached_card_buckets(entry)
    entry["reliability_score"] = stats.entry_reliability(entry)
    assert entry["_cached_scores"] is not None
    assert entry["_card_buckets"] is not None
    return key, entry


def _reload_and_persist():
    """Reload, then run the async post-apply path that owns the durable write."""
    result = config.reload_config()
    assert asyncio.run(config.apply_db_changes(result)) is True
    return result


def _persisted(fresh_db, key):
    with fresh_db._ReadConn() as conn:
        row = conn.execute(
            "SELECT reliability_score, trends_json FROM model_state WHERE model_key = ?",
            (key,),
        ).fetchone()
    return row["reliability_score"], row["trends_json"]


def _expected_r(entry):
    history = stats.final_checks(entry["recent_history"])
    return stats.compute_range_reliability(history, color_thresholds=st.c.color_thresholds)


def _assert_refreshed(entry, key, fresh_db, old_version, old_r):
    assert entry["_scores_version"] == old_version + 1
    assert entry["_cached_scores"] is None
    assert entry["_cached_scores_version"] is None
    assert entry["_card_buckets"] is None
    assert entry["_card_buckets_version"] is None
    expected = _expected_r(entry)
    assert expected is not None
    assert entry["reliability_score"] == expected
    assert entry["reliability_score"] != old_r
    stored_r, stored_trends = _persisted(fresh_db, key)
    assert stored_r == expected
    assert orjson.loads(stored_trends) == entry["trends"]
    assert st.metrics_cache["dirty"] is True


def test_threshold_change_refreshes_memos_scores_and_persistence(fresh_db, app_yaml):
    key, entry = _seed(fresh_db)
    old_version = entry["_scores_version"]
    old_r = entry["reliability_score"]
    old_memo = entry["_cached_scores"]
    st.metrics_cache["dirty"] = False

    _rewrite(app_yaml, UPTIME_LINE, NEW_UPTIME_LINE)
    _reload_and_persist()

    _assert_refreshed(entry, key, fresh_db, old_version, old_r)
    assert entry["_cached_scores"] is not old_memo
    # The new config's tier boundary is the reason the number moved.
    assert st.c.color_thresholds["uptime"]["thresholds"] == [100, 97, 92, 70, 0]


def test_reliability_weight_change_refreshes_the_same_faces(fresh_db, app_yaml):
    key, entry = _seed(fresh_db)
    old_version = entry["_scores_version"]
    old_r = entry["reliability_score"]
    st.metrics_cache["dirty"] = False

    _rewrite(
        app_yaml,
        "    availability_weight: 0.75",
        "    availability_weight: 0.50",
    )
    _rewrite(
        app_yaml,
        "    quality_weight: 0.25",
        "    quality_weight: 0.50",
    )
    _reload_and_persist()

    _assert_refreshed(entry, key, fresh_db, old_version, old_r)
    assert st.c.scores_reliability_avail_weight == 0.50
    assert st.c.scores_reliability_quality_weight == 0.50


def test_consistency_weight_change_still_refreshes_every_derived_answer(fresh_db, app_yaml):
    """A C/S weight does not move stored history, but the refresh still runs."""
    key, entry = _seed(fresh_db)
    old_version = entry["_scores_version"]
    old_r = entry["reliability_score"]
    st.metrics_cache["dirty"] = False

    _rewrite(
        app_yaml,
        WEIGHTS_LINE,
        "    weights: { stall_count: 0.10, effective_itl_tail_ratio: 0.20, "
        "chunk_token_ratio: 0.30, burst_arrival_pct: 0.40 }",
    )
    _reload_and_persist()

    assert entry["_scores_version"] == old_version + 1
    assert entry["_cached_scores"] is None
    assert entry["_card_buckets"] is None
    assert entry["reliability_score"] == old_r == _expected_r(entry)
    assert entry["trends"] == stats.entry_trends(entry)
    stored_r, stored_trends = _persisted(fresh_db, key)
    assert stored_r == entry["reliability_score"]
    assert orjson.loads(stored_trends) == entry["trends"]


def test_unchanged_config_does_not_touch_the_memos(fresh_db, app_yaml, monkeypatch):
    _key, entry = _seed(fresh_db)
    old_version = entry["_scores_version"]
    memo = entry["_cached_scores"]
    calls = []
    real = stats.refresh_entry_analysis

    def _counting(target):
        calls.append(target)
        return real(target)

    monkeypatch.setattr(stats, "refresh_entry_analysis", _counting)
    config.reload_config()

    assert calls == []
    assert entry["_scores_version"] == old_version
    assert entry["_cached_scores"] is memo
    assert entry["_cached_scores_version"] == old_version


def test_recent_history_change_trims_and_refreshes(fresh_db, app_yaml):
    key, entry = _seed(fresh_db)
    assert len(entry["recent_history"]) == 40
    old_version = entry["_scores_version"]

    text = app_yaml.read_text(encoding="utf-8")
    assert "recent_history: 2d" in text
    app_yaml.write_text(text.replace("recent_history: 2d", "recent_history: 1h", 1),
                        encoding="utf-8")
    _reload_and_persist()

    trimmed = entry["recent_history"]
    cutoff = time.time() - 3600
    # Cap for 1h at the template's 300 s/7200 s cadence is 15 entries.
    assert len(trimmed) <= 15, len(trimmed)
    assert all((r.get("ts_epoch") or 0) >= cutoff - 1 for r in trimmed)
    assert entry["_scores_version"] == old_version + 1
    assert entry["_cached_scores"] is None
    expected = _expected_r(entry)
    assert entry["reliability_score"] == expected
    stored_r, _ = _persisted(fresh_db, key)
    assert stored_r == expected


def test_failed_reload_leaves_every_memo_untouched(fresh_db, app_yaml):
    _key, entry = _seed(fresh_db)
    old_version = entry["_scores_version"]
    old_scores = copy.deepcopy(entry["_cached_scores"])
    old_trends = copy.deepcopy(entry["trends"])
    old_r = entry["reliability_score"]

    doc = yaml.safe_load(app_yaml.read_text(encoding="utf-8"))
    doc.pop("metrics", None)
    app_yaml.write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        config.reload_config()

    assert entry["_scores_version"] == old_version
    assert entry["_cached_scores"] == old_scores
    assert entry["trends"] == old_trends
    assert entry["reliability_score"] == old_r
    assert entry["recent_history"] and len(entry["recent_history"]) == 40
