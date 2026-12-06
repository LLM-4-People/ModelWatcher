"""Round-35 S5 prevention: header reservation, cadence, wordmark, toast, ring.

Each case fails on the v1.2.10 tree and passes with the owner-level fix wave:

* R35-S5-01 — the header meta reservation is a fixed box sized from the
  settled worst case (three desktop rows / one clamped fleet row), so first
  paint equals the settled header for a legal mixed fleet and a legal 1h 30m
  cadence.
* R35-S5-02 — the cadence text stays in the AX tree at 200 % text and the Help
  panel carries a visible copy of the same text.
* R35-S5-03 — 320/root44 first paint equals the settled wordmark after Inter.
* R35-S5-06 — the 275 % wordmark breaks at its camel boundary, not mid-word.
* R35-S5-04 — the 275 % + 44 px inset toast tray keeps a usable 96 px floor.
* R35-S5-05 — the provider focus ring is inset inside the title clip.

Run:
  python -m pytest scripts/tests/test_round35_s5_prevention.py -q
"""
from __future__ import annotations

import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "tests"))

import _frontend_fixture as ff  # noqa: E402
from _frontend_fixture import Fixture, server_url  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

FRAMES = r"""
window.__r35Shifts = [];
window.__r35Frames = [];
try {
  new PerformanceObserver((list) => {
    for (const e of list.getEntries()) {
      if (e.hadRecentInput) continue;
      window.__r35Shifts.push({v: e.value, t: e.startTime});
    }
  }).observe({type: 'layout-shift', buffered: true});
} catch (e) {}
(function loop() {
  try {
    const h = document.querySelector('header.float-bar');
    const meta = document.querySelector('.header-meta');
    const h1 = document.querySelector('.header-home-link h1');
    const main = document.querySelector('main');
    if (h) window.__r35Frames.push({
      t: Math.round(performance.now() * 10) / 10,
      hh: +(h.getBoundingClientRect().height.toFixed(1)),
      meta: meta ? +(meta.getBoundingClientRect().height.toFixed(1)) : 0,
      mainTop: main ? +(main.getBoundingClientRect().top.toFixed(1)) : 0,
      h1h: h1 ? +(h1.getBoundingClientRect().height.toFixed(1)) : 0,
    });
  } catch (e) {}
  if (window.__r35Frames.length < 240) requestAnimationFrame(loop);
})();
"""


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True)
        try:
            yield instance
        finally:
            instance.close()


def _cold(browser, url, width, height, root, insets, *, cfg=None,
          registry=None, block_font=False, notif=False):
    context = browser.new_context(viewport={"width": width, "height": height},
                                  service_workers="block")
    page = context.new_page()
    fx = Fixture(page, init_script=ff._NOTIF_SEED if notif else None)
    if registry is not None:
        fx.set_registry(*registry)
    page.add_init_script(FRAMES)
    cdp = context.new_cdp_session(page)
    cdp.send("Emulation.setSafeAreaInsetsOverride", {
        "insets": {"top": insets[0], "right": insets[1],
                   "bottom": insets[2], "left": insets[3]}})
    if block_font:
        page.route("**/fonts/inter-latin-wght-normal.woff2",
                   lambda r: r.abort("failed"))
    saved = {k: ff.CONFIG.get(k) for k in (cfg or {})}
    if cfg:
        ff.CONFIG.update(cfg)
    try:
        def handler(route):
            resp = route.fetch()
            body = resp.text().replace(
                "<head>", f"<head><style>html{{font-size:{root}px}}</style>", 1)
            route.fulfill(response=resp, body=body)

        page.route(url.rstrip("/") + "/", handler)
        page.goto(url.rstrip("/") + "/", wait_until="domcontentloaded")
        page.wait_for_selector("[data-model-key]", state="attached", timeout=30000)
    finally:
        for k, v in saved.items():
            ff.CONFIG[k] = v
    return context, page, fx


def _trace(page):
    return page.evaluate("""() => {
      const shifts = window.__r35Shifts || [];
      return {frames: window.__r35Frames || [],
              cls: shifts.reduce((a, e) => a + e.v, 0)};
    }""")


def _first_final(trace):
    frames = [f for f in trace["frames"] if f["hh"] > 0]
    assert frames, "the frame trace never saw a painted header"
    return frames[0], frames[-1], frames


def _multi_status_registry():
    prov = ff.providers()
    met = ff.metrics()
    live = [e["id"] for p in prov.values() for e in p["models"]
            if not e.get("archived")]
    states = ["online", "online", "degraded", "degraded", "degraded",
              "error", "error", "testing", "online"]
    for key, st in zip(live, states, strict=True):
        met[key]["status"] = "online" if st == "testing" else st
        met[key]["testing"] = st == "testing"
        met[key]["testing_type"] = "benchmark" if st == "testing" else None
        met[key]["last_test"]["degraded"] = st == "degraded"
    return prov, met


@pytest.mark.parametrize("width,height,root,insets", [
    (320, 568, 32, (0, 0, 0, 0)),
    (320, 568, 32, (44, 44, 44, 44)),
    (640, 900, 44, (44, 44, 44, 44)),
])
def test_r35_mixed_fleet_never_grows_the_header(browser, width, height, root,
                                                insets):
    with server_url() as url:
        context, page, _ = _cold(browser, url, width, height, root, insets,
                                 registry=_multi_status_registry())
        try:
            page.wait_for_timeout(1800)
            trace = _trace(page)
            first, final, frames = _first_final(trace)
            assert abs(first["hh"] - final["hh"]) <= 1, (first, final)
            assert abs(first["mainTop"] - final["mainTop"]) <= 1, (first, final)
            assert max(f["hh"] for f in frames) <= final["hh"] + 1
            assert trace["cls"] < 0.05, trace["cls"]
            fleet = page.evaluate("""() => {
              const el = document.getElementById('fleet-summary');
              const r = el.getBoundingClientRect();
              return {h: r.height, label: el.getAttribute('aria-label'),
                      title: el.getAttribute('title'),
                      lines: el.scrollHeight};
            }""")
            assert fleet["h"] <= final["meta"] + 1, fleet
            for word in ("online", "degraded", "offline", "testing"):
                assert word in fleet["label"], fleet
            assert fleet["title"] == fleet["label"], fleet
        finally:
            context.close()


@pytest.mark.parametrize("root,insets", [(24, (44, 44, 44, 44)),
                                         (27.2, (0, 0, 0, 0))])
def test_r35_long_cadence_never_grows_the_desktop_header(browser, root, insets):
    cfg = {"benchmark_interval_seconds": 5400,
           "health_interval_seconds": 5400,
           "audit_interval_seconds": 43200}
    with server_url() as url:
        context, page, _ = _cold(browser, url, 640, 900, root, insets, cfg=cfg)
        try:
            page.wait_for_timeout(1800)
            trace = _trace(page)
            first, final, frames = _first_final(trace)
            assert abs(first["hh"] - final["hh"]) <= 1, (first, final)
            assert abs(first["mainTop"] - final["mainTop"]) <= 1, (first, final)
            assert max(f["hh"] for f in frames) <= final["hh"] + 1
            assert trace["cls"] < 0.05, trace["cls"]
            assert "1h 30m" in page.inner_text("#schedule-info")
            assert "1h 30m" in page.get_attribute("#schedule-info", "title")
        finally:
            context.close()


def test_r35_compact_cadence_stays_in_the_accessibility_tree(browser):
    with server_url() as url:
        context, page, _ = _cold(browser, url, 320, 568, 24, (44, 44, 44, 44))
        try:
            page.wait_for_timeout(1600)
            assert page.evaluate(
                "() => getComputedStyle(document.getElementById('schedule-info')"
                ".closest('.header-schedule-group')).display") == "none"
            cdp = context.new_cdp_session(page)
            cdp.send("Accessibility.enable")
            tree = cdp.send("Accessibility.getFullAXTree")
            names = [((n.get("name") or {}).get("value") or "")
                     for n in tree.get("nodes", [])]
            assert any("Health: 5m" in n for n in names), names
            a11y = page.text_content("#schedule-a11y").strip()
            assert a11y
            assert page.get_attribute("#schedule-info", "title") == a11y
            page.click("#help-btn")
            page.wait_for_selector("#help-panel.open", timeout=10000)
            page.wait_for_timeout(350)
            cadence = page.locator('[data-section="legend-cadence"] .acc-body')
            assert cadence.is_visible()
            assert page.inner_text("#schedule-help").strip() == a11y
        finally:
            context.close()


def _wordmark_lines(page):
    return page.evaluate("""() => {
      const h1 = document.querySelector('.header-home-link h1');
      return [...h1.childNodes].filter(n => n.nodeType === 3)
        .map(n => {
          const r = document.createRange();
          r.selectNodeContents(n);
          return {text: n.textContent,
                  rects: [...r.getClientRects()]
                    .filter(x => x.width > 0.5 && x.height > 0.5)
                    .length};
        });
    }""")


@pytest.mark.parametrize("block_font", [False, True])
def test_r35_root44_wordmark_is_settled_at_first_paint(browser, block_font):
    with server_url() as url:
        context, page, _ = _cold(browser, url, 320, 568, 44,
                                 (44, 44, 44, 44), block_font=block_font)
        try:
            page.wait_for_timeout(1800)
            trace = _trace(page)
            first, final, frames = _first_final(trace)
            assert abs(first["h1h"] - final["h1h"]) <= 1, (first, final)
            assert abs(first["hh"] - final["hh"]) <= 1, (first, final)
            assert max(f["h1h"] for f in frames) <= final["h1h"] + 1
            assert trace["cls"] < 0.05, trace["cls"]
            # The real font needs the four-line reservation; the font-blocked
            # control only has to stay stable.
            if not block_font:
                assert final["h1h"] >= 211, final
                # R35-S5-06: every whole word is one painted rect. The camel
                # boundary is the only permitted line break.
                lines = _wordmark_lines(page)
                assert [line["text"] for line in lines] == ["Model", "Watcher"], lines
                assert all(line["rects"] == 1 for line in lines), lines
        finally:
            context.close()
        if block_font:
            return
        # The 640 px desktop column is the second Inter boundary: the loaded
        # face is 191.3 px for "Watcher" in a 184.5 px slot without the dot
        # reserve. The same whole-word assertion catches a "Watche"/"r" split.
        context, page, _ = _cold(browser, url, 640, 900, 44,
                                 (44, 44, 44, 44))
        try:
            page.wait_for_timeout(1800)
            trace = _trace(page)
            first, final, frames = _first_final(trace)
            assert abs(first["h1h"] - final["h1h"]) <= 1, (first, final)
            assert abs(first["hh"] - final["hh"]) <= 1, (first, final)
            assert max(f["h1h"] for f in frames) <= final["h1h"] + 1
            assert trace["cls"] < 0.05, trace["cls"]
            assert abs(final["h1h"] - 178.2) <= 1, final
            lines = _wordmark_lines(page)
            assert [line["text"] for line in lines] == ["Model", "Watcher"], lines
            assert all(line["rects"] == 1 for line in lines), lines
        finally:
            context.close()


def test_r35_root44_toast_tray_keeps_a_usable_floor(browser):
    with server_url() as url:
        context, page, fx = _cold(browser, url, 320, 568, 44,
                                  (44, 44, 44, 44), notif=True)
        try:
            page.wait_for_timeout(1400)
            for i in range(3):
                fx.ws({"type": "notification", "notification": {
                    "id": f"r35-{i}-{time.time()}",
                    "model_key": "Autoloops::deepseek-v4.1-flash",
                    "event_type": "offline", "action": "down",
                    "timestamp": "2026-12-05T12:00:00Z",
                    "body": "Upstream refused the connection after three "
                            "retries; the provider is unreachable. " * 3,
                }})
            page.wait_for_timeout(500)
            box = page.evaluate("""() => {
              const c = document.getElementById('toast-container');
              const r = c.getBoundingClientRect();
              const t = c.querySelector('.toast').getBoundingClientRect();
              const h = document.querySelector('header.float-bar')
                .getBoundingClientRect();
              return {h: r.height, client: c.clientHeight, scroll: c.scrollHeight,
                      top: r.top, headerBottom: h.bottom, toastTop: t.top,
                      toastBottom: t.bottom};
            }""")
            assert box["client"] >= 96, box
            assert box["scroll"] > box["client"], box
            assert box["top"] >= box["headerBottom"] - 0.5, box
            assert min(box["toastBottom"], box["top"] + box["client"]) - \
                max(box["toastTop"], box["top"]) >= 48, box
        finally:
            context.close()


def test_r35_provider_focus_ring_is_inside_the_title_clip(browser):
    entry = {"id": "Autoloops::m", "provider": "Autoloops",
             "model_id": "m", "name": "Model M"}
    prov = {"Autoloops": {"api_url": "https://x", "logo": "", "title": "Autoloops",
                          "models": [entry]}}
    met = {"providers": {"Autoloops": {"counts": {"online": 1, "degraded": 0,
                                                  "error": 0, "testing": 0},
                                       "total": 1, "scores": {}, "trends": {},
                                       "since_ts": 1}},
           "_snapshot_ts": 1000,
           entry["id"]: ff._metric_entry(1000, ff._audit())}
    with server_url() as url:
        context, page, _ = _cold(browser, url, 320, 568, 32,
                                 (44, 44, 44, 44), registry=(prov, met))
        try:
            page.click('[data-model-key="Autoloops::m"] .card-open')
            page.wait_for_selector("#modal:not(.hidden)", timeout=15000)
            page.wait_for_timeout(350)
            page.keyboard.press("Shift+Tab")
            page.wait_for_timeout(150)
            ring = page.evaluate("""() => {
              const el = document.activeElement;
              const cs = getComputedStyle(el);
              const r = el.getBoundingClientRect();
              const ow = parseFloat(cs.outlineWidth) || 0;
              const off = parseFloat(cs.outlineOffset) || 0;
              const top = document.querySelector('.modal-header-title')
                .getBoundingClientRect();
              return {left: r.left - off - ow, top: r.top - off - ow,
                      right: r.right + off + ow, bottom: r.bottom + off + ow,
                      clip: [top.left, top.top, top.right, top.bottom],
                      focus: el.matches(':focus-visible'),
                      offset: cs.outlineOffset};
            }""")
            assert ring["focus"], ring
            assert ring["left"] >= ring["clip"][0] - 0.5, ring
            assert ring["top"] >= ring["clip"][1] - 0.5, ring
            assert ring["right"] <= ring["clip"][2] + 0.5, ring
            assert ring["bottom"] <= ring["clip"][3] + 0.5, ring
        finally:
            context.close()
