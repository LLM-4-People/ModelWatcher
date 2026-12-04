# Security policy

## Supported versions

We provide security fixes for the latest released version only. Older versions may not receive backports.

| Version | Supported          |
|---------|--------------------|
| Latest  | :white_check_mark: |
| Older   | :x:                |

## Reporting a vulnerability

**Do not open a public GitHub issue for security vulnerabilities.**

Send the report privately, using whichever channel below actually reaches the maintainers:

1. **Email**: `hello@llm4people.dev`. This address is published in the repository's own commit history and its domain accepts mail, so it works regardless of any GitHub repository setting.
2. **GitHub private vulnerability reporting**: the **Report a vulnerability** form at <https://github.com/LLM-4-People/ModelWatcher/security/advisories/new>, if the repository's Security tab offers it.

GitHub only serves that form while the maintainer has private vulnerability reporting enabled (Settings -> Code security -> Private vulnerability reporting). **Maintainers: keep that setting enabled**, otherwise this document's GitHub channel silently disappears and email is the only private route.

Either channel lets us fix the issue before it becomes public knowledge. Never include a working provider API key, a push endpoint, or another credential; describe where it came from instead.

Include the following in your report:

- Description of the vulnerability and its potential impact
- Steps to reproduce or a proof-of-concept
- Affected component(s) (backend, frontend, WebSocket, push notifications, etc.)
- Suggested fix, if you have one

## Response timeline

- **Acknowledgment**: within 7 days
- **Assessment**: within 30 days
- **Fix or mitigation**: depends on severity and complexity

We will keep you informed of our progress and coordinate a disclosure timeline with you.

## Security considerations

ModelWatcher is a self-hosted monitoring dashboard. When deploying:

- **API keys** are stored in `config/models.yaml` or environment variables - never commit them to version control. The `config/*.yaml` files are gitignored by default.
- **HTTPS** is required for web push notifications (VAPID protocol). Use a reverse proxy (nginx, Caddy, Traefik) with TLS.
- **VAPID keys** are auto-generated on first run in `data/vapid_private.pem` and `data/vapid_public.txt`. Back these up - if lost, all existing push subscriptions become invalid.
- **SQLite database** (`data/metrics.db`) contains test results and push subscription endpoints. Protect the `data/` directory with appropriate filesystem permissions. Set `MW_DATA_DIR` to relocate all mutable state (database, VAPID keys, favicons) when the default path is not appropriate.
- **Rate limiting** is applied to push subscribe/unsubscribe, preferences, validate, test, client error, and notification-history endpoints. Subscription validation and history share one per-IP lookup budget. Adjust in `config/app.yaml` under `notifications.rate_limits`.
- **Request body size** is limited to 1MB by `MAX_REQUEST_BODY_BYTES` in `backend/state.py`.
- **WebSocket connections** are origin-checked and connection-limited. Configure `websocket.allowed_origins`, `websocket.max_connections`, and `websocket.max_connections_per_ip` in `config/app.yaml`; `server.max_connections` bounds in-flight HTTP requests, not the socket count.
- **Error messages** are template-based (never pass through raw provider error messages) and PII-scrubbed via regex patterns for API keys with recognised prefixes (including Google `AIza` and xAI `xai-`), full bearer token values (JWTs and Google `ya29.` tokens after `Bearer `), org IDs, project IDs, and UUIDs. A key shape without a recognised prefix is not guaranteed to be redacted.
