// @ts-check
// Board cards (TKT-131, ADR-0011): type and priority glyphs, title IDs, chips, story points, time in status and
// the comment count, rendered to HTML. Moved verbatim from app.js.
import { state } from './state.js';
import { esc, fmt, fmtAge, FINE, isActive, statusLabel } from './util.js';
import { getSeen } from './settings.js';
import { personOf } from './people.js';
import { avatarHtml } from './faces.js';
/** @typedef {import('../../types/api').Ticket} Ticket @typedef {import('../../types/ui').EpicSummary} EpicSummary */
/** The fields time-in-status reads. @typedef {{ status: string, status_since?: string }} InStatus */

// Type glyphs (Night Shift): drawn, so they read the same on every platform.
/** @type {Record<string, string>} */
const TYPE_SVG = {
  story: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 1.5h7v9L6 8.4 2.5 10.5z" fill="var(--story)"/></svg>',
  task: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><rect x="1" y="1" width="10" height="10" rx="2.6" fill="var(--task)"/><path d="M3.6 6.1l1.7 1.7 3.2-3.4" stroke="#0b0b0c" stroke-width="1.6" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  chore: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="4.2" fill="none" stroke="var(--chore)" stroke-width="1.8"/></svg>',
  bug: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><circle cx="6" cy="6" r="5" fill="var(--bug)"/></svg>',
  epic: '<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M6 .8l5.2 5.2L6 11.2.8 6z" fill="var(--epic)"/></svg>',
};
/** @param {string} type */
const typeIcon = type => `<span class="tg" title="${esc(type)}">${TYPE_SVG[type] || ''}</span>`;
/** @param {string} p */
const prioBars = p => `<span class="prio ${esc(p)}" title="${esc(p)} priority"><span></span><span></span><span></span></span>`;
const TYPE_ICONS = { story: '▲', task: '■', bug: '●', epic: '◆', chore: '○' };
const PRIO_ICONS = { highest: '⇈', high: '↑', medium: '=', low: '↓', lowest: '⇊' };

// Card assignee: the face, plus the name when the agent has one (role slugs say it with the face already).
/** @param {string} name @param {boolean} [live] */
function assigneeHtml(name, live = false) {
  const d = personOf(name).display, face = `<span class="pf${live ? ' live' : ''}">${avatarHtml(name)}</span>`;
  return d ? `<span class="assignee">${face}<span class="aname">${esc(d)}</span></span>` : face;
}

/** @param {{ id?: string, title: string }} e */
const epicShort = e => e.id || (e.title.length > 18 ? e.title.slice(0, 17) + '…' : e.title);

// Time in status (TKT-25): active cards show how long they've sat in their column.
/** @param {InStatus} t @param {number} [now] @returns {number | null} */
function ageMs(t, now = Date.now()) { return isActive(t.status) && t.status_since ? Math.max(0, now - /** @type {any} */ (new Date(t.status_since))) : null; }  // any: a Date subtracts as its time value

/** @param {InStatus} t @param {number} [now] */
function ageLevel(t, now) {  // '' (fine or not active), 'warn' (past the threshold), 'bad' (past twice it)
  const ms = ageMs(t, now), lim = (state.META?.ui?.stuck_days ?? 3) * 86400000;
  return ms === null || ms < lim ? '' : ms < 2 * lim ? 'warn' : 'bad';
}
/** @param {InStatus} t */
function ageHtml(t) {
  const ms = ageMs(t);
  if (ms === null) return '';
  const lvl = ageLevel(t), label = statusLabel(t.status);
  return `<span class="age ${lvl}" title="${esc(label)} for ${fmtAge(ms)} (since ${esc(fmt(t.status_since))})">${fmtAge(ms)}</span>`;
}

// Calmer cards (TKT-19). Labels are often doing the job of fields; show those compactly and
// cap the rest. Everything stays in the ticket dialog, search and the label filter.
const TITLE_ID = /^(\[?)([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)(\]?)(?=\s)/;   // "TE-05 …", "E2 …", "ADR-M1 …", "[ABC-006] …"
const PLAN_LABEL = /^(M\d+|v\d+(\.\d+)*)$/i;                  // milestones and versions
const POINTS_LABEL = /^sp:(\d+(\.\d+)?)$/i;                   // story points
const CHIP_BUDGET = 2;  // TKT-28: milestone tag + one label, then +N; the row never wraps
/** A leading ID in a title ("TE-05 …"). @param {string} title */
function titleId(title) {
  const m = title.match(TITLE_ID);
  if (!m || !/[\d-]/.test(m[2]) || m[2].length > 12 || m[1].length !== m[3].length) return null;  // brackets must pair
  return { id: m[2], len: m[0].length };
}
/** @param {{ title: string, labels: string[] }} t */
function cardParts(t) {
  const tid = titleId(t.title), id = tid?.id;
  const words = new Set(t.title.split(/[\s,;:()\/\[\]]+/));
  const plan = [], other = [];
  let points = null;
  for (const l of t.labels) {
    let m;
    if ((id && l.toLowerCase() === id.toLowerCase()) || words.has(l)) continue;  // already in the title
    if ((m = l.match(POINTS_LABEL))) points = m[1];
    else if (PLAN_LABEL.test(l)) plan.push(l);
    else other.push(l);
  }
  const chips = plan.length ? [`<span class="chip plan" title="Milestone / version">${plan.map(esc).join(' · ')}</span>`] : [];
  const room = CHIP_BUDGET - chips.length;
  const shown = other.length <= room + 1 ? other : other.slice(0, Math.max(room, 0));  // a lone '+1' would be no shorter
  chips.push(...shown.map(l => `<span class="chip">${esc(l)}</span>`));
  const hidden = other.slice(shown.length);
  if (hidden.length) chips.push(`<span class="chip more" title="${esc(hidden.join(', '))}">+${hidden.length}</span>`);
  return { id, rest: tid ? t.title.slice(tid.len).trimStart() : t.title, chips, points };
}

// Night Shift card: type glyph, key, title ID, priority bars; title; one row of chips; then face, name, age, comments, points.
// A live card (an agent is on it: In Progress / In Review / In Test) gets the amber edge and a dot on the face.
/** @param {Ticket} t */
function cardHtml(t) {
  const c = cardParts(t), live = isActive(t.status), ids = c.id ? [c.id] : [];
  let rest = c.rest;
  const second = c.id && rest.match(/^\/\s*([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\s+/);  // "US-007 / TE-06 Guided ROI": both IDs go up top
  if (second) { ids.push(second[1]); rest = rest.slice(second[0].length); }
  const chips = (t.blocked ? `<span class="chip blocked" title="Blocked by ${esc(t.blocked_by.join(', '))}">⛔ blocked</span>` : '')
    + (t.parent && state.epicIndex.has(t.parent) ? `<span class="etag" title="Epic ${esc(t.parent)}: ${esc(/** @type {EpicSummary} */ (state.epicIndex.get(t.parent)).title)}">◆ ${esc(epicShort(/** @type {EpicSummary} */ (state.epicIndex.get(t.parent))))}</span>` : '')  // has() checked
    + c.chips.join('');
  return `<div class="card${live ? ' live' : ''}${state.freshKeys.has(t.key) ? ' fresh' : ''}" draggable="${FINE.matches}" data-key="${esc(t.key)}">
    <div class="r1">${typeIcon(t.type)}<span class="key">${esc(t.key)}</span>${ids.map(x => `<span class="tid">${esc(x)}</span>`).join('')}${prioBars(t.priority)}</div>
    <div class="title">${esc(rest)}</div>
    ${chips ? `<div class="meta"><span class="meta-main">${chips}</span></div>` : ''}
    <div class="ft">${t.assignee ? assigneeHtml(t.assignee, live) : '<span class="nobody">Unassigned</span>'}
      <span class="meta-end">${ageHtml(t)}${commentsBadge(t)}${c.points ? `<span class="pts" title="${esc(c.points)} story points">${esc(c.points)} pt</span>` : ''}</span></div></div>`;
}

// Comment count on cards (TKT-29); accent when someone commented since you last opened the activity feed.
const BUBBLE = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linejoin="round"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg>';
/** @param {Pick<Ticket, 'key' | 'comment_count' | 'last_comment_at'>} t */
function commentsBadge(t) {
  const n = t.comment_count || 0;
  if (!n) return '';
  const fresh = state.freshKeys.has(t.key) && t.last_comment_at && t.last_comment_at > (getSeen() || '');
  return `<span class="cmts${fresh ? ' new' : ''}" title="${n} comment${n > 1 ? 's' : ''}${fresh ? ', new since you last looked' : ''}">${BUBBLE}${n}</span>`;
}

export {
  TYPE_ICONS, PRIO_ICONS, typeIcon, prioBars, titleId, cardParts, cardHtml, assigneeHtml, epicShort,
  ageMs, ageLevel, ageHtml, commentsBadge,
};
