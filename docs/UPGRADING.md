# Upgrade notes

One section per released version, newest first. `scripts/util/next_version.py`
renders the section for the computed tag into every GitHub release body, and the
release job fails when the section is missing or empty. A release with no
upgrade impact must say so explicitly ("No upgrade action required."). Name
every new required `config/app.yaml` key and every changed admission bound; the
contract tests derive the required-key set from `backend.config_validation`
rather than a hand-maintained list.

## v1.2.7

- **No new required config keys.** The `config/app.yaml.example` key set is
  unchanged from v1.2.6.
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
  after a successful deploy and uses that snapshot for an automatic rollback, so
  an older image is not refused by a document edited for the new release. On a
  first update with no snapshot, the updater preflights the rollback target
  before stopping and refuses the update with the service still running (with
  the save/restore instruction) unless `MW_ALLOW_UNRECOVERABLE_ROLLBACK=1`
  explicitly accepts an unrestorable failure. Build mode now backs off a failed
  target after a successful rollback instead of bouncing the healthy service on
  every timer tick.
- **Release tooling.** A target that shares no lineage with any release tag is
  refused; the CLI will not mint a version from the unrelated highest tag.
  Release from the default branch, or name an ancestor with `--since
  <ancestor>`. A release of an older commit is refused unless its baseline is
  named explicitly with an ancestor `--since` tag and the minted tag does not
  already exist. A stable release target must be reachable from the default
  branch; a commit on another branch is refused rather than minting a stable
  version (and taking the Latest badge) for unmerged code.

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
  v1.2.6. Rolling back below v1.2.4 also requires the pre-upgrade database pair
  (schema v43).
