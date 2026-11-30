# Development guide

This guide covers local setup, project structure, testing, and conventions for contributing to ModelWatcher.

## Table of contents

- [Local setup](#local-setup) - Prerequisites, dependencies, build, run
  - [Prerequisites](#prerequisites) - Python 3.13+, Node.js 22+
  - [Install dependencies](#install-dependencies) - pip + npm
  - [Build Tailwind CSS](#build-tailwind-css) - One-time and watch modes
  - [Run the server](#run-the-server) - uvicorn with --reload
- [Project structure](#project-structure) - Backend, frontend, config, scripts
- [Testing](#testing) - The pytest suite and the CI gates
- [Frontend conventions](#frontend-conventions) - Named exports, ES modules, Tailwind
- [Backend conventions](#backend-conventions) - Package architecture, naming, error handling
- [Observability](#observability) - Backend log path and client error reporting
- [Brand assets](#brand-assets) - Logo, icon, and color references
- [Adding a new provider](#adding-a-new-provider) - Env var, recreate, edit YAML
  - [Anthropic providers](#anthropic-providers) - Triggering the Anthropic streaming path
- [Adding a new test type](#adding-a-new-test-type) - 9-step guide
- [Config hot-reload](#config-hot-reload) - watchfiles, in-place mutation
- [Utility scripts](#utility-scripts) - Import checker, DB scale tester
- [Performance/stress test scripts](#performancestress-test-scripts) - Browser harnesses, budgets, target selection

## Local setup

### Prerequisites

- **Python 3.13+**
- **Node.js 22+** (for Tailwind CSS build and SynBad audit tests)

### Install dependencies

```bash
# Python dependencies (runtime + dev; resolves the declared ranges)
python3 -m pip install -r requirements.txt -r requirements-dev.txt

# Node.js dependencies (Tailwind CSS, SynBad, perf test tools)
npm ci
```

Use `npm install` instead of `npm ci` only when you are intentionally changing dependencies (it updates `package-lock.json`, which is tracked and used by CI and the Docker build).

`requirements.txt` is the human-editable source: it declares compatible ranges (`>=x,<y`), not exact pins. `requirements.lock` is the generated resolution of that file for Python 3.13 on every platform (`--universal`, so markers such as uvloop's Windows exclusion are preserved), with a SHA-256 hash for every artifact. The Docker image installs only the lock with `pip install --require-hashes`, so an image build cannot resolve a different set. `requirements-dev.txt` adds `pytest`, `pytest-timeout`, and `ruff` for local tooling and is not installed in the production image; local development resolves the ranges directly.

After changing `requirements.txt`, regenerate the lock and commit both files:

```bash
python3 scripts/util/regen_requirements_lock.py
```

The helper requires `uv` and runs `uv pip compile --generate-hashes --universal --python-version 3.13 requirements.txt -o requirements.lock`. CI regenerates the lock with the same helper and fails when the committed file differs, then dry-runs a `--require-hashes` install on Linux. Do not edit `requirements.lock` by hand.

Starlette is declared directly as `starlette>=1.10,<2`: `backend/http_utils.py`, `backend/routes.py`, and `backend/main.py` import it directly, and the range must stay compatible with the FastAPI version selected in the lock (FastAPI owns the effective floor).

### Build Tailwind CSS

```bash
npm run build:css    # one-time build → frontend/tailwind.min.css
npm run watch:css    # auto-rebuild on file change (development)
```

Tailwind v4 uses CSS-native configuration (`@theme`, `@source`, `@custom-variant` in `frontend/input.css`). No `tailwind.config.js` is needed. Source paths include `./index.html` and `./js/*.js` so Tailwind scans both HTML and JS modules for class names.

> Tailwind only generates CSS for class names it finds at build time. New classes will not take effect until rebuilt. Dynamic class names (constructed via template literals at runtime) are NOT detected by the scanner - use explicit class maps (see `TIER_TEXT`, `TIER_BG` in `frontend/js/format.js`).

### Run the server

**Option 1: Run locally** (recommended for active development):

```bash
python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8080 --reload --reload-dir backend --loop uvloop
```

Or, set up config files and run directly:

```bash
cp config/app.yaml.example config/app.yaml   # edit for your environment
cp config/models.yaml.example config/models.yaml
python3 -m uvicorn backend.main:app --reload --reload-dir backend
```

**Option 2: Build and run in Docker** (for testing Docker builds or matching production):

```bash
cp compose.modelwatcher.build.yaml compose.modelwatcher.yaml
# Edit .env with your API keys
docker compose -f compose.modelwatcher.yaml up -d --build
docker logs -f modelwatcher
```

The build-based compose mounts the full source tree read-only and enables `--reload` for backend code changes. Config changes in `./config/` are hot-reloaded by `watchfiles` without container restart.

The dashboard is available at `http://localhost:8080`.

## Project structure

```
ModelWatcher/
├── backend/                     # Python backend package (30 functional modules + __init__.py)
│   ├── __init__.py
│   ├── state.py                 # Shared mutable state, paths, constants, logging, canonical labels
│   ├── security.py              # PII-safe error messages, single-line text bounds, stream error extraction
│   ├── prompts.py              # Word banks, random prompt generation
│   ├── websocket.py             # WSManager, WebSocket endpoint
│   ├── batch.py                 # PeriodicBatcher base class
│   ├── gate.py                  # ConcurrencyGate (mutable-limit async counting gate)
│   ├── db.py                    # SQLite persistence (WAL mode, thread-safe writes)
│   ├── db_push.py              # Push subscription persistence (split from db.py)
│   ├── db_probe.py             # Audit/probe result persistence (split from db.py)
│   ├── schemas.py              # Pydantic request body models for OpenAPI
│   ├── validation.py            # Push key validation (P-256 curve check)
│   ├── metrics.py               # model_cache initialization
│   ├── model_info.py            # Provider/HuggingFace model metadata fetch
│   ├── models.py                # Model registry, provider lookup, grouping
│   ├── favicons.py             # Provider favicon extraction and caching
│   ├── config.py                # YAML loading, hot-reload, config watcher, DB-sync/reset-epoch path
│   ├── config_validation.py     # Pure validators for app.yaml/models.yaml/audits.yaml
│   ├── streaming.py            # SSE parsing, streaming tests, metrics computation
│   ├── notifications.py       # Degradation detection, notification construction/dispatch
│   ├── push_service.py        # VAPID lifecycle, push delivery, subscriber filter
│   ├── push_routes.py         # Push HTTP adapter (validation, limits, status codes)
│   ├── http_utils.py           # Transport helpers: responses, ETags, rate limits, client IP
│   ├── stats.py                 # Composite scores, tiers, trends, chart data
│   ├── middleware.py           # Connection/size limit, gzip negotiation, security headers
│   ├── scheduler.py            # Test scheduling (benchmark, health, audit, probe)
│   ├── routes.py               # REST API route handlers, static serving
│   ├── audit.py                 # SynBad-based audit runner
│   ├── probe.py                 # Capability detection probes
│   ├── migrations.py           # SQLite schema migrations
│   └── main.py                  # FastAPI app factory, lifespan, wiring
├── frontend/
│   ├── index.html              # HTML structure + inline CSS (no inline JS)
│   ├── input.css               # Tailwind v4 input
│   ├── js/                      # 22 ES modules (no bundler, no build step)
│   ├── fonts/                   # Self-hosted Inter variable font (CSP font-src 'self')
│   ├── sw.js                    # Service worker (push-only)
│   ├── manifest.json           # PWA manifest
│   ├── icon-*.png, badge-96.png # PWA / push icons (checked by check_brand_assets.py)
│   ├── og-image.jpg            # Open Graph social card (1200x630)
│   └── js/vendor/               # Chart.js + date-fns adapter (local, not CDN)
├── config/                      # 3 YAML config files + .example templates
│   ├── app.yaml.example
│   ├── models.yaml.example
│   └── audits.yaml.example
├── data/                        # SQLite DB, VAPID keys, favicons (gitignored)
├── scripts/
│   ├── tests/                   # Pytest suites (+ conftest.py)
│   └── util/                    # _check_imports.py (CI gate), check_brand_assets.py, scale_test_db.py
├── tests/                       # Performance/stress harness (Node.js)
│   └── lib/                     # Shared harness modules (config, messages, report, profile, stress)
├── requirements.txt             # Python runtime deps
├── requirements-dev.txt         # Python dev deps (adds pytest + ruff)
├── pyproject.toml              # pytest + ruff configuration (single owner)
├── package.json                 # Node deps (Tailwind, SynBad, perf tools)
├── Dockerfile                   # Multi-stage: node CSS builder + python runtime
└── compose.modelwatcher.yaml         # Pre-built image compose config (pulls from ghcr.io)
└── compose.modelwatcher.build.yaml   # Build-based compose config (local development)
```

`docs/ARCHITECTURE.md` is the tracked architecture reference: module boundaries, dependency direction, the SQLite schema, and the request lifecycle. `AGENTS.md` is a deliberately local operator briefing (deployment host paths and the private-remote sync procedure) and is not tracked; read `ARCHITECTURE.md` for anything that must be reviewable.

## Testing

```bash
npm test    # or: python3 -m pytest scripts/tests/ -v
```

The suite lives in `scripts/tests/`; the command above owns the current test count. `conftest.py` holds the shared fixtures. The suite is deterministic: no API keys, no network, and no writes to the production database. `conftest.py` points `MW_DATA_DIR` at a temporary directory, so each run uses an isolated SQLite database, VAPID key pair, and favicon cache. "Unit test" here means isolated, not database-free: `fresh_db` opens a real temporary SQLite database through `db.init()`. `test_api_errors.py` drives the FastAPI app in-process through Starlette's `TestClient`, so error-shape contracts are verified without a running deployment. `test_startup_smoke.py` runs the full startup and shutdown path with tests disabled. `test_structure.py` is the size ratchet: production files may not exceed 900 lines, test files 700, and production Python functions 80, and every current violation is pinned in an exact allowlist so a new violation, growth of an allowed one, or a fixed entry left behind all fail. The 900-line production-file cap covers shipped JavaScript as well (`frontend/js/*.js` modules excluding `vendor/`, plus `frontend/sw.js`); JavaScript function length is not measured, because the ratchet parses Python with `ast` rather than adding a second parser. Set `MW_INTEGRATION_URL` (and use a dedicated integration test file) when you intentionally want to exercise an external instance.

| Test file | What it covers |
|-----------|---------------|
| `test_api_errors.py` | API error responses are uniform (`{"error": "..."}`) across all routes, in-process; client-error endpoint regression |
| `test_audit_process.py` | Audit child-process lifecycle: cancellation reaps the SynBad child, no double reap, result ratio, error boundary |
| `test_brand_assets.py` | Brand assets referenced by `index.html`, `manifest.json`, and `sw.js` exist and match their declared size/format |
| `test_chart_normalization.py` | Runs the Node chart regression suite (`test_chart_normalization.mjs`) inside the pytest gate |
| `test_chart_pipeline.py` | Chart bucketing: bucket existence, origin, bounds, pagination, and the cross-type overlay |
| `test_config_no_defaults.py` | Config has no defaults in code - config is the sole source of truth; also pins the audits fail-fast policy (only a missing file disables auditing) |
| `test_contract_gates.py` | Boundary contracts: import graph, column selection, `request_id` type, log-injection guard, rate-limit pruning, ETag 304, filtered-metrics cache, prefs bounds, audit payload trimming, range memoization |
| `test_css_release.py` | Release gate: the built/served Tailwind bundle defines every utility the frontend uses, and its banner version equals `package-lock.json`'s resolved `tailwindcss` |
| `test_db_integrity.py` | Persistence invariants: transaction boundaries, cancellation-safe writes, close ordering, counter parity, deterministic latest row, atomic migrations, index shape |
| `test_db_split.py` | `db_push` and `db_probe` use the live binding for `db._write_conn` (no stale `None` capture) |
| `test_design_tokens.py` | `frontend/tokens.css` is the only token owner; runtime light/dark values match it and stay WCAG-safe |
| `test_docs_config_contract.py` | Config contracts and doc claims: an enabled audit needs an enabled suite, invalid hot reload exits without partial application, `request_options`/`headers` match the consumer, `reset_epoch` rewrites the loaded override, AGENTS exports, documented defaults, transport list, release-note phrasing, and the `time_ranges` `max` range |
| `test_docs_contract.py` | Documentation figures match the tree: backend/frontend module counts and package listings, suite table coverage, CI job rows and uv pin, deploy health/restart wording, harness target, API trend/`until`/404/400 rows, WebSocket message table, bucket and archive wording, the round-5/6 record, structure ratchet, and `scripts/README.md` |
| `test_error_logging.py` | No silent exception swallows in the backend or the frontend |
| `test_external_bounds.py` | External input bounds and log safety: capped metadata/error bodies, a bounded provider model id, credential-free URL logs, WS-origin sanitisation, the full provider-text bound, relative-import rejection, and the push endpoint's length-before-scan order |
| `test_frontend_api_contract.py` | `/api/config` time-range defaults, no hardcoded range keys, stale-range response guards, history pagination bounds and composite cursor |
| `test_frontend_modules.py` | Frontend module graph and shared ownership: one vendor-failure reporter, no silent catches, one chart normalization, one dialog focus trap |
| `test_frontend_runtime.py` | Executable chart and service-worker failures: poisoned canvas, malformed bucket rows, missing tooltip unit, swallowed resubscribe, unlogged catch |
| `test_frontend_storage.py` | `state.js` is the sole localStorage key owner: frozen spellings, consumer coverage, FOUC bootstrap subset, IndexedDB exception |
| `test_frontend_ui_contract.py` | Browser-only UI guards: stable tooltip/element ids, focus containment and date picker, filter labels/buckets, live history placement, document same-origin/CSP |
| `test_github_sync.py` | The public mirror matches `main`'s tree byte-for-byte, deletions included |
| `test_history_retention.py` | Archived models keep their history through every retention purge (test/audit/probe), a dead `first_ts_epoch` is cleared or repaired, and old/archived data still offers the terminal `max` range |
| `test_http_contract.py` | HTTP edge contracts: 405 carries `Allow`, the shared `providers` filter normaliser, case-insensitive gzip negotiation with one `Vary`, and the built-CSS 404/fresh/stale-warning paths |
| `test_lifecycle.py` | Shutdown invariants: a cancelled flush neither drops nor replays a batch, and a cancelled test leaks no concurrency permit |
| `test_max_tokens_override.py` | `request_options.max_tokens` overrides apply to health, benchmark, and probe requests |
| `test_measurement_parity.py` | Measurement parity: the printed value reclassifies into its own tier, `_cell_index` matches the SQL grid, the cross-type overlay includes the last cell and honours `until`, and the range badge/card line/cell share one exact all-check R scope |
| `test_measurement_units.py` | Measurement semantics: tier boundaries, trend direction, status ownership, token validation, units, and sorting |
| `test_migrations.py` | A fresh database reaches the latest schema version, creates the query indexes, and is idempotent; a recorded index drop is re-asserted when schema creation reintroduces the index; a `write_seq`-less database upgrades on `db.init`, and the unused-index end state survives repeated boots |
| `test_notification_dispatch.py` | Push is dispatched fire-and-forget (a blocked fan-out delays neither `BroadcastBatcher.flush` nor a test's concurrency gates), and a pool rebuild retires the old pool without cancelling live deliveries or queued dispatch work |
| `test_pricing.py` | `extract_model_info()` pricing normalization (per-token, per-million, cents-per-million) and source priority |
| `test_probe_metadata.py` | Probe, audit, favicon, and metadata parsing against injected fakes - no network |
| `test_rate_limits.py` | All rate limits come from config, none hardcoded; 1000-key bound, hot-key survival under a flood, global bucket isolation |
| `test_repo_hygiene.py` | Generated artifacts stay ignored and untracked; tracked-doc set, core-dump patterns, Docker context size budget, CODEOWNERS owners |
| `test_rules.py` | `extract_model_info()` rules: context window, output context, capabilities, thinking, modalities, Ollama suffixes, two real-world fixtures |
| `test_scale_test_db.py` | `scripts/util/scale_test_db.py` resolves the repository root, writes only into its `--data-dir`/`--config-dir`, and runs end to end |
| `test_scheduler_lifecycle.py` | Scheduler-loop liveness: no zero-wait spin on an undispatchable test type, no resurrection of a model removed while queued, startup-only `static_url_prefix`, `concurrent_models` validation |
| `test_schemas.py` | Pydantic body models match handler field expectations (no drift) |
| `test_security_boundaries.py` | Security boundaries: subscription ownership proof, audit payload trimming, log-line injection, stored-pref and request-body bounds, rate-limit bucket isolation |
| `test_ssoT_labels.py` | Single source of truth for labels - `state.py` owns, `/api/config` exposes, the frontend does not redefine |
| `test_startup_smoke.py` | Full application startup and shutdown completes with `MW_DISABLE_TESTS=1` and an isolated data directory |
| `test_structure.py` | Module/function size ratchet: production files (Python or shipped JavaScript) <=900 lines, test files <=700, production Python functions <=80, with an exact allowlist for current violations |
| `test_toc_anchors.py` | Every internal markdown anchor link points to an existing heading |
| `test_workflow_pipelines.py` | Workflow shell never closes a pipe under `pipefail`: a response body is captured before `grep` |
| `test_write_batcher.py` | `WriteBatcher` drain contract: a failed flush re-queues each row exactly once, ahead of rows added while it was in flight |

The table is checked against the tree by `test_docs_contract.py`: a tracked suite with no row fails, and a row naming a deleted file fails. Each test file includes a docstring describing the defect it locks.

### Continuous integration

`.github/workflows/ci.yml` runs four jobs on every push to `main`, every pull request targeting `main`, and manual dispatch:

| Job | Gates |
|-----|-------|
| `python` | Bootstraps `config/app.yaml` + `config/models.yaml` from the tracked examples, then four gates: `ruff check backend scripts`, `python -m compileall -q backend`, `python scripts/util/_check_imports.py` (no circular imports, including `from backend import x` forms), and `python -m pytest scripts/tests/ -v --timeout=60` (with `MW_DISABLE_TESTS=1`) |
| `lock` | Regenerates `requirements.lock` with the pinned uv release (`0.11.17`, via `astral-sh/setup-uv`), fails when the file is untracked or differs from the committed lock, then dry-runs `pip install --require-hashes` against it on Linux. The Docker job depends on this one, so a stale or untracked lock cannot produce an image |
| `frontend` | `npm ci`, `node --check` on every ES module, the service worker, and the `tests/` harness (`.mjs` files including `tests/lib/`), a `--help` smoke of the perf and stress CLIs (no Playwright or network required), then `npm run build:css` to validate the Tailwind `@source`/`@theme` config |
| `docker` | Full multi-stage image build (no push) with GitHub Actions layer cache, then a smoke run that asserts the image user is `appuser`, `/api/config` + `/` serve the app, the built Tailwind bundle is served and non-trivial, `/health` returns its JSON status, `/livez` returns 200 from inside the container, the `HEALTHCHECK` reaches `healthy` within a bounded poll, and the SynBad audit runtime is installed and loadable |

The Docker publish workflow (`.github/workflows/docker-publish.yml`) triggers on `workflow_run` after the CI workflow completes successfully on `main`, on a `v*.*.*` tag push, and on manual dispatch. Every build checks out `github.event.workflow_run.head_sha || github.sha` - the commit CI verified - and tags that same commit with `sha-<commit>`. `latest` is only pushed when the ref is exactly `refs/heads/main` **and** that commit is still the remote head at publish time; a stale CI re-run or a dispatch from any other ref publishes only its `sha-` (and, for tags, version) tag and records the skip in the job summary. Tag builds do not run CI first (see [DEPLOYMENT.md](DEPLOYMENT.md#image-tags)). A red CI run is unfinished work: fix the root cause, rerun the full local gate, and push the fix.

## Frontend conventions

- **Named exports only** - no default exports. This makes dependencies explicit.
- **Card accessibility** - each card is `role="group"` with `data-model-key`; the model name is a real `<button class="card-open">`. Pointer clicks anywhere on the card open the modal, while keyboard activation uses the name button, so no focusable descendant sits inside a button role.
- **ES modules** - no bundler, no build step for JS. Served directly with `?v=` content-hash params for cache busting.
- **Mutable shared state** via exported `const` object (`state`). Primitive `let` exports use setter functions (`setChartReady()`) because live bindings are read-only for primitives.
- **No function duplication** - if two modules need the same logic, extract it to a shared module (`prefs.js` for notification prefs, `utils.js` for collapsibles/esc).
- **Tailwind v4** - CSS-native config in `input.css`. Use explicit class maps (complete string literals in source) so the JIT scanner can detect them. Never construct class names with template literals.
- **Custom color palette** - `accent` (blue), `success` (green), `warn` (amber), `danger` (red, with `danger-400` for Bad and `danger-700` for Critical), `teal`, `surface` (grays). Use these, not Tailwind's default `blue-400`, `green-500`, etc.
- **Error handling** - every `catch` block must call `logError(ctx, err)` or re-throw. Never empty `catch {}`.

## Backend conventions

- **Package architecture** - `backend/` is a Python package with strict unidirectional dependencies. No circular imports. A utility script (`scripts/util/_check_imports.py`) scans for lazy imports and reports the no-circular-imports invariant.
- **Naming**: Public functions (called from other modules) have no `_` prefix (e.g., `stream_test`, `make_result`). Internal-only helpers keep the `_` prefix (e.g., `_check_metric_degradation`).
- **Shared state**: Modules that mutate shared state use `import backend.state as st` and access via `st.variable` (avoids value-copying from `from ... import` for rebound primitives like `scheduler_running`). Dicts/lists/objects are fine with direct imports since mutations propagate.
- **`app_cfg` / `models_cfg` / `model_registry`** are mutated in-place (`.clear(); .update()` / `.clear(); .extend()`) instead of rebinding, so all modules holding references see the update.
- **Error handling**: Every `except` block must call `log_error(msg, exc)` or re-raise. Never bare `pass`. Two global safety nets (`@app.exception_handler`, `loop.set_exception_handler`) catch anything missed.
- **PII-safe errors**: Provider API errors use template-based messages, never passing through raw `error.message`. See `backend/security.py`.

## Observability

- **Backend** - every module logs through the `log` logger and `log_error(msg, exc)` in `backend/state.py`. Do not add a second logging setup or print statements. The global exception handler and `loop.set_exception_handler` route unhandled errors into the same logger.
- **Frontend** - every `catch` block calls `logError(ctx, err)`. `window.onerror` and `unhandledrejection` are the safety nets, and `reportClientError()` posts browser errors to `POST /api/client-error` so they appear in the backend log.
- **Local debugging** - set `app.log_level: "debug"` in `config/app.yaml` and watch the server output. `MW_DISABLE_TESTS=1` runs the app without the scheduler so you can inspect startup without triggering provider requests.

## Brand assets

Logo, icon, and color usage are documented in [BRAND.md](BRAND.md). The runtime palette itself lives in `frontend/input.css` (`@theme`), and the favicon/PWA icon files live in `frontend/`.

## Adding a new provider

1. Add the API key to your environment (`.env`):

```bash
NEW_PROVIDER_API_KEY=sk-your-key
```

2. If running in Docker (build-based), recreate the container so the new env var is available:

```bash
docker compose -f compose.modelwatcher.yaml up -d --build
```

> Environment variables are read at container creation time, not at runtime. Config changes in `./config/` are hot-reloaded by `watchfiles` without container restart. Backend code changes are hot-reloaded by uvicorn `--reload` (no restart needed).

3. Edit `config/models.yaml` - add a provider entry:

```yaml
providers:
  - name: "NewProvider"
    api_url: "https://api.newprovider.com/v1"
    api_key: "${NEW_PROVIDER_API_KEY}"
    models:
      - id: "model-name"
        name: "Display Name"
```

4. Save the file - the config watcher hot-reloads automatically. The new provider's models appear immediately and are tested on the next scheduler cycle.

> Order matters: the env var must be available before the config watcher resolves `${VAR_NAME}` references. If you edit `models.yaml` before recreating the container, the reference stays as a literal `${...}` string.

### Anthropic providers

If the provider uses the Anthropic API format, include `"anthropic"` in the `api_url` (e.g. `https://api.anthropic.com/v1`). This triggers the Anthropic streaming path (`x-api-key` header, `/messages` endpoint, `content_block_delta` events). Set `anthropic_thinking_budget` in `app.yaml` to enable extended thinking.

## Adding a new test type

To add a fifth test type alongside benchmark/health/audit/probe:

1. Add a `TEST_NEWTYPE` constant in `backend/state.py` and a corresponding `running_newtype` set.
2. Extend `test_type_schedule()` in `state.py` to return the interval and epoch key for the new type.
3. Add the new type to `_due_tests()` and `_next_due_in()` in `backend/scheduler.py`.
4. Add dispatch logic in `_dispatch_due()` (health first, then benchmarks, then probes, then audits).
5. Implement the test runner function (e.g., `run_newtype_test()`).
6. Add a `testing.newtype` section in `config/app.yaml` with `enabled`, `interval`, and any type-specific settings.
7. Add the new type to `validate_app_config()` in `backend/config_validation.py` (one section validator; keep the documented section order).
8. Add WS message handling for the new type in `frontend/js/ws.js`.
9. Update the scheduler's `_iter_undispatched_models()` to check the new `running_newtype` set.

## Config hot-reload

Config changes (providers, intervals, thresholds) take effect without a server restart via `config_watcher()` in `backend/config.py`:

1. `watchfiles.awatch()` watches `config/` for `.yaml`/`.yml` changes.
2. `reload_config()` reloads all YAML files, updates the `c` namespace, and rebuilds `model_registry`.
3. `apply_db_changes()` syncs SQLite: deletes orphaned rows for removed models, upserts the new registry, and reconciles archive state (`archived: true` → manual archive, `archived: false` unarchives, removing the directive clears manual archives only, auto-archives persist with `archived_by: auto`).
4. WS `config_updated` is broadcast to all connected clients.
5. The scheduler's wake event fires, rescheduling tests with the new intervals.
6. Provider favicons and model metadata are re-fetched.

Config is mutated in-place so all modules holding references see the update immediately.

## Utility scripts

| Script | Purpose | Run command |
|--------|---------|-------------|
| `scripts/util/_check_imports.py` | Scans `backend/` for lazy imports and reports the no-circular-imports invariant (CI gate). Accepts an optional backend directory so tests can run it against a throwaway copy. | `python3 scripts/util/_check_imports.py [backend-dir]` |
| `scripts/util/check_brand_assets.py` | Verifies the icon set and social card exist at the expected sizes and that `index.html`, `manifest.json`, and `sw.js` reference them; also enforces the `__OG_IMAGE_URL__` / `__SITE_URL__` absolute-URL contract (run by `test_brand_assets.py` and as a standalone gate) | `python3 scripts/util/check_brand_assets.py` |
| `scripts/util/scale_test_db.py` | Generates a synthetic SQLite database with configurable provider/model counts and history depth, plus the matching `config/*-scale-test.yaml`. `--data-dir` / `--config-dir` keep a run out of the deployment tree | `python3 scripts/util/scale_test_db.py --help` |

## Performance/stress test scripts

The harnesses are tracked in the repository:

- `tests/perf-test.mjs` - cold load, web vitals, network, WebSocket handshake, and modal-open budgets.
- `tests/stress-ui.mjs` - replays a synthetic WebSocket burst through the real handlers and measures UI responsiveness.
- `tests/stress-profile.mjs` - the same burst plus a CPU profile and heap-snapshot summary.
- `tests/lib/` - shared code: `config.mjs` owns the target URL, DOM contract, endpoints, runs, and every budget; `cli.mjs` parses flags; `harness.mjs` owns Playwright; `messages.mjs`, `report.mjs`, `profile.mjs`, and `stress.mjs` hold the rest.

CI syntax-checks every file with `node --check` and smoke-runs `--help` for the perf and stress CLIs, but never executes a full harness - that needs Chromium and a reachable instance.

### Harness target

`tests/lib/config.mjs` owns the target. It defaults to `http://127.0.0.1:8080`, and `MW_TEST_URL` overrides that with any deployment - a local server, a scratch VM, or a self-hosted staging host - as long as the value is an origin (no path, query, or hash) and answers `/livez` before the run:

```bash
npm run perf:install   # npm ci + Chromium, once

# 1. Start (or pick) a deployment, then prove it is up:
python3 -m uvicorn backend.main:app --host 127.0.0.1 --port 8080 --loop uvloop &
curl -fsS http://127.0.0.1:8080/livez    # {"status":"alive"}

# 2. Point the harness at it:
MW_TEST_URL=http://127.0.0.1:8080 npm run perf
MW_TEST_URL=http://127.0.0.1:8080 npm run perf:quick
npm run perf:har        # adds a HAR capture to tests/.artifacts/
MW_TEST_URL=http://127.0.0.1:8080 npm run stress
npm run stress:quick
npm run stress:profile
npm run stress:profile:quick
```

The project's own staging host is optional and is not part of the test contract: nothing in this repository starts it, so never assume it is reachable. The check is `curl -fsS "$MW_TEST_URL/livez"` - a non-200 (a proxy `502`, for example) means the upstream is down and every harness run fails before it measures anything.

The harnesses **refuse `stats.ai4fun.dev` by design**, so a run can never load production. JSON reports and HAR captures land in the gitignored `tests/.artifacts/`. `--help` works before Playwright is installed and without a reachable target, and unknown flags are usage errors rather than silently ignored.
