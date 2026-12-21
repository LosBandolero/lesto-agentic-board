# 0017. User accounts, sessions and roles

- Status: **Accepted** (approved by the owner, 2026-12-16)
- Date: 2026-12-16
- Deciders: the owner; software-architect (author); database-admin for the schema (ADR-0010 §10)
- Tickets: the "first team release" tickets of
  the open-source release plan (`docs/superpowers/specs/2026-12-16-open-source-release-architecture.md`, maintainer notes), §6
- **Supersedes the M2 half of [ADR-0006](0006-tokens-in-m1-accounts-in-m2.md)** (which only said that accounts come).
  **Amends [ADR-0004](0004-agents-as-first-class-actors.md)** (the principal becomes a user) and
  **[ADR-0009](0009-public-api-v1.md) §4** (auth modes replace "token-free mode"). All additions to v1 are additive.
- Number: 0016 is the deploy-approval ADR on the branch `tkt-232-remote-deploy-approval`, so this is 0017.

## Context

Lesto is being released as open source for teams to self-host (owner, 2026-12-16). One instance serves one team
(ADR-0005). The first public preview ships with API tokens only; accounts are the next release.

What exists: hashed, scoped, revocable tokens (`read ⊂ write ⊂ admin`); every route declares its scope and the
pipeline enforces it; every change stores `{principal, agent}`; one function, `lesto/api/v1.py:authenticate()`,
turns a request into a `RequestContext` for both APIs.

What is missing: the web app sends no credential. Where tokens are required (any non-loopback bind, so also any
container), the board cannot be used. In token-free mode everyone behind the tailnet or the proxy is the admin,
and every browser change is recorded as `web`. A team needs to know who did what and to keep a guest from deleting
a project.

Constraints: no new runtime dependency unless it earns its place (ADR-0001 as amended); one process, one thread per
connection; no outbound mail; the operator may have no identity provider; the zero-setup loopback quickstart must
keep working.

## Decision

### 1. Built-in local accounts are the first and default login

A `users` table: `username` (unique case-insensitively through `username_key`), `display_name`, `password_hash`,
`role`, `disabled_at`, `created_at`, `password_changed_at`. No email address is stored: Lesto sends no mail, so
there is no self-service reset.

OIDC and reverse-proxy header auth are **later additions behind the same seam** (`authenticate()` yields a
principal and a scope). Each needs the users and sessions decided here, and each gets its own ADR.

### 2. Three instance-wide roles, equal to the existing scopes

| Role | Scope | Can |
|---|---|---|
| `viewer` | `read` | read everything |
| `member` | `write` | tickets, comments, labels, releases, create projects |
| `admin` | `admin` | users, other people's tokens, workflows, project delete and `path`, backups, export |

Authorisation stays the route table's scope check; handlers gain no role logic. **There are no per-project roles.**
Every user sees every project of the instance.

### 3. Passwords: standard library only

- `hashlib.scrypt` with OWASP's current parameters where the interpreter has it; otherwise
  `hashlib.pbkdf2_hmac("sha256", ...)` at OWASP's iteration count. (Pythons linked against LibreSSL have no
  `scrypt`; the fallback is needed in practice.)
- The stored string names the algorithm and its parameters, so they can be raised; a hash is upgraded at the next
  successful login. Comparison is `hmac.compare_digest`.
- A semaphore caps concurrent hash computations. An unknown username costs the same time as a known one.
- Minimum length 12, no composition rules, at most 1024 bytes hashed.
- Hashes never appear in logs, errors, `GET /export` or the mirror's JSON.

### 4. Sessions: server-side rows, an HttpOnly cookie

- A `sessions` table: `token_hash` (SHA-256 of a 32-byte random id, unique: the `tokens.secret_hash` pattern),
  `user_id`, `created_at`, `last_seen_at`, `expires_at`. Read on every request, never cached, so logout, a password
  change, disabling a user and a role change apply to the next request.
- `last_seen_at` is buffered in memory and flushed inside a write the server is doing anyway, like tokens'
  `last_used_at`. A GET stays a read.
- Idle timeout 14 days, absolute lifetime 90 days, both settings. A new id at login; all of a user's sessions end
  at a password change or when the user is disabled.
- Cookie: `HttpOnly; SameSite=Lax; Path=/`, plus `Secure` and the `__Host-` prefix when `LESTO_PUBLIC_URL` is
  `https://`. `Lax`, so a link from a chat message arrives logged in.

### 5. CSRF without a token

A cookie-authenticated request that is not a GET must carry an allowed `Origin` (or `Sec-Fetch-Site: same-origin`),
else 403. Today the Origin check applies only when the header is present. Together with JSON-only writes, no CORS
grants and `SameSite=Lax`, that needs no CSRF token. Bearer requests are exempt: a token is not ambient. GETs stay
free of side effects, and a contract test asserts it.

### 6. Order of authentication, and the modes

`authenticate()`: a presented `Authorization` header is checked first and never falls back (today's rule); else the
session cookie; else token-free mode where allowed; else anonymous (401 on every route that needs a scope).

One setting, `LESTO_AUTH`:

- `none`: today's token-free mode, loopback binds only. The default **while no user exists**.
- `accounts`: the board needs a login, the API a session or a token. The default once the first user exists, and
  forced on any non-loopback bind. `LESTO_REQUIRE_TOKEN=1` remains as an alias.

An existing instance with no users behaves exactly as before.

### 7. The first admin comes from the terminal

`lesto user add --admin --local` writes straight to the database (like `lesto token --local`); `lesto setup` asks
for it too. There is **no first-run "create an admin" page and no self-registration**: whoever reached a new
instance first would own it. Admins add users and hand over a one-time password that must be changed at first
login. A locked-out admin uses `lesto user passwd --local`.

### 8. Tokens belong to users; agents stay actors

- `tokens` gains a nullable `user_id`. A user's token acts as that user, and its scope is capped by the user's role
  when the request is checked. Disabling a user disables their tokens.
- A token without a user is a **service token** (CI, a shared agent runner): its principal is its name, as today.
  Existing tokens keep working unchanged.
- `actor` stays a free-text, self-declared agent name. Agents never get accounts. The stored and returned pair
  `{principal, agent}` does not change shape.
- The web app stops sending `actor: "web"`: a browser change is `principal = user`, `agent = null`.

### 9. `people` stays what it is

`people` (revision 0005) is a notification recipient with a required Telegram chat id, not an account. `users` is a
separate table and a separate resource (`/users`). A later revision may add a nullable `people.user_id`.

### 10. API (additive to v1)

`POST /api/v1/session`, `DELETE /api/v1/session`, `GET /api/v1/me`, `POST /api/v1/me/password`,
`GET/POST/PATCH /api/v1/users` (admin). Login failures are throttled per username and per client address with
`429` + `Retry-After` (reserved in ADR-0009 §10). The client address comes from `X-Forwarded-For` only when the peer
is in `LESTO_TRUSTED_PROXIES` (default: loopback).

### 11. Schema

Revision 0006: `users`, `sessions`, `tokens.user_id`. Designed by database-admin, approved by software-architect in
the ticket, run on SQLite and PostgreSQL (ADR-0010 §10). Must-preserve rules are untouched: every write is one
`BEGIN IMMEDIATE` transaction through the Store.

## Alternatives considered

- **OIDC first.** Good for companies, but every operator would need an identity provider and the server would make
  outbound calls. It still needs users and sessions. Later, behind the same seam.
- **Reverse-proxy header auth only** (`Remote-User`). Tiny, but an instance reachable around the proxy lets anyone
  claim any name, and it gives a solo self-hoster nothing. Later, loopback-only.
- **Keep proxy basic auth plus tokens** (the preview's model). No attribution for humans and no roles: everyone
  past the proxy is the admin.
- **Stateless signed cookies (JWT).** No table, but no revocation without a table anyway, and a signing key to
  store and rotate.
- **argon2 or bcrypt.** Both need a compiled third-party wheel in every bundled Python (ADR-0013). `scrypt` is in
  the standard library and on OWASP's list.
- **Per-project roles now.** A membership filter on every list query is the "filter that can be forgotten" that
  ADR-0005 rejected for tenants. Only with real demand, and its own ADR.
- **A first-run web page that creates the admin.** Convenient, and a takeover of any instance exposed before setup.
- **Agents as accounts.** Rejected in ADR-0004; unchanged.

## Consequences

- Lesto owns password storage and brute-force defence. That makes the login throttle, the connection limits and a
  review of the board's markdown rendering (stored XSS becomes privilege escalation between roles) part of the same
  release, not follow-ups.
- No MFA and no self-service password reset. Teams that need them wait for OIDC.
- A container, which must bind a non-loopback address, becomes usable only with this ADR. Docker follows it.
- `SECURITY.md`'s threat model changes: auth bypass, privilege escalation between roles and session fixation come
  into scope.
- Snapshots and the mirror's database copies contain password hashes and session hashes. The docs must say that a
  snapshot is as sensitive as the database.
- `docs/architecture.md`, `docs/reference.md`, `docs/api-v1.md` and the OpenAPI document are updated with the
  implementation, and the contract tests cover the new routes on both databases.

## Amendments (2026-12-16, software-architect, from the review of revision 0006 on TKT-242)

These make the decision more precise; none changes what the owner approved.

- **§1, a column:** `users` also has `must_change_password` (boolean, default false). §7's one-time password
  needs an explicit state; a NULL `password_changed_at` is not overloaded for it.
- **§1, usernames:** immutable once created (`display_name` is the editable one), because the username is the
  principal text stored with every change. ASCII only: a letter or digit, then letters, digits, `.`, `_` or `-`,
  at most 60 characters. Uniqueness is case-insensitive through `username_key`. The rule lives in the service
  layer, so it can be widened without a migration.
- **§1 and §8, one namespace of principals:** a username may not equal (case-insensitively) a service token's
  principal or a reserved name (`local`, `web`, `system`, `anonymous`), and a service token may not take a
  username. Both checks run in the service layer inside the write transaction, which serialises them; there is
  no schema constraint.
- **§1 and §8, users are never deleted, only disabled.** `tokens.user_id` is therefore `NO ACTION`: neither
  `CASCADE` (history would lose its token rows) nor `SET NULL` (a user's token would silently become a service
  token). `sessions.user_id` cascades.
- **§4, sessions do not survive a restore.** Wherever the feed's epoch is rotated (startup auto-restore,
  `lesto restore`, `lesto db copy`; ADR-0009 A.4), every session row is deleted in the same step, before the
  first request is served. A snapshot must not bring back a session that was logged out, or keep one for a user
  disabled since. A restore also brings back users and tokens as they were at the snapshot; the operating guide
  says to review both after one.
- **§10, no login-attempt table.** Throttle counters are in memory and reset at a restart. User administration
  (create, disable, role change, password reset) is recorded as events, never with a password or a hash.
- **§11, the SQLite migration:** `tokens.user_id` with its named foreign key is added with
  `op.batch_alter_table` (ADR-0010 §4), so an upgraded database and a freshly created one have the same
  structure. On PostgreSQL it is a plain `ADD COLUMN`, `ADD CONSTRAINT` and `CREATE INDEX` in the revision's one
  transaction.

## Amendments (2026-12-17, from the review of the implementation on TKT-243, approved by software-architect)

- **§5, CSRF is stricter than first written.** When the browser sends `Sec-Fetch-Site`, it must be `same-origin`,
  even if the `Origin` is on the allow-list; an allowed `Origin` is the fallback only where that header is absent.
  The default allow-list has `*.ts.net`, so another site of the tailnet would pass the looser form. The same check
  applies to the login itself (`POST /api/v1/session`), with or without a Bearer token: there is no session yet,
  but the answer sets one (login CSRF). HEAD and OPTIONS count as safe, like GET.
- **§6, the database can't be asked.** While the server can't ask whether a user exists (PostgreSQL unreachable, a
  pending or failed migration), it fails closed if the instance has ever had a user, which a marker file in the
  data dir records (`users-exist`: written by the server, by `lesto user add` and by `lesto db copy`; never deleted
  automatically). An instance that never had a user stays token-free, as before.
- **§7, the terminal command is enough for now.** `lesto user add --admin --local` creates the first admin.
  `lesto setup` asking for it is a follow-up ticket, not part of the first implementation.
- **§8, a password reset does not revoke tokens.** An admin's reset ends the user's sessions only; the operating
  guide says to revoke the tokens too. A `revoke_tokens` option on `PATCH /users/{username}` is a follow-up.
- **§10, the throttle's numbers and its cost.** 5 failures per username or 20 per client address within 15 minutes,
  then `429` with `Retry-After` 30 s, doubling to at most 15 minutes. Anyone who can reach the login can therefore
  lock a known username out of it for that long; tokens are unaffected and a restart clears the counters.

## Owner decision (2026-12-16)

The owner approved this ADR as written: local accounts with three instance-wide roles as the first login, no
per-project roles, and no email (an admin resets passwords) for the first team release.
