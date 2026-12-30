# API parity inventory (TKT-106)

*Status: inventory for TKT-106, written against the v1 reference `docs/api/openapi-v1.json` (TKT-77), the
route table [api-v1.md](api-v1.md) and [ADR-0009](adr/0009-public-api-v1.md) §3 ("no private endpoints"). Owner:
backend-developer (Leo). `tests/test_openapi_spec.py` fails if a legacy route, MCP tool, CLI command or web UI
call is missing from this page.*

Every operation that the web UI, the CLI and the MCP server perform today is listed here with the legacy
route it uses and the v1 operation that covers it (by `operationId` in the spec). When there is no v1
operation, the row says **gap** and gives a proposal. The clients move to v1 in TKT-104. Until then they stay
on the legacy `/api` routes, which are frozen.

## 1. Legacy routes → v1

These are all 26 routes in `server.py` `ROUTES`.

| Legacy route | v1 operation | Change for clients |
|---|---|---|
| `GET /api/meta` | `getMeta` `GET /api/v1/meta` | `version` → `server_version`. `photos`, `stuck_days`, `statuses` and `status_labels` move into `ui` (unstable). Adds `api_version`, `status_kinds`, `scopes`. |
| `GET /api/health` | `getHealth` `GET /api/v1/health` | Without a token: `ok`, `version`, `build`. `exposed`, `backups`, `database` and `warnings` need `read` (token-free mode is admin). |
| `GET /api/backups` | `listBackups` `GET /api/v1/backups` | Paginated. Items add `created_at`. |
| `POST /api/backups` | `createBackup` `POST /api/v1/backups` | 201 with `{file, bytes, created_at}`, not `{backup}`. |
| `GET /api/export` | `exportAll` `GET /api/v1/export` | v1 serialisers: no internal ids. Adds `api_version` and `retired_project_keys`. Projects carry `releases`. |
| `GET /api/activity` | `listEvents` `GET /api/v1/events` | Event cursors instead of timestamps. Typed events instead of `{field, old, new}` rows. See gaps G1 and G2. |
| `GET /api/workflows` | `listWorkflows` `GET /api/v1/workflows` | Paginated, by id. `?project=` unchanged. |
| `POST /api/workflows` | `createWorkflow` `POST /api/v1/workflows` | 201 + `Location`. |
| `PATCH /api/workflows/{id}` | `updateWorkflow` `PATCH /api/v1/workflows/{id}` | Built-in workflow: `409 read_only` (was 403). |
| `DELETE /api/workflows/{id}` | `deleteWorkflow` `DELETE /api/v1/workflows/{id}` | 204. Built-in: `409 read_only`. In use: `409 in_use`. |
| `GET /api/projects` | `listProjects` `GET /api/v1/projects` | Paginated. `archived=true` (legacy also took `1`). |
| `POST /api/projects` | `createProject` `POST /api/v1/projects` | 201 + `Location`. A non-empty `path` needs admin. A retired key gives `409 already_exists` (detail `retired`). |
| `GET /api/projects/{key}` | `getProject` `GET /api/v1/projects/{key}` | No `id`/`next_number`/`workflow_id`. `workflow` is `{id, name}`. Adds `version`. |
| `PATCH /api/projects/{key}` | `updateProject` `PATCH /api/v1/projects/{key}` | Changing `path` needs admin. |
| `DELETE /api/projects/{key}` | `deleteProject` `DELETE /api/v1/projects/{key}` | Admin. 204. The key is retired. |
| `GET /api/projects/{key}/board` | `getBoard` `GET /api/v1/projects/{key}/board` + `listReleases` | Columns are capped at `per_column` (max 200), each with `count` and `next_cursor` (G3). `releases` is no longer embedded: use `listReleases`. |
| `POST /api/projects/{key}/workflow` | `setProjectWorkflow` `PUT /api/v1/projects/{key}/workflow` | PUT, admin. A workflow the project may not use: `409 conflict` (was 403). |
| `POST /api/projects/{key}/release` | `createRelease` `POST /api/v1/projects/{key}/releases` | `keys` → `tickets`. Response `{name, created_at, created_by, ticket_count, tickets}`: `release` → `name`. 201 new, 200 existing. Nothing ready: `409 nothing_to_release`. |
| `GET /api/projects/{key}/labels` | `listLabels` `GET /api/v1/projects/{key}/labels` | Paginated. |
| `POST /api/projects/{key}/labels/rename` | `renameLabel` `POST /api/v1/projects/{key}/labels/rename` | Unchanged. `to` is `null` in the result when the label was removed. |
| `GET /api/projects/{key}/tickets` | `listTickets` `GET /api/v1/projects/{key}/tickets` | Paginated, default `sort=number`. Adds the `parent`, `release`, `updated_since` and `created_since` filters. |
| `POST /api/projects/{key}/tickets` | `createTicket` `POST /api/v1/projects/{key}/tickets` | 201 + `Location`. `labels` and `blocked_by` are arrays only (G4). |
| `GET /api/tickets/{key}` | `getTicket` + `listComments` + `listHistory` | Comments and history are no longer embedded. |
| `PATCH /api/tickets/{key}` | `updateTicket` `PATCH /api/v1/tickets/{key}` | Arrays only (G4). `release_at` is not in v1 (G5). |
| `DELETE /api/tickets/{key}` | `deleteTicket` `DELETE /api/v1/tickets/{key}` | 204. `?actor=`. |
| `POST /api/tickets/{key}/comments` | `createComment` `POST /api/v1/tickets/{key}/comments` | `author` → `actor`. Returns the comment, not the ticket. |

**Across all routes**
- **Attribution:** `created_by`, `author` and `actor` become `{principal, agent}`.
- **`assignee`:** `null` when unassigned (was `""`).
- **`release`:** `null` when none.
- **Errors:** the envelope with `code`.

## 2. Web UI (`static/js/`, every request in `api.js`)

Every call goes through the page's `api(method, path, body)` helper (and `apiAll(path)`, which follows
`next_cursor`). No other code calls `fetch`. **Since TKT-106 the web UI calls `/api/v1` only**: the "v1
operation" column is what it uses, and the legacy column is history. `tests/test_openapi_spec.py`
(`WebUiUsesThePublicApi`) fails if a call site's method, path or query names are not an operation of
`docs/api/openapi-v1.json`. How the UI handles the gaps: G3, a column with a `next_cursor` is read to the end
through `listTickets?status=&sort=position` and the releases come from `listReleases` (the board stays complete,
no "load more"); G4, the ticket form's comma fields are split into arrays; G7, `archived=true`; the unread count
and the activity panel page `listEvents?order=desc&type=<ticket events>` with `before`, and "seen" stays a
server timestamp per project, so values saved in browsers before the switch still work.

| UI action | Legacy route | v1 operation | Notes |
|---|---|---|---|
| Health banner, version poll | `GET /api/health` | `getHealth` | The banner needs `read` for `backups`/`database`/`exposed` |
| Start-up enums and labels | `GET /api/meta` | `getMeta` | Reads `ui.photos`, `ui.stuck_days`, `ui.status_labels`, `ui.statuses` |
| Reload labels after a workflow edit | `GET /api/meta` | `getMeta` | |
| Sidebar project list | `GET /api/projects` | `listProjects` | Follow `next_cursor` (more than 50 projects) |
| Workflow editor: every project, archived included | `GET /api/projects` (`?archived=1`) | `listProjects?archived=true` | Send `true`, not `1` |
| Open a board | `GET /api/projects/{key}/board` | `getBoard` + `listReleases` | G3: columns over `per_column` need "load more" |
| Release dialog | `POST /api/projects/{key}/release` | `createRelease` | `keys` → `tickets`; result `name` |
| "Changes by others since you looked" | `GET /api/activity` (`?project&limit=1`, then `?project&since&limit=500`) | `listEvents?after=<cursor>&project=` | Store the event cursor instead of a timestamp; loop while `has_more` |
| Activity panel (project or all, by actor) | `GET /api/activity` (`?project&actor&limit=300`) | `listEvents?order=desc&project=&actor=` | G1 (history from before the events table), G2 (`actor` semantics) |
| Drag a card to another column | `PATCH /api/tickets/{key}` | `updateTicket` | `{status, actor}` |
| Drag within or across columns with a position | `PATCH /api/tickets/{key}` | `updateTicket` | `{status, position}`; a position-only drag emits no event |
| Open a ticket | `GET /api/tickets/{key}` | `getTicket` + `listComments` + `listHistory` | 3 requests |
| Save a ticket (fields and a comment) | `PATCH /api/tickets/{key}` | `updateTicket` | Split `labels` and `blocked_by` into arrays (G4) |
| Create a ticket | `POST /api/projects/{key}/tickets` | `createTicket` | Same |
| Delete a ticket | `DELETE /api/tickets/{key}` | `deleteTicket` | `?actor=web` |
| Labels dialog | `GET /api/projects/{key}/labels` | `listLabels` | Follow the cursor |
| Rename, merge or remove a label | `POST /api/projects/{key}/labels/rename` | `renameLabel` | |
| Workflows dialog | `GET /api/workflows` | `listWorkflows` | |
| Workflow choices in project settings | `GET /api/workflows` (`?project=KEY`) | `listWorkflows?project=` | |
| Create a workflow | `POST /api/workflows` | `createWorkflow` | Admin |
| Edit a workflow | `PATCH /api/workflows/{id}` | `updateWorkflow` | Admin; handle `409 read_only` |
| Delete a workflow | `DELETE /api/workflows/{id}` | `deleteWorkflow` | Admin |
| Switch a project's workflow | `POST /api/projects/{key}/workflow` | `setProjectWorkflow` (PUT) | Admin |
| Save project settings | `PATCH /api/projects/{key}` | `updateProject` | Sends `path` unchanged, so no admin needed unless it changes |
| Create a project | `POST /api/projects` | `createProject` | Admin if `path` is filled in |
| Delete a project | `DELETE /api/projects/{key}` | `deleteProject` | Admin |

**Not API:**
- `/`, `/static/*`, the manifest and face photos.
- The UI has no project archive action. The API has one (`PATCH archived`). That is a UI gap, not an API gap.

## 3. CLI (`bin/lesto`, also `tk` and `baton`)

| Command | Legacy route | v1 operation | Notes |
|---|---|---|---|
| `projects` | `GET /api/projects` | `listProjects` | Follow the cursor |
| `project-add` | `POST /api/projects` | `createProject` | `--path` needs admin |
| `board` | `GET /api/projects/{key}/board` | `getBoard` | Print `count` per column, not `len(tickets)` |
| `ls` | `GET /api/projects/{key}/tickets` | `listTickets` | Follow the cursor |
| `add` | `POST /api/projects/{key}/tickets` | `createTicket` | Split `--labels`/`--blocked-by` into arrays |
| `edit` | `PATCH /api/tickets/{key}` | `updateTicket` | Same |
| `show` | `GET /api/tickets/{key}` | `getTicket` + `listComments` | |
| `mv` | `PATCH /api/tickets/{key}` | `updateTicket` | |
| `comment` | `POST /api/tickets/{key}/comments` | `createComment` | `author` → `actor` |
| `rm` | `DELETE /api/tickets/{key}` | `deleteTicket` | 204: print the key, not the body |
| `release` | `POST /api/projects/{key}/release` | `createRelease` | `--only` → `tickets` |
| `release-rm` | none (v1 only) | `deleteRelease` | TKT-181. `lesto release-rm KEY NAME`: the name is percent-encoded as one path segment; prints `deleted release NAME`. `409 in_use` and `404` print the server's message and exit non-zero |
| `activity` | `GET /api/activity` | `listEvents?order=desc` | Format the events |
| `backup` | `POST /api/backups` | `createBackup` | Admin |
| `token` `create` | none (v1 only) | `createToken` | Admin; the secret printed once (TKT-84) |
| `token` `list` | none (v1 only) | `listTokens` | Admin; follows the cursor |
| `token` `revoke` | none (v1 only) | `revokeToken` | Admin |
| `token ... --local` | none | none | The bootstrap: writes the database directly, no HTTP |
| none | none | `listMyTokens`, `createMyToken`, `revokeMyToken`, `endMyOtherSessions`, `endUserSessions` | TKT-295: a user's own tokens and sessions, for the board (TKT-246). Not in the CLI or MCP: creating a token needs a login session, which neither has; `listTokens`' new `user` filter is not a CLI flag yet |
| `user add\|passwd\|disable\|enable\|list --local` | none | none | TKT-243: accounts written into the database directly, no HTTP (the first admin, a locked-out admin; `passwd --revoke-tokens` is TKT-256, `revoke_tokens` in `updateUser`). Over HTTP the same is `createUser` / `updateUser` / `listUsers`, used by the board, not by the CLI |
| `person` `add` | none (v1 only) | `createPerson` | TKT-231. Admin. `--chat`, repeatable `--alias` and `--project` |
| `person` `list` | none (v1 only) | `listPeople` | Admin; follows the cursor |
| `person` `rm` | none (v1 only) | `deletePerson` | Admin; the name is one percent-encoded path segment |
| `person` `test` | none (v1 only) | `sendPersonTest` | Admin. One real Telegram message; `sent: false` or `409 conflict` (no bot token) exits non-zero |
| `person` `deliveries` | none (v1 only) | `listPersonDeliveries` | Admin; follows the cursor |
| `owners` `set` | none (v1 only) | `setProjectOwners` | Admin. `lesto owners set KEY NAME...` (also `NAME,NAME`); no names clears the list |
| `owners` `list` | none (v1 only) | `listProjectOwners` | Admin |
| `snippet` | none (v1 only) | `getProject` | TKT-73: a CLAUDE.md block built client-side from the project's workflow statuses and kinds, in the CLI (`agent_snippet()`, the source of truth) and in the web UI (`static/js/snippet.js`, Project settings and after creating a project); tests/test_ui_logic.py checks both give the same text |
| `db`, `serve`, `mcp`, `--version` | none | none | Local commands, no HTTP |

**Other scripts on the legacy API**
- **`bin/restart`, `bin/remote-access`:** `GET /api/health`. They move to `/api/v1/health` (only `ok` is read) before legacy removal.

**CLI gaps, against v1** (proposed follow-ups; none blocks v1):
- project edit, archive and delete
- labels list and rename
- the workflows commands
- the releases list
- ~~tokens~~: `lesto token create|list|revoke` shipped with TKT-84 (plus `--local`, the bootstrap)
- export

## 4. MCP server (`mcp_server.py`)

| Tool | Legacy route | v1 operation | Notes |
|---|---|---|---|
| `list_projects` | `GET /api/projects` | `listProjects` | |
| `create_project` | `POST /api/projects` | `createProject` | |
| `get_board` | `GET /api/projects/{key}/board` | `getBoard` | `limit` → `per_column`. `count` and `more` come from `column.count` |
| `list_tickets` | `GET /api/projects/{key}/tickets` | `listTickets` | `query` → `q`; follow the cursor |
| `get_ticket` | `GET /api/tickets/{key}` | `getTicket` + `listComments` + `listHistory` | The tool promises comments and history |
| `create_ticket` | `POST /api/projects/{key}/tickets` | `createTicket` | |
| `update_ticket` | `PATCH /api/tickets/{key}` | `updateTicket` | |
| `move_ticket` | `PATCH /api/tickets/{key}` | `updateTicket` | |
| `add_comment` | `POST /api/tickets/{key}/comments` | `createComment` | `author` → `actor` |
| `release` | `POST /api/projects/{key}/release` | `createRelease` | `keys` → `tickets` |
| `recent_activity` | `GET /api/activity` | `listEvents?order=desc` | `since` (a time) has no v1 parameter: page newest first and stop at `occurred_at < since` (G6) |
| `watch_events` | none (v1 only) | `listEvents?after=` | TKT-157. No `after` sends `after=now` (head, no history); keeps `next_cursor`, loops on `has_more`; 410 `cursor_expired` becomes a tool error telling the agent to restart from now; `subject` accepts a bare ticket or project key |
| `delete_ticket` | none (v1 only) | `deleteTicket` | TKT-158. `actor` → `?actor=`. The description limits it to tickets made by mistake |
| `list_comments` | none (v1 only) | `listComments` | TKT-158. `after` → `cursor`; oldest first, full bodies |
| `list_releases` | none (v1 only) | `listReleases` + `listTickets?release=` | TKT-158. Newest first; the ticket keys come from `listTickets?release=<name>`, as the spec's description says |
| `update_project` | none (v1 only) | `updateProject` | TKT-158. `name`, `description`, `archived` only: no `path` (admin, set by a person) |
| `rename_label` | none (v1 only) | `renameLabel` | TKT-158. `to: ""` removes the label |
| `delete_release` | none (v1 only) | `deleteRelease` | TKT-181. `actor` → `?actor=`. The description says it only removes a release no ticket uses, and to move tickets off it first (`update_ticket` `release`) |

Errors from v1 operations reach the agent as `Error: <code>: <message>` (TKT-158).

**MCP gaps that matter to agents** (ADR-0009 api-v1.md "MCP and CLI"). These are proposed follow-up tickets; each is a thin wrapper over an existing v1 operation:

| Proposed tool | v1 operation | Why agents need it |
|---|---|---|
| ~~`delete_ticket`~~ | `deleteTicket` | Shipped with TKT-158 (see the table above) |
| ~~`list_comments`~~ | `listComments` | Shipped with TKT-158 |
| ~~`list_releases`~~ | `listReleases` | Shipped with TKT-158 |
| ~~`rename_label`~~ | `renameLabel` | Shipped with TKT-158 |
| `list_workflows` / `switch_workflow` | `listWorkflows` / `setProjectWorkflow` | Projects on custom workflows; left out on purpose (an admin decision for a person) |
| ~~`watch_events` (cursor-based)~~ | `listEvents?after=` | Shipped with TKT-157 (see the table above) |
| ~~`update_project`~~ | `updateProject` | Shipped with TKT-158 |

## 5. Gaps and decisions

What today's clients do that v1 doesn't cover one-to-one, with a proposal for each:

| # | Gap | Proposal | Who |
|---|---|---|---|
| G1 | The events table starts empty at migration `0004_api_v1`, so the activity panel and `recent_activity` lose everything from before the upgrade. Legacy `/activity` read history and comments. | 0004 backfills one event per history row and comment, in `(created_at, id)` order, with `actor = {principal: null, agent: <old actor>}` and `request_id` null. Status rows become `ticket.moved`, `created` rows `ticket.created`, other fields `ticket.updated`, comments `comment.created`. Alternative: the UI falls back to legacy `/activity` until removal. | Sven (TKT-139), Rafael |
| G2 | `actor` filter on `/events`: the UI and MCP filter by **agent** name (`web`, `backend-developer`); TKT-139's query filters on `actor_principal`. | `actor=` matches the principal **or** the agent (as the spec says). It stays a bounded scan (E4); no index needed. | Sven, Rafael |
| G3 | The board embedded every ticket. v1 caps each column at `per_column` (max 200). The Released column grows without bound, and the UI groups it by release. | No API change. The UI uses the column's `next_cursor` ("load more"), or `listTickets?release=<name>` per expanded release group. | Mila (TKT-104) |
| G4 | The UI and CLI send `labels`/`blocked_by` as comma strings. v1 takes arrays only. | Keep arrays-only (accepting strings later would be additive). The clients split. | Mila, Leo (TKT-104) |
| G5 | `release_at` (backdated release, TKT-34) is not in v1. | Out of scope: a one-off maintenance script. It stays on legacy and is deleted with the legacy routes. | Nora (confirm) |
| G6 | `recent_activity since=<time>`: events filter by cursor, not time. | Client-side: page `order=desc` until `occurred_at < since`. An `occurred_since` filter can be added later if needed. | Leo (TKT-104) |
| G7 | The UI uses `GET /api/projects?archived=1`. | v1 takes `true`/`false` only. The UI changes. | Mila |
| G8 | Comment edit/delete, `people` and `releases/{name}`: nobody does these today. | Later, as decided (ADR-0009 §3). Not in the spec. ~~`DELETE releases/{name}`~~ shipped with TKT-181 (`deleteRelease`); `GET releases/{name}` comes later. | — |

Decisions in the spec (TKT-77), ruled in ADR-0009 E7–E12, that the clients need to know:
- **Event subjects (E8):** keys are unique per subject type, instance-wide.
  - Releases are `KEY/name` and labels `KEY/label`.
  - `comment.created` has the **ticket** as its subject, so `subject=ticket:TKT-12` returns its comments too.
- **Event cursors (E7):** `/events` takes `after`/`before` only. There is no `cursor` alias.
- **Actor filter (E9):** `actor=` matches the principal **or** the agent, exactly. This settles G2.
- **Specific 409 codes (E10):**
  - `workflow_not_available`: switching to a workflow the project may not use (legacy 403)
  - `no_release_step`: releasing in a workflow without one (legacy 400)
  - `conflict` stays for the other business-rule refusals.
- **Representation (E11):**
  - `assignee` is `null` on output; input accepts `null` or `""` to clear it.
  - `labels`/`blocked_by` are arrays only; a comma string is `400 validation_failed` (`invalid_type`).
  - `archived` is `true`/`false` only.
- **Backups (E12):** `POST /backups` is `201` without `Location`.
- **Event type filter:** `type` takes a comma-separated list.
- **Tokens:** a new token's secret is `secret`, and it appears only in the `POST /tokens` response.
