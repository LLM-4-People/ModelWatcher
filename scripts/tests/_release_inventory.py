"""Fixture and import graph for the release-required rendered inventory.

The release gate must discover every test module that can open a browser, not
just the modules that import Playwright or define their own fixture. Pytest
resolves a fixture through the test's ancestor ``conftest.py`` files and through
fixture functions imported from helper modules; a suite that reaches
``browser`` either way must still be release-required. This module owns that
static graph so the inventory test and its synthetic cases share one
implementation.

The graph follows pytest's own registration rules: a fixture is keyed by its
``@pytest.fixture(name=...)`` registration name, a ``fixture`` decorator
imported from pytest is recognised, a shared module's imported alias chain is
resolved to a fixpoint, and a fixture's own ``getfixturevalue`` request counts
as a dependency. A browser suite named with either pytest pattern in any
subdirectory is enumerated through ``_suite_files``, and a subdirectory
conftest that skips Playwright at collection marks its subtree rendered.

The graph is deliberately conservative: dependencies are unioned by name, and a
helper that imports the shared browser fixture owner or Playwright counts for
every module that imports the helper. A false positive asks for a reviewed
exemption; a false negative would let a rendered suite skip green.

Each file is parsed and walked once. Test modules are large, so a per-question
``ast.walk`` over the same tree made the inventory slower than the suites it
guards; the facts below are collected in one pass and shared by every rule.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from _suite_files import TESTS_DIR, is_test_module, suite_module_paths

ROOT = Path(__file__).resolve().parents[2]
BROWSER_FIXTURES = frozenset({"browser", "base_url", "page"})
RENDERED_IMPORT_OWNERS = ("_frontend_fixture", "playwright")
_EXPLICIT_FIXTURE_CALLS = frozenset({"usefixtures", "getfixturevalue"})
_IMPORT_CALLS = frozenset({"pytest.importorskip", "importlib.import_module"})
_NO_ALIASES: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _ModuleFacts:
    """Everything the inventory needs from one module, collected once."""

    imports_rendered: bool
    imports_playwright: bool
    skips_playwright: bool
    import_candidates: frozenset[str]
    imported_symbols: tuple[tuple[str, str], ...]
    explicit_fixtures: frozenset[str]
    # (definition name, registration name, decorated, parameters, explicit)
    functions: tuple[
        tuple[str, str, bool, frozenset[str], frozenset[str]], ...
    ]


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


def _is_playwright_module_name(name: str) -> bool:
    return name == "playwright" or name.startswith("playwright.")


def _string_args(node: ast.Call) -> tuple[str, ...]:
    return tuple(
        argument.value
        for argument in node.args
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
    )


def _parameter_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    arguments = node.args
    return frozenset(
        argument.arg
        for argument in (*arguments.posonlyargs, *arguments.args,
                         *arguments.kwonlyargs)
    )


def _is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef,
                fixture_aliases: frozenset[str] = _NO_ALIASES) -> bool:
    """Whether a function carries a pytest fixture decorator.

    ``from pytest import fixture`` (optionally aliased) binds the decorator
    under a plain name; pytest still registers the function as a fixture, so
    the shared-module scan must recognise it. ``*.fixture`` already covers an
    aliased ``import pytest as pt``.
    """
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = _dotted_name(target)
        if name == "pytest.fixture" or name.endswith(".fixture"):
            return True
        if name in fixture_aliases:
            return True
    return False


def _fixture_registration_name(
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        fixture_aliases: frozenset[str] = _NO_ALIASES) -> str:
    """The name pytest registers the fixture under.

    ``@pytest.fixture(name="remote_page")`` registers ``remote_page``, not the
    Python function name; keying the graph by the definition name missed every
    test that requested the registered name.
    """
    for decorator in node.decorator_list:
        if not isinstance(decorator, ast.Call):
            continue
        name = _dotted_name(decorator.func)
        if not (name == "pytest.fixture" or name.endswith(".fixture")
                or name in fixture_aliases):
            continue
        for keyword in decorator.keywords:
            if (keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)):
                return keyword.value.value
    return node.name


def _function_explicit_fixtures(
        node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """Fixture names a function requests dynamically inside its own body.

    A conftest fixture can reach the browser with
    ``request.getfixturevalue("browser")``; that dependency is not in the
    signature, so the shared graph records it on the function that calls it
    instead of discarding the module's ``explicit_fixtures``.
    """
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            callee = _dotted_name(child.func)
            if callee.rsplit(".", 1)[-1] in _EXPLICIT_FIXTURE_CALLS:
                names.update(_string_args(child))
    return frozenset(names)


def _module_names(path: Path, directory: Path) -> tuple[str, tuple[str, ...]]:
    """The dotted module name and package parts for a file under ``directory``.

    ``helpers/__init__.py`` is the ``helpers`` package (package context
    ``("helpers",)``); ``helpers/_browser_skip.py`` is ``helpers._browser_skip``
    with package context ``("helpers",)``. The path-based name is also the
    conservative context for a test module in a subdirectory, whether or not
    an ``__init__.py`` makes it a package.
    """
    parts = list(path.relative_to(directory).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        package = tuple(parts[:-1])
        return ".".join(package), package
    return ".".join(parts), tuple(parts[:-1])


def _add_module_candidates(candidates: set[str], module: str) -> None:
    """Add a dotted module plus every package prefix it executes on import."""
    parts = tuple(part for part in module.split(".") if part)
    candidates.update(
        ".".join(parts[:end]) for end in range(1, len(parts) + 1)
    )


def _resolve_import(module: str, level: int,
                    package: tuple[str, ...]) -> str:
    """Resolve an absolute or relative ``ImportFrom`` module name."""
    if level == 0:
        return module
    if level > len(package):
        return ""
    base = package[:len(package) - level + 1]
    return ".".join((*base, *(module.split(".") if module else ())))


def _scan_module(tree: ast.AST, *,
                 package: tuple[str, ...] = ()) -> _ModuleFacts:
    """One pass over a module's AST for the import/fixture inventory.

    Parse the AST, not the text: the inventory's own modules name the fixture
    owner and Playwright in strings and comments, so a substring scan would
    count itself as a browser suite. A literal
    ``pytest.importorskip("playwright.sync_api")`` is an import too, and it is
    the shape that raises the collection-time skip.

    ``package`` supplies the base for relative imports: a helper or test in a
    subdirectory can import a sibling helper with ``from ._helper import ...``,
    and ``from helpers import _helper`` also executes the package submodule when
    it exists. Both resolve to a candidate the recursive helper map can own.
    """
    imports_rendered = False
    imports_playwright = False
    skips_playwright = False
    import_candidates: set[str] = set()
    imported_symbols: list[tuple[str, str]] = []
    explicit_fixtures: set[str] = set()
    function_nodes: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_module_candidates(import_candidates, alias.name)
                imports_rendered |= _is_rendered_module_name(alias.name)
                imports_playwright |= _is_playwright_module_name(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = _resolve_import(node.module or "", node.level, package)
            _add_module_candidates(import_candidates, module)
            imports_rendered |= _is_rendered_module_name(module)
            imports_playwright |= _is_playwright_module_name(module)
            for alias in node.names:
                if alias.name != "*":
                    _add_module_candidates(
                        import_candidates,
                        f"{module}.{alias.name}" if module else alias.name,
                    )
            imported_symbols.extend(
                (alias.name, alias.asname or alias.name) for alias in node.names
            )
        elif isinstance(node, ast.Call):
            callee = _dotted_name(node.func)
            if callee in _IMPORT_CALLS:
                rendered = any(
                    _is_rendered_module_name(name) for name in _string_args(node)
                )
                imports_rendered |= rendered
                skips_playwright |= rendered
            if callee.rsplit(".", 1)[-1] in _EXPLICIT_FIXTURE_CALLS:
                explicit_fixtures.update(_string_args(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function_nodes.append(node)
    fixture_aliases = frozenset(
        bound for original, bound in imported_symbols if original == "fixture"
    )
    functions = tuple(
        (
            node.name,
            _fixture_registration_name(node, fixture_aliases),
            _is_fixture(node, fixture_aliases),
            _parameter_names(node),
            _function_explicit_fixtures(node),
        )
        for node in function_nodes
    )
    return _ModuleFacts(
        imports_rendered=imports_rendered,
        imports_playwright=imports_playwright,
        skips_playwright=skips_playwright,
        import_candidates=frozenset(import_candidates),
        imported_symbols=tuple(imported_symbols),
        explicit_fixtures=frozenset(explicit_fixtures),
        functions=functions,
    )


def _fixture_dependencies(
        facts: _ModuleFacts,
        *,
        require_decorator: bool = False) -> dict[str, frozenset[str]]:
    """Registration name -> dependency names for one module's function defs.

    ``require_decorator`` is for shared helper/conftest modules, where an
    undecorated function is a plain helper rather than a pytest fixture.
    Module-local test files keep the historical all-functions treatment: a test
    module's own non-test function can only be a fixture in practice, and the
    wider graph is the safe direction for a release inventory.

    Keys are pytest registration names (``@pytest.fixture(name=...)``), and a
    function's own ``getfixturevalue``/``usefixtures`` calls are dependencies
    on that function.
    """
    fixture_deps: dict[str, frozenset[str]] = {}
    for name, registered, decorated, parameters, explicit in facts.functions:
        if name.startswith("test"):
            continue
        if require_decorator and not decorated:
            continue
        dependency = parameters | explicit
        fixture_deps[registered] = (
            fixture_deps.get(registered, frozenset()) | dependency
        )
    return fixture_deps


def _shared_fixture_dependencies(directory: Path) -> dict[str, frozenset[str]]:
    """Fixture graph contributed by ``conftest.py`` and helper modules.

    Pytest resolves a test's fixture through its ancestor conftest files and
    through fixture functions imported from a helper module. Neither is a
    function definition in the test module, so a module-local graph cannot see
    them and a suite that reached ``browser`` that way skipped green in release
    mode. Scan every non-test module (all conftest files plus the shared helper
    modules) and union by fixture name, the same conservative rule the
    module-local graph uses.

    A shared module can import a fixture under another name (a conftest alias
    chain). Resolve those aliases to a fixpoint after all definitions are
    collected, so ``from _relay import hp`` contributes the ``helper_page``
    dependencies under ``hp`` as well.
    """
    shared: dict[str, frozenset[str]] = {}
    facts_by_module: list[_ModuleFacts] = []
    for path in sorted(directory.rglob("*.py")):
        if is_test_module(path):
            continue
        _module, package = _module_names(path, directory)
        facts = _scan_module(
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path)),
            package=package,
        )
        facts_by_module.append(facts)
        for name, deps in _fixture_dependencies(
                facts, require_decorator=True).items():
            shared[name] = shared.get(name, frozenset()) | deps
    changed = True
    while changed:
        changed = False
        for facts in facts_by_module:
            for original, bound in facts.imported_symbols:
                if original not in shared:
                    continue
                merged = shared.get(bound, frozenset()) | shared[original]
                if shared.get(bound) != merged:
                    shared[bound] = merged
                    changed = True
    return shared


def _imported_fixture_aliases(
        facts: _ModuleFacts,
        shared: dict[str, frozenset[str]]) -> dict[str, frozenset[str]]:
    """Shared fixture dependencies under the names a module imports them as.

    ``from _helpers import helper_page as hp`` registers a pytest fixture whose
    attribute name is ``hp``; the definition name alone would miss the test's
    ``hp`` parameter.
    """
    return {
        bound: shared[original]
        for original, bound in facts.imported_symbols
        if original in shared
    }


def _helper_module_paths(directory: Path) -> dict[str, Path]:
    """Dotted helper-module name -> file, recursively under ``directory``.

    A flat helper is ``_helper``; a helper in a package is ``helpers._helper``
    and the package's ``__init__.py`` owns the ``helpers`` name. Conftest files
    are excluded at every depth, and test modules (either pytest pattern) are
    not helpers. The package name wins over a same-named module file, matching
    Python's import order.
    """
    helpers: dict[str, Path] = {}
    for path in sorted(directory.rglob("*.py")):
        if is_test_module(path) or path.name == "conftest.py":
            continue
        name, _package = _module_names(path, directory)
        if not name:
            continue
        if name in helpers and path.name != "__init__.py":
            continue
        helpers[name] = path
    return helpers


def _helper_import_closure(directory: Path, flag: str) -> frozenset[str]:
    """Helper modules whose import can launch or skip a browser, transitively.

    A ``_helper.py`` may call ``pytest.importorskip("playwright.sync_api")`` at
    module level; a test module that imports it then skips during collection.
    The module-local import scan cannot see through that indirection, and the
    skip is attributed to the helper file, so the release registry never saw
    the test module. Resolve imports within ``directory`` and mark the closure,
    including helpers in subpackages and package/relative imports: a helper in
    ``helpers/_browser_skip.py`` is reachable from ``helpers`` or
    ``helpers._browser_skip``. Conftest files are excluded from that import
    closure because ancestor conftests are handled by their own subtree rule.
    """
    helpers = _helper_module_paths(directory)
    facts: dict[Path, _ModuleFacts] = {}
    rendered: dict[Path, bool] = {}

    def facts_for(path: Path) -> _ModuleFacts:
        if path not in facts:
            _module, package = _module_names(path, directory)
            facts[path] = _scan_module(
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path)),
                package=package,
            )
        return facts[path]

    def marked(path: Path, stack: frozenset[Path]) -> bool:
        if path in rendered:
            return rendered[path]
        if path in stack:
            return False
        module = facts_for(path)
        result = getattr(module, flag)
        if not result:
            result = any(
                (target := helpers.get(name)) is not None
                and target != path
                and marked(target, stack | {path})
                for name in module.import_candidates
            )
        rendered[path] = result
        return result

    return frozenset(
        name for name, path in helpers.items() if marked(path, frozenset())
    )


def _rendered_helper_modules(directory: Path) -> frozenset[str]:
    return _helper_import_closure(directory, "imports_rendered")


def _skipping_helper_modules(directory: Path) -> frozenset[str]:
    return _helper_import_closure(directory, "skips_playwright")


def _ancestor_conftests(path: Path, directory: Path) -> list[Path]:
    """The conftest files that apply to ``path``, nearest last."""
    found: list[Path] = []
    current = path.parent
    while True:
        candidate = current / "conftest.py"
        if candidate.is_file():
            found.append(candidate)
        if current == directory:
            break
        if directory not in current.parents:
            break
        current = current.parent
    return found


def _conftest_renders_subtree(
        path: Path,
        directory: Path,
        skipping_helpers: frozenset[str],
        cache: dict[Path, _ModuleFacts]) -> bool:
    """Whether an ancestor conftest can skip its whole subtree at collection.

    A conftest-level ``pytest.importorskip("playwright.sync_api")`` is reported
    as a per-module collection skip and leaves the run green. Match the
    conftest's own Playwright import/skip and the closure of helpers it imports
    that raise the same skip; the shipped root conftest's ``_frontend_fixture``
    import is not a skip and stays exempt.
    """
    for conftest in _ancestor_conftests(path, directory):
        facts = cache.get(conftest)
        if facts is None:
            _module, package = _module_names(conftest, directory)
            facts = _scan_module(
                ast.parse(conftest.read_text(encoding="utf-8"),
                          filename=str(conftest)),
                package=package,
            )
            cache[conftest] = facts
        if facts.imports_playwright or facts.skips_playwright:
            return True
        if facts.import_candidates & skipping_helpers:
            return True
    return False


def _requests_rendered_fixture(
        facts: _ModuleFacts,
        shared_fixtures: dict[str, frozenset[str]] | None = None) -> bool:
    """Whether a test reaches ``browser``/``base_url``/``page`` via fixtures.

    The graph is module-local plus the shared conftest/helper fixture graph: a
    suite whose ``page`` fixture depends on the shared ``browser`` is rendered
    even when it never imports Playwright itself, and a fixture that lives in
    ``conftest.py`` or is imported from a helper module is followed too.
    Dependencies are unioned by name so two classes cannot hide one branch.
    """
    fixture_deps: dict[str, frozenset[str]] = dict(shared_fixtures or {})
    fixture_deps.update(_imported_fixture_aliases(facts, fixture_deps))
    for name, deps in _fixture_dependencies(facts).items():
        fixture_deps[name] = fixture_deps.get(name, frozenset()) | deps
    tests = [
        parameters | explicit
        for name, _registered, _decorated, parameters, explicit in facts.functions
        if name.startswith("test")
    ]
    rendered_fixtures = set(BROWSER_FIXTURES)
    changed = True
    while changed:
        changed = False
        for name, deps in fixture_deps.items():
            if name not in rendered_fixtures and deps & rendered_fixtures:
                rendered_fixtures.add(name)
                changed = True
    return bool(facts.explicit_fixtures & rendered_fixtures) or any(
        parameters & rendered_fixtures for parameters in tests
    )


def _browser_using_modules(directory: Path = TESTS_DIR) -> dict[str, Path]:
    """Every test module that can open a browser, by import or fixture closure.

    The shipped inventory was the top-level ``test_frontend_*_rendered.py``
    glob, which only proves the registry matches one naming convention. A suite
    with another name, a suite in a subdirectory, a suite that reaches
    ``browser`` through a conftest/imported fixture, or one that imports a flat
    or subdirectory helper which skips Playwright must not pass the guard
    silently. Detect the property instead: pytest-pattern recursive
    enumeration, AST import detection, the transitive fixture graph, the
    transitive browser-skipping helper closure, and a subdirectory conftest's
    collection-time skip for its subtree.
    """
    paths = suite_module_paths(directory)
    shared_fixtures = _shared_fixture_dependencies(directory)
    rendered_helpers = _rendered_helper_modules(directory)
    skipping_helpers = _skipping_helper_modules(directory)
    conftest_facts: dict[Path, _ModuleFacts] = {}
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
        _module, package = _module_names(path, directory)
        facts = _scan_module(
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path)),
            package=package,
        )
        if (facts.imports_rendered
                or (facts.import_candidates & rendered_helpers)
                or _requests_rendered_fixture(facts, shared_fixtures)
                or _conftest_renders_subtree(
                    path, directory, skipping_helpers, conftest_facts)):
            found[path.stem] = path
    return found
