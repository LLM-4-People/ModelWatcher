# Configuration reference

ModelWatcher is configured via three YAML files in `config/`. The YAML files are the **sole source of truth** - the codebase has no hardcoded defaults. `reload_config()` validates every document before mutating runtime state. Validation is strict at every level: a document root that is not a mapping is rejected with `root must be a mapping` (`ValueError`) — `false`, `0`, `[]`, and `""` are non-mapping roots, not empty documents; only an empty file (or an explicit `audit: null` in `audits.yaml`) means "not configured" — unknown keys are rejected with their full path, and cross-field invariants cover benchmark-stagger capacity, score-weight keys and sums, time-range durations, unique range keys/labels, their single default owners, the `app.log_level` vocabulary, `app.static_url_prefix` mount grammar, the shared absolute-URL grammar (`app.site_url`, webhook, provider, and model endpoint URLs), the `hf_id` shape, lone-surrogate rejection in every document string, the tier colour allowlist and monotonic thresholds, and the webhook `filters` keys / `events` names and booleans. In `models.yaml`, `archived`, `auto_archive`, and `reset_epoch` must be true or false (a real YAML boolean) — a quoted `"false"` is rejected rather than truthy-coerced. An unresolved `${VAR}` reference stays literal and is logged once per field (a field that must be an absolute URL is then rejected by validation, while an `api_key` stays literal and fails its first test with an auth error). If a required value is missing or invalid at startup, the app fails fast with a clear error; on hot reload the last valid config stays live and the watcher keeps watching.

Example files are provided: `config/app.yaml.example`, `config/models.yaml.example`, `config/audits.yaml.example`. Copy them (dropping the `.example` suffix) and edit.

The validator checks the eleven `app.yaml` sections in a fixed order: `app`, `testing`, `metrics`, `stalls`, `auto_archive`, `server`, `websocket`, `notifications`, `color_thresholds`, `scores`, and `time_ranges` last (it is a list, not a mapping). The first error in that order is the one reported, so a bad document always produces the same message.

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
  - [request_options](#request_options) - Control request parameters; token_param/stream_options/logprobs are OpenAI-compatible only, max_tokens applies to both formats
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
| `name` | string | (required) | Display name - used in HTML title, manifest, footer, push notification titles. One printable line: no tab, newline, control, format, or line-separator characters (they would forge a log line or split a title). |
| `description` | string | (required) | Short description - used in meta tags, manifest, og:description. Same one-line rule as `name`. |
| `debug` | bool | (required) | Enable uvicorn `--reload` (hot-reload backend on file change). Only used when running locally without Docker. The published Docker image does not use `--reload`. |
| `static_url_prefix` | string | (required) | URL prefix for frontend assets (e.g. `/frontend`). The accepted shape is exactly one mount path: a single leading `/`, one or more path segments drawn from `[A-Za-z0-9._~-]` separated by single `/` characters, no trailing slash, no `//`, no `.`/`..` segment, no `?`/`#`/`%`, no whitespace or control characters, and not a reserved top-level path (`/api`, `/ws`, `/livez`, `/health`, `/sw.js`). Starlette *accepts* `//frontend` or `/frontend?x=1` at mount time, so the app would boot and every dashboard asset would 404; `config_validation.validate_static_url_prefix()` rejects those documents before any mutation. Startup-only: asset routes and the static mount are registered at import time, so a reload that changes this value keeps the startup prefix (the in-memory document is rewritten to it) and logs a restart-required warning. |
| `log_level` | string | (required) | Logging verbosity: `"debug"`, `"info"`, `"warning"`, `"error"` (case-insensitive; normalized to lowercase). Controls both backend Python logs and browser console output. |
| `site_url` | string | (required) | Public URL of the dashboard - used in CSP `base-uri`, webhook payloads, WS allowed origins. Must be an absolute `http`/`https` URL with a host that passes the shared URL grammar: no credentials, query, fragment, whitespace/control characters, or trailing slash. The CSP builder emits only its origin (`scheme://host[:port]`), never the raw value, so a path is allowed but a directive cannot ride along. |
| `vapid_email` | string | (required) | VAPID subject claim for web push. The value must be exactly a `mailto:` mailbox (one `@`, non-empty local part, and a `localhost` or dotted domain) or a bare `https://` origin (`localhost` or a dotted host, with no port, path, query, fragment, userinfo, or address literal). This is `py_vapid`'s signing grammar: a bare email, `https://host/path`, or a `mailto:` misspelling used to load cleanly and then make every push send fail with one warning per notification. |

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
| `max_connections` | int | (required) | Max concurrent **HTTP** connections (excess returns 503). Safety net - nginx is the primary limiter. Connected WebSockets are a separate population with their own two caps: `websocket.max_connections` bounds the global socket count and `websocket.max_connections_per_ip` bounds one client source (an IPv4 address or an IPv6 /64), counted independently by `WSManager.connect()`. |
| `http_connect_timeout` | number | (required) | HTTP connect timeout in seconds for outbound API requests to providers. The same value is the budget for every provider-metadata fetch as a whole - every redirect hop and the capped body read (model listing, per-model detail, Ollama `/api/show`, HuggingFace) - through `_metadata_timeout()`, not a per-socket-read timeout; there is no separate metadata timeout. |
| `http_pool_max` | int | (required) | Max connections in the httpx connection pool. |

### `testing` - test scheduling and execution

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_retries` | int | (required) | Retries on test failure (benchmark/health only). HTTP 4xx and a deterministic protocol/decode/byte-budget breach are never retried; transient transport failures and degraded output are. |
| `initial_delay` | number | (required) | Seconds to wait before first test run. |
| `retry_delay` | number | (required) | Seconds between retry attempts. |
| `stream_activity_timeout` | number | (required) | Seconds before declaring a stream stalled. |
| `timeout` | number | (required) | Request timeout in seconds (shared by benchmark, health, audit, and probe tests). |
| `max_event_bytes` | int | (required) | Cap in bytes for one SSE event, including the incomplete tail while a chunk is being assembled. A provider event larger than this is a deterministic protocol failure (`ProviderProtocolError`, stored as "Malformed response", not retried) instead of an unbounded buffer. Owned by this section, mapped to `c.max_event_bytes`, and read only by `streaming.aiter_sse_events()`. Must be an integer >= 1024; the example uses `1048576` (1 MiB). It bounds one event; the total decoded stream is bounded separately by `max_stream_bytes`, so any number of smaller events may flow through one request. CR, LF, and CRLF all terminate an SSE line. |
| `max_stream_bytes` | int | (required) | Cap in bytes for one decoded SSE stream, counted on every decoded piece before parsing (so comment/whitespace floods and compressed expansion are bounded too). Decoding is incremental (`state.iter_decoded_pieces()`): the wire bytes are inflated with stdlib `zlib` in bounded pieces and each piece is charged before the next is allocated, so peak memory follows this budget rather than the compression ratio. The cap counts the two-byte `\n\n` event terminator, so it must be an integer >= 1024 and `>= max_event_bytes + 2`; the example uses `8388608` (8 MiB). A breach raises `ProviderProtocolError` and is stored as "Malformed response", not retried: before the first token it is a failure, mid-stream it keeps the partial result as `success: true`, `degraded: true`, `degraded_reason: "stream_error"`. Mapped to `c.max_stream_bytes`. |
| `max_concurrent_tests` | int | (required) | Max models tested concurrently (global limit). Must be an integer >= 1. |

#### `testing.benchmark` - full streaming benchmarks

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `interval` | int | (required) | Run benchmarks every N seconds. When `testing.benchmark.stagger` is true, must be >= 150 s × the number of configured models, archived models included; a shorter interval is rejected at load with the computed minimum. Set `stagger: false` to lift the floor. |
| `stagger` | bool | (required) | Run only one provider's benchmarks at a time - providers cycle in sorted order. `false` runs all providers concurrently (up to `max_concurrent_tests`) and lifts the `interval` floor. With `stagger: true`, `interval` must be >= 150 s × the configured model count, archived models included. |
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
| `retry_backoff` | int | (required) | Seconds after a **failed** probe before it is retried. A returned failure (the probe ran and parsed no response) is scheduled one backoff later; a crash that produces no result leaves the schedule untouched. The example uses 900. |
| `max_tokens` | int | (required) | Token budget for each probe request (reasoning models need more). |

Probes detect: vision, tools, structured output, cache support, and thinking/reasoning capability. Probe timeout uses `testing.timeout`.

### `metrics` - data retention and aggregation

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `retention_days` | int\|null | (required) | Days of live-model test results to retain in SQLite (older deleted by `cleanup_interval`). `null` is the sole "keep every raw row forever" opt-out: the live time-based purge is skipped entirely, so storage grows without a time bound and the operator owns that tradeoff. Archived models are exempt from this window; `archived_retention_days` is their bound. See [Eligible ranges](#eligible-ranges). |
| `archived_retention_days` | int\|float\|null | (required) | Days of **archived**-model history to retain. Archived models are exempt from `retention_days` (archiving preserves history), so this is the only time bound on their test rows - and, while `retention_days` is numeric, on their audit and probe rows too. `null` (the only opt-out) keeps every archived row forever; a positive number prunes rows older than that many days during `cleanup_interval`. With `retention_days: null` the audit/probe purges are skipped with the live purge, so archived audit/probe rows are kept regardless of this key while archived test rows still follow it. Zero, negative, and non-finite values are rejected at load (a zero-day bound would delete the row the archive just preserved). Hot-reloadable. |
| `purge_removed_models` | bool | (required) | What a registry omission means. The shipped `false` treats a model absent from `models.yaml` (a typo, a temporarily commented entry) as configuration drift, not a retention decision: `delete_removed_entries()` keeps every per-model row (`test_results`, `cold_chunks`, `audit_results`, `probe_results`, `model_info`, `model_state`) and prunes only the `providers` metadata cache, which is TTL cache rather than a measurement, so re-adding the model restores its history through the startup loaders. `true` restores the pre-round-12 hard delete of every unregistered model's rows, which runs on every config load and every `cleanup_interval`. Rejected unless it is a real YAML boolean (a quoted `"false"` is not `false`). Hot-reloadable. |
| `raw_detail_window_seconds` | int\|null | (required) | Keep `test_results` rows raw for this many seconds; each complete period older than the window is folded into one compressed, verified chunk per `(model_key, test_type, period)` and the raw rows are deleted in the same transaction. `null` is the sole "cold storage disabled" opt-out: every row stays raw and no chunk is written. A number must be >= 3600, >= `metrics.uptime_window`, >= `metrics.recent_history`, and a whole multiple of `metrics.cold_chunk_period_seconds`. The configured window is a **fold frontier, not a reader guarantee**: periods due at selection are folded, raising `recent_history`/`uptime_window` later does not unfold them, and the window-aware readers (recent history, the SQL uptime aggregate, charts, history) union `cold_chunks` through the bridge, so a window raised above the frontier still sees chunk-only rows. The lower bounds remain load-time validation and fast-path bounds, not a description of what a reader can see. When `retention_days` is numeric the cold window must also be <= that window, so the live purge can never delete a row the fold never encoded. Folding is lossless and idempotent: every stored column, row id, `timestamp`, and retry row round-trips. Every history and aggregate reader, and every chart's primary series, unions raw and cold rows; the one exception is a RAM-covered chart's cross-type overlay (`db.raw_read`), which stays raw-only under the one-pass/memory contract (see ARCHITECTURE.md's documented residual). Hot-reloadable; lowering the value folds the newly eligible periods on the next pass. |
| `cold_chunk_period_seconds` | int | (required) | Chunk period in seconds (>= 3600). One chunk exists per `(model_key, test_type, period)`, so a period's benchmark rows and health rows live in **separate** chunks: at the shipped 86400 s period, a 7200 s benchmark interval is 12 benchmark rows and a 300 s health interval is 288 health rows, so the bound must admit the **larger** of the two contributions (`max(12, 288) = 288`), never their sum. A year at a daily period is up to ~730 chunks (one per period and active test type). Must be <= `raw_detail_window_seconds` and divide it exactly (a partial trailing period could never complete, so that slice of raw rows would never fold); the row check is skipped when folding is disabled (`raw_detail_window_seconds: null`, so no chunk can be produced) and, when `testing.health_check.enabled` is false, only the benchmark contribution is checked and named. **The period is fixed for the process lifetime:** a chunk's identity is `(kind, model_key, test_type, period_start)` and does not include `period_seconds`, so a changed period can make a new sub-period share an old chunk's start; a merge would write rows outside that chunk's period, delete the raw rows in the same transaction, and leave a chunk every decode refuses. `db.init()` refuses a boot whose configured period differs from any stored `cold_chunks.period_seconds` (RuntimeError naming the configured period, the stored period(s), the chunk count, and the remedy; a mixed store names the rebuild/restore path instead of an impossible single period), and a hot reload refuses any change to the running period before mutation (restart required), so a fold already in flight can never commit an old-period chunk after an empty-store snapshot. Both boot checks run immediately after `SCHEMA_SQL` and before `run_migrations()`, so a config typo cannot advance the schema ledger and then refuse. Stored timestamp bounds (`min_ts`/`max_ts`/`max_success_ts`) are advisory: a value the chunk's own period cannot prove is UNKNOWN, boot never refuses on it, and readers decode the payload when a stored bound is advisory. A boot audit reports the suspicious metadata and decodes at most eight chunks to distinguish an advisory bound from a readable payload whose rows really lie outside its period; an undecodable payload stays on the tolerant quarantine path. The destructive archive prune decodes a chunk before deciding when any timestamp extent is not KNOWN, and an undecodable suspicious chunk still defers that model's prune instead of being destroyed; period, row-count, and id geometry mismatches remain strict. The remedy for a stored mismatch is to restore the previous period; changing it requires an empty or rebuilt cold tier and a restart. |
| `cold_fold_max_rows` | int | (required) | Nominal row ceiling for one chunk (>= 100). Mirrored to `c.cold_fold_max_rows`; `coldstore.decoded_limits()` derives the retry-inclusive live row cap `cold_fold_max_rows * (1 + testing.max_retries)` (retry attempts are stored rows too, and a failed health check on an outage path contributes one row per attempt), clamped to `state.MAX_DECODE_ROWS` (64,000), and a nominal byte allowance `cold_fold_max_rows * 8 KiB` (the schema's bounded worst-case row width), clamped to `state.MAX_DECODE_BYTES` (40,960,000); the nominal byte allowance is not the enforced read bound. Reads enforce `coldstore.chunk_limits(meta)`: `min(max(live row cap, stored decode_row_cap), 64,000)` rows and `min(effective_rows * 8 KiB, state.MAX_DECODE_BYTES)` decoded bytes. A payload that declares or decodes past the enforced row, byte, or string bound is refused at one of two boundaries: the bounded inflater never materialises more than `cap + 1` bytes (`_decompress`), and the structural pre-scan refuses an oversized node graph before `orjson.loads`, so a 156 KB compressed bomb cannot grow into the container. The decoder also enforces `state.MAX_DECODE_STRINGS` (1,500,000 stored string values): the pre-scan is one streaming linear pass over the JSON string spans (a find-based skipper, so no regex backtracking state and no per-match join list), with the structural braces/commas in each gap counted by ranged `bytes.count` calls. It accumulates the gaps in a `stripped` bytearray so the separator budget is checked before each append; the copy is separator-bounded for separator-dense gaps, while a single gap or the tail can approach the 40,960,000-byte document cap, and it is freed before the parse. An over-budget shape is refused before the parse. `encode_rows()` applies the same row, byte, and string budgets, so the fold cannot store a chunk every later read refuses: an over-budget period raises `ColdEncodingError`, its rows stay raw, and `cold_db.cold_fold_refusals()` records the refusal (`cold_db.assert_group_fits` is the same admission rule the `--dry-run` preflight uses). The validator rejects a nominal period whose **larger** per-type row contribution (`max(ceil(period / benchmark.interval), ceil(period / health_check.interval))`, health omitted when disabled) exceeds this value, naming that contribution's count, interval, and setting, so a mis-sized period is rejected at load; the check is skipped when folding is disabled (`raw_detail_window_seconds: null`, because no chunk is produced). **Hot-reload guard:** the watcher takes `db.cold_cap_lock` and holds it across reading `db.max_cold_chunk_row_count()` **and** applying the candidate, and the fold takes the same lock before its writer lock for each group, so no chunk can commit between the read and the apply. A candidate whose live cap (`cold_fold_max_rows * (1 + testing.max_retries)`) is below the largest stored chunk's `row_count` is rejected before any mutation, naming both settings, the candidate cap, and the stored count (raise the cap or keep the current value). A failed count read, or a fold that holds the lock past `state.COLD_CAP_LOCK_TIMEOUT_SECONDS` (60 s), logs one bounded warning and skips the guard for that save (that one reload is unguarded; the next save re-runs it). Startup passes no stored count — the database is not open at module import or at lifespan step 2 — so the operator's chosen cap is accepted; reads stay exact because each chunk carries its own stored `decode_row_cap`, and a cap below the stored rows surfaces as fold refusals (`cold_db.cold_fold_refusals()`) until it is raised. **Absolute ceilings:** when folding is enabled, the live cap `cold_fold_max_rows * (1 + max(0, testing.max_retries))` must not exceed `state.MAX_DECODE_ROWS` (64,000); a larger value cannot be decoded within the container memory budget, so the validator rejects it at load. Reads also clamp: `coldstore.chunk_limits(meta)` uses `min(max(live cap, stored decode_row_cap), 64,000)` rows and an effective byte ceiling of `min(effective_rows * 8 KiB, state.MAX_DECODE_BYTES)` (40,960,000), so a document that skips the validator while folding is disabled cannot raise a stored chunk's decode cost above those ceilings, and a stored `decode_row_cap` above 64,000 is clamped (not corruption). **Legacy chunks:** migration v42 refuses to backfill a chunk whose actual `row_count` is above 64,000, with a RuntimeError naming the row count, the ceiling, and the export/rebuild or pre-upgrade-restore remedy (the version row stays uncommitted). An already-migrated store whose actual chunk exceeds 64,000 rows, or whose stored string count exceeds `state.MAX_DECODE_STRINGS`, is undecodable: tolerant readers quarantine it and boot still starts, so export/rebuild the cold tier or remove that chunk. Lowering `cold_fold_max_rows` does not un-read intact chunks: each carries its own stored `decode_row_cap`. |
| `cold_fold_batch_chunks` | int | (required) | Periods folded per pass (>= 1). Each period is folded in its own writer transaction on its own SAVEPOINT, so one unencodable period is refused (and backed off) without rolling back the periods already committed, and an event-loop caller waiting on the write lock is released between periods. The background loop immediately starts another pass while a batch comes back full. |
| `cold_codec` | string | (required) | `zlib` or `lzma`. The codec and level are stored in every chunk header, so changing either is safe: existing chunks keep decoding with their own codec. `zlib` level 9 is the shipped choice (~50 B/row measured on the live dataset, ~4x faster to fold than `lzma`, which saves a further ~15% of payload bytes). |
| `cold_codec_level` | int | (required) | Compression level 0–9 for the selected codec. |
| `cold_cache_mb` | int | (required) | Decoded-chunk cache budget in MB (>= 0; `0` disables the cache). Charts, history pages, and state replay decode the chunks a range touches; the cache keeps recent decodes for repeat views. The charge for one cached chunk is `rows x (2048 B + 28 B x width) + 49 B x strings + string bytes + 2 x payload_len` bytes: `rows` is the decoded row count, `width` is the widest decoded row's column count, `strings` is the total number of decoded string values in the chunk, and `payload_len` is the compressed payload, charged twice. It is a retained-memory estimate, not an RSS cap. A narrow row is about 2 KiB; a 20,000-row x 53-column full-field entry charges about 81 MiB, so the default 64 MB evicts it instead of retaining it. |
| `uptime_window` | number | (required) | Uptime calculation window in seconds. The window is a fold frontier, not a raw-row guarantee: the in-memory fast path reads `recent_history`, and the SQL fallback (startup/reconcile) unions `cold_chunks` through the bridge under a bounded row budget, so a period folded under a smaller historical window is still counted after this window is raised. A refused budget logs one ERROR and answers from raw rows rather than aborting the boot. A hot raise refills the in-memory window through the startup loader after the reload's batcher flush (the loader is tolerant to a corrupt chunk), so the fast path and the card default (the refilled window's oldest record) follow the new window and stay RAM reads. The cold window must still cover this as a load-time validation bound. |
| `recent_history` | duration | (required) | Duration of recent history kept in memory (e.g. `2d`, `2h`, `1w`). The record cap is computed by `state.history_cap()` (both test intervals plus a 1.2x buffer) and must fit `recent_history_max_records`, the process-wide `recent_history_memory_budget_mb`, and the container bound derived from the process's real cgroup memory limit. The startup loader and the durable-adoption path read through the cold bridge, so a period folded under a smaller historical window is still included after this window is raised. A hot raise likewise refills the live list from that loader after the reload's batcher flush (tolerant to a corrupt chunk), and the card default follows the refilled list's oldest record, so it stays a RAM read; `raw_detail_window_seconds` remains the load-time validation bound, not a reader guarantee. |
| `recent_history_max_records` | int | (required) | Hard ceiling on the computed `recent_history` cap per model. Must be an integer >= 1; the example uses `2500`. A document whose computed cap (from `recent_history`, `testing.health_check.interval`, `testing.benchmark.interval`, and `health_check.enabled`) needs more is **rejected at load** with the computed record count and the per-model cost (1,536 B measured RSS per record; `2500` is ~3.66 MB/model), never silently clamped: a shortened list would make uptime and range eligibility describe a different window. The same check also requires the ceiling to admit the `metrics.uptime_window` record count when `recent_history` covers that window. |
| `recent_history_memory_budget_mb` | int | (required) | Process-wide budget in MB (1024 x 1024 bytes) for every model's `recent_history` list. Must be an integer >= 16; the example uses `128`. The cross-document validator multiplies the registry's model count by the computed per-model cap and the measured **1,536 bytes/record** of process RSS (the old 383 B traced-heap figure undercounted the default mix by 1.65x), and separately applies a **512 MiB container bound** at **2,928 bytes/record** for the worst legal shape (all-benchmark metrics plus the bounded 512-byte error and 256-byte request_id text), reserving a 176 MiB baseline allowance (measured 151-162 MiB, rounded up), one 89 MiB chart, the measured 71 MiB hot-add adoption transient, and `metrics.cold_cache_mb`. That container bound is the process's **real cgroup memory limit**, not a code constant: the shipped compose `deploy.resources.limits.memory` is `512M` and is only the fallback when no finite cgroup limit is visible, so raising the compose limit raises the admitted model count. It also assumes SQLite's page cache is file-backed: the writer path reads back `PRAGMA mmap_size` and refuses to start when mmap is unavailable (read-only and reduced connections warn), rather than charging the 128 MiB cache as anonymous memory outside the bound. The lower bound wins; if either is exceeded the document is **rejected at load**, naming the model count, cap, per-record constant, and estimated MB. It is never a runtime clamp (the per-model cap formula is unchanged). **The two bounds have different remedies.** The budget bound moves with this key, `recent_history`, the intervals, and the model count. The container bound does not move with this key: shorten `metrics.recent_history`, lengthen the test intervals, lower `cold_cache_mb`, remove models, or raise the container's memory limit (a 1024 MiB limit raises the 720-record-cap container bound to 310 models, where the shipped 128 MB budget then binds at 121). At the shipped 2-day window (720-record cap, 64 MB cache) and the 512 MiB compose limit the history bound is **55 models** (budget 121, container 55), but the full shipped document admits **48 models**: `testing.benchmark.stagger: true` gives each model 150 s, so 49 models already need 7,350 s. `testing.benchmark.stagger: false` makes the 55/56 history boundary the effective limit; with stagger enabled, 56 requires `testing.benchmark.interval >= 8400` (the cap then falls to 715, the stagger floor), 57 requires `>= 16200` (cap 703), and 58 requires `>= 259200` (cap 691, the health-only floor); 59 is impossible at 512 MiB. A 486-model registry is rejected, and the `2500` record ceiling costs ~3.66 MB/model. |
| `min_data_points_score` | int | (required) | Minimum data points needed to compute composite scores. |
| `min_data_points_trend` | int | (required) | Minimum data points per half for trend computation. |
| `history_query_limit` | int | (required) | Maximum rows returned by history queries (modal charts, history tables). |
| `provider_fetch_ttl` | number | (required) | How often (seconds) to re-fetch provider page titles/logos. |
| `cleanup_interval` | int | (required) | How often (seconds) to run DB cleanup: delete old results (unless `retention_days: null`), purge stale push subscriptions and orphaned rows, refresh planner statistics after a large purge, and reclaim free pages per `vacuum_freelist_pct`. |
| `vacuum_freelist_pct` | int | (required) | Freelist trigger for storage reclamation, as a percentage of the database file. Owned by this section and mapped to `c.vacuum_freelist_pct`; `db.maintain_storage()` is the sole consumer. `0` disables reclamation. Otherwise cleanup runs one bounded `PRAGMA incremental_vacuum` pass when the freelist reaches this percentage of `page_count` (`100` means reclaim whenever any page is free), reclaiming at most the same percentage per pass. Must be an integer 0–100. The database runs `auto_vacuum=INCREMENTAL` (new files from creation; an existing file is converted by `storage.converge_layout()` with a single `VACUUM` when either layout value differs). `0` disables reclamation only, not the periodic WAL checkpoint: the PASSIVE checkpoint and the bounded `wal_checkpoint(TRUNCATE)` settle run on **every** maintenance pass, so a WAL grown by a bulk import or a long reader is still truncated with reclamation disabled. |
| `write_batch_interval` | float | (required) | How often (seconds) to flush buffered SQLite writes and WS broadcasts. Applied live on reload: both the write batcher and the broadcast batcher take the new interval for their next sleep. |
| `write_batch_max_buffer` | int | (required) | Maximum buffered results before triggering an immediate flush. Applied live on reload. |
| `write_batch_max_pending` | int | (required) | Hard capacity for buffered plus in-flight writes; must be `>= write_batch_max_buffer`. At the cap a new row is written synchronously instead of buffered, and the scheduler stops dispatching while `is_saturated()` holds. Applied live on reload: a lowered cap refuses new rows until a flush drains below it and never revokes a buffered or in-flight slot. |

Duration strings: `s` (seconds), `m` (minutes), `h` (hours), `d` (days), `w` (weeks), `mo` (30-day months). Bare integers are treated as seconds.

**The chart/history window ceiling is a code constant, not a key.** A single-model chart, or a history read outside the timeline order, whose window would aggregate more than `state.MAX_WINDOW_ROWS` records (250,000) is refused with `400 Time range too large (limit 250,000 rows); choose a narrower time range`. The limit is the number of records one window may aggregate: it is checked on the RAM-covered chart path after `recent_history` is collected and before any bucketing, and on the cold path before any stored chunk is decoded. The value is deliberately **not** an `app.yaml` field: a third mandatory key would repeat the v1.2.x rollback hazard (the new image refuses to start on a document the previous image was serving), and the ceiling is a safety and latency bound rather than an operator calibration - at the measured aggregation slopes 250,000 rows is roughly 7 s warm and 12 s cold, and it already covers more than two years of 5-minute health checks for one model. Narrow the chart range, or page a timeline-sorted history: a timeline page keeps its direction-aware page budget, while a chart's wide range or a non-timeline history sort is refused by this limit.

**Lossless cold storage.** With `raw_detail_window_seconds` set, the application starts a background fold loop at startup (`main._startup` → `db.cold_fold_loop()`); each pass moves the next rotating window of complete periods into `cold_chunks`, one compressed row per `(model_key, test_type, period_start)`, and deletes the raw rows in the same transaction. Before anything is deleted, the encoded payload is decoded and compared field-by-field with the raw rows (`coldstore.encode_verified`, including the served `_row_to_dict` shape); a mismatch, a digest failure, or a write error rolls that group back and leaves its rows raw. Each period is isolated on its own SAVEPOINT, so one unencodable period stays raw and is retried with exponential backoff instead of holding back the rest; `cold_db.cold_fold_refusals()` lists those groups with their attempts, next retry, and cause, and the list is per process (a restart or `db.init`/`db.close` clears it). The due-group scan rotates: each pass resumes after the last group of the previous window over `(period_start, model_key, test_type)` and wraps when a window is short, and the window covers `cold_fold_batch_chunks` plus the whole capped refusal registry, so a refused prefix longer than that registry does not stall the periods behind it; the cursor is process-local and `db.init`/`db.close` clears it with the refusals. The chunk is lossless: `id` (the history cursor and replay watermark), `timestamp` and `provider` stored literally (encoding version 2; version-1 chunks stored the timestamp as a microsecond delta and derived the provider, and still decode), `critical_metrics` JSON, and retry rows all round-trip. A merge or a retention trim decodes by the chunk's stored version and rewrites it as v2. Every history, bucket, reliability, replay, pruning, and retention reader, and every chart's primary series, unions `test_results` with the decoded chunks through one bridge (`cold_db._cold_rows()`), so a fully folded model still reports its status, `first_ts_epoch`, ranges, and history. This union is what makes the raw window a fold frontier rather than a reader guarantee: the startup recent-history loaders and the SQL uptime aggregate join it, so a window raised after a fold still reads the folded periods. The one raw-only reader is a RAM-served chart's cross-type overlay (`db.raw_read`): it never decodes chunks by the one-pass/memory contract, so after `recent_history` is raised above the frontier that overlay can be short while the chart's primary series, markers, scores, and counts come from the RAM snapshot. Decoding is itself a trust boundary: the payload length and sha256 must match the stored bytes, the document is structurally pre-scanned (one outer `{v, cols, rows}` object, a separator budget derived from the row cap and column width, and at most `state.MAX_DECODE_STRINGS` stored strings) before `orjson` builds its node graph, the decoded document must be an object with known non-duplicate columns and scalar row values, its `model_key`/`test_type` must agree with the chunk row, and every advertised `row_count`/`min_ts`/`max_ts`/`min_id`/`max_id`/`max_success_ts` is recomputed from the decoded rows and refused on disagreement, except a timestamp bound the chunk period cannot prove (UNKNOWN), which is advisory and not compared; a forged or unusable bound therefore cannot drive a chart range or the archive prune, and `row_count`/`min_id`/`max_id` plus a KNOWN or ABSENT timestamp bound must still match the decoded rows. The decode budget is clamped: `chunk_limits()` reads `min(max(live cap, stored decode_row_cap), state.MAX_DECODE_ROWS)` rows and an effective byte ceiling of `min(effective_rows * 8 KiB, state.MAX_DECODE_BYTES)`, and `encode_rows()` applies the same row/byte/string predicates the reader will apply, so the fold never stores a payload its own reader refuses. A legacy chunk whose actual `row_count` exceeds 64,000 cannot be decoded: migration v42 refuses it before recording the version. A chunk whose stored string count exceeds 1,500,000 is refused at decode rather than by migration: v42 records its row promise, then an already-migrated store quarantines it on every tolerant read (boot still starts) until the operator exports/rebuilds the cold tier or removes it. A `decode_row_cap` stored above the absolute ceiling is clamped, not treated as corruption, so an intact chunk written under a since-lowered config remains readable through its own promise; lowering `cold_fold_max_rows` therefore never un-reads intact data. `scripts/util/verify_cold_store.py --dry-run` proves the periods due for folding encode losslessly without writing anything (a group over the live row cap is a recorded FAIL, never `verified=ok`), and `--audit` decodes and verifies every stored chunk's digest, shape, metadata, and bounds (both open the database read-only; a pre-v40 database with no cold tier exits **3**, distinct from a damaged chunk's exit 1). A chunk whose payload cannot be decoded on a tolerant path (startup reconciliation, the start derivation, the newest-row projection, retention) is quarantined instead: `cold_db._quarantine_chunk()` records one entry per period, logs one ERROR per chunk per database generation, and the pass completes while that chunk's rows stay as stored. `cold_db.cold_corrupt_chunks()` is the operator view of those periods; a history page, a chart range, or a window edge still raises rather than serve partial rows, and aggregates undercount by that chunk's rows until an operator repairs or removes it (`--audit` names it, exit 1). The quarantine registry is per process and `cold_db.reset_generation()` clears it with the fold refusals. The fold stops when `raw_detail_window_seconds` is `null`; existing chunks stay readable and are still pruned by the retention bounds below. A hot reload that lowers the live fold cap below the largest stored chunk's `row_count` is refused before it is applied (see `cold_fold_max_rows` above), so a config edit cannot create a permanent fold backlog: reads keep working because each chunk stores its own decode ceiling, and the next save either raises the cap or keeps the current value.

### `auto_archive` - automatic archiving of offline models

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `enabled` | bool | (required) | Stops **new** auto-archiving. The toggle itself does not unarchive previously archived models; they keep their configured rechecks (set `recheck_interval: null` to stop those too). |
| `offline_duration` | duration | (required) | Auto-archive after this much continuous offline (error status). Uses duration strings (e.g. `1d`, `2d`, `1w`). |
| `recheck_interval` | duration\|null | (required) | Cadence of the low-frequency health recheck for auto-archived models (`6h`, `1d`, ...). A successful recheck restores the model automatically. `null` is the explicit "never recheck" opt-out: no recheck is dispatched and archived models contribute no wait. |
| `prune_failures` | bool | (required) | Whether archiving deletes the model's trailing failures. The shipped `false` persists the archived flag and keeps every row (raw and cold), because the run of failures after the last success is the record of why the model went offline; `true` restores the pre-round-12 prune, deleting every row after the last success in the same transaction as the flag (a failed prune leaves the model unarchived, never archived-but-unpruned). Rejected unless it is a real YAML boolean. Hot-reloadable. |

Archived models stop benchmarks, probes, and audits but remain visible in the UI. Auto-archived models are recorded with `archived_by: auto` in the DB (manual YAML archives use `manual`) so the two sources can be tracked separately. Archiving always preserves history: with `prune_failures: false` (the shipped default) the archived flag is written and no row is deleted, so the trailing failures stay available as the record of why the model went offline; `true` opts into the historical prune. An auto-archived model is **dormant, not terminal**: it still gets a health recheck at `recheck_interval`, and a reachable, successful answer clears the archive (durably first) so normal monitoring resumes. Rechecks are archive maintenance rather than health monitoring, so they run even when `testing.health_check.enabled` is false. Manual archives and every explicit `models.yaml` intent (`archived: true`, `archived: false`, or `auto_archive: false`) are never probed. Per-model or per-provider opt-out: set `auto_archive: false` in `models.yaml` (an explicit `archived: false` also keeps a model exempt from auto-archiving until the directive is removed).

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
| `allowed_origins` | list[string] | (required) | Empty list = all origins allowed (not recommended for production). Protocol-level transport bounds are not configured here: they are owned by the Dockerfile `ENV` block (`UVICORN_WS_PING_INTERVAL` / `UVICORN_WS_PING_TIMEOUT` / `UVICORN_WS_MAX_SIZE`), which uvicorn and the `__main__` runner read. |
| `max_connections` | int | (required) | Connected-WebSocket cap. A separate population from `server.max_connections` (in-flight HTTP requests): one idle WS connection measured **~31 KB of RSS** across the ASGI/uvicorn/websockets objects, so 2,000 sockets cost roughly 62 MB and this count is the process-memory lever. Must be an integer >= 1; the example uses `2000`. `WSManager.connect()` enforces it, charging registered sockets, server-closed sockets still owned by the transport drain (`_closing`), and handshakes in flight. Size it as `max_connections x 31 KB` plus the history budget, response caches, and concurrent stream state against the container limit; a 10,000 cap alone extrapolates to ~312 MB. |
| `max_connections_per_ip` | int | (required) | Per-client-source connected-WebSocket cap, so one peer cannot take the whole WS population. The source is `ipbucket.ip_bucket()`: an IPv4 address, an IPv6 /64, the shared `raw:` bucket for an absent or empty address, or its own `raw:<text>` bucket for each unparseable spelling; the raw address is kept only for the log word. Counts the same three sets as the global cap (registered, `_closing`, handshaking); a server-closed socket stays in `_closing` until its normal 10 s transport drain (measured from when the close frame is queued) releases it, or to `WS_STALLED_CLOSE_TIMEOUT` (180 s) while the close is still pending. Must be an integer >= 1 and `<= websocket.max_connections`; the example uses `32`. |
| `send_timeout_seconds` | number | (required) | Per-send deadline for one WebSocket frame. Every `send_text` in `WSManager.broadcast()` is wrapped in `asyncio.wait_for(..., c.ws_send_timeout)`; a peer that cannot accept a frame within this many seconds is closed with **1013** without being awaited, while healthy clients still receive the message. A dropped-but-open socket stays charged to both WS caps through the timer-owned transport drain, so it cannot admit a replacement while its buffer is resident. `close_all()` also uses this value as the **one aggregate deadline** for every concurrent close (not one budget per connection), and shutdown stops both batchers before it runs. Must be a number >= 1; the example uses `5`. This bounds a paused client before it can park the `testing` pulse inside `run_test()`'s concurrency gates. |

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

Address-keyed limits count one **client source**: one IPv4 address or one IPv6 /64 (`http_utils.ip_bucket()` collapses IPv6 to its /64, and IPv4-mapped IPv6 to the IPv4 bucket), so rotating the interface identifier inside an allocation cannot recharge a budget.

| Field | Type | Description |
|-------|------|-------------|
| `prefs_per_minute` | int | Max `PUT /api/push/preferences` per minute per client source (one IPv4 address or one IPv6 /64) |
| `push_test_per_minute` | int | Max `POST /api/push/test` per minute (one global bucket, not per client source) |
| `subscribe_per_minute` | int | Max `POST /api/push/subscribe` per minute per client source (one IPv4 address or one IPv6 /64) |
| `validate_per_minute` | int | Max `GET /api/push/validate` per minute per client source (one IPv4 address or one IPv6 /64) |
| `client_error_per_minute` | int | Max `POST /api/client-error` per minute per client source (one IPv4 address or one IPv6 /64) |

#### `notifications.push`

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_per_client` | int | (required) | Max stored subscriptions per `(client_id, auth)` key material. Older rows this key material proves it owns are trimmed on subscribe, in the same transaction; an unauthenticated subscribe cannot trim another subscriber's rows for a guessed `client_id`. |
| `max_per_source` | int | (required) | Max stored subscriptions per client source (an IPv4 address or an IPv6 /64). Must be an integer >= 1; the example uses `3`. A new endpoint from a source already at the cap is refused with `429` before the INSERT; an endpoint that already exists is always updated in place. Attribution is in-process because the table has no source column, so a restart starts the counters from zero; this is a second bound beside the durable `max_total`. |
| `max_total` | int | (required) | Max stored subscriptions across all clients. |
| `retention_days` | int | (required) | Rows with `last_active` older than this are purged by the periodic cleanup and at startup. When the table is full, only rows this stale are evicted to admit a new subscriber; if none are, the subscribe is rejected with 503. |
| `dispatch_concurrency` | int | (required) | Parallel outbound push calls per notification. |
| `dispatch_timeout` | number | (required) | Overall time budget (seconds) for one notification's push fan-out. Unfinished sends are cancelled and a warning logs sent/skipped/failed counts. |

#### `notifications.webhooks`

Each webhook entry:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | no | Webhook label used in log messages (falls back to the URL prefix when omitted) |
| `url` | string | yes | Absolute `http(s)` URL that receives the POST. It must name a real host - a DNS name whose IDN form IDNA-encodes to ASCII labels (1-63 characters each, 253 total, no trailing dot), a dotted IPv4 literal, or a bracketed IPv6 literal - carry no credentials (`user:pass@`), use a port in `1-65535` when one is given (an empty `:` is refused), and contain no whitespace or control characters: a webhook path is a bearer capability, so the validator rejects a document that would only fail later inside httpx (which lost the event behind one warning) and never echoes the value in its message - a failure names the field, the rule, and at most the scheme and host. |
| `secret` | string | no | HMAC-SHA256 signing secret (`X-ModelWatcher-Signature` header) |
| `headers` | object | no | Custom HTTP headers merged into every webhook POST. Same wire rule as provider `headers`: RFC 9110 token names, values of printable ASCII plus an interior HTAB (edge whitespace, CR/LF, NUL/other controls, and non-ASCII are rejected; empty allowed). A non-string value or an unsendable character is rejected at load because httpx would raise before delivery. |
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

The shipped configuration declares five tiers, best to worst (two or more tiers work - `config_validation.MIN_TIER_COUNT` - as long as every metric's threshold list has one entry per tier):

| Index | Label | Color class |
|-------|-------|-------------|
| 0 | Excellent | `accent-400` |
| 1 | Good | `success-400` |
| 2 | OK | `warn-400` |
| 3 | Bad | `danger-400` |
| 4 | Critical | `danger-700` |

`color` must be one of the six keys in the shared server-side allowlist `config_validation.TIER_COLORS` (`accent-400`, `success-400`, `warn-400`, `danger-400`, `danger-700`, `teal-400`). Each one is a complete class-name key in `frontend/js/format.js` `TIER_KEYS`; a contract test fails if the two sets drift, and an unknown colour is a load error instead of an unstyled tier. `teal-400` is accepted for an operator-defined extra tier; the shipped palette does not use it.

Score ranges follow the tier count. Composite scores are 0–100, so the frontend's filter chips project the configured tier list evenly onto that scale: with N tiers the bands start at `100 - 100/N`, then `100 - 200/N`, and so on down to `<100/N`. Each chip is half-open `[min, max)` and carries its tier's colour. The shipped five tiers therefore read `≥80 pts`, `60–<80 pts`, `40–<60 pts`, `20–<40 pts`, `<20 pts`; a four-tier schema reads `≥75 pts`, `50–<75 pts`, `25–<50 pts`, `<25 pts`. Boundaries print at the same one-decimal precision as score badges.

#### `color_thresholds.<metric>`

Each metric entry:

| Field | Type | Description |
|-------|------|-------------|
| `higher_is_better` | bool | **Required.** `true` = higher is better (e.g. TPS); `false` = lower is better (e.g. TTFT). Config validation rejects a missing or non-boolean value. |
| `thresholds` | list[N] | One threshold per configured tier. For `higher_is_better: true`, `>=` each threshold. For `false`, `<` each threshold. Every value except the final catch-all sentinel must be strictly monotonic in the metric's severity direction: strictly decreasing for `higher_is_better: true`, strictly increasing otherwise. A duplicate or reversed pair is a load error naming the offending index and direction, because it makes two tiers collapse and the printed boundary disagree with the tier a value lands in. |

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

Editing `color_thresholds` or any `scores.*` value is a hot-reload, not a restart: `reload_config()` snapshots the old values, and when they changed it refreshes every cached model's derived analysis (scores, card/range memos, R, and the trend map through `stats.refresh_entry_analysis()`) in memory and invalidates `/api/metrics` once. The refreshed maps are persisted by the async post-apply path (`apply_db_changes`), which first flushes the write batcher so no pre-reload snapshot can overwrite the new analysis, then writes through the db-owned executor; a locked or failed store is one contained warning, not a watcher crash. The badge, chart line, and persisted state therefore describe the new config immediately rather than waiting for the next test result.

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

Every `key` and every `label` must also be **unique across the list**. The document is used verbatim, so the comparison is case-sensitive and does not trim: two entries sharing a key make the frontend mark both pills active for one selected range (and leave a saved range ambiguous), while two sharing a label render two indistinguishable pills. `config_validation._validate_time_range_uniqueness()` rejects either shape at load, naming the later entry's path, the earlier one, and the duplicated value; the one-`max` rule keeps its own message and stays first, so an existing first error does not move.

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

Eligibility is evaluated per model, so different models can show different pills. With the example `testing.benchmark.interval: 7200` (2 h), the minimum eligible range is `8h`; a `4h` entry could never activate. Keep every configured range within `metrics.retention_days`, since older data is purged and the span test will fail — with `retention_days: 90`, a `90d` range can never be fully spanned for a live model. With `retention_days: null` no raw row is ever purged for a live model, so retention places no bound on a range: the 4× interval floor and the data-span test are the only limits, and the terminal `max` range still reaches every retained row.

The server appends the semantic key `"max"` to the end of both lists whenever the model has data (and, for charts, a benchmark), even when this configuration does not name a `max` entry. That is what keeps an old or archived model's All-time view reachable.

**History tables use a different rule.** The chart floor exists because a plot needs several points; a history table needs only a window that contains records. The server therefore ships a second list (`history_ranges`) where a range is eligible when the model has data and its latest activity (benchmark **or** health check) falls inside the window — no 4× interval floor, no data-span test, and one row is enough. This is what lets `default_history_mobile: 4h` take effect even when `testing.benchmark.interval` is 4 h or longer, and what makes a saved or default range resolvable for a model that has only one recent check. The modal renders its history preset row from `history_ranges` (every eligible window plus All), while the chart's pills and default come from `available_ranges`; a saved or default history window is resolved against the former, never the chart list.

**Retention exempts archived models, up to their own bound.** `metrics.retention_days` purges only live models' rows; archived models keep their test, audit, and probe history (see `auto_archive`). Archived **test** rows are pruned only by `metrics.archived_retention_days` when that is configured (with `null` they are kept forever), even while live retention is unlimited. Archived **audit/probe** rows follow the same key only on a cycle that runs the audit/probe purges: those purges share this cycle's live cutoff, so with `retention_days: null` they are skipped and archived audit/probe rows are kept regardless of `archived_retention_days`. A live or archived model whose last row is purged loses its `first_ts_epoch` rather than advertising ranges for data that no longer exists, and the served `available_ranges`/`history_ranges` follow the purge immediately. A hot-added model adopted with no `model_state` row is included in that same repair, including an adoption that completes while the cleanup's write is still queued or while its purge transaction is open: the purge derives its post-delete start from the same retained rows, filters its `recent_history` by the cutoff the DELETEs used, and the first durable write carries the retained start. A model with an existing `model_state` row but an absent or empty cache entry when the purge was queued is repaired from the same post-commit observation, while a queue-time start the scheduler did observe stays the owner so a write staged after it is not overwritten. The purge creates no state row and never recomputes the lifetime counters. With `retention_days: null` the live time-based purge does not run at all: every raw row is kept and storage grows without a time bound, while orphan cleanup (`delete_removed_entries`, gated by `metrics.purge_removed_models`), stale push-subscription retention, and storage maintenance still run every `cleanup_interval`.

---

## models.yaml

Defines LLM providers and their models. API keys reference environment variables via `${VAR_NAME}` syntax, resolved at load time.

### Provider fields

| Field | Required | Type | Description |
|-------|----------|------|-------------|
| `name` | yes | string | Provider display name (used in model keys: `"ProviderName::model_id"`, must be unique). May contain spaces, dots, accents and CJK. A comma is rejected (it is the wire separator of `?providers=A,B`); `::` is rejected because it is the model-key separator (`A` + model `B::m` and `A::B` + model `m` would both compose `A::B::m`, collapsing two registry entries into one id); leading or trailing whitespace is rejected because `?providers=` trims tokens and could never select the padded name. Control characters, path separators, `..`, and glob metacharacters (`*?[]`) are rejected too — the name is also the cached-favicon filename stem. Model ids themselves may contain `::`; with no `::` in any provider name, splitting a key at its first separator recovers the provider and the complete id. |
| `api_url` | yes | string | Base API URL. Must be an absolute `http`/`https` URL with a valid host and no credentials, fragment, or whitespace/control characters; a query string is allowed and preserved (Azure-style `?api-version=...`). Every consumer joins through `state.join_endpoint()`, which appends `/chat/completions`, `/messages`, `/models`, or a model detail path to the base **path** before the query, never by string concatenation: streaming, every probe kind, and the model-info listing/detailed/detail/fallback paths all preserve a query such as `?api-version=...`. The SynBad audit CLI cannot carry a base query, so a query-bearing provider is skipped with one provider-named warning rather than audited against a malformed URL. `"anthropic"` in the URL triggers the Anthropic streaming path. Bare hostnames are not inferred here (`ensure_scheme` remains only as runtime defense-in-depth). |
| `api_key` | no | string | API key via `${VAR_NAME}` env var (unresolved vars stay as literal `${...}` strings). Optional, but providers that require authentication fail without it. |
| `models` | yes | list | Non-empty list of model objects |
| `concurrent_models` | no | int | Models tested concurrently within this provider. Must be an integer >= 1 (default: 1 = sequential). `0`/negative values are rejected at config load: the provider would be permanently due and permanently undispatchable, and a negative value reaches the concurrency gate as a raw error. |
| `provider_url` | no | string | Override provider homepage URL for favicon/title fetching and frontend link. Auto-derived from `api_url` when omitted. Must be an absolute `http`/`https` URL with a valid host and no credentials, query, fragment, or whitespace/control characters. |
| `models_url` | no | string | Override the auto-detected `/models` endpoint for listing available models. Must be an absolute `http`/`https` URL with a valid host and no credentials, fragment, or whitespace/control characters; a query string is allowed. |
| `model_info_url` | no | string | Per-model detail endpoint; `{model_id}` is replaced with the model ID. Same URL rules as `models_url`: absolute `http`/`https`, valid host, no credentials/fragment, query allowed. |
| `headers` | no | dict | Custom HTTP headers merged into all API requests to this provider. Names must be RFC 9110 HTTP tokens (ASCII letters, digits, and the standard token punctuation); values are printable ASCII plus an interior HTAB, with no CR/LF, NUL/other controls, non-ASCII, or leading/trailing whitespace (empty allowed). Anything httpx cannot send is rejected at load instead of failing the provider test. |
| `request_options` | no | object | Control which request parameters are sent (see below) |
| `archived` | no | bool | `true` = archive all models (manual); `false` = explicitly unarchive (any source) and stay exempt from auto-archive; omit = clear a manual archive (auto-archive state is preserved) |
| `auto_archive` | no | bool | `false` = exempt this provider from auto-archiving |
| `reset_epoch` | no | bool | `true` = force immediate retest of all models after config reload (rewritten to `false` in YAML after processing) |

### Model fields

| Field | Required | Type | Description |
|-------|----------|------|-------------|
| `id` | yes | string | API model identifier sent to the provider (e.g. `"gpt-4o"`). Control, format, and line-separator characters are rejected: the id is one half of every model key, so `"m\nFORGED"` would forge log lines in every sink that names the key. The error names the field path, never the value. |
| `name` | no | string | Display name (defaults to `id`) |
| `hf_id` | no | string | Override HuggingFace model ID for metadata enrichment. Must be exactly `namespace/repo` (e.g. `"org/Model-Name"`): two non-empty segments, no extra `/`, no `.`/`..` segment, no backslash, and no whitespace/control characters. |
| `api_url` | no | string | Per-model API URL override. Must be an absolute `http`/`https` URL with a valid host and no credentials, fragment, or whitespace/control characters; a query string is allowed. (Unlike the provider-level `api_url`, no scheme is inferred here.) |
| `request_options` | no | object | Per-model overrides merged on top of provider-level `request_options` |
| `archived` | no | bool | Same semantics as provider-level `archived` |
| `auto_archive` | no | bool | `false` = exempt this model from auto-archiving |
| `reset_epoch` | no | bool | `true` = force immediate retest after config reload |
| `context_window` | no | int\|null | Input context window in tokens. A positive integer or `null` (unknown). The declared value is applied at the published projection (`/api/model-info` summary and detail) and is never written into the metadata observation store, so it outranks every provider-API, HuggingFace, and capability-probe observation without being overwritten by one. Removing it reveals the stored observation. |
| `output_context` | no | int\|null | Maximum output tokens. A positive integer or `null` (unknown). Same projection rule as `context_window`. |
| `supports_cache` | no | bool\|null | Prompt-caching capability. Only a real YAML boolean is accepted (`"false"` is rejected, not coerced). `true` records supported, `false` records known-unsupported; the declared value is the sole authority at the published projection, so a later provider, HuggingFace, or positive/negative probe observation cannot republish the opposite value while it is present. Omit (or `null`) to publish fetched metadata. |
| `supports_vision` | no | bool\|null | Image-input capability. Same contract as `supports_cache`. |
| `supports_tools` | no | bool\|null | Function/tool-calling capability. Same contract as `supports_cache`. |
| `supports_structured_output` | no | bool\|null | JSON/structured-output capability. Same contract as `supports_cache`. |
| `input_price` | no | number\|null | Input price in USD per 1M tokens, or `null`. A `models.yaml` override must be a finite number with `0 <= price <= 10,000`: negative, non-finite, and above-ceiling values abort the config load (`config_validation` reads the consumer's own `model_info._CANONICAL_NUMERIC_BOUNDS`, so the document and the ingestion path cannot disagree). Same projection rule as the capability overrides. All three price fields are USD per million tokens: the provider spellings `pricing.input`/`output`/`cached_input` are already per million (only `pricing.prompt`/`completion`/`input_cache_read` are per token), as are the unit-bearing `*_per_m`/`*_per_million_tokens_usd` spellings, RunInfra's `cached_input_price[_usd_per_mtok]`, and Wafer's cents/microcents cache prices; a provider-observed per-million price above the same 10,000 ceiling is not a real LLM price and is dropped at ingestion, not treated as a load error. A stored out-of-bound price (a row written before the rule existed, or by a writer bug) is dropped when `model_info` is loaded, with one warning naming the row, and again at the `/api/model-info` detail projection (once per model and field, so an already-warm cache cannot publish it after a hot code deploy); migration v41 nulls it in the row. |
| `output_price` | no | number\|null | Output price in USD per 1M tokens, or `null`. Same config-load bound as `input_price` (finite, `0 <= price <= 10,000`; an out-of-bound override is a load error), same projection rule, and the same rule for a provider-observed value: an out-of-bound price is dropped at ingestion, not rejected as a document error. |
| `cache_price` | no | number\|null | Cached-input price in USD per 1M tokens, or `null`. Same config-load bound as `input_price` (finite, `0 <= price <= 10,000`; an out-of-bound override is a load error), same projection rule, and the same rule for a provider-observed value: an out-of-bound price is dropped at ingestion, not rejected as a document error. |

**Metadata ownership.** The `model_info` rows and the in-memory cache hold *observations* (provider API, HuggingFace, capability probe). A metadata value declared here is configuration: the server applies it at one effective-metadata projection (`/api/model-info` summary and detail) after the probe merge, and never persists it into the store. Adding a value is therefore live on the next request without waiting for a metadata fetch, removing it immediately reveals the recorded observation, and no probe or provider refresh can republish the opposite value while the declaration is present. A value copied into the store by a release older than this rule is replaced the next time a successful provider or HuggingFace fetch reports that field.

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

Defines automated compliance test suites that run against monitored LLM endpoints. The only registered suite runner is [SynBad](https://github.com/synthetic-lab/synbad). Suite names are free-form and the schema below is suite-agnostic, but a name must match a runner in `backend/audit.py` (`_SUITE_RUNNERS`) and a readiness check (`_SUITE_CHECKS`): an enabled suite with no registered runner is accepted by validation and then never runs - `audit_available()` finds no ready suite (and warns about the missing SynBad binary), and `run_audit_test()` returns no result. Adding a suite means adding those two entries, not only a YAML block.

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
| `skip_reasoning` | no | bool\|null | `null` (or omit) = auto-detect from model capabilities (`state.normalize_thinking()`: `enabled`, `effort`, and `budget:N` all count as reasoning); `true` = always skip reasoning evals; `false` = always run reasoning evals |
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

**Database boot failures are classified.** `db.init()` raises `storage.database_boot_error()`'s message before serving: a locked/in-use database asks you to stop the other process, an I/O error names the mount and disk, a read-only database names the mount/filesystem permissions, and `SQLITE_FULL`/`SQLITE_NOMEM` reports resource exhaustion - "the disk or process memory is exhausted, so this is not a damaged database ... The file was not changed" - with no restore/remove advice. Only a malformed/not-a-database image gets the restore-or-remove text (see [DEPLOYMENT.md](DEPLOYMENT.md#database-backups-and-the-live-file)).

### Server bind

| Variable | Default | Description |
|----------|---------|-------------|
| `HOST` | `0.0.0.0` (container) / `127.0.0.1` (bare metal) | Bind host. The image CMD passes `${HOST:-0.0.0.0}`; the bare-metal runner treats an empty or whitespace-only value as its loopback default and never forwards an empty bind host. |
| `PORT` | `8080` | Bind port. The image CMD passes `${PORT:-8080}`; the bare-metal runner treats an absent value as 8080 and requires any present value to be an ASCII decimal port in `1..65535`. Empty/whitespace and `0` are refused with a named error, so a bad value never becomes an ephemeral bind. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted proxy IPs for `X-Forwarded-*` headers |

### Diagnostics

| Variable | Description |
|----------|-------------|
| `MW_DISABLE_TESTS` | Set to skip the scheduler, BroadcastBatcher, config_watcher, favicons, model_info, and cold fold tasks (for running diagnostics without triggering tests). With tests disabled, cold storage does not advance. |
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
- **`audits.yaml` suite `skip_reasoning` auto-detects from `model_info_cache`** - The `thinking` field (populated by probes and model metadata fetch) decides whether reasoning evals run, through the same `state.normalize_thinking()` owner that persists and renders it. A rich value such as `effort` or `budget:N` is therefore reasoning too: a second word list used to read those as "no reasoning" and silently ran the audit with `--skip-reasoning`.
- **`testing.timeout` is shared** - Used by benchmark, health, audit, and probe tests. Audit tests have no per-audit timeout field.
- **`testing.max_event_bytes` and `testing.max_stream_bytes` are a pair** - `max_event_bytes` caps one complete event or the incomplete tail being assembled, while `max_stream_bytes` caps the whole decoded stream on every decoded piece (incrementally inflated, so a compressed read cannot allocate past the cap). The stream cap also counts the two-byte `\n\n` terminator, so it must be at least `max_event_bytes + 2`; at parity the event cap would be unreachable. A normal long stream of smaller events passes both; one event above the event cap, or a stream above the byte cap, fails as a provider protocol error ("Malformed response", never retried) - before the first token as a failure, mid-stream as a degraded `stream_error` with the partial result kept.
- **`metrics.uptime_window` and `recent_history`** - `uptime_window` (seconds) is the rolling window for uptime percentage. `recent_history` (duration) is the in-memory history cap, dynamically sized to cover both test intervals with a 1.2x buffer by `state.history_cap()`. The computed cap must fit `recent_history_max_records` (and the ceiling must also admit the uptime window's count), and the registry must satisfy both the `model_count x cap x 1,536 B` budget (measured RSS per retained record) and a 512 MiB container bound at `2,928 B/record` for the worst legal shape (176 MiB baseline + one 89 MiB chart + `cold_cache_mb`), whichever is lower; a document that needs more is rejected at load rather than clamped, so uptime and range eligibility always describe the configured window. A duration or interval above 100 years is rejected before it reaches that arithmetic.
- **`metrics.raw_detail_window_seconds` must cover the window-aware readers' validation bounds and stay inside live retention** - uptime and the in-memory `recent_history` list are window-aware: the startup loaders and the SQL uptime aggregate union `cold_chunks` through the bridge, so a period folded under a smaller historical window is still read after either window is raised. The configured bounds remain load-time validation and fast-path bounds: the cold window must be at least `uptime_window` and `recent_history`, and when `retention_days` is numeric at most that window, so the live purge cannot delete a row the fold never encoded. `cold_chunk_period_seconds` must be at most the cold window, must divide it exactly, and its **larger** per-type row contribution (`max(ceil(period / benchmark.interval), ceil(period / health_check.interval))` when health is enabled, benchmark alone when it is not) must not exceed `cold_fold_max_rows`; the row check is skipped when folding is disabled, because no chunk is produced. The configured period is durable identity: it is fixed for the process lifetime, so `db.init()` refuses a boot whose period differs from any stored chunk and a hot reload refuses any change to the running period (restart required), and the merge writer refuses to mix two periods in one chunk. **When folding is enabled**, the live fold cap `cold_fold_max_rows * (1 + max_retries)` must not exceed `state.MAX_DECODE_ROWS` (64,000) and is rejected at load, because a chunk that large cannot be decoded within the container memory budget; with `raw_detail_window_seconds: null` the check is skipped because no chunk is produced, while readers still clamp a stored chunk's decode (`min(max(live cap, stored decode_row_cap), 64,000)` rows, `min(effective_rows * 8 KiB, state.MAX_DECODE_BYTES)` bytes), a stored `decode_row_cap` above the ceiling is clamped rather than corrupt, and migration v42 still refuses to backfill a legacy chunk whose actual `row_count` is above 64,000. A legacy chunk over that row ceiling - or over `state.MAX_DECODE_STRINGS` - is undecodable after migration and needs an export/rebuild or removal; lowering the cap keeps intact chunks readable through their stored `decode_row_cap`. Each of the other violations is rejected at load or boot with the offending values named. Both deletion gates (`metrics.purge_removed_models`, `auto_archive.prune_failures`) must be real YAML booleans, so a quoted `"false"` cannot opt into deleting history.
- **`stalls.visible_threshold_ms` feeds `c.stall_visible_ms`** - Used in `compute_stream_metrics()` for ITL classification, jitter-adjusted at runtime.
- **`time_ranges` is a list (not a mapping)** - Unlike other config sections which are mappings, `time_ranges` is a non-empty list of `{key, label}` objects, optionally carrying one `default_*` flag each; each of the four flags must be set by exactly one entry, and every `key`/`label` must be unique. At most one entry may use the open-ended `max` key (with `seconds: null`), which is optional.
- **`reset_epoch` is flipped in-place** - When `reset_epoch` is set to any YAML spelling of true (`true`, `True`, `TRUE`, `yes`, `on`, the explicit boolean tag `!!bool true` or a tagged quoted `!!bool "true"`, a plain value written on the following line, a tag or anchor ending the key line with the scalar on the following line, and a strip-chomped tagged block scalar such as `!!bool >-` with `true` beneath it; an optional trailing comment is allowed) in the loaded `models.yaml` (`MW_MODELS_YAML` when set, otherwise `config/models.yaml`), `config.py` rewrites that same file to `false` after processing; a false spelling is left alone. The key may use any spelling PyYAML resolves to the same mapping key (`reset_epoch`, `reset_epoch :`, `"reset_epoch":`, `'reset_epoch':`), so the value is flipped however the key was written; a key that merely shares the prefix (`x_reset_epoch`, `reset_epoch_extra`) and a commented `# reset_epoch: true` are untouched. Only the boolean scalar is replaced, never the line: a sequence-entry mapping (`- reset_epoch: true`), a sole-key anchored mapping consumed by a merge key (`<<: &d`), an anchor on the value (`&flag true`), a flow mapping (`- {reset_epoch: true}`), a value on the next line, and an alias reference (`reset_epoch: *flag`, flipped on its own line so the shared anchor is untouched) all keep their structure and parse on the next reload. When the directive's value owns an anchor that another key aliases (`reset_epoch: &flag true, archived: *flag`), the sibling reference is inlined with `true` so flipping the shared node cannot change the sibling's value. The rewrite is node-marked: only a scalar PyYAML reports as the value of a true `reset_epoch` key is touched, so a line inside an untagged literal (`|`) or folded (`>`) block scalar, or inside a multi-line quoted scalar, is data - a model name that contains `reset_epoch: true` survives - and nothing else is rewritten. This requires write access to the file (the `:rw` volume mount in the compose file).
- **Environment variables are resolved at config load time** - `${VAR_NAME}` references in `models.yaml` are replaced with `os.environ.get(VAR_NAME)` when the config is loaded. If a variable is not set, the literal `${...}` string is kept (the provider will fail with an auth error). Changing env vars requires recreating the Docker container; changing config YAMLs hot-reloads.
