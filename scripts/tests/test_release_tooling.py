"""CI must test the locked runtime the image ships, not a range resolution.

The Docker image installs only `requirements.lock` with `--require-hashes`. A CI
job that installs `requirements.txt` ranges can therefore exercise a newer
FastAPI/Starlette than the image contains, and a locked-version incompatibility
could ship green. The python job installs the lock first, then the dev tools,
and `check_runtime_lock.py` proves the second step moved no runtime package.

The parity function is tested with fabricated metadata maps (never the machine's
own environment), so this suite is deterministic and runs on any platform.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts" / "util" / "check_runtime_lock.py"
CI = ROOT / ".github" / "workflows" / "ci.yml"
DEV_REQUIREMENTS = ROOT / "requirements-dev.txt"


def _checker():
    spec = importlib.util.spec_from_file_location("check_runtime_lock", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _python_job():
    workflow = yaml.safe_load(CI.read_text(encoding="utf-8"))
    return workflow["jobs"]["python"]


def _run_steps():
    return [str(step.get("run", "")) for step in _python_job()["steps"]]


def _index(steps: list[str], needle: str) -> int:
    for index, run in enumerate(steps):
        if needle in run:
            return index
    raise AssertionError(f"python job has no step containing {needle!r}")


def test_python_job_installs_the_locked_runtime_before_dev_tools():
    steps = _run_steps()
    lock = _index(steps, "requirements.lock")
    dev = _index(steps, "requirements-dev.txt")
    assert lock < dev, "the dev tools are installed before the locked runtime"
    assert "--require-hashes" in steps[lock], "the locked runtime is installed without hash checking"
    assert "--require-hashes" in steps[lock] and "-r requirements.lock" in steps[lock]


def test_python_job_verifies_runtime_parity_after_the_tool_install():
    steps = _run_steps()
    assert _index(steps, "check_runtime_lock.py") > _index(steps, "requirements-dev.txt")


def test_python_job_never_installs_unhashed_runtime_ranges():
    for run in _run_steps():
        if "pip install" not in run:
            continue
        assert "requirements.txt" not in run, (
            "the python job installs requirements.txt ranges; install the lock instead"
        )
        if "requirements.lock" in run:
            assert "--require-hashes" in run, (
                "requirements.lock must be installed with --require-hashes"
            )


def test_required_job_tests_the_css_artifact_the_frontend_built():
    workflow = yaml.safe_load(CI.read_text(encoding="utf-8"))
    frontend_steps = workflow["jobs"]["frontend"]["steps"]
    upload = next(step for step in frontend_steps if "upload-artifact" in str(step.get("uses", "")))
    assert upload["with"]["name"] == "built-css"
    assert upload["with"]["if-no-files-found"] == "error"

    python_steps = workflow["jobs"]["python"]["steps"]
    download = next(step for step in python_steps if "download-artifact" in str(step.get("uses", "")))
    assert download["with"]["name"] == upload["with"]["name"]
    pytest_step = next(step for step in python_steps if "pytest scripts/tests/" in str(step.get("run", "")))
    assert pytest_step["env"]["MW_RELEASE"] == "1"


def test_pip_cache_key_covers_the_lock():
    job = _python_job()
    setup = next(step for step in job["steps"] if "setup-python" in str(step.get("uses", "")))
    cache_path = str(setup["with"]["cache-dependency-path"])
    assert "requirements.lock" in cache_path
    assert "requirements-dev.txt" in cache_path


def test_dev_requirements_are_tools_only_and_exactly_pinned():
    text = DEV_REQUIREMENTS.read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines()]
    includes = [line for line in lines if line.startswith("-r ")]
    assert not includes, (
        "requirements-dev.txt must not include runtime requirements: a lock "
        "include turns on hash mode and fails the unhashed tools, and a "
        "requirements.txt include would re-resolve the runtime"
    )
    pins = [line for line in lines if line and not line.startswith("#")]
    assert pins
    for pin in pins:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][^\s]*", pin), f"unpinned dev tool: {pin}"


def test_parity_accepts_an_identical_locked_set():
    checker = _checker()
    locked = {"fastapi": ("0.165.0", None), "httpx": ("0.29.0", None)}
    installed = {"fastapi": "0.165.0", "httpx": "0.29.0", "pytest": "9.0.3"}
    failures, skipped = checker.compare(locked, installed)
    assert failures == []
    assert skipped == 0


def test_parity_fails_a_wrong_version():
    checker = _checker()
    locked = {"fastapi": ("0.165.0", None)}
    failures, _ = checker.compare(locked, {"fastapi": "0.166.0"})
    assert failures == ["fastapi: installed 0.166.0 != locked 0.165.0"]


def test_parity_fails_a_missing_locked_package():
    checker = _checker()
    locked = {"fastapi": ("0.165.0", None), "starlette": ("1.10.0", None)}
    failures, _ = checker.compare(locked, {"fastapi": "0.165.0"})
    assert failures == ["starlette: locked 1.10.0 is not installed"]


def test_parity_skips_a_package_excluded_by_the_platform_marker():
    checker = _checker()
    locked = {"uvloop": ("0.23.0", "sys_platform != 'win32'")}
    failures, skipped = checker.compare(locked, {}, env={"sys_platform": "win32"})
    assert failures == []
    assert skipped == 1
    failures, skipped = checker.compare(locked, {}, env={"sys_platform": "linux"})
    assert failures == ["uvloop: locked 0.23.0 is not installed"]
    assert skipped == 0


def test_a_tag_release_runs_the_full_ci_gate_before_publishing():
    """Tag publishing must not bypass CI (N6): release.yml calls the CI workflow."""
    release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    assert release["jobs"]["verify"]["uses"] == "./.github/workflows/ci.yml"
    for job in ("release", "publish"):
        needs = release["jobs"][job]["needs"]
        needs = [needs] if isinstance(needs, str) else needs
        assert "verify" in needs, f"{job} can publish before the CI gate"
    assert release["jobs"]["publish"]["uses"] == "./.github/workflows/docker-publish.yml"
    docker = (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
    assert "push:\n    tags:" not in docker, (
        "a direct tag push trigger bypasses release.yml's verify job"
    )


def test_image_command_execs_uvicorn_as_pid_one():
    """`sh -c` without exec leaves sh as PID 1, which swallows SIGTERM."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd_lines = [line for line in text.splitlines() if line.startswith("CMD ")]
    assert cmd_lines, "Dockerfile has no CMD"
    argv = json.loads(cmd_lines[-1][len("CMD "):])
    assert argv[:2] == ["sh", "-c"]
    assert argv[2].startswith("exec uvicorn "), (
        "the production CMD must exec uvicorn so it is PID 1 and receives SIGTERM"
    )
    assert "--reload" not in argv[2]
    assert "HEALTHCHECK" in text
    assert "\nEXPOSE 8080\n" in text
