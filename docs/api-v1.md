# API v1: route table (sketch)

*Status: design sketch for [ADR-0009](adr/0009-public-api-v1.md) (Accepted 2026-11-10, revision 3: backend and QA reviews folded in, deferrals marked "later"). Normative details (order of checks, idempotency, fan-out, contract tests) are in ADR-0009 Appendix A. The OpenAPI document
(TKT-77) becomes the reference; this table is what it is built from. It is
[`api/openapi-v1.json`](api/openapi-v1.json); `tests/test_openapi_spec.py` keeps the two in step (method, path,
scope). What each UI call, CLI command and MCP tool maps to is in [api-parity.md](api-parity.md) (TKT-106).*

The base path is `/api/v1`. Scopes are ordered: read ⊂ write ⊂ admin; "none" means no token is needed.
In token-free mode (loopback, `REQUIRE_TOKEN` unset, `AUTH` not `accounts`, and no user account yet), a request
without a token is `local` with admin scope. Once a user exists ([ADR-0017](adr/0017-user-accounts-sessions-and-roles.md)),
a request needs a token or the session cookie of `POST /session`; a session has the scope of its user's role
(`viewer` read, `member` write, `admin` admin). Every list returns `{"items": [...], "next_cursor": ...}` and takes `limit` (default 50, max 200)
and `cursor`, **except `/events`**, which takes `after` or `before` (event ids, ADR-0009 §7) and has no
`cursor` alias. Every error uses the ADR-0009 §5 envelope.

## Routes

| Method | Path | Scope | Today (`/api`) | Notes |
|---|---|---|---|---|
| GET | `/api` | none | — | `{"versions": ["v1"]}` |
| GET | `/api/v1/openapi.json` | none | — | OpenAPI 3.1 (TKT-77) |
| GET | `/api/v1/meta` | none | `GET /meta` | `api_version`, `server_version`, `build`, enums; `ui` block is unstable (`ui.mcp`: how this install starts its MCP server, TKT-285). Without credentials on an instance that requires accounts, `ui.photos` and `ui.status_labels` are empty (TKT-327) |
| GET | `/api/v1/health` | none / read | `GET /health` | liveness and version; backup details need read |
| **Projects** | | | | |
| GET | `/api/v1/projects` | read | `GET /projects` | `?archived=true` includes archived ones; ordered by name, then key |
| POST | `/api/v1/projects` | write (admin if `path` is set) | `POST /projects` | `{key, name, description?, path?, workflow?}` → 201 + `Location` |
| GET | `/api/v1/projects/{key}` | read | `GET /projects/{key}` | includes counts per status, workflow and people |
| PATCH | `/api/v1/projects/{key}` | write (admin to change `path`) | `PATCH /projects/{key}` | `name`, `description`, `path`, `archived`. Sending the current `path` unchanged needs no admin (ADR A.1). |
| DELETE | `/api/v1/projects/{key}` | admin | `DELETE /projects/{key}` | 204; emits one `project.deleted`; the key is retired, never reused (ADR A.5). Re-creating a retired key → `409 already_exists` with detail code `retired`. |
| GET | `/api/v1/projects/{key}/board` | read | `GET /projects/{key}/board` | view: columns, counts, the first `per_column` tickets (default 50, max 200), plus a `next_cursor` per column, which is exactly the cursor of `tickets?status=<id>&sort=position` |
| PUT | `/api/v1/projects/{key}/workflow` | admin | `POST /projects/{key}/workflow` | `{workflow, mapping?}` switches the workflow |
| GET | `/api/v1/projects/{key}/people` | read | inside the project's `people` | **later** (not built). People stay inside the project resource. |
| **Tickets** | | | | |
| GET | `/api/v1/projects/{key}/tickets` | read | `GET /projects/{key}/tickets` | filters: `status type priority assignee label parent release q updated_since created_since` (`blocked` is not built); `sort=[-]number\|updated_at\|position` (`priority`, `status` and `created_at` are not built) |
| POST | `/api/v1/projects/{key}/tickets` | write | `POST /projects/{key}/tickets` | `Idempotency-Key`; 201 + `Location: /api/v1/tickets/KEY-N` |
| GET | `/api/v1/tickets/{key}` | read | `GET /tickets/{key}` | the ticket, with `children`, `blocks`, `blocked_by`, `version`; **no** embedded comments or history |
| PATCH | `/api/v1/tickets/{key}` | write | `PATCH /tickets/{key}` | any field, `status` (move), `position`, `blocked_by` (replaces the list), `release`, `comment`, `actor`; `Idempotency-Key`; `If-Match` (later) |
| DELETE | `/api/v1/tickets/{key}` | write | `DELETE /tickets/{key}` | 204; emits `ticket.deleted` |
| GET | `/api/v1/tickets/{key}/comments` | read | inside `GET /tickets/{key}` | **new**: oldest first |
| POST | `/api/v1/tickets/{key}/comments` | write | `POST /tickets/{key}/comments` | `{body, actor?}`, which replaces today's `author` (legacy still takes `author`); 201 + the comment |
| PATCH / DELETE | `/api/v1/comments/{id}` | write (own comment) / admin | — | **later** (needs TKT-88) |
| GET | `/api/v1/tickets/{key}/history` | read | inside `GET /tickets/{key}` | **new**: field changes, oldest first, attribution object |
| **Labels** | | | | |
| GET | `/api/v1/projects/{key}/labels` | read | `GET /projects/{key}/labels` | `{label, count}` items, ordered by count descending, then label |
| POST | `/api/v1/projects/{key}/labels/rename` | write | `POST /projects/{key}/labels/rename` | `{from, to}`; `to: ""` removes; 200 + affected keys |
| **Releases** | | | | |
| GET | `/api/v1/projects/{key}/releases` | read | inside `/board` (`releases`) | **new**: newest first |
| GET | `/api/v1/projects/{key}/releases/{name}` | read | — | **later** (not built). Use `tickets?release=<name>`. |
| POST | `/api/v1/projects/{key}/releases` | write | `POST /projects/{key}/release` | `{name?, tickets?, comment?}` (today's `keys` becomes `tickets`); `Idempotency-Key`; **201** + `Location: /api/v1/projects/{key}/releases/{name}` + the release when it is new, **200** when the name existed (tickets added; ADR-0009 E5); `409 nothing_to_release` when nothing is ready; emits `release.created` + `ticket.moved` per ticket |
| DELETE | `/api/v1/projects/{key}/releases/{name}` | write | — | **new** (TKT-181): `{name}` is one percent-encoded segment (`%2F` for `/`); `?actor=`; **204**; `404` unknown project or name; `409 in_use` while any ticket (any status) carries the release; emits `release.deleted` |
| **Workflows** | | | | |
| GET | `/api/v1/workflows` | read | `GET /workflows` | `?project=KEY` returns the ones that project may see |
| POST | `/api/v1/workflows` | admin | `POST /workflows` | 201 |
| GET | `/api/v1/workflows/{id}` | read | — | **new** |
| PATCH | `/api/v1/workflows/{id}` | admin | `PATCH /workflows/{id}` | `mapping` for removed statuses; the built-in one → `409 read_only` (today 403) |
| DELETE | `/api/v1/workflows/{id}` | admin | `DELETE /workflows/{id}` | 204; in use → `409 in_use` |
| **Events** | | | | |
| GET | `/api/v1/events` | read | `GET /activity` (timestamps, 500 cap) | `after` / `before`+`order=desc`, `project`, `type`, `subject`, `actor`; `after=now` returns the head cursor. Event ids and cursors are `<epoch>.<seq>` and filter-independent. Responses carry `has_more`; a page may be short or empty while `has_more` is true (ADR-0009 E4). Another epoch, or a seq above the head, gives 410 `cursor_expired`. Events outlive deleted projects. The security events `account.*` (TKT-248: user created/updated, password reset/changed, token created/revoked, sessions revoked, login burst; subjects `user:<username>`, `token:<id>`, `address:<client address>`) are returned to the `admin` scope only; lower scopes get the feed without them and the same cursors. |
| **Admin** | | | | |
| GET | `/api/v1/tokens` | admin | — | TKT-84; never returns secrets. `user=NAME` (TKT-295): only that user's tokens; an unknown user → `400 validation_failed` |
| POST | `/api/v1/tokens` | admin | — | `{name, scope, expires_at?, user?}`; the secret is shown once; 201. With `user` the token acts as that user, capped by the user's role (TKT-243) |
| DELETE | `/api/v1/tokens/{id}` | admin | — | revoke; 204 |
| POST | `/api/v1/session` | none | — | **new** (TKT-243, ADR-0017): sign in with `{username, password}`; 200 with the caller (as `GET /me`) and the session cookie (`HttpOnly; SameSite=Lax`, `Secure` + `__Host-` under an https public URL). The request must come from the board's own origin (`Sec-Fetch-Site: same-origin`, else an allowed `Origin`), or `403 origin_not_allowed`. A wrong name, a wrong password and a disabled user are the same `401`; repeated failures → `429 rate_limited` + `Retry-After`; no user account at all → `409 conflict` |
| DELETE | `/api/v1/session` | none | — | sign out: the session ends on the server, the cookie is cleared; 204, also without a session |
| GET | `/api/v1/me` | read | — | `{principal, scope, auth, user}`: who the request acts as (`auth`: `session`, `token` or `none`); `401` tells a browser app to show its login page |
| POST | `/api/v1/me/password` | read | — | `{current_password, new_password}`; 204; every session of the user ends and the caller's is replaced; `409 conflict` when the caller is not a user |
| GET | `/api/v1/me/tokens` | read | — | **new** (TKT-295): the caller's own tokens, as `GET /tokens` shows them; every role; `409 conflict` when the caller is not a user (a service token, token-free mode) |
| POST | `/api/v1/me/tokens` | read | — | `{name, scope, expires_at?}`; 201 with the secret, shown once. `scope` at most the caller's role (`400 validation_failed`). **A login session only**: a token gets `403 session_required`. A name already on one of the caller's live tokens → `409 already_exists`; more than 20 live tokens (`LESTO_MAX_TOKENS_PER_USER`) → `409 conflict`; `expires_at` is required for a member or viewer and at most 366 days ahead (`400 validation_failed`, TKT-318); an admin may leave it out (never expires) or set it at most 3650 days ahead. Also deletes the caller's revoked and expired tokens beyond the newest 20 (TKT-326) |
| DELETE | `/api/v1/me/tokens/{id}` | read | — | revoke one of the caller's own tokens, also the one in use; 204; another user's id → `404` |
| DELETE | `/api/v1/me/sessions` | read | — | sign out everywhere else: the caller's other sessions end, this one stays; 204; a login session only (`403 session_required`) |
| GET | `/api/v1/users` | admin | — | user accounts in the order added, disabled ones included; never a password hash |
| POST | `/api/v1/users` | admin | — | `{username, password, role, display_name?, must_change_password?}`; 201 + `Location`; a one-time password by default; a name taken in any case, or by a service token → `409 already_exists` |
| PATCH | `/api/v1/users/{username}` | admin | — | any of `display_name`, `role`, `disabled`, `password` (a reset; with `revoke_tokens: true` the user's tokens are revoked in the same transaction, TKT-256); the username never changes (`username` in the body → `400`) and users are never deleted; the last active admin can't be disabled or demoted (`409 conflict`) |
| DELETE | `/api/v1/users/{username}/sessions` | admin | — | **new** (TKT-295): sign a user out everywhere: all their sessions end; 204; their tokens stay |
| GET | `/api/v1/people` | admin | — | **new** (TKT-231): notification recipients (project owners), in the order added; a person carries a Telegram chat id, so every people route is admin |
| POST | `/api/v1/people` | admin | — | `{name, telegram_chat_id, aliases?, projects?}`; 201 + `Location`; a name that exists in any case → `409 already_exists`; an unknown project key → `400 validation_failed` |
| PATCH | `/api/v1/people/{name}` | admin | — | any of `name`, `telegram_chat_id`, `enabled`, `aliases`, `projects` (lists replaced whole); `{name}` is one percent-encoded segment, matched without case |
| DELETE | `/api/v1/people/{name}` | admin | — | 204; the aliases, ownerships and delivery log go too |
| GET | `/api/v1/people/{name}/deliveries` | admin | — | what the notifier did per event, newest first (`sent`, `skipped_old`, `skipped_failed`); the newest 500 are kept |
| POST | `/api/v1/people/{name}/test` | admin | — | sends one real Telegram message; 200 `{sent, detail}`; `409 conflict` without a bot token; stores nothing |
| GET | `/api/v1/projects/{key}/owners` | admin | — | the people who own the project |
| PUT | `/api/v1/projects/{key}/owners` | admin | — | `{names}` replaces the list; an unknown name → `400 validation_failed`; 200 with the owners |
| GET | `/api/v1/backups` | admin | `GET /backups` | newest first |
| POST | `/api/v1/backups` | admin | `POST /backups` | take a snapshot now; 201 |
| GET | `/api/v1/export` | admin | `GET /export` | full JSON dump, not paginated (a document, not a list); also the import format |
| POST | `/api/v1/import` | admin | — | **later**, TKT-94 |
| GET | `/api/v1/audit` | admin | — | **later**, TKT-90 (built on events) |

## Gaps and changes against today

1. **New resources:**
   - releases (list; show is not built)
   - comments list and history list, per ticket
   - a single workflow
   - events
   - tokens
2. **Renamed in v1:**
   - comments take `actor`, not `author`
   - release `keys` becomes `tickets`
   - project workflow switch is `PUT`, not `POST`
   - `created_by`, `author` and `actor` in responses become `{principal, agent, display, service}`: `principal`
     is who authenticated; `agent` is the name the client sent in `actor`, self-declared, never to be used to
     identify anyone; `display` is the name to show (`bob via claude` for a person's agent, the person first;
     the agent's name alone for a service token or on an instance without accounts, but `agents via alice` when
     a service token names a user or another service token); `service` says the principal is a service token. In the
     legacy responses the `author` and `actor` texts follow the same rule
   - `/activity` becomes `/events`
3. **Removed from responses:**
   - internal ids (`id`, `project_id`, `parent_id`) on projects and tickets
   - `next_number`
   - legacy `release_name` (it is `release`)
4. **Status changes:**
   - a built-in workflow edit is 409, not 403
   - deletes are 204, not 200 with a body
5. **Out of scope for v1:**
   - global cross-project ticket search (filter per project; additive later)
   - comment edit and delete (not built)
   - attachments (none today)
6. **Legacy:** every `/api/...` route above keeps today's shape, with `Deprecation: @<unix time>` (RFC 9745) / `Sunset` / `Link`
   headers. The routes are removed in the first minor release after the public launch (owner decision
   O1, 2026-11-10).

## Owner decisions (2026-11-10)

All five were accepted as proposed; see ADR-0009 "Owner decisions".

| | Decision |
|---|---|
| O1 | Legacy `/api` removed in the first minor release after launch; until then it sends `Deprecation`/`Sunset` |
| O2 | Token-free mode trusts the whole tailnet as `local` admin; `REQUIRE_TOKEN=1` or a first user turns it off |
| O3 | `POST /projects` needs `write`; `DELETE /projects/{key}` needs `admin` (as in the table above) |
| O4 | Events are kept forever in v1; `/events` never prunes |
| O5 | `Idempotency-Key` now (TKT-115); `If-Match` later (TKT-114) |

## Conventions for every route (ADR-0009 revision 3)

- **Path templates.** Paths are stored as templates in the route table, with each route's allowed
  query parameters and `admin_fields`.
- **Method errors.** Wrong method → `405` + `Allow`. Unknown path → `404`, even without a token.
- **Limits.** `limit` is 1–200, default 50. Out of range → `400`, never clamped. `next_cursor` is
  `null` exactly when nothing is left.
- **Writes.** POST/PATCH/PUT need `Content-Length` (else 411) and JSON (else 415).
  `Idempotency-Key` works on POST/PATCH and is ignored elsewhere.
- **Responses.** Deletes → 204. Creates, releases included → 201 + `Location`.
- **Rate limits** (TKT-111, ADR-0009 §10). Every route but `health` is counted: per token or signed-in
  user (reads and writes apart) and per client address. Over a limit → `429 rate_limited` + `Retry-After`,
  nothing done. Counted responses carry `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset`.
  Numbers and settings: [reference](reference.md#rate-limits-tkt-111).

## MCP and CLI

They become v1 clients (TKT-104). Their tool and command names don't change. Gaps that matter to agents,
to be filed by TKT-106:

- MCP has no `delete_ticket`, `list_comments`, `list_releases`, label rename or workflow tools.
- MCP has no change-feed tool; `recent_activity` should move onto `/events`.
