# 0009. Public API v1

- Status: **Accepted (2026-11-10).** Approved by backend-developer (Leo) and qa-automation-engineer
  (Kenji) on revision 2, with their nits folded into revision 3. Accepted by product-owner (Nora)
  against TKT-103's list. Her non-blocking asks for implementers are filed on TKT-105, TKT-94, TKT-124
  and as a UI note: a `retired` detail code, a delete-dialog warning, and retired keys kept through
  export/import and `db copy`.
- Date: 2026-11-10. Revision 2 (same day) folds in the backend review (Leo, 17 points) and the QA review
  (Kenji, 28 points) on TKT-103, plus the owner's M1 deferrals. Revision 3 folds in the approval nits (Leo 1–4, Kenji 1–6). The precise rules are in
  [Appendix A](#appendix-a-normative-rules-revision-2). It fits ADR-0010 (database-agnostic storage).
- Deciders: software-architect (design), product-owner (acceptance), the owner (decisions listed at the end)
- Tickets: TKT-103 (this design), epic TKT-102; implemented by TKT-104 to TKT-112, TKT-77, TKT-84, TKT-91 to TKT-94,
  plus follow-ups filed from this design: TKT-115 (Idempotency-Key, M1), TKT-116 (comment edit/delete, M2), TKT-114 (ETag/If-Match/304)
- Route table: [`../api-v1.md`](../api-v1.md)

## Context

Today's `/api/...` (see [architecture.md](../architecture.md) §2, §6) is used by the web UI, `bin/baton`
and `mcp_server.py`. It has no version and no auth. Errors are `{"error": "<text>"}`. Lists return
everything, except `/activity`, which is capped at 500. Responses are raw table rows with a few fields
added (`ticket_dict`), so internal ids such as `id`, `project_id` and `parent_id` leak into the
contract. There is no reliable "what changed" feed: `/activity?since=` uses timestamps with one-second
resolution, and ticket history is CASCADE-deleted with the ticket.

The public launch turns whatever we ship into a contract. Some things are breaking to change later:
the URL scheme, the error format, pagination, the attribution shape and the event shape. Those are
decided here. Things that can be added later without breaking anyone are marked M2.

Constraints that do not move (requirement 12; ADR-0001 to ADR-0003): stdlib-only server; fsync'd
writes (WAL + `synchronous=FULL`); bind the port before touching the DB; every connection closed;
writes serialised by `_write_lock`.

Each section below gives the decision, then the options considered.

## 1. Base path, resources and versioning

**Decision**
- Base path **`/api/v1`**. The major version is in the path; it changes only for breaking changes
  (§13). `GET /api` returns `{"versions": ["v1"]}`.
- The **minor version** (`1.0`, `1.1`, ...) goes up with each additive change. It is reported in
  `GET /api/v1/meta` as `api_version` and on every v1 response as the header `API-Version: 1.3`.
  Clients never send it.
- **Resources** are plural nouns, addressed by their natural, immutable keys:
  - projects by `KEY` (`/projects/TKT`)
  - tickets by `KEY-N` (`/tickets/TKT-12`)
  - releases by name within a project (`/projects/TKT/releases/v0.2`, URL-encoded)
  - comments, workflows and tokens by integer `id`
  - events by an opaque `id`

  Project keys and ticket keys never change and are never reused in v1. Internal row ids (`id`,
  `project_id`, `parent_id`) are not exposed for tickets or projects.
- **Actions** that are not plain field edits are `POST` to a noun sub-path: `POST /projects/{key}/releases`
  (release Done tickets) and `POST /projects/{key}/labels/rename`. A project's workflow is a sub-resource
  set with `PUT /projects/{key}/workflow`.
- JSON only, UTF-8, `snake_case` field names. Every v1 response body is a JSON object, never a bare
  array, so fields can be added later.
- v1 responses are built by **explicit v1 serialisers** (allow-listed fields), not by dumping rows.
  A new DB column never appears in the API by accident.

**The unversioned `/api/...` routes** stay, **frozen**, as legacy aliases during the transition. They
keep today's request and response shapes, run the same handlers and the same write path, and get no
new features. Every legacy response carries:
`Deprecation: @<unix time>` (RFC 9745 date form; erratum E1), `Sunset: <date>` (once the date is set) and
`Link: </api/v1/...>; rel="successor-version"`.
The UI, CLI and MCP server move to v1 in TKT-104. Removal: the legacy routes were never public, so the
6-month promise (§13) does not apply to them. **Decided (owner, O1, 2026-11-10):** they are removed
in the first minor release after the public launch. Until then they send `Deprecation`/`Sunset`. The
launch release notes announce this, and old MCP processes still running in open Claude Code sessions
are covered until then.

**Considered:** version in a header (`Accept: application/vnd...+json; version=1`): invisible in logs
and curl examples, and it needs a vendor media type with the product name in it. Date-based versions
(Stripe-style): too heavy for us. Removing `/api` at launch: breaks the live instance's MCP sessions
mid-flight.

## 2. Name-neutral wire contract

**Decision.** No product name appears in paths, query parameters, headers, JSON fields, error codes,
event types or webhook headers. Every header is standard or generic: `Authorization`, `Idempotency-Key`,
`If-Match`, `ETag`, `Location`, `Allow`, `Retry-After`, `RateLimit-*`, `Deprecation`, `Sunset`, `Link`,
`API-Version`, `Request-Id`, `Idempotent-Replayed`, and the Standard Webhooks headers `Webhook-Id`, `Webhook-Timestamp`,
`Webhook-Signature`.

- The `Server` header is **not** part of the contract. It should stop naming the product and version
  (today `Baton/1.0`) to avoid disclosing it (TKT-38).
- **Token values are opaque.** A cosmetic prefix that helps secret scanners (`lsto_...`) is allowed,
  but clients must not parse it, so it may change with no notice.
- **Environment variables are client configuration, not wire contract.** The CLI, MCP server and
  Python client read `LESTO_URL` and `LESTO_TOKEN` first, then `BATON_URL` and `BATON_TOKEN`, then
  `TICKETING_URL`, through one shared lookup (ADR-0008). Server settings follow the same rule.
- The MCP server's registered name (`baton` → `lesto`) and tool names are covered by ADR-0008, not by
  this API.

## 3. Full parity, no private endpoints

**Decision.**
- The web UI, CLI and MCP server are ordinary v1 clients. Every endpoint they call is in the
  OpenAPI document. A test fails if `static/index.html` calls a path that the spec does not list
  (TKT-106).
- UI-only display data (face photo names, the stuck-days setting) lives in `GET /api/v1/meta` under a
  `ui` object. That object is documented but marked `x-unstable`: it is **excluded from the
  compatibility promise**, so it can follow the UI.
- The board is a **view**, `GET /projects/{key}/board`. For each column it returns the counts and the
  first `per_column` tickets (default 50, max 200), plus a `next_cursor` that continues on
  `/projects/{key}/tickets?status=...&sort=position`. No list is ever silently truncated.
- Gaps closed in v1 (details in api-v1.md):
  - releases as a list resource
  - paginated comments and history per ticket
  - tokens
  - events
  - **M2, by owner decision (2026-11-10):** `GET /projects/{key}/people` as its own resource (people
    stay in the project resource) and `GET /projects/{key}/releases/{name}` (`tickets?release=` covers
    it in M1).
- Comment edit and delete are **M2**. They only make sense once authorship is verified (TKT-88); in M1,
  anyone could edit anyone's comment.

## 4. Authentication, scopes, 401 and 403

**Decision**
- `Authorization: Bearer <token>` (TKT-84). Scopes are ordered: **read ⊂ write ⊂ admin**. Each route
  declares its scope in the route table. The same table drives the auth check, the OpenAPI document
  and the contract-test matrix. There are no ad-hoc checks inside handlers.
- **Scope rules:**
  - Every GET needs `read`, except admin reads: `/export`, `/backups`, `/tokens`, and `/audit` in M2.
  - Ticket, comment, link, label, release and project-create/update writes need `write`.
  - Deleting a project, writing workflows (create, update, delete, attach to a project), setting a
    project's `path`, backups, tokens and import need `admin`. `path` makes the server read files on
    its own disk, so it is the one field-level rule.
  - `GET /api/v1/health` (liveness and version only), `GET /api`, `GET /api/v1/meta` and
    `GET /api/v1/openapi.json` need no token. Health's backup details need `read`.
- **Token-free mode.** When the instance does not require tokens (bound to loopback and
  `REQUIRE_TOKEN` unset), a request **without** an `Authorization` header is accepted as the principal
  `local` with `admin` scope. A request **with** a token is always checked; a bad token is never
  silently treated as token-free.
  - **Note:** `tailscale serve` proxies from 127.0.0.1, so in token-free mode every device on the
    tailnet is `local` admin. That is today's trust model, made explicit, and the owner accepted it for
    M1 (O2, 2026-11-10). `REQUIRE_TOKEN=1` turns it off.
- **401 `unauthenticated`**: no token where one is required, or the token is malformed, unknown,
  revoked or expired. Sent with `WWW-Authenticate: Bearer`.
- **403**: authenticated but not allowed. Codes: `insufficient_scope` (the error names the required
  scope), `host_not_allowed` and `origin_not_allowed` (the TKT-51 checks, which stay ahead of auth), and
  `session_required` (TKT-295, ADR-0017 §10: an action only a login session may take, asked for with a token).
- Business-rule refusals are **not** 403. Editing the built-in workflow is `409 read_only` (today it is
  403).
- **Attribution (ADR-0004, ADR-0006).** Every write accepts `actor`, the agent name. It is a body field
  on POST/PATCH/PUT and `?actor=` on DELETE. The server sets the principal from the token: in M1 the
  token's name, `local` when token-free, the user in M2 (TKT-88). Wherever the API reports who did
  something (`created_by`, a comment's `author`, an event's `actor`, history entries), it uses one shape:
  `{"principal": "ci-nightly", "agent": "backend-developer"}`. Either part may be `null`. Client-sent
  `actor` never overrides the principal. Fixing this shape now means M2 accounts are additive.

**Considered:** a flat `actor` string, as today (M2 would have to change it, which is breaking); a
custom `Actor`/`On-Behalf-Of` header (one more thing for integrators, and the body field already works
on every client); 403 for "no token" (wrong: 401 tells the client to authenticate).

## 5. Errors

**Decision.** One envelope on every v1 error, 5xx included:

```json
{"error": {"code": "validation_failed", "message": "title is required",
           "field": "title", "details": [{"field": "title", "code": "required", "message": "title is required"}],
           "request_id": "8f3a1c2e"}}
```

- `code`: a stable `snake_case` identifier, the machine contract. `message` is for humans and may
  change.
- `field` and `details` appear on validation errors. `request_id` appears on every error. Every v1
  response also carries a `Request-Id` header (TKT-55's log id, now on all responses), and the body's
  `request_id` always equals it.
- **Which condition gives which code, and the order the checks run in:** Appendix A.1. The `details[].code`
  vocabulary is in A.2.
- **Status rules:**

  | Status | Codes |
  |---|---|
  | 400 | `bad_request`, `invalid_json`, `validation_failed`, `unknown_parameter`, `invalid_cursor` |
  | 401 | `unauthenticated` |
  | 403 | `insufficient_scope`, `host_not_allowed`, `origin_not_allowed`, `session_required` |
  | 404 | `not_found` |
  | 405 | `method_not_allowed` |
  | 409 | `conflict`, `already_exists`, `in_use`, `read_only`, `cycle`, `idempotency_key_reused`, `nothing_to_release` (E5) |
  | 410 | `cursor_expired` |
  | 411 | `length_required` |
  | 412 | `precondition_failed` |
  | 413 | `payload_too_large` |
  | 415 | `unsupported_media_type` |
  | 429 | `rate_limited` |
  | 500 | `internal_error` |
  | 503 | `unavailable` |

- **New codes may be added** (within the status that fits). Clients must handle an unknown code by its
  HTTP status class.
- **Unknown query parameters are a 400** (`unknown_parameter`), never a silently unfiltered list.
  Unknown body fields are ignored, so old clients keep working when fields are removed in v2.
- 5xx never includes internals; the details stay in the server log under `request_id` (TKT-55).

## 6. Lists: pagination, filtering, sorting

**Decision**
- **Cursor (keyset) pagination on every list.** Parameters: `limit` (default 50, max 200) and
  `cursor`. Response: `{"items": [...], "next_cursor": "..." | null}`.
  - Cursors are opaque, URL-safe strings: base64url JSON of `{v, sort, filter hash, last key values}`.
  - A **list** cursor is valid only with the same filters and sort, otherwise `400 invalid_cursor`.
    `limit` may change between pages. **Event cursors are the exception** (§7): they are
    filter-independent.
  - `next_cursor` is `null` exactly when there are no more items. The server fetches `limit + 1` rows
    to know, so there is never an empty last page.
  - `limit` outside 1–200 (or not an integer) is `400 validation_failed`, never silently clamped;
    loosening later is additive.
  - Keyset comparison uses row values, `(k1, k2) > (?, ?)`, which works the same on SQLite 3.15+,
    PostgreSQL and MySQL 8 (ADR-0010).
  - No list is silently truncated. There is no `total` in v1; counts come from the board and project
    resources. A `?count=true` option may be added later.
- **Ticket filters** (`GET /projects/{key}/tickets`):

  | Parameter | Meaning |
  |---|---|
  | `status` | comma-separated, OR; ids, labels or aliases as today |
  | `type`, `priority` | comma-separated, OR |
  | `assignee` | comma-separated, OR; an empty item means unassigned (`assignee=a,` = `a` or unassigned) |
  | `label` | repeatable, AND, case-insensitive; each value is one label, never split on commas |
  | `parent` | key, or `none` |
  | `release` | release name |
  | `q` | text search, case-insensitive substring. `%`, `_` and `\` are matched literally (escaped). Later served by the repository `search()` (TKT-66, ADR-0010), same parameter. |
  | `updated_since`, `created_since` | RFC 3339, **inclusive** (`>=`), normalised to UTC before comparing |
  | `blocked` | **M2** (owner decision 2026-11-10) |

  Filters combine with AND. A non-repeatable parameter given twice is `400 validation_failed`
  (detail `duplicate_parameter`).
- **Sorting**: `sort=<field>` or `sort=-<field>` (descending). In M1 the field is one of `number` (the
  default), `updated_at` or `position` (board order). Ties always break on `number`. Sorting on
  `priority`, `status` and `created_at` is **M2** (owner decision 2026-11-10); it is additive.
- **Guarantee:** with the default `sort=number`, paging returns every ticket that existed at the start
  **and was not deleted during the scan** exactly once, even while tickets are being added (numbers
  only grow).
  - Sorting on a mutable field (`updated_at`, `position`) is consistent per page. A ticket edited
    mid-scan may move across a page edge.
  - The board's per-column `next_cursor` **is** the tickets cursor for exactly
    `status=<that status>&sort=position`, so it continues on that query.
  - Integrators who need exact sync use the change feed (§7), not repeated scans.
- Other lists (projects, workflows, labels, releases, comments, history, tokens, backups, events) use
  the same `limit`/`cursor`/`items` shape, each with a fixed documented order.

**Considered:** offset/limit (simple, but rows skip or repeat when rows are inserted, and deep pages are
slow); Link headers only (harder to use from shell scripts than a body field); returning everything
(today: fails at scale and has no contract).

## 7. Change feed

**Decision**
- `GET /api/v1/events?after=<cursor>&project=&type=&subject=&actor=&limit=` returns events **oldest
  first**, as `{"items": [...], "next_cursor": "..."}`. `next_cursor` is present even when `items` is
  empty, so a poller simply stores it.
- **Where to start:** `after=now` returns no items, just the current head cursor. With no `after`,
  the feed starts at the oldest retained event.
- For the UI's newest-first activity panel: `GET /events?before=<cursor>&order=desc`.
  - `order` defaults to `asc`, which pairs only with `after`.
  - `order=desc` pairs only with `before`; omitting `before` starts at the head.
  - Any other combination is `400 validation_failed`: `after` with `before`, `before` with
    `order=asc`, or `after` with `order=desc`.
- **Event ids and cursors:**
  - The public event `id` is **`<epoch>.<seq>`**: `epoch` is 8 lower-case hex chars, `seq` a decimal
    integer, for example `"3f9a01c2.48213"`.
  - An event cursor **is** an event id. It is **filter-independent**: a poller may change `project`,
    `type`, `subject` or `actor` and keep its place.
  - The epoch is part of the id because `AUTOINCREMENT` state (`sqlite_sequence`, or a Postgres
    sequence) lives inside the database, so a restore re-issues sequence numbers. Without the epoch, a
    new event could collide with an old id and be dropped by a webhook receiver's dedupe.
- **Storage:** a new append-only **`events`** table (no foreign keys, so it survives deletes):
  - `seq` is `INTEGER PRIMARY KEY AUTOINCREMENT` (Postgres: `BIGINT GENERATED BY DEFAULT AS IDENTITY`; erratum E3).
  - Indexes on `(project, seq)` and `(subject_key, seq)`. *Erratum (2026-11-10, ADR-0010 §11): the
    subject index is `(subject_type, subject_key, seq)`. This is an index detail, not part of the API
    contract.*
  - It is written **in the same transaction as the change** (a transactional outbox), by the
    **shared write handlers** (the storage layer, ADR-0010). Legacy `/api` writes from the UI, CLI and
    MCP therefore reach the feed too, until they move to v1.
- **Ordering:** every write transaction takes the database-wide write lock first (`_write_lock` plus
  SQLite's single writer; on Postgres `pg_advisory_xact_lock`, ADR-0010 §3). So seqs become visible in
  commit order, and a reader never sees seq N+1 before N.
  - "No gaps" means **no committed event is ever skipped**.
  - Seqs are strictly increasing, and consecutive within one request.
  - Numeric gaps across requests are allowed (a rolled-back write on Postgres consumes a sequence
    value).
- **Restore safety:** a cursor whose epoch differs from the current one, or whose seq is above the
  current head, gets **`410 cursor_expired`**. The client resyncs from `after=now`. Every restore path
  rotates the epoch, and the rotation always happens **before the first request is served**
  (Appendix A.4).
- **Retention:** keep all events forever in v1 (owner decision O4). They are small, and an audit trail
  is wanted anyway (TKT-90 can build on the same table). Events are **not** part of `/export` or the
  mirror's JSON, so those don't grow without bound. The full-fidelity copy between backends is
  `lesto db copy` (ADR-0010 §9).
- `/events?project=X` still returns X's events after X is deleted. The filter matches the stored key;
  it doesn't 404. Deleted project keys are never reused (A.5), so the stored key stays unambiguous.
- Long-polling (`wait=`) is **reserved for M2**. With one thread per connection, held requests cost a
  thread each, so measure first (TKT-66).
- The legacy `/api/activity` keeps working as an alias. It is not part of v1; `/events` replaces it.

**Considered:** timestamps as cursors (today; one-second resolution, so gaps and duplicates); deriving
the feed from `history` + `comments` (CASCADE-deleted, no delete events); SSE or WebSocket push (later,
if ever; webhooks cover push for integrations, see TKT-114 for the UI).

## 8. Writes: retries, concurrency, formats

**Decision**
- **Idempotency (M1, TKT-115).** `Idempotency-Key` is accepted on every v1 POST, and on PATCH (a PATCH
  with `comment` appends, so it is not naturally idempotent). The exact rules (hash, what is stored,
  concurrency, validation, expiry) are in Appendix A.3.
  - In short: (principal, key) → request hash, status, response body and replayable headers.
  - Stored **only for 2xx**, **in the same transaction** as the write, and kept 24 hours.
  - A replay returns the stored response with `Idempotent-Replayed: true`.
  - The same key with a different request gets `409 idempotency_key_reused`.
  - PUT and DELETE are naturally idempotent. A repeated DELETE gets `404 not_found`, which clients
    treat as done.
- **Lost-update protection (M2, additive).** Tickets, projects and workflows get an integer `version`
  that goes up on every change to their v1 representation (rules in A.5); v1 exposes it from 1.0. Its timestamps have one-second resolution, so
  they can't serve this purpose. GET returns `ETag: "<version>"`. PATCH, PUT and DELETE accept
  `If-Match`, and a mismatch gets `412 precondition_failed`. `If-Match` stays optional, because partial
  PATCH already prevents most lost updates. The UI should send it when it saves a description. The same
  revision counter powers `If-None-Match` → `304` on GETs (TKT-114).
- **Responses:**
  - create: `201` with a `Location` header and the full resource. This includes **releasing**:
    `POST /projects/{key}/releases` creates a release, so it returns `201` with
    `Location: /api/v1/projects/{key}/releases/{name}` and the release (name, created_at, created_by,
    ticket keys). The `Location` URL only resolves once `GET releases/{name}` ships in M2; until then
    it identifies the release.
  - update, including `PUT /projects/{key}/workflow`: `200` with the full resource
  - action that creates nothing (label rename): `200` with a result object
  - delete: `204 No Content`
- **Formats:**
  - Timestamps are RFC 3339 in UTC with `Z`; whole seconds today. Clients must accept fractional
    seconds, so millisecond precision can be added later without breaking them. Input may carry any
    offset and is normalised to UTC.
  - Ticket key: `^[A-Z][A-Z0-9]{1,9}-[1-9][0-9]*$`. Lookups accept any case, and responses use upper
    case. Malformed keys (A.1) give a 404 in a path and a 400 in a body.
  - Release names: 1–60 chars, unique per project.
  - Enums in responses are **open**: `type`, `priority`, `status_kind`, event types and error codes may
    gain values, and clients must tolerate unknown values. Status ids are user-defined per workflow.
- Size limits from TKT-54 (1 MB body, `FIELD_LIMITS`) are part of the contract. Loosening them is
  additive. Tightening them is breaking, except as a security fix announced in the changelog.

## 9. Event model (shared by the feed and webhooks)

**Decision.** One envelope, used unchanged by `/events` (M1), webhooks (TKT-92, M2) and, as its base,
the audit log (TKT-90):

```json
{"id": "3f9a01c2.48213", "type": "ticket.moved", "occurred_at": "2026-11-10T19:02:11Z",
 "project": "TKT", "subject": {"type": "ticket", "key": "TKT-12"},
 "actor": {"principal": "ci-nightly", "agent": "backend-developer"},
 "request_id": "8f3a1c2e",
 "data": {"from": "in_progress", "to": "in_review",
          "ticket": {"key": "TKT-12", "title": "...", "status": "in_review", "type": "story",
                     "priority": "high", "assignee": "backend-developer"}}}
```

- **Types (M1)**, as `<subject>.<verb>`:
  - project: `project.created`, `project.updated`, `project.deleted`, `project.workflow_changed`
  - ticket: `ticket.created`, `ticket.updated`, `ticket.moved`, `ticket.deleted`
  - comment: `comment.created`
  - release: `release.created`, `release.deleted` (TKT-181: an unused release removed)
  - workflow: `workflow.created`, `workflow.updated`, `workflow.deleted`
  - label: `label.renamed`
  - account (TKT-248, ADR-0017 §10 as amended; returned to the admin scope only): `account.user_created`,
    `account.user_updated`, `account.password_reset`, `account.password_changed`, `account.token_created`,
    `account.token_revoked`, `account.sessions_revoked`, `account.login_burst`. Subjects: user `username`, token
    id, and for a login burst the client address.
  - M2 adds `comment.updated`, `comment.deleted` and token/user events. New types are additive.
- **One event per subject per kind of change.** A PATCH emits its events in a fixed order:
  1. `ticket.updated` (with `changes: {"assignee": {"old": ..., "new": ...}}`), if any field other than
     status changed
  2. `ticket.moved` (with `from`/`to`), if status changed
  3. `comment.created`, if the PATCH carried a comment

  Events from one request share a `request_id` and have consecutive seqs. The fan-out for bulk and
  cascading writes (release, project delete, workflow remap, label rename, `blocked_by`, position-only
  drags, no-op PATCHes) is in **Appendix A.5**.
- `data.ticket` is a small summary, so a bot can post without a second request.
  - Description changes appear as `"description": {"changed": true}`, without the text.
  - Comment bodies are included in full.
  - `ticket.deleted` carries the last summary.
- **Webhooks (M2):**
  - The body is exactly this envelope.
  - Signed per the Standard Webhooks spec (`Webhook-Id` = event `id`, `Webhook-Timestamp`,
    `Webhook-Signature: v1,<HMAC-SHA256>`).
  - Delivery is at-least-once, so receivers deduplicate on `id`.
  - A delivery thread reads the same `events` table. It never runs on, or holds the lock of, the
    write path.

## 10. Rate limits (M2, reserved now)

**Decision.**
- `429 rate_limited` with `Retry-After` (seconds) is reserved in v1 from day one.
- When limits ship (TKT-111), responses carry `RateLimit-Limit`, `RateLimit-Remaining` and
  `RateLimit-Reset`.
- Limits are in-memory token buckets keyed by principal (the token), with separate read and write
  buckets.
- The `local` principal (token-free mode) is unlimited by default, so single-user and loopback setups
  and the web UI are never throttled.
- ~~Per-address limits apply only to unauthenticated requests on a direct non-loopback bind. Behind a
  proxy (Tailscale serve) every peer is 127.0.0.1, so per-address limits are meaningless there.~~
  Superseded by the amendment below: since TKT-244 the client address behind a trusted proxy is known.

### Amendment (2026-12-28, TKT-111): the limits as shipped

Decided by software-architect in the design comment on TKT-111 (2026-12-28), for the team release: a server
on a public URL needs the limits now. Everything above stands except the struck bullet.

**Buckets.** In-memory token buckets in `lesto/ratelimit.py` (stdlib only): one lock, no database access,
nothing written, nothing at startup; a restart resets them. One server per database (ADR-0005), so there is
nothing to share between servers.

| Key | Counts | Setting | Default a minute | Burst |
|---|---|---|---|---|
| `("p", principal, "read")` | `GET`, `HEAD` of a token or session user | `LESTO_RATE_READ` | 1200 | 120 |
| `("p", principal, "write")` | every other method of that principal | `LESTO_RATE_WRITE` | 300 | 30 |
| `("a", client address)` | every request from that address | `LESTO_RATE_ADDR` | 6000 | 600 |

- The burst is one tenth of the minute number, at least 10; the refill is the minute number over 60 a
  second. A request takes one; a refused request takes nothing.
- The principal is what `authenticate()` returns: a service token's name, or a user's username (all of a
  user's tokens and sessions share the user's two buckets; usernames and token names are one namespace,
  ADR-0017). The `local` principal of token-free mode and an anonymous caller have no principal bucket.
- The client address is `accounts.client_address(peer, X-Forwarded-For, LESTO_TRUSTED_PROXIES)` (TKT-244):
  the peer, or behind a trusted proxy (default loopback) the rightmost forwarded entry that is not one.
  Never the raw peer behind a proxy, never a forwarded header from an untrusted peer. The address number
  is only a flood guard (a whole office can share one NAT address); fairness comes from the principal
  buckets.
- A request whose client address is loopback and that presents no `Authorization` header and no session
  cookie is not counted by address. In token-free mode that is the `local` caller, so loopback setups and
  their web UI are never throttled; in accounts mode such a request is anonymous and reads nothing.
- `0` means unlimited for that kind; `LESTO_RATE_LIMIT=off` switches all three off. A value that can't be
  read keeps the default and is reported at startup. No overrides per token (Step 2 of the on-prem plan may
  add them for agent identities).
- Bounded at 20,000 buckets. When full, buckets that have refilled completely are forgotten first (a new
  bucket starts full, so this changes nothing), then the least recently used half. Forgetting a bucket only
  ever favours its client.

**Where it hooks.** One place in each request pipeline, after the route is matched and before the handler
(A.1 steps 3a and 6a): `/api/v1` in `lesto/api/v1.py`, the legacy `/api` in `server.py`, both through
`limit_address()` and `limit_principal()`. The address bucket is checked before `authenticate()` touches the
database, so a flood of bad tokens costs a dictionary lookup and no read. The principal bucket is checked
right after `authenticate()`, before the scope check, so a request refused for its scope is counted too.
`/api/v1` and the legacy `/api` count into the same buckets.

**Not limited.** `GET /api/v1/health` and `/api/health`, static files and the web app shell (the connection
cap and the read timeout guard those, TKT-244), and requests that match no route (they read nothing). The
login route counts against the address bucket only; the login throttle (ADR-0017 §10) owns the rest.

**Response.** `429`, error code `rate_limited`, a message that names the class (read requests, write
requests, requests from this address) and the wait, and `Retry-After` in whole seconds, rounded up, at
least 1. The legacy `/api` sends the same message as `{"error": "<text>"}`. Every response to a counted
request carries, as whole numbers:

- `RateLimit-Limit`: the minute number of the bucket described
- `RateLimit-Remaining`: requests that bucket takes right now (at most its burst)
- `RateLimit-Reset`: seconds until that bucket is full

They describe the principal's read or write bucket when one counted the request, else the address bucket.
On a `429` they describe the bucket that refused. The login throttle's `429` carries `Retry-After` and no
`RateLimit-*` (it is another counter). A `429` is never stored by the Idempotency-Key layer (A.3 stores
2xx only, and the limit answers before the lookup).

**Out of scope.** Banning addresses, limits shared between servers, limiting in the reverse proxy, costs
per route, limits per token.

## 11. Discovery

**Decision**
- `GET /api/v1/openapi.json` serves the OpenAPI 3.1 document (TKT-77), without a token.
  - It is a committed, hand-maintained file, restricted to a small JSON Schema subset.
  - The contract tests (TKT-108) check it against the route table both ways (method, path template,
    scope, allowed query parameters), check it against a **frozen baseline**, and validate every
    response against it in strict mode. The mechanics are in Appendix A.6.
- `GET /api/v1/meta` returns `api_version`, `server_version` (the `VERSION` file), `build`, the enums
  (`types`, `priorities`, `status_kinds`, `scopes`) and the `ui` block (unstable). Without a token it holds
  nothing that names the machine: `ui.mcp.command` for a checkout (a path) is sent only with `read` (TKT-285).
  The rule: a field that names the host (a path, user, hostname) is never sent to a caller without `read` scope.
- `GET /api/v1/health` returns `{"ok": true, "version": ...}` without a token, and the backup details
  with `read`.

## 12. Implementation constraints (unchanged)

- Same process, same stdlib `http.server`, same write path, on top of the storage layer (ADR-0010):
  - **Request context.** Each request gets a context `ctx`: principal, scope, agent, request id.
    Handlers become `fn(ctx, tx, q, body, *groups)`, where `tx` comes from `store.read()` or
    `store.write(ctx)`. There are no thread-locals.
  - **One declarative route table.** Each entry holds method, **path template** (`/projects/{key}`,
    compiled to a regex and emitted as-is into OpenAPI), scope, **allowed query parameters** (and which
    may repeat), **`admin_fields`** (field-level scope, e.g. `path`), handler, and v1/legacy
    serialisers. `_api` enforces all of it. Handlers do no ad-hoc checks, except health (backup details)
    and meta (`ui.mcp.command` for a checkout) adding fields when `ctx.scope >= read`. Any further handler that
    does this needs an ADR amendment.
  - **Router.** A path that matches with the wrong method gets `405 method_not_allowed` with `Allow`.
    `do_PUT` is added, and `_body_length`'s 411 rule covers PUT. Checks that run before routing
    (`_refused`, `_body_length`) pick the v1 or legacy error envelope by the `/api/v1/` prefix.
  - **Errors.** `ApiError(status, message, code=None, field=None, details=None)`; when `code` is missing
    it is derived from the status. `Request-Id` replaces TKT-55's `os.urandom` id, so one id appears in
    the log, the header, the envelope and the events.
- Event rows and idempotency rows are written **inside** the existing write transaction. They add no
  extra fsync and no extra transaction, and they are never written outside the write lock.
- **Schema changes are numbered migrations, so TKT-68 comes first:**
  - new tables: `events`, `idempotency_keys`, `tokens`, `retired_project_keys`
  - `meta` rows: epoch, revision
  - columns: `version` on tickets, projects and workflows; a **`principal` column** next to
    `history.actor`, `comments.author`, `tickets.created_by` and `releases.created_by`. Legacy rows read
    as `{"principal": null, "agent": <old text>}`.
- Bind-before-DB, the integrity check and auto-restore are unchanged. Restore additionally rotates the
  epoch (A.4).
- Legacy and v1 share the handlers and the write path. The differences live in thin adapters: the
  serialiser, the error envelope, pagination, and the v1-only renames (`tickets`/`keys`,
  `actor`/`author`, 204 deletes, `409 read_only`).

## 13. Compatibility promise

- **When it starts:** with the public launch release. Until then, `/api/v1` is a preview and may
  change, with notes in the changelog.
- **Additive (allowed within v1):**
  - new endpoints
  - new optional query parameters and body fields
  - new response fields
  - new values of open enums
  - new error codes within a status
  - new event types
  - new optional headers
  - loosening limits
- **Breaking (needs v2):**
  - removing or renaming an endpoint, field, parameter, error code or event type
  - changing a field's type or meaning
  - making something optional required
  - changing a default (sort order, page size)
  - changing which status code a condition returns
  - tightening validation of input that used to be valid
  - **Exception:** security fixes, announced in the changelog.
- **Deprecation:** marked in the OpenAPI document and in responses (`Deprecation` per RFC 9745,
  `Sunset` per RFC 8594, `Link rel="deprecation"`). Notice is at least 6 months **and** one minor
  release before removal, and removal happens only in a new major version. After v2 ships, v1 keeps
  working for at least 6 months (TKT-110).
- **Enforcement:** contract tests fail `bin/test` on a breaking change (TKT-108). They diff against a
  frozen baseline that may only grow, and add behavioural golden tests for the breaks a schema can't
  show (Appendix A.6).

## M1 / M2 split (proposed changes for the PO)

- **M1** (breaking to retrofit, or core to the CI persona): base path and legacy aliases; the error
  envelope; cursor pagination, filters and sorting; the attribution object; the events table and feed;
  `Idempotency-Key`; the `version` field on resources; tokens and scopes (TKT-84); OpenAPI; contract
  tests.
- **M2** (additive): `If-Match`/`ETag` enforcement and `304`s (TKT-114); comment edit and delete;
  long-polling; webhooks; rate limits; MCP over HTTP; the Python client; `?count=true`.
- **Moved to M2 by owner decision (2026-11-10)**, on Leo's estimate, saving about 2 backend days; all
  additive:
  - sorting on `priority`, `status` and `created_at`
  - the `blocked` filter
  - `GET /projects/{key}/people` as its own resource
  - `GET /projects/{key}/releases/{name}`

  They are filed as an M2 story under TKT-102.

## Consequences

- One more table written on every change (`events`) and one per idempotent request: a little more I/O
  inside the same fsync. Expected to be negligible; TKT-66 measures it.
- Two serialisers (legacy and v1) live side by side until legacy is removed.
- The UI makes more, smaller requests (paginated comments and history). TKT-114's `304`s keep polling
  cheap.
- The route table becomes the single source for auth, docs and tests, which is a modest refactor of
  `ROUTES`.

## Owner decisions (2026-11-10)

The owner answered all five questions on 2026-11-10 and accepted each proposal. These are
decided. The ADR as a whole stays Proposed until backend and QA review it and the PO accepts it.

- **O1. When the legacy `/api` goes away: decided.** The unversioned `/api/...` routes are removed in
  the first minor release after the public launch. Until then every legacy response sends
  `Deprecation: @<unix time>` (erratum E1) and `Sunset: <date of that release>`, plus `Link rel="successor-version"` (§1).
- **O2. Token-free mode trusts the whole tailnet: decided, for M1.** With `tailscale serve`, every
  tailnet device counts as the `local` admin principal (§4). Operators who want more set
  `REQUIRE_TOKEN=1`. The question can be revisited with accounts in M2.
  *Note (2026-12-29, TKT-328, ADR-0017's amendment of that date):* this holds for `tailscale serve` only. Token-free
  mode now refuses a request that came through any other proxy (a forwarding header, or HTTP/1.0), and one that
  carries `Tailscale-Funnel-Request`; behind serve the request's `Host` is the `*.ts.net` name, which is the
  exception.
- **O3. Who may create projects: decided.** Creating a project needs `write`; deleting one needs
  `admin`. Setting `path` still needs `admin` (§4).
- **O4. Event retention: decided.** Events are kept forever in v1: no pruning (§7). `410 cursor_expired`
  stays reserved for restores, and for any future pruning, which would need its own ADR.
- **O5. Retries vs concurrency: decided.** `Idempotency-Key` ships in M1 (TKT-115). `If-Match`
  enforcement ships in M2 (TKT-114). The `version` field is exposed from 1.0 (§8).
- **Deferrals (2026-11-10).** On Leo's estimate, the owner moved four items to M2: sorting on
  `priority`, `status` and `created_at`; the `blocked` filter; `/people` as its own resource; and
  `GET releases/{name}` (§6, M1/M2 split).

## Errata and clarifications (2026-11-11, software-architect)

These came up during implementation (TKT-139, the deprecation policy, TKT-105). None of them breaks
anything: v1 is a preview until the public launch (§13), and each one either makes a rule more
precise or fixes a header value against its standard.

- **E1. `Deprecation` header value (RFC 9745).** The published RFC defines the value as a
  structured-field **date**: `Deprecation: @<unix seconds>`, the moment of deprecation. The draft's
  `true` is not valid under it. Every deprecation, whether a v1 endpoint, a v1 field or the legacy
  `/api` routes, sends the date form, with `Sunset` (RFC 8594, an HTTP-date) and
  `Link: <…>; rel="deprecation"` (plus `rel="successor-version"` on legacy routes). The contract tests
  (A.6) pin this form. The legacy routes' deprecation date is the release that ships v1 (TKT-104).
- **E2. Descending sorts break ties on `number` descending as well** (§6). So `sort=-updated_at`
  orders by `(updated_at DESC, number DESC)`. One row-value comparison (`<`) and one backward index
  read serve the page.
- **E3. `events.seq` on Postgres is `GENERATED BY DEFAULT AS IDENTITY`** (§7, the storage note), not
  `ALWAYS`. `lesto db copy` must insert the existing seqs, and it then resets every identity to
  `MAX+1` (ADR-0010 §9). Application code never supplies a seq; the TKT-139 tests assert it.
- **E4. Event pages can be short, and carry `has_more`** (§7). For a feed filtered only by `type` or
  `actor` (no index), the server scans a bounded window of at most 10,000 seqs per request.
  - The page can then hold fewer than `limit` items, even zero, while `next_cursor` still advances
    past the non-matching events. That is legal, because event cursors are filter-independent.
  - So every events response adds **`has_more`**: `true` when the server stopped at `limit` or at the
    window bound before the head, `false` when it reached the head.
  - Pollers loop while `has_more` is true, then wait. "Caught up" means `has_more: false`, never "the
    page was empty".
- **E5. Releasing** (§8, A.2, the TKT-105 gap):
  - With nothing in the ready status (or none of the given `tickets`), `POST /projects/{key}/releases`
    gets **`409 nothing_to_release`**. It's a state conflict, not bad input, so it falls under A.1
    step 15. Added to the 409 codes in §5.
  - A given key that isn't in the ready status gets `400 validation_failed` (field `tickets`, detail
    `invalid_value`).
  - **Releasing under a name that already exists adds the tickets to that release.** That is today's
    behaviour (`ensure_release` registers a name once), and the release keeps its original
    `created_at`/`created_by`. The response is `200` with the release when the name existed, and `201`
    + `Location` when it was created.
- **E6. The deprecation policy's floor** (docs/api/deprecation-policy.md §9.3): "at least 6 months
  **and** one minor release, removal only in a new major" is the §13 rule, confirmed as written.
  Whether security fixes are promised for the old major during its 6 months (§9.2) is a product call,
  left to product-owner (Nora).

- **E7. `/events` has no `cursor` parameter** (2026-11-11, TKT-77). It takes `after` or `before` only:
  event ids are already cursors. One way to do it, no alias.
- **E8. Event subjects are unique per subject type, instance-wide** (TKT-77):
  - project → `KEY`
  - ticket → `KEY-N`
  - workflow → its id
  - release → **`KEY/name`**
  - label → **`KEY/label`**

  A project key never contains `/`, so the prefix is unambiguous. `comment.created` takes the
  **ticket** as subject (the comment is in `data.comment`), so `subject=ticket:KEY-N` includes its
  comments.
- **E9. `actor=` on `/events` matches the principal OR the agent, exactly** (TKT-77/106 G2). In
  token-free mode every principal is `local`, so filtering on the principal alone would be useless.
  It's an unindexed filter, so the E4 bounded scan applies.
- **E10. Specific 409 codes** (TKT-77), added to §5's open list:
  - `workflow_not_available`: `PUT /projects/{key}/workflow` with a workflow the project may not use
    (legacy 403)
  - `no_release_step`: releasing in a project whose workflow has no ready/released statuses (legacy
    400)
  - both are business rules, so A.1 step 15
- **E11. Representation details** (TKT-77):
  - `assignee` is `null` when unassigned. Storage keeps `''`. Input accepts `null` or `""` to clear.
  - A project's `workflow` is `{id, name}`.
  - `labels` and `blocked_by` are **arrays only** in v1; a comma string is `400 validation_failed`
    (detail `invalid_type`), and clients split.
  - Booleans are JSON `true`/`false` in bodies. In queries `archived=true|false` only; anything else
    is a 400.
- **E12. `POST /backups` returns `201` without `Location`** (TKT-77). A snapshot is a file, not an
  addressable API resource; the body names it. This is a documented exception to §8's
  create → `Location` rule.

- **E13. The E4 window, precisely** (2026-11-11, TKT-139). The 10,000-seq window applies to every
  feed request with a `type` filter, and to an `actor` filter combined with `project` or `subject`.
  Those filters have no index there, so a rare type inside a busy project would otherwise scan the
  whole project. `actor` alone is served exactly by its two indexes (principal, agent), with no
  window. Responses follow E4: possibly short pages, `has_more`, and `next_cursor` advancing past
  non-matching events.
- **E14. Backfilled history** (TKT-139, G1). Revision 0004 turns every surviving history row and
  comment into an event, in chronological order, below every live event:
  - `data.backfilled: true`, no ticket snapshot
  - `actor {principal: null, agent: <old text>}`
  - `request_id` is `backfill-h<id>` or `backfill-c<id>`
  - clients that only want live changes skip events with `data.backfilled`

- **E15. Tokens** (2026-11-12, TKT-84):
  - **`POST /tokens` is exempt from idempotent replay** (A.3). Its response holds the only copy of
    the secret, and storing that in `idempotency_keys` would put secrets into the database, snapshots
    and the mirror. A retry with the same key mints a second token. Clients should give tokens unique
    names and revoke a duplicate. (Possible later refinement: a replay answers `409` with the existing
    token's id and never the secret.)
  - The principal is the token's **name**. `local` is reserved for token-free mode. Lookup is by the
    secret's SHA-256 on a unique index, which is the comparison: digests of high-entropy secrets leak
    nothing through timing.
  - A presented token is always checked, **health included**. If the database can't be asked (schema
    not serving, external DB unreachable), the answer is `503`, never a pass. Monitoring probes should
    not send a token to `/health`.
  - **The bootstrap** `lesto token create|list|revoke --local` writes straight into the instance's
    database. It needs the database file or its credentials, which is the server's own trust, so it
    needs no token and no loopback check. It refuses a database that isn't at head and the name
    `local`.
  - **On an instance that requires tokens, the web board is API-only until M2 adds cookie login**
    (ADR-0006). The UI must say so plainly on a 401.
- **E16. Health details are all-or-nothing, by scope** (2026-11-12, TKT-163). `exposed`, `backups` and
  `database` appear together when the caller has `read` scope, and are all absent otherwise; never a
  subset. A token-less call on a token-free instance is admin (A.1), so it always gets them. So a
  token-less `200` with only `ok`, `version` and `build` means the instance requires tokens. Clients
  that need the details (bin/deploy) test for `database`, not for an auth flag; health carries none.
  Changing either rule is a contract change.
- **E17. Data invariants hold on the legacy routes too** (2026-11-12, TKT-172). The freeze covers the
  legacy routes' shapes and features, not the rules of the data. An invariant that A.5 states for the
  data (today: a deleted project's key is never reused) is enforced on every write path. A legacy
  route then refuses in its own shape and with an existing status: `POST /api/projects` with a
  retired key gets `409 {"error": "project key '<KEY>' belonged to a deleted project and can't be
  reused"}`. That is a bug fix, not a contract change; new fields, statuses or features still never
  reach the legacy routes.

## Appendix A. Normative rules (revision 2)

These rules come from the backend and QA reviews on TKT-103. They are part of the decision: the
contract tests (TKT-108) and the implementation stories build exactly this.

### A.1 Order of checks, and condition → status/code

Every **v1** request goes through these steps in this order. The first one that fails decides the
response. **Legacy `/api` routes keep today's order** (`_refused`, then 415, then routing), because they
are frozen; A.6's golden legacy tests pin that order.

| # | Check | Result on failure |
|---|---|---|
| 1 | Host allow-list; `Origin` on writes (TKT-51) | `403 host_not_allowed` / `403 origin_not_allowed` |
| 2 | Route match on the path template | `404 not_found` (unknown path, **even without a token**: the route list is public in the spec, so a 404 reveals nothing) |
| 3 | Method allowed for that path | `405 method_not_allowed` + `Allow` |
| 3a | Rate limit of the client address (§10 amendment, TKT-111; not on `health`) | `429 rate_limited` + `Retry-After` |
| 4 | Body framing for POST/PATCH/PUT: `Content-Length` present, not chunked, ≤ 1 MB | `411 length_required` / `413 payload_too_large`. A DELETE without a body is fine. |
| 5 | `Content-Type: application/json` on POST/PATCH/PUT | `415 unsupported_media_type` |
| 6 | Authentication: **any `Authorization` header present is checked**, on every route including the token-free `meta`/`openapi`/`health` | `401 unauthenticated` + `WWW-Authenticate: Bearer`. See the rules below. |
| 6a | Rate limit of the principal, read or write (§10 amendment; not on `health` or the login) | `429 rate_limited` + `Retry-After` |
| 7 | Scope: route scope, then `admin_fields` | `403 insufficient_scope`; the error names the scope, and the field for a field-level rule |
| 8 | Query parameters: unknown, duplicated non-repeatable, bad values (`limit`, cursor, dates) | `400 unknown_parameter` / `400 validation_failed` / `400 invalid_cursor` |
| 9 | `Idempotency-Key` header format | `400 validation_failed` (field `Idempotency-Key`) |
| 10 | Body parse: not JSON / not an object | `400 invalid_json` / `400 bad_request` |
| 11 | Body validation (types, required, limits, enums, malformed keys in the body) | `400 validation_failed` with `field` + `details` |
| 12 | Idempotency replay lookup (after auth, under the write lock) | a replay of the stored 2xx response, or `409 idempotency_key_reused` |
| 13 | Path parameters are canonical keys (§8 pattern), and the resource exists (project, ticket, workflow, comment) | `404 not_found` |
| 14 | `If-Match` (M2) | `412 precondition_failed` |
| 15 | Business rules | `409 conflict` / `already_exists` / `in_use` / `read_only` / `cycle` |
| — | DB unreachable or pool exhausted (ADR-0010) | `503 unavailable` + `Retry-After` |
| — | Anything unexpected | `500 internal_error` |

**Consequences of this order**

- **Scope before existence.** A read token deleting a missing ticket gets `403`, not `404`, so
  existence doesn't leak.
- **Read token on a write.** In token-free mode, a request *with* a read-scope token that tries to write
  gets `403`, even though sending no token at all would have been admin. That's on purpose: a
  presented token is always taken at its word.
- **Malformed keys in the path** (`/tickets/TKT-012`, `/tickets/x`, `/projects/1A`) get `404
  not_found` **at step 13**. The template's `{key}` still matches at step 2, so auth and scope come
  first: with tokens required, no token gives 401, and a read token on a DELETE gives 403. A canonical key matches §8's pattern, case-insensitively and without leading zeros. Today's
  lookup regex is more permissive; v1 tightens it. The same malformed key **in a body** (`parent`,
  `blocked_by`, release `tickets`) gets `400 validation_failed`, with detail `invalid_format`.

**Body**

- An empty body (`Content-Length: 0`) on POST/PATCH/PUT is `{}`, then validated as usual (for example
  `title` is required).
- A body that is valid JSON but not an object gets `400 bad_request`.
- Unknown body fields are ignored.

**Authentication**

- The scheme is case-insensitive (RFC 7235), so `bearer x` is fine.
- `Basic …`, any other scheme, `Bearer` with no value, or two `Authorization` headers all get `401`.
- A proxy-injected header is checked like any other.
- **Token-free mode** applies only when the bind host is loopback per `is_loopback()` (TKT-57):
  127.0.0.0/8, `::1`, or `localhost` resolving only to loopback. `0.0.0.0` or any other bind requires
  tokens.
- **Revocation and expiry** take effect on the next request; there is no cache. Creating a token with
  `expires_at` in the past is `400`.
- **Field-level `path` rule.** On create, a `path` that is present and non-empty needs admin. On
  update, a `path` that is present and **different from the stored value** needs admin; `null` and
  `""` count as values. A rejected request applies nothing.

**Secrets.** Neither a token secret nor its hash ever appears in `/tokens`, `/export`, `/events`, the
logs or any error. The secret is shown once, in the 201 response to `POST /tokens`.

### A.2 `details[].code` vocabulary

These codes are open: new ones may be added.

| Code | Meaning |
|---|---|
| `required` | a required field is missing |
| `invalid_type` | the value has the wrong type |
| `invalid_format` | the value has the wrong shape (key, date, cursor shape, header) |
| `invalid_value` | not one of the allowed values (enum, status not in the workflow) |
| `too_long` / `too_many` | over a length or count limit (FIELD_LIMITS) |
| `out_of_range` | a number outside its range (`limit`) |
| `duplicate_parameter` | a non-repeatable query parameter given twice |
| `not_found` | a referenced key in the body doesn't exist |
| `retired` | the project key belonged to a deleted project and can't be reused (A.5) |

### A.3 Idempotency-Key (TKT-115)

**The key**
- 1–200 printable ASCII characters (0x21–0x7E). Anything else gets `400 validation_failed`
  (detail `invalid_format`).
- Honoured on v1 POST and PATCH. Ignored on GET, PUT and DELETE (naturally idempotent), and ignored
  on legacy `/api` routes (frozen).
- The scope of a key is the **principal**. In token-free mode every client is `local`, so two
  independent clients reusing a key collide (`409`). Clients should use UUIDs.

**Request hash**
- `sha256(method + "\n" + route template + "\n" + canonical path params + "\n" + canonical JSON body)`.
  - Canonical path params are keys **upper-cased** (`tkt-12` and `TKT-12` are the same request) and
    release names URL-decoded.
  - Canonical JSON means `sort_keys=True` and `separators=(",", ":")`.
- `actor` is part of the body, so it counts.
- The same key on a different path or body gets `409 idempotency_key_reused`.

**What is stored**
- Only **2xx** responses, together with the status, the body and the replayable headers (`Location`,
  `ETag`).
- The row is written in the write transaction, after the response body is built and before commit.
- An `ApiError` or a 5xx rolls back, so a retry re-executes.

**Concurrency.** The lookup happens under the write lock (in-process `_write_lock` plus the database
lock, ADR-0010). A concurrent duplicate waits, then replays.

**Replay**
- Auth and scope run first, so a revoked token gets `401`, not the stored response.
- The stored status, body, `Location` and `ETag` come back with `Idempotent-Replayed: true`.
- `Request-Id` is new: it is this request's id.
- A replay emits no events.

**Expiry**
- Rows older than the TTL are purged by an indexed DELETE inside a write transaction; there is no
  extra thread.
- The TTL is `IDEMPOTENCY_TTL_SECONDS` (default 86400), which is also the test seam.
- **The lookup itself treats a row with age ≥ TTL as absent**, whether or not the purge has removed it
  yet, so the request re-executes and the row is replaced.
- Stored bodies sit in snapshots for at most that long, which is acceptable.

### A.4 Epoch rotation and restore paths

The epoch is stored in the `meta` table. It is rotated, in the same transaction as the step that
follows the restore and **before the first API request is served**, by every path that can roll data
back:

- `recover_if_needed` when it restores a missing or corrupt DB, from local snapshots or from the
  mirror.
- `bin/restore <file>` (it rotates before the server restarts).
- `lesto db copy` (ADR-0010 §9) and JSON import into an empty instance (TKT-94).
- External DB (ADR-0010): rollback detection (below) covers an operator's own restore.

**Startup order** (matches ADR-0010 §4):
1. Restore, remembering whether one happened.
2. Migrate. A restored older snapshot may not have the `meta` table until it is migrated.
3. Rotate the epoch, if a restore happened or rollback was detected.
4. Serve.

**Why requests can't race the rotation.** The server binds before `init_db`, but it serves no request
until `serve_forever` starts after `init_db`, and on an external DB it returns `503` until it is ready.
So no request is answered with the old epoch after a restore.

**Rollback detection**, for restores Lesto can't see (a snapshot copied by hand, a `pg_restore`):
- The data dir keeps a sidecar file, `state.json`, holding `{epoch, head_seq}`. It is updated at each
  snapshot or export and at shutdown.
- At startup, if the database has the same epoch but its head seq is **below** the sidecar's, the
  data went backwards, so the epoch is rotated.
- **Known limits:**
  - A hand restore when the sidecar is lost too.
  - A kill -9 followed by a hand restore of a snapshot whose head seq is still at or above the stale
    sidecar value. The sidecar is only written at snapshots, exports and shutdown.
  - In both cases the backstop is that a cursor seq above the head gets 410 (§7).
- **Empty feed.** On an empty events table, the head cursor is `<epoch>.0`. A cursor equal to the head
  is valid: `200` with no items.

### A.5 Fan-out, `version` bumps and keys

| Write | Events | `version` bumps |
|---|---|---|
| Ticket PATCH | `ticket.updated` (non-status fields), then `ticket.moved`, then `comment.created` (§9) | the ticket, if any representation field changed |
| No-op PATCH (all values equal) | none | none; `updated_at` unchanged too |
| Position-only change (drag within a column) | **none** (board order is presentation) | **none**, and **`updated_at` doesn't change** either, so a drag never makes someone else's `If-Match` fail and never shows up in `sort=updated_at` pages or `updated_since` polls |
| Move with position | `ticket.moved` | yes |
| `blocked_by` change | `ticket.updated` with `changes.blocked_by` (keys before and after) | the blocked ticket only, not the blockers |
| Comment (POST or PATCH `comment`) | `comment.created` | none: comments are their own resource |
| Release | `release.created` (name, keys), then `ticket.moved` per ticket with `data.release` | each released ticket |
| Label rename or merge | `label.renamed` only, with `{from, to, tickets: [keys]}`; no per-ticket events | each affected ticket |
| Workflow PATCH with remap, or project workflow switch | `workflow.updated` or `project.workflow_changed`, then `ticket.moved` per remapped ticket with `data.reason = "workflow_remap"` | the workflow or project, plus each remapped ticket |
| Ticket delete | `ticket.deleted` (last summary); no events for its comments | n/a |
| Project delete | `project.deleted` only, with `data.ticket_count`. It implies every ticket in it is deleted; there are no per-ticket events. | n/a |

**What bumps `version`.** Any change to a field in the resource's v1 representation, except `position`
and derived fields (`blocked`, `status_since`, `comment_count`, `last_comment_at`, `children`,
`blocks`). Every bulk path bumps: `release`, `rename_label` and `remap_tickets`.

**Keys are never reused.** Deleting a project records its key in `retired_project_keys`, and creating
a project with a retired key gets `409 already_exists` with detail code `retired`. So ticket keys and event `project` values stay
unambiguous. This is a small product change: today a deleted key can be reused.

### A.6 Contract tests (TKT-108)

- **Frozen baseline.** `tests/contract/openapi-v1.baseline.json` is kept apart from the served spec.
  It only grows. Regenerating it is an explicit command, and its commit must state the `api_version`
  minor bump.
- **Stdlib diff, served spec vs baseline.** It fails on any of these:
  - a removed path, method, parameter, response field, error code or event type
  - optional → required
  - a type change
  - a closed enum losing a value
  - a tighter `maxLength`, `maximum` or `pattern`
  - a changed response status for an operation
  - a changed documented default (`limit`, `sort`)
- **Schema subset.** The spec may use: `type` (including `"null"`), `properties`, `required`,
  `items`, `enum`, `maxLength`, `maximum`, `minimum`, `pattern`, `$ref`, `additionalProperties`. No
  `oneOf`/`anyOf`/`allOf`. That keeps the validator a ~150-line stdlib module.
- **Open enums** are marked `x-open-enum: true` (type, priority, status_kind, event type, error code),
  so a new value doesn't trip the diff.
- **Strict validation.** Response validation in tests is strict: an undocumented field fails, which
  catches serialiser leaks. Clients stay tolerant. Anything marked `x-unstable` (`meta.ui`) is excluded
  from both the diff and the strict check.
- **One source for limits.** `FIELD_LIMITS` (TKT-54) and the spec's `maxLength` come from one source,
  or a test checks that they match.
- **Golden behavioural tests** cover what a schema can't show:
  - default sort and page size
  - the A.1 order and condition → status/code map
  - legacy `/api` response shapes, plus their `Deprecation` and `Link` headers (and `Sunset` once
    dated), until O1 removal
  - the A.5 fan-out
- **Parity test (TKT-106).** It normalises template-literal paths (`/api/v1/tickets/${key}` →
  `/tickets/{key}`) and covers `static/index.html`, `bin/baton` and `mcp_server.py`.
- **Dialects.** The contract suite runs on every backend the CI matrix has (ADR-0010 §8).
