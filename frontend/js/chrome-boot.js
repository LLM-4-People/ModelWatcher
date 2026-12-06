/* Pre-paint chrome reservation (classic parser-blocking script in <head>).
 *
 * The header's sticky height is owned by the measured chrome owner in
 * utils.js, but the first painted frame can precede that module. This file is
 * the same measurement owner running before the body is parsed: it adds the
 * root/width classes (`header-large-text`, `header-tight`) that the CSS needs
 * for the settled header, so the first paint is the settled header. It also
 * exposes the boundary constants and the one-line wordmark measurement to the
 * module, so the values and the clone are not copied into a second
 * implementation.
 *
 * The wordmark itself is not measured here: the h1 is not parsed yet in the
 * head. The CSS `html.header-large-text` rule gives a 200 % wordmark its wrap
 * permission (and tight line-height) from the first paint, and the module's
 * measurement only records whether the name actually wraps; a compact normal
 * root keeps the measured wrap for long names.
 */
(function () {
  'use strict';
  var TIGHT_ROOT = 24; // px; the one 200 % text boundary
  // 275 % text. At 320 px the loaded Inter face is ~1.36 % wider than the
  // metric-compatible fallback, which crosses the wordmark's line boundary and
  // adds a line after the font swap. Beyond the WCAG 200 % requirement, so a
  // conservative four-line reservation is acceptable; it keeps the first
  // painted header equal to the settled header.
  var WORDMARK_RESERVE_ROOT = 44; // px; measured Inter/fallback wordmark boundary

  function singleLineWidth(el) {
    if (!el) return 0;
    var cs = window.getComputedStyle(el);
    var clone = el.cloneNode(true);
    clone.textContent = el.textContent;
    clone.removeAttribute('id');
    clone.classList.remove('wordmark-wrap');
    clone.style.cssText = [
      'position:fixed', 'left:-10000px', 'top:0', 'visibility:hidden',
      'display:block', 'margin:0', 'padding:0', 'border:0',
      'box-sizing:border-box', 'white-space:nowrap', 'width:max-content',
      'max-width:none', 'overflow:visible', 'text-overflow:clip',
      'font-family:' + cs.fontFamily, 'font-size:' + cs.fontSize,
      'font-weight:' + cs.fontWeight, 'font-style:' + cs.fontStyle,
      'letter-spacing:' + cs.letterSpacing, 'line-height:' + cs.lineHeight,
      'text-transform:' + cs.textTransform, 'word-spacing:' + cs.wordSpacing,
    ].join(';');
    document.body.appendChild(clone);
    var width = clone.getBoundingClientRect().width;
    clone.remove();
    return width;
  }

  var root = document.documentElement;
  var rootPx = parseFloat(window.getComputedStyle(root).fontSize) || 16;
  var large = rootPx >= TIGHT_ROOT;
  // The compact breakpoint is the :root --bp-sm declaration, read like the
  // module owner does; do not restate 640 in a second script.
  var bpSm = parseFloat(
    window.getComputedStyle(root).getPropertyValue('--bp-sm'));
  var compact = Number.isFinite(bpSm) && bpSm > 0 && window.innerWidth < bpSm;
  if (large) {
    root.classList.add('header-large-text');
    if (rootPx >= WORDMARK_RESERVE_ROOT) root.classList.add('header-wordmark-reserve');
  }
  if (compact && large) root.classList.add('header-tight');
  window.__MW_CHROME_BOOT__ = {
    tightRoot: TIGHT_ROOT,
    wordmarkReserveRoot: WORDMARK_RESERVE_ROOT,
    compactMax: bpSm,
    singleLineWidth: singleLineWidth,
  };
})();
