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
# create the non-root user. The uid/gid are pinned, not left to useradd's
# first-free choice: README and both compose files require `chown 1000:1000
# data`, so a base-image refresh that already owns 1000 must fail this build
# instead of silently moving appuser and breaking every documented deployment.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash appuser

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
# Protocol-level WebSocket transport bounds are owned here, once: uvicorn's CLI
# reads the UVICORN_* names from the environment (auto_envvar_prefix), and
# backend/main.py's __main__ forwards the same three names. UVICORN_WS_MAX_SIZE
# bounds one inbound frame before the app's 10 240-character receive cap can
# see it; the floor is the app owner's WS_MIN_TRANSPORT_FRAME_BYTES (4 UTF-8
# bytes per character, 40 960 bytes), and uvicorn's own default is 16 MiB.
ENV UVICORN_WS_PING_INTERVAL=30 UVICORN_WS_PING_TIMEOUT=90 UVICORN_WS_MAX_SIZE=65536

# Install the hashed lock, not the ranges: requirements.txt is the editable
# source, requirements.lock is its generated resolution. Regenerate the lock
# with scripts/util/regen_requirements_lock.py; CI fails when it is stale.
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r /app/requirements.lock

# Pre-seed the o200k_base encoding at build time. tiktoken fetches an uncached
# encoding with no timeout, so a container that starts offline (or air-gapped)
# would otherwise hang or fail at import. The env var is authoritative at
# runtime; this image therefore never downloads the encoding.
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken
RUN mkdir -p /opt/tiktoken && chown appuser:appuser /opt/tiktoken \
    && python -c "import tiktoken; tiktoken.get_encoding('o200k_base')" \
    && test -n "$(ls -A /opt/tiktoken)"

# Install Node.js production dependencies (only @syntheticlab/synbad)
WORKDIR /opt
COPY package.json package-lock.json ./
RUN npm ci --omit=dev

# Copy application code (config/ is NOT copied - mounted at runtime; examples live in the repo)
WORKDIR /app
COPY backend/ backend/
COPY frontend/ frontend/
# The image redistributes the vendored Chart.js bundles (MIT) and the
# self-hosted Inter font (OFL-1.1), and THIRD_PARTY_NOTICES.md promises to
# accompany every copy. Keep both root files beside the application code, at
# the repository root inside the image (`WORKDIR /app`).
COPY LICENSE THIRD_PARTY_NOTICES.md /app/
COPY --from=css-builder /tmp/frontend/tailwind.min.css /opt/frontend/tailwind.min.css

# Release gate for the stale-CSS family (finding 43): a bundle that predates the
# sources, or was built by a different Tailwind than package-lock.json resolves,
# renders wrong and logs nothing at runtime. Fail the image build here instead,
# using the artifact the css-builder stage just produced. The checker derives
# ROOT from its own path (parents[2]) and reads the lock, index.html, js/, and
# the two CSS sources from there, so it and both manifests live under /app.
COPY package.json package-lock.json ./
COPY scripts/util/check_built_css.py scripts/util/check_built_css.py
RUN python3 scripts/util/check_built_css.py /opt/frontend/tailwind.min.css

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

# OCI provenance. The publish workflow and the no-push CI build override these
# through buildx's `labels:` input, whose values are owned once by
# scripts/util/docker_oci_labels.sh. A plain local build keeps these defaults;
# an empty revision/version/source means "unknown", never an invented value.
ARG OCI_TITLE="ModelWatcher"
ARG OCI_DESCRIPTION="Real-time LLM API monitoring dashboard"
ARG OCI_SOURCE=""
ARG OCI_VERSION=""
ARG OCI_REVISION=""
LABEL org.opencontainers.image.title="${OCI_TITLE}" \
      org.opencontainers.image.description="${OCI_DESCRIPTION}" \
      org.opencontainers.image.source="${OCI_SOURCE}" \
      org.opencontainers.image.version="${OCI_VERSION}" \
      org.opencontainers.image.revision="${OCI_REVISION}" \
      org.opencontainers.image.licenses="MIT"

# Production: no --reload (config hot-reload handled by watchfiles on config dir).
# `exec` makes uvicorn PID 1; without it `sh` stays PID 1, does not forward
# SIGTERM, and Docker SIGKILLs the container after the 60 s stop grace, so the
# lifespan cannot drain the write batcher or checkpoint the WAL.
#
# Shipped HTTP parser: no --http flag, so uvicorn's `auto` selects httptools
# (installed by uvicorn[standard]). That parser buffers request headers,
# including an incomplete header, before the ASGI app runs, so
# ConnectionLimiterMiddleware cannot count or bound that socket. This is a hard
# deployment requirement, not tuning: NEVER publish this port directly. Keep
# the compose `127.0.0.1:${PORT}:${PORT}` mapping and put a front proxy in front
# that bounds request headers (`large_client_header_buffers 4 8k` and
# `client_header_timeout 60s`; see docs/DEPLOYMENT.md) and buffers bodies
# (`proxy_request_buffering on`). h11 would cap one incomplete event at 16 KiB,
# but it leaves the same per-socket aggregate and is not a complete fix; the
# proxy is the aggregate bound. Unsupported: publishing the container port
# directly, or proxying with unbounded request headers.
CMD ["sh", "-c", "exec uvicorn backend.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8080} --loop uvloop --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --log-level warning"]
