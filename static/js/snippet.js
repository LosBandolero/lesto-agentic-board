// @ts-check
// The CLAUDE.md block for a project's agents (TKT-73): a port of agent_snippet() in bin/lesto, which stays the
// source of truth (README.md and docs/mcp.md show its output). Pure: no DOM, no requests, no state. Rafael's ruling
// (a) on TKT-73: the text is client wording, so it is generated here and in the CLI, not by the API.
// tests/test_ui_logic.py (SnippetTests) runs both copies on the same fixtures and fails unless they match byte for
// byte, so change them together.

/** @typedef {{ key: string, name?: string, workflow?: { id?: number, name?: string } | null,
 *              statuses: { id: string, kind?: string }[] }} SnippetProject  the v1 project (getProject) */

/** The CLAUDE.md block for `project`, ending in a newline. @param {SnippetProject} project @returns {string} */
function agentSnippet(project) {
  const key = project.key, statuses = project.statuses;
  const ids = statuses.map(st => `\`${st.id}\``);
  const of = (/** @type {string[]} */ ...kinds) => statuses.filter(st => kinds.includes(st.kind ?? '')).map(st => `\`${st.id}\``);
  const waiting = of('waiting'), active = of('active'), accepted = of('finished', 'ready'), released = of('released');
  const start = (waiting.length ? waiting : ids)[0];
  const wf = (project.workflow || {}).name || 'its own';
  const lines = ['## Status tracking',
    `This project is tracked in Lesto (MCP server \`lesto\`, project key \`${key}\`). Its workflow (${wf}) is `
      + ids.join(' → ') + '.', ''];
  lines.push(`- New work goes to ${start}. File bugs with \`create_ticket\`, \`type: "bug"\`, the steps to `
    + 'reproduce and what you expected in the description.');
  if (active.length) {
    const rest = active.slice(1);
    const later = rest.length
      ? `, then ${rest.length > 1 ? rest.slice(0, -1).join(', ') + ' and ' : ''}${rest[rest.length - 1]} as it moves on`
      : '';
    lines.push(`- When you start a ticket, move it to ${active[0]}${later}.`);
  }
  if (accepted.length) lines.push(`- When the work is accepted, move it to ${accepted.join(' or ')}.`);
  if (released.length && of('ready').length) {
    lines.push(`- When the work is live, release ${of('ready').join(' and ')} with the \`release\` tool (name `
      + `it, e.g. \`v0.2\`) instead of moving tickets to ${released[0]} one by one.`);
  }
  lines.push('- Add a short comment on every move (`move_ticket` with `comment`).',
    '- Pass `actor` with your agent name (e.g. `actor: "backend-developer"`) on every create, move, '
      + 'update, comment and release, so the board credits you.',
    '- To react to the team\'s moves, call `watch_events` once without `after` and keep its `next_cursor`; '
      + 'on each later call pass it as `after`, keep the new `next_cursor`, and repeat while `has_more` is '
      + 'true. If it reports `cursor_expired`, start again without `after`.');
  return lines.join('\n') + '\n';
}

export {
  agentSnippet,
};
