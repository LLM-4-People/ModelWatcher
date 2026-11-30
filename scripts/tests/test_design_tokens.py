"""Contract: one owner for design tokens, and WCAG-safe text in both themes.

`frontend/tokens.css` is the only place a `--color-*` / `--chart-*` value may be
declared. `frontend/input.css` imports it for the build; `frontend/index.html`
links it after the built bundle so the runtime values are correct even when the
deployed `tailwind.min.css` is stale. This module locks down that ownership, the
`:root` → `.dark` cascade order, the resulting contrast in both themes, and the
rule that text is never dimmed with `opacity`.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
TOKENS_PATH = FRONTEND / "tokens.css"
INPUT_PATH = FRONTEND / "input.css"
INDEX_PATH = FRONTEND / "index.html"
DESIGN_PATH = ROOT / "DESIGN.md"
FILTER_JS_PATH = FRONTEND / "js" / "filter.js"

DECL_RE = re.compile(r"(--[\w-]+)\s*:\s*([^;]+);")
PROPERTY_RE = re.compile(r"([\w-]+)\s*:\s*([^;]+);")
TOKEN_DECL_RE = re.compile(r"--(?:color|chart)-[\w-]+\s*:")

AA_NORMAL = 4.5
SURFACES = ("base", "raised", "overlay", "panel-bg")

# Token -> surfaces it paints text on. Every pair must reach AA_NORMAL: all of
# these tokens style 10-16 px text somewhere in the UI (labels, values, badges,
# toast copy, chart ticks/legend/labels, tooltip copy, chips), so there is no
# large-text exception. Surface names resolve to `--color-<name>` except the
# two explicit token surfaces at the bottom.
TEXT_TOKEN_SURFACES: dict[str, tuple[str, ...]] = {
    "--color-text-primary": SURFACES,
    "--color-text-secondary": SURFACES,
    "--color-text-muted": SURFACES,
    "--color-text-faint": SURFACES,
    "--color-status-online": SURFACES,
    "--color-status-degraded": SURFACES,
    "--color-status-error": SURFACES,
    "--color-status-testing": SURFACES,
    "--color-tier-accent": SURFACES,
    "--color-tier-success": SURFACES,
    "--color-tier-warn": SURFACES,
    "--color-tier-danger": SURFACES,
    "--color-tier-danger-dark": SURFACES,
    "--color-tier-teal": SURFACES,
    "--color-notif-offline": SURFACES,
    "--color-notif-recovered": SURFACES,
    "--color-notif-degraded": SURFACES,
    "--color-notif-added": SURFACES,
    "--color-notif-removed": SURFACES,
    # Chart text is painted by canvas on the card/panel surface, never on overlay.
    "--color-chart-tick": ("base", "raised", "panel-bg"),
    "--color-chart-legend": ("base", "raised", "panel-bg"),
    "--chart-label-cc-tps": ("base", "raised", "panel-bg"),
    "--chart-label-cc-ttft": ("base", "raised", "panel-bg"),
    "--chart-label-cc-uptime": ("base", "raised", "panel-bg"),
    "--chart-label-cc-tails": ("base", "raised", "panel-bg"),
    "--chart-label-cc-batching": ("base", "raised", "panel-bg"),
    "--color-chart-tooltip-title": ("chart-tooltip-bg",),
    "--color-chart-tooltip-item": ("chart-tooltip-bg",),
    "--color-chart-tooltip-info": ("chart-tooltip-bg",),
    "--color-chip-text": ("chip-bg",),
}

# Selectors allowed to carry opacity < 1. Every entry is here because no
# readable text is ever rendered at the dimmed value; anything else fails.
OPACITY_ALLOWLIST: dict[str, str] = {
    # Sort arrow glyph. DESIGN.md classifies it as an icon-sized mark, not body
    # text; `aria-sort` on the <th> carries the state, and it is aria-hidden.
    ".sort-ind": "glyph-only sort arrow; state carried by aria-sort",
    "[aria-sort] > .sort-ind": "glyph-only sort arrow; state carried by aria-sort",
    # Hidden-until-visible tooltip. opacity 0 is the *hidden* state, not dimmed
    # readable text; `.visible` restores opacity 1 before it is shown.
    "#help-tip": "hidden state of a tooltip that is invisible until .visible",
    # Transient loading state on a chart-view pill: WCAG 1.4.3 exempts inactive
    # components, and pointer-events: none makes it non-interactive meanwhile.
    ".chart-view-pill.loading": "transient inactive control (1.4.3 exemption)",
    # Collapse chevrons: decorative glyphs; the day label and row visibility
    # already communicate collapsed state.
    ".hist-day .day-chevron": "decorative chevron glyph",
    ".day-sep-acc .day-chevron": "decorative chevron glyph",
    # Calendar cells outside the month render no text at all.
    ".cal-day.cal-empty": "empty calendar cell, no text content",
    # Exit-animation end state; the toast is removed from the DOM at opacity 0.
    ".toast.toast-out": "exit animation end state, element is removed",
    # Dark-mode grain texture: a pseudo-element with no text content.
    "html.dark::after": "decorative grain pseudo-element, no text",
}


# DESIGN.md documents the palette in YAML frontmatter. That is a *fourth* copy,
# so it is gated here against the token owner. This map carries names only —
# every expected value is read from tokens.css/input.css, never restated.
FRONTMATTER_COLOUR_TOKENS: dict[str, tuple[str, str]] = {
    "console-blue": ("--color-brand", "light"),
    "console-blue-strong": ("--color-accent-600", "light"),
    "radar-cyan": ("--chart-cc-tps", "light"),
    "pulse-aqua": ("--chart-cc-batching", "light"),
    "signal-green": ("--color-status-online", "light"),
    "signal-amber": ("--color-status-degraded", "light"),
    "signal-red": ("--color-status-error", "light"),
    "signal-red-critical": ("--color-tier-danger-dark", "light"),
    "signal-red-critical-dark": ("--color-tier-danger-dark", "dark"),
    "field-navy": ("--color-base", "dark"),
    "raised-navy": ("--color-raised", "dark"),
    "overlay-navy": ("--color-overlay", "dark"),
    "paper": ("--color-base", "light"),
    "raised-paper": ("--color-raised", "light"),
    "overlay-paper": ("--color-overlay", "light"),
    "text-strong-light": ("--color-text-primary", "light"),
    "text-secondary-light": ("--color-text-secondary", "light"),
    "text-muted-light": ("--color-text-muted", "light"),
    "text-faint-light": ("--color-text-faint", "light"),
    "text-strong-dark": ("--color-text-primary", "dark"),
    "text-secondary-dark": ("--color-text-secondary", "dark"),
    "text-muted-dark": ("--color-text-muted", "dark"),
    "text-faint-dark": ("--color-text-faint", "dark"),
    "border-light": ("--color-border-strong", "light"),
    "border-dark": ("--color-border-strong", "dark"),
}


# ── CSS parsing helpers ──────────────────────────────────────────────────────

def _strip_comments(css: str) -> str:
    """Remove /* ... */ while respecting strings (`@source "./js/*.js";`)."""
    out: list[str] = []
    i, n = 0, len(css)
    quote: str | None = None
    while i < n:
        ch = css[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(css[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            i += 1
            continue
        if css.startswith("/*", i):
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _tokens_declarations(block_body: str) -> dict[str, str]:
    return {name: value.strip() for name, value in DECL_RE.findall(block_body)}


def _token_blocks(css: str) -> list[tuple[str, int, str]]:
    """Top-level `:root` / `.dark` blocks as (selector, start, body), in order."""
    blocks = []
    for match in re.finditer(r"(?m)^\s*(:root|\.dark)\s*\{", css):
        depth, i = 1, match.end()
        while i < len(css) and depth:
            if css[i] == "{":
                depth += 1
            elif css[i] == "}":
                depth -= 1
            i += 1
        assert depth == 0, f"unbalanced block for {match.group(1)}"
        blocks.append((match.group(1), match.start(), css[match.end(): i - 1]))
    return blocks


def _style_rules(css: str, context: tuple[str, ...] = ()):
    """Yield (at-rule context, selector, declaration body) for style rules.

    Keyframes/font-face/property/theme at-rules are skipped: their contents are
    animation stops or declarations, not selectors. Grouping at-rules
    (@media/@supports/@layer/@container) are recursed into. Statement at-rules
    (@import/@source/...) end with `;` and are removed first, otherwise they
    would glue onto the next selector's prelude.
    """
    css = _strip_comments(css)
    css = re.sub(
        r"@(?:import|source|custom-variant|charset|plugin|config)\b[^;{}]*;", "", css
    )
    grouping = ("@media", "@supports", "@layer", "@container", "@scope")
    i = 0
    while i < len(css):
        open_brace = css.find("{", i)
        if open_brace == -1:
            break
        prelude = css[i:open_brace].strip()
        depth, j = 1, open_brace + 1
        while j < len(css) and depth:
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
            j += 1
        body = css[open_brace + 1: j - 1]
        if prelude.startswith("@"):
            if prelude.split()[0].lower() in grouping:
                yield from _style_rules(body, (*context, prelude))
        else:
            yield context, re.sub(r"\s+", " ", prelude), body
        i = j


def _css_texts() -> dict[str, str]:
    return {
        "index.html": INDEX_PATH.read_text(),
        "input.css": INPUT_PATH.read_text(),
    }


def _theme_tokens() -> tuple[dict[str, str], dict[str, str]]:
    blocks = _token_blocks(TOKENS_PATH.read_text())
    by_selector: dict[str, str] = {}
    for selector, _, body in blocks:
        assert selector not in by_selector, f"duplicate {selector} block in tokens.css"
        by_selector[selector] = body
    light = _tokens_declarations(by_selector[":root"])
    dark = dict(light)
    dark.update(_tokens_declarations(by_selector[".dark"]))
    return light, dark


# ── WCAG contrast helpers ────────────────────────────────────────────────────

def _parse_hex(value: str) -> tuple[int, int, int]:
    value = value.strip().lstrip("#")
    assert re.fullmatch(r"[0-9a-fA-F]{6}", value), f"not a hex colour: {value!r}"
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def channel(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: str, bg: str) -> float:
    a, b = _relative_luminance(_parse_hex(fg)), _relative_luminance(_parse_hex(bg))
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _surface_value(tokens: dict[str, str], surface: str) -> str:
    name = surface if surface.startswith("--") else f"--color-{surface}"
    assert name in tokens, f"surface token {name} is not declared in tokens.css"
    return tokens[name]


def _contrast_rows() -> tuple[list[str], list[str]]:
    """Return (passing rows, failing rows) as `theme | token | surface | ratio`."""
    light, dark = _theme_tokens()
    passing, failing = [], []
    for theme, tokens in (("light", light), ("dark", dark)):
        for token, surfaces in TEXT_TOKEN_SURFACES.items():
            assert token in tokens, f"{token} missing from tokens.css"
            for surface in surfaces:
                ratio = contrast_ratio(tokens[token], _surface_value(tokens, surface))
                row = f"{theme:5s} | {token:32s} | {surface:16s} | {ratio:5.2f}:1"
                (passing if ratio >= AA_NORMAL else failing).append(row)
    return passing, failing


# ── Tests ────────────────────────────────────────────────────────────────────

def test_tokens_css_is_the_sole_owner() -> None:
    """No token value may be declared in index.html; input.css only maps it."""
    light, _ = _theme_tokens()
    assert TOKEN_DECL_RE.findall(INDEX_PATH.read_text()) == [], (
        "index.html must not declare --color-*/--chart-* tokens; tokens.css owns them"
    )

    input_css = _strip_comments(INPUT_PATH.read_text())
    offenders = []
    for name in light:
        for value in re.findall(rf"{re.escape(name)}\s*:\s*([^;}}]+);", input_css):
            if value.strip() != f"var({name})":
                offenders.append(f"{name}: {value.strip()}")
    assert not offenders, (
        "input.css must only map tokens (NAME: var(NAME)) in @theme inline; "
        "literal values belong in tokens.css: " + "; ".join(offenders)
    )


def test_token_blocks_cascade_root_then_dark() -> None:
    css = TOKENS_PATH.read_text()
    blocks = _token_blocks(css)
    selectors = [selector for selector, _, _ in blocks]
    assert selectors == [":root", ".dark"], (
        f"tokens.css must declare exactly one :root then one .dark block, got {selectors}"
    )
    root_start, dark_start = blocks[0][1], blocks[1][1]
    assert root_start < dark_start, ".dark must come after :root (equal specificity)"

    root_decls = _tokens_declarations(blocks[0][2])
    dark_decls = _tokens_declarations(blocks[1][2])
    light_counts = re.findall(r"(--[\w-]+)\s*:", blocks[0][2])
    dark_counts = re.findall(r"(--[\w-]+)\s*:", blocks[1][2])
    dupes = {n for n in light_counts if light_counts.count(n) > 1}
    dupes |= {n for n in dark_counts if dark_counts.count(n) > 1}
    assert not dupes, f"token declared twice in one theme block: {sorted(dupes)}"

    unknown = set(dark_decls) - set(root_decls)
    assert not unknown, (
        ".dark may only override tokens declared in :root, found new: " + ", ".join(sorted(unknown))
    )


def test_text_contrast_reaches_aa_in_both_themes() -> None:
    passing, failing = _contrast_rows()
    print("\nWCAG text contrast (AA normal >= 4.5:1)\n" + "\n".join(passing + failing))
    assert not failing, (
        "Text tokens below 4.5:1 (measured):\n" + "\n".join(failing)
        + "\n\nFull table:\n" + "\n".join(passing + failing)
    )


def test_dark_text_tokens_are_not_light_values() -> None:
    """Regression guard: the inline light block used to beat `.dark` in dark mode."""
    light, dark = _theme_tokens()
    for name in (
        "--color-text-primary",
        "--color-text-secondary",
        "--color-text-muted",
        "--color-text-faint",
    ):
        assert dark[name] != light[name], f"{name} was not overridden in .dark"
        for surface in SURFACES:
            ratio = contrast_ratio(dark[name], _surface_value(dark, surface))
            assert ratio >= AA_NORMAL, (
                f"{name} dark = {dark[name]} on {surface} = {ratio:.2f}:1 (< 4.5:1)"
            )
    assert dark["--color-text-faint"] != light["--color-text-faint"]


def test_consumers_reference_tokens_exactly_once() -> None:
    input_css = INPUT_PATH.read_text()
    imports = re.findall(r'@import\s+["\']\./tokens\.css["\']', input_css)
    assert len(imports) == 1, f"input.css must import ./tokens.css once, got {len(imports)}"

    html = INDEX_PATH.read_text()
    links = re.findall(r'href="__STATIC_PREFIX__/tokens\.css"', html)
    assert len(links) == 1, f"index.html must link tokens.css once, got {len(links)}"
    tailwind_at = html.index('href="__STATIC_PREFIX__/tailwind.min.css"')
    tokens_at = html.index('href="__STATIC_PREFIX__/tokens.css"')
    assert tailwind_at < tokens_at, "tokens.css must load after tailwind.min.css"


def test_every_mapped_token_is_owned_by_tokens_css() -> None:
    light, _ = _theme_tokens()
    input_css = _strip_comments(INPUT_PATH.read_text())
    block = re.search(r"@theme\s+inline\s*\{(.*?)\n\}", input_css, re.S)
    assert block, "missing @theme inline block"
    mapped = dict(DECL_RE.findall(block.group(1)))
    missing = sorted(set(mapped) - set(light))
    assert not missing, "tokens mapped in input.css but never declared in tokens.css: " + ", ".join(missing)
    bad = [name for name, value in mapped.items() if value.strip() != f"var({name})"]
    assert not bad, "self-referential @theme inline mapping expected: " + ", ".join(bad)


# ── Single-owner and utility-namespace gates ────────────────────────────────
# `tokens.css` is the only declaration site. Everywhere else a `--color-*`
# declaration must be the self-mapping `NAME: var(NAME)`; anything else is a
# literal value and therefore a second owner. Consumers may only *reference*
# tokens that `tokens.css` actually declares.

COLOUR_DECL_RE = re.compile(r"(--color-[\w-]+)\s*:\s*([^;{}]+);")
COLOUR_VAR_RE = re.compile(r"var\(\s*(--color-[\w-]+)\s*\)")
COLOUR_STRING_RE = re.compile(r"""['"](--color-[\w-]+)['"]""")
CONSUMER_SUFFIXES = (".css", ".html", ".js")

# The raw palette families. Utilities for these names must exist, so each
# moved token needs an `@theme inline` entry even when no class uses it today.
PALETTE_TOKEN_RE = re.compile(r"--color-(?:surface|accent|success|warn|danger|teal)-\d+$")
PALETTE_UTILITY_RE = re.compile(
    r"\b(?:bg|text|border|ring|from|to|via|fill|stroke|shadow|outline|decoration)"
    r"-((?:surface|accent|success|warn|danger|teal)-\d+)(?:/\d+)?\b"
)
EXPECTED_PALETTE = frozenset(
    [f"--color-surface-{step}" for step in (50, 100, 200, 300, 400, 500, 600, 700, 800, 900)]
    + [f"--color-accent-{step}" for step in (400, 500, 600)]
    + [f"--color-success-{step}" for step in (400, 500)]
    + [f"--color-warn-{step}" for step in (400, 500)]
    + [f"--color-danger-{step}" for step in (400, 500, 700)]
    + [f"--color-teal-{step}" for step in (400, 500)]
)

# Token names we reference but intentionally do not own. Empty today: every
# `--color-*` the app touches must be declared in tokens.css. Add a name here
# only for a Tailwind built-in we consume without declaring.
NOT_OUR_TOKENS: frozenset[str] = frozenset()


def _frontend_texts() -> dict[str, str]:
    texts: dict[str, str] = {}
    for path in sorted(FRONTEND.rglob("*")):
        if not path.is_file() or path.suffix not in CONSUMER_SUFFIXES:
            continue
        texts[str(path.relative_to(FRONTEND))] = path.read_text(errors="replace")
    return texts


def _literal_colour_declarations(texts: dict[str, str]) -> list[str]:
    """`--color-*: <non-var mapping>` declarations, i.e. second value owners.

    The owner file is always exempt, so this returns [] for a correct tree no
    matter which texts a caller passes in.
    """
    offenders: list[str] = []
    for source, text in texts.items():
        if Path(source).name == "tokens.css":
            continue
        for token, value in COLOUR_DECL_RE.findall(_strip_comments(text)):
            if value.strip() != f"var({token})":
                offenders.append(f"{source}: {token}: {value.strip()}")
    return offenders


def _undeclared_colour_references(
    texts: dict[str, str], declared: set[str]
) -> list[str]:
    referenced: set[str] = set()
    for text in texts.values():
        css = _strip_comments(text)
        referenced |= set(COLOUR_VAR_RE.findall(css))
        referenced |= set(COLOUR_STRING_RE.findall(css))
    return sorted(referenced - declared - NOT_OUR_TOKENS)


def _inline_theme_mapping(input_css: str) -> dict[str, str]:
    block = re.search(r"@theme\s+inline\s*\{(.*?)\n\}", _strip_comments(input_css), re.S)
    assert block, "missing @theme inline block in input.css"
    return dict(DECL_RE.findall(block.group(1)))


def _missing_palette_mappings(
    declared: dict[str, str], mapping: dict[str, str]
) -> list[str]:
    return sorted(
        name
        for name in declared
        if PALETTE_TOKEN_RE.fullmatch(name) and name not in mapping
    )


def _palette_utility_tokens(texts: dict[str, str]) -> set[str]:
    tokens: set[str] = set()
    for text in texts.values():
        for utility in PALETTE_UTILITY_RE.findall(text):
            tokens.add(f"--color-{utility}")
    return tokens


def test_no_colour_literal_is_declared_outside_tokens_css() -> None:
    offenders = _literal_colour_declarations(_frontend_texts())
    assert not offenders, (
        "tokens.css owns every --color-* value; other files may only map "
        "NAME: var(NAME):\n" + "\n".join(offenders)
    )


def test_every_referenced_colour_token_is_declared_in_tokens_css() -> None:
    light, dark = _theme_tokens()
    missing = _undeclared_colour_references(_frontend_texts(), set(light) | set(dark))
    assert not missing, (
        "var(--color-*) / string references with no declaration in tokens.css: "
        + ", ".join(missing)
    )


def test_palette_primitives_are_owned_and_utility_mapped() -> None:
    light, _ = _theme_tokens()
    palette = {name for name in light if PALETTE_TOKEN_RE.fullmatch(name)}
    assert palette == set(EXPECTED_PALETTE), (
        "palette primitives in tokens.css drifted; missing: "
        f"{sorted(EXPECTED_PALETTE - palette)}, unexpected: {sorted(palette - EXPECTED_PALETTE)}"
    )

    mapping = _inline_theme_mapping(INPUT_PATH.read_text())
    missing = _missing_palette_mappings(light, mapping)
    assert not missing, (
        "@theme inline must map every palette token so its utilities exist: "
        + ", ".join(missing)
    )

    used = _palette_utility_tokens(_frontend_texts())
    assert used <= set(EXPECTED_PALETTE), (
        "app uses palette utilities with no token in tokens.css: "
        + ", ".join(sorted(used - set(EXPECTED_PALETTE)))
    )
    unmapped = sorted(name for name in used if name not in mapping)
    assert not unmapped, "used palette utilities are not mapped inline: " + ", ".join(unmapped)


# ── Negative proofs: each gate must fail on the split it exists to catch ─────

def test_gate_rejects_a_new_literal_in_input_css() -> None:
    texts = {"input.css": "@theme inline {\n  --color-rogue: #123456;\n}"}
    assert _literal_colour_declarations(texts) == ["input.css: --color-rogue: #123456"]
    # ...while a self-mapping is accepted.
    assert not _literal_colour_declarations(
        {"input.css": "@theme inline {\n  --color-rogue: var(--color-rogue);\n}"}
    )


def test_gate_rejects_a_consumed_but_undeclared_token() -> None:
    light, dark = _theme_tokens()
    declared = set(light) | set(dark)
    texts = {
        "index.html": ".x { color: var(--color-ghost); }",
        "js/x.js": "getComputedStyle(el).getPropertyValue('--color-phantom')",
    }
    assert _undeclared_colour_references(texts, declared) == [
        "--color-ghost",
        "--color-phantom",
    ]


def test_gate_rejects_a_moved_token_that_loses_its_inline_mapping() -> None:
    light, _ = _theme_tokens()
    mapping = _inline_theme_mapping(INPUT_PATH.read_text())
    assert _missing_palette_mappings(light, mapping) == []
    del mapping["--color-surface-400"]
    assert _missing_palette_mappings(light, mapping) == ["--color-surface-400"]


def test_no_text_is_dimmed_by_opacity() -> None:
    """Any opacity < 1 must be an allowlisted, text-free decoration."""
    seen_allowlisted = set()
    offenders = []
    for source, css in _css_texts().items():
        for _context, selector, body in _style_rules(css):
            values = re.findall(r"(?:^|[;{])\s*opacity\s*:\s*([0-9.]+)", body)
            for raw in values:
                if float(raw) >= 1:
                    continue
                if selector in OPACITY_ALLOWLIST:
                    seen_allowlisted.add(selector)
                    continue
                offenders.append(f"{source}: {selector} {{ opacity: {raw} }}")
    assert not offenders, (
        "Text must be dimmed with colour, not opacity:\n" + "\n".join(offenders)
    )
    stale = set(OPACITY_ALLOWLIST) - seen_allowlisted
    assert not stale, f"allowlist entries no longer present: {sorted(stale)}"


# Scale entries that a single rule owns: frontmatter key -> (selector, property).
# The expected value is always read from that declaration, never restated here.
SCALE_OWNERS: dict[str, tuple[str, str]] = {
    "rounded.micro": (".provider-logo", "border-radius"),
    "rounded.chip": (".badge-chip", "border-radius"),
    "rounded.control": (".filter-specs-btn", "border-radius"),
    "rounded.card": ('[id^="card-"]', "border-radius"),
    "rounded.dialog": ("#modal-panel", "border-radius"),
    "rounded.sheet": ("#notif-panel", "border-radius"),
    "rounded.pill": (".notif-chip", "border-radius"),
    "spacing.hairline": (".testing-pulse::after", "padding"),
    "spacing.tight": (".filter-status-opts", "gap"),
    "spacing.compact": (".hist-table td", "padding"),
    "typography.label.fontSize": (".hist-table th", "font-size"),
    "typography.micro.fontSize": (".help-item-desc", "font-size"),
    "typography.control.fontSize": (".notif-setting-label", "font-size"),
    "typography.mono.fontSize": (".kv-grid", "font-size"),
}

# Scale entries used in many rules, with no single semantic owner. The value is
# read from DESIGN.md and must still be used at least this many times for that
# property, so a drift to a value nothing uses fails.
SCALE_MIN_COUNTS: dict[str, tuple[str, int]] = {
    "typography.headline.fontSize": ("font-size", 2),
    "typography.title.fontSize": ("font-size", 3),
    "typography.body.fontSize": ("font-size", 3),
    "typography.data.fontSize": ("font-size", 3),
    "spacing.card-gap": ("gap", 3),
    "spacing.card-padding": ("padding", 5),
    "spacing.section": ("gap|padding|margin", 1),
}


def _design_frontmatter() -> dict:
    text = DESIGN_PATH.read_text()
    block = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert block, "DESIGN.md must start with YAML frontmatter"
    return yaml.safe_load(block.group(1))


def _primitive_tokens() -> dict[str, str]:
    """Entries in input.css's plain `@theme` block (non-colour only)."""
    css = _strip_comments(INPUT_PATH.read_text())
    block = re.search(r"@theme\s*\{(.*?)\n\}", css, re.S)
    assert block, "missing @theme block in input.css"
    return _tokens_declarations(block.group(1))


def _owner_tokens() -> tuple[dict[str, str], dict[str, str]]:
    light, dark = _theme_tokens()
    primitives = _primitive_tokens()
    return ({**primitives, **light}, {**primitives, **dark})


def test_design_md_colours_match_their_tokens() -> None:
    """DESIGN.md frontmatter hexes must equal the token they document."""
    colours = _design_frontmatter()["colors"]
    unmapped = set(colours) - set(FRONTMATTER_COLOUR_TOKENS)
    assert not unmapped, (
        "DESIGN.md documents colours with no token owner mapping: "
        + ", ".join(sorted(unmapped))
    )

    light, dark = _owner_tokens()
    mismatches = []
    for key, (token, theme) in FRONTMATTER_COLOUR_TOKENS.items():
        owner = (light if theme == "light" else dark).get(token)
        documented = str(colours[key]).strip()
        if owner is None:
            mismatches.append(f"colors.{key}: token {token} is not declared")
        elif documented.lower() != owner.lower():
            mismatches.append(
                f'colors.{key} = "{documented}" != {theme} {token} = "{owner}"'
            )
    assert not mismatches, (
        "DESIGN.md frontmatter drifted from its token owner:\n" + "\n".join(mismatches)
    )


def _documented_scale_value(frontmatter: dict, key: str) -> str:
    section, *rest = key.split(".")
    if section == "typography":
        name, prop = rest
        return str(frontmatter["typography"][name][prop])
    return str(frontmatter[section][rest[0]])


def _selector_declarations() -> dict[tuple[str, str], str]:
    """Last declaration per (selector, property), including @media overrides."""
    declarations: dict[tuple[str, str], str] = {}
    for source in (INDEX_PATH.read_text(), INPUT_PATH.read_text()):
        for _context, selector, body in _style_rules(source):
            for name, value in PROPERTY_RE.findall(body):
                declarations[(selector, name)] = value.strip()
    return declarations


def test_design_md_scales_match_their_owner_rule() -> None:
    """Every documented radius/spacing/font size is pinned to one declaration."""
    frontmatter = _design_frontmatter()
    documented = {f"rounded.{key}" for key in frontmatter["rounded"]}
    documented |= {f"spacing.{key}" for key in frontmatter["spacing"]}
    documented |= {f"typography.{key}.fontSize" for key in frontmatter["typography"]}
    mapped = set(SCALE_OWNERS) | set(SCALE_MIN_COUNTS)
    assert documented == mapped, (
        "DESIGN.md scale entries and the gate disagree; unmapped: "
        f"{sorted(documented - mapped)}, stale: {sorted(mapped - documented)}"
    )

    declarations = _selector_declarations()
    css = INDEX_PATH.read_text() + "\n" + INPUT_PATH.read_text()
    failures = []

    for key, (selector, prop) in SCALE_OWNERS.items():
        documented_value = _documented_scale_value(frontmatter, key)
        owner = declarations.get((selector, prop))
        if owner is None:
            failures.append(f'{key} = "{documented_value}": no `{selector} {{ {prop} }}` found')
            continue
        owner_first = owner.split()[0]
        if owner_first.lower() != documented_value.strip().split()[0].lower():
            failures.append(
                f'{key} = "{documented_value}" != {selector} {{ {prop}: {owner} }}'
            )

    for key, (props, minimum) in SCALE_MIN_COUNTS.items():
        documented_value = _documented_scale_value(frontmatter, key)
        pattern = (
            rf"(?:^|[;{{])\s*(?:{props})\s*:\s*[^;{{}}]*"
            rf"{re.escape(documented_value)}(?![0-9.])"
        )
        found = len(re.findall(pattern, css))
        if found < minimum:
            failures.append(
                f'{key} = "{documented_value}": only {found} `{props}: {documented_value}` '
                f"declaration(s), need >= {minimum}"
            )

    assert not failures, "DESIGN.md scale drifted from its CSS owner:\n" + "\n".join(failures)


def test_disabled_filter_option_stays_readable() -> None:
    """The disabled filter chip is information: colour-dimmed, inert, announced."""
    rule = None
    for _context, selector, body in _style_rules(INDEX_PATH.read_text()):
        if selector == ".filter-disabled":
            rule = body
    assert rule, ".filter-disabled rule not found in index.html"
    assert "opacity" not in rule, ".filter-disabled must not use opacity"
    assert "cursor" not in rule, "cursor is dead under pointer-events: none"
    assert re.search(r"pointer-events\s*:\s*none", rule), "disabled chip must stay inert"
    assert re.search(r"color\s*:\s*var\(--color-text-muted\)", rule), (
        "disabled chip must keep readable muted text"
    )
    assert re.search(r"border|outline", rule), "disabled state needs a non-colour affordance"

    js = FILTER_JS_PATH.read_text()
    assert "aria-disabled" in js, "filter.js must announce the disabled state"
    assert "filter-disabled" in js, "filter.js must own the visual disabled class"


def test_fouc_paint_and_theme_colour_match_the_token_owner() -> None:
    """The pre-paint literals are copies; they must equal tokens.css values.

    `index.html` paints the page background/text before tokens.css and JS load,
    and the routes bootstrap updates `<meta name="theme-color">` for the active
    theme. Those values cannot reference CSS variables at parse time, so they
    are gated here instead of drifting silently from the token owner.
    """
    light, dark = _theme_tokens()
    html = INDEX_PATH.read_text(encoding="utf-8")
    expected_light = (
        f"html{{background:{light['--color-surface-50']};"
        f"color:{light['--color-text-primary']};"
    )
    expected_dark = (
        f"html.dark{{background:{dark['--color-surface-900']};"
        f"color:{dark['--color-text-primary']}"
    )
    assert expected_light in html, "index.html pre-paint light values drifted from tokens.css"
    assert expected_dark in html, "index.html pre-paint dark values drifted from tokens.css"

    routes = (ROOT / "backend" / "routes.py").read_text(encoding="utf-8")
    theme_color = f'd?"{dark["--color-surface-900"]}":"{light["--color-surface-50"]}"'
    assert theme_color in routes, "routes bootstrap theme-color drifted from tokens.css"
