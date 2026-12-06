"""Round-29 S8-1 / round-30 S8-1..S8-2: the history budget is an RSS budget.

The shipped check priced one ``recent_history`` record at 383 traced bytes, so
the 128 MB budget admitted 486 models (291,114 records at the 2-day window)
whose fresh-child load cost **210.7 MiB RSS (1.65x)**. ``_HISTORY_RECORD_BYTES``
is calibrated on measured fresh-child RSS: 759 B/record for the default 1-in-25
benchmark mix (291k records) and 1,328 B/record for the heavier all-benchmark
mix (115k records), rounded up to 1,536 B.

Round 30 adds the byte contract. The stored ``error``/``request_id`` budgets
are UTF-8 **bytes** (512/256), not characters: a 512-character budget stored
2,048 bytes of four-byte text, which the container bound had priced at 512 B
and which reached 544.7 MiB at the then-accepted 93 x 720 shape. The worst legal
shape is now measured at 2,922.6 B/record (93 models x 720 rows, 66,867
records) and the owner rounds it to 2,928.

The cases below lock:

* the admission boundary is the owner function's product (just-below accepted,
  just-above rejected) for the shipped and extreme test mixes, with the
  container MiB injected so the host cgroup cannot decide the result; every
  case builds a *loadable* document (stagger disabled and the record ceiling
  raised to the computed cap) and runs the full ``validate_documents`` sequence;
* the container bound follows the real cgroup limit (512 MiB admits 55 and
  rejects 56; at 1024 MiB the container bound is 310, where the shipped 128 MB
  budget binds at 121) and the 512 MiB compose default is only the fallback
  when no finite limit is visible;
* the shipped document's stagger owner admits 48 models at the 7200 s interval,
  `stagger: false` makes the 55/56 history boundary effective, and the
  stagger-enabled intervals recover at most three models: 56 at 8,400 s
  (cap 715, the stagger floor), 57 at 16,200 s (cap 703), and 58 at the 691
  health-only floor; 59 is impossible at 512 MiB;
* the 486-model / 291k-record shape the old constant admitted is rejected;
* the worst legal retained text shape is byte-bounded end to end, its measured
  per-record cost is <= the owner, and the 93 x 720 load stays under the
  container in a fresh child;
* one 250,000-row chart's measured VmHWM delta is <= the chart owner, and the
  accepted maximum plus the measured terms fits the 512 MiB container;
* the legal hot-add adoption transient is priced by the admission owner and
  measured: fold + chart + one 20,000-row state-less adoption with the
  contract's primed 64 MiB cache stays under 512 MiB for the admitted count,
  with state-present and fold+chart controls.

Measured values are fresh-child probes: separate seed and load children, the
production ``db._normalized_record`` write path, and ``/proc/self/status``
VmRSS/VmHWM. The round-30 numbers are recorded in the S8 writer report.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend import config, config_validation, db, hostlimits
from backend import state as st
from backend.metrics import make_cache_entry
from backend.security import MAX_REQUEST_ID_LEN, MAX_SINGLE_LINE_LEN

ROOT = Path(__file__).resolve().parents[2]
CHILD = Path(__file__).with_name("_history_rss_child.py")
# The container admission facts have one owner: config_validation applies them
# at load, and these tests assert the resulting boundary at the shipped compose
# default. The real bound is the process's cgroup limit; every admission case
# injects the value so the host cannot decide it.
CONTAINER_MIB = hostlimits.CONTAINER_MEMORY_FALLBACK_MIB
MEMORY_MODELS = 48
MEMORY_ROWS = 600
# 48 x 600 all-benchmark records measured +34.9 MiB; the fixed ceiling leaves
# ~1.4x for interpreter/allocator variation while still failing a 1.65x-class
# loader regression.
MEMORY_CEILING_MIB = 48
# S8-1 worst-shape measurement fixture: the 93 x 720 shape carrying the exact
# bounded text (512-byte error, 256-byte request_id) through the production
# writer, loaded in a fresh child. The count is the round-30 calibration shape,
# not the current admission bound (55 models); the per-record owner is what
# this fixture calibrates.
WORST_MODELS = 93
WORST_ROWS = 720
# S8-2 chart fixture: the live fold shape - 250,000 health rows at the shipped
# 300 s cadence, one daily chunk per 288 rows.
CHART_MODEL = "P::bigchart"
CHART_ROWS = 250_000
CHART_STEP = 300
CHART_DAY = 86_400.0

DAY = 86_400.0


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


def _accepted_models(budget_mb: int, cap: int, cache_mb: int,
                     container_mib: int) -> int:
    """Largest registry both the budget and the container bound admit."""
    by_budget = (budget_mb * config_validation._BYTES_PER_MB
                 // config_validation._history_budget_bytes(1, cap))
    by_container = config_validation._history_worst_model_limit(
        cap, cache_mb, container_mib)
    return min(by_budget, by_container)


def _loadable_case(recent: str, health_interval: int, bench_interval: int,
                   health_enabled: bool, budget_mb: int,
                   container_mib: int) -> tuple[dict, int, int]:
    """Build the same arithmetic case as a document the loader can accept.

    The history owner is only one of the full document's owners: a computed cap
    above ``recent_history_max_records`` is refused before the history check,
    and a registry above the stagger limit is refused by the benchmark cadence.
    This raises the record ceiling to the computed cap and disables stagger, so
    ``validate_documents`` exercises the budget and container owners at the
    boundary instead of stopping at a third owner. The stagger-true path is
    covered by ``test_the_shipped_document_...`` below.
    """
    doc = _app_doc()
    doc["metrics"].update({
        "recent_history": recent,
        "recent_history_memory_budget_mb": budget_mb,
    })
    doc["testing"]["health_check"].update(
        {"interval": health_interval, "enabled": health_enabled})
    doc["testing"]["benchmark"]["interval"] = bench_interval
    doc["testing"]["benchmark"]["stagger"] = False
    doc["metrics"]["recent_history_max_records"] = max(
        2500, _cap(doc["metrics"], doc["testing"]))
    metrics, testing = doc["metrics"], doc["testing"]
    cap = _cap(metrics, testing)
    fits = _accepted_models(
        budget_mb, cap, metrics["cold_cache_mb"], container_mib)
    return doc, cap, fits


# (recent_history, health interval, benchmark interval, health enabled, budget,
#  container MiB). Every case injects the container so the host cgroup cannot
# change the boundary; the shipped compose default is 512 MiB.
_ADMISSION_CASES = [
    ("2d", 300, 7200, True, 128, CONTAINER_MIB),   # shipped example
    ("2d", 300, 7200, True, 16, CONTAINER_MIB),    # minimum budget
    ("2d", 60, 60, False, 128, CONTAINER_MIB),     # all-benchmark, fastest interval
    ("1h", 300, 7200, True, 16, CONTAINER_MIB),    # short window
    ("7d", 14400, 7200, True, 128, CONTAINER_MIB), # long window, slow health
    ("2d", 300, 7200, True, 128, 720),             # mid-size container
    ("2d", 300, 7200, True, 128, 1024),            # roomier container
]


@pytest.mark.parametrize(
    ("recent", "health_interval", "bench_interval", "health_enabled", "budget_mb",
     "container_mib"),
    _ADMISSION_CASES,
)
def test_the_admission_boundary_is_the_lower_of_budget_and_container(
        recent, health_interval, bench_interval, health_enabled, budget_mb,
        container_mib):
    """One model below the effective limit loads; one above is rejected.

    Every accepted case runs the full ``validate_documents`` sequence
    (log level, app config, models, audits, stagger, history budget), so a case
    that the loader would refuse for a different owner cannot masquerade as a
    history-boundary proof.
    """
    doc, cap, fits = _loadable_case(
        recent, health_interval, bench_interval, health_enabled, budget_mb,
        container_mib)
    metrics = doc["metrics"]
    by_budget = (budget_mb * 2**20
                 // config_validation._history_budget_bytes(1, cap))
    by_container = config_validation._history_worst_model_limit(
        cap, metrics["cold_cache_mb"], container_mib)

    assert fits >= 1
    config_validation.validate_documents(
        doc, _models_doc(fits), {}, container_mib=container_mib)
    # The boundary is exact: this model fits, one more does not. The binding
    # owner is either the operator budget or the container worst-shape bound.
    if by_budget <= by_container:
        assert config_validation._history_budget_bytes(fits, cap) <= budget_mb * 2**20
        assert config_validation._history_budget_bytes(fits + 1, cap) > budget_mb * 2**20
        with pytest.raises(
                ValueError, match=r"recent_history_memory_budget_mb") as excinfo:
            config_validation.validate_documents(
                doc, _models_doc(fits + 1), {}, container_mib=container_mib)
    else:
        assert fits == by_container
        with pytest.raises(ValueError, match=r"container") as excinfo:
            config_validation.validate_documents(
                doc, _models_doc(fits + 1), {}, container_mib=container_mib)
    message = str(excinfo.value)
    assert f"{fits + 1} models" in message
    assert f"{cap} records" in message
    if by_budget <= by_container:
        assert f"{config_validation._HISTORY_RECORD_BYTES} B/record" in message
    else:
        assert f"{container_mib} MB container" in message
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
    fits = _accepted_models(128, cap, doc["metrics"]["cold_cache_mb"], CONTAINER_MIB)
    assert fits < 486, f"the fix still admits {fits} models"

    with pytest.raises(ValueError, match=r"recent_history_memory_budget_mb") as excinfo:
        config_validation.validate_history_budget(
            doc, _models_doc(486), container_mib=CONTAINER_MIB)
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


def test_the_container_bound_reserves_the_configured_cold_cache():
    """A larger cache lowers the worst-shape limit and admission applies it."""
    doc = _app_doc()
    metrics, testing = doc["metrics"], doc["testing"]
    cap = _cap(metrics, testing)
    base_limit = config_validation._history_worst_model_limit(
        cap, metrics["cold_cache_mb"], CONTAINER_MIB)
    bigger_cache = metrics["cold_cache_mb"] + 100
    assert config_validation._history_worst_model_limit(
        cap, bigger_cache, CONTAINER_MIB) < base_limit

    doc["metrics"]["cold_cache_mb"] = bigger_cache
    with pytest.raises(ValueError, match=r"lower cold_cache_mb"):
        config_validation.validate_history_budget(
            doc, _models_doc(base_limit), container_mib=CONTAINER_MIB)


def test_the_container_bound_matches_the_compose_memory_limit():
    """The cgroup fallback is the deployed compose limit, not a drifting copy."""
    import yaml
    from _workflow_contracts import compose_paths

    fallback = hostlimits.CONTAINER_MEMORY_FALLBACK_MIB
    compose_files = compose_paths(ROOT)
    assert len(compose_files) >= 2, compose_files
    for path in compose_files:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        memory = (document["services"]["modelwatcher"]["deploy"]["resources"]
                  ["limits"]["memory"])
        assert memory == f"{fallback}M", (
            f"{path.name} limits memory to {memory}, but the history validator "
            f"falls back to {fallback} MiB"
        )


def test_the_cgroup_probe_is_the_history_bound_on_this_host(monkeypatch):
    """The no-argument bound reads the process probe, not a fallback constant."""
    monkeypatch.setattr(hostlimits, "container_memory_mib", lambda: 768)
    cap = 720
    assert (config_validation._history_worst_model_limit(cap, 64)
            == config_validation._history_worst_model_limit(cap, 64, 768))


def test_the_container_bound_is_the_real_cgroup_limit():
    """512 MiB admits 55/rejects 56; at 1024 MiB the container bound is 310.

    The container owner and the operator budget are separate: at 1024 MiB the
    container would admit 310 models, but the shipped 128 MB budget rejects 122
    first. The test pins both facts so neither bound is mistaken for the other.
    """
    doc = _app_doc()
    doc["testing"]["benchmark"]["stagger"] = False
    metrics, testing = doc["metrics"], doc["testing"]
    cap = _cap(metrics, testing)
    cache_mb = metrics["cold_cache_mb"]
    assert cap == 720
    assert config_validation._HISTORY_MAX_ADOPT_MIB == 71
    assert config_validation._history_reserved_mib(cache_mb) == 400

    assert config_validation._history_worst_model_limit(cap, cache_mb, 512) == 55
    config_validation.validate_history_budget(
        doc, _models_doc(55), container_mib=512)
    with pytest.raises(ValueError, match=r"512 MB container") as excinfo:
        config_validation.validate_history_budget(
            doc, _models_doc(56), container_mib=512)
    message = str(excinfo.value)
    assert "container-derived limit is 55 models" in message
    assert f"{config_validation._HISTORY_WORST_RECORD_BYTES} B/record" in message

    assert config_validation._history_worst_model_limit(cap, cache_mb, 1024) == 310
    # The budget binds first at 1024 MiB: 121 is the budget limit and 122 is
    # its refusal, even though the container alone would hold 310.
    config_validation.validate_history_budget(
        doc, _models_doc(121), container_mib=1024)
    with pytest.raises(ValueError, match=r"recent_history_memory_budget_mb"):
        config_validation.validate_history_budget(
            doc, _models_doc(122), container_mib=1024)
    # Lift the budget and the container owner is exercised at its own limit.
    roomy = copy.deepcopy(doc)
    roomy["metrics"]["recent_history_memory_budget_mb"] = 400
    config_validation.validate_history_budget(
        roomy, _models_doc(310), container_mib=1024)
    with pytest.raises(ValueError, match=r"1024 MB container"):
        config_validation.validate_history_budget(
            roomy, _models_doc(311), container_mib=1024)


def test_the_admission_matrix_pins_the_documented_capacity():
    """The shipped 512/720/64 mapping is 55; 720 MiB is 159, 1024 MiB is 310.

    Every number is the admission owner's product at the same 720-record cap
    and 64 MiB cache; the full loader proves the effective boundary. The
    per-container mapping is the documented operator table, not a second
    formula: a changed reserve or record constant fails the pinned values.
    """
    doc = _app_doc()
    doc["testing"]["benchmark"]["stagger"] = False
    metrics, testing = doc["metrics"], doc["testing"]
    cap = _cap(metrics, testing)
    cache_mb = metrics["cold_cache_mb"]
    assert (cap, cache_mb) == (720, 64)
    assert config_validation.history_model_limit(
        doc, container_mib=512) == 55
    assert config_validation.history_model_limit(
        doc, container_mib=720) == 159
    assert config_validation.history_model_limit(
        doc, container_mib=1024) == 310

    # 512 MiB / 720-record cap / 64 MiB cache: 55 admitted, 56 refused.
    config_validation.validate_documents(
        doc, _models_doc(55), {}, container_mib=512)
    with pytest.raises(ValueError, match=r"512 MB container"):
        config_validation.validate_documents(
            doc, _models_doc(56), {}, container_mib=512)

    # Raise the operator budget so the container owner binds at 720/1024 MiB.
    roomy = copy.deepcopy(doc)
    roomy["metrics"]["recent_history_memory_budget_mb"] = 400
    for container_mib, admitted in ((720, 159), (1024, 310)):
        config_validation.validate_documents(
            roomy, _models_doc(admitted), {}, container_mib=container_mib)
        with pytest.raises(
                ValueError, match=rf"{container_mib} MB container") as excinfo:
            config_validation.validate_documents(
                roomy, _models_doc(admitted + 1), {},
                container_mib=container_mib)
        assert f"container-derived limit is {admitted} models" in str(
            excinfo.value)


def test_the_shipped_document_admits_48_and_stagger_off_reaches_55():
    """S1-1: stagger is the effective owner at the shipped interval."""
    doc = _app_doc()
    bench = doc["testing"]["benchmark"]
    assert bench["stagger"] is True
    assert bench["interval"] == 7200
    shipped_limit = bench["interval"] // config_validation.STAGGER_SECONDS_PER_MODEL
    assert shipped_limit == 48

    config_validation.validate_documents(
        doc, _models_doc(shipped_limit), {}, container_mib=CONTAINER_MIB)
    with pytest.raises(ValueError, match=r"stagger") as excinfo:
        config_validation.validate_documents(
            doc, _models_doc(shipped_limit + 1), {}, container_mib=CONTAINER_MIB)
    assert f"need >= {(shipped_limit + 1) * config_validation.STAGGER_SECONDS_PER_MODEL}s" in str(
        excinfo.value)

    stagger_off = copy.deepcopy(doc)
    stagger_off["testing"]["benchmark"]["stagger"] = False
    config_validation.validate_documents(
        stagger_off, _models_doc(55), {}, container_mib=512)
    with pytest.raises(ValueError, match=r"512 MB container"):
        config_validation.validate_documents(
            stagger_off, _models_doc(56), {}, container_mib=512)
    config_validation.validate_documents(
        stagger_off, _models_doc(56), {}, container_mib=1024)


def test_the_stagger_interval_recovers_at_most_three_models():
    """The owner-derived interval mapping: 56/8,400, 57/16,200, 58/floor.

    A longer benchmark interval lowers the cap, so a stagger-true fleet can
    recover models the 7,200 s cap refuses. The minimum interval for each count
    is derived by the same ``history_cap``/container owners, not copied; 58 is
    the health-only floor (cap 691), and 59 stays refused at 512 MiB.
    """
    expected = {8_400: (56, 715), 16_200: (57, 703), 259_200: (58, 691)}
    for interval, (models, cap_expected) in expected.items():
        doc, cap, fits = _loadable_case(
            "2d", 300, interval, True, 128, 512)
        assert cap == cap_expected
        assert fits == models
        assert fits == config_validation._history_worst_model_limit(
            _cap(doc["metrics"], doc["testing"]), 64, 512)
        config_validation.validate_documents(
            doc, _models_doc(fits), {}, container_mib=512)
        with pytest.raises(ValueError, match=r"512 MB container"):
            config_validation.validate_documents(
                doc, _models_doc(fits + 1), {}, container_mib=512)

    # 59 models cannot be admitted even at the health-only floor.
    floor_doc, floor_cap, floor_fits = _loadable_case(
        "2d", 300, 259_200, True, 128, 512)
    assert floor_cap == 691
    assert floor_fits == 58
    with pytest.raises(ValueError, match=r"512 MB container"):
        config_validation.validate_documents(
            floor_doc, _models_doc(59), {}, container_mib=512)


def _measure_import_baseline(tmp_path: Path) -> float:
    result = _run_child("baseline", tmp_path / "baseline.db")
    return result["before_mib"]


# ── fresh-child measured RSS regression ────────────────────────────────────


def _worst_record(index: int, model: int, rows: int, now: float) -> dict:
    """The heaviest legal record: all-benchmark metrics and the byte-bounded text.

    ``"😀"`` is four UTF-8 bytes, so 512 characters would be 2,048 bytes on the
    pre-fix character budget; the production normalizer must clip it to the
    512-byte/256-byte contract before storage.
    """
    record = _record(index, model, rows, now, all_benchmark=True)
    record["error"] = "\U0001f600" * 512
    record["request_id"] = "\U0001f600" * 255
    return record


@pytest.fixture(scope="module")
def measured_worst_shape(tmp_path_factory):
    """93 x 720 worst-shape load in three fresh children; return the median.

    Three identical children give the deterministic deep-size and anonymous
    peak, plus the largest VmHWM for the container assertion. Deep size is
    identical across runs; the anonymous high-water mark moves by ~0.2%, so the
    median is representative and the largest VmHWM is the conservative bound.
    """
    path = tmp_path_factory.mktemp("worst-history") / "worst.db"
    stored = _seed(path, WORST_MODELS, WORST_ROWS, all_benchmark=True, worst=True)
    runs = [_run_child("load", path) for _ in range(3)]
    runs.sort(key=lambda item: item["peak_mib"] - item["before_mib"])
    result = dict(runs[len(runs) // 2])
    result["max_peak_mib"] = max(item["peak_mib"] for item in runs)
    result["run_deltas_mib"] = [
        round(item["peak_mib"] - item["before_mib"], 2) for item in runs]
    result["stored_error_bytes"] = stored["error_bytes"]
    result["stored_request_id_bytes"] = stored["request_id_bytes"]
    return result


@pytest.fixture(scope="module")
def measured_chart(tmp_path_factory):
    """One 250,000-row live-shape chart in a fresh child."""
    path = tmp_path_factory.mktemp("chart") / "chart.db"
    _seed_daily_chunks(path, CHART_MODEL, CHART_ROWS)
    return _run_child("chart", path, CHART_MODEL)


@memory_test
def test_the_worst_legal_text_shape_is_byte_bounded(measured_worst_shape):
    """Stored and loaded text obey the byte budget; the load fits the container.

    The per-record owner is checked on two deterministic measurements: the
    CPython deep size of the loaded map and the anonymous-RSS high-water mark
    sampled during the load. VmHWM also counts reclaimable file-backed pages
    and moved by up to ~1 MiB between identical children, so its largest run
    bounds the real container check instead of the per-record charge.
    """
    result = measured_worst_shape
    assert result["stored_error_bytes"] == MAX_SINGLE_LINE_LEN
    assert result["stored_request_id_bytes"] == MAX_REQUEST_ID_LEN
    assert result["loaded"] >= int(WORST_MODELS * (WORST_ROWS - 1) * 0.99)
    assert result["max_peak_mib"] <= CONTAINER_MIB, (
        f"{result['loaded']} records at the worst legal text shape peaked at "
        f"{result['max_peak_mib']:.1f} MiB, over the {CONTAINER_MIB} MiB container"
    )
    # Two deterministic shape guards: the CPython deep size of the retained map
    # catches a heavier retained field, and the anonymous-RSS high-water mark
    # catches allocator growth, without the file-backed VmHWM noise that moved
    # by ~1 MiB between identical children. The peer median is reported for the
    # record; the full VmHWM belongs the container assertion above.
    assert result["deep_bytes_per_record"] <= config_validation._HISTORY_WORST_RECORD_BYTES, (
        f"{result['deep_bytes_per_record']:.0f} B/record deep exceeds the owner "
        f"{config_validation._HISTORY_WORST_RECORD_BYTES}"
    )
    assert (result["anon_peak_bytes_per_record"]
            <= config_validation._HISTORY_WORST_RECORD_BYTES), (
        f"{result['anon_peak_bytes_per_record']:.0f} B/record anonymous peak "
        f"(VmHWM deltas {result['run_deltas_mib']} MiB) exceeds the owner "
        f"{config_validation._HISTORY_WORST_RECORD_BYTES}"
    )


@memory_test
def test_the_250k_chart_is_within_its_measured_owner(measured_chart):
    """One admitted 250,000-row window's VmHWM delta <= the chart owner."""
    result = measured_chart
    assert result["chart_buckets"] > 0
    assert result["chart_delta_mib"] <= config_validation._HISTORY_MAX_CHART_MIB, (
        f"the 250k-row chart added {result['chart_delta_mib']:.1f} MiB, over the "
        f"{config_validation._HISTORY_MAX_CHART_MIB} MiB owner"
    )


@memory_test
def test_the_accepted_maximum_leaves_the_documented_chart_margin(
        tmp_path, measured_worst_shape, measured_chart):
    """History estimate + baseline + cache + chart + adoption fit 512 MiB.

    The measured record and chart terms from the fresh-child fixtures replace
    the owner constants on both sides: the arithmetic consumes evidence, while
    the constants stay guarded by the measurement tests above and the
    fold+chart+adopt guard below.
    """
    doc = _app_doc()
    budget_mb = doc["metrics"]["recent_history_memory_budget_mb"]
    cap = _cap(doc["metrics"], doc["testing"])
    cache_mib = doc["metrics"]["cold_cache_mb"]
    fits = _accepted_models(budget_mb, cap, cache_mib, CONTAINER_MIB)
    assert fits == config_validation.history_model_limit(
        doc, container_mib=CONTAINER_MIB)
    baseline_mib = _measure_import_baseline(tmp_path)
    measured_record = ((measured_worst_shape["peak_mib"]
                        - measured_worst_shape["before_mib"]) * 2**20
                       / measured_worst_shape["loaded"])
    measured_chart_mib = measured_chart["chart_delta_mib"]

    estimate_mib = measured_record * fits * cap / 2**20
    total = (baseline_mib + estimate_mib + cache_mib + measured_chart_mib
             + config_validation._HISTORY_MAX_ADOPT_MIB)
    assert total <= CONTAINER_MIB, (
        f"accepted {fits} models at the measured {measured_record:.0f} B/record "
        f"and {measured_chart_mib:.1f} MiB chart: baseline {baseline_mib:.1f} + "
        f"history {estimate_mib:.1f} + cache {cache_mib} + chart "
        f"{measured_chart_mib:.1f} + adopt "
        f"{config_validation._HISTORY_MAX_ADOPT_MIB} = {total:.1f} MiB over "
        f"the {CONTAINER_MIB} MiB container"
    )
    # The owner's own worst-case arithmetic must also fit. Its record, chart,
    # adoption, baseline and cache terms are each >= the measurement above, so
    # a constant mutated below the measured shape fails here too.
    worst_mib = (
        fits * cap * config_validation._HISTORY_WORST_RECORD_BYTES / 2**20
        + config_validation._history_reserved_mib(cache_mib)
    )
    assert worst_mib <= CONTAINER_MIB, (
        f"accepted {fits} models at {config_validation._HISTORY_WORST_RECORD_BYTES} B/record: "
        f"{worst_mib:.1f} MiB over the {CONTAINER_MIB} MiB container"
    )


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


def _run_child(mode: str, path: Path, model: str | None = None,
               registry: Path | None = None) -> dict:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{existing}" if existing else str(ROOT)
    args = [sys.executable, str(CHILD), mode, str(path)]
    if model is not None:
        args.append(model)
    if registry is not None:
        args.append(str(registry))
    result = subprocess.run(
        args, capture_output=True, text=True, env=env, timeout=300,
    )
    assert result.returncode == 0, (
        f"history child {mode} failed:\n{result.stdout}\n{result.stderr}")
    for line in result.stdout.splitlines():
        if line.startswith("HISTORY_RSS "):
            return json.loads(line.split(" ", 1)[1])
    raise AssertionError(f"history child {mode} printed no measurement:\n{result.stdout}")


def _record(index: int, model: int, rows: int, now: float,
            all_benchmark: bool, worst: bool = False) -> dict:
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
    if worst:
        record["error"] = "\U0001f600" * 512
        record["request_id"] = "\U0001f600" * 255
    return record


def _seed(path: Path, models: int, rows: int, *, all_benchmark: bool,
          worst: bool = False) -> dict:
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
                    record = _record(index, model, rows, now, all_benchmark,
                                     worst=worst)
                    # The production write path, not a bare insert: the text
                    # budget under test is applied by normalize_result.
                    db.insert_result(key, db._normalized_record(record))
        db.commit()
        with db._ReadConn() as conn:
            stored = conn.execute(
                "SELECT MAX(length(CAST(error AS BLOB))), "
                "MAX(length(CAST(request_id AS BLOB))) FROM test_results"
            ).fetchone()
        return {"error_bytes": stored[0] or 0,
                "request_id_bytes": stored[1] or 0}
    finally:
        db.close()


def _seed_daily_chunks(path: Path, model: str, rows: int) -> None:
    """Seed the live fold shape: one daily chunk per 288 health rows."""
    from backend import cold_db, coldstore, db

    config.reload_config()
    db.close()
    db.init(path)
    now = float(int(time.time() // CHART_STEP) * CHART_STEP)
    start = float(int((now - rows * CHART_STEP) // CHART_DAY) * CHART_DAY)
    chunk_rows = int(CHART_DAY // CHART_STEP)
    try:
        with db._ReadConn() as conn:
            columns = cold_db.cold_columns(conn)
        for first in range(0, rows, chunk_rows):
            count = min(chunk_rows, rows - first)
            period_start = float(int((start + first * CHART_STEP)
                                     // CHART_DAY) * CHART_DAY)
            batch = []
            for offset in range(count):
                ts = start + (first + offset) * CHART_STEP
                batch.append({
                    "id": first + offset + 1,
                    "ts_epoch": float(ts),
                    "timestamp": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
                    "model_key": model, "provider": "P",
                    "test_type": "health",
                    "available": 1, "success": 1, "degraded": 0,
                    "ttft_ms": 100.0 + (ts % 37),
                    "tps": 40.0 + (ts % 11),
                    "request_id": f"r{ts:.0f}",
                })
            chunk = coldstore.encode_rows(
                batch, model, "health", columns=columns, codec="zlib", level=1)
            chunk["period_start"] = period_start
            chunk["period_seconds"] = int(CHART_DAY)
            with db._write_lock:
                db._write_conn.execute(
                    coldstore._INSERT_SQL, coldstore._insert_params(chunk))
                db._write_conn.commit()
        with db._write_lock:
            db.upsert_model_state(model, {
                "status": "online", "first_ts_epoch": start,
                "total_tests": rows, "total_success": rows, "write_seq": rows,
            })
            db._write_conn.commit()
    finally:
        db.close()


# ── Round-31 S1-1: the boot loaders are scoped to the served registry ──────
#
# `metrics.purge_removed_models` defaults to false, so rows for models removed
# from models.yaml stay durable. The history admission prices the registry, not
# every retained key; loading those rows anyway bypassed the container bound
# (measured 341 keys / 245,179 records / 432 MiB anonymous against the
# round-31 91-model fixture; the current admission bound is 55 models) and
# could OOM-kill startup or a hot refill. The loader takes the
# served set at its boundary; the unfiltered discovery stays for reconcile.

SCOPE_LIVE = 91
SCOPE_GONE = 250
SCOPE_ROWS = 720


def _scope_key(prefix: str, number: int) -> str:
    return f"{prefix}{number // 20:03d}::model-{number:04d}"


def _scope_records(keys: list[str], rows: int, now: float) -> None:
    for number, key in enumerate(keys):
        for index in range(rows):
            db.insert_result(
                key,
                db._normalized_record(
                    _record(index + 1, number, rows, now,
                            all_benchmark=True)),
            )
    db.commit()


def test_the_history_loader_reads_only_served_models(fresh_db, monkeypatch):
    """A retained removed-model key is never queried, not filtered after."""
    config.reload_config()
    now = time.time()
    live = "P::live"
    gone = [f"P::gone-{index}" for index in range(3)]
    _scope_records([live, *gone], 10, now)

    read: list[str] = []
    real = db.load_recent_history_for_model

    def _spy(model_key, **kwargs):
        read.append(model_key)
        return real(model_key, **kwargs)

    monkeypatch.setattr(db, "load_recent_history_for_model", _spy)
    result = db.load_all_recent_history(model_keys={live})
    assert set(result) == {live}, sorted(result)
    assert read == [live], read
    assert len(result[live]) == 10


def test_a_removed_models_rows_are_readable_when_readded(fresh_db):
    """Retained storage is re-addable: the key's rows load with the key."""
    config.reload_config()
    now = time.time()
    gone = "P::removed"
    _scope_records([gone], 10, now)

    assert db.load_all_recent_history(model_keys={"P::live"}) == {}
    restored = db.load_all_recent_history(model_keys={gone})
    assert set(restored) == {gone}
    assert len(restored[gone]) == 10


def test_the_refill_reads_only_the_cached_keys(fresh_db, monkeypatch):
    """The hot refill reads one cached key at a time; no retained keys."""
    config.reload_config()
    st.model_cache.clear()
    st.model_cache["P::one"] = make_cache_entry(status="online")
    st.model_cache["P::two"] = make_cache_entry(status="online")
    captured: list[str] = []

    def _load(model_key):
        captured.append(model_key)
        return []

    monkeypatch.setattr(db, "load_recent_history_for_model", _load)
    assert asyncio.run(config._refill_cached_history()) is not None
    assert sorted(captured) == sorted(st.model_cache), captured


def _seed_scope(path: Path) -> list[str]:
    """91 served fixture + 250 removed models at the calibrated worst shape."""
    config.reload_config()
    db.close()
    db.init(path)
    now = time.time()
    live = [_scope_key("Live", number) for number in range(SCOPE_LIVE)]
    gone = [_scope_key("Gone", number) for number in range(SCOPE_GONE)]
    try:
        with db._write_lock, db._write_transaction():
            for number, key in enumerate([*live, *gone]):
                for index in range(SCOPE_ROWS):
                    db.insert_result(
                        key,
                        db._normalized_record(_record(
                            index + 1, number, SCOPE_ROWS, now,
                            all_benchmark=True, worst=True)),
                    )
        db.commit()
    finally:
        db.close()
    return live


@pytest.fixture(scope="module")
def measured_scope(tmp_path_factory):
    path = tmp_path_factory.mktemp("scope") / "scope.db"
    live = _seed_scope(path)
    registry = Path(str(path) + ".keys.json")
    registry.write_text(json.dumps(live), encoding="utf-8")
    return path, registry


@memory_test
def test_the_startup_history_loader_is_bounded_by_the_served_registry(
        measured_scope):
    """341 durable keys, 91 served fixture: the scoped child loads only 91."""
    path, registry = measured_scope
    result = _run_child("scope", path, registry=registry)
    document = _app_doc()
    cap = _cap(document["metrics"], document["testing"])
    owner_mib = (
        SCOPE_LIVE * cap * config_validation._HISTORY_WORST_RECORD_BYTES / 2**20)

    assert result["keys"] == SCOPE_LIVE, result
    assert result["served_keys"] == SCOPE_LIVE, result
    assert result["loaded"] > SCOPE_LIVE * (SCOPE_ROWS - 16), result
    assert result["loaded"] <= SCOPE_LIVE * SCOPE_ROWS, result
    assert result["anon_peak_delta_mib"] <= owner_mib, (
        f"{result['keys']} key(s) / {result['loaded']} records retained "
        f"{result['anon_peak_delta_mib']:.1f} MiB anonymous, over the "
        f"{owner_mib:.1f} MiB worst-shape admission for {SCOPE_LIVE} models"
    )


# ── Round-31 S1-2: mmap is part of the history admission contract ───────────
#
# `_apply_pragmas` requested 4 GiB of mmap and never read the effective value.
# A build/filesystem that reports 0 moves the 128 MiB heap page cache into
# anonymous memory (3,787 B/record observed at 93 x 720 vs the 2,928 owner),
# so the container bound is no longer valid. The boot refuses instead
# of serving against a bound it cannot meet.


class _FakeCursor:
    def __init__(self, value):
        self._value = value

    def fetchone(self):
        return (self._value,)


class _NoMmapConnection:
    """A connection whose effective mmap pragma reads back 0."""

    def execute(self, sql):
        if sql.strip().startswith("PRAGMA mmap_size"):
            return _FakeCursor(0)
        return _FakeCursor(None)


def test_apply_pragmas_refuses_when_mmap_reads_back_zero():
    with pytest.raises(RuntimeError, match="memory-mapped I/O"):
        db._apply_pragmas(_NoMmapConnection())


def test_the_normal_pragma_path_keeps_mmap(fresh_db):
    with db._ReadConn() as conn:
        assert db._mmap_size(conn) > 0


def test_boot_refuses_a_store_without_mmap(monkeypatch, tmp_path):
    config.reload_config()
    db.close()
    monkeypatch.setattr(db, "_mmap_size", lambda conn: 0)
    with pytest.raises(RuntimeError, match="memory-mapped I/O"):
        db.init(tmp_path / "no-mmap.db")

# ── Round-34 S1-4 / round-35 S1: fold, chart, and adoption are measured ─────
#
# The fold takes the heavy owner for time but runs on the db-owned write
# executor, so its allocator arena survives beside the model-read worker's
# chart arena. Round 34 measured the fold+chart shape; round 35 adds the legal
# 20k hot-add adoption, which the admission owner now prices. The admitted
# 55-model layout (52 history + chart + fold + one retained adopt model) plus
# the project's 250k chart owner, one legal 20k fold, and the primed 64 MiB
# cache is the case that must stay inside the 512 MiB container; the fold's
# own delta stays priced and guarded by ``_HISTORY_MAX_FOLD_MIB``.

FOLD_MODEL = "P::slotcold"
ADOPT_MODEL = "P::adoptcold"
FOLD_ROWS = 20_000
FOLD_CHILD = Path(__file__).with_name("_round34_fold_child.py")


def _cap_period() -> int:
    return int(st.c.cold_chunk_period_seconds)


def _admitted_models() -> int:
    """The admission owner's 512 MiB count for the shipped cap/cache."""
    return config_validation.history_model_limit(
        _app_doc(), container_mib=CONTAINER_MIB)


def _seed_fold_layout(path: Path, *, history_models: int = 89,
                      with_adopt: bool = False) -> None:
    """Worst-shape history models + the 250k chart + one foldable period.

    ``history_models`` and ``with_adopt`` let the caller build the admitted
    layout from the admission owner: 52 history + chart + fold + one retained
    20k cold adoption model = the 55-model worst case. The retained adopt model
    is excluded from the served set by the child and hot-added during the
    measured workload.
    """
    from backend import cold_db, coldstore, db

    # The measured fixture's exact timestamps, key shape, and insertion order
    # keep the btree page cache comparable to the accepted measurement. A
    # longer-key or denser insertion order keeps the same admission charge but
    # retains more file-backed pages (reported as a residual).
    _seed_daily_chunks(path, CHART_MODEL, CHART_ROWS)

    config.reload_config()
    db.close()
    db.init(path)
    now = float(int(time.time() // 300) * 300)
    old = float(int((now - 40 * DAY) // DAY) * DAY)
    with db._write_lock, db._write_transaction():
        for model in range(history_models):
            key = f"P::hist-{model:03d}"
            for index in range(WORST_ROWS):
                record = _record(index, model, WORST_ROWS, now,
                                 all_benchmark=True, worst=True)
                record["model_key"] = key
                record["ts_epoch"] = now - (WORST_ROWS - index) * 220.0
                db.insert_result(key, db._normalized_record(record))
    db.commit()
    try:
        with db._ReadConn() as conn:
            columns = cold_db.cold_columns(conn)
        with db._write_lock, db._write_transaction():
            for index in range(720):
                # The project's measured slotcold shape: a full benchmark
                # payload served as a health check (all benchmark metrics).
                record = _record(index, 0, 720, now, all_benchmark=True,
                                 worst=True)
                record["model_key"] = FOLD_MODEL
                record["test_type"] = "health"
                record["ts_epoch"] = now - (720 - index) * 220.0
                db.insert_result(FOLD_MODEL, db._normalized_record(record))
        db.commit()
        # Build the fold source as one production-encoded chunk, then convert
        # it back to raw rows exactly like the project's measured foldbig
        # fixture. The delete/reinsert layout is what the same-database
        # measurement used; inserting the rows directly leaves a denser btree
        # whose file-backed pages measure several MiB higher.
        batch = []
        for index in range(FOLD_ROWS):
            record = _record(index, 0, FOLD_ROWS, now, all_benchmark=True)
            record["error"] = "x" * 512
            record["request_id"] = "r" * 256
            record["model_key"] = FOLD_MODEL
            record["ts_epoch"] = old + 10 + index * 4.0
            record["id"] = 500_000 + index + 1
            batch.append(record)
        chunk = coldstore.encode_rows(
            batch, FOLD_MODEL, "benchmark", columns=columns, codec="zlib",
            level=9)
        chunk["period_start"] = old
        chunk["period_seconds"] = _cap_period()
        with db._write_lock:
            db._write_conn.execute(coldstore._INSERT_SQL,
                                   coldstore._insert_params(chunk))
            db.commit()
        with db._ReadConn() as conn:
            stored = coldstore.hydrate_chunk(conn, dict(conn.execute(
                "SELECT * FROM cold_chunks WHERE model_key = ?",
                (FOLD_MODEL,)).fetchone()))
            rows = coldstore.decode_chunk(stored, columns)
        with db._write_lock:
            db._write_conn.execute(
                "DELETE FROM cold_chunks WHERE model_key = ?", (FOLD_MODEL,))
            db.commit()
        with db._write_lock, db._write_transaction():
            for row in rows:
                record = dict(row)
                record.pop("id", None)
                db.insert_result(FOLD_MODEL, db._normalized_record(record))
        db.commit()
        db.upsert_model_state(FOLD_MODEL, {
            "status": "online", "first_ts_epoch": old,
            "last_result_id": 920_720, "total_tests": 20_720,
            "total_success": 20_720, "write_seq": 920_720,
        })
        db.commit()
        if with_adopt:
            _seed_adopt_layout(db, coldstore, columns, now, old)
    finally:
        db.close()


def _seed_adopt_layout(db, coldstore, columns, now: float,
                       old: float) -> None:
    """One retained 20k cold benchmark chunk + recent health for the hot add."""
    health = []
    for index in range(720):
        record = _record(index, 0, 720, now, all_benchmark=True,
                         worst=True)
        record["model_key"] = ADOPT_MODEL
        record["test_type"] = "health"
        record["ts_epoch"] = now - (720 - index) * 220.0
        health.append(record)
    batch = []
    for index in range(FOLD_ROWS):
        record = _record(index, 0, FOLD_ROWS, now, all_benchmark=True)
        record["error"] = "x" * 512
        record["request_id"] = "r" * 256
        record["model_key"] = ADOPT_MODEL
        record["ts_epoch"] = old + 10 + index * 4.0
        record["id"] = 600_000 + index + 1
        batch.append(record)
    chunk = coldstore.encode_rows(
        batch, ADOPT_MODEL, "benchmark", columns=columns, codec="zlib",
        level=1)
    chunk["period_start"] = old
    chunk["period_seconds"] = _cap_period()
    with db._write_lock, db._write_transaction():
        for record in health:
            db.insert_result(ADOPT_MODEL, db._normalized_record(record))
        db._write_conn.execute(coldstore._INSERT_SQL,
                               coldstore._insert_params(chunk))
    db.commit()


def _add_adopt_state(path: Path) -> None:
    """Make a copy state-present: the adopt model has a durable state row."""
    from backend import db

    config.reload_config()
    db.close()
    db.init(path)
    try:
        with db._ReadConn() as conn:
            period = conn.execute(
                "SELECT MIN(period_start) FROM cold_chunks "
                "WHERE model_key = ?", (ADOPT_MODEL,)).fetchone()[0]
        db.upsert_model_state(ADOPT_MODEL, {
            "status": "online", "first_ts_epoch": period,
            "last_result_id": 620_000, "total_tests": 20_720,
            "total_success": 20_720, "write_seq": 620_000,
        })
        db.commit()
    finally:
        db.close()


@pytest.fixture(scope="module")
def measured_fold_layout(tmp_path_factory):
    path = tmp_path_factory.mktemp("foldguard") / "layout.db"
    admitted = _admitted_models()
    assert admitted == 55, admitted
    _seed_fold_layout(path, history_models=admitted - 3, with_adopt=True)
    return path


def _run_fold_child(mode: str, path: Path) -> dict:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{ROOT}{os.pathsep}{existing}" if existing else str(ROOT)
    result = subprocess.run(
        [sys.executable, str(FOLD_CHILD), str(path), mode],
        capture_output=True, text=True, env=env, timeout=300,
    )
    assert result.returncode == 0, (
        f"fold-guard child {mode} failed:\n{result.stdout}\n{result.stderr}")
    for line in result.stdout.splitlines():
        if line.startswith("FOLDGUARD "):
            return json.loads(line.split(" ", 1)[1])
    raise AssertionError(
        f"fold-guard child {mode} printed no measurement:\n{result.stdout}")


@memory_test
def test_the_legal_20k_fold_arena_is_within_its_measured_owner(
        measured_fold_layout, tmp_path):
    """The fold encode/verify transient is priced by its own measured owner."""
    path = tmp_path / "fold-only.db"
    shutil.copyfile(measured_fold_layout, path)
    result = _run_fold_child("fold", path)
    assert result["served_before"] == _admitted_models() - 1, result
    assert result["fold"]["chunks"] == 1, result
    assert result["fold"]["rows"] == FOLD_ROWS, result
    assert result["fold_delta_hwm_mib"] <= config_validation._HISTORY_MAX_FOLD_MIB, (
        f"the legal 20k fold added {result['fold_delta_hwm_mib']:.1f} MiB "
        f"(overall {result['delta_hwm_mib']:.1f} MiB), over the "
        f"{config_validation._HISTORY_MAX_FOLD_MIB} MiB owner")


@memory_test
def test_the_admitted_fold_and_250k_chart_stay_under_512(
        measured_fold_layout, tmp_path):
    """The fold+chart control measures the pre-adoption admitted layout."""
    admitted = _admitted_models()
    assert admitted == 55, admitted
    path = tmp_path / "fold-chart.db"
    shutil.copyfile(measured_fold_layout, path)
    result = _run_fold_child("both", path)
    assert result["served_before"] == admitted - 1, result
    assert result["served_after"] == admitted - 1, result
    assert result["fold"]["chunks"] == 1, result
    assert result["fold"]["rows"] == FOLD_ROWS, result
    assert result["chart"] == 200, result
    assert result["peak_hwm_mib"] <= CONTAINER_MIB, (
        f"{admitted - 1} served fixed-layout models + one legal 20k fold + "
        f"the 250k chart peaked at {result['peak_hwm_mib']:.1f} MiB, over the "
        f"{CONTAINER_MIB} MiB container")


@memory_test
def test_the_admitted_fold_chart_adopt_stays_under_512(
        measured_fold_layout, tmp_path):
    """Three state-less legal worst cases: fold + chart + 20k hot add.

    The served count comes from the admission owner, not a copied 55: the
    fixture seeds ``admitted - 3`` history models so chart + fold + the
    retained adopt model complete the admitted registry. The cache is primed
    to the contract's 64 MiB, the adoption is the production hot-add path, and
    the exact state-less repair is awaited before the VmHWM read.
    """
    admitted = _admitted_models()
    assert admitted == 55, admitted
    peaks = []
    for run in range(3):
        path = tmp_path / f"fold-chart-adopt-{run}.db"
        shutil.copyfile(measured_fold_layout, path)
        result = _run_fold_child("fold-chart-adopt", path)
        assert result["served_before"] == admitted - 1, result
        assert result["served_after"] == admitted, result
        assert result["fold"]["chunks"] == 1, result
        assert result["fold"]["rows"] == FOLD_ROWS, result
        assert result["chart"] == 200, result
        assert result["adopt"]["ok"] is True, result
        assert result["adopt"]["total_tests"] == 20_720, result
        assert result["adopt"]["pending_repair"] is False, result
        assert result["cache_before"] == result["cache_after"] == [
            64, 64 * 2**20], result
        assert result["peak_hwm_mib"] <= CONTAINER_MIB, (
            f"run {run}: {admitted} served models + one legal 20k fold + the "
            f"250k chart + the 20k hot add peaked at "
            f"{result['peak_hwm_mib']:.1f} MiB, over the {CONTAINER_MIB} MiB "
            "container; the adoption reserve no longer covers the legal shape")
        peaks.append(result["peak_hwm_mib"])
    assert len(peaks) == 3, peaks


@memory_test
def test_the_admitted_state_present_adopt_stays_under_512(
        measured_fold_layout, tmp_path):
    """The state-present control adopts its durable counters without repair."""
    admitted = _admitted_models()
    path = tmp_path / "fold-chart-adopt-state.db"
    shutil.copyfile(measured_fold_layout, path)
    _add_adopt_state(path)
    result = _run_fold_child("fold-chart-adopt", path)
    assert result["served_before"] == admitted - 1, result
    assert result["served_after"] == admitted, result
    assert result["adopt"]["ok"] is True, result
    assert result["adopt"]["pending_repair"] in (False, None), result
    assert result["adopt"]["write_seq"] == 620_000, result
    assert result["cache_before"] == result["cache_after"] == [
        64, 64 * 2**20], result
    assert result["peak_hwm_mib"] <= CONTAINER_MIB, (
        f"the state-present adoption at {admitted} served models peaked at "
        f"{result['peak_hwm_mib']:.1f} MiB, over the {CONTAINER_MIB} MiB "
        "container")
