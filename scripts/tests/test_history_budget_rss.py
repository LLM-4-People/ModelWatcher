"""Round-29 S8-1: the history budget is an RSS budget, not a traced heap.

The shipped check priced one ``recent_history`` record at 383 traced bytes, so
the 128 MB budget admitted 486 models (291,114 records at the 2-day window)
whose fresh-child load cost **210.7 MiB RSS (1.65x)**; with the cold cache and
one admitted 250k chart the startup reached ~515 MiB against the 512 MiB
container. ``_HISTORY_RECORD_BYTES`` is now calibrated on measured fresh-child
RSS: 759 B/record for the default 1-in-25 benchmark mix (291k records) and
1,328 B/record for the heavier all-benchmark mix (115k records), rounded up to
1,536 B.

The cases below lock:

* the admission boundary is the owner function's product (just-below accepted,
  just-above rejected) for the shipped and extreme test mixes;
* the 486-model / 291k-record shape the old constant admitted is rejected;
* a small seeded shape's measured loader RSS stays under a fixed ceiling and
  under the owner estimate, in a fresh child, with a memory-availability skip
  so CI cannot OOM;
* the accepted maximum plus the import baseline, cold cache, and one 250k chart
  still fits the documented 512 MiB container.

Measured values are from round-29 scope 8 probes (``history_shape_probe.py`` /
``history_budget_probe2.py`` in the round-29 audit's private scratch child).
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend import config, config_validation
from backend import state as st

ROOT = Path(__file__).resolve().parents[2]
# The container admission facts have one owner: config_validation applies them
# at load, and these tests assert the resulting boundary.
CONTAINER_MIB = config_validation._HISTORY_CONTAINER_MIB
# Round-29 S8 fresh-child max-chart probe: VmHWM 152 -> 241 MiB for one admitted
# 250,000-row window (docs/QUALITY.md records the 2-slot ~384 MB bound).
MAX_CHART_MIB = config_validation._HISTORY_MAX_CHART_MIB
MEMORY_MODELS = 48
MEMORY_ROWS = 600
# 48 x 600 all-benchmark records measured +34.9 MiB; the fixed ceiling leaves
# ~1.4x for interpreter/allocator variation while still failing a 1.65x-class
# loader regression.
MEMORY_CEILING_MIB = 48
# All-benchmark records carrying the bounded 512 B ``error`` text and a 255 B
# ``request_id`` measured +157.0 MiB over 57,504 records (2,864 B/record). It is
# the heaviest legal retained shape measured; the owner constant is used here.


def _mem_available_kib() -> int:
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1])
    except OSError:
        return 0
    return 0


_MEM_AVAILABLE_KIB = _mem_available_kib()
memory_test = pytest.mark.skipif(
    os.environ.get("MW_SKIP_HISTORY_MEMORY") or _MEM_AVAILABLE_KIB < 1_048_576,
    reason=(
        "history RSS regression needs /proc and at least 1 GiB available; "
        f"MemAvailable={_MEM_AVAILABLE_KIB} KiB"
    ),
)


# ── documents and the owner-derived boundary ───────────────────────────────


def _app_doc() -> dict:
    return copy.deepcopy(config._load_yaml("app.yaml"))


def _models_doc(count: int) -> dict:
    return {
        "providers": [{
            "name": "P",
            "api_url": "https://p.invalid/v1",
            "models": [{"id": f"m{index}"} for index in range(count)],
        }],
    }


def _cap(metrics: dict, testing: dict) -> int:
    return st.history_cap(
        config_validation.parse_duration(metrics["recent_history"]),
        testing["health_check"]["interval"],
        testing["benchmark"]["interval"],
        testing["health_check"]["enabled"],
    )


def _accepted_models(budget_mb: int, cap: int, cache_mb: int) -> int:
    """Largest registry both the budget and the container bound admit."""
    by_budget = (budget_mb * config_validation._BYTES_PER_MB
                 // config_validation._history_budget_bytes(1, cap))
    by_container = config_validation._history_worst_model_limit(cap, cache_mb)
    return min(by_budget, by_container)


# (recent_history, health interval, benchmark interval, health enabled, budget)
_ADMISSION_CASES = [
    ("2d", 300, 7200, True, 128),      # shipped example
    ("2d", 300, 7200, True, 16),       # minimum budget
    ("2d", 60, 60, False, 128),        # all-benchmark, fastest interval
    ("1h", 300, 7200, True, 16),       # short window
    ("7d", 14400, 7200, True, 128),    # long window, slow health
]


@pytest.mark.parametrize(
    ("recent", "health_interval", "bench_interval", "health_enabled", "budget_mb"),
    _ADMISSION_CASES,
)
def test_the_admission_boundary_is_the_lower_of_budget_and_container(
        recent, health_interval, bench_interval, health_enabled, budget_mb):
    """One model below the effective limit loads; one above is rejected."""
    doc = _app_doc()
    doc["metrics"].update({
        "recent_history": recent,
        "recent_history_memory_budget_mb": budget_mb,
    })
    doc["testing"]["health_check"].update(
        {"interval": health_interval, "enabled": health_enabled})
    doc["testing"]["benchmark"]["interval"] = bench_interval
    metrics, testing = doc["metrics"], doc["testing"]
    cap = _cap(metrics, testing)
    cache_mb = doc["metrics"]["cold_cache_mb"]
    by_budget = (budget_mb * 2**20
                 // config_validation._history_budget_bytes(1, cap))
    by_container = config_validation._history_worst_model_limit(cap, cache_mb)
    fits = _accepted_models(budget_mb, cap, cache_mb)

    assert fits >= 1
    config_validation.validate_history_budget(doc, _models_doc(fits))
    # The boundary is exact: this model fits, one more does not. The binding
    # owner is either the operator budget or the container worst-shape bound.
    if by_budget <= by_container:
        assert config_validation._history_budget_bytes(fits, cap) <= budget_mb * 2**20
        assert config_validation._history_budget_bytes(fits + 1, cap) > budget_mb * 2**20
        with pytest.raises(
                ValueError, match=r"recent_history_memory_budget_mb") as excinfo:
            config_validation.validate_history_budget(doc, _models_doc(fits + 1))
    else:
        assert fits == by_container
        with pytest.raises(ValueError, match=r"container") as excinfo:
            config_validation.validate_history_budget(doc, _models_doc(fits + 1))
    message = str(excinfo.value)
    assert f"{fits + 1} models" in message
    assert f"{cap} records" in message
    if by_budget <= by_container:
        assert f"{config_validation._HISTORY_RECORD_BYTES} B/record" in message
    assert "MB" in message


def test_the_old_486_model_two_day_registry_is_rejected():
    """S8-1's accepted shape: 486 models x 720 cap, 291,114 records loaded.

    The old 383 B traced constant estimated 127.8 MiB and accepted it; the
    measured load was 210.7 MiB RSS. The RSS owner must reject it.
    """
    doc = _app_doc()
    assert doc["metrics"]["recent_history"] == "2d"
    doc["metrics"]["recent_history_memory_budget_mb"] = 128
    cap = _cap(doc["metrics"], doc["testing"])
    assert cap == 720
    fits = _accepted_models(128, cap, doc["metrics"]["cold_cache_mb"])
    assert fits < 486, f"the fix still admits {fits} models"

    with pytest.raises(ValueError, match=r"recent_history_memory_budget_mb") as excinfo:
        config_validation.validate_history_budget(doc, _models_doc(486))
    message = str(excinfo.value)
    # 486 models x 600 in-window records = 291,600 loaded (291,114 projected).
    assert "486 models" in message
    assert f"{cap} records" in message
    # The old 383 B traced constant's product fit the same budget; the RSS
    # owner's product does not.
    assert 486 * cap * 383 <= 128 * 2**20
    assert config_validation._history_budget_bytes(486, cap) > 128 * 2**20


def test_the_per_model_ceiling_uses_the_same_rss_owner():
    """The ceiling message must not carry a second, heap-calibrated factor."""
    doc = _app_doc()
    doc["metrics"]["recent_history_max_records"] = 100
    with pytest.raises(ValueError, match=r"recent_history_max_records") as excinfo:
        config_validation.validate_app_config(doc)
    message = str(excinfo.value)
    assert (f"{config_validation._history_budget_bytes(1, 100) / 2**20:.2f} MB/model"
            in message)
    assert "383" not in message


# ── the accepted maximum leaves the container's chart/cache margin ─────────


@memory_test
def test_the_accepted_maximum_leaves_the_documented_chart_margin(tmp_path):
    """History estimate + baseline + cache + one max chart <= 512 MiB."""
    doc = _app_doc()
    budget_mb = doc["metrics"]["recent_history_memory_budget_mb"]
    cap = _cap(doc["metrics"], doc["testing"])
    cache_mib = doc["metrics"]["cold_cache_mb"]
    fits = _accepted_models(budget_mb, cap, cache_mib)
    estimate_mib = config_validation._history_budget_bytes(fits, cap) / 2**20
    baseline_mib = _measure_import_baseline(tmp_path)

    total = baseline_mib + estimate_mib + cache_mib + MAX_CHART_MIB
    assert total <= CONTAINER_MIB, (
        f"accepted {fits} models: baseline {baseline_mib:.1f} + history "
        f"{estimate_mib:.1f} + cache {cache_mib} + chart {MAX_CHART_MIB} = "
        f"{total:.1f} MiB over the {CONTAINER_MIB} MiB container"
    )
    # The estimate charges cap records; the runtime holds the in-window count
    # (the finding measured 599/model at the 2-day window). Check the heaviest
    # measured legal record shape too, so an under-conservative constant cannot
    # pass by hiding behind the 1.2x cap buffer.
    worst_mib = (
        baseline_mib
        + fits * cap * config_validation._HISTORY_WORST_RECORD_BYTES / 2**20
        + cache_mib + MAX_CHART_MIB
    )
    assert worst_mib <= CONTAINER_MIB, (
        f"accepted {fits} models at {config_validation._HISTORY_WORST_RECORD_BYTES} B/record: "
        f"{worst_mib:.1f} MiB over the {CONTAINER_MIB} MiB container"
    )


def test_the_container_bound_reserves_the_configured_cold_cache():
    """A larger cache lowers the worst-shape limit and admission applies it."""
    doc = _app_doc()
    metrics, testing = doc["metrics"], doc["testing"]
    cap = _cap(metrics, testing)
    base_limit = config_validation._history_worst_model_limit(
        cap, metrics["cold_cache_mb"])
    bigger_cache = metrics["cold_cache_mb"] + 100
    assert config_validation._history_worst_model_limit(cap, bigger_cache) < base_limit

    doc["metrics"]["cold_cache_mb"] = bigger_cache
    with pytest.raises(ValueError, match=r"lower cold_cache_mb"):
        config_validation.validate_history_budget(doc, _models_doc(base_limit))


def test_the_container_bound_matches_the_compose_memory_limit():
    """The validator's bound is the deployed compose limit, not a drifting copy."""
    import yaml

    expected = f"{config_validation._HISTORY_CONTAINER_MIB}M"
    for name in ("compose.modelwatcher.yaml", "compose.modelwatcher.build.yaml"):
        document = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
        memory = (document["services"]["modelwatcher"]["deploy"]["resources"]
                  ["limits"]["memory"])
        assert memory == expected, (
            f"{name} limits memory to {memory}, but the history validator "
            f"reserves {expected}"
        )


def _measure_import_baseline(tmp_path: Path) -> float:
    result = _run_child("baseline", tmp_path / "baseline.db")
    return result["before_mib"]


# ── fresh-child measured RSS regression ────────────────────────────────────


@memory_test
def test_a_small_benchmark_shape_loads_within_the_rss_estimate(tmp_path):
    """48 x 600 all-benchmark records: measured RSS stays under the owner."""
    path = tmp_path / "history-rss.db"
    _seed(path, MEMORY_MODELS, MEMORY_ROWS, all_benchmark=True)
    result = _run_child("load", path)
    cap = st.history_cap(
        config_validation.parse_duration("2d"), 300, 7200, True)
    estimate_mib = (
        config_validation._history_budget_bytes(MEMORY_MODELS, cap) / 2**20)
    loaded = result["loaded"]
    delta = result["after_mib"] - result["before_mib"]

    assert loaded >= int(MEMORY_MODELS * (MEMORY_ROWS - 1) * 0.99)
    assert delta <= MEMORY_CEILING_MIB, (
        f"{loaded} records retained {delta:.1f} MiB "
        f"(fixed ceiling {MEMORY_CEILING_MIB} MiB)"
    )
    assert delta <= estimate_mib, (
        f"measured {delta:.1f} MiB exceeds the owner estimate {estimate_mib:.1f} MiB"
    )
    measured_per_record = delta * 2**20 / loaded
    assert measured_per_record <= config_validation._HISTORY_RECORD_BYTES, (
        f"{measured_per_record:.0f} B/record exceeds the owner constant "
        f"{config_validation._HISTORY_RECORD_BYTES}"
    )


# ── fresh-child harness ─────────────────────────────────────────────────────


def _rss_mib() -> float:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    raise RuntimeError("VmRSS is unavailable")


def _peak_mib() -> float:
    with open("/proc/self/status", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) / 1024
    raise RuntimeError("VmHWM is unavailable")


def _run_child(mode: str, path: Path) -> dict:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{existing}" if existing else str(ROOT)
    result = subprocess.run(
        [sys.executable, str(Path(__file__)), mode, str(path)],
        capture_output=True, text=True, env=env, timeout=300,
    )
    assert result.returncode == 0, (
        f"history child {mode} failed:\n{result.stdout}\n{result.stderr}")
    for line in result.stdout.splitlines():
        if line.startswith("HISTORY_RSS "):
            return json.loads(line.split(" ", 1)[1])
    raise AssertionError(f"history child {mode} printed no measurement:\n{result.stdout}")


def _record(index: int, model: int, rows: int, now: float,
            all_benchmark: bool) -> dict:
    step = int(2 * 86_400 / rows)
    ts = now - (rows - index) * step
    health = not all_benchmark and index % 25 != 0
    record = {
        "ts_epoch": float(ts),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
        "test_type": "health" if health else "benchmark",
        "available": True, "success": True, "degraded": False,
        "request_id": f"req-{model:04d}-{index:04d}-0123456789abcdef",
        "ttft_ms": 99.9,
    }
    if not health:
        record.update({
            "provider": "P", "tps": 56.7,
            "raw_p99_itl_ms": 89.1, "raw_median_itl_ms": 12.3,
            "raw_max_itl_ms": 210.5, "chunk_token_ratio": 1.25,
            "chunk_token_cv": 0.12, "burst_arrival_pct": 3.0,
            "stall_count": 0, "consistency_score": 81.2,
            "speed_score": 77.3, "effective_itl_tail_ratio": 1.02,
        })
    return record


def _seed(path: Path, models: int, rows: int, *, all_benchmark: bool) -> None:
    from backend import db

    config.reload_config()
    db.close()
    db.init(path)
    now = time.time()
    try:
        with db._write_lock, db._write_transaction():
            for model in range(models):
                key = f"Prov{model // 20:03d}::model-{model:04d}"
                for index in range(rows):
                    db.insert_result(
                        key, _record(index, model, rows, now, all_benchmark))
        db.commit()
    finally:
        db.close()


def _child_main(argv: list[str]) -> int:
    from backend import db

    mode, path = argv[1], Path(argv[2])
    config.reload_config()
    db.init(path)
    try:
        before = _rss_mib()
        loaded = 0
        if mode == "load":
            loaded = sum(len(value) for value in db.load_all_recent_history().values())
        elif mode != "baseline":
            raise SystemExit(f"unknown mode {mode!r}")
        measurement = {
            "before_mib": before,
            "after_mib": _rss_mib(),
            "peak_mib": _peak_mib(),
            "loaded": loaded,
        }
        print(f"HISTORY_RSS {json.dumps(measurement)}", flush=True)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_child_main(sys.argv))
