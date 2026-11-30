#!/usr/bin/env bash
# Install the zero-touch ModelWatcher updater as a systemd timer.
#
# One-time host setup. It writes two units, runs the first update synchronously
# (so the switch to the new release is visible), then leaves a timer that
# re-runs scripts/deploy/update.sh. The update script fast-forwards the
# checkout, rebuilds the image (or pulls it), stops the service with a 60 s
# grace period, waits for health, and rolls the image back if the start or the
# health check fails.
#
# Run with sudo. The service itself runs as the deploying user (not root) so
# git objects and build files keep their owner.
set -euo pipefail

die() { printf 'install: ERROR: %s\n' "$*" >&2; exit 2; }
say() { printf 'install: %s\n' "$*"; }

: "${MW_UNIT:=modelwatcher-update}"
: "${MW_UNIT_DIR:=/etc/systemd/system}"
MW_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MW_COMPOSE_FILE=""
MW_PROJECT=""
MW_SERVICE="modelwatcher"
MW_MODE="build"
MW_BRANCH="main"
MW_INTERVAL="5min"
MW_HEALTH_URL="http://127.0.0.1:8080/livez"
MW_RUN_USER="${SUDO_USER:-$(stat -c '%U' "$MW_REPO")}"
MW_GITHUB_REPO=""
MW_REQUIRE_CI=1
MW_FIRST_RUN=1
MW_UNINSTALL=0
MW_BRANCH_SET=0
MW_PREFLIGHT_TIMEOUT="${MW_PREFLIGHT_TIMEOUT:-30}"

# Run a preflight command as the deploying user with that user's HOME and
# without any interactive credential prompt. `sudo -u` alone keeps the caller's
# HOME (/root under sudo), so git reads root's config and falls back to a
# terminal prompt on a private remote; -H plus the three variables make the
# unattended path fail fast instead. timeout bounds a hung network/credential
# helper.
as_user() {
  timeout "$MW_PREFLIGHT_TIMEOUT" sudo -u "$MW_RUN_USER" -H env \
    GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/true SSH_ASKPASS=/bin/true "$@"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --compose-file) MW_COMPOSE_FILE="${2:?}"; shift 2 ;;
    --project)      MW_PROJECT="${2:?}"; shift 2 ;;
    --service)      MW_SERVICE="${2:?}"; shift 2 ;;
    --mode)         MW_MODE="${2:?}"; shift 2 ;;
    --branch)       MW_BRANCH="${2:?}"; MW_BRANCH_SET=1; shift 2 ;;
    --interval)     MW_INTERVAL="${2:?}"; shift 2 ;;
    --health-url)   MW_HEALTH_URL="${2:?}"; shift 2 ;;
    --user)         MW_RUN_USER="${2:?}"; shift 2 ;;
    --repo)         MW_REPO="${2:?}"; shift 2 ;;
    --github-repo)  MW_GITHUB_REPO="${2:?}"; shift 2 ;;
    --no-ci-gate)   MW_REQUIRE_CI=0; shift ;;
    --no-first-run) MW_FIRST_RUN=0; shift ;;
    --uninstall)    MW_UNINSTALL=1; shift ;;
    -h|--help)
      cat <<'USAGE'
Usage: sudo scripts/deploy/install.sh --compose-file PATH [options]

  --compose-file PATH   compose file that defines the service (required)
  --project NAME        compose project (default: directory name)
  --service NAME        compose service (default: modelwatcher)
  --mode build|image    build from the checkout or pull the image (image mode
                        ignores --branch and deploys the image digest)
  --branch NAME         branch to follow (default: main, '-' disables git)
  --interval SPAN       timer period (default: 5min)
  --health-url URL      post-start check (default: http://127.0.0.1:8080/livez;
                        'none' disables)
  --user NAME           service user (default: SUDO_USER or repo owner)
  --repo PATH           git checkout (default: this repository)
  --github-repo SLUG    GitHub owner/repo for the CI gate (default: origin)
  --no-ci-gate          deploy a new commit without waiting for CI success
  --no-first-run        install the timer without running an update now
  --uninstall           remove the units
USAGE
      exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "run this with sudo (it writes $MW_UNIT_DIR)"
case "$MW_PREFLIGHT_TIMEOUT" in ''|*[!0-9]*|0) die "MW_PREFLIGHT_TIMEOUT must be a positive whole number of seconds" ;; esac
[ -d "$MW_REPO/.git" ] || die "not a git checkout: $MW_REPO"
MW_REPO="$(readlink -f "$MW_REPO")"
[ -d "$MW_UNIT_DIR" ] || die "unit directory does not exist: $MW_UNIT_DIR"
command -v timeout >/dev/null || die "timeout is required for the preflight"

if [ "$MW_UNINSTALL" = "1" ]; then
  systemctl disable --now "$MW_UNIT.timer" 2>/dev/null || true
  rm -f "$MW_UNIT_DIR/$MW_UNIT.service" "$MW_UNIT_DIR/$MW_UNIT.timer"
  systemctl daemon-reload || die "systemctl daemon-reload failed"
  say "removed $MW_UNIT"
  exit 0
fi

[ -n "$MW_COMPOSE_FILE" ] || die "--compose-file is required"
MW_COMPOSE_FILE="$(readlink -f "$MW_COMPOSE_FILE")"
[ -f "$MW_COMPOSE_FILE" ] || die "compose file not found: $MW_COMPOSE_FILE"
[ -x "$MW_REPO/scripts/deploy/update.sh" ] || die "update.sh is not executable"
case "$MW_MODE" in build|image) ;; *) die "--mode must be build or image" ;; esac
if [ "$MW_MODE" = "image" ]; then
  if [ "$MW_BRANCH_SET" = "1" ] && [ "$MW_BRANCH" != "-" ]; then
    say "warning: --branch $MW_BRANCH is ignored in image mode; the image digest is the deployed identity"
  fi
  MW_BRANCH="-"
  MW_REQUIRE_CI=0
  MW_GITHUB_REPO=""
fi
[ "$MW_HEALTH_URL" = "none" ] && MW_HEALTH_URL=""
if [ -z "$MW_PROJECT" ]; then
  MW_PROJECT="$(basename "$(dirname "$MW_COMPOSE_FILE")" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"
fi
[ -n "$MW_PROJECT" ] || die "could not derive --project; pass it explicitly"

# systemd Environment= values are double-quoted; reject the characters that
# would end the quote or the line rather than silently truncating a path.
[ -n "$MW_INTERVAL" ] || die "--interval must not be empty"
if ! [[ "$MW_INTERVAL" =~ ^[0-9]+([smhdw]|min|sec|hr|day|week)?$ ]]; then
  die "--interval must look like 30s, 5min or 1h (systemd timespan)"
fi
if [[ "$MW_INTERVAL" =~ ^0+([smhdw]|min|sec|hr|day|week)?$ ]]; then
  die "--interval must be positive"
fi
case "$MW_UNIT" in */*|*[[:space:]]*|"") die "--unit must be a plain unit name" ;; esac
for value in "$MW_REPO" "$MW_COMPOSE_FILE" "$MW_PROJECT" "$MW_SERVICE" "$MW_BRANCH" \
             "$MW_HEALTH_URL" "$MW_RUN_USER" "$MW_UNIT" "$MW_GITHUB_REPO" "$MW_INTERVAL"; do
  case "$value" in
    *'"'*|*$'\n'*) die "paths and names must not contain a double quote or newline" ;;
  esac
done

getent passwd "$MW_RUN_USER" >/dev/null || die "user does not exist: $MW_RUN_USER"
getent group docker >/dev/null || die "the docker group does not exist"

origin_url=""
if [ "$MW_MODE" != "image" ]; then
  origin_url="$(as_user git -C "$MW_REPO" remote get-url origin 2>/dev/null || true)"
  if [ -z "$MW_GITHUB_REPO" ]; then
    case "$origin_url" in
      *github.com[:/]*)
        slug="${origin_url#*github.com}"
        slug="${slug#:}"
        slug="${slug#/}"
        slug="${slug%.git}"
        slug="${slug%/}"
        MW_GITHUB_REPO="$slug"
        ;;
    esac
  fi
fi
# The gate calls the GitHub Actions API; anything else (including a Gitea
# origin) must not silently wait forever, so disable it with a clear warning.
if [ "$MW_REQUIRE_CI" = "1" ]; then
  if [ -z "$MW_GITHUB_REPO" ]; then
    say "warning: origin is not a GitHub checkout; CI gate disabled"
    MW_REQUIRE_CI=0
  elif ! [[ "$MW_GITHUB_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
    say "warning: '$MW_GITHUB_REPO' is not a GitHub owner/repo slug; CI gate disabled"
    MW_REQUIRE_CI=0
  fi
fi
if [ "$MW_REQUIRE_CI" = "1" ]; then
  as_user sh -c 'command -v python3 >/dev/null' || die "python3 is required for the CI gate"
  as_user sh -c 'command -v curl >/dev/null' || die "curl is required for the CI gate"
elif [ -n "$MW_HEALTH_URL" ]; then
  as_user sh -c 'command -v curl >/dev/null' || die "curl is required for the health check"
fi

# Compose reads the project-level .env for ${Docker_path}/${restart}. It is
# often created root-only by the first `sudo docker compose up`; the timer runs
# as the deploying user, so make that one file readable by its owner. It lives
# in the user's own home and is already readable by the same human via sudo.
top_env="$(dirname "$MW_COMPOSE_FILE")/.env"
if [ -e "$top_env" ] && ! as_user test -r "$top_env"; then
  chown "$MW_RUN_USER:$MW_RUN_USER" "$top_env" || die "could not chown $top_env"
  chmod 600 "$top_env" || die "could not chmod $top_env"
  say "made $top_env readable by $MW_RUN_USER (was root-only)"
fi

compose=(docker compose --project-directory "$(dirname "$MW_COMPOSE_FILE")" \
  -p "$MW_PROJECT" -f "$MW_COMPOSE_FILE")

say "repo:    $MW_REPO"
say "compose: $MW_COMPOSE_FILE (project $MW_PROJECT, service $MW_SERVICE)"
say "user:    $MW_RUN_USER (docker group required)"
if [ "$MW_MODE" = "image" ]; then
  say "identity: image digest (no git fetch/merge; MW_BRANCH=-)"
elif [ "$MW_REQUIRE_CI" = "1" ]; then
  say "ci gate: $MW_GITHUB_REPO (only a successful CI run is deployed)"
else
  say "ci gate: disabled (a new origin/$MW_BRANCH commit deploys immediately)"
fi

# Read-only preflight as the service user: daemon access, compose resolution,
# and (build mode only) a usable checkout. Nothing is started. Every call pins
# the user's HOME and disables credential prompts through as_user().
as_user docker info >/dev/null || die "$MW_RUN_USER cannot use the Docker daemon"
as_user "${compose[@]}" config --quiet || die "compose file does not resolve"
if [ "$MW_MODE" != "image" ]; then
  as_user git -C "$MW_REPO" rev-parse --verify HEAD >/dev/null || die "git checkout is not usable"
  if [ "$MW_BRANCH" != "-" ]; then
    if ! as_user git -C "$MW_REPO" ls-remote --exit-code origin "$MW_BRANCH" >/dev/null; then
      die "cannot read origin/$MW_BRANCH as $MW_RUN_USER within ${MW_PREFLIGHT_TIMEOUT}s (remote: ${origin_url:-origin}); make that git credential readable by the user and test with: sudo -u $MW_RUN_USER -H git -C $MW_REPO ls-remote origin $MW_BRANCH"
    fi
  fi
fi

unit_dir="$MW_UNIT_DIR"
cat > "$unit_dir/$MW_UNIT.service" <<EOF
[Unit]
Description=ModelWatcher auto-update ($MW_PROJECT/$MW_SERVICE)
Documentation=file://$MW_REPO/docs/DEPLOYMENT.md
Wants=network-online.target
After=network-online.target docker.service

[Service]
Type=oneshot
User=$MW_RUN_USER
Group=$MW_RUN_USER
SupplementaryGroups=docker
WorkingDirectory=$MW_REPO
Environment="MW_REPO=$MW_REPO"
Environment="MW_COMPOSE_FILE=$MW_COMPOSE_FILE"
Environment="MW_PROJECT=$MW_PROJECT"
Environment="MW_SERVICE=$MW_SERVICE"
Environment="MW_MODE=$MW_MODE"
Environment="MW_BRANCH=$MW_BRANCH"
Environment="MW_HEALTH_URL=$MW_HEALTH_URL"
Environment="MW_REQUIRE_CI=$MW_REQUIRE_CI"
Environment="MW_GITHUB_REPO=$MW_GITHUB_REPO"
ExecStart="$MW_REPO/scripts/deploy/update.sh"
TimeoutStartSec=20min
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
UMask=0022
EOF

cat > "$unit_dir/$MW_UNIT.timer" <<EOF
[Unit]
Description=Run the ModelWatcher auto-update periodically

[Timer]
# Activation-relative, not boot-relative: installing the timer on a host that
# has been up for hours must still get the full delay after the installer
# activates it.
OnActiveSec=2min
OnUnitActiveSec=$MW_INTERVAL
RandomizedDelaySec=30
AccuracySec=30s
Unit=$MW_UNIT.service

[Install]
WantedBy=timers.target
EOF

chmod 0644 "$unit_dir/$MW_UNIT.service" "$unit_dir/$MW_UNIT.timer"
systemctl daemon-reload || die "systemctl daemon-reload failed"
systemctl enable "$MW_UNIT.timer" || die "could not enable $MW_UNIT.timer"
# Restart, not `enable --now`: on a reinstall the timer may already be active,
# and OnActiveSec is measured from the previous activation, so a reload alone
# would make the new value elapse immediately. Reactivation starts the delay now.
systemctl restart "$MW_UNIT.timer" || die "could not start $MW_UNIT.timer"
say "timer enabled: every $MW_INTERVAL (jitter 30 s)"

if [ "$MW_FIRST_RUN" = "1" ]; then
  say "running the first update now (this restarts $MW_SERVICE)"
  if ! systemctl start "$MW_UNIT.service"; then
    journalctl -u "$MW_UNIT.service" -n 60 --no-pager || true
    die "first update failed; the timer stays enabled and will retry"
  fi
  systemctl --no-pager --lines=20 status "$MW_UNIT.service" || true
else
  say "first update skipped (--no-first-run); the timer will run it"
fi

say "done. Logs: journalctl -u $MW_UNIT.service -f"
say "pause:  systemctl disable --now $MW_UNIT.timer"
say "remove: sudo $MW_REPO/scripts/deploy/install.sh --uninstall"
