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
# Python: the exact runtime set the image ships, then the dev tools.
python3 -m pip install --require-hashes -r requirements.lock
python3 -m pip install -r requirements-dev.txt

# Node.js dependencies (Tailwind CSS, SynBad, perf test tools)
npm ci
```

Use `npm install` instead of `npm ci` only when you are intentionally changing dependencies (it updates `package-lock.json`, which is tracked and used by CI and the Docker build).

`requirements.txt` is the human-editable source: it declares compatible ranges (`>=x,<y`), not exact pins. `requirements.lock` is the generated resolution of that file for Python 3.13 on every platform (`--universal`, so markers such as uvloop's Windows exclusion are preserved), with a SHA-256 hash for every artifact. The Docker image installs only the lock with `pip install --require-hashes`, so an image build cannot resolve a different set. `requirements-dev.txt` is **tools only** (`pytest`, `pytest-timeout`, `ruff`, the build-time `fonttools`/`brotli`/`numpy` used by the brand generator and gate, and `packaging` for the runtime-lock gate's marker evaluation), exact-pinned for reproducible lint/test behavior; it deliberately does not include either requirements file, because a `-r requirements.lock` include turns on pip's hash mode and fails the unhashed tools. Install the lock first, as above: CI does the same and then runs `python3 scripts/util/check_runtime_lock.py`, which fails if the tool install moved a runtime package. Local development therefore tests the same versions the image contains.

After changing `requirements.txt`, regenerate the lock and commit both files:

```bash
python3 scripts/util/regen_requirements_lock.py
```

The helper requires `uv`. With no argument it copies the committed `requirements.lock` to uv's output path and compiles against it, so uv re-resolves only a package whose pin is missing or no longer satisfies `requirements.txt`; on an unchanged tree it reproduces the lock byte for byte. CI runs exactly that default and fails when the committed file differs, so the job proves the lock is reproducible from `requirements.txt`; it performs no upgrades. To refresh the lock against the live index deliberately, run `python3 scripts/util/regen_requirements_lock.py --upgrade` (uv's `--upgrade`, which ignores the committed pins), review the diff, and commit it. A refresh is a normal reviewed change, not a merge gate, so a new upstream release cannot turn an unrelated pull request red. The job then downloads every artifact with `pip download --require-hashes`, so a bad or rotated hash fails there instead of after the Docker stage. Do not edit `requirements.lock` by hand.

Dependabot's pip updates change `requirements.txt` but cannot regenerate `requirements.lock`; a human must run the helper and commit the refreshed lock in the same pull request, or the lock job stays red.

Starlette is declared directly as `starlette>=1.10,<2`: `backend/http_utils.py`, `backend/routes.py`, and `backend/main.py` import it directly, and the range must stay compatible with the FastAPI version selected in the lock (FastAPI owns the effective floor).

### Build Tailwind CSS

```bash
npm run build:css    # one-time build → frontend/tailwind.min.css
npm run watch:css    # auto-rebuild on file change (development)

# Release gate: the artifact defines every class the sources use.
python3 scripts/util/check_built_css.py frontend/tailwind.min.css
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
├── backend/                     # Python backend package (35 functional modules + __init__.py)
│   ├── __init__.py
│   ├── state.py                 # Shared mutable state, paths, constants, logging, canonical labels
│   ├── security.py              # PII-safe error messages, single-line text bounds, stream error extraction
│   ├── prompts.py              # Word banks, random prompt generation
│   ├── websocket.py             # WSManager, WebSocket endpoint
│   ├── batch.py                 # PeriodicBatcher base class
│   ├── gate.py                  # ConcurrencyGate (mutable-limit async counting gate)
│   ├── cold_db.py               # Cold tier: read bridge, fold mechanics, chunk rewrites (split from db.py)
│   ├── coltypes.py              # Stored-row column types: no coercion, bounded text, bounded drop log
│   ├── db.py                    # SQLite persistence (WAL mode, thread-safe writes)
│   ├── storage.py               # SQLite file layout: page size, auto_vacuum, planner stats, bounded maintenance
│   ├── coldstore.py             # Lossless cold tier: chunk encoding/decoding, DDL, digest + metadata verification, decode cache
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
│   ├── http_utils.py           # Transport helpers: responses, ETags, rate limits, gzip level, client IP
│   ├── http_cache.py           # /api/metrics representation cache: serialise, ETag, eager/lazy gzip, publish lock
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
│   ├── js/                      # 26 ES modules (no bundler, no build step)
│   ├── fonts/                   # Self-hosted Inter variable font (CSP font-src 'self')
│   ├── sw.js                    # Service worker (push-only)
│   ├── manifest.json           # PWA manifest
│   ├── icon-*.png, badge-96.png # PWA / push icons (checked by check_brand_assets.py)
│   ├── og-image.jpg            # Open Graph social card (1200x630)
│   └── js/vendor/               # Chart.js + date-fns adapter (local, not CDN)
├── config/                      # 3 YAML example templates (runtime files are copied at setup, gitignored)
│   ├── app.yaml.example
│   ├── models.yaml.example
│   └── audits.yaml.example
├── data/                        # SQLite DB, VAPID keys, favicons (gitignored)
├── scripts/
│   ├── deploy/                  # Zero-touch host updater: install.sh, update.sh, check_config.py (systemd timer or cron)
│   ├── tests/                   # Pytest suites (+ conftest.py)
│   └── util/                    # gates (imports, built CSS, runtime lock, brand), OCI labels, generators
├── tests/                       # Performance/stress harness (Node.js)
│   └── lib/                     # Shared harness modules (config, messages, report, profile, stress)
├── requirements.txt             # Python runtime deps
├── requirements-dev.txt         # Python dev tools only (pytest, ruff, brand build deps)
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

# Release-mode gate (what CI runs): build the bundle, then require it.
npm run build:css && MW_RELEASE=1 python3 -m pytest scripts/tests/ -q
```

`MW_RELEASE=1` makes `test_css_release.py` fail when the built artifact is
missing instead of skipping it, so a local run without `npm run build:css` is a
developer convenience, not a release gate. CI downloads the bundle the
frontend job built and runs the suite in release mode.

The suite lives in `scripts/tests/`; the command above owns the current test count. `conftest.py` holds the shared fixtures, including the autouse snapshot/restore around every test of the shutdown/scheduler handles (`_shutting_down`, `_scheduler_task`, `_config_watcher_task`, `config_changed`, `_wake_event`), the four running sets (`running_tests`, `running_health`, `running_audit`, `running_probe`), the archive state (`_archived_model_keys`, `db._archiving_keys`, `db._deferred_archives`), the scheduler's `_DISPATCH_BACKOFF`, the healthy-model count and run times (`_healthy_model_count`, `last_run_time`, `next_run_time`), the caches (`model_cache`, `model_info_cache`, `provider_rtt_history`), the model registry plus the index derived from it (`backend.models._registry_by_id`), and the filtered-metrics memo (`routes._filtered_metrics_cache`) - plus the process-global push-pool holder, which is restored when it is still usable and replaced with a fresh holder when a shutdown test left it terminal (`_PushPools.shutdown()` has no production reset). The derived index is snapshotted and replayed as its own state rather than rebuilt from the list, so a fake registry entry a test appended cannot stay resolvable for later modules. `_config_helpers.py` owns the one YAML-config fixture that modules import under their local name, and `_registry_fixtures.py` owns `register_models()`, which appends a minimal registry entry and rebuilds the index through the production owner for tests that need a fake model to be a real member. `_frontend_harness.py` owns the one Node runner - `run_node_script`, a single `NODE_TIMEOUT = 120`, and `require_node()` so a host without Node skips instead of failing - and the balanced-brace/comment readers every executable frontend contract uses; a gate fails any test module that invokes the node binary or declares its own budget. It also owns the one harness-module copier: `write_real_module()` copies a shipped module (today `format.js` and `status.js`) with only its relative imports redirected, refusing to write the copy when production gains an import the harness does not name, so no hand-kept export list can drift from the module the page runs; `assert_harness_module_surface()` compares the copy's exports with the names its consumer imports, and `unresolved_relative_imports()` is the one scan that proves every generated harness tree links. The suite is deterministic: no API keys and no writes to the production database. It needs no network once tiktoken's `o200k_base` encoding is cached: when `TIKTOKEN_CACHE_DIR` is unset, `backend/state.py` points it at `$XDG_CACHE_HOME/modelwatcher/tiktoken` (default `~/.cache/modelwatcher/tiktoken`), so the first run downloads the encoding once and later runs reuse it. The Docker image pre-seeds `/opt/tiktoken` and sets the variable there; an air-gapped host pre-seeds the same shared cache with `TIKTOKEN_CACHE_DIR=<dir> python3 -c "import tiktoken; tiktoken.get_encoding('o200k_base')"`. CI runs that same command in a warm step before pytest and shares its `TIKTOKEN_CACHE_DIR` with the test step, so the real-encoder test runs instead of skipping; on a host with no warm cache that test fails with the remedy (set `MW_ALLOW_TIKTOKEN_SKIP=1` to opt out explicitly). If the encoding is unavailable (cold cache and no route), startup logs one error naming the cache and the remedy, and token estimates fall back to chunk counts instead of failing the import. `conftest.py` points `MW_DATA_DIR` at a temporary directory, so each run uses an isolated SQLite database, VAPID key pair, and favicon cache. "Unit test" here means isolated, not database-free: `fresh_db` opens a real temporary SQLite database through `db.init()`. `test_api_errors.py` drives the FastAPI app in-process through Starlette's `TestClient`, so error-shape contracts are verified without a running deployment; `MW_INTEGRATION_URL` never removes those cases. The variable only enables `test_api_errors_integration.py`, the single `integration`-marked module (three uniform-error cases against the named instance); with no staging URL those three skip with the reason visible under `pytest -ra`, and `test_integration_owner.py` fails if any other module reads the variable. `test_startup_smoke.py` runs the full startup and shutdown path with tests disabled. `test_structure.py` is the size ratchet: production files may not exceed 900 lines, test files 700, and production Python functions 80, and every current violation is pinned in an exact allowlist so a new violation, growth of an allowed one, or a fixed entry left behind all fail. The 900-line production-file cap covers shipped JavaScript as well (`frontend/js/*.js` modules excluding `vendor/`, plus `frontend/sw.js`); JavaScript function length is not measured, because the ratchet parses Python with `ast` rather than adding a second parser. `pytest-timeout` is a mandatory dev dependency: `pyproject.toml` sets `timeout = 600` (overridable with `--timeout`), `test_release_pipeline.py` fails when the plugin is missing, and CI keeps the stricter `--timeout=60`. `--strict-config` and `--strict-markers` fail a bad ini from either `addopts` or the command line (pytest 9.1 fixed the 9.0 ordering regression), and the CI command still carries them explicitly; `test_pytest_config.py` fails if that invocation drops either flag or if either spelling stops failing.

| Test file | What it covers |
|-----------|---------------|
| `test_api_docs_contract.py` | Every 400 cause the handlers emit is documented (and vice versa) for metrics, audit, and push routes; the published table is reachable; transport limits (body cap, connection cap, `/livez` exemption) and archive/provider wording are pinned |
| `test_api_errors.py` | API error responses are uniform (`{"error": "..."}`) across all routes, in-process; a body FastAPI's own parser rejects (CPython's int-digit limit) is its generic 400 in that same shape, not a 422 or a 500, while a syntactically malformed document stays 422; client-error endpoint regression. The matrix always runs: `MW_INTEGRATION_URL` cannot skip an in-process case |
| `test_api_errors_integration.py` | The same uniform-error shape against an explicitly named staging instance (three cases). The only `integration`-marked module; all cases skip together when `MW_INTEGRATION_URL` is unset |
| `test_api_transport_round9.py` | Round-9 transport contracts at the API edge: static conditional GET through the shared weak ETag comparator (`*`, repeated field lines, `Vary` on 200/304), every `/api/metrics` cursor 400 cause published, a present-but-empty `type=` rejected, the collection envelope's numeric `_snapshot_ts` stamp (present on a rebuild, absent from a 304 body, advanced by the next rebuild), and a missing JS module answered in the shared error shape |
| `test_archived_record_shape.py` | One archived record shape on both transports: `stats.archived_last_test()` keeps every numeric measurement and drops the degradation presentation group (`degraded`, `degraded_reason`, `critical_metrics`) in the REST collection entry and the WS `result` envelope, no `card_buckets` are emitted for an archived model, and history rows stay raw measurements |
| `test_audit_process.py` | Audit child-process lifecycle: cancellation reaps the SynBad child, no double reap, bounded child output (per-stream cap), result ratio, error boundary |
| `test_auto_archive_recheck.py` | Auto-archive is dormant, not terminal: archived auto models are due at `auto_archive.recheck_interval` (live models keep the health interval), `recheck_interval: null` never dispatches or reports a 0 wait, manual/exempt archives are never candidates, health-only dispatchability respects running/reservation state, a successful recheck restores durable-first with one `archive: false` message, two failed rechecks keep the archive and notify nothing, and the config/API contracts for the new key hold |
| `test_brand_assets.py` | Every derived brand asset equals a fresh regeneration from `docs/assets/mark-source.png` (decoded pixels, not just size/format), plus the manifest/reference and maskable-safe-circle contracts |
| `test_chart_normalization.py` | Runs the Node chart regression suite (`test_chart_normalization.mjs`) inside the pytest gate, including series colors resolved from the active theme and repainted on a theme switch |
| `test_chart_onepass.py` | One cold materialization per chart response: a SQL-backed modal chart opens one read connection and one snapshot, decodes each overlapping chunk exactly once, and keeps a static `_chart_matrix_fixture.json` (recorded at `bfd2bd6` from eight synthetic models across every view and range) byte-identical; a corrupt chunk still raises and releases the checkout, a `recent_history`-covered range never queries `cold_chunks`, and `Server-Timing: app;dur=<ms>` is added once on `/api/*` for a 200, a conditional 304, HEAD, and gzip while `/`, `/sw.js`, and static assets stay untimed |
| `test_chart_pipeline.py` | Chart bucketing: bucket existence, origin, bounds, pagination, and the cross-type overlay |
| `test_coldstore_config.py` | Cold-tier config is required, never defaulted: every key lands on `c`, `null` disables folding, and a period/window/row-bound/codec violation is rejected at load (the window must cover `uptime_window` and `recent_history` and stay inside numeric `retention_days`) |
| `test_coldstore_exactness.py` | The fold's safety gate: a tampered or digest-broken payload refuses its group and deletes nothing (raw rows stay), unknown encoding versions and corrupted bytes are refused, a non-finite float refuses only its group and backs it off (`orjson` would null it), and the stored microsecond delta round-trips over 100k timestamp pairs |
| `test_cold_fold_loop.py` | The fold loop itself: the due-group scan runs on the default executor and the fold transactions on the write executor, one pass folds a due period, shutdown before/after a pass exits cleanly, a cancelled pass raises only `CancelledError`, a refused (non-dict) pass backs off to `cleanup_interval` instead of spinning, and a full batch uses the short backlog delay |
| `test_cold_mixed_periods.py` | Mixed chunk periods: after a `cold_chunk_period_seconds` change an older-start weekly chunk can hold the newer row while a later-start daily chunk holds the older one, so every startup loader returns the true union maximum, `data_start_epoch`/`query_time_range`/range eligibility/chart bounds use per-chunk extents rather than `period_start` order, and a quarantined newest chunk no longer hides the older readable slot |
| `test_cold_read_snapshot.py` | One read snapshot across the bridge's chunk lookup and page query (a fold committing mid-read cannot shorten the page), the fold's per-group transaction boundary (a later failing group cannot roll back an earlier committed group), epoch 0 as a real timestamp, and the temp indexes serving the page-budget count and the `ORDER BY ts_epoch, id` merge without a `TEMP B-TREE` |
| `test_coldstore_fold.py` | Fold mechanics: idempotent re-runs, the batch bound, only complete periods, a stray-row merge that re-verifies, per-period SAVEPOINT isolation (a poison period is refused and backed off while the rest of the pass commits, a refusal *after* the chunk write rolls that group back to raw while the earlier group's committed chunk survives, and the over-selected fetch keeps a backlog draining), and retry-only periods advertising no final bounds |
| `test_coldstore_hardening.py` | Stored bytes and rows are a trust boundary: a 156 KB lzma payload that would expand to 1 GiB is refused at the decoded cap with a bounded peak, shape-invalid documents (top-level array, wrong width, container values, an integer outside SQLite's range, string id/timestamp) and tampered metadata/identity are refused or quarantined, the decoded cache cannot serve a warm answer after metadata tampering, a stored string metric or unsafe text is dropped rather than served, `archived_by` outside the allowlist is neutralised, and quarantine/fold-refusal/archive-prune logs are one safe line |
| `test_coldstore_identity.py` | Folding changes no public answer: summary, all chart views/ranges, history pages, and raw history rows are byte-identical, row ids and `data_start_epoch` survive, and `retention_days: null` plus a full repair erase nothing |
| `test_coldstore_parity.py` | The same aggregation SQL over `test_results` and over the raw-plus-cold union returns identical buckets, markers, reliability counts, and range edges, including a window that starts and ends inside a folded chunk |
| `test_coldstore_readers.py` | Fully cold models: every loader, reconcile, range list, `last_success` slot, and a retry-only newest period still see them; ascending and dated-descending pages walk the whole history through the composite cursor; a finals-only page is budgeted on eligible rows; the data start covers every test type of the oldest period and a purge repairs only the models it touched (keeping the stored start when a chunk cannot be decoded); prune and both retention bounds rewrite chunks exactly; two concurrent bridges keep separate temp tables; `cold_cache_mb: 0` still decodes; removing a model evicts its decoded chunks; `query_range_reliability` counts final checks only |
| `test_config_archived_retention.py` | `metrics.archived_retention_days` is the separate bound on archived rows: `null` keeps them forever, a positive day count prunes them, zero/negative/NaN/inf/non-numeric values are rejected at load, and the loaded value lands on `st.c` verbatim (null, integer, fractional - the property the deployment-document check cannot assert under CI's example bootstrap, which skips with its reason) |
| `test_config_model_ids.py` | A model id containing a control, format, or line-separator character is rejected before any runtime mutation with its `providers[i].models[j].id` path; ordinary ids still load, and a rejected reload leaves the live registry untouched |
| `test_config_no_defaults.py` | Config has no defaults in code - config is the sole source of truth; also pins the audits fail-fast policy (only a missing file disables auditing) |
| `test_config_reload_safety.py` | Hot-reload safety: a rejected document logs one ERROR, mutates no runtime field, and broadcasts nothing, while the watcher consumes the next change; a failed `apply_db_changes` broadcasts `applied: false` with `error: "database sync failed"` and recovers; root-type invalid documents are one-line rejections |
| `test_config_validation.py` | Provider/model/range validator contracts: the provider-name grammar cannot compose two registry entries into one model key, padded names are rejected, the boot path validates before mutation, and every published provider is selectable; round-11 numeric strictness rejects out-of-range durations/counts and metadata overrides with their document path; range `key`/`label` identity is unique (a duplicate is rejected with both paths), and a webhook `url` must be an absolute http(s) URL with a real host (IDNA DNS labels, dotted IPv4, or a bracketed IPv6 literal), no credentials, and a port in 1-65535 - each failure prints the field and rule, never the bearer value |
| `test_config_round11.py` | Round-11 configuration contracts: the process-wide history budget rejects the registry product at load, the WebSocket capacity keys are required/positive/ordered and land on their runtime fields, every `c.<name>` assignment has a backend reader (no dead runtime config), a hot add creates the metrics entry while a hot remove prunes model-info, and an arithmetic overflow is a rejected save rather than a watcher restart |
| `test_contract_gates.py` | Boundary contracts: import graph, column selection, `request_id` type, log-injection guard, rate-limit pruning, ETag 304, filtered-metrics cache, prefs bounds, audit payload trimming, range memoization |
| `test_css_release.py` | Release gate: the built/served Tailwind bundle defines every utility the frontend uses (including multi-class map values, referenced maps, and `${...}` literals), its banner version equals `package-lock.json`, and `MW_RELEASE=1` fails rather than skips when no artifact exists |
| `test_db_durability_round9.py` | Round-9 durability regressions: a partial WAL checkpoint never discards committed frames, one read makes one bounded recovery attempt, boot verifies the required `model_state` columns, retention re-derives the newest slots, and `until=0` is a real bound |
| `test_db_integrity.py` | Persistence invariants: transaction boundaries, cancellation-safe writes, close ordering, counter parity, deterministic latest row, atomic migrations, index shape. The connect-failure test keeps a live database: a read after `close()` raises `database is closed` instead of reaching a monkeypatched connect. The cancelled-archive case proves the queued record cannot join the archive's durable unit and still fails a non-atomic prune, and the round-10 durability cases live in `test_round10_durability.py` |
| `test_db_performance.py` | Expensive database paths keep their shape: startup reconcile reads O(models) rows (10× history does not multiply it), range reliability is a two-step indexed split rather than a window sort, and the per-type index serves the `(ts_epoch DESC, id DESC)` cursor with no temp B-tree |
| `test_db_probe_hardening.py` | Stored audit JSON is data, not a boot precondition: an undecodable or non-list `suites_json` serves an empty suite list with one bounded ERROR per cause, served suites re-apply the stored-JSON shape rule, and `/api/audit` answers 200 with the repaired row |
| `test_db_split.py` | `db_push` and `db_probe` use the live binding for `db._write_conn` (no stale `None` capture) |
| `test_db_storage_maintenance.py` | A fresh database starts in `auto_vacuum=INCREMENTAL`; an existing file converges both layout values with exactly one `VACUUM` and a later boot does not rewrite it; a purge reclaims pages in bounded `incremental_vacuum` passes only when `vacuum_freelist_pct` is crossed (`0` disables); a busy writer retries next cycle; and a large purge refreshes `sqlite_stat1` |
| `test_db_text_decoding.py` | Stored TEXT decodes with replacement instead of refusing the read: one `_connect()` text factory is shared by the writer, the read pool, the WAL probe, and the recovery reopen, so invalid UTF-8 in a restored or bit-rotted `error` cell serves the startup loaders and a history page (the value still passes through the projection) rather than aborting boot |
| `test_db_wal_replacement.py` | A WAL/SHM pair replaced under a live process heals the read pool instead of returning one 200 and N-1 disk I/O 500s; a failed read's exit also recovers |
| `test_deploy_config_preflight.py` | The deploy config preflight (`scripts/deploy/check_config.py`): the tracked example documents pass and are not rewritten, a missing required key (`testing.max_stream_bytes`) and an unparseable document each fail with one single-line reason, and the isolated `MW_DATA_DIR` stays empty (no database, no VAPID key) |
| `test_deploy_install.py` | Installer contract: systemd unit bytes, no-sudo cron block install/replace/uninstall, interval rounding, shell-safe quoting, the same preflight and first-run environment in both modes; a fake crontab/update.sh records the exact line and env |
| `test_deploy_update.py` | Host updater contract: fast-forward from a real temporary origin, dirty-tree refusal, the CI gate (filtered to `event=push`, so a newer green `pull_request` run cannot mask a red push run), retry after a failed build, image mode, and the 60 s stop grace; a fake `docker` records argv, so the real daemon is never touched |
| `test_design_tokens.py` | `frontend/tokens.css` is the only token owner; runtime light/dark values match it and stay WCAG-safe |
| `test_docs_config_contract.py` | Config contracts and doc claims: an enabled audit needs an enabled suite, a rejected hot reload keeps the last valid config with no partial application and the watcher keeps watching, `request_options`/`headers` match the consumer (typed model-metadata overrides, provider/webhook header wire grammar), `reset_epoch` rewrites the loaded override, AGENTS exports, documented defaults for the new required keys, transport list, release-note phrasing, and the `time_ranges` `max` range |
| `test_docs_contract.py` | Documentation figures match the tree: backend/frontend module counts and package listings, suite table coverage, CI job rows and uv pin, deploy health/restart wording (both compose spellings, with a `.yml` negative control), harness target, API trend/`until`/404/400 rows, WebSocket message table, bucket and archive wording, the round-5/6 record, structure ratchet, and `scripts/README.md` |
| `test_docs_symbols.py` | Every `db.`/`storage.`/`cold_db.`/`coldstore.` symbol named in `docs/ARCHITECTURE.md` resolves on the imported module; prose file names (`db.py`, `storage.py`, `cold_db.py`, `coldstore.py`) are ignored; a negative control renames a documented cold-tier attribute and proves the old two-module gate accepted it |
| `test_durable_write_executor.py` | Every durable write runs on the db-owned single-thread executor: the durable writers are derived from the transaction markers in `db*.py`, no coroutine may reach one outside `db.run_write` (and none may pass one to `asyncio.to_thread`), every remaining `asyncio.to_thread` target is on an explicit read/CPU/network allowlist, and runtime proofs drive the scheduler's audit handler and the push subscribe route through the executor |
| `test_docs_validation_owner.py` | One config-validation sequence: `reload_config()` and the deploy preflight both call `config_validation.validate_documents()` and no individual validator, the preflight refuses the exact document the server refuses (including the newest history-budget rule the old checker missed), and two bad sections report the same first error through both paths |
| `test_error_logging.py` | No silent exception swallows in the backend or the frontend |
| `test_external_bounds.py` | External input bounds and log safety: capped metadata/error bodies, a bounded provider model id, credential-free URL logs, WS-origin sanitisation, the full provider-text bound, relative-import rejection, and the push endpoint's length-before-scan order |
| `test_favicon_decode.py` | Favicon and homepage bodies are decoded incrementally (`state.iter_decoded_pieces`): a gzip body whose decoded size exceeds the cap is rejected without allocating the expansion (pre-fix ~81 MB for a 500 KB cap), while a legitimate compressed icon under the cap still decodes and passes the icon check |
| `test_frontend_api_contract.py` | `/api/config` time-range defaults, no hardcoded range keys, stale-range response guards, history pagination bounds and composite cursor, a range change invalidating both bucket caches (every view, not just health), and one logged line per non-2xx from every dedicated fetch helper (silent for 304 and while the backend is already down) |
| `test_frontend_card_a11y_contract.py` | Round-12 card layout/accessibility: no `[id^="card-"]` offscreen containment (the stale compiled bundle's rule is neutralized inline), every card button keeps its accessible description and all off-screen cards stay in the AX tree, the container-query badge cap keeps titles whole, phone composite scores stay visible and wrap without overflow, the filter count names matches inside collapsed providers, provider regions are named by the heading alone with decorative logos, and the footer/results-region focus cues use the shared ring |
| `test_frontend_round4_layout_contract.py` | Round-4 shell/layout contract: the card shell owns an inset keyboard ring (with a no-`:has()` fallback on the name button), Help's modal scrim stays present and consumes outside clicks on every viewport, fleet counts wrap as whole groups while the accessible name keeps every count, the Specs segments wrap instead of clipping their last option, the header meta and the pre-init filter bar reserve their boxes (`filter-bar-pending` visibility + `inert`, never `hidden`), and an open detail modal keeps its close button above the toast layer |
| `test_frontend_round4_modal_contract.py` | Round-4 modal contract: one opaque `--color-chart-threshold` token feeds the dashed tier line and its 10 px label in both themes (the real plugin is executed, not a second JS color table), every mobile history summary names its columns and OK state for assistive technology, and the detail dialog owns a `setBodyLock` key for its whole lifetime including a model switch |
| `test_frontend_history_window.py` | The history table's one window identity: a named or custom range change invalidates both tabs' rows, cursor, `has_more` and sort; a tab switch on a window mismatch refetches instead of painting the previous window, while a same-window switch reuses the cache; load-more sends the new window's cursor and `since`; a live WS row is dropped during a new window's first page; the "earlier records exist" notice survives the invalidation |
| `test_frontend_chart_identity.py` | The modal chart is initialized with the open model's key (never `''`), so `chart._modelId` is truthful at every call site |
| `test_frontend_focus_restore.py` | One containment-based focus rule: a scrim press that left focus on `<body>`/`<html>` still returns to the opener, while a real outside control keeps focus and a disconnected opener is a no-op |
| `test_frontend_layout_contract.py` | Frontend layout/focus contracts: one owner for the compact breakpoint, date-popover width, and popover viewport clamp (placement table at 1440×900, 812×375, 375×812, 320×480), the compact header title group's shrink floor, the card-title type scale, the documented focus-ring radii, shared `:focus-visible` coverage for every JS-emitted control, a reduced-motion guard on every transform transition, help copy that states configurable rules without hard-coded thresholds, one shared `status.js` presentation module (no `_STATUS_WORD`/`_STATUS_ITEMS`/`STATUS_DEFS`) whose words come from `/api/config.status_labels`, one viewport predicate (`isMobileViewport`), and the 32 px mobile switch target |
| `test_frontend_liveness.py` | Client reachability is liveness: no shipped module fetches readiness (`/health`), `/livez` has one owner and one call site in `api.js`, `probeBackend()` reads a 200 liveness answer as reachable while a 503 readiness answer is neither a request nor a gate trip, a 200 readiness answer with a dead liveness transport resolves unreachable, the foreground WS check never closes a socket on a reachable-but-unready server, and the server's readiness/liveness contracts stay separate |
| `test_frontend_model_caps.py` | The probe WebSocket message cannot own a capability badge: the real `ws.js` message path refetches the effective `/api/model-info` projection, so a declared-false capability stays false while the raw observation is still recorded on the metrics entry |
| `test_frontend_modules.py` | Frontend module graph and shared ownership: one vendor-failure reporter, no silent catches, one chart normalization, one dialog focus trap |
| `test_frontend_runtime.py` | Executable chart and service-worker failures: poisoned canvas, malformed bucket rows, missing tooltip unit, swallowed resubscribe, unlogged catch; the one server-time watermark (`_snapshot_ts`/`_ts_epoch`): older polls rejected, equal stamps merged, a poll built before a test start cannot clear `testing`/`testing_type`, a stale audit cannot replace a newer one, an all-null-entry poll cannot wipe a first result, a source-less archived result leaves counts/headers unchanged, a stale poll cannot rewrite provider summaries, `refreshCardBuckets` applies its whole body under the watermark, a 304 `syncRegistry` still refetches metrics and settles `registryLoad` ready without re-arming, and `scores`/`trends` follow one null rule on both transports; a failed registry fetch with a warm cache is recorded as failed and retried through `syncRegistry` on the next tick; the auto-archive announcement is one message carrying a multi-model batch |
| `test_frontend_status.py` | One status vocabulary: the server owns the words (`/api/config` → `status_labels`), `status.js` owns dot/glyph/legend/count/chip membership and the one filter predicate, `dom.js`/`help.js`/`filter.js` import it and keep no second list, and `offline` matches only `error` while `unknown` and archived each have their own chip |
| `test_frontend_storage.py` | `state.js` is the sole localStorage key owner: frozen spellings, consumer coverage, FOUC bootstrap subset, IndexedDB exception |
| `test_frontend_ui_contract.py` | Browser-only UI guards: stable tooltip/element ids, focus containment and date picker, filter labels/buckets, the four-tile card contract (a missing value keeps its tile and the description is the one fact carrier), fleet-summary truth for an empty vs resultless registry, registry load states (loading / failed / empty, and a 304 that still applies changed capability data), a server provider summary that is never recomputed from the local registry, a stale poll that cannot restore an older provider header/scores/total behind newer cards, an `aria-disabled` filter chip that is inert on keyboard activation, live history placement, document same-origin/CSP |
| `test_github_sync.py` | The public mirror matches `main`'s tree byte-for-byte, deletions included; an unchanged tree is a no-op with an honest "already up to date" line, and `--retry` moves the ref with exactly one empty commit only when the tree is unchanged |
| `test_head_contract.py` | HEAD is served on every GET resource with the GET's status and headers and an empty body at the raw-ASGI boundary (including docs routes, a 500, a 304, and static files), and a 405 `Allow` is the sorted union of every route on the path |
| `test_history_retention.py` | Archived models keep their history through every retention purge (test/audit/probe), `retention_days: null` keeps every live row and its start (while a numeric `archived_retention_days` still prunes archived rows independently), a dead `first_ts_epoch` is cleared or repaired, and old/archived data still offers the terminal `max` range |
| `test_http_contract.py` | HTTP edge contracts: 405 carries `Allow`, the shared `providers` filter normaliser, case-insensitive gzip negotiation with one `Vary`, the built-CSS 404/fresh/stale-warning paths through the shared conditional-GET owner (200 with an ETag, 304 on a match with no representation headers, a changed bundle changing the validator), and a self-sufficient `/api/providers` ETag case (initializes its DB and invalidates the cache instead of relying on an earlier test) |
| `test_integration_owner.py` | `MW_INTEGRATION_URL` is additive: only the declared `integration` module may read it, and the in-process matrix still runs with the variable set and reports zero skips |
| `test_lifecycle.py` | Shutdown invariants: a cancelled flush neither drops nor replays a batch, a cancelled test leaks no concurrency permit, and shutdown drains both batchers before the WebSocket close (even when `close_all` stalls or raises) while still closing the DB |
| `test_max_tokens_override.py` | `request_options.max_tokens` overrides apply to health, benchmark, and probe requests |
| `test_measurement_parity.py` | Measurement parity: the printed value reclassifies into its own tier, `_cell_index` matches the SQL grid, the cross-type overlay includes the last cell and honours `until`, and the range badge/card line/cell share one exact all-check R scope |
| `test_measurement_units.py` | Measurement semantics: tier boundaries, trend direction, status ownership, token validation, units, and sorting |
| `test_model_info.py` | Expected external metadata failures: exactly one origin-only WARNING per failed request with no traceback, the original exception still propagates and the next candidate/model is tried, programming errors keep their ERROR traceback, a transport failure is not remembered as missing metadata, and the whole-call budget closes the response. The registry-authority contract (observations-only store, effective projection, honest write return) lives in `test_model_metadata_authority.py` |
| `test_model_metadata_authority.py` | One owner for a `models.yaml` metadata fact: a declared capability beats a probe observation in both directions (stored row, cache, summary, detail), adding an override is live without a metadata write and removing it reveals the observation, a fill-only write returns the stored row, the HF placeholder replacement survives the honest return, and `display_name` is never a duplicate INSERT column |
| `test_model_info_read_bounds.py` | One canonical price bound at three layers: an out-of-bound stored price is dropped when `model_info` is loaded and again at the `?model=` serving projection (once per model and field, never per request), an in-bound value survives, and migration v41 nulls an already-stored out-of-bound value while leaving the rest of the row intact |
| `test_migrations.py` | A fresh database reaches the latest schema version, creates the query indexes, and is idempotent; a recorded index drop is re-asserted when schema creation reintroduces the index; a `write_seq`-less database upgrades on `db.init`; and the unused-index end state survives repeated boots. The future-schema refusal (ledger newer than the build, before any DML) is pinned by `test_round10_durability.py` |
| `test_next_version.py` | Release versions are computed from the mirrored commit message, not a human tag: a patch/minor/major table, no-tag start at `v0.1.0`, malformed and non-release tags ignored, the highest of several tags on one commit, an existing version refused with an actionable message, and grouped release notes with the digest/commit/run block. A previous tag outside the released lineage falls back to the single released commit for the notes. CLI cases drive a throwaway git repository (no network) |
| `test_notification_dispatch.py` | Push is dispatched fire-and-forget (a blocked fan-out delays neither `BroadcastBatcher.flush` nor a test's concurrency gates), a pool rebuild retires the old pool without cancelling live deliveries or queued dispatch work, and notification ids are boot-unique across a module reload; the isolation fixture's registry pair proves an entry appended and an entry rewritten in one test are gone in the next |
| `test_notification_parity.py` | Push, WebSocket, and in-app history select the same subscriber across a pref matrix (master/event toggles, tiers 0–4, provider allowlists, `enabled_at` absent/past/future/naive) × every event type; webhook parent-token inheritance; status vs metric cooldown; dead-status-only subscription removal; newest-row prefs with first-row history scope; `enabled_at` persistence and UTC parsing |
| `test_pricing.py` | `extract_model_info()` pricing normalization (per-token, per-million, cents/microcents-per-million, per-entry modality arrays) and deterministic source priority |
| `test_probe_metadata.py` | Probe, audit, favicon, and metadata parsing against injected fakes - no network |
| `test_pytest_config.py` | The strict-config/strict-markers guarantee is real: pytest 9.1 fixed the 9.0 regression that made both flags inert through `addopts`, so the gate drives throwaway projects to prove both the `addopts` and CLI forms fail (exit 4 and 2) and asserts the CI suite command still carries both flags, `--timeout`, and the suite path. It also pins `addopts` to the approved `-q` (a deselection flag may not shrink every run silently) and owns the wall-clock deadline allowlist: every timing inequality in `scripts/tests/` must be named there with a behavioural reason, so a throughput ceiling cannot be added unnoticed |
| `test_rate_limits.py` | All rate limits come from config, none hardcoded; 1000-key bound, hot-key survival under a flood, global bucket isolation, and round-26 race safety: a caller parked in the old pop/set gap cannot be admitted into an exhausted window, the 1000-key eviction scan is serialized (one entrant, no `dict changed size` escape), the bucket-wide hit store is atomic, sequential admission is unchanged, and the eviction victim is still the least-recently-used key |
| `test_repo_hygiene.py` | Generated artifacts stay ignored and untracked; tracked-doc set, no agent scratch path in tracked text, core-dump patterns, Docker context size budget, CODEOWNERS owners |
| `test_resource_boundaries.py` | Provider-controlled resources and log sinks stay bounded: favicon decompression/pixel bombs, stored-SVG amplification, a total metadata deadline, and URL/text log sinks that cannot leak credentials or forge a record |
| `test_result_validation.py` | Provider-controlled result fields (reasoning tokens, finish/stop reason) are normalized before storage: huge ints, lone surrogates, and oversized strings cannot wedge SQLite, break orjson, or discard a healthy result |
| `test_retention_boundaries.py` | Three retention-boundary predicates that are invisible on a healthy database: an archived `model_state` row with a NULL key cannot turn `NOT IN` into NULL and disable the live purge, the archived raw cutoff is exclusive (`ts_epoch < cutoff`), and the live/archived cutoffs reach `_purge_cold` in their own argument slots so swapping them keeps the total delete count while pruning the wrong population |
| `test_round10_durability.py` | Round-10 durability regressions: a same-page-size stale WAL is replayed and warns (only a page-size mismatch is refused), a transient reopen failure does not wedge the pool, a deferred manual archive stays pending and converges, a future schema is refused before any DML, a locked layout conversion does not advise removing the database, a read after `close()` does not recreate the file, a retention cache sync is a `(first_ts_epoch, _write_seq)` CAS, the WAL settle runs without reclamation, and an audit/probe purge clears the cached latest |
| `test_round10_streaming.py` | Round-10 stream bounds: `testing.max_stream_bytes` caps every decoded transport piece (not just events) and must admit the two-byte event terminator (`>= max_event_bytes + 2`), `_StreamState` retains counts and estimates rather than raw delta text, the token arithmetic is byte-for-byte the pre-refactor golden output (only the transport-arrival TTFT/total moved), and a mid-stream breach keeps the partial `success: true`/`degraded: true`/`stream_error` result |
| `test_round10_transport.py` | Round-10 HTTP transport contract: one 304 shape with no `Content-Type`, canonical asset paths (and raw templates) 404, the model-key grammar (over-long is 422, unknown/control is 404), the one client-id grammar across notifications/validate, and 422 detail formatting (`Invalid keys.p256dh`, `Invalid request body`, no numeric offset as a field name) |
| `test_transport_round14.py` | Every explicit API status a handler can return is declared in its OpenAPI `responses` (the two write-refusal 500s and the shared push outcome messages with one owner), each `/api/config` build publishes only against the entry it sampled under `RESPONSE_CACHE_LOCK` (a superseded build or mid-build invalidation cannot replace a newer generation), and the body-parse 400 wording is one named owner linked to FastAPI's actual answer while a schema violation stays a 422 |
| `test_url_join.py` | `state.join_endpoint()` is the one provider-endpoint owner: a base query stays before the appended path for streaming, probe tools/vision/JSON, model-info listing/detailed/detail/alternate/fallback, an extra query merges once with key order preserved, a fragment drops, and an empty base is returned unchanged; the SynBad audit refuses a query-bearing base with one provider-named warning instead of spawning a malformed run |
| `test_retention_fold_first.py` | With folding enabled the verified fold is the only owner of raw-row deletion: a cutoff at or inside an unfolded (or archived) period deletes no raw row, a persistent refusal keeps its rows past retention until the group folds, and the folding-disabled opt-out keeps the historical raw age delete |
| `test_retention_policy.py` | Both destructive defaults are opt-in: an unregistered model's rows survive every per-model table (only the providers metadata cache is pruned), re-adding the model restores its history through the real startup loaders, archiving with `auto_archive.prune_failures: false` keeps the trailing failures raw and cold, the opt-in values restore the historical deletes, a failed archive rolls back under either gate value, and the cold period must divide the raw window |
| `test_round11_durability.py` | Round-11 durability regressions: retention keeps a buffered writer's last-run slots and data start while dropping the archive-prune direction's "never lower" exemption, a concurrent archive cannot leave a phantom slot when `archived_retention_days` is null, the deferred retry returns sources and announces one `archive` shape (a mixed manual/auto batch keeps each key's own source in one message), a reload's `archived: false` wins over an in-flight retry, a refused `init()` closes the lifecycle, a future schema is refused before the layout rewrite, the retention stamp is taken on the event loop, and audit/probe projections keep a completion newer than the purge snapshot |
| `test_round11_write_executor.py` | Round-11 R6-6 write path: a durable write completes under a saturated default executor (128 read tasks), a write after `close()` is refused without hanging, and a re-entrant `init()` retires the previous db-owned executor |
| `test_round26_durability.py` | Round-26 durability regressions: a hot rollback journal is recovered by the write-capable open instead of being reported as a damaged file (and cannot hide a future schema from the layout rewrite), the readonly boot error names permissions without removal advice, auto-archive holds the archive intent lock so a reload's `archived: false` wins (and a stale announcement the live map no longer holds is dropped), and a checkout waiting on the pool lock cannot resume after `close()` and recreate the database |
| `test_round26_measurement.py` | Round-26 measurement regressions: a reasoning-only failure prints and stores the computed reasoning token count (never the delta count; deltas are only ever "chunks"), the early failure record carries `reasoning_tokens`, and `itl_reliable` certifies exactly the published (rounded) median, including the 0.9995-1.0 boundary |
| `test_round26_cold_io.py` | Round-26 cold-tier regressions: the overlap selector returns exactly the DDL columns minus `payload` (checked against `PRAGMA table_info`), a refused window and a one-row page fetch zero/one payloads (hydrated only for a decoded chunk, and a warm cache fetches none), the fold's due-group scan runs outside the writer lock **and** the single-thread write executor (a real `run_write()` completes while the scan is parked), the fold takes `cold_cap_lock` before `_write_lock`, and the watcher's cap read/apply waits for an in-flight fold, releases on cancellation, and skips the guard with one warning at the bounded timeout |
| `test_round26_window_admission.py` | Round-26 memory-admission regressions: two parked modal builders hold both slots, a third wide read waits the fixed bound and answers 503 with `state.WINDOW_READ_BUSY_ERROR` without entering the builder, capacity returns after release and after a builder exception, card charts and timeline-sorted history pages are not gated, a non-timeline history sort is, and a cancelled waiter takes no permit while a cancelled holder releases one |
| `test_round9_measurement.py` | Round-9 measurement/range regressions: a +5.0 score move reads improving, the health view publishes a 3-dp rate, opening a data-less model does not rewrite the global saved range, and chart custom ranges revalidate while the history custom pair stays verbatim |
| `test_routes_cache_publication.py` | `/api/providers` and `/api/model-info` publish `data`/`etag`/`raw`/`dirty` under `state.RESPONSE_CACHE_LOCK`; a concurrent invalidation during repeated rebuilds cannot be overwritten, and the served pair matches the cached identity body |
| `test_routes_compression.py` | `/api/metrics` rebuild compresses only the stripped body eagerly, fills the full-body coding lazily on the first `card_buckets=1` gzip request and reuses it, clears it on rebuild, and keeps one identity ETag/`Vary`/empty-304/`gzip;q=0` contract for both representations |
| `test_rules.py` | `extract_model_info()` rules: context window, output context, capabilities, thinking, modalities, Ollama suffixes, two real-world fixtures |
| `test_scale_test_db.py` | `scripts/util/scale_test_db.py` resolves the repository root, writes only into its `--data-dir`/`--config-dir`, and runs end to end |
| `test_scheduler_lifecycle.py` | Scheduler-loop liveness and durability: no zero-wait spin on an undispatchable test type, no resurrection of a model removed while queued, startup-only `static_url_prefix`, `concurrent_models` validation, no-progress dispatch backoff + wake floor (10 s storm bound), None-safe retry logging, retry broadcast only after a durable write, and the archive-reservation gate on `run_test` |
| `test_schemas.py` | Pydantic body models match handler field expectations (no drift) |
| `test_score_config_reload.py` | A real `reload_config()` against a temporary YAML: a color-threshold or score-weight edit bumps `_scores_version`, clears cached scores/card buckets, recomputes and persists R/trends, and invalidates `/api/metrics`; unchanged config leaves the memos untouched; a failed reload touches nothing |
| `test_security_boundaries.py` | Security boundaries: subscription ownership proof (twenty barrier races plus a deterministic check that the ownership read holds the write lock), audit payload trimming, log-line injection, stored-pref and request-body bounds, rate-limit bucket isolation |
| `test_ssoT_labels.py` | Single source of truth for labels - `state.py` owns metric, event, and status vocabularies, `/api/config` exposes `metric_labels`/`event_labels`/`status_labels`, and the frontend redefines none of them (the status module keeps presentation only) |
| `test_startup_smoke.py` | Full application startup and shutdown completes with `MW_DISABLE_TESTS=1` and an isolated data directory |
| `test_streaming_bounds.py` | SSE assembly is bounded per event (`testing.max_event_bytes`, split-CRLF and CR-only normalization, no quadratic copy) and per stream (the `testing.max_stream_bytes` total decoded budget), the real-httpx `chunk_size` regression is pinned by an arrival-time test (a sub-64 KiB stream is no longer buffered until EOF), `_StreamState` keeps only per-chunk counts and estimates rather than raw delta text, provider JSON nesting at `json.loads`/the request-id walk becomes a durable provider failure instead of a dropped result, and a truncated gzip/deflate transport body is a `DecodingError` rather than a silently short document |
| `test_streaming_decode.py` | Bounded incremental decoding: a compressed read cannot allocate its expansion past the decoded piece cap (SSE reader and `read_capped_body`), gzip/deflate/identity decode identically, an unsupported coding is refused, the shared client advertises only the decodable codings, a deterministic protocol/budget breach is not retried (benchmark and health, flag stripped from the wire), CR-only SSE parses end to end, the success path reports computed availability, token timestamps are taken at transport arrival (not after tokenization), and the compact `array` stream state stays proportional to the byte budget |
| `test_structure.py` | Module/function size ratchet: production files (Python or shipped JavaScript) <=900 lines, test files <=700, production Python functions <=80, with an exact allowlist for current violations |
| `test_third_party_notices.py` | The notices cover everything the image redistributes: the installed set is derived from `package-lock.json` (dev entries excluded), so a new production dependency that nobody names fails the gate; each package is tied to the licence family it declares (Apache-2.0 cannot lean on the MIT text), the MIT grant itself, the vendored bundle names, and the runtime stage's copy of `LICENSE`/`THIRD_PARTY_NOTICES.md` are pinned |
| `test_tiktoken_cache.py` | The `o200k_base` encoding is pre-seeded in the image and cached per user on bare metal; a cold cache with a failing transport logs one remedy and falls back to chunk counts, while a warm cache uses the real encoder (both test paths avoid the network). A missing warm cache is a hard failure unless `MW_ALLOW_TIKTOKEN_SKIP=1`, and CI warms it before pytest |
| `test_toc_anchors.py` | Every internal markdown anchor link points to an existing heading |
| `test_tooling_docs_contract.py` | The brand gate leaves no `mw-brand-*` temp directory behind; `scripts/README.md` indexes `deploy/`, every util script, and resolves every path it names (negative probes included); DEVELOPMENT's structure and utility tables name the deploy and `pin_structure` tools |
| `test_transport_round11.py` | Round-11 `/api/metrics` representation invariants: a filtered body is labelled with the generation that actually produced it (a real write during the rebuild cannot pin it under a newer version), an archived entry never gains or carries `card_buckets` through `providers`, `detail_providers`, or the client projection, and an over-long `model` key is the declared 422 rather than the handler's 400 |
| `test_trend_contract.py` | Trend contract: R is gated by every final check (not the benchmark count), the provider median derives its direction from the signed/rounded value it reports, and `since_ts` is the first R-relevant check |
| `test_trust_boundaries.py` | A1 trust boundaries: lone surrogates in stored provider text, malformed chunks classified as provider failures (not internal bugs), bounded probe/error bodies, a favicon decompression bomb, a total metadata budget, and log sinks that cannot leak credentials or forge a record |
| `test_release_pipeline.py` | The shared CI verifier's nine API fixtures (wrong SHA, pull-request run, skipped/no job, pending/other-suite/third-party check, renamed job) plus the API-error exit and the newest-of-several-run selection, the repository pytest timeout default (600) with CI's stricter 60, `docker_oci_labels.sh` refusing anything but a full 40-hex commit, the real tag step moving `latest` only for a verified current main head and failing when `git ls-remote` fails, the dispatched-SHA and resolved-commit rules, and the pending-cancellation concurrency comments |
| `test_release_tooling.py` | The python job installs the hashed runtime before the dev tools, `check_runtime_lock.py` runs after them, the pip cache key covers the lock, dev tools are exact-pinned and tools-only, parity fails on a wrong/missing version but skips a platform-excluded marker, and the publish workflow releases only after the build with its digest, a bounded serialized write-scoped job, commit-order `make_latest` decision, and a runbook that documents the release-time CI re-verification. The data-directory owner contract covers both compose spellings (a `.yml` negative control is collected and rejected). The Latest lookup treats only HTTP 404 as "no previous release" and keeps the badge on every other unreadable answer |
| `test_vocabulary_contracts.py` | The JS consumers and Python owners agree for history sort keys and `field:` mappings (`db.sort_keys()`), chart views (`state.CHART_VIEWS`), notification prefs (`state.VALID_PREFS`), and the history record schema; fabricated drift fails |
| `test_webhook_log_redaction.py` | A webhook URL's path is a bearer token: success, non-2xx, and failure logs render only `security.url_origin()` (scheme://host[:port]), the same rule push endpoints use |
| `test_wire_failure_classification.py` | Wire failures (`RemoteProtocolError`, read/connect errors) are provider failures that produce a durable row, while a locally built invalid request (`LocalProtocolError`) stays an internal bug |
| `test_workflow_pipelines.py` | Workflow contracts: no pipe closes early under `pipefail`, every action (including local composite actions) is pinned to a 40-hex SHA with a version comment, every job is bounded (a remote reusable workflow must be SHA-pinned and allowlisted), exactly one release owner with no tag trigger (including a job-level `refs/tags/` condition) or retired `release.yml`, every workflow that creates a release calls the shared `scripts/util/verify_ci.py --mode release` (queries tested in `test_release_pipeline.py`), the build job verifies CI before it can move `latest` and carries `actions: read` + `checks: read` only, the release job needs the build and uses its digest, a manual dispatch does not release by default, no manual release-tag recipe survives in docs/tests, and every CI gate command is documented |
| `test_workflow_security.py` | Workflow privilege and escape contracts: one enumerator sees `*.yml` and `*.yaml` (a `.yaml` fixture is audited by every gate), `read-all`/`write-all`/`None` normalize without an `AttributeError` and a write scope outside the explicit allowlist names the job and scope, local composite actions are scanned for unpinned steps, a remote reusable workflow must be pinned and allowlisted, a REST `POST .../releases` counts as release creation, and a job-level `startsWith(github.ref, 'refs/tags/')` is a tag-triggered job |
| `test_batcher_wake.py` | A reloaded flush interval takes effect immediately: `set_flush_interval()` wakes the running loop instead of leaving the old sleep in force (3600 s → 0.01 s flushes inside a bounded wait), a retune during a flush coalesces into the next full wait instead of arming a second immediate flush, and `stop()` cancels the waiter and drains |
| `test_write_batcher.py` | `WriteBatcher` drain contract: a failed flush re-queues each row exactly once, ahead of rows added while it was in flight |
| `test_ws_broadcast_bounds.py` | WebSocket admission and bound contract: every send is bounded by `websocket.send_timeout_seconds`, a peer that stops reading is closed with 1013 while healthy clients still receive the message, a dropped-but-open socket stays charged to the global and per-IP caps until the endpoint exits, `close_all` spends one aggregate deadline (not N per-connection budgets), and the `testing` pulse inside `run_test()`'s global/provider gates releases its permits instead of parking the dispatcher |
| `test_chart_row_budget.py` | The one hard row ceiling on a chart or history window: `state.MAX_WINDOW_ROWS` is enforced by `cold_db._cold_rows` after the snapshot is pinned and before the first chunk is decoded, an oversized chart is a 400 in the builders' single-model error shape with the decode spy empty, a non-time history sort is refused while a timeline page under the same cap still answers, the window count runs inside the one read snapshot, a raw-only window (no chunks) is refused too, and a cap above the seeded rows still serves the recorded fixture bytes |
| `test_docs_csp.py` | The API documentation pages: `/api/docs`, `/api/redoc`, and `/docs/oauth2-redirect` are HTML with a docs-scoped CSP whose per-request nonce matches every inline script and rotates, the only third-party origin is the exact-version `swagger-ui-dist` 5.36.0 / `redoc` 2.5.4 asset path (never a floating major) with the self-hosted favicon and no Google Fonts, ReDoc alone may build its blob search worker, no page is granted `'unsafe-eval'`, and `/api/openapi.json` plus the app-shell and service-worker policies are unchanged |
| `test_health_readiness.py` | Readiness counts live models: an archived model keeps its cached `online` status but is excluded from `/health`, at runtime, after the startup sequence, and through the YAML `archived: true` reload path, so archiving the only reachable model answers 503 while unarchiving restores 200; every archive-map writer goes through `state.publish_archived_models()`/`unpublish_archived_model()` and refreshes the counter, and a static check refuses a direct archive-map mutation |
| `test_model_info_membership.py` | The registry owns `/api/model-info` membership: startup publishes only the loaded rows whose key is registered (a retained row for a removed model reaches neither cache nor API), the summary iterates the registry, `?model=` answers 404 for an unregistered key while its durable `model_info` row remains, and a registered model with only a probe observation still appears in both shapes |
| `test_notification_history_thread.py` | In-app history across the event-loop/worker-thread boundary: the sync `/api/notifications` reader takes one snapshot instead of iterating the live deque while a notification appends and cap-pops, the snapshot keeps the published entry complete, and a split recovery carries `display_type: partially_recovered` before the append makes it visible |
| `test_registry_isolation.py` | Ordered guard on the shared registry fixture: `conftest.restore_shared_state()` must restore both `state.model_registry` and `backend.models._registry_by_id`, so a fake registry member a test appends (and the index entry derived from it) is gone in the next test |
| `test_template_encoding.py` | Config display text is encoded once per destination: a hostile `app.name`/`app.description` (quotes, `</script>`, markup, `&`) still yields parseable manifest JSON, a valid service worker, and an inline script that cannot close its element while the page escapes text and attributes once; manifest icons, CSS `url(...)` references, and the service-worker icon/badge each carry their own `?v=`, and `.woff2` is served as `font/woff2` without the host mime database |

The table is checked against the tree by `test_docs_contract.py`: a tracked suite with no row fails, and a row naming a deleted file fails. Each test file includes a docstring describing the defect it locks.

### Continuous integration

`.github/workflows/ci.yml` runs four jobs on every push to `main`, every pull request targeting `main`, and manual dispatch:

| Job | Gates |
|-----|-------|
| `python` | Installs `requirements.lock` with `--require-hashes`, then the exact-pinned dev tools, then runs `python scripts/util/check_runtime_lock.py` to prove the tools moved no runtime package. Downloads the CSS the frontend job built, bootstraps `config/app.yaml` + `config/models.yaml` from the tracked examples, warms `o200k_base` into a step-local `TIKTOKEN_CACHE_DIR`, and runs `ruff check backend scripts`, `python -m compileall -q backend`, `python scripts/util/_check_imports.py` (no circular imports, including `from backend import x` forms), and `python -m pytest scripts/tests/ -v --timeout=60 --strict-config --strict-markers -ra` with `MW_DISABLE_TESTS=1`, `MW_RELEASE=1`, and the warmed `TIKTOKEN_CACHE_DIR`; `-ra` keeps every skip (the optional integration contract) visible |
| `lock` | Regenerates `requirements.lock` with the pinned uv release (`0.11.17`, via `astral-sh/setup-uv`). The helper compiles against the committed pins, so on an unchanged tree the result must match byte for byte; the job fails when the file is untracked or differs. It never passes `--upgrade` (refreshing the lock is a reviewed `--upgrade` change). It then runs `python -m pip download --require-hashes --no-deps -r requirements.lock` on Linux, which fetches every artifact so each hash is actually verified. The Docker job depends on this one, so a stale, untracked, or bad-hash lock cannot produce an image |
| `frontend` | `npm ci`, `node --check` on every ES module, the service worker, and the `tests/` harness (`.mjs` files including `tests/lib/`), a `--help` smoke of `tests/perf-test.mjs` and `tests/stress-ui.mjs` (no Playwright or network required), then `npm run build:css` to validate the Tailwind `@source`/`@theme` config, `python3 scripts/util/check_built_css.py frontend/tailwind.min.css` to require every used utility in the bundle, and uploads the bundle for the python job's `MW_RELEASE=1` run |
| `docker` | Full multi-stage image build (no push) with GitHub Actions layer cache, then a smoke run that asserts the image user is `appuser`, `/api/config` + `/` serve the app, the built Tailwind bundle is served and non-trivial, `/health` returns its JSON status, `/livez` returns 200 from inside the container, the `HEALTHCHECK` reaches `healthy` within a bounded poll, and the SynBad audit runtime is installed and loadable |

The publish workflow (`.github/workflows/docker-publish.yml`) is the single release owner. The operator procedure and the mirror/version runbook are in [DEPLOYMENT.md's release section](DEPLOYMENT.md#releasing-a-version). It triggers on `workflow_run` after the CI workflow completes successfully for a push to `main`, and on manual dispatch (`sha` builds an older commit deliberately and must be a full 40-hex commit id; `release`, default false, opts a dispatch into releasing). Every build checks out `SOURCE_SHA` - the manual `sha`, else `github.event.workflow_run.head_sha`, else `github.sha` - then resolves `RESOLVED_SHA` with `git rev-parse HEAD`; every image tag, OCI label, CI query, and release target names that resolved commit, so a ref can never become a false `sha-` tag or provenance label. `latest` is pushed only when the ref is exactly `refs/heads/main`, the commit is still the remote head, **and** that commit's own CI is verified. `scripts/util/verify_ci.py` owns that gate for both jobs: `--mode build` runs on every path (including a plain dispatch, which has no CI run behind it) and exits 0/1/2 for verified/unverified/API error, and the publish never fails on it - an unverified or unreadable result publishes `sha-` only with a `::notice::`/`::warning::` and a summary line; `--mode release` fails the release. A `git ls-remote` failure while checking the head fails the run instead of silently skipping `latest`. The `release` job `needs` that build, uses its digest output, and creates the GitHub release at the resolved commit with a computed version (`scripts/util/next_version.py`: `!`/`BREAKING CHANGE` major, conventional `feat` minor, everything else patch), grouped notes, and the immutable `Image:`, `Commit:`, and `Workflow run:` block; `make_latest` follows commit order, so an older commit released later never takes the Latest badge. Only HTTP 404 from the releases API means there is no previous release; any other unreadable answer creates the release without moving Latest and records a warning. Before creating anything it re-verifies CI for that commit through the same script: the commit needs a completed, successful CI run of that commit (a push or manual CI run, not a pull-request run) whose every job is green, and green `github-actions` check runs for those job names from that run's own check suite (the job set comes from the run, never a second list in the workflow). `workflow_run.conclusion` describes only the run that triggered the publish and a manual dispatch has none, so `release: true` cannot mint a version for an unverified commit; the step fails with the commit and the missing check instead. The build and release jobs carry `actions: read` and `checks: read` only for those queries. There is no `release.yml` and no tag-push trigger: a tag is an output, so it cannot bypass CI or the image publish. All actions are pinned to 40-hex commit SHAs with a `# vX.Y.Z` comment; Dependabot's `github-actions` updater rewrites both the SHA and the comment, so pinned actions still receive weekly updates. A red CI run is unfinished work: fix the root cause, rerun the full local gate, and push the fix.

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
- **Error handling**: Every `except` block must call `log_error(msg, exc)` or re-raise. Never bare `pass`. The default `exc=None` captures the current exception inside an `except` block; pass `False` explicitly when the message is the whole report and a traceback would only add noise (for example, a rejected config reload). Two global safety nets (`@app.exception_handler`, `loop.set_exception_handler`) catch anything missed.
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
2. `reload_config()` loads and validates every document and cross-document invariant **before** mutating anything, then updates the `c` namespace, `app_cfg`/`models_cfg`, and `model_registry`. A rejected file logs one ERROR naming the file and cause, leaves the last valid runtime config untouched (`c`, `app_cfg`, `models_cfg`, and `model_registry` are not partially applied), and the watcher keeps watching; saving a corrected file applies it without a restart.
3. `apply_db_changes()` syncs SQLite: deletes orphaned rows for removed models, upserts the new registry, and reconciles archive state (`archived: true` → manual archive, `archived: false` unarchives, removing the directive clears manual archives only, auto-archives persist with `archived_by: auto`). It seeds a `model_cache` entry for every added model (so `/api/metrics` and `/api/providers` agree before the first test) and prunes removed keys from `model_info_cache`. It returns `False` when the durable sync failed; the runtime config is already live.
4. On success, WS `{"type": "config_updated"}` is broadcast to all connected clients. If the runtime config applied but the database sync failed, the broadcast is `{"type": "config_updated", "applied": false, "error": "database sync failed"}`. A document rejected by validation broadcasts nothing.
5. The scheduler's wake event fires, rescheduling tests with the new intervals.
6. Provider favicons and model metadata are re-fetched.

Startup is different from a hot reload: an invalid initial document exits nonzero with `FATAL: config load failed at import time`, and a startup `apply_db_changes()` returning `False` exits with `FATAL: database registry sync failed at startup` before the cache and background tasks start. Config is mutated in-place so all modules holding references see a successful update immediately.

## Utility scripts

| Script | Purpose | Run command |
|--------|---------|-------------|
| `scripts/util/_check_imports.py` | Scans `backend/` for lazy imports and reports the no-circular-imports invariant (CI gate). Accepts an optional backend directory so tests can run it against a throwaway copy. | `python3 scripts/util/_check_imports.py [backend-dir]` |
| `scripts/util/check_brand_assets.py` | Verifies the icon set and social card exist at the expected sizes/references, then regenerates every derived asset from `docs/assets/mark-source.png` in a temporary tree and compares decoded pixels, so a recoloured or hand-edited image fails. Needs the dev tooling (`numpy`, `fonttools`, `brotli`) | `python3 scripts/util/check_brand_assets.py` |
| `scripts/util/check_built_css.py` | Release gate: the built/served Tailwind bundle defines every utility the frontend uses and its banner version equals `package-lock.json`'s resolved `tailwindcss`. `--url` checks the exact file a deployment serves | `python3 scripts/util/check_built_css.py [path]` or `--url URL` |
| `scripts/util/check_runtime_lock.py` | Proves every applicable `requirements.lock` entry is installed at the locked version; the CI python job runs it after installing the dev tools so a tool install cannot silently change the tested runtime | `python3 scripts/util/check_runtime_lock.py` |
| `scripts/util/compose_brand.py` | Regenerates the master mark, icons, maskable icon, push badge, social card, GitHub card, and README banner from `docs/assets/mark-source.png` | `python3 scripts/util/compose_brand.py [--only master,icons,og,banner,social]` |
| `scripts/util/docker_oci_labels.sh` | One owner for the image's OCI provenance labels (`revision`, `source`, `version`, `title`); the publish and no-push CI builds both consume its `labels` step output, so neither can drift from the other or from the Dockerfile defaults | `scripts/util/docker_oci_labels.sh` (CI step; prints `key=value` lines) |
| `scripts/util/next_version.py` | Computes the next release tag and notes from the mirrored commit messages: `!` before the colon or `BREAKING CHANGE` is major, conventional `feat` is minor, everything else patch; no tag starts at `v0.1.0`, malformed tags are ignored, an existing computed tag is refused, and a previous tag outside the released lineage falls back to the single released commit for the notes. Writes the tag and notes for the publish workflow's release job | `python3 scripts/util/next_version.py [--until SHA] [--notes-file PATH]` |
| `scripts/util/pin_structure.py` | Size-ratchet generator: re-pins `FILE_ALLOWLIST` and `FUNCTION_ALLOWLIST` in `scripts/tests/test_structure.py` from the measured tree, importing the test's own counters so every entry is the exact measurement. `--check` (default) exits 1 with a diff on drift; `--write` adds entries above a cap, removes entries at/below it, and is idempotent | `python3 scripts/util/pin_structure.py --check` (default) or `--write` |
| `scripts/util/regen_requirements_lock.py` | Regenerates `requirements.lock` from `requirements.txt` with the pinned uv resolution. Default mode compiles against the committed pins (byte-identical on an unchanged tree, what CI checks); `--upgrade` deliberately re-resolves every range to the newest allowed release | `python3 scripts/util/regen_requirements_lock.py [--upgrade]` |
| `scripts/util/restore_database.py` | Safe SQLite restore helper: removes a stale `metrics.db-wal`/`-shm` pair before a main-file restore. It never opens the main database with SQLite (opening it would replay the pair) and never writes or deletes it; its only access is one raw read-only 16-byte header check. It refuses while another process holds the database or either pair file open, refuses symlinked/non-regular entries, and re-checks each entry's identity before removal. Exit `0` removed/already clean, `1` refused/failed, `2` usage | `python3 scripts/util/restore_database.py [MAIN_DB] [--dry-run] [--yes]` |
| `scripts/util/scale_test_db.py` | Generates a synthetic SQLite database with configurable provider/model counts and history depth, plus the matching `config/*-scale-test.yaml`. `--data-dir` / `--config-dir` keep a run out of the deployment tree | `python3 scripts/util/scale_test_db.py --help` |
| `scripts/util/sync_github_tree.sh` | Rebuilds the public mirror lineage from `main`'s tree, deletions included, in a throwaway worktree. Its commit message is the release input: the publish workflow classifies it and creates the tag at the mirrored commit, so the script never tags or pushes a tag. `--retry` creates one empty commit when the tree is unchanged, so a message-only correction gets a new CI run; use it only when no release exists for the mirror tip | `scripts/util/sync_github_tree.sh [--dry-run] [--retry] ["commit message"]` |
| `scripts/util/verify_ci.py` | Commit-scoped CI verification for the publish workflow. `--mode release` fails on a definite negative (exit 1) or an unreadable API (exit 2); `--mode build` reports `verified`/`reason` outputs so an unverified commit publishes `sha-` only. Standard library + `gh` | `python3 scripts/util/verify_ci.py --mode release\|build [--sha SHA] [--github-output PATH]` |
| `scripts/util/verify_cold_store.py` | Read-only cold-tier verification: `--dry-run` asks the database which periods are due for folding, encodes each with the configured codec, decodes it, and compares every field of every row with the raw rows (nothing written, no temp table); `--audit` verifies every stored chunk's digest and re-derives `row_count`/`min_ts`/`max_ts`/`min_id`/`max_id`/`max_success_ts` from the decoded payload. Both open the database `mode=ro`; `--db PATH` overrides the configured data directory. A pre-v40 database with no `cold_chunks` table exits **3** from `--audit` (nothing to verify) instead of 1 (a damaged chunk) | `python3 scripts/util/verify_cold_store.py (--dry-run\|--audit) [--db PATH]` |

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
