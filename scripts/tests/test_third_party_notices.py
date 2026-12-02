"""Third-party notice coverage for everything the image redistributes.

The container image ships the project code, the vendored frontend bundles, the
self-hosted font, and the npm production dependency tree. `THIRD_PARTY_NOTICES.md`
is the one file that states the license of each of them, and it is copied into the
image so the notice travels with the copy it describes. These tests keep that
statement complete as dependencies change: a new production dependency that
nobody names, or a removed section whose packages are still installed, fails here
instead of shipping unlicensed.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NOTICES = ROOT / "THIRD_PARTY_NOTICES.md"
PACKAGE = ROOT / "package.json"
LOCK = ROOT / "package-lock.json"

# The licence families the image redistributes. MIT and OFL-1.1 texts or
# pointers are pinned below; a package's own family is checked per entry.
_LICENSE_FAMILIES = ("MIT", "Apache-2.0", "OFL-1.1")

# The MIT permission grant itself, not just the word "MIT". Deleting the text
# while keeping the heading would leave the notice claiming a license it does
# not reproduce.
_MIT_GRANT = "Permission is hereby granted, free of charge"


def _notices() -> str:
    return NOTICES.read_text(encoding="utf-8")


def _production_packages() -> list[tuple[str, str]]:
    """(name, license) for every package `npm ci --omit=dev` installs.

    The lockfile records the resolved tree and marks dev-only entries, so this
    is the installed set rather than a declared range. Names drop the
    ``node_modules/`` prefix and any nesting path: the notice names a package,
    not where npm hoisted it.
    """
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    packages = []
    for path, meta in (lock.get("packages") or {}).items():
        if not path or meta.get("dev") or meta.get("optional"):
            continue
        name = path.rsplit("node_modules/", 1)[-1]
        if not name:
            continue
        packages.append((name, meta.get("license") or ""))
    return sorted(set(packages))


def test_the_notices_reproduce_the_license_texts_they_claim():
    text = _notices()
    assert _MIT_GRANT in text, "the notices name MIT but no longer reproduce its grant"
    assert "OFL.txt" in text, "the OFL component no longer points at its full text"


def test_every_production_npm_package_is_named_in_the_notices():
    text = _notices()
    missing = [name for name, _license in _production_packages() if name not in text]
    assert not missing, (
        "THIRD_PARTY_NOTICES.md does not name packages the image installs: "
        + ", ".join(missing)
    )


def test_every_production_license_family_is_stated_for_its_package():
    """A package's own license family must be stated for it, not only for others.

    Apache-2.0 components cannot lean on the MIT text, and the notices must name
    the family this package actually declares.
    """
    text = _notices()
    problems = []
    known = set(_LICENSE_FAMILIES)
    for name, license_name in _production_packages():
        if not license_name:
            continue
        if license_name not in known:
            # A family this file has never assessed: check it, do not guess.
            problems.append(
                f"{name} declares {license_name}, a family the notices never assessed"
            )
            continue
        if license_name not in text:
            problems.append(f"{name} declares {license_name}, which the notices never state")
            continue
        # The package name and its family must appear in the same table/section,
        # not merely somewhere in the file.
        if not re.search(rf"`?{re.escape(name)}`?.{{0,200}}?{re.escape(license_name)}",
                         text, re.S):
            problems.append(f"{name} is not tied to {license_name} in one entry")
    assert not problems, "\n".join(problems)


def test_the_notices_cover_every_vendored_frontend_bundle():
    """The files the notices address must exist, and every vendored bundle is described."""
    text = _notices()
    vendor = sorted(p.name for p in (ROOT / "frontend" / "js" / "vendor").glob("*.js"))
    assert vendor, "the vendored frontend bundles are missing"
    unmentioned = [name for name in vendor if name not in text]
    assert not unmentioned, f"vendored bundles missing from the notices: {unmentioned}"


def test_the_runtime_image_copies_the_notices_it_claims_to_accompany(tmp_path):
    """The image stage must carry the notice file, or `every copy` is false."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    stages = dockerfile.split("\nFROM ")
    assert len(stages) >= 2, "the Dockerfile is expected to be multi-stage"
    runtime = "FROM " + stages[-1]
    assert "THIRD_PARTY_NOTICES.md" in runtime, (
        "the runtime stage does not copy THIRD_PARTY_NOTICES.md"
    )
    assert re.search(r"^COPY .*\bLICENSE\b", runtime, re.M), (
        "the runtime stage does not copy LICENSE"
    )
