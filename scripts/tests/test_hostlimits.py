"""The cgroup memory-limit probe behind the history admission bound.

The history container bound is derived from the process's real cgroup limit,
not a code constant, so the probe must read both cgroup layouts, walk every
ancestor, ignore the "unlimited" spellings (``max`` and the v1 ~2**63
sentinel), and fall back to the shipped compose default only when no finite
limit is visible. Every case injects a fake cgroup tree: the test host's own
limit must not decide the result.
"""
import ast
from pathlib import Path

import pytest

from backend import hostlimits

MIB = 1024 * 1024


def _case(tmp_path: Path, cgroup_lines: str) -> tuple[Path, Path]:
    proc = tmp_path / "proc-self-cgroup"
    proc.write_text(cgroup_lines, encoding="ascii")
    root = tmp_path / "sys-fs-cgroup"
    root.mkdir()
    return proc, root


def _write(root: Path, relative: str, value: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(value, encoding="ascii")


# ── cgroup v2 ──────────────────────────────────────────────────────────────


def test_v2_finite_limit_is_read_from_memory_max(tmp_path):
    proc, root = _case(tmp_path, "0::/kubepods/pod/container\n")
    _write(root, "kubepods/pod/container/memory.max", f"{768 * MIB}\n")
    assert hostlimits.cgroup_memory_limit_bytes(proc, root) == 768 * MIB
    assert hostlimits.container_memory_mib(proc, root) == 768


def test_v2_limit_at_the_unified_root_is_found(tmp_path):
    proc, root = _case(tmp_path, "0::/\n")
    _write(root, "memory.max", f"{1024 * MIB}\n")
    assert hostlimits.container_memory_mib(proc, root) == 1024


def test_v2_max_is_absent_and_falls_back(tmp_path):
    proc, root = _case(tmp_path, "0::/user.slice/session.scope\n")
    _write(root, "user.slice/session.scope/memory.max", "max\n")
    assert hostlimits.cgroup_memory_limit_bytes(proc, root) is None
    assert hostlimits.container_memory_mib(proc, root) == (
        hostlimits.CONTAINER_MEMORY_FALLBACK_MIB)


def test_v2_missing_file_is_absent(tmp_path):
    proc, root = _case(tmp_path, "0::/no/memory/file/here\n")
    assert hostlimits.cgroup_memory_limit_bytes(proc, root) is None
    assert hostlimits.container_memory_mib(proc, root) == (
        hostlimits.CONTAINER_MEMORY_FALLBACK_MIB)


def test_the_smallest_finite_v2_ancestor_wins(tmp_path):
    proc, root = _case(tmp_path, "0::/kubepods/pod/container\n")
    _write(root, "kubepods/pod/container/memory.max", f"{2048 * MIB}\n")
    _write(root, "kubepods/pod/memory.max", f"{768 * MIB}\n")
    _write(root, "kubepods/memory.max", "max\n")
    _write(root, "memory.max", f"{1024 * MIB}\n")
    assert hostlimits.container_memory_mib(proc, root) == 768


# ── cgroup v1 ──────────────────────────────────────────────────────────────


def test_v1_finite_limit_is_read_from_memory_limit_in_bytes(tmp_path):
    proc, root = _case(tmp_path, "4:memory:/docker/abc123\n")
    _write(root, "memory/docker/abc123/memory.limit_in_bytes", f"{1024 * MIB}\n")
    assert hostlimits.container_memory_mib(proc, root) == 1024


def test_v1_unlimited_sentinel_is_absent(tmp_path):
    proc, root = _case(tmp_path, "4:memory:/docker/abc123\n")
    _write(root, "memory/docker/abc123/memory.limit_in_bytes",
           "9223372036854771712\n")
    assert hostlimits.cgroup_memory_limit_bytes(proc, root) is None
    assert hostlimits.container_memory_mib(proc, root) == (
        hostlimits.CONTAINER_MEMORY_FALLBACK_MIB)


def test_the_smallest_finite_v1_ancestor_wins(tmp_path):
    proc, root = _case(tmp_path, "4:memory:/docker/abc123\n")
    _write(root, "memory/docker/abc123/memory.limit_in_bytes", f"{2048 * MIB}\n")
    _write(root, "memory/docker/memory.limit_in_bytes", f"{640 * MIB}\n")
    _write(root, "memory/memory.limit_in_bytes", f"{1024 * MIB}\n")
    assert hostlimits.container_memory_mib(proc, root) == 640


def test_a_hybrid_host_takes_the_smallest_visible_limit(tmp_path):
    proc, root = _case(
        tmp_path,
        "0::/unified\n3:memory:/legacy\n",
    )
    _write(root, "unified/memory.max", f"{1024 * MIB}\n")
    _write(root, "memory/legacy/memory.limit_in_bytes", f"{512 * MIB}\n")
    assert hostlimits.container_memory_mib(proc, root) == 512


# ── malformed and unusable values ──────────────────────────────────────────


@pytest.mark.parametrize("raw", [
    None,
    "",
    "   \n",
    "max",
    "Max",
    "abc",
    "-1",
    "0",
    "1.5",
    "1e9",
    str(1 << 63),
])
def test_only_positive_plausible_integers_are_limits(raw):
    assert hostlimits.finite_limit_bytes(raw) is None


def test_a_large_but_plausible_limit_is_still_finite():
    """1 EiB is the cut-off; just below it is still a number, not "unlimited"."""
    assert hostlimits.finite_limit_bytes(str((1 << 60) - 1)) == (1 << 60) - 1


def test_a_malformed_ancestor_does_not_hide_a_finite_parent(tmp_path):
    proc, root = _case(tmp_path, "0::/a/b\n")
    _write(root, "a/b/memory.max", "not-a-number\n")
    _write(root, "a/memory.max", f"{256 * MIB}\n")
    assert hostlimits.container_memory_mib(proc, root) == 256


def test_a_malformed_cgroup_file_reads_as_absent(tmp_path):
    proc = tmp_path / "proc-self-cgroup"
    proc.mkdir()  # a directory: read_text raises OSError
    root = tmp_path / "sys-fs-cgroup"
    root.mkdir()
    assert hostlimits.cgroup_memory_limit_bytes(proc, root) is None


def test_container_memory_mib_floors_whole_mebibytes(tmp_path):
    proc, root = _case(tmp_path, "0::/x\n")
    _write(root, "x/memory.max", str(512 * MIB + 4095))
    assert hostlimits.container_memory_mib(proc, root) == 512


# ── the real process and the import contract ───────────────────────────────


def test_the_default_call_resolves_the_real_cgroup_paths(monkeypatch):
    """The no-argument production call returns the probe's 768 MiB, not 512."""
    seen: list[tuple[object, object]] = []

    def probe(proc_cgroup, cgroup_root):
        seen.append((proc_cgroup, cgroup_root))
        return 768 * MIB

    monkeypatch.setattr(hostlimits, "cgroup_memory_limit_bytes", probe)
    assert hostlimits.container_memory_mib() == 768
    assert seen == [
        (hostlimits._PROC_SELF_CGROUP, hostlimits._CGROUP_ROOT)
    ], seen


def test_the_real_probe_reads_this_process_without_raising():
    limit = hostlimits.cgroup_memory_limit_bytes()
    assert limit is None or limit > 0
    assert hostlimits.container_memory_mib() >= 1


def test_the_module_has_no_import_side_effects():
    """Only imports, assignments, and function definitions at module level."""
    source = (Path(__file__).resolve().parents[2] / "backend" / "hostlimits.py").read_text(
        encoding="utf-8")
    tree = ast.parse(source)
    allowed = (
        ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign, ast.FunctionDef,
    )
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue  # module docstring
        assert isinstance(node, allowed), f"unexpected import-time statement: {ast.dump(node)}"
    backend_imports = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("backend")
    ]
    assert backend_imports == []
