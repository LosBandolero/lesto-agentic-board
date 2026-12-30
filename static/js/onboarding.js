// @ts-check
// First run (TKT-72): a three-step guide from an empty board to agents moving tickets. (1) Create a project, inline;
// (2) connect an agent: the `claude mcp add` line for how this server is installed (TKT-285) and other clients' docs; (3) the CLAUDE.md block from snippet.js
// (TKT-73). It fills the empty board while there is no project, then sits above the board of the only project until
// an agent has created a ticket or someone hides it. The Help menu (sidebar) opens it again as a dialog, next to a
// Feedback link. The step state and the HTML are pure functions (tested in tests/test_ui_logic.py); the rest wires them.
import { state } from './state.js';
import { KEYS, prefGet, prefSet } from './settings.js';
import { $, alertErr, drawer, esc } from './util.js';
import { actorName, api, loadBoardView, newIdempotencyKey } from './api.js';
import { webActor } from './session.js';
import { agentSnippet } from './snippet.js';
import { loadBoard, loadProjects, renderEmpty } from './board.js';

/** @typedef {import('../../types/api').Project} Project @typedef {import('../../types/api').Ticket} Ticket */
/** @typedef {{ id: 'project' | 'agent' | 'snippet', done: boolean }} GuideStep */
/** @typedef {'empty' | 'board' | 'dialog'} GuidePlace  where the guide is drawn: it decides the head's buttons */

// The project's home (pyproject.toml's Homepage; a test keeps them equal). These are links only, never fetched.
const REPO_URL = 'https://github.com/LosBandolero/lesto-agentic-board';
const MCP_DOCS_URL = REPO_URL + '/blob/main/docs/mcp.md';
// Other clients' setup, as headings of docs/mcp.md (a test checks each anchor still names a heading there).
const CLIENT_DOCS = /** @type {const} */ ([['Claude Desktop', 'claude-desktop'], ['Cursor', 'cursor'],
  ['VS Code', 'vs-code-github-copilot-agent-mode'], ['Any other client', 'any-other-stdio-client']]);
// Where `lesto mcp` looks by default (plain http). Host:port only: the page names no absolute URL it might fetch.
const DEFAULT_HOSTS = ['127.0.0.1:7777', 'localhost:7777'];

// What starts the MCP server (TKT-285): a package (pipx, pip, the release installer) has the `lesto` command; a
// clone of the repository has not, only its mcp_server.py. The server says which it is in GET /meta (ui.mcp).
const PACKAGE_CMD = ['lesto', 'mcp'];
const CHECKOUT_CMD = ['python3', '/path/to/lesto/mcp_server.py'];  // the placeholder docs/mcp.md uses

/** @typedef {'package' | 'checkout'} InstallKind */
/** @typedef {{ install?: string, command?: string[] }} McpInfo  GET /meta's ui.mcp; an older server has none */
/** What step 2 shows: one command when the server said how it is installed, else both kinds to choose from.
 * `remote`: the board is not on this machine's loopback, so the agent may run on another machine than the server.
 * @typedef {{ known: boolean, remote: boolean, cmds: { kind: InstallKind, line: string }[] }} McpSetup */

/** One argument for a POSIX shell: quoted only when it has to be (a clone in "My Projects"). @param {string} a */
const shArg = a => /^[\w@%+=:,./-]+$/.test(a) ? a : `'${a.replace(/'/g, `'\\''`)}'`;

/** The Claude Code line that registers the MCP server (as docs/mcp.md has it). A board served anywhere but the
 * default address adds LESTO_URL, so the agent finds this board. @param {string} [origin] location.origin
 * @param {readonly string[]} [command] what starts the MCP server */
function mcpAddLine(origin = '', command = PACKAGE_CMD) {
  const local = origin.startsWith('http:') && DEFAULT_HOSTS.includes(origin.slice('http://'.length));
  const url = origin && !local ?` -e LESTO_URL=${origin}` : '';
  return `claude mcp add --scope user lesto -e LESTO_ACTOR=claude${url} -- ${command.map(shArg).join(' ')}`;
}

/** Step 2's commands for this board. The server's own command is used when it sent one (a checkout sends its
 * path only to a signed-in reader); anything else (an older server, no path) shows both kinds.
 * @param {string} [origin] location.origin @param {McpInfo | null} [mcp] META.ui.mcp @returns {McpSetup} */
function mcpSetup(origin = '', mcp = null) {
  const remote = !!origin && !/^https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$/.test(origin);
  const cmd = Array.isArray(mcp?.command) && mcp.command.length && mcp.command.every(a => typeof a === 'string' && a) ? mcp.command : null;
  const kind = mcp?.install === 'package' || mcp?.install === 'checkout' ? mcp.install : null;
  if (cmd && kind) return { known: true, remote, cmds: [{ kind, line: mcpAddLine(origin, cmd) }] };
  return { known: false, remote, cmds: [{ kind: 'package', line: mcpAddLine(origin, PACKAGE_CMD) },
                                        { kind: 'checkout', line: mcpAddLine(origin, CHECKOUT_CMD) }] };
}

/** The command as HTML: an option (`-e`, `--scope`, `--`) never breaks across lines; long values still may.
 * @param {string} line */
function cmdHtml(line) {
  return line.split(' ').map(t => t.startsWith('-') ? `<span class="nw">${esc(t)}</span>` : esc(t)).join(' ');
}

// Step 2's fixed texts, per install kind. `which` labels a command when both are shown; `note` follows a single one.
const MCP_TEXT = /** @type {const} */ ({
  package: { which: 'If Lesto is installed as a package (pipx, pip or the release installer), which brings the <code>lesto</code> command:',
             copy: 'Copy the command for an installed package',
             note: 'If the terminal can\'t find <code>lesto</code>: run <code>pipx ensurepath</code> and open a new terminal. Started with uvx? End the line with <code>uvx lesto mcp</code>.' },
  checkout: { which: 'If Lesto runs from a clone of the repository, which has no <code>lesto</code> command. Put the clone\'s path in place of <code>/path/to/lesto</code>:',
              copy: 'Copy the command for a clone of the repository',
              note: 'This board runs from a clone of the repository, so the command names the clone\'s <code>mcp_server.py</code>. There is no <code>lesto</code> command to call.' },
});
const MCP_REMOTE = { package: 'An agent on another machine than this board\'s needs Lesto installed there too: <code>pipx install lesto</code>.',
                     checkout: 'The path is on the machine that runs this board. An agent on another machine needs Lesto there too: <code>pipx install lesto</code>, then end the line with <code>lesto mcp</code>.' };

/** Step 2's command block: the one command for this install with a note, or both kinds, each with its label.
 * The first command keeps the id guideMcp and data-copy="mcp"; a second is guideMcp1 / "mcp1". @param {McpSetup} mcp */
function mcpHtml(mcp) {
  const box = (/** @type {McpSetup['cmds'][number]} */ c, /** @type {number} */ i, /** @type {string} */ label) =>
    `<div class="gs-cmd"><code id="guideMcp${i || ''}">${cmdHtml(c.line)}</code><button type="button" class="mini" data-copy="mcp${i || ''}" aria-label="${label}">Copy</button></div>`;
  if (mcp.known) {
    const c = mcp.cmds[0];
    return `<p>Run this once in a terminal, so Claude Code can reach this board:</p>${box(c, 0, 'Copy the command')}
    <p class="gs-note">${MCP_TEXT[c.kind].note}${mcp.remote ? ' ' + MCP_REMOTE[c.kind] : ''}</p>`;
  }
  return `<p>Run one of these once in a terminal, so Claude Code can reach this board. Which one depends on how Lesto is installed:</p>
    ${mcp.cmds.map((c, i) => `<p class="gs-which">${MCP_TEXT[c.kind].which}</p>${box(c, i, MCP_TEXT[c.kind].copy)}`).join('')}`;
}

/** How many projects the steps count: the ones listed, and at least 1 while the guide is about one (an archived
 * project is open but off the list, TKT-72 QA). @param {Project | null} project @param {number} listed */
const projectCount = (project, listed) => project ? Math.max(1, listed) : listed;

/** Who made a ticket through an agent: a named agent other than the web board ('web'); a request that named no
 * agent doesn't count. The CLI's default ($USER) counts too: the server can't tell it from an agent's name.
 * @param {Pick<Ticket, 'created_by'>} t */
const agentMade = t => { const a = t.created_by?.agent; return !!a && a !== 'web'; };
/** The oldest ticket an agent created, or null. @param {Ticket[]} tickets @returns {Ticket | null} */
function firstAgentTicket(tickets) {
  return tickets.filter(agentMade).sort((a, b) => a.created_at.localeCompare(b.created_at))[0] || null;
}

/** The three steps and whether each is done. Step 3 has nothing the board can see, so it is done once its block was
 * copied in this browser, or once an agent made a ticket (the agent clearly knows the board by then).
 * @param {{ projects: number, tickets: Ticket[], copied: boolean }} s @returns {GuideStep[]} */
function guideSteps({ projects, tickets, copied }) {
  const agent = !!firstAgentTicket(tickets);
  return [{ id: 'project', done: projects > 0 }, { id: 'agent', done: agent }, { id: 'snippet', done: copied || agent }];
}

/** The guide shows on its own only on a first run: no project yet, or one project no agent has used, and nobody
 * hid it in this browser. Any other board reaches it from the Help menu.
 * @param {{ projects: number, tickets: Ticket[], dismissed: boolean, archived?: boolean }} s */
function guideAutoShows({ projects, tickets, dismissed, archived = false }) {
  return !dismissed && !archived && (projects === 0 || (projects === 1 && !firstAgentTicket(tickets)));
}

/** A project key from a name, while the key field is untouched: the words' initials ("Demo Shop" -> DS), or the
 * first four letters of one word ("Acme" -> ACME). Fits the server's rule (2-10 letters/digits, a letter first), or
 * '' when the name gives nothing usable. @param {string} name */
function suggestKey(name) {
  const words = name.toUpperCase().normalize('NFD').replace(/[^A-Z0-9\s]/g, '').split(/\s+/).filter(Boolean);
  const key = (words.length > 1 ? words.map(w => w[0]).join('') : words[0] || '').slice(0, words.length > 1 ? 10 : 4);
  return /^[A-Z][A-Z0-9]{1,9}$/.test(key) ? key : '';
}

/** The GitHub new-issue page, with the version and build in the body for a bug report.
 * @param {{ version?: string, build?: string } | null} meta */
function feedbackUrl(meta) {
  const ver = meta?.version ? `Lesto ${meta.version}${meta.build ? ` (build ${meta.build})` : ''}` : '';
  return `${REPO_URL}/issues/new` + (ver ? '?body=' + encodeURIComponent(`\n\n---\n${ver}`) : '');
}

/** The Help menu's items: the guide, the agent docs, and Feedback. @param {ReturnType<typeof feedbackUrl>} feedback */
function helpMenuHtml(feedback) {
  return `<button type="button" role="menuitem" id="helpGuide">Connect an agent</button>
    <a role="menuitem" href="${esc(MCP_DOCS_URL)}" target="_blank" rel="noopener">Agent setup docs ↗</a>
    <a role="menuitem" href="${esc(feedback)}" target="_blank" rel="noopener" id="helpFeedback">Feedback ↗</a>`;
}

/** The guide. `project` is the one the steps are about (its CLAUDE.md block); `agentTicket` the first one an agent
 * made, if any. Pure: no DOM, no requests.
 * @param {{ steps: GuideStep[], place: GuidePlace, project: Project | null, mcp: McpSetup, snippet: string,
 *           agentTicket?: Ticket | null }} g */
function guideHtml({ steps, place, project, mcp, snippet, agentTicket = null }) {
  const done = steps.filter(s => s.done).length;
  const [s1, s2, s3] = steps;
  const tick = (/** @type {GuideStep} */ s, /** @type {number} */ n) =>
    `<span class="gs-tick" aria-hidden="true">${s.done ? '✓' : n}</span>`;
  const status = (/** @type {GuideStep} */ s) => `<span class="gs-state">${s.done ? 'Done' : 'To do'}</span>`;
  const step = (/** @type {GuideStep} */ s, /** @type {number} */ n, /** @type {string} */ title, /** @type {string} */ body) =>
    `<li class="gs ${s.done ? 'done' : 'todo'}" data-step="${s.id}">${tick(s, n)}<div class="gs-body"><h3>${title} ${status(s)}</h3>${body}</div></li>`;
  const projectBody = s1.done && project
    ? `<p><b>${esc(project.key)}</b> · ${esc(project.name)} is ready.${place === 'empty' ? ` <button type="button" class="mini" id="guideOpen" data-key="${esc(project.key)}">Open its board</button>` : ''}</p>`
    : s1.done ? '<p>You have a project.</p>'
    : `<form id="guideForm" class="gs-form" novalidate>
        <div class="gs-fields">
          <div><label for="guideName">Name</label><input id="guideName" name="name" required placeholder="Demo" autocomplete="off"></div>
          <div><label for="guideKey">Key (ticket prefix)</label><input id="guideKey" name="key" required placeholder="DEMO" autocomplete="off" autocapitalize="characters" spellcheck="false" style="text-transform:uppercase"></div>
        </div>
        <label for="guidePath">Repository path (optional)</label><input id="guidePath" name="path" placeholder="/path/to/repo" autocomplete="off" spellcheck="false">
        <p class="gs-note">The key starts every ticket, e.g. <code>DEMO-1</code>. The path lets the board find your agents' names.</p>
        <div class="err" id="guideErr" role="alert"></div>
        <button type="submit" class="primary">Create project</button>
      </form>`;
  const links = CLIENT_DOCS.map(([name, anchor]) => `<a href="${esc(MCP_DOCS_URL + '#' + anchor)}" target="_blank" rel="noopener">${name}</a>`).join(' · ');
  const agentBody = `${agentTicket ? `<p class="gs-ok"><b>${esc(actorName(agentTicket.created_by))}</b> created ${esc(agentTicket.key)}. Your agent is connected.</p>` : ''}
    ${mcpHtml(mcp)}
    <p class="gs-links">Other clients: ${links}</p>
    ${agentTicket ? '' : '<p class="gs-note">Ticked when an agent creates its first ticket here.</p>'}`;
  const snippetBody = project
    ? `<p>Paste this block into <code>CLAUDE.md</code> in ${esc(project.key)}'s repository (or each agent's instructions), so agents file their work here and follow its workflow.</p>
      <details class="gs-snippet"><summary>Show the text</summary><pre class="snippet" id="guideSnippet" tabindex="0" aria-label="CLAUDE.md instructions">${esc(snippet)}</pre></details>
      <button type="button" class="mini" data-copy="snippet">Copy CLAUDE.md block</button>`
    : '<p class="gs-note">Create a project first: the block names its key and workflow.</p>';
  const head = place === 'dialog'
    ? `<div class="dlg-head"><strong>Connect an agent</strong><span class="guide-count">${done} of 3 done</span><span class="spacer"></span><button type="button" class="ghost" id="close" aria-label="Close">✕</button></div>`
    : `<div class="guide-head">${place === 'empty' ? '<button type="button" class="ghost menu-btn" id="guideMenuBtn" title="Projects and help" aria-label="Projects and help">☰</button>' : ''}<h2 id="guideTitle" tabindex="-1">Get your agents on the board</h2><span class="guide-count">${done} of 3 done</span><span class="spacer"></span><button type="button" class="ghost" id="guideHide" title="Hide this guide (Help › Connect an agent brings it back)">Hide</button></div>`;
  const steps3 = `<ol class="gs-list">${step(s1, 1, 'Create a project', projectBody)}${step(s2, 2, 'Connect your agent', agentBody)}${step(s3, 3, 'Tell your agents about the board', snippetBody)}</ol>
    <div class="gs-status" id="guideStatus" role="status" aria-live="polite"></div>`;
  return place === 'dialog'
    ? `<div id="guideDlg" class="guide in-dialog dlg-wrap" data-project="${esc(project?.key ?? '')}">${head}<div class="dlg-body">${steps3}</div></div>`
    : `<section class="guide on-${place}" aria-labelledby="guideTitle">${head}
        <p class="guide-lede">${place === 'empty' ? 'Lesto is a board your AI agents work on. Three steps and they are moving tickets.' : 'Two more steps and your agents are moving tickets here.'}</p>${steps3}</section>`;
}

// ---- wiring ----------------------------------------------------------------------------------------------------

const dismissed = () => prefGet(KEYS.guide()) === 'hidden';
/** @param {string | null} key */
const copiedFor = key => !!key && prefGet(KEYS.snippetCopied(key)) === '1';
/** @param {string} key */
function markCopied(key) { prefSet(KEYS.snippetCopied(key), '1'); }
const boardTickets = () => state.boardData ? state.boardData.columns.flatMap(c => c.tickets) : [];

/** Everything guideHtml needs, for `project` (or none) and its tickets. @param {Project | null} project
 * @param {Ticket[]} tickets @param {GuidePlace} place */
function guideModel(project, tickets, place) {
  return { place, project, tickets, mcp: mcpSetup(location.origin, state.META?.ui?.mcp), snippet: project ? agentSnippet(project) : '',
           steps: guideSteps({ projects: projectCount(project, state.projects.length), tickets, copied: copiedFor(project?.key ?? null) }),
           agentTicket: firstAgentTicket(tickets) };
}

/** Copy `text`; where the clipboard API is missing (plain HTTP) or says no, select `el` for Cmd/Ctrl+C.
 * @param {string} text @param {Element | null} el @param {Element} status @param {string} what */
async function copyText(text, el, status, what) {
  try {
    if (!navigator.clipboard) throw new Error('no clipboard');
    await navigator.clipboard.writeText(text);
    status.textContent = `Copied ${what}.`;
    return true;
  } catch (e) {
    if (el) { if (el.closest('details')) /** @type {HTMLDetailsElement} */ (el.closest('details')).open = true; getSelection()?.selectAllChildren(el); }
    status.textContent = 'Could not copy here. The text is selected: press Cmd+C or Ctrl+C.';
    return false;
  }
}

/** Wire a drawn guide. `redraw` draws it again (after a tick changes or it is hidden).
 * @param {HTMLElement} root @param {ReturnType<typeof guideModel>} m @param {() => void} redraw */
function wireGuide(root, m, redraw) {
  const status = $('#guideStatus', root);
  const form = $('#guideForm', root);
  if (form) {
    const name = $('#guideName', form), key = $('#guideKey', form);
    let keyTyped = false;  // someone typed a key: the name stops suggesting one
    const idem = newIdempotencyKey();  // one per form: a double submit creates one project
    key.oninput = () => { keyTyped = !!key.value; };
    name.oninput = () => { if (!keyTyped) key.value = suggestKey(name.value); };
    form.onsubmit = async (/** @type {Event} */ e) => {
      e.preventDefault();
      const f = Object.fromEntries(new FormData(form));
      /** @type {Project} */
      let np;
      try { np = await api('POST', '/projects', { key: String(f.key || '').trim().toUpperCase(), name: String(f.name || '').trim(), path: String(f.path || '').trim(), actor: webActor() }, { idempotencyKey: idem }); }
      catch (err) { $('#guideErr', form).textContent = /** @type {Error} */ (err).message; return; }
      state.current = np.key; location.hash = np.key;
      await loadProjects(); loadBoard();  // the board draws the guide again, with steps 2 and 3 next
    };
  }
  if ($('#guideMenuBtn', root)) $('#guideMenuBtn', root).onclick = () => drawer(true);  // phones: the drawer has Help
  if ($('#guideOpen', root)) $('#guideOpen', root).onclick = () => { location.hash = $('#guideOpen', root).dataset.key; };
  root.querySelectorAll('[data-copy]').forEach(b => /** @type {HTMLElement} */ (b).onclick = async () => {
    const what = /** @type {HTMLElement} */ (b).dataset.copy || '';
    if (what.startsWith('mcp')) {  // "mcp", or "mcp1" for the second command when both kinds are shown
      const n = what.slice(3);
      return copyText(m.mcp.cmds[Number(n)].line, $('#guideMcp' + n, root), status, 'the command');
    }
    const ok = await copyText(m.snippet, $('#guideSnippet', root), status, 'the CLAUDE.md block');
    if (!ok || !m.project) return;
    markCopied(m.project.key);
    if (!m.steps[2].done) { redraw(); $('#guideStatus', root).textContent = 'Copied the CLAUDE.md block.'; }  // tick step 3
  });
  if ($('#guideHide', root)) $('#guideHide', root).onclick = () => { prefSet(KEYS.guide(), 'hidden'); redraw(); };
}

// The empty board (no project yet): the guide fills #main. The 5 s refresh calls renderEmpty again and again, so an
// unchanged guide is left alone: what someone is typing into the form survives.
/** True when the guide took the empty board (renderEmpty draws nothing else then). */
function emptyGuide() {
  if (state.projects.length || dismissed()) return false;
  const m = guideModel(null, [], 'empty'), html = `<div class="guide-wrap">${guideHtml(m)}</div>`;
  const main = $('#main');
  if (main.dataset.guide === html && $('.guide-wrap', main)) return true;
  main.innerHTML = html; main.dataset.guide = html;
  wireGuide(main, m, renderEmpty);
  return true;
}

// Above the board of a first project: renderBoard leaves #guideSlot for it and calls this. A tick or Hide redraws
// only the slot, not the board.
function boardGuide() {
  const slot = $('#guideSlot'), project = state.boardData?.project;
  if (!slot || !project) return;
  const tickets = boardTickets();
  if (!guideAutoShows({ projects: state.projects.length, tickets, dismissed: dismissed(), archived: !!project.archived })) { slot.innerHTML = ''; return; }
  const m = guideModel(project, tickets, 'board');
  slot.innerHTML = guideHtml(m);
  wireGuide(slot, m, boardGuide);
}

// Help › Connect an agent: the guide as a dialog for the open project (or the first one), with that project's
// tickets fetched fresh; the 5 s refresh calls refreshGuideDialog while it is open. With no project at all, the empty
// board shows the guide again in place, and focus goes to its title.
/** What, if it changed, redraws the open dialog. @param {ReturnType<typeof guideModel>} m */
const guideSignature = m => JSON.stringify([m.steps.map(st => st.done), m.agentTicket?.key ?? null]);
/** @param {ReturnType<typeof guideModel>} m */
function drawGuideDialog(m) {
  const dlg = $('#dlg'), focused = document.activeElement?.closest?.('#dlg') ? document.activeElement : null;
  const again = focused && (focused.id || /** @type {HTMLElement} */ (focused).dataset?.copy);
  dlg.className = '';
  dlg.innerHTML = guideHtml(m);
  $('#guideDlg', dlg).dataset.sig = guideSignature(m);
  $('#close', dlg).onclick = () => dlg.close();
  wireGuide(dlg, m, () => drawGuideDialog(guideModel(m.project, m.tickets, 'dialog')));
  if (again) (dlg.querySelector(`#${again}`) || dlg.querySelector(`[data-copy="${again}"]`) || $('#close', dlg)).focus();
}
async function refreshGuideDialog() {
  const box = $('#guideDlg');
  if (!box || !$('#dlg').open) return;
  const key = box.dataset.project;
  /** @type {import('../../types/api').BoardView} */
  let board;
  try { board = await loadBoardView(key); }
  catch (e) { return; }  // the server is away: the next tick asks again
  const now = $('#guideDlg');
  if (!now || now.dataset.project !== key || !$('#dlg').open) return;  // closed or replaced meanwhile
  const m = guideModel(board.project, board.columns.flatMap(c => c.tickets), 'dialog');
  if (guideSignature(m) !== now.dataset.sig) drawGuideDialog(m);
}
function guideDialog() {
  const project = state.boardData?.project && state.boardData.project.key === state.current ? state.boardData.project
    : state.projects.find(p => p.key === state.current) || state.projects[0] || null;
  if (!project) {
    prefSet(KEYS.guide(), ''); $('#main').dataset.guide = ''; renderEmpty();
    $('#guideTitle')?.focus();
    return;
  }
  const dlg = $('#dlg');
  const tickets = project.key === state.boardData?.project?.key ? boardTickets() : [];
  try { drawGuideDialog(guideModel(project, tickets, 'dialog')); } catch (e) { return alertErr(/** @type {Error} */ (e)); }
  if (!dlg.open) dlg.showModal();
  $('#close', dlg).focus();
  refreshGuideDialog();  // the ticks from the server, not from the last board drawn
}

// The Help menu under the sidebar's buttons: Connect an agent, the docs, Feedback.
/** Close the menu; with `refocus` (Escape) focus goes back to the Help button. True when it was open.
 * @param {boolean} [refocus] */
function closeHelpMenu(refocus = false) {
  const menu = $('#helpMenu');
  if (!menu || menu.hidden) return false;
  menu.hidden = true;
  $('#helpBtn')?.setAttribute('aria-expanded', 'false');
  if (refocus) $('#helpBtn')?.focus();
  return true;
}
function toggleHelpMenu() {
  const menu = $('#helpMenu'), btn = $('#helpBtn');
  if (!menu.hidden) { closeHelpMenu(); return; }
  menu.innerHTML = helpMenuHtml(feedbackUrl(state.META));
  const r = btn.getBoundingClientRect();
  menu.style.left = `${Math.round(r.right + 8)}px`;
  menu.style.bottom = `${Math.round(innerHeight - r.bottom)}px`;
  menu.hidden = false;
  btn.setAttribute('aria-expanded', 'true');
  $('#helpGuide', menu).onclick = () => { closeHelpMenu(); drawer(false); guideDialog(); };
  menu.querySelectorAll('a').forEach((/** @type {HTMLElement} */ a) => a.addEventListener('click', () => closeHelpMenu()));
  $('#helpGuide', menu).focus();
}
function wireHelpMenu() {
  $('#helpBtn').onclick = (/** @type {Event} */ e) => { e.stopPropagation(); toggleHelpMenu(); };
  document.addEventListener('click', e => { const menu = $('#helpMenu'); if (menu && !menu.hidden && !menu.contains(/** @type {Node} */ (e.target))) closeHelpMenu(); });
}

export {
  REPO_URL, MCP_DOCS_URL, CLIENT_DOCS, mcpAddLine, mcpSetup, mcpHtml, cmdHtml, projectCount, guideSignature, refreshGuideDialog, agentMade, firstAgentTicket, guideSteps, guideAutoShows, suggestKey,
  feedbackUrl, helpMenuHtml, guideHtml, emptyGuide, boardGuide, guideDialog, closeHelpMenu, wireHelpMenu, copyText,
};
