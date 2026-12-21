// @ts-check
// The board (TKT-133): projects list, columns and cards, the crew bar and hover portrait, the epic strip, the
// Backlog order, the Released column and the release dialog. Moved verbatim from app.js.
import { state } from './state.js';

import { KEYS, backlogSort, compactSetting, prefGet, prefSet, showArchivedSetting, showEpicsSetting } from './settings.js';
import { $, DRAWER, FINE, PHONE, alertErr, drawer, esc, firstStatus, isActive, isFinished, plural, shortDate, statusColor,
  wfStatuses } from './util.js';
import { personIn, personOf } from './people.js';
import { avatarHtml, buildAvatars, faceCardHtml, nowOn } from './faces.js';
import { ageLevel, cardHtml, titleId, typeIcon } from './cards.js';
import { ApiFailure, api, listProjects, loadBoardView, newIdempotencyKey } from './api.js';
import { can, signedIn, userButtonHtml, webActor, wireUserButton } from './session.js';
import { closeFeed, loadUnread, openFeed, showBadge } from './feed.js';

import { closePicker, filterCount, labelButtonText, openPicker, placeFilters, placePicker, visible } from './filters.js';
import { projectDialog } from './workflows.js';
import { ticketDialog } from './ticket-dialog.js';
import { dropCard } from './dragdrop.js';
import { boardGuide, emptyGuide } from './onboarding.js';







/** @typedef {import('../../types/api').Ticket} Ticket @typedef {import('../../types/api').BoardView} Board */
/** @typedef {import('../../types/ui').EpicSummary} EpicSummary */
// renderBoard and the release helpers run only with a board loaded; they read state.boardData as a Board.

// Crew bar: the project's named agents (from its agent files) plus anyone else on the board with a personal name.
/** @param {Ticket[]} all */
function crewList(all) {
  const names = Object.keys(state.PEOPLE);
  for (const a of new Set(all.map(t => t.assignee || '').filter(Boolean))) if (!names.includes(a) && personOf(a).display) names.push(a);
  return names;
}
/** @param {string} name */
function mateHtml(name) {
  const p = personOf(name), now = nowOn(name), on = state.filter.assignee === name, display = p.display || name;
  const sub = now ? `on <em>${esc(now.key)}</em>` : esc(personIn(state.PEOPLE, name)?.alias || p.role[2] || '');
  const tip = `${display}${now ? ` is on ${now.key}: ${now.title}` : ''}. ${on ? 'Showing only their tickets; click to show everyone' : 'Click to show only their tickets'}`;
  return `<button type="button" class="mate${now ? ' live' : ''}${on ? ' on' : ''}" data-crew="${esc(name)}" aria-pressed="${on}" title="${esc(tip)}">
    <span class="pf${now ? ' live' : ''}">${avatarHtml(name, 32, false)}</span><span class="who"><b>${esc(display)}</b><span>${sub}</span></span></button>`;
}
function hideFaceCard() { clearTimeout(state.faceCardTimer); state.faceCardFor = null; const c = document.getElementById('faceCard'); if (c) c.hidden = true; }
/** @param {HTMLElement} el a face (svg.face[data-face]) */
function showFaceCard(el) {
  const c = /** @type {HTMLElement} */ (document.getElementById('faceCard')), name = /** @type {string} */ (el.dataset.face), host = el.closest('dialog') || document.body;
  if (c.parentNode !== host) host.appendChild(c);  // a modal dialog sits in the top layer: the card must live inside it
  c.innerHTML = faceCardHtml(name); c.hidden = false;
  const r = el.getBoundingClientRect(), w = c.offsetWidth, h = c.offsetHeight;
  const left = Math.max(8, Math.min(innerWidth - w - 8, r.left + r.width / 2 - w / 2));
  const top = r.bottom + 8 + h > innerHeight - 8 ? r.top - h - 8 : r.bottom + 8;
  c.style.left = left + 'px'; c.style.top = Math.max(8, top) + 'px';
}
// any: the target can be a node without closest() (the document itself), which the first line checks for
document.addEventListener('mouseover', (/** @type {any} */ e) => {
  if (!FINE.matches) return;
  const el = e.target.closest && e.target.closest('svg.face[data-face]');
  if (el && el.closest('#faceCard')) return;
  if (!el) { if (state.faceCardFor) hideFaceCard(); return; }
  if (state.faceCardFor === el) return;
  hideFaceCard(); state.faceCardFor = el;
  state.faceCardTimer = setTimeout(() => { if (state.faceCardFor === el && el.isConnected) showFaceCard(el); }, 250);
});
document.addEventListener('mousedown', hideFaceCard, true);
document.addEventListener('scroll', hideFaceCard, true);
document.addEventListener('dragstart', hideFaceCard, true);
// Collapsed columns, per project, remembered in this browser.
function collapsedSet() {
  if (PHONE.matches) return new Set();  // phones show one column at a time; nothing to collapse
  try { const v = prefGet(KEYS.collapsed(state.current)); if (v) return new Set(JSON.parse(v)); } catch (e) {}
  return new Set();  // nothing collapsed by default: Released is grouped by release and Done is drained by releasing (TKT-18)
}
/** @param {string} status */
function toggleCollapsed(status) {
  const set = collapsedSet();
  set.has(status) ? set.delete(status) : set.add(status);
  prefSet(KEYS.collapsed(state.current), JSON.stringify([...set]));
  renderBoard();
}
// The sidebar lists active projects; with "Show archived" on (TKT-161) archived ones join it, marked as such.
/** @param {import('../../types/api').Project[]} projects @param {string | null} current */
function projectButtonsHtml(projects, current) {
  return projects.map(p => `
    <button type="button" class="proj ${current === p.key ? 'active' : ''}${p.archived ? ' archived' : ''}" data-key="${esc(p.key)}" title="${esc(p.name)} · ${plural(p.total, 'ticket')}${p.archived ? ' · archived' : ''}"${current === p.key ? ' aria-current="page"' : ''}>
      <span class="k">${esc(p.key)}</span><span class="n">${esc(p.name)}${p.archived ? ' <span class="arch-tag">archived</span>' : ''}</span><span class="c">${p.total}</span>
    </button>`).join('');
}
async function loadProjects() {
  const withArchived = showArchivedSetting();
  state.projects = await listProjects(withArchived);
  state.PEOPLE_ANY = Object.assign({}, ...state.projects.map(p => p.people || {}));
  $('#projects').innerHTML = projectButtonsHtml(state.projects, state.current);
  document.querySelectorAll('.proj').forEach(el => el.onclick = () => { drawer(false); openProject(/** @type {string} */ (el.dataset.key)); });
  const toggle = $('#archivedBtn');
  if (toggle) {
    toggle.setAttribute('aria-pressed', String(withArchived));
    toggle.title = withArchived ? 'Hide archived projects' : 'Show archived projects';
  }
}
// An archived project's board is read-only (TKT-161): a banner with Unarchive, and no create, move or release.
const isArchivedBoard = () => !!state.boardData?.project?.archived;
// Unarchiving is a change to the project: a viewer sees the banner without the button (TKT-245).
/** @param {{ archived?: boolean }} p */
function archivedBannerHtml(p) {
  return p.archived ? `<div class="archived-banner" role="status"><span><b>Archived</b> · read-only. Its tickets and key are kept.</span>
    ${can('write') ? '<button type="button" id="unarchiveBtn">Unarchive</button>' : ''}</div>` : '';
}
/** Archive or unarchive a project (updateProject, TKT-161), then refresh the sidebar and the board.
 * @param {string} key @param {boolean} archived */
async function setArchived(key, archived) {
  await api('PATCH', `/projects/${encodeURIComponent(key)}`, { archived, actor: webActor() });
  await loadProjects(); await loadBoard();
}
/** @param {string} key */
function openProject(key) {
  closeFeed();  // "seen" is per project: settle the old project's first
  state.current = key;
  location.hash = key;
  state.freshKeys = new Set(); state.unseenCount = 0;
  loadProjects();
  loadBoard();
  loadUnread();
}
async function loadBoard() {
  if (!state.current) return renderEmpty();
  let data;
  try { data = await loadBoardView(state.current); }
  catch (e) {
    // Only a project that is gone (404) is closed. Anything else (offline, 503 while the server is busy, 410 on a
    // cursor after a restore) keeps the board as it is: the next 5 s refresh tries again, the banner says why.
    if (boardGone(e)) { state.current = null; location.hash = ''; return renderEmpty(); }
    return;
  }
  // The 5s refresh re-renders only when something changed, so scrolling isn't disturbed.
  const json = JSON.stringify(data);
  if (json === state.boardJson && $('#board')) return;
  state.boardJson = json; state.boardData = data;
  renderBoard();
}
/** Does this failed board load mean the project no longer exists? @param {unknown} e */
function boardGone(e) { return e instanceof ApiFailure && e.status === 404; }
function renderEmpty() {
  state.boardJson = '';
  const mayCreate = can('write');  // a viewer can't make a project: no guide with its form, no button (TKT-245)
  if (mayCreate && emptyGuide()) return;  // no project yet: the first-run guide (TKT-72)
  $('#main').innerHTML = emptyHtml(state.projects, mayCreate, signedIn());
  document.querySelectorAll('.empty [data-key]').forEach(b => b.onclick = () => openProject(/** @type {string} */ (b.dataset.key)));
  if ($('#emptyNewProject')) $('#emptyNewProject').onclick = () => projectDialog();  // never an inline handler attribute: the CSP blocks those (TKT-56)
  if ($('#emptyMenuBtn')) $('#emptyMenuBtn').onclick = () => drawer(true);
}
/** The page with no board open: the projects to pick from, or that there are none. `mayCreate` adds the New
 * project button; without it (a viewer) the page says who can make one. `withMenu` (someone is signed in) adds the
 * menu button phones need to reach the sidebar, where the account and Sign out are.
 * @param {{ key: string, name: string }[]} projects @param {boolean} mayCreate @param {boolean} [withMenu] */
function emptyHtml(projects, mayCreate, withMenu = false) {
  return `<div class="empty">${withMenu ? '<button class="ghost menu-btn" id="emptyMenuBtn" title="Projects and account" aria-label="Projects and account">☰</button>' : ''}<h2>${projects.length ? 'Pick a project' : 'No projects yet'}</h2>
    ${projects.length ? `<p>${projects.map(p => `<button data-key="${esc(p.key)}" style="margin:4px">${esc(p.name)} <span class="chip">${esc(p.key)}</span></button>`).join('')}</p>`
      : `<p>${mayCreate ? 'Create your first project to get a board.' : 'Nothing to show yet. A member or an admin creates the first project.'}</p>`}
    ${mayCreate ? '<button class="primary" id="emptyNewProject">+ New project</button>' : ''}</div>`;
}
// Epics (TKT-23): an epic's status is really the sum of its children, so epic cards are hidden
// from the columns by default and summarised in a strip of progress chips instead.
/** @param {Ticket[]} all @returns {Map<string, EpicSummary>} */
function buildEpicIndex(all) {
  const idx = /** @type {Map<string, EpicSummary>} */ (new Map());
  for (const t of all) if (t.type === 'epic') idx.set(t.key, { key: t.key, id: titleId(t.title)?.id, title: t.title, status: t.status, done: 0, total: 0, active: 0 });
  for (const t of all) {
    const e = t.parent && idx.get(t.parent);
    if (e) { e.total++; if (isFinished(t.status)) e.done++; if (isActive(t.status)) e.active++; }
  }
  return idx;
}
// Strip label (TKT-30): the ID plus the name, "E0 Foundations", the name cut at ~18 characters.
/** @param {{ title: string }} e */
function epicParts(e) {
  const tid = titleId(e.title), name = (tid ? e.title.slice(tid.len) : e.title).replace(/^[\s:–—-]+/, '').trim();
  return { code: tid ? tid.id : '', name: name.length > 18 ? name.slice(0, 17).trimEnd() + '…' : name };
}
/** @param {{ title: string }} e */
function epicName(e) { const { code, name } = epicParts(e); return code ? (name ? `${code} ${name}` : code) : name; }
/** @param {EpicSummary} e */
const epicFinished = e => isFinished(e.status) || (e.total > 0 && e.done === e.total);
function epicsHtml() {
  if (!state.epicIndex.size) return '';
  const plan = [...state.epicIndex.values()].sort((a, b) => +a.key.split('-')[1] - +b.key.split('-')[1]);
  // in-flight epics first, then the rest in plan order; finished ones fold into one "Done" chip
  const fin = plan.filter(e => epicFinished(e) && e.key !== state.filter.epic), open = plan.filter(e => !fin.includes(e));
  const order = [...open.filter(e => e.active), ...open.filter(e => !e.active), ...(state.epicsShowDone ? fin : [])];
  const chip = (/** @type {EpicSummary} */ e) => {
    const pct = e.total ? Math.round(e.done / e.total * 100) : 0;
    return `<button class="epic-chip${state.filter.epic === e.key ? ' active' : ''}${epicFinished(e) ? ' fin' : ''}${e.active ? ' live' : ''}" data-epic="${esc(e.key)}"
      title="${esc(e.key)} ${esc(e.title)}: ${e.done}/${e.total} done${e.active ? `, ${e.active} in flight` : ''}${state.filter.epic === e.key ? ' (tap to clear)' : ''}"><span class="eid">${(({ code, name }) => (code ? `<span class="ecode">${esc(code)}</span>` : '') + esc(name))(epicParts(e))}</span>
      <span class="ebar"><i style="width:${pct}%"></i></span><span class="en">${e.done}/${e.total}</span></button>`;
  };
  const doneChip = fin.length ? `<button class="epic-chip fin done-fold" id="epicsDone" aria-expanded="${state.epicsShowDone}" title="${state.epicsShowDone ? 'Hide' : 'Show'} finished epics">${state.epicsShowDone ? 'Hide done' : `Done (${fin.length})`}</button>` : '';
  return `<div class="epics-wrap"><button class="epics-nav prev" aria-label="Scroll epics left" hidden>‹</button><div class="epics"><span class="epics-label">Epics</span>${order.map(chip).join('')}${doneChip}<label class="epics-toggle"><input type="checkbox" id="showEpics" ${showEpicsSetting() ? 'checked' : ''}> show epic cards</label></div><button class="epics-nav next" aria-label="Scroll epics right" hidden>›</button></div>`;
}
// Overflowing strip: fade the cut edge and offer ‹ › (desktop); nothing is hidden silently.
function wireEpicStrip() {
  const strip = document.querySelector('.epics'), wrap = /** @type {HTMLElement} */ (strip?.parentElement);
  if (!strip) return;
  // epicsHtml() makes the wrapper and both buttons with the strip
  const prev = /** @type {HTMLElement} */ (wrap.querySelector('.prev')), next = /** @type {HTMLElement} */ (wrap.querySelector('.next'));
  const update = () => {
    const l = strip.scrollLeft > 2, r = strip.scrollLeft + strip.clientWidth < strip.scrollWidth - 2;
    wrap.classList.toggle('fade-l', l); wrap.classList.toggle('fade-r', r);
    prev.hidden = !l || !FINE.matches; next.hidden = !r || !FINE.matches;
  };
  prev.onclick = () => strip.scrollBy({ left: -strip.clientWidth * .7, behavior: 'smooth' });
  next.onclick = () => strip.scrollBy({ left: strip.clientWidth * .7, behavior: 'smooth' });
  strip.onscroll = update;
  update();
  const d = document.getElementById('epicsDone');
  if (d) d.onclick = () => { state.epicsShowDone = !state.epicsShowDone; renderBoard(); };
}
/** How many tickets carry each label. No prototype: a label can be "constructor" or "__proto__" (TKT-247).
 * @param {Pick<Ticket, 'labels'>[]} tickets @returns {Record<string, number>} */
function countLabels(tickets) {
  const counts = /** @type {Record<string, number>} */ (Object.create(null));
  tickets.forEach(t => t.labels.forEach(l => counts[l] = (counts[l] || 0) + 1));
  return counts;
}
/** The status distribution bar: one segment per status that holds tickets. A status label is a workflow author's
 * text, so it is escaped (TKT-247). @param {{ id: string, label: string }[]} statuses @param {Record<string, number>} counts */
function progressHtml(statuses, counts) {
  return statuses.filter(s => Object.hasOwn(counts, s.id) && counts[s.id]).map(s => `<div style="flex:${counts[s.id]};background:${esc(statusColor(s.id))}${s.id === firstStatus() ? ';opacity:.4' : ''}" title="${esc(s.label)}: ${counts[s.id]}"></div>`).join('');
}
/** The board header's eyebrow and title. Each carries the ticket count: CSS shows the eyebrow's `.tc` on phones and
 * the title's `.tcount` on wider screens, so both must read the same (TKT-272).
 * @param {Pick<import('../../types/api').Project, 'key' | 'name' | 'description' | 'total'>} p @param {boolean} descExpanded */
function titleHtml(p, descExpanded) {
  const n = plural(p.total, 'ticket');
  return `<div class="eyebrow"><span class="crumb">Projects <span class="sep">/</span></span> <b>${esc(p.key)}</b><span class="tc">· ${n}</span>${p.description ? ` <span class="sep d">·</span> <span class="desc${descExpanded ? ' expanded' : ''}" id="pdesc" title="${descExpanded ? '' : 'Show all'}">${esc(p.description)}</span>` : ''}</div>
        <h2 id="projTitle">${esc(p.name)}<i class="tcount">${n}</i></h2>`;
}
function renderBoard() {
  const p = /** @type {Board} */ (state.boardData).project;
  const assignees = [...new Set(/** @type {Board} */ (state.boardData).columns.flatMap(c => c.tickets.map(t => t.assignee || '')).filter(Boolean))].sort();
  state.PEOPLE = p.people || {};
  hideFaceCard();  // its face may be about to disappear
  state.avatarIndex = buildAvatars(assignees);
  const total = p.total || 1;
  const all = /** @type {Board} */ (state.boardData).columns.flatMap(c => c.tickets);
  const labelCounts = countLabels(all);
  const labels = Object.keys(labelCounts).sort((a, b) => labelCounts[b] - labelCounts[a] || a.localeCompare(b));
  state.boardLabels = labels.map(l => ({ label: l, count: labelCounts[l] }));
  state.boardBlocked = all.filter(t => t.blocked).length;
  state.boardStuck = all.filter(t => ageLevel(t)).length;
  state.filter.labels = state.filter.labels.filter(l => labels.some(x => x.toLowerCase() === l.toLowerCase()));
  state.epicIndex = buildEpicIndex(all);
  if (state.filter.epic && !state.epicIndex.has(state.filter.epic)) state.filter.epic = '';
  const shown = all.filter(visible).length;
  const filtering = state.filter.q || state.filter.type || state.filter.assignee || state.filter.labels.length || state.filter.blocked || state.filter.stuck || state.filter.epic;
  const collapsed = collapsedSet();
  // Keep scroll positions across re-renders of the same project.
  const prev = $('#board');
  const keep = prev && prev.dataset.project === p.key
    ? { left: prev.scrollLeft, tops: Object.fromEntries([...prev.querySelectorAll('.cards')].map(c => [c.dataset.status, c.scrollTop])) } : null;
  const crew = crewList(all), fnames = [...assignees], crewLeft = document.querySelector('.crew')?.scrollLeft || 0;
  if (state.filter.assignee && !fnames.includes(state.filter.assignee)) fnames.push(state.filter.assignee);  // a crew member with nothing on the board
  const ticketCount = all.filter(t => t.type !== 'epic' || showEpicsSetting()).length;
  const ro = !!p.archived || !can('write');  // read-only: an archived project (TKT-161), or a viewer (TKT-245)
  $('#main').innerHTML = `
    <header><div class="toolbar">
      <button class="ghost menu-btn" id="menuBtn" title="Projects" aria-label="Projects">☰</button>
      <div class="ttl">
        ${titleHtml(p, state.descExpanded)}
      </div>
      <span class="spacer"></span>
      <input id="search" type="search" placeholder="Search tickets or @name…" aria-label="Search tickets" value="${esc(state.filter.q)}">
      <button id="activityBtn" class="act-btn" title="Activity" aria-label="Activity"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg><span class="lbl">Activity</span><span class="badge" id="actBadge"></span></button>
      <button id="compactBtn" class="ghost act-btn${compactSetting() ? ' on' : ''}" title="${compactSetting() ? 'Comfortable cards' : 'Compact cards'}" aria-label="Compact cards" aria-pressed="${compactSetting()}"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">${compactSetting() ? '<path d="M4 5h16M4 10h16M4 15h16M4 20h16"/>' : '<rect x="4" y="4" width="16" height="7" rx="1.5"/><rect x="4" y="14" width="16" height="7" rx="1.5"/>'}</svg></button>
      <button id="editProject" class="ghost act-btn" title="Project settings" aria-label="Project settings"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/></svg></button>
      ${ro ? '' : '<button class="primary" id="newTicket" title="Create ticket"><span class="plus" aria-hidden="true">+</span><span class="lbl"> Create</span></button>'}
      ${userButtonHtml()}
      </div>
    </header>
    ${archivedBannerHtml(p)}
    <div id="guideSlot"></div>
    <div class="crewbar">
      ${crew.length ? `<span class="crew-lbl">Crew</span><div class="crew" role="group" aria-label="Crew: show one person's tickets">${crew.map(mateHtml).join('')}</div>` : ''}
      <div class="filters-wrap">
      ${filtering ? `<span class="shown">${shown} of ${ticketCount} shown · <a href="#" id="clearf">clear</a></span>` : ''}
      <button id="filtersBtn" class="filter-btn${filterCount() ? ' on' : ''}" aria-haspopup="true">Filters${filterCount() ? ` (${filterCount()})` : ''} ▾</button>
      <div class="filters${state.filtersOpen ? ' open' : ''}">
      <select id="ftype" class="${state.filter.type ? 'on' : ''}" aria-label="Type"><option value="">All types</option>${state.META.types.map(t => `<option ${state.filter.type === t ? 'selected' : ''}>${t}</option>`).join('')}</select>
      <select id="fassignee" class="${state.filter.assignee ? 'on' : ''}" aria-label="Assignee"><option value="">Anyone</option>${fnames.map(a => `<option value="${esc(a)}" ${state.filter.assignee === a ? 'selected' : ''}>${esc(personIn(state.PEOPLE, a)?.name || state.avatarIndex.get(a)?.label || a)} · ${esc(a)}</option>`).join('')}</select>
      <button id="flabel" class="filter-btn${state.filter.labels.length || state.filter.blocked || state.filter.stuck ? ' on' : ''}" aria-haspopup="true">${labelButtonText()} ▾</button>
      </div></div>
    </div>
    ${epicsHtml()}
    <div class="progress" title="Status distribution">${progressHtml(wfStatuses(), p.counts)}</div>
    <nav class="tabs">${/** @type {Board} */ (state.boardData).columns.map(col => `<button data-tab="${col.status}"><span class="dot" style="background:${statusColor(col.status)}"></span>${esc(col.label)}<span class="n">${col.tickets.filter(visible).length}</span></button>`).join('')}</nav>
    <div id="board" class="${compactSetting() ? 'compact' : ''}" data-project="${esc(p.key)}">${/** @type {Board} */ (state.boardData).columns.map(col => {
      const ts = col.tickets.filter(visible);
      const c = collapsed.has(col.status);
      const releaseBtn = !ro && col.kind === 'ready' && col.tickets.length ? '<button class="mini primary" id="releaseBtn" title="Ship these tickets as one release">Release…</button>' : '';
      const body = c ? '' : col.kind === 'released' ? releasedHtml(ts) : col.status === firstStatus() ? backlogHtml(ts) : ts.map(cardHtml).join('');
      const sortSel = col.status === firstStatus() && !c ? `<select id="bsort" class="col-sort" title="Sort ${esc(col.label)}" aria-label="Sort ${esc(col.label)}">${BACKLOG_SORTS.map(([v, l]) => `<option value="${v}" ${backlogSort() === v ? 'selected' : ''}>${l}</option>`).join('')}</select>` : '';
      const colTotal = col.tickets.filter(t => t.type !== 'epic' || showEpicsSetting()).length;
      return `<div class="column ${c ? 'collapsed' : ''}" data-status="${col.status}">
        <h3 data-toggle="${col.status}" title="${c ? 'Expand' : 'Collapse'} column"><span class="ch-l"><span class="dot" style="background:${statusColor(col.status)}"></span>${esc(col.label)}</span><span class="h-right">${sortSel}${releaseBtn}<span class="cnt">${filtering ? `${ts.length}<small>/${colTotal}</small>` : ts.length}</span></span></h3>
        <div class="cards" data-status="${col.status}" ${c ? 'data-collapsed="1"' : ''}>${body}</div>
        ${col.status === firstStatus() && !c && !ro ? `<button class="ghost add-inline" data-new="${col.status}">+ Create ticket</button>` : ''}
      </div>`;
    }).join('')}</div>`;
  $('#search').oninput = (/** @type {Event & { target: HTMLInputElement }} */ e) => { state.filter.q = e.target.value; rerenderKeepFocus(); };
  $('#ftype').onchange = (/** @type {Event & { target: HTMLInputElement }} */ e) => { state.filter.type = e.target.value; renderBoard(); };
  $('#fassignee').onchange = (/** @type {Event & { target: HTMLInputElement }} */ e) => { state.filter.assignee = e.target.value; renderBoard(); };
  $('#flabel').onclick = (/** @type {Event} */ e) => { e.stopPropagation(); $('#picker').hidden ? openPicker() : closePicker(); };
  if (!$('#picker').hidden) placePicker();
  if ($('#clearf')) $('#clearf').onclick = (/** @type {Event} */ e) => { e.preventDefault(); state.filter = { q: '', type: '', assignee: '', labels: [], blocked: false, stuck: false, epic: '' }; renderBoard(); };
  $('#menuBtn').onclick = () => drawer(true);
  const crewEl = document.querySelector('.crew');
  if (crewEl) {
    crewEl.scrollLeft = crewLeft;  // an overflowing crew fades at the cut edge and scrolls (wheel or swipe); nobody is cut silently
    crewEl.onscroll = crewFade; crewFade();
    crewEl.onwheel = e => { if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && crewEl.scrollWidth > crewEl.clientWidth) { e.preventDefault(); crewEl.scrollLeft += e.deltaY; } };
  }
  document.querySelectorAll('[data-crew]').forEach(b => b.onclick = () => { state.filter.assignee = state.filter.assignee === b.dataset.crew ? '' : /** @type {string} */ (b.dataset.crew); renderBoard(); });
  $('#activityBtn').onclick = () => openFeed();
  wireUserButton($('#userBtnTop'));  // the signed-in user's menu (TKT-245); absent without accounts
  markClippedMeta();
  wireEpicStrip();
  wireBacklog();
  $('#compactBtn').onclick = () => { prefSet(KEYS.compact(state.current), compactSetting() ? '0' : '1'); renderBoard(); };
  $('#filtersBtn').onclick = (/** @type {Event} */ e) => { e.stopPropagation(); state.filtersOpen = !state.filtersOpen; $('.filters').classList.toggle('open', state.filtersOpen); placeFilters(); };
  if ($('#pdesc')) $('#pdesc').onclick = () => { state.descExpanded = !state.descExpanded; $('#pdesc').classList.toggle('expanded', state.descExpanded); };
  placeFilters();
  document.querySelectorAll('[data-epic]').forEach(b => b.onclick = () => { state.filter.epic = state.filter.epic === b.dataset.epic ? '' : /** @type {string} */ (b.dataset.epic); renderBoard(); });
  if ($('#showEpics')) $('#showEpics').onchange = (/** @type {Event & { target: HTMLInputElement }} */ e) => { prefSet(KEYS.showEpics(state.current), e.target.checked ? '1' : '0'); renderBoard(); };
  showBadge();
  boardGuide();  // a first project's board: the rest of the first-run guide (TKT-72)
  if ($('#releaseBtn')) $('#releaseBtn').onclick = (/** @type {Event} */ e) => { e.stopPropagation(); releaseDialog(); };
  document.querySelectorAll('[data-rel]').forEach(h => h.onclick = () => toggleRelease(/** @type {string} */ (h.dataset.rel)));
  $('#projTitle').onclick = () => { if (DRAWER.matches) drawer(true); };
  const board = $('#board'), tabs = [...document.querySelectorAll('[data-tab]')];
  const syncTab = () => {
    const cols = [...board.children];
    const i = cols.reduce((best, c, j) => Math.abs(c.offsetLeft - board.offsetLeft - board.scrollLeft) < Math.abs(cols[best].offsetLeft - board.offsetLeft - board.scrollLeft) ? j : best, 0);
    tabs.forEach((t, j) => t.classList.toggle('active', j === i));
    const nav = /** @type {HTMLElement} */ (tabs[i].parentElement);  // keep the active tab visible in the tab strip
    if (nav.scrollWidth > nav.clientWidth) nav.scrollTo({ left: tabs[i].offsetLeft - nav.offsetLeft - 12, behavior: 'smooth' });
  };
  tabs.forEach(t => t.onclick = () => board.querySelector(`.column[data-status="${t.dataset.tab}"]`).scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'start' }));
  board.onscroll = () => { clearTimeout(board._t); board._t = setTimeout(syncTab, 60); };
  if (keep) { board.scrollLeft = keep.left; board.querySelectorAll('.cards').forEach((/** @type {HTMLElement} */ c) => c.scrollTop = keep.tops[/** @type {string} */ (c.dataset.status)] || 0); }
  syncTab();
  document.querySelectorAll('[data-toggle]').forEach(h => h.onclick = () => { if (!PHONE.matches) toggleCollapsed(/** @type {string} */ (h.dataset.toggle)); });
  document.querySelectorAll('.cards[data-collapsed]').forEach(z => z.onclick = () => toggleCollapsed(/** @type {string} */ (z.dataset.status)));
  if ($('#newTicket')) $('#newTicket').onclick = () => ticketDialog(null, firstStatus());
  if ($('#unarchiveBtn')) $('#unarchiveBtn').onclick = () => setArchived(p.key, false).catch(alertErr);
  $('#editProject').onclick = () => projectDialog(p);
  document.querySelectorAll('[data-new]').forEach(b => b.onclick = () => ticketDialog(null, b.dataset.new));
  document.querySelectorAll('.card').forEach(el => {
    el.onclick = () => { if (Date.now() > state.suppressClickUntil) ticketDialog(el.dataset.key); };
    if (ro) { el.draggable = false; return; }  // archived: nothing moves
    // a drag event always carries its dataTransfer; every card has its key
    el.ondragstart = e => { state.dragging = true; el.classList.add('dragging'); /** @type {DataTransfer} */ (e.dataTransfer).setData('text/plain', /** @type {string} */ (el.dataset.key)); };
    el.ondragend = () => { state.dragging = false; el.classList.remove('dragging'); };
  });
  if (!ro) document.querySelectorAll('.cards').forEach(zone => {
    zone.ondragover = e => { e.preventDefault(); zone.classList.add('over'); };
    zone.ondragleave = () => zone.classList.remove('over');
    zone.ondrop = e => { e.preventDefault(); zone.classList.remove('over'); dropCard(/** @type {DataTransfer} */ (e.dataTransfer).getData('text/plain'), zone, e.clientY); };
  });
}
function rerenderKeepFocus() {
  const pos = $('#search').selectionStart;
  renderBoard();
  const s = $('#search'); s.focus(); s.setSelectionRange(pos, pos);
}
// Released column grouped by release, newest first (TKT-18). The newest group starts open;
// open/closed is remembered per project in this browser.
function openReleases() {
  try { const v = prefGet(KEYS.relopen(state.current)); if (v) return new Set(JSON.parse(v)); } catch (e) {}
  return new Set(/** @type {Board} */ (state.boardData).releases?.length ? [/** @type {Board} */ (state.boardData).releases[0].name] : ['']);
}
/** @param {string} name */
function toggleRelease(name) {
  const set = openReleases();
  set.has(name) ? set.delete(name) : set.add(name);
  prefSet(KEYS.relopen(state.current), JSON.stringify([...set]));
  renderBoard();
}
/** @param {Ticket[]} tickets */
function releasedHtml(tickets) {
  const open = openReleases(), groups = /** @type {{ name: string, label?: string, at?: string, tickets: Ticket[] }[]} */ ([]);
  for (const r of /** @type {Board} */ (state.boardData).releases || []) groups.push({ name: r.name, at: r.created_at, tickets: tickets.filter(t => t.release === r.name) });
  const known = new Set(groups.map(g => g.name));
  groups.push({ name: '', label: groups.length ? 'Earlier (no release)' : 'No release', tickets: tickets.filter(t => !t.release || !known.has(t.release)) });
  return groups.filter(g => g.tickets.length).map(g => {
    const isOpen = open.has(g.name) || !!state.filter.q;  // searching opens every group
    return `<div class="rel-head" data-rel="${esc(g.name)}" title="${isOpen ? 'Hide' : 'Show'} tickets"><span><span class="caret">${isOpen ? '▾' : '▸'}</span>${esc(g.label || g.name)}</span>
      <span class="meta">${g.tickets.length}${g.at ? ' · ' + shortDate(g.at) : ''}</span></div>${isOpen ? g.tickets.map(cardHtml).join('') : ''}`;
  }).join('');
}
function releaseDialog() {
  // The Release button is on the ready column, and the server allows a ready status only together with a released one.
  const dlg = $('#dlg'), doneCol = /** @type {import('../../types/api').BoardColumn} */ (/** @type {Board} */ (state.boardData).columns.find(c => c.kind === 'ready')), done = doneCol.tickets, shipCol = /** @type {import('../../types/api').BoardColumn} */ (/** @type {Board} */ (state.boardData).columns.find(c => c.kind === 'released'));
  const names = new Set((/** @type {Board} */ (state.boardData).releases || []).map(r => r.name));
  const d = new Date(), base = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  let def = base, n = 1;
  while (names.has(def)) def = `${base}.${++n}`;
  const idem = newIdempotencyKey();  // one per dialog: a double submit releases once
  dlg.className = '';
  dlg.innerHTML = `
    <form id="rform" style="max-width:560px">
      <div class="dlg-head"><strong>Release ${esc(state.current)}</strong><span class="spacer"></span><button type="button" class="ghost" id="close">✕</button></div>
      <div class="dlg-body">
        <label>Release name</label><input name="name" required maxlength="60" value="${esc(def)}" placeholder="e.g. v0.2 or ${esc(base)}">
        <label>Tickets moving from ${esc(doneCol.label)} to ${esc(shipCol.label)} (<span id="rcount">${done.length}</span>) · <a href="#" id="rall">none</a></label>
        <ul class="rel-list">${done.map(t => `<li><label><input type="checkbox" name="k" value="${esc(t.key)}" checked>
          ${typeIcon(t.type)}<b>${esc(t.key)}</b> ${esc(t.title)}</label></li>`).join('')}</ul>
        <label>Release note (optional, added as a comment on each ticket)</label><textarea name="comment" rows="2" style="min-height:50px"></textarea>
        <div class="err" id="rerr"></div>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Cancel</button><button class="primary" type="submit" id="rgo">Release ${done.length}</button></div>
    </form>`;
  const close = () => dlg.close();
  $('#close', dlg).onclick = close; $('#cancel', dlg).onclick = close;
  const sync = () => { const k = dlg.querySelectorAll('[name=k]:checked').length; $('#rcount', dlg).textContent = k; $('#rgo', dlg).textContent = `Release ${k}`; $('#rgo', dlg).disabled = !k; };
  dlg.querySelectorAll('[name=k]').forEach((/** @type {HTMLInputElement} */ c) => c.onchange = () => { sync(); $('#rall', dlg).textContent = dlg.querySelector('[name=k]:checked') ? 'none' : 'all'; });
  $('#rall', dlg).onclick = (/** @type {Event & { target: HTMLElement }} */ e) => {
    e.preventDefault();
    const on = e.target.textContent === 'all';
    dlg.querySelectorAll('[name=k]').forEach((/** @type {HTMLInputElement} */ c) => c.checked = on);
    e.target.textContent = on ? 'none' : 'all'; sync();
  };
  $('#rform', dlg).onsubmit = async (/** @type {Event & { target: HTMLFormElement }} */ e) => {
    e.preventDefault();
    const f = /** @type {any} */ (new FormData(e.target)), keys = f.getAll('k');  // any: get() is string | File; these are text
    try {
      /** @type {import('../../types/api').ReleaseResult} */
      const r = await api('POST', `/projects/${encodeURIComponent(/** @type {string} */ (state.current))}/releases`, { name: f.get('name').trim(), tickets: keys, comment: f.get('comment').trim() || undefined, actor: webActor() }, { idempotencyKey: idem });
      try { const set = openReleases(); set.add(r.name); prefSet(KEYS.relopen(state.current), JSON.stringify([...set])); } catch (err) {}
      close(); await loadBoard(); loadProjects();
    } catch (err) { $('#rerr', dlg).textContent = /** @type {Error} */ (err).message; }
  };
  dlg.showModal();
}
function crewFade() {
  const el = document.querySelector('.crew');
  if (!el) return;
  el.classList.toggle('fade-l', el.scrollLeft > 2); el.classList.toggle('fade-r', el.scrollLeft + el.clientWidth < el.scrollWidth - 2);
}
window.addEventListener('resize', () => { clearTimeout(state.clipTimer); state.clipTimer = setTimeout(() => { markClippedMeta(); crewFade(); }, 150); });
// The web fonts arrive after the first render and are wider than the fallback: measure the chip rows again then.
document.fonts?.addEventListener?.('loadingdone', () => { markClippedMeta(); crewFade(); });
// Backlog order (TKT-32): manual, by priority, grouped by epic, or oldest first; remembered per project.
// "Later / Icebox" work (by epic name or a later/icebox/someday label) folds to the bottom.
const BACKLOG_SORTS = [['manual', 'Manual order'], ['priority', 'Priority'], ['epic', 'By epic'], ['age', 'Oldest first']];
/** @type {Record<string, number>} */
const PRIO_RANK = { highest: 0, high: 1, medium: 2, low: 3, lowest: 4 };
const LATER = /\b(later|icebox|someday)\b/i;
/** @param {Ticket} t */
function isLater(t) { const e = t.parent && state.epicIndex.get(t.parent); return LATER.test(e?.title || '') || t.labels.some(l => LATER.test(l) && l.length <= 8); }
/** @param {Ticket[]} ts */
function backlogHtml(ts) {
  const mode = backlogSort(), now = ts.filter(t => !isLater(t)), later = ts.filter(isLater);
  const byPos = (/** @type {Ticket} */ a, /** @type {Ticket} */ b) => (a.position ?? 0) - (b.position ?? 0);
  let body;
  if (mode === 'priority') body = now.slice().sort((a, b) => (PRIO_RANK[a.priority] ?? 9) - (PRIO_RANK[b.priority] ?? 9) || byPos(a, b)).map(cardHtml).join('');
  else if (mode === 'age') body = now.slice().sort((a, b) => (a.created_at || '').localeCompare(b.created_at || '') || byPos(a, b)).map(cardHtml).join('');
  else if (mode === 'epic') {
    const plan = [...state.epicIndex.values()].sort((a, b) => +a.key.split('-')[1] - +b.key.split('-')[1]);
    const groups = /** @type {[string, string, Ticket[]][]} */ ([...plan.map(e => [e.key, epicName(e), now.filter(t => t.parent === e.key)]), ['', 'No epic', now.filter(t => !t.parent || !state.epicIndex.has(t.parent))]]);
    body = groups.filter(g => g[2].length).map(([k, name, list]) => {
      const closed = state.epicGroupsClosed.has(k) && !state.filter.q;
      return `<div class="bgroup${k ? ' in-epic' : ''}"><button type="button" class="ghost bg-h" data-group="${esc(k)}" aria-expanded="${!closed}">${closed ? '▸' : '▾'} ${k ? '◆ ' : ''}${esc(name)} <span class="n">${list.length}</span></button>${closed ? '' : list.map(cardHtml).join('')}</div>`;
    }).join('');
  } else body = now.map(cardHtml).join('');
  if (later.length) {
    const open = state.laterOpen || !!state.filter.q;  // searching opens it
    body += `<div class="bgroup later"><button type="button" class="ghost bg-h" id="laterToggle" aria-expanded="${open}">${open ? '▾' : '▸'} Later / Icebox <span class="n">${later.length}</span></button>${open ? later.map(cardHtml).join('') : ''}</div>`;
  }
  return body;
}
function wireBacklog() {
  const sel = /** @type {HTMLSelectElement | null} */ (document.getElementById('bsort'));
  if (sel) { sel.onclick = e => e.stopPropagation(); sel.onchange = () => { prefSet(KEYS.bsort(state.current), sel.value); renderBoard(); }; }
  const lt = document.getElementById('laterToggle');
  if (lt) lt.onclick = () => { state.laterOpen = !state.laterOpen; renderBoard(); };
  document.querySelectorAll('.bg-h[data-group]').forEach(b => b.onclick = () => {
    const k = /** @type {string} */ (b.dataset.group); state.epicGroupsClosed.has(k) ? state.epicGroupsClosed.delete(k) : state.epicGroupsClosed.add(k); renderBoard();
  });
}
// Cards whose one-row metadata didn't fit get a "…" so nothing disappears silently (TKT-28).
/** @param {ParentNode} [root] */
function markClippedMeta(root = document) {
  const names = [...root.querySelectorAll('#board .aname')], mains = [...root.querySelectorAll('#board .meta-main')];
  const cutTags = (/** @type {HTMLElement} */ m) => {
    const kids = [...m.children];
    kids.forEach(k => k.classList.remove('cut'));
    m.classList.remove('clipped');
    const box = m.getBoundingClientRect().right, fits = !kids.length || /** @type {Element} */ (kids.at(-1)).getBoundingClientRect().right <= box + 0.5;
    const right = fits ? box : box - 14;  // when something must go, leave room for the "…"
    let cut = false;  // tags are in order of importance: from the first one that doesn't fit, drop it and the rest
    for (const k of kids) { if (!cut && k.getBoundingClientRect().right > right + 0.5) cut = true; if (cut) k.classList.add('cut'); }
    m.classList.toggle('clipped', cut);
    if (cut) m.title = 'More in the ticket'; else m.removeAttribute('title');
  };
  names.forEach(n => { n.hidden = false; });
  mains.forEach(cutTags);
  // whole name or none: a name that still doesn't fit goes (the face's portrait has it), and its card is re-laid out
  const squeezed = names.filter(n => n.scrollWidth > n.clientWidth + 1);
  squeezed.forEach(n => { n.hidden = true; });
  squeezed.forEach(n => { const m = n.closest('.meta')?.querySelector('.meta-main'); if (m) cutTags(m); });
}

export {
  crewList, mateHtml, hideFaceCard, showFaceCard, collapsedSet, toggleCollapsed, projectButtonsHtml, titleHtml,
  loadProjects, isArchivedBoard, archivedBannerHtml, setArchived, openProject, loadBoard, boardGone, renderEmpty,
  buildEpicIndex, epicParts, epicName, epicFinished, epicsHtml, wireEpicStrip, renderBoard, rerenderKeepFocus,
  openReleases, toggleRelease, releasedHtml, releaseDialog, crewFade, BACKLOG_SORTS, PRIO_RANK, LATER, isLater,
  backlogHtml, wireBacklog, markClippedMeta, emptyHtml, countLabels, progressHtml,
};
