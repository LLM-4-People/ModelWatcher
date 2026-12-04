# Upgrade notes

**History start:** v1.2.6. This file first shipped with v1.2.7, so it declares
its start point rather than claiming a section for every historical release;
every section from v1.2.6 onward is present, newest first, and the newest
section is the untagged next release. The v1.2.7 section is cumulative for
readers upgrading from v1.2.5 or earlier, so a deployment that skipped releases
still sees every required key, schema migration, and rollback pair.

`scripts/util/next_version.py` renders the section for the computed tag into
every GitHub release body, and the release job fails when the section is
missing or empty. A release with no upgrade impact must say so explicitly ("No
upgrade action required."). Name every new required `config/app.yaml` key and
every changed admission bound; the contract tests derive the required-key set
from `backend.config_validation` rather than a hand-maintained list.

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
  (`websocket.max_connections_per_ip`, 32 by default) now buckets IPv6 at /64,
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
  to the rollback target; a stale or unbound snapshot is never trusted, and a
  later failed start preflights the target against the live document before
  stopping instead. A snapshot written by a pre-v1.2.7 updater has no identity
  file: the first new-target tick adopts it only if the rollback target loads
  it, otherwise it preflights the live document and may refuse while the service
  is still up. On a first update with no snapshot, the updater preflights the
  rollback target before stopping and refuses the update with the service still
  running (with the save/restore instruction) unless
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
