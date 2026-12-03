// Batched UI scheduling - coalesces DOM update requests into a single RAF tick.
// Multiple WS messages for different models within one frame collapse into one flush.
// Modal payloads are a list, not a slot: two results for the open model inside one
// frame (e.g. a health check and a benchmark) both carry history rows, so the
// last-write-wins slot silently dropped the earlier record.
import { state } from './state.js';
import { slug } from './utils.js';
import { updateFleetSummary, updateProviderCounts, updateCardDOM, updateTimeAgoLabels } from './dom.js';
import { updateStatusLegend } from './help.js';
import { updateChartForModel } from './chart.js';
import { updateModalIfNeeded } from './modal-loader.js';
import { applyFilter, filterActive, refreshFilterOptions } from './filter.js';

const _d = {
  models: new Set(),
  summary: false,
  providers: false,
  checkLines: false,
  modals: [],
};

let _rafId = 0;

export function scheduleUI({ models, summary, providers, checkLines, modal } = {}) {
  if (models) for (const id of models) _d.models.add(id);
  if (summary) _d.summary = true;
  if (providers) _d.providers = true;
  if (checkLines) _d.checkLines = true;
  if (modal) _d.modals.push(modal);
  if (!_rafId) _rafId = requestAnimationFrame(_flush);
}

function _flush() {
  _rafId = 0;
  const models = new Set(_d.models);
  const summary = _d.summary;
  const providers = _d.providers;
  const checkLines = _d.checkLines;
  const modals = _d.modals;
  _d.models.clear();
  _d.summary = false;
  _d.providers = false;
  _d.checkLines = false;
  _d.modals = [];

  if (summary) { updateStatusLegend(); updateFleetSummary(); }
  if (providers) {
    // Refresh only the providers whose model changed; a full refresh rewrote
    // every provider header on every result message.
    if (models.size) {
      for (const id of models) updateProviderCounts(id);
    } else {
      updateProviderCounts();
    }
  }
  for (const id of models) {
    if (document.getElementById(`card-${slug(id)}`)) updateCardDOM(id);
  }
  // Re-apply the active filter so WS-driven status changes keep visibility and
  // the "X of Y" count live. With no filter active the cards are all visible,
  // but the option enablement still depends on live data: a result that moved a
  // model to Offline must enable the Offline chip, or it stays inert behind the
  // click guard. That is the enablement pass only - no full hide/show scan.
  if (filterActive()) applyFilter();
  else refreshFilterOptions();
  if (checkLines) updateTimeAgoLabels();
  for (const id of models) {
    const canvasId = `chart-${slug(id)}`;
    if (state.charts[canvasId]) updateChartForModel(id);
  }
  // Apply every modal payload of the frame in arrival order. Each record owns a
  // history prepend, so coalescing per model is only safe for the DOM refresh,
  // not for the rows: two results must both land, newest last.
  const modalsByModel = new Map();
  for (const m of modals) {
    const pending = modalsByModel.get(m.modelId);
    if (pending) pending.push(m);
    else modalsByModel.set(m.modelId, [m]);
  }
  const applyModal = (id) => {
    const pending = modalsByModel.get(id);
    if (!pending) { updateModalIfNeeded(id); return; }
    modalsByModel.delete(id);
    for (const m of pending) updateModalIfNeeded(id, { record: m.record, testType: m.testType });
  };
  for (const id of models) {
    if (!modalsByModel.has(id) && !document.getElementById(`card-${slug(id)}`)) continue;
    applyModal(id);
  }
  for (const id of [...modalsByModel.keys()]) applyModal(id);
}
