"""Validation for the ModelWatcher config documents.

``app.yaml``, ``models.yaml`` and ``audits.yaml`` are validated here, before
``backend.config`` mutates any runtime state. This module mutates nothing, so a
broken document fails with the same ``ValueError`` whether it arrives at
startup or at hot-reload. The only load-time backend import is the stdlib-only
``hostlimits`` probe; the result-key vocabulary is looked up lazily from
``stats``, and the accepted log-level names are injected by the loader from
their owner in ``state``, so a validator and its consumer cannot drift.

Order is part of the contract: each document is checked top to bottom and the
first problem raises, so a bad document always reports the same first error.
For ``app.yaml`` the fixed section order is ``app``, ``testing``, ``metrics``,
``stalls``, ``auto_archive``, ``server``, ``websocket``, ``notifications``,
``color_thresholds``, ``scores``, ``time_ranges`` (the list is last, not a
mapping). Keep this list and ``validate_app_config()``'s call order identical.

Every document shape has one key-vocabulary table (``APP_KEYS``,
``MODELS_ROOT_KEYS``/``PROVIDER_KEYS``/``MODEL_KEYS``, ``AUDIT_*``): the same
table supplies the required keys and the allowed set, so a missing key and an
unknown key cannot disagree, and a key nothing reads is rejected instead of
being stored and silently ignored.

Cross-module API: ``validate_documents`` (the one sequence every consumer
runs), the three ``validate_*_config`` functions, the key-vocabulary
tables, the injected log-level vocabulary check, the cross-document stagger and
history-budget checks, the audit-suite normalizer, ``parse_duration`` and the
``TIME_RANGE_*`` constants (the loader resolves the same time-range facts the
validator checks).
"""

import ipaddress
import math
import re
import unicodedata
from typing import NamedTuple
from urllib.parse import urlsplit

from backend import hostlimits

_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "mo": 2592000}
_DURATION_RE = re.compile(r"^(\d+)\s*(s|m|h|d|w|mo)$", re.IGNORECASE)

# Every configured duration/count that reaches arithmetic is bounded before it
# can overflow a float or SQLite's int64. 100 years is far beyond any real
# retention/timeout value and keeps ``state.history_cap()``'s division and
# ``time.time() - days * 86400`` finite for every accepted document.
MAX_DAYS = 36_500  # public: the one horizon owner generators also read
_MAX_DURATION_SECONDS = MAX_DAYS * 86_400
# SQLite INTEGER and orjson both accept only int64. Every count validated here
# is stored, bound, or compared somewhere; the default upper bound keeps an
# absurd value from reaching a SQLite bind or an integer conversion.
_MAX_SQLITE_INT = 2**63 - 1
# Characters that cannot appear in a path, provider name, URL, or identifier:
# control, format (zero-width/bidi), lone surrogates (``Cs`` - valid in a Python
# str, never in UTF-8, so SQLite and orjson reject them after the document was
# accepted), and line/paragraph separators. ``str.isprintable`` and ``isspace``
# do not cover the format characters, so every grammar reads this one set.
# ``security.UNSAFE_TEXT_CATEGORIES`` is the matching runtime rule; the two
# cannot import each other at load time (this module stays backend-free for the
# preflight), so both are pinned by the same tests.
_TEXT_CONTROL_CATEGORIES = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))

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

# Benchmark stagger gives every configured model a slice of the shared
# interval; archived models still count because the registry still holds them.
# One owner for the validator, its message, and the documented floor.
STAGGER_SECONDS_PER_MODEL = 150
# A tier scale needs a best and a worst; a single tier cannot express a range.
MIN_TIER_COUNT = 2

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

# The one tier palette. Each entry is a complete class-name key in
# ``frontend/js/format.js`` ``TIER_KEYS`` (the contract test keeps the two sets
# equal); a colour outside it renders no tier styling at all, so it is a
# document error instead of a silently grey dashboard.
TIER_COLORS = (
    "accent-400", "success-400", "warn-400", "danger-400", "danger-700",
    "teal-400",
)

# Metadata keys models.build_model_registry() copies into a registry entry
# (models._META_KEYS is this set intersected with MODEL_INFO_FIELDS; the
# test_model_metadata_vocabulary_is_one_set contract keeps them equal).
# db.batch_sync_registry() deliberately does NOT persist them: the declaration
# is the sole authority for a configured fact, overlaid at the published
# projection by models.registry_metadata_overrides()/stats, while model_info
# keeps observations only. A wrong type here is therefore a config error at
# load, never a silently published capability or price.
MODEL_METADATA_KEYS = (
    "context_window", "output_context", "supports_cache", "supports_vision",
    "supports_tools", "supports_structured_output", "input_price",
    "output_price", "cache_price",
)
MODEL_METADATA_BOOL_KEYS = tuple(
    key for key in MODEL_METADATA_KEYS if key.startswith("supports_")
)
MODEL_METADATA_COUNT_KEYS = ("context_window", "output_context")
MODEL_METADATA_PRICE_KEYS = tuple(
    key for key in MODEL_METADATA_KEYS if key.endswith("_price")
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
        "timeout", "max_event_bytes", "max_stream_bytes", "max_concurrent_tests",
        "benchmark", "health_check", "probe",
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
        "recent_history", "recent_history_max_records",
        "recent_history_memory_budget_mb", "min_data_points_score", "min_data_points_trend",
        "history_query_limit", "provider_fetch_ttl", "cleanup_interval",
        "vacuum_freelist_pct", "write_batch_interval", "write_batch_max_buffer",
        "write_batch_max_pending",
        "raw_detail_window_seconds", "cold_chunk_period_seconds",
        "cold_fold_max_rows", "cold_fold_batch_chunks", "cold_codec",
        "cold_codec_level", "cold_cache_mb", "purge_removed_models",
    )),
    "stalls": KeySpec((
        "visible_threshold_ms", "hiccup_threshold_ms", "hiccup_multiplier",
        "batching_log_threshold",
    )),
    "auto_archive": KeySpec((
        "enabled", "offline_duration", "recheck_interval", "prune_failures",
    )),
    "websocket": KeySpec((
        "allowed_origins", "send_timeout_seconds", "max_connections",
        "max_connections_per_ip",
    )),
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
        "max_per_client", "max_per_source", "max_total", "retention_days",
        "dispatch_concurrency", "dispatch_timeout",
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
    # A lone surrogate survives YAML and every Python string operation but no
    # UTF-8 encoder, so accepting one defers the failure to SQLite, orjson, or
    # the HTTP response - after the document is live. Newlines stay allowed
    # here because the prompt suffix is deliberately multi-line.
    if any(unicodedata.category(ch) == "Cs" for ch in value):
        raise ValueError(
            f"{prefix} {path} must not contain lone surrogate characters "
            f"(they cannot be encoded as UTF-8)"
        )


def _validate_display_text(path: str, value, *, allow_empty: bool = False,
                           prefix: str = "app.yaml:") -> None:
    """Text printed on a page/log line or used as a mapping key.

    The app name/description reach the page title, the header, log lines, and
    the push fallback; an audits suite name is a mapping key that reaches
    ``/api/config`` and every log line that names a suite. A control character
    forges a log line and a line separator splits the title, so this is the
    strict one-line rule. Other document strings keep their own grammar
    (prompts are multi-line by design).
    """
    _validate_string(path, value, allow_empty=allow_empty, prefix=prefix)
    if any(
        unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES
        or (ch.isspace() and ch != " ")
        for ch in value
    ):
        raise ValueError(
            f"{prefix} {path} must be a single line without control, format, "
            f"or line-separator characters"
        )


def _validate_bool(path: str, value, *, prefix: str = "app.yaml:"):
    if not isinstance(value, bool):
        raise ValueError(f"{prefix} {path} must be true or false")


def _validate_number(path: str, value, *, min_value: float | None = None,
                     max_value: float | None = None, inclusive: bool = True,
                     prefix: str = "app.yaml:"):
    """The one numeric validator: type, finiteness, and inclusive bounds.

    ``math.isfinite`` raises ``OverflowError`` for an ``int`` outside float
    range (e.g. ``10**400``), so the type/finiteness step must turn that into
    this validator's path-named ``ValueError`` contract instead of letting an
    unhandled ``OverflowError`` abort the caller.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{prefix} {path} must be a finite number")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"{prefix} {path} must be a finite number")
    if min_value is not None:
        valid = value >= min_value if inclusive else value > min_value
        if not valid:
            op = ">=" if inclusive else ">"
            raise ValueError(f"{prefix} {path} must be {op} {min_value:g} (got {value})")
    if max_value is not None:
        valid = value <= max_value if inclusive else value < max_value
        if not valid:
            op = "<=" if inclusive else "<"
            raise ValueError(f"{prefix} {path} must be {op} {max_value:g} (got {value})")


def _validate_int(path: str, value, *, min_value: int | None = None,
                  max_value: int | None = _MAX_SQLITE_INT, prefix: str = "app.yaml:"):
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


def _validate_positive_duration(path: str, value, *,
                                max_seconds: int | None = _MAX_DURATION_SECONDS) -> int:
    """Validate a positive duration entry and return its seconds.

    A YAML ``true``/``false`` is an ``int`` in Python, so it is rejected before
    ``parse_duration`` would read it as a bare second count. The upper bound is
    part of the contract: the parsed value feeds schedule arithmetic, so it is
    rejected here with the document path instead of overflowing later.
    """
    if isinstance(value, bool):
        raise ValueError(f"app.yaml: {path} must be a duration, not a boolean")
    try:
        seconds = parse_duration(value)
    except ValueError as e:
        raise ValueError(f"app.yaml: {path} is invalid: {e}") from e
    if seconds <= 0:
        raise ValueError(f"app.yaml: {path} must be > 0 seconds")
    if max_seconds is not None and seconds > max_seconds:
        raise ValueError(
            f"app.yaml: {path} must be <= {max_seconds} seconds (100 years; got {seconds})"
        )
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
    _validate_metrics_section(cfg["metrics"], cfg["testing"])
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
        if key == "description":
            _validate_display_text(f"app.{key}", app[key], allow_empty=True)
        elif key == "static_url_prefix":
            validate_static_url_prefix(app[key])
        elif key == "site_url":
            validate_site_url(app[key])
        elif key == "vapid_email":
            validate_vapid_email(app[key])
        elif key == "debug":
            _validate_bool(f"app.{key}", app[key])
        else:
            _validate_display_text(f"app.{key}", app[key])


# Top-level paths owned by the API, the WebSocket endpoint, the health probes
# and the service-worker script. A static mount under one of them is shadowed
# by those routes (or shadows them), so it serves a 404 instead of the app.
_RESERVED_STATIC_ROOTS = frozenset(("api", "ws", "livez", "health", "sw.js"))

# One URL path segment: unreserved ASCII only. A query ``?``, fragment ``#``,
# percent escape ``%``, or any non-ASCII character is not part of the mount and
# was silently served as one (Starlette accepts ``//frontend`` and
# ``/frontend?x=1``, so the app boots, /livez answers 200 and every asset
# 404s). ``fullmatch`` keeps a trailing newline from passing as a match.
_STATIC_PREFIX_SEGMENT_RE = re.compile(r"[A-Za-z0-9._~-]+")


def validate_static_url_prefix(prefix) -> None:
    """Validate ``app.static_url_prefix`` as one canonical mount path.

    The value becomes a FastAPI route prefix and a ``StaticFiles`` mount at
    import time (``backend/main.py``), so these are router shape rules, not
    taste: Starlette aborts the process for a path that does not start with
    ``/``, and it *accepts* a mount path with a query, fragment, percent escape
    or doubled slash - the app boots and /livez answers 200 while every
    dashboard asset 404s. A trailing slash or a ``.``/``..`` segment can resolve
    outside the mount, and the reserved roots belong to the API, WebSocket,
    health and service-worker routes. ``reload_config`` runs this before any
    mutation, so a bad hot reload is refused instead of half-applied. Every
    failure names the field and the rejected value.

    The accepted shape is exactly a path: ``/`` then one or more
    ``[A-Za-z0-9._~-]`` segments separated by single ``/`` characters.
    """
    field = "app.static_url_prefix"
    if not isinstance(prefix, str) or not prefix:
        raise ValueError(f"app.yaml: {field} must be a non-empty string (got {prefix!r})")
    if not prefix.startswith("/"):
        raise ValueError(f"app.yaml: {field} must start with '/' (got {prefix!r})")
    if prefix.endswith("/"):
        raise ValueError(f"app.yaml: {field} must not end with '/' (got {prefix!r})")
    if "//" in prefix:
        raise ValueError(f"app.yaml: {field} must not contain '//' (got {prefix!r})")
    if any(ch.isspace() or unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES
           for ch in prefix):
        raise ValueError(
            f"app.yaml: {field} must not contain whitespace or control characters "
            f"(got {prefix!r})")
    segments = prefix.split("/")[1:]
    if any(not _STATIC_PREFIX_SEGMENT_RE.fullmatch(segment) for segment in segments):
        raise ValueError(
            f"app.yaml: {field} must be a path of [A-Za-z0-9._~-] segments "
            f"separated by single '/' (got {prefix!r})")
    if any(segment in (".", "..") for segment in segments):
        raise ValueError(
            f"app.yaml: {field} must not contain '.' or '..' path segments "
            f"(got {prefix!r})")
    if segments[0] in _RESERVED_STATIC_ROOTS:
        raise ValueError(
            f"app.yaml: {field} must not use the reserved top-level path "
            f"/{segments[0]} (got {prefix!r})")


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
    _validate_number("testing.initial_delay", testing["initial_delay"],
                     min_value=0, max_value=_MAX_DURATION_SECONDS)
    _validate_number("testing.retry_delay", testing["retry_delay"],
                     min_value=0, max_value=_MAX_DURATION_SECONDS)
    _validate_number("testing.stream_activity_timeout", testing["stream_activity_timeout"],
                     min_value=0, inclusive=False, max_value=_MAX_DURATION_SECONDS)
    _validate_number("testing.timeout", testing["timeout"],
                     min_value=10, max_value=_MAX_DURATION_SECONDS)
    _validate_int("testing.max_event_bytes", testing["max_event_bytes"], min_value=1024)
    _validate_int("testing.max_stream_bytes", testing["max_stream_bytes"], min_value=1024)
    # The stream budget also counts the two-byte ``\n\n`` event terminator,
    # while the event budget counts only the text before it. At parity the
    # largest deliverable event is max_stream_bytes - 2, so max_event_bytes
    # would be unreachable; require room for the terminator.
    _min_stream = testing["max_event_bytes"] + 2
    if testing["max_stream_bytes"] < _min_stream:
        raise ValueError(
            "app.yaml: testing.max_stream_bytes must be >= testing.max_event_bytes + 2 "
            "(the \\n\\n event terminator is charged to the stream budget) "
            f"(got {testing['max_stream_bytes']} < {_min_stream})"
        )
    _validate_int("testing.max_concurrent_tests", testing["max_concurrent_tests"], min_value=1)
    _validate_benchmark_section(testing["benchmark"])
    _validate_health_check_section(testing["health_check"])
    _validate_probe_section(testing["probe"])


def _validate_benchmark_section(bench) -> None:
    _validate_mapping("testing.benchmark", bench)
    _check_keys("app.yaml:", "testing.benchmark", bench, APP_KEYS["testing.benchmark"])
    _validate_int("testing.benchmark.interval", bench["interval"],
                  min_value=60, max_value=_MAX_DURATION_SECONDS)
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
    _validate_int("testing.health_check.interval", health["interval"],
                  min_value=1, max_value=_MAX_DURATION_SECONDS)
    _validate_int("testing.health_check.max_tokens", health["max_tokens"], min_value=1)
    _validate_string_list("testing.health_check.prompts", health["prompts"], min_len=1)


def _validate_probe_section(probe) -> None:
    _validate_mapping("testing.probe", probe)
    _check_keys("app.yaml:", "testing.probe", probe, APP_KEYS["testing.probe"])
    _validate_bool("testing.probe.enabled", probe["enabled"])
    _validate_int("testing.probe.interval", probe["interval"],
                  min_value=60, max_value=_MAX_DURATION_SECONDS)
    _validate_int("testing.probe.retry_backoff", probe["retry_backoff"],
                  min_value=1, max_value=_MAX_DURATION_SECONDS)
    _validate_int("testing.probe.max_tokens", probe["max_tokens"], min_value=1)


def _validate_metrics_section(metrics: dict, testing: dict) -> None:
    _check_keys("app.yaml:", "metrics", metrics, APP_KEYS["metrics"])
    # Live-model retention. ``null`` is the sole "keep every raw row forever"
    # opt-out: no time-based purge runs for live models afterwards, so storage
    # grows without a time bound and the operator owns that tradeoff. Any other
    # value is a positive integer day count; zero/negative would delete the row
    # cleanup just measured, and a non-integer is not a day count.
    retention_days = metrics["retention_days"]
    if retention_days is not None:
        _validate_int("metrics.retention_days", retention_days,
                      min_value=1, max_value=MAX_DAYS)
    # Registry omissions are maintenance, not retention: a model absent from
    # models.yaml (a typo, a temporarily commented entry) must not become a
    # measurement deletion. ``false`` keeps every per-model row and prunes only
    # the provider metadata cache; ``true`` restores the pre-round-12 purge.
    _validate_bool("metrics.purge_removed_models", metrics["purge_removed_models"])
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
        _validate_number("metrics.archived_retention_days", archived_days,
                         min_value=0, inclusive=False, max_value=MAX_DAYS)
    _validate_number("metrics.uptime_window", metrics["uptime_window"],
                     min_value=0, inclusive=False, max_value=_MAX_DURATION_SECONDS)
    _validate_int("metrics.min_data_points_score", metrics["min_data_points_score"], min_value=1)
    _validate_int("metrics.min_data_points_trend", metrics["min_data_points_trend"], min_value=1)
    _validate_int("metrics.history_query_limit", metrics["history_query_limit"], min_value=1)
    _validate_number("metrics.provider_fetch_ttl", metrics["provider_fetch_ttl"],
                     min_value=0, max_value=_MAX_DURATION_SECONDS)
    _validate_int("metrics.cleanup_interval", metrics["cleanup_interval"],
                  min_value=60, max_value=_MAX_DURATION_SECONDS)
    _validate_number("metrics.write_batch_interval", metrics["write_batch_interval"],
                     min_value=0.1, max_value=_MAX_DURATION_SECONDS)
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
    _validate_int("metrics.recent_history_max_records",
                  metrics["recent_history_max_records"], min_value=1)
    # Process-wide budget for the per-model in-memory history, in MB
    # (1024 x 1024 bytes). It is proved against the registry by the
    # cross-document validator below; the per-model ceiling above stays the
    # secondary bound.
    _validate_int("metrics.recent_history_memory_budget_mb",
                  metrics["recent_history_memory_budget_mb"], min_value=16)
    _validate_recent_history_cap(metrics, testing)
    _validate_cold_storage_section(metrics, testing)


# The codecs ``backend.coldstore`` can encode with, and the compression-level
# range each one accepts (zlib 0-9, lzma preset 0-9). One vocabulary shared by
# the validator and the example; the encoder rejects anything else at runtime.
COLD_CODECS = {"zlib": (0, 9), "lzma": (0, 9)}


def _validate_raw_window_cover(metrics: dict, window: int, period: int) -> None:
    """Prove the raw window bounds the fast paths and reaches the fold's edge.

    The raw window is the fold frontier, not a storage guarantee: complete
    periods older than the window in force become chunks, and the window-aware
    readers (uptime, in-memory history) union them back in, so raising either
    window later still reads the folded rows. The coverage checks below remain
    because they bound the nominal fast path those readers take: a window at
    least as large as ``uptime_window`` keeps the in-memory uptime slice (and
    the raw aggregate the bridge falls back to) exact without a cold decode in
    the nominal store, and a window at least as large as ``recent_history``
    keeps the nominal per-model history window chunk-free; a window raised
    above the stored frontier still unions the chunk, but pays a decode. A
    partial trailing period could never complete, and retention must never
    delete a row the fold has not reached; both are sizing contracts, not
    runtime clamps, so a document that violates them is rejected.
    """
    if period > window:
        raise ValueError(
            "app.yaml: metrics.cold_chunk_period_seconds "
            f"({period}s) must be <= metrics.raw_detail_window_seconds "
            f"({window}s); a period longer than the raw window could never "
            "complete before retention"
        )
    if window % period:
        raise ValueError(
            "app.yaml: metrics.cold_chunk_period_seconds "
            f"({period}s) must divide metrics.raw_detail_window_seconds "
            f"({window}s) exactly ({window} % {period} = {window % period}); "
            "a partial trailing period could never complete before retention"
        )
    if window < metrics["uptime_window"]:
        raise ValueError(
            "app.yaml: metrics.raw_detail_window_seconds "
            f"({window}s) must be >= metrics.uptime_window "
            f"({metrics['uptime_window']}s); the raw window is the fold "
            "frontier and uptime's in-memory/raw fast path must cover the "
            "whole window"
        )
    recent = parse_duration(metrics["recent_history"])
    if window < recent:
        raise ValueError(
            "app.yaml: metrics.raw_detail_window_seconds "
            f"({window}s) must be >= metrics.recent_history ({recent}s); the "
            "in-memory history's raw fast path must cover the whole window"
        )
    retention_days = metrics["retention_days"]
    if retention_days is not None and window > retention_days * 86_400:
        raise ValueError(
            "app.yaml: metrics.raw_detail_window_seconds "
            f"({window}s) must be <= metrics.retention_days "
            f"({retention_days}d); retention would delete rows this fold never "
            "chunks"
        )


def _validate_live_cap_ceiling(max_rows: int, retries: int) -> None:
    """The live fold cap must not exceed the decode tier's absolute ceiling.

    ``coldstore.decoded_limits()`` multiplies ``metrics.cold_fold_max_rows`` by
    ``1 + max_retries`` for retry rows and clamps the result to
    ``state.MAX_DECODE_ROWS``; a document whose live cap is above that ceiling
    could encode a chunk no reader may decode within the container budget, and
    a pre-v42 chunk above it could never be backfilled, so it is refused here.
    The import is lazy: ``config_validation`` must not import ``state`` at load
    time (``state.history_cap`` is read the same way).
    """
    from backend.state import MAX_DECODE_ROWS

    retries = max(0, retries)
    live_cap = max_rows * (1 + retries)
    if live_cap <= MAX_DECODE_ROWS:
        return
    raise ValueError(
        "app.yaml: metrics.cold_fold_max_rows "
        f"({max_rows}) x (1 + testing.max_retries ({retries})) = {live_cap} "
        "live fold row(s) exceeds the absolute decode ceiling "
        f"state.MAX_DECODE_ROWS ({MAX_DECODE_ROWS}); a chunk that large cannot "
        "be decoded within the container memory budget. Lower "
        "metrics.cold_fold_max_rows or testing.max_retries so the product is "
        f"at most {MAX_DECODE_ROWS}, or keep the current value"
    )


def _validate_cold_storage_section(metrics: dict, testing: dict) -> None:
    """Validate the cold tier and prove it never loses an unchunked row.

    ``raw_detail_window_seconds`` is the only opt-out: ``null`` disables
    folding entirely (today's behaviour). Any other value is the fold
    frontier: complete periods older than the window in force become chunks,
    and the window-aware readers union them back in, so a later raise of
    ``uptime_window`` or ``recent_history`` still reads the folded rows. The
    coverage checks therefore bound the nominal fast path, not correctness:
    ``window >= uptime_window`` keeps uptime's in-memory slice and raw
    aggregate exact without a cold decode in the nominal store, and
    ``window >= recent_history`` keeps the nominal per-model history window
    chunk-free, so the in-memory record count stays the one the memory cap was
    proved against; a window raised above the stored frontier still unions the
    chunk, but pays a decode. Two sizing invariants still prevent lost rows:
    the window must be a whole number of chunk periods (a partial trailing
    period could never complete), and, when live retention is bounded, the
    fold must reach every row retention would delete. The row ceiling is per
    chunk and chunks are per
    ``(kind, model_key, test_type, period)``, so it must admit the larger of
    the benchmark and health row counts a period produces - never their sum,
    which no chunk holds (the ``1 + max_retries`` runtime factor covers retry
    rows). The check is skipped when folding is disabled, because no chunk can
    be produced.
    """
    window = metrics["raw_detail_window_seconds"]
    period = metrics["cold_chunk_period_seconds"]
    max_rows = metrics["cold_fold_max_rows"]
    # The floor is one fact shared with `coldstore`'s pre-config decode, so
    # raising it here cannot leave the decoder reading a lower value.
    from backend.state import COLD_FOLD_MAX_ROWS_FLOOR
    _validate_int("metrics.cold_chunk_period_seconds", period, min_value=3600)
    _validate_int("metrics.cold_fold_max_rows", max_rows,
                  min_value=COLD_FOLD_MAX_ROWS_FLOOR)
    _validate_int("metrics.cold_fold_batch_chunks",
                  metrics["cold_fold_batch_chunks"], min_value=1)
    codec = metrics["cold_codec"]
    if codec not in COLD_CODECS:
        raise ValueError(
            "app.yaml: metrics.cold_codec must be one of "
            f"{', '.join(sorted(COLD_CODECS))} (got {codec!r})"
        )
    low, high = COLD_CODECS[codec]
    _validate_int("metrics.cold_codec_level", metrics["cold_codec_level"],
                  min_value=low, max_value=high)
    _validate_int("metrics.cold_cache_mb", metrics["cold_cache_mb"], min_value=0)
    health = testing["health_check"]
    benchmark = testing["benchmark"]
    # A chunk is per ``(kind, model_key, test_type, period)``: the fold produces
    # a separate benchmark chunk and health chunk for the same (model, period),
    # so the nominal ceiling must admit each type's contribution *separately*.
    # The bound is the larger contribution, never their sum.
    # Ceil division for both contributions and the printed estimate: an exact
    # multiple (86400 s / 300 s = 288) fits at 288 rows.
    contributors = []
    if health["enabled"]:
        contributors.append((
            "health",
            -(-period // health["interval"]),
            "testing.health_check.interval",
            health["interval"],
        ))
    contributors.append((
        "benchmark",
        -(-period // benchmark["interval"]),
        "testing.benchmark.interval",
        benchmark["interval"],
    ))
    kind, needed_rows, setting, interval = max(contributors, key=lambda item: item[1])
    if window is None:
        return
    _validate_live_cap_ceiling(max_rows, testing["max_retries"])
    _validate_int("metrics.raw_detail_window_seconds", window, min_value=3600)
    if needed_rows > max_rows:
        # Name the decisive contributor and, when both types fold, the other
        # one for diagnosis - never a sum, which no chunk ever holds.
        other_detail = "".join(
            f"; the other test type needs {rows} {other_kind} row(s) at "
            f"{other_setting} ({other_interval}s)"
            for other_kind, rows, other_setting, other_interval in contributors
            if other_kind != kind
        )
        raise ValueError(
            "app.yaml: metrics.cold_chunk_period_seconds "
            f"({period}s) needs {needed_rows} rows in one {kind} chunk - "
            f"{needed_rows} {kind} row(s) at {setting} ({interval}s)"
            f"{other_detail} - above metrics.cold_fold_max_rows ({max_rows}); "
            "shorten the period or raise the row bound"
        )
    _validate_raw_window_cover(metrics, window, period)


# Measured RSS of one retained ``db._history_record()`` projection, amortised
# over a fresh-child ``db.load_all_recent_history()`` load. The deployment limit
# is process RSS, not traced heap, so this is the admission owner; a 383 B
# traced-heap figure undercounted the default mix by 1.65x and admitted a
# 486-model / 291k-record registry whose load cost 210.7 MiB against a 128 MiB
# budget. Measured fresh-child deltas (``_HISTORY_RECORD_BYTES`` is the
# worst-case shape, rounded up):
#   * 1 benchmark per 25 health records (the shipped intervals): 759 B/record
#     over 291k records;
#   * all benchmark records (health disabled): 1,328 B/record over 115k
#     records, because that projection carries the full metric set.
# 1536 B keeps ~16% margin over the widest measured shape and covers the
# allocator/arena cost the heap number did not. It sizes the budget rejection
# message and the budget check; it is never a runtime clamp.
_HISTORY_RECORD_BYTES = 1536
_BYTES_PER_MB = 1024 * 1024
# The container bound is not the operator budget: the process also holds the
# interpreter/import baseline, the cold cache, and every admitted chart. The
# budget check above sizes the typical record mix; this second bound proves the
# accepted registry still fits the process's container when every retained
# record is the heaviest legal shape (all-benchmark metrics plus the bounded
# 512-byte error and 256-byte request_id text). The text budgets are UTF-8
# **bytes** (``security.MAX_SINGLE_LINE_LEN``/``MAX_REQUEST_ID_LEN``), and the
# worst shape measures 2,922.6 B/record in a fresh child (93 models x 720 rows,
# 66,867 records, VmHWM delta 186.2 MiB over 153.3 MiB); 2,928 is that
# measurement rounded up to a 16-byte multiple. The non-ASCII compact-string
# header makes this shape slightly heavier than the 512-ASCII control, so the
# old 2,864 constant (character-priced) had no headroom. The container size is
# the real cgroup memory limit (``hostlimits.container_memory_mib()``), not a
# code constant, so raising the compose ``deploy.resources.limits.memory``
# genuinely admits more models; the shipped 512 MiB compose value is only the
# fallback when no finite limit is visible. The baseline is the import + config
# + DB-init RSS measured at 158.2 MiB locally and 161.8 MiB in CI, rounded up
# to 176 to absorb interpreter/allocator variation; the chart term is the
# fresh-child VmHWM delta measured for one admitted 250,000-row window. It stays
# at the round-29 two-cursor bound (89 MiB); the round-30 daily-chunk re-measure
# is 23.5 MiB, so the reservation remains conservative rather than tight. The
# worst legal 20k-row text chart re-measured 98.7 MiB, the known accepted
# residual of this single-chart term. A heavy timeline page runs on the same
# shared model-read worker as the chart and reuses that worker's arena, so the
# one-chart term prices it. The cold fold's encode/verify takes the same
# process-wide heavy-chunk-operation owner for time, but it runs on the db-owned
# write executor, so its allocator arena is a *separate* VmHWM term: the heavy
# lock serializes the instant, not the arena. Its legal 20k-row encode/verify
# measures 66-71 MiB in the accepted 55-model same-database layout (isolated
# after the selection read; a standalone encode measures ~54 MiB), which is the
# allocator state that stacks with the chart. `_HISTORY_MAX_FOLD_MIB` is that
# measured owner. It is deliberately not added to `_history_reserved_mib`: the
# measured legal fold+chart case at the accepted 55-model layout peaks at
# ~439.4 MiB, under the 512 MiB container, so the fold owner is held by the
# runtime guard in `test_history_budget_rss.py` rather than by a second
# admission term.
#
# The hot-add adoption is a different, additive term. A legal 20,000-row
# state-less adoption (the reload's own lifetime replay plus the exact repair)
# took the primed 64 MiB cache fold+chart worst case from ~505 MiB to 569.8 MiB
# at the old 91-model cap. The adoption transient is therefore part of the
# container reserve, not a runtime-only guard: with it the 512 MiB / 720-record
# / 64 MiB-cache bound is 55 models (56 refused), and the measured legal
# fold+chart+adopt peak at 55 models is 502.46-503.90 MiB. A cache eviction at
# adoption was measured at 563.7 MiB (the fold+chart peak is already recorded
# and VmHWM is monotonic), so the reservation, not eviction, is the fix.
# A store whose chart text is over the write path's 512/256-byte budget is not
# a legal shape (the production writer clips it before storage); the
# fold/chart/adopt guard would refuse that over-budget case instead of the
# legal one.
# ``_history_worst_model_limit`` multiplies the chart term by
# ``state.WINDOW_READ_CONCURRENCY`` (the admission gate's owner, lazily
# imported so the constant cannot be copied and drift); at the shipped gate of
# one that is still 89 MiB.
_HISTORY_BASELINE_MIB = 176
_HISTORY_MAX_CHART_MIB = 89
_HISTORY_MAX_FOLD_MIB = 71
_HISTORY_MAX_ADOPT_MIB = 71
_HISTORY_WORST_RECORD_BYTES = 2928


def _history_budget_bytes(model_count: int, cap: int) -> int:
    """The one owner of the admission arithmetic: models x cap x RSS/record.

    ``cap`` is ``state.history_cap()``'s 1.2x-buffered count, so the estimate
    also carries the buffer the runtime list can never exceed. Both the check
    and its message (and the tests deriving the accepted maximum) use this
    function, so the constant cannot drift from the published limit.
    """
    return model_count * cap * _HISTORY_RECORD_BYTES


def _history_reserved_mib(cold_cache_mb: int) -> int:
    """Non-history container terms: baseline, the shared read workers, adoption, cache.

    The worker count is read from the gate's owner, never copied:
    ``state.WINDOW_READ_CONCURRENCY`` sizes both the wide-read semaphore and the
    physical single-model read executor, and the container bound must price
    exactly those workers. Every timeline page and chart runs on that same
    pool, so a page does not add a second term: it reuses a priced worker and
    its decoded ceiling is below the measured chart cost. Before round 32 the
    reserve priced one chart while the gate admitted two, so the then-accepted
    91-model document could hold two legal charts (597.5 MiB measured against
    512).

    The cold fold is a separate measured term (``_HISTORY_MAX_FOLD_MIB``) and
    is *not* added here: it runs on the db-owned write executor and stacks in
    VmHWM with the chart/page arena, but the legal 55-model fold+chart control
    measures ~439.4 MiB and is held by a measured runtime guard. The hot-add
    adoption transient *is* added here (``_HISTORY_MAX_ADOPT_MIB``): a legal
    20,000-row adoption stacks on the primed-cache fold+chart peak, and the
    old 91-model reserve admitted a 569.8 MiB legal worst case against the
    512 MiB container. This function stays the one owner of the admission
    arithmetic; the fold owner is priced by the same-database guard, not
    silently assumed into the chart term.
    """
    from backend.state import WINDOW_READ_CONCURRENCY

    return (_HISTORY_BASELINE_MIB
            + WINDOW_READ_CONCURRENCY * _HISTORY_MAX_CHART_MIB
            + _HISTORY_MAX_ADOPT_MIB
            + max(0, int(cold_cache_mb)))


def _history_worst_model_limit(cap: int, cold_cache_mb: int,
                               container_mib: int | None = None) -> int:
    """Largest registry that fits the container at the worst legal record shape.

    The operator budget can admit more models than the container can hold when
    every record carries the bounded error and request_id text; this is the
    second, container-derived admission bound. ``cap`` and the cache come from
    the same document, so the limit moves with the configured window.
    ``container_mib`` is the real cgroup bound; ``None`` probes it here (never at
    import time or in a default argument), so tests and the preflight can inject
    a deterministic value.
    """
    if container_mib is None:
        container_mib = hostlimits.container_memory_mib()
    reserved = _history_reserved_mib(cold_cache_mb)
    available = max(0, container_mib - reserved) * _BYTES_PER_MB
    return available // (cap * _HISTORY_WORST_RECORD_BYTES)


def history_model_limit(app_cfg: dict, *, container_mib: int | None = None) -> int:
    """The container-derived model bound for one app document.

    One owner for the cap/window arithmetic the admission check uses, so the
    scale generator can refuse an oversized fleet before it materialises the
    O(models) document instead of copying this formula.
    """
    from backend.state import history_cap

    metrics = app_cfg["metrics"]
    health = app_cfg["testing"]["health_check"]
    bench = app_cfg["testing"]["benchmark"]
    window = parse_duration(metrics["recent_history"])
    cap = history_cap(window, health["interval"], bench["interval"], health["enabled"])
    return _history_worst_model_limit(
        cap, metrics.get("cold_cache_mb", 0), container_mib)


def _validate_recent_history_cap(metrics: dict, testing: dict) -> None:
    """Prove the in-memory record ceiling admits the configured window.

    ``state.history_cap`` is the one owner of the formula (db's
    ``_effective_history_cap`` delegates to it), so the computed cap here is
    exactly what the runtime would hold. The ceiling is a validation bound,
    not a clamp: a silent ``min(computed, ceiling)`` shortened the window while
    uptime and range eligibility still read the configured duration.
    """
    from backend.state import history_cap

    window = parse_duration(metrics["recent_history"])
    health = testing["health_check"]
    bench = testing["benchmark"]
    ceiling = metrics["recent_history_max_records"]
    cap = history_cap(window, health["interval"], bench["interval"], health["enabled"])
    if cap > ceiling:
        raise ValueError(
            f"app.yaml: metrics.recent_history ({metrics['recent_history']}) with "
            f"testing.health_check.interval ({health['interval']}s) and "
            f"testing.benchmark.interval ({bench['interval']}s) needs {cap} in-memory "
            f"records per model, above metrics.recent_history_max_records "
            f"({ceiling}, ~{_history_budget_bytes(1, ceiling) / _BYTES_PER_MB:.2f} MB/model). "
            f"Shorten metrics.recent_history, lengthen the test intervals, or raise the "
            f"ceiling ({cap} records ~= {_history_budget_bytes(1, cap) / _BYTES_PER_MB:.1f} MB/model)."
        )
    # The inverse of the "recent_history < uptime_window" warning: a ceiling
    # below the uptime window's record count would make calc_uptime_pct report
    # a shorter window as the configured one.
    uptime_cap = history_cap(metrics["uptime_window"], health["interval"],
                             bench["interval"], health["enabled"])
    if window >= metrics["uptime_window"] and ceiling < uptime_cap:
        raise ValueError(
            f"app.yaml: metrics.recent_history_max_records ({ceiling}) must admit the "
            f"uptime window's {uptime_cap} in-memory records per model "
            f"(metrics.uptime_window {metrics['uptime_window']}s, "
            f"testing.health_check.interval {health['interval']}s, "
            f"testing.benchmark.interval {bench['interval']}s); a shorter list would "
            f"make calc_uptime_pct report a different window as the uptime."
        )


def _validate_stalls_section(stalls: dict) -> None:
    _check_keys("app.yaml:", "stalls", stalls, APP_KEYS["stalls"])
    for key in APP_KEYS["stalls"].required:
        _validate_number(f"stalls.{key}", stalls[key], min_value=0, inclusive=False)


def _validate_auto_archive_section(auto_archive: dict) -> None:
    _validate_mapping("auto_archive", auto_archive)
    _check_keys("app.yaml:", "auto_archive", auto_archive, APP_KEYS["auto_archive"])
    _validate_bool("auto_archive.enabled", auto_archive["enabled"])
    # Archiving preserves history; only an explicit opt-in may delete the
    # trailing failures that document why the model went offline. The prune (if
    # enabled) stays in the same transaction as the archived flag.
    _validate_bool("auto_archive.prune_failures", auto_archive["prune_failures"])
    _validate_positive_duration("auto_archive.offline_duration", auto_archive["offline_duration"])
    # ``null`` is the explicit "never recheck" opt-out, so a missing key (caught
    # by _check_keys above) and a null value must stay distinguishable.
    if auto_archive["recheck_interval"] is not None:
        _validate_positive_duration(
            "auto_archive.recheck_interval", auto_archive["recheck_interval"]
        )


def _validate_server_section(server: dict) -> None:
    _check_keys("app.yaml:", "server", server, APP_KEYS["server"])
    _validate_int("server.max_connections", server["max_connections"], min_value=1)
    _validate_number("server.http_connect_timeout", server["http_connect_timeout"],
                     min_value=0, inclusive=False, max_value=_MAX_DURATION_SECONDS)
    _validate_int("server.http_pool_max", server["http_pool_max"], min_value=1)


def _validate_websocket_section(websocket: dict) -> None:
    _check_keys("app.yaml:", "websocket", websocket, APP_KEYS["websocket"])
    _validate_string_list("websocket.allowed_origins", websocket["allowed_origins"])
    # One per-send deadline for every broadcast (and the shutdown close). A
    # sub-second value would drop healthy mobile clients on a cold event loop.
    _validate_number("websocket.send_timeout_seconds",
                     websocket["send_timeout_seconds"], min_value=1,
                     max_value=_MAX_DURATION_SECONDS)
    # Two populations, two caps: server.max_connections limits in-flight HTTP
    # requests, while these limit connected WebSockets. Measured ~31 KB of RSS
    # per idle connection, so the WS cap is the process-memory lever.
    _validate_int("websocket.max_connections", websocket["max_connections"], min_value=1)
    _validate_int("websocket.max_connections_per_ip",
                  websocket["max_connections_per_ip"], min_value=1)
    if websocket["max_connections_per_ip"] > websocket["max_connections"]:
        raise ValueError(
            "app.yaml: websocket.max_connections_per_ip must be <= "
            f"websocket.max_connections (got {websocket['max_connections_per_ip']} > "
            f"{websocket['max_connections']})"
        )


def _validate_notifications_section(notif: dict) -> None:
    _check_keys("app.yaml:", "notifications", notif, APP_KEYS["notifications"])
    _validate_bool("notifications.enabled", notif["enabled"])
    _validate_number("notifications.webhook_timeout", notif["webhook_timeout"],
                     min_value=0, inclusive=False, max_value=_MAX_DURATION_SECONDS)
    _validate_int("notifications.push_ttl", notif["push_ttl"],
                  min_value=0, max_value=_MAX_DURATION_SECONDS)
    _validate_notification_events(notif["events"])
    for key in ("degraded_tps_tier", "degraded_ttft_tier"):
        _validate_int(f"notifications.{key}", notif[key], min_value=0)
    _validate_int("notifications.metric_cooldown_seconds",
                  notif["metric_cooldown_seconds"], min_value=0,
                  max_value=_MAX_DURATION_SECONDS)
    _validate_int("notifications.cooldown_max_entries", notif["cooldown_max_entries"], min_value=1)
    _validate_int("notifications.status_cooldown_seconds",
                  notif["status_cooldown_seconds"], min_value=0,
                  max_value=_MAX_DURATION_SECONDS)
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
    _validate_int("notifications.push.max_per_source", push_limits["max_per_source"], min_value=1)
    _validate_int("notifications.push.max_total", push_limits["max_total"], min_value=1)
    _validate_int("notifications.push.retention_days", push_limits["retention_days"], min_value=1)
    _validate_int("notifications.push.dispatch_concurrency", push_limits["dispatch_concurrency"], min_value=1)
    _validate_number("notifications.push.dispatch_timeout", push_limits["dispatch_timeout"],
                     min_value=0, inclusive=False, max_value=_MAX_DURATION_SECONDS)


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
        _validate_absolute_url(f"{path}.url", webhook["url"])
        if "name" in webhook:
            _validate_string(f"{path}.name", webhook["name"])
        if "secret" in webhook:
            _validate_string(f"{path}.secret", webhook["secret"], allow_empty=True)
        if "headers" in webhook:
            _validate_string_map(
                f"{path}.headers", webhook["headers"], prefix="app.yaml:", noun="header",
            )
        if "filters" in webhook:
            _validate_webhook_filters(idx, webhook["filters"])
        if "events" in webhook:
            _validate_webhook_events(idx, webhook["events"])


# An outbound URL - a webhook, a provider/model endpoint, or the public site
# origin interpolated into CSP ``base-uri`` - is consumed by httpx or a browser,
# so the document value must already be an absolute HTTP(S) URL. Anything else
# loaded fine and then failed at send/serve time (one warning while the event
# was lost) or carried a header/metadata directive into a response.
_URL_SCHEMES = frozenset(("http", "https"))

# The host grammar is the DNS one: every label is 1-63 letters, digits or
# interior hyphens, the name is 253 characters at most, and there is at least
# one label. ``urlsplit`` performs no host validation of its own - it accepts
# ``%``, ``\``, ``|``, ``{}``, ``<>``, spaces inside the netloc and even a lone
# surrogate - and Python's ``idna`` codec passes ASCII punctuation through, so
# this grammar (applied to the ASCII form) is what rejects those spellings.
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\Z")
_HOST_MAX_LEN = 253
_HOST_LABEL_MAX_LEN = 63
# An all-digits-and-dots host is an IPv4 candidate, never a DNS name: the same
# rule a browser's URL host parser applies, because ``1.2.3.4.5`` and
# ``999.1.1.1`` are accepted as names by the label grammar yet can never
# resolve (``ipaddress`` refuses them).
_IPV4_SHAPED_RE = re.compile(r"[0-9.]+\Z")


def _url_context(scheme: str, host: str | None = None) -> str:
    """The only value-derived text a URL failure may print.

    A webhook path is a bearer capability, so the message never echoes the URL.
    The scheme is always safe; the host is printed only when it is printable
    ASCII - a host that needs IDNA encoding, or carries a lone surrogate, prints
    as nothing rather than as a half-rendered value.
    """
    if host and host.isascii() and not any(
        ch.isspace() or unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES for ch in host
    ):
        return f" (scheme {scheme!r}, host {host!r})"
    return f" (scheme {scheme!r})"


def _validate_url_host(path: str, scheme: str, parts, prefix: str) -> None:
    """Reject a host that httpx or the resolver would refuse after dispatch.

    Accepts exactly three spellings: a DNS name whose IDN form IDNA-encodes to
    ASCII labels that match ``_HOST_LABEL_RE``, a dotted IPv4 that
    ``ipaddress`` accepts, and a bracketed IPv6 literal that ``ipaddress``
    accepts (``urlsplit`` already strips the brackets from ``.hostname``). A
    trailing dot is rejected: it is a second spelling of the same name whose
    TLS verification fails (``Hostname mismatch``) at send time, which is the
    class this validator exists to refuse.
    """
    host = parts.hostname
    context = _url_context(scheme, host)
    if not host:
        raise ValueError(f"{prefix} {path} must name a host (scheme {scheme!r})")
    # Also keeps the empty final label out of the grammar below.
    if host.endswith("."):
        raise ValueError(
            f"{prefix} {path} must name the host without a trailing dot{context}"
        )
    # A ``[...]`` literal is the only legal spelling of a colon-bearing host;
    # urlsplit already removes the brackets, so a colon here means the document
    # wrote a bare IPv6 address and no resolver can answer for it.
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError(
                f"{prefix} {path} must use a bracketed IPv6 literal when the host "
                f"contains a colon{context}"
            ) from None
        return
    if _IPV4_SHAPED_RE.match(host) and "." in host:
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            raise ValueError(
                f"{prefix} {path} must use a dotted IPv4 address when the host is all "
                f"digits and dots{context}"
            ) from None
        return
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError:
        # The IDNA form is the one a resolver and TLS SNI see; a host that
        # cannot produce it (a lone surrogate, an empty label, a label over 63
        # characters) is not a DNS name at all.
        ascii_host = ""
    labels = ascii_host.split(".")
    if (
        not ascii_host
        or len(ascii_host) > _HOST_MAX_LEN
        or any(
            not 1 <= len(label) <= _HOST_LABEL_MAX_LEN or not _HOST_LABEL_RE.match(label)
            for label in labels
        )
    ):
        raise ValueError(
            f"{prefix} {path} must name a valid DNS host - 1-63 letters, digits or "
            f"interior hyphens per label, 253 characters at most{context}"
        )


def _validate_absolute_url(
    path: str,
    url,
    *,
    prefix: str = "app.yaml:",
    allow_query: bool = True,
) -> None:
    """Validate one outbound URL as an absolute HTTP(S) request target.

    This is the one URL grammar: the webhook, provider, model-endpoint, and
    site-origin fields all call it, with ``prefix`` naming the document that
    owns the field (``models.yaml:`` for a provider entry) so a failure names
    ``models.yaml: providers[i].provider_url``. A webhook path is a bearer
    capability, so no message echoes the value; every failure names the field
    and the rule and prints only the scheme (and the host, which never contains
    userinfo, via ``_url_context``). The host and port rules are separate because
    ``urlsplit`` accepts any netloc and validates neither: the host grammar
    lives in ``_validate_url_host`` and only ``.port`` raises for a non-numeric
    or out-of-range value.

    ``allow_query=False`` is for a value that must be an origin/homepage
    (``app.site_url``, ``provider_url``); an API or model-info endpoint may
    carry a query. A fragment is never part of a request target, so it is
    always refused instead of being sent by one client and stripped by another.
    """
    if not isinstance(url, str) or not url:
        raise ValueError(f"{prefix} {path} must be an absolute http(s) URL")
    if any(ch.isspace() or unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES for ch in url):
        raise ValueError(
            f"{prefix} {path} must not contain whitespace or control characters"
        )
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
    except ValueError:
        # ``urlsplit``'s message is not shown: it is the one path that could
        # echo the raw value, and the value may carry a capability.
        raise ValueError(
            f"{prefix} {path} must be an absolute http(s) URL with a parseable authority"
        ) from None
    if scheme not in _URL_SCHEMES:
        raise ValueError(
            f"{prefix} {path} must use the http or https scheme (got {scheme!r})"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            f"{prefix} {path} must not contain credentials (userinfo) - the URL is a "
            f"bearer capability, so a secret cannot travel in the document "
            f"(scheme {scheme!r})"
        )
    if "#" in url:
        raise ValueError(f"{prefix} {path} must not contain a fragment")
    if not allow_query and "?" in url:
        raise ValueError(f"{prefix} {path} must not contain a query string")
    _validate_url_host(path, scheme, parts, prefix)
    # An empty port (``host:``) is ``None`` to ``.port`` and the scheme default
    # to httpx, so only the authority spelling shows it.
    if parts.netloc.rpartition("@")[2].endswith(":"):
        raise ValueError(
            f"{prefix} {path} must not end the authority with an empty port "
            f"- omit it instead{_url_context(scheme, parts.hostname)}"
        )
    # ``urlsplit`` defers the port grammar to this accessor: a non-numeric or
    # out-of-range port raises here and would only fail later, inside httpx,
    # after the event had already been dispatched. Port 0 is worse than an
    # error: httpx treats it as falsy and connects to the scheme default port
    # while still sending ``Host: host:0``, so the configured value is never
    # honoured. The value itself is never printed.
    try:
        port = parts.port
    except ValueError:
        raise ValueError(
            f"{prefix} {path} must use a port in 1-65535"
            f"{_url_context(scheme, parts.hostname)}"
        ) from None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(
            f"{prefix} {path} must use a port in 1-65535"
            f"{_url_context(scheme, parts.hostname)}"
        )


def validate_site_url(url) -> None:
    """Validate ``app.site_url`` as the public origin the app advertises.

    The value is interpolated into the CSP ``base-uri`` directive, used to build
    the Open Graph URL, and shipped in webhook/push payloads. It must therefore
    be an absolute http(s) URL whose host passes the same grammar as every
    outbound URL, with no credentials, query, fragment, or trailing slash; the
    CSP builder emits only its origin regardless, so a directive can never be
    carried in through it.
    """
    _validate_absolute_url("app.site_url", url, allow_query=False)
    if url.endswith("/"):
        raise ValueError(
            "app.yaml: app.site_url must not end with '/' - name the origin without "
            "a trailing slash"
        )


def validate_vapid_email(value) -> None:
    """Validate ``app.vapid_email`` with the web-push consumer's grammar.

    ``push_service`` puts this value in the VAPID JWT ``sub`` claim, and
    ``py_vapid`` refuses the claim at sign time when the value is not exactly a
    ``mailto:`` mailbox or a bare ``https://`` origin. A value that only looked
    URL-shaped (a bare email, ``https://host/path``) therefore loaded cleanly
    and then made every push fail, one warning per notification, with nothing
    in the document to explain it. The accepted set is a subset of
    ``py_vapid._check_sub``'s:

    * ``mailto:`` plus exactly one ``@``, a non-empty local part and a domain
      that is ``localhost`` or a dotted name;
    * ``https://`` plus a host that is ``localhost`` or dotted (no port, no
      bracket literal), with no path (not even ``/``), query, fragment, or
      userinfo, because ``py_vapid`` anchors on the origin.

    The function imports nothing from ``py_vapid`` so the document validator
    stays importable without the optional push dependency; the contract test
    executes the accepted/rejected examples against the real package when it
    is installed.
    """
    field = "app.vapid_email"
    if not isinstance(value, str) or not value:
        raise ValueError(
            f"app.yaml: {field} must be a non-empty mailto: mailbox or https:// origin"
        )
    if any(ch.isspace() or unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES for ch in value):
        raise ValueError(f"app.yaml: {field} must not contain whitespace or control characters")
    lower = value.lower()
    if lower.startswith("mailto:"):
        mailbox = value[len("mailto:"):]
        match = _VAPID_MAILBOX_RE.fullmatch(mailbox)
        if match is None:
            raise ValueError(
                f"app.yaml: {field} must be a mailto: mailbox - one '@', a "
                "non-empty local part, and a 'localhost' or dotted domain"
            )
        return
    if lower.startswith("https://"):
        _validate_absolute_url(field, value, allow_query=False)
        parts = urlsplit(value)
        host = parts.hostname or ""
        if parts.path or parts.query or parts.fragment:
            raise ValueError(
                f"app.yaml: {field} must be a bare https:// origin - no path, "
                "query, or fragment"
            )
        if parts.port is not None or ":" in host or "[" in value:
            raise ValueError(
                f"app.yaml: {field} must name the origin without a port or an "
                "address literal (py_vapid accepts a host only)"
            )
        if host.lower() != "localhost" and "." not in host:
            raise ValueError(
                f"app.yaml: {field} must name 'localhost' or a dotted host - "
                "py_vapid refuses a single-label origin"
            )
        return
    raise ValueError(
        f"app.yaml: {field} must be a mailto: mailbox or an https:// origin "
        "(got another scheme)"
    )


# A mailbox's local part is anything but whitespace or a second '@'; the
# domain is ``localhost`` or two or more dot-separated labels. Both stay
# inside py_vapid's pattern (ASCII labels only, so no IDN spelling that its
# own regex would refuse).
_VAPID_MAILBOX_RE = re.compile(
    r"[^\s@]+@(?:localhost|[A-Za-z0-9_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_][A-Za-z0-9_-]*)+)\Z",
    re.IGNORECASE,
)


def _validate_hf_id(path: str, value) -> None:
    """Validate a HuggingFace id as exactly ``namespace/repo``.

    ``model_info._hf_url`` interpolates it into a path under the single
    HuggingFace base, and the enrichment path resolves both segments. A value
    with extra segments, a missing segment, a dot segment, a backslash, or
    embedded whitespace/controls addresses a different resource (or no path at
    all) and only fails later as a silent metadata miss.
    """
    _validate_string(path, value, prefix="models.yaml:")
    if any(ch.isspace() or unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES for ch in value):
        raise ValueError(
            f"models.yaml: {path} must not contain whitespace or control characters"
        )
    if "\\" in value:
        raise ValueError(f"models.yaml: {path} must not contain a backslash")
    segments = value.split("/")
    if len(segments) != 2 or any(not segment or segment in (".", "..") for segment in segments):
        raise ValueError(
            f"models.yaml: {path} must be exactly 'namespace/repo' with two "
            f"non-empty segments and no '.' or '..'"
        )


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
    if not isinstance(tiers, list) or len(tiers) < MIN_TIER_COUNT:
        raise ValueError(
            f"app.yaml: color_thresholds.tiers must contain at least "
            f"{MIN_TIER_COUNT} tiers")
    for idx, tier in enumerate(tiers):
        path = f"color_thresholds.tiers[{idx}]"
        _validate_mapping(path, tier)
        _check_keys("app.yaml:", path, tier, APP_KEYS["color_thresholds.tiers"])
        for key in APP_KEYS["color_thresholds.tiers"].required:
            _validate_string(f"{path}.{key}", tier[key])
        if tier["color"] not in TIER_COLORS:
            raise ValueError(
                f"app.yaml: {path}.color must be one of "
                f"{', '.join(TIER_COLORS)} (got {tier['color']!r})"
            )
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
        # No metric this map classifies can be negative: a negative TTFT
        # boundary renders as a `<--ms` tier chip (format.js prints a bare
        # placeholder for a negative latency), and a negative TPS/uptime
        # boundary is a claim no observation can fall below. Zero stays legal as
        # the shipped catch-all sentinel.
        if threshold < 0:
            raise ValueError(
                f"app.yaml: color_thresholds.{metric}.thresholds[{idx}] must be non-negative"
            )
    # The last entry is the catch-all sentinel (``tier_idx`` falls through to
    # the worst tier after it), so only the graded boundaries must be ordered.
    # A higher-is-better metric descends from best to worst; a lower-is-better
    # metric ascends. A duplicate or reversed pair collapses two tiers and
    # makes the published boundary disagree with the tier the value lands in.
    higher = metric_cfg["higher_is_better"]
    for idx in range(1, len(thresholds) - 1):
        previous, current = thresholds[idx - 1], thresholds[idx]
        ordered = current < previous if higher else current > previous
        if not ordered:
            direction = "decreasing" if higher else "increasing"
            raise ValueError(
                f"app.yaml: color_thresholds.{metric}.thresholds[{idx}] must be "
                f"strictly {direction} because higher_is_better is "
                f"{str(higher).lower()} (got {current} after {previous})"
            )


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
    _validate_time_range_uniqueness(time_ranges)
    _validate_time_range_defaults(time_ranges)


def _validate_time_range_uniqueness(time_ranges) -> None:
    """Every ``key`` and every ``label`` must be unique across the list.

    A range is resolved by ``key`` and painted by ``label``. Two entries that
    share a key make the frontend mark both pills ``active`` for one selected
    range (``_rangePillsHTML`` compares ``r.key === activeKey``) and leave a
    saved range ambiguous; two entries that share a label render two
    indistinguishable pills. The document is used verbatim - labels are never
    trimmed and the comparison is case-sensitive - so the check is too. Every
    failure names the later entry's path and the duplicated value.
    """
    for field in ("key", "label"):
        seen: dict[str, int] = {}
        for idx, entry in enumerate(time_ranges):
            value = entry[field]
            if value in seen:
                raise ValueError(
                    f"app.yaml: time_ranges[{idx}].{field} duplicates "
                    f"time_ranges[{seen[value]}].{field} (got {value!r})"
                )
            seen[value] = idx


def _validate_duration_range(idx: int, entry) -> None:
    seconds = parse_duration(entry["key"], raise_on_invalid=False)
    if seconds is None or seconds <= 0:
        raise ValueError(
            f"app.yaml: time_ranges[{idx}].key must be a positive duration "
            f"or the open-ended {TIME_RANGE_MAX_KEY!r}"
        )
    if seconds > _MAX_DURATION_SECONDS:
        raise ValueError(
            f"app.yaml: time_ranges[{idx}].key must be <= {_MAX_DURATION_SECONDS} "
            f"seconds (100 years; got {seconds})"
        )
    if "seconds" in entry and entry["seconds"] is not None:
        _validate_int(f"time_ranges[{idx}].seconds", entry["seconds"],
                      min_value=1, max_value=_MAX_DURATION_SECONDS)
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
        # The name is a JSON key shipped through `/api/config` and named in
        # error/log lines. A non-string key breaks orjson; a lone surrogate
        # breaks the same encoder; a newline forges a line. Validate before the
        # path interpolates it.
        _validate_display_text(
            "audits.audit.suites name", suite_name, prefix="audits.yaml:"
        )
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
    # `null` is the documented "auto-detect" spelling and the sentinel
    # normalize_audit_suites() preserves; only a real value has to be a bool.
    # This is the same null handling `reasoning_effort` and `only` already had.
    if suite_cfg.get("skip_reasoning") is not None:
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
        if unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES:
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

# RFC 9110 token: the only header-name grammar httpx/h11 will send.
_HEADER_NAME_RE = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")


def _validate_header_name(path: str, name: str, *, prefix: str, noun: str) -> None:
    if not _HEADER_NAME_RE.fullmatch(name):
        raise ValueError(
            f"{prefix} {path} {noun} name {name!r} must be an HTTP token "
            "(ASCII letters, digits, and !#$%&'*+-.^_`|~ only)"
        )


def _validate_header_value(path: str, value: str, *, prefix: str) -> None:
    if value != value.strip():
        raise ValueError(f"{prefix} {path} must not have leading or trailing whitespace")
    for char in value:
        if char in "\r\n":
            raise ValueError(f"{prefix} {path} must not contain CR or LF")
        # Interior HTAB is legal in an RFC 9110 field value and h11 sends it;
        # edge HTAB is caught by the whitespace check above. Every other
        # control character (including NUL) and non-ASCII text is rejected.
        if char != "\t" and not 0x20 <= ord(char) <= 0x7E:
            raise ValueError(
                f"{prefix} {path} must be printable ASCII "
                f"(interior HTAB is allowed; no other control characters or "
                f"non-ASCII; got U+{ord(char):04X})"
            )


def _validate_string_map(path: str, mapping, *, prefix: str, noun: str) -> None:
    """Validate a header map against the wire (provider and webhook headers).

    Wire grammar and local policy are separate: httpx/h11 refuse a name that is
    not an HTTP token, and a value carrying CR/LF, NUL or another control
    character, non-ASCII text, or leading/trailing whitespace raises before the
    request is sent, so the provider test fails and a webhook notification is
    silently lost. An interior HTAB is legal on the wire and is accepted; this
    validator only rejects what the transport cannot send. Empty values are
    allowed (httpx sends them).
    """
    _validate_mapping(path, mapping, prefix=prefix)
    for name, value in mapping.items():
        _validate_string(f"{path} {noun} name", name, allow_empty=True, prefix=prefix)
        if not name.strip():
            raise ValueError(f"{prefix} {path} {noun} names must not be blank")
        _validate_header_name(path, name, prefix=prefix, noun=noun)
        _validate_string(f"{path}.{name}", value, allow_empty=True, prefix=prefix)
        _validate_header_value(f"{path}.{name}", value, prefix=prefix)


def _validate_headers(path: str, headers) -> None:
    """Validate the provider ``headers`` block against ``streaming._build_stream_request``."""
    _validate_string_map(path, headers, prefix="models.yaml:", noun="header")


def _metadata_numeric_bounds(key: str) -> tuple[int, int] | tuple[float, float]:
    """The consumer's own bound for a canonical metadata field.

    ``model_info._CANONICAL_NUMERIC_BOUNDS`` is the single numeric contract the
    metadata ingestion path applies before a value can reach SQLite or a
    response; reading it here (lazily, like the ``stats`` vocabulary import)
    makes a document override fail at load with its path instead of publishing
    an absurd value through the registry-override projection.
    """
    from backend import model_info

    return model_info._CANONICAL_NUMERIC_BOUNDS[key]


def _validate_model_metadata(path: str, model: dict) -> None:
    """Validate the metadata overrides against their consumer.

    ``models.build_model_registry`` stores ``supports_*`` as 1/0 and the rest
    verbatim, and ``models.registry_metadata_overrides()`` applies exactly
    those declared keys over the published projection (the observation store
    is never rewritten). A quoted ``"false"`` is the dangerous case: it is
    truthy in Python, so an operator disabling a capability would instead
    claim it.
    Counts and prices also use the consumer's numeric bounds, so an absurd
    value is a document error naming its path rather than a SQLite overflow
    that aborts the whole registry sync.
    """
    for key in MODEL_METADATA_KEYS:
        if key not in model:
            continue
        value = model[key]
        if value is None:
            continue
        key_path = f"{path}.{key}"
        if key in MODEL_METADATA_BOOL_KEYS:
            _validate_bool(key_path, value, prefix="models.yaml:")
        elif key in MODEL_METADATA_COUNT_KEYS:
            low, high = _metadata_numeric_bounds(key)
            _validate_int(key_path, value, min_value=low, max_value=high, prefix="models.yaml:")
        elif key in MODEL_METADATA_PRICE_KEYS:
            low, high = _metadata_numeric_bounds(key)
            _validate_number(key_path, value, min_value=low, max_value=high, prefix="models.yaml:")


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
    """Validate models.yaml structure - provider/model field presence, types, and uniqueness.

    The model-id character rule runs here too, so every consumer of this
    function (startup, hot reload through ``validate_documents``, and the
    deploy preflight) enforces it without a separate call.
    """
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
    validate_model_identifiers(cfg)


def validate_model_identifiers(models_doc: dict) -> None:
    """Reject a model id that cannot be logged or put on the wire unaltered.

    A model id is one half of every model key, a WebSocket identifier, a query
    parameter, and a value written into log lines. The provider-name contract
    already rejects control/format/line-separator characters; the id half was
    only checked for "non-empty string", so ``"m\nFORGED"`` produced extra log
    lines from every sink that echoed it. The same rule applies here, and the
    error names the document path instead of rewriting the value.

    This lives in the pure validator, not ``backend.models``: the loader must
    not import a new symbol from a module a fast-forward may not have written
    yet, and the deploy preflight must run the rule too.
    """
    for p_idx, provider in enumerate(models_doc.get("providers", [])):
        for m_idx, model in enumerate(provider.get("models", [])):
            model_id = model.get("id")
            if isinstance(model_id, str) and any(
                unicodedata.category(ch) in _TEXT_CONTROL_CATEGORIES for ch in model_id
            ):
                raise ValueError(
                    "models.yaml: "
                    f"providers[{p_idx}].models[{m_idx}].id contains "
                    "control/format/line-separator characters"
                )


def validate_history_budget(app_cfg: dict, models_cfg: dict, *,
                            container_mib: int | None = None) -> None:
    """Reject a document whose registry cannot fit the in-memory history budget.

    ``_validate_recent_history_cap`` is per model. The process holds one
    ``recent_history`` list per registry entry, so the accepted product is
    ``models × cap × measured RSS per record``; without this check a valid
    300-model registry at the longest accepted window measured 459 MB against
    the shipped 512 MB container. The estimate is calibrated on process RSS in
    a fresh child, because that is the resource the container limits; the old
    traced-heap constant admitted a 486-model registry whose load cost 210.7
    MiB against this 128 MB budget. The budget is a load-time rejection, never
    a runtime clamp: a shortened list would make uptime and range eligibility
    describe a different window than ``metrics.recent_history`` names.

    ``container_mib`` injects the container bound for tests and the preflight;
    ``None`` reads the process's real cgroup limit through ``hostlimits``, so
    the check follows the deployed container rather than a code constant.
    """
    from backend.state import history_cap

    metrics = app_cfg["metrics"]
    health = app_cfg["testing"]["health_check"]
    bench = app_cfg["testing"]["benchmark"]
    model_count = sum(len(provider.get("models", []))
                      for provider in models_cfg.get("providers", []))
    if not model_count:
        return
    window = parse_duration(metrics["recent_history"])
    cap = history_cap(window, health["interval"], bench["interval"], health["enabled"])
    budget_mb = metrics["recent_history_memory_budget_mb"]
    estimated_bytes = _history_budget_bytes(model_count, cap)
    budget_bytes = budget_mb * _BYTES_PER_MB
    if estimated_bytes > budget_bytes:
        raise ValueError(
            f"app.yaml: metrics.recent_history_memory_budget_mb ({budget_mb} MB) is too "
            f"small for {model_count} models x {cap} records x {_HISTORY_RECORD_BYTES} "
            f"B/record = {estimated_bytes / _BYTES_PER_MB:.1f} MB. Raise the budget, "
            f"shorten metrics.recent_history, lengthen the test intervals, or remove models."
        )
    if container_mib is None:
        container_mib = hostlimits.container_memory_mib()
    worst_limit = history_model_limit(app_cfg, container_mib=container_mib)
    if model_count > worst_limit:
        raise ValueError(
            f"app.yaml: {model_count} models x {cap} records fits the "
            f"{budget_mb} MB history budget but not the {container_mib} MB "
            f"container at the worst legal record shape "
            f"({_HISTORY_WORST_RECORD_BYTES} B/record, including the bounded error "
            f"and request_id text); the container-derived limit is {worst_limit} "
            f"models. Shorten metrics.recent_history, lengthen the test intervals, "
            f"lower cold_cache_mb, or remove models."
        )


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
    min_interval = n_models * STAGGER_SECONDS_PER_MODEL
    if bench["interval"] < min_interval:
        raise ValueError(
            f"app.yaml: testing.benchmark.interval ({bench['interval']}s) too short for stagger "
            f"with {n_models} models - need >= {min_interval}s "
            f"({n_models} models × {STAGGER_SECONDS_PER_MODEL / 60:g} min each). "
            f"Increase testing.benchmark.interval or disable stagger."
        )


def _validate_provider_entry(idx: int, provider, seen_provider_names: set[str]) -> None:
    _validate_mapping(f"models.providers[{idx}]", provider, prefix="models.yaml:")
    _check_keys("models.yaml:", f"providers[{idx}]", provider, PROVIDER_KEYS)
    _validate_string(f"models.providers[{idx}].name", provider["name"], prefix="models.yaml:")
    # The provider api_url is a request *base*: the streaming client appends
    # ``/chat/completions`` or ``/messages`` to its path and keeps its query.
    # A query is therefore allowed (Azure-style ``?api-version=...``) and a
    # fragment is refused; every other rule is the shared absolute-URL grammar
    # model-level api_url already uses, so a bare host, a non-http scheme, or
    # credentials cannot load and then fail after a dispatch.
    _validate_absolute_url(
        f"providers[{idx}].api_url",
        provider["api_url"],
        prefix="models.yaml:",
        allow_query=True,
    )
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
    # Optional outbound URLs: an absolute HTTP(S) target with no credentials,
    # no fragment, and no whitespace/control. provider_url is a homepage
    # (origin-shaped), so a query is refused there; models_url and
    # model_info_url are request targets and may carry one.
    for field in ("provider_url", "models_url", "model_info_url"):
        if field in provider:
            _validate_absolute_url(
                f"providers[{idx}].{field}",
                provider[field],
                prefix="models.yaml:",
                allow_query=field != "provider_url",
            )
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
    if "api_url" in model:
        _validate_absolute_url(f"{path}.api_url", model["api_url"], prefix="models.yaml:")
    if "hf_id" in model:
        _validate_hf_id(f"{path}.hf_id", model["hf_id"])
    if "request_options" in model:
        _validate_request_options(
            f"models.providers[{idx}].models[{midx}].request_options",
            model["request_options"],
        )
    _validate_model_metadata(path, model)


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


# ── one validation sequence ────────────────────────────────────────────────


def validate_documents(
    app_cfg: dict,
    models_cfg: dict,
    audits_doc: dict | None,
    *,
    console_log_levels: dict[str, int] | None = None,
    container_mib: int | None = None,
) -> dict | None:
    """Run every document and cross-document validator in the loader's order.

    This is the one sequence ``backend.config.reload_config()`` and
    ``scripts/deploy/check_config.py`` call. The deployment preflight used to
    restate the calls and missed the newest cross-document check, so it could
    accept a document the server refuses at startup - exactly the outage it
    exists to prevent. A validator added here is therefore part of both paths.

    Order is the contract: ``app.yaml`` structure, the owner-supplied log-level
    vocabulary, ``models.yaml`` structure, ``audits.yaml`` structure, then the
    cross-document stagger and history-budget invariants. Two bad documents
    report the same first error through either consumer.

    Returns the validated ``audit`` section, or ``None`` when the audits
    document is not configured. Suite normalization stays with the loader,
    which also owns the audits file path and the in-memory config mutation.

    ``console_log_levels`` defaults to ``state.CONSOLE_LOG_LEVELS`` through a
    function-local import, so this module keeps no backend-state import edge at
    load time.

    ``container_mib`` is the history container bound; ``None`` probes the real
    cgroup limit (see ``validate_history_budget``), and tests inject the value
    so the full-document boundary is deterministic on any host.
    """
    if console_log_levels is None:
        from backend.state import CONSOLE_LOG_LEVELS

        console_log_levels = CONSOLE_LOG_LEVELS
    validate_app_config(app_cfg)
    validate_log_level(app_cfg["app"]["log_level"], console_log_levels)
    validate_models_config(models_cfg)
    audits_cfg = validate_audits_config(audits_doc)
    validate_benchmark_stagger(app_cfg, models_cfg)
    validate_history_budget(app_cfg, models_cfg, container_mib=container_mib)
    return audits_cfg or None
