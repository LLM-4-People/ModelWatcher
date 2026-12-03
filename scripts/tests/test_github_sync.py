"""The public GitHub branch must mirror main's tree, deletions included.

The public branch is a separate mirror lineage rebuilt from main. A sync that only
copies files leaves a file deleted on main alive on the public branch, where CI
then runs a retired test against new code (observed: the split frontend contract
test kept failing on GitHub after it was deleted on main). This suite drives the
real script against a throwaway repo and bare remote.

Releases are automatic now: the sync commit's message is the bump input the
publish workflow classifies, and the workflow creates the release tag at the
commit it built. The script only mirrors the tree and pushes the branch; it
never creates or pushes a tag.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "util" / "sync_github_tree.sh"


def _run(args: list[str], cwd: Path, env: dict | None = None) -> str:
    result = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, f"{args}:\n{result.stdout}\n{result.stderr}"
    return result.stdout


def _git(repo: Path, *args: str) -> str:
    return _run(["git", *args], repo)


def _write(repo: Path, name: str, text: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _tree(ref: str, repo: Path) -> list[str]:
    return sorted(_git(repo, "ls-tree", "-r", "--name-only", ref).splitlines())


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "work"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    _write(repo, "keep.txt", "keep\n")
    _write(repo, "changed.txt", "old\n")
    _write(repo, "removed.txt", "delete me\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")

    # Orphan public history with a file that main later deletes and one that
    # only ever existed there.
    _git(repo, "checkout", "-q", "--orphan", "public")
    _git(repo, "rm", "-r", "--cached", "-q", ".")
    _write(repo, "keep.txt", "keep\n")
    _write(repo, "changed.txt", "old\n")
    _write(repo, "removed.txt", "delete me\n")
    _write(repo, "stale-only-on-public.txt", "stale\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "public base")

    _git(repo, "checkout", "-q", "main")
    (repo / "removed.txt").unlink()
    _write(repo, "changed.txt", "new\n")
    _write(repo, "added.txt", "added\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "delete removed, add added")

    bare = tmp_path / "remote.git"
    _run(["git", "init", "-q", "--bare", str(bare)], tmp_path)
    _git(repo, "remote", "add", "github", str(bare))
    _git(repo, "push", "-q", "github", "public:main")
    return repo, bare


def _script_env(tmp_path: Path) -> dict:
    return {
        **os.environ,
        "MAIN_REF": "main",
        "GITHUB_REMOTE": "github",
        "GITHUB_BRANCH": "main",
        "TMPDIR": str(tmp_path),
    }


def _remote_tree(bare: Path, tmp_path: Path) -> list[str]:
    return sorted(
        _run(["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "main"],
             tmp_path).splitlines()
    )


def test_sync_makes_the_public_tree_equal_to_main(tmp_path):
    repo, bare = _repo(tmp_path)
    before = _remote_tree(bare, tmp_path)
    assert "stale-only-on-public.txt" in before

    _run(["bash", str(SCRIPT), "test sync"], repo, _script_env(tmp_path))

    assert _remote_tree(bare, tmp_path) == _tree("main", repo)
    assert "removed.txt" not in _remote_tree(bare, tmp_path)
    assert "stale-only-on-public.txt" not in _remote_tree(bare, tmp_path)

    # A second sync with no local change must be a clean no-op with the same tip.
    tip = _run(["git", "--git-dir", str(bare), "rev-parse", "main"], tmp_path)
    _run(["bash", str(SCRIPT), "test sync"], repo, _script_env(tmp_path))
    assert _run(["git", "--git-dir", str(bare), "rev-parse", "main"], tmp_path) == tip


def test_dry_run_never_pushes(tmp_path):
    repo, bare = _repo(tmp_path)
    tip = _run(["git", "--git-dir", str(bare), "rev-parse", "main"], tmp_path)

    output = _run(["bash", str(SCRIPT), "--dry-run"], repo, _script_env(tmp_path))

    assert "tree matches main" in output
    assert _run(["git", "--git-dir", str(bare), "rev-parse", "main"], tmp_path) == tip


def test_refuses_a_dirty_tree(tmp_path):
    repo, _ = _repo(tmp_path)
    _write(repo, "dirty.txt", "x\n")
    result = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"], cwd=repo,
        env=_script_env(tmp_path), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode != 0
    assert "not clean" in result.stderr


def _bare(bare: Path, tmp_path: Path, *args: str) -> str:
    return _run(["git", "--git-dir", str(bare), *args], tmp_path).strip()


def test_sync_never_creates_a_tag_on_either_remote(tmp_path):
    """Tags belong to the publish workflow at the exact commit it built."""
    repo, bare = _repo(tmp_path)
    result = subprocess.run(
        ["bash", str(SCRIPT), "feat: add automatic releases"],
        cwd=repo, env=_script_env(tmp_path), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert _bare(bare, tmp_path, "tag", "--list") == ""
    assert _git(repo, "tag", "--list") == ""


def test_help_advertises_no_tagging_step(tmp_path):
    """Tagging belongs to the publish workflow, so the mirror script offers none."""
    repo, _ = _repo(tmp_path)
    result = subprocess.run(
        ["bash", str(SCRIPT), "--help"],
        cwd=repo, env=_script_env(tmp_path), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "tag" not in result.stdout.lower()
    assert "--retry" in result.stdout


def test_unchanged_tree_is_a_no_op_with_an_honest_message(tmp_path):
    """A second sync must not claim a push it did not make."""
    repo, bare = _repo(tmp_path)
    _run(["bash", str(SCRIPT), "fix: sync"], repo, _script_env(tmp_path))
    tip = _bare(bare, tmp_path, "rev-parse", "main")

    output = _run(["bash", str(SCRIPT), "fix: sync again"], repo, _script_env(tmp_path))

    assert _bare(bare, tmp_path, "rev-parse", "main") == tip
    assert "already up to date" in output
    assert "pushed" not in output


def test_retry_moves_the_ref_when_the_tree_is_unchanged(tmp_path):
    """A message-only correction needs a new commit for GitHub to run CI."""
    repo, bare = _repo(tmp_path)
    _run(["bash", str(SCRIPT), "feat: first release"], repo, _script_env(tmp_path))
    tip = _bare(bare, tmp_path, "rev-parse", "main")

    output = _run(
        ["bash", str(SCRIPT), "--retry", "fix: retry the flaky run"],
        repo, _script_env(tmp_path),
    )

    new_tip = _bare(bare, tmp_path, "rev-parse", "main")
    assert new_tip != tip
    assert _bare(bare, tmp_path, "rev-list", "--count", f"{tip}..{new_tip}") == "1"
    assert _bare(bare, tmp_path, "log", "-1", "--format=%s", "main") == (
        "fix: retry the flaky run"
    )
    assert _remote_tree(bare, tmp_path) == _tree("main", repo)
    assert "pushed" in output


def test_retry_does_not_add_a_second_commit_when_the_tree_changed(tmp_path):
    """`--retry` is the fallback, not an extra empty commit on every sync."""
    repo, bare = _repo(tmp_path)
    _run(["bash", str(SCRIPT), "feat: first release"], repo, _script_env(tmp_path))
    tip = _bare(bare, tmp_path, "rev-parse", "main")
    _write(repo, "new.txt", "new\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "local change")

    _run(["bash", str(SCRIPT), "--retry", "fix: mirror"], repo, _script_env(tmp_path))

    new_tip = _bare(bare, tmp_path, "rev-parse", "main")
    assert _bare(bare, tmp_path, "rev-list", "--count", f"{tip}..{new_tip}") == "1"


def test_the_sync_message_is_the_release_input(tmp_path):
    """The operator controls the bump through the mirrored commit's subject."""
    repo, bare = _repo(tmp_path)
    result = subprocess.run(
        ["bash", str(SCRIPT), "feat: add automatic releases"],
        cwd=repo, env=_script_env(tmp_path), capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert _bare(bare, tmp_path, "log", "-1", "--format=%s", "main") == (
        "feat: add automatic releases"
    )


FAKE_GIT = """#!/usr/bin/env bash
case " $* " in
  *" __STAGE__ "*)
    printf '%s\\n' "fatal: unable to access 'https://user:SECRET-USER@invalid.invalid/private/SECRET-PATH/repo.git?token=SECRET-QUERY': SSL certificate problem" >&2
    exit 128
    ;;
esac
exec __REAL_GIT__ "$@"
"""


def _failing_git(tmp_path: Path, stage: str) -> Path:
    bindir = tmp_path / "fake-git"
    bindir.mkdir()
    shim = bindir / "git"
    shim.write_text(
        FAKE_GIT.replace("__STAGE__", stage).replace(
            "__REAL_GIT__", shutil.which("git") or "/usr/bin/git"
        )
    )
    shim.chmod(0o755)
    return bindir


@pytest.mark.parametrize("stage", ["fetch", "push"])
def test_git_stderr_is_scrubbed_for_fetch_and_push(tmp_path, stage):
    """Both network calls echo the remote on failure; neither may leak it."""
    repo, _ = _repo(tmp_path)
    bindir = _failing_git(tmp_path, stage)
    env = _script_env(tmp_path)
    env["PATH"] = f"{bindir}:{env['PATH']}"

    result = subprocess.run(
        ["bash", str(SCRIPT), "fix: sync"], cwd=repo, env=env,
        capture_output=True, text=True, timeout=120,
    )

    assert result.returncode != 0, result.stdout
    combined = result.stdout + result.stderr
    for secret in ("SECRET-USER", "SECRET-PATH", "SECRET-QUERY"):
        assert secret not in combined
    assert "https://invalid.invalid" in result.stderr


def test_requires_a_git_identity(tmp_path):
    repo, _ = _repo(tmp_path)
    for key in ("user.name", "user.email"):
        _git(repo, "config", "--unset", key)
    home = tmp_path / "empty-home"
    home.mkdir()
    env = {
        **_script_env(tmp_path),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    for name in (
        "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
    ):
        env.pop(name, None)

    result = subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"], cwd=repo,
        env=env, capture_output=True, text=True, timeout=120,
    )

    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "configure user.name and user.email" in result.stderr
    assert "Author identity unknown" not in result.stderr


def test_the_public_branch_is_documented_as_a_mirror_lineage():
    """The public branch shares early history; it is not an orphan history.

    The live mirror shares `main`'s root and early clean commits, then grows by
    one commit per sync. Calling it an orphan (or a single-commit history) made
    the handoff describe a repository that does not exist; the mechanism itself
    was always one commit on the previous public tip, which the tests above
    pin. Every operator-facing description must name that lineage, and no
    documentation page may revive the orphan wording.
    """
    root = Path(__file__).resolve().parents[2]
    described = {
        "scripts/util/sync_github_tree.sh": SCRIPT.read_text(encoding="utf-8")[:1200],
        "docs/DEPLOYMENT.md": (root / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8"),
        "docs/DEVELOPMENT.md": (root / "docs" / "DEVELOPMENT.md").read_text(encoding="utf-8"),
        "scripts/README.md": (root / "scripts" / "README.md").read_text(encoding="utf-8"),
    }
    for name, text in described.items():
        assert "mirror lineage" in text, f"{name} does not name the public mirror lineage"
    scanned = {
        **described,
        **{
            f"docs/{path.name}": path.read_text(encoding="utf-8")
            for path in sorted((root / "docs").glob("*.md"))
        },
    }
    for name, text in scanned.items():
        assert "orphan branch" not in text.lower(), (
            f"{name} calls the public branch an orphan"
        )
