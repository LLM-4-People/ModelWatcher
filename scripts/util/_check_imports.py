"""Verify the backend import graph invariants.

Checks, in order:

1. No cycle exists among **top-level** backend imports. A cycle only becomes a
   runtime risk when it is formed at module load time; imports inside functions
   exist precisely to break those cycles, so they are reported but not fatal.
2. The shared leaf modules depend only on other shared leaf modules at load
   time. The top-level cycle check covers the leaf-to-leaf subgraph, so every
   module can depend on a leaf without creating a cycle.
3. Nothing imports the composition root (``main``).
4. Domain modules never import a transport module at load time (an HTTP adapter
   ``*_routes``/``routes``, the shared ``http_utils`` helper, the shared
   response-cache serialiser ``http_cache``, or the ASGI ``middleware``).
   Dependencies point inward: a route module adapts a domain service to HTTP,
   never the reverse. A domain module that needs a limit imports it from
   ``state``; sanitisation comes from ``security``. A function-local import is
   reported (it is a deliberate cycle breaker, like the lazy edges in the cycle
   rule) but not fatal.
5. Route modules (``routes``, ``push_routes``) do not import each other. Shared
   helpers belong in ``http_utils``, which both import.

``from backend import a, b`` binds ``backend.a`` and ``backend.b``, so those
aliases are expanded before the rules run; otherwise that form is invisible to
every check even though it creates the same edges as ``import backend.a``.
Relative imports are resolved the same way (``from .http_utils import x`` is
``backend.http_utils``), and a relative import beyond this flat package fails
instead of disappearing from every rule.

Usage: ``python3 scripts/util/_check_imports.py [backend-dir]``. The optional
directory lets tests run the gate against a throwaway copy of the package.

Exits 1 when any invariant fails, so CI can gate on it.
"""
import ast
import os
import sys


def _resolve_backend_dir():
    """Return the package to inspect: explicit argv[1], else ../backend."""
    if len(sys.argv) > 1:
        return os.path.abspath(sys.argv[1])
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "backend",
    )


BACKEND_DIR = _resolve_backend_dir()
MODULES = sorted(
    f[:-3] for f in os.listdir(BACKEND_DIR)
    if f.endswith(".py") and f != "__init__.py"
)

LEAF_MODULES = frozenset({"state", "batch", "ipbucket", "http_utils"})
ROOT_MODULE = "main"
# An HTTP adapter is `<transport>_routes` or the base `routes` module; deriving
# the set keeps a new adapter covered without editing this gate.
ROUTE_MODULES = frozenset(
    m for m in MODULES if m.endswith("_routes") or m == "routes"
)
# Transport modules are the HTTP edge: the route adapters, the shared
# request/response helpers every adapter imports (``http_utils`` for ETags and
# negotiation, ``http_cache`` for cached response representations), and the ASGI
# middleware that applies the same policies to the wire. Domain modules must not
# import any of them - a domain service that needs a constant or a text rule
# imports it from its real owner (state for limits, security for sanitisation),
# never from the transport layer. This set used to be ROUTE_MODULES alone, so
# `domain -> http_utils` (for constants and `single_line`) passed unnoticed.
TRANSPORT_MODULES = ROUTE_MODULES | {"http_utils", "http_cache", "middleware"}
DOMAIN_MODULES = [
    m for m in MODULES if m not in TRANSPORT_MODULES and m != ROOT_MODULE
]


def _parent_function(tree, target_node):
    """Return the name of the function containing target_node, or None."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if child is target_node:
                    return node.name
    return None


def extract_imports(module_name):
    """Return (top_level, lazy, unresolvable) backend imports.

    ``top_level``/``lazy`` entries are ``(line, target)`` / ``(line, function,
    target)``. ``unresolvable`` holds relative imports deeper than the flat
    ``backend`` package: ``from .. import x`` has no parent package here and can
    never execute, so it is reported instead of silently dropped.
    """
    filepath = os.path.join(BACKEND_DIR, module_name + ".py")
    with open(filepath, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=filepath)

    top_level = []
    lazy = []
    unresolvable = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level:
            # Relative imports resolve against the flat `backend` package, so
            # `from .http_utils import x` and `from . import http_utils` are
            # the same edge as `from backend.http_utils import x`. Level > 1
            # names a parent package that does not exist.
            if node.level > 1:
                unresolvable.append((node.lineno, node.module or ""))
                continue
            if node.module:
                targets = [f"backend.{node.module}"]
            else:
                targets = [
                    f"backend.{alias.name}"
                    for alias in node.names
                    if alias.name != "*"
                ]
        elif isinstance(node, ast.ImportFrom) and node.module == "backend":
            # `from backend import routes, stats` binds backend.routes and
            # backend.stats; skipping the aliases made these edges invisible.
            targets = [
                f"backend.{alias.name}"
                for alias in node.names
                if alias.name != "*"
            ]
        elif isinstance(node, ast.ImportFrom) and node.module:
            targets = [node.module]
        else:
            continue
        for modname in targets:
            if not modname.startswith("backend."):
                continue
            parts = modname.split(".")
            if len(parts) < 2 or parts[1] not in MODULES:
                continue
            parent = _parent_function(tree, node)
            if parent:
                lazy.append((node.lineno, parent, parts[1]))
            else:
                top_level.append((node.lineno, parts[1]))
    return top_level, lazy, unresolvable


def find_cycles(graph):
    """Return strongly connected components with more than one node (Tarjan)."""
    index = {}
    low = {}
    on_stack = {}
    stack = []
    cycles = []
    counter = [0]

    def strongconnect(node):
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack[node] = True
        for neighbour in graph.get(node, ()):
            if neighbour not in index:
                strongconnect(neighbour)
                low[node] = min(low[node], low[neighbour])
            elif on_stack.get(neighbour):
                low[node] = min(low[node], index[neighbour])
        if low[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack[member] = False
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                cycles.append(sorted(component))

    for node in graph:
        if node not in index:
            strongconnect(node)
    return cycles


def main():
    print("=" * 78)
    print("BACKEND IMPORT GRAPH")
    print("=" * 78)

    top_by_module = {}
    lazy_by_module = {}
    unresolvable_by_module = {}
    for mod in MODULES:
        top_by_module[mod], lazy_by_module[mod], unresolvable_by_module[mod] = (
            extract_imports(mod)
        )

    graph = {mod: [target for _, target in top_by_module[mod]] for mod in MODULES}

    print("\nTOP-LEVEL BACKEND IMPORTS (module load time)")
    print("-" * 78)
    for mod in MODULES:
        for line, target in top_by_module[mod]:
            print(f"  {mod:18s} -> {target:18s} (line {line})")

    failures = []

    cycles = find_cycles(graph)
    print("\nCYCLES (top-level)")
    print("-" * 78)
    if cycles:
        for cycle in cycles:
            print(f"  FAIL  cycle: {' -> '.join(cycle)}")
            failures.append(f"import cycle among {', '.join(cycle)}")
    else:
        print("  ok    none")

    print("\nLEAF MODULES DEPEND ONLY ON OTHER LEAVES")
    print("-" * 78)
    for mod in sorted(LEAF_MODULES):
        if mod not in top_by_module:
            continue
        foreign = sorted({t for _, t in top_by_module[mod] if t not in LEAF_MODULES})
        if foreign:
            print(f"  FAIL  {mod} imports {', '.join(foreign)}")
            failures.append(f"{mod} must import only shared leaf modules")
        else:
            print(f"  ok    {mod}")

    print("\nCOMPOSITION ROOT IS NOT IMPORTED")
    print("-" * 78)
    importers = sorted(m for m in MODULES if ROOT_MODULE in graph[m])
    if importers:
        print(f"  FAIL  imported by {', '.join(importers)}")
        failures.extend(f"{m} imports {ROOT_MODULE}" for m in importers)
    else:
        print(f"  ok    nothing imports {ROOT_MODULE}")

    print("\nRELATIVE IMPORTS RESOLVE INSIDE THE PACKAGE")
    print("-" * 78)
    unresolvable = [
        (mod, line, target)
        for mod in MODULES
        for line, target in unresolvable_by_module[mod]
    ]
    if unresolvable:
        for mod, line, target in unresolvable:
            detail = f"..{target}" if target else ".."
            print(f"  FAIL  {mod} imports {detail} (line {line}) - beyond the "
                  "backend package, cannot execute")
            failures.append(f"{mod} has a relative import beyond the backend package")
    else:
        print("  ok    every relative import resolves to a backend module")

    print("\nDOMAIN MODULES DO NOT IMPORT TRANSPORT")
    print("-" * 78)
    print(f"  rule  domain -> {{{', '.join(sorted(TRANSPORT_MODULES))}}} is forbidden")
    domain_violations = []
    lazy_transport = []
    for mod in DOMAIN_MODULES:
        for _, target in top_by_module[mod]:
            if target in TRANSPORT_MODULES:
                domain_violations.append((mod, target, "top-level"))
        for _, func, target in lazy_by_module[mod]:
            if target in TRANSPORT_MODULES:
                lazy_transport.append((mod, target, func))
    if domain_violations:
        for mod, target, how in domain_violations:
            print(f"  FAIL  {mod} -> {target} ({how})")
            failures.append(f"{mod} imports transport module {target}")
    else:
        print("  ok    no domain-to-transport imports")
    # A function-local import is the same deliberate cycle-breaker the cycle
    # rule tolerates; it is reported so an operator can see every edge, but
    # only a load-time import makes the transport layer part of the domain
    # module's contract.
    for mod, target, func in lazy_transport:
        print(f"  noted {mod} -> {target} (lazy in {func}() - cycle breaker, not fatal)")

    print("\nROUTE MODULES ARE INDEPENDENT")
    print("-" * 78)
    peer_edges = [
        (mod, target)
        for mod in sorted(ROUTE_MODULES)
        if mod in graph
        for target in graph[mod]
        if target in ROUTE_MODULES and target != mod
    ]
    if peer_edges:
        for mod, target in peer_edges:
            print(f"  FAIL  {mod} -> {target} (use http_utils)")
            failures.append(f"{mod} imports peer route module {target}")
    else:
        print("  ok    no route-to-route imports")

    print("\nLAZY IMPORTS (inside functions, cycle breakers)")
    print("-" * 78)
    total_lazy = 0
    for mod in MODULES:
        for line, func, target in lazy_by_module[mod]:
            total_lazy += 1
            print(f"  {mod:18s} -> {target:18s} (line {line}, in {func}())")
    if not total_lazy:
        print("  none")

    print("\n" + "=" * 78)
    if failures:
        print(f"RESULT: FAIL ({len(failures)} violation(s))")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print(f"RESULT: PASS ({len(MODULES)} modules, {total_lazy} lazy imports)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
