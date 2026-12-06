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
  - [Image tags](#image-tags) - Publish triggers, the tag scheme, and the deployed identity
  - [Releasing a version](#releasing-a-version) - A mirror push is the release; the message picks the bump
- [Building from source](#building-from-source) - Use compose.modelwatcher.build.yaml for development
- [Scaling considerations](#scaling-considerations) - Single-process limits and tuning

## Prerequisites

- [Docker](https://docs.docker.com/get-docker/) (v24+ recommended)
- [Docker Compose](https://docs.docker.com/compose/install/) (v2.24 or newer
  for the installer, in both modes: it needs `docker compose config
  --no-env-resolution` to report `env_file` paths)

## Docker compose setup

### 1. create a project directory

```bash
mkdir modelwatcher && cd modelwatcher
mkdir -p config data
# The container runs as uid/gid 1000 and a bind mount keeps host ownership.
sudo chown -R 1000:1000 data
```

### 2. create environment and config files

Download the compose and env files:

```bash
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/compose.modelwatcher.yaml -o compose.modelwatcher.yaml
curl -sL https://raw.githubusercontent.com/LLM-4-People/ModelWatcher/main/.env.example -o .env
chmod 0600 .env
```

`.env` holds the provider API keys, so it stays owner-only. The compose service
reads them through its `env_file:` entry (`.env` in the shipped file). A
deployment that names a different file there, for example
`.env.modelwatcher`, must give that file the same `chmod 0600`; the installer
asks Compose for the resolved `env_file` paths in **both** modes and refuses a
group/other-readable one, because a build-mode compose can read the same keys
into the container's environment. The top-level `.env` must be a regular file: the
installer refuses a symlink there before it repairs ownership or mode, because
`chown`/`chmod` follow a link and would retarget whatever it points at. It
repairs that one file with `chown <user>` (owner only) and `chmod 600`; no group
name is assumed, so accounts whose primary group is not named after the user
(`nobody`/`nogroup`, LDAP/AD, a shared `users` group) install normally.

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

All runtime values (`PORT`, `restart`, `TZ`, `FORWARDED_ALLOW_IPS`, the optional `UVICORN_WS_PING_*`/`UVICORN_WS_MAX_SIZE` overrides, API keys) come from `.env`, not from inline `environment:` blocks.

## Volume mounts

| Mount | Mode | Purpose |
|-------|------|---------|
| `./config:/app/config:rw` | read-write | Config files. `config.py` flips a `reset_epoch` value set to any YAML true spelling (`true`/`yes`/`on`, any case, anchored/aliased/flow included) to `false` in `models.yaml` in-place after processing, preserving the document's structure. Hot-reloaded by `watchfiles` without container restart. A read-only mount is tolerated: the in-memory reset still applies and the rewrite is skipped with a warning. |
| `./data:/app/data:rw` | read-write | SQLite database (`metrics.db` + WAL files), VAPID keys, cached favicons. Must be writable by uid 1000 - see below. The filesystem must support SQLite mmap: the normal writer connection reads back `PRAGMA mmap_size` and refuses to start when it is 0, because the history admission bound prices the 128 MiB page cache as file-backed. |

### The `data/` directory must be owned by uid 1000

The image runs as `appuser` (uid/gid 1000). The uid/gid are **pinned** in the Dockerfile (`groupadd --gid 1000 appuser`, `useradd --uid 1000 --gid 1000`), not left to `useradd`'s default of "the next free id" — a distro or base-image change that already occupied 1000 would otherwise move `appuser` silently and break every documented bind mount. A bind mount keeps the **host**
directory's ownership, and Docker creates a missing source directory as
`root:root 0755`. `backend.state._ensure_private_dir()` creates `data/` with
mode `0700` and then explicitly chmods it (so an existing 0755 directory
converges at startup) and logs when it cannot; against a root-owned bind mount
that chmod fails, `db.init` cannot create `metrics.db`, and the container exits
on startup. Nothing in the Dockerfile can chown a bind mount - it is a host
prerequisite, not automation:

```bash
mkdir -p data
sudo chown -R 1000:1000 data
```

If you cannot chown the host directory (e.g. a root-squashed NFS share), run the
container as a user that can write there with `user: "<uid>:<gid>"` in a compose
override, and make the mount path writable by that uid instead.

### Database backups and the live file

`data/metrics.db` is a WAL-mode SQLite database with one writer process. Never
replace or delete the live file or its `-wal`/`-shm` pair from a second process,
and never copy the main file alone with a filesystem tool while the server runs:
a client that renames or deletes the pair
leaves the running process holding the old files while new connections
short-read through the stale shared-memory header, and the app then answers
`SQLITE_IOERR "disk I/O error"` until it recovers. The server detects the
replacement by file identity and heals itself (checkpoint, close every
connection, reopen one fresh generation), but the safe workflow is not to
replace the files at all. A read-only snapshot taken through SQLite (below) is
the supported exception; a read-write client, or a copy that ignores the WAL, is
not.

- take a consistent online copy through Python's `sqlite3`: open
  `sqlite3.connect("file:/path/to/data/metrics.db?mode=ro", uri=True)` and call
  `Connection.backup()` on the destination connection. The `mode=ro` URI opens
  the live database read-only and the backup API writes one snapshot that
  includes the WAL, without renaming, deleting, or writing the live file -
  never `cp` a live `metrics.db` and its WAL;
- stop the container before restoring a database file, and start it after;
- remove the old `metrics.db-wal`/`-shm` pair **before** putting the main file in
  place. Only a WAL whose page size differs from the main file is refused from
  the two raw headers before SQLite opens the database; a same-page-size WAL
  cannot be distinguished from crash recovery and **is applied**, which is how a
  restored backup gets overwritten. On a same-size replay the boot logs one
  WARNING naming all three paths and the frame count, but the replay has already
  happened, so the warning is a diagnostic, not a guard;
- run `python3 scripts/util/restore_database.py [MAIN_DB]` to perform that
  removal safely. It never opens the main file with SQLite (opening it would
  replay the pair) and never writes or deletes it; its only access to the main
  file is one raw read-only header check. It refuses while another process holds
  the database or its pair open, refuses symlinked or non-regular pair entries,
  and re-checks each entry's identity immediately before removing it;
  `--dry-run` prints the plan, and a destructive run requires `--yes` (or
  interactive confirmation). Exit codes: `0` removed (or already clean), `1`
  refused/failed, `2` usage;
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
| `HOST` | `0.0.0.0` | Bind host. Docker: the image CMD passes `--host ${HOST:-0.0.0.0}`, so the container-internal default stays `0.0.0.0`. Bare metal: `python3 -m backend.main` defaults to `127.0.0.1`; an empty or whitespace-only `HOST` means that default (it is never forwarded as an empty bind host). Keep it on loopback and expose it only through the reverse proxy. |
| `PORT` | `8080` | Bind port. Bare metal: an absent value means the documented `8080` default; a present value must be a decimal port in `1..65535`, or the runner exits with a named error. Empty/whitespace is refused rather than silently replacing the default, and `0` is refused rather than binding an ephemeral port. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Trusted proxy IPs for `X-Forwarded-*` headers. Set to your nginx proxy IP when behind a reverse proxy. |
| `TZ` | `UTC` | Timezone. `tzdata` is installed in the Docker image. Set to your local timezone (e.g. `America/Toronto`) for correct log timestamps. |
| `UVICORN_WS_PING_INTERVAL` | `30` | WebSocket ping interval in seconds. Must be finite; `0` disables the keepalive (uvicorn starts it only for a positive interval). Owned by the image's `ENV` block (`UVICORN_WS_PING_INTERVAL=30 UVICORN_WS_PING_TIMEOUT=90`); uvicorn's CLI reads the `UVICORN_*` names directly, so the CMD passes no ping flags. Override only if a proxy needs a different keepalive. |
| `UVICORN_WS_PING_TIMEOUT` | `90` | Seconds a client may miss pongs before uvicorn closes the socket. Must be a finite number strictly greater than `0`; `0` arms an immediate timeout, it does not disable the keepalive. Same owner as above; must stay below the reverse proxy's `proxy_read_timeout`. |
| `UVICORN_WS_MAX_SIZE` | `65536` | Largest inbound WebSocket frame uvicorn will materialise, owned by the same image `ENV` block. Must stay at or above `backend.websocket.WS_MIN_TRANSPORT_FRAME_BYTES` (4x the app's 10 240-character receive cap, 40 960 bytes); the runner refuses a lower value. uvicorn's own default is 16 MiB, which lets one paused client hold a frame the app cap never sees. |
| `restart` | `unless-stopped` | Docker Compose restart policy. Must be set in `.env` (no fallback in compose file). |

### Provider API keys

Set one per provider referenced in `config/models.yaml` via `${VAR_NAME}` syntax. See [.env.example](../.env.example) for the variables the app reads (provider keys there are illustrative). Names must match the references in your `models.yaml`.

### Diagnostics

| Variable | Description |
|----------|-------------|
| `MW_DISABLE_TESTS` | Set to skip the scheduler, BroadcastBatcher, config_watcher, favicons, model_info, and cold fold tasks. For running diagnostics without triggering tests; cold storage does not advance while it is set. |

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

**The reverse proxy is a hard requirement, not an optimisation.** The shipped
container runs uvicorn's httptools parser, which buffers request headers -
including a header that never completes - before any application middleware
runs. `server.max_connections` therefore cannot see or bound a pre-header
socket, and the container's own port must never be published directly (the
compose examples map `127.0.0.1:${PORT}:${PORT}` for this reason). Publish the
port directly, or proxy with unbounded request headers, only if that exposure is
accepted: a handful of incomplete headers otherwise cost more memory than the
container limit. See `docs/API.md` for the app-level transport limits.

Example nginx configuration for HTTPS termination, a bounded request-header
budget, and WebSocket proxying:

```nginx
server {
    listen 443 ssl http2;
    server_name your-domain.example.com;

    ssl_certificate /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    # TLS terminates here, so the proxy owns HSTS (the app only sees HTTP).
    # Add includeSubDomains only when every subdomain is HTTPS too.
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    # Match the app's 1 MiB request cap and buffer before proxying.
    client_max_body_size 1m;
    proxy_request_buffering on;

    # Hard requirement: bound request headers before the backend's httptools
    # parser buffers them outside every application limit. 4 x 8k is nginx's
    # default buffer size made explicit, and the timeout closes a peer that
    # never finishes its headers. Do not remove either directive.
    large_client_header_buffers 4 8k;
    client_header_timeout 60s;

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

The proxy is stricter than the app's conditional-GET contract in two ways. nginx answers a request carrying two separate `If-None-Match` field lines with `400` before it reaches the app, and its response adds a second `Vary` token beside the app's `Vary: Accept-Encoding`. A client with several tags to offer should therefore send one comma-separated `If-None-Match` field line, which both the app and nginx accept, and a cache should read `Vary` as a comma-separated set rather than a single token.

## Health check

The Dockerfile includes a `HEALTHCHECK` that polls the `/livez` endpoint:

```dockerfile
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:${PORT:-8080}/livez').read()" || exit 1
```

`/livez` is a liveness probe: it returns `{"status": "alive"}` (200) while the process is serving requests and `{"status": "shutting_down"}` (503) once shutdown begins. It deliberately ignores provider state, so a provider outage never marks the container itself unhealthy.

`/health` is the readiness probe: it returns `{"status": "healthy"}` (200) when the scheduler is alive, the registry has at least one model, and at least one **live (non-archived)** model is online or degraded; otherwise 503. An archived model keeps its cached status (a restore returns to it) but is excluded from this count even while that status is online, so archiving the last reachable model turns readiness into 503. Use it for load-balancer or uptime checks, not as a container restart trigger.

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
selector. The post-deploy `--url` check against the served file remains the
final proof.

## PWA and push notifications

ModelWatcher is an installable progressive web app (PWA). Push notifications require HTTPS and a valid VAPID configuration.

### VAPID keys

VAPID keys are auto-generated on first startup and stored in `data/vapid_private.pem` and `data/vapid_public.txt`. No manual setup needed. The private key is written with mode `0600` through a sibling temp file and an atomic rename, and an existing key's mode is repaired on load; the public key stays readable. The signing key is the identity: `vapid_public.txt` is derived from it at startup and rewritten when it is missing or disagrees, so a partial restore cannot serve a key the server cannot sign for. Keep both files together when restoring a backup; replacing only the private key rotates the identity and invalidates every existing subscription. The `data/` directory itself is forced to `0700` at startup.

If you need to regenerate them (e.g., after clearing `data/`), delete both files and restart the container.

### HTTPS requirement

Web push requires a secure context (HTTPS). The nginx reverse proxy configuration above handles TLS termination. If running without nginx (local development), `http://localhost` is also a secure context.

### Installing the PWA

Users can install the app via the browser's "Install app" / "Add to home screen" option. Once installed:
- The app runs in its own window (not a browser tab).
- Push notifications are delivered even when the app window is closed (browser-dependent).
- The service worker auto-updates the app on each deploy (force-reload with no stale content). The 60 s `/api/deploy-version` poll compares an opaque numeric stamp over every served frontend asset's path, modification time, size, and ctime, including a `MW_BUILT_CSS_PATH` stylesheet outside the frontend directory: an mtime-preserving replacement, an added/deleted asset, or a ctime-only metadata change (a `chmod`) can reload an open tab once, even when no bytes changed.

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
every `--interval` (default `5min`, 30 s jitter). `--interval` is an integer
with at most one unit; a value above `18446744073708s` (the largest whole second
systemd's parser accepts) is refused before any arithmetic,
because a wrapped value would silently become a much shorter schedule.
Re-running the installer restarts the timer, so the two-minute delay is measured
from that install rather than from an earlier activation. The timer is monotonic: there is no
`OnCalendar` and no `Persistent=true`, so a tick missed while the host was down
is not caught up; the next activation starts a fresh two-minute delay. Cron mode
has the same property naturally: a run missed while the host was down is not
replayed.

```bash
sudo scripts/deploy/install.sh \
  --compose-file /path/to/compose.modelwatcher.yaml \
  --project jadorais \
  --service modelwatcher
```

With `--schedule cron` the installer writes one tagged block into the invoking
user's crontab (no `sudo`, and it refuses to run as root because root's crontab
is the wrong one), rounds `--interval` up through exact cadences whose minimum
gap is at least the request, and appends update output to
`${XDG_STATE_HOME:-$HOME/.local/state}/modelwatcher/update.log` (`--log PATH`
overrides). The ladder is: a minute step that divides 60 (1, 2, 3, 4, 5, 6, 10,
12, 15, 20, 30, 60), an hour step that divides 24 (2, 3, 4, 6, 8, 12, 24), then
weekly, then monthly. The wrap-around forms that run more often than requested
are never emitted: `*/45` (minutes 0 and 45, a 15-minute gap) and `0 0 */7`
(the 29th then the 1st, a three-day gap) both round up instead. The shortest
month is February, so the monthly rung's minimum is 28 days; a request above 28
days is refused in cron mode with an error telling the operator to use
`--schedule systemd`, because no cron expression can guarantee that gap. It then
runs the same first update synchronously.
Every value the installed line interpolates passes one safety check: a literal
newline would split the crontab entry and an unescaped `%` is a newline/stdin
boundary to cron even inside quotes, so both are refused with exit 2 before the
crontab is written. That includes `MW_CRON_PATH`, not only the paths and names
passed as flags.

```bash
scripts/deploy/install.sh --schedule cron \
  --compose-file /path/to/compose.modelwatcher.yaml \
  --project jadorais \
  --service modelwatcher
```

systemd mode applies the same percent refusal to every value its unit
interpolates: systemd expands `%` specifiers in `Environment=`,
`WorkingDirectory=`, `ExecStart=` and `Documentation=` (`%Q` drops the variable
and `%n` silently rewrites the path), so the installer exits 2 naming the value
before it writes a unit. Remove the `%` from the path or name; neither scheduler
can represent one.

`MW_UNIT` (unit basename, default `modelwatcher-update`) and `MW_UNIT_DIR`
(unit directory, default `/etc/systemd/system`) are validated **once, before
either mode runs** — install, `--uninstall`, and the cron branch included.
`MW_UNIT` must be a plain unit name (letters, digits, `.`, `_`, `@`, `-`; no
leading `-`, so it can never be read as an option) and `MW_UNIT_DIR` must be an
absolute path. The installer resolves both with `realpath -m` and refuses any
unit path that resolves outside `MW_UNIT_DIR`, including a symlinked directory
that escapes it, so `--uninstall` cannot delete a unit file outside the
configured directory. A refusal exits 2 before anything is written or removed.

Build mode only acts when `origin/main` has moved or the previous attempt did
not finish; image mode pulls every tick and acts only when the image digest
changes.

The service runs as the deploying user (with the `docker` group), not root, so
git objects and build files keep their owner. The unit names only
`User=<user>`: systemd then takes that account's primary group from the user
database. It deliberately does not write `Group=<user>`, which would assume the
primary group's name equals the user name and fail to start for a valid account
whose group differs (`nobody`/`nogroup`, LDAP/AD, a shared `users` group). A
nonexistent user still fails the install with `user does not exist: <name>`.
No extra container and no `docker.sock` mount are involved. In systemd mode
every preflight command runs as that user with `sudo -H` (that user's `HOME`,
not root's), `GIT_TERMINAL_PROMPT=0` and the askpass helpers disabled, under a
30 s timeout — a private remote therefore fails with an actionable credential
message instead of waiting at a username prompt; the message names only the
remote's `scheme://host[:port]`, never userinfo, a query, or a fragment. Git's
own stderr is captured and scrubbed through that same origin renderer before it
reaches the log, so a remote's path or query token cannot leak even when git
echoes the URL it failed to open. The scrubber recognises every `scheme://`
spelling a remote can use (`https`, `ssh`, `git`, ...), not only http(s), and
also redacts a bare authority-shaped `user[:pass]@host` token, which the
`git://` transport prints without any URL in the message. A quote inside a
git-quoted path or query belongs to the URL run, so a legal `'` cannot end the
scrub early and leak the rest of the token. An scp-style remote is split at the
first colon outside a bracketed IPv6 literal before userinfo is removed, so
`[2001:db8::1]:org/repo.git` keeps its whole host and a path containing `@` is
never mistaken for an authority. The CI gate's owner/repo is derived by the
same helper: only a `github.com` path with exactly two safe segments yields a
slug (a query, fragment, extra path segment, a bare `.`/`..` segment, or
userinfo yields none), and an explicit `--github-repo` that fails the slug rule
is discarded before the scheduler interpolation guards, so neither the unit nor
the cron line can persist a remote's path or query text.
`scripts/util/sync_github_tree.sh` routes its own `git fetch` and `git push`
through the same `git_logged` scrubbing wrapper. Cron mode already runs as that user, so it
calls the same commands with the same
prompt suppression and the scheduled `MW_CRON_PATH`, which is also the path the
installed job uses. The updater holds `.git/modelwatcher-update.lock` for its
whole run; a second tick exits 0 with "another update is already running;
skipping". The default lock is never in `/tmp`, and a pre-created symlink is
refused rather than followed.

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
   (`actions/workflows/<MW_CI_WORKFLOW>/runs?head_sha=<commit>&event=push&per_page=1`);
   the `event=push` filter is deliberate: an unfiltered list returns the newest
   run for the SHA whatever triggered it, so a green `pull_request` run could
   satisfy the gate while the merge commit's push run was red or absent.
   **a Gitea or other non-GitHub origin cannot provide it**, so the installer
   detects that and disables the gate with a warning. `--no-ci-gate` disables
   it explicitly.
5. `git merge --ff-only`. An untracked file that the incoming commit would
   overwrite fails the merge loudly; the marker stays behind and nothing is
   built or restarted.
6. Snapshot the service's own running image for the tag-reference rollback
   (`compose images -q <service>` for the image id, plus the container's
   `Config.Image`; `config --images` without a service would pick the first
   service in the project). The snapshot is a `docker tag` of the image id, so
   it applies when `Config.Image` is a tag; a digest-pinned reference is image
   mode's case. The updater records the snapshot id and takes the snapshot
   before the build, so a failed build leaves it unused; the rollback later
   re-checks that the tag still names that exact id.
7. `docker compose build`. A failure leaves the running container untouched.
8. Config preflight (see [Config preflight](#config-preflight-both-modes)). The
   built image loads the deployment's mounted config with its own loader; a
   document the image rejects refuses the release here, before any stop. When
   no snapshot is usable for the rollback target (a first update, a stale
   identity, or an unbound snapshot the target rejects), the previous image is
   preflighted against the live document here too, so an update whose rollback
   target cannot load the document is refused while the service is still
   running.
9. Stop with `-t 60` so the lifespan drains the write batcher and closes SQLite
   (checkpointing the WAL), then `up -d --no-deps --wait`. A stop failure is a
   warning, not a failed update.
10. On a failed start **or health check**, verify the deployed compose file
    still defines the service and that `<project>-<service>:rollback` still
    names the exact image id captured before the build; either mismatch refuses
    the rollback (nothing is recreated) and reports that the previous image was
    not restored. A verified snapshot is recreated through a one-run compose
    override that pins `services.<service>.image` to
    `<project>-<service>:rollback`; the newly fast-forwarded compose file's
    `image:` reference is not trusted, because a release may rename or remove
    it. The rollback preflight and recreate use the [last-good config
    snapshot](#last-good-config-snapshot-and-the-unknown-key-trap) only when it
    is bound to the rollback target (or is an unbound snapshot that target can
    load), so a document edited for the new release does not block the old
    image without trusting a document from another image. The log names the
    pinned id, previous reference, and whether the snapshot was used, and the
    old
    `Config.Image` reference is retagged for a later manual `up` when it can be.
    A failed rollback target that cannot load its document reports the config
    cause and leaves the container as-is. With no prior image, or a
    digest-pinned `Config.Image` that cannot be retagged, the rollback is a
    logged no-op. The marker is written only after a
    successful start and health check; a rollback keeps the previous marker, so
    the next tick retries the release. (Build mode does not move `HEAD` back:
    the checkout stays at the fetched commit and the next tick retries that
    commit's build.)

The health URL defaults to `http://127.0.0.1:8080/livez`, which is only correct
when `PORT` is `8080` (the shipped compose publishes `127.0.0.1:${PORT}:${PORT}`).
Pass `--health-url http://127.0.0.1:<PORT>/livez` whenever `PORT` differs: with
the default, every tick fails the post-start check and rolls the service back.
A hand-run `update.sh` has no default at all - `MW_HEALTH_URL` empty makes
`check_health()` return success immediately - so set it for every manual run or
the health gate and rollback-on-unhealthy are silently disabled. `--health-url
none` is the explicit opt-out for a deployment that wants no health gate.

The URL is persisted verbatim in the installed unit's `Environment=` line or
in the cron command, because the scheduled updater must make the same request;
an authenticated or pathed health endpoint therefore keeps working. The unit
file is mode 0644, so treat that entry as readable local state rather than
secret storage. When the URL carries anything beyond `scheme://host[:port]`
(a path, query, or userinfo), the installer prints one warning naming only the
origin and what is persisted - never the value. Every check log line, failure
error, and `${MW_STATE_FILE}.failed` record names only the origin, so a
credential in the URL never reaches a log or a state file. A hand-run
`update.sh` uses `MW_HEALTH_URL` as given and also reports only its origin.

#### Config preflight (both modes)

Before anything is stopped, the updater validates the deployment's own mounted
config with the **candidate image's** loader. This is the automated form of the
"add the new required key first" rule: a release that adds a required
`config/app.yaml` key, or ships a document the new image's validators reject,
used to start, fail at import time, and roll back — taking the service down for
the length of the attempt for a config error that was knowable in advance.
Now the release is refused while the previous container is still running.

The check runs after the image is built (build mode) or pulled (image mode) and
before the rollback record and `compose stop`:

```text
docker compose ... -f <one-run override> run --rm --no-deps -T \
  --entrypoint python3 \
  -e MW_DATA_DIR=/tmp/modelwatcher-config-check -e MW_DISABLE_TESTS=1 \
  -v <checkout>/scripts/deploy/check_config.py:/opt/modelwatcher-config-check.py:ro \
  <service> /opt/modelwatcher-config-check.py
```

- **One helper, both modes.** The one-off container is created by Compose from
  the service definition, so it inherits that service's mounts, `env_file`,
  user, and working directory; the updater keeps no second mount or environment
  list that could drift from the compose file. It also inherits
  `deploy.resources.limits.memory`, so the history container bound the checker
  applies is the one the service runs under: with `512M` the checker sees
  `memory.max` = 536,870,912 in its own cgroup.
- **The candidate identity.** A one-run compose override pins the image this
  tick is about to deploy: the pulled registry digest in image mode, and the
  reference the build just tagged (`docker compose config --images <service>`,
  e.g. `<project>-<service>`) in build mode.
- **The image's own rule.** The mounted checker imports the candidate image's
  `backend.config._load_yaml` and calls
  `backend.config_validation.validate_documents()` — the loader's one shared
  validation sequence, the same call `reload_config()` makes before it mutates
  anything — from the service's working directory, the same anchor the image's
  own `uvicorn backend.main:app` command imports from. The checker restates no
  individual validator, so a check added to that sequence is part of both paths
  and the preflight cannot accept a document the server refuses at startup. A
  new required key is therefore enforced by the new image without editing the
  deploy scripts, and `MW_APP_YAML` / `MW_MODELS_YAML` / `MW_AUDITS_YAML`
  overrides and `${VAR}` placeholders resolve exactly as the server would
  resolve them.
- **Read-only and isolated.** `MW_DATA_DIR` is a throwaway path inside the
  one-off container, `MW_DISABLE_TESTS=1` is set, and the checker imports no
  application entry point or database: it never opens the deployment's SQLite
  database, writes no VAPID key, and changes no config document. It refuses a
  data path that already exists, so the deployment's own directory can never be
  the import's state path. Nothing is recorded: a refused preflight is not a
  failed target, so it does not start a backoff window.
- **Bounded by `MW_CONFIG_CHECK_TIMEOUT`.** The checker is candidate code with
  no deadline of its own, so it runs under `timeout --foreground
  --kill-after=10 "$MW_CONFIG_CHECK_TIMEOUT"`. The default is 60 s; only a
  positive whole number of seconds is accepted, because `0` means "no timeout"
  to `timeout` and would restore the unbounded wait this deadline removes.
  Exit `124` (the deadline) and `137` (the KILL after the 10 s grace) are fixed
  refusals whose reason is `the config preflight exceeded <timeout>s and was
  stopped`, not the killed compose client's last progress line; any other
  nonzero status keeps the checker's own last line. This is the same fail-closed
  path as any other refusal: the running container is untouched, the marker is
  unchanged, no failed-target/backoff record is written, and the next tick
  retries. In image mode a pulled tag is restored to the previous image when it
  can. The rollback preflight uses the same deadline before retagging or
  recreating the previous image.
- **Fail closed.** Any failure — an invalid document, a missing key, an
  unreadable mount, an image that cannot start the checker, a missing checker
  file — refuses the release. The updater logs exactly one bounded reason, the
  running container is untouched, the marker is unchanged, and it exits
  nonzero. Fix the config document (usually: add the new key named in the
  reason) and the next tick retries and deploys; `MW_FORCE=1` is not needed.
- **A refused image-mode pull restores the tag when it can.** The pull moves
  the compose service's tag reference before the preflight runs, so a refusal
  would otherwise leave that tag pointing at the refused candidate and a later
  manual `docker compose up` would start it. When a previous image was captured
  and the retag succeeds, the updater tags it back to the service's tag
  reference and logs one line naming the restored tag and image. Two cases
  cannot restore it, and the log says which: a digest-pinned reference
  (`repo@sha256:...`) has no tag to restore, and a first run has no captured
  previous image. A failed retag also leaves the tag on the candidate and exits
  nonzero. No path stops, recreates, or rewrites the marker.

The **candidate** check itself has deliberately no bypass flag and records no
failed target: the check is read-only, so a retry costs one short one-off
container and must not inherit a backoff window. If the candidate image itself
cannot run the checker, that is a reason to refuse that image; fix and
republish it. A failed build (before any stop) therefore keeps retrying on the
next tick. A failed start or health check whose rollback succeeds is different:
it records the target and backs off (see [failed-target
backoff](#failed-target-backoff-both-modes)). The rollback target's own
first-update guard has one explicit opt-in, described under [last-good config
snapshot](#last-good-config-snapshot-and-the-unknown-key-trap).

A manual `docker compose ... up` still starts whatever the compose reference
points at. When a previous image was captured and the retag succeeded, both
modes have already restored that image under the service's tag reference (image
mode after the pull, a tag-mode build after the build), so the manual `up`
starts the previous image and the log names the restored reference. A first
update with no captured previous image, or a digest-pinned `repo@sha256:...`
reference, cannot be retagged: there the reference still names the refused
candidate, so a manual `up` takes exactly the risk the preflight exists to
remove, and deploying anything else needs the pinned reference or another
build.

#### Last-good config snapshot and the unknown-key trap

A config document is not part of the image. An upgrade can therefore leave the
deployment with a document the **new** image accepts but the **previous** image
rejects: v1.2.6 added `notifications.push.max_per_source`, and v1.2.5/v1.2.2
refuse that unknown key. Without a saved document, a failed v1.2.6 start cannot
be rolled back automatically, because the rollback preflight runs the old image
against the operator's already-edited file.

After every successful start and health check the updater copies the mounted
`app.yaml`, `models.yaml`, and `audits.yaml` (an absent audit document is saved
as empty) from the running container's `/app/config` bind mount into a last-good
snapshot beside the marker, `.git/modelwatcher-update.deployed.config`. It reads
the files; it never edits or removes the live documents. The snapshot directory
keeps the live config directory's mode (special bits dropped), and each copied
document keeps the live file's permission bits (never broader than the source);
an absent `audits.yaml` is synthesized with `app.yaml`'s owner and mode, so it
is exactly as readable as a document the container already loads. An `identity`
file (mode `0600`, same owner as the directory) records the local image id the
documents belong to and the directory's intended final mode. It is written
while the staging directory is still writable, so a read-only live config
(`0555`) still captures, and it is the completion record: when the live
snapshot path is absent, startup recovery adopts a `.tmp.*` staging directory
left by an interrupted capture only when its recorded mode matches the
directory's actual mode, and discards one interrupted before the final mode was
applied. The invariant is that the
snapshot is never more restrictive than the live mount: a root-owned or
service-account `config/` at `0755/0644` produces a `0755/0644` snapshot that
the container's fixed uid 1000 can traverse and read, while a private
`0700/0600` config stays private. When the updater runs as root it also keeps
the live owner. The snapshot is usable only for a rollback to that exact image.
A later automatic rollback selects it once, before the stop: a matching
identity is preflighted and recreated with the snapshot mounted read-only at
`/opt/modelwatcher-config-snapshot` and `MW_APP_YAML` / `MW_MODELS_YAML` /
`MW_AUDITS_YAML` absolute overrides in a one-run compose override; a stale
identity is ignored and the rollback target is preflighted against the live
document instead. An **unbound** snapshot written by a pre-v1.2.7 updater has no
identity file: it is adopted only when the rollback target can load it,
otherwise the live document is used. A failed capture never leaves the old
snapshot advertised for the new image - the updater replaces it with an
identity-only directory that selection cannot use, so the next rollback
preflights the live document before stopping. The operator's current document
stays in `config/` exactly as edited and is the candidate for the next attempt.

On a **first** update there is no snapshot. The updater then preflights the
rollback target against the live document **before stopping**, and refuses the
update while the service keeps running if the old image cannot load it, naming
the config cause and printing:

```text
save the pre-update config before editing it: copy the deployment's mounted
config directory (for example config/ beside the compose file) and restore that
copy if an update fails
set MW_ALLOW_UNRECOVERABLE_ROLLBACK=1 to update anyway
```

`MW_ALLOW_UNRECOVERABLE_ROLLBACK=1` is the explicit opt-in for a deployment that
accepts an update whose failed start may not be automatically restorable; it
does not bypass the candidate preflight and does not hide the refusal in the
log. A successful first update saves the snapshot for later rollbacks.

Save/restore procedure for any deployment that edits `config/` itself:

```bash
# before an upgrade (repeat for the mounted config directory in use)
cp -a config config.pre-update

# an upgrade failed; the previous image is needed. Find the extra keys the old
# image rejects, then restore the saved document (or remove them from a copy):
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
print("extra keys the old image rejects:", sorted(keys(live) - keys(example)))
PY

# restore the pre-update document (keep the new one as the candidate copy)
cp -a config/app.yaml config/app.yaml.candidate
cp -a config.pre-update/app.yaml config/app.yaml
```

For a rollback, the second helper line is the one that matters: it lists the
keys the **old** image rejects (the first line lists keys the new image needs).
Restore the pre-update file rather than deleting the operator's new copy; the
new document is what the next upgrade attempt needs once the image is repaired.
`notifications.push.max_per_source` is the concrete v1.2.6 example: v1.2.5 and
v1.2.2 reject it, and the saved pre-update file is what their rollback needs.

#### Image mode (published image, no git)

`--mode image` deploys the digest of the compose service's `image:` instead of a
commit. The updater pulls on every tick, compares
`docker image inspect --format '{{index .RepoDigests 0}}' <service image>` with
the marker, and:

- **unchanged digest and a running container** — logs `already deployed
  <digest>` and exits 0 without stopping or recreating the container. The exact
  fast-path condition is: the pulled digest equals the marker, `MW_FORCE` is not
  `1`, and `compose ps -q <service>` is non-empty. It is one read-only container
  query; the fast path deliberately makes no health request;
- **unchanged digest with no running container** — logs that the service is not
  running and falls through to the normal preflight, stop, `up --wait`, and
  health-check sequence, so a removed or stopped container is recreated on the
  next tick instead of being reported as already deployed;
- **changed digest** — before the pull, captures the running container's image
  id and RepoDigest. When no container is running it falls back to the
  `previous_image_id` (and, when it is a real 64-hex digest, `previous_digest`)
  in the rollback record left by an interrupted tick; every value is validated
  before it can reach Docker, and an unusable record is ignored with one
  warning. After the pull it runs the
  [config preflight](#config-preflight-both-modes) against the pulled digest,
  then records the rollback target in
  `.git/modelwatcher-update.deployed.rollback`. It then stops with the same
  60 s grace, starts with `up --wait`, runs the health check, and writes the
  digest to `.git/modelwatcher-update.deployed` only after success. The
  rollback record is removed after the marker is written; a tick that finds the
  digest already deployed **and the container running** removes a stale record.

No `git fetch`, merge, dirty-tree, or CI check runs in this mode; the deployed
identity is the image digest. `MW_BRANCH` must be `-` (the updater refuses a
branch with a configuration error). The installer sets it automatically and
warns if `--branch` is passed. A failed pull leaves the running container and
marker untouched.

On a failed start or health check the updater restores the image id it
captured before the pull:

- the restore target is first run through the same
  [config preflight](#config-preflight-both-modes), pinned to the captured
  image id, before it is retagged or recreated. With a last-good snapshot bound
  to that image (or an unbound snapshot it can load) both the preflight and the
  recreate use the saved document; otherwise they use the live document, which
  the pre-stop guard has already checked while the service was running. An image
  neither document can load is refused there — naming that image and the config
  cause — instead of replacing a failed start with a second failed start. The
  refusal performs no retag and no recreate, and the marker stays unchanged.
  This is a config refusal, not a second rollback attempt, and it does not
  change what a rollback across a schema migration means: the restore is still
  image-only, so an older build still needs the documented pre-upgrade database
  pair;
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

#### Failed-target backoff (both modes)

A failed target is not retried on every timer tick. After a start or health
failure **whose rollback succeeded** the updater writes a record beside the
marker (default `.git/modelwatcher-update.deployed.failed`, the marker path plus
`.failed`), one `key=value` per line:

```text
target_digest=<failed registry digest (image mode) or commit (build mode)>
attempts=<consecutive failures for that target>
next_eligible_epoch=<unix time before which it must not be retried>
last_error=<single-line, bounded reason>
```

While the target is unchanged (the pulled digest in image mode, `HEAD` in build
mode), the deadline has not passed, **and the service the record protects is
actually up**, the next tick logs `backing off <n>s until <time>` and exits 0
**without building, stopping, or starting the service**; that running container
is left alone. Before backing off, the gate checks that a container exists
(`compose ps -q`) and, when `MW_HEALTH_URL` is set, that the health check
passes. In image mode these conditions run only after the equal-digest fast
path above; that path requires the same non-empty `compose ps -q` result, so an
unchanged digest with a removed container cannot exit early. A failed first
start leaves no container, and Docker never restarts an unhealthy container by
itself, so in either mode the gate logs `<service> is not running; retrying now`
(or `... running but not healthy ...; retrying now`) and runs the normal deploy
path instead of exiting 0 - otherwise a failed first install, a removed
container, or a running but unhealthy release would stay down for the whole
window. The delay doubles per consecutive failure:
`min(base * 2**(attempts-1), cap)`, with `MW_RETRY_BASE_SECONDS` (default `900`,
15 minutes) and `MW_RETRY_MAX_SECONDS` (default `21600`, 6 hours) read from the
updater's environment; `0` disables the backoff. A changed target starts a new
attempt count, a new commit clears a build-mode record, a successful deploy
removes the record, and `MW_FORCE=1` bypasses the gate for one run. The
installer's first update runs the same updater, so a failed first install also
leaves the record instead of arming a tight retry loop; deleting the record file
has the same effect as `MW_FORCE=1` and is the simplest manual override on a
host. The record path is refused when it is a symlink, like the marker and the
lock.

A **build** failure (before any stop) records nothing: the service was never
touched, so the next tick retries the build as before. Only a failed start or
health check with a successful rollback creates the backoff, because that is the
case where the old container is healthy and every tick would otherwise stop and
recreate it.

A failed restore is reported explicitly and exits nonzero. When a tag-mode start or health failure already moved the compose reference to the candidate, the backoff tick first restores the tag to the previous image (a real `docker image tag`; a digest-pinned reference needs no retag) before exiting 0, so a manual `docker compose up` starts the previous identity rather than the failed candidate.

The trade-off is deliberate: a release that leaves a container **running but
unhealthy** is retried on every tick (build or pull, preflight, stop, start,
rollback) instead of being backed off, because the alternative is an unhealthy
service that only a human can recover. A release that fails to create a
container at all is retried for the same reason. Only a failed target behind a
running, healthy container (the case the backoff was designed for) waits out its
delay.

Image mode requires a **registry-backed** identity: the service's `image:` must
resolve after the pull to an image with a `RepoDigests` entry. A build-only
service (no `image:`), a local-only tag whose inspect returns no `RepoDigests`,
or a `docker compose pull` that reports `Skipped` / `No image to be pulled` is
refused with exit 2 — naming the compose file and service — before anything is
stopped or started; when the pull moved the tag, the previous image's tag is
restored, never the refused candidate. A local build belongs in `--mode build`.

The updater owns the image refresh. It runs the only pull, with
`docker compose pull --policy always`, so a service-level `pull_policy: never`
or `build` cannot silently skip the update. It then passes `--pull never` to
every `up` and pins `pull_policy: never` in the one-run config-preflight and
rollback overrides. An operator `pull_policy: always` therefore cannot re-pull
the service tag during a start (which could start a different image than the
one just preflighted, or the failed candidate during a rollback), and a
rollback cannot try to pull a bare previous image id or a local rollback tag.
This uses the Compose v2.24+ minimum above: `pull --policy` and `up --pull
never` are present in v2.24, while the preflight uses the compose-file field
because `run --pull` arrived in a later Compose release.

The image must be rebuilt and republished for the `exec uvicorn` CMD fix. With
`sh -c` as PID 1, `sh` does not forward SIGTERM, so Docker waits the full 60 s
stop grace and sends SIGKILL; the lifespan never drains the write batcher,
closes SQLite, or checkpoints the WAL. A container still running an image built
before that change keeps hitting the 60 s SIGKILL until the new image is
deployed. The current `Dockerfile` ends with
`CMD ["sh", "-c", "exec uvicorn ..."]` and no `--reload`, and
`compose.modelwatcher.build.yaml` uses the same `exec` shape (it keeps `--reload`
for development but still makes uvicorn PID 1), so a source host keeps a working
SIGTERM path and the same 60 s drain.

```bash
sudo scripts/deploy/install.sh \
  --compose-file /path/to/compose.modelwatcher.yaml \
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

The service's `env_file:` is where the provider keys come from (`.env` above).
Discovery is Compose's job, not a YAML parser's: the installer runs
`docker compose config --no-env-resolution` with the same project/file flags it
uses everywhere else, and Compose resolves every `${VAR}` interpolation and
relative path and reports the normalized `- path:` entries. The installer then
refuses any resolved file that is group- or other-readable before it writes a
unit or starts anything, naming the file and the `chmod 0600 <file>` remedy.
`--no-env-resolution` requires Docker Compose >= 2.24; with an older Compose the
installer preflight fails with that minimum version instead of skipping the
check, so a secrets file cannot silently stay readable. This applies in build
mode too, where the compose file can read the same keys. A compose file with no
`env_file` is left alone.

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
`MW_FORCE=1` rebuilds/recreates even when the identity already matches, and in
image mode it also bypasses a failed-target backoff for that run.

```bash
journalctl -u modelwatcher-update.service -f     # logs
systemctl disable --now modelwatcher-update.timer  # pause
sudo scripts/deploy/install.sh --uninstall        # remove the units
scripts/deploy/install.sh --schedule cron --uninstall  # remove the cron entry
```

### Required config keys and hot reload

`config/app.yaml` is validated as a whole: every **required** key must be
present, and the code has no silent default for a missing one. A few keys are
explicitly optional and may be omitted - for example
`testing.benchmark.anthropic_thinking_budget` (absent or `null` disables
Anthropic extended thinking); `config_validation.KeySpec.optional` is the
authoritative list. Because the config watcher hot-reloads on save, a release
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
print("extra keys the old image rejects:", sorted(keys(live) - keys(example)))
PY
```

The first line is the upgrade direction (new required keys). The second is the
**rollback** direction: keys the old image rejects as unknown. Before editing
`config/` for an upgrade, save a copy of the mounted documents
(`cp -a config config.pre-update`); if a failed release needs the previous
image, restore that copy rather than deleting the operator's new document. The
full procedure, the last-good snapshot the updater keeps automatically, and the
`MW_ALLOW_UNRECOVERABLE_ROLLBACK=1` opt-in are in [Last-good config snapshot and
the unknown-key trap](#last-good-config-snapshot-and-the-unknown-key-trap).

The updater's [config preflight](#config-preflight-both-modes) enforces the same
rule automatically: it runs the candidate image's loader against the mounted
config before stopping the service, so a missed key refuses the release instead
of causing an outage.

A missing or invalid key aborts startup with a message naming the key, so the
failure is visible in the container logs rather than degrading silently.

Recent releases added required keys. Round 5 added `metrics.write_batch_max_pending` (the hard cap for buffered plus in-flight SQLite writes, which must be `>=` `metrics.write_batch_max_buffer`); round 8 added `metrics.archived_retention_days`, the bound on archived-model history (`null` keeps it forever, which is the round-7 behavior, and a positive day count prunes it). Round 10 adds three more, all shipped in `config/app.yaml.example`:

- `testing.max_stream_bytes` - total decoded SSE bytes for one stream (example `8388608`, 8 MiB); must be `>= testing.max_event_bytes + 2` because the two-byte event terminator is charged to the stream budget.
- `metrics.recent_history_max_records` - ceiling on the computed in-memory history cap (example `2500`); must admit `state.history_cap()` for the configured intervals and the `metrics.uptime_window` count.
- `websocket.send_timeout_seconds` - per-send WebSocket deadline (example `5`); must be `>= 1`.

Add all three to a deployment's `config/app.yaml` before pulling a release that requires them. A hot reload rejects a document without them, and the running config stays the last valid one; a restart would fail instead. The updater also refuses the release at its [config preflight](#config-preflight-both-modes), before the service is stopped, and the refusal names the document and the missing key. The values are documented with their defaults in `docs/CONFIGURATION.md`.

Round 11 adds three more required keys, also shipped in `config/app.yaml.example`:

- `metrics.recent_history_memory_budget_mb` - process-wide budget for every model's in-memory `recent_history` (example `128`; must be an integer `>= 16`). The load-time check applies the lower of this budget at `1,536 B/record` (measured RSS, not traced heap) and a **512 MiB container bound** at `2,928 B/record` for the worst legal record shape (176 MiB baseline allowance, measured 151-162 MiB + one 89 MiB chart + the measured 71 MiB hot-add adoption transient + `metrics.cold_cache_mb`; the text budgets are UTF-8 bytes); it never clamps the per-model cap at runtime. The container bound is the process's real cgroup memory limit, not a code constant: the shipped compose `deploy.resources.limits.memory: 512M` is only the fallback when no finite cgroup limit is visible, so raising the compose limit raises the admitted count and raising this budget cannot move that bound. At the shipped 2-day window (720-record cap, 64 MB cache) and the 512 MiB compose limit the history bound is 55 models (budget 121), but the full shipped document admits **48 models**: `testing.benchmark.stagger: true` gives each model 150 s, so 49 need 7,350 s; `stagger: false` makes the 55/56 history boundary the effective limit, and with stagger enabled 56 requires `benchmark.interval >= 8400` (cap 715, the stagger floor), 57 requires `>= 16200` (cap 703), and 58 requires `>= 259200` (cap 691, the health-only floor); 59 is impossible at 512 MiB. A 486-model registry is rejected, and the `2500` record ceiling costs ~3.66 MB/model.
- `websocket.max_connections` - connected-WebSocket cap, separate from `server.max_connections` (in-flight HTTP). An idle WS connection measures ~31 KB of RSS, so the example's `2000` is ~62 MB.
- `websocket.max_connections_per_ip` - per-client-source WS cap (example `32`); one client source is an IPv4 address or an IPv6 /64. It must be `>= 1` and `<= websocket.max_connections`.

Add all three to a deployment's `config/app.yaml` before pulling a release that requires them. `server.max_connections` keeps its existing meaning (the HTTP cap); do not lower it to compensate for the WS cap.

Round 12 adds nine more required keys, all shipped in `config/app.yaml.example`: seven for the lossless cold tier and two deletion gates.

Cold tier:

- `metrics.raw_detail_window_seconds` - seconds of raw `test_results` history to keep (example `2592000`, 30 days; `null` disables folding and keeps today's behaviour). A number must be `>= metrics.uptime_window`, `>= metrics.recent_history`, and, when `retention_days` is numeric, `<= retention_days`. The window is a **fold frontier, not a reader guarantee**: periods due at selection are folded, a later raise does not unfold them, and the window-aware readers (recent history, the SQL uptime aggregate, charts, history) union `cold_chunks` through the bridge. The configured bounds remain load-time validation and fast-path bounds, and retention must never delete a row the fold never encoded.
- `metrics.cold_chunk_period_seconds` - chunk period (example `86400`, one day; `>= 3600`, `<= raw_detail_window_seconds`, and it must divide that window exactly - a partial trailing period could never complete). A chunk holds one test type per model, so the row bound must admit the **larger** of `ceil(period / benchmark.interval)` and, when health checks are enabled, `ceil(period / health_check.interval)`; the check is skipped when folding is disabled. **The period is part of the stored chunk identity and is fixed for the process lifetime:** a startup with a different `metrics.cold_chunk_period_seconds` refuses to boot (before migrations run, so the schema ledger is untouched), and a hot reload rejects any change to the running period before applying it (restart required), both naming the configured period, the stored period(s), and the remedy (the boot message also names the chunk count and reports, without refusing, chunks whose timestamp bounds lie outside their period; the boot audit decodes at most eight suspicious chunks). Restore the previous period; changing it requires an empty or rebuilt cold tier and a restart. The live store is uniform (`86400`), so the example value stays valid.
- `metrics.cold_fold_max_rows` - nominal row ceiling for one chunk (example `5000`, `>= 100`). The value is mirrored to `c.cold_fold_max_rows`, and `coldstore.decoded_limits()` derives the retry-inclusive live row cap `cold_fold_max_rows x (1 + testing.max_retries)` (retry attempts are stored rows too, so a real chunk can exceed the nominal estimate), clamped to `state.MAX_DECODE_ROWS` (64,000), and a nominal byte allowance `cold_fold_max_rows x 8 KiB`, clamped to `state.MAX_DECODE_BYTES` (40,960,000); the nominal byte allowance is not the enforced read or write bound. The enforced byte ceiling is `coldstore.chunk_limits()`'s `min(effective_rows x 8 KiB, 40,960,000)` for `effective_rows = min(max(live row cap, stored decode_row_cap), 64,000)`; reads use that row/byte pair, and the decoder also enforces `state.MAX_DECODE_STRINGS` (1,500,000 stored strings) in a streaming pre-scan before the parse. The validator proves the larger per-type contribution (`ceil(period / interval)`) fits this ceiling; the retry factor is a runtime allowance. **When folding is enabled**, the live cap `cold_fold_max_rows x (1 + max_retries)` must stay at or below `state.MAX_DECODE_ROWS` (64,000) and is rejected at load, because a chunk that large cannot be decoded within the container memory budget. With `raw_detail_window_seconds: null` the check is skipped because no chunk is produced, but readers still clamp every stored chunk's decode to the same ceilings. A stored `decode_row_cap` above 64,000 is clamped, not corruption, so lowering the cap keeps intact chunks readable. Migration v42 still refuses to backfill a legacy chunk whose actual `row_count` is above 64,000 and records nothing; an already-migrated chunk above that ceiling (or above the string budget) is quarantined by tolerant readers while boot still starts, and the operator must export/rebuild the cold tier or remove it.
- `metrics.cold_fold_batch_chunks` - periods folded per pass (example `8`, `>= 1`).
- `metrics.cold_codec` - `zlib` or `lzma` (example `zlib`); stored per chunk, so changing it never strands old chunks.
- `metrics.cold_codec_level` - compression level `0`–`9` (example `9`).
- `metrics.cold_cache_mb` - decoded-chunk cache budget in MB (example `64`, `>= 0`; `0` disables the cache).

Deletion gates:

- `metrics.purge_removed_models` - required boolean (example `false`). `false` keeps every per-model row (`test_results`, `cold_chunks`, `audit_results`, `probe_results`, `model_info`, `model_state`) for a model absent from `models.yaml` and prunes only the providers metadata cache, so a registry typo or a temporarily commented entry does not destroy its history; `true` restores the pre-round-12 hard delete, which runs on every config load and every cleanup cycle.
- `auto_archive.prune_failures` - required boolean (example `false`). `false` archives without deleting anything, keeping the trailing failures as the record of why the model went offline; `true` restores the pre-round-12 prune of every row after the last success, in the same transaction as the archived flag (a failed prune leaves the model unarchived).

`auto_archive.recheck_interval` is required too, and is easy to miss because
`null` is a valid value: it sets the cadence of the low-frequency health recheck
that can restore an auto-archived model (example `6h`; duration syntax; `null`
disables rechecks and leaves archives manual).

Add all nine keys and `auto_archive.recheck_interval` before pulling a release that requires them. Rollout is additive: migration v40 creates `cold_chunks` on the next start, and the background fold loop begins moving complete periods older than the configured window; until a period folds, its rows stay raw, so the tier can be enabled on an existing database without a reload or a manual step. If you only want the new code without folding, set `raw_detail_window_seconds: null` in the document (all seven cold-tier keys are still required). Take a pre-upgrade backup as described in [Database backups and the live file](#database-backups-and-the-live-file) before the first v40 start: the v40 step only creates a table, but a rollback across it (or across a later migration applied by the same boot) restores the older image, which refuses the newer schema without that backup. After folding has run, `python3 scripts/util/verify_cold_store.py --audit` is the read-only integrity check; on a copy taken before v40 it exits **3** (no cold tier to verify), which is distinct from exit 1 (a damaged chunk). `--dry-run` proves the next due periods encode losslessly without writing.

Round 29 adds one more required key, also shipped in `config/app.yaml.example`:

- `notifications.push.max_per_source` - required positive integer (example `3`). It caps a client source's new push subscriptions, where a client source is an IPv4 address or an IPv6 /64. A new endpoint from a source already at the cap is refused `429` before any row is written; an endpoint that already exists is updated in place. Attribution is in-process because the table has no source column, so a restart starts the counters from zero; the global `notifications.push.max_total` remains the durable bound.

Add it to a deployment's `config/app.yaml` before pulling a release that requires it. A hot reload rejects a document without it and keeps the last valid config; a restart would fail instead. The updater also refuses the release at its [config preflight](#config-preflight-both-modes), before the service is stopped, and the refusal names the missing key.

A schema migration runs inside `db.init()` at process start, so it does not apply on a hot reload: the additive, nullable ones take effect on the next server start, and startup derives any legacy values. Round 5 added v35 (`model_state.degraded_since`). Round 7 added v36 (`model_state.write_seq`, the write-ordering guard) and v37 (`drop_unused_indexes_final`), and `db.init()` also enforces the unused-index end state (`db.UNUSED_INDEXES`) on every boot after migrations, so a database that once recreated `idx_results_provider_ts` or `idx_results_model_ts` converges without waiting for a new ledger version. Round 8 adds v38 (`type_index_tiebreak`, converging `idx_results_model_type_ts` on `(model_key, test_type, ts_epoch DESC, id DESC)`; `db.ensure_type_index()` re-checks the shape on every boot) and v39 (`last_result_id`, the nullable `model_state` watermark that lets startup trust a matching state row instead of replaying every retained row; the first boot after v39 replays once because every watermark is NULL). v40 (`cold_chunks`, the lossless cold tier and its overlap index; it is pure DDL, so the first boot after it only creates the table and the fold loop starts filling it) arrived with v1.1.0, and the v1.2.0 release added v41 (`model_info_price_bounds`, data-only: it nulls every stored `model_info` price outside the canonical bound, i.e. the rows written before the per-million fix, so the loader stops warning about them) and v42 (`cold_decode_row_cap`, the decode ceiling stored with each chunk so a later legal cap reduction cannot make intact history unreadable; it backfills each stored chunk's `decode_row_cap` from that chunk's own `row_count`, refuses a legacy chunk whose rows exceed the absolute `MAX_DECODE_ROWS` ceiling before recording the version, and is a no-op on an already-v42 database). v43 (`cold_encoding_v2`) arrives with v1.2.4 and is marker-only: it adds no DDL and rewrites no row, because every payload names its own `encoding_version` and version-1 chunks remain readable; the ledger entry is what makes a build that predates v2 refuse the database at boot instead of answering 500s for every v2 chunk it cannot decode. v44 (`cold_retry_bounds`) arrives with v1.2.11 and adds the nullable `min_retry_ts`/`max_retry_ts` retry extents and `bounds_version INTEGER NOT NULL DEFAULT 0` to `cold_chunks`; a pre-v44 chunk stays at 0 and is decoded before any geometry-only delete, while a rewrite upgrades it to 1. v1.2.0 added v41/v42, v1.2.3 added none, v1.2.4 is schema 43, and v1.2.11 is schema 44. A pre-v2 image therefore refuses the v43 ledger, and a v1.2.10 image refuses the v44 ledger, so an image-only rollback below v1.2.4 or from v1.2.11 to v1.2.10 fails loudly and needs the pre-upgrade **database pair** restored with that image. The boot is intentionally fail-loud: if the `write_seq` column or a `DROP INDEX`/index rebuild cannot be applied (a read-only, locked, or corrupt database), the process refuses to start instead of running without the guard. The boot classifier names the cause: a locked/in-use database says "database <path> is in use: ... Another process holds a lock on it; stop the other process and retry. Nothing was changed." (it does **not** advise removing the file), an I/O error names the mount and disk, a read-only database names the mount/filesystem permissions (never removal), `SQLITE_FULL`/`SQLITE_NOMEM` reports resource exhaustion ("the disk or process memory is exhausted, so this is not a damaged database ... The file was not changed"), and only a malformed/not-a-database error gets the restore-or-remove text. `run_migrations()` also reads the ledger immediately after opening: a database whose applied version is newer than the build is refused before any DML with `database schema v{newest} is newer than this build supports (v{latest}); the database was migrated by a newer release`. A rollback that crosses a migration therefore needs a pre-upgrade **database backup restored together with the image**; the updater's rollback is image-only, so the older build fails loudly and the service stays down - intended, not a bug. Until the restart the new code runs against the older schema only as far as it explicitly does.

### Image tags

`.github/workflows/docker-publish.yml` builds the requested commit -
`SOURCE_SHA`, which is the manual `sha` input when given, otherwise
`github.event.workflow_run.head_sha`, otherwise `github.sha` - not the
default-branch head observed when the run starts. `SOURCE_SHA` is a ref on a
branch dispatch and a commit on the other paths, so the build resolves it once
after checkout (`RESOLVED_SHA`) and every tag, OCI label, CI query, and release
target names that resolved commit (`sha-<commit>`,
`org.opencontainers.image.revision=<commit>`). A manual `sha` must be a full
40-character lowercase hex commit id: a branch/tag name or a short prefix is
rejected before checkout, because it would mint a misleading `sha-` tag and a
false provenance label. Published tags:

| Trigger | Tags pushed |
|---------|-------------|
| CI success on `main` (`workflow_run`) **and that commit is still the remote `main` head** | `latest`, `sha-<commit>` |
| manual dispatch on `refs/heads/main` at the current head **with a verified CI run** | `latest`, `sha-<commit>` |
| manual dispatch naming an older `sha`, on any other ref, an unverified commit, or a stale CI re-run | `sha-<commit>` only |

`latest` is pushed only when the ref is exactly `refs/heads/main`, the commit is
the current remote `main` head, **and** the commit's own CI is verified. The
build job runs `scripts/util/verify_ci.py --mode build` on every path (the
workflow-run path and a plain dispatch, which has no CI run behind it), and only
a verified commit may move `latest`; otherwise the run still publishes its
`sha-` tag, emits a `::notice::`/`::warning::`, and records the skip in the job
summary, so a re-run of an old CI run or a deliberate older-SHA dispatch can
never move `latest` backwards. Build mode never fails the publish: an API error
degrades to `sha-` only with a warning. If `git ls-remote` cannot read the
remote `main` head, the tag step fails the run instead of silently skipping
`latest`. That step runs before the build, so nothing is pushed; re-running the
job is the recovery. No workflow has a tag-push trigger: a release tag is an output of the
release job, never an input that publishes or releases. A manual dispatch is an
operator-controlled rebuild; with the default `release: false` it publishes the
image and creates no release. A dispatch with `release: true` is held to the
same CI gate as the automatic path (see
[Releasing a version](#releasing-a-version)).

The publish group (`docker-publish-<ref>`) and the release group (`release`)
both set `cancel-in-progress: false`, which protects only the **in-progress**
run. GitHub still cancels a *pending* run in the same concurrency group, so a
rapid burst of three completions can cancel the middle publish: that commit's
`sha-` image is never built, and the recovery is a manual dispatch of that
commit. A cancelled middle release loses no version - the next release's
`previous..until` range covers both commits - but it also does not appear
separately. Pin a
deployment with a `sha-<commit>` tag, or with the `Image:` digest printed in a
release body, when you need the exact tested artifact.

The host updater in image mode follows `latest`, which this workflow moves only
for the current `main` head. A release's `Image:` line names an immutable
digest, so you may pin that digest deliberately instead of following `latest`.

### Releasing a version

Pushing `main` through the mirror **is** the release. The mirror rebuilds
`main`'s tree into a new commit on the public mirror lineage; that commit's
message is the version input, and the workflow creates the release tag at the
exact commit it built. One command, no tag, no second step:

```bash
scripts/util/sync_github_tree.sh "feat: <summary>"
```

When the tree already matches and only the message was wrong (a typo such as
`feet:` instead of `feat:`), add `--retry`: it creates an empty commit on the
mirror so GitHub runs CI again. Use it only when no release exists for the
current mirror tip - after a successful release it mints an extra version.
Re-running a red CI run with `gh run rerun <id>` also re-emits the completion
that publishes and releases that commit, without a new commit.

The pipeline is linear: the mirror push starts `ci.yml`; a successful CI run for
that commit triggers `docker-publish.yml`, which pushes `latest` (only for the
current head) and `sha-<commit>` and reports the immutable image digest; the
`release` job then needs that build, computes the next version, and creates the
release at `SOURCE_SHA`. A failed CI run or image publish leaves no release
claiming a version with no image. The CI build and the publish build keep
**distinct GitHub Actions layer caches** (`scope=ci-build` and `scope=publish`):
one shared scope let each workflow evict the other's layers, so the publish job
lost its cache on a busy day and the CI smoke build re-downloaded the publish
image's layers.

The release job re-verifies CI for the exact commit before it mints anything.
`scripts/util/verify_ci.py --mode release` owns that step (the build job calls
the same script with `--mode build`): it asks the API for that commit's CI
workflow run and the check runs that run produced, accepts only a completed,
successful CI run of that commit (a push or a manual CI run, not a
pull-request run) whose every job is green, and fails the run - naming the
commit and what is missing - when there is none or when the API cannot be read.
`workflow_run.conclusion` describes only the run that triggered the publish and
a manual dispatch has none, so `release: true` cannot mint a version for an
unverified commit; the job goes red instead. The check queries the commit, not
the run that started this workflow, so a deliberate release of an already
verified commit still works within the supported lineage: the target must be
reachable from the default branch, and `next_version.py` refuses a target older
than the latest release tag. The release workflow releases only the current
default-branch lineage: an older-than-latest target is refused by
`next_version.py`, and `--since <ancestor>` is a manual CLI recovery, not a
workflow input. The supported forward path is to merge the commit onto the
default branch. A stable release is never minted for unmerged or older-lineage
code.

The Latest badge is decided separately and fails safe. Only HTTP 404 from the
releases API means there is no previous release. Any other unreadable answer
(auth failure, rate limit, 5xx, transport error, or a 200 without a tag name)
creates the release **without** moving Latest, and records a `::warning::` plus
a line in the job summary; a transient blip can never promote an older commit.
The target must also be reachable from the default branch, and Latest moves only
when the previous release's commit is an ancestor of the released commit. Equal,
older, unrelated, and same-repo feature-branch targets all keep the badge where
it is; a commit outside the default branch is refused for `release: true`, not
published as a stable version.

The commit message chooses the bump (`scripts/util/next_version.py` owns the
rules, and `test_next_version.py` pins this table):

| Message | Bump | Example after `v1.0.4` |
|---------|------|------------------------|
| `!` in a conventional header (`type(scope)!:`), a `BREAKING CHANGE:`/`BREAKING-CHANGE:` header, or either spelling in the body | major | `v2.0.0` |
| conventional `feat` (`feat:`, `feat(scope):`) | minor | `v1.1.0` |
| everything else - `fix:`, `chore:`, a hand-written summary | patch | `v1.0.5` |

With no release tag the first version is `v0.1.0`. Malformed and non-release
tags are ignored; several tags on one commit use the highest version. With no
explicit `--since`, the bump baseline is the highest release tag reachable from
the released commit; a tag that is **newer** than the target is refused (it
would mint a higher version at older code), and an explicit `--since` must name
an ancestor. A completely unrelated tag does not outrank a reachable ancestor.
When **no** release tag is reachable at all, the target is on no release lineage
and the CLI refuses instead of minting a version from the unrelated highest tag
(the pre-mirror `v1.0.x` tags point at local-`main` commits the public lineage
never contained, and one of them is not a baseline). On the CLI, such a target
must be released from the default branch, or given an ancestor `--since
<ancestor>`; the release workflow separately requires the target to be reachable
from the default branch and refuses an older-than-latest target. A computed tag
that already exists fails the job with an actionable message, because a
published version is never reused.

The release body groups the commits since the previous tag (breaking changes,
features, fixes, other), appends the `docs/UPGRADING.md` **Upgrade notes**
section for the computed tag, and ends with the digest, the commit, and the
workflow run that produced them. A missing or empty section fails the release
job, so a release that adds a required key or tightens an admission bound
cannot publish without the operator-facing warning; a release with no upgrade
impact must still say so explicitly. The tag belongs to the mirrored commit on
`github/main`; never tag local `main`, which is outside the public branch.

The CI/release contract - one owner, the commit-scoped gate, the fail-closed
`latest` - is described in
[DEVELOPMENT.md's publish-workflow paragraph](DEVELOPMENT.md#continuous-integration);
the host updater that consumes `latest` or a pinned digest is
[Updating](#updating).

To rebuild an older commit deliberately, dispatch the build-only path:

```bash
gh workflow run docker-publish.yml -f sha=<commit>
```

The `release` input defaults to false, so this creates no GitHub release. It
publishes only the `sha-<commit>` image; `latest` still moves only when the
dispatched commit is the current default-branch head and its CI run is verified.
The workflow cannot mint a version for an older-than-latest commit:
`next_version.py` refuses it and the dispatch exposes no `--since` input;
`--since <ancestor>` is a manual CLI recovery, not a workflow input. The
supported forward path is to merge the commit onto the default branch.

A `release: true` dispatch is still available for a commit on the current
lineage after that merge. It needs a completed, successful CI run for that exact
commit (a push or manual CI run; a pull-request run does not count), so a
dispatch cannot be used to release a commit that never passed the gate. Use a
commit on the default branch. A commit from another branch - even a same-repo
branch with its own successful CI run, which the checkout fetches and can
resolve - is refused for `release: true`; it publishes `sha-<commit>` only and
must be merged before a stable release. An unmerged pull-request head or a
deleted branch is not a stable release target either.

The image builds from pinned inputs: both base images are pinned to multi-arch
manifest-list digests, Python dependencies install only from `requirements.lock`
with `--require-hashes`, Node comes from the official tarball pinned by
`NODE_VERSION` and checked against `SHASUMS256.txt`, and tiktoken's tokenizer
data is content-hashed by the library (a mismatch fails the build). It is not
bit-for-bit reproducible: `apt-get install tzdata ca-certificates curl`
resolves against the base image's live Debian mirrors, so a rebuild of the same
commit can carry newer package builds. The image also carries the project's
`LICENSE` and `THIRD_PARTY_NOTICES.md` at `/app` and the
`org.opencontainers.image.licenses=MIT` label, because it redistributes the
vendored Chart.js bundles (MIT) and the Inter font (OFL-1.1, full text at
`frontend/fonts/OFL.txt`).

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
python3 -m uvicorn backend.main:app --host 127.0.0.1 --port 8080 --loop uvloop
```

`--host 127.0.0.1` keeps this listener on loopback. The [nginx reverse proxy](#nginx-reverse-proxy) remains the hard requirement for any non-loopback exposure; set `FORWARDED_ALLOW_IPS` to the proxy's address.

The Docker image exports `UVICORN_WS_PING_INTERVAL=30`, `UVICORN_WS_PING_TIMEOUT=90`, and `UVICORN_WS_MAX_SIZE=65536` in its `ENV` block, and uvicorn reads those names automatically. A bare-metal run has none of them, so uvicorn's own defaults apply (20 s for both keepalives, 16 MiB for one inbound frame) unless you export the three variables first; the app's 10,240-character / 10 KiB receive cap still rejects an oversized text or binary frame and closes with 1009, but uvicorn has already materialised it at its own ceiling. `python3 -m backend.main` reads those same three names and forwards them only when present.

**Audits require `node_modules/.bin/synbad`** (installed by `npm install`, or set `SYNBAD_BIN`). Without it, audits silently skip - the scheduler logs a warning once per hour. If audits stop working (e.g., after `git clean -fdx` or a fresh clone), re-run `npm install`.

`routes.built_css()` serves `/opt/frontend/tailwind.min.css` first and falls back to `frontend/tailwind.min.css`, so a bare-metal run serves the local `npm run build:css` output without setting `MW_BUILT_CSS_PATH`.

## Scaling considerations

ModelWatcher is designed as a **single-process** application:

- **uvloop** - The event loop uses `uvloop` for high-performance async I/O.
- **`max_concurrent_tests`** (example: 50) - Limits total concurrent test tasks. This prevents overwhelming the httpx connection pool and remote provider APIs. The pool size is `server.http_pool_max` (example: 20).
- **Per-provider concurrency** - `concurrent_models` (example: 1) limits concurrent tests per provider. Most providers should be tested sequentially to avoid rate-limiting.
- **Connection limits** - `server.max_connections` (example: 10000) caps in-flight HTTP connections as a safety net; nginx should be the primary limiter. Connected WebSockets are a separate population (an idle socket measures ~31 KB of RSS), so `websocket.max_connections` (example: 2000) and `websocket.max_connections_per_ip` (per-client-source, example: 32) are their own required caps enforced by the WS manager, including server-closed sockets still owned by the transport drain (10 s normally, measured from when the close frame is queued, or up to `WS_STALLED_CLOSE_TIMEOUT` = 180 s while the close is still pending). Size the WS cap as `max_connections x 31 KB` against the container limit plus history, response cache, and stream state.
- **Memory** - The `model_cache` holds all models in memory, including `recent_history` (capped to cover both test intervals and proved at load against `metrics.recent_history_memory_budget_mb` at 1,536 B/record and against the process's real cgroup memory limit at 2,928 B/record). The validator reads that cgroup limit, so `deploy.resources.limits.memory` (512M in the shipped compose examples, and the fallback when no finite cgroup limit is visible) is a real history-admission lever: raising it raises the container bound and therefore the admitted model count. The 128 MB budget does not move that bound; at the 720-record cap it binds at 121 models once the container is large enough. The full document's stagger rule is a third limit: `testing.benchmark.stagger: true` at the shipped 7200 s interval admits 48 models.

For a fleet larger than the shipped example admits, consider:
- Increasing `server.http_pool_max` and `testing.max_concurrent_tests` if your providers can handle the load.
- Raising `deploy.resources.limits.memory` **and** `metrics.recent_history_memory_budget_mb`: the container bound follows the real cgroup limit (1024M raises the 720-record-cap bound to 310 models), and the shipped 128 MB budget then binds at 121 models.
- Tuning `metrics.recent_history` (shorter = less memory per model).
- Raising `testing.benchmark.interval` to at least 150 s x the model count (or setting `testing.benchmark.stagger: false`) when the full document, not just history, is the limit.

The scale-test utility (`scripts/util/scale_test_db.py`) follows the same
admission owners. It shortens the generated `metrics.recent_history` to `30m`
(`--history-window`) for the database-scale test and derives the matching
`recent_history_max_records` and `recent_history_memory_budget_mb` from the
generated model count at the shipped 512 MiB container bound, so the documented
100 x 50 default emits a pair the deployment preflight accepts. A fleet above
the bound is refused with the owner's limit instead of writing an unloadable
document.
