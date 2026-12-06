"""The last-good config snapshot is bound to the running image id.

A snapshot is usable only for a rollback to the exact image whose documents it
holds. These tests drive the shipped fake deploy world: deploy A, fail B's
post-deploy capture, and prove that a later failed C either refuses before the
stop (stale snapshot) or rolls back with the fresh snapshot (control). Every
capture-failure trigger leaves a marker/snapshot pair a later rollback can trust
or refuses while the service is still up.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest
from _deploy_harness import (
    calls,
    ilog,
    marker,
    popen_update,
    run_update,
)

IMAGE = "ghcr.io/llm-4-people/modelwatcher:latest"
DIGEST_A = f"{IMAGE}@sha256:aaa"
DIGEST_B = f"{IMAGE}@sha256:bbb"
DIGEST_C = f"{IMAGE}@sha256:ccc"


@pytest.fixture()
def world(tmp_path: Path):
    from _deploy_harness import make_world

    return make_world(tmp_path)


def _image(**overrides) -> dict:
    base = {
        "MW_MODE": "image", "MW_BRANCH": "-",
        "FAKE_IMAGES": IMAGE, "FAKE_CONTAINER_IMAGE": IMAGE,
    }
    base.update(overrides)
    return base


def _first_image_deploy(world, digest: str = DIGEST_A, **overrides) -> str:
    args = {
        "FAKE_DIGEST": digest, "FAKE_IMAGES": digest,
        "FAKE_CONTAINER_IMAGE": digest, "FAKE_IMAGE_ID": "", "FAKE_CONTAINER_ID": "",
    }
    args.update(overrides)
    result = run_update(world, **_image(**args))
    assert result.returncode == 0, result.stderr
    return marker(world).read_text().strip()


OLD_APP = "notifications:\n  push:\n    max_per_client: 3\n"
NEW_APP = OLD_APP + "    max_per_source: 3\n"


def _live_config(world, app: str = OLD_APP) -> Path:
    path = world["tmp"] / "config-live"
    path.mkdir(exist_ok=True)
    (path / "app.yaml").write_text(app)
    (path / "models.yaml").write_text("providers: []\n")
    return path


def _snapshot_dir(world) -> Path:
    return Path(world["env"]["MW_STATE_FILE"] + ".config")


def _docker_refusing_image_without_snapshot(world, image: str) -> str:
    """Fail ``image``'s preflight only when it runs without the config snapshot."""
    bindir = world["tmp"] / "snapshot-refusal-bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "docker"
    if not stub.exists():
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'previous=""\n'
            'image=""\n'
            'snapshot=0\n'
            'for argument in "$@"; do\n'
            '  if [ "$previous" = "-f" ] && [ -f "$argument" ]; then\n'
            "    image=\"$(sed -n 's/^[[:space:]]*image:[[:space:]]*//p' \"$argument\" | tail -n1)\"\n"
            '  fi\n'
            '  case "$argument" in\n'
            '    MW_APP_YAML=/opt/modelwatcher-config-snapshot/app.yaml) snapshot=1 ;;\n'
            '  esac\n'
            '  previous=$argument\n'
            'done\n'
            f'[ "$image" = {shlex.quote(image)} ] && [ "$snapshot" = 0 ] && export FAKE_CONFIG_CHECK=invalid\n'
            f'exec {shlex.quote(str(world["tmp"] / "bin" / "docker"))} "$@"\n'
        )
        stub.chmod(0o755)
    return f"{bindir}:{world['env']['PATH']}"


def _wait_for_file(path: Path, label: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    pytest.fail(f"timed out waiting for {label}: {path}")


def _sigterm_update(proc: subprocess.Popen) -> tuple[str, str]:
    assert proc.poll() is None, "the update exited before the signal"
    os.killpg(proc.pid, signal.SIGTERM)
    return proc.communicate(timeout=20)


def _reap_update(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()


# --- S6-1: the snapshot is bound to the running image id ---------------------

A_IMAGE_ID = "sha256:" + "a" * 64
B_IMAGE_ID = "sha256:" + "b" * 64
C_IMAGE_ID = "sha256:" + "c" * 64


def _snapshot_identity(world) -> dict[str, str]:
    path = _snapshot_dir(world) / "identity"
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values


def _deploy_a_with_snapshot(world) -> Path:
    """Deploy A and leave a snapshot bound to A's running image id."""
    config_dir = _live_config(world)
    _first_image_deploy(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_ID="container-a", FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=A_IMAGE_ID,
        FAKE_IMAGE_ID="",
    )
    snapshot = _snapshot_dir(world)
    assert (snapshot / "app.yaml").read_text() == OLD_APP
    assert _snapshot_identity(world)["image_id"] == A_IMAGE_ID
    return config_dir


def _capture_failure_path(world, trigger: str) -> dict:
    """Environment overrides that make B's post-deploy capture fail."""
    base = {
        "FAKE_CONTAINER_ID": "container-b",
        "FAKE_CONTAINER_IMAGE": DIGEST_A,
        "FAKE_CONTAINER_IMAGE_ID": B_IMAGE_ID,
        "FAKE_IMAGE_ID": A_IMAGE_ID,
        "FAKE_UP_IMAGE_ID": B_IMAGE_ID,
    }
    if trigger == "no-mount":
        return {**base, "FAKE_CONFIG_DIR": ""}
    if trigger == "no-container":
        return {**base, "FAKE_CONTAINER_ID": "", "FAKE_CONFIG_DIR": ""}
    if trigger == "enospc":
        bindir = world["tmp"] / "enospc-bin"
        bindir.mkdir(exist_ok=True)
        stub = bindir / "cp"
        if not stub.exists():
            stub.write_text(
                "#!/usr/bin/env bash\n"
                "printf 'cp: error writing %s: No space left on device\\n' \"${!#}\" >&2\n"
                "exit 1\n"
            )
            stub.chmod(0o755)
        return {**base, "PATH": f"{bindir}:{world['env']['PATH']}"}
    if trigger == "read-only":
        bindir = world["tmp"] / "readonly-bin"
        bindir.mkdir(exist_ok=True)
        stub = bindir / "mktemp"
        if not stub.exists():
            # Fail the snapshot's own temporary directory exactly like a
            # read-only parent or an exhausted filesystem; every other mktemp
            # (marker, preflight override, git scrub file) still works.
            stub.write_text(
                "#!/usr/bin/env bash\n"
                "for argument in \"$@\"; do\n"
                '  case "$argument" in\n'
                "    *.config.tmp.*) printf 'mktemp: failed to create directory: Permission denied\\n' >&2; exit 1 ;;\n"
                "  esac\n"
                "done\n"
                f"exec {shlex.quote(shutil.which('mktemp') or '/usr/bin/mktemp')} \"$@\"\n"
            )
            stub.chmod(0o755)
        return {**base, "PATH": f"{bindir}:{world['env']['PATH']}"}
    if trigger == "chown-eperm":
        bindir = world["tmp"] / "chown-eperm-bin"
        bindir.mkdir(exist_ok=True)
        stat_stub = bindir / "stat"
        if not stat_stub.exists():
            stat_stub.write_text(
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                "  *%u:%g*)\n"
                "    case \"${!#}\" in\n"
                "      *config-live*)\n"
                "        # The live documents belong to another account; the non-root\n"
                "        # updater's chown cannot reproduce that ownership.\n"
                "        printf '0:0\\n'; exit 0 ;;\n"
                "    esac ;;\n"
                "esac\n"
                f"exec {shlex.quote(shutil.which('stat') or '/usr/bin/stat')} \"$@\"\n"
            )
            stat_stub.chmod(0o755)
        chown_stub = bindir / "chown"
        if not chown_stub.exists():
            chown_stub.write_text(
                "#!/usr/bin/env bash\n"
                "printf 'chown: changing ownership: Operation not permitted\\n' >&2\n"
                "exit 1\n"
            )
            chown_stub.chmod(0o755)
        return {**base, "PATH": f"{bindir}:{world['env']['PATH']}"}
    raise AssertionError(f"unknown capture-failure trigger: {trigger}")


def _deploy_b_with_failed_capture(world) -> None:
    """Deploy B successfully, but make its post-deploy capture fail (no mount)."""
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
            FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_CONTAINER_IMAGE_ID=B_IMAGE_ID, FAKE_IMAGE_ID=A_IMAGE_ID,
            FAKE_CONFIG_DIR="",
            FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        ),
    )
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_B
    assert "WARNING: the last-good config snapshot was not updated" in result.stderr


def _assert_c_refuses_before_stop(world) -> None:
    before = len(calls(world))
    deployed = marker(world).read_text().strip()
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_C, FAKE_IMAGES=DIGEST_C,
            FAKE_CONTAINER_ID="container-c", FAKE_CONTAINER_IMAGE=DIGEST_B,
            FAKE_CONTAINER_IMAGE_ID=C_IMAGE_ID, FAKE_IMAGE_ID=B_IMAGE_ID,
            FAKE_UP_FAIL_TIMES="1",
            PATH=_docker_refusing_image_without_snapshot(world, B_IMAGE_ID),
        ),
    )
    assert result.returncode == 1, result.stderr
    assert "no last-good config snapshot exists" in result.stderr
    assert "cannot load the current document" in result.stderr
    calls_ = calls(world)[before:]
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in calls_), calls_
    assert marker(world).read_text().strip() == deployed


def test_stale_snapshot_never_authorises_a_rollback_after_a_failed_capture(world):
    """A's document is never "last-good" for B: C refuses while the service is up."""
    _deploy_a_with_snapshot(world)
    _deploy_b_with_failed_capture(world)
    _assert_c_refuses_before_stop(world)


@pytest.mark.parametrize(
    "trigger", ["no-mount", "no-container", "enospc", "read-only", "chown-eperm"]
)
def test_every_capture_failure_invalidates_the_old_snapshot(world, trigger):
    """A failed capture leaves no document that a later rollback can misuse."""
    config_dir = _deploy_a_with_snapshot(world)
    overrides = _capture_failure_path(world, trigger)
    args = _image(FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B)
    args.update(overrides)
    args.setdefault("FAKE_CONFIG_DIR", str(config_dir))
    result = run_update(world, **args)
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_B
    snapshot = _snapshot_dir(world)
    # Either the old document is gone (identity-only or removed) or it can only
    # be used for A, never for B. A document labelled with B's identity would
    # mean the capture was advertised as successful after it failed.
    if (snapshot / "app.yaml").exists():
        assert _snapshot_identity(world)["image_id"] != B_IMAGE_ID, trigger
    _assert_c_refuses_before_stop(world)


def test_sigterm_between_the_marker_and_the_snapshot_never_leaves_a_trusted_document(world):
    """A real SIGTERM in the capture window leaves the old snapshot bound to A."""
    config_dir = _deploy_a_with_snapshot(world)
    started = world["tmp"] / "snapshot.started"
    proc = popen_update(
        world, new_session=True,
        MW_MODE="image", MW_BRANCH="-",
        FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONTAINER_IMAGE_ID=B_IMAGE_ID, FAKE_IMAGE_ID=A_IMAGE_ID,
        FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        FAKE_SNAPSHOT_STARTED=str(started), FAKE_SNAPSHOT_SLEEP="5",
        FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
    )
    try:
        _wait_for_file(started, "the snapshot capture")
        stdout, stderr = _sigterm_update(proc)
        assert proc.returncode == 143, (stdout, stderr)
        assert marker(world).read_text().strip() == DIGEST_B
        snapshot = _snapshot_dir(world)
        assert (snapshot / "app.yaml").read_text() == OLD_APP
        assert _snapshot_identity(world)["image_id"] == A_IMAGE_ID
    finally:
        _reap_update(proc)
    _assert_c_refuses_before_stop(world)


def test_sigterm_between_snapshot_renames_keeps_the_last_good_snapshot(world):
    """A signal after the aside move restores the snapshot, with no .old orphan."""
    config_dir = _deploy_a_with_snapshot(world)
    snapshot = _snapshot_dir(world)
    after = world["tmp"] / "after-old"
    bindir = world["tmp"] / "mv-window-bin"
    bindir.mkdir()
    stub = bindir / "mv"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'exec_real={shlex.quote(shutil.which("mv") or "/bin/mv")}\n'
        '"$exec_real" "$@"; rc=$?\n'
        # Park only on the aside-out move: the cleanup's restore move also
        # contains `.old.` and must finish so the trap can put the snapshot back.
        'case "$*" in *".old."*)\n'
        '  if [ ! -e "${FAKE_MV_AFTER_OLD:?}" ]; then\n'
        '    : > "${FAKE_MV_AFTER_OLD}"\n'
        '    exec sleep "${FAKE_MV_SLEEP:-10}"\n'
        '  fi\n'
        '  ;;\n'
        'esac\n'
        'exit "$rc"\n'
    )
    stub.chmod(0o755)
    proc = popen_update(
        world, new_session=True,
        **_image(
            FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
            FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_CONTAINER_IMAGE_ID=B_IMAGE_ID, FAKE_IMAGE_ID=A_IMAGE_ID,
            FAKE_UP_IMAGE_ID=B_IMAGE_ID, FAKE_CONFIG_DIR=str(config_dir),
            FAKE_MV_AFTER_OLD=str(after), FAKE_MV_SLEEP="30",
            PATH=f"{bindir}:{world['env']['PATH']}",
        ),
    )
    try:
        _wait_for_file(after, "the snapshot aside move")
        _stdout, stderr = _sigterm_update(proc)
        assert proc.returncode == 143, stderr
    finally:
        _reap_update(proc)

    assert (snapshot / "app.yaml").read_text() == OLD_APP
    assert _snapshot_identity(world)["image_id"] == A_IMAGE_ID
    leftovers = sorted(
        path.name for path in snapshot.parent.glob(snapshot.name + ".old.*")
    )
    assert leftovers == [], f"SIGTERM left a credential-bearing aside: {leftovers}"


def test_a_sigkill_aside_is_recovered_on_the_next_tick(world):
    """An orphaned aside from SIGKILL is restored before the fast path exits."""
    config_dir = _deploy_a_with_snapshot(world)
    snapshot = _snapshot_dir(world)
    orphan = Path(str(snapshot) + ".old.999999")
    snapshot.rename(orphan)

    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
            FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID,
            FAKE_UP_IMAGE_ID=A_IMAGE_ID, FAKE_CONFIG_DIR=str(config_dir),
        ),
    )
    assert result.returncode == 0, result.stderr
    assert "recovered the last-good config snapshot" in result.stdout
    assert (snapshot / "app.yaml").read_text() == OLD_APP
    assert _snapshot_identity(world)["image_id"] == A_IMAGE_ID
    assert list(snapshot.parent.glob(snapshot.name + ".old.*")) == []


def test_an_invalid_or_symlinked_aside_is_never_installed_as_last_good(world):
    """Only a real directory with both documents is recovered; the rest is removed."""
    config_dir = _deploy_a_with_snapshot(world)
    snapshot = _snapshot_dir(world)
    incomplete = Path(str(snapshot) + ".old.1")
    snapshot.rename(incomplete)
    (incomplete / "models.yaml").unlink()

    decoy = world["tmp"] / "decoy-snapshot"
    decoy.mkdir()
    (decoy / "app.yaml").write_text(OLD_APP)
    (decoy / "models.yaml").write_text("providers: []\n")
    linked = Path(str(snapshot) + ".old.2")
    linked.symlink_to(decoy, target_is_directory=True)

    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_A, FAKE_IMAGES=DIGEST_A,
            FAKE_CONTAINER_IMAGE=DIGEST_A, FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID,
            FAKE_UP_IMAGE_ID=A_IMAGE_ID, FAKE_CONFIG_DIR=str(config_dir),
        ),
    )
    assert result.returncode == 0, result.stderr
    assert not snapshot.exists(), "an invalid aside was installed as last-good"
    assert not incomplete.exists()
    assert not linked.exists(), "the symlink itself must be removed"
    assert decoy.exists(), "removing the symlink must not remove its target"


def test_a_successful_replacement_leaves_no_aside_copy(world):
    """The normal two-rename path removes the aside after installing the new one."""
    config_dir = _deploy_a_with_snapshot(world)
    snapshot = _snapshot_dir(world)
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
            FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_B,
            FAKE_CONTAINER_IMAGE_ID=B_IMAGE_ID, FAKE_IMAGE_ID=A_IMAGE_ID,
            FAKE_UP_IMAGE_ID=B_IMAGE_ID, FAKE_CONFIG_DIR=str(config_dir),
        ),
    )
    assert result.returncode == 0, result.stderr
    assert _snapshot_identity(world)["image_id"] == B_IMAGE_ID
    assert list(snapshot.parent.glob(snapshot.name + ".old.*")) == []


def test_a_fresh_snapshot_still_rolls_the_same_failure_back(world):
    """Control: when B's capture succeeds, C's failed start rolls back to B."""
    _deploy_a_with_snapshot(world)
    config_b = world["tmp"] / "config-b"
    config_b.mkdir(exist_ok=True)
    (config_b / "app.yaml").write_text(NEW_APP)
    (config_b / "models.yaml").write_text("providers: []\n")
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
            FAKE_CONFIG_DIR=str(config_b),
            FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_CONTAINER_IMAGE_ID=B_IMAGE_ID, FAKE_IMAGE_ID=A_IMAGE_ID,
            FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        ),
    )
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_B
    assert _snapshot_identity(world)["image_id"] == B_IMAGE_ID
    assert (_snapshot_dir(world) / "app.yaml").read_text() == NEW_APP

    before = len(calls(world))
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_C, FAKE_IMAGES=DIGEST_C,
            FAKE_CONTAINER_ID="container-c", FAKE_CONTAINER_IMAGE=DIGEST_B,
            FAKE_CONTAINER_IMAGE_ID=C_IMAGE_ID, FAKE_IMAGE_ID=B_IMAGE_ID,
            FAKE_UP_FAIL_TIMES="1",
            PATH=_docker_refusing_image_without_snapshot(world, B_IMAGE_ID),
        ),
    )
    assert result.returncode == 1
    assert "start failed" in result.stderr
    assert "using the last-good config snapshot" in result.stderr
    assert "rolled back to" in result.stderr
    calls_ = calls(world)[before:]
    assert sum(1 for c in calls_ if " up " in f" {c} ") == 2, calls_
    assert marker(world).read_text().strip() == DIGEST_B


def test_an_unbound_snapshot_is_adopted_when_the_rollback_target_loads_it(world):
    """The first tick after an updater upgrade must not be needlessly refused."""
    _deploy_a_with_snapshot(world)
    (_snapshot_dir(world) / "identity").unlink()
    config_b = world["tmp"] / "config-b"
    config_b.mkdir(exist_ok=True)
    (config_b / "app.yaml").write_text(NEW_APP)
    (config_b / "models.yaml").write_text("providers: []\n")
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
            FAKE_CONFIG_DIR=str(config_b),
            FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_CONTAINER_IMAGE_ID=B_IMAGE_ID, FAKE_IMAGE_ID=A_IMAGE_ID,
            FAKE_UP_IMAGE_ID=B_IMAGE_ID,
        ),
    )
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_B
    assert "using the unbound last-good config snapshot" in result.stdout

    before = len(calls(world))
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_C, FAKE_IMAGES=DIGEST_C,
            FAKE_CONTAINER_ID="container-c", FAKE_CONTAINER_IMAGE=DIGEST_B,
            FAKE_CONTAINER_IMAGE_ID=C_IMAGE_ID, FAKE_IMAGE_ID=B_IMAGE_ID,
            FAKE_UP_FAIL_TIMES="1",
            PATH=_docker_refusing_image_without_snapshot(world, B_IMAGE_ID),
        ),
    )
    assert result.returncode == 1
    assert "rolled back to" in result.stderr
    assert marker(world).read_text().strip() == DIGEST_B
    assert sum(1 for c in calls(world)[before:] if " up " in f" {c} ") == 2


def test_a_short_rollback_id_resolves_to_the_full_snapshot_identity(world):
    """A short id resolves to the full id bound in the snapshot, so it is used."""
    config_dir = _deploy_a_with_snapshot(world)
    short_a = "sha256:" + "a" * 12
    Path(world["env"]["FAKE_RUNNING_IMAGE_STATE"]).write_text(short_a)
    Path(world["env"]["FAKE_IMAGE_ALIASES"]).write_text(f"{short_a}={A_IMAGE_ID}\n")
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
            FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_CONTAINER_IMAGE_ID="", FAKE_IMAGE_ID="",
            FAKE_UP_IMAGE_ID=B_IMAGE_ID,
            FAKE_CONFIG_DIR=str(config_dir),
            PATH=_docker_refusing_image_without_snapshot(world, A_IMAGE_ID),
        ),
    )
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_B
    # The canonical rollback target makes the matching snapshot selected, so the
    # first-update guard never preflights the live document (which this stub
    # refuses). The update stops and starts the candidate.
    assert f"rollback target: {DIGEST_A} (image {A_IMAGE_ID}" in result.stdout
    assert any(" stop " in f" {c} " for c in calls(world))


def test_a_bare_64_hex_compose_fallback_resolves_to_the_snapshot(world):
    """Real compose images -q prints 64 bare hex; the fallback must still bind."""
    config_dir = _deploy_a_with_snapshot(world)
    bare = "a" * 64
    result = run_update(
        world,
        **_image(
            FAKE_DIGEST=DIGEST_B, FAKE_IMAGES=DIGEST_B,
            FAKE_CONTAINER_ID="container-b", FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_CONTAINER_IMAGE_ID="", FAKE_IMAGE_ID=bare,
            FAKE_CONTAINER_IMAGE_EMPTY_WHEN_STATE=A_IMAGE_ID,
            FAKE_UP_IMAGE_ID=B_IMAGE_ID,
            FAKE_CONFIG_DIR=str(config_dir),
            PATH=_docker_refusing_image_without_snapshot(world, A_IMAGE_ID),
        ),
    )
    assert result.returncode == 0, result.stderr
    assert marker(world).read_text().strip() == DIGEST_B
    assert any("images -q" in call for call in calls(world)), calls(world)
    assert f"rollback target: {DIGEST_A} (image {A_IMAGE_ID}" in result.stdout
    assert any(" stop " in f" {c} " for c in calls(world))


def test_snapshot_identity_is_private_and_names_the_running_image(world):
    _deploy_a_with_snapshot(world)
    identity = _snapshot_dir(world) / "identity"
    assert stat.S_IMODE(identity.stat().st_mode) == 0o600
    values = _snapshot_identity(world)
    assert values["image_id"] == A_IMAGE_ID
    assert values["deployed"] == DIGEST_A
    assert values["captured_at"].endswith("Z")
    assert values["dir_mode"] == f"{stat.S_IMODE(_snapshot_dir(world).stat().st_mode):04o}"


def test_snapshot_identity_is_chowned_to_the_snapshot_directory_owner(world):
    """A root-run capture must leave the binding readable by a later non-root tick.

    The identity is written as 0600 by whoever ran the capture; the snapshot
    directory already carries the live config owner. Without an explicit
    `chown --reference=<snapshot dir>`, a root-run capture leaves a root-owned
    binding the scheduled user cannot read, and the next tick loses the safe
    rollback target. The stat stub models that root-owned identity; the chown
    spy records the reference the fix must issue.
    """
    bindir = world["tmp"] / "identity-owner-bin"
    bindir.mkdir()
    stat_stub = bindir / "stat"
    stat_stub.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        "  *%u:%g*)\n"
        '    case "${!#}" in\n'
        "      */identity) printf '0:0\\n'; exit 0 ;;\n"
        "    esac ;;\n"
        "esac\n"
        f"exec {shlex.quote(shutil.which('stat') or '/usr/bin/stat')} \"$@\"\n"
    )
    stat_stub.chmod(0o755)
    config_dir = _live_config(world)
    _first_image_deploy(
        world, FAKE_CONFIG_DIR=str(config_dir),
        FAKE_CONTAINER_ID="container-a", FAKE_CONTAINER_IMAGE=DIGEST_A,
        FAKE_CONTAINER_IMAGE_ID=A_IMAGE_ID, FAKE_UP_IMAGE_ID=A_IMAGE_ID,
        FAKE_IMAGE_ID="", PATH=f"{bindir}:{world['env']['PATH']}",
    )

    snapshot = _snapshot_dir(world)
    identity = snapshot / "identity"
    assert stat.S_IMODE(identity.stat().st_mode) == 0o600
    chown_log = ilog(world, "chown.log")
    assert len(chown_log) == 1, chown_log
    reference, _, target = chown_log[0].partition(" ")
    assert reference.startswith("--reference="), chown_log
    staging = Path(reference.removeprefix("--reference="))
    # The identity is chowned before the atomic rename, against the staging
    # directory that becomes the snapshot; that is why the reference is a
    # `.tmp.` path rather than the visible name.
    assert staging.name.startswith(snapshot.name + ".tmp."), chown_log
    assert target == str(staging / "identity"), chown_log
    assert identity.stat().st_uid == snapshot.stat().st_uid
    # The reference owner is the one the snapshot directory carries, so the
    # scheduled user that can read the directory can read the binding too.
    assert os.access(identity, os.R_OK)
