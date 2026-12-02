#!/usr/bin/env python3
"""Regenerate requirements.lock from requirements.txt.

`requirements.txt` is the human-editable source of compatible ranges; the Docker
image installs only the resolved, hashed lock. This helper owns the one
resolution command so a developer, the docs, and CI cannot drift, and it writes
that canonical command into the lock's header comment.

By default the committed lock is copied to the staging `-o` path first, so uv
honours every pin it already contains. `uv pip compile` only re-resolves a
package when the pin is absent or no longer satisfies `requirements.txt`; a
plain regeneration on an unchanged tree is therefore byte-identical, which is
what makes the CI lock job a reproducibility gate rather than an upstream-drift
alarm. Pass `--upgrade` to deliberately ignore the committed pins and refresh
every package to the newest version its declared range allows.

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

# The header this helper prepends. uv rewrites the output file, so the copy of
# the committed lock used as the pin constraint loses these lines; stripping
# them before prepending keeps a future uv that preserves leading comments from
# doubling the header.
GENERATED_HEADER = (
    "# Generated file - do not edit by hand.\n"
    "# Regenerate with: python3 scripts/util/regen_requirements_lock.py\n"
    "#\n"
)

USAGE = f"usage: {Path(__file__).name} [--upgrade]"


def _strip_generated_header(text: str) -> str:
    return text[len(GENERATED_HEADER):] if text.startswith(GENERATED_HEADER) else text


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    upgrade = False
    for argument in args:
        if argument == "--upgrade":
            upgrade = True
        elif argument in ("-h", "--help"):
            print(USAGE)
            return 0
        else:
            print(f"unknown argument: {argument}\n{USAGE}", file=sys.stderr)
            return 2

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
        # The existing output file is uv's pin constraint: without it, uv
        # resolves every open range against the live index and silently upgrades
        # transitive pins. `--upgrade` is the explicit opt-out.
        if not upgrade and LOCK.is_file():
            shutil.copyfile(LOCK, out)
        command = [
            uv,
            "pip",
            "compile",
            "--generate-hashes",
            "--universal",
            "--python-version",
            PYTHON_VERSION,
            "--custom-compile-command",
            COMPILE_COMMAND,
        ]
        if upgrade:
            command.append("--upgrade")
        command.extend([str(SOURCE), "-o", str(out)])
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
        if result.returncode != 0:
            sys.stderr.write(result.stdout)
            sys.stderr.write(result.stderr)
            print(f"lock generation failed (uv exit {result.returncode})", file=sys.stderr)
            return 1

        # Say in the file itself that it is generated and how to regenerate it;
        # the uv header alone names the tool but not this repository's entry
        # point. Replace atomically so a full disk cannot leave a truncated
        # lock behind; the temporary file is on the same filesystem.
        content = GENERATED_HEADER + _strip_generated_header(
            out.read_text(encoding="utf-8")
        )
        out.write_text(content, encoding="utf-8")
        os.replace(out, LOCK)

    packages = sum(
        1 for line in content.splitlines() if "==" in line and not line.startswith(" ")
    )
    hashes = content.count("--hash=sha256:")
    mode = "upgrade mode" if upgrade else "pinned by the existing lock"
    print(f"wrote {LOCK.relative_to(ROOT)} ({mode}): {packages} packages, {hashes} hashes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
