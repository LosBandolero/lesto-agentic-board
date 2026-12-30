// @ts-check
// The ticket dialog (TKT-27, TKT-133): the right-hand sheet that creates and edits a ticket, its comment thread
// and history, the assignee picker and the child tickets. Moved verbatim from app.js.
import { state } from './state.js';
import { $, PHONE, esc, fmt, fmtAge, isActive, isFinished, pq, statusColor, wfStatuses } from './util.js';
import { md } from './markdown.js';
import { peopleOf, personIn, shownAs } from './people.js';
import { avatarHtml, bustCard, tokenMarkHtml } from './faces.js';
import { typeIcon } from './cards.js';
import { actorName, actorOf, api, getTicketDetail, newIdempotencyKey } from './api.js';
import { can, webActor } from './session.js';
import { describe } from './feed.js';
import { epicName, loadBoard, loadProjects } from './board.js';

/** @typedef {import('../../types/api').People} People @typedef {import('../../types/api').HistoryEntry} HistoryEntry */
/** @typedef {import('../../types/api').Ticket} Ticket @typedef {import('../../types/api').TicketDetail} TicketDetail */

// Ticket dialog conversation (TKT-27): the comment box first, comments newest first (long ones folded), and the
// change history folded into one summary line.
/** @param {HistoryEntry} h @param {People} people */
function historyLine(h, people) {
  const e = { ticket: '', field: h.field, old: h.old, new: h.new };
  const by = actorOf(h.actor);
  return `${esc(shownAs(by, '', people).name || 'someone')}${tokenMarkHtml(by.token)}: ${describe(e)}`;
}
/** @param {Pick<TicketDetail, 'key' | 'comments' | 'history'>} t */
function commentsHtml(t) {
  const people = peopleOf(t.key), n = t.comments.length, hist = t.history.slice().reverse();
  const comments = t.comments.slice().reverse().map(c => {
    const by = actorOf(c.author), shown = shownAs(by, c.body, people), who = shown.who, a = shown.person;
    const face = shown.face ? avatarHtml(who, 34, false, people) : '<span class="face-empty"></span>';
    return `<div class="comment"><span class="cm-face">${face}</span><div><div class="who"><b title="${esc(by.account ? shown.name : who)}">${esc(shown.name || 'anonymous')}</b>${a ? `<span>${esc(a.alias || who)}</span>` : ''}${tokenMarkHtml(by.token)}<em>${fmt(c.created_at)}</em></div><div class="body md">${md(c.body)}</div></div></div>`;
  }).join('');
  const last = hist[0], ago = last ? fmtAge(Math.max(0, Date.now() - Date.parse(last.created_at))) : '';
  return `<label class="sec">Thread${n ? ` <span class="count">· ${n} · newest first</span>` : ''}</label>
    <textarea name="comment" rows="3" placeholder="Add a comment…" class="composer"></textarea>
    ${comments || '<div class="hist">No comments yet.</div>'}
    ${hist.length ? `<details class="history"><summary>History · ${hist.length} change${hist.length > 1 ? 's' : ''} · last ${esc(ago)} ago: ${historyLine(last, people)}</summary>
      ${hist.map(h => `<div class="hist">${fmt(h.created_at)} · ${historyLine(h, people)}</div>`).join('')}</details>` : ''}`;
}
// Fold long comments and a long description behind "Show more" (measured once the dialog is open), so the
// comment box stays near the top.
/** @param {ParentNode} root */
function foldLongComments(root) {
  root.querySelectorAll('.comment .body, #descView').forEach(b => {
    if (b.scrollHeight <= (b.id ? (PHONE.matches ? 160 : 300) : 340) || b.nextElementSibling?.classList.contains('more')) return;
    b.classList.add('folded');
    const btn = document.createElement('button');
    btn.type = 'button'; btn.className = 'ghost more'; btn.textContent = 'Show more';
    btn.onclick = (/** @type {Event} */ e) => { e.stopPropagation(); const f = b.classList.toggle('folded'); btn.textContent = f ? 'Show more' : 'Show less'; };
    b.after(btn);
  });
}
// Assignee picker in the ticket dialog: agents by name ("Jennifer · senior-developer-a"); the saved value stays the
// role name agents use. "Other…" switches to free text for anyone else.
/** @param {string} cur @param {string | null | undefined} key */
function assigneeChoices(cur, key) {
  const people = key ? peopleOf(key) : state.PEOPLE, here = !key || key.startsWith(state.current + '-');
  const onBoard = here && state.boardData ? state.boardData.columns.flatMap(c => c.tickets.map(t => t.assignee || '')) : [];
  const names = [...new Set([...Object.keys(people), ...onBoard, cur].filter(Boolean))];
  const label = (/** @type {string} */ n) => { const a = personIn(people, n); return a ? `${a.name} · ${n}` : n; };
  return names.map(n => [n, label(n)]).sort((a, b) => a[1].localeCompare(b[1]));
}
/** @param {string} cur @param {string | null | undefined} key @param {boolean} [free] */
function assigneeField(cur, key, free = false) {
  const people = key ? peopleOf(key) : state.PEOPLE;
  const face = cur ? avatarHtml(cur, 32, true, people) : '<span class="face-empty"></span>';
  const bust = cur && !free ? bustCard(cur, key, people) : '';
  if (bust) return `${bust}<div class="assignee-row">${face}<select name="assignee" id="tassignee"><option value="">Unassigned</option>${assigneeChoices(cur, key).map(([v, l]) =>
    `<option value="${esc(v)}" ${v === cur ? 'selected' : ''}>${esc(l)}</option>`).join('')}<option value="__other__">Other…</option></select></div>`;
  if (free) return `${face}<input name="assignee" id="tassignee" value="${esc(cur)}" placeholder="e.g. senior-developer-a or Maya">`;
  return `${face}<select name="assignee" id="tassignee"><option value="">Unassigned</option>${assigneeChoices(cur, key).map(([v, l]) =>
    `<option value="${esc(v)}" ${v === cur ? 'selected' : ''}>${esc(l)}</option>`).join('')}<option value="__other__">Other…</option></select>`;
}
/** @param {HTMLElement} row @param {string | null | undefined} key */
function wireAssignee(row, key) {
  const el = /** @type {HTMLInputElement | HTMLSelectElement} */ (row.querySelector('#tassignee'));  // made by assigneeField
  if (el.tagName === 'SELECT') el.onchange = () => {
    const free = el.value === '__other__';
    row.innerHTML = assigneeField(free ? '' : el.value, key, free);
    row.classList.toggle('has-bust', !!row.querySelector('.bust-card'));
    wireAssignee(row, key);
    if (free) /** @type {HTMLElement} */ (row.querySelector('#tassignee')).focus();
  };
}
/** A form field as v1 takes it (TKT-106 G4): labels and blocked_by as arrays (the form has them comma-separated),
 * no parent as null, ticket keys in upper case. @param {string} field @param {string} value */
function writeValue(field, value) {
  const list = () => (value || '').split(',').map(s => s.trim()).filter(Boolean);
  if (field === 'labels') return list();
  if (field === 'blocked_by') return list().map(k => k.toUpperCase());
  if (field === 'parent') return (value || '').trim().toUpperCase() || null;
  return value;
}
/** @param {string[]} list @param {string} sel @param {Record<string, string>} [labels] */
function options(list, sel, labels) { return list.map(v => `<option value="${esc(v)}" ${v === sel ? 'selected' : ''}>${esc(labels ? labels[v] : v)}</option>`).join(''); }
/** Open ticket `key`, or a blank one to create in `status`. @param {string | null | undefined} key @param {string} [status] */
async function ticketDialog(key, status) {
  const dlg = $('#dlg');
  // any: the blank ticket for the create form holds only what the form shows
  /** @type {TicketDetail} */
  const t = key ? await getTicketDetail(key) : /** @type {any} */ ({ title: '', description: '', status, type: 'task', priority: 'medium', assignee: '', labels: [], parent: '', blocked_by: [], blocks: [], comments: [], history: [], children: [] });
  t.assignee = t.assignee || '';  // v1 says null for nobody; the form and the pickers hold ''
  const statusLabels = Object.fromEntries(wfStatuses().map(s => [s.id, s.label]));
  // The ticket opens as a right-hand sheet: header with key and status, the story on the left, fields and the
  // assignee's character card on the right.
  const tids = (t.title.match(/^\[?([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*(?:\s*\/\s*[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)*)\]?\s/)?.[1] || '').split(/\s*\/\s*/).filter(x => /[\d-]/.test(x));
  const live = isActive(t.status), epic = t.parent && state.epicIndex.get(t.parent);
  const hasBust = !!(t.assignee && bustCard(t.assignee, key, key ? peopleOf(key) : state.PEOPLE));
  dlg.className = 'sheet';
  dlg.innerHTML = `
    <form method="dialog" id="tform">
      <div class="dlg-head">
        ${key ? `${typeIcon(t.type)}<span class="sheet-key">${esc(t.key)}</span>${tids.map(x => `<span class="tid">${esc(x)}</span>`).join('')}
          <span class="status-pill${live ? ' live' : ''}"><i style="background:${statusColor(t.status)}"></i>${esc(statusLabels[t.status] || t.status)}</span>` : '<strong>Create ticket</strong>'}
        <span class="spacer"></span>
        ${key ? '<button type="button" class="ghost danger" id="del">Delete</button>' : ''}
        <button type="button" class="ghost" id="close">✕</button>
      </div>
      <div class="dlg-body">
        <div class="dlg-grid">
        <div class="dlg-main">
          ${key ? `<div class="sheet-eyebrow">${epic ? `◆ <span class="ep">${esc(epicName(epic))}</span> <span>·</span>` : ''} ${esc(t.type)}</div>` : ''}
          <label for="ttitle"${key ? ' style="position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)"' : ''}>Title</label><textarea class="title-input" id="ttitle" name="title" rows="1" required placeholder="What needs doing?">${esc(t.title)}</textarea>
          <label>Description</label>
          ${key ? `<div class="desc-view md ${t.description ? '' : 'placeholder'}" id="descView" title="Click to edit">${t.description ? md(t.description) : 'Add a description…'}</div>` : ''}
          <textarea name="description" rows="8" ${key ? 'style="display:none"' : ''} placeholder="Markdown supported: **bold**, lists, \`code\`, links">${esc(t.description)}</textarea>
          ${key ? `
            ${t.children.length ? `<label>Child tickets (${t.children.length})</label>${childrenHtml(t.children)}` : ''}
            ${t.blocks.length ? `<label>Blocks</label><div>${t.blocks.map(c => `<a href="#" data-open="${c}">${c}</a>`).join(', ')}</div>` : ''}
            ${commentsHtml(t)}
          ` : ''}
        </div>
        <div class="dlg-side">
          <div class="wide"><label for="tassignee">Assignee</label><div class="assignee-row${hasBust ? ' has-bust' : ''}" id="arow">${assigneeField(t.assignee, key)}</div></div>
          <div class="wide"><label>Status</label><select name="status">${options(wfStatuses().map(s => s.id), t.status, statusLabels)}</select></div>
          <div><label>Priority</label><select name="priority">${options(state.META.priorities, t.priority)}</select></div>
          <div><label>Type</label><select name="type">${options(state.META.types, t.type)}</select></div>
          <div><label>Labels</label><input name="labels" value="${esc(t.labels.join(', '))}" placeholder="comma, separated"></div>
          <div><label>Parent (epic)</label><input name="parent" value="${esc(t.parent || '')}" placeholder="e.g. ${esc(state.current)}-1"></div>
          <div class="wide"><label>Blocked by ${t.blocked ? '<span class="chip blocked">⛔ blocked</span>' : ''}</label><input name="blocked_by" value="${esc(t.blocked_by.join(', '))}" placeholder="e.g. ${esc(state.current)}-2, ${esc(state.current)}-5"></div>
          ${key ? `<div><label>Created</label><div class="hist">${fmt(t.created_at)}${actorName(t.created_by) ? ' by ' + esc(actorName(t.created_by)) : ''}</div></div><div><label>Updated</label><div class="hist">${fmt(t.updated_at)}</div></div>` : ''}
        </div>
      </div><div class="err" id="terr"></div></div>
      <div class="dlg-foot"><button type="button" id="cancel">Cancel</button><button class="primary" type="submit">${key ? 'Save' : 'Create'}</button></div>
    </form>`;
  const close = () => dlg.close();
  $('#close', dlg).onclick = close; $('#cancel', dlg).onclick = close;
  dlg.querySelectorAll('[data-open]').forEach((/** @type {HTMLElement} */ a) => a.onclick = (/** @type {Event} */ e) => { e.preventDefault(); e.stopPropagation(); ticketDialog(a.dataset.open); });
  const dv = $('#descView', dlg);
  if (dv) dv.onclick = (/** @type {Event & { target: HTMLElement }} */ e) => {
    if (e.target.closest('a')) return;
    dv.style.display = 'none';
    if (dv.nextElementSibling?.classList.contains('more')) dv.nextElementSibling.remove();
    const ta = $('[name=description]', dlg); ta.style.display = ''; ta.focus();
  };
  if (key) $('#del', dlg).onclick = async () => {
    if ($('#del', dlg).dataset.confirm) { await api('DELETE', `/tickets/${encodeURIComponent(key)}?${pq({ actor: webActor() })}`); close(); loadBoard(); loadProjects(); }
    else { $('#del', dlg).dataset.confirm = 1; $('#del', dlg).textContent = 'Click again to delete'; }
  };
  // Values as loaded. On Save we send only the fields the user changed, so edits made
  // meanwhile by agents/CLI to other fields are not overwritten (TKT-6).
  const FIELDS = ['title', 'description', 'status', 'type', 'priority', 'assignee', 'labels', 'parent', 'blocked_by'];
  wireAssignee($('#arow', dlg), key);
  // The title is a wrapping textarea that behaves like a one-line field: Enter saves, pasted line breaks become spaces.
  const ti = $('[name=title]', dlg), fit = () => { ti.style.height = 'auto'; ti.style.height = ti.scrollHeight + 'px'; };
  ti.onkeydown = (/** @type {KeyboardEvent} */ e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); $('#tform', dlg).requestSubmit(); } };
  ti.oninput = () => { if (/\n/.test(ti.value)) ti.value = ti.value.replace(/\s*\n\s*/g, ' '); fit(); };
  const initial = Object.fromEntries(new FormData($('#tform', dlg)));
  const idem = newIdempotencyKey();  // one per dialog: a double submit creates one ticket
  $('#tform', dlg).onsubmit = async (/** @type {Event & { target: HTMLFormElement }} */ e) => {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target));
    const body = /** @type {Record<string, unknown>} */ ({});
    for (const k of FIELDS) if (!key || f[k] !== initial[k]) body[k] = writeValue(k, /** @type {string} */ (f[k]));
    if (f.comment) body.comment = f.comment;
    if (key && !Object.keys(body).length) return close();
    body.actor = webActor();
    try {
      if (key) await api('PATCH', `/tickets/${encodeURIComponent(key)}`, body);
      else await api('POST', `/projects/${encodeURIComponent(/** @type {string} */ (state.current))}/tickets`, body, { idempotencyKey: idem });
      close(); loadBoard(); loadProjects();
    } catch (err) { $('#terr', dlg).textContent = /** @type {Error} */ (err).message; }
  };
  if (!dlg.open) dlg.showModal();
  fit();
  foldLongComments(dlg);
  if (key && (ticketReadOnly(key) || !can('write'))) {  // an archived project's tickets (TKT-161), and any ticket for a viewer (TKT-245), can be read, not changed
    const f = $('#tform', dlg);
    f.querySelectorAll('input, select, textarea').forEach((/** @type {HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement} */ el) => { el.disabled = true; });
    f.querySelectorAll('[type=submit], #del, .composer').forEach((/** @type {HTMLElement} */ el) => { el.hidden = true; });
    if (dv) { dv.onclick = null; dv.removeAttribute('title'); }
    $('#cancel', dlg).textContent = 'Close';
    $('.dlg-head .spacer', dlg).insertAdjacentHTML('beforebegin', `<span class="ro-tag">${ticketReadOnly(key) ? 'Archived · read-only' : 'Read-only'}</span>`);
    $('#close', dlg).focus();
    return;
  }
  // Desktop: straight into the title. Phone: no surprise keyboard (and never Delete).
  (PHONE.matches ? $('#close', dlg) : $('[name=title]', dlg)).focus();
}
/** Is this ticket's project archived (TKT-161)? From the open board when it is that project, else the project list.
 * @param {string} key */
function ticketReadOnly(key) {
  const own = state.boardData?.project;
  if (own && key.startsWith(own.key + '-')) return !!own.archived;
  return !!state.projects.find(p => key.startsWith(p.key + '-'))?.archived;
}

// Children grouped by status, from the board when we have it (same project), else a plain list.
/** @param {import('../../types/api').TicketKey[]} keys */
function childrenHtml(keys) {
  const byKey = new Map((state.boardData?.columns || []).flatMap(c => c.tickets).map(x => [x.key, x]));
  if (!keys.every(k => byKey.has(k))) return `<div>${keys.map(c => `<a href="#" data-open="${esc(c)}">${esc(c)}</a>`).join(', ')}</div>`;
  // every key is on the board (checked above)
  const done = keys.filter(k => isFinished(/** @type {Ticket} */ (byKey.get(k)).status)).length;
  return `<div class="ebar wide"><i style="width:${Math.round(done / keys.length * 100)}%"></i></div>` + wfStatuses().map(s => {
    const ks = keys.filter(k => /** @type {Ticket} */ (byKey.get(k)).status === s.id);
    return ks.length ? `<div class="kids"><span class="ks"><span style="color:${statusColor(s.id)}">●</span> ${esc(s.label)} ${ks.length}</span>
      ${ks.map(k => `<a href="#" data-open="${esc(k)}" title="${esc(/** @type {Ticket} */ (byKey.get(k)).title)}">${esc(k)}</a>`).join(' ')}</div>` : '';
  }).join('');
}

export {
  historyLine, commentsHtml, foldLongComments, assigneeChoices, assigneeField, wireAssignee, writeValue, options, ticketDialog,
  ticketReadOnly, childrenHtml,
};
