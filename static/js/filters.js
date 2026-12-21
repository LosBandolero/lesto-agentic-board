// @ts-check
// Filters (TKT-21, TKT-22, TKT-31, TKT-133): search and the toolbar filters, the label picker, and the labels
// dialog it opens. Moved verbatim from app.js.
import { state } from './state.js';
import { showEpicsSetting } from './settings.js';
import { $, PHONE, esc, plural } from './util.js';
import { ageLevel } from './cards.js';
import { personIn } from './people.js';
import { api, apiAll } from './api.js';
import { can, webActor } from './session.js';
import { isArchivedBoard, loadBoard, renderBoard } from './board.js';

// Search (TKT-31) covers people too: the assignee's role name and agent name. "@jen" matches only the assignee,
// by the start of the name or of the role name.
/** @typedef {import('../../types/api').Ticket} Ticket @typedef {import('../../types/api').LabelCount} LabelCount */
/** @param {Pick<Ticket, 'assignee'>} t */
function assigneeText(t) { return t.assignee ? `${t.assignee} ${personIn(state.PEOPLE, t.assignee)?.name || ''}`.toLowerCase() : ''; }
/** @param {Ticket} t */
function matches(t) {
  const q = state.filter.q.trim().toLowerCase();
  if (q.startsWith('@')) {
    const who = q.slice(1);
    if (who && !assigneeText(t).split(/\s+/).some(w => w.startsWith(who))) return false;
  } else if (q && !(t.title.toLowerCase().includes(q) || t.key.toLowerCase().includes(q) || t.description.toLowerCase().includes(q)
                  || t.labels.join(' ').toLowerCase().includes(q) || assigneeText(t).includes(q))) return false;
  if (state.filter.type && t.type !== state.filter.type) return false;
  if (state.filter.assignee && t.assignee !== state.filter.assignee) return false;
  if (state.filter.blocked && !t.blocked) return false;
  if (state.filter.stuck && ageLevel(t) === '') return false;
  if (state.filter.labels.length) {  // all selected labels (AND), case-insensitive
    const have = new Set(t.labels.map(l => l.toLowerCase()));
    if (!state.filter.labels.every(l => have.has(l.toLowerCase()))) return false;
  }
  if (state.filter.epic && t.parent !== state.filter.epic && t.key !== state.filter.epic) return false;
  return true;
}
/** @param {Ticket} t */
function visible(t) { return matches(t) && (t.type !== 'epic' || showEpicsSetting() || t.key === state.filter.epic); }
// Label filter (TKT-21): a searchable multi-select instead of a 150-item <select>. It lives outside
// #main so board re-renders don't close it; ticking a box filters immediately (all ticked must match).
// Toolbar (TKT-22): between phone and wide desktop the filters fold into one "Filters (n)" popover.
const FOLD = matchMedia('(min-width: 701px) and (max-width: 1400px)');
const filterCount = () => (state.filter.type ? 1 : 0) + (state.filter.assignee ? 1 : 0) + state.filter.labels.length + (state.filter.blocked ? 1 : 0) + (state.filter.stuck ? 1 : 0);
function placeFilters() {
  const f = $('.filters'), b = $('#filtersBtn');
  if (!f || !b) return;
  if (!FOLD.matches || !state.filtersOpen) { f.style.top = f.style.left = ''; return; }
  const r = b.getBoundingClientRect();
  f.style.top = `${r.bottom + 4}px`;
  f.style.left = `${Math.max(8, Math.min(r.left, innerWidth - f.offsetWidth - 8))}px`;
}
function closeFilters() { if (state.filtersOpen) { state.filtersOpen = false; $('.filters')?.classList.remove('open'); } }
FOLD.addEventListener('change', () => { closeFilters(); placeFilters(); });
function labelButtonText() {
  const n = state.filter.labels.length;
  const flags = (state.filter.blocked ? '⛔' : '') + (state.filter.stuck ? '⏳' : '');
  return `${flags ? flags + ' ' : ''}${n === 1 ? esc(state.filter.labels[0]) : n ? `Labels (${n})` : flags ? [state.filter.blocked && 'Blocked', state.filter.stuck && 'Stuck'].filter(Boolean).join(' + ') : 'Labels'}`;
}
/** @param {string} query */
function pickerRows(query) {
  const q = query.trim().toLowerCase(), sel = new Set(state.filter.labels.map(l => l.toLowerCase()));
  let rows = state.boardLabels.filter(r => !q || r.label.toLowerCase().includes(q));
  const single = rows.filter(r => r.count === 1 && !sel.has(r.label.toLowerCase())).length;
  if (!q && !state.pickerShowAll) rows = rows.filter(r => r.count > 1 || sel.has(r.label.toLowerCase()));
  // any (twice): booleans subtract as 0 and 1, which puts the selected labels first
  rows.sort((a, b) => /** @type {any} */ (sel.has(b.label.toLowerCase())) - /** @type {any} */ (sel.has(a.label.toLowerCase())) || b.count - a.count || a.label.localeCompare(b.label));
  return { rows, hiddenSingles: !q && !state.pickerShowAll ? single : 0 };
}
function renderPickerList() {
  const { rows, hiddenSingles } = pickerRows($('#labelSearch').value), sel = new Set(state.filter.labels.map(l => l.toLowerCase()));
  $('#pkList').innerHTML = rows.map(r => `<label class="pk-row"><input type="checkbox" value="${esc(r.label)}" ${sel.has(r.label.toLowerCase()) ? 'checked' : ''}>
    <span class="l">${esc(r.label)}</span><span class="n">${r.count}</span></label>`).join('') || '<div class="pk-empty">No matching labels</div>';
  $('#pkAll').hidden = !hiddenSingles;
  $('#pkAll').textContent = `+ ${hiddenSingles} label${hiddenSingles > 1 ? 's' : ''} used once`;
  $('#pkList').querySelectorAll('input').forEach((/** @type {HTMLInputElement} */ c) => c.onchange = () => {
    state.filter.labels = c.checked ? [...state.filter.labels, c.value] : state.filter.labels.filter(l => l.toLowerCase() !== c.value.toLowerCase());
    renderBoard();
  });
}
// The picker's foot. Manage… renames and removes labels on every ticket, so an archived board (read-only, TKT-161)
// doesn't offer it (TKT-173), and neither does a viewer's (TKT-245); filtering by label still works there.
/** @param {boolean} readOnly */
function pickerFootHtml(readOnly) {
  return `<div class="pk-foot"><a href="#" id="pkAll"></a><span class="spacer"></span><a href="#" id="pkClear">Clear</a>${readOnly ? '' : '<a href="#" id="pkManage">Manage…</a>'}<button class="primary pk-done" id="pkDone">Done</button></div>`;
}
function openPicker() {
  const pk = $('#picker');
  state.pickerShowAll = false;
  pk.innerHTML = `<input id="labelSearch" type="search" placeholder="Find a label…" autocomplete="off">
    <label class="pk-row"><input type="checkbox" id="pkBlocked" ${state.filter.blocked ? 'checked' : ''}><span class="l">⛔ Blocked only</span><span class="n">${state.boardBlocked}</span></label>
    <label class="pk-row pk-blocked"><input type="checkbox" id="pkStuck" ${state.filter.stuck ? 'checked' : ''}><span class="l">⏳ Stuck only (over ${state.META.ui.stuck_days} days in a column)</span><span class="n">${state.boardStuck}</span></label>
    <div class="pk-list" id="pkList"></div>
    ${pickerFootHtml(isArchivedBoard() || !can('write'))}`;
  pk.hidden = false;
  renderPickerList();
  placePicker();
  $('#labelSearch').oninput = renderPickerList;
  $('#pkBlocked').onchange = (/** @type {Event & { target: HTMLInputElement }} */ e) => { state.filter.blocked = e.target.checked; renderBoard(); };
  $('#pkStuck').onchange = (/** @type {Event & { target: HTMLInputElement }} */ e) => { state.filter.stuck = e.target.checked; renderBoard(); };
  $('#pkAll').onclick = (/** @type {Event} */ e) => { e.preventDefault(); state.pickerShowAll = true; renderPickerList(); };
  $('#pkClear').onclick = (/** @type {Event} */ e) => { e.preventDefault(); state.filter.labels = []; state.filter.blocked = state.filter.stuck = false; $('#pkBlocked').checked = $('#pkStuck').checked = false; renderPickerList(); renderBoard(); };
  if ($('#pkManage')) $('#pkManage').onclick = (/** @type {Event} */ e) => { e.preventDefault(); closePicker(); labelsDialog(); };
  $('#pkDone').onclick = closePicker;
  if (!PHONE.matches) $('#labelSearch').focus();
}
function placePicker() {
  const pk = $('#picker'), b = $('#flabel');
  if (PHONE.matches || !b) { pk.style.left = pk.style.top = ''; return; }  // CSS makes it a bottom sheet
  const r = b.getBoundingClientRect(), w = pk.offsetWidth;
  pk.style.top = `${r.bottom + 4}px`;
  pk.style.left = `${Math.max(8, Math.min(r.left, innerWidth - w - 8))}px`;
}
function closePicker() { $('#picker').hidden = true; }
document.addEventListener('pointerdown', (/** @type {Event} */ e) => {
  if (!$('#picker').hidden && !/** @type {Element} */ (e.target).closest('#picker, #flabel')) closePicker();
  if (state.filtersOpen && !/** @type {Element} */ (e.target).closest('.filters, #filtersBtn, #picker')) closeFilters();
});
/** The labels that differ only in capitals, grouped. A Map: a label can be "constructor" or "__proto__" (TKT-247).
 * @param {LabelCount[]} list @returns {LabelCount[][]} */
function spellings(list) {
  const byLower = /** @type {Map<string, LabelCount[]>} */ (new Map());
  for (const l of list) { const k = l.label.toLowerCase(); byLower.set(k, [...byLower.get(k) || [], l]); }
  return [...byLower.values()].filter(g => g.length > 1);
}
// Manage labels: counts, rename / merge (renaming onto an existing label merges), remove everywhere.
async function labelsDialog() {
  const dlg = $('#dlg');
  const cur = encodeURIComponent(/** @type {string} */ (state.current));
  const list = /** @type {LabelCount[]} */ (await apiAll(`/projects/${cur}/labels`));
  const dupes = spellings(list);
  dlg.className = '';
  dlg.innerHTML = `
    <form id="lform" style="max-width:560px">
      <div class="dlg-head"><strong>Labels in ${esc(state.current)}</strong><span class="spacer"></span><button type="button" class="ghost" id="close">✕</button></div>
      <div class="dlg-body">
        ${dupes.length ? `<label>Same label, different spelling</label>${dupes.map(g => `<div class="lb-dupe">${g.map(l => `<b>${esc(l.label)}</b> ${l.count}`).join(' · ')}
          <button type="button" class="mini primary" data-merge='${esc(JSON.stringify(g.map(l => l.label)))}'>Merge into “${esc(g[0].label)}”</button></div>`).join('')}` : ''}
        <label>${plural(list.length, 'label')} · ${list.filter(l => l.count === 1).length} used once · renaming onto an existing label merges them</label>
        <div class="lb-list">${list.map(l => `<div class="lb-row" data-label="${esc(l.label)}"><span class="l">${esc(l.label)}</span><span class="n">${l.count}</span>
          <button type="button" class="mini" data-act="rename">Rename</button><button type="button" class="mini danger" data-act="remove">Remove</button></div>`).join('')}</div>
        <div class="err" id="lerr"></div>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Close</button></div>
    </form>`;
  const close = () => dlg.close();
  $('#lform', dlg).onsubmit = (/** @type {Event} */ e) => e.preventDefault();
  $('#close', dlg).onclick = close; $('#cancel', dlg).onclick = close;
  const run = async (/** @type {string} */ from, /** @type {string} */ to) => {
    try { await api('POST', `/projects/${cur}/labels/rename`, { from, to, actor: webActor() }); }
    catch (err) { $('#lerr', dlg).textContent = /** @type {Error} */ (err).message; return; }
    state.filter.labels = state.filter.labels.map(l => l.toLowerCase() === from.toLowerCase() ? to : l).filter(Boolean);
    await loadBoard(); labelsDialog();
  };
  dlg.querySelectorAll('[data-merge]').forEach((/** @type {HTMLElement} */ b) => b.onclick = async () => {
    const [into, ...rest] = /** @type {string[]} */ (JSON.parse(/** @type {string} */ (b.dataset.merge)));
    for (const l of rest) await api('POST', `/projects/${cur}/labels/rename`, { from: l, to: into, actor: webActor() }).catch(err => $('#lerr', dlg).textContent = err.message);
    await loadBoard(); labelsDialog();
  });
  dlg.querySelectorAll('.lb-row').forEach((/** @type {HTMLElement} */ row) => {
    const label = /** @type {string} */ (row.dataset.label);
    /** @type {HTMLElement} */ (row.querySelector('[data-act=rename]')).onclick = () => {  // the row's own buttons, made above
      row.innerHTML = `<input value="${esc(label)}" maxlength="60"><button type="button" class="mini primary">Save</button><button type="button" class="mini">Cancel</button>`;
      const [inp, save, cancel] = /** @type {[HTMLInputElement, HTMLElement, HTMLElement]} */ (/** @type {unknown} */ (row.children));
      inp.focus(); inp.select();
      const go = () => { const to = inp.value.trim(); if (to && to !== label) run(label, to); else labelsDialog(); };
      save.onclick = go; cancel.onclick = () => labelsDialog();
      inp.onkeydown = (/** @type {KeyboardEvent} */ e) => { if (e.key === 'Enter') { e.preventDefault(); go(); } if (e.key === 'Escape') { e.preventDefault(); labelsDialog(); } };
    };
    const rm = /** @type {HTMLElement} */ (row.querySelector('[data-act=remove]'));
    // any: dataset keeps the number as the string '1'
    rm.onclick = () => { if (rm.dataset.confirm) run(label, ''); else { rm.dataset.confirm = /** @type {any} */ (1); rm.textContent = `Remove from ${/** @type {HTMLElement} */ (row.querySelector('.n')).textContent}?`; } };
  });
  if (!dlg.open) dlg.showModal();
}

export {
  assigneeText, matches, visible, FOLD, filterCount, placeFilters, closeFilters, labelButtonText, pickerRows,
  renderPickerList, pickerFootHtml, openPicker, placePicker, closePicker, labelsDialog, spellings,
};
