// @ts-check
// Small shared helpers of the web app (TKT-131, ADR-0011): per-browser settings, the open project's workflow
// statuses, media queries, escaping and date/time formatting. Moved verbatim from app.js.
import { state } from './state.js';

// The open project's workflow (TKT-35). META.ui.statuses is the built-in Default one.
const wfStatuses = () => state.boardData?.project?.statuses || state.META.ui.statuses;
/** @param {string | null | undefined} id */
const statusOf = id => wfStatuses().find(s => s.id === id);
/** @param {string} id */
const statusColor = id => statusOf(id)?.color || '#6f6d68';
/** @param {string} id */
const isActive = id => statusOf(id)?.kind === 'active';
/** @param {string} id */
const isFinished = id => /** @type {(string | undefined)[]} */ (['finished', 'ready', 'released']).includes(statusOf(id)?.kind);
const firstStatus = () => wfStatuses()[0].id;

const PHONE = matchMedia('(max-width: 700px)'), DRAWER = matchMedia('(max-width: 900px)');
const FINE = matchMedia('(pointer: fine)');  // mouse/trackpad: native HTML5 drag; touch uses the long-press drag below

/** The first element matching `s`; typed loosely (any) because callers use what each element has.
 * @type {(s: string, el?: ParentNode) => any} */
const $ = (s, el = document) => el.querySelector(s);
/** Any value as HTML-safe text. @param {unknown} s */
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => /** @type {Record<string, string>} */ ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
/** @param {string | null | undefined} ts */
const fmt = ts => ts ? new Date(ts).toLocaleString() : '';
/** @param {string} n */
const initials = n => n.split(/[\s._-]+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join('');

/** @param {string | null | undefined} ts */
const shortDate = ts => ts ? new Date(ts).toLocaleDateString(undefined, { month: 'short', day: 'numeric' }) : '';

/** A query string from the truthy entries of `o`. @param {Record<string, string | number | null | undefined>} o */
const pq = (o) => Object.entries(o).filter(([, v]) => v).map(([k, v]) => `${k}=${encodeURIComponent(/** @type {string | number} */ (v))}`).join('&');

/** A status id's label; an id nobody knows (or none) comes back as it is. @param {string | null | undefined} id */
const statusLabel = id => statusOf(id)?.label || state.META.ui.status_labels?.[/** @type {string} */ (id)] || state.META.ui.statuses.find(s => s.id === id)?.label || id;
/** @param {string} ts */
const hhmm = ts => new Date(ts).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
/** @param {string} ts */
function dayLabel(ts) {
  const d = new Date(ts), today = new Date(), y = new Date(); y.setDate(today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return 'Today';
  if (d.toDateString() === y.toDateString()) return 'Yesterday';
  return d.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
}

/** @param {number} ms */
function fmtAge(ms) {
  const m = Math.floor(ms / 60000);
  return m < 60 ? `${Math.max(m, 1)}m` : m < 1440 ? `${Math.floor(m / 60)}h` : `${Math.floor(m / 1440)}d`;
}

/** A count with its noun, "1 ticket" or "3 tickets"; only one takes the singular (TKT-272).
 * @param {number} n @param {string} one @param {string} [many] */
const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;

// Page-wide DOM helpers (TKT-133): the project drawer on phones, and a short-lived error toast.
/** @param {boolean} open */
const drawer = open => document.body.classList.toggle('drawer', open);
/** @param {{ message: string }} e */
function alertErr(e) { console.error(e); const d = document.createElement('div'); d.className = 'err'; d.textContent = e.message; d.style.cssText = 'position:fixed;bottom:16px;right:16px;background:var(--panel);padding:10px 14px;border-radius:6px;box-shadow:var(--shadow)'; document.body.appendChild(d); setTimeout(() => d.remove(), 4000); }

export {
  wfStatuses, statusOf, statusColor, isActive, isFinished, firstStatus, statusLabel, PHONE, DRAWER, FINE, $, esc,
  fmt, initials, shortDate, hhmm, dayLabel, fmtAge, plural, pq, drawer, alertErr,
};
