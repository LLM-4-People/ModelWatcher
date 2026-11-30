# Quality and audit record

This document records the round-5 quality audit of ModelWatcher and the round-6
and round-7 follow-up audits: the domains that were audited, the findings each
produced, how the fixes were approached, and the gate that prevents the same
defects from returning. It is a record of evidence, not a claim that the code is
defect-free.

## Table of contents

- [Purpose](#purpose) - What this record covers and what it does not
- [Method](#method) - Read-only audits, proof, severity scale
- [Findings](#findings) - Derived counts per domain
  - [Round 6 follow-up](#round-6-follow-up) - The follow-up audit's count and themes
  - [Round 7 follow-up](#round-7-follow-up) - The second follow-up audit, its counts, and the history/retention work
- [Status by domain](#status-by-domain) - What was fixed and what remains tracked
- [Fix approach](#fix-approach) - Owner-level fixes, not symptom masks
- [Verification gate](#verification-gate) - Commands that must pass
- [How to reproduce](#how-to-reproduce) - Run the gate and probe a deployment
- [Tracked residual work](#tracked-residual-work) - Known, non-blocking debt

## Purpose

The audit's goal was to find correctness, durability, security, accessibility, and
contract defects in the working tree and fix each one at its owner. `docs/API.md`
documents the HTTP contract; `docs/ARCHITECTURE.md` documents the design. This page
documents the audit itself: counts, decisions, and the checks that keep the fixes
honest.

It does not replace the test suite. A green gate is evidence that the encoded
invariants hold, not proof that every possible defect is absent.

## Method

Ten read-only audits covered the tree at the audited commit. Each auditor was
required to prove a finding with an executed probe (temporary SQLite database, an
in-process Starlette `TestClient`, a Node fixture, or a GET-only request against the
deployed site) or a concrete code path and its observable consequence. Findings carry
a severity:

| Severity | Meaning |
|----------|---------|
| **P0** | Data loss or corruption, security bypass, crash, or a wrong published measurement |
| **P1** | User-visible wrong behavior, contract or documentation drift, or a resource leak |
| **P2** | Hygiene, dead code, duplication, or minor performance debt |

Every finding named a file and line, a mechanism, evidence, an owner-level fix, and a
prevention test. A finding without a repro or a concrete failure path was dropped; so
were style preferences and hypothetical scale concerns.

The dependency review (`deps-pr6.md`) was a merge-safety review of Dependabot PR #6,
not an audit domain: it produced no severity-classified findings and is therefore not
counted below. The security domain was audited twice; `security-verified.md` supersedes
`security.md`, and only the verified file's findings are counted here.

## Findings

The table below is the round-5 record. Round-6 counts are reported separately and are
not folded into it.

Counts are derived from the `- severity:` lines in the audit records, after removing
the superseded security file. They are: **1 P0 · 23 P1 · 56 P2** across ten domains.

| Domain | Scope | P0 | P1 | P2 | Total |
|--------|-------|----|----|----|-------|
| Lifecycle, concurrency, scheduling | `main.py`, `scheduler.py`, `gate.py`, `config.py`, `state.py` | 1 | 3 | 0 | 4 |
| Persistence and durability | `db.py`, `db_push.py`, `db_probe.py`, `migrations.py`, `batch.py` | 0 | 3 | 5 | 8 |
| Performance and resources | routes, stats, caches, chart and startup cost | 0 | 1 | 2 | 3 |
| Measurement accuracy and units | streaming, stats, probe/audit, chart maths, formatting | 0 | 2 | 4 | 6 |
| API and client contracts | routes, stats, schemas, WebSocket, clients, `API.md` | 0 | 2 | 7 | 9 |
| Frontend runtime | ES modules, service worker, modal, charts, WebSocket | 0 | 4 | 6 | 10 |
| Design, accessibility, identity | HTML/CSS, dialogs, help panel, tokens, brand | 0 | 3 | 6 | 9 |
| Security and privacy | errors, validation, SSRF, headers, rate limits, file modes | 0 | 2 | 5 | 7 |
| Rules and single sources of truth | whole repository | 0 | 1 | 13 | 14 |
| Delivery, CI, docs accuracy | workflows, Docker, dependencies, scripts, docs | 0 | 2 | 8 | 10 |
| **Total** | | **1** | **23** | **56** | **80** |

### Round 6 follow-up

Ten independent auditors ran read-only over commit `dc8df8c`; every finding required an
executed probe or a concrete failure path. They proved **51 findings: 0 P0 · 16 P1 ·
35 P2**, and all of them are fixed in the round-6 fix commit (the commit this document
change ships with). The themes, one line each:

- **Durability and archive** - one `db.archive_models()` sequence (reserve → flush →
  busy re-check → prune → persist) for manual and auto archives, a serialized
  `WriteBatcher.flush()`, transactional `db_push` writes, and a prune failure that
  leaves the model unarchived so the next cycle retries.
- **Retention and measurement** - retention reconciles the cached start timestamp and
  invalidates the served ranges; one integer cell index (with `CELL_SNAP`) and one
  exact-count reliability calculation make RAM and SQL buckets agree, and modal
  buckets carry the same field set on both paths.
- **HTTP negotiation** - `Accept-Encoding: gzip;q=0` is respected through one q-value
  parser, `Vary: Accept-Encoding` is present on 200 and 304, and all-provider
  `/api/metrics` shapes reuse the cached body instead of storing a duplicate.
- **API contract drift** - `/api/metrics` declares its 404, `until` is documented
  inclusive, client-error/prefs request-validation failures are documented as 422,
  and trend changes are documented with their real sign.
- **Security and log bounds** - external text is sanitised at the log sink, unsafe
  endpoint characters are rejected at the boundary, provider titles/descriptions are
  truncated at ingestion, and favicon host scope compares hostnames.
- **Frontend runtime and accessibility** - a rebuilt modal canvas is reclaimed, the
  full audit result survives a stripped poll, sort headers and day toggles are real
  controls, the mobile notification sheet is modal with a name for every switch, and
  `last_success_*` advances only on a completed benchmark.
- **Performance bounds** - HuggingFace enrichment caps its candidates and total
  budget with a per-process miss cache, push fan-out runs on a dedicated,
  swappable pool and is dispatched fire-and-forget, and the bucket attach passes
  use one cell map.
- **Docs and CI** - the CI count and job rows, package listings, WebSocket message
  table, and structure/debt wording match the tree, enforced by
  `scripts/tests/test_docs_contract.py`.

### Round 7 follow-up

Ten independent audits ran read-only over commit `61572e6`, plus a user-requested
history/retention follow-up and an independent verification pass (`V5`). Every
finding was reproduced with an executed probe before its fix: a throwaway SQLite
database through the real `db.init()`/scheduler, an in-process Starlette
`TestClient`, real frontend modules under Node with fakes only for
DOM/Chart/WebSocket/IndexedDB, or a GET/HEAD-only request against the deployed
site. They proved **76 findings: 0 P0 · 3 P1 · 27 P2 · 46 P3**. All are fixed at
their owners in the round-7 change set; the one remaining operator action is the
Tailwind rebuild, because the served bundle itself is a deployment artifact, and
the new release gate (`scripts/util/check_built_css.py`) now verifies the class
coverage and banner version instead of trusting them. The two P1 config defects
(an enabled audit with no suites, and a hot reload that exits instead of keeping
the previous config) are gate-covered. Findings 71–76 came from the independent
M verifier: one P2 (startup/reload persisted a benchmark-only R trend) and five
P3 (pre-v36 sequence adoption, a NULL-sensitive retention predicate,
cap-truncated range R, the display-spec contract, and a dead `_availability_pct`).
Numbered: 71 (P2) startup/reload stored a benchmark-only R trend, now
`stats.entry_trends()`; 72 (P3) a pre-v36 `write_seq = 0` row was treated as
absent, now adopted; 73 (P3) a NULL-key archived row could null the retention
predicate, now excluded; 74 (P3) a capped modal fetch published truncated R, now
exact SQL counts; 75 (P3) the display spec had no executed cross-language gate,
now `test_measurement_parity.py`; 76 (P3) dead `_availability_pct`, removed.

| Domain (audit) | Findings | What changed |
|----------------|----------|--------------|
| Security and resource bounds (5) | 8 | Metadata bodies cap at 2 MB and stream error bodies at 8 KB before parsing/truncation; every free-text metadata field is bounded at ingestion; log URLs drop userinfo/query/fragment; a rejected WS origin and provider ids are sanitised before logging; push ports must be 1–65535 and the endpoint length check precedes the unsafe-character scan. |
| Durability and concurrency (2) | 4 | `model_state.write_seq` (v36) makes snapshot order, not commit order, decide which state row survives a capacity fallback; `archive_models()` reserves candidates before the barrier flush so a dispatch cannot race the prune; memo tags are read before compute; the push pool is swapped under one lock and never cancels a live fan-out. |
| Test quality (10) | 8 | conftest isolates process globals, the deploy reload is executed rather than source-grepped, the success-slot matrix includes `degraded`/`available:false` and cross-checks the SQL loader, request-ID contrast reads the real templates, the calendar test has both in-range and out-of-range controls, and the HuggingFace test has a positive control. |
| Performance and indexes (8) | 3 | The unused DESC `idx_results_model_ts` is dropped and `UNUSED_INDEXES`/`drop_unused_indexes()` enforce the end state on every boot; push dispatch is scheduled fire-and-forget so one fan-out cannot block the next result batch or hold a provider slot. |
| API and HTTP contract (4) | 7 | History cursors page only the timeline order (`cursor_sort_error()`; `before_id` requires `before`); a 405 forwards its `Allow`; one provider-filter normaliser serves both routes; `gzip;q=0` and `GZIP` negotiate through one parser; a missing built CSS is a 404 with a stale-bundle warning, not a 500. |
| Frontend runtime (6) | 6 | `initChart()` owns the "build when ready" queue so a cold health chart builds once; the audit carry rule compares `ts_epoch`; the success-slot predicate matches the server (`available !== false && success`); `archived`/`archived_by` land on the registry entry and summaries reconcile; IndexedDB open is bounded; provider filters use `URLSearchParams`. |
| Accessibility and design (7) | 10 | Focus survives subtree rebuilds through `data-focus-key`/`withPreservedFocus()`; notification items are real buttons in lists; selection is exposed with `aria-pressed`; selected pairs, chips, banner text, and the focus ring use AA tokens, and the DESIGN prose matches `tokens.css`. |
| Measurement (3) | 6 | `stats.display_value()` is the one printed-number rule and mirrors `format.js::displayValue`, so a printed value reclassifies into its own tier; reliability is one all-check scope from exact counts, including the response-level range score at the fetch cap; the cross-type overlay ends at the newest plotted cell; RAM and SQL share `_cell_index = floor(q + CELL_SNAP)`. |
| Docs, config, delivery (9) | 9 | `audits.yaml` with `enabled: true` and no suites fails startup; an invalid hot reload exits rather than silently keeping the old config; `request_options`/`headers` are validated; `reset_epoch` honours `MW_MODELS_YAML`; docs/examples match required keys; the deployment notes stop claiming round-5 changes are new. |
| Regression diff (1) | 3 | The duplicate audit-carry finding is fixed in one owner, the push endpoint scans length before characters, and the `last_success_*` conflict is resolved to the server's `available && success` contract rather than a second client definition. |
| History and retention follow-up | 6 | Retention exempts archived models (`NOT_ARCHIVED_SQL`) and repairs/clears `first_ts_epoch`; `max` is a terminal range key; `history_ranges` needs only one row; saved named presets revalidate and recompute at open; a bounded empty table shows "Show all time"; archived-only providers label their count. |
| Verification follow-up (M) | 6 | A restart or reload persists the all-check R trend through `stats.entry_trends()` instead of a benchmark-only map; a pre-v36 `write_seq = 0` row is still adopted; `NOT_ARCHIVED_SQL` filters NULL keys so retention cannot be silently disabled; a saturated modal fetch scores R from `db.query_range_reliability()` exact counts; the display spec is enforced by a Node-executed parity test; and the dead `_availability_pct` helper is gone. |

The domain split above counts findings by their audit record; the totals are the
same 76. The config validation extraction is debt paid down rather than a finding:
`backend/config.py` went from 1292 to 639 lines (the 337-line `_validate_config`
function is gone), the pure rules moved to `backend/config_validation.py`, the
validation order and every error string are unchanged (a 190-case matrix), and the
structure allowlist entries for the old shape were deleted rather than re-pinned.

The fixes are pinned by the suites named in `docs/DEVELOPMENT.md`:
`test_measurement_parity.py` (printed value/tier through the Node-executed display contract, cell grid, overlay, R scope),
`test_history_retention.py` (archived retention, `first_ts_epoch`, terminal `max`),
`test_http_contract.py` (405 `Allow`, filter normaliser, gzip/Vary, built CSS),
`test_external_bounds.py` (capped bodies, text bounds, safe URLs, push order),
`test_notification_dispatch.py` (fire-and-forget push, pool rebuild),
`test_migrations.py` (v36/v37, boot-time index end state), with the frontend work
covered by `test_frontend_runtime.py`, `test_frontend_api_contract.py`, and
`test_design_tokens.py`. `V5` independently reproduced audit-6 items 31–36 from a
clean archive of the base commit, so those pre-fix failures are evidence rather
than assertion.

## Status by domain

| Domain | Status | What changed |
|--------|--------|--------------|
| Lifecycle | **Closed** | The scheduler's wait is unconditional and floored (`_MIN_LOOP_WAIT`), so a due-but-undispatchable test type cannot spin the loop; `_test_type_available()` owns dispatchability for both `_due_tests()` and `_next_due_in()`. `run_test()` re-resolves the registry after the gates, so a model removed while queued cannot run or write rows. `app.static_url_prefix` is startup-only. `degraded_since` is persisted and replayed instead of re-derived from the last benchmark. |
| Persistence | **Closed** | Batched writes are bounded and three-state (`buffered` / `flush_now` / `rejected`); a rejected row writes synchronously and a failed durable write rolls the cache snapshot back. Snapshot order is enforced by `model_state.write_seq`, a recreated entry adopts any durable row (including a pre-v36 `write_seq = 0`), and archive candidates are reserved before the barrier flush. Audit/probe writes share the transactional boundary. `db.init()` is re-entrant. Counters are lifetime values owned by the write path. Migration v11/v13 assert their postconditions. `first_ts_epoch` no longer persists `0`, and `NOT_ARCHIVED_SQL` filters NULL keys so retention cannot be silently disabled by an archived NULL-key row. |
| Performance | **Closed** | `WriteBatcher` has a hard `write_batch_max_pending` capacity and the scheduler stops dispatching while saturated. Cleanup computes the stale set in Python from indexed `DISTINCT model_key` scans instead of a wide `NOT IN` under the write lock. JS import rewriting resolves the tree mtime once per request. |
| Measurement | **Closed** | One bucket grid (`_cell_index`) puts a record in exactly one cell on every path; the centre is the arithmetic mean and the band is observed min/max, and the cross-type overlay is bounded by the newest cell end. `display_value()` is the printed token the tier classifies, and a Node-executed parity test runs the real `displayValue` so the two cannot drift. Reliability is one all-check scope from exact counts, and the modal range recomputes it from exact SQL counts when the fetch hits `history_query_limit`; the persisted trend goes through one `entry_trends()` owner, so a restart or reload cannot store a benchmark-only R. Provider score trends use the median of signed deltas with the direction derived from the sign. A reasoning-only 200 remains `available` (reachable) without being a successful benchmark. |
| API contracts | **Closed** | The published OpenAPI 422 uses `ErrorResponse`, matching the body the server returns. History pages use the composite `(before, before_id)` cursor. `view=health` requires `test_type=health`. REST and WS both project trends through `ui_trends()` to the three score trends plus `since_ts`, while the full per-metric map stays internal. Documented limits, 404s, and health-history support match the handlers. |
| Frontend runtime | **Closed** | Push validation is tri-state: only a definitive `200 {"valid": false}` unsubscribes, and every transient/unknown outcome keeps the subscription. A modal chart survives a provider refresh (`chart._full`), removed models are pruned from client state, and `#modal-scroll` resets on open. A late Chart.js load replays every queued chart, focus survives a subtree rebuild, and a blocked IndexedDB upgrade settles instead of hanging `init()`. History uses a monotonic sequence plus a per-open generation. A superseded socket cannot write shared state. Deploy-version polling reloads on the first poll after an outage. |
| Design and accessibility | **Closed** | The help panel is `hidden` + `inert` while closed and carries `aria-modal` only while open, with the WAI-ARIA tabs pattern and roving tabindex. Closed accordions are inert. The modal title is phrasing-only content. Rebuildable controls carry focus keys and restore focus, notification items are real buttons in lists, selection is exposed with `aria-pressed`, and the selected pairs, chips, banner text, and focus ring meet WCAG AA. The toast dismiss target is 24×24. `TAGLINE` owns the social-card copy. |
| Security | **Closed** | Provider text reaches a stored/served error only through the `_ERROR_TEMPLATES` allowlist; unknown codes emit no tag. Favicon fetching is IP-pinned with per-hop re-validation, `Host`, and TLS `sni_hostname`. The global 500 handler re-applies the shared security-header builder. `/api/notifications` and `/api/push/validate` share the client-id lookup budget. The VAPID private key is `0600` and `data/` is `0700`. The documented CSP matches the enforced `connect-src 'self'`. |
| Rules | **Closed, size debt frozen** | Invalid `audits.yaml` fails fast instead of silently disabling auditing. `higher_is_better` is a required boolean. `CARD_BUCKETS` has one owner (`state.CARD_BUCKETS`), and provider-metadata fetches spend `http_connect_timeout` through one helper. Ad-hoc `split("::")` call sites now use `parse_model_key()`, and the test-only `isRangeLoading()` export and duplicate `api.js` import are gone. The chart-view vocabulary has one owner (`state.CHART_VIEWS`), history sort keys have one owner (`db.sort_keys()`), FastAPI is the only numeric query parser, `providers_needing_fetch()` has no code-side default, and the WebSocket keepalive is owned by the Dockerfile `ENV`. Document validation lives in the pure `config_validation.py` (the 337-line function in `config.py` is gone). Existing size debt is frozen by `scripts/tests/test_structure.py` and may not grow; the ratchet now also covers shipped JavaScript file size at the same 900-line production cap (production Python functions stay at 80, and JavaScript function length is not measured). |
| Delivery and docs | **Closed, 1 exception by decision** | Dependencies resolve through `requirements.lock` with hashed installs, and the Docker bases are digest-pinned with a checksum-verified Node tarball. The scale-test utility resolves the repository root. Deployment health/restart wording, backend module counts, and the complete suite table match the tree. Core dumps are ignored and CODEOWNERS names real owners. AGENTS.md stays untracked by explicit policy (below). |

## Fix approach

Every fix changed the owner of the behavior, not the call site that observed it:

- **One owner per fact.** Tier resolution lives in `tier_idx()`, bucket geometry in
  `_cell_index`/`_bucket_start`/`_containing_bucket`, card bucket count in
  `state.CARD_BUCKETS`, labels in `state.py`, the card tagline in `TAGLINE`, and
  the CSP in `middleware._csp()`. Duplicate constants were deleted rather than kept in
  sync by hand.
- **Validate at the trust boundary.** `audits.yaml` joins `app.yaml` and `models.yaml`
  in failing fast with a `ValueError` naming the file and path, before any in-memory
  config is mutated. Request bodies are bounded by schema and middleware, and provider
  error text is mapped through templates before it can be stored or served.
- **Make durability explicit.** A result is published only after SQLite accepts it:
  the cache entry is snapshotted, the insert and `model_state` upsert share one
  transaction, and a refused write restores the snapshot. Buffered writes have a hard
  capacity and a synchronous fallback. Cancellation drains to commit or rollback.
- **Revalidate after waiting.** A model can disappear while a test waits for a
  concurrency permit, so the registry is checked again after the gates. A socket or a
  fetch response can be superseded while it is in flight, so the modal tracks the
  model, view, generation, and monotonic sequence.
- **Make state match the accessibility tree.** A visually collapsed element is also
  `inert` and `aria-hidden`; a hidden dialog is `hidden`; a selected tab reports
  `aria-selected`; a target is at least 24×24. These are state-owner changes, not CSS
  patches.
- **Encode the defect as a test.** Each class of bug has a deterministic prevention
  test (listed in `docs/DEVELOPMENT.md`). The suite uses a temporary data directory, an
  in-process `TestClient`, and Node fixtures, so the gate needs no API keys, network,
  or production database.

## Verification gate

Run from the repository root. Every command exits non-zero on failure.

```bash
set -euo pipefail

# Python: lint, byte-compile, import graph, full deterministic suite
ruff check backend scripts
python3 -m compileall -q backend
python3 scripts/util/_check_imports.py
python3 -m pytest scripts/tests/ -q -p no:warnings   # includes the size ratchet (test_structure.py)

# Frontend: syntax and the chart regression fixture
for f in frontend/js/*.js frontend/js/vendor/*.js frontend/sw.js; do node --check "$f"; done
node scripts/tests/test_chart_normalization.mjs

# Generated assets and patch hygiene
python3 scripts/util/check_brand_assets.py
python3 scripts/util/scale_test_db.py --help
git diff --check
```

The documentation-specific subset is useful while editing docs:

```bash
python3 -m pytest \
  scripts/tests/test_docs_contract.py \
  scripts/tests/test_toc_anchors.py \
  scripts/tests/test_repo_hygiene.py \
  scripts/tests/test_brand_assets.py \
  scripts/tests/test_workflow_pipelines.py \
  -q -p no:warnings
```

CI runs the same gates in `.github/workflows/ci.yml`: the Python job (ruff,
byte-compile, import graph, pytest), the dependency-lock job (regenerate, diff,
hashed install), the frontend job (ES-module syntax, harness `--help`, Tailwind
build), and the Docker job (build and smoke-run). A deployment is not ready to ship
until those jobs are green for the exact commit.

## How to reproduce

The audits were read-only and their raw records are not tracked. Two things are
reproducible from the repository:

1. **Run the gate** with the commands in [Verification gate](#verification-gate). This
   re-runs every prevention test the fixes added, against an isolated temporary data
   directory.

2. **Probe a running deployment** with GET-only requests. These are safe against a
   live instance and cover the contracts the audits touched.

```bash
# Liveness (process alive) and readiness (scheduler plus at least one model up)
curl -fsS https://stats.ai4fun.dev/livez
curl -fsS https://stats.ai4fun.dev/health

# Runtime config: intervals, tiers, time ranges, label vocabulary
curl -fsS https://stats.ai4fun.dev/api/config

# Metrics shape (substitute a provider name from /api/providers)
curl -fsS "https://stats.ai4fun.dev/api/metrics?providers=DeepSeek"
curl -fsS -o /dev/null -w '%{http_code}\n' \
  "https://stats.ai4fun.dev/api/metrics?model=DeepSeek::deepseek-chat&type=history&limit=5"
```

The chart, database, scheduler, and frontend findings were reproduced with the
fixtures now owned by `scripts/tests/`: `fresh_db` (real temporary SQLite through
`db.init()`), Starlette's `TestClient`, the Node chart fixture, and the scheduler
liveness harness. Their docstrings state the defect each one locks.

## Tracked residual work

These are known, non-blocking items from the audits that remain after rounds 5, 6, and 7.
They are tracked here so they are not silently rediscovered as new findings.

| Item | Domain | Why it is not release-blocking |
|------|--------|-------------------------------|
| Several production modules and functions exceed the repository's own size limits. `scripts/tests/test_structure.py` records each existing violation in an exact allowlist and fails on any growth or new violation. | Rules | Structural debt with no observed behavior defect, now frozen rather than unbounded. Splitting a module is a refactor to schedule deliberately; the ratchet prevents new debt and makes each removal visible. |
| `AGENTS.md` is deliberately untracked (`.gitignore` comment plus `test_repo_hygiene.py`). It contains local host paths and the private-remote procedure, and the GitHub mirror is public. | Delivery | Accepted by decision; `docs/ARCHITECTURE.md` carries the public architecture contract. |
| The documented staging instance can be down (502), so harness commands that target it are not always runnable. | Delivery | Environment availability, not a code defect; the deterministic suite uses no network. |
| A manual archive (`archived: true` in `models.yaml`) for a model that is running a test is deferred: `db.archive_models()` excludes busy keys and persists nothing for them, so the archive takes effect at the next config reload rather than mid-test. | Persistence | Deliberate: archiving mid-test would prune rows before that test's result lands and leave the trailing failure permanently unpruned. The directive stays in the file, so the next reload re-applies it. |
| The deployed Tailwind bundle can be older than the source until an operator rebuilds it. `routes.built_css()` logs one stale-bundle warning per mtime pair, `scripts/util/check_built_css.py` fails on missing classes or a banner/lock mismatch (including `--url` against the served file), and `test_css_release.py` skips when no artifact exists. | Delivery | The artifact is a release input, not source; the gate makes the mismatch visible instead of serving it silently. A rebuild is the documented operator action. |
| `stats.CELL_SNAP` is the one owner of the bucket-grid tolerance, but the grid is implemented twice: `stats._cell_index()` in Python and `db._SQL_CELL` in SQL. | Measurement | One constant and RAM==SQL equality tests pin the behavior; a second owner of the formula is a design cost, not a known mismatch. |
| A process that has not restarted since the round-6 middleware change can still emit the same `Vary: Accept-Encoding` token twice (Starlette's `add_vary_header` appends). | Delivery | Repeated `Vary` field values are valid HTTP; `middleware._merge_vary()` collapses them on every response once the new build is running. |
| A provider/HuggingFace metadata document above `MAX_METADATA_BODY_BYTES` (2 MB) is rejected in parser mode, so that model keeps no provider metadata rather than parsing a silently truncated document. | External bounds | Deliberate fail-closed bound; metadata is optional and the model still tests and charts. |
| `withPreservedFocus()` restores the first node matching the captured `data-focus-key` if a rebuild creates duplicates. | Frontend | Every current key is unique within the dialog; the helper falls back silently rather than throwing when the node is gone. |
| A saved chart **custom** absolute range is revalidated through the named-preset rule at open, so it resolves to the smallest eligible named range and that key is persisted. The history table's custom pair is preserved verbatim. | Frontend | The chart needs a window with plottable resolution; the custom dates were already an absolute pair the user can re-enter, and the resolved key is truthful about what is shown. |
| `_persisted_write_seq` is a startup snapshot consumed once per cache entry. A cache entry recreated mid-process while its durable `model_state` row still exists (a failed `delete_removed_entries` or manual cache surgery) would start below the durable sequence and its writes would be ignored until it caught up. | Persistence | Model removal deletes the row, so production has no such path; a durable read at entry creation would add an event-loop I/O wait. |

Everything else in the ten domains has a landed fix and a gate entry. Any future
finding should be added to the relevant domain's record, fixed at its owner, and
covered by a prevention test before this table is updated.
