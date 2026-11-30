// Tooltip system: hover (desktop), long-press (touch), and focus support.
// Single shared #help-tip div with content from three resolution paths:
// data-tip-id (registered tip), data-tip (HELP dict + tier scale), or raw text.
import { HELP, plainText, isRecentTouch, wasTouchMove, isTouchDevice, logWarn, logTag } from './utils.js';
import { tierScaleHTML } from './format.js';

// Registered tooltips are keyed by a stable id (provider/model) so repeated
// updates overwrite instead of accumulating. The cap is a safety net for any
// future dynamic id: evict the oldest entry rather than growing without bound.
// Entries are typed: 'text' is escaped once at render time, 'html' is trusted
// markup supplied by the caller. There is no content sniffing.
const _TIP_CACHE_MAX = 2000;
const _tipHTML = new Map();

function _storeTip(id, kind, value) {
  // True LRU on write: a re-registration (same id, e.g. a card refreshed by a WS
  // update) moves the entry to the newest position. Map.set alone keeps the old
  // insertion slot, so a hot id sits at the front and is evicted by a burst of
  // one-off ids such as the history table's per-row tips.
  const entry = { kind, value: value == null ? '' : String(value) };
  if (_tipHTML.has(id)) {
    _tipHTML.delete(id);
  } else if (_tipHTML.size >= _TIP_CACHE_MAX) {
    _tipHTML.delete(_tipHTML.keys().next().value);
  }
  _tipHTML.set(id, entry);
}

/** Rich tooltip: the caller supplies trusted HTML (already escaped data). */
export function registerTip(id, html) { _storeTip(id, 'html', html); }

/** Plain-text tooltip: escaped once, here at render time, never at registration. */
export function registerTextTip(id, text) { _storeTip(id, 'text', text); }

export function clearTips(prefix) {
  if (!prefix) { _tipHTML.clear(); return; }
  for (const k of _tipHTML.keys()) {
    if (k.startsWith(prefix)) _tipHTML.delete(k);
  }
}

let _tip = null;
let _current = null;
let _shownByTap = false;

function _resolveContent(el) {
  const tipId = el.dataset.tipId;
  if (tipId && _tipHTML.has(tipId)) return _tipHTML.get(tipId);
  const key = el.dataset.tip;
  if (!key) return null;
  return { kind: 'html', value: (HELP[key] || key) + tierScaleHTML(key) };
}

function _setContent(entry) {
  if (!_tip || !entry) return;
  if (entry.kind === 'text') _tip.textContent = entry.value;
  else _tip.innerHTML = entry.value;
}

function _plainText(entry) {
  if (!entry) return '';
  // Plain-text entries are already text: only collapse whitespace, so a literal
  // `<` in copied content is not mistaken for a tag. Registered HTML goes
  // through the one HTML->text owner shared with the static descriptions.
  if (entry.kind === 'text') return String(entry.value).replace(/\s+/g, ' ').trim();
  return plainText(entry.value);
}


function _positionAtRect(r) {
  _tip.style.top = '0'; _tip.style.left = '0'; _tip.style.visibility = 'hidden';
  _tip.classList.add('visible');
  requestAnimationFrame(() => {
    if (_current && !_current.isConnected) { _hide(); return; }
    const tr = _tip.getBoundingClientRect();
    let top = r.bottom + 8;
    let left = r.left + r.width / 2 - tr.width / 2;
    if (top + tr.height > innerHeight - 8) top = r.top - tr.height - 8;
    if (top < 8) top = 8;
    left = Math.max(8, Math.min(left, innerWidth - tr.width - 8));
    _tip.style.top = top + 'px'; _tip.style.left = left + 'px'; _tip.style.visibility = '';
  });
}

function _show(el, byTap) {
  if (_current && !_current.isConnected) _hide();
  if (el === _current) return;
  const content = _resolveContent(el);
  if (!content || !content.value) return;
  _current = el;
  _shownByTap = !!byTap;
  _setContent(content);
  _positionAtRect(el.getBoundingClientRect());
}

function _hide() {
  _current = null;
  _shownByTap = false;
  if (_tip) _tip.classList.remove('visible');
}

export function showTip(html, rect) {
  _hide();
  _setContent({ kind: 'html', value: html });
  _positionAtRect(rect);
}

export function hideTip() {
  _hide();
}

let _copiedTimer = 0;

// Static tooltips also get a real accessible description. HELP is the one owner
// of the text; the hidden span is generated from it (never restated in markup)
// and referenced with aria-describedby, so the information is not carried only
// by a visual, aria-hidden tooltip.
const _STATIC_TIP_TARGETS = [
  ['theme-btn', 'themeToggle'],
  ['notify-btn', 'notifyToggle'],
  ['notif-settings-btn', 'notifSettings'],
  ['help-btn', 'helpToggle'],
  ['repo-link', 'githubRepo'],
];

function _wireStaticDescriptions() {
  for (const [elId, key] of _STATIC_TIP_TARGETS) {
    const el = document.getElementById(elId);
    if (!el || document.getElementById(`desc-${elId}`)) continue;
    const text = plainText(HELP[key]);
    if (!text) continue;
    const span = document.createElement('span');
    span.id = `desc-${elId}`;
    span.className = 'visually-hidden';
    span.textContent = text;
    document.body.appendChild(span);
    el.setAttribute('aria-describedby', span.id);
  }
}

function copyTipText(el) {
  const content = _resolveContent(el);
  const plain = _plainText(content);
  if (!plain) return;
  navigator.clipboard.writeText(plain).then(() => {
    _tip.textContent = 'Copied!';
    clearTimeout(_copiedTimer);
    _copiedTimer = setTimeout(() => {
      if (_current) _setContent(_resolveContent(_current));
      else _hide();
    }, 800);
  }).catch(e => logWarn(logTag('Tooltip', '\u2190', 'Warn', 'Clipboard'), e));
}

export function initTooltips() {
  _tip = document.createElement('div');
  _tip.id = 'help-tip';
  // The visual tooltip is a duplicate of the accessible description carried by
  // the owning control's aria-describedby, so it is hidden from assistive tech
  // while still being a tooltip element for role-aware consumers.
  _tip.setAttribute('role', 'tooltip');
  _tip.setAttribute('aria-hidden', 'true');
  document.body.appendChild(_tip);
  _wireStaticDescriptions();

  function findTipTarget(el) {
    if (el.closest('.notif-toggle')) return null;
    const tip = el.closest('[data-tip], [data-tip-id]');
    if (!tip) return null;
    if ((tip.tagName === 'BUTTON' || tip.tagName === 'A' || tip.closest('button, a, [role="button"]')) && !tip.dataset.tip && !tip.dataset.tipId) return null;
    if (tip.id === 'theme-btn' && document.getElementById('help-panel')?.classList.contains('open')) return null;
    if (tip.id === 'notify-btn' && document.getElementById('notif-panel')?.classList.contains('open')) return null;
    if (tip.id === 'help-btn' && document.getElementById('help-panel')?.classList.contains('open')) return null;
    return tip;
  }

  const LONG_PRESS_MS = 500;
  let _longPressTimer = 0;
  let _longPressTarget = null;
  let _longPressFired = false;

  if (isTouchDevice) {
    document.addEventListener('touchstart', e => {
      const el = findTipTarget(e.target);
      if (!el) return;
      _longPressTarget = el;
      _longPressFired = false;
      _longPressTimer = setTimeout(() => {
        _longPressFired = true;
        _show(el, true);
      }, LONG_PRESS_MS);
    }, { passive: true });

    document.addEventListener('touchmove', () => {
      clearTimeout(_longPressTimer);
      _longPressTimer = 0;
      _longPressTarget = null;
    }, { passive: true });

    document.addEventListener('touchend', e => {
      clearTimeout(_longPressTimer);
      _longPressTimer = 0;
      if (_longPressFired) {
        _longPressFired = false;
        _longPressTarget = null;
        return;
      }
      const el = _longPressTarget;
      _longPressTarget = null;
      if (wasTouchMove()) return;
      if (!el) return;
      if (_current === el) { _hide(); }
    }, { passive: true });

    document.addEventListener('touchcancel', () => {
      clearTimeout(_longPressTimer);
      _longPressTimer = 0;
      _longPressTarget = null;
      _longPressFired = false;
    }, { passive: true });
  } else {
    document.addEventListener('touchend', e => {
      if (wasTouchMove()) return;
      const el = findTipTarget(e.target);
      if (el) { _current === el ? _hide() : _show(el, true); }
    }, { passive: true });
  }

  function showIfNotTouch(el) { if (!isRecentTouch() && el) _show(el, false); }
  function hideIfNotPinned(relatedTarget) {
    if (isRecentTouch() || _shownByTap) return;
    if (_current && !_current.contains(relatedTarget)) _hide();
  }
  document.addEventListener('mouseover', e => showIfNotTouch(findTipTarget(e.target)));
  document.addEventListener('mouseout', e => hideIfNotPinned(e.relatedTarget));
  document.addEventListener('focusin', e => showIfNotTouch(findTipTarget(e.target)));
  document.addEventListener('focusout', e => hideIfNotPinned(e.relatedTarget));

  document.addEventListener('click', e => {
    if (isTouchDevice && _shownByTap) return;
    const el = findTipTarget(e.target);
    if (el) {
      if (isTouchDevice) return;
      if (el.dataset.copyTip !== undefined && _current === el) {
        copyTipText(el);
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      if (_current !== el) _show(el, false);
    } else if (_current) {
      _hide();
    }
  }, true);

  document.addEventListener('touchmove', hideTip, { passive: true });
  document.addEventListener('scroll', hideTip, true);

  new MutationObserver(() => {
    if (_current && !_current.isConnected) _hide();
  }).observe(document.body, { childList: true, subtree: true });
}
