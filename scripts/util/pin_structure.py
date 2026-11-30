#!/usr/bin/env python3
"""Re-pin the size ratchet's allowlists from the measured tree.

``scripts/tests/test_structure.py`` owns the caps, the measurement, and the two
allowlists; this generator only renders those dicts from the tree so the
numbers cannot be hand-copied wrong. It imports the measurement functions from
the test module (one owner of counting) and never restates a cap.

Every entry is the exact measurement: a file or function at or below its cap is
not allowlisted, and an allowlisted one is one line above its cap at minimum.
That is why ``--write`` removes entries at/below the cap and adds entries above
it; the test fails on any drift in either direction.

Usage:
    python3 scripts/util/pin_structure.py           # --check (default)
    python3 scripts/util/pin_structure.py --write    # rewrite both allowlists

``--check`` exits 1 with a unified diff when a pinned measurement differs from
the tree. ``--write`` is idempotent: a second run changes nothing.
"""
from __future__ import annotations

import argparse
import ast
import difflib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET = Path("scripts/tests/test_structure.py")
FILE_ALLOWLIST = "FILE_ALLOWLIST"
FUNCTION_ALLOWLIST = "FUNCTION_ALLOWLIST"


def _ratchet():
    """The test module is the single owner of the caps and the counters."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts.tests import test_structure

    return test_structure


def _measure(root: Path) -> tuple[dict[str, int], dict[tuple[str, str], int]]:
    ratchet = _ratchet()
    return (
        ratchet.measure_file_violations(root),
        ratchet.measure_function_violations(root),
    )


def _refuse(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(2)


def _git_work_tree(root: Path) -> None:
    probe = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        _refuse(f"{root} is not a git work tree; refusing to pin measurements")


def _dict_node(tree: ast.Module, name: str) -> ast.Dict:
    for node in tree.body:
        targets = []
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
        elif isinstance(node, ast.Assign):
            targets = [t for t in node.targets if isinstance(t, ast.Name)]
        if any(target.id == name for target in targets):
            if not isinstance(node.value, ast.Dict):
                _refuse(f"{name} is not a dict literal; refusing to rewrite it")
            return node.value
    _refuse(f"{name} not found in {TARGET}")
    raise AssertionError("unreachable: _refuse exits")


def _char_offset(line: str, byte_col: int) -> int:
    """ast columns are UTF-8 byte offsets; string slicing needs characters."""
    if line.isascii():
        return byte_col
    return len(line.encode("utf-8")[:byte_col].decode("utf-8", "ignore"))


def _render_key(key: object) -> str:
    if isinstance(key, tuple) and len(key) == 2:
        path, name = key
        return f"({json.dumps(path)}, {json.dumps(name)})"
    return json.dumps(key)


def _render_body(entries: dict[object, int]) -> str:
    if not entries:
        return "{}"
    lines = ["{"]
    lines += [f"    {_render_key(key)}: {entries[key]}," for key in sorted(entries)]
    lines.append("}")
    return "\n".join(lines)


def _replace_dict(text: str, name: str, entries: dict[object, int]) -> tuple[str, dict[object, int]]:
    """Swap one dict literal for the rendered entries; return (text, old entries)."""
    node = _dict_node(ast.parse(text), name)
    old = ast.literal_eval(node)
    lines = text.splitlines(keepends=True)
    start, end = node.lineno - 1, node.end_lineno - 1
    segment = "".join(lines[start:end + 1])
    head = _char_offset(lines[start], node.col_offset)
    tail_line = lines[end]
    tail = len(segment) - (len(tail_line) - _char_offset(tail_line, node.end_col_offset))
    new_segment = segment[:head] + _render_body(entries) + segment[tail:]
    return "".join(lines[:start]) + new_segment + "".join(lines[end + 1:]), old


def _pin(
    text: str,
    root: Path,
    files: dict[str, int],
    functions: dict[tuple[str, str], int],
) -> tuple[str, dict[str, int], dict[object, int], dict[object, int]]:
    """Render both dicts, settling the ledger file's own measurement.

    Rewriting this file changes its line count, so when it is itself over its
    cap its entry must be the *post-write* size. Each pass measures the rendered
    text; the loop converges in at most a couple of iterations because only the
    entry for this one file can move. Returns the rendered source, the settled
    file measurements, and both committed dicts.
    """
    target = str(TARGET)
    cap = _ratchet().file_cap(root / TARGET, root)
    old_files: dict[object, int] = {}
    old_functions: dict[object, int] = {}
    for _ in range(4):
        updated, old_files = _replace_dict(text, FILE_ALLOWLIST, files)
        updated, old_functions = _replace_dict(updated, FUNCTION_ALLOWLIST, functions)
        size = len(updated.splitlines())
        settled = dict(files)
        if size > cap:
            settled[target] = size
        else:
            settled.pop(target, None)
        if settled == files:
            return updated, files, old_files, old_functions
        files = settled
    _refuse(f"{TARGET} did not settle after 4 passes; its own size feeds the ledger")
    raise AssertionError("unreachable: _refuse exits")


def _label(key: object) -> str:
    return key if isinstance(key, str) else f"{key[0]}:{key[1]}"


def _classify(old: dict[object, int], new: dict[object, int]) -> dict[str, list[str]]:
    def rows(keys: list[object], old_size: bool) -> list[str]:
        source = old if old_size else new
        return [f"{_label(key)} ({source[key]})" for key in sorted(keys)]

    shared = [key for key in new if key in old]
    added = [key for key in new if key not in old]
    removed = [key for key in old if key not in new]
    raised = [key for key in shared if new[key] > old[key]]
    lowered = [key for key in shared if new[key] < old[key]]
    return {
        "added": rows(added, False),
        "removed": rows(removed, True),
        "raised": [f"{_label(key)} ({old[key]} -> {new[key]})" for key in sorted(raised)],
        "lowered": [f"{_label(key)} ({old[key]} -> {new[key]})" for key in sorted(lowered)],
    }


def _print_report(title: str, old: dict[object, int], new: dict[object, int]) -> None:
    print(f"{title}: {len(old)} pinned -> {len(new)} measured")
    for category, rows in _classify(old, new).items():
        if rows:
            print(f"  {category} ({len(rows)}):")
            for row in rows:
                print(f"    {row}")


def _summary(files: dict[str, int], functions: dict[tuple[str, str], int]) -> None:
    largest_file = max(files.items(), key=lambda item: (item[1], item[0]), default=("none", 0))
    largest_function = max(functions.items(), key=lambda item: (item[1], item[0]), default=(("none", "-"), 0))
    print(f"measured over cap: {len(files)} files, {len(functions)} functions")
    print(f"largest file: {largest_file[0]} ({largest_file[1]})")
    print(f"largest function: {_label(largest_function[0])} ({largest_function[1]})")
    for name in sorted(files):
        print(f"  {name}  {files[name]}")
    for key in sorted(functions):
        print(f"  {_label(key)}  {functions[key]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="verify the pins and exit 1 with a diff on drift (default)",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="rewrite both allowlists in place instead of checking them",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="tree to measure (default: this checkout; the generator's tests override it)",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    _git_work_tree(root)
    target = root / TARGET
    if not target.is_file():
        _refuse(f"{target} not found; --root must contain {TARGET}")
    text = target.read_text(encoding="utf-8")
    files, functions = _measure(root)
    updated, files, old_files, old_functions = _pin(text, root, files, functions)
    _summary(files, functions)
    _print_report(FILE_ALLOWLIST, old_files, files)
    _print_report(FUNCTION_ALLOWLIST, old_functions, functions)
    if updated == text:
        print("pinned measurements match the tree")
        return 0
    if args.write:
        target.write_text(updated, encoding="utf-8")
        print(f"wrote {TARGET}")
        return 0
    diff = difflib.unified_diff(
        text.splitlines(keepends=True),
        updated.splitlines(keepends=True),
        fromfile=f"a/{TARGET}",
        tofile=f"b/{TARGET}",
    )
    sys.stdout.writelines(diff)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
