#!/usr/bin/env bash
# Shared URL rendering for the deploy scripts. Sourced by install.sh and
# update.sh; it is not executed on its own.
#
# A git remote may carry a credential in userinfo (https://user:token@host) or
# in the query string (https://host/repo.git?token=SECRET), and git's own
# stderr can echo the whole remote when a fetch/ls-remote fails. Neither may
# reach an operator log: only scheme://host[:port] survives.
set -euo pipefail

# Split an scp-style remote at its host/path separator: the first colon
# outside a bracketed IPv6 literal. The path may itself contain ':' and '@'
# (a token in a repository name, for example), so parsing from the right used
# to treat a path fragment as the authority. Prints the authority on the first
# line and the path (possibly empty) on the second.
scp_parts() {
  local value=$1 char i=0 in_brackets=0 authority="" path=""
  while [ "$i" -lt "${#value}" ]; do
    char=${value:i:1}
    case "$char" in
      '[') in_brackets=1 ;;
      ']') in_brackets=0 ;;
      ':')
        if [ "$in_brackets" -eq 0 ]; then
          authority=${value:0:i}
          path=${value:i+1}
          break
        fi
        ;;
    esac
    i=$((i + 1))
  done
  [ -n "$authority" ] || authority=$value
  printf '%s\n%s\n' "$authority" "$path"
}

# Render one remote value as a log-safe origin. A remote URL may embed a
# credential and may carry a query or fragment, so a fatal message must never
# interpolate the raw value. This helper keeps only scheme://host[:port] and
# never emits userinfo, query, or fragment; CR/LF are flattened so one remote
# cannot forge log lines. It also accepts scp-style [user@]host:path, bare local
# paths, and bracketed IPv6 literals for the installer's diagnostic message.
remote_origin() {
  local value=$1 scheme rest host port authority parts
  value=${value//$'\n'/}
  value=${value//$'\r'/}
  case "$value" in
    *://*)
      scheme=${value%%://*}
      rest=${value#*://}
      rest=${rest%%[/?#]*}       # authority only: drop path, query, fragment
      rest=${rest##*@}           # drop userinfo before splitting the port
      host=$rest
      port=""
      case "$rest" in
        \[*\]:*)
          host=${rest%:*}
          port=${rest##*:}
          ;;
        \[*\])
          ;;
        *:*:*)
          # An unbracketed IPv6 literal cannot carry a port; keep it whole.
          ;;
        *:*)
          host=${rest%%:*}
          port=${rest##*:}
          ;;
      esac
      case "$port" in
        ''|*[!0-9]*) printf '%s://%s\n' "$scheme" "$host" ;;
        *) printf '%s://%s:%s\n' "$scheme" "$host" "$port" ;;
      esac
      ;;
    /*|./*|../*)
      # A bare local path carries no userinfo, query, or fragment.
      printf '%s\n' "$value"
      ;;
    *:*)
      # The authority ends at the host/path separator; only that part can
      # carry userinfo, and a path containing '@' must never be printed as an
      # authority.
      parts=$(scp_parts "$value")
      authority=${parts%%$'\n'*}
      printf '%s\n' "${authority##*@}"
      ;;
    *)
      printf '%s\n' "$value"
      ;;
  esac
}

# The one owner of a persisted CI slug's shape: exactly owner/repo, each a
# non-empty path segment of letters, digits, '.', '_' or '-'. A bare '.' or
# '..' segment is refused even though it matches the character class: the CI
# API URL normalizes `/repos/a/..` to `/repos/`, so the gate would wait forever
# on a URL that names no repository.
github_slug_valid() {
  local value=$1 owner repo
  case "$value" in
    */*) ;;
    *) return 1 ;;
  esac
  owner=${value%%/*}
  repo=${value#*/}
  case "$repo" in */*|"") return 1 ;; esac
  case "$owner" in ""|.|..|*[!A-Za-z0-9_.-]*) return 1 ;; esac
  case "$repo" in ""|.|..|*[!A-Za-z0-9_.-]*) return 1 ;; esac
  return 0
}

# Print the GitHub owner/repo a remote names, or nothing. Only a remote whose
# host is github.com and whose path is exactly two safe segments yields a slug;
# a query, fragment, extra path segment, userinfo, or non-GitHub host can never
# be printed or persisted. install.sh calls this instead of slicing the raw
# remote, which is how a path or query token used to reach a log and the unit.
github_slug() {
  local value=$1 scheme rest host path authority parts
  value=${value//$'\n'/}
  value=${value//$'\r'/}
  case "$value" in
    *://*)
      rest=${value#*://}
      rest=${rest%%[?#]*}          # drop query and fragment before the path
      host=${rest%%/*}
      host=${host##*@}
      path=${rest#*/}
      ;;
    *:*)
      # scp-style [user@]host:path; the host/path separator is the first colon
      # outside a bracketed IPv6 literal. Git accepts the no-user spelling too
      # (`github.com:org/repo`), and the path may contain '@', which must not
      # be read as userinfo.
      parts=$(scp_parts "$value")
      authority=${parts%%$'\n'*}
      path=${parts#*$'\n'}
      host=${authority##*@}
      ;;
    *)
      return 0
      ;;
  esac
  host=${host,,}                   # GitHub hosts are case-insensitive
  host=${host#www.}
  host=${host%%:*}                 # a default port does not change the repo
  [ "$host" = "github.com" ] || return 0
  path=${path%%[?#]*}
  path=${path#/}
  while [ "${path%/}" != "$path" ]; do path=${path%/}; done
  path=${path%.git}
  github_slug_valid "$path" || return 0
  printf '%s\n' "$path"
}

# Redact authority-shaped userinfo that git prints without a URL, such as
# `fatal: unable to look up token@host (port 9418)` from the git:// transport
# or a `user@host` in an ssh diagnostic. The token must begin at a line
# boundary or after whitespace, a quote, or a bracketing character, so a path
# fragment is not mistaken for an authority. Only the host survives; a password
# may contain ':' and userinfo may contain '@' (the last '@' separates it), and
# a bracketed IPv6 host keeps its brackets.
scrub_authorities() {
  local line=$1 out="" before prefix host rest
  local re=$'(^|[[:space:]"\'`(<])([^[:space:]"\'<>`/]+@(\\[[0-9A-Fa-f:.]+\\]|[A-Za-z0-9._-]+))'
  while [[ $line =~ $re ]]; do
    before=${line%%"${BASH_REMATCH[0]}"*}
    prefix=${BASH_REMATCH[1]}
    host=${BASH_REMATCH[3]}
    rest=${line#*"${BASH_REMATCH[0]}"}
    out+="$before$prefix$host"
    line=$rest
  done
  printf '%s\n' "$out$line"
}

# Replace every URL and every bare authority-shaped userinfo in stdin with its
# origin/host; every other byte of text is preserved. Every scheme spelling a
# remote can use (`ssh://`, `git://`, ...) is recognised, not only http(s), so
# a userinfo credential is removed before it can reach a log. The URL run stops
# at a space and at the angle brackets/backticks that delimit one in a log
# line; other control characters are consumed inside the run so a tab in a path
# cannot leave its tail behind. A quote inside a run belongs to it (a git-quoted
# path or query may legally contain one), and only a trailing quote is peeled
# back as punctuation; a quote that ends the run is re-appended. Trailing
# punctuation is peeled off before rendering so the surrounding sentence
# survives. The origin itself is rendered by remote_origin(), the one parser,
# never by a second URL implementation.
scrub_urls() {
  local line out prefix url rendered trailing char
  local re=$'[A-Za-z][A-Za-z0-9+.-]*://[^/ "<>`][^ "<>`]*'
  while IFS= read -r line || [ -n "$line" ]; do
    out=""
    while [[ $line =~ $re ]]; do
      url=${BASH_REMATCH[0]}
      prefix=${line%%"$url"*}
      line=${line#*"$url"}
      trailing=""
      while [ -n "$url" ]; do
        char=${url: -1}
        case "$char" in
          '.'|','|';'|':'|'!'|'?'|')'|']'|'}'|"'"|'"')
            trailing="$char$trailing"
            url=${url:0:${#url}-1}
            ;;
          *) break ;;
        esac
      done
      rendered=$(remote_origin "$url")
      out+="$prefix$rendered$trailing"
    done
    scrub_authorities "$out$line"
  done
}

# Run git with its stderr captured and scrubbed. Stdout is untouched, so this
# wrapper works inside command substitutions as well as at top level; the exit
# status is the git command's own. A temp file keeps the scrub synchronous, so
# a fatal line cannot race a following log message. The updater creates and
# registers MW_GIT_ERR_FILE once in its parent shell, after it enters the
# repository: a per-call mktemp inside a command substitution cannot be
# registered (the variable update is lost with the subshell), so a SIGTERM
# could exit through the trap before the function's own rm. Callers that do not
# define it (the mirror sync script) get the per-call temp and their own rm.
# If no file can be created, fail closed rather than print an unscrubbed remote.
git_logged() {
  local err=${MW_GIT_ERR_FILE:-} rc=0 fallback=0
  if [ -n "$err" ]; then
    if ! : >"$err"; then
      printf 'deploy: ERROR: cannot truncate the temporary git output file\n' >&2
      return 1
    fi
  else
    if ! err="$(mktemp "${TMPDIR:-/tmp}/modelwatcher-git.XXXXXX")"; then
      printf 'deploy: ERROR: cannot create a temporary file for git output\n' >&2
      return 1
    fi
    fallback=1
  fi
  if command git "$@" 2>"$err"; then
    rc=0
  else
    rc=$?
  fi
  if [ -s "$err" ]; then
    scrub_urls <"$err" >&2
  fi
  if [ "$fallback" = "1" ]; then
    rm -f -- "$err"
  else
    # Keep the registered file at its private mode and empty between calls;
    # the EXIT/TERM cleanup owns the path itself.
    : >"$err"
  fi
  return "$rc"
}
