"""Round-34 S5 design/accessibility prevention tests (fail on v1.2.9).

Findings, each reproduced on `00e8d29` and fixed by this wave:

* R34-S5-01 — a projected sheet restored focus while its opener was still in
  the `inert` header, so Help and the compact notification sheet closed onto
  `<body>`; the stacked Help-over-modal close had the same failure.
* R34-S5-02 — the first painted header was the unmeasured header: the two
  layout classes landed on separate post-paint frames and the wordmark was
  measured against the fallback font, so a cold 200 %-text load painted
  `219 -> 267 -> 247.8` and a delayed font toggled the wrap after paint.
* R34-S5-03 — the cached pre-metrics fleet sentence was three lines at 200 %
  text while `.header-meta` reserved the normal-text height, so the desktop
  header jumped `191.4 -> 313.4 -> 247.4` before the live count arrived.
* R34-S5-03a — the config answer could paint the schedule alone before the
  registry/fleet existed; in the tight compact header that schedule-only meta
  row was 98 px against the 60 px reservation, so the header grew
  `247.8 -> 285.8 -> 247.8` and the next content moved with it. The tight
  compact header now paints no schedule line, but its text stays in the AX
  copy and the visible Help Cadence section (R35-S5-02), so the first painted
  meta row is the settled one without losing the cadence.
* R34-S5-04 — a compact text-only provider was a shrinkable ellipsis under the
  close reserve; at 320/root32/insets44 the painted name was three glyphs.
* R34X-S5-01 — the modal title branch was chosen only at render: rotating
  320->844 kept the compact logo-only markup (the provider name never
  returned) and 844->320 kept the desktop text truncated in the slot.
* R34X-S5-02 (P4) — the declared metric-compatible fallback face was dead on
  Linux (`local('Arial')` does not resolve), so `system-ui` was measured.

The rendered cases drive real pointer paths and the real tree fixture; the
measurements come from buffered `layout-shift` entries and a per-frame header
trace, not from class-name snapshots. Controls keep the modal card opener, the
datepicker trigger, the root16 reservation, the logo chip, and the desktop
provider name green.

Run:
  python -m pytest scripts/tests/test_round34_s5_prevention.py \
      -c pyproject.toml --confcutdir scripts/tests -q --tb=short
"""
from __future__ import annotations

import contextlib
import pathlib
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tests"))

import _frontend_fixture as ff  # noqa: E402
from _frontend_fixture import (  # noqa: E402
    _NOTIF_SEED,
    DESIGN_MODEL,
    Fixture,
    metrics,
    prepare_design_page,
    providers,
    server_url,
)

FRAMES = r"""
window.__mwShifts = [];
window.__mwFrames = [];
try {
  new PerformanceObserver((list) => {
    for (const e of list.getEntries()) {
      if (e.hadRecentInput) continue;
      // LayoutShift sources are the elements that moved, not the element
      // whose size changed. Attribute each source to the sticky header (and
      // its meta/h1 boxes) so a header-driven shift is separable from
      // asynchronous card/section insertion below it.
      const sources = [...(e.sources || [])].map(s => {
        const n = s.node;
        const inHeader = !!(n && n.nodeType === 1 && n.closest && n.closest('header.float-bar'));
        const inMeta = !!(n && n.nodeType === 1 && n.closest && n.closest('.header-meta'));
        const inH1 = !!(n && n.nodeType === 1 && n.closest && n.closest('.header-home-link h1'));
        return {tag: n && n.nodeType === 1 ? n.tagName : null,
                cls: n && n.nodeType === 1 ? String(n.className || '').slice(0, 60) : null,
                inHeader, inMeta, inH1};
      });
      window.__mwShifts.push({v: e.value, t: e.startTime, sources});
    }
  }).observe({type: 'layout-shift', buffered: true});
} catch (e) {}
(function loop() {
  try {
    const h = document.querySelector('header.float-bar');
    const meta = document.querySelector('.header-meta');
    const h1 = document.querySelector('.header-home-link h1');
    const fleet = document.getElementById('fleet-summary');
    const sch = document.getElementById('schedule-info');
    if (h) window.__mwFrames.push({
      t: Math.round(performance.now() * 10) / 10,
      hh: Math.round(h.getBoundingClientRect().height * 10) / 10,
      meta: meta ? Math.round(meta.getBoundingClientRect().height * 10) / 10 : 0,
      h1h: h1 ? Math.round(h1.getBoundingClientRect().height * 10) / 10 : 0,
      h1cls: h1 ? h1.className : '',
      tight: document.documentElement.classList.contains('header-tight'),
      fleet: fleet ? fleet.textContent.trim() : '',
      fh: fleet ? Math.round(fleet.getBoundingClientRect().height * 10) / 10 : 0,
      clamped: fleet ? fleet.classList.contains('fleet-summary-clamped') : false,
      aria: fleet ? (fleet.getAttribute('aria-label') || '') : '',
      sch: sch ? sch.textContent.trim() : '',
      schDisplay: sch ? getComputedStyle(sch.closest('.header-schedule-group')).display : '',
      fonts: document.fonts ? document.fonts.status : null,
    });
  } catch (e) {}
  if (window.__mwFrames.length < 260) requestAnimationFrame(loop);
})();
"""

# Delay the metrics body in the page, not on the server: the registry answer
# still lands immediately, so the pre-metrics fleet sentence is painted for a
# known window instead of a one-frame race.
DELAY_METRICS = r"""
(() => {
  const native = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const url = typeof input === 'string' ? input : ((input && input.url) || '');
    const pending = native(input, init);
    if (url.includes('/api/metrics')) {
      return pending.then((response) => new Promise((resolve) => {
        setTimeout(() => resolve(response), 900);
      }));
    }
    return pending;
  };
})();
"""

# Force the config paint (schedule) to precede the registry/fleet paint. That
# window is where a schedule-only compact meta row used to grow the header.
DELAY_REGISTRY = r"""
(() => {
  const native = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const url = typeof input === 'string' ? input : ((input && input.url) || '');
    const pending = native(input, init);
    if (url.includes('/api/providers')) {
      return pending.then((response) => new Promise((resolve) => {
        setTimeout(() => resolve(response), 900);
      }));
    }
    return pending;
  };
})();
"""

FONT_REL = "/frontend/fonts/inter-latin-wght-normal.woff2"


class _SlowFontHandler(ff._Handler):
    """The tree server with the real Inter woff2 delayed by 1.5 s."""

    def _index(self):
        raw = super()._index().decode("utf-8")
        return raw.replace(FONT_REL, "/slowfont.woff2").encode("utf-8")

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/slowfont.woff2":
            time.sleep(1.5)
            body = (ROOT / "frontend" / "fonts"
                    / "inter-latin-wght-normal.woff2").read_bytes()
            self._send(200, body, "font/woff2")
            return
        super().do_GET()


@contextlib.contextmanager
def _slow_font_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SlowFontHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def base_url():
    with server_url("MW_S5_R34_URL") as url:
        yield url


def _watch(page):
    """Collect console lines and page errors for the RO/paint assertions."""
    page.on("console", lambda message: page.__dict__.setdefault(
        "_mw_console", []).append(message.text))
    page.on("pageerror", lambda error: page.__dict__.setdefault(
        "_mw_errors", []).append(str(error)))


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1280, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    page._mw_fixture = Fixture(page)
    _watch(page)
    yield page
    context.close()


def _console(page):
    return list(getattr(page, "_mw_console", []))


def _active(page):
    return page.evaluate("""() => {
      const a = document.activeElement;
      return {
        tag: a ? a.tagName : '', id: a ? (a.id || '') : '',
        cls: a ? String(a.className || '') : '',
        inHelp: !!(a && a.closest && a.closest('#help-panel')),
        inNotif: !!(a && a.closest && a.closest('#notif-panel')),
        inModal: !!(a && a.closest && a.closest('#modal')),
        dataRange: a && a.getAttribute ? a.getAttribute('data-range') : null,
        modelKey: a && a.closest ? (a.closest('[data-model-key]')?.dataset.modelKey || null) : null,
      };
    }""")


def _close_hit(page):
    return page.evaluate("""() => {
      const close = document.getElementById('modal-close');
      const r = close.getBoundingClientRect();
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return {hit: hit ? (hit.id || hit.tagName) : null,
              close: {left: r.left, right: r.right, top: r.top, bottom: r.bottom}};
    }""")


def _open_model(page, key):
    page.evaluate("""(key) => {
      const card = [...document.querySelectorAll('[data-model-key]')]
        .find(el => el.dataset.modelKey === key);
      card.querySelector('.card-open').click();
    }""", key)
    page.wait_for_selector("#modal:not(.hidden)", timeout=15000)
    page.wait_for_timeout(400)


def _active_key(page):
    return page.evaluate("""() => {
      const el = document.activeElement;
      return el ? (el.getAttribute('data-focus-key') || el.id || el.tagName) : null;
    }""")


def _provider_box(page):
    return page.evaluate("""() => {
      const title = document.getElementById('modal-title');
      const text = title.querySelector('.provider-name-text');
      const logo = title.querySelector('.provider-logo');
      return {
        titleWide: title.classList.contains('provider-wide'),
        slot: title.dataset.providerSlot || null,
        text: text ? text.textContent : null,
        textCw: text ? text.clientWidth : 0,
        textSw: text ? text.scrollWidth : 0,
        logo: !!logo,
        linkText: title.textContent.replace(/\\s+/g, ' ').trim(),
      };
    }""")


def _trace(page):
    return page.evaluate("""() => {
      const shifts = window.__mwShifts || [];
      const attributed = (key) => shifts
        .filter(e => (e.sources || []).some(s => s[key]))
        .reduce((sum, e) => sum + e.v, 0);
      return {
        frames: window.__mwFrames || [],
        // Page-wide CLS is recorded for the diagnosis message only: the
        // fixture inserts cards/sections asynchronously below the header, and
        // that shift is a different contract (fleet S5-03 measured ~0.17 at
        // root16). The header contract is the attributed value below.
        cls: shifts.reduce((sum, e) => sum + e.v, 0),
        header_cls: attributed('inHeader'),
        meta_cls: attributed('inMeta'),
        h1_cls: attributed('inH1'),
        shifts,
      };
    }""")


def _first_and_final(trace, key="hh"):
    frames = [f for f in trace["frames"] if f.get("hh", 0) > 0]
    assert frames, "the frame trace never saw a painted header"
    final = frames[-1]
    first = frames[0]
    return first, final


def _cold_frames(browser, url, width, height, *, root=None, insets=(0, 0, 0, 0),
                 delay_metrics=False, delay_registry=False, init_script=""):
    """Open a cold page with the root applied before the first paint."""
    context = browser.new_context(
        viewport={"width": width, "height": height}, service_workers="block")
    page = context.new_page()
    page._mw_fixture = Fixture(page)
    _watch(page)
    page.add_init_script(FRAMES)
    if delay_metrics:
        page.add_init_script(DELAY_METRICS)
    if delay_registry:
        page.add_init_script(DELAY_REGISTRY)
    if init_script:
        page.add_init_script(init_script)
    cdp = context.new_cdp_session(page)
    cdp.send("Emulation.setSafeAreaInsetsOverride", {
        "insets": {"top": insets[0], "right": insets[1],
                   "bottom": insets[2], "left": insets[3]},
    })

    def handler(route):
        response = route.fetch()
        body = response.text()
        if root is not None:
            # Before the head script, so the boot's getComputedStyle sees it.
            body = body.replace(
                "<head>",
                f"<head><style>html{{font-size:{root}px}}</style>", 1)
        route.fulfill(response=response, body=body)

    page.route(url.rstrip("/") + "/", handler)
    page.goto(url.rstrip("/") + "/", wait_until="domcontentloaded")
    page.wait_for_selector("[data-model-key]", timeout=20000)
    return context, page


# ── R34-S5-01: one close/focus owner ────────────────────────────────────────

def test_round34_help_close_returns_focus_to_the_header_opener(page, base_url):
    """Pre-fix: the focus call ran while the header was inert and landed on BODY."""
    prepare_design_page(page, base_url, 1280, 900)
    page.click("#help-btn")
    page.wait_for_timeout(700)
    assert page.evaluate(
        "() => !!document.activeElement.closest('#help-panel')")
    page.click("#help-panel .help-close-btn")
    page.wait_for_timeout(800)
    active = _active(page)
    assert active["id"] == "help-btn", active
    assert not active["inHelp"], active


def test_round34_compact_notification_sheet_close_returns_focus(page, base_url):
    """Pre-fix: the 320/root32 sheet's inert-header focus call no-ops."""
    prepare_design_page(page, base_url, 320, 568, root=32,
                        insets=(44, 44, 44, 44))
    page.click("#notify-btn")
    page.wait_for_timeout(700)
    assert page.evaluate(
        "() => !!document.activeElement.closest('#notif-panel')")
    page.locator("#notif-panel .notif-close-btn:visible").first.click()
    page.wait_for_timeout(800)
    active = _active(page)
    assert active["id"] == "notify-btn", active
    assert not active["inNotif"], active


def test_round34_model_modal_close_returns_focus_to_the_card(page, base_url):
    """Control: the modal's close order was already correct."""
    prepare_design_page(page, base_url, 1280, 900)
    # A real pointer focuses the opener before the click; a programmatic click
    # leaves activeElement on <body>, which is not a card return target.
    page.click(f'[data-model-key="{DESIGN_MODEL}"] .card-open')
    page.wait_for_selector("#modal:not(.hidden)", timeout=15000)
    page.wait_for_timeout(400)
    page.click("#modal-close")
    page.wait_for_timeout(700)
    active = _active(page)
    assert "card-open" in active["cls"], active
    assert active["modelKey"] == DESIGN_MODEL, active


def test_round34_datepicker_escape_returns_focus_to_the_trigger(page, base_url):
    """Control: the date popover releases its projection before focusing."""
    prepare_design_page(page, base_url, 1280, 900)
    _open_model(page, DESIGN_MODEL)
    page.click('#modal [data-range="custom"]')
    page.wait_for_selector(".date-range-popover", timeout=10000)
    page.wait_for_timeout(350)
    page.keyboard.press("Escape")
    page.wait_for_timeout(500)
    active = _active(page)
    assert active["dataRange"] == "custom", active
    assert active["inModal"], active


def test_round34_stacked_help_close_lands_inside_the_exposed_modal(page, base_url):
    """Pre-fix: the latent stack closed onto BODY and the next Tab restarted.

    No current pointer path nests two pre-existing dialogs (the modal scrim
    covers the header), so this removes only the already-projected header
    ``inert`` and invokes the real Help control; the projection is untouched.
    """
    prepare_design_page(page, base_url, 1280, 900)
    _open_model(page, DESIGN_MODEL)
    page.evaluate("""() => {
      document.querySelector('header.float-bar').removeAttribute('inert');
      document.getElementById('help-btn').focus();
      document.getElementById('help-btn').click();
    }""")
    page.wait_for_timeout(700)
    page.click("#help-panel .help-close-btn")
    page.wait_for_timeout(800)
    active = _active(page)
    assert active["inModal"], active
    page.keyboard.press("Tab")
    page.wait_for_timeout(150)
    assert _active(page)["inModal"], _active(page)


# ── R34-S5-02: pre-paint, font-stable initial header ───────────────────────

@pytest.mark.parametrize("width,height", [(390, 844), (360, 640), (320, 568)])
def test_round34_cold_first_paint_header_equals_the_settled_header(
        browser, base_url, width, height):
    """Pre-fix: the header paints 219 -> 267 -> 247.8 with attributed CLS
    0.079-0.129. The page-wide CLS is not this test's contract: the fixture's
    cards/sections are inserted asynchronously below the header and can add a
    late main-only shift (0.0754 at 320, two equal 0.0377 insertions) even
    while the header is stable. Assert the attributed header/meta/h1 CLS and
    the settled heights instead.
    """
    context, page = _cold_frames(
        browser, base_url, width, height, root=32, insets=(44, 44, 44, 44))
    try:
        page.wait_for_timeout(1900)
        trace = _trace(page)
        frames = [f for f in trace["frames"] if f["hh"] > 0]
        first, final = _first_and_final(trace)
        context_msg = {"page_cls": trace["cls"], "header_cls": trace["header_cls"],
                       "meta_cls": trace["meta_cls"], "h1_cls": trace["h1_cls"],
                       "shifts": trace["shifts"]}
        assert trace["header_cls"] < 0.05, context_msg
        assert trace["meta_cls"] < 0.05, context_msg
        assert abs(first["hh"] - final["hh"]) <= 1, (first, final, context_msg)
        assert abs(first["meta"] - final["meta"]) <= 1, (first, final, context_msg)
        assert abs(first["h1h"] - final["h1h"]) <= 1, (first, final, context_msg)
        assert max(f["hh"] for f in frames) <= final["hh"] + 1, context_msg
        assert max(f["meta"] for f in frames) <= final["meta"] + 1, context_msg
        assert max(f["h1h"] for f in frames) <= final["h1h"] + 1, context_msg
        assert first["tight"] == final["tight"], (first, final)
        errors = list(getattr(page, "_mw_errors", []))
        assert not errors, errors
    finally:
        context.close()


def test_round34_compact_tight_schedule_stays_available(browser, base_url):
    """The tight compact cadence line is decorative, not lost.

    The config answer can land before the registry, and at 320/root32 the
    schedule-only meta row was 98 px against the 60 px reservation
    (header 247.8 -> 285.8 -> 247.8). The visible group stays hidden so the
    first painted header is the settled one, but the same text is always in
    `#schedule-a11y` (the AX surface) and in the Help Cadence section (the
    visible, keyboard-reachable surface); `display:none` alone is not enough.
    """
    context, page = _cold_frames(
        browser, base_url, 320, 568, root=32, insets=(44, 44, 44, 44),
        delay_registry=True)
    try:
        page.wait_for_timeout(1900)
        trace = _trace(page)
        frames = [f for f in trace["frames"] if f["hh"] > 0]
        assert frames, "the frame trace never saw a painted header"
        assert any(f["sch"] for f in frames), (
            "the config answer never painted the schedule")
        assert all(f["schDisplay"] == "none" for f in frames if f["sch"]), (
            [(f["t"], f["sch"], f["schDisplay"]) for f in frames if f["sch"]])
        final = frames[-1]
        assert abs(final["hh"] - 247.8) <= 1, final
        assert abs(final["meta"] - 60) <= 1, final
        assert max(f["hh"] for f in frames) <= final["hh"] + 1, trace["frames"]
        assert max(f["meta"] for f in frames) <= final["meta"] + 1, trace["frames"]
        assert trace["header_cls"] < 0.05, {
            "page_cls": trace["cls"], "header_cls": trace["header_cls"],
            "shifts": trace["shifts"]}
        a11y = page.text_content("#schedule-a11y").strip()
        assert "Health:" in a11y and "Bench:" in a11y, a11y
        assert page.get_attribute("#schedule-info", "title") == a11y
        page.click("#help-btn")
        page.wait_for_selector("#help-panel.open", timeout=10000)
        page.wait_for_timeout(350)
        cadence = page.locator('[data-section="legend-cadence"] .acc-body')
        assert cadence.is_visible(), "the cadence has no visible Help surface"
        assert page.inner_text("#schedule-help").strip() == a11y
    finally:
        context.close()


def test_round34_chrome_boot_is_a_head_blocking_owner():
    """The classes must be on the document before the body can paint.

    An end-of-body external script is fetched after the parser has produced
    paintable content; Chromium painted the unclassed header before that script
    ran at 390/root32. The head script has no body to paint yet, and the CSS
    wrap rule makes the wordmark geometry independent of the later measured
    class.
    """
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    boot = html.find("js/chrome-boot.js")
    assert boot != -1, "index.html no longer loads the pre-paint boot"
    assert boot < html.find("</head>"), "the boot must run in the head"
    assert "html.header-large-text #repo-link + a h1" in html
    utils = (ROOT / "frontend" / "js" / "utils.js").read_text(encoding="utf-8")
    assert "__MW_CHROME_BOOT__" in utils
    assert "_publishChromeMetrics(header, footer, false)" in utils


def test_round34_delayed_font_never_rewraps_the_painted_header(browser):
    """Pre-fix: fallback measured a wrap, the loaded font removed it 1.5 s in."""
    with _slow_font_url() as url:
        context, page = _cold_frames(
            browser, url, 320, 568, root=32, insets=(0, 0, 0, 0))
        try:
            page.wait_for_timeout(2400)
            trace = _trace(page)
            frames = [f for f in trace["frames"] if f["hh"] > 0]
            first, final = _first_and_final(trace)
            context_msg = {"page_cls": trace["cls"], "header_cls": trace["header_cls"],
                           "meta_cls": trace["meta_cls"], "shifts": trace["shifts"]}
            assert trace["header_cls"] < 0.05, context_msg
            assert trace["meta_cls"] < 0.05, context_msg
            assert abs(first["hh"] - final["hh"]) <= 1, (first, final, context_msg)
            # The painted line count (h1 height) is the visible wrap state; the
            # class may be recorded later without changing the geometry.
            assert abs(first["h1h"] - final["h1h"]) <= 1, (first, final, context_msg)
            assert max(f["hh"] for f in frames) <= final["hh"] + 1, context_msg
            assert max(f["h1h"] for f in frames) <= final["h1h"] + 1, context_msg
            page.wait_for_function(
                "() => document.fonts.status === 'loaded'", timeout=8000)
        finally:
            context.close()


def test_round34_normal_root_compact_wordmark_is_settled_at_first_paint(
        browser, base_url):
    """Pre-fix: 320/root16 flipped to ``wordmark-wrap`` on fonts.ready after
    the first paint, changing the h1 line box 24 -> 19.2."""
    context, page = _cold_frames(
        browser, base_url, 320, 568, root=16, insets=(44, 44, 44, 44))
    try:
        page.wait_for_timeout(1900)
        trace = _trace(page)
        first, final = _first_and_final(trace)
        assert first["h1cls"] == final["h1cls"], (first, final)
        assert abs(first["h1h"] - final["h1h"]) <= 1, (first, final)
        assert abs(final["h1h"] - 24) <= 1, final
        assert abs(first["hh"] - final["hh"]) <= 1, (first, final)
        assert trace["header_cls"] < 0.05, trace["header_cls"]
    finally:
        context.close()


# ── R34-S5-03: the fleet transient cannot reflow the 200 % header ──────────

def _fleet_case(browser, url, width, height, root, insets):
    return _cold_frames(browser, url, width, height, root=root,
                        insets=insets, delay_metrics=True)


def _fleet_frames(trace):
    """Frames where the pre-metrics no-results sentence is painted."""
    return [f for f in trace["frames"]
            if f["hh"] > 0 and "no results yet" in f["fleet"]]


def test_round34_desktop_large_text_fleet_transient_cannot_grow_the_header(
        browser, base_url):
    """Pre-fix: meta 42 -> 164 -> 98, header 191.4 -> 313.4 -> 247.4."""
    context, page = _fleet_case(
        browser, base_url, 640, 900, 32, (44, 44, 44, 44))
    try:
        page.wait_for_timeout(1900)
        trace = _trace(page)
        frames = [f for f in trace["frames"] if f["hh"] > 0]
        assert frames, "the frame trace never saw a painted header"
        transient = _fleet_frames(trace)
        assert transient, "the metrics delay never painted the pre-metrics state"
        for frame in transient:
            assert frame["clamped"], frame
            assert frame["aria"] == frame["fleet"], frame
            assert frame["fh"] <= 33.4, frame
        final = frames[-1]
        assert "online" in final["fleet"] and not final["clamped"], final
        assert max(f["meta"] for f in frames) <= final["meta"] + 1, (
            max(f["meta"] for f in frames), final["meta"])
        assert max(f["hh"] for f in frames) <= final["hh"] + 1, (
            max(f["hh"] for f in frames), final["hh"])
        assert trace["header_cls"] < 0.05, {
            "page_cls": trace["cls"], "header_cls": trace["header_cls"],
            "shifts": trace["shifts"]}
        assert trace["meta_cls"] < 0.05, trace["meta_cls"]
        assert not getattr(page, "_mw_errors", []), page._mw_errors
    finally:
        context.close()


def test_round34_compact_large_text_fleet_transient_cannot_grow_the_header(
        browser, base_url):
    """Pre-fix: meta 60 -> 96 -> 60, header 247.8 -> 283.8 -> 247.8."""
    context, page = _fleet_case(
        browser, base_url, 320, 568, 32, (44, 44, 44, 44))
    try:
        page.wait_for_timeout(1900)
        trace = _trace(page)
        frames = [f for f in trace["frames"] if f["hh"] > 0]
        assert frames, "the frame trace never saw a painted header"
        transient = _fleet_frames(trace)
        assert transient, "the metrics delay never painted the pre-metrics state"
        for frame in transient:
            assert frame["clamped"], frame
            assert frame["aria"] == frame["fleet"], frame
            assert frame["fh"] <= 33.4, frame
        final = frames[-1]
        assert "online" in final["fleet"] and not final["clamped"], final
        assert max(f["meta"] for f in frames) <= final["meta"] + 1, (
            max(f["meta"] for f in frames), final["meta"])
        assert max(f["hh"] for f in frames) <= final["hh"] + 1, (
            max(f["hh"] for f in frames), final["hh"])
        assert trace["header_cls"] < 0.05, {
            "page_cls": trace["cls"], "header_cls": trace["header_cls"],
            "shifts": trace["shifts"]}
        assert trace["meta_cls"] < 0.05, trace["meta_cls"]
    finally:
        context.close()


@pytest.mark.parametrize("width,height,expected_header,expected_meta", [
    (640, 900, 129, 42),
    (320, 568, 195, 60),
])
def test_round34_normal_root_header_reservation_keeps_its_old_geometry(
        browser, base_url, width, height, expected_header, expected_meta):
    """Control: the large-text clamp and reservation do not move root16."""
    context, page = _fleet_case(
        browser, base_url, width, height, 16, (44, 44, 44, 44))
    try:
        page.wait_for_timeout(1900)
        trace = _trace(page)
        frames = [f for f in trace["frames"] if f["hh"] > 0]
        transient = _fleet_frames(trace)
        assert transient, "the metrics delay never painted the pre-metrics state"
        for frame in transient:
            assert not frame["clamped"], frame
            assert frame["aria"] == frame["fleet"], frame
        final = frames[-1]
        assert abs(final["hh"] - expected_header) <= 1, final
        assert abs(final["meta"] - expected_meta) <= 1, final
    finally:
        context.close()


@pytest.mark.parametrize("root,rows", [
    # R35-S5-01: the reservation is the conservative three-row desktop worst
    # case at every large root. The old root-only 2/3 split let a legal long
    # cadence or a mixed fleet paint a row after first paint.
    (24, 3), (26, 3), (27.2, 3), (27.3, 3), (27.5, 3), (27.9, 3),
    (28, 3), (30, 3), (32, 3),
])
def test_round34_desktop_large_text_meta_reserves_its_actual_rows(
        browser, base_url, root, rows):
    """The desktop meta reserves the three-row worst case at every large root.

    Pre-fix the 3.0625rem cap reserved three rows at every large root, so
    640/root24-26 carried 73.5/79.6 px for 50/54 px of settled content. The
    2/3 split then missed the schedule-text wrap (a legal 1h 30m cadence wraps
    at 640/root24) and grew the header after first paint. The reservation is
    now the measured worst case (two schedule rows + one fleet row), not a
    root-only line count."""
    context, page = _cold_frames(
        browser, base_url, 640, 900, root=root, insets=(44, 44, 44, 44))
    try:
        page.wait_for_timeout(1900)
        trace = _trace(page)
        frames = [f for f in trace["frames"] if f["hh"] > 0]
        assert frames, "the frame trace never saw a painted header"
        first, final = _first_and_final(trace)
        expected = rows * root + 2
        assert abs(final["meta"] - expected) <= 1, (root, rows, final)
        assert abs(first["meta"] - final["meta"]) <= 1, (root, first, final)
        assert abs(first["hh"] - final["hh"]) <= 1, (root, first, final)
        assert max(f["meta"] for f in frames) <= final["meta"] + 1, (
            max(f["meta"] for f in frames), final["meta"])
        assert max(f["hh"] for f in frames) <= final["hh"] + 1, (
            max(f["hh"] for f in frames), final["hh"])
        meta = page.evaluate("""() => {
          const el = document.querySelector('.header-meta');
          return {scroll: el.scrollHeight, client: el.clientHeight};
        }""")
        assert meta["scroll"] <= meta["client"] + 1, meta
        # The bounded geometry above is the contract. `header_cls` still counts
        # intra-meta span text moving on a subpixel boundary (0.0003-0.018
        # observed while both boxes stay first==final), so exact zero is not a
        # stable gate; use the same header bound as the rest of the module.
        assert trace["header_cls"] < 0.05, (root, trace["header_cls"])
    finally:
        context.close()


# ── R34-S5-04: compact text-only provider keeps its full identity ───────────

def _text_only_providers():
    body = providers()
    body["Autoloops"]["logo"] = ""
    body["P"]["logo"] = ""
    body["Anthropic"] = {
        "api_url": "https://anthropic.example", "logo": "",
        "title": "Anthropic",
        "models": [{"id": "Anthropic::claude-sonnet", "provider": "Anthropic",
                    "model_id": "claude-sonnet", "name": "Claude Sonnet"}],
    }
    body["Alibaba Cloud Model Studio"] = {
        "api_url": "https://alibaba.example", "logo": "",
        "title": "Alibaba Cloud Model Studio",
        "models": [{"id": "Alibaba Cloud Model Studio::qwen", "provider":
                    "Alibaba Cloud Model Studio", "model_id": "qwen",
                    "name": "Qwen Max"}],
    }
    # 121 px at the compact 12 px meta text: it fits the 360 px close-reserved
    # slot but not the 320 px one, so it is the same-compact refit control.
    body["Cohere"] = {
        "api_url": "https://cohere.example", "logo": "",
        "title": "Cohere",
        "models": [{"id": "Cohere::command-r", "provider": "Cohere",
                    "model_id": "command-r", "name": "Command R"}],
    }
    return body


def _provider_page(browser, base_url, width, height, providers_body, key):
    context = browser.new_context(
        viewport={"width": width, "height": height}, service_workers="block")
    page = context.new_page()
    fixture = Fixture(page, init_script=_NOTIF_SEED)
    fixture.set_registry(providers_body, metrics())
    prepare_design_page(page, base_url, width, height, root=32,
                        insets=(44, 44, 44, 44))
    _open_model(page, key)
    return context, page


@pytest.mark.parametrize("width,height", [(320, 568), (360, 640)])
def test_round34_compact_text_only_provider_paints_its_full_name(
        browser, base_url, width, height):
    """Pre-fix: 320 painted ``Aut…`` (106/170); 360 painted ``Autolo…``."""
    context, page = _provider_page(
        browser, base_url, width, height, _text_only_providers(), DESIGN_MODEL)
    try:
        box = _provider_box(page)
        assert box["titleWide"], box
        assert box["text"] == "Autoloops", box
        assert box["textCw"] >= box["textSw"], box
        assert _close_hit(page)["hit"] == "modal-close", _close_hit(page)
    finally:
        context.close()


def test_round34_compact_long_text_provider_gets_a_readable_prefix(
        browser, base_url):
    """The measured wide row keeps the long name readable, not ``Alib…``."""
    context, page = _provider_page(
        browser, base_url, 320, 568, _text_only_providers(),
        "Anthropic::claude-sonnet")
    try:
        box = _provider_box(page)
        assert box["titleWide"], box
        assert box["text"] == "Anthropic", box
        assert box["textCw"] >= box["textSw"], box
        assert _close_hit(page)["hit"] == "modal-close"
    finally:
        context.close()


def test_round34_compact_overlong_provider_keeps_a_readable_prefix(
        browser, base_url):
    """A name wider than the full row must not collapse back to three glyphs."""
    context, page = _provider_page(
        browser, base_url, 320, 568, _text_only_providers(),
        "Alibaba Cloud Model Studio::qwen")
    try:
        box = _provider_box(page)
        assert box["titleWide"], box
        assert box["text"] == "Alibaba Cloud Model Studio", box
        assert box["textCw"] > 160, box
        assert box["textSw"] > box["textCw"], box
        assert _close_hit(page)["hit"] == "modal-close"
    finally:
        context.close()


def test_round34_logo_and_desktop_provider_identity_are_controls(
        browser, base_url):
    """Controls: a logo stays the compact chip; desktop text is full."""
    context = browser.new_context(
        viewport={"width": 320, "height": 568}, service_workers="block")
    page = context.new_page()
    Fixture(page)
    try:
        prepare_design_page(page, base_url, 320, 568, root=32,
                            insets=(44, 44, 44, 44))
        _open_model(page, DESIGN_MODEL)
        box = _provider_box(page)
        assert box["logo"] and box["text"] is None, box
        assert not box["titleWide"], box
        assert _close_hit(page)["hit"] == "modal-close"
    finally:
        context.close()

    context = browser.new_context(
        viewport={"width": 640, "height": 900}, service_workers="block")
    page = context.new_page()
    fixture = Fixture(page)
    fixture.set_registry(_text_only_providers(), metrics())
    try:
        prepare_design_page(page, base_url, 640, 900, root=32,
                            insets=(44, 44, 44, 44))
        _open_model(page, DESIGN_MODEL)
        box = _provider_box(page)
        assert box["text"] == "Autoloops", box
        assert box["textCw"] >= box["textSw"], box
        assert not box["titleWide"], box
    finally:
        context.close()


# ── R34X-S5-01: the provider title follows a viewport crossing ─────────────

def _resize_modal(page, width, height):
    page.set_viewport_size({"width": width, "height": height})
    page.wait_for_timeout(500)
    errors = list(getattr(page, "_mw_errors", []))
    assert not errors, errors
    loops = [line for line in _console(page)
             if "ResizeObserver loop completed" in line]
    assert not loops, loops


def _rotate(page, width, height):
    _resize_modal(page, width, height)


def test_round34_modal_provider_title_follows_both_viewport_directions(
        browser, base_url):
    """Pre-fix: 320->844 kept 106 px text; 844->320 kept the desktop branch."""
    context, page = _provider_page(
        browser, base_url, 320, 568, _text_only_providers(), DESIGN_MODEL)
    try:
        compact = _provider_box(page)
        assert compact["titleWide"], compact
        assert compact["textCw"] >= compact["textSw"], compact
        _rotate(page, 844, 390)
        desktop = _provider_box(page)
        assert desktop["text"] == "Autoloops", desktop
        assert desktop["textCw"] >= desktop["textSw"], desktop
        assert not desktop["titleWide"], desktop
        _rotate(page, 320, 568)
        back = _provider_box(page)
        assert back["titleWide"], back
        assert back["text"] == "Autoloops", back
        assert back["textCw"] >= back["textSw"], back
        assert _close_hit(page)["hit"] == "modal-close", _close_hit(page)
    finally:
        context.close()


def test_round34_modal_provider_refits_across_a_same_compact_resize(
        browser, base_url):
    """Pre-fix: 360->320 kept the 121 px slot and painted ``Coh…``; the
    reverse kept ``provider-wide`` and an unnecessary row with slot 106."""
    context, page = _provider_page(
        browser, base_url, 360, 640, _text_only_providers(),
        "Cohere::command-r")
    try:
        fresh = _provider_box(page)
        assert not fresh["titleWide"], fresh
        assert fresh["textCw"] >= fresh["textSw"], fresh
        page.focus("#modal-title .provider-link")
        assert _active_key(page) == "prov:Cohere"
        _resize_modal(page, 320, 568)
        narrow = _provider_box(page)
        assert narrow["titleWide"], narrow
        assert narrow["text"] == "Cohere", narrow
        assert narrow["textCw"] >= narrow["textSw"], narrow
        assert int(narrow["slot"]) < int(fresh["slot"]), (narrow, fresh)
        assert _active_key(page) == "prov:Cohere"
        _resize_modal(page, 360, 640)
        back = _provider_box(page)
        assert not back["titleWide"], back
        assert back["textCw"] >= back["textSw"], back
        assert abs(int(back["slot"]) - int(fresh["slot"])) <= 1, (back, fresh)
        assert _active_key(page) == "prov:Cohere"
        assert _close_hit(page)["hit"] == "modal-close", _close_hit(page)
    finally:
        context.close()


def test_round34_modal_provider_class_is_cleared_by_a_wider_reopen(
        browser, base_url):
    """Pre-fix: close at 320 left ``provider-wide`` and slot 106; reopening at
    360 kept the provider on its own row."""
    context, page = _provider_page(
        browser, base_url, 320, 568, _text_only_providers(),
        "Cohere::command-r")
    try:
        narrow = _provider_box(page)
        assert narrow["titleWide"], narrow
        page.click("#modal-close")
        page.wait_for_function(
            "() => document.getElementById('modal').classList.contains('hidden')",
            timeout=5000)
        _resize_modal(page, 360, 640)
        _open_model(page, "Cohere::command-r")
        reopened = _provider_box(page)
        assert not reopened["titleWide"], reopened
        assert reopened["textCw"] >= reopened["textSw"], reopened
        assert int(reopened["slot"]) > int(narrow["slot"]), (reopened, narrow)
        assert _close_hit(page)["hit"] == "modal-close", _close_hit(page)
    finally:
        context.close()


def test_round34_logo_provider_title_returns_after_a_rotation(
        browser, base_url):
    """Pre-fix: 320->844 kept the compact logo-only markup, losing the name."""
    context = browser.new_context(
        viewport={"width": 320, "height": 568}, service_workers="block")
    page = context.new_page()
    Fixture(page)
    try:
        prepare_design_page(page, base_url, 320, 568, root=32,
                            insets=(44, 44, 44, 44))
        _open_model(page, DESIGN_MODEL)
        compact = _provider_box(page)
        assert compact["logo"] and compact["text"] is None, compact
        _rotate(page, 844, 390)
        desktop = _provider_box(page)
        assert desktop["text"] == "Autoloops", desktop
        assert desktop["textCw"] >= desktop["textSw"], desktop
        _rotate(page, 320, 568)
        back = _provider_box(page)
        assert back["logo"] and back["text"] is None, back
        assert _close_hit(page)["hit"] == "modal-close", _close_hit(page)
    finally:
        context.close()


# ── R34X-S5-02: the declared fallback face is real and metric-compatible ────

def test_round34_fallback_face_declares_a_resolving_linux_clone():
    """Pre-fix: `local('Arial')` alone did not resolve; system-ui was used."""
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    face = html.split("@font-face{font-family:'Inter Fallback';", 1)[1].split("}", 1)[0]
    assert "local('Liberation Sans')" in face, face
    assert "size-adjust:107.40%" in face, face


def test_round34_font_policy_is_optional_and_preloaded():
    """`swap` repainted the header when the woff2 arrived after first paint."""
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "font-display:optional" in html
    assert "font-display:swap" not in html
    assert ('rel="preload" href="__STATIC_PREFIX__/fonts/'
            'inter-latin-wght-normal.woff2" as="font"') in html


def test_round34_fallback_face_resolves_and_tracks_inter_width(page, base_url):
    """The fallback face must be usable and within the metric budget."""
    page.goto(base_url.rstrip("/") + "/", wait_until="domcontentloaded")
    page.wait_for_selector("[data-model-key]", timeout=20000)
    data = page.evaluate("""() => {
      const canvas = document.createElement('canvas').getContext('2d');
      const width = (family) => {
        canvas.font = '32px "' + family + '"';
        return canvas.measureText('ModelWatcher').width;
      };
      return {
        resolves: document.fonts.check('32px "Inter Fallback"'),
        fallback: width('Inter Fallback'),
        inter: width('Inter'),
      };
    }""")
    assert data["resolves"], data
    drift = abs(data["fallback"] - data["inter"]) / data["inter"]
    assert drift <= 0.05, (drift, data)
