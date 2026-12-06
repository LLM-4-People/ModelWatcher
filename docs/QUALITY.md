# Quality and audit record

This document records the round-5 quality audit of ModelWatcher and the round-6
through round-35 follow-up audits: the domains that were audited, the findings each
produced, how the fixes were approached, and the gate that prevents the same
defects from returning. It is a record of evidence, not a claim that the code is
defect-free.

## Table of contents

- [Purpose](#purpose) - What this record covers and what it does not
- [Method](#method) - Read-only audits, proof, severity scale
- [Findings](#findings) - Derived counts per domain
  - [Round 6 follow-up](#round-6-follow-up) - The follow-up audit's count and themes
  - [Round 7 follow-up](#round-7-follow-up) - The second follow-up audit, its counts, and the history/retention work
  - [Round 8 follow-up](#round-8-follow-up) - Eight angles, a production incident, and the transport/durability work
  - [Round 10 follow-up](#round-10-follow-up) - Eight angles, rechecked findings, and the bounds/durability work
  - [Round 11 measurement follow-up](#round-11-measurement-follow-up) - A ninth angle and seven unpinned measurement behaviours
  - [Round 12 follow-up](#round-12-follow-up) - Five angles over cold storage, the untouched backend, tests, release, and design
  - [Round 13 follow-up](#round-13-follow-up) - Eight angles plus an independent verification wave over the round-12 tree
  - [Round 14 follow-up](#round-14-follow-up) - Eight scopes, 56 confirmed findings, and two integration-gate defects
  - [Rounds 15-24 follow-up](#rounds-15-24-follow-up) - Ten confirmation waves, every fix re-proven, and the final clean round
  - [Round 25 follow-up](#round-25-follow-up) - Eight read-only scopes, a disjoint fix wave, and host-truth corrections
  - [Round 26 follow-up](#round-26-follow-up) - Eight scopes on v1.2.2: durability, memory admission, gate bypasses, and design contrast
  - [Round 27 follow-up](#round-27-follow-up) - Cold payload v2 under schema 43, read-shape chart admission, durability, design measurements, and guaranteed CI gates
  - [Round 28 follow-up](#round-28-follow-up) - Cold-decode memory, request framing, boot classification, write generations, frontend recovery, and the release gate
  - [Round 29 follow-up](#round-29-follow-up) - v1.2.6: cold fold/read memory, WebSocket and push bounds, retention, frontend recovery, and the first container bound
  - [Round 30 follow-up](#round-30-follow-up) - v1.2.7: byte-bounded admission, the cgroup bound, durability, deploy rollback, and frontend/design
  - [Round 31 follow-up](#round-31-follow-up) - v1.2.7 candidate: startup memory and mmap, WebSocket drain, push read authority, deploy snapshot identity, and release evidence
  - [Round 32 follow-up](#round-32-follow-up) - v1.2.8: cold-metadata prunes, admitted heavy chunk work, stalled-close admission, and frontend/deploy contracts
  - [Round 33 follow-up](#round-33-follow-up) - v1.2.9: one model-read worker, advisory cold bounds, served CSS identity, frontend row algebra, design measurements, and test/deploy gates
  - [Round 34 follow-up](#round-34-follow-up) - v1.2.10: decoded-extent deletion, single adoption decode, HTTP/WS identity, config generations, pre-paint design, deploy/scale, and release gates
  - [Round 35 follow-up](#round-35-follow-up) - v1.2.11: retry-extent destructive gates, exact adoption repair ownership, re-init adoption, and no-op trim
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
  table, and the cap numbers named in the structure policy match the tree,
  enforced by `scripts/tests/test_docs_contract.py`; the measured ledger itself
  is owned by `scripts/util/pin_structure.py`, never restated here.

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
coverage and banner version instead of trusting them. The Docker image build
runs the same checker against `/opt/frontend/tailwind.min.css` after copying
the builder artifact, so an image cannot be produced from a stale or
wrong-version bundle; the served live bundle stays 4.2.4 until the round-9
image is deployed, and the post-deploy `--url` check is the final proof. The two P1 config defects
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
| Accessibility and design (7) | 10 | Focus survives subtree rebuilds through `data-focus-key`/`withPreservedFocus()`; notification items are real buttons in lists; selection is exposed with `aria-pressed`; selected pairs, chips, and banner text use AA tokens, and the DESIGN prose matches `tokens.css`. Round 10 completed the focus indicator: one shared `:focus-visible` rule covers the card name, accordion, dialog, calendar, help-tab, notification-panel, provider-link, filter, and history sort/day control families (the clipped table headers and inset tier track keep their documented inset variants); the reduced-motion block for the date popover and chart pill is declared after both base animations so it wins the cascade; and the 320 px brand mark keeps its 32 px square box instead of being clamped to 27.125 px wide. |
| Measurement (3) | 6 | `stats.display_value()` is the one printed-number rule and mirrors `format.js::displayValue`, so a printed value reclassifies into its own tier; reliability is one all-check scope from exact counts, including the response-level range score at the fetch cap; the cross-type overlay ends at the newest plotted cell; RAM and SQL share `_cell_index = floor(q + CELL_SNAP)`. |
| Docs, config, delivery (9) | 9 | `audits.yaml` with `enabled: true` and no suites fails startup; a rejected hot reload keeps the last valid config and the watcher keeps watching, while only startup exits; `request_options`/`headers` are validated; `reset_epoch` honours `MW_MODELS_YAML`; docs/examples match required keys; the deployment notes stop claiming round-5 changes are new. Round 10 documented the three new required keys (`testing.max_stream_bytes`, `metrics.recent_history_max_records`, `websocket.send_timeout_seconds`) against the shipped example, the six new suites, and the restore helper, so the config and tooling contracts keep the docs from drifting. |
| Regression diff (1) | 3 | The duplicate audit-carry finding is fixed in one owner, the push endpoint scans length before characters, and the `last_success_*` conflict is resolved to the server's `available && success` contract rather than a second client definition. |
| History and retention follow-up | 6 | Retention exempts archived models (`NOT_ARCHIVED_SQL`) and repairs/clears `first_ts_epoch`; `max` is a terminal range key; `history_ranges` needs only one row; saved named presets revalidate and recompute at open; a bounded empty table shows "Show all time"; archived-only providers label their count. |
| Verification follow-up (M) | 6 | A restart or reload persists the all-check R trend through `stats.entry_trends()` instead of a benchmark-only map; a pre-v36 `write_seq = 0` row is still adopted; `NOT_ARCHIVED_SQL` filters NULL keys so retention cannot be silently disabled; a saturated modal fetch scores R from `db.query_range_reliability()` exact counts; the display spec is enforced by a Node-executed parity test; and the dead `_availability_pct` helper is gone. |

The domain split above counts findings by their audit record; the totals are the
same 76. The config validation extraction is debt paid down rather than a finding:
`backend/config.py` went from 1292 to 639 lines (the 337-line `_validate_config`
function is gone), the pure rules moved to `backend/config_validation.py`, the
validation order and every error string are unchanged (a 190-case matrix), and the
structure allowlist entries for the old shape were deleted rather than re-pinned.

### Round 8 follow-up

Eight independent read-only angles ran over commit `6911292` (plus the `14e57f5`
CI fixes): **A1** security and trust boundaries, **A2** durability and crash
consistency, **A3** performance and resources, **A4** API contract, **A5**
frontend runtime and state, **A6** UX, accessibility, and identity, **A7**
measurement accuracy, and **A8** cross-cutting tooling and CI. A production
incident (**O1**) was investigated live alongside them: two concurrent DB-backed
per-model GETs returned one `200` and one `500`, three returned one `200` and two
`500`s, while collection endpoints were fine. Every finding required an executed
probe (a throwaway SQLite database through the real `db.init()`/scheduler, raw
ASGI scopes or `TestClient`, real frontend modules under Node, or GET/HEAD-only
requests against the deployed site). Across the eight angle reports the audits
produced more than 80 findings, plus the O1 incident as a P1. That total is
deliberately not presented as a deduplicated count: the angle reports overlap (a
finding that was rechecked and expanded stays one owner, not two), and the
rechecks added N-series findings at the same owners (page-size convergence, cache
publication, focus restore, score-cache refresh, and others) which are recorded in
the audit records rather than re-counted here. The per-angle numbers in the table
are each angle report's own count. One sub-claim was refuted: A8-10's "declared
twice" is a light/dark token pair, while the dead-token half was confirmed and
removed.

| Angle (audit) | Angle-report findings | What changed |
|---------------|----------|--------------|
| A1 security and trust | 13 | A canonical result validator at `make_result()` (finite/int64 numeric bounds, `single_line` on provider text; the stored `error_trace` is the one exception, bounded with `bound_diagnostic_text` so its line breaks survive while every control/format character is still dropped) plus `WriteBatcher` and `BroadcastBatcher` per-record isolation stops one provider response from wedging the writer, the broadcast, and `/api/metrics`; `Cs` joins the unsafe-text categories, so a lone surrogate can no longer 500 a push route or re-dispatch a probe forever; malformed provider chunks are recorded as provider failures instead of dropped internal errors; probe/error/webhook bodies are capped and the metadata budget covers the whole request; favicon rasters are bounded by pixel count and SVG by stored bytes; URL sinks strip credentials, query, fragment, and control characters; expected metadata transport failures (including TLS verification) print one origin-only WARNING per request with no traceback, so a flapping host cannot flood the log; push delivery removes a subscription only on an HTTP 410/404/403/401 response, never on a transport error or timeout. |
| A2 durability and crash consistency | 7 | A WAL replacement guard detects `-wal`/`-shm` identity changes, drains readers (bounded), checkpoints the orphaned WAL, and reopens one tagged generation; layout convergence applies page size and `auto_vacuum` with one rollback-journal `VACUUM` and logs the values it actually applied; the archive prune and the archived flag are one transaction with a cancellation drain that publishes the durable result before re-raising; `write_seq` adoption is keyed on the presence marker and a failed adoption read refuses the write. Round 10 made the stale-WAL promise exact: only a page-size mismatch is refused from the two raw headers, while a same-page-size pair is replayed **with one WARNING** naming all three paths and the frame count (`storage.check_wal_pair()`); the reopen after a transient failure retries on the next checkout instead of wedging the pool; a read after `close()` raises `database is closed` instead of recreating the file; a future schema is refused before any DML; boot classifies a locked/busy database separately from an I/O error and a corrupt file (`storage.database_boot_error()`); a deferred manual archive converges through `db.retry_deferred_archives()`; the retention cache sync is a `(first_ts_epoch, _write_seq)` compare-and-set; the WAL settle runs on every maintenance pass; and audit/probe purges clear the cached latest and invalidate both response caches. |
| A3 performance and resources | 7 | Archived history gets its own retention bound (`metrics.archived_retention_days`) instead of scanning forever; the exact R split is a two-step indexed read rather than a window sort; the `/api/metrics` rebuild compresses only the stripped body eagerly and fills the full-body coding lazily (`backend/http_cache.py`); the per-type index carries `id DESC`; `SCHEMA_SQL` owns the v32 end-state indexes; startup reconcile trusts a `last_result_id` watermark instead of replaying every retained row. |
| A4 API contract | 11 | One HEAD shim serves every GET resource with the GET's status and headers and no body (including docs, 500, 304, and static files); a 405 `Allow` is the sorted union of every route on the path; conditional GETs use RFC 9110 weak comparison over every received `If-None-Match` line; collection mode rejects model-only parameters by presence and enforces `card_buckets=1`/`detail_providers` bounds; every handler 400 cause is published in OpenAPI and `docs/API.md` from the validator tables. |
| A5 frontend runtime | 8 | A persisted auto-archive is announced with a WS `archive` event; a history response that beats the deferred slot is replayed; `card_buckets`/modal caches are keyed by generation; `cacheGet()` settles instead of rejecting/hanging; a queued full chart does not build in a closed modal; a missing/undefined saved range no longer overwrites a real one. |
| A6 UX and accessibility | 17 | The notification panel and date-range popover re-lay out when the viewport crosses the 640 px breakpoint; focus returns to a real control after filter tabs, Escape, collapse-all, and the final load-more page; selection is exposed with `aria-pressed`/`aria-selected` on every toggle family; provider/model labels and line-height are named; the date picker is its own module. |
| A7 measurement | 9 | `stats._testing_type()` is the one in-flight owner (benchmark > health > audit > probe) and the provider count reads only visible types; health-only writes recompute and persist R/trends; the trend is gated by all final checks; provider signed-trend direction and published magnitude come from the same rounded value (`_publish_trend_change`), so rounding cannot turn a threshold-sized signed delta into `stable`; buckets publish exact `failure_count`/`degraded_count` and the scores view publishes its all-check `check_*` triple beside the benchmark `count`; health buckets carry degraded markers; display parity holds at the float extremes. |
| A8 cross-cutting tooling | 10 | CI installs the hashed runtime lock and proves runtime parity; every action is pinned to a 40-hex SHA with a version comment and only the release job writes contents; the publish workflow releases only after a successful CI run and the image push, and the release job re-verifies that exact commit's CI at creation time (so a manual `release: true` cannot skip it), with one release owner and a tested version rule; the CSS gate extracts classes by selector shape (including multi-class map values and digit-leading selectors) and `MW_RELEASE=1` fails on a missing bundle; vocabulary contracts pin sort keys, chart views, prefs, and the history schema; the brand gate regenerates pixels; the local gate documents the CSS build/check. |
| O1 production incident | 1 | The concurrent-read 500 was reproduced live (one coherent connection, the rest short-read through a stale WAL index) and fixed by the WAL replacement guard plus a deterministic replacement test, rather than by a retry. |

The fixes are pinned by the suites named in `docs/DEVELOPMENT.md`:
`test_trust_boundaries.py` and `test_resource_boundaries.py` (trust bounds, capped
bodies, log sinks), `test_db_wal_replacement.py` and `test_db_performance.py`
(replacement healing, page-size convergence, reconcile/query shape),
`test_routes_compression.py`, `test_routes_cache_publication.py`,
`test_head_contract.py`, `test_api_docs_contract.py`,
`test_config_archived_retention.py`, `test_trend_contract.py`,
`test_vocabulary_contracts.py`, `test_release_tooling.py`, `test_next_version.py`, `test_deploy_update.py`,
`test_result_validation.py`, `test_config_validation.py`,
`test_score_config_reload.py` (a threshold/weight edit refreshes the memos and
persisted scores through a real `reload_config()`),
`test_measurement_parity.py` (printed value/tier through the Node-executed display
contract, cell grid, overlay, R scope), `test_history_retention.py` (archived
retention, `first_ts_epoch`, terminal `max`), `test_http_contract.py` (405
`Allow`, filter normaliser, gzip/Vary, built CSS), `test_external_bounds.py`
(capped bodies, text bounds, safe URLs, push order),
`test_notification_dispatch.py` (fire-and-forget push, pool rebuild), and
`test_migrations.py` (v36/v37, boot-time index end state); the frontend work is
covered by `test_frontend_runtime.py`, `test_frontend_api_contract.py`,
`test_frontend_ui_contract.py`, and `test_design_tokens.py`. `V5` independently
reproduced audit-6 items 31–36 from a clean archive of the base commit, so those
pre-fix failures are evidence rather than assertion. Round-9's fixes are pinned
by `test_db_durability_round9.py` (partial-WAL-checkpoint refusal, one bounded
recovery attempt, boot column check, retention slots, `until=0`),
`test_api_transport_round9.py` (static conditional GET, published cursor 400s,
empty `type=`, JS 404 shape), `test_round9_measurement.py` (score-move
rounding, 3-dp health rate, saved-range preservation, custom-range semantics),
`test_streaming_bounds.py` (per-event SSE cap and provider JSON nesting),
`test_wire_failure_classification.py` (wire failures are provider failures),
`test_webhook_log_redaction.py` (origin-only webhook logs), `test_model_info.py`
(one origin-only WARNING per failed metadata request, no traceback, original
exception propagated),
`test_tiktoken_cache.py` (image pre-seed, per-user cache, and the cold-cache
chunk-count fallback), and `test_tooling_docs_contract.py` (brand
temp-directory cleanup and `scripts/README.md` index coverage).

### Round 10 follow-up

Eight angles ran over commit `8b582a6` and every finding was independently
rechecked before a fix was accepted: **R1** durability and SQLite layout, **R2**
API and HTTP transport, **R3** measurement, charts, and ranges, **R4** frontend and
accessibility, **R5** security and trust boundaries, **R6** performance and
resources, **R7** tests and docs, and **R8** rules and deployment. The angle
reports produced 38 findings (9, 7, 0, 4, 3, 2, 6, and 7 respectively). Three were
refuted on recheck — R2-2 and R2-4 do not occur on the shipped Starlette floor,
and R5-2's `wait_for` is per 64 KiB transport chunk rather than per event — and two
were accepted with corrected triggers (R4-1's stated archived-WS trigger is not
producible by the current server, though the client projection defect reproduces
through the live-update path; R8-07's status vocabulary ownership was a design
finding with no severity). The per-angle numbers below are each angle
report's own count, before that reconciliation.

| Angle (audit) | Angle-report findings | What changed |
|---------------|----------|--------------|
| R1 durability and SQLite | 9 | The stale-WAL promise is now exact: a page-size mismatch is refused from the two raw headers before SQLite opens the file, while a same-page-size pair (indistinguishable from crash recovery) is replayed with one WARNING naming all three paths and the frame count. `scripts/util/restore_database.py` removes a stale `-wal`/`-shm` pair without opening the main file with SQLite, writing it, or deleting it (one raw read-only header check is its only access). A transient reopen failure retries on the next checkout instead of wedging the pool; a read after `close()` raises instead of recreating the database; a ledger newer than the build is refused before any DML; boot classifies busy/locked, I/O, and corrupt separately; a deferred manual archive converges through `db.retry_deferred_archives()`; the retention cache sync is a `(first_ts_epoch, _write_seq)` compare-and-set; the WAL settle runs on every maintenance pass; and audit/probe purges clear the cached latest and invalidate both response caches. |
| R2 API and HTTP transport | 7 | A 304 carries no `Content-Type`; non-canonical asset paths and the raw template files answer the shared 404 instead of a second URL with an asset cache policy; the dead model-key length branch is gone (the declared bound answers 422, the handler owns only the empty key); one `push_service.client_id_error()` grammar serves notifications and validate; and 422 detail formatting reads `Invalid keys.p256dh`/`Invalid request body` instead of stringifying a byte offset. |
| R3 measurement and ranges | 0 | No finding. Rechecked candidates stayed observations, and the measurement/range contracts from rounds 8–9 remain the owners. |
| R4 frontend and accessibility | 4 | An archived `last_test` drops only the degradation presentation group in both REST and WS, while every numeric measurement survives; one shared `:focus-visible` rule covers the control families that had no indicator; the date-popover and chart-pill reduced-motion block is declared after both base animations; and the 320 px header mark keeps its 32 px box. It also rechecked R8-07, the status-vocabulary split counted under R8. |
| R5 security and trust | 3 | `testing.max_stream_bytes` bounds the decoded transport total and `_StreamState` retains only per-chunk counts and estimates rather than raw delta text; the logging filter splits tracebacks on `"\n"` so Unicode line separators cannot forge a log line. |
| R6 performance and resources | 2 | `websocket.send_timeout_seconds` bounds every send: a peer that stops reading is closed with 1013 while healthy clients still receive the message, and `close_all()` is bounded. `metrics.recent_history_max_records` is a hard ceiling proved against the computed cap at validation time, so the in-memory history cannot grow without bound. |
| R7 tests and docs | 6 | Model-metadata overrides are typed (a quoted `"false"` cannot become `true`) and documented beside the webhook header grammar; the deploy unit uses `User=` only, refuses cron newlines/`%`, and the docs stop claiming a default for a required key. |
| R8 rules and deployment | 7 | The updater logs an origin without credentials, refuses symlinked lock/marker paths, writes the env file `0600`, and backs off a failing image target through a failure record instead of bouncing every tick; HuggingFace URLs have one base owner; and the status vocabulary has one module. |

Round-10 fixes are pinned by `test_round10_durability.py` (stale-WAL replay,
reopen retry, deferred archive convergence, future-schema refusal, boot
classification, read-after-close, retention CAS, unconditional settle, purge
projection), `test_round10_streaming.py` (byte budget, count-only stream state,
golden token arithmetic, mid-stream partial result),
`test_round10_transport.py` (304 shape, canonical 404s, model/client-id grammar,
422 detail text), `test_ws_broadcast_bounds.py` (per-send timeout, 1013 close,
bounded `close_all`, gate release), `test_archived_record_shape.py` (one archived
record shape on REST and WS), and `test_frontend_status.py` (one status
vocabulary). The new required keys are also checked against `config/app.yaml` by
`test_docs_config_contract.py`, and the utility index by
`test_tooling_docs_contract.py`.

### Round 11 measurement follow-up

A ninth angle re-audited measurement semantics on top of round 10 and an
independent recheck corrected several of its proposed fixes before they were
accepted. Seven findings, all unpinned behaviour on a green baseline:

| Finding | Severity | What changed |
|---------|----------|--------------|
| R9-01 published `raw_*` ITL summaries were shrinkage estimates | Medium | `streaming._compute_itl_statistics()` now computes `raw_p99_itl_ms`, `raw_avg_itl_ms` and `raw_max_itl_ms` from the unadjusted gaps, so the reported maximum can never sit below the stall threshold that produced a stall and the P99 tile cannot flip tiers with the network-jitter estimate. The correction ships only in `effective_*`, and the published `shrinkage_factor` is the effective family's (raw fallback only when the effective window is too small). Pinned by a 200-case observed-max sweep and a 200-case P99 tier sweep. |
| R9-02 score components classified the raw value | Low | `tier_continuous_score(..., metric=)` applies `display_value()` exactly like `tier_idx`, and `_weighted_tier_score` names the metric. The 1.96/2.00 tail pair now scores 92.5 both times instead of 100.0 vs 92.5. R's exact-count availability path passes no metric and stays exact. |
| R9-03 provider magnitude trend used movers only | Low | `_median_trend` requires a strict majority over **all valid models** (stable votes included); 2 stable + 1 improving reads stable at the mean distance. |
| R9-04 two critical metrics printed two numbers | Low | `notifications._fmt_metric_value` prints through `stats.display_value()` with the metric's configured unit; `burst_arrival_pct` is 1 dp (its stored precision — 0 dp would print 49.9 as "50" and reclassify it Critical) and `chunk_token_cv` 2 dp in both spec maps. The Node-executed contract compares the notification token with the real `degradedDescHTML` token for all ten `RESULT_KEY_TO_THRESHOLD` metrics. |
| R9-05 a custom range's end stopped one second short | Low | The picker sends next local midnight − 1e-6 (built with `new Date(y, m-1, d+1)`, so DST days still end at their own midnight), and the saved-range tolerance dropped from 1 s to 1 ms so a legacy `23:59:59.000` value re-resolves. Executed under `America/New_York` and `Europe/Berlin`, including a 23 h and a 25 h day, with the real SQLite history query. |
| R9-06 stall positions could never reach 100% | Low | Positions are gap-end positions `(i+1)/n` for `stall_first_pct` and `stall_last_pct`, matching the help text: the final gap reads 100% and a single-gap stream reads 100%. |
| R9-07 "stall ratio" claimed a time share | Low | The help/glossary text now says "share of inter-token gaps that were stalls; not a share of time", tied to the `[10, 10, 10, 700] -> 0.25` formula by a vocabulary test. |

Also removed: the frontend `_tierIdx` `tier_map` branch, which no configured
document could reach (`config_validation` rejects the key and the backend has no
such branch).

### Round 12 follow-up

Five read-only audits covered the cold tier, the backend modules the cold work
did not touch, the deterministic test suite, CI/release/deploy, and the frontend
design, against baselines `89eb817`/`818ce2a` and with independent rechecks as the
fixes landed through `4601c55`. They produced **70 findings: 8 high ·
24 medium · 38 low** (14 cold storage, 14 backend, 16 tests, 15 pipeline, 11
design), each with an executed probe or a concrete failure path. Independent
rechecks corrected several before a fix was accepted: the cold pagination defect
is worse than reported (an ascending walk returned 122 rows before folding and 40
after, and a descending page with `until` plus a deep cursor returned 1 of 10
rows), the backend's
`response_meta` finding has a second entry path through `parse_fingerprint`, the
test-suite leak is understated (11 files leave `model_cache`, not 4), the mirror
retry finding is only partial (a manual `gh run rerun` exists), one pipeline
finding was not reproducible, and the reproducibility claim held for apt inputs
but was refuted for the tiktoken cache.

| Domain (audit) | Findings | What changed |
|----------------|----------|--------------|
| Cold storage | 14 (2 high, 4 medium, 8 low) | History paging bounds the chunk bridge in the direction it reads: an ascending page only decodes periods after the cursor, a descending page takes `min(until, before)`, and the exact page predicate (not `LIMIT`, not `ORDER BY`) builds both the per-chunk count and the page, so `finals_only` no longer counts retry rows against the sample. `_data_start_epoch()` decodes every chunk of the oldest period (at most one per test type, because `min_ts` covers finals only) and `reconcile_model_state()` persists that exact start. Retention repairs only a model whose stored start row the purge could have deleted, and a failed start decode keeps the stored value instead of moving it. `temp_store=FILE` bounds the read bridge's temp table, each period folds on its own SAVEPOINT with in-process exponential backoff, `cold_db.cold_fold_refusals()` is the refusal view (cleared by `init`/`close`), the fetch over-select keeps a poison group from throttling the backlog to `cleanup_interval`, a deleted chunk drops its decoded-cache entries, and the dead `_cold_minmax` helper is gone. |
| Backend (untouched modules) | 14 (2 medium, 12 low) | `probe._extract_response_meta()` sanitises `response_meta` once at extraction and `insert_probe_result()` sanitises it again on write, so the broadcast, the stored row, and the served detail cannot differ. Text **and** binary frames over `_MAX_WS_MESSAGE_SIZE` close 1009, and a small binary frame is skipped. SynBad's child streams are bounded; `parse_fingerprint` accepts `tensor_parallel` only in `1..4096`, and parameter counts only in `1..10**15`. `notify_status_change` no longer reads SQLite on the event loop. The VAPID public key is derived from the private key and the public file rewritten when it disagrees; `_PushPools.shutdown()` is terminal; subscribe ownership is decided inside the upsert transaction (`OK`/`RECLAIMED`/`CONFLICT`, with a private rollback sentinel); `MAX_PUSH_KEY_LEN` says what it bounds; and `get_push_sub_on_write`'s docstring matches the lock it takes. The modal health chart publishes `scores: null` and an empty `trends` object where no benchmark backs the window. `normalize_result` keeps `error_trace` line breaks through `security.bound_diagnostic_text`, and `/api/config` publishes its body and ETag as one tuple. |
| Tests | 16 (3 high, 8 medium, 5 low) | The 600 s timeout is a repository default (`pyproject.toml`) and CI installs the plugin. `--strict-config`/`--strict-markers` were inert through `addopts` on pytest 9.0 (it resolved the ini before applying them); 9.1 fixed that, and the guarantee still lives on the CI command line where `test_pytest_config.py` fails if the invocation drops either flag or if either spelling stops failing. The archive test now asserts the queued record cannot run inside the archive's single write thread instead of depending on a 10 s timeout to unblock it. One autouse fixture restores the shutdown/scheduler handles (`_shutting_down`, `_scheduler_task`, `_config_watcher_task`, `config_changed`, `_wake_event`), the four running sets, the archive state (`_archived_model_keys`, `db._archiving_keys`, `db._deferred_archives`), the scheduler's `_DISPATCH_BACKOFF`, `_healthy_model_count`, `last_run_time`/`next_run_time`, the caches (`model_cache`, `model_info_cache`, `provider_rtt_history`), the model registry, and the filtered-metrics memo, plus the push-pool holder (replaced when a shutdown test left it terminal), so file order cannot leak state. The archive WebSocket contract pins one multi-key message instead of accepting N. Integration cases carry an explicit marker; every Node call goes through the one `_frontend_harness` runner and its single 120 s budget (a gate forbids a private invocation); the docs symbol gate resolves `cold_db`/`coldstore` too; and the cold fold loop, the per-group savepoint (including a refusal after the chunk write), and the refusal lifecycle have their own tests. |
| CI, release, deploy | 15 (6 medium, 9 low) | One release owner. `scripts/util/verify_ci.py` gates both the image build and the release on a green CI run for the **exact** commit, a manual dispatch must name a full 40-hex commit, and `latest` is fail-closed: an unverifiable run, an unknown `main` head, or a `git ls-remote` failure publishes `sha-<commit>` only and says why. `sync_github_tree.sh --retry` re-runs CI on an unchanged tree. Tags are outputs of a conventional commit (`feat` is the only minor bump), a tag that already exists is refused, and a target outside every release lineage is refused, and an older target needs an ancestor `--since` baseline. The installer refuses a group/other-readable `env_file` in **both** modes, and the runbook states the health-URL, concurrency, and reproducibility caveats the recheck asked for. |
| Design | 11 (3 high, 4 medium, 4 low) | The four card tiles never collapse: an archived card and a never-measured live card keep the same cells with an em dash. The model-name button's description is the single fact carrier (the visual tile row is `aria-hidden`), built from the same input and formatter as each tile. The fleet summary and filter empty state distinguish `loading`, a failed load, an empty registry, and zero filter matches through `state.registryLoad`. `utils.popoverPlacement()` is the one viewport clamp for the notification panel and the date picker. `aria-disabled` filter chips are inert on every activation path, reduced motion covers the chevron rotations, `HELP` stops restating the configured stall/hiccup thresholds, `modal.js` uses the shared mobile predicate, and the live region writes through `setHTML`. |

The cold-storage fixes are pinned by `test_coldstore_config.py`, `test_coldstore_exactness.py`,
`test_coldstore_fold.py`, `test_coldstore_identity.py`, `test_coldstore_parity.py`,
`test_coldstore_readers.py` (the both-directions cursor walks), `test_cold_fold_loop.py`,
and `test_history_retention.py` (the `retention_days: null` path, the archived bound,
and the start repair). The backend findings are pinned by `test_probe_metadata.py`,
`test_ws_broadcast_bounds.py`, `test_result_validation.py`, `test_notification_parity.py`,
`test_audit_process.py`, `test_webhook_log_redaction.py`,
`test_security_boundaries.py` (endpoint ownership beside the hijack and mute cases),
`test_favicon_decode.py`, and the API/docs contracts. The suite changes are in
`conftest.py`, `test_db_integrity.py` (the archive race), `test_frontend_runtime.py`
(the one-message archive contract), `test_integration_owner.py` (the explicit marker),
and the shared `_frontend_harness.py`. The pipeline is pinned by `test_release_pipeline.py`
(the commit-scoped gate, fail-closed `latest`, the retry path), `test_next_version.py`
(the version rule and lineage fallback), `test_github_sync.py`, `test_deploy_install.py`,
`test_release_tooling.py`, and `test_workflow_pipelines.py`. The design changes are
pinned by `test_frontend_runtime.py`, `test_frontend_ui_contract.py`, and
`test_design_tokens.py`. `scripts/util/verify_cold_store.py --dry-run` proves the next
due periods encode losslessly; `--audit` verifies every stored chunk and exits 3 on a
database with no cold tier.

**The fix round.** The follow-up batches closed the findings and the defects the rechecks
surfaced behind them. Each item below changed an owner and left a gate:

- **Cold tier.** A chunk whose payload cannot be decoded is quarantined on every
  tolerant path (startup reconciliation, the startup/adoption history loaders, the
  SQL uptime aggregate, the start derivation, the newest-row projection, retention):
  `cold_db._decode_or_quarantine()` records one entry per
  period, logs one ERROR per chunk per database generation, keeps a bounded registry,
  and lets the pass finish. Exactness readers (a history page, a chart range, a window
  edge) still raise, so a damaged tier can never serve partial rows; the accepted
  invariant is that aggregates undercount by that chunk's rows until an operator
  repairs it, and `verify_cold_store.py --audit` names it. Retention completes past a
  corrupt chunk (its rows stay as stored), and the archive prune isolates each model on
  its own SAVEPOINT behind an explicit `BEGIN IMMEDIATE`, returning `PruneOutcome.skipped`
  so `db.archive_models()` re-defers exactly the unprunable candidate. History page
  budgets are direction-aware and count raw and cold rows together on the page's side of
  the next undecoded chunk, with the fold frontier checked only before the descending
  raw-only fast path. `BroadcastBatcher.flush()` is a real barrier for an in-flight
  flush (a revived model's announce cannot overtake an older batch), and a pooled reader
  registers its checkout before the connection leaves the pool lock.
- **Transport and config.** `app.static_url_prefix` is validated as one canonical mount
  path (segments only, no trailing slash/`//`/`.`/`..`/`?`/`#`/`%`/whitespace, no
  reserved root) instead of booting with a mount that 404s every asset; the built
  Tailwind bundle revalidates with an ETag; a filtered `/api/metrics` body is filed only
  at the generation it was built at (`http_cache.read_generation()` /
  `generation_is()`); a body FastAPI's own parser cannot decode is its generic 400 in
  the shared shape; duplicate `time_ranges` keys/labels are rejected; and a webhook
  `url` must be an absolute http(s) URL with a real host (IDNA-encoded DNS labels, a
  dotted IPv4 or a bracketed IPv6 literal), no credentials, and a port in `1-65535`,
  with every message naming only the scheme and host.
- **Measurement and probes.** Probe reasoning/cache detection runs once over every
  parsed response (tools, JSON, vision), so `thinking` and `response_meta.reasoning_field`
  can no longer disagree; only a JSON-mode shape rejection (400/422) is a negative
  structured-output verdict, while 401/403/404/408/429 are inconclusive and write
  nothing; a per-token price field is rescaled exactly once by the rule-derived path
  set while a per-million field name is published verbatim, and a per-million price
  above 10,000 is dropped at ingestion; the audit's reasoning skip delegates to `state.normalize_thinking`, so
  `effort`/`budget:N` run the reasoning evals; and the critical-metric tooltip prints
  TPS through the same `displayValue` rule as the tile and the notification. A
  formatting follow-up closed the remaining second rounders: chart buckets and their
  bands now round through the field→metric display owner (999.96 ms stays `999.9ms`,
  29.95 t/s prints `30.0`), `fmtPrice()` uses significant digits below $1 so a
  nonzero price never prints `$0` and 0.999 never prints `$1.00`, `tierScaleHTML()`
  prints latency thresholds through `fmtLatency()`, and the notification and
  dashboard ms→s formatters are executed on one 20-value parity table.
- **Frontend behaviour.** `setMetrics` deletes the five server-omitted keys an incoming
  snapshot does not carry, preserves the client-owned `_EPHEMERAL` fields, and skips the
  merge for a snapshot older than the displayed entry; a failed registry load is
  recorded as failed and retried on the 15 s tick through `syncRegistry()`; a
  server-sent provider summary is never recomputed from the local registry; a range
  change clears both bucket caches (all four views); and every dedicated fetch helper
  logs one line naming the endpoint and status (silent for 304 and while the backend is
  already marked down). A cached history page is now tagged with the window it was
  fetched under (`modal-ranges.js::histWindowTag()`: resolved range key plus the
  absolute since/until pair), so a range change drops **both** tabs' rows, `has_more`
  and load-more cursor instead of leaving the hidden tab to paint and paginate the
  previous window under the new bounds; the reader re-checks the tag, so a tab switch
  cannot render a payload the reset has not reached yet.
- **Design and accessibility.** The date-range popover is its own named `aria-modal`
  dialog and marks `#modal-panel` `inert`/`aria-hidden` while it is open (restored on
  every close path); a health accordion row with nothing to reveal is no longer a
  button or a focus stop; filter results are announced once from one permanent live
  region; `#ws-status` carries a text node with the state word; modal focus returns to
  the first opener even after a toast switched models; the tooltip wraps unbreakable
  provider text; the modal title truncates with an ellipsis; the shell respects
  safe-area insets; and the `HELP.online` copy names both status owners.
- **Public surface and operations.** The private security channel is documented with a
  reachable fallback and the issue template points at it; the image carries the
  project `LICENSE`, `THIRD_PARTY_NOTICES.md`, and the
  `org.opencontainers.image.licenses=MIT` label beside the font and
  vendored-library notices; the Docker `appuser` uid/gid are pinned at 1000; the CI
  and publish builds use distinct layer-cache scopes; the social-card alt text is gated
  against the tagline; and the deploy installer validates `MW_UNIT`/`MW_UNIT_DIR` once
  before either mode, flips every structural spelling of a true `reset_epoch` to
  `false` without deleting a line, and the
  build-mode compose `exec`s uvicorn. A rejected favicon replacement leaves the working
  cached icon in place, and the registry retry keeps a failed fetch from pinning the
  page to its cached registry.

**Accepted residual by design.** `temp_store=FILE` bounds the read bridge's temp table,
not SQLite's sorter, and a temp directory on `tmpfs` turns that bound into a RAM-backed
file; a writable temp directory is a runtime dependency. `cold_fold_refusals()` and
`cold_corrupt_chunks()` are per-process views: a restart re-derives them from the same
bytes and the backoff starts again, and two processes sharing one database file do not
share the verdict. A quarantined chunk keeps its rows exactly as stored, so aggregates
undercount until an operator repairs or removes it; `verify_cold_store.py --audit` is
the diagnostic, not an automatic heal. Manual backdated inserts or restored rows that
reuse an existing `id` can over-count aggregates until the next fold merges them; no
runtime writer produces that state, because `insert_result()` assigns a new id. The
image's `UVICORN_WS_MAX_SIZE=65536` bounds a frame's allocation before the handler, but
it is a ceiling, not the 10,240-character / 10 KiB receive cap: a bare-metal run that does not export it
inherits uvicorn's 16 MiB default. A JSON body that CPython's int-digit limit rejects is
FastAPI's 400 rather than this app's 422 family; it carries the same `{"error": string}`
shape and echoes nothing.

**Structure debt.** The cold tier's split remains the round's largest movement:
`backend/coldstore.py` owns the lossless chunk format and
`backend/cold_db.py` owns the read bridge, fold mechanics, quarantine, and chunk
rewrites. The frontend chart split is the same move at smaller scale:
`frontend/js/chart-helpers.js` moved axis/scale and bucket mathematics into
`frontend/js/chart-scale.js`, which brought helpers back under the production cap.
The round's later hardening, chart one-pass, and stored-row projection work added
lines back to `backend/db.py` and `backend/stats.py`; the single
`scripts/util/pin_structure.py --write` re-pin is the only owner of the exact
measurements and records every remaining over-cap entry as named debt. The
monoliths are **not** clean and this round did not claim otherwise:
`backend/db.py`, `stats.py`, `streaming.py`, `scheduler.py`, `model_info.py`,
`config.py`, `config_validation.py`, `migrations.py`, `frontend/js/notifications.js`,
`frontend/js/filter.js`, and `frontend/js/dom.js` all remain above the 900-line
production cap and are pinned in the ratchet's allowlist; `test_coldstore_fold.py`
and `test_coldstore_readers.py` are cohesive test modules two to forty lines above
the test cap and are pinned for the same reason. Every entry is named debt, not a
precedent.
The pin runs exactly once on the final tree of a round; `test_structure.py` and
`python3 scripts/util/pin_structure.py --check` are the gate, and a tree that has
changed since the pin fails until the owner re-pins it. This record deliberately
does not restate the counts, because they are the ledger's output, not prose.

**Follow-up.** The remaining work is a deliberate refactor, not a defect list: split the
monoliths above at a real seam (as the cold tier and the chart helpers were), and
re-pin the ledger once after the splits land. No further behaviour change is pending
from this round's audits, and the release itself has not run: the first automatic
release's version is computed from the mirrored commit message by
`scripts/util/next_version.py`, so it is not stated here as a shipped fact.


### Round 13 follow-up

Eight read-only scopes and a second independent verification wave covered
durability, measurement, configuration, the frontend, design and identity, the
test suite and gates, CI/release/deploy, and HTTP/WebSocket transport against
`6a91f91` through `4e864a2`. Every item was reproduced before the fix and
rechecked on the merged tree; the wave produced **54 confirmed findings: 3 high,
13 medium, 37 low, and 1 informational**.

| Domain | Findings | What changed |
|--------|----------|--------------|
| Durability | 1 (1 medium) | Every app connection now installs the replacement-decoding `text_factory` (writer, read pool, WAL probe, recovery reopen), so one invalid UTF-8 byte in a restored or bit-rotted TEXT cell cannot refuse boot, a history page, or a chart. The served-row projection still single-lines and bounds the replaced text, and BLOBs stay bytes. |
| Measurement | 6 (1 medium, 5 low) | `_as_float` and the cache/reasoning count rule reject booleans (a malformed `pricing.input: true` no longer publishes $1 or $0.01), the per-event SSE cap admits the two-byte terminator so 1023 and 1024 are both legal at a 1024 cap, `pricing.unit` and `metadata.pricing.unit` are one provenance-bearing observation resolved by the rule table rather than JSON key order, `redacted_thinking` is reasoning, and a degenerate Anthropic `content` list (`[]`, `[{}]`, non-dict entries) publishes no capability clear. |
| Configuration | 13 (1 high, 4 medium, 8 low) | Candidate URL normalization runs before the first mutation, so a failed hot reload leaves every runtime owner on the previous document; `app.site_url` is origin-shaped and the CSP `base-uri` is built through `url_origin`; optional model URLs and `hf_id` are typed; the preflight and startup share one validator; thresholds are monotonic and the six-colour tier palette is validated; `!!bool` reset-epoch directives are stripped; the validator moved into `config_validation`; the cold row budget rounds up; every document string rejects lone surrogates (`Cs`), app display text is one printable line, audit suite names are JSON-safe keys, and the shipped `models.yaml.example` no longer claims per-model scheme inference. |
| Frontend | 4 (1 medium, 3 low) | A Help scrim press that parks focus on `<body>` restores the opener (a real outside control keeps focus), a 304 `/api/providers` answer still merges changed capabilities exactly once, a 17-character app name fits 320 px, and a cold load without `/api/config` paints `Health: — · Bench: —` instead of an empty schedule line. |
| Design | 8 (2 high, 1 medium, 5 low) | The CSS release gate rejects an incomplete template-literal utility (`content-`), the page field is `--color-page` (no collision with the `text-base` type step), a stale pre-rename bundle is neutralised by a runtime `--color-base` alias outside `@theme` so its `.text-base` colour rule cannot paint page-coloured numbers, and DESIGN/.impeccable state the measured type scale, line heights, dark faint ratio, shadow set, modal headline, and compact header. |
| Tests and gates | 10 (2 medium, 7 low, 1 informational) | The reload-ordering guard changes both `app.yaml` and `models.yaml`, so early publication of either candidate is killed; two `/api/providers` conditional-GET nodes own their database; the shared `_record_fixture.py` replaces three duplicate builders; non-failing assertions are gone; the docs gate rejects any claim that the size ledger is currently passing; the probe-dispatch test loads config itself; the deferred structure pin records the remaining monoliths as named debt. A load-sensitive wall-clock ceiling in `test_db_performance.py` also surfaced in the final full run and was removed: the plans and row counts are that module's authority. |
| CI, release, deploy | 8 (3 medium, 5 low) | Cron mode rounds up through an exact ladder whose minimum gap is never below the request, refuses more than 28 days, and refuses an interval that would overflow shell arithmetic instead of silently emitting `* * * * *`; the systemd `Documentation=` URL encodes space, `#`, and `?`; git's own stderr is URL-scrubbed so a query-string credential never reaches a log; the restore tool's claim and symlink comment match its one raw header read; the image carries `org.opencontainers.image.licenses=MIT`. |
| Transport | 4 (4 low) | A present-but-empty `If-None-Match` suppresses `If-Modified-Since`; the documented nginx edge carries HSTS and a 1 MB body cap; every app-initiated WebSocket close (origin/admission rejection, 1009, 1011, dropped connection) is bounded and a closing socket stays charged to both admission caps through a timer-owned drain that re-arms to a stalled-close deadline while the close is still pending. |

The recheck wave returned **PASS** in every scope after the fixes, including
negative controls for each new guard (the stale bundle returns to 1.05:1 when
the alias is removed, the ordering mutations are killed, the suite-key sweep
accepts 0 of 447 injected keys, and the transport charge is released exactly
once per endpoint). The only red gate during the wave was the structure ratchet,
which the single final `pin_structure.py --write` closes; no finding from the
wave remains open.


### Round 14 follow-up

Eight read-only scopes (configuration, durability/cold storage, measurement,
frontend runtime, design and identity, tests and gates, CI/release/deploy, and
HTTP/WebSocket transport) audited the round-13 close, each finding was
rechecked by a second agent before a writer touched it, and every fix was
rechecked again on the merged tree. The wave produced **56 confirmed findings**
plus two integration-gate defects fixed during the merge (a wall-clock ceiling
a new test had reintroduced, and a suite row missing from the DEVELOPMENT
table). Seven were high-impact: the row-based retention purge racing the
period-based fold, the mutable cold decode ceiling (and its v42 backfill edge),
the cold row-cap rule, the uncounted pre-accept WebSocket refusal population,
the workflow gate that skipped `.yaml`, and the provider endpoint join that
treated a legal query as path text.

| Domain | Findings | What changed |
|--------|----------|--------------|
| Configuration | 13 | Non-mapping document roots (`false`, `0`, `[]`, `""`) are rejected with the file and root; provider URLs get one absolute-URL grammar (query allowed, fragment/credentials refused), the VAPID subject is validated against the consumer, identity text is escaped at every surface, time-range labels are set as text, a non-mapping `audits.yaml` root fails fast, `reset_epoch` block scalars and the sequence-entry spelling are handled, a reloaded batcher interval wakes the running loop, the cold row rule bounds the **larger** per-type chunk and is skipped when folding is disabled, and the decode ceiling and chunk period are guarded. |
| Tests and gates | 10 | Workflow and compose gates scan `.yaml` as well as `.yml`; permission maps fail closed; action pins, local actions, release-commit re-verification, scope allowlists, named wall-clock deadlines, `addopts` ownership, updater PR-run reporting, and dependency-lock reproducibility are pinned. |
| Transport | 4 | Pre-accept WebSocket refusals are counted and capped before the handshake; `/api/config` publishes only against the entry it sampled under `RESPONSE_CACHE_LOCK`; every reachable push status is declared (including the subscribe, unsubscribe, and preferences write-refusal 500s) from one message owner; the body-parse 400 has one named owner linked to FastAPI's actual answer. |
| Durability and cold storage | 7 | Fold-first retention makes the verified fold the only raw-row deleter (the no-fold opt-out keeps the historical raw age delete); each chunk records the decode ceiling it was written under and v42 backfills it; a BLOB in one period is isolated to that group's backoff; a removed/re-added model adopts the startup loader's history and uptime; merges order by `(ts_epoch, id)`; the chunk period is fixed once data exists; v42 refuses a legacy chunk above the absolute ceiling. |
| Frontend runtime | 1 | An unstamped cached first paint is applied for compatibility but cannot overwrite a newer server-stamped body, including the archive fact. |
| Design and identity | 11 | The mobile modal title reserves the close button; the tier meter track reaches 3:1 in both themes; the tier picker shows a thin scrollbar and centers the selected chip; the design-gallery tile uses dark tokens; dark Bad/Critical are ΔE00 4.36 apart; DESIGN.md now records the shipped dense role scale and the real tile gaps; axis seconds print at most two decimals while tiles keep four; `timeAgo`/`fmtSince` are NaN-safe; the persisted read-id list degrades to empty; and a partial recovery paints amber while the chip says "Partially Recovered". |
| Deployment and release | 8 | Every URL form in git stderr is scrubbed (any scheme, quoted paths, scp host/path splits), refusals name the field and never the value, health URLs never reach logs or the failure record, mirror stderr is scrubbed, and slug derivation refuses dot segments and parses scp/IPv6 correctly. |
| Card layout | 1 | One measured rhythm at every width and zoom: the heading reserves 60 px, the score strip 41 px, each value line 33 px, and the four tiles share equal tracks, with a shared 2×2 below 343 px of card content; an oversized value ellipsizes inside its track. |
| Provider endpoints | 1 | `state.join_endpoint()` is the one owner that appends a path before a base query; streaming, every probe kind, and the model-info listing/detailed/detail/alternate/fallback paths preserve `?api-version=...`, while the SynBad audit skips a query-bearing base with one provider-named warning instead of running a malformed request. |

**The card requirement was treated as an acceptance criterion, not a style
preference.** The live registry was measured with all 16 (then 67) real cards
at 320/360/390/640/768/960/1024/1152/1280/1440 px and at DPR 1.25/1.5: every
card shares `head=60`, `scores=41`, `stats-top=121`, a 33 px value slot, and
either a 51 px four-across or one shared 110 px 2×2 block, with no horizontal
overflow from 240 to 3440 px. The zoom equivalence was verified rather than
assumed: a 1440 px window at 125/150% is a 1152/960 CSS viewport, and both lay
out identically.

**Verification.** The durable half was rehearsed on a read-only copy of the
production pre-v42 database: migrations v41/v42 in 38-56 ms, all 619 chunks
intact, `integrity_check` ok, a lowered decode cap still reading every row
exactly, and a real fold pass moving 77 rows into 5 chunks with byte-identical
totals (91,753 before and after) at 165-177 MiB peak RSS. The design and layout
numbers are browser-measured geometry, and each behavioral fix has a test that
fails on its parent (recorded in the round's scratch evidence). The structure
ratchet is owned by its pin, not by this record: the single final
`pin_structure.py --write` records the allowlist, and `--check` is the verdict.

### Rounds 15-24 follow-up

After the round-14 record, ten further confirmation waves ran over the merged
tree (`ec7a735` through the final integration head). The first waves used eight
read-only scopes (configuration/startup, durability and cold storage,
measurement, frontend runtime and card layout, design and identity, tests and
gates, CI/release/deploy, and HTTP/WebSocket transport); rounds 23-24 added a
ninth, performance and resource usage. A second agent
rechecked every reported item before a writer touched it, and a third pass
re-ran the fix's proof and the surrounding gate. The waves produced **72
confirmed findings** across rounds 15-24; round 24, the final wave on the
fixed tree (nine scopes, including performance and resource usage), produced
none. Two were high-impact: the `reset_epoch` alias rewrite
could disable a sibling model's archive directive (round 16), and the release
handoff's timer guidance could let the updater deploy during the
backup/capture window (round 20). The rest were low or medium; every one was
reproduced on the parent commit and now has a test or gate that fails without
the fix.

| Domain | Findings | What changed |
|--------|----------|--------------|
| Configuration and startup | 9 | `reset_epoch` rewriting is node- and token-marked: it flips the value span (same line or next line), strip-chomped `!!bool >-`/`|-` content, and alias tokens without following a directive-owned anchor into a sibling alias or a mapping key, and it leaves block scalars as data. Rejected hot reloads stay inert (one named ERROR, no mutation, no broadcast, watcher alive) and the next valid save applies once. The cold chunk period is startup-only and its boot guard is unconditional and runs before migrations; the cold row floor has one owner. |
| Durability and cold storage | 0 (re-verified) | Fold-first retention, a per-group savepoint, the `(ts_epoch, id)` merge order, and the stored decode ceiling are re-verified on every wave, including the v42 backfill direction, an at-ceiling chunk, a refused above-ceiling chunk, and an idempotent rerun. One read scope per chart/history is preserved and a corrupt chunk raises on exactness paths while the snapshot is released. |
| Measurement | 5 | Every merged cross-type TTFT band edge rounds through `round_bucket_value("ttft_ms")`, so a 0.25 ms health edge and a 5.0 ms benchmark edge publish the same values on cards, modals, RAM, and SQL. Display parity, tier boundaries, notification tokens, trend round-once, the all-check reliability scope, streaming budgets, health stripping, and reasoning-only reachability are re-executed as tables, including both reasoning-only nodes run as standalone processes. `docs/API.md` names `round_bucket_value` and each metric's display spec (integral stalls, two-decimal `chunk_token_cv`, sub-millisecond latency). |
| Frontend runtime | 0 (re-verified) | An unstamped cached first paint cannot overwrite a newer server-stamped body, including the archive fact. Card rhythm is measured at every width and zoom, the 343/344 and 420/480 container transitions are pinned, and the 7-digit value keeps its full accessible description. Modal range changes clear every view's bucket set before fetching, health fetches carry `test_type=health&view=health`, and focus and Escape behave in the layered dialog and date picker. |
| Design and identity | 18 | One Typography section and a role table that matches the CSS owners (filter search 13/1.4 desktop and 14/1.4 compact, Label and day separators 700/0.06em, audit output and chips 11/1.5, Mono only for machine identifiers, `.provider-link` owning the provider utilities). The gallery's typography metadata describes the shipped roles and is gated. `tokens.css` is the sole colour owner; the theme-independent meter and toggle tokens and the three card heights are declared once and pinned. The static `theme-color` and the routes bell FOUC literals are pinned to their tokens, and DESIGN.md names both bootstrap exceptions. Dark Bad/Critical stay at least 4.3 ΔE00 apart and Critical keeps its contrast floor. |
| Tests and gates | 8 | The suite now loads the runtime config once at the first test through an autouse fixture, so a module run alone matches a served process; `test_pytest_config.py` gates the fixture and a loaded namespace. The wall-clock scanner covers `time.time()`, every allowlisted deadline carries a reason, and the parent proofs for the 0.25 ms band, the `input.css` pin, the reset rewrite, the reversed cron block, and the standalone reasoning nodes are recorded and reproduced. |
| CI, release, and deployment | 26 | The public branch is documented as a mirror lineage that shares `main`'s root and early history and grows one mirror commit per sync, not an orphan or a single-commit history. The cron block validator checks the sequence (single begin before single end), so a reversed pair is refused without rewriting instead of deleting unrelated entries. The release handoff keeps the updater timer disabled through the backup/capture/recreate window and installs only after verification, with the full compose-file/image-mode invocation; `--no-first-run` is documented as skipping only the synchronous first update. The timer default is 5 min (300 s), and only the deploy, rollback, equal-digest, and rollback-target log lines carry the revision label. |
| Performance and resources | 2 | The scheduler's archived-recheck path no longer looks a key up with a linear registry scan on every candidate or dispatch, and it tests live membership with one set. At 2,000 models with 1,800 archived, candidate selection fell from 22.9 ms to 0.22 ms, health dispatch checks from 25.2 ms to 0.64 ms, and the full candidate list from 49.1 ms to 0.8 ms; both regressions fail on their parent. |
| Transport and security | 4 | `/api/config` invalidation runs under `RESPONSE_CACHE_LOCK` and publication is a compare-and-set against the sampled entry, so a superseded build cannot replace a newer body. All three push write-refusal 500s are declared from one message owner. Conditional GET, the split pre-accept WebSocket population, the 1009/1013 bounds, and origin-only logging are re-verified on every wave. |

The cold store was rehearsed against the production pre-v42 copy again during
rounds 15-24: migrations v41/v42 complete in tens of milliseconds, all chunks
stay intact, `integrity_check` is `ok`, a lowered live cap still reads every
row through each chunk's stored ceiling, and a fold pass preserves every
measured total. The card and design numbers are browser-measured geometry and
computed styles, not inspection. Round 24 re-ran the full nine-scope wave on
the fixed tree and found no new item, so the record closes there.

### Round 25 follow-up

Eight read-only scopes covered the tree at `ce6c463`: backend core, frontend and
design/identity, measurement and units, cold storage and durability, tests and
gates, HTTP/WebSocket transport, deploy/CI/host truth, and performance and
resources. Every reported item was independently rechecked against the tree
before a writer touched it, writer scopes were kept disjoint (one owner per file
set), and an independent fix-verification wave re-ran each proof after the fixes
landed. The ledger's findings table has **22 rows: 2 high, 8 medium, and 12
low**, and the merge produced **two integration test-gate defects**, so the audit
wave records **24 items**. Of the 22 ledger findings, 19 are confirmed and
fixed, D1 is a documentation correction, T5 is a documented edge limitation (the
app contract is correct), and R2 is an accepted residual. The fix-verification
wave then reproduced **17 further items**, all fixed in the same tree and listed
below, so the round closed at 24 audit items plus 17 verification items. This
records the tree, not the host: the live service still runs v1.2.0, and no
round-25 fix is claimed as deployed.

| Theme | Finding(s) | Severity | Fix owner and change |
|-------|------------|----------|----------------------|
| Readiness and archive | B1 | High | `state.publish_archived_models()` / `unpublish_archived_model()` refresh the healthy-model count from live membership, so an archived model's cached `online` status can no longer keep `/health` green. Every archive-map writer refreshes it; the loop side publishes after `db.set_archived()` commits, because that writer runs on the db thread. |
| Registry membership | B2 | Medium | `stats.build_model_info_summary()` iterates the registry, `build_model_info_detail()` returns `None` for an unregistered key (the route's 404), and `main._publish_model_info()` bounds the startup cache to registered rows. The durable `model_info` row is retained, so membership and storage stay separate facts. |
| Notification history concurrency | T1 | Medium | `notifications.py` appends and cap-pops under one lock and serves `history_snapshot()` for readers; a split recovery's `display_type` is set before the append makes the entry visible. This closes the sync-endpoint worker thread racing the event-loop writer (`deque mutated during iteration`, HTTP 500). |
| Template encoding | T2 | Medium | Each destination encodes once: `_render_html()` (`html.escape`), `_render_manifest()` (parse, substitute, `orjson`), `_render_service_worker()` (JSON string literals), `_script_json()` (`<`, `>`, `&` as `\u003c`/`\u003e`/`\u0026`), plus versioned CSS `url(...)` references. A hostile `app.name`/description round-trips without breaking JSON, JS, or the page. |
| Static asset versioning and MIME | T3 | Low | `_version_css_urls()` hashes every same-prefix CSS `url(...)`, the service worker's icon and badge carry their own `?v=`, and `_STATIC_MEDIA_TYPES` serves `.woff2` as `font/woff2` instead of relying on the host's MIME database (absent in the image). |
| Docs CSP | T4 | Low | `/api/docs`, `/api/redoc`, and `/docs/oauth2-redirect` carry a docs-scoped nonce CSP, pin `swagger-ui-dist` 5.36.0 and `redoc` 2.5.4 exactly (no floating major), self-host the favicon, omit Google Fonts, grant only ReDoc `worker-src 'self' blob:`, and never grant `'unsafe-eval'`. The app-shell and service-worker policies are unchanged. |
| Edge proxy conditional GET | T5 | Low | Documented limitation, not an app defect: the single-ETag/RFC 9110 contract is correct in the app, but the documented nginx edge answers two `If-None-Match` field lines with 400 before proxying and adds a second `Vary` token. Clients send one comma-separated field line; caches read `Vary` as a set. |
| WAL reader generation | C1 | Low | `db._return_read_conn()` compares the pool generation inside the pool lock and closes a late or old-generation connection instead of pooling it, so a recovery that completes between checkout and return cannot leak a stale-generation reader. |
| Brotli test dependency | R1 | Low | The trust-boundary test streams a `br` body through the production decoder (`httpx.ByteStream`), asserts the premise (`"br"` is not in `state._DECODABLE_CODINGS`), and passes with brotli installed or shadowed unimportable; the old eager `httpx.Response(content=...)` constructor tested nothing when brotli was absent. |
| Pin-shape gate | R2 | Low | Accepted residual: the action-pin contract verifies each `uses:` value's 40-hex shape and version comment, including actions referenced from any repository directory, not upstream. A committed manifest would duplicate the `uses:` line and cannot prove the remote, so the only correct upstream audit is a scheduled `git ls-remote` job. |
| Date picker viewport | F1 | Medium | `_datePopoverPlacement()` propagates the shared `popoverPlacement()` `maxHeight` and returns the sheet cap (`viewport.height - 8`); `_applyDatePopoverMode()` is the sole applier, and CSS owns the flex/scroll layout and safe-area padding. Browser-measured at 568×320 and 900×280. |
| Status vocabulary | F2 | Low | The card badges (`dom.js`), the modal's degraded/offline box heading (`modal.js`), and the chart's degraded marker legend (`chart-helpers.js`) resolve `statusLabel()` / `ARCHIVED_LABELS`; the marker is keyed by kind, not by its display word. A sentinel test executes the shipped modules with replacement words. |
| Type scale | F3 | Low | The shipped model-id line is 12/400/16 (`.text-xs .font-mono .font-normal`), DESIGN.md records it and the 10 px request-id sub-line separately, and `test_css_release.py` verifies the table against the built bundle rather than the source template. |
| Chart/history window | P1 | Medium | `state.MAX_WINDOW_ROWS` (250,000; a fixed safety bound, not a config key) bounds the records one chart window may aggregate. The RAM-covered chart path refuses after collecting `recent_history` and before any bucketing; the cold path enforces the same bound in `cold_db._cold_rows()` after the snapshot is pinned and before the first chunk is decoded when no page cursor bounds the read. The builders return the shared `WINDOW_TOO_LARGE_ERROR` 400 (also for a non-timeline history sort), and the frontend paints the refusal. |
| Anthropic vision thinking | M1 | Medium | `probe._vision_response_text()` reads the text of a `thinking` block and never reads `redacted_thinking` (its `data` is opaque, not an answer). A readable answer without the secret writes a real `false`; a response with no readable text at all (redacted-only or empty) writes `None` and claims nothing, while a redacted block still proves thinking, so a gateway that puts the image description in reasoning is no longer recorded as blind. |
| Latency formatters | M2, M3, M4 | Low | The tooltip mean/band, tier chips, and modal raw rows use the one latency owner (`fmtLatency` / `_fmtMs`): 4996 → `4.996s`, 999.96 → `999.9ms`, 1500 → `<1.50s` where the chip needs a boundary. Axis ticks keep the documented two-decimal scale cap (`fmtMsCompactPlain`). |
| Deploy rollback guards | D2, D3, D4 | Medium, Medium, Low | `update.sh` preflights the captured rollback target before any retag or recreate; a refused preflight restores the compose tag when a previous image was captured and the retag succeeds (no captured image says so, and a digest reference logs that there is nothing to restore); the bare-ID marker behaviour is pinned so the first tick cannot mistake it for the deployed digest. |
| Rollback identity record | D1 | High (documentation) | The handoff and host record no longer call `sha256:24a3be73...` v1.1.2: it is the 2026-07-31 local dev build (tag `jadorais-modelwatcher:rollback`, no OCI labels, migration ceiling v30, rejects the current and pre-patch `app.yaml`). The real v1.1.2 is `ghcr.io/llm-4-people/modelwatcher@sha256:1eb43ccd...` (local image `728c4d1b9862`, revision `2cf8fef`), and the three-part rollback unit is attached to it. |

The two integration findings were test-infrastructure defects, not product
behaviour. The `test_frontend_ui_contract` harness's `format.mjs` stub had
drifted from the real exports (`_fmtMs`, `fmtLatency`), so 11 unrelated Node tests
failed with a misleading `SyntaxError`; `_frontend_harness.py` now writes the
production module with only its two leaf imports redirected and asserts the
harness surface against the real export list, so the next legitimate export
cannot break an unrelated suite. The same wave linked the real `status.js` into
the modal, DOM, chart-helper, filter, and help trees, and
`test_every_status_consumer_matches_the_real_module` checks every consumer's
`./status.js` imports against its export list. A new resolution guard in
`test_frontend_runtime.py` builds every generated harness tree through its real
writer and scans each relative specifier, naming the tree, source, and missing
target before Node runs. Separately,
`conftest.restore_shared_state()` restored `state.model_registry` but not the
derived `models._registry_by_id`, so a test's fake key stayed resolvable for
later modules; the index is now snapshotted and restored in place, guarded by
an ordered `test_registry_isolation.py` pair that fails when either restore is
removed.

#### Fix verification (17 items)

The wave was instructed to break each fix rather than re-run its author's tests,
and it did: every item below is a reproduced defect the audit had not reported.

| Item | Owner | Change |
|------|-------|--------|
| Docs `<title>` injection | `main.py` docs routes | FastAPI splices the title raw and the nonce step authorized every inline script, so a config `app.name` of `</title><script>…` executed under the docs CSP. The title is escaped before the builder sees it, and the nonce is granted by reviewed bootstrap content, not tag shape, so a future template change fails closed. |
| Placeholder re-expansion | `routes.py` renderers | Sequential replacement re-expanded a configured value containing a later token. One single-pass alternation per destination (longest token first, replacement text never rescanned); the service-worker cache version resolves in the same pass. |
| Docs favicon stale | `routes.py` / `main.py` | The docs favicon had no `?v=` under a 30-day cache. One `static_asset_url()` owner versions it. |
| nginx caveat link | `DEPLOYMENT.md` | The API.md link pointed at a section that did not state the two-field-line 400 or the duplicate `Vary`; both and the workaround are now there. |
| Latency formatter totality | `format.js` | `NaN`/non-numeric printed `NaNs` in the tile/raw row and negatives `--ms`; both now print the shared `--` with no unit, matching the axis and tooltip. |
| Archived surfaces | `status.js`, `dom.js`, `chart-helpers.js`, `utils.js`, `modal.js` | The filter chip, provider/fleet counts, marker tooltip noun and archived tooltip still named the state outside the vocabulary; all resolve `ARCHIVED_LABELS`/`statusSentence()`. Dead `isE` removed. |
| Detached-anchor listeners | `datepicker.js` | An open with a detached anchor closed the popover internally, then installed the resize/MQL watchers anyway; the open now returns after the apply when no popover exists. |
| Redacted-only vision | `probe.py` | A response with no readable text wrote a durable `supports_vision=false`; it now yields `None` (no claim) while a readable refusal stays `false` and a redacted block still proves thinking. |
| Negative thresholds | `config_validation.py` | A negative color threshold rendered a `<--ms` chip; the validator now rejects it with the field path. |
| RAM chart window | `stats.py` | The RAM-covered path (`raw_read`) bypassed `MAX_WINDOW_ROWS`; it now refuses the same 400 before bucketing, so the documented ceiling holds on both paths. |
| `set_archived` caller hazard | `test_health_readiness.py` | A future caller could archive without publishing the readiness map. An AST contract pins the production callers to the two reviewed loop-side publishers. |
| Notification id race | `notifications.py` | `+= 1` was not atomic; `itertools.count` makes a cross-thread duplicate impossible. |
| Updater SIGTERM residue | `update.sh` | Preflight overrides survived a signal. One temp registry plus EXIT/INT/TERM handlers (130/143); SIGKILL remains untrappable and is a recorded residual. |
| Harness resolution table | `test_frontend_runtime.py` | The scan built 13 of 24 writer trees; all 24 now build and must resolve every relative import. |
| Deploy doc overclaims | `DEPLOYMENT.md`, `ARCHITECTURE.md`, `QUALITY.md` | "Restores the tag" and "names both digests on every failure path" were categorical; both are qualified with the captured-image and retag conditions. |
| First-tick prerequisite | host `AGENTS.md`, handoff | The v1.2.1 recreate only happens when the two v1.2.x keys are already mounted; otherwise the preflight refuses and restores the tag. |
| `archivedTip` signature | `utils.js` | The first fix read `word` from `arguments[2]` to avoid a pinned signature; the parameter is declared properly and the pin updated. |

Every fix carries a pre-fix failure or reproduction and a post-fix passing test.
The new modules are `test_health_readiness.py` (runtime archive, startup replay,
the YAML directive, and the auto-archive revive), `test_model_info_membership.py`
(the startup bound, the orphan 404, and the retained durable row),
`test_notification_history_thread.py` (a deterministic writer/reader
interleaving and `display_type` before publication), `test_template_encoding.py`
(a hostile name in all four syntaxes, CSS/woff2 versioning and MIME, the service
worker), `test_docs_csp.py` (policy, nonce rotation, exact pins, no
`'unsafe-eval'`), `test_chart_row_budget.py` (pre-decode refusal, byte-identical
output under the cap, the non-time sort, the one snapshot, a raw-only window),
and `test_registry_isolation.py`. Existing modules were extended where the
owner already lived: `test_trust_boundaries.py` (R1), `test_deploy_update.py`
(D2-D4), `test_probe_metadata.py` (M1), `test_db_wal_replacement.py` (C1),
`test_frontend_runtime.py`, `test_frontend_ui_contract.py`, and
`test_chart_normalization.mjs` (F1, P1, M2-M4), `test_ssoT_labels.py` (F2), and
`test_design_tokens.py` / `test_css_release.py` (F3).

### Round 26 follow-up

Eight read-only scopes covered the tree at `da8d562` (v1.2.2, mirror `7ed08b8`):
backend core and persistence, API/transport/security, measurement, frontend
runtime, design/identity, tests and gates, deploy/CI/host truth, and performance
and resources. Every reported item was independently rechecked before a writer
touched it; the fix wave kept one writer per file set; and an independent
verification wave tried to break each fix instead of re-running its author's
tests. The ledger records **24 confirmed items: 3 high, 9 medium, and 12
low/info**. Two integration defects in the wave itself were fixed in the same
tree: the chart/history builders became a `builder` variable target, leaving the
two direct-target allowlist entries stale, and a Node capability stub was missing
the new `setBackendUIHook` export. The tests and both owners are corrected, and
the final gate is green on the assembled tree.

| Theme | Finding(s) | Severity | Fix owner and change |
|-------|------------|----------|----------------------|
| Boot refuses a recoverable database | A1-1 | High | `storage.is_readonly_recovery()` is the one SQLITE_READONLY-family predicate; the read-only ledger probe yields to the write-capable open, which recovers a hot rollback journal and asks the ledger rule again before `converge_layout` can rewrite the file. The boot classifier names the mount/permissions instead of advising removal, and real subprocess tests leave a 4,000-row journal and a future-ledger journal. |
| Auto-archive vs a reload | A1-2 | Medium | `scheduler.apply_auto_archive()` holds `db.archive_intent_lock()` from candidate collection through `archive_models()` and the in-memory publish, so an `archived: false` reload cannot interleave between collection and commit. The WebSocket announcement filters restore/archive entries against the live archive map; the remaining one-message window is recorded below. |
| Cold read materialised payloads before its budget | A1-3 | Medium | `coldstore.METADATA_COLUMNS` is every `cold_chunks` column except `payload` (checked against `PRAGMA table_info`), `overlapping_chunks()` selects exactly it, and each decoded chunk hydrates its payload immediately before decode on a cache miss. A refused window now reads zero payloads and a one-row unbounded page reads one; every cold decode site uses the one `_decode_chunk()` path. |
| Cold-cap hot-reload TOCTOU | A1-4 | Low | `db.cold_cap_lock` orders cap before writer everywhere; `config._reload_with_cold_cap_guard()` holds it across `max_cold_chunk_row_count()` **and** `reload_config()`, and the fold takes it before each group's `_write_lock`. The wait runs on a short-lived daemon thread with cancellation-safe release and a 60 s bound (one-warning skip recorded below). |
| Read after close recreated the database | A1-5 | Low | `db._read_conn` re-checks `_closed` under the pool lock and again before every `sqlite3.connect`, so a read that starts after `close()` reports "database is closed" instead of creating an empty file. The external-path-removal corner is recorded below. |
| Non-atomic rate limiter | A2-1 + adjacent | Low/Medium-Low | One `_RATE_LIMIT_LOCK` covers the read/filter/decide/store of both the per-key and bucket-wide branches and the `_make_room` scan/evict. The pop/re-insert stays for LRU order but is unobservable, and the previously reachable `dictionary keys changed during iteration` 500 at the 1,000-key bound is closed. Deterministic parked-gap and 1,000-key scan tests pin it. |
| Reasoning count named the wrong unit | A3-01 | Low | `_reasoning_count_text()` is the one wording owner: a computed token estimate prints "tokens", a delta count prints "chunks", singular included. All three `_check_no_answer` branches use it, and the early failure `make_result()` carries `reasoning_tokens` so the record matches the message. |
| Reasoning zero arbitration | A3-1 (round 27) | Low | `streaming._infer_reasoning_tokens()` reads the two provider spellings in precedence order (`completion_tokens_details.reasoning_tokens`, then top-level `reasoning_tokens`); a provider `0` is treated as absent exactly when reasoning deltas arrived, so a positive sibling wins, while a genuine `0` with no deltas is kept. Invalid spellings warn and are skipped, and a discarded candidate falls back to the next provider spelling first, then the local estimate (a zero estimate publishes no token count and the failure text names chunks), with one INFO line per result when a zero is discarded. The real-SSE proofs live in `test_round10_streaming.py`; the unit matrix is in `test_round26_measurement.py`. |
| ITL reliability certified an unpublished value | A3-02 | Low | `itl_reliable` gates on `_round_itl_ms(raw_median_itl_ms)`, the same rounded number the tile prints, so a published 0.995 is never certified and 0.9995 → 1.0 is. The other reliability conditions (sample count, burst share, shrinkage) are unchanged. |
| Dead Help button and push promise before idle | A4-C1 | Medium | `app.js` wires the Help panel and the close-panel callbacks synchronously; only push starts on `requestIdleCallback` (2 s timeout). `ensurePushInit()` owns the one `window._pushInitPromise`, resolves even after a logged failure, and re-initialises on demand, so the master toggle can turn notifications off before idle. A failed toggle persists its rollback state, and a resolved-but-failed init falls back to `_teardownPushWithoutInit()`: it finds the existing service-worker subscription, unsubscribes it, deletes the server row by endpoint, and records the opt-out. |
| Status surface split between API and socket | A4-C2 | Medium | `api.setBackendUIHook()` lets the socket module register the renderer, so an API-only outage with a live socket restores "Connected" on recovery instead of leaving "Offline" forever; no `api → ws` import is added. |
| Filter options stale under the default filter | A4-C3 | Medium | `frame` calls `filter.refreshFilterOptions()` when no filter is active, so Offline/Archived become enabled after a live result or archive without requiring an `applyFilter` pass. |
| Chip focus dropped on every live result | A4-C4 | Low | The chip signature guard compares the resolved label text, so the literal `&times;` cannot force a rewrite; the glyph is `aria-hidden` and each remove button is named `Remove <label> filter`. Focus survives repeated applies, and the regression harness uses the real `utils.esc` and parses the authored attribute, so dropping the escape fails instead of passing an identity stub. |
| One failed config fetch was permanent | A4-C5 | Medium | The 15 s tick retries `/api/config` while `benchmarkInterval` is still null (and the backend is up), and both config paths call `refreshScoreRanges()` so the status options follow the applied vocabulary; the retry's fleet repaint also refreshes the baked card tile labels through `metricLabel()`. An already-open modal keeps its old named pills until reopened; recorded below. |
| Chip glyph below AA in dark | A5-C1 | Medium | `.filter-chip-x` paints the chip-text token instead of faint, and the token gate maps the chip text/background pair. The glyph is `aria-hidden`, so the button's accessible name is the action, not a multiplication sign. |
| Header served the full dial at DPR2 | A5-C2 | Low | `compose_brand.py` emits `icon-96.png` (`_small_mark(96)`), the header's 2× candidate points at it, the brand gate regenerates/compares it, and `BRAND.md` plus both contract tests describe the 96 px simplified source. |
| Separator was the tallest meta box | A5-C3 | Low | `.header-meta-sep` is 12 px/16 px, matching the text spans it separates, instead of inheriting 16/24 and growing the row. |
| Dead zone token, stale spacing, covered footer | A5-I1/I2/I3 | Low/info | `--color-chart-zone-label` and `cc.zoneLabel` are deleted (the threshold marker reads the chart-threshold token); `DESIGN.md` records the shipped 8 px provider sections and 16–20 px modal blocks; the mobile toast bottom clears the 25 px footer plus the safe-area inset. |
| Workflow gates bypassable | A6-1/A6-2/A6-3/INFO-a/INFO-c | Low/info | `uses_errors()` walks parsed/composed YAML, so a flow-style or composite-action `uses:` cannot skip the pin; `missing_required_ci_steps()` pins the ruff and compileall CI steps; `test_structure` rejects a `backend/` subpackage; the Synbad symbol test asserts instead of returning; and `next_version.read_commits` uses `git log -z` NUL records, so a body containing U+001E cannot fabricate a promoting commit. Round 27 moves the required-invocation contract into `_workflow_invocations.py`: composed target/flags, whole-step lookup, `shell`/`defaults.run` rejection, per-scope env allowlists, `GITHUB_ENV`/`GITHUB_PATH` references, unconditional `needs`, exact `MW_REQUIRE_NODE=1`/`MW_RELEASE=1`, and attached/exit-first narrowing forms. |
| Handoff named the previous release | A7-1/A7-2 | High/Low | The operator handoff's release target and precondition now name v1.2.2 / `da8d562` / digest `2ccee824…` and the `v1.2.2 (or v1.2.1) → v1.2.0` rollback wording. The host record no longer restates a generated mirror-commit count; it names the command that reports it. |
| Whole-window reads were unbounded in memory | A8-P1 | High (latent) | `state.MAX_WINDOW_ROWS` bounds rows, not memory: one 250k-row modal held ~71 MB and ten concurrent reads reached ~505 MB RSS against the 512 MB limit. `routes._run_window_read()` admits page-less modal builds and non-timeline history through `state.WINDOW_READ_CONCURRENCY`, holds the slot across the build and serialization, and answers `503 {"error": state.WINDOW_READ_BUSY_ERROR}` after `WINDOW_READ_WAIT_SECONDS` (10 s). Card charts and timeline history keep their page budget and take no slot. The round-26 width was two slots (~384 MB); round 33 runs every single-model page/chart builder on one shared worker and keeps the same 503 gate. |
| Cold-fold selection held the writer | A8-P2 | Medium | The fold pass is split: `db.select_cold_fold_groups()` runs the due-group scan on a pooled read connection on the **default** executor (outside both `_write_lock` and the single-thread write executor), and `db.fold_cold_groups()` folds each group in its own transaction on the write executor. A 2M-row backlog scan therefore no longer queues result writes behind it. Parked-selection tests prove a direct `_write_lock` acquirer and a real `run_write()` both complete during the scan. |

Every fix carries a pre-fix reproduction and a post-fix test. The new modules are
`test_round26_durability.py` (hot-journal boot, archive intent, post-close read),
`test_round26_cold_io.py` (metadata-only selection, payload counts, fold scan
outside the writer lock, cap barrier), `test_round26_window_admission.py` (two
slots, 503, ungated card/timeline paths, cancellation), and
`test_round26_measurement.py` (reasoning unit, early field, rounded-median
reliability). Existing owners were extended where the defect lived:
`test_rate_limits.py`, `test_frontend_runtime.py`, `test_frontend_liveness.py`,
`test_frontend_ui_contract.py`, `test_frontend_layout_contract.py`,
`test_frontend_card_a11y_contract.py`, `test_contract_gates.py`,
`test_design_tokens.py`, `test_brand_assets.py`, `test_workflow_pipelines.py`,
`test_structure.py`, and `test_next_version.py`.

#### Fix verification (3 items)

The verification wave was told to break each fix rather than trust its tests. It
re-checked all 24 ledger items and the two integration corrections, including the
unlocked-copy rate-limiter interleavings, the cold payload counts, a cancelled
cap wait, a flow-style `uses:` bypass, a U+001E commit subject, and the DPR2/SRCSET
computed geometry. Three items are worth recording here because they strengthen
the gate rather than the product:

| Item | Owner | Change |
|------|-------|--------|
| Default-executor allowlist went stale | `test_durable_write_executor.py` | The chart/history builders are now passed as one `builder` variable, so the two direct-target reasons named calls that no longer existed and two independent `to_thread(builder, …)` sites were unclassified. The allowlist now classifies the variable once, with the wide/narrow distinction stated in its reason. |
| Capability Node stub drifted | `test_frontend_model_caps.py` | The stub `api.mjs` lacked the new `setBackendUIHook` export that the real `ws.js` imports, so one unrelated capability test failed at module instantiation. The stub now exports it, and the harness's real-export rule remains the general guard. |
| Boot log over-narrowed the cause | `backend/db.py` | The probe's INFO line said "hot journal" for the whole SQLITE_READONLY family, including a read-only file or mount. It now names both causes, and the boot classifier still owns the actionable message. |

### Round 27 follow-up

Round 27 settles the cold payload format, chart admission, durability and cold readers, design measurements, and gate closure on the round-26 tree; each statement below was read back from the code that owns it. The current schema is v44 (round 35 added the cold retry extents; the round-27 table below was written under v43) and the current cold payload is encoding version 2. Rows above that name v42 or the v1 delta describe the state at the time they were written.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Cold payload format | R27-C1 | High | `coldstore.ENCODING_VERSION` is 2 with `SUPPORTED_ENCODING_VERSIONS = (1, 2)`: a v2 payload stores `timestamp` and `provider` literally (a NULL provider round-trips), while a v1 payload keeps its `_t` microsecond delta and derived provider and stays read-only-compatible. A v2 payload must carry `provider` whenever the table snapshot owns the column - a conforming encoder always does, even for all-NULL values - while a legacy table without the column still round-trips without it; an omission is `ColdChunkCorrupt("payload columns are missing the stored provider")`. `decode_chunk()` accepts both and requires the document's `v` to equal the chunk row's `encoding_version`; the column rules are per version. A merge or retention trim decodes by the stored version and rewrites the chunk as v2, and the fold still decodes and compares every row before deleting raw rows. Migration v43 (`cold_encoding_v2`) is marker-only, so a pre-v2 image refuses the v43 ledger at boot instead of failing each v2 read; `verify_cold_store.py --dry-run` reports a refused group instead of raising and accepts the non-canonical timestamp spellings v2 stores literally. |
| Fold-scan starvation | R27-C2 | Medium | `cold_db.next_fold_groups()` resumes after the last group of the previous window over `(period_start, model_key, test_type)` and wraps when a window is short; `db.select_cold_fold_groups()` sizes the window as `cold_fold_batch_chunks + cold_db.refusal_count()` (the registry is capped at 256), so a poisoned prefix longer than that cap cannot hide later groups. With `batch=8` the old window was at most 16 groups, so 20 backed-off groups starved a foldable period; with the 256-entry cap, 300 refused groups left 264 in front of the foldable one. The cursor reaches every due group within `ceil(N / limit) + 1` windows, `cold_db.reset_generation()` clears it on `db.init`/`db.close`, and `cold_fold_loop` uses `_COLD_FOLD_ROTATE_DELAY` (60 s) instead of `cleanup_interval` when a full window folded fewer than a batch. The test evidence is `test_cold_fold_loop.py`: `test_a_poisoned_prefix_longer_than_the_refusal_cap_still_rotates` (300 refused groups), `test_a_short_selection_wraps_to_the_oldest_group`, `test_refused_groups_older_than_a_foldable_one_cannot_starve_the_fold` (no early backoff retry), and `test_a_full_selection_with_no_folded_chunks_uses_the_rotation_delay`. |
| Generation admission | R27-A1-1 | High | `db._generation` names the lifetime of one writer connection, and `run_write()` records the admitted generation on the worker thread (`_write_admission`, a `threading.local`). `_execute_write()`, `_write_transaction()`, `commit()`, and `maintain_storage()` check that admission before a transaction can reach the writer (the first three under `_write_lock`; `maintain_storage()` captures the connection first and still refuses either swap order), so a worker that dequeued or finished a long read before a second `init()` cannot commit into the new database. The refusal is reported as a failed write, and the existing compensation (result-cache rollback, batcher requeue, scheduler retry) runs. Direct synchronous callers (migrations, tests, `db.commit`) carry no admission and are not checked. The file's four families and 11 tests cover this and the cold-reader rows below: generation admission parks a worker before its lock, an audit insert before sanitisation, and a reconcile read, and proves the new file stays empty while the live generation still writes. |
| Cold-aware window readers | R27-N1 | Medium | `load_recent_history_for_model`/`load_all_recent_history`, `calc_uptime_pct`'s SQL fallback, and `_recompute_model_state`'s uptime read the cold bridge, so raising `recent_history`/`uptime_window` above a period folded under a smaller historical raw window still sees chunk-only rows. The uptime aggregate passes `_cold_uptime_row_budget()` (the window's nominal count plus two boundary periods, with retry headroom); a refused budget logs one ERROR and answers from raw rows, so a startup/reconcile projection neither aborts the boot nor invents rows. The raw window is a fold frontier, not a reader guarantee. The hot-reload refill below closes the live-list half of the same guarantee. |
| Boot-tolerant cold readers | R27-I2/I3 | High | The cold-aware startup loaders and the uptime SQL fallback exact-decoded chunks, so one corrupt payload aborted `main._startup` (and `_read_adoption_snapshot` refused a re-created entry's writes) and `reconcile_model_state` reached the boot FATAL. `load_recent_history_for_model` and `calc_uptime_pct` now pass `tolerant=True`: the cache projection and the uptime aggregate quarantine the chunk (visible in `cold_db.cold_corrupt_chunks()`) and answer the readable rows, while `get_model_history` keeps the exactness raise. Regressions: `test_coldstore_hardening.py::test_a_corrupt_chunk_does_not_refuse_the_startup_history_loaders` and `::test_a_corrupt_chunk_does_not_refuse_startup_reconciliation` fold a chunk, create the durable `model_state` row, empty the cache, corrupt the payload, and assert both loaders complete, reconcile completes and answers 0.0 from the readable raw row, and the chunk is recorded. |
| Hot-window refill | R27-I4 | Medium | `_refresh_cached_analysis` only trimmed a raised `recent_history`/cap, so the fast path and the chart card default kept the old short window until restart (probe: cached 100.0 vs cold union 66.7). The reload now returns `history_refill`, and `_persist_reload_analysis` re-reads `db.load_all_recent_history` after the batcher flush, merges each model through `db.merge_recent_history()` (dedupe by the projected record, sort by `_history_ts`, cap, trim, bump versions), recomputes `uptime_pct` and `stats.refresh_entry_analysis`, rebuilds both maps, and persists only the final maps. A failed refill read logs one ERROR and persists the synchronous maps; a flush failure skips both. After the refill the card default is the refilled window's oldest record, so it stays a RAM read. Tests: `test_config_reload_safety.py::test_a_raised_history_window_refills_the_cached_window` and `::test_a_first_result_inside_the_window_keeps_the_fast_path`. |
| Archive-prune payload materialisation | R27-A1-3 | Medium | `cold_db._cold_prune_after()` selects identity and accounting metadata only and hydrates just the straddling chunk (at most one per test type); whole chunks are deleted by identity, so a long trailing-failure tail no longer materialises every payload under the writer lock. The retention purge already used the same rule. |
| Tolerant-reader snapshot | R27-A1-4 | Low | `cold_db._pinned_read()` opens one `BEGIN DEFERRED` before the metadata lookup and holds it through hydration for the tolerant scans (`_load_all_last`, `_last_successful_check`, `_reconcile_read`, `_data_start_epoch_state`), so a retention delete, fold merge, or archive prune committed between the two statements cannot quarantine a chunk that is merely gone or pair a merged payload with pre-merge metadata. Exactness paths keep their own snapshot, and a caller-owned transaction passes `owns_transaction=False`. |
| Chart admission | R27-P1 | High (latent) | `stats.ChartReadPlan` is a frozen dataclass carrying the resolved `since`/`until`, `detail`, `test_type`, `history_covers`, `is_health_view`, and the immutable `records` tuple; `wide` is a derived property, and `require_request()` refuses a plan reused for a different model/detail/test-type/until. `plan_chart_read()` snapshots `recent_history` once on the loop, and `build_chart_response(plan=...)` derives `range_records`/`all_records` from `plan.records` on its worker thread and never re-reads the live list, so a trim between admission and build cannot flip the read. `routes.get_metrics` admits on `plan.wide`: a `type=card` chart with an old `since` opens the same page-less cold read as a modal and takes a slot; a modal whose range `recent_history` covers is a RAM read and takes none; the health view is always wide because its bucketing is SQL-only; a timeline history page keeps its page budget. This corrects the A8-P1 entry above: its "card charts ... take no slot" sentence described the old label-based model, not the read-shape rule, and the historical row is left as written. |
| Frontend state/transport closure | R27-A4 | Low (P3/P4) | `api.js::_acceptJson(res, etagKey)` is the one "a validator describes an applied body" owner: it parses the body first and only then files the ETag, and all six helpers (`api`, `fetchProviderMetrics`, `fetchModelInfoCapabilities`, `fetchModelInfoDetail`, `fetchChartData`, `fetchHistory`) call it on their `res.ok` path and only then `_onApiResult(true)`, so a truncated or lost 200 no longer resets the failure streak or pins the route to 304 (the registry path uses the same owner without the backend-wide streak). A filtered `/api/providers` request sends no `If-None-Match` and files no validator; a 304 on it logs one `REGISTRY_FAILED` line (the unfiltered 304 stays `REGISTRY_UNCHANGED`). `state.configConfirmed` is monotonic and set only by a network body (`applyConfig(cfg, { confirmed: true })`); `_applyCfg` defaults `confirmed: false`, the cached first paint never confirms, and the 15 s config retry gate reads `!state.configConfirmed`. `utils.withPreservedFocus(root, render, fallback)` gained the optional fallback; the status-chip and filter-chip rebuilds carry stable `data-focus-key`s, and the score-range rebuild falls back to the first range control or `#filter-search` when a tier-schema change prunes the focused band. A retry `result` schedules `scheduleUI({models, summary, providers, modal})`, so the card, fleet/provider counts, and an open modal repaint with the retry's status while `last_test` stays the last real benchmark. Tests: `test_frontend_api_contract.py` (body-first accounting for all six helpers, filtered-304 failure), `test_frontend_ui_contract.py::test_config_rebuilds_keep_focus_on_the_same_status_and_chip_key` and `::test_score_schema_prune_moves_focus_to_a_stable_control`, and the `test_frontend_runtime.py` retry-repaint and cached-config-gate cases. Pre-fix evidence: a lost 200 drove the failure streak 2→1 while nothing was rendered; a filtered 304 answered as a current full registry; a config repaint dropped focus to `<body>`; a retry moved status and counts without repainting the card. |
| Design/accessibility residuals | R27-A5 | Low (P3) | The four P3s the independent verifier found after the A5 fixes. Help accordion ring: `#help-panel .acc-btn:focus-visible { outline-offset: -2px; }` is declared after the shared ring rule, so equal specificity resolves to the inset ring; the measured ring box against the panel content box was 0..390 at 390×844, 47..521 at 568×320, 445..797 at 844×390, and 625..1024 at 1024×768 with 0 clipped edges (the base painted -4..394 at 390×844 and right 1028 at 1024×768). The close button stays on the shared outside ring because it sits in the padded header. Focus trap: the one collector in `utils.trapTabIn()` now keeps only `el.tabIndex >= 0` elements, so a roving `tabindex="-1"` control (the inactive Help tab, the datepicker's inactive day cells) is never a wrap target; Shift+Tab from the active Help tab stayed inside the panel at all four viewports, where the base landed on the footer link `A#`. Toast tray: `#toast-container` is a bounded, scrollable stack, inset-aware on all four edges (`top: calc(70px + env(safe-area-inset-top, 0px))` and `max-height: calc(100dvh - 70px - env(safe-area-inset-top, 0px) - max(16px, env(safe-area-inset-bottom, 0px)))` desktop, `max-height: 50dvh` compact, `overflow-y: auto`, `overscroll-behavior: contain`, container `pointer-events: none`, toasts `auto`); the two vertical gaps were real, since a 24 px top inset put the Help button at y=88 against a 70 px tray top (18 px overlap) and a 21 px bottom inset ended the newest toast at 374.13 against a 369 safe bottom, while zero insets reduce the expressions to the measured 70 px anchor and `calc(100dvh - 70px - 16px)`. Four long toasts put the top at 356 at 390×844 and 107 at 568×320, both below the Help button bottom (40) and scrollable to the oldest, where the base reached -106.8/-234.1 and put the header's Help button under the tray. At 844×390/1024×768 with zero insets the anchor reduces to 70 px and still overlaps 15 px of the non-interactive meta row while clearing the Help cluster (bottom 64); that is an accepted observation, not a claim that the whole header box is clear. Tests: `test_frontend_ui_contract.py::test_trap_tab_uses_the_real_tab_order`, `::test_help_accordion_ring_is_inset_and_follows_the_shared_rule`, and `test_frontend_layout_contract.py::test_toast_tray_is_viewport_bounded_and_scrollable`; all three fail on the pre-fix tree. Round 33 replaced the fixed desktop toast anchor/cap with the measured header/footer contract (`top: calc(max(70px, var(--header-h, 70px)) + 8px)`, with 70 px only as the no-observer fallback), so this row records the round-27 behaviour. |
| Live-cap documentation | R27-D1 | Low (documentation) | The load-time rejection of a live fold cap above `state.MAX_DECODE_ROWS` applies when folding is enabled; with `raw_detail_window_seconds: null` it is skipped because no chunk is produced. Round 28 corrects the old ceiling: readers clamp a stored `decode_row_cap` to 64,000 (a greater stored value is not corruption), the byte ceiling is `min(effective_rows x 8 KiB, 40,960,000)`, and a legacy chunk whose actual `row_count` is above 64,000 - or whose stored string count is above 1,500,000 - is undecodable and needs an export/rebuild; migration v42 still refuses an over-ceiling backfill. |
| Card tile and safe-area layout | R27-D2 | Low (measured) | `DESIGN.md` records the shipped card tile steps as root-relative container queries (`21.5rem` two-up, `9rem` one-up; the `420px` capability-badge query is unchanged), the `420/480px` component widths, and the Help side sheet's own top/right/bottom insets (compact sheet: side and bottom insets, `padding-top: 0`). The toast tray's edges are inset-aware: its side edges are `max(16px, inset)`, and its desktop top anchor and height account for the top and bottom insets, so no cutout can cover a toast in either axis. Measured with CDP insets: Help 0 overlaps at 390/320/844/1024/568; 0 of 40 clipped values across 7 viewports x root 16/20/24/32 with equal tile heights; light WS ratios 4.79/6.18/4.80 and a 10x10 dot at 320; every toast inside the landscape side inset. |
| Required CI gates | R27-T1 | Medium | `_workflow_invocations.py` owns the required-invocation contract: the approved pytest target, flags, and option pairs are composed from independent owners, the required command must be the whole normalized `run` of one step in the `python` job, and `required_ci_step()` is the one locator. `REQUIRED_CI_PYTEST_OPTION_PAIRS` carries the only two accepted pairs (`-c pyproject.toml`, `--confcutdir scripts/tests`); `narrowing_options()` exempts exactly those, and `pytest_invocation_errors()` rejects a duplicate, missing, or different config/confcutdir value. The `python` job's gate commands are `python -m ruff check --config pyproject.toml backend scripts` and `python -m pytest scripts/tests/ -c pyproject.toml --confcutdir scripts/tests -v --timeout=60 --strict-config --strict-markers -ra`, and `test_pytest_config.py` proves a shadow `ruff.toml`/`pytest.ini`/`.pytest.ini`/`pytest.toml`/root `conftest.py` cannot change or deselect the documented gate. A job `if`/`continue-on-error`/`strategy`/`container` or a step `if`, `continue-on-error`, `strategy`, `uses`, `working-directory`, `shell`, or a non-empty `defaults.run` is rejected; so is a quoted `echo`, a `\|\| true`/`set +e`/earlier-`exit 0` wrapper, a `-k`/`-m`/`-p`/`--deselect`/`--ignore`/`--ignore-glob`/`--pyargs` selection, an exit-first (`-x`/`--maxfail`/`--lf`/`--ff`/`--sw`) or collection-only/setup/help/version option, an `-o addopts=...`/`-c other.ini`/`--confcutdir other` rewrite or a duplicate/missing approved option pair, and an attached spelling (`--deselect=x`, `-kexpr`, `-pno:cacheprovider`, `-oaddopts=...`, `-cother.ini`). Per-scope env allowlists admit workflow `MW_DISABLE_TESTS`, step `MW_REQUIRE_NODE`/`MW_RELEASE`/`TIKTOKEN_CACHE_DIR`, and nothing at job scope; `PATH`/`PYTHONPATH`/`BASH_ENV`/`PYTEST_*` are refused even if an allowlist later names them. A prior step referencing `GITHUB_ENV`/`GITHUB_PATH` and a skippable `needs` job are rejected, and the suite step must set exactly `MW_REQUIRE_NODE=1` and `MW_RELEASE=1`. `test_workflow_contracts_round27.py` carries 80 tests, and the release/lock jobs now pin their whole ordered step list (seven lock steps and eight release steps: allowed `uses`/`with`/`env`/`run`/`if`, the exact resolve/fetch/compute/determine/create runs, and both gate commands); an inserted, rewritten, reordered, or missing step, a SHA substitution, a comment-line-backslash payload, and a folded one-line guard are rejected, while quoted/ordinary-comment inert spellings and legitimate backslash continuations remain accepted. Each added channel was proven to bypass the old contract and to be rejected by the current one. `require_node()` fails under `MW_REQUIRE_NODE=1` instead of skipping every executable frontend contract green. The action-pin walk resolves local `uses` from any repository directory, recurses through nested actions with a cycle guard, and reports a dead reference, a symlinked action file outside the repository, or a repository escape. |
| RAM overlay after a window raise | R27-P3 | Low (documented) | A RAM-served chart's cross-type overlay stays raw-only (`db.raw_read`) by the one-pass/memory contract. After `recent_history` is raised above a fold frontier, the overlay can miss chunk-only points while the primary series, markers, scores, and counts come from the RAM snapshot. The alternative - decoding chunks for a RAM-covered range - would violate the round-26 memory bound, so the limit is recorded, not worked around. |
| Adversarial workflow edit | R27-R1 | Low (accepted residual) | A prior workflow step that rewrites `scripts/tests/` or checks out another commit is outside the reviewed-command contract, and the action-pin walk cannot prove an upstream reference. `scripts/util/verify_ci.py` still refuses a release run with any non-successful job, so the honest boundary is stated rather than implied. |

### Round 28 follow-up

Round 28 hardens cold-decode memory, request framing, boot classification, write generations, frontend recovery, and the release gate. Each statement below was read back from the code that owns it; the schema remains v43 and the cold payload remains encoding version 2.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Cold decode memory | S2-1 | P1 | The structural pre-scan is now memory-bounded: `coldstore._prescan_document()` skips JSON string spans with a streaming linear `_iter_json_string_spans()` scanner (no regex backtracking state or per-match join list), counts structural bytes with ranged `bytes.count` calls, accumulates the gaps in a separator-budgeted `stripped` bytearray (a separator-dense document stops at the budget, while a single gap or the tail can approach the 40,960,000-byte document cap; the copy is freed before `orjson.loads`), enforces the row/width separator budget, and refuses at most `state.MAX_DECODE_STRINGS` (1,500,000) stored strings before `orjson.loads`. The absolute ceilings are `state.MAX_DECODE_ROWS` (64,000) and `state.MAX_DECODE_BYTES` (40,960,000), read caps are `min(max(live, stored decode_row_cap), 64,000)` rows and `min(effective_rows x 8 KiB, 40,960,000)` bytes, and `encode_rows()` applies the same row/byte/string predicates so the fold cannot store a chunk its reader refuses. Pre-fix probes: a legal 40 MB trace peaked at 4,897,548 KiB and a 39 KB empty-string bomb at 2,549,712 KiB under the 512 MB container. Tests: `test_coldstore_prescan_memory.py` (nine memory/geometry cases), the rewritten `test_coldstore_hardening.py` (63 tests), and the fold boundary cases in `test_coldstore_dry_run.py`. |
| Cold geometry and tooling | S2-2/S2-4/S2-5 | P2/P3 | `coldstore.validate_chunk_geometry()` is the data-boundary validator for every stored geometry field, `cold_db.validate_stored_cold_geometry()` selects the full tuple (including `decode_row_cap`, `min_ts`, `max_ts`, `min_id`, `max_id`, `max_success_ts`) and raises the documented boot `RuntimeError` naming the chunk and repair, and `db._stored_cold_periods()` calls it before any arithmetic. `cold_db.assert_group_fits()` is the one fold-admission rule shared with `--dry-run`, so an over-cap period is a recorded FAIL, never `verified=ok`; `--audit` iterates its cursor instead of materialising the store (60 chunks / 35 MB audited at ~17 MB over control). Tests: `test_coldstore_hardening.py`, `test_coldstore_dry_run.py`, `scripts/util/verify_cold_store.py` coverage. |
| Write generations and purge epochs | S1-1/S1-3/S1-4 | High | The database generation is captured at the top of a result/retry sequence, carried into both sinks, tagged on each batcher row, partitioned under `_write_lock` by `_flush_batch()` (only the live generation writes; stale rows drop with one ERROR and a counter), and recorded by `run_write(..., _expected_generation=...)` so every transaction helper refuses a retired generation. The reload refill captures `db.history_purge_generation()` before its read and checks it under `db.cache_history_lock()`: one retry on change, then a one-WARNING skip (never a resurrected purged row). Retention splits the old pair: the history filter/last-run repair runs on the purge's own evidence even when a newer write staged (`keep_newer=True`), while `first_ts_epoch` is a timestamp-only compare-and-set. A failed write restores the pre-adoption entry (including a `recent_history` list copy) after a generation change, or removes the appended record by identity otherwise. Tests: `test_round28_durability.py` (ten cases), `test_write_batcher.py` (20), `test_config_reload_safety.py` (55), `test_retention_boundaries.py`. |
| Request framing | S3-1 | P1 | `middleware.RequestSizeLimitMiddleware` owns the framing decision at the ASGI boundary and rejects before the body is parsed or forwarded, with a shared `400` and `Connection: close`: (a) a request carrying both `Content-Length` and `Transfer-Encoding` (`AMBIGUOUS_FRAMING_400_MESSAGE`), (b) duplicate/comma-listed `Content-Length` values that disagree, and (c) any transfer coding other than a single `chunked` (`UNSUPPORTED_TRANSFER_ENCODING_400_MESSAGE`). The shipped httptools parser answers most of those itself, one tier lower: conflicting/duplicate CL, the CL+TE pair, and every transfer-coding header except one whose final token is `chunked` get uvicorn's plain-text `400 Invalid HTTP request received.` before the app, so the JSON `400` is the direct-ASGI/h11 contract for those causes; `gzip, chunked` is the measured extra-coding list httptools forwards to the app, and identical duplicate/comma-listed CL reaches the app only on h11 (httptools rejects the duplicate field). A truthful over-cap CL and a streamed over-cap chunked body still `413` with the same close; an under-cap framed/chunked request keeps keep-alive and forwarded responses never carry close. Tests: `test_http_contract.py` (106 tests, direct-ASGI + h11 wire + pipelined-close cases) and `test_rejected_body_drain.py` (both parsers). |
| Boot classifier | S1-5 | P2 | `storage.database_boot_error()` maps `SQLITE_FULL`/`SQLITE_NOMEM` to the resource-exhaustion message ("the disk or process memory is exhausted, so this is not a damaged database ... The file was not changed"), with no restore/remove advice; only malformed/not-a-database (or unknown) images keep the destructive text. Real FULL through `db.init()` and real write exhaustion via `RLIMIT_FSIZE` are covered; real NOMEM is `MemoryError` in CPython, so the code-7 arm is table-tested. Tests: `test_db_integrity.py` (88 tests). |
| Frontend recovery | S4-1..S4-5, ND-1/ND-2 | Medium | `api.js::classifyHttpStatus()` is the one status classifier: `5xx`/transport feed the reachability breaker and render Retry; `408`/`425`/`429` are transient and retryable without feeding the breaker; every other `4xx` resets the streak, prints its reason, and offers no Retry. `state.carryFullAuditResult()` treats an explicit `null` as an authoritative clear and an omitted field as "preserve"; a full audit re-request restores both `last_audit_result` and `last_audit_epoch`. A quiet healthy socket probes `/livez` instead of force-closing, and code `4000` is not a transport failure. A failed Load-more page keeps its rows and cursor and never re-arms automatic pagination (`_loadMoreFailed` gates `_bindLoadMore`; Retry is the only path, success re-arms). A same-model reopen during chart loading is generation-guarded, so one range-pill listener binds. Tests: `test_frontend_api_contract.py` (21), `test_frontend_runtime.py` (82), `test_frontend_liveness.py`, `test_frontend_ui_contract.py` (113). |
| Design and accessibility | S5-1..S5-8 | Medium | Safe-area tokens `--safe-*` are declared once on `:root` and `main.content-shell` owns the horizontal gutter; the compact notification/date sheets pad their content boxes; the modal metrics grid uses `#modal-body` 14/27/52 rem steps and the header owns `--modal-close-reserve` plus a 10 rem title floor; reduced motion covers the card selector; archived cards render em dashes instead of a score badge; `.app-logo` is 32 px with the 96 px 2x asset. W6 owns `DESIGN.md`/`BRAND.md`; the measured base/fix geometry and computed-style probes are in its report. Tests: `test_design_tokens.py`, `test_frontend_layout_contract.py`, `test_frontend_ui_contract.py`, `test_frontend_round4_modal_contract.py`. |
| Release and lock gates | S6-1..S6-4 | High | The release job's CI check is a whole-command invocation contract (`release_gate_errors()`/`release_gate_step_errors()`), not a substring; `needs` dispositions are rejected transitively (direct, diamond, cycle-safe); a failed image backoff tick restores the compose tag to the previous identity before exiting 0; the lock job joins the per-job required-invocation table. The runtime-lock checker preserves every universal-lock entry, evaluates each applicable duplicate, and rejects two applicable entries for one name as ambiguous (naming the distribution); build-mode rollback re-verifies the service and the captured snapshot id, then recreates through a one-run `<project>-<service>:rollback` image override and refuses a renamed/removed service or a retagged snapshot. Both small jobs pin their whole ordered seven lock-step and eight release-step list (allowed `uses`/`with`/`env`/`run`/`if`, exact commands); an inserted, rewritten, reordered, or missing step, a SHA substitution, a comment-line-backslash payload, and a folded one-line guard are rejected, while quoted/ordinary-comment inert spellings and legitimate backslash continuations remain accepted. Tests: `test_workflow_contracts_round27.py` (80), `test_workflow_pipelines.py` (72), `test_workflow_security.py` (29), `test_release_pipeline.py` (23), `test_release_tooling.py` (32) - the workflow/release set is 236; `test_deploy_update.py` (154) + `test_deploy_config_preflight.py` (15) = 169 updater/preflight deploy tests, and `test_deploy_install.py` adds 157 installer tests. |
| Test quality | S8-1/S8-3/S8-4/S8-5 | Medium | The write-batcher interleaving tests are deterministic (no wall-clock release gate); the wall-clock scanner classifies a direct epoch as a timestamp and keeps the named deadline/sync allowlists honest; the debug-only exception gate reports the 22 real sites and keeps stale allowlist entries failing; the 14 duplicated lifecycle tests were removed in favour of `test_audit_process.py`, whose retained cancellation test now has the bounded start guard (a never-starting audit fails instead of passing vacuously). Tests: `test_write_batcher.py` (20), `test_pytest_config.py` (13), `test_error_logging.py` (16), `test_lifecycle.py` (25), `test_audit_process.py` (28). |
| Docs and config coherence | F1-F11 | P3 | The examples now match their owners: an invalid `audits.yaml` fails startup and a hot reload rejects only that save; the raw window is a fold frontier, not a "raw rows only" reader; the decoded-cache charge is `rows x (2048 B + 28 B x width) + 49 B x strings + string bytes + 2 x payload_len`, not a flat 2 KiB per row or a per-chunk base; `api_key` is optional; `request_options` names the OpenAI-only split and `max_tokens`-on-both rule; the stagger floor (`STAGGER_SECONDS_PER_MODEL = 150` x models, archived included) and tier minimum (`MIN_TIER_COUNT = 2`) are named; `MW_DISABLE_TESTS` and the startup log name every lifespan task; rate limits name their `notifications.rate_limits.<key>`; the registry retry names `registryLoad` rather than `trackFail()`; and the history-reader claim names the raw-only RAM overlay. `test_docs_config_contract.py`, `test_docs_round28_contract.py`, and `test_docs_contract.py` derive each figure from its owner. |

#### Fix verification (round 28)

The independent verification wave re-ran the cold memory vectors with child-process `maxrss`, the h11/httptools/nginx wire matrices, the FULL/IOERR boot paths, the frontend probes, and the workflow mutant matrix. It confirmed the fixes above and recorded the accepted residuals in [Tracked residual work](#tracked-residual-work); the earlier S2-1 P1 was returned and closed by the string-budget/linear-scan rewrite recorded in the cold-decode row.

### Round 29 follow-up

Round 29 audited v1.2.5 (`234a425`) and shipped v1.2.6. Eight scopes produced 50 findings: 4 P1, 14 P2, 31 P3, and one accepted documentation nit. The release then added the container-derived history bound after the first v1.2.6 CI run measured the budget-only boundary above the 512 MiB container.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Cold fold and read memory | F1/F2 | P1 | `coldstore` streams decoded rows (`ChunkRowSource`/`_iter_decoded_rows`) instead of materialising the window. The legal 43,200-row fold peak fell from 587,560 to 470,892 KiB and the two-chunk chart read from 645,424 to 446,424 KiB, both under the 450 MiB review line; the pre-fix peaks exceeded the 512 MiB container. |
| WebSocket flood and push admission | S3-1/S3-2 | P1/P2 | A template-keyed `_FloodGuard` keeps the first line and a bounded burst/summary: 10,000 invalid frames produced three log lines (was 10,001) and a 2,000-reconnect storm three. The per-source push cap (`notifications.push.max_per_source`, example `3`) buckets IPv6 at /64 and returns the documented 429 instead of filling the global `max_total`. |
| Stored-state durability | S2-1..S2-8 | P2/P3 | The adoption read is checked against the purge epoch; a staged row keeps its identity across the trim; retention repairs `uptime_pct` and clears/re-persists the trend pair; every reader guards a TEXT `ts_epoch`; the fold-mode policy is sampled under the write lock; the first-write adoption race and a non-object stored trend map are refused. |
| API, security, and transport | S3-3..S3-7 | P2/P3 | `/health` WARNINGs are bounded; the resolved override config path is watched; the docs assets carry SRI; `scrub_pii` covers `AIza`, `xai-`, and full Bearer/JWT tokens; the over-cap `Content-Length` drain keeps the JSON 413. |
| Frontend recovery | S4-1..S4-5 | P1/P2/P3 | A newer stripped audit summary refetches its full record; the new tab's caption and columns paint immediately; a hung `/livez` probe closes only its own socket; a superseded Load-more cannot clear the live lock; a successful reconnect resets `_apiFailStreak`. |
| Design | S5-1..S5-5 | P2/P3 | The modal panel is capped to the padded/safe content box, the sheets own their insets, the compact grid stays inside the content width, DESIGN's mono line box is stated once, and the rebuilt controls keep their accessible labels and state. |
| CI, release, deploy | S6-1..S6-4 | P2/P3 | The ruff/pytest gate names its config explicitly (`--config pyproject.toml`, `-c pyproject.toml --confcutdir scripts/tests`); the config preflight is bounded (60 s plus a 10 s kill); duplicate runtime-lock entries are preserved and an ambiguous pair is refused; the build rollback recreates through the captured `<project>-<service>:rollback` image. |
| Docs and config | F1-F9 | P2/P3/P4 | AGENTS' cold ceilings and BUSY/LOCKED quote, the QUALITY round index, the KiB-to-MiB conversions, README counts and build/release tag attribution, DESIGN's mono line box, the deploy test counts, and the generated scale config's preflight are corrected; the contracts derive them from their owners. |
| Tests and measurement | S8-1..S8-4 | P2/P3 | The history budget is recalibrated at 1,536 B/record for process RSS (the 383 B traced-heap figure undercounted by 1.65x); the decoded-cache charge is the per-row formula; the P99 estimator and the uptime retry filter gain independent cases. |
| Post-release container bound | v1.2.6 CI | P2 | The first v1.2.6 CI run measured the 121-model budget-only boundary at 513.1 MiB under the 512 MiB container. `config_validation._history_worst_model_limit()` joined the budget bound with the worst legal record shape (176 MiB baseline, one 89 MiB chart, the configured cold cache); round 30 re-measures the record constant and moves the 512 MiB bound to 91; round 35 prices the measured 71 MiB hot-add adoption transient and moves it to 55 (310 at 1024 MiB). |

### Round 30 follow-up

Round 30 audited v1.2.6 (`027a9f4`) and produced the v1.2.7 candidate (`08b6f79`). Eight scopes found no P1 on the shipped path after recheck; the P2 findings spanned the byte-bounded admission recalibration, release lineage, deploy rollback, frontend, and design, with durability, HTTP/security, and docs fixes alongside.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| History admission and cgroup bound | S7-1/S8-1 | P2 | `error`/`request_id` are clamped to 512/256 UTF-8 **bytes** at ingest and in the SQL projection, so a multibyte character cannot buy four times the stored budget. The fresh-child 93x720 worst shape measures 2,922.6 B/record; `_HISTORY_WORST_RECORD_BYTES` rounds that to the 2,928 B/record owner. The container bound derives from the process's real cgroup limit (`memory.max` on v2, `memory.limit_in_bytes` on v1, smallest finite ancestor; the shipped compose 512M is the fallback), not a fixed constant: at the shipped 720-record cap and 64 MB cache, round 35's 71 MiB adoption-priced reserve admits 55 models at 512 MiB (56 rejected) and 310 at 1024 MiB (where the 128 MB budget binds at 121). A stagger-true fleet of 56 needs `benchmark.interval >= 8400` (cap 715, the stagger floor), 57 needs 16,200 s (cap 703), and 58 needs the 691 health-only cap (259,200 s); 59 is impossible at 512 MiB. |
| Durability | S2-1..S2-7 | P2/P3 | A write staged before a retention stamp adds its own increment to the purge's post-delete projection instead of re-persisting the pre-purge counters; the cold-only served analysis mirrors the durable keep/clear; the archive prune repairs its analysis inside the prune transaction; staged identities survive the purge cutoff; every history reader guards TEXT `ts_epoch`; the `model_state` numeric columns are normalized at load; a refused future schema leaves no WAL pair. |
| Deploy and rollback | S6-1..S6-5 | P2/P3 | `next_version.py` refuses a target older than the latest release or outside every release lineage instead of minting a higher version at older code; the release job moves Latest only when the previous release's commit is an ancestor of the target on the default branch; build mode records a failed target and backs off after a successful rollback; the updater saves the last-good mounted config after a successful deploy and preflights the rollback target before stopping (a first update refuses an unrestorable rollback unless `MW_ALLOW_UNRECOVERABLE_ROLLBACK=1`). |
| HTTP and security | S3-1..S3-4 | P3 | An unknown-length body is accumulated in one `bytearray`, so the 1 MiB cap is the memory bound (a 2-byte chunked stream no longer costs 22 MiB); the log filter applies `scrub_pii` to every string argument and message; client reports log at WARNING so the template flood guard applies; the WS 403-vs-4403 and parser-level 400 claims match the wire. |
| Frontend | S4-1..S4-5 | P2/P3 | A tab switch never publishes rows under the previous sort (a pending or failed refetch leaves no false header and no dead Load more); a failed audit fetch arms a retry keyed by `(model, epoch)` and keeps retrying after a failed retry; live notification and audit repaints preserve focus. |
| Design | S5-1..S5-5 | P2/P3 | The benchmark history summary uses `minmax(0, ...)` tracks and wraps at the compact width (zero overflowing spans at 320/root 32); the footer is a `min-height:100dvh` flex frame; the active sort/day indicators meet 3:1 without opacity; the no-results fleet summary names the untested live models; the compact h1 is root-relative and the meta separator cannot orphan. |
| Release notes and docs | S6-4/S7-3..S7-5 | P2/P3 | `next_version.py` renders the computed tag's `docs/UPGRADING.md` section and the release job fails on a missing or empty section. The v1.2.7 notes carry the 2,928 B/record owner, the then-current 91/345 admission pair and 15,027/30,495 stagger pair (superseded by v1.2.11's adoption-priced 55/310 and 8,400/16,200/259,200 mapping), the cgroup derivation, and the deploy/rollback safety text; the deploy guide and handoff name the same bound. |
| Tests | S8-1..S8-6 | P3 | The admission table drives every accepted boundary case through the full `validate_documents`; the fresh-child probes measure the chart and worst record; the list decoder is forbidden; set equality rejects a contradictory repeated figure; `_trend_sample` skips malformed entries. |

### Round 31 follow-up

Round 31 audited the v1.2.7 candidate (`08b6f79`) in eight scopes and produced 50 findings: 2 P1, 22 P2, and 26 P3. Independent rechecks confirmed all 50 and corrected several fix locations before the repair wave landed through integration tip `2abc8b0`. The round is recorded with 49 fixed and one P3 deferred, not as a clean round.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Startup memory and mmap contract | S1-1/S1-2 | P1/P2 | The startup history loaders intersect the persisted distinct keys with the served `models.yaml` registry, so retained rows for removed models are never materialised, and the hot-reload refill uses the same scoped loader. The writer path reads back `PRAGMA mmap_size` after `_apply_pragmas()` and refuses a normal boot when it is 0, instead of charging the 128 MiB page cache as anonymous memory outside the 2,928 B/record admission; read-only and reduced-pressure connections warn and continue. Evidence: the 341-key / 245,520-record legacy shape peaked 853.8 MiB before and 364.4 MiB after (anonymous delta 434.5 to 111.3 MiB; 65,520 records loaded for 91 keys); with mmap off the same 91-model store was OOM-killed at a 498.7 MiB cgroup peak (3,787 B/record). Tests: `test_history_budget_rss.py` (both modes), `test_round31_s2_durability.py`, `test_db_integrity.py`. |
| Durability | S2-R31-1..5 | P2/P3 | A result staged before a retention purge adds its own increment to the post-delete projection instead of resurrecting the pre-purge trend map; a row the batcher drops for its own values compensates and persists the cache like the direct sink, including the same-batch counter shape; one finite-time predicate governs readers, chart bounds, and retention, so a non-finite REAL is invisible and reclaimed while finite rows win their slot; a refused future-schema boot leaves a restored directory exactly as found, including a pre-existing half of a WAL pair; both `write_seq` CAS owners use the same type-robust expression and repair the stored column. Tests: `test_round31_s2_durability.py` (21). |
| WebSocket admission | S3-R31-1/S3-R31-2 | P2 | `ipbucket.ip_bucket()` is the one source key: HTTP limits, the push per-source cap, and both WebSocket manager maps bucket IPv4 per address and IPv6 per /64, collapse IPv4-mapped IPv6, and keep the raw address only for the log word. One /64 admitted 33/33 before the fix and 32 plus one HTTP 403 after. Every accepted server close (refusal, retire, 1008/1009/1011/1013, accept-raised) transfers to a timer-owned drain; the pinned 10 s transport close timeout is capability-tested, a normal client disconnect releases in 0.00 s, and a third handshake is 403 at 0.5 s and 5 s and 101 at 10.05 s. Tests: `test_ws_ip_bucket.py` (13), `test_ws_close_drain.py` (13), `test_ws_broadcast_bounds.py`. |
| Push read authority | S3-R31-3 | P2 | `/api/notifications` and `/api/push/validate` take the subscription secret in `X-Push-Auth`. `db_push.get_push_authority()` compares every row for the `client_id` in constant time, the newest proven row supplies prefs, and the earliest `created_at` among proven rows supplies history scope. A guessed client_id plus an attacker row can no longer mute history or keep validate true; without proof history is unfiltered and unscoped, and validate is false. Tests: `test_push_read_auth.py` (7), `test_notification_parity.py`, `test_frontend_round31_s3_runtime.py` (3). |
| Client-error bounds and OpenAPI errors | S3-R31-4/S3-R31-5 | P3 | `ClientErrorBody.line`/`col` are bounded to the signed 32-bit maximum, so a 4,300-digit coordinate is a 422 that writes no `[CLIENT]` record (the pre-fix request was 8,657 B and the record 8,692 B against a normal 91 B). Every content-less 4xx/5xx in the generated OpenAPI document now carries `ErrorResponse`, except `/health` and `/livez` 503, which carry the `{"status": ...}` `StatusResponse`; 39 + 2 schemas, 0 schema-less. Tests: `test_client_error_bounds.py` (8), `test_api_errors.py`. |
| Frontend history and focus | S4-F1..F8 | P2/P3 | The deferred slot is no longer a second renderer: it inserts the container and calls `_renderSortedData(false)`, so a fast first page keeps its Load more control and bindings. A failed sort refetch resets and repaints through one failure owner, Retry keeps the committed sort, and a 503 reaches that owner. Provider links, audit Tool/expander, empty CTA, and toast removal carry focus keys or move focus before removal; a live record is buffered across a first page and merged in sort order; focus survives through the key's own surface; loaded rows are capped at the loaded baseline with the in-flight cursor pinned; a prepend anchors the first visible row instead of restoring a raw `scrollTop`. Tests: `test_frontend_round31_s4_runtime.py` (9), `test_frontend_round31_s4_rendered.py` (11). |
| Design and accessibility | S5-1..S5-10 | P2/P3 | The compact modal reserves the 44 CSS px close target only on the provider group and gives the name a full-width two-line clamp; compact TTFT drops the decimal at 200 % text; every dialog makes page chrome inert and keeps the body-attached date popover exposed; the skip link uses the measured `--header-h` plus 8 px; card titles use a three-line compact clamp; the header basis is 10.5 rem with the separator owned by the fleet pseudo-item; the reduced-motion override follows the transitions it cancels; empty and failed registries name themselves in the fleet live region; the compact toast tray clears the measured footer; at 200 % text the tight header hides the schedule line so every filter control stays above the footer. Tests: `test_frontend_round31_s5_rendered.py` (12), `test_design_tokens.py`, `test_frontend_layout_contract.py`, `test_frontend_ui_contract.py`, `test_frontend_round4_modal_contract.py`. |
| Deploy snapshot identity | S6-1/S6-5 | P2/P3 | The last-good config snapshot records the running container's local image id in a mode-0600 `identity` file inside the atomically installed directory. One `select_rollback_snapshot()` predicate gates the guard, the preflight, and the recreate: a stale identity is ignored, an unbound pre-v1.2.7 snapshot is adopted only when the rollback target loads it, and a failed capture replaces the old snapshot with an identity-only directory instead of leaving it advertised. `update.sh --check-tools` is the one required-tool list, the installer runs it under the scheduled PATH, and `url_scrub.sh` is included fail-closed. Tests: `test_deploy_snapshot_identity.py` (10), `test_deploy_tools.py` (4), `test_deploy_install.py`. |
| Release notes and tooling | S6-2..S6-4, S7-1..S7-7 | P1/P2/P3 | `next_version.py` parses headings through fences and HTML comments, refuses duplicate or unclosed sections, and tests comment-stripped emptiness; scale-test arguments are positive and validated through `validate_documents` before the first row. The v1.2.7 notes declare the v1.2.6 history start and are cumulative for upgrades from v1.2.5 or earlier (schema 43 marker-only, pre-v43 schema-42 pair, `max_per_source`), and both documents scope older-than-latest releases to the CLI. The example's then-current 93-model remedy was `benchmark.interval >= 15027` (stagger off stopped at 91; v1.2.11 re-prices this to 56 at 8400 with stagger off stopping at 55), the decoded-cache formula is `rows x (2048 B + 28 B x width) + 49 B x strings + string bytes + 2 x payload_len`, the pre-v43 rollback pair is schema 42, and Latest is described by default-branch ancestry rather than commit order. Tests: `test_release_upgrade_notes.py` (30), `test_next_version.py`, `test_scale_test_db.py`, and the docs contracts. |
| Release and test gates | S8-1..S8-7 | P2/P3 | The python checkout fetches full history (`fetch-depth: 0`), and `_example_at()` fails under `MW_RELEASE=1` instead of skipping; each released upgrade section is bound to its tag, and only the newest untagged section compares HEAD with the newest tag. Playwright 1.65.1 and Chromium are installed before the suite, both rendered modules use the shared tree fixture with no `MW_S5_URL`, and a release-mode skip is a failure. The text-byte tests assert exact stored and served values, the no-argument cgroup probe is tested against a fake tree, and the python job's 13-step list is pinned. Evidence: the pre-fix full run was `5115 passed, 27 skipped` in 664.39 s; the frontend set now collects 463 tests, 42+ of them rendered. Tests: `test_release_upgrade_notes.py`, `test_history_budget_rss.py`, `test_hostlimits.py`, `test_round30_text_bytes.py`, `test_workflow_contracts_round27.py`. |

#### Fix verification (round 31)

The independent recheck wave re-ran every probe from its own copy of the tree: child-process RSS with and without mmap, the SQLite durability scenarios, a private uvicorn listener through the loopback proxy path, route-level push reads, Node/Playwright geometry and focus probes, and the deploy fake world. It confirmed all 50 findings and corrected three fix paths: `websocket.py` keeps the `http_utils` import boundary by using the stdlib-only `ipbucket` leaf, the proposed await-the-ASGI-disconnect drain was refuted in favour of a timer-owned charge pinned to uvicorn's 10 s close timeout, and requiring an existing auth at subscribe would have left the no-row scope mute and blocked a first subscription, so reads prove a row instead. The pre-fix full suite baseline was `5115 passed, 27 skipped`; the round closes with 49 fixed and the S1-3 chart reserve deferred to round 32.

### Round 32 follow-up

Round 32 audited the v1.2.7 release tree in eight scopes: durability and cold
metadata, read admission and reconcile scope, HTTP/WebSocket/security,
frontend history and focus, compact design/accessibility, deploy/release
tooling, documentation, and the test/CI gates. Independent rechecks confirmed
the actionable findings, refuted two documentation claims that had already been
corrected in the operator handoff, and corrected four fix directions before the
repair wave. One P1 was found: a poisoned cold success bound could make the
archive prune delete readable successful chunks. Every finding is fixed; the
newest sections of `UPGRADING.md` and this record were read back from the code.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Cold metadata and durability | S2-32-01..11 | P1/P2/P3 | Cold `min_ts`/`max_ts`/`max_success_ts` are one three-state contract (NULL = absent, usable = known, non-NULL unusable = unknown): unknown chunk bounds are selected and decoded within the period, `_cold_edge`/`_cold_last_row` keep the readable row, and the destructive archive prune fails closed with `ColdStoreError` instead of deleting a newer success behind a poisoned bound. The data-start scan uses the guarded finite/positive `MIN`, overlapping batcher drops re-derive the post-commit projection from durable totals plus surviving staged rows, the final shutdown flush retries then logs CRITICAL with the pending set and raises, a re-entrant `db.init` adopts the replacement DB's projection, `model_state` integers accept only bounded INTEGERs with CAS headroom, a refused future-schema boot restores a pre-existing SHM byte-for-byte, and `persist_trends` re-checks the purge inside its transaction. Tests: `test_round32_s2_prevention.py` (28). |
| Read admission and reconcile | S1-1..6/N1 | P2/P3 | `state.WINDOW_READ_CONCURRENCY` is one and `config_validation` derives its chart reservation from that owner, so the shipped 512 MiB/48-stagger/55 non-stagger admission (the round-35 adoption-priced bound) holds while two legal charts can no longer overlap. Charts, over-8 MiB timeline pages, and the cold fold's encode/verify share `cold_db.heavy_chunk_operation()`; a page streams its chunk through the decoder and inserts at most the page limit instead of materialising 20,000 rows. Boot reconcile only decodes served keys and keeps a retained uptime through a cold-window refusal, the hot refill reads/merges one model at a time, a hot-added model adopts its durable history/status before publication, and `encode_rows` scans, spools, and compresses incrementally so a legal 20k fold no longer adds the ~126 MiB encode transient (the same-DB accepted-max + cache + fold case now stays under the 512 MiB container). Tests: `test_round32_s1_prevention.py` (21). |
| Push, WebSocket, and static transport | S3-1..7/S7-1/S7-6 | P2/P3 | Non-finite push tiers are dropped by `sanitize_prefs` on both routes (200, no ERROR traceback); the served OpenAPI declares `X-Push-Auth` on both read wrappers and states the per-client-source (IPv4 or IPv6 /64) contract on all five address-keyed operations; a server close still pending at the 10 s drain re-arms to `WS_STALLED_CLOSE_TIMEOUT` (180 s) instead of freeing a buffer the socket may still own; push reads, deletes, updates, and the trim path share one constant-time `_proven_client_rows` owner with no secret in SQL; a static `?v=` earns immutable caching only when it equals the resolved content version; the `ipbucket` docstring matches its per-spelling `raw:<text>` contract; and bare-metal `backend.main` binds loopback. Tests: `test_round32_s3_findings.py` (37). |
| Frontend history and focus | S4-R32-1..8/N1 | P2/P3 | A live burst caps only live rows and never evicts a loaded page row; hiding the sorted column invalidates an in-flight first page, and a cross-tab `storage` event uses the same effective-sort owner; all `localStorage` access goes through one guarded accessor that survives a denied or null store; the mobile accordion anchors the visible row/day instead of a raw `scrollTop`; a buffered NULL-last live row is inserted per the server order (a refetch cannot satisfy it at the 200-row boundary); and focus is handed off before the history Retry, chart Retry, or notification CTA is removed. Tests: `test_frontend_round32_s4.py` (12) and the updated history/focus suites. |
| Compact design and accessibility | S5-01..07 | P2/P3 | The compact toast tray is anchored above the measured footer and capped by the measured header/footer (no double safe-bottom); the modal identity uses its slot with a three-line clamp until the full name fits (round 33 replaces this with a four-line scroll disclosure); the inert projection covers every body-level surface outside the active dialog stack (the Help/notification backdrops are stack extras and the date popover stays exposed); one final reduced-motion block owns the filter chevrons; the fleet summary repaints the exact empty/non-empty/failed sentence after the registry mutation; the compact wordmark wraps at camel-case `<wbr>` boundaries so it paints in full at 320/360/390 with root 32 and insets 44; and the date popover restores focus only when an outside click lands on a non-focusable surface. Tests: `test_round32_s5_prevention.py` (15). |
| Deploy and release tooling | S6-R32-1..9/N1/N2/S8-F4 | P2/P3 | The last-good config snapshot preserves the live directory/file modes (so a uid-1000 container can read a `0755/0644` mount) while the identity stays `0600`; a SIGTERM between the two renames restores the aside and a startup recovery adopts a valid `.old.*` left by SIGKILL; image ids are canonicalized through `docker image inspect` (including the real bare-64 `compose images -q` output); a failed rollback removes the candidate and restores the last-good compose tag in image and build mode; the scale generator refuses a derived history above 250M rows before any output and points imported backend modules at `--data-dir`; and `next_version` reads `!` only from a conventional header, accepts CommonMark ATX release headings, and treats an oversized tag component as a one-line refusal. The identity chown has a stat/chown-stub test. Tests: the deploy/next-version/scale suites (169 updater/preflight tests). |
| Documentation and CI gates | S7-4/5/7/S8-F1..F5 | P2/P3 | The DEVELOPMENT suite table no longer carries hand-maintained counts and the tools-only sentence names every `requirements-dev.txt` pin; UPGRADING no longer calls a required WebSocket key defaulted and the source-bucket/importer wording matches the code; the docs-subset command carries `-c pyproject.toml` and `--confcutdir scripts/tests`; every rendered frontend module is in the release-required registry (with a documented empty exemption set) and a release-mode skip is proven to fail; the startup history call and all five last-result loaders are scoped to the served registry; and the python job's 25-minute timeout is pinned. The S8 "P1" lint failure was a target artifact: `268681c` predates the `8fef938` lint fix and `ruff check` is green on the release tree. Tests: `test_release_upgrade_notes.py`, `test_workflow_pipelines.py`, `test_pytest_config.py`, `test_startup_smoke.py`, `test_db_integrity.py`. |

#### Fix verification (round 32)

The independent recheck wave reproduced every audit finding from its own copy of
the tree. It refuted the audit's S3-3 ordering (arming the drain only after a
successful close released endpoint closes at 0.5 s and left the `_retire`
timeout with no timer) in favour of the pending-close timer, kept the
per-spelling `ipbucket` code and corrected the docs, showed the S5-05 repaint
and S5-06 flex-basis proposals did not address their defects, and refuted
S7-2/S7-3 because the operator handoff already carried the corrected contracts.
The target-tree lint "P1" was the pre-release `268681c`; the release tree
`8fef938` and this integration tree pass the exact CI lint command. The
render-mode gate now enumerates every `test_frontend_*_rendered.py` and proves
that removing the selected stem turns a release skip into a failure.

### Round 33 follow-up

Round 33 audited the v1.2.8 release tree in eight scopes: resources and cold
I/O, durability and boot bounds, HTTP/WebSocket/security, frontend history and
storage, design/accessibility, deploy/release tooling, documentation and
contracts, and test/CI gates. It produced **51 findings: 1 P1, 12 P2, 30 P3,
and 8 P4**, including nine adjacent defects the independent rechecks found
(S1-R1, S2-N1, S3-N1, S4-A, S5-A, S6-N1, S7-N1, S8-N1, S8-N2). The one P1 was
a poisoned cold success bound that made the archive prune delete readable
successful chunks. Every finding is fixed at its owner; the recheck reports are
the evidence and the new prevention modules are the gates.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Read execution and cold I/O | S1-1..6 / S1-R1 | 3 P2, 3 P3, 1 P4 | Every single-model builder - timeline page, RAM-covered chart, and wide chart/history - runs on one shared worker sized by `state.WINDOW_READ_CONCURRENCY` (one), so a page and a chart cannot stack allocator arenas and the 89 MiB chart term prices both; the async gate still answers the wide-read 503. A lone `before` cursor is strict like SQL so same-timestamp rows stay pageable, a re-created entry adopts every last-result slot and a state-less entry adopts the boot replay's data start, the streamed decoder enforces the outer-object/rows-array grammar, a straddler rewrite takes the shared heavy owner, and the decoded-byte estimate is clamped to `MAX_DECODE_BYTES`. Tests: `test_round33_s1_prevention.py`. |
| Cold metadata and durability | S2-33-01..07 / S2-N1 | 1 P1, 4 P2, 3 P3 | Stored timestamp bounds are period-aware advisory metadata: a readable out-of-period merge boots, readers decode against the chunk period, the boot audit decodes at most eight suspicious chunks and never refuses a readable store, an undecodable payload stays on the tolerant quarantine path, and the archive prune still fails closed on a non-KNOWN success bound. The write sequence rebases before the unorderable ceiling and lifetime counters saturate at `MAX`, so the cache and durable row agree instead of clamping to zero; drop compensation survives a missing or re-created staging entry and a retired batch cannot compensate the replacement cache; a re-entrant init rebuilds the whole projection; and the reported purge shapes (reliability-only, absent/0 `since`, partial purge, archive prune) are guarded inside `persist_trends`. A reload that collects maps after a delete commits but before its cache-projection sync can still pass the captured epoch; that narrow window is a documented residual pending a per-model analysis epoch. Tests: `test_round33_s2_prevention.py`. |
| WebSocket, static CSS, and push contract | S3-R33-1..5 / N1 | 1 P2, 3 P3, 2 P4 | A close that succeeds after parking re-arms the drain from the close completion, so its admission slot is held through the transport window; the served custom CSS and its `?v=` resolve the same path, and the version identity includes ctime and size so an mtime-preserving replacement cannot keep an immutable URL; `python -m backend.main` forwards `UVICORN_WS_MAX_SIZE` with typed/range guards; `/api/push/validate` publishes the per-client-source lookup budget; and all four documented push-auth examples are 16-byte keys. Tests: `test_round33_s3_prevention.py`. |
| Frontend history and storage | S4-R33-1..6 / A | 2 P2, 5 P3 | Page and live rows share one measurement identity, so a duplicate tail cannot lose the composite cursor; NULL rows follow the server order in both directions; buffered live rows survive a superseded/failed page and a cross-tab hide; a cross-tab column write repaints the columns control; a rejected storage write keeps the user's choice through a session override (columns, provider, theme); `/api/config` request generations prevent a stale phase from overwriting or confirming a newer WS config; and cross-tab provider/theme writes apply live. Tests: `test_frontend_round33_s4.py`. |
| Design and accessibility | R33-S5-01..05 / A | 1 P2, 5 P3 | The desktop toast tray is anchored to the measured header at 640/768 with root 32; any wordmark paints in full; a legal long modal identity gets a four-line scroll disclosure; the provider label keeps a readable width at 200% text; a second pre-existing body dialog joins the inert projection; and `ResizeObserver` class mutations are deferred to `requestAnimationFrame`, so a header resize logs no client error. Tests: `test_round33_s5_prevention.py`. |
| Deploy and release tooling | S6-R33-1..4 / N1 | 5 P3 | A successful build rollback restores the current (possibly renamed) compose reference; the already-deployed fast path recovers a SIGKILL snapshot aside; a scale history that overflows `datetime` or the loader span is refused before any output; a bumped tag outside the 18-digit grammar is refused instead of emitted; and a trappable signal after a pull/build restores the last-good compose reference without discarding a container. Tests: `test_round33_s6_prevention.py`. |
| Documentation and contracts | S7-R33-1..5 / N1 | 2 P3, 4 P4 | The suite table carries no hand counts (the gate sees the leading description-cell form); the scale isolation test tolerates a legal pre-existing `data/`; the scripts index qualifies a `!` as major only in a conventional header; the tracked chart residual carries the 98.7/89/55 numbers and the current attribution; and `config/app.yaml.example` says per client source (IPv4 or IPv6 /64), not per IP. Tests: `test_docs_contract.py`. |
| Test and CI gates | S8-R33-F1..F4 / N1 / N2 | 1 P2, 4 P3, 1 P4 | The release-required rendered inventory is import-based and recursive, so a subdirectory or indirect browser suite cannot skip green; the collectreport hook is proved by a real collection skip; one timeout table pins all seven CI jobs and rejects a new unpinned job; and the re-entrant-init reset test asserts every row-derived field plus the row-adoption branch. Tests: `test_release_upgrade_notes.py`, `test_workflow_pipelines.py`, `test_round32_s2_prevention.py`, `test_pytest_config.py`. |

#### Fix verification (round 33)

The independent rechecks reproduced every finding from their own archive copies.
They corrected the S1-6 citation (the arithmetic clamp was real, the cited
helper sentence was not), found the S2/S3/S5 adjacent defects recorded above,
and required the S5 wordmark/title work to defer its `ResizeObserver` class
mutations before the loop error disappeared. The 98.7 MiB worst legal 20k-row
chart was re-confirmed against the unchanged 89 MiB reserve; at that round the
512 MiB accepted maximum was 91 non-staggered and 48 staggered models, which
round 35's adoption price moves to 55 non-staggered. The merged
tree's docs contracts, suite table, and v1.2.9 notes were read back from the
code.

### Round 34 follow-up

Round 34 audited the v1.2.9 release tree in eight scopes: resources and cold
I/O admission, durability and retention, HTTP/WebSocket/security, frontend
state and history, compact design and accessibility, deploy/release tooling,
documentation and contracts, and test/CI automation. It produced **55 findings:
1 P1, 6 P2, 36 P3, and 12 P4**, including the adjacent defects the independent
rechecks confirmed. The one P1 was the retention whole-chunk delete on an
accepted period-change merge: a readable row newer than the cutoff was removed
from stored period geometry with no raw copy, and the archive prune had the
destructive mirror. Every finding is fixed at its owner; the new prevention
modules are the gates. A fresh round 35 is the clean-round gate, not this
record.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Read admission and resources | R34-S1-1..4 / A-R34-S1-1 | P2/P3 | A hot add now reads its durable projection on the one shared model-read worker under the heavy owner: the benchmark/success point decode streams once and never inserts a decoded list into the 64 MiB cache, the success slot shares the pass, and an over-limit list cannot flush the warm cache. Audit/probe slots and the interrupted-retry memo come from keyed one-model loaders, and a state-less lifetime replay is bounded on the reload request then repaired exactly by one coalesced streaming task that is generation/purge guarded and visible on failure. The cold fold's measured write-thread VmHWM arena is its own `_HISTORY_MAX_FOLD_MIB` term; round 34 stated the 91-model/512 MiB capacity was unchanged, but that did not price the legal 20k hot-add, so round 35's adoption term moves the accepted capacity to 55 models (310 at 1024 MiB); the last-benchmark any-slot floor scans to the chunk period end so a newer retry is not hidden. Tests: `test_round34_s1_prevention.py`. |
| Durability and retention | S2-34-01..08 / N1..N3 | P1/P2/P3 | Retention and the archive prune no longer delete a whole chunk from stored period geometry. A chunk whose timestamp extents are not KNOWN is decoded one chunk at a time and the row slice decides; an undecodable suspicious chunk is quarantined on the retention path and raises on the archive path so that model's prune is deferred. Candidate selection includes unknown extents on both sides of the cutoff, so the previous filters could both hide expired rows and preserve a pruned tail; the healthy whole-chunk fast path remains only for KNOWN in-period extents. Windowed ranges, retry-inclusive history, and the last-success slot decode an advisory extent. The rollover rebase persists at the batch commit point (a dropped advancing row cannot strand the survivor; `MAX-2` is the last replaceable value), a generation-refused write/adoption leaves the replacement database's in-place rebuild authoritative while same-generation failures still roll back, post-commit prune/retention syncs compare their generation, the boot audit hydrates one suspicious payload at a time, and re-init rebuilds the pending-retry memo. Tests: `test_round34_s2_prevention.py`. |
| HTTP, WebSocket, and static identity | S3-R34-1..5 / R1/R2 | P2/P3 | Empty/whitespace `HOST` resolves to the loopback default while explicit wildcard and the container entrypoint keep their opt-in; `PORT` is 8080 when absent and otherwise an ASCII decimal `1..65535`, with empty, whitespace, non-numeric, out-of-range, and `0` refused before uvicorn. One JS tree identity (path, mtime, size, ctime) keys the rewrite, preload, and `?v=` caches, so an mtime+size-preserving replacement serves the new rewrite at the new immutable URL. Ping values must be finite, the pong timeout positive, `0` interval still disables keepalive, and the inbound frame floor is the app-owned `WS_MIN_TRANSPORT_FRAME_BYTES` (40,960). The preheader test owns its listener with `--fd`/`pass_fds` and makes the slot-holding POST the first parsed request with `Expect: 100-continue`, removing both the free-port cross-talk and the prior request's ASGI `finally` race. Tests: `test_round34_s3_prevention.py`. |
| Frontend state and history | S4-R34-1..5 / A1/A2 | P2/P3 | `configConfirmed` is scoped to the newest `/api/config` generation: a newer WS request disarms the old confirmation, and only its accepted body (or a 304 for the accepted validator) re-arms it. An ETag is filed only after the caller accepts the body, so a generation-rejected config cannot poison the next conditional GET, and the recovery fetch is single-flight with a bounded waiter instead of superseding a slow request each tick. Provider focus falls back to the disclosure control when a cross-tab collapse or WS `config_updated` replaces the grid, and the ascending Time tie-break is id ASC with an uncommitted live row last, matching the server. Tests: `test_frontend_round34_s4.py`. |
| Compact design and accessibility | R34-S5-01..04 / R34X-S5-01/S5-02 | P3/P4 | Every dialog close uses one `restoreDialogFocus` owner that releases the inert projection before focusing the opener, verifies the focus landed, and falls back to the exposed dialog's first control when a lower sheet still owns the page. A parser-blocking `chrome-boot.js` decides the large-text/tight header before the body parses, the initial measurement is synchronous, Inter uses `font-display: optional`, and the fallback resolves through `local('Liberation Sans')` on Linux. The pre-metrics no-results fleet sentence is clamped while its full text and accessible name stay, the large-text meta row is reserved, a compact text-only provider gets its measured row below the close band, and the modal provider title refits on either breakpoint crossing. Tests: `test_round34_s5_prevention.py`. |
| Deploy and scale | S6-R34-1..6 / N1 | P3/P4 | The compose-tag guard is armed before pull/build so a trappable signal at completion restores the previous reference; a failed pull/build clears it, and a failed post-pull inspect is reported as an inspect failure and restores the previous image instead of reading as "no RepoDigests". Startup recovery scans `.tmp.*` staging with the `.old.*` validation and adopts a staging copy only with its identity. The scale generator bounds the actual first-row offset against the loader's `MAX_DAYS` before creating the database and refuses an oversized fleet through the deployment's one container-derived model owner before materialising the document. The installer traps its unit temp (including the `mktemp` window) and sweeps a stale temp on install/`--uninstall` without following symlinks; the build-refusal manual-up paragraph matches the restored reference. Tests: `test_round34_s6_prevention.py`. |
| Documentation and contracts | S7-R34-1..5 / X1 | P4 | The DEVELOPMENT module count and frontend graph, ARCHITECTURE's cold-tier `coltypes`/`security` edges, DEPLOYMENT's advisory cold-bound wording, the qualified bare-`!` rule, and the workflow/render-inventory attribution are corrected and gated from the tree or AST. The frontend graph now names `datepicker.js` and `history-rows.js`. The docs contracts derive the module count and graph rather than trusting a hand copy. |
| Test and CI automation | S8-R34-F1..F5 / A1/A2 | P3/P4 | The preheader test's owned listener and `Expect: 100-continue` ordering remove the flake (F1 is the same owner as S3-R34-5); the round-34 S4/S5 rendered suites are registered in the release-required registry; the ResizeObserver deferral gains its prevention case; the re-init row-adoption test seeds a health success and asserts the epoch (F3 is the same owner as S1-2); and the rendered inventory now follows `conftest.py` fixtures, imported helper modules, and a helper whose module body `importorskip`s Playwright. The inventory lives in `_release_inventory.py` with its synthetic cases in `test_release_inventory.py`. |

#### Fix verification (round 34)

The audit-phase rechecks reproduced every reported finding from their own
archive copies and refuted none; one sub-claim about the discarded uptime
aggregate was corrected. The four independent fix-wave rechecks - A
durability/resources, B HTTP/deploy, C frontend/design, and D tests/docs -
then re-ran their reported failures against the fixed tree. **All 55 audit
findings are fixed.** The same wave found **three additional P3 regressions
or paths introduced or left open by the fixes**, each fixed at its owner with
seeded prevention: the exact state-less repair kept the bounded provisional
folded-retry overcount instead of the streamed exact total
(`test_round34_s1_prevention.py`); retention and the archive prune captured
the database generation before the writer lock, so an init in that window
skipped the replacement's sync (`test_round34_s2_followup_prevention.py`);
and a same-compact 360→320 modal resize did not refit the provider slot,
while 320→360 left the wide row (`test_round34_s5_prevention.py`).

It also found and fixed **ten P4 gate/layout nits**: the oversized-`PORT`
named error (a 4,301+ digit decimal now takes the
`PORT must be between 1 and 65535` path instead of a raw `ValueError`), the
stale `provider-wide` row after a wider compact resize, the 640/root24-26
large-text meta reservation overshoot, the 320/root16 wordmark post-paint
class flip, and six docs/gate nits D1-D6: a false cold-graph importer, an
ungated lazy `security` edge, a wrapped bare-`!` rule, a hand-maintained ES
module count, a subdirectory helper closure the rendered inventory did not
follow, and the frontend TOC slug. Each has a seeded prevention control; the
docs/gate controls live in `test_docs_contract.py`,
`test_release_inventory.py`, and `test_toc_anchors.py`.

One pre-existing P3 residual was recorded here after round 34: a failed retry
whose timestamp lies outside its chunk's stored period had no metadata bound.
`max_ts` covers final rows and `max_success_ts` covers successful retries, so
retry-inclusive history and the any-slot could omit that row. The round-35
recheck proved that this was destructive in v1.2.10, not only a reader
omission: retention could delete the whole chunk while it held a failed retry
newer than the cutoff, and the archive prune could delete one older than the
last success, with no raw copy. Round 35 closes the destructive consequence
with the schema v44 retry extents and decodes a v43 chunk before a
geometry-only delete; the windowed-reader/any-slot omission for the accepted
out-of-period shape remains documented in the round-35 residual. The three P3
and ten P4 fixcheck findings from round 34 are not added to its 55-finding
audit total. Round 34 is not clean; round 35 remains the clean-round gate.

### Round 35 follow-up

Round 35 audits the v1.2.10 durability and cold-metadata owners. This table
records the durability findings: **1 P1, 1 P2, and 2 P3**. The S1 recheck's
separate container-bound memory accounting finding (the fix reserves the
measured 71 MiB adoption transient, moving the 512 MiB bound from 91 to 55
models; 250k chart, 20k hot add, primed 64 MiB cache) is recorded with its own
fix owner and is not part of this table. The S1 racing-write report and the S2 normal-first-write
report are one defect at the repair owner, counted once. Schema v44 is the
current schema; the runtime lock is unchanged.

| Theme | Finding | Severity | Fix owner and change |
|-------|---------|----------|----------------------|
| Destructive cold retention | S2-35-01 | P1 | Chunk metadata now owns the retry extents: schema v44 adds nullable `min_retry_ts`/`max_retry_ts` and `bounds_version INTEGER NOT NULL DEFAULT 0` to `coldstore.COLD_CHUNKS_DDL`/`db.SCHEMA_SQL`, the encoder/merge/trim records them, and `_chunk_bounds_provable` requires `bounds_version >= 1` plus both retry states non-UNKNOWN before retention or the archive prune may delete a whole chunk. `coldstore.chunk_bounds_version` treats a malformed cell as 0, the decoder verifies retry bounds only for v1 chunks, and both candidate queries select an out-of-period retry extent so the pass that owns its timestamp considers it. A v43 chunk is decoded before a geometry-only delete and upgrades on its first rewrite; the migration adds columns only and backfills nothing. Tests: `test_round35_s2_prevention.py` (retention, archive, legacy, malformed version, fast-path and selection-leak controls). |
| Adoption repair ownership | S2-35-02 / R35-S1-1 | P2 | The exact state-less repair reads `model_state.write_seq` in the rollup's pinned snapshot and installs only when the cache sequence equals it. A staged or in-flight write is waited out in 200 x 10 ms passes and the rollup re-read, so a committed row is included and a rollback leaves the exact counters; a genuinely newer committed write keeps status/outage/uptime while the counters are exact. The direct success/failure settle points and the batcher commit re-arm a repair that exhausted the wait, with a visible `write in flight` reason. No counter `max()` and no provisional delta. Tests: `test_round35_s1_prevention.py` (gated/natural race, first write, failed write, retry and newer-status writes) and `test_round35_s1_followup_prevention.py` (purge, batcher, burst, in-flight exhaustion/resume). |
| Re-init adoption marker | S2-35-03 | P3 | `_rebuilt_cache_entry` and the startup cache builder install `_write_seq` only when a `model_state` row exists or the replacement is empty (no retained result and no history). A state-less entry with retained rows therefore adopts on its first write, which persists the retained total and the old start; the empty-replacement `_write_seq = 0` contract is preserved. Tests: `test_round35_s2_prevention.py` (state-less re-init, empty replacement, real state row). |
| No-op straddler trim | S2-35-04 | P3 | `_rewrite_cold_straddler` returns 0 without `replace_chunk_rows` when the staged survivors are the whole chunk, so a cleanup pass with nothing expired no longer decodes, re-encodes, verifies, replaces, and invalidates the decoded cache for unchanged rows. The decode and verification still run for corruption detection. Tests: `test_round35_s2_prevention.py` (repeated pass makes no replace). |
| State-less purge sync | NEW-1 | P3 | A retention purge that lands between a cache-only adoption and its first write now reconciles that entry. `_rederive_state_less_starts_after_purge` derives the post-delete start from the same retained-row owner inside the purge transaction (a quarantined chunk marks the model incomplete and keeps its RAM window); the sync installs it with the timestamp compare-and-set, filters `recent_history` by the cutoff the DELETEs used, and refreshes the last-run/analysis projection. A first write that commits during the sync window is repaired under the observed `write_seq`, and the commit point re-reads the start from the live entry so an INSERT carries the retained value. No `model_state` row is created and the lifetime counters are untouched. The exact repair installs its rollup start only while the entry still carries the adoption snapshot. Tests: `test_round35_s2_prevention.py` (purge after the repair, during a pending repair, with a staged write, with a gap commit, and the real-state-row control). |
| State-less purge snapshot | A-NEW-2 | P3 | The scheduler's `cache_stamp()` is captured on the event loop before `run_write` queues the purge, so an adoption that completes while the write waits is absent from the state-less repair or still carries the empty factory token. `delete_old_results()` snapshots the cache after the commit and deletion-epoch bump (`_post_commit_cache_stamp`, under `cache_history_lock`), and that observed `first_ts_epoch`/`_write_seq` is the state-less path's compare-and-set expectation; the durable path keeps the queue-time token so a post-stamp write still owns its counters. The lock is never held across the SQL derivation, the post-commit sync installs under the existing timestamp/sequence CAS, and an adoption that reads post-purge rows (start at/after the cutoff) is left alone. No `model_state` row is fabricated and the lifetime counters stay the write path's. Tests: `test_round35_s2_prevention.py` (adoption after the stamp, after the purge commit, with the first write in flight, and with the first write committing in the sync gap). |
| Open-transaction adoption | A-NEW-3 | P3 | An adoption can install while the purge transaction is open, after any pre-transaction snapshot; the deletion epoch does not move until the commit, so `_seed_entry_from_db` does not retry and the pre-purge start/history survived the delete. The state-less snapshot is now taken under the same `cache_history_lock` acquisition as the deletion-epoch bump, after the commit, and `_rederive_state_less_starts_after_purge` derives from that post-commit snapshot while the single write executor still holds `_write_lock`. An adoption that installs after the snapshot either observed the new epoch and read post-purge rows or retries at install, so the snapshot is complete for the pass; the cache lock is not held across the SQL. Tests: `test_round35_s2_prevention.py` (an empty factory entry already present at purge start and an entry created only inside the open transaction, both with the real `_seed_entry_from_db` and exact repair). |
| Durable hot-add purge token | A-NEW-4 | P3 | A model with a `model_state` row but an absent or empty cache entry is hot-added through `config._publish_added_models()` inside the open purge transaction. The durable filter compared the cache start only with the queue-time `cache_stamp`; an absent/`(None, None)` token made `owns_start_ts` false, so the durable row was re-derived but the served cache start stayed pre-purge until a boot or later purge. `_retention_start_token` keeps a known queue-time start authoritative and falls back to the post-commit observation for an absent/start-less token; the same token supplies the `write_seq` for the recompute/analysis gate, so a newer staged write still blocks it. Tests: `test_round35_s2_prevention.py` (absent and empty factory tokens, real `config._publish_added_models` inside a gated open transaction, exact/boot/served-summary agreement and unchanged lifetime totals). |

The targeted gates are the round-34 S1/S2 prevention modules and their
follow-ups, round-28 through round-33 durability, the cold readers/fold/archive/
retention suites, migrations, and the new round-35 modules. The one-time
legacy decode is paid only when a destructive decision includes a v0 chunk.
The reader omission for an out-of-period retry remains (a windowed history
query or the any-slot scan can omit it; all-time history serves it), and a
legacy v0 chunk that is never a retention/archive candidate can still keep
such a retry past its nominal cutoff because its NULL retry extents are "not
recorded", not proof; that is retained data, not loss, and closing it needs a
boot decode of every legacy chunk. A retry row with a NULL/unusable
`ts_epoch` remains outside every bound (the payload-trust boundary).

## Status by domain



| Domain | Status | What changed |
|--------|--------|--------------|
| Lifecycle | **Closed** | The scheduler's wait is unconditional and floored (`_MIN_LOOP_WAIT`), so a due-but-undispatchable test type cannot spin the loop; `_test_type_available()` owns dispatchability for both `_due_tests()` and `_next_due_in()`. `run_test()` re-resolves the registry after the gates, so a model removed while queued cannot run or write rows. `app.static_url_prefix` is startup-only. `degraded_since` is persisted and replayed instead of re-derived from the last benchmark. |
| Persistence | **Closed** | Batched writes are bounded and three-state (`buffered` / `flush_now` / `rejected`); a rejected row writes synchronously and a failed durable write rolls the cache snapshot back. Snapshot order is enforced by `model_state.write_seq`, a recreated entry adopts any durable row (including a pre-v36 `write_seq = 0`), and archive candidates are reserved before the barrier flush. Audit/probe writes share the transactional boundary. `db.init()` is re-entrant. Counters are lifetime values owned by the write path. Migration v11/v13 assert their postconditions. `first_ts_epoch` no longer persists `0`, and `NOT_ARCHIVED_SQL` filters NULL keys so retention cannot be silently disabled by an archived NULL-key row. Round 14 makes the verified fold the only raw-row deleter when folding is enabled, records each chunk's decode ceiling (migration v42) so a legal config reduction cannot un-read intact data, fixes the merge order to `(ts_epoch, id)`, fixes the chunk period for the process lifetime, and refuses at boot (before migrations, so the ledger stays untouched) any stored chunk whose period, row-count, or id geometry does not match its own; timestamp bounds are advisory and the boot audit reports them without refusing. Round 26 makes the read-only ledger probe yield to the write-capable open so a hot journal is recovered instead of refused, holds the archive-intent lock across auto-archive collection and commit, re-checks `_closed` before a read can connect, selects cold chunks without payloads, and holds one cap lock across the reload's store read and apply. Round 28 admits a write only under the database generation its sequence began with (the batcher tags and partitions, and every transaction helper refuses a retired generation), bumps one purge epoch under the history lock so a reload refill retries once then skips instead of resurrecting a purged row, splits the retention CAS so the purge's own evidence still repairs the cache when a newer write staged, restores a failed write's list copy by generation/identity, and validates every stored cold geometry column before boot arithmetic. Round 29 checks the adoption read against the purge epoch, keeps a staged row's identity across the trim, repairs `uptime_pct` and the trend pair in the retention pass, and guards TEXT `ts_epoch` on every reader. Round 30 adds a staged write's increment to the purge's post-delete projection, mirrors the durable keep/clear on the cold-only projection, repairs the analysis inside the prune transaction, normalizes the `model_state` numeric columns, and refuses a future schema without leaving a WAL pair. Round 31 keeps a purge-staged result from resurrecting the pre-purge trend map, makes a batcher value-drop compensate the cache like the direct sink, applies one finite-time predicate to readers, chart bounds, and retention, leaves a restored directory untouched on a refused future-schema boot (including a pre-existing WAL half), and gives both `write_seq` CAS owners the same type-robust repair. Round 32 makes cold metadata three-state (absent/known/unusable), fails the archive prune closed on an unusable success bound, re-derives overlapping drop compensation from durable totals, retries the final shutdown flush then fails loudly, adopts the replacement projection on re-entrant init, keeps `model_state` integers type- and headroom-bounded, restores a pre-existing SHM after a refused future-schema boot, and guards `persist_trends` against a purge inside its transaction. Round 33 makes timestamp bounds period-aware advisory metadata: a readable out-of-period or period-change merge boots and is decoded against the chunk period, the boot audit samples at most eight suspicious chunks and never refuses a readable store, an undecodable payload stays on the tolerant quarantine path, and the archive prune still fails closed on a non-KNOWN success bound. The write sequence rebases before the unorderable ceiling and counters saturate at `MAX`, drop compensation survives a missing staging entry, a retired batch cannot compensate the replacement cache, and the reported purge shapes are guarded; a reload map collected after a delete commit but before its cache-projection sync remains a documented narrow residual, and a re-entrant init rebuilds the whole projection. Round 34 makes every destructive retention/archive decision decode a candidate whose stored timestamp extents are not KNOWN, with the row slice deciding and an undecodable suspicious chunk quarantined or deferred, while the whole-chunk fast path remains only for KNOWN in-period extents; candidate selection includes unknown extents on both sides of the cutoff. The rollover rebase persists at the batch commit point (`MAX-2` is the last replaceable tail value), a generation-refused write/adoption leaves the replacement database's rebuild authoritative, post-commit syncs compare their database generation, the boot audit hydrates one suspicious payload at a time, and re-init rebuilds the interrupted-retry memo. Round 35 adds the schema-v44 retry extents (`min_retry_ts`/`max_retry_ts`/`bounds_version`) so a failed retry outside its chunk period can no longer be destroyed by a geometry-only retention/archive delete, selects out-of-period retry extents on both candidate paths, decodes a v43 chunk before deleting it and upgrades it on rewrite, installs the exact state-less repair only when the cache and durable sequences agree (waiting out an in-flight write and resuming at its settle point), stops marking a state-less re-init entry as adopted, reconciles a queued or in-transaction cache-only adoption against the post-commit snapshot taken with the deletion-epoch bump (`_post_commit_cache_stamp`), falls back to that observation for a durable hot-add whose queue-time token has no known start while a known queue-time start keeps owning the repair, and skips a no-op straddler rewrite. |
| Performance | **Closed** | `WriteBatcher` has a hard `write_batch_max_pending` capacity and the scheduler stops dispatching while saturated. Cleanup computes the stale set in Python from indexed `DISTINCT model_key` scans instead of a wide `NOT IN` under the write lock. JS import rewriting resolves the tree mtime once per request. Round 26 bounds whole-window read memory, not just rows, with a process-wide admission gate (two slots at the time), a bounded wait, and a 503. Round 27 admits by the read shape: a RAM-covered chart of either detail and a timeline-sorted history page take no admission slot, while a chart whose resolved window is not covered (either detail) and a non-timeline history page take one. The cold fold's due-group scan runs on a read snapshot outside the writer lock. Round 28 bounds a cold decode's parsed representation, not only its inflated bytes: 64,000 rows, 40,960,000 decoded bytes, and 1,500,000 stored strings, enforced by a streaming structural pre-scan before `orjson` and by the same predicates at encode time. Round 29 streams the cold fold and window decode, cutting the legal 43,200-row fold from 587,560 to 470,892 KiB and the two-chunk read from 645,424 to 446,424 KiB. Round 30 derives the history bound from the real cgroup limit at 2,928 B/record: 91 models at 512 MiB and 345 at 1024 MiB at that time, with 93/94 needing 15,027/30,495 s under stagger; round 35 adds the 71 MiB adoption term, moving the 512 MiB bound to 55 (310 at 1024) and the stagger examples to 56/57/58 at 8,400/16,200/259,200 s. Round 31 scopes both startup history loaders to the served registry (the 341-key legacy shape's peak fell from 853.8 to 364.4 MiB) and makes mmap a boot contract: a normal connection whose `PRAGMA mmap_size` reads 0 refuses to start instead of charging the 128 MiB page cache anonymously outside the admission bound. Round 32 makes the container reserve derive from the one admitted chart, shares one heavy-chunk owner across charts, over-8 MiB pages, and the fold, streams timeline pages into at most the page limit, scopes boot reconcile to served keys, refills one model at a time, adopts a hot-added model's durable state, and streams the fold encode/verify so the same-DB accepted-max + cache + fold case stays inside 512 MiB. Round 33 runs every single-model builder - timeline pages, RAM-covered charts, and admitted wide charts/history - on one shared worker whose width is `state.WINDOW_READ_CONCURRENCY` (one), so page and chart allocator arenas cannot stack and the 89 MiB chart term prices both; the async gate still answers the wide-read 503, the accepted maximum at that round was 91 non-staggered and 48 staggered models (round 35 re-prices adoption to 55 non-staggered), and the 98.7 MiB worst legal text chart stays the accepted residual against the unchanged 89 MiB reserve. Round 34 runs the hot-add adoption snapshot on that shared worker under the heavy owner, streams its benchmark/success point decode once without inserting a decoded list into the 64 MiB cache, adopts the audit/probe slots and retry memo from keyed one-model loaders, and bounds a state-less replay on the reload request with one coalesced exact repair. The cold fold's measured write-thread arena is its own `_HISTORY_MAX_FOLD_MIB` term; round 34's blanket 91-model/512 MiB claim priced fold+chart but not the legal 20k hot-add, which round 35 prices at 71 MiB and moves the accepted capacity to 55 models (310 at 1024 MiB). The text-chart residual is unchanged. |
| Measurement | **Closed** | One bucket grid (`_cell_index`) puts a record in exactly one cell on every path; the centre is the arithmetic mean and the band is observed min/max, every one of them rounded through `round_bucket_value(value, field)` → `display_value` (999.96 stays `999.9ms`, 29.95 prints `30.0`) rather than a second half-even `round`, and the cross-type overlay is bounded by the newest cell end. `display_value()` is the printed token that `tier_idx()` and `tier_continuous_score()` classify and that notification text prints, and a Node-executed parity test runs the real `displayValue` for every classified critical metric so the two cannot drift; a second executed table holds the notification and dashboard ms→s formatters together, and `fmtPrice()` is significant-digit below $1 so a nonzero price never prints `$0` and 0.999 never prints `$1.00`. The `raw_*` ITL family is the observed gap population (the noise correction ships only in `effective_*`), so the reported maximum cannot fall below the stall threshold that produced a stall. Reliability is one all-check scope from exact counts, and the modal range recomputes it from exact SQL counts when the fetch hits `history_query_limit`; the persisted trend goes through one `entry_trends()` owner, so a restart or reload cannot store a benchmark-only R. Provider score trends use the median of signed deltas (mean magnitude for reliability) with a strict majority over all valid models, and the direction and printed magnitude derive from the same rounded value (`_publish_trend_change`); a genuine reliability tie reads `stable` at the mean distance, but rounding never turns a threshold-sized signed delta into `stable`. A reasoning-only 200 remains `available` (reachable) without being a successful benchmark. Round 26 makes the reasoning failures name tokens only for a token estimate and chunks for a delta count, stores `reasoning_tokens` on the early failure, and gates `itl_reliable` on the same rounded median the tile publishes. Round 27 settles the provider-zero arbitration: the two provider spellings are read in precedence order, a `0` beside observed reasoning deltas is treated as absent so a positive sibling wins, a genuine `0` with no deltas is kept, and an absent/invalid/discarded set falls back to the local estimate (a zero estimate publishes no token count and names chunks). Round 29 pins the P99 estimator independently and covers the uptime fast path's `retry_attempt IS NULL` filter. Round 30's admission table drives every accepted boundary case through the full validator. |
| API contracts | **Closed** | The published OpenAPI 422 uses `ErrorResponse`, matching the body the server returns. Round 26 adds the `/api/metrics` 503 for a whole-window read that cannot get an admission slot, declared in OpenAPI and documented beside the row-ceiling 400, with the message owned by `state.WINDOW_READ_BUSY_ERROR`. History pages use the composite `(before, before_id)` cursor. `view=health` requires `test_type=health`. REST and WS both project trends through `ui_trends()` to the three score trends plus `since_ts`, while the full per-metric map stays internal. Documented limits, 404s, and health-history support match the handlers. Round 28 publishes the framing contract at the middleware/ASGI boundary: ambiguous CL+TE, conflicting duplicate/comma CL, and a non-single-chunked coding are a `400` before the body is parsed with `Connection: close`; identical duplicate CL is accepted at that layer; both `413` paths close; under-cap framed/chunked requests keep keep-alive; forwarded responses never carry close. The shipped httptools parser owns the same verdicts one tier lower for conflicting CL, the CL+TE pair, and every coding header except one whose final token is `chunked` (plain-text `400`); only `gzip, chunked` reaches the app's JSON `400`, and identical duplicate CL reaches the app only on h11. Round 31 requires the subscription `auth` proof in `X-Push-Auth` for both push reads, so only a `(client_id, auth)` row supplies prefs, scope, or a true validate answer; every content-less 4xx/5xx in the OpenAPI document now declares `ErrorResponse`, except the `/health` and `/livez` 503 `{"status": ...}` shape. Round 32 declares `X-Push-Auth` and the per-client-source bucket on every push operation, drops non-finite push tiers without a 500/flood, grants immutable caching only to a validated `?v=`, and defaults bare-metal `backend.main` to loopback. Round 33 makes the served custom CSS and its `?v=` resolve the same path with an mtime/ctime/size identity, forwards `UVICORN_WS_MAX_SIZE` from `python -m backend.main` with loud type/range refusals, publishes the per-client-source budget on `/api/push/validate`, documents 16-byte auth examples, and makes the composite history cursor strict for a lone `before` so same-timestamp rows stay pageable. Round 34 makes an empty or whitespace `HOST` the loopback default and validates `PORT` as 8080 when absent or an ASCII decimal `1..65535`, keys the JS rewrite/preload/`?v=` cache by path, mtime, size, and ctime, requires finite ping values and a positive pong timeout, floors `UVICORN_WS_MAX_SIZE` at the app-owned `WS_MIN_TRANSPORT_FRAME_BYTES` (40,960), and makes the preheader test own its listener and parse its slot-holding POST first. Admission is unchanged. |
| Frontend runtime | **Closed** | Push validation is tri-state: only a definitive `200 {"valid": false}` unsubscribes, and every transient/unknown outcome keeps the subscription. A modal chart survives a provider refresh (`chart._full`), removed models are pruned from client state, and `#modal-scroll` resets on open. A late Chart.js load replays every queued chart, focus survives a subtree rebuild, and a blocked IndexedDB upgrade settles instead of hanging `init()`. History uses a monotonic sequence plus a per-open generation. A superseded socket cannot write shared state. Deploy-version polling reloads on the first poll after an outage. Round 26 wires Help and the notification panel synchronously (only push is idle-deferred, with a bounded timeout and an owned init promise), lets the socket module own the backend/connection status renderer, refreshes filter options under the default filter, makes the chip signature label-based so focus survives, and retries `/api/config` for 15 s ticks until it answers. Round 27 moves ETag filing and failure accounting behind an accepted body in all six helpers, treats a 304 on a filtered registry as a logged failure, gates the config retry on the monotonic `state.configConfirmed` (neither a cached first paint nor a 304 can confirm it), keeps focus on the same status/chip key and falls back to a stable range control when a tier-schema change prunes the focused band, and repaints the card, fleet/provider counts, and an open modal for a retry result while `last_test` stays the last real benchmark. Round 28 separates reachability from refusal (`5xx`/transport only feed the breaker; `4xx` resets its streak; `408`/`425`/`429` are transient and retryable; a permanent `4xx` has no Retry), makes an explicit `last_audit_result: null` an authoritative clear while a full re-request restores both result and epoch, probes `/livez` instead of force-closing a quiet healthy socket, treats close code `4000` as a self-close, suppresses automatic pagination after a failed Load-more (Retry only; success re-arms), and generation-guards a same-model reopen so one chart-loader listener binds. Round 29 makes a newer stripped audit summary fetch its full record, paints the new tab immediately, closes only the socket its hung probe belongs to, keeps a superseded Load-more from clearing the live lock, and resets the failure streak on a successful reconnect. Round 30 refuses to publish rows under a previous sort on a tab switch, keys the audit retry by model and epoch, and preserves focus through the notification and audit repaints. Round 31 makes the deferred history slot call the one renderer (so a fast first page keeps Load more), owns the failed-sort repaint and Retry under one failure path, buffers live records across a first page in sort order, caps loaded rows at the loaded baseline with the in-flight cursor pinned, anchors a prepend to the first visible row, and extends focus keys to the provider link, audit Tool/expander, empty CTA, and toast removal. Round 32 keeps loaded page rows under a live burst, invalidates an in-flight sorted page when its column is hidden (including a cross-tab storage event), routes every storage access through one guarded accessor, anchors the mobile accordion, inserts NULL-last buffered rows, and hands focus off before Retry/CTA controls disappear. Round 33 gives page and live rows one measurement identity (a duplicate tail keeps the composite cursor), follows the server's NULL order in both directions, keeps buffered live rows across a superseded/failed page and a cross-tab hide, repaints the columns control on a cross-tab column write, keeps a rejected storage write's user choice through a session override for columns/provider/theme, generation-guards `/api/config` so a stale phase cannot overwrite or confirm a newer WS config, and applies cross-tab provider/theme writes live. Round 34 scopes `configConfirmed` to the newest `/api/config` generation, files an ETag only after the caller accepts the body (a 304 for that accepted validator re-confirms it), single-flights the 15 s recovery fetch with a bounded waiter, hands provider focus to the disclosure control across a grid/container rebuild caused by a cross-tab collapse or a WS config, and makes the ascending Time tie-break id ASC with an uncommitted live row last. |
| Design and accessibility | **Closed** | The help panel is `hidden` + `inert` while closed and carries `aria-modal` only while open, with the WAI-ARIA tabs pattern and roving tabindex. Closed accordions are inert. The modal title is phrasing-only content. Rebuildable controls carry focus keys and restore focus, notification items are real buttons in lists, selection is exposed with `aria-pressed`, and the selected pairs, chips, and banner text meet WCAG AA. Every interactive control family now has a visible `:focus-visible` indicator from one shared rule (the clipped table headers and inset tier track keep documented inset variants); the date-popover and chart-pill reduced-motion override is declared after the base animations so it wins; and the 320 px header mark keeps its 32 px square box. The toast dismiss target is 24×24. Round 26 raises the dark filter-chip glyph to the chip-text token, serves the simplified 96 px mark at DPR2 instead of the full dial (with BRAND.md stating the simplified-at-96 / full-dial-at-192 rule), matches the meta separator's 12/16 box to its text, removes the dead chart-zone label token, records the shipped 8 px section rhythm, and clears the mobile footer plus safe-area inset with the toast layer. Round 27 gives the toast tray's side edges `max(16px, inset)` and the Help side sheet its own top/right/bottom insets (its compact bottom-sheet form keeps the side and bottom insets and sets `padding-top: 0`). Round 27 also insets the full-bleed Help accordion ring inside the sheet, keeps only real tab-order controls in the focus trap (a roving `tabindex="-1"` tab is not a wrap target), and bounds the toast tray to a scrollable stack that is inset-aware vertically and horizontally (desktop below an inset-aware 70 px anchor with the bottom inset reserved, compact to half the viewport) so long toasts cannot cover the header. Round 14 adds one measured card rhythm (reserved heading/score/value slots, equal tile tracks, root-relative tile steps of 21.5rem two-up and 9rem one-up, an ellipsized oversized value), a 3:1 tier-meter track, a discoverable and active-centered tier picker, mobile modal-title clearance, a distinct dark Critical colour, and an amber partial-recovery severity. `TAGLINE` owns the social-card copy. Round 29 caps the modal panel to the padded/safe content box, gives the sheets their own insets, keeps the compact grid inside the content width, and states the mono line box once. Round 30 uses `minmax(0, ...)` tracks for the history summary, frames short pages with a `min-height:100dvh` footer, moves the active sort/day indicators to the muted token at 3:1 or better, restores the no-results fleet summary, and makes the compact h1 root-relative. Round 31 reserves the 44 px close target only on the provider group and gives the model name a two-line full-width clamp, switches compact TTFT to a zero-decimal format at 200 % text, makes dialog page chrome inert while keeping the date popover exposed, measures the skip-link offset from `--header-h`, uses a three-line compact card clamp, moves the separator to the fleet pseudo-item on a 10.5 rem header basis, declares the reduced-motion override after the transitions it cancels, names empty and failed registries in the fleet live region, clears the measured footer with the compact toast tray, and hides the schedule line in the tight header so every filter control stays reachable at 320x568/root 32 with insets. Round 32 anchors the compact toast tray above the measured footer and caps it by the measured header/footer, uses a three-line title slot until the identity fits, projects every body-level surface outside the active dialog stack, owns reduced motion in one final block, repaints the fleet summary after registry changes, wraps the compact wordmark at camel-case boundaries, and restores date-popover focus only from a non-focusable outside click. Round 33 anchors the desktop toast tray to the measured header at 640/768 with root 32, paints any wordmark in full, gives a legal long modal identity a four-line scroll disclosure, keeps the provider label readable at 200% text, promotes a second pre-existing body dialog into the inert projection, and defers `ResizeObserver` class mutations to `requestAnimationFrame` so a header resize logs no client error. Round 34 routes every dialog close through one `restoreDialogFocus` owner that releases the inert projection before focusing the opener and falls back to the exposed dialog's first control; moves the header class decision into a pre-paint `chrome-boot.js`, makes the initial measurement synchronous, serves Inter with `font-display: optional`, and resolves the fallback through `local('Liberation Sans')`; clamps only the pre-metrics no-results fleet sentence and reserves the large-text meta row; gives a compact text-only provider its measured row; and refits the modal provider title on either breakpoint crossing. |
| Security | **Closed** | Provider text reaches a stored/served error only through the `_ERROR_TEMPLATES` allowlist; unknown codes emit no tag. Favicon fetching is IP-pinned with per-hop re-validation, `Host`, and TLS `sni_hostname`. The global 500 handler re-applies the shared security-header builder. `/api/notifications` and `/api/push/validate` share the client-id lookup budget. The VAPID private key is `0600` and `data/` is `0700`. The documented CSP matches the enforced `connect-src 'self'`. Round 28 removes the CL.TE primitive at the body boundary: the CL+TE pair and conflicting duplicate/comma CL are refused before the body is parsed, a non-single-chunked coding is refused, and every rejection closes the connection. On the shipped httptools parser uvicorn refuses conflicting duplicate CL, the CL+TE pair, and every coding header except one whose final token is `chunked` itself with a plain-text `400` before the app; `gzip, chunked` reaches the app's JSON `400`. The deployment contract keeps the port loopback-published behind a header-bounding proxy so a pre-header socket is bounded outside the app. Round 29 adds the template-keyed flood guard (10,000 invalid frames -> 3 lines), the per-source push cap with IPv6 /64 bucketing and the 429 cause, SRI on the docs assets, and PII scrubbing for `AIza`/`xai-`/full Bearer tokens. Round 30 buffers an unknown-length body in one `bytearray` (the 1 MiB cap is the memory bound), applies `scrub_pii` to every logged string argument, and logs client reports at WARNING so the flood guard applies. Round 31 makes the push read proof `(client_id, auth)` in `X-Push-Auth` so a guessed id cannot mute history or keep validate true; buckets WebSocket admission by the canonical `ip_bucket` so one IPv6 /64 cannot multiply the per-source allowance; keeps an accepted server close charged through a timer-owned drain that releases at the capability-pinned 10 s transport deadline or re-arms to `WS_STALLED_CLOSE_TIMEOUT` while the close is still pending; and bounds client-error coordinates to the signed 32-bit maximum so an oversized report is a 422 with no log record. Round 32 drops non-finite push tiers, keeps a stalled server close charged to `WS_STALLED_CLOSE_TIMEOUT`, uses one constant-time proof owner for push reads/writes/trim with no secret in SQL, and validates a static `?v=` before granting immutable caching. Round 33 re-arms a late-success close from the close completion so the admission slot survives the transport window, pins the served CSS identity to the actual bytes (including an mtime-preserving replacement), bounds the runner's inbound frame through `UVICORN_WS_MAX_SIZE`, and publishes the validate per-source budget with valid 16-byte auth examples. |
| Rules | **Closed, size debt frozen** | Round 26 closes the parsed-YAML `uses:` bypass (flow style and composite actions), pins the ruff/compileall CI steps, rejects a `backend/` subpackage in the structure gate, asserts the Synbad symbol instead of skipping, and makes the release-version parser NUL-record safe. Invalid `audits.yaml` fails fast instead of silently disabling auditing. `higher_is_better` is a required boolean. `CARD_BUCKETS` has one owner (`state.CARD_BUCKETS`), and provider-metadata fetches spend `http_connect_timeout` through one helper. Ad-hoc `split("::")` call sites now use `parse_model_key()`, and the test-only `isRangeLoading()` export and duplicate `api.js` import are gone. The chart-view vocabulary has one owner (`state.CHART_VIEWS`), history sort keys have one owner (`db.sort_keys()`), FastAPI is the only numeric query parser, `providers_needing_fetch()` has no code-side default, and the WebSocket keepalive is owned by the Dockerfile `ENV`. Document validation lives in the pure `config_validation.py` (the 337-line function in `config.py` is gone). Existing size debt is measured and frozen by `scripts/tests/test_structure.py`; growth requires the explicit generator re-pin (`scripts/util/pin_structure.py --write`) in the same change, recorded in the diff and reviewed, and the allowlist remains the frozen measurement. The ratchet also covers shipped JavaScript file size at the same 900-line production cap (production Python functions stay at 80, and JavaScript function length is not measured). Round 28 names the benchmark stagger floor (`STAGGER_SECONDS_PER_MODEL`) and tier minimum (`MIN_TIER_COUNT`) once in `config_validation.py`, and the docs/config contracts now derive every changed example and reference figure from its owner (cold ceilings/string budget, decoded-row estimate, request-options split, provider required/optional sets, lifespan task set, rate-limit keys, reader exceptions, API framing contract, and release step lists). The round-32 growth is re-pinned mechanically through `pin_structure.py --write`, with the generated allowlist reviewed in the same change. Round 33 names one shared model-read worker (`state.WINDOW_READ_CONCURRENCY`), one period-aware timestamp-bound contract (`coldstore.bound_state`/`unknown_bound_sql`, with the boot audit as a reporter), one `/api/config` request-generation owner, and one pure `history-rows.js` row algebra owner; the round-33 growth is re-pinned the same way. Round 34 names one dialog close/focus owner (`restoreDialogFocus`), one pre-paint header decision (`chrome-boot.js`), one JS tree identity for the rewrite/`?v=` caches, one decoded-extent destructive-decision owner (`_chunk_bounds_provable`), one fold VmHWM term (`_HISTORY_MAX_FOLD_MIB`), and one container-derived model limit (`history_model_limit()`), and re-pins the reviewed round-34 growth through `pin_structure.py --write`. |
| Delivery and docs | **Closed, 1 exception by decision** | Dependencies resolve through `requirements.lock` with hashed installs, and the Docker bases are digest-pinned with a checksum-verified Node tarball. The scale-test utility resolves the repository root. Deployment health/restart wording, backend module counts, the complete suite table, and the utility index match the tree, including the six round-10 suites and `scripts/util/restore_database.py`. Core dumps are ignored and CODEOWNERS names real owners. Round 14 records the image as the deployment unit (the checkout is not executed), adds the v1.2.0/v42 handoff with its verified pre-v42 backup and rollback pair, and documents the one `state.join_endpoint` owner for provider paths. Round 28 pins the release and lock jobs' whole ordered seven lock-step and eight release-step lists (action refs, exact runs, `with`/`env` keys). AGENTS.md stays untracked by explicit policy (below). Round 29 names the ruff/pytest config explicitly, bounds the config preflight, preserves duplicate runtime-lock entries, and fixes the build-rollback image reference. Round 30 updates the pinned release step list for the new compute step, derives the v1.2.7 upgrade notes, and states the cgroup-derived admission bound; the updater saves the last-good config, preflights the rollback target, and backs off a failed build target, the release job moves Latest only for a default-branch descendant of the previous release, and the workflow releases only the current default-branch lineage (`--since` is a manual CLI recovery). Round 31 binds the last-good config snapshot to the running image id, makes the installer run the updater's one `--check-tools` list, records the v1.2.6 history start with a cumulative v1.2.7 section, scopes older-than-latest releases to the CLI in both documents, and corrects the 93-model remedy, the decoded-cache formula, the schema-42 rollback pair, and the ancestry wording. The docs/release set is green and the suite table gains the eleven round-31 modules (including 10 snapshot-identity and 4 updater-tooling tests). Round 32 corrects the suite table/tool list and source-bucket/importer/upgrade contracts, adds the v1.2.8 notes, pins every rendered module and the 25-minute CI budget, and records the workflow/release and updater/preflight deploy tests. Round 33 adds the six prevention-suite rows, lists `history-rows.js` in the 27-module frontend package, corrects the scripts-index `!` rule and the app example's per-source/max-size wording, refreshes the tracked chart residual and delivery attribution, makes the rendered inventory recursive and the collectreport proof real, and updates the current 236 workflow/release and 169 updater/preflight deploy tests (the eleven new workflow tests are the job-timeout/budget gates; the six new rendered-inventory/release-registry tests are in `test_release_upgrade_notes.py`). Round 34 arms the compose-tag guard before pull/build so a trappable signal at completion restores the previous reference, distinguishes an inspect failure from a missing RepoDigests identity, recovers a `.tmp.*` snapshot staging directory only with its identity, bounds the scale generator's actual first-row offset before creating the database, refuses an oversized fleet through the deployment's one model bound before materialising it, and traps/sweeps the installer's unit temp without following symlinks. The docs gates derive the 27 ES modules + 1 classic script frontend composition and graph, the cold-tier `coltypes`/`security` edges, the advisory-bound boot wording, the qualified breaking-`!` rule, and the workflow/render-inventory attribution from their owners; the rendered inventory is transitive through `conftest.py` and imported helper modules and now lives in `_release_inventory.py` with `test_release_inventory.py`, and the round-34 rendered suites are in the release registry. |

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
  in-process `TestClient`, and Node fixtures, so the gate needs no API keys or production
  database. It needs no network once the shared tiktoken cache is warm
  (`$XDG_CACHE_HOME/modelwatcher/tiktoken`, else `~/.cache/modelwatcher/tiktoken`;
  `TIKTOKEN_CACHE_DIR` overrides); the published image pre-seeds `/opt/tiktoken` at
  build time and never fetches at runtime, while a cold, air-gapped first run uses the
  documented chunk-count fallback and logs one remedy.

## Verification gate

Run from the repository root. Every command exits non-zero on failure.

```bash
set -euo pipefail

# Python: the shipped runtime set, then the tools, then prove parity
python3 -m pip install --require-hashes -r requirements.lock
python3 -m pip install -r requirements-dev.txt
python3 scripts/util/check_runtime_lock.py

# Python: lint, byte-compile, import graph, full deterministic suite
python3 -m ruff check --config pyproject.toml backend scripts
python3 -m compileall -q backend
python3 scripts/util/_check_imports.py
npm run build:css
python3 scripts/util/check_built_css.py frontend/tailwind.min.css
MW_RELEASE=1 python3 -m pytest scripts/tests/ -c pyproject.toml --confcutdir scripts/tests -q -p no:warnings   # includes the size ratchet (test_structure.py)

# Frontend: syntax and the chart regression fixture
for f in frontend/js/*.js frontend/js/vendor/*.js frontend/sw.js; do node --check "$f"; done
node scripts/tests/test_chart_normalization.mjs

# Generated assets and patch hygiene (the brand gate regenerates and compares pixels)
python3 scripts/util/check_brand_assets.py
python3 scripts/util/scale_test_db.py --help
git diff --check
```

The explicit `-c pyproject.toml --confcutdir scripts/tests` and `--config pyproject.toml` flags are the documented local mirror of CI's required commands: `pyproject.toml` is the one config owner, and a competing `ruff.toml`/`pytest.ini`/`pytest.toml` or repository-root `conftest.py` cannot change the gate.

The size ratchet is generated, not hand-copied. `scripts/util/pin_structure.py`
owns the measurement, and the generated `FILE_ALLOWLIST`/`FUNCTION_ALLOWLIST`
in `scripts/tests/test_structure.py` is the ledger: `--check` proves every
pinned measurement equals the tree, and `--write` re-pins both allowlists after
a reviewed change (the final integration runs it once the round-9 tree
settles). Counts are deliberately not restated here — they live only in that
generated ledger, so this record cannot drift — and a change that makes any
allowed entry larger fails the gate.

The round-8 gates are part of that suite rather than separate commands:
`test_db_wal_replacement.py` (a replaced WAL/SHM pair heals instead of answering
one 200 and N-1 500s), `test_db_performance.py` (startup reconcile and the R
split stay O(models)/indexed; page-size convergence and the 4-column index serve
their queries), `test_head_contract.py` (HEAD/GET parity at the ASGI boundary and
the sorted `Allow` union), `test_routes_compression.py` (eager stripped gzip,
lazy full gzip, one identity ETag/`Vary`), `test_routes_cache_publication.py`
(locked cache publication), `test_config_archived_retention.py` (the archived
bound and its validation), `test_config_validation.py` (provider-name grammar
before mutation), `test_score_config_reload.py` (a color-threshold or score-weight
edit refreshes cached and persisted R/trends through a real `reload_config()`),
`test_api_docs_contract.py` (every 400 cause published),
`test_trend_contract.py` and `test_vocabulary_contracts.py` (owner-derived
measurement/vocabulary contracts), `test_release_tooling.py`, `test_next_version.py`, and
`test_deploy_update.py` (lock-first CI, action pins, the CI -> image -> release
pipeline and its version rule, and the host updater with a fake `docker`), `test_result_validation.py` (provider result
fields normalized before storage), `test_trust_boundaries.py` and
`test_resource_boundaries.py` (external text/bodies/pixels/log sinks), and the
brand/`test_brand_assets.py` pixel regeneration gate.

The round-9 gates join the same suite: `test_db_durability_round9.py` (WAL
checkpoint completeness, one recovery attempt, boot shape, retention's newest
slots, `until=0`), `test_api_transport_round9.py` (static conditional GET,
cursor 400 coverage, empty `type=`, JS 404 body), `test_round9_measurement.py`
(score-move rounding, health rate precision, saved-range preservation),
`test_streaming_bounds.py` (per-event SSE cap, split CRLF, deep provider JSON),
`test_wire_failure_classification.py` (wire vs local protocol failures),
`test_webhook_log_redaction.py` (origin-only webhook logs), and
`test_model_info.py` (metadata failure funnel: one origin-only WARNING per
request, no traceback, original exception propagated).

The documentation-specific subset is useful while editing docs:

```bash
python3 -m pytest -c pyproject.toml --confcutdir scripts/tests \
  scripts/tests/test_docs_contract.py \
  scripts/tests/test_api_docs_contract.py \
  scripts/tests/test_docs_config_contract.py \
  scripts/tests/test_docs_symbols.py \
  scripts/tests/test_docs_validation_owner.py \
  scripts/tests/test_toc_anchors.py \
  scripts/tests/test_tooling_docs_contract.py \
  scripts/tests/test_repo_hygiene.py \
  scripts/tests/test_brand_assets.py \
  scripts/tests/test_workflow_pipelines.py \
  -q -p no:warnings
```

CI runs the same gates in `.github/workflows/ci.yml`: the Python job (hashed lock
install, runtime-parity check, ruff, byte-compile, import graph, pytest in
`MW_RELEASE=1` mode with the built CSS), the dependency-lock job (regenerate
against the committed pins, diff for reproducibility, then a hashed `pip
download`), the frontend job (ES-module syntax,
harness `--help`, Tailwind build, `check_built_css.py`), and the Docker job
(build and smoke-run). A successful `main` run then triggers the publish
workflow, whose release job re-verifies that exact commit's CI and creates the
version tag at the commit it built after the image is pushed, so a release
cannot bypass the gate - not even from a manual dispatch. A deployment is not
ready to ship until those jobs are green for the exact commit.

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

These are known, non-blocking items from the audits that remain after rounds 5, 6, and 7, and the later follow-ups through round 34. They are tracked here so they are not
silently rediscovered as new findings.

| Item | Domain | Why it is not release-blocking |
|------|--------|-------------------------------|
| Several production modules and functions exceed the repository's own size limits. `scripts/tests/test_structure.py` records each existing violation in an exact allowlist and fails on any growth or new violation. | Rules | Structural debt with no observed behavior defect, now frozen rather than unbounded. Splitting a module is a refactor to schedule deliberately; the ratchet prevents new debt and makes each removal visible. |
| `AGENTS.md` is deliberately untracked (`.gitignore` comment plus `test_repo_hygiene.py`). It contains local host paths and the private-remote procedure, and the GitHub mirror is public. | Delivery | Accepted by decision; `docs/ARCHITECTURE.md` carries the public architecture contract. |
| The documented staging instance can be down (502), so harness commands that target it are not always runnable. | Delivery | Environment availability, not a code defect; the deterministic suite needs no network once the shared tiktoken cache is warm, and the published image pre-seeds it so it never fetches at runtime. |
| A manual archive (`archived: true` in `models.yaml`) for a model that is running a test is deferred: `db.archive_models()` excludes busy keys and persists nothing for them, so the archive takes effect at the next config reload rather than mid-test. | Persistence | Deliberate: archiving mid-test would prune rows before that test's result lands and leave the trailing failure permanently unpruned. The directive stays in the file, so the next reload re-applies it. |
| The deployed Tailwind bundle can be older than the source until an operator rebuilds it. `routes.built_css()` logs one stale-bundle warning per `(artifact mtime, newest source mtime)` pair, `scripts/util/check_built_css.py` fails on missing classes or a banner/lock mismatch (including `--url` against the served file), and `test_css_release.py` skips only in a developer checkout: `MW_RELEASE=1` (CI and the verification gate) fails when no artifact exists. | Delivery | The artifact is a release input, not source; the gate makes the mismatch visible instead of serving it silently. The warning is evaluated at request time and deduplicated per mtime pair rather than by a background timer, so a stale bundle is first reported when a client next requests it. A rebuild is the documented operator action. |
| `stats.CELL_SNAP` is the one owner of the bucket-grid tolerance, but the grid is implemented twice: `stats._cell_index()` in Python and `db._SQL_CELL` in SQL. | Measurement | One constant and RAM==SQL equality tests pin the behavior; a second owner of the formula is a design cost, not a known mismatch. |
| A provider/HuggingFace metadata document above `MAX_METADATA_BODY_BYTES` (2 MB) is rejected in parser mode, so that model keeps no provider metadata rather than parsing a silently truncated document. | External bounds | Deliberate fail-closed bound; metadata is optional and the model still tests and charts. |
| `withPreservedFocus()` restores the first node matching the captured `data-focus-key` if a rebuild creates duplicates. | Frontend | Every current key is unique within the dialog; the helper falls back silently rather than throwing when the node is gone. |
| A saved chart **custom** absolute range is revalidated through the named-preset rule at open, so it resolves to the smallest eligible named range and that key is persisted. The history table's custom pair is preserved verbatim. | Frontend | The chart needs a window with plottable resolution; the custom dates were already an absolute pair the user can re-enter, and the resolved key is truthful about what is shown. |
| `metrics.archived_retention_days: null` (the shipped default) keeps archived rows forever, so an archived model's All-time chart still scales with its total rows. A deployment that wants a bound sets a positive day count; the pruning is linear in the number of rows past the cutoff. | Performance | Round 7's contract was "archiving preserves history"; the key makes the trade-off explicit and hot-reloadable instead of forcing one policy. Without a configured bound the cost is the documented cost of keeping history, and the archived-retention gate covers the pruning path. |
| `state.RESPONSE_CACHE_LOCK` is one process-wide lock shared by the `/api/metrics`, `/api/providers`, and `/api/model-info` publication paths (and by `invalidate_cache()`). | Performance | The critical sections are short field/flag updates (plus a snapshot copy); one lock is what guarantees an invalidation can never be overwritten by a superseded publish. Per-cache locks would be a second correctness surface for no measured gain, and the worst case is a brief publication serialization across endpoints. |
| HEAD runs the same handler as GET: it builds or serves the cached body (a static file is read server-side), applies the same rate limits, and then drops the content frames. | API contract | This is the only way for status and every header to match GET, which RFC 9110 requires. The shim is outside `ServerErrorMiddleware`, so even a 500 answers HEAD correctly, and the GET work was already performed for the GET a HEAD mirrors. |
| The deploy updater's image mode identifies a release by `docker image inspect --format '{{index .RepoDigests 0}}'`. A compose service without `image:` (or a local-only tag with no `RepoDigests`) is refused rather than deployed, so a build-only host must stay in `--mode build`. | Delivery | A digest is the registry-backed identity that actually changes on a publish; a local tag has no stable identity to compare against the marker. The refusal names the compose file and service before anything is stopped. |
| The updater registers every temp file with one EXIT trap, and INT/TERM run the same cleanup, so its mode-600 `.preflight.*` and `.rollback.compose.*` overrides are removed on those paths; SIGKILL or the OOM killer cannot be trapped, so such a file can remain in `.git`. | Deploy | Hygiene only: every `mktemp` name is fresh and only the exact marker/failed-record paths are read, so a stranded file is never consumed. Its content repeats the image reference already in the compose file and carries no provider keys. |
| `metrics.cold_chunk_period_seconds` is fixed for the process lifetime: startup refuses a store with a different period (the timestamp-bound audit reports advisory values without refusing), and a hot reload refuses any change to the running period. | Durability | The chunk geometry is part of the durable identity, like a schema version, and a read-then-apply reload guard would race a first fold already in flight. The period check runs before migrations so a refused boot leaves the schema ledger untouched; timestamp bounds are advisory, so a readable out-of-period chunk boots and is decoded against its period while the destructive prune decodes an advisory extent and still refuses an undecodable suspicious chunk. Changing the period deliberately means an empty or rebuilt cold tier and a restart; a silent mixed-period store would refuse or duplicate rows. The live store is uniform 86400 s. |
| Starting with a lower live cold cap than the largest stored chunk's `row_count` is accepted (the database is not open when config loads). Reads stay exact through each chunk's stored `decode_row_cap`; a new comparable period folds only after the cap is raised, and the refusal is visible in `cold_db.cold_fold_refusals()`. | Durability | Reads cannot corrupt or lose data, and the hot-reload path refuses the reduction outright. Refusing boot on a legal stored value would require a DB read before the DB exists; the operator sees the fold refusal and raises the cap. |
| A query-bearing provider `api_url` cannot be audited by SynBad: its CLI appends its own paths and has no query channel, so the audit is skipped with one provider-named warning instead of running against a malformed route. | Delivery | Streaming, probes, and model-info all preserve the query; the audit is the one external runner without a query contract. Skipping is truthful; the model still tests and charts. |
| A chunk pruned before a stray raw row of the same period is folded is recreated by the fold and removed on the next cleanup pass (or kept while `retention_days: null`). | Durability | No data is lost and the rows stay readable; the prune is deferred by at most one cleanup interval, and a null retention bound intentionally keeps it. The merge order fix lets that fold succeed instead of backing off forever. |
| `fmtMsCompactPlain()` keeps its two-decimal cap on the scale surfaces that own it (chart axis ticks and their tier-threshold labels), while the measurement surfaces — tooltip mean and min–max band (`fmtLatency`), tiles (`fmtTTFT`), and the modal raw rows (`_fmtMs`) — print the latency family's 0.1 ms value. | Measurement | A scale tick is not a measurement, so two decimals remove the axis noise; a tooltip is, so 4996 prints `4.996s` rather than the 5000 ms `5.00s` string and 999.96 stays `999.9ms`. The tier colour, the printed value, and the parity tests read the same number on every measurement surface. |
| A card value far beyond the measured fleet maxima is ellipsized inside its 80 px track; the full number stays in the tile's accessible description. | Frontend | The shared card rhythm is the requirement, and the full value is not lost to assistive technology. The measured maxima fit without clipping. |
| The documented nginx edge rejects a request carrying two `If-None-Match` field lines with 400 before it is proxied, and its response adds a second `Vary` token beside the app's. The app's own comparison combines every field line as RFC 9110 requires. | Transport | The app contract is correct and is the one the test suite pins. A client offering several tags should send one comma-separated field line, which both the app and nginx accept, and a cache should read `Vary` as a comma-separated set. Documented in `docs/API.md` rather than worked around in the server, which cannot see or fix a proxy's request parsing. |
| The action-pin contract verifies shape, not upstream: every `uses:` value must be a 40-hex SHA with a version comment, but the gate cannot prove that SHA still names the same upstream commit. | CI | SHA pinning already removes tag-movement risk. A committed manifest was rejected because it duplicates every `uses:` line and still cannot verify the remote; the only correct upstream audit is a scheduled `git ls-remote` job, which is not worth the surface today. The dependency updater keeps the pins and comments current. |
| `state.MAX_WINDOW_ROWS` counts the rows in a chart/history window before decode, so a window cut at its edge over-counts because a cut chunk contributes all of its rows (at most its boundary chunks), and a multi-year, always-health-checked model will eventually reach the ceiling and have Max refused. A timeline history page instead uses the direction-aware page budget and can decode up to one boundary chunk beyond its row limit, which is bounded but is not the 250,000-row gate. | Performance | This is the intended DoS/latency bound, not a measurement defect: a narrower range or a timeline-sorted page stays available, and a normal read under the cap is byte-identical to the recorded matrix. The alternative, a third mandatory `app.yaml` key, would repeat the v1.2.x rollback hazard for an operator-uncalibratable constant. |
| When every model is archived, `/health` now answers 503 because readiness counts live models only. | Operations | Archived models are retained history, not live capacity, so 503 is the truthful answer; the container `HEALTHCHECK` probes `/livez` (process liveness), so an orchestrator does not restart a serving process. A live model restores 200, and the archive-map publishers refresh the count immediately. |
| Whole-window admission is per process and ends at handler return: a cancelled holder releases while its `asyncio.to_thread` worker cannot be stopped, and a slow client's already-serialized body is sent outside the slot. | Performance | The alternative (holding the slot until a non-cancellable thread ends) deadlocks the cancellation path; the body is far smaller than the ~71 MB build state the slot bounds, and the deployment is one process. One shared worker is the shipped round-33 width; a future per-build memory increase requires re-measuring `state.WINDOW_READ_CONCURRENCY`. Multiple replicas would multiply effective concurrency by replica count. |
| A fold that holds `db.cold_cap_lock` past `state.COLD_CAP_LOCK_TIMEOUT_SECONDS` (60 s) makes the watcher skip its cap guard for one save, with one WARNING. | Durability | The alternative is blocking the config watcher indefinitely on a long fold. A skipped save is the same exposure the pre-round code had on every save; the next save re-runs the guard, and a cap reduction still cannot pass while the lock is available. |
| An already-open modal does not rebuild its named range pills or server-labelled history headers when `/api/config` arrives; reopening the modal or reloading the page applies them. | Frontend | The modal's own data is correct; only the label/pill vocabulary is stale until the next open. Rebuilding an open dialog on config would re-fetch the chart and history and risk a focus/scroll jump for a rare mid-session config change. |
| A read already inside `sqlite3.connect` when another process removes the database path during `close()` is outside the close lock. | Persistence | The tested guarantee is the reachable one: a read that starts after `close()` cannot recreate the file, and `close()` drains checked-out readers. Removing the path during the connect window is an external racing operation, not a lifecycle path the process owns. |
| The archive announcement is filtered against the live archive map, but one message can still cross the commit/announcement boundary. | Durability | The durable state and the page's archive projection are corrected by the same filter and the next payload; the WebSocket message is a notification, not the state owner, and the window is one message per archive batch. |
| A failed `write_rollback_record` in the image updater exits 2 without restoring a compose tag it had already rewritten. | Deploy | The candidate image has already passed preflight and the marker is unchanged, so the next tick re-evaluates the same target. The record is mode 600 and written through a temp file; the refusal path is the documented one, and the operator sees the exit status and error text. |
| `window._disablePush` (the successful-init path) wraps subscription refresh, `sub.unsubscribe()`, and the DELETE in one `try`: if the browser unsubscribe throws, the server row is not deleted and the `setLocal(false)` tail is skipped. The failed-init fallback (`_teardownPushWithoutInit()`) is not used because `_disablePush` exists. | Frontend | The subscription is removed by delivery failure (410/404/403/401) or the retention purge, and the master switch still rolls back if the handler rejects. The no-init shape - the round-26 finding - is covered by the fallback. Moving the DELETE and the local reset into `finally` is a follow-up, not a truth gap in the covered path. |
| The push-specific sub-toggle calls `window._disablePush?.()` without the master-off fallback. | Frontend | On a fresh page `wasActive` is false unless init succeeded, so turning the push toggle off cannot reach the undefined-teardown shape; only a failed init that had already set `_pushSub` could. The master switch (the notification kill switch) always falls back. |
| `_teardownPushWithoutInit()` sets `state._notifyLocal = false` in memory but does not persist it; a reload can restore the tab-only flag. | Frontend | The push row is deleted and `mw_push_opt_out` is set, so no push is delivered; the settings row may briefly describe the browser as tab-only until the next init. Cosmetic, and the master state remains off. |
| A legacy cold chunk whose actual `row_count` exceeds `state.MAX_DECODE_ROWS` (64,000) cannot be decoded: migration v42 refuses the backfill before recording the version. A chunk whose stored string count exceeds `state.MAX_DECODE_STRINGS` (1,500,000) is refused at decode, not by migration: v42 records its row promise, then an already-migrated store quarantines the chunk on tolerant reads and boot still starts. | Durability | The decoder's absolute container budget cannot be raised per chunk without risking the 512 MB deployment. The remedy is explicit and operator-owned: export and rebuild the cold tier, restore the pre-upgrade database pair, or remove the offending chunk. An intact chunk at or below the ceiling (including one written under a larger historical cap) stays readable through its stored `decode_row_cap`. |
| The absolute byte ceiling (`state.MAX_DECODE_BYTES`, 40,960,000) can refuse a period that is legal by row count when its stored text is heavy (one 40 MB trace string is legal by width). | Durability | The fold refuses the period with `ColdEncodingError`, its rows stay raw, and `cold_db.cold_fold_refusals()` shows the group; history and charts still serve those raw rows. This is the intended trade-off: storing the payload would produce a chunk every read refuses. The remedies are named in the error (lower the fold cap/retries, shorten the period, or reduce stored text). |
| The cold decode cap is an absolute container budget, not a promise that every row count below 64,000 decodes. A text-dense 64k-row chunk can still approach the container limit; the string budget and byte ceiling, not the row count alone, are the effective bounds. | Performance | The decoded-cache charge (2 KiB base + 28 B per column + 49 B per string + string bytes + twice the payload) accounts for the per-row dict and its distinct Python strings, while the three decode ceilings bound the decoded document itself; a realistic shipped period (at most 20k rows, ~10 text columns) stays far inside them. A configured period whose measured payload exceeds a ceiling surfaces as a fold refusal, never as a stored unreadable chunk. |
| Legal near-cap headroom (P2, not P1): the worst legal production-width 53-column cold chunk (64,000 rows, 20 text x 19 chars, 25 three-digit ints, 39,597,785 raw bytes, 1,472,056 strings) decodes at **468,032 KiB (457.1 MiB)**; a forged 52-column variant peaks **472,700 KiB (461.6 MiB)**. Both are under the 512M container but above the 450 MiB review line (by 7,232 / 11,900 KiB = 7.1 / 11.6 MiB). The required vectors are 274,880 KiB (40 MB trace), 231,932 KiB (13.6M-string bomb), 186,644/221,784 KiB (wide text refused), and 294,460 KiB (64k numeric). | Performance (P2) | The 1,500,000-string cap admits this shape by design; no legal vector reached the container. Every number is a fresh child's `os.wait4()` rusage maxrss, not tracemalloc or an in-process delta, with a **155,676 KiB** control that imports the same boot module and initialises the same SQLite database. The same 20k x 53 full-field shape's decoded-cache charge is ~81 MiB, so the 64 MB default evicts it rather than retaining it. If the deployment budget tightens, lower `cold_fold_max_rows`/`MAX_DECODE_STRINGS` or use the export/rebuild path; a per-chunk override is not offered. |
| Real `SQLITE_NOMEM` is mapped by CPython's `sqlite3` to `MemoryError` without a `sqlite_errorcode`, so the code-7 arm of `storage.database_boot_error()` is table-tested rather than reproduced; real `SQLITE_FULL` and `RLIMIT_FSIZE` write exhaustion are exercised. | Persistence | Every real path tested (FULL, IOERR) gets the non-destructive resource message, and `MemoryError` bypasses the classifier without advising removal. The sample table documents the intended mapping; the destructive text remains reachable only for malformed/unknown images. |
| The release gate's `RESOLVED_SHA` input and the one allowed `GITHUB_ENV` line are not themselves step-pinned (the gate command, dispositions, env and full release/lock step lists are). | CI | A reviewed workflow edit that changes the resolve command is a deliberate release-tooling change, not a silent green-skip: the release still needs a successful CI run for the commit it names, and the full step list rejects insertion/reorder. The residual is defense-in-depth, recorded rather than implied. |
| `api.js` keeps one bounded `_refusals` message slot and one `_refusalSeq` counter per `(kind, model)` with no eviction, and `probeLiveness()` has no timeout (a hung `/livez` leaves `_staleProbePending` set). | Frontend | The maps are keyed by the registry (models are added/removed with the registry) and carry one short string each, so growth is registry-bounded, not result-bounded. A hung liveness probe suppresses further probes rather than force-closing a possibly healthy socket; the next successful fetch/WS message clears the state. |
| A legal 20,000-row text chunk charts at **~98.7 MiB** against the **89 MiB** chart reserve (`config_validation._HISTORY_MAX_CHART_MIB`), so the admission arithmetic leaves ~9.7 MiB of that legal shape unpriced. This is the known accepted residual of the single-chart term in v1.2.8; the reserve is unchanged, and the measured terms still fit the 512 MiB container. The 512 MiB accepted maximum is 55 models (55 x 720 x 2,928 B/record + the 400 MiB baseline/chart/adopt/cache reserve = 510.58 MiB); the 56-model arithmetic is 512.59 MiB and is refused. | Performance | The owner test measures the shipped 288-row-per-chunk daily shape (23.5 MiB), not a byte-cap-sized text chunk. v1.2.8 accepts the ~9.7 MiB gap rather than changing admission; the pre-fix report was P3. |
| A server-closed WebSocket holds its admission slot through a timer-owned drain; a close still parked at the 10 s transport deadline keeps the slot to `WS_STALLED_CLOSE_TIMEOUT` (180 s), and a zero-window peer can outlive even that bound. | Security | The alternative was charging nothing while uvicorn keeps the accepted socket resident (~31 KB each, 320 sockets measured under churn). The 10 s value is pinned to the shipped sans-io `close_timeout`; 180 s is longer than the shipped 30 s ping interval plus 90 s pong timeout and only applies when `close()` never reached the wire. A normal client disconnect releases in 0.00 s, and shutdown closes the port after two drains. The cap bounds admitted slots, not guaranteed live socket memory. |
| A forced redeploy of the **same** image whose post-deploy config capture failed can restore the previous still-loadable document for that image: the identity file proves the image, not the deploy generation. | Deploy | The rollback starts the same image and restores an older config, so there is no outage or failed start. A per-deploy generation or config-content digest in the marker and snapshot would detect it; recorded as residual rather than adding another deploy identity in this release. |
| At 320x568 with a 32 px root and 44 px insets the compact header still consumes 225 px, so the first model card starts below the footer at scroll 0 even though every filter control is above it. | Design | The round-31 requirement was filter reachability and a header budget at or below 45 % of the viewport; the measured fix cut the header from 323 to 225 px and the first card is reachable by scrolling. A card-first layout is a separate design change, split from this release. |

Everything else in the audited domains has a landed fix and a gate entry. Any future
finding should be added to the relevant domain's record, fixed at its owner, and
covered by a prevention test before this table is updated.
