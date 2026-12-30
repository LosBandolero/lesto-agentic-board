# Lesto API changelog

Every change to the public HTTP API (`/api/v1`) is listed here, newest first. The rules for what may
change, and how much notice you get before anything is removed, are in the
[compatibility and deprecation policy](deprecation-policy.md).

## How to read this file

- Entries are grouped by **API version** (the `api_version` in `GET /api/v1/meta` and the
  `API-Version` response header), with the Lesto release that shipped it and the date.
- Within a version, entries are grouped under these headings, in this order, and only the headings
  that have entries appear:
  - **Added**: new endpoints, parameters, fields, enum values, error codes, event types.
  - **Changed**: behaviour that changed in a compatible way (for example a loosened limit).
  - **Deprecated**: still works, will be removed in a future major version. Each entry names the
    replacement and the earliest removal date (`Sunset`).
  - **Removed**: only ever in a new major version, or for the legacy unversioned `/api` (see the
    policy, section 7).
  - **Fixed**: the API now does what the reference always said it did.
  - **Security**: changes made for security reasons, including the rare tightening allowed inside v1.
- Each entry names the ticket that made the change (for example `TKT-105`).
- Changes to the unversioned legacy `/api/...` routes are listed in their own "Legacy `/api`" note, never
  mixed with v1 entries.
- The release notes for each Lesto release (TKT-70) have an "API" section that links here.

## Unreleased

API version **1.0**, preview. The compatibility promise starts with the public launch release; until
then `/api/v1` may still change, and every change is listed here. Design: ADR-0009.

### Security
- **A member's or viewer's own token must expire, within 366 days** (TKT-318,
  [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md) §8). A stricter validation on an existing route, for
  two roles: `POST /api/v1/me/tokens` now answers `400 validation_failed` on the field `expires_at` to a caller
  whose role is `member` or `viewer` when `expires_at` is missing or null (detail code `required`) or more than
  366 days ahead (detail code `invalid_value`). The message, in both cases:
  `members and viewers must set an expiry, at most 366 days ahead`.
  Until now it created the token: one that never expired, or one up to 3650 days long, though the web form and the
  deploy guide said "never" is an admin's. An `admin` is unchanged: `expires_at` is optional and at
  most 3650 days ahead. Not changed: `POST /api/v1/tokens` (admins; a service token or a token for a user, any
  expiry or none), tokens that exist already, the request and response schemas, the status codes. The route is
  new in this preview (TKT-295) and the documented behaviour was already this, so it is listed as a fix made for
  security, not as a breaking change; the contract baseline records two description changes. A client that
  creates a member's or viewer's token without `expires_at` must now send one.
- **`expires_at` that has the right shape but is no date is `400`, not `500`** (TKT-318): `POST /api/v1/me/tokens`
  and `POST /api/v1/tokens` answered `500 internal_error` to, for example, `2027-13-01T00:00:00Z` or
  `2027-02-30T00:00:00Z`. Now `400 validation_failed` on `expires_at`.
- **`GET /meta` hides the team's data from a caller without credentials** (TKT-327). On a server that requires
  accounts, `ui.photos` is `[]` and `ui.status_labels` is `{}` unless the request carries a login session or a
  token (any scope); a session that still holds a one-time password gets them empty too. The keys stay, so the
  shape is unchanged; `api_version`, `server_version`, `build`, `types`, `priorities`, `status_kinds`, `scopes`,
  `ui.stuck_days`, `ui.statuses` and `ui.mcp` are as before. A token-free server answers as before. A documented
  behaviour change inside the unstable `ui` block; description-only change in the contract.
- **Portraits need credentials** (TKT-327; not part of `/api/v1`): on a server that requires accounts,
  `GET /static/faces/<name>.jpg` answers `401` `{"error": "sign in to see portraits"}` without a session cookie
  or `Authorization: Bearer`, whether or not the name has a portrait.
- **Legacy `/api`**: `GET /api/meta` empties `photos` and `status_labels` the same way.
- **Old revoked and expired tokens are deleted and leave the token lists** (TKT-326,
  [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md) §8). A signed-in user, a viewer too, could create
  and revoke tokens in a loop and grow the tokens table without bound, which slowed every token create (it runs
  under the write lock) and the token lists. `POST /api/v1/me/tokens` now also deletes the caller's revoked and
  expired tokens beyond the newest 20, in the same transaction. Compatible with v1; no schema, field or status
  code changes. What a client can see: `GET /api/v1/me/tokens` and `GET /api/v1/tokens` (with or without `user`)
  stop listing a user's older revoked or expired tokens once that user has 20 newer ones and creates another; a
  deleted token's id answers `404 not_found` on `DELETE` (as an already revoked one did); its secret still answers
  `401 unauthenticated`, with the message `invalid token` where it said `this token was revoked`. Live tokens,
  the limit of live tokens, service tokens and other users' tokens are untouched. `account.token_created` and
  `account.token_revoked` events are never deleted and keep the token's id, name, scope, user and expiry. Token
  ids are not reused. Contract baseline: descriptions only.
- **Token-free mode refuses requests that came through a proxy** (TKT-328,
  [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md), amendment of 2026-12-29). On a server with no user
  account and no setting that requires accounts, a request **without credentials** used to be `local` with
  `admin` scope whatever it carried. It is now anonymous, and every route that needs a scope answers
  `401 unauthenticated` (message: "this request came through a proxy, so it is not treated as this machine's
  user: set LESTO_PUBLIC_URL to the board's address and make the first admin (docs/deploy-public-server.md)"),
  when it carries any of `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Forwarded-Port`,
  `X-Forwarded-Server`, `Forwarded`, `X-Real-IP`, `Via`, `CF-Connecting-IP`, `True-Client-IP` or
  `Tailscale-Funnel-Request`, or when its request line is not `HTTP/1.1`. Exception: a request whose `Host` is the
  server's `*.ts.net` name (`tailscale serve`), unless it carries `Tailscale-Funnel-Request`. A client on the
  server's own machine that speaks HTTP/1.1 and sends none of these headers is not affected; a request with a
  token or a session is authenticated as before; servers that require accounts are not affected. `GET /health`,
  `/meta` and `/openapi.json` answer as before. No new status or error code.
- **`proxied_requests_refused` in `GET /api/v1/health`** (TKT-328, `read` scope): a sentence in `warnings` and
  this code in `warning_codes` for an hour after such a refusal. Additive; description-only change in the
  contract.
- **Legacy `/api`**: the same rule and the same message, in the legacy error shape (`{"error": "<text>"}`, `401`).

### Changed
- **`POST /api/v1/tokens` refuses a reserved name for a service token** (TKT-330): `web`, `system` and
  `anonymous`, in any case, are now `400 validation_failed` (`name`, `invalid_value`) like `local` already was,
  because a service token's name is the principal recorded with what it does. Only without `user`; existing
  tokens and `GET /api/v1/tokens` are unchanged. No schema change.
- **The `Origin` fallback compares scheme, host and port** (TKT-258, ADR-0017 amendment of 2026-12-29). A login,
  and any write made with the session cookie, from a client that sends no `Sec-Fetch-Site` needs an `Origin` that
  equals the origin of `LESTO_PUBLIC_URL`, or that has an allowed host with the request's own scheme and port
  (the port of the `Host` header; `http`, or `https` under an https public URL unless the request went straight
  to a loopback name). Until now the host alone was compared. Still `403 origin_not_allowed`. Browsers that send
  `Sec-Fetch-Site: same-origin`, and requests with a Bearer token, are not affected. A script that signs in sends
  the address it talks to, port included: `Origin: http://127.0.0.1:7777`.
- **A busy password check answers sooner** (TKT-258). `POST /api/v1/session`, `POST /api/v1/me/password`,
  `POST /api/v1/users` and a password reset wait at most 2 s (it was 15 s) for a hash slot, then answer
  `503 unavailable` with `Retry-After: 1` (it was `2`). Retry after that second. No contract-baseline change.
- **The login throttle no longer blocks a username for everyone** (TKT-294,
  [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md), amendment of 2026-12-28). `POST /api/v1/session` and
  `POST /api/v1/me/password` keep their shape: `429 rate_limited` with `Retry-After`. What is counted changed:
  failures per username and client address together (5 in 15 minutes), per client address (20), and per username
  from all addresses in a slow lane (more than 10 in 60 seconds: `Retry-After` of at most 10, never more, counted
  from the latest counted failure, so waiting that long is enough unless another wrong guess came meanwhile;
  TKT-324). The
  message is now `Too many sign-in attempts. Try again in N s.` (`password attempts` for `/me/password`). A
  successful login sets a second cookie after the session cookie, the device cookie `lesto_dev` (`__Host-lesto_dev`
  under https): `HttpOnly`, 400 days, not a credential. A browser sends it back by itself; a script may ignore it.
  A request with a valid device cookie for the username it submits, or from an address in `LESTO_LOGIN_ALLOW`, is
  not refused by the per-address count and its failures are not added to it (TKT-325); the count per username
  and address holds for every caller. A cookie that is not valid is answered like no cookie.
  No schema or contract-baseline change.

### Added
- **`display` and `service` on every attribution object** (TKT-320,
  [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md), "who is shown"). `created_by`, a comment's `author`,
  a history entry's `actor`, an event's `actor` and the `author` of an event's `data.comment` now carry two more
  keys next to `principal` and `agent`. `principal` is who authenticated (a user, a token's name, `local` without
  accounts); `agent` is the `actor` text the client sent, and any client may send any text, so it must never be
  used to tell who acted. `display` is the name to show a reader:
  - no principal, or the principal `local`: the agent (`local` itself when no agent was sent), as before accounts;
  - no agent, or the agent is the principal's own name: the principal;
  - the principal is a **user** (a login, or that user's own token): `<user> via <agent>`, for example
    `bob via claude`;
  - the principal is a **service token** (a token that belongs to no user): the agent alone, for example
    `backend-developer`, unless the agent is the name of a user or of another service token; then
    `<token> via <agent>`, for example `agents via alice`.

  `service` is `true` when the principal is a service token, whatever agent it names, and `false` otherwise. It
  is made from the principal alone, so a client can mark such a name ("through the service token agents").
  `display` may be `null` (neither part known). The server makes both keys when it answers and never stores them:
  a user created later changes how older rows read. Line breaks and invisible characters of the agent are left
  out of `display`; `agent` itself is returned as it was sent. `principal` and `agent` are unchanged, so is
  `?actor=` on `GET /events` (it matches the principal or the agent, exactly, never the `display` text).
  `GET /export` keeps the stored pair, without `display` and `service`. Clients written against a strict copy of
  the old `Attribution` schema (no additional properties) need the new document.
- **`settings_file_missing` in `warning_codes` of `GET /api/v1/health`** (TKT-340, `read` scope): the server was
  started with `LESTO_CONFIG_FILE` naming a file that does not exist and requires accounts because of it;
  `warnings` has the sentence, without the path. A description-only change in the spec, additive code: the
  descriptions of `warnings` and `warning_codes` name it; no field, type, status or required value changes.
- **`data_dir_open` in `warning_codes` of `GET /api/v1/health`** (TKT-329, `read` scope): the data directory
  existed before the server and has permission bits for other local users; `warnings` has the sentence, without
  the path. Additive: the field's contract already says codes may be added.
- **`test_seams` in `warning_codes` of `GET /api/v1/health`** (TKT-330, `read` scope): the server was started
  with `LESTO_TEST_SEAMS=1`, which only the test suite may set. Additive: codes may be added.
- **Security events: `account.*`** (TKT-248, [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md) §10 as
  amended). Eight new event types in `GET /api/v1/events`, additive: `account.user_created`,
  `account.user_updated` (`data.changes` with `role` and/or `disabled`), `account.password_reset`
  (`must_change_password`, `sessions_revoked`, `tokens_revoked`), `account.password_changed`,
  `account.token_created`, `account.token_revoked` (`data.token`: id, name, scope, user, expires_at; never the
  secret), `account.sessions_revoked` and `account.login_burst` (`limit`, `username`, `username_hint`, `address`,
  `failures`, `window_seconds`; no actor). New subject types: `user` (key: the username), `token` (the id) and
  `address` (the client address of a login burst). `project` is null. **They are returned to the `admin` scope
  only**: with `read` or `write` the feed leaves them out, whatever `type`, `subject` or `actor` asks for. Cursors
  are unchanged and shared: an id an admin got works for everyone, `after=now` is the real head, and a page a
  non-admin gets may be short or empty while `has_more` is true, as with any filter. Nothing changes for
  non-admin clients; an admin client must skip types it does not know, as before. No event has a password, a
  hash, a token secret, a session id or a cookie value. This replaces "changes to them write no events yet" in
  the TKT-243 entry below.
- **Rate limits** (TKT-111, [ADR-0009 §10](../adr/0009-public-api-v1.md#10-rate-limits-m2-reserved-now)). Every
  operation but `getHealth` can now answer `429 rate_limited` with `Retry-After` (whole seconds): the caller sent
  more read requests (`GET`, `HEAD`) or write requests a minute than the server allows for one token or user
  (defaults 1200 and 300, with a burst of a tenth of that), or its client address sent more than 6000. Nothing
  was done; send the same request again after the wait. A `429` is never stored under an `Idempotency-Key`. New
  response headers on every counted response: `RateLimit-Limit` (requests a minute), `RateLimit-Remaining` and
  `RateLimit-Reset` (seconds until the bucket is full), all whole numbers. The `rate_limited` code and
  `Retry-After` were reserved for this; the shared `RateLimited` response is no longer marked unstable. The login
  throttle's `429` is unchanged and carries no `RateLimit-*` headers. A token-free server on loopback does not
  limit its local caller. **Legacy `/api`**: the same limits and buckets, answered as `429 {"error": "<text>"}`
  with the same headers.
- **`revoke_tokens` on a password reset** (TKT-256): `PATCH /api/v1/users/{username}` takes an optional boolean
  `revoke_tokens` (default false, so nothing changes for existing clients). With `password`, true revokes every
  token of that user in the same transaction as the reset and the end of their sessions; service tokens and other
  users' tokens are not touched. Without `password` it is `400 validation_failed` on `revoke_tokens`. The response
  is the user, as before.
- **Own tokens and sessions** (TKT-295, [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md) §10 as amended):
  every user manages their own tokens, whatever the role. `GET /api/v1/me/tokens` (the caller's tokens, in the shape
  of `GET /tokens`), `POST /api/v1/me/tokens` (`{name, scope, expires_at?}`; `201` with the secret, once) and
  `DELETE /api/v1/me/tokens/{id}`, all with the `read` scope. The new token's `scope` may not exceed the caller's
  role (`400 validation_failed` on `scope`). Only a login session creates a token: a request made with a token gets
  the new error code **`403 session_required`**. A name already on one of the caller's live tokens is
  `409 already_exists`; the 21st live token (`LESTO_MAX_TOKENS_PER_USER`) is `409 conflict`; `expires_at` may be at
  most 3650 days ahead. Another user's token id is `404 not_found`. A service token and token-free mode have no
  user: `409 conflict` on all of these.
  Also `DELETE /api/v1/me/sessions` (ends the caller's other sessions; a session only) and, for admins,
  `DELETE /api/v1/users/{username}/sessions` (ends all sessions of a user; tokens stay) and the optional `user`
  query parameter of `GET /api/v1/tokens` (one user's tokens; an unknown username is `400 validation_failed`).
- **`warnings` in `GET /api/v1/health`** (TKT-296, `read` scope like `backups` and `database`): a list of
  sentences about how the server is reached (a public URL without https, a network bind without a public URL, a
  trusted-proxy network that is too wide). Empty when nothing is wrong.
- **`warning_codes` in `GET /api/v1/health`** (TKT-258, `read` scope): one stable code for each kind of problem
  in `warnings`, for a monitor to match on. `insecure_public_url`: people reach the board over a network and no
  `https://` `LESTO_PUBLIC_URL` is set, so the session cookie is neither `Secure` nor bound to the host.
  `broad_trusted_proxies`: a trusted-proxy network that is too wide. Codes may be added.
- **`ui.mcp` in `GET /api/v1/meta`** (TKT-285): `install` (`checkout` or `package`) and `command` (what starts the
  MCP server: `["lesto", "mcp"]`, or `["python3", "<checkout>/mcp_server.py"]`). The board's setup guide uses it to
  show a command that works for this install. A checkout's `command` holds a path on the server's machine, so it is
  sent only with the `read` scope. Like the rest of `ui`, it is unstable and outside the compatibility promise; the OpenAPI document does not list
  it (`MetaUi` allows additional properties), so the contract baseline is unchanged.
- **User accounts and login sessions** (TKT-243, [ADR-0017](../adr/0017-user-accounts-sessions-and-roles.md)):
  `POST /api/v1/session` (sign in; sets an `HttpOnly; SameSite=Lax` session cookie), `DELETE /api/v1/session`
  (sign out), `GET /api/v1/me` (who the request acts as), `POST /api/v1/me/password`, and for admins
  `GET/POST /api/v1/users` and `PATCH /api/v1/users/{username}`. Three roles map to the scopes: `viewer` read,
  `member` write, `admin` admin. No new error codes: a failed login is `401 unauthenticated`, too many are
  `429 rate_limited` with `Retry-After` (reserved until now), a cookie-authenticated write, or a login, that doesn't come from
  the board's own origin is `403 origin_not_allowed`, and a session whose user must first change a one-time
  password gets `403 insufficient_scope` everywhere but `/me` and `/me/password`. Users are not in
  `GET /api/v1/export`, and changes to them write no events yet (TKT-248).
- **Tokens can belong to a user** (TKT-243): `POST /api/v1/tokens` takes an optional `user` (a username) and every
  token carries `user` (null for a service token). A user's token acts as that user and never has more than the
  user's role allows; disabling the user stops it. Tokens without a user are unchanged.
- **People and project owners** (TKT-231), all admin scope: `GET/POST /api/v1/people`,
  `PATCH/DELETE /api/v1/people/{name}`, `GET /api/v1/people/{name}/deliveries`,
  `POST /api/v1/people/{name}/test` and `GET/PUT /api/v1/projects/{key}/owners`. A person is a recipient of
  Telegram notifications (`name`, `telegram_chat_id`, `enabled`, `aliases`, `projects`), not an account.
  Changes to people write no events, and people are not in `GET /api/v1/export`. `updatePerson` (PATCH) is not
  reachable from the CLI yet.
- **`/api/v1`**, the versioned public API (TKT-104). The web UI, CLI and MCP server use it like any
  other client; every endpoint they call is in the OpenAPI document (TKT-106).
- **Version discovery**: `GET /api` lists the major versions; `GET /api/v1/meta` reports
  `api_version`, `server_version`, `build` and the enums; every v1 response carries `API-Version` and
  `Request-Id` headers.
- **OpenAPI 3.1 document** at `GET /api/v1/openapi.json`, no token needed (TKT-77).
- **Token authentication** (TKT-84): `Authorization: Bearer <token>`, scopes `read`, `write` and
  `admin`; `GET/POST /api/v1/tokens` and `DELETE /api/v1/tokens/{id}`. 401 `unauthenticated` without a
  valid token, 403 `insufficient_scope` when the scope is too low. An instance bound to loopback with
  `REQUIRE_TOKEN` unset accepts requests without a token as the `local` principal.
- **Attribution object**: `created_by`, a comment's `author`, an event's `actor` and history entries
  are `{"principal": ..., "agent": ...}`. Writes take an optional `actor` (the agent name).
- **One error envelope** on every error: `{"error": {"code", "message", "field", "details",
  "request_id"}}`, with stable `code`s (TKT-105).
- **Cursor pagination on every list**: `limit` (default 50, max 200) and `cursor`; responses are
  `{"items": [...], "next_cursor": ...}` (TKT-105).
- **Ticket filters and sorting** on `GET /api/v1/projects/{key}/tickets`: `status`, `type`,
  `priority`, `assignee`, `label`, `parent`, `release`, `q`, `updated_since`, `created_since`;
  `sort=[-]number|updated_at|position` (TKT-105).
- **Change feed**: `GET /api/v1/events` with `after`, `before` + `order=desc`, `project`, `type`,
  `subject` and `actor`; `after=now` returns the current head cursor. Event types: `project.*`,
  `ticket.created|updated|moved|deleted`, `comment.created`, `release.created`, `workflow.*`,
  `label.renamed` (TKT-107).
- **Safe retries**: `Idempotency-Key` on v1 POST and PATCH; a replay returns the stored response with
  `Idempotent-Replayed: true` (TKT-115).
- **New resources**: per-ticket `comments` and `history` lists, the `releases` list per project, a
  single workflow (`GET /api/v1/workflows/{id}`), events and tokens.
- **`version`** on tickets, projects and workflows (`If-Match` enforcement follows later, TKT-114).
- **Delete an unused release**: `DELETE /api/v1/projects/{key}/releases/{name}` (`deleteRelease`, write
  scope, `?actor=`), with the name percent-encoded as one path segment (`/` as `%2F`). `204`; `404
  not_found` for an unknown project or release (also on a repeat: treat it as done); `409 in_use` while any
  ticket of the project, in any status, still has that release. New event type **`release.deleted`**
  (subject `release` `KEY/name`, `data.name`) (TKT-181).
- **`created_by` in an event's `data.ticket`**: the name the ticket's creator acted under, `null` when none
  was given. Events recorded before this field existed don't have it (TKT-231).

### Fixed
- **`HEAD` is answered on `/api/v1`** (TKT-319). The rate-limit entry below has always called `HEAD` a counted
  read, but every `HEAD` answered `501 Unsupported method`. Now a `HEAD` on `/api` or `/api/v1/...` answers with
  the status and headers of the `GET` of the same path (`Content-Length`, `RateLimit-*`, `Request-Id`,
  `API-Version`), without the body. It runs the same checks as that `GET`, once (token or login, scope, limits)
  and is counted as one read; `HEAD /api/v1/health` needs no token and is never limited. On a path without a
  `GET` it is `405 method_not_allowed`, as the `GET` is. The spec lists no `head` operations: it is every `get`.
  `OPTIONS` and unknown methods are still `501`. No contract-baseline change beyond the description.

### Changed
- **Token-free mode ends when the first user account exists** (TKT-243). An instance without users answers
  exactly as before. From the first `lesto user add`, a request without a session cookie or a token is
  `401 unauthenticated`, also on a loopback bind; `LESTO_AUTH=accounts` does the same without a user.
  `LESTO_REQUIRE_TOKEN=1` keeps working. A service token's `name` may no longer be an existing username
  (`400 validation_failed`).

### Changed (compared with the legacy `/api`)
- Comments take `actor` instead of `author`; releasing takes `tickets` instead of `keys`.
- Switching a project's workflow is `PUT /api/v1/projects/{key}/workflow`.
- Releasing is `POST /api/v1/projects/{key}/releases` and returns `201` with a `Location`.
- Deletes return `204 No Content`. Editing the built-in workflow returns `409 read_only` (was 403).
- `/activity` is replaced by `/events`.
- Responses no longer contain internal row ids (`id`, `project_id`, `parent_id` on projects and
  tickets), `next_number` or `release_name`.
- Keys of deleted projects are retired and can't be reused (`409 already_exists`, detail code
  `retired`).

### Legacy `/api` (separate note, owner decision O1)
- **A person's agent no longer shows under a name of its choice** (TKT-320). For a change made with a login or
  with a user's own token, a comment's `author` and a history or activity entry's `actor` in
  `GET /api/tickets/{key}` and `GET /api/activity` are now what v1 calls `display`: `bob` for a signed-in person,
  `bob via claude` when the client sent another name in `actor` / `author`. Until now they were the sent name
  alone, so a member's token could post as anybody. A change made with a **service token** keeps the sent name
  (`backend-developer`), as before, unless that name is a user's or another service token's: then it reads
  `agents via alice`. Changes by the principal `local` (an instance without users or tokens) and rows from before
  tokens are returned exactly as before, as are a ticket's `created_by`, `GET /api/export` and the `?actor=`
  filter of `/api/activity`, which still compares the sent name. A script that compares `author` or `actor` with
  an agent's name must expect the `<user> via ` prefix for agents that run on a person's token, or read v1's `agent`.
- **They will be removed in the first minor release after the public launch.** They were never a
  public API, so the 6-month notice in the policy does not apply to them. Move scripts to `/api/v1`
  before then; the [integration guide](../integration-guide.md) shows how.
- **Label filters now fold non-ASCII case too** (schema revision 0002, TKT-119): `?label=ärger` matches a
  ticket labelled `ÄRGER`. Label and workflow-name keys are Python `str.lower()` (ADR-0010 §3); before, matching
  folded ASCII letters only. ASCII filters behave as before.
- **`%` and `_` in the `q` text search now match themselves** (TKT-138, ADR-0010 §3): `?q=50%` finds
  "50%", not "50 anything". Before, they were LIKE wildcards. Search is a case-insensitive substring
  match on title and description; on SQLite it folds ASCII letters only, on PostgreSQL it folds all
  letters.
- **On PostgreSQL, a workflow's `statuses` objects may list their keys in a different order**
  (TKT-138). The values, and the order of the statuses themselves, are unchanged. JSON objects are
  unordered, so read them by key.
- **On PostgreSQL, `GET /api/health` reports `database.starting: true`** until startup has connected and settled
  the schema (TKT-122), so a long first migration doesn't read as `schema: "unknown"`. While it is set, other
  calls answer `503` "Lesto is starting" with `Retry-After`. The field is absent once startup is done. See
  [operating on PostgreSQL](../operations/postgres.md#health-reference).

<!--
Template for a new version (copy above the newest entry, delete empty headings):

## 1.N - YYYY-MM-DD (Lesto X.Y.Z)

### Added
- ... (TKT-nnn)

### Changed
### Deprecated
- `<what>`: use `<replacement>` instead. Sunset: YYYY-MM-DD at the earliest. (TKT-nnn)
### Removed
### Fixed
### Security
-->
