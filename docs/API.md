# REST API reference

ModelWatcher exposes 16 REST endpoints across 7 tags. Interactive documentation is available at runtime:

- **Swagger UI**: `/api/docs`
- **ReDoc**: `/api/redoc`
- **OpenAPI JSON**: `/api/openapi.json`

## Conventions

- **Base URL**: The host and port the server is bound to (e.g. `http://localhost:8080`).
- **Content type**: All request and response bodies are `application/json`.
- **Error format**: All errors return `{"error": "<message>"}` - including 422 validation errors and 404s. No `{"detail": [...]}` format is used anywhere. The served OpenAPI document declares that same object (the `ErrorResponse` component, `{"error": string}`) for every operation's 422, so generated clients parse the real shape.
- **Rate limiting**: Several endpoints are rate-limited (configured in `app.yaml` under `notifications.rate_limits`). Rate-limited responses return HTTP 429 with the same `{"error": "<message>"}` body.

## Table of contents

- [Conventions](#conventions) - Error format, rate limiting, content type
- [Metrics](#metrics) - Model status, scores, chart data, history
  - [GET /api/metrics](#get-apimetrics) - Model metrics, chart data, and history
- [Providers](#providers) - Provider and model registry
  - [GET /api/providers](#get-apiproviders) - Provider and model registry listings
- [Config](#config) - Runtime configuration, deploy version, client errors
  - [GET /api/config](#get-apiconfig) - Runtime configuration (thresholds, labels, intervals)
  - [GET /api/deploy-version](#get-apideploy-version) - Deployment version hash
  - [POST /api/client-error](#post-apiclient-error) - Client-side error reporting
- [Audit](#audit) - SynBad audit test results
  - [GET /api/audit](#get-apiaudit) - Audit test results
- [Model info](#model-info) - Model capability and metadata
  - [GET /api/model-info](#get-apimodel-info) - Model capability and metadata
- [Notifications](#notifications) - Push subscriptions, preferences, history
  - [GET /api/notifications](#get-apinotifications) - Notification config and history
  - [GET /api/vapid-key](#get-apivapid-key) - VAPID public key for web push
  - [POST /api/push/subscribe](#post-apipushsubscribe) - Subscribe to web push
  - [DELETE /api/push/subscribe](#delete-apipushsubscribe) - Unsubscribe from web push
  - [PUT /api/push/preferences](#put-apipushpreferences) - Update notification preferences
  - [POST /api/push/test](#post-apipushtest) - Send a test push notification
  - [GET /api/push/validate](#get-apipushvalidate) - Validate push subscription for a client
- [Health](#health) - Readiness and liveness probes
  - [GET /health](#get-health) - Readiness probe (provider-dependent)
  - [GET /livez](#get-livez) - Liveness probe (process-only)
- [WebSocket](#websocket) - Real-time update channel

---

## Metrics

### GET /api/metrics

Get model metrics and chart data. Operates in two modes:

- **Collection mode** (no `model` param): Returns all model metrics. ETag-cached, rebuilt from `model_cache` when dirty. Filtered responses (`providers`/`detail_providers`) are cached per filter shape and dropped when the cache version changes; any filter that covers every provider (`providers=<all>` with or without `card_buckets`, or `detail_providers=<all>`) reuses the matching cached full/stripped body instead of storing a duplicate. The cached full/stripped bodies are pre-compressed once and served with `Content-Encoding: gzip` and `Vary: Accept-Encoding` to clients that accept gzip; the ETag is the same for both gzip and identity, and 304 responses carry no body. `accepts_gzip()` in `backend/http_utils.py` is the one q-value parser, so `Accept-Encoding: gzip;q=0` is treated as a refusal by both this path and the compression middleware, and every 200 (identity or gzip) and every 304 carries `Vary: Accept-Encoding`.
- **Single-model mode** (`model` param): Returns per-model data. `type` param selects between card chart data, modal chart data, or history rows.

| Parameter | Type | Required | Default | Enum | Description |
|-----------|------|----------|---------|------|-------------|
| `model` | string | no | - | - | Model key (`Provider::model_id`). Triggers single-model mode. Max 256 chars. |
| `type` | string | no | none (collection mode) | `card`, `modal`, `history` | Response type; requires `model`. Without `model`, omitting `type` selects collection mode and supplying any `type` is a 400. Defaults to `card` when `model` is present. |
| `since` | number | no | - | - | Unix epoch (float) - only results at or after this timestamp. Non-numeric, negative, or non-finite values return 422 (FastAPI is the only parser). |
| `until` | number | no | - | - | Unix epoch (float) - only results at or before this timestamp (the bound is inclusive). Non-numeric, negative, or non-finite values return 422. |
| `before` | number | no | - | - | Unix epoch (float) - history pagination cursor (return rows before this timestamp). Non-numeric, negative, or non-finite values return 422. |
| `before_id` | integer | no | - | >= 1 | Row id of the last row on the previous history page (its `row_id`), used with `before` so rows sharing a timestamp never skip or repeat. Pagination requires a time-ordered `sort`; any other sort with a cursor returns 400. Values below 1 return 422. |
| `buckets` | integer | no | 20 | 1-500 | Number of chart buckets for `card`/`modal` types (single-model mode). Values outside 1-500 return 422. |
| `test_type` | string | no | `benchmark` | `benchmark`, `health` | Filter chart/history data by test type. `type=card` supports `benchmark` only; `modal` and `history` accept both (the modal Health tab reads health history). |
| `view` | string | no | `speed` | `speed`, `consistency`, `scores`, `health` | Chart view for `card`/`modal` types. Card charts support only `speed`, `consistency`, and `scores`; `health` is modal-only and requires `test_type=health` (otherwise 400). |
| `providers` | string | no | - | - | Comma-separated provider names to filter collection-mode results. Max 512 chars. Tokens are trimmed and empty tokens ignored; an empty filter selects all providers. |
| `detail_providers` | string | no | - | - | Comma-separated provider names for per-model detail filtering (collection mode). Tokens are trimmed and empty tokens ignored; an explicitly empty value means summaries only (no per-model data). |
| `card_buckets` | string | no | - | `1` | Set to `1` to include pre-computed card chart buckets in collection-mode response. |
| `limit` | integer | no | 50 | 1-5000 | Maximum history rows to return (`type=history` only). Values outside 1-5000 return 422; a value above `metrics.history_query_limit` is silently clamped to it, and `has_more` in the response reports that more rows remain (the same clamp `/api/audit` applies). |
| `sort` | string | no | - | - | Comma-separated sort keys for `type=history`. The accepted set is generated from `db.sort_keys()` and published in this endpoint's OpenAPI `sort` parameter description; it is not repeated here. Prefix with `-` for descending. |

**Responses**:
- `200`: Collection mode returns per-model objects keyed by model key plus a `providers` sibling (see below); single-model mode returns a single model object or history array.
- `400`: Invalid parameter (bad type, bad time range, `type` without `model`, `type=card` combined with `test_type=health`/`view=health` — card charts are benchmark-only, so use `type=modal` for health — or `view=health` without `test_type=health`).
- `404`: Model not found (single-model mode: the key is well-formed but absent from the registry).
- `422`: Validation error (`{"error": "<message>"}`).

**Example - collection mode**:
```bash
curl http://localhost:8080/api/metrics
```
```json
{
  "DeepSeek::deepseek-v4-flash": {
    "status": "online",
    "testing": false,
    "uptime_pct": 99.8,
    "last_benchmark_epoch": 1785545522.8,
    "last_success_epoch": 1785545522.8,
    "data_start_epoch": 1784000000.0,
    "available_ranges": ["24h", "7d", "30d", "max"],
    "history_ranges": ["4h", "12h", "24h", "7d", "30d", "max"],
    "health_enabled": true,
    "health_ts_epoch": 1785545900.0,
    "health_success": true,
    "health_ttft_ms": 412.5,
    "health_request_id": "req_abc123",
    "health_success_epoch": 1785545900.0,
    "scores": {"consistency": 85.0, "speed": 72.0, "reliability": 91.0},
    "trends": {
      "consistency_score": {"direction": "improving", "change": 3.2, "unit": "pts", "data_points": 18},
      "speed_score": {"direction": "degrading", "change": -2.1, "unit": "pts", "data_points": 18},
      "reliability_score": {"direction": "stable", "change": 0.4, "unit": "pts", "data_points": 18},
      "since_ts": 1785369600.0
    },
    "last_test": {"success": true, "ttft_ms": 428.0, "tps": 84.1},
    "last_audit_result": {"passed": 12, "total": 12, "pass_rate": 1.0},
    "last_audit_epoch": 1785513600.0
  },
  "providers": {
    "DeepSeek": {
      "counts": {"online": 2, "degraded": 0, "error": 0, "testing": 0},
      "total": 2,
      "scores": {"consistency": 85.0, "speed": 72.0, "reliability": 91.0},
      "trends": {
        "consistency_score": {"direction": "improving", "change": 3.0, "unit": "pts", "data_points": 36}
      },
      "since_ts": 1785369600.0
    }
  }
}
```

**Collection-mode per-model fields**:

| Field | Type | Notes |
|-------|------|-------|
| `status` | string | `online`, `degraded`, `error`, or `unknown`. Archived models always report `unknown`. |
| `testing` | boolean | True while any test type is running for the model. |
| `testing_type` | string | Present only while testing: `benchmark`, `health`, `audit`, or `probe`. |
| `uptime_pct` | number\|null | Rolling uptime percentage. |
| `last_benchmark_epoch` | number\|null | Unix epoch of the most recent benchmark. |
| `last_success_epoch` | number\|null | Unix epoch of the most recent successful benchmark. "Successful" is the server rule `available AND success`, so a completed benchmark that was flagged degraded still advances it. |
| `data_start_epoch` | number\|null | Unix epoch of the model's oldest retained result. |
| `available_ranges` | array[string] | Time-range keys eligible for the model's **charts**: a benchmark exists and its epoch falls inside the range, the range is at least 4× the benchmark interval, the data spans the range, and at least two benchmark samples fall inside `recent_history` when the range is within it. Always ends with the semantic key `"max"` once the model has both data and a benchmark. |
| `history_ranges` | array[string] | Time-range keys eligible for the modal's **history table**: the model has data and its latest activity (benchmark or health) falls inside the window — no 4× floor, no span test, and one row is enough, so a 4h window with one benchmark is table-eligible while remaining chart-ineligible. Always ends with `"max"` once the model has data. The modal picks `default_history_mobile` from this list. |
| `health_enabled` | boolean | Global `testing.health_check.enabled` setting. |
| `health_ts_epoch` | number\|null | Unix epoch of the latest health check. |
| `health_success` | boolean\|null | Whether the latest health check succeeded. |
| `health_ttft_ms` | number\|null | TTFT from the latest health check. |
| `health_request_id` | string\|null | Provider request id from the latest health check. |
| `health_success_epoch` | number\|null | Unix epoch of the latest successful health check. |
| `scores` | object | `{consistency, speed, reliability}` on a 0-100 scale; each value is number\|null when there are too few data points. `consistency`/`speed` are benchmark-only; `reliability` is scoped to every final check (benchmark + health) in the card window, from the exact `available/total` and degraded counts, so the badge and the scores chart line describe the same records. |
| `trends` | object | Score trends only (see below); `{}` when there is insufficient data. |
| `last_test` | object | Most recent benchmark record (stripped); `{}` when the model has never been benchmarked. |
| `last_audit_result` | object\|null | Latest audit result with `suites` stripped in collection mode. |
| `last_audit_epoch` | number\|null | Unix epoch of the latest audit. |
| `archived` | boolean | Present as `true` only for archived models. |
| `archived_by` | string | Present only for archived models with a known source: `manual` or `auto`. |
| `health_error` | string | Present only when non-null and the model is not archived. |
| `degraded_source` | string | Present only when non-null and not archived: `benchmark` or `health`. |
| `degraded_since` | number | Present only when non-null and not archived; Unix epoch when degradation started. |
| `tps_degraded_since` | number | Present only when non-null and not archived. |
| `ttft_degraded_since` | number | Present only when non-null and not archived. |
| `card_buckets` | object | Present only with `card_buckets=1`; pre-computed card charts keyed `shared` plus one key per card view: `speed`, `consistency`, `scores`. `health` is not emitted (card charts are benchmark-only). |

**`trends` shape**: each score key is an object `{"direction","change","unit","data_points"}`. `direction` is `improving`, `degrading`, or `stable`. `change` is a **signed** delta for the direction-bearing score trends: positive means improving, negative means degrading, whatever the metric's unit (so a rising TTFT is negative). `reliability_score` is the exception: its `change` is a magnitude, and its `direction` comes from comparing that magnitude against the configured trend threshold. `data_points` is the sample count in the recent window. `since_ts` (Unix epoch, number) may also be present; it marks the start of the trend window and is not a trend object. Only `consistency_score`, `speed_score`, and `reliability_score` are shipped. The same shape and the same `data_points` unit apply at provider level: the aggregate's `data_points` is the **sum of the contributing models' trend windows** (two models with 18 samples each → 36), while the provider's own `total` remains the model count. Provider aggregation keeps the sign for `consistency_score`/`speed_score` (median of the signed deltas, direction derived from the reported value) and reports `reliability_score` as a mean magnitude with the majority direction.

**`providers` sibling**:

| Field | Type | Notes |
|-------|------|-------|
| `counts` | object | Always present: integer `online`, `degraded`, `error`, and `testing` counts. |
| `total` | integer | Number of non-archived models in the provider. |
| `scores` | object | Present only when at least one model has scores; medians of the per-model `consistency`, `speed`, `reliability` values. |
| `trends` | object | Present only when at least one model has score trends; same four-key score shape as the per-model `trends` objects (`direction`, `change`, `unit`, `data_points`). `data_points` is the summed sample count behind the aggregate, not the number of models. Unlike the per-model object, `since_ts` is emitted as a sibling field, not inside it. |
| `since_ts` | number | Present only when a trend window start is known. |

**Chart bucket shape** (`type=card` and `type=modal`): one aggregation policy for every bucketed path. The plotted centre is the arithmetic mean of the records in the time cell and `band_low`/`band_high` are the observed minimum/maximum, all rounded to one decimal. A record belongs to a cell by integer cell index (`stats._cell_index` is `floor(q + CELL_SNAP)`; `backend/db.py` imports that tolerance for its SQL cell expression), so RAM aggregation and the SQL readers put it in exactly one bucket. Cross-type overlays are read up to the end of the newest plotted cell (capped by a user `until`), so a health TTFT or benchmark failure inside the last cell is included. Benchmark bucket `available_rate`/`degraded_rate` are published at 3 decimals, while the scores view's `reliability_score` is derived from the exact counts of every final check in the cell (benchmark + health, same grid on both paths) before that rounding, so both paths and the range badge agree. When the modal record fetch reaches `metrics.history_query_limit`, the response-level `reliability_score` and its trend are recomputed from `db.query_range_reliability()` exact totals with the same 75/25 `(ts_epoch, id)` split — the cap bounds the plotted benchmark series and C/S, never R's denominator or trend. There is no `band_kind` discriminator and no p10/p90 band.

- **Card buckets** are flat. Every bucket has `ts` (mean timestamp), `available_rate`, `degraded_rate`, and `count`. The selected view adds scalar metrics plus their observed band:
  - `speed`: `tps`, `ttft_ms`, and `tps_band_low`/`tps_band_high`, `ttft_ms_band_low`/`ttft_ms_band_high`.
  - `consistency`: `raw_p99_itl_ms`, `chunk_token_ratio` and their `_band_low`/`_band_high` fields.
  - `scores`: `consistency_score`, `speed_score`, `reliability_score` (no band; these are already 0-100 aggregates).
  - `health` is not a card view (card charts are benchmark-only).
- **Modal buckets** nest each metric as `{"avg", "band_low", "band_high"}` for `tps`, `ttft_ms`, `raw_p99_itl_ms`, `chunk_token_ratio`, `stall_count`, and `effective_itl_tail_ratio`; `consistency_score`, `speed_score`, and `reliability_score` are `{"avg"}` (no band). `ts`, `available_rate`, `degraded_rate`, and `count` stay scalar. The field set is identical whether the range was served from RAM or SQL. The modal `health` view carries a nested `ttft_ms` only (plus the shared scalar fields).

**Archived models (single-model shapes)**: an archived key reports `status: "unknown"` and `archived: true` (plus `archived_by` when known) in `type=card`, `type=modal`, and `type=history`, exactly like the collection. No `degraded_source`, `degraded_since`, `tps_degraded_since`, `ttft_degraded_since`, or `health_error` is emitted for it. The history **rows** remain untouched historical measurements; only the envelope carries the projection.

**Example - single-model history**:
```bash
curl "http://localhost:8080/api/metrics?model=DeepSeek::deepseek-v4-flash&type=history&limit=10"
```

**`type=history` response**: `{"provider": string|null, "has_more": boolean, "history": [...]}`. Each row is the stored record and includes `available` (endpoint reachable), `success` (benchmark completed), and `degraded` (performance flagged), alongside `test_type`, `ts_epoch`, `row_id`, and the metric fields. `status`/`archived`/`archived_by` are added to the envelope only for an archived model. `limit` is validated as 1-5000 and then clamped to `metrics.history_query_limit`, so a larger `limit` returns at most that many rows and sets `has_more: true` when the tail was cut. Continue paging with the composite cursor: send the last row's `ts_epoch` as `before` and its `row_id` as `before_id`. The pair is the only sound cursor: a lone `before_id` without `before`, or a cursor combined with a multi-key `sort`, returns 400.

---

## Providers

### GET /api/providers

List providers and their models. Logos are base64 data URIs (e.g. `data:image/png;base64,...`).

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `providers` | string | no | - | Comma-separated provider name filter. Max 512 chars. Tokens are trimmed and empty tokens ignored; an empty filter selects all providers. |

**Responses**:
- `200`: Object keyed by provider name, each with `models` (list), `api_url` (string\|null), `logo` (data URI\|null), `title` (string\|null).
- `422`: Validation error.

Each model entry carries `id`, `provider`, `model_id`, `name`. Archived models additionally include `archived: true` and `archived_by` (`"manual"` from a `models.yaml` directive, or `"auto"` from the scheduler's auto-archive).

**Example**:
```bash
curl http://localhost:8080/api/providers
```
```json
{
  "DeepSeek": {
    "models": [
      {"id": "DeepSeek::deepseek-v4-flash", "provider": "DeepSeek", "model_id": "deepseek-v4-flash", "name": "DeepSeek V4 Flash"}
    ],
    "api_url": "https://deepseek.com",
    "logo": "data:image/png;base64,...",
    "title": "DeepSeek"
  }
}
```

---

## Config

### GET /api/config

Get runtime configuration. Returns merged config: app name, intervals, audit/probe settings, color thresholds, time ranges, and the canonical label vocabularies. Response is ETag-cached with a 10-second TTL.

**Responses**:
- `200`: Config object (see below).

**Example**:
```bash
curl http://localhost:8080/api/config
```
```json
{
  "app_name": "ModelWatcher",
  "benchmark_interval_seconds": 14400,
  "health_interval_seconds": 300,
  "health_enabled": true,
  "audit_enabled": true,
  "audit_interval_seconds": 21600,
  "audit_suites": {"synbad": {"enabled": true, "url": "https://github.com/synthetic-lab/synbad"}},
  "probe_enabled": true,
  "probe_interval_seconds": 86400,
  "last_run_ago_seconds": 13,
  "next_run_in_seconds": 1,
  "color_thresholds": {"tiers": [...], "uptime": {...}, "tps": {...}},
  "time_ranges": [{"key": "12h", "label": "12h", "seconds": 43200}, ...],
  "time_range_defaults": {"chart": "7d", "chart_mobile": "24h", "history": "3d", "history_mobile": "4h"},
  "event_labels": {"offline": "Offline", "recovered": "Recovered", "...": "..."},
  "metric_labels": {"tps": "TPS", "ttft": "TTFT", "...": "..."}
}
```

`event_labels` and `metric_labels` are the canonical vocabularies owned by `backend/state.py`. The frontend reads labels from this response instead of hardcoding its own.

`time_range_defaults` is the resolved initial range for each slot: `chart`/`chart_mobile` (chart range on desktop/mobile) and `history`/`history_mobile` (history-table range on desktop/mobile). Every value is the `key` of an entry in `time_ranges`. The per-entry `default_chart`, `default_chart_mobile`, `default_history`, and `default_history_mobile` flags in `config/app.yaml` are consumed by the backend resolver and are not shipped inside `time_ranges`, so the frontend has exactly one source for its initial ranges.

### GET /api/deploy-version

Get the deployment version (mtime of most recently modified static file). The frontend polls this every 60s to detect deployments and trigger a reload.

**Responses**:
- `200`: `{"version": <float>}`

**Example**:
```bash
curl http://localhost:8080/api/deploy-version
```
```json
{"version": 1785545522.8961272}
```

### POST /api/client-error

Report a client-side error (from `window.onerror` / `unhandledrejection`). Rate-limited (default 10/min per IP).

**Request body** - `ClientErrorBody`:

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `message` | string | yes | - | Error message (max 4096 chars) |
| `source` | string | no | `""` | Source script URL (max 4096 chars) |
| `line` | integer\|null | no | null | Line number |
| `col` | integer\|null | no | null | Column number |
| `stack` | string | no | `""` | Stack trace (max 4096 chars) |
| `type` | string | no | `""` | Error type: `"error"` or `"rejection"` (max 4096 chars) |
| `url` | string | no | `""` | Page URL (max 4096 chars) |
| `ua` | string | no | `""` | User agent string (max 4096 chars) |

**Responses**:
- `200`: Success (acknowledged).
- `400`: Blank (whitespace-only) message.
- `429`: Rate limited.
- `422`: Validation error. A missing or non-string `message` is rejected by `ClientErrorBody` before the handler runs, so body-validation failures are 422, not 400.

**Example**:
```bash
curl -X POST http://localhost:8080/api/client-error \
  -H "Content-Type: application/json" \
  -d '{"message": "Uncaught TypeError", "type": "error", "url": "/"}'
```

---

## Audit

### GET /api/audit

Get audit test results (SynBad-based compliance tests).

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `model` | string | no | - | Model key (`Provider::model_id`). Triggers single-model mode with history. Max 256 chars. |
| `limit` | integer | no | 50 | Maximum history rows to return (single-model mode). Capped at 5000 by query validation, then clamped to `metrics.history_query_limit`. |
| `since` | number | no | - | Unix epoch (float) - only return results at or after this timestamp. Non-numeric, negative, or non-finite values return 422. |

**Responses**:
- `200`: Without `model`: all models' latest results. With `model`: `latest` (full suites, from `model_cache`) plus a bounded `history` where each row is stripped of `suites` by `stats.lightweight_audit()`.
- `400`: Invalid model key.
- `422`: Validation error.

**Example**:
```bash
curl "http://localhost:8080/api/audit?model=DeepSeek::deepseek-v4-flash&limit=10"
```

---

## Model info

### GET /api/model-info

Get model capability and metadata (populated by probes and provider API fetches).

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `model` | string | no | - | Model key (`Provider::model_id`). Triggers single-model detail mode. Max 256 chars. An explicitly empty value (`?model=`) returns 400, the same as `/api/metrics` and `/api/audit`. |
| `history` | integer | no | 0 | `0` or `1`. Set to `1` to include probe history (single-model mode). |

**Responses**:
- `200`: Model metadata (context window, pricing, capabilities, etc.) or a collection of all models' metadata.
- `400`: Invalid model key (including an empty `?model=`).
- `404`: Model not found.
- `422`: Validation error (`{"error": "<message>"}`).

**Example**:
```bash
curl "http://localhost:8080/api/model-info?model=DeepSeek::deepseek-v4-flash"
```

---

## Notifications

### GET /api/notifications

Get notification config and in-app history. Server-side config is returned in a stripped form (only `app_name`, `enabled`, and `in_app` settings) to prevent information leakage.

Rate-limited per IP on the shared client-id lookup budget (`notifications.rate_limits.validate_per_minute`), which `/api/push/validate` consumes too: alternating between history polling and a subscription check draws from one per-IP allowance instead of two. Exceeding it returns 429 `{"error": "Rate limited"}`.

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `since` | string | no | - | ISO 8601 datetime string - only return notifications after this instant. The value is parsed to an aware UTC instant, so every offset spelling of one instant (`Z`, `+00:00`, `+05:00`, `-05:00`) selects the same entries. |
| `client_id` | string | no | - | Client identifier. Scopes history to notifications after the client's subscription `created_at`. Max 64 chars. |

**Responses**:
- `200`: Config + history array.
- `400`: Invalid `client_id` or `since` parameter.
- `422`: Validation error (`{"error": "<message>"}`).
- `429`: Rate limited (`{"error": "Rate limited"}`).

**Example**:
```bash
curl "http://localhost:8080/api/notifications"
```
```json
{
  "app_name": "ModelWatcher",
  "enabled": true,
  "in_app": {"enabled": true, "toast_duration_ms": 5000, "history_size": 50},
  "history": [
    {
      "id": "n1",
      "timestamp": "2026-08-01T00:55:25.588438+00:00",
      "model_key": "DeepSeek::deepseek-v4-flash",
      "event_type": "offline",
      "message": "DeepSeek - DeepSeek V4 Flash - Offline",
      "body": "Before: Online → Current: Offline. HTTP 503: Service unavailable",
      "prev_status": "online",
      "new_status": "error",
      "error": "HTTP 503: Service unavailable"
    }
  ]
}
```

### GET /api/vapid-key

Get the VAPID public key for web push subscriptions.

**Responses**:
- `200`: `{"public_key": "<base64url>"}`
- `503`: Push not available (web push not installed/configured).

**Example**:
```bash
curl http://localhost:8080/api/vapid-key
```
```json
{"public_key": "BG93qK9Rzmts84-mGuIC1gmLo1d4So_GDZO-6aAv3JAcQYpqC3e9yVmNgPqp190t4qny5wIqQr8fHUQUzPmb2Lk"}
```

### POST /api/push/subscribe

Subscribe to web push notifications. Rate-limited (default 20/min per IP). Returns 409 if the endpoint is already registered to a different `client_id` (unless the stored key material still matches, which reclaims it).

This route upserts exactly one endpoint. It never deletes another row: a refreshed subscription (`pushsubscriptionchange`) carries new keys that cannot prove ownership of the old one, so the stale row is removed later by delivery failure (410/404/403/401) or by the retention purge. `keys.auth` and `keys.p256dh` are validated and stored in canonical base64url form (padding is normalized away), so both spellings of the same key identify the same subscription.

**Storage bounds** (`notifications.push` in `app.yaml`): a client keeps at most `max_per_client` rows (least-recently-active are trimmed in the same transaction), and the table holds at most `max_total` rows. When the table is full, rows inactive for `retention_days` are evicted first; if it is still full the request is rejected with 503 rather than evicting a recently active subscriber.

**Request body** - `PushSubscribeBody`:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `endpoint` | string | yes | Push endpoint URL from `PushSubscription` |
| `keys.p256dh` | string | yes | P-256 public key (base64url, 65 bytes, validated on the P-256 curve) |
| `keys.auth` | string | yes | Auth secret (base64url, 16 bytes) |
| `client_id` | string | yes | Client identifier (from localStorage) |
| `prefs` | object\|null | no | Notification preferences dict (validated server-side via `sanitize_prefs`, max 32 KB serialized) |

**Responses**:
- `200`: Subscribed/updated.
- `400`: Invalid endpoint, keys, or client_id.
- `409`: Endpoint already registered to another client.
- `429`: Rate limited.
- `422`: Validation error (including prefs over 32 KB).
- `500`: Failed to save subscription.
- `503`: Push not available, or the subscription table is at `max_total` with every row still active.

**Example**:
```bash
curl -X POST http://localhost:8080/api/push/subscribe \
  -H "Content-Type: application/json" \
  -d '{
    "endpoint": "https://fcm.googleapis.com/fcm/send/...",
    "keys": {"p256dh": "...", "auth": "..."},
    "client_id": "c_a1b2c3d4",
    "prefs": {"enabled": true, "offline": true}
  }'
```

### DELETE /api/push/subscribe

Unsubscribe from web push. Without `client_id` the endpoint URL itself is the bearer secret. With `client_id` the request must also carry the `auth` secret of a subscription the caller owns, so a guessed 32-bit `client_id` cannot silently mute a subscriber. Rate-limited with the subscribe bucket. Returns a constant `{"ok": true}` for every well-formed success, wrong-auth, and unknown-subscription case, so it cannot be used as an existence oracle.

**Request body** - `PushUnsubscribeBody`:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `endpoint` | string\|null | no | Push endpoint URL to remove |
| `client_id` | string\|null | no | Client identifier - if present, removes the subscriptions this `auth` proves ownership of |
| `auth` | string\|null | with `client_id` | Subscription auth secret (base64url, 16 bytes, canonicalized) - ownership proof |

**Responses**:
- `200`: `{"ok": true}` (always, when the request is well-formed).
- `400`: Missing both `endpoint` and `client_id`, or invalid `auth` with `client_id`.
- `429`: Rate limited.
- `422`: Validation error.

**Example**:
```bash
curl -X DELETE http://localhost:8080/api/push/subscribe \
  -H "Content-Type: application/json" \
  -d '{"client_id": "c_1a2b3c4d", "auth": "q1w2e3r4t5y6u7i8o9p0"}'
```

### PUT /api/push/preferences

Update notification preferences. Rate-limited (12/min per IP).

With `client_id`, the request must also carry the subscription's `auth` secret:
a guessed client_id alone cannot update (or mute) another client's
subscriptions. Tabs of the same browser share both values, so cross-tab sync
keeps working. Every success, wrong-auth, and unknown-subscription case returns
the same `{"ok": true}` body; the route is not an existence oracle.

**Request body** - `PushUpdatePrefsBody`:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `prefs` | object | yes | Notification preferences (validated server-side via `sanitize_prefs`, max 32 KB serialized) |
| `client_id` | string\|null | no | Client identifier - if present, updates the subscriptions this `auth` proves ownership of |
| `auth` | string\|null | with `client_id` | Subscription auth secret (base64url, 16 bytes) - ownership proof, canonicalized before comparison |
| `endpoint` | string\|null | no | Push endpoint URL (used if `client_id` is absent) |

**Responses**:
- `200`: `{"ok": true}` - constant on success, wrong `auth`, and unknown subscription.
- `400`: Missing or invalid `auth` with `client_id`, or neither `endpoint` nor `client_id` supplied. Preference values are clamped or dropped by `sanitize_prefs`, never rejected; a non-object `prefs` payload is rejected by `PushUpdatePrefsBody` with 422.
- `429`: Rate limited.
- `422`: Validation error.

**Example**:
```bash
curl -X PUT http://localhost:8080/api/push/preferences \
  -H "Content-Type: application/json" \
  -d '{"client_id": "c_1a2b3c4d", "auth": "q1w2e3r4t5y6u7i8o9p0", "prefs": {"enabled": true, "offline": true, "degraded_tps_tier": 2}}'
```

### POST /api/push/test

Send a test push notification. Rate-limited (6/min global).

**Request body** - `PushTestBody`:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `endpoint` | string | yes | Push endpoint URL to send the test to |

**Responses**:
- `200`: Test sent.
- `400`: No matching push subscription.
- `429`: Rate limited.
- `502`: Push delivery failed.
- `503`: Push not available.
- `422`: Validation error.

**Example**:
```bash
curl -X POST http://localhost:8080/api/push/test \
  -H "Content-Type: application/json" \
  -d '{"endpoint": "https://fcm.googleapis.com/fcm/send/..."}'
```

### GET /api/push/validate

Check whether this client still has a push subscription. Validates by `client_id` alone: a push endpoint URL is a bearer capability (anyone holding it can have messages delivered to that browser), so it is never accepted or read by this route. Returns `{"valid": false}` without `client_id` (blocks enumeration). Shares the per-IP client-id lookup budget with `/api/notifications` (`notifications.rate_limits.validate_per_minute`), so mixed traffic cannot double the ceiling.

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `client_id` | string | no | `""` | Client identifier (generated by the frontend, stored in localStorage). Max 64 chars. |

**Responses**:
- `200`: `{"valid": true\|false}` - `true` iff at least one subscription row exists for `client_id`.
- `429`: Rate limited.
- `422`: Validation error.

**Example**:
```bash
curl "http://localhost:8080/api/push/validate?client_id=c_a1b2c3d4"
```
```json
{"valid": true}
```

---

## Health

### GET /health

Readiness probe. Returns only `{"status": "healthy" | "degraded"}` - server-side details are stripped to prevent information leakage. Healthy requires the scheduler to be alive, at least one model to exist, and at least one model to be online or degraded. Because a provider outage makes this return 503, it is not a suitable container restart trigger.

**Responses**:
- `200`: `{"status": "healthy"}` - scheduler alive, models exist, at least one online or degraded.
- `503`: Service degraded or unhealthy.

**Example**:
```bash
curl http://localhost:8080/health
```
```json
{"status": "healthy"}
```

### GET /livez

Liveness probe. Returns `200 {"status": "alive"}` while the process is serving requests, and `503 {"status": "shutting_down"}` once shutdown has begun. It never depends on provider or scheduler state, so an orchestrator restarts a wedged process without restarting healthy containers during an upstream outage. This is what the Docker `HEALTHCHECK` probes.

**Responses**:
- `200`: `{"status": "alive"}`.
- `503`: `{"status": "shutting_down"}`.

**Example**:
```bash
curl http://localhost:8080/livez
```
```json
{"status": "alive"}
```

---

## WebSocket

In addition to the REST API, a WebSocket endpoint is available at `/ws` for real-time push updates. See [WebSocket message types](ARCHITECTURE.md#websocket-message-types) for the full table of message types and their payload fields.
