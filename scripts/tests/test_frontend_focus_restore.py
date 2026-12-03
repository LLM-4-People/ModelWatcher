"""One containment-based focus-restore rule for every closing panel.

`restoreFocusIfInside` used to restore only when `document.activeElement` was
still inside the closing scope. A scrim is not focusable, so a pointer press on
`#help-backdrop` moved focus to `<body>` before the click handler ran: every
scrim close left focus at the document start instead of on `#help-btn` (the
close button and Escape kept working because focus was still inside the panel).

Focus that fell to `<body>`/`<html>` is a press that moved focus nowhere
meaningful and still belongs to the opener. A real outside control that received
focus keeps it, and a disconnected opener is a no-op.

The real `frontend/js/utils.js` runs under Node with a minimal DOM stub: the
module is a leaf with guarded globals, so no production code is replaced here.
"""

from pathlib import Path

from _frontend_harness import JS, run_node

_SOURCE = r"""
import assert from 'node:assert/strict';

const opener = { id: 'help-btn', isConnected: true, focus() { document.activeElement = this; } };
const disconnected = { id: 'gone', isConnected: false, focus() { throw new Error('a disconnected opener was focused'); } };
const inside = { id: 'inside', isConnected: true, focus() { document.activeElement = this; } };
const outside = { id: 'outside', isConnected: true, focus() { document.activeElement = this; } };

globalThis.document = {
  activeElement: null,
  body: { id: 'body' },
  documentElement: { id: 'html' },
  addEventListener() {}, removeEventListener() {},
};
globalThis.window = { innerWidth: 1280 };

const U = await import('__UTILS_URL__');
const scope = { contains: (el) => el === inside || el === opener };

// A scrim press is not a focus transfer: the browser moves activeElement to
// <body> (or <html>), and the opener must still receive focus.
document.activeElement = document.body;
assert.equal(U.restoreFocusIfInside(scope, opener), true, 'a body-focused scrim press did not restore');
assert.equal(document.activeElement, opener, 'the opener was not focused after a body-focused close');

document.activeElement = document.documentElement;
assert.equal(U.restoreFocusIfInside(scope, opener), true, 'an html-focused press did not restore');
assert.equal(document.activeElement, opener, 'the opener was not focused after an html-focused close');

// A real outside control already owns focus and must keep it.
document.activeElement = outside;
assert.equal(U.restoreFocusIfInside(scope, opener), false, 'an outside control was overridden');
assert.equal(document.activeElement, outside, 'a closing panel stole focus from an outside control');

// A disconnected opener cannot be focused and must not throw.
document.activeElement = inside;
assert.equal(U.restoreFocusIfInside(scope, disconnected), false, 'a disconnected opener reported success');
assert.equal(document.activeElement, inside, 'a failed restore lost the live focus');

// No active element (a stub, or a browser without a focused node) is not ours.
document.activeElement = null;
assert.equal(U.restoreFocusIfInside(scope, opener), false, 'a missing activeElement restored focus');

console.log('focus restore rule ok');
"""


def test_focus_restore_treats_a_body_scrim_press_as_still_inside(tmp_path: Path):
    source = _SOURCE.replace("__UTILS_URL__", (JS / "utils.js").resolve().as_uri())
    run_node(tmp_path, source, filename="focus_restore.mjs")
