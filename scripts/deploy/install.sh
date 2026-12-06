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

MW_DEPLOY_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=url_scrub.sh
. "$MW_DEPLOY_DIR/url_scrub.sh"

die() { printf 'install: ERROR: %s\n' "$*" >&2; exit 2; }
say() { printf 'install: %s\n' "$*"; }

# Every temporary this installer creates is owned by this one cleanup, so a
# SIGINT/SIGTERM cannot leave a mode-0644 unit file containing the health URL
# (or the cron staging directory) behind. SIGKILL cannot be trapped; the unit
# and cron sweeps below remove those leftovers on the next install or
# --uninstall.
MW_UNIT_TEMP=""
MW_UNIT_TEMP_PREFIX=""
cleanup_install_temps() {
  # The prefix is armed before mktemp runs, so a signal at that command's
  # completion is removed even though its output was never assigned.
  if [ -n "$MW_UNIT_TEMP_PREFIX" ]; then
    rm -f -- "$MW_UNIT_TEMP_PREFIX"* 2>/dev/null || true
    MW_UNIT_TEMP_PREFIX=""
    MW_UNIT_TEMP=""
  fi
  if [ -n "$MW_UNIT_TEMP" ]; then
    rm -f -- "$MW_UNIT_TEMP" 2>/dev/null || true
    MW_UNIT_TEMP=""
  fi
  if [ -n "${MW_CRON_TMP:-}" ]; then
    rm -rf -- "$MW_CRON_TMP" 2>/dev/null || true
    MW_CRON_TMP=""
  fi
}
trap cleanup_install_temps EXIT
trap 'cleanup_install_temps; exit 130' INT
trap 'cleanup_install_temps; exit 143' TERM

# A percent sign cannot be represented by either scheduler. systemd expands
# specifiers in every value it interpolates (Environment=, WorkingDirectory=,
# ExecStart=, Documentation=): %Q drops the variable and %n silently rewrites a
# path, and `%%` is the literal escape for Environment= only, so escaping one
# field would still leave the unit pointing somewhere else. cron treats an
# unescaped % as a newline/stdin boundary even inside quotes. Both branches call
# this one predicate, so a value added to either interpolation list cannot skip
# the guard.
refuse_percent() {
  local scheduler=$1 name=$2 value=$3 hint=${4:-}
  case "$value" in
    *%*) die "$scheduler mode cannot represent a percent sign in $name${hint:+ ($hint)}" ;;
  esac
}

# One owner for the unit paths, for both modes. The systemd uninstall branch is
# a root `rm -f`, so an unsanitised environment value is the only way a name can
# reach a file outside MW_UNIT_DIR: `..`, an absolute path, or any `/` component.
# The install path always refused those; this guard runs once, before either
# mode branches, so uninstall cannot route around it. A leading `-` is refused
# too, because systemctl reads it as an option rather than a unit name. The
# joined pair is then re-checked against the resolved directory, so containment
# is decided by the path (realpath), never by a string prefix.
resolve_unit_paths() {
  local name=$MW_UNIT dir path resolved
  case "$name" in
    -*) die "MW_UNIT must not start with '-': '$name'" ;;
    ''|*[!A-Za-z0-9_.@-]*) die "MW_UNIT must be a plain unit name (letters, digits, '.', '_', '@', '-'): '$name'" ;;
  esac
  case "$MW_UNIT_DIR" in
    /*) ;;
    *) die "MW_UNIT_DIR must be an absolute path: '$MW_UNIT_DIR'" ;;
  esac
  dir="$(realpath -m -- "$MW_UNIT_DIR")" || die "cannot resolve MW_UNIT_DIR: '$MW_UNIT_DIR'"
  MW_UNIT_DIR=$dir
  for path in "$dir/$name.service" "$dir/$name.timer"; do
    resolved="$(realpath -m -- "$path")" || die "cannot resolve the unit path: '$path'"
    [ "$(dirname -- "$resolved")" = "$dir" ] \
      || die "MW_UNIT resolves outside MW_UNIT_DIR: '$name' -> '$resolved'"
  done
}

# An unset variable takes the default; an explicitly empty one does not. `${X:=v}`
# substitutes for both "unset" and "set but empty", which made the empty-name
# branch in resolve_unit_paths unreachable: `MW_UNIT= ./install.sh --uninstall`
# silently removed the default unit pair instead of refusing. `${X=v}` keeps the
# default for an unset variable only, so an empty value reaches the guard (for
# MW_UNIT) or the absolute-path rule (for MW_UNIT_DIR) and exits 2 before any
# `rm`/`systemctl`.
: "${MW_UNIT=modelwatcher-update}"
: "${MW_UNIT_DIR=/etc/systemd/system}"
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
MW_GITHUB_REPO_SET=0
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
  # The updater owns its required-tool list. Make the unit's PATH explicit and
  # identical to the cron line and to the installer's `--check-tools` run, so
  # the systemd check is exact instead of inheriting systemd's default PATH.
  printf 'Environment="PATH=%s"\n' "$MW_CRON_PATH"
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

# Documentation= is a space-separated URI list, so a repository directory with
# a space would split the link, a '#' would start a fragment, and a '?' would
# start a query that swallows the rest of the path. Percent-encode the path
# (% first, then the characters that break the URI) and double every percent
# for the unit file, because systemd expands `%` specifiers in Documentation=
# as well; the expanded value is the encoded URL.
documentation_url() {
  local path=$1
  path=${path//%/%25}
  path=${path// /%20}
  path=${path//#/%23}
  path=${path//\?/%3F}
  path=${path//%/%%}
  printf 'file://%s/docs/DEPLOYMENT.md' "$path"
}

# Write one unit file atomically: render into a private temporary in the same
# directory (the rename must stay on one filesystem), then move it into place.
# Writing the destination in place truncates the previous unit before the new
# bytes arrive, so an interrupted install (SIGKILL, ENOSPC, quota) would leave
# an empty or partial unit that the next boot loads. The temporary is owned by
# cleanup_install_temps while it exists, so a trappable signal removes it too;
# a failed temporary is removed on every path.
write_unit_file() {
  local dest=$1 dir tmp
  dir="$(dirname "$dest")"
  # Arm the PID-scoped prefix before mktemp: a signal at the command's
  # completion runs the trap before the assignment, and the glob still owns
  # the file mktemp just created. The PID keeps a concurrent installer's
  # random suffix out of this cleanup.
  MW_UNIT_TEMP_PREFIX="$dir/.$(basename "$dest").tmp.$$"
  tmp="$(mktemp "$MW_UNIT_TEMP_PREFIX.XXXXXX")" || {
    MW_UNIT_TEMP_PREFIX=""
    return 1
  }
  MW_UNIT_TEMP=$tmp
  if ! cat >"$tmp"; then
    cleanup_install_temps
    return 1
  fi
  if ! { chmod 0644 "$tmp" && mv -f "$tmp" "$dest"; }; then
    cleanup_install_temps
    return 1
  fi
  MW_UNIT_TEMP=""
  MW_UNIT_TEMP_PREFIX=""
}

# Remove an atomic-write temporary left by an untrappable SIGKILL (a previous
# installer's own in-memory cleanup cannot run then). Only the exact hidden
# names this installer creates are considered: a new temporary is
#   .<unit>.(service|timer).tmp.<pid>.<six mktemp chars>
# and the one-release legacy shape is
#   .<unit>.(service|timer).<pid>.<six mktemp chars>
# The destination is never a candidate, and a symlink is removed as a link,
# never followed. A directory is not a unit temporary and is refused instead
# of being recursively deleted.
#
# The suffix is validated field by field instead of with a broad `.<unit>.*`
# glob: `.service.bak`, `.service.dpkg-old`, and operator copies are not names
# this installer ever creates, so they must survive.
unit_temp_suffix_is_owned() {
  local suffix=$1 pid rest
  case "$suffix" in
    *.*) ;;
    *) return 1 ;;
  esac
  pid=${suffix%%.*}
  rest=${suffix#*.}
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [ "${#rest}" -eq 6 ] || return 1
  case "$rest" in *[!A-Za-z0-9]*) return 1 ;; esac
  return 0
}

remove_stale_unit_temps() {
  local path name suffix
  for path in "$MW_UNIT_DIR/.$MW_UNIT.service".* "$MW_UNIT_DIR/.$MW_UNIT.timer".*; do
    [ -e "$path" ] || [ -L "$path" ] || continue
    name=${path##*/}
    suffix=${name#".$MW_UNIT.service."}
    if [ "$suffix" = "$name" ]; then
      suffix=${name#".$MW_UNIT.timer."}
    fi
    case "$suffix" in
      tmp.*) suffix=${suffix#tmp.} ;;
    esac
    unit_temp_suffix_is_owned "$suffix" || continue
    if [ -d "$path" ] && [ ! -L "$path" ]; then
      die "refusing to remove unexpected directory at a unit temporary path: $path"
    fi
    rm -f -- "$path" || die "could not remove the stale unit temporary $path"
  done
}

# Every value interpolated into the installed cron line, as NAME=value rows and
# NUL-separated so an embedded newline reaches the guard as part of its own
# value instead of splitting the record. The environment values are derived
# from the one assignment owner above, so a value added to the line cannot skip
# the guard; cron_line_values() is the only list the newline/percent check
# reads. The name lets the refusal message identify the field without echoing a
# value that may itself be a credential.
cron_line_values() {
  local row
  printf '%s\0' "MW_CRON_PATH=$MW_CRON_PATH" "MW_UPDATE_SCRIPT=$MW_UPDATE_SCRIPT" "MW_LOG=$MW_LOG"
  while IFS= read -r row; do
    printf '%s\0' "$row"
  done < <(updater_env_assignments; updater_marker_assignments)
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

# The preflight's git calls print only their stdout to a caller; stderr is
# captured and scrubbed here before it reaches the operator, because git can
# echo the remote URL (including userinfo or a query token) when the remote is
# unreadable. A successful call's warnings are preserved, scrubbed, and the
# status is passed through unchanged.
run_preflight_git() {
  local err rc=0
  err="$(as_user git "$@" 2>&1 >/dev/null)" || rc=$?
  if [ -n "$err" ]; then
    printf '%s\n' "$err" | scrub_urls >&2
  fi
  return "$rc"
}

# Report every env_file path Compose resolves for the project. Discovery is
# Compose's job, not a YAML parser's: `compose config` inlines env-file contents
# into `environment` and drops the key, so `--no-env-resolution` is what keeps
# the declared files, normalized to the resolved `- path:` form with Compose's
# own ${VAR} interpolation and relative-path base. The flag exists in Compose
# >= 2.24; an older binary cannot answer, and skipping the mode check would
# silently leave a secrets file readable, so that case dies instead.
#
# The load runs in the current shell, never inside a command or process
# substitution: a `die` in a subshell would only end that subshell and the
# preflight would continue as if nothing had been checked.
env_file_listing=""

load_compose_env_files() {
  local first
  if ! env_file_listing="$(as_user "${compose[@]}" config --no-env-resolution 2>&1)"; then
    first=${env_file_listing%%$'\n'*}
    first=${first:0:200}
    case "$env_file_listing" in
      *no-env-resolution*|*"unknown flag"*|*"unknown option"*|*"Unknown flag"*)
        die "the installer needs Docker Compose >= 2.24 to report env_file paths ('docker compose config --no-env-resolution' is unsupported); upgrade Docker Compose and re-run"
        ;;
      *)
        die "cannot report env_file paths with 'docker compose config --no-env-resolution' (Docker Compose >= 2.24 required): $first"
        ;;
    esac
  fi
}

# Print the resolved env_file paths from the Compose-normalized listing, one per
# line. Compose emits `- path: VALUE` items (optionally followed by `required:`);
# a plain `- VALUE` item is accepted for older normalizations, and an inline
# scalar is accepted defensively. Only `env_file:` blocks are read, so a
# `develop.watch[].path` or a volume `source:` can never be mistaken for a
# secret file.
compose_env_paths() {
  printf '%s\n' "$env_file_listing" | awk '
    function indent(s) { match(s, /^ */); return RLENGTH }
    function trim(s) { gsub(/^[ \t]+|[ \t]+$/, "", s); return s }
    # Compose writes a literal "$" in a path as "$$" in its config output so the
    # value can round-trip through interpolation. Undo that escaping here, at
    # the one adapter that interprets the Compose presentation, so every
    # consumer receives a real filesystem path instead of a serialization
    # artifact that a later existence test would silently skip.
    function emit(v) { v = trim(v); gsub(/\$\$/, "$", v); if (v != "") print v }
    {
      line = $0
      sub(/\r$/, "", line)
      text = trim(line)
      if (text == "") next
      if (in_env) {
        if (indent(line) > env_indent) {
          if (text ~ /^- /) {
            value = text
            sub(/^- /, "", value)
            if (value ~ /^path:[ \t]/) sub(/^path:[ \t]+/, "", value)
            else if (value ~ /^path:[ \t]*$/) next
            emit(value)
          }
          next
        }
        in_env = 0
      }
      if (text ~ /^env_file:[ \t]*$/) {
        in_env = 1
        env_indent = indent(line)
        next
      }
      if (text ~ /^env_file:[ \t]+/) {
        value = text
        sub(/^env_file:[ \t]+/, "", value)
        if (value != "[]") emit(value)
        next
      }
    }
  '
}

MW_CRON_BEGIN="# >>> modelwatcher-update >>>"
MW_CRON_END="# <<< modelwatcher-update <<<"
: "${MW_CRON_PATH:=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
MW_CRON_TMP=""

# Remove a cron staging directory left by an untrappable SIGKILL. The current
# shape is modelwatcher-install.<pid>.<six mktemp chars>: the recorded PID lets
# this sweep leave a live concurrent installer's directory alone, and the
# same-uid/non-symlink checks keep it inside this user's own files. The legacy
# v1.2.10 shape (no PID) is swept only after a day, when no installer can still
# be using it.
remove_stale_cron_temps() {
  local base=${TMPDIR:-/tmp} path name rest pid suffix now mtime uid
  uid="$(id -u)"
  now="$(date +%s)"
  for path in "$base"/modelwatcher-install.*.*; do
    [ -d "$path" ] && [ ! -L "$path" ] || continue
    [ "$(stat -c '%u' "$path" 2>/dev/null || true)" = "$uid" ] || continue
    name=${path##*/}
    rest=${name#modelwatcher-install.}
    pid=${rest%%.*}
    suffix=${rest#*.}
    case "$pid" in ''|*[!0-9]*) continue ;; esac
    [ "${#suffix}" -eq 6 ] || continue
    case "$suffix" in *[!A-Za-z0-9]*) continue ;; esac
    if kill -0 "$pid" 2>/dev/null; then continue; fi
    rm -rf -- "$path" 2>/dev/null || true
  done
  for path in "$base"/modelwatcher-install.*; do
    name=${path##*/}
    case "$name" in modelwatcher-install.*.*) continue ;; esac
    [ -d "$path" ] && [ ! -L "$path" ] || continue
    [ "$(stat -c '%u' "$path" 2>/dev/null || true)" = "$uid" ] || continue
    mtime="$(stat -c '%Y' "$path" 2>/dev/null || printf '0')"
    case "$mtime" in ''|*[!0-9]*) continue ;; esac
    [ $((now - mtime)) -ge 86400 ] || continue
    rm -rf -- "$path" 2>/dev/null || true
  done
}

cron_tmp_init() {
  [ -n "$MW_CRON_TMP" ] && return 0
  remove_stale_cron_temps
  MW_CRON_TMP="$(mktemp -d "${TMPDIR:-/tmp}/modelwatcher-install.$$.XXXXXX")" \
    || die "could not create a temporary directory"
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
# would take unrelated entries with it, and a reversed pair (end before begin)
# had equal counts, so it passed the count check and then deleted everything
# after the stray begin. Validate the sequence, not only the counts.
validate_cron_block() {
  local content=$1 begins ends ok
  [ -n "$content" ] || return 0
  read -r begins ends ok < <(
    printf '%s\n' "$content" | awk -v begin="$MW_CRON_BEGIN" -v end="$MW_CRON_END" '
      BEGIN { ok = 1 }
      $0 == begin {
        begins++
        if (ends > 0 || begins > 1) ok = 0
      }
      $0 == end {
        ends++
        if (begins == 0 || ends > 1) ok = 0
      }
      END {
        if (begins != ends) ok = 0
        print begins + 0, ends + 0, ok + 0
      }
    '
  )
  if [ "$ok" != "1" ]; then
    die "refusing to rewrite a malformed ModelWatcher cron block ($begins begin marker(s), $ends end marker(s)); fix the crontab by hand"
  fi
}

cron_uninstall() {
  local current
  # Create the staging directory in this shell before read_crontab's command
  # substitution runs: a directory created inside $(...) is invisible to the
  # EXIT trap, so every uninstall would leave the user's crontab in TMPDIR.
  cron_tmp_init
  current="$(read_crontab)"
  validate_cron_block "$current"
  if ! printf '%s\n' "$current" | grep -qxF "$MW_CRON_BEGIN"; then
    say "no ModelWatcher cron entry; nothing to remove"
    return 0
  fi
  install_crontab "$(strip_cron_block "$current")"
  say "removed the ModelWatcher cron entry for $(id -un)"
}

# The largest whole-second timespan systemd accepts (its parser reports the
# next second as out of range; systemd-analyze timespan is the reference).
# Keeping the interval inside it also keeps every unit multiplication and the
# cron minute rounding inside bash's signed 64-bit arithmetic. The digits are
# compared as decimal strings before any arithmetic, so an oversized value is
# refused instead of wrapping to a small one (which used to become an
# every-minute cron entry).
_MW_MAX_INTERVAL_SECONDS=18446744073708

# Compare two leading-zero-free non-negative decimal strings without arithmetic.
_decimal_le() {
  local left=$1 right=$2
  if (( ${#left} < ${#right} )); then return 0; fi
  if (( ${#left} > ${#right} )); then return 1; fi
  [[ "$left" < "$right" || "$left" == "$right" ]]
}

interval_to_seconds() {
  local value=$1 num unit mult max_num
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
  # Strip leading zeros so a long but small value ("000...5") is judged by its
  # value, not its spelling. The positive check has already rejected all zeros.
  num=${num#"${num%%[!0]*}"}
  [ -n "$num" ] || num=0
  max_num=$((_MW_MAX_INTERVAL_SECONDS / mult))
  if ! _decimal_le "$num" "$max_num"; then
    die "--interval is too large: $value exceeds the supported maximum of ${_MW_MAX_INTERVAL_SECONDS}s"
  fi
  printf '%s' "$((10#$num * mult))"
}

# Cron's step syntax wraps at the end of its field: `*/45` fires at minute 0
# and 45 (a 15-minute gap), and `0 0 */7` fires on the 29th then the 1st (a
# three-day gap after a seven-day request). Every rung below is therefore an
# exact cadence whose *minimum* gap is at least the request, rounding UP:
#   - a minute step that divides 60 (1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60);
#   - an hour step that divides 24 (2, 3, 4, 6, 8, 12, 24);
#   - weekly, for a request above one day and at most seven days;
#   - monthly, for a request up to 28 days (February is the shortest month).
# No cron expression can promise a minimum gap above 28 days, so cron mode
# refuses and points at systemd rather than installing a schedule that runs
# more often than the operator asked for.
_CRON_MINUTE_STEPS=(1 2 3 4 5 6 10 12 15 20 30 60)
_CRON_HOUR_STEPS=(2 3 4 6 8 12 24)
_CRON_MAX_MINUTES=$((28 * 24 * 60))
cron_schedule() {
  local minutes=$1 step hours
  if (( minutes > _CRON_MAX_MINUTES )); then
    die "cron mode cannot guarantee a minimum gap above 28 days; use --schedule systemd or an interval of 28 days or less"
  fi
  if (( minutes <= 60 )); then
    for step in "${_CRON_MINUTE_STEPS[@]}"; do
      if (( minutes <= step )); then
        if (( step == 1 )); then
          printf '* * * * *'
        elif (( step == 60 )); then
          printf '0 * * * *'
        else
          printf '*/%d * * * *' "$step"
        fi
        return 0
      fi
    done
  fi
  hours=$(((minutes + 59) / 60))
  if (( hours <= 24 )); then
    for step in "${_CRON_HOUR_STEPS[@]}"; do
      if (( hours <= step )); then
        if (( step == 24 )); then
          printf '0 0 * * *'
        else
          printf '0 */%d * * *' "$step"
        fi
        return 0
      fi
    done
  fi
  if (( minutes <= 7 * 24 * 60 )); then
    printf '0 0 * * 0'
  else
    printf '0 0 1 * *'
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
    --github-repo)  MW_GITHUB_REPO="${2:?}"; MW_GITHUB_REPO_SET=1; shift 2 ;;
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
                        as written. cron rounds up to whole minutes, then
                        through exact cadences whose minimum gap is at least the
                        request: minute steps that divide 60, hour steps that
                        divide 24, then weekly, then monthly. cron refuses
                        requests above 28 days; use systemd for those. Both
                        modes refuse a value above 18446744073708s.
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

# Before either mode branches: cron's uninstall and systemd's uninstall both
# reach this point, and the systemd one deletes as root.
resolve_unit_paths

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
  # A SIGKILL during a previous atomic unit write cannot run a trap. Clean its
  # temp before this install (or before --uninstall below), so a stale mode-0644
  # copy that may contain the health URL never survives a completed installer.
  remove_stale_unit_temps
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

# An explicit --github-repo is persisted into the unit/cron line, so validate
# its slug shape before any interpolation guard can echo it. A URL or a
# rejected value is discarded here and never reaches the guard that would
# otherwise quote the credential it contains; github_slug_valid() owns the
# segment rule, so the explicit and origin-derived paths cannot disagree.
if [ -n "$MW_GITHUB_REPO" ] && ! github_slug_valid "$MW_GITHUB_REPO"; then
  say "warning: --github-repo is not a valid owner/repo slug; CI gate disabled"
  MW_GITHUB_REPO=""
fi

# The installed unit/cron entry carries the health URL verbatim, because the
# scheduled updater must make the same request (including any credential). The
# file is not secret storage, so name what is persisted once and show only the
# origin: a log line or an error must never echo the value.
if [ -n "$MW_HEALTH_URL" ]; then
  health_origin="$(remote_origin "$MW_HEALTH_URL")"
  if [ "$MW_HEALTH_URL" != "$health_origin" ]; then
    say "warning: the health URL is stored in the installed schedule entry; its userinfo, path, or query is readable there (origin: $health_origin)"
  fi
fi

[ -n "$MW_INTERVAL" ] || die "--interval must not be empty"
if ! [[ "$MW_INTERVAL" =~ ^[0-9]+([smhdw]|min|sec|hr|day|week)?$ ]]; then
  die "--interval must look like 30s, 5min or 1h (systemd timespan)"
fi
if [[ "$MW_INTERVAL" =~ ^0+([smhdw]|min|sec|hr|day|week)?$ ]]; then
  die "--interval must be positive"
fi
# One parse validates the range in both modes. systemd writes the value as
# written, while cron converts it below; neither may see a wrapped number.
interval_seconds="$(interval_to_seconds "$MW_INTERVAL")"
# A newline would split the cron line and a systemd Environment= value. A double
# quote would end the unit's quoted value; cron single-quotes it safely.
for value in "$MW_REPO" "$MW_COMPOSE_FILE" "$MW_PROJECT" "$MW_SERVICE" "$MW_BRANCH" \
             "$MW_HEALTH_URL" "$MW_RUN_USER" "$MW_INTERVAL" "$MW_LOG" \
             "$MW_MODE" "$MW_REQUIRE_CI" "$MW_GITHUB_REPO" "$MW_CRON_PATH"; do
  case "$value" in
    *$'\n'*) die "paths and names must not contain a newline" ;;
  esac
done
if [ "$MW_SCHEDULE" = "systemd" ]; then
  for row in "MW_REPO=$MW_REPO" "MW_COMPOSE_FILE=$MW_COMPOSE_FILE" \
             "MW_PROJECT=$MW_PROJECT" "MW_SERVICE=$MW_SERVICE" \
             "MW_BRANCH=$MW_BRANCH" "MW_HEALTH_URL=$MW_HEALTH_URL" \
             "MW_RUN_USER=$MW_RUN_USER" "MW_UNIT=$MW_UNIT" \
             "MW_GITHUB_REPO=$MW_GITHUB_REPO" "MW_INTERVAL=$MW_INTERVAL" \
             "MW_CRON_PATH=$MW_CRON_PATH"; do
    name=${row%%=*}
    value=${row#*=}
    case "$value" in
      *'"'*) die "paths and names must not contain a double quote or newline" ;;
    esac
    refuse_percent systemd "$name" "$value" "remove the '%', or use --schedule cron"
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
  # command as stdin) even inside quotes, and a literal newline splits the line.
  # Check every value the installed line interpolates through one predicate, so
  # a value added to cron_line_values() cannot skip the guard.
  MW_LOG="$(readlink -m "$MW_LOG")"
  while IFS= read -r -d '' row; do
    name=${row%%=*}
    value=${row#*=}
    refuse_percent cron "$name" "$value"
    case "$value" in
      *$'\n'*) die "cron mode cannot represent a newline in $name" ;;
    esac
  done < <(cron_line_values)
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
  # An explicit --github-repo keeps its meaning: a rejected value disables the
  # gate, it does not silently fall back to the origin's slug. Only an absent
  # option derives the slug from the remote.
  if [ "$MW_GITHUB_REPO_SET" = "0" ] && [ -n "$origin_url" ]; then
    MW_GITHUB_REPO="$(github_slug "$origin_url")"
  fi
fi
# A slug is persisted into the unit and the cron line, so validate it before it
# can carry a remote's path or query text. github_slug_valid() is the same rule
# github_slug() applies, including the '.'/'..' refusal that keeps the CI API
# URL from normalizing to a repository that does not exist.
if [ -n "$MW_GITHUB_REPO" ] && ! github_slug_valid "$MW_GITHUB_REPO"; then
  say "warning: the configured GitHub owner/repo is not a valid slug; CI gate disabled"
  MW_GITHUB_REPO=""
fi
# The gate calls the GitHub Actions API; anything else (including a Gitea
# origin) must not silently wait forever, so disable it with a clear warning.
if [ "$MW_REQUIRE_CI" = "1" ] && [ -z "$MW_GITHUB_REPO" ]; then
  say "warning: no GitHub owner/repo is available; CI gate disabled"
  MW_REQUIRE_CI=0
fi

# The updater owns the one list of tools its tick requires (update.sh
# --check-tools), including `dirname`, `timeout`, and the coreutils the installer
# never used to check. Run that list as the deploying user under the exact PATH
# the schedule will use, before a crontab or unit is written: a green install
# must not produce a job that dies before the lock. Cron gets MW_CRON_PATH and
# systemd gets the same value in Environment="PATH=...", so one check is exact
# for both schedulers.
mapfile -t scheduled_env < <(updater_env_assignments)
check_env="$(command -v env)" || die "env is required to run the scheduled-path tool check"
if ! as_user "$check_env" PATH="$MW_CRON_PATH" "${scheduled_env[@]}" \
    "$MW_UPDATE_SCRIPT" --check-tools; then
  die "update.sh cannot run with the scheduled PATH ($MW_CRON_PATH); fix MW_CRON_PATH or install the missing tool"
fi

# Compose reads the project-level .env for ${Docker_path}/${restart}. It is
# often created root-only by the first `sudo docker compose up`; the scheduled
# job runs as the deploying user, so make that one file readable by its owner.
# Cron mode has no sudo to repair it, so it refuses with the remedy instead.
# A symlinked .env is refused before the readability test: `chown`/`chmod`
# dereference, so repairing through a link would hand its target (which may be
# any root-owned file) to the deploying user. Refusing is the guard; resolving
# the link is exactly the operation that must not happen.
top_env="$(dirname "$MW_COMPOSE_FILE")/.env"
if [ -L "$top_env" ]; then
  die "$top_env is a symlink; refusing to change the ownership or mode of its target (replace it with a regular file)"
fi
if [ -e "$top_env" ] && ! as_user test -r "$top_env"; then
  if [ "$MW_SCHEDULE" = "cron" ]; then
    die "$top_env is not readable by $MW_RUN_USER and cron mode cannot chown it; make it readable (for example: sudo chown $MW_RUN_USER $top_env && chmod 600 $top_env)"
  fi
  # Owner only: the file is mode 600, so no group access is needed, and the
  # account's primary group need not be named after the user (nobody/nogroup,
  # LDAP/AD, a shared users group) - the same model the unit's missing Group=.
  chown "$MW_RUN_USER" "$top_env" || die "could not chown $top_env"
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
# Provider keys live in the compose env_file in either mode: image mode mounts
# the published image, and a build-mode compose may still read a secrets file
# into the container's environment. The name is not fixed (the shipped compose
# uses .env; a staged deployment may use .env.modelwatcher), so Compose resolves
# the paths (load_compose_env_files) instead of a YAML guess, and an unsupported
# Compose fails closed. A group/other-readable file exposes every key to every
# local user, so refuse it here with the one-line remedy. No env_file means
# nothing to check; a declared path that does not exist is skipped (Compose
# reports it when it loads the service).
load_compose_env_files
while IFS= read -r env_path; do
  [ -n "$env_path" ] || continue
  case "$env_path" in
    \"*\") env_path=${env_path:1:${#env_path}-2} ;;
    \'*\') env_path=${env_path:1:${#env_path}-2} ;;
  esac
  case "$env_path" in
    /*) ;;
    *) env_path="$(dirname "$MW_COMPOSE_FILE")/$env_path" ;;
  esac
  [ -e "$env_path" ] || continue
  env_mode="$(stat -c '%a' "$env_path" 2>/dev/null || true)"
  case "$env_mode" in
    ''|*[!0-7]*) die "cannot read the mode of env_file $env_path (declared by $MW_COMPOSE_FILE)" ;;
  esac
  env_perms="${env_mode: -3}"
  if [ "${env_perms:1:1}" != "0" ] || [ "${env_perms:2:1}" != "0" ]; then
    die "env_file $env_path (declared by $MW_COMPOSE_FILE) is mode $env_mode; it holds provider keys and must not be group/other-readable: chmod 0600 $env_path"
  fi
done < <(compose_env_paths)
if [ "$MW_MODE" != "image" ]; then
  run_preflight_git -C "$MW_REPO" rev-parse --verify HEAD \
    || die "git checkout is not usable"
  if [ "$MW_BRANCH" != "-" ]; then
    if ! run_preflight_git -C "$MW_REPO" ls-remote --exit-code origin "$MW_BRANCH"; then
      if [ "$MW_SCHEDULE" = "cron" ]; then
        die "cannot read origin/$MW_BRANCH as $MW_RUN_USER within ${MW_PREFLIGHT_TIMEOUT}s (remote: $(remote_origin "${origin_url:-origin}")); make that git credential readable by the user and test with: git -C $MW_REPO ls-remote origin $MW_BRANCH"
      fi
      die "cannot read origin/$MW_BRANCH as $MW_RUN_USER within ${MW_PREFLIGHT_TIMEOUT}s (remote: $(remote_origin "${origin_url:-origin}")); make that git credential readable by the user and test with: sudo -u $MW_RUN_USER -H git -C $MW_REPO ls-remote origin $MW_BRANCH"
    fi
  fi
fi

if [ "$MW_SCHEDULE" = "cron" ]; then
  cron_minutes=$(((interval_seconds + 59) / 60))
  (( cron_minutes >= 1 )) || cron_minutes=1
  # Run the helper in this shell, not in a command substitution: above the
  # 28-day ceiling it exits with the operator-facing error, and a `die` inside
  # `$(...)` would only end the substitution, leaving an empty schedule.
  cron_tmp_init
  cron_schedule "$cron_minutes" >"$MW_CRON_TMP/schedule"
  cron_expr="$(<"$MW_CRON_TMP/schedule")"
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
  say "cron entry enabled: $cron_expr (requested every $cron_minutes minute(s)) as $MW_RUN_USER"
  say "log: $MW_LOG"
else
  unit_dir="$MW_UNIT_DIR"
  unit_env="$(render_unit_env)"
  # The unit names only User=; systemd then takes that account's primary group
  # from the user database. Writing Group=$MW_RUN_USER would assume the primary
  # group name equals the user name, which is false for many valid accounts
  # (nobody/nogroup, LDAP/AD, a shared users group) and makes the unit fail to
  # start with "group not found".
  write_unit_file "$unit_dir/$MW_UNIT.service" <<EOF || die "could not write $unit_dir/$MW_UNIT.service"
[Unit]
Description=ModelWatcher auto-update ($MW_PROJECT/$MW_SERVICE)
Documentation=$(documentation_url "$MW_REPO")
Wants=network-online.target
After=network-online.target docker.service

[Service]
Type=oneshot
User=$MW_RUN_USER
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

  write_unit_file "$unit_dir/$MW_UNIT.timer" <<EOF || die "could not write $unit_dir/$MW_UNIT.timer"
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
      die "first update failed; the cron entry stays installed and will retry (a failed target is backed off before the service is touched again; set MW_FORCE=1 to retry now; log: $MW_LOG)"
    fi
  elif ! systemctl start "$MW_UNIT.service"; then
    journalctl -u "$MW_UNIT.service" -n 60 --no-pager || true
    die "first update failed; the timer stays enabled and will retry (a failed target is backed off before the service is touched again; set MW_FORCE=1 to retry now)"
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
