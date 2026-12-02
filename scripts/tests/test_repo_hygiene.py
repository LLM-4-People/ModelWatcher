"""Repository hygiene gates: generated output stays out of source control.

The repo uses a whitelist .gitignore (`*` then explicit `!` negations), so any
new pattern that un-ignores a directory silently makes every artifact inside it
committable. These tests pin the artifacts that must never be committed, the
lockfile that CI needs, the documents that must stay tracked, the files the
Docker build context may not contain, and the owners CODEOWNERS may name.
"""
import fnmatch
import os
import posixpath
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False,
    )


GIT_REPO = _git("rev-parse", "--is-inside-work-tree").returncode == 0
requires_git = pytest.mark.skipif(not GIT_REPO, reason="not a git checkout")

# Every path here is produced by a build, by the running app, or by a package
# manager. A tracked copy would be a stale duplicate of the real owner.
GENERATED_PATHS = (
    "frontend/tailwind.min.css",  # npm run build:css, owned by the deployment host
    "data/metrics.db",  # runtime SQLite database
    "data/vapid_private.pem",  # generated push key
    "data/favicons/example.png",  # favicon cache
    "node_modules/playwright/package.json",  # installed dependencies
    "tests/.artifacts/perf-test.json",  # harness output
)


@requires_git
@pytest.mark.parametrize("path", GENERATED_PATHS)
def test_generated_paths_are_ignored(path):
    """A generated path must be ignored by .gitignore, file present or not."""
    result = _git("check-ignore", "--no-index", "-q", path)
    assert result.returncode == 0, (
        f"{path} is not ignored; a build or a run would make it committable"
    )


@requires_git
def test_no_generated_artifacts_are_tracked():
    """Even if a file was added before the ignore rule, it must not be tracked."""
    tracked = set(_git("ls-files", "-z").stdout.split("\0"))
    offenders = sorted(
        name for name in tracked
        if name.startswith(("data/", "node_modules/", "tests/.artifacts/"))
        or name.endswith((".pyc", ".pyo"))
        or name == "frontend/tailwind.min.css"
    )
    assert not offenders, f"generated artifacts are tracked: {offenders}"


@requires_git
def test_lockfile_is_tracked():
    """CI runs `npm ci` in the CSS stage and `--require-hashes` in the image."""
    tracked = set(_git("ls-files", "-z").stdout.split("\0"))
    assert "package-lock.json" in tracked
    assert "package.json" in tracked
    assert "requirements.lock" in tracked, (
        "requirements.lock must be tracked: the Docker build installs it with "
        "--require-hashes and the CI lock job rejects an untracked lock"
    )


# --- documents that must stay in the published tree -------------------------

# An agent/audit scratch root, not every /tmp use: the deploy scripts
# legitimately build their config check under /tmp, and tests use tmp_path.
# Spelled by concatenation so this gate does not itself contain the needle.
SCRATCH_ROOT = b"/tmp/" + b"open" + b"code"


@requires_git
def test_no_tracked_text_names_an_agent_scratch_path():
    """Provenance must survive after the scratch directory is deleted.

    R12-F11: a tracked test docstring named the round-8 audit scratch directory.
    A reviewer cannot reopen it, and it made the suite look dependent on a path
    that does not exist in the repository.
    """
    offenders = []
    for name in _git("ls-files", "-z").stdout.split("\0"):
        if not name:
            continue
        data = (ROOT / name).read_bytes()
        if b"\0" in data:
            continue
        if SCRATCH_ROOT in data:
            offenders.append(name)
    assert not offenders, f"tracked text names an agent scratch path: {offenders}"


@requires_git
def test_readme_and_every_doc_are_tracked():
    """A source-of-truth document must not be excluded by the whitelist."""
    tracked = set(_git("ls-files", "-z").stdout.split("\0"))
    docs = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "docs").glob("*.md"))
    assert docs, "docs/ holds no markdown files"
    missing = [name for name in ["README.md", *docs] if name not in tracked]
    assert not missing, f"tracked-doc set is incomplete: {missing}"


@requires_git
def test_agents_md_stays_local_and_the_policy_is_documented():
    """AGENTS.md carries internal host paths and the private-remote procedure.

    The GitHub mirror of this repository is public, so the briefing is a local
    operator document by design. The exclusion must be explicit, so a future
    whitelist edit does not publish it by accident.
    """
    policy = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "AGENTS.md is deliberately not tracked" in policy
    assert "docs/ARCHITECTURE.md" in policy

    tracked = set(_git("ls-files", "-z").stdout.split("\0"))
    assert "AGENTS.md" not in tracked
    assert _git("check-ignore", "-q", "AGENTS.md").returncode == 0


# --- Docker build context ---------------------------------------------------

# The largest legitimate context file is well under 1 MB; a Python core dump is
# ~205 MB. Anything above this budget is an accident, not source.
MAX_CONTEXT_FILE_BYTES = 16 * 1024 * 1024


def _dockerignore_patterns() -> list[str]:
    return [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _dockerignored(rel: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/"):
            base = pattern.rstrip("/")
            if rel == base or rel.startswith(base + "/"):
                return True
        elif any(ch in pattern for ch in "*?["):
            if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(posixpath.basename(rel), pattern):
                return True
        elif rel == pattern or rel.startswith(pattern + "/"):
            return True
    return False


def _docker_context() -> list[Path]:
    patterns = _dockerignore_patterns()
    files: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(ROOT):
        rel_dir = Path(dirpath).relative_to(ROOT).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = [
            name for name in dirnames
            if not _dockerignored(f"{rel_dir}/{name}" if rel_dir else name, patterns)
        ]
        for name in filenames:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if not _dockerignored(rel, patterns):
                files.append(Path(dirpath) / name)
    return files


@pytest.mark.parametrize("name", ["core", "core.12345"])
def test_core_dump_patterns_are_explicit_in_both_ignore_files(name):
    """kernel.core_pattern=core drops dumps in the working directory."""
    docker = _dockerignore_patterns()
    assert "core" in docker
    assert "core.*" in docker
    assert _dockerignored(name, docker)

    git_patterns = [
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "core" in git_patterns
    assert "core.*" in git_patterns


def test_docker_context_has_no_oversized_file():
    """A crash dump or a generated archive must never be uploaded with a build."""
    oversized = sorted(
        (path.relative_to(ROOT).as_posix(), path.stat().st_size)
        for path in _docker_context()
        if path.stat().st_size > MAX_CONTEXT_FILE_BYTES
    )
    assert not oversized, (
        f"files above the {MAX_CONTEXT_FILE_BYTES // (1024 * 1024)} MB context budget: "
        f"{oversized}"
    )


@pytest.mark.parametrize(
    "rel",
    [
        "config/app.yaml",
        "config/models.yaml",
        "config/audits.yaml",
        "data/metrics.db",
        ".env",
        ".env.local",
    ],
)
def test_dockerignore_excludes_deployment_secrets(rel):
    """The build context must never carry the live config or credentials.

    `config/*.yaml` is untracked and holds provider API keys, `data/` holds the
    live SQLite database and push keys, and `.env*` holds the compose secrets.
    The Dockerfile does not COPY them, but a build context is uploaded to the
    daemon (and to a remote builder) before any instruction runs.
    """
    assert _dockerignored(rel, _dockerignore_patterns()), (
        f"{rel} is sent in the Docker build context"
    )


DOCKERFILE_COPY = re.compile(r"^\s*(?:COPY|ADD)\s+(.+)$")


def _dockerfile_copy_sources() -> list[str]:
    sources: list[str] = []
    for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines():
        match = DOCKERFILE_COPY.match(line)
        if not match:
            continue
        # Drop flags (`--from=...`, `--chown=...`) and the destination.
        parts = [part for part in match.group(1).split() if not part.startswith("--")]
        sources.extend(parts[:-1])
    return sources


@pytest.mark.parametrize("rel", ["config/app.yaml", "data/metrics.db", ".env", ".env.local"])
def test_dockerfile_never_copies_a_secret_path(rel):
    for source in _dockerfile_copy_sources():
        base = source.rstrip("/")
        copies_everything = base in (".", "./")
        assert not (copies_everything or rel == base or rel.startswith(base + "/")), (
            f"Dockerfile COPY {source} would bake {rel} into the image"
        )


# --- CODEOWNERS -------------------------------------------------------------

ORG_SLUG = "LLM-4-People"
OWNER_RE = re.compile(r"^@[A-Za-z0-9][A-Za-z0-9-]*(/[A-Za-z0-9._-]+)?$")


def _codeowners_rules() -> list[tuple[str, list[str]]]:
    path = ROOT / ".github" / "CODEOWNERS"
    assert path.is_file(), "CODEOWNERS is missing; delete it deliberately or fix it"
    rules = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        parts = stripped.split()
        rules.append((parts[0], parts[1:]))
    return rules


def test_codeowners_never_names_a_bare_organization():
    """CODEOWNERS takes @user or @org/team; a bare org resolves to nobody."""
    for pattern, owners in _codeowners_rules():
        for owner in owners:
            assert owner.startswith("@"), f"{pattern}: {owner!r} is not a GitHub owner"
            assert OWNER_RE.match(owner), f"{pattern}: {owner!r} is not @user or @org/team"
            if "/" not in owner:
                assert owner[1:].lower() != ORG_SLUG.lower(), (
                    f"{pattern}: @{ORG_SLUG} is an organization, so no code owner is assigned"
                )


def test_codeowners_protects_itself():
    """The ownership policy is reviewed like any other change."""
    patterns = [pattern for pattern, owners in _codeowners_rules() if owners]
    assert "/.github/CODEOWNERS" in patterns


@requires_git
def test_codeowners_is_not_ignored():
    """CODEOWNERS has no file extension, so `!.github/**/*.*` alone misses it.

    While it is ignored the file exists only in the working directory: GitHub
    never receives it and every ownership rule in it is inert.
    """
    assert _git("check-ignore", "-q", ".github/CODEOWNERS").returncode != 0
