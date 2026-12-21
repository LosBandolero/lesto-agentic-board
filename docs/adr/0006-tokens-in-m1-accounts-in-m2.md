# 0006. API tokens in M1, user accounts in M2

- Status: Accepted
- Date: 2026-11-10
- Deciders: the owner
- Tickets: TKT-47 (decision), TKT-84 (tokens, M1), TKT-85/87/88/89/90 (accounts, login, principal, roles, audit, M2)

## Context

There is no authentication today. Safety rests on binding to 127.0.0.1, Host/Origin checks and the
JSON Content-Type rule (TKT-51), and Tailscale for remote access. Strangers installing Baton will run
agents in CI or on other machines, and will put Baton on a LAN or a server. Full accounts (passwords,
sessions, CSRF tokens, login UI, roles) are a large M2 piece of work.

## Decision

- **M1: personal access tokens** (TKT-84). Random, stored only as a hash, named, scoped
  (read / write / admin), revocable, sent as `Authorization: Bearer`. The CLI and MCP server read
  `BATON_TOKEN`. Tokens are required when the server binds to anything other than loopback, and
  optional on loopback so today's zero-setup local use keeps working.
- **M2: user accounts** (TKT-85, 87): login with sessions for the web UI, then the authenticated
  principal on every change (TKT-88), per-project roles (TKT-89) and an audit log (TKT-90). In M2 a
  token belongs to a user.

## Alternatives considered

- **Accounts in M1.** Delays the community launch for a feature solo users don't need.
- **Nothing until M2, loopback only.** Leaves remote agents and CI with no safe option; users would
  expose an open API anyway.
- **One shared secret in `config.env`.** Simpler, but no revocation, no scopes, no attribution.

## Consequences

- Tokens exist in M1 **before** users exist. To avoid a breaking migration in M2, the M1 `tokens`
  table should already carry a nullable `user_id` (owner), and the token's name is the M1 principal.
  TKT-88 then fills in users without changing the token format or the header.
- New tables mean a numbered migration: TKT-68 must land before TKT-84.
- The request pipeline gains an authentication step before routing (after `Handler._refused`), and
  handlers need the principal. Today's handler signature `fn(conn, q, body, *groups)` has no request
  context, so this needs a small refactor (a request-context argument) that TKT-84 should introduce
  once for every later auth feature.
- Browser access on loopback stays token-free in M1. On a non-loopback bind in M1 the web UI needs a
  way to present a token (for example a one-time login link that sets an HttpOnly cookie) or the
  board is unusable. TKT-84 or TKT-57 must decide this explicitly.
- The public integration API (designed next) uses these same tokens; its auth model must not assume
  accounts exist.
