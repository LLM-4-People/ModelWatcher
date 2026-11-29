// Shared stress measurement: pick real models, replay a synthetic WS burst
// through the app's own message handler, and collect the four signals the
// stress budgets care about (long tasks, fps, DOM nodes, heap).
import {
  BASE_URL,
  BUDGETS,
  RUN,
  TIMEOUTS,
  slugModelKey,
} from './config.mjs';
import { buildStressBurst } from './messages.mjs';
import {
  HarnessError,
  closeModal,
  collectPageMetrics,
  dispatchBurst,
  listCardSlugs,
  measureModal,
  probeWebSocket,
  waitForAppSocket,
  waitForSettle,
  withTimeout,
} from './harness.mjs';

/** Deterministic, provider-spread selection of models that have cards. */
export function pickStressModels(models, limit = RUN.stress.modelsToUse) {
  const usable = models.filter((model) => model && model.id && !model.archived);
  if (!usable.length) {
    throw new HarnessError(
      'No non-archived models are available for the stress burst; ' +
      'unarchive or add a model in config/models.yaml.',
    );
  }
  const firstPerProvider = new Map();
  for (const model of usable) {
    if (!firstPerProvider.has(model.provider)) firstPerProvider.set(model.provider, model);
  }
  const picked = [...firstPerProvider.values()];
  for (const model of usable) {
    if (picked.length >= limit) break;
    if (!picked.includes(model)) picked.push(model);
  }
  return picked.slice(0, limit).map((model) => model.id);
}

/**
 * Build the burst only after the page has rendered cards, so every model in the
 * burst is a model the UI can actually update. Falls back to the full registry
 * if card discovery fails (the measurement would fail later anyway).
 */
export async function prepareStressBurst(page, models, { count, notificationEvery }) {
  const slugs = new Set(await listCardSlugs(page));
  const rendered = models.filter((model) => slugs.has(slugModelKey(model.id)));
  const keys = pickStressModels(rendered.length ? rendered : models);
  return buildStressBurst({ models: keys, count, notificationEvery });
}

/**
 * Run the burst. Callers supply the payloads (messages.mjs) so the same burst
 * can be profiled and unprofiled. Returns raw measurements only; result
 * registration lives in recordStressResults().
 */
export async function runStressMeasurement(page, payload, { chunkSize, chunkDelayMs, settleMs }) {
  const appSocket = await waitForAppSocket(page);
  if (!appSocket) {
    throw new HarnessError(
      `The application WebSocket (${BASE_URL}/ws) did not open within ` +
      `${TIMEOUTS.socketMs} ms; the page cannot receive the burst.`,
    );
  }
  const wsProbe = await probeWebSocket(page, BASE_URL);

  const baseline = await withTimeout(page.evaluate(() => {
    const H = window.__mwHarness;
    H.resetLongTasks();
    return {
      nodes: H.nodeCount(),
      heapMb: H.heapMb(),
      toasts: H.toastCount(),
    };
  }), 5000, 'stress baseline');

  await withTimeout(
    page.evaluate(() => window.__mwHarness.startFrames()),
    5000,
    'frame start',
  );
  const burst = await dispatchBurst(page, payload.payloads, { chunkSize, chunkDelayMs });
  const frames = await withTimeout(
    page.evaluate(() => window.__mwHarness.stopFrames()),
    5000,
    'frame stop',
  );
  if (burst.error) {
    throw new HarnessError(`Burst dispatch failed: ${burst.error}`);
  }

  await waitForSettle(page, settleMs);

  const after = await withTimeout(page.evaluate(() => {
    const H = window.__mwHarness;
    return {
      nodes: H.nodeCount(),
      heapMb: H.heapMb(),
      toasts: H.toastCount(),
      toastsPeak: H.toastPeak,
      toastAdds: H.toastAdds,
      longTasks: H.longTaskStats(),
      longTaskEntries: H.longTasks,
      initErrors: H.initErrors,
    };
  }), 5000, 'stress after-burst snapshot');

  const modal = await measureModal(page, {
    expectChart: false,
    noChartSettleMs: RUN.stress.modalSettleMs,
    modalTimeoutMs: TIMEOUTS.modalMs,
  });
  const modalClosed = await closeModal(page);
  const pageMetrics = await collectPageMetrics(page);

  return {
    wsProbe,
    appSocket,
    baseline,
    after,
    frames,
    burst,
    modal,
    modalClosed,
    pageMetrics,
    payload: {
      count: payload.count,
      results: payload.results,
      notifications: payload.notifications,
      models: payload.models,
    },
  };
}

export function recordStressResults(report, measured, { pageErrors = [], consoleErrors = [] } = {}) {
  const { baseline, after, frames, burst, modal, wsProbe, appSocket } = measured;

  report.add({
    id: 'ws_probe_ms',
    label: 'ws connect (new socket)',
    value: wsProbe.ok ? wsProbe.ms : null,
    budget: BUDGETS.realtime.wsOpenMs,
    note: wsProbe.error || '',
  });
  report.add({
    id: 'app_ws_open_ms',
    label: 'app ws handshake',
    value: appSocket ? appSocket.openMs : null,
    budget: BUDGETS.realtime.wsOpenMs,
  });
  report.add({
    id: 'messages_dispatched',
    label: 'messages dispatched',
    value: burst.dispatched,
    unit: 'count',
    budget: measured.payload.count,
    direction: 'min',
  });
  report.add({
    id: 'long_task_count',
    label: 'long tasks',
    value: after.longTasks.count,
    unit: 'count',
  });
  report.add({
    id: 'long_task_max_ms',
    label: 'longest task',
    value: after.longTasks.maxMs,
    budget: BUDGETS.stress.longTaskMaxMs,
  });
  report.add({
    id: 'long_task_total_ms',
    label: 'long task total',
    value: after.longTasks.totalMs,
    budget: BUDGETS.stress.longTaskTotalMs,
  });
  report.add({
    id: 'frame_rate_fps',
    label: 'frame rate',
    value: frames.fps,
    unit: 'fps',
    budget: BUDGETS.stress.minFps,
    direction: 'min',
  });
  report.add({
    id: 'dom_node_growth',
    label: 'DOM node growth',
    value: after.nodes - baseline.nodes,
    unit: 'nodes',
    budget: BUDGETS.stress.domNodeGrowth,
  });
  report.add({
    id: 'heap_growth_mb',
    label: 'JS heap growth',
    value: typeof baseline.heapMb === 'number' && typeof after.heapMb === 'number'
      ? after.heapMb - baseline.heapMb
      : null,
    unit: 'mb',
    budget: BUDGETS.stress.heapGrowthMb,
    required: false,
    note: 'performance.memory unavailable',
  });
  report.add({
    id: 'modal_open_ms',
    label: 'modal open',
    value: modal.modalMs,
    budget: BUDGETS.interaction.modalOpenMs,
    note: modal.error || '',
  });
  report.add({
    id: 'toasts_rendered',
    label: 'toasts rendered',
    value: after.toastAdds != null
      ? after.toastAdds
      : Math.max(0, (after.toastsPeak ?? after.toasts) - baseline.toasts),
    unit: 'count',
    budget: BUDGETS.stress.requiredToasts,
    direction: 'min',
    note: 'notifications must reach the toast pipeline',
  });
  report.add({
    id: 'page_errors',
    label: 'page errors',
    value: pageErrors.length,
    unit: 'count',
    budget: BUDGETS.quality.pageErrors,
  });
  report.add({
    id: 'console_errors',
    label: 'console errors',
    value: consoleErrors.length,
    unit: 'count',
    note: consoleErrors.slice(0, 3).join(' | ').slice(0, 300),
  });

  if (measured.after.initErrors.length) {
    report.note(`instrumentation: ${measured.after.initErrors.join('; ')}`);
  }
  if (consoleErrors.length) {
    report.note(`console errors: ${consoleErrors.slice(0, 3).join(' | ').slice(0, 300)}`);
  }
  if (!measured.modalClosed) {
    report.note('modal did not close within 3 s after the burst');
  }
  report.details.stress = {
    ...measured.payload,
    burstDurationMs: burst.durationMs,
    frames,
    baseline,
    after,
    modal,
    wsProbe,
    appSocket,
    pageMetrics: measured.pageMetrics,
    consoleErrors,
  };
}
