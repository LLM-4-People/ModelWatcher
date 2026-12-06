"""YAML config loading, env var resolution, hot-reload, and config watcher."""

import asyncio
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import yaml

import backend.state as st
from backend.config_validation import (
    TIME_RANGE_DEFAULT_FLAGS,
    TIME_RANGE_MAX_KEY,
    normalize_audit_suites,
    parse_duration,
    validate_app_config,
    validate_audits_config,
    validate_documents,
    validate_models_config,
)
from backend.models import build_model_registry
from backend.security import safe_url, single_line
from backend.state import (
    CONFIG_DIR,
    Change,
    app_cfg,
    apply_log_level,
    awatch,
    c,
    ensure_scheme,
    log,
    log_error,
    model_cache,
    model_registry,
    models_cfg,
)
from backend.websocket import ws_mgr

_ENV_VAR_RE = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')

# The one sentence and the one writer for the dangerous empty WebSocket
# allowlist. ``main._startup`` and every hot-reload apply call
# ``warn_if_ws_origins_empty`` so the diagnostic cannot drift between paths.
WS_ORIGINS_EMPTY_WARNING = (
    "allowed_ws_origins is empty - all WebSocket origins accepted"
)


def warn_if_ws_origins_empty(allowed) -> bool:
    """Log the shared warning when *allowed* accepts every WebSocket origin."""
    if allowed:
        return False
    log.warning(WS_ORIGINS_EMPTY_WARNING)
    return True


def _resolve_env_vars(obj, *, file: str = "config", path: str = ""):
    """Recursively resolve ``${VAR}`` references from the environment.

    An unset variable is left as the literal placeholder (the provider will
    reject it) and reported once per variable and field. The warning names the
    variable and the field, never the value: a resolved secret must not enter a
    log line, and the placeholder itself is safe to echo. ``file``/``path`` are
    supplied by ``_load_yaml``; direct callers get a generic label.
    """
    if isinstance(obj, str):
        seen: set[str] = set()

        def _replace(match):
            var = match.group(1)
            value = os.environ.get(var)
            if value is not None:
                return value
            if var not in seen:
                seen.add(var)
                field = single_line(path or "<root>", 200)
                log.warning(
                    "Unresolved environment variable ${%s} in %s at %s - "
                    "keeping the literal placeholder",
                    var, single_line(file, 200), field,
                )
            return match.group(0)

        return _ENV_VAR_RE.sub(_replace, obj)
    if isinstance(obj, dict):
        return {
            key: _resolve_env_vars(
                value,
                file=file,
                path=f"{path}.{key}" if path else str(key),
            )
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [
            _resolve_env_vars(value, file=file, path=f"{path}[{index}]")
            for index, value in enumerate(obj)
        ]
    return obj


_CONFIG_ENV = {"models.yaml": "MW_MODELS_YAML", "app.yaml": "MW_APP_YAML", "audits.yaml": "MW_AUDITS_YAML"}


def _config_path(name: str) -> Path:
    """Resolved path for a config file: the env override wins over CONFIG_DIR."""
    env_name = os.environ.get(_CONFIG_ENV.get(name, ""))
    return CONFIG_DIR / env_name if env_name else CONFIG_DIR / name


def _load_yaml(name: str, *, required: bool = True) -> object:
    """Load a YAML config file with env var resolution.

    A missing file raises ``FileNotFoundError`` - the only signal an optional
    caller may treat as "absent". A present file that does not parse raises
    ``ValueError`` naming the file and its resolved path, the same fail-fast
    contract the validators use. The root is returned as loaded (only an empty
    document becomes ``{}``), so a falsy non-mapping root reaches the validator
    that names it instead of being mistaken for an empty file.
    """
    p = _config_path(name)
    if not p.exists():
        if os.environ.get(_CONFIG_ENV.get(name, "")):
            raise FileNotFoundError(f"Env override for {name} not found: {p}")
        if not required:
            return {}
        raise FileNotFoundError(f"Required config file not found: {p}")
    try:
        with open(p) as f:
            data = yaml.safe_load(f)
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise ValueError(f"{name}: failed to parse {p}: {e}") from e
    # Only an empty document (``None``) means "no content". A falsy root such
    # as ``false``, ``0``, ``[]``, or ``""`` is a malformed document: the
    # validator rejects it with the same ``root must be a mapping`` error a
    # non-empty wrong-typed root gets. The old ``or {}`` turned every falsy
    # root into an empty document, silently disabling the file (for the
    # optional audits.yaml, auditing simply stopped).
    if data is None:
        data = {}
    return _resolve_env_vars(data, file=name)


# Historical private names: the test suite imports these from ``backend.config``.
# They are aliases, not wrappers, so each validator has exactly one owner.
_validate_config = validate_app_config
_validate_models_cfg = validate_models_config
_validate_audits_cfg = validate_audits_config


def _audits_error_with_path(exc: ValueError, audits_path) -> ValueError:
    """Name the resolved audits.yaml path unless the error already carries it.

    ``validate_audits_config`` names the document but not the file this process
    loaded (``MW_AUDITS_YAML`` may move it). Every other validator names its own
    document, so only the ``audits.yaml:`` prefix is rewritten.
    """
    if str(exc).startswith("audits.yaml:") and str(audits_path) not in str(exc):
        return ValueError(f"{audits_path}: {exc}")
    return exc


def _check_cold_store_cap(app_cfg: dict, cold_store_max_rows: int | None) -> None:
    """Refuse a reload whose live fold cap cannot hold the stored chunks.

    The live encode cap is ``metrics.cold_fold_max_rows * (1 + testing.max_retries)``
    (``coldstore.decoded_limits()``; ``cold_db._fold_group`` refuses a group above
    it). A reduction below the largest stored chunk's ``row_count`` would make the
    next fold of a comparable period refuse and back off forever, so a hot reload
    is rejected before any mutation. Reads stay safe either way: a chunk carries
    the ``decode_row_cap`` it was written under, and ``coldstore.chunk_limits()``
    honours the larger of that and the live value.

    ``cold_store_max_rows`` is supplied by the watcher from
    ``db.max_cold_chunk_row_count()``; ``None`` skips the guard, which is the
    startup path (the database is not open at module import or lifespan step 2)
    and the path a failed store read takes.
    """
    if cold_store_max_rows is None:
        return
    max_rows = app_cfg["metrics"]["cold_fold_max_rows"]
    retries = app_cfg["testing"]["max_retries"]
    live_cap = max_rows * (1 + retries)
    if live_cap >= cold_store_max_rows:
        return
    raise ValueError(
        f"app.yaml: metrics.cold_fold_max_rows ({max_rows}) x "
        f"(1 + testing.max_retries ({retries})) = {live_cap} live fold "
        f"row(s) is below the largest stored cold chunk "
        f"({cold_store_max_rows} rows); the next fold of a comparable period "
        "would refuse and back off forever. Raise "
        "metrics.cold_fold_max_rows or testing.max_retries, or keep the "
        "current value."
    )


def _check_cold_period_startup_only(app_cfg: dict) -> None:
    """Refuse a reload that changes the cold chunk period.

    ``cold_chunks`` identity is ``(kind, model_key, test_type, period_start)``
    and ``period_seconds`` is not in the key, so rows folded under two periods
    cannot share one store: a new sub-period can share an existing chunk's
    start, and the merge would write rows outside that chunk's period and
    delete the raw rows in the same transaction, leaving a chunk every decode
    refuses (permanently when ``retention_days: null`` never prunes it). The
    running period therefore never changes. It is fixed for the process
    lifetime, the startup check compares it with the durable store, and a
    restart is the only hand-off. This also removes the read-then-apply race a
    stored-period guard would have against a fold that is already in flight: a
    fold always commits the period the process booted with.
    """
    current = getattr(st.c, "cold_chunk_period_seconds", None)
    if current is None:
        return
    period = app_cfg["metrics"]["cold_chunk_period_seconds"]
    if period == current:
        return
    raise ValueError(
        f"app.yaml: metrics.cold_chunk_period_seconds ({period}s) differs from "
        f"the running period ({current}s); the chunk period is part of the "
        "stored chunk identity and is fixed for the process lifetime. Restart "
        "the service to apply it; with stored chunks, a different period also "
        "requires restoring the previous period or rebuilding the cold tier"
    )


def reload_config(log_changes: bool = False, *,
                  cold_store_max_rows: int | None = None) -> dict:
    """Load YAML config, validate, populate the runtime namespace, and rebuild the registry.

    Every document and cross-document check runs before the first mutation;
    a rejected reload leaves ``c``, ``app_cfg``, ``models_cfg`` and the registry untouched.

    ``cold_store_max_rows`` is the largest ``cold_chunks.row_count`` on disk
    (``db.max_cold_chunk_row_count()``), read by the watcher so a candidate cap
    below it is refused; startup passes nothing (see ``_check_cold_store_cap``).

    Returns a dict with added/removed model keys, provider names, and reset_epoch keys
    for apply_db_changes() to sync SQLite and dispatch notifications. Mutates app_cfg,
    models_cfg, and model_registry in place so all holders see the update.
    """

    new_app_cfg = _load_yaml("app.yaml")
    new_models_cfg = _load_yaml("models.yaml")

    # audits.yaml is optional: only FileNotFoundError selects "audits disabled".
    # Load it before validation so a broken file raises with no partial c.
    audits_path = _config_path("audits.yaml")
    try:
        audits_doc = _load_yaml("audits.yaml", required=False)
    except FileNotFoundError:
        audits_doc = {}

    # One shared validation sequence, before any mutation (the preflight runs it too).
    try:
        audits_cfg = validate_documents(new_app_cfg, new_models_cfg, audits_doc,
                                        console_log_levels=st.CONSOLE_LOG_LEVELS)
    except ValueError as e:
        raise _audits_error_with_path(e, audits_path) from e
    # The documents are valid; this cross-check is against the durable store,
    # so it stays here (after validation, before the first mutation) and is not
    # part of the pure validator sequence the deploy preflight can run.
    _check_cold_store_cap(new_app_cfg, cold_store_max_rows)
    _check_cold_period_startup_only(new_app_cfg)
    new_audit_enabled = audits_cfg["enabled"] if audits_cfg else False
    new_audit_interval = audits_cfg["interval"] if audits_cfg else None
    new_audit_suites = normalize_audit_suites(audits_cfg.get("suites") or {}) if audits_cfg else {}

    # Scan reset_epoch directives before in-memory config is updated.
    # Side effects (epoch reset, YAML rewrite) happen in apply_db_changes()
    # which runs at both startup and hot-reload.
    reset_keys: set[str] = set()
    for provider in new_models_cfg["providers"]:
        p_name = provider["name"]
        if provider.pop("reset_epoch", None) is True:
            for m in provider["models"]:
                reset_keys.add(f"{p_name}::{m['id']}")
        for m in provider["models"]:
            if m.pop("reset_epoch", None) is True:
                reset_keys.add(f"{p_name}::{m['id']}")

    # static_url_prefix is a startup-only fact: the asset routes and the
    # StaticFiles mount are registered from the value present at import time
    # (backend/main.py), so a reload cannot repoint them. Rewrite the candidate
    # document to the applied value before app_cfg is replaced, otherwise the
    # in-memory doc would advertise a prefix that c (and the router) refuses.
    new_prefix = new_app_cfg["app"]["static_url_prefix"]
    current_prefix = getattr(c, "static_url_prefix", None)
    if current_prefix is not None and new_prefix != current_prefix:
        log.warning(
            "app.static_url_prefix changed to %r but the routes and static mount "
            "are fixed at import time - restart required; keeping %r",
            new_prefix, current_prefix,
        )
        new_app_cfg["app"]["static_url_prefix"] = current_prefix

    # Snapshot current values for change detection
    old_c = {k: v for k, v in c.__dict__.items() if not k.startswith("_")} if log_changes else None
    old_recent_history_seconds = getattr(c, 'recent_history_seconds', None)
    # The cap is derived from three inputs (window, health interval, benchmark
    # interval), so the previous computed cap - not the window alone - decides
    # whether a reload must trim loaded entries.
    old_history_cap = (
        st.history_cap(c.recent_history_seconds, c.health_interval,
                       c.benchmark_interval, c.health_enabled)
        if old_recent_history_seconds is not None else None
    )
    # Every input that decides a cached score answer: the thresholds and the
    # weight maps/weights. Captured before the mutation below.
    old_score_config = (
        getattr(c, "color_thresholds", None),
        getattr(c, "scores_consistency_weights", None),
        getattr(c, "scores_speed_weights", None),
        getattr(c, "scores_reliability_avail_weight", None),
        getattr(c, "scores_reliability_quality_weight", None),
    )
    old_model_ids = {e["id"] for e in model_registry} if model_registry else set()
    old_model_names = {e["id"]: e["name"] for e in model_registry} if model_registry else {}
    old_provider_names = {e.get("name") for e in models_cfg.get("providers", [])} if models_cfg else set()

    # Normalize every candidate URL on ``new_models_cfg`` before the first
    # mutation. ``ensure_scheme`` accepts strings only, and a value that fails
    # here used to leave ``app_cfg``/``models_cfg`` replaced while ``c`` and the
    # registry still described the previous document. Every URL field is
    # validated absolute first (provider ``api_url`` included), so each arm is
    # an identity today; they stay as runtime defense-in-depth so a future
    # grammar relaxation cannot silently skip normalization on the candidate.
    for provider in new_models_cfg.get("providers", []):
        raw_url = provider.get("api_url", "")
        normalized = ensure_scheme(raw_url)
        if normalized != raw_url:
            provider["api_url"] = normalized
            if log_changes:
                log.info("Normalized provider URL: %s → %s", safe_url(raw_url), safe_url(normalized))
        # The optional URLs are validated absolute, so these arms are identity
        # today; they stay so a future grammar relaxation cannot silently skip
        # normalization on the candidate.
        raw_purl = provider.get("provider_url")
        if raw_purl:
            normalized_purl = ensure_scheme(raw_purl)
            if normalized_purl != raw_purl:
                provider["provider_url"] = normalized_purl
                if log_changes:
                    log.info("Normalized provider_url: %s → %s", safe_url(raw_purl), safe_url(normalized_purl))
        for m in provider.get("models", []):
            raw_murl = m.get("api_url")
            if raw_murl:
                normalized_murl = ensure_scheme(raw_murl)
                if normalized_murl != raw_murl:
                    m["api_url"] = normalized_murl
                    if log_changes:
                        log.info("Normalized model %s api_url: %s → %s", m.get("id", "?"), safe_url(raw_murl), safe_url(normalized_murl))

    app_cfg.clear()
    app_cfg.update(new_app_cfg)
    models_cfg.clear()
    models_cfg.update(new_models_cfg)

    # Apply app.yaml values to the runtime config namespace - no fallbacks; YAML is the sole source of truth
    app_section = new_app_cfg["app"]
    testing = new_app_cfg["testing"]
    benchmark = testing["benchmark"]
    health = testing["health_check"]
    metrics_cfg = new_app_cfg["metrics"]
    stalls = new_app_cfg["stalls"]
    server = new_app_cfg["server"]
    ws = new_app_cfg["websocket"]

    c.static_url_prefix = app_section["static_url_prefix"]
    c.app_name = app_section["name"]
    c.app_description = app_section["description"]
    c.debug = app_section["debug"]
    c.site_url = app_section["site_url"]
    c.vapid_email = app_section["vapid_email"]
    c.log_level = app_section["log_level"].lower()
    apply_log_level(c.log_level)

    # Shared testing settings
    c.max_retries = testing["max_retries"]
    c.initial_delay = testing["initial_delay"]
    c.retry_delay = testing["retry_delay"]
    c.stream_activity_timeout = testing["stream_activity_timeout"]
    c.test_timeout = testing["timeout"]
    c.max_event_bytes = testing["max_event_bytes"]
    c.max_stream_bytes = testing["max_stream_bytes"]
    c.max_concurrent_tests = testing["max_concurrent_tests"]

    # Benchmark settings
    c.benchmark_interval = benchmark["interval"]
    c.benchmark_target_tokens = benchmark["target_total_tokens"]
    c.benchmark_min_tokens = benchmark["min_tokens"]
    c.benchmark_min_chunks = benchmark["min_chunks"]
    c.anthropic_thinking_budget = benchmark.get("anthropic_thinking_budget")
    c.benchmark_prompt_suffix = benchmark["prompts"]["suffix"]
    c.benchmark_stagger = benchmark["stagger"]

    # Health check settings
    c.health_enabled = health["enabled"]
    c.health_interval = health["interval"]
    c.health_max_tokens = health["max_tokens"]
    c.health_prompts = health["prompts"]

    # Audit settings - from audits.yaml, loaded and validated before any
    # mutation above (a present-but-invalid file already raised).
    c.audit_enabled = new_audit_enabled
    c.audit_interval = new_audit_interval
    c.audit_suites = new_audit_suites

    # Probe settings - from testing.probe
    probe_cfg = testing["probe"]
    c.probe_enabled = probe_cfg["enabled"]
    c.probe_interval = probe_cfg["interval"]
    c.probe_retry_backoff = probe_cfg["retry_backoff"]
    c.probe_max_tokens = probe_cfg["max_tokens"]

    # Days to keep a live model's raw rows; None keeps every row forever (no
    # time-based purge, so storage grows without a time bound).
    c.retention_days = metrics_cfg["retention_days"]
    # Days to keep an archived model's rows; None keeps them forever.
    c.archived_retention_days = metrics_cfg["archived_retention_days"]
    # Registry omissions are not retention: ``False`` (the shipped default)
    # keeps every row for a model missing from models.yaml and prunes only the
    # provider metadata cache.
    c.purge_removed_models = metrics_cfg["purge_removed_models"]
    # Cold tier: raw window, period/chunk sizing, decode bounds, and cache
    # budget. ``cold_fold_max_rows`` is mirrored because coldstore derives its
    # hard decode row/byte caps from it, not only because the validator proves
    # the nominal period fits it.
    c.raw_detail_window_seconds = metrics_cfg["raw_detail_window_seconds"]
    c.cold_chunk_period_seconds = metrics_cfg["cold_chunk_period_seconds"]
    c.cold_fold_max_rows = metrics_cfg["cold_fold_max_rows"]
    c.cold_fold_batch_chunks = metrics_cfg["cold_fold_batch_chunks"]
    c.cold_codec = metrics_cfg["cold_codec"]
    c.cold_codec_level = metrics_cfg["cold_codec_level"]
    c.cold_cache_mb = metrics_cfg["cold_cache_mb"]
    c.uptime_window = metrics_cfg["uptime_window"]
    rh_cfg = metrics_cfg["recent_history"]
    c.recent_history_seconds = parse_duration(rh_cfg)
    # ``metrics.recent_history_max_records`` and
    # ``metrics.recent_history_memory_budget_mb`` stay document-owned: the
    # validator enforces both at load and nothing reads them at runtime. A
    # ``c.*`` mirror would be a dead field (R8-09), so none is assigned.
    if c.recent_history_seconds < c.uptime_window:
        log.warning("recent_history (%ds) < uptime_window (%ds) - uptime may be inaccurate for early data",
                     c.recent_history_seconds, c.uptime_window)
    c.history_query_limit = metrics_cfg["history_query_limit"]
    c.provider_fetch_ttl = metrics_cfg["provider_fetch_ttl"]
    c.cleanup_interval = metrics_cfg["cleanup_interval"]
    # 0 disables reclamation; otherwise this is both the freelist trigger and
    # the per-pass bound (see backend.db.maintain_storage).
    c.vacuum_freelist_pct = metrics_cfg["vacuum_freelist_pct"]
    c.write_batch_interval = metrics_cfg["write_batch_interval"]
    c.write_batch_max_buffer = metrics_cfg["write_batch_max_buffer"]
    c.write_batch_max_pending = metrics_cfg["write_batch_max_pending"]
    c.min_data_points_score = metrics_cfg["min_data_points_score"]
    c.min_data_points_trend = metrics_cfg["min_data_points_trend"]

    c.stall_visible_ms = stalls["visible_threshold_ms"]
    c.stall_hiccup_ms = stalls["hiccup_threshold_ms"]
    c.hiccup_multiplier = stalls["hiccup_multiplier"]
    c.batching_log_threshold = stalls["batching_log_threshold"]

    auto_archive_cfg = new_app_cfg["auto_archive"]
    c.auto_archive_enabled = auto_archive_cfg["enabled"]
    # Archiving preserves history unless ``auto_archive.prune_failures`` opts
    # into deleting the trailing failures after the last success.
    c.auto_archive_prune_failures = auto_archive_cfg["prune_failures"]
    c.auto_archive_offline_duration = parse_duration(auto_archive_cfg["offline_duration"])
    recheck = auto_archive_cfg["recheck_interval"]
    c.auto_archive_recheck_interval = None if recheck is None else parse_duration(recheck)

    c.max_connections = server["max_connections"]
    c.http_connect_timeout = server["http_connect_timeout"]
    c.http_pool_max = server["http_pool_max"]

    c.allowed_ws_origins = set(ws["allowed_origins"])
    c.ws_send_timeout = ws["send_timeout_seconds"]
    # WebSocket admission caps. They are separate from server.max_connections
    # (the in-flight HTTP cap) because an idle socket costs ~31 KB of RSS that
    # the HTTP count cannot see; the WS manager consumes them in its next block.
    c.ws_max_connections = ws["max_connections"]
    c.ws_max_connections_per_ip = ws["max_connections_per_ip"]

    notif = new_app_cfg["notifications"]
    c.notif_enabled = notif["enabled"]
    c.notif_webhook_timeout = notif["webhook_timeout"]
    c.notif_push_ttl = notif["push_ttl"]
    notif_events = notif["events"]
    c.notif_events = {
        "offline": notif_events["offline"],
        "recovered": notif_events["recovered"],
        "degraded": notif_events["degraded"],
        "degraded_tps": notif_events["degraded_tps"],
        "degraded_ttft": notif_events["degraded_ttft"],
        "recovered_tps": notif_events["recovered_tps"],
        "recovered_ttft": notif_events["recovered_ttft"],
        "provider_changed": notif_events["provider_changed"],
        "model_changed": notif_events["model_changed"],
    }
    c.notif_degraded_tps_tier = notif["degraded_tps_tier"]
    c.notif_degraded_ttft_tier = notif["degraded_ttft_tier"]
    c.notif_metric_cooldown_seconds = notif["metric_cooldown_seconds"]
    c.notif_cooldown_max_entries = notif["cooldown_max_entries"]
    c.notif_status_cooldown_seconds = notif["status_cooldown_seconds"]
    in_app = notif["in_app"]
    c.notif_in_app_enabled = in_app["enabled"]
    c.notif_in_app_toast_ms = in_app["toast_duration_ms"]
    c.notif_in_app_history_size = in_app["history_size"]
    c.notif_in_app_retention_days = in_app["retention_days"]
    c.notif_in_app_api_response_cap = in_app["api_response_cap"]
    push_limits = notif["push"]
    c.notif_push_max_per_client = push_limits["max_per_client"]
    c.notif_push_max_per_source = push_limits["max_per_source"]
    c.notif_push_max_total = push_limits["max_total"]
    c.notif_push_retention_days = push_limits["retention_days"]
    c.notif_push_dispatch_concurrency = push_limits["dispatch_concurrency"]
    c.notif_push_dispatch_timeout = push_limits["dispatch_timeout"]
    rate_limits = notif["rate_limits"]
    c.notif_rate_limit_prefs = rate_limits["prefs_per_minute"]
    c.notif_rate_limit_push_test = rate_limits["push_test_per_minute"]
    c.notif_rate_limit_subscribe = rate_limits["subscribe_per_minute"]
    c.notif_rate_limit_validate = rate_limits["validate_per_minute"]
    c.notif_rate_limit_client_error = rate_limits["client_error_per_minute"]
    c.notif_webhooks = notif["webhooks"]

    c.color_thresholds = new_app_cfg["color_thresholds"]

    # Composite scores config (required - validated by validate_app_config)
    scores = new_app_cfg["scores"]
    consistency = scores["consistency"]
    c.scores_consistency_weights = consistency["weights"]
    speed = scores["speed"]
    c.scores_speed_weights = speed["weights"]
    reliability = scores["reliability"]
    c.scores_reliability_avail_weight = reliability["availability_weight"]
    c.scores_reliability_quality_weight = reliability["quality_weight"]

    # Time ranges for modal chart views - auto-compute seconds from key.
    # The four default flags are resolved into one map (and dropped from the
    # per-entry payload) so the frontend has a single source for its initial
    # chart/history range instead of hardcoded key literals.
    raw_ranges = new_app_cfg["time_ranges"]
    default_flags = set(TIME_RANGE_DEFAULT_FLAGS.values())
    c.time_ranges = []
    for r in raw_ranges:
        entry = {k: v for k, v in r.items() if k not in default_flags}
        if entry["key"] == TIME_RANGE_MAX_KEY:
            entry["seconds"] = None
        elif 'seconds' not in entry or entry.get('seconds') is None:
            entry['seconds'] = parse_duration(entry['key'], raise_on_invalid=False)
        c.time_ranges.append(entry)
    c.time_range_defaults = {
        slot: next(r["key"] for r in raw_ranges if r.get(flag) is True)
        for slot, flag in TIME_RANGE_DEFAULT_FLAGS.items()
    }

    model_registry.clear()
    model_registry.extend(build_model_registry())
    from backend.models import _rebuild_registry_index
    _rebuild_registry_index()
    st.invalidate_providers_cache()
    st.invalidate_metrics_cache()
    st.invalidate_model_info_response_cache()

    # Apply new concurrency limits in place. Replacing the scheduler's gates
    # would hand a fresh, full permit set to later acquires while tests still
    # hold permits, briefly oversubscribing the configured limit. A reload is
    # also the operator's explicit re-evaluate action, so drop any no-progress
    # dispatch backoff: the edit may be the fix.
    import backend.scheduler as _sched
    _sched.apply_concurrency_limits()
    _sched.apply_batcher_limits()
    _sched.reset_dispatch_backoff()
    st.reset_http_client()

    new_model_ids = {e["id"] for e in model_registry}
    added = new_model_ids - old_model_ids

    # Detect removed models for cache cleanup + notifications. Two sources:
    #  - registry diff (old_model_ids - new_model_ids): catches ALL removals,
    #    including models removed between server runs (model_cache is empty at
    #    startup, so cache-only detection would miss them and leave orphaned
    #    SQLite data that resurfaces with old stats if the model is re-added).
    #  - cache sweep: defensively catches leftover model_cache entries if a
    #    prior reload crashed after rebuilding the registry but before popping.
    stale = (old_model_ids - new_model_ids) | {k for k in model_cache if k not in new_model_ids}
    if stale:
        # Stop any scheduled exact adoption repair for a model that is no
        # longer served; its task identity/generation guard is the correctness
        # boundary, this is prompt cleanup.
        from backend import db as _db_cancel
        _db_cancel.cancel_adoption_repairs(stale)
        for k in stale:
            model_cache.pop(k, None)  # no-op if not in cache
        st.update_healthy_model_count()
        st.invalidate_metrics_cache()
        st.invalidate_providers_cache()
        st.invalidate_model_info_response_cache()
        if log_changes or not old_model_ids:
            log.info("Cleaned up metrics for removed models: %s", stale)

    # A score-config change (color thresholds or score weights) and a
    # retention-window change both invalidate answers computed from the old
    # settings; the helper owns every entry refresh and the one
    # collection-cache invalidation. It is synchronous and in-memory only - the
    # durable cache write belongs to the async post-apply path, which can flush
    # the write batcher and await the db-owned executor first.
    #
    # Capture the deletion epoch with the map collection: a delete that commits
    # after this point invalidates the maps, and ``persist_trends`` refuses the
    # captured-epoch write rather than overwriting the delete's clear.
    from backend import db as _db
    analysis_epoch = _db.history_purge_generation()
    trends_map, reliability_map, history_refill = _refresh_cached_analysis(
        old_score_config, old_recent_history_seconds, old_history_cap
    )

    if log_changes:
        parts = []
        if added:
            parts.append(f"+models: {added}")
        if stale:
            parts.append(f"-models: {stale}")
        # Report the WebSocket allowlist as a cardinality transition, never a
        # value dump (the set can be long). It stays in _SKIP_DIFF for the
        # generic loop, but this dedicated line is the change log: a reload to
        # [] must not read as "no runtime changes".
        old_origins = old_c.get("allowed_ws_origins")
        new_origins = c.allowed_ws_origins
        if old_origins != new_origins:
            parts.append(
                f"allowed_ws_origins: {len(old_origins or ())} → "
                f"{len(new_origins or ())} origins"
                + (" (all origins accepted)" if not new_origins else "")
            )
        # Diff all c attributes for changed values
        _SKIP_DIFF = {"notif_events", "notif_webhooks", "allowed_ws_origins", "color_thresholds",
                      "benchmark_prompt_suffix", "health_prompts"}
        for k, new_v in c.__dict__.items():
            if k.startswith("_") or k in _SKIP_DIFF:
                continue
            old_v = old_c.get(k)
            try:
                changed = old_v != new_v
            except TypeError:
                continue
            if changed:
                parts.append(f"{k}: {old_v} → {new_v}")
        if parts:
            log.info("Config reloaded: %s", ", ".join(parts))
        else:
            log.info("Config reloaded: no runtime changes")
        # Every watcher apply that leaves the allowlist empty carries the one
        # diagnostic for that dangerous state, including an edit from a
        # non-empty set to []. Gated to the hot-reload path: startup already
        # owns its warning in ``main._startup`` and must not log it twice.
        warn_if_ws_origins_empty(c.allowed_ws_origins)

    current_provider_names = {e.get("name") for e in models_cfg.get("providers", [])}
    return {"added": list(added), "removed": list(stale), "old_provider_names": old_provider_names, "current_provider_names": current_provider_names, "old_model_names": old_model_names, "reset_keys": reset_keys, "trends": trends_map, "reliability": reliability_map, "history_refill": history_refill, "analysis_epoch": analysis_epoch}


def _analysis_maps() -> tuple[dict[str, str | None], dict[str, float | None]]:
    """Serialize every cached entry's current analysis into the durable maps.

    The one per-entry collection shared by the synchronous refresh and the
    asynchronous refill, so the two reload phases cannot disagree about what a
    trend or reliability value is. A missing map or score is an explicit
    ``None`` (a clear), never an omitted key: omission can only preserve a
    stale durable value.
    """
    from backend.db import _serialize_trends

    trends_map: dict[str, str | None] = {}
    reliability_map: dict[str, float | None] = {}
    for model_key, entry in list(model_cache.items()):
        # The stored columns have exactly one owner. A fully purged model (no
        # first start, recent rows, or last result) is an explicit None so
        # persist_trends writes NULL and cannot preserve a stale map. A
        # retained cold-only model can have an empty RAM window by design;
        # omitting its key preserves the still-valid durable map/score instead
        # of clearing it. The serializer already rejects a non-object value.
        if not st.entry_has_retained_rows(entry):
            trends_map[model_key] = None
            reliability_map[model_key] = None
            continue
        trends = entry.get("trends")
        if trends:
            trends_map[model_key] = _serialize_trends(trends)
        score = entry.get("reliability_score")
        if score is not None:
            reliability_map[model_key] = score
    return trends_map, reliability_map


def _refresh_cached_analysis(
    old_score_config: tuple, old_recent_history_seconds, old_history_cap
) -> tuple[dict[str, str], dict[str, float], bool]:
    """Refresh cached scores after a score-config or retention-window change.

    ``reload_config()`` calls this once, after the new document is applied.
    Both branches share ``stats.refresh_entry_analysis`` (the one per-entry
    owner); this function only owns the retention trim and the single
    collection-cache invalidation, and **returns** the refreshed maps so the
    caller can persist them asynchronously. A reload that changes neither
    input touches no memo, and an invalid document never reaches here because
    validation runs before any mutation.

    The third result says whether the in-memory window must be refilled after
    the durable flush: only a *raise* of ``recent_history`` or of the computed
    cap can have left chunk-only rows out, while a shrink is complete after the
    trim above. ``_persist_reload_analysis`` owns that refill.

    It must stay synchronous and store-free: ``config_watcher`` calls
    ``reload_config()`` on the event-loop thread, and a durable write here
    acquired ``db._write_lock`` on that thread - blocking HTTP, WebSocket, and
    liveness for the length of an unrelated commit. The durable half is
    ``_persist_reload_analysis()`` in the async post-apply path, which flushes
    the write batcher first and then awaits ``db.run_write``.
    """
    now = time.time()
    old_thresholds, old_consistency, old_speed, old_avail, old_quality = old_score_config
    score_config_changed = (
        c.color_thresholds != old_thresholds
        or c.scores_consistency_weights != old_consistency
        or c.scores_speed_weights != old_speed
        or c.scores_reliability_avail_weight != old_avail
        or c.scores_reliability_quality_weight != old_quality
    )
    history_window_changed = c.recent_history_seconds != old_recent_history_seconds
    # Compute the cap unconditionally: a changed health/benchmark interval (or a
    # lowered ceiling) changes it without changing the window, and those entries
    # must be trimmed too. ``state.history_cap`` is the formula's owner;
    # ``db._effective_history_cap()`` is the same call for the write path.
    cap = st.history_cap(c.recent_history_seconds, c.health_interval,
                         c.benchmark_interval, c.health_enabled)
    history_cap_changed = cap != old_history_cap
    # A first load has no old value; only a real raise of a running window can
    # leave the live list shorter than the durable projection.
    history_refill = bool(
        (history_window_changed
         and old_recent_history_seconds is not None
         and c.recent_history_seconds > old_recent_history_seconds)
        or (history_cap_changed
            and old_history_cap is not None
            and cap > old_history_cap)
    )
    if not (score_config_changed or history_window_changed or history_cap_changed) or not model_cache:
        return {}, {}, False
    from backend.stats import refresh_entry_analysis

    cutoff = now - c.recent_history_seconds
    for entry in list(model_cache.values()):
        if history_window_changed or history_cap_changed:
            rh = entry.get("recent_history")
            if rh:
                if len(rh) > cap:
                    rh = rh[-cap:]
                if history_window_changed:
                    # Trim records older than the configured window.
                    rh = [r for r in rh
                          if (r.get("ts_epoch") or r.get("_ts_epoch") or 0) >= cutoff]
                entry["recent_history"] = rh
        refresh_entry_analysis(entry)
    st.invalidate_metrics_cache()
    trends_map, reliability_map = _analysis_maps()
    return trends_map, reliability_map, history_refill


def _persist_trends_captured(trends_map: dict[str, str], reliability_map: dict[str, float],
                             captured_epoch: int | None = None) -> Exception | None:
    """Run on the db-owned executor; return the failure instead of raising it.

    ``run_write`` logs and swallows an exception raised by its target. Return
    the exception as the result so the caller can keep the durable store's
    failure classes contained in one context line while a programming error
    still propagates. The write itself is unchanged - this is
    ``db.persist_trends`` behind a capture, not a second implementation.

    ``captured_epoch`` is the deletion epoch observed when the maps were
    collected; ``persist_trends`` refuses the write when a purge committed
    since then.
    """
    from backend.db import persist_trends

    try:
        persist_trends(trends_map, reliability_map,
                       captured_epoch=captured_epoch)
    except Exception as e:
        return e
    return None


async def _refill_one_model(model_key: str, affected: int) -> bool | None:
    """Read and merge one entry's window; ``False`` asks for a retried pass."""
    import backend.db as db

    epoch = db.history_purge_generation()
    try:
        records = await asyncio.to_thread(
            db.load_recent_history_for_model, model_key)
    except (sqlite3.Error, OSError) as e:
        log_error(
            f"Recent-history refill after config reload failed for "
            f"{affected} model(s) - the in-memory window stays trimmed "
            f"and the next reload or startup repairs it: "
            f"{single_line(str(e))}",
            False,
        )
        return None
    with db.cache_history_lock():
        if db.history_purge_generation() != epoch:
            # A delete committed after this model's window was read. Merging
            # it would union rows the purge just removed, and no later filter
            # can take them out again (merge_recent_history is a union). Retry
            # the pass; an earlier model merged before the purge had the same
            # filter applied to its entry, so it cannot resurrect a row.
            return False
        entry = model_cache.get(model_key)
        if entry is not None:
            db.merge_recent_history(entry, records)
    return True


async def _refill_cached_history() -> tuple[dict[str, str], dict[str, float]] | None:
    """Reload every cache entry's recent-history window after a raise.

    A raised ``metrics.recent_history`` (or a raised computed cap) cannot be
    satisfied by trimming: periods folded under the old raw window sit only in
    ``cold_chunks``. The per-model projection owner is
    ``db.load_recent_history_for_model``; read one model, merge it through
    ``db.merge_recent_history`` (dedupe, sort, cap, trim), then release it
    before the next read. Only one model's old and new windows coexist, and the
    fleet-wide snapshot the retired ``load_all_recent_history`` built is never
    live. Recompute the answers that read the cached window afterwards.

    The merge is a union, so a window read before a retention/archive/
    removed-model delete would resurrect a purged row. The deletion epoch is
    captured before each model's read and checked under
    ``db.cache_history_lock()`` - the same lock every deleter holds while it
    filters the cache and bumps the epoch. If it moved, retry the pass once
    from fresh reads; a second change skips the merge entirely (a contained
    cache miss) and the caller persists the synchronous maps. The lock is held
    only for the epoch check and the list mutation, never across SQL or the
    analysis recompute.

    Returns the recomputed durable maps, or ``None`` when the read failed or a
    delete kept moving. The caller keeps and persists the synchronous maps then:
    this is a contained cache failure (the next reload/startup repairs the
    list), not a failed reload. A programming error in the merge/analysis loop
    propagates.
    """
    import backend.db as db
    from backend.stats import refresh_entry_analysis

    affected = len(model_cache)
    merged = False
    for _attempt in range(2):
        retry = False
        # One model at a time: the old window of one entry and its new window
        # are the only records that coexist. The retired fleet snapshot built
        # every new window before merging any entry (720 old + 1,080 new per
        # entry, 1,798 at the first merge) and then held the whole fleet's new
        # records live at once.
        for model_key in list(model_cache):
            outcome = await _refill_one_model(model_key, affected)
            if outcome is None:
                return None
            if not outcome:
                retry = True
                break
        if not retry:
            merged = True
            break
    if not merged:
        log.warning(
            "Recent-history refill skipped for %d model(s): a concurrent "
            "retention/archive purge kept changing the deletion epoch; the "
            "trimmed in-memory window and the persisted analysis stay truthful",
            affected,
        )
        return None
    for model_key, entry in list(model_cache.items()):
        entry["uptime_pct"] = db.calc_uptime_pct(model_key)
        refresh_entry_analysis(entry)
    st.invalidate_metrics_cache()
    return _analysis_maps()


async def _persist_reload_analysis(
    trends_map: dict[str, str], reliability_map: dict[str, float], *,
    refill: bool = False, analysis_epoch: int | None = None,
) -> None:
    """Persist the analysis a reload refreshed, after draining the batcher.

    A buffered pre-reload result snapshot carries the *old* trend map and an
    older ``write_seq``. If it committed after this write it would overwrite
    the reload's analysis (``persist_trends`` updates the row directly and
    does not advance the sequence). Flushing first is what orders the two: the
    old snapshot commits, the reload's analysis is written last, and any later
    result write recomputes the analysis from the new config anyway.

    ``refill`` adds the post-flush window reload (see ``_refill_cached_history``); the recomputed maps replace the
    synchronous ones and only those final maps are persisted. It defaults off so a direct caller keeps the
    persist-only contract.

    ``analysis_epoch`` is the deletion epoch captured with the synchronous maps; ``persist_trends`` refuses a write a later delete invalidated.

    A failed flush means that ordering cannot be established, so the durable
    write is skipped and so is the refill: the in-memory trends are already
    live and the next result write (or startup) persists them. A failed refill
    read is contained in ``_refill_cached_history`` and the synchronous maps
    are persisted. Only the durable store's failure classes are contained; a
    programming error propagates.
    """
    if not (trends_map or reliability_map) and not refill:
        return
    import backend.db as db
    affected = len(set(trends_map) | set(reliability_map))
    # This sequence began when reload_config() applied the document. A
    # re-entrant init/close during the flush or refill must refuse the analysis
    # write rather than publish it into the replacement database.
    generation = db.database_generation()
    batcher = db.write_batcher
    if batcher is not None and not await batcher.flush():
        log_error(
            f"Trend cache persistence (persist_trends) skipped for {affected} "
            f"model(s) - the write batcher could not flush its pre-reload "
            f"snapshot; the in-memory trends stay live and are retried at the "
            f"next result write or startup"
            + ("; the history refill is skipped too" if refill else ""),
            False,
        )
        return
    if refill:
        recomputed = await _refill_cached_history()
        if recomputed is not None:
            trends_map, reliability_map = recomputed
            affected = len(set(trends_map) | set(reliability_map))
            # The refilled maps were collected after the purge filters.
            analysis_epoch = db.history_purge_generation()
        if not (trends_map or reliability_map):
            return
    error, cancelled = await db.run_write(
        _persist_trends_captured, trends_map, reliability_map, analysis_epoch,
        _expected_generation=generation,
    )
    if isinstance(error, (sqlite3.Error, OSError)):
        log_error(
            f"Trend cache persistence (persist_trends) failed for {affected} "
            f"model(s) - the reload is applied and the in-memory trends stay "
            f"live; the write is retried at the next result write or startup: "
            f"{single_line(str(error))}",
            False,
        )
    elif isinstance(error, Exception):
        raise error
    elif error is not None:
        # run_write refused before invoking the target (closed executor or a
        # retired generation), reporting ``False`` rather than an exception.
        log_error(
            f"Trend cache persistence (persist_trends) skipped for {affected} "
            f"model(s) - the db write executor is closed or the database "
            f"generation changed; the in-memory trends stay live and are "
            f"retried at startup",
            False,
        )
    if cancelled:
        raise asyncio.CancelledError


def _yaml_filter(change: Change, path: str) -> bool:
    """watchfiles filter - only watch .yaml/.yml files."""
    return path.endswith((".yaml", ".yml"))


def _reset_epoch_value_position(
    lines: list[str], key_line: int, key_end_col: int,
) -> tuple[int, int] | None:
    """``(line, column)`` of the first value character after the key's colon.

    A plain scalar or alias may start on the following line (blank and comment
    lines in between are skipped), so the key's own line is not enough. The
    composed value node cannot answer this for an alias: its marks name the
    anchor's definition, which may be on the same line as a different key or
    on another line entirely. Returns ``None`` when the key has no value, which
    cannot be a true boolean directive.
    """
    current = key_line
    pos = key_end_col
    while current < len(lines):
        line = lines[current]
        if current == key_line:
            colon = line.find(":", pos)
            if colon < 0:
                return None
            pos = colon + 1
        else:
            pos = 0
        while pos < len(line) and line[pos] in " \t":
            pos += 1
        if pos < len(line) and line[pos] != "#":
            return current, pos
        current += 1
    return None


def _reset_epoch_anchor_in_range(
    anchors: list[tuple[int, int]],
    start: tuple[int, int], end: tuple[int, int],
) -> tuple[int, int] | None:
    """Position of the anchor token between two source positions.

    An anchor may precede the scalar on its line (``&flag true``) or sit on the
    key's line with the scalar on the next one (``reset_epoch: &flag`` followed
    by ``true``), and a tag may precede it (``!!bool &flag true``). Between the
    first value character and the scalar content there is nothing but this
    value's own decoration, so the token scan cannot attribute an unrelated
    anchor from a later key or a comment to it.
    """
    candidates = [position for position in anchors if start <= position < end]
    return candidates[-1] if candidates else None


def _reset_epoch_block_value_span(
    lines: list[str], node,
) -> tuple[int, int, int] | None:
    """Span of a block scalar's text when it resolves to exactly its value.

    A ``!!bool`` tag with strip chomping (``>-``/``|-``) is the one block form
    PyYAML accepts as a real boolean, and its content is plain text on one of
    the following lines. The block's resolved value must be the whole content,
    so the first occurrence of it inside the block is the token to flip.
    """
    if not node.value:
        return None
    first = node.start_mark.line + 1
    last = min(node.end_mark.line, len(lines) - 1)
    for index in range(first, last + 1):
        column = lines[index].find(node.value)
        if column >= 0:
            return index, column, column + len(node.value)
    return None


def _reset_epoch_directive_spans(
    text: str,
) -> dict[int, list[tuple[int, int, str]]]:
    """Source spans of ``reset_epoch`` values, with their replacement, per line.

    Nodes carry source marks, so this is the structural answer to "is this a
    directive or text?": a ``reset_epoch: true`` line inside a literal block,
    a folded block, or a multi-line quoted scalar is content, whatever it
    looks like. Every structural spelling of the value is reachable:
    ``true``/``yes``/``on`` in any case, the explicit ``!!bool`` tag, an
    anchor (``&flag true``), a tag or anchor with the scalar on the following
    line, a flow mapping, a value written on the following line, and an alias
    reference.

    A directive value may own an anchor that a sibling key aliases
    (``reset_epoch: &flag true, archived: *flag``). Flipping the shared node
    would silently turn that sibling off, so each non-directive alias of a
    directive-owned anchor is inlined with ``true`` - the value it already
    resolved to - instead. Alias references that are themselves directives are
    flipped like any other directive spelling. The tokenizer owns the alias
    boundary: an alias name may contain a character a text regex would confuse
    with the surrounding mapping syntax.
    """
    try:
        root = yaml.compose(text)
        tokens = list(yaml.scan(text))
    except yaml.YAMLError:
        return {}
    if root is None:
        return {}
    lines = text.splitlines()
    anchors = [
        (token.start_mark.line, token.start_mark.column)
        for token in tokens if isinstance(token, yaml.AnchorToken)]
    aliases = {
        (token.start_mark.line, token.start_mark.column): token.end_mark.column
        for token in tokens if isinstance(token, yaml.AliasToken)}
    found: dict[int, list[tuple[int, int, str]]] = {}
    directive_alias_spans: set[tuple[int, int, int]] = set()
    owners: set[tuple[int, int]] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, yaml.MappingNode):
            for key_node, value_node in node.value:
                stack.append(value_node)
                if not (
                    isinstance(key_node, yaml.ScalarNode)
                    and key_node.value == "reset_epoch"
                    and isinstance(value_node, yaml.ScalarNode)
                    and value_node.tag == "tag:yaml.org,2002:bool"
                    and value_node.value.lower() in {"true", "yes", "on"}
                ):
                    continue
                if value_node.style in {"|", ">"}:
                    # A block scalar is a directive only with an explicit bool
                    # tag and strip chomping (its value is then exactly the
                    # boolean); flip the content token, not the indicator.
                    block = _reset_epoch_block_value_span(lines, value_node)
                    if block is None:
                        continue
                    block_line, block_start, block_end = block
                    anchor = _reset_epoch_anchor_in_range(
                        anchors,
                        (key_node.start_mark.line, key_node.end_mark.column),
                        (block_line, block_start))
                    if anchor:
                        owners.add(anchor)
                    found.setdefault(block_line, []).append(
                        (block_start, block_end, "false"))
                    continue
                line = key_node.start_mark.line
                located = _reset_epoch_value_position(
                    lines, line, key_node.end_mark.column)
                if located is None:
                    continue
                ref_line, ref_col = located
                if lines[ref_line][ref_col] == "*":
                    # Alias: the value node is the anchor's definition, so
                    # rewrite only this reference and leave the anchor alone.
                    # The token's own marks are the exact boundary; an alias
                    # name may legally contain a colon, which a text regex
                    # cannot distinguish from the mapping separator.
                    alias_end = aliases.get((ref_line, ref_col))
                    if alias_end is not None:
                        found.setdefault(ref_line, []).append(
                            (ref_col, alias_end, "false"))
                        directive_alias_spans.add(
                            (ref_line, ref_col, alias_end))
                    continue
                end_line = value_node.end_mark.line
                end = value_node.end_mark.column
                if value_node.style in {'"', "'"}:
                    start = end - len(value_node.value) - 2
                    expected = (
                        f"{value_node.style}{value_node.value}{value_node.style}")
                else:
                    start = end - len(value_node.value)
                    expected = value_node.value
                if end_line != ref_line:
                    # A tag or anchor on the key line may decorate a scalar
                    # written on the following line; only that decoration can
                    # explain the node ending elsewhere.
                    if lines[ref_line][ref_col] not in "&!":
                        continue
                    value_line = end_line
                else:
                    value_line = ref_line
                if start < 0 or lines[value_line][start:end] != expected:
                    continue
                anchor = _reset_epoch_anchor_in_range(
                    anchors, (ref_line, ref_col), (value_line, start))
                if anchor:
                    owners.add(anchor)
                found.setdefault(value_line, []).append(
                    (start, end, "false"))
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
    if owners:
        # Only now is the resolution needed: find every alias whose nearest
        # preceding definition is an anchor owned by a directive value, and
        # keep that sibling at the value it already had.
        live_anchors: dict[str, tuple[int, int]] = {}
        for token in tokens:
            if isinstance(token, yaml.AnchorToken):
                live_anchors[token.value] = (
                    token.start_mark.line, token.start_mark.column)
            elif isinstance(token, yaml.AliasToken):
                span = (token.start_mark.line, token.start_mark.column,
                        token.end_mark.column)
                if span in directive_alias_spans:
                    continue
                if live_anchors.get(token.value) not in owners:
                    continue
                found.setdefault(span[0], []).append((span[1], span[2], "true"))
    return found


def _strip_reset_epoch_text(text: str) -> str:
    """Flip every structural true ``reset_epoch`` value to ``false`` in place.

    The rewrite never deletes a line. Deleting one would orphan a sequence
    entry's remaining keys or empty an anchored mapping used by a merge key,
    and both made the next reload unparseable. Flipping the scalar keeps the
    key, dash, indentation, quoting, anchor, tag, and comment exactly where the
    operator wrote them; the current reload already consumed the true value in
    memory, so the rewrite only changes what the next reload sees. A sibling
    that aliases the directive's own anchor is inlined with ``true`` so it
    keeps the value it already had.
    """
    spans = _reset_epoch_directive_spans(text)
    if not spans:
        return text
    lines = text.splitlines(keepends=True)
    for index, line_spans in spans.items():
        line = lines[index]
        content = line.rstrip("\r\n")
        ending = line[len(content):]
        for start, end, replacement in sorted(set(line_spans), reverse=True):
            content = content[:start] + replacement + content[end:]
        lines[index] = content + ending
    return "".join(lines)


def _strip_reset_epoch_from_yaml():
    """Rewrite every true `reset_epoch` value to `false` in models.yaml.

    The path is resolved the same way the loader resolves it (``MW_MODELS_YAML``
    wins over ``CONFIG_DIR/models.yaml``), so the file that was loaded is the
    file that is rewritten. Writing ``CONFIG_DIR/models.yaml`` while an override
    was loaded left the directive in the loaded file, forcing a retest on every
    later reload, and rewrote an unrelated file.

    The rewrite is node-marked (``_strip_reset_epoch_text``): only a scalar
    PyYAML reports as the value of a true ``reset_epoch`` key is touched, so a
    line inside a literal (``|``) or folded (``>``) block scalar, or inside a
    multi-line quoted scalar, is data - a model name can contain
    ``reset_epoch: true`` - and is never treated as a directive. The value is
    flipped to ``false`` in place, so a sequence-entry mapping, an anchored
    mapping consumed by a merge key, an anchor on the value, a flow mapping,
    and an alias reference all keep their structure and parse on the next
    reload.

    The reset itself already took effect in memory (``apply_reset_epochs`` runs
    first), so a config directory mounted read-only must not abort startup. Only
    ``OSError`` is tolerated, and it is logged once with the actionable remedy.
    """
    path = _config_path("models.yaml")
    try:
        with open(path, 'r+') as f:
            text = f.read()
            new_text = _strip_reset_epoch_text(text)
            if new_text != text:
                f.seek(0)
                f.write(new_text)
                f.truncate()
                log.info("Stripped reset_epoch from %s", path)
    except OSError as e:
        log.warning(
            "reset_epoch applied in memory but %s could not be rewritten (%s). "
            "The config directory is read-only or owned by another user; "
            "remove the 'reset_epoch: true' lines by hand or mount config read-write.",
            path, e,
        )


def apply_reset_epochs(reset_keys: set[str]):
    """Reset benchmark/health/audit/probe epochs for the given model keys, forcing immediate retest.

    Called both during hot-reload (from apply_db_changes) and startup
    (from _startup, after model_cache is populated).
    """
    if not reset_keys:
        return
    for mk in reset_keys:
        entry = model_cache.get(mk)
        if entry:
            entry["last_benchmark_epoch"] = None
            entry["last_health_epoch"] = None
            entry["last_audit_epoch"] = None
            entry["last_probe_epoch"] = None
    st.invalidate_metrics_cache()
    log.info("reset_epoch: forcing retest for %d model(s): %s", len(reset_keys), reset_keys)


async def _sync_db_registry() -> bool:
    """Sync the live registry and archive directives to SQLite.

    Returns ``True`` only when every step completed. A failure is logged as an
    error and reported to the caller instead of being swallowed: the runtime
    config is already live, so the watcher must not announce a fully applied
    reload while the persisted registry is stale.

    The whole reconciliation holds ``db.archive_intent_lock()``, serializing it
    with the scheduler's deferred retry. A retry that already reserved a key
    finishes first, so this reload's ``archived: false`` is the last durable
    word; a retry that starts later sees the cleared map and does nothing.
    """
    import backend.db as db

    try:
        async with db.archive_intent_lock():
            await _apply_registry_sync(db)
    except Exception as e:
        log_error(
            "DB sync failed during config reload - runtime config is applied "
            "but the persisted registry/archive state may be stale",
            e,
        )
        return False
    return True


async def _apply_registry_sync(db) -> None:
    """The durable registry/archive reconciliation. Caller holds the intent lock."""
    # A reload re-derives archive intent from the YAML: a directive removed
    # between a deferral and the retry must not archive on stale intent.
    db.clear_deferred_archives()
    # Comprehensive cleanup: delete ALL data for models/providers not in
    # the current registry.  Catches both hot-reload removals and startup
    # orphans (models removed between server runs whose SQLite data was
    # never cleaned because model_cache was empty at startup).  Runs even
    # when reload_config() detected no diff, so orphans are always purged.
    reg_keys = {e["id"] for e in model_registry}
    reg_providers = {p.get("name") for p in models_cfg.get("providers", [])}
    removed, cancelled = await db.run_write(db.delete_removed_entries, reg_keys, reg_providers)
    if cancelled:
        raise asyncio.CancelledError
    if removed is False:
        raise RuntimeError("config reload: orphan purge did not commit")
    if model_registry:
        synced, cancelled = await db.run_write(db.batch_sync_registry, list(model_registry),
                                               models_cfg.get("providers", []))
        if cancelled:
            raise asyncio.CancelledError
        if synced is False:
            raise RuntimeError("config reload: registry sync did not commit")

    current = await asyncio.to_thread(db.load_all_archived)
    await _apply_archive_intent(db, current)
    # Full archived set is loaded back into memory afterwards. The one writer
    # also refreshes the readiness counter, so /health cannot stay green on a
    # model this reload archived.
    loaded = await asyncio.to_thread(db.load_all_archived)
    st.publish_archived_models(loaded, replace=True)
    st.invalidate_metrics_cache()
    st.invalidate_providers_cache()


async def _apply_archive_intent(db, current: dict[str, str | None]) -> None:
    """Reconcile the YAML archive directives with the durable archived set.

    The directive controls MANUAL archives only; auto-archive rows survive a
    reload. Every write goes through ``run_write`` onto the db-owned executor,
    so a reload's flags are ordered with the result writer instead of the
    loop's read burst: ``archived: true`` records ``archived_by='manual'``,
    ``archived: false`` force-unarchives any source, and an absent directive
    clears a MANUAL archive so auto-archive may take over again.
    """
    archive_true = {e["id"] for e in model_registry if e.get("archived") is True}
    archive_false = {e["id"] for e in model_registry if e.get("archived") is False}
    stale_manual = {k for k, src in current.items() if src == "manual"} - archive_true - archive_false
    # The three key sets are disjoint, so their order cannot change the outcome.
    for keys, archived, source in (
        (stale_manual, False, None),
        (archive_true & current.keys(), True, "manual"),
        (archive_false, False, None),
    ):
        if not keys:
            continue
        committed, cancelled = await db.run_write(db.set_archived, keys, archived, source)
        if cancelled:
            raise asyncio.CancelledError
        if committed is False:
            raise RuntimeError("config reload: archive write did not commit")
    # Newly archived keys take the shared sequence (barrier flush -> prune ->
    # set_archived), like auto-archive: a buffered failure must not land after
    # the prune, and a failed prune leaves the model unarchived for the retry.
    newly_archived = archive_true - current.keys()
    if newly_archived:
        archived = await db.archive_models(newly_archived, "manual")
        deferred = set(newly_archived) - set(archived)
        if deferred:
            # A test is in flight: its result would land after the prune.
            # That is a normal in-progress condition, not a sync failure -
            # the scheduler's retry step converges it on its next cycle.
            db.defer_archives(deferred, "manual")
            log.info(
                "Manual archive deferred while a test is in flight; the "
                "scheduler retries on its next cycle: %s",
                ", ".join(sorted(deferred)),
            )


async def _publish_added_models(added) -> None:
    """Publish a hot-added model with its durable state and history.

    Runtime membership is owned by the registry, but /api/metrics iterates
    model_cache. A hot-added model must exist in both from this moment, not
    only after its first scheduled test, or the frontend rebuild receives a
    registry entry with no metrics and aborts rendering. ``ensure_model`` stays
    the cheap cache-entry constructor; the durable state/history adoption is
    ``db._seed_entry_from_db``, the same projection the first write uses. A
    removed-then-re-added model therefore shows its retained history,
    first_ts_epoch, and status immediately instead of staying "unknown" until
    its first test (up to the stagger interval) while a restart would show
    them at once.
    """
    import backend.db as db
    from backend.metrics import ensure_model

    for model_key in added:
        ensure_model(model_key)
        entry = model_cache.get(model_key)
        if entry is None:
            continue
        if await db._seed_entry_from_db(model_key, entry):
            # The adoption changed the entry in place; a filtered metrics
            # body built from the empty constructor must not survive it.
            st.invalidate_metrics_cache()
        else:
            log.warning(
                "Hot-added model %s could not adopt its retained state; "
                "the first durable write retries the adoption",
                model_key,
            )


async def apply_db_changes(result: dict) -> bool:
    """Apply pending DB changes from reload_config().

    Must be called after reload_config() from async context: every durable
    write it issues goes through ``db.run_write()`` on the db-owned executor,
    never the event loop or the loop's default read executor. Also triggers a
    targeted model-info fetch for newly added models.

    Returns ``True`` when ``_sync_db_registry()`` completed, ``False`` when it
    failed; the watcher must not broadcast a plain ``config_updated`` for a
    failed sync.
    """
    from backend.model_info import clear_hf_cache
    added = result.get("added", [])
    removed = result.get("removed", [])

    if added or removed:
        clear_hf_cache()

    # A hot-added model must be served with its durable state/history, not
    # the empty constructor, before the next metrics rebuild.
    if added:
        await _publish_added_models(added)

    # reload_config() prunes model_cache on removal; model_info_cache is the
    # other per-model projection /api/model-info serves, so drop it here too.
    if removed:
        for model_key in removed:
            st.model_info_cache.pop(model_key, None)
        st.invalidate_model_info_response_cache()

    db_ok = await _sync_db_registry()

    # reload_config() refreshed the in-memory analysis and returned the maps;
    # persist them here, where a flush and the db-owned executor are available.
    # The flush is the ordering barrier against a pre-reload buffered snapshot.
    await _persist_reload_analysis(
        result.get("trends") or {}, result.get("reliability") or {},
        refill=bool(result.get("history_refill")),
        analysis_epoch=result.get("analysis_epoch"),
    )

    if added:
        try:
            from backend import model_info
            st.create_task(
                model_info.fetch_model_info_for_keys(added),
                name="model_info_new_models"
            )
        except Exception as e:
            log_error("Model-info fetch start failed", e)

    if added or removed:
        try:
            from backend.notifications import notify_registry_changes
            old_provider_names = result.get("old_provider_names", set())
            current_provider_names = result.get("current_provider_names", set())
            old_model_names = result.get("old_model_names", {})
            await notify_registry_changes(added, removed, old_provider_names, current_provider_names, old_model_names)
        except Exception as e:
            log_error("Registry change notification failed", e)

    reset_keys = result.get("reset_keys", set())
    if reset_keys:
        apply_reset_epochs(reset_keys)
        _strip_reset_epoch_from_yaml()
        if st._wake_event:
            st._wake_event.set()

    return db_ok


_MAX_WATCHER_RESTARTS = 5


async def _acquire_cold_cap(timeout: float) -> bool:
    """Take the fold/reload cap lock on its own bounded worker thread.

    A blocking lock wait is neither a read, CPU work, nor network, so it must
    not occupy the loop's shared default executor (the gate in
    ``test_durable_write_executor`` owns that split) and must not block the
    loop either. The wait therefore runs on one short-lived daemon thread and
    settles a loop-owned future. The lock is a plain ``threading.Lock``, so the
    loop thread may release what this worker acquired. If the waiting task is
    cancelled first, the future is already done when the worker finishes and
    the worker releases the lock itself.
    """
    from backend import db as _db

    loop = asyncio.get_running_loop()
    result: asyncio.Future = loop.create_future()

    def settle(held: bool) -> None:
        if result.done():
            # Cancelled while waiting: nobody else will release this hold.
            if held:
                _db.cold_cap_lock.release()
            return
        result.set_result(held)

    def worker() -> None:
        held = _db.cold_cap_lock.acquire(timeout=timeout)
        try:
            loop.call_soon_threadsafe(settle, held)
        except RuntimeError:  # pragma: no cover - loop closed while waiting
            if held:
                _db.cold_cap_lock.release()

    threading.Thread(
        target=worker, name="mw-cold-cap", daemon=True).start()
    try:
        return await result
    except asyncio.CancelledError:
        # If the worker acquired the lock before the cancellation landed, the
        # future already holds a result and settle() saw it as pending, so no
        # one else will release it. (A future cancelled while still pending is
        # released by settle() when the worker finishes.)
        if result.done() and not result.cancelled() and result.result():
            _db.cold_cap_lock.release()
        raise


async def _reload_with_cold_cap_guard() -> dict:
    """Run one hot reload with the cold-cap guard behind the fold barrier.

    ``db.cold_cap_lock`` is shared with the fold, which takes it before its
    writer lock for each group. Holding it across the store read **and** the
    whole ``reload_config()`` call means no chunk can commit between them, so a
    candidate cap below a stored chunk cannot be accepted. A failed read, or a
    fold that keeps the lock past the bounded wait, must not turn a valid reload
    into a crash or a stall: one warning and the guard is skipped for this save.
    The residual is bounded and named: that one reload is unguarded, so a
    candidate below a chunk committing at that moment is accepted; the next
    save re-runs the guard. The period needs no read: it is fixed for the
    process lifetime and the startup check owns the comparison with the store.
    """
    from backend import db as _db

    cap_held = await _acquire_cold_cap(st.COLD_CAP_LOCK_TIMEOUT_SECONDS)
    try:
        if not cap_held:
            log.warning(
                "Config reload: a fold held the cold-cap lock for %.0fs - "
                "skipping the cold-cap guard for this reload; the applied cap "
                "may be below a chunk committing now",
                st.COLD_CAP_LOCK_TIMEOUT_SECONDS,
            )
            cold_store_max_rows = None
        else:
            try:
                cold_store_max_rows = await asyncio.to_thread(
                    _db.max_cold_chunk_row_count)
            except Exception as e:
                log.warning(
                    "Config reload: could not read the largest stored cold "
                    "chunk - skipping the cold-cap guard for this reload: %s",
                    single_line(str(e), 300),
                )
                cold_store_max_rows = None
        return reload_config(
            log_changes=True,
            cold_store_max_rows=cold_store_max_rows,
        )
    finally:
        if cap_held:
            _db.cold_cap_lock.release()


async def config_watcher():
    """Watch config/ for YAML changes, hot-reload, and broadcast WS updates.

    An invalid document rejects only that reload: the previously applied config
    stays live and the watch loop continues, so fixing the file recovers without
    a restart. Startup remains fail-fast (``main``'s import-time guard); this
    task never raises ``SystemExit`` out of the event loop.
    """
    crash_count = 0
    while crash_count < _MAX_WATCHER_RESTARTS and not st._shutting_down:
        try:
            async for changes in awatch(str(CONFIG_DIR), watch_filter=_yaml_filter):
                changed_files = [os.path.basename(p) for _, p in changes]
                log.info("Config files changed: %s", changed_files)
                try:
                    result = await _reload_with_cold_cap_guard()
                except (ValueError, OSError, SystemExit, ArithmeticError) as e:
                    # Validation is pre-mutation, so the live config is still
                    # the last valid one. One line, not a traceback, per save:
                    # the operator needs the file and the reason. ArithmeticError
                    # is defense in depth: a validator bug that lets an overflow
                    # escape must reject this save, not consume a watcher restart.
                    log_error(
                        f"FATAL: invalid config hot-reload rejected - keeping "
                        f"the previous configuration: {e}",
                        False,
                    )
                    continue
                except Exception as e:
                    # A bug here must not consume the restart budget: keep the
                    # traceback and keep watching.
                    log_error(
                        "Unexpected error during config hot-reload - keeping the "
                        "previous configuration and continuing to watch", e)
                    continue

                try:
                    db_ok = await apply_db_changes(result)
                except SystemExit as e:
                    # One line, not a traceback: the runtime config is already
                    # live and the operator needs the reason, not a stack.
                    log_error(
                        f"Config reload applied but the post-apply sync was "
                        f"aborted - keeping the runtime config: {e}",
                        False,
                    )
                    db_ok = False

                from backend.routes import invalidate_config_cache
                invalidate_config_cache()
                if db_ok:
                    await ws_mgr.broadcast({"type": "config_updated"})
                else:
                    # The runtime config is live, but the persisted registry is
                    # not: say so instead of announcing a completed reload.
                    await ws_mgr.broadcast({
                        "type": "config_updated",
                        "applied": False,
                        "error": "database sync failed",
                    })
                if st.config_changed:
                    st.config_changed.set()
                if st._wake_event:
                    st._wake_event.set()
                from backend import favicons
                favicons.start_favicon_fetch()
                from backend import model_info as _mi
                _mi.start_model_info_fetch()
            # awatch exited cleanly (shouldn't happen in normal operation)
            log.warning("Config watcher: awatch exited unexpectedly, restarting")
            crash_count = 0
        except (Exception, SystemExit) as e:
            crash_count += 1
            log_error(f"Config watcher crashed (attempt {crash_count}/{_MAX_WATCHER_RESTARTS})", e)
            if crash_count < _MAX_WATCHER_RESTARTS and not st._shutting_down:
                await asyncio.sleep(min(30, 2 ** crash_count))
    if crash_count >= _MAX_WATCHER_RESTARTS:
        log_error(f"Config watcher terminated - exceeded {_MAX_WATCHER_RESTARTS} restarts")
