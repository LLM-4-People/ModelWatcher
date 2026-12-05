"""Round-4 modal contract: threshold contrast, mobile history names, scroll lock.

Three findings from the round-4 design audit are locked here at their owners:

* M1 - ``thresholdPlugin`` painted the dashed TPS tier line and its 10px label
  with the translucent tier-zone alpha (measured 1.38-2.82:1 against the raised
  band). The marker now reads one opaque token through ``theme.chartColors()``.
* M3 - the mobile history summary was a grid of bare values, so a benchmark
  row's accessible name was ``04:46 592.3ms 193.3t/s 0 check``. Every summary
  value now carries its column label (and the OK state) as visually hidden text.
* M5 - opening the detail modal left the page scrollable behind it. The modal
  now owns a ``setBodyLock`` key for the dialog's lifetime, released on close.

The browser-level measurements run against the tree harness (see the round-4
report); these cases execute the real modules under Node with only their leaf
imports stubbed, so the plugin, the renderer, and the lock owner are code rather
than string matches.
"""
from __future__ import annotations

from _frontend_harness import (
    _BROWSER_STUB,
    _read,
    _run_plain_node,
    _write_history_harness,
    run_node,
)
from test_design_tokens import _theme_tokens, contrast_ratio

# ── M1: one opaque, text-safe threshold token ───────────────────────────────


def test_threshold_token_is_opaque_and_text_safe_in_both_themes(capsys) -> None:
    """The dashed line needs 3:1 and its 10px label 4.5:1 on the raised band."""
    light, dark = _theme_tokens()
    rows = []
    failing = []
    for theme, tokens in (("light", light), ("dark", dark)):
        value = tokens["--color-chart-threshold"]
        rows.append(f"{theme:5s} | --color-chart-threshold | {value} | "
                    f"{contrast_ratio(value, tokens['--color-raised']):.2f}:1")
        if contrast_ratio(value, tokens["--color-raised"]) < 4.5:
            failing.append(rows[-1])
    print("\nThreshold marker contrast (AA text >= 4.5:1, non-text >= 3:1)\n" + "\n".join(rows))
    assert not failing, "threshold marker below AA on the raised band:\n" + "\n".join(failing)
    for tokens in (light, dark):
        assert len(tokens["--color-chart-threshold"]) == 7, (
            "the threshold token must be opaque (no alpha channel): "
            + tokens["--color-chart-threshold"]
        )


def test_threshold_plugin_paints_the_token_not_the_zone_alpha(tmp_path) -> None:
    """Execute the real plugin against the real theme reader.

    ``theme.js`` reads ``--color-chart-threshold`` from computed style and
    exposes it as ``chartColors().threshold``; the plugin must paint both the
    dashed line and the label with exactly that value.
    """
    plugins_src = _read("chart-plugins.js")
    theme_src = _read("theme.js")
    plugin_body = plugins_src.split("export const thresholdPlugin", 1)[1].split(
        "export const gradientPlugin", 1
    )[0]
    assert "cc.threshold" in plugin_body
    assert "_ZONE_TIERS" not in plugin_body, "the threshold plugin still borrows a zone alpha"
    assert "_hexToRgba" not in plugin_body, "the threshold plugin still synthesises an alpha"
    assert "ctx.strokeStyle = color" in plugin_body
    assert "ctx.fillStyle = lbl.color" in plugin_body
    assert "threshold: v('--color-chart-threshold')" in theme_src, (
        "theme.chartColors() does not expose the threshold token"
    )

    light, _ = _theme_tokens()
    token = light["--color-chart-threshold"]
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "state.mjs").write_text(
        "export const state = {\n"
        "  colorThresholds: {\n"
        "    tiers: ['accent-400', 'success-400', 'warn-400', 'danger-400', 'danger-700']\n"
        "      .map((color) => ({ color })),\n"
        "    tps: { higher_is_better: true, thresholds: [100, 50, 30, 15, 0] },\n"
        "  },\n"
        "  _chartColorsDirty: true,\n"
        "};\n"
        "export const CC = {};\n"
        "export const LS = { THEME: 'mw_theme' };\n"
        "export function storageGet(key) {\n"
        "  try {\n"
        "    const store = globalThis.localStorage;\n"
        "    return store ? store.getItem(key) : null;\n"
        "  } catch (e) { return null; }\n"
        "}\n"
        "export function storageSet(key, value) {\n"
        "  try {\n"
        "    const store = globalThis.localStorage;\n"
        "    if (!store) return false;\n"
        "    store.setItem(key, String(value));\n"
        "    return true;\n"
        "  } catch (e) { return false; }\n"
        "}\n"
        "export function storageRemove(key) {\n"
        "  try {\n"
        "    const store = globalThis.localStorage;\n"
        "    if (!store) return false;\n"
        "    store.removeItem(key);\n"
        "    return true;\n"
        "  } catch (e) { return false; }\n"
        "}\n",
        encoding="utf-8",
    )
    (stubs / "format.mjs").write_text(
        "export const fmtMsCompactPlain = (v) => String(v);\n"
        "export const scoreTiers = () => [];\n",
        encoding="utf-8",
    )
    theme = theme_src.replace("'./state.js'", "'./stubs/state.mjs'")
    (tmp_path / "theme.mjs").write_text(theme, encoding="utf-8")
    plugins = plugins_src.replace("'./state.js'", "'./stubs/state.mjs'")
    plugins = plugins.replace("'./format.js'", "'./stubs/format.mjs'")
    plugins = plugins.replace("'./theme.js'", "'./theme.mjs'")
    (tmp_path / "plugins.mjs").write_text(plugins, encoding="utf-8")

    out = run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';
const TOKEN = process.env.MW_THRESHOLD;
const values = { '--color-chart-threshold': TOKEN };
globalThis.window = {
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.document = { documentElement: {} };
globalThis.getComputedStyle = () => ({ getPropertyValue: (name) => values[name] ?? '' });

const Theme = await import('./theme.mjs');
assert.equal(Theme.chartColors().threshold, TOKEN,
  'chartColors() does not expose the opaque threshold token');
const P = await import('./plugins.mjs');
const strokes = [];
const fills = [];
const labels = [];
const ctx = {
  _stroke: '', _fill: '',
  save() {}, restore() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {}, setLineDash() {},
  get strokeStyle() { return this._stroke; },
  set strokeStyle(v) { this._stroke = v; strokes.push(String(v)); },
  get fillStyle() { return this._fill; },
  set fillStyle(v) { this._fill = v; fills.push(String(v)); },
  fillText(text) { labels.push({ text, color: this._fill }); },
};
const chart = {
  _full: true,
  _view: 'speed',
  ctx,
  chartArea: { left: 0, right: 300, top: 0, bottom: 200 },
  scales: { 'y-left': { getPixelForValue: (v) => 200 - Math.min(180, Math.max(0, Number(v))) } },
};
P.thresholdPlugin.beforeDatasetsDraw(chart);
assert.equal(strokes.length, 4, 'expected four dashed threshold lines');
assert.equal(fills.length, 4, 'expected four threshold labels');
for (const color of [...strokes, ...fills]) {
  assert.equal(color, TOKEN, 'threshold paint left the opaque token: ' + color);
}
assert.deepEqual(labels.map((l) => l.text), ['50', '30', '15', '0']);
for (const label of labels) {
  assert.equal(label.color, TOKEN, 'label ' + label.text + ' used ' + label.color);
}
console.log('threshold plugin token ok');
""",
        env={"MW_THRESHOLD": token},
    )
    assert "threshold plugin token ok" in out


# ── M3: mobile history summaries name every value ───────────────────────────


def test_mobile_history_summary_names_every_value_and_ok_state(tmp_path) -> None:
    _write_history_harness(tmp_path)
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
const H = await import('./modal-history.mjs');

function summary(html) {
  const m = html.match(/<div class="[^"]*\bgrid items-center text-xs[^"]*"[^>]*>([\s\S]*?)<\/div>/);
  assert.ok(m, 'no summary grid rendered: ' + html);
  return m[1];
}
function text(html) {
  return html.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
}
function hiddenCount(html) {
  return (html.match(/class="visually-hidden"/g) || []).length;
}

const bench = {
  timestamp: '2026-11-30T10:04:00Z', ts_epoch: 1, success: true,
  ttft_ms: 592.3, tps: 193.3, stall_count: 0,
};
const html = H._accordionItems([bench]);
const bs = summary(html);
const bt = text(bs);
for (const label of ['Time:', 'TTFT:', 'TPS:', 'Stalls:', 'OK:']) {
  assert.ok(bt.includes(label), 'benchmark summary lost ' + label + ': ' + bt);
}
assert.match(bt, /OK:\s*\u2713/, 'the successful OK state is not named: ' + bt);
assert.equal(hiddenCount(bs), 5, 'not every benchmark summary value carries its label: ' + bs);
assert.ok(bt.includes('193.3'), 'the visible TPS value disappeared: ' + bt);

const degraded = text(summary(H._accordionItems([{ ...bench, degraded: true }])));
assert.match(degraded, /OK:\s*degraded/, 'the degraded OK state is not named: ' + degraded);
const failed = text(summary(H._accordionItems([{ ...bench, success: false }])));
assert.match(failed, /OK:\s*failed/, 'the failed OK state is not named: ' + failed);
const retry = text(summary(H._accordionItems([{ ...bench, retry_attempt: 1, retry_total: 2 }])));
assert.match(retry, /OK:\s*retry 1\/2/, 'the retry OK state is not named: ' + retry);

H._setHistoryTab('health');
const health = { timestamp: '2026-11-30T09:00:00Z', ts_epoch: 0, success: true, ttft_ms: 220 };
const hs = summary(H._accordionItems([health]));
const ht = text(hs);
for (const label of ['Time:', 'TTFT:', 'OK:']) {
  assert.ok(ht.includes(label), 'health summary lost ' + label + ': ' + ht);
}
assert.equal(hiddenCount(hs), 3, 'not every health summary value carries its label: ' + hs);

// A row with detail stays a native button; a clean health success (no detail)
// stays a plain element. The labels must not smuggle button semantics in.
function summaryTag(item) {
  return item.match(/<(\w+)[^>]*class="w-full flex items-center/)[1];
}
H._setHistoryTab('benchmark');
assert.equal(summaryTag(H._accordionItems([bench])), 'button', 'a detailed row lost its control');
H._setHistoryTab('health');
assert.equal(summaryTag(H._accordionItems([health])), 'div', 'a detail-free row became a button');
assert.equal(
  summaryTag(H._accordionItems([{ ...health, degraded: true }])), 'button',
  'a degraded health row lost its control',
);
console.log('mobile history names ok');
""")


# ── M5: the dialog owns the page scroll while it is open ────────────────────


def test_modal_locks_body_scroll_for_its_lifetime(tmp_path) -> None:
    modal = _read("modal.js")
    assert "setBodyLock" in modal.split("from './utils.js';", 1)[0], (
        "modal.js does not import setBodyLock from utils.js"
    )
    assert "const _MODAL_LOCK_OWNER = 'modal';" in modal
    open_src = modal.split("export function openModal", 1)[1].split(
        "export function closeModal", 1
    )[0]
    close_src = modal.split("export function closeModal", 1)[1].split(
        "export function", 1
    )[0]
    guard = open_src.index("if (!entry) return;")
    assert guard < open_src.index("setBodyLock(_MODAL_LOCK_OWNER, true)"), (
        "the lock must follow the entry guard or a failed open leaks it"
    )
    assert "setBodyLock(_MODAL_LOCK_OWNER, false)" in close_src, (
        "closeModal does not release the dialog's lock"
    )
    assert "document.body" not in modal, "modal.js bypasses the shared lock owner"

    (tmp_path / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    _run_plain_node(tmp_path, _BROWSER_STUB + r"""
const classes = new Set();
document.body = {
  classList: {
    toggle(name, on) { if (on) classes.add(name); else classes.delete(name); },
  },
};
const U = await import('./utils.mjs');
const locked = () => classes.has('overflow-hidden');
assert.equal(locked(), false);
U.setBodyLock('modal', true);
assert.equal(locked(), true, 'the modal owner did not lock the body');
U.setBodyLock('help-panel', true);
assert.equal(locked(), true);
U.setBodyLock('modal', false);
assert.equal(locked(), true, 'closing the modal released another owner\'s lock');
U.setBodyLock('help-panel', false);
assert.equal(locked(), false, 'the body stayed locked after the last owner left');
U.setBodyLock('', true);
assert.equal(locked(), false, 'an empty owner must not lock the body');
console.log('body lock owners ok');
""")


def test_modal_metric_grid_and_header_survive_enlarged_text() -> None:
    """S5-4/S5-5: fixed viewport columns and a px close reserve only work at 16.

    At 200 % text the modal metric row kept 8/4/2 columns while the rem value
    grew past its tile (measured 30/34 px into the next tile at 1024/root32)
    and the header collapsed its title to 0 while the chip ran 34.1 px under
    the close. The fixes are root-relative container steps on #modal-body and
    a rem close reserve. auto-fit is not equivalent: at root16 it changes the
    documented 844/390/768 defaults from 4/2/4 to 7/3/6.
    """
    import re
    from pathlib import Path

    html = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
        encoding="utf-8"
    )
    body = re.search(r"#modal-body\s*\{([^}]*)\}", html).group(1)
    assert "container-type: inline-size" in body, (
        "the modal body is not a container-query owner: " + body
    )

    base = re.search(r"#modal-info > \.grid\s*\{([^}]*)\}", html).group(1)
    assert "minmax(0, 1fr)" in base, "the metric row has no one-column floor"
    assert "auto-fit" not in base, (
        "blanket auto-fit would change the documented 8/4/2 default"
    )
    steps = {
        "14rem": 2,
        "27rem": 4,
        "52rem": 8,
    }
    for width, count in steps.items():
        match = re.search(
            rf"@container\s*\(min-width:\s*{re.escape(width)}\)\s*\{{\s*"
            r"#modal-info > \.grid\s*\{([^}]*)\}",
            html,
        )
        assert match, f"the {width} modal metric step is missing"
        assert f"repeat({count}, minmax(0, 1fr))" in match.group(1), (
            f"the {width} step is not {count} equal tracks: {match.group(1)}"
        )
        assert "auto-fit" not in match.group(1), (
            f"the {width} step uses blanket auto-fit: {match.group(1)}"
        )

    # The value keeps the card's ellipsis guard for pathological digits.
    guard = re.search(r"#modal-info > \.grid > div > div:last-child\s*\{([^}]*)\}", html)
    assert guard and all(
        declaration in guard.group(1)
        for declaration in ("max-width: 100%", "white-space: nowrap", "text-overflow: ellipsis")
    ), "the modal value lost its overflow guard"

    row = re.search(r"\.modal-header-row\s*\{([^}]*)\}", html).group(1)
    assert "flex-wrap: wrap" in row, "the modal header still cannot wrap"
    title = re.search(r"\.modal-header-title\s*\{([^}]*)\}", html).group(1)
    assert "min-width: 10rem" in title, "the title can still collapse to 0"
    panel = re.search(r"#modal-panel\s*\{([^}]*)\}", html).group(1)
    assert "--modal-close-reserve: calc(2.75rem + 0.75rem)" in panel, (
        "the close reserve is not root-relative: " + panel
    )
    desktop_row = re.search(
        r"@media \(min-width: 640px\) \{ \.modal-header-row \{([^}]*)\}", html
    ).group(1)
    assert "var(--modal-close-reserve)" in desktop_row, (
        "the desktop row does not reserve the close box: " + desktop_row
    )
    compact_title = re.search(
        r"\.modal-header-title \{ flex: 1 1 100%;[^}]*\}", html
    ).group(0)
    assert "padding-right: 0" in compact_title, (
        "the compact title pads the whole box instead of only the close's row: "
        + compact_title
    )
    # Only the provider shares the close's top row; the name owns the row
    # below, so the reserve belongs to the nowrap provider group. This keeps
    # the compact name at the panel's full content width instead of a
    # 5-character ellipsis.
    compact_group = re.search(
        r"#modal-title \.modal-provider-group \{[^}]*\}", html
    ).group(0)
    assert "padding-right: var(--modal-close-reserve)" in compact_group, (
        "the compact provider group does not reserve the close box: "
        + compact_group
    )
    compact_panel = re.search(
        r"@media \(max-width: 639px\) \{\s*#modal-panel \{([^}]*)\}", html
    ).group(1)
    assert "calc(min(2.75rem, 44px) + 0.75rem)" in compact_panel, (
        "the compact close reserve is not capped at the 44 px touch target: "
        + compact_panel
    )
    right = re.search(r"\.modal-header-right\s*\{([^}]*)\}", html).group(1)
    assert "flex-shrink: 1" in right and "min-width: 0" in right, (
        "the right cluster still forces the title to 0 instead of wrapping: " + right
    )


# ── Shared contract: the token is declared once, in both themes ─────────────


def test_modal_cap_and_compact_date_sheet_respect_the_safe_area() -> None:
    """S5-2: the cap measured the viewport, not the inset-padded content box.

    ``max-h-[90vh]`` let the panel and its scrollport extend into a top/bottom
    cutout: at 568x320 with a 44 px top inset the panel began at y 6 and the
    close at y 10 while the safe box started at 24. The one padding owner is
    now the same custom property the cap subtracts, and the compact date sheet
    pads its content past the top cutout. Desktop keeps 90vh because min()
    only prefers the inset-aware term when it is smaller.
    """
    import re
    from pathlib import Path

    html = (Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(
        encoding="utf-8"
    )
    modal = re.search(r"#modal\s*\{([^}]*)\}", html).group(1)
    for declaration in (
        "--modal-pad-top: max(0.25rem, var(--safe-top))",
        "--modal-pad-bottom: max(0.25rem, var(--safe-bottom))",
        "padding: var(--modal-pad-top) var(--modal-pad-right) "
        "var(--modal-pad-bottom) var(--modal-pad-left)",
    ):
        assert declaration in modal, f"the modal padding owner is missing `{declaration}`"

    panel = re.search(r"#modal-panel\s*\{([^}]*)\}", html).group(1)
    assert (
        "max-height: min(90vh, calc(100dvh - var(--modal-pad-top) "
        "- var(--modal-pad-bottom)))"
    ) in panel, (
        "the panel cap still reads the raw viewport instead of the padded box: " + panel
    )
    assert "max-h-[90vh]" not in html, (
        "the Tailwind cap is a second, inset-blind owner on #modal-panel"
    )

    desktop = re.search(
        r"@media \(min-width: 640px\) \{\s*#modal \{([^}]*)\}", html
    )
    assert desktop and "--modal-pad-top: max(1rem, var(--safe-top))" in desktop.group(1), (
        "the desktop modal lost its 1rem/safe-area floor"
    )

    sheet = re.search(
        r"\.date-range-popover \{ width: 100%;[^}]*\}", html
    ).group(0)
    assert "padding-top: max(16px, var(--safe-top))" in sheet, (
        "the compact date sheet can still paint its month header under the top cutout: "
        + sheet
    )


def test_threshold_token_has_one_owner_and_no_js_fallback_table() -> None:
    light, dark = _theme_tokens()
    assert light["--color-chart-threshold"] != dark["--color-chart-threshold"], (
        "the threshold marker must be tuned per theme"
    )
    theme = _read("theme.js")
    assert theme.count("--color-chart-threshold") == 1, (
        "the token may be read exactly once, in the one chart palette snapshot"
    )
    plugins = _read("chart-plugins.js")
    assert "#475569" not in plugins and "#b6c2d1" not in plugins, (
        "the threshold colour leaked into a second JS owner"
    )
