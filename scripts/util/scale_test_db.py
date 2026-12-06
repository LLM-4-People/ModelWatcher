#!/usr/bin/env python3
"""
Generate a scale-test SQLite database for ModelWatcher.

Creates `<data-dir>/metrics-scale-test.db` with realistic benchmark + health
check history plus the matching `<config-dir>/models-scale-test.yaml`,
`<config-dir>/app-scale-test.yaml`, and placeholder favicons, for configurable
numbers of providers and models.

Defaults: 100 providers × 50 models = 5000 models
          Benchmarks every 5h, health checks every 15m
          6 months of history (~876 benchmarks + ~17520 health per model)

The generated ``app-scale-test.yaml`` shortens ``metrics.recent_history``
(default ``30m``, ``--history-window``) and derives the matching record ceiling
and memory budget from the generated model count and the admission owners, at
the shipped 512 MiB container bound. The scale test is about database/row scale,
not history depth, and the emitted pair must pass the deployment preflight.

Usage (paths resolve from the repository root, whatever the working directory):
    python3 scripts/util/scale_test_db.py                     # 100×50 = 5000 models, 6mo
    python3 scripts/util/scale_test_db.py --providers 10 --models-per 5  # 50 models (fast)
    python3 scripts/util/scale_test_db.py --months 1           # 1 month only

`--data-dir` and `--config-dir` redirect every generated file, so a test or a
throwaway run never touches the deployment's `data/` or `config/`. `--data-dir`
is the generator's output owner and overrides an inherited `MW_DATA_DIR` for
the backend modules it imports; the app template is read from
`<config-dir>/app.yaml`, falling back to the tracked `<config-dir>/app.yaml.example`
when no live config exists.

A derived history above ``MAX_ROWS`` is refused through the argument parser
(exit 2) before any file or schema exists, so a typo'd huge `--months` cannot
write a partial database or run an unbounded insert loop.

Then (`MW_DB_NAME` is a filename inside `MW_DATA_DIR`):
    MW_DB_NAME=metrics-scale-test.db MW_MODELS_YAML=config/models-scale-test.yaml \
    MW_APP_YAML=config/app-scale-test.yaml MW_SCALE_TEST_KEY=dummy MW_DISABLE_TESTS=1 \
    uvicorn backend.main:app --host 0.0.0.0 --port 8080 --reload --reload-dir backend
"""

import argparse
import json
import math
import os
import random
import sqlite3
import sys
import time
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

import yaml

DB_NAME = "metrics-scale-test.db"
MODELS_YAML_NAME = "models-scale-test.yaml"
APP_YAML_NAME = "app-scale-test.yaml"

# The DB-scale test targets the shipped 512 MiB compose deployment. Pass this
# bound explicitly to the admission owner: the process's real cgroup limit (or
# the host's memory) must not change a generated document the deployment would
# reject. A generated fleet above this bound is refused instead of written.
SCALE_TEST_CONTAINER_MIB = 512
DEFAULT_HISTORY_WINDOW = "30m"

# The generator's own output budget. The documented 6-month 100x50 run is about
# 92 million test_results rows; this ceiling leaves room for a larger fleet or a
# longer history while refusing a typo'd "very large" value before the database
# or schema exists. Without it, a finite-but-huge --months (1e308 overflows the
# float product; 1e10 would run for days) only fails after a partial file.
MAX_ROWS = 250_000_000


def project_root() -> Path:
    """Repository root, independent of the caller's working directory."""
    return Path(__file__).resolve().parents[2]


def db_path(data_dir: Path) -> Path:
    """Location of the generated database inside `data_dir`."""
    return data_dir / DB_NAME


BENCH_INTERVAL = 5 * 3600   # 5 hours
HEALTH_INTERVAL = 15 * 60   # 15 minutes
SIX_MONTHS_S = 180 * 86400  # ~6 months in seconds

PROVIDER_NAMES = [
    "AlphaAI", "BetaLLM", "CloudMind", "DeltaGPT", "EchoNet",
    "FluxAI", "GridLLM", "HyperGPT", "IotaMind", "JadeAI",
    "KappaLLM", "LambdaAI", "MicroGPT", "NovaLLM", "OmegaAI",
    "PrimeGPT", "QuantaAI", "RhoLLM", "SigmaGPT", "ThetaAI",
    "UltraLLM", "VectorGPT", "WaveAI", "XenonLLM", "YieldGPT",
    "ZetaAI", "ArcLLM", "BlazeGPT", "CrestAI", "DuneLLM",
    "EdgeGPT", "ForgeAI", "GlowLLM", "HazeGPT", "IonAI",
    "JunctionLLM", "KineticGPT", "LumenAI", "MachLLM", "NeuralGPT",
    "OrbitAI", "PulseLLM", "QuillGPT", "RadiantAI", "SparkLLM",
    "TuringGPT", "UnityAI", "VortexLLM", "WarpGPT", "XenithAI",
    "AetherAI", "BinaryLLM", "CyberGPT", "DynamoAI", "EmberLLM",
    "FusionGPT", "GlacierAI", "HorizonLLM", "InfinityGPT", "JetAI",
    "KineticAI", "LunarLLM", "MysticGPT", "NebulaAI", "OnyxLLM",
    "PrismGPT", "QuasarAI", "RippleLLM", "SolarGPT", "TempestAI",
    "UmbraLLM", "VertexGPT", "WhisperAI", "XrayLLM", "ZenithGPT",
    "ApexAI", "BoltLLM", "CascadeGPT", "DriftAI", "EclipseLLM",
    "FlareGPT", "GraniteAI", "HelixLLM", "ImpulseGPT", "JoltAI",
    "KnotLLM", "LatticeGPT", "MirageAI", "NexusLLM", "OasisGPT",
    "PinnacleAI", "QuantumLLM", "RidgeGPT", "SummitAI", "TideLLM",
    "UpliftGPT", "VaporAI", "WellspringLLM", "XyloGPT", "ZephyrAI",
]

MODEL_IDS = [
    "llama-4-70b", "llama-4-8b", "gpt-5.4-mini", "gpt-5.4", "claude-4-sonnet",
    "claude-4-haiku", "gemini-3-pro", "gemini-3-flash", "mistral-8x22b", "mistral-7b",
    "qwen3-235b", "qwen3-30b", "deepseek-v4", "deepseek-v4-lite", "command-r-plus",
    "yi-1.5-34b", "phi-4", "starcoder-3", "codellama-70b", "falcon-180b",
    "mpt-30b", "vicuna-33b", "wizardlm-70b", "airoboros-70b", "zephyr-7b",
    "mixtral-8x7b", "internlm-20b", "solar-10.7b", "openhermes-2.5", "nous-hermes-2",
    "gemma-3-27b", "gemma-3-9b", "cohere-r2", "dbrx-132b", "stablelm-2-12b",
    "pythia-12b", "opt-66b", "bloom-176b", "xgen-7b", "mpt-7b",
    "redpajama-7b", "falcon-40b", "llama-3.3-70b", "qwen2.5-72b", "yi-1.5-6b",
    "phi-3.5-moe", "gemma-2-27b", "command-r", "dbrx-instruct", "hermes-3-70b",
    "granite-34b", "arctic-instruct", "llama-3.1-405b", "qwen-2-72b", "mistral-nemo",
    "pixtral-12b", "mathstral-7b", "codestral-22b", "deepseek-coder-v2", "yi-coder-9b",
    "phi-3-mini", "gemma-2-9b", "llama-3.2-3b", "qwen2.5-3b", "mistral-tiny",
    "claude-3.5-haiku", "gpt-4o", "gpt-4o-mini", "o1-mini", "o3-mini",
    "gemini-1.5-pro", "gemini-1.5-flash", "grok-2", "grok-2-mini", "perplexity-sonar",
    "anthill-70b", "bee-13b", "cricket-7b", "dragonfly-34b", "earwig-3b",
    "firefly-12b", "grasshopper-70b", "hornet-7b", "junebug-13b", "katydid-34b",
    "ladybug-3b", "mosquito-7b", "nit-12b", "orbweaver-70b", "prayingmantis-13b",
    "queenbee-34b", "rolypoly-3b", "stickbug-7b", "termit-12b", "underwing-70b",
    "velvetant-13b", "wasp-34b", "xerces-3b", "yellowjacket-7b", "zephyr-12b",
]

RESULT_COLUMNS = [
    "model_key", "provider", "ts_epoch", "timestamp",
    "available", "success",
    "ttft_ms", "tps", "itl_reliable",
    "tpot_ms", "total_latency_ms",
    "token_count", "completion_tokens", "reasoning_tokens",
    "chunk_token_ratio", "chunk_token_cv", "chunk_token_max", "finish_reason",
    "stall_count", "hiccup_count",
    "raw_max_itl_ms", "raw_median_itl_ms", "raw_avg_itl_ms",
    "raw_p99_itl_ms", "effective_median_itl_ms", "effective_avg_itl_ms", "effective_p99_itl_ms",
    "effective_itl_tail_ratio", "effective_itl_tail_ratio_estimated",
    "network_rtt_ms", "thinking_duration_ms",
    "degraded", "degraded_reason", "critical_metrics",
    "retry_attempt", "retry_total", "retry_count",
    "error", "error_trace",
    "test_type",
    "consistency_score", "speed_score",
    "stall_first_pct", "stall_last_pct", "stall_clusters", "stall_ratio",
    "network_jitter_ms", "burst_arrivals", "burst_arrival_pct",
    "shrinkage_factor",
    "frame_batch_pct",
    "request_id",
]

RESULT_INSERT_SQL = f"INSERT INTO test_results ({', '.join(RESULT_COLUMNS)}) VALUES ({', '.join(['?'] * len(RESULT_COLUMNS))})"


def _shared_schema():
    """The database schema and index end state, owned by the backend package.

    The generator used to carry its own copy, which drifted: it still created
    ``idx_results_model_ts``/``idx_results_provider_ts`` after production
    stopped, and it was missing every column migration. Importing the owner
    keeps a generated scale database structurally identical to a real one.
    """
    root = project_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from backend.db import SCHEMA_SQL, drop_unused_indexes

    return SCHEMA_SQL, drop_unused_indexes


def _history_settings(app_cfg: dict, total_models: int, window: str) -> dict:
    """Size the in-memory history for ``total_models`` at the 512 MiB bound.

    The scale test is about database/row scale, not history depth. The tracked
    example's 2-day window keeps 720 records per model, which no 100x50 scale
    registry can hold; shorten the window and derive the matching record ceiling
    and budget from the admission owners (``history_cap`` and the budget /
    container arithmetic in ``config_validation``) instead of copying literals.
    The container bound is passed explicitly so a host with a larger cgroup
    limit cannot emit a document the shipped 512 MiB deployment refuses.
    """
    root = project_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from backend.config_validation import (
        _BYTES_PER_MB,
        _history_budget_bytes,
        parse_duration,
    )
    from backend.state import history_cap

    testing = app_cfg["testing"]
    health = testing["health_check"]
    metrics = app_cfg["metrics"]
    cap = history_cap(
        parse_duration(window),
        health["interval"],
        testing["benchmark"]["interval"],
        health["enabled"],
    )
    metrics["recent_history"] = window
    metrics["recent_history_max_records"] = max(
        int(metrics["recent_history_max_records"]), cap
    )
    needed_mb = math.ceil(_history_budget_bytes(total_models, cap) / _BYTES_PER_MB)
    metrics["recent_history_memory_budget_mb"] = max(
        int(metrics["recent_history_memory_budget_mb"]), needed_mb
    )
    return metrics


def _tuple(d):
    return tuple(d.get(c) for c in RESULT_COLUMNS)


def _bench(model_key, provider, ts_epoch, is_error=False):
    ts_iso = datetime.fromtimestamp(ts_epoch, tz=UTC).isoformat()
    tps = round(random.uniform(15, 140), 2)
    ttft = round(random.uniform(150, 6000), 1)
    median_itl = round(random.uniform(5, 50), 1)
    avg_itl = round(median_itl * random.uniform(0.9, 1.3), 1)
    p99_itl = round(median_itl * random.uniform(2, 6), 1)
    max_itl = round(p99_itl * random.uniform(1, 3), 1)
    tail_ratio = round(random.uniform(1.5, 8.0), 2)
    chunk_ratio = round(random.uniform(1.0, 4.0), 2)
    tokens = random.randint(800, 4000)
    latency = round(random.uniform(5, 40) * 1000, 0)
    stall_count = random.randint(0, max(0, int((tail_ratio - 2) * 2)))
    hiccup_count = max(0, stall_count - random.randint(0, stall_count))
    network_rtt = round(random.uniform(30, 2000), 1)
    is_degraded = random.random() < 0.08 and not is_error
    degraded_reason = None
    critical_metrics_val = None
    if is_degraded:
        degraded_reason = random.choice(["stream_error", "insufficient_output", "critical_tier"])
        if degraded_reason == "critical_tier":
            critical_metrics_val = json.dumps(random.sample(
                ["tps", "stall_count", "raw_p99_itl_ms", "effective_itl_tail_ratio", "chunk_token_ratio"],
                k=random.randint(2, 3),
            ))

    return _tuple({
        "model_key": model_key, "provider": provider,
        "ts_epoch": ts_epoch, "timestamp": ts_iso,
        "available": 0 if is_error else 1, "success": 0 if is_error else 1,
        "ttft_ms": None if is_error else ttft,
        "tps": None if is_error else tps,
        "itl_reliable": 0,
        "tpot_ms": None if is_error else round(1000.0 / max(tps, 1), 2),
        "total_latency_ms": None if is_error else latency,
        "token_count": None if is_error else tokens,
        "completion_tokens": None if is_error else tokens,
        "reasoning_tokens": None,
        "chunk_token_ratio": None if is_error else chunk_ratio,
        "chunk_token_cv": None,
        "chunk_token_max": None,
        "finish_reason": None if is_error else "stop",
        "stall_count": None if is_error else stall_count,
        "hiccup_count": None if is_error else hiccup_count,
        "raw_max_itl_ms": None if is_error else max_itl,
        "raw_median_itl_ms": None if is_error else median_itl,
        "raw_avg_itl_ms": None if is_error else avg_itl,
        "raw_p99_itl_ms": None if is_error else p99_itl,
        "effective_median_itl_ms": None,
        "effective_avg_itl_ms": None,
        "effective_p99_itl_ms": None,
        "effective_itl_tail_ratio": None if is_error else tail_ratio,
        "effective_itl_tail_ratio_estimated": 0,
        "network_rtt_ms": None if is_error else network_rtt,
        "thinking_duration_ms": None,
        "degraded": 1 if is_degraded else 0,
        "degraded_reason": degraded_reason,
        "critical_metrics": critical_metrics_val,
        "retry_attempt": None, "retry_total": None, "retry_count": None,
        "error": random.choice([
            "Connection timeout", "HTTP 500 Internal server error",
            "HTTP 429 Rate limit exceeded", "Stream interrupted",
        ]) if is_error else None,
        "error_trace": None,
        "test_type": "benchmark",
        "consistency_score": None if is_error else round(random.uniform(30, 95), 1),
        "speed_score": None if is_error else round(random.uniform(30, 95), 1),
        "stall_first_pct": None, "stall_last_pct": None, "stall_clusters": 0, "stall_ratio": None,
        "network_jitter_ms": None,
        "burst_arrivals": None, "burst_arrival_pct": None,
        "shrinkage_factor": None,
        "frame_batch_pct": None,
        "request_id": None,
    })


def _health(model_key, provider, ts_epoch, is_error=False):
    ts_iso = datetime.fromtimestamp(ts_epoch, tz=UTC).isoformat()
    ttft = round(random.uniform(150, 6000), 1) if not is_error else None

    return _tuple({
        "model_key": model_key, "provider": provider,
        "ts_epoch": ts_epoch, "timestamp": ts_iso,
        "available": 0 if is_error else 1, "success": 0 if is_error else 1,
        "ttft_ms": ttft,
        "tps": None, "itl_reliable": 0,
        "tpot_ms": None, "total_latency_ms": None,
        "token_count": None, "completion_tokens": None, "reasoning_tokens": None,
        "chunk_token_ratio": None, "chunk_token_cv": None, "chunk_token_max": None,
        "finish_reason": None,
        "stall_count": None, "hiccup_count": None,
        "raw_max_itl_ms": None, "raw_median_itl_ms": None, "raw_avg_itl_ms": None,
        "raw_p99_itl_ms": None,
        "effective_median_itl_ms": None, "effective_avg_itl_ms": None, "effective_p99_itl_ms": None,
        "effective_itl_tail_ratio": None, "effective_itl_tail_ratio_estimated": 0,
        "network_rtt_ms": None, "thinking_duration_ms": None,
        "degraded": 0, "degraded_reason": None, "critical_metrics": None,
        "retry_attempt": None, "retry_total": None, "retry_count": None,
        "error": random.choice(["Connection timeout", "HTTP 500 Internal server error"]) if is_error else None,
        "error_trace": None,
        "test_type": "health",
        "consistency_score": None, "speed_score": None,
        "stall_first_pct": None, "stall_last_pct": None, "stall_clusters": 0, "stall_ratio": None,
        "network_jitter_ms": None, "burst_arrivals": None, "burst_arrival_pct": None,
        "shrinkage_factor": None, "frame_batch_pct": None,
        "request_id": None,
    })


def _trends():
    metrics = [
        "tps", "ttft_ms", "stall_count", "raw_p99_itl_ms",
        "effective_itl_tail_ratio", "chunk_token_ratio",
        "consistency_score", "speed_score", "available", "reliability_score",
    ]
    trends = {"since_ts": time.time() - 86400 * 7}
    for m in metrics:
        direction = random.choice(["improving", "stable", "stable", "degrading"])
        change = round(random.uniform(0, 30), 2)
        unit = (
            "t/s" if m == "tps" else
            "ms" if "ms" in m else
            "pts" if "score" in m else
            "pp" if m == "available" else
            "×"
        )
        trends[m] = {
            "direction": direction, "change": change, "unit": unit,
            "data_points": random.randint(5, 20),
        }
    return json.dumps(trends)


def _load_app_template(
    config_dir: Path, total_models: int, window: str, parser: argparse.ArgumentParser
) -> dict:
    """Read the app template, validate it, then apply the fleet's settings.

    Fail before the first row when the template is missing, unreadable, or
    invalid, and size the in-memory history for the generated registry (the
    long insert loop must not run for a document the deployment would refuse).
    The canonical validator runs before this function consumes or derives any
    nested key, so a malformed template is the documented one-line argparse
    refusal (exit 2), never a KeyError/ValueError traceback.
    """
    app_src = config_dir / "app.yaml"
    if not app_src.exists():
        app_src = config_dir / "app.yaml.example"
    if not app_src.exists():
        raise SystemExit(
            f"error: no app template in {config_dir} "
            "(copy config/app.yaml.example to config/app.yaml first)"
        )
    with open(app_src, encoding="utf-8") as src:
        app_cfg = yaml.safe_load(src)
    if not isinstance(app_cfg, dict):
        raise SystemExit(f"error: app template {app_src} is not a mapping")

    # The deployment preflight's structural owner runs first: _history_settings
    # and history_model_limit below read testing.benchmark, testing.health_check,
    # metrics.recent_history, and metrics.cold_cache_mb. Converting the
    # validator's ValueError keeps the generator's contract (exit 2, one line).
    from backend.config_validation import validate_app_config

    try:
        validate_app_config(app_cfg)
    except ValueError as exc:
        parser.error(f"the app template does not pass the deployment preflight: {exc}")

    # The generated registry disables stagger and spreads the benchmark cadence
    # across the whole fleet; derive the matching in-memory history settings.
    app_cfg["testing"]["benchmark"]["interval"] = total_models * 150 + 100
    app_cfg["testing"]["benchmark"]["stagger"] = False
    _history_settings(app_cfg, total_models, window)
    return app_cfg


def _positive_int(value: str) -> int:
    """An argparse integer that must be greater than zero."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not an integer") from None
    if number <= 0:
        raise argparse.ArgumentTypeError(
            f"must be a positive integer (got {number})"
        )
    return number


def _non_negative_months(value: str) -> float:
    """An argparse float for a history length that cannot be negative."""
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number") from None
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(
            f"must be a finite, non-negative number of months (got {value})"
        )
    return number


def _history_span_seconds(months: float) -> Fraction:
    """The derived history in exact seconds; one owner for both bounds.

    A float product overflows to ``inf`` for a large finite ``--months`` and
    ``int(inf)`` raises only after the database and schema exist. ``Fraction``
    keeps the multiplication exact, so both the row budget and the datetime-span
    check see the real value instead of an ``OverflowError``.
    """
    return Fraction(months) * 30 * 86400


def _history_counts(
    months: float, bench_interval: int, health_interval: int
) -> tuple[int, int]:
    """Derived benchmark/health rows per model, in exact arithmetic.

    The existing truncation and one-row floor are preserved.
    """
    history_seconds = _history_span_seconds(months)
    return (
        max(1, int(history_seconds / bench_interval)),
        max(1, int(history_seconds / health_interval)),
    )


def _validate_scale_budget(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> tuple[int, int, int]:
    """Refuse an unbounded derived run immediately after argument parsing.

    Both the row budget and the derived time span are checked before
    ``_load_app_template`` (which imports the backend and would create the data
    root), before ``data_dir.mkdir``, and before ``sqlite3.connect``.
    ``parser.error`` gives the documented argparse exit 2 with one error line,
    never a traceback or a partial output file.

    The 100-year span bound is the loader's ``MAX_DAYS`` owner, imported lazily
    the same way ``_history_window`` imports ``parse_duration``: a copied literal
    here would be a second source of truth that can drift, and the import must
    not pull in backend state before the refusal.
    """
    from backend.config_validation import MAX_DAYS

    total_models = args.providers * args.models_per
    # The row message below formats the count with commas. Python refuses an
    # int->str conversion above 4300 digits, so a legal-but-absurd fleet would
    # raise a ValueError traceback instead of the one-line refusal. The fleet
    # alone is already above the row budget once it exceeds MAX_ROWS (every
    # model contributes at least two rows), and this branch never formats it.
    if total_models > MAX_ROWS:
        parser.error(
            "the requested fleet is above the scale-test maximum; "
            "reduce --providers or --models-per"
        )
    history_seconds = _history_span_seconds(args.months)
    n_bench, n_health = _history_counts(
        args.months, args.bench_interval, args.health_interval
    )
    rows = total_models * (n_bench + n_health)
    if rows > MAX_ROWS:
        parser.error(
            f"the derived history is {rows:,} test_results rows for "
            f"{total_models:,} models, above the scale-test maximum of "
            f"{MAX_ROWS:,}; reduce --months, --providers, or --models-per"
        )
    if history_seconds > MAX_DAYS * 86400:
        parser.error(
            f"the derived history of {args.months:g} months is longer than the "
            f"scale-test maximum of {MAX_DAYS:,} days; reduce --months"
        )
    # The generator does not start at ``now - history_seconds``: the first row
    # for each test type is ``n * interval`` before now, with the one-row floor.
    # A small/zero --months with a large interval therefore derives rows that
    # are outside the span just checked. Bound that actual earliest offset too,
    # before any output exists. The emitted timestamp is
    # ``now - n * interval + random.uniform(...)``: the negative jitter side
    # (60 s benchmark, 5 s health) makes the actual earliest row older than
    # n * interval, so price the worst case or an accepted exact boundary emits
    # a row outside the loader's MAX_DAYS span.
    first_offset = max(
        n_bench * args.bench_interval + 60,
        n_health * args.health_interval + 5,
    )
    if first_offset > MAX_DAYS * 86400:
        parser.error(
            f"the first generated test timestamp is {first_offset:,} seconds "
            f"({first_offset // 86400:,} days) before now, longer than the "
            f"scale-test maximum of {MAX_DAYS:,} days; reduce --bench-interval "
            f"or --health-interval"
        )
    return total_models, n_bench, n_health


def _history_window(value: str) -> str:
    """Validate ``--history-window`` through the loader's duration owner."""
    root = project_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from backend.config_validation import parse_duration

    try:
        parse_duration(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return value


def _generated_models(providers: int, models_per: int) -> dict:
    """Build the models document for the generated fleet before any row exists."""
    provider_rows = []
    for pi in range(providers):
        pname = PROVIDER_NAMES[pi] if pi < len(PROVIDER_NAMES) else f"Provider{pi}"
        models = []
        for mj in range(models_per):
            mid = MODEL_IDS[mj % len(MODEL_IDS)]
            if mj >= len(MODEL_IDS):
                mid = f"{mid}-v{(mj // len(MODEL_IDS)) + 1}"
            models.append({"id": mid, "name": mid})
        provider_rows.append(
            {
                "name": pname,
                "api_url": f"https://api.provider{pi}.example.com/v1",
                "api_key": "${MW_SCALE_TEST_KEY}",
                "models": models,
            }
        )
    return {"providers": provider_rows}


def _validate_generated_pair(app_cfg: dict, models_cfg: dict) -> None:
    """Run the deployment preflight's own document sequence before writing."""
    root = project_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from backend.config_validation import validate_documents

    try:
        validate_documents(
            app_cfg, models_cfg, {}, container_mib=SCALE_TEST_CONTAINER_MIB
        )
    except ValueError as exc:
        raise SystemExit(
            f"error: the generated config pair does not pass the deployment "
            f"preflight: {exc}"
        ) from None


def main(argv=None) -> int:
    root = project_root()
    ap = argparse.ArgumentParser(description="Generate scale-test DB for ModelWatcher")
    ap.add_argument("--providers", type=_positive_int, default=100)
    ap.add_argument(
        "--models-per", type=_positive_int, default=50, help="Models per provider"
    )
    ap.add_argument(
        "--months", type=_non_negative_months, default=6, help="Months of history"
    )
    ap.add_argument(
        "--history-window",
        type=_history_window,
        default=DEFAULT_HISTORY_WINDOW,
        help="in-memory metrics.recent_history for the generated app (default: %(default)s)",
    )
    ap.add_argument("--bench-interval", type=_positive_int, default=BENCH_INTERVAL)
    ap.add_argument("--health-interval", type=_positive_int, default=HEALTH_INTERVAL)
    ap.add_argument("--error-rate", type=float, default=0.05)
    ap.add_argument("--health-error-rate", type=float, default=0.02)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument(
        "--data-dir",
        type=Path,
        default=root / "data",
        help="output directory for the database and favicons; also the "
        "MW_DATA_DIR for imported backend modules, overriding an inherited "
        "MW_DATA_DIR (default: %(default)s)",
    )
    ap.add_argument(
        "--config-dir",
        type=Path,
        default=root / "config",
        help="directory read for app.yaml and written for the generated YAML "
        "(default: %(default)s)",
    )
    args = ap.parse_args(argv)

    # Refuse an unbounded derived run before the first output directory,
    # database, or backend-state import (also before random.seed and the
    # optional Pillow import: neither may run for an input that cannot finish).
    total_models, n_bench, n_health = _validate_scale_budget(ap, args)

    random.seed(args.seed)

    try:
        from PIL import Image, ImageDraw, ImageFont
        _has_pil = True
    except ImportError:
        _has_pil = False

    data_dir = args.data_dir.expanduser().resolve()
    config_dir = args.config_dir.expanduser().resolve()

    # The backend modules imported below create their data root at import time
    # (backend.state). Point that existing configuration owner at the
    # generator's own output directory before the first backend import, so a
    # redirected run never creates <repo>/data. --data-dir wins over an
    # inherited MW_DATA_DIR: it is this generator's output owner.
    os.environ["MW_DATA_DIR"] = str(data_dir)

    # Build and validate both documents before the first row and before any
    # output file (the database is the expensive part). The validator is the
    # authority the deployment preflight calls, so a generated pair the
    # deployment would refuse is never emitted.
    app_cfg = _load_app_template(config_dir, total_models, args.history_window, ap)
    # MAX_ROWS is a row budget, not a model budget: at --months 0 each model
    # contributes only two rows, so a huge fleet can pass it. Bound the model
    # count through the same container-derived owner the deployment preflight
    # uses before _generated_models allocates one dict per model. The refusal is
    # therefore the owner's limit, not an unbounded allocation/OOM.
    from backend.config_validation import history_model_limit

    model_limit = history_model_limit(
        app_cfg, container_mib=SCALE_TEST_CONTAINER_MIB
    )
    if total_models > model_limit:
        ap.error(
            f"the generated fleet of {total_models:,} models is above the "
            f"{SCALE_TEST_CONTAINER_MIB} MiB container's derived limit of "
            f"{model_limit:,} models; reduce --providers or --models-per, or "
            f"shorten --history-window"
        )
    models_cfg = _generated_models(args.providers, args.models_per)
    _validate_generated_pair(app_cfg, models_cfg)

    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = db_path(data_dir)

    if db_file.exists():
        db_file.unlink()
        print(f"Removed existing {db_file}")

    conn = sqlite3.connect(str(db_file))
    schema_sql, drop_unused_indexes = _shared_schema()
    conn.executescript(schema_sql)
    # One owner for the unused-index end state: a generated database must not
    # carry an index production deliberately drops (it did, and cost 6.8 MiB).
    drop_unused_indexes(conn)
    conn.commit()

    for p in [
        "PRAGMA journal_mode=WAL",
        "PRAGMA synchronous=NORMAL",
        "PRAGMA mmap_size=0",
        "PRAGMA cache_size=-131072",
        "PRAGMA busy_timeout=5000",
        "PRAGMA temp_store=MEMORY",
        "PRAGMA foreign_keys=ON",
        "PRAGMA wal_autocheckpoint=50000",
    ]:
        conn.execute(p)

    now = time.time()

    print(f"Generating {args.providers} providers × {args.models_per} models = {total_models} models")
    print(f"  {args.months} months history = {n_bench:,} benchmarks + {n_health:,} health per model")
    est_rows = total_models * (n_bench + n_health)
    print(f"  ≈ {est_rows:,} total test_results rows")

    provider_rows = []
    favicon_ext = "png" if _has_pil else "svg"
    for pi in range(args.providers):
        pname = PROVIDER_NAMES[pi] if pi < len(PROVIDER_NAMES) else f"Provider{pi}"
        slug = pname.replace(" ", "_")
        provider_rows.append((
            pname,
            f"https://api.provider{pi}.example.com/v1",
            f"{pname} - LLM API",
            f"{slug}.{favicon_ext}",
            now,
            None,
        ))

    print("Inserting providers...")
    conn.executemany(
        "INSERT OR IGNORE INTO providers (name, api_url, page_title, logo_path, last_fetched_at, extra) VALUES (?,?,?,?,?,?)",
        provider_rows,
    )
    conn.execute("COMMIT")
    conn.execute("BEGIN")

    print("Generating test_results + model_state...")
    result_batch = []
    state_batch = []
    FLUSH = 50000
    total_rows = 0

    for pi in range(args.providers):
        pname = PROVIDER_NAMES[pi] if pi < len(PROVIDER_NAMES) else f"Provider{pi}"
        for mj in range(args.models_per):
            mid = MODEL_IDS[mj % len(MODEL_IDS)]
            if mj >= len(MODEL_IDS):
                mid = f"{mid}-v{(mj // len(MODEL_IDS)) + 1}"
            model_key = f"{pname}::{mid}"

            first_epoch = None
            total_success = 0
            total_tests = 0

            for ri in range(n_bench):
                is_error = random.random() < args.error_rate
                ts = now - (n_bench - ri) * args.bench_interval + random.uniform(-60, 60)
                if first_epoch is None or ts < first_epoch:
                    first_epoch = ts
                result_batch.append(_bench(model_key, pname, ts, is_error))
                if not is_error:
                    total_success += 1
                total_tests += 1

            for ri in range(n_health):
                is_error = random.random() < args.health_error_rate
                ts = now - (n_health - ri) * args.health_interval + random.uniform(-5, 5)
                if first_epoch is None or ts < first_epoch:
                    first_epoch = ts
                result_batch.append(_health(model_key, pname, ts, is_error))
                if not is_error:
                    total_success += 1
                total_tests += 1

            total_rows += total_tests
            uptime = round(total_success / max(total_tests, 1) * 100, 1)
            status = (
                "online" if uptime > 80 else
                "degraded" if uptime > 50 else
                "error"
            )

            state_batch.append((
                model_key, status, None, uptime, total_tests, total_success,
                first_epoch, round(50 + random.random() * 48, 1), _trends(), now,
            ))

            if len(result_batch) >= FLUSH:
                conn.executemany(RESULT_INSERT_SQL, result_batch)
                result_batch.clear()
                conn.execute("COMMIT")
                conn.execute("BEGIN")
                model_idx = pi * args.models_per + mj + 1
                print(f"  {total_rows:,} rows... ({model_idx}/{total_models} models)")

        if result_batch:
            conn.executemany(RESULT_INSERT_SQL, result_batch)
            result_batch.clear()

    print("Inserting model_state...")
    conn.executemany(
        "INSERT OR IGNORE INTO model_state "
        "(model_key, status, degraded_source, uptime_pct, total_tests, total_success, "
        "first_ts_epoch, reliability_score, trends_json, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        state_batch,
    )

    conn.execute("COMMIT")

    count = conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0]
    ms_count = conn.execute("SELECT COUNT(*) FROM model_state").fetchone()[0]
    p_count = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
    db_size_mb = db_file.stat().st_size / 1024 / 1024

    conn.close()

    yaml_path = config_dir / MODELS_YAML_NAME
    with open(yaml_path, "w", encoding="utf-8") as f:
        f.write("# Auto-generated scale test config\n")
        # Dump the exact mapping that passed validate_documents, so the file a
        # deployment reads is the validated document, not a second rendering.
        yaml.safe_dump(models_cfg, f, sort_keys=False)

    yaml_size_kb = yaml_path.stat().st_size / 1024

    app_dst = config_dir / APP_YAML_NAME
    with open(app_dst, "w", encoding="utf-8") as dst:
        dst.write(f"# Auto-generated - {total_models} models, stagger disabled\n")
        yaml.safe_dump(app_cfg, dst, sort_keys=False)
    app_size_kb = app_dst.stat().st_size / 1024

    favicon_dir = data_dir / "favicons"
    favicon_dir.mkdir(parents=True, exist_ok=True)
    print("Generating placeholder favicons...")
    if not _has_pil:
        print("  Warning: Pillow not installed, generating SVG placeholders instead")
    if _has_pil:
        import colorsys

        from PIL import Image, ImageDraw, ImageFont

    for pi in range(args.providers):
        pname = PROVIDER_NAMES[pi] if pi < len(PROVIDER_NAMES) else f"Provider{pi}"
        slug = pname.replace(" ", "_")
        if _has_pil:
            img = Image.new("RGBA", (48, 48), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            hue = (pi * 137) % 360
            r, g, b = colorsys.hsv_to_rgb(hue / 360, 0.6, 0.85)
            fill = (int(r * 255), int(g * 255), int(b * 255))
            draw.ellipse([4, 4, 44, 44], fill=fill)
            letter = pname[0].upper()
            try:
                font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 26)
            except OSError:
                try:
                    font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 26)
                except OSError:
                    font = ImageFont.load_default()
            bbox = draw.textbbox((0, 0), letter, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            draw.text((24 - tw / 2, 24 - th / 2 - bbox[1]), letter, fill=(255, 255, 255), font=font)
            img.save(favicon_dir / f"{slug}.png", "PNG")
        else:
            hue = (pi * 137) % 360
            svg = (
                f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">'
                f'<circle cx="24" cy="24" r="20" fill="hsl({hue},60%,85%)"/>'
                f'<text x="24" y="24" text-anchor="middle" dominant-baseline="central"'
                f' font-family="sans-serif" font-weight="bold" font-size="26" fill="white">'
                f'{pname[0]}</text></svg>'
            )
            with open(favicon_dir / f"{slug}.svg", "w") as f:
                f.write(svg)

    print()
    print("Done!")
    print(f"  Database:    {db_file} ({db_size_mb:.1f} MB)")
    print(f"  Models YAML: {yaml_path} ({yaml_size_kb:.0f} KB)")
    print(f"  App YAML:    {app_dst} ({app_size_kb:.0f} KB)")
    print(f"  Favicons:    {favicon_dir} ({args.providers} files)")
    print(f"  Providers:   {p_count}")
    print(f"  Models:      {ms_count:,}")
    print(f"  Results:     {count:,}")
    print()
    print("To use:")
    print(f"  MW_DB_NAME={DB_NAME} MW_DATA_DIR={data_dir} \\")
    print(f"  MW_MODELS_YAML={yaml_path} MW_APP_YAML={app_dst} \\")
    print("  MW_SCALE_TEST_KEY=dummy MW_DISABLE_TESTS=1 \\")
    print("  uvicorn backend.main:app --host 0.0.0.0 --port 8080 --reload --reload-dir backend")
    return 0


if __name__ == "__main__":
    sys.exit(main())
