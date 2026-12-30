# 0004. Agents are first-class actors, named per call with `actor`

- Status: Accepted (recorded 2026-11-10)
- Deciders: the owner
- Tickets: TKT-26 (agent names and faces), TKT-33 (per-call actor), TKT-88 (future: principal + agent)

## Context

Baton's users are mostly AI agents: a Claude Code session spawns several subagents (developer, QA,
PM...) that all move tickets. The board is only useful if it says which agent did what. All subagents
in a Claude Code session share **one** MCP server process, so an environment variable
(`BATON_ACTOR`) cannot tell them apart.

## Decision

- Every write in the REST API accepts an `actor` string (`author` for comments). It is stored with the
  change: `history.actor`, `comments.author`, `tickets.created_by`, `releases.created_by`.
- Every MCP write tool (`create_ticket`, `update_ticket`, `move_ticket`, `add_comment`, `release`) has
  an `actor` argument; agents pass their agent-file name (`senior-developer-a`). Missing means
  `BATON_ACTOR` (default `claude`). The CLI takes `--as`.
- An actor is just a string: agents are not accounts and need no registration. Display names, roles
  and looks come from the project's `.claude/agents/*.md` files (`agent_names`), so the stored value
  stays the stable slug.
- `assignee` is also a free-text actor name, so a ticket can be assigned to an agent.

## Alternatives considered

- **One MCP process per agent, each with its own `BATON_ACTOR`.** Not possible: the MCP client owns
  process creation.
- **Agents as user accounts.** Heavy (credentials per agent) and wrong: agents act for a human.
- **No attribution.** Loses the main thing that sets Baton apart.

## Consequences

- Attribution is self-declared and unverified. Anyone who can reach the API can write as anyone. This
  is acceptable while the instance is single-user on loopback, and **not** once it is multi-user.
- The decided path (ADR-0006, TKT-88) keeps `actor` but demotes it: the server records the
  authenticated **principal** (user or token owner) and keeps the client's `actor` as the **agent**
  acting for that principal. The pair (principal, agent) is the identity of a change. The REST and MCP
  contract for `actor` stays the same, so agents need no changes.
- History rows today hold only `actor`. Adding `principal` needs a migration (TKT-68 first) and the
  UI must show both.
- Humans in the web UI are all `web` today. With accounts they become their user name.

Note (2026-12-29, TKT-320): "the UI must show both" is now the rule wherever a name is shown. A person's agent
shows as "user via agent"; an agent on a service token shows under its own name with a mark for the token (and
as "token via name" if it names a user or another service token); on an instance without accounts the agent shows alone,
as this ADR described. See ADR-0017, "who is shown".
