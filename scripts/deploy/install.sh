#!/usr/bin/env bash
# Install the zero-touch ModelWatcher updater.
#
# One installer, one update cycle. Two schedulers:
#   systemd (default)  writes /etc/systemd/system units; run with sudo.
#   cron               writes one tagged block into the invoking user's crontab;
#                      run as that user, with no sudo.
#
# Both modes run the same validation, compose/docker/git preflight, and first
# synchronous scripts/deploy/update.sh run. update.sh remains the only owner of
# the update cycle (lock, marker, fetch/pull, stop -t 60, up, health, rollback).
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
MW_SCHEDULE="systemd"
MW_LOG=""
MW_HEALTH_URL="http://127.0.0.1:8080/livez"
MW_RUN_USER="${SUDO_USER:-$(stat -c '%U' "$MW_REPO")}"
MW_USER_SET=0
MW_GITHUB_REPO=""
MW_REQUIRE_CI=1
MW_FIRST_RUN=1
MW_UNINSTALL=0
MW_BRANCH_SET=0
MW_PREFLIGHT_TIMEOUT="${MW_PREFLIGHT_TIMEOUT:-30}"

# The one owner of the updater environment both schedulers pass. Each row is
# NAME=value; the systemd unit renders it as Environment="NAME=value" and cron
# renders it as NAME='value'. Nothing else may restate this list.
updater_env_assignments() {
  printf '%s\n' \
    "MW_REPO=$MW_REPO" \
    "MW_COMPOSE_FILE=$MW_COMPOSE_FILE" \
    "MW_PROJECT=$MW_PROJECT" \
    "MW_SERVICE=$MW_SERVICE" \
    "MW_MODE=$MW_MODE" \
    "MW_BRANCH=$MW_BRANCH" \
    "MW_HEALTH_URL=$MW_HEALTH_URL" \
    "MW_REQUIRE_CI=$MW_REQUIRE_CI" \
    "MW_GITHUB_REPO=$MW_GITHUB_REPO"
}

render_unit_env() {
  local row
  while IFS= read -r row; do
    printf 'Environment="%s"\n' "$row"
  done < <(updater_env_assignments)
}

# update.sh owns the lock and deploy marker; its defaults are the checkout's
# .git directory. Cron passes them explicitly so the scheduled command and the
# first synchronous run use the same paths, and both are quoted like every
# other path in the line.
updater_marker_assignments() {
  printf '%s\n' \
    "MW_LOCK_FILE=$MW_LOCK_FILE" \
    "MW_STATE_FILE=$MW_STATE_FILE"
}

# POSIX single-quote wrapping: the cron command is parsed by /bin/sh, so no
# bash-only $'...' quoting. An embedded single quote becomes '\''.
sh_quote() {
  local value=$1 quoted="'" char i
  for ((i = 0; i < ${#value}; i++)); do
    char=${value:i:1}
    if [ "$char" = "'" ]; then
      quoted+="'\\''"
    else
      quoted+="$char"
    fi
  done
  printf "%s'" "$quoted"
}

render_cron_env() {
  local row name value
  local -a parts=()
  while IFS= read -r row; do
    name=${row%%=*}
    value=${row#*=}
    parts+=("$name=$(sh_quote "$value")")
  done < <(updater_env_assignments; updater_marker_assignments)
  printf '%s' "${parts[*]}"
}

# Run a preflight command as the deploying user with that user's HOME and
# without any interactive credential prompt. systemd mode runs it through
# `sudo -u` (and -H, because sudo keeps the caller's HOME); cron mode already
# runs as the deploying user, so it calls the command directly with the same
# prompt suppression. timeout bounds a hung network/credential helper.
as_user() {
  if [ "$MW_SCHEDULE" = "cron" ]; then
    timeout "$MW_PREFLIGHT_TIMEOUT" env PATH="$MW_CRON_PATH" \
      GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/true SSH_ASKPASS=/bin/true "$@"
  else
    timeout "$MW_PREFLIGHT_TIMEOUT" sudo -u "$MW_RUN_USER" -H env \
      GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/true SSH_ASKPASS=/bin/true "$@"
  fi
}

MW_CRON_BEGIN="# >>> modelwatcher-update >>>"
MW_CRON_END="# <<< modelwatcher-update <<<"
: "${MW_CRON_PATH:=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
MW_CRON_TMP=""

cron_tmp_init() {
  [ -n "$MW_CRON_TMP" ] && return 0
  MW_CRON_TMP="$(mktemp -d "${TMPDIR:-/tmp}/modelwatcher-install.XXXXXX")" \
    || die "could not create a temporary directory"
  trap 'rm -rf "$MW_CRON_TMP"' EXIT
}

read_crontab() {
  cron_tmp_init
  if crontab -l >"$MW_CRON_TMP/crontab" 2>"$MW_CRON_TMP/crontab.err"; then
    cat "$MW_CRON_TMP/crontab"
    return 0
  fi
  if grep -qi 'no crontab' "$MW_CRON_TMP/crontab.err"; then
    return 0
  fi
  die "cannot read the current crontab: $(cat "$MW_CRON_TMP/crontab.err")"
}

install_crontab() {
  local content=$1
  if [ -n "$content" ]; then
    printf '%s\n' "$content" | crontab - || die "could not install the crontab"
  else
    # An uninstall that leaves nothing must write an empty crontab, not a
    # single blank line.
    : | crontab - || die "could not install the crontab"
  fi
}

strip_cron_block() {
  local content=$1
  [ -n "$content" ] || return 0
  printf '%s\n' "$content" | awk -v begin="$MW_CRON_BEGIN" -v end="$MW_CRON_END" '
    $0 == begin { skip = 1; next }
    $0 == end   { skip = 0; next }
    !skip       { print }
  '
}

# A begin without its end used to be treated as "delete through EOF", which
# would take unrelated entries with it. Refuse to rewrite an unbalanced block.
validate_cron_block() {
  local content=$1 begins ends
  begins="$(printf '%s\n' "$content" | grep -cxF "$MW_CRON_BEGIN" || true)"
  ends="$(printf '%s\n' "$content" | grep -cxF "$MW_CRON_END" || true)"
  if [ "$begins" != "$ends" ]; then
    die "refusing to rewrite a malformed ModelWatcher cron block ($begins begin marker(s), $ends end marker(s)); fix the crontab by hand"
  fi
}

cron_uninstall() {
  local current
  current="$(read_crontab)"
  validate_cron_block "$current"
  if ! printf '%s\n' "$current" | grep -qxF "$MW_CRON_BEGIN"; then
    say "no ModelWatcher cron entry; nothing to remove"
    return 0
  fi
  install_crontab "$(strip_cron_block "$current")"
  say "removed the ModelWatcher cron entry for $(id -un)"
}

interval_to_seconds() {
  local value=$1 num unit mult
  if ! [[ "$value" =~ ^([0-9]+)([a-z]+)?$ ]]; then
    die "--interval must look like 30s, 5min or 1h"
  fi
  num=${BASH_REMATCH[1]}
  unit=${BASH_REMATCH[2]:-s}
  case "$unit" in
    s|sec)    mult=1 ;;
    m|min)    mult=60 ;;
    h|hr)     mult=3600 ;;
    d|day)    mult=86400 ;;
    w|week)   mult=604800 ;;
    *) die "--interval unit must be s/sec, m/min, h/hr, d/day or w/week" ;;
  esac
  printf '%s' "$((10#$num * mult))"
}

# Cron cannot express an arbitrary minute count above 59. Under an hour use a
# minute step; an hour or more is rounded UP to whole hours and then whole days,
# so the schedule never runs more often than requested.
cron_schedule() {
  local minutes=$1 hours days
  if (( minutes < 60 )); then
    if (( minutes == 1 )); then
      printf '* * * * *'
    else
      printf '*/%d * * * *' "$minutes"
    fi
    return 0
  fi
  hours=$(((minutes + 59) / 60))
  if (( hours < 24 )); then
    if (( hours == 1 )); then
      printf '0 * * * *'
    else
      printf '0 */%d * * *' "$hours"
    fi
    return 0
  fi
  days=$(((hours + 23) / 24))
  if (( days == 1 )); then
    printf '0 0 * * *'
  else
    printf '0 0 */%d * *' "$days"
  fi
}

while [ $# -gt 0 ]; do
  case "$1" in
    --compose-file) MW_COMPOSE_FILE="${2:?}"; shift 2 ;;
    --project)      MW_PROJECT="${2:?}"; shift 2 ;;
    --service)      MW_SERVICE="${2:?}"; shift 2 ;;
    --mode)         MW_MODE="${2:?}"; shift 2 ;;
    --branch)       MW_BRANCH="${2:?}"; MW_BRANCH_SET=1; shift 2 ;;
    --interval)     MW_INTERVAL="${2:?}"; shift 2 ;;
    --schedule)     MW_SCHEDULE="${2:?}"; shift 2 ;;
    --log)          MW_LOG="${2:?}"; shift 2 ;;
    --health-url)   MW_HEALTH_URL="${2:?}"; shift 2 ;;
    --user)         MW_RUN_USER="${2:?}"; MW_USER_SET=1; shift 2 ;;
    --repo)         MW_REPO="${2:?}"; shift 2 ;;
    --github-repo)  MW_GITHUB_REPO="${2:?}"; shift 2 ;;
    --no-ci-gate)   MW_REQUIRE_CI=0; shift ;;
    --no-first-run) MW_FIRST_RUN=0; shift ;;
    --uninstall)    MW_UNINSTALL=1; shift ;;
    -h|--help)
      cat <<'USAGE'
Usage: sudo scripts/deploy/install.sh --compose-file PATH [options]
       scripts/deploy/install.sh --schedule cron --compose-file PATH [options]

  --compose-file PATH   compose file that defines the service (required)
  --project NAME        compose project (default: directory name)
  --service NAME        compose service (default: modelwatcher)
  --mode build|image    build from the checkout or pull the image (image mode
                        ignores --branch and deploys the image digest)
  --branch NAME         branch to follow (default: main, '-' disables git)
  --interval SPAN       update period (default: 5min). systemd uses the timespan
                        as written. cron rounds up: seconds to whole minutes,
                        then to whole hours (24h+ to whole days), minimum 1min.
  --schedule MODE       systemd (default) or cron. cron mode must run as the
                        deploying user with no sudo and writes only that user's
                        crontab; systemd mode requires root.
  --log PATH            cron mode only: append update output here (default:
                        $XDG_STATE_HOME/modelwatcher/update.log, falling back to
                        ~/.local/state/modelwatcher/update.log)
  --health-url URL      post-start check (default: http://127.0.0.1:8080/livez;
                        'none' disables)
  --user NAME           service user (default: SUDO_USER or repo owner; cron
                        mode must name the invoking user)
  --repo PATH           git checkout (default: this repository)
  --github-repo SLUG    GitHub owner/repo for the CI gate (default: origin)
  --no-ci-gate          deploy a new commit without waiting for CI success
  --no-first-run        install the schedule without running an update now
  --uninstall           remove the units (systemd) or this user's cron entry
USAGE
      exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

case "$MW_SCHEDULE" in
  systemd|cron) ;;
  *) die "--schedule must be systemd or cron" ;;
esac

if [ "$MW_SCHEDULE" = "cron" ]; then
  # The point of cron mode is the invoking user's own crontab; root would write
  # root's, and a later `--user` switch would need the sudo this mode removes.
  [ "$(id -u)" -ne 0 ] || die "cron mode must run as the deploying user, not root (it writes that user's crontab)"
  command -v crontab >/dev/null || die "crontab is required for --schedule cron"
  if [ "$MW_UNINSTALL" = "1" ]; then
    cron_uninstall
    exit 0
  fi
  if [ -z "$MW_LOG" ]; then
    if [ -n "${XDG_STATE_HOME:-}" ]; then
      MW_LOG="$XDG_STATE_HOME/modelwatcher/update.log"
    elif [ -n "${HOME:-}" ]; then
      MW_LOG="$HOME/.local/state/modelwatcher/update.log"
    else
      die "HOME is not set; pass --log PATH"
    fi
  fi
else
  [ "$(id -u)" -eq 0 ] || die "run this with sudo (it writes $MW_UNIT_DIR)"
  [ -z "$MW_LOG" ] || die "--log is only valid with --schedule cron"
fi

case "$MW_PREFLIGHT_TIMEOUT" in ''|*[!0-9]*|0) die "MW_PREFLIGHT_TIMEOUT must be a positive whole number of seconds" ;; esac
[ -d "$MW_REPO/.git" ] || die "not a git checkout: $MW_REPO"
MW_REPO="$(readlink -f "$MW_REPO")"
MW_LOCK_FILE="$MW_REPO/.git/modelwatcher-update.lock"
MW_STATE_FILE="$MW_REPO/.git/modelwatcher-update.deployed"
MW_UPDATE_SCRIPT="$MW_REPO/scripts/deploy/update.sh"
MW_INSTALL_SCRIPT="$MW_REPO/scripts/deploy/install.sh"
if [ "$MW_SCHEDULE" = "systemd" ]; then
  [ -d "$MW_UNIT_DIR" ] || die "unit directory does not exist: $MW_UNIT_DIR"
fi
command -v timeout >/dev/null || die "timeout is required for the preflight"

if [ "$MW_SCHEDULE" = "systemd" ] && [ "$MW_UNINSTALL" = "1" ]; then
  systemctl disable --now "$MW_UNIT.timer" 2>/dev/null || true
  rm -f "$MW_UNIT_DIR/$MW_UNIT.service" "$MW_UNIT_DIR/$MW_UNIT.timer"
  systemctl daemon-reload || die "systemctl daemon-reload failed"
  say "removed $MW_UNIT"
  exit 0
fi

[ -n "$MW_COMPOSE_FILE" ] || die "--compose-file is required"
MW_COMPOSE_FILE="$(readlink -f "$MW_COMPOSE_FILE")"
[ -f "$MW_COMPOSE_FILE" ] || die "compose file not found: $MW_COMPOSE_FILE"
[ -x "$MW_UPDATE_SCRIPT" ] || die "update.sh is not executable"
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

[ -n "$MW_INTERVAL" ] || die "--interval must not be empty"
if ! [[ "$MW_INTERVAL" =~ ^[0-9]+([smhdw]|min|sec|hr|day|week)?$ ]]; then
  die "--interval must look like 30s, 5min or 1h (systemd timespan)"
fi
if [[ "$MW_INTERVAL" =~ ^0+([smhdw]|min|sec|hr|day|week)?$ ]]; then
  die "--interval must be positive"
fi
if [ "$MW_SCHEDULE" = "systemd" ]; then
  case "$MW_UNIT" in */*|*[[:space:]]*|"") die "--unit must be a plain unit name" ;; esac
fi
# A newline would split the cron line and a systemd Environment= value. A double
# quote would end the unit's quoted value; cron single-quotes it safely.
for value in "$MW_REPO" "$MW_COMPOSE_FILE" "$MW_PROJECT" "$MW_SERVICE" "$MW_BRANCH" \
             "$MW_HEALTH_URL" "$MW_RUN_USER" "$MW_INTERVAL" "$MW_LOG"; do
  case "$value" in
    *$'\n'*) die "paths and names must not contain a newline" ;;
  esac
done
if [ "$MW_SCHEDULE" = "systemd" ]; then
  for value in "$MW_REPO" "$MW_COMPOSE_FILE" "$MW_PROJECT" "$MW_SERVICE" "$MW_BRANCH" \
               "$MW_HEALTH_URL" "$MW_RUN_USER" "$MW_UNIT" "$MW_GITHUB_REPO" "$MW_INTERVAL"; do
    case "$value" in
      *'"'*) die "paths and names must not contain a double quote or newline" ;;
    esac
  done
else
  cron_user="$(id -un)"
  if [ "$MW_USER_SET" = "1" ]; then
    [ "$MW_RUN_USER" = "$cron_user" ] \
      || die "cron mode must run as the invoking user ($cron_user); omit --user or pass --user $cron_user"
  else
    MW_RUN_USER="$cron_user"
  fi
  # crontab turns an unescaped % into a newline (and feeds the remainder to the
  # command as stdin) even inside quotes. Refuse rather than silently truncate.
  for value in "$MW_REPO" "$MW_COMPOSE_FILE" "$MW_PROJECT" "$MW_SERVICE" \
               "$MW_BRANCH" "$MW_HEALTH_URL" "$MW_LOG" "$MW_LOCK_FILE" "$MW_STATE_FILE"; do
    case "$value" in
      *%*) die "cron mode cannot represent a percent sign in '$value'" ;;
    esac
  done
  MW_LOG="$(readlink -m "$MW_LOG")"
  mkdir -p "$(dirname "$MW_LOG")" || die "could not create the log directory: $(dirname "$MW_LOG")"
  [ ! -d "$MW_LOG" ] || die "--log must name a file, not a directory: $MW_LOG"
  [ -w "$(dirname "$MW_LOG")" ] || die "log directory is not writable: $(dirname "$MW_LOG")"
  if [ -e "$MW_LOG" ] && [ ! -w "$MW_LOG" ]; then
    die "log file is not writable: $MW_LOG"
  fi
fi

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

# The scheduled command gets MW_CRON_PATH, not the invoking shell's PATH. Fail
# here, with the path, instead of installing a job that cannot find its tools.
if [ "$MW_SCHEDULE" = "cron" ]; then
  cron_tools=(docker flock)
  [ "$MW_MODE" = "image" ] || cron_tools+=(git)
  for tool in "${cron_tools[@]}"; do
    if ! ( PATH="$MW_CRON_PATH"; command -v "$tool" >/dev/null 2>&1 ); then
      die "$tool is not on the cron PATH ($MW_CRON_PATH); set MW_CRON_PATH to include it"
    fi
  done
fi

# Compose reads the project-level .env for ${Docker_path}/${restart}. It is
# often created root-only by the first `sudo docker compose up`; the scheduled
# job runs as the deploying user, so make that one file readable by its owner.
# Cron mode has no sudo to repair it, so it refuses with the remedy instead.
top_env="$(dirname "$MW_COMPOSE_FILE")/.env"
if [ -e "$top_env" ] && ! as_user test -r "$top_env"; then
  if [ "$MW_SCHEDULE" = "cron" ]; then
    die "$top_env is not readable by $MW_RUN_USER and cron mode cannot chown it; make it readable (for example: sudo chown $MW_RUN_USER $top_env && chmod 600 $top_env)"
  fi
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
      if [ "$MW_SCHEDULE" = "cron" ]; then
        die "cannot read origin/$MW_BRANCH as $MW_RUN_USER within ${MW_PREFLIGHT_TIMEOUT}s (remote: ${origin_url:-origin}); make that git credential readable by the user and test with: git -C $MW_REPO ls-remote origin $MW_BRANCH"
      fi
      die "cannot read origin/$MW_BRANCH as $MW_RUN_USER within ${MW_PREFLIGHT_TIMEOUT}s (remote: ${origin_url:-origin}); make that git credential readable by the user and test with: sudo -u $MW_RUN_USER -H git -C $MW_REPO ls-remote origin $MW_BRANCH"
    fi
  fi
fi

if [ "$MW_SCHEDULE" = "cron" ]; then
  interval_seconds="$(interval_to_seconds "$MW_INTERVAL")"
  cron_minutes=$(((interval_seconds + 59) / 60))
  (( cron_minutes >= 1 )) || cron_minutes=1
  cron_expr="$(cron_schedule "$cron_minutes")"
  cron_env="$(render_cron_env)"
  cron_line="$cron_expr PATH=$(sh_quote "$MW_CRON_PATH") $cron_env"
  cron_line+=" $(sh_quote "$MW_UPDATE_SCRIPT") >> $(sh_quote "$MW_LOG") 2>&1"
  current_crontab="$(read_crontab)"
  validate_cron_block "$current_crontab"
  filtered_crontab="$(strip_cron_block "$current_crontab")"
  new_crontab="$filtered_crontab"
  [ -n "$new_crontab" ] && new_crontab+=$'\n'
  new_crontab+="$MW_CRON_BEGIN"$'\n'"$cron_line"$'\n'"$MW_CRON_END"
  install_crontab "$new_crontab"
  say "cron entry enabled: every $cron_minutes minute(s) ($cron_expr) as $MW_RUN_USER"
  say "log: $MW_LOG"
else
  unit_dir="$MW_UNIT_DIR"
  unit_env="$(render_unit_env)"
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
$unit_env
ExecStart="$MW_UPDATE_SCRIPT"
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
fi

if [ "$MW_FIRST_RUN" = "1" ]; then
  say "running the first update now (this restarts $MW_SERVICE)"
  if [ "$MW_SCHEDULE" = "cron" ]; then
    mapfile -t env_rows < <(updater_env_assignments; updater_marker_assignments)
    if ! env PATH="$MW_CRON_PATH" "${env_rows[@]}" \
        "$MW_UPDATE_SCRIPT" 2>&1 | tee -a "$MW_LOG"; then
      die "first update failed; the cron entry stays installed and will retry (log: $MW_LOG)"
    fi
  elif ! systemctl start "$MW_UNIT.service"; then
    journalctl -u "$MW_UNIT.service" -n 60 --no-pager || true
    die "first update failed; the timer stays enabled and will retry"
  else
    systemctl --no-pager --lines=20 status "$MW_UNIT.service" || true
  fi
else
  if [ "$MW_SCHEDULE" = "cron" ]; then
    say "first update skipped (--no-first-run); cron will run it"
  else
    say "first update skipped (--no-first-run); the timer will run it"
  fi
fi

if [ "$MW_SCHEDULE" = "cron" ]; then
  say "done. Logs: $MW_LOG"
  say "pause:  crontab -e   (remove the $MW_CRON_BEGIN block)"
  say "remove: $MW_INSTALL_SCRIPT --schedule cron --uninstall"
else
  say "done. Logs: journalctl -u $MW_UNIT.service -f"
  say "pause:  systemctl disable --now $MW_UNIT.timer"
  say "remove: sudo $MW_INSTALL_SCRIPT --uninstall"
fi
