// @ts-check
// Workflows (TKT-35, TKT-133): the workflows list and editor, the status mapping when tickets would be stranded,
// and the project settings dialog that picks a project's workflow. Moved verbatim from app.js.
import { state } from './state.js';
import { KEYS, prefSet } from './settings.js';
import { $, alertErr, esc, pq } from './util.js';
import { useFaces } from './faces.js';
import { api, apiAll, getProject, listProjects, newIdempotencyKey } from './api.js';
import { can, webActor } from './session.js';
import { agentSnippet } from './snippet.js';
import { boardGuide } from './onboarding.js';
import { labelsDialog } from './filters.js';
import { loadBoard, loadProjects, renderBoard, renderEmpty, setArchived } from './board.js';
/** @typedef {import('../../types/api').Workflow} Workflow @typedef {import('../../types/api').Project} Project */
/** @typedef {import('../../types/api').Status} Status */
/** A status as the editor holds it: one the admin just added has no id yet. */
/** @typedef {{ id?: string, label: string, color: string, kind: string }} StatusRow */
/** @typedef {{ id: string, label: string, count: number }} Stranded */
/** An event on a form field the dialog made itself. @typedef {Event & { target: HTMLInputElement }} FieldEvent */

// ---------------- Workflows (TKT-35)
const WF_KINDS = [['waiting', 'Waiting'], ['active', 'Being worked on'], ['finished', 'Finished'], ['ready', 'Finished, ready to release'], ['released', 'Released']];
const WF_PALETTE = ['#79a6ff', '#c39bff', '#ffb224', '#6fd08c', '#4fd1c5', '#ff8a7a', '#e6c84f'];
/** @param {{ label: string, color: string }[]} sts */
const wfChips = sts => `<div class="wf-chips">${sts.map(s => `<span class="wf-chip"><i style="background:${esc(s.color)}"></i>${esc(s.label)}</span>`).join('<span class="wf-arrow" aria-hidden="true">→</span>')}</div>`;
/** @param {Pick<Workflow, 'visibility' | 'projects'>} w */
const wfAudience = w => w.visibility === 'all' ? 'All projects' : (w.projects.join(', ') || 'No project yet');
// Statuses that hold tickets and don't exist in `target`: the ones the admin must map.
/** @param {Record<string, number>} counts @param {{ id: string, label: string }[]} from @param {{ id?: string }[]} target
 * @returns {Stranded[]} */
function strandedStatuses(counts, from, target) {
  const keep = new Set(target.map(s => s.id));
  return from.filter(s => counts[s.id] && !keep.has(s.id)).map(s => ({ id: s.id, label: s.label, count: counts[s.id] }));
}
/** @param {Stranded[]} stranded @param {{ label: string }[]} target @param {Record<string, string>} [chosen] */
function wfMapHtml(stranded, target, chosen = {}) {
  if (!stranded.length) return '';
  return `<div class="wf-map"><label>Where should these tickets go?</label>${stranded.map(s => `<div class="wf-map-row">
    <span>${esc(s.label)} <small>${s.count} ticket${s.count === 1 ? '' : 's'}</small></span><span class="wf-arrow" aria-hidden="true">→</span>
    <select data-map="${esc(s.id)}" required aria-label="New status for ${esc(s.label)}"><option value="">Choose…</option>${target.map(t => `<option value="${esc(t.label)}" ${chosen[s.id] === t.label ? 'selected' : ''}>${esc(t.label)}</option>`).join('')}</select></div>`).join('')}</div>`;
}
/** Old status id -> chosen new status, from the dialog's mapping selects. @param {ParentNode} root @returns {Record<string, string>} */
const readMapping = root => Object.fromEntries([.../** @type {NodeListOf<HTMLSelectElement>} */ (root.querySelectorAll('[data-map]'))].map(s => [s.dataset.map, s.value]));
async function workflowsChanged() { state.META.ui = (/** @type {import('../../types/api').Meta} */ (await api('GET', '/meta'))).ui; await loadProjects(); await loadBoard(); }
async function workflowsDialog() {
  const dlg = $('#dlg');
  /** @type {Workflow[]} */
  let list;
  try { list = await apiAll('/workflows'); } catch (e) { return alertErr(/** @type {Error} */ (e)); }
  dlg.className = '';
  dlg.innerHTML = `
    <form>
      <div class="dlg-head"><strong>Workflows</strong><span class="spacer"></span><button type="button" class="ghost" id="close">✕</button></div>
      <div class="dlg-body"><div class="wf-list">${list.map(w => `
        <div class="wf-card" data-id="${w.id}">
          <div class="wf-card-head"><b>${esc(w.name)}</b>${w.builtin ? '<span class="wf-tag">Built in</span>' : ''}
            <span class="wf-acts">${w.builtin ? '' : '<button type="button" class="mini" data-act="edit">Edit</button>'}<button type="button" class="mini" data-act="copy">Duplicate</button>${w.builtin ? '' : '<button type="button" class="mini danger" data-act="del">Delete</button>'}</span></div>
          ${w.description ? `<div class="wf-meta">${esc(w.description)}</div>` : ''}
          ${wfChips(w.statuses)}
          <div class="wf-meta">Visible to: ${esc(wfAudience(w))} · Used by: ${esc(w.used_by.join(', ') || 'no project')}</div>
        </div>`).join('')}</div><div class="err" id="werr"></div></div>
      <div class="dlg-foot"><button type="button" id="cancel">Close</button><button type="button" class="primary" id="wnew">New workflow</button></div>
    </form>`;
  $('form', dlg).onsubmit = (/** @type {Event} */ e) => e.preventDefault();
  $('#close', dlg).onclick = () => dlg.close(); $('#cancel', dlg).onclick = () => dlg.close();
  $('#wnew', dlg).onclick = () => workflowEditor(null);
  dlg.querySelectorAll('[data-act]').forEach((/** @type {HTMLElement} */ b) => b.onclick = async () => {
    const w = /** @type {Workflow} */ (list.find(x => x.id === +/** @type {string} */ (/** @type {HTMLElement} */ (b.closest('.wf-card')).dataset.id)));  // its own card
    if (b.dataset.act === 'edit') return workflowEditor(w);
    if (b.dataset.act === 'copy') return workflowEditor(null, { copy: w });
    if (!b.dataset.confirm) { b.dataset.confirm = /** @type {any} */ (1); b.textContent = `Delete ${w.name}?`; return; }  // any: dataset keeps '1'
    try { await api('DELETE', `/workflows/${w.id}?${pq({ actor: webActor() })}`); await workflowsChanged(); workflowsDialog(); }
    catch (e) { $('#werr', dlg).textContent = /** @type {Error} */ (e).message; }
  });
  if (!dlg.open) dlg.showModal();
}
// `back(saved)` returns to wherever the editor was opened from; the default is the Workflows list.
/** @param {Workflow | null} w @param {{ copy?: Workflow, project?: Project, back?: (saved?: Workflow) => unknown }} [opts] */
async function workflowEditor(w, { copy, project, back } = {}) {
  const dlg = $('#dlg');
  /** @type {Project[]} */
  let all;
  try { all = await listProjects(true); } catch (e) { return alertErr(/** @type {Error} */ (e)); }
  const src = w || copy, leave = back || (() => workflowsDialog());
  /** @type {StatusRow[]} */
  let rows = (src ? src.statuses : /** @type {StatusRow[]} */ ([{ label: 'To Do', color: '#6f6d68', kind: 'waiting' }, { label: 'In Progress', color: '#ffb224', kind: 'active' }, { label: 'Done', color: '#6fd08c', kind: 'finished' }]))
    .map(s => ({ ...s, id: w ? s.id : undefined }));
  const access = new Set(w ? w.projects : project ? [project.key] : []), using = new Set(w ? w.used_by : []);
  const title = w ? `Edit ${w.name}` : 'New workflow';
  dlg.className = '';
  dlg.innerHTML = `
    <form id="wform">
      <div class="dlg-head"><strong>${esc(title)}</strong><span class="spacer"></span><button type="button" class="ghost" id="close">✕</button></div>
      <div class="dlg-body">
        <label>Name</label><input name="name" required maxlength="40" value="${esc(w?.name || (copy ? copy.name + ' copy' : ''))}" placeholder="Bug triage">
        <label>Description (optional)</label><input name="description" value="${esc(src?.description)}">
        <label>Statuses, in order</label>
        <div id="wfrows"></div>
        <button type="button" class="mini" id="wfadd">Add status</button>
        <p class="wf-hint">New tickets start in the first status. Finished statuses count a ticket as complete and unblock others. Add one "ready to release" and one "released" status to get the Release button.</p>
        <div id="wfmap"></div>
        <label style="margin-top:14px">Who can see this workflow</label>
        <label class="check"><input type="radio" name="vis" value="all" ${w?.visibility === 'selected' ? '' : 'checked'}> All projects</label>
        <label class="check"><input type="radio" name="vis" value="selected" ${w?.visibility === 'selected' ? 'checked' : ''}> Only these projects</label>
        <div class="wf-projects" id="wfprojects">${all.map(p => `<label class="check"><input type="checkbox" data-project="${esc(p.key)}" ${access.has(p.key) || using.has(p.key) ? 'checked' : ''} ${using.has(p.key) ? 'disabled' : ''}> ${esc(p.name)} (${esc(p.key)})${using.has(p.key) ? ' · using it' : ''}</label>`).join('')}</div>
        <div class="err" id="werr"></div>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Cancel</button><button class="primary" type="submit">${w ? 'Save' : 'Create'}</button></div>
    </form>`;
  const box = $('#wfrows', dlg), mapBox = $('#wfmap', dlg);
  const named = () => rows.filter(r => r.label.trim());
  const drawMap = () => { const chosen = readMapping(mapBox); mapBox.innerHTML = w ? wfMapHtml(strandedStatuses(w.usage, w.statuses, named()), named(), chosen) : ''; };
  const draw = () => {
    box.innerHTML = rows.map((r, i) => `<div class="wf-row" data-i="${i}">
      <span class="wf-move"><button type="button" class="ghost mini" data-up ${i ? '' : 'disabled'} aria-label="Move up">↑</button><button type="button" class="ghost mini" data-down ${i < rows.length - 1 ? '' : 'disabled'} aria-label="Move down">↓</button></span>
      <input data-f="label" required maxlength="30" value="${esc(r.label)}" placeholder="Status name" aria-label="Status name">
      <select data-f="kind" aria-label="Status kind">${WF_KINDS.map(([v, l]) => `<option value="${v}" ${r.kind === v ? 'selected' : ''}>${l}</option>`).join('')}</select>
      <input data-f="color" type="color" value="${esc(r.color)}" aria-label="Status color">
      <button type="button" class="ghost" data-rm aria-label="Remove status" ${rows.length > 2 ? '' : 'disabled'}>✕</button></div>`).join('');
    drawMap();
  };
  box.oninput = (/** @type {FieldEvent} */ e) => { const f = e.target.dataset.f; if (f) { /** @type {Record<string, string>} */ (rows[+/** @type {string} */ (/** @type {HTMLElement} */ (e.target.closest('.wf-row')).dataset.i)])[f] = e.target.value; if (f === 'label') drawMap(); } };
  box.onclick = (/** @type {Event & { target: HTMLElement }} */ e) => {
    const b = e.target.closest('button'); if (!b) return;
    const i = +/** @type {string} */ (/** @type {HTMLElement} */ (b.closest('.wf-row')).dataset.i);
    if ('rm' in b.dataset) rows.splice(i, 1);
    else { const j = 'up' in b.dataset ? i - 1 : i + 1; [rows[i], rows[j]] = [rows[j], rows[i]]; }
    draw();
  };
  $('#wfadd', dlg).onclick = () => { if (rows.length >= 12) return; rows.push({ label: '', color: WF_PALETTE[rows.length % WF_PALETTE.length], kind: 'active' }); draw(); box.querySelector('.wf-row:last-child [data-f=label]').focus(); };
  const syncVis = () => { $('#wfprojects', dlg).hidden = dlg.querySelector('[name=vis]:checked').value !== 'selected'; };
  dlg.querySelectorAll('[name=vis]').forEach((/** @type {HTMLElement} */ r) => r.onchange = syncVis);
  $('#close', dlg).onclick = () => leave(); $('#cancel', dlg).onclick = () => leave();
  $('#wform', dlg).onsubmit = async (/** @type {Event & { target: HTMLFormElement }} */ e) => {
    e.preventDefault();
    const f = /** @type {any} */ (new FormData(e.target));  // any: get() is string | File, and these fields are text
    const body = { name: f.get('name').trim(), description: f.get('description').trim(), statuses: rows, visibility: f.get('vis'),
      projects: [...dlg.querySelectorAll('[data-project]:checked')].map(c => c.dataset.project), mapping: readMapping(mapBox), actor: webActor() };
    try {
      const saved = w ? await api('PATCH', `/workflows/${w.id}`, body) : await api('POST', '/workflows', body);
      await workflowsChanged(); leave(saved);
    } catch (err) { $('#werr', dlg).textContent = /** @type {Error} */ (err).message; }
  };
  draw(); syncVis();
  if (!dlg.open) dlg.showModal();
}
// The project dialog's workflow field. Switching an archived project's workflow would move its tickets to other
// statuses, so the select is locked there (TKT-173, read-only board: TKT-161) with a hint to unarchive first; the
// project's name and description stay editable. "manage" edits workflows, not this project, so it stays.
// TKT-245: workflows are the admins' (creating one, editing one, switching a project's), so only an admin gets the
// two links and can switch an existing project; a member still picks the workflow of a project they create.
/** @param {Workflow[]} flows @param {number} chosen @param {Project} [p] @param {boolean} [admin] */
function workflowFieldHtml(flows, chosen, p, admin = true) {
  const ro = !!p?.archived, locked = ro || (!!p && !admin);
  return `<label for="pworkflow">Workflow${ro || !admin ? '' : ' · <a href="#" id="pnewwf">create new</a>'}${admin ? ' · <a href="#" id="pmanagewf">manage</a>' : ''}</label>
        <select name="workflow" id="pworkflow"${locked ? ' disabled' : ''}>${flows.map(w => `<option value="${w.id}" ${w.id === chosen ? 'selected' : ''}>${esc(w.name)}${!p && w.visibility === 'selected' ? ' (restricted: this project gets access)' : ''}</option>`).join('')}</select>${ro ? `
        <p class="field-hint">Archived: unarchive the project to change its workflow.</p>` : locked ? `
        <p class="field-hint">An admin changes a project's workflow.</p>` : ''}`;
}
// `draft` keeps what was typed while the admin stepped out to create a workflow.
/** @param {Project} [p] @param {Record<string, FormDataEntryValue | number | undefined>} [draft] */
async function projectDialog(p, draft) {
  const dlg = $('#dlg');
  /** @type {Workflow[]} */
  let flows;
  try { flows = await (p ? apiAll(`/workflows?project=${encodeURIComponent(p.key)}`) : apiAll('/workflows')); } catch (e) { return alertErr(/** @type {Error} */ (e)); }
  // the built-in workflow always exists
  const v = { ...p, ...draft }, chosen = +(draft?.workflow || p?.workflow.id || /** @type {Workflow} */ (flows.find(w => w.builtin)).id);
  // TKT-245: what the role may change here. A viewer reads the settings (and keeps this browser's own choices and
  // the agent instructions); a member edits all but the path and the workflow; deleting is an admin's.
  const write = can('write'), admin = can('admin');
  dlg.className = '';
  dlg.innerHTML = `
    <form id="pform" style="max-width:520px">
      <div class="dlg-head"><strong>${p ? 'Project settings' : 'New project'}</strong><span class="spacer"></span><button type="button" class="ghost" id="close">✕</button></div>
      <div class="dlg-body">
        <label>Name</label><input name="name" required value="${esc(v.name)}" placeholder="Acme"${write ? '' : ' disabled'}>
        <label>Key (ticket prefix)</label><input name="key" required value="${esc(v.key)}" ${p ? 'disabled' : ''} placeholder="ACME" style="text-transform:uppercase">
        <label>Description</label><textarea name="description" rows="3"${write ? '' : ' disabled'}>${esc(v.description)}</textarea>
        <label>Local path (optional)</label><input name="path" value="${esc(v.path)}" placeholder="/path/to/project"${admin ? '' : ' disabled aria-describedby="ppathHint"'}>${admin ? '' : `
        <p class="field-hint" id="ppathHint">Only an admin sets the path: the server reads the agent files there.</p>`}
        ${workflowFieldHtml(flows, chosen, p, admin)}
        <div id="pwf"></div>
        ${p ? `<label class="check"><input type="checkbox" id="pinitials" ${useFaces() ? '' : 'checked'}> Show initials instead of faces (this browser)</label>
        <label>Agents</label><button type="button" id="psnippet">CLAUDE.md instructions for this project…</button>
        ${write ? `<label>Archive</label><p class="field-hint">${p.archived ? 'This project is archived: its board is read-only and it is off the sidebar.' : 'Archiving takes the project off the sidebar and makes its board read-only. Its tickets and key are kept.'}</p>
        <button type="button" id="parchive">${p.archived ? 'Unarchive project' : 'Archive project'}</button>` : ''}` : ''}
        <div class="del-confirm" id="pdelbox" role="alert" hidden></div>
        <div class="err" id="perr"></div>
      </div>
      <div class="dlg-foot">
        ${p ? `${admin ? '<button type="button" class="danger" id="pdel">Delete project</button>' : ''}${p.archived || !write ? '<span style="margin-right:auto"></span>' : '<button type="button" id="plabels" style="margin-right:auto">Labels…</button>'}` : ''}
        <button type="button" id="cancel">${write ? 'Cancel' : 'Close'}</button>${write ? `<button class="primary" type="submit">${p ? 'Save' : 'Create'}</button>` : ''}
      </div>
    </form>`;
  const close = () => dlg.close();
  $('#close', dlg).onclick = close; $('#cancel', dlg).onclick = close;
  const wfBox = $('#pwf', dlg), wfSel = $('#pworkflow', dlg);
  const drawWf = () => {
    const w = /** @type {Workflow} */ (flows.find(x => x.id === +wfSel.value));  // the select lists exactly these
    const stranded = p && w.id !== p.workflow.id ? strandedStatuses(p.counts, p.statuses, w.statuses) : [];
    wfBox.innerHTML = wfChips(w.statuses) + wfMapHtml(stranded, w.statuses);
  };
  wfSel.onchange = drawWf; drawWf();
  const fields = () => Object.fromEntries(new FormData($('#pform', dlg)));
  const idem = newIdempotencyKey();  // one per dialog: a double submit creates one project
  if ($('#pnewwf', dlg)) $('#pnewwf', dlg).onclick = (/** @type {Event} */ e) => { e.preventDefault(); const typed = fields(); workflowEditor(null, { project: p, back: saved => projectDialog(p, { ...typed, workflow: saved?.id || typed.workflow }) }); };
  if ($('#pmanagewf', dlg)) $('#pmanagewf', dlg).onclick = (/** @type {Event} */ e) => { e.preventDefault(); workflowsDialog(); };
  if ($('#plabels', dlg)) $('#plabels', dlg).onclick = () => labelsDialog();
  if (p) $('#psnippet', dlg).onclick = () => snippetDialog(p.key, { back: () => projectDialog(p) });
  if (p) $('#pinitials', dlg).onchange = (/** @type {FieldEvent} */ e) => { prefSet(KEYS.avatars(), e.target.checked ? 'initials' : 'faces'); renderBoard(); };
  /** Archive or unarchive from here (TKT-161), then close. @param {boolean} archived */
  const archive = async archived => {
    // wired only when there is a project
    try { await setArchived(/** @type {Project} */ (p).key, archived); close(); } catch (err) { $('#perr', dlg).textContent = /** @type {Error} */ (err).message; }
  };
  if (p && $('#parchive', dlg)) $('#parchive', dlg).onclick = () => archive(!p.archived);
  // Delete asks first and says what it costs (TKT-140): the tickets go, the key is retired for good, and
  // archiving is offered as the gentler way out.
  if (p && $('#pdel', dlg)) $('#pdel', dlg).onclick = () => {
    const box = $('#pdelbox', dlg);
    box.innerHTML = deleteWarningHtml(p); box.hidden = false;
    box.scrollIntoView?.({ block: 'nearest' });
    if ($('#parchive2', dlg)) $('#parchive2', dlg).onclick = () => archive(true);
    if ($('#pkeep', dlg)) $('#pkeep', dlg).onclick = () => { box.hidden = true; box.innerHTML = ''; $('#pdel', dlg).focus(); };
    $('#pdelgo', dlg).onclick = async () => {
      try { await api('DELETE', `/projects/${encodeURIComponent(p.key)}?${pq({ actor: webActor() })}`); } catch (err) { $('#perr', dlg).textContent = /** @type {Error} */ (err).message; return; }
      close(); state.current = null; location.hash = ''; await loadProjects(); renderEmpty();
    };
    ($('#parchive2', dlg) || $('#pkeep', dlg)).focus();
  };
  $('#pform', dlg).onsubmit = async (/** @type {Event & { target: HTMLFormElement }} */ e) => {
    e.preventDefault();
    if (!write) return close();  // a viewer's dialog has no Save; Enter in a field ends here
    const f = Object.fromEntries(new FormData(e.target));  // a disabled field (the path, for a member) is not in it
    /** @type {string | null} */
    let created = null;
    try {
      if (p) {
        const { workflow, ...rest } = f;
        // archived, or not an admin: the select is disabled, so the form sends no workflow and nothing is switched (TKT-173, TKT-245)
        if (!p.archived && workflow !== undefined && +workflow !== p.workflow.id) await api('PUT', `/projects/${encodeURIComponent(p.key)}/workflow`, { workflow: +workflow, mapping: readMapping(dlg), actor: webActor() });
        await api('PATCH', `/projects/${encodeURIComponent(p.key)}`, { ...rest, actor: webActor() });
      }
      else { const np = await api('POST', '/projects', { ...f, actor: webActor() }, { idempotencyKey: idem }); state.current = np.key; location.hash = np.key; created = np.key; }
      close(); await loadProjects(); loadBoard();
      if (created) snippetDialog(created, { created: true });  // first run: what to tell the agents (TKT-73)
    } catch (err) { $('#perr', dlg).textContent = /** @type {Error} */ (err).message; }
  };
  if (!dlg.open) dlg.showModal();
}

// What deleting a project costs (TKT-140, ADR-0009 A.5): its tickets, and its key for good. An active project is
// offered "Archive instead"; an archived one, "Keep it". Text only; the dialog wires the buttons.
/** @param {{ key: string, total: number, archived?: boolean }} p */
function deleteWarningHtml(p) {
  const key = esc(p.key), n = p.total;
  return `<p><b>Delete ${key} for good?</b> Its ${n} ${n === 1 ? 'ticket goes' : 'tickets go'} with it, and the key <code>${key}</code>
    is retired: no project can ever use it again.</p>
    ${p.archived ? '' : '<p>Archiving instead keeps every ticket and the key, and only takes the project off the sidebar.</p>'}
    <div class="del-actions">${p.archived ? '<button type="button" id="pkeep">Keep it</button>'
      : '<button type="button" class="primary" id="parchive2">Archive instead</button>'}<button type="button" class="danger" id="pdelgo">Delete ${key} for good</button></div>`;
}

// The CLAUDE.md block for a project's agents (TKT-73): the text `lesto snippet KEY` prints, from snippet.js, in a
// <pre> with a Copy button. Opened from Project settings, and right after a project is created (first run).
// Copying needs the clipboard API (HTTPS or localhost); elsewhere the text is selected for the person to copy.
/** @param {string} key @param {{ created?: boolean, back?: () => unknown }} [opts] */
async function snippetDialog(key, { created = false, back } = {}) {
  const dlg = $('#dlg');
  let text;
  try { text = agentSnippet(await getProject(key)); } catch (e) { return alertErr(/** @type {Error} */ (e)); }
  dlg.className = '';
  dlg.innerHTML = `
    <form id="sform" style="max-width:680px">
      <div class="dlg-head"><strong>${created ? `Project ${esc(key)} is ready` : `Agent instructions for ${esc(key)}`}</strong><span class="spacer"></span><button type="button" class="ghost" id="close" aria-label="Close">✕</button></div>
      <div class="dlg-body">
        <p class="snippet-hint">${created ? 'Next, tell your agents about it. ' : ''}Paste this into the project's <code>CLAUDE.md</code> (or each agent's instructions), so agents put their work on this board and follow its workflow. <code>lesto snippet ${esc(key)}</code> prints the same text.</p>
        <pre class="snippet" id="snippetText" tabindex="0" aria-label="CLAUDE.md instructions">${esc(text)}</pre>
        <div class="snippet-status" id="snippetStatus" role="status" aria-live="polite"></div>
      </div>
      <div class="dlg-foot">${back ? '<button type="button" id="sback">Back</button>' : ''}<button type="button" id="cancel">Close</button><button type="button" class="primary" id="scopy">Copy</button></div>
    </form>`;
  const close = () => dlg.close(), status = $('#snippetStatus', dlg), pre = $('#snippetText', dlg);
  $('#sform', dlg).onsubmit = (/** @type {Event} */ e) => e.preventDefault();
  $('#close', dlg).onclick = close; $('#cancel', dlg).onclick = close;
  if (back) $('#sback', dlg).onclick = () => back();
  $('#scopy', dlg).onclick = async () => {
    try {
      if (!navigator.clipboard) throw new Error('no clipboard');
      await navigator.clipboard.writeText(text);
      prefSet(KEYS.snippetCopied(key), '1'); boardGuide();  // tick the first-run guide's step 3 now (TKT-72)
      status.textContent = 'Copied. Paste it into CLAUDE.md.';
    } catch (e) {  // plain HTTP on the network, or the browser said no: select it for Cmd/Ctrl+C
      getSelection()?.selectAllChildren(pre);
      status.textContent = 'Could not copy here. The text is selected: press Cmd+C or Ctrl+C.';
    }
  };
  if (!dlg.open) dlg.showModal();
  $('#scopy', dlg).focus();
}

export {
  WF_KINDS, WF_PALETTE, wfChips, wfAudience, strandedStatuses, wfMapHtml, readMapping, workflowsChanged,
  workflowsDialog, workflowEditor, workflowFieldHtml, projectDialog, deleteWarningHtml, snippetDialog,
};
