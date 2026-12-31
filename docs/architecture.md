# Lesto architecture

*Status: describes the code on `main` as of 2026-12-18 (schema revision `0006_accounts`). Owner: software-architect.
Decisions and their reasons live in [`adr/`](adr/README.md). This page says what the system is,
not what it should become. Functions are cited by name, not line number, because line numbers drift.*

Lesto (formerly Baton, [ADR-0008](adr/0008-rename-to-lesto.md)) is a single-process tracker:
one server process serves a JSON API and a single-page web app on top of one database, a SQLite file by default
or PostgreSQL 15+. Every other client (the MCP server for agents, the CLI, curl) talks to that process over HTTP.

## 1. Components

| Component | File | Runs as | Talks to |
|---|---|---|---|
| HTTP server, legacy `/api`, static files | `server.py` | one long-lived process (launchd or systemd) | the database, filesystem (backups, mirror, agent files, `static/`) |
| Public API v1 | `lesto/api/` | inside the server | the Store |
| Accounts (passwords, sessions, roles, login throttle) | `lesto/accounts.py` | inside the server | the Store |
| Storage | `lesto/storage/` | inside the server | SQLite or PostgreSQL |
| Telegram notifier (optional) | `lesto/notify/` | a thread of the server | Telegram's Bot API |
| Web app | `static/index.html`, `static/login.html`, `static/app.css`, `static/boot.js`, `static/js/*.js` (ES modules) | browser tab or installed PWA | `/api/v1/*` on the same origin |
| MCP server | `mcp_server.py` | one stdio process per MCP client session | `LESTO_URL` over HTTP |
| CLI | `bin/lesto` (`bin/tk`, `bin/baton` aliases) | short-lived process per command | `LESTO_URL` over HTTP; `user`, `token --local`, `db`, `restore`, `snapshot` open the database themselves |
| Package and installer | `pyproject.toml`, `lesto/cli.py`, `lesto/setup.py`, `lesto/service.py`, `packaging/` | `lesto serve`, `lesto setup`, `lesto service` | |
| Ops scripts | `bin/setup`, `bin/start`, `bin/restart`, `bin/install-service`, `bin/restore`, `bin/remote-access`, `bin/test` | shell | launchd or systemd, Tailscale, the server's port |
| Tests | `tests/*.py`, `tests/harness.py` | `bin/test` (stdlib `unittest`) | throwaway `server.py` subprocesses on temp dirs and random ports |

The server depends on SQLAlchemy and Alembic (plus `psycopg` for PostgreSQL), installed by `bin/setup` into `.venv`
from hash-pinned lock files ([ADR-0001](adr/0001-stdlib-only.md) as amended by
[ADR-0010](adr/0010-database-agnostic-storage.md)). The clients and the web app use only the standard library and the
browser: no build step, no runtime third-party code.

```
   Browser / PWA            AI coding agents               Terminal / scripts
   polls every 5 s          (one MCP process per           bin/lesto, curl
        |                    client session)
        |                          |  stdio JSON-RPC
        |                    mcp_server.py
        |  HTTPS (tailnet or      |                              |
        |  TLS proxy)             |  HTTP + JSON                 |  HTTP + JSON
        v                          v                              v
  +---------------------------------------------------------------------+
  | server.py   BoundedServer (threads, capped) on 127.0.0.1:7777        |
  |   Host allow-list, Origin, JSON Content-Type                         |
  |   authenticate(): Bearer token, session cookie, token-free, anonymous|
  |   /api/v1 -> lesto/api      /api (legacy, frozen) -> ROUTES          |
  |   writes: one lock + one transaction; backup_loop; notifier          |
  +---------------------------------------------------------------------+
        |  lesto/storage (SQLAlchemy Core)         |  backup API, file copies
        v                                         v
   data/lesto.db (+ -wal, -shm)        data/backups/lesto-YYYYmmdd-HHMMSS.db
   or PostgreSQL                       $LESTO_MIRROR_DIR/lesto-latest.{db,json}
                                       $LESTO_MIRROR_DIR/daily/lesto-YYYYmmdd.{db,json}
```

## 2. Request flow

`main()` builds a `BoundedServer((HOST, PORT), Handler)`: a `ThreadingHTTPServer` with one thread per connection, at
most `LESTO_MAX_CONNECTIONS` (100) of them, and a socket timeout (`LESTO_REQUEST_TIMEOUT_SECONDS`, 30). `Handler`
dispatches by method, to one of two API pipelines: **`/api/v1`** (`Handler._v1` → `lesto/api/v1.py:handle`, its own
route table, one error envelope, `Idempotency-Key`, change feed; the web app, CLI and MCP server use it) and the
**legacy `/api`** (`Handler._api` with `ROUTES`, frozen and deprecated). The numbered steps below describe the legacy
pipeline and what the two share; v1's own order is [ADR-0009](adr/0009-public-api-v1.md) Appendix A.

1. **Request checks** (`Handler._refused`, TKT-51). Every request, page or API, must carry a `Host`
   on the allow-list (`host_allowed`, built once at import by `_allowed_host_names`: loopback names,
   this machine's hostname, `LESTO_HOST`, the host of `LESTO_PUBLIC_URL`, plus `LESTO_ALLOWED_HOSTS`, default `*.ts.net`
   or nothing with a public `LESTO_PUBLIC_URL`). This
   blocks DNS rebinding. Non-GET requests also need `Content-Type: application/json` (else 415), and
   an `Origin` header, if present, must pass the same allow-list (else 403). This blocks CSRF from
   other sites. Then comes **authentication**, `lesto/api/v1.py:authenticate()`, shared by both APIs
   ([ADR-0017](adr/0017-user-accounts-sessions-and-roles.md) §6): an `Authorization: Bearer` token is always checked;
   else the session cookie; else, on a loopback bind with no user account, no public `LESTO_PUBLIC_URL` (TKT-296) and neither
   `LESTO_AUTH=accounts` nor `LESTO_REQUIRE_TOKEN=1`, the caller is `local` with admin scope (token-free mode), unless the request looks proxied (a forwarding header or HTTP/1.0, and not `tailscale serve`'s `*.ts.net` Host; TKT-328); else it is anonymous and every
   route that needs a scope answers 401. Each route declares a scope (`read` ⊂ `write` ⊂ `admin`); a user's role
   (`viewer`, `member`, `admin`) is that scope. A cookie-authenticated write must also be same-origin.
   Every response, errors included, also carries security headers (`Handler.end_headers` →
   `security_headers()`, TKT-56): a `Content-Security-Policy` that allows only this origin
   (`script-src 'self'`, `style-src-elem 'self'`, `style-src-attr 'unsafe-inline'`; no inline code, TKT-129),
   `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: same-origin`.
2. **Static files** (`do_GET` for non-`/api/` paths). `/`, `/index.html` and any path outside
   `/static/` return `static/index.html` (the app routes by URL hash, `#KEY`). `/static/...` is served
   from disk with a path-traversal check. Files are read on every request and sent with
   `Cache-Control: no-store`, so a changed file is live immediately.
3. **API** (`Handler._api`). `ROUTES` is a list of `(method, regex, handler)`; the first match wins.
   `_body_length` checks the body before reading it (TKT-54): POST/PATCH need `Content-Length`
   (else 411), chunked bodies are refused, and anything over `MAX_BODY_BYTES` (1 MB) is 413. The body
   must be a JSON object; for writes, `check_field_lengths` enforces `FIELD_LIMITS` (title 300,
   description/comment 64 KB, at most 50 labels of 64 chars, ...). The query string goes through
   `parse_qs`, so every query value is a list.
4. **Transaction** (TKT-118, ADR-0010 §3). If the schema isn't being served (`SCHEMA_STATE` is
   `newer`, `pending`, `blocked` or `unknown`), every API call except health gets `503` +
   `Retry-After: 60`. Otherwise `tx_mode` picks how the handler runs:
   - **GET:** inside `with STORE.read(ctx) as tx:`, one deferred `BEGIN` read transaction.
   - **Other methods:** inside `with STORE.write(ctx, on_commit=mark_dirty) as tx:`. That takes the
     in-process write lock, then `BEGIN IMMEDIATE`. It commits (fsync'd) or rolls back on any
     exception, and calls `mark_dirty` after the commit, still under the lock.
   - **`backup_now`:** `STORE.locked()`, the write lock with no transaction.
   - **`health`:** no database.

   The connection is opened per transaction (`NullPool`) and closed when the block exits, on every
   path. A connection that raised a driver error is invalidated. The response is written only after
   the block exits. `SQLITE_BUSY` past `busy_timeout` becomes `StoreBusy`, which the API answers with
   `503` + `Retry-After: 5`.
5. **Response.** `_send` serialises with `json.dumps(indent=1)`; POST returns 201, others 200.
   `ApiError(status, message)` becomes `{"error": message}` with that status; invalid JSON is 400;
   anything else is logged with its traceback under a random id and returned as
   `500 {"error": "internal error", "id": "<id>"}` (TKT-55). Errors carry only a message string;
   v1 answers with its own envelope and stable codes.

Legacy handlers have one signature, `fn(ctx, tx, q, body, *path_groups)`, and return plain dicts/lists.
- `ctx` is the `RequestContext` from `authenticate()`: the principal (a username for a session or a user's token, a
  service token's name, `local` in token-free mode), the client's `actor` as `agent`, the request id, the scope and
  how the request was authenticated (`ctx.auth`).
  The account rules (password hashing, usernames, the login throttle) are `lesto/accounts.py`, stdlib only.
  The API rate limits (TKT-111) are `lesto/ratelimit.py`, stdlib only and in memory: both pipelines ask it for
  the client address before `authenticate()` and for the principal after it, and answer `429` + `Retry-After`.
  Each legacy route's scope is in `LEGACY_SCOPES`.
- `tx.<repo>` are the SQLAlchemy Core repositories in `lesto/storage/repos/`.
- `server.py` contains no SQL and doesn't import SQLAlchemy; an `ast` lint enforces both.
Serialisation helpers (`project_dict`, `ticket_dict`, `workflow_dict`, `release_dicts`) shape the
JSON. `ticket_dict(full=True)` adds comments, history, `blocks` and `children`.

## 3. Data model

The schema is defined once, in `lesto/storage/schema.py`, and built and changed only by Alembic revisions in
`lesto/storage/migrations/` (SQLite and PostgreSQL). On SQLite the engine sets `foreign_keys = ON` on every
connection, so the `ON DELETE` clauses are enforced. Beside the tables below there are tables for API tokens, the
change-feed `events`, idempotency keys and metadata.

```
workflows 1---* projects 1---* tickets 1---* comments
    |              |   |          |  \---* history
    *              |   |          |   \--- parent_id -> tickets (same project, SET NULL)
workflow_access *--/   |          *
                       |        links (blocker_id, blocked_id) -> tickets, any project
                       1---* releases   (joined to tickets by project_id + name, no FK)
```

| Table | Key columns | Notes |
|---|---|---|
| `projects` | `key` UNIQUE, `next_number`, `archived`, `path`, `workflow_id` | `key` is the ticket prefix (2-10 chars). `next_number` hands out ticket numbers. `path` points at the project's repo, read for agent names (`agent_names`). `workflow_id` is NOT NULL with an FK to `workflows` (ON DELETE RESTRICT) since revision 0002; `key` is stored upper case (CHECK). |
| `workflows` | `name`, `name_key` UNIQUE (Python `str.lower()` of the name), `statuses` (JSON), `visibility` (`all`/`selected`, CHECK), `builtin` (one row at most) | `statuses` is an ordered list of `{id, label, color, kind}`; kinds are `waiting`, `active`, `finished`, `ready`, `released` (`STATUS_KINDS`). Validated by `validate_statuses`. The Default workflow is `builtin=1` and read-only. |
| `workflow_access` | (`workflow_id`, `project_id`) | Which projects may see a `selected` workflow. |
| `tickets` | (`project_id`, `number`) UNIQUE, `status`, `status_since`, `position` REAL, `parent_id`, `release_name` | `status` is a status id from the project's workflow; it is a plain string, not a foreign key. `status_since` is set in the same write as every status change. `position` orders cards within a column. `assignee` and `created_by` are free text. Key = `projects.key || '-' || number`; ticket numbers are never reused. |
| `ticket_labels` | (`ticket_id`, `label_key`) PK, `project_id`, `label`, `ordinal` | A ticket's labels in order (`ordinal`); `label` is the exact spelling, `label_key` its `str.lower()`, so a ticket never carries two spellings of one label. `project_id` is denormalised for the per-project label list and filter. |
| `comments` | `ticket_id`, `author`, `body` | `author` is free text. |
| `history` | `ticket_id`, `field`, `old_value`, `new_value`, `actor` | Append-only by convention (no code updates or deletes rows) but CASCADE-deleted with the ticket. `field` values: `created`, `status`, `title`, `assignee`, `type`, `priority`, `labels`, `parent_id` (ticket keys; rows from before 0002 were rewritten from row ids), `blocked_by`, `release`, `description` (value `(edited)`). Project, workflow and delete events are not recorded. |
| `links` | (`blocker_id`, `blocked_id`) UNIQUE, CHECK not equal | Blocked-by relations, across projects. `set_blockers` rejects self-links and cycles. A ticket is `blocked` while any blocker's status is not a finished kind in its own project's workflow. |
| `releases` | (`project_id`, `name`) UNIQUE | Registered by `ensure_release`; tickets carry the name in `release_name`. |

**Notifications (revision 0005, TKT-231).** Four tables beside the model above, read and written only by
`repos/people.py`:

| Table | Key columns | Notes |
|---|---|---|
| `people` | `name`, `name_key` UNIQUE, `telegram_chat_id`, `enabled`, `cursor_seq` | A notification recipient, not an account. `cursor_seq` is the last `events.seq` the notifier has passed for this person; it starts at the feed's head and only moves forward. |
| `person_aliases` | (`person_id`, `alias_key`) PK, `alias` | Other names the person acts under; used only to suppress their own events. CASCADE with the person. |
| `person_projects` | (`person_id`, `project_id`) PK, index on `project_id` | The projects a person owns. CASCADE with the person and with the project. |
| `notification_log` | `person_id`, `event_seq`, `outcome`, `detail`, index (`person_id`, `id`) | What the notifier did per event (`sent`, `skipped_old`, `skipped_failed`); pruned to the newest 500 per person. Never holds the bot token. |

**Accounts (revision 0006, TKT-242, ADR-0017).** Two tables and one column, read and written only by
`repos/users.py`, `repos/sessions.py` and `repos/tokens.py`:

| Table | Key columns | Notes |
|---|---|---|
| `users` | `username`, `username_key` UNIQUE (Python `str.lower()`), `password_hash`, `role` (CHECK `viewer`/`member`/`admin`), `must_change_password`, `disabled_at`, `password_changed_at` | A login, not a notification `people` row. `password_hash` is one self-describing string (algorithm and parameters inside it). A user is disabled, never deleted, because history keeps the username as text. |
| `sessions` | `token_hash` UNIQUE, `user_id` (CASCADE, indexed), `created_at`, `last_seen_at`, `expires_at` | Only the SHA-256 of the cookie's id is stored. `expires_at` is the absolute lifetime; the idle timeout is `last_seen_at` plus a setting. |
| `tokens.user_id` | nullable FK to `users` (NO ACTION), indexed | The token's owner. NULL is a service token, as every token was before accounts. |

The tables are Telegram-specific for now; generic webhooks (TKT-92) reuse the pattern (a cursor per
destination over `events`).

Indexes (revision 0002): `tickets(project_id, status, position)`, `tickets(parent_id)` (partial),
`ticket_labels(project_id, label_key, ticket_id)`, `comments(ticket_id, id)`, `comments(created_at)`,
`history(ticket_id, id)`, `history(created_at)`, `workflow_access(project_id)`, `links(blocked_id)`; the unique
`links(blocker_id, blocked_id)` serves lookups by blocker. Every constraint is named by the naming convention.

**Schema evolution** is by Alembic revision only (`ensure_schema`, below), with the applied revision stored in the
database. Timestamps are ISO-8601 UTC.

**Derived values** are computed per request, not stored: comment counts, `blocked`, project status counts, label counts
(`project_labels`), and `people` (agent names parsed from `<project path>/.claude/agents/*.md`,
cached by file mtimes in `_people_cache`).

**Storage layer (TKT-118, ADR-0010).** All SQL lives in `lesto/storage/`:
- `schema.py`: Core `Table`s on one `MetaData`, shared with Alembic.
- `repos/`: one repository per table group, behind `store.py`'s `Store`.
- `engine.py`: the SQLite engine's event hooks.
- `durability.py`: stdlib `sqlite3` for the integrity check and snapshots, outside the engine.
- `runner.py` + `migrations/`: Alembic (TKT-68).

**PostgreSQL** ([ADR-0010](adr/0010-database-agnostic-storage.md), `pg.py`, `pgserver.py`): a pooled engine, an
advisory lock for writes, and a lease so that only one server serves a database. The server binds its port first and
answers 503 until the database is reachable and migrated. Setup and limits: [operations/postgres.md](operations/postgres.md).

## 4. Storage and durability

Lesto runs on machines that lose power or sleep without warning, so durability shaped most of the server
([ADR-0002](adr/0002-sqlite-wal-synchronous-full.md), [ADR-0003](adr/0003-bind-port-before-touching-db.md)).

**Writes.** The SQLite engine (`lesto/storage/engine.py`) uses `NullPool`, one connection per
transaction. Its `connect` hook sets `isolation_level=None` (the pysqlite recipe), then
`journal_mode = WAL`, `synchronous = FULL`, `foreign_keys = ON` and `busy_timeout = 10000`. Its
`begin` hook emits `BEGIN IMMEDIATE` for `store.write()` and `BEGIN` for `store.read()`. So a committed
transaction is fsync'd before the API call returns. Engines use `hide_parameters=True`.

**Startup** (`main` then `init_db`), in this order:

0. Refuse a non-loopback `LESTO_HOST` without `LESTO_ALLOW_REMOTE=1` (exit 2, TKT-57).
1. Bind the port. If that fails (another instance owns it), log, sleep 60 s and exit 1, without
   touching the DB. launchd's `KeepAlive` retries later. Run from a terminal, it exits 1 at once with a hint
   instead (TKT-177): the running Lesto may be this one; a second instance needs its own `LESTO_PORT` and
   `LESTO_DATA_DIR`, and the clients `LESTO_URL`. The instance-lock refusal (step 3) does the same in a terminal.
   "A terminal" means stdin is a TTY and the server is not a systemd unit's own process: with `INVOCATION_ID`
   set, `SYSTEMD_EXEC_PID` (systemd 248+) names neither the server nor its parent. A desktop terminal that a
   user unit started inherits both variables and still counts as a terminal (TKT-280).
2. `migrate_legacy_db`: rename `data/baton.db`, else `data/ticketing.db` (+ `-wal`, `-shm`, main file last) to
   `data/lesto.db` once, only at the default location (TKT-15, TKT-99).
3. `recover_if_needed`: if the DB file exists and `db_is_healthy` passes (`PRAGMA integrity_check`
   plus a `SELECT` from `projects`, on a read-only connection), continue. If it fails, move the DB and
   its `-wal`/`-shm` into `data/corrupt-<ts>/`. If it is missing or was quarantined, copy in the first
   healthy file from `recovery_candidates()`: local snapshots newest first, then the mirror's
   `lesto-latest.db` (then the pre-rename `baton-latest.db`, `ticketing-latest.db`), then the mirror's daily
   copies newest first, any prefix. A missing DB with no candidates is
   a fresh install.
4. `ensure_schema` (`lesto/storage/runner.py`, TKT-68):
   - **pre-Alembic database:** `legacy_prepare`, the structural verifier, then stamp `0001_baseline`
   - **current is head:** continue, without importing Alembic
   - **pending revisions:** each revision's `preflight` hook and the 3× free-disk check; a
     `lesto-premigrate-<from>-<ts>.db` snapshot (capped at 3, once per `<from>`); then
     `alembic upgrade head` under the migration flock
   - **newer, pending without auto-migrate, blocked or unknown:** stay up with 503s and the state in
     health
   - **failed upgrade:** close the socket, back off, exit

   The instance flock on `<data dir>/lesto.lock` is taken in `main` right after the bind, before
   step 2.
5. `make_backup("startup")`, only when serving.
6. Start the `backup_loop` thread and, when a Telegram token file is set, the notifier thread (below), then
   `serve_forever`.

**Snapshots** (`make_backup`): `sqlite3.Connection.backup` into `lesto-<YYYYmmdd-HHMMSS>.tmp`
(local time), switch the copy to `journal_mode=DELETE` so it is one self-contained file, fsync it,
`os.replace` it to `.db`. Taken at startup, every `LESTO_BACKUP_MINUTES` (10) by `backup_loop` when
`_dirty` is set, on `POST /api/backups`, and at shutdown (the `finally` in `main` snapshots if dirty). `backup_loop` and shutdown hold `_write_lock` while they
snapshot, mirror and prune, so no write lands half-way and the dirty flag is cleared correctly.

**Stopping** (TKT-348, TKT-349). SIGTERM (launchd, systemd, `bin/restart`) and Ctrl-C do not raise anything
into the running code. The handler (`stop_on_signals`) records the request and does nothing else: two attribute
stores, no call, no system call, no lock, no log line, because a Python signal handler runs on top of whatever the
main thread is doing, itself included. So short a handler does not nest in practice, and it is harmless if it
does: the two stores give the same result however often they run. What wakes the accept loop is the byte that
Python's own C-level handler, which cannot nest, writes to the server's pipe (`signal.set_wakeup_fd`). `BoundedServer.serve_forever` is our own copy of
socketserver's loop; it reads the flag before every accept and returns, and the `finally` in `main` (or
`serve_external`) runs the shutdown steps: notifier, token-use flush, the snapshot or export, the state file,
the mirror, the lease, the instance lock. The request is never cleared.

The first of those steps is `ignore_stop_signals`: SIGTERM and SIGINT are set to ignored, so once it is done the
kernel drops them and no handler runs (until then a further signal runs the handler above, which changes nothing). **The shutdown cannot be interrupted by a second signal**, however many
arrive, so a snapshot or the lease release is never cut half way; and a signal that arrives while Python exits
does not kill the process: a stop that finished ends with exit status 0. (After a failed start on a server
database the signals stay on until the failure back-off is over, so that a stop ends the back-off at once.) If
a step hangs, the service manager's kill timeout ends it (launchd `ExitTimeOut`, systemd `TimeoutStopSec`), or a
person runs `kill -9`. That is safe: a killed server loses nothing that an API call had answered (WAL with
`synchronous=FULL`; on PostgreSQL the lease ends with its connection), and the next start runs the integrity
check as after a power cut. A step that raises ends the process with its traceback and status 1, as before.

Nothing in Python writes to the pipe, and the server process never closes it: after a close its descriptor
numbers could belong to a snapshot or the database, where a signal's byte would be corruption. Requests still
in flight when the process exits are cut, as before; each write is one transaction, so it is there whole or not
at all.

**Retention** (`prune_backups`): keep the newest `KEEP_RECENT` (24), then the first snapshot per hour
for 48 h, per day for 30 days, per ISO week for a year. Bounded at about 150 files whatever the
snapshot rate. Snapshot names with the old `baton-` and `ticketing-` prefixes are included (`SNAP_PREFIXES`).

**Mirror** (`mirror_snapshot`, optional, `LESTO_MIRROR_DIR`: any folder, e.g. an external disk, a NAS mount or a synced folder): after
each snapshot, write `lesto-latest.db`, `lesto-latest.json` (`export_all` of the snapshot, opened
read-only) and `daily/lesto-<YYYYmmdd>.{db,json}` (one per day, overwritten during the day), each via
temp file + `os.replace`, then delete a pre-rename `baton-latest.*`/`ticketing-latest.*` (stale after
TKT-99; their content is also in that day's old-prefix daily copy). Daily files of any prefix older than
`LESTO_MIRROR_KEEP_DAYS` (90) are deleted. A mirror
failure is recorded and logged but never fails the local snapshot.

**Monitoring** (`backup_health`, in `/api/health`): last snapshot and mirror times, last errors (with
directories cut by `hide_paths`, TKT-55), and `unsaved_since`. `/api/health` also reports `version`
(the release, from the `VERSION` file, TKT-67), `build` (the static-file stamp) and `exposed`. It produces warnings when snapshots or the mirror are failing, or when changes have
been unsnapshotted for more than two intervals plus a minute. The UI shows them as a red banner.

**Manual tools.** `bin/restore` lists or restores snapshots; `GET /api/export` (admin) returns a JSON dump of
projects, tickets with comments and history, and workflows. It holds no users, tokens, sessions or notification
recipients. After any restore every login session is deleted (ADR-0017). Database snapshots and mirror copies hold
password and session hashes.

The steps above are SQLite's. On PostgreSQL there are no snapshots or mirror: back up with `pg_dump`.

**Logs** (`log`, `rotate_log_if_needed`): launchd points stdout/stderr at `data/logs/server.log`; the
server rotates it at 5 MB, keeping 5, by renaming and `dup2`-ing a fresh file onto fds 1 and 2. It
only rotates when fd 1 really is that file. Under the installer's systemd unit stdout is the journal, and the
server opens the file itself (`open_own_log`, step 0 of `main`, before the configuration checks, the bind and the
lock): only when `LESTO_LOG_FILE` is set and fd 1 is not already that file, with `O_NOFOLLOW`, regular files only,
mode 0640 for a file it creates, set with `fchmod` so the unit's `UMask=0077` does not narrow it (TKT-323); a file
already there keeps its mode. Rotation re-creates the file with the same open. If it fails, one line on stderr (the
journal) and logging stays there; the server starts all the same (TKT-314, ADR-0013 §4 addendum). No root process
opens a name in the log folder, which the service account owns.

## 5. Concurrency model

- **Threads.** One daemon thread per HTTP connection, capped (`BoundedServer`, `LESTO_MAX_CONNECTIONS`), plus the
  `backup_loop` thread, the token and session last-used flusher and the notifier thread (TKT-231). No async, no
  worker pool.
- **The notifier** (`lesto/notify/worker.py`) is a reader of the `events` outbox. It starts after the port
  bind, the instance lock and the schema check (on PostgreSQL after the external startup), and is stopped
  before the shutdown snapshot. Its database access is short `Store` transactions: reads of people and a page
  of events, and one write per delivered event (the log row and the person's cursor together). No transaction
  is open during a call to Telegram, and ticket writes know nothing of it.
- **Writes are serialised twice:** by the in-process write lock in `Store`, and in the database by
  `BEGIN IMMEDIATE`, which is taken at the start of every write transaction. So a handler's
  read-then-write logic (`next_number`, cycle checks, `end_position`) runs inside one serialised
  transaction. The lock also covers snapshots (`STORE.locked()`), so a long mirror copy delays writes.
- **Reads take no lock.** Each runs in its own deferred `BEGIN` transaction, so a multi-query board read
  sees one snapshot. In WAL mode, reads run alongside each other and alongside the one writer.
- **One connection per transaction** (`NullPool`), always closed when its block exits. The PRAGMAs run
  on each connect. Snapshots and the integrity check use their own stdlib `sqlite3` connections in
  `durability.py`.
- **Multiple processes** are not coordinated beyond SQLite's own file locking; the design assumes
  exactly one server process per DB, enforced by the port bind ([ADR-0003](adr/0003-bind-port-before-touching-db.md))
  the instance lock (on PostgreSQL the lease), plus the mirror owner record (TKT-113).
- **Shared in-memory state:** `BACKUP_STATUS` (guarded by `_status_lock`), `_dirty` (an `Event`),
  `_people_cache` and the `parse_statuses` LRU cache (unguarded dict/cache of immutable values).

**Cost of a board read.** The repositories batch the per-ticket lookups (parents, blockers, comment
counts) per page (TKT-118), so a board is a fixed number of queries; TKT-139 refines it.
`project_dict` still reads the agent directory. `/api/health` and `/api/meta` hash the mtimes of every file under `static/`
(`app_version`) on each call.

## 6. API clients: MCP and CLI

Neither client needs the database for its normal commands. Both are thin HTTP clients of `/api/v1`, send
`Content-Type: application/json`, default to `LESTO_URL=http://127.0.0.1:7777`, and send an API token from
`LESTO_TOKEN` or `LESTO_TOKEN_FILE` when one is set.

**`mcp_server.py`** is a hand-written MCP stdio server (newline-delimited JSON-RPC 2.0: `initialize`,
`tools/list`, `tools/call`, `ping`; it echoes the client's protocol version). It exposes 18 tools
(`TOOLS`) and maps each in `call()` to one or two REST calls. Client-side logic: `get_board`
summarises boards over `LESTO_MCP_SUMMARY_OVER` (40) tickets to counts plus `active` columns, and
`compact_ticket` trims fields; `recent_activity` truncates long comments. Errors are returned as
`isError` tool results with the server's error text.

**Agents as actors** ([ADR-0004](adr/0004-agents-as-first-class-actors.md)). Every MCP write tool takes
`actor` (`actor_of`: trimmed, at most 60 chars, default `LESTO_ACTOR`, usually `claude`). It is sent
as `actor` in the body (or `author` for comments) and stored in `history.actor`, `comments.author`,
`tickets.created_by` and `releases.created_by`. All subagents of one Claude Code session share one
MCP process, so identity has to travel per call, not per process. The server does not check it.

**`bin/lesto`** is an `argparse` CLI. Its actor is `--as NAME`, else `LESTO_ACTOR`, else `$USER`.
Output is formatted text; errors exit with the server's `error` message.

**The web UI** sends `actor: "web"` on its writes only on an instance without user accounts (comments go through
`PATCH` with `comment`, so they are stored with author `web` too): there every human using the browser is recorded
as `web`. With accounts (ADR-0017, TKT-245) a signed-in person's write carries no `actor`: it is stored as
`principal` = the username, `agent` = null.

## 7. Web UI: polling and self-update

`static/index.html` is the markup; its CSS is `static/app.css` and its code is ES modules under `static/js/`
(TKT-127 split, ADR-0011), with no build step and no framework. `index.html` loads the load watchdog
`static/boot.js` (TKT-165) and the entry point `js/main.js`, which only wires the page, starts the app and polls.
Each feature is its own module (`board`, `ticket-dialog`, `feed`, `filters`, `workflows`, `dragdrop`) on top of
leaf modules (`util`, `settings`, `markdown`, `people`, `faces`, `cards`, `api`, `session`) and one shared `state`
object. `session` is the signed-in user (TKT-245): `GET /me`, what the role may do, the account menu. The login page,
`static/login.html`, is a second small entry point (`js/login.js`) that loads leaf modules only.
Every request goes through `api(method, path, body)` in `js/api.js` (TKT-132). Per-browser preferences
(collapsed columns, sort, initials vs faces, last-seen activity time) are in `localStorage`, and every key is
named in `js/settings.js`.

**Polling** (the startup block in `js/main.js`):

| Every | When | Calls |
|---|---|---|
| 5 s | tab visible, not dragging, no dialog or picker open, not typing in search/filters | `GET /api/v1/projects`, `.../projects/{KEY}/board` and `.../releases` |
| 5 s | tab visible, not dragging | `GET /api/v1/events` (the unread badge, or the feed when open) |
| 30 s | tab visible | `GET /api/v1/health` (backup banner + version) |
| at startup; then every 30 s and on `visibilitychange` while signed in | tab visible | `GET /api/v1/me` (who the page is and its role; `401` sends it to the login page, TKT-245) |
| on `visibilitychange` to visible | always | `GET /api/v1/health`, and the board if idle |

So one open board tab makes about 3-4 requests every 5 s. There is no push channel (no SSE or
WebSocket) and no conditional GET (no ETag); every poll returns the full board.

**Self-update.** `app_version()` hashes the names, mtimes and sizes of everything under `static/`;
`/api/meta` and `/api/health` return it as `build` (`version` is the release from `VERSION`).
`noteVersion(build)` remembers the first value and sets
`updatePending` when it changes. At a "quiet moment" (`quietMoment`: no drag, no open dialog or picker, not
typing, empty search) `maybeUpdate` asks `/api/meta` again and reloads only once the build has stayed the same
for 3 s, so a reload never lands in the middle of a deploy (TKT-132); otherwise it shows the
"Lesto has been updated · Reload" note and retries on the next poll. A server code change alone does
not change `build`; only files in `static/` do. Fonts are self-hosted under `static/fonts/` (TKT-58), so
the page loads nothing from other origins.

The app is installable (`/manifest.webmanifest`, icons in `static/`). There is no service worker,
so it does not work offline.

## 8. Configuration

`env(name)` reads `LESTO_<name>`, falling back to the pre-rename `BATON_<name>`, then `TICKETING_<name>` (`ENV_PREFIXES`). At import,
`server.py` resolves the data dir and database first, then loads `config.env` from the data dir
(`_load_config_file`: `KEY=VALUE` lines, `~` expanded, real environment variables win). So a test or experiment with
its own `LESTO_DB` gets its own, usually empty, config and never the live mirror (TKT-14). All settings are read once
at import; changing one needs a restart. The complete list is [reference.md, Settings](reference.md#settings); the
ones this page mentions:

| Setting | Default | Used by |
|---|---|---|
| `LESTO_HOST`, `LESTO_PORT` | `127.0.0.1`, `7777` | `main` bind; `HOST` is also an allowed Host name |
| `LESTO_ALLOW_REMOTE` | off | needed to bind a non-loopback `HOST` (`is_loopback`, TKT-57); otherwise `main` refuses and exits 2 |
| `LESTO_DB`, `LESTO_DATABASE_URL`, `LESTO_DATA_DIR` | `data/lesto.db` | the SQLite file or PostgreSQL URL; the data dir holds `config.env`, logs and snapshots |
| `LESTO_AUTH`, `LESTO_REQUIRE_TOKEN` | unset, off | the auth mode (section 2) |
| `LESTO_SESSION_IDLE_DAYS`, `LESTO_SESSION_MAX_DAYS` | 14, 90 | login sessions |
| `LESTO_TRUSTED_PROXIES` | loopback | whose `X-Forwarded-For` the login throttle and the rate limit believe |
| `LESTO_RATE_READ`, `LESTO_RATE_WRITE`, `LESTO_RATE_ADDR`, `LESTO_RATE_LIMIT` | 1200, 300, 6000, on | `RATE_LIMITER` (`lesto/ratelimit.py`), requests a minute |
| `LESTO_LOGIN_ALLOW` | none | addresses that skip the login throttle's per-username slow lane and its per-address limit (TKT-294, TKT-325) |
| `LESTO_MAX_CONNECTIONS`, `LESTO_REQUEST_TIMEOUT_SECONDS` | 100, 30 | `BoundedServer`, `Handler.timeout` |
| `LESTO_BACKUP_DIR` | `<db dir>/backups` | snapshots |
| `LESTO_BACKUP_MINUTES` / `LESTO_BACKUP_SECONDS` | 10 min | `backup_loop` interval |
| `LESTO_BACKUP_KEEP_RECENT` | 24 | `prune_backups` |
| `LESTO_MIRROR_DIR`, `LESTO_MIRROR_KEEP_DAYS` | off, 90 | `mirror_snapshot` |
| `LESTO_STUCK_DAYS` | 3 | sent to the UI in `/api/meta` |
| `LESTO_ALLOWED_HOSTS` | `*.ts.net` | `_allowed_host_names` |
| `LESTO_LOG_FILE`, `LESTO_LOG_MAX_BYTES`, `LESTO_LOG_KEEP` | `<db dir>/logs/server.log`, 5 MB, 5 | log rotation |
| `LESTO_LOG` | off | per-request access log (`Handler.log_message`) |
| `LESTO_UMASK` | `077` | `set_umask`, first in `main` and the terminal commands; `data_dir_findings` reports an existing data dir that is wider (TKT-329) |
| `LESTO_URL`, `LESTO_ACTOR` | `http://127.0.0.1:7777`, `claude` (MCP) / `$USER` (CLI) | clients |
| `LESTO_MCP_SUMMARY_OVER` | 40 | MCP `get_board` |
| `LESTO_TELEGRAM_TOKEN_FILE`, `LESTO_PUBLIC_URL`, `LESTO_NOTIFY_POLL_SECONDS` | unset, unset, 5 | the notifier (`load_telegram_settings`, `start_notifier`); `LESTO_TELEGRAM_API_BASE` exists for tests only and accepts nothing but `http://127.0.0.1:<port>` |

## 9. Deployment shapes

**Process supervision.** `bin/install-service` writes a service whose program is `bin/start` (which fixes `PATH`
and runs `server.py`), with stdout/stderr to `data/logs/server.log`:

- **macOS, LaunchAgent** (`bin/install-service`): starts at login.
- **macOS, LaunchDaemon** (`sudo bin/install-service --system`): starts at boot without a login, and
  `pmset autorestart 1` powers the Mac back on after an outage.
- **Linux** (`bin/install-service`): a systemd user unit (`~/.config/systemd/user/lesto-checkout.service`, TKT-63; older installs `baton.service`);
  `loginctl enable-linger` starts it at boot.

The script refuses to add an agent when a daemon exists, so two launchers never fight for the port (TKT-5).
**Restart** is `bin/restart`; there is no in-process reload. It stops this checkout's server (the process that holds
the instance lock, never just whatever listens on a port, TKT-265) and waits for the service to start a new one;
with the Linux user unit it uses `systemctl --user restart`. The packaged install (`lesto service`, ADR-0013) runs a
system unit or daemon under its own account.

**Network exposure.** The server binds `127.0.0.1` by default. `main` checks this
before binding: a non-loopback `LESTO_HOST` is refused (exit 2) unless `LESTO_ALLOW_REMOTE=1`, which
logs a loud warning, sets `exposed: true` in `/api/health` and always requires a login or a token. Lesto does not
terminate TLS. Remote access is Tailscale Serve (`bin/remote-access`, `*.ts.net` is on the default Host allow-list)
or a TLS reverse proxy, both proxying to loopback ([operating.md](operating.md#7-remote-access)). A checkout, `lesto serve` or a pipx
install is not meant for the open internet; a service install with accounts behind a TLS proxy is supported on a
public address for a small team ([SECURITY.md](../SECURITY.md#threat-model)).

**One instance per database.** Two servers on copies of the same data split the tickets; two writers of one mirror
folder are refused by the mirror owner record (TKT-113).

**Packages.** A wheel (`pyproject.toml`), on PyPI as `lesto` since 0.6.6 (uploaded by
`.github/workflows/publish.yml`), and the installer (`packaging/`). There is no container image.

**CI:** one GitHub Actions workflow (`.github/workflows/ci.yml`, [ADR-0018](adr/0018-public-ci-on-main-only.md)),
on pushes to `main` only. Nothing runs for a branch or a pull request: `bin/test` before a merge is the gate.
A second workflow, `.github/workflows/publish.yml`, is not CI: it builds the sdist and the wheel and uploads them
when the maintainer publishes a GitHub release (PyPI) or starts it by hand (TestPyPI), with trusted publishing and
no stored token.


## 10. Tests

`bin/test` runs stdlib `unittest` over `tests/`. `tests/harness.py`'s `Server` starts `server.py` as
a subprocess on a fresh temp dir and a free port, with every `LESTO_*`/`BATON_*`/`TICKETING_*` variable
stripped (`clean_env`), and `assert_safe` refuses any path inside `data/` or a configured mirror (and, on macOS, the cloud-sync folder as an extra guard).
`load_server_module` imports `server.py` in-process against a temp DB for unit-level tests (retention,
migration). Coverage includes kill -9 durability, corrupt/missing DB restore, restore from the mirror,
fd leaks, the duplicate-instance guard, the MCP server and CLI end to end, request checks, and the
UI's pure logic in `jsc`, `node` or `qjs` (`tests/test_ui_logic.py`). With `LESTO_TEST_DATABASE_URL` the suite also
runs on PostgreSQL.
