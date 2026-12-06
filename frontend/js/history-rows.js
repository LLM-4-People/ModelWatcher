// Pure row algebra for the history table: identity, same-measurement dedupe,
// server-order comparison/insertion, page append, live merge, uncommitted-row
// carry, and the live cap. The DOM, caches, request state and column map live in
// modal-history.js; keeping these rules free of all four lets the cursor,
// ordering and buffer contracts run as code in isolation.

// One identity for a history row, derived only from the row itself. The
// timestamp is the full-precision ISO value (or the epoch when a legacy row has
// no timestamp); request_id discriminates rows sharing a timestamp; retry_attempt
// and test_type discriminate retries. request_id/test_type are URI-encoded so a
// provider-supplied separator cannot merge two identities, and the result is
// attribute-safe (no quotes, spaces, or newlines). No counter, row position, or
// page participates.
export function rowIdentity(h) {
  const ts = h.timestamp ?? h.ts_epoch ?? '';
  const rid = h.request_id == null ? '' : encodeURIComponent(String(h.request_id));
  const retry = h.retry_attempt == null ? '' : String(h.retry_attempt);
  const type = h.test_type == null ? '' : encodeURIComponent(String(h.test_type));
  return `${ts}|${rid}|${retry}|${type}`;
}

// One identity for a history row, derived only from the row itself. It is the
// one rule for dedupe (page append, live buffer, live prepend), provenance
// (which rows the reader got from a server page, so the live cap can protect
// them) and the surface keys (data-history-key / data-acc-row-key). The SQLite
// rowid is authoritative when the server supplied one; the fallback is the
// measurement identity above.
export function historyRowIdentity(h) {
  return h.row_id != null ? String(h.row_id) : rowIdentity(h);
}

// Two rows are the same measurement when their SQLite row ids agree, or when
// one side is a live record (no row_id) and the complete measurement identity
// agrees. The live wire record has no row_id by design, while the page row does;
// a scalar identity cannot merge them. Requiring the server timestamp and
// test_type on the live side keeps an incomplete legacy row from collapsing
// into an unrelated row that merely shares ts_epoch.
export function sameHistoryRow(a, b) {
  if (a == null || b == null) return false;
  if (a.row_id != null && b.row_id != null) {
    return String(a.row_id) === String(b.row_id);
  }
  if (a.row_id != null || b.row_id != null) {
    const live = a.row_id == null ? a : b;
    const page = a.row_id == null ? b : a;
    if (live.timestamp == null || live.test_type == null) return false;
    return live.timestamp === page.timestamp
      && live.test_type === page.test_type
      && rowIdentity(live) === rowIdentity(page);
  }
  return rowIdentity(a) === rowIdentity(b);
}

export function adoptRowId(target, source) {
  if (target && source && target.row_id == null && source.row_id != null) {
    target.row_id = source.row_id;
  }
}

// Newest first, then newest row id: the backend's secondary order for every
// metric sort and for `time DESC`. `time ASC` is different: `parse_sort('time')`
// emits `ts_epoch ASC, id ASC`, so the id tie-break follows the time direction.
// A live row has no committed id yet; its committed id will be the newest, so
// it ranks as +∞: last in an ascending tie group and first in a descending one.
// The direction is the one fact the caller knows, so it is passed in rather
// than duplicated here.
function rowIdRank(row) {
  if (row.row_id == null) return Infinity;
  const id = Number(row.row_id);
  return Number.isFinite(id) ? id : Infinity;
}

function rowTimeTie(a, b, tieDir) {
  const at = a.ts_epoch ?? 0;
  const bt = b.ts_epoch ?? 0;
  if (at !== bt) return bt - at;
  const ai = rowIdRank(a);
  const bi = rowIdRank(b);
  if (ai === bi) return 0;
  if (tieDir > 0) return ai < bi ? -1 : 1;
  return ai > bi ? -1 : 1;
}

export function compareRows(field, mul) {
  // The SQL secondary order is selected by the sort, not by the primary field
  // alone: only `time ASC` flips the id tie-break to ASC. Every metric sort and
  // `time DESC` keep `ts_epoch DESC, id DESC`.
  const tieDir = field === 'ts_epoch' && mul > 0 ? 1 : -1;
  return (a, b) => {
    const av = a[field];
    const bv = b[field];
    // SQLite orders NULL before every value in ASC and after every value in
    // DESC. The multiplier carries the requested direction, so the NULL group
    // follows it; the tie-break matches the sort's own secondary order.
    if (av == null || bv == null) {
      if (av == null && bv == null) return rowTimeTie(a, b, tieDir);
      const nullFirst = mul > 0;
      return av == null ? (nullFirst ? -1 : 1) : (nullFirst ? 1 : -1);
    }
    if (av !== bv) return (av < bv ? -1 : 1) * mul;
    return rowTimeTie(a, b, tieDir);
  };
}

// Sort-id -> comparator for the cache's sort vocabulary. The sort-id/field map
// stays with the column owner; an id with no field is unplaceable.
export function sortComparator(sort, sortFields) {
  const desc = sort.startsWith('-');
  const field = sortFields.get(desc ? sort.slice(1) : sort);
  return field ? compareRows(field, desc ? -1 : 1) : null;
}

// Insert one record at the position `cmp` assigns it. Only an unknown sort id
// has no comparator and is unplaceable; the caller reports that programming
// error instead of guessing.
export function insertHistoryRow(rows, record, cmp) {
  let idx = rows.findIndex(r => cmp(r, record) > 0);
  if (idx < 0) idx = rows.length;
  rows.splice(idx, 0, record);
  return true;
}

// Append a next page without repeating a row the table already holds. The
// cursor is a row identity, so an overlapping or retried page can legitimately
// repeat a boundary row; the table must not show it twice. The page is
// authoritative for a row it delivered: the cached object keeps its sort
// position and adopts the server cursor id and every newer non-null field.
export function appendHistoryRows(rows, incoming) {
  for (const row of incoming) {
    const idx = rows.findIndex(r => sameHistoryRow(r, row));
    if (idx >= 0) {
      const existing = rows[idx];
      adoptRowId(existing, row);
      for (const [key, value] of Object.entries(row)) {
        if (value != null) existing[key] = value;
      }
      continue;
    }
    rows.push(row);
  }
  return rows;
}

// Merge the rows buffered during a first page through the same sort-aware
// insertion and same-row dedupe as a live prepend. The page supplies the order;
// these rows are only the truth it could not have contained. Returns the number
// of records whose sort id has no field (an unplaceable record is still kept at
// the end so the buffer never silently loses truth, but the caller must report
// the inconsistency).
export function mergeLiveRows(rows, incoming, cmp) {
  let unplaced = 0;
  for (const record of incoming) {
    const idx = rows.findIndex(r => sameHistoryRow(r, record));
    if (idx >= 0) {
      adoptRowId(rows[idx], record);
      continue;
    }
    if (cmp) {
      insertHistoryRow(rows, record, cmp);
      continue;
    }
    rows.push(record);
    unplaced++;
  }
  return unplaced;
}

// The cached rows a replacement page does not own: live rows that were never
// delivered by any page (`pageIds` lacks them) or rows that arrived after the
// previous page was built. A page row that is also in the new page is not
// carried; if the cached copy has the row id and the new page row does not, the
// server's id is adopted so the cursor still names it.
export function uncommittedRows(rows, pageRows, pageIds) {
  const carried = [];
  for (const row of rows) {
    if (pageIds && pageIds.has(historyRowIdentity(row))) continue;
    const match = pageRows.find(p => sameHistoryRow(p, row));
    if (match) {
      adoptRowId(match, row);
      continue;
    }
    carried.push(row);
  }
  return carried;
}

// Keep the newest `cap` rows, by provenance: a row that came from a server page
// is protected, the oldest live row is trimmed first, and the row an in-flight
// page is cursored on is never removed. Only a cache with no live row left may
// fall back to a non-pinned page row (and then its provenance is removed with
// it). The pin is released when its page lands or the table resets.
export function capHistoryRows(rows, cap, keep = null, pageIds = null) {
  const keepId = keep ? historyRowIdentity(keep) : null;
  while (rows.length > cap) {
    let oldestLive = -1;
    let oldestPage = -1;
    for (let i = 0; i < rows.length; i++) {
      const identity = historyRowIdentity(rows[i]);
      if (keepId && identity === keepId) continue;
      const isPage = !!pageIds && pageIds.has(identity);
      const oldest = isPage ? oldestPage : oldestLive;
      if (oldest < 0 || (rows[i].ts_epoch ?? 0) < (rows[oldest].ts_epoch ?? 0)) {
        if (isPage) oldestPage = i;
        else oldestLive = i;
      }
    }
    const victim = oldestLive >= 0 ? oldestLive : oldestPage;
    if (victim < 0) return;
    const [removed] = rows.splice(victim, 1);
    if (pageIds && oldestLive < 0) pageIds.delete(historyRowIdentity(removed));
  }
}
