"""YAML config loading, env var resolution, hot-reload, and config watcher."""

import asyncio
import os
import re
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
    validate_models_config,
)
from backend.models import build_model_registry
from backend.security import safe_url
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


def _resolve_env_vars(obj):
    """Recursively resolve ${VAR} references in config values from env vars."""
    if isinstance(obj, str):
        return re.sub(
            r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}',
            lambda m: os.environ.get(m.group(1), m.group(0)),
            obj,
        )
    if isinstance(obj, dict):
        return {k: _resolve_env_vars(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env_vars(v) for v in obj]
    return obj


_CONFIG_ENV = {"models.yaml": "MW_MODELS_YAML", "app.yaml": "MW_APP_YAML", "audits.yaml": "MW_AUDITS_YAML"}


def _config_path(name: str) -> Path:
    """Resolved path for a config file: the env override wins over CONFIG_DIR."""
    env_name = os.environ.get(_CONFIG_ENV.get(name, ""))
    return CONFIG_DIR / env_name if env_name else CONFIG_DIR / name


def _load_yaml(name: str, *, required: bool = True) -> dict:
    """Load a YAML config file with env var resolution.

    A missing file raises ``FileNotFoundError`` - the only signal an optional
    caller may treat as "absent". A present file that does not parse raises
    ``ValueError`` naming the file and its resolved path, the same fail-fast
    contract the validators use.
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
            data = yaml.safe_load(f) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise ValueError(f"{name}: failed to parse {p}: {e}") from e
    return _resolve_env_vars(data)


# Historical private names: the test suite imports these from ``backend.config``.
# They are aliases, not wrappers, so each validator has exactly one owner.
_validate_config = validate_app_config
_validate_models_cfg = validate_models_config
_validate_audits_cfg = validate_audits_config


def reload_config(log_changes: bool = False) -> dict:
    """Load YAML config, validate, populate the runtime namespace, and rebuild the registry.

    Returns a dict with added/removed model keys, provider names, and reset_epoch keys
    for apply_db_changes() to sync SQLite and dispatch notifications. Mutates app_cfg,
    models_cfg, and model_registry in place so all holders see the update.
    """

    new_app_cfg = _load_yaml("app.yaml")
    new_models_cfg = _load_yaml("models.yaml")
    validate_app_config(new_app_cfg)
    validate_models_config(new_models_cfg)

    # audits.yaml is optional, but a present file gets the same fail-fast policy
    # as app.yaml/models.yaml: only FileNotFoundError selects "audits disabled".
    # Load, validate, and normalize before any mutation so a broken file raises
    # with app_cfg/models_cfg/c exactly as they were (no partial c).
    audits_path = _config_path("audits.yaml")
    try:
        audits_doc = _load_yaml("audits.yaml", required=False)
    except FileNotFoundError:
        audits_doc = {}
    try:
        audits_cfg = validate_audits_config(audits_doc)
        new_audit_enabled = audits_cfg["enabled"] if audits_cfg else False
        new_audit_interval = audits_cfg["interval"] if audits_cfg else None
        new_audit_suites = normalize_audit_suites(audits_cfg.get("suites") or {}) if audits_cfg else {}
    except ValueError as e:
        if str(audits_path) in str(e):
            raise
        raise ValueError(f"{audits_path}: {e}") from e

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

    # Snapshot current values for change detection
    old_c = {k: v for k, v in c.__dict__.items() if not k.startswith("_")} if log_changes else None
    old_recent_history_seconds = getattr(c, 'recent_history_seconds', None)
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

    app_cfg.clear()
    app_cfg.update(new_app_cfg)
    models_cfg.clear()
    models_cfg.update(new_models_cfg)

    # Normalize provider api_urls - ensure all have a scheme (https://)
    for provider in models_cfg.get("providers", []):
        raw_url = provider.get("api_url", "")
        normalized = ensure_scheme(raw_url)
        if normalized != raw_url:
            provider["api_url"] = normalized
            if log_changes:
                log.info("Normalized provider URL: %s → %s", safe_url(raw_url), safe_url(normalized))
        # Also normalize provider_url if specified
        raw_purl = provider.get("provider_url")
        if raw_purl:
            normalized_purl = ensure_scheme(raw_purl)
            if normalized_purl != raw_purl:
                provider["provider_url"] = normalized_purl
                if log_changes:
                    log.info("Normalized provider_url: %s → %s", safe_url(raw_purl), safe_url(normalized_purl))
        # Normalize per-model api_url overrides
        for m in provider.get("models", []):
            raw_murl = m.get("api_url")
            if raw_murl:
                normalized_murl = ensure_scheme(raw_murl)
                if normalized_murl != raw_murl:
                    m["api_url"] = normalized_murl
                    if log_changes:
                        log.info("Normalized model %s api_url: %s → %s", m.get("id", "?"), safe_url(raw_murl), safe_url(normalized_murl))

    # Apply app.yaml values to the runtime config namespace - no fallbacks; YAML is the sole source of truth
    app_section = new_app_cfg["app"]
    testing = new_app_cfg["testing"]
    benchmark = testing["benchmark"]
    health = testing["health_check"]
    metrics_cfg = new_app_cfg["metrics"]
    stalls = new_app_cfg["stalls"]
    server = new_app_cfg["server"]
    ws = new_app_cfg["websocket"]

    # static_url_prefix is a startup-only fact: the asset routes and the
    # StaticFiles mount are registered from the value present at import time
    # (backend/main.py), so a reload cannot repoint them. Applying a different
    # value here would emit asset URLs that have no route and blank the
    # dashboard until a restart, so keep the value the router was built with.
    new_prefix = app_section["static_url_prefix"]
    current_prefix = getattr(c, "static_url_prefix", None)
    if current_prefix is not None and new_prefix != current_prefix:
        log.warning(
            "app.static_url_prefix changed to %r but the routes and static mount "
            "are fixed at import time - restart required; keeping %r",
            new_prefix, current_prefix,
        )
    else:
        c.static_url_prefix = new_prefix
    c.app_name = app_section["name"]
    c.app_description = app_section["description"]
    c.debug = app_section["debug"]
    c.site_url = app_section["site_url"]
    c.vapid_email = app_section["vapid_email"]
    c.log_level = app_section["log_level"]
    apply_log_level(c.log_level)

    # Shared testing settings
    c.max_retries = testing["max_retries"]
    c.initial_delay = testing["initial_delay"]
    c.retry_delay = testing["retry_delay"]
    c.stream_activity_timeout = testing["stream_activity_timeout"]
    c.test_timeout = testing["timeout"]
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

    c.retention_days = metrics_cfg["retention_days"]
    # Days to keep an archived model's rows; None keeps them forever.
    c.archived_retention_days = metrics_cfg["archived_retention_days"]
    c.uptime_window = metrics_cfg["uptime_window"]
    rh_cfg = metrics_cfg["recent_history"]
    c.recent_history_seconds = parse_duration(rh_cfg)
    if c.recent_history_seconds < c.uptime_window:
        log.warning("recent_history (%ds) < uptime_window (%ds) - uptime may be inaccurate for early data",
                     c.recent_history_seconds, c.uptime_window)
    c.history_query_limit = metrics_cfg["history_query_limit"]
    c.provider_fetch_ttl = metrics_cfg["provider_fetch_ttl"]
    c.cleanup_interval = metrics_cfg["cleanup_interval"]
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
    c.auto_archive_offline_duration = parse_duration(auto_archive_cfg["offline_duration"])

    c.max_connections = server["max_connections"]
    c.http_connect_timeout = server["http_connect_timeout"]
    c.http_pool_max = server["http_pool_max"]

    c.allowed_ws_origins = set(ws["allowed_origins"])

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

    # Cross-validate stagger: each model needs >= 2.5 min (150s) in the interval
    if c.benchmark_stagger and model_registry:
        n_models = len(model_registry)
        min_interval = n_models * 150
        if c.benchmark_interval < min_interval:
            raise ValueError(
                f"app.yaml: benchmark interval ({c.benchmark_interval}s) too short for stagger "
                f"with {n_models} models - need >= {min_interval}s "
                f"({n_models} models × 2.5 min each). "
                f"Increase testing.benchmark.interval or disable stagger."
            )

    # Apply new concurrency limits in place. Replacing the scheduler's gates
    # would hand a fresh, full permit set to later acquires while tests still
    # hold permits, briefly oversubscribing the configured limit.
    import backend.scheduler as _sched
    _sched.apply_concurrency_limits()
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
    # settings; the helper owns every entry refresh, the durable write and the
    # one collection-cache invalidation.
    _refresh_cached_analysis(old_score_config, old_recent_history_seconds)

    if log_changes:
        parts = []
        if added:
            parts.append(f"+models: {added}")
        if stale:
            parts.append(f"-models: {stale}")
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

    current_provider_names = {e.get("name") for e in models_cfg.get("providers", [])}
    return {"added": list(added), "removed": list(stale), "old_provider_names": old_provider_names, "current_provider_names": current_provider_names, "old_model_names": old_model_names, "reset_keys": reset_keys}


def _refresh_cached_analysis(old_score_config: tuple, old_recent_history_seconds) -> None:
    """Refresh cached scores after a score-config or retention-window change.

    ``reload_config()`` calls this once, after the new document is applied.
    Both branches share ``stats.refresh_entry_analysis`` (the one per-entry
    owner); this function only owns the retention trim, the durable half
    (``persist_trends``) and the single collection-cache invalidation. A
    reload that changes neither input touches no memo, and an invalid document
    never reaches here because validation runs before any mutation.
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
    if not (score_config_changed or history_window_changed) or not model_cache:
        return
    from backend.db import _effective_history_cap, _serialize_trends, persist_trends
    from backend.stats import refresh_entry_analysis

    cap = _effective_history_cap() if history_window_changed else None
    cutoff = now - c.recent_history_seconds
    trends_map: dict[str, str] = {}
    reliability_map: dict[str, float] = {}
    for model_key, entry in list(model_cache.items()):
        if history_window_changed:
            rh = entry.get("recent_history")
            if rh:
                if cap and len(rh) > cap:
                    rh = rh[-cap:]
                # Trim records older than the configured window.
                rh = [r for r in rh
                      if (r.get("ts_epoch") or r.get("_ts_epoch") or 0) >= cutoff]
                entry["recent_history"] = rh
        refresh_entry_analysis(entry)
        serialized = _serialize_trends(entry.get("trends"))
        if serialized is not None:
            trends_map[model_key] = serialized
        if entry.get("reliability_score") is not None:
            reliability_map[model_key] = entry["reliability_score"]
    persist_trends(trends_map, reliability_map)
    st.invalidate_metrics_cache()


def _yaml_filter(change: Change, path: str) -> bool:
    """watchfiles filter - only watch .yaml/.yml files."""
    return path.endswith((".yaml", ".yml"))


_RESET_EPOCH_RE = re.compile(r"^\s*reset_epoch:\s*true\s*(?:#.*)?$", re.MULTILINE)


def _strip_reset_epoch_from_yaml():
    """Remove reset_epoch lines from the loaded models.yaml in-place.

    The path is resolved the same way the loader resolves it (``MW_MODELS_YAML``
    wins over ``CONFIG_DIR/models.yaml``), so the file that was loaded is the
    file that is rewritten. Writing ``CONFIG_DIR/models.yaml`` while an override
    was loaded left the directive in the loaded file, forcing a retest on every
    later reload, and rewrote an unrelated file.

    The reset itself already took effect in memory (``apply_reset_epochs`` runs
    first), so a config directory mounted read-only must not abort startup. Only
    ``OSError`` is tolerated, and it is logged once with the actionable remedy.
    """
    path = _config_path("models.yaml")
    try:
        with open(path, 'r+') as f:
            text = f.read()
            new_text = _RESET_EPOCH_RE.sub("", text)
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


async def apply_db_changes(result: dict):
    """Apply pending db changes from reload_config() via asyncio.to_thread().

    Must be called after reload_config() from async context to ensure
    all SQLite writes happen on the thread executor, not the event loop.

    Also triggers targeted model-info fetch for newly added models.
    """
    import backend.db as db
    from backend.model_info import clear_hf_cache
    added = result.get("added", [])
    removed = result.get("removed", [])

    if added or removed:
        clear_hf_cache()

    try:
        # Comprehensive cleanup: delete ALL data for models/providers not in
        # the current registry.  Catches both hot-reload removals and startup
        # orphans (models removed between server runs whose SQLite data was
        # never cleaned because model_cache was empty at startup).  Runs even
        # when reload_config() detected no diff, so orphans are always purged.
        reg_keys = {e["id"] for e in model_registry}
        reg_providers = {p.get("name") for p in models_cfg.get("providers", [])}
        await asyncio.to_thread(db.delete_removed_entries, reg_keys, reg_providers)
        if model_registry:
            await asyncio.to_thread(db.batch_sync_registry, list(model_registry), models_cfg.get("providers", []))

        # Reconcile archived state: the YAML directive controls MANUAL archives
        # (archived_by='manual'); auto-archive rows are runtime-managed and are
        # NOT cleared by config reloads.  Full archived set is loaded back into
        # memory afterwards.
        #   archived: true  → force archive (archived_by='manual')
        #   archived: false → force unarchive (any source - the escape hatch
        #                     for re-enabling auto-archived models)
        #   absent          → clear a MANUAL archive only, so removing the
        #                     directive re-enables the model and auto-archive
        #                     may take over again if it stays offline
        current = await asyncio.to_thread(db.load_all_archived)
        archive_true = {e["id"] for e in model_registry if e.get("archived") is True}
        archive_false = {e["id"] for e in model_registry if e.get("archived") is False}
        stale_manual = {k for k, src in current.items() if src == "manual"} - archive_true - archive_false
        if stale_manual:
            await asyncio.to_thread(db.set_archived, stale_manual, False)
        if archive_true:
            # Already-archived keys only record their owner; nothing is
            # re-pruned for them. Newly archived keys go through the shared
            # sequence (barrier flush -> prune -> set_archived), exactly like
            # auto-archive: a buffered failure must not land after the prune,
            # and a failed prune leaves the model unarchived so the next reload
            # retries instead of leaving it permanently unpruned.
            already_archived = archive_true & current.keys()
            if already_archived:
                await asyncio.to_thread(db.set_archived, already_archived, True, "manual")
            newly_archived = archive_true - current.keys()
            if newly_archived:
                await db.archive_models(newly_archived, "manual")
        if archive_false:
            await asyncio.to_thread(db.set_archived, archive_false, False)
        loaded = await asyncio.to_thread(db.load_all_archived)
        st._archived_model_keys.clear()
        st._archived_model_keys.update(loaded)
        st.invalidate_metrics_cache()
        st.invalidate_providers_cache()
    except Exception as e:
        log_error("DB sync failed during config reload", e)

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


_MAX_WATCHER_RESTARTS = 5


async def config_watcher():
    """Watch config/ directory for YAML changes, hot-reload, and broadcast WS update."""
    crash_count = 0
    while crash_count < _MAX_WATCHER_RESTARTS and not st._shutting_down:
        try:
            async for changes in awatch(str(CONFIG_DIR), watch_filter=_yaml_filter):
                changed_files = [os.path.basename(p) for _, p in changes]
                log.info("Config files changed: %s", changed_files)
                try:
                    result = reload_config(log_changes=True)
                    await apply_db_changes(result)
                    from backend.routes import _config_cache
                    _config_cache["expires"] = 0
                    await ws_mgr.broadcast({"type": "config_updated"})
                    if st.config_changed:
                        st.config_changed.set()
                    if st._wake_event:
                        st._wake_event.set()
                    from backend import favicons
                    favicons.start_favicon_fetch()
                    from backend import model_info as _mi
                    _mi.start_model_info_fetch()
                except ValueError as e:
                    log_error("Config validation failed during hot-reload - shutting down", e)
                    raise SystemExit(f"FATAL: invalid config: {e}") from e
            # awatch exited cleanly (shouldn't happen in normal operation)
            log.warning("Config watcher: awatch exited unexpectedly, restarting")
            crash_count = 0
        except Exception as e:
            crash_count += 1
            log_error(f"Config watcher crashed (attempt {crash_count}/{_MAX_WATCHER_RESTARTS})", e)
            if crash_count < _MAX_WATCHER_RESTARTS and not st._shutting_down:
                await asyncio.sleep(min(30, 2 ** crash_count))
    if crash_count >= _MAX_WATCHER_RESTARTS:
        log_error(f"Config watcher terminated - exceeded {_MAX_WATCHER_RESTARTS} restarts")
