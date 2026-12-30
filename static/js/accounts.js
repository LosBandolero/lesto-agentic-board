// @ts-check
// Users and tokens (TKT-246, ADR-0017 §7 and §8). Three dialogs opened from the account menu (session.js):
// - Users (admins): add a user with a one-time password, change the role, disable or enable, reset the password,
//   sign the user out everywhere. Users are disabled, never deleted. The last active admin stays one: the server
//   says 409, and the page doesn't offer it either.
// - My tokens (every signed-in user): list, create (scope at most the role's), revoke; sign out other devices.
// - All tokens (admins): every token with its owner, service tokens included; revoke any, create a service token.
//
// Secrets. A token's secret and a one-time password are shown once, in a panel that keeps them only in the page's
// memory and its own element: never in the browser's storage, the address, the page title or the console.
// Closing the panel empties both. Escape and the backdrop don't close it: they show the panel's own question
// (dialog.js, data-close-guard), whose "Close without copying" then does.
//
// A 401 in the middle of an action sends the page to the login page (api.js). What was typed in a form, except
// passwords, waits in sessionStorage (this tab only) and is back in the form after signing in again.
import { state } from './state.js';
import { $, esc, fmt, plural } from './util.js';
import { ApiFailure, api, apiAll } from './api.js';
import { PASSWORD_MIN, ROLES, SCOPE_RANK, roleLabel, sentence, signedIn, userLabel } from './session.js';
import { copyText } from './onboarding.js';

/** @typedef {import('../../types/api').User} User @typedef {import('../../types/api').Token} Token */
/** @typedef {import('../../types/api').Me} Me @typedef {import('../../types/api').Scope} Scope */
/** @typedef {import('../../types/api').Role} Role */
/** What a form keeps over a trip to the login page: plain fields only, never a password or a secret. */
/** @typedef {{ kind: 'user' | 'token' | 'service', who: string, at: number, fields: Record<string, string> }} Draft */

// ---------------- rules (pure; tests/test_ui_logic.py)
/** The scope of each role (ADR-0017 §2). @type {Record<string, Scope>} */
const ROLE_SCOPE = { viewer: 'read', member: 'write', admin: 'admin' };
/** The scopes, least first: [id, label]. */
const SCOPES = [['read', 'Read: look, change nothing'], ['write', 'Write: create and change tickets'], ['admin', 'Admin: everything, users and tokens too']];
/** The scopes a token of a user with `role` may have: none above the role's own. Service tokens: 'admin'.
 * @param {string | null | undefined} role @returns {string[]} */
function scopeOptions(role) {
  const top = SCOPE_RANK[ROLE_SCOPE[role || ''] || ''] || 0;
  return SCOPES.map(s => s[0]).filter(s => SCOPE_RANK[s] <= top);
}
/** The scope a new token starts with: write where the role allows it (what an agent needs), else read.
 * @param {string | null | undefined} role */
function defaultScope(role) { return scopeOptions(role).includes('write') ? 'write' : 'read'; }

/** How long a new token lasts: [id, label, days]; 0 days is "never", for admins only. The server refuses a member's
 * or viewer's own token without an expiry or with one more than 366 days ahead (POST /me/tokens). */
const EXPIRY = /** @type {[string, string, number][]} */ ([['30', '30 days', 30], ['90', '90 days', 90], ['365', '1 year', 365], ['never', 'Never', 0]]);
const EXPIRY_DEFAULT = '365';
/** The expiry choices: "never" only for an admin. @param {boolean} admin */
function expiryOptions(admin) { return EXPIRY.filter(e => e[2] || admin).map(e => e[0]); }
/** Under the expiry choices of someone who is not an admin: why "Never" is not among them. */
const EXPIRY_HINT = 'A token of a member or viewer lasts at most one year. Create a new one when it expires.';
/** What to say in place of sending a choice this user may not make (a form kept from when they were an admin). */
const EXPIRY_REFUSED = 'Choose when the token expires: 30 days, 90 days or 1 year. Only an admin\'s token can last forever.';
/** `expires_at` for a choice: an RFC 3339 time in whole seconds, null for "never". An unknown choice is the default.
 * @param {string} choice @param {number} [now] ms @returns {string | null} */
function expiresAt(choice, now = Date.now()) {
  const e = EXPIRY.find(x => x[0] === choice) || /** @type {[string, string, number]} */ (EXPIRY.find(x => x[0] === EXPIRY_DEFAULT));
  return e[2] ? new Date(now + e[2] * 86400000).toISOString().replace(/\.\d+Z$/, 'Z') : null;
}

/** One-time passwords: 16 characters from letters and digits that can't be mistaken for each other when read
 * aloud or copied by hand (no 0 O o, 1 I l i L). 54 symbols, about 92 bits. */
const OTP_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789';
const OTP_LENGTH = 16;
/** A one-time password. `fill` fills a byte array with random bytes (crypto.getRandomValues on the page). Bytes
 * past the last whole multiple of the alphabet are thrown away, so every symbol is equally likely.
 * @param {(bytes: Uint8Array<ArrayBuffer>) => unknown} [fill] */
function generatePassword(fill = bytes => crypto.getRandomValues(bytes)) {
  const n = OTP_ALPHABET.length, limit = 256 - (256 % n), out = [];
  while (out.length < OTP_LENGTH) {
    const bytes = new Uint8Array(OTP_LENGTH * 2);
    fill(bytes);
    for (const b of bytes) if (b < limit && out.length < OTP_LENGTH) out.push(OTP_ALPHABET[b % n]);
  }
  return out.join('');
}

/** Does this token still work (not revoked, not expired)? @param {Pick<Token, 'revoked_at' | 'expires_at'>} t @param {number} [now] */
function isLive(t, now = Date.now()) { return !t.revoked_at && !(t.expires_at && Date.parse(t.expires_at) <= now); }
/** Live tokens per username (service tokens are not counted). @param {Token[]} tokens @param {number} [now]
 * @returns {Record<string, number>} */
function tokenCounts(tokens, now = Date.now()) {
  /** @type {Record<string, number>} */
  const out = {};
  for (const t of tokens) if (t.user && isLive(t, now)) out[t.user] = (out[t.user] || 0) + 1;
  return out;
}
/** The username of the only active admin, or null when there are several (or none is known).
 * @param {Pick<User, 'username' | 'role' | 'disabled'>[]} users */
function soleAdmin(users) {
  const admins = users.filter(u => u.role === 'admin' && !u.disabled);
  return admins.length === 1 ? admins[0].username : null;
}
/** @param {Pick<User, 'disabled' | 'must_change_password'>} u */
function userStatus(u) { return u.disabled ? 'Disabled' : u.must_change_password ? 'Must change password' : 'Active'; }
const SOLE_ADMIN_HINT = 'The only admin. Make another user an admin before you change or disable this one.';

/** Why a new user can't be sent: the field's name and a sentence, or null. The server checks again.
 * @param {Record<string, string>} f @returns {{ field: string, message: string } | null} */
function userProblem(f) {
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,59}$/.test(f.username || '')) return { field: 'username', message: 'A username is 1 to 60 letters, digits, dots, hyphens or underscores, and starts with a letter or digit.' };
  return passwordFieldProblem(f.password);
}
/** @param {string | undefined} password @returns {{ field: string, message: string } | null} */
function passwordFieldProblem(password) {
  return [...(password || '')].length < PASSWORD_MIN ? { field: 'password', message: `The one-time password needs at least ${PASSWORD_MIN} characters. Generate fills one in.` } : null;
}
/** A failed request as a sentence for the dialog. @param {unknown} e */
function failureText(e) {
  const f = /** @type {{ message?: string }} */ (e);
  return sentence(f?.message) || 'The request failed.';
}

// ---------------- what a form keeps over a 401 (never a password)
const DRAFT_KEY = 'lesto.accountDraft', DRAFT_MAX_AGE_MS = 30 * 60 * 1000;
/** The fields each form may keep. A field that is not named here is never written anywhere. */
const DRAFT_FIELDS = { user: ['username', 'display_name', 'role'], token: ['name', 'scope', 'expiry'], service: ['name', 'scope', 'expiry'] };
/** The draft of a form: only the fields named for its kind. @param {Draft['kind']} kind @param {Record<string, string>} f
 * @param {number} [now] @returns {Draft} */
function draftOf(kind, f, now = Date.now()) {
  return { kind, who: state.me?.user?.username || '', at: now, fields: Object.fromEntries(DRAFT_FIELDS[kind].filter(k => typeof f[k] === 'string').map(k => [k, f[k]])) };
}
/** @param {Draft} draft */
function saveDraft(draft) { try { sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft)); } catch (e) { /* no storage: nothing is kept */ } }
function dropDraft() { try { sessionStorage.removeItem(DRAFT_KEY); } catch (e) { /* nothing to drop */ } }
/** The waiting draft, once: it is removed as it is read. null when there is none, it is older than half an hour,
 * it is someone else's, or it is not what saveDraft wrote. @param {number} [now] @returns {Draft | null} */
function takeDraft(now = Date.now()) {
  /** @type {any} */  // any: whatever is in storage; checked field by field below
  let d = null;
  try { d = JSON.parse(sessionStorage.getItem(DRAFT_KEY) || 'null'); } catch (e) { d = null; }
  dropDraft();
  if (!d || typeof d !== 'object' || !Object.hasOwn(DRAFT_FIELDS, d.kind) || !d.fields || typeof d.fields !== 'object') return null;
  if (!d.who || d.who !== state.me?.user?.username || !(now - d.at >= 0 && now - d.at <= DRAFT_MAX_AGE_MS)) return null;
  return draftOf(d.kind, d.fields, d.at);
}

// ---------------- HTML (pure)
/** @param {string[]} ids @param {(string | number)[][]} labels [id, label, ...] @param {string | undefined} chosen */
function optionsHtml(ids, labels, chosen) {
  return ids.map(id => `<option value="${esc(id)}"${id === chosen ? ' selected' : ''}>${esc(labels.find(l => l[0] === id)?.[1] || id)}</option>`).join('');
}
/** @param {string} title @param {string} [back] the id of a Back button, when the view has a list to go back to */
function headHtml(title, back) {
  return `<div class="dlg-head">${back ? `<button type="button" class="ghost" id="${back}" aria-label="Back">←</button>` : ''}<strong>${esc(title)}</strong><span class="spacer"></span><button type="button" class="ghost" id="close" aria-label="Close">✕</button></div>`;
}

/** The Users list. `counts` is live tokens per username (null when they could not be read); `me` the admin
 * looking. The only active admin's role and Disable are switched off, with the reason next to them.
 * @param {User[]} users @param {Record<string, number> | null} counts @param {string | undefined} me */
function usersHtml(users, counts, me) {
  const sole = soleAdmin(users);
  return `<ul class="acct-list" id="userList">${users.map(u => {
    const name = esc(u.username), own = u.username === me, locked = u.username === sole;
    const hint = locked ? ` aria-describedby="sole-${name}"` : '';
    const n = counts ? counts[u.username] || 0 : null;
    return `<li class="acct-row${u.disabled ? ' off' : ''}" data-user="${name}">
      <div class="acct-who"><b>${esc(userLabel(u))}</b>${own ? '<span class="wf-tag">You</span>' : ''}<span class="wf-tag st-${u.disabled ? 'off' : u.must_change_password ? 'otp' : 'on'}">${userStatus(u)}</span>
        <span class="acct-sub">${name} · ${esc(roleLabel(u.role))}${n === null ? '' : ` · ${plural(n, 'token')}`}</span></div>
      <div class="acct-acts">
        <select data-act="role" aria-label="Role of ${name}"${locked ? ' disabled' : ''}${hint}>${optionsHtml(ROLES.map(r => r[0]), ROLES, u.role)}</select>
        ${own ? '' : `<button type="button" data-act="reset">Reset password</button><button type="button" data-act="signout">Sign out everywhere</button>`}
        ${u.disabled ? '<button type="button" data-act="enable">Enable</button>' : `<button type="button" class="danger" data-act="disable"${locked ? ' disabled' : ''}${hint}>Disable</button>`}
      </div>${locked ? `<p class="field-hint" id="sole-${name}">${SOLE_ADMIN_HINT}</p>` : ''}${own ? '<div class="acct-confirm" data-own-confirm role="alert" hidden></div>' : ''}
    </li>`;
  }).join('')}</ul>`;
}

/** Must the page ask before this role change? Only when an admin takes their own admin role away: they would
 * lose this very dialog. Other users' roles change at once, as any admin can put them back.
 * @param {string} name @param {string | undefined} me @param {string} role the new role */
function ownRoleNeedsConfirm(name, me, role) { return !!me && name === me && role !== 'admin'; }
/** The question in the admin's own row. @param {string} role the new role */
function ownRoleConfirmHtml(role) {
  return `<p>Make yourself ${esc(roleLabel(role).toLowerCase())}? You lose Users and All tokens, and only another admin can make you an admin again.</p>
    <div class="acct-acts"><button type="button" data-own="no">Keep admin</button><button type="button" class="danger" data-own="yes">Change my role</button></div>`;
}
/** Ask in `box` before `apply()` changes the admin's own role. "Keep admin" puts `select` back on `was`.
 * @param {HTMLElement} box @param {HTMLSelectElement} select @param {string} was @param {() => unknown} apply */
function askOwnRole(box, select, was, apply) {
  box.innerHTML = ownRoleConfirmHtml(select.value);
  box.hidden = false;
  const shut = () => { box.hidden = true; box.innerHTML = ''; };
  $('[data-own="yes"]', box).onclick = () => { shut(); apply(); };
  $('[data-own="no"]', box).onclick = () => { select.value = was; shut(); select.focus(); };
  $('[data-own="no"]', box).focus();
}

/** One token's row. `owner`: show whose it is (All tokens). @param {Token} t @param {{ owner?: boolean, now?: number }} [opts] */
function tokenRowHtml(t, { owner = false, now = Date.now() } = {}) {
  const live = isLive(t, now);
  const state_ = t.revoked_at ? `Revoked ${esc(fmt(t.revoked_at))}` : !live ? `Expired ${esc(fmt(t.expires_at))}` : t.expires_at ? `Expires ${esc(fmt(t.expires_at))}` : 'Never expires';
  return `<li class="acct-row${live ? '' : ' off'}" data-token="${t.id}">
    <div class="acct-who"><b>${esc(t.name)}</b><span class="wf-tag">${esc(t.scope)}</span>${owner ? `<span class="wf-tag">${t.user ? `User ${esc(t.user)}` : 'Service token'}</span>` : ''}
      <span class="acct-sub">Created ${esc(fmt(t.created_at))} · ${t.last_used_at ? `Last used ${esc(fmt(t.last_used_at))}` : 'Never used'} · ${state_}</span></div>
    ${live ? `<div class="acct-acts"><button type="button" class="danger" data-act="revoke" data-name="${esc(t.name)}">Revoke</button></div>` : ''}
  </li>`;
}
/** A list of tokens: the working ones, then the revoked and expired ones folded away.
 * @param {Token[]} tokens @param {{ owner?: boolean, now?: number, empty?: string }} [opts] */
function tokensHtml(tokens, { owner = false, now = Date.now(), empty = 'No tokens yet.' } = {}) {
  const live = tokens.filter(t => isLive(t, now)), gone = tokens.filter(t => !isLive(t, now));
  const row = (/** @type {Token} */ t) => tokenRowHtml(t, { owner, now });
  return `${live.length ? `<ul class="acct-list" id="tokenList">${live.map(row).join('')}</ul>` : `<p class="acct-empty">${esc(empty)}</p>`}
    ${gone.length ? `<details class="acct-gone"><summary>Revoked or expired (${gone.length})</summary><ul class="acct-list">${gone.map(row).join('')}</ul></details>` : ''}`;
}

/** The form for a new token. `role`: the caller's role for a token of their own; null for a service token, which
 * an admin creates with any scope. @param {{ role: string | null, admin: boolean, fields?: Record<string, string> }} o */
function tokenFormHtml({ role, admin, fields = {} }) {
  const service = role === null, scopes = scopeOptions(service ? 'admin' : role), expiries = expiryOptions(admin);
  const scope = scopes.includes(fields.scope) ? fields.scope : defaultScope(service ? 'admin' : role);
  const expiry = expiries.includes(fields.expiry) ? fields.expiry : EXPIRY_DEFAULT;
  return `<label for="tkName">Name</label><input id="tkName" name="name" type="text" required maxlength="100" autocomplete="off" value="${esc(fields.name || '')}" aria-describedby="tkNameHint">
    <p class="field-hint" id="tkNameHint">${service ? 'What the token acts as: it is the name on everything it does (an agent’s name, say). Not a username.' : 'A label to tell your tokens apart, for example the machine or agent that uses it.'}</p>
    <label for="tkScope">Scope</label><select id="tkScope" name="scope" aria-describedby="tkScopeHint">${optionsHtml(scopes, SCOPES, scope)}</select>
    <p class="field-hint" id="tkScopeHint">${service ? 'Give it the least it needs.' : `Your role is ${esc(roleLabel(role))}: a token of yours can do at most what you can.`}</p>
    <label for="tkExpiry">Expires after</label><select id="tkExpiry" name="expiry"${admin ? '' : ' aria-describedby="tkExpiryHint"'}>${optionsHtml(expiries, EXPIRY, expiry)}</select>${admin ? '' : `
    <p class="field-hint" id="tkExpiryHint">${EXPIRY_HINT}</p>`}`;
}

/** The one-time password field with its Generate button, for Add user and Reset password. */
function otpFieldHtml() {
  return `<label for="otp">One-time password</label>
    <div class="acct-otp"><input id="otp" name="password" type="text" required minlength="${PASSWORD_MIN}" maxlength="1024" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" aria-describedby="otpHint"><button type="button" id="otpGen">Generate</button></div>
    <p class="field-hint" id="otpHint">At least ${PASSWORD_MIN} characters. The user must change it at the first sign-in; that can’t be switched off here.</p>`;
}
/** @param {Record<string, string>} [fields] what a draft kept */
function userFormHtml(fields = {}) {
  const role = ROLES.some(r => r[0] === fields.role) ? fields.role : 'member';
  return `<label for="nuName">Username</label><input id="nuName" name="username" type="text" required maxlength="60" pattern="[A-Za-z0-9][A-Za-z0-9._\\-]{0,59}" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" value="${esc(fields.username || '')}" aria-describedby="nuNameHint">
    <p class="field-hint" id="nuNameHint">Letters, digits, dots, hyphens and underscores. It never changes.</p>
    <label for="nuDisplay">Display name</label><input id="nuDisplay" name="display_name" type="text" maxlength="100" autocomplete="off" value="${esc(fields.display_name || '')}">
    <label for="nuRole">Role</label><select id="nuRole" name="role">${optionsHtml(ROLES.map(r => r[0]), ROLES, role)}</select>
    ${otpFieldHtml()}`;
}

const TOKEN_FILE_HINT = `umask 077
mkdir -p ~/.config/lesto
cat > ~/.config/lesto/token    # paste the token, press Enter, then Ctrl-D
export LESTO_TOKEN_FILE=~/.config/lesto/token`;
/** The one-time panel around a secret. The secret itself is NOT in this HTML: showSecret() puts it into #secretValue
 * as text and takes it out again. `kind` is 'token' or 'password'.
 * @param {{ kind: 'token' | 'password', title: string, lead: string }} o */
function secretPanelHtml({ kind, title, lead }) {
  const what = kind === 'token' ? 'token' : 'one-time password';
  return `<form id="secretForm" data-close-guard>
      <div class="dlg-head"><strong>${esc(title)}</strong></div>
      <div class="dlg-body">
        <p class="acct-lead">${esc(lead)}</p>
        <pre class="snippet acct-secret" id="secretValue" tabindex="0" aria-label="The ${what}"></pre>
        <div class="acct-copy"><button type="button" id="secretCopy">Copy</button><span class="snippet-status" id="secretStatus" role="status"></span></div>
        ${kind === 'token' ? `<p class="field-hint">Keep it in a file only you can read, and point <code>LESTO_TOKEN_FILE</code> at that file:</p><pre class="snippet acct-hint">${esc(TOKEN_FILE_HINT)}</pre>` : ''}
        <div class="acct-confirm" data-close-ask role="alert" hidden><p>Close this? The ${what} is not shown again.</p>
          <div class="acct-acts"><button type="button" data-close-keep>Keep it open</button><button type="button" class="danger" id="secretClose">Close without copying</button></div></div>
      </div>
      <div class="dlg-foot"><button type="submit" class="primary" id="secretDone">Done</button></div>
    </form>`;
}

// ---------------- the one-time panel
/** Take the secret out of the panel: its element and the holder that was drawn from. @param {ParentNode | null} root
 * @param {{ value: string }} holder */
function clearSecret(root, holder) {
  holder.value = '';
  const el = root && root.querySelector('#secretValue');
  if (el) el.textContent = '';
}
/** Show `holder.value` once. Done, Escape and the backdrop all end with the secret gone from the page; then
 * `done()` draws what comes next (the list), unless the dialog was closed.
 * @param {{ kind: 'token' | 'password', title: string, lead: string }} panel @param {{ value: string }} holder
 * @param {() => unknown} done */
function showSecret(panel, holder, done) {
  const dlg = $('#dlg');
  dlg.className = '';
  dlg.innerHTML = secretPanelHtml(panel);
  const out = $('#secretValue', dlg);
  out.textContent = holder.value;
  const forget = () => { clearSecret(dlg, holder); dlg.removeEventListener('close', forget); };
  dlg.addEventListener('close', forget);
  $('#secretCopy', dlg).onclick = () => copyText(holder.value, out, $('#secretStatus', dlg), panel.kind === 'token' ? 'the token' : 'the password');
  $('#secretForm', dlg).onsubmit = (/** @type {Event} */ e) => { e.preventDefault(); forget(); done(); };
  // Escape or the backdrop showed the question (dialog.js): keep the panel, or close it for good
  $('[data-close-keep]', dlg).onclick = () => { $('[data-close-ask]', dlg).hidden = true; $('#secretCopy', dlg).focus(); };
  $('#secretClose', dlg).onclick = () => dlg.close();
  if (!dlg.open) dlg.showModal();
  $('#secretCopy', dlg).focus();  // not Done: an Enter still on its way from the form must not close the panel
}

// ---------------- shared wiring
/** Send a form's request. The draft waits in sessionStorage while the request is out: a 401 leaves for the login
 * page (api.js) and the text is still there afterwards; any other end drops it. Returns the answer, or undefined
 * after showing the failure in `err`.
 * @param {Draft | null} draft @param {() => Promise<any>} send  any: as api() @param {HTMLElement} err @param {HTMLButtonElement} go */
async function submit(draft, send, err, go) {
  err.textContent = '';
  go.disabled = true;
  if (draft) saveDraft(draft);
  try {
    const answer = await send();
    dropDraft();
    return answer === undefined ? null : answer;
  } catch (e) {
    if (e instanceof ApiFailure && e.status === 401) return undefined;  // on the way to the login page: the draft stays
    dropDraft();
    err.textContent = failureText(e);
    go.disabled = false;
    return undefined;
  }
}
/** A button that asks before it acts: the first click changes its text to the question, the second does it.
 * @param {HTMLButtonElement} b @param {string} question @returns {boolean} true when this click is the second */
function confirmed(b, question) {
  if (b.dataset.confirm) return true;
  b.dataset.confirm = '1';
  b.textContent = question;
  return false;
}
/** Wire Close and the form's own submit (Enter in a list does nothing). @param {HTMLDialogElement} dlg */
function wireClose(dlg) {
  $('#close', dlg).onclick = () => dlg.close();
  const cancel = $('#cancel', dlg);
  if (cancel) cancel.onclick = () => dlg.close();
}
/** Put an error or a note into the open list. @param {string} text @param {boolean} [bad] */
function say(text, bad = false) {
  const err = $('#acctErr'), note = $('#acctNote');
  if (err) err.textContent = bad ? text : '';
  if (note) note.textContent = bad ? '' : text;
}

// ---------------- Users (admins)
/** @param {string} [note] what just happened, said above the list */
async function usersDialog(note = '') {
  const dlg = $('#dlg'), me = state.me?.user?.username;
  /** @type {User[]} */
  let users;
  /** @type {Record<string, number> | null} */
  let counts = null;
  try {
    users = await apiAll('/users');
    try { counts = tokenCounts(await apiAll('/tokens')); } catch (e) { counts = null; }  // the list still shows without the counts
  } catch (e) { return listFailed('Users', e); }
  dlg.className = '';
  dlg.innerHTML = `
    <form id="usersForm" class="acct">
      ${headHtml('Users')}
      <div class="dlg-body">
        <p class="acct-lead">Users are disabled, never deleted: what they did keeps their name.</p>
        <div class="snippet-status" id="acctNote" role="status">${esc(note)}</div><div class="err" id="acctErr" role="alert"></div>
        ${usersHtml(users, counts, me)}
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Close</button><button type="button" class="primary" id="userAdd">Add user</button></div>
    </form>`;
  wireClose(dlg);
  $('#usersForm', dlg).onsubmit = (/** @type {Event} */ e) => e.preventDefault();
  $('#userAdd', dlg).onclick = () => addUserDialog();
  /** PATCH one user, then draw the list again. A change to this admin's own account reloads the page: what it
   * may show has changed. @param {string} name @param {object} body @param {string} done */
  const change = async (name, body, done) => {
    try { await api('PATCH', `/users/${encodeURIComponent(name)}`, body); }
    catch (e) { if (!(e instanceof ApiFailure && e.status === 401)) { await usersDialog(); say(failureText(e), true); } return; }
    if (name === me) { dlg.close(); location.reload(); return; }
    await usersDialog(done);
  };
  dlg.querySelectorAll('select[data-act="role"]').forEach((/** @type {HTMLSelectElement} */ s) => s.onchange = () => {
    const row = /** @type {HTMLElement} */ (s.closest('[data-user]')), name = /** @type {string} */ (row.dataset.user);
    const was = /** @type {User} */ (users.find(u => u.username === name)).role;
    const apply = () => change(name, { role: s.value }, `${name} is now ${roleLabel(s.value).toLowerCase()}.`);
    if (ownRoleNeedsConfirm(name, me, s.value)) askOwnRole($('[data-own-confirm]', row), s, was, apply); else apply();
  });
  dlg.querySelectorAll('button[data-act]').forEach((/** @type {HTMLButtonElement} */ b) => b.onclick = async () => {
    const name = /** @type {string} */ (/** @type {HTMLElement} */ (b.closest('[data-user]')).dataset.user), act = b.dataset.act;
    const user = /** @type {User} */ (users.find(u => u.username === name));
    if (act === 'reset') return resetPasswordDialog(user);
    if (act === 'enable') return change(name, { disabled: false }, `${name} is enabled again.`);
    if (act === 'disable') {
      if (!confirmed(b, `Disable ${name}? Their sessions end and their tokens stop.`)) return;
      return change(name, { disabled: true }, `${name} is disabled.`);
    }
    if (act === 'signout') {
      if (!confirmed(b, `Sign ${name} out on every device?`)) return;
      try { await api('DELETE', `/users/${encodeURIComponent(name)}/sessions`); }
      catch (e) { if (!(e instanceof ApiFailure && e.status === 401)) { await usersDialog(); say(failureText(e), true); } return; }
      await usersDialog(`${name} is signed out everywhere. Their tokens still work.`);
    }
  });
  if (!dlg.open) dlg.showModal();
  (note ? $('#cancel', dlg) : $('#userAdd', dlg)).focus();
}

/** @param {Record<string, string>} [fields] @param {string} [note] */
function addUserDialog(fields = {}, note = '') {
  const dlg = $('#dlg');
  dlg.className = '';
  dlg.innerHTML = `
    <form id="userForm" class="acct" novalidate>
      ${headHtml('Add user', 'back')}
      <div class="dlg-body">
        <div class="snippet-status" role="status">${esc(note)}</div>
        ${userFormHtml(fields)}
        <div class="err" id="formErr" role="alert"></div>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Cancel</button><button class="primary" type="submit" id="go">Add user</button></div>
    </form>`;
  $('#close', dlg).onclick = () => dlg.close();
  $('#back', dlg).onclick = () => usersDialog(); $('#cancel', dlg).onclick = () => usersDialog();
  $('#otpGen', dlg).onclick = () => { $('#otp', dlg).value = generatePassword(); $('#otp', dlg).focus(); };
  $('#userForm', dlg).onsubmit = async (/** @type {Event & { target: HTMLFormElement }} */ e) => {
    e.preventDefault();
    const f = /** @type {Record<string, string>} */ (Object.fromEntries(new FormData(e.target)));
    f.username = f.username.trim(); f.display_name = f.display_name.trim();
    const err = $('#formErr', dlg), problem = userProblem(f);
    if (problem) { err.textContent = problem.message; $(`[name="${problem.field}"]`, dlg).focus(); return; }
    const holder = { value: f.password };
    const body = { username: f.username, display_name: f.display_name, role: f.role, password: f.password, must_change_password: true };
    const made = await submit(draftOf('user', f), () => api('POST', '/users', body), err, $('#go', dlg));
    if (made === undefined) return;
    showSecret({ kind: 'password', title: `${f.username} is added`, lead: `Give ${f.username} this one-time password now. It is not shown again; they choose their own at the first sign-in.` },
      holder, () => usersDialog(`${f.username} is added.`));
  };
  if (!dlg.open) dlg.showModal();
  $(fields.username ? '#otp' : '#nuName', dlg).focus();
}

/** @param {User} user */
function resetPasswordDialog(user) {
  const dlg = $('#dlg'), name = user.username;
  dlg.className = '';
  dlg.innerHTML = `
    <form id="resetForm" class="acct" novalidate>
      ${headHtml(`Reset the password of ${name}`, 'back')}
      <div class="dlg-body">
        <p class="acct-lead">${esc(name)} is signed out everywhere and signs in with the one-time password below.</p>
        ${otpFieldHtml()}
        <label class="acct-check" for="revokeTokens"><input type="checkbox" id="revokeTokens" name="revoke_tokens" checked> Also revoke this user’s tokens</label>
        <p class="field-hint">Leave it ticked when the password may have leaked: a token works without the password.</p>
        <div class="err" id="formErr" role="alert"></div>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Cancel</button><button class="primary" type="submit" id="go">Reset password</button></div>
    </form>`;
  $('#close', dlg).onclick = () => dlg.close();
  $('#back', dlg).onclick = () => usersDialog(); $('#cancel', dlg).onclick = () => usersDialog();
  $('#otpGen', dlg).onclick = () => { $('#otp', dlg).value = generatePassword(); $('#otp', dlg).focus(); };
  $('#resetForm', dlg).onsubmit = async (/** @type {Event} */ e) => {
    e.preventDefault();
    const password = $('#otp', dlg).value, revoke = !!$('#revokeTokens', dlg).checked;
    const err = $('#formErr', dlg), problem = passwordFieldProblem(password);
    if (problem) { err.textContent = problem.message; $('#otp', dlg).focus(); return; }
    const holder = { value: password };
    const done = await submit(null, () => api('PATCH', `/users/${encodeURIComponent(name)}`, { password, must_change_password: true, revoke_tokens: revoke }), err, $('#go', dlg));
    if (done === undefined) return;
    const what = revoke ? 'Their sessions are ended and their tokens revoked.' : 'Their sessions are ended; their tokens still work.';
    showSecret({ kind: 'password', title: `Password of ${name} is reset`, lead: `Give ${name} this one-time password now. It is not shown again. ${what}` },
      holder, () => usersDialog(`The password of ${name} is reset.`));
  };
  if (!dlg.open) dlg.showModal();
  $('#otp', dlg).focus();
}

// ---------------- tokens: my own, and all of them (admins)
/** A list that could not be read: say so in a small dialog rather than leave the menu click without an answer.
 * A 401 is on its way to the login page. @param {string} title @param {unknown} e */
function listFailed(title, e) {
  if (e instanceof ApiFailure && e.status === 401) return;
  const dlg = $('#dlg');
  dlg.className = '';
  dlg.innerHTML = `<form class="acct">${headHtml(title)}<div class="dlg-body"><p class="err" role="alert">${esc(failureText(e))}</p></div>
    <div class="dlg-foot"><button type="button" class="primary" id="cancel">Close</button></div></form>`;
  wireClose(dlg);
  $('form', dlg).onsubmit = (/** @type {Event} */ ev) => ev.preventDefault();
  if (!dlg.open) dlg.showModal();
  $('#cancel', dlg).focus();
}
/** Wire the Revoke buttons of a drawn list. `path` gives the DELETE for a token id; `again` draws the list anew.
 * @param {HTMLDialogElement} dlg @param {(id: number) => Promise<unknown>} revoke @param {(note?: string) => unknown} again */
function wireRevoke(dlg, revoke, again) {
  /** @type {NodeListOf<HTMLButtonElement>} */ (dlg.querySelectorAll('button[data-act="revoke"]')).forEach(b => b.onclick = async () => {
    const name = b.dataset.name || '', id = +/** @type {string} */ (/** @type {HTMLElement} */ (b.closest('[data-token]')).dataset.token);
    if (!confirmed(b, `Revoke ${name}? Whatever uses it stops working.`)) return;
    try { await revoke(id); }
    catch (e) { if (!(e instanceof ApiFailure && e.status === 401)) { await again(); say(failureText(e), true); } return; }
    await again(`${name} is revoked.`);
  });
}

/** @param {string} [note] */
async function myTokensDialog(note = '') {
  const dlg = $('#dlg');
  if (!signedIn()) return;
  /** @type {Token[]} */
  let tokens;
  try { tokens = await apiAll('/me/tokens'); } catch (e) { return listFailed('My tokens', e); }
  dlg.className = '';
  dlg.innerHTML = `
    <form id="tokensForm" class="acct">
      ${headHtml('My tokens')}
      <div class="dlg-body">
        <p class="acct-lead">A token lets a script, the <code>lesto</code> command or an agent act as you, with at most your role.</p>
        <div class="snippet-status" id="acctNote" role="status">${esc(note)}</div><div class="err" id="acctErr" role="alert"></div>
        ${tokensHtml(tokens, { empty: 'You have no tokens.' })}
        <h3 class="acct-h">Signed-in devices</h3>
        <p class="field-hint">Ends every other session of yours (other browsers, phones). This one stays; tokens are not touched.</p>
        <button type="button" id="signOutOthers">Sign out other devices</button>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Close</button><button type="button" class="primary" id="tokenAdd">New token</button></div>
    </form>`;
  wireClose(dlg);
  $('#tokensForm', dlg).onsubmit = (/** @type {Event} */ e) => e.preventDefault();
  $('#tokenAdd', dlg).onclick = () => newTokenDialog(false);
  wireRevoke(dlg, id => api('DELETE', `/me/tokens/${id}`), myTokensDialog);
  $('#signOutOthers', dlg).onclick = async () => {
    try { await api('DELETE', '/me/sessions'); }
    catch (e) { if (!(e instanceof ApiFailure && e.status === 401)) say(failureText(e), true); return; }
    say('Your other devices are signed out.');
  };
  if (!dlg.open) dlg.showModal();
  (note ? $('#cancel', dlg) : $('#tokenAdd', dlg)).focus();
}

/** @param {string} [note] */
async function allTokensDialog(note = '') {
  const dlg = $('#dlg');
  /** @type {Token[]} */
  let tokens;
  try { tokens = await apiAll('/tokens'); } catch (e) { return listFailed('All tokens', e); }
  dlg.className = '';
  dlg.innerHTML = `
    <form id="tokensForm" class="acct">
      ${headHtml('All tokens')}
      <div class="dlg-body">
        <p class="acct-lead">Every token on this server. A service token acts under its own name (an agent, a script); a user’s token acts as that user.</p>
        <div class="snippet-status" id="acctNote" role="status">${esc(note)}</div><div class="err" id="acctErr" role="alert"></div>
        ${tokensHtml(tokens, { owner: true })}
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Close</button><button type="button" class="primary" id="tokenAdd">New service token</button></div>
    </form>`;
  wireClose(dlg);
  $('#tokensForm', dlg).onsubmit = (/** @type {Event} */ e) => e.preventDefault();
  $('#tokenAdd', dlg).onclick = () => newTokenDialog(true);
  wireRevoke(dlg, id => api('DELETE', `/tokens/${id}`), allTokensDialog);
  if (!dlg.open) dlg.showModal();
  (note ? $('#cancel', dlg) : $('#tokenAdd', dlg)).focus();
}

/** The form for a new token: one of the caller's own, or (`service`, admins) a service token.
 * @param {boolean} service @param {Record<string, string>} [fields] @param {string} [note] */
function newTokenDialog(service, fields = {}, note = '') {
  const dlg = $('#dlg'), me = state.me, back = service ? allTokensDialog : myTokensDialog;
  // A service token is an admin's to create. One's own goes by the role, as the server decides it.
  const admin = service ? me?.scope === 'admin' : me?.user?.role === 'admin';
  dlg.className = '';
  dlg.innerHTML = `
    <form id="tokenForm" class="acct" novalidate>
      ${headHtml(service ? 'New service token' : 'New token', 'back')}
      <div class="dlg-body">
        <div class="snippet-status" role="status">${esc(note)}</div>
        ${tokenFormHtml({ role: service ? null : me?.user?.role || null, admin, fields })}
        <div class="err" id="formErr" role="alert"></div>
      </div>
      <div class="dlg-foot"><button type="button" id="cancel">Cancel</button><button class="primary" type="submit" id="go">Create token</button></div>
    </form>`;
  $('#close', dlg).onclick = () => dlg.close();
  $('#back', dlg).onclick = () => back(); $('#cancel', dlg).onclick = () => back();
  $('#tokenForm', dlg).onsubmit = async (/** @type {Event & { target: HTMLFormElement }} */ e) => {
    e.preventDefault();
    const f = /** @type {Record<string, string>} */ (Object.fromEntries(new FormData(e.target)));
    f.name = f.name.trim();
    const err = $('#formErr', dlg);
    if (!f.name) { err.textContent = 'Give the token a name.'; $('#tkName', dlg).focus(); return; }
    if (!expiryOptions(admin).includes(f.expiry)) { err.textContent = EXPIRY_REFUSED; $('#tkExpiry', dlg).focus(); return; }
    const body = { name: f.name, scope: f.scope, expires_at: expiresAt(f.expiry) };
    const made = await submit(draftOf(service ? 'service' : 'token', f), () => service ? api('POST', '/tokens', body) : api('POST', '/me/tokens', body), err, $('#go', dlg));
    if (made === undefined) return;
    const holder = { value: String(made?.secret || '') };
    if (made) delete made.secret;  // the panel's holder is the only place it lives now
    showSecret({ kind: 'token', title: `Token ${f.name} is created`, lead: 'Copy the token now. It is not shown again: Lesto keeps only a hash of it.' },
      holder, () => back(`Token ${f.name} is created.`));
  };
  if (!dlg.open) dlg.showModal();
  $('#tkName', dlg).focus();
}

/** After signing in again: put back the form a 401 interrupted, with what was typed in it (never a password).
 * main.js calls this once the page knows who it is. True when a form was opened. */
function resumeAccountDraft() {
  if (!signedIn()) return false;
  const d = takeDraft();
  if (!d) return false;
  const note = 'You were signed out before this was saved. What you typed is back';
  if (d.kind === 'user') {
    if (state.me?.scope !== 'admin') return false;
    addUserDialog(d.fields, `${note}, except the password: generate a new one.`);
  } else if (d.kind === 'service') {
    if (state.me?.scope !== 'admin') return false;
    newTokenDialog(true, d.fields, `${note}.`);
  } else newTokenDialog(false, d.fields, `${note}.`);
  return true;
}

export {
  ROLE_SCOPE, SCOPES, scopeOptions, defaultScope, EXPIRY, EXPIRY_DEFAULT, expiryOptions, expiresAt, OTP_ALPHABET,
  OTP_LENGTH, generatePassword, isLive, tokenCounts, soleAdmin, userStatus, SOLE_ADMIN_HINT, userProblem,
  passwordFieldProblem, failureText, ownRoleNeedsConfirm, ownRoleConfirmHtml, askOwnRole, DRAFT_KEY, DRAFT_MAX_AGE_MS, DRAFT_FIELDS, draftOf, saveDraft, dropDraft,
  takeDraft, optionsHtml, headHtml, usersHtml, tokenRowHtml, tokensHtml, tokenFormHtml, otpFieldHtml, userFormHtml,
  TOKEN_FILE_HINT, secretPanelHtml, clearSecret, showSecret, submit, confirmed, wireClose, say, usersDialog,
  addUserDialog, resetPasswordDialog, listFailed, wireRevoke, myTokensDialog, allTokensDialog, newTokenDialog,
  resumeAccountDraft,
};
