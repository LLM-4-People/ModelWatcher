# REST API reference

ModelWatcher exposes 16 REST endpoints across 7 tags. Interactive documentation is available at runtime:

- **Swagger UI**: `/api/docs`
- **ReDoc**: `/api/redoc`
- **OpenAPI JSON**: `/api/openapi.json`

`/api/docs` and `/api/redoc` are the only pages that execute third-party code, so the app renders them itself through FastAPI's HTML builders with explicit pinned URLs instead of FastAPI's stock routes: each carries a docs-scoped CSP (the per-request `script-src` nonce plus exactly the one CDN origin the pinned assets come from), pins its assets by exact version (`swagger-ui-dist` 5.36.0, `redoc` 2.5.4), loads the self-hosted `icon-32.png` favicon, and omits Google Fonts. ReDoc alone is granted `worker-src 'self' blob:` because it builds its search index in a worker from its own bundle; the Swagger OAuth2 redirect page (`/docs/oauth2-redirect`) shares the docs policy. `/api/openapi.json` is unchanged: the same generated document, served as JSON, with no CSP because it is not an HTML surface.

## Conventions

- **Base URL**: The host and port the server is bound to (e.g. `http://localhost:8080`).
- **Content type**: All request and response bodies are `application/json`.
- **Error format**: All errors return `{"error": "<message>"}` - including 422 validation errors, 404s, and the static/rewritten-JS file misses (which answer `{"error": "Not Found"}`). No `{"detail": [...]}` format is used anywhere. A 422 message names the failing field path (`Invalid keys.p256dh: <message>`, built by `main._validation_detail()`), while a body-level failure reads `Invalid request body: <message>`; a malformed-JSON byte offset is never presented as a field name, so no 422 message begins `Invalid <digit>`. The served OpenAPI document declares that same object (the `ErrorResponse` component, `{"error": string}`) for every operation's 422, so generated clients parse the real shape. A body that FastAPI's own parser cannot decode at all (for example a 5000-digit integer, which CPython's int-digit limit rejects inside `json.loads`) is FastAPI's generic **400** `{"error": "There was an error parsing the body"}` in the same shared shape, not a 422 and not a 500; a syntactically malformed JSON document (`{`, `[]`, a scalar root) stays a **422** because the parser produced no instance for the schema to reject. Schema violations are always 422.
- **Rate limiting**: Several endpoints are rate-limited (configured in `app.yaml` under `notifications.rate_limits`; the values are required config, not loader defaults, and the shipped example is the only place they are stated). Each endpoint description names its bucket key; a limited response returns HTTP 429 with the same `{"error": "<message>"}` body.
- **Conditional GETs**: Every ETag-bearing response (the ETag-cached `/api/*` reads, the built `/frontend/tailwind.min.css` bundle, the rewritten `/frontend/js/*.js` modules, and the files served by the static mount) accepts `If-None-Match`. Comparison is the RFC 9110 weak comparison: `W/"..."` matches `"..."`, a comma-separated list is accepted (a comma inside a quoted tag is not a separator), `*` matches the current representation, and repeated `If-None-Match` field lines are combined. A match returns `304` with the same `ETag`, `Vary: Accept-Encoding`, and `Cache-Control` as the `200` it replaces, and an empty body. The 304 carries **no** `Content-Type`, `Content-Length`, or `Content-Encoding` from any path - the API, the rewritten-JS route, or the static mount - while a `200` keeps its media type; RFC 9110 §15.4.5 says a 304 should not generate representation metadata, so all three paths answer one 304 shape.
- **Conditional GETs behind a proxy**: the comparison above is the app's contract, but the nginx deployment documented in [DEPLOYMENT.md](DEPLOYMENT.md#nginx-reverse-proxy) is stricter than the app. nginx answers a request carrying two `If-None-Match` field lines with `400` before it is proxied, and its response adds a second `Vary` token beside the app's `Vary: Accept-Encoding`. A client that has several tags to offer should therefore send one comma-separated `If-None-Match` field line, which both the app and nginx accept, and a cache should read `Vary` as a comma-separated set rather than a single token.
- **HEAD**: Every `GET` resource also answers `HEAD` by running the same handler: the status and every response header (`ETag`, `Vary`, `Cache-Control`, `Content-Type`, `Content-Length`) match the `GET`, and the body is empty. A conditional `HEAD` with `If-None-Match` returns the same `304` as `GET`. A `405` lists **every** method the path serves in `Allow`, sorted, not only the first route that matched — for example `DELETE, POST` for `/api/push/subscribe`, `PUT` for `/api/push/preferences`, and `GET, HEAD` for `/api/config` or a static file.
- **Server timing**: Every `/api/*` response carries one `Server-Timing: app;dur=<ms>` header (one decimal place). It is measured from the request entering the middleware stack to the handler emitting `http.response.start`, so it covers the handler and its database work but never the socket write or the client's read; the body may still be streaming when the header is fixed. A `200`, a conditional `304`, a `HEAD`, and an API error response all carry it, and an existing value is replaced rather than duplicated. It is never added to `/`, `/sw.js`, or any `/frontend/*` asset, whose headers describe the cached entity rather than this process's response time; an unhandled 500 built outside the user middleware stack is not timed. `middleware.ServerTimingMiddleware` is the one owner.

### Transport limits

These limits are enforced by middleware for every route before the handler runs, so they are not repeated in each operation's response list.

- **Request body cap**: `1,048,576` bytes (1 MiB), inclusive. A body of exactly `1,048,576` bytes reaches the handler and is validated normally; `1,048,577` bytes or more returns `413` with `{"error": "Request body too large"}`. A truthful `Content-Length` over the cap is refused from the headers, before the body is used. Before sending the `413`, the middleware drains a bounded prefix so an ordinary over-cap request reaches end-of-body and `Connection: close` sends a clean FIN instead of resetting the connection: at most `MAX_REQUEST_BODY_BYTES + 64 KiB` (or the declared length when smaller), with one fixed 250 ms deadline. An `Expect: 100-continue` request is not drained at all, because a conforming client has not sent the body yet. A streamed chunked body is counted and refused at cap+1; when more body is still in flight the same bounded drain applies. Both 413 paths close. A body larger than the drain budget, or still arriving at the 250 ms deadline, keeps unread bytes and the close may reset the connection exactly as before; that far-over-cap case is best-effort, and the `413` remains the answer.
- **Ambiguous framing is a 400 before the body is used**: the app's middleware refuses a request carrying both `Content-Length` and `Transfer-Encoding`, duplicate/comma-listed `Content-Length` values that disagree, or any transfer coding other than a single `chunked` with `400` (`{"error": "The request has ambiguous or conflicting framing headers"}` or `{"error": "Only a single chunked transfer coding is supported"}`) and `Connection: close`. The pair is the classic CL.TE request-smuggling primitive, so it is rejected before any byte is parsed or forwarded. Conflicting duplicate/comma-listed lengths and an unsupported transfer coding are answered without reading the body. On the direct ASGI/h11 path the CL+TE branch first drains a bounded prefix (the same `MAX_REQUEST_BODY_BYTES + 64 KiB` / 250 ms budget, skipped for `Expect: 100-continue`) only so the JSON `400` survives the close; those bytes are discarded, never parsed. A normal under-cap `Content-Length` or single-`chunked` request keeps keep-alive; a forwarded response never carries `Connection: close`. **Which tier answers depends on the parser in front of the app.** The shipped Docker deployment runs uvicorn's httptools parser: it rejects conflicting/duplicate `Content-Length` lines and any transfer coding that does not end in a single `chunked` with its own plain-text `400 Invalid HTTP request received.` and a close before the app reads anything - that includes CL+TE, so the shipped path never reaches the app's JSON 400 for that cause. Identical duplicate/comma-listed lengths are accepted by h11's framing and reach the app, while httptools rejects the duplicate header itself. A transfer-coding list that ends in `chunked` but carries an extra coding (for example `gzip, chunked`) is forwarded, and the app answers its JSON `400 Only a single chunked transfer coding is supported`. nginx in front answers `400` and closes for a conflicting `Content-Length` and `501` for a non-chunked transfer coding. The app's JSON `400` for CL+TE is what a direct ASGI/h11 (`TestClient`) caller sees: h11 forwards that one cause to the app after the bounded drain above, while it rejects conflicting `Content-Length` and unsupported transfer codings itself with the same plain-text `400`. The `413` over-cap drain above is the one path both parsers forward, and it stays best-effort: a body over the drain budget keeps unread bytes, so the close may reset the connection.
- **Connection cap**: while `server.max_connections` HTTP connections are in flight, every route except `/livez` returns `503` with `{"error": "Server overloaded - too many concurrent connections"}`. **This cap counts parsed requests only.** uvicorn buffers request headers — including an incomplete header — before the ASGI app runs, so a pre-header socket sits outside `server.max_connections` and every other application limit. The shipped deployment therefore requires the loopback-only publish and the header-bounding front proxy documented in [Deployment](DEPLOYMENT.md) (`large_client_header_buffers 4 8k`, `client_header_timeout 60s`); h11's 16 KiB incomplete-event bound does not replace that aggregate bound.
- **Liveness exemption**: `/livez` is the only path exempt from the connection cap, so a saturated process can still prove it is alive. Readiness (`/health`) stays gated.

## Table of contents

- [Conventions](#conventions) - Error format, rate limiting, content type, transport limits
  - [Transport limits](#transport-limits) - Request body cap, ambiguous-framing 400s, connection cap, and the `/livez` exemption
- [Metrics](#metrics) - Model status, scores, chart data, history
  - [GET /api/metrics](#get-apimetrics) - Model metrics, chart data, and history
- [Providers](#providers) - Provider and model registry
  - [GET /api/providers](#get-apiproviders) - Provider and model registry listings
- [Config](#config) - Runtime configuration, deploy version, client errors
  - [GET /api/config](#get-apiconfig) - Runtime configuration (thresholds, labels, intervals)
  - [GET /api/deploy-version](#get-apideploy-version) - Deployment version (an opaque numeric stamp, not a hash)
  - [POST /api/client-error](#post-apiclient-error) - Client-side error reporting
- [Audit](#audit) - SynBad audit test results
  - [GET /api/audit](#get-apiaudit) - Audit test results
- [Model info](#model-info) - Model capability and metadata
  - [GET /api/model-info](#get-apimodel-info) - Model capability and metadata
- [Notifications](#notifications) - Push subscriptions, preferences, history
  - [Push request validation](#push-request-validation) - Shared 400 causes for push request bodies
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

- **Collection mode** (no `model` param): Returns all model metrics. Every collection body also carries the `_snapshot_ts` envelope sibling (the server's build time) beside `providers`; the client orders a poll against a live WS event by that stamp and the event's `_ts_epoch`, never by the browser clock or a measurement epoch. ETag-cached, rebuilt from `model_cache` when dirty. Filtered responses (`providers`/`detail_providers`) are cached per filter shape and dropped when the cache version changes; a filtered body is stored only at the generation it was built at - the route reads `(version, dirty)` as one locked pair (`http_cache.read_generation()`) and files the body only while `http_cache.generation_is()` still agrees - so a write that lands while the body is being filtered leaves that one response uncached instead of pinning a pre-write body under the newer version. Any filter that covers every provider (`providers=<all>` with or without `card_buckets`, or `detail_providers=<all>`) reuses the matching cached full/stripped body instead of storing a duplicate. One rebuild produces both cached representations: the **stripped** default poll body and its gzip coding are built eagerly, while the **full** body's gzip coding is filled lazily by the first `card_buckets=1` client that accepts gzip (the default poll never serves it, so compressing it on every rebuild bought nothing). Both codings are served with `Content-Encoding: gzip` and `Vary: Accept-Encoding` to clients that accept gzip; the ETag is the same for both gzip and identity, and 304 responses carry no body. `accepts_gzip()` in `backend/http_utils.py` is the one q-value parser, so `Accept-Encoding: gzip;q=0` is treated as a refusal by both this path and the compression middleware, and every 200 (identity or gzip) and every 304 carries `Vary: Accept-Encoding`.
- **Single-model mode** (`model` param): Returns per-model data. `type` param selects between card chart data, modal chart data, or history rows.

| Parameter | Type | Required | Default | Enum | Description |
|-----------|------|----------|---------|------|-------------|
| `model` | string | no | - | - | Model key (`Provider::model_id`). Triggers single-model mode. Max 256 chars. |
| `type` | string | no | none (collection mode) | `card`, `modal`, `history` | Response type; requires `model`. Without `model`, omitting `type` selects collection mode and supplying any `type` is a 400. Defaults to `card` only when the parameter is absent: an explicitly empty `type=` is outside the enum and returns 400 `Invalid type` in both modes. |
| `since` | number | no | - | - | Unix epoch (float) - only results at or after this timestamp. Single-model mode only: supplying it without `model` returns 400 `since parameter requires model parameter`. Non-numeric, negative, or non-finite values return 422 (FastAPI is the only parser). |
| `until` | number | no | - | - | Unix epoch (float) - only results at or before this timestamp (the bound is inclusive). Single-model mode only: without `model` returns 400 `until parameter requires model parameter`. Non-numeric, negative, or non-finite values return 422. |
| `before` | number | no | - | - | Unix epoch (float) - history pagination cursor: rows that follow this position in the active sort direction (older for a descending time sort such as `-time`, newer for an ascending `time`). Single-model mode only: without `model` returns 400 `before parameter requires model parameter`. Non-numeric, negative, or non-finite values return 422. |
| `before_id` | integer | no | - | >= 1 | Row id of the last row on the previous history page (its `row_id`), used with `before` so rows sharing a timestamp never skip or repeat. Pagination requires a time-ordered `sort`; any other sort with a cursor returns 400. Values below 1 return 422. Single-model mode only: without `model` returns 400 `before_id parameter requires model parameter`. |
| `buckets` | integer | no | 20 | 1-500 | Number of chart buckets for `card`/`modal` types. Values outside 1-500 return 422; without `model` returns 400 `buckets parameter requires model parameter`. |
| `test_type` | string | no | `benchmark` | `benchmark`, `health` | Filter chart/history data by test type. `type=card` supports `benchmark` only; `modal` and `history` accept both (the modal Health tab reads health history). Single-model mode only: without `model` returns 400 `test_type parameter requires model parameter`. |
| `view` | string | no | `speed` | `speed`, `consistency`, `scores`, `health` | Chart view for `card`/`modal` types. Card charts support only `speed`, `consistency`, and `scores`; `health` is modal-only and requires `test_type=health` (otherwise 400). Single-model mode only: without `model` returns 400 `view parameter requires model parameter`. |
| `providers` | string | no | - | - | Comma-separated provider names to filter collection-mode results. Max 512 chars (422 above). Tokens are trimmed and empty tokens ignored; an empty filter selects all providers. |
| `detail_providers` | string | no | - | - | Comma-separated provider names for per-model detail filtering (collection mode). Max 512 chars: a longer value returns 400 `Invalid detail_providers`. Tokens are trimmed and empty tokens ignored; an explicitly empty value means summaries only (no per-model data). |
| `card_buckets` | string | no | - | `1` | Set to `1` to include pre-computed card chart buckets in collection-mode response. `1` is the only accepted value; `2`, `true`, `01`, an empty value, or any other value returns 400 `Invalid card_buckets` (the enum is enforced, not just published). |
| `limit` | integer | no | 50 | 1-5000 | Maximum history rows to return (`type=history` only). Values outside 1-5000 return 422; a value above `metrics.history_query_limit` is silently clamped to it, and `has_more` in the response reports that more rows remain (the same clamp `/api/audit` applies). Single-model mode only: without `model` returns 400 `limit parameter requires model parameter`. |
| `sort` | string | no | - | - | Comma-separated sort keys for `type=history`. The accepted set is generated from `db.sort_keys()` and published in this endpoint's OpenAPI `sort` parameter description; it is not repeated here. Prefix with `-` for descending. Single-model mode only: without `model` returns 400 `sort parameter requires model parameter`. |

**Responses**:
- `200`: Collection mode returns per-model objects keyed by model key plus the `providers` and `_snapshot_ts` envelope siblings (see below); single-model mode returns a single model object or history array. The collection-only parameters (`providers`, `detail_providers`, `card_buckets`) are accepted and ignored in single-model mode.
- `400`: Invalid parameter. The handler can return exactly these causes (`routes.METRICS_PARAM_ERRORS` is the code-side owner):
  - `Invalid type` - `type` is not `card`, `modal`, or `history`.
  - `type parameter requires model parameter` - `type` was supplied without `model`.
  - `<name> parameter requires model parameter` - `<name>` is one of `since`, `until`, `before`, `before_id`, `buckets`, `limit`, `sort`, `view`, `test_type`, supplied without `model`. Presence is the test, not the value, so an explicitly default value is still an error.
  - `Invalid test_type`, `Invalid view`, `Invalid sort` - a value outside the documented vocabulary.
  - `Invalid time range` - `since` is later than `until`.
  - `Invalid card_buckets` - `card_buckets` is present with any value other than `1`.
  - `Invalid detail_providers` - longer than 512 characters.
  - `Invalid model` - an empty `model`. A value longer than the declared 256-character `Query` bound is a 422 (`Invalid model: String should have at most 256 characters`), and an unknown key is the documented 404 below. A NUL/control-character key follows the unknown-model answer (404 `Model not found`).
  - `Pagination requires a time sort` - a `before` cursor, or a `before_id` paired with `before`, was supplied with a `sort` that is not the timeline order (`time` or `-time`); the cursor compares a `(ts_epoch, id)` tuple the SQL predicate would not reproduce.
  - `Pagination requires before with before_id` - `before_id` was supplied without `before`.
  - `card charts are benchmark-only; use type=modal for health` - `type=card` with `test_type=health` or `view=health`.
  - `view=health requires test_type=health` - the health view over a benchmark series.
  - `Time range too large (limit 250,000 rows); choose a narrower time range` - a single-model chart or history window would aggregate more rows than the server's hard read ceiling (`state.MAX_WINDOW_ROWS`, a fixed safety bound, not a config key). The limit counts the records one window may aggregate: it is checked on the RAM-covered chart path before any bucketing, and on the cold path before any stored chunk is decoded. It applies wherever no direction-aware page budget bounds the read: a chart's Max (or any wide) range, and a history `sort` outside the timeline order (`time`/`-time`, which is the only order that has a page budget). A timeline-sorted history page keeps its direction-aware page budget instead. Pick a narrower time range.
- `404`: Model not found (single-model mode: the key is well-formed but absent from the registry).
- `422`: Validation error (`{"error": "<message>"}`). Numeric query parameters are parsed only by FastAPI, so a malformed number, a negative/NaN one, or an out-of-range `buckets`/`limit`/`before_id` is a 422 before the handler's 400 rules run.
- `503`: Too many whole-window reads in progress. A read whose resolved window is not covered by `recent_history` (any chart detail, `card` or `modal`, so an explicit old `since` counts), the SQL-only `health` view, or a `history` page whose `sort` is outside the timeline order waited up to the server's fixed admission bound for one of its whole-window read slots and none became free. The body is `{"error": "Too many whole-window reads in progress; retry shortly"}` (`state.WINDOW_READ_BUSY_ERROR`); retry shortly. A RAM-covered chart of either detail and a timeline-sorted history page (`sort=time`/`-time`) are not admitted through this gate: their reads are bounded by the in-memory window itself (including its cross-type overlay) or, for a timeline page, by a direction-aware page budget, rather than by the whole-window row budget.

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
  },
  "_snapshot_ts": 1785545900.123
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
| `card_buckets` | object | Present only with `card_buckets=1` and never for an archived model: the builder gates it on `include_card_buckets and not is_archived`, so an archived entry has no card sparkline payload and its card renders the four em dashes. Pre-computed card charts keyed `shared` plus one key per card view: `speed`, `consistency`, `scores`. `shared` carries `ts`, `available_rate`, `degraded_rate`, `count`, `failure_count`, `degraded_count` once for every view; each view array carries that view's metrics. `health` is not emitted (card charts are benchmark-only). |

**`trends` shape**: each score key is an object `{"direction","change","unit","data_points"}`. `direction` is `improving`, `degrading`, or `stable`. `change` is a **signed** delta for the direction-bearing score trends: positive means improving, negative means degrading, whatever the metric's unit (so a rising TTFT is negative). `reliability_score` is the exception: its `change` is the magnitude of the signed delta, and its direction is classified from that same signed value against the configured trend threshold before the magnitude is published. `data_points` is the sample count in the recent window. `since_ts` (Unix epoch, number) may also be present; it marks the start of the trend window and is not a trend object. Only `consistency_score`, `speed_score`, and `reliability_score` are shipped. The same shape and the same `data_points` unit apply at provider level: the aggregate's `data_points` is the **sum of the contributing models' trend windows** (two models with 18 samples each → 36), while the provider's own `total` remains the model count. Provider aggregation keeps the sign for `consistency_score`/`speed_score`: it reports the median of the signed deltas. At both levels the unrounded delta/median is only the input: `_publish_trend_change()` rounds it once to the metric's published precision and classifies that same published value. For the signed score trends that makes `stable` exactly the published magnitude below the threshold, and a value that rounds onto `5.0` reads improving/degrading rather than `stable`. Model and provider use that same helper. `reliability_score` reports the mean magnitude with the majority direction; the same published-value check can turn that mean `stable`, and a genuine tie between improving and degrading models also reads `stable` at the mean distance. A zero change therefore reads `stable`, never "degrading, change 0".

**`_snapshot_ts` sibling**: the server time (Unix epoch, float) at which this body was built, taken before any entry is read so a payload can never claim to be newer than the state it describes. It is a transport ordering fact, not a model entry, and never appears in a cached first paint (`utils.stripEphemeral()` drops it). A WebSocket event carries the same clock as `_ts_epoch`; the client accepts a stamped server field only when its stamp is at least the displayed model's (or, for `providers`, the envelope-wide) watermark. An unstamped body is still applied for compatibility but cannot advance the watermark.

**`providers` sibling**:

| Field | Type | Notes |
|-------|------|-------|
| `counts` | object | Present on every emitted provider entry: integer `online`, `degraded`, `error`, and `testing` counts. |
| `total` | integer | Number of non-archived models in the provider. A provider with no live (non-archived) model has no entry at all (see below). |
| `scores` | object | Present only when at least one model has scores; medians of the per-model `consistency`, `speed`, `reliability` values. |
| `trends` | object | Present only when at least one model has score trends; same four-key score shape as the per-model `trends` objects (`direction`, `change`, `unit`, `data_points`). `data_points` is the summed sample count behind the aggregate, not the number of models. Unlike the per-model object, `since_ts` is emitted as a sibling field, not inside it. |
| `since_ts` | number | Present only when a trend window start is known. |

A provider with no live (non-archived) models is **omitted from this map**: the `providers` sibling is a live summary by design, so no zero-`total` entry is emitted for it. Its archived models still appear as top-level model entries (with `archived` and `archived_by`), and `/api/providers` remains the full registry - use it to enumerate a provider whose every model is archived.

**Chart bucket shape** (`type=card` and `type=modal`): one aggregation policy for every bucketed path. The plotted centre is the arithmetic mean of the records in the time cell and `band_low`/`band_high` are the observed minimum/maximum, each rounded through `stats.round_bucket_value()` at that metric's own display precision (`stats._DISPLAY_SPEC`, mirrored by `format.js::displayValue`: one decimal for latency, integers for `stall_count`, two for `chunk_token_cv`, with sub-millisecond latency preserved). A record belongs to a cell by integer cell index (`stats._cell_index` is `floor(q + CELL_SNAP)`; `backend/db.py` imports that tolerance for its SQL cell expression), so RAM aggregation and the SQL readers put it in exactly one bucket. Cross-type overlays are read up to the end of the newest plotted cell (capped by a user `until`), so a health TTFT or benchmark failure inside the last cell is included. Every bucket publishes the rates at 3 decimals (`available_rate`/`degraded_rate`) **plus** the exact integer marker counts `failure_count` and `degraded_count` beside them: a 3-decimal ratio cannot carry a count once a cell holds more than 2000 finals (`1/2501` rounds to `1.0`), so the integers own marker derivation and the rate is only a wire value. `count` always means "records in the plotted series". The scores view plots two populations on one grid: its C/S points come from benchmark records, while `reliability_score` covers every final check (benchmark + health) in the same cell. That population is published as `check_count`, `check_failure_count`, and `check_degraded_count`, so R equals the reliability of those counts and `count` keeps its one meaning; R points exist only at cells that carry a benchmark. `reliability_score` is derived from the exact counts before the rate rounding, so the RAM and SQL paths and the range badge agree. When the modal record fetch reaches `metrics.history_query_limit`, the response-level `reliability_score` and its trend are recomputed from `db.query_range_reliability()` exact totals with the same 75/25 `(ts_epoch, id)` split — the cap bounds the plotted benchmark series and C/S, never R's denominator or trend. There is no `band_kind` discriminator and no p10/p90 band.

**Chart `scores` and `trends` are benchmark-backed fields.** Every benchmark-backed view publishes them. The modal `health` view does not: its branch loads no benchmark records for the range (SQL bucketing is the point of it), so it answers `scores: null` and `trends: {}` rather than the card window's values, which describe a different range. `trends` is emitted only on modal responses.

- **Card buckets** are flat. Every bucket has `ts` (mean timestamp), `available_rate`, `degraded_rate`, `count`, `failure_count`, and `degraded_count`. The selected view adds scalar metrics plus their observed band:
  - `speed`: `tps`, `ttft_ms`, and `tps_band_low`/`tps_band_high`, `ttft_ms_band_low`/`ttft_ms_band_high`.
  - `consistency`: `raw_p99_itl_ms`, `chunk_token_ratio` and their `_band_low`/`_band_high` fields.
  - `scores`: `consistency_score`, `speed_score`, `reliability_score` (no band; these are already 0-100 aggregates) plus the `check_count`/`check_failure_count`/`check_degraded_count` triple.
  - `health` is not a card view (card charts are benchmark-only).
- **Modal buckets** nest each metric as `{"avg", "band_low", "band_high"}` for `tps`, `ttft_ms`, `raw_p99_itl_ms`, `chunk_token_ratio`, `stall_count`, and `effective_itl_tail_ratio`; `consistency_score`, `speed_score`, and `reliability_score` are `{"avg"}` (no band). `ts`, `available_rate`, `degraded_rate`, `count`, `failure_count`, and `degraded_count` stay scalar; the scores view adds the same `check_*` integers. The field set is identical whether the range was served from RAM or SQL.
- **Health buckets** (modal health view) carry `ttft_ms` (nested `{"avg", "band_low", "band_high"}`) plus the shared scalar fields, including `degraded_rate`, `failure_count`, and `degraded_count` — a degraded or failed health check is a marker in this view, not a silently dropped row.

**Archived models (single-model shapes)**: an archived key reports `status: "unknown"` and `archived: true` (plus `archived_by` when known) in `type=card`, `type=modal`, and `type=history`, exactly like the collection. In the collection entry an archived model also reports `testing: false`, and its `last_test` is projected by `stats.archived_last_test()`: every numeric measurement is kept (the modal metric grid reads them) while the whole degradation presentation group - `degraded`, `degraded_reason`, and `critical_metrics` - is dropped. No `degraded_source`, `degraded_since`, `tps_degraded_since`, `ttft_degraded_since`, or `health_error` is emitted for it, and no `card_buckets` are emitted (gated on `not is_archived`). The client projection additionally drops `health_error`, `retry_attempt`, and `retry_total` while keeping every numeric field. The WebSocket `result` record is the same `stats.archived_last_test()` shape, so both transports publish one archived record. The history **rows** remain untouched historical measurements; only the envelope carries the projection.

**Example - single-model history**:
```bash
curl "http://localhost:8080/api/metrics?model=DeepSeek::deepseek-v4-flash&type=history&limit=10"
```

**`type=history` response**: `{"provider": string|null, "has_more": boolean, "history": [...]}`. Each row is the stored record and includes `available` (endpoint reachable), `success` (benchmark completed), and `degraded` (performance flagged), alongside `test_type`, `ts_epoch`, `row_id`, and the metric fields. An SSE event over `testing.max_event_bytes`, or a decoded stream over `testing.max_stream_bytes`, is stored as a normal result with `error: "Malformed response"`; this endpoint never turns it into a 4xx. A stream-budget breach before the first token is a `success: false` failure, while a breach mid-stream keeps the partial result with `success: true`, `degraded: true`, and `degraded_reason: "stream_error"`. `status`/`archived`/`archived_by` are added to the envelope only for an archived model. `limit` is validated as 1-5000 and then clamped to `metrics.history_query_limit`, so a larger `limit` returns at most that many rows and sets `has_more: true` when the tail was cut. Continue paging with the composite cursor: send the last row's `ts_epoch` as `before` and its `row_id` as `before_id`. The pair is the only sound cursor: a lone `before_id` without `before`, or a cursor combined with any `sort` other than the timeline order (`time` or `-time`), returns 400.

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

Each model entry carries `id`, `provider`, `model_id`, `name`. Archived models additionally include `archived: true` and `archived_by` when the archive source is known (`"manual"` from a `models.yaml` directive, or `"auto"` from the scheduler's auto-archive).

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

Get runtime configuration. Returns merged config: app name, intervals, audit/probe settings, color thresholds, time ranges, and the canonical label vocabularies. Response is ETag-cached with a 10-second TTL. The cached body and its ETag are read as one tuple, so a response can never pair one build's JSON with another build's validator; the TTL only decides when a new pair is built.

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
  "auto_archive_recheck_seconds": 21600,
  "auto_archive_offline_seconds": 86400,
  "last_run_ago_seconds": 13,
  "next_run_in_seconds": 1,
  "color_thresholds": {"tiers": [...], "uptime": {...}, "tps": {...}},
  "time_ranges": [{"key": "12h", "label": "12h", "seconds": 43200}, ...],
  "time_range_defaults": {"chart": "7d", "chart_mobile": "24h", "history": "3d", "history_mobile": "4h"},
  "event_labels": {"offline": "Offline", "recovered": "Recovered", "...": "..."},
  "metric_labels": {"tps": "TPS", "ttft": "TTFT", "...": "..."},
  "status_labels": {"online": "Online", "degraded": "Degraded", "error": "Offline", "unknown": "Not tested yet"}
}
```

`event_labels`, `metric_labels`, and `status_labels` are the canonical vocabularies owned by `backend/state.py`. `metric_labels` is the sole metric-label vocabulary: card tiles, chart legends/axes, modal detail/raw labels, and history headers all resolve through `format.js` `metricLabel()`; only the structural `Time` and `OK` history headers are frontend-owned. `status_labels` owns the status **words** (`error` prints "Offline", `unknown` prints "Not tested yet"); the frontend's `status.js` maps presentation only (dot, glyph, legend row, count membership, filter chip) and never redefines a word. The frontend reads labels from this response instead of hardcoding its own.

`time_range_defaults` is the resolved initial range for each slot: `chart`/`chart_mobile` (chart range on desktop/mobile) and `history`/`history_mobile` (history-table range on desktop/mobile). Every value is the `key` of an entry in `time_ranges`. The per-entry `default_chart`, `default_chart_mobile`, `default_history`, and `default_history_mobile` flags in `config/app.yaml` are consumed by the backend resolver and are not shipped inside `time_ranges`, so the frontend has exactly one source for its initial ranges.

`auto_archive_recheck_seconds` is the configured cadence (seconds) of the low-frequency health recheck for auto-archived models, or `null` when rechecks are disabled (`auto_archive.recheck_interval: null`). `auto_archive_offline_seconds` is the continuous-offline duration (seconds) after which a model is auto-archived. Both are read from the one runtime-config owner; the UI uses them to describe an archive truthfully rather than inferring one.

### GET /api/deploy-version

Get the deployment version: an opaque **number** (not a hash string or `null`) that changes when the served frontend assets change. The value digests the served asset set: each frontend-tree file's relative path, and each file's modification time, size, and metadata-change time (ctime). The stylesheet `MW_BUILT_CSS_PATH` makes `built_css()` serve is always in the set, even when it lives outside the frontend directory. Adding or deleting a file, a normal edit, an in-place same-size replacement that restores mtime, and a ctime-only metadata change (for example a `chmod`) each move it; an unchanged set returns the same number. Because ctime is part of the identity, a chmod-only change can trigger one extra reload. The frontend polls it every 60s and reloads when the number changes. The wrapper declares a `DeployVersion` response model (`version: float`).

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

Report a client-side error (from `window.onerror` / `unhandledrejection`). Rate-limited per client source (one IPv4 address or one IPv6 /64) by `notifications.rate_limits.client_error_per_minute`.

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
- `400`: Blank (whitespace-only) message, or the parser-level `400` described under [Error format](#conventions).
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
| `limit` | integer | no | 50 | Maximum history rows to return (single-model mode; without `model` it has no history to bound and is ignored). Capped at 5000 by query validation, then clamped to `metrics.history_query_limit`. |
| `since` | number | no | - | Unix epoch (float) - only return results at or after this timestamp. Single-model mode only: supplying it without `model` returns 400 `since parameter requires model parameter`. Non-numeric, negative, or non-finite values return 422. |

**Responses**:
- `200`: Without `model`: all models' latest results. With `model`: `latest` (full suites, from `model_cache`) plus a bounded `history` where each row is stripped of `suites` by `stats.lightweight_audit()`.
- `400`: `Invalid model` (an empty key), or `since parameter requires model parameter` when `since` is supplied without `model` (`routes.AUDIT_PARAM_ERRORS`).
- `422`: Validation error. A `model` longer than the declared 256-character `Query` bound is answered here (`Invalid model: String should have at most 256 characters`), not by the handler's 400.

An unknown key - including a control-character/NUL spelling - is not a 400: it follows the endpoint's documented empty answer (`200 {"latest": null, "history": []}`), exactly like a model with no audit history.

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
- `200`: Model metadata (context window, pricing, capabilities, etc.) or a collection of registered models' metadata. The collection iterates the registry and contains every registered model that has at least one observation (stored metadata, probe evidence, or a `models.yaml` metadata override); a registered model with nothing to report is omitted, and a retained row for a removed model never appears.
- `400`: `Invalid model` (an empty `?model=`).
- `404`: Model not found. The registry is the membership owner: a key absent from `models.yaml` answers 404 even when its durable `model_info` row is retained (`metrics.purge_removed_models: false` keeps that row on purpose), and a registered key with neither stored metadata nor a probe result is also a 404. A retained row for a removed model is never published by either mode.
- `422`: Validation error (`{"error": "<message>"}`). A `model` longer than 256 characters is answered here (`Invalid model: String should have at most 256 characters`), not by the handler's 400.

With `history=1`, each `history` row is a stored probe result. Its `response_meta` is sanitized JSON-scalar shaped (`security.sanitize_json_text`, the same rule the `probe_result` WebSocket broadcast and the stored column use, so the served copy cannot be a second spelling): strings are bounded and stripped of control/format characters, and a non-JSON value, a non-finite float, an integer outside the signed 64-bit range, or a branch nested past the depth bound is published as `null`.

**Probe capability semantics.** A probe run makes three requests (tools, JSON mode, vision) and inspects **every** parsed response in one pass, in that precedence order, for reasoning and prompt-cache evidence. `thinking` and `response_meta.reasoning_field` therefore come from the same detection and cannot disagree: `thinking` is `true` when any response exposes reasoning (a `thinking` or `redacted_thinking` Anthropic content block — the latter is reasoning whose text the provider withheld, and `response_meta.reasoning_field` names the block type — visible text in any field of the shared `streaming.REASONING_FIELDS` vocabulary — `reasoning_content`, `thinking_content`, `reasoning`, in that precedence — or a positive reasoning-token count), `false` only when an inspected response carried the message shape and no reasoning field at all, and `null` when the run produced no inspectable response - never a default `false`. A degenerate Anthropic 200 whose `content` list is empty, blockless, or made of non-dict entries is not inspectable: it leaves thinking, vision, and structured output all `null` and writes no capability, while a genuine `text`/`image`/`tool_use`/`thinking` block still yields the real negative. A reasoning-only vision answer is enough to set both fields. `supports_structured_output` follows one rule: only a **shape rejection** of the JSON-mode request (HTTP `400`/`422`) is a negative capability verdict, while `401`/`403`/`404`/`408`/`429` (and any transport failure) are inconclusive - the field stays `null` and no capability is written to `model_info`, so an account or rate problem can never publish or overwrite `supports_structured_output: false`. Prices in the model metadata are all published in USD per 1M tokens: `pricing.prompt`/`completion`/`input_cache_read`/`internal_reasoning` are quoted per token and rescaled once, while the bare `pricing.input`/`output`/`cached_input` names (and RunInfra's `cached_input_price`) plus every unit-bearing spelling — `pricing.input_per_m`/`output_per_m`/`cached_input_per_m`, `*_per_million_tokens_usd`, `cached_input_price_usd_per_mtok`, and Wafer's cents/microcents paths — are already per million and are published verbatim. Wafer's precise microcents cache price outranks its rounded cents sibling (DeepSeek publishes 800,000 microcents beside 1 cent, and 0.008 is published, not 0.01), and Autoloops prices are read from each `*_modalities[]` pricing entry's sibling `type`/`unit`/`cost_usd` fields. Every price above 10,000 per million is dropped at ingestion as implausible, and same-priority rules resolve by the rule pattern text, never by JSON key order. The payload-level `pricing.unit`/`metadata.pricing.unit` declaration is one observation resolved the same way (both aliases share one priority, so a conflicting payload resolves deterministically), and the winning unit decides whether the winning per-token price rule's ×1,000,000 is undone. A value already stored outside that bound is dropped when `model_info` is loaded and again at the `?model=` detail projection (one warning per model and field, never per request) and nulled in the row by migration v41.

**Example**:
```bash
curl "http://localhost:8080/api/model-info?model=DeepSeek::deepseek-v4-flash"
```

---

## Notifications

### GET /api/notifications

Get notification config and in-app history. Server-side config is returned in a stripped form (only `app_name`, `enabled`, and `in_app` settings) to prevent information leakage.

Rate-limited per client source (one IPv4 address or one IPv6 /64) on the shared client-id lookup budget (`notifications.rate_limits.validate_per_minute`), which `/api/push/validate` consumes too: alternating between history polling and a subscription check draws from one per-source allowance instead of two. Exceeding it returns 429 `{"error": "Rate limited"}`.
Every entry's `id` is an opaque boot-scoped string (`n<boot-id>-<counter>`). Ids are client read-state keys that outlive the process, so the per-boot prefix keeps a restarted server from reusing an id a client already marked read; clients must treat the value as opaque.

`X-Push-Auth` is an optional request header carrying the subscription's `auth` secret. Push authority is **proven**, never elected: only a row matching `(client_id, X-Push-Auth)` supplies the preference filter or the history scope. A guessed `client_id` without the proof governs nothing - history stays unfiltered and unscoped rather than being muted by an attacker's row.

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `since` | string | no | - | ISO 8601 datetime string - only return notifications after this instant. The value is parsed to an aware UTC instant, so every offset spelling of one instant (`Z`, `+00:00`, `+05:00`, `-05:00`) selects the same entries. |
| `client_id` | string | no | - | Client identifier. With the matching subscription secret in `X-Push-Auth`, the newest **proven** row supplies the preference filter and the earliest `created_at` among the proven rows supplies the history scope (`MIN` over proven rows, so a resubscribe with the same auth does not hide earlier history). Without a proof the id supplies neither. `since` with no offset is interpreted as UTC. Max 64 chars. |

**Responses**:
- `200`: Config + history array.
- `400`: One client-id cause from the shared grammar below, or `Invalid 'since' parameter - expected ISO 8601 datetime`.
- `422`: Validation error (`{"error": "<message>"}`).
- `429`: Rate limited (`{"error": "Rate limited"}`).

An unusable `client_id` has exactly one published grammar, owned by `push_service.client_id_error()` and shared with `/api/push/validate`: `Invalid client_id type`, `Missing client_id`, `Null bytes not allowed`, `client_id too long`, and `Invalid client_id characters`. The push adapter's `_validate_client_id_str()` and `notifications.build_notifications_payload()` both call that owner and raise its cause, and `push_service.PUSH_CLIENT_ID_ERRORS` / `push_routes.PUSH_VALIDATE_ERRORS` derive from the one table, so a newline/RLO/TAB cannot be a 200 here and a 400 on the push route. NUL always reports `Null bytes not allowed`. This route declares `max_length=64`, so an over-long value is a 422 before the domain check, and an absent/empty value is allowed (`required=False`); the remaining query-reachable causes are the NUL and unsafe-character ones.

**Example**:
```bash
curl -H "X-Push-Auth: MDEyMzQ1Njc4OWFiY2RlZg" \
  "http://localhost:8080/api/notifications?client_id=c_a1b2c3d4"
```
```json
{
  "app_name": "ModelWatcher",
  "enabled": true,
  "in_app": {"enabled": true, "toast_duration_ms": 5000, "history_size": 50},
  "history": [
    {
      "id": "n6c1f0a2e-1",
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

### Push request validation

Every push endpoint that accepts a body validates each supplied field before choosing a branch, so an invalid field is rejected even when another field would have been usable. A handler `400` is always one of these causes (`push_routes.PUSH_REQUEST_ERRORS` is the code-side owner; the endpoint grammar half is `push_service.PUSH_ENDPOINT_ERRORS`); a body the JSON parser cannot decode at all is FastAPI's generic `400` before the handler runs, as described under [Error format](#conventions):

| Cause | Meaning |
|-------|---------|
| `Invalid endpoint type` | `endpoint` is not a string. |
| `Endpoint too long` | `endpoint` exceeds 2048 characters. |
| `Null bytes not allowed` | `endpoint` or `client_id` contains `\x00`. |
| `Invalid endpoint characters` | `endpoint` contains a control/format/line-separator character. |
| `Invalid endpoint URL` | `endpoint` cannot be parsed as a URL. |
| `Invalid push endpoint origin` | `endpoint` is not `https` or its host is not an allowlisted push service. |
| `Invalid endpoint port` | `endpoint` names a malformed, empty, or out-of-range port. |
| `Invalid endpoint credentials` | `endpoint` carries userinfo (`https://user:pass@host/...`). A push endpoint is a bearer capability; credentials in it would be stored, logged, and replayed. |
| `Invalid client_id type` | `client_id` is not a string. |
| `Missing client_id` | `client_id` was required but empty. |
| `client_id too long` | `client_id` exceeds 64 characters, regardless of what else was supplied. |
| `Invalid client_id characters` | `client_id` contains a control/format/lone-surrogate/line-separator character (Cc/Cf/Cs/Zl/Zp). A lone surrogate would otherwise reach SQLite as an unencodable value. |
| `Missing endpoint` | `endpoint` is an empty string in a `/api/push/subscribe` body. |
| `Missing endpoint and client_id` | neither target was supplied. |
| `No matching push subscription - please re-enable notifications` | `/api/push/test` found no subscription for the endpoint. |
| `Missing <label> key`, `<label> key too long`, `Invalid <label> key encoding`, `Invalid <label> key length` | a `keys.p256dh`/`keys.auth` field failed validation (`<label>` is `p256dh` or `auth`). |
| `Invalid p256dh key - not an uncompressed P-256 point`, `Invalid p256dh key - point not on P-256 curve` | the p256dh point is not a valid P-256 public key. |

`auth`/`p256dh` values are validated and stored in canonical base64url form, so a padded and an unpadded spelling of the same bytes identify the same subscription.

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

Subscribe to web push notifications. Rate-limited per client source (IPv4 address or IPv6 /64) by `notifications.rate_limits.subscribe_per_minute`. Returns 409 if the endpoint is already registered to a different `client_id` (unless the stored key material still matches, which reclaims it).

This route upserts exactly one endpoint. It never deletes a row it cannot prove ownership of: a refreshed subscription (`pushsubscriptionchange`) carries new keys that cannot prove ownership of the old one, so the stale row is removed later by delivery failure (410/404/403/401) or by the retention purge. The bounded per-key trim in the same transaction removes only this key pair's own excess rows. `keys.auth` and `keys.p256dh` are validated and stored in canonical base64url form (padding is normalized away), so both spellings of the same key identify the same subscription.

**Storage bounds** (`notifications.push` in `app.yaml`): each `(client_id, auth)` subscription key pair keeps at most `max_per_client` rows (the least-recently-active of that pair are trimmed in the same transaction); one client source (IPv4 address or IPv6 /64) may hold at most `notifications.push.max_per_source` rows, with a new endpoint from a source at the cap refused `429` before any row is written while an existing endpoint is updated in place; and the table holds at most `max_total` rows, the durable bound. Attribution is in-process because the table has no source column, so a restart resets the per-source counters. When the table is over the cap, rows inactive for `retention_days` are evicted first; if it is still over, a new endpoint is rejected with 503 rather than evicting a recently active subscriber, while an existing endpoint is always admitted and updated in place, even when the table is over a lowered cap.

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
- `400`: A request field failed validation - any cause in [Push request validation](#push-request-validation) (invalid endpoint, keys, or client_id).
- `409`: Endpoint already registered to another client.
- `429`: Rate limited, or the per-source cap (`notifications.push.max_per_source`) refuses a new endpoint with `{"error": "Push subscription limit reached for this network"}`; an existing endpoint is still updated in place.
- `422`: Validation error (including prefs over 32 KB).
- `500`: Failed to save subscription. The durable store refused the write (for example while shutting down or after a failed transaction); the request can be retried.
- `503`: Push not available, or a new subscription cannot be admitted because the table is at `max_total` and no row is old enough to evict. A re-subscribe of an endpoint that already exists is accepted and updated in place even at the cap.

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

Unsubscribe from web push. Without `client_id` the endpoint URL itself is the bearer secret. With `client_id` the request must also carry the `auth` secret of a subscription the caller owns, so a guessed 32-bit `client_id` cannot silently mute a subscriber. Rate-limited with the `notifications.rate_limits.subscribe_per_minute` bucket. Returns a constant `{"ok": true}` for every well-formed success, wrong-auth, and unknown-subscription case, so it cannot be used as an existence oracle.

**Request body** - `PushUnsubscribeBody`:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `endpoint` | string\|null | no | Push endpoint URL to remove |
| `client_id` | string\|null | no | Client identifier - if present, removes the subscriptions this `auth` proves ownership of |
| `auth` | string\|null | with `client_id` | Subscription auth secret (base64url, 16 bytes, canonicalized) - ownership proof |

**Responses**:
- `200`: `{"ok": true}` (always, when the request is well-formed).
- `400`: Missing both `endpoint` and `client_id`, invalid `auth` with `client_id`, or any endpoint/client_id cause in [Push request validation](#push-request-validation) (including `client_id too long`, which is rejected even when a valid `endpoint` is also present).
- `429`: Rate limited.
- `500`: Failed to remove subscription. The durable store refused the write (shutdown or a failed transaction); retryable.
- `422`: Validation error.

**Example**:
```bash
curl -X DELETE http://localhost:8080/api/push/subscribe \
  -H "Content-Type: application/json" \
  -d '{"client_id": "c_1a2b3c4d", "auth": "MDEyMzQ1Njc4OWFiY2RlZg"}'
```

### PUT /api/push/preferences

Update notification preferences. Rate-limited per client source (one IPv4 address or one IPv6 /64) by `notifications.rate_limits.prefs_per_minute`.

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
- `400`: Missing or invalid `auth` with `client_id`, neither `endpoint` nor `client_id` supplied, or any endpoint/client_id cause in [Push request validation](#push-request-validation) - every supplied field is validated, so `client_id too long` is rejected even alongside a valid `endpoint`. Preference values are clamped or dropped by `sanitize_prefs`, never rejected; a non-object `prefs` payload is rejected by `PushUpdatePrefsBody` with 422.
- `429`: Rate limited.
- `422`: Validation error.
- `500`: `{"error": "Failed to update preferences"}` - the subscription store refused the write (the subscribe and unsubscribe routes report their own refusal messages).

**Example**:
```bash
curl -X PUT http://localhost:8080/api/push/preferences \
  -H "Content-Type: application/json" \
  -d '{"client_id": "c_1a2b3c4d", "auth": "MDEyMzQ1Njc4OWFiY2RlZg", "prefs": {"enabled": true, "offline": true, "degraded_tps_tier": 2}}'
```

### POST /api/push/test

Send a test push notification. Rate-limited globally by `notifications.rate_limits.push_test_per_minute`.

**Request body** - `PushTestBody`:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `endpoint` | string | yes | Push endpoint URL to send the test to |

**Responses**:
- `200`: Test sent.
- `400`: `No matching push subscription - please re-enable notifications`, or an endpoint cause in [Push request validation](#push-request-validation).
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

Check whether this client still has a push subscription. Validation requires proof of the subscription: `client_id` plus the subscription's `auth` secret in the `X-Push-Auth` header. A push endpoint URL is a bearer capability (anyone holding it can have messages delivered to that browser), so it is never accepted or read by this route. Returns `{"valid": false}` without `client_id` or without a matching proof (blocks enumeration). Shares the per-client-source client-id lookup budget with `/api/notifications` (`notifications.rate_limits.validate_per_minute`), so mixed traffic cannot double the ceiling.

| Parameter | Type | Required | Default | Description |
|-----------|------|----------|---------|-------------|
| `client_id` | string | no | `""` | Client identifier (generated by the frontend, stored in localStorage). Max 64 chars. |

The optional `X-Push-Auth` request header carries the subscription's `auth` secret. Only a row matching both values answers `true`; an absent, invalid, or non-matching proof is a `200 {"valid": false}`, never a 400, so the route cannot be used as an existence oracle. Validity is a matching row, not how recently it was active.

**Responses**:
- `200`: `{"valid": true\|false}` - `true` iff a subscription row matches both `client_id` and the `X-Push-Auth` proof.
- `400`: The supplied `client_id` failed the shared field checks that the query bound does not already cover: `Null bytes not allowed`, or `Invalid client_id characters` (Cc/Cf/Cs/Zl/Zp) (`push_routes.PUSH_VALIDATE_ERRORS`). A malformed value is rejected before it reaches SQLite instead of answering 500; a missing `client_id` is still `200 {"valid": false}`.
- `429`: Rate limited.
- `422`: Validation error. A `client_id` longer than the declared 64-character bound is rejected here by FastAPI before the handler runs; the `client_id too long` 400 belongs to the JSON-body push routes, whose fields are not query-bounded.

**Example**:
```bash
curl -H "X-Push-Auth: MDEyMzQ1Njc4OWFiY2RlZg" \
  "http://localhost:8080/api/push/validate?client_id=c_a1b2c3d4"
```
```json
{"valid": true}
```

---

## Health

### GET /health

Readiness probe. Returns only `{"status": "healthy" | "degraded"}` - server-side details are stripped to prevent information leakage. Healthy requires the scheduler to be alive, at least one model in the registry, and at least one **live (non-archived)** model in the `online` or `degraded` state. An archived model keeps its cached status so a restore returns to it, but it is excluded from this count even while that cached status is `online`; archiving the last reachable model therefore turns readiness into `503`. Because a provider outage makes this return 503, it is not a suitable container restart trigger.

**Responses**:
- `200`: `{"status": "healthy"}` - scheduler alive, at least one registered model, at least one non-archived model online or degraded.
- `503`: Service degraded or unhealthy.

**Example**:
```bash
curl http://localhost:8080/health
```
```json
{"status": "healthy"}
```

### GET /livez

Liveness probe. Returns `200 {"status": "alive"}` while the process is serving requests, and `503 {"status": "shutting_down"}` once shutdown has begun. It never depends on provider or scheduler state, so an orchestrator restarts a wedged process without restarting healthy containers during an upstream outage. This is what the Docker `HEALTHCHECK` probes, and the browser client's backend-recovery gate asks it too: `/health` readiness can be `503` while every API is serving (a full provider outage), so reachability must never be judged by readiness.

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

The table is the complete server → client vocabulary. Two events are easy to miss because they are not per-model results: `config_updated` fires after every **applied** YAML reload (and also after a reload whose runtime config applied but whose durable registry sync failed, as `{"type": "config_updated", "applied": false, "error": "database sync failed"}`; a document rejected by validation broadcasts nothing), and `archive` (`{"type": "archive", "models": {"<model_key>": "auto"}}`) is emitted once per **persisted** auto-archive batch, so a page that skips the 30 s metrics poll still sees the Archived badge and filter immediately. The same message carries a restore as `{"type": "archive", "models": {"<model_key>": false}}` after an auto-archived model's successful health recheck. A deferred auto-archive announces nothing, and manual archives (`archived: true` in `models.yaml`) still arrive through `config_updated`.
