// @ts-check
// The activity feed (TKT-24, TKT-133): the unread badge, the feed panel and how each change reads as a sentence.
// Moved verbatim from app.js.
import { state } from './state.js';
import { getSeen, setSeen } from './settings.js';
import { $, dayLabel, drawer, esc, hhmm, pq, statusLabel } from './util.js';
import { md } from './markdown.js';
import { peopleOf, personIn, shownAs } from './people.js';
import { tokenMarkHtml, whoHtml } from './faces.js';
import { typeIcon } from './cards.js';
import { actorOf, api } from './api.js';
import { isOwnActor } from './session.js';
import { ticketDialog } from './ticket-dialog.js';
/** @typedef {import('../../types/api').ActivityEntry} ActivityEntry @typedef {import('../../types/api').People} People */
/** @typedef {import('../../types/api').Event} ApiEvent @typedef {import('../../types/api').EventPage} EventPage */
/** One change as describe() reads it: an activity entry, or a ticket's history line (ticket ''). */
/** @typedef {{ ticket: string, field: string, old: string | null, new: string | null }} Change */
import { renderBoard } from './board.js';

// Activity feed (TKT-24). "Seen" is stored per project as the newest entry time the viewer has
// looked at (server time, so a phone's clock doesn't matter). Changes made from this page (actor "web" without
// accounts, the signed-in user with them: isOwnActor, TKT-245) never count as unread.
// TKT-106: the feed reads the public change feed, /api/v1/events, newest first (order=desc, paged with `before`).
// Only ticket events show, as the legacy /activity did; eventChanges splits each into one entry per field.

/** The event types the feed shows. */
const FEED_TYPES = 'ticket.created,ticket.moved,ticket.updated,comment.created';
/** Pages of events one read asks for at most (a page may be short, even empty, while has_more: E4, and each scans
 * up to 10k events): the activity panel, opened by hand, and the unread badge, polled every 5 s. A quiet project in
 * a busy instance can't make the badge walk the whole feed; it then counts what the first pages hold. */
const FEED_PAGES = 20, BADGE_PAGES = 3;

/** A value of an event's `changes` as the history text describe() reads: labels as a JSON list (as history stores
 * them), blocked_by as "A-1, A-2", nothing as null. @param {unknown} v @param {string} field @returns {string | null} */
function changeText(v, field) {
  if (Array.isArray(v)) return v.length ? (field === 'labels' ? JSON.stringify(v) : v.join(', ')) : (field === 'labels' ? '[]' : null);
  return v === undefined || v === null || v === '' ? null : String(v);
}
/** One ticket event as feed entries, newest first (a ticket.updated holds one change per field; a move by a release
 * reads as the move and the release, like the ticket's history). Other events give none. Title and type come from
 * the event's ticket summary; a backfilled event has none, and loadFeed fills them in.
 * @param {ApiEvent} ev @returns {ActivityEntry[]} */
function eventChanges(ev) {
  if (ev.subject?.type !== 'ticket') return [];
  const by = actorOf(ev.actor);
  const d = ev.data || {}, base = { ticket: /** @type {import('../../types/api').TicketKey} */ (ev.subject.key),
    title: d.ticket?.title || '', type: d.ticket?.type || '', actor: by.key, by: by.label, account: by.account, token: by.token, at: ev.occurred_at };
  /** @type {{ field: string, old: string | null, new: string | null }[]} */
  const out = [];
  if (ev.type === 'ticket.created') out.push({ field: 'created', old: null, new: d.ticket?.status || d.status || null });
  else if (ev.type === 'ticket.moved') {
    out.push({ field: 'status', old: d.from ?? null, new: d.to ?? null });
    if (d.release) out.push({ field: 'release', old: null, new: d.release });
  } else if (ev.type === 'ticket.updated') {
    for (const [field, c] of Object.entries(d.changes || {}))
      out.push(c.changed ? { field, old: null, new: '(edited)' } : { field, old: changeText(c.old, field), new: changeText(c.new, field) });
  } else if (ev.type === 'comment.created') out.push({ field: 'comment', old: null, new: d.comment?.body ?? '' });
  return out.reverse().map(c => ({ ...base, ...c }));
}
/** Feed entries, newest first: ticket events of `project` (all projects when '') by `actor` (anyone when ''), up to
 * `limit` entries from at most `pages` pages, and only those after `since` when given.
 * @param {{ project?: string | null, actor?: string, limit: number, since?: string, pages?: number }} q
 * @returns {Promise<ActivityEntry[]>} */
async function feedEntries({ project, actor, limit, since, pages = FEED_PAGES }) {
  /** @type {ActivityEntry[]} */
  const out = [];
  /** @type {string | null} */
  let before = null;
  for (let n = 0; n < pages && out.length < limit; n++) {
    /** @type {EventPage} */
    const page = await api('GET', `/events?${pq({ order: 'desc', project, actor, type: FEED_TYPES, limit: 200, before })}`);
    for (const ev of page.items) {
      if (since && ev.occurred_at <= since) return out.slice(0, limit);
      out.push(...eventChanges(ev));
    }
    if (!page.has_more) break;
    before = page.next_cursor;
  }
  return out.slice(0, limit);
}

async function loadUnread() {
  if (!state.current) return;
  const proj = state.current;
  try {
    let seen = getSeen();
    if (!seen) {  // first visit: start from now instead of flagging the whole history
      // the project's newest change, else (none in the first pages) the newest event anywhere: "now" in server time
      seen = (await feedEntries({ project: proj, limit: 1, pages: BADGE_PAGES }))[0]?.at
        || (/** @type {EventPage} */ (await api('GET', '/events?order=desc&limit=1'))).items[0]?.occurred_at || '1970-01-01T00:00:00Z';
      setSeen(seen);
    }
    const others = (await feedEntries({ project: proj, since: seen, limit: 500, pages: BADGE_PAGES })).filter(e => !isOwnActor(e.actor, e.account));
    if (proj !== state.current) return;
    state.unseenCount = others.length;
    const keys = new Set(others.map(e => e.ticket));
    const changed = keys.size !== state.freshKeys.size || [...keys].some(k => !state.freshKeys.has(k));
    state.freshKeys = keys;
    showBadge();
    if (changed && state.boardData && $('#board') && !state.dragging) renderBoard();
  } catch (e) { /* health banner reports an unreachable server */ }
}
function showBadge() {
  const b = $('#actBadge');
  if (!b) return;
  b.textContent = state.unseenCount > 99 ? '99+' : state.unseenCount;
  b.classList.toggle('show', state.unseenCount > 0);
  $('#activityBtn').title = state.unseenCount ? `Activity: ${state.unseenCount} new change${state.unseenCount > 1 ? 's' : ''} since you last looked` : 'Activity';
}
/** @param {Change} e */
function describe(e) {
  const parse = (/** @type {string | null} */ v) => { try { const a = JSON.parse(/** @type {string} */ (v));  return Array.isArray(a) ? a : []; } catch (x) { return []; } };  // null parses as null: not an array
  switch (e.field) {
    case 'created': return `Created in <b>${esc(statusLabel(e.new))}</b>`;
    case 'status': return `${esc(statusLabel(e.old))} → <b>${esc(statusLabel(e.new))}</b>`;
    case 'release': return e.new ? `Release <b>${esc(e.new)}</b>` : 'Removed from release';
    case 'comment': return `<div class="md">${md(e.new)}</div>`;
    case 'description': return 'Edited the description';
    case 'title': return `Renamed to “${esc(e.new)}”`;
    case 'labels': {
      const o = parse(e.old), n = parse(e.new);
      const add = n.filter(x => !o.includes(x)), del = o.filter(x => !n.includes(x));
      return 'Labels ' + [...add.map(x => `<span class="add">+${esc(x)}</span>`), ...del.map(x => `<span class="del">${esc(x)}</span>`)].join(' ');
    }
    case 'blocked_by': return e.new && e.new !== '(none)' ? `Blocked by <b>${esc(e.new)}</b>` : 'No longer blocked';
    case 'parent': return e.new ? `Parent → <b>${esc(e.new)}</b>` : 'Removed from parent';
    case 'assignee': { const who = personIn(peopleOf(e.ticket), e.new); return e.new ? `Assigned to <b title="${esc(e.new)}">${esc(who ? who.name : e.new)}</b>` : 'Unassigned'; }
    default: return `${esc(e.field)}: ${esc(e.old ?? '')} → <b>${esc(e.new ?? '')}</b>`;
  }
}
// Feed filter option: "Jennifer (senior-developer-a)" for a known agent, else the stored actor as is (TKT-33)
/** @param {string} actor @param {People} people */
function actorLabel(actor, people) { const a = personIn(people, actor); return a ? `${a.name} (${actor})` : actor; }
/** Each entry's title and type as the ticket has them now (an event holds them as they were, and a backfilled one
 * not at all): from the open board, else from the newest event of that ticket that has them.
 * @param {ActivityEntry[]} list newest first */
function fillTitles(list) {
  /** @type {Map<string, { title: string, type: string }>} */
  const known = new Map((state.boardData?.columns || []).flatMap(c => c.tickets).map(t => [t.key, { title: t.title, type: t.type }]));
  for (const e of list) if (e.title && !known.has(e.ticket)) known.set(e.ticket, { title: e.title, type: e.type });
  for (const e of list) { const k = known.get(e.ticket); if (k) { e.title = k.title; e.type = k.type; } }
}
/** The feed filter's options for the entries shown, sorted: [value, label]. The value is the entry's `actor`, which
 * `/events?actor=` matches (a principal, or an agent's name). An account's name (a user, a token) is listed as it
 * is; only a name from a board without accounts can be one of the projects' agents (TKT-320).
 * @param {ActivityEntry[]} list @param {People} everyone @returns {[string, string][]} */
function feedActors(list, everyone) {
  const accounts = new Set(list.filter(e => e.account).map(e => e.actor));
  return [...new Set(list.map(e => e.actor).filter(Boolean))].sort().map(a => [a, accounts.has(a) ? a : actorLabel(a, everyone)]);
}
/** The feed's markup for `list` (newest first); entries after `seen` by somebody else are unread.
 * @param {ActivityEntry[]} list @param {string} seen */
function feedHtml(list, seen) {
  // changes to one ticket by one actor within 2 minutes read as one item, even when other
  // changes landed in between (agents often touch several tickets in the same second)
  const groups = [];
  for (const e of list) {
    const t = new Date(e.at);
    const shown = shownAs({ key: e.actor || '', label: e.by || e.actor || '', account: !!e.account, token: e.token || '' }, e.field === 'comment' ? e.new : '', peopleOf(e.ticket));
    // under accounts the name is the server's text ("bob via claude"): two agents of one user are two items
    const who = shown.who, label = e.account ? shown.name : '';
    // any (twice): a Date subtracts as its time value
    const g = groups.slice(-8).reverse().find(g => g.ticket === e.ticket && g.who === who && g.label === label && g.token === (e.token || '') && /** @type {any} */ (new Date(g.items[g.items.length - 1].at)) - /** @type {any} */ (t) < 120000);
    if (g) g.items.push(e);
    else groups.push({ ticket: e.ticket, title: e.title, type: e.type, actor: e.actor, account: !!e.account, token: e.token || '', who, label, at: e.at, items: [e] });
  }
  let day = '', html = '';
  for (const g of groups) {
    const dl = dayLabel(g.at);
    if (dl !== day) { html += `<div class="feed-day">${esc(dl)}</div>`; day = dl; }
    const unread = !isOwnActor(g.actor, g.account) && g.ticket.startsWith(state.current + '-') && g.at > seen;
    html += `<div class="feed-item${unread ? ' unread' : ''}" data-open="${esc(g.ticket)}">
      <div class="top">${typeIcon(g.type)}<b>${esc(g.ticket)}</b><span class="t">${esc(g.title)}</span></div>
      <div class="who who-row">${whoHtml(g.who, peopleOf(g.ticket), 'someone', g.label)}${tokenMarkHtml(g.token)} · ${hhmm(g.at)}</div>
      ${g.items.slice().reverse().map(e => `<div class="ch">${describe(e)}</div>`).join('')}</div>`;
  }
  return html;
}
/** @param {boolean} [keepScroll] */
async function loadFeed(keepScroll) {
  const body = $('#feedBody'), scope = $('#feedScope').value, actor = $('#feedActor').value;
  const top = body.scrollTop;
  /** @type {ActivityEntry[]} */
  let list;
  try { list = await feedEntries({ project: scope === 'project' ? state.current : '', actor, limit: 300 }); }
  catch (e) { body.innerHTML = `<div class="feed-empty">${esc(/** @type {Error} */ (e).message)}</div>`; return; }
  fillTitles(list);
  const seen = getSeen() || '';
  // actor filter: keep the list of everyone seen so far
  const sel = $('#feedActor'), known = new Set([...sel.options].map(o => o.value));
  feedActors(list, Object.assign({}, ...state.projects.map(p => p.people || {}))).forEach(([a, label]) => { if (!known.has(a)) sel.add(new Option(label, a)); });
  const html = feedHtml(list, seen);
  body.innerHTML = html || '<div class="feed-empty">No activity yet.</div>';
  body.querySelectorAll('[data-open]').forEach((/** @type {HTMLElement} */ el) => el.onclick = (/** @type {Event} */ e) => { if (!/** @type {Element} */ (e.target).closest('a')) ticketDialog(/** @type {string} */ (el.dataset.open)); });
  body.querySelectorAll('.md a[data-open]').forEach((/** @type {HTMLElement} */ a) => a.onclick = (/** @type {Event} */ e) => { e.preventDefault(); e.stopPropagation(); ticketDialog(/** @type {string} */ (a.dataset.open)); });
  if (keepScroll) body.scrollTop = top;
  const newest = list.find(e => e.ticket.startsWith(state.current + '-'))?.at;
  if (newest && (!state.feedSeenOnClose || newest > state.feedSeenOnClose)) state.feedSeenOnClose = newest;
}
function openFeed() {
  drawer(false);
  state.feedSeenOnClose = null;
  document.body.classList.add('feed-open');
  $('#feedBody').scrollTop = 0;
  loadFeed();
}
function closeFeed() {
  if (!document.body.classList.contains('feed-open')) return;
  document.body.classList.remove('feed-open');
  setSeen(state.feedSeenOnClose);  // everything shown is now "seen"
  state.unseenCount = 0; state.freshKeys = new Set(); showBadge();
  if (state.boardData && $('#board')) renderBoard();
  loadUnread();
}

export {
  loadUnread, showBadge, describe, actorLabel, loadFeed, openFeed, closeFeed, FEED_TYPES, FEED_PAGES, BADGE_PAGES, changeText, eventChanges,
  feedEntries, fillTitles, feedActors, feedHtml,
};
