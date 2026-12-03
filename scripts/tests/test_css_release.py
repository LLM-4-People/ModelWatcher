"""Release gate: the built Tailwind CSS matches the classes the app uses.

Finding 43: the deployed bundle was Tailwind 4.2.4 while package-lock resolved
4.3.5, and it lacked `py-14`/`no-underline` that the current banner uses. The
unit under test is `scripts/util/check_built_css.py`; these tests pin its
positive and negative behaviour without running a Tailwind build.

`test_built_artifact_is_current` uses a real artifact when one exists (CI runs
`npm run build:css` first, then invokes the checker directly as well). It skips
cleanly in a checkout that has never built the CSS — the source-derived tests
below still run.
"""
from __future__ import annotations

import ast
import importlib.util
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKER_PATH = ROOT / "scripts" / "util" / "check_built_css.py"
ARTIFACT = ROOT / "frontend" / "tailwind.min.css"

# The release gate is not optional: CI builds the CSS, downloads it into the
# python job, and runs the suite with MW_RELEASE=1. A developer run without an
# artifact still skips, so `pytest scripts/tests/` works in a fresh checkout.
RELEASE_ENV = "MW_RELEASE"


def _checker():
    spec = importlib.util.spec_from_file_location("check_built_css", CHECKER_PATH)
    assert spec and spec.loader, f"cannot load {CHECKER_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _escape_selector(name: str) -> str:
    return re.sub(r"([^A-Za-z0-9_-])", r"\\\1", name)


def _complete_css(checker, *, version: str | None = None, omit: set[str] | None = None,
                 pseudo_variants: bool = False) -> str:
    """A bundle that defines every utility the source uses, minus ``omit``."""
    used = checker.extract_used_classes()
    allowed = checker.custom_selectors()
    omit = omit or set()
    classes = sorted(
        token for token in used
        if checker.is_utility(token) and token not in allowed and token not in omit
    )
    resolved = version or checker.expected_tailwind_version()
    banner = f"/*! tailwindcss v{resolved} | MIT License | https://tailwindcss.com */\n"
    rules = []
    for name in classes:
        # Real Tailwind emits the escaped name followed by a pseudo/media
        # suffix; a parser that keeps the suffix would miss the utility.
        suffix = ":hover" if pseudo_variants and ":" in name else ""
        rules.append(f".{_escape_selector(name)}{suffix}{{}}\n")
    return banner + "".join(rules)


def _require_artifact(artifact: Path, *, release: bool) -> None:
    if not artifact.exists():
        message = f"no built CSS at {artifact} (run npm run build:css)"
        if release:
            pytest.fail(message)
        pytest.skip(message)


def _assert_artifact_current(artifact: Path, *, release: bool) -> None:
    _require_artifact(artifact, release=release)
    checker = _checker()
    assert checker.check_css_text(artifact.read_text(encoding="utf-8"), source=str(artifact)) == []


def test_built_artifact_is_current():
    _assert_artifact_current(ARTIFACT, release=os.environ.get(RELEASE_ENV) == "1")


def test_release_mode_fails_when_the_artifact_is_missing(tmp_path, monkeypatch):
    """MW_RELEASE=1 is the release gate; a missing artifact is a failure, not a skip."""
    monkeypatch.setenv(RELEASE_ENV, "1")
    with pytest.raises(pytest.fail.Exception):
        _assert_artifact_current(tmp_path / "missing.css", release=True)


def test_developer_mode_still_skips_a_missing_artifact(tmp_path):
    with pytest.raises(pytest.skip.Exception):
        _assert_artifact_current(tmp_path / "missing.css", release=False)


# ── The type scale is a checked projection of the artifact ───────────────────
# test_design_tokens.py owns the shared `(size, leading)` table every shipped
# surface is measured against. Writing both that table and DESIGN.md by hand let
# them drift from the compiled bundle (`text-xs` was pinned at 18 px leading
# while the artifact renders `calc(1 / .75)` = 16 px), so the release gate reads
# the artifact's own theme variables instead of trusting the copy.

TYPE_SCALE_UTILITIES = ("text-xs", "text-sm", "text-base", "text-lg")
_ROOT_FONT_PX = 16.0
_SCALE_SIZE_RE = re.compile(r"--(text-(?:xs|sm|base|lg))\s*:\s*([^;]+);")
_SCALE_LEADING_RE = re.compile(r"--(text-(?:xs|sm|base|lg))--line-height\s*:\s*([^;]+);")
_CALC_RATIO_RE = re.compile(r"calc\(\s*([0-9.]+)\s*/\s*([0-9.]+)\s*\)")
_PLAIN_NUMBER_RE = re.compile(r"[0-9.]+")


def _length_px(raw: str, *, artifact: Path) -> float:
    value = raw.strip()
    if value.endswith("rem"):
        return float(value[:-3]) * _ROOT_FONT_PX
    if value.endswith("px"):
        return float(value[:-2])
    raise AssertionError(f"{artifact.name}: unsupported length {value!r}")


def _leading_px(raw: str, size_px: float, *, artifact: Path) -> float:
    """A bare number and `calc(a / b)` are ratios of the font size."""
    value = raw.strip()
    ratio = _CALC_RATIO_RE.fullmatch(value)
    if ratio:
        return size_px * float(ratio.group(1)) / float(ratio.group(2))
    if _PLAIN_NUMBER_RE.fullmatch(value):
        return size_px * float(value)
    return _length_px(value, artifact=artifact)


def _shared_type_scale() -> dict[str, tuple[float, float]]:
    """The one table the design gate measures shipped surfaces against.

    Read as a literal from its owner (`test_design_tokens.py`) instead of
    importing that test module, so the check has no collection-order or
    sys.path dependency and cannot run its other tests as a side effect.
    """
    source = (ROOT / "scripts" / "tests" / "test_design_tokens.py").read_text(encoding="utf-8")
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "_TW_TEXT"
                for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("test_design_tokens.py no longer defines the _TW_TEXT table")


def _assert_type_scale(artifact: Path, *, release: bool) -> None:
    _require_artifact(artifact, release=release)
    css = artifact.read_text(encoding="utf-8")
    sizes = {match.group(1): _length_px(match.group(2), artifact=artifact)
             for match in _SCALE_SIZE_RE.finditer(css)}
    leadings = {match.group(1): match.group(2) for match in _SCALE_LEADING_RE.finditer(css)}
    table = _shared_type_scale()
    assert set(table) == set(TYPE_SCALE_UTILITIES), (
        f"the shared table covers {sorted(table)}, not the shipped utilities")
    failures = []
    for utility in TYPE_SCALE_UTILITIES:
        assert utility in sizes, f"{artifact.name} declares no --{utility}"
        assert utility in leadings, f"{artifact.name} declares no --{utility}--line-height"
        measured = (sizes[utility],
                    _leading_px(leadings[utility], sizes[utility], artifact=artifact))
        expected = tuple(float(value) for value in table[utility])
        if tuple(round(value, 3) for value in measured) != expected:
            failures.append(f"{utility}: artifact {measured}, table {expected}")
    assert not failures, (
        "the shared type-scale table disagrees with the compiled bundle:\n"
        + "\n".join(failures))


def test_built_type_scale_matches_the_shared_table():
    _assert_type_scale(ARTIFACT, release=os.environ.get(RELEASE_ENV) == "1")


def test_type_scale_parser_reads_the_shipped_tailwind_theme_block(tmp_path):
    """The projection above is exercised without needing a local build."""
    artifact = tmp_path / "theme.css"
    artifact.write_text("""
:root, :host {
  --text-xs: 0.75rem;
  --text-xs--line-height: calc(1 / 0.75);
  --text-sm: 0.875rem;
  --text-sm--line-height: calc(1.25 / 0.875);
  --text-base: 1rem;
  --text-base--line-height: calc(1.5 / 1);
  --text-lg: 1.125rem;
  --text-lg--line-height: calc(1.75 / 1.125);
}
""", encoding="utf-8")
    _assert_type_scale(artifact, release=False)


def test_type_scale_keeps_the_release_missing_artifact_contract(tmp_path):
    with pytest.raises(pytest.fail.Exception):
        _assert_type_scale(tmp_path / "missing.css", release=True)
    with pytest.raises(pytest.skip.Exception):
        _assert_type_scale(tmp_path / "missing.css", release=False)


def test_complete_bundle_passes():
    """Positive control: a bundle with every used utility is accepted."""
    checker = _checker()
    assert checker.check_css_text(_complete_css(checker), source="synthetic") == []


def test_checker_rejects_the_captured_stale_failure_modes():
    """Negative proof: the V6 capture's three defects are all reported.

    The capture (Tailwind 4.2.4) is represented by a bundle with the same
    version skew and the two missing classes the banner needs. This fails on
    every pre-fix tree because the checker does not exist.
    """
    checker = _checker()
    css = _complete_css(checker, version="4.2.4", omit={"py-14", "no-underline"})
    failures = checker.check_css_text(css, source="captured")

    assert any("Tailwind 4.2.4" in line and checker.expected_tailwind_version() in line for line in failures)
    assert any("'py-14'" in line for line in failures), failures
    assert any("'no-underline'" in line for line in failures), failures


def test_missing_class_names_its_source():
    checker = _checker()
    css = _complete_css(checker, omit={"py-14"})
    failures = checker.check_css_text(css, source="captured")
    assert len(failures) == 1, failures
    assert "py-14" in failures[0]
    assert "frontend/index.html" in failures[0]


def test_custom_selectors_are_derived_from_css_sources():
    """Custom/inline classes are allowed from the sources, not a hand list."""
    checker = _checker()
    custom = checker.custom_selectors()
    # inline <style> in index.html, tokens.css, and input.css respectively.
    assert "visually-hidden" in custom
    assert "dark" in custom
    assert "acc-section" in custom
    # A custom selector does not have to appear in the built bundle.
    assert checker.check_css_text(_complete_css(checker), source="synthetic") == []


def test_behaviour_hooks_are_not_utility_literals():
    checker = _checker()
    for hook in ("all", "current", "bell-fouc-on", "card-open", "notif-panel-header-back"):
        assert not checker.is_utility(hook), hook
    for utility in ("py-14", "no-underline", "hover:underline", "text-[10px]", "-mt-1"):
        assert checker.is_utility(utility), utility


FABRICATED_CLASS_SOURCES = {
    "frontend/js/fabricated.js": r'''
const _SIZE = { 2: 'w-2 h-2', 3: 'w-3 h-3' };
const wrapperCls = override || _baseWrapperCls;
const _baseWrapperCls = isCard ? '' : 'bg-raised p-2 border border-border-subtle';
const BELL = { on: 'text-tier-accent fill-current', off: 'text-notif-offline fill-none' };
const _SYM = { ok: { ch: '\u25cf', cls: 'text-tier-success' } };
const HELP = { status: 'Model status: online', color: '#06b6d4' };
const STATUS = [{ key: 'a', dot: 'bg-surface-400' }];
const html = `<span class="${_SIZE[2]} ${cond ? 'inline' : 'hidden'} ${wrapperCls}">x</span>`;
btn.classList.add(BELL.on.split(' ')[0]);
''',
}

# Fixed expectations, independent of the extractor: multi-class values are
# split, identifiers referenced from a class position are followed, and a
# `${...}` literal inside a class attribute is a candidate.
FABRICATED_EXPECTED = {
    "w-2", "h-2", "w-3", "h-3",
    "bg-raised", "p-2", "border", "border-border-subtle",
    "text-tier-accent", "fill-current", "text-notif-offline", "fill-none",
    "text-tier-success", "bg-surface-400", "inline", "hidden",
}


def test_extraction_uses_class_shapes_and_references_not_names():
    checker = _checker()
    used = checker.extract_from_sources(FABRICATED_CLASS_SOURCES)
    assert set(used) == FABRICATED_EXPECTED
    # Multi-class map values keep their source label, not the whole value.
    assert "frontend/js/fabricated.js (BELL)" in used["fill-current"]
    assert "frontend/js/fabricated.js (_baseWrapperCls)" in used["border-border-subtle"]


def test_referenced_map_values_with_behaviour_hooks_are_followed():
    """`ws.js` maps status to classes, including the non-utility ws-dot hook."""
    checker = _checker()
    source = {
        "frontend/js/fabricated.js": """
const c = { connected: 'bg-success-400', connecting: 'ws-dot-connecting' };
el.className = `ml-2 ${c[state] || c.connecting}`;
""",
    }
    used = checker.extract_from_sources(source)
    assert {"bg-success-400", "ws-dot-connecting", "ml-2"} <= set(used)


def test_prose_and_hex_are_not_class_candidates():
    """Shape discovery must not mistake HELP prose or a colour for a class list."""
    checker = _checker()
    used = checker.extract_from_sources(FABRICATED_CLASS_SOURCES)
    for fragment in ("Model", "status:", "online", "#06b6d4"):
        assert fragment not in used


def test_an_interpolated_element_id_is_not_a_utility_class():
    """``content-${slug}`` is an id prefix, not a utility class.

    The extractor follows a ``class="${content}"`` expression to every
    declaration with that name, including a shadowed ``const content =
    getElementById(`content-${slug}`)``. The bare ``content-`` tail then made
    the release gate demand a selector no real Tailwind build emits.
    """
    checker = _checker()
    source = {"dom.js": """
function a(content) { el.innerHTML = `<div class="${content}">`; }
function b(providerSlug) { const content = document.getElementById(`content-${providerSlug}`); }
"""}
    used = checker.extract_from_sources(source)
    assert "content-" in used, "extraction is intentionally broad; the filter owns the call"
    assert not checker.is_utility("content-"), "an incomplete template literal is not a utility"
    assert not any(checker.is_utility(token) for token in used), used


@pytest.mark.parametrize(
    "token",
    [
        "fill-current",        # multi-class BELL_STATE_CLASSES value
        "text-notif-offline",  # custom palette utility in the same map
        "w-2",                 # _DOT_SIZE object value
        "bg-surface-400",      # STATUS_DEFS `dot:` role value
    ],
)
def test_each_discovered_map_token_is_required_in_the_bundle(token):
    """Omitting a token the old extractor could not see must fail the gate.

    `p-2` and `border-border-subtle` are fabricated-source tokens (see
    `test_extraction_uses_class_shapes_and_references_not_names`); keeping them
    here would assert against real sources that no longer use them.
    """
    checker = _checker()
    failures = checker.check_css_text(_complete_css(checker, omit={token}), source="synthetic")
    assert len(failures) == 1, failures
    assert f"missing utility class {token!r}" in failures[0]


def test_real_sources_expose_the_previously_blind_tokens():
    checker = _checker()
    used = checker.extract_used_classes()
    for token in ("fill-current", "text-notif-offline", "w-2", "bg-surface-400"):
        assert token in used, f"{token} is used in a class position but was not extracted"


def test_digit_leading_variant_selector_is_not_a_decimal():
    checker = _checker()
    assert checker.css_selectors(r".2xl\:flex{display:flex}") == {"2xl:flex"}
    assert checker.css_selectors(".x{font-size:.5rem}") == {"x"}


@pytest.mark.parametrize(
    "css,expected",
    [
        (r".hover\:underline:hover{text-decoration-line:underline}", {"hover:underline"}),
        (r".focus\:ring-2:focus-visible{outline:2px solid}", {"focus:ring-2"}),
        (r".md\:flex.md\:flex-col:hover{display:flex}", {"md:flex", "md:flex-col"}),
        (r".group:hover .group-hover\:block::before{display:block}", {"group", "group-hover:block"}),
        (r".pb-0:first-child{padding-bottom:0}", {"pb-0"}),
        (r".2xl\:flex{display:flex}", {"2xl:flex"}),
    ],
)
def test_selector_parser_drops_pseudo_and_combinator_suffixes(css, expected):
    """Escaped variant colons stay; an unescaped pseudo ends the class name."""
    checker = _checker()
    assert checker.css_selectors(css) == expected


def test_selector_parser_does_not_invent_prefix_or_suffix_names():
    """`.hover\\:underline:hover` defines only `hover:underline`."""
    checker = _checker()
    selectors = checker.css_selectors(r".hover\:underline:hover{text-decoration-line:underline}")
    assert selectors == {"hover:underline"}
    assert not {"hover", "underline", "hover:underline:hover"} & selectors


def test_selector_parser_keeps_an_escaped_backslash():
    """`\\\\` is a literal backslash; `:hover` still ends the token."""
    checker = _checker()
    assert checker.css_selectors(r".path\\segment:hover{color:red}") == {"path\\segment"}


def test_absent_utility_and_banner_mismatch_are_still_reported():
    """The selector fix must not weaken the missing-class or version checks."""
    checker = _checker()
    css = _complete_css(
        checker, version="4.2.4", omit={"py-14"}, pseudo_variants=True
    )
    failures = checker.check_css_text(css, source="synthetic")
    assert len(failures) == 2, failures
    assert any("Tailwind 4.2.4" in failure and checker.expected_tailwind_version() in failure for failure in failures)
    assert any("'py-14'" in failure for failure in failures)


def test_cli_exits_nonzero_and_lists_failures(tmp_path, capsys):
    checker = _checker()
    stale = tmp_path / "stale.css"
    stale.write_text(_complete_css(checker, version="4.2.4", omit={"py-14", "no-underline"}), encoding="utf-8")
    assert checker.main([str(stale)]) == 1
    out = capsys.readouterr().out
    assert "py-14" in out and "no-underline" in out and "4.2.4" in out

    current = tmp_path / "current.css"
    current.write_text(_complete_css(checker), encoding="utf-8")
    assert checker.main([str(current)]) == 0
    assert "OK" in capsys.readouterr().out
