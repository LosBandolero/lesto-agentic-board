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
`GET/POST/PATCH /api/v1/users` (admin). Login failures are throttled with `429` + `Retry-After` (reserved in
ADR-0009 §10): per username and client address together, per client address, and per username in a slow lane that
never locks (the amendment of 2026-12-28 below; the first version counted per username alone). The client address
comes from `X-Forwarded-For` only when the peer is in `LESTO_TRUSTED_PROXIES` (default: loopback).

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
- **§10, the throttle's numbers and its cost.** Superseded by the amendment of 2026-12-28 below. As first built:
  5 failures per username or 20 per client address within 15 minutes, then `429` with `Retry-After` 30 s, doubling
  to at most 15 minutes, so anyone who could reach the login could lock a known username out of it for that long.

## Amendment (2026-12-28, TKT-294, designed by software-architect): §10, a stranger cannot lock a username out

Lesto is to run on a public URL (owner, 2026-12-28). There the username key above is a way to keep a known person
(`admin`) out of the login for as long as someone cares to send five wrong passwords every quarter of an hour. §10's
throttle is replaced by three keys. All are in memory as before: a restart clears them, and nobody outside can
cause one.

1. **Pair (username key, client address).** 5 failures within 15 minutes: `429`, `Retry-After` 30 s, doubling with
   each further failure to at most 15 minutes. This is the only key that can stop the right person, and only from
   the address the failures came from. A success from that address clears it.
2. **Address** (all usernames, existing or not). 20 failures within 15 minutes: the same wait.
3. **Username, the slow lane.** While more than 10 failed password checks for one username key, from any address,
   lie within the last 60 seconds, further checks for that name are answered `429` with a `Retry-After` of at
   most 10 seconds: the wait ends 10 seconds after the newest counted failure, and `Retry-After` says exactly
   how long that is (TKT-324, 2026-12-29; as first built the wait ran from the oldest of the last 11 failures,
   so it lasted about a minute while `Retry-After` said 10). A refused check is not counted. It never doubles
   and never becomes a long lock. It bounds guessing at one name to no more than about 16 passwords a minute
   (the 11 that turn the lane on, then one more every 10 seconds while it stays on; about 11 a minute when kept
   up) however many addresses the guesser has, and keeps that guessing off the hash semaphore
   (`LESTO_HASH_CONCURRENCY`). The lane ends the moment fewer than 11 failures lie in the last 60 seconds. A
   caller skips the slow lane (and, item 4, the address limit) when
   - the request carries a valid **device cookie** for that username, or
   - its client address is in **`LESTO_LOGIN_ALLOW`** (comma-separated addresses or CIDR networks; default
     empty; meant for an office or a VPN exit).
4. The pair limit applies to everyone. The address limit applies to everyone except a caller with a valid device
   cookie for the submitted name or an address in `LESTO_LOGIN_ALLOW`, and failures of such a caller are not
   charged to the address (TKT-325, 2026-12-29, owner's decision of the same day; as first built both limits
   applied to everyone, so twenty failed logins from a shared address shut out every browser behind it). Such a
   caller's failures still count for the pair and for the slow lane.

**A shared address.** People behind one address (an office NAT, a guest wifi, a VPN exit, a carrier NAT) share its
address limit. Anyone among them, or one script, can reach it with twenty failed logins, and keep it there. A
browser that has signed in as a user before still signs in as that user, and its own mistyped passwords do not
count towards the address. Password stuffing from the address is refused as before: a request is let past the
address limit only with a valid device cookie for the very name it submits, and a guesser has none for the names it
tries. **Not solved:** a new device behind a blocked shared address (a colleague's first login, a browser whose
cookies were cleared) is refused for as long as the block lasts: 30 seconds, doubling to 15 minutes while the
failures go on. The ways through are to wait, or for the admin to put a known office or VPN address in
`LESTO_LOGIN_ALLOW`, which lifts the address limit for it (the pair limit stays; from such an address only the pair
limit bounds guessing, so list only networks you trust).

**The device cookie.** `__Host-lesto_dev` (`lesto_dev` where the cookie is not `Secure`), value
`v1.<username key>.<issued unix>.<hex HMAC-SHA256(key, "v1." + username key + "." + issued)>`, `HttpOnly`,
`SameSite=Lax`, `Path=/`, `Secure` under an https `LESTO_PUBLIC_URL`, `Max-Age` 400 days. It is set at every
successful login, after the session cookie, and is not cleared at logout. The server also refuses one issued more
than 400 days ago. The HMAC key is 32 random bytes in `<data dir>/device.key`, created at the first successful
login with mode 0600 (written to a temporary file beside it, fsync'd, then hard-linked to the name, which fails if
the name exists: the file appears whole or not at all, also across a crash or a power cut), read at each use, never in the database, a snapshot, the mirror or an export.
Deleting the file makes every device cookie count as no cookie; the next login makes a new key. A file that is not
a 32-byte key is left alone and logins go on without device cookies (one log line per login says so). The cookie
only exempts a caller from the slow lane and the address limit, and only for the username it was issued to: it is
checked (HMAC, compared in constant time, then its age) before anything is exempted, and a cookie for one name
does nothing for a try at another. It never replaces the password check, so it is not an authentication factor
and needs no revocation: with a stolen one a guesser is back to the pair limit, 5 failures per address for that
one name and then the doubling wait. A request with a cookie that is not valid is answered exactly like one with
no cookie.

**No user enumeration.** A name is counted under the key of what was submitted, whether or not such a user exists,
in all three keys, and the `429` is the same: code `rate_limited`, one message
(`Too many sign-in attempts. Try again in 30 s.`; `password attempts` for `POST /me/password`) and `Retry-After`.
The login page shows the server's message as it is (this is also TKT-260). Memory stays bounded by the throttle's
entry cap; when it is full, keys that are not blocked go first.

**`POST /me/password`** counts a wrong current password under the same three keys, with the caller's username and
client address.

**Signals.** When a key crosses its limit, the throttle hands one signal to the events writer of TKT-248
(`account.login_burst`: which key, the username key, the address, the count; never a password): at most one per
key per 15 minutes and 20 an hour in all, so a flood of guesses cannot grow the log or the database. Until TKT-248
lands, the signal is one `login burst: ...` line in the log; an unknown username is named there by its first two
characters only, like a failed login.

**What is left (also in SECURITY.md).** Someone who keeps up more than 10 wrong passwords a minute for one username,
from several addresses, slows that person's login **from a device that has never signed in as them and is not on
an allowed address**: such a try is answered `429` with a wait of at most 10 seconds after the latest wrong guess,
and every further guess starts those 10 seconds again, so while the flood lasts such a try is refused almost every
time (accepted by the owner, 2026-12-29, TKT-324). Existing sessions, API tokens, devices that hold the cookie and
allowed addresses are not affected, and 10 seconds after the last wrong guess nobody waits. The guesser gets no
more than about 16 password checks a minute for that name. It is visible (the signal above). The way through at once: sign in from a device that has the cookie, or
the admin adds the person's address to `LESTO_LOGIN_ALLOW`. Multi-factor login would not remove this and is not
part of it. Not solved here: the hash semaphore beyond the slow lane and the address cap (TKT-258, see the
amendment of 2026-12-29), and rate
limits of the API (TKT-111).

No schema change: the key is a file, the counters are memory. The numbers are constants of
`lesto.accounts.LoginThrottle`; the one new setting is `LESTO_LOGIN_ALLOW`.

## Amendment (2026-12-28, TKT-295, design by software-architect in the ticket)

- **§10, own tokens and sessions.** §8 says every user can create and revoke their own tokens; until now the token
  routes needed the admin scope. Added, all additive to v1 (ADR-0009 §9):
  - `GET /api/v1/me/tokens`, `POST /api/v1/me/tokens`, `DELETE /api/v1/me/tokens/{id}` (scope `read`, so every
    role). They act for the caller as a user; a service token or token-free mode is `409 conflict`. The new token's
    scope may not exceed the scope of the caller's role, read inside the write. **Only a login session may create a
    token** (`403 session_required`, a new error code in ADR-0009 §5): a stolen token must not be able to mint more
    tokens. A token may list and revoke its user's tokens, itself included. Another user's token id is `404`.
    Limits: at most 20 live (not revoked, not expired) tokens per user (`LESTO_MAX_TOKENS_PER_USER`), a name of 1
    to 100 characters that is unique among the user's live tokens, an expiry at most 3650 days ahead or none. The
    admin route `POST /api/v1/tokens` is not limited.
    Expiry by role (TKT-318, 2026-12-29, owner-approved): "or none", and the 3650 days, are an admin's. A member or
    viewer must send `expires_at`, at most 366 days ahead (`400 validation_failed`, code `required` or
    `invalid_value`); the role is the one read inside the write, next to the scope check. Existing tokens and
    `POST /api/v1/tokens` are untouched.
    Dead tokens (TKT-326, 2026-12-29): `POST /api/v1/me/tokens` deletes, in its own write transaction, the caller's
    revoked and expired tokens beyond the newest 20 by id (`TokensRepo.prune_dead`), so a user has at most 20
    live + 20 dead rows after a create and the lists show the 20 most recent dead tokens. Events are not pruned
    (ADR-0009 O4): `account.token_created` and `account.token_revoked` are the history of a deleted row. Service
    tokens are never deleted. No schema change, no index (`ix_tokens_user_id`, revision 0006).
  - `GET /api/v1/tokens?user=NAME` (admin): one user's tokens.
  - `DELETE /api/v1/me/sessions` (a session only): ends the caller's other sessions. `DELETE
    /api/v1/users/{username}/sessions` (admin): ends all sessions of a user. Neither touches tokens.
  - No schema change (`tokens.user_id` is revision 0006) and no new query: the routes use the repositories' reads.
  - These changes write a line to `server.log` (who, which token id, how many sessions; never a secret or a hash).
    The account events are TKT-248.

## Amendment (2026-12-28, TKT-256, design by software-architect in the ticket)

- **§8, a password reset can revoke the user's tokens.** This replaces the note of 2026-12-17 ("a password reset
  does not revoke tokens"). `PATCH /api/v1/users/{username}` accepts `revoke_tokens` (boolean, default false: v1
  behaviour is unchanged), valid only together with `password`. When true, every token whose owner is that user is
  revoked in the same write transaction as the password change and the end of the sessions, so either all three
  happen or none. Service tokens have no owner and are untouched. At the terminal:
  `lesto user passwd NAME --local --revoke-tokens`. The board (TKT-246) sends true by default. The count of revoked
  tokens goes to `server.log`, and to the `account.password_reset` event once TKT-248 adds it; never a token.
  A user's own password change (`POST /api/v1/me/password`) still leaves their tokens alone.

## Amendment (2026-12-28, TKT-296, designed by software-architect in the on-prem plan)

- **§6, a public name fails closed.** "The default is `none` while no user exists" had a hole: behind a reverse
  proxy on the same machine every visitor arrives from 127.0.0.1, so a fresh instance with a public name was
  token-free for anyone who found its address until the first user was created. The default now depends on
  `LESTO_PUBLIC_URL`:
  - unset, a loopback host (`localhost`, `*.localhost`, a loopback address, written literally) or a tailnet host
    (`*.ts.net`): unchanged, `none` while no user exists;
  - any other host (a domain, a LAN name, a LAN or public address), or a value that is not an http(s) URL with a
    host: `accounts` from the first start, before any user exists.
  The host is judged as written and never resolved: a server's own public name often resolves to 127.0.0.1 on
  that server. `LESTO_AUTH=none` together with a public name is a configuration error: the server stops before
  the bind with a message (it is a mistake, not a mode). `LESTO_AUTH=accounts` and `LESTO_REQUIRE_TOKEN=1` mean
  what they meant.
- **§6, the tailnet case is unchanged, and why.** Behind `tailscale serve` only devices of the tailnet arrive, so
  the documented behaviour (every tailnet device is the local admin until the first user) stays. It does **not**
  cover Tailscale Funnel, which publishes the same `*.ts.net` name to the internet: an instance behind Funnel must
  set `LESTO_AUTH=accounts` itself. The server can't tell the two apart from the name.
- **§7 stands, and is now load-bearing.** There is no web page that creates the first admin: on a public name an
  unauthenticated "create the admin" form is a race anyone can win. The first admin comes from the terminal; the
  login answers `409` "no user accounts yet" until then.
- **The public host is on the Host allow-list by itself** (ADR-0009's request checks): the host of
  `LESTO_PUBLIC_URL` is always answered; with a public name and no `LESTO_ALLOWED_HOSTS` the `*.ts.net` default is
  dropped; an explicit `LESTO_ALLOWED_HOSTS` is used as written. Names only, as before: ports are not compared.

## Amendment (2026-12-28, TKT-248, design by software-architect in the ticket)

- **§10, security events.** Account changes write `account.*` events to the change feed (ADR-0009 §9, additive):
  `account.user_created`, `account.user_updated` (role, disabled; old and new), `account.password_reset` (with
  `sessions_revoked` and `tokens_revoked`), `account.password_changed`, `account.token_created`,
  `account.token_revoked`, `account.sessions_revoked`, `account.login_burst`. Each is written by
  `lesto/accounts.py` in the write transaction of the change, with the acting principal, also for the `--local`
  terminal commands. `account.login_burst` has no actor, its subject is the client address, and it is written in
  its own transaction off the login's path, at most once per throttle key per window and 20 an hour; a busy
  database drops it (one log line), never fails or slows a login. `GET /api/v1/events` returns `account.*` to the
  admin scope only; the filter is in the feed handler, and cursors stay shared. Never in an event: a password, a
  hash, a token secret, a session id, a cookie value; a username no account has is kept as two characters. No
  schema change (`events.project` is nullable; the types and subject types fit the existing columns) and no new
  query. The `server.log` lines of TKT-295 and TKT-256 stay, and so does the `login burst: ...` line of TKT-294:
  the event comes from the same signal (`data.limit` is its key: `pair`, `address` or `username`), and the line is
  what is left when the event is dropped.

## Amendment (2026-12-29, TKT-258, designed by software-architect in the ticket)

Three leftovers of the TKT-243 security review that stop being minor once the board has a public address.

- **§4, the cookie without an https public URL.** Unchanged: the cookie is `Secure` and `__Host-` only under an
  `https://` `LESTO_PUBLIC_URL`, and `X-Forwarded-Proto` is never trusted (any client can send it). What is new
  is that the server says so. One finding, `insecure_public_url`, when the host of `LESTO_PUBLIC_URL` is not
  loopback and its scheme is not https, or when the bind is not loopback and no https public URL is set: a
  `WARNING` at start, a sentence in health's `warnings` (TKT-296's `public_warnings()`, which the board's banner
  shows; this ticket adds no second sentence) and the code in health's new `warning_codes`. The server still
  starts: plain use on a LAN is legitimate and documented.
- **§5, the Origin fallback compares scheme, host and port.** Where the browser sends no `Sec-Fetch-Site`, an
  `Origin` passes when it equals the origin of `LESTO_PUBLIC_URL`, or when its host is on the allow-list and its
  scheme and port are the request's own. The port is the `Host` header's (the scheme's default without one). The
  scheme is http, the listener's; under an https public URL it is https, except for a request addressed to a
  loopback name, which reached the listener directly. The host alone let another port of the same machine, and
  plain http on the public name, pass as this site. The allow-list check on every write (ADR-0009's request
  checks, tokens included) is unchanged: it compares the host only.
- **§3, a request waits at most 2 s for a hash slot.** It waited 15 s, each waiter holding a request thread. Now
  it is shed: `503 unavailable` with `Retry-After: 1`. The log gets the first shed request at once and after
  that one count a minute. A shed login is not a failed login. TKT-294's slow lane and address cap keep a flood
  of guesses from reaching the slots; this bounds what still does.

## Amendment (2026-12-29, TKT-320, designed by software-architect in the ticket): who is shown

§8 kept `actor` as a free-text, self-declared agent name next to the authenticated principal, and the server
has stored both ever since. The clients then showed the agent alone: a member's token with `actor:
"alice-the-admin"` appeared as alice-the-admin in the board, the CLI and the MCP tools. The stored data was
right; the display was the defect.

**The principal is the identity; the claim is a label that rides along.** What is shown depends on what the
principal is, which the server can tell: usernames and service-token names are one namespace, disjoint by
construction. Given principal P and agent A:

- no P (rows from before tokens): A.
- P is `local` (token-free: nobody to impersonate): A when there is one, else `local`.
- A empty, or equal to P ignoring case: P.
- P is a **user** (a session, or that user's own token): `P via A` (`bob via alice-the-admin`). A member's agent
  cannot pose as anyone.
- P is a **service token** (made by an admin, not a person): A alone, and the attribution says `service: true`,
  so clients mark the name ("through the service token agents"). The token is not hidden: `principal` stays.
- **Collision:** a service token's A that equals (case ignored, after cleaning) a username or another service token's
  name is not shown alone: `P via A` (`agents via alice`), `service` still true. A shared service token cannot
  pose as a person.

The first design had one rule, `P via A` for every real principal, on the premise that the owner's board was
token-free. It is not: it has a user, and all its agents write through one service token. That rule would have
turned every name there into "agents via ..." and taken the role faces away. Rejected alternatives: one service
token per agent (the right end state, an owner step, offered, not required); a per-token flag "may name its
agents" (a schema change for what `user_id` already says); the claim alone without the collision rule (leaves
"alice-the-admin" posting through a shared token).

Where it lives:

- **Server, one function** (`who_is_shown` in server.py). Attribution objects in `/api/v1` responses gain
  `display` and `service`, added when the response is built: never stored, not in event payloads, not in the
  export, so a changed rule, or a user created later, re-renders old rows. The usernames and the service tokens' names (a user's own token is a
  label, not a principal) are read once per request with the two existing list reads (users, and tokens, whose rows carry `user_id` for this: none means a service token), and not at all for an instance whose rows are all
  `local`. In `display`, line breaks and control or invisible formatting characters of A are left out; `agent`
  is returned as sent.
- **Legacy `/api`**: a comment's `author` and a history or activity entry's `actor` are display strings and follow
  the same rule, by the stored row (not by the mode the instance is in today). Rows by `local`, without a
  principal, or by a service token that names an agent are returned byte for byte as before. `created_by` and the
  `?actor=` filter of `/api/activity` stay the claim.
- **Web app, one function** (`actorOf` in static/js/api.js): the label is `display`. A person, and a service
  token not showing an agent's name, are drawn by the principal: its face, and no agent looked up by the claimed
  name or by how a comment opens (people.js `shownAs`); the principal is the key of the feed's filter, grouping
  and "my own change". A service token's agent is drawn as on a board without accounts, plus the token mark,
  which comes from `service` and `principal` alone.
- **CLI and MCP**: `lesto show` and `lesto activity` print the legacy strings; the MCP tools take `display` from
  v1 (one function, `shown_name`, with the old agent-else-principal text for a server from before it).
- `GET /events?actor=` is unchanged: the principal or the agent, exactly.

Owner decision (2026-12-29): approved as above; role faces stay for service-token agents. What a service token
can still do is claim another agent's role name: true before, visible in `principal` and the mark, and the token
is held by the admins' own processes. When agents become accounts each has its own principal, the claim is empty
or equal, and the rule gives just the principal; the service branch then serves CI bots and scripts.
Known limits, in SECURITY.md: a ticket's legacy `created_by`, the `created_by` text inside event payloads and
Telegram messages still carry the claim.

## Amendment (2026-12-29, TKT-328, designed by software-architect in the ticket; owner decision 2026-12-29)

- **§6, token-free mode is for this machine, and refuses a request that looks proxied.** The TKT-296 amendment
  fails closed only when `LESTO_PUBLIC_URL` is set. Forgotten, behind a reverse proxy on the same machine that
  rewrites `Host` (nginx's default sends `Host: 127.0.0.1:<port>`), every visitor was the `local` admin and
  nothing warned. Now, in step 3 of `authenticate()`, a request without credentials is the `local` admin only if
  it does **not** look proxied (`accounts.looks_proxied`). The signals:
  - any of `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Forwarded-Port`, `X-Forwarded-Server`,
    `Forwarded`, `X-Real-IP`, `Via`, `CF-Connecting-IP`, `True-Client-IP`, present with any value;
  - a request line that is not `HTTP/1.1`: nginx's plain `proxy_pass` speaks HTTP/1.0 and adds no header at all.
- **The exception is `tailscale serve`.** It connects from 127.0.0.1 over HTTP/1.1, keeps the original `Host` (the
  `<name>.ts.net` name) and adds `X-Forwarded-For`, `-Host`, `-Proto` and, for a user's device, `Tailscale-User-*`.
  So a request with a signal is still token-free when its `Host` is the tailnet name: exactly the host of
  `LESTO_PUBLIC_URL` when that is a `*.ts.net` address, else any `*.ts.net` name (an instance that never set it,
  as `bin/remote-access` does not). **Never with `Tailscale-Funnel-Request`**: Funnel publishes the board to the
  internet, so that header refuses token-free mode whatever the Host says. This closes the Funnel hazard of the
  TKT-296 amendment for token-free mode. No header's value is read, so a client can forge its way into a
  refusal, never into an acceptance, except through the `Host`, which the allow-list checks first.
- **A refused request is anonymous** (scope none): `401 unauthenticated` on every route that needs a scope, on v1
  and the legacy `/api`, with a message that names `LESTO_PUBLIC_URL` and the first admin. The page, its static
  files, health, meta and the OpenAPI document answer as before. The log gets one `WARNING` line an hour naming
  the signal (the header's name or the HTTP version) and the Host's name, never a header's value; health shows a
  warning and the code `proxied_requests_refused` to a caller with `read` (the machine's own user) for an hour
  after the last refusal. Nothing at start-up can see a proxy, so there is no startup refusal; the startup line
  about token-free mode says that other proxies get 401.
- **Known gap, stated.** A proxy that adds no header, speaks HTTP/1.1 and rewrites `Host` to a loopback name is
  byte for byte a local program: it can't be told apart, and `LESTO_PUBLIC_URL` (or a first user) is the only
  defence. And with `LESTO_PUBLIC_URL` unset, a proxy that passes the visitor's own `Host` lets the visitor
  write `Host: x.ts.net`, which the default allow-list (`*.ts.net`) answers: a tailnet `LESTO_PUBLIC_URL`
  narrows the exception to that one name, and a public one requires accounts.
- **Not chosen:** refusing token-free mode when `LESTO_TRUSTED_PROXIES` is set (the operator who forgot the public
  URL has not set that either); a startup refusal; trusting any `*.ts.net` Host when `LESTO_PUBLIC_URL` names one.
- **Unchanged:** an instance with a user, `LESTO_AUTH=accounts`, `LESTO_REQUIRE_TOKEN=1`, a non-loopback bind or
  a public `LESTO_PUBLIC_URL` already requires accounts and never reaches this rule. A presented token or session
  is honoured whatever the signals. `core.auth_required()` is as it was (it is asked where there is no request).
- **Additions to the design made while building it** (each on the closed side): `Tailscale-Funnel-Request`
  refuses even without another signal; any request-line version other than `HTTP/1.1` is a signal (HTTP/0.9
  too); the health warning and its code.

## Amendment (2026-12-29, TKT-335, designed by software-architect in the ticket; owner decision 2026-12-29)

- **§6, a service install does not rely on the default mode.** The VM run of TKT-298 showed the known gap of the
  TKT-328 amendment in two common shapes (nginx with `proxy_http_version 1.1`; Caddy with `Host` rewritten and the
  forwarding headers removed): with no user and no `LESTO_PUBLIC_URL`, an outside visitor is the local admin, and
  the only thing between a skipped wizard question and that is the operator remembering. So the server keeps its
  modes and its default unchanged, and **the wizard of the service install (`lesto setup`: the zip and the venv
  of root's, ADR-0013 §5) writes `LESTO_AUTH=accounts`** into `/etc/lesto/config.env` unless the operator answers
  "local only". The board then answers nothing but its login page from its first start, with or without a user:
  `401` on every route that needs a scope, `409` on the login until the first admin exists.
- **Token-free mode on a service install is an explicit answer**: setup key `ACCESS` = `accounts` (default) |
  `local-only`. Interactively the wizard's last question, "Open without a login on this machine only? Only choose
  this if nothing, no proxy or tunnel, forwards to this port" (default no; `yes`, `y`, `local-only`, `no`, `n`,
  `accounts`; anything else is asked again); unattended `LESTO_SETUP_ACCESS` (an unknown value: exit 2, nothing
  written). `local-only` writes no `LESTO_AUTH` line, which is the file of before this amendment, and the
  TKT-328 rule still refuses what looks proxied. With network `all` or a public `LESTO_PUBLIC_URL` the question is
  not asked and `local-only` is refused (exit 2): accounts are required there whatever the file says.
- **Nothing existing is closed without an answer.** No server change and no migration: an upgrade does not touch
  `config.env`, and `install.sh` runs the wizard only on a first install or with `--reconfigure`. On a later run
  of the wizard, an answer that says what the file says leaves the `LESTO_AUTH` line, or the lack of one, as
  written, a hand-written `LESTO_AUTH=none` included (beside a public address it keeps the TKT-296 warning and the
  server's refusal). **Nor is an open board left open by an Enter**: interactively, on a file that leaves the
  board open, the wizard warns and asks without a default until `yes` (keep it open) or `no` is typed; a file that
  requires accounts keeps the default `no`. Unattended without `LESTO_SETUP_ACCESS` the file's access stays (an
  unattended upgrade must not change access behind the operator), with a warning on stderr when that is open.
- **The wizard reads `config.env` as the server does** (`lesto/configfile.py`: the first line of a key, `LESTO_`
  before `BATON_` and `TICKETING_`), and so does the first-admin step's note. An answer that agrees with the file
  leaves every `LESTO_AUTH` line as written and in order; one that does not replaces them all, the older prefixes
  included, by the single line `LESTO_AUTH=accounts` or by none, so no earlier line defeats it. (Found by QA on
  4dadadc: read last-wins, `LESTO_AUTH=accounts` followed by `LESTO_AUTH=none`, a closed board, was rewritten open
  by a re-run.) An explicit `local-only` over a file that required accounts warns on stderr.
  `LESTO_SETUP_ACCESS` ignores case. `LESTO_REQUIRE_TOKEN` in the file counts as accounts.
- **The first admin and the first token (§7) are unchanged and now always needed**: `sudo lesto setup
  --first-admin` (the login's `409` and the login page name it beside `lesto user add NAME --admin --local`, which
  without `sudo` would write a user's own database on a service machine), and for the `lesto` command, scripts and
  agents on the same machine `sudo lesto token create admin --scope admin --local`, which needs no user (a service
  token). The wizard prints both; the first-admin step's "no user yet" note reads `config.env` and says what
  holds until then.
- **Not covered:** a checkout (`bin/setup`, `bin/install-service`), `lesto serve` and pipx/uvx never run this
  wizard (it refuses them) and stay token-free until the first user, as before; a service install whose operator
  answers "local only" and then puts a proxy in front is the TKT-328 gap, stated in the wizard's own words.
- **Additions to the design made while building it** (each on the closed side unless said): a `config.env` that
  has no `LESTO_AUTH` line gets `LESTO_AUTH=accounts` when the run's network or public address requires accounts
  anyway (nothing changes for anyone at that moment, and removing the address later does not open the board);
  `local-only` together with network `all` or a public address is refused; `local-only` with a `*.ts.net` or
  loopback address is allowed (token-free behind `tailscale serve` is a documented mode), and with a `*.ts.net`
  address the question reads "Open without a login for the people on your tailnet, with `tailscale serve`? Never
  with Tailscale Funnel or another proxy", and the closing note says that Funnel makes the board public (review
  of 4dadadc, software-architect).

## Amendment (2026-12-29, TKT-340, ruling by software-architect in the ticket)

- **§6, a service whose settings file is missing requires accounts.** The TKT-335 amendment closed the service
  install in the wizard, so it did not cover an operator who never runs the wizard: on the pip route
  `sudo lesto service install` with no `/etc/lesto/config.env` started a board with no `LESTO_AUTH` line, open
  on the machine and through a proxy that hides itself (found in the real-systemd run of TKT-298: `200` through
  nginx with `proxy_http_version 1.1`). The door is closed **in the server**, the one place every start path goes
  through (`systemctl start` by hand, a restart after the file was deleted, the venv, the zip, the macOS service
  file); an installer's refusal would cover one of them.
- **The rule.** When the server's real environment names a settings file (`LESTO_CONFIG_FILE`, or its two older
  prefixes; the newest wins, as everywhere) and that file is not there, and `LESTO_AUTH` is not set, the server
  runs as `LESTO_AUTH=accounts`: the login page and `401`, with or without users, locally and through any proxy.
  Only a service definition, or a person who sets the variable, names a settings file: a checkout, `lesto serve`
  and pipx never do, their `<data dir>/config.env` stays optional, and they are unchanged. With the file missing
  every setting comes from the environment, so `LESTO_AUTH=none` there is the operator's own explicit word and
  stays (neither `lesto setup` nor the service files write it); beside a public `LESTO_PUBLIC_URL` the server
  still refuses to start, as since TKT-296.
- **The server still starts.** `sudo lesto setup --first-admin` and `lesto token create --local` work on the
  database, and the health check needs the service up. It says so once at every start
  (``WARNING: no settings file at <path>: accounts are required until `sudo lesto setup` has written one``),
  the startup line gives "the settings file is missing" as the reason, health adds a sentence without the path
  and the code `settings_file_missing` (the field's contract says codes may be added), and
  `lesto service status` repeats the line for an installed service.
- **A file that exists is never touched by the rule**, with or without a `LESTO_AUTH` line: a service install of
  0.6.x stays exactly as open as it was (the TKT-335 amendment: nothing existing is closed without an answer).
  The rule fires only on a missing file, which on an install the wizard made means that someone deleted it; the
  port and the database settings are then gone too, it is not the same board, and failing closed is right.
- **`lesto service install` does not refuse** (ADR-0013, amendment of the same date): trying the pip route in two
  commands is legitimate and the board is closed. It says what the file means for access and exits 0.
- **As built, beyond the ruling's text:** "not there" is "not a regular file", which is exactly when the
  server's loader reads nothing (a directory or a dangling link at that path is a missing file too); an empty
  `LESTO_AUTH=` in the environment counts as not set. Still open by design, and named in SECURITY.md: a
  `config.env` that exists without a `LESTO_AUTH` line (the 0.6.x upgrade) and the operator's explicit
  "local only" answer.

## Owner decision (2026-12-16)

The owner approved this ADR as written: local accounts with three instance-wide roles as the first login, no
per-project roles, and no email (an admin resets passwords) for the first team release.
