"""Config: the cold tier is configured, never defaulted in code.

``raw_detail_window_seconds: null`` is the sole "cold storage disabled"
opt-out; every other key is required so a deployment states its storage policy.
The cross-document checks are the ones that keep "keep every field forever"
true: the fold must reach every row before retention deletes it, and the
raw-only readers (uptime, in-memory history) must stay inside the raw window.
"""
import copy
from pathlib import Path

import pytest
import yaml

from backend import state as st
from backend.config import _load_yaml, _validate_config, reload_config
from backend.state import c

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "app.yaml.example"
KEYS = (
    "raw_detail_window_seconds", "cold_chunk_period_seconds",
    "cold_fold_max_rows", "cold_fold_batch_chunks", "cold_codec",
    "cold_codec_level", "cold_cache_mb",
)


def _cfg() -> dict:
    return copy.deepcopy(_load_yaml("app.yaml"))


def _with(**overrides) -> dict:
    cfg = _cfg()
    cfg["metrics"].update(overrides)
    return cfg


def test_template_ships_every_key_with_a_value():
    metrics = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))["metrics"]
    for key in KEYS:
        assert key in metrics, f"app.yaml.example is missing metrics.{key}"
    assert metrics["raw_detail_window_seconds"] == 2_592_000
    assert metrics["cold_chunk_period_seconds"] == 86_400
    assert metrics["cold_codec"] in ("zlib", "lzma")
    assert metrics["cold_cache_mb"] >= 0


def test_template_validates_and_lands_on_c():
    cfg = _cfg()
    _validate_config(cfg)
    reload_config()
    assert st.c.raw_detail_window_seconds == cfg["metrics"]["raw_detail_window_seconds"]
    assert st.c.cold_chunk_period_seconds == cfg["metrics"]["cold_chunk_period_seconds"]
    assert st.c.cold_fold_batch_chunks == cfg["metrics"]["cold_fold_batch_chunks"]
    assert st.c.cold_codec == cfg["metrics"]["cold_codec"]
    assert st.c.cold_codec_level == cfg["metrics"]["cold_codec_level"]
    assert st.c.cold_cache_mb == cfg["metrics"]["cold_cache_mb"]


@pytest.mark.parametrize("key", KEYS)
def test_every_key_is_required(key):
    cfg = _cfg()
    cfg["metrics"].pop(key)
    with pytest.raises(ValueError, match=key):
        _validate_config(cfg)


def test_null_window_disables_folding():
    _validate_config(_with(raw_detail_window_seconds=None))


@pytest.mark.parametrize("value", [0, -1, 3599, "3600", 1.5, True])
def test_window_type_and_bounds(value):
    if value == "3600":
        with pytest.raises(ValueError, match="raw_detail_window_seconds"):
            _validate_config(_with(raw_detail_window_seconds=value))
        return
    with pytest.raises(ValueError, match="raw_detail_window_seconds"):
        _validate_config(_with(raw_detail_window_seconds=value))


def test_window_must_cover_the_uptime_window():
    cfg = _cfg()
    cfg["metrics"]["uptime_window"] = 90 * 86_400
    with pytest.raises(ValueError, match="uptime_window"):
        _validate_config(cfg)


def test_window_must_cover_recent_history():
    cfg = _cfg()
    cfg["metrics"]["recent_history"] = "60d"
    with pytest.raises(ValueError, match="recent_history"):
        _validate_config(cfg)


def test_window_must_not_exceed_retention():
    cfg = _cfg()
    cfg["metrics"]["retention_days"] = 10
    with pytest.raises(ValueError, match="retention_days"):
        _validate_config(cfg)


def test_period_must_not_exceed_the_window():
    with pytest.raises(ValueError, match="cold_chunk_period_seconds"):
        _validate_config(_with(cold_chunk_period_seconds=90 * 86_400))


@pytest.mark.parametrize("value", [0, -1, 3599, 1.5, "86400", False])
def test_period_bounds(value):
    with pytest.raises(ValueError, match="cold_chunk_period_seconds"):
        _validate_config(_with(cold_chunk_period_seconds=value))


def test_period_must_fit_the_row_bound():
    cfg = _cfg()
    cfg["metrics"]["cold_fold_max_rows"] = 100
    cfg["metrics"]["cold_chunk_period_seconds"] = 86_400  # 1440 health rows
    with pytest.raises(ValueError, match="cold_fold_max_rows"):
        _validate_config(cfg)


@pytest.mark.parametrize("value", [0, 99, -1, 1.5, "5000"])
def test_row_bound_minimum(value):
    with pytest.raises(ValueError, match="cold_fold_max_rows"):
        _validate_config(_with(cold_fold_max_rows=value))


@pytest.mark.parametrize("value", [0, -1, 1.5, "8"])
def test_batch_bound(value):
    with pytest.raises(ValueError, match="cold_fold_batch_chunks"):
        _validate_config(_with(cold_fold_batch_chunks=value))


def test_codec_vocabulary():
    with pytest.raises(ValueError, match="cold_codec"):
        _validate_config(_with(cold_codec="brotli"))
    _validate_config(_with(cold_codec="lzma", cold_codec_level=6))


@pytest.mark.parametrize("value", [-1, 10, 1.5, "9", True])
def test_level_bounds(value):
    with pytest.raises(ValueError, match="cold_codec_level"):
        _validate_config(_with(cold_codec_level=value))


def test_cache_budget_accepts_zero_and_rejects_negative():
    _validate_config(_with(cold_cache_mb=0))
    with pytest.raises(ValueError, match="cold_cache_mb"):
        _validate_config(_with(cold_cache_mb=-1))


def test_cache_budget_lands_on_c():
    reload_config()
    assert c.cold_cache_mb >= 0
