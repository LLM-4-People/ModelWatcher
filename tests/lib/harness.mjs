// Browser harness shared by perf-test, stress-ui, and stress-profile.
//
// Playwright is the only external dependency. Instrumentation is installed via
// context.addInitScript BEFORE any app script: it wraps WebSocket (to observe
// the app's real connection and to dispatch MessageEvents on it), collects
// LCP/CLS/long tasks, and exposes small measurement probes on window.
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright';
import {
  ENDPOINTS,
  SELECTORS,
  TIMEOUTS,
  VIEWPORT,
  slugModelKey,
} from './config.mjs';

export class HarnessError extends Error {}

export function withTimeout(promise, ms, label) {
  return new Promise((resolve, reject) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      reject(new HarnessError(`${label} timed out after ${ms} ms`));
    }, ms);
    Promise.resolve(promise).then(
      (value) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        clearTimeout(timer);
        if (settled) {
          // The timeout already rejected the caller, but the underlying work
          // must not become an unhandled rejection.
          console.error(`${label} failed after timeout: ${error?.message || error}`);
          return;
        }
        settled = true;
        reject(error);
      },
    );
  });
}

export function median(values) {
  const sorted = values
    .filter((v) => typeof v === 'number' && Number.isFinite(v))
    .sort((a, b) => a - b);
  if (!sorted.length) return null;
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

export function maxValue(values) {
  const nums = values.filter((v) => typeof v === 'number' && Number.isFinite(v));
  return nums.length ? Math.max(...nums) : null;
}

export async function fetchJson(url, timeoutMs = TIMEOUTS.serverMs) {
  let response;
  try {
    response = await fetch(url, {
      headers: { accept: 'application/json' },
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (error) {
    const detail = error?.cause?.message || error?.message || String(error);
    throw new HarnessError(`Request failed: ${url} (${detail})`);
  }
  if (!response.ok) {
    throw new HarnessError(`Request failed: ${url} returned HTTP ${response.status}`);
  }
  try {
    return await response.json();
  } catch (error) {
    throw new HarnessError(`Invalid JSON from ${url}: ${error.message}`);
  }
}

function flattenProviders(providers) {
  const models = [];
  for (const [providerName, provider] of Object.entries(providers || {})) {
    for (const model of provider?.models || []) {
      models.push({ ...model, provider: model.provider || providerName });
    }
  }
  return models;
}

/**
 * Fail fast with the exact URL tried when the app is not running. A 503 from
 * /health is reachable (scheduler/models degraded), so it is a warning only.
 */
export async function assertServerReachable(baseUrl) {
  const healthUrl = new URL(ENDPOINTS.health, baseUrl).href;
  let response;
  try {
    response = await fetch(healthUrl, {
      headers: { accept: 'application/json' },
      signal: AbortSignal.timeout(TIMEOUTS.serverMs),
    });
  } catch (error) {
    const detail = error?.cause?.message || error?.message || String(error);
    throw new HarnessError(
      `Cannot reach ModelWatcher at ${healthUrl}: ${detail}. ` +
      'Start the app or set MW_TEST_URL to the instance under test.',
    );
  }
  if (!response.ok) {
    console.warn(
      `Warning: ${healthUrl} returned HTTP ${response.status}; ` +
      'continuing because the server is reachable.',
    );
  }

  const providersUrl = new URL(ENDPOINTS.providers, baseUrl).href;
  const providers = await fetchJson(providersUrl);
  const models = flattenProviders(providers);
  if (!models.length) {
    throw new HarnessError(
      `No models are configured at ${providersUrl}. ` +
      'Add at least one model to config/models.yaml before running browser tests.',
    );
  }
  return { healthStatus: response.status, providers, models, providersUrl };
}

export async function launchBrowser() {
  return chromium.launch({
    headless: true,
    timeout: TIMEOUTS.browserLaunchMs,
    args: [
      '--disable-dev-shm-usage',
      '--enable-precise-memory-info',
      '--disable-background-timer-throttling',
      '--disable-renderer-backgrounding',
    ],
  });
}

export async function createContext(browser, { harPath = null } = {}) {
  const options = {
    viewport: VIEWPORT,
    deviceScaleFactor: 1,
    locale: 'en-US',
    timezoneId: 'UTC',
    colorScheme: 'dark',
  };
  if (harPath) {
    fs.mkdirSync(path.dirname(harPath), { recursive: true });
    options.recordHar = { path: harPath, mode: 'full', content: 'embed' };
  }
  return browser.newContext(options);
}

/**
 * Runs in every page before application code. Must stay self-contained: no
 * imports, no closures over Node values (cfg is the serialized argument).
 */
function mwHarnessInit(cfg) {
  const H = {
    sockets: [],
    longTasks: [],
    lcpMs: null,
    cls: 0,
    frames: 0,
    frameFirst: 0,
    frameLast: 0,
    framesRunning: false,
    initErrors: [],
    toastPeak: 0,
    toastAdds: 0,
    observers: [],
  };
  window.__mwHarness = H;
  H.toastSeen = new WeakSet();
  const S = (cfg && cfg.selectors) || {};

  if (cfg && cfg.notificationsEnabled) {
    try {
      const prefs = {
        enabled: true,
        popups: true,
        offline: true,
        recovered_offline: true,
        recovered_degraded: true,
        degraded: true,
        degraded_tps: true,
        degraded_tps_tier: null,
        recovered_tps: true,
        degraded_ttft: true,
        degraded_ttft_tier: null,
        recovered_ttft: true,
        provider_changed: true,
        model_changed: true,
        providers: [],
      };
      localStorage.setItem('mw_notif_settings', JSON.stringify(prefs));
    } catch (error) {
      H.initErrors.push(`notif settings: ${String(error)}`);
    }
  }

  // Wrap WebSocket so the app's socket stays a native WebSocket while the
  // harness can (a) time its handshake and (b) dispatch the exact MessageEvent
  // its onmessage handler would receive from the network.
  const NativeWS = window.WebSocket;
  if (typeof NativeWS === 'function') {
    const HarnessWS = function HarnessWS(url, protocols) {
      const socket = protocols === undefined
        ? new NativeWS(url)
        : new NativeWS(url, protocols);
      const record = {
        url: String(url),
        instance: socket,
        createdAt: performance.now(),
        openedAt: null,
        openMs: null,
      };
      H.sockets.push(record);
      socket.addEventListener('open', () => {
        record.openedAt = performance.now();
        record.openMs = record.openedAt - record.createdAt;
      }, { once: true });
      return socket;
    };
    HarnessWS.prototype = NativeWS.prototype;
    for (const key of ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']) {
      try {
        HarnessWS[key] = NativeWS[key];
      } catch (error) {
        H.initErrors.push(`websocket constant ${key}: ${String(error)}`);
      }
    }
    window.WebSocket = HarnessWS;
  }

  const observe = (type, handler) => {
    try {
      const observer = new PerformanceObserver(handler);
      observer.observe({ type, buffered: true });
      H.observers.push(observer);
    } catch (error) {
      H.initErrors.push(`${type} observer: ${String(error)}`);
    }
  };

  observe('largest-contentful-paint', (list) => {
    for (const entry of list.getEntries()) H.lcpMs = entry.startTime;
  });
  observe('layout-shift', (list) => {
    for (const entry of list.getEntries()) {
      if (!entry.hadRecentInput) H.cls += entry.value;
    }
  });
  observe('longtask', (list) => {
    for (const entry of list.getEntries()) {
      H.longTasks.push({ startTime: entry.startTime, duration: entry.duration });
    }
  });

  (function frameLoop() {
    if (H.framesRunning) {
      const now = performance.now();
      if (!H.frameFirst) H.frameFirst = now;
      H.frameLast = now;
      H.frames += 1;
    }
    requestAnimationFrame(frameLoop);
  }());

  H.nodeCount = () => document.getElementsByTagName('*').length;
  H.heapMb = () => (
    performance.memory ? performance.memory.usedJSHeapSize / (1024 * 1024) : null
  );
  H.resetLongTasks = () => { H.longTasks.length = 0; };
  H.longTaskStats = () => {
    let maxMs = 0;
    let totalMs = 0;
    for (const task of H.longTasks) {
      maxMs = Math.max(maxMs, task.duration);
      totalMs += task.duration;
    }
    return { count: H.longTasks.length, maxMs, totalMs };
  };
  H.startFrames = () => {
    H.frames = 0;
    H.frameFirst = 0;
    H.frameLast = 0;
    H.framesRunning = true;
    H.toastPeak = H.toastCount();
    H.toastAdds = 0;
    H.toastSeen = new WeakSet();
    const container = document.querySelector(S.toastContainer);
    if (container) {
      for (const toast of container.children) H.toastSeen.add(toast);
    }
  };
  H.trackToasts = () => {
    const container = document.querySelector(S.toastContainer);
    if (!container) return;
    for (const toast of container.children) {
      if (!H.toastSeen.has(toast)) {
        H.toastSeen.add(toast);
        H.toastAdds += 1;
      }
    }
  };
  H.stopFrames = () => {
    H.framesRunning = false;
    const durationMs = H.frameLast > H.frameFirst ? H.frameLast - H.frameFirst : 0;
    const fps = H.frames > 1 && durationMs > 0
      ? ((H.frames - 1) / durationMs) * 1000
      : 0;
    return { frames: H.frames, durationMs, fps };
  };
  H.toastCount = () => (
    document.querySelector(S.toastContainer)?.children.length || 0
  );
  H.firstCardSlug = () => (
    document.querySelector(S.modelCard)?.dataset.modelKey || null
  );

  H.openModalAndMeasure = (opts) => new Promise((resolve) => {
    const options = Object.assign({
      expectChart: false,
      chartTimeoutMs: 5000,
      noChartSettleMs: 250,
      modalTimeoutMs: 8000,
    }, opts || {});

    const card = document.querySelector(S.modelCard);
    if (!card) {
      resolve({ error: 'no model card found' });
      return;
    }
    const modal = document.querySelector(S.modal);
    if (modal && !modal.classList.contains('hidden')) {
      resolve({ error: 'modal already open' });
      return;
    }

    const t0 = performance.now();
    let modalMs = null;
    card.click();

    const poll = () => {
      const now = performance.now();
      if (
        modalMs === null &&
        modal &&
        !modal.classList.contains('hidden') &&
        modal.getBoundingClientRect().height > 0
      ) {
        modalMs = now - t0;
      }

      const canvas = document.querySelector(S.modalChart);
      const placeholder = document.querySelector(S.modalChartPlaceholder);
      const painted = Boolean(
        canvas &&
        placeholder &&
        placeholder.classList.contains('hidden') &&
        canvas.width > 0 &&
        canvas.height > 0,
      );

      if (modalMs !== null) {
        if (painted) {
          resolve({
            modalMs,
            chartMs: now - t0,
            chartPainted: true,
            timedOut: false,
          });
          return;
        }
        if (!options.expectChart && now - t0 >= options.noChartSettleMs) {
          resolve({
            modalMs,
            chartMs: null,
            chartPainted: false,
            timedOut: false,
          });
          return;
        }
        if (options.expectChart && now - t0 >= options.chartTimeoutMs) {
          resolve({
            modalMs,
            chartMs: now - t0,
            chartPainted: false,
            timedOut: true,
          });
          return;
        }
      }

      if (now - t0 >= options.modalTimeoutMs) {
        resolve({
          modalMs,
          chartMs: null,
          chartPainted: false,
          timedOut: true,
          error: 'modal did not become visible',
        });
        return;
      }
      requestAnimationFrame(poll);
    };
    requestAnimationFrame(poll);
  });

  H.closeModal = () => new Promise((resolve) => {
    const modal = document.querySelector(S.modal);
    if (!modal || modal.classList.contains('hidden')) {
      resolve(true);
      return;
    }
    const closeBtn = document.querySelector(S.modalClose);
    if (closeBtn) closeBtn.click();
    const t0 = performance.now();
    const poll = () => {
      if (!modal || modal.classList.contains('hidden')) {
        resolve(true);
        return;
      }
      if (performance.now() - t0 > 3000) {
        resolve(false);
        return;
      }
      requestAnimationFrame(poll);
    };
    requestAnimationFrame(poll);
  });
}

export async function installInstrumentation(context, { notificationsEnabled = false } = {}) {
  await context.addInitScript(mwHarnessInit, {
    notificationsEnabled,
    selectors: SELECTORS,
  });
}

/**
 * Open the dashboard and wait until real model cards exist. Returns the page
 * plus live error sinks; callers decide which errors are fatal.
 */
export async function openAppPage(context, baseUrl) {
  const page = await context.newPage();
  page.setDefaultTimeout(TIMEOUTS.pageMs);
  const errors = { pageErrors: [], consoleErrors: [] };
  page.on('pageerror', (error) => {
    errors.pageErrors.push(String(error?.stack || error));
  });
  page.on('console', (message) => {
    if (message.type() === 'error') errors.consoleErrors.push(message.text());
  });

  const url = new URL(ENDPOINTS.index, baseUrl).href;
  let response;
  try {
    response = await page.goto(url, {
      waitUntil: 'load',
      timeout: TIMEOUTS.readyMs,
    });
  } catch (error) {
    throw new HarnessError(`Navigation failed: ${url} (${error.message})`);
  }
  if (response && !response.ok()) {
    throw new HarnessError(`Navigation failed: ${url} returned HTTP ${response.status()}`);
  }

  try {
    await page.waitForSelector(SELECTORS.modelCard, {
      state: 'attached',
      timeout: TIMEOUTS.readyMs,
    });
  } catch {
    throw new HarnessError(
      `Dashboard loaded from ${url} but no model cards appeared within ` +
      `${TIMEOUTS.readyMs} ms. Check config/models.yaml and /api/providers.`,
    );
  }
  return { page, errors };
}

export async function waitForSettle(page, ms) {
  await withTimeout(
    page.evaluate(() => new Promise((resolve) => {
      requestAnimationFrame(() => requestAnimationFrame(resolve));
    })),
    5000,
    'settle frames',
  );
  if (ms > 0) await page.waitForTimeout(ms);
}

export async function collectPageMetrics(page) {
  return withTimeout(page.evaluate(() => {
    const H = window.__mwHarness || {};
    const nav = performance.getEntriesByType('navigation')[0];
    const resources = performance.getEntriesByType('resource');
    const opened = (H.sockets || []).find(
      (socket) => socket.openMs != null &&
        socket.instance &&
        typeof socket.instance.onmessage === 'function',
    ) || (H.sockets || []).find((socket) => socket.openMs != null);
    let transferredBytes = nav ? nav.transferSize || 0 : 0;
    for (const entry of resources) transferredBytes += entry.transferSize || 0;
    return {
      ttfbMs: nav ? nav.responseStart : null,
      dclMs: nav ? nav.domContentLoadedEventEnd : null,
      loadMs: nav ? nav.loadEventEnd : null,
      lcpMs: H.lcpMs ?? null,
      cls: H.cls ?? 0,
      heapMb: H.heapMb ? H.heapMb() : null,
      requestCount: resources.length + (nav ? 1 : 0),
      transferredBytes,
      wsOpenMs: opened ? opened.openMs : null,
      wsUrl: opened ? opened.url : null,
      longTasks: H.longTaskStats ? H.longTaskStats() : { count: 0, maxMs: 0, totalMs: 0 },
      initErrors: H.initErrors || [],
    };
  }), 5000, 'page metrics');
}

export async function waitForAppSocket(page) {
  try {
    await page.waitForFunction(
      () => (window.__mwHarness?.sockets || []).some(
        (socket) => socket.openMs != null &&
          socket.instance &&
          typeof socket.instance.onmessage === 'function',
      ),
      undefined,
      { timeout: TIMEOUTS.socketMs, polling: 100 },
    );
  } catch {
    return null;
  }
  return withTimeout(page.evaluate(() => {
    const socket = (window.__mwHarness?.sockets || []).find(
      (s) => s.openMs != null &&
        s.instance &&
        typeof s.instance.onmessage === 'function',
    );
    return socket ? { url: socket.url, openMs: socket.openMs } : null;
  }), 5000, 'app socket lookup');
}

/**
 * Open a second real WebSocket from the page origin (same Origin header the app
 * uses) to verify the endpoint itself, not only the app's socket.
 */
export async function probeWebSocket(page, baseUrl) {
  const wsUrl = new URL(ENDPOINTS.websocket, baseUrl);
  wsUrl.protocol = wsUrl.protocol === 'https:' ? 'wss:' : 'ws:';
  return withTimeout(page.evaluate(async ({ url, timeoutMs }) => new Promise((resolve) => {
    const t0 = performance.now();
    let settled = false;
    let socket = null;
    const finish = (ok, error) => {
      if (settled) return;
      settled = true;
      let closeError = null;
      try {
        if (socket) socket.close();
      } catch (closeFailure) {
        closeError = String(closeFailure);
      }
      resolve({ ok, ms: performance.now() - t0, error: error || closeError || null });
    };
    try {
      socket = new WebSocket(url);
    } catch (error) {
      finish(false, String(error));
      return;
    }
    socket.addEventListener('open', () => finish(true), { once: true });
    socket.addEventListener('error', () => finish(false, 'websocket error'), { once: true });
    socket.addEventListener('close', (event) => {
      if (!settled) finish(false, `closed before open (code ${event.code})`);
    });
    setTimeout(() => finish(false, `timeout after ${timeoutMs} ms`), timeoutMs);
  }), { url: wsUrl.href, timeoutMs: TIMEOUTS.socketMs }),
  TIMEOUTS.socketMs + 2000,
  'websocket probe');
}

/**
 * Dispatch serialized WS frames as MessageEvents on the app's own socket. This
 * runs the real onmessage -> JSON.parse -> handleWS pipeline, including the
 * frame.js RAF coalescing, without fabricating a parallel renderer.
 */
export async function dispatchBurst(page, payloads, { chunkSize, chunkDelayMs }) {
  return withTimeout(page.evaluate(async ({ messages, size, delay }) => {
    const H = window.__mwHarness;
    if (!H) return { error: 'harness instrumentation missing' };
    const record = (H.sockets || []).find(
      (socket) => socket.instance && typeof socket.instance.onmessage === 'function',
    );
    if (!record) return { error: 'application WebSocket has no message handler' };
    const t0 = performance.now();
    for (let i = 0; i < messages.length; i += size) {
      const slice = messages.slice(i, i + size);
      for (const data of slice) {
        record.instance.dispatchEvent(new MessageEvent('message', { data }));
      }
      H.toastPeak = Math.max(H.toastPeak, H.toastCount());
      if (H.trackToasts) H.trackToasts();
      await new Promise((resolve) => setTimeout(resolve, delay));
    }
    // Let the queued scheduleUI RAF flush before the caller stops measuring.
    await new Promise((resolve) => {
      requestAnimationFrame(() => requestAnimationFrame(resolve));
    });
    if (H.trackToasts) H.trackToasts();
    return { durationMs: performance.now() - t0, dispatched: messages.length };
  }, {
    messages: payloads,
    size: chunkSize,
    delay: chunkDelayMs,
  }), TIMEOUTS.burstMs, 'burst dispatch');
}

export async function measureModal(page, options) {
  const result = await withTimeout(
    page.evaluate(
      (opts) => window.__mwHarness.openModalAndMeasure(opts),
      options,
    ),
    TIMEOUTS.modalMs + 2000,
    'modal measurement',
  );
  if (!result || result.error === 'harness instrumentation missing') {
    throw new HarnessError('Modal measurement probe is unavailable');
  }
  return result;
}

export async function closeModal(page) {
  return withTimeout(
    page.evaluate(() => window.__mwHarness.closeModal()),
    5000,
    'modal close',
  );
}

export async function listCardSlugs(page) {
  return withTimeout(
    page.evaluate((selector) => Array.from(
      document.querySelectorAll(selector),
      (card) => card.dataset.modelKey,
    ).filter(Boolean), SELECTORS.modelCard),
    5000,
    'card list',
  );
}

export async function resolveFirstCardModelKey(page, models) {  const cardSlug = await withTimeout(
    page.evaluate(() => window.__mwHarness.firstCardSlug()),
    5000,
    'first card lookup',
  );
  if (!cardSlug) return null;
  return models.find((model) => slugModelKey(model.id) === cardSlug)?.id || null;
}

/** Close a page, reporting (never swallowing) a failure. */
export async function closePage(page) {
  if (!page) return true;
  try {
    await withTimeout(page.close(), TIMEOUTS.closeMs, 'page.close');
    return true;
  } catch (error) {
    console.error(`page.close failed: ${error.message}`);
    return false;
  }
}

/** Close a context, reporting (never swallowing) a failure. */
export async function closeContext(context) {
  if (!context) return true;
  try {
    await withTimeout(context.close(), TIMEOUTS.closeMs, 'context.close');
    return true;
  } catch (error) {
    console.error(`context.close failed: ${error.message}`);
    return false;
  }
}

/** Close a browser, reporting (never swallowing) a failure. */
export async function closeBrowser(browser) {
  if (!browser) return true;
  try {
    await withTimeout(browser.close(), TIMEOUTS.closeMs, 'browser.close');
    return true;
  } catch (error) {
    console.error(`browser.close failed: ${error.message}`);
    return false;
  }
}
