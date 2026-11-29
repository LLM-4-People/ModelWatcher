# ── Stage 1: Build Tailwind CSS ──────────────────────────────────────────────
FROM node:22-slim AS css-builder
WORKDIR /tmp
COPY package.json package-lock.json ./
# Copy every frontend input, not a hand-listed subset: Tailwind scans index.html
# and js/*.js (@source) and resolves @import "./tokens.css". Enumerating files
# here meant a new stylesheet silently broke the image build.
COPY frontend/ frontend/
RUN npm ci && npm run build:css

# ── Stage 2: Python runtime ──────────────────────────────────────────────────
FROM python:3.13-slim-trixie
WORKDIR /app

# Install tzdata for timezone support, create non-root user
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

# Install Node.js from NodeSource (clean, version-pinned, no fragile binary copying)
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

ENV TZ=UTC
ENV NODE_PATH=/opt/node_modules
ENV SYNBAD_BIN=/opt/node_modules/.bin/synbad

# Install Python dependencies (compatible ranges; resolution is verified by CI)
COPY requirements.txt .
RUN pip install --no-cache-dir -r /app/requirements.txt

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
# Production: no --reload (config hot-reload handled by watchfiles on config dir)
CMD ["sh", "-c", "uvicorn backend.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8080} --loop uvloop --proxy-headers --forwarded-allow-ips \"${FORWARDED_ALLOW_IPS:-127.0.0.1}\" --log-level warning --ws-ping-interval 30 --ws-ping-timeout 90"]
