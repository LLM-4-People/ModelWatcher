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
   template expressions, and class maps) has a selector in the bundle.
   Behaviour hooks and custom selectors are not utilities; custom selectors are
   derived from the project's own CSS sources (`frontend/index.html` inline
   `<style>`, `frontend/tokens.css`, `frontend/input.css`), never hand-listed.

Class discovery is reference- and shape-based, not name-based: a class map is
any object whose string values are all class lists, or any object property with
a class role (`cls`, `dot`, `text`, ...), wherever it is declared. That is what
finds `_DOT_SIZE`, `_baseWrapperCls`, and multi-class values such as
`BELL_STATE_CLASSES` without growing a whitelist of variable names.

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
BANNER_RE = re.compile(r"tailwindcss v(\d+\.\d+\.\d+)")
# An unescaped pseudo/attribute/combinator ends a class token. Variant colons
# are escaped in the bundle (`.hover\:underline:hover`), so the first colon is
# part of the name and the second one is not.
SELECTOR_TERMINATORS = frozenset(":[].#,)>+~{}(*=;|^$/")

CLASS_TOKEN_RE = re.compile(r"^[a-z0-9_:\[\]%#!./-]+$")
SKIP_CHARS = frozenset("${}{}'\"`\\")
STRING_QUOTES = frozenset("'\"`")
# A property that holds a class list, whatever the variable is called. This is
# a role, not a name: `dot: 'bg-text-faint'` and `cls: 'text-tier-success'` are
# class positions even when the enclosing map has no recognised name.
CLASS_ROLE_KEYS = frozenset(("cls", "class", "classes", "className", "dot", "text", "bg", "border"))

IDENT_RE = re.compile(r"[A-Za-z_$][\w$]*")
DECL_RE = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=")
CLASS_ATTR_RE = re.compile(r"\bclass\s*=\s*")
CLASSNAME_RE = re.compile(r"\bclassName\s*=\s*")
SET_ATTR_RE = re.compile(r"""setAttribute\(\s*(['"])class\1\s*,""")
CLASSLIST_RE = re.compile(r"classList\.(?:add|remove|toggle|replace)\(")
# The project's one helper that writes `el.className` from its argument.
SETCLASS_RE = re.compile(r"\bsetClass\(")

JS_KEYWORDS = frozenset((
    "await", "break", "case", "catch", "class", "const", "continue", "default",
    "delete", "do", "else", "export", "extends", "false", "finally", "for",
    "function", "if", "import", "in", "instanceof", "let", "new", "null",
    "return", "static", "super", "switch", "this", "throw", "true", "try",
    "typeof", "undefined", "var", "void", "while", "yield",
))


def _skip_string(text: str, start: int) -> int:
    """Index after the JS string/template literal that starts at ``start``."""
    quote = text[start]
    i = start + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return i


def _take_braced(text: str, start: int) -> tuple[str, int]:
    """Inner text of a ``${...}`` expression and the index after its ``}``."""
    i = start
    depth = 0
    while i < len(text):
        char = text[i]
        if char in STRING_QUOTES:
            i = _skip_string(text, i)
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            if depth == 0:
                return text[start:i], i + 1
            depth -= 1
        i += 1
    return text[start:], len(text)


def _balanced_literal(text: str, start: int) -> str:
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    i = start
    while i < len(text):
        char = text[i]
        if char in STRING_QUOTES:
            i = _skip_string(text, i)
            continue
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        i += 1
    return text[start:]


def _read_quoted_parts(text: str, start: int) -> tuple[list[tuple[str, str]], int]:
    """Split a quoted/template value into literal chunks and ``${...}`` parts."""
    quote = text[start]
    parts: list[tuple[str, str]] = []
    buffer: list[str] = []
    i = start + 1
    while i < len(text):
        char = text[i]
        if char == "\\":
            buffer.append(text[i:i + 2])
            i += 2
            continue
        if char == quote:
            i += 1
            break
        if char == "$" and text.startswith("${", i):
            parts.append(("lit", "".join(buffer)))
            buffer = []
            inner, i = _take_braced(text, i + 2)
            parts.append(("expr", inner))
            continue
        buffer.append(char)
        i += 1
    parts.append(("lit", "".join(buffer)))
    return parts, i


def _iter_template_parts(text: str):
    """Yield literal chunks and inner expressions from an expression string."""
    i = 0
    while i < len(text):
        char = text[i]
        if char not in STRING_QUOTES:
            i += 1
            continue
        if char == "`":
            parts, i = _read_quoted_parts(text, i)
            yield from parts
        else:
            end = _skip_string(text, i)
            yield "lit", text[i + 1:end - 1]
            i = end


def _mask_strings(text: str) -> str:
    """Replace literal contents with spaces so identifiers inside strings vanish."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] in STRING_QUOTES:
            end = _skip_string(text, i)
            out.append(text[i] + " " * max(0, end - i - 2) + text[end - 1:end])
            i = end
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _identifiers(text: str):
    masked = _mask_strings(text)
    for match in IDENT_RE.finditer(masked):
        name = match.group(0)
        if name in JS_KEYWORDS:
            continue
        before = masked[:match.start()].rstrip()
        if before.endswith("."):
            continue
        yield name


def _initializer(text: str, start: int) -> str:
    """The initializer expression of a declaration, bounded to one statement."""
    i = start
    while i < len(text) and text[i] in " \t":
        i += 1
    if i < len(text) and text[i] in "[{":
        return _balanced_literal(text, i)
    depth = 0
    begin = i
    while i < len(text):
        char = text[i]
        if char in STRING_QUOTES:
            i = _skip_string(text, i)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth:
                depth -= 1
        elif depth == 0 and char in ";\n":
            break
        i += 1
    return text[begin:i].strip()


def _declarations(sources: dict[str, str]) -> dict[str, list[tuple[str, str]]]:
    decls: dict[str, list[tuple[str, str]]] = {}
    for where, text in sources.items():
        if not where.endswith(".js"):
            continue
        for match in DECL_RE.finditer(text):
            init = _initializer(text, match.end())
            if init:
                decls.setdefault(match.group(1), []).append((where, init))
    return decls


def _class_shaped(value: str) -> bool:
    """Whether every whitespace token has a class-name shape (prose/hex fail)."""
    tokens = value.split()
    return bool(tokens) and all(CLASS_TOKEN_RE.match(token) for token in tokens)


def _class_tokens(value: str):
    """Return tokens when ``value`` is a class list, else ``None`` (prose/hex)."""
    if not _class_shaped(value):
        return None
    tokens = value.split()
    if not any(is_utility(token) for token in tokens):
        return None
    return tokens


def _single_literal(value: str):
    """The text of a value that is exactly one plain string/template literal."""
    raw = value.strip()
    if len(raw) < 2 or raw[0] not in STRING_QUOTES or raw[-1] != raw[0]:
        return None
    if _skip_string(raw, 0) != len(raw):
        return None
    parts, _ = _read_quoted_parts(raw, 0)
    if all(kind == "lit" for kind, _ in parts):
        return "".join(text for _, text in parts)
    return None


def _split_props(body: str):
    """Yield ``(key, value)`` for the top-level properties of ``{...}``."""
    inner = body[1:-1] if len(body) >= 2 else ""
    parts: list[str] = []
    start = 0
    depth = 0
    i = 0
    while i < len(inner):
        char = inner[i]
        if char in STRING_QUOTES:
            i = _skip_string(inner, i)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(inner[start:i])
            start = i + 1
        i += 1
    parts.append(inner[start:])
    for part in parts:
        depth = 0
        i = 0
        while i < len(part):
            char = part[i]
            if char in STRING_QUOTES:
                i = _skip_string(part, i)
                continue
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
            elif char == ":" and depth == 0:
                yield part[:i].strip(), part[i + 1:]
                break
            i += 1


def _iter_objects(body: str):
    """Yield every object literal nested in a declaration body."""
    i = 0
    while i < len(body):
        char = body[i]
        if char in STRING_QUOTES:
            i = _skip_string(body, i)
            continue
        if char == "{":
            yield _balanced_literal(body, i)
            i += 1
            continue
        i += 1


def _all_class_values(body: str) -> list[str]:
    """Values of an object whose every string property is a class list."""
    values = []
    for _, value in _split_props(body):
        literal = _single_literal(value)
        if literal is not None:
            values.append(literal)
    if not values or not all(_class_tokens(value) for value in values):
        return []
    return values


def _role_values(body: str) -> list[str]:
    """Class-role properties (`cls`, `dot`, ...) with a class-list value."""
    values = []
    for key, value in _split_props(body):
        role = key.strip().strip("'\"")
        if role not in CLASS_ROLE_KEYS:
            continue
        literal = _single_literal(value)
        if literal is not None and _class_tokens(literal):
            values.append(literal)
    return values


def _shape_literals(body: str):
    """Class-list literals found by role or by an all-class object."""
    for obj in _iter_objects(body):
        yield from _all_class_values(obj)
        yield from _role_values(obj)


def _referenced_values(body: str):
    """Every class-shaped top-level value of a map referenced from a class position.

    A referenced map is data for this position by construction, so a value that
    is only a behaviour hook (`ws-dot-connecting`) still belongs here even though
    it has no utility to trigger the all-class shape rule.
    """
    for _, value in _split_props(body):
        literal = _single_literal(value)
        if literal is not None and _class_shaped(literal):
            yield literal


def _collect_expr(expr: str, where: str, decls, add, depth: int = 3, seen=None) -> None:
    """Add every literal in a class-position expression and follow identifiers."""
    if depth <= 0:
        return
    seen = seen if seen is not None else set()
    for kind, value in _iter_template_parts(expr):
        if kind == "lit":
            add(value, where)
        else:
            _collect_expr(value, where, decls, add, depth - 1, seen)
    for name in _identifiers(expr):
        if name in seen:
            continue
        seen.add(name)
        for decl_where, init in decls.get(name, ()):
            label = f"{decl_where} ({name})"
            if init[:1] in "[{":
                for literal in _shape_literals(init):
                    add(literal, label)
                for literal in _referenced_values(init):
                    add(literal, label)
            else:
                _collect_expr(init, label, decls, add, depth - 1, seen)


def _split_args(text: str, open_index: int) -> list[str]:
    """Top-level arguments of the call whose ``(`` is at ``open_index``."""
    args: list[str] = []
    start = open_index + 1
    depth = 0
    i = start
    while i < len(text):
        char = text[i]
        if char in STRING_QUOTES:
            i = _skip_string(text, i)
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                args.append(text[start:i])
                return args
            depth -= 1
        elif char == "," and depth == 0:
            args.append(text[start:i])
            start = i + 1
        i += 1
    args.append(text[start:])
    return args


def _collect_class_positions(text: str, where: str, decls, add) -> None:
    for match in CLASS_ATTR_RE.finditer(text):
        i = match.end()
        while i < len(text) and text[i] in " \t":
            i += 1
        if i >= len(text) or text[i] not in STRING_QUOTES:
            continue
        parts, _ = _read_quoted_parts(text, i)
        for kind, value in parts:
            if kind == "lit":
                add(value, where)
            else:
                _collect_expr(value, where, decls, add)
    for match in CLASSNAME_RE.finditer(text):
        _collect_expr(_initializer(text, match.end()), where, decls, add)
    for match in SET_ATTR_RE.finditer(text):
        args = _split_args(text, text.index("(", match.start()))
        for expr in args[1:]:
            _collect_expr(expr, where, decls, add)
    for pattern in (CLASSLIST_RE, SETCLASS_RE):
        for match in pattern.finditer(text):
            args = _split_args(text, text.index("(", match.start()))
            for expr in args:
                _collect_expr(expr, where, decls, add)


def _split_classes(raw: str):
    for token in raw.split():
        if not token or any(ch in SKIP_CHARS for ch in token):
            continue
        yield token


def extract_from_sources(sources: dict[str, str]) -> dict[str, set[str]]:
    """Return ``{class token: {source, ...}}`` from class positions in ``sources``."""
    used: dict[str, set[str]] = {}

    def add(raw: str, where: str) -> None:
        for token in _split_classes(raw):
            used.setdefault(token, set()).add(where)

    decls = _declarations(sources)
    for where, text in sources.items():
        _collect_class_positions(text, where, decls, add)
    for name, entries in decls.items():
        for decl_where, init in entries:
            if init[:1] not in "[{":
                continue
            for literal in _shape_literals(init):
                add(literal, f"{decl_where} ({name})")
    return used


def extract_used_classes() -> dict[str, set[str]]:
    """Return ``{class token: {source, ...}}`` from class positions in the app."""
    sources = {"frontend/index.html": INDEX.read_text(encoding="utf-8")}
    for path in sorted(JS_DIR.rglob("*.js")):
        if VENDOR_DIR in path.parents:
            continue
        sources[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
    return extract_from_sources(sources)


def _iter_selectors(text: str):
    """Yield the class name of every selector, without its pseudo/combinator.

    Scan from each unescaped ``.``. A backslash escapes the next character, so
    ``.hover\\:underline:hover`` defines ``hover:underline`` (the escaped colon
    is part of the name, the final ``:hover`` is not), and ``\\\\`` is one
    literal backslash. The token ends at the first unescaped pseudo, attribute,
    combinator, or whitespace character.

    A digit-leading name is a Tailwind variant utility (``.2xl\\:flex``) only
    when it carries the variant colon; a decimal fragment such as ``.5rem`` in a
    declaration has none and is not a selector.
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
        if unescaped and not (unescaped[0].isdigit() and ":" not in unescaped):
            yield unescaped
        # ``k`` is at the terminator: the next iteration handles a following
        # ``.`` class or skips a pseudo/combinator.
        i = k if k > i else i + 1


def custom_selectors() -> set[str]:
    """Class selectors defined by the project's own CSS sources."""
    names: set[str] = set()
    index_text = INDEX.read_text(encoding="utf-8")
    for block in re.findall(r"<style[^>]*>(.*?)</style>", index_text, re.DOTALL):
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
    # An interpolated id prefix (``content-${slug}``) is not a utility: every
    # real utility names a value or a complete bare utility, so a trailing
    # separator means the extractor met an incomplete template literal.
    if base.endswith("-"):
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
