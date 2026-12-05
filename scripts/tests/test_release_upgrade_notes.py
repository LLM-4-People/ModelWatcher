"""Release upgrade notes and the CI job that runs their gate.

``docs/UPGRADING.md`` declares a v1.2.6 history start and carries every section
from that point newest-first, with the newest section for the untagged next
release. The release job renders the section for the computed tag and fails
when it is missing or empty, so a release that adds a required config key or
tightens an admission bound cannot publish without telling the operator. These
tests pin the parser, the missing-section refusal, the section order and start
point, the renderer, the cumulative next-release notes, the contract that a
released section names every required key its own tag's example gained, and the
CI job that supplies the history and browser those gates need.
"""
from __future__ import annotations

import ast
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import _workflow_invocations as wi
import conftest
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "util" / "next_version.py"
UPGRADING = ROOT / "docs" / "UPGRADING.md"
CI = ROOT / ".github" / "workflows" / "ci.yml"
DEV_REQUIREMENTS = ROOT / "requirements-dev.txt"
PACKAGE_LOCK = ROOT / "package-lock.json"
S4_RENDERED = "scripts/tests/test_frontend_round30_s4_rendered.py"
BROWSER_RENDERED = "scripts/tests/test_frontend_round31_s4_rendered.py"
BROWSER_RENDERED_CASE = "test_a_fast_first_page_paints_a_bound_load_more"
BROWSER_COMMAND = "python -m playwright install --with-deps chromium"
DEPLOYMENT = ROOT / "docs" / "DEPLOYMENT.md"

# The CI `python` checkout is shallow, so release tags are often absent there.
# These are the migration ceilings of the two releases that own the pre-v43
# rollback pair; when the tags are present the test derives and checks them.
RELEASE_SCHEMA_CEILINGS = {"v1.2.3": 42, "v1.2.4": 43}
CLI_SCOPE = (
    "The release workflow releases only the current default-branch lineage: "
    "an older-than-latest target is refused by `next_version.py`, and "
    "`--since <ancestor>` is a manual CLI recovery, not a workflow input. "
    "The supported forward path is to merge the commit onto the default branch."
)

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


def _example_at(rev: str, root: Path = ROOT) -> dict:
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"{rev}:config/app.yaml.example"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode != 0:
        message = (
            f"release tag {rev} is not available in this checkout; the release "
            "gate needs its config/app.yaml.example (CI checks out with "
            "fetch-depth: 0 so the tags and history are present)"
        )
        if os.environ.get("MW_RELEASE") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return yaml.safe_load(result.stdout)


def _has_tag(tag: str, root: Path = ROOT) -> bool:
    """Whether *tag* is a real tag in *root*, not a branch or revision."""
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet",
         f"refs/tags/{tag}^{{commit}}"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    return result.returncode == 0


def _section_pairs(sections: dict[str, str], tag_exists=_has_tag):
    """Adjacent ``(previous_tag, release_rev, tag)`` pairs from the sections.

    A released section is always checked against its own tag, so a later
    required key cannot be blamed on an already-published section. Only the
    newest section may still be untagged; that one compares HEAD with the
    newest release tag. A missing tag on an older section is left to
    ``_example_at``, which fails in release mode instead of skipping.
    """
    tags = list(sections)
    for index, tag in enumerate(tags[:-1]):
        previous_tag = tags[index + 1]
        if tag_exists(tag):
            release_rev = tag
        elif index == 0:
            release_rev = "HEAD"
        else:
            release_rev = tag
        yield previous_tag, release_rev, tag


def _key_gap_errors(sections: dict[str, str], required: set[str],
                    example_at=_example_at, tag_exists=_has_tag):
    """Every section whose example gained a required key does not name it."""
    problems: list[tuple[str, list[str]]] = []
    for previous_tag, release_rev, tag in _section_pairs(sections, tag_exists):
        previous = _flatten(example_at(previous_tag))
        release = _flatten(example_at(release_rev))
        added_required = (release - previous) & required
        missing = sorted(key for key in added_required if key not in sections[tag])
        if missing:
            problems.append((tag, missing))
    return problems


def _version(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag.lstrip("v").split("."))


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def _section(version: str) -> str:
    """The checked-in section body for one release version."""
    return NV.parse_upgrade_notes(UPGRADING.read_text(encoding="utf-8"))[version]


def _released_tags() -> list[str]:
    """The real release tags, or none in the shallow CI checkout."""
    result = subprocess.run(
        ["git", "-C", str(ROOT), "tag", "--list", "v*"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode != 0:
        return []
    return [
        line.strip() for line in result.stdout.splitlines()
        if re.fullmatch(r"v\d+\.\d+\.\d+", line.strip())
    ]


def _migration_ceiling(rev: str) -> int | None:
    """The newest schema version in ``rev:backend/migrations.py``, when present."""
    result = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{rev}:backend/migrations.py"],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode != 0:
        return None
    versions = [
        int(value) for value in re.findall(
            r"^\s*\((\d+),\s*\"[a-z0-9_]+\"", result.stdout, re.M)
    ]
    return max(versions) if versions else None


def test_upgrade_notes_declare_the_history_start_and_the_untagged_next_release():
    """The intro's start point is the oldest section; the newest is unreleased."""
    document = UPGRADING.read_text(encoding="utf-8")
    sections = NV.parse_upgrade_notes(document)
    tags = sorted(sections, key=_version)
    match = re.search(r"\*\*History start:\*\*\s*(v\d+\.\d+\.\d+)", document)
    assert match, "docs/UPGRADING.md no longer declares its history start"
    start = match.group(1)
    assert start == tags[0], (
        f"UPGRADING history starts at {start} but its oldest section is {tags[0]}")
    assert all(_version(tag) >= _version(start) for tag in tags), tags
    assert "untagged next release" in " ".join(document.split())

    released = _released_tags()
    if released:
        highest = max(released, key=_version)
        newest = tags[-1]
        assert _version(newest) > _version(highest), (
            f"newest section {newest} is not after the latest tag {highest}")
        assert newest not in released, f"{newest} is already tagged"


def test_next_release_section_is_cumulative_for_older_upgrades():
    """A <=v1.2.5 reader sees the v1.2.4 schema and the v1.2.6 required key."""
    section = " ".join(_section("v1.2.7").split())
    for claim in (
        "v1.2.4", "schema v43", "marker-only", "cold_encoding_v2",
        "pre-v43 schema-42 pair", "notifications.push.max_per_source", "v1.2.6",
    ):
        assert claim in section, f"the v1.2.7 cumulative note lost {claim!r}"


def test_rollback_below_v124_names_the_pre_v43_schema_42_pair():
    """A v1.2.3 image supports schema 42, so a v43 pair is refused at boot."""
    section = " ".join(_section("v1.2.6").split())
    assert re.search(
        r"Rolling back below v1\.2\.4.{0,200}?pre-v43 schema-42 pair", section), section
    assert "schema v43)" not in section
    assert RELEASE_SCHEMA_CEILINGS["v1.2.3"] == 42
    assert RELEASE_SCHEMA_CEILINGS["v1.2.4"] == 43
    for rev, expected in RELEASE_SCHEMA_CEILINGS.items():
        derived = _migration_ceiling(rev)
        if derived is not None:
            assert derived == expected, f"{rev} migration ceiling {derived} != {expected}"


def test_upgrade_and_deploy_scope_older_releases_to_the_cli():
    """Both documents give the workflow-vs-CLI answer for older targets."""
    for path in (UPGRADING, DEPLOYMENT):
        assert CLI_SCOPE in _flat(path), f"{path.name} lost the CLI-only scope"
    deployment = _flat(DEPLOYMENT)
    assert "gh workflow run docker-publish.yml -f sha=<commit>" in deployment
    assert "-f sha=<commit> -f release=true" not in deployment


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


@pytest.mark.parametrize(
    ("document", "needle"),
    [
        (
            "## v1.0.5\n\n<!-- TODO: write the operator warning before shipping -->\n",
            "is empty after removing HTML comments",
        ),
        (
            "# Upgrade notes\n\nWrite a section like this:\n\n"
            "```markdown\n## v1.0.5\n\nNo upgrade action required.\n```\n",
            "has no '## v1.0.5'",
        ),
        (
            "## v1.0.5\n\nAdd `metrics.new_key` before upgrading.\n\n"
            "## v1.0.5\n\n<!-- superseded -->\n",
            "duplicate '## v1.0.5'",
        ),
        (
            "## v1.0.5\n\n```markdown\n## v1.0.6\n\nNo upgrade action required.\n",
            "unclosed fenced code block",
        ),
    ],
)
def test_markdown_aware_parser_refuses_invisible_or_duplicate_sections(document, needle):
    """Comments, fenced examples, duplicates, and an unclosed fence fail closed."""
    with pytest.raises(NV.VersionError, match=needle):
        NV.upgrade_section("v1.0.5", document)


def test_a_heading_inside_an_html_comment_is_not_a_section():
    """A commented-out old section must not win over the real warning."""
    document = (
        "## v1.0.5\n\nAdd `metrics.new_key` before upgrading.\n\n"
        "<!--\n## v1.0.5\n\nOld section kept for history.\n-->\n"
    )
    sections = NV.parse_upgrade_notes(document)
    assert list(sections) == ["v1.0.5"]
    assert sections["v1.0.5"].startswith("Add `metrics.new_key`")
    assert "Old section kept for history." not in sections["v1.0.5"].split("<!--")[0]


def test_fenced_examples_do_not_end_or_create_sections():
    """A fence in one section is body text, and a heading inside it is ignored."""
    document = (
        "# Upgrade notes\n\n"
        "## v1.0.6\n\nOlder release.\n\n"
        "```markdown\n## v9.9.9\n```\n\n"
        "## v1.0.5\n\nNo upgrade action required.\n"
    )
    sections = NV.parse_upgrade_notes(document)
    assert list(sections) == ["v1.0.6", "v1.0.5"]
    assert "v9.9.9" not in sections
    assert sections["v1.0.6"] == "Older release.\n\n```markdown\n## v9.9.9\n```"
    # A normal section is byte-identical: no fence or comment processing leaks
    # into the body that render_notes copies.
    assert sections["v1.0.5"] == "No upgrade action required."


VALID_HEADING_FORMS = [
    "## v1.0.5",
    "  ## v1.0.5",
    "   ## v1.0.5",
    "## v1.0.5 ##",
    "## v1.0.5 ###",
    "## v1.0.5 ## ",
    "##  v1.0.5",
    "##\tv1.0.5",
    "## v1.0.5\t",
]

INVALID_HEADING_FORMS = [
    "    ## v1.0.5",   # four leading spaces is an indented code block
    "##v1.0.5",        # no space after the hashes
    "### v1.0.5",      # level 3
    "## v1.0.5#",      # closing hashes need a separating space
    "## v1.0.5 ## extra",
    "## v01.0.5",
    "\t## v1.0.5",
]


@pytest.mark.parametrize("heading", VALID_HEADING_FORMS)
def test_valid_commonmark_atx_headings_are_sections(heading):
    document = f"{heading}\n\nNo upgrade action required.\n"
    assert NV.parse_upgrade_notes(document) == {
        "v1.0.5": "No upgrade action required."
    }


@pytest.mark.parametrize("heading", INVALID_HEADING_FORMS)
def test_non_atx_forms_are_not_sections(heading):
    document = f"{heading}\n\nNo upgrade action required.\n"
    assert NV.parse_upgrade_notes(document) == {}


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
    """Every released section names the keys its tag's example gained."""
    sections = NV.parse_upgrade_notes(UPGRADING.read_text(encoding="utf-8"))
    problems = _key_gap_errors(sections, _required_paths())
    assert not problems, "; ".join(
        f"docs/UPGRADING.md {tag} does not name the new required keys {missing}"
        for tag, missing in problems
    )


def test_the_newest_section_does_not_default_a_required_websocket_key():
    """A required key refuses the boot when absent, so "N by default" is false."""
    sections = NV.parse_upgrade_notes(UPGRADING.read_text(encoding="utf-8"))
    newest = max(sections, key=_version)
    section = " ".join(sections[newest].split())
    required = APP_KEYS["websocket"].required
    assert required, "the websocket KeySpec no longer declares required keys"
    defaulted = [
        name for name in required
        if re.search(
            rf"`(?:websocket\.)?{re.escape(name)}`[^.;]{{0,80}}?\bby default\b",
            section,
        )
    ]
    assert not defaulted, (
        f"docs/UPGRADING.md {newest} calls required websocket keys defaulted: "
        f"{defaulted}"
    )


def test_upgrade_and_deploy_agree_on_unbound_snapshot_adoption():
    """An unbound pre-v1.2.7 snapshot is adopted only when the target loads it."""
    sections = NV.parse_upgrade_notes(UPGRADING.read_text(encoding="utf-8"))
    newest = max(sections, key=_version)
    upgrading = " ".join(sections[newest].split())
    deployment = _flat(DEPLOYMENT)
    old_claim = re.compile(r"stale or unbound[^.]*?never trusted")
    for label, text in (("UPGRADING.md", upgrading), ("DEPLOYMENT.md", deployment)):
        assert not old_claim.search(text), (
            f"docs/{label} still says a stale or unbound snapshot is never trusted"
        )
    assert "stale snapshot is never trusted" in upgrading, (
        "the newest upgrade notes must say a stale snapshot is never trusted"
    )
    adoption = re.compile(r"unbound.{0,160}?adopted only when the rollback target")
    for label, text in (("UPGRADING.md", upgrading), ("DEPLOYMENT.md", deployment)):
        assert adoption.search(text), (
            f"docs/{label} does not say an unbound snapshot is adopted only "
            "when the rollback target loads it"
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


def _example_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "example-repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    return repo


def _commit_example(repo: Path, metrics: dict, message: str,
                    tag: str | None = None) -> None:
    target = repo / "config" / "app.yaml.example"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump({"metrics": metrics}), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", message)
    if tag:
        _git(repo, "tag", tag)


def _shallow_clone(tmp_path: Path) -> Path:
    """A CI-shaped checkout: the tagged commit exists but its tag does not."""
    source = _example_repo(tmp_path)
    _commit_example(source, {"old": 1}, "released", tag="v1.2.6")
    _commit_example(source, {"old": 2}, "after the tag")
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", "--branch", "main",
         source.as_uri(), str(shallow)],
        check=True, capture_output=True, text=True, timeout=60,
    )
    return shallow


def test_a_released_section_is_bound_to_its_tag_not_head(tmp_path):
    """A later required key belongs to HEAD/newest, never to v1.2.7."""
    repo = _example_repo(tmp_path)
    _commit_example(repo, {"old": 1}, "v1.2.6", tag="v1.2.6")
    _commit_example(repo, {"old": 2}, "v1.2.7", tag="v1.2.7")
    _commit_example(repo, {"old": 2, "future_key": 3}, "add a required key")
    sections = {
        "v1.2.8": "`metrics.future_key` is now required.",
        "v1.2.7": "No upgrade action required.",
        "v1.2.6": "No upgrade action required.",
    }
    problems = _key_gap_errors(
        sections, {"metrics.future_key"},
        lambda rev: _example_at(rev, repo),
        lambda tag: _has_tag(tag, repo),
    )
    assert problems == [], problems

    sections["v1.2.8"] = "No upgrade action required."
    assert _key_gap_errors(
        sections, {"metrics.future_key"},
        lambda rev: _example_at(rev, repo),
        lambda tag: _has_tag(tag, repo),
    ) == [("v1.2.8", ["metrics.future_key"])]


def test_a_checkout_without_the_release_tag_fails_release_mode(
        tmp_path, monkeypatch):
    monkeypatch.setenv("MW_RELEASE", "1")
    try:
        with pytest.raises(pytest.fail.Exception, match=r"v1\.2\.6.*fetch-depth"):
            _example_at("v1.2.6", _shallow_clone(tmp_path))
    except pytest.skip.Exception:
        pytest.fail("MW_RELEASE=1 skipped the missing tag instead of failing")


def test_a_checkout_without_the_release_tag_skips_outside_release_mode(
        tmp_path, monkeypatch):
    monkeypatch.delenv("MW_RELEASE", raising=False)
    with pytest.raises(pytest.skip.Exception, match=r"v1\.2\.6"):
        _example_at("v1.2.6", _shallow_clone(tmp_path))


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


# --- the CI job that supplies the gate's history and browser ---------------


def _workflow() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _workflow()["jobs"]["python"]["steps"]


def _pins() -> dict[str, str]:
    pins = {}
    for line in DEV_REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, _, version = line.partition("==")
            pins[name.lower()] = version
    return pins


_FAKE_BROWSER = """\
import contextlib


class _Chromium:
    def launch(self, **kwargs):
        raise RuntimeError("no chromium installed")


class _Playwright:
    chromium = _Chromium()


@contextlib.contextmanager
def sync_playwright():
    yield _Playwright()
"""


def _fake_playwright(tmp_path: Path, *, browser: bool) -> Path:
    """A fake `playwright`: absent sync_api, or one whose Chromium is missing."""
    package = tmp_path / "fake-pw"
    module = package / "playwright"
    module.mkdir(parents=True)
    (module / "__init__.py").write_text("", encoding="utf-8")
    if browser:
        (module / "sync_api.py").write_text(_FAKE_BROWSER, encoding="utf-8")
    return package


def _run_rendered(tmp_path: Path, *, module: str = S4_RENDERED,
                  browser: bool = False, release: bool = False,
                  select: str | None = None,
                  extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_fake_playwright(tmp_path, browser=browser))
    if release:
        env["MW_RELEASE"] = "1"
    else:
        env.pop("MW_RELEASE", None)
    args = [
        sys.executable, "-m", "pytest", module, *extra,
        "-c", "pyproject.toml", "--confcutdir", "scripts/tests",
        "-q", "-o", "addopts=", "-rs",
    ]
    if select:
        args.extend(["-k", select])
    return subprocess.run(
        args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=180,
    )


def test_the_python_checkout_carries_the_release_tags():
    checkout = _steps()[0]
    assert checkout["uses"] == wi.CHECKOUT_ACTION
    assert checkout["with"]["fetch-depth"] == 0, (
        "the upgrade-notes contract reads config/app.yaml.example at an older "
        "release tag; actions/checkout defaults to depth 1 with no tags"
    )


def test_the_python_job_installs_the_pinned_browser_before_the_suite():
    lock = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))
    node_version = lock["packages"]["node_modules/playwright"]["version"]
    assert _pins()["playwright"] == node_version

    runs = [step.get("run", "") for step in _steps()]
    browser = runs.index(BROWSER_COMMAND)
    suite = runs.index(wi.REQUIRED_CI_PYTEST_COMMAND)
    assert browser < suite, "Chromium is installed after the rendered suite"


def test_the_python_job_needs_no_s5_fixture_url():
    assert "MW_S5_URL" not in CI.read_text(encoding="utf-8"), (
        "the rendered S5 fixture must be self-contained; the CI job may not "
        "depend on an external MW_S5_URL"
    )


def test_the_python_step_list_is_pinned_and_rejects_insert_delete_reorder():
    document = _workflow()
    assert wi.required_ci_jobs_errors(document) == []
    count = len(wi.REQUIRED_PYTHON_STEP_PINS)

    inserted = copy.deepcopy(document)
    inserted["jobs"]["python"]["steps"].insert(
        3, {"name": "Prune the contract guard",
            "run": "find scripts/tests -name 'test_pytest_config.py' -delete"})
    errors = wi.required_ci_jobs_errors(inserted)
    assert any(f"exactly {count} steps" in error for error in errors), errors

    deleted = copy.deepcopy(document)
    deleted["jobs"]["python"]["steps"].pop()
    errors = wi.required_ci_jobs_errors(deleted)
    assert any(f"exactly {count} steps" in error for error in errors), errors

    reordered = copy.deepcopy(document)
    steps = reordered["jobs"]["python"]["steps"]
    steps[3], steps[4] = steps[4], steps[3]
    errors = wi.required_ci_jobs_errors(reordered)
    assert any("does not match the shipped step" in error for error in errors), errors


BROWSER_FIXTURES = frozenset({"browser", "base_url", "page"})
RENDERED_IMPORT_OWNERS = ("_frontend_fixture", "playwright")
TESTS_DIR = ROOT / "scripts" / "tests"


def _dotted_name(node: ast.AST) -> str:
    """The dotted source name of a Name/Attribute chain, or an empty string."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(node.id)
    return ".".join(reversed(parts))


def _is_rendered_module_name(name: str) -> bool:
    return any(
        name == owner or name.startswith(owner + ".")
        for owner in RENDERED_IMPORT_OWNERS
    )


def _imports_rendered(tree: ast.AST) -> bool:
    """Whether the module loads the shared fixture owner or Playwright.

    Parse the AST, not the text: this test file names both modules in strings
    and comments, so a substring scan would count itself as a browser suite. A
    literal ``pytest.importorskip("playwright.sync_api")`` is an import too,
    and it is the shape that raises the collection-time skip.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        elif isinstance(node, ast.Call):
            callee = _dotted_name(node.func)
            if callee not in {"pytest.importorskip", "importlib.import_module"}:
                continue
            first = node.args[0] if node.args else None
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            names = [first.value]
        else:
            continue
        if any(_is_rendered_module_name(name) for name in names):
            return True
    return False


def _explicit_fixture_requests(tree: ast.AST) -> frozenset[str]:
    """Literal fixture names a module asks for outside a test signature.

    ``pytest.mark.usefixtures("browser")`` and
    ``request.getfixturevalue("browser")`` open the browser without naming it
    in the test's arguments, so the fixture graph must start from those names.
    Only string literals are resolved; a computed fixture name is out of scope
    for this static inventory.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = _dotted_name(node.func).rsplit(".", 1)[-1]
        if callee not in {"usefixtures", "getfixturevalue"}:
            continue
        names.update(
            argument.value
            for argument in node.args
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
        )
    return frozenset(names)


def _requests_rendered_fixture(tree: ast.AST) -> bool:
    """Whether a test reaches ``browser``/``base_url``/``page`` via fixtures.

    The graph is module-local: a suite whose ``page`` fixture depends on the
    shared ``browser`` is rendered even when it never imports Playwright itself.
    Dependencies are unioned by name so two classes cannot hide one branch.
    """
    fixture_deps: dict[str, frozenset[str]] = {}
    tests: list[frozenset[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        arguments = node.args
        params = frozenset(
            argument.arg
            for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)
        )
        if node.name.startswith("test"):
            tests.append(params)
        else:
            fixture_deps[node.name] = fixture_deps.get(node.name, frozenset()) | params
    requested = _explicit_fixture_requests(tree)
    rendered_fixtures = set(BROWSER_FIXTURES)
    changed = True
    while changed:
        changed = False
        for name, deps in fixture_deps.items():
            if name not in rendered_fixtures and deps & rendered_fixtures:
                rendered_fixtures.add(name)
                changed = True
    return bool(requested & rendered_fixtures) or any(
        params & rendered_fixtures for params in tests
    )


def _browser_using_modules(directory: Path = TESTS_DIR) -> dict[str, Path]:
    """Every test module that can open a browser, by import or fixture closure.

    The shipped inventory was the top-level ``test_frontend_*_rendered.py`` glob,
    which only proves the registry matches one naming convention. A suite with
    another name (``test_frontend_round32_s4.py``), a suite in a subdirectory,
    or one that reaches ``browser`` through a module-local fixture skipped green
    in release mode while the guard stayed silent. Detect the property instead:
    recursive walk, AST import detection, and the transitive fixture graph.
    """
    paths = [path for path in sorted(directory.rglob("test_*.py")) if path.is_file()]
    stems: dict[str, Path] = {}
    for path in paths:
        if path.stem in stems:
            raise AssertionError(
                "two test modules share a stem; the release registry keys on the "
                f"stem: {stems[path.stem]} and {path}"
            )
        stems[path.stem] = path
    found: dict[str, Path] = {}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if _imports_rendered(tree) or _requests_rendered_fixture(tree):
            found[path.stem] = path
    return found


def test_every_rendered_module_is_release_required():
    """Every rendered browser suite is release-blocking unless explicitly exempt.

    `conftest.py` makes a release-mode skip fail by matching the module stem
    against its registry. A hand-maintained registry drifts when a new rendered
    suite lands, and the release then goes green with the browser half unrun.
    Enumerate every module that can use the browser and compare both sets, so a
    new suite, a stale entry, or an unjustified exemption fails review instead.
    """
    modules = _browser_using_modules()
    required = conftest.RELEASE_REQUIRED_RENDERED_MODULES
    exempt = conftest.RELEASE_EXEMPT_RENDERED_MODULES
    assert modules, "no browser-using test modules found under scripts/tests"
    # Keep the registry contract explicit: required stems are a frozenset and
    # every exemption carries a review reason; neither may be inferred by name.
    assert isinstance(required, frozenset), type(required)
    assert isinstance(exempt, dict), type(exempt)
    assert required.isdisjoint(exempt), (
        "rendered modules are both required and exempt: "
        f"{sorted(required & exempt)}"
    )
    assert all(isinstance(reason, str) and reason.strip() for reason in exempt.values()), (
        "every RELEASE_EXEMPT_RENDERED_MODULES entry needs a review reason: "
        f"{exempt}"
    )
    assert not (missing := sorted(required - modules.keys())), (
        f"RELEASE_REQUIRED_RENDERED_MODULES names non-browser modules: {missing}"
    )
    assert not (stale := sorted(exempt.keys() - modules.keys())), (
        f"RELEASE_EXEMPT_RENDERED_MODULES names non-browser modules: {stale}"
    )
    assert not (unregistered := sorted(modules.keys() - required - exempt.keys())), (
        f"{unregistered} can use the browser but are not in "
        "RELEASE_REQUIRED_RENDERED_MODULES; add the stem or record a reviewed "
        "exemption in RELEASE_EXEMPT_RENDERED_MODULES"
    )


_SUBDIRECTORY_BROWSER_SUITE = """\
def test_a_subdirectory_case_opens_the_browser(browser):
    assert browser is not None
"""

_INDIRECT_BROWSER_SUITE = """\
import pytest


@pytest.fixture
def custom_page(browser):
    return browser


def test_an_indirect_fixture_case(custom_page):
    assert custom_page is not None
"""

_USEFIXTURES_BROWSER_SUITE = """\
import pytest

pytestmark = pytest.mark.usefixtures("browser")


def test_a_marked_case_runs():
    assert True
"""

_STATIC_SUITE = """\
def test_a_static_contract():
    assert True
"""


@pytest.mark.parametrize(
    ("relative", "source", "expected"),
    [
        ("nested/test_a_subdirectory_case.py", _SUBDIRECTORY_BROWSER_SUITE,
         ["test_a_subdirectory_case"]),
        ("test_an_indirect_fixture_case.py", _INDIRECT_BROWSER_SUITE,
         ["test_an_indirect_fixture_case"]),
        ("test_a_marked_case.py", _USEFIXTURES_BROWSER_SUITE,
         ["test_a_marked_case"]),
        ("test_a_static_contract.py", _STATIC_SUITE, []),
    ],
    ids=["subdirectory", "indirect-fixture", "usefixtures-marker", "static"],
)
def test_the_rendered_inventory_infers_the_property_not_the_file_name(
    tmp_path, relative, source, expected,
):
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    assert sorted(_browser_using_modules(tmp_path)) == expected


def test_two_test_modules_may_not_share_a_release_registry_stem(tmp_path):
    for subdirectory in ("a", "b"):
        path = tmp_path / subdirectory / "test_duplicate_stem.py"
        path.parent.mkdir()
        path.write_text(_STATIC_SUITE, encoding="utf-8")
    with pytest.raises(AssertionError, match="share a stem"):
        _browser_using_modules(tmp_path)


def test_release_mode_fails_a_skipped_rendered_contract(tmp_path):
    """The registry entry must change behaviour, not just be listed.

    The fake Playwright launches and reports Chromium missing, so the shared
    browser fixture skips a real release-required module. With MW_RELEASE=1 the
    conftest hook must turn that skip into a failed run and name the install
    command instead of letting the release go green. This is the test-level
    skip path (`pytest_runtest_makereport`).
    """
    result = _run_rendered(
        tmp_path, module=BROWSER_RENDERED, browser=True, release=True,
        select=BROWSER_RENDERED_CASE,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "playwright install --with-deps chromium" in output, output


def test_release_mode_fails_a_collection_skipped_rendered_module(tmp_path):
    """The collection-skip path is separate and must fail the session too.

    `test_frontend_round30_s4_rendered.py` calls ``pytest.importorskip`` at
    module import, which is handled by ``pytest_collectreport``, not the
    test-report wrapper. Run it beside a passing test so a missing hook exits 0
    instead of the ``no tests collected`` exit 5, which would otherwise look
    like the guard worked.
    """
    result = _run_rendered(
        tmp_path, module=S4_RENDERED, browser=False, release=True,
        extra=(
            "scripts/tests/test_release_upgrade_notes.py::"
            "test_the_python_checkout_carries_the_release_tags",
        ),
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "playwright install --with-deps chromium" in output, output


def test_outside_release_mode_a_missing_browser_still_skips(tmp_path):
    result = _run_rendered(tmp_path)
    output = result.stdout + result.stderr
    assert "rendered contract was skipped in release mode" not in output
    assert result.returncode in (0, 5), output
