"""Regression prevention for the round-34 S6 deploy/release findings.

Each case reproduces a confirmed v1.2.9 defect at the owner the fix changes:

* S6-R34-1: a trappable signal at pull/build completion must restore the
  previous compose reference.
* S6-R34-2: an unreadable post-pull image identity must not be reported as
  "no RepoDigests" and must restore under the captured-previous-image owner.
* S6-R34-3: startup recovery must remove an untrappable SIGKILL staging copy
  (`.tmp.*`), adopting only a complete identity-bearing directory when the
  live snapshot is absent.
* S6-R34-4: the derived first-row offset, not only the requested months span,
  must be bounded before the database/schema exists.
* S6-R34-5: the container-derived model bound must refuse an oversized fleet
  before the O(models) document is materialised.
* S6-R34-6: the deployment doc must describe the build-refusal restore.
* S6-R34-N1: a signal during the installer's atomic unit write must not leave
  a mode-0644 health-URL temp, and install/--uninstall must remove a SIGKILL
  stray.

All updater/installer cases use the tree's fake Docker/compose/git/systemd
harness; no real daemon, systemd, crontab, service, tag, or remote is touched.
"""
from __future__ import annotations

import os
import re
import resource
import shutil
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from _deploy_harness import (
    ROOT,
    calls,
    env,
    install,
    make_world,
    push,
    run_update,
    tag_state,
)

IMAGE = "ghcr.io/llm-4-people/modelwatcher:latest"
DIGEST_A = f"{IMAGE}@sha256:aaa"
DIGEST_B = f"{IMAGE}@sha256:bbb"
REF = "testproj-modelwatcher"
A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
SCALE = ROOT / "scripts" / "util" / "scale_test_db.py"
PY = sys.executable

# The wrapper must not exit before bash observes the signal. A caught signal is
# consumed by bash's handler as soon as the target is runnable, so polling its
# pending mask alone would miss it even though the trap is still deferred until
# the child exits. Freeze the target with SIGSTOP first; the signal then stays
# in ShdPnd (the mask is observable), and SIGCONT resumes the same deferred
# trap when the wrapper exits. No sleep or retry band-aid: stopped-state and
# pending-bit polls are bounded and a failure is explicit, never a racy rc 0.
_PENDING_WAIT = (
    "deliver_pending() {\n"
    "  local pid=$1 name=$2 bit mask line state found=0 deadline=$((SECONDS + 10))\n"
    "  case \"$name\" in TERM) bit=$((1 << 14)) ;; INT) bit=$((1 << 1)) ;; esac\n"
    "  kill -STOP \"$pid\" || { echo \"r34 signal wrapper: ERROR: cannot stop PID $pid\" >&2; return 1; }\n"
    "  while [ \"$SECONDS\" -lt \"$deadline\" ]; do\n"
    "    state=$(awk '{print $3}' \"/proc/$pid/stat\" 2>/dev/null || true)\n"
    "    case \"$state\" in T|t) break ;; esac\n"
    "  done\n"
    "  case \"$state\" in\n"
    "    T|t) ;;\n"
    "    *) echo \"r34 signal wrapper: ERROR: PID $pid did not stop\" >&2\n"
    "       kill -CONT \"$pid\" 2>/dev/null; return 1 ;;\n"
    "  esac\n"
    "  kill -\"$name\" \"$pid\" || { echo \"r34 signal wrapper: ERROR: cannot signal PID $pid\" >&2; kill -CONT \"$pid\" 2>/dev/null; return 1; }\n"
    "  while [ \"$SECONDS\" -lt \"$deadline\" ]; do\n"
    "    [ -r \"/proc/$pid/status\" ] || break\n"
    "    while IFS= read -r line; do\n"
    "      case \"$line\" in\n"
    "        SigPnd:*|ShdPnd:*)\n"
    "          mask=${line#*:}; mask=${mask//[[:space:]]/}\n"
    "          if (( (16#$mask & bit) != 0 )); then found=1; break 2; fi ;;\n"
    "      esac\n"
    "    done < \"/proc/$pid/status\"\n"
    "  done\n"
    "  kill -CONT \"$pid\" 2>/dev/null || true\n"
    "  if [ \"$found\" = 1 ]; then return 0; fi\n"
    "  echo \"r34 signal wrapper: ERROR: SIG$name never appeared in\" \\\n"
    "    \"SigPnd/ShdPnd for PID $pid (bounded wait)\" >&2\n"
    "  return 1\n"
    "}\n"
)


@pytest.fixture()
def world(tmp_path: Path):
    return make_world(tmp_path)


def _clean_env() -> dict[str, str]:
    """The subprocess environment without the runner's MW_* overrides."""
    return {key: value for key, value in os.environ.items() if not key.startswith("MW_")}


def _config_with_example(tmp_path: Path) -> Path:
    config = tmp_path / "config"
    config.mkdir()
    shutil.copy(ROOT / "config" / "app.yaml.example", config / "app.yaml")
    return config


def _wrapper(world, body: str, name: str) -> str:
    bindir = world["tmp"] / name
    bindir.mkdir()
    stub = bindir / "docker"
    stub.write_text(body.replace("__REAL__", str(world["tmp"] / "bin" / "docker")))
    stub.chmod(0o755)
    return f"{bindir}:{world['env']['PATH']}"


def _image_world(**overrides) -> dict:
    base = {
        "MW_MODE": "image",
        "MW_BRANCH": "-",
        "FAKE_IMAGES": IMAGE,
        "FAKE_CONTAINER_IMAGE": IMAGE,
    }
    base.update(overrides)
    return base


def _first_image_deploy(world) -> None:
    result = run_update(
        world,
        **_image_world(
            FAKE_DIGEST=DIGEST_A,
            FAKE_IMAGES=DIGEST_A,
            FAKE_CONTAINER_IMAGE=DIGEST_A,
            FAKE_IMAGE_ID="",
            FAKE_CONTAINER_ID="",
            FAKE_CONTAINER_IMAGE_ID=A,
            FAKE_UP_IMAGE_ID=A,
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- S6-R34-1 ---------------------------------------------------------------


@pytest.mark.parametrize("signame", ["TERM", "INT"])
def test_signal_at_build_completion_restores_the_compose_reference(world, signame):
    """The build tags the reference before the shell can observe success."""
    first = run_update(world, FAKE_BUILD_IMAGE_ID=A, FAKE_UP_IMAGE_ID=A)
    assert first.returncode == 0, first.stdout + first.stderr
    push(world, "two\n", "two")
    path = _wrapper(
        world,
        "#!/usr/bin/env bash\n"
        + _PENDING_WAIT
        + 'case " $* " in\n'
        '  *" build "*)\n'
        '    __REAL__ "$@"; rc=$?\n'
        '    if [ "$rc" = 0 ]; then\n'
        f'      deliver_pending "$PPID" {signame} || exit 97\n'
        "    fi\n"
        '    exit "$rc" ;;\n'
        "esac\n"
        "exec __REAL__ \"$@\"\n",
        f"build-signal-{signame}",
    )
    result = run_update(world, PATH=path, FAKE_IMAGES=REF, FAKE_BUILD_IMAGE_ID=B)
    output = result.stdout + result.stderr
    expected = 128 + int(getattr(signal, "SIG" + signame))
    assert "r34 signal wrapper: ERROR" not in output, output
    assert result.returncode == expected, output
    assert tag_state(world, REF) == A, (
        f"a trappable SIG{signame} at build completion left "
        f"{tag_state(world, REF)} on the compose reference"
    )
    assert "restored the compose tag" in output, output


@pytest.mark.parametrize("signame", ["TERM", "INT"])
def test_signal_at_pull_completion_restores_the_compose_reference(world, signame):
    """The pull moves the service tag before the shell observes success."""
    _first_image_deploy(world)
    body = (
        "#!/usr/bin/env bash\n"
        + _PENDING_WAIT
        + 'case " $* " in\n'
        '  *" pull "*)\n'
        '    __REAL__ "$@"; rc=$?\n'
        '    if [ "$rc" = 0 ]; then\n'
        '      gp=$(awk \'{print $4}\' "/proc/$PPID/stat")\n'
        f'      deliver_pending "$gp" {signame} || exit 97\n'
        "    fi\n"
        '    exit "$rc" ;;\n'
        "esac\n"
        "exec __REAL__ \"$@\"\n"
    )
    path = _wrapper(world, body, f"pull-signal-{signame}")
    result = run_update(world, PATH=path, **_image_world(FAKE_DIGEST=DIGEST_B))
    output = result.stdout + result.stderr
    expected = 128 + int(getattr(signal, "SIG" + signame))
    assert "r34 signal wrapper: ERROR" not in output, output
    assert result.returncode == expected, output
    assert tag_state(world, IMAGE) == A, (
        f"a trappable SIG{signame} at pull completion left "
        f"{tag_state(world, IMAGE)} on the compose reference"
    )
    assert "restored the compose tag" in output, output


# --- S6-R34-2 ---------------------------------------------------------------


def test_unreadable_post_pull_identity_restores_the_previous_image(world):
    """A failed inspect is not evidence that the pull left the tag in place."""
    _first_image_deploy(world)
    pull_done = world["tmp"] / "pull-done"
    inspect_failed = world["tmp"] / "inspect-failed"
    body = (
        "#!/usr/bin/env bash\n"
        'case " $* " in\n'
        '  *" pull "*) __REAL__ "$@"; rc=$?; '
        f'[ "$rc" = 0 ] && : > {pull_done}; exit "$rc" ;;\n'
        '  *" image inspect "*)\n'
        f'    if [ -e {pull_done} ] && [ ! -e {inspect_failed} ]; then\n'
        '      case " $* " in *RepoDigests*) '
        f': > {inspect_failed}; echo "Cannot connect to the Docker daemon" >&2; exit 1 ;; esac\n'
        "    fi ;;\n"
        "esac\n"
        "exec __REAL__ \"$@\"\n"
    )
    path = _wrapper(world, body, "inspect-fail-bin")
    before = len(calls(world))
    result = run_update(world, PATH=path, **_image_world(FAKE_DIGEST=DIGEST_B))
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert inspect_failed.exists()
    assert "could not read the image identity" in output, output
    assert "no RepoDigests" not in output, output
    assert tag_state(world, IMAGE) == A, (
        f"the unreadable-identity refusal left {tag_state(world, IMAGE)} "
        "on the compose reference"
    )
    after = calls(world)[before:]
    assert any(" image tag " in f" {c} " for c in after), after
    assert not any(re.search(r" (stop|up)( |$)", f" {c} ") for c in after), after


def test_skipped_pull_still_makes_no_tag_call(world):
    """The genuinely skipped pull did not move the reference."""
    _first_image_deploy(world)
    before = len(calls(world))
    result = run_update(
        world,
        **_image_world(
            FAKE_PULL_OUTPUT="modelwatcher Skipped No image to be pulled",
        ),
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "No image to be pulled" in result.stderr
    after = calls(world)[before:]
    assert not any(" image tag " in f" {c} " for c in after), after


def test_first_run_missing_digest_names_the_no_previous_image_exception(world):
    """With nothing captured there is nothing to restore, and the log says so."""
    before = len(calls(world))
    result = run_update(
        world,
        **_image_world(
            FAKE_DIGEST="",
            FAKE_IMAGE_ID="",
            FAKE_CONTAINER_ID="",
        ),
    )
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert "no captured previous image is available" in output, output
    after = calls(world)[before:]
    assert not any(" image tag " in f" {c} " for c in after), after


# --- S6-R34-3 ---------------------------------------------------------------


def _live_config(world) -> Path:
    config = world["tmp"] / "live-config"
    config.mkdir(exist_ok=True)
    (config / "app.yaml").write_text(
        "notifications:\n  push:\n    max_per_client: 3\napi_key: super-secret-token\n"
    )
    (config / "models.yaml").write_text("providers:\n  - name: one\n    models: []\n")
    return config


def _first_build_deploy(world, config: Path) -> Path:
    result = run_update(
        world, FAKE_CONFIG_DIR=str(config), FAKE_CONTAINER_IMAGE_ID=A,
        FAKE_BUILD_IMAGE_ID=A, FAKE_UP_IMAGE_ID=A,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot = Path(world["env"]["MW_STATE_FILE"] + ".config")
    assert snapshot.is_dir()
    return snapshot


def test_sigkill_during_staging_leaves_no_credential_temp(tmp_path):
    """A real SIGKILL mid-copy must be removed by the next tick."""
    world = make_world(tmp_path)
    config = _live_config(world)
    snapshot = _first_build_deploy(world, config)
    push(world, "two\n", "two")
    real_cp = shutil.which("cp")
    bindir = world["tmp"] / "cp-kill-bin"
    bindir.mkdir()
    stub = bindir / "cp"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'"{real_cp}" "$@" || exit $?\n'
        'dest=${!#}\n'
        'case "$dest" in\n'
        '  *".config.tmp."*"/models.yaml") kill -KILL "$PPID" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    killed = run_update(
        world, PATH=f"{bindir}:{world['env']['PATH']}", FAKE_CONFIG_DIR=str(config),
        FAKE_BUILD_IMAGE_ID=B, FAKE_UP_IMAGE_ID=B, FAKE_CONTAINER_IMAGE_ID=A,
    )
    assert killed.returncode == -9, killed.stdout + killed.stderr
    leftovers = sorted(p.name for p in snapshot.parent.glob(snapshot.name + ".tmp.*"))
    assert leftovers, "the SIGKILL did not leave a staging directory; probe invalid"
    staged = snapshot.parent / leftovers[0]
    assert "super-secret-token" in (staged / "app.yaml").read_text()
    assert not (staged / "identity").exists()
    third = run_update(
        world, FAKE_CONFIG_DIR=str(config),
        FAKE_BUILD_IMAGE_ID=B, FAKE_UP_IMAGE_ID=B, FAKE_CONTAINER_IMAGE_ID=A,
    )
    assert third.returncode == 0, third.stdout + third.stderr
    assert "already deployed" in third.stdout
    assert sorted(p.name for p in snapshot.parent.glob(snapshot.name + ".tmp.*")) == []
    assert snapshot.is_dir() and (snapshot / "app.yaml").is_file()


def test_sigkill_after_the_identity_leaves_no_credential_temp(tmp_path):
    """The complete staging variant is also removed when the live path exists."""
    world = make_world(tmp_path)
    config = _live_config(world)
    snapshot = _first_build_deploy(world, config)
    push(world, "two\n", "two")
    real_chmod = shutil.which("chmod")
    bindir = world["tmp"] / "chmod-kill-bin"
    bindir.mkdir()
    stub = bindir / "chmod"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'"{real_chmod}" "$@" || exit $?\n'
        'target=${!#}\n'
        'case "$target" in\n'
        '  *".config.tmp."*)\n'
        '    [ -f "$target/identity" ] && kill -KILL "$PPID" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    killed = run_update(
        world, PATH=f"{bindir}:{world['env']['PATH']}", FAKE_CONFIG_DIR=str(config),
        FAKE_BUILD_IMAGE_ID=B, FAKE_UP_IMAGE_ID=B, FAKE_CONTAINER_IMAGE_ID=A,
    )
    assert killed.returncode == -9, killed.stdout + killed.stderr
    leftovers = sorted(p.name for p in snapshot.parent.glob(snapshot.name + ".tmp.*"))
    assert leftovers, "the SIGKILL did not leave a staging directory; probe invalid"
    staged = snapshot.parent / leftovers[0]
    for name in ("app.yaml", "models.yaml", "identity"):
        assert (staged / name).is_file(), (name, sorted(p.name for p in staged.iterdir()))
    third = run_update(
        world, FAKE_CONFIG_DIR=str(config),
        FAKE_BUILD_IMAGE_ID=B, FAKE_UP_IMAGE_ID=B, FAKE_CONTAINER_IMAGE_ID=A,
    )
    assert third.returncode == 0, third.stdout + third.stderr
    assert sorted(p.name for p in snapshot.parent.glob(snapshot.name + ".tmp.*")) == []


def test_complete_staging_copy_is_adopted_only_when_live_is_absent(tmp_path):
    """A complete tmp is a recoverable last-good document, like `.old.*`."""
    world = make_world(tmp_path)
    config = _live_config(world)
    snapshot = _first_build_deploy(world, config)
    identity = (snapshot / "identity").read_text()
    mode = snapshot.stat().st_mode & 0o777
    saved = Path(str(snapshot) + ".saved")
    snapshot.rename(saved)
    staged = Path(str(snapshot) + ".tmp.Adopt1")
    shutil.copytree(saved, staged)
    result = run_update(world, FAKE_CONFIG_DIR=str(config))
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "recovered the last-good config snapshot" in output, output
    assert snapshot.is_dir() and (snapshot / "identity").read_text() == identity
    assert snapshot.stat().st_mode & 0o777 == mode
    assert not staged.exists()


def test_partial_staging_copy_is_removed_and_never_adopted(tmp_path):
    """Documents without the identity were interrupted before completion."""
    world = make_world(tmp_path)
    config = _live_config(world)
    snapshot = _first_build_deploy(world, config)
    saved = Path(str(snapshot) + ".saved")
    snapshot.rename(saved)
    staged = Path(str(snapshot) + ".tmp.Partial")
    staged.mkdir()
    shutil.copy(saved / "app.yaml", staged / "app.yaml")
    shutil.copy(saved / "models.yaml", staged / "models.yaml")
    result = run_update(world, FAKE_CONFIG_DIR=str(config))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not staged.exists()
    assert not snapshot.exists()


def test_symlinked_staging_copy_is_removed_as_a_link(tmp_path):
    """Recovery never follows a planted link or removes its target."""
    world = make_world(tmp_path)
    config = _live_config(world)
    snapshot = _first_build_deploy(world, config)
    victim = world["tmp"] / "victim"
    shutil.copytree(snapshot, victim)
    link = Path(str(snapshot) + ".tmp.Link1")
    link.symlink_to(victim, target_is_directory=True)
    result = run_update(world, FAKE_CONFIG_DIR=str(config))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not link.exists() and not link.is_symlink()
    assert (victim / "app.yaml").is_file()


# --- S6-R34-4 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("months", "bench_interval", "health_interval"),
    [
        ("0", "1000000000000", "1000000000000"),
        ("0.5", "18000", "1000000000000"),
        ("6", "1000000000000", "18000"),
    ],
)
def test_first_generated_row_outside_datetime_is_refused_before_output(
    tmp_path, months, bench_interval, health_interval,
):
    config = _config_with_example(tmp_path)
    data = tmp_path / "data"
    result = subprocess.run(
        [
            PY, str(SCALE), "--providers", "1", "--models-per", "1",
            "--months", months, "--bench-interval", bench_interval,
            "--health-interval", health_interval,
            "--data-dir", str(data), "--config-dir", str(config),
        ],
        capture_output=True, text=True, timeout=120, env=_clean_env(),
    )
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert result.returncode == 2, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert "first generated test timestamp" in lines[-1], lines
    assert not (data / "metrics-scale-test.db").exists()
    assert sorted(path.name for path in config.iterdir()) == ["app.yaml"]


def test_zero_months_with_default_intervals_is_still_generated(tmp_path):
    """The one-row floor remains legal when its timestamp is inside the bound."""
    config = _config_with_example(tmp_path)
    data = tmp_path / "data"
    result = subprocess.run(
        [
            PY, str(SCALE), "--providers", "1", "--models-per", "1",
            "--months", "0",
            "--data-dir", str(data), "--config-dir", str(config),
        ],
        capture_output=True, text=True, timeout=120, env=_clean_env(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    with sqlite3.connect(data / "metrics-scale-test.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM test_results").fetchone()[0] == 2


# --- S6-R34-5 ---------------------------------------------------------------


def _run_scale(tmp_path: Path, *extra: str, limit_as: int | None = None):
    config = _config_with_example(tmp_path)
    data = tmp_path / "data"
    kwargs: dict = {}
    if limit_as is not None:
        def _limit() -> None:
            resource.setrlimit(resource.RLIMIT_AS, (limit_as, limit_as))
        kwargs["preexec_fn"] = _limit
    result = subprocess.run(
        [
            PY, str(SCALE), "--data-dir", str(data), "--config-dir", str(config),
            *extra,
        ],
        capture_output=True, text=True, timeout=180, env=_clean_env(), **kwargs,
    )
    return result, config, data


def test_huge_under_row_budget_fleet_is_refused_before_the_document(tmp_path):
    result, config, data = _run_scale(
        tmp_path, "--providers", "100000", "--models-per", "1", "--months", "0",
    )
    output = result.stdout + result.stderr
    assert result.returncode == 2, output
    assert "does not pass the deployment preflight" not in output, output
    assert "512 MiB container's derived limit of" in output, output
    assert "MemoryError" not in output, output
    assert not (data / "metrics-scale-test.db").exists()
    assert sorted(path.name for path in config.iterdir()) == ["app.yaml"]


def test_two_million_models_under_an_address_space_cap_is_a_clean_refusal(tmp_path):
    result, config, data = _run_scale(
        tmp_path, "--providers", "2000000", "--models-per", "1", "--months", "0",
        limit_as=400 * 1024 * 1024,
    )
    output = result.stdout + result.stderr
    assert "MemoryError" not in output, output
    assert result.returncode == 2, output
    assert "512 MiB container's derived limit of" in output, output
    assert not (data / "metrics-scale-test.db").exists()
    assert sorted(path.name for path in config.iterdir()) == ["app.yaml"]


def test_default_fleet_still_generates_after_the_model_bound(tmp_path):
    result, config, data = _run_scale(
        tmp_path, "--providers", "100", "--models-per", "50", "--months", "0",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (data / "metrics-scale-test.db").is_file()
    assert (config / "app-scale-test.yaml").is_file()


# --- S6-R34-6 ---------------------------------------------------------------


def test_build_refusal_restores_previous_reference_and_doc_says_so(world):
    first = run_update(
        world, FAKE_BUILD_IMAGE_ID=A, FAKE_UP_IMAGE_ID=A,
        FAKE_CONTAINER_IMAGE_ID=A,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    push(world, "two\n", "two")
    result = run_update(world, FAKE_BUILD_IMAGE_ID=B, FAKE_CONFIG_CHECK="invalid")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "restored the compose tag" in result.stdout
    assert tag_state(world, REF) == A
    manual = subprocess.run(
        [
            str(world["tmp"] / "bin" / "docker"), "compose", "up", "-d",
            "modelwatcher",
        ],
        env=env(world), text=True, capture_output=True, check=False,
    )
    assert manual.returncode == 0, manual.stderr
    assert (world["tmp"] / "up-image.log").read_text().splitlines()[-1] == A
    doc = (ROOT / "docs" / "DEPLOYMENT.md").read_text()
    start = doc.index("A manual `docker compose ... up`")
    paragraph = doc[start:doc.index("\n\n", start)]
    assert "tag-mode build" in paragraph, paragraph
    assert "captured previous image" in paragraph, paragraph
    assert "digest-pinned" in paragraph, paragraph
    assert "in build mode, or with a digest-pinned image reference, that is the" not in doc


# --- S6-R34-N1 --------------------------------------------------------------


URL = "http://user:secret-token@health.test/livez"


def _unit_chmod_wrapper(world, signame: str) -> str:
    real_chmod = shutil.which("chmod")
    bindir = world["tmp"] / f"unit-signal-{signame}"
    bindir.mkdir()
    stub = bindir / "chmod"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'"{real_chmod}" "$@" || exit $?\n'
        'target=${!#}\n'
        'case "$target" in\n'
        '  *".modelwatcher-update.service."*|*".modelwatcher-update.timer."*)\n'
        f'    kill -{signame} "$PPID" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    return f"{bindir}:{world['env']['PATH']}"


def _unit_temps(world) -> list[Path]:
    return sorted(
        path for path in world["units"].iterdir()
        if path.name.startswith(".modelwatcher-update.")
    )


def test_sigterm_during_unit_write_removes_the_secret_temp(world):
    service = world["units"] / "modelwatcher-update.service"
    assert install(world, "--no-first-run", "--health-url", URL).returncode == 0
    before = service.read_text()
    path = _unit_chmod_wrapper(world, "TERM")
    killed = install(world, "--no-first-run", "--health-url", URL, PATH=path)
    assert killed.returncode == 143, killed.stdout + killed.stderr
    assert _unit_temps(world) == []
    assert service.read_text() == before


def test_sigterm_at_unit_temp_creation_is_removed(world):
    """The same completion window as update.sh: mktemp output not yet assigned."""
    service = world["units"] / "modelwatcher-update.service"
    assert install(world, "--no-first-run", "--health-url", URL).returncode == 0
    before = service.read_text()
    real_mktemp = shutil.which("mktemp")
    bindir = world["tmp"] / "unit-mktemp-signal"
    bindir.mkdir()
    stub = bindir / "mktemp"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'out=$("{real_mktemp}" "$@") || exit $?\n'
        'printf \'%s\\n\' "$out"\n'
        'case " $* " in\n'
        '  *".modelwatcher-update.service."*) kill -TERM "$PPID" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(0o755)
    killed = install(
        world, "--no-first-run", "--health-url", URL,
        PATH=f"{bindir}:{world['env']['PATH']}",
    )
    assert killed.returncode == 143, killed.stdout + killed.stderr
    assert _unit_temps(world) == []
    assert service.read_text() == before


def test_sigkill_unit_temp_is_removed_by_the_next_install(world):
    service = world["units"] / "modelwatcher-update.service"
    assert install(world, "--no-first-run", "--health-url", URL).returncode == 0
    path = _unit_chmod_wrapper(world, "KILL")
    killed = install(world, "--no-first-run", "--health-url", URL, PATH=path)
    assert killed.returncode == -9, killed.stdout + killed.stderr
    temps = _unit_temps(world)
    assert temps, "the SIGKILL did not leave a unit temp; probe invalid"
    assert "secret-token" in temps[0].read_text()
    assert temps[0].stat().st_mode & 0o777 == 0o644
    assert install(world, "--no-first-run", "--health-url", URL).returncode == 0
    assert _unit_temps(world) == []
    assert service.is_file()


def test_uninstall_removes_a_stale_unit_temp(world):
    assert install(world, "--no-first-run", "--health-url", URL).returncode == 0
    stray = world["units"] / ".modelwatcher-update.timer.Dead123"
    stray.write_text('[Service]\nEnvironment="MW_HEALTH_URL=old-secret"\n')
    stray.chmod(0o644)
    result = install(world, "--uninstall")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not stray.exists()
    assert not (world["units"] / "modelwatcher-update.service").exists()


def test_unit_sweep_removes_a_symlink_but_not_its_target(world):
    assert install(world, "--no-first-run", "--health-url", URL).returncode == 0
    victim = world["tmp"] / "unit-victim"
    victim.write_text("target\n")
    link = world["units"] / ".modelwatcher-update.service.Link123"
    link.symlink_to(victim)
    result = install(world, "--no-first-run", "--health-url", URL)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not link.exists() and not link.is_symlink()
    assert victim.read_text() == "target\n"
