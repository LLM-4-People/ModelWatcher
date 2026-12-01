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
  - [The data/ directory must be owned by uid 1000](#the-data-directory-must-be-owned-by-uid-1000) - Bind-mount ownership prerequisite
  - [Database backups and the live file](#database-backups-and-the-live-file) - WAL-safe copy and restore rules
- [Environment variables](#environment-variables) - Server bind, API keys, overrides
  - [Changing environment variables](#changing-environment-variables) - Requires container recreate
  - [Required config keys and hot reload](#required-config-keys-and-hot-reload) - Add new required keys before pulling
  - [Adding a new provider (operational workflow)](#adding-a-new-provider-operational-workflow) - Env var, recreate, then edit YAML
  - [Server bind](#server-bind) - HOST, PORT, FORWARDED_ALLOW_IPS, TZ, restart
  - [Provider API keys](#provider-api-keys) - Env var references via ${VAR_NAME} syntax
  - [Diagnostics](#diagnostics) - MW_DISABLE_TESTS
  - [Config overrides](#config-overrides) - MW_MODELS_YAML, MW_APP_YAML, etc.
- [Nginx reverse proxy](#nginx-reverse-proxy) - HTTPS termination and WebSocket proxying
- [Health check](#health-check) - Docker HEALTHCHECK polls /livez (liveness); /health is readiness, never a restart trigger
  - [Verify the served CSS after a deploy](#verify-the-served-css-after-a-deploy) - Check the exact file the server serves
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

All runtime values (`PORT`, `restart`, `TZ`, `FORWARDED_ALLOW_IPS`, the optional `UVICORN_WS_PING_*` overrides, API keys) come from `.env`, not from inline `environment:` blocks.

## Volume mounts

| Mount | Mode | Purpose |
|-------|------|---------|
| `./config:/app/config:rw` | read-write | Config files. `config.py` strips `reset_epoch: true` from `models.yaml` in-place after processing. Hot-reloaded by `watchfiles` without container restart. A read-only mount is tolerated: the in-memory reset still applies and the rewrite is skipped with a warning. |
| `./data:/app/data:rw` | read-write | SQLite database (`metrics.db` + WAL files), VAPID keys, cached favicons. Must be writable by uid 1000 - see below. |

### The `data/` directory must be owned by uid 1000

The image runs as `appuser` (uid/gid 1000). A bind mount keeps the **host**
directory's ownership, and Docker creates a missing source directory as
`root:root 0755`. `backend.state._ensure_private_dir()` creates `data/` with
mode `0700` and then explicitly chmods it (so an existing 0755 directory
converges at startup) and logs when it cannot; against a root-owned bind mount
that chmod fails, `db.init` cannot create `metrics.db`, and the container exits
on startup. Nothing in the Dockerfile can chown a bind mount - it is a host
prerequisite, not automation:

```bash
mkdir -p data
sudo chown 1000:1000 data
```

If you cannot chown the host directory (e.g. a root-squashed NFS share), run the
container as a user that can write there with `user: "<uid>:<gid>"` in a compose
override, and make the mount path writable by that uid instead.

### Database backups and the live file

`data/metrics.db` is a WAL-mode SQLite database with one writer process. Never
open the live file with a second process (a shell `sqlite3`, a backup script, a
second app instance): a direct client that renames or deletes the `-wal`/`-shm`
pair leaves the running process holding the old files while new connections
short-read through the stale shared-memory header, and the app then answers
`SQLITE_IOERR "disk I/O error"` until it recovers. The server detects the
replacement by file identity and heals itself (checkpoint, close every
connection, reopen one fresh generation), but the safe workflow is not to
replace the files at all:

- take a consistent copy with SQLite's own mechanism — `VACUUM INTO '/path/copy.db'`
  or the backup API from a process that opens the database read-only and closes
  it promptly — rather than `cp` of a live `metrics.db` plus WAL;
- stop the container before restoring a database file, and start it after;
- restore the main file only together with its own `-wal`/`-shm` (or remove that
  pair first): the pair describes the previous database, so the server refuses
  to start rather than let SQLite apply its stale frames. The boot message names
  all three paths and the repair;
- keep uvicorn `--reload` to development hosts. A reload supervisor can open a
  second writer against the same file, which is exactly the replacement the
  guard has to recover from.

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
| `UVICORN_WS_PING_INTERVAL` | `30` | WebSocket ping interval in seconds. Owned by the image's `ENV` block (`UVICORN_WS_PING_INTERVAL=30 UVICORN_WS_PING_TIMEOUT=90`); uvicorn's CLI reads the `UVICORN_*` names directly, so the CMD passes no ping flags. Override only if a proxy needs a different keepalive. |
| `UVICORN_WS_PING_TIMEOUT` | `90` | Seconds a client may miss pongs before uvicorn closes the socket. Same owner as above; must stay below the reverse proxy's `proxy_read_timeout`. |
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

        # WebSocket timeout (should exceed UVICORN_WS_PING_TIMEOUT, 90 s by default)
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

`/livez` is a liveness probe: it returns `{"status": "alive"}` (200) while the process is serving requests and `{"status": "shutting_down"}` (503) once shutdown begins. It deliberately ignores provider state, so a provider outage never marks the container itself unhealthy.

`/health` is the readiness probe: it returns `{"status": "healthy"}` (200) when the scheduler is alive, models exist, and at least one is online or degraded; otherwise 503. Use it for load-balancer or uptime checks, not as a container restart trigger.

The `HEALTHCHECK` only records `docker inspect --format='{{.State.Health.Status}}'` for monitoring and alerting: Docker's `restart:` policy (the `${restart}` value in both compose files) acts on the container's process exit status, not on health. So a failing `/livez` restarts nothing, and a hung-but-running container stays up indefinitely while showing `unhealthy`. If a restart is actually wanted, give the job to a mechanism that consumes health - a Kubernetes liveness probe, a health-watching sidecar such as `autoheal`, or a systemd unit's `WatchdogSec` heartbeat - never to compose's `restart:` and never to `/health` (readiness).

Check container health:

```bash
docker inspect --format='{{.State.Health.Status}}' modelwatcher
```

### Verify the served CSS after a deploy

`routes.built_css()` serves the file named by `MW_BUILT_CSS_PATH` (the image
builds it to `/opt/frontend/tailwind.min.css`), not the copy in the source tree.
A stale image therefore serves CSS that is missing classes the current
`index.html`/JS uses, and the page renders incorrectly with no server error.
Check the exact bytes the deployment serves after every release:

```bash
python3 scripts/util/check_built_css.py --url https://your-domain.example.com/frontend/tailwind.min.css
```

The checker compares the banner version with `package-lock.json`'s resolved
`tailwindcss` version and fails (exit 1) listing every utility literal the app
uses (`frontend/index.html` and `frontend/js`, excluding vendored libraries)
that the served CSS does not define. CI runs the same check against the freshly
built `frontend/tailwind.min.css` after `npm run build:css`, so a release image
cannot ship the artifact this catches. The image build also runs
`python3 scripts/util/check_built_css.py /opt/frontend/tailwind.min.css` in the
final stage after `frontend/` and the builder artifact are copied (`package.json`,
`package-lock.json`, and that one script are copied under `/app`, and
`.dockerignore` admits only the script), so `docker build` itself fails when the
bundle's Tailwind version differs from the lock or a used utility has no
selector. The served live bundle is still 4.2.4 until the round-9 image is
deployed; the post-deploy `--url` check remains the final proof.

## PWA and push notifications

ModelWatcher is an installable progressive web app (PWA). Push notifications require HTTPS and a valid VAPID configuration.

### VAPID keys

VAPID keys are auto-generated on first startup and stored in `data/vapid_private.pem` and `data/vapid_public.txt`. No manual setup needed. The private key is written with mode `0600` and an existing key's mode is repaired on load; the public key stays readable. The `data/` directory itself is forced to `0700` at startup.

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

### Zero-touch updates (systemd timer or cron)

`scripts/deploy/update.sh` + `scripts/deploy/install.sh` turn the two commands
above into a reversible host schedule. Both shipped compose files set
`stop_grace_period: 60s` (and the updater stops with the same `-t 60`), so the
lifespan has time to drain the write batcher, close SQLite, and checkpoint the
WAL before Docker escalates. With the default `--schedule systemd` the installer
writes the units, enables the timer, and runs the first update synchronously (so
the switch is visible) unless `--no-first-run` is passed. `OnActiveSec=2min`
schedules the first tick two minutes after the timer is activated — not two
minutes after boot — so installing on a host that has been up for hours still
gets the delay `--no-first-run` promises. After that, `OnUnitActiveSec` repeats
every `--interval` (default `5min`, 30 s jitter). Re-running the installer
restarts the timer, so the two-minute delay is measured from that install rather
than from an earlier activation. The timer is monotonic: there is no
`OnCalendar` and no `Persistent=true`, so a tick missed while the host was down
is not caught up; the next activation starts a fresh two-minute delay. Cron mode
has the same property naturally: a run missed while the host was down is not
replayed.

```bash
sudo scripts/deploy/install.sh \
  --compose-file /path/to/compose.modelwatcher.yml \
  --project jadorais \
  --service modelwatcher
```

With `--schedule cron` the installer writes one tagged block into the invoking
user's crontab (no `sudo`, and it refuses to run as root because root's crontab
is the wrong one), rounds `--interval` up to whole minutes and then to whole
hours/days so the schedule never runs more often than requested, and appends
update output to `${XDG_STATE_HOME:-$HOME/.local/state}/modelwatcher/update.log`
(`--log PATH` overrides). It then runs the same first update synchronously.

```bash
scripts/deploy/install.sh --schedule cron \
  --compose-file /path/to/compose.modelwatcher.yml \
  --project jadorais \
  --service modelwatcher
```

Build mode only acts when `origin/main` has moved or the previous attempt did
not finish; image mode pulls every tick and acts only when the image digest
changes.

The service runs as the deploying user (with the `docker` group), not root, so
git objects and build files keep their owner. No extra container and no
`docker.sock` mount are involved. In systemd mode every preflight command runs
as that user with `sudo -H` (that user's `HOME`, not root's),
`GIT_TERMINAL_PROMPT=0` and the askpass helpers disabled, under a 30 s timeout —
a private remote therefore fails with an actionable credential message instead
of waiting at a username prompt. Cron mode already runs as that user, so it
calls the same commands with the same prompt suppression and the scheduled
`MW_CRON_PATH`, which is also the path the installed job uses. The updater
holds `.git/modelwatcher-update.lock` for its whole run; a second tick exits 0
with "another update is already running; skipping". The default lock is never in
`/tmp`, and a pre-created symlink is refused rather than followed.

What one tick does in build mode (the default), in order:

1. Resolve the compose file read-only with `compose config --quiet`. A missing
   `env_file`, an unreadable `.env`, or broken YAML exits 1 here, before any git
   mutation.
2. Fetch `origin/<branch>` (skipped under `MW_DRY_RUN=1`) and compare the
   fetched commit with the success marker in
   `.git/modelwatcher-update.deployed`. The marker is trusted only when `HEAD`
   is also that commit: a local commit, a reset onto an unrelated commit, or a
   rewritten origin is refused with `HEAD ... is not an ancestor of origin/...`
   (exit 1, no restart) instead of being reported as already deployed. A failed
   build or start leaves the marker behind, so the next tick retries.
3. Refuse modified tracked files, even when the marker matches: with a bind
   mount those edits are live, and with a build they were baked into the
   running release. Config files are gitignored and never block it.
4. CI gate. With a GitHub origin (or `--github-repo`), only a `success`
   conclusion deploys. `cancelled`, `failure`, `timed_out`, `neutral`,
   `skipped`, `action_required`, a missing run, a pending run, and an
   unreadable API response all print "waiting for the next tick" and exit 0
   without merging or building. The gate reads the GitHub Actions API
   (`actions/workflows/<MW_CI_WORKFLOW>/runs?head_sha=<commit>&per_page=1`);
   **a Gitea or other non-GitHub origin cannot provide it**, so the installer
   detects that and disables the gate with a warning. `--no-ci-gate` disables
   it explicitly.
5. `git merge --ff-only`. An untracked file that the incoming commit would
   overwrite fails the merge loudly; the marker stays behind and nothing is
   built or restarted.
6. `docker compose build`. A failure leaves the running container untouched.
7. Snapshot the service's own running image for the tag-reference rollback
   (`compose images -q <service>` for the image id, plus the container's
   `Config.Image`; `config --images` without a service would pick the first
   service in the project). The snapshot is a `docker tag` of the image id, so
   it applies when `Config.Image` is a tag; a digest-pinned reference is image
   mode's case. Stop with `-t 60` so the lifespan drains the write batcher and
   closes SQLite (checkpointing the WAL), then `up -d --no-deps --wait`. A stop
   failure is a warning, not a failed update.
8. On a failed start **or health check**, retag the snapshot back to the
   container's `Config.Image` reference and recreate the service. With no prior
   image, or a digest-pinned `Config.Image` that cannot be retagged, the
   rollback is a logged no-op. The marker is written only after a successful
   start and health check; a rollback keeps the previous marker, so the next
   tick retries the release. (Build mode does not move `HEAD` back: the
   checkout stays at the fetched commit and the next tick retries that commit's
   build.)

The health URL defaults to `http://127.0.0.1:8080/livez`; `--health-url none`
disables the check.

#### Image mode (published image, no git)

`--mode image` deploys the digest of the compose service's `image:` instead of a
commit. The updater pulls on every tick, compares
`docker image inspect --format '{{index .RepoDigests 0}}' <service image>` with
the marker, and:

- **unchanged digest** — logs `already deployed <digest>` and exits 0 without
  stopping or recreating the container;
- **changed digest** — before the pull, captures the running container's image
  id and RepoDigest (a missing container means there is no rollback target);
  after the pull and before stopping, it records them in
  `.git/modelwatcher-update.deployed.rollback`. It then stops with the same
  60 s grace, starts with `up --wait`, runs the health check, and writes the
  digest to `.git/modelwatcher-update.deployed` only after success. The
  rollback record is removed after the marker is written, and a tick that finds
  the digest already deployed removes a stale record.

No `git fetch`, merge, dirty-tree, or CI check runs in this mode; the deployed
identity is the image digest. `MW_BRANCH` must be `-` (the updater refuses a
branch with a configuration error). The installer sets it automatically and
warns if `--branch` is passed. A failed pull leaves the running container and
marker untouched.

On a failed start or health check the updater restores the image id it
captured before the pull:

- for a tag reference (`repo:tag`), `docker image tag <previous-id> <repo:tag>`
  moves the compose tag back to the previous image;
- for a digest reference (`repo@sha256:...`), a digest cannot be retagged, so
  the updater tags the previous id as `<project>-<service>:rollback` and adds a
  one-run compose override (`services.<service>.image: <rollback-tag>`) for
  the recreate.

Either path recreates with
`docker compose ... up -d --no-deps --force-recreate --wait` and re-runs the
health check. If the restored container becomes healthy, the updater exits 1
naming the new and previous digests; if the restore itself fails, it exits 1
naming both and saying the rollback failed. The marker is unchanged in both
cases, so the next tick retries the release. With no previous running container
there is nothing to restore: the failure names the new digest, logs that no
previous image was available, leaves the marker unchanged, and the next tick
retries. The one-run compose override is deleted after the attempt. The restore
uses the captured local image id and does not re-pull, so an external prune
that removes that image between capture and restore fails the rollback and is
reported with both digests. Published images carry
`org.opencontainers.image.revision`, `source`, and `version` labels, and in
image mode the updater prints the revision of the image it deploys or restores
(or `revision unknown` when the label is absent).

Image mode requires a **registry-backed** identity: the service's `image:` must
resolve after the pull to an image with a `RepoDigests` entry. A build-only
service (no `image:`), a local-only tag whose inspect returns no `RepoDigests`,
or a `docker compose pull` that reports `Skipped` / `No image to be pulled` is
refused with exit 2 — naming the compose file and service — before anything is
stopped, tagged, or started. A local build belongs in `--mode build`.

The image must be rebuilt and republished for the `exec uvicorn` CMD fix. With
`sh -c` as PID 1, `sh` does not forward SIGTERM, so Docker waits the full 60 s
stop grace and sends SIGKILL; the lifespan never drains the write batcher,
closes SQLite, or checkpoints the WAL. A container still running an image built
before that change keeps hitting the 60 s SIGKILL until the new image is
deployed. The current `Dockerfile` ends with
`CMD ["sh", "-c", "exec uvicorn ..."]` and no `--reload`.

```bash
sudo scripts/deploy/install.sh \
  --compose-file /path/to/compose.modelwatcher.yml \
  --project jadorais \
  --service modelwatcher \
  --mode image
```

The compose service must use `image:` (not `build:`) and mount only the state it
needs. The shipped `compose.modelwatcher.yaml` is the reference:

```yaml
services:
  modelwatcher:
    image: ghcr.io/llm-4-people/modelwatcher:latest
    env_file: .env
    volumes:
      - "./config:/app/config:rw"
      - "./data:/app/data:rw"
```

Do **not** bind-mount the whole checkout over `/app` in image mode: it would
shadow the image's code with the (possibly older) checkout. Config and data are
the only writable state. Use `latest` to follow every publish, or a `sha-*` tag
to pin a release. The package is public, so an anonymous `docker pull` needs no
registry credentials; image mode runs no git command, so a checkout without
working git credentials is enough. The scheduled job still runs from the
checkout that holds the deploy scripts and the marker/lock (`.git/`).

`MW_DRY_RUN=1` in either mode prints every mutating command with a `DRY-RUN:`
prefix and performs no fetch, pull, merge, build, tag, stop, start, or health
request. In build mode it reports on the already-fetched `origin/<branch>`
(a dry run does not fetch; run `git fetch` first to preview an unpulled commit).
`MW_FORCE=1` rebuilds/recreates even when the identity already matches.

```bash
journalctl -u modelwatcher-update.service -f     # logs
systemctl disable --now modelwatcher-update.timer  # pause
sudo scripts/deploy/install.sh --uninstall        # remove the units
scripts/deploy/install.sh --schedule cron --uninstall  # remove the cron entry
```

### Required config keys and hot reload

`config/app.yaml` is validated as a whole and every key is required — the code
has no silent defaults. Because the config watcher hot-reloads on save, a release
that adds a required key makes the running server reject the new document: the
watcher logs one `FATAL: invalid config hot-reload rejected` error naming the file
and cause, keeps serving the last valid configuration, and keeps watching.
Correcting the file and saving again applies it without a restart. Startup is
still fail-fast: a process with no valid config at boot exits nonzero with
`FATAL: config load failed at import time`. The previous config is never
partially applied. Before updating a deployment that keeps
its own `config/` directory, diff it against the tracked template and add new keys
first (the validation contract is documented in
[CONFIGURATION.md](CONFIGURATION.md#auditsyaml) and the rest of that reference):

```bash
python3 - <<'PY'
import yaml
def keys(d, pre=""):
    out = set()
    for k, v in d.items():
        out.add(pre + k)
        if isinstance(v, dict):
            out |= keys(v, pre + k + ".")
    return out
example = yaml.safe_load(open("config/app.yaml.example"))
live = yaml.safe_load(open("config/app.yaml"))
print("add these keys before deploying:", sorted(keys(example) - keys(live)))
PY
```

A missing or invalid key aborts startup with a message naming the key, so the
failure is visible in the container logs rather than degrading silently.

Recent releases added two required keys. Round 5 added `metrics.write_batch_max_pending` (the hard cap for buffered plus in-flight SQLite writes, which must be `>=` `metrics.write_batch_max_buffer`); round 8 adds `metrics.archived_retention_days`, the bound on archived-model history (`null` keeps it forever, which is the round-7 behavior, and a positive day count prunes it). Add both to a deployment's `config/app.yaml` before pulling a release that requires them.

A schema migration runs inside `db.init()` at process start, so it does not apply on a hot reload: the additive, nullable ones take effect on the next server start, and startup derives any legacy values. Round 5 added v35 (`model_state.degraded_since`). Round 7 added v36 (`model_state.write_seq`, the write-ordering guard) and v37 (`drop_unused_indexes_final`), and `db.init()` also enforces the unused-index end state (`db.UNUSED_INDEXES`) on every boot after migrations, so a database that once recreated `idx_results_provider_ts` or `idx_results_model_ts` converges without waiting for a new ledger version. Round 8 adds v38 (`type_index_tiebreak`, converging `idx_results_model_type_ts` on `(model_key, test_type, ts_epoch DESC, id DESC)`; `db.ensure_type_index()` re-checks the shape on every boot) and v39 (`last_result_id`, the nullable `model_state` watermark that lets startup trust a matching state row instead of replaying every retained row; the first boot after v39 replays once because every watermark is NULL). The boot is intentionally fail-loud: if the `write_seq` column or a `DROP INDEX`/index rebuild cannot be applied (a read-only, locked, or corrupt database), the process refuses to start instead of running without the guard. Until the restart the new code runs against the older schema only as far as it explicitly does.

### Image tags

`.github/workflows/docker-publish.yml` builds the commit CI verified
(`github.event.workflow_run.head_sha` for a `workflow_run`, `github.sha`
otherwise), not from the default-branch head at run time, and applies
`sha-<commit>` with that same commit. Published tags:

| Trigger | Tags pushed |
|---------|-------------|
| CI success on `main` (`workflow_run`) **and that commit is still the remote `main` head** | `latest`, `sha-<commit>` |
| `v*.*.*` release tag push, after `release.yml` runs the full CI workflow | `<tag>` (e.g. `v1.4.0`), `sha-<commit>` |
| manual dispatch on `refs/heads/main` at the current head | `latest`, `sha-<commit>` |
| manual dispatch on any other ref, or a stale CI re-run | `sha-<commit>` (plus `<tag>` for a tag ref) |

`latest` is pushed only when the ref is exactly `refs/heads/main` *and*
`SOURCE_SHA` equals the current remote `main` head; otherwise the run still
publishes its `sha-` tag and records the skipped `latest` in the job summary, so
a re-run of an old CI run can never move `latest` backwards. A tag push triggers
`.github/workflows/release.yml`, whose `verify` job calls the same CI workflow a
`main` push runs; the GitHub release and the image publish (through the reusable
`docker-publish.yml`) wait for it, so a tag cannot publish without the
python/lock/CSS checks. A manual dispatch remains an operator-controlled
rebuild and does not wait for CI. Pin a deployment with
`image: ghcr.io/llm-4-people/modelwatcher:v1.4.0` or a `sha-<commit>` tag when
you need the exact tested commit.

The image itself is reproducible from pinned inputs: both base images are
pinned to multi-arch manifest-list digests, Python dependencies install only
from `requirements.lock` with `--require-hashes`, and Node comes from the
official tarball pinned by `NODE_VERSION` and checked against `SHASUMS256.txt`.

## Building from source

For local development or customization, use `compose.modelwatcher.build.yaml` instead of the pre-built image. This requires cloning the repository:

```bash
git clone https://github.com/LLM-4-People/ModelWatcher.git
cd ModelWatcher
cp compose.modelwatcher.build.yaml compose.modelwatcher.yaml
# Set up .env and config/ as described above
docker compose -f compose.modelwatcher.yaml up -d --build
```

The build-based compose is for development: it mounts the full source tree read-only and enables uvicorn `--reload` for backend code changes (development only — the published image has no `--reload`). Config changes in `./config/` are hot-reloaded by `watchfiles` without container restart.

## Running without Docker (bare metal)

If you run the app directly on a host instead of using the Docker image:

```bash
git clone https://github.com/LLM-4-People/ModelWatcher.git
cd ModelWatcher
python3 -m pip install --require-hashes -r requirements.lock
npm install               # installs synbad (audit runner) + Tailwind (CSS build)
npm run build:css
# Set up .env and config/ as described above
python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8080 --loop uvloop
```

The Docker image exports `UVICORN_WS_PING_INTERVAL=30` and `UVICORN_WS_PING_TIMEOUT=90` in its `ENV` block, and uvicorn reads those names automatically. A bare-metal run has neither, so uvicorn's own defaults (20 s for both) apply unless you export the two variables first; `python3 -m backend.main` reads the same names and forwards them only when present.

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
