#!/usr/bin/env python3
"""Verify the test environment is the runtime set the image ships.

The Docker image installs only ``requirements.lock`` with ``--require-hashes``.
CI used to install ``requirements.txt`` ranges, so a test run could exercise a
newer FastAPI/Starlette than the image would ever contain; a locked-version
incompatibility could then ship green. The python job now installs the lock
first and the dev tools second, and this script proves the second step did not
move a runtime package.

Every applicable lock entry (platform markers evaluated) must be installed at
exactly the locked version. Dev tools and the installer itself are expected
extras and are ignored. A universal lock may legitimately list the same
distribution more than once with disjoint markers; every entry is preserved,
the applicable one is compared, and two applicable entries for one name are an
invalid (ambiguous) lock and fail loudly.

Usage:
    python3 scripts/util/check_runtime_lock.py [--lock requirements.lock]

Exit status is 0 only when every applicable runtime distribution matches.
"""
from __future__ import annotations

import argparse
import re
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK = ROOT / "requirements.lock"

# One logical lock line: ``name==version [; marker] \``. The trailing backslash
# is the line continuation, not part of the version or marker.
ENTRY_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;\\]+)(?:\s*;\s*([^\\]+?))?\s*\\?$",
    re.M,
)

# One lock entry, before the distribution name is grouped: (version, marker).
LockedEntry = tuple[str, str | None]


def parse_lock(text: str) -> dict[str, list[LockedEntry]]:
    """Return ``{canonical distribution: [(version, marker-or-None), ...]}``.

    Every ``name==version`` line is kept: a universal compile can emit the same
    distribution twice with disjoint markers, and collapsing them would let an
    applicable pin be skipped. Entries are grouped by canonical name so
    ``Foo_Bar`` and ``foo-bar`` cannot hide each other.
    """
    _, _, canonicalize_name, _, _ = _packaging()
    entries: dict[str, list[LockedEntry]] = {}
    for match in ENTRY_RE.finditer(text):
        name, version, marker = match.groups()
        entries.setdefault(canonicalize_name(name), []).append(
            (version, marker.strip() if marker else None)
        )
    return entries


def _packaging():
    try:
        from packaging.markers import Marker, default_environment
        from packaging.utils import canonicalize_name
        from packaging.version import InvalidVersion, Version
    except ImportError:  # pragma: no cover - the dev tooling installs packaging
        print(
            "packaging is not installed; install the dev tools from "
            "requirements-dev.txt before running this check",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    return Marker, default_environment, canonicalize_name, InvalidVersion, Version


def installed_versions() -> dict[str, str]:
    """Return ``{canonical distribution name: version}`` for this environment."""
    _, _, canonicalize_name, _, _ = _packaging()
    installed: dict[str, str] = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if not name:
            continue
        installed[canonicalize_name(name)] = dist.version
    return installed


def _applicable(marker: str | None, env: dict[str, str]) -> bool:
    Marker, _, _, _, _ = _packaging()
    if not marker:
        return True
    return bool(Marker(marker).evaluate(env))


def _same_version(left: str, right: str) -> bool:
    _, _, _, InvalidVersion, Version = _packaging()
    try:
        return Version(left) == Version(right)
    except InvalidVersion:
        return left == right


def compare(
    locked: dict[str, list[LockedEntry]],
    installed: dict[str, str],
    *,
    env: dict[str, str] | None = None,
) -> tuple[list[str], int]:
    """Compare every applicable lock entry; return ``(failures, skipped)``.

    ``locked`` is the ``parse_lock`` shape: one list per name. Each entry's
    marker is evaluated; a name with no applicable entry is skipped, and a name
    with more than one applicable entry is an ambiguous lock that must fail
    rather than silently compare one of them.
    """
    Marker, default_environment, canonicalize_name, _, _ = _packaging()
    environment = dict(default_environment())
    if env:
        environment.update(env)
    failures: list[str] = []
    skipped = 0
    installed = {canonicalize_name(name): version for name, version in installed.items()}
    for name, entries in locked.items():
        canonical = canonicalize_name(name)
        applicable = [
            version
            for version, marker in entries
            if not marker or Marker(marker).evaluate(environment)
        ]
        if not applicable:
            skipped += len(entries)
            continue
        if len(applicable) > 1:
            failures.append(
                f"{canonical}: lock has {len(applicable)} applicable entries (ambiguous)"
            )
            continue
        version = applicable[0]
        actual = installed.get(canonical)
        if actual is None:
            failures.append(f"{canonical}: locked {version} is not installed")
        elif not _same_version(actual, version):
            failures.append(f"{canonical}: installed {actual} != locked {version}")
    return failures, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lock", default=str(DEFAULT_LOCK), help="hashed lock file")
    args = parser.parse_args(argv)
    path = Path(args.lock)
    if not path.is_file():
        print(f"FAIL {path}: lock file is missing", file=sys.stderr)
        return 1
    locked = parse_lock(path.read_text(encoding="utf-8"))
    if not locked:
        print(f"FAIL {path}: no name==version entries found", file=sys.stderr)
        return 1
    entries = sum(len(group) for group in locked.values())
    failures, skipped = compare(locked, installed_versions())
    if failures:
        print(f"FAIL {path}: {len(failures)} runtime distribution(s) differ from the lock")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print(
        f"OK {path}: {entries - skipped} locked runtime distributions match "
        f"({skipped} excluded by platform markers)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
