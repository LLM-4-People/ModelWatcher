"""Validation for the ModelWatcher config documents.

``app.yaml``, ``models.yaml`` and ``audits.yaml`` are validated here, before
``backend.config`` mutates any runtime state. This module mutates nothing, so a
broken document fails with the same ``ValueError`` whether it arrives at
startup or at hot-reload. No backend module is imported at load time: the
result-key vocabulary is looked up lazily from ``stats``, and the accepted
log-level names are injected by the loader from their owner in ``state``, so a
validator and its consumer cannot drift.

Order is part of the contract: each document is checked top to bottom and the
first problem raises, so a bad document always reports the same first error.

Every document shape has one key-vocabulary table (``APP_KEYS``,
``MODELS_ROOT_KEYS``/``PROVIDER_KEYS``/``MODEL_KEYS``, ``AUDIT_*``): the same
table supplies the required keys and the allowed set, so a missing key and an
unknown key cannot disagree, and a key nothing reads is rejected instead of
being stored and silently ignored.

Cross-module API: the three ``validate_*_config`` functions, the key-vocabulary
tables, the injected log-level vocabulary check, the cross-document stagger
check, the audit-suite normalizer, ``parse_duration`` and the
``TIME_RANGE_*`` constants (the loader resolves the same time-range facts the
validator checks).
"""

import math
import re
import unicodedata
from typing import NamedTuple

_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "mo": 2592000}
_DURATION_RE = re.compile(r"^(\d+)\s*(s|m|h|d|w|mo)$", re.IGNORECASE)

# time_ranges default slots: slot name in c.time_range_defaults -> YAML flag.
# Each flag is optional on an entry but exactly one entry must set it, so every
# slot always resolves to a configured range key.
TIME_RANGE_DEFAULT_FLAGS = {
    "chart": "default_chart",
    "chart_mobile": "default_chart_mobile",
    "history": "default_history",
    "history_mobile": "default_history_mobile",
}

# The one non-duration key: "All time". Its seconds stay null (no window), and
# the frontend sends no `since` for it.
TIME_RANGE_MAX_KEY = "max"

_REQUIRED_SECTIONS = {
    "app", "testing", "metrics", "stalls", "server", "websocket",
    "notifications", "color_thresholds", "scores", "time_ranges",
    "auto_archive",
}


# ── Key vocabularies ───────────────────────────────────────────────────────
#
# One table per document shape. Each validator reads its table for both the
# presence check and the unknown-key rejection, so the required set and the
# accepted set have exactly one owner. A key belongs here only when a runtime
# consumer reads it; ``scripts/tests/test_config_validation.py`` probes the
# models shape behaviourally (every allowed key must reach the registry or the
# resolved provider config).


class KeySpec(NamedTuple):
    """Required and optional keys of one document shape."""

    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()

    @property
    def allowed(self) -> frozenset[str]:
        return frozenset(self.required) | frozenset(self.optional)


# color_thresholds is keyed by these result-level metrics (stats.tier_idx /
# find_critical_metrics read each one through ``c.color_thresholds``).
COLOR_METRIC_KEYS = (
    "uptime", "tps", "ttft", "stall_count", "raw_p99_itl_ms",
    "raw_median_itl_ms", "raw_max_itl_ms", "effective_itl_tail_ratio",
    "chunk_token_ratio", "burst_arrival_pct", "chunk_token_cv",
)

# Metadata keys models.build_model_registry() copies into a registry entry
# (its ``_META_KEYS`` is this set intersected with MODEL_INFO_FIELDS).
MODEL_METADATA_KEYS = (
    "context_window", "output_context", "supports_cache", "supports_vision",
    "supports_tools", "supports_structured_output", "input_price",
    "output_price", "cache_price",
)

APP_KEYS: dict[str, KeySpec] = {
    "root": KeySpec(tuple(sorted(_REQUIRED_SECTIONS))),
    "app": KeySpec((
        "name", "site_url", "vapid_email", "log_level", "static_url_prefix",
        "description", "debug",
    )),
    "server": KeySpec(("max_connections", "http_connect_timeout", "http_pool_max")),
    "testing": KeySpec((
        "max_retries", "initial_delay", "retry_delay", "stream_activity_timeout",
        "timeout", "max_event_bytes", "max_concurrent_tests", "benchmark",
        "health_check", "probe",
    )),
    "testing.benchmark": KeySpec(
        ("interval", "target_total_tokens", "min_tokens", "min_chunks", "stagger", "prompts"),
        ("anthropic_thinking_budget",),
    ),
    "testing.benchmark.prompts": KeySpec(("suffix",)),
    "testing.health_check": KeySpec(("enabled", "interval", "max_tokens", "prompts")),
    "testing.probe": KeySpec(("enabled", "interval", "retry_backoff", "max_tokens")),
    "metrics": KeySpec((
        "retention_days", "archived_retention_days", "uptime_window",
        "recent_history", "min_data_points_score", "min_data_points_trend",
        "history_query_limit", "provider_fetch_ttl", "cleanup_interval",
        "vacuum_freelist_pct", "write_batch_interval", "write_batch_max_buffer",
        "write_batch_max_pending",
    )),
    "stalls": KeySpec((
        "visible_threshold_ms", "hiccup_threshold_ms", "hiccup_multiplier",
        "batching_log_threshold",
    )),
    "auto_archive": KeySpec(("enabled", "offline_duration")),
    "websocket": KeySpec(("allowed_origins",)),
    "notifications": KeySpec((
        "enabled", "webhook_timeout", "push_ttl", "events", "in_app", "push",
        "rate_limits", "degraded_tps_tier", "degraded_ttft_tier",
        "metric_cooldown_seconds", "status_cooldown_seconds",
        "cooldown_max_entries", "webhooks",
    )),
    "notifications.events": KeySpec((
        "offline", "recovered", "degraded", "degraded_tps", "degraded_ttft",
        "recovered_tps", "recovered_ttft", "provider_changed", "model_changed",
    )),
    "notifications.in_app": KeySpec((
        "enabled", "toast_duration_ms", "history_size", "retention_days",
        "api_response_cap",
    )),
    "notifications.push": KeySpec((
        "max_per_client", "max_total", "retention_days", "dispatch_concurrency",
        "dispatch_timeout",
    )),
    "notifications.rate_limits": KeySpec((
        "prefs_per_minute", "push_test_per_minute", "subscribe_per_minute",
        "validate_per_minute", "client_error_per_minute",
    )),
    # notifications.py reads url/name/secret/headers; filters and events are
    # checked below against their own vocabularies.
    "notifications.webhooks": KeySpec(
        ("url",), ("name", "secret", "headers", "filters", "events"),
    ),
    "notifications.webhooks.filters": KeySpec((), ("providers", "models")),
    "color_thresholds": KeySpec(("tiers", *COLOR_METRIC_KEYS)),
    "color_thresholds.tiers": KeySpec(("label", "color")),
    "color_thresholds.metric": KeySpec(("higher_is_better", "thresholds")),
    "scores": KeySpec(("consistency", "speed", "reliability")),
    "scores.section": KeySpec(("weights",)),
    "scores.reliability": KeySpec(("availability_weight", "quality_weight")),
    "time_ranges": KeySpec(
        ("key", "label"),
        ("seconds", *TIME_RANGE_DEFAULT_FLAGS.values()),
    ),
}

# models.yaml. Provider keys are read by models._rebuild_provider_index /
# get_provider_for (api_url, provider_url, api_key, headers, request_options,
# concurrent_models), favicons (provider_url, models_url, model_info_url),
# model_info (models_url, model_info_url), config (reset_epoch) and
# build_model_registry (archived, auto_archive). Model keys are read by
# build_model_registry (name, hf_id, api_url, request_options, archived,
# auto_archive, MODEL_METADATA_KEYS), favicons (api_url) and config
# (reset_epoch).
MODELS_ROOT_KEYS = KeySpec(("providers",))
PROVIDER_KEYS = KeySpec(
    ("name", "api_url", "models"),
    (
        "api_key", "provider_url", "models_url", "model_info_url",
        "concurrent_models", "headers", "request_options", "archived",
        "auto_archive", "reset_epoch",
    ),
)
MODEL_KEYS = KeySpec(
    ("id",),
    (
        "name", "hf_id", "api_url", "request_options", "archived",
        "auto_archive", "reset_epoch", *MODEL_METADATA_KEYS,
    ),
)

# audits.yaml. normalize_audit_suites() reads the suite keys directly.
AUDIT_ROOT_KEYS = KeySpec(("audit",))
AUDIT_KEYS = KeySpec(("enabled", "interval"), ("suites",))
AUDIT_SUITE_KEYS = KeySpec(
    ("url", "enabled", "stream", "count"),
    ("skip_reasoning", "reasoning_effort", "only"),
)


def _join_key(path: str, key) -> str:
    return f"{path}.{key}" if path else str(key)


def _key_error(prefix: str, path: str, key) -> ValueError:
    return ValueError(f"{prefix} unknown key {_join_key(path, key)!r}")


def _reject_unknown_keys(prefix: str, path: str, mapping: dict, spec: KeySpec) -> None:
    allowed = spec.allowed
    for key in mapping:
        if key not in allowed:
            raise _key_error(prefix, path, key)


def _check_keys(prefix: str, path: str, mapping: dict, spec: KeySpec) -> None:
    """Require ``spec.required`` and reject any key outside ``spec.allowed``."""
    for key in spec.required:
        if key not in mapping:
            raise ValueError(f"{prefix} {_join_key(path, key)} is required")
    _reject_unknown_keys(prefix, path, mapping, spec)


def parse_duration(value: str | int, *, raise_on_invalid: bool = True) -> int | None:
    """Parse a duration string (e.g. '2d', '3h', '1w', '1mo') to seconds.

    Units: s=seconds, m=minutes, h=hours, d=days, w=weeks, mo=30-day-months.
    Bare integers are treated as seconds.
    If raise_on_invalid=False, returns None instead of raising ValueError.
    """
    if isinstance(value, int):
        return value
    m = _DURATION_RE.match(str(value).strip())
    if not m:
        if raise_on_invalid:
            raise ValueError(f"Invalid duration '{value}' - use <number><s|m|h|d|w|mo> (e.g. 2d, 3h, 1w, 1mo)")
        return None
    return int(m.group(1)) * _DURATION_UNITS[m.group(2).lower()]


# ── Scalar, mapping and list helpers ───────────────────────────────────────


def _validate_mapping(path: str, value, *, prefix: str = "app.yaml:"):
    if not isinstance(value, dict):
        raise ValueError(f"{prefix} {path} must be a mapping")


def _validate_string(path: str, value, *, allow_empty: bool = False, prefix: str = "app.yaml:"):
    if not isinstance(value, str):
        raise ValueError(f"{prefix} {path} must be a string")
    if not allow_empty and not value.strip():
        raise ValueError(f"{prefix} {path} must not be empty")


def _validate_bool(path: str, value, *, prefix: str = "app.yaml:"):
    if not isinstance(value, bool):
        raise ValueError(f"{prefix} {path} must be true or false")


def _validate_number(path: str, value, *, min_value: float | None = None, inclusive: bool = True, prefix: str = "app.yaml:"):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{prefix} {path} must be a finite number")
    if min_value is not None:
        valid = value >= min_value if inclusive else value > min_value
        if not valid:
            op = ">=" if inclusive else ">"
            raise ValueError(f"{prefix} {path} must be {op} {min_value:g} (got {value})")


def _validate_int(path: str, value, *, min_value: int | None = None,
                  max_value: int | None = None, prefix: str = "app.yaml:"):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{prefix} {path} must be an integer")
    if min_value is not None and value < min_value:
        raise ValueError(f"{prefix} {path} must be >= {min_value} (got {value})")
    if max_value is not None and value > max_value:
        raise ValueError(f"{prefix} {path} must be <= {max_value} (got {value})")


def _validate_string_list(path: str, value, *, min_len: int = 0, prefix: str = "app.yaml:"):
    if not isinstance(value, list):
        raise ValueError(f"{prefix} {path} must be a list")
    if len(value) < min_len:
        raise ValueError(f"{prefix} {path} must contain at least {min_len} item(s)")
    for idx, item in enumerate(value):
        _validate_string(f"{path}[{idx}]", item, prefix=prefix)


def _validate_positive_duration(path: str, value) -> int:
    """Validate a positive duration entry and return its seconds.

    A YAML ``true``/``false`` is an ``int`` in Python, so it is rejected before
    ``parse_duration`` would read it as a bare second count.
    """
    if isinstance(value, bool):
        raise ValueError(f"app.yaml: {path} must be a duration, not a boolean")
    try:
        seconds = parse_duration(value)
    except ValueError as e:
        raise ValueError(f"app.yaml: {path} is invalid: {e}") from e
    if seconds <= 0:
        raise ValueError(f"app.yaml: {path} must be > 0 seconds")
    return seconds


def _score_weight_keys(section_name: str) -> tuple[str, ...]:
    """The result keys one score section weights - owned by ``stats``.

    ``compute_consistency_score`` / ``compute_speed_score`` look weights up by
    these result keys, so a config key outside the set (e.g. ``ttft`` instead
    of ``ttft_ms``) was silently dropped and the score collapsed to None. The
    import is lazy: config is loaded by main at import time, and this keeps
    the validator from becoming a new top-level config -> stats edge.
    """
    from backend import stats

    table = stats._CONSISTENCY_METRICS if section_name == "consistency" else stats._SPEED_METRICS
    return tuple(table)


# ── app.yaml ───────────────────────────────────────────────────────────────


def validate_app_config(cfg: dict):
    """Validate app.yaml structure - key presence, value types, and ranges.

    The accepted ``app.log_level`` vocabulary belongs to ``state``, not this
    module, so the loader composes this structural check with
    ``validate_log_level(level, state.CONSOLE_LOG_LEVELS)``. Keeping the
    vocabulary out of the pure document validator avoids a second owner.

    Raises ValueError with a descriptive message on the first problem found.
    Called after loading so the app fails fast with a clear error.
    """
    if not isinstance(cfg, dict):
        raise ValueError(f"app.yaml: root must be a mapping (got {type(cfg).__name__})")
    missing = _REQUIRED_SECTIONS - set(cfg)
    if missing:
        raise ValueError(f"app.yaml: missing required sections: {', '.join(sorted(missing))}")
    _reject_unknown_keys("app.yaml:", "", cfg, APP_KEYS["root"])
    for section in _REQUIRED_SECTIONS - {"time_ranges"}:
        _validate_mapping(section, cfg[section])

    _validate_app_section(cfg["app"])
    _validate_testing_section(cfg["testing"])
    _validate_metrics_section(cfg["metrics"])
    _validate_stalls_section(cfg["stalls"])
    _validate_auto_archive_section(cfg["auto_archive"])
    _validate_server_section(cfg["server"])
    _validate_websocket_section(cfg["websocket"])
    _validate_notifications_section(cfg["notifications"])
    _validate_color_thresholds_section(cfg["color_thresholds"], cfg["notifications"])
    _validate_scores_section(cfg["scores"])
    _validate_time_ranges_section(cfg["time_ranges"])


def _validate_app_section(app: dict) -> None:
    _check_keys("app.yaml:", "app", app, APP_KEYS["app"])
    for key in APP_KEYS["app"].required:
        if key in ("description", "static_url_prefix"):
            _validate_string(f"app.{key}", app[key], allow_empty=True)
        elif key == "debug":
            _validate_bool(f"app.{key}", app[key])
        else:
            _validate_string(f"app.{key}", app[key])


def validate_log_level(level: str, log_levels: dict[str, int]) -> None:
    """Validate ``app.log_level`` against the owner-supplied vocabulary.

    ``log_levels`` is ``state.CONSOLE_LOG_LEVELS`` passed by the loader. The
    mapping is injected instead of imported so this module stays free of a
    backend ``state`` edge while still validating against the single owner.
    """
    _validate_string("app.log_level", level)
    accepted = tuple(log_levels)
    if level.lower() not in accepted:
        raise ValueError(f"app.yaml: app.log_level must be one of {', '.join(accepted)} (got {level!r})")


def _validate_testing_section(testing: dict) -> None:
    # The retired audit sub-key keeps its dedicated message instead of being
    # reported as a generic unknown key: it moved to audits.yaml.
    if "audit" in testing:
        raise ValueError("app.yaml: testing.audit is no longer supported - move audit config to audits.yaml")
    _check_keys("app.yaml:", "testing", testing, APP_KEYS["testing"])
    _validate_int("testing.max_retries", testing["max_retries"], min_value=0)
    _validate_number("testing.initial_delay", testing["initial_delay"], min_value=0)
    _validate_number("testing.retry_delay", testing["retry_delay"], min_value=0)
    _validate_number("testing.stream_activity_timeout", testing["stream_activity_timeout"], min_value=0, inclusive=False)
    _validate_number("testing.timeout", testing["timeout"], min_value=10)
    _validate_int("testing.max_event_bytes", testing["max_event_bytes"], min_value=1024)
    _validate_int("testing.max_concurrent_tests", testing["max_concurrent_tests"], min_value=1)
    _validate_benchmark_section(testing["benchmark"])
    _validate_health_check_section(testing["health_check"])
    _validate_probe_section(testing["probe"])


def _validate_benchmark_section(bench) -> None:
    _validate_mapping("testing.benchmark", bench)
    _check_keys("app.yaml:", "testing.benchmark", bench, APP_KEYS["testing.benchmark"])
    _validate_int("testing.benchmark.interval", bench["interval"], min_value=60)
    _validate_int("testing.benchmark.target_total_tokens", bench["target_total_tokens"], min_value=1)
    _validate_int("testing.benchmark.min_tokens", bench["min_tokens"], min_value=0)
    _validate_int("testing.benchmark.min_chunks", bench["min_chunks"], min_value=0)
    _validate_bool("testing.benchmark.stagger", bench["stagger"])
    thinking_budget = bench.get("anthropic_thinking_budget")
    if thinking_budget is not None:
        _validate_int("testing.benchmark.anthropic_thinking_budget", thinking_budget, min_value=0)
    prompts = bench["prompts"]
    _validate_mapping("testing.benchmark.prompts", prompts)
    _check_keys("app.yaml:", "testing.benchmark.prompts", prompts, APP_KEYS["testing.benchmark.prompts"])
    _validate_string("testing.benchmark.prompts.suffix", prompts["suffix"], allow_empty=True)


def _validate_health_check_section(health) -> None:
    _validate_mapping("testing.health_check", health)
    _check_keys("app.yaml:", "testing.health_check", health, APP_KEYS["testing.health_check"])
    _validate_bool("testing.health_check.enabled", health["enabled"])
    _validate_int("testing.health_check.interval", health["interval"], min_value=1)
    _validate_int("testing.health_check.max_tokens", health["max_tokens"], min_value=1)
    _validate_string_list("testing.health_check.prompts", health["prompts"], min_len=1)


def _validate_probe_section(probe) -> None:
    _validate_mapping("testing.probe", probe)
    _check_keys("app.yaml:", "testing.probe", probe, APP_KEYS["testing.probe"])
    _validate_bool("testing.probe.enabled", probe["enabled"])
    _validate_int("testing.probe.interval", probe["interval"], min_value=60)
    _validate_int("testing.probe.retry_backoff", probe["retry_backoff"], min_value=1)
    _validate_int("testing.probe.max_tokens", probe["max_tokens"], min_value=1)


def _validate_metrics_section(metrics: dict) -> None:
    _check_keys("app.yaml:", "metrics", metrics, APP_KEYS["metrics"])
    _validate_int("metrics.retention_days", metrics["retention_days"], min_value=1)
    # Reclamation trigger and per-pass bound: percent of page_count that may be
    # free before cleanup runs incremental_vacuum, and the maximum fraction of
    # the file one pass may reclaim. 0 disables reclamation outright.
    _validate_int("metrics.vacuum_freelist_pct", metrics["vacuum_freelist_pct"],
                  min_value=0, max_value=100)
    # Archived models are exempt from retention_days, so this is the only bound
    # on their rows. ``null`` is the sole opt-out (keep them forever); any other
    # value is a positive number of days. Zero/negative would delete the row the
    # archive just preserved, so they are rejected rather than clamped.
    archived_days = metrics["archived_retention_days"]
    if archived_days is not None:
        _validate_number("metrics.archived_retention_days", archived_days, min_value=0, inclusive=False)
    _validate_number("metrics.uptime_window", metrics["uptime_window"], min_value=0, inclusive=False)
    _validate_int("metrics.min_data_points_score", metrics["min_data_points_score"], min_value=1)
    _validate_int("metrics.min_data_points_trend", metrics["min_data_points_trend"], min_value=1)
    _validate_int("metrics.history_query_limit", metrics["history_query_limit"], min_value=1)
    _validate_number("metrics.provider_fetch_ttl", metrics["provider_fetch_ttl"], min_value=0)
    _validate_int("metrics.cleanup_interval", metrics["cleanup_interval"], min_value=60)
    _validate_number("metrics.write_batch_interval", metrics["write_batch_interval"], min_value=0.1)
    _validate_int("metrics.write_batch_max_buffer", metrics["write_batch_max_buffer"], min_value=1)
    _validate_int("metrics.write_batch_max_pending", metrics["write_batch_max_pending"], min_value=1)
    # The hard capacity bound must admit at least one full flush trigger,
    # otherwise the batcher would reject rows it is configured to batch.
    if metrics["write_batch_max_pending"] < metrics["write_batch_max_buffer"]:
        raise ValueError(
            "app.yaml: metrics.write_batch_max_pending must be >= "
            f"metrics.write_batch_max_buffer (got {metrics['write_batch_max_pending']} < "
            f"{metrics['write_batch_max_buffer']})"
        )
    _validate_positive_duration("metrics.recent_history", metrics["recent_history"])


def _validate_stalls_section(stalls: dict) -> None:
    _check_keys("app.yaml:", "stalls", stalls, APP_KEYS["stalls"])
    for key in APP_KEYS["stalls"].required:
        _validate_number(f"stalls.{key}", stalls[key], min_value=0, inclusive=False)


def _validate_auto_archive_section(auto_archive: dict) -> None:
    _validate_mapping("auto_archive", auto_archive)
    _check_keys("app.yaml:", "auto_archive", auto_archive, APP_KEYS["auto_archive"])
    _validate_bool("auto_archive.enabled", auto_archive["enabled"])
    _validate_positive_duration("auto_archive.offline_duration", auto_archive["offline_duration"])


def _validate_server_section(server: dict) -> None:
    _check_keys("app.yaml:", "server", server, APP_KEYS["server"])
    _validate_int("server.max_connections", server["max_connections"], min_value=1)
    _validate_number("server.http_connect_timeout", server["http_connect_timeout"], min_value=0, inclusive=False)
    _validate_int("server.http_pool_max", server["http_pool_max"], min_value=1)


def _validate_websocket_section(websocket: dict) -> None:
    _check_keys("app.yaml:", "websocket", websocket, APP_KEYS["websocket"])
    _validate_string_list("websocket.allowed_origins", websocket["allowed_origins"])


def _validate_notifications_section(notif: dict) -> None:
    _check_keys("app.yaml:", "notifications", notif, APP_KEYS["notifications"])
    _validate_bool("notifications.enabled", notif["enabled"])
    _validate_number("notifications.webhook_timeout", notif["webhook_timeout"], min_value=0, inclusive=False)
    _validate_int("notifications.push_ttl", notif["push_ttl"], min_value=0)
    _validate_notification_events(notif["events"])
    for key in ("degraded_tps_tier", "degraded_ttft_tier"):
        _validate_int(f"notifications.{key}", notif[key], min_value=0)
    _validate_int("notifications.metric_cooldown_seconds", notif["metric_cooldown_seconds"], min_value=0)
    _validate_int("notifications.cooldown_max_entries", notif["cooldown_max_entries"], min_value=1)
    _validate_int("notifications.status_cooldown_seconds", notif["status_cooldown_seconds"], min_value=0)
    _validate_notification_in_app(notif["in_app"])
    _validate_notification_push(notif["push"])
    _validate_notification_rate_limits(notif["rate_limits"])
    _validate_notification_webhooks(notif)


def _validate_notification_events(events) -> None:
    _validate_mapping("notifications.events", events)
    _check_keys("app.yaml:", "notifications.events", events, APP_KEYS["notifications.events"])
    for key in APP_KEYS["notifications.events"].required:
        _validate_bool(f"notifications.events.{key}", events[key])


def _validate_notification_in_app(in_app) -> None:
    _validate_mapping("notifications.in_app", in_app)
    _check_keys("app.yaml:", "notifications.in_app", in_app, APP_KEYS["notifications.in_app"])
    _validate_bool("notifications.in_app.enabled", in_app["enabled"])
    _validate_int("notifications.in_app.toast_duration_ms", in_app["toast_duration_ms"], min_value=0)
    _validate_int("notifications.in_app.history_size", in_app["history_size"], min_value=1)
    _validate_int("notifications.in_app.retention_days", in_app["retention_days"], min_value=1)
    _validate_int("notifications.in_app.api_response_cap", in_app["api_response_cap"], min_value=1)


def _validate_notification_push(push_limits) -> None:
    _validate_mapping("notifications.push", push_limits)
    _check_keys("app.yaml:", "notifications.push", push_limits, APP_KEYS["notifications.push"])
    _validate_int("notifications.push.max_per_client", push_limits["max_per_client"], min_value=1)
    _validate_int("notifications.push.max_total", push_limits["max_total"], min_value=1)
    _validate_int("notifications.push.retention_days", push_limits["retention_days"], min_value=1)
    _validate_int("notifications.push.dispatch_concurrency", push_limits["dispatch_concurrency"], min_value=1)
    _validate_number("notifications.push.dispatch_timeout", push_limits["dispatch_timeout"], min_value=0, inclusive=False)


def _validate_notification_rate_limits(rate_limits) -> None:
    _validate_mapping("notifications.rate_limits", rate_limits)
    _check_keys("app.yaml:", "notifications.rate_limits", rate_limits, APP_KEYS["notifications.rate_limits"])
    for key in APP_KEYS["notifications.rate_limits"].required:
        _validate_int(f"notifications.rate_limits.{key}", rate_limits[key], min_value=1)


def _validate_notification_webhooks(notif: dict) -> None:
    webhooks = notif["webhooks"]
    if not isinstance(webhooks, list):
        raise ValueError("app.yaml: notifications.webhooks must be a list")
    for idx, webhook in enumerate(webhooks):
        path = f"notifications.webhooks[{idx}]"
        _validate_mapping(path, webhook)
        _check_keys("app.yaml:", path, webhook, APP_KEYS["notifications.webhooks"])
        _validate_string(f"{path}.url", webhook["url"])
        if "name" in webhook:
            _validate_string(f"{path}.name", webhook["name"])
        if "secret" in webhook:
            _validate_string(f"{path}.secret", webhook["secret"], allow_empty=True)
        if "filters" in webhook:
            _validate_webhook_filters(idx, webhook["filters"])
        if "events" in webhook:
            _validate_webhook_events(idx, webhook["events"])


def _validate_webhook_filters(idx: int, filters) -> None:
    path = f"notifications.webhooks[{idx}].filters"
    _validate_mapping(path, filters)
    _check_keys("app.yaml:", path, filters, APP_KEYS["notifications.webhooks.filters"])
    for key in APP_KEYS["notifications.webhooks.filters"].optional:
        if key in filters:
            _validate_string_list(f"{path}.{key}", filters[key])


def _validate_webhook_events(idx: int, events) -> None:
    """Validate a per-webhook event toggle map against the notification vocabulary.

    ``notifications._dispatch_webhooks`` looks each key up by the runtime event
    type, so the accepted names are ``state.EVENT_LABELS`` - the same owner the
    payload and the frontend labels use. The import is lazy for the same reason
    ``_score_weight_keys`` imports ``stats`` lazily: this module stays free of a
    load-time backend edge.
    """
    from backend.state import EVENT_LABELS

    path = f"notifications.webhooks[{idx}].events"
    _validate_mapping(path, events)
    for event_type, enabled in events.items():
        _validate_string(f"{path} key", event_type)
        if event_type not in EVENT_LABELS:
            raise _key_error("app.yaml:", path, event_type)
        _validate_bool(f"{path}.{event_type}", enabled)


def _validate_color_thresholds_section(color_thresholds: dict, notif: dict) -> None:
    _check_keys("app.yaml:", "color_thresholds", color_thresholds, APP_KEYS["color_thresholds"])
    tiers = color_thresholds["tiers"]
    if not isinstance(tiers, list) or len(tiers) < 2:
        raise ValueError("app.yaml: color_thresholds.tiers must contain at least 2 tiers")
    for idx, tier in enumerate(tiers):
        path = f"color_thresholds.tiers[{idx}]"
        _validate_mapping(path, tier)
        _check_keys("app.yaml:", path, tier, APP_KEYS["color_thresholds.tiers"])
        for key in APP_KEYS["color_thresholds.tiers"].required:
            _validate_string(f"{path}.{key}", tier[key])
    max_tier_idx = len(tiers) - 1
    if notif["degraded_tps_tier"] > max_tier_idx or notif["degraded_ttft_tier"] > max_tier_idx:
        raise ValueError(f"app.yaml: notification degraded tier indexes must be between 0 and {max_tier_idx}")
    for metric in COLOR_METRIC_KEYS:
        _validate_color_metric(metric, color_thresholds, len(tiers))


def _validate_color_metric(metric: str, color_thresholds: dict, tier_count: int) -> None:
    metric_cfg = color_thresholds[metric]
    _validate_mapping(f"color_thresholds.{metric}", metric_cfg)
    _check_keys("app.yaml:", f"color_thresholds.{metric}", metric_cfg, APP_KEYS["color_thresholds.metric"])
    _validate_bool(f"color_thresholds.{metric}.higher_is_better", metric_cfg["higher_is_better"])
    thresholds = metric_cfg["thresholds"]
    if not isinstance(thresholds, list) or len(thresholds) != tier_count:
        raise ValueError(f"app.yaml: color_thresholds.{metric}.thresholds must have {tier_count} values")
    for idx, threshold in enumerate(thresholds):
        _validate_number(f"color_thresholds.{metric}.thresholds[{idx}]", threshold)


def _validate_scores_section(scores: dict) -> None:
    _validate_mapping("scores", scores)
    _check_keys("app.yaml:", "scores", scores, APP_KEYS["scores"])
    for section_name in ("consistency", "speed"):
        _validate_score_weights(section_name, scores[section_name])
    _validate_reliability_weights(scores["reliability"])


def _validate_score_weights(section_name: str, section) -> None:
    _validate_mapping(f"scores.{section_name}", section)
    _check_keys("app.yaml:", f"scores.{section_name}", section, APP_KEYS["scores.section"])
    weights = section["weights"]
    _validate_mapping(f"scores.{section_name}.weights", weights)
    if not weights:
        raise ValueError(f"app.yaml: scores.{section_name}.weights must not be empty")
    expected = _score_weight_keys(section_name)
    missing = [key for key in expected if key not in weights]
    if missing:
        raise ValueError(f"app.yaml: scores.{section_name}.weights.{missing[0]} is required")
    unknown = [key for key in weights if key not in expected]
    if unknown:
        raise ValueError(
            f"app.yaml: scores.{section_name}.weights.{unknown[0]} is not a result key "
            f"used by {section_name} scoring (expected: {', '.join(expected)})"
        )
    for key, weight in weights.items():
        _validate_string(f"scores.{section_name}.weights key", key)
        _validate_number(f"scores.{section_name}.weights.{key}", weight, min_value=0)
    total = sum(weights.values())
    if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-9):
        # ``repr`` keeps the actual float: ``:g`` printed a 2e-9 violation as
        # "(got 1)", hiding the value the operator needs to correct.
        raise ValueError(
            f"app.yaml: scores.{section_name}.weights must sum to 1.0 "
            f"(got {total!r})"
        )


def _validate_reliability_weights(reliability) -> None:
    _validate_mapping("scores.reliability", reliability)
    _check_keys("app.yaml:", "scores.reliability", reliability, APP_KEYS["scores.reliability"])
    for key in APP_KEYS["scores.reliability"].required:
        _validate_number(f"scores.reliability.{key}", reliability[key], min_value=0)
        if reliability[key] > 1:
            raise ValueError(
                f"app.yaml: scores.reliability.{key} must be <= 1 (got {reliability[key]})"
            )
    total = reliability["availability_weight"] + reliability["quality_weight"]
    if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-9):
        raise ValueError(
            f"app.yaml: scores.reliability.availability_weight + quality_weight "
            f"must sum to 1.0 (got {total!r})"
        )


def _validate_time_ranges_section(time_ranges) -> None:
    if not isinstance(time_ranges, list) or not time_ranges:
        raise ValueError("app.yaml: time_ranges must be a non-empty list")
    # The open-ended "All" range is the one non-duration key the frontend knows:
    # it sends no `since`, and its `seconds` must stay null because there is no
    # window to aggregate over. Exactly one is allowed.
    max_ranges = 0
    for idx, entry in enumerate(time_ranges):
        _validate_mapping(f"time_ranges[{idx}]", entry)
        _check_keys("app.yaml:", f"time_ranges[{idx}]", entry, APP_KEYS["time_ranges"])
        for key in APP_KEYS["time_ranges"].required:
            _validate_string(f"time_ranges[{idx}].{key}", entry[key])
        if entry["key"] == TIME_RANGE_MAX_KEY:
            max_ranges += 1
            if max_ranges > 1:
                raise ValueError(
                    f"app.yaml: time_ranges may contain only one {TIME_RANGE_MAX_KEY!r} entry "
                    f"(duplicate at time_ranges[{idx}])"
                )
            if entry.get("seconds") is not None:
                raise ValueError(
                    f"app.yaml: time_ranges[{idx}].seconds must be absent or null for the "
                    f"{TIME_RANGE_MAX_KEY!r} range (there is no window to measure)"
                )
        else:
            _validate_duration_range(idx, entry)
        _validate_time_range_flags(idx, entry)
    _validate_time_range_defaults(time_ranges)


def _validate_duration_range(idx: int, entry) -> None:
    seconds = parse_duration(entry["key"], raise_on_invalid=False)
    if seconds is None or seconds <= 0:
        raise ValueError(
            f"app.yaml: time_ranges[{idx}].key must be a positive duration "
            f"or the open-ended {TIME_RANGE_MAX_KEY!r}"
        )
    if "seconds" in entry and entry["seconds"] is not None:
        _validate_int(f"time_ranges[{idx}].seconds", entry["seconds"], min_value=1)
        if entry["seconds"] != seconds:
            raise ValueError(
                f"app.yaml: time_ranges[{idx}].seconds must equal the duration in "
                f"key {entry['key']!r} ({seconds}s, got {entry['seconds']})"
            )


def _validate_time_range_flags(idx: int, entry) -> None:
    for flag in TIME_RANGE_DEFAULT_FLAGS.values():
        if flag in entry:
            _validate_bool(f"time_ranges[{idx}].{flag}", entry[flag])


def _validate_time_range_defaults(time_ranges) -> None:
    for flag in TIME_RANGE_DEFAULT_FLAGS.values():
        owners = [entry["key"] for entry in time_ranges if entry.get(flag) is True]
        if len(owners) != 1:
            raise ValueError(
                f"app.yaml: time_ranges must set {flag} on exactly one entry "
                f"(found {len(owners)}: {', '.join(owners) or 'none'})"
            )


# ── audits.yaml ────────────────────────────────────────────────────────────


def validate_audits_config(doc) -> dict:
    """Validate the audits.yaml document and return its ``audit`` section.

    Absence is the caller's concern: only a missing file disables auditing. A
    present document must be a mapping; an empty document or an explicit
    ``audit:`` null means "not configured". Anything else must match the
    documented structure, and every failure is a ValueError naming the file,
    the same contract app.yaml/models.yaml follow. Audits are the one optional
    document, so a ``None`` root (empty file) is "not configured" rather than a
    type error.
    """
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise ValueError(f"audits.yaml: root must be a mapping (got {type(doc).__name__})")
    if not doc:
        return {}
    if "audit" not in doc:
        raise ValueError("audits.yaml: audit section is required when the file is not empty")
    _reject_unknown_keys("audits.yaml:", "", doc, AUDIT_ROOT_KEYS)
    cfg = doc["audit"]
    if cfg is None:
        return {}
    _validate_mapping("audit", cfg, prefix="audits.yaml:")
    if not cfg:
        return {}
    _check_keys("audits.yaml:", "audit", cfg, AUDIT_KEYS)
    _validate_bool("audits.audit.enabled", cfg["enabled"], prefix="audits.yaml:")
    _validate_int("audits.audit.interval", cfg["interval"], min_value=60, prefix="audits.yaml:")
    _validate_audit_suites(cfg)
    return cfg


def _validate_audit_suites(cfg: dict) -> None:
    suites = cfg.get("suites")
    if suites is None:
        # An enabled audit with no suites would advertise a cadence in
        # /api/config and never dispatch anything: no runner, no result, no
        # log. Require the dict that makes the section actionable.
        if cfg["enabled"]:
            raise ValueError(
                "audits.yaml: audits.audit.suites is required when audit is enabled "
                "(set enabled: false to disable auditing without suites)"
            )
        return
    _validate_mapping("audits.audit.suites", suites, prefix="audits.yaml:")
    if not suites:
        raise ValueError("audits.yaml: audits.audit.suites must contain at least one suite")
    for suite_name, suite_cfg in suites.items():
        _validate_audit_suite(suite_name, suite_cfg)
    if cfg["enabled"] and not any(s["enabled"] for s in suites.values()):
        raise ValueError(
            "audits.yaml: audits.audit.suites must enable at least one suite when audit is enabled"
        )


def _validate_audit_suite(suite_name: str, suite_cfg) -> None:
    path = f"audits.audit.suites.{suite_name}"
    _validate_mapping(path, suite_cfg, prefix="audits.yaml:")
    _check_keys("audits.yaml:", path, suite_cfg, AUDIT_SUITE_KEYS)
    _validate_bool(f"audits.audit.suites.{suite_name}.enabled", suite_cfg["enabled"], prefix="audits.yaml:")
    _validate_bool(f"audits.audit.suites.{suite_name}.stream", suite_cfg["stream"], prefix="audits.yaml:")
    _validate_int(f"audits.audit.suites.{suite_name}.count", suite_cfg["count"], min_value=1, prefix="audits.yaml:")
    _validate_string(f"audits.audit.suites.{suite_name}.url", suite_cfg["url"], prefix="audits.yaml:")
    if "skip_reasoning" in suite_cfg:
        _validate_bool(f"audits.audit.suites.{suite_name}.skip_reasoning", suite_cfg["skip_reasoning"], prefix="audits.yaml:")
    if (
        "reasoning_effort" in suite_cfg
        and suite_cfg["reasoning_effort"] is not None
        and suite_cfg["reasoning_effort"] not in ("low", "medium", "high")
    ):
        raise ValueError(f"audits.audit.suites.{suite_name}.reasoning_effort must be low/medium/high or null")
    if "only" in suite_cfg and suite_cfg["only"] is not None:
        _validate_string(f"audits.audit.suites.{suite_name}.only", suite_cfg["only"], prefix="audits.yaml:")


# ── models.yaml ────────────────────────────────────────────────────────────

_PROVIDER_NAME_GLOB_CHARS = frozenset(("*", "?", "[", "]"))
_PROVIDER_NAME_PATH_SEPARATORS = frozenset(("/", "\\"))
_PROVIDER_NAME_CONTROL_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp"))


def _provider_name_error(idx: int, rule: str, detail: str) -> ValueError:
    return ValueError(f"models.yaml: providers[{idx}].name violates rule {rule!r}: {detail}")


def _validate_provider_name(idx: int, name: str) -> None:
    """Enforce the full provider-name contract at the config trust boundary.

    A provider name is a filename stem and a wire-protocol token: it is used
    in the comma-separated ``?providers=`` filter and in the favicon cache
    filename. Every model key is ``provider + "::" + model_id``, so the name is
    also one half of a primary key. Rejecting here (instead of rewriting) keeps
    the configured name, the model keys, and the cache identity identical.
    """
    if not name.strip():
        raise _provider_name_error(idx, "non-empty", "provider names must not be blank")
    if "::" in name:
        # With "::" in a provider name, ``A`` + ``B::m`` and ``A::B`` + ``m``
        # both compose ``A::B::m``: the registry, model_cache, model_info and
        # the scheduler collapse two entries into one id. Forbidding the
        # separator here makes the first-separator split exact, so model ids
        # that contain "::" stay legal.
        raise _provider_name_error(
            idx, "no model-key separator",
            "'::' separates the provider from the model id in every model key",
        )
    if "," in name:
        raise _provider_name_error(
            idx, "no comma",
            "a comma splits the ?providers=A,B filter into two providers",
        )
    for ch in name:
        if unicodedata.category(ch) in _PROVIDER_NAME_CONTROL_CATEGORIES:
            raise _provider_name_error(
                idx, "no control characters",
                "control/format/line-separator characters are not allowed",
            )
    if name != name.strip():
        # ``?providers=`` trims tokens, so a padded name can never be selected.
        raise _provider_name_error(
            idx, "no surrounding whitespace",
            "leading/trailing whitespace would make the name unaddressable through ?providers=",
        )
    for ch in name:
        if ch in _PROVIDER_NAME_PATH_SEPARATORS:
            raise _provider_name_error(idx, "no path separators", "'/' and '\\' are not allowed")
    if ".." in name:
        raise _provider_name_error(idx, "no parent traversal", "consecutive dots ('..') are not allowed")
    for ch in name:
        if ch in _PROVIDER_NAME_GLOB_CHARS:
            raise _provider_name_error(
                idx, "no glob metacharacters",
                "'*', '?', '[' and ']' are not allowed",
            )
    if not name.isprintable():
        raise _provider_name_error(idx, "printable", "only printable characters are allowed")


_REQUEST_OPTION_KEYS = frozenset(("max_tokens", "token_param", "stream_options", "logprobs"))
_TOKEN_PARAM_VALUES = frozenset(("both", "completion", "legacy"))


def _validate_headers(path: str, headers) -> None:
    """Validate the provider ``headers`` block against its consumer.

    ``streaming._build_stream_request`` iterates ``provider["headers"].items()``
    and passes the result to httpx, so a string block raises on the first test
    and a non-string value raises inside httpx. Error text names the file path
    and the offending header.
    """
    _validate_mapping(path, headers, prefix="models.yaml:")
    for name, value in headers.items():
        _validate_string(f"{path} header name", name, prefix="models.yaml:")
        if not name.strip():
            raise ValueError(f"models.yaml: {path} header names must not be blank")
        _validate_string(f"{path}.{name}", value, allow_empty=True, prefix="models.yaml:")


def _validate_request_options(path: str, options) -> None:
    """Validate a provider/model ``request_options`` block against ``_build_stream_request``.

    The consumer reads ``max_tokens``, ``token_param``, ``stream_options`` and
    ``logprobs`` with ``.get``; an unknown key is silently ignored, a string
    ``max_tokens`` reaches ``extract_completion_tokens`` and raises, and a
    quoted ``"false"`` is truthy. Rejecting here keeps the accepted vocabulary
    and the consumer identical.
    """
    _validate_mapping(path, options, prefix="models.yaml:")
    unknown = [key for key in options if key not in _REQUEST_OPTION_KEYS]
    if unknown:
        raise ValueError(
            f"models.yaml: {path}.{unknown[0]} is not a supported request option "
            f"(expected: {', '.join(sorted(_REQUEST_OPTION_KEYS))})"
        )
    if "max_tokens" in options and options["max_tokens"] is not None:
        _validate_int(f"{path}.max_tokens", options["max_tokens"], min_value=1, prefix="models.yaml:")
    for flag in ("stream_options", "logprobs"):
        if flag in options:
            _validate_bool(f"{path}.{flag}", options[flag], prefix="models.yaml:")
    if "token_param" in options:
        value = options["token_param"]
        if not isinstance(value, str) or value not in _TOKEN_PARAM_VALUES:
            raise ValueError(
                f"models.yaml: {path}.token_param must be one of "
                f"{', '.join(sorted(_TOKEN_PARAM_VALUES))}"
            )


def validate_models_config(cfg: dict) -> None:
    """Validate models.yaml structure - provider/model field presence, types, and uniqueness."""
    if not isinstance(cfg, dict):
        raise ValueError(f"models.yaml: root must be a mapping (got {type(cfg).__name__})")
    _check_keys("models.yaml:", "", cfg, MODELS_ROOT_KEYS)
    providers = cfg["providers"]
    if not isinstance(providers, list):
        raise ValueError("models.yaml: providers must be a list")
    if not providers:
        raise ValueError("models.yaml: providers must contain at least one provider")
    seen_provider_names: set[str] = set()
    for idx, provider in enumerate(providers):
        _validate_provider_entry(idx, provider, seen_provider_names)


def validate_benchmark_stagger(app_cfg: dict, models_cfg: dict) -> None:
    """Reject a stagger interval that cannot give every model its 2.5 minutes.

    Runs before ``backend.config`` mutates ``c`` or the registry, so a rejected
    reload cannot serve the new cadence. Archived models still count.
    """
    bench = app_cfg["testing"]["benchmark"]
    if not bench["stagger"]:
        return
    n_models = sum(len(provider.get("models", [])) for provider in models_cfg.get("providers", []))
    if not n_models:
        return
    min_interval = n_models * 150
    if bench["interval"] < min_interval:
        raise ValueError(
            f"app.yaml: testing.benchmark.interval ({bench['interval']}s) too short for stagger "
            f"with {n_models} models - need >= {min_interval}s "
            f"({n_models} models × 2.5 min each). "
            f"Increase testing.benchmark.interval or disable stagger."
        )


def _validate_provider_entry(idx: int, provider, seen_provider_names: set[str]) -> None:
    _validate_mapping(f"models.providers[{idx}]", provider, prefix="models.yaml:")
    _check_keys("models.yaml:", f"providers[{idx}]", provider, PROVIDER_KEYS)
    for key in ("name", "api_url"):
        _validate_string(f"models.providers[{idx}].{key}", provider[key], prefix="models.yaml:")
    # ``bool("false")`` is True: models.build_model_registry archives on
    # truthiness, and config.apply_reset_epochs compares ``is True``. Only a
    # real YAML boolean can express the directive, so a quoted/1/0 value is
    # rejected instead of silently flipped or dropped.
    for flag in ("archived", "auto_archive", "reset_epoch"):
        if flag in provider:
            _validate_bool(f"providers[{idx}].{flag}", provider[flag], prefix="models.yaml:")
    p_name = provider["name"]
    _validate_provider_name(idx, p_name)
    if p_name in seen_provider_names:
        raise ValueError(f"models.yaml: duplicate provider name {p_name!r} - provider names must be unique")
    seen_provider_names.add(p_name)
    if "api_key" in provider:
        _validate_string(f"models.providers[{idx}].api_key", provider["api_key"], allow_empty=True, prefix="models.yaml:")
    if "headers" in provider:
        _validate_headers(f"models.providers[{idx}].headers", provider["headers"])
    if "request_options" in provider:
        _validate_request_options(f"models.providers[{idx}].request_options", provider["request_options"])
    if "concurrent_models" in provider:
        # Consumed by ConcurrencyGate (>= 1). 0 would make the provider
        # permanently due and permanently undispatchable, and a negative
        # value raises a raw gate ValueError after c/registry mutation.
        _validate_int(
            f"models.providers[{idx}].concurrent_models (provider {p_name!r})",
            provider["concurrent_models"],
            min_value=1,
            prefix="models.yaml:",
        )
    models = provider["models"]
    if not isinstance(models, list) or not models:
        raise ValueError(f"models.yaml: providers[{idx}].models must be a non-empty list")
    seen_model_ids: set[str] = set()
    for midx, m in enumerate(models):
        _validate_model_entry(idx, midx, m, p_name, seen_model_ids)


def _validate_model_entry(idx: int, midx: int, model, provider_name: str, seen_model_ids: set[str]) -> None:
    path = f"providers[{idx}].models[{midx}]"
    _validate_mapping(f"models.providers[{idx}].models[{midx}]", model, prefix="models.yaml:")
    _check_keys("models.yaml:", path, model, MODEL_KEYS)
    _validate_string(f"models.providers[{idx}].models[{midx}].id", model["id"], prefix="models.yaml:")
    m_id = model["id"]
    if m_id in seen_model_ids:
        raise ValueError(f"models.yaml: duplicate model id {m_id!r} in provider {provider_name!r}")
    seen_model_ids.add(m_id)
    if "name" in model:
        _validate_string(f"models.providers[{idx}].models[{midx}].name", model["name"], prefix="models.yaml:")
    for flag in ("archived", "auto_archive", "reset_epoch"):
        if flag in model:
            _validate_bool(f"{path}.{flag}", model[flag], prefix="models.yaml:")
    if "request_options" in model:
        _validate_request_options(
            f"models.providers[{idx}].models[{midx}].request_options",
            model["request_options"],
        )


def normalize_audit_suites(suites: dict) -> dict:
    """Normalize suite configs: set defaults, strip nulls."""
    result = {}
    for name, cfg in suites.items():
        result[name] = {
            "enabled": cfg["enabled"],
            "stream": cfg["stream"],
            "count": cfg["count"],
            "url": cfg["url"],
            "skip_reasoning": cfg.get("skip_reasoning"),
            "reasoning_effort": cfg.get("reasoning_effort"),
            "only": cfg.get("only"),
        }
    return result
