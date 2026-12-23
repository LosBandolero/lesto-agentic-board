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

### Added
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
- The unversioned `/api/...` routes stay, frozen, for the transition. From the release that ships v1,
  every legacy response carries `Deprecation`, `Link: </api/v1/...>; rel="successor-version"`, and
  `Sunset` once the removal date is set.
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
