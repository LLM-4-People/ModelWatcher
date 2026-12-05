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
  30,495 s (cap 697).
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
