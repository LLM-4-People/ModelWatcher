# Architecture

ModelWatcher is a real-time LLM API monitoring dashboard. This document covers the system design, data flow, module structure, and key design principles.

## Table of contents

- [High-level architecture](#high-level-architecture) - Three-layer overview
- [The four test types](#the-four-test-types) - Benchmark, health, audit, probe
  - [Scheduling](#scheduling) - Per-model due-checking and dispatch order
- [Streaming test flow](#streaming-test-flow) - Request to metrics pipeline
- [Anthropic vs OpenAI dual streaming paths](#anthropic-vs-openai-dual-streaming-paths) - Detection, endpoints, SSE events
- [Data flow](#data-flow) - Config to WebSocket broadcast
  - [Key data structures](#key-data-structures) - model_registry, model_cache, recent_history, metrics_cache
- [WebSocket message types](#websocket-message-types) - Every server broadcast and its payload
- [Module dependency graph](#module-dependency-graph) - Backend and frontend import structure
  - [Backend](#backend-backend---32-modules) - 32 modules, strictly unidirectional imports
  - [Frontend](#frontend-frontendjs---24-modules) - ES modules, no bundler, no build step
- [Single-source-of-truth principle](#single-source-of-truth-principle) - Config, labels, tiers, error format
- [Error handling - the 3-net model](#error-handling---the-3-net-model)
- [SQLite schema](#sqlite-schema) - 9 tables, WAL mode, connection model
  - [Connection model](#connection-model) - Write lock, read pool, PRAGMAs
  - [Read vs write path](#read-vs-write-path) - Hot path (model_cache) vs cold path (SQLite)
- [Config hot-reload](#config-hot-reload) - watchfiles, in-place mutation, wake event
- [PWA and service worker](#pwa-and-service-worker) - Push-only SW, auto-update, VAPID
- [Deployment and updates](#deployment-and-updates) - Zero-touch host updater, build vs image mode

## High-level architecture

```
┌─────────────────────────────────────────────────────────────┐
│                         Browser                              │
│  Vanilla JS (ES modules) · Chart.js · WebSocket · Web Push   │
└──────────────────────┬──────────────────────────────────────┘
                       │ HTTP / WebSocket
┌──────────────────────▼──────────────────────────────────────┐
│                  FastAPI Backend (uvicorn)                   │
│  ┌────────────┐  ┌──────────┐  ┌───────────┐  ┌───────────┐  │
│  │  Routes    │  │ Scheduler│  │  Config   │  │ WebSocket │  │
│  │ (REST API) │  │  (tests) │  │ (hot-reload)│  │ Manager  │  │
│  └─────┬──────┘  └────┬─────┘  └─────┬─────┘  └─────┬─────┘  │
│        │              │              │              │        │
│  ┌─────▼──────────────▼──────────────▼──────────────▼─────┐  │
│  │                   model_cache (in-memory)             │  │
│  │  status · last_test · recent_history · uptime · scores│  │
│  └─────────────────────────┬─────────────────────────────┘  │
│                            │                                 │
│  ┌─────────────────────────▼─────────────────────────────┐  │
│  │              SQLite (WAL mode) - data/metrics.db       │  │
│  │  test_results · model_state · providers · model_info   │  │
│  │  push_subscriptions · audit_results · probe_results    │  │
│  │  schema_migrations · schema_migration_markers          │  │
│  └───────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────┘
                       │ httpx (HTTP/1.1, fresh TCP+TLS per request)
         ┌─────────────┼─────────────┐
         ▼             ▼             ▼
   LLM Provider A  LLM Provider B  LLM Provider C
```

Three layers:

1. **Backend** - Python 3.13 FastAPI app serving REST API, WebSocket, and static frontend. A scheduler dispatches test tasks that stream from LLM provider APIs, compute metrics, persist to SQLite, and update an in-memory `model_cache`.
2. **Frontend** - Vanilla JS ES modules (no bundler, no build step for JS). Loads Chart.js locally. Connects via WebSocket for live updates; falls back to REST polling when disconnected.
3. **Database** - SQLite with WAL mode. The in-memory `model_cache` is the hot read path for `/api/metrics`; SQLite is the durable store and the source for history queries.

## The four test types

| Type | What it does | When it runs | What it measures |
|------|-------------|--------------|-------------------|
| **Benchmark** | Full streaming test with a long prompt (structured essay, ~8 sections × 350 words) | `testing.benchmark.interval` (example: 14400s / 4h) | TTFT, TPS, TPOT, ITL (raw + effective), stall count, hiccup count, max/median/avg/p99 ITL, tail ratio, batching ratio, burst arrivals, chunk token CV, thinking duration, network RTT |
| **Health check** | Minimal request with a short prompt (e.g. "Respond with OK.") | `testing.health_check.interval` (example: 300s / 5min) | TTFT, reachability (success/failure), network RTT only. All other metrics stripped. |
| **Audit** | Automated compliance test suites (currently [SynBad](https://github.com/synthetic-lab/synbad) only; extensible to other providers in the future) | `audit.interval` (example: 21600s / 6h) | Pass/fail per eval, pass rate, suite results (reasoning, code generation, etc.) |
| **Probe** | Capability detection via lightweight completion requests | `testing.probe.interval` (example: 86400s / 24h) | Vision, tools, structured output, cache support, thinking/reasoning, system fingerprint, served-by |

### Scheduling

The scheduler (`backend/scheduler.py`) uses a **per-model due-checking** model. Each cycle:

1. Build the undispatched model list (not in `running_tests` / `running_health` / `running_audit` / `running_probe`).
2. Dispatch health checks first (finish fast, free provider slots).
3. Dispatch benchmarks.
4. Dispatch probes.
5. Dispatch audits.
6. Compute next-due time as the minimum across all four test types; sleep until then or until the wake event fires.

Dispatchability has one owner, `_test_type_available()` (benchmark always, health/`health_check.enabled`, audit/`audit_available()`, probe/`probe.enabled`). `_due_tests()` returns `[]` and `_next_due_in()` returns `inf` for a test type it rejects, so "due" and "dispatchable" cannot drift apart. The loop always dispatches before it waits, awaits unconditionally, and floors the wait at 0.05 s (`_MIN_LOOP_WAIT`, an implementation floor rather than a config knob), so no due/dispatch disagreement can spin the loop without yielding to the event loop. A wake-driven return also sleeps that floor: `asyncio.wait_for()` returns immediately when `_wake_event` is already set, and every runner's `finally` sets it, so the timeout alone cannot bound that path.

A dispatch that records nothing (internal error, cancellation, refused write) backs off instead of staying due: `_DISPATCH_BACKOFF[(model_key, test_type)]` stores `(next_allowed_monotonic, delay)`, the first no-progress outcome uses `_MIN_LOOP_WAIT`, each further one doubles the delay, and the type's configured interval caps it. Any recorded row or advanced `last_*_epoch` clears the entry. `_due_tests()` skips a backed-off key and `_next_due_in()` reports the remaining delay, so the scheduler neither re-dispatches an instantly-failing type nor reports it as a 0 wait. `scheduler.reset_dispatch_backoff()` is the one owner that clears `_DISPATCH_BACKOFF`: `reload_config()` calls it immediately after `apply_concurrency_limits()` on every applied reload, logs one INFO with the cleared key count when non-empty, and never runs on a rejected reload (validation precedes mutation). The scheduler loop never clears the map. `run_test()` also refuses a key reserved by `db.archive_models()` (`db.is_archiving`), closing the window between the archive barrier flush and its prune; `_is_dispatchable()` already covers scheduler dispatch, and this entry guard covers a direct call.

A model's registry membership is checked again *after* the concurrency gates (`run_test()` re-resolves the provider and abandons the test if the model was removed while queued), so a hot-reload removal cannot resurrect a cache entry or write rows for a model that no longer exists.

Concurrency is controlled at two levels:
- **Global semaphore** (`testing.max_concurrent_tests`, example: 50) - limits total concurrent tests.
- **Per-provider semaphore** (`concurrent_models`, example: 1, must be an integer >= 1) - limits concurrent tests per provider.

Benchmarks can optionally stagger by provider (`testing.benchmark.stagger: true`), cycling providers one at a time in sorted order.

## Streaming test flow

```
run_test(model_key, test_type)
  │
  ├── Set testing flag, broadcast WS "testing"
  ├── Check for interrupted retries (db.get_resume_attempt)
  ├── Select prompt (random_prompt for benchmark, random health prompt for health)
  │
  └── Retry loop (1 + max_retries attempts):
        │
        ├── stream_test(provider, prompt, test_type)     [backend/streaming.py]
        │     ├── Build request (Anthropic /messages vs OpenAI /chat/completions)
        │     ├── httpx stream POST with trace handler (TCP + TLS RTT)
        │     │
        │     └── Iterate SSE events:
        │           ├── parse_anthropic_event()  OR  parse_openai_chunk()
        │           ├── split_thinking() (OpenAI: Qwen think/answer boundary)
        │           ├── Record token timing (first_token_time, per-chunk timestamps)
        │           ├── Collect usage info (completion_tokens, reasoning_tokens)
        │           └── Break on error / stream_end / "done"
        │
        ├── compute_stream_metrics():
        │     ├── TTFT = max(0, raw_ttft - network_rtt)
        │     ├── TPS = token_count / gen_time
        │     ├── ITLs (raw + effective, divided by per-chunk token count)
        │     ├── Stall count (jitter-adjusted threshold)
        │     ├── Hiccup count (adaptive: multiplier × median ITL)
        │     ├── Token validation chain (implausibility check, tiktoken cross-validation)
        │     └── No-answer detection (reasoning-only → success if finish_reason=length/health)
        │
        ├── _mark_insufficient_as_degraded (benchmark: <min_tokens AND <min_chunks)
        ├── strip_health_metrics (health: delete non-_HEALTH_KEEP fields)
        │
        └── db.record_result_async():
              ├── Derive status + degraded_source
              ├── Update model_cache (append to recent_history, set status/epochs)
              ├── SQLite INSERT + upsert model_state + commit
              ├── Invalidate /api/metrics ETag cache
              └── Return (uptime_pct, changed, prev_status, degraded_since)
```

After the retry loop, benchmarks run a **Critical→Degraded check**: if 2+ metrics hit the Critical tier, the result is flagged degraded with `reason="critical_tier"`.

Retry attempts are persisted via `db.record_retry_async()` and broadcast only when the type's `last_*_epoch` advanced. `uptime_pct` is always `None` for retry rows (retries do not count toward uptime), so it cannot serve as the durable-write signal; the epoch advances only inside a committed write and rolls back with the cache. `_retry_reason()` is the one None-safe bounded reason shared by both `_should_retry()` log sites, so a present `error=None` on a clean result cannot turn the retry decision into a `TypeError`.

### Measurement semantics

- `total_latency_ms` is the wall-clock request duration. It is not RTT-adjusted; TTFT is the network-adjusted field.
- The latency ITL statistics (`raw_median_itl_ms`, `raw_avg_itl_ms`, `raw_p99_itl_ms`, `raw_max_itl_ms`, and their effective counterparts) are `null` when no inter-token interval exists (for example a single-token response), rather than `0`. Counts such as `stall_count` remain `0`.
- The burst-artifact floor scales with the observed median ITL (5%, capped at 1 ms and floored at 0.05 ms) instead of a fixed 1 ms, so genuinely fast providers are not classified as 100% burst arrivals.
- `available` is **measured reachability**, not benchmark success: it is set when the response is HTTP 200 and a first token arrived. A reasoning-only 200 can therefore be `available=true` with `success=false`.
- SSE assembly is bounded per event, not per stream: `streaming.aiter_sse_events()` accumulates into a `bytearray`, normalizes CRLF per chunk (a `\r\n` pair split across two `aiter_bytes` chunks is still one newline), and checks `testing.max_event_bytes` (required integer >= 1024, example 1 MiB) against one complete event and against an incomplete tail. Exceeding it raises `ProviderProtocolError`, a provider-failure class that becomes a durable **"Malformed response"**; the error names the limit and carries no provider bytes. Any number of smaller events may flow through one request, and the buffer is compacted once per chunk instead of copied, so total stream size does not drive peak memory.
- Chart buckets follow one policy on every path: the plotted centre is the arithmetic mean of the records in the time cell and the band is the observed min/max (`<field>_band_low` / `<field>_band_high`). A record belongs to a cell by integer cell index (`stats._cell_index` is `floor(q + CELL_SNAP)` with an equivalent nearest-cell fast path, and `db.py` imports that tolerance into its SQL cell expression), never by comparing rounded float starts, so the oldest record cannot fall out of the first bucket at the snap boundary. Cross-type overlays (health TTFT on the speed view, benchmark markers on the health view) are bounded by the newest plotted **cell end** (`stats._overlay_until`, one ulp below `(cell + 1) × width`) and capped by a user `until`, so a check inside the last plotted cell is included. Every bucket publishes its rates at 3 decimals **plus** the exact `failure_count`/`degraded_count` integers (a 3-dp ratio cannot carry a count past ~2000 finals), and `count` always means "records in the plotted series". The scores view plots two populations on one grid: C/S from benchmark records and R from every final check in the cell, with that population published as `check_count`/`check_failure_count`/`check_degraded_count`; `reliability_score` is computed from those exact counts before the rate rounding, so the RAM and SQL paths agree and a response cannot publish two R values for the same cell. Modal buckets carry the same field set on both paths: `tps`, `ttft_ms`, `raw_p99_itl_ms`, `chunk_token_ratio`, `stall_count`, `effective_itl_tail_ratio`, the three scores, `available_rate`, `degraded_rate`, `failure_count`, `degraded_count`, `count`, and `ts` (health buckets carry `ttft_ms` and the same scalars). There is no `band_kind` discriminator and no p10/p90 band.
- In-flight testing state has one owner: `stats._testing_type(entry)` reads the `testing_<type>` flags in the documented precedence (benchmark > health > audit > probe), and both `build_summary_response()` (`testing_type`) and `compute_provider_summaries()` (the `testing` count) consume it. The provider count reads only types the UI can show (benchmark, audit, probe), so a frequent health check never makes the fleet look permanently busy.
- The printed value and the classified value are one fact. `stats.display_value()` mirrors `frontend/js/format.js::displayValue` (half-up like `Math.round`, sub-millisecond ITL/TTFT signal kept, unit-boundary values pinned below: 999.96 prints 999.9), `tier_idx(..., metric=)` classifies that displayed number, and the notification formatters print at the same precision. A notification therefore cannot show an Excellent label above a Good number.
- Reliability has one record scope: every **final check** (benchmark + health, no retry attempts), because a clean health check is a success and a degraded one lowers quality. Availability is scored from the exact `available/total` count and quality from the exact degraded count over the same list; the published cell rate is that same count through `round_bucket_rate()`, so a cell publishes one R. `compute_range_reliability()` scores the list it is given, `range_scores(..., reliability_records=)` and `compute_trends(..., reliability_records=)` require the all-check list, and the per-cell R is built from `_cell_check_counts` (RAM) or `db.query_bucketed_reliability` (SQL), so one response cannot publish two R values for the same records. Consistency and speed stay benchmark-only (`bench_only`). The card window is `recent_history`; the modal scores its selected range, and when the record fetch saturates `metrics.history_query_limit` the response replaces R with `db.query_range_reliability()` exact counts through `_reliability_from_counts()` — exact totals plus the same 75/25 `(ts_epoch, id)` split — so the cap bounds the plotted benchmark series (and C/S), never R's denominator or trend.
- Range eligibility answers two different questions. `available_ranges` (charts) requires a benchmark, applies the recency test to `last_benchmark_epoch`, the ≥4× interval floor, the data span, and two samples inside `recent_history`; `history_ranges` (the table) requires only that data exists and the latest benchmark-or-health activity falls inside the window, so a 4h window with one benchmark is table-eligible and chart-ineligible. Both skip the null-`seconds` entry and append the semantic key `max` when data (and, for charts, a benchmark) exists, so old archived history still offers All time. The modal renders its history preset row from `history_ranges` through the same pill builder the chart uses, so a table-eligible window is selectable even when it is not plottable.
- Trends split history oldest-first (75% baseline, 25% recent) before comparing medians, and are sign-aware: `_TREND_HIB` gives each metric's direction, so a rising TTFT reports a negative change. `stats.entry_trends(entry)` is the single recompute used by the write path (`db.record_result_async`/`record_retry_async`) and `main._persist_startup_analysis()`. `stats.refresh_entry_analysis(entry)` is the one derived-analysis refresh for a config change: it bumps `_scores_version`, clears `_cached_scores`/`_cached_scores_version` and `_card_buckets`/`_card_buckets_version`, recomputes R through `stats.entry_reliability(entry)` (the scalar owner `compute_reliability_score()` also uses), and replaces `trends` only when `entry_trends(entry)` returns a map. `config._refresh_cached_analysis()` snapshots the color thresholds, both score-weight maps, the reliability weights, and `recent_history_seconds`; after mutation it compares them, keeps the retention cap/cutoff trim, calls the stats owner per entry, persists the refreshed R/trends (including a reliability-only map, via `db.persist_trends()`), and invalidates `/api/metrics` once. A failed reload never reaches this helper because validation precedes mutation. The metric windows are benchmark finals and the R halves are `final_checks`, so a restart or reload cannot persist a benchmark-only reliability trend, while `compute_trends(..., reliability_records=...)` remains the lower-level function. The two score trends are signed; `reliability_score` publishes a magnitude after classifying the same signed delta at the published precision. Provider aggregation (`_median_trend`) reports the median of the signed deltas for the signed score trends and the mean magnitude with a majority direction for reliability. The unrounded delta/median is still the input, but model and provider both pass it through `_publish_trend_change()`, which rounds once at the metric's published precision and then classifies that same published value, so the direction and the printed magnitude cannot disagree at that boundary: for the signed score trends, a printed value below the threshold reads `stable`, and a value that rounds onto the threshold reads improving/degrading with a threshold-sized printed change. Provider reliability still keeps its majority vote, so a genuine improving/degrading tie publishes `stable` at the mean distance. `test_round9_measurement.py` sweeps the 4.90–5.10 boundary on a 0.01 grid at both the model and provider levels.
- Every provider-metadata request (model listing, per-model detail, Ollama `/api/show`, HuggingFace) spends `server.http_connect_timeout` as the budget for the whole request - every redirect hop plus the capped body read - through one `_metadata_timeout()` helper and one `asyncio.timeout()` around `_metadata_request()`; there is no separate metadata timeout. HuggingFace enrichment bounds its candidate list and its total per-model budget, and records a per-process negative result for a canonical id that resolved to nothing, so a restart does not re-probe the same unresolved model forever. Expected external failures (connect/read/write/pool timeouts, unreachable or reset hosts, TLS verification, the whole-call budget) are classified once by `_METADATA_TRANSPORT_FAILURES`; `_metadata_request()` logs exactly one WARNING per failed request naming the origin and request kind, with no traceback, and re-raises the original exception so the next candidate/model is tried. Unexpected exceptions keep their ERROR traceback at the call site, and no metadata request is retried. The enrichment pass records failed origins in a task-scoped set so the HuggingFace search fallback is not attempted after its own transport failure.
- A degradation notification's `threshold` field is the boundary that fired (`thresholds[degraded_tier - 1]`), not the next worse boundary.
- Push fan-out is scheduled fire-and-forget on the tracked task set and runs on a dedicated, swappable dispatch pool, so one notification's deliveries neither delay the next result batch nor hold a provider test slot, and never occupy the default executor (shared with database writes and metrics builds).

## Anthropic vs OpenAI dual streaming paths

Detection is based on `"anthropic" in api_url.lower()`.

| Aspect | Anthropic | OpenAI-compatible |
|--------|-----------|-------------------|
| Endpoint | `{api_url}/messages` | `{api_url}/chat/completions` |
| Auth header | `x-api-key: {api_key}` | `Authorization: Bearer {api_key}` |
| Request body | `model`, `max_tokens`, `stream: true`, `messages` | `model`, `messages`, `max_completion_tokens` + `max_tokens`, `stream: true`, `stream_options`, `logprobs` |
| Thinking | `thinking: {type: enabled, budget_tokens: ...}` (if `anthropic_thinking_budget` set) | No thinking-control params sent (reasoning detected via `reasoning_content` / `reasoning` fields) |
| SSE events | `message_start`, `content_block_start/delta/stop`, `message_delta`, `message_stop` | `choices[0].delta` with `content`, `reasoning_content`, `finish_reason` |
| Think/answer boundary | Explicit `content_block_start` type transitions | `split_thinking()` detects 12-newline boundary (`THINK_END`) in a single delta field (Qwen) |
| Usage | `message_delta` usage > `message_start` usage | `chunk.usage` (inline or final) |

## Data flow

```
config/*.yaml
    │
    ▼
reload_config()  ────────────►  model_registry (flat list of {id, provider, model_id, name})
    │
    ▼
scheduler()  dispatches due tests per model per test type
    │
    ├──► stream_test()  ──►  compute_stream_metrics()  ──►  make_result()
    │                                                        │
    ├──► run_probe_test()  ──────────────────────────────────┤
    │                                                        │
    └──► run_audit_test()  ──────────────────────────────────►│
                                                             ▼
                                              db.record_result_async()
                                                    │
                              ┌───────────────────┤
                              ▼                   ▼
                        SQLite (WAL)        model_cache (in-memory)
                              │                   │
                              └─────────┬─────────┘
                                        ▼
                              /api/metrics (ETag cached, rebuilt from model_cache)
                                        │
                                        ▼
                              WebSocket broadcast (result_batch, audit_result, probe_result, notification)
                                        │
                                        ▼
                                   Frontend (live DOM update + chart refresh)
```

### Key data structures

- **`model_registry`** - Flat list of `{id, provider, model_id, name}`, built from `models.yaml` by `build_model_registry()`. Model key format: `ProviderName::model_id`.
- **`model_cache`** - In-memory dict keyed by model key. Single hot-data store for status, testing flags, uptime, `last_test`, `last_success_test`, health data, and `recent_history`. Full history lives in SQLite.
- **`recent_history`** - In-memory list (oldest-first), capped to cover both test intervals with 1.2x buffer. Used for uptime calculation and trends. Contains both benchmark and health records. One `_history_record()` projection owns the cached shape for both the live append path and the startup loader (the same `_RECENT_HISTORY_COLS` key set, null values absent), so a record's shape no longer depends on whether it came from SQLite or a live test; the projected record is roughly 377 B against ~906 B for the full benchmark result (orjson, one complete record).
- **`metrics_cache`** - ETag response cache for `/api/metrics`, an instance of `state.response_cache()`. All three response caches (`metrics_cache`, `providers_cache`, `model_info_response_cache`) come from that one factory and carry the same nine keys (`data`, `etag`, `raw`, `dirty`, `version`, `stripped_etag`, `stripped_raw`, `gzip_raw`, `gzip_stripped`); fields an endpoint does not use stay `None`. `invalidate_cache()` is the single dirty+version invalidator under `state.RESPONSE_CACHE_LOCK`, and the three named invalidators delegate to it. `http_cache.rebuild_metrics_body()` publishes every field of a new generation in one locked update: the stripped body's gzip coding is eager (the default poll serves it), the full body's coding is lazy (built by the first `card_buckets=1` gzip request and cleared on every rebuild), and the dirty flag is derived in the same critical section against the version the build started from. Two generations can therefore never be mixed, and a concurrent invalidation is either observed or re-marks the cache dirty rather than being lost.

### Notification flow

`notify_status_change()` derives the split recoveries (`recovered_offline`/`recovered_degraded`) and applies two disjoint gates: `notifications.metric_cooldown_seconds` only to `degraded_tps`/`recovered_tps`/`degraded_ttft`/`recovered_ttft`, and `notifications.status_cooldown_seconds` only to `_STATUS_CHANGE_EVENTS` (`degraded`, `recovered`, `partially_recovered`, `recovered_offline`, `recovered_degraded`). `offline` bypasses the status gate, and metric events never consume it, so a metric recovery cannot be dropped behind a recent status change.

`push_service.event_toggle()` is the one split→parent rule: `recovered_offline`/`recovered_degraded` inherit `recovered`, and `partially_recovered` inherits `recovered_degraded` then `recovered`; an explicit split key wins. `should_notify()` delegates to it for push, WS, and history, and `notifications._dispatch_webhooks()` uses it for per-webhook toggles. `recovered_tps`/`recovered_ttft` have no parent (explicit key or default `true`).

`db_push.prefs_with_grounding(prefs, created_at)` projects the durable row's `created_at` into `prefs.enabled_at`; every write persists the anchor from the surviving row and every read that has a row applies the same projection, so legacy rows are grounded identically. `get_push_sub_by_client()` selects the newest row (`ORDER BY last_active DESC, rowid DESC`) for prefs/validate, while `get_push_history_created_at()` uses `MIN(created_at)` so a resubscribe cannot hide earlier history.

Push delivery removes a subscription only on HTTP 410/404/403/401; a transport error or timeout is transient and never removes the row (the no-response local key-material validation is the only non-status path).

## WebSocket message types

The server broadcasts the following message types on `/ws` (server → client). `type` is always present. Optional per-model fields are omitted when they do not apply (an archived model carries `archived`/`archived_by` instead of degradation fields), and `record`/`result` follow the same null-stripping as the REST representations.

| Type | When | Payload |
|------|------|---------|
| `testing` | A benchmark starts, and again if it is cancelled without a result | `{type, model, testing: true\|false, test_type}`. Health, audit, and probe testing is not broadcast: the frontend has no pulse or badge for it. |
| `result` | A benchmark or health run completes (final or retry) | `{type, model, record, uptime_pct, test_type, status, scores, trends}` plus `degraded_source` and `degraded_since` for a live model, or `archived`/`archived_by` for an archived one. `record` is the stripped result; retry records carry `retry_attempt`/`retry_total`. `trends` is `stats.ui_trends(...)` — the same three score trends plus `since_ts` that REST ships. |
| `result_batch` | Periodic flush of buffered `result` messages | `{type, results: {model_key: result_message, ...}}`, one latest-state message per model. Delivery is at-least-once; the payload is idempotent. |
| `audit_result` | An audit run completes | `{type, model, result}`. `result` is the stripped audit result **with** `suites` (the in-app list needs them). |
| `probe_result` | A probe run completes | `{type, model, result}`. `result` carries the capability fields (`supports_vision`, `supports_tools`, `supports_structured_output`, `supports_cache`, `thinking`, …) and `response_meta` when present. |
| `archive` | A runtime auto-archive persisted a batch of models | `{type, models: {model_key: "auto"}}`. Manual archives arrive through `config_updated`; a deferred archive announces nothing. |
| `notification` | Model status or performance change | `{type, notification: {id, timestamp, model_key, event_type, message, body, …}}`. `message` is the title (`"Provider - Model - ShortDesc"`), `body` the long description. Degradation events add `current_value`, `prev_value`, `prev_tier`, `threshold`, `degraded_tier`; status events add `prev_status`/`new_status`, `degraded_reason`, `critical_metrics`, `metric_values`, `degraded_since`, or `error`. Filtered per connection by `should_notify()`. |
| `config_updated` | A YAML config file was applied, or its durable registry sync failed | `{type}` for a fully applied reload; `{type, applied: false, error: "database sync failed"}` when the runtime config is live but the SQLite registry sync failed. A document rejected by validation broadcasts nothing. The client re-fetches `/api/config`, `/api/notifications`, and provider metrics for both shapes. |
| `server_shutdown` | The process is shutting down | `{type, reason}`. |

**Current status is one projection for both transports.** `scheduler._broadcast_result()` calls `stats._status_projection()` exactly like the REST builders. A live model ships the cached `status` plus `degraded_source`/`degraded_since`; an archived model ships `status: "unknown"`, `archived: true`, `archived_by` when known, and no degradation fields. A finishing test therefore cannot report `online` over WebSocket while `/api/metrics` reports `unknown`/archived for the same model. The result `record` itself is unchanged historical measurement data.

`status` (a bare `{type, model, status}` message) is not emitted; clients derive status from `result`/`result_batch`.

## Module dependency graph

### Backend (`backend/` - 32 modules)

There are 33 Python files: 32 functional modules plus `__init__.py`.

Strictly unidirectional, no circular imports:

```
state.py ← security.py, prompts.py, websocket.py, metrics.py, middleware.py, stats.py, model_info.py
          ← validation.py, favicons.py, config_validation.py, models.py, db.py, db_push.py, db_probe.py, migrations.py
          ← push_service.py, streaming.py, routes.py, http_cache.py, push_routes.py, notifications.py, audit.py, probe.py
          ← scheduler.py, config.py ← main.py
batch.py (zero backend deps, imported by db.py and scheduler.py)
gate.py (zero backend deps, asyncio only, imported by scheduler.py)
http_utils.py (zero backend deps, imported by the route adapters and middleware)
http_cache.py (transport: serialises the cached metrics representations; imported by routes.py only)
schemas.py (zero backend deps, imported by routes.py, push_routes.py, main.py)
config_validation.py (zero backend imports at load time; `stats` and `state.EVENT_LABELS` lazily, imported by config.py only)
storage.py (imports state.py only; receives db.py's writer connection and lock, so it adds no import edge)
```

- `state.py` is the root - no imports from other backend modules. All domain modules import from here. Key exports: `c` (config namespace), `model_cache`, `model_registry`, `log`, `log_error`, HTTP client, paths, constants.
- `gate.py` owns `ConcurrencyGate`, the counting gate whose limit is mutable in place, so a config reload never replaces the gate a running test holds a permit from.
- `db_push.py` and `db_probe.py` import the shared `_write_conn`/`_write_lock` from `db.py` to persist push subscriptions and audit/probe results.
- `storage.py` owns the database file's physical layout — `converge_layout()` for page size and `auto_vacuum`, the pre-open stale-WAL refusal, actionable open errors, planner-stat refresh, WAL checkpoints, and bounded post-purge reclamation — so `db.py` stays a persistence module. It imports only `state.py`, receives the writer connection and lock as arguments, and never runs on the event loop.
- `push_service.py` owns VAPID state, web-push delivery with its bounded fan-out, dead-subscription removal, startup subscription maintenance, and the subscriber preference filter (`should_notify`). It depends on `state.py`, `db_push.py`, and `validation.py` only; `push_routes.py` is the HTTP adapter over it and imports no delivery state of its own.
- `http_utils.py` is a transport module: it owns the shared route helpers (`orjson_response`, `error_response`, `etag_response`, `etag_matches`, `accepts_gzip`, `check_rate_limit`, `client_ip`, `compute_etag`, `short_hash`, `check_client_id_lookup`), so route adapters import it instead of each other. It also owns `GZIP_COMPRESS_LEVEL`, the one compression level used by both the middleware and the pre-compressed response paths. Domain modules never import it (enforced by `scripts/util/_check_imports.py`); a limit comes from `state.py` and text sanitisation from `security.py`.
- `http_cache.py` is the second transport module: it turns an already-built `/api/metrics` document into the identity bytes, ETag, and gzip codings the HTTP layer serves. One build publishes the full response (`raw`/`etag`) and the stripped projection (`stripped_raw`/`stripped_etag`) plus the eager gzip coding of the stripped body; the full body's coding (`gzip_raw`) is deliberately lazy and cleared on every rebuild, then filled once by the first `card_buckets=1` client that accepts gzip (`ensure_full_gzip`, off the event loop). Every publication is one locked update under `state.RESPONSE_CACHE_LOCK` — the same lock `invalidate_cache()` takes — and the dirty flag is derived inside that section against the version the build started from, so an invalidation cannot be overwritten by a superseded publish and a reader can never pair a body from one build with an ETag or coding from another. A cached full-body coding is reused only while the cache still holds that exact body object (generation identity, not byte equality).
- `config.py` loads and syncs the documents: `reload_config()`, `apply_db_changes()`, `config_watcher()`, `apply_reset_epochs()`, `_load_yaml()`, `_config_path()`, `_resolve_env_vars()`, `_strip_reset_epoch_from_yaml()`. It imports `config_validation.py` at module load and uses lazy imports (inside function bodies) for `db.py`, `scheduler.py`, `stats.py`, `favicons.py`, `model_info.py`, `notifications.py` to avoid circular dependencies. Document validation lives in `config_validation.py`, a pure module with no backend state: `validate_app_config()`, `validate_models_config()`, `validate_audits_config()`, `normalize_audit_suites()`, `parse_duration()`, one small validator per `app.yaml` section, and the time-range constants. It imports `stats` lazily only for the score-weight key check. The call direction is `config → config_validation`, never the reverse.
- Modules that **mutate** shared state use `import backend.state as st` and access via `st.variable` (avoids value-copying from `from ... import` for rebound primitives).

### Frontend (`frontend/js/` - 24 modules)

```
state.js ← utils.js ─── format.js
  │    ╲         │    ╲        │
  │     api.js ──┘     ╲      ├── chart-plugins.js ← format.js, theme.js
  │                    ╲ │    ├── chart-helpers.js ← utils.js, format.js, tooltips.js, theme.js, chart-plugins.js, chart-palette.js
  │                    ╲ │    ├── chart-palette.js ← theme.js, chart-plugins.js
  │                     └─────┤
  │                           ├── chart.js ← chart-plugins.js, chart-helpers.js
  │                           ├── help.js ──────────────────────╲
  └────────────────────────── dom.js ← filter.js       modal-loader.js ← modal.js ← modal-ranges.js, modal-history.js ── notifications.js ←── prefs.js
                              │                    ↑                  │   ╱
                              frame.js ← modal-loader.js, filter.js  ws.js ────┘─╱
                              theme.js                              │          ╱
                              cache.js                            app.js ─────╱
```

- `utils.js` is the true leaf node (zero imports from other modules).
- Named exports only - no default exports.
- Mutable shared state via exported `const` object (`state`); primitives use setter functions (`setChartReady()`).
- `prefs.js` breaks a near-circular dependency between `notifications.js` and `ws.js`.
- `modal-loader.js` is a lazy-loading proxy - imports `modal.js` dynamically on first call.
- `chart-plugins.js` holds custom Chart.js plugins; `chart-helpers.js` holds dataset builders, axis config, and tooltip rendering; `chart-palette.js` owns series palette resolution and the theme repaint (registered with `theme.js`, so no reverse import).
- `modal-ranges.js` owns modal time-range state and shared fetch helpers; `modal-history.js` owns the history table; `datepicker.js` owns the date-range popover.
- `datepicker.js` is the modal's date-range picker: a WAI-ARIA calendar grid with a roving tab stop, month/week navigation (PageUp/PageDown clamp to the target month's last day rather than overflowing), viewport-aware placement that re-lays out across the 640 px breakpoint, and an Escape handler registered in the capture phase because `app.js` registered the document-level Escape first. It imports only `utils.js` and reports the chosen window through callbacks; range state, presets, eligibility, persistence, and fetching stay in `modal-ranges.js`, so the split has no cycle.
- `filter.js` hides and shows cards via CSS so chart instances survive filtering.

Four frontend rules that are contracts rather than details:

- **Chart construction has one "build when ready" owner.** `chart.js::initChart()` queues a request per canvas while the vendored Chart.js bundle is still loading, and the single loader promise replays every queued canvas once `Chart` exists. No caller replays its own bucket list (the old modal branch covered one view and left the other blank on a cold health open), and a load failure is reported through the same placeholder path for every caller.
- **A saved named range is a window, not a frozen timestamp.** `modal-ranges.js::resolveRangeKey()` revalidates a saved key against this model's eligibility and resolves it to the largest eligible range at or below the saved duration, else the smallest eligible above it, else `max`; a named preset's `since` is recomputed at open time, the history table's `custom` pair stays verbatim (a saved chart `custom` is revalidated through the same rule and may resolve to a named preset), `max` is sticky (never overwritten by a default) and the resolved chart key is the one persisted. A bounded window over older rows shows the `_histWindowNotice()` "earlier records exist" notice with a "Show all time" action instead of an empty-looking table.
- **A subtree rebuild preserves focus.** Every rebuildable control carries a stable `data-focus-key`, and `utils.js::withPreservedFocus(root, render)` captures the focused key, runs the render, and restores focus if the original node is gone. History sorting/load-more/tab/range renders and the live modal-info refresh use it, so a keyboard user is not dropped to `<body>`.
- **Server projections land on every client owner.** `state.setMetrics()` carries a full audit result only while the incoming record is the same run (`carryFullAuditResult`), projects `archived`/`archived_by` onto the registry entry (`_modelMap`) as well as `state.metrics` so the badge, filter, and counts agree with an auto-archive, and reconciles provider summaries for a provider the payload omits because every model is archived. `api.js` builds the metrics query with `URLSearchParams` (provider names are data, not URL grammar), and `cache.js` bounds an IndexedDB open (`onblocked`/`onversionchange` + a 5 s timeout) so a blocked upgrade falls back to the network instead of hanging `init()`.

## Single-source-of-truth principle

ModelWatcher enforces a strict single-source-of-truth discipline:

- **Config is the sole source of truth** - The `c` namespace in `state.py` starts empty (no defaults). `reload_config()` populates it from YAML. The codebase has no `getattr(c, "field", default)` patterns - a regression test (`test_config_no_defaults.py`) enforces this. If config is missing or invalid, the app fails fast.
- **Labels owned by `state.py`** - `state.METRIC_LABELS` is the single metric vocabulary for card tiles, chart legends/axes, the modal detail and raw labels, and the history column headers; `state.EVENT_LABELS` does the same for notification events. Both ship through `/api/config` (`metric_labels`, `event_labels`) and the frontend resolves them through `format.js::metricLabel()`, so it keeps no second label map. Only "Time" and "OK" are structural history headers rather than metrics. Provider and fleet count accessible names use the display words (`offline`, not the raw `error` key), so assistive technology hears the same word every visible surface prints. A regression test (`test_ssoT_labels.py`) enforces that the frontend does not define its own metric/event labels.
- **Tier resolution is shared** - `tier_idx()` in `stats.py` is the single tier resolution function, used by both `find_critical_metrics()` (Critical→Degraded detection) and notification TPS/TTFT degradation detection. When the metric is named, `tier_idx()` classifies `stats.display_value()` — the number the console prints — and that helper mirrors the frontend `displayValue`, so a label and its printed token cannot disagree.
- **One notification filter function** - `should_notify()` in `push_service.py` is the single source of truth for all delivery channels (push, WS broadcast, history) and delegates every per-event toggle to `event_toggle()`; a split recovery inherits its parent (`recovered_offline`/`recovered_degraded` → `recovered`, `partially_recovered` → `recovered_degraded` → `recovered`), while `recovered_tps`/`recovered_ttft` have no parent. Webhook dispatch uses the same function. Notification construction (webhooks, in-app history) stays in `notifications.py`, which imports the filter from the service.
- **One sanitisation rule for external text** - `security.single_line()` (and its predicate `has_unsafe_text()`) collapses Cc/Cf/Cs/Zl/Zp characters and bounds the result; `Cs` covers a lone surrogate, which `json.loads` accepts but sqlite3 and orjson reject. Log sinks that render provider- or client-controlled text (push origins and delivery errors, webhook names/bodies/URLs, favicon fetch errors) call it at the point they format the record, and URL sinks go through one of two renderers: `security.safe_url()` (userinfo/query/fragment stripped, path kept, then single-lined) for a provider endpoint whose path identifies it, and `security.url_origin()` (scheme://host[:port] only, never raising; `push_service.ep_origin` delegates to it) for a webhook or push endpoint, whose path/query is the bearer capability. Webhook responses are streamed and a non-2xx body is read through `state.read_capped_body(..., 64 KB, truncate=True)` before only its first 200 characters are logged; a success body is never read. The request, read, and close run inside `asyncio.timeout(notifications.webhook_timeout)`, so the configured value is both httpx's per-read timeout and the total wall-clock budget, and the response is closed on every path including timeout and cancellation. Stored provider text goes through one helper, `bound_provider_text(value, limit)`: provider titles and model-info descriptions are bounded to `state.MAX_PROVIDER_TEXT_LEN` **and** single-lined at ingestion, audit/probe payloads are sanitized recursively by `db_probe._sanitize_json_text()` before writing, and a benchmark/health result is normalized by `streaming.normalize_result()` inside `make_result()` and again by `db._normalized_record()` before the cache publish, so it cannot reach SQLite, orjson, a WebSocket batch, or a log line in an unreadable shape. Probe and metadata response bodies are read through `state.read_capped_body()` rather than buffered whole, and the metadata budget (`server.http_connect_timeout`) covers the whole request — redirect hops and body read — not each socket read.
- **Per-file content-hash cache busting** - `?v=` params on asset URLs use per-file SHA1 hashes, so changing one file only invalidates that file's browser cache. `_js_max_mtime()` is scanned once per request and is deliberately not memoized across requests: a directory-mtime memo missed an in-place rewrite, which left the parent module's URL (and the child import URLs inside the cached rewrite) immutable for a year. One request still walks the JS tree once and threads the result through every rewrite.
- **One query bound owner** - `CARD_BUCKETS`, `MAX_BUCKETS`, `MAX_HISTORY_LIMIT`, and the request limits live in `state.py`, the transport-free leaf, so `stats.py` and the FastAPI parameter declarations share them without a domain module importing `http_utils.py`.

## Error handling - the 3-net model

No error is ever silently swallowed. Both frontend and backend use three safety nets:

| Escape path | Backend net | Frontend net |
|-------------|-------------|--------------|
| Route/event handler | `@app.exception_handler(Exception)` | `window.onerror` |
| Async task / promise | `loop.set_exception_handler()` | `unhandledrejection` |
| Your own catch blocks | `log_error(msg, exc)` in every `except` | `logError(ctx, err)` in every `catch` |

If you forget a catch block, the first two nets still catch and log the error. The third net (`log_error`/`logError`) adds contextual information. Every `except` block must either call the log function or re-raise - never bare `pass`.

**PII-safe error messages**: Provider API errors use template-based messages (structured fields → safe lookup), never passing through raw `error.message` which may contain names, org IDs, or billing URLs. Regex scrubbing is retained as defense-in-depth for stack traces.

**Observability**: Backend logging goes through the `log` logger and `log_error()` in `backend/state.py`, so there is one log schema and one destination. Browser errors go through `logError()` and are posted to `/api/client-error`, where they enter the same backend log with request context.

## SQLite schema

All persistence is via SQLite with WAL mode at `data/metrics.db`. There are nine tables: seven domain tables plus `schema_migrations` and `schema_migration_markers` for version tracking and one-shot migration markers.

| Table | Purpose | Key columns |
|-------|---------|-------------|
| `test_results` | Individual test run records | `model_key`, `ts_epoch`, `available`, `degraded`, `ttft_ms`, `tps`, `error`, `retry_attempt`, `test_type`, `provider`, `success`, `degraded_reason`, `critical_metrics`, all metric fields |
| `model_state` | Per-model aggregated state | `model_key`, `status`, `degraded_source`, `degraded_since`, `uptime_pct`, `total_tests`, `total_success`, `first_ts_epoch`, `reliability_score`, `trends_json`, `archived`, `archived_by`, `write_seq`, `last_result_id`, `updated_at` |
| `providers` | Provider metadata (TTL-cached) | `name`, `api_url`, `last_fetched_at`, `page_title`, `logo_path`, `extra` |
| `model_info` | Per-model metadata from registry/provider APIs/HuggingFace | `model_key`, `provider`, `model_id`, `display_name`, `context_window`, `output_context`, `input_price`, `output_price`, `cache_price`, `reasoning_price`, `image_price`, `supports_vision`, `supports_tools`, `supports_structured_output`, `supports_cache`, `thinking`, `modalities`, `tokenizer`, `description`, `created`, `owner`, `license`, `quantization`, `served_by`, `architecture`, `param_count`, `num_experts`, `num_experts_per_tok`, `num_shared_experts`, `moe_intermediate_size`, `fingerprint` |
| `push_subscriptions` | Web push subscription data | `endpoint`, `p256dh`, `auth`, `client_id`, `prefs`, `created_at`, `last_active` |
| `audit_results` | Audit test results (currently SynBad) | `id`, `model_key`, `ts_epoch`, `passed`, `total`, `pass_rate`, `success`, `duration_ms`, `error`, `suites_json` |
| `probe_results` | Capability probe test results | `id`, `model_key`, `ts_epoch`, `provider`, `success`, `supports_vision`, `supports_tools`, `supports_structured_output`, `supports_cache`, `thinking`, `reasoning_field`, `system_fingerprint`, `served_by`, `engine_version`, `tensor_parallel`, `served_model`, `quantization`, `fp_server`, `fp_features`, `error`, `duration_ms`, `response_meta` |
| `schema_migrations` | Database schema version tracking | `version`, `name`, `applied_at` |
| `schema_migration_markers` | One-shot markers for destructive data migrations (created in `run_migrations`, not `SCHEMA_SQL`) | `marker`, `applied_at` |

### Connection model

- **`_write_conn`**: Single long-lived connection, serialized by `_write_lock = threading.RLock()`. Accessed from async callers via `asyncio.to_thread()` to avoid blocking the event loop.
- **`_read_conn()`**: Small read connection pool (size 2). WAL allows concurrent readers.
- **PRAGMAs**: `page_size=16384`, `journal_mode=WAL`, `synchronous=NORMAL`, `mmap_size=4GB`, `cache_size=128MB`, `wal_autocheckpoint=5000`, `busy_timeout=5000`, `temp_store=MEMORY`, `foreign_keys=ON`; `auto_vacuum=INCREMENTAL` is a persistent header setting applied at boot (see below).
- **Layout convergence**: SQLite honours `page_size` only before the first table exists or via the `VACUUM` that follows a pragma change, and ignores it entirely while the file is in WAL mode. `storage.converge_layout(conn)` is the one owner for both `page_size` and `auto_vacuum`: it reads both, returns untouched when both match, applies both pragmas without a `VACUUM` on a fresh file, and otherwise switches to the rollback journal, applies both pragmas, runs exactly one `VACUUM` (the commit point), and verifies both values; `db._apply_pragmas()` then restores WAL. A value that still does not apply is a boot failure, not a warning, because every downstream size assumption would be false. Before SQLite opens the file, `storage.refuse_stale_wal_pair()` reads the main and `-wal` headers and refuses a pair whose WAL page size differs (a stale pair from a replaced database); a failed open raises `storage.database_open_error()`, which names the file and, when a WAL pair exists, all three paths plus "move or remove the database and its `-wal`/`-shm` together — they describe the previous database".
- **Storage maintenance**: Boot calls `storage.converge_planner_stats()`, which re-runs `ANALYZE` for any stats table whose stored row estimate drifted by at least `storage.STATS_MIN_DELTA` rows and `storage.STATS_STALE_PCT` percent of its actual count, and skips a missing table with one warning. After a cleanup purge, `db.maintain_storage()` delegates to `storage.maintain_storage()` on the writer thread through `asyncio.to_thread()` (never the event loop) under `_write_lock`: it re-runs `ANALYZE` for a table whose purge removed at least `storage.ANALYZE_MIN_ROWS` rows and `storage.ANALYZE_MIN_PCT` percent of its remaining rows, then reclaims free pages only when `PRAGMA freelist_count` is at least `metrics.vacuum_freelist_pct` percent of `PRAGMA page_count` (`100` means reclaim whenever any page is free). One `PRAGMA incremental_vacuum(N)` pass reclaims at most that same percentage of `page_count`, so a large freelist drains across cleanup cycles; `0` disables reclamation. A PASSIVE checkpoint applies the file truncation without waiting, a bounded `wal_checkpoint(TRUNCATE)` then resets the WAL if no reader holds it, and a busy answer leaves the pending truncation for the next cycle with the returned `(busy, log, checkpointed)` triple.
- **WAL replacement guard**: SQLite keeps one WAL-index node per database file per *process*, freed only when the last connection closes. If another process renames or deletes `-wal`/`-shm` (a direct DB client, a backup/restore tool outside the namespace), existing connections keep reading the old files while every new connection short-reads through the stale shared-memory header and answers `SQLITE_IOERR "disk I/O error"`. `db.py` records the `(st_dev, st_ino)` identity of both files, checks it on every reader checkout, and on a change drains checked-out readers (bounded by `_CLOSE_LOCK_TIMEOUT_SECS`) and runs `PRAGMA wal_checkpoint(TRUNCATE)` through the still-valid writer, which returns `(busy, log, checkpointed)`. The generation is replaced only when `busy == 0` and `checkpointed == log`: then every connection closes so SQLite drops the stale node, one fresh generation opens, and each pooled reader is tagged with the generation so an old connection is closed instead of pooled. A partial checkpoint (an external reader still holds a frame past its mark) keeps the writer and the orphaned WAL open, keeps the recorded identity, logs an ERROR with the triple, and retries at the next reader checkout, because closing there would destroy frames the external reader has not released. A read that arrives while recovery is pending makes one bounded attempt and gets the explicit `database is recovering from a WAL replacement` error instead of starting a second drain. A file that appears for the first time is adoption, not replacement. **Operational rule:** never open the live `data/metrics.db` from another process (a shell `sqlite3`, a second app instance, a `--reload` supervisor that opens a second writer); take a consistent copy with SQLite's own `VACUUM INTO`/backup API instead, restore only with the service stopped, and keep `--reload` to development hosts. The guard heals a replacement, but the safest sequence is not to replace the files at all.
- **Query indexes**: `SCHEMA_SQL` and migrations own index creation. `idx_results_model_type_ts` is the 4-column per-type index `(model_key, test_type, ts_epoch DESC, id DESC)`: `id DESC` is the last key so the history cursor order `(ts_epoch DESC, id DESC)` is fully served and SQLite does not fall back to a mixed index that reads every row of the other test type. Migration v38 (`type_index_tiebreak`) records the shape once, and `db.ensure_type_index()` enforces it on every boot and re-entrant `db.init()` (one PRAGMA when the shape is right), because a recorded migration is one-shot and an older boot or manual rebuild can leave the 3-column index behind. `idx_results_model_ts_asc` on `test_results (model_key, ts_epoch)` (v32) serves the ascending reconcile replay without a temp sort and per-model recent-history queries. `db.UNUSED_INDEXES` is the one declaration of the indexes no query plan chooses (`idx_results_provider_ts`, `idx_results_model_ts`); neither is created by `SCHEMA_SQL`, `db.drop_unused_indexes()` enforces their absence on every boot and re-entrant `db.init()` (v33/v34/v37 record the same drop in the ledger but a drop migration is one-shot, so a database that recreated the index still converges), and `scripts/util/scale_test_db.py` imports the same tuple instead of carrying its own schema.
- **Migrations**: each pending migration runs its DML and its `schema_migrations` insert in one `BEGIN IMMEDIATE` transaction, rolling back both on failure. The destructive data migrations (v14, v18, v27) are marker-gated in `schema_migration_markers`, so a re-run cannot null values that later became meaningful. v35 adds the nullable `degraded_since` column; it applies on the next start, and startup derives it for legacy NULL rows from the newest result that is not a clean success (never from a successful benchmark). v36 adds `model_state.write_seq INTEGER NOT NULL DEFAULT 0` (the write-ordering guard), and v37 (`drop_unused_indexes_final`) records the shared unused-index drop. v38 (`type_index_tiebreak`) converges `idx_results_model_type_ts` on the 4-column shape. v39 (`last_result_id`) adds the nullable `model_state.last_result_id` watermark: the write path stamps it with the inserted result row in the same transaction as the state upsert, and `reconcile_model_state()` trusts a model whose stored watermark names its newest `(ts_epoch, id)` result while refreshing only the bounded values (uptime, `first_ts_epoch`); a model with no row, no watermark (a v39 first boot), or a mismatched one is replayed. `full=True` forces the replay for every model (the repair path). After migrations, `db.init()` re-checks `model_state` for `degraded_since`, `archived_by`, `write_seq`, and `last_result_id` and fails the boot with a repair hint (`restore the database from a backup or re-run migrations against a repaired schema`) when one is missing: a recorded migration version is one-shot, so a partial restore that keeps the ledger row but loses a column would otherwise boot "healthy" and then refuse every result write.
- **Counters**: `_counter_increments()` is the single definition for the runtime write path, archive/recompute, and startup reconcile. `total_tests` counts final result records only (retry attempts never count); `total_success` counts final records where `available` is true (reachable), regardless of benchmark completion. Both are lifetime values owned by the write path: retention deleting old rows and archive/reconcile never shrink them, and `reconcile_model_state()` computes them only when creating a state row that does not exist yet.

### Read vs write path

- **Read (hot path)**: `/api/metrics` reads from `model_cache` (in-memory), ETag-cached, rebuilt when dirty. Every response shape (collection entry, card chart, modal chart, history envelope) projects an archived model through `stats._status_projection()`: `status: "unknown"`, `archived: true`, optional `archived_by`, and no degradation/error metadata. Historical rows are returned unchanged — they are measurements, not current status.
- **Query contract**: FastAPI is the only numeric query parser. The wrapper routes in `main.py` declare `Query(...)` types and bounds and pass typed values into `routes.py` handlers as explicit arguments, so a malformed or out-of-range number is a 422 with the shared `{"error": ...}` body. The handler itself owns only vocabulary and cross-field rules (bad enum, `view=health` without `test_type=health`, `since > until`, unknown sort key) and answers 400. Chart views come from `state.CHART_VIEWS` and history sort keys from `db.sort_keys()`; both are derived into the OpenAPI parameter descriptions rather than restated per layer. `models.parse_provider_filter()` is the one token normaliser for the `providers` and `detail_providers` filters (trim tokens, drop empty ones); the two parameters keep distinct empty-value contracts — `providers` with no tokens means all providers, while an explicitly empty `detail_providers` means summaries only.
- **Read (cold path)**: Modal history/chart queries hit SQLite directly via `db.get_model_history()` (through `asyncio.to_thread`).
- **Write**: `record_result_async()` snapshots the cache entry, updates `model_cache` (append to `recent_history`, set status/epochs), then `_persist_record()` inserts the result and upserts `model_state` inside one `_write_transaction()` under `_write_lock`, and rolls the snapshot back if the durable write is refused. A failed statement rolls back immediately; a cancelled write is drained before the cancellation propagates. `db.close()` takes the write lock so it cannot close under an in-flight write. `WriteBatcher.add()` is three-state: `buffered` (accepted), `flush_now` (threshold reached), or `rejected` (appending would exceed `metrics.write_batch_max_pending`) — a rejected row falls through to a synchronous write instead of being lost, and `is_saturated()` makes the scheduler stop dispatching while the store cannot accept more. `WriteBatcher.flush()` is serialized by one in-flight lock, so a waiting flush takes its snapshot only after the previous one finished. Ordering is owned by the per-model `write_seq`: `_next_write_seq()` advances the entry for every accepted record, and `upsert_model_state()` carries `WHERE excluded.write_seq >= model_state.write_seq`, so a stale batch that commits late can never overwrite the newer state (snapshot order, not commit order, decides). **The presence of the cache entry's `_write_seq` key is the projection marker**: `main._startup` stamps it from `model_state` when it builds the entry, and an entry created later (cache cleanup, registry reload, test fixture) reads the durable row through `get_persisted_state()` before its first write and adopts the row's sequence, counters, status, `degraded_source`, `degraded_since`, and start — restoring only the sequence would let a recreated entry shrink the durable lifetime totals and reset its status. If that adoption read cannot be established after one retry, the write is refused before staging: a snapshot stamped without adoption would be silently dropped by the ordering guard, so reporting success would be a lie. Only "no row" means start fresh, and a pre-v36 row with `write_seq = 0` is still adopted (its next write advances to 1). A failed write restores the sequence with the cache snapshot. The same transaction stamps `model_state.last_result_id` with the inserted row's id, which is what lets the startup reconciler trust a matching state row instead of replaying it. Residual risk: rows still buffered at a hard kill (SIGKILL) are lost; graceful shutdown stops the batcher and drains the buffer.
- **Push writes**: `db_push.py` uses the same `_write_lock` + `_write_transaction()`/`_execute_write()` boundary as `db.py`; a failed commit rolls back, so no raw `commit()` can publish or leave open a half-written subscription change.
- **Retention**: `delete_old_results()` deletes only **live** models' rows (`db.NOT_ARCHIVED_SQL`) — archived models are retained history, and audit/probe purges use the same predicate. Archived rows have their own bound: `metrics.archived_retention_days` (`db.archived_retention_cutoff()`, one policy shared by test/audit/probe purges) prunes archived rows older than that many days when configured; `null` is the only opt-out and keeps them forever, and a non-finite/non-positive value is treated as "keep forever" with one warning rather than a cutoff that could delete every archived row. The predicate's subquery filters `model_key IS NOT NULL`, so one archived `model_state` row with a NULL key cannot make the whole `NOT IN` evaluate to NULL and silently disable every purge. It re-derives `model_state.first_ts_epoch` from the oldest survivor (repairing the legacy `0` sentinel), clears it when no row survives, reconciles any changed `model_cache.first_ts_epoch`, bumps the entry's score/range version, and invalidates the `/api/metrics` ETag. When the purge removed the cached newest benchmark or health row, `_refresh_last_run_projection()` re-derives `last_test`, `last_success_test`, `last_benchmark_epoch`, `last_success_epoch`, the health slots (`last_health_*`), and the range-eligibility inputs from the surviving rows; lifetime counters and status are untouched, because retention deletes measurements, not the model's recorded history. `reconcile_model_state()` applies the same repair at startup. The served `data_start_epoch` and `available_ranges`/`history_ranges` therefore reflect the retained data immediately after a purge, not after the next restart. After the purges, the cleanup cycle calls `db.maintain_storage()` to refresh planner statistics and reclaim free pages (see [the connection model](#connection-model)).
- **Archive**: `db.archive_models(keys, source)` is the one archive sequence for both manual (`config.apply_db_changes`) and automatic (`scheduler.apply_auto_archive`) archivists: it reserves the candidates synchronously before anything awaits (`_archiving_keys` + `db.is_archiving()`, so `scheduler._is_dispatchable()` cannot dispatch them), flushes the write batcher, re-checks the `running_*` sets, then **prunes the trailing failures and persists the archived flag in one transaction** (`prune_trailing_failures_and_set_archived`). The prune is a read-modify-write over durable rows, so every accepted result must be on disk first; a row still buffered would land afterwards with pre-prune counters. Because both effects commit or roll back together, a failed prune can never leave the model archived-but-unpruned or unarchived-but-pruned. A failed flush or prune archives nothing, so the next reload or scheduler cycle retries instead of leaving an archived-but-unpruned model. The durable call is drained with `_await_write()`, so a cancellation waits for the commit or rollback before the reservation is released; the in-memory `_archived_model_keys` map is published as soon as the commit is known and still before the cancellation is re-raised, so the scheduler never sees a window where a key is neither reserved nor archived. The reservation is released in `finally` on every exit. In the config path, already-archived keys only record their `archived_by` source.
- **Audit/probe writes**: `db_probe.insert_audit_result()` and `insert_probe_result()` use the same lock and transaction boundary as `insert_result`, so a failed statement never leaves a shared-connection transaction open for the next writer. `get_latest_audit_results()` reads the winning `(model_key, id)` per model first and decodes `suites_json` once per winner, instead of decoding it for every row.
- **HTTP edge**: `http_utils.accepts_gzip()` is the one `Accept-Encoding` q-value parser (so `gzip;q=0` declines gzip in both the compression middleware and the pre-compressed cache path). `QValueGZipMiddleware` replaces the header with canonical `gzip` when the parser accepts it (Starlette's base class matches the token case-sensitively, so `GZIP` used to compress on the cached path but not the middleware path) and removes it when the parser refuses. `middleware.HeadMethodMiddleware` is the one HEAD owner: it rewrites a HEAD scope to GET, forwards the request, and empties every `http.response.body`/`http.response.pathsend` frame while preserving `more_body`, so status and headers are the GET's and the body is empty. `main._HeadAwareApp` wraps the **entire** app in that shim — outside `ServerErrorMiddleware` — so even an unhandled 500 and the Starlette docs routes answer HEAD without a content frame, and the module-level `app` stays a real FastAPI instance for `app.router`, `openapi()`, and `TestClient`. `etag_response()` decides a conditional GET through `etag_matches()` (RFC 9110 weak comparison: `W/` markers, comma lists with quote-aware splitting, `*`, and every received `If-None-Match` field line joined), puts `Vary: Accept-Encoding` on every 200 and 304, and `middleware._merge_vary()` collapses the duplicate Starlette adds; `routes.serve_js()` goes through the same helper (`media_type="application/javascript"`), so its 200 and 304 carry one Vary/cache/content-type set. The `/frontend` mount uses `http_utils.ConditionalStaticFiles`, whose `file_response()` decides `If-None-Match` only through that same `etag_matches()` (every field line joined, `*` honoured); when no non-empty `If-None-Match` is present the framework's `If-Modified-Since` check still applies, and a present non-matching one does not fall through to it because RFC 9110 gives `If-None-Match` precedence. Both the 200 and its `NotModifiedResponse` 304 carry `Vary: Accept-Encoding`, and the 304 copies only representation-independent headers (no `Content-Type`/`Content-Length`). `main._http_exception_handler` forwards the raise site's headers and, on a 405, merges them with `_allowed_methods(scope)` — the union of every route the router matches for the path (using `route.matches()`, with HEAD added whenever GET is present and `GET, HEAD` for a StaticFiles mount) — then sorts the result, so a path with sibling routes advertises every method instead of only the first partial match. The connection limiter exempts `/livez` only: liveness must answer while the process is at its connection cap, while readiness (`/health`) stays gated. `routes.built_css()` owns the compiled stylesheet: a missing artifact is a 404 (`{"error": "Built CSS not found"}`) rather than an unhandled `FileNotFoundError`, `_startup` warns once when neither configured path exists, and the serving path warns once per `(artifact mtime, newest source mtime)` pair when the artifact is older than `frontend/index.html`, `frontend/input.css`, `frontend/tokens.css`, or `frontend/js/**/*.js`.

## Config hot-reload

`config_watcher()` uses `watchfiles.awatch()` on the `config/` directory (filtered to `.yaml`/`.yml` files). On change:

1. `reload_config(log_changes=True)` - loads and validates every document and cross-document invariant (`config_validation.py`) **before** mutating anything, then updates `c`/`app_cfg`/`models_cfg` and rebuilds `model_registry`. A rejected file logs one ERROR naming the file and cause, leaves `c`, `app_cfg`, `models_cfg`, and `model_registry` untouched, and the watcher keeps watching; fixing the file applies without a restart. Startup is fail-fast instead: an invalid initial document exits nonzero with `FATAL: config load failed at import time`.
2. `apply_db_changes(result)` - syncs SQLite: delete orphaned rows, upsert registry, reconcile archive state (`archived: true` → manual archive via `db.archive_models`; `archived: false` unarchives; removing the directive clears manual archives only; auto-archived rows persist and are tracked via `model_state.archived_by`). Newly archived keys share the flush → prune → `set_archived` sequence with auto-archive, so a buffered failure cannot land after the prune and a failed prune leaves the model unarchived for the next reload. Returns `False` when the durable registry sync failed; the runtime config is already live.
3. Logs added/removed models and interval changes.
4. Broadcasts `{"type": "config_updated"}` after a fully applied reload. If the runtime config applied but the database sync failed, broadcasts `{"type": "config_updated", "applied": false, "error": "database sync failed"}`; a document rejected by validation broadcasts nothing.
5. Sets the wake event to reschedule the scheduler.
6. Re-fetches provider favicons and model metadata.

A `persist_trends()` failure after a valid reload (`sqlite3.Error`/`OSError`) is contained: one ERROR names the trends cache and the affected model count, the reload stays applied with the refreshed in-memory trends live, and the write is retried at the next result write or startup; programming errors still propagate. The broadcast above still follows.

Config is mutated in-place (`.clear(); .update()` / `.clear(); .extend()`) so all modules holding references see the update; concurrency limits are applied to the existing gates and `scheduler.reset_dispatch_backoff()` clears the no-progress backoff on every applied reload (never on a rejected one).

## PWA and service worker

ModelWatcher is an installable progressive web app:

- **Service worker** (`frontend/sw.js`): push-only, no fetch handler. Never caches page content, so stale content is impossible. On activate, deletes old caches, claims all clients, and force-reloads all controlled windows.
- **Three-layer update detection**: (1) browser auto-checks SW on navigation, (2) `controllerchange` listener reloads page when new SW takes control, (3) deploy-version polling (every 60s) triggers reload when `/api/deploy-version` changes.
- **Push notifications**: Service worker receives push events via VAPID. Push subscriptions stored in SQLite `push_subscriptions` table. Requires HTTPS (or `http://localhost` for local dev). PWA installation may be required for background push (browser-dependent).
- **Manifest** (`frontend/manifest.json`): PWA metadata (name, icons, theme color, display mode). `__STATIC_PREFIX__` and `__APP_NAME__` placeholders replaced at serve time.

## Deployment and updates

`scripts/deploy/install.sh` writes a systemd service + timer, and `scripts/deploy/update.sh` runs one update tick. Two modes share the same stop/start/health/rollback contract:

- **Build mode** (the default) follows `origin/<branch>`: it resolves the compose file read-only first, fetches, refuses a local commit or a rewritten branch (the marker is trusted only while `HEAD` is also that commit), refuses modified tracked files, runs the GitHub Actions CI gate when the origin is GitHub (a Gitea or other origin cannot provide it, so the installer disables it with a warning), merges with `--ff-only`, builds, snapshots the service's own running image, stops with a 60 s grace (`docker compose stop -t 60`, so the lifespan drains the write batcher and closes SQLite), starts with `up -d --no-deps --wait`, checks the health URL, and rolls back to the snapshot on a failed start or health check.
- **Image mode** (`--mode image`) has no git identity: it pulls every tick, compares the image's `RepoDigests` entry with the marker, and deploys only when the digest changes. `MW_BRANCH` must be `-`. A build-only service, a local-only tag with no `RepoDigests`, or a `docker compose pull` that reports `Skipped` is refused before anything is stopped. Before the pull, the updater captures the running image's id and digest. On a failed start or health check it restores that image (retagging the compose reference, or using a one-run override when the reference is digest-pinned), recreates the service with a bounded health re-check, and exits nonzero naming both digests while keeping the marker unchanged on every failure path; a failed restore is reported explicitly.

The deployed identity is a commit in build mode and an image digest in image mode, recorded in `.git/modelwatcher-update.deployed`; the marker is written only after a successful start and health check. The run is serialized by `.git/modelwatcher-update.lock` (a symlink is refused, and the lock is never in `/tmp`). The timer is monotonic: `OnActiveSec=2min` schedules the first tick two minutes after activation, `OnUnitActiveSec` repeats at `--interval`, and there is no `OnBootSec`/`Persistent`, so a tick missed while the host was down is not caught up. `--no-first-run` skips the synchronous first update. Every preflight command runs as the service user with `sudo -u -H` and `GIT_TERMINAL_PROMPT=0`, so a private remote fails with an actionable message rather than waiting at a prompt. The container command ends with `exec uvicorn ...`, which makes uvicorn PID 1 so SIGTERM reaches the lifespan (batcher drain, SQLite close, WAL checkpoint); without `exec`, `sh` swallows SIGTERM and Docker SIGKILLs after the grace period. The build compose file keeps `--reload` as a development-only override; the published image never uses it. The WAL operational rule from [the connection model](#connection-model) applies to updater and backup workflows as well: do not open the live database from another process, and restore only with the service stopped.
