"""Release upgrade notes are one owner and cannot be omitted.

``docs/UPGRADING.md`` carries one section per released version. The release job
renders the section for the computed tag and fails when it is missing or empty,
so a release that adds a required config key or tightens an admission bound
cannot publish without telling the operator. These tests pin the parser, the
missing-section refusal, the section order, the renderer, and the contract that
the section for a release names every required key its example gained.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "util" / "next_version.py"
UPGRADING = ROOT / "docs" / "UPGRADING.md"

sys.path.insert(0, str(ROOT))
from backend.config_validation import APP_KEYS  # noqa: E402


def _module():
    spec = importlib.util.spec_from_file_location("next_version_upgrade", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


NV = _module()


def _required_paths() -> set[str]:
    """Every required dotted leaf from the one key-vocabulary owner."""
    paths: set[str] = set()
    for prefix, spec in APP_KEYS.items():
        for name in spec.required:
            paths.add(name if prefix == "root" else f"{prefix}.{name}")
    return paths


def _flatten(document, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    if isinstance(document, dict):
        for key, value in document.items():
            dotted = f"{prefix}.{key}" if prefix else str(key)
            keys.add(dotted)
            keys |= _flatten(value, dotted)
    return keys


def _example_at(rev: str) -> dict:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{rev}:config/app.yaml.example"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"release tag {rev} is not available in this checkout")
    return yaml.safe_load(result.stdout)


def _section(tag: str) -> str:
    return NV.parse_upgrade_notes(UPGRADING.read_text(encoding="utf-8"))[tag]


def test_upgrade_sections_are_newest_first_and_include_the_next_release():
    sections = NV.parse_upgrade_notes(UPGRADING.read_text(encoding="utf-8"))
    versions = [tuple(int(part) for part in tag.lstrip("v").split(".")) for tag in sections]
    assert versions == sorted(versions, reverse=True), list(sections)
    assert "v1.2.7" in sections, "the next release has no upgrade-notes section"
    assert "v1.2.6" in sections, "the published v1.2.6 release has no upgrade-notes section"


@pytest.mark.parametrize(
    ("tag", "document", "needle"),
    [
        ("v9.9.9", "## v1.0.0\n\nNo upgrade action required.\n", "has no '## v9.9.9'"),
        ("v1.0.0", "## v1.0.0\n\n   \n", "is empty"),
    ],
)
def test_a_missing_or_empty_section_fails_the_release(tag, document, needle):
    with pytest.raises(NV.VersionError, match=needle):
        NV.upgrade_section(tag, document)


def test_a_no_impact_patch_states_it_explicitly():
    document = "# Upgrade notes\n\n## v1.0.5\n\nNo upgrade action required.\n"
    assert NV.upgrade_section("v1.0.5", document) == "No upgrade action required."


def test_render_notes_appends_the_upgrade_section_before_the_artifact_block():
    notes = NV.render_notes(
        "v1.0.5",
        "v1.0.4",
        [NV.Commit("fix: repair the poller")],
        image="ghcr.io/example/app@sha256:" + "a" * 64,
        commit="0123456789abcdef0123456789abcdef01234567",
        run_url="https://example.test/run/1",
        upgrade_notes="Add `metrics.new_key` before upgrading.",
    )
    assert "### Upgrade notes" in notes
    assert "Add `metrics.new_key` before upgrading." in notes
    assert notes.index("### Upgrade notes") < notes.index("---")
    assert notes.index("### Fixes") < notes.index("### Upgrade notes")


def test_the_default_upgrade_notes_owner_is_the_tracked_document():
    assert NV._default_upgrading_file() == UPGRADING


def test_each_release_section_names_every_required_key_its_example_gained():
    """The v1.2.6 section must name the key v1.2.5 lacked, derived from owners."""
    required = _required_paths()
    for previous_rev, release_rev, tag in (
        ("v1.2.5", "v1.2.6", "v1.2.6"),
        ("v1.2.6", "HEAD", "v1.2.7"),
    ):
        previous = _flatten(_example_at(previous_rev))
        release = _flatten(_example_at(release_rev))
        added_required = (release - previous) & required
        section = _section(tag)
        missing = sorted(key for key in added_required if key not in section)
        assert not missing, (
            f"docs/UPGRADING.md {tag} does not name the new required keys {missing}"
        )


# --- the release job path: next_version renders the section -----------------


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "file.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "tag", "v1.0.4")
    (repo / "file.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "fix: repair the poller")
    return repo


def _run(repo: Path, upgrading: Path, *args: str):
    return subprocess.run(
        [
            sys.executable, str(SCRIPT), "--repo", str(repo),
            "--upgrading-file", str(upgrading), *args,
        ],
        capture_output=True, text=True, timeout=60, check=False,
        env={**os.environ},
    )


def test_cli_renders_the_section_for_the_computed_tag(tmp_path):
    repo = _repo(tmp_path)
    upgrading = tmp_path / "UPGRADING.md"
    upgrading.write_text(
        "## v1.0.4\n\nNo upgrade action required.\n\n"
        "## v1.0.5\n\n`metrics.new_key` is now required.\n",
        encoding="utf-8",
    )
    notes = tmp_path / "notes.md"
    result = _run(repo, upgrading, "--notes-file", str(notes))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v1.0.5"
    body = notes.read_text(encoding="utf-8")
    assert "### Upgrade notes" in body
    assert "`metrics.new_key` is now required." in body


def test_cli_fails_when_the_computed_tag_has_no_section(tmp_path):
    repo = _repo(tmp_path)
    upgrading = tmp_path / "UPGRADING.md"
    upgrading.write_text("## v1.0.4\n\nNo upgrade action required.\n", encoding="utf-8")
    result = _run(repo, upgrading)
    assert result.returncode == 1
    assert "has no '## v1.0.5' upgrade-notes section" in result.stderr


def test_cli_fails_when_the_upgrade_notes_file_is_missing(tmp_path):
    repo = _repo(tmp_path)
    result = _run(repo, tmp_path / "missing-UPGRADING.md")
    assert result.returncode == 1
    assert "cannot read upgrade notes" in result.stderr
