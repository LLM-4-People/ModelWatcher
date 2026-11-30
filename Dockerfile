# Base images are pinned to the multi-arch manifest-list digest so a rebuild
# cannot silently move to a different base. Refresh deliberately with
# `docker buildx imagetools inspect <image>` and update the digest here.
# ── Stage 1: Build Tailwind CSS ──────────────────────────────────────────────
FROM node:22-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS css-builder
WORKDIR /tmp
COPY package.json package-lock.json ./
# Copy every frontend input, not a hand-listed subset: Tailwind scans index.html
# and js/*.js (@source) and resolves @import "./tokens.css". Enumerating files
# here meant a new stylesheet silently broke the image build.
COPY frontend/ frontend/
RUN npm ci && npm run build:css

# ── Stage 2: Python runtime ──────────────────────────────────────────────────
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
WORKDIR /app

# Install tzdata for timezone support, curl for the pinned Node tarball, and
# create the non-root user.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

# Node.js for SynBad: the official tarball, pinned by version and checked
# against the SHASUMS256.txt published beside it. This replaces piping a remote
# install script into bash as root. TARGETARCH is set by BuildKit; plain
# `docker build` on the native platform leaves it empty and gets amd64.
ARG NODE_VERSION=22.23.5
ARG TARGETARCH
RUN set -eux; \
    case "${TARGETARCH:-amd64}" in \
        amd64) node_arch="x64" ;; \
        arm64) node_arch="arm64" ;; \
        *) echo "unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    tarball="node-v${NODE_VERSION}-linux-${node_arch}.tar.gz"; \
    base="https://nodejs.org/dist/v${NODE_VERSION}"; \
    curl -fsSLo "/tmp/${tarball}" "${base}/${tarball}"; \
    curl -fsSLo /tmp/SHASUMS256.txt "${base}/SHASUMS256.txt"; \
    grep -F " ${tarball}" /tmp/SHASUMS256.txt > /tmp/expected.sha256; \
    test -s /tmp/expected.sha256; \
    (cd /tmp && sha256sum -c expected.sha256); \
    tar -xzf "/tmp/${tarball}" -C /usr/local --strip-components=1 --no-same-owner; \
    rm -f "/tmp/${tarball}" /tmp/SHASUMS256.txt /tmp/expected.sha256; \
    node --version; \
    npm --version

ENV TZ=UTC
ENV NODE_PATH=/opt/node_modules
ENV SYNBAD_BIN=/opt/node_modules/.bin/synbad
# Protocol-level WebSocket keepalive is owned here, once: uvicorn's CLI reads
# UVICORN_WS_PING_INTERVAL/UVICORN_WS_PING_TIMEOUT from the environment
# (auto_envvar_prefix), and backend/main.py's __main__ reads the same names.
ENV UVICORN_WS_PING_INTERVAL=30 UVICORN_WS_PING_TIMEOUT=90

# Install the hashed lock, not the ranges: requirements.txt is the editable
# source, requirements.lock is its generated resolution. Regenerate the lock
# with scripts/util/regen_requirements_lock.py; CI fails when it is stale.
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r /app/requirements.lock

# Install Node.js production dependencies (only @syntheticlab/synbad)
WORKDIR /opt
COPY package.json package-lock.json ./
RUN npm ci --omit=dev

# Copy application code (config/ is NOT copied - mounted at runtime; examples live in the repo)
WORKDIR /app
COPY backend/ backend/
COPY frontend/ frontend/
COPY --from=css-builder /tmp/frontend/tailwind.min.css /opt/frontend/tailwind.min.css

# The data dir must be writable by the runtime user before it is switched. Importing
# backend.state creates the directory, so a bare `docker run` without a mount would
# otherwise crash on permissions.
RUN mkdir -p /app/data && chown -R appuser:appuser /app/data
VOLUME ["/app/data"]

# Liveness, not readiness: /health reports provider health and would restart the
# container during an upstream outage. /livez only fails once shutdown begins.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:${PORT:-8080}/livez').read()" || exit 1

# Run as non-root user
USER appuser

EXPOSE 8080
# Production: no --reload (config hot-reload handled by watchfiles on config dir).
# `exec` makes uvicorn PID 1; without it `sh` stays PID 1, does not forward
# SIGTERM, and Docker SIGKILLs the container after the 60 s stop grace, so the
# lifespan cannot drain the write batcher or checkpoint the WAL.
CMD ["sh", "-c", "exec uvicorn backend.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8080} --loop uvloop --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --log-level warning"]
