"""Fixture and import graph for the release-required rendered inventory.

The release gate must discover every test module that can open a browser, not
just the modules that import Playwright or define their own fixture. Pytest
resolves a fixture through the test's ancestor ``conftest.py`` files and through
fixture functions imported from helper modules; a suite that reaches
``browser`` either way must still be release-required. This module owns that
static graph so the inventory test and its synthetic cases share one
implementation.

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

ROOT = Path(__file__).resolve().parents[2]
TESTS_DIR = ROOT / "scripts" / "tests"
BROWSER_FIXTURES = frozenset({"browser", "base_url", "page"})
RENDERED_IMPORT_OWNERS = ("_frontend_fixture", "playwright")
_EXPLICIT_FIXTURE_CALLS = frozenset({"usefixtures", "getfixturevalue"})
_IMPORT_CALLS = frozenset({"pytest.importorskip", "importlib.import_module"})


@dataclass(frozen=True)
class _ModuleFacts:
    """Everything the inventory needs from one module, collected once."""

    imports_rendered: bool
    import_candidates: frozenset[str]
    imported_symbols: tuple[tuple[str, str], ...]
    explicit_fixtures: frozenset[str]
    functions: tuple[tuple[str, bool, frozenset[str]], ...]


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


def _is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether a function carries a ``@pytest.fixture`` decorator."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = _dotted_name(target)
        if name == "pytest.fixture" or name.endswith(".fixture"):
            return True
    return False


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
    import_candidates: set[str] = set()
    imported_symbols: list[tuple[str, str]] = []
    explicit_fixtures: set[str] = set()
    functions: list[tuple[str, bool, frozenset[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_module_candidates(import_candidates, alias.name)
                imports_rendered |= _is_rendered_module_name(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = _resolve_import(node.module or "", node.level, package)
            _add_module_candidates(import_candidates, module)
            imports_rendered |= _is_rendered_module_name(module)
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
                imports_rendered |= any(
                    _is_rendered_module_name(name) for name in _string_args(node)
                )
            if callee.rsplit(".", 1)[-1] in _EXPLICIT_FIXTURE_CALLS:
                explicit_fixtures.update(_string_args(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append((node.name, _is_fixture(node), _parameter_names(node)))
    return _ModuleFacts(
        imports_rendered=imports_rendered,
        import_candidates=frozenset(import_candidates),
        imported_symbols=tuple(imported_symbols),
        explicit_fixtures=frozenset(explicit_fixtures),
        functions=tuple(functions),
    )


def _fixture_dependencies(
        facts: _ModuleFacts,
        *,
        require_decorator: bool = False) -> dict[str, frozenset[str]]:
    """Fixture-name -> parameter names for one module's function defs.

    ``require_decorator`` is for shared helper/conftest modules, where an
    undecorated function is a plain helper rather than a pytest fixture.
    Module-local test files keep the historical all-functions treatment: a test
    module's own non-test function can only be a fixture in practice, and the
    wider graph is the safe direction for a release inventory.
    """
    fixture_deps: dict[str, frozenset[str]] = {}
    for name, decorated, parameters in facts.functions:
        if name.startswith("test"):
            continue
        if require_decorator and not decorated:
            continue
        fixture_deps[name] = fixture_deps.get(name, frozenset()) | parameters
    return fixture_deps


def _shared_fixture_dependencies(directory: Path) -> dict[str, frozenset[str]]:
    """Fixture graph contributed by ``conftest.py`` and helper modules.

    Pytest resolves a test's fixture through its ancestor conftest files and
    through fixture functions imported from a helper module. Neither is a
    function definition in the test module, so a module-local graph cannot see
    them and a suite that reached ``browser`` that way skipped green in release
    mode. Scan every non-test module (all conftest files plus the shared helper
    modules) and union by fixture name, the same conservative rule the
    module-local graph uses. Conftest *imports* are intentionally not treated
    as a browser signal: the shipped conftest imports the fixture owner for
    every suite, so that would flag the whole tree.
    """
    shared: dict[str, frozenset[str]] = {}
    for path in sorted(directory.rglob("*.py")):
        if path.name.startswith("test_"):
            continue
        _module, package = _module_names(path, directory)
        facts = _scan_module(
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path)),
            package=package,
        )
        for name, deps in _fixture_dependencies(
                facts, require_decorator=True).items():
            shared[name] = shared.get(name, frozenset()) | deps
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
    are excluded at every depth, and test modules are not helpers. The package
    name wins over a same-named module file, matching Python's import order.
    """
    helpers: dict[str, Path] = {}
    for path in sorted(directory.rglob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        name, _package = _module_names(path, directory)
        if not name:
            continue
        if name in helpers and path.name != "__init__.py":
            continue
        helpers[name] = path
    return helpers


def _rendered_helper_modules(directory: Path) -> frozenset[str]:
    """Helper modules whose import can launch or skip a browser, transitively.

    A ``_helper.py`` may call ``pytest.importorskip("playwright.sync_api")`` at
    module level; a test module that imports it then skips during collection.
    The module-local import scan cannot see through that indirection, and the
    skip is attributed to the helper file, so the release registry never saw
    the test module. Resolve imports within ``directory`` and mark the closure,
    including helpers in subpackages and package/relative imports: a helper in
    ``helpers/_browser_skip.py`` is reachable from ``helpers`` or
    ``helpers._browser_skip``. Conftest files are excluded from that import
    closure for the same reason their imports are not a browser signal above.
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
        result = module.imports_rendered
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
        parameters for name, _, parameters in facts.functions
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
    silently. Detect the property instead: recursive walk, AST import detection,
    the transitive fixture graph, and the transitive browser-skipping helper
    closure.
    """
    paths = [path for path in sorted(directory.rglob("test_*.py")) if path.is_file()]
    shared_fixtures = _shared_fixture_dependencies(directory)
    rendered_helpers = _rendered_helper_modules(directory)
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
                or _requests_rendered_fixture(facts, shared_fixtures)):
            found[path.stem] = path
    return found
