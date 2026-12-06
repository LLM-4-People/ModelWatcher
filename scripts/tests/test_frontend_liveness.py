"""Prevention guards for the client's reachability question.

Round 11 (r4 Finding 1): the backend-down recovery probe fetched ``/health``.
That endpoint is **readiness**: it answers 503 while the scheduler is not ready
**or no model is online/degraded**, which is exactly a full provider outage and
the first minute after a restart. ``api()`` short-circuits every call while
``_backendDown`` is set and the only exit is that probe, so a reachable server
was declared unreachable forever; the RTT sample and the foreground WS check
asked the same wrong question.

Reachability is liveness (``/livez``): 200 while the process serves, 503 only
during shutdown, never provider-dependent. Every client module reaches it
through the one owner in ``api.js``; ``/health`` stays external monitoring only.
"""
import ast
import re

from _frontend_harness import JS, ROOT, _read, _run_plain_node

_READINESS = "/health"


def _fetch_arguments(src):
    """Yield the argument text of every ``fetch(`` call in ``src``.

    Balanced to the matching ``)`` with quote awareness, so a template literal
    containing a nested call (the old ``/health?_rtt=${Date.now()}`` probe) is
    extracted whole instead of truncated at the first inner parenthesis.
    """
    for match in re.finditer(r"\bfetch\s*\(", src):
        i = match.end()
        start = i
        depth = 1
        quote = None
        while i < len(src):
            ch = src[i]
            if quote:
                if ch == "\\":
                    i += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in "'\"`":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    yield src[start:i]
                    break
            i += 1


def _enclosing_block(src, marker):
    """Return the brace body of the first ``{`` at or after ``marker``."""
    open_brace = src.find("{", src.index(marker))
    depth = 0
    for i in range(open_brace, len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace + 1:i]
    return src[open_brace + 1:]


def test_no_client_module_uses_the_readiness_endpoint():
    """A reachability fetch against `/health` is the whole defect; none may exist.

    The requirement is endpoint-shaped, not call-site-shaped: copying the old
    URL into a new helper fails this scan just like leaving it in place.
    """
    sources = {p.name: p.read_text(encoding="utf-8") for p in sorted(JS.glob("*.js"))}
    offenders = []
    for name, src in sources.items():
        for args in _fetch_arguments(src):
            if _READINESS in args:
                offenders.append((name, "fetch(" + " ".join(args.split())[:120] + ")"))
    assert not offenders, (
        "reachability must go through api.js `probeLiveness()`; `/health` is "
        f"readiness and is external monitoring only: {offenders}"
    )


def test_liveness_endpoint_has_exactly_one_owner():
    """`/livez` is spelled once, and `probeBackend` composes that owner."""
    sources = {p.name: p.read_text(encoding="utf-8") for p in sorted(JS.glob("*.js"))}
    owners = {
        name: src.count("'/livez'")
        for name, src in sources.items()
        if "'/livez'" in src
    }
    assert owners == {"api.js": 1}, f"the liveness URL must have one owner, api.js, not {sorted(owners)}"

    api = sources["api.js"]
    assert "const LIVENESS_PATH = '/livez';" in api
    assert api.count("fetch(LIVENESS_PATH") == 1, "a second liveness fetch appeared in api.js"
    livez_fetches = [
        (name, args)
        for name, src in sources.items()
        for args in _fetch_arguments(src)
        if "livez" in args.lower() or "LIVENESS_PATH" in args
    ]
    assert [name for name, _ in livez_fetches] == ["api.js"], (
        f"the liveness request must have one owner and one call site: {livez_fetches}")
    assert all(args.strip().startswith("LIVENESS_PATH") for _, args in livez_fetches)

    probe = _enclosing_block(api, "export function probeBackend(")
    assert "probeLiveness()" in probe, "probeBackend no longer asks the liveness owner"
    assert "fetch(" not in probe, "probeBackend built its own request"

    # Every other reachability consumer imports the owner instead of fetching.
    for name in ("app.js", "ws.js"):
        src = sources[name]
        assert re.search(r"import \{[^}]*\bprobeLiveness\b[^}]*\} from './api\.js';", src), (
            f"{name} does not import the shared reachability owner")
    rtt = _enclosing_block(sources["app.js"], "function _measureClientRTTFresh(")
    assert "probeLiveness()" in rtt, "the RTT sample stopped asking the liveness owner"
    assert "fetch(" not in rtt, "the RTT sample built its own request"
    foreground = _enclosing_block(sources["ws.js"], "document.addEventListener('visibilitychange'")
    assert "probeLiveness()" in foreground, "the foreground check stopped asking the liveness owner"
    assert "fetch(" not in foreground, "the foreground check built its own request"

    # A liveness 503 is shutdown, not a reachable-but-unready server: the owner
    # must read `res.ok`, not merely a settled promise.
    assert "return res.ok;" in sources["api.js"]


def test_liveness_route_and_connection_exemption_share_one_path_owner():
    """The `/livez` route must read `middleware.LIVENESS_PATH`, not its own literal.

    Runtime equality alone cannot catch two equal literals, so the AST
    assertion names the decorator's path expression: changing either owner
    independently fails here.
    """
    from backend import middleware
    from backend.main import app

    assert middleware.LIVENESS_PATH == "/livez"
    matches = [
        route for route in app.routes
        if getattr(route, "path", None) == middleware.LIVENESS_PATH
    ]
    assert len(matches) == 1, [getattr(route, "path", None) for route in app.routes]

    tree = ast.parse((ROOT / "backend" / "main.py").read_text(encoding="utf-8"))
    decorators = [
        deco
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for deco in node.decorator_list
        if isinstance(deco, ast.Call)
        and isinstance(deco.func, ast.Attribute)
        and deco.func.attr == "get"
        and deco.args
        and ast.unparse(deco.args[0]) == "LIVENESS_PATH"
    ]
    assert len(decorators) == 1, "the liveness route no longer uses the middleware constant"


def test_server_readiness_and_liveness_contracts_are_untouched():
    """The client fix must not migrate readiness into liveness.

    `/health` still answers the scheduler-and-model question (so it keeps being
    useful to monitoring), and `/livez` still depends only on process shutdown.
    """
    routes = (ROOT / "backend" / "routes.py").read_text(encoding="utf-8")
    health = routes[routes.index("def health_check("):routes.index("def liveness_check(")]
    live = routes[routes.index("def liveness_check("):routes.index("async def get_audit(")]
    assert "st.scheduler_running" in health and "st._healthy_model_count" in health
    assert "st._shutting_down" in live
    assert "scheduler_running" not in live and "_healthy_model_count" not in live


_API_STUBS = {
    "state.mjs": """
export const state = { _backendDown: false, _apiFailStreak: 0, _deployVersion: null };
export const _etags = {};
export function storageGet(key) {
  try {
    const store = globalThis.localStorage;
    return store ? store.getItem(key) : null;
  } catch (e) { return null; }
}
export function storageSet(key, value) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.setItem(key, String(value));
    return true;
  } catch (e) { return false; }
}
export function storageRemove(key) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.removeItem(key);
    return true;
  } catch (e) { return false; }
}
""",
    "utils.mjs": """
export const logError = () => {};
export const logDebug = () => {};
export const logWarn = () => {};
export const logInfo = () => {};
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const setWSStatusText = () => '';
""",
}


def _write_api_harness(tmp_path):
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _API_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    api = _read("api.js")
    api = api.replace("'./state.js'", "'./stubs/state.mjs'")
    api = api.replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "api.mjs").write_text(api, encoding="utf-8")


def test_probe_backend_answers_with_liveness_not_readiness(tmp_path):
    """Executed: readiness 503 + liveness 200 is reachable; the reverse is not."""
    _write_api_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';

const calls = [];
globalThis.__respond = () => { throw new Error('no route configured'); };
// `recoverBackend()` repaints the banner/live region when it clears the gate.
globalThis.document = { getElementById: () => null };
globalThis.fetch = async (url, opts) => {
  calls.push({ url: String(url), opts: opts || {} });
  return globalThis.__respond(String(url));
};
const ok = (status) => ({ ok: status >= 200 && status < 300, status, headers: { get: () => null } });
const asked = () => calls.map((c) => c.url);

const A = await import('./api.mjs');
const S = await import('./stubs/state.mjs');

// 1) The full-outage shape: every model offline, so readiness is 503 while the
//    process is serving normally. That server must be reported reachable.
globalThis.__respond = (url) => {
  if (url === '/health') return ok(503);
  if (url === '/livez') return ok(200);
  throw new Error('unexpected URL ' + url);
};
calls.length = 0;
assert.equal(await A.probeBackend(), true,
  'a reachable process behind 503 readiness was declared unreachable');
assert.deepEqual(asked(), ['/livez'],
  'the recovery gate asked the readiness endpoint instead of liveness');
assert.equal(S.state._backendDown, false);

// 2) Recovery from a real outage: a liveness 200 clears the gate.
S.state._backendDown = true;
S.state._apiFailStreak = 3;
calls.length = 0;
assert.equal(await A.probeBackend(), true);
assert.equal(S.state._backendDown, false, 'the recovery probe did not clear the gate');
assert.equal(S.state._apiFailStreak, 0);
assert.deepEqual(asked(), ['/livez']);

// 3) A 503 /health cannot set the gate by itself: no probe request was made to
//    it and the down flag stays exactly as it was.
S.state._backendDown = false;
calls.length = 0;
assert.equal(await A.probeBackend(), true);
assert.equal(S.state._backendDown, false,
  'a readiness 503 tripped the backend-down gate on its own');
assert.deepEqual(asked(), ['/livez']);

// 4) The opposite shape: readiness says healthy, liveness is unreachable. The
//    process is dead, so this is the unreachable answer.
globalThis.__respond = (url) => {
  if (url === '/health') return ok(200);
  if (url === '/livez') throw new Error('ECONNREFUSED');
  throw new Error('unexpected URL ' + url);
};
calls.length = 0;
assert.equal(await A.probeBackend(), false,
  'a dead liveness transport was reported reachable');
assert.deepEqual(asked(), ['/livez']);

// 5) A liveness 503 means shutdown, not readiness: still unreachable.
globalThis.__respond = (url) => (url === '/livez' ? ok(503) : ok(200));
assert.equal(await A.probeLiveness(), false);
assert.equal(await A.probeBackend(), false);

// The liveness answer must be fresh: a cached 200 cannot mask a process that
// stopped serving.
assert.equal(calls[calls.length - 1].opts.cache, 'no-store');
console.log('liveness reachability ok');
""")


# ws.js paints the socket dot from format.js's STATUS_DOT map; these harnesses
# copy the real module, so they provide that one export instead of the whole
# formatter. Keys mirror the production map; values are the pinned token classes.
_STATUS_DOT_STUB = """
export const STATUS_DOT = {
  online: 'bg-status-online',
  degraded: 'bg-status-degraded',
  error: 'bg-status-error',
  testing: 'bg-status-testing',
  unknown: 'bg-text-faint',
};
"""

_WS_STUBS = {
    "format.mjs": _STATUS_DOT_STUB,
    "state.mjs": """
export const state = {
  ws: null, _wsConnected: false, _wsRestarting: false, _lastWsMsg: 0,
  _backendDown: false, _apiFailStreak: 0, charts: {}, metrics: {},
  models: [], _modelMap: {}, providerOrder: [], providerSummaries: {},
  fetchedProviders: new Set(), _providerDataAt: {},
};
export const setMetrics = () => {};
export const adjustCount = () => {};
export const applyConfig = () => {};
export const beginConfigRequest = () => 1;
export const settleConfigRequest = () => {};
export const carryFullAuditResult = (prev, next) => next ?? prev;
export const applyArchivedProjection = () => [];
export const reconcileArchivedSummaries = () => [];
export const noteServerEvent = () => true;
export function storageGet(key) {
  try {
    const store = globalThis.localStorage;
    return store ? store.getItem(key) : null;
  } catch (e) { return null; }
}
export function storageSet(key, value) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.setItem(key, String(value));
    return true;
  } catch (e) { return false; }
}
export function storageRemove(key) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.removeItem(key);
    return true;
  } catch (e) { return false; }
}
""",
    "utils.mjs": """
export const isOK = () => true;
export const logError = () => {};
export const logInfo = () => {};
export const logWarn = () => {};
export const logDebug = () => {};
export const cap = (s) => String(s ?? '');
export const logTag = (...a) => a.filter(Boolean).join(' ');
export const stripEphemeral = (m) => m;
export const setWSStatusText = () => '';
""",
    "api.mjs": """
export const api = async () => null;
export const fetchProviderMetrics = async () => null;
export const fetchModelInfoCapabilities = async () => null;
export function recoverBackend() { globalThis.__recovered = true; }
export const probeBackend = async () => globalThis.__live === true;
export const probeLiveness = async () => globalThis.__live === true;
export const trackFail = () => {};
export const requestedMetricsScope = () => 'full';
export function setBackendUIHook() {}
""",
    "dom.mjs": """
export const refreshModelList = async () => null;
export const renderSchedule = () => {};
export const buildProviderSections = () => {};
export const modelKeys = () => new Set();
export const mergeModelInfo = () => {};
export const beginCapsRefresh = () => 1;
export const updateWSStatus = () => {};
""",
    "help.mjs": "export const renderHelpLegends = () => {};\n",
    "notifications.mjs": """
export const handleNotification = () => {};
export const refreshNotifHistory = () => {};
export const syncNotifSettingsUI = () => {};
""",
    "prefs.mjs": "export const syncWSPrefs = () => {};\n",
    "frame.mjs": "export const scheduleUI = () => {};\n",
    "chart.mjs": "export const clearModelChartCache = () => {};\nexport const getCardView = () => 'speed';\n",
    "filter.mjs": "export const refreshScoreRanges = () => {};\nexport const invalidateFilterCache = () => {};\n",
    "cache.mjs": "export const cacheSet = () => {};\n",
}


def test_a_quiet_healthy_socket_is_not_force_closed_and_self_close_is_not_an_outage(tmp_path):
    """S4-4: 'no application message for five minutes' is not 'the process is
    gone'. The protocol keepalive never reaches `onmessage`, and a quiet
    scheduler (health disabled / no due test) is healthy. `_checkStale` now asks
    the liveness owner and only closes an unreachable process; the client's own
    code-4000 close no longer feeds the reachability breaker."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    bodies = dict(_WS_STUBS)
    bodies["api.mjs"] = bodies["api.mjs"].replace(
        "export const probeLiveness = async () => globalThis.__live === true;",
        "export const probeLiveness = async () => { globalThis.__probes = (globalThis.__probes || 0) + 1; return globalThis.__live === true; };",
    ).replace(
        "export const trackFail = () => {};",
        "export function trackFail() { globalThis.__trackFail = (globalThis.__trackFail || 0) + 1; }",
    )
    for name, body in bodies.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("ws.js")
    for target in ("state", "utils", "format", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(src, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';

const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
globalThis.clearInterval = () => {};
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.document = {
  visibilityState: 'visible',
  addEventListener() {},
  getElementById: () => null,
};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; this.closed = null; sockets.push(this); }
  close(code, reason) { this.closed = { code, reason }; }
};
const ticks = () => new Promise((resolve) => setImmediate(resolve));
const check = async () => { intervals[intervals.length - 1].fn(); await ticks(); await ticks(); };

const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');
S.state._lastWsMsg = 0;
W.connectWS();
const ws = sockets[0];
ws.onopen({});
assert.equal(S.state._wsConnected, true);
assert.equal(intervals[intervals.length - 1].ms, 60000, 'the stale check interval moved');

// Five quiet minutes on a reachable server: no close, and the watermark moves
// so the next probe waits a full stale window.
S.state._lastWsMsg = Date.now() - 301000;
globalThis.__live = true;
await check();
assert.equal(ws.closed, null, 'a quiet but reachable socket was force-closed');
assert.equal(globalThis.__probes, 1, 'the quiet check did not ask the liveness owner');
assert.ok(Date.now() - S.state._lastWsMsg < 5000, 'the healthy probe did not advance the watermark');

// A heartbeat frame resets the watermark like any application message, so a
// quiet transport with a server heartbeat never reaches the liveness probe.
S.state._lastWsMsg = Date.now() - 301000;
const probes = globalThis.__probes;
ws.onmessage({ data: JSON.stringify({ type: 'heartbeat' }) });
await check();
assert.equal(globalThis.__probes, probes, 'a fresh heartbeat frame still probed');
assert.equal(ws.closed, null);

// The server is actually gone: the same quiet window closes once, with the
// client's stale code, and that self-close is not a reachability failure.
S.state._lastWsMsg = Date.now() - 301000;
globalThis.__live = false;
await check();
assert.deepEqual(ws.closed, { code: 4000, reason: 'stale' },
  'an unreachable process did not trigger the stale reconnect');
assert.equal(globalThis.__trackFail || 0, 0,
  'the client self-close fed the backend reachability breaker');
ws.onclose({ code: 4000 });
assert.equal(globalThis.__trackFail || 0, 0,
  'a code-4000 close was classified as a transport outage');
assert.equal(S.state._backendDown, false);

// A real transport close still feeds the breaker.
W.connectWS();
const ws2 = sockets[sockets.length - 1];
ws2.onopen({});
ws2.onclose({ code: 1006 });
assert.equal(globalThis.__trackFail, 1, 'a real transport close stopped feeding the breaker');
console.log('quiet socket liveness ok');
""")


def test_foreground_reachability_check_keeps_the_socket_on_a_ready_but_unready_server(tmp_path):
    """Executed: a 200 liveness answer never closes the socket, even when
    readiness (`/health`) would be 503; an unreachable process still does."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _WS_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    src = _read("ws.js")
    for target in ("state", "utils", "format", "api", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
        src = src.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(src, encoding="utf-8")

    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';

const listeners = {};
globalThis.document = {
  visibilityState: 'visible',
  addEventListener: (type, handler) => { (listeners[type] ||= []).push(handler); },
  getElementById: () => null,
};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; this.closed = null; sockets.push(this); }
  close(code, reason) { this.closed = { code, reason }; }
};
const ticks = () => new Promise((resolve) => setImmediate(resolve));

const W = await import('./ws.mjs');
const S = await import('./stubs/state.mjs');
assert.ok(listeners.visibilitychange && listeners.visibilitychange.length,
  'ws.js no longer listens for foreground changes');
const fire = () => { for (const handler of listeners.visibilitychange) handler(); };

W.connectWS();
const ws = sockets[0];
ws.onopen({});
assert.equal(S.state._wsConnected, true);

// livez 200 while /health would be 503 (provider outage): reachable.
globalThis.__live = true;
fire();
await ticks(); await ticks();
assert.equal(ws.closed, null,
  'a reachable backend with 503 readiness was treated as a dead transport');

// livez 503/transport failure: the process is gone, so reconnect.
globalThis.__live = false;
fire();
await ticks(); await ticks();
assert.deepEqual(ws.closed, { code: 4000, reason: 'stale' },
  'an unreachable process did not trigger the stale reconnect');
console.log('foreground liveness ok');
""")


# ── The dot follows the backend fact back to a live socket ──────────────────
# Regression: `api.js::_updateBackendUI` painted the red dot only while the
# backend was down, and `recoverBackend()` cleared the flag before calling it.
# There was no restoring branch, so after an API-only outage recovered the dot
# stayed `Offline`/red (`data-tip=ws_down`) beside a socket that was delivering.
# The socket vocabulary belongs to ws.js, so api.js reports the transition and
# ws.js paints it; api.js must never import ws.js.

_API_WS_STUBS = {
    "format.mjs": _STATUS_DOT_STUB,
    "state.mjs": """
export const state = {
  ws: null, _wsConnected: false, _wsRestarting: false, _lastWsMsg: 0,
  _backendDown: false, _apiFailStreak: 0, _deployVersion: null,
  charts: {}, metrics: {},
  models: [], _modelMap: {}, providerOrder: [], providerSummaries: {},
  fetchedProviders: new Set(), _providerDataAt: {},
};
export const _etags = {};
export const setMetrics = () => {};
export const adjustCount = () => {};
export const applyConfig = () => {};
export const beginConfigRequest = () => 1;
export const settleConfigRequest = () => {};
export const carryFullAuditResult = (prev, next) => next ?? prev;
export const applyArchivedProjection = () => [];
export const reconcileArchivedSummaries = () => [];
export const noteServerEvent = () => true;
export function storageGet(key) {
  try {
    const store = globalThis.localStorage;
    return store ? store.getItem(key) : null;
  } catch (e) { return null; }
}
export function storageSet(key, value) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.setItem(key, String(value));
    return true;
  } catch (e) { return false; }
}
export function storageRemove(key) {
  try {
    const store = globalThis.localStorage;
    if (!store) return false;
    store.removeItem(key);
    return true;
  } catch (e) { return false; }
}
""",
    "dom.mjs": """
export const refreshModelList = async () => null;
export const renderSchedule = () => {};
export const buildProviderSections = () => {};
export const modelKeys = () => new Set();
export const mergeModelInfo = () => {};
export const beginCapsRefresh = () => 1;
""",
    "help.mjs": "export const renderHelpLegends = () => {};\n",
    "notifications.mjs": """
export const handleNotification = () => {};
export const refreshNotifHistory = () => {};
export const syncNotifSettingsUI = () => {};
""",
    "prefs.mjs": "export const syncWSPrefs = () => {};\n",
    "frame.mjs": "export const scheduleUI = () => {};\n",
    "chart.mjs": "export const clearModelChartCache = () => {};\nexport const getCardView = () => 'speed';\n",
    "filter.mjs": "export const refreshScoreRanges = () => {};\nexport const invalidateFilterCache = () => {};\n",
    "cache.mjs": "export const cacheSet = () => {};\n",
}


def _write_api_ws_harness(tmp_path):
    """The real api.js and ws.js sharing one state/utils pair."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in _API_WS_STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
    (stubs / "utils.mjs").write_text(_read("utils.js"), encoding="utf-8")
    api = _read("api.js")
    api = api.replace("'./state.js'", "'./stubs/state.mjs'")
    api = api.replace("'./utils.js'", "'./stubs/utils.mjs'")
    (tmp_path / "api.mjs").write_text(api, encoding="utf-8")
    ws = _read("ws.js")
    ws = ws.replace("'./api.js'", "'./api.mjs'")
    for target in ("state", "utils", "format", "dom", "help", "notifications", "prefs", "frame", "chart", "filter", "cache"):
        ws = ws.replace(f"'./{target}.js'", f"'./stubs/{target}.mjs'")
    (tmp_path / "ws.mjs").write_text(ws, encoding="utf-8")


def test_api_recovery_restores_a_live_socket_dot(tmp_path):
    """API-only outage with a live socket: the dot must go back to Connected."""
    _write_api_ws_harness(tmp_path)
    _run_plain_node(tmp_path, r"""
import assert from 'node:assert/strict';

const makeEl = () => {
  const attrs = {};
  let text = '';
  return {
    className: '', attrs,
    get textContent() { return text; },
    set textContent(v) { text = String(v); },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    classList: { toggle() {}, add() {}, remove() {}, contains: () => false },
  };
};
const dot = makeEl();
const dotText = makeEl();
globalThis.__dot = dot;
globalThis.__dotText = dotText;
const listeners = {};
globalThis.document = {
  documentElement: { classList: { add() {}, remove() {} }, style: { setProperty() {} } },
  addEventListener: (type, handler) => { (listeners[type] ||= []).push(handler); },
  removeEventListener() {},
  getElementById: (id) => (id === 'ws-status' ? dot
    : id === 'ws-status-text' ? dotText : null),
  querySelector: () => null,
  querySelectorAll: () => [],
};
globalThis.window = {
  __STATIC_PREFIX__: '', __APP_NAME__: 'test', __LOG_LEVEL__: 3,
  innerWidth: 1280, addEventListener() {}, removeEventListener() {},
};
globalThis.location = { protocol: 'https:', host: 'stats.example' };
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.setInterval = () => 0;
globalThis.clearInterval = () => {};
const sockets = [];
globalThis.WebSocket = class {
  constructor(url) { this.url = url; this.closed = null; sockets.push(this); }
  close(code, reason) { this.closed = { code, reason }; }
};
const ticks = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };

const A = await import('./api.mjs');
assert.equal(typeof A.setBackendUIHook, 'function',
  'api.js has no way to hand the backend fact to the socket-status owner');
const S = await import('./stubs/state.mjs');
const W = await import('./ws.mjs');

W.connectWS();
sockets[0].onopen({});
assert.equal(dot.getAttribute('data-tip'), 'ws_connected', 'the live dot did not start connected');
assert.equal(dotText.textContent, 'Connected');
assert.match(dot.className, /bg-status-online/, 'the live dot does not paint the online token');

// An API-only outage: the socket is alive, the data path failed three times.
A.trackFail(); A.trackFail(); A.trackFail();
assert.equal(S.state._backendDown, true);
assert.equal(dot.getAttribute('data-tip'), 'ws_down', 'the outage did not paint the down dot');
assert.equal(dotText.textContent, 'Offline');
assert.match(dot.className, /bg-status-error/, 'the outage dot does not paint the error token');
assert.match(dot.className, /ws-dot-hollow/, 'the outage dot lost its non-colour ring');

// Recovery: ws.js re-renders the live socket from the socket fact, not the API
// flag. Pre-fix no restoring branch existed and the dot stayed Offline.
A.recoverBackend();
assert.equal(S.state._backendDown, false);
assert.equal(dot.getAttribute('data-tip'), 'ws_connected',
  'the recovered dot still says the server is down: ' + dot.getAttribute('data-tip'));
assert.equal(dotText.textContent, 'Connected', 'the live region kept the outage word');
assert.match(dot.className, /bg-status-online/, 'the recovered dot kept the danger colour');
assert.doesNotMatch(dot.className, /ws-dot-hollow/, 'the recovered dot kept the outage ring');

// No socket: the same API recovery renders the reconnect state, never a lie.
sockets[0].onclose({ code: 1006 });
assert.equal(dot.getAttribute('data-tip'), 'ws_disconnected');
S.state._backendDown = true;
S.state._apiFailStreak = 3;
A.setBackendUIHook && A.recoverBackend();
assert.equal(dot.getAttribute('data-tip'), 'ws_connecting',
  'with no socket the recovery painted a connected dot');
console.log('backend recovery dot ok');
""")
