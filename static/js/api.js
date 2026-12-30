// @ts-check
// The web app's only door to the server (TKT-132, ADR-0011): api() and every fetch, the health check and its
// banner, /meta, and auto-update. Since TKT-106 every request goes to the public API, /api/v1, and only to
// operations in docs/api/openapi-v1.json (tests/test_openapi_spec.py checks each call site). Response shapes:
// types/api.d.ts. Each call is its own no-store request; TKT-114 (ETag) is the later fix.
import { state } from './state.js';
import { $, esc, pq } from './util.js';

/** @typedef {import('../../types/api').Meta} Meta @typedef {import('../../types/api').Health} Health */
/** @typedef {import('../../types/api').HealthDatabase} HealthDatabase @typedef {import('../../types/api').Project} Project */
/** @typedef {import('../../types/api').BoardView} BoardView @typedef {import('../../types/api').TicketDetail} TicketDetail */

const BASE = '/api/v1';
/** Items per page when the page reads a whole list: the most v1 allows. */
const PAGE = 200;

/** A non-2xx answer: its message, HTTP status and the envelope's `code` ('' when the body wasn't the envelope). */
class ApiFailure extends Error {
  /** @param {string} message @param {number} status @param {string} code */
  constructor(message, status, code) { super(message); this.status = status; this.code = code; }
}

/** A fresh Idempotency-Key (ADR-0009 A.3, TKT-115): 32 hex digits. One per dialog, so a double submit of a create
 * or a release replays the first answer instead of doing it twice. getRandomValues, not randomUUID: the board is
 * also served over plain HTTP on the tailnet, where randomUUID doesn't exist. */
function newIdempotencyKey() {
  return [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, '0')).join('');
}

/** The text of a failed answer: the v1 envelope's `message` (ADR-0009 §5); else the HTTP status.
 * @param {any} data the parsed body, or null  any: whatever came back @param {{ status: number, statusText?: string }} res */
function errorText(data, res) {
  const e = data && data.error;
  return (e && typeof e === 'object' ? e.message : e) || res.statusText || `HTTP ${res.status}`;
}

/** One request to the public API under /api/v1. JSON in and out; 204 (deletes) gives null; a non-2xx answer
 * throws ApiFailure(error.message, status, error.code). The response shape depends on the path: see types/api.d.ts.
 * @param {'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE'} method @param {string} path e.g. '/projects/TKT/board'
 * @param {object} [body] @param {{ idempotencyKey?: string }} [opts] @returns {Promise<any>}  any: the shape depends
 *   on the path; each caller types its result from types/api.d.ts where it uses it */
async function api(method, path, body, opts = {}) {
  /** @type {Record<string, string>} */
  const headers = { 'Content-Type': 'application/json' };
  if (opts.idempotencyKey) headers['Idempotency-Key'] = opts.idempotencyKey;
  const res = await fetch(BASE + path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  if (res.status === 204) return null;
  let data = null;
  try { data = await res.json(); } catch (e) { if (res.ok) throw e; }  // an error page that isn't JSON: say the status
  if (res.status === 401) toLogin();  // no session (any more): the login page (TKT-245); the caller still gets the failure
  if (!res.ok) throw new ApiFailure(errorText(data, res), res.status, (data && data.error && data.error.code) || '');
  return data;
}

// Signing in (TKT-245, ADR-0017). The login page is a static file; the board goes there when the server answers 401
// (no session, an ended one, a disabled user) and comes back to the project that was open. Only a project key
// travels in the address, never a full URL, so the way back can't be pointed at another site.
const LOGIN_PAGE = '/static/login.html';
/** A location hash that is a project key ('#TKT'), else ''. @param {string | null | undefined} hash */
function safeHash(hash) { const m = /^#[A-Za-z0-9][A-Za-z0-9_-]{0,39}$/.exec(hash || ''); return m ? m[0] : ''; }
/** @param {string | null | undefined} [hash] */
function loginUrl(hash) { return LOGIN_PAGE + safeHash(hash); }
/** @param {string | null | undefined} [hash] */
function boardUrl(hash) { return '/' + safeHash(hash); }
/** Leave for the login page, once. Nothing typed is kept: the server no longer takes this page's requests. */
function toLogin() {
  if (state.onLoginPage || state.leaving) return;
  state.leaving = true;
  location.replace(loginUrl(location.hash));
}

/** Every item of a v1 list (`{items, next_cursor}`), following next_cursor PAGE items at a time. Only for GET
 * operations that take `cursor` and `limit`. @param {string} path @returns {Promise<any[]>}  any: as api() */
async function apiAll(path) {
  const out = [], sep = path.includes('?') ? '&' : '?';
  /** @type {string | null} */
  let cursor = null;
  do {
    const page = await api('GET', `${path}${sep}${pq({ limit: PAGE, cursor })}`);
    out.push(...page.items);
    cursor = page.next_cursor;
  } while (cursor);
  return out;
}

/** Who did something (TKT-320), read from an attribution in ONE place for the whole page:
 * - `label`, the name to show: the server's `display`. A person's agent reads "bob via claude" (the signed-in user
 *   first); a service token's agent reads as the agent alone ("backend-developer"), as on a board without accounts,
 *   unless it names a user or another token ("agents via alice"). Always through esc().
 * - `account`: is the row drawn by its principal? Yes for a person, for a service token that names nobody, and
 *   for one whose claim was not shown alone. Then nothing is guessed from the agent name or the comment's text.
 *   No for a board without accounts (principal `local` or none) and for a service token's agent: there the agent's
 *   name picks the face and the person, as always.
 * - `key`, who it is for filters, grouping and "my own change": the principal when `account`, else the agent.
 * - `token`: the service token's name when the principal is one ('' otherwise), for the token mark. It comes from
 *   `principal` and `service`, which the server sets from the principal alone: no claim can add or remove it.
 * @param {import('../../types/api').Attribution | null | undefined} a @returns {import('../../types/ui').Actor} */
function actorOf(a) {
  const principal = a?.principal || '', agent = a?.agent || '', real = !!principal && principal !== 'local';
  const label = a?.display || agent || principal, service = real && a?.service === true;
  // the server showed the service token's claim alone: neither just the token nor "<token> via <claim>"
  const byClaim = service && !!agent && label !== principal && !label.startsWith(principal + ' via ');
  const account = real && !byClaim;
  return { key: account ? principal : (agent || principal), label, account, token: service ? principal : '' };
}
/** Who did something, as text to show (actorOf().label); '' when nobody is named.
 * @param {import('../../types/api').Attribution | null | undefined} a */
function actorName(a) { return actorOf(a).label; }

/** The projects for the sidebar; archived ones too with `withArchived` (TKT-161). @param {boolean} [withArchived]
 * @returns {Promise<Project[]>} */
function listProjects(withArchived) { return withArchived ? apiAll('/projects?archived=true') : apiAll('/projects'); }

/** The open board as the page draws it (TKT-106 G3): v1 caps each column at per_column, so a column with a
 * next_cursor is read to the end through listTickets (exactly that cursor's list), the capped columns in parallel,
 * and the releases, no longer on the board, come from listReleases. The board and the page reads are separate
 * transactions, so a ticket that moved in between can come back twice: the first sighting stays.
 * @param {string} key @returns {Promise<BoardView>} */
async function loadBoardView(key) {
  const k = encodeURIComponent(key);
  /** @type {[import('../../types/api').Board, import('../../types/api').Release[]]} */
  const [board, releases] = await Promise.all([api('GET', `/projects/${k}/board?per_column=${PAGE}`), apiAll(`/projects/${k}/releases`)]);
  const rest = await Promise.all(board.columns.map(async col => {
    /** @type {import('../../types/api').Ticket[]} */
    const more = [];
    /** @type {string | null} */
    let cursor = col.next_cursor;
    while (cursor) {
      const status = col.status;
      const page = await api('GET', `/projects/${k}/tickets?${pq({ status, sort: 'position', limit: PAGE, cursor })}`);
      more.push(...page.items);
      cursor = page.next_cursor;
    }
    return more;
  }));
  const seen = new Set(board.columns.flatMap(c => c.tickets.map(t => t.key)));
  board.columns.forEach((col, i) => {
    for (const t of rest[i]) if (!seen.has(t.key)) { seen.add(t.key); col.tickets.push(t); }
    col.next_cursor = null;
  });
  return { ...board, releases };
}

/** One ticket for the dialog: getTicket, with its comments and history (v1 lists them on their own, oldest first).
 * @param {string} key @returns {Promise<TicketDetail>} */
async function getTicketDetail(key) {
  const k = encodeURIComponent(key);
  const [t, comments, history] = await Promise.all([api('GET', `/tickets/${k}`), apiAll(`/tickets/${k}/comments`), apiAll(`/tickets/${k}/history`)]);
  return { ...t, comments, history };
}

// Backup monitoring (TKT-9): surface snapshot/mirror problems instead of hiding them in server.log.
// TKT-57: a server listening off-loopback says so (`exposed`), and the banner stays up while it does.
/** @param {Health | null} h */
function healthBanner(h) {
  if (!h) return '<div><b>⚠ Backup:</b> Lesto server is not reachable.</div>';
  // "no login" is only true without accounts: a signed-in page is proof that there is one (TKT-245)
  const lines = h.exposed && state.me?.auth !== 'session' ? ['<div><b>⚠ Exposed:</b> This board has no login and is reachable from your network.</div>'] : [];
  return lines.concat((h.warnings || []).map(w => `<div><b>⚠ Setup:</b> ${esc(w)}</div>`),
    databaseWarnings(h.database).map(w => `<div><b>⚠ Database:</b> ${esc(w)}</div>`),
    (h.backups?.warnings || []).map(w => `<div><b>⚠ Backup:</b> ${esc(w)}</div>`)).join('');
}
// TKT-122 (ADR-0010 §4, §6): health's database state in words. While the database can't be reached the schema is
// not known yet, so that line stands alone. Lines are plain text; healthBanner escapes them.
/** @param {HealthDatabase | undefined} d @returns {string[]} */
function databaseWarnings(d) {
  if (!d) return [];
  if (d.reachable === false) {
    if (d.pool_exhausted) return ['Every database connection is busy; some requests fail with "try again".'];
    if (d.starting && !d.since) return ['Lesto is starting and connecting to its database.'];
    const since = typeof d.since === 'string' ? ` since ${d.since.slice(11, 16)} UTC` : '';
    const why = d.reason === 'authentication failed' ? 'cannot log in to its database (authentication failed)' : 'cannot reach its database';
    return [`Lesto ${why}${since}. Nothing can be loaded or saved until it is back; it keeps retrying.`];
  }
  if (d.starting) return ['Lesto is starting: checking the database schema and applying any upgrade. A large upgrade can take minutes.'];
  const out = [];
  const reason = d.schema_reason ? ` (${d.schema_reason})` : '';
  const schema = {
    pending: 'A schema upgrade is waiting for `lesto db upgrade` (LESTO_AUTO_MIGRATE=0). The board is unavailable until it runs.',
    newer: 'The database was upgraded by a newer Lesto. Upgrade this server; the board is unavailable until then.',
    blocked: `A schema upgrade was refused${reason}. The board is unavailable until that is fixed.`,
    unknown: `Lesto cannot use this database${reason}. The board is unavailable.`,
  }[d.schema];
  if (schema) out.push(schema);
  if (d.lease === 'lost') out.push('This server lost its database lease: changes are paused until it is back; reading still works.');
  return out.concat(d.warnings || []);
}
// One project, as getProject returns it (TKT-73: the agent snippet is built from it).
/** @param {string} key @returns {Promise<Project>} */
function getProject(key) { return api('GET', `/projects/${encodeURIComponent(key)}`); }

// GET /meta at startup: types, priorities, the build stamp this page was loaded with, and the board's display data
// in `ui` (photos, stuck days, the default workflow, every status label; x-unstable in the spec).
/** @returns {Promise<Meta>} */
async function loadMeta() {
  state.META = await api('GET', '/meta');
  state.PHOTOS = new Set(state.META.ui?.photos || []);
  noteVersion(state.META.build);
  return state.META;
}

async function loadHealth() {
  const b = $('#banner');
  let h = null;
  try { h = await api('GET', '/health'); noteVersion(h.build); } catch (e) { /* shown as unreachable */ }
  b.innerHTML = healthBanner(h);
  b.classList.toggle('show', !!b.innerHTML);
}

// The release version (TKT-67) under the sidebar; the build stamp is in the tooltip for bug reports.
/** @param {Meta | null} m */
function versionText(m) { return m && m.server_version ? { text: 'v' + m.server_version, title: `Lesto ${m.server_version} · build ${m.build || '?'}` } : null; }

// Auto-update: the server stamps the app's files ("build" in /meta and /health). When it changes the
// page reloads itself at a quiet moment, so open tabs and the home-screen web app pick up new UI on their own.
// While someone is mid-edit we only show a note and wait; nothing typed is ever thrown away.
// TKT-132: a deploy (git pull) changes many files one after another, and every change moves the stamp. So before
// reloading, the page asks /meta again and reloads only once the stamp has stayed the same for UPDATE_SETTLE_MS:
// a reload never lands on a half-pulled tree. (If one still does, static/boot.js retries, TKT-165.)
const UPDATE_SETTLE_MS = 3000;
function quietMoment(doc = document) {
  const a = doc.activeElement, typing = a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName || '');
  return !state.dragging && !doc.querySelector('dialog[open]') && !!$('#picker')?.hidden && !typing && !($('#search')?.value);
}
/** @param {string | undefined} v the build stamp from /meta or /health */
function noteVersion(v) {
  if (!v) return;
  if (state.APP_VERSION === null) state.APP_VERSION = v;
  else if (v !== state.APP_VERSION) { state.updatePending = true; settleOn(v); }
  maybeUpdate();
}
/** Remember the newest stamp seen and since when; a different one starts the wait again. @param {string} v */
function settleOn(v) { if (v !== state.updateBuild) { state.updateBuild = v; state.updateSince = Date.now(); } }
/** At a quiet moment, reload once the new build has settled; otherwise show the note. True while an update is
 * pending at a quiet moment (the caller then skips its refresh). */
function maybeUpdate() {
  if (!state.updatePending) return false;
  if (quietMoment()) { reloadWhenSettled(); return true; }
  $('#updateNote').hidden = false;
  return false;
}
async function reloadWhenSettled() {
  if (state.updateChecking) return;
  state.updateChecking = true;
  try {
    const now = (/** @type {Meta} */ (await api('GET', '/meta'))).build;
    if (now === state.APP_VERSION) {  // the change was undone: nothing to load
      state.updatePending = false; state.updateBuild = null;
      const note = $('#updateNote'); if (note) /** @type {HTMLElement} */ (note).hidden = true;
    } else if (now && now !== state.updateBuild) settleOn(now);  // still changing: look again on the next tick
    else if (now && Date.now() - state.updateSince >= UPDATE_SETTLE_MS && quietMoment()) location.reload();
  } catch (e) { /* the server is away (restarting after the deploy): the next tick asks again */ }
  finally { state.updateChecking = false; }
}

export {
  api, apiAll, ApiFailure, newIdempotencyKey, errorText, actorOf, actorName, listProjects, loadBoardView, getTicketDetail, loadMeta, loadHealth, healthBanner,
  databaseWarnings, versionText, quietMoment, noteVersion, maybeUpdate, UPDATE_SETTLE_MS, getProject, BASE, PAGE,
  LOGIN_PAGE, safeHash, loginUrl, boardUrl, toLogin,
};
