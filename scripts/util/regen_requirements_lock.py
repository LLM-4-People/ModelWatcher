#!/usr/bin/env python3
"""Regenerate requirements.lock from requirements.txt.

`requirements.txt` is the human-editable source of compatible ranges; the Docker
image installs only the resolved, hashed lock. This helper owns the one
resolution command so a developer, the docs, and CI cannot drift, and it writes
that canonical command into the lock's header comment.

Requires uv (https://docs.astral.sh/uv/). CI pins the same uv release.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "requirements.txt"
LOCK = ROOT / "requirements.lock"
PYTHON_VERSION = "3.13"

# The header CI and the docs quote. Keep this identical to the generated file,
# or every regeneration produces a diff against an otherwise unchanged lock.
COMPILE_COMMAND = (
    "uv pip compile --generate-hashes --universal "
    f"--python-version {PYTHON_VERSION} requirements.txt -o requirements.lock"
)


def main() -> int:
    uv = shutil.which("uv")
    if uv is None:
        print(
            "uv is not on PATH; install it (https://docs.astral.sh/uv/) and retry",
            file=sys.stderr,
        )
        return 1
    if not SOURCE.is_file():
        print(f"{SOURCE} is missing", file=sys.stderr)
        return 1

    # Compile into a temporary file first: a failed resolution must leave the
    # committed lock untouched. The header comes from --custom-compile-command,
    # so the temporary -o path never appears in the output. uv echoes the
    # compiled requirements to stdout even with -o, so capture it instead of
    # flooding the caller's terminal.
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".lock-") as tmp:
        out = Path(tmp) / "requirements.lock"
        result = subprocess.run(
            [
                uv,
                "pip",
                "compile",
                "--generate-hashes",
                "--universal",
                "--python-version",
                PYTHON_VERSION,
                "--custom-compile-command",
                COMPILE_COMMAND,
                str(SOURCE),
                "-o",
                str(out),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            sys.stderr.write(result.stdout)
            sys.stderr.write(result.stderr)
            print(f"lock generation failed (uv exit {result.returncode})", file=sys.stderr)
            return 1

        # Say in the file itself that it is generated and how to regenerate it;
        # the uv header alone names the tool but not this repository's entry
        # point. Replace atomically so a full disk cannot leave a truncated
        # lock behind; the temporary file is on the same filesystem.
        header = (
            "# Generated file - do not edit by hand.\n"
            "# Regenerate with: python3 scripts/util/regen_requirements_lock.py\n"
            "#\n"
        )
        content = header + out.read_text(encoding="utf-8")
        out.write_text(content, encoding="utf-8")
        os.replace(out, LOCK)

    packages = sum(
        1 for line in content.splitlines() if "==" in line and not line.startswith(" ")
    )
    hashes = content.count("--hash=sha256:")
    print(f"wrote {LOCK.relative_to(ROOT)}: {packages} packages, {hashes} hashes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
