// @ts-check
// The web app's entry point (TKT-133, ADR-0011): index.html loads this module and nothing else. It only wires the
// page-wide controls, starts the app and polls; each feature lives in its own module under static/js/. What the
// app reassigns lives in one `state` object (state.js).
import { state } from './state.js';
import { KEYS, prefSet, showArchivedSetting } from './settings.js';
import { $, DRAWER, PHONE, drawer } from './util.js';
import { ApiFailure, loadHealth, loadMeta, loginUrl, maybeUpdate, versionText } from './api.js';
import { can, closeUserMenu, drawUserButton, loadMe, mustChangePassword, signedIn, userLabel, wireUserMenu } from './session.js';
import { wireDialog } from './dialog.js';
import { closeFeed, loadFeed, loadUnread } from './feed.js';
import { closePicker } from './filters.js';
import { projectDialog, workflowsDialog } from './workflows.js';
import { loadBoard, loadProjects, openProject, renderBoard, renderEmpty } from './board.js';
import { closeHelpMenu, refreshGuideDialog, wireHelpMenu } from './onboarding.js';
import { allTokensDialog, myTokensDialog, resumeAccountDraft, usersDialog } from './accounts.js';

$('#newProjectBtn').onclick = () => { drawer(false); projectDialog(); };
$('#workflowsBtn').onclick = () => { drawer(false); workflowsDialog(); };
// TKT-161: archived projects join the sidebar while this is on (remembered in this browser).
$('#archivedBtn').onclick = () => { prefSet(KEYS.showArchived(), showArchivedSetting() ? '0' : '1'); loadProjects(); };
$('#scrim').onclick = () => drawer(false);
wireHelpMenu();  // Help: Connect an agent (the first-run guide) and Feedback (TKT-72)
// The signed-in user: Change password, Sign out (TKT-245), own tokens, and for admins users and all tokens
// (TKT-246). Hidden without accounts.
wireUserMenu({ umTokens: () => myTokensDialog(), umUsers: () => usersDialog(), umAllTokens: () => allTokensDialog() });
// Backdrop click closes; typed text is kept or confirmed (TKT-166). The update note shows inside it (TKT-167).
const dialog = wireDialog($('#dlg'), { ask: message => confirm(message), note: $('#updateNote'), home: $('#mainwrap'), anchor: $('#main') });
document.addEventListener('keydown', e => { if (e.key === 'Escape') { if (closeHelpMenu(true) || closeUserMenu(true)) return; drawer(false); if (!$('#picker').hidden) return closePicker(); if (!$('#dlg').open) closeFeed(); } });
$('#feedClose').onclick = closeFeed;
$('#feedScope').onchange = () => loadFeed();
$('#feedActor').onchange = () => loadFeed();
PHONE.addEventListener('change', () => { if (state.boardData && state.current) renderBoard(); });
DRAWER.addEventListener('change', e => { if (!e.matches) drawer(false); });
window.addEventListener('hashchange', () => { const k = location.hash.slice(1); if (k && k !== state.current) openProject(k); });

// The account (TKT-245, ADR-0017). The page first asks who it is: without a session the server says 401 and api()
// goes to the login page; a one-time password is changed there too, because until then nothing else is answered.
// On an instance without accounts the answer is `auth: 'none'` and nothing below shows or hides anything.
/** Show what the role may use in the sidebar, and the account button. */
function applyRole() {
  $('#newProjectBtn').hidden = !can('write');
  $('#workflowsBtn').hidden = !can('admin');  // the dialog edits workflows; a project's own workflow shows in its settings
  drawUserButton();
}
/** Ask who this page is. False when the page is leaving for the login page. Any other failure (the server is
 * away, its database is down) leaves `state.me` unknown and the page starts as it always did: the banner says why. */
async function startSession() {
  try { await loadMe(); }
  catch (e) { if (e instanceof ApiFailure && e.status === 401) return false; }
  if (mustChangePassword(state.me)) { state.leaving = true; location.replace(loginUrl(location.hash)); return false; }
  applyRole();
  return true;
}
/** Ask again (every 30 s, and when the app comes back to the front): an admin may have changed this user's role
 * or name, or reset the password, since the page was drawn. The session itself is checked by every request. */
async function refreshSession() {
  const was = state.me;
  try { await loadMe(); } catch (e) { return; }  // a 401 is on its way to the login page; anything else: the next tick
  if (mustChangePassword(state.me)) { state.leaving = true; location.replace(loginUrl(location.hash)); return; }
  if (was?.scope === state.me?.scope && userLabel(was?.user) === userLabel(state.me?.user)) return;
  applyRole();
  state.boardJson = '';  // the board is drawn for a role: the next refresh draws it again
  if (state.boardData && state.current && !$('#dlg').open && !state.dragging) renderBoard();
}

(async () => {
  if (!await startSession()) return;
  await loadMeta();
  const ver = versionText(state.META);
  if (ver) Object.assign($('#appVersion'), { textContent: ver.text, title: ver.title });
  $('#updateBtn').onclick = () => { if (dialog.mayClose()) location.reload(); };  // typed text in a dialog: ask first (TKT-171)
  // A home-screen app sleeps in the background with timers frozen: check for news the moment it comes back.
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { loadHealth(); if (signedIn()) refreshSession(); if (state.current && !state.dragging && !$('#dlg').open) loadBoard(); } });
  await loadProjects();
  state.current = location.hash.slice(1) || state.projects.find(p => !p.archived)?.key || null;  // never an archived one by default
  if (state.current) openProject(state.current); else renderEmpty();
  loadHealth();
  resumeAccountDraft();  // a users or tokens form that a 401 interrupted comes back with its text (TKT-246)
  setInterval(() => { if (!document.hidden) { loadHealth(); if (signedIn()) refreshSession(); } }, 30000);
  // live refresh so changes made by agents/CLI show up
  setInterval(() => {
    if (!document.hidden && maybeUpdate()) return;
    if (!document.hidden && !state.dragging && !$('#dlg').open && !/** @type {(string | undefined)[]} */ (['search', 'ftype', 'fassignee']).includes(document.activeElement?.id) && $('#picker').hidden) { loadProjects(); loadBoard(); }
    if (!document.hidden && $('#dlg').open) refreshGuideDialog();  // Help › Connect an agent ticks while open (TKT-72)
    if (!document.hidden && !state.dragging) {
      if (document.body.classList.contains('feed-open')) { if (!$('#dlg').open) loadFeed(true); }
      else loadUnread();
    }
  }, 5000);
})();

// The whole module graph loaded and ran: tell the load watchdog (static/boot.js, TKT-165).
// any: LestoBoot is boot.js's global, which this module's checker can't see (undefined under the UI tests)
/** @type {any} */ (globalThis).LestoBoot?.started();

export {};
