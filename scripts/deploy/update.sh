#!/usr/bin/env bash
# Zero-touch ModelWatcher update.
#
#   MW_MODE=build  fast-forward the checkout, build the image, then recreate
#                  the service. The deployed identity is the git commit.
#   MW_MODE=image  pull the compose service's published image and recreate the
#                  service only when its digest changed. No git command runs:
#                  the deployed identity is the image digest, so an image-only
#                  deployment needs neither git nor registry credentials for a
#                  public package. MW_BRANCH must be '-' in this mode.
#
# Both modes stop with a 60 s grace (the lifespan drains the write batcher and
# closes SQLite, checkpointing the WAL), wait for `up --wait`, then check an
# optional health URL. A failed start or health check restores the previous
# image when one is available: build mode retags a tag reference, image mode
# restores by image id, including for a digest-pinned compose reference. The
# marker is written only after success.
#
# Both modes validate the deployment's mounted config with the candidate image
# (scripts/deploy/check_config.py) after building or pulling and before the
# stop, so a release the new image would refuse at startup cannot take the
# service down. The checker is candidate code with no deadline of its own, so
# it runs under MW_CONFIG_CHECK_TIMEOUT (default 60 s, hard-killed 10 s later):
# a hung checker is a refusal like any other, never a lock held forever while
# every timer tick reports "already running" and exits 0. A refused preflight
# leaves the container and marker untouched, records nothing, and exits 1; when
# the pull moved a tag reference, the tag is put back on the running image so a
# later manual `up` cannot start the refused candidate. The rollback target is
# preflighted the same way before it is retagged or recreated, so an unbootable
# previous image is refused while the failure is already being reported instead
# of after another doomed start.
#
# A failed start in build mode recreates the snapshot through a one-run compose
# override pinned to the snapshot tag, not through the newly fast-forwarded
# compose file's `image:` reference: a release may rename that reference, and
# the retag alone would then start the candidate while the log claimed success.
#
# Both modes record a failed target beside the marker
# (`.git/modelwatcher-update.deployed.failed`, the marker path plus `.failed`)
# with the attempt count and the epoch before which it must not be retried.
# While the target is unchanged, the backoff has not expired, and the service is
# actually up (and healthy when a health URL is configured), a tick logs the
# backoff and exits 0 without stopping or starting the service; a changed
# target, a stopped/unhealthy service, or MW_FORCE=1 retries immediately. The
# record is removed after a successful deploy. In build mode the target is the
# commit, and a failed build before any stop records nothing (so it retries as
# before).
#
# After every successful deploy the updater saves the mounted config documents
# as the last-good snapshot, bound to the running image's local id in an
# `identity` file inside the snapshot directory. An automatic rollback is
# preflighted against and recreated with that snapshot only when it belongs to
# the rollback target, so an older image is not refused by a document the
# operator edited for the new release; the live document is never modified. A
# snapshot that is unbound or bound to another image is not usable: the rollback
# target is preflighted against the live document before the stop instead. A
# failed capture invalidates the previous snapshot, so it is never advertised as
# last-good for an image it did not produce. On a first update with no usable
# snapshot the rollback target is preflighted against the live document before
# the stop, and a refusal leaves the service running with the save/restore
# instruction. MW_ALLOW_UNRECOVERABLE_ROLLBACK=1 is the explicit opt-in for an
# update whose rollback target cannot load the document.
#
# Driven by scripts/deploy/install.sh. Every value below has one owner: the
# caller's environment (or the default in this file). No host-specific paths.
#
# Exit codes: 0 = up to date, deployed, deliberately waiting (CI pending, a
# concurrent tick, or a failed-target backoff); 1 = refused/failed (the previous
# image is restored where possible); 2 = usage/configuration error.
set -euo pipefail

# Every temporary file this script creates is registered here as soon as mktemp
# creates it, so one EXIT trap removes it on every path. SIGINT/SIGTERM clean the
# same registry and then exit with the conventional 128+signal status instead of
# resuming the tick: a signal during the config preflight (a `docker compose run`
# that can take seconds) used to leave its mode-600 override in .git forever.
# SIGKILL cannot be trapped and can still leave a file behind.
temp_files=()

# Set when this tick has moved the compose service reference (pull or build)
# and no explicit refusal/success path has put it back yet. The signal/EXIT
# cleanup owns the last-resort restore, so an interrupted tick cannot leave a
# manual `up` pointed at an unvalidated candidate.
compose_tag_moved=0

# The previous last-good snapshot while `replace_config_snapshot` installs the
# new one. It is deliberately not a temp file: cleanup must restore it when the
# live snapshot path is absent, so a signal in the two-rename window cannot lose
# the rollback document or leave a credential-bearing `.old.*` copy behind.
snapshot_aside=""

register_temp_file() {
  temp_files+=("$1")
}

# Remove a path this script owns, including a snapshot directory whose preserved
# live mode is read-only (0555): unlinking its files needs owner write on the
# directory first. A symlink is removed as a link, never followed.
remove_snapshot_tree() {
  local path=$1
  [ -e "$path" ] || [ -L "$path" ] || return 0
  if [ -d "$path" ] && [ ! -L "$path" ]; then
    chmod u+rwx -- "$path" 2>/dev/null || true
  fi
  rm -rf -- "$path" 2>/dev/null
}

# Put the aside snapshot back before removing the temporary registry. A signal
# between the two renames leaves `MW_CONFIG_SNAPSHOT_DIR` absent and the aside
# complete; restoring it makes the next tick see the same last-good document.
# When the live path already exists the aside is a superseded copy and is
# removed. The path variables may not exist yet when the trap is installed, so
# the snapshot directory is read with a default.
restore_snapshot_aside() {
  local aside=$snapshot_aside live=${MW_CONFIG_SNAPSHOT_DIR:-}
  [ -n "$aside" ] || return 0
  if [ -n "$live" ] && [ ! -e "$live" ] && [ ! -L "$live" ]; then
    if mv -- "$aside" "$live" 2>/dev/null; then
      snapshot_aside=""
      return 0
    fi
    printf 'modelwatcher-update: ERROR: cannot restore the previous config snapshot %s to %s\n' \
      "$aside" "$live" >&2
    return 1
  fi
  if [ -e "$aside" ] || [ -L "$aside" ]; then
    remove_snapshot_tree "$aside" || return 1
  fi
  snapshot_aside=""
  return 0
}

# The permission bits of a live path with setuid/setgid/sticky dropped. Every
# snapshot mode is derived from its source through this one owner, so a copy is
# never more restrictive than the live mount the container already reads (which
# would make a rollback unreadable to its uid) and never broader than what the
# operator granted the source.
path_mode() {
  local value=$1
  value="$(stat -c '%a' "$1" 2>/dev/null)" || return 1
  case "$value" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%04o' $((0$value & 0777))
}

# One reader for the `key=value` identity record. Prints the first value for
# `key`, or nothing when the file is absent, a symlink, or the field is missing;
# a caller treats an empty result as "not recorded". The startup recovery and
# `snapshot_identity` share this parser so the completion rule can never drift
# between the reader that adopts a staging directory and the reader that binds a
# rollback target.
snapshot_identity_field() {
  local file=$1 wanted=$2 line key value
  if [ ! -f "$file" ] || [ -L "$file" ]; then
    return 0
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    key=${line%%=*}
    value=${line#*=}
    if [ "$key" = "$wanted" ]; then
      printf '%s' "$value"
      return 0
    fi
  done < "$file"
  return 0
}

# A candidate the startup recovery may adopt or must remove: a real directory
# (never a symlink) with both documents. A `.tmp.*` staging directory is
# adoptable only when its identity is present and its recorded `dir_mode` equals
# the directory's actual mode. The capture writes the identity while staging is
# still 0700 (it must be writable even when the live config is 0555) and applies
# the live mode last, so a mismatching dir_mode means it was interrupted before
# the final chmod and is incomplete, never last-good. A pre-v1.2.11 staging
# identity has no dir_mode and is rejected for the same reason: a `.tmp` was
# never a completed snapshot. A `.old.*` directory is a completed snapshot and
# predates the identity requirement, so it stays adoptable without one.
snapshot_recovery_candidate() {
  local candidate=$1 require_identity=$2 identity dir_mode
  [ -d "$candidate" ] && [ ! -L "$candidate" ] || return 1
  [ -f "$candidate/app.yaml" ] && [ -f "$candidate/models.yaml" ] || return 1
  if [ "$require_identity" = "1" ]; then
    identity="$candidate/$MW_CONFIG_SNAPSHOT_IDENTITY"
    [ -f "$identity" ] && [ ! -L "$identity" ] || return 1
    dir_mode="$(snapshot_identity_field "$identity" dir_mode)"
    [ -n "$dir_mode" ] || return 1
    [ "$dir_mode" = "$(path_mode "$candidate")" ] || return 1
  fi
  return 0
}

# Recover an aside left by an untrappable SIGKILL in the two-rename window, and
# never leave a `.old.*` or `.tmp.*` credential copy behind. The live snapshot
# path is authoritative: only when it is absent is the newest valid candidate
# restored. `capture_config_snapshot` and `invalidate_config_snapshot` create
# `.tmp.*` staging directories; a SIGKILL there leaves the same documents a
# `.old.*` window does, so both names are scanned. Validation is directory, not
# symlink, with both documents and, for a staging directory, its identity and a
# matching recorded dir_mode, so a stray, partial, or attacker-planted link is
# never installed as last-good.
#
# Defined before the mode branches: the SIGKILL recovery must run before either
# mode's "already deployed" fast path, including the build-mode marker exit,
# which is above the main deploy sequence.
recover_config_snapshot_aside() {
  local candidate newest="" newest_mtime=0 mtime require_identity
  if [ "$MW_DRY_RUN" = "1" ]; then
    return 0
  fi
  if [ ! -e "$MW_CONFIG_SNAPSHOT_DIR" ] && [ ! -L "$MW_CONFIG_SNAPSHOT_DIR" ]; then
    for candidate in "$MW_CONFIG_SNAPSHOT_DIR".old.* "$MW_CONFIG_SNAPSHOT_DIR".tmp.*; do
      [ -e "$candidate" ] || [ -L "$candidate" ] || continue
      case "$candidate" in
        "$MW_CONFIG_SNAPSHOT_DIR".tmp.*) require_identity=1 ;;
        *) require_identity=0 ;;
      esac
      snapshot_recovery_candidate "$candidate" "$require_identity" || continue
      mtime="$(stat -c '%Y' "$candidate" 2>/dev/null || printf '0')"
      case "$mtime" in ''|*[!0-9]*) mtime=0 ;; esac
      if [ -z "$newest" ] || [ "$mtime" -ge "$newest_mtime" ]; then
        newest=$candidate
        newest_mtime=$mtime
      fi
    done
    if [ -n "$newest" ]; then
      if mv -- "$newest" "$MW_CONFIG_SNAPSHOT_DIR"; then
        log "recovered the last-good config snapshot from $newest after an interrupted replacement"
      else
        log "WARNING: could not recover the last-good config snapshot from $newest" >&2
      fi
    fi
  fi
  for candidate in "$MW_CONFIG_SNAPSHOT_DIR".old.* "$MW_CONFIG_SNAPSHOT_DIR".tmp.*; do
    [ -e "$candidate" ] || [ -L "$candidate" ] || continue
    [ "$candidate" = "$newest" ] && continue
    remove_snapshot_tree "$candidate" \
      || log "WARNING: could not remove the stale config snapshot $candidate" >&2
  done
}

cleanup_temp_files() {
  local path
  # Restore first: the temporary directory is the new snapshot, not the one a
  # rollback needs.
  restore_snapshot_aside || true
  if [ "$compose_tag_moved" = "1" ] && [ "$MW_DRY_RUN" != "1" ]; then
    # A signal or unexpected exit after the pull/build moved the tag: put the
    # last-good reference back without removing a container (the previous one
    # may still be the healthy service, and a rollback override may own it).
    restore_compose_tag "after an interrupted update" || true
  fi
  if [ "${#temp_files[@]}" -gt 0 ]; then
    for path in "${temp_files[@]}"; do
      # The registry also carries the temporary config-snapshot directory;
      # `rm -rf` removes a directory and leaves a file's behavior unchanged.
      remove_snapshot_tree "$path" || true
    done
  fi
  temp_files=()
}

signal_exit() {
  cleanup_temp_files
  exit "$1"
}

trap cleanup_temp_files EXIT
trap 'signal_exit 130' INT
trap 'signal_exit 143' TERM

# --- required tools ---------------------------------------------------------
# The one declared list of external commands this script runs. install.sh runs
# `--check-tools` with the exact PATH the schedule will use, so a green install
# cannot produce a job that dies before the lock. Only shell builtins are used
# here: the check must work when everything else is missing. The conditional
# rows mirror the code paths below.
updater_required_tools() {
  local mode=${MW_MODE:-build} branch=${MW_BRANCH:-main}
  local health=${MW_HEALTH_URL:-} require_ci=${MW_REQUIRE_CI:-0} ci_repo=${MW_GITHUB_REPO:-}
  printf '%s\n' \
    dirname readlink mktemp date stat cp chmod chown mv rm cat head \
    grep sed awk tr cut flock timeout docker
  if [ "$mode" = "build" ]; then
    printf '%s\n' git
  fi
  if [ "$require_ci" = "1" ] && [ -n "$ci_repo" ] && [ "$branch" != "-" ]; then
    printf '%s\n' python3
  fi
  if [ -n "$health" ] || { [ "$require_ci" = "1" ] && [ -n "$ci_repo" ] && [ "$branch" != "-" ]; }; then
    printf '%s\n' curl
  fi
}

check_required_tools() {
  local tool missing=0
  while IFS= read -r tool; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      printf 'modelwatcher-update: ERROR: missing required tool: %s (not on PATH: %s)\n' \
        "$tool" "${PATH:-<unset>}" >&2
      missing=1
    fi
  done < <(updater_required_tools)
  [ "$missing" -eq 0 ] || exit 2
}

if [ "${1:-}" = "--check-tools" ]; then
  check_required_tools
  exit 0
fi

# Resolve the script directory with shell builtins only, then fail closed when
# url_scrub.sh is not beside this script. `dirname` used to be the first external
# dependency: when it was missing, the command substitution yielded the caller's
# CWD (bash treats `cd ""` as staying put) and the script sourced a same-named
# file from there - under cron, the job owner's HOME. The self-check below keeps
# that path from being reached, and this guard closes it even if it is.
script_source=${BASH_SOURCE[0]}
script_dir=${script_source%/*}
if [ "$script_dir" = "$script_source" ]; then
  script_dir=.
fi
MW_DEPLOY_DIR="$(cd -- "$script_dir" && pwd)" || {
  printf 'modelwatcher-update: ERROR: cannot resolve the deploy script directory from %s\n' "$script_source" >&2
  exit 2
}
if [ ! -f "$MW_DEPLOY_DIR/url_scrub.sh" ]; then
  printf 'modelwatcher-update: ERROR: url_scrub.sh is missing beside %s; run the script from its own directory\n' "$MW_DEPLOY_DIR" >&2
  exit 2
fi
# shellcheck source=url_scrub.sh
. "$MW_DEPLOY_DIR/url_scrub.sh"

log() { printf '%s modelwatcher-update: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 2; }

: "${MW_REPO:?MW_REPO is required (checkout to update)}"
: "${MW_COMPOSE_FILE:?MW_COMPOSE_FILE is required}"
: "${MW_PROJECT:?MW_PROJECT is required}"
: "${MW_SERVICE:=modelwatcher}"
: "${MW_BRANCH:=main}"
: "${MW_MODE:=build}"          # build | image
: "${MW_WAIT_TIMEOUT:=120}"
: "${MW_HEALTH_URL:=}"
: "${MW_FORCE:=0}"
: "${MW_DRY_RUN:=0}"
: "${MW_REQUIRE_CI:=0}"
: "${MW_GITHUB_REPO:=}"
: "${MW_CI_WORKFLOW:=ci.yml}"
: "${MW_STOP_TIMEOUT:=60}"
# The candidate checker runs arbitrary release code; every other external wait
# in this file is bounded, so this one is too. A positive whole number of
# seconds; `timeout --kill-after=10` makes a TERM-ignoring checker die.
: "${MW_CONFIG_CHECK_TIMEOUT:=60}"
# Failed-target backoff for both modes. base/cap are this file's defaults; the
# installer and docs point here instead of restating the numbers. A base of 0
# disables the backoff (a failed target is then retried every tick).
: "${MW_RETRY_BASE_SECONDS:=900}"
: "${MW_RETRY_MAX_SECONDS:=21600}"
# A first update has no last-good snapshot, so the rollback target is
# preflighted against the live document before the stop. Setting this to 1
# explicitly accepts that a failed start may not be automatically restorable.
: "${MW_ALLOW_UNRECOVERABLE_ROLLBACK:=0}"

# The functional URL drives curl; every log line, error, and durable failure
# record names only its origin, so a credential in userinfo, path, or query
# cannot reach an operator log or a state file.
health_origin="$(remote_origin "$MW_HEALTH_URL")"

case "$MW_MODE" in build|image) ;; *) die "MW_MODE must be build or image" ;; esac
if [ "$MW_MODE" = "image" ] && [ "$MW_BRANCH" != "-" ]; then
  die "MW_MODE=image deploys an image digest and requires MW_BRANCH=- (got '$MW_BRANCH')"
fi
case "$MW_STOP_TIMEOUT" in ''|*[!0-9]*) die "MW_STOP_TIMEOUT must be a whole number of seconds" ;; esac
case "$MW_WAIT_TIMEOUT" in ''|*[!0-9]*) die "MW_WAIT_TIMEOUT must be a whole number of seconds" ;; esac
# Zero means "no timeout" to `timeout`, which is exactly the unbounded preflight
# this deadline exists to remove, so only a positive value is accepted.
case "$MW_CONFIG_CHECK_TIMEOUT" in ''|*[!0-9]*) die "MW_CONFIG_CHECK_TIMEOUT must be a positive whole number of seconds" ;; esac
[ "$MW_CONFIG_CHECK_TIMEOUT" -gt 0 ] || die "MW_CONFIG_CHECK_TIMEOUT must be a positive whole number of seconds"
case "$MW_RETRY_BASE_SECONDS" in ''|*[!0-9]*) die "MW_RETRY_BASE_SECONDS must be a whole number of seconds" ;; esac
case "$MW_RETRY_MAX_SECONDS" in ''|*[!0-9]*) die "MW_RETRY_MAX_SECONDS must be a whole number of seconds" ;; esac
case "$MW_ALLOW_UNRECOVERABLE_ROLLBACK" in 0|1) ;; *) die "MW_ALLOW_UNRECOVERABLE_ROLLBACK must be 0 or 1" ;; esac
[ -d "$MW_REPO/.git" ] || die "MW_REPO is not a git checkout: $MW_REPO"
[ -f "$MW_COMPOSE_FILE" ] || die "compose file not found: $MW_COMPOSE_FILE"
check_required_tools

# Normalize before deriving paths: the marker/lock live under the checkout and
# the script changes directory below, so a relative MW_REPO would resolve twice.
MW_REPO="$(readlink -f "$MW_REPO")"
MW_COMPOSE_FILE="$(readlink -f "$MW_COMPOSE_FILE")"
: "${MW_LOCK_FILE:=$MW_REPO/.git/modelwatcher-update.lock}"
: "${MW_STATE_FILE:=$MW_REPO/.git/modelwatcher-update.deployed}"
# Image mode records the captured rollback target beside the marker. It is
# written for the current tick only; a later tick never trusts a stale file.
: "${MW_ROLLBACK_FILE:=${MW_STATE_FILE}.rollback}"
# The last successful deploy's mounted config documents, copied after the
# running image passed its start and health verification. An automatic rollback
# preflights and recreates from this snapshot, never from the operator's live
# document (which may already contain the new release's required keys).
: "${MW_CONFIG_SNAPSHOT_DIR:=${MW_STATE_FILE}.config}"
# The identity filename inside a snapshot. It is the completion record: it
# records the bound image id and the snapshot directory's intended final mode
# (`dir_mode`), so startup recovery can reject a `.tmp.*` interrupted before the
# final chmod. Defined before the startup recovery call (which validates a
# staging directory's identity) so the recovery never reads an unset variable.
MW_CONFIG_SNAPSHOT_IDENTITY=identity
# The failed-target record is the durable "attempted and failed" state the
# success-only marker cannot express. It is derived from the marker path so the
# installer, cron, and a default run all agree on one location. Both modes use
# it (the target is the image digest or the commit).
: "${MW_FAILED_FILE:=${MW_STATE_FILE}.failed}"
MW_FAILURE_ERROR_MAX=200
# The app's fixed config mount inside the image (backend.state.CONFIG_DIR); the
# running container's Mounts entry for this destination is the host directory
# the snapshot copies from. The snapshot itself is mounted read-only at
# MW_SNAPSHOT_MOUNT and selected by absolute MW_*_YAML overrides, so the
# rollback recreate is independent of the compose file's own config mount.
MW_CONTAINER_CONFIG_DIR=/app/config
MW_SNAPSHOT_MOUNT=/opt/modelwatcher-config-snapshot
# The config preflight runs inside the candidate image with a throwaway data
# directory in its own container, so importing the app's state cannot reach the
# deployment's data directory, database, or VAPID keys. Its refusal reason is
# bounded like a failure-record reason.
MW_CONFIG_CHECK_DATA_DIR=/tmp/modelwatcher-config-check
MW_CONFIG_CHECK_REASON_MAX=200

# One inspect shape returns both the registry digest and the OCI revision
# label, so a diagnostic revision never costs a second daemon call. A missing
# RepoDigests entry or label yields an empty field instead of failing the read.
IMAGE_IDENTITY_FORMAT='{{if .RepoDigests}}{{index .RepoDigests 0}}{{end}}|{{if .Config.Labels}}{{index .Config.Labels "org.opencontainers.image.revision"}}{{end}}'

# One updater at a time. The default lives in .git (not a world-writable /tmp):
# a pre-created symlink there would be truncated by `>` when run as root. Refuse
# a symlink outright, and open read/write without truncation as a second guard.
lock_dir="$(dirname "$MW_LOCK_FILE")"
[ -d "$lock_dir" ] || die "lock directory does not exist: $lock_dir"
[ -w "$lock_dir" ] || die "lock directory is not writable: $lock_dir"
[ ! -L "$MW_LOCK_FILE" ] || die "refusing symlinked lock file: $MW_LOCK_FILE"
if [ -e "$MW_LOCK_FILE" ] && [ ! -f "$MW_LOCK_FILE" ]; then
  die "lock path is not a regular file: $MW_LOCK_FILE"
fi
exec 9<>"$MW_LOCK_FILE"
if ! flock -n 9; then
  log "another update is already running; skipping"
  exit 0
fi

# The marker is read by both modes and atomically replaced after success. Refuse
# an unusable path before the first docker command, so a bad marker cannot cost a
# stop/start. This stays separate from the lock guard above (a different file)
# and from write_rollback_record() (the record's own guard). The call runs after
# the cd below because a relative MW_STATE_FILE resolves against MW_REPO, like
# every other marker use.
check_marker_path() {
  local dir
  dir="$(dirname "$MW_STATE_FILE")"
  [ -d "$dir" ] || die "deploy marker directory does not exist: $dir (marker path: $MW_STATE_FILE)"
  [ -w "$dir" ] || die "deploy marker directory is not writable: $dir (marker path: $MW_STATE_FILE)"
  [ ! -L "$MW_STATE_FILE" ] || die "refusing symlinked deploy marker: $MW_STATE_FILE"
  if [ -e "$MW_STATE_FILE" ] && [ ! -f "$MW_STATE_FILE" ]; then
    die "deploy marker path is not a regular file: $MW_STATE_FILE"
  fi
}

# The failed-target record lives beside the marker and is rewritten in place, so
# it gets the same preflight as the marker and the lock: never follow a symlink
# and never write through a path that is not a regular file.
check_failure_record_path() {
  local dir
  dir="$(dirname "$MW_FAILED_FILE")"
  [ -d "$dir" ] || die "failure record directory does not exist: $dir (failure record path: $MW_FAILED_FILE)"
  [ -w "$dir" ] || die "failure record directory is not writable: $dir (failure record path: $MW_FAILED_FILE)"
  [ ! -L "$MW_FAILED_FILE" ] || die "refusing symlinked failure record: $MW_FAILED_FILE"
  if [ -e "$MW_FAILED_FILE" ] && [ ! -f "$MW_FAILED_FILE" ]; then
    die "failure record path is not a regular file: $MW_FAILED_FILE"
  fi
}

cd "$MW_REPO" || die "cannot enter $MW_REPO"
check_marker_path
# The failed-target record is durable state in both modes now: build mode
# records a commit whose start/health failed with a successful rollback, image
# mode records the digest. Refuse an unusable path before the first docker
# command in either mode.
check_failure_record_path

compose=(docker compose --project-directory "$(dirname "$MW_COMPOSE_FILE")" \
  -p "$MW_PROJECT" -f "$MW_COMPOSE_FILE")

run() {
  if [ "$MW_DRY_RUN" = "1" ]; then
    printf 'DRY-RUN:'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
}

# The one owner for an updater-controlled `up` against the image this tick
# already pulled or built. A service-level `pull_policy` is operator-owned and
# may be `always`; the explicit pull/build above is authoritative, so pass
# `--pull never` or Compose would refresh the service tag during the start
# (possibly starting the failed candidate) or fail to pull a local-only
# rollback tag. Compose v2.24+, the documented minimum, supports this flag on
# `up`; the preflight `run` gets the same policy from its one-run override's
# `pull_policy: never` because `run --pull` arrived only in a later release.
compose_up() {
  local override=""
  if [ "${1:-}" = "--override" ]; then
    override=${2:?compose_up --override requires a path}
    shift 2
  fi
  if [ -n "$override" ]; then
    run "${compose[@]}" -f "$override" up -d --no-deps --pull never "$@"
  else
    run "${compose[@]}" up -d --no-deps --pull never "$@"
  fi
}

# The one "is the service up" predicate for the equal-identity fast path and the
# failed-target gate. `compose ps -q` lists running containers only, which is
# exactly the question: a stopped or removed container must take the deploy path
# so it is recreated. The call is read-only and bounded to one daemon request.
service_running() {
  local container_id
  container_id="$("${compose[@]}" ps -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  [ -n "$container_id" ]
}

# The compose file must resolve before anything is touched. This is read-only,
# so it also runs under MW_DRY_RUN. It catches a missing .env value, an
# unreadable env_file, or broken YAML at the owner, before any git mutation.
if ! "${compose[@]}" config --quiet >/dev/null; then
  log "ERROR: compose file does not resolve: $MW_COMPOSE_FILE (check env_file and .env values)" >&2
  exit 1
fi

image_mode=0
if [ "$MW_MODE" = "image" ]; then image_mode=1; fi

# A SIGKILL cannot run the cleanup trap. Recover a snapshot left in the
# two-rename window (and remove any superseded `.old.*` copy) before either mode
# can take its "already deployed" fast path for a marker whose snapshot is gone.
# The build-mode fast path is below, inside the `image_mode = 0` branch, so this
# call must precede that branch; the function is defined above for that reason.
recover_config_snapshot_aside

if [ "$image_mode" = "0" ]; then
  # The one git stderr temp for this tick. It is created in the parent shell,
  # after the repository is the working directory, so it is in the temp
  # registry even when git_logged runs inside a command substitution; a
  # per-call mktemp there is invisible to the EXIT trap. url_scrub.sh keeps its
  # own per-call fallback for callers that do not define this (the mirror sync
  # script).
  MW_GIT_ERR_FILE="$(mktemp "${TMPDIR:-/tmp}/modelwatcher-git.XXXXXX")" || {
    log "ERROR: cannot create a temporary file for git output" >&2
    exit 1
  }
  register_temp_file "$MW_GIT_ERR_FILE"
  old_rev="$(git_logged rev-parse HEAD)" || die "cannot resolve HEAD in $MW_REPO"
  if [ "$MW_BRANCH" != "-" ]; then
    if ! run git_logged fetch --quiet --prune origin "$MW_BRANCH"; then
      log "ERROR: git fetch origin/$MW_BRANCH failed; refusing to update" >&2
      exit 1
    fi
    if ! new_rev="$(git_logged rev-parse --verify --quiet "origin/$MW_BRANCH")"; then
      log "ERROR: origin/$MW_BRANCH does not resolve; fetch it first or check MW_BRANCH" >&2
      exit 1
    fi
  else
    new_rev="$old_rev"
  fi

  # A deployment checkout may only move forward to the fetched commit. Local
  # commits, a reset onto an unrelated branch, or a rewritten origin would
  # otherwise stay live while the marker short-circuit reported success.
  if [ "$MW_BRANCH" != "-" ] && ! git_logged merge-base --is-ancestor "$old_rev" "$new_rev"; then
    log "ERROR: HEAD $old_rev is not an ancestor of origin/$MW_BRANCH $new_rev (local commits or a rewritten branch); refusing to update" >&2
    exit 1
  fi

  # A dirty tracked tree means the checkout is not a pure deployment copy.
  # Refuse even when the marker matches: with a bind mount those edits are live,
  # and with an image build they were baked into the running release.
  if [ -n "$(git_logged status --porcelain --untracked-files=no)" ]; then
    log "ERROR: tracked files are modified in $MW_REPO; refusing to update" >&2
    git_logged status --short --untracked-files=no | sed 's/^/  /' >&2
    exit 1
  fi

  deployed_rev="$(cat "$MW_STATE_FILE" 2>/dev/null || true)"
  recovering=0
  if [ "$deployed_rev" = "$new_rev" ] && [ "$old_rev" = "$new_rev" ] && [ "$MW_FORCE" != "1" ]; then
    if service_running; then
      log "already deployed $new_rev"
      exit 0
    fi
    # The marker says this commit was deployed, but nothing is serving it: a
    # removed or stopped container is not "already deployed". Fall through to
    # the normal build/preflight/start sequence so the next tick repairs it.
    recovering=1
    log "already deployed $new_rev but $MW_SERVICE is not running; recreating it"
  fi
  # A failed build/start leaves HEAD at new_rev but the marker behind, so the
  # next tick retries the build instead of reporting "up to date" forever.
  if [ "$old_rev" = "$new_rev" ] && [ "$recovering" = "0" ]; then
    log "retrying deployment of $new_rev (last success: ${deployed_rev:-none})"
  fi

  # A commit is deployable only after its CI run succeeded. Waiting is not a
  # failure: the timer retries, and nothing is merged or built meanwhile.
  if [ "$MW_REQUIRE_CI" = "1" ] && [ -n "$MW_GITHUB_REPO" ] && [ "$MW_BRANCH" != "-" ]; then
    # `event=push` is load-bearing: without it GitHub returns the newest run for
    # the SHA whatever triggered it, so a green `pull_request` run could satisfy
    # the gate while the push run for the merged commit is red or absent. The
    # updater follows a branch, so only the push run is the merge gate.
    api="https://api.github.com/repos/$MW_GITHUB_REPO/actions/workflows/$MW_CI_WORKFLOW/runs?head_sha=$new_rev&event=push&per_page=1"
    if ! ci_json="$(curl -fsS --max-time 15 -H 'Accept: application/vnd.github+json' "$api")"; then
      log "CI status unavailable for $new_rev; waiting for the next tick"
      exit 0
    fi
    if ! conclusion="$(printf '%s' "$ci_json" | python3 -c 'import json,sys; r=(json.load(sys.stdin).get("workflow_runs") or []); print((r[0].get("conclusion") or r[0].get("status") or "") if r else "")' 2>/dev/null)"; then
      log "CI response for $new_rev is unreadable; waiting for the next tick"
      exit 0
    fi
    if [ "$conclusion" != "success" ]; then
      log "CI for $new_rev is ${conclusion:-not found}; waiting for the next tick"
      exit 0
    fi
  fi

  if [ "$MW_BRANCH" != "-" ] && [ "$old_rev" != "$new_rev" ]; then
    log "fast-forwarding $old_rev -> $new_rev"
    if ! run git_logged merge --ff-only --quiet "origin/$MW_BRANCH"; then
      log "ERROR: fast-forward to $new_rev failed (an untracked file would be overwritten, or the checkout diverged); refusing to deploy" >&2
      exit 1
    fi
    if [ "$MW_DRY_RUN" != "1" ] && [ "$(git_logged rev-parse HEAD)" != "$new_rev" ]; then
      log "ERROR: HEAD is $(git_logged rev-parse --short HEAD) after the merge, expected $new_rev; refusing to deploy" >&2
      exit 1
    fi
  fi
fi

# Snapshot the service's own running image for a rollback. The container's
# `.Image` is the authoritative local id, and it is the same value
# snapshot_config records, so the identity comparison is exact. The Config.Image
# reference names the compose reference `up` will use. `compose images -q` is a
# fallback for a caller whose inspect output has no image id.
snapshot_rollback() {
  local image_id raw_image_id container_id
  container_id="$("${compose[@]}" ps -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  raw_image_id=""
  if [ -n "$container_id" ]; then
    raw_image_id="$(docker inspect --format '{{.Image}}' "$container_id" 2>/dev/null || true)"
  fi
  if [ -z "$raw_image_id" ]; then
    # Real `compose images -q` prints the full 64-hex id without `sha256:`.
    raw_image_id="$("${compose[@]}" images -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  fi
  image_id="$(canonical_image_id "$raw_image_id")"
  if [ -z "$image_id" ] && [ -n "$raw_image_id" ]; then
    log "WARNING: ignoring unusable rollback image id '$raw_image_id' for $MW_SERVICE" >&2
  fi
  image_name=""
  if [ -n "$container_id" ]; then
    image_name="$(docker inspect --format '{{.Config.Image}}' "$container_id" 2>/dev/null || true)"
  fi
  case "$image_name" in
    ""|sha256:*|*@*) image_name="" ;;
  esac
  rollback_tag="${MW_PROJECT}-${MW_SERVICE}:rollback"
  have_rollback=0
  rollback_image_id=""
  if [ -n "$image_id" ] && [ -n "$image_name" ]; then
    if run docker tag "$image_id" "$rollback_tag"; then
      have_rollback=1
      rollback_image_id="$image_id"
    else
      log "WARNING: could not snapshot $image_name for rollback; a failed start will not be reverted" >&2
    fi
  else
    log "no previous running image for $MW_SERVICE; a failed start cannot be rolled back"
  fi
}


# --- last-good config snapshot ----------------------------------------------
# The live document is the operator's current intent, not the document the
# currently running image last accepted. Copy the mounted documents from the
# running container's own Mounts entry (the app's fixed /app/config path) after
# a successful deploy, atomically replace the previous snapshot, and never
# modify the live files. The snapshot names the running image's local id in an
# `identity` file inside the directory; it is usable only for a rollback to that
# same image. An old snapshot is never "last-good" for a different image: when
# the identities do not match, the rollback target is preflighted against the
# live document before the stop instead.
rollback_snapshot=""
# The running image id read by the last capture attempt, including a failed one.
# It lets invalidation record "this image has no document" instead of leaving a
# document that belongs to an older image.
snapshot_image_id=""

# A local image id as Docker prints it: `sha256:` plus hexadecimal. A bare
# 64-hex value is also accepted because that is the real `docker compose images
# -q` output (Compose strips the prefix); `canonical_image_id` is the one owner
# that turns either form into the full prefixed id. A shortened id is accepted
# too, because Docker resolves it, but a raw short id is never compared with a
# full one. Nothing outside this alphabet can reach `docker tag`.
is_image_id() {
  local value=$1 hex
  case "$value" in
    sha256:*) hex=${value#sha256:} ;;
    *) hex=$value ;;
  esac
  case "$hex" in
    ''|*[!0-9a-f]*) return 1 ;;
  esac
  [ "${#hex}" -ge 7 ] && [ "${#hex}" -le 64 ]
}

# Resolve one image reference to Docker's full local id. `docker image inspect
# --format '{{.Id}}'` resolves a short id and returns the full `sha256:` id; a
# bare 64-hex id (the real `compose images -q` form) gets the prefix. Every
# persisted identity and every comparison goes through this owner, so a short
# fallback or a hand-written record can never be compared as a raw string
# against a full id. When inspect fails the image is gone or unusable: print
# nothing and let the caller treat the identity as unbound.
canonical_image_id() {
  local value=$1 resolved
  [ -n "$value" ] || return 0
  resolved="$(docker image inspect --format '{{.Id}}' "$value" 2>/dev/null || true)"
  if ! is_image_id "$resolved"; then
    return 0
  fi
  case "$resolved" in
    sha256:*) printf '%s' "$resolved" ;;
    *) printf 'sha256:%s' "$resolved" ;;
  esac
}

# The running container's local image id, or empty when the service has no
# container. This is the same `.Image` source the rollback capture uses, so a
# post-rollback guard can prove the recreate actually started the captured
# image instead of trusting the `up` exit status alone.
running_service_image_id() {
  local container_id raw_image_id
  container_id="$("${compose[@]}" ps -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  [ -n "$container_id" ] || return 0
  raw_image_id="$(docker inspect --format '{{.Image}}' "$container_id" 2>/dev/null || true)"
  canonical_image_id "$raw_image_id"
}

snapshot_documents_present() {
  [ -d "$MW_CONFIG_SNAPSHOT_DIR" ] && [ ! -L "$MW_CONFIG_SNAPSHOT_DIR" ] \
    && [ -f "$MW_CONFIG_SNAPSHOT_DIR/app.yaml" ] \
    && [ -f "$MW_CONFIG_SNAPSHOT_DIR/models.yaml" ]
}

# The image id the snapshot was captured for, or empty for an unbound snapshot
# written by a pre-identity updater (or for a missing/unreadable identity file).
snapshot_identity() {
  snapshot_identity_field \
    "$MW_CONFIG_SNAPSHOT_DIR/$MW_CONFIG_SNAPSHOT_IDENTITY" image_id
}

# The one predicate every rollback consumer uses: this snapshot is usable for
# this exact rollback image id. The decision is made once, before the stop, and
# the guard, the preflight, and the recreate all read the same `rollback_snapshot`
# value. A legacy snapshot without an identity file is a migration case: adopt
# it only if the rollback target can load it, so the first tick after an updater
# upgrade is not needlessly refused; otherwise the live document is preflighted.
select_rollback_snapshot() {
  local image_id=$1 bound canonical_bound canonical_target
  rollback_snapshot=""
  [ -n "$image_id" ] || return 0
  snapshot_documents_present || return 0
  canonical_target="$(canonical_image_id "$image_id")"
  if [ -z "$canonical_target" ]; then
    # The image is gone (or inspect failed). The identity is unknown, not a
    # raw-prefix match: the caller preflights the live document instead.
    log "ignoring the last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR: the rollback target $image_id no longer resolves to a local image" >&2
    return 0
  fi
  bound="$(snapshot_identity)"
  if [ -z "$bound" ]; then
    # A legacy snapshot written before the identity existed is adopted only when
    # the rollback target can load it; otherwise the live document is used.
    if config_preflight "$canonical_target" rollback "$MW_CONFIG_SNAPSHOT_DIR"; then
      rollback_snapshot="$MW_CONFIG_SNAPSHOT_DIR"
      log "using the unbound last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR (preflighted against the rollback target $canonical_target)"
    else
      log "ignoring the unbound last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR: the rollback target $canonical_target cannot load it" >&2
    fi
    return 0
  fi
  canonical_bound="$(canonical_image_id "$bound")"
  if [ -z "$canonical_bound" ]; then
    # The recorded image is gone: the binding is unknown, so the snapshot is
    # not trusted for another image. The caller preflights the live document.
    log "ignoring the last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR: its recorded image $bound no longer resolves to a local image" >&2
    return 0
  fi
  if [ "$canonical_bound" = "$canonical_target" ]; then
    rollback_snapshot="$MW_CONFIG_SNAPSHOT_DIR"
  else
    log "ignoring the last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR: it was captured for $canonical_bound, not the rollback target $canonical_target" >&2
  fi
}

# A unique aside path for one replacement. `$$` alone is not unique across a
# PID reuse: `mv` into an existing directory would nest the snapshot inside it
# and the later `rm -rf` would delete both. Refuse an existing path and add a
# bounded counter suffix instead.
snapshot_aside_path() {
  local base="${MW_CONFIG_SNAPSHOT_DIR}.old.$$"
  local candidate=$base n=0
  while [ -e "$candidate" ] || [ -L "$candidate" ]; do
    n=$((n + 1))
    [ "$n" -le 100 ] || return 1
    candidate="${base}.${n}"
  done
  printf '%s' "$candidate"
}

# Install a complete temporary snapshot directory atomically. The previous
# snapshot is moved aside first; a failed rename restores it, and the aside is
# owned by the cleanup trap, so a signal between the two renames restores the
# last-good document instead of losing it. The aside is removed only after the
# new snapshot is installed.
replace_config_snapshot() {
  local tmp=$1 old=""
  if [ -d "$MW_CONFIG_SNAPSHOT_DIR" ] && [ ! -L "$MW_CONFIG_SNAPSHOT_DIR" ]; then
    if ! old="$(snapshot_aside_path)"; then
      log "ERROR: cannot allocate an aside path beside $MW_CONFIG_SNAPSHOT_DIR" >&2
      return 1
    fi
    # Register the aside before the rename: a signal can arrive while `mv` is
    # still running, and the trap must already know what to restore.
    snapshot_aside=$old
    if ! mv -- "$MW_CONFIG_SNAPSHOT_DIR" "$old"; then
      snapshot_aside=""
      log "ERROR: cannot replace the previous config snapshot $MW_CONFIG_SNAPSHOT_DIR" >&2
      return 1
    fi
  fi
  if ! mv -- "$tmp" "$MW_CONFIG_SNAPSHOT_DIR"; then
    if [ -n "$old" ]; then
      if mv -- "$old" "$MW_CONFIG_SNAPSHOT_DIR"; then
        snapshot_aside=""
      fi
    fi
    log "ERROR: cannot install the new config snapshot at $MW_CONFIG_SNAPSHOT_DIR" >&2
    return 1
  fi
  if [ -n "$old" ]; then
    if remove_snapshot_tree "$old" && [ ! -e "$old" ] && [ ! -L "$old" ]; then
      snapshot_aside=""
    else
      # Keep the aside registered so the EXIT trap retries the removal; never
      # advertise a successful replacement while a credential-bearing copy is
      # still on disk.
      log "WARNING: could not remove the previous config snapshot $old; the exit cleanup will retry" >&2
    fi
  fi
  return 0
}

# A single-quoted YAML scalar: literal bytes (a path is not a format string)
# with an embedded quote doubled. One owner for every override value.
yaml_squote() {
  printf "'%s'" "${1//\'/\'\'}"
}

# A one-run compose override that pins the service image and, when
# ``snapshot`` is non-empty, mounts that snapshot read-only and selects its
# documents with the loader's absolute overrides. It also pins
# `pull_policy: never`: the explicit pull/build established the image, and a
# service-level `pull_policy: always` must not re-pull a local rollback tag or a
# bare previous image id. The same writer is used by build-mode rollback,
# image-mode rollback, and the config preflight, so the recreated container and
# its check always read the same document and the same image policy.
write_service_override() {
  local path=$1 image=$2 snapshot=$3
  {
    printf 'services:\n  %s:\n    image: %s\n    pull_policy: never\n' "$MW_SERVICE" "$image"
    if [ -n "$snapshot" ]; then
      printf '    environment:\n'
      printf '      MW_APP_YAML: %s\n' "$(yaml_squote "$MW_SNAPSHOT_MOUNT/app.yaml")"
      printf '      MW_MODELS_YAML: %s\n' "$(yaml_squote "$MW_SNAPSHOT_MOUNT/models.yaml")"
      printf '      MW_AUDITS_YAML: %s\n' "$(yaml_squote "$MW_SNAPSHOT_MOUNT/audits.yaml")"
      printf '    volumes:\n      - %s\n' "$(yaml_squote "$snapshot:$MW_SNAPSHOT_MOUNT:ro")"
    fi
  } >"$path"
}

# Copy the running container's mounted documents into a fresh private snapshot
# directory and bind it to the container's `.Image`. The binding is written into
# the same temporary directory before the atomic rename, so a visible snapshot
# always carries the identity of the image whose documents it holds.
capture_config_snapshot() {
  local container_id source tmp mode name owner_ref image_id raw_image_id document_mode=""
  snapshot_image_id=""
  [ "$MW_DRY_RUN" = "1" ] && return 0
  container_id="$("${compose[@]}" ps -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  if [ -z "$container_id" ]; then
    log "WARNING: cannot save the last-good config snapshot: $MW_SERVICE is not running" >&2
    return 1
  fi
  raw_image_id="$(docker inspect --format '{{.Image}}' "$container_id" 2>/dev/null || true)"
  image_id="$(canonical_image_id "$raw_image_id")"
  if [ -z "$image_id" ]; then
    log "WARNING: cannot save the last-good config snapshot: cannot resolve the running image id of $MW_SERVICE" >&2
    return 1
  fi
  snapshot_image_id="$image_id"
  source="$(docker inspect --format "{{range .Mounts}}{{if eq .Destination \"$MW_CONTAINER_CONFIG_DIR\"}}{{.Source}}{{end}}{{end}}" "$container_id" 2>/dev/null || true)"
  if [ -z "$source" ] || [ ! -d "$source" ] || [ ! -f "$source/app.yaml" ] || [ ! -f "$source/models.yaml" ]; then
    log "WARNING: cannot save the last-good config snapshot: no readable $MW_CONTAINER_CONFIG_DIR bind mount on $MW_SERVICE; a later update will preflight its rollback target before stopping" >&2
    return 1
  fi
  if [ -L "$MW_CONFIG_SNAPSHOT_DIR" ]; then
    log "ERROR: refusing symlinked config snapshot directory: $MW_CONFIG_SNAPSHOT_DIR" >&2
    return 1
  fi
  if [ -e "$MW_CONFIG_SNAPSHOT_DIR" ] && [ ! -d "$MW_CONFIG_SNAPSHOT_DIR" ]; then
    log "ERROR: config snapshot path is not a directory: $MW_CONFIG_SNAPSHOT_DIR" >&2
    return 1
  fi
  tmp="$(mktemp -d "${MW_CONFIG_SNAPSHOT_DIR}.tmp.XXXXXX")" || {
    log "ERROR: cannot create a temporary config snapshot beside $MW_CONFIG_SNAPSHOT_DIR" >&2
    return 1
  }
  register_temp_file "$tmp"
  # The documents can carry provider keys and notification secrets, so staging
  # is private (mktemp already creates 0700). The completed snapshot then takes
  # the live config directory's mode below: the invariant is that it is never
  # more restrictive than the live mount, which the container already reads.
  chmod 0700 "$tmp" || {
    log "ERROR: cannot set private permissions on the config snapshot $tmp" >&2
    return 1
  }
  for name in app.yaml models.yaml audits.yaml; do
    if [ -f "$source/$name" ]; then
      cp -- "$source/$name" "$tmp/$name" || {
        log "ERROR: cannot copy $source/$name into the config snapshot" >&2
        return 1
      }
      # Keep the live file's permission bits, dropping setuid/setgid/sticky,
      # but never grant anything the source did not have.
      mode="$(path_mode "$source/$name")" || {
        log "ERROR: cannot read the mode of $source/$name" >&2
        return 1
      }
      chmod "$mode" "$tmp/$name" || {
        log "ERROR: cannot preserve the mode of $source/$name in the config snapshot" >&2
        return 1
      }
      if [ "$name" = "app.yaml" ]; then
        # An absent audits.yaml is synthesized with app.yaml's owner and mode,
        # so it is exactly as visible as a document the container already reads.
        document_mode=$mode
      fi
      owner_ref="$source/$name"
    elif [ "$name" = "audits.yaml" ]; then
      # Absent audits.yaml means "auditing disabled"; the old image accepts an
      # empty document as the same state. It has no source file, so copy the
      # visibility of app.yaml (which the container loads) instead of a
      # hard-coded private mode that a non-owner uid cannot read.
      if [ -z "$document_mode" ]; then
        log "ERROR: cannot synthesize audits.yaml without the app.yaml mode" >&2
        return 1
      fi
      : >"$tmp/audits.yaml" || {
        log "ERROR: cannot create an empty audits.yaml in the config snapshot" >&2
        return 1
      }
      chmod "$document_mode" "$tmp/audits.yaml" || {
        log "ERROR: cannot set the synthesized audits.yaml mode" >&2
        return 1
      }
      owner_ref="$source/app.yaml"
    else
      log "ERROR: $source is missing $name; cannot save a usable config snapshot" >&2
      return 1
    fi
    # When the updater runs as root, the copy is root-owned. Give it the live
    # owner so the container's app user can read the read-only snapshot mount.
    if [ "$(stat -c '%u:%g' "$owner_ref")" != "$(stat -c '%u:%g' "$tmp/$name")" ]; then
      chown --reference="$owner_ref" "$tmp/$name" || {
        log "ERROR: cannot preserve the owner of $owner_ref in the config snapshot; the container may not be able to read it" >&2
        return 1
      }
    fi
  done
  if [ "$(stat -c '%u:%g' "$source")" != "$(stat -c '%u:%g' "$tmp")" ]; then
    chown --reference="$source" "$tmp" || {
      log "ERROR: cannot preserve the owner of $source on the config snapshot; the container may not be able to traverse it" >&2
      return 1
    }
  fi
  # The identity is the completion record the startup recovery trusts, and it
  # records the directory's intended final mode. Write it while staging is still
  # owner-writable: a read-only live config (for example 0555) cannot receive a
  # new file after the final chmod. Recovery adopts a `.tmp.*` only when the
  # recorded dir_mode equals the directory's actual mode, so a SIGKILL before
  # the final chmod leaves a mismatching identity that is discarded, never
  # adopted over the live config.
  mode="$(path_mode "$source")" || {
    log "ERROR: cannot read the mode of the live config directory $source" >&2
    return 1
  }
  if ! {
    printf 'image_id=%s\ndeployed=%s\ncaptured_at=%s\ndir_mode=%s\n' \
      "$image_id" "${identity:-unknown}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$mode" \
      >"$tmp/$MW_CONFIG_SNAPSHOT_IDENTITY" \
      && chmod 0600 "$tmp/$MW_CONFIG_SNAPSHOT_IDENTITY"
  }; then
    log "ERROR: cannot record the image identity in the config snapshot $tmp" >&2
    return 1
  fi
  # A later, possibly non-root updater must read the identity. The snapshot
  # directory already carries the live config owner, so align the identity file
  # with it exactly like the documents above.
  if [ "$(stat -c '%u:%g' "$tmp")" != "$(stat -c '%u:%g' "$tmp/$MW_CONFIG_SNAPSHOT_IDENTITY")" ]; then
    chown --reference="$tmp" "$tmp/$MW_CONFIG_SNAPSHOT_IDENTITY" || {
      log "ERROR: cannot preserve the owner of the config snapshot identity file" >&2
      return 1
    }
  fi
  # Final mode last: nothing is created or modified inside the directory after
  # this chmod. The identity already records exactly this mode, so a kill here
  # or later leaves an adoptable `.tmp`; a kill before it leaves a mismatch that
  # recovery discards. A 0755 live config produces a 0755 snapshot that the
  # fixed uid 1000 container can traverse; a 0700 live config stays private.
  chmod "$mode" "$tmp" || {
    log "ERROR: cannot preserve the mode of $source on the config snapshot" >&2
    return 1
  }
  replace_config_snapshot "$tmp" || return 1
  rollback_snapshot="$MW_CONFIG_SNAPSHOT_DIR"
  log "saved the last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR (image $image_id)"
  return 0
}

# A failed capture must not leave the previous snapshot advertised as last-good
# for the image that is now running. Replace it with an identity-only directory
# (selection requires app.yaml and models.yaml, so it can never be used), or
# remove it when even that cannot be written. The deploy itself succeeded, so
# this is a warning, not a failed deployment; the next rollback preflights the
# live document before the stop, which is safe.
invalidate_config_snapshot() {
  local image_id=$1 tmp
  [ "$MW_DRY_RUN" = "1" ] && return 0
  if [ ! -e "$MW_CONFIG_SNAPSHOT_DIR" ] && [ ! -L "$MW_CONFIG_SNAPSHOT_DIR" ]; then
    return 0
  fi
  if [ -L "$MW_CONFIG_SNAPSHOT_DIR" ]; then
    log "WARNING: refusing to invalidate a symlinked config snapshot: $MW_CONFIG_SNAPSHOT_DIR" >&2
    return 1
  fi
  if tmp="$(mktemp -d "${MW_CONFIG_SNAPSHOT_DIR}.tmp.XXXXXX")"; then
    register_temp_file "$tmp"
    if {
      printf 'image_id=%s\nunavailable=the mounted config documents could not be captured\ndir_mode=0700\n' \
        "${image_id:-unavailable}" \
        >"$tmp/$MW_CONFIG_SNAPSHOT_IDENTITY" \
        && chmod 0700 "$tmp" \
        && chmod 0600 "$tmp/$MW_CONFIG_SNAPSHOT_IDENTITY"
    } && replace_config_snapshot "$tmp"; then
      log "invalidated the last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR (image ${image_id:-unknown}, no document captured)" >&2
      return 0
    fi
  fi
  if [ -d "$MW_CONFIG_SNAPSHOT_DIR" ] && remove_snapshot_tree "$MW_CONFIG_SNAPSHOT_DIR"; then
    log "removed the stale last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR (image ${image_id:-unknown}, no document captured)" >&2
    return 0
  fi
  log "WARNING: could not invalidate the last-good config snapshot in $MW_CONFIG_SNAPSHOT_DIR; it stays bound to its own image and is not used for a different rollback target" >&2
  return 1
}

snapshot_config() {
  if capture_config_snapshot; then
    return 0
  fi
  invalidate_config_snapshot "$snapshot_image_id" || true
  return 1
}

# A failed candidate may still be created or restarting after `up --wait`
# fails. Remove it before the compose reference is pointed back at the
# last-good image, so a later manual `up` cannot adopt it. A removal failure is
# logged, never fatal: the tag restore is still the recovery action.
discard_failed_candidate() {
  if ! run "${compose[@]}" rm -f -s "$MW_SERVICE" >/dev/null 2>&1; then
    log "WARNING: could not remove the failed $MW_SERVICE container; restoring the compose tag anyway" >&2
  fi
}

# The one failure-path owner for a compose reference a build or pull moved to a
# candidate that will not serve. It removes the failed candidate first and then
# restores the last-good reference; `restore_compose_tag` keeps the digest-pinned
# no-op and logs a failed restore as an error.
restore_last_good_reference() {
  local reason=$1
  discard_failed_candidate
  restore_compose_tag "$reason"
}

_rollback() {
  local override="" restored=0 snapshot_id canonical_snapshot_id canonical_rollback_id services
  local actual_id expected_id
  if [ "$have_rollback" != "1" ]; then
    log "no rollback image available; leaving the current container as-is" >&2
    return 1
  fi
  # `up` resolves the newly fast-forwarded compose file. If that file renamed or
  # removed the service, an override would either add a bare service or start
  # the candidate under the new name, so refuse before creating anything.
  services="$("${compose[@]}" config --services 2>/dev/null || true)"
  if ! printf '%s\n' "$services" | grep -qxF -- "$MW_SERVICE"; then
    log "ERROR: refusing to roll back $MW_SERVICE: the deployed compose file does not resolve or no longer defines that service; the previous image was not restored" >&2
    return 1
  fi
  # The snapshot tag must still name the id captured before the build. A release
  # that reused the rollback tag as its own `image:` (or a prune/collision) would
  # otherwise make the override start the candidate while this logged success.
  snapshot_id="$(docker image inspect --format '{{.Id}}' "$rollback_tag" 2>/dev/null || true)"
  canonical_snapshot_id="$(canonical_image_id "$snapshot_id")"
  canonical_rollback_id="$(canonical_image_id "$rollback_image_id")"
  if [ -z "$canonical_snapshot_id" ] || [ -z "$canonical_rollback_id" ] \
      || [ "$canonical_snapshot_id" != "$canonical_rollback_id" ]; then
    log "ERROR: refusing to roll back $MW_SERVICE: $rollback_tag no longer names the snapshot image $rollback_image_id (found ${snapshot_id:-nothing}); the previous image was not restored" >&2
    return 1
  fi
  # The old image must load the same documents it will run with. The last-good
  # snapshot is used when it exists; otherwise a first update already preflighted
  # the live document before stopping (rollback_preflight_guard), and this
  # repeat run names the same config cause instead of attempting a doomed start.
  if ! config_preflight "$rollback_image_id" rollback "$rollback_snapshot"; then
    return 1
  fi
  override="$(mktemp "${MW_STATE_FILE}.rollback.compose.XXXXXX")" || {
    log "ERROR: cannot create a compose override for the rollback" >&2
    return 1
  }
  register_temp_file "$override"
  if ! write_service_override "$override" "$rollback_tag" "$rollback_snapshot"; then
    log "ERROR: cannot write the rollback compose override" >&2
    return 1
  fi
  if [ -n "$rollback_snapshot" ]; then
    log "rolling back $MW_SERVICE to $rollback_tag (image $rollback_image_id, previous reference ${image_name:-unknown}, using the last-good config snapshot)" >&2
  else
    log "rolling back $MW_SERVICE to $rollback_tag (image $rollback_image_id, previous reference ${image_name:-unknown})" >&2
  fi
  # Keep the old compose reference usable for a later manual `up` of the old
  # checkout; the recreate itself is pinned by the override above.
  if ! run docker tag "$rollback_tag" "$image_name"; then
    log "WARNING: could not retag $image_name for a manual rollback; the override still pins $rollback_tag" >&2
  fi
  if compose_up --override "$override" --force-recreate --wait --wait-timeout "$MW_WAIT_TIMEOUT" "$MW_SERVICE"; then
    restored=1
  fi
  if [ "$restored" = "1" ]; then
    expected_id="$(canonical_image_id "$rollback_image_id")"
    actual_id="$(running_service_image_id)"
    if [ -n "$actual_id" ] && [ "$actual_id" != "$expected_id" ]; then
      log "ERROR: rollback started the wrong image for $MW_SERVICE: expected ${expected_id:-$rollback_image_id}, found $actual_id; reporting the rollback as failed" >&2
      return 1
    fi
    if [ -z "$actual_id" ]; then
      log "WARNING: could not read the recreated $MW_SERVICE container's image id; the rollback is not identity-verified" >&2
    fi
  fi
  if [ "$restored" != "1" ]; then
    log "ERROR: rollback also failed" >&2
    return 1
  fi
  log "rollback succeeded; still running ${old_rev:-the previous image} from $rollback_tag (image $rollback_image_id)" >&2
  # The successful recreate is pinned by the override, but the compose file the
  # next manual `up` resolves may have renamed its image reference. That
  # reference is still on the failed build candidate (`pull_name`); point it back
  # at the image that was just restored. Do not use restore_last_good_reference:
  # its discard_failed_candidate would remove the container just restored.
  restore_compose_tag "after the successful rollback" || true
  return 0
}

# Every failure path inside `_rollback` returns before its own retag of the
# compose reference. Restore the last-good reference once here, so a manual
# `docker compose up` after a failed rollback cannot start the failed candidate.
rollback() {
  if _rollback; then
    return 0
  fi
  restore_last_good_reference "after the failed rollback" || true
  return 1
}

stop_and_start() {
  log "stopping $MW_SERVICE (grace ${MW_STOP_TIMEOUT}s so the batcher and WAL drain)"
  if ! run "${compose[@]}" stop -t "$MW_STOP_TIMEOUT" "$MW_SERVICE"; then
    log "WARNING: stop failed; continuing to start (a missing container is harmless)" >&2
  fi
  log "starting $MW_SERVICE"
  compose_up --wait --wait-timeout "$MW_WAIT_TIMEOUT" "$MW_SERVICE"
}

check_health() {
  [ -n "$MW_HEALTH_URL" ] || return 0
  if [ "$MW_DRY_RUN" = "1" ]; then
    log "DRY-RUN: would check $health_origin"
    return 0
  fi
  log "checking $health_origin"
  curl -fsS --max-time 10 "$MW_HEALTH_URL" >/dev/null
}

# The image reference Compose resolves for this service: its own `image:`, or
# `<project>-<service>` for a build-only service (never the project's first
# service). Image mode pulls it; build mode pins the config preflight to the
# reference its build just tagged.
service_image() {
  "${compose[@]}" config --images "$MW_SERVICE" 2>/dev/null | head -n1 || true
}

# Validate the deployment's own mounted config with the candidate image's loader
# before anything is stopped, in both modes. The one-off container is created by
# Compose from the service definition, so it inherits exactly that service's
# mounts, env_file, user, and working directory (no mount or env list is
# repeated here), and a one-run override pins it to the image this tick is about
# to deploy: the pulled digest in image mode, the built tag in build mode. The
# checker imports the image's own config loader and validators, writes only
# inside its own container, opens no database, and imports no app entry point.
# A failure is a refusal, not a failed target: nothing is recorded, the running
# service and the marker are untouched, and the next tick retries as soon as the
# document is fixed. The optional stage ("deploy" by default, or "rollback")
# selects the two messages that describe what the refusal protected; the check
# itself is identical.
config_preflight() {
  local image=$1 stage=${2:-deploy} snapshot=${3:-} checker override="" output reason note rc=0
  local -a check
  checker="$MW_REPO/scripts/deploy/check_config.py"
  if [ ! -f "$checker" ]; then
    log "ERROR: config preflight is missing $checker; refusing to deploy $image" >&2
    return 1
  fi
  if [ -n "$snapshot" ] && { [ ! -d "$snapshot" ] || [ ! -f "$snapshot/app.yaml" ] || [ ! -f "$snapshot/models.yaml" ]; }; then
    log "ERROR: config snapshot $snapshot is incomplete; refusing to deploy $image" >&2
    return 1
  fi
  if [ "$MW_DRY_RUN" != "1" ]; then
    override="$(mktemp "${MW_STATE_FILE}.preflight.XXXXXX")" || {
      log "ERROR: cannot create a compose override for the config preflight" >&2
      return 1
    }
    register_temp_file "$override"
    # The explicit pull/build is authoritative. `up` gets `--pull never`; the
    # preflight uses the compose-file field because Compose v2.24 (the
    # documented minimum) has no `run --pull` flag. Either form overrides a
    # service-level `pull_policy: always`, so the check cannot re-pull a bare
    # previous image id or a local-only tag.
    if ! printf 'services:\n  %s:\n    image: %s\n    pull_policy: never\n' "$MW_SERVICE" "$image" >"$override"; then
      log "ERROR: cannot write the config preflight compose override" >&2
      return 1
    fi
  fi
  check=("${compose[@]}")
  if [ -n "$override" ]; then
    check+=(-f "$override")
  fi
  # A rollback preflight (and the matching recreate) runs with the last-good
  # config snapshot: the live document may already carry the new release's
  # required keys, which the older image refuses. The snapshot is mounted
  # read-only and selected by the loader's own absolute path overrides.
  if [ -n "$snapshot" ]; then
    check+=(
      -e "MW_APP_YAML=$MW_SNAPSHOT_MOUNT/app.yaml"
      -e "MW_MODELS_YAML=$MW_SNAPSHOT_MOUNT/models.yaml"
      -e "MW_AUDITS_YAML=$MW_SNAPSHOT_MOUNT/audits.yaml"
      -v "$snapshot:$MW_SNAPSHOT_MOUNT:ro"
    )
  fi
  check+=(run --rm --no-deps -T --entrypoint python3
    -e "MW_DATA_DIR=$MW_CONFIG_CHECK_DATA_DIR"
    -e MW_DISABLE_TESTS=1
    -v "$checker:/opt/modelwatcher-config-check.py:ro"
    "$MW_SERVICE" /opt/modelwatcher-config-check.py)
  if [ "$stage" = "rollback" ]; then
    log "validating the deployed config with $image before restoring $MW_SERVICE"
    note="the rollback was not attempted and the marker is unchanged"
  else
    log "validating the deployed config with $image before stopping $MW_SERVICE"
    note="$MW_SERVICE was not stopped and the marker is unchanged"
  fi
  if [ "$MW_DRY_RUN" = "1" ]; then
    run "${check[@]}"
    return 0
  fi
  # The checker is candidate code and this deadline is the only bound on it.
  # Exit 124 (timeout) and 137 (the --kill-after KILL) are refusals with a fixed
  # reason: the last stderr line of a killed compose client is progress noise,
  # not a cause. Every other non-zero status keeps the checker's own last line.
  # `--foreground` keeps the checker in this script's process group, so a TERM
  # to the updater reaches it too instead of leaving it holding the output pipe.
  output="$(timeout --foreground --kill-after=10 "$MW_CONFIG_CHECK_TIMEOUT" "${check[@]}" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
      reason="the config preflight exceeded ${MW_CONFIG_CHECK_TIMEOUT}s and was stopped"
    else
      reason="$(printf '%s\n' "$output" | awk 'NF { line = $0 } END { print line }' \
        | tr -d '\r' | cut -c1-"$MW_CONFIG_CHECK_REASON_MAX")"
    fi
    log "ERROR: config preflight failed for $image: ${reason:-the checker produced no reason}; $note" >&2
    return 1
  fi
  return 0
}

# A first update has no last-good snapshot, and an automatic rollback would
# otherwise be refused by an older image that cannot load the live document. In
# that case preflight the rollback target before anything is stopped: a refusal
# leaves the service running, names the config cause, and prints the save/restore
# procedure. MW_ALLOW_UNRECOVERABLE_ROLLBACK=1 is the explicit opt-in.
rollback_preflight_guard() {
  local image=$1
  [ -n "$image" ] || return 0
  [ -n "$rollback_snapshot" ] && return 0
  if [ "$MW_ALLOW_UNRECOVERABLE_ROLLBACK" = "1" ]; then
    log "WARNING: no last-good config snapshot exists and MW_ALLOW_UNRECOVERABLE_ROLLBACK=1; a failed start may not be automatically restorable" >&2
    return 0
  fi
  if config_preflight "$image" rollback; then
    return 0
  fi
  log "ERROR: refusing to update $MW_SERVICE: no last-good config snapshot exists and the rollback target $image cannot load the current document; $MW_SERVICE keeps running" >&2
  log "  save the pre-update config before editing it: copy the deployment's mounted config directory (for example config/ beside the compose file) and restore that copy if the update fails" >&2
  log "  set MW_ALLOW_UNRECOVERABLE_ROLLBACK=1 to update anyway (a failed start will not be automatically restorable)" >&2
  return 1
}

deploy_and_verify() {
  if ! stop_and_start; then
    log "ERROR: start failed" >&2
    # Only a successful rollback leaves a healthy service to protect; record
    # the commit so the next tick backs off instead of stopping it again. A
    # failed rollback leaves the service down and the gate retries immediately.
    if rollback; then
      record_failed_target "start failed"
    fi
    return 1
  fi
  if ! check_health; then
    log "ERROR: health check failed at $health_origin" >&2
    if rollback; then
      record_failed_target "health check failed at $health_origin"
    fi
    return 1
  fi
  return 0
}

# ---- image mode: rollback by image id -------------------------------------
# `pull` moves the compose tag to the new digest, so the rollback target is the
# running container's image id, captured before the pull. The container record
# has no RepoDigests; its Config.Image is the digest when the reference is
# digest-pinned, otherwise the digest is read from the image itself.
rollback_image_id=""
rollback_digest=""
rollback_reference=""
rollback_revision=""
rollback_marker=""

# A registry digest reference: safe reference characters, `@sha256:`, and
# exactly 64 lowercase hex. It is used only in log text, but the shape check
# also keeps a record from injecting terminal control or a forged log line.
is_digest() {
  local value=$1 hex
  case "$value" in
    ''|*[!A-Za-z0-9._:/@%+-]*) return 1 ;;
    *@sha256:*) ;;
    *) return 1 ;;
  esac
  hex=${value##*@sha256:}
  case "$hex" in
    ''|*[!0-9a-f]*) return 1 ;;
  esac
  [ "${#hex}" -eq 64 ]
}

# The container is the authority while it exists. After a crash between `stop`
# and `up` it does not, and the rollback record written before the stop is the
# only evidence of the image that was running. Every value is validated before
# it can reach a docker command; an unusable record is ignored once and leaves
# the caller on its existing "no previous image" path.
capture_from_rollback_record() {
  local line key value image_id="" digest=""
  [ -f "$MW_ROLLBACK_FILE" ] || return 0
  if [ -L "$MW_ROLLBACK_FILE" ]; then
    log "WARNING: ignoring symlinked rollback record $MW_ROLLBACK_FILE" >&2
    return 0
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    key=${line%%=*}
    value=${line#*=}
    case "$key" in
      previous_image_id) image_id=$value ;;
      previous_digest) digest=$value ;;
    esac
  done < "$MW_ROLLBACK_FILE"
  if [ -z "$image_id" ] || ! is_image_id "$image_id"; then
    log "WARNING: ignoring rollback record $MW_ROLLBACK_FILE: previous_image_id is missing or malformed" >&2
    return 0
  fi
  image_id="$(canonical_image_id "$image_id")"
  if [ -z "$image_id" ]; then
    log "WARNING: ignoring rollback record $MW_ROLLBACK_FILE: previous_image_id no longer resolves to a local image" >&2
    return 0
  fi
  rollback_image_id=$image_id
  if [ -n "$digest" ] && is_digest "$digest"; then
    rollback_digest=$digest
  fi
  log "using the rollback record's previous image $rollback_image_id (no running container)"
}

capture_image_rollback() {
  local container_id info digest revision raw_image_id
  rollback_image_id=""
  rollback_digest=""
  rollback_reference=""
  rollback_revision=""
  rollback_marker="$(cat "$MW_STATE_FILE" 2>/dev/null || true)"
  container_id="$("${compose[@]}" ps -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  if [ -z "$container_id" ]; then
    capture_from_rollback_record
    return 0
  fi
  # The container's own `.Image` is the local id that a rollback start will
  # actually use, and it is the identity snapshot_config records. Prefer it over
  # the compose image listing, which may be a shorter id; fall back only when the
  # inspect output has no usable id.
  raw_image_id="$(docker inspect --format '{{.Image}}' "$container_id" 2>/dev/null || true)"
  if [ -z "$raw_image_id" ]; then
    # Real `compose images -q` prints the full 64-hex id without `sha256:`.
    raw_image_id="$("${compose[@]}" images -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  fi
  rollback_image_id="$(canonical_image_id "$raw_image_id")"
  if [ -z "$rollback_image_id" ] && [ -n "$raw_image_id" ]; then
    log "WARNING: ignoring unusable rollback image id '$raw_image_id' for $MW_SERVICE" >&2
  fi
  rollback_reference="$(docker inspect --format '{{.Config.Image}}' "$container_id" 2>/dev/null || true)"
  [ -n "$rollback_image_id" ] || return 0
  info="$(docker image inspect --format "$IMAGE_IDENTITY_FORMAT" "$rollback_image_id" 2>/dev/null || true)"
  digest="${info%%|*}"
  revision="${info#*|}"
  if [ "$revision" = "$info" ]; then revision=""; fi
  rollback_revision="$revision"
  case "$rollback_reference" in
    *@sha256:*) rollback_digest="$rollback_reference" ;;
  esac
  if [ -z "$rollback_digest" ]; then
    rollback_digest="$digest"
  fi
  case "$rollback_digest" in
    *@sha256:*) ;;
    *) rollback_digest="" ;;
  esac
}

write_rollback_record() {
  local dir tmp
  [ -n "$rollback_image_id" ] || return 0
  dir="$(dirname "$MW_ROLLBACK_FILE")"
  if [ ! -d "$dir" ] || [ ! -w "$dir" ]; then
    log "ERROR: rollback record directory is missing or not writable: $dir" >&2
    return 1
  fi
  if [ -L "$MW_ROLLBACK_FILE" ]; then
    log "ERROR: refusing symlinked rollback record: $MW_ROLLBACK_FILE" >&2
    return 1
  fi
  tmp="$(mktemp "${MW_ROLLBACK_FILE}.XXXXXX")" || {
    log "ERROR: cannot create a temporary rollback record beside $MW_ROLLBACK_FILE" >&2
    return 1
  }
  register_temp_file "$tmp"
  if ! {
    {
      printf 'previous_image_id=%s\n' "$rollback_image_id"
      printf 'previous_digest=%s\n' "${rollback_digest:-$rollback_image_id}"
      printf 'compose_image=%s\n' "$pull_name"
      printf 'new_digest=%s\n' "$identity"
      printf 'previously_deployed=%s\n' "${rollback_marker:-none}"
    } >"$tmp" && mv -f "$tmp" "$MW_ROLLBACK_FILE"
  }; then
    log "ERROR: could not write the rollback record $MW_ROLLBACK_FILE" >&2
    return 1
  fi
}

restore_image_rollback() {
  local rollback_tag override="" restored=0 digest_reference=0
  local actual_id expected_id
  if [ -z "$rollback_image_id" ]; then
    log "no previous running image for $MW_SERVICE; cannot restore it" >&2
    return 1
  fi
  # The pull moved the compose reference to the failed candidate before the
  # deploy decision. Point it back at the last-good image before the config
  # preflight, so every early return below leaves a manual `up` on the previous
  # image, not on the candidate that just failed. The failed candidate is
  # removed first; the digest-pinned no-op is kept by restore_compose_tag.
  # A tag restore failure is logged by the helper; it must not abort the
  # rollback itself, whose override pins the rollback tag independently.
  restore_last_good_reference "before the rollback" || true
  # The restore target runs the same compose service and the same documents as
  # the candidate, so it must pass the same check. With a last-good snapshot it
  # is checked (and recreated) against that document; without one it uses the
  # live document, which rollback_preflight_guard already refused before the
  # stop if the old image could not load it. Refuse again here before any retag
  # or recreate: an image the documents cannot load would otherwise replace a
  # failed start with a second failed start.
  if ! config_preflight "$rollback_image_id" rollback "$rollback_snapshot"; then
    return 1
  fi
  rollback_tag="${MW_PROJECT}-${MW_SERVICE}:rollback"
  case "$pull_name" in *@*) digest_reference=1 ;; esac
  if [ "$digest_reference" = "1" ] || [ -n "$rollback_snapshot" ]; then
    # A digest reference cannot be retagged, and compose would keep resolving
    # it. The snapshot needs a one-run override too (its environment and mount
    # are not in the compose file). Point the override at a local tag for the
    # previous image.
    if ! run docker image tag "$rollback_image_id" "$rollback_tag"; then
      log "ERROR: could not tag previous image $rollback_image_id as $rollback_tag" >&2
      return 1
    fi
    override="$(mktemp "${MW_ROLLBACK_FILE}.compose.XXXXXX")" || {
      log "ERROR: cannot create a compose override for the rollback" >&2
      return 1
    }
    register_temp_file "$override"
    if ! write_service_override "$override" "$rollback_tag" "$rollback_snapshot"; then
      log "ERROR: cannot write the rollback compose override" >&2
      return 1
    fi
    if [ "$digest_reference" = "0" ]; then
      run docker image tag "$rollback_image_id" "$pull_name" \
        || log "WARNING: could not retag $pull_name for a manual rollback; the override still pins $rollback_tag" >&2
    fi
    if [ -n "$rollback_snapshot" ]; then
      log "restoring previous image $rollback_image_id as $rollback_tag (revision ${rollback_revision:-unknown}; using the last-good config snapshot)" >&2
    else
      log "restoring previous image $rollback_image_id as $rollback_tag (revision ${rollback_revision:-unknown}; the compose reference is digest-pinned)" >&2
    fi
    if compose_up --override "$override" --force-recreate --wait --wait-timeout "$MW_WAIT_TIMEOUT" "$MW_SERVICE"; then
      restored=1
    fi
  else
    if ! run docker image tag "$rollback_image_id" "$pull_name"; then
      log "ERROR: could not tag previous image $rollback_image_id as $pull_name" >&2
      return 1
    fi
    log "restoring previous image $rollback_image_id as $pull_name (revision ${rollback_revision:-unknown})" >&2
    if compose_up --force-recreate --wait --wait-timeout "$MW_WAIT_TIMEOUT" "$MW_SERVICE"; then
      restored=1
    fi
  fi
  if [ "$restored" = "1" ]; then
    expected_id="$(canonical_image_id "$rollback_image_id")"
    actual_id="$(running_service_image_id)"
    if [ -n "$actual_id" ] && [ "$actual_id" != "$expected_id" ]; then
      log "ERROR: the restored $MW_SERVICE container is not running the captured rollback image $rollback_image_id (found $actual_id); reporting the rollback as failed" >&2
      restore_compose_tag "after the rollback image mismatch" || true
      return 1
    fi
    if [ -z "$actual_id" ]; then
      log "WARNING: could not read the restored $MW_SERVICE container's image id; the rollback recreate is not identity-verified" >&2
    fi
  fi
  if [ "$restored" != "1" ]; then
    log "ERROR: could not recreate $MW_SERVICE with the previous image" >&2
    return 1
  fi
  if ! check_health; then
    log "ERROR: the restored $MW_SERVICE container is not healthy at $health_origin" >&2
    return 1
  fi
  return 0
}

# The pull moves a tag reference to the candidate before the deploy decision
# runs, so a candidate this tick will not deploy would otherwise stay reachable
# through that tag: a later manual `docker compose up` would start it. Put the
# tag back on the image that was running when the tick started, naming the
# reason in the log. A digest-pinned reference cannot be retagged, and the
# original reference still names the image the operator chose, so there is
# nothing to restore there.
restore_compose_tag() {
  local reason=$1
  case "$pull_name" in
    *@*)
      compose_tag_moved=0
      log "the compose reference $pull_name is digest-pinned; no tag to restore $reason"
      return 0 ;;
  esac
  if [ -z "$rollback_image_id" ] || ! is_image_id "$rollback_image_id"; then
    compose_tag_moved=0
    log "no captured previous image is available to restore $pull_name $reason"
    return 0
  fi
  if ! run docker image tag "$rollback_image_id" "$pull_name"; then
    log "ERROR: could not restore the compose tag $pull_name to $rollback_image_id $reason" >&2
    return 1
  fi
  compose_tag_moved=0
  log "restored the compose tag $pull_name to $rollback_image_id $reason"
  return 0
}

finish_image_rollback() {
  local previous="${rollback_digest:-$rollback_image_id}" marker_note=""
  if [ -z "$previous" ]; then
    log "no previous image is available (deployed marker ${rollback_marker:-none}); the marker is unchanged and the next tick retries" >&2
    return 0
  fi
  if [ -n "$rollback_marker" ] && [ "$rollback_marker" != "$previous" ]; then
    marker_note=", previously deployed $rollback_marker"
  fi
  if restore_image_rollback; then
    log "rolled back to $previous from $identity$marker_note (revision ${rollback_revision:-unknown}, marker unchanged, next tick retries)" >&2
  else
    log "ERROR: rollback to $previous failed for $identity$marker_note (revision ${rollback_revision:-unknown}, marker unchanged, next tick retries)" >&2
  fi
}

deploy_image_and_verify() {
  if ! stop_and_start; then
    log "ERROR: start failed for $identity" >&2
    finish_image_rollback
    record_failed_target "start failed"
    return 1
  fi
  if ! check_health; then
    log "ERROR: health check failed at $health_origin for $identity" >&2
    finish_image_rollback
    record_failed_target "health check failed at $health_origin"
    return 1
  fi
  return 0
}

write_marker() {
  local value="$1" tmp
  tmp="$(mktemp "${MW_STATE_FILE}.XXXXXX")" || {
    log "ERROR: cannot create a temporary marker beside $MW_STATE_FILE" >&2
    exit 1
  }
  register_temp_file "$tmp"
  if ! { printf '%s\n' "$value" >"$tmp" && mv -f "$tmp" "$MW_STATE_FILE"; }; then
    log "ERROR: could not write the deploy marker $MW_STATE_FILE" >&2
    exit 1
  fi
}

# ---- failed-target backoff (both modes) ------------------------------------
# One record, one key=value per line, atomically replaced:
#   target_digest=<failed registry digest (image mode) or commit (build mode)>
#   attempts=<consecutive failures for that target>
#   next_eligible_epoch=<unix time before which it must not be retried>
#   last_error=<single-line, bounded reason>
failed_target=""
failed_attempts=0
failed_next_eligible=0
failed_last_error=""

read_failure_record() {
  local line key value
  failed_target=""
  failed_attempts=0
  failed_next_eligible=0
  failed_last_error=""
  [ -f "$MW_FAILED_FILE" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    key=${line%%=*}
    value=${line#*=}
    case "$key" in
      target_digest) failed_target=$value ;;
      attempts) case "$value" in ''|*[!0-9]*) ;; *) failed_attempts=$value ;; esac ;;
      next_eligible_epoch) case "$value" in ''|*[!0-9]*) ;; *) failed_next_eligible=$value ;; esac ;;
      last_error) failed_last_error=$value ;;
    esac
  done < "$MW_FAILED_FILE"
}

write_failure_record() {
  local target=$1 attempts=$2 next=$3 error=$4 dir tmp
  dir="$(dirname "$MW_FAILED_FILE")"
  if [ ! -d "$dir" ] || [ ! -w "$dir" ]; then
    log "ERROR: failure record directory is missing or not writable: $dir" >&2
    return 1
  fi
  if [ -L "$MW_FAILED_FILE" ]; then
    log "ERROR: refusing symlinked failure record: $MW_FAILED_FILE" >&2
    return 1
  fi
  tmp="$(mktemp "${MW_FAILED_FILE}.XXXXXX")" || {
    log "ERROR: cannot create a temporary failure record beside $MW_FAILED_FILE" >&2
    return 1
  }
  register_temp_file "$tmp"
  if ! {
    {
      printf 'target_digest=%s\n' "$target"
      printf 'attempts=%s\n' "$attempts"
      printf 'next_eligible_epoch=%s\n' "$next"
      printf 'last_error=%s\n' "$error"
    } >"$tmp" && mv -f "$tmp" "$MW_FAILED_FILE"
  }; then
    log "ERROR: could not write the failure record $MW_FAILED_FILE" >&2
    return 1
  fi
}

# Exponential backoff, capped: min(base * 2**(attempts-1), cap). The loop never
# multiplies past the cap, so a large attempt count cannot overflow the shell's
# integer arithmetic. A base of 0 disables the backoff.
backoff_delay() {
  local attempts=$1 delay
  if [ "$MW_RETRY_BASE_SECONDS" -le 0 ]; then
    printf '0'
    return 0
  fi
  delay=$MW_RETRY_BASE_SECONDS
  while [ "$attempts" -gt 1 ] && [ "$delay" -lt "$MW_RETRY_MAX_SECONDS" ]; do
    delay=$((delay * 2))
    attempts=$((attempts - 1))
  done
  if [ "$delay" -gt "$MW_RETRY_MAX_SECONDS" ]; then
    delay=$MW_RETRY_MAX_SECONDS
  fi
  printf '%s' "$delay"
}

record_failed_target() {
  local reason=$1 attempts delay next error
  read_failure_record
  if [ "$failed_target" = "$identity" ]; then
    attempts=$((failed_attempts + 1))
  else
    # A changed target is a new release: its retry budget starts over.
    attempts=1
  fi
  delay="$(backoff_delay "$attempts")"
  next=$(( $(date +%s) + delay ))
  error="$(printf '%s' "$reason" | tr '\r\n' '  ' | cut -c1-"$MW_FAILURE_ERROR_MAX")"
  log "recording failed target $identity (attempt $attempts, next attempt in ${delay}s)" >&2
  write_failure_record "$identity" "$attempts" "$next" "$error" \
    || log "WARNING: the failed target was not recorded; the next tick retries immediately" >&2
}

# Returns 1 (and logs one line) while the target is the recorded failed target,
# its backoff has not expired, and the service it is protecting is actually up
# and healthy. Callers exit 0 without stop/up only in that case: a failed first
# start leaves no container, and a running container that fails the health check
# would otherwise stay down or unhealthy for the whole window.
failed_target_backoff_gate() {
  local now remaining until
  [ "$MW_DRY_RUN" = "1" ] && return 0
  [ "$MW_FORCE" = "1" ] && return 0
  read_failure_record
  [ -n "$failed_target" ] || return 0
  [ "$failed_target" = "$identity" ] || return 0
  now="$(date +%s)"
  [ "$failed_next_eligible" -gt "$now" ] || return 0
  # Cheap exits stay cheap: the container and health probes only run for a
  # target that is otherwise inside its backoff window.
  if ! service_running; then
    log "$MW_SERVICE is not running; retrying now"
    return 0
  fi
  if [ -n "$MW_HEALTH_URL" ] && ! check_health; then
    log "$MW_SERVICE is running but not healthy at $health_origin; retrying now"
    return 0
  fi
  remaining=$((failed_next_eligible - now))
  until="$(date -u -d "@$failed_next_eligible" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
  [ -n "$until" ] || until="epoch $failed_next_eligible"
  log "$identity failed $failed_attempts time(s) (last error: ${failed_last_error:-unknown}); backing off ${remaining}s until $until (MW_FORCE=1 retries now)"
  return 1
}

# A SIGKILL cannot run the cleanup trap. Recovery runs before either mode's
# "already deployed" fast path (see the single call above the mode branches).

identity=""
image_revision=""
if [ "$image_mode" = "1" ]; then
  # The compose service's own image reference (not the first service's).
  pull_name="$(service_image)"
  [ -n "$pull_name" ] || die "cannot resolve the image for $MW_SERVICE from the compose file"
  # Capture before the pull moves the compose tag. Nothing is stopped yet, so
  # a pull or marker failure leaves the running container untouched.
  capture_image_rollback
  log "pulling $MW_SERVICE ($pull_name)"
  if [ "$MW_DRY_RUN" = "1" ]; then
    run "${compose[@]}" pull --policy always "$MW_SERVICE"
    identity="$pull_name"
  else
    # From the moment the pull client starts, it can move the service tag. Set
    # the guard before the command, not after it: a trappable signal delivered
    # while the client is finishing still has to restore the previous
    # reference, and the command's success cannot be observed in that window.
    compose_tag_moved=1
    if ! pull_output="$("${compose[@]}" pull --policy always "$MW_SERVICE" 2>&1)"; then
      compose_tag_moved=0
      printf '%s\n' "$pull_output" >&2
      log "ERROR: pull failed; $MW_SERVICE keeps running the previous image" >&2
      exit 1
    fi
    if [ -n "$pull_output" ]; then printf '%s\n' "$pull_output"; fi
    skipped="$(printf '%s\n' "$pull_output" | grep -iE 'no image to be pulled|skipped' | head -n1 || true)"
    if [ -n "$skipped" ]; then
      # A skipped pull did not move the tag, so the guard is cleared before the
      # refusal; only a successful pull reaches the paths below with it set.
      # `--policy always` overrides a service-level `pull_policy: never`/`build`
      # (N1), so this now means the service genuinely has no registry image
      # (a build-only service), not that the operator's policy skipped it.
      compose_tag_moved=0
      die "image mode needs a registry-backed image for service '$MW_SERVICE' in $MW_COMPOSE_FILE: docker compose pull --policy always reported '$skipped'. Use an 'image: registry/repo:tag' reference (no build:), or --mode build for a local build."
    fi
    # The deployed identity is the registry digest, never a local image id. A
    # build-only service has no RepoDigests and must not be restarted as if a
    # new release had been pulled. The same inspect returns the revision label.
    image_inspect_rc=0
    image_info="$(docker image inspect --format "$IMAGE_IDENTITY_FORMAT" "$pull_name" 2>/dev/null)" \
      || image_inspect_rc=$?
    if [ "$image_inspect_rc" -ne 0 ]; then
      # A failed inspect is not evidence that the pull did not move the tag.
      # Restore like every other post-pull refusal instead of clearing the
      # guard and calling the unreadable image "local-only".
      restore_compose_tag "after the unreadable image identity" || true
      # A daemon/inspect failure is an operational failure, not a usage or
      # configuration error: the header reserves 2 for usage/config and 1 for
      # refused/failed.
      log "ERROR: image mode could not read the image identity for service '$MW_SERVICE' in $MW_COMPOSE_FILE: docker image inspect '$pull_name' exited $image_inspect_rc. The pull may already have moved the compose reference; check the daemon and retry." >&2
      exit 1
    fi
    identity="${image_info%%|*}"
    image_revision="${image_info#*|}"
    if [ "$image_revision" = "$image_info" ]; then image_revision=""; fi
    if [ -z "$identity" ]; then
      # The pull succeeded; whether the image is local-only or its digest is
      # missing, the reference may name the pulled candidate and must be put
      # back. restore_compose_tag clears the guard (and says why) when there
      # is no captured previous image to restore.
      restore_compose_tag "after the missing image digest" || true
      die "image mode needs a registry-backed image for service '$MW_SERVICE' in $MW_COMPOSE_FILE: '$pull_name' has no RepoDigests (a local-only build). Use an 'image: registry/repo:tag' reference (no build:), or --mode build for a local build."
    fi
    case "$identity" in
      *@*) ;;
      *) restore_compose_tag "after the non-digest image identity" || true
         die "image mode resolved '$pull_name' to '$identity' for service '$MW_SERVICE' in $MW_COMPOSE_FILE, not a registry digest; use an 'image: registry/repo:tag' reference, or --mode build for a local build." ;;
    esac
    deployed_rev="$(cat "$MW_STATE_FILE" 2>/dev/null || true)"
    # The marker holds the registry digest (`repo@sha256:...`). A legacy bare
    # image id (`sha256:...`) never matches that shape, so it falls through and
    # is replaced after the deploy instead of short-circuiting as deployed.
    if [ "$deployed_rev" = "$identity" ] && [ "$MW_FORCE" != "1" ]; then
      if service_running; then
        # This tick pulled the digest that is already deployed and serving, so
        # the reference legitimately names the running candidate; do not let the
        # EXIT cleanup restore the previous image over it.
        compose_tag_moved=0
        # A record is only useful while a release is pending; a kill between the
        # marker write and the cleanup must not leave it behind forever.
        rm -f "$MW_ROLLBACK_FILE" || log "WARNING: could not remove the stale rollback record $MW_ROLLBACK_FILE" >&2
        rm -f "$MW_FAILED_FILE" || log "WARNING: could not remove the stale failure record $MW_FAILED_FILE" >&2
        log "already deployed $identity (revision ${image_revision:-unknown})"
        exit 0
      fi
      # The digest is unchanged but nothing is serving it. A removed or stopped
      # container is not "already deployed"; fall through to preflight, start,
      # and the health check so this tick repairs it.
      log "already deployed $identity (revision ${image_revision:-unknown}) but $MW_SERVICE is not running; recreating it"
    fi
    # The target is known and it is not the deployed one. While it is the
    # recorded failed target and its backoff has not expired, do not touch the
    # service: a persistently bad release must not bounce the healthy container
    # on every timer tick. Exit 0 is the existing "nothing to do" path.
    if ! failed_target_backoff_gate; then
      # The pull above moved a tag reference to the failed candidate. Restore
      # it before the "nothing to do" exit: the whole backoff window must not
      # leave a manual `docker compose up` pointed at the image that just
      # failed. A failed restore must not turn this into a quiet success.
      restore_compose_tag "after the failed-target backoff"
      exit 0
    fi
    # The candidate is pulled; validate the deployment's mounted config with its
    # loader before the rollback record or any stop, so a release the new image
    # would refuse at startup cannot take the running service down.
    if ! config_preflight "$identity"; then
      # The pull already moved a tag reference to the refused candidate; put it
      # back before exiting so a later manual `docker compose up` cannot start
      # it. This never stops, recreates, or rewrites the marker.
      restore_compose_tag "after the refused preflight"
      exit 1
    fi
    # Decide once, before the stop, which document the rollback will use: the
    # last-good snapshot only when it belongs to the rollback target, otherwise
    # the live document. The guard, the rollback preflight, and the recreate all
    # read this one value.
    select_rollback_snapshot "$rollback_image_id"
    # The rollback target will run with the last-good snapshot when one exists;
    # otherwise refuse this first update now, while the service is still up, if
    # the old image cannot load the live document.
    if ! rollback_preflight_guard "$rollback_image_id"; then
      restore_compose_tag "after the refused rollback preflight"
      exit 1
    fi
  fi
  if [ -n "$rollback_image_id" ]; then
    log "rollback target: ${rollback_digest:-$rollback_image_id} (image $rollback_image_id, revision ${rollback_revision:-unknown})"
  else
    log "no previous running image for $MW_SERVICE; a failed start cannot be rolled back"
  fi
  if [ "$MW_DRY_RUN" != "1" ]; then
    if ! write_rollback_record; then
      # The pull already moved the tag; the service is still the previous image.
      restore_compose_tag "after the rollback record failure" || true
      exit 2
    fi
  fi
else
  identity="$new_rev"
  # A new commit is a new target: clear the previous failed-target record and
  # start its retry budget over. While HEAD is still the failed commit and the
  # rolled-back service is healthy, the same gate image mode uses leaves it
  # alone instead of stopping it on every timer tick.
  read_failure_record
  if [ -n "$failed_target" ] && [ "$failed_target" != "$identity" ]; then
    rm -f "$MW_FAILED_FILE" || log "WARNING: could not clear the stale failure record $MW_FAILED_FILE" >&2
    log "cleared the failed-target record for $failed_target (deploying $identity)" >&2
  fi
  if ! failed_target_backoff_gate; then
    exit 0
  fi
  snapshot_rollback
  # Resolve the reference the build will tag, so the config preflight pins the
  # image Compose is about to run (a build-only service resolves to
  # <project>-<service>).
  pull_name="$(service_image)"
  [ -n "$pull_name" ] || die "cannot resolve the image for $MW_SERVICE from the compose file"
  log "building $MW_SERVICE"
  # The build tags the service reference as its last action. Set the guard
  # before the command so a trappable signal at completion restores the
  # previous reference; a failed build did not tag, so its branch clears it.
  compose_tag_moved=1
  if ! run "${compose[@]}" build "$MW_SERVICE"; then
    compose_tag_moved=0
    log "ERROR: build failed; $MW_SERVICE keeps running the previous image" >&2
    exit 1
  fi
  # The candidate is built; validate the deployment's mounted config with its
  # loader before the stop, so a release the new image would refuse at startup
  # cannot take the running service down. The build moved the service tag to the
  # candidate; every refusal while the previous service is still running puts
  # the tag back so a later manual `up` cannot start the refused candidate.
  if ! config_preflight "$pull_name"; then
    restore_compose_tag "after the refused build preflight"
    exit 1
  fi
  select_rollback_snapshot "$rollback_image_id"
  if ! rollback_preflight_guard "$rollback_image_id"; then
    restore_compose_tag "after the refused build rollback preflight"
    exit 1
  fi
fi

if [ "$image_mode" = "1" ]; then
  deploy_image_and_verify || exit 1
else
  deploy_and_verify || exit 1
fi

# The verified candidate is now the intended reference; the marker write that
# follows is the only remaining step, and a signal there leaves the next tick
# rebuilding rather than restoring the previous image.
compose_tag_moved=0

if [ "$MW_DRY_RUN" = "1" ]; then
  log "dry-run complete: would deploy $identity ($MW_MODE)"
  exit 0
fi

write_marker "$identity"
if [ "$image_mode" = "1" ]; then
  rm -f "$MW_ROLLBACK_FILE" || log "WARNING: could not remove the rollback record $MW_ROLLBACK_FILE" >&2
fi
rm -f "$MW_FAILED_FILE" || log "WARNING: could not remove the failure record $MW_FAILED_FILE" >&2
# The running image has just passed its start and health verification; this is
# the last-good document an automatic rollback must restore. The snapshot is
# bound to the running image id; a failed capture invalidates the previous one,
# so a later tick never trusts a document that belongs to an older image.
snapshot_config || log "WARNING: the last-good config snapshot was not updated; the previous snapshot is not usable for this image" >&2
if [ "$image_mode" = "1" ]; then
  log "deployed $identity ($MW_MODE, revision ${image_revision:-unknown})"
else
  log "deployed $(git_logged rev-parse --short HEAD) ($MW_MODE)"
fi
