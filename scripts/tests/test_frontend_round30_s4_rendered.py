"""Rendered round-30 S4 regressions (S4-1, S4-4, S4-5).

The module is self-contained: it serves this tree's ``frontend/`` on an
ephemeral loopback port with the template placeholders resolved, mocks the API
and a controllable WebSocket in the page, and drives the real DOM. No live
service is contacted. Playwright/Chromium are optional like the S5 rendered
suite: without them the module skips and the Node contracts in
``test_frontend_round30_s4_runtime.py`` still guard the same owners.

Cases:
* S4-1: TPS -> Health -> Bench with the Time refetch held paints no stale rows
  (pending body), and a failed refetch keeps the honest error/Retry without a
  dead Load more.
* S4-4: a live notification rebuilds the open dropdown without losing focus,
  including the max-items eviction fallback to the first item.
* S4-5: an audit retry and the model-info detail answer repaint #modal-info
  without losing focus inside the accordion.
"""
from __future__ import annotations

import json
import pathlib
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

playwright_sync = pytest.importorskip(
    "playwright.sync_api",
    reason="rendered S4 contracts need playwright",
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"

_CONFIG = {
    "benchmark_interval_seconds": 3600,
    "health_interval_seconds": 300,
    "health_enabled": True,
    "audit_enabled": True,
    "audit_interval_seconds": 43200,
    "probe_enabled": False,
    "color_thresholds": {
        "tiers": [
            {"label": "Excellent", "color": "accent-400"},
            {"label": "Good", "color": "success-400"},
            {"label": "OK", "color": "warn-400"},
            {"label": "Bad", "color": "danger-400"},
            {"label": "Critical", "color": "danger-700"},
        ],
        "uptime": {"higher_is_better": True, "thresholds": [99, 95, 85, 50, 0]},
        "tps": {"higher_is_better": True, "thresholds": [100, 50, 30, 15, 0]},
        "ttft": {"higher_is_better": False, "thresholds": [1000, 3000, 5000, 10000, 0]},
        "raw_p99_itl_ms": {"higher_is_better": False,
                           "thresholds": [30, 80, 200, 500, 0]},
        "consistency_score": {"higher_is_better": True,
                              "thresholds": [80, 60, 40, 20, 0]},
    },
    "time_ranges": [
        {"key": "1h", "label": "1h", "seconds": 3600},
        {"key": "1d", "label": "1d", "seconds": 86400},
        {"key": "3d", "label": "3d", "seconds": 259200},
        {"key": "max", "label": "All", "seconds": None},
    ],
    "time_range_defaults": {"chart": "1d", "chart_mobile": "1d",
                            "history": "1d", "history_mobile": "1d"},
    "metric_labels": {
        "tps": "TPS", "ttft": "TTFT", "raw_p99_itl_ms": "P99 ITL (raw)",
        "consistency_score": "Consistency", "speed_score": "Speed",
        "reliability": "Reliability", "uptime": "Uptime",
    },
    "status_labels": {"online": "Online", "degraded": "Degraded",
                      "error": "Offline", "unknown": "Not tested yet"},
}

_MODELS = [
    {"id": "P::m", "provider": "P", "model_id": "m", "name": "Model M"},
    {"id": "P::n", "provider": "P", "model_id": "n", "name": "Model N"},
    {"id": "Q::x", "provider": "Q", "model_id": "x", "name": "Model X"},
]


def _providers():
    providers = {}
    for model in _MODELS:
        providers.setdefault(model["provider"], {"api_url":
                            f"https://{model['provider']}.example", "models": []})
        providers[model["provider"]]["models"].append(model)
    return providers


def _now():
    return time.time()


def _metric_entry(stamp, audit=None):
    t = _now()
    return {
        "status": "online", "testing": False, "uptime_pct": 99.9,
        "last_benchmark_epoch": t - 60, "last_success_epoch": t - 60,
        "data_start_epoch": t - 3 * 86400,
        "available_ranges": ["1h", "1d", "3d", "max"],
        "history_ranges": ["1h", "1d", "3d", "max"],
        "health_enabled": True, "health_ts_epoch": t - 120,
        "health_success": True, "health_ttft_ms": 210,
        "health_success_epoch": t - 120,
        "scores": {"consistency": 82, "speed": 71, "reliability": 93},
        "trends": {},
        "last_test": {"tps": 42.5, "ttft_ms": 640, "success": True,
                      "available": True, "completion_tokens": 512,
                      "raw_p99_itl_ms": 25, "chunk_token_ratio": 1.2,
                      "stall_count": 0, "effective_itl_tail_ratio": 1.4,
                      "network_jitter_ms": 4},
        "last_audit_result": audit,
        "last_audit_epoch": audit["ts_epoch"] if audit else None,
        "card_buckets": {
            "speed": [
                {"ts": t - 180, "count": 2, "tps": 40, "ttft_ms": 650},
                {"ts": t - 120, "count": 2, "tps": 41, "ttft_ms": 645},
                {"ts": t - 60, "count": 2, "tps": 42.5, "ttft_ms": 640},
            ],
            "consistency": [], "scores": [],
        },
        "_snapshot_ts": stamp,
    }


def _history_rows(count, base=0, tps_base=40):
    t = int(_now())
    rows = []
    for i in range(count):
        ts = t - base - i * 60
        rows.append({
            "row_id": str(1000 + base + i), "ts_epoch": ts,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "test_type": "benchmark", "success": True, "available": True,
            "degraded": False, "tps": tps_base + (i % 10), "ttft_ms": 600 + i,
            "raw_p99_itl_ms": 20, "stall_count": 0,
            "chunk_token_ratio": 1.1, "effective_itl_tail_ratio": 1.5,
            "network_jitter_ms": 1, "completion_tokens": 256,
        })
    return rows


class _Handler(SimpleHTTPRequestHandler):
    """Serve the tree's frontend with the index placeholders resolved."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND), **kwargs)

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/frontend/"):
            target = FRONTEND / path[len("/frontend/"):]
            if target.is_file():
                self._send(200, target.read_bytes(),
                           self.guess_type(str(target)) or "application/octet-stream")
                return
        if path in ("/", "/index.html"):
            raw = (FRONTEND / "index.html").read_text(encoding="utf-8")
            raw = (raw.replace("__STATIC_PREFIX__", "/frontend")
                      .replace("__APP_NAME__", "ModelWatcher")
                      .replace("__APP_DESCRIPTION__", "Round 30 S4 fixture"))
            raw = raw.replace(
                "</head>",
                '<script>window.__STATIC_PREFIX__="/frontend";'
                'window.__APP_NAME__="ModelWatcher";window.__LOG_LEVEL__=3;</script></head>',
                1,
            )
            self._send(200, raw.encode("utf-8"), "text/html; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain")


@pytest.fixture(scope="module")
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    with playwright_sync.sync_playwright() as pw:
        try:
            instance = pw.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover - browser not installed
            pytest.skip(f"Chromium is not installed for playwright: {exc}")
        yield instance
        instance.close()


class Fixture:
    """One page, its mocked HTTP/WS state, and the requests it observed."""

    def __init__(self, page, **opts):
        self.page = page
        self.opts = opts
        self.audit = opts.get("audit")
        self.audit_status = opts.get("audit_status", 200)
        self.audit_by_id = dict(opts.get("audit_by_id") or {})
        self.audit_status_by_id = dict(opts.get("audit_status_by_id") or {})
        self.history_body = opts.get("history_body")
        self.has_more = opts.get("has_more", True)
        self.hold_history = None
        self.held = []
        self.audit_calls = 0
        self.history_calls = []
        self.stamp = 1000
        self.extra_metrics = opts.get("extra_metrics")
        self.hold_model_info = None

    def ws(self, obj):
        self.page.evaluate(
            """(msg) => { const sockets = window.__sockets || [];
                 const ws = sockets[sockets.length - 1];
                 ws.__message(msg);
               }""",
            obj,
        )

    def fulfill_held(self, status=200, body=None):
        route = self.held.pop(0)
        if status != 200:
            route.fulfill(status=status, content_type="application/json",
                          body=json.dumps(body or {"error": f"history {status}"}))
        else:
            route.fulfill(status=200, content_type="application/json",
                          headers={"cache-control": "no-store"},
                          body=json.dumps(body or {}))

    def _history(self, route, params):
        self.history_calls.append({k: params.get(k) for k in
                                   ("test_type", "before", "sort", "limit")})
        if (params.get("before") is None and self.hold_history
                and self.hold_history(params)):
            self.held.append(route)
            return
        if params.get("test_type") == "health":
            body = {"history": _history_rows(10, 500, 6000), "has_more": False}
        elif params.get("before") is None:
            body = self.history_body or {"history": _history_rows(50),
                                         "has_more": self.has_more}
        else:
            body = {"history": _history_rows(3, 50), "has_more": False}
        route.fulfill(status=200, content_type="application/json",
                      headers={"cache-control": "no-store"}, body=json.dumps(body))

    def _metrics(self, route, params):
        kind = params.get("type")
        if kind == "modal":
            t = _now()
            route.fulfill(status=200, content_type="application/json",
                          headers={"cache-control": "no-store"}, body=json.dumps({
                              "buckets": [
                                  {"ts": t - 120, "count": 2, "tps": 40,
                                   "ttft_ms": 650, "available_rate": 1},
                                  {"ts": t - 60, "count": 2, "tps": 42.5,
                                   "ttft_ms": 640, "available_rate": 1}]}))
            return
        if kind == "history":
            self._history(route, params)
            return
        self.stamp += 1
        out = {
            "providers": {
                "P": {"counts": {"online": 2, "degraded": 0, "error": 0,
                                 "testing": 0}, "total": 2,
                      "scores": {"consistency": 82}, "trends": {},
                      "since_ts": _now() - 3600},
                "Q": {"counts": {"online": 1, "degraded": 0, "error": 0,
                                 "testing": 0}, "total": 1,
                      "scores": {"consistency": 70}, "trends": {},
                      "since_ts": _now() - 3600},
            },
            "_snapshot_ts": self.stamp,
        }
        for model in _MODELS:
            out[model["id"]] = _metric_entry(self.stamp, self.audit)
        if self.extra_metrics:
            out.update(self.extra_metrics)
        route.fulfill(status=200, content_type="application/json",
                      headers={"cache-control": "no-store"}, body=json.dumps(out))

    def route(self, route):
        url = route.request.url
        params = {}
        if "?" in url:
            from urllib.parse import parse_qs, urlparse
            params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        path = url.split("?")[0]
        if path.endswith("/api/config"):
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps(_CONFIG))
        if path.endswith("/api/providers"):
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps(_providers()))
        if path.endswith("/api/deploy-version"):
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps({"version": "fixture"}))
        if path.endswith("/api/vapid-key"):
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps({}))
        if path.endswith("/api/model-info"):
            if self.hold_model_info:
                self.held.append(route)
                return
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps({"latest": None}))
        if path.endswith("/api/audit"):
            self.audit_calls += 1
            model = params.get("model")
            status = self.audit_status_by_id.get(model, self.audit_status)
            if status != 200:
                return route.fulfill(status=status, content_type="application/json",
                                     body=json.dumps({"error": "audit failed"}))
            body = self.audit_by_id.get(model, self.audit)
            return route.fulfill(status=200, content_type="application/json",
                                 headers={"cache-control": "no-store"},
                                 body=json.dumps({"latest": body}))
        if path.endswith("/api/metrics"):
            return self._metrics(route, params)
        if path.endswith("/api/notifications/history"):
            return route.fulfill(status=200, content_type="application/json",
                                 body=json.dumps({"notifications": []}))
        return route.fulfill(status=200, content_type="application/json",
                             body=json.dumps({}))


_WS_INIT = r"""
class FakeWebSocket {
  constructor(url) {
    this.url = url; this.readyState = 0; this.sent = [];
    (window.__sockets ||= []).push(this);
    Promise.resolve().then(() => this.__open());
  }
  __open() { if (this.readyState !== 0) return; this.readyState = 1; if (this.onopen) this.onopen({}); }
  __message(obj) { if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) }); }
  __close(code = 1006, reason = '') {
    this.readyState = 3; if (this.onclose) this.onclose({ code, reason });
  }
  send(s) { this.sent.push(s); }
  close(code, reason) { this.readyState = 3; }
}
window.WebSocket = FakeWebSocket;
localStorage.setItem('mw_client_id', 'c_fixture1');
"""

_NOTIF_SEED = r"""
localStorage.setItem('mw_notif_settings', JSON.stringify({
  enabled: true, popups: true, offline: true, recovered_offline: true,
  recovered_degraded: true, degraded: true, degraded_tps: true, degraded_ttft: true,
  recovered_tps: true, recovered_ttft: true, provider_changed: true,
  model_changed: true, degraded_tps_tier: 'Good', degraded_ttft_tier: 'Good',
  providers: [],
}));
localStorage.setItem('mw_notif_enabled_at', new Date(Date.now() - 3600e3).toISOString());
"""


def _new_fixture(browser, url, *, init_script=None, **opts):
    context = browser.new_context(viewport={"width": 1280, "height": 900},
                                  service_workers="block")
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script(_WS_INIT + (init_script or ""))
    fixture = Fixture(page, **opts)
    page.route("**/api/**", fixture.route)
    page.route("**/livez", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({"status": "alive"})))
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_selector("[data-model-key]", timeout=20000)
    fixture.context = context
    fixture.errors = errors
    return fixture


def _open_card(fixture):
    fixture.page.locator('[data-model-key="P::m"]').first.click()
    fixture.page.wait_for_selector("#modal:not(.hidden)", timeout=10000)
    fixture.page.wait_for_timeout(400)


def _first_row(page):
    return page.evaluate(
        """() => { const tr = document.querySelector(
             '#history-grid tbody tr:not(.load-more-row):not(.hist-day)');
             return tr ? tr.textContent : ''; }""")


def test_tab_switch_holds_no_stale_rows_and_fails_without_a_dead_control(
        browser, base_url):
    """S4-1: sort TPS, leave/return to Bench with the Time page held, then 503."""
    fixture = _new_fixture(browser, base_url,
                           history_body={"history": _history_rows(50),
                                         "has_more": True})
    page = fixture.page
    _open_card(fixture)
    page.wait_for_function(
        "() => document.querySelectorAll('#history-grid tbody tr:not(.load-more-row):not(.hist-day)').length === 50",
        timeout=10000)

    # Sort by TPS and answer with a page whose order is visibly not time/desc.
    tps_rows = [dict(row, tps=9000 - i) for i, row in enumerate(_history_rows(50))]
    fixture.hold_history = lambda p: p.get("sort") == "-tps"
    page.click('#history-grid th[data-sort="tps"]')
    page.wait_for_timeout(250)
    assert fixture.held, "the TPS sort request was not held"
    fixture.fulfill_held(200, {"history": tps_rows, "has_more": True})
    fixture.hold_history = None
    page.wait_for_timeout(600)
    assert "9000" in _first_row(page), _first_row(page)

    # Enter Health, then return to Bench with the Time refetch held.
    page.click("#hist-tab-health")
    page.wait_for_timeout(400)
    fixture.hold_history = lambda p: p.get("test_type") == "benchmark" and p.get("before") is None
    page.click("#hist-tab-benchmark")
    page.wait_for_timeout(400)
    during = page.evaluate(
        """() => ({
          rows: document.querySelectorAll(
            '#history-grid tbody tr:not(.load-more-row):not(.hist-day)').length,
          time: document.querySelector('#history-grid th[data-sort="time"]')
            ?.getAttribute('aria-sort'),
          caption: document.querySelector('#history-grid caption')?.textContent || '',
          loadMore: !!document.querySelector('#history-grid .load-more-btn'),
          first: (document.querySelector(
            '#history-grid tbody tr:not(.load-more-row):not(.hist-day)') || {}).textContent || '',
        })""")
    assert during["time"] == "descending", during
    assert "Benchmark history" in during["caption"], during
    assert during["rows"] == 0, "the TPS cache was published under Time ▼: " + repr(during)
    assert "9000" not in during["first"], during
    assert not during["loadMore"], "a dead Load more was painted while the refetch was held"

    # The refetch fails: no stale rows, the error + Retry stay, no Load more.
    calls_before = len(fixture.history_calls)
    assert fixture.held, "the held Time refetch did not arrive"
    fixture.fulfill_held(503)
    page.wait_for_timeout(500)
    failed = page.evaluate(
        """() => ({
          rows: document.querySelectorAll(
            '#history-grid tbody tr:not(.load-more-row):not(.hist-day)').length,
          note: document.getElementById('hist-empty-note')?.textContent || '',
          retry: !!document.querySelector('#hist-empty-note .hist-retry'),
          loadMore: !!document.querySelector('#history-grid .load-more-btn'),
          first: (document.querySelector(
            '#history-grid tbody tr:not(.load-more-row):not(.hist-day)') || {}).textContent || '',
          time: document.querySelector('#history-grid th[data-sort="time"]')
            ?.getAttribute('aria-sort'),
        })""")
    assert failed["rows"] == 0, failed
    assert "9000" not in failed["first"], failed
    assert failed["time"] == "descending", failed
    assert "503" in failed["note"], failed
    assert failed["retry"], failed
    assert not failed["loadMore"], "Load more survived the failed refetch"
    assert len(fixture.history_calls) == calls_before, (
        "the test issued an extra history request while sampling")
    assert not fixture.errors, fixture.errors
    fixture.context.close()


def test_a_live_notification_rebuild_keeps_focus_on_the_item(
        browser, base_url):
    """S4-4: a live rebuild keeps the same item focused, including eviction."""
    fixture = _new_fixture(browser, base_url, init_script=_NOTIF_SEED)
    page = fixture.page
    page.wait_for_timeout(600)

    def notif(nid, event="offline"):
        return {"id": nid, "model_key": "P::m", "event_type": event,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "title": f"P - Model M - {nid}", "body": f"alert {nid}"}

    fixture.ws({"type": "notification", "notification": notif("n1")})
    page.wait_for_timeout(300)
    page.click("#notify-btn")
    page.wait_for_timeout(300)
    page.evaluate(
        """() => document.querySelector('#notif-dropdown-list .notif-dropdown-item')?.focus()""")
    fixture.ws({"type": "notification", "notification": notif("n2", "degraded")})
    page.wait_for_timeout(450)
    retained = page.evaluate(
        """() => ({
          key: document.activeElement?.getAttribute('data-focus-key') || '',
          tag: document.activeElement?.tagName,
          panelOpen: document.getElementById('notif-panel')?.classList.contains('open'),
          count: document.querySelectorAll('#notif-dropdown-list .notif-dropdown-item').length,
        })""")
    assert retained["panelOpen"], retained
    assert retained["count"] == 2, retained
    assert retained["tag"] == "BUTTON", "a live rebuild dropped focus to <body>: " + repr(retained)
    assert retained["key"] == "notif:n1", retained

    # Fill the list, focus the oldest item, then evict it with the 21st. The
    # fallback is the first item, not <body>.
    page.keyboard.press("Escape")
    page.wait_for_timeout(250)
    for i in range(3, 21):
        fixture.ws({"type": "notification", "notification": notif(f"n{i}")})
    page.wait_for_timeout(350)
    page.click("#notify-btn")
    page.wait_for_timeout(300)
    page.evaluate(
        """() => { const items = [...document.querySelectorAll(
             '#notif-dropdown-list .notif-dropdown-item')];
             items[items.length - 1]?.focus(); }""")
    fixture.ws({"type": "notification", "notification": notif("n21")})
    page.wait_for_timeout(450)
    evicted = page.evaluate(
        """() => ({
          tag: document.activeElement?.tagName,
          key: document.activeElement?.getAttribute('data-focus-key') || '',
          panelOpen: document.getElementById('notif-panel')?.classList.contains('open'),
          count: document.querySelectorAll('#notif-dropdown-list .notif-dropdown-item').length,
          firstKey: document.querySelector('#notif-dropdown-list .notif-dropdown-item')
            ?.getAttribute('data-focus-key') || '',
        })""")
    assert evicted["panelOpen"], evicted
    assert evicted["count"] == 20, evicted
    assert evicted["tag"] == "BUTTON", "eviction dropped focus to <body>: " + repr(evicted)
    assert evicted["key"] == evicted["firstKey"], evicted
    assert not fixture.errors, fixture.errors
    fixture.context.close()


def test_audit_retry_and_model_info_repaint_keep_accordion_focus(
        browser, base_url):
    """S4-5: both detail repaints restore focus inside #modal-info."""
    old_ts = int(_now()) - 7200
    new_ts = int(_now()) - 60
    old = {"ts_epoch": old_ts, "total": 2, "passed": 1, "pass_rate": 0.5,
           "suites": [{"suite": "s", "total": 2, "passed": 1, "pass_rate": 0.5,
                       "evals": [{"name": "old/eval", "passed": True}]}]}
    new = {"ts_epoch": new_ts, "total": 1, "passed": 1, "pass_rate": 1,
           "suites": [{"suite": "s", "total": 1, "passed": 1, "pass_rate": 1,
                       "evals": [{"name": "new/eval", "passed": True}]}]}
    summary = {"ts_epoch": new_ts, "total": 1, "passed": 1, "pass_rate": 1}
    fixture = _new_fixture(browser, base_url, audit=old)
    page = fixture.page
    _open_card(fixture)
    page.wait_for_function(
        "() => document.getElementById('modal-info')?.innerText.includes('LAST AUDITS')",
        timeout=10000)
    page.evaluate(
        """() => { const el = document.querySelector('[data-focus-key="acc:raw-measurements"]');
                   el?.click(); el?.focus(); }""")
    page.wait_for_timeout(200)
    assert page.evaluate(
        """() => document.activeElement?.getAttribute('data-focus-key')""") == "acc:raw-measurements"

    # A newer summary preserves focus and arms the retry for the still-old route.
    fixture.ws({"type": "audit_result", "model": "P::m", "result": summary,
                "_ts_epoch": new_ts})
    page.wait_for_timeout(400)
    assert page.evaluate(
        """() => document.activeElement?.getAttribute('data-focus-key')""") == "acc:raw-measurements"
    fixture.audit = new
    page.wait_for_timeout(2600)
    retried = page.evaluate(
        """() => ({
          focused: document.activeElement?.getAttribute('data-focus-key') || '',
          isBody: document.activeElement === document.body,
          expanded: document.querySelector('[data-focus-key="acc:raw-measurements"]')
            ?.getAttribute('aria-expanded'),
          newEval: document.getElementById('modal-info')?.innerText.includes('new/eval'),
        })""")
    assert retried["newEval"], retried
    assert not retried["isBody"], "the audit retry dropped focus to <body>: " + repr(retried)
    assert retried["focused"] == "acc:raw-measurements", retried
    assert retried["expanded"] == "true", retried

    # The adjacent detail owner: hold /api/model-info, focus the same accordion,
    # release the answer with a new field. The old plain innerHTML write dropped
    # focus here too; the shared repaint owner restores it.
    page.evaluate("document.getElementById('modal-close').click()")
    page.wait_for_timeout(300)
    fixture.hold_model_info = True
    fixture.audit = old
    _open_card(fixture)
    page.wait_for_function(
        "() => document.querySelector('[data-focus-key=\"acc:raw-measurements\"]')",
        timeout=10000)
    page.evaluate(
        """() => { const el = document.querySelector('[data-focus-key="acc:raw-measurements"]');
                   if (el?.getAttribute('aria-expanded') !== 'true') el?.click();
                   el?.focus(); }""")
    page.wait_for_timeout(200)
    assert fixture.held, "the open-time /api/model-info answer was not held"
    route = fixture.held.pop(0)
    route.fulfill(status=200, content_type="application/json",
                  headers={"cache-control": "no-store"},
                  body=json.dumps({"latest": {"context_window": 8192,
                                              "supports_tools": True}}))
    page.wait_for_timeout(700)
    detail = page.evaluate(
        """() => ({
          focused: document.activeElement?.getAttribute('data-focus-key') || '',
          isBody: document.activeElement === document.body,
          ctx: document.getElementById('modal-info')?.innerText.includes('Context:'),
          expanded: document.querySelector('[data-focus-key="acc:raw-measurements"]')
            ?.getAttribute('aria-expanded'),
        })""")
    assert detail["ctx"], detail
    assert not detail["isBody"], "the model-info repaint dropped focus to <body>: " + repr(detail)
    assert detail["focused"] == "acc:raw-measurements", detail
    assert detail["expanded"] == "true", detail
    assert not fixture.errors, fixture.errors
    fixture.context.close()
