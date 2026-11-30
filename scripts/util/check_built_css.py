#!/usr/bin/env python3
"""Release gate: the built Tailwind bundle covers the classes the app uses.

Why this exists
---------------
`routes.built_css()` serves `BUILT_CSS_PATH` (in the image
`/opt/frontend/tailwind.min.css`), not the source tree. A stale image therefore
serves CSS that predates the current `frontend/index.html` / JS classes: the
page renders with missing utilities and the server logs nothing (finding 43).
The Tailwind build itself is not run here - this reads the artifact a build
produced (locally, in CI, or from the deployment URL).

What it checks
--------------
1. The `tailwindcss vX.Y.Z` banner equals `package-lock.json`'s resolved
   `tailwindcss` version.
2. Every utility literal used by `frontend/index.html` and `frontend/js/**/*.js`
   in a class position (static `class="..."`, `className`/`classList` writes,
   and the project's explicit class maps) has a selector in the bundle.
   Behaviour hooks and custom selectors are not utilities; custom selectors are
   derived from the project's own CSS sources (`frontend/index.html` inline
   `<style>`, `frontend/tokens.css`, `frontend/input.css`), never hand-listed.

Usage
-----
    python3 scripts/util/check_built_css.py frontend/tailwind.min.css
    python3 scripts/util/check_built_css.py --url https://host/frontend/tailwind.min.css

Exit status is 0 only when every check passes; failures print the banner
mismatch and each missing utility (with its source file).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
INDEX = FRONTEND / "index.html"
JS_DIR = FRONTEND / "js"
VENDOR_DIR = JS_DIR / "vendor"
PACKAGE_LOCK = ROOT / "package-lock.json"
DEFAULT_ARTIFACT = FRONTEND / "tailwind.min.css"

# ── Utility grammar ─────────────────────────────────────────────────────────
# A token is a *styled utility* when its base name (variants stripped) starts
# with one of these roots or equals one of the bare utilities. Anything else in
# a class position is a behaviour hook (`active`, `open`, `card-open`, ...) or a
# custom selector, which the CSS sources own and the bundle may legitimately
# not define (inline <style>/tokens.css are served separately).
UTILITY_ROOTS = (
    "text-", "bg-", "border", "divide-", "outline", "ring", "shadow",
    "opacity-", "mix-blend-", "backdrop-", "blur", "brightness-", "contrast-",
    "drop-shadow-", "grayscale", "hue-rotate-", "invert", "saturate-", "sepia",
    "p-", "px-", "py-", "pt-", "pb-", "pl-", "pr-",
    "m-", "mx-", "my-", "mt-", "mb-", "ml-", "mr-", "space-x-", "space-y-",
    "w-", "h-", "size-", "min-w-", "min-h-", "max-w-", "max-h-",
    "gap-", "gap-x-", "gap-y-", "grid-cols-", "grid-rows-", "col-span-",
    "row-span-", "col-start-", "row-start-", "auto-cols-", "auto-rows-",
    "font-", "leading-", "tracking-", "indent-", "align-", "whitespace-",
    "break-", "list-", "decoration-", "underline-offset-",
    "rounded", "z-", "top-", "right-", "bottom-", "left-", "inset-",
    "order-", "basis-", "grow", "shrink", "aspect-", "object-", "overflow-",
    "overscroll-", "cursor-", "select-", "pointer-events-", "resize-",
    "fill-", "stroke-", "duration-", "delay-", "ease-", "animate-",
    "transition", "scale-", "rotate-", "translate-x-", "translate-y-",
    "origin-", "from-", "via-", "to-", "columns-", "content-", "will-change-",
    "snap-", "touch-", "accent-", "caret-", "scroll-", "appearance-",
    "isolation", "sr-only", "not-sr-only",
)

UTILITY_EXACT = frozenset((
    "flex", "grid", "block", "inline", "inline-block", "inline-flex",
    "inline-grid", "table", "table-cell", "hidden", "relative", "absolute",
    "fixed", "sticky", "static", "contents", "truncate", "italic", "underline",
    "no-underline", "uppercase", "lowercase", "capitalize", "normal-case",
    "antialiased", "subpixel-antialiased", "invisible", "visible", "isolate",
    "flex-row", "flex-col", "flex-wrap", "flex-nowrap", "flex-1", "flex-auto",
    "flex-none", "flex-grow", "flex-grow-0", "flex-shrink", "flex-shrink-0",
    "justify-start", "justify-end", "justify-center", "justify-between",
    "justify-around", "justify-evenly", "items-start", "items-end",
    "items-center", "items-baseline", "items-stretch", "self-start",
    "self-end", "self-center", "self-stretch", "place-items-center",
    "place-content-center", "text-left", "text-center", "text-right",
    "text-justify", "text-ellipsis", "text-clip", "text-wrap", "text-nowrap",
    "text-balance", "text-pretty", "w-full", "h-full", "w-auto", "h-auto",
    "min-w-0", "min-h-0", "max-w-none", "max-h-none", "mx-auto", "my-auto",
    "ml-auto", "mr-auto", "mt-auto", "mb-auto", "overflow-hidden",
    "overflow-auto", "overflow-visible", "overflow-scroll", "overflow-x-auto",
    "overflow-y-auto", "leading-none", "transition-none", "outline-none",
    "border-0", "shadow-none", "ring-0", "pointer-events-none",
    "pointer-events-auto", "cursor-pointer", "cursor-default", "select-none",
    "select-auto", "whitespace-nowrap", "whitespace-normal", "whitespace-pre",
))

VARIANT_RE = re.compile(r"^(?:[a-z0-9_-]+|\[[^\]]+\]|data-\[[^\]]+\]|group-[a-z-]+|peer-[a-z-]+):")
CLASS_ATTR_RE = re.compile(r"""\bclass(?:Name)?\s*=\s*(?:"([^"]*)"|'([^']*)')""")
SET_ATTR_RE = re.compile(r"""setAttribute\(\s*['"]class['"]\s*,\s*(?:"([^"]*)"|'([^']*)')""")
CLASSLIST_RE = re.compile(r"""classList\.(?:add|remove|toggle|replace)\(([^)]*)\)""")
STRING_RE = re.compile(r"""(['"])(.*?)\1""")
MAP_VALUE_RE = re.compile(r""":\s*(?:"([^"]*)"|'([^']*)')""")
DECL_RE = re.compile(r"const\s+([A-Z_][A-Z0-9_]*)\s*=\s*([\[{])")
STYLE_RE = re.compile(r"<style[^>]*>(.*?)</style>", re.DOTALL)
BANNER_RE = re.compile(r"tailwindcss v(\d+\.\d+\.\d+)")
# An unescaped pseudo/attribute/combinator ends a class token. Variant colons
# are escaped in the bundle (`.hover\:underline:hover`), so the first colon is
# part of the name and the second one is not.
SELECTOR_TERMINATORS = frozenset(":[].#,)>+~{}(*=;|^$/")

# Declarations whose string values are class lists, by project convention:
# `_TIER_CLASSES`, `BELL_STATE_CLASSES`, `STATUS_TEXT`, `STATUS_DOT`, `_CHK_SYM`.
CLASS_MAP_NAMES = re.compile(r"(?:^|_)(?:CLASSES|CLS|CLASS_MAP)$|^STATUS_(?:TEXT|DOT)$|^_CHK_")

CLASS_TOKEN_RE = re.compile(r"^[a-z0-9_:\[\]%#!./-]+$")
SKIP_CHARS = frozenset("${}{}'\"`\\")


def _strip_template_expressions(text: str) -> str:
    """Replace every ``${...}`` expression with a space (balanced braces).

    Class attributes that select a class inside a template expression would
    otherwise leak the expression's tokens (`?`, `:`, variable names) into the
    class list.
    """
    out: list[str] = []
    i = 0
    depth = 0
    while i < len(text):
        if text.startswith("${", i):
            depth += 1
            i += 2
            out.append(" ")
            continue
        if depth:
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _balanced_literal(text: str, start: int) -> str:
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    i = start
    while i < len(text):
        if text[i] == opener:
            depth += 1
        elif text[i] == closer:
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        i += 1
    return text[start:]


def _map_literals(text: str):
    for match in DECL_RE.finditer(text):
        name = match.group(1)
        if not CLASS_MAP_NAMES.search(name):
            continue
        yield name, _balanced_literal(text, match.start(2))


def _split_classes(raw: str):
    for token in raw.split():
        if not token or any(ch in SKIP_CHARS for ch in token):
            continue
        yield token


def extract_used_classes() -> dict[str, set[str]]:
    """Return ``{class token: {source, ...}}`` from class positions in the app."""
    used: dict[str, set[str]] = {}

    def add(raw: str, where: str) -> None:
        for token in _split_classes(raw):
            used.setdefault(token, set()).add(where)

    index_text = INDEX.read_text(encoding="utf-8")
    for match in CLASS_ATTR_RE.finditer(index_text):
        add(match.group(1) or match.group(2) or "", "frontend/index.html")

    for path in sorted(JS_DIR.rglob("*.js")):
        if VENDOR_DIR in path.parents:
            continue
        where = path.relative_to(ROOT).as_posix()
        text = _strip_template_expressions(path.read_text(encoding="utf-8"))
        for match in CLASS_ATTR_RE.finditer(text):
            add(match.group(1) or match.group(2) or "", where)
        for match in SET_ATTR_RE.finditer(text):
            add(match.group(1) or match.group(2) or "", where)
        for match in CLASSLIST_RE.finditer(text):
            for literal in STRING_RE.findall(match.group(1)):
                add(literal[1], where)
        for name, body in _map_literals(text):
            for quoted, single in MAP_VALUE_RE.findall(body):
                literal = quoted or single
                if CLASS_TOKEN_RE.match(literal.strip()):
                    add(literal, f"{where} ({name})")
    return used


def _iter_selectors(text: str):
    """Yield the class name of every selector, without its pseudo/combinator.

    Scan from each unescaped ``.``. A backslash escapes the next character, so
    ``.hover\\:underline:hover`` defines ``hover:underline`` (the escaped colon
    is part of the name, the final ``:hover`` is not), and ``\\\\`` is one
    literal backslash. The token ends at the first unescaped pseudo, attribute,
    combinator, or whitespace character.
    """
    i = 0
    end = len(text)
    while i < end:
        if text[i] != ".":
            i += 1
            continue
        backslashes = 0
        j = i - 1
        while j >= 0 and text[j] == "\\":
            backslashes += 1
            j -= 1
        if backslashes % 2:
            # This dot was escaped as part of the previous class name.
            i += 1
            continue
        k = i + 1
        name: list[str] = []
        while k < end:
            char = text[k]
            if char == "\\":
                if k + 1 >= end:
                    break
                name.append(text[k + 1])
                k += 2
                continue
            if char.isspace() or char in SELECTOR_TERMINATORS:
                break
            name.append(char)
            k += 1
        unescaped = "".join(name)
        if unescaped and unescaped[0] not in "0123456789":
            yield unescaped
        # ``k`` is at the terminator: the next iteration handles a following
        # ``.`` class or skips a pseudo/combinator.
        i = k if k > i else i + 1


def custom_selectors() -> set[str]:
    """Class selectors defined by the project's own CSS sources."""
    names: set[str] = set()
    index_text = INDEX.read_text(encoding="utf-8")
    for block in STYLE_RE.findall(index_text):
        names.update(_iter_selectors(block))
    for name in ("tokens.css", "input.css"):
        path = FRONTEND / name
        if path.exists():
            names.update(_iter_selectors(path.read_text(encoding="utf-8")))
    return names


def css_selectors(text: str) -> set[str]:
    return set(_iter_selectors(text))


def expected_tailwind_version() -> str:
    lock = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))
    return lock["packages"]["node_modules/tailwindcss"]["version"]


def _utility_base(token: str) -> str:
    while True:
        match = VARIANT_RE.match(token)
        if not match:
            break
        token = token[match.end():]
    return token.lstrip("-")


def is_utility(token: str) -> bool:
    """Whether ``token`` is a styled Tailwind utility rather than a hook."""
    base = _utility_base(token)
    if not base or base[0] in "0123456789":
        return False
    return base in UTILITY_EXACT or base.startswith(UTILITY_ROOTS)


def check_css_text(text: str, *, source: str = "built CSS") -> list[str]:
    """Return failure messages; an empty list means the artifact is current."""
    failures: list[str] = []
    expected = expected_tailwind_version()
    banner = BANNER_RE.search(text)
    if not banner:
        failures.append(f"{source}: no 'tailwindcss vX.Y.Z' banner (not a Tailwind build?)")
    elif banner.group(1) != expected:
        failures.append(
            f"{source}: built by Tailwind {banner.group(1)}, package-lock.json resolves "
            f"{expected} - rebuild the CSS"
        )

    defined = css_selectors(text)
    allowed = custom_selectors()
    used = extract_used_classes()
    missing = sorted(
        token for token in used
        if is_utility(token) and token not in allowed and token not in defined
    )
    for token in missing:
        places = ", ".join(sorted(used[token])[:3])
        failures.append(f"{source}: missing utility class {token!r} (used by {places})")
    return failures


def _load_url(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "ModelWatcher-built-css-check/1.0", "Accept": "text/css,*/*"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    target = parser.add_mutually_exclusive_group()
    target.add_argument("path", nargs="?", default=str(DEFAULT_ARTIFACT), help="built CSS file (default: frontend/tailwind.min.css)")
    target.add_argument("--url", help="fetch the CSS the server actually serves (post-deploy check)")
    args = parser.parse_args(argv)

    if args.url:
        source = args.url
        try:
            text = _load_url(args.url)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"FAIL {source}: could not fetch: {exc}", file=sys.stderr)
            return 1
    else:
        path = Path(args.path)
        source = str(path)
        if not path.exists():
            print(f"FAIL {source}: no built CSS artifact (run npm run build:css)", file=sys.stderr)
            return 1
        text = path.read_text(encoding="utf-8", errors="replace")

    failures = check_css_text(text, source=source)
    if failures:
        print(f"FAIL {source}: {len(failures)} problem(s)")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    version = BANNER_RE.search(text).group(1)
    print(f"OK {source}: Tailwind {version}, every used utility class is defined")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
