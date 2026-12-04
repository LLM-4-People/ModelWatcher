"""The process's real memory limit, read from its cgroup.

The history admission check sizes a container: it reserves the interpreter
baseline, one admitted chart, and the cold cache, then divides the rest by the
worst legal record shape. That container is the process's cgroup memory limit,
not a code constant - a 1 GiB deployment must admit more models than the 512
MiB compose example - so this module owns that read.

Pure stdlib and side-effect free at import: nothing is probed until
``container_memory_mib()`` is called, so importing this module cannot depend on
the host and tests can inject a fake cgroup tree. ``CONTAINER_MEMORY_FALLBACK_MIB``
is the shipped compose ``deploy.resources.limits.memory`` value and the
documented bound when no finite limit is visible (bare metal, or a cgroup that
reports ``max``); a contract test parses both compose files and compares, so
the fallback and the shipped deployment cannot drift.
"""
from pathlib import Path

# The shipped compose limit and the fallback when the cgroup exposes no finite
# bound. The compose files are the deployment owner; this copy is contract-tested
# against both of them.
CONTAINER_MEMORY_FALLBACK_MIB = 512

_MIB = 1024 * 1024
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")
_CGROUP_ROOT = Path("/sys/fs/cgroup")
# cgroup v1 writes ~2**63 to mean "unlimited"; v2 writes the literal "max".
# Anything at or above 1 EiB is not a real container limit, so it is treated as
# absent instead of turning every admission check into a huge number.
_MAX_PLAUSIBLE_BYTES = 1 << 60


def _read_text(path: Path) -> str | None:
    """Read one small cgroup file; a missing/unreadable file is simply absent."""
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


def finite_limit_bytes(raw: str | None) -> int | None:
    """Parse one cgroup limit file; ``None`` for max/unlimited/malformed.

    A negative, zero, non-integer, or implausibly large value is not a limit
    this process can meaningfully be sized against, so it is treated like a
    missing file rather than raising during a config load.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text.isdigit():
        return None
    value = int(text)
    if value <= 0 or value >= _MAX_PLAUSIBLE_BYTES:
        return None
    return value


def _self_cgroup_entries(text: str) -> list[tuple[list[str], str]]:
    """Parse ``/proc/self/cgroup`` into ``(controllers, cgroup_path)`` pairs."""
    entries: list[tuple[list[str], str]] = []
    for line in text.splitlines():
        hierarchy, _, rest = line.partition(":")
        controllers, _, path = rest.partition(":")
        if not hierarchy.isdigit() or not path.startswith("/"):
            continue
        entries.append(([name for name in controllers.split(",") if name], path))
    return entries


def _ancestor_paths(cgroup_path: str) -> list[str]:
    """The cgroup's own directory and every ancestor, ending at the mount root."""
    parts = [part for part in cgroup_path.split("/") if part not in ("", ".")]
    paths = ["/"]
    current = ""
    for part in parts:
        current = f"{current}/{part}"
        paths.append(current)
    return paths


def _finite_ancestor_limits(mount: Path, cgroup_path: str, filename: str) -> list[int]:
    """Every finite limit from the cgroup and its ancestors under one mount."""
    limits: list[int] = []
    for ancestor in _ancestor_paths(cgroup_path):
        relative = ancestor.lstrip("/")
        limit = finite_limit_bytes(_read_text(mount.joinpath(relative, filename)))
        if limit is not None:
            limits.append(limit)
    return limits


def cgroup_memory_limit_bytes(
    proc_cgroup: Path = _PROC_SELF_CGROUP,
    cgroup_root: Path = _CGROUP_ROOT,
) -> int | None:
    """The smallest finite memory limit visible for this process, or ``None``.

    cgroup v2 is read from ``memory.max`` along the unified path's ancestors;
    cgroup v1 is read from the memory controller's
    ``memory.limit_in_bytes`` along the same path. A hybrid host can expose
    both, so every visible finite value competes and the smallest wins - the
    nearest squeeze is the bound the process actually lives under.
    """
    text = _read_text(proc_cgroup)
    if not text:
        return None
    limits: list[int] = []
    for controllers, path in _self_cgroup_entries(text):
        if not controllers:
            limits.extend(_finite_ancestor_limits(cgroup_root, path, "memory.max"))
        elif "memory" in controllers:
            limits.extend(
                _finite_ancestor_limits(cgroup_root / "memory", path, "memory.limit_in_bytes")
            )
    return min(limits) if limits else None


def container_memory_mib(
    proc_cgroup: Path = _PROC_SELF_CGROUP,
    cgroup_root: Path = _CGROUP_ROOT,
) -> int:
    """The process's memory limit in whole MiB, or the compose fallback.

    Whole MiB floored, so the derived bound never overstates the container.
    """
    limit = cgroup_memory_limit_bytes(proc_cgroup, cgroup_root)
    if limit is None:
        return CONTAINER_MEMORY_FALLBACK_MIB
    return limit // _MIB
