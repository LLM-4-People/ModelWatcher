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

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKER_PATH = ROOT / "scripts" / "util" / "check_built_css.py"
ARTIFACT = ROOT / "frontend" / "tailwind.min.css"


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


def test_built_artifact_is_current():
    if not ARTIFACT.exists():
        pytest.skip(f"no built CSS at {ARTIFACT.relative_to(ROOT)} (run npm run build:css)")
    checker = _checker()
    assert checker.check_css_text(ARTIFACT.read_text(encoding="utf-8"), source=str(ARTIFACT)) == []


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


@pytest.mark.parametrize(
    "css,expected",
    [
        (r".hover\:underline:hover{text-decoration-line:underline}", {"hover:underline"}),
        (r".focus\:ring-2:focus-visible{outline:2px solid}", {"focus:ring-2"}),
        (r".md\:flex.md\:flex-col:hover{display:flex}", {"md:flex", "md:flex-col"}),
        (r".group:hover .group-hover\:block::before{display:block}", {"group", "group-hover:block"}),
        (r".pb-0:first-child{padding-bottom:0}", {"pb-0"}),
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
