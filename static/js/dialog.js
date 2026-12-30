// @ts-check
// The page's modal dialog (#dlg), whatever it shows (TKT-166, TKT-167). main.js wires it once at startup.
// - A click on the backdrop closes it, as Escape does. The click has to start on the backdrop too, so a text
//   selection dragged out of the dialog doesn't close it.
// - Typed text that isn't saved yet is never lost silently: Escape and the backdrop both ask first.
// - The "Lesto has been updated" note shows inside the dialog while it is open (TKT-167).
// - A dialog that shows something once (a new token, TKT-246) carries `data-close-guard` on an element inside it:
//   Escape and the backdrop then don't close it. They show the dialog's own question instead, the hidden
//   `[data-close-ask]` box inside it, and put focus on its `[data-close-keep]` button; the dialog's own buttons
//   close it. In the page, not a browser confirm(): that would block the page and everything driving it.

/** True when (x, y) is outside `rect` (a click on the backdrop rather than on the dialog's box).
 * @param {{ left: number, right: number, top: number, bottom: number }} rect @param {number} x @param {number} y */
function isOutside(rect, x, y) {
  return x < rect.left || x > rect.right || y < rect.top || y > rect.bottom;
}

/** Fields whose typing counts as unsaved text: text areas and text-like inputs, not ticks, choices or colours.
 * @param {any} el  any: an event's target, which can be any node or none; the checks below find out */
function isTextField(el) {
  if (!el || !el.tagName) return false;
  if (el.tagName === 'TEXTAREA') return true;
  return el.tagName === 'INPUT' && /^(text|search|url|email|number|tel|)$/.test((el.getAttribute('type') || '').toLowerCase());
}

/** Wire `dlg`. `ask` confirms discarding typed text (window.confirm on the page). `note` is the update note and
 * `home` the element it normally sits in, before `anchor` (TKT-167). Returns the handlers, for tests.
 * @param {HTMLDialogElement} dlg
 * @param {{ ask: (message: string) => boolean, note?: HTMLElement | null, home?: HTMLElement | null, anchor?: HTMLElement | null }} opts */
function wireDialog(dlg, { ask, note, home, anchor }) {
  let dirty = false, downOutside = false;
  /** A guarded dialog (TKT-246) shows its own question and stays open; true when this dialog is one. */
  const guarded = () => {
    if (!dlg.querySelector?.('[data-close-guard]')) return false;
    const box = dlg.querySelector('[data-close-ask]');
    if (box) { box.hidden = false; dlg.querySelector('[data-close-keep]')?.focus(); }
    return true;
  };
  /** May the dialog close now? A guarded one never by this way; with unsaved text, only if the person says so. */
  const mayClose = () => !guarded() && (!dirty || ask('Discard what you typed?'));
  /** TKT-167: the update note goes where it can be seen. A modal dialog sits in the browser's top layer, above
   * everything on the page, so while it is open the note lives inside it (it is position: fixed, so it doesn't move
   * the dialog's own layout); when the dialog closes it goes back. */
  const placeNote = () => {
    if (!note || !home) return;
    const host = dlg.open ? dlg : home;
    if (note.parentNode === host) return;
    if (host === dlg) dlg.prepend(note); else home.insertBefore(note, anchor && anchor.parentNode === home ? anchor : null);
  };
  /** Called when the dialog's content is replaced (a new dialog) or it opens or closes. */
  const changed = () => { dirty = false; placeNote(); };
  dlg.addEventListener('input', (/** @type {Event} */ e) => { if (isTextField(e.target)) dirty = true; });
  dlg.addEventListener('cancel', (/** @type {Event} */ e) => { if (!mayClose()) e.preventDefault(); });  // Escape
  dlg.addEventListener('close', changed);
  dlg.addEventListener('pointerdown', (/** @type {PointerEvent} */ e) => {
    downOutside = e.target === dlg && isOutside(dlg.getBoundingClientRect(), e.clientX, e.clientY);
  });
  dlg.addEventListener('click', (/** @type {MouseEvent} */ e) => {
    const outside = e.target === dlg && isOutside(dlg.getBoundingClientRect(), e.clientX, e.clientY);
    if (outside && downOutside && mayClose()) dlg.close();
    downOutside = false;
  });
  // A new dialog replaces the content (innerHTML) and showModal() sets `open`: both are mutations of dlg itself.
  // Moving the note in or out is a mutation too, but not a new dialog: it must not forget typed text.
  const observed = (/** @type {MutationRecord[]} */ records) => {
    const onlyNote = records.every(r => r.type === 'childList' && [...r.addedNodes, ...r.removedNodes].every(n => n === note));
    if (onlyNote) placeNote(); else changed();
  };
  if (typeof MutationObserver !== 'undefined') {
    new MutationObserver(observed).observe(dlg, { childList: true, attributes: true, attributeFilter: ['open'] });
  }
  return { mayClose, changed, placeNote, observed, isDirty: () => dirty };
}

export {
  isOutside, isTextField, wireDialog,
};
