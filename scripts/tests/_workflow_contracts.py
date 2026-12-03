"""One enumerator and the pure checks behind the workflow gates.

GitHub runs every ``*.yml`` **and** ``*.yaml`` file in ``.github/workflows``.
A gate that globbed only ``*.yml`` therefore audited a subset of what actually
runs: a workflow saved as ``escape.yaml`` escaped the shell-pipe, SHA-pin,
timeout, permission, release-owner, tag-push, CI-verification, and
documented-command gates. ``workflow_paths()`` is the single owner of "which
files are workflows", and ``compose_paths()`` is its sibling for the compose
contracts, so a suffix cannot be forgotten in one module and remembered in
another.

The checks themselves are pure (text/document in, messages out) so a fixture
can prove a new spelling is rejected without adding a file to the tree.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_SUFFIXES = (".yml", ".yaml")
COMPOSE_PATTERNS = ("compose*.yml", "compose*.yaml")
ACTION_NAMES = ("action.yml", "action.yaml")


def _root(root: Path | None) -> Path:
    return ROOT if root is None else Path(root)


def workflow_paths(root: Path | None = None) -> list[Path]:
    """Every workflow GitHub runs, in both accepted spellings."""
    directory = _root(root) / ".github" / "workflows"
    return sorted(
        {path for suffix in WORKFLOW_SUFFIXES for path in directory.glob(f"*{suffix}") if path.is_file()}
    )


def compose_paths(root: Path | None = None) -> list[Path]:
    """Every root compose file, in both accepted spellings."""
    base = _root(root)
    return sorted(
        {path for pattern in COMPOSE_PATTERNS for path in base.glob(pattern) if path.is_file()}
    )


def action_paths(root: Path | None = None) -> list[Path]:
    """Every local composite-action definition (both action-file spellings)."""
    base = _root(root) / ".github" / "actions"
    return sorted(
        {path for name in ACTION_NAMES for path in base.rglob(name) if path.is_file()}
    )


# --- shell safety -----------------------------------------------------------

# `curl ... | anything` - the consumer may close early. `curl ... -o file` has
# no pipe and is the supported form.
CURL_INTO_PIPE = re.compile(r"\bcurl\b.*\|")
# Any early-closing consumer in a pipeline, whoever the producer is.
EARLY_CLOSING_CONSUMER = re.compile(r"\|\s*(?:grep\s+-q|head)\b")


def pipe_offenders(text: str) -> list[str]:
    """Lines that fail a step once SIGPIPE meets ``set -o pipefail``."""
    offenders = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        if CURL_INTO_PIPE.search(line) or EARLY_CLOSING_CONSUMER.search(line):
            offenders.append(f"line {lineno}: {line.strip()}")
    return offenders


# --- action pins ------------------------------------------------------------

PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
LOCAL_ACTION = ("./",)
REUSABLE_PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
_VERSION_COMMENT = re.compile(r"#\s*(v\d+\.\d+\.\d+)")


def _uses_pairs(node: yaml.Node) -> list[tuple[yaml.Node, yaml.Node]]:
    """Every mapping pair named ``uses`` in a composed YAML tree.

    A line regex only matches ``uses:`` at the start of a scalar line, so a
    flow-style step (``- {uses: actions/checkout@v7}``) parsed as a real step
    but was invisible to the pin gate. Walking the composed nodes finds the key
    wherever YAML puts it, in workflow ``jobs.*.steps`` and in a composite
    action's ``runs.steps`` alike. The walk is iterative and remembers visited
    nodes, so a recursive YAML alias cannot loop it.
    """
    pairs: list[tuple[yaml.Node, yaml.Node]] = []
    stack = [node]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, yaml.MappingNode):
            children = []
            for key, value in current.value:
                if isinstance(key, yaml.ScalarNode) and key.value == "uses":
                    pairs.append((key, value))
                children.append(value)
            stack.extend(reversed(children))
        elif isinstance(current, yaml.SequenceNode):
            stack.extend(reversed(current.value))
    return pairs


def _version_comment(text: str, line_index: int) -> str | None:
    """The ``# vX.Y.Z`` comment on the raw line a value starts on.

    The comment is not part of the parsed node, so it is read from the source
    line. A layout that puts the value's line out of range yields ``None`` and
    is reported as a missing comment instead of raising.
    """
    lines = text.split("\n")
    if line_index < 0 or line_index >= len(lines):
        return None
    match = _VERSION_COMMENT.search(lines[line_index])
    return match.group(1) if match else None


def uses_errors(text: str) -> list[str]:
    """Unpinned actions, including steps inside local composite actions."""
    try:
        root = yaml.compose(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        prefix = f"line {mark.line + 1}: " if mark is not None else ""
        return [f"{prefix}invalid YAML: {problem}"]
    errors: list[str] = []
    for _key, value_node in _uses_pairs(root):
        lineno = value_node.start_mark.line + 1
        if not isinstance(value_node, yaml.ScalarNode):
            errors.append(f"line {lineno}: uses must be a scalar string")
            continue
        value = value_node.value
        if value.startswith(LOCAL_ACTION):
            continue
        if not PINNED.fullmatch(value):
            errors.append(f"line {lineno}: {value} is not a 40-hex commit SHA")
            continue
        comment = _version_comment(text, value_node.start_mark.line)
        if comment is None:
            errors.append(
                f"line {lineno}: {value} has no '# vX.Y.Z' comment on its line"
            )
    return errors


def remote_reusable_error(target: str, allowlist: frozenset[str]) -> str | None:
    """A remote reusable workflow must be SHA-pinned *and* explicitly allowed.

    A reusable-workflow call cannot carry ``timeout-minutes`` (GitHub rejects
    it), so the callee owns the bound. A remote callee cannot be inspected
    offline: it must be pinned so a moved tag cannot change it, and named here
    so a new remote job cannot silently run under GitHub's 360-minute default.
    """
    if not REUSABLE_PINNED.fullmatch(target):
        return f"{target} is not pinned to a full 40-hex commit SHA"
    if target not in allowlist:
        return (
            f"{target} is not in the remote reusable-workflow allowlist; "
            "its jobs would inherit GitHub's 360-minute default"
        )
    return None


def remote_reusable_job_errors(document: dict, allowlist: frozenset[str]) -> list[str]:
    errors = []
    for name, job in (document.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        target = job.get("uses")
        if isinstance(target, str) and not target.startswith("./"):
            problem = remote_reusable_error(target, allowlist)
            if problem:
                errors.append(f"{name}: {problem}")
    return errors


def unbounded_jobs(
    path: Path, allowlist: frozenset[str], seen: frozenset[Path] = frozenset()
) -> list[str]:
    """Jobs with neither a timeout nor a fully bounded local reusable callee.

    A job that calls a reusable workflow accepts only
    name/uses/with/secrets/strategy/needs/if/concurrency/permissions, so
    ``timeout-minutes`` is invalid there. Its bound is the called workflow's own
    jobs, which must each carry one; the call is checked recursively instead of
    skipped. A remote callee cannot be inspected offline, so it must be pinned
    and explicitly allowlisted or the hole is reported.
    """
    path = path.resolve()
    if path in seen:
        return [f"{path.name}: recursive reusable-workflow call"]
    seen = seen | {path}
    unbounded: list[str] = []
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for name, job in (document.get("jobs") or {}).items():
        timeout = job.get("timeout-minutes")
        if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0:
            continue
        target = job.get("uses")
        if isinstance(target, str) and target.startswith("./.github/workflows/"):
            called = (ROOT / target).resolve()
            if called.is_file():
                unbounded.extend(unbounded_jobs(called, allowlist, seen))
                continue
        if isinstance(target, str) and not target.startswith("./"):
            problem = remote_reusable_error(target, allowlist)
            if problem:
                unbounded.append(f"{path.name}:{name}: {problem}")
            continue
        unbounded.append(f"{path.name}:{name}")
    return unbounded


# --- permissions ------------------------------------------------------------

PERMISSION_SHORTHANDS = {"read-all": {}, "write-all": {"contents": "write"}}
PERMISSION_LEVELS = frozenset({"read", "write", "none"})


def normalize_permissions(value: object, *, owner: str) -> dict[str, str]:
    """Map the scalar shorthands to scopes; reject anything else loudly.

    ``permissions: read-all`` and ``permissions: write-all`` are strings, not
    mappings, so a gate that called ``.get()`` on them crashed with
    ``AttributeError`` instead of reporting the violating workflow. Read-all is
    read-only everywhere (modelled as "no explicit scopes"); write-all is
    modelled as ``contents: write`` so the least-privilege gate rejects it with
    a real message. An unknown shorthand is a malformed document, not a gate
    result, so it raises with the owner named.
    """
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            return dict(PERMISSION_SHORTHANDS[value])
        except KeyError:
            raise ValueError(
                f"{owner}: permissions must be a mapping, 'read-all', or 'write-all'; "
                f"got {value!r}"
            ) from None
    if not isinstance(value, dict):
        raise ValueError(
            f"{owner}: permissions must be a mapping, 'read-all', or 'write-all'; "
            f"got {type(value).__name__}"
        )
    normalized: dict[str, str] = {}
    for scope, level in value.items():
        if not isinstance(scope, str) or not scope:
            raise ValueError(f"{owner}: permission scope must be a non-empty string; got {scope!r}")
        if level not in PERMISSION_LEVELS:
            raise ValueError(
                f"{owner}: permission scope {scope!r} has level {level!r}; "
                f"expected one of {sorted(PERMISSION_LEVELS)}"
            )
        normalized[scope] = str(level)
    return normalized


# --- release ownership -------------------------------------------------------

RELEASE_CREATE_MARKERS = (
    "softprops/action-gh-release",
    "actions/create-release",
)
_RELEASE_API_ENDPOINT = re.compile(r"/releases(?:$|[\s'\"]|/)")
_RELEASE_API_READ = re.compile(r"/releases/(?:latest|tags|assets)\b")
_RELEASE_API_WRITE = re.compile(
    r"--method(?:=|\s+)POST\b|-X\s*POST\b|(?:^|\s)-[fF]\s|--input(?:=|\s)"
)


def _one_line(text: str) -> str:
    """Join backslash continuations so one command is one searchable line."""
    return re.sub(r"\\\s*\n\s*", " ", text)


def creates_release(step: dict) -> bool:
    """Release creation in every spelling the tree has used or could use.

    ``gh release create`` and the two release actions were the only recognised
    forms; a REST call (``gh api --method POST .../releases``, or the ``-f``
    form that implies POST) created a version with no CI verification. Read
    endpoints (``/releases/latest``, tags, assets) are not creations.
    """
    run = _one_line(str(step.get("run", "")))
    if "gh release create" in run:
        return True
    if any(marker in str(step.get("uses", "")) for marker in RELEASE_CREATE_MARKERS):
        return True
    for line in run.splitlines():
        if "gh api" not in line:
            continue
        if not _RELEASE_API_ENDPOINT.search(line) or _RELEASE_API_READ.search(line):
            continue
        if _RELEASE_API_WRITE.search(line):
            return True
    return False


def verifies_ci(step: dict) -> bool:
    """The commit-scoped CI re-verification the release gate must carry."""
    run = str(step.get("run", ""))
    return "scripts/util/verify_ci.py" in run and "--mode release" in run


TAG_REF_CONDITION = re.compile(
    r"startsWith\s*\(\s*github\.ref\s*,\s*['\"]refs/tags/"
)


def tag_push_errors(document: dict, name: str) -> list[str]:
    """Tag-triggered publication in either spelling.

    A ``push.tags`` trigger was the only checked form, so a plain ``on: push``
    workflow whose job carried
    ``if: startsWith(github.ref, 'refs/tags/')`` ran the same tag-triggered
    path unguarded. Tags are an output of the pipeline, never an input.
    """
    errors: list[str] = []
    triggers = document.get("on", document.get(True)) or {}
    if not isinstance(triggers, dict):
        return errors
    if "workflow_call" in triggers:
        errors.append(f"{name}: exposes workflow_call")
    push = triggers.get("push")
    if isinstance(push, dict) and "tags" in push:
        errors.append(f"{name}: publishes from a tag push")
    for job_name, job in (document.get("jobs") or {}).items():
        if isinstance(job, dict) and TAG_REF_CONDITION.search(str(job.get("if", ""))):
            errors.append(f"{name}:{job_name}: runs on a tag ref")
    return errors


# --- documented gate commands -----------------------------------------------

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


def normalize_docs(text: str) -> str:
    return text.replace("python3 -m", "python -m")


def undocumented_gate_commands(workflows: dict[str, str], docs: str) -> list[str]:
    """Gate commands present in a workflow but absent from the development doc."""
    haystack = normalize_docs(docs)
    missing = []
    for name, text in workflows.items():
        for script in sorted(set(GATE_SCRIPT.findall(text))):
            if script not in haystack:
                missing.append(f"{name}: {script}")
        for command in GATE_COMMANDS:
            if command in normalize_docs(text) and command not in haystack:
                missing.append(f"{name}: {command}")
    return missing


# --- required CI steps -------------------------------------------------------

# The `python` job owns these gates. Each is otherwise deletable with the whole
# suite green: pytest never executes the workflow file. The import graph and
# compileall are covered elsewhere (test_contract_gates runs the importer, and
# an import-time syntax error fails every backend-importing test), but ruff is
# the unique unpinned gate, so the lint and byte-compile commands are required
# here explicitly.
REQUIRED_CI_JOB = "python"
REQUIRED_CI_COMMANDS: tuple[str, ...] = (
    "python -m ruff check backend scripts",
    "python -m compileall -q backend",
)


def _job_steps(document: dict, job_name: str) -> list[dict]:
    jobs = document.get("jobs") if isinstance(document, dict) else None
    job = jobs.get(job_name) if isinstance(jobs, dict) else None
    steps = job.get("steps") if isinstance(job, dict) else None
    return [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []


def _normalized_run(step: dict) -> str:
    """One run body as one space-separated line, with comments dropped.

    A backslash continuation or a wrapped shell block still spells the same
    command; normalizing whitespace keeps the required-command match about the
    command, not about how the YAML laid it out. A commented-out command is not
    an invoked gate, so comment-only lines are removed first.
    """
    run = step.get("run")
    if not isinstance(run, str):
        return ""
    body = "\n".join(
        line for line in _one_line(run).split("\n") if not line.lstrip().startswith("#")
    )
    return " ".join(body.split())


def missing_required_ci_steps(
    document: dict,
    required: tuple[str, ...] = REQUIRED_CI_COMMANDS,
    job: str = REQUIRED_CI_JOB,
) -> list[str]:
    """Required gate commands absent from the CI job's steps.

    Deleting a required step leaves every test green today, because the workflow
    is not run by the suite. This turns each required command into a contract.
    """
    runs = [run for run in map(_normalized_run, _job_steps(document, job)) if run]
    missing = []
    for command in required:
        needle = " ".join(command.split())
        if not any(needle in run for run in runs):
            missing.append(f"ci.yml:{job}: missing required gate step `{command}`")
    return missing
