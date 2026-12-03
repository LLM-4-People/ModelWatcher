# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

**Primary: the operator.** One person (or a small team) runs this deployment. They own
the provider list and the API keys, they pay the inference bill, and they are the first
to hear about an outage. They open the dashboard many times a day for a ten-second
read: what is down, what got slow, what changed since this morning. They also open it
during an incident, when they need the error text, the last good numbers, and the
timeline without clicking around.

**Secondary: the developer choosing or debugging an endpoint.** They compare providers
and models before committing, or they are chasing a latency regression in their own
integration. They read the detail view, the history table, and the methodology, and
they care that the numbers are comparable and honestly labeled.

Both audiences were confirmed in the design brief, with the operator taking priority
when the two needs conflict.

## Product Purpose

ModelWatcher continuously tests LLM API endpoints the way a client would use them and
publishes the results as a live dashboard. It exists because vendor status pages and
marketing benchmarks do not answer the only question that matters operationally: is
*this* endpoint, with *my* key, from *this* network, fast and reliable right now.

Success is an operator who can answer "is it us or is it them?" in seconds, and a
developer who can trust that two numbers on the screen were measured the same way.

## Positioning

Four test types share one scheduling model and one result contract across three result
tables:

- **benchmark** — a long streaming completion with full latency, inter-token, stall,
  batching, and throughput metrics;
- **health** — a minimal request that proves reachability and measures time to first
  token cheaply and often;
- **audit** — SynBad capability suites;
- **probe** — capability detection (vision, tools, structured output, cache, thinking).

Benchmark and health records live in `test_results`; audit results in `audit_results`;
probe results in `probe_results`.

Any OpenAI-compatible or Anthropic-compatible endpoint can be added from YAML with no
code change, and the same benchmark is replayed on a schedule so a regression is a
measured fact rather than a user complaint. The measurement detail — network RTT
subtraction, per-token normalization of batched streams, artifact filtering, thinking
time separated from answer time — is the part a neighboring dashboard cannot copy
without rebuilding the pipeline.

## Operating Context

- Deployed as a single Docker container behind a reverse proxy, with SQLite on a
  mounted volume; configuration lives in three YAML files that hot-reload.
- API keys arrive through environment variables referenced from `models.yaml`.
- The dashboard is a read-only public surface by default: there are no accounts, no
  sessions, and no write APIs beyond push subscriptions and notification preferences
  scoped to a browser-generated client id, the test-push endpoint (`POST /api/push/test`,
  which delivers a real notification to the stored subscription it names; the endpoint
  URL is itself the bearer capability), and the rate-limited client-error log sink.
- Operators keep the tab open on a second monitor and rely on web push when they are
  away. Mobile use is real but secondary: a phone check after a push notification.
- Tests cost real money and real rate-limit budget, so cadence, token ceilings, and
  concurrency are operator-tuned settings, not constants.
- The service worker is push-only. There is no offline mode and no cached app shell.

## Capabilities and Constraints

Confirmed behavior, all of it enforced by code:

- Benchmarks, health checks, audits, and probes are scheduled per model with separate
  intervals, a global concurrency cap, and a per-provider concurrency cap.
- Metrics cover TTFT (network-adjusted), TPS, TPOT, raw and effective inter-token
  latency, stall and hiccup counts, batching ratio, burst arrival, thinking duration,
  and composite consistency/speed/reliability scores with continuous tiers.
- Status is derived from evidence: online, degraded, offline (the `error` state), or
  unknown, with the degradation source (benchmark or health) tracked so a clean health
  check cannot hide a benchmark-owned problem.
- History is retained for a configured window; charts aggregate server-side into
  buckets that plot the arithmetic mean as the centre and the observed min/max as the
  envelope, identically on every path. There is one band policy — no `band_kind`
  discriminator and no percentile band.
- Notifications fan out to web push, WebSocket toasts, and in-app history, filtered by
  one server-side preference function; webhooks use their own per-event toggles and
  provider/model allowlist.
- Models can be archived by a `models.yaml` directive, or automatically after a
  configured offline duration; archived models keep their history. Benchmarks,
  probes, and audits stop, but an auto-archived model still gets a health recheck
  at `auto_archive.recheck_interval` and is restored when it answers. A manual
  archive is never probed.

Constraints that future work must respect:

- Single-tenant by design. Do not add user accounts, roles, or per-user data without an
  explicit product decision.
- The public dashboard exposes provider names, model ids, and measured performance.
  It must never expose API keys, key-validity state, org ids, or webhook secrets.
- SQLite is the only datastore; there is no external queue or cache service.
- Every new measurement must have one definition, one unit, and one label shared by
  backend, API, and UI.

## Brand Commitments

- Name: **ModelWatcher** (configurable per deployment through `app.name`).
- Mark: a neon eye fused with a radar sweep and a node graph, cyan and aqua on deep
  navy. The user explicitly asked to **refine this mark**, not replace it. The refined
  asset is text-free and ships as a 32/48/192/512 icon set plus a 1200×630 social card.
- Voice: precise, calm, operator-to-operator. Numbers first, no marketing adjectives,
  no exclamation marks. Errors name the problem and the recovery.
- Palette home: deep navy `#0c1220`, cyan/aqua accents, slate neutrals, amber for
  degraded, red for offline (the `error` state), green for online. Light mode is a real
  first-class theme, not an inversion.
- Typeface: Inter for UI and data, with tabular numerals wherever numbers can change.

## Evidence on Hand

- Live deployment: `https://stats.ai4fun.dev` (production), serving this repository.
  Any staging instance is self-hosted and optional; do not claim one is live without
  checking its `/livez`.
- Real measurement history in SQLite, including degraded and failed runs, which is the
  source for every chart and table.
- `scripts/tests/` contains the deterministic suite (startup smoke, migrations,
  measurement units, design-token contract, and API contracts) that runs in CI.
- No customer testimonials, logos, or case studies exist. Do not fabricate them.

## Product Principles

1. **Measure what the user feels.** Wall-clock latency, inter-chunk gaps, and stalls
   outrank provider-reported token counts; when the two disagree, the pipeline
   cross-validates and says which one it trusted.
2. **One fact, one owner.** Every threshold, limit, label, and default has exactly one
   authoritative definition that every consumer reads.
3. **Honest labels beat pretty charts.** A bucket plots the arithmetic mean as its
   centre and the observed min/max as its envelope; there is no percentile band to
   label. If a median is unmeasurable, the value is absent rather than zero.
4. **The operator's ten seconds come first.** Status, direction of change, and the
   failing error are visible before any detail requires a click.
5. **Fail loudly, never silently.** Every swallowed error is a future outage; logs,
   tests, and status codes must say what happened.

## Accessibility & Inclusion

Target WCAG 2.2 AA for both themes. Confirmed requirements:

- Every interactive control is keyboard reachable with a visible focus ring; dialogs
  move focus in, trap it, and return it to the trigger.
- Status is never conveyed by color alone: dots carry glyphs and accessible names.
- `prefers-reduced-motion` disables the testing pulse, entrance animations, and theme
  transitions.
- On touch layouts, primary controls are at least 32 px high — pills, tabs, toggles,
  load-more, calendar days, and header icon buttons. Every other control there keeps a
  target of at least 24 px, and a card's name button sits inside the card's full pointer
  target. The layout is usable at 360 px wide.
- Numbers use tabular figures so values do not shift while updating.
