"""Documented figures and operational claims must match the tree.

The round-5 contract caught module counts, suite rows, and the deploy health
claim drifting from the filesystem (27 modules documented for 29, 23 rows for 33
suites, `/livez` described as a restart trigger). Round 6 added the CI job rows
and uv pin, package listings, the WebSocket message table, API contract rows
(signed trends, inclusive `until`, 404/400/422 causes), bucket and archive
semantics, and the structure-ratchet wording. Every figure is derived from the
workflow, tree, schema, OpenAPI document, or source that owns it, so a doc edit
that contradicts the code fails the build instead of a reader.
"""
from __future__ import annotations

import ast
import inspect
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from _suite_files import (
    SUITE_FILE_NAME_PATTERN,
    suite_module_paths,
    tracked_test_module_names,
)
from _workflow_contracts import compose_paths

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
TESTS = ROOT / "scripts" / "tests"
SCRIPTS = ROOT / "scripts"
DOCS = ROOT / "docs"
DEVELOPMENT = DOCS / "DEVELOPMENT.md"
DEPLOYMENT = DOCS / "DEPLOYMENT.md"
ARCHITECTURE = DOCS / "ARCHITECTURE.md"
API = DOCS / "API.md"
CONFIGURATION = DOCS / "CONFIGURATION.md"
QUALITY = DOCS / "QUALITY.md"
AGENTS = ROOT / "AGENTS.md"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
README = SCRIPTS / "README.md"
COMPOSE_FILES = compose_paths(ROOT)

SUITE_RE = re.compile(rf"`({SUITE_FILE_NAME_PATTERN})`")
# A documented suite is a *table row*: the row is the operational index, while
# prose that happens to name the same file cannot stand in for it.
SUITE_ROW_RE = re.compile(rf"^\| `({SUITE_FILE_NAME_PATTERN})` \|", re.M)
SUITE_TABLE_HEADER = "| Test file | What it covers |"
# The pytest command and requirements-dev.txt own the counts and tool list; a
# suite row that copies either is a second owner that drifts silently. The
# leading-description form catches a count that opens the cell with an
# adjective between the number and the noun ("3 rendered cases"), while a
# number in the narrative ("the round-10 durability cases") is not the row's
# own count.
HAND_MAINTAINED_COUNT_RE = re.compile(
    r"\b\d+\s+(?:cases|tests)\b"
    r"|^\| `test_[A-Za-z0-9_]+\.py` \| \d[\d,]*\s+"
    r"(?:[A-Za-z][A-Za-z0-9-]*\s+){0,2}(?:cases|tests)\b",
    re.M,
)
VALID_RESTART = re.compile(r"^(no|always|unless-stopped|on-failure(:\d+)?)$")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(path: Path) -> str:
    """Prose with line wrapping removed, so a reflow cannot hide a phrase."""
    return " ".join(_text(path).split())


def _tracked_suites(root: Path = ROOT) -> set[str]:
    suites = tracked_test_module_names(root)
    if suites is None:
        pytest.skip("not a git checkout")
    return suites


def _undocumented_suites(root: Path = ROOT, text: str | None = None) -> list[str]:
    """Tracked pytest modules (either pattern, any depth) without a table row."""
    return sorted(_tracked_suites(root) - _documented_suites(text))


def _named_suites(text: str | None = None) -> set[str]:
    """Every suite name in the document, prose and table alike."""
    return set(SUITE_RE.findall(_text(DEVELOPMENT) if text is None else text))


def _documented_suites(text: str | None = None) -> set[str]:
    """Suites that own a table row; a prose mention is not documentation."""
    return set(SUITE_ROW_RE.findall(_text(DEVELOPMENT) if text is None else text))


def _development_suite_table_rows() -> list[tuple[str, str]]:
    """The suite table only, as ``(file name, row text)`` pairs."""
    lines = _text(DEVELOPMENT).splitlines()
    try:
        start = lines.index(SUITE_TABLE_HEADER) + 1
    except ValueError:
        raise AssertionError(
            "docs/DEVELOPMENT.md has no suite-table header") from None
    rows: list[tuple[str, str]] = []
    for line in lines[start:]:
        if not line.startswith("|"):
            break
        match = SUITE_ROW_RE.match(line)
        if match:
            rows.append((match.group(1), line))
    return rows


# --- DEVELOPMENT.md figures -------------------------------------------------


def test_documented_backend_module_count_matches_tree():
    """The structure block must count what `backend/` holds, not last month's."""
    match = re.search(r"\((\d+) functional modules", _text(DEVELOPMENT))
    assert match, "DEVELOPMENT.md no longer states the backend module count"
    actual = len([p for p in BACKEND.glob("*.py") if p.name != "__init__.py"])
    assert int(match.group(1)) == actual, (
        f"DEVELOPMENT.md says {match.group(1)} functional modules; backend/ has {actual}"
    )


def test_every_tracked_suite_has_a_row_in_the_table():
    """A suite nobody documents is a gate nobody can discover."""
    missing = _undocumented_suites()
    assert not missing, f"tracked suites missing from docs/DEVELOPMENT.md: {missing}"


def test_deleting_any_suite_row_fails_even_when_prose_names_it():
    """The row is load-bearing; a prose mention must not satisfy the gate.

    Several suites are also named in the surrounding prose, so the pre-fix
    whole-document matcher accepted deleting their row. This walks every real
    row: removing it must remove the name from the documented set, and at least
    one of those removals must leave the old matcher satisfied.
    """
    text = _text(DEVELOPMENT)
    suites = sorted(_documented_suites(text))
    assert suites, "DEVELOPMENT.md's suite table is empty; the gate is blind"
    prose_accepted = []
    for suite in suites:
        row_prefix = f"| `{suite}` |"
        kept = [line for line in text.splitlines() if not line.startswith(row_prefix)]
        assert len(kept) == len(text.splitlines()) - 1, (
            f"{suite} does not own exactly one full table row")
        without_row = "\n".join(kept)
        assert suite not in _documented_suites(without_row), (
            f"deleting the {suite} row still satisfies the gate")
        if suite in _named_suites(without_row):
            prose_accepted.append(suite)
    assert prose_accepted, (
        "the control never exercised the prose loophole; no documented suite "
        "is also named in prose, so it proves nothing about the old matcher")


def test_no_documented_suite_is_missing_from_the_tree():
    """A stale row sends the reader to a file that no longer exists."""
    collected = {path.name for path in suite_module_paths(TESTS)}
    ghosts = sorted(name for name in _named_suites() if name not in collected)
    assert not ghosts, f"docs/DEVELOPMENT.md names deleted suites: {ghosts}"


def test_a_tracked_nested_or_suffix_suite_without_a_row_fails_by_name(tmp_path):
    """Both pytest patterns count at every depth, not a one-level pathspec."""
    repo = tmp_path / "repo"
    repo.mkdir()
    for relative in ("nested/round35_nested_test.py",
                     "round35_suffix_test.py"):
        path = repo / "scripts" / "tests" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_collected():\n    assert True\n",
                        encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "scripts/tests"],
                   check=True)
    table = "| Test file | What it covers |\n|---|---|\n"
    assert _undocumented_suites(repo, table) == [
        "round35_nested_test.py", "round35_suffix_test.py"]
    documented = table + (
        "| `round35_nested_test.py` | nested |\n"
        "| `round35_suffix_test.py` | suffix |\n")
    assert _undocumented_suites(repo, documented) == []


def test_development_suite_counts_and_dev_tools_have_one_owner():
    """The command owns test counts and requirements-dev.txt owns the tool list."""
    # Positive and negative controls keep the matcher from narrowing back to
    # the direct "N cases"/"N tests" form only; the two real adjective forms
    # were the S7-R33-1 blind spot.
    for synthetic in (
        "| `test_x.py` | 3 cases |",
        "| `test_x.py` | 3 rendered cases |",
        "| `test_x.py` | 8 Node-harness cases |",
    ):
        assert HAND_MAINTAINED_COUNT_RE.search(synthetic), synthetic
    for narrative in (
        "| `test_x.py` | the round-10 durability cases still cover the schema |",
        "| `test_x.py` | 55/56 full-document cases pass through one decoder |",
    ):
        assert not HAND_MAINTAINED_COUNT_RE.search(narrative), narrative

    rows = _development_suite_table_rows()
    assert rows, "the suite-table parser found no rows; the gate is blind"
    counts = [
        f"{name}: {hit}"
        for name, row in rows
        for hit in HAND_MAINTAINED_COUNT_RE.findall(row)
    ]

    tool_line = next(
        (line for line in _text(DEVELOPMENT).splitlines()
         if "`requirements-dev.txt` is **tools only**" in line),
        None,
    )
    assert tool_line, "DEVELOPMENT.md no longer states the requirements-dev contract"
    pins = re.findall(
        r"^([A-Za-z0-9_.-]+)==", _text(ROOT / "requirements-dev.txt"), re.M)
    assert pins, "requirements-dev.txt has no exact pins"
    missing = [name for name in pins if f"`{name}`" not in tool_line]

    problems = []
    if counts:
        problems.append(f"suite rows carry hand-maintained counts {counts}")
    if missing:
        problems.append(
            f"requirements-dev pins missing from the tools-only sentence {missing}")
    assert not problems, "; ".join(problems)


def test_development_names_the_tracked_architecture_reference():
    """ARCHITECTURE.md is reviewable; AGENTS.md is a deliberately local briefing."""
    text = _text(DEVELOPMENT)
    assert "docs/ARCHITECTURE.md" in text
    assert "deliberately local operator briefing" in text
    assert "not tracked" in text.split("deliberately local operator briefing")[1][:200]


def test_harness_target_is_not_a_hardcoded_deployment():
    """The harness runs against any reachable origin; no host is claimed live."""
    text = _text(DEVELOPMENT)
    flat = _flat(DEVELOPMENT)
    assert "tst-stats.ai4fun.dev" not in text, (
        "the harness section still points at a deployment that is not the test contract"
    )
    assert "`MW_TEST_URL` overrides that" in flat
    assert "staging host is optional" in flat
    assert 'curl -fsS "$MW_TEST_URL/livez"' in text


# --- DEPLOYMENT.md health/restart contract ----------------------------------


def test_deployment_does_not_claim_health_restarts_the_container():
    """Docker's restart policy acts on exit status; health is advisory."""
    text = _text(DEPLOYMENT)
    flat = _flat(DEPLOYMENT)
    assert "can restart the container" not in text
    assert "acts on the container's process exit status, not on health" in flat
    assert "a failing `/livez` restarts nothing" in flat
    # The fix must name a mechanism that actually consumes health.
    assert "Kubernetes liveness probe" in flat
    assert "`WatchdogSec`" in flat


def test_compose_files_are_present_to_audit():
    """The parametrized restart gate below must never pass vacuously."""
    assert COMPOSE_FILES, "no compose file (compose*.yml or compose*.yaml) found at the repository root"


def _compose_restart_errors(path: Path) -> list[str]:
    """Health-based restart conditions in either compose-file spelling."""
    text = _text(path)
    errors = []
    if re.search(r"restart\s*:.*(health|healthy|unhealthy)", text, re.IGNORECASE):
        errors.append(f"{path.name} wires health into a restart policy")
    services = (yaml.safe_load(text) or {}).get("services", {})
    for name, service in services.items():
        restart = service.get("restart")
        if restart is None:
            continue
        value = str(restart).strip()
        if value.startswith("$"):
            continue  # "${restart}" from .env; the value is a plain policy there
        if not VALID_RESTART.match(value):
            errors.append(f"{path.name}:{name} restart={value!r} is not a process-exit policy")
    return errors


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_restart_policy_never_consults_health(path):
    """No compose service may express a health-based restart condition."""
    errors = _compose_restart_errors(path)
    assert not errors, "\n".join(errors)


def test_yml_compose_suffix_is_collected_and_rejected(tmp_path):
    path = tmp_path / "compose.escape.yml"
    path.write_text("services:\n  x:\n    restart: until-healthy\n", encoding="utf-8")
    assert compose_paths(tmp_path) == [path]
    assert _compose_restart_errors(path), "the .yml spelling escaped the restart gate"


# --- scripts/README.md ------------------------------------------------------


def test_scripts_readme_points_at_the_canonical_testing_section():
    """The page is a pointer, not a second (stale) description of the suite."""
    text = _text(README)
    flat = " ".join(text.lower().split())
    assert "DEVELOPMENT.md#testing" in text
    assert "no database" not in flat, (
        "the suite opens a real temporary SQLite database through fresh_db"
    )
    assert "pure unit tests" not in flat
    assert "fresh_db" in text


def test_whitespace_normalisation_catches_a_wrapped_claim():
    """The original README wrapped 'no database' across a line break."""
    wrapped = "The tests are pure unit tests. No API keys, no network, no\ndatabase."
    assert "no database" not in wrapped.lower()
    assert "no database" in " ".join(wrapped.lower().split())


def _readme_script_gaps(text: str) -> list[str]:
    paths = set(re.findall(r"(?:scripts/)?((?:deploy|tests|util)/[\w./-]+\.(?:py|sh))", text))
    return sorted(path for path in paths if not (SCRIPTS / path).is_file())


def _readme_index_gaps(text: str) -> list[str]:
    dirs = {p.name for p in SCRIPTS.iterdir() if p.is_dir() and not p.name.startswith("__")}
    scripts = {f"{p.parent.name}/{p.name}" for p in [*SCRIPTS.rglob("*.sh"), *(SCRIPTS / "util").glob("*.py")]}
    return sorted([f"{d}/" for d in dirs if f"`{d}/`" not in text] + [s for s in scripts if f"`{s}`" not in text])


def test_scripts_readme_indexes_the_whole_scripts_tree():
    """Every named script resolves, and every directory/script is named."""
    text = _text(README)
    assert "util/" in text, "scripts/README.md no longer links any script"
    missing = _readme_script_gaps(text)
    assert not missing, f"scripts/README.md names missing files: {missing}"
    gaps = _readme_index_gaps(text)
    assert not gaps, f"scripts/README.md does not index: {gaps}"


def test_scripts_readme_keeps_the_standalone_gates():
    """The three tools that exist only here must stay discoverable."""
    text = _text(README)
    for name in ("_check_imports.py", "check_brand_assets.py", "scale_test_db.py"):
        assert name in text


def _wrapped_rule_blocks(path: Path) -> list[str]:
    """Blank-line paragraphs, with each Markdown table row kept separate."""
    blocks: list[str] = []
    for chunk in re.split(r"\n\s*\n", _text(path)):
        lines = [line.strip() for line in chunk.splitlines() if line.strip()]
        if path.suffix != ".md":
            blocks.append(" ".join(" ".join(lines).split()))
            continue
        prose: list[str] = []
        for line in lines:
            if line.startswith("|"):
                if prose:
                    blocks.append(" ".join(" ".join(prose).split()))
                    prose = []
                blocks.append(" ".join(line.split()))
            else:
                prose.append(line)
        if prose:
            blocks.append(" ".join(" ".join(prose).split()))
    return blocks


_CONVENTIONAL_HEADER_RE = re.compile(r"\b[a-z][a-z0-9-]*(?:\([^)]*\))?!:")


def _bang_rule_is_qualified(block: str) -> bool:
    """A block qualifies `!` by naming the rule or showing a real header."""
    return ("conventional header" in block
            or "bare `!` is not" in block
            or _CONVENTIONAL_HEADER_RE.search(block) is not None)


def test_every_breaking_bang_copy_is_qualified():
    """A bare `!` is a patch in every document and script copy of the rule."""
    row = next(
        (line for line in _text(README).splitlines()
         if line.startswith("| `util/next_version.py` |")),
        None,
    )
    assert row, "scripts/README.md has no next_version.py row"
    assert "conventional header (`type(scope)!:` / `type!:`)" in row
    assert "a bare `!` is not" in row
    assert "`!`/`BREAKING CHANGE` is major" not in row
    for path in (DEVELOPMENT, SCRIPTS / "util" / "sync_github_tree.sh", README):
        for block in _wrapped_rule_blocks(path):
            if "BREAKING CHANGE" in block and "!" in block:
                assert _bang_rule_is_qualified(block), (path.name, block)
    assert "`!`/`BREAKING CHANGE` major" not in _text(DEVELOPMENT)
    sync = _text(SCRIPTS / "util" / "sync_github_tree.sh")
    assert "`!`/`BREAKING CHANGE` is a" not in sync
    assert "!/BREAKING CHANGE: major" not in sync


# --- shared helpers for the cross-document contracts ------------------------

_NUMBER_WORDS = {
    1: "one", 2: "two", 3: "three", 4: "four", 5: "five",
    6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten",
}


def _section(text: str, heading: str, *, max_level: int) -> str:
    """Return a heading's body, stopping at the next heading of that level."""
    start = text.index(heading) + len(heading)
    match = re.search(rf"\n#{{1,{max_level}}} ", text[start:])
    return text[start:start + match.start()] if match else text[start:]


def _response_line(section: str, code: str) -> str:
    match = re.search(rf"^- `{code}`:(.*)$", section, re.M)
    assert match, f"no documented {code} response in this section"
    return match.group(1)


def _constant(path: Path, name: str):
    tree = ast.parse(_text(path))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name
            for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{path.name} no longer defines {name}")


def _openapi() -> dict:
    from backend.main import app

    return app.openapi()


# --- CI / package listings --------------------------------------------------


def test_ci_job_rows_and_uv_pin_come_from_the_workflow():
    """A job added to CI without a row (or a row for a deleted job) is drift."""
    workflow = yaml.safe_load(_text(WORKFLOW))
    jobs = workflow["jobs"]
    section = _section(_text(DEVELOPMENT), "### Continuous integration", max_level=2)
    flat = " ".join(section.split())
    word = _NUMBER_WORDS.get(len(jobs))
    assert word, f"extend the number-word map for {len(jobs)} CI jobs"
    assert f"runs {word} jobs" in flat, (
        f"docs/DEVELOPMENT.md must say the workflow runs {word} jobs"
    )
    documented = set(re.findall(r"^\| `([a-z][a-z0-9_-]*)` \|", section, re.M))
    assert documented == set(jobs), (
        f"CI job rows {sorted(documented)} do not match workflow jobs {sorted(jobs)}"
    )

    setup_uv = next(
        step for job in jobs.values() for step in job["steps"]
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv")
    )
    pin = str(setup_uv["with"]["version"])
    assert f"`{pin}`" in section, (
        f"docs/DEVELOPMENT.md must name the workflow's uv pin {pin}"
    )

    needs = jobs["docker"].get("needs", [])
    needs = [needs] if isinstance(needs, str) else needs
    if "lock" in needs:
        assert "Docker job depends on this one" in flat


def _frontend_composition() -> tuple[set[str], set[str]]:
    """(ES modules, classic scripts) from each file's own module syntax."""
    es: set[str] = set()
    classic: set[str] = set()
    for path in (ROOT / "frontend" / "js").glob("*.js"):
        (es if re.search(r"(?m)^export\b", _text(path)) else classic).add(path.name)
    return es, classic


def _frontend_modules() -> set[str]:
    """Every top-level frontend JS file; ``js/vendor/`` is a dependency, not a module."""
    es, classic = _frontend_composition()
    return es | classic


def test_backend_and_frontend_listings_match_the_tree():
    """The structure blocks must name every module they claim to list."""
    modules = sorted(p.name for p in BACKEND.glob("*.py") if p.name != "__init__.py")
    development = _text(DEVELOPMENT)
    architecture = _text(ARCHITECTURE)
    for doc in (development, architecture):
        missing = [name for name in modules if name not in doc]
        assert not missing, f"backend modules missing from a package listing: {missing}"

    match = re.search(r"\((\d+) functional modules \+ __init__\.py\)", development)
    assert match and int(match.group(1)) == len(modules)
    match = re.search(r"There are (\d+) Python files: (\d+) functional modules", architecture)
    assert match, "docs/ARCHITECTURE.md no longer states the package file count"
    assert int(match.group(1)) == len(modules) + 1
    assert int(match.group(2)) == len(modules)

    backend_heading = re.search(r"### Backend \(`backend/` - (\d+) modules\)", architecture)
    assert backend_heading and int(backend_heading.group(1)) == len(modules)
    frontend_es, frontend_classic = _frontend_composition()
    frontend = _frontend_modules()
    assert not (frontend_es & frontend_classic)
    assert frontend_es | frontend_classic == frontend
    counts = (len(frontend), len(frontend_es), len(frontend_classic))

    frontend_heading = re.search(
        r"### Frontend \(`frontend/js/` - (\d+) files: (\d+) ES modules plus (\d+) classic script\)",
        architecture,
    )
    assert frontend_heading, "docs/ARCHITECTURE.md no longer states the frontend composition"
    assert tuple(int(value) for value in frontend_heading.groups()) == counts
    development_modules = re.search(
        r"js/\s+# (\d+) JS files \((\d+) ES modules \+ (\d+) classic pre-paint", development
    )
    assert development_modules, "docs/DEVELOPMENT.md no longer states the module composition"
    assert tuple(int(value) for value in development_modules.groups()) == counts
    toc_line = next(
        line for line in architecture.splitlines() if line.startswith("  - [Frontend]")
    )
    assert f"{len(frontend)} files" in toc_line
    assert f"{len(frontend_es)} ES modules" in toc_line
    assert f"{len(frontend_classic)} classic" in toc_line
    assert "ES modules, no bundler" not in toc_line


def test_frontend_dependency_graph_names_every_module():
    """The fenced dependency graph must name every module, not only count them."""
    architecture = _text(ARCHITECTURE)
    graph = architecture.split("### Frontend (", 1)[1].split("```", 2)[1]
    named = set(re.findall(r"[a-z][a-z0-9-]*\.js", graph))
    modules = _frontend_modules()
    assert modules - named == set(), (
        f"frontend dependency graph omits: {sorted(modules - named)}")
    assert named - modules == set(), (
        f"frontend dependency graph names unknown modules: {sorted(named - modules)}")


# --- Architecture import graphs --------------------------------------------

_IMPORT_MENTION_RE = re.compile(r"`?([a-z][a-z0-9_]*)\.py`?(\s+lazily)?")


def _backend_imports(name: str) -> tuple[set[str], set[str]]:
    """(module-level, lazy) backend imports declared by one module."""
    module_level: set[str] = set()
    lazy: set[str] = set()

    def targets(node: ast.AST) -> set[str]:
        if isinstance(node, ast.Import):
            return {alias.name.split(".")[1] for alias in node.names
                    if alias.name.startswith("backend.")}
        if isinstance(node, ast.ImportFrom) and node.module == "backend":
            return {alias.name.split(".")[0] for alias in node.names}
        if (isinstance(node, ast.ImportFrom) and node.module
                and node.module.startswith("backend.")):
            return {node.module.split(".")[1]}
        return set()

    def visit(node: ast.AST, *, in_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, in_function=True)
                continue
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                (lazy if in_function else module_level).update(targets(child))
                continue
            visit(child, in_function=in_function)

    visit(ast.parse(_text(BACKEND / name)), in_function=False)
    return module_level, lazy


def _import_mentions(text: str) -> tuple[set[str], set[str]]:
    """(module-level, explicitly lazy) names mentioned in one clause."""
    module_level: set[str] = set()
    lazy: set[str] = set()
    for match in _IMPORT_MENTION_RE.finditer(text):
        (lazy if match.group(2) else module_level).add(match.group(1))
    return module_level, lazy


def _cold_graph_clauses(architecture: str, module: str) -> tuple[str, str]:
    """The forward-import and reverse-importer clauses of one cold graph line."""
    line = next(
        line for line in architecture.splitlines()
        if line.startswith(f"{module}.py (imports ")
    )
    forward = line.split("(imports ", 1)[1].split(";", 1)[0]
    reverse = line.split("imported by ", 1)[1]
    reverse = re.split(r";\s|,\s+and receives\b|\)$", reverse, maxsplit=1)[0]
    return forward, reverse


def test_architecture_cold_tier_graph_derives_every_import_edge():
    """The cold graph must derive forward, reverse, and lazy edges from AST."""
    architecture = _text(ARCHITECTURE)
    graph = {
        path.stem: _backend_imports(path.name)
        for path in BACKEND.glob("*.py")
        if path.name != "__init__.py"
    }
    cold_modules = ("coldstore", "cold_db", "coltypes")
    importers = {
        module: {
            name for name, (level, lazy) in graph.items()
            if module in level or module in lazy
        }
        for module in cold_modules
    }
    for module in cold_modules:
        forward, reverse = _cold_graph_clauses(architecture, module)
        documented_level, documented_lazy = _import_mentions(forward)
        actual_level, actual_lazy = graph[module]
        assert documented_level == actual_level, (
            f"{module}.py graph imports {sorted(documented_level)} "
            f"!= AST {sorted(actual_level)}")
        assert documented_lazy == actual_lazy, (
            f"{module}.py graph lazy imports {sorted(documented_lazy)} "
            f"!= AST {sorted(actual_lazy)}")
        documented_importers, _ = _import_mentions(reverse)
        assert documented_importers == importers[module], (
            f"{module}.py graph importers {sorted(documented_importers)} "
            f"!= AST {sorted(importers[module])}")
    for marker in ("- `coldstore.py` owns", "- `cold_db.py` owns", "- `coltypes.py` owns"):
        paragraph = next(
            line for line in architecture.splitlines() if line.startswith(marker)
        )
        clause = re.split(r";|\.\s", paragraph.split("It imports ", 1)[1], maxsplit=1)[0]
        documented_level, documented_lazy = _import_mentions(clause)
        module = marker.split("`", 2)[1].removesuffix(".py")
        actual_level, actual_lazy = graph[module]
        assert documented_level == actual_level, (
            f"{marker} imports {sorted(documented_level)} != AST {sorted(actual_level)}")
        assert documented_lazy == actual_lazy, (
            f"{marker} lazy imports {sorted(documented_lazy)} "
            f"!= AST {sorted(actual_lazy)}")
    assert "It imports only `state.py` (plus stdlib/`orjson`)" not in architecture
    assert "It imports only `state.py` and `coldstore.py`" not in architecture


# --- WebSocket / REST contracts --------------------------------------------


def test_websocket_table_covers_every_server_broadcast():
    """The table is the target of API.md's link; it must stay complete."""
    broadcast_modules = (
        BACKEND / "config.py", BACKEND / "notifications.py",
        BACKEND / "scheduler.py", BACKEND / "websocket.py",
    )
    types: set[str] = set()
    for path in broadcast_modules:
        tree = ast.parse(_text(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant) and key.value == "type"
                    and isinstance(value, ast.Constant) and isinstance(value.value, str)
                ):
                    types.add(value.value)
    assert types, "no broadcast 'type' literals found in the WS-producing modules"

    section = _section(_text(ARCHITECTURE), "## WebSocket message types", max_level=2)
    documented = set(re.findall(r"^\| `([a-z_]+)` \|", section, re.M))
    assert documented == types, (
        f"WebSocket table rows {sorted(documented)} do not match broadcasts {sorted(types)}"
    )
    assert "sync_prefs" not in documented, "sync_prefs is client-to-server, not a broadcast"
    assert "ARCHITECTURE.md#websocket-message-types" in _text(API)


def test_api_endpoint_and_tag_counts_match_the_openapi_document():
    spec = _openapi()
    operations = [
        (path, method) for path, item in spec["paths"].items()
        for method in item if method in {"get", "post", "put", "delete", "patch"}
    ]
    tags = {
        tag for item in spec["paths"].values() for operation in item.values()
        if isinstance(operation, dict) for tag in operation.get("tags", [])
    }
    flat = _flat(API)
    assert f"exposes {len(operations)} REST endpoints across {len(tags)} tags" in flat


def test_metrics_404_and_inclusive_until_match_the_document_and_code():
    spec = _openapi()["paths"]["/api/metrics"]["get"]
    responses = spec["responses"]
    assert "404" in responses, sorted(responses)
    assert "Model not found" in responses["404"]["description"]

    metrics_section = _section(_text(API), "### GET /api/metrics", max_level=3)
    assert "`404`: Model not found" in metrics_section
    until_row = next(
        line for line in metrics_section.splitlines() if line.startswith("| `until` |")
    )
    assert "at or before" in until_row and "inclusive" in until_row.lower()
    assert "only results before" not in until_row

    until = next(p for p in spec["parameters"] if p["name"] == "until")
    assert "at or before" in until["description"]


def test_client_error_and_prefs_causes_keep_handler_and_schema_apart():
    """Body validation (422) must not be documented as the handler's 400."""
    from pydantic import ValidationError

    from backend.schemas import ClientErrorBody, PushUpdatePrefsBody

    with pytest.raises(ValidationError):
        ClientErrorBody()
    with pytest.raises(ValidationError):
        PushUpdatePrefsBody(prefs=[])

    api = _text(API)
    client = _section(api, "### POST /api/client-error", max_level=3)
    assert "blank" in _response_line(client, 400).lower()
    assert "422" in client and "ClientErrorBody" in client

    prefs = _section(api, "### PUT /api/push/preferences", max_level=3)
    bad_request = _response_line(prefs, 400).lower().replace("*", "")
    assert "invalid prefs values" not in bad_request
    assert "out-of-range tier" not in bad_request
    assert "auth" in bad_request and "endpoint" in bad_request and "client_id" in bad_request
    assert "non-object" in bad_request and "422" in bad_request


def test_push_prefs_and_subscribe_status_causes_match_the_handlers():
    """OpenAPI and API.md name only causes the handlers can actually produce."""
    api = _text(API)
    spec = _openapi()

    prefs_doc = _response_line(
        _section(api, "### PUT /api/push/preferences", max_level=3), 400)
    prefs_spec = spec["paths"]["/api/push/preferences"]["put"]["responses"]["400"]["description"]
    for text in (prefs_doc, prefs_spec):
        lowered = text.lower().replace("*", "")
        assert "auth" in lowered, text
        assert "endpoint" in lowered and "client_id" in lowered, text
        assert "out-of-range tier" not in lowered, text
        assert "invalid prefs values" not in lowered, text

    subscribe_doc = _response_line(
        _section(api, "### POST /api/push/subscribe", max_level=3), 503)
    subscribe_spec = spec["paths"]["/api/push/subscribe"]["post"]["responses"]["503"]["description"]
    for text in (subscribe_doc, subscribe_spec):
        assert "max_total" in text or "table" in text.lower(), text


# --- Measurement / persistence claims --------------------------------------


def test_trend_changes_are_signed_and_the_example_agrees_with_its_direction():
    api = _text(API)
    assert "absolute delta" not in api.lower()

    pairs = re.findall(
        r'"direction":\s*"(improving|degrading|stable)",\s*"change":\s*(-?\d+(?:\.\d+)?)',
        api,
    )
    assert pairs, "the trends example no longer carries direction/change pairs"
    for direction, change in pairs:
        value = float(change)
        if direction == "degrading":
            assert value <= 0, f"degrading paired with change {value}"
        elif direction == "improving":
            assert value >= 0, f"improving paired with change {value}"
    assert '"direction": "degrading", "change": -2.1' in api

    from backend import stats

    assert "speed_score" in stats._SIGNED_TREND_METRICS
    assert "reliability_score" not in stats._SIGNED_TREND_METRICS
    trends = api.split("**`trends` shape**", 1)[1].split("**`providers` sibling**", 1)[0]
    assert "magnitude" in trends.lower()


def test_bucket_policy_matches_the_single_cell_grid():
    from backend import db, stats

    assert hasattr(stats, "CELL_SNAP")
    assert hasattr(db, "_SQL_CELL")
    api = _flat(API)
    architecture = _flat(ARCHITECTURE)
    for flat in (api, architecture):
        assert "CELL_SNAP" in flat and "_cell_index" in flat
        assert "integer cell index" in flat
        assert "3 decimals" in flat and "exact" in flat
        without_negation = flat.replace("no p10/p90 band", "")
        assert "p10" not in without_negation and "p90" not in without_negation
    assert "FLOOR(ts_epoch" not in architecture


def test_archive_sequence_and_retention_reconcile_match_the_code():
    from backend import db

    source = inspect.getsource(db.archive_models)
    body = source.split('"""', 2)[2]
    positions = [
        body.index("_reserve_archiving"),
        body.index("write_batcher.flush"),
        body.index("prune_trailing_failures"),
        body.index("set_archived"),
    ]
    assert positions == sorted(positions), "reserve -> flush -> prune -> persist order changed"

    architecture = _flat(ARCHITECTURE)
    assert "reserves the candidates" in architecture
    assert "flushes the write batcher, re-checks the `running_*` sets" in architecture
    assert "A failed flush or prune archives nothing" in architecture

    retention = inspect.getsource(db.delete_old_results)
    assert "first_ts_epoch" in retention and "_bump_entry_versions" in retention
    assert "NOT_ARCHIVED_SQL" in retention
    assert "model_key IS NOT NULL" in db.NOT_ARCHIVED_SQL
    assert "filters `model_key IS NOT NULL`" in architecture
    integrity = _text(TESTS / "test_db_integrity.py")
    assert "VALUES (NULL, 1, 0)" in integrity
    assert "delete_old_results(cutoff, db.cache_stamp()) == 1" in integrity
    assert "re-derives `model_state.first_ts_epoch`" in architecture
    assert "archived models are retained history" in architecture

    quality = _flat(QUALITY)
    assert "A manual archive" in quality and "next config reload" in quality


def test_deployment_reports_advisory_cold_bounds_without_refusing_boot():
    """Timestamp bounds outside a chunk period never refuse boot."""
    bullet = next(
        line for line in _text(DEPLOYMENT).splitlines()
        if line.startswith("- `metrics.cold_chunk_period_seconds`")
    )
    assert "refuses a chunk whose timestamp bounds" not in bullet
    assert "reports, without refusing" in bullet
    audit_chunks = _constant(BACKEND / "db.py", "_COLD_BOUND_AUDIT_CHUNKS")
    word = _NUMBER_WORDS.get(audit_chunks)
    assert word, f"extend the number-word map for {audit_chunks} audit chunks"
    assert f"at most {word} suspicious chunks" in bullet


def test_configuration_documents_the_two_ws_capacity_populations():
    """`server.max_connections` is HTTP-only; the WS caps are final, not pending."""
    configuration = _flat(CONFIGURATION)
    assert "until the round-11" not in configuration
    assert "websocket.max_connections_per_ip" in configuration
    row = next(
        line for line in _text(CONFIGURATION).splitlines()
        if line.startswith("| `max_connections` |") and "HTTP" in line
    )
    assert "separate population" in row


def _example_comment_above(lines: list[str], key: str) -> str:
    """The contiguous operator comment immediately above a YAML key line."""
    comment: list[str] = []
    for line in reversed(lines[:lines.index(key)]):
        if not line.lstrip().startswith("#"):
            break
        comment.append(line)
    return "\n".join(reversed(comment))


def test_app_example_documents_the_ws_transport_and_per_source_caps():
    """The copied example must name the transport owners and the /64 bucket."""
    lines = _text(ROOT / "config" / "app.yaml.example").splitlines()
    transport_key = "  max_connections: 2000"
    per_source_key = "  max_connections_per_ip: 32"
    assert transport_key in lines, "the example no longer sets max_connections"
    assert per_source_key in lines, "the example no longer sets max_connections_per_ip"

    transport = _example_comment_above(lines, transport_key)
    assert "UVICORN_WS_PING_INTERVAL" in transport
    assert "UVICORN_WS_PING_TIMEOUT" in transport
    assert "UVICORN_WS_MAX_SIZE" in transport
    assert "inbound frame ceiling" in " ".join(transport.replace("#", " ").split())

    per_source = _example_comment_above(lines, per_source_key)
    assert per_source, "max_connections_per_ip lost its operator comment"
    assert "Per-client-source" in per_source
    assert "IPv4 address or IPv6 /64" in per_source
    assert "Per-client-IP" not in per_source


def test_durable_writer_executor_claim_matches_the_call_sites():
    """The executor claim is the inverted one: every durable write uses it.

    Result writes, audit/probe rows, retention purges, push subscriptions,
    registry/archive config sync, metadata, trends, and storage maintenance all
    submit through ``db.run_write`` onto the db-owned single-thread executor;
    reads, CPU work, and network stay on the loop's default executor. The
    mechanical half (no durable writer on ``asyncio.to_thread``, no coroutine
    reaching a writer outside ``run_write``) lives in
    ``test_durable_write_executor.py``.
    """
    from backend import db as db_mod

    architecture = _flat(ARCHITECTURE)
    assert "every durable write" in architecture.lower()
    assert "db-owned single-thread executor" in architecture
    assert "loop's default executor" in architecture
    assert "result writes" not in architecture.lower()

    run_write = inspect.getsource(db_mod.run_write)
    assert "every durable writer" in run_write.lower()
    assert "asyncio.to_thread" in run_write
    assert "result writes" not in run_write.lower()
    # One owner for the wrapper: no private alias survives the rename.
    assert not hasattr(db_mod, "_await_write")

    persist = inspect.getsource(db_mod._persist_record)
    assert "run_write(" in persist
    assert "asyncio.to_thread" not in persist


def test_structure_ratchet_numbers_and_javascript_coverage_are_documented():
    file_cap = _constant(TESTS / "test_structure.py", "PRODUCTION_FILE_CAP")
    function_cap = _constant(TESTS / "test_structure.py", "FUNCTION_CAP")
    development = _flat(DEVELOPMENT)
    assert f"production files may not exceed {file_cap} lines" in development
    assert f"production Python functions {function_cap}" in development
    assert "shipped JavaScript" in development and "frontend/sw.js" in development
    assert "JavaScript function length is not measured" in development

    quality = _flat(QUALITY)
    assert f"{file_cap}-line production cap" in quality
    assert f"production Python functions stay at {function_cap}" in quality
    assert "JavaScript function length is not measured" in quality
    # The policy may name the gate, never a point-in-time "green" state: the
    # round-12 record claimed the ratchet was green while --check was red, and
    # no test read that sentence. The pin is the only owner of the verdict.
    # `_flat` removes line wrapping, so the window is sentence-scoped: a
    # legitimate "green gate" sentence elsewhere in the record must not match.
    assert not re.search(
        r"ratchet[^.]{0,160}\b(?:green|clean|passing)\b"
        r"|\b(?:green|clean|passing)\b[^.]{0,160}ratchet",
        quality, re.I,
    ), (
        "docs/QUALITY.md must not assert a point-in-time green state for the "
        "structure ratchet; the pin is the gate, the allowlist is the evidence"
    )
    assert "pin_structure.py --check" in quality


def test_score_weight_keys_are_derived_from_the_scoring_tables():
    from backend import stats

    configuration = _text(CONFIGURATION)
    consistency_row = next(
        line for line in configuration.splitlines()
        if line.startswith("| `consistency.weights` |")
    )
    speed_row = next(
        line for line in configuration.splitlines()
        if line.startswith("| `speed.weights` |")
    )
    consistency = set(re.findall(r"`([a-z_]+)`", consistency_row)) - {"consistency.weights"}
    speed = set(re.findall(r"`([a-z_]+)`", speed_row)) - {"speed.weights"}
    assert consistency == set(stats._CONSISTENCY_METRICS)
    assert speed == set(stats._SPEED_METRICS)

    flat = _flat(CONFIGURATION)
    assert "stats._CONSISTENCY_METRICS" in flat and "stats._SPEED_METRICS" in flat
    assert "scores.<section>.weights.<key>" in flat
    config_source = _text(BACKEND / "config_validation.py")
    assert "_CONSISTENCY_METRICS" in config_source and "_SPEED_METRICS" in config_source


def test_single_source_owner_claims_match_the_modules():
    from backend import http_utils, security, state

    assert isinstance(state.CARD_BUCKETS, int)
    assert not hasattr(http_utils, "CARD_BUCKETS")
    assert hasattr(security, "single_line")
    assert not hasattr(http_utils, "single_line")

    docs = " ".join(_flat(p) for p in DOCS.glob("*.md"))
    assert "http_utils.CARD_BUCKETS" not in docs
    assert "state.CARD_BUCKETS" in docs
    assert "security.single_line()" in _flat(ARCHITECTURE)


def test_http_edge_and_js_rewrite_claims_match_the_code():
    from backend import http_utils

    assert hasattr(http_utils, "accepts_gzip")
    api = _flat(API)
    architecture = _flat(ARCHITECTURE)
    for flat in (api, architecture):
        assert "gzip;q=0" in flat and "Accept-Encoding" in flat
    assert "`_js_tree_identity()` is scanned once per request" in architecture
    assert "not memoized across requests" in architecture
    assert "LIVENESS_PATH" in _text(BACKEND / "middleware.py")
    assert "connection limiter exempts `/livez` only" in architecture
    assert "accepts_gzip" in _text(BACKEND / "http_utils.py")


def test_quality_record_keeps_each_round_separate():
    text = _text(QUALITY)
    quality = _flat(QUALITY).replace("*", "")
    section = _section(text, "### Round 6 follow-up", max_level=3)
    section_flat = " ".join(section.split())
    assert "### Round 6 follow-up" in text
    assert "1 P0 · 23 P1 · 56 P2" in quality
    assert "51 findings: 0 P0 · 16 P1 · 35 P2" in section_flat
    assert "not folded into it" in quality
    assert "after rounds 5, 6, and 7" in quality
    assert "[Round 6 follow-up](#round-6-follow-up)" in text

    round7 = _section(text, "### Round 7 follow-up", max_level=3)
    round7_flat = " ".join(round7.split())
    assert "76 findings: 0 P0 · 3 P1 · 27 P2 · 46 P3" in round7_flat
    assert "Verification follow-up (M)" in round7_flat
    assert "[Round 7 follow-up](#round-7-follow-up)" in text
    assert "config_validation.py" in round7_flat


def test_tracked_chart_residual_matches_the_v128_owner():
    """The public residual row must carry the shipped measurement and bound."""
    from backend import config_validation as cv

    rows = [
        line for line in _text(QUALITY).splitlines()
        if line.startswith("| A legal 20,000-row text chunk charts at")
    ]
    assert len(rows) == 1, "the tracked chart residual row is missing or duplicated"
    row = rows[0]
    assert "98.7 MiB" in row
    assert "deferred" not in row
    assert "93.13" not in row and "4.13" not in row
    assert "516 MiB" not in row and "23.8 MiB" not in row
    accepted = cv._history_worst_model_limit(720, 64, 512)
    assert accepted == 55
    assert f"{accepted} models" in row
    total = (accepted * 720 * cv._HISTORY_WORST_RECORD_BYTES
             / cv._BYTES_PER_MB + cv._history_reserved_mib(64))
    assert f"{total:.2f} MiB" in row
    assert "510.58 MiB" in row
    assert "512.59 MiB" in row


def test_quality_delivery_row_attributes_the_v128_counts_to_round_32():
    """The cumulative row must not credit a historical round with today's counts.

    The numeric gate lives in test_docs_round28_contract.py; this one pins the
    attribution so a global number refresh cannot leave a false history.
    """
    rows = [
        line for line in _text(QUALITY).splitlines()
        if line.startswith("| Delivery and docs |")
    ]
    assert len(rows) == 1, "the Delivery and docs status row is missing or duplicated"
    row = rows[0]
    claim = re.compile(
        r"\b\d[\d,]*\s+(?:workflow/release|updater/preflight|installer)\b"
        r"|remain \d[\d,]*, \d[\d,]*, and \d[\d,]*")
    sentences = re.split(r"(?<=\.)\s+", row)
    for sentence in sentences:
        if "Round 28" in sentence or "Round 31" in sentence:
            assert not claim.search(sentence), (
                "current suite counts are credited to a historical round: "
                + sentence)
    round32 = [sentence for sentence in sentences if "Round 32" in sentence]
    assert len(round32) == 1, "the Delivery row must keep one Round 32 sentence"
    assert "workflow/release" in round32[0]
    assert "updater/preflight deploy tests" in round32[0]


def test_quality_attributes_the_round33_workflow_and_render_tests():
    """The eleven workflow tests are job-timeout; render gates live elsewhere."""
    row = next(
        line for line in _text(QUALITY).splitlines()
        if line.startswith("| Delivery and docs |")
    )
    assert "job-timeout and render-inventory gates" not in row
    assert "eleven new workflow tests are the job-timeout/budget gates" in row
    assert "six new rendered-inventory/release-registry tests are in `test_release_upgrade_notes.py`" in row
    notes_row = next(
        line for line in _text(DEVELOPMENT).splitlines()
        if line.startswith("| `test_release_upgrade_notes.py` |")
    )
    assert "rendered inventory" in notes_row
    assert "collectreport" in notes_row


def test_write_seq_and_unused_index_end_state_match_the_schema_and_docs():
    from backend import db, migrations

    assert "write_seq" in db.SCHEMA_SQL
    assert db.UNUSED_INDEXES == ("idx_results_provider_ts", "idx_results_model_ts")
    for name in db.UNUSED_INDEXES:
        # Exact identifier, not a prefix: idx_results_model_ts_asc is a
        # different index and must not satisfy (or trip) this check.
        assert f"CREATE INDEX IF NOT EXISTS {name}\n" not in db.SCHEMA_SQL

    versions = {version: name for version, name, _ in migrations._MIGRATIONS}
    assert versions.get(36) == "write_seq"
    assert versions.get(37) == "drop_unused_indexes_final"

    architecture = _flat(ARCHITECTURE)
    quality = _flat(QUALITY)
    for flat in (architecture, quality):
        assert "write_seq" in flat
    assert "v36" in architecture and "v37" in architecture
    assert "db.drop_unused_indexes()" in architecture
    assert "fails the boot" in architecture and "write_seq" in architecture

    agents = _flat(AGENTS) if AGENTS.exists() else ""
    if agents:
        assert "v36 (`write_seq`)" in agents and "v37 (`drop_unused_indexes_final`)" in agents


def test_schema_owner_is_named_schema_sql_and_validation_lives_in_config_validation():
    from backend import config, config_validation, db

    assert hasattr(db, "SCHEMA_SQL")
    assert not hasattr(db, "_SCHEMA_SQL")
    docs = " ".join(_flat(p) for p in DOCS.glob("*.md"))
    assert "_SCHEMA_SQL" not in docs
    assert "SCHEMA_SQL" in docs
    if AGENTS.exists():
        agents = _flat(AGENTS)
        assert "_SCHEMA_SQL" not in agents
        assert "SCHEMA_SQL" in agents
        assert "config_validation.py" in agents

    assert hasattr(config_validation, "validate_app_config")
    assert "def validate_app_config" not in _text(BACKEND / "config.py")
    assert config._validate_config is config_validation.validate_app_config
    assert "config_validation.py" in _flat(ARCHITECTURE)


def test_display_value_is_the_shared_printed_number_rule():
    from backend import stats

    assert stats.display_value("ttft", 999.96) == 999.9
    assert stats.display_value("tps", 29.97) == 30.0
    assert stats.display_value("raw_p99_itl_ms", 0.02) == 0.02
    assert stats.display_value("tps", None) is None

    stats_source = _text(BACKEND / "stats.py")
    format_source = _text(ROOT / "frontend" / "js" / "format.js")
    assert "frontend/js/format.js::displayValue" in stats_source
    assert "export function displayValue(metric, raw, dec = null)" in format_source
    architecture = _flat(ARCHITECTURE)
    assert "display_value" in architecture and "displayValue" in architecture
    assert "999.96" in architecture


def test_terminal_max_and_history_eligibility_match_the_server_helpers():
    from backend import stats

    chart = inspect.getsource(stats._compute_available_ranges_uncached)
    history = inspect.getsource(stats._compute_history_ranges_uncached)
    assert "c.benchmark_interval * 4" in chart
    assert "last_bench" in chart and "bench_count < 2" in chart
    assert 'result.append("max")' in chart
    assert "drops the chart's resolution floor" in history
    assert "last_benchmark_epoch" in history and "last_health_epoch" in history
    assert 'result.append("max")' in history

    api = _flat(API)
    configuration = _flat(CONFIGURATION)
    assert "Always ends with the semantic key" in api
    assert "one row is enough" in api and "one row is enough" in configuration
    assert "terminal" in configuration.lower() or "semantic key" in configuration
    assert "archived models keep their test, audit, and probe history" in configuration


def test_verification_followup_owners_match_the_code():
    from backend import db, stats

    assert "final_checks" in inspect.getsource(stats.entry_trends)
    for fn in (db.record_result_async, db.record_retry_async):
        assert "entry_trends" in inspect.getsource(fn)
    # Startup recomputes through entry_trends directly; a reload goes through
    # stats.refresh_entry_analysis, which owns the memo clear + R recompute and
    # calls entry_trends itself. Both paths must reach the one trend owner.
    assert "entry_trends" in _text(BACKEND / "main.py")
    assert "entry_trends" in inspect.getsource(stats.refresh_entry_analysis)
    assert "refresh_entry_analysis" in _text(BACKEND / "config.py")

    chart = inspect.getsource(stats.build_chart_response)
    assert "query_range_reliability" in chart and "_reliability_from_counts" in chart
    assert 'entry["_write_seq"] = 0' in inspect.getsource(
        db._install_no_state_projection)
    assert "model_key IS NOT NULL" in db.NOT_ARCHIVED_SQL
    assert not hasattr(stats, "_availability_pct")

    architecture, api = _flat(ARCHITECTURE), _flat(API)
    for phrase in ("stats.entry_trends(entry)", "query_range_reliability()",
                   "write_seq = 0", "model_key IS NOT NULL"):
        assert phrase in architecture, phrase
    assert "query_range_reliability()" in api and "history_query_limit" in api
    for doc in (ARCHITECTURE, API):
        assert "_availability_pct" not in _flat(doc)
    if AGENTS.exists():
        assert "_availability_pct" not in _flat(AGENTS)

    parity = _text(TESTS / "test_measurement_parity.py")
    assert "_DISPLAY_HARNESS" in parity and "run_node_script" in parity and "displayValue" in parity


def test_agents_briefing_matches_the_round_six_owners_when_present():
    """AGENTS.md is deliberately untracked; the public mirror has no copy."""
    if not AGENTS.exists():
        pytest.skip("AGENTS.md is not present in this checkout")
    text = _text(AGENTS)
    for phrase in (
        "state.CARD_BUCKETS", "CELL_SNAP", "db.archive_models",
        "_isSuccessfulResult", "_js_max_mtime", "flush the write batcher",
    ):
        assert phrase in text, f"AGENTS.md drifted: missing {phrase}"
    assert "http_utils.CARD_BUCKETS" not in text
