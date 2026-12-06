"""Shared rendered-frontend fixture: server, mocked API, and page helpers.

One owner for the tree's ``frontend/`` server and the read-only API the
rendered suites need. ``test_frontend_round29_s5_rendered.py`` and
``test_frontend_round31_s4_rendered.py`` hold the cases; neither depends on an
external fixture URL. ``MW_S5_URL`` remains an optional override for a manual
run through ``server_url("MW_S5_URL")``.

Playwright/Chromium are optional. The import is attempted once; the ``browser``
fixture skips when either is missing, so a source-only checkout still runs the
Node contracts. ``conftest.py`` turns those skips into failures in release mode.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

try:  # pragma: no cover - the absent branch is exercised by a skip-only run
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover
    sync_playwright = None

ROOT = pathlib.Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"

# Readiness budget for the first model card. The page normally renders it in
# well under a second; the budget only has to absorb a loaded full-suite host
# (the 20 s budget false-failed once under the 5.8k gate while the same case
# passed in 2.7 s alone). This is a setup deadline, not a throughput assertion.
READY_TIMEOUT_MS = 30000

CONFIG = {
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
        "raw_p99_itl_ms": {"higher_is_better": False, "thresholds": [30, 80, 200, 500, 0]},
        "consistency_score": {"higher_is_better": True, "thresholds": [80, 60, 40, 20, 0]},
    },
    "time_ranges": [
        {"key": "1h", "label": "1h", "seconds": 3600},
        {"key": "1d", "label": "1d", "seconds": 86400},
        {"key": "3d", "label": "3d", "seconds": 259200},
        {"key": "max", "label": "All", "seconds": None},
    ],
    "time_range_defaults": {"chart": "1d", "chart_mobile": "1d",
                            "history": "1d", "history_mobile": "1d"},
    "metric_labels": {"tps": "TPS", "ttft": "TTFT", "raw_p99_itl_ms": "P99 ITL (raw)",
                      "consistency_score": "Consistency", "speed_score": "Speed",
                      "reliability": "Reliability", "uptime": "Uptime"},
    "status_labels": {"online": "Online", "degraded": "Degraded",
                      "error": "Offline", "unknown": "Not tested yet"},
}

_LOGO = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
         "width='16' height='16'%3E%3Crect width='16' height='16' "
         "fill='%23334155'/%3E%3C/svg%3E")

# The design fixture keeps the provider/model the S5 header assertion names,
# plus enough live and archived cards for the filter, footer and mixed-registry
# cases. ``P::m`` is the round-31 S4 case model; it stays a second provider so
# both suites can share this one dataset.
_MODEL_SPECS = (
    ("deepseek-v4.1-flash", "DeepSeek V4.1 Flash", False),
    ("deepseek-v4.1-pro", "DeepSeek V4.1 Pro", False),
    ("gemma-4-27b", "Gemma 4 27B", False),
    ("glm-5", "GLM-5", False),
    ("llama-4-scout", "Llama 4 Scout", False),
    ("mistral-large-3", "Mistral Large 3", False),
    ("phi-5", "Phi-5", False),
    ("qwen3.5-72b", "Qwen3.5 72B", False),
    ("deepseek-v3.2", "DeepSeek V3.2", True),
    ("qwen2.5-72b", "Qwen2.5 72B", True),
    ("legacy-retired-model", "Legacy Retired Model", True),
)


def models():
    out = []
    for model_id, name, archived in _MODEL_SPECS:
        entry = {"id": f"Autoloops::{model_id}", "provider": "Autoloops",
                 "model_id": model_id, "name": name}
        if archived:
            entry["archived"] = True
        out.append(entry)
    out.append({"id": "P::m", "provider": "P", "model_id": "m", "name": "Model M"})
    return out


def providers():
    registry = {"Autoloops": {"api_url": "https://autoloops.example", "logo": _LOGO,
                              "title": "Autoloops", "models": []},
                "P": {"api_url": "https://p.example", "logo": _LOGO,
                      "title": "P", "models": []}}
    for entry in models():
        registry[entry["provider"]]["models"].append(entry)
    return registry


def _now():
    return time.time()


def _audit():
    ts = int(_now()) - 60
    return {
        "ts_epoch": ts, "total": 1, "passed": 0, "pass_rate": 0.0,
        "suites": [{
            "suite": "suite-alpha", "suite_version": "2.1",
            "url": "https://suite.example", "total": 1, "passed": 0,
            "pass_rate": 0.0,
            "evals": [{"name": "bad/eval", "passed": False,
                       "error": "broken assertion"}],
        }],
    }


def _metric_entry(stamp, audit):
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


def _provider_summary(entries):
    live = [entry for entry in entries if not entry.get("archived")]
    return {
        "counts": {"online": len(live), "degraded": 0, "error": 0, "testing": 0},
        "total": len(entries),
        "scores": {"consistency": 82}, "trends": {},
        "since_ts": _now() - 3600,
    }


def metrics(stamp=1000, audit="default"):
    """The full mocked dashboard body, or a caller-selected subset."""
    if audit == "default":
        audit = _audit()
    registry = providers()
    out = {"providers": {name: _provider_summary(p["models"])
                         for name, p in registry.items()},
           "_snapshot_ts": stamp}
    entries = [entry for p in registry.values() for entry in p["models"]]
    for entry in entries:
        out[entry["id"]] = _metric_entry(stamp, audit)
    return out


_LAYOUT_FALLBACK = """<style>
.hidden{display:none!important}
.fixed{position:fixed}.inset-0{inset:0}.z-50{z-index:50}
.flex{display:flex}.items-center{align-items:center}.justify-center{justify-content:center}
#modal-panel{display:flex;flex-direction:column;overflow:hidden}
#modal-scroll{flex:1 1 auto;min-height:0}
@media (min-width:640px){.sm\\:block{display:block!important}.sm\\:hidden{display:none!important}}
</style>"""


class _Handler(SimpleHTTPRequestHandler):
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

    def _index(self):
        port = self.server.server_port
        base = f"http://127.0.0.1:{port}"
        raw = (FRONTEND / "index.html").read_text(encoding="utf-8")
        raw = (raw.replace("__STATIC_PREFIX__", "/frontend")
                  .replace("__APP_NAME__", "ModelWatcher")
                  .replace("__APP_DESCRIPTION__", "Rendered frontend fixture")
                  .replace("__SITE_URL__", base)
                  .replace("__OG_IMAGE_URL__", f"{base}/frontend/og-image.png"))
        # The generated Tailwind bundle is a build artifact, not committed.
        # CI builds it; a developer checkout without it still gets the
        # structural rules these rendered cases depend on.
        layout = "" if (FRONTEND / "tailwind.min.css").is_file() else _LAYOUT_FALLBACK
        raw = raw.replace(
            "</head>",
            layout + '<script>window.__STATIC_PREFIX__="/frontend";'
            'window.__APP_NAME__="ModelWatcher";window.__LOG_LEVEL__=3;</script></head>',
            1,
        )
        return raw.encode("utf-8")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/frontend/"):
            target = FRONTEND / path[len("/frontend/"):]
            if target.is_file():
                self._send(200, target.read_bytes(),
                           self.guess_type(str(target)) or "application/octet-stream")
                return
        if path in ("/", "/index.html"):
            self._send(200, self._index(), "text/html; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain")


def start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


@contextlib.contextmanager
def server_url(override_env=""):
    """The tree server, or the URL named by ``override_env`` when set."""
    override = (os.environ.get(override_env, "") if override_env else "").rstrip("/")
    if override:
        yield override
        return
    server, url = start_server()
    try:
        yield url
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def browser():
    if sync_playwright is None:
        pytest.skip("rendered contracts need playwright")
    with sync_playwright() as pw:
        try:
            instance = pw.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover - browser not installed
            pytest.skip(f"Chromium is not installed for playwright: {exc}")
        yield instance
        instance.close()


@pytest.fixture(scope="module")
def base_url():
    with server_url() as url:
        yield url


class Fixture:
    """One page, its mocked HTTP/WS state, and the requests it observed."""

    def __init__(self, page, **opts):
        self.page = page
        self.context = page.context
        self.audit = opts["audit"] if "audit" in opts else _audit()
        self.history_pages = list(opts.get("history_pages") or [{"count": 50, "has_more": True}])
        self.page_index = 0
        self.ts = int(_now()) - 60
        self.row_index = 0
        self.next_id = 10000
        self.held = []
        self.hold_history = None
        self.history_calls = []
        self.stamp = 1000
        self._providers_override = None
        self._metrics_override = None
        self.fail_registry = False
        self.errors = []
        page.add_init_script(_WS_INIT + (opts.get("init_script") or ""))
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        page.route("**/api/**", self.route)
        page.route("**/livez", lambda route: self._json(route, {"status": "alive"}))

    def goto(self, url, *, wait_for_models=True):
        self.page.goto(url, wait_until="domcontentloaded")
        if wait_for_models:
            self.page.wait_for_selector(
                "[data-model-key]", timeout=READY_TIMEOUT_MS)

    def set_registry(self, providers_body, metrics_body, failed=False):
        self._providers_override = providers_body
        self._metrics_override = metrics_body
        self.fail_registry = failed

    def ws(self, obj):
        self.ws_many([obj])

    def ws_many(self, objs):
        self.page.evaluate(
            """(msgs) => { const sockets = window.__sockets || [];
                 const ws = sockets[sockets.length - 1];
                 for (const m of msgs) ws.__message(m);
               }""",
            objs,
        )

    def _json(self, route, body, status=200):
        route.fulfill(status=status, content_type="application/json",
                      headers={"cache-control": "no-store"}, body=json.dumps(body))

    def fulfill_held(self, status=200, body=None):
        route = self.held.pop(0)
        self._json(route, body or ({"error": f"history {status}"} if status != 200 else {}),
                   status=status)

    def _next_rows(self, count):
        rows = []
        for _ in range(count):
            self.row_index += 1
            # Cross a local day every dozen rows so the rendered suites get real
            # day separators without inventing a second history generator.
            self.ts -= 86400 if self.row_index % 12 == 0 else 60
            self.next_id += 1
            # Decimal values are the regression: 592.3 ms is 101 px at root32
            # and did not fit the compact two-track summary. The 999.9/1000
            # pair exercises the seconds boundary in the compact formatter.
            ttft = (592.3, 999.9, 1000.0)[self.row_index % 3]
            failed = self.row_index % 10 == 0
            row = {
                "row_id": str(self.next_id), "ts_epoch": self.ts,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.ts)),
                "test_type": "benchmark", "success": not failed, "available": True,
                "degraded": False, "tps": 40 + (self.next_id % 10),
                "ttft_ms": ttft, "raw_p99_itl_ms": 20, "stall_count": 0,
                "chunk_token_ratio": 1.1, "effective_itl_tail_ratio": 1.5,
                "network_jitter_ms": 1, "completion_tokens": 256,
            }
            if failed:
                # One row in ten carries a detail panel, so the accordion emits
                # a real [data-acc-toggle] svg for the reduced-motion contract.
                row["error"] = "fixture row"
            rows.append(row)
        return rows

    def _history(self, route, params):
        self.history_calls.append({k: params.get(k) for k in
                                   ("test_type", "before", "before_id", "sort")})
        if params.get("before") is not None and self.page_index + 1 < len(self.history_pages):
            self.page_index += 1
        spec = self.history_pages[self.page_index]
        if params.get("before") is None and self.hold_history and self.hold_history(params):
            self.held.append(route)
            return
        self._json(route, {"history": self._next_rows(spec["count"]),
                           "has_more": spec["has_more"]})

    def _metrics(self, route, params):
        if self._metrics_override is not None:
            self._json(route, self._metrics_override)
            return
        kind = params.get("type")
        if kind == "modal":
            t = _now()
            self._json(route, {"buckets": [
                {"ts": t - 120, "count": 2, "tps": 40, "ttft_ms": 650, "available_rate": 1},
                {"ts": t - 60, "count": 2, "tps": 42.5, "ttft_ms": 640, "available_rate": 1}]})
            return
        if kind == "history":
            self._history(route, params)
            return
        self.stamp += 1
        self._json(route, metrics(stamp=self.stamp, audit=self.audit))

    def route(self, route):
        url = route.request.url
        params = ({k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
                  if "?" in url else {})
        path = url.split("?")[0]
        if path.endswith("/api/config"):
            return self._json(route, CONFIG)
        if path.endswith("/api/providers"):
            if self.fail_registry:
                return route.abort("connectionrefused")
            body = self._providers_override if self._providers_override is not None else providers()
            return self._json(route, body)
        if path.endswith("/api/deploy-version"):
            return self._json(route, {"version": "fixture"})
        if path.endswith("/api/vapid-key"):
            return self._json(route, {})
        if path.endswith("/api/model-info"):
            return self._json(route, {"latest": None})
        if path.endswith("/api/audit"):
            return self._json(route, {"latest": self.audit})
        if path.endswith("/api/notifications"):
            return self._json(route, {"enabled": False, "history": []})
        if path.endswith("/api/notifications/history"):
            return self._json(route, {"notifications": []})
        if path.endswith("/api/metrics"):
            if self.fail_registry:
                return route.abort("connectionrefused")
            return self._metrics(route, params)
        return self._json(route, {})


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
const NativeIntersectionObserver = window.IntersectionObserver;
// Keep the fixture's history pagination explicit: the automatic sentinel must
// not race a test that is about the painted control and its click binding.
window.IntersectionObserver = class extends NativeIntersectionObserver {
  observe(el) {
    if (el && el.closest && el.closest('#history-grid')) return;
    super.observe(el);
  }
};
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


DESIGN_MODEL = "Autoloops::deepseek-v4.1-flash"


def prepare_design_page(page, url, width, height, root=16, insets=(0, 0, 0, 0)):
    """Open the shared design page at one viewport/root/safe-area case."""
    page.set_viewport_size({"width": width, "height": height})
    page.goto(url.rstrip("/") + "/", wait_until="domcontentloaded")
    page.wait_for_selector("[data-model-key]", timeout=READY_TIMEOUT_MS)
    page.wait_for_timeout(700)
    # Always set the override, including zeros: the CDP emulation persists
    # across navigations, so a later no-inset case would inherit 44 px.
    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setSafeAreaInsetsOverride", {
        "insets": {"top": insets[0], "right": insets[1],
                   "bottom": insets[2], "left": insets[3]},
    })
    if root != 16:
        page.evaluate("(r) => { document.documentElement.style.fontSize = r + 'px'; }", root)
    page.wait_for_timeout(300)


def open_design_modal(page, url, width, height, root=16, insets=(0, 0, 0, 0)):
    prepare_design_page(page, url, width, height, root=root, insets=insets)
    # The header assertion names this exact provider/model; an archived card can
    # sort first, so opening `[data-model-key]` was not deterministic. Click in
    # the page like the other geometry cases: at 200 % text the sticky header
    # and footer legitimately cover the card, and hit-testing would miss it.
    page.evaluate("""(key) => {
      const card = [...document.querySelectorAll('[data-model-key]')]
        .find(el => el.dataset.modelKey === key);
      card.querySelector('.card-open').click();
    }""", DESIGN_MODEL)
    page.wait_for_selector("#modal:not(.hidden)")
    page.wait_for_timeout(350)


def _new_fixture(browser, url, *, init_script=None, viewport=None, **opts):
    context = browser.new_context(
        viewport=viewport or {"width": 1280, "height": 900},
        service_workers="block")
    page = context.new_page()
    fixture = Fixture(page, init_script=init_script, **opts)
    fixture.goto(url)
    return fixture


def _open(fixture):
    fixture.page.locator('[data-model-key="P::m"]').first.click()
    fixture.page.wait_for_selector("#modal:not(.hidden)", timeout=15000)
    fixture.page.wait_for_timeout(400)


def _data_rows_expr():
    return """[...document.querySelectorAll('#history-grid tbody tr')]
      .filter(tr => tr.querySelector('td.font-mono')).length"""


def _wait_rows(page, count):
    try:
        page.wait_for_function(
            f"(n) => {_data_rows_expr()} === n", arg=count, timeout=20000)
    except Exception:
        state = page.evaluate("""() => ({
          rows: [...document.querySelectorAll('#history-grid tbody tr')]
            .filter(tr => tr.querySelector('td.font-mono')).length,
          allRows: document.querySelectorAll('#history-grid tbody tr').length,
          grid: document.getElementById('history-grid')?.outerHTML?.slice(0, 600) || '',
          slot: !!document.getElementById('history-grid'),
          note: document.getElementById('hist-empty-note')?.textContent || '',
          modal: !document.getElementById('modal')?.classList.contains('hidden'),
        })""")
        raise AssertionError(f"history rows did not render: {state}") from None


def _live(ts, row_id, tps):
    return {"row_id": str(row_id), "ts_epoch": ts,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
            "test_type": "benchmark", "success": True, "available": True,
            "degraded": False, "tps": tps, "ttft_ms": 600,
            "raw_p99_itl_ms": 20, "stall_count": 0, "chunk_token_ratio": 1.1,
            "effective_itl_tail_ratio": 1.5, "network_jitter_ms": 1,
            "completion_tokens": 256}


def _result(record, ts=None):
    return {"type": "result", "model": "P::m", "record": record,
            "_ts_epoch": ts or int(record["ts_epoch"])}
