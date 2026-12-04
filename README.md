<p align="center">
  <img src="docs/assets/readme-banner.png" alt="ModelWatcher — a neon eye with a radar-dial iris, above the tagline Live stats &amp; benchmarks for AI models" width="100%">
</p>

# ModelWatcher

Real-time dashboard that monitors LLM API endpoints by periodically sending streaming completion requests and benchmarking them.

Live instance: <https://stats.ai4fun.dev>

## Table of contents

- [Features](#features) - What ModelWatcher does
- [Tech stack](#tech-stack) - Backend, frontend, database, real-time
- [Quick start (Docker compose)](#quick-start-docker-compose) - 6-step setup
- [Configuration](#configuration) - Three YAML config files
- [API](#api) - 16 REST endpoints, Swagger UI, ReDoc
- [Architecture](#architecture) - System design overview
- [Development](#development) - Local setup and testing
- [PWA and notifications](#pwa-and-notifications) - Installable app, push notifications
- [Contributing](#contributing) - Branch strategy, code style, PRs
- [Security](#security) - Vulnerability reporting, deployment hardening
- [License](#license) - MIT

## Features

- **Benchmarks** - Long streaming tests measuring TTFT, TPS, inter-token latency (ITL), stall/hiccup detection, batching, and tail latency
- **Health checks** - Lightweight requests verifying endpoint reachability and measuring TTFT only, running more frequently than benchmarks
- **Audits** - Automated compliance test suites for evaluating model quality; the only registered runner is [SynBad](https://github.com/synthetic-lab/synbad). `audits.yaml` is suite-name-keyed and its schema is suite-agnostic, but a new name needs its own runner and readiness check in `backend/audit.py` before it will run
- **Probes** - Capability detection tests for vision, tool use, structured output, cache support, and thinking/reasoning
- **WebSocket live updates** - Push-based real-time updates with no polling required for active connections
- **Push notifications** - Web Push API (VAPID) for offline and degraded alerts; webhook delivery with HMAC signing
- **Tier system** - Configurable quality tiers (five shipped: Excellent / Good / OK / Bad / Critical) with per-metric thresholds and composite C/S/R scores
- **Charts** - Chart.js time-scale charts with four views (speed, consistency, scores, health) and bucketed server-side aggregation
- **Lossless cold storage** - History older than a configurable raw window folds into compressed, digest-verified chunks (one per model, test type, and period); the raw rows are removed in the same transaction, every history reader unions both tiers, and `metrics.retention_days: null` keeps live history forever
- **Hot-reload** - Configuration changes (providers, intervals, thresholds) take effect without a server restart
- **Zero-touch releases** - A green CI run for the exact commit makes the `build-and-push` job publish the container image (`sha-<commit>` on every verified build, plus the image `latest` tag only while that commit is the remote `main` head); the release job computes the next version from the commit, creates the GitHub Release and its version tag, and moves the Release "Latest" badge only when the previous release's commit is an ancestor of the released commit on the default branch, so a host can follow the image without a manual pull
- **PWA** - Installable progressive web app with background push notifications and service-worker-based auto-update. The service worker is push-only (no fetch handler), so it never caches page content

## Tech stack

| Layer | Technology |
|-------|-----------|
| Backend | Python 3.13, FastAPI, uvicorn (uvloop) |
| Database | SQLite with WAL mode |
| Frontend | Vanilla JS (ES modules, no bundler), HTML |
| Charts | Chart.js (loaded locally, not CDN) |
| Styling | Tailwind CSS v4 (CSS-native config, no `tailwind.config.js`) |
| Real-time | WebSocket (FastAPI `WebSocket`) |

## Quick start (Docker compose)

**1. Create a directory for your config**

```bash
mkdir modelwatcher && cd modelwatcher
mkdir -p config data
sudo chown -R 1000:1000 data
```

The image runs as `appuser` (uid 1000), so it cannot create the SQLite database in a `data/` directory owned by another uid. See [data directory ownership](docs/DEPLOYMENT.md#the-data-directory-must-be-owned-by-uid-1000) for the rationale and alternatives.

**2. Download the compose and env files**

```bash
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/compose.modelwatcher.yaml -o compose.modelwatcher.yaml
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/.env.example -o .env
chmod 0600 .env
```

**3. Download the config templates**

```bash
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/config/app.yaml.example -o config/app.yaml
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/config/models.yaml.example -o config/models.yaml
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/config/audits.yaml.example -o config/audits.yaml
```

**4. Edit config files**

- `.env` - add your provider API keys
- `config/app.yaml` - set `app.site_url` and `app.vapid_email`
- `config/models.yaml` - add your providers and models

**5. Pull and run**

```bash
docker compose -f compose.modelwatcher.yaml up -d
```

**6. Check status**

```bash
docker logs -f modelwatcher
```

The dashboard is available at <http://localhost:8080>. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the full deployment guide including nginx reverse proxy configuration.

## Configuration

ModelWatcher uses three YAML config files in `config/`:

| File | Purpose |
|------|---------|
| `app.yaml` | Runtime tuning - intervals, thresholds, notifications, color tiers, scores |
| `models.yaml` | Provider definitions - API URLs, keys, model lists |
| `audits.yaml` | Audit suite definitions - SynBad test configurations |

Example files are provided (`*.example`). See [docs/CONFIGURATION.md](docs/CONFIGURATION.md) for the complete field reference.

## API

16 REST endpoints across 7 tags. Interactive docs are available at runtime:

- **Swagger UI**: `/api/docs`
- **ReDoc**: `/api/redoc`
- **OpenAPI JSON**: `/api/openapi.json`

See [docs/API.md](docs/API.md) for the full reference. All errors return a uniform `{"error": "message"}` format, including 422 validation errors, 404s, and the generic 400 FastAPI returns for a body its own parser cannot decode.

## Architecture

```
config/*.yaml ──► reload_config() ──► model_registry
                                        │
                          scheduler ────┘│ (per-model due checks)
                              │         │
                    ┌─────────┴─────────┴─────────┐
                    ▼                            ▼
              stream_test()                  run_probe/audit()
              (SSE parsing)                       │
                    │                            │
                    ▼                            ▼
              compute_stream_metrics ──► record_result_async()
                                                │
                              ┌─────────────────┤
                              ▼                 ▼
                        SQLite (WAL)      model_cache (in-memory)
                              │                 │
                              └────────┬────────┘
                                       ▼
                              /api/metrics (ETag cached)
                                       │
                                       ▼
                              WebSocket broadcast ──► Frontend
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the system design document covering the four test types, streaming flow, module graphs, and SQLite schema.

## Development

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for local setup, project structure, testing, and conventions.

**Brand assets** - Logo, icon, and color usage are documented in [docs/BRAND.md](docs/BRAND.md).

**Observability** - All backend logging goes through the `log` logger and `log_error()` in `backend/state.py`. Browser errors go through `logError()` and are reported to `POST /api/client-error`.

**Quality** - The audit record, fix approach, and verification gate are in [docs/QUALITY.md](docs/QUALITY.md).

**Product** - The operator this dashboard serves, what it is for, and its constraints are in [PRODUCT.md](PRODUCT.md).

## PWA and notifications

ModelWatcher is an installable progressive web app (PWA):

- **Install** - Use the browser's "Install app" / "Add to home screen" option. The app runs full-screen with its own window.
- **Background push** - Push notifications (offline, degraded, recovery alerts) require the app to be installed or the browser tab to be open. The service worker receives push events even when the tab is closed (browser-dependent; some browsers require installation).
- **Auto-update** - The service worker force-reloads all clients on deploy. No stale content is served because the service worker has no fetch handler (it never caches page content).
- **Push prerequisites** - HTTPS is required for web push (the VAPID protocol needs a secure context). Set `app.site_url` and `app.vapid_email` in `config/app.yaml`. VAPID keys are auto-generated on first run and stored in `data/vapid_private.pem` + `data/vapid_public.txt`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for branch strategy, code style, testing, and pull request guidelines.

## Security

See [SECURITY.md](SECURITY.md) for supported versions, vulnerability reporting, and deployment security considerations.

## License

[MIT](LICENSE)

Bundled third-party components keep their own licenses: Inter is OFL-1.1, and Chart.js, chartjs-adapter-date-fns, and date-fns are MIT. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
