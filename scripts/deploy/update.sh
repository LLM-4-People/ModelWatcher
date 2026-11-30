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
# image; the marker is written only after success.
#
# Driven by scripts/deploy/install.sh. Every value below has one owner: the
# caller's environment (or the default in this file). No host-specific paths.
#
# Exit codes: 0 = up to date, deployed, or deliberately waiting (CI pending or
# a concurrent tick); 1 = refused/failed (the old container is kept where
# possible); 2 = usage/configuration error.
set -euo pipefail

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

case "$MW_MODE" in build|image) ;; *) die "MW_MODE must be build or image" ;; esac
if [ "$MW_MODE" = "image" ] && [ "$MW_BRANCH" != "-" ]; then
  die "MW_MODE=image deploys an image digest and requires MW_BRANCH=- (got '$MW_BRANCH')"
fi
case "$MW_STOP_TIMEOUT" in ''|*[!0-9]*) die "MW_STOP_TIMEOUT must be a whole number of seconds" ;; esac
case "$MW_WAIT_TIMEOUT" in ''|*[!0-9]*) die "MW_WAIT_TIMEOUT must be a whole number of seconds" ;; esac
[ -d "$MW_REPO/.git" ] || die "MW_REPO is not a git checkout: $MW_REPO"
[ -f "$MW_COMPOSE_FILE" ] || die "compose file not found: $MW_COMPOSE_FILE"
command -v flock >/dev/null || die "flock is required"

# Normalize before deriving paths: the marker/lock live under the checkout and
# the script changes directory below, so a relative MW_REPO would resolve twice.
MW_REPO="$(readlink -f "$MW_REPO")"
MW_COMPOSE_FILE="$(readlink -f "$MW_COMPOSE_FILE")"
: "${MW_LOCK_FILE:=$MW_REPO/.git/modelwatcher-update.lock}"
: "${MW_STATE_FILE:=$MW_REPO/.git/modelwatcher-update.deployed}"

if [ "$MW_REQUIRE_CI" = "1" ] && [ -n "$MW_GITHUB_REPO" ] && [ "$MW_BRANCH" != "-" ]; then
  command -v python3 >/dev/null || die "python3 is required for the CI gate"
fi
if [ -n "$MW_HEALTH_URL" ] || { [ "$MW_REQUIRE_CI" = "1" ] && [ -n "$MW_GITHUB_REPO" ] && [ "$MW_BRANCH" != "-" ]; }; then
  command -v curl >/dev/null || die "curl is required for the CI gate and health check"
fi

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

cd "$MW_REPO" || die "cannot enter $MW_REPO"

compose=(docker compose --project-directory "$(dirname "$MW_COMPOSE_FILE")" \
  -p "$MW_PROJECT" -f "$MW_COMPOSE_FILE")

run() {
  if [ "$MW_DRY_RUN" = "1" ]; then
    printf 'DRY-RUN:'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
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

if [ "$image_mode" = "0" ]; then
  old_rev="$(git rev-parse HEAD)" || die "cannot resolve HEAD in $MW_REPO"
  if [ "$MW_BRANCH" != "-" ]; then
    if ! run git fetch --quiet --prune origin "$MW_BRANCH"; then
      log "ERROR: git fetch origin/$MW_BRANCH failed; refusing to update" >&2
      exit 1
    fi
    if ! new_rev="$(git rev-parse --verify --quiet "origin/$MW_BRANCH")"; then
      log "ERROR: origin/$MW_BRANCH does not resolve; fetch it first or check MW_BRANCH" >&2
      exit 1
    fi
  else
    new_rev="$old_rev"
  fi

  # A deployment checkout may only move forward to the fetched commit. Local
  # commits, a reset onto an unrelated branch, or a rewritten origin would
  # otherwise stay live while the marker short-circuit reported success.
  if [ "$MW_BRANCH" != "-" ] && ! git merge-base --is-ancestor "$old_rev" "$new_rev"; then
    log "ERROR: HEAD $old_rev is not an ancestor of origin/$MW_BRANCH $new_rev (local commits or a rewritten branch); refusing to update" >&2
    exit 1
  fi

  # A dirty tracked tree means the checkout is not a pure deployment copy.
  # Refuse even when the marker matches: with a bind mount those edits are live,
  # and with an image build they were baked into the running release.
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    log "ERROR: tracked files are modified in $MW_REPO; refusing to update" >&2
    git status --short --untracked-files=no | sed 's/^/  /' >&2
    exit 1
  fi

  deployed_rev="$(cat "$MW_STATE_FILE" 2>/dev/null || true)"
  if [ "$deployed_rev" = "$new_rev" ] && [ "$old_rev" = "$new_rev" ] && [ "$MW_FORCE" != "1" ]; then
    log "already deployed $new_rev"
    exit 0
  fi
  # A failed build/start leaves HEAD at new_rev but the marker behind, so the
  # next tick retries the build instead of reporting "up to date" forever.
  if [ "$old_rev" = "$new_rev" ]; then
    log "retrying deployment of $new_rev (last success: ${deployed_rev:-none})"
  fi

  # A commit is deployable only after its CI run succeeded. Waiting is not a
  # failure: the timer retries, and nothing is merged or built meanwhile.
  if [ "$MW_REQUIRE_CI" = "1" ] && [ -n "$MW_GITHUB_REPO" ] && [ "$MW_BRANCH" != "-" ]; then
    api="https://api.github.com/repos/$MW_GITHUB_REPO/actions/workflows/$MW_CI_WORKFLOW/runs?head_sha=$new_rev&per_page=1"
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
    if ! run git merge --ff-only --quiet "origin/$MW_BRANCH"; then
      log "ERROR: fast-forward to $new_rev failed (an untracked file would be overwritten, or the checkout diverged); refusing to deploy" >&2
      exit 1
    fi
    if [ "$MW_DRY_RUN" != "1" ] && [ "$(git rev-parse HEAD)" != "$new_rev" ]; then
      log "ERROR: HEAD is $(git rev-parse --short HEAD) after the merge, expected $new_rev; refusing to deploy" >&2
      exit 1
    fi
  fi
fi

# Snapshot the service's own running image for a rollback. `config --images`
# without a service lists every service in project order, so the container's
# Config.Image is the authority for which reference `up` will use.
snapshot_rollback() {
  local image_id container_id
  image_id="$("${compose[@]}" images -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  container_id="$("${compose[@]}" ps -q "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  image_name=""
  if [ -n "$container_id" ]; then
    image_name="$(docker inspect --format '{{.Config.Image}}' "$container_id" 2>/dev/null || true)"
  fi
  case "$image_name" in
    ""|sha256:*|*@*) image_name="" ;;
  esac
  rollback_tag="${MW_PROJECT}-${MW_SERVICE}:rollback"
  have_rollback=0
  if [ -n "$image_id" ] && [ -n "$image_name" ]; then
    if run docker tag "$image_id" "$rollback_tag"; then
      have_rollback=1
    else
      log "WARNING: could not snapshot $image_name for rollback; a failed start will not be reverted" >&2
    fi
  else
    log "no previous running image for $MW_SERVICE; a failed start cannot be rolled back"
  fi
}

rollback() {
  if [ "$have_rollback" != "1" ]; then
    log "no rollback image available; leaving the current container as-is" >&2
    return 1
  fi
  log "rolling back $MW_SERVICE to $rollback_tag ($image_name)" >&2
  if run docker tag "$rollback_tag" "$image_name" \
    && run "${compose[@]}" up -d --no-deps --wait --wait-timeout "$MW_WAIT_TIMEOUT" "$MW_SERVICE"; then
    log "rollback succeeded; still running ${old_rev:-the previous image}" >&2
    return 0
  fi
  log "ERROR: rollback also failed" >&2
  return 1
}

deploy_and_verify() {
  log "stopping $MW_SERVICE (grace ${MW_STOP_TIMEOUT}s so the batcher and WAL drain)"
  if ! run "${compose[@]}" stop -t "$MW_STOP_TIMEOUT" "$MW_SERVICE"; then
    log "WARNING: stop failed; continuing to start (a missing container is harmless)" >&2
  fi
  log "starting $MW_SERVICE"
  if ! run "${compose[@]}" up -d --no-deps --wait --wait-timeout "$MW_WAIT_TIMEOUT" "$MW_SERVICE"; then
    log "ERROR: start failed" >&2
    rollback || true
    return 1
  fi
  if [ -n "$MW_HEALTH_URL" ]; then
    if [ "$MW_DRY_RUN" = "1" ]; then
      log "DRY-RUN: would check $MW_HEALTH_URL"
    else
      log "checking $MW_HEALTH_URL"
      if ! curl -fsS --max-time 10 "$MW_HEALTH_URL" >/dev/null; then
        log "ERROR: health check failed at $MW_HEALTH_URL" >&2
        rollback || true
        return 1
      fi
    fi
  fi
  return 0
}

write_marker() {
  local value="$1" tmp
  tmp="$(mktemp "${MW_STATE_FILE}.XXXXXX")" || {
    log "ERROR: cannot create a temporary marker beside $MW_STATE_FILE" >&2
    exit 1
  }
  if ! { printf '%s\n' "$value" >"$tmp" && mv -f "$tmp" "$MW_STATE_FILE"; }; then
    rm -f "$tmp"
    log "ERROR: could not write the deploy marker $MW_STATE_FILE" >&2
    exit 1
  fi
}

identity=""
if [ "$image_mode" = "1" ]; then
  # The compose service's own image reference (not the first service's).
  pull_name="$("${compose[@]}" config --images "$MW_SERVICE" 2>/dev/null | head -n1 || true)"
  [ -n "$pull_name" ] || die "cannot resolve the image for $MW_SERVICE from the compose file"
  log "pulling $MW_SERVICE ($pull_name)"
  if [ "$MW_DRY_RUN" = "1" ]; then
    run "${compose[@]}" pull "$MW_SERVICE"
    identity="$pull_name"
  else
    if ! pull_output="$("${compose[@]}" pull "$MW_SERVICE" 2>&1)"; then
      printf '%s\n' "$pull_output" >&2
      log "ERROR: pull failed; $MW_SERVICE keeps running the previous image" >&2
      exit 1
    fi
    if [ -n "$pull_output" ]; then printf '%s\n' "$pull_output"; fi
    skipped="$(printf '%s\n' "$pull_output" | grep -iE 'no image to be pulled|skipped' | head -n1 || true)"
    if [ -n "$skipped" ]; then
      die "image mode needs a registry-backed image for service '$MW_SERVICE' in $MW_COMPOSE_FILE: docker compose pull reported '$skipped'. Use an 'image: registry/repo:tag' reference (no build:), or --mode build for a local build."
    fi
    # The deployed identity is the registry digest, never a local image id. A
    # build-only service has no RepoDigests and must not be restarted as if a
    # new release had been pulled.
    identity="$(docker image inspect --format '{{index .RepoDigests 0}}' "$pull_name" 2>/dev/null || true)"
    if [ -z "$identity" ]; then
      die "image mode needs a registry-backed image for service '$MW_SERVICE' in $MW_COMPOSE_FILE: '$pull_name' has no RepoDigests (a local-only build). Use an 'image: registry/repo:tag' reference (no build:), or --mode build for a local build."
    fi
    case "$identity" in
      *@*) ;;
      *) die "image mode resolved '$pull_name' to '$identity' for service '$MW_SERVICE' in $MW_COMPOSE_FILE, not a registry digest; use an 'image: registry/repo:tag' reference, or --mode build for a local build." ;;
    esac
    deployed_rev="$(cat "$MW_STATE_FILE" 2>/dev/null || true)"
    if [ "$deployed_rev" = "$identity" ] && [ "$MW_FORCE" != "1" ]; then
      log "already deployed $identity"
      exit 0
    fi
  fi
  snapshot_rollback
else
  snapshot_rollback
  log "building $MW_SERVICE"
  if ! run "${compose[@]}" build "$MW_SERVICE"; then
    log "ERROR: build failed; $MW_SERVICE keeps running the previous image" >&2
    exit 1
  fi
  identity="$new_rev"
fi

deploy_and_verify || exit 1

if [ "$MW_DRY_RUN" = "1" ]; then
  log "dry-run complete: would deploy $identity ($MW_MODE)"
  exit 0
fi

write_marker "$identity"
if [ "$image_mode" = "1" ]; then
  log "deployed $identity ($MW_MODE)"
else
  log "deployed $(git rev-parse --short HEAD) ($MW_MODE)"
fi
