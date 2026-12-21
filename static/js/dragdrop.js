// @ts-check
// Drag and drop (TKT-17, TKT-133): where a dropped card lands and the move it sends, plus the long-press touch
// drag for phones. Desktop drag events are wired by renderBoard (board.js). Moved verbatim from app.js.
import { state } from './state.js';
import { backlogSort } from './settings.js';
import { $, FINE, alertErr, firstStatus } from './util.js';
import { api } from './api.js';
import { can, webActor } from './session.js';
import { loadBoard, loadProjects } from './board.js';

// Where a card dropped at height y lands among the zone's other cards.
/** @param {HTMLElement} zone @param {string | undefined} key @param {number} y */
function insertAt(zone, key, y) {
  const cards = [...zone.querySelectorAll('.card')].filter(c => c.dataset.key !== key);
  let idx = cards.findIndex(c => { const r = c.getBoundingClientRect(); return y < r.top + r.height / 2; });
  return { cards, idx: idx === -1 ? cards.length : idx };
}
// Status only (collapsed column or a status tab): the server keeps the ticket's place.
// A drop needs a board on screen: these read state.boardData as a Board.
/** @param {string} key @param {string} status */
async function moveToStatus(key, status) {
  const t = /** @type {import('../../types/api').Board} */ (state.boardData).columns.flatMap(c => c.tickets).find(t => t.key === key);
  if (!t || t.status === status) return;  // not a card of this board: a drag from elsewhere carries its own text (TKT-247)
  try { await api('PATCH', `/tickets/${key}`, { status, actor: webActor() }); } catch (e) { alertErr(/** @type {Error} */ (e)); }
  await loadBoard(); loadProjects();
}
/** @param {string} key @param {HTMLElement} zone a .cards column body @param {number} y */
async function dropCard(key, zone, y) {
  const status = /** @type {string} */ (zone.dataset.status);
  if (zone.dataset.collapsed) return moveToStatus(key, status);
  if (status === firstStatus() && backlogSort() !== 'manual') return moveToStatus(key, status);  // a sorted list has no hand-placed order
  const all = /** @type {import('../../types/api').Board} */ (state.boardData).columns.flatMap(c => c.tickets);
  if (!all.some(t => t.key === key)) return;  // as in moveToStatus (TKT-247)
  // every card in a zone is a ticket on the board
  const pos = (/** @type {string | undefined} */ k) => /** @type {import('../../types/api').Ticket} */ (all.find(t => t.key === k)).position;
  const { cards, idx } = insertAt(zone, key, y);
  const before = idx > 0 ? pos(cards[idx - 1].dataset.key) : null;
  const after = idx < cards.length ? pos(cards[idx].dataset.key) : null;
  /** @type {number} */
  let position;
  if (before === null && after === null) position = 1;
  else if (before === null) position = /** @type {number} */ (after) - 1;
  else if (after === null) position = before + 1;
  else position = (before + after) / 2;
  try { await api('PATCH', `/tickets/${key}`, { status, position, actor: webActor() }); }
  catch (e) { alertErr(/** @type {Error} */ (e)); }
  await loadBoard(); loadProjects();
}
// Touch drag-and-drop (TKT-17). Long-press a card to pick it up; a quick swipe still scrolls.
// Drop on a column (blue marker shows where) or, on phones, on a status tab. Holding the card
// at the board's left/right edge brings in the next column; near a column's top/bottom it scrolls.
/** The touch drag in progress. @typedef {{ card: HTMLElement | null, active: boolean, timer: ReturnType<typeof setTimeout>,
 *   x0: number, y0: number, x: number, y: number, dx: number, dy: number, board: HTMLElement, edgeDir: number,
 *   edgeSince: number, zone: HTMLElement | null, tab: HTMLElement | null, ghost: HTMLElement, raf: number }} TouchDrag */
// any: only card and active exist until a touch starts; the rest are set by touchstart and tdStart before use
/** @type {TouchDrag} */
const td = /** @type {any} */ ({ card: null, active: false });
const LONG_PRESS_MS = 300, SLOP_PX = 10, EDGE_PX = 36, STEP_MS = 550;
function tdReset() { clearTimeout(td.timer); td.card = null; td.active = false; }
function tdStart() {
  const card = td.card;  // set by touchstart
  if (!card || !card.isConnected || $('#dlg').open) return tdReset();
  const r = card.getBoundingClientRect();
  Object.assign(td, { active: true, dx: td.x - r.left, dy: td.y - r.top, board: $('#board'), edgeDir: 0, zone: null, tab: null });
  state.dragging = true;  // pauses the 5s refresh
  document.body.classList.add('tdrag');
  td.ghost = /** @type {HTMLElement} */ (card.cloneNode(true));
  td.ghost.classList.add('drag-ghost');
  td.ghost.style.width = r.width + 'px';
  document.body.appendChild(td.ghost);
  card.classList.add('dragging');
  navigator.vibrate?.(15);
  tdMove();
  td.raf = requestAnimationFrame(tdTick);
}
function tdMove() {
  td.ghost.style.transform = `translate(${td.x - td.dx}px, ${td.y - td.dy}px) rotate(2deg)`;
  const el = document.elementFromPoint(td.x, td.y);
  td.zone = el?.closest('.cards') || null;
  td.tab = el?.closest('[data-tab]') || null;
  document.querySelectorAll('.over').forEach(z => { if (z !== td.zone && z !== td.tab) z.classList.remove('over'); });
  (td.zone || td.tab)?.classList.add('over');
  td.ghost.classList.toggle('on-tab', !!td.tab);
  let mark = $('.drop-mark');
  if (!td.zone || td.zone.dataset.collapsed) return mark?.remove();
  if (!mark) { mark = document.createElement('div'); mark.className = 'drop-mark'; }
  const { cards, idx } = insertAt(td.zone, /** @type {HTMLElement} */ (td.card).dataset.key, td.y);  // a drag has a card
  if (mark.nextSibling !== (cards[idx] || null) || mark.parentNode !== td.zone) td.zone.insertBefore(mark, cards[idx] || null);
}
/** @param {number} now */
function tdTick(now) {
  if (!td.active) return;
  const b = td.board.getBoundingClientRect();
  const dir = td.x < b.left + EDGE_PX ? -1 : td.x > b.right - EDGE_PX ? 1 : 0;
  if (dir !== td.edgeDir) { td.edgeDir = dir; td.edgeSince = now; }
  else if (dir && now - td.edgeSince > STEP_MS) {
    const col = /** @type {HTMLElement} */ (td.board.querySelector('.column:not(.collapsed)') || td.board.querySelector('.column'));  // a board has columns
    td.board.scrollBy({ left: dir * (col.offsetWidth + (parseFloat(getComputedStyle(td.board).columnGap) || 8)), behavior: 'smooth' });
    td.edgeSince = now;
  }
  if (td.zone) {
    const r = td.zone.getBoundingClientRect();
    if (td.y < r.top + 40) td.zone.scrollTop -= 8;
    else if (td.y > r.bottom - 40) td.zone.scrollTop += 8;
  }
  tdMove();  // what's under the finger changes while things scroll
  td.raf = requestAnimationFrame(tdTick);
}
/** @param {boolean} drop @param {TouchEvent} [e] */
function tdEnd(drop, e) {
  if (!td.active) return tdReset();
  if (e?.cancelable) e.preventDefault();  // no click on the card we just dropped
  state.suppressClickUntil = Date.now() + 500;
  cancelAnimationFrame(td.raf);
  td.ghost.remove();
  $('.drop-mark')?.remove();
  document.querySelectorAll('.over').forEach(z => z.classList.remove('over'));
  /** @type {HTMLElement} */ (td.card).classList.remove('dragging');  // an active drag has its card
  const key = /** @type {string} */ (/** @type {HTMLElement} */ (td.card).dataset.key), { zone, tab, y } = td;
  tdReset();
  state.dragging = false;
  document.body.classList.remove('tdrag');
  if (!drop) return;
  if (tab) moveToStatus(key, /** @type {string} */ (tab.dataset.tab));
  else if (zone) dropCard(key, zone, y);
}
document.addEventListener('touchstart', (/** @type {TouchEvent} */ e) => {
  const card = /** @type {Element} */ (e.target).closest('.card:not(.drag-ghost)');
  if (!card || e.touches.length > 1 || state.boardData?.project?.archived || !can('write')) return tdReset();  // archived (TKT-161) or a viewer (TKT-245): read-only
  const t = e.touches[0];
  tdReset();
  Object.assign(td, { card, x0: t.clientX, y0: t.clientY, x: t.clientX, y: t.clientY });
  td.timer = setTimeout(tdStart, LONG_PRESS_MS);
}, { passive: true });
document.addEventListener('touchmove', e => {
  if (!td.card) return;
  const t = e.touches[0];
  td.x = t.clientX; td.y = t.clientY;
  if (td.active) { e.preventDefault(); tdMove(); return; }  // the card moves, not the page
  if (Math.hypot(td.x - td.x0, td.y - td.y0) > SLOP_PX) tdReset();  // it's a scroll
}, { passive: false });
document.addEventListener('touchend', e => tdEnd(true, e), { passive: false });
document.addEventListener('touchcancel', () => tdEnd(false));
// any: the target may be a node without closest() (the document), so closest is called with ?.
document.addEventListener('contextmenu', (/** @type {any} */ e) => { if (!FINE.matches && e.target.closest?.('.card')) e.preventDefault(); });  // Android long-press menu

export {
  insertAt, moveToStatus, dropCard, td, LONG_PRESS_MS, SLOP_PX, EDGE_PX, STEP_MS, tdReset, tdStart, tdMove, tdTick,
  tdEnd,
};
