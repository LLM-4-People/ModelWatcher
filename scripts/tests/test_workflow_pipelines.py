"""Workflow contracts: shell safety, pinned actions, permissions, documented gates.

`grep -q` and `head` exit as soon as they have what they need, which closes the
read end. The producer then gets SIGPIPE: curl exits 23 ("Failed writing body"),
so `set -euo pipefail` fails the step even though the assertion matched. Capture
the body with `curl ... -o file` (or into a variable) and grep the file instead.

Actions are pinned to a full commit SHA with a `# vX.Y.Z` comment so a moved tag
cannot change what CI runs; Dependabot updates the SHA and the comment together.
Only the release job may write repository contents. Every CI gate command is
documented in `docs/DEVELOPMENT.md`, so a step added without a doc row fails.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
DEVELOPMENT = ROOT / "docs" / "DEVELOPMENT.md"

# `curl ... | anything` - the consumer may close early. `curl ... -o file` has
# no pipe and is the supported form.
CURL_INTO_PIPE = re.compile(r"\bcurl\b.*\|")
# Any early-closing consumer in a pipeline, whoever the producer is.
EARLY_CLOSING_CONSUMER = re.compile(r"\|\s*(?:grep\s+-q|head)\b")


def test_workflows_never_pipe_a_writer_into_an_early_closing_consumer():
    offenders = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if CURL_INTO_PIPE.search(line) or EARLY_CLOSING_CONSUMER.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "pipefail + early-closing consumer fails the step after a successful "
        "match (producer dies with SIGPIPE; curl exits 23). Capture the body "
        "with `curl ... -o <file>` and grep the file:\n" + "\n".join(offenders)
    )


def test_codeql_init_uses_the_languages_input():
    """`language:` is silently ignored by codeql-action/init.

    The action documents `languages`. A singular key produced a warning on every
    run and made both matrix jobs auto-detect and analyze every language, so the
    matrix no longer partitioned the work (duplicate analyses, doubled minutes).
    """
    document = yaml.safe_load((WORKFLOW_DIR / "codeql.yml").read_text(encoding="utf-8"))
    steps = [step for job in document["jobs"].values() for step in job["steps"]]
    init_steps = [step for step in steps if "codeql-action/init" in step.get("uses", "")]
    assert init_steps, "codeql.yml has no codeql-action/init step"
    for step in init_steps:
        inputs = step.get("with", {})
        assert "languages" in inputs, "codeql-action/init requires the `languages` input"
        assert "language" not in inputs, (
            "`language` is not a codeql-action/init input (use `languages`); "
            "the action ignores it and auto-detects every language"
        )


# --- action pins and permissions -------------------------------------------

USES_LINE = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)(?:\s+#\s*(\S.*))?\s*$")
PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
LOCAL_ACTION = ("./",)


def _uses_errors(text: str) -> list[str]:
    errors = []
    for lineno, line in enumerate(text.splitlines(), 1):
        match = USES_LINE.match(line)
        if not match:
            continue
        value, comment = match.groups()
        if value.startswith(LOCAL_ACTION):
            continue
        if not PINNED.fullmatch(value):
            errors.append(f"line {lineno}: {value} is not a 40-hex commit SHA")
        elif not comment or not re.match(r"v\d+\.\d+\.\d+", comment):
            errors.append(f"line {lineno}: {value} has no '# vX.Y.Z' comment")
    return errors


def test_every_action_is_pinned_to_a_full_commit_sha():
    offenders = []
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        offenders.extend(f"{path.name}: {error}" for error in _uses_errors(path.read_text(encoding="utf-8")))
    assert not offenders, (
        "a floating action tag can change what CI runs without a repository "
        "change; pin every action to a 40-hex SHA with a '# vX.Y.Z' comment:\n"
        + "\n".join(offenders)
    )


def test_floating_action_tag_is_rejected_by_the_contract():
    assert _uses_errors("      - uses: actions/checkout@v7\n")
    assert _uses_errors(
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
    )
    assert not _uses_errors(
        "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
    )
    assert not _uses_errors("    uses: ./.github/workflows/ci.yml\n")


def test_dependabot_keeps_github_actions_pinned_updates_available():
    """Dependabot updates a SHA pin and its version comment; keep the updater."""
    document = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    ecosystems = {update["package-ecosystem"] for update in document["updates"]}
    assert "github-actions" in ecosystems


def test_only_the_release_job_may_write_contents():
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        workflow_permissions = document.get("permissions") or {}
        assert workflow_permissions.get("contents") != "write", (
            f"{path.name}: workflow-level contents: write is not least privilege"
        )
        for name, job in (document.get("jobs") or {}).items():
            permissions = job.get("permissions") or {}
            if permissions.get("contents") == "write":
                assert path.name == "release.yml" and name == "release", (
                    f"{path.name}:{name} must not write repository contents"
                )
    release = yaml.safe_load((WORKFLOW_DIR / "release.yml").read_text(encoding="utf-8"))
    assert release["jobs"]["release"]["permissions"]["contents"] == "write"
    assert release["jobs"]["publish"]["permissions"]["packages"] == "write"


# --- CI gates are documented ------------------------------------------------

GATE_SCRIPT = re.compile(r"scripts/(?:util|tests)/[\w./-]+\.(?:py|sh)")
# Commands with no script path that still gate a workflow. The docs text is
# normalized for the two spellings the tree uses (`python`/`python3`).
GATE_COMMANDS = (
    "scripts/tests/",
    "npm run build:css",
    "node --check",
    "python -m pytest",
    "ruff check",
    "python -m compileall",
    "tests/perf-test.mjs",
    "tests/stress-ui.mjs",
)


def _normalize(text: str) -> str:
    return text.replace("python3 -m", "python -m")


def undocumented_gate_commands(workflows: dict[str, str], docs: str) -> list[str]:
    """Gate commands present in a workflow but absent from the development doc."""
    haystack = _normalize(docs)
    missing = []
    for name, text in workflows.items():
        for script in sorted(set(GATE_SCRIPT.findall(text))):
            if script not in haystack:
                missing.append(f"{name}: {script}")
        for command in GATE_COMMANDS:
            if command in _normalize(text) and command not in haystack:
                missing.append(f"{name}: {command}")
    return missing


def test_every_ci_gate_command_is_documented():
    workflows = {path.name: path.read_text(encoding="utf-8") for path in WORKFLOW_DIR.glob("*.yml")}
    missing = undocumented_gate_commands(workflows, DEVELOPMENT.read_text(encoding="utf-8"))
    assert not missing, (
        "a CI gate is not documented in docs/DEVELOPMENT.md; add it to the CI "
        "table or the verification gate:\n" + "\n".join(missing)
    )
    assert "MW_RELEASE=1" in DEVELOPMENT.read_text(encoding="utf-8")


def test_undocumented_gate_command_is_rejected_by_the_contract():
    docs = "run npm run build:css"
    fabricated = {"ci.yml": "run: python scripts/util/unknown_gate.py"}
    assert undocumented_gate_commands(fabricated, docs) == ["ci.yml: scripts/util/unknown_gate.py"]
