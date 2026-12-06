"""Round-35 S6 prevention: updater pull policy, snapshot mode, git temp.

Each case names the v1.2.10 behaviour it forbids. The fake harness is the only
Docker/Compose/git contact; no daemon, registry, or real repository is touched.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import _deploy_harness as H

ROOT = H.ROOT
UPDATE = ROOT / "scripts" / "deploy" / "update.sh"

IMAGE = "ghcr.io/llm-4-people/modelwatcher:latest"
DIGEST_A = f"{IMAGE}@sha256:" + "a" * 64
DIGEST_B = f"{IMAGE}@sha256:" + "b" * 64
ID_A = "sha256:" + "a" * 64
ID_B = "sha256:" + "b" * 64
BASE_COMPOSE = f"services:\n  modelwatcher:\n    image: {IMAGE}\n"
POLICY_ALWAYS = BASE_COMPOSE + "    pull_policy: always\n"
POLICY_NEVER = BASE_COMPOSE + "    pull_policy: never\n"
BUILD_COMPOSE = (
    "services:\n  modelwatcher:\n    image: testproj-modelwatcher\n"
    "    pull_policy: always\n"
)

# A faithful-enough model of Compose's mustPull policy (cmd/compose/create.go,
# pkg/compose/pull.go): `--pull never` overrides a service policy; `pull
# --policy always` overrides a service `never`/`build`; a bare id or a local
# tag is not a pullable registry reference; a registry tag pull moves the tag.
POLICY_WRAPPER = r"""#!/usr/bin/env bash
set -u
printf '%s\n' "$*" >> "$POLICY_LOG"
args=("$@")
cmd=""
for arg in "${args[@]}"; do
  case "$arg" in
    up|run|pull) cmd=$arg; break ;;
  esac
done
policy=""
image=""
files=()
for ((i = 0; i < ${#args[@]}; i++)); do
  if [ "${args[i]}" = "-f" ] && [ $((i + 1)) -lt ${#args[@]} ]; then
    files+=("${args[i + 1]}")
  fi
done
for f in "${files[@]}"; do
  [ -f "$f" ] || continue
  line="$(sed -n 's/^[[:space:]]*image:[[:space:]]*//p' "$f" | tail -n1)"
  [ -n "$line" ] && image=${line%\"} && image=${image#\"}
  line="$(sed -n 's/^[[:space:]]*pull_policy:[[:space:]]*//p' "$f" | tail -n1)"
  [ -n "$line" ] && policy=$line
done
pull_never=0
pull_always_flag=0
for ((i = 0; i < ${#args[@]}; i++)); do
  [ "${args[i]}" = "--pull=never" ] && pull_never=1
  if [ "${args[i]}" = "--pull" ] && [ "${args[i + 1]:-}" = never ]; then pull_never=1; fi
  [ "${args[i]}" = "--policy=always" ] && pull_always_flag=1
  if [ "${args[i]}" = "--policy" ] && [ "${args[i + 1]:-}" = always ]; then pull_always_flag=1; fi
done
if [ "$cmd" = "pull" ]; then
  case "$policy" in
    never|build)
      if [ "$pull_always_flag" = 0 ]; then
        printf 'modelwatcher Skipped Image is already present locally\n'
        printf 'POLICY pull skipped %s\n' "$policy" >> "$POLICY_LOG"
        exit 0
      fi
      ;;
  esac
fi
if [ "$cmd" = "run" ] && [ "$policy" = "never" ]; then
  printf 'POLICY run pinned never\n' >> "$POLICY_LOG"
fi
if [ -n "$cmd" ] && [ "$cmd" != "pull" ] && [ "$policy" = always ] && [ "$pull_never" = 0 ] && [ -n "$image" ]; then
  case "$image" in
    *@sha256:*)
      printf 'POLICY %s pull-sim digest %s\n' "$cmd" "$image" >> "$POLICY_LOG" ;;
    sha256:*|testproj-*)
      printf 'Error response from daemon: pull access denied for %s\n' "$image" >&2
      printf 'POLICY %s UNEXPECTED-PULL %s\n' "$cmd" "$image" >> "$POLICY_LOG"
      exit 1 ;;
    *)
      printf '%s=%s\n' "$image" "${REGISTRY_LATEST:-}" >> "$FAKE_TAG_STATE"
      printf 'POLICY %s UNEXPECTED-PULL %s\n' "$cmd" "$image" >> "$POLICY_LOG" ;;
  esac
fi
exec "$REAL_DOCKER" "$@"
"""


def _policy_world(tmp_path: Path, compose: str) -> tuple[dict, dict]:
    world = H.make_world(tmp_path)
    H.write_compose(world, compose)
    bindir = Path(world["env"]["PATH"].split(":")[0])
    wrap = tmp_path / "policy-bin"
    wrap.mkdir()
    (wrap / "docker").write_text(POLICY_WRAPPER)
    (wrap / "docker").chmod(0o755)
    env = {
        "PATH": f"{wrap}:{world['env']['PATH']}",
        "REAL_DOCKER": str(bindir / "docker"),
        "POLICY_LOG": str(tmp_path / "policy.log"),
    }
    return world, env


def _policies(env: dict) -> str:
    path = Path(env["POLICY_LOG"])
    return path.read_text() if path.exists() else ""


def _up_images(world) -> list[str]:
    path = Path(world["env"]["FAKE_UP_IMAGE_LOG"])
    return path.read_text().splitlines() if path.exists() else []


def _live_config(tmp_path: Path, mode: int = 0o755) -> Path:
    config = tmp_path / "live-config"
    # Populate while owner-writable, then apply the live mode last: a 0555 config
    # directory cannot receive its documents after the final chmod.
    config.mkdir(mode=0o700)
    (config / "app.yaml").write_text("app: {}\n")
    (config / "models.yaml").write_text("providers: []\n")
    for name in ("app.yaml", "models.yaml"):
        (config / name).chmod(0o644)
    config.chmod(mode)
    return config


def _write_running(world, image_id: str) -> None:
    Path(world["env"]["FAKE_RUNNING_IMAGE_STATE"]).write_text(image_id)


def _image_env(env: dict, **overrides) -> dict:
    merged = dict(env)
    merged.update(
        {
            "MW_MODE": "image",
            "MW_BRANCH": "-",
            "FAKE_IMAGES": IMAGE,
            "FAKE_CONTAINER_IMAGE": IMAGE,
        }
    )
    merged.update(overrides)
    return merged


# --- S6-R35-1: pull_policy: always and the rollback path --------------------


def test_round35_image_rollback_starts_the_previous_image_with_pull_policy_always(
    tmp_path,
):
    """A failed candidate must roll back to A, not re-pull B during the start."""
    world, policy = _policy_world(tmp_path, BASE_COMPOSE)
    config = _live_config(tmp_path)
    _write_running(world, ID_A)
    env = _image_env(
        policy,
        FAKE_CONTAINER_ID="container123",
        FAKE_UP_IMAGE_ID=ID_A,
        FAKE_CONFIG_DIR=str(config),
    )
    first = H.run_update(
        world, **env, FAKE_DIGEST=DIGEST_A, REGISTRY_LATEST=DIGEST_A
    )
    assert first.returncode == 0, first.stderr
    H.write_compose(world, POLICY_ALWAYS)
    second = H.run_update(
        world,
        **env,
        FAKE_DIGEST=DIGEST_B,
        REGISTRY_LATEST=DIGEST_B,
        FAKE_UP_FAIL_TIMES="1",
    )
    assert second.returncode == 1, second.stderr
    assert "rolled back to" in second.stderr, second.stderr
    assert "ERROR: rollback" not in second.stderr, second.stderr
    assert _up_images(world)[-1] == ID_A, _up_images(world)
    assert H.tag_state(world, IMAGE) == ID_A
    assert H.marker(world).read_text().strip() == DIGEST_A
    assert "UNEXPECTED-PULL" not in _policies(policy), _policies(policy)


def test_round35_no_snapshot_rollback_survives_pull_policy_always(tmp_path):
    """The pre-stop rollback check must not mistake a policy pull for a bad doc."""
    world, policy = _policy_world(tmp_path, BASE_COMPOSE)
    config = _live_config(tmp_path)
    env = _image_env(
        policy,
        FAKE_IMAGE_ID="",
        FAKE_CONTAINER_IMAGE="",
        FAKE_CONFIG_DIR=str(config),
    )
    first = H.run_update(
        world,
        **env,
        FAKE_CONTAINER_ID="",
        FAKE_DIGEST=DIGEST_A,
        REGISTRY_LATEST=DIGEST_A,
    )
    assert first.returncode == 0, first.stderr
    assert not Path(str(H.marker(world)) + ".config").exists()
    H.write_compose(world, POLICY_ALWAYS)
    _write_running(world, ID_A)
    second = H.run_update(
        world,
        **env,
        FAKE_CONTAINER_ID="container123",
        FAKE_UP_IMAGE_ID=ID_A,
        FAKE_DIGEST=DIGEST_B,
        REGISTRY_LATEST=DIGEST_B,
        FAKE_UP_FAIL_TIMES="1",
    )
    assert second.returncode == 1, second.stderr
    assert "rolled back to" in second.stderr, second.stderr
    assert "keeps running" not in second.stderr, second.stderr
    assert _up_images(world)[-1] == ID_A, _up_images(world)
    assert H.tag_state(world, IMAGE) == ID_A


def test_round35_build_rollback_starts_the_local_rollback_tag(tmp_path):
    """The build-mode override must not try to pull a local-only rollback tag."""
    world, policy = _policy_world(tmp_path, BUILD_COMPOSE)
    config = _live_config(tmp_path)
    _write_running(world, ID_A)
    env = dict(policy)
    env.update(
        {
            "MW_MODE": "build",
            "MW_BRANCH": "main",
            "FAKE_IMAGES": "testproj-modelwatcher",
            "FAKE_CONTAINER_IMAGE": "testproj-modelwatcher",
            "FAKE_CONTAINER_ID": "container123",
            "FAKE_CONTAINER_IMAGE_ID": ID_A,
            "FAKE_CONFIG_DIR": str(config),
        }
    )
    first = H.run_update(
        world, **env, FAKE_BUILD_IMAGE_ID=ID_A, FAKE_UP_IMAGE_ID=ID_A
    )
    assert first.returncode == 0, first.stderr
    H.push(world, "two\n", "two")
    second = H.run_update(
        world,
        **env,
        FAKE_BUILD_IMAGE_ID=ID_B,
        FAKE_UP_IMAGE_ID=ID_B,
        FAKE_UP_FAIL_TIMES="1",
    )
    assert second.returncode == 1, second.stderr
    assert "rollback succeeded" in second.stderr, second.stderr
    assert _up_images(world)[-1] == ID_A, _up_images(world)
    assert "UNEXPECTED-PULL" not in _policies(policy), _policies(policy)


def test_round35_a_mismatched_rollback_is_reported_as_failed(tmp_path):
    """A recreate that starts another image is a failed rollback, not success."""
    world, policy = _policy_world(tmp_path, BASE_COMPOSE)
    config = _live_config(tmp_path)
    env = _image_env(
        policy,
        FAKE_IMAGE_ID="",
        FAKE_CONFIG_DIR=str(config),
    )
    assert H.run_update(
        world, **env, FAKE_CONTAINER_ID="", FAKE_DIGEST=DIGEST_A,
        REGISTRY_LATEST=DIGEST_A
    ).returncode == 0
    _write_running(world, ID_A)
    result = H.run_update(
        world,
        **env,
        FAKE_CONTAINER_ID="container123",
        # The rollback `up` succeeds but leaves B running: the post-rollback
        # identity check must catch it.
        FAKE_UP_IMAGE_ID=ID_B,
        FAKE_DIGEST=DIGEST_B,
        REGISTRY_LATEST=DIGEST_B,
        FAKE_UP_FAIL_TIMES="1",
    )
    assert result.returncode == 1, result.stderr
    assert "rolled back to" not in result.stderr, result.stderr
    assert "not running the captured rollback image" in result.stderr, result.stderr
    assert H.tag_state(world, IMAGE) == ID_A


def test_round35_explicit_pull_overrides_a_never_policy(tmp_path):
    """N1: `pull_policy: never` must not silently disable image mode."""
    world, policy = _policy_world(tmp_path, POLICY_NEVER)
    env = _image_env(
        policy,
        FAKE_CONTAINER_ID="",
        FAKE_IMAGE_ID="",
        FAKE_CONTAINER_IMAGE="",
    )
    result = H.run_update(
        world, **env, FAKE_DIGEST=DIGEST_A, REGISTRY_LATEST=DIGEST_A
    )
    assert result.returncode == 0, result.stderr
    assert H.marker(world).read_text().strip() == DIGEST_A
    log = _policies(policy)
    assert "pull --policy always" in log or "pull --policy=always" in log, log
    assert "Skipped" not in log, log


def test_round35_every_up_disables_the_service_pull_policy(tmp_path):
    """The harness sees `--pull never` on the success and preflight commands."""
    world, policy = _policy_world(tmp_path, BASE_COMPOSE)
    config = _live_config(tmp_path)
    _write_running(world, ID_A)
    env = _image_env(
        policy,
        FAKE_CONTAINER_ID="container123",
        FAKE_UP_IMAGE_ID=ID_A,
        FAKE_CONFIG_DIR=str(config),
    )
    assert H.run_update(
        world, **env, FAKE_DIGEST=DIGEST_A, REGISTRY_LATEST=DIGEST_A
    ).returncode == 0
    ups = [c for c in H.calls(world) if " up " in f" {c} "]
    assert ups, H.calls(world)
    for call in ups:
        assert "--pull never" in call, call
    pulls = [c for c in H.calls(world) if " pull " in f" {c} "]
    assert pulls and all("--policy always" in c for c in pulls), pulls
    log = _policies(policy)
    assert "POLICY run pinned never" in log, log


# --- S6-R35-2: snapshot completion includes the live mode -------------------


def _snapshot_identity(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (path / "identity").read_text().splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values


def _write_snapshot(path: Path, mode: int, fields: dict[str, str]) -> None:
    path.mkdir(mode=0o700)
    (path / "app.yaml").write_text("app: {}\n")
    (path / "models.yaml").write_text("providers: []\n")
    for name in ("app.yaml", "models.yaml"):
        (path / name).chmod(0o644)
    (path / "identity").write_text(
        "".join(f"{key}={value}\n" for key, value in fields.items())
    )
    (path / "identity").chmod(0o600)
    path.chmod(mode)


def _build_env(config: Path, **overrides) -> dict:
    env = {
        "MW_MODE": "build",
        "MW_BRANCH": "main",
        "FAKE_CONFIG_DIR": str(config),
        "FAKE_CONTAINER_ID": "container123",
        "FAKE_CONTAINER_IMAGE": "testproj-modelwatcher",
        "FAKE_CONTAINER_IMAGE_ID": ID_A,
        "FAKE_BUILD_IMAGE_ID": ID_A,
        "FAKE_UP_IMAGE_ID": ID_A,
    }
    env.update(overrides)
    return env


def _capture_snapshot(
    tmp_path: Path, mode: int = 0o755
) -> tuple[dict, Path, subprocess.CompletedProcess]:
    world = H.make_world(tmp_path)
    config = _live_config(tmp_path, mode=mode)
    _write_running(world, ID_A)
    result = H.run_update(world, **_build_env(config))
    assert result.returncode == 0, result.stderr
    return world, config, result


def _snapshot_dir(world) -> Path:
    return Path(str(H.marker(world)) + ".config")


def _recovery_tick(world, config: Path):
    """Run one tick whose marker already names HEAD, so only recovery changes."""
    return H.run_update(world, **_build_env(config))


def _kill_wrapper(world, name: str, condition: str) -> str:
    real_chmod = shutil.which("chmod") or "/bin/chmod"
    bindir = world["tmp"] / name
    bindir.mkdir()
    stub = bindir / "chmod"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'"{real_chmod}" "$@" || exit $?\n'
        'target=${!#}\n'
        f'case "$target" in\n{condition}\nesac\n'
        "exit 0\n"
    )
    stub.chmod(0o755)
    return f"{bindir}:{world['env']['PATH']}"


def _killed_first_capture(tmp_path, condition: str) -> tuple[dict, Path, list[Path]]:
    world = H.make_world(tmp_path)
    config = _live_config(tmp_path)
    _write_running(world, ID_A)
    path = _kill_wrapper(world, "chmod-kill-bin", condition)
    env = {
        "PATH": path,
        "FAKE_CONFIG_DIR": str(config),
        "FAKE_CONTAINER_ID": "container123",
        "FAKE_CONTAINER_IMAGE_ID": ID_A,
        "FAKE_BUILD_IMAGE_ID": ID_A,
        "FAKE_UP_IMAGE_ID": ID_A,
    }
    first = H.run_update(world, **env)
    assert first.returncode == -9, first.stderr
    snapshot = _snapshot_dir(world)
    assert not snapshot.exists()
    tmps = list(snapshot.parent.glob(snapshot.name + ".tmp.*"))
    assert len(tmps) == 1, tmps
    return world, snapshot, tmps


def test_round35_readonly_config_captures_a_readonly_snapshot(tmp_path):
    """A 0555 live config is legal and must still receive a completed snapshot.

    The identity has to be written while staging is owner-writable; applying
    the final directory mode before that write denies it for a non-root updater.
    """
    world, config, result = _capture_snapshot(tmp_path, mode=0o555)
    snapshot = _snapshot_dir(world)
    assert stat.S_IMODE(config.stat().st_mode) == 0o555
    assert snapshot.is_dir(), "the read-only live config lost its last-good snapshot"
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o555
    assert (snapshot / "identity").is_file()
    values = _snapshot_identity(snapshot)
    assert values["image_id"] == ID_A
    assert values["dir_mode"] == "0555"
    if os.geteuid() != 0:
        # Only a non-root updater can be denied the identity write; root can
        # create it regardless of the directory mode.
        assert "cannot record the image identity" not in result.stderr, result.stderr
        assert "Permission denied" not in result.stderr, result.stderr
    aside = snapshot.with_name(snapshot.name + ".old.99999")
    snapshot.rename(aside)
    second = _recovery_tick(world, config)
    assert second.returncode == 0, second.stderr
    assert "recovered the last-good config snapshot" in second.stdout, second.stdout
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o555
    assert _snapshot_identity(snapshot)["dir_mode"] == "0555"


def test_round35_sigkill_before_the_final_chmod_is_discarded(tmp_path):
    """An identity at 0700 that records 0755 is an interrupted capture."""
    world, snapshot, tmps = _killed_first_capture(
        tmp_path,
        '  *".config.tmp."*/identity) kill -KILL "$PPID" ;;',
    )
    staged = tmps[0]
    assert (staged / "identity").is_file()
    assert stat.S_IMODE(staged.stat().st_mode) == 0o700
    assert _snapshot_identity(staged)["dir_mode"] == "0755"
    second = _recovery_tick(world, tmp_path / "live-config")
    assert second.returncode == 0, second.stderr
    assert "recovered the last-good config snapshot" not in second.stdout, second.stdout
    assert not snapshot.exists(), "a mismatching staging directory was adopted"
    assert list(snapshot.parent.glob(snapshot.name + ".tmp.*")) == []


def test_round35_sigkill_at_the_final_chmod_adopts_the_completed_snapshot(tmp_path):
    """The identity is written first; the final chmod then completes it."""
    world, snapshot, tmps = _killed_first_capture(
        tmp_path,
        '  *".config.tmp."*) [ "${1:-}" = 0755 ] && kill -KILL "$PPID" ;;',
    )
    staged = tmps[0]
    assert (staged / "identity").is_file()
    assert stat.S_IMODE(staged.stat().st_mode) == 0o755
    assert _snapshot_identity(staged)["dir_mode"] == "0755"
    second = _recovery_tick(world, tmp_path / "live-config")
    assert second.returncode == 0, second.stderr
    assert "recovered the last-good config snapshot" in second.stdout, second.stdout
    assert snapshot.is_dir()
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o755


def test_round35_interrupted_capture_is_not_adopted_over_the_aside(tmp_path):
    """A 0700 staging directory that records 0755 is removed, never installed."""
    world, config, _ = _capture_snapshot(tmp_path)
    snapshot = _snapshot_dir(world)
    aside = snapshot.with_name(snapshot.name + ".old.99999")
    snapshot.rename(aside)
    staged = snapshot.with_name(snapshot.name + ".tmp.interrupted")
    _write_snapshot(
        staged,
        0o700,
        {
            "image_id": ID_A,
            "deployed": "a" * 40,
            "captured_at": "2026-12-06T00:00:00Z",
            "dir_mode": "0755",
        },
    )
    second = _recovery_tick(world, config)
    assert second.returncode == 0, second.stderr
    assert "recovered the last-good config snapshot" in second.stdout, second.stdout
    assert snapshot.is_dir(), "the valid aside snapshot was lost"
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o755
    assert (snapshot / "app.yaml").is_file()
    assert _snapshot_identity(snapshot)["image_id"] == ID_A
    assert not staged.exists(), "the interrupted staging directory was not removed"
    assert not aside.exists()


def test_round35_completed_staging_directory_is_adopted(tmp_path):
    """A matching recorded mode is a complete staging directory (control)."""
    world = H.make_world(tmp_path)
    config = _live_config(tmp_path)
    H.marker(world).write_text(H.head(world))
    snapshot = _snapshot_dir(world)
    staged = snapshot.with_name(snapshot.name + ".tmp.complete")
    _write_snapshot(
        staged,
        0o755,
        {
            "image_id": ID_A,
            "deployed": "a" * 40,
            "captured_at": "2026-12-06T00:00:00Z",
            "dir_mode": "0755",
        },
    )
    second = _recovery_tick(world, config)
    assert second.returncode == 0, second.stderr
    assert "recovered the last-good config snapshot" in second.stdout, second.stdout
    assert snapshot.is_dir()
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o755
    assert not staged.exists()


def test_round35_legacy_staging_identity_without_dir_mode_is_not_adopted(tmp_path):
    """A pre-v1.2.11 identity has no completion mode and is not adoptable."""
    world = H.make_world(tmp_path)
    config = _live_config(tmp_path)
    H.marker(world).write_text(H.head(world))
    snapshot = _snapshot_dir(world)
    staged = snapshot.with_name(snapshot.name + ".tmp.legacy")
    _write_snapshot(
        staged,
        0o755,
        {
            "image_id": ID_A,
            "deployed": "a" * 40,
            "captured_at": "2026-12-06T00:00:00Z",
        },
    )
    second = _recovery_tick(world, config)
    assert second.returncode == 0, second.stderr
    assert "recovered the last-good config snapshot" not in second.stdout, second.stdout
    assert not snapshot.exists(), "a legacy staging directory was adopted"
    assert not staged.exists(), "the legacy staging directory was not removed"


def test_round35_private_config_captures_and_recovers_at_0700(tmp_path):
    """A private live config keeps 0700 for capture and recovery."""
    world, config, _ = _capture_snapshot(tmp_path, mode=0o700)
    snapshot = _snapshot_dir(world)
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
    assert _snapshot_identity(snapshot)["dir_mode"] == "0700"
    aside = snapshot.with_name(snapshot.name + ".old.99999")
    snapshot.rename(aside)
    second = _recovery_tick(world, config)
    assert second.returncode == 0, second.stderr
    assert "recovered the last-good config snapshot" in second.stdout, second.stdout
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
    assert _snapshot_identity(snapshot)["dir_mode"] == "0700"
    assert not aside.exists()


# --- S6-R35-5/10: doc wording and the registered git temp ------------------


def test_round35_deployment_doc_does_not_claim_no_tagging():
    text = " ".join((ROOT / "docs" / "DEPLOYMENT.md").read_text().split())
    assert "v2.24" in text
    assert "before anything is stopped, tagged, or started" not in text
    assert "before anything is stopped or started" in text
    assert "the previous image's tag is restored, never the refused candidate" in text


def test_round35_sigterm_during_git_fetch_leaves_no_credential_temp(tmp_path):
    world = H.make_world(tmp_path)
    bindir = Path(world["env"]["PATH"].split(":")[0])
    wrap = tmp_path / "git-bin"
    wrap.mkdir()
    (wrap / "git").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "fetch" ] && [ "${KILL_FETCH:-0}" = 1 ]; then\n'
        "  printf 'fatal: unable to access %s: 403\\n' \"$SECRET_URL\" >&2\n"
        '  kill -TERM "$UPDATER_PID"\n'
        "  exit 128\n"
        "fi\n"
        'exec "$REAL_GIT" "$@"\n'
    )
    (wrap / "git").chmod(0o755)
    git_tmp = tmp_path / "git-tmp"
    git_tmp.mkdir(mode=0o700)
    env = H.env(
        world,
        PATH=f"{wrap}:{world['env']['PATH']}",
        REAL_GIT=str(bindir / "git"),
        KILL_FETCH="1",
        SECRET_URL="https://deploy:TOKEN-SECRET@git.example/repo.git/",
        TMPDIR=str(git_tmp),
        MW_MODE="build",
        MW_BRANCH="main",
    )
    process = subprocess.Popen(
        [
            "bash",
            "-c",
            'UPDATER_PID=$$; export UPDATER_PID; exec bash "$1"',
            "launch",
            str(UPDATE),
        ],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    process.communicate(timeout=60)
    leftovers = list(git_tmp.glob("modelwatcher-git.*"))
    assert process.returncode == 143, (process.returncode, leftovers)
    assert not leftovers, leftovers
    for path in git_tmp.rglob("*"):
        if path.is_file():
            assert "TOKEN-SECRET" not in path.read_text(errors="ignore"), path
