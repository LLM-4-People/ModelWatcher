# Upgrade notes

**History start:** v1.2.6. This file first shipped with v1.2.7, so it declares
its start point rather than claiming a section for every historical release;
every section from v1.2.6 onward is present, newest first, and the newest
section is the untagged next release. The newest section is cumulative for
readers upgrading from v1.2.5 or earlier, so a deployment that skipped releases
still sees every required key, schema migration, and rollback pair.

`scripts/util/next_version.py` renders the section for the computed tag into
every GitHub release body, and the release job fails when the section is
missing or empty. A release with no upgrade impact must say so explicitly ("No
upgrade action required."). Name every new required `config/app.yaml` key and
every changed admission bound; the contract tests derive the required-key set
from `backend.config_validation` rather than a hand-maintained list.

## v1.2.11

Round 35 audits v1.2.10 in eight scopes and closes the confirmed findings,
including the independent rechecks' escalation of the destructive failed-retry
delete to P1. There are **no new required config keys** and one additive schema
migration, **v44 (`cold_retry_bounds`)**; the runtime lock is unchanged. This
section is cumulative for readers upgrading from v1.2.5 or earlier:
`notifications.push.max_per_source` remains the newest required key, and a
rollback below v1.2.4 still needs the pre-v43 schema-42 database pair.

### Fixes

- **Retry extents gate every destructive cold delete.** A failed retry outside
  its chunk's stored period had no metadata bound: `min_ts`/`max_ts` cover
  final rows and `max_success_ts` covers successful rows. Retention could
  therefore delete a whole chunk holding a retry newer than its cutoff, and the
  archive prune could delete one older than the last success, with no raw copy.
  Schema v44 adds nullable `min_retry_ts`/`max_retry_ts` and
  `bounds_version INTEGER NOT NULL DEFAULT 0`; the encoder, merge, and trim
  record the retry extents and advertise version 1. A v43 chunk stays at 0 and
  is decoded before a geometry-only delete; its first rewrite upgrades it.
  Retention and the archive prune also select a chunk whose retry extent lies
  outside its stored period, so the pass that owns that timestamp considers it.
- **The exact state-less repair owns the first write.** The repair now reads
  `model_state.write_seq` in the same pinned snapshot as the streamed rollup,
  and installs only when the cache sequence equals that durable value. A write
  that staged but has not committed is waited out (200 x 10 ms passes), then
  the rollup is re-read, so a commit is included and a rollback leaves the
  exact counters. A genuinely newer committed write keeps its status, outage
  start, and uptime while the counters stay exact. The write's own settle point
  (direct success/failure and the batcher commit) re-arms a repair that
  exhausted the wait; the entry keeps a visible `write in flight` reason. There
  is no counter `max()` and no provisional delta.
- **A re-init no longer marks a state-less entry as adopted.** `_write_seq` is
  installed only when a `model_state` row exists or the replacement is empty,
  so the first write after a re-entrant init adopts the retained rows and the
  old start instead of persisting lifetime counters starting at 1.
- **A no-op straddler pass is not rewritten.** When a retention/archive decode
  removes no row, the chunk is left in place instead of re-encoded, verified,
  and replaced; the decode still proves the payload and the decoded cache is
  not invalidated on every cleanup pass.
- **Deploy updater.** The updater owns the image refresh: the explicit pull now
  uses `docker compose pull --policy always`, so a service-level
  `pull_policy: never`/`build` cannot silently skip an update, and every `up`
  passes `--pull never` while the one-run preflight/rollback overrides pin
  `pull_policy: never`. A `pull_policy: always` can no longer re-pull the
  failed candidate or a local rollback tag during a start, and a rollback now
  verifies the recreated container's image id before reporting success. A
  post-pull inspect failure exits 1 (operational failure), not 2. The
  last-good snapshot writes its identity while staging is still writable,
  records the intended final directory mode in it, and applies the live mode
  last; startup recovery adopts a `.tmp` staging directory only when that
  recorded mode matches, so a read-only live config still captures and a
  SIGKILL cannot leave a 0700 staging directory adopted over a 0755 live
  config. `git_logged` reuses one parent-registered stderr temp so a SIGTERM
  during `git fetch` cannot leave the credential URL in `/tmp`.
- **Scale generator.** The app template is validated by the deployment
  preflight's owner before the generator consumes `testing`/`metrics`, so a
  malformed template is a one-line `parser.error` (exit 2) instead of a
  traceback; the exact 100-year span bound now prices the emitted timestamp
  jitter; and an absurd fleet is refused before formatting an integer above
  Python's digit limit.
- **Installer.** The stale-unit sweep matches only the installer's atomic-write
  grammar, so operator `.bak`/`.dpkg-old`/copy files, directories, and
  symlinks survive; the cron staging directory is PID-scoped, swept when its
  installer is gone, and removed by the normal `--uninstall` path as well as
  the signal traps.
- **Snapshot compatibility.** A stale snapshot is never trusted, and an
  unbound pre-v1.2.7 snapshot is adopted only when the rollback target loads
  it. A failed rollback restores the last-good compose tag in image and build
  mode, so a later manual `up` cannot start the refused candidate.

### Upgrade notes

- **No new required config keys.** The v1.2.6 key set is unchanged
  (`notifications.push.max_per_source` is still the newest required key).
- **Schema v44 is additive.** The first v1.2.11 start adds the two nullable
  retry extents and a `bounds_version` column defaulting to 0, and decodes no
  payload, so the start is not proportional to the cold store. Existing chunks
  are decoded only when a destructive decision is about to include them, and a
  rewrite records the retry extents.
- **Capacity is re-priced.** The admission owner now reserves the measured
  71 MiB hot-add adoption transient; the legal cap at 512 MiB with the
  shipped 720-record window and the contract's 64 MiB decoded cache becomes
  **55 models** (310 at 1024 MiB), down from 91. A configuration with 56-91
  models is refused at 512 MiB; reduce the model count or raise the memory
  limit (lowering `cold_cache_mb` also lowers the reserve). This is a
  deliberate correctness fix: the old cap measured 569.8 MiB at the legal
  fold + 250k chart + 20k hot-add worst case, so it could OOM-kill the
  container. This **supersedes the v1.2.10/round-34 statement that the
  91-model / 512 MiB capacity was unchanged**: that conclusion priced the
  fold+chart guard but not the legal 20,000-row hot-add. With stagger enabled,
  56 models need `benchmark.interval >= 8,400` (cap 715, the stagger floor),
  57 need `>= 16,200` (cap 703), and 58 need `>= 259,200` (cap 691, the
  health-only floor); 59 is impossible at 512 MiB.
- **Rollback.** v1.2.11 -> v1.2.10 is a **database-pair rollback, not an
  image-only swap**: v1.2.10 supports schema 43 and refuses the v44 ledger at
  boot (`database schema v44 is newer than this build supports (v43)`). Restore
  the pre-upgrade database pair together with the v1.2.10 image. The last-good
  config snapshot binding is unchanged: a stale snapshot is never trusted, and
  an unbound pre-v1.2.7 snapshot is adopted only when the rollback target loads
  it. A trappable signal after a pull or build restores the captured compose
  reference, and a failed post-pull inspect restores the previous image
  instead of leaving the pulled candidate. Rolling back below v1.2.4 still
  needs the pre-v43 schema-42 pair and the matching config.
- **No manual action required for the image swap itself.** A v1.2.10 ->
  v1.2.11 image swap needs no new key; take the pre-upgrade database pair
  before the first v1.2.11 start if a rollback to v1.2.10 may be needed, and
  apply the capacity change above.

### Residual

The failed-retry reader omission remains for the accepted out-of-period merge
shape: a windowed history query whose window excludes the stored period, or the
any-slot scan, can still omit that retry row (all-time history serves it). The
destructive retention/archive consequence is closed. A legacy `bounds_version
0` chunk with an out-of-period retry is decoded before it can be deleted, which
is the one-time cost of not backfilling every chunk at boot; a legacy chunk
whose stored period never makes it a retention/archive candidate can still keep
such a retry past its nominal cutoff because its NULL retry extents are "not
recorded", not proof (retained data, not loss, and closing that needs a boot
decode of every legacy chunk). A retry row with a NULL or unusable `ts_epoch`
is outside every bound and any rewrite drops it, the pre-existing payload-trust
boundary. The exact repair is still live-entry state until the next result
write persists it, unchanged from v1.2.10. There is no new required config key
and the runtime lock is unchanged.

## v1.2.10

Round 34 audits v1.2.9 in eight scopes and closes **55 findings: 1 P1, 6 P2,
36 P3, and 12 P4**, including the adjacent defects the independent rechecks
confirmed. There are **no new required config keys** and **no schema
migration** (schema stays 43); the runtime lock is unchanged. This section is
cumulative for readers upgrading from v1.2.5 or earlier:
`notifications.push.max_per_source` remains the newest required key, and a
rollback below v1.2.4 still needs the pre-v43 schema-42 database pair.

### Fixes

- **Durability and retention.** Retention and the archive prune no longer
  delete a whole cold chunk from stored period geometry alone. A chunk whose
  timestamp extents are not KNOWN is decoded one chunk at a time and its row
  slice decides; an undecodable suspicious chunk stays quarantined on the
  retention path and defers that model's archive prune instead of being
  destroyed. Candidate selection includes unknown extents on both sides of a
  cutoff, so an advisory period can neither hide expired rows nor preserve a
  pruned tail; the healthy whole-chunk fast path remains only for KNOWN
  in-period extents. Windowed ranges, retry-inclusive history, and the
  last-success slot decode an advisory extent instead of treating the stored
  period as a row bound, and the any-slot floor scans to the chunk period end
  so a newer interrupted retry is not hidden by an older final. The rollover
  rebase commits with the surviving batch, so a dropped advancing row cannot
  leave the survivor losing the CAS; `MAX-2` is the last replaceable tail
  value; a generation-refused write or adoption leaves the replacement
  database's in-place rebuild authoritative while a same-generation failure
  still rolls back; post-commit prune/retention syncs compare the generation
  they began under; the boot audit hydrates suspicious payloads one at a time;
  and a re-entrant init rebuilds the interrupted-retry memo.
- **Resources.** A hot add adopts its durable benchmark/health/success,
  audit/probe, and retry slots through keyed one-model reads on the shared
  model-read worker under the heavy owner. Its point decode streams once (the
  success slot shares the pass), never inserts a decoded list into the 64 MiB
  cache, and an over-limit list cannot flush the warm cache. A state-less
  model's lifetime replay is bounded on the reload request and followed by one
  coalesced exact streaming repair. The cold fold's measured VmHWM transient
  now has its own `_HISTORY_MAX_FOLD_MIB` term; the documented 91-model/512 MiB
  capacity is unchanged and is held by the same-database runtime guard.
  **Superseded in v1.2.11:** the legal 20k hot-add transient was not priced;
  the 512 MiB capacity is 55 models (310 at 1024 MiB). See the v1.2.11
  upgrade notes.
- **HTTP and WebSocket.** An empty or whitespace-only `HOST` resolves to the
  loopback default, while explicit `0.0.0.0`/`::` and the container's
  `${HOST:-0.0.0.0}` entrypoint stay valid. `PORT` is either absent (8080) or
  an ASCII decimal port in `1..65535`, with empty, whitespace, non-numeric,
  out-of-range, and `0` refused before uvicorn. One JS tree identity (path,
  mtime, size, ctime) keys the rewrite, preload, and `?v=` caches, so an
  mtime+size-preserving replacement serves the new bytes at the new immutable
  URL and a child change invalidates its parent. Ping interval and timeout must
  be finite, the pong timeout positive, and `0` interval remains the documented
  keepalive disable; the `UVICORN_WS_MAX_SIZE` floor is
  `WS_MIN_TRANSPORT_FRAME_BYTES` (40,960). The preheader test owns its listener
  (`--fd`/`pass_fds`) and makes the slot-holding POST the first parsed request
  with `Expect: 100-continue`, removing the free-port cross-talk and the prior
  request's ASGI `finally` race.
- **Frontend.** Config confirmation is scoped to the newest request
  generation: a newer WS request start disarms the old confirmation, and only
  its accepted body (or a 304 for the validator that body filed) re-arms it.
  An ETag is filed only after the caller accepts the body, so a
  generation-rejected config cannot poison the next conditional GET. The 15 s
  recovery fetch is single-flight with a bounded waiter instead of superseding
  its own slow request every tick. Focus is handed off across the provider grid
  and registry-container rebuilds, including a cross-tab collapse and a WS
  `config_updated`; an ascending Time sort orders equal timestamps by id ASC
  with a live row last, matching the server.
- **Design and accessibility.** One `restoreDialogFocus` owner releases a
  dialog's inert projection before restoring its opener, verifies that focus
  landed, and falls back to the exposed dialog's first control when a lower
  sheet still owns the page; Help, the compact notification sheet, the date
  popover, and the model modal use it. A parser-blocking `chrome-boot.js` adds
  the large-text/tight header classes from the root size and breakpoint before
  the body parses, the module's initial measurement is synchronous, fonts use
  `font-display: optional` with a preloaded Inter woff2, and the declared
  fallback resolves through `local('Arial'), local('Liberation Sans')`. The
  pre-metrics no-results fleet sentence is clamped while its full text and
  accessible name stay, the large-text meta row is reserved, a compact
  text-only provider gets its measured full row below the close band, and the
  modal provider title refits on either breakpoint crossing.
- **Deploy and scale.** The compose-tag guard is armed before `pull`/`build`,
  so a trappable signal at command completion restores the captured previous
  reference; a failed command clears it. A failed post-pull `docker image
  inspect` is reported as an inspect failure and restores the previous image
  instead of being misdiagnosed as "no RepoDigests". Startup recovery scans
  `.tmp.*` snapshot staging directories with the same validation as `.old.*`;
  a staging copy is adopted only with its identity, and partial or superseded
  copies are removed without following symlinks. The scale generator validates
  the actual first-row offset (including the one-row floor) against the
  loader's `MAX_DAYS` before creating the database, and refuses an oversized
  fleet through the deployment's one container-derived model owner before
  materialising the O(models) document. The installer traps its unit temp
  (including the `mktemp` completion window with a PID-scoped prefix) and
  sweeps a stale temp on install and `--uninstall` without following symlinks;
  the build-refusal manual-up paragraph now matches the restored reference.
- **Documentation and test gates.** The DEVELOPMENT module count and frontend
  graph, ARCHITECTURE's cold-tier `coltypes`/`security` edges, DEPLOYMENT's
  advisory cold-bound wording, the qualified bare-`!` rule, and the
  workflow/render-inventory attribution are corrected and gated. The
  release-required rendered inventory is transitive through `conftest.py`
  fixtures and imported helper modules, including a helper whose module body
  `importorskip`s Playwright; the round-34 ResizeObserver case and the rendered
  S4/S5 suites are registered so a browser-less release skip fails. The
  round-34 prevention suites are in the suite table, and the structure ratchet
  is re-pinned for the reviewed code growth.

### Upgrade notes

- **No new required config keys.** The v1.2.6 key set is unchanged
  (`notifications.push.max_per_source` is still the newest required key).
- **Schema and runtime lock unchanged.** v1.2.10 adds no migration; a
  schema-42 store still migrates to 43 on the first v1.2.4+ start.
- **Capacity unchanged.** Admission is still 91 non-staggered models at the
  512 MiB container (48 with the shipped stagger interval). The worst legal
  20k-row text chart remains the accepted ~98.7 MiB residual against the
  unchanged 89 MiB chart reserve; the fold's new measured term is a runtime
  guard, not an admission cut.
- **Advisory cold extents are decoded before a destructive decision.** An
  operator who relied on retention or the archive prune deleting a whole chunk
  from its stored period should expect the chunk to be decoded when its
  timestamp extents are advisory; an undecodable suspicious chunk is
  quarantined (retention) or defers that model's prune. A healthy in-period
  chunk with KNOWN extents still deletes by identity.
- **Deploy rollback.** The last-good config snapshot binding is unchanged: a
  stale snapshot is never trusted, and an unbound pre-v1.2.7 snapshot is
  adopted only when the rollback target loads it. A trappable signal after a
  pull or build restores the captured compose reference, and a failed post-pull
  inspect restores the previous image instead of leaving the pulled candidate.
- **Rollback.** v1.2.10 -> v1.2.9/v1.2.8/v1.2.7/v1.2.6 is image-only: all are
  schema 43 and accept `notifications.push.max_per_source`. Rolling back to
  v1.2.5 or v1.2.4 also needs the saved pre-edit `app.yaml`, because those
  builds reject that key. Rolling back to v1.2.3 or v1.2.2 needs the pre-v43
  schema-42 database pair restored with the image and the matching config. The
  registry publishes no version-tag image; pin the release digest.
- **Bare metal and proxy.** `python3 -m backend.main` still binds loopback by
  default; an empty `HOST` now means that default instead of every interface.
  A bad `PORT` exits with a named error before uvicorn. The reverse proxy
  remains mandatory for non-loopback exposure.
- **No manual action required.** No key, migration, or capacity change is
  needed for a v1.2.9 -> v1.2.10 image swap.

### Residual

A failed retry whose timestamp lies outside its chunk's stored period has no
metadata bound: `max_ts` covers final rows and `max_success_ts` covers
successful retries, so retry-inclusive history and the any-slot can omit that
row. It is a pre-existing limitation, not introduced by v1.2.10. The round-35
recheck proved that it was also **destructive** in v1.2.10, not only a reader
omission: retention could delete the whole chunk while it held a failed retry
newer than the cutoff, and the archive prune could delete one older than the
last success, with no raw copy. v1.2.11 closes that consequence with the schema
v44 retry extents and decodes a v43 chunk before a geometry-only delete. v1.2.10
itself added no required key and no migration; schema 43 and the runtime lock
were unchanged.

## v1.2.9

Round 33 audits v1.2.8 in eight scopes and closes **51 findings: 1 P1, 12 P2,
30 P3, and 8 P4**, including nine adjacent defects found by the independent
rechecks. There are **no new required config keys** and **no schema migration**
(schema stays 43); the runtime lock is unchanged. This section is cumulative for
readers upgrading from v1.2.5 or earlier: `notifications.push.max_per_source`
remains the newest required key, and a rollback below v1.2.4 still needs the
pre-v43 schema-42 database pair.

### Fixes

- **Read execution.** Every single-model builder - a timeline history page, a
  RAM-covered chart, and a wide chart/history - runs on one shared worker whose
  width is `state.WINDOW_READ_CONCURRENCY` (one). Page and chart allocator
  arenas can no longer stack beyond the 89 MiB chart term, while the async gate
  still answers the wide-read 503. A lone `before` cursor is strict like SQL so
  same-timestamp rows remain pageable; a re-created model adopts every
  last-result slot; the streamed decoder enforces the outer-object/rows-array
  grammar; the straddler rewrite takes the shared heavy owner; and the
  decoded-byte estimate is clamped to the absolute decode cap.
- **Cold metadata.** Stored `min_ts`/`max_ts`/`max_success_ts` are period-aware
  advisory metadata: a readable out-of-period or period-change merge boots and
  is served by decoding against the chunk period, the boot audit decodes at most
  eight suspicious chunks and never refuses a readable store, and an
  undecodable payload stays on the tolerant quarantine path. The destructive
  archive prune still fails closed on any non-KNOWN success bound. The write
  sequence rebases before the unorderable ceiling and lifetime counters
  saturate at `MAX`; drop compensation survives a missing staging entry, a
  retired batch cannot compensate the replacement cache, the reported
  trend/archive purge shapes are guarded, and a re-entrant init rebuilds the
  whole projection. A reload map collected after a purge commit but before its
  cache-projection sync remains a narrow documented residual (`QUALITY.md`).
- **WebSocket and CSS identity.** A close that succeeds after parking re-arms
  its drain from the close completion, so the admission slot is held through
  the transport window. The served custom stylesheet and its `?v=` resolve the
  same path, and the version identity includes ctime and size so an
  mtime-preserving bundle replacement cannot keep an immutable URL.
  `python3 -m backend.main` forwards `UVICORN_WS_MAX_SIZE` together with the
  two ping names and fails loudly on an invalid transport value.
- **Frontend history and storage.** Page and live rows share one measurement
  identity, so a duplicate tail keeps the composite cursor; NULL rows follow
  the server order in both directions; buffered live rows survive a
  superseded/failed page and a cross-tab hide; a cross-tab column write
  repaints the columns control; a rejected storage write keeps the user's
  choice through a session override for columns, provider, or theme; and
  `/api/config` request generations prevent a stale phase from overwriting or
  confirming a newer WebSocket config.
- **Design and accessibility.** The desktop toast tray is anchored to the
  measured header instead of a fixed offset, any wordmark paints in full, a
  legal long modal identity gets a four-line scroll disclosure, the provider
  label keeps a readable width at 200 % text, a second pre-existing body dialog
  joins the inert projection, and `ResizeObserver` class mutations are deferred
  to `requestAnimationFrame` so a header resize logs no client error.
- **Deploy and release tooling.** A successful build rollback restores the
  current (possibly renamed) compose reference, and the already-deployed fast
  path recovers a SIGKILL snapshot aside. The scale generator refuses a
  history that overflows `datetime` or the loader span before writing anything,
  a bumped tag outside the 18-digit grammar is refused instead of emitted, and
  a trappable signal after a pull/build restores the last-good compose
  reference without discarding a container.
- **Documentation and test gates.** The suite table carries no hand counts, the
  scale isolation test tolerates a legal pre-existing `data/`, the scripts
  index qualifies `!` only in a conventional header, the tracked chart residual
  and delivery attribution are current, and `config/app.yaml.example` says per
  client source (IPv4 or IPv6 /64) and names the WS frame ceiling. The
  release-required rendered inventory is import-based and recursive, the
  collectreport hook is proved by a real collection skip, one timeout table
  pins every CI job, and the re-entrant-init reset test covers the row-adoption
  branch.

### Upgrade notes

- **No new required config keys.** The v1.2.6 key set is unchanged
  (`notifications.push.max_per_source` is still the newest required key).
- **Schema and runtime lock unchanged.** v1.2.9 adds no migration; a schema-42
  store still migrates to 43 on the first v1.2.4+ start.
- **Capacity unchanged.** Admission is still 91 non-staggered models at the
  512 MiB container (48 with the shipped stagger interval); the worst legal
  20k-row text chart remains the accepted ~98.7 MiB residual against the
  unchanged 89 MiB reserve.
- **Advisory cold bounds.** An operator who relied on boot refusing
  out-of-period timestamp metadata should know it now boots and serves readable
  data; readers decode against the chunk period. A period change, row-count
  mismatch, or malformed chunk/id geometry still refuses, and the destructive
  archive prune still fails closed on a non-KNOWN success bound.
- **Deploy rollback.** The last-good config snapshot binding is unchanged: a
  stale snapshot is never trusted, and an unbound pre-v1.2.7 snapshot is
  adopted only when the rollback target loads it. A successful build rollback
  now restores the current compose reference, and a trappable signal after a
  pull/build restores it without discarding the container.
- **Bare metal and proxy.** `python3 -m backend.main` still binds
  `127.0.0.1`; the reverse proxy remains mandatory for non-loopback exposure,
  and the runner now forwards the image's inbound WS frame ceiling when
  `UVICORN_WS_MAX_SIZE` is set.
- **No manual action required.** No key, migration, or capacity change is
  needed for a v1.2.8 -> v1.2.9 image swap.

## v1.2.8

Round 32 closes the durability, resource, security, frontend, design, deploy,
and release-gate gaps found against v1.2.7. There are **no new required config
keys** and **no schema migration** (schema stays 43); the runtime lock is
unchanged. v1.2.4-v1.2.7 -> v1.2.8 is an image swap; from v1.2.5/v1.2.4 the
pre-update `app.yaml` without `notifications.push.max_per_source` is still
needed for a rollback, and a rollback below v1.2.4 still needs the pre-v43
schema-42 database pair.

### Fixes

- Cold metadata is one three-state contract (absent / known / unusable):
  poisoned `min_ts`/`max_ts`/`max_success_ts` can no longer hide a readable
  chunk from charts/ranges, hide the last-success slot, or make the archive
  prune delete newer successes; the data-start scan ignores the retained `0`
  sentinel and refuses no longer on a TEXT raw timestamp.
- Drop compensation and shutdown are durable: overlapping dropped rows cannot
  leave a lifetime-counter increment, a dropped first record keeps the
  surviving start, the final batcher flush is retried, and extreme/numeric-TEXT
  `model_state` integers are repaired before they can wedge every write.
- A refused future-schema boot leaves a pre-existing WAL/SHM pair byte
  untouched, and reload analysis can no longer resurrect a purged trend map.
- Heavy chunk reads are admitted: chart, timeline page, and cold-fold work
  share one gate, a page streams instead of materialising a whole chunk, and
  boot reconcile only decodes served keys while preserving retained state.
  Hot refill reads one model at a time and a hot-added model adopts its durable
  history/status before publication.
- WebSocket admission holds a stalled server-close slot past the 10 s drain to
  the explicit `WS_STALLED_CLOSE_TIMEOUT`; a successful close holds its slot
  through the 10 s transport window measured from when the close frame is
  actually queued. The 10 s drain is a conservative timer, not a
  transport-death proof.
- Non-finite push tiers are dropped (200, no ERROR traceback), the served
  OpenAPI declares `X-Push-Auth` on both push reads and says "per client
  source" on all five affected operations, and push write proofs (including
  the trim path) use the shared constant-time comparator.
- A bogus static `?v=` no longer earns a one-year immutable cache; the static
  handler validates it against the content version. Bare-metal `backend.main`
  defaults to loopback; the reverse proxy remains mandatory.
- Frontend history keeps loaded page rows under a live burst, invalidates an
  in-flight sorted page when the sorted column is hidden (including a
  cross-tab storage event), uses one guarded storage accessor, anchors the
  mobile accordion, inserts buffered live rows under the NULL-last sort, and
  hands focus off before removing Retry/CTA controls.
- Compact design fixes: the toast tray consumes the measured header/footer,
  the modal identity uses its actual slot (3 lines until it fits), the inert
  projection covers all body-level chrome, reduced motion owns the filter
  chevrons, the fleet summary repaints after a registry change, the compact
  wordmark survives horizontal insets, and the date popover restores focus on
  a non-focusable outside click.
- Deploy/release: snapshot modes mirror the live mount (so uid 1000 can read
  it), the rename window restores the aside on SIGTERM and cleans `.old.*`,
  image ids are canonicalized (including the real bare-64 compose output), a
  failed rollback restores the last-good compose tag in image and build mode,
  the scale generator refuses unbounded `--months` before writing and honors
  `--data-dir` without creating `<repo>/data`, and `next_version` classifies
  `!` only in a conventional header, accepts CommonMark ATX release headings,
  and treats an oversized tag component as a one-line refusal.
- Test/CI gates: startup loader wiring and the five-loader scope are pinned,
  every rendered frontend module is release-required, the snapshot identity
  ownership chown is tested, the python job timeout is pinned at 25 minutes,
  and the docs-subset command uses the reviewed pytest config pair.

### Upgrade notes

- **No new required config keys.** The v1.2.6 key set is unchanged
  (`notifications.push.max_per_source` is still the newest required key).
- **Schema and runtime lock unchanged.** v1.2.8 adds no migration; a schema-42
  store still migrates to 43 on the first v1.2.4+ start.
- **mmap remains a boot requirement.** A normal writer boot still refuses when
  `PRAGMA mmap_size` reads 0; there is no config switch.
- **Deploy rollback.** The last-good config snapshot remains bound to the
  running image id; a stale snapshot is never trusted; an unbound pre-v1.2.7
  snapshot is adopted only when the rollback target loads it. A failed
  rollback now restores the last-good compose tag in image and build mode, so
  a manual `docker compose up` cannot start the failed candidate.
- **WebSocket drain.** A server-closed socket whose `close()` is still pending
  is held to `WS_STALLED_CLOSE_TIMEOUT` (180 s) rather than released at 10 s;
  a close that succeeds after parking re-arms the normal 10 s window from the
  completion, so its slot is not released while the transport still owns the
  buffer. This is a conservative admission bound, not proof that the
  transport died.
- **Push clients.** The shipped frontend already sends `X-Push-Auth`; a custom
  client that sends only `client_id` still receives unscoped history and
  `{"valid": false}`.
- **Bare metal.** `python3 -m backend.main` now binds `127.0.0.1`; expose it
  only behind the documented reverse proxy.

## v1.2.7

- **Upgrading from v1.2.5 or earlier.** v1.2.6 requires
  `notifications.push.max_per_source` (a positive integer; the example uses
  `3`), and a v1.2.5 config without it is refused at startup and by the deploy
  preflight. v1.2.4 added schema v43 (`cold_encoding_v2`, marker-only: it adds
  no DDL and rewrites no row, because every payload names its own encoding
  version). The first v1.2.4-or-later start migrates a schema-42 store to 43
  automatically; take a fresh pre-v43 schema-42 pair before that start if
  you may roll back below v1.2.4, because a v1.2.3 build refuses the v43 ledger
  at boot and needs that pair restored with the image.
- **No new required config keys since v1.2.6.** The `config/app.yaml.example`
  key set is unchanged from v1.2.6.
- **mmap is now a boot requirement.** The history admission bound prices
  SQLite's 128 MiB page cache as file-backed. v1.2.7 reads back
  `PRAGMA mmap_size` and refuses to start when it is 0 instead of silently
  charging that cache as anonymous memory; read-only and reduced-pressure
  connections still warn. A data directory on a filesystem or SQLite build
  without mmap must be moved or served by v1.2.6; there is no config switch.
- **Startup loads only the served registry.** The recent-history loaders
  intersect persisted keys with the live `models.yaml` registry, so rows
  retained for removed models are never loaded into memory. A 91-model registry
  holding 341 keys measured 853.8 MiB peak before the fix and 364.4 MiB after
  (anonymous delta 434.5 to 111.3 MiB); startup is correspondingly shorter.
  Removed models stay out of the UI, and their durable rows remain subject to
  the normal retention bounds.
- **Push reads require the subscription proof.** `/api/notifications` and
  `/api/push/validate` now accept the subscription `auth` in `X-Push-Auth`; only
  a matching `(client_id, auth)` row supplies prefs, history scope, or
  `{"valid": true}`. The bundled frontend already sends the header. A custom
  client that polls with `client_id` alone now receives unfiltered, unscoped
  history and `{"valid": false}` rather than electing an unproven row; update
  it to store the subscription auth and send the header.
- **WebSocket admission is per source.** The per-source allowance
  (`websocket.max_connections_per_ip`, required; the example uses 32) now
  buckets IPv6 at /64,
  so addresses in one /64 share it instead of each getting a fresh allowance.
  A server-closed socket also stays charged through the transport drain (up to
  the pinned 10 s close timeout) before its slot is
  released; a client that completes the close early does not shorten that
  window. An over-cap peer is refused before `accept()` and sees an `HTTP 403`
  handshake failure with an immediate EOF; an accepted refusal (a forbidden
  origin, or an admission refusal while a slot is free) still closes with
  `4403`.
- **Container-bound derivation.** The history admission bound now follows the
  process's real cgroup memory limit instead of a fixed code constant. The
  shipped compose `deploy.resources.limits.memory: 512M` is the fallback when no
  finite limit is visible, and raising that compose limit raises the admitted
  model count. The worst-shape constant is re-measured in UTF-8 bytes: the
  stored `error`/`request_id` budgets are 512/256 **bytes** (a four-byte
  character can no longer buy four times the budget), and the worst legal
  record measures 2,922.6 B/record in a fresh child, rounded up to the
  2,928 B/record owner (was 2,864). At the shipped
  example that lowers the 512 MiB container bound from 93 to 91 models; the
  128 MB operator budget alone still admits 121, and a 1024 MiB container
  raises the 720-record-cap container bound to 345 (where the budget binds at
  121).
- **Admission numbers at the shipped example** (2-day history, 720-record cap,
  128 MB budget, 64 MB cold cache, 512 MiB container): with
  `testing.benchmark.interval: 7200` and `stagger: true`, the full validator
  admits at most **48** models; 49 is refused by the stagger floor (150 s per
  model), which binds before the history/container bound. With `stagger: false`
  the same document admits at most **91** models; 92 is refused by the
  container-derived bound. A 100-model registry is still refused. A
  `stagger: true` fleet of 93 needs a longer benchmark interval (15,027 s at the
  shipped 300 s health interval, where the cap falls to 704); 94 needs
  30,495 s (cap 697). **Superseded in v1.2.11:** the admission owner now prices
  the legal 71 MiB hot-add adoption transient, so the 512 MiB bound is 55
  models (310 at 1024 MiB) and the stagger mapping is 56/57/58 at
  8,400/16,200/259,200 s; a 56-91-model v1.2.10 configuration is refused at
  512 MiB and must reduce the model count or raise the memory limit.
- **Deploy and rollback safety.** The updater saves the last-good mounted config
  after a successful deploy and binds that snapshot to the local image id that
  was running. A snapshot is used for an automatic rollback only when it belongs
  to the rollback target; a stale snapshot is never trusted; an unbound
  pre-v1.2.7 snapshot is adopted only when the rollback target loads it, and a
  later failed start preflights the target against the live document before
  stopping instead. An unbound snapshot has no identity file: the first
  new-target tick applies that rule; otherwise it preflights the live document
  and may refuse while the service is still up. On a first update with no
  snapshot, the updater preflights the rollback target before stopping and
  refuses the update with the service still running (with the save/restore
  instruction) unless
  `MW_ALLOW_UNRECOVERABLE_ROLLBACK=1` explicitly accepts an unrestorable
  failure. Build mode now backs off a failed target after a successful rollback
  instead of bouncing the healthy service on every timer tick.
- **Release tooling.** A target that shares no lineage with any release tag is
  refused; the CLI will not mint a version from the unrelated highest tag.
  A stable release target must be reachable from the default branch; a commit on
  another branch is refused rather than minting a stable version (and taking the
  Latest badge) for unmerged code. The release workflow releases only the
  current default-branch lineage: an older-than-latest target is refused by
  `next_version.py`, and `--since <ancestor>` is a manual CLI recovery, not a
  workflow input. The supported forward path is to merge the commit onto the
  default branch. On the CLI, the `--since` baseline must be an ancestor and
  the minted tag must not already exist.

## v1.2.6

- **New required key:** `notifications.push.max_per_source` is required (a
  positive integer; the example uses `3`). A v1.2.5 config without it is refused
  at startup and by the deploy preflight. Add the key before upgrading.
- **Tighter admission:** the history check now applies the lower of the memory
  budget and the container bound. At the shipped example (2-day history,
  720-record cap, 64 MB cold cache, 512 MiB container),
  `benchmark.interval: 7200` with `stagger: true` admits at most **48** models
  (the stagger check binds first). With `stagger: false`, the same 720/64 MB
  config admits at most **93** models; 94 is refused by the container bound. A
  100-model config that v1.2.5 accepted is refused by v1.2.6.
- **Rollback:** v1.2.2 and v1.2.5 reject `notifications.push.max_per_source` as
  an unknown key. Save a copy of the pre-update `config/app.yaml` before
  upgrading; restoring that file is required for an image rollback below
  v1.2.6. Rolling back below v1.2.4 also requires the pre-v43 schema-42
  pair taken before the v1.2.4 recreate; a v43 pair restored under
  v1.2.3 is refused at boot.
