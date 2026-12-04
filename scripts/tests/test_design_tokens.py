"""Contract: one owner for design tokens, and WCAG-safe text in both themes.

`frontend/tokens.css` is the only place a `--color-*` / `--chart-*` value may be
declared. `frontend/input.css` imports it for the build; `frontend/index.html`
links it after the built bundle so the runtime values are correct even when the
deployed `tailwind.min.css` is stale. This module locks down that ownership, the
`:root` → `.dark` cascade order, the resulting contrast in both themes, and the
rule that text is never dimmed with `opacity`.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

import yaml
from _frontend_harness import _run_node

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
SURFACES = ("page", "raised", "overlay", "panel-bg")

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
    "--color-chart-tick": ("page", "raised", "panel-bg"),
    "--color-chart-legend": ("page", "raised", "panel-bg"),
    "--chart-label-cc-tps": ("page", "raised", "panel-bg"),
    "--chart-label-cc-ttft": ("page", "raised", "panel-bg"),
    "--chart-label-cc-uptime": ("page", "raised", "panel-bg"),
    "--chart-label-cc-tails": ("page", "raised", "panel-bg"),
    "--chart-label-cc-batching": ("page", "raised", "panel-bg"),
    "--color-chart-tooltip-title": ("chart-tooltip-bg",),
    "--color-chart-tooltip-item": ("chart-tooltip-bg",),
    "--color-chart-tooltip-info": ("chart-tooltip-bg",),
    "--color-chip-text": ("chip-bg",),
}

# Selectors allowed to carry opacity < 1. Every entry is here because no
# readable text is ever rendered at the dimmed value; anything else fails.
# The second tuple element is the category the reason belongs to: a
# `disabled-control` entry must actually select a disabled/aria-disabled
# control, because WCAG 1.4.3 exempts inactive components rather than live text.
OPACITY_ALLOWLIST: dict[str, tuple[str, str]] = {
    # Hidden-until-visible tooltip. opacity 0 is the *hidden* state, not dimmed
    # readable text; `.visible` restores opacity 1 before it is shown.
    "#help-tip": ("hidden state of a tooltip that is invisible until .visible", "hidden-state"),
    # Transient loading state on a chart-view pill: WCAG 1.4.3 exempts inactive
    # components, and pointer-events: none makes it non-interactive meanwhile.
    ".chart-view-pill.loading": ("transient inactive control (1.4.3 exemption)", "transient-control"),
    # Out-of-range calendar days are <button disabled> controls that still render
    # their day number; 1.4.3 exempts inactive components. The selector carries
    # the state so this entry cannot drift onto live text.
    ".cal-day.cal-empty[disabled]": (
        "disabled out-of-range day button (WCAG 1.4.3 inactive control)",
        "disabled-control",
    ),
    # Exit-animation end state; the toast is removed from the DOM at opacity 0.
    ".toast.toast-out": ("exit animation end state, element is removed", "exit-animation"),
    # Dark-mode grain texture: a pseudo-element with no text content.
    "html.dark::after": ("decorative grain pseudo-element, no text", "text-free-pseudo"),
}

OPACITY_CATEGORIES = frozenset(
    {"decoration", "hidden-state", "transient-control", "disabled-control",
     "exit-animation", "text-free-pseudo"}
)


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
    "field-navy": ("--color-page", "dark"),
    "raised-navy": ("--color-raised", "dark"),
    "overlay-navy": ("--color-overlay", "dark"),
    "paper": ("--color-page", "light"),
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
    return _rgb_contrast(_parse_hex(fg), _parse_hex(bg))


def _rgb_contrast(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    a, b = _relative_luminance(fg), _relative_luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


# ── Composited surfaces ──────────────────────────────────────────────────────
# `color-mix(in srgb, X 12%, transparent)` resolves to X at 12% alpha, which
# then composites over whatever is behind the element. Checking text only
# against the flat surface missed two real failures: the selected tier chip
# (tier text on its own 12% tint) and dark faint text inside a hovered row.
# These helpers reproduce the browser's compositing so both are gated.

_MIX_RE = re.compile(
    r"color-mix\(in srgb,\s*var\((--[\w-]+)\)\s*(\d+(?:\.\d+)?)%,\s*transparent\)"
)


def _resolve_colour(tokens: dict[str, str], name: str):
    """Token -> (r, g, b), or ("tint", (r, g, b), alpha) for a color-mix."""
    value = tokens[name].strip()
    alias = re.fullmatch(r"var\((--[\w-]+)\)", value)
    if alias:
        return _resolve_colour(tokens, alias.group(1))
    tint = _MIX_RE.fullmatch(value)
    if tint:
        return ("tint", _resolve_colour(tokens, tint.group(1)), float(tint.group(2)) / 100)
    return _parse_hex(value)


def _flatten(rgb: tuple[int, int, int], alpha: float, surface: tuple[int, int, int]):
    return tuple(round(c * alpha + s * (1 - alpha)) for c, s in zip(rgb, surface, strict=True))


def _composite(tokens: dict[str, str], layer: str, surface: str):
    """The painted colour of `layer` over `--color-<surface>`."""
    base = _parse_hex(_surface_value(tokens, surface))
    value = _resolve_colour(tokens, layer)
    if isinstance(value[0], str):  # ("tint", rgb, alpha)
        _, rgb, alpha = value
        return _flatten(rgb, alpha, base)
    return _flatten(value, 1.0, base)


def _contrast_on_composite(tokens: dict[str, str], token: str, layer: str, surface: str) -> float:
    return _rgb_contrast(_parse_hex(tokens[token]), _composite(tokens, layer, surface))


TEXT_TOKENS = (
    "--color-text-primary",
    "--color-text-secondary",
    "--color-text-muted",
    "--color-text-faint",
)
# Neutral and brand tints used by hovered rows, selected pills and pressed
# controls. Faint 10-12 px text (unit spans, timestamps) sits inside them.
TINT_LAYERS = (
    "--color-hover-bg",
    "--color-active-bg",
    "--color-brand-active-bg",
)
TIER_TOKENS = tuple(name for name in TEXT_TOKEN_SURFACES if name.startswith("--color-tier-"))


def _text_tint_rows(light: dict[str, str], dark: dict[str, str]):
    """Text tokens on each hover/active tint over every surface, both themes."""
    passing, failing = [], []
    for theme, tokens in (("light", light), ("dark", dark)):
        for token in TEXT_TOKENS:
            for layer in TINT_LAYERS:
                for surface in SURFACES:
                    ratio = _contrast_on_composite(tokens, token, layer, surface)
                    row = (
                        f"{theme:5s} | {token:26s} | {layer:24s} "
                        f"over {surface:9s} | {ratio:5.2f}:1"
                    )
                    (passing if ratio >= AA_NORMAL else failing).append(row)
    return passing, failing


def _tier_chip_rows(light: dict[str, str], dark: dict[str, str]):
    """(new passing, new failing, old failing) for tier-tinted chips.

    `new` is what the selected chip paints now: primary text on the tier tint.
    `old` is the pairing it must not paint: the tier's own text colour on the
    same tier's tint (below AA in both themes).
    """
    new_passing: list[str] = []
    new_failing: list[str] = []
    old_failing: list[str] = []
    for theme, tokens in (("light", light), ("dark", dark)):
        for token in TIER_TOKENS:
            layer = token + "-bg"
            for surface in SURFACES:
                bg = _composite(tokens, layer, surface)
                fresh = _rgb_contrast(_parse_hex(tokens["--color-text-primary"]), bg)
                old = _rgb_contrast(_parse_hex(tokens[token]), bg)
                row = f"{theme:5s} | {token:28s} over {surface:9s} | {fresh:5.2f}:1"
                (new_passing if fresh >= AA_NORMAL else new_failing).append(row)
                if old < AA_NORMAL:
                    old_failing.append(
                        f"{theme:5s} | {token:28s} over {surface:9s} | {old:5.2f}:1"
                    )
    return new_passing, new_failing, old_failing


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


def test_text_on_hover_and_active_tints_reaches_aa() -> None:
    """Text inside a hovered row / selected pill sits on a tint, not the surface."""
    passing, failing = _text_tint_rows(*_theme_tokens())
    print("\nWCAG text contrast on composited hover/active tints\n" + "\n".join(passing + failing))
    assert not failing, (
        "Text tokens below 4.5:1 on a hover/active tint over a surface:\n"
        + "\n".join(failing)
    )


def test_gate_rejects_the_old_dark_faint_value() -> None:
    """Negative proof: the reported #8896a8 dark faint fails the new gate.

    It cleared AA on the flat panel (4.55:1) and failed on the neutral 12%
    tint used by hovered history rows (3.94:1), which is why the value moved.
    """
    light, dark = _theme_tokens()
    regressed = dict(dark)
    regressed["--color-text-faint"] = "#8896a8"
    _passing, failing = _text_tint_rows(light, regressed)
    assert any("--color-text-faint" in row for row in failing), (
        "the composite gate no longer catches the old dark faint value:\n"
        + "\n".join(failing)
    )


def test_selected_tier_chips_paint_primary_text() -> None:
    """The selected chip must paint primary text, never tier text on its tint.

    `--color-tier-warn` on its own 12% tint over the panel measures 4.25:1 in
    light; the dark danger values measure 4.46/4.27:1. Those pairs are proven
    below AA (next test), so the chip carries the tier on its tint/bar and the
    label uses `--color-text-primary`.
    """
    new_passing, new_failing, old_failing = _tier_chip_rows(*_theme_tokens())
    print("\nPrimary text on a tier tint\n" + "\n".join(new_passing + new_failing))
    assert not new_failing, (
        "Primary text on a tier tint is below 4.5:1:\n" + "\n".join(new_failing)
    )
    assert old_failing, (
        "the 12% tier-text-on-own-tint pairing is no longer below AA; "
        "remove this proof and re-check the chip rule"
    )
    print("\nOld tier text on its own tint (must fail, not used):\n" + "\n".join(old_failing))


def test_selected_chip_rules_repaint_the_label() -> None:
    """One rule owns the label paint for both selected controls."""
    owner = None
    for _context, selector, body in _style_rules(INDEX_PATH.read_text()):
        if ".tier-seg-opt.active" in selector and ".filter-seg button.active" in selector:
            owner = body
    assert owner, (
        ".tier-seg-opt.active and .filter-seg button.active must share one "
        "selected-chip paint rule in index.html"
    )
    assert re.search(r"-webkit-text-fill-color:\s*var\(--color-text-primary\)", owner), (
        "the selected chip's label must be painted with --color-text-primary"
    )
    assert re.search(r"box-shadow:\s*inset 0 -2px 0 currentColor", owner), (
        "the selected chip must still carry the tier colour on a visible bar"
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
# Generated by `npm run build:css` and gitignored. One name, used only to keep
# the build output out of the source scans below.
BUILT_CSS_NAME = "tailwind.min.css"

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


def _frontend_texts(root: Path | None = None) -> dict[str, str]:
    """Source texts under ``root`` (default: the frontend tree).

    The compiled bundle is generated output, not a source file: it embeds every
    ``--color-*`` value the build emitted and a selector for every utility class
    Tailwind found, and it exists only where ``npm run build:css`` ran (CI and a
    deployment), never in a clean checkout. Scanning it here would report the
    build output as a second token owner and each emitted ``.opacity-*`` class as
    markup usage — false positives that only appear in release mode.
    ``check_built_css.py`` and ``test_css_release.py`` validate the artifact.
    """
    base = root if root is not None else FRONTEND
    texts: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        if not path.is_file() or path.suffix not in CONSUMER_SUFFIXES:
            continue
        if path == base / BUILT_CSS_NAME:
            continue
        texts[str(path.relative_to(base))] = path.read_text(errors="replace")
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
    for selector, (reason, category) in OPACITY_ALLOWLIST.items():
        assert category in OPACITY_CATEGORIES, f"{selector}: unknown category {category!r}"
        assert reason, f"{selector}: the allowlist entry has no reason"
        if category == "disabled-control":
            assert re.search(r"\[disabled\]|\[aria-disabled", selector), (
                f"{selector}: a disabled-control exemption must select the disabled state"
            )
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


# ── Alpha text utilities are decorative-only, and request IDs reach AA ──────
# `text-<token>/<alpha>` dims live text below the AA ratio the token itself
# guarantees. Such a utility may remain only on an aria-hidden decoration (a
# middle dot or slash); request IDs and other readable strings use the full
# token and are checked against every surface they paint on.

_ALPHA_TEXT_RE = re.compile(r"\btext-[a-z][\w-]*/\d+\b")

# The markup that renders a request ID: the nearest preceding `<`/following `>`
# around `req:` gives the tag whose class names its colour token. `text-…`
# utilities that name one of the project's text tokens (never an arbitrary
# `text-[10px]` size) are the only ones measured.
_REQUEST_ID_RE = re.compile(r"req:")
_TEXT_UTILITY_RE = re.compile(r"(?<![\w-])text-(text-[a-z][\w-]*)(?:/(\d{1,3}))?(?![\w-])")


def _alpha_text_offenders(texts: dict[str, str] | None = None) -> list[str]:
    texts = texts if texts is not None else _frontend_texts()
    offenders: list[str] = []
    for source, text in texts.items():
        for match in _ALPHA_TEXT_RE.finditer(text):
            start = text.rfind("<", 0, match.start())
            end = text.find(">", match.end())
            tag = text[start:end + 1] if start >= 0 and end >= 0 else ""
            if 'aria-hidden="true"' not in tag:
                offenders.append(f"{source}: {match.group(0)} outside an aria-hidden tag")
    return offenders


def test_alpha_text_utilities_are_decorative_only() -> None:
    offenders = _alpha_text_offenders()
    assert not offenders, (
        "alpha text utilities dim readable text below AA; keep them only on "
        "aria-hidden decorations:\n" + "\n".join(offenders)
    )
    # Negative proof: the request-ID span the finding reported must be caught.
    live = {"modal.js": '<div class="text-text-muted/60 font-mono">req: x</div>'}
    assert _alpha_text_offenders(live) == [
        "modal.js: text-text-muted/60 outside an aria-hidden tag"
    ]
    decorative = {"dom.js": '<span class="text-text-faint/40" aria-hidden="true">/\u003c/span>'}
    assert _alpha_text_offenders(decorative) == []


def _request_id_text_utilities(
    texts: dict[str, str] | None = None,
) -> list[tuple[str, str, float]]:
    """(source, colour token, alpha) for the classes that style a `req:` value.

    The templates are the owner of which token a request ID paints with, so the
    gate reads the class of the tag that renders `req:` instead of restating a
    fixed token here. A utility with no alpha paints at 1.0; `text-<token>/60`
    paints at 0.60. The token name resolves through the same `@theme inline`
    map Tailwind uses, so an unmapped utility fails instead of being skipped.
    """
    texts = texts if texts is not None else _frontend_texts()
    found: list[tuple[str, str, float]] = []
    for source, text in texts.items():
        for match in _REQUEST_ID_RE.finditer(text):
            start = text.rfind("<", 0, match.start())
            end = text.find(">", match.end())
            tag = text[start:end + 1] if start >= 0 and end >= 0 else ""
            cls = re.search(r'class="([^"]*)"', tag)
            assert cls, f"{source}: the markup rendering `req:` has no class attribute"
            utilities = list(_TEXT_UTILITY_RE.finditer(cls.group(1)))
            assert utilities, (
                f"{source}: the tag rendering `req:` names no text-<token> colour; "
                f"class={cls.group(1)!r}"
            )
            for utility in utilities:
                alpha = int(utility.group(2)) / 100 if utility.group(2) else 1.0
                found.append((source, f"--color-{utility.group(1)}", alpha))
    return found


def _request_id_contrast_rows() -> tuple[list[str], list[str]]:
    """(retired 60%-alpha rows below AA, current markup rows below AA).

    Every (token, alpha) pair comes from the `req:` templates. Each is painted
    on the modal surfaces, on a 10% danger/warn tint (the degraded/error box),
    and on the chart-tooltip surface the compact copy uses. The retired 60%
    alpha is re-measured for the same token as a negative proof that the math
    discriminates; it is not itself a markup input.
    """
    light, dark = _theme_tokens()
    mapping = _inline_theme_mapping(INPUT_PATH.read_text())
    utilities = _request_id_text_utilities()
    assert utilities, "no markup renders `req:`; the request-ID gate cannot read a token"
    surfaces = (*SURFACES, "chart-tooltip-bg")
    retired_failing: list[str] = []
    current_failing: list[str] = []
    for source, token, alpha in utilities:
        assert token in mapping, (
            f"{source}: {token} has no @theme inline mapping, so the utility "
            "does not exist"
        )
        for theme, tokens in (("light", light), ("dark", dark)):
            assert token in tokens, f"{token} missing from tokens.css"
            fg = _parse_hex(tokens[token])
            for surface in surfaces:
                base = _parse_hex(_surface_value(tokens, surface))
                layers = [("surface", base)] + [
                    (layer, _flatten(_parse_hex(tokens[layer]), 0.10, base))
                    for layer in ("--color-danger-500", "--color-warn-500")
                ]
                for layer, bg in layers:
                    row = (
                        f"{theme:5s} | {source}:{token}@{alpha:g} | "
                        f"{layer} over {surface}"
                    )
                    fresh = _rgb_contrast(_flatten(fg, alpha, bg), bg)
                    retired = _rgb_contrast(_flatten(fg, 0.60, bg), bg)
                    if fresh < AA_NORMAL:
                        current_failing.append(f"{row} | {fresh:5.2f}:1")
                    if retired < AA_NORMAL:
                        retired_failing.append(f"{row} | 60% {retired:5.2f}:1")
    return retired_failing, current_failing


def test_request_id_text_reaches_aa_on_its_surfaces() -> None:
    retired_failing, current_failing = _request_id_contrast_rows()
    assert not current_failing, (
        "the request-ID colour/alpha read from the templates is below AA on a "
        "surface it paints on:\n" + "\n".join(current_failing)
    )
    assert retired_failing, (
        "the retired 60%-alpha request-ID pairing no longer fails AA; "
        "re-check the gate before removing this proof"
    )
    print("\nRetired 60%-alpha request ID (measured below AA):\n" + "\n".join(retired_failing))


def test_calendar_empty_cells_are_disabled_controls(tmp_path) -> None:
    """The dimmed calendar cell renders its day number, so its 0.35 opacity is
    the inactive-control exemption, not 'no text content'.

    The classifier and the control markup are executed, not grepped: every day
    before `minISO` or after today must produce a `cal-empty` button carrying
    the `disabled` attribute, while today and in-range days stay selectable.
    """
    rules = [
        body
        for _context, selector, body in _style_rules(INDEX_PATH.read_text())
        if selector == ".cal-day.cal-empty[disabled]"
    ]
    assert rules, "the disabled calendar cell rule must select its disabled state"
    assert OPACITY_ALLOWLIST[".cal-day.cal-empty[disabled]"][1] == "disabled-control"
    live = [
        body
        for _context, selector, body in _style_rules(INDEX_PATH.read_text())
        if selector == ".cal-day.cal-empty"
    ]
    assert not live, "a cal-empty rule without [disabled] would dim a live control"

    _run_node(tmp_path, r"""
const R = await import('./datepicker.mjs');
const today = '2026-11-30';
const min = '2026-11-01';
const cases = [
  { iso: '2026-10-31', out: true, label: 'the day before minISO' },
  { iso: min, out: false, label: 'the minISO day itself' },
  { iso: '2026-11-15', out: false, label: 'a day inside the range' },
  { iso: today, out: false, label: 'today' },
  { iso: '2026-12-01', out: true, label: 'the day after today' },
];
for (const c of cases) {
  assert.equal(R._calendarDayOutOfRange(c.iso, today, min), c.out,
    `${c.label} was classified ${c.out ? 'in' : 'out of'} range`);
  const html = R._calendarDayCellHTML(c.iso, 9, { todayISO: today, minISO: min });
  assert.equal(html.includes('cal-empty'), c.out,
    `${c.label}: cal-empty should be ${c.out ? 'present' : 'absent'}: ${html}`);
  assert.equal(html.includes(' disabled'), c.out,
    `${c.label}: disabled should be ${c.out ? 'present' : 'absent'}: ${html}`);
  assert.ok(html.includes(`data-drp-date="${c.iso}"`), `${c.label}: lost its date attribute`);
  assert.ok(html.includes('>9</button>'), `${c.label}: lost its day number`);
}
// Today is marked, and an absent minISO leaves every past day selectable.
const todayCell = R._calendarDayCellHTML(today, 30, { todayISO: today, minISO: min });
assert.ok(todayCell.includes('cal-today'), 'today lost cal-today: ' + todayCell);
assert.equal(R._calendarDayOutOfRange('1999-01-01', today, ''), false,
  'an absent minISO marked a past day out of range');
assert.equal(R._calendarDayOutOfRange('1999-01-01', today, null), false,
  'a null minISO marked a past day out of range');
// The range classes and the gridcell selection state still render together.
const sel = R._calendarDayCellHTML('2026-11-15', 15, {
  todayISO: today, minISO: min, isStart: true, isEnd: true, isInRange: true,
});
for (const cls of ['cal-range-start', 'cal-range-end', 'cal-in-range']) {
  assert.ok(sel.includes(cls), `a selected cell lost ${cls}: ${sel}`);
}
assert.ok(sel.includes('role="gridcell"'), 'a day is not a gridcell');
assert.ok(sel.includes('aria-selected="true"'), 'a selected cell lost aria-selected');
assert.ok(sel.includes('aria-label="Sunday, November 15, 2026, selected range start and end"'), sel);

// A plain mid-month day: full-date name, not selected, and one roving stop
// only for the cell the popover marks tabbable.
const mid = R._calendarDayCellHTML('2026-11-15', 15, { todayISO: today, minISO: min, tabbable: true });
assert.ok(mid.includes('role="gridcell"'), mid);
assert.ok(mid.includes('aria-selected="false"'), 'an unselected day claims selection: ' + mid);
assert.ok(mid.includes('aria-disabled="false"'), 'an enabled day claims aria-disabled: ' + mid);
assert.equal(mid.includes(' disabled'), false, 'an enabled day is disabled: ' + mid);
assert.ok(mid.includes('tabindex="0"'), 'the roving day is not the tab stop: ' + mid);
assert.ok(mid.includes('aria-label="Sunday, November 15, 2026"'), mid);
const notTabbable = R._calendarDayCellHTML('2026-11-16', 16, { todayISO: today, minISO: min });
assert.ok(notTabbable.includes('tabindex="-1"'), 'a non-roving day is a second tab stop: ' + notTabbable);
const out = R._calendarDayCellHTML('2026-12-01', 1, { todayISO: today, minISO: min });
assert.ok(out.includes('tabindex="-1"'), 'an out-of-range day is a tab stop: ' + out);
assert.ok(out.includes('aria-disabled="true"'), 'an out-of-range day is not aria-disabled: ' + out);
assert.ok(out.includes(', unavailable"'), 'an out-of-range day has no state suffix: ' + out);
console.log('calendar classifier ok');
""")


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
        # A role may consume the scale root-relatively (`1rem` = the 16 px
        # title/data size at the default root) so text zoom can grow it; that
        # is the same design value, not a drift away from the scale.
        if props == "font-size" and documented_value.endswith("px"):
            rem = float(documented_value[:-2]) / 16
            if rem == int(rem):
                found += len(re.findall(
                    rf"(?:^|[;{{])\s*font-size\s*:\s*{rem:g}rem(?![0-9.])", css))
        if found < minimum:
            failures.append(
                f'{key} = "{documented_value}": only {found} `{props}: {documented_value}` '
                f"declaration(s), need >= {minimum}"
            )

    assert not failures, "DESIGN.md scale drifted from its CSS owner:\n" + "\n".join(failures)


def test_filter_chip_removal_glyph_uses_the_contrast_checked_pair() -> None:
    """The × is text, not decoration: faint was 3.98:1 on the dark chip."""
    rule = None
    for _context, selector, body in _style_rules(INDEX_PATH.read_text()):
        if selector == ".filter-chip-x":
            rule = body
    assert rule, ".filter-chip-x rule not found in index.html"
    assert re.search(r"color\s*:\s*var\(--color-chip-text\)", rule), (
        "the chip × must paint the contrast-checked chip-text pair: " + rule
    )


def test_chart_zone_label_token_is_gone() -> None:
    """No reader: theme.chartColors had one field and CSS two declarations."""
    assert "--color-chart-zone-label" not in TOKENS_PATH.read_text(), (
        "the unread chart zone-label token came back"
    )
    assert "zoneLabel" not in (FRONTEND / "js" / "theme.js").read_text(), (
        "theme.chartColors still publishes the unread zoneLabel field"
    )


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
    and the routes bootstrap paints the bell's FOUC state and updates
    `<meta name="theme-color">` for the active theme. The static meta is the
    pre-bootstrap copy of the dark surface. Those values cannot reference CSS
    variables at parse time, so they are gated here instead of drifting
    silently from the token owner.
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
    assert (
        f'<meta name="theme-color" content="{dark["--color-surface-900"]}">'
        in html
    ), "index.html pre-bootstrap theme-color drifted from tokens.css"

    routes = (ROOT / "backend" / "routes.py").read_text(encoding="utf-8")
    theme_color = f'd?"{dark["--color-surface-900"]}":"{light["--color-surface-50"]}"'
    assert theme_color in routes, "routes bootstrap theme-color drifted from tokens.css"
    assert (
        "html.bell-fouc-on #notify-btn,html.bell-fouc-active #notify-btn"
        f"{{color:{light['--color-accent-600']}}}"
    ) in routes, "routes bell FOUC light colour drifted from tokens.css"
    assert (
        "html.dark.bell-fouc-on #notify-btn,html.dark.bell-fouc-active #notify-btn"
        f"{{color:{dark['--color-accent-400']}}}"
    ) in routes, "routes bell FOUC dark colour drifted from tokens.css"


# ── Painted-pair table ──────────────────────────────────────────────────────
# The contrast tables above measure a *text token on a surface*. These rows are
# the paint of one live control where the background is its own token or tint:
# (label, fg token, bg token, bg alpha %, surface it composites over, minimum).
# `_composite()` resolves the tint, so the measured colour is what the browser
# paints, not the flat surface behind it.
PAINTED_PAIRS: tuple[tuple[str, str, str, int | None, str, float], ...] = (
    # 39: selected calendar endpoints (and every inverted surface-on-brand pair).
    ("39 selected endpoints", "--color-selected-text", "--color-selected-bg", None, "panel-bg", AA_NORMAL),
    ("39 selected endpoints on raised", "--color-selected-text", "--color-selected-bg", None, "raised", AA_NORMAL),
    # 40: degraded-tooltip timestamp.
    ("40 tooltip timestamp", "--color-text-muted", "--color-chart-tooltip-bg", None, "panel-bg", AA_NORMAL),
    # 41: the default (all-on) provider / capability chip.
    ("41 default provider chip", "--color-text-primary", "--color-accent-500", 20, "raised", AA_NORMAL),
    ("41 default provider chip on panel", "--color-text-primary", "--color-accent-500", 20, "panel-bg", AA_NORMAL),
    # 44: the offline banner.
    ("44 offline banner", "--color-text-primary", "--color-danger-700", 20, "page", AA_NORMAL),
)


def _painted_pair_rows(light: dict[str, str], dark: dict[str, str]):
    passing, failing = [], []
    for theme, tokens in (("light", light), ("dark", dark)):
        for label, fg, bg, alpha, surface, need in PAINTED_PAIRS:
            assert fg in tokens and bg in tokens, f"{label}: token missing from tokens.css"
            base = _parse_hex(_surface_value(tokens, surface))
            layer = _parse_hex(tokens[bg])
            bg_rgb = _flatten(layer, (alpha or 100) / 100, base)
            ratio = _rgb_contrast(_parse_hex(tokens[fg]), bg_rgb)
            row = f"{theme:5s} | {label:32s} | {ratio:5.2f}:1 (need {need}:1)"
            (passing if ratio >= need else failing).append(row)
    return passing, failing


def test_painted_control_pairs_reach_their_minimum() -> None:
    passing, failing = _painted_pair_rows(*_theme_tokens())
    print("\nPainted control pairs\n" + "\n".join(passing + failing))
    assert not failing, "Painted control pairs below their minimum:\n" + "\n".join(failing)


def test_selected_pair_is_one_theme_owned_pair() -> None:
    light, dark = _theme_tokens()
    assert "--color-selected-bg" in light and "--color-selected-text" in light
    # One pair for both themes: the inverted surface does not need a second value
    # to stay AA, so a theme-specific copy would be a second owner.
    assert dark["--color-selected-bg"] == light["--color-selected-bg"]
    assert dark["--color-selected-text"] == light["--color-selected-text"]


def _calendar_selected_rules() -> dict[str, str]:
    rules: dict[str, str] = {}
    for _context, selector, body in _style_rules(INDEX_PATH.read_text()):
        if ".cal-day" in selector and ("cal-range-start" in selector or "cal-range-end" in selector):
            rules[selector] = body
    return rules


def test_calendar_endpoints_paint_the_selected_pair() -> None:
    rules = _calendar_selected_rules()
    base_sel = ".cal-day.cal-range-start, .cal-day.cal-range-end"
    assert base_sel in rules, "the calendar endpoint rule is missing"
    assert re.search(r"background:\s*var\(--color-selected-bg\)", rules[base_sel]), (
        "calendar endpoints must paint --color-selected-bg"
    )
    assert re.search(r"color:\s*var\(--color-selected-text\)", rules[base_sel]), (
        "calendar endpoints must paint --color-selected-text"
    )
    # V6: the hover and combined start/end rules are part of the contract.
    hover_sel = ".cal-day.cal-range-start:hover, .cal-day.cal-range-end:hover"
    assert hover_sel in rules, "the calendar endpoint hover rule is missing"
    assert re.search(r"background:\s*var\(--color-selected-bg\)", rules[hover_sel])
    combined = ".cal-day.cal-range-start.cal-range-end"
    assert combined in rules, "the combined start/end rule is missing"
    assert not re.search(r"(?:^|[;{])\s*(?:color|background)\s*:", rules[combined]), (
        "the combined start/end rule must inherit the selected pair, not restate it"
    )
    # No endpoint rule may fall back to the old surface-on-brand literal.
    for selector, body in rules.items():
        assert "color-panel-bg" not in body, f"{selector} still paints --color-panel-bg"
        assert not re.search(r"color:\s*(?:white|#fff\b|#ffffff\b)", body), (
            f"{selector} still names a literal white text colour"
        )


def test_no_inverted_brand_surface_names_a_literal_white() -> None:
    """Every brand-surface text pair comes from the selected pair."""
    html = INDEX_PATH.read_text()
    offenders = []
    for _context, selector, body in _style_rules(html):
        if not re.search(r"background(?:-color)?:\s*var\(--color-(?:accent|brand|selected)", body):
            continue
        if re.search(r"color:\s*(?:white|#fff\b|#ffffff\b)", body):
            offenders.append(selector)
    assert not offenders, (
        "brand surfaces paint a literal white label; use --color-selected-text: "
        + ", ".join(offenders)
    )


def test_default_provider_chip_uses_primary_text() -> None:
    rule = None
    for _context, selector, body in _style_rules(INDEX_PATH.read_text()):
        if selector == ".notif-chip.on":
            rule = body
    assert rule, ".notif-chip.on rule is missing"
    assert re.search(r"color:\s*var\(--color-text-primary\)", rule), (
        "the default (all-on) provider chip label must use --color-text-primary"
    )
    assert "--color-accent-500" in rule and "border-color" in rule, (
        "the tint and accent border must carry the selected state"
    )
    assert "--color-tier-accent" not in rule, (
        "the label still uses the 4.10:1 tier-accent-on-tint pairing"
    )


def test_offline_banner_label_is_primary_text() -> None:
    html = INDEX_PATH.read_text()
    banner = re.search(r'<div id="backend-down-banner"[^>]*>', html)
    assert banner, "the offline banner markup is missing"
    tag = banner.group(0)
    assert "text-tier-danger" not in tag, "the banner label still uses the 4.39:1 danger text class"
    # Severity stays visible through the tint and the border.
    assert "bg-danger-700/20" in tag and "border-danger-700" in tag
    rule = None
    for _context, selector, body in _style_rules(html):
        if selector == "#backend-down-banner":
            rule = body
    assert rule and re.search(r"color:\s*var\(--color-text-primary\)", rule), (
        "the banner rule must paint --color-text-primary"
    )


# ── 40: class-based opacity is the same defect as CSS opacity ────────────────
_OPACITY_UTILITY_RE = re.compile(r"(?<![\w-])opacity-(\d{1,3})(?![\w-])")


def _opacity_utility_offenders(texts: dict[str, str] | None = None) -> list[str]:
    """`opacity-<n>` utilities on foreground text outside an aria-hidden tag.

    The CSS gate in test_no_text_is_dimmed_by_opacity only reads style rules, and
    the alpha-text gate only reads `text-<token>/<n>` utilities; a Tailwind
    `opacity-60` on a span slipped through both.
    """
    texts = texts if texts is not None else _frontend_texts()
    offenders: list[str] = []
    for source, text in texts.items():
        for match in _OPACITY_UTILITY_RE.finditer(text):
            if int(match.group(1)) >= 100:
                continue
            start = text.rfind("<", 0, match.start())
            end = text.find(">", match.end())
            tag = text[start:end + 1] if start >= 0 and end >= 0 else ""
            if 'aria-hidden="true"' not in tag:
                offenders.append(f"{source}: {match.group(0)} outside an aria-hidden tag")
    return offenders


def test_opacity_utilities_are_decorative_only() -> None:
    offenders = _opacity_utility_offenders()
    assert not offenders, (
        "class-based opacity dims readable text below AA; use a muted token, and "
        "keep opacity utilities only on aria-hidden decorations:\n" + "\n".join(offenders)
    )
    # Negative proof: the pre-fix degraded-tooltip timestamp must be caught.
    assert _opacity_utility_offenders(
        {"dom.js": '<span class="opacity-60">Jun 9 3:45 PM</span><br>desc'}
    ) == ["dom.js: opacity-60 outside an aria-hidden tag"]
    assert _opacity_utility_offenders(
        {"x.js": '<span class="opacity-60" aria-hidden="true">/</span>'}
    ) == []


def test_generated_css_bundle_is_not_scanned_as_source(tmp_path: Path) -> None:
    """The release artifact embeds tokens and emitted class selectors.

    It exists only after `npm run build:css` (CI and a deployment), so a scan
    that includes it fails in release mode while passing on a clean checkout.
    This is the regression test for that release-only false positive.
    """
    (tmp_path / "tokens.css").write_text(":root{--color-probe:#ffffff;}")
    (tmp_path / "index.html").write_text('<p class="text-sm">ok</p>')
    (tmp_path / BUILT_CSS_NAME).write_text(
        ":root{--color-probe:#ffffff;}.opacity-60{opacity:.6}"
    )
    texts = _frontend_texts(tmp_path)
    assert BUILT_CSS_NAME not in texts
    assert "index.html" in texts and "tokens.css" in texts
    # The same content is an offender when it is treated as a source...
    bundle = texts | {BUILT_CSS_NAME: (tmp_path / BUILT_CSS_NAME).read_text()}
    assert _literal_colour_declarations(bundle)
    assert _opacity_utility_offenders(bundle)
    # ...and clean through the source scan.
    assert _literal_colour_declarations(texts) == []
    assert _opacity_utility_offenders(texts) == []


def test_tooltip_timestamp_paints_a_text_token() -> None:
    dom = (FRONTEND / "js" / "dom.js").read_text()
    assert 'class="opacity-60"' not in dom, "the tooltip timestamp still uses opacity-60"
    assert 'class="text-text-muted"' in dom, "the tooltip timestamp lost its muted text token"


# ── 45: one inset focus ring, >= 3:1 on every surface it is painted on ──────
_FOCUS_MIN = 3.0


def _focus_ring_rows(light: dict[str, str], dark: dict[str, str]):
    passing, failing = [], []
    tier_layers = tuple(f"--color-tier-{key}-bg" for key in ("accent", "success", "warn", "danger", "danger-dark", "teal"))
    for theme, tokens in (("light", light), ("dark", dark)):
        ring = _parse_hex(tokens["--color-focus-ring"])
        cases: list[tuple[str, tuple[int, int, int]]] = []
        for surface in SURFACES:
            cases.append((f"--color-chip-bg over {surface}", _composite(tokens, "--color-chip-bg", surface)))
            cases.append((f"--color-active-bg over {surface}", _composite(tokens, "--color-active-bg", surface)))
            cases.append((f"{surface} (transparent control)", _parse_hex(_surface_value(tokens, surface))))
            for layer in tier_layers:
                cases.append((f"{layer} over {surface}", _composite(tokens, layer, surface)))
        for label, bg in cases:
            ratio = _rgb_contrast(ring, bg)
            row = f"{theme:5s} | {label:44s} | {ratio:5.2f}:1"
            (passing if ratio >= _FOCUS_MIN else failing).append(row)
    return passing, failing


def test_focus_ring_reaches_three_to_one_on_every_control_surface() -> None:
    passing, failing = _focus_ring_rows(*_theme_tokens())
    print("\nFocus-ring contrast (>= 3:1)\n" + "\n".join(passing + failing))
    assert not failing, (
        "focus ring below 3:1 on a surface it is painted on:\n" + "\n".join(failing)
    )


def test_segmented_controls_share_one_focus_rule() -> None:
    html = INDEX_PATH.read_text()
    rule = None
    for _context, selector, body in _style_rules(html):
        if ".tier-seg-opt:focus-visible" in selector:
            rule = (selector, body)
    assert rule, "the segmented-control focus rule is missing"
    selector, body = rule
    for owner in (".filter-seg button:focus-visible", ".filter-score-tab:focus-visible"):
        assert owner in selector, f"{owner} is not covered by the one focus rule"
    assert re.search(r"outline:\s*2px solid var\(--color-focus-ring\)", body)
    assert re.search(r"outline-offset:\s*-2px", body), (
        "the scrolling segmented track clips an outside ring; keep it inset"
    )
    # No segmented control may keep a private focus rule.
    for _context, other, other_body in _style_rules(html):
        if other in (".filter-seg button:focus-visible", ".filter-score-tab:focus-visible"):
            raise AssertionError(f"{other} still declares its own focus rule: {other_body}")


# Every interactive control the notification panel renders. Static markup owns
# the close button and "Mark all read"; notifications.js owns the list items,
# empty-state CTA, toggles, provider chips, push test link and tier options;
# utils.collapsibleHTML owns the settings group headers.
_NOTIF_PANEL_CONTROLS = (
    ".notif-close-btn",
    ".notif-link-btn",
    ".notif-dropdown-item",
    ".notif-empty-cta",
    ".notif-toggle",
    ".notif-chip",
    ".acc-btn",
    ".tier-seg-opt",
)


def _selector_parts(selector: str) -> list[str]:
    """Split a selector list on top-level commas only (`:is(a, b)` stays one)."""
    parts, depth, start = [], 0, 0
    for i, char in enumerate(selector):
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(selector[start:i].strip())
            start = i + 1
    parts.append(selector[start:].strip())
    return [part for part in parts if part]


def _panel_focus_rules(control: str, html: str) -> list[tuple[tuple[str, ...], str, str]]:
    """Rules that resolve the control's :focus-visible state, in source order."""
    matches = []
    for context, selector, body in _style_rules(html):
        if ":focus-visible" not in selector:
            continue
        for part in _selector_parts(selector):
            # The segmented track keeps its shared inset rule instead of the
            # panel-wide outside ring (its overflow would clip it), and a
            # `:not(.tier-seg-opt)` exclusion is not coverage for it.
            covered = control in part and f":not({control})" not in part
            if covered or (
                control != ".tier-seg-opt"
                and "#notif-panel" in part
                and ":is(button" in part
            ):
                matches.append((context, selector, body))
                break
    return matches


def test_notification_panel_controls_share_the_focus_ring_token() -> None:
    html = INDEX_PATH.read_text()
    markup = (
        html
        + (FRONTEND / "js" / "notifications.js").read_text()
        + (FRONTEND / "js" / "utils.js").read_text()
    )
    light, dark = _theme_tokens()
    # The ring token is themed twice; every panel control paints that same
    # token, not the UA `auto` ring the live verifier measured.
    for theme, tokens in (("light", light), ("dark", dark)):
        ring = tokens.get("--color-focus-ring", "")
        assert re.fullmatch(r"#[0-9a-fA-F]{6}", ring), f"{theme} focus-ring token is not a hex colour"
        ratio = _rgb_contrast(_parse_hex(ring), _parse_hex(_surface_value(tokens, "panel-bg")))
        assert ratio >= _FOCUS_MIN, f"{theme} ring is {ratio:.2f}:1 on the panel background"
    for control in _NOTIF_PANEL_CONTROLS:
        assert control in markup, f"{control} is missing from the notification panel markup"
        rules = _panel_focus_rules(control, html)
        assert rules, f"{control} has no :focus-visible rule and falls back to the UA auto ring"
        context, _selector, body = rules[-1]
        assert context == (), f"{control} only has a conditional focus rule: {context}"
        assert re.search(r"outline:\s*2px solid var\(--color-focus-ring\)", body), (
            f"{control} does not paint the shared ring token: {body}"
        )
        offset = re.search(r"outline-offset:\s*(-?\d+)px", body)
        assert offset and abs(int(offset.group(1))) >= 2, (
            f"{control} has no 2 px focus offset: {body}"
        )
        assert "auto" not in body, f"{control} still uses the UA auto outline: {body}"


# ── 46: the DESIGN.md prose is documentation of the token owner ─────────────
_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b")


def _unmatched_prose_hexes(text: str) -> list[str]:
    """Hex literals in the DESIGN.md prose that no token or frontmatter owns."""
    block = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert block, "DESIGN.md must start with YAML frontmatter"
    prose = text[block.end():]
    light, dark = _theme_tokens()
    known = {
        value.strip().lower()
        for value in list(light.values()) + list(dark.values())
        if _HEX_RE.fullmatch(value.strip())
    }
    frontmatter = yaml.safe_load(block.group(1))
    known |= {str(value).strip().lower() for value in frontmatter["colors"].values()}
    return sorted({h.lower() for h in _HEX_RE.findall(prose)} - known)


def test_design_prose_hexes_are_current_token_values() -> None:
    text = DESIGN_PATH.read_text()
    unmatched = _unmatched_prose_hexes(text)
    assert not unmatched, (
        "DESIGN.md prose documents hex values no token (or frontmatter) owns: "
        + ", ".join(unmatched)
    )
    # Negative proof: the retired dark faint is rejected by the same gate. Only
    # the prose occurrence changes; the frontmatter keeps documenting #93a2b5.
    stale = text.replace("`#93a2b5` dark", "`#8896a8` dark")
    assert _unmatched_prose_hexes(stale) == ["#8896a8"]


# ── A6-08: an infinite animation may not dim foreground text ────────────────
# `test_no_text_is_dimmed_by_opacity` reads declarations, so a keyframe that
# walked opacity down to 0.6 was invisible to it. The trend arrow looped that
# animation forever at 11 px (2.46-3.12:1 in light).

_INDICATOR_INFINITE = {
    # Non-text indicators: a 10 px dot and an empty skeleton surface. The
    # skeleton has no text until it is replaced by the real card.
    ".ws-dot-pulse",
    ".ws-dot-connecting",
    ".skeleton-card",
}


def _keyframe_blocks(css: str) -> dict[str, str]:
    css = _strip_comments(css)
    blocks: dict[str, str] = {}
    for match in re.finditer(r"@keyframes\s+([\w-]+)\s*\{", css):
        depth, index = 1, match.end()
        while index < len(css) and depth:
            if css[index] == "{":
                depth += 1
            elif css[index] == "}":
                depth -= 1
            index += 1
        blocks[match.group(1)] = css[match.end(): index - 1]
    return blocks


def _infinite_animation_rows(css: str):
    for _context, selector, body in _style_rules(css):
        if "infinite" not in body:
            continue
        name = re.search(r"animation-name\s*:\s*([\w-]+)", body)
        if not name:
            name = re.search(r"animation\s*:\s*([\w-]+)", body)
        if not name or name.group(1) in ("none", "initial", "inherit"):
            continue
        yield selector, name.group(1)


def test_no_infinite_animation_dims_foreground_text() -> None:
    html = INDEX_PATH.read_text()
    keyframes = _keyframe_blocks(html)
    offenders = []
    for selector, name in _infinite_animation_rows(html):
        block = keyframes.get(name, "")
        if not re.search(r"opacity\s*:\s*0?\.\d+", block):
            continue
        if selector in _INDICATOR_INFINITE:
            continue
        offenders.append(f"{selector} -> {name}")
    assert not offenders, (
        "an infinite animation dims foreground text: " + ", ".join(offenders)
    )

    # The retired rule and its keyframe must not come back in any spelling.
    assert "trend-breathe" not in html, "the trend opacity loop is back"
    trend_rules = [body for _c, sel, body in _style_rules(html) if sel == ".score-trend"]
    assert trend_rules, "the .score-trend rule is missing"
    assert not any("animation" in body for body in trend_rules), (
        ".score-trend animates again: " + " | ".join(trend_rules)
    )


# ── A6-09: the switch paints one 3:1 pair in both themes ────────────────────

def test_theme_independent_tokens_have_one_declaration() -> None:
    """A dark copy of a theme-independent token is a second owner.

    The meter track and the toggle pair are identical in both themes by
    design; declaring them again under `.dark` let a mutated dark copy drift
    while every merged-token contrast test still passed.
    """
    tokens = TOKENS_PATH.read_text(encoding="utf-8")
    html = INDEX_PATH.read_text(encoding="utf-8")
    input_css = (ROOT / "frontend" / "input.css").read_text(encoding="utf-8")
    for token in (
        "--color-meter-track",
        "--color-toggle-track",
        "--color-toggle-on",
    ):
        declaration = f"{token}:"
        assert tokens.count(declaration) == 1, f"{token} has a second owner"
        assert declaration not in html and declaration not in input_css


def test_design_gallery_typography_metadata_matches_the_roles() -> None:
    """Gallery metadata must not restate the retired type hierarchy."""
    data = json.loads(
        (ROOT / ".impeccable" / "design.json").read_text(encoding="utf-8"))
    meta = data["extensions"]["typographyMeta"]
    title = meta["title"]["purpose"]
    assert "16 px" in title and "Card model name" in title
    assert "Card and modal" not in title, (
        "the modal name is Headline (18 px), not Title (16 px)"
    )
    headline = meta["headline"]["purpose"]
    assert "modal model name" in headline and "18px" in headline
    body = meta["body"]["purpose"].lower()
    assert "settings labels" not in body and "history" not in body
    assert "10px" in meta["label"]["purpose"]


def test_toggle_states_clear_three_to_one_in_both_themes() -> None:
    light, dark = _theme_tokens()
    for token in ("--color-toggle-track", "--color-toggle-on"):
        assert token in light and token in dark, f"{token} is not declared in tokens.css"
    # One owner for the on colour: no theme-specific component override.
    assert light["--color-toggle-on"] == dark["--color-toggle-on"], (
        ".notif-toggle.on needs one theme-independent value"
    )
    assert light["--color-toggle-track"] == dark["--color-toggle-track"], (
        ".notif-toggle track needs one theme-independent value"
    )
    html = INDEX_PATH.read_text()
    assert not re.search(r"\.dark\s+\.notif-toggle\.on", html), (
        "the dark on-colour is a second owner again; move it into tokens.css"
    )
    offenders = []
    for theme, tokens in (("light", light), ("dark", dark)):
        panel = _parse_hex(_surface_value(tokens, "panel-bg"))
        track = _parse_hex(tokens["--color-toggle-track"])
        on = _parse_hex(tokens["--color-toggle-on"])
        knob = _parse_hex("#ffffff")
        for label, fg, bg in (
            ("track vs panel", track, panel),
            ("on vs panel", on, panel),
            ("knob vs off track", knob, track),
            ("knob vs on track", knob, on),
        ):
            ratio = _rgb_contrast(fg, bg)
            row = f"{theme:5s} | {label:18s} | {ratio:5.2f}:1"
            if ratio < 3.0:
                offenders.append(row)
    assert not offenders, "switch pairs below 3:1:\n" + "\n".join(offenders)


# ── A6-13: the compact day size must follow the base rule ───────────────────

def test_mobile_calendar_rule_follows_the_base_rule() -> None:
    html = INDEX_PATH.read_text()
    base = re.search(r"^  \.cal-day \{", html, re.M)
    mobile = re.search(
        r"@media\s*\(max-width:\s*639px\)\s*\{[^}]*?\.cal-day\s*\{\s*width:\s*38px",
        html,
        re.S,
    )
    assert base, "the base .cal-day rule is missing"
    assert mobile, "the compact .cal-day 38px rule is missing"
    assert mobile.start() > base.start(), (
        "the compact .cal-day rule sits before the base rule and loses the cascade"
    )


# ── Round 10 R4-2: reduced motion must win the cascade for every animation ──

def test_reduced_motion_overrides_every_animated_selector() -> None:
    """A reduce block declared before a base animation loses at equal specificity.

    Generalized past the date popover and range pill: every selector that
    declares an animation outside a reduce block must have a later reduce rule
    naming that same selector with `animation: none`.
    """
    html = INDEX_PATH.read_text()
    rules = list(_style_rules(html))

    def tokens(selector: str) -> list[str]:
        return [t.strip() for t in selector.split(",") if t.strip()]

    reduce_rules = [
        i for i, (context, _selector, _body) in enumerate(rules)
        if any("prefers-reduced-motion" in c for c in context)
    ]
    missing: list[str] = []
    for i, (context, selector, body) in enumerate(rules):
        if "animation:" not in body or "animation: none" in body:
            continue
        if any("prefers-reduced-motion" in c for c in context):
            continue
        for token in tokens(selector):
            covered = any(
                j > i
                and "animation: none" in rules[j][2]
                and token in tokens(rules[j][1])
                for j in reduce_rules
            )
            if not covered:
                missing.append(token)
    assert not missing, "reduce block precedes the base animation: " + ", ".join(sorted(set(missing)))

    # The compact popover is its own base rule; the reduce override follows it.
    compact = [
        i for i, (context, selector, body) in enumerate(rules)
        if ".date-range-popover" in tokens(selector)
        and any("max-width: 639px" in c for c in context)
        and "animation:" in body
    ]
    assert compact, "the compact date-popover animation rule is missing"
    override = [
        i for i, (context, selector, _body) in enumerate(rules)
        if ".date-range-popover" in tokens(selector)
        and any("prefers-reduced-motion" in c for c in context)
    ]
    assert override and min(override) > max(compact), (
        "the compact date-popover animation is not followed by the reduce override"
    )

    # The testing ring's card variant is (0,2,1) and re-declares the gradient
    # after the generic (0,1,1) rule, so the reduce block must restate the
    # card selector too. `animation: none` alone leaves a frozen conic wedge;
    # the design promises a solid aqua outline.
    card_base = [
        i for i, (context, selector, _body) in enumerate(rules)
        if '[id^="card-"].testing-pulse::after' in tokens(selector)
        and not any("prefers-reduced-motion" in c for c in context)
    ]
    card_reduce = [
        i for i, (context, selector, body) in enumerate(rules)
        if '[id^="card-"].testing-pulse::after' in tokens(selector)
        and any("prefers-reduced-motion" in c for c in context)
        and "background: var(--color-status-testing)" in body
    ]
    assert card_base, "the card testing-ring variant disappeared"
    assert card_reduce and min(card_reduce) > max(card_base), (
        "the reduced-motion block does not restate the more specific card ring "
        "selector with the solid status token"
    )


def test_reduced_motion_overrides_history_chevron_transitions() -> None:
    """S5-7: a reduce block before the base transition loses at equal specificity.

    The history day controls declare ``transition: transform`` after the first
    reduce block, so their computed duration stayed 0.15 s under
    ``prefers-reduced-motion: reduce``. Every transition-bearing history
    selector must have a later reduce rule naming it, and the row chevron's
    Tailwind ``transition-transform`` utility needs the same override even
    though its base declaration is in the markup.
    """
    html = INDEX_PATH.read_text()
    rules = list(_style_rules(html))

    def tokens(selector: str) -> list[str]:
        return [t.strip() for t in selector.split(",") if t.strip()]

    reduce_rules = [
        i for i, (context, _selector, _body) in enumerate(rules)
        if any("prefers-reduced-motion" in c for c in context)
    ]
    history_tokens = (".hist-day .day-chevron", ".day-sep-acc .day-chevron")
    missing: list[str] = []
    for i, (context, selector, body) in enumerate(rules):
        if "transition:" not in body or any("prefers-reduced-motion" in c for c in context):
            continue
        for token in tokens(selector):
            if token not in history_tokens:
                continue
            covered = any(
                j > i
                and "transition: none" in rules[j][2]
                and token in tokens(rules[j][1])
                for j in reduce_rules
            )
            if not covered:
                missing.append(token)
    assert not missing, (
        "a history chevron transition follows its reduce block: "
        + ", ".join(sorted(set(missing)))
    )
    assert any(
        "#history-accordion [data-acc-toggle] svg" in tokens(rules[j][1])
        and "transition: none" in rules[j][2]
        for j in reduce_rules
    ), "the row chevron's utility transition has no later reduce override"


# ── Round 10 R4-3: one direct focus-visible rule per control family ─────────

_REQUIRED_FOCUS_SELECTORS = (
    ".card-open",
    ".cal-day",
    ".cal-nav",
    ".help-tab",
    ".help-close-btn",
    ".help-tab-content",
    ".acc-btn",
    "#modal-close",
    ".provider-link",
    ".header-home-link",
    ".skip-link",
    "[data-sort]",
    ".chart-view-pill",
    ".provider-toggle",
    ".provider-toggle-all",
    ".hist-sort-btn",
    ".hist-day-inner",
    ".notif-toggle",
    ".notif-close-btn",
    ".notif-dropdown-item",
    ".tier-seg-opt",
    "#filter-bar button",
    ".filter-status-opts button",
    ".filter-specs-btn",
    ".filter-clear",
    ".filter-chip",
    ".filter-score-tab",
    ".filter-seg button",
)


def test_every_control_family_has_a_direct_focus_visible_rule() -> None:
    """Coverage must not be incidental to a tooltip attribute or a panel."""

    def tokens(selector: str) -> list[str]:
        return [t.strip() for t in selector.split(",") if t.strip()]

    rules = list(_style_rules(INDEX_PATH.read_text()))
    missing: list[str] = []
    for selector in _REQUIRED_FOCUS_SELECTORS:
        wanted = f"{selector}:focus-visible"
        bodies = [body for _context, sel, body in rules if wanted in tokens(sel)]
        if not bodies:
            missing.append(selector)
            continue
        if not any(re.search(r"outline:\s*2px solid var\(--color-focus-ring\)", b) for b in bodies):
            missing.append(f"{selector} (no token outline)")
            continue
        offsets = [
            int(m) for body in bodies
            for m in re.findall(r"outline-offset:\s*(-?\d+)px", body)
        ]
        if not offsets or all(offset == 0 for offset in offsets):
            missing.append(f"{selector} (no non-zero offset)")
    assert not missing, "controls without a direct 2 px focus ring: " + ", ".join(missing)

    # The search input is an input, not a button: it owns a token box-shadow
    # ring instead of the outline rule, and that ring must stay token-based.
    search = [body for _context, sel, body in rules if ".filter-search:focus" in tokens(sel)]
    assert search and any("box-shadow:" in b and "var(--color-focus-ring)" in b for b in search), (
        "the filter search input lost its token focus ring"
    )


# ── Round 11: chart typography/alternatives and color-only signals ───────────
# The audit measured Helvetica on every canvas, 1x backing stores on retina,
# axis text painted in the series hue (3.32-3.74:1), and a canvas named "TPS
# tier bands" on a chart that plots two series. These contracts keep the
# fixes at their owners instead of letting a later chart edit reintroduce them.

JS_DIR = FRONTEND / "js"


def _js(name: str) -> str:
    return (JS_DIR / name).read_text(encoding="utf-8")


def test_chart_axis_text_uses_the_text_safe_palette() -> None:
    helpers = _js("chart-helpers.js")
    assert "isConsistency ? cc.labelTails" in helpers and "isHealth ? cc.labelBatching" in helpers
    assert "isScores ? cc.scoreS" in helpers and ": cc.labelTps" in helpers
    assert "isConsistency ? cc.labelBatching : cc.labelTtft" in helpers
    palette = _js("chart-palette.js")
    for role in ("labelTps", "labelTtft", "labelTails", "labelBatching"):
        assert f"'{role}'" in palette, f"theme repaint lost the {role} axis role"
    theme = _js("theme.js")
    for token in ("--chart-label-cc-tps", "--chart-label-cc-ttft",
                  "--chart-label-cc-tails", "--chart-label-cc-batching"):
        assert token in theme, f"theme snapshot does not read {token}"
    # The text-safe tokens themselves are already contrast-gated above, so the
    # axis cannot regress to the series hue without this failing first.
    assert "cc.tps" not in helpers.split("const leftColor", 1)[1].split("const rightColor", 1)[0]


def test_chart_defaults_follow_the_page_typography_and_theme() -> None:
    chart = _js("chart.js")
    assert "getComputedStyle(body).fontFamily" in chart
    assert "Chart.defaults.font.family = family" in chart
    assert "Chart.defaults.color = tick" in chart
    assert "document.fonts.ready" in chart, "the webfont swap must re-apply canvas defaults"
    assert "_applyChartDefaults();" in chart


def test_charts_render_at_the_device_pixel_ratio() -> None:
    helpers = _js("chart-helpers.js")
    assert "devicePixelRatio: 1" not in helpers, (
        "an explicit 1x ratio blurs every canvas on retina; let Chart.js use window.devicePixelRatio"
    )


def test_chart_canvas_has_a_data_bearing_alternative() -> None:
    chart = _js("chart.js")
    helpers = _js("chart-helpers.js")
    plugins = _js("chart-plugins.js")
    assert "export function chartAriaLabel" in helpers
    assert "canvas.setAttribute('role', 'img')" in chart
    assert "chartAriaLabel(buckets, view, full)" in chart
    assert "setAttribute('aria-label', zoneLabel)" not in plugins, (
        "the card-zone plugin must not name modal canvases"
    )
    assert "'TPS tier bands'" not in plugins


def test_tier_severity_has_a_non_color_cue() -> None:
    fmt = _js("format.js")
    assert "export function tierWord" in fmt
    assert "const steps = tierCount()" in fmt
    assert 'class="tier-meter"' in fmt
    assert "aria-label=\"${esc(label)} ${esc(plainText(valueHTML))}" in fmt
    chevron = [body for _c, sel, body in _style_rules(INDEX_PATH.read_text()) if ".tier-meter i.on" in sel]
    assert chevron and "background: currentColor" in chevron[0], (
        "the filled meter step must inherit the value color"
    )


def test_no_raw_hex_palette_outside_the_documented_seed() -> None:
    """tokens.css owns colours; the one JS exception is the chart seed.

    `state.js::CC` is overwritten from `--chart-cc-*` before the first chart and
    on every theme switch, so it is a bootstrap fallback, not a second palette.
    """
    allowed = re.compile(r"^export const CC = \{[^}]*\};$", re.M)
    offenders = []
    for path in sorted(JS_DIR.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        if path.name == "state.js":
            text = allowed.sub("", text)
        offenders += [f"{path.name}: {m}" for m in re.findall(r"#[0-9a-fA-F]{6}\b", text)]
    assert not offenders, "a raw colour literal leaked back into JS: " + ", ".join(offenders)


def test_the_retired_base_colour_survives_only_as_a_stale_bundle_guard() -> None:
    """A pre-rename bundle still paints `.text-base` with `--color-base`.

    The token was retired with the collision fix, so without an alias that
    stale rule resolves to the bundle's own page colour and every metric value
    disappears (measured 1.05:1 light, 1.10:1 dark). The guard must stay
    outside `@theme` so no colour utility is generated, resolve to a text token
    in both scopes, and remain the only consumer spelling in the tree.
    """
    tokens = TOKENS_PATH.read_text(encoding="utf-8")
    input_css = INPUT_PATH.read_text(encoding="utf-8")
    assert "--color-base" not in input_css, (
        "the retired token must not be mapped into @theme; that regenerates the "
        "`.text-base` colour utility the rename removed"
    )
    light_tokens, dark_tokens = _theme_tokens()
    assert light_tokens.get("--color-base") == "var(--color-text-primary)", (
        "the light stale-bundle guard must resolve --color-base to the primary text colour"
    )
    assert dark_tokens.get("--color-base") == "var(--color-text-primary)", (
        "the dark stale-bundle guard must repeat the alias: the stale bundle's own "
        "`.dark` declaration would otherwise win over this file's `:root`"
    )
    assert len(re.findall(r"--color-base\s*:", tokens)) == 2, (
        "the retired token may be declared exactly once per theme, as the guard"
    )
    for path in (INDEX_PATH, *sorted(JS_DIR.glob("*.js"))):
        assert "--color-base" not in path.read_text(encoding="utf-8"), (
            f"{path.name} still consumes the retired token; nothing may paint with it"
        )


# ── Round 14: meter contrast, tier separation, specimen and role scale ──────

def _rule_body(css: str, selector: str, media: str | None = None,
               required: str | None = None) -> str:
    """The first declaration body whose selector list contains ``selector``.

    ``media`` selects a grouping at-rule by substring (``max-width: 639px``);
    ``None`` means the ungrouped base rule. Selector lists are split on commas
    so ``.help-header h2, .notif-panel-title`` answers for either member.
    """
    for context, prelude, body in _style_rules(css):
        names = [name.strip() for name in prelude.split(",")]
        if selector not in names:
            continue
        joined = " ".join(context)
        if media is None and joined:
            continue
        if media is not None and media not in joined:
            continue
        if required is not None and not re.search(rf"(?<![\w-]){required}\s*:", body):
            continue
        return body
    raise AssertionError(f"no `{selector}` rule" + (f" in @media {media}" if media else ""))


def test_tier_meter_track_reaches_three_to_one() -> None:
    """The unfilled meter step is a 1.4.11 graphic, not a decorative hairline.

    Pre-fix it used ``--color-border-default``: 1.26:1 on raised in both themes,
    so four of the five severity steps disappeared against the card and the
    scale read as one filled bar.
    """
    light, dark = _theme_tokens()
    rows = []
    for theme, tokens in (("light", light), ("dark", dark)):
        track = tokens.get("--color-meter-track")
        assert track, f"{theme}: --color-meter-track is not declared"
        raised = _parse_hex(_surface_value(tokens, "raised"))
        painted = _composite(tokens, "--color-meter-track", "raised")
        ratio = _rgb_contrast(painted, raised)
        rows.append(f"{theme:5s} | {track} on raised | {ratio:.2f}:1")
        assert ratio >= 3.0, (
            f"{theme} meter track is {ratio:.2f}:1 on raised; WCAG 1.4.11 needs 3:1"
        )
    rule = _rule_body(INDEX_PATH.read_text(), ".tier-meter i")
    assert "background: var(--color-meter-track)" in rule, (
        "the unfilled meter step must paint the 3:1 track token, not a border hairline"
    )
    print("\nTier meter track contrast\n" + "\n".join(rows))


def test_design_gallery_metric_tile_contrast() -> None:
    """The gallery specimen is documentation, but it must be readable.

    ``.impeccable/design.json`` shipped a dark tile with light-theme text:
    #0f172a on #141c2b measured 1.05:1. No shipped surface uses these classes;
    the specimen is corrected here and gated so a future edit cannot reintroduce
    an unreadable example.
    """
    gallery = ROOT / ".impeccable" / "design.json"
    data = json.loads(gallery.read_text(encoding="utf-8"))
    component = next(c for c in data["components"] if c.get("name") == "Metric tile")
    css = component["css"]

    def colour(selector: str, prop: str) -> str:
        body = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
        assert body, f"specimen has no {selector} rule"
        value = re.search(rf"{prop}\s*:\s*(#[0-9a-fA-F]{{6}})", body.group(1))
        assert value, f"{selector} has no literal {prop}"
        return value.group(1)

    background = colour(".ds-tile", "background")
    pairs = {
        ".ds-tile-label": colour(".ds-tile-label", "color"),
        ".ds-tile-value": colour(".ds-tile-value", "color"),
        ".ds-unit": colour(".ds-unit", "color"),
    }
    failures = []
    for selector, fg in pairs.items():
        ratio = contrast_ratio(fg, background)
        if ratio < AA_NORMAL:
            failures.append(f"{selector}: {fg} on {background} = {ratio:.2f}:1")
    assert not failures, (
        "the design gallery's metric tile is unreadable (4.5:1 needed):\n"
        + "\n".join(failures)
    )


# ── CIEDE2000 (Sharma et al. 2005), for perceptual separation ───────────────

def _srgb_to_lab(value: str) -> tuple[float, float, float]:
    r, g, b = (channel / 255 for channel in _parse_hex(value))

    def linear(channel: float) -> float:
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(channel) for channel in (r, g, b))
    x = (0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / 0.95047
    y = 0.2126729 * r + 0.7151522 * g + 0.0721750 * b
    z = (0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / 1.08883

    def pivot(t: float) -> float:
        return t ** (1 / 3) if t > 216 / 24389 else (841 / 108) * t + 4 / 29

    fx, fy, fz = pivot(x), pivot(y), pivot(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def ciede2000(first: str, second: str) -> float:
    l1, a1, b1 = _srgb_to_lab(first)
    l2, a2, b2 = _srgb_to_lab(second)
    c1, c2 = math.hypot(a1, b1), math.hypot(a2, b2)
    c_bar = (c1 + c2) / 2
    g = 0.5 * (1 - math.sqrt(c_bar**7 / (c_bar**7 + 25**7)))
    a1p, a2p = (1 + g) * a1, (1 + g) * a2
    c1p, c2p = math.hypot(a1p, b1), math.hypot(a2p, b2)

    def hue(a: float, b: float) -> float:
        return math.degrees(math.atan2(b, a)) % 360 if (a or b) else 0.0

    h1p, h2p = hue(a1p, b1), hue(a2p, b2)
    dlp = l2 - l1
    dcp = c2p - c1p
    if c1p * c2p == 0:
        dhp = 0.0
    elif abs(h2p - h1p) <= 180:
        dhp = h2p - h1p
    elif h2p > h1p:
        dhp = h2p - h1p - 360
    else:
        dhp = h2p - h1p + 360
    dhp = 2 * math.sqrt(c1p * c2p) * math.sin(math.radians(dhp / 2))
    lbarp, cbarp = (l1 + l2) / 2, (c1p + c2p) / 2
    if c1p * c2p == 0:
        hbarp = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        hbarp = (h1p + h2p) / 2
    elif h1p + h2p < 360:
        hbarp = (h1p + h2p + 360) / 2
    else:
        hbarp = (h1p + h2p - 360) / 2
    t = (1
         - 0.17 * math.cos(math.radians(hbarp - 30))
         + 0.24 * math.cos(math.radians(2 * hbarp))
         + 0.32 * math.cos(math.radians(3 * hbarp + 6))
         - 0.20 * math.cos(math.radians(4 * hbarp - 63)))
    dtheta = 30 * math.exp(-(((hbarp - 275) / 25) ** 2))
    rc = 2 * math.sqrt(cbarp**7 / (cbarp**7 + 25**7))
    sl = 1 + 0.015 * (lbarp - 50) ** 2 / math.sqrt(20 + (lbarp - 50) ** 2)
    sc, sh = 1 + 0.045 * cbarp, 1 + 0.015 * cbarp * t
    rt = -math.sin(math.radians(2 * dtheta)) * rc
    return math.sqrt(
        (dlp / sl) ** 2 + (dcp / sc) ** 2 + (dhp / sh) ** 2
        + rt * (dcp / sc) * (dhp / sh)
    )


def test_dark_tier_bad_and_critical_are_perceptually_distinct() -> None:
    """Bad and Critical must differ by more than position in dark mode.

    Pre-fix ``--color-tier-danger`` #f87171 and ``--color-tier-danger-dark``
    #ff6b6b measured ΔE00 1.64 with this suite's CIEDE2000 implementation. At 11 px the two tier words were effectively
    the same colour, so the fifth step existed only as a position in a row.
    """
    _light, dark = _theme_tokens()
    bad = dark["--color-tier-danger"]
    critical = dark["--color-tier-danger-dark"]
    delta = ciede2000(bad, critical)
    # The shipped pair measures 4.36; the floor below it still catches a
    # change that would undo the round-14 separation (the pre-fix pair was
    # 1.64), while leaving room for the implementation's float noise.
    assert delta >= 4.3, (
        f"dark Bad {bad} and Critical {critical} are only ΔE00 {delta:.2f} apart"
    )
    # The non-colour cues stay: the five-step meter, the Critical underline,
    # and the tier word are owned elsewhere (test_tier_severity_has_a_non_color_cue).
    print(f"\nDark tier separation: {bad} vs {critical} = ΔE00 {delta:.2f}")


def test_chart_seed_is_the_dark_token_palette() -> None:
    """The pre-theme CC seed must not drift from the token owner.

    ``CC`` exists for a canvas painted before ``theme.js`` reads the CSS
    variables. Documenting it as a fallback is not enough: the exemption in
    the literal scan would let the eight seed colours drift from
    ``tokens.css`` silently. Pin the copy to the dark palette so the one-owner
    rule has a failing gate.
    """
    _light, dark = _theme_tokens()
    source = (ROOT / "frontend" / "js" / "state.js").read_text(encoding="utf-8")
    line = next(
        row for row in source.splitlines()
        if row.startswith("export const CC = {")
    )
    seed = dict(re.findall(r"(\w+): '(#[0-9a-fA-F]{6})'", line))
    assert len(seed) == 8, f"the CC seed changed shape: {seed}"
    for field, value in seed.items():
        token = f"--chart-cc-{field}"
        assert token in dark, f"CC field {field} has no {token} token"
        assert value.lower() == dark[token].lower(), (
            f"CC.{field} is {value} but {token} is {dark[token]}")



# Tailwind v4's documented default type utilities used by the shipped markup.
# These are framework values, not app tokens; the app reuses the utilities and
# the table below pins which surface reads which one. `text-xs` leads at 16 px
# (`--text-xs--line-height: calc(1 / .75)` = 1.333 x 12 px in the compiled
# bundle), not the 18 px a hand-written 1.5 would give; `test_css_release.py`
# reads the artifact and fails when this projection drifts.
_TW_TEXT = {
    "text-sm": (14, 20),
    "text-xs": (12, 16),
    "text-base": (16, 24),
    "text-lg": (18, 28),
}
_TW_WEIGHT = {"font-normal": 400, "font-semibold": 600, "font-medium": 500, "font-bold": 700}


def _type_triplet(body: str, default_size: int | None = None) -> tuple[float, int, float]:
    declarations = {name: value.strip() for name, value in PROPERTY_RE.findall(body)}
    if "font-size" in declarations:
        raw = declarations["font-size"]
        assert raw.endswith("px"), f"expected px size, got {raw!r}"
        size = float(raw[:-2])
    else:
        assert default_size is not None, "no font-size and no inherited size supplied"
        size = float(default_size)
    weight = int(declarations.get("font-weight", "400"))
    leading = declarations.get("line-height", "1.5")
    line_height = size * float(leading) if not leading.endswith("px") else float(leading[:-2])
    return size, weight, line_height


def _surface_triplet(selector: str, media: str | None = None) -> tuple[float, int, float]:
    # `.tier-seg-opt` and `.filter-specs-btn` also appear in the shared
    # touch-action list, so select the rule that actually declares the type.
    # A compact rule usually overrides only the size, so merge base + override
    # the way the cascade does rather than inventing the inherited weight.
    css = INDEX_PATH.read_text()
    bodies = []
    if media is not None:
        bodies.append(_rule_body(css, selector, None, "font-size"))
    bodies.append(_rule_body(css, selector, media, "font-size"))
    return _type_triplet(";".join(bodies))


def test_design_mono_leading_matches_the_shipped_sixteen_px_line_box() -> None:
    """The mono role's 1.333 leading is 16 px at its 12 px size, not 1.5/18.

    The docs writer changed the frontmatter from 1.5 to 1.333 and the prose to
    "16 px line box"; both copies must agree with the compiled `text-xs`
    utility (`.75rem` size, `calc(1 / .75)` leading), which is what the model-id
    line actually ships. A drift back to 1.5 makes the documented role 18 px
    while the page renders 16 px.
    """
    mono = _design_frontmatter()["typography"]["mono"]
    assert mono["fontSize"] == "12px", mono
    assert mono["lineHeight"] == 1.333, mono
    line_box = 12 * float(mono["lineHeight"])
    assert abs(line_box - 16) <= 0.01, (
        f"12 px x {mono['lineHeight']} is {line_box} px, not the documented 16 px line box"
    )
    text = DESIGN_PATH.read_text(encoding="utf-8")
    assert "**Mono** (400, 12 px, 16 px line box / 1.333)" in text, (
        "the Mono bullet no longer names the shipped 16 px / 1.333 role"
    )
    assert "| Model id line | Mono | 12 / 400 / 16 |" in text, (
        "the shipped role table disagrees with the Mono leading"
    )
    bundle = FRONTEND / "tailwind.min.css"
    if bundle.exists():
        css = bundle.read_text(encoding="utf-8")
        assert re.search(r"--text-xs:\s*\.75rem", css), (
            "the built bundle no longer ships the 12 px text-xs size"
        )
        assert re.search(r"--text-xs--line-height:\s*calc\(1\s*/\s*\.75\)", css), (
            "the built bundle no longer ships the 1.333 text-xs leading"
        )


def test_design_dialog_cap_names_the_rem_owner_and_default_root_pixels() -> None:
    """S5-4: DESIGN.md said 896 px for a `max-w-4xl`/56 rem panel.

    Measured 896/1120/1344/1792 px at roots 16/20/24/32. The rem cap is the
    deliberate owner for text zoom; the prose must name 56 rem and treat 896 px
    as the default-root measurement, never as a pixel cap the CSS should use.
    """
    text = DESIGN_PATH.read_text(encoding="utf-8")
    assert (
        "The detail dialog is capped at 56 rem (896 px at the default 16 px root)"
        in text
    ), "DESIGN.md still describes the dialog cap as a pixel width"
    assert "The rem cap is intentional for text zoom" in text, (
        "DESIGN.md does not state that the rem cap is deliberate"
    )
    assert "capped at 896 px and" not in text, (
        "the stale 896 px cap sentence survived the correction"
    )
    index = INDEX_PATH.read_text(encoding="utf-8")
    assert re.search(
        r'<div id="modal-decor" class="[^"]*\bmax-w-4xl\b', index
    ), "the modal decor no longer uses the 56 rem max-w-4xl owner"
    bundle = FRONTEND / "tailwind.min.css"
    if bundle.exists():
        assert re.search(r"--container-4xl:\s*56rem", bundle.read_text(encoding="utf-8")), (
            "the built bundle no longer resolves max-w-4xl to 56 rem"
        )


def test_type_scale_role_surfaces() -> None:
    """The shipped dense role scale is documented, not accidental.

    Pre-fix DESIGN.md called settings descriptions Body (14/400) and controls
    600/13; the shipped surfaces are 11/400 and 11-13/500. Each surface below
    is read from its CSS owner (or the utility classes on its markup) and
    compared with the documented triplet, so a future type drift fails here
    instead of silently changing the page's hierarchy.
    """
    dom = (JS_DIR / "dom.js").read_text(encoding="utf-8")

    # Utility-driven surfaces: resolve the classes the markup actually carries.
    provider_classes = re.search(r"providerName\(provider, url, '([^']+)'", dom)
    assert provider_classes, "provider heading no longer names its utility classes"
    provider_tokens = provider_classes.group(1).split()
    provider_size, provider_leading = _TW_TEXT[
        next(token for token in provider_tokens if token in _TW_TEXT)
    ]
    provider_weight = _TW_WEIGHT[
        next(token for token in provider_tokens if token in _TW_WEIGHT)
    ]

    card_button = re.search(r'class="card-open([^"]*)"', dom)
    assert card_button, "the card name button is no longer built in dom.js"
    assert "font-semibold" in card_button.group(1)
    title_size = _design_frontmatter()["typography"]["title"]["fontSize"]
    title_size_px = float(str(title_size).replace("px", ""))

    metric_value = 'text-base font-bold'
    assert metric_value in dom, "the metric value no longer reads the data scale"
    metric_size, metric_leading = _TW_TEXT["text-base"]

    modal_title = re.search(r'id="modal-title" class="([^"]+)"', INDEX_PATH.read_text(encoding="utf-8"))
    assert modal_title, "the modal title no longer carries its utility classes"
    modal_tokens = modal_title.group(1).split()
    modal_size, modal_leading = _TW_TEXT[
        next(token for token in modal_tokens if token in _TW_TEXT)
    ]
    modal_weight = _TW_WEIGHT[
        next(token for token in modal_tokens if token in _TW_WEIGHT)
    ]

    # The id line is painted by both the card and the modal; each must name its
    # 400 weight (`font-normal`) rather than inherit one, so one surface cannot
    # silently render 600 while the doc and this gate claim 400.
    id_lines = []
    for name in ("dom.js", "modal.js"):
        source = (JS_DIR / name).read_text(encoding="utf-8")
        found = [
            classes for classes in re.findall(r'class="([^"]*)"', source)
            if "text-xs" in classes.split() and "font-mono" in classes.split()
        ]
        assert len(found) == 1, (
            f"{name}: expected exactly one model-id line, found {len(found)}")
        assert "font-normal" in found[0].split(), (
            f"{name}: the model-id line must name its weight (`font-normal`)")
        id_lines.append(found[0])
    id_size, id_leading = _TW_TEXT["text-xs"]
    id_weights = {
        _TW_WEIGHT[token]
        for classes in id_lines for token in classes.split() if token in _TW_WEIGHT
    }
    assert id_weights == {400}, f"the model-id lines disagree on weight: {id_weights}"
    id_weight = 400

    cases = [
        ("provider name", (provider_size, provider_weight, provider_leading)),
        ("panel title", _surface_triplet(".help-header h2")),
        ("card name", (title_size_px, 600, title_size_px * 1.5)),
        ("modal name", (modal_size, modal_weight, modal_leading)),
        ("metric value", (metric_size, 700, metric_leading)),
        ("settings label", _surface_triplet(".notif-setting-label")),
        ("settings description", _surface_triplet(".notif-setting-desc")),
        ("help description", _surface_triplet(".help-item-desc")),
        ("filter option", _surface_triplet(".filter-specs-btn")),
        ("filter option compact", _surface_triplet(".filter-specs-btn", "max-width: 639px")),
        ("tier option", _surface_triplet(".tier-seg-opt")),
        ("tier option compact", _surface_triplet(".tier-seg-opt", "max-width: 639px")),
        ("chart pill", _surface_triplet(".chart-view-pill")),
        ("chart pill compact", _surface_triplet(".chart-view-pill", "max-width: 639px")),
        ("history cell", _surface_triplet(".hist-table td")),
        ("model-info row", _surface_triplet(".kv-grid")),
        ("model id", (id_size, id_weight, id_leading)),
        ("audit output", _surface_triplet(".audit-pre")),
    ]
    expected = {
        "provider name": (14, 600, 20),
        "panel title": (14, 600, 21),
        "card name": (16, 600, 24),
        "modal name": (18, 600, 28),
        "metric value": (16, 700, 24),
        "settings label": (13, 500, 19.5),
        "settings description": (11, 400, 15.4),
        "help description": (11, 400, 16.5),
        "filter option": (11, 500, 16.5),
        "filter option compact": (12, 500, 18),
        "tier option": (11, 500, 16.5),
        "tier option compact": (12, 500, 18),
        "chart pill": (10, 400, 10),
        "chart pill compact": (11, 400, 11),
        "history cell": (12, 400, 18),
        "model-info row": (12, 400, 18),
        "model id": (12, 400, 16),
        "audit output": (11, 400, 16.5),
    }
    print("\nShipped type roles (size / weight / leading)")
    failures = []
    for name, measured in cases:
        want = expected[name]
        print(f"{name:24s} | {measured[0]:g} / {measured[1]} / {measured[2]:g}")
        if tuple(round(value, 3) for value in measured) != tuple(
            round(float(value), 3) for value in want
        ):
            failures.append(f"{name}: measured {measured}, documented {want}")
    assert not failures, "type role drift:\n" + "\n".join(failures)
    # DESIGN.md's table is the prose owner of the same triplets; the string is
    # pinned so a doc edit cannot describe a scale the CSS no longer ships.
    design = DESIGN_PATH.read_text(encoding="utf-8")
    for row in (
        "| Provider name | Section head | 14 / 600 / 20 uppercase |",
        "| Settings label | Control | 13 / 500 / 19.5 |",
        "| Settings description | Micro | 11 / 400 / 15.4 |",
        "| Chart view and range pills | Chart pill | 10 / 400 / 10 (11 / 400 / 11 compact) |",
        "| History cell | Table | 12 / 400 / 18 |",
        "| Model id line | Mono | 12 / 400 / 16 | `text-xs font-mono font-normal` on the id line |",
    ):
        assert row in design, f"DESIGN.md lost the shipped role row: {row}"
