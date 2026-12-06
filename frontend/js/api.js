// ETag-cached fetch wrapper + backend-down detection. All API calls funnel
// through here: 304 responses return null (callers must handle), consecutive
// failures trip `_backendDown` to short-circuit further calls.
import { state, _etags } from './state.js';
import { logError, logDebug, logWarn, logInfo, logTag } from './utils.js';

const _FAIL_THRESHOLD = 3;

// One status classifier for every non-OK answer `api()` and the dedicated
// fetchers receive. Two facts must never be conflated:
//
//   reachability  the server did not answer. Only a 5xx (the server/gateway
//                 could not serve) or a transport rejection advances the
//                 circuit breaker. A 4xx is the server's own answer: the same
//                 request will be refused again, but the server is reachable,
//                 so three of them must not paint "Server unreachable" and
//                 suppress every later API call.
//   retry         the user may usefully try again. 408/425/429 are 4xx but
//                 transient backpressure/timeouts; all 5xx are handled as
//                 transient under the existing breaker contract. A permanent
//                 4xx (400/404/409/422) is not retried: the same window or
//                 model would be refused again.
//
// 304 is a conditional-GET success, and any other 3xx is a protocol anomaly
// (fetch already followed redirects, so one surfacing here is not an outage).
export const HTTP_ANSWER = Object.freeze({
  SUCCESS: 'success',
  REFUSED: 'refused',
  TRANSIENT: 'transient',
  SERVER_ERROR: 'server_error',
  PROTOCOL: 'protocol',
});

export function classifyHttpStatus(status) {
  if (status === 304) return { kind: HTTP_ANSWER.SUCCESS, retry: false, reachability: false };
  if (status >= 500 && status <= 599) {
    return { kind: HTTP_ANSWER.SERVER_ERROR, retry: true, reachability: true };
  }
  if (status === 408 || status === 425 || status === 429) {
    return { kind: HTTP_ANSWER.TRANSIENT, retry: true, reachability: false };
  }
  if (status >= 400 && status <= 499) {
    return { kind: HTTP_ANSWER.REFUSED, retry: false, reachability: false };
  }
  return { kind: HTTP_ANSWER.PROTOCOL, retry: false, reachability: false };
}

// The live region is always rendered (visually hidden), and only its text
// changes on the transition: a status region that is display:none at load and
// becomes visible with the message is not reliably announced.
const _DOWN_BANNER_TEXT = 'Server unreachable - retrying automatically';

// The backend-down fact lives here, but the socket-status vocabulary belongs to
// ws.js. A registration hook keeps the dependency pointing ws -> api (never
// api -> ws): api.js reports `{down}` on every transition and ws.js paints the
// dot. Without it `recoverBackend()` cleared the flag before `_updateBackendUI`
// ran and no restoring branch existed, so an API-only outage left a live socket
// labelled Offline for the rest of the session.
let _backendUIHook = null;

export function setBackendUIHook(fn) {
  _backendUIHook = fn;
}

function _updateBackendUI() {
  const banner = document.getElementById('backend-down-banner');
  const live = document.getElementById('backend-status-live');
  const text = state._backendDown ? _DOWN_BANNER_TEXT : '';
  if (banner) {
    banner.classList.toggle('hidden', !state._backendDown);
    if (banner.textContent !== text) banner.textContent = text;
  }
  if (live && live.textContent !== text) live.textContent = text;
  if (_backendUIHook) _backendUIHook({ down: state._backendDown });
}

export function recoverBackend() {
  // A successful socket open or liveness answer is proof of reachability even
  // when the breaker never tripped. Clearing the streak only on the down->up
  // transition let it survive every successful reconnect, so three transient
  // closes separated by good opens were miscounted as "3+ consecutive
  // failures". Failures after the open still accumulate from zero.
  state._apiFailStreak = 0;
  if (!state._backendDown) return;
  state._backendDown = false;
  _updateBackendUI();
}

// ── Reachability: liveness, never readiness ────────────────────────────────
// Two endpoints answer two different questions; conflating them made a healthy
// server look unreachable:
//
//   /livez   LIVENESS  - 200 while this process serves requests, 503 only once
//                        shutdown begins. It never depends on scheduler or
//                        provider state.
//   /health  READINESS - 503 while the scheduler is not ready OR no model is
//                        online/degraded, which is exactly a full provider
//                        outage and the first minute after a restart. That is
//                        still a reachable server, so `/health` belongs to
//                        external monitoring/orchestrators only.
//
// The backend-down gate and its recovery poll ask the liveness question, so
// every reachability check goes through `probeLiveness()` - the single place
// that spells the endpoint.
const LIVENESS_PATH = '/livez';
// The stale watchdog ticks every 60 s, so the bound must be comfortably below
// one tick: a hung TCP/TLS path then releases the latch and the next tick can
// retry, while 10 s without an answer is already "unreachable" for the
// reachability decision this probe feeds.
export const LIVENESS_TIMEOUT_MS = 10_000;

// Resolves `true` only for a 2xx liveness answer. A transport failure or a
// timeout rejects; callers map that to "unreachable" where they own the recovery
// decision. The timeout lives here, at the one owner of the endpoint, so no
// caller can leave a liveness promise pending forever.
export async function probeLiveness() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), LIVENESS_TIMEOUT_MS);
  try {
    const res = await fetch(LIVENESS_PATH, { cache: 'no-store', signal: controller.signal });
    return res.ok;
  } finally {
    clearTimeout(timer);
  }
}

export function probeBackend() {
  return probeLiveness().then(up => {
    if (!up) return false;
    recoverBackend();
    return true;
  }).catch(() => false);
}

function _onApiResult(ok) {
  if (ok) {
    if (state._apiFailStreak > 0) logInfo(logTag('API', '←', 'Recovered', `${state._apiFailStreak} failed`));
    state._apiFailStreak = 0;
    recoverBackend();
  } else {
    state._apiFailStreak++;
    if (!state._backendDown && state._apiFailStreak >= _FAIL_THRESHOLD) {
      state._backendDown = true;
      logWarn(logTag('API', '←', 'Down', `${_FAIL_THRESHOLD}+ consecutive failures`));
      _updateBackendUI();
    }
  }
}

export function trackFail() {
  _onApiResult(false);
}

// ── Push subscription validation ───────────────────────────────────────────
// `api()` collapses 304, every non-2xx, transport errors and the backend-down
// short-circuit into `null`. For a push validate that is not an answer: only an
// explicit `200 {valid:false}` may destroy a subscription, everything else is
// "unknown" and leaves it alone for a later run.
export const PUSH_VALIDATE = { VALID: 'valid', INVALID: 'invalid', UNKNOWN: 'unknown' };

// Single classification owner, shared by initPush() and _isPushActive().
export function pushValidateOutcome(status, body) {
  if (status !== 200) return PUSH_VALIDATE.UNKNOWN;
  if (body?.valid === true) return PUSH_VALIDATE.VALID;
  if (body?.valid === false) return PUSH_VALIDATE.INVALID;
  return PUSH_VALIDATE.UNKNOWN;
}

// What the client may do with a browser subscription for each outcome. Only a
// definitive `invalid` may destroy it; `unknown` keeps everything for a later
// page load to re-check.
export function pushValidateAction(outcome) {
  if (outcome === PUSH_VALIDATE.INVALID) return 'unsubscribe';
  if (outcome === PUSH_VALIDATE.VALID) return 'resync';
  return 'keep';
}

// The push read routes prove ownership with the active subscription's auth
// secret. The header name and the omit-when-absent rule live here; callers
// supply the secret they already hold, so it is never copied into a query
// string or a log line.
export function pushAuthHeaders(auth) {
  return auth ? { 'X-Push-Auth': auth } : {};
}

// `cache: 'no-store'` keeps a cached 200 from turning into a conditional 304
// that would be indistinguishable from a transport failure here.
export async function validatePushSubscription(clientId, auth) {
  if (state._backendDown) {
    logDebug(logTag('Push', '\u2190', 'Validate', 'unknown (backend down)'));
    return PUSH_VALIDATE.UNKNOWN;
  }
  const url = `/api/push/validate?client_id=${encodeURIComponent(clientId)}`;
  try {
    const res = await fetch(url, { cache: 'no-store', headers: pushAuthHeaders(auth) });
    const body = res.status === 200 ? await res.json() : null;
    const outcome = pushValidateOutcome(res.status, body);
    if (outcome === PUSH_VALIDATE.UNKNOWN) {
      logWarn(logTag('Push', '\u2190', 'Validate', 'unknown', String(res.status)));
    }
    return outcome;
  } catch (err) {
    logError(logTag('Push', '\u2190', 'Error', 'Validate'), err);
    return PUSH_VALIDATE.UNKNOWN;
  }
}

// ── Deploy version polling ─────────────────────────────────────────────────
// Single decision owner for the 60 s poll. A version change always reloads,
// including the first poll after an outage: the poll could not have observed
// the new version while the API short-circuited, so adopting it silently left
// an old bundle running against new lazily-imported modules (version skew).
export function deployVersionAction(prev, next) {
  if (!next) return 'ignore';
  if (prev == null) return 'adopt';
  return next === prev ? 'adopt' : 'reload';
}

// One classifier for a non-OK response, shared by `api()` and every dedicated
// fetcher, so the "every failure is logged" rule has a single owner and the line
// always names the endpoint and the status. 304 means "your copy is current"
// (`api()` and the ETag'd helpers return before this point; a helper that sends
// no ETag can still receive one from a proxy), so it stays a success. Without
// this branch the six dedicated fetchers returned null in silence: the only
// trace was a streak counter, so a dashboard pinned to a stale registry left no
// evidence at all.
//
// `account` separates a data-path answer from a route-specific one. The
// backend-wide streak and the offline banner describe "the server is not
// answering"; /api/providers alone failing says nothing about that (liveness,
// the socket and /api/metrics can all be healthy), so the registry passes false
// and reports through its own load fact instead.
function _httpAnswer(path, res, account = true) {
  const verdict = classifyHttpStatus(res.status);
  if (verdict.kind === HTTP_ANSWER.SUCCESS) { if (account) _onApiResult(true); return null; }
  if (!state._backendDown) {
    logError(logTag('API', '←', 'Error', String(res.status), path), new Error(`HTTP ${res.status}`));
  }
  // A 4xx keeps the status line (the request was refused) but never feeds the
  // reachability streak. It is still a completed HTTP answer, so it resets the
  // streak (in the same direction as any success): otherwise two real 5xx
  // separated by a 400 would trip the breaker on a stale count. A 5xx is the
  // only status that says the server could not answer at all.
  if (account) _onApiResult(!verdict.reachability);
  return null;
}

// One owner for "this validator describes a body this page accepted". A fetch
// response exposes its headers before the body is read, so filing the ETag from
// the response object itself stores a validator for a representation that was
// never applied: one truncated 200 (or a proxy's HTML page) pins the route to
// 304 for the rest of the session. Every helper calls this only on its
// `res.ok` path, after `json()` resolved; `etagKey === null` means the body is
// a different representation (a filtered registry) and must not file the cached
// entity's validator. `accept` is the caller's acceptance gate (config passes
// the same generation-checked apply owner): a body it rejects is returned as
// `null` and files nothing, so a stale/rejected config body can never poison
// the conditional cache. An accepted replacement with no validator clears the
// old one, because that validator no longer describes the held body and a 304
// for it would falsely "confirm" an unchanged representation.
async function _acceptJson(res, etagKey, accept = null) {
  const body = await res.json();
  if (!etagKey) return body;
  if (accept && accept(body) === false) return null;
  const etag = res.headers.get('ETag');
  if (etag) _etags[etagKey] = etag;
  else delete _etags[etagKey];
  return body;
}

// A refusal is the server's own answer (a non-OK response carrying the shared
// `{"error": ...}` body), not a transport failure: the modal can print WHY the
// chart or history request was not served instead of the generic retry copy.
// The slot carries the classifier's `retry` flag, so a transient 4xx
// (408/425/429) or a 5xx keeps its Retry control while a permanent 400/404
// prints the reason without offering a request that would be refused again.
//
// One slot per request family and model, tagged with that request's sequence.
// Clearing at request start is not enough on its own: an older response can
// land after a newer request has started, and an untagged slot would let the
// newer message-less failure read the older refusal. `_setRefusal` drops a
// response whose sequence is no longer current.
const _refusals = new Map();
const _refusalSeq = new Map();

function _refusalKey(kind, modelKey) { return `${kind}\u0000${modelKey}`; }

export function requestRefusal(kind, modelKey) {
  return _refusals.get(_refusalKey(kind, modelKey)) || null;
}

function _nextRefusalSeq(kind, modelKey) {
  const key = _refusalKey(kind, modelKey);
  const seq = (_refusalSeq.get(key) || 0) + 1;
  _refusalSeq.set(key, seq);
  return seq;
}

function _setRefusal(kind, modelKey, refusal, seq) {
  const key = _refusalKey(kind, modelKey);
  if (seq !== _refusalSeq.get(key)) return;
  if (refusal) _refusals.set(key, refusal);
  else _refusals.delete(key);
}

async function _refusalMessage(path, res) {
  const verdict = classifyHttpStatus(res.status);
  // A 304 is a conditional-GET success with an empty body, never a refusal.
  if (verdict.kind === HTTP_ANSWER.SUCCESS) return null;
  // The status line is logged by `_httpAnswer`; a 4xx body that is not the
  // shared `{"error": ...}` shape (for example a proxy's HTML page) is a real
  // protocol anomaly, so its parse failure is logged too rather than dropped.
  const body = await res.json().catch(err => {
    logError(logTag('API', '←', 'Error', 'RefusalBody', path), err);
    return null;
  });
  const text = typeof body?.error === 'string' && body.error ? body.error : null;
  return text ? { text, retry: verdict.retry } : null;
}

export async function api(path, opts = {}) {
  if (state._backendDown) return null;
  logDebug(logTag('API', '→', 'Fetch', path));
  const { pushAuth, accept = null, onNotModified = null, ...requestOpts } = opts;
  const headers = requestOpts.headers || {};
  if (_etags[path]) headers['If-None-Match'] = _etags[path];
  Object.assign(headers, pushAuthHeaders(pushAuth));
  try {
    const res = await fetch(path, { ...requestOpts, headers });
    if (res.status === 304) {
      _onApiResult(true);
      if (onNotModified) onNotModified();
      return null;
    }
    if (!res.ok) return _httpAnswer(path, res);
    // Success accounting follows the accepted body: a 200 whose body never
    // arrives is a failure, not a success that briefly resets the streak.
    const body = await _acceptJson(res, path, accept);
    _onApiResult(true);
    return body;
  } catch (err) {
    if (!state._backendDown) logError(logTag('API', '←', 'Error', 'Fetch', path), err);
    _onApiResult(false);
    return null;
  }
}


const _inFlightMetrics = new Map();

// The one "did this request cover the whole dashboard?" answer. `setMetrics`
// needs it because a partial body may add a provider summary but never prune
// one: the provider it omits was simply not asked about, not removed. Provider
// names are data, so coverage is a set comparison, never a string match.
export function requestedMetricsScope(providerNames) {
  const all = state.providerOrder;
  if (!providerNames?.length || !all.length) return 'partial';
  if (providerNames.length !== all.length) return 'partial';
  const asked = new Set(providerNames);
  return all.every(p => asked.has(p)) ? 'full' : 'partial';
}

export function fetchProviderMetrics(providerNames, options) {
  if (state._backendDown || !providerNames.length) return Promise.resolve(null);
  // Provider names are user config, not a URL grammar: `&`, `#`, `+` and `%`
  // must be percent-encoded or the query truncates (`A&B` sends `providers=A`
  // and an extra `B` parameter) and every poll for that provider is wrong.
  const params = new URLSearchParams({ providers: providerNames.join(',') });
  if (options?.detailProviders !== undefined) params.set('detail_providers', options.detailProviders.join(','));
  if (options?.cardBuckets) params.set('card_buckets', '1');
  const qs = params.toString();
  const existing = _inFlightMetrics.get(qs);
  if (existing) return existing;
  const url = `/api/metrics?${qs}`;
  const promise = (async () => {
    try {
      const headers = {};
      const etagKey = `/api/metrics?${qs}`;
      if (_etags[etagKey]) headers['If-None-Match'] = _etags[etagKey];
      const res = await fetch(url, { headers });
      if (res.status === 304) { _onApiResult(true); return null; }
      if (!res.ok) return _httpAnswer(url, res);
      // Same ordering as `api()`: the streak advances only for a body this
      // request actually delivered.
      const body = await _acceptJson(res, etagKey);
      _onApiResult(true);
      return body;
    } catch (err) {
      logError(logTag('API', '\u2190', 'Error', 'ProviderMetrics', providerNames.join(',')), err);
      _onApiResult(false);
      return null;
    } finally {
      _inFlightMetrics.delete(qs);
    }
  })();
  _inFlightMetrics.set(qs, promise);
  return promise;
}

// ── Registry answers ───────────────────────────────────────────────────────
// `api()` collapses 304, every non-2xx, transport errors and the backend-down
// short-circuit into `null`, which cannot distinguish "not modified" from "not
// loaded". The registry needs that distinction: a 304 proves the rendered copy
// is current (a success, never a load failure, and never a reason to retry)
// while a failed fetch must arm the 15 s retry. One outcome object is also what
// makes the registry's failure accounting its own: it never feeds the
// backend-wide streak, the offline banner or the socket.
//
// The route caches exactly one entity — the unfiltered registry
// (`providers_cache`) — so revalidation is ETag'd like every other helper: send
// `If-None-Match` for the unfiltered shape and store the answer's ETag. A
// filtered body is a DIFFERENT representation, so it must never carry the
// cached validator: a 304 there would hand the caller the full registry as if
// it were the filtered one.
export const REGISTRY_FAILED = Object.freeze({ ok: false, unchanged: false, providers: null });
export const REGISTRY_UNCHANGED = Object.freeze({ ok: true, unchanged: true, providers: null });

export async function fetchProviders(providerNames) {
  if (state._backendDown) return REGISTRY_FAILED;
  const params = new URLSearchParams();
  if (providerNames?.length) params.set('providers', providerNames.join(','));
  const qs = params.toString();
  const url = `/api/providers${qs ? '?' + qs : ''}`;
  const etagKey = '/api/providers';
  const headers = {};
  if (!qs && _etags[etagKey]) headers['If-None-Match'] = _etags[etagKey];
  try {
    const res = await fetch(url, { headers });
    if (res.status === 304) {
      // Only the unfiltered entity has a validator, so only it can answer
      // "your copy is current". A 304 for a filtered body names a
      // representation this page never sent a validator for: report one
      // route-specific failure (no retry loop here; the page's own recovery
      // tick owns cadence) instead of handing back the full registry shape.
      if (qs) {
        logError(logTag('API', '←', 'Error', '304', url),
          new Error('HTTP 304 for a filtered registry representation'));
        return REGISTRY_FAILED;
      }
      return REGISTRY_UNCHANGED;
    }
    if (!res.ok) {
      _httpAnswer(url, res, false);
      return REGISTRY_FAILED;
    }
    // A filtered body is a different representation: never file (or send) the
    // unfiltered entity's validator for it.
    return { ok: true, unchanged: false, providers: await _acceptJson(res, qs ? null : etagKey) };
  } catch (err) {
    logError(logTag('API', '\u2190', 'Error', 'Providers', providerNames?.join(',')), err);
    return REGISTRY_FAILED;
  }
}


export async function fetchModelInfoCapabilities() {
  if (state._backendDown) return null;
  const path = '/api/model-info';
  try {
    const headers = {};
    if (_etags[path]) headers['If-None-Match'] = _etags[path];
    const res = await fetch(path, { headers });
    if (res.status === 304) { _onApiResult(true); return null; }
    if (!res.ok) return _httpAnswer(path, res);
    // Same ordering as `api()`: an unread 200 is not a success.
    const body = await _acceptJson(res, path);
    _onApiResult(true);
    return body;
  } catch (err) {
    logError(logTag('API', '\u2190', 'Error', 'ModelInfo', 'capabilities'), err);
    _onApiResult(false);
    return null;
  }
}


export async function fetchModelInfoDetail(modelKey, includeHistory = false) {
  if (state._backendDown) return null;
  const params = new URLSearchParams({model: modelKey});
  if (includeHistory) params.set('history', '1');
  const url = `/api/model-info?${params}`;
  try {
    const res = await fetch(url);
    if (!res.ok) return _httpAnswer(url, res);
    // These routes never file a validator, so `_acceptJson(res, null)` is only
    // the shared "parse, then count the success" step: an unread 200 is not a
    // success.
    const body = await _acceptJson(res, null);
    _onApiResult(true);
    return body;
  } catch (err) {
    logError(logTag('API', '\u2190', 'Error', 'ModelInfo', modelKey), err);
    _onApiResult(false);
    return null;
  }
}

export async function fetchChartData(modelKey, since, buckets, type = 'card', testType = 'benchmark', view = 'speed', until = null) {
  // Clear this model's last chart refusal first: only the request in flight may
  // leave a reason to show. The sequence rejects a response that lost the race
  // to a newer request.
  const refusalSeq = _nextRefusalSeq('chart', modelKey);
  _setRefusal('chart', modelKey, null, refusalSeq);
  if (state._backendDown) return null;
  const params = new URLSearchParams({model: modelKey, type, buckets: String(buckets), test_type: testType, view});
  if (since != null) params.set('since', String(since));
  if (until != null) params.set('until', String(until));
  const url = `/api/metrics?${params}`;
  logDebug(logTag('API', '→', 'ChartData', `${modelKey} ${testType} ${type} ${view}`));
  try {
    const res = await fetch(url);
    if (!res.ok) {
      _setRefusal('chart', modelKey, await _refusalMessage(url, res), refusalSeq);
      return _httpAnswer(url, res);
    }
    // Same body-first accounting as `api()`; this route files no validator.
    const body = await _acceptJson(res, null);
    _onApiResult(true);
    return body;
  } catch (err) {
    logError(logTag('API', '\u2190', 'Error', 'ChartData', modelKey), err);
    _onApiResult(false);
    return null;
  }
}

export const HISTORY_PAGE_SIZE = 50;

export async function fetchHistory(modelKey, before = null, limit = HISTORY_PAGE_SIZE, testType = 'benchmark', since = null, until = null, sort = null, beforeId = null) {
  // Same rule as the chart fetch: only the request in flight may leave a
  // refusal message for this model's history notice, and its sequence rejects a
  // response that lost the race.
  const refusalSeq = _nextRefusalSeq('history', modelKey);
  _setRefusal('history', modelKey, null, refusalSeq);
  if (state._backendDown) return null;
  const params = new URLSearchParams({model: modelKey, type: 'history', limit: String(limit), test_type: testType});
  if (before != null) params.set('before', String(before));
  // Second half of the (ts_epoch, id) cursor. Omitted for legacy rows that have
  // no row_id, so the server keeps using the timestamp-only path.
  if (beforeId != null) params.set('before_id', String(beforeId));
  if (since != null) params.set('since', String(since));
  if (until != null) params.set('until', String(until));
  if (sort != null) params.set('sort', sort);
  const url = `/api/metrics?${params}`;
  logDebug(logTag('API', '→', 'History', `${modelKey} ${testType} before=${before} before_id=${beforeId} since=${since} until=${until} sort=${sort} limit=${limit}`));
  try {
    const res = await fetch(url);
    if (!res.ok) {
      _setRefusal('history', modelKey, await _refusalMessage(url, res), refusalSeq);
      return _httpAnswer(url, res);
    }
    // Same body-first accounting as the other helpers; history files no ETag.
    const body = await _acceptJson(res, null);
    _onApiResult(true);
    return body;
  } catch (err) {
    logError(logTag('API', '\u2190', 'Error', 'History', modelKey), err);
    _onApiResult(false);
    return null;
  }
}

