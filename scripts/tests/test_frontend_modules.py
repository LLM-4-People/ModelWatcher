"""Module-graph and shared-ownership guards for the frontend.

Each test names the duplication or reporting path it prevents: a vendored-library
failure that bypasses its one reporter, a silent catch that hides an error, the
dataset versus tier-zone normalization drifting apart, and a second dialog focus
trap implementation.
"""
import re

from _frontend_harness import JS, _read


def _call_chain(src: str, open_paren: int) -> str:
    """Return one JS call chain starting at an opening parenthesis."""
    depth = 0
    i = open_paren
    while i < len(src):
        ch = src[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                j = i + 1
                while j < len(src) and src[j] in " \t\r\n":
                    j += 1
                if j < len(src) and src[j] == ".":
                    nxt = src.find("(", j)
                    if nxt == -1:
                        return src[open_paren:j]
                    i = nxt
                    continue
                return src[open_paren:j]
        elif ch == ";" and depth == 0:
            return src[open_paren:i + 1]
        i += 1
    return src[open_paren:]


def _brace_body(src: str, open_brace: int) -> str:
    depth = 0
    i = open_brace
    while i < len(src):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace + 1:i]
        i += 1
    return src[open_brace + 1:]


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//[^\n]*", "", text)
    return text.strip()


def test_card_normalization_is_shared():
    """Datasets and tier zones must use one direction-aware mapping.

    Regression: the zones painted TPS tiers while the dataset plotted TTFT on
    the same normalized axis, so a critical TTFT landed in the Excellent band.
    """
    helpers = _read("chart-helpers.js")
    plugins = _read("chart-plugins.js")
    assert "normalizeCardValue(v, min, max, higherIsBetter)" in helpers
    assert "export function normalizeCardValue(value, min, max, higherIsBetter)" in plugins
    assert "cardZoneBounds(cfg, dMin, dMax)" in plugins
    assert "normalizeCardValue(v, min, max)" not in helpers
    assert "0.05 + ((v - dMin)" not in plugins


def test_tab_trap_is_shared_by_dialogs():
    """One trap implementation, and both dialogs include every open scope.

    The date-range popover renders on document.body, so the modal trap must
    accept extra scopes instead of trapping focus away from it.
    """
    utils = _read("utils.js")
    assert "export function trapTabIn(container, e, extraScopes = [])" in utils
    assert "trapTabIn(modal, e" in _read("modal.js")
    assert "trapTabIn(panel, e)" in _read("help.js")


def test_chart_vendor_load_failure_has_one_reporting_path():
    """Regression: a rejected `_loadChartJS()` left the chart placeholder up
    forever with no local report, so only the global rejection net saw it."""
    for name in ("chart.js", "modal.js"):
        src = _read(name)
        chains = []
        for match in re.finditer(r"_loadChartJS\(\)", src):
            line_start = src.rfind("\n", 0, match.start()) + 1
            if src[line_start:match.start()].lstrip().startswith("export function "):
                continue
            chains.append(_call_chain(src, match.end() - 2))
        assert chains, f"{name} no longer loads the vendored Chart.js bundle"
        for chain in chains:
            assert ".catch(" in chain, f"{name}: _loadChartJS() chain has no .catch()"
            assert "reportChartLoadFailure(" in chain, f"{name}: failure bypasses the owner"

    chart = _read("chart.js")
    assert chart.count("export function reportChartLoadFailure(") == 1
    assert "ph.innerHTML = chartLoadErrorHTML();" in chart
    message = "Chart library failed to load. Reload the page to retry."
    occurrences = sum(
        p.read_text(encoding="utf-8").count(message) for p in JS.glob("*.js")
    )
    assert occurrences == 1, "the vendor-failure message must live in exactly one place"


def test_frontend_has_no_silent_catches():
    """Regression: empty catches hid failed audit/model-info fetches, clipboard
    writes, client-error reports, and RTT probes from the console entirely."""
    allowed = {
        # Chart.register() is idempotent; a second registration for the already
        # registered LogarithmicScale is expected, not a failure worth logging.
        ("chart.js", "already registered"),
    }
    offenders = []
    for path in sorted(JS.glob("*.js")):
        src = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\.catch\(\s*\(\s*\)\s*=>\s*\{", src):
            if not _strip_comments(_brace_body(src, match.end() - 1)):
                offenders.append((path.name, src[:match.start()].count("\n") + 1, ".catch(() => {})"))
        for match in re.finditer(r"catch\s*(?:\([^)]*\))?\s*\{", src):
            body = _brace_body(src, match.end() - 1)
            if _strip_comments(body):
                continue
            if any(path.name == name and marker in body for name, marker in allowed):
                continue
            offenders.append((path.name, src[:match.start()].count("\n") + 1, "empty catch"))
    assert not offenders, f"silent catches: {offenders}"


def test_date_picker_is_a_standalone_control():
    """The picker reports through callbacks and never reaches into range state.

    Regression guard for the split: datepicker.js must not import modal-ranges
    (that would be a cycle), and modal-ranges.js must not keep a second copy of
    the calendar/popover it no longer owns.
    """
    picker = _read("datepicker.js")
    ranges = _read("modal-ranges.js")
    assert "from './modal-ranges.js'" not in picker
    assert "from './state.js'" not in picker
    assert "from './api.js'" not in picker
    for surface in (
        "export function openDatePicker(",
        "export function toggleDatePicker(",
        "export function closeDatePicker(",
        "export function isDatePickerOpen(",
        "export function getDatePickerElement(",
        "export function _calendarDayCellHTML(",
        "export function _dateNavTarget(",
        "export function _datePopoverPlacement(",
    ):
        assert surface in picker, f"datepicker.js lost {surface}"
    assert "_calendarDayCellHTML" not in ranges
    assert "date-range-popover" not in ranges
    assert "from './datepicker.js'" in ranges
    modal = _read("modal.js")
    assert "toggleDatePicker({" in modal, "the modal must open through the picker owner"
    assert "openDatePicker(" not in modal, "the modal bypassed toggleDatePicker"
