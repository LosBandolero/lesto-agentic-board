// @ts-check
// The signed-in user (TKT-245, ADR-0017): who this page acts as (GET /me) and what that role may do, the account
// menu (the current user, Change password, Sign out) and the change-password dialog. The login page
// (static/login.html, js/login.js) shares the rules here. The menu also opens the users and tokens dialogs
// (TKT-246, js/accounts.js): main.js hands their openers to wireUserMenu, so this leaf imports no feature.
//
// The server decides what a request may do; this module only keeps the page from offering what would be refused.
// On an instance without accounts (`auth: 'none'`, token-free mode) nothing here shows and nothing is hidden.
import { state } from './state.js';
import { $, PHONE, esc, initials } from './util.js';
import { api, loginUrl } from './api.js';

/** @typedef {import('../../types/api').Me} Me @typedef {import('../../types/api').User} User */
/** @typedef {import('../../types/api').Scope} Scope */

/** @type {Record<string, number>} */
const SCOPE_RANK = { read: 1, write: 2, admin: 3 };
/** The roles (ADR-0017 §2), least first: [id, label]. */
const ROLES = [['viewer', 'Viewer'], ['member', 'Member'], ['admin', 'Admin']];
/** The shortest password the server takes (ADR-0017 §3). */
const PASSWORD_MIN = 12;

/** Is this page signed in as a user (not token-free, not unknown)? */
function signedIn() { return state.me?.auth === 'session'; }
/** May this page do what needs `scope`? Yes while the answer of /me is unknown: the server still decides.
 * @param {Scope} scope */
function can(scope) {
  const me = state.me;
  return !me || (SCOPE_RANK[me.scope || ''] || 0) >= SCOPE_RANK[scope];
}
/** The `actor` of a change made on this page. Signed in, none: the change is the user's (principal = username,
 * agent = null). Without accounts everyone is the principal `local`, so the board still names itself "web", as it
 * always did. @returns {string | undefined} */
function webActor() { return signedIn() ? undefined : 'web'; }
/** Was a change by `name` (api.js actorOf().key) made from this page or by this user? Such changes never count as
 * unread. `account` (TKT-320): the name is an authenticated principal, so only the signed-in user's own name
 * counts, whatever agent name the change claimed (a user called "web" is not this page).
 * @param {string | null | undefined} name @param {boolean} [account] */
function isOwnActor(name, account) {
  const mine = signedIn() && !!name && name === state.me?.principal;
  return account ? mine : name === 'web' || mine;
}
/** Does this session hold a one-time password (only /me and the password change answer until it is changed)?
 * @param {Me | null | undefined} me */
function mustChangePassword(me) { return !!me && me.auth === 'session' && !!me.user?.must_change_password; }
/** The user's name as shown: the display name, else the username. @param {Pick<User, 'username' | 'display_name'> | null | undefined} u */
function userLabel(u) { return u ? (u.display_name || u.username) : ''; }
/** @param {string | null | undefined} role */
function roleLabel(role) { return ROLES.find(r => r[0] === role)?.[1] || role || ''; }

/** The server's message as a sentence: a capital first letter and a full stop. @param {string | null | undefined} text */
function sentence(text) {
  const t = String(text || '').trim();
  return t ? t[0].toUpperCase() + t.slice(1) + (/[.!?]$/.test(t) ? '' : '.') : '';
}

/** Ask the server who this page is. Throws what api() throws; a 401 is already on its way to the login page.
 * @returns {Promise<Me>} */
async function loadMe() {
  state.me = /** @type {Me} */ (await api('GET', '/me'));
  return state.me;
}

/** Why this password change can't be sent: the field to go back to ('current', 'next' or 'again') and a sentence,
 * or null when it can. The server checks again.
 * @param {string} current @param {string} next @param {string} again
 * @returns {{ field: 'current' | 'next' | 'again', message: string } | null} */
function passwordProblem(current, next, again) {
  if (!current) return { field: 'current', message: 'Enter your current password.' };
  if ([...next].length < PASSWORD_MIN) return { field: 'next', message: `The new password needs at least ${PASSWORD_MIN} characters.` };
  if (next === current) return { field: 'next', message: 'The new password must differ from the current one.' };
  if (next !== again) return { field: 'again', message: 'The two new passwords are not the same.' };
  return null;
}
/** The id of a password field made by passwordFieldsHtml. */
const PASSWORD_FIELD_IDS = { current: '#pwCurrent', next: '#pwNew', again: '#pwAgain' };
// ---------------- the account button and its menu
/** The account button for the board's header: the user's initials; '' when nobody is signed in. */
function userButtonHtml() {
  const u = signedIn() ? state.me?.user : null;
  if (!u) return '';
  const name = userLabel(u);
  return `<button type="button" id="userBtnTop" class="ghost act-btn user-btn" title="Signed in as ${esc(name)}" aria-label="Account: ${esc(name)}" aria-haspopup="menu" aria-expanded="false" aria-controls="userMenu"><span class="user-ini" aria-hidden="true">${esc(initials(name) || '?')}</span></button>`;
}
/** What the menu's entries for users and tokens open (TKT-246): the entry's id -> its opener. Filled once by
 * wireUserMenu; an entry without an opener does nothing. @type {Record<string, () => unknown>} */
const MENU_ACTIONS = {};
/** The menu's content: every signed-in user manages their own tokens; Users and All tokens are an admin's.
 * @param {Me} me */
function userMenuHtml(me) {
  const u = /** @type {User} */ (me.user), admin = me.scope === 'admin';
  return `<div class="um-who"><b>${esc(userLabel(u))}</b><span>${esc(u.username)} · ${esc(roleLabel(u.role))}</span></div>
    <button type="button" role="menuitem" id="umTokens">My tokens…</button>
    ${admin ? '<button type="button" role="menuitem" id="umUsers">Users…</button><button type="button" role="menuitem" id="umAllTokens">All tokens…</button>' : ''}
    <button type="button" role="menuitem" id="umPassword">Change password…</button>
    <button type="button" role="menuitem" id="umSignOut">Sign out</button>`;
}
/** The account buttons on the page: the sidebar's and the board header's. @returns {HTMLElement[]} */
function userButtons() { return /** @type {HTMLElement[]} */ ([$('#userBtn'), $('#userBtnTop')].filter(Boolean)); }
/** Close the menu; with `refocus` (Escape) focus goes back to the button that opened it. True when it was open.
 * @param {boolean} [refocus] */
function closeUserMenu(refocus = false) {
  const menu = $('#userMenu');
  if (!menu || menu.hidden) return false;
  menu.hidden = true;
  const opener = userButtons().find(b => b.getAttribute('aria-expanded') === 'true');
  userButtons().forEach(b => b.setAttribute('aria-expanded', 'false'));
  if (refocus) opener?.focus();
  return true;
}
/** Open the menu at `btn`, or close it when it is open. @param {HTMLElement} btn */
function toggleUserMenu(btn) {
  const menu = $('#userMenu');
  if (!menu.hidden) { closeUserMenu(); return; }
  if (!signedIn() || !state.me) return;
  menu.innerHTML = userMenuHtml(state.me);
  const s = menu.style;
  s.left = s.right = s.top = s.bottom = '';
  if (!PHONE.matches) {  // phones: the style sheet makes it a bottom sheet
    const r = btn.getBoundingClientRect();
    if (btn.id === 'userBtn') { s.left = `${Math.round(r.right + 8)}px`; s.bottom = `${Math.round(innerHeight - r.bottom)}px`; }  // beside the rail
    else { s.right = `${Math.round(Math.max(8, innerWidth - r.right))}px`; s.top = `${Math.round(r.bottom + 6)}px`; }  // under the header's button
  }
  menu.hidden = false;
  btn.setAttribute('aria-expanded', 'true');
  // closeUserMenu(true): focus goes back to the account button first, so the browser returns it there when the
  // dialog an entry opens is closed (TKT-246); from a hidden menu entry it would land on <body>
  $('#umPassword', menu).onclick = () => { closeUserMenu(true); passwordDialog(); };
  $('#umSignOut', menu).onclick = () => { closeUserMenu(); signOut(); };
  for (const [id, open] of Object.entries(MENU_ACTIONS)) {
    const item = $(`#${id}`, menu);
    if (item) item.onclick = () => { closeUserMenu(true); open(); };
  }
  $('[role="menuitem"]', menu).focus();
}
/** Draw the sidebar's account button for the current user (hidden when nobody is signed in). */
function drawUserButton() {
  const btn = $('#userBtn'), u = signedIn() ? state.me?.user : null;
  if (!btn) return;
  btn.hidden = !u;
  if (!u) return;
  const name = userLabel(u);
  btn.title = `Signed in as ${name}`;
  btn.setAttribute('aria-label', `Account: ${name}`);
  $('.user-ini', btn).textContent = initials(name) || '?';
  $('.lbl', btn).textContent = name;
}
/** Wire the sidebar's button and the clicks that close the menu; the header's button is wired by the board each
 * time it is drawn (wireUserButton). main.js calls this once, with what the users and tokens entries open.
 * @param {Record<string, () => unknown>} [actions] */
function wireUserMenu(actions = {}) {
  Object.assign(MENU_ACTIONS, actions);
  wireUserButton($('#userBtn'));
  document.addEventListener('click', e => { const menu = $('#userMenu'); if (menu && !menu.hidden && !menu.contains(/** @type {Node} */ (e.target))) closeUserMenu(); });
}
/** @param {HTMLElement | null} btn */
function wireUserButton(btn) {
  if (btn) btn.onclick = (/** @type {Event} */ e) => { e.stopPropagation(); toggleUserMenu(btn); };
}
/** End the session on the server, then show the login page. If the server can't be reached the session is still
 * there, and the page says so instead of pretending. */
async function signOut() {
  try { await api('DELETE', '/session'); }
  catch (e) { return showAccountError(`Could not sign out: ${/** @type {Error} */ (e).message}`); }
  state.leaving = true;
  location.replace(loginUrl(''));
}
/** @param {string} message */
function showAccountError(message) {
  const d = document.createElement('div');
  d.className = 'err toast'; d.setAttribute('role', 'alert'); d.textContent = message;
  document.body.appendChild(d);
  setTimeout(() => d.remove(), 6000);
}

// ---------------- change my password
/** The three password fields, shared with the login page's forced change. `current` is left out there when the
 * person has just typed it to sign in. @param {{ current?: boolean }} [opts] */
function passwordFieldsHtml({ current = true } = {}) {
  return `${current ? '<label for="pwCurrent">Current password</label><input id="pwCurrent" name="current" type="password" autocomplete="current-password" required>' : ''}
    <label for="pwNew">New password</label><input id="pwNew" name="next" type="password" autocomplete="new-password" required minlength="${PASSWORD_MIN}" maxlength="1024" aria-describedby="pwHint">
    <p class="field-hint" id="pwHint">At least ${PASSWORD_MIN} characters. A long phrase is fine; there are no other rules.</p>
    <label for="pwAgain">New password, again</label><input id="pwAgain" name="again" type="password" autocomplete="new-password" required maxlength="1024">`;
}
function passwordDialog() {
  const dlg = $('#dlg'), u = state.me?.user;
  if (!u) return;
  dlg.className = '';
  dlg.innerHTML = `
    <form id="pwform" style="max-width:440px" novalidate>
      <div class="dlg-head"><strong>Change password</strong><span class="spacer"></span><button type="button" class="ghost" id="close" aria-label="Close">✕</button></div>
      <div class="dlg-body">
        <input type="text" name="username" autocomplete="username" value="${esc(u.username)}" readonly hidden>
        ${passwordFieldsHtml()}
        <p class="field-hint">You stay signed in here. Every other device signed in as ${esc(u.username)} is signed out.</p>
        <div class="err" id="pwerr" role="alert"></div>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Cancel</button><button class="primary" type="submit" id="pwgo">Change password</button></div>
    </form>`;
  const close = () => dlg.close(), err = $('#pwerr', dlg);
  $('#close', dlg).onclick = close; $('#cancel', dlg).onclick = close;
  $('#pwform', dlg).onsubmit = async (/** @type {Event & { target: HTMLFormElement }} */ e) => {
    e.preventDefault();
    const f = /** @type {Record<string, string>} */ (Object.fromEntries(new FormData(e.target)));
    const problem = passwordProblem(f.current, f.next, f.again);
    if (problem) { err.textContent = problem.message; $(PASSWORD_FIELD_IDS[problem.field], dlg).focus(); return; }
    $('#pwgo', dlg).disabled = true;
    try { await api('POST', '/me/password', { current_password: f.current, new_password: f.next }); }
    catch (ex) { err.textContent = sentence(/** @type {Error} */ (ex).message); $('#pwgo', dlg).disabled = false; return; }
    dlg.innerHTML = `
      <form id="pwdone" style="max-width:440px">
        <div class="dlg-head"><strong>Password changed</strong></div>
        <div class="dlg-body"><p role="status">Your password is changed. Other devices signed in as ${esc(u.username)} have been signed out.</p></div>
        <div class="dlg-foot"><button type="button" class="primary" id="cancel">Done</button></div>
      </form>`;
    $('#pwdone', dlg).onsubmit = (/** @type {Event} */ ev) => { ev.preventDefault(); close(); };
    $('#cancel', dlg).onclick = close;
    $('#cancel', dlg).focus();
  };
  if (!dlg.open) dlg.showModal();
  $('#pwCurrent', dlg).focus();
}

export {
  SCOPE_RANK, ROLES, PASSWORD_MIN, signedIn, can, webActor, isOwnActor, mustChangePassword, userLabel, roleLabel,
  sentence, loadMe, passwordProblem, PASSWORD_FIELD_IDS, userButtonHtml, MENU_ACTIONS, userMenuHtml, userButtons, closeUserMenu,
  toggleUserMenu, drawUserButton, wireUserMenu, wireUserButton, signOut, showAccountError, passwordFieldsHtml,
  passwordDialog,
};
