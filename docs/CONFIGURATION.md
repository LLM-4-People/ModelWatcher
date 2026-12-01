# Configuration reference

ModelWatcher is configured via three YAML files in `config/`. The YAML files are the **sole source of truth** - the codebase has no hardcoded defaults. `reload_config()` validates every document before mutating runtime state. Validation is strict at every level: a document root that is not a mapping is rejected with `root must be a mapping` (`ValueError`) — except an empty `audits.yaml`, which means "not configured" — unknown keys are rejected with their full path, and cross-field invariants cover benchmark-stagger capacity, score-weight keys and sums, time-range durations and their single default owners, the `app.log_level` vocabulary, and the webhook `filters` keys / `events` names and booleans. In `models.yaml`, `archived`, `auto_archive`, and `reset_epoch` must be true or false (a real YAML boolean) — a quoted `"false"` is rejected rather than truthy-coerced. An unresolved `${VAR}` reference stays literal and is logged once per field. If a required value is missing or invalid at startup, the app fails fast with a clear error; on hot reload the last valid config stays live and the watcher keeps watching.

Example files are provided: `config/app.yaml.example`, `config/models.yaml.example`, `config/audits.yaml.example`. Copy them (dropping the `.example` suffix) and edit.

## Table of contents

- [app.yaml](#appyaml) - Runtime tuning
  - [app](#app---application-identity) - Application identity
  - [server](#server---connection-limits) - Connection limits
  - [testing](#testing---test-scheduling-and-execution) - Test scheduling and execution
    - [testing.benchmark](#testingbenchmark---full-streaming-benchmarks) - Full streaming benchmarks
    - [testing.health_check](#testinghealth_check---lightweight-health-checks) - Lightweight health checks
    - [testing.probe](#testingprobe---capability-detection-probes) - Capability detection probes
  - [metrics](#metrics---data-retention-and-aggregation) - Data retention and aggregation
  - [auto_archive](#auto_archive---automatic-archiving-of-offline-models) - Automatic archiving
  - [stalls](#stalls---stall-detection-thresholds-inter-token-latency) - Stall detection thresholds
  - [websocket](#websocket---websocket-settings) - WebSocket settings
  - [notifications](#notifications---notification-system) - Notification system
    - [notifications.events](#notificationsevents) - Event toggles
    - [notifications.in_app](#notificationsin_app) - In-app toast settings
    - [notifications.push](#notificationspush) - Push subscription storage and dispatch bounds
    - [notifications.rate_limits](#notificationsrate_limits) - Rate limits
    - [notifications.webhooks](#notificationswebhooks) - Webhook channels
  - [color_thresholds](#color_thresholds---tier-system) - Tier system
    - [color_thresholds.tiers](#color_thresholdstiers) - Tier definitions
    - [color_thresholds.<metric>](#color_thresholdsmetric) - Per-metric thresholds
  - [scores](#scores---composite-scores) - Composite scores
  - [time_ranges](#time_ranges---modal-chart-time-ranges) - Modal chart time ranges
    - [Eligible ranges](#eligible-ranges) - Which range pills activate for a model
- [models.yaml](#modelsyaml) - Provider definitions
  - [Provider fields](#provider-fields) - Required and optional provider-level fields
  - [Model fields](#model-fields) - Required and optional per-model fields
  - [request_options](#request_options) - Control which request parameters are sent to OpenAI-compatible APIs
- [audits.yaml](#auditsyaml) - Audit suite definitions
  - [Top-level fields](#top-level-fields) - Master toggle and suite dict
  - [Suite fields](#suite-fields) - Per-suite configuration (url, stream, count, skip_reasoning, etc.)
- [Environment variables](#environment-variables) - API keys, overrides, server bind
  - [Provider API keys](#provider-api-keys) - Env var references via ${VAR_NAME} syntax
  - [Config file path overrides](#config-file-path-overrides) - MW_MODELS_YAML, MW_APP_YAML, etc.
  - [Server bind](#server-bind) - HOST, PORT, FORWARDED_ALLOW_IPS
  - [Diagnostics](#diagnostics) - MW_DISABLE_TESTS
- [Cross-file relationships](#cross-file-relationships) - How config values reference each other

---

## app.yaml

### `app` - application identity

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `name` | string | (required) | Display name - used in HTML title, manifest, footer, push notification titles |
| `description` | string | (required) | Short description - used in meta tags, manifest, og:description |
| `debug` | bool | (required) | Enable uvicorn `--reload` (hot-reload backend on file change). Only used when running locally without Docker. The published Docker image does not use `--reload`. |
| `static_url_prefix` | string | (required) | URL prefix for frontend assets (e.g. `/frontend`). Startup-only: asset routes and the static mount are registered at import time, so a reload that changes this value keeps the startup prefix and logs a restart-required warning. |
| `log_level` | string | (required) | Logging verbosity: `"debug"`, `"info"`, `"warning"`, `"error"` (case-insensitive; normalized to lowercase). Controls both backend Python logs and browser console output. |
| `site_url` | string | (required) | Public URL of the dashboard - used in CSP `base-uri`, webhook payloads, WS allowed origins. |
| `vapid_email` | string | (required) | VAPID subject claim for web push (`mailto:` or `https:` URL). |

```yaml
app:
  name: "ModelWatcher"
  description: "Real-time LLM API monitoring dashboard"
  debug: true
  static_url_prefix: "/frontend"
  log_level: "info"
  site_url: "https://your-domain.example.com"
  vapid_email: "mailto:you@your-domain.example.com"
```

### `server` - connection limits

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_connections` | int | (required) | Max concurrent HTTP connections (excess returns 503). Safety net - nginx is the primary limiter. |
| `http_connect_timeout` | number | (required) | HTTP connect timeout in seconds for outbound API requests to providers. The same value is the budget for every provider-metadata fetch as a whole - every redirect hop and the capped body read (model listing, per-model detail, Ollama `/api/show`, HuggingFace) - through `_metadata_timeout()`, not a per-socket-read timeout; there is no separate metadata timeout. |
| `http_pool_max` | int | (required) | Max connections in the httpx connection pool. |

### `testing` - test scheduling and execution

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_retries` | int | (required) | Retries on test failure (benchmark/health only; HTTP 4xx never retried). |
| `initial_delay` | number | (required) | Seconds to wait before first test run. |
| `retry_delay` | number | (required) | Seconds between retry attempts. |
| `stream_activity_timeout` | number | (required) | Seconds before declaring a stream stalled. |
| `timeout` | number | (required) | Request timeout in seconds (shared by benchmark, health, audit, and probe tests). |
| `max_event_bytes` | int | (required) | Cap in bytes for one SSE event, including the incomplete tail while a chunk is being assembled. A provider event larger than this is a protocol failure (`ProviderProtocolError`, stored as "Malformed response") instead of an unbounded buffer. Owned by this section, mapped to `c.max_event_bytes`, and read only by `streaming.aiter_sse_events()`. Must be an integer >= 1024; the example uses `1048576` (1 MiB). It bounds one event, not total stream size: any number of smaller events may flow through one request. |
| `max_concurrent_tests` | int | (required) | Max models tested concurrently (global limit). Must be an integer >= 1. |

#### `testing.benchmark` - full streaming benchmarks

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `interval` | int | (required) | Run benchmarks every N seconds. |
| `stagger` | bool | (required) | Run only one provider's benchmarks at a time - providers cycle in sorted order. `false` runs all providers concurrently (up to `max_concurrent_tests`). |
| `target_total_tokens` | int | (required) | Total output token ceiling for all models (reasoning + answer combined). Models that exceed this stop at the ceiling (`finish_reason="length"`). |
| `min_tokens` | int | (required) | Minimum tokens for a valid benchmark result (checked against `completion_tokens`). |
| `min_chunks` | int | (required) | Minimum streaming chunks for a valid benchmark result (independent of `min_tokens`). |
| `anthropic_thinking_budget` | int\|null | no | Anthropic-specific `budget_tokens` for extended thinking. `null` (or omitted) disables Anthropic extended thinking (param omitted). |
| `prompts.suffix` | string | (required) | Suffix appended to every random prompt - drives output length for TPS/TTFT measurement. |

#### `testing.health_check` - lightweight health checks

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | (required) | Enables lightweight health checks (reachability + TTFT only). |
| `interval` | int | (required) | Health check interval in seconds (more frequent than benchmarks). |
| `max_tokens` | int | (required) | Maximum output tokens for health checks. |
| `prompts` | list[string] | (required) | Short prompts designed to elicit a small number of tokens naturally. |

#### `testing.probe` - capability detection probes

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | (required) | Enables capability detection probes. |
| `interval` | int | (required) | How often to probe in seconds. |
| `retry_backoff` | int | (required) | Seconds after a **failed** probe before it is retried. A returned failure (the probe ran and parsed no response) is scheduled one backoff later; a crash that produces no result leaves the schedule untouched. Default `900`. |
| `max_tokens` | int | (required) | Token budget for each probe request (reasoning models need more). |

Probes detect: vision, tools, structured output, cache support, and thinking/reasoning capability. Probe timeout uses `testing.timeout`.

### `metrics` - data retention and aggregation

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `retention_days` | int | (required) | Days of live-model test results to retain in SQLite (older deleted by `cleanup_interval`). Archived models are exempt from this window; `archived_retention_days` is their bound. See [Eligible ranges](#eligible-ranges). |
| `archived_retention_days` | int\|float\|null | (required) | Days of **archived**-model history to retain. Archived models are exempt from `retention_days` (archiving preserves history), so this is the only bound on their test, audit, and probe rows. `null` (the only opt-out) keeps every archived row forever; a positive number prunes rows older than that many days during `cleanup_interval`. Zero, negative, and non-finite values are rejected at load (a zero-day bound would delete the row the archive just preserved). Hot-reloadable. |
| `uptime_window` | number | (required) | Uptime calculation window in seconds. |
| `recent_history` | duration | (required) | Duration of recent history kept in memory (e.g. `2d`, `2h`, `1w`). Cap is dynamically computed. |
| `min_data_points_score` | int | (required) | Minimum data points needed to compute composite scores. |
| `min_data_points_trend` | int | (required) | Minimum data points per half for trend computation. |
| `history_query_limit` | int | (required) | Maximum rows returned by history queries (modal charts, history tables). |
| `provider_fetch_ttl` | number | (required) | How often (seconds) to re-fetch provider page titles/logos. |
| `cleanup_interval` | int | (required) | How often (seconds) to run DB cleanup: delete old results and orphaned rows, refresh planner statistics after a large purge, and reclaim free pages per `vacuum_freelist_pct`. |
| `vacuum_freelist_pct` | int | (required) | Freelist trigger for storage reclamation, as a percentage of the database file. Owned by this section and mapped to `c.vacuum_freelist_pct`; `db.maintain_storage()` is the sole consumer. `0` disables reclamation. Otherwise cleanup runs one bounded `PRAGMA incremental_vacuum` pass when the freelist reaches this percentage of `page_count` (`100` means reclaim whenever any page is free), reclaiming at most the same percentage per pass. Must be an integer 0–100. The database runs `auto_vacuum=INCREMENTAL` (new files from creation; an existing file is converted by `storage.converge_layout()` with a single `VACUUM` when either layout value differs). `0` also disables the periodic WAL TRUNCATE, so a busy WAL keeps its high-water mark until the process restarts or another cycle reclaims. |
| `write_batch_interval` | float | (required) | How often (seconds) to flush buffered SQLite writes and WS broadcasts. |
| `write_batch_max_buffer` | int | (required) | Maximum buffered results before triggering an immediate flush. |
| `write_batch_max_pending` | int | (required) | Hard capacity for buffered plus in-flight writes; must be `>= write_batch_max_buffer`. At the cap a new row is written synchronously instead of buffered, and the scheduler stops dispatching while `is_saturated()` holds. |

Duration strings: `s` (seconds), `m` (minutes), `h` (hours), `d` (days), `w` (weeks), `mo` (30-day months). Bare integers are treated as seconds.

### `auto_archive` - automatic archiving of offline models

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | (required) | Master toggle. Stops new auto-archiving but does NOT unarchive previously archived models. |
| `offline_duration` | duration | (required) | Auto-archive after this much continuous offline (error status). Uses duration strings (e.g. `1d`, `2d`, `1w`). |

Archived models stop being tested but remain visible in the UI. Auto-archived models are recorded with `archived_by: auto` in the DB (manual YAML archives use `manual`) so the two sources can be tracked separately. Per-model or per-provider opt-out: set `auto_archive: false` in `models.yaml` (an explicit `archived: false` also keeps a model exempt from auto-archiving until the directive is removed).

### `stalls` - stall detection thresholds (inter-token latency)

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `visible_threshold_ms` | number | (required) | User-visible stall: ITL above this is a pause a human can perceive. |
| `hiccup_threshold_ms` | number | (required) | Fallback hiccup threshold when median ITL is unavailable. |
| `hiccup_multiplier` | float | (required) | Adaptive hiccup multiplier: ITL > this x median is a hiccup. |
| `batching_log_threshold` | float | (required) | Tokens-per-chunk ratio above which delivery is considered batched (log-only, does not affect metrics). |

### `websocket` - webSocket settings

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `allowed_origins` | list[string] | (required) | Empty list = all origins allowed (not recommended for production). Protocol-level ping/pong is not configured here: it is owned by the Dockerfile `ENV` block (`UVICORN_WS_PING_INTERVAL` / `UVICORN_WS_PING_TIMEOUT`), which uvicorn and the `__main__` runner read. |

### `notifications` - notification system

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | (required) | Master toggle for all notification delivery (push, webhook, in-app). |
| `webhook_timeout` | number | (required) | Total wall-clock budget for one webhook delivery (seconds), also passed to httpx as its per-read timeout. Covers connect, headers, the capped non-2xx body read, and response close; a peer that drips bytes under the per-read timeout still fails at this total budget. |
| `push_ttl` | int | (required) | Push notification TTL (seconds). |
| `events` | object | (required) | Which events trigger notifications (see below). |
| `degraded_tps_tier` | int | (required) | Tier index (`0` to `tiers.length - 1`) that triggers TPS degradation alerts. |
| `degraded_ttft_tier` | int | (required) | Tier index (`0` to `tiers.length - 1`) that triggers TTFT degradation alerts. |
| `metric_cooldown_seconds` | int | (required) | Cooldown for repeated "initial" metric-degradation notifications per model+metric, in seconds. `0` disables the cooldown; "further" and "recovery" transitions always fire. Metric events are never gated by `status_cooldown_seconds`. |
| `cooldown_max_entries` | int | (required) | Hard bound on each in-memory cooldown map (metric and status). Stale entries are pruned first; a burst beyond the bound evicts the oldest entries. |
| `status_cooldown_seconds` | int | (required) | Cooldown for repeated status-change notifications per model, in seconds. It gates only `degraded`, `recovered`, `recovered_offline`, `recovered_degraded`, and `partially_recovered`; metric events use `metric_cooldown_seconds`. `0` disables it, and `offline` always bypasses it. |
| `in_app` | object | (required) | In-app toast notification settings (see below). |
| `push` | object | (required) | Push subscription storage and dispatch bounds (see below). |
| `rate_limits` | object | (required) | Rate limits for API endpoints (requests per minute, see below). |
| `webhooks` | list | (required) | Webhook channels (set to `[]` when not using webhooks). |

#### `notifications.events`

| Field | Type | Description |
|-------|------|-------------|
| `offline` | bool | Model goes down |
| `recovered` | bool | Model recovers (from offline or degraded) |
| `degraded` | bool | Model degraded (stream error, insufficient output, or critical metrics) |
| `degraded_tps` | bool | TPS drops below chosen tier |
| `recovered_tps` | bool | TPS recovers above chosen tier |
| `degraded_ttft` | bool | TTFT rises above chosen tier |
| `recovered_ttft` | bool | TTFT recovers below chosen tier |
| `provider_changed` | bool | Provider added to or removed from config |
| `model_changed` | bool | Model added to or removed from existing provider |

#### `notifications.in_app`

| Field | Type | Description |
|-------|------|-------------|
| `enabled` | bool | Enables in-app toast notifications |
| `toast_duration_ms` | int | How long toasts stay visible (milliseconds) |
| `history_size` | int | Max notifications kept in in-memory history |
| `retention_days` | int | Days before in-app history entries are deleted |
| `api_response_cap` | int | Max notifications returned by `/api/notifications` |

#### `notifications.rate_limits`

| Field | Type | Description |
|-------|------|-------------|
| `prefs_per_minute` | int | Max `PUT /api/push/preferences` per minute per IP |
| `push_test_per_minute` | int | Max `POST /api/push/test` per minute (global, not per-IP) |
| `subscribe_per_minute` | int | Max `POST /api/push/subscribe` per minute per IP |
| `validate_per_minute` | int | Max `GET /api/push/validate` per minute per IP |
| `client_error_per_minute` | int | Max `POST /api/client-error` per minute per IP |

#### `notifications.push`

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_per_client` | int | (required) | Max stored subscriptions per `client_id`. Older rows are trimmed on subscribe, in the same transaction. |
| `max_total` | int | (required) | Max stored subscriptions across all clients. |
| `retention_days` | int | (required) | Rows with `last_active` older than this are purged by the periodic cleanup and at startup. When the table is full, only rows this stale are evicted to admit a new subscriber; if none are, the subscribe is rejected with 503. |
| `dispatch_concurrency` | int | (required) | Parallel outbound push calls per notification. |
| `dispatch_timeout` | number | (required) | Overall time budget (seconds) for one notification's push fan-out. Unfinished sends are cancelled and a warning logs sent/skipped/failed counts. |

#### `notifications.webhooks`

Each webhook entry:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | no | Webhook label used in log messages (falls back to the URL prefix when omitted) |
| `url` | string | yes | Webhook URL (receives HTTP POST with JSON payload) |
| `secret` | string | no | HMAC-SHA256 signing secret (`X-ModelWatcher-Signature` header) |
| `filters.providers` | list | no | Provider allowlist (empty = all) |
| `filters.models` | list | no | Model allowlist (empty = all) |
| `events` | object | no | Per-event toggles whose keys are notification event names from `state.EVENT_LABELS` (not arbitrary strings); omitted events default to `true`. An omitted split recovery inherits its parent (`recovered_offline`/`recovered_degraded` → `recovered`; `partially_recovered` → `recovered_degraded` → `recovered`), so `recovered: false` suppresses every variant without an explicit `true`. |

`filters` itself is a mapping: omit it or use `{}` for no restriction. An empty list inside `filters.providers`/`filters.models` means "all", not "none". `events` must be a mapping whose keys are known notification event names and whose values are booleans; an unknown name or a non-boolean value (for example the string `"off"`) is rejected at load instead of aborting notification dispatch at runtime. `recovered_tps` and `recovered_ttft` are independent metric toggles and do not inherit `recovered`.

```yaml
webhooks:
  - name: "Slack"
    url: "https://hooks.slack.com/services/..."
    secret: ""
    filters:
      providers: []
      models: []
    events:
      offline: true
      recovered: true
```

### `color_thresholds` - tier system

Defines the quality tiers and per-metric thresholds. All metric thresholds reference the shared tier palette by position. The number of tiers is configured here, not in code: every consumer derives its count from `tiers.length` — the backend's score bands and critical-tier boundary, and the frontend's score colours, chart tier bands, and score-range filter chips.

#### `color_thresholds.tiers`

The shipped configuration declares five tiers, best to worst (any count works as long as every metric's threshold list has one entry per tier):

| Index | Label | Color class |
|-------|-------|-------------|
| 0 | Excellent | `accent-400` |
| 1 | Good | `success-400` |
| 2 | OK | `warn-400` |
| 3 | Bad | `danger-400` |
| 4 | Critical | `danger-700` |

Score ranges follow the tier count. Composite scores are 0–100, so the frontend's filter chips project the configured tier list evenly onto that scale: with N tiers the bands start at `100 - 100/N`, then `100 - 200/N`, and so on down to `<100/N`. Each chip is half-open `[min, max)` and carries its tier's colour. The shipped five tiers therefore read `≥80 pts`, `60–<80 pts`, `40–<60 pts`, `20–<40 pts`, `<20 pts`; a four-tier schema reads `≥75 pts`, `50–<75 pts`, `25–<50 pts`, `<25 pts`. Boundaries print at the same one-decimal precision as score badges.

#### `color_thresholds.<metric>`

Each metric entry:

| Field | Type | Description |
|-------|------|-------------|
| `higher_is_better` | bool | **Required.** `true` = higher is better (e.g. TPS); `false` = lower is better (e.g. TTFT). Config validation rejects a missing or non-boolean value. |
| `thresholds` | list[N] | One threshold per configured tier. For `higher_is_better: true`, `>=` each threshold. For `false`, `<` each threshold. |

Metrics with thresholds:

| Metric | Direction | Thresholds | Meaning |
|--------|-----------|------------|---------|
| `uptime` | higher | [99, 95, 85, 50, 0] | Percentage |
| `tps` | higher | [100, 50, 30, 15, 0] | Tokens/sec |
| `ttft` | lower | [1000, 3000, 5000, 10000, 0] | Milliseconds |
| `stall_count` | lower | [1, 2, 3, 15, 0] | Count |
| `raw_p99_itl_ms` | lower | [30, 80, 200, 500, 0] | Milliseconds |
| `raw_median_itl_ms` | lower | [15, 25, 40, 80, 0] | Milliseconds |
| `raw_max_itl_ms` | lower | [200, 500, 1000, 5000, 0] | Milliseconds |
| `effective_itl_tail_ratio` | lower | [2.0, 4.0, 10, 25, 0] | P99/P50 ratio |
| `chunk_token_ratio` | lower | [1.5, 3.0, 5.0, 8.0, 0] | Tokens per SSE delivery |
| `burst_arrival_pct` | lower | [5, 15, 30, 50, 0] | Percentage |
| `chunk_token_cv` | lower | [0.1, 0.3, 0.5, 1.0, 0] | Coefficient of variation |

### `scores` - composite scores

Each score is a weighted average of metric tiers (0-1 normalized).

| Section | Field | Description |
|---------|-------|-------------|
| `consistency.weights` | object | Weighted metrics: `stall_count`, `effective_itl_tail_ratio`, `chunk_token_ratio`, `burst_arrival_pct` |
| `speed.weights` | object | Weighted metrics: `ttft_ms`, `tps` |
| `reliability.availability_weight` | float | Weight for uptime |
| `reliability.quality_weight` | float | Weight for quality (consistency + speed) |

Each weight key must be one of the result keys that scoring actually reads, and every one of those keys must be present: config validation compares the set against `stats._CONSISTENCY_METRICS` / `stats._SPEED_METRICS` and fails with `scores.<section>.weights.<key>` for a missing or unknown key (the old spelling `ttft` instead of `ttft_ms` used to validate and then contribute nothing, collapsing the score). The weights in each `weights` object must sum to 1.0 (absolute tolerance 1e-9), with every weight non-negative and at least one positive. The reliability `availability_weight + quality_weight` must also sum to 1.0, with each weight in `[0, 1]`.

Editing `color_thresholds` or any `scores.*` value is a hot-reload, not a restart: `reload_config()` snapshots the old values, and when they changed it refreshes every cached model's derived analysis (scores, card/range memos, R, and the trend map through `stats.refresh_entry_analysis()`), persists the refreshed scores/trends to `model_state`, and invalidates `/api/metrics` once. The badge, chart line, and persisted state therefore describe the new config immediately rather than waiting for the next test result.

```yaml
scores:
  consistency:
    weights: { stall_count: 0.35, effective_itl_tail_ratio: 0.30, chunk_token_ratio: 0.20, burst_arrival_pct: 0.15 }
  speed:
    weights: { ttft_ms: 0.50, tps: 0.50 }
  reliability:
    availability_weight: 0.75
    quality_weight: 0.25
```

### `time_ranges` - modal chart time ranges

A list of time range definitions for modal chart views. The client uses these for range pills; the server uses them for bucketed aggregation.

| Field | Type | Description |
|-------|------|-------------|
| `key` | duration or `"max"` | Duration identifier (e.g. `"12h"`, `"7d"`, `"30d"`), or the open-ended `"max"` range (optional, at most one) |
| `label` | string | Display text shown on range pills (e.g. `"All"`) |
| `default_chart` | bool | Initial chart range on desktop screens; exactly one entry must set it |
| `default_chart_mobile` | bool | Initial chart range on mobile screens; exactly one entry must set it |
| `default_history` | bool | Initial history-table range on desktop screens; exactly one entry must set it |
| `default_history_mobile` | bool | Initial history-table range on mobile screens; exactly one entry must set it |

For a duration entry `seconds` is auto-computed from `key` by the loader (`config.py`, through `config_validation.parse_duration()`); if `seconds` is present explicitly, it must equal that parsed duration (the key is the label users read, so `key: "4h"` with `seconds: 60` is rejected). The
open-ended range uses the literal key `"max"` (conventionally labelled `"All"`):
its `seconds` must be absent or `null` because there is no window to measure,
and the frontend sends no `since` for it. A positive `seconds` on the `max`
entry is rejected, and a second `max` entry is rejected. It is an optional
addition to the list - a configuration without it keeps working - and it may
own a `default_*` flag like any other entry.

The four `default_*` flags are optional per entry, but **exactly one entry must set each flag**: zero owners or more than one owner is a startup/hot-reload configuration error, and a non-boolean value (for example a quoted `"true"`) is rejected. `config.py` resolves the owners once into `c.time_range_defaults` (`{"chart": key, "chart_mobile": key, "history": key, "history_mobile": key}`), which `/api/config` ships as `time_range_defaults`; the frontend reads its initial chart and history ranges from that field and never hardcodes a range key.

```yaml
time_ranges:
  - { key: "4h", label: "4h", default_history_mobile: true }
  - { key: "12h", label: "12h" }
  - { key: "24h", label: "24h", default_chart_mobile: true }
  - { key: "3d", label: "3d", default_history: true }
  - { key: "7d", label: "7d", default_chart: true }
  - { key: "14d", label: "14d" }
  - { key: "30d", label: "30d" }
  - { key: "max", label: "All" }
```

#### Eligible ranges

A configured range only lights up for **charts** when it is usable for that model. A range is eligible when **all** of these hold:

- A benchmark exists for the model (a model with no benchmark has no chart range at all).
- The range window reaches the most recent benchmark (`now - last benchmark < range duration`).
- Its duration is at least **4× `testing.benchmark.interval`** — below that a pill holds too few benchmark samples to resolve anything.
- The model's data spans the full range (`now - first result >= range duration`).
- For ranges inside `metrics.recent_history`, at least 2 benchmark records fall in the window.

Eligibility is evaluated per model, so different models can show different pills. With the example `testing.benchmark.interval: 7200` (2 h), the minimum eligible range is `8h`; a `4h` entry could never activate. Keep every configured range within `metrics.retention_days`, since older data is purged and the span test will fail — with `retention_days: 90`, a `90d` range can never be fully spanned for a live model.

The server appends the semantic key `"max"` to the end of both lists whenever the model has data (and, for charts, a benchmark), even when this configuration does not name a `max` entry. That is what keeps an old or archived model's All-time view reachable.

**History tables use a different rule.** The chart floor exists because a plot needs several points; a history table needs only a window that contains records. The server therefore ships a second list (`history_ranges`) where a range is eligible when the model has data and its latest activity (benchmark **or** health check) falls inside the window — no 4× interval floor, no data-span test, and one row is enough. This is what lets `default_history_mobile: 4h` take effect even when `testing.benchmark.interval` is 4 h or longer, and what makes a saved or default range resolvable for a model that has only one recent check. The modal renders its history preset row from `history_ranges` (every eligible window plus All), while the chart's pills and default come from `available_ranges`; a saved or default history window is resolved against the former, never the chart list.

**Retention exempts archived models, up to their own bound.** `metrics.retention_days` purges only live models' rows; archived models keep their test, audit, and probe history (see `auto_archive`) and are pruned only by `metrics.archived_retention_days` when that is configured (with `null` they are kept forever). A live or archived model whose last row is purged loses its `first_ts_epoch` rather than advertising ranges for data that no longer exists, and the served `available_ranges`/`history_ranges` follow the purge immediately.

---

## models.yaml

Defines LLM providers and their models. API keys reference environment variables via `${VAR_NAME}` syntax, resolved at load time.

### Provider fields

| Field | Required | Type | Description |
|-------|----------|------|-------------|
| `name` | yes | string | Provider display name (used in model keys: `"ProviderName::model_id"`, must be unique). May contain spaces, dots, accents and CJK. A comma is rejected (it is the wire separator of `?providers=A,B`); `::` is rejected because it is the model-key separator (`A` + model `B::m` and `A::B` + model `m` would both compose `A::B::m`, collapsing two registry entries into one id); leading or trailing whitespace is rejected because `?providers=` trims tokens and could never select the padded name. Control characters, path separators, `..`, and glob metacharacters (`*?[]`) are rejected too — the name is also the cached-favicon filename stem. Model ids themselves may contain `::`; with no `::` in any provider name, splitting a key at its first separator recovers the provider and the complete id. |
| `api_url` | yes | string | Base API URL. `"anthropic"` in the URL triggers the Anthropic streaming path. `https://` added if missing. |
| `api_key` | no | string | API key via `${VAR_NAME}` env var (unresolved vars stay as literal `${...}` strings). Optional, but providers that require authentication fail without it. |
| `models` | yes | list | Non-empty list of model objects |
| `concurrent_models` | no | int | Models tested concurrently within this provider. Must be an integer >= 1 (default: 1 = sequential). `0`/negative values are rejected at config load: the provider would be permanently due and permanently undispatchable, and a negative value reaches the concurrency gate as a raw error. |
| `provider_url` | no | string | Override provider homepage URL for favicon/title fetching and frontend link. Auto-derived from `api_url` when omitted. |
| `models_url` | no | string | Override the auto-detected `/models` endpoint for listing available models. |
| `model_info_url` | no | string | Per-model detail endpoint; `{model_id}` is replaced with the model ID. |
| `headers` | no | dict | Custom HTTP headers merged into all API requests to this provider |
| `request_options` | no | object | Control which request parameters are sent (see below) |
| `archived` | no | bool | `true` = archive all models (manual); `false` = explicitly unarchive (any source) and stay exempt from auto-archive; omit = clear a manual archive (auto-archive state is preserved) |
| `auto_archive` | no | bool | `false` = exempt this provider from auto-archiving |
| `reset_epoch` | no | bool | `true` = force immediate retest of all models after config reload (stripped from YAML after processing) |

### Model fields

| Field | Required | Type | Description |
|-------|----------|------|-------------|
| `id` | yes | string | API model identifier sent to the provider (e.g. `"gpt-4o"`) |
| `name` | no | string | Display name (defaults to `id`) |
| `hf_id` | no | string | Override HuggingFace model ID for metadata enrichment (e.g. `"org/Model-Name"`) |
| `api_url` | no | string | Per-model API URL override. `https://` added if missing. |
| `request_options` | no | object | Per-model overrides merged on top of provider-level `request_options` |
| `archived` | no | bool | Same semantics as provider-level `archived` |
| `auto_archive` | no | bool | `false` = exempt this model from auto-archiving |
| `reset_epoch` | no | bool | `true` = force immediate retest after config reload |

### `request_options`

All optional. Set at provider level and/or per-model (model overrides merge on top). `token_param`, `stream_options`, and `logprobs` apply to OpenAI-compatible endpoints only. `max_tokens` applies to benchmark, health, and probe requests for both API formats.

| Field | Default | Values | Description |
|-------|---------|--------|-------------|
| `token_param` | `"both"` | `"both"`, `"completion"`, `"legacy"` | `"both"` sends `max_completion_tokens` + `max_tokens`; `"completion"` sends `max_completion_tokens` only (modern APIs); `"legacy"` sends `max_tokens` only (older APIs like DeepSeek) |
| `stream_options` | `true` | bool | `true` includes `stream_options: {include_usage: true}`; `false` omits it |
| `logprobs` | `true` | bool | `true` includes `logprobs: true` in benchmark requests; `false` omits it (health checks never send it) |
| `max_tokens` | `null` | int | Overrides the per-test-type output ceiling (`testing.benchmark.target_total_tokens`, `testing.health_check.max_tokens`, `testing.probe.max_tokens`). Use for reasoning models that need more output budget to emit an answer |

```yaml
providers:
  - name: "Example OpenAI-Compatible"
    api_url: "https://api.example.com/v1"
    api_key: "${EXAMPLE_API_KEY}"
    models:
      - id: "model-id"
        name: "Display Name"

  - name: "Example Anthropic"
    api_url: "https://api.anthropic.com/v1"
    api_key: "${ANTHROPIC_API_KEY}"
    models:
      - id: "claude-sonnet-4-20250514"
        name: "Claude Sonnet 4"
```

---

## audits.yaml

Defines automated compliance test suites that run against monitored LLM endpoints. Currently, the only compatible suite is [SynBad](https://github.com/synthetic-lab/synbad). The suite system is designed to be extensible - additional suite providers will be added in the future.

**The file is optional, but not forgiving.** Only a *missing* `audits.yaml` disables auditing (`audit_enabled: false`, `audit_interval: null`, no suites) without an error. A file that exists must validate: an empty file or an explicit `audit: null` means "not configured", but a malformed document, a non-empty root without an `audit` key, or any invalid field raises a `ValueError` naming the file and path. That fails startup before any config is mutated. On a hot reload the previous config is **not** partially applied: the watcher rejects the document, logs one `FATAL: invalid config hot-reload rejected` line naming the file and the error, and keeps serving the last applied config while it keeps watching. Fixing the file and saving again applies it without a restart; a process that has no valid config at startup still fails fast.

### Top-level fields

| Field | Required | Type | Description |
|-------|----------|------|-------------|
| `enabled` | yes | bool | Master toggle for audit tests |
| `interval` | yes | int | How often to run audit tests, in integer seconds (validated as an integer >= 60; duration strings such as `6h` are not accepted here) |
| `suites` | yes when `enabled` is true | object | Dict of suite configurations (keyed by suite name). An enabled audit must name at least one suite whose `enabled` is `true`; an empty dict or an all-disabled set is rejected. With `enabled: false`, `suites` may be omitted. |

### Suite fields

| Field | Required | Type | Description |
|-------|----------|------|-------------|
| `url` | yes | string | Source/reference URL for the test suite |
| `enabled` | yes | bool | Whether this suite runs |
| `stream` | yes | bool | Test streaming API calls (vs non-streaming) |
| `count` | yes | int | Repetitions per eval (any failure = overall fail) |
| `skip_reasoning` | no | bool\|null | `null` (or omit) = auto-detect from model capabilities; `true` = always skip reasoning evals; `false` = always run reasoning evals |
| `reasoning_effort` | no | string\|null | `null` (or omit) = don't send; `"low"`, `"medium"`, `"high"` |
| `only` | no | string\|null | `null` (or omit) = run all evals; or a specific eval path (e.g. `"evals/reasoning"`) |

Audit test timeout uses `testing.timeout` from `app.yaml` (no per-audit timeout here). Suite version is auto-detected at runtime from the installed npm package.

**Requirement**: the SynBad CLI (`@syntheticlab/synbad` npm package) must be installed - it is included in the Docker image and installed by `npm install` for bare-metal setups. Without it, audits are silently skipped and a warning is logged once per hour.

The runner passes the provider key to the SynBad child process as `MW_AUDIT_API_KEY`. That variable is an internal child-process contract, not an application setting; do not put it in `.env` or `models.yaml`.

```yaml
audit:
  enabled: true
  interval: 21600

  suites:
    synbad:
      url: "https://github.com/synthetic-lab/synbad"
      enabled: true
      stream: true
      count: 1
      # skip_reasoning: false
      # reasoning_effort: null
      # only: null
```

---

## Environment variables

### Provider API keys

API keys are referenced by `config/models.yaml` via `${VAR_NAME}` syntax. Set them in your shell environment, process manager, or container env. Unresolved vars stay as literal `${...}` strings (providers with unresolved keys fail their first test with an auth error); each unresolved variable is also logged once per field as a warning that names the variable and field, never the value.

```bash
# .env - add one per provider in config/models.yaml
DS_API_KEY=
LILAC_API_KEY=
NANOGPT_API_KEY=
NW_API_KEY=
OLLAMA_API_KEY=
WAFER_API_KEY=
ZAI_API_KEY=
HYPER_API_KEY=
```

Names must match the `${VAR_NAME}` references in your `models.yaml`. These are examples - rename to match your config.

### Config file path overrides

| Variable | Description |
|----------|-------------|
| `MW_MODELS_YAML` | Override models config file path |
| `MW_APP_YAML` | Override app config file path |
| `MW_AUDITS_YAML` | Override audits config file path |
| `MW_DATA_DIR` | Redirect all mutable state (SQLite database, VAPID keys, cached favicons). Relative paths resolve against the project root. Default: `data/`. |
| `MW_DB_NAME` | Override SQLite database filename (default: `metrics.db`) |
| `MW_BUILT_CSS_PATH` | Override built CSS path (default: `/opt/frontend/tailwind.min.css`) |

### Server bind

| Variable | Default | Description |
|----------|---------|-------------|
| `HOST` | `0.0.0.0` | Bind host |
| `PORT` | `8080` | Bind port |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted proxy IPs for `X-Forwarded-*` headers |

### Diagnostics

| Variable | Description |
|----------|-------------|
| `MW_DISABLE_TESTS` | Set to skip scheduler, model_info, favicons, config_watcher, and BroadcastBatcher tasks (for running diagnostics without triggering tests) |
| `SYNBAD_BIN` | Path to the SynBad CLI used by audit tests. Defaults to `node_modules/.bin/synbad` (or `/opt/node_modules/.bin/synbad` in the Docker image). |

| Variable | Description |
|----------|-------------|
| `TZ` | Timezone (default: `UTC`). `tzdata` is installed in the Docker image; `state.py` calls `time.tzset()` at import. |

---

## Cross-file relationships

- **Scores weights must sum to 1.0** - Each `scores.<type>.weights` object is a weighted average; `consistency.weights` and `speed.weights` must each sum to 1.0 (tolerance 1e-9), and reliability `availability_weight + quality_weight` must sum to 1.0 with each in `[0, 1]`. Load fails with the exact `scores.<section>...` path when a sum is wrong.
- **Tier indices reference `color_thresholds.tiers`** - `notifications.degraded_tps_tier` and `degraded_ttft_tier` are 0-indexed positions in the `color_thresholds.tiers` list (with the shipped five: 0=Excellent through 4=Critical).
- **Metric thresholds reference `color_thresholds.tiers`** - Each `color_thresholds.<metric>.thresholds` list has exactly one entry per configured tier; config validation rejects a mismatch.
- **`models.yaml` API keys reference env vars** - The `${VAR_NAME}` syntax in `api_key` fields is resolved from the process environment at load time; an unresolved variable is kept literal and logged once per field with the variable name and field path, never the value.
- **`audits.yaml` suite `skip_reasoning` auto-detects from `model_info_cache`** - The `thinking` field (populated by probes and model metadata fetch) determines whether reasoning evals run.
- **`testing.timeout` is shared** - Used by benchmark, health, audit, and probe tests. Audit tests have no per-audit timeout field.
- **`testing.max_event_bytes` bounds one SSE event, not the request** - The cap applies to a complete event or the incomplete tail being assembled. A normal long stream of smaller events passes unchanged; one event above the cap fails the request as a provider protocol error ("Malformed response").
- **`metrics.uptime_window` and `recent_history`** - `uptime_window` (seconds) is the rolling window for uptime percentage. `recent_history` (duration) is the in-memory history cap, dynamically sized to cover both test intervals with a 1.2x buffer.
- **`stalls.visible_threshold_ms` feeds `c.stall_visible_ms`** - Used in `compute_stream_metrics()` for ITL classification, jitter-adjusted at runtime.
- **`time_ranges` is a list (not a mapping)** - Unlike other config sections which are mappings, `time_ranges` is a non-empty list of `{key, label}` objects, optionally carrying one `default_*` flag each; each of the four flags must be set by exactly one entry. At most one entry may use the open-ended `max` key (with `seconds: null`), which is optional.
- **`reset_epoch` is stripped in-place** - When `reset_epoch: true` is set in the loaded `models.yaml` (`MW_MODELS_YAML` when set, otherwise `config/models.yaml`), `config.py` rewrites that same file to remove the line after processing. This requires write access to it (the `:rw` volume mount in the compose file).
- **Environment variables are resolved at config load time** - `${VAR_NAME}` references in `models.yaml` are replaced with `os.environ.get(VAR_NAME)` when the config is loaded. If a variable is not set, the literal `${...}` string is kept (the provider will fail with an auth error). Changing env vars requires recreating the Docker container; changing config YAMLs hot-reloads.
