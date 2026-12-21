# 0005. Multi-user as one instance per team; no multi-tenancy

- Status: Accepted
- Date: 2026-11-10
- Deciders: the owner
- Tickets: TKT-47 (decision), TKT-43 (identity epic), TKT-96 (hosted feasibility, M3)

## Context

Baton is single-user: no login, loopback-only, every browser user is `web`. The owner decided that
Baton should be multi-user (M2: about 2-5 humans plus their agents on one instance). The question was
whether that means one self-hosted instance per team, or one instance serving many isolated teams
(a `workspace_id` on every row).

## Decision

**One instance serves one team.** A team runs its own Baton process with its own SQLite file. Inside
an instance all projects belong to that team; per-project roles (TKT-89) control who can do what.
There is no `workspace_id`, tenant column or tenant routing. Multi-tenancy comes back only if a hosted
offering (TKT-96, M3) goes ahead, and then through its own ADR.

## Alternatives considered

- **Tenant column now** (`workspace_id` on projects and below). Future-proofs hosting, but every query
  gains a filter that can be forgotten, which is a data-leak risk, for a product nobody has asked to
  host yet.
- **Database per tenant inside one process.** A reasonable hosted design later; it fits this ADR
  because each tenant is still "one SQLite file".

## Consequences

- The single-process, single-file architecture (ADR-0002) stays. Scaling is "one team per instance",
  so the design target is tens of users and agents, not thousands. TKT-66 must confirm this with
  numbers and state it.
- Concurrency must hold for that target: one global write lock and a connection per request are fine
  for short write transactions at a few writes per second. The pressure point is **reads from
  polling**: each open board tab makes about 3-4 full-board requests every 5 s, and board reads are
  N+1 queries. Ten users with two tabs each is about 15 requests per second of full-board rendering.
  Cheap change detection (ETag or a change counter) should come before a push channel; see TKT-114.
- A team instance is reachable by several people over a network, so binding to loopback with Tailscale
  in front stays the default, and anything else needs tokens or accounts (ADR-0006, TKT-57).
- A future hosted offering would most likely be "many instances" (process or DB per tenant), which
  this decision keeps open.
