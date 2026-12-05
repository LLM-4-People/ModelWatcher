"""Shared executable harness for the deploy updater/installer contract tests.

The tests never touch the real Docker daemon, systemd, or the user's crontab:
fake `docker`, `curl`, `git`, `sudo`, `id`, `getent`, `systemctl`, `journalctl`,
`chown`, and `crontab` stubs record argv and return scripted results. The git
repository is a real temporary bare origin + clone, so fast-forward, divergence,
dirty-tree, untracked-overwrite and retry paths execute for real. One world per
test, nothing shared on disk.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UPDATE = ROOT / "scripts" / "deploy" / "update.sh"
INSTALL = ROOT / "scripts" / "deploy" / "install.sh"

# The installer's production cron PATH, prepended with the fake-tool directory
# so the cron-mode preflight exercises the same PATH the scheduled job gets.
DEFAULT_CRON_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

FAKE_DOCKER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "${DOCKER_LOG:-/dev/null}"
# Model the compose tag as a tiny last-write-wins store so a test can prove what
# a later manual `docker compose up` would start. `pull` repoints the service's
# image reference at the pulled digest; `image tag <source> <target>` repoints
# the target. An unset FAKE_TAG_STATE keeps every existing test unchanged.
tag_get() {
  [ -n "${FAKE_TAG_STATE:-}" ] || return 0
  awk -v key="$1" \
    'index($0, key "=") == 1 { value = substr($0, length(key) + 2) } END { print value }' \
    "$FAKE_TAG_STATE" 2>/dev/null
}
tag_set() {
  [ -n "${FAKE_TAG_STATE:-}" ] || return 0
  printf '%s=%s\n' "$1" "$2" >> "$FAKE_TAG_STATE"
}
# Docker resolves a reference to the image's full local id. A test names an
# explicit short->full alias file (reference=id per line); otherwise a reference
# that is itself an id is echoed (a bare 64-hex `compose images -q` form gets the
# sha256: prefix), and a tag resolves through the tag store.
resolve_image() {
  local ref=$1 alias value hex
  if [ -n "${FAKE_IMAGE_ALIASES:-}" ] && [ -f "$FAKE_IMAGE_ALIASES" ]; then
    alias="$(awk -v key="$ref" 'index($0, key "=") == 1 { value = substr($0, length(key) + 2) } END { print value }' "$FAKE_IMAGE_ALIASES")"
    if [ -n "$alias" ]; then printf '%s' "$alias"; return 0; fi
  fi
  value="$(tag_get "$ref")"
  if [ -n "$value" ]; then printf '%s' "$value"; return 0; fi
  case "$ref" in
    sha256:*) hex=${ref#sha256:} ;;
    *) hex=$ref ;;
  esac
  case "$hex" in
    ''|*[!0-9a-f]*) return 1 ;;
  esac
  case "$ref" in
    sha256:*) printf '%s' "$ref" ;;
    *) printf 'sha256:%s' "$ref" ;;
  esac
}
case " $* " in
  *" config --quiet "*)
    [ "${FAKE_COMPOSE_BAD:-0}" = 1 ] && { echo 'compose error: env file not found' >&2; exit 1; }
    exit 0 ;;
  *" config --no-env-resolution "*)
    [ "${FAKE_COMPOSE_NO_ENV_RESOLUTION:-0}" = 1 ] && {
      printf 'unknown flag: --no-env-resolution\n' >&2
      exit 1
    }
    [ -n "${FAKE_COMPOSE_ENV_FILES:-}" ] && printf '%s\n' "$FAKE_COMPOSE_ENV_FILES"
    exit 0 ;;
  *" config --services "*)
    if [ -n "${FAKE_COMPOSE_SERVICES:-}" ]; then
      printf '%s\n' "$FAKE_COMPOSE_SERVICES"
    else
      printf '%s\n' modelwatcher
    fi
    exit 0 ;;
  *" config --images "*) [ -n "${FAKE_IMAGES:-}" ] && printf '%s\n' "$FAKE_IMAGES" | tail -n1; exit 0 ;;
  *" images -q "*) [ -n "${FAKE_IMAGE_ID:-}" ] && printf '%s\n' "$FAKE_IMAGE_ID"; exit 0 ;;
  *" ps -q "*) [ -n "${FAKE_CONTAINER_ID:-}" ] && printf '%s\n' "$FAKE_CONTAINER_ID"; exit 0 ;;
  *" run "*)
    # `config_preflight` pins the candidate with a one-run compose override.
    # Record each -f file's image line so a test can assert the identity.
    previous=""
    for argument in "$@"; do
      if [ "$previous" = "-f" ] && [ -f "$argument" ]; then
        sed -n 's/^[[:space:]]*image:[[:space:]]*//p' "$argument" >> "${CONFIG_CHECK_IMAGE_LOG:-/dev/null}"
      fi
      previous=$argument
    done
    # A document-aware refusal: when the test names a key the running image
    # requires, a preflight that mounts the config snapshot fails if that
    # snapshot's app.yaml lacks it. This models the stale-snapshot case without
    # teaching the updater's code about config keys.
    if [ -n "${FAKE_CONFIG_CHECK_SNAPSHOT_MISSING:-}" ]; then
      snapshot_dir=""
      previous=""
      for argument in "$@"; do
        if [ "$previous" = "-v" ]; then
          case "$argument" in
            *:/opt/modelwatcher-config-snapshot:ro) snapshot_dir=${argument%%:*} ;;
          esac
        fi
        previous=$argument
      done
      if [ -n "$snapshot_dir" ] \
          && ! grep -q -- "$FAKE_CONFIG_CHECK_SNAPSHOT_MISSING" "$snapshot_dir/app.yaml" 2>/dev/null; then
        printf 'config preflight failed: ValueError: app.yaml: %s is required\n' "$FAKE_CONFIG_CHECK_SNAPSHOT_MISSING" >&2
        exit 1
      fi
    fi
    # Deterministic signal window: a test waits for this marker before sending
    # SIGTERM while the preflight is parked, so it never races the run.
    [ -n "${FAKE_CONFIG_CHECK_STARTED:-}" ] && : > "$FAKE_CONFIG_CHECK_STARTED"
    # Park as the direct process, so a caller's signal reaches it without a
    # grandchild keeping the captured output pipe open. An ignored TERM survives
    # exec, which models a checker that needs timeout's --kill-after.
    [ -n "${FAKE_CONFIG_CHECK_SLEEP:-}" ] && {
      [ "${FAKE_CONFIG_CHECK_IGNORE_TERM:-0}" = 1 ] && trap '' TERM
      exec sleep "$FAKE_CONFIG_CHECK_SLEEP"
    }
    case "${FAKE_CONFIG_CHECK:-ok}" in
      ok) exit 0 ;;
      invalid)
        printf 'time="2026-12-01T00:00:00Z" level=warning msg="compose progress noise"\n' >&2
        printf 'config preflight failed: ValueError: app.yaml: testing.max_stream_bytes is required\n' >&2
        exit 1 ;;
      long)
        printf 'config preflight failed: ValueError: %s\n' "$(printf 'x%.0s' {1..500})" >&2
        exit 1 ;;
      *) printf 'docker: Error response from daemon: failed to start preflight container\n' >&2
         exit "${FAKE_CONFIG_CHECK_RC:-125}" ;;
    esac ;;
  *" image inspect "*"{{.Id}}"*)
    # The build-mode rollback proves its snapshot tag still names the captured
    # image id before recreating from it. Docker resolves a short id to the full
    # id here; FAKE_IMAGE_INSPECT_FAIL models an image that is gone.
    [ "${FAKE_IMAGE_INSPECT_FAIL:-0}" = 1 ] && exit 1
    if ! resolved="$(resolve_image "${!#}")"; then exit 1; fi
    [ -n "$resolved" ] && printf '%s\n' "$resolved"
    exit 0 ;;
  *" image inspect "*)
    case " $* " in
      *"org.opencontainers.image.revision"*)
        printf '%s|%s\n' "${FAKE_DIGEST-sha256:digest-a}" "${FAKE_REVISION-}" ;;
      *) printf '%s\n' "${FAKE_DIGEST-sha256:digest-a}" ;;
    esac
    exit 0 ;;
  *" inspect "*".Mounts"*)
    # The config-snapshot capture reads the running container's config bind
    # mount. An unset variable models a deployment with no bind mount. The
    # capture parks here when a test asks, so a signal lands after the marker
    # write and before the snapshot is installed.
    [ -n "${FAKE_SNAPSHOT_STARTED:-}" ] && : > "$FAKE_SNAPSHOT_STARTED"
    [ -n "${FAKE_SNAPSHOT_SLEEP:-}" ] && sleep "$FAKE_SNAPSHOT_SLEEP"
    [ -n "${FAKE_CONFIG_DIR:-}" ] && printf '%s\n' "$FAKE_CONFIG_DIR"
    exit 0 ;;
  *" inspect "*"{{.Image}}"*)
    # The running container's local image id. This is the identity the updater
    # binds the last-good snapshot to and the rollback target it compares
    # against, so both sides read the same value. A successful `up` can move it
    # to FAKE_UP_IMAGE_ID, modelling the container the updater just recreated.
    # FAKE_CONTAINER_IMAGE_EMPTY_WHEN_STATE models a transient inspect failure
    # only while the named id is running, so a test can reach the compose
    # fallback without breaking the post-deploy capture.
    if [ -n "${FAKE_CONTAINER_IMAGE_EMPTY_WHEN_STATE:-}" ] \
        && [ -f "$FAKE_RUNNING_IMAGE_STATE" ] \
        && [ "$(cat "$FAKE_RUNNING_IMAGE_STATE")" = "$FAKE_CONTAINER_IMAGE_EMPTY_WHEN_STATE" ]; then
      exit 0
    fi
    if [ -n "${FAKE_RUNNING_IMAGE_STATE:-}" ] && [ -f "$FAKE_RUNNING_IMAGE_STATE" ]; then
      cat "$FAKE_RUNNING_IMAGE_STATE"
    else
      printf '%s\n' "${FAKE_CONTAINER_IMAGE_ID:-${FAKE_IMAGE_ID:-sha256:0123456789abcdef}}"
    fi
    exit 0 ;;
  *" inspect "*)
    [ "${FAKE_INSPECT_FAIL:-0}" = 1 ] && exit 1
    [ -n "${FAKE_CONTAINER_IMAGE:-}" ] && printf '%s\n' "$FAKE_CONTAINER_IMAGE"; exit 0 ;;
  *" build "*)
    [ -n "${FAKE_BUILD_STARTED:-}" ] && : > "$FAKE_BUILD_STARTED"
    [ -n "${FAKE_BUILD_SLEEP:-}" ] && sleep "$FAKE_BUILD_SLEEP"
    [ "${FAKE_DOCKER_FAIL_BUILD:-0}" = 1 ] && exit 1
    # Model the build tagging the service reference, so a following `up` can be
    # proven to start the candidate while the rollback override starts the
    # previous image id.
    if [ -n "${FAKE_BUILD_IMAGE_ID:-}" ] && [ -n "${FAKE_IMAGES:-}" ]; then
      tag_set "$(printf '%s\n' "$FAKE_IMAGES" | tail -n1)" "$FAKE_BUILD_IMAGE_ID"
    fi
    exit 0 ;;
  *" pull "*)
    [ "${FAKE_DOCKER_FAIL_PULL:-0}" = 1 ] && exit 1
    if [ -n "${FAKE_IMAGES:-}" ]; then
      tag_set "$(printf '%s\n' "$FAKE_IMAGES" | tail -n1)" "${FAKE_DIGEST-sha256:digest-a}"
    fi
    [ -n "${FAKE_PULL_OUTPUT:-}" ] && printf '%s\n' "$FAKE_PULL_OUTPUT"
    exit 0 ;;
  *" tag "*) [ "${FAKE_DOCKER_FAIL_TAG:-0}" = 1 ] && exit 1
    if [ "${1:-}" = "image" ]; then
      source=${3:-} target=${4:-}
    else
      # Build mode uses `docker tag <source> <target>` (three argv).
      source=${2:-} target=${3:-}
    fi
    # A tag points at the resolved full image id, exactly like Docker; a short
    # source with a FAKE_IMAGE_ALIASES entry therefore inspects as the full id.
    resolved="$(resolve_image "$source")" || resolved=$source
    tag_set "$target" "$resolved"
    exit 0 ;;
  *" stop "*) [ "${FAKE_DOCKER_FAIL_STOP:-0}" = 1 ] && exit 1; exit 0 ;;
  *" up "*)
    # The identity the recreate actually starts: a one-run rollback/preflight
    # override wins over the compose service reference. Record it from the tag
    # state before the updater's own successful tick can change it.
    effective=""
    previous=""
    for argument in "$@"; do
      if [ "$previous" = "-f" ] && [ -f "$argument" ]; then
        case "$argument" in
          *.rollback.compose.*)
            line="$(sed -n 's/^[[:space:]]*image:[[:space:]]*//p' "$argument" | tail -n1)"
            [ -n "$line" ] && effective="$line"
            [ -n "${FAKE_ROLLBACK_OVERRIDE_LOG:-}" ] && cat "$argument" >> "$FAKE_ROLLBACK_OVERRIDE_LOG"
            ;;
        esac
      fi
      previous=$argument
    done
    [ -n "$effective" ] || effective="$(printf '%s\n' "${FAKE_IMAGES:-}" | tail -n1)"
    if [ -n "${FAKE_TAG_STATE:-}" ]; then
      started="$(tag_get "$effective")"
      [ -n "$started" ] && printf '%s\n' "$started" >> "${FAKE_UP_IMAGE_LOG:-/dev/null}"
    fi
    # The digest-pinned rollback passes its one-run override as `-f`; park there
    # when a test asks, so a signal lands while that mode-600 file exists.
    case " $* " in
      *.rollback.compose.*)
        [ -n "${FAKE_ROLLBACK_UP_STARTED:-}" ] && : > "$FAKE_ROLLBACK_UP_STARTED"
        [ -n "${FAKE_ROLLBACK_UP_SLEEP:-}" ] && sleep "$FAKE_ROLLBACK_UP_SLEEP"
        ;;
    esac
    n="$(cat "${FAKE_UP_COUNT:-/dev/null}" 2>/dev/null || echo 0)"; n=$((n + 1))
    printf '%s\n' "$n" > "${FAKE_UP_COUNT:-/dev/null}"
    [ "$n" -le "${FAKE_UP_FAIL_TIMES:-0}" ] && exit 1
    # A successful recreate moves the running container to the deployed image.
    # A rollback override restores the previous image, so it does not.
    case " $* " in
      *.rollback.compose.*) ;;
      *)
        if [ -n "${FAKE_UP_IMAGE_ID:-}" ] && [ -n "${FAKE_RUNNING_IMAGE_STATE:-}" ]; then
          printf '%s\n' "$FAKE_UP_IMAGE_ID" > "$FAKE_RUNNING_IMAGE_STATE"
        fi
        ;;
    esac
    exit 0 ;;
esac
exit 0
"""

FAKE_CURL = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "${CURL_LOG:-/dev/null}"
case " $* " in
  *"api.github.com"*)
    [ "${FAKE_CURL_FAIL:-0}" = 1 ] && exit 22
    if [ -n "${FAKE_CI_JSON:-}" ]; then printf '%s\n' "$FAKE_CI_JSON"
    elif [ -n "${FAKE_CI_NEWEST_JSON:-}" ]; then
      # GitHub answers the event-filtered list from the event's own runs; an
      # unfiltered list is the newest run for the SHA whatever triggered it.
      case " $* " in
        *"event=push"*) printf '%s\n' "${FAKE_CI_PUSH_JSON:-{\"workflow_runs\":[]\}}" ;;
        *) printf '%s\n' "$FAKE_CI_NEWEST_JSON" ;;
      esac
    else printf '%s\n' '{"workflow_runs":[{"conclusion":"success"}]}'; fi
    exit 0 ;;
  *) [ "${FAKE_HEALTH_FAIL:-0}" = 1 ] && exit 22; exit 0 ;;
esac
"""

FAKE_ID = """#!/bin/sh
[ "$1" = "-u" ] && { printf '%s\n' "${FAKE_UID:-0}"; exit 0; }
exec /usr/bin/id "$@"
"""
FAKE_GETENT = """#!/bin/sh
# Model one account whose primary group name differs from the user name
# (testuser -> users) and a nobody/nogroup account. Any other account is
# delegated to the real user database, so an unknown user still fails through
# the installer's own `getent passwd` guard.
case "$1" in
  passwd)
    case "${2:-}" in
      testuser) printf '%s\n' 'testuser:x:1000:1000::/home/testuser:/bin/bash'; exit 0 ;;
      nobody) printf '%s\n' 'nobody:x:65534:65534::/nonexistent:/usr/sbin/nologin'; exit 0 ;;
    esac
    exec __REAL_GETENT__ passwd "${2:-}" ;;
  group)
    case "${2:-}" in
      users) printf '%s\n' 'users:x:100:'; exit 0 ;;
      nogroup) printf '%s\n' 'nogroup:x:65534:'; exit 0 ;;
      docker) printf '%s\n' 'docker:x:999:'; exit 0 ;;
    esac
    # Only those three groups exist: `testuser` has no group of its own, so a
    # user:user chown fails here exactly as it would on a host whose account
    # uses nobody/nogroup, an LDAP/AD group, or a shared users group.
    exit 2 ;;
esac
exit 2
"""
FAKE_SUDO = """#!/usr/bin/env bash
printf '%s\n' "$*" >> "${SUDO_LOG:-/dev/null}"
[ "$1" = "-u" ] && shift 2
[ "$1" = "-H" ] && shift
if [ "${FAKE_ENV_UNREADABLE:-0}" = 1 ]; then
  case " $* " in *" test -r "*) exit 1 ;; esac
fi
exec "$@"
"""
FAKE_TEST = """#!/bin/sh
if [ "${FAKE_ENV_UNREADABLE:-0}" = 1 ] && [ "$1" = "-r" ]; then exit 1; fi
exec /usr/bin/test "$@"
"""
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
printf '%s\n' "$*" >> "${SYSTEMCTL_LOG:-/dev/null}"
exit 0
"""
FAKE_JOURNALCTL = """#!/usr/bin/env bash
printf '%s\n' "$*" >> "${JOURNAL_LOG:-/dev/null}"
exit 0
"""
FAKE_CHOWN = """#!/usr/bin/env bash
printf '%s\n' "$*" >> "${CHOWN_LOG:-/dev/null}"
spec=$1
group=""
case "$spec" in *:*) group=${spec#*:} ;; esac
if [ -n "$group" ] && ! getent group "$group" >/dev/null 2>&1; then
  printf 'chown: invalid group: %s\n' "$spec" >&2
  exit 1
fi
exit 0
"""
FAKE_GIT = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "${GIT_LOG:-/dev/null}"
printf '%s|HOME=%s|PROMPT=%s|ASKPASS=%s|SSH=%s\n' "$*" "$HOME" \
  "${GIT_TERMINAL_PROMPT:-}" "${GIT_ASKPASS:-}" "${SSH_ASKPASS:-}" \
  >> "${GIT_ENV_LOG:-/dev/null}"
case " $* " in
  *" ls-remote "*|*" fetch "*)
    if [ -n "${FAKE_GIT_STDERR:-}" ]; then
      printf '%s\n' "$FAKE_GIT_STDERR" >&2
      exit "${FAKE_GIT_RC:-128}"
    fi
    ;;
esac
case " $* " in
  *" ls-remote "*) [ -n "${FAKE_GIT_SLEEP:-}" ] && exec sleep "$FAKE_GIT_SLEEP" ;;
esac
exec __REAL_GIT__ "$@"
"""

# A crontab that behaves like Vixie cron's CLI: `-l` prints the current table
# (or the standard "no crontab" diagnostic) and `-` replaces it from stdin.
FAKE_CRONTAB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "${CRONTAB_LOG:-/dev/null}"
table="${FAKE_CRONTAB_FILE:?FAKE_CRONTAB_FILE is not set}"
case "${1:-}" in
  -l)
    if [ -f "$table" ]; then
      cat "$table"
    else
      printf 'no crontab for %s\n' "$(id -un)" >&2
      exit 1
    fi
    ;;
  -)
    cat > "$table"
    ;;
  *)
    printf 'crontab: unsupported arguments: %s\n' "$*" >&2
    exit 2
    ;;
esac
"""

# Stand-in for the real update cycle when a test only needs to observe the
# environment a scheduler passes. It never calls docker, git, or systemctl.
FAKE_UPDATE = r"""#!/usr/bin/env bash
# The installer runs the updater's own self-check before writing a schedule.
# A recorder that models update.sh must answer it without running docker.
if [ "${1:-}" = "--check-tools" ]; then
  exit 0
fi
{
  printf 'MW_REPO=%s\n' "${MW_REPO-}"
  printf 'MW_COMPOSE_FILE=%s\n' "${MW_COMPOSE_FILE-}"
  printf 'MW_PROJECT=%s\n' "${MW_PROJECT-}"
  printf 'MW_SERVICE=%s\n' "${MW_SERVICE-}"
  printf 'MW_MODE=%s\n' "${MW_MODE-}"
  printf 'MW_BRANCH=%s\n' "${MW_BRANCH-}"
  printf 'MW_HEALTH_URL=%s\n' "${MW_HEALTH_URL-}"
  printf 'MW_REQUIRE_CI=%s\n' "${MW_REQUIRE_CI-}"
  printf 'MW_GITHUB_REPO=%s\n' "${MW_GITHUB_REPO-}"
  printf 'MW_LOCK_FILE=%s\n' "${MW_LOCK_FILE-}"
  printf 'MW_STATE_FILE=%s\n' "${MW_STATE_FILE-}"
  printf 'PATH=%s\n' "${PATH-}"
} > "${FAKE_UPDATE_ENV_LOG:?FAKE_UPDATE_ENV_LOG is not set}"
printf 'fake update ran\n'
[ "${FAKE_UPDATE_FAIL:-0}" = 1 ] && exit 1
exit 0
"""


def _stub(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=True
    ).stdout.strip()


def compose_env_listing(*, block=(), mapping=()) -> str:
    """Compose-normalized `config --no-env-resolution` output for two services.

    ``block`` renders the plain ``- PATH`` list form and ``mapping`` the
    ``- path: PATH`` (+ ``required: false``) form, so the installer's parser is
    exercised against both shapes Compose has emitted. Paths are printed
    verbatim; tests pass absolute paths, as Compose resolves them.
    """
    lines = [
        "services:",
        "  modelwatcher:",
        "    image: testproj-modelwatcher",
    ]
    if block:
        lines.append("    env_file:")
        lines.extend(f"      - {path}" for path in block)
    lines.extend(["  sidecar:", "    image: sidecar-image"])
    if mapping:
        lines.append("    env_file:")
        for path in mapping:
            lines.extend([f"      - path: {path}", "        required: false"])
    return "\n".join(lines) + "\n"


def make_world(tmp_path: Path) -> dict:
    if shutil.which("git") is None or shutil.which("bash") is None:
        pytest.skip("git and bash are required")
    origin, seed, repo = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    _git(seed, "config", "user.email", "test@example.com")
    _git(seed, "config", "user.name", "Test")
    (seed / "app.txt").write_text("one\n")
    _git(seed, "add", "app.txt")
    _git(seed, "commit", "-m", "one")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "-u", "origin", "main")
    _git(origin, "symbolic-ref", "HEAD", "refs/heads/main")
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "scripts" / "deploy").mkdir(parents=True)
    # Copy the whole deploy directory: update.sh runs check_config.py from the
    # checkout, so a hand-listed pair would silently omit a new helper.
    for source in sorted((ROOT / "scripts" / "deploy").iterdir()):
        if not source.is_file():
            continue
        dest = repo / "scripts" / "deploy" / source.name
        dest.write_bytes(source.read_bytes())
        dest.chmod(0o755 if source.suffix == ".sh" else 0o644)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in {
        "docker": FAKE_DOCKER, "curl": FAKE_CURL, "id": FAKE_ID,
        "getent": FAKE_GETENT.replace(
            "__REAL_GETENT__", shutil.which("getent") or "/usr/bin/getent"
        ), "sudo": FAKE_SUDO, "systemctl": FAKE_SYSTEMCTL,
        "journalctl": FAKE_JOURNALCTL, "chown": FAKE_CHOWN, "crontab": FAKE_CRONTAB,
        "test": FAKE_TEST,
        "git": FAKE_GIT.replace("__REAL_GIT__", shutil.which("git") or "/usr/bin/git"),
    }.items():
        _stub(bindir / name, body)
    compose = tmp_path / "deploy" / "compose.yml"
    compose.parent.mkdir()
    compose.write_text(
        "services:\n  modelwatcher:\n    image: testproj-modelwatcher\n"
        "  sidecar:\n    image: sidecar-image\n"
    )
    # What `docker compose ... config --no-env-resolution` reports for that
    # world: two services, the plain block-list form and the `- path:` mapping
    # form. The files do not exist until a test creates them, so every other
    # test sees "no env_file to check".
    env_listing = compose_env_listing(
        block=[
            str(tmp_path / "deploy" / ".env.one"),
            str(tmp_path / "deploy" / ".env.two"),
        ],
        mapping=[str(tmp_path / "deploy" / ".env.modelwatcher")],
    )
    units = tmp_path / "units"
    units.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bindir}:{env['PATH']}", "GIT_TERMINAL_PROMPT": "0",
            "DOCKER_LOG": str(tmp_path / "docker.log"),
            "CURL_LOG": str(tmp_path / "curl.log"),
            "SUDO_LOG": str(tmp_path / "sudo.log"),
            "SYSTEMCTL_LOG": str(tmp_path / "systemctl.log"),
            "JOURNAL_LOG": str(tmp_path / "journal.log"),
            "CHOWN_LOG": str(tmp_path / "chown.log"),
            "GIT_LOG": str(tmp_path / "git.log"),
            "GIT_ENV_LOG": str(tmp_path / "git-env.log"),
            "CRONTAB_LOG": str(tmp_path / "crontab.log"),
            "FAKE_CRONTAB_FILE": str(tmp_path / "crontab.txt"),
            "FAKE_UPDATE_ENV_LOG": str(tmp_path / "update-env.log"),
            "MW_CRON_PATH": f"{bindir}:{DEFAULT_CRON_PATH}",
            "MW_REPO": str(repo), "MW_COMPOSE_FILE": str(compose),
            "MW_PROJECT": "testproj", "MW_SERVICE": "modelwatcher",
            "MW_BRANCH": "main", "MW_HEALTH_URL": "",
            "MW_LOCK_FILE": str(tmp_path / "update.lock"),
            "MW_STATE_FILE": str(tmp_path / "deployed"),
            "MW_STOP_TIMEOUT": "60", "MW_WAIT_TIMEOUT": "1",
            "MW_UNIT_DIR": str(units),
            "FAKE_IMAGE_ID": "sha256:0123456789abcdef",
            "FAKE_CONTAINER_ID": "container123",
            "FAKE_CONTAINER_IMAGE": "testproj-modelwatcher",
            "FAKE_IMAGES": "testproj-modelwatcher",
            "FAKE_COMPOSE_ENV_FILES": env_listing,
            "FAKE_COMPOSE_SERVICES": "modelwatcher\nsidecar",
            "FAKE_REVISION": "1111111111111111111111111111111111111111",
            "FAKE_UP_COUNT": str(tmp_path / "up.count"),
            "FAKE_TAG_STATE": str(tmp_path / "tag.state"),
            "FAKE_IMAGE_ALIASES": str(tmp_path / "image-aliases"),
            "FAKE_RUNNING_IMAGE_STATE": str(tmp_path / "running-image.state"),
            "FAKE_UP_IMAGE_LOG": str(tmp_path / "up-image.log"),
            "FAKE_ROLLBACK_OVERRIDE_LOG": str(tmp_path / "rollback-override.log"),
            "CONFIG_CHECK_IMAGE_LOG": str(tmp_path / "config-check-image.log"),
        }
    )
    return {
        "tmp": tmp_path, "seed": seed, "repo": repo, "compose": compose,
        "units": units, "log": tmp_path / "docker.log",
        "curl_log": tmp_path / "curl.log", "git_log": tmp_path / "git.log",
        "git_env_log": tmp_path / "git-env.log", "env": env,
    }


def env(world, **overrides) -> dict:
    merged = dict(world["env"])
    merged.update(overrides)
    return merged


def run_update(world, **overrides):
    merged = env(world, **overrides)
    Path(merged["FAKE_UP_COUNT"]).unlink(missing_ok=True)
    return subprocess.run(
        ["bash", str(UPDATE)], env=merged, text=True, capture_output=True, check=False
    )


def popen_update(world, *, new_session: bool = False, **overrides):
    merged = env(world, **overrides)
    Path(merged["FAKE_UP_COUNT"]).unlink(missing_ok=True)
    return subprocess.Popen(
        ["bash", str(UPDATE)], env=merged, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=new_session,
    )


def calls(world, log="log") -> list[str]:
    path = world[log]
    return path.read_text().splitlines() if path.exists() else []


def mutating(calls_: list[str]) -> list[str]:
    return [c for c in calls_ if re.search(r" (build|pull|stop|up|tag)( |$)", f" {c} ")]


def push(world, content: str, message: str, name: str = "app.txt") -> str:
    (world["seed"] / name).write_text(content)
    _git(world["seed"], "add", name)
    _git(world["seed"], "commit", "-m", message)
    _git(world["seed"], "push", "origin", "main")
    return _git(world["seed"], "rev-parse", "HEAD")


def head(world, rev: str = "HEAD") -> str:
    return _git(world["repo"], "rev-parse", rev)


def marker(world) -> Path:
    return Path(world["env"]["MW_STATE_FILE"])


def failure_record(world) -> Path:
    """The image-mode failed-target record update.sh derives from the marker."""
    return Path(world["env"]["MW_STATE_FILE"] + ".failed")


def failure_fields(path: Path) -> dict[str, str]:
    """Parse the one-key-per-line failure record (last value wins)."""
    fields: dict[str, str] = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition("=")
        if key:
            fields[key] = value
    return fields


def write_compose(world, body: str) -> Path:
    """Replace the world's compose file with a test-specific document."""
    world["compose"].write_text(body)
    return world["compose"]


def install(world, *args, _timeout=None, **overrides):
    return subprocess.run(
        [
            "bash", str(world["repo"] / "scripts" / "deploy" / "install.sh"),
            "--repo", str(world["repo"]), "--compose-file", str(world["compose"]),
            "--project", "testproj", "--service", "modelwatcher",
            "--user", "testuser", "--health-url", "none", *args,
        ],
        env=env(world, **overrides), text=True, capture_output=True,
        check=False, timeout=_timeout,
    )


def install_cron(world, *args, _timeout=None, **overrides):
    """Run the installer in no-sudo cron mode as this test process's user."""
    merged = env(world, **overrides)
    merged.setdefault("FAKE_UID", "1000")
    if "HOME" not in overrides:
        home = world["tmp"] / "home"
        home.mkdir(exist_ok=True)
        merged["HOME"] = str(home)
    if "XDG_STATE_HOME" not in overrides:
        merged["XDG_STATE_HOME"] = str(world["tmp"] / "state")
    return subprocess.run(
        [
            "bash", str(world["repo"] / "scripts" / "deploy" / "install.sh"),
            "--repo", str(world["repo"]), "--compose-file", str(world["compose"]),
            "--project", "testproj", "--service", "modelwatcher",
            "--health-url", "none", "--schedule", "cron", *args,
        ],
        env=merged, text=True, capture_output=True,
        check=False, timeout=_timeout,
    )


def record_update(world) -> Path:
    """Replace the repo's update.sh with an env recorder (never runs docker)."""
    path = world["repo"] / "scripts" / "deploy" / "update.sh"
    path.write_text(FAKE_UPDATE)
    path.chmod(0o755)
    return path


def tag_state(world, image: str) -> str:
    """The identity the fake compose image reference currently resolves to.

    ``pull`` repoints it at the pulled digest and ``image tag <source> <target>``
    repoints it at ``source``; the last write wins, as a Docker tag does.
    """
    path = Path(world["env"]["FAKE_TAG_STATE"])
    value = ""
    for line in path.read_text().splitlines() if path.exists() else []:
        key, _, source = line.partition("=")
        if key == image:
            value = source
    return value


def crontab_lines(world) -> list[str]:
    path = Path(world["env"]["FAKE_CRONTAB_FILE"])
    return path.read_text().splitlines() if path.exists() else []


def recorded_update_env(world) -> dict[str, str]:
    path = Path(world["env"]["FAKE_UPDATE_ENV_LOG"])
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        name, _, value = line.partition("=")
        values[name] = value
    return values


def ilog(world, name: str) -> list[str]:
    path = world["tmp"] / name
    return path.read_text().splitlines() if path.exists() else []
