"""The public GitHub branch must mirror main's tree, deletions included.

The public branch is an orphan history rebuilt from main. A sync that only
copies files leaves a file deleted on main alive on the public branch, where CI
then runs a retired test against new code (observed: the split frontend contract
test kept failing on GitHub after it was deleted on main). This suite drives the
real script against a throwaway repo and bare remote.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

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
