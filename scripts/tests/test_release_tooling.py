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
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import yaml
from _workflow_contracts import compose_paths, workflow_paths

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts" / "util" / "check_runtime_lock.py"
CI = ROOT / ".github" / "workflows" / "ci.yml"
DOCKER_PUBLISH = ROOT / ".github" / "workflows" / "docker-publish.yml"
DOCKERFILE = ROOT / "Dockerfile"
OCI_LABELS = ROOT / "scripts" / "util" / "docker_oci_labels.sh"
DEV_REQUIREMENTS = ROOT / "requirements-dev.txt"
LOCK_HELPER = ROOT / "scripts" / "util" / "regen_requirements_lock.py"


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
    pytest_step = next(step for step in python_steps if "python -m pytest" in str(step.get("run", "")))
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
    locked = {"fastapi": [("0.165.0", None)], "httpx": [("0.29.0", None)]}
    installed = {"fastapi": "0.165.0", "httpx": "0.29.0", "pytest": "9.0.3"}
    failures, skipped = checker.compare(locked, installed)
    assert failures == []
    assert skipped == 0


def test_parity_fails_a_wrong_version():
    checker = _checker()
    locked = {"fastapi": [("0.165.0", None)]}
    failures, _ = checker.compare(locked, {"fastapi": "0.166.0"})
    assert failures == ["fastapi: installed 0.166.0 != locked 0.165.0"]


def test_parity_fails_a_missing_locked_package():
    checker = _checker()
    locked = {"fastapi": [("0.165.0", None)], "starlette": [("1.10.0", None)]}
    failures, _ = checker.compare(locked, {"fastapi": "0.165.0"})
    assert failures == ["starlette: locked 1.10.0 is not installed"]


def test_parity_skips_a_package_excluded_by_the_platform_marker():
    checker = _checker()
    locked = {"uvloop": [("0.23.0", "sys_platform != 'win32'")]}
    failures, skipped = checker.compare(locked, {}, env={"sys_platform": "win32"})
    assert failures == []
    assert skipped == 1
    failures, skipped = checker.compare(locked, {}, env={"sys_platform": "linux"})
    assert failures == ["uvloop: locked 0.23.0 is not installed"]
    assert skipped == 0


def test_the_pipeline_runs_ci_then_image_then_release():
    """One linear pipeline; no tag push can bypass the CI gate."""
    publish = _workflow(DOCKER_PUBLISH)
    triggers = publish.get("on", publish.get(True)) or {}
    assert set(triggers) == {"workflow_run", "workflow_dispatch"}
    workflow_run = triggers["workflow_run"]
    assert workflow_run["workflows"] == ["CI"]
    assert "completed" in workflow_run["types"]
    assert workflow_run["branches"] == ["main"]
    assert publish["jobs"]["release"]["needs"] == "build-and-push"
    # Nothing publishes from a tag: the release job creates the tag after the
    # publish, so the tag can never be an input that skips CI.
    for path in workflow_paths(ROOT):
        document = _workflow(path)
        for name, trigger in (document.get("on", document.get(True)) or {}).items():
            if name == "push" and isinstance(trigger, dict):
                assert "tags" not in trigger, path.name


def test_the_release_body_names_the_immutable_image_and_the_commit():
    publish = _workflow(DOCKER_PUBLISH)
    release = publish["jobs"]["release"]
    version = next(step for step in release["steps"] if step.get("id") == "version")
    run = str(version["run"])
    assert "needs.build-and-push.outputs.digest" in str(version["env"]["DIGEST"])
    assert "image=\"${REGISTRY}/" in run
    assert "@${DIGEST}" in run
    assert '--image "${image}"' in run
    assert '--commit "${RESOLVED_SHA}"' in run
    assert '--run-url "${RUN_URL}"' in run
    assert '--notes-file release-notes.md' in run

    create = next(step for step in release["steps"] if step.get("name") == "Create the GitHub release")
    command = str(create["run"])
    assert 'gh release create "${TAG}"' in command
    assert '--target "${RESOLVED_SHA}"' in command
    assert "--draft=false" in command and "--prerelease=false" in command
    assert '--latest="${LATEST}"' in command


def test_make_latest_is_decided_by_default_branch_ancestry_and_fails_closed(tmp_path):
    """Only HTTP 404 means "first release"; only a forward main-line move wins.

    Latest moves only when the target is reachable from the default branch *and*
    the previous release's commit is an ancestor of the target. Equal, older,
    unrelated, and same-repo feature-branch targets all keep the badge where it
    is; any unreadable previous release also keeps it.
    """
    publish = _workflow(DOCKER_PUBLISH)
    step = next(
        step for step in publish["jobs"]["release"]["steps"]
        if step.get("id") == "newest"
    )
    cases = (
        # mode, previous_tag, source_sha, tag_sha,
        # previous_ancestor_rc, target_on_main_rc, expected, warned
        ("404", "", "a" * 40, "", 1, 0, "true", False),  # first release on main
        ("404", "", "a" * 40, "", 1, 1, "false", False),  # first release on a branch
        ("200", "v1.2.6", "a" * 40, "b" * 40, 0, 0, "true", False),  # descendant on main
        ("200", "v1.2.6", "a" * 40, "b" * 40, 1, 0, "false", False),  # older on main
        ("200", "v1.2.6", "a" * 40, "a" * 40, 1, 0, "false", False),  # already released
        ("200", "v1.2.6", "a" * 40, "b" * 40, 0, 1, "false", False),  # descendant branch
        ("200", "v1.2.6", "a" * 40, "b" * 40, 1, 1, "false", False),  # unrelated branch
        ("200", "v1.2.6", "a" * 40, "b" * 40, 1, 0, "false", False),  # unrelated on main
        ("200", "v1.2.6", "a" * 40, "", 1, 0, "true", False),  # tag absent, at main head
        ("200", "v1.2.6", "a" * 40, "", 1, 1, "false", False),  # tag absent, branch
        ("502", "", "a" * 40, "", 1, 0, "false", True),  # transient API failure
        ("401", "", "a" * 40, "", 1, 0, "false", True),  # auth failure
        ("502", "v1.2.6", "a" * 40, "b" * 40, 0, 0, "false", True),  # blip
        ("network", "", "a" * 40, "", 1, 0, "false", True),  # transport failure
        ("empty", "", "a" * 40, "", 1, 0, "false", True),  # 200 without a tag
    )
    for index, (
        mode, previous_tag, source_sha, tag_sha,
        previous_ancestor_rc, on_main_rc, expected, warned,
    ) in enumerate(cases):
        run_dir = tmp_path / f"case-{index}-{mode}-{expected}-{on_main_rc}"
        run_dir.mkdir()
        bin_dir = run_dir / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(
            "#!/usr/bin/env bash\n"
            "if [ \"$1\" = \"api\" ]; then\n"
            "  case \"${FAKE_GH_MODE}\" in\n"
            "    404) printf 'HTTP/2.0 404 Not Found\\n\\n{\"message\":\"Not Found\"}\\n'; exit 1 ;;\n"
            "    401) printf 'HTTP/2.0 401 Unauthorized\\n'; exit 1 ;;\n"
            "    502) printf 'HTTP/2.0 502 Bad Gateway\\n'; exit 1 ;;\n"
            "    200) printf 'HTTP/2.0 200 OK\\n\\n{\"tag_name\":\"%s\"}\\n' \"${FAKE_PREVIOUS_TAG}\"; exit 0 ;;\n"
            "    empty) printf 'HTTP/2.0 200 OK\\n\\n{}\n'; exit 0 ;;\n"
            "    network) exit 1 ;;\n"
            "  esac\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        (bin_dir / "git").write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:1] == ['rev-parse']:\n"
            "    ref = args[-1]\n"
            "    if ref.startswith('refs/tags/') and os.environ.get('FAKE_TAG_SHA'):\n"
            "        print(os.environ['FAKE_TAG_SHA']); raise SystemExit(0)\n"
            "    if ref.startswith('refs/remotes/origin/') and os.environ.get('FAKE_HEAD_SHA'):\n"
            "        print(os.environ['FAKE_HEAD_SHA']); raise SystemExit(0)\n"
            "    raise SystemExit(1)\n"
            "if args[:1] == ['merge-base']:\n"
            "    # Two independent ancestry questions: the target on the default\n"
            "    # branch (last argument is the remote ref) and the previous\n"
            "    # release before the target (last argument is the resolved SHA).\n"
            "    if args[-1].startswith('refs/remotes/origin/'):\n"
            "        raise SystemExit(int(os.environ.get('FAKE_ON_MAIN_RC', '0')))\n"
            "    raise SystemExit(int(os.environ.get('FAKE_PREV_ANCESTOR_RC', '1')))\n"
            "raise SystemExit(0)\n",
            encoding="utf-8",
        )
        for name in ("gh", "git"):
            (bin_dir / name).chmod(0o755)
        output = run_dir / "github-output"
        summary = run_dir / "summary"
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
            "GITHUB_REPOSITORY": "LLM-4-People/ModelWatcher",
            "GH_TOKEN": "test",
            "DEFAULT_BRANCH": "main",
            "SOURCE_SHA": source_sha,
            "RESOLVED_SHA": source_sha,
            "FAKE_GH_MODE": mode,
            "FAKE_PREVIOUS_TAG": previous_tag,
            "FAKE_TAG_SHA": tag_sha,
            "FAKE_HEAD_SHA": source_sha,
            "FAKE_PREV_ANCESTOR_RC": str(previous_ancestor_rc),
            "FAKE_ON_MAIN_RC": str(on_main_rc),
        }
        result = subprocess.run(
            ["bash", "-c", step["run"]],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        assert result.returncode == 0, (mode, result.stderr)
        assert output.read_text(encoding="utf-8").strip() == f"latest={expected}", (
            mode, previous_tag, source_sha, tag_sha, previous_ancestor_rc, on_main_rc
        )
        assert ("::warning::" in result.stdout + result.stderr) is warned, (mode, result.stdout, result.stderr)
        summary_text = summary.read_text(encoding="utf-8") if summary.exists() else ""
        if warned:
            assert "Latest not moved" in summary_text
        elif on_main_rc != 0:
            assert "is not on `main`" in summary_text
            assert "Latest not moved" in summary_text
        else:
            assert "Latest not moved" not in summary_text


def test_the_release_job_refuses_a_commit_outside_the_default_branch(tmp_path):
    """A same-repo feature branch can have green CI; it still cannot release."""
    publish = _workflow(DOCKER_PUBLISH)
    step = next(
        step for step in publish["jobs"]["release"]["steps"]
        if step.get("name") == "Require the released commit on the default branch"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"$1\" = merge-base ]; then exit \"${FAKE_ON_MAIN_RC:-1}\"; fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    (bin_dir / "git").chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "DEFAULT_BRANCH": "main",
            "RESOLVED_SHA": "a" * 40,
        },
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 1
    assert "is not reachable from origin/main" in result.stdout + result.stderr
    assert "stable release must be on the default branch" in result.stdout + result.stderr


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


def test_data_directory_uid_contract_is_pinned_and_documented():
    """`chown 1000:1000 data` is the documented prerequisite; the image must own it.

    `useradd` without `--uid` takes the first free uid, so a base-image refresh
    that adds a 1000 account would silently move `appuser` and every documented
    deployment would then fail to create `metrics.db`.
    """
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"groupadd\s+--gid\s+1000\s+appuser\b", text), (
        "the runtime group is not pinned to gid 1000"
    )
    assert re.search(r"useradd\s+--uid\s+1000\s+--gid\s+1000\b", text), (
        "the runtime user is not pinned to uid 1000"
    )
    assert re.search(r"^USER appuser$", text, re.M), "the image no longer drops to appuser"

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "chown -R 1000:1000 data" in readme, (
        "README's quick start no longer states the documented data-directory owner"
    )
    assert not _missing_data_owner(compose_paths(ROOT)), (
        f"the data-directory prerequisite no longer names 1000: {_missing_data_owner(compose_paths(ROOT))}"
    )


def _missing_data_owner(paths: list[Path]) -> list[str]:
    return [
        path.name for path in paths
        if "chown 1000:1000 data" not in path.read_text(encoding="utf-8")
    ]


def test_yml_compose_suffix_is_collected_and_rejected(tmp_path):
    path = tmp_path / "compose.escape.yml"
    path.write_text("services:\n  modelwatcher:\n    image: example\n", encoding="utf-8")
    assert compose_paths(tmp_path) == [path]
    assert _missing_data_owner(compose_paths(tmp_path)) == [path.name]


# ---------------------------------------------------------------------------
# OCI provenance labels: one definition, used by both image builds.
# ---------------------------------------------------------------------------


def _workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _build_step(job: dict) -> dict:
    return next(
        step for step in job["steps"]
        if "docker/build-push-action" in str(step.get("uses", ""))
    )


def _run_oci_labels(tmp_path: Path, **overrides) -> tuple[dict[str, str], str]:
    env = {
        "PATH": os.environ["PATH"],
        "SOURCE_SHA": "0123456789abcdef0123456789abcdef01234567",
        "GITHUB_REPOSITORY": "LLM-4-People/ModelWatcher",
        "GITHUB_REF_TYPE": "branch",
        "GITHUB_REF_NAME": "main",
    }
    env.update(overrides)
    output = tmp_path / "github-output"
    env["GITHUB_OUTPUT"] = str(output)
    result = subprocess.run(
        ["bash", str(OCI_LABELS)], env=env, text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    text = output.read_text(encoding="utf-8")
    match = re.fullmatch(r"labels<<LABELS_EOF\n(.*)\nLABELS_EOF\n", text, re.DOTALL)
    assert match, text
    labels = dict(line.split("=", 1) for line in match.group(1).splitlines())
    return labels, result.stdout


def test_publish_and_no_push_builds_share_one_oci_label_definition():
    publish = _workflow(DOCKER_PUBLISH)
    ci = _workflow(CI)
    for name, job in (
        ("docker-publish", publish["jobs"]["build-and-push"]),
        ("ci", ci["jobs"]["docker"]),
    ):
        owner = next(
            step for step in job["steps"]
            if "docker_oci_labels.sh" in str(step.get("run", ""))
        )
        assert owner["id"] == "oci", name
        assert owner["run"].strip() == "scripts/util/docker_oci_labels.sh", name
        build = _build_step(job)
        assert build["with"]["labels"] == "${{ steps.oci.outputs.labels }}", name
        assert not re.search(r"\b[0-9a-f]{40}\b", str(build["with"])), name

    # The revision is the commit GitHub reports, never a literal in the workflow:
    # workflow_run must use the CI-tested head, ci.yml uses its own github.sha.
    assert publish["env"]["SOURCE_SHA"] == (
        "${{ github.event.inputs.sha || github.event.workflow_run.head_sha || github.sha }}"
    )
    assert ci["jobs"]["docker"]["env"]["SOURCE_SHA"] == "${{ github.sha }}"


def test_oci_labels_derive_from_the_github_context(tmp_path):
    labels, stdout = _run_oci_labels(tmp_path)
    assert labels == {
        "org.opencontainers.image.revision":
            "0123456789abcdef0123456789abcdef01234567",
        "org.opencontainers.image.source":
            "https://github.com/LLM-4-People/ModelWatcher",
        "org.opencontainers.image.version": "sha-0123456789ab",
        "org.opencontainers.image.title": "ModelWatcher",
        "org.opencontainers.image.licenses": "MIT",
    }
    assert "org.opencontainers.image.description" not in labels
    assert "org.opencontainers.image.created" not in labels
    assert stdout.strip().splitlines() == [f"{key}={value}" for key, value in labels.items()]


def test_a_tag_uses_its_ref_name_for_the_image_version(tmp_path):
    labels, _ = _run_oci_labels(
        tmp_path, GITHUB_REF_TYPE="tag", GITHUB_REF_NAME="v1.2.3"
    )
    assert labels["org.opencontainers.image.version"] == "v1.2.3"


def test_dockerfile_declares_unknown_oci_defaults_and_keeps_pinned_bases():
    text = DOCKERFILE.read_text(encoding="utf-8")
    for key, variable in {
        "org.opencontainers.image.title": "OCI_TITLE",
        "org.opencontainers.image.description": "OCI_DESCRIPTION",
        "org.opencontainers.image.source": "OCI_SOURCE",
        "org.opencontainers.image.version": "OCI_VERSION",
        "org.opencontainers.image.revision": "OCI_REVISION",
    }.items():
        assert f"ARG {variable}=" in text, variable
        assert f"${{{variable}}}" in text, variable
        assert key in text, key
    for variable in ("OCI_SOURCE", "OCI_VERSION", "OCI_REVISION"):
        assert f'ARG {variable}=""' in text, f"{variable} must default to unknown"
    assert 'ARG OCI_TITLE="ModelWatcher"' in text
    # The project's own license is a fixed fact, not an unknown default: a
    # plain local build carries it too, and the pipeline label repeats it.
    assert 'org.opencontainers.image.licenses="MIT"' in text
    assert "org.opencontainers.image.created" not in text
    for line in text.splitlines():
        if line.startswith("FROM "):
            assert "@sha256:" in line, f"unpinned base image: {line}"


def _final_stage_copies(text: str) -> list[tuple[list[str], str]]:
    """COPY/ADD instructions after the last FROM, as (sources, destination)."""
    copies: list[tuple[list[str], str]] = []
    for line in text.splitlines():
        if line.startswith("FROM "):
            copies.clear()
            continue
        match = re.match(r"^\s*(?:COPY|ADD)\s+(.+)$", line)
        if not match:
            continue
        parts = [part for part in match.group(1).split() if not part.startswith("--")]
        copies.append((parts[:-1], parts[-1]))
    return copies


def test_the_image_ships_the_license_notices_and_license_label(tmp_path):
    """The image redistributes MIT and OFL assets, so their notices must travel.

    THIRD_PARTY_NOTICES.md promises to accompany every copy, including the
    container image. The final stage must copy both root files, the OCI label
    owner must publish the license, and every asset the notices name must exist.
    """
    copied = {
        (source, destination)
        for sources, destination in _final_stage_copies(DOCKERFILE.read_text(encoding="utf-8"))
        for source in sources
    }
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        assert (name, "/app/") in copied, f"the final image stage does not copy {name} to /app"

    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    claimed = {
        token for token in re.findall(r"`([^`]+)`", notices) if token.startswith("frontend/")
    }
    for asset in (
        "frontend/fonts/inter-latin-wght-normal.woff2",
        "frontend/js/vendor/chart.umd.min.js",
        "frontend/js/vendor/chartjs-adapter-date-fns.bundle.min.js",
    ):
        assert asset in claimed, f"THIRD_PARTY_NOTICES.md does not name {asset}"
    missing = sorted(token for token in claimed if not (ROOT / token).exists())
    assert not missing, f"THIRD_PARTY_NOTICES.md claims assets absent from the tree: {missing}"

    labels, _ = _run_oci_labels(tmp_path)
    assert labels["org.opencontainers.image.licenses"] == "MIT"


# ---------------------------------------------------------------------------
# The lock gate must reproduce the committed pins, and verify real hashes.
# ---------------------------------------------------------------------------

# A stand-in for uv: it refuses to compile into an empty output file (the bug
# this pins) and echoes the staged lock, so a helper that prepends its header
# twice would change the bytes. `FAKE_UV_MODE=upgrade` asserts the opposite:
# --upgrade was passed and the committed pins were not staged.
FAKE_UV = """#!/usr/bin/env python3
import os, pathlib, sys
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
mode = os.environ.get("FAKE_UV_MODE", "pinned")
if mode == "upgrade":
    assert "--upgrade" in args, args
    assert not out.exists(), "upgrade mode staged the committed lock"
    out.write_text("fake==9.9.9\\n")
else:
    assert out.exists(), "uv got an empty -o file, so every pin is ignored"
    original = pathlib.Path("requirements.lock").read_bytes()
    assert out.read_bytes() == original, "the staged -o file is not the committed lock"
    out.write_bytes(original)
"""


def _fake_uv_tree(tmp_path: Path) -> Path:
    (tmp_path / "scripts" / "util").mkdir(parents=True)
    shutil.copyfile(LOCK_HELPER, tmp_path / "scripts" / "util" / LOCK_HELPER.name)
    shutil.copyfile(ROOT / "requirements.txt", tmp_path / "requirements.txt")
    shutil.copyfile(ROOT / "requirements.lock", tmp_path / "requirements.lock")
    fake = tmp_path / "uv"
    fake.write_text(FAKE_UV, encoding="utf-8")
    fake.chmod(0o755)
    return tmp_path


def _run_lock_helper(root: Path, *args: str, mode: str = "pinned"):
    env = {**os.environ, "PATH": f"{root}{os.pathsep}{os.environ['PATH']}", "FAKE_UV_MODE": mode}
    return subprocess.run(
        [sys.executable, str(root / "scripts" / "util" / LOCK_HELPER.name), *args],
        cwd=root, env=env, text=True, capture_output=True, timeout=60, check=False,
    )


def test_lock_regen_compiles_against_the_committed_pins(tmp_path):
    """An empty staging file makes uv upgrade every in-range pin (F1)."""
    root = _fake_uv_tree(tmp_path)
    result = _run_lock_helper(root)
    assert result.returncode == 0, result.stderr
    assert (root / "requirements.lock").read_bytes() == (
        ROOT / "requirements.lock"
    ).read_bytes(), "the default regeneration is not byte-identical to the committed lock"


def test_lock_regen_upgrade_is_an_explicit_opt_in(tmp_path):
    root = _fake_uv_tree(tmp_path)
    result = _run_lock_helper(root, "--upgrade", mode="upgrade")
    assert result.returncode == 0, result.stderr
    text = (root / "requirements.lock").read_text(encoding="utf-8")
    assert text.startswith("# Generated file - do not edit by hand.\n")
    assert "fake==9.9.9" in text
    assert text.count("# Generated file - do not edit by hand.") == 1


def test_lock_regen_rejects_an_unknown_flag_without_touching_the_lock(tmp_path):
    root = _fake_uv_tree(tmp_path)
    before = (root / "requirements.lock").read_bytes()
    result = _run_lock_helper(root, "--fresh")
    assert result.returncode == 2
    assert "unknown argument" in result.stderr
    assert (root / "requirements.lock").read_bytes() == before


def _lock_job() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]["lock"]


def test_ci_lock_job_never_upgrades_the_lock():
    runs = [str(step.get("run", "")) for step in _lock_job()["steps"]]
    regenerate = next(run for run in runs if "regen_requirements_lock.py" in run)
    assert "--upgrade" not in regenerate, (
        "the required lock job must prove the committed pins are reproducible; "
        "an --upgrade there turns any upstream release into a red unrelated PR"
    )


def test_the_lock_hash_gate_downloads_every_artifact():
    """`--dry-run` never downloads, so it can verify no hash at all (F3)."""
    steps = _lock_job()["steps"]
    step = next(
        step for step in steps
        if "hash" in str(step.get("name", "")).lower()
    )
    run = step["run"]
    assert "--dry-run" not in run, (
        "pip/uv --dry-run never fetches an artifact, so --require-hashes checks nothing"
    )
    assert "pip download" in run, (
        "the gate must fetch the locked artifacts so --require-hashes verifies them"
    )
    assert "--require-hashes" in run
    assert "-r requirements.lock" in run
    assert "uv pip install" not in run, (
        "the image installs with pip; prove the lock with pip, not uv"
    )


# ---------------------------------------------------------------------------
# Published image attestations, and release ordering.
# ---------------------------------------------------------------------------


def test_the_pushing_build_attests_provenance_and_an_sbom():
    build = _build_step(_workflow(DOCKER_PUBLISH)["jobs"]["build-and-push"])
    assert build["with"]["push"] is True
    assert build["with"]["provenance"] == "mode=max"
    assert build["with"]["sbom"] is True

    # The no-push CI build uses the Docker exporter (`load: true`), which drops
    # attestations; asking for them there would only slow it down.
    no_push = _build_step(_workflow(CI)["jobs"]["docker"])
    assert no_push["with"]["load"] is True
    assert "provenance" not in no_push["with"]
    assert "sbom" not in no_push["with"]


def test_the_release_is_created_only_after_the_image_publishes():
    publish = _workflow(DOCKER_PUBLISH)
    release = publish["jobs"]["release"]
    assert release["needs"] == "build-and-push", (
        "a failed image publish would leave a release claiming a version with no image"
    )
    assert "github.event.workflow_run.conclusion == 'success'" in str(release["if"])
    assert publish["jobs"]["build-and-push"]["outputs"]["digest"] == (
        "${{ steps.build.outputs.digest }}"
    )


# ---------------------------------------------------------------------------
# The release runbook must name the mirror and the public remote.
# ---------------------------------------------------------------------------


def test_release_runbook_documents_the_automatic_pipeline():
    document = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "### Releasing a version" in document
    section = document.split("### Releasing a version", 1)[1].split("\n### ", 1)[0]
    flat = " ".join(section.split())
    assert 'scripts/util/sync_github_tree.sh "' in section
    assert "github/main" in section
    assert "github" in section
    assert "origin" not in section, (
        "the release runbook must not send the operator to the private Gitea "
        "remote, where no GitHub workflow runs"
    )
    assert "CI" in section and "digest" in section
    assert "feat" in section and "BREAKING CHANGE" in section and "patch" in section
    assert "never tag local" in flat, (
        "the runbook must say releases are created by the workflow, not by hand"
    )
    # The release job re-checks the commit, so even a manual `release: true`
    # cannot mint a version CI has not verified. The runbook must say so, or an
    # operator will expect a dispatch to work for an untested commit.
    assert "re-verifies CI for the exact" in flat, (
        "the runbook must document the release-time CI re-verification"
    )
    assert "check runs" in flat
    assert "unverified commit" in flat
    assert "release: true" in flat
    # The release body has one upgrade-notes owner and fails closed without it.
    assert "docs/UPGRADING.md" in flat
    assert "Upgrade notes" in flat
    # A stable release target must be on the default branch; a branch commit is
    # published as sha- only, not released.
    assert "a target older than the latest release tag" in flat
    assert "the target is on no release lineage" in flat
    assert "refused for `release: true`" in flat
    assert "same-repo branch" in flat


def test_deployment_states_the_real_publish_and_deploy_limits():
    """The runbook must not overclaim what the pipeline guarantees."""
    document = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
    flat = " ".join(document.split())
    # L1: a dispatched sha is a full commit id, not a branch/tag name.
    assert "full 40-character lowercase hex commit id" in flat
    # M2: both paths verify the commit; only a verified one moves latest.
    assert "scripts/util/verify_ci.py --mode build" in flat
    assert "scripts/util/verify_ci.py --mode release" in flat
    # M1: only HTTP 404 means there is no previous release.
    assert "Only HTTP 404 from the releases API" in flat
    # M5: an unreadable head is a red run, not a silent latest skip.
    assert "fails the run instead of silently skipping `latest`" in flat
    # M3: --retry exists, and only for a tip with no release.
    assert "`--retry`" in flat
    assert "only when no release exists for the current mirror tip" in flat
    # L3: the env_file check covers both modes.
    assert "in **both** modes" in flat
    # L4: the 8080 default is unsafe off 8080, and update.sh has no default.
    assert "only correct when `PORT` is `8080`" in flat
    assert "MW_HEALTH_URL" in flat
    # L6: pinned inputs, but not a bit-for-bit rebuild.
    assert "not bit-for-bit reproducible" in flat
    assert "live Debian mirrors" in flat
    # L7: cancel-in-progress protects only the in-progress run.
    assert "cancels a *pending* run" in flat
    # L8: an older release needs a commit on the default branch.
    assert "Use a commit on the default branch" in flat
    # L9: no deployment-specific status sentence in a tracked guide.
    assert "4.2.4" not in document


def test_deployment_documents_the_snapshot_and_extra_key_rollback():
    """The tracked guide owns the save/restore and extra-key rollback procedure."""
    flat = " ".join((ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8").split())
    for phrase in (
        "Last-good config snapshot",
        ".git/modelwatcher-update.deployed.config",
        "config.pre-update",
        "extra keys the old image rejects",
        "MW_ALLOW_UNRECOVERABLE_ROLLBACK=1",
        "Failed-target backoff (both modes)",
        "**build** failure (before any stop) records nothing",
        "`notifications.push.max_per_source` is the concrete v1.2.6 example",
    ):
        assert phrase in flat, phrase
    # The helper must print both directions: the upgrade direction and the
    # rollback direction the old image rejects.
    assert 'print("add these keys before deploying:"' in flat
    assert 'print("extra keys the old image rejects:"' in flat
    # The snapshot is secret-bearing local state, not a world-readable copy.
    assert "mode `0700`" in flat
    assert "special bits dropped" in flat
    assert "keeps the live owner" in flat
