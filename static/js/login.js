// @ts-check
// The login page (TKT-245, ADR-0017): static/login.html loads this module and nothing else of the board. It signs
// in (POST /session), and it is where a one-time password is replaced (POST /me/password): until then the server
// answers nothing but GET /me, so the board can't load. Then it goes back to the board, at the project the address
// names (#KEY), never anywhere else.
//
// Like the board it is served under the CSP (no inline script), and every answer is `no-store`: nothing of the
// login or of the signed-in API is cached, and there is no service worker.
import { state } from './state.js';
import { $ } from './util.js';
import { ApiFailure, api, boardUrl } from './api.js';
import { PASSWORD_FIELD_IDS, mustChangePassword, passwordProblem, sentence } from './session.js';

/** @typedef {import('../../types/api').Me} Me */

state.onLoginPage = true;  // a 401 here is an answer (not signed in, wrong password), not a reason to come here

/** What a failed sign-in says. Wrong name, wrong password and a disabled account are one answer on purpose.
 * @param {unknown} e what api() threw */
function signInError(e) {
  if (!(e instanceof ApiFailure)) return 'Lesto can’t be reached. Check your connection and try again.';
  if (e.status === 401) return 'Wrong username or password.';
  if (e.status === 429) return sentence(e.message) || 'Too many sign-in attempts. Try again later.';  // the server's own words, once (TKT-260)
  if (e.status === 409) return 'This Lesto has no user accounts yet. The first one is made at the terminal: lesto user add NAME --admin --local (on a service install: sudo lesto setup --first-admin)';
  if (e.status === 403 && e.code === 'origin_not_allowed') return 'This address is not one the server accepts sign-ins from. Open Lesto at its own address and try again.';
  return sentence(e.message) || `Signing in failed (HTTP ${e.status}).`;
}
/** What the page shows for an answer of GET /me (null: 401, nobody is signed in): the sign-in form, the password
 * form, or the board (signed in already, or an instance without accounts, where there is nothing to sign in to).
 * @param {Me | null} me @returns {'signin' | 'change' | 'board'} */
function viewFor(me) {
  if (!me) return 'signin';
  return mustChangePassword(me) ? 'change' : 'board';
}

/** Show one of the page's three states. @param {'wait' | 'signin' | 'change'} which */
function show(which) {
  $('#loginWait').hidden = which !== 'wait';
  $('#signInForm').hidden = which !== 'signin';
  $('#changeForm').hidden = which !== 'change';
}
function toBoard() { state.leaving = true; location.replace(boardUrl(location.hash)); }

function showSignIn() {
  show('signin');
  document.title = 'Sign in · Lesto';
  $('#username').focus();
}
/** The password form. `typed` is the one-time password the person signed in with a moment ago; without it (the
 * page was opened with the session already there) the form asks for it. @param {Me} me @param {string} [typed] */
function showChange(me, typed = '') {
  show('change');
  document.title = 'Choose your password · Lesto';
  state.loginTyped = typed;
  $('#changeUser').value = me.user?.username || '';
  $('#changeCurrent').hidden = !!typed;
  $('#pwCurrent').required = !typed;
  $(typed ? '#pwNew' : '#pwCurrent').focus();
}

async function start() {
  /** @type {Me | null} */
  let me = null;
  try { me = await api('GET', '/me'); }
  catch (e) {
    if (!(e instanceof ApiFailure) || e.status !== 401) { showSignIn(); $('#signInErr').textContent = signInError(e); return; }
  }
  const view = viewFor(me);
  if (view === 'board') return toBoard();
  if (view === 'change') return showChange(/** @type {Me} */ (me));
  showSignIn();
}

function wire() {
  const signIn = $('#signInForm'), change = $('#changeForm');
  signIn.onsubmit = async (/** @type {Event} */ e) => {
    e.preventDefault();
    const err = $('#signInErr'), btn = $('#signInBtn');
    const username = $('#username').value.trim(), password = $('#password').value;
    if (!username || !password) { err.textContent = 'Enter your username and password.'; $(username ? '#password' : '#username').focus(); return; }
    err.textContent = ''; btn.disabled = true;
    /** @type {Me} */
    let me;
    try { me = await api('POST', '/session', { username, password }); }
    catch (ex) {
      err.textContent = signInError(ex); btn.disabled = false;
      $('#password').value = ''; $('#password').focus();
      return;
    }
    btn.disabled = false; $('#password').value = '';
    if (viewFor(me) === 'change') showChange(me, password); else toBoard();
  };
  change.onsubmit = async (/** @type {Event} */ e) => {
    e.preventDefault();
    const err = $('#changeErr'), btn = $('#changeBtn');
    const current = state.loginTyped || $('#pwCurrent').value, next = $('#pwNew').value, again = $('#pwAgain').value;
    const problem = passwordProblem(current, next, again);
    if (problem) { err.textContent = problem.message.replace('your current password', 'the one-time password'); $(PASSWORD_FIELD_IDS[problem.field]).focus(); return; }
    err.textContent = ''; btn.disabled = true;
    try { await api('POST', '/me/password', { current_password: current, new_password: next }); }
    catch (ex) {
      btn.disabled = false;
      if (ex instanceof ApiFailure && ex.status === 401) { state.loginTyped = ''; showSignIn(); $('#signInErr').textContent = 'Your session ended. Sign in again.'; return; }
      err.textContent = ex instanceof ApiFailure ? sentence(ex.message) : signInError(ex);
      if (state.loginTyped && ex instanceof ApiFailure && /current/i.test(ex.message)) { state.loginTyped = ''; $('#changeCurrent').hidden = false; $('#pwCurrent').required = true; $('#pwCurrent').focus(); }
      return;
    }
    state.loginTyped = '';
    toBoard();
  };
  $('#changeSignOut').onclick = async () => {
    state.loginTyped = '';
    try { await api('DELETE', '/session'); } catch (e) { /* the form below still shows; signing in again replaces the session */ }
    $('#changeForm').reset?.();
    showSignIn();
  };
}

// Under the UI tests there is no page: they call the functions above themselves.
// any: LESTO_TEST and LestoBoot are globals of the tests' stubs and of boot.js, which this module's checker can't see
if (!(/** @type {any} */ (globalThis).LESTO_TEST)) { wire(); start(); }
// The module graph loaded and ran: tell the load watchdog (static/boot.js, TKT-165).
/** @type {any} */ (globalThis).LestoBoot?.started();

export {
  signInError, viewFor, show, toBoard, showSignIn, showChange, start, wire,
};
