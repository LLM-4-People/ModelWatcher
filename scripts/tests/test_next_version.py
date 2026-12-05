"""Release versions are computed from the pushed commit message, not a human tag.

The public mirror is a separate lineage rebuilt by
``scripts/util/sync_github_tree.sh``; one sync is one commit whose message the
operator writes. The workflow that publishes the image therefore owns the
release tag, and this suite pins the whole rule table: a breaking change is a
major bump, a conventional ``feat`` is minor, everything else is a patch, and a
malformed or duplicate tag can never crash or silently reuse a version.

Every case is a pure function call or a throwaway git repository - no network,
no GitHub API, no clock.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "util" / "next_version.py"


def _module():
    spec = importlib.util.spec_from_file_location("next_version", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    # A dataclass resolves its annotations through sys.modules in 3.13.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


NV = _module()


# (tags, commits as (subject, body), expected next tag)
VERSION_CASES = [
    ("fix-is-a-patch", ["v1.0.4"], [("fix: correct a render race", "")], "v1.0.5"),
    ("feat-is-a-minor", ["v1.0.4"], [("feat: add a release pipeline", "")], "v1.1.0"),
    ("scoped-feat-is-a-minor", ["v1.0.4"], [("feat(api): add a field", "")], "v1.1.0"),
    ("bang-is-a-major", ["v1.0.4"], [("feat(api)!: drop the old field", "")], "v2.0.0"),
    (
        "breaking-change-body-is-a-major",
        ["v1.0.4"],
        [("chore: rework storage", "BREAKING CHANGE: the on-disk layout moved")],
        "v2.0.0",
    ),
    (
        "breaking-change-subject-is-a-major",
        ["v1.0.4"],
        [("BREAKING CHANGE: remove the v1 API", "")],
        "v2.0.0",
    ),
    (
        "breaking-change-hyphen-subject-is-a-major",
        ["v1.0.4"],
        [("BREAKING-CHANGE: remove the v1 API", "")],
        "v2.0.0",
    ),
    (
        "breaking-change-hyphen-body-is-a-major",
        ["v1.0.4"],
        [("chore: rework storage", "BREAKING-CHANGE: the on-disk layout moved")],
        "v2.0.0",
    ),
    (
        "bang-still-wins-over-a-conventional-subject",
        ["v1.0.4"],
        [("feat(api)!: drop the old field", "")],
        "v2.0.0",
    ),
    ("no-tag-starts-at-0-1-0", [], [("feat: first release", "")], "v0.1.0"),
    ("no-tag-beats-a-breaking-commit", [], [("feat!: first release", "")], "v0.1.0"),
    ("no-commits-is-a-patch", ["v1.0.4"], [], "v1.0.5"),
    (
        "malformed-tags-are-ignored",
        ["1.0.4", "v1.0", "v1.0.4.1", "vabc", "v01.2.3"],
        [("fix: anything", "")],
        "v0.1.0",
    ),
    (
        "prerelease-tags-are-not-releases",
        ["v1.0.4", "v1.0.5-rc1", "release-2024"],
        [("fix: anything", "")],
        "v1.0.5",
    ),
    (
        "bare-feat-is-a-patch",
        ["v1.0.4"],
        [("feat rewrite the parser", "")],
        "v1.0.5",
    ),
    ("bare-feat-word-is-a-patch", ["v1.0.4"], [("feat", "")], "v1.0.5"),
    (
        "mid-sentence-feat-is-a-patch",
        ["v1.0.4"],
        [("Add feat detection to the parser", "")],
        "v1.0.5",
    ),
    (
        "build-metadata-and-uppercase-tags-are-not-releases",
        ["v1.2.3+build", "V1.2.3"],
        [("fix: anything", "")],
        "v0.1.0",
    ),
    (
        "build-metadata-does-not-hide-a-real-release",
        ["v1.0.4", "v1.2.3+build", "V1.2.3"],
        [("fix: anything", "")],
        "v1.0.5",
    ),
    (
        "the-word-feature-is-a-patch",
        ["v1.0.4"],
        [("feature freeze for the release", "")],
        "v1.0.5",
    ),
    (
        "the-worst-commit-wins",
        ["v1.0.4"],
        [("fix: one", ""), ("feat: two", ""), ("feat!: three", "")],
        "v2.0.0",
    ),
    (
        "several-tags-on-one-commit-use-the-highest",
        ["v1.0.3", "v1.0.4", "v1.0.2"],
        [],
        "v1.0.5",
    ),
]


@pytest.mark.parametrize(
    ("name", "tags", "commits", "expected"),
    VERSION_CASES,
    ids=[case[0] for case in VERSION_CASES],
)
def test_next_version_rule_table(name, tags, commits, expected):
    parsed = [NV.Commit(subject, body) for subject, body in commits]
    tag, _previous, kind = NV.next_version(tags, parsed)
    assert tag == expected, name
    assert kind in {"initial", "major", "minor", "patch"}


def test_v1_0_4_is_a_patch_bump_to_v1_0_5():
    """The live mirror's highest release is v1.0.4; the first automatic one follows it."""
    tag, previous, kind = NV.next_version(["v1.0.4"], [NV.Commit("fix: repair the poller")])
    assert (tag, previous, kind) == ("v1.0.5", "v1.0.4", "patch")


def test_an_existing_version_is_refused_with_an_actionable_message():
    """A computed tag that already exists must stop the run, never reuse it."""
    with pytest.raises(NV.VersionError) as error:
        NV.next_version(["v1.0.4", "v1.0.5"], [], previous="v1.0.4")
    message = str(error.value)
    assert "v1.0.5 already exists" in message
    assert "git fetch --tags" in message


def test_a_malformed_explicit_previous_tag_is_an_error():
    with pytest.raises(NV.VersionError):
        NV.next_version(["v1.0.4"], [], previous="1.0.4")


HUGE_TAG = "v" + "1" * 5000 + ".0.0"


def test_a_huge_version_component_is_not_a_release_tag():
    """A crafted tag cannot reach `int()`; the parser is total."""
    assert NV.parse_tag(HUGE_TAG) is None
    assert NV.highest_tag([HUGE_TAG, "v1.2.6"]) == "v1.2.6"
    assert NV.next_version([HUGE_TAG, "v1.2.6"], [NV.Commit("fix: repair")]) == (
        "v1.2.7",
        "v1.2.6",
        "patch",
    )


def test_version_components_are_bounded_to_the_documented_18_digits():
    assert NV.parse_tag("v" + "1" * 18 + ".0.0") == (int("1" * 18), 0, 0)
    assert NV.parse_tag("v" + "1" * 19 + ".0.0") is None


def test_highest_tag_ignores_malformed_and_non_release_tags():
    assert NV.highest_tag(["v1.0.4", "v1.10.0", "v1.9.9", "v2.0", "v2.0.0-rc1"]) == "v1.10.0"
    assert NV.highest_tag([]) is None
    assert NV.highest_tag(["latest", "v1"]) is None


@pytest.mark.parametrize("suffix", ["\u2028", "\u2029", "\n", "\r"])
def test_parse_tag_requires_the_whole_raw_value(suffix):
    """Unicode line separators are not whitespace a version may absorb."""
    assert NV.parse_tag("v1.0.5") == (1, 0, 5)
    assert NV.parse_tag("v1.0.5" + suffix) is None
    assert NV.highest_tag(["v1.0.5" + suffix]) is None


def test_a_bang_in_the_header_is_classified_before_every_other_rule():
    assert NV.classify("feat(api)!: drop the old field") == "major"
    assert NV.classify("fix!: change behaviour", "BREAKING CHANGE: also this") == "major"
    assert NV.classify("feat: add a field") == "minor"


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        # The bug: the old raw partition found the `!` before the first colon,
        # which may be inside a scope or in prose.
        ("Round 32!: close the audit gaps", "patch"),
        ("feat(api: v2)!: drop the old field", "major"),
        ("fix(ui:mobile)!: remove the button", "major"),
        # Controls: the conventional header still decides both directions.
        ("feat: add a field", "minor"),
        ("fix(api)!: remove a field", "major"),
        ("Round 32: close the audit gaps", "patch"),
    ],
)
def test_classifier_uses_the_conventional_header_bang(subject, expected):
    assert NV.classify(subject) == expected


def test_duplicate_subjects_each_get_a_release_note():
    """Classification sees both commits, so the notes must not collapse them."""
    notes = NV.render_notes(
        "v1.0.5",
        "v1.0.4",
        [
            NV.Commit("fix: repair the poller"),
            NV.Commit("fix: repair the poller", "The first attempt covered one path."),
        ],
    )
    assert notes.count("- fix: repair the poller") == 2


def test_notes_group_changes_without_empty_sections():
    commits = [
        NV.Commit("feat: add releases"),
        NV.Commit("fix: stop a duplicated image"),
        NV.Commit("chore: refresh the lock"),
        NV.Commit("feat!: change the API"),
    ]
    notes = NV.render_notes(
        "v2.0.0",
        "v1.0.4",
        commits,
        image="ghcr.io/llm-4-people/modelwatcher@sha256:" + "a" * 64,
        commit="0123456789abcdef0123456789abcdef01234567",
        run_url="https://github.com/example/repo/actions/runs/1",
    )
    assert "## v2.0.0" in notes
    assert "Changes since v1.0.4" in notes
    assert "### Breaking changes" in notes
    assert "### Features" in notes
    assert "### Fixes" in notes
    assert "### Other changes" in notes
    assert "- feat!: change the API" in notes
    assert "Image: ghcr.io/llm-4-people/modelwatcher@sha256:" + "a" * 64 in notes
    assert "Commit: 0123456789abcdef0123456789abcdef01234567" in notes
    assert "Workflow run: https://github.com/example/repo/actions/runs/1" in notes


def test_bare_feat_is_filed_as_other_changes():
    """The bump rule and the notes grouping must agree by construction."""
    bare = NV.Commit("feat rewrite the parser")
    assert NV.classify(bare.subject) == "patch"
    assert NV.group_of(bare) == NV.OTHER_GROUP
    assert NV.group_of(NV.Commit("feat(api): add a field")) == NV.FEATURE_GROUP
    assert NV.group_of(NV.Commit("feat: add a field")) == NV.FEATURE_GROUP


def test_notes_omit_an_empty_group():
    notes = NV.render_notes("v1.0.5", "v1.0.4", [NV.Commit("fix: one thing")])
    assert "### Fixes" in notes
    assert "### Breaking changes" not in notes
    assert "### Features" not in notes


# --- command line against throwaway repositories ----------------------------


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "file.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _commit(repo: Path, message: str, body: str = "") -> None:
    (repo / "file.txt").write_text((repo / "file.txt").read_text() + "more\n", encoding="utf-8")
    _git(repo, "add", ".")
    args = ["commit", "-q", "-m", message]
    if body:
        args += ["-m", body]
    _git(repo, *args)


# CLI cases are about the version graph, not the upgrade-notes owner. Every
# computed tag in this module has an explicit no-impact section; the missing
# section path has its own test in test_release_upgrade_notes.py.
_UPGRADE_TAGS = ("v0.1.0", "v1.0.5", "v1.1.0", "v1.2.7")


def _run(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    if "--upgrading-file" not in args:
        upgrading = repo.parent / "UPGRADING.md"
        upgrading.write_text(
            "".join(
                f"## {tag}\n\nNo upgrade action required.\n\n" for tag in _UPGRADE_TAGS
            ),
            encoding="utf-8",
        )
        args = (*args, "--upgrading-file", str(upgrading))
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **(env or {})},
        check=False,
    )


def test_cli_prints_the_next_tag_and_writes_step_outputs(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _commit(repo, "feat: add the automatic release")
    output = tmp_path / "github-output"
    notes = tmp_path / "notes.md"
    result = _run(
        repo,
        "--github-output", str(output),
        "--notes-file", str(notes),
        "--image", "ghcr.io/example/app@sha256:" + "b" * 64,
        "--run-url", "https://example.test/run",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v1.1.0"
    fields = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert fields == {"tag": "v1.1.0", "previous": "v1.0.4", "bump": "minor", "skip": "false"}
    body = notes.read_text(encoding="utf-8")
    assert "### Features" in body
    assert "Image: ghcr.io/example/app@sha256:" + "b" * 64 in body
    assert "Commit: " + _git(repo, "rev-parse", "HEAD").strip() in body


def test_cli_refuses_a_missing_explicit_previous_tag(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "fix: something")
    result = _run(repo, "--since", "v9.9.9")
    assert result.returncode == 1
    assert "refs/tags/v9.9.9" in result.stderr


def test_cli_refuses_a_huge_version_component_without_a_traceback(tmp_path):
    """A 5,000-digit --since is a one-line refusal, not a ValueError traceback."""
    repo = _repo(tmp_path)
    result = _run(repo, "--since", HUGE_TAG)
    assert result.returncode == 1, (result.returncode, result.stderr[-300:])
    assert "Traceback" not in result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, lines
    assert lines[0].startswith("next_version: previous tag"), lines


def test_cli_starts_at_v0_1_0_without_a_release_tag(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "chore: first tracked change")
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v0.1.0"


def test_read_commits_keeps_a_record_separator_inside_a_body(tmp_path):
    """U+001E is legal in a commit message; it must not fabricate a commit.

    The old `read_commits` split `git log` output on U+001E, so a `fix:` body
    containing `\\x1efeat:` produced a second pseudo-commit and promoted a
    patch release to a minor one. Records are NUL-separated now.
    """
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _commit(repo, "fix: repair the poller", "Log excerpt:\x1efeat: injected")
    _commit(repo, "fix: second repair")

    commits = NV.read_commits(repo, "v1.0.4", "HEAD")
    assert [commit.subject for commit in commits] == [
        "fix: second repair",
        "fix: repair the poller",
    ]
    assert commits[1].body == "Log excerpt:\x1efeat: injected"


def test_cli_never_promotes_a_patch_from_a_body_separator(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _commit(repo, "fix: repair the poller", "Log excerpt:\x1efeat: injected")

    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v1.0.5", (
        "a control character in the body was parsed as a second commit"
    )


def test_cli_refuses_when_the_only_release_tag_is_outside_the_lineage(tmp_path):
    """A v1.0.x tag on an unrelated branch must not provide a baseline."""
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "old-release")
    (repo / "old.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat: something released long ago")
    _git(repo, "tag", "v1.0.4")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "feat: an older main change")
    _commit(repo, "fix: the commit being released")

    result = _run(repo)
    assert result.returncode == 1, result.stdout
    assert result.stdout == ""
    assert "not on the lineage of any release tag" in result.stderr
    assert "highest release v1.0.4 is unrelated" in result.stderr
    assert "--since <ancestor>" in result.stderr
    assert "default branch" in result.stderr


def test_cli_refuses_an_unrelated_feature_target(tmp_path):
    """The bare CLI must not mint v1.3.0 for unmerged feature-lineage code."""
    repo = _repo(tmp_path)
    _commit(repo, "fix: the released commit")
    _git(repo, "tag", "v1.2.6")
    _git(repo, "checkout", "-q", "-b", "feature", "HEAD~1")
    _commit(repo, "feat: unmerged work")

    result = _run(repo)
    assert result.returncode == 1, result.stdout
    assert result.stdout == ""
    assert "v1.3.0" not in result.stdout
    assert "not on the lineage of any release tag" in result.stderr
    assert "default branch" in result.stderr

    # The explicit escape hatch still needs a real ancestor; this tag is not one.
    explicit = _run(repo, "--since", "v1.2.6")
    assert explicit.returncode == 1, explicit.stdout
    assert "is not an ancestor of the released commit" in explicit.stderr


def test_cli_skips_a_commit_that_is_already_released(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    output = tmp_path / "github-output"
    result = _run(repo, "--github-output", str(output))
    assert result.returncode == 0, result.stderr
    assert "already released as v1.0.4" in result.stderr
    fields = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert fields["skip"] == "true"
    assert fields["bump"] == "skip"


MALFORMED_TAG = "v1.2.3\u2028"


def test_read_tags_keeps_a_malformed_tag_as_one_name(tmp_path):
    """A Unicode line separator must not split a tag name into a valid release."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _git(repo, "tag", MALFORMED_TAG)
    assert NV.read_tags(repo) == ["v1.0.4", MALFORMED_TAG]
    assert NV.tags_pointing_at(repo, "HEAD") == ["v1.0.4", MALFORMED_TAG]


def test_a_malformed_tag_is_neither_a_base_nor_an_existing_release(tmp_path):
    """The planner mints from the valid tag; the report never names the truncated one."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _git(repo, "tag", MALFORMED_TAG)
    tags = NV.read_tags(repo)
    assert NV.highest_tag(tags) == "v1.0.4"
    assert NV.next_version(tags, [NV.Commit("fix: repair the poller")]) == (
        "v1.0.5",
        "v1.0.4",
        "patch",
    )
    output = tmp_path / "github-output"
    result = _run(repo, "--github-output", str(output))
    assert result.returncode == 0, result.stderr
    assert "v1.2.3" not in result.stderr
    assert "already released as v1.0.4" in result.stderr
    fields = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert fields == {"tag": "v1.0.4", "previous": "v1.0.4", "bump": "skip", "skip": "true"}


def test_cli_refuses_a_version_that_exists_only_on_the_remote(tmp_path):
    """A stale local tag list must not let the run reuse a published version."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, timeout=60)
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "main", "refs/tags/v1.0.4")
    # Publish the version this run would compute, without fetching it locally.
    _git(bare, "tag", "v1.0.5", "main")

    _commit(repo, "fix: repair the poller")
    result = _run(repo, "--remote", "origin")
    assert result.returncode == 1
    assert "release tag v1.0.5 already exists on origin" in result.stderr
    assert "fetch the remote tags" in result.stderr


# ---------------------------------------------------------------------------
# The bump baseline follows the released commit's lineage, not the global tag
# ---------------------------------------------------------------------------


def test_cli_uses_the_highest_tag_reachable_from_the_target(tmp_path):
    """Descendant target: the global highest tag is an ancestor, so it is used."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.2.6")
    _commit(repo, "fix: repair the poller")
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v1.2.7"


def test_cli_refuses_an_older_target_than_the_latest_release(tmp_path):
    """v1.2.6 at a newer commit and --until its parent must not mint v1.2.7."""
    repo = _repo(tmp_path)
    _commit(repo, "fix: the real v1.2.6 commit")
    parent = _git(repo, "rev-parse", "HEAD~1").strip()
    _git(repo, "tag", "v1.2.6")
    result = _run(repo, "--until", parent)
    assert result.returncode == 1, result.stdout
    assert "older than the latest release v1.2.6" in result.stderr
    assert "name an ancestor baseline explicitly with --since" in result.stderr
    assert "v1.2.7" not in result.stdout


def test_cli_skips_an_already_released_target_even_when_it_is_older(tmp_path):
    """Equal commits skip before the older-target refusal; a release is a no-op."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.2.6")
    output = tmp_path / "github-output"
    result = _run(repo, "--github-output", str(output))
    assert result.returncode == 0, result.stderr
    assert "already released as v1.2.6" in result.stderr
    fields = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert fields["skip"] == "true"


def test_cli_allows_an_explicit_ancestor_baseline(tmp_path):
    """An older release needs a named ancestor baseline, not the global highest."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _commit(repo, "fix: the next release")
    result = _run(repo, "--since", "v1.0.4")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v1.0.5"


def test_cli_refuses_a_non_ancestor_explicit_baseline(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "old-release")
    (repo / "old.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat: something released long ago")
    _git(repo, "tag", "v1.0.4")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "fix: the commit being released")
    result = _run(repo, "--since", "v1.0.4")
    assert result.returncode == 1, result.stdout
    assert "is not an ancestor of the released commit" in result.stderr
    assert "--since must name a release on this commit's lineage" in result.stderr


def test_cli_refuses_an_explicit_baseline_whose_next_tag_exists(tmp_path):
    """An older-commit release must not overwrite the tag that already exists."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _commit(repo, "fix: released as v1.0.5")
    _git(repo, "tag", "v1.0.5")
    _commit(repo, "fix: the older commit being re-released")
    result = _run(repo, "--since", "v1.0.4")
    assert result.returncode == 1, result.stdout
    assert "release tag v1.0.5 already exists" in result.stderr


def test_cli_prefers_a_reachable_tag_over_an_unrelated_higher_one(tmp_path):
    """An unrelated v2.0.0 must not outrank the target's own v1.0.4 ancestor."""
    repo = _repo(tmp_path)
    _git(repo, "tag", "v1.0.4")
    _git(repo, "checkout", "-q", "-b", "other-lineage")
    (repo / "other.txt").write_text("other\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat!: other lineage")
    _git(repo, "tag", "v2.0.0")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "fix: the commit being released")
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "v1.0.5"


def test_release_baseline_relation_table(tmp_path):
    """Descendant / equal / ancestor / unrelated are four distinct decisions."""
    # Descendant: v1.2.6 -> v1.2.7.
    repo = _repo(tmp_path / "descendant")
    _git(repo, "tag", "v1.2.6")
    _commit(repo, "fix: child")
    result = _run(repo)
    assert result.returncode == 0 and result.stdout.strip() == "v1.2.7"

    # Equal: already released, skip.
    _git(repo, "tag", "v1.2.7")
    result = _run(repo)
    assert result.returncode == 0 and "already released" in result.stderr

    # Ancestor: the target is the parent of the tag's commit, refuse.
    repo = _repo(tmp_path / "ancestor")
    _commit(repo, "fix: tagged")
    _git(repo, "tag", "v1.2.6")
    parent = _git(repo, "rev-parse", "HEAD~1").strip()
    result = _run(repo, "--until", parent)
    assert result.returncode == 1 and "older than the latest release" in result.stderr

    # Unrelated tag on a side branch: no release is reachable, so refuse.
    repo = _repo(tmp_path / "unrelated")
    _git(repo, "checkout", "-q", "-b", "old-release")
    (repo / "old.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat: released long ago")
    _git(repo, "tag", "v1.0.4")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "fix: the commit being released")
    result = _run(repo)
    assert result.returncode == 1 and "not on the lineage" in result.stderr
