// Frontend status presentation. The server owns the words: every raw status
// key it derives is shipped through /api/config -> status_labels (beside
// event_labels/metric_labels), and every surface that prints a status word
// renders that map: the card badge, legend, filter chips, modal error box, and
// chart marker. This module owns only the per-surface membership and CSS
// presentation, so a second word map cannot drift from the notification prose.
//
// STATUS_TEXT/STATUS_DOT stay in format.js: they are CSS-class maps and several
// modules import them from there. STATUS_VIEW references the same dot classes
// rather than restating them.
import { state } from './state.js';
import { STATUS_DOT } from './format.js';

// Server status key -> presentation. `chip` is the filter key the status
// matches (null = no chip); `counts` marks the raw statuses the fleet/provider
// summaries count; `legend` marks the legend rows. `testing` is a transient
// state, not a server status, but it is a legend/count surface today.
export const STATUS_VIEW = {
  online:   { dot: STATUS_DOT.online,   glyph: '\u25cf', legend: true, counts: true,  chip: 'online' },
  degraded: { dot: STATUS_DOT.degraded, glyph: '\u25b2', legend: true, counts: true,  chip: 'degraded' },
  error:    { dot: STATUS_DOT.error,    glyph: '\u2717', legend: true, counts: true,  chip: 'offline' },
  // `testing` is a transient frontend state, not a server status, so its
  // display label is presentation and lives here. The four server statuses have
  // no label field: their words come from state.statusLabels.
  testing:  { dot: STATUS_DOT.testing,  glyph: '\u25cc', legend: true, counts: true,  chip: null, label: 'Testing' },
  unknown:  { dot: STATUS_DOT.unknown,  glyph: null,     legend: true, counts: false, chip: 'unknown' },
};

// Legend order and membership. Labels are resolved at render time from the
// server map, so an /api/config refresh updates the legend with the chips.
export const STATUS_LEGEND = ['online', 'degraded', 'error', 'testing', 'unknown'];

// Registry words are orthogonal to the raw status: an archived model keeps the
// archive source, and the card description names that source. The three rows
// are the only frontend-owned words (there is no server status for archived).
export const ARCHIVED_LABELS = {
  archived: 'Archived',
  archivedManual: 'Archived manually',
  archivedAuto: 'Archived automatically',
};

// Total by contract: every key resolves a word. A status the current payload
// does not describe (a registry model whose metrics entry has not arrived, or a
// vocabulary that has not loaded) resolves to the server's `unknown` word - the
// vocabulary's own safe fallback - instead of `undefined`.
export function statusLabel(key) {
  if (ARCHIVED_LABELS[key]) return ARCHIVED_LABELS[key];
  const labels = state.statusLabels || {};
  return labels[key] ?? labels.unknown ?? key ?? '';
}

// The visible legend/glossary label. A server status resolves through its
// shipped word; the transient testing row carries its own presentation label
// because the server has no status key for it.
export function statusViewLabel(key) {
  return STATUS_VIEW[key]?.label || statusLabel(key);
}

// Prose form: "Not tested yet" -> "not tested yet", so a card description
// reads "Status: not tested yet" (the existing copy and its pinned test).
//
// The word comes from the VIEW label, not the server map, because `testing` is
// a transient frontend state with no server key: `statusLabel('testing')` fell
// through to the `unknown` word, so a fleet/provider accessible name read
// "2 not tested yet" while the visible chip (and the legend) said "2 testing".
// Every surface that names a status now resolves the same word.
export function statusSentence(key) {
  const word = statusViewLabel(key) || statusLabel('unknown');
  return word.charAt(0).toLowerCase() + word.slice(1);
}

// The archived entry owns the word; a live entry's raw status maps through the
// server vocabulary. A live entry whose metrics have not arrived has no status
// at all, and `unknown` is the truthful key for that (it is what the card
// description, legend and filter print).
export function cardStatusKey(entry, status) {
  if (!entry?.archived) return status || 'unknown';
  if (entry.archived_by === 'manual') return 'archivedManual';
  if (entry.archived_by === 'auto') return 'archivedAuto';
  return 'archived';
}

// The one filter predicate. A non-archived model matches exactly one status
// chip; an archived model matches only the Archived chip. This replaces the old
// `error || unknown` union: "Offline" now means error, "Not tested yet" means
// unknown.
export function statusMatchesFilter(value, entry, metrics) {
  if (!value || value === 'all') return true;
  if (value === 'archived') return !!entry?.archived;
  if (entry?.archived) return false;
  const s = metrics?.status || 'unknown';
  return (STATUS_VIEW[s]?.chip || null) === value;
}

// The two chips that are membership pseudo-keys rather than server statuses.
// Declared as a class-position table so the built-CSS gate can see the one
// literal the Archived dot owns (statusChips() assembles the live rows around
// them, because the other labels arrive with /api/config). The archived row
// carries no label: its word is owned by ARCHIVED_LABELS and resolved at render
// time, so a sentinel vocabulary renames the chip with every other surface.
const STATUS_CHIP_EDGES = [
  { key: 'all', label: 'All', dot: 'bg-text-faint' },
  { key: 'archived', dot: 'bg-surface-400' },
];

// A function, not a const: the labels arrive with /api/config after module load.
// The chip keys stay static for saved-filter validation.
export function statusChips() {
  const chips = [STATUS_CHIP_EDGES[0]];
  for (const [key, view] of Object.entries(STATUS_VIEW)) {
    if (!view.chip) continue;
    chips.push({ key: view.chip, label: statusLabel(key), dot: view.dot });
  }
  chips.push({ ...STATUS_CHIP_EDGES[1], label: statusLabel('archived') });
  return chips;
}

// localStorage may hold a key from an older/unknown vocabulary. Keeping only a
// rendered chip key stops a stale value from hiding the whole dashboard behind
// a chip that matches nothing.
export function normalizeStatusFilter(value) {
  return statusChips().some(d => d.key === value) ? value : 'all';
}
