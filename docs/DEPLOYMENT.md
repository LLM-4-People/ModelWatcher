# Deployment guide

This guide covers deploying ModelWatcher with Docker Compose, including nginx reverse proxy configuration.

## Table of contents

- [Prerequisites](#prerequisites) - Docker and Docker Compose
- [Docker compose setup](#docker-compose-setup) - Step-by-step deployment
  - [1. create a project directory](#1-create-a-project-directory) - Set up config files
  - [2. create environment and config files](#2-create-environment-and-config-files) - Download examples and edit
  - [3. pull and run](#3-pull-and-run) - Start the container
  - [4. check status](#4-check-status) - Monitor startup
- [Volume mounts](#volume-mounts) - Read-write config and data
- [Environment variables](#environment-variables) - Server bind, API keys, overrides
  - [Changing environment variables](#changing-environment-variables) - Requires container recreate
  - [Adding a new provider (operational workflow)](#adding-a-new-provider-operational-workflow) - Env var, recreate, then edit YAML
  - [Server bind](#server-bind) - HOST, PORT, FORWARDED_ALLOW_IPS, TZ, restart
  - [Provider API keys](#provider-api-keys) - Env var references via ${VAR_NAME} syntax
  - [Diagnostics](#diagnostics) - MW_DISABLE_TESTS
  - [Config overrides](#config-overrides) - MW_MODELS_YAML, MW_APP_YAML, etc.
- [Nginx reverse proxy](#nginx-reverse-proxy) - HTTPS termination and WebSocket proxying
- [Health check](#health-check) - Docker HEALTHCHECK polls /livez (liveness); /health is readiness, never a restart trigger
- [PWA and push notifications](#pwa-and-push-notifications) - VAPID, HTTPS, installation, push flow
  - [VAPID keys](#vapid-keys) - Auto-generated on first run
  - [HTTPS requirement](#https-requirement) - Required for web push
  - [Installing the PWA](#installing-the-pwa) - Browser install and background push
  - [Push notification flow](#push-notification-flow) - 7-step subscription lifecycle
- [Updating](#updating) - Pull latest image and restart
  - [Image tags](#image-tags) - Publish triggers and the tag scheme
- [Building from source](#building-from-source) - Use compose.modelwatcher.build.yaml for development
- [Scaling considerations](#scaling-considerations) - Single-process limits and tuning

## Prerequisites

- [Docker](https://docs.docker.com/get-docker/) (v24+ recommended)
- [Docker Compose](https://docs.docker.com/compose/install/) (v2+ recommended)

## Docker compose setup

### 1. create a project directory

```bash
mkdir modelwatcher && cd modelwatcher
mkdir -p config data
# The container runs as uid/gid 1000 and a bind mount keeps host ownership.
sudo chown 1000:1000 data
```

### 2. create environment and config files

Download the compose and env files:

```bash
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/compose.modelwatcher.yaml -o compose.modelwatcher.yaml
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/.env.example -o .env
chmod 0600 .env
```

Download the config templates:

```bash
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/config/app.yaml.example -o config/app.yaml
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/config/models.yaml.example -o config/models.yaml
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/config/audits.yaml.example -o config/audits.yaml
```

**Edit `.env`** - add your provider API keys:

```bash
DS_API_KEY=sk-your-deepseek-key
ANTHROPIC_API_KEY=sk-ant-your-anthropic-key
# ... one per provider referenced in models.yaml
```

**Edit `config/app.yaml`** - set your site URL and VAPID email:

```yaml
app:
  site_url: "https://your-domain.example.com"
  vapid_email: "mailto:you@your-domain.example.com"
```

**Edit `config/models.yaml`** - add your providers and models (see [CONFIGURATION.md](CONFIGURATION.md#modelsyaml)).

### 3. pull and run

```bash
docker compose -f compose.modelwatcher.yaml up -d
```

### 4. check status

```bash
docker logs -f modelwatcher
```

The dashboard is available at `http://localhost:8080`.

All runtime values (`PORT`, `restart`, `TZ`, `FORWARDED_ALLOW_IPS`, API keys) come from `.env`, not from inline `environment:` blocks.

## Volume mounts

| Mount | Mode | Purpose |
|-------|------|---------|
| `./config:/app/config:rw` | read-write | Config files. `config.py` strips `reset_epoch: true` from `models.yaml` in-place after processing. Hot-reloaded by `watchfiles` without container restart. A read-only mount is tolerated: the in-memory reset still applies and the rewrite is skipped with a warning. |
| `./data:/app/data:rw` | read-write | SQLite database (`metrics.db` + WAL files), VAPID keys, cached favicons. Must be writable by uid 1000 - see below. |

### The `data/` directory must be owned by uid 1000

The image runs as `appuser` (uid/gid 1000). A bind mount keeps the **host**
directory's ownership, and Docker creates a missing source directory as
`root:root 0755`. `backend.state` only does `mkdir(exist_ok=True)`, so it
succeeds against that root-owned directory; `db.init` then fails to create
`metrics.db` and the container exits on startup. Nothing in the Dockerfile can
chown a bind mount - it is a host prerequisite, not automation:

```bash
mkdir -p data
sudo chown 1000:1000 data
```

If you cannot chown the host directory (e.g. a root-squashed NFS share), run the
container as a user that can write there with `user: "<uid>:<gid>"` in a compose
override, and make the mount path writable by that uid instead.

## Environment variables

### Changing environment variables

Config changes in `./config/` are hot-reloaded by `watchfiles` without container restart. Environment variables (`.env`) are read by Docker Compose at container creation time, not at runtime. After editing `.env`, you **must recreate the container**:

```bash
docker compose -f compose.modelwatcher.yaml up -d
```



### Adding a new provider (operational workflow)

1. **Add the API key to `.env`**:
   ```bash
   NEW_PROVIDER_API_KEY=sk-your-key
   ```
2. **Recreate the container** so the new env var is available:
```bash
docker compose -f compose.modelwatcher.yaml up -d
```
3. **Edit `config/models.yaml`** - add the provider entry referencing `${NEW_PROVIDER_API_KEY}`:
   ```yaml
   providers:
     - name: "NewProvider"
       api_url: "https://api.newprovider.com/v1"
       api_key: "${NEW_PROVIDER_API_KEY}"
       models:
         - id: "model-name"
   ```
4. **Save** - the config watcher hot-reloads automatically. The new provider's models appear immediately and are tested on the next scheduler cycle. No restart needed.

> The order matters: the env var must be available before the config watcher resolves `${VAR_NAME}` references. If you edit `models.yaml` before recreating the container, the `${NEW_PROVIDER_API_KEY}` reference stays as a literal string until the next container recreation.

### Server bind

| Variable | Example | Description |
|----------|---------|-------------|
| `HOST` | `0.0.0.0` | Bind host (container-internal; always `0.0.0.0` for Docker) |
| `PORT` | `8080` | Bind port |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted proxy IPs for `X-Forwarded-*` headers. Set to your nginx proxy IP when behind a reverse proxy. |
| `TZ` | `UTC` | Timezone. `tzdata` is installed in the Docker image. Set to your local timezone (e.g. `America/Toronto`) for correct log timestamps. |
| `restart` | `unless-stopped` | Docker Compose restart policy. Must be set in `.env` (no fallback in compose file). |

### Provider API keys

Set one per provider referenced in `config/models.yaml` via `${VAR_NAME}` syntax. See [.env.example](../.env.example) for the variables the app reads (provider keys there are illustrative). Names must match the references in your `models.yaml`.

### Diagnostics

| Variable | Description |
|----------|-------------|
| `MW_DISABLE_TESTS` | Set to skip scheduler, model_info, favicons, config_watcher, and BroadcastBatcher tasks. For running diagnostics without triggering tests. |

### Config overrides

| Variable | Description |
|----------|-------------|
| `MW_MODELS_YAML` | Override models config file path |
| `MW_APP_YAML` | Override app config file path |
| `MW_AUDITS_YAML` | Override audits config file path |
| `MW_DATA_DIR` | Redirect all mutable state (SQLite database, VAPID keys, cached favicons). Relative paths resolve against the project root. |
| `MW_DB_NAME` | Override SQLite database filename (example: `metrics.db`) |
| `MW_BUILT_CSS_PATH` | Override built CSS path (example: `/opt/frontend/tailwind.min.css`) |
| `SYNBAD_BIN` | Override the SynBad CLI path used by audit tests (example: `/opt/node_modules/.bin/synbad`) |
| `TZ` | Timezone (set to `UTC` in the Dockerfile). `tzdata` is installed in the image. |

## Nginx reverse proxy

Example nginx configuration for HTTPS termination and WebSocket proxying:

```nginx
server {
    listen 443 ssl http2;
    server_name your-domain.example.com;

    ssl_certificate /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    # ModelWatcher backend
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";

        # HTTP/1.1 for chunked transfer and keep-alive
        proxy_http_version 1.1;
    }

    # WebSocket upgrade
    location /ws {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # WebSocket timeout (should exceed uvicorn --ws-ping-timeout of 90s)
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
```

Set `FORWARDED_ALLOW_IPS` to your nginx server's IP (e.g. `127.0.0.1` if nginx is on the same host) so uvicorn trusts the `X-Forwarded-*` headers.

## Health check

The Dockerfile includes a `HEALTHCHECK` that polls the `/livez` endpoint:

```dockerfile
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:${PORT:-8080}/livez').read()" || exit 1
```

`/livez` is a liveness probe: it returns `{"status": "alive"}` (200) while the process is serving requests and `{"status": "shutting_down"}` (503) once shutdown begins. It deliberately ignores provider state, so a provider outage does not make Docker restart an otherwise healthy container.

`/health` is the readiness probe: it returns `{"status": "healthy"}` (200) when the scheduler is alive, models exist, and at least one is online or degraded; otherwise 503. Use it for load-balancer or uptime checks, not as a container restart trigger.

Only a failing `/livez` (the Docker `HEALTHCHECK`) can restart the container; a failing `/health` must never be wired to a restart policy or an orchestrator restart.

Check container health:

```bash
docker inspect --format='{{.State.Health.Status}}' modelwatcher
```

## PWA and push notifications

ModelWatcher is an installable progressive web app (PWA). Push notifications require HTTPS and a valid VAPID configuration.

### VAPID keys

VAPID keys are auto-generated on first startup and stored in `data/vapid_private.pem` and `data/vapid_public.txt`. No manual setup needed.

If you need to regenerate them (e.g., after clearing `data/`), delete both files and restart the container.

### HTTPS requirement

Web push requires a secure context (HTTPS). The nginx reverse proxy configuration above handles TLS termination. If running without nginx (local development), `http://localhost` is also a secure context.

### Installing the PWA

Users can install the app via the browser's "Install app" / "Add to home screen" option. Once installed:
- The app runs in its own window (not a browser tab).
- Push notifications are delivered even when the app window is closed (browser-dependent).
- The service worker auto-updates the app on each deploy (force-reload with no stale content).

### Push notification flow

1. User opens the dashboard and clicks the notification bell.
2. Browser prompts for notification permission.
3. Browser creates a push subscription (requires installed PWA or open tab).
4. Subscription is sent to `POST /api/push/subscribe` with client ID and prefs.
5. Server stores the subscription in SQLite (`push_subscriptions` table).
6. On status change (offline, degraded, recovered), server sends push via VAPID.
7. Service worker receives the push and displays a system notification.

## Updating

Config changes in `./config/` are hot-reloaded by `watchfiles` without container restart. For code updates, pull the latest image:

```bash
docker compose -f compose.modelwatcher.yaml pull
docker compose -f compose.modelwatcher.yaml up -d
```

### Image tags

`.github/workflows/docker-publish.yml` builds the commit CI verified
(`github.event.workflow_run.head_sha` for a `workflow_run`, `github.sha`
otherwise), not from the default-branch head at run time, and applies
`sha-<commit>` with that same commit. Published tags:

| Trigger | Tags pushed |
|---------|-------------|
| CI success on `main` (`workflow_run`) **and that commit is still the remote `main` head** | `latest`, `sha-<commit>` |
| `v*.*.*` release tag push | `<tag>` (e.g. `v1.4.0`), `sha-<commit>` |
| manual dispatch on `refs/heads/main` at the current head | `latest`, `sha-<commit>` |
| manual dispatch on any other ref, or a stale CI re-run | `sha-<commit>` (plus `<tag>` for a tag ref) |

`latest` is pushed only when the ref is exactly `refs/heads/main` *and*
`SOURCE_SHA` equals the current remote `main` head; otherwise the run still
publishes its `sha-` tag and records the skipped `latest` in the job summary, so
a re-run of an old CI run can never move `latest` backwards. Release-tag builds
and manual dispatches do not wait for CI. Tag pushes bypass CI by design, so a
release tag must be cut from a commit whose CI run is already green - verify the
run for that SHA on the Actions tab before tagging. Pin a deployment with
`image: ghcr.io/llm-4-people/modelwatcher:v1.4.0` or a `sha-<commit>` tag when
you need the exact tested commit.

## Building from source

For local development or customization, use `compose.modelwatcher.build.yaml` instead of the pre-built image. This requires cloning the repository:

```bash
git clone https://github.com/LLM-4-People/ModelWatcher.git
cd ModelWatcher
cp compose.modelwatcher.build.yaml compose.modelwatcher.yaml
# Set up .env and config/ as described above
docker compose -f compose.modelwatcher.yaml up -d --build
```

The build-based compose mounts the full source tree read-only and enables uvicorn `--reload` for backend code changes. Config changes in `./config/` are hot-reloaded by `watchfiles` without container restart.

## Running without Docker (bare metal)

If you run the app directly on a host instead of using the Docker image:

```bash
git clone https://github.com/LLM-4-People/ModelWatcher.git
cd ModelWatcher
python3 -m pip install -r requirements.txt
npm install               # installs synbad (audit runner) + Tailwind (CSS build)
npm run build:css
# Set up .env and config/ as described above
python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8080 --loop uvloop
```

**Audits require `node_modules/.bin/synbad`** (installed by `npm install`, or set `SYNBAD_BIN`). Without it, audits silently skip - the scheduler logs a warning once per hour. If audits stop working (e.g., after `git clean -fdx` or a fresh clone), re-run `npm install`.

`routes.built_css()` serves `/opt/frontend/tailwind.min.css` first and falls back to `frontend/tailwind.min.css`, so a bare-metal run serves the local `npm run build:css` output without setting `MW_BUILT_CSS_PATH`.

## Scaling considerations

ModelWatcher is designed as a **single-process** application:

- **uvloop** - The event loop uses `uvloop` for high-performance async I/O.
- **`max_concurrent_tests`** (example: 50) - Limits total concurrent test tasks. This prevents overwhelming the httpx connection pool and remote provider APIs. The pool size is `server.http_pool_max` (example: 20).
- **Per-provider concurrency** - `concurrent_models` (example: 1) limits concurrent tests per provider. Most providers should be tested sequentially to avoid rate-limiting.
- **Connection limits** - `server.max_connections` (example: 10000) caps concurrent HTTP connections as a safety net; nginx should be the primary limiter.
- **Memory** - The `model_cache` holds all models in memory, including `recent_history` (capped to cover both test intervals). For large fleets, the 512M memory limit in the compose example may need adjustment.

For monitoring large numbers of models (>100), consider:
- Increasing `server.http_pool_max` and `testing.max_concurrent_tests` if your providers can handle the load.
- Increasing the container memory limit.
- Tuning `metrics.recent_history` (shorter = less memory per model).
