#!/usr/bin/env python3
"""Compute the next release tag and its GitHub release body.

Releases are automatic: a push to the public mirror's ``main`` runs CI, the
image publish workflow, and then the release job. The mirror is rebuilt into one
commit per sync, and the operator writes that commit's message, so the message
is the release input:

- a subject whose conventional header carries ``!`` (``type(scope)!:``), a
  conventional ``BREAKING CHANGE:`` or ``BREAKING-CHANGE:`` header, or a body
  line containing ``BREAKING CHANGE`` or ``BREAKING-CHANGE``, is a major change;
- a conventional ``feat`` subject is a minor change;
- any other subject - ``fix``, ``chore``, a hand-written sync summary - is a
  patch change.

Only tags spelled ``v<major>.<minor>.<patch>`` are releases; every other tag is
ignored rather than guessed at. With no release tag the first version is
``v0.1.0``. The bump baseline is never a tag that is newer than the released
commit: with no explicit ``--since`` the highest tag reachable from the target
is used, and a target older than the global highest tag is refused. A target
that shares no lineage with any release tag is refused too: it must be released
from the default branch, or given an ancestor baseline with ``--since``, rather
than minting a version from an unrelated lineage. A computed
tag that already exists is refused too: two commits must never answer to one
version, and a release tag is immutable once published.

Every release renders its section from ``docs/UPGRADING.md`` (the one owner of
the operator-facing upgrade notes); a missing or empty section fails the run, so
a release that changes a required key or an admission bound cannot publish an
empty warning.

The command prints the tag on stdout and, when asked, writes the notes body and
the ``tag``/``previous``/``bump``/``skip`` step outputs for the workflow.
Standard library only: this runs before any dependency install.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# A release version component is capped at 18 digits: enough for an unsigned
# 64-bit counter, and far below Python's 4,300-digit int/str guard. A crafted
# repository tag with a longer run is not a release version (see `parse_tag`).
TAG_COMPONENT = r"(?:0|[1-9][0-9]{0,17})"
TAG_RE = re.compile(
    rf"^v({TAG_COMPONENT})\.({TAG_COMPONENT})\.({TAG_COMPONENT})$"
)
BREAKING_RE = re.compile(r"\bBREAKING[ -]CHANGE\b")
# The breaking-change marker is a conventional header as well as a footer. The
# header form may be written with a space or a hyphen in the type; both are
# major, exactly like the footer spelling.
BREAKING_HEADER_RE = re.compile(r"^BREAKING[ -]CHANGE(?:\([^)]*\))?!?:", re.IGNORECASE)
CONVENTIONAL_RE = re.compile(r"^(?P<type>[A-Za-z][A-Za-z0-9-]*)(?:\([^)]*\))?(?P<bang>!)?:")

BREAKING_GROUP = "Breaking changes"
FEATURE_GROUP = "Features"
FIX_GROUP = "Fixes"
OTHER_GROUP = "Other changes"
GROUPS = (BREAKING_GROUP, FEATURE_GROUP, FIX_GROUP, OTHER_GROUP)

# One level-2 heading per released version in docs/UPGRADING.md. CommonMark ATX
# headings allow 0-3 leading spaces and an optional closing hash sequence, and
# GitHub renders both as <h2>; only the release version itself is a section.
# A changelog heading such as ``## Unreleased`` is not a release and never
# satisfies the release job's check. Four leading spaces (an indented code
# block) and ``##v1.0.5`` (no space after the hashes) are not headings.
UPGRADE_HEADING_RE = re.compile(
    rf"^ {{0,3}}##[ \t]+(v{TAG_COMPONENT}\.{TAG_COMPONENT}\.{TAG_COMPONENT})"
    r"(?:[ \t]+#+)?[ \t]*$"
)
# A fenced code block may be indented up to three spaces. The info string after
# an opening fence is not part of the fence; a closing fence carries only
# whitespace. Both backtick and tilde fences are recognized so an example cannot
# masquerade as a release section.
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
# A comment-only body renders empty on GitHub, so the emptiness test removes
# complete comments and an unterminated comment that would swallow the rest.
HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)


class VersionError(Exception):
    """A release version cannot be computed safely."""


@dataclass(frozen=True)
class Commit:
    """One commit's release-relevant text: a one-line subject and its body."""

    subject: str
    body: str = ""


def parse_tag(tag: str) -> tuple[int, int, int] | None:
    """Return the version tuple for a release tag, or None for any other tag.

    The raw value must match exactly. ``str.strip()`` removes Unicode line
    separators (U+2028/U+2029) as well as ``\\r\\n``, so a tag spelled
    ``v1.0.5\\u2028`` used to parse as a release; a tag is a single token and
    surrounding whitespace is not part of it.

    This function is total: a component longer than the documented 18 digits
    does not match ``TAG_RE``, and the ``int()`` conversion is still guarded so
    a future grammar change cannot reintroduce a ``ValueError`` traceback. A
    crafted repository tag is ignored instead of crashing every release.
    """
    match = TAG_RE.fullmatch(tag)
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.groups())
    except ValueError:
        return None


def highest_tag(tags: list[str] | tuple[str, ...]) -> str | None:
    """Return the highest ``vX.Y.Z`` tag, ignoring malformed tags entirely.

    Several tags may point at one commit; the highest version is the release
    baseline, so a second tag cannot make the next release repeat a version.
    """
    valid = [(parsed, tag) for tag in tags if isinstance(tag, str) and (parsed := parse_tag(tag))]
    return max(valid)[1] if valid else None


def conventional_type(subject: str) -> str | None:
    """Return a conventional-commit type (``feat``/``fix``/...) or None."""
    match = CONVENTIONAL_RE.match(subject.strip())
    return match.group("type").lower() if match else None


def classify(subject: str, body: str = "") -> str:
    """Classify one commit as ``major``, ``minor``, or ``patch``.

    The rules are deliberately narrow. ``!`` must sit in the conventional header
    (``type(scope)!: ...``), matched by the same ``CONVENTIONAL_RE`` that names
    the type, and is checked first, so it always wins. A ``!`` in prose before
    an unrelated colon (``Round 32!: ...``) is not a header marker. A
    conventional header whose type is ``BREAKING CHANGE`` or
    ``BREAKING-CHANGE`` is major too, and either spelling is accepted in the
    body. A subject that merely contains the word "feat" mid-sentence stays a
    patch, so a hand-written sync summary cannot promote a release by accident.
    """
    match = CONVENTIONAL_RE.match(subject.strip())
    if match and match.group("bang"):
        return "major"
    if BREAKING_HEADER_RE.match(subject.strip()):
        return "major"
    if BREAKING_RE.search(body or ""):
        return "major"
    if conventional_type(subject) == "feat":
        return "minor"
    return "patch"


def bump(kind: str, current: tuple[int, int, int] | None) -> tuple[int, int, int]:
    """Return the next version tuple for a bump kind."""
    if current is None:
        return (0, 1, 0)
    major, minor, patch = current
    if kind == "major":
        return (major + 1, 0, 0)
    if kind == "minor":
        return (major, minor + 1, 0)
    return (major, minor, patch + 1)


def version_text(version: tuple[int, int, int]) -> str:
    return "v{}.{}.{}".format(*version)


def next_version(
    tags: list[str] | tuple[str, ...],
    commits: list[Commit],
    previous: str | None = None,
) -> tuple[str, str | None, str]:
    """Return ``(tag, previous_tag, bump_kind)`` for the released commits.

    ``previous`` overrides the computed baseline; a malformed explicit value is
    an error, never silently ignored. A computed tag that already exists raises
    ``VersionError`` so the workflow stops instead of republishing a version.
    """
    tags = list(tags)
    if previous is None:
        previous = highest_tag(tags)
    elif parse_tag(previous) is None:
        raise VersionError(f"previous tag {previous!r} is not v<major>.<minor>.<patch>")

    kinds = {classify(commit.subject, commit.body) for commit in commits} or {"patch"}
    if previous is None:
        tag = "v0.1.0"
        kind = "initial"
    else:
        kind = "major" if "major" in kinds else "minor" if "minor" in kinds else "patch"
        tag = version_text(bump(kind, parse_tag(previous)))

    # `bump` increments an already-legal 18-digit component past the tag grammar
    # (a max-width major/minor/patch becomes 19 digits). Re-validate the computed
    # value with the same owner `parse_tag` uses, before upgrade notes or output,
    # so the release job cannot publish a tag its own next run refuses.
    if parse_tag(tag) is None:
        raise VersionError(
            f"computed release tag {tag!r} is not v<major>.<minor>.<patch> with "
            f"each component at most 18 digits; the current release line has "
            f"reached the tag-component bound"
        )

    if tag in tags:
        raise VersionError(
            f"release tag {tag} already exists; fetch the remote tags "
            f"(`git fetch --tags --force origin`) and let this run use the next "
            f"version, or delete the erroneous local tag - a published release "
            f"tag is never reused"
        )
    return tag, previous, kind


def group_of(commit: Commit) -> str:
    """Return the notes section a commit belongs to (never empty for a commit)."""
    if classify(commit.subject, commit.body) == "major":
        return BREAKING_GROUP
    kind = conventional_type(commit.subject)
    if kind == "feat":
        return FEATURE_GROUP
    if kind == "fix":
        return FIX_GROUP
    return OTHER_GROUP


def _visible_heading_lines(document: str) -> list[tuple[str, int, int, int]]:
    """Return ``(version, start, end, line_number)`` for visible release headings.

    A ``## vX.Y.Z`` line inside a fenced code block or an HTML comment is not a
    heading: it is an example or a commented-out section, and treating it as the
    release section either accepts an invisible warning or lets a stale example
    win. Fence and comment state is tracked across lines. An unclosed fence is a
    malformed document and fails closed; the release job must not guess where
    the note ended.
    """
    headings: list[tuple[str, int, int, int]] = []
    fence: tuple[str, int] | None = None
    in_comment = False
    offset = 0
    lines = document.split("\n")
    for line_number, raw in enumerate(lines, start=1):
        line = raw + ("\n" if line_number <= len(lines) - 1 else "")
        text = raw[:-1] if raw.endswith("\r") else raw
        line_start = offset
        offset += len(line)

        if fence is not None:
            match = FENCE_RE.match(text)
            if (
                match
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= fence[1]
                and not match.group(2).strip()
            ):
                fence = None
            continue

        visible: list[str] = []
        index = 0
        while index < len(text):
            if in_comment:
                end = text.find("-->", index)
                if end < 0:
                    visible.append(" " * (len(text) - index))
                    index = len(text)
                else:
                    visible.append(" " * (end + 3 - index))
                    index = end + 3
                    in_comment = False
            else:
                start = text.find("<!--", index)
                if start < 0:
                    visible.append(text[index:])
                    index = len(text)
                else:
                    visible.append(text[index:start])
                    visible.append(" " * 4)
                    index = start + 4
                    in_comment = True
        if in_comment:
            continue
        readable = "".join(visible)
        fence_match = FENCE_RE.match(readable)
        if fence_match:
            fence = (fence_match.group(1)[0], len(fence_match.group(1)))
            continue
        match = UPGRADE_HEADING_RE.match(readable)
        if match:
            headings.append((match.group(1), line_start, offset, line_number))

    if fence is not None:
        raise VersionError(
            "upgrade notes contain an unclosed fenced code block; close the "
            "fence before releasing (a heading inside it is not a section)"
        )
    return headings


def parse_upgrade_notes(document: str) -> dict[str, str]:
    """Return ``{version: section body}`` in document order.

    Only visible ``## vX.Y.Z`` headings are sections; fenced code blocks and
    HTML comment blocks are skipped. The body is everything up to the next
    visible release heading, so the file can carry introductory prose above the
    first section and no trailing marker is required. A duplicate version
    heading is an error: last-wins used to let a commented-out or copy-pasted
    section silently replace the real warning.
    """
    headings = _visible_heading_lines(document)
    sections: dict[str, str] = {}
    seen: dict[str, int] = {}
    for index, (version, _start, end, line_number) in enumerate(headings):
        if version in sections:
            raise VersionError(
                f"upgrade notes contain duplicate '## {version}' sections "
                f"(lines {seen[version]} and {line_number}); keep exactly one "
                f"release section per version"
            )
        seen[version] = line_number
        body_end = headings[index + 1][1] if index + 1 < len(headings) else len(document)
        sections[version] = document[end:body_end].strip()
    return sections


def upgrade_section(tag: str, document: str, source: str = "docs/UPGRADING.md") -> str:
    """Return the upgrade-notes section for ``tag``; missing or empty is fatal.

    The release job calls this for every computed tag, so a release that adds a
    required key or tightens an admission bound cannot publish without the
    operator-facing warning. A release with no upgrade impact must still carry
    an explicit section (for example "No upgrade action required."). A body that
    is only an HTML comment renders empty on GitHub and counts as empty; the
    original body is returned unchanged, so a normal section renders exactly as
    written.
    """
    sections = parse_upgrade_notes(document)
    if tag not in sections:
        raise VersionError(
            f"{source} has no '## {tag}' upgrade-notes section; add one before "
            f"releasing (a release with no upgrade impact says so explicitly)"
        )
    body = sections[tag]
    if not HTML_COMMENT_RE.sub("", body).strip():
        raise VersionError(
            f"{source} section '## {tag}' is empty after removing HTML comments; "
            f"state the required keys, admission changes, or "
            f"'No upgrade action required.'"
        )
    return body


def render_notes(
    tag: str,
    previous: str | None,
    commits: list[Commit],
    *,
    image: str | None = None,
    commit: str | None = None,
    run_url: str | None = None,
    upgrade_notes: str | None = None,
) -> str:
    """Render grouped release notes plus the stable artifact block."""
    lines = [f"## {tag}", ""]
    lines.append(f"Changes since {previous}:" if previous else "Initial release.")
    lines.append("")

    buckets = {name: [] for name in GROUPS}
    seen: set[tuple[str, str]] = set()
    for item in commits:
        subject = " ".join(item.subject.split())
        key = (subject, item.body)
        if not subject or key in seen:
            continue
        seen.add(key)
        buckets[group_of(item)].append(f"- {subject}")
    for name in GROUPS:
        if buckets[name]:
            lines.extend([f"### {name}", "", *buckets[name], ""])
    if not seen:
        lines.extend(["No commits to summarise.", ""])

    if upgrade_notes:
        lines.extend(["### Upgrade notes", "", upgrade_notes.strip(), ""])

    if image or commit or run_url:
        lines.extend(["---", ""])
        if image:
            lines.append(f"Image: {image}")
        if commit:
            lines.append(f"Commit: {commit}")
        if run_url:
            lines.append(f"Workflow run: {run_url}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# --- git plumbing -----------------------------------------------------------


def git(repo: Path | str, *args: str) -> str:
    """Run git and return stdout, raising VersionError with a usable message."""
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise VersionError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout


def _ref_lines(output: str) -> list[str]:
    """Split git's one-ref-per-line output on ``"\\n"`` only.

    A git ref name cannot contain a newline, but ``str.splitlines()`` also breaks
    on U+2028/U+2029, vertical tab, form feed, NEL, and ``\\r``. Splitting a ref
    there truncates a malformed tag into a valid-looking release before
    ``parse_tag`` - the one validator - ever sees it.
    """
    return [line for line in output.split("\n") if line]


def read_tags(repo: Path | str) -> list[str]:
    return _ref_lines(git(repo, "tag", "--list", "v*"))


def read_commit(repo: Path | str, ref: str) -> Commit:
    raw = git(repo, "show", "-s", "--format=%s%x00%b", ref)
    subject, _, body = raw.partition("\0")
    return Commit(subject.strip(), body.strip())


def is_ancestor(repo: Path | str, ancestor: str, descendant: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def read_commits(repo: Path | str, since: str | None, until: str) -> list[Commit]:
    """Read commits in ``since..until``, or the single ``until`` commit.

    A previous tag outside the released lineage is not a usable range: the old
    v1.0.x tags point at local-main commits the mirror never contained, so
    ``tag..until`` would list every mirror commit ever made. In that case the
    released commit alone describes the change.

    Records are NUL-separated (``git log -z``) and each record is
    ``subject<NUL>body``. U+001E is legal inside a commit message, so the
    previous record separator let a body containing ``\\x1e`` masquerade as a
    second commit (a ``fix:`` body carrying ``\\x1efeat:`` promoted a patch to
    a minor release). Git forbids NUL in a commit message, so splitting on it
    and pairing the fields keeps every subject and body exact.
    """
    if since is None or not is_ancestor(repo, since, until):
        return [read_commit(repo, until)]
    raw = git(repo, "log", "-z", "--format=%s%x00%b", f"{since}..{until}")
    fields = raw.split("\x00")
    if fields and fields[-1] == "":
        # `-z` terminates every record, so the stream always ends with NUL.
        fields.pop()
    if len(fields) % 2:
        raise VersionError("git log returned an incomplete subject/body record")
    commits = []
    for subject, body in zip(fields[0::2], fields[1::2], strict=True):
        commits.append(Commit(subject.strip(), body.strip()))
    return commits


def tags_pointing_at(repo: Path | str, ref: str) -> list[str]:
    return _ref_lines(git(repo, "tag", "--list", "--points-at", ref))


def release_baseline(repo: Path | str, target: str, tags: list[str]) -> str | None:
    """Return the bump baseline for ``target``, refusing an older release.

    The global highest tag is the release baseline only when its commit is an
    ancestor of the target (the normal forward release). A tag that is a
    *descendant* of the target is different: bumping from it would mint a higher
    stable version at older code, so it is refused. When the global highest is
    unrelated but a lower tag *is* reachable, the reachable tag is the baseline;
    an unrelated tag from another lineage must not win over the target's own
    ancestor. When no release tag is reachable at all, the target is on no
    release lineage: refusing is the only safe answer, because bumping from the
    unrelated highest tag would mint a stable version for code the default
    branch never contained. A release of an older or otherwise divergent commit
    must name an ancestor baseline with ``--since`` (and the target must be
    reachable from the default branch); the minted tag must not already exist
    (``next_version`` refuses that).
    """
    highest = highest_tag(tags)
    if highest is None:
        return None
    if is_ancestor(repo, highest, target):
        return highest
    if is_ancestor(repo, target, highest):
        raise VersionError(
            f"commit {target} is older than the latest release {highest}; refusing "
            f"to mint a higher version at older code. Release the current lineage, "
            f"or name an ancestor baseline explicitly with --since (and the minted "
            f"tag must not already exist)"
        )
    reachable = highest_tag(
        _ref_lines(git(repo, "tag", "--list", "--merged", target, "v*"))
    )
    if reachable is None:
        raise VersionError(
            f"commit {target} is not on the lineage of any release tag; the "
            f"highest release {highest} is unrelated, so it cannot provide a "
            f"bump baseline without minting a version from an unrelated lineage. "
            f"Release a commit reachable from the default branch, or name an "
            f"ancestor baseline explicitly with --since <ancestor> (the minted "
            f"tag must not already exist)"
        )
    return reachable


def _default_upgrading_file() -> Path:
    """The upgrade-notes owner in this tooling checkout, not the released tree."""
    return Path(__file__).resolve().parents[2] / "docs" / "UPGRADING.md"


def remote_tag_exists(repo: Path | str, remote: str, tag: str) -> bool:
    """Ask the remote whether the tag exists; an unreachable remote is an error."""
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "--tags", remote, f"refs/tags/{tag}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise VersionError(f"git ls-remote {remote} failed: {detail}")
    return bool(result.stdout.strip())


# --- command line -----------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compute the next release tag and notes.")
    parser.add_argument("--repo", default=".", help="git checkout to read tags and commits from")
    parser.add_argument("--since", help="previous release tag (default: highest existing tag)")
    parser.add_argument("--until", default="HEAD", help="commit being released (default: HEAD)")
    parser.add_argument("--remote", help="also refuse a tag that already exists on this remote")
    parser.add_argument("--image", help="immutable image reference for the notes block")
    parser.add_argument("--commit", help="released commit SHA for the notes block")
    parser.add_argument("--run-url", help="workflow run URL for the notes block")
    parser.add_argument(
        "--upgrading-file",
        help="upgrade-notes owner (default: docs/UPGRADING.md beside this script)",
    )
    parser.add_argument("--notes-file", help="write the release body here")
    parser.add_argument("--github-output", help="append tag/previous/bump/skip to this step output")
    return parser


def _run(args: argparse.Namespace) -> int:
    repo = Path(args.repo)
    if args.since is not None and parse_tag(args.since) is None:
        raise VersionError(f"previous tag {args.since!r} is not v<major>.<minor>.<patch>")

    target = git(repo, "rev-parse", "--verify", f"{args.until}^{{commit}}").strip()
    tags = read_tags(repo)
    released = [tag for tag in tags_pointing_at(repo, target) if parse_tag(tag)]
    if released:
        previous = args.since or highest_tag(tags)
        print(
            f"next_version: commit {target} is already released as "
            f"{', '.join(sorted(released))}; nothing to release",
            file=sys.stderr,
        )
        if args.github_output:
            Path(args.github_output).write_text(
                f"tag={highest_tag(released)}\nprevious={previous or ''}\nbump=skip\nskip=true\n",
                encoding="utf-8",
            )
        return 0

    if args.since is not None:
        # A mistyped baseline would silently bump from a version that never
        # existed; require the named tag to be real, and never bump from a tag
        # outside the released lineage.
        git(repo, "rev-parse", "--verify", f"refs/tags/{args.since}^{{commit}}")
        if not is_ancestor(repo, args.since, target):
            raise VersionError(
                f"previous tag {args.since} is not an ancestor of the released commit "
                f"{target}; --since must name a release on this commit's lineage"
            )
        previous = args.since
    else:
        previous = release_baseline(repo, target, tags)

    commits = read_commits(repo, previous, target)
    tag, previous, kind = next_version(tags, commits, previous=previous)
    if args.remote and remote_tag_exists(repo, args.remote, tag):
        raise VersionError(
            f"release tag {tag} already exists on {args.remote}; fetch the "
            f"remote tags and let this run use the next version"
        )

    upgrading_file = Path(args.upgrading_file) if args.upgrading_file else _default_upgrading_file()
    try:
        document = upgrading_file.read_text(encoding="utf-8")
    except OSError as exc:
        raise VersionError(
            f"cannot read upgrade notes {upgrading_file}: {exc.strerror or exc}; "
            f"every release renders the section for its computed tag"
        ) from None
    notes = render_notes(
        tag,
        previous,
        commits,
        image=args.image,
        commit=args.commit or target,
        run_url=args.run_url,
        upgrade_notes=upgrade_section(tag, document, str(upgrading_file)),
    )
    if args.notes_file:
        Path(args.notes_file).write_text(notes, encoding="utf-8")
    if args.github_output:
        Path(args.github_output).write_text(
            f"tag={tag}\nprevious={previous or ''}\nbump={kind}\nskip=false\n",
            encoding="utf-8",
        )
    print(tag)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except VersionError as exc:
        print(f"next_version: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
