# 0010. Database-agnostic storage: SQLite by default, PostgreSQL in M1, one storage layer, Alembic migrations

- Status: **Accepted (2026-11-10).** The owner answered Q1–Q9 (see "Owner decisions"). Revision 4 was approved by backend-developer (Leo) and qa-automation-engineer (Kenji). Revision 5 folds in the database-admin (Sven) review; all 8 of his decisions were approved by software-architect on TKT-117 (§11).
- Date: 2026-11-10. Revision 2, the same day: owner decisions; PostgreSQL moves to M1; Alembic for migrations. Revision 3: Q7, SQLAlchemy Core. Revision 4: backend and QA review (Leo 17 points, Kenji 17 points) folded in, PostgreSQL 15 minimum (Q9, superseding Q8's 14), data-layer roles (§10). Revision 5: DBA review (§11). Normative test rules are in Appendix A.
- Deciders: software-architect (design), the owner (questions below)
- Amends: [ADR-0001](0001-stdlib-only.md) (dependencies: the server is no longer dependency-free) and [ADR-0002](0002-sqlite-wal-synchronous-full.md) (scope of the durability guarantees). See "Amendments".
- Work: epic TKT-117, all M1 except MySQL. TKT-137 (schema.py + `0001_baseline`, Sven), TKT-68 (Alembic runner + startup, Leo), TKT-118 (storage layer, Leo), TKT-119 (`0002_portable`, Sven), TKT-138 (Postgres data layer, Sven), TKT-139 (v1 query design, Sven), TKT-120 (configuration), TKT-121 (Postgres engine plumbing, Leo), TKT-122 (external-DB operations), TKT-123 (dialect harness + Postgres CI), TKT-124 (`db copy`), TKT-136 (runtime environment for checkouts and the live cutover). M3: TKT-125 (MySQL/MariaDB).
- Related: TKT-68 (migration ledger), ADR-0009 (API v1: events and idempotency in the write transaction), TKT-94 (import), TKT-113 (one writer per DB), TKT-66 (search), TKT-62/65 (packaging, Docker)

## Context

The owner's request: *"it should be DB free, meaning customers can attach any kind of database by
providing connection configs and mentioning the type of database. For development purposes, we will
use SQLite."*

Today the storage layer is SQLite throughout ([architecture.md](../architecture.md) §3–5):

- **Raw SQL in handlers.** 91 `conn.execute` calls, spread through the handlers in `server.py`.
- **SQLite-only SQL and APIs.** About 28 uses of things only SQLite has:
  - JSON labels queried with `json_each`
  - `COLLATE NOCASE`
  - `INSERT OR IGNORE`
  - `executescript`
  - `PRAGMA table_info` in `migrate_schema`
  - `lastrowid`
- **SQLite-specific durability.** It is built on file-level operations: WAL + `synchronous=FULL`,
  `PRAGMA integrity_check`, the backup API for snapshots, file copies to the mirror, and quarantine
  plus restore at startup.
- **Ordering relies on the lock.** Correctness (ticket numbering, cycle checks, and ADR-0009's
  gap-free event feed) relies on `_write_lock` plus SQLite's single writer.

Teams that run Lesto on a server want it on the database they already operate, back up and monitor.
That is almost always PostgreSQL, often a managed one (RDS, Cloud SQL, Supabase, Neon). Single users
and developers want zero setup, which is SQLite.

## Decision

### 1. Configuration

**What decides the backend**

- **One setting names the database:** `LESTO_DATABASE_URL`, with `BATON_DATABASE_URL` also accepted
  (ADR-0008 lookup order):

  | Backend | Example |
  |---|---|
  | SQLite | `sqlite:///absolute/path/lesto.db`, or `sqlite:///./data/lesto.db` (relative to the data dir) |
  | PostgreSQL | `postgresql://lesto@db.internal:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/rds.pem` |
  | MySQL / MariaDB (later) | `mysql://lesto@db:3306/lesto?ssl_mode=VERIFY_IDENTITY` |

  The URL scheme names the type.
- **Discrete keys, for people who don't want URLs:** `LESTO_DB_TYPE` (`sqlite|postgresql|mysql`),
  `LESTO_DB_HOST`, `LESTO_DB_PORT`, `LESTO_DB_NAME`, `LESTO_DB_USER`, `LESTO_DB_PASSWORD`,
  `LESTO_DB_PASSWORD_FILE`, `LESTO_DB_SSLMODE`, `LESTO_DB_SSLROOTCERT`, `LESTO_DB_OPTIONS` (extra
  driver options, `k=v&k=v`). Setting the URL and any of these at once is a startup error, not a
  silent merge.
- **Zero config stays SQLite.** With nothing set, the database is SQLite at `<data dir>/lesto.db`,
  exactly as today. `BATON_DB=<path>` keeps working as shorthand for a SQLite URL (tests, `bin/test`,
  the live instance).
- **The data dir becomes its own setting.** `LESTO_DATA_DIR` holds `config.env`, logs, snapshots and
  exports, and is no longer derived from an external database. Defaults:
  - when `BATON_DB` is set: its parent directory, which keeps TKT-14's rule (an instance with its own
    DB gets its own config)
  - otherwise: `data/` in a checkout, or the platform data dir for packaged installs (TKT-62)

**Secrets**

- **Where the password comes from:**
  - Preferred: `LESTO_DB_PASSWORD_FILE` (Docker and Kubernetes secrets)
  - otherwise an env var
  - otherwise the URL or `config.env`
  - Real env vars still win over `config.env`.
- **Never shown:** the password is never logged, never in `/api/*/health`, never in error messages.
  One `redact_dsn()` is used by every log line that mentions the database. Health reports only
  `{"database": {"type": "postgresql", "reachable": true, "latency_ms": 3, "schema": "current", "schema_revision": "0012_ticket_fts"}}`.
  `schema` is `current`, `pending`, `newer`, `unknown` (a pre-Alembic DB that fails baseline verification) or `blocked` (a migration pre-flight check refused, with the reason in `schema_reason`); `schema_revision` is the Alembic revision id.
  There is no host, user or database name in health either (TKT-55's rule).
- **File permissions:** if `config.env` holds a password and is readable by group or others, the
  server logs a warning at startup, and `bin/install-service` creates it with mode 600. We warn
  rather than refuse, so a launchd restart loop can't lock the owner out.
- **TLS:** for non-local hosts, `sslmode=require` is the default. Disabling TLS needs an explicit
  `sslmode=disable`.

### 2. Which databases, and what "any database" means

| Backend | When | Why |
|---|---|---|
| **SQLite** | now, default | zero setup, development and tests, single user and small teams; all durability features stay (§6) |
| **PostgreSQL 15+** | **M1** (owner decisions Q2 and Q9: minimum 15; CI tests 15 and the newest release) | what teams actually run and back up; transactional DDL (a failed migration rolls back completely), `RETURNING`, advisory locks, JSONB, real full-text search; covers the managed services (RDS/Aurora, Cloud SQL, Azure, Supabase, Neon, Crunchy) with one adapter |
| **MySQL 8 / MariaDB 10.6+** | later, on demand | popular, but DDL is not transactional (a failed migration leaves a half-changed schema, so migrations must be written to be re-runnable), there is no `RETURNING` on MySQL, and FTS, JSON and collations differ; worth it only when users ask |
| SQL Server, Oracle, others | not planned | possible via a SQLAlchemy dialect plus our per-backend hooks if real demand appears; each is about MySQL-sized work |
| **Non-SQL stores** (MongoDB, DynamoDB, Redis, Cassandra, Firestore) | **not supported** | Lesto needs multi-row ACID transactions: a write commits together with its history, its event outbox row and its idempotency record (ADR-0009). It also needs relational queries (blockers, parents, workflows) and a gap-free ordered feed. An adapter over a document or key-value store would mean re-implementing a transactional database badly. |

So **"any database" means any of the SQL databases Lesto ships an adapter for, chosen by
configuration with no code change.** It does not mean an arbitrary store. Postgres-compatible
services work through the PostgreSQL adapter, and the README lists the ones we test.

### 3. The abstraction: a storage layer between handlers and SQL

> **Decided (owner, Q7, 2026-11-10): SQLAlchemy Core, inside the repositories only.**
> - **No ORM.** Handlers never import SQLAlchemy.
> - **One schema definition** (`lesto/storage/schema.py`: Core `Table`s on one `MetaData` with a
>   naming convention) is shared by Alembic (§4) and by every query.
> - **SQLAlchemy is pinned to `>=2.0,<3`.**

```
HTTP handlers (v1 + legacy)   no SQL, no SQLAlchemy, no driver objects
        |  store.read() / store.write(ctx)  -> Tx
        v
Repositories (projects, tickets, comments, links, labels, releases,
              workflows, history, events, idempotency, tokens, meta)
        |  SQLAlchemy Core expressions on schema.py Tables (+ text() for a few tuned queries)
        v
SQLAlchemy Engine per backend: sqlite+pysqlite | postgresql+psycopg | (mysql+pymysql)
        |  + Lesto event hooks (durability, transaction start, write lock)
        v
DB-API driver: sqlite3 (stdlib) | psycopg 3 (extra) | PyMySQL (extra)  ->  Database
```

**Store and transactions**

- `Store` is built once from the configuration and owns connections.
- **Handlers use exactly two entry points:**
  - `with store.read() as tx:` for a consistent read snapshot
  - `with store.write(ctx) as tx:` for one write transaction, which takes the global write lock,
    commits, and returns the connection
- `tx.tickets.get(key)`, `tx.tickets.update(...)`, `tx.events.append(...)` and so on are repository
  methods. They return plain Python dicts and dataclasses, not driver rows.
- The v1 and legacy serialisers (ADR-0009) sit on top of the repositories.

**Core expressions, not hand-written SQL strings.** Repositories build statements with Core
(`select()`, `insert()`, `update()`) against the shared `Table`s. SQLAlchemy renders the
paramstyle, quoting and types for each dialect. `text()` is allowed for a few hand-tuned queries
(keyset pages, search), using bound parameters only; a lint test rejects f-string or `%` formatting
inside `text()`. The dialect differences are handled like this:

| Difference | Approach |
|---|---|
| ids | `Integer` primary keys with `sqlite_autoincrement=True` (SQLite `AUTOINCREMENT`, which ADR-0009's events need) and `Identity()` on Postgres. New ids come from `insert().returning(table.c.id)`; on MySQL, Core falls back to `lastrowid` automatically. |
| upsert / insert-ignore | `sqlalchemy.dialects.sqlite.insert(...).on_conflict_do_nothing()` and the `postgresql` equivalent, behind one small repository helper; MySQL later: `insert().prefix_with("IGNORE")` or `on_duplicate_key_update`. |
| JSON labels (`json_each`) | **removed from queries.** Labels move to a `ticket_labels(ticket_id, project_id, label, label_key, ordinal)` table: `label_key` is the lower-case key, `ordinal` keeps the order, and `project_id` is denormalised for the per-project label index (§11). Workflow `statuses` is a `JSON` column, read and written whole (SQLite stores it as text, Postgres as `JSONB` via `JSON().with_variant(JSONB, "postgresql")`). |
| case-insensitive matching (`COLLATE NOCASE`) | explicit lower-case key columns (`projects.key` stored upper case, `workflows.name_key`, `ticket_labels.label_key`) with unique indexes. **Keys are computed in Python (`str.lower()`)**, in the write path and in backfills, never with SQL `lower()`, whose folding differs by dialect and collation. No collation or `citext` dependence. |
| booleans, timestamps | `Boolean`; **whole-second** UTC timestamps (§11, decision 1). On SQLite a small `TypeDecorator` enforces today's fixed-width `YYYY-MM-DDTHH:MM:SSZ` (truncating), so text order equals time order and no rewrite of existing rows is needed. On Postgres: `TIMESTAMP(timezone=True, precision=0)`. Ordering within a second comes from `seq`/`number`. Repositories return UTC `datetime`; the API outputs whole seconds (ADR-0009 §8). Every timestamp input (`since`, `updated_since`, `created_since`, keyset values) is **bound through the type**, never compared as raw client text. |
| text search (`LIKE` today; TKT-66) | one repository method, `search(q)`, with **the same substring semantics on both dialects** (§11, decision 6). SQLite: an FTS5 external-content table with the **`trigram`** tokenizer, kept in sync by triggers; `q` under 3 characters falls back to escaped `LIKE`. Postgres: **`pg_trgm` GIN indexes** (`gin_trgm_ops`) on title and description, queried with `ILIKE … ESCAPE`. The revision checks that `pg_trgm` is available and fails with one clear line if not. `tsvector` (word/stem ranking) is left for a later ranked-search feature. Documented difference: SQLite folds ASCII only, `ILIKE` folds Unicode. MySQL later: `FULLTEXT`. Dialect branches via `engine.dialect.name`. The baseline is case-insensitive `LIKE` with escaping, the same on every dialect. |
| schema introspection | `sqlalchemy.inspect()` only in baseline detection (TKT-68); never at runtime. |
| `executescript` | gone; the schema lives in `schema.py`, and changes go through Alembic (§4). |

**Durability, re-wired through SQLAlchemy events** (must be proven again by the existing kill -9,
fd-leak, corruption/restore and duplicate-instance tests, on SQLite):

- **On connect.** A `connect` event on the SQLite engine first sets `dbapi_conn.isolation_level = None`
  (driver-managed transactions off), then `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON` and
  `busy_timeout=10000`, exactly as `connect()` does today. A write that can't get the lock within
  `busy_timeout` (`SQLITE_BUSY`) maps to `503 unavailable` + `Retry-After`.
- **Transaction start.** The pysqlite driver's own transaction handling is turned off (the documented
  SQLAlchemy recipe). A `begin` event then emits **`BEGIN IMMEDIATE`** for `store.write()` and a
  deferred `BEGIN` for `store.read()`, chosen by an execution option on the connection.
- **Postgres isolation.**
  - **Writes run at `READ COMMITTED`**, and `pg_advisory_xact_lock` is the **first** statement of the
    transaction. Under `REPEATABLE READ` the snapshot would be taken when that lock statement starts,
    before it waits, so a write that queued behind another would read stale rows (`next_number`, cycle
    checks, idempotency). A two-process test proves it.
  - `store.read()` uses `REPEATABLE READ` with read-only set.
- **Commit and acknowledge.** `store.write()` uses `engine.begin()`-style blocks: commit on success,
  rollback on exception. The API responds only after the commit returns.
- **Pool and close behaviour:**
  - SQLite uses **`NullPool`**: one connection per request, opened and closed exactly as today, so
    the fd-leak test still means what it says.
  - Postgres uses `QueuePool` (`pool_size` = `LESTO_DB_POOL_SIZE`, `pool_timeout`, `pool_pre_ping=True`,
    `pool_recycle`).
  - Every connection is used through a context manager, so it is closed or returned on every path.
    A connection that raised a driver error is invalidated, never reused.
  - TKT-4's rule becomes "every connection is closed or returned by a context manager".
- **Outside the engine.** `db_is_healthy`, snapshots (backup API) and the mirror's read-only open stay
  plain stdlib `sqlite3` + `contextlib.closing`, **outside** the engine, unchanged. They live in one
  durability module, which is the only place the lint allows `PRAGMA` outside the engine hooks.
- **Leak detection stays strict.** `bin/test` keeps `-W error::ResourceWarning` with SQLAlchemy
  loaded. An unclosed connection fails the suite; it is never filtered out.
- **Engines are created with `hide_parameters=True`**, so SQLAlchemy errors never put bound values
  (token hashes, comment bodies, passwords) into logs or messages.

**Connections**

| | SQLite | PostgreSQL / MySQL |
|---|---|---|
| Pool | **`NullPool`**: connection per request, as today (opening one costs microseconds) | **`QueuePool`**: `LESTO_DB_POOL_SIZE` (default 10), `pool_timeout` = `LESTO_DB_POOL_TIMEOUT` (5 s, then `503 unavailable`), `pool_pre_ping=True`, `pool_recycle` = `LESTO_DB_POOL_RECYCLE` (30 min) |
| Lifecycle | context manager; closed at the end of the request | context manager; returned to the pool, or invalidated after a driver error |

**The global write lock and the in-transaction events table**

ADR-0009's gap-free feed needs event ids to become visible in commit order. On SQLite, the
in-process `_write_lock` plus SQLite's single writer give us that. On a server database, sequence
values are handed out at insert time, not at commit time. With two concurrent writers, id 11 can
commit before id 10, and a poller that read 11 skips 10 forever. So:

- **Every write transaction first takes the database-wide write lock**, inside the transaction:
  - SQLite: `BEGIN IMMEDIATE`
  - Postgres: `SELECT pg_advisory_xact_lock(<write key>)` as the first statement, released
    automatically at commit or rollback.
    - **Lock keys are per database and schema:** `write`, `lease` and `migrate` keys are each a 64-bit
      hash of `lesto:<current_database()>:<current_schema()>:<purpose>`, computed once at connect.
    - So two Lesto installs in one database on different schemas, and parallel test databases, never
      share a lock.
  - MySQL: `SELECT ... FOR UPDATE` on a one-row `write_lock` table

  Writes are serialised *in the database*, so commit order equals id order, and the feed stays
  gap-free even if a second process ever writes.
- **The in-process `_write_lock` stays**, so threads queue in Python instead of holding pooled
  connections while they wait.
- **All read-then-write logic stays correct unchanged**, because it all runs under that lock:
  `next_number`, cycle checks, `end_position`, idempotency lookups.
- Events, history, idempotency records (and audit, later) are written **in the same transaction** as
  the change, on every dialect. They are never written outside it.
- **Read isolation:** `store.read()` opens a real transaction (SQLite deferred `BEGIN`; Postgres
  `REPEATABLE READ READ ONLY`; MySQL `START TRANSACTION READ ONLY`). A multi-query board read then
  sees one snapshot. Today's reads are per-statement autocommit, so this is a small improvement on
  SQLite too.
- **One Lesto process per database** in v1. The write-row lock would keep data correct with two
  processes, but in-memory state assumes one process: the people cache, rate limiter buckets, the
  webhook delivery cursor and the backup loop.
  - Enforcement extends TKT-113. **SQLite:** an `flock` on `<data dir>/lesto.lock`, taken **right after
    the bind and before recovery**, so a second instance can never quarantine or restore under a live
    one. **Server database:** a session-level `pg_try_advisory_lock(<lease key>)` held by a dedicated
    connection (MySQL: `GET_LOCK`).
  - A second process fails to get the lock, logs it, and exits like a port clash.
  - **Lease loss** (database restart, network blip):
    - A lease tick (`LESTO_DB_LEASE_CHECK_SECONDS`, 10 s; see §11, TKT-121 rulings) and any pool error
      check the lease connection.
    - If the lease is lost, Lesto tries to re-acquire it. If that fails, it answers writes with
      `503 unavailable`, keeps serving reads, logs it, and shows `database.lease: "lost"` in health
      until the lease is back.
- **Connection poolers.** The lease, the migration lock and psycopg's automatic prepared statements
  need a real session.
  - Lesto requires a **direct or session-mode** URL. On Supabase or Neon that means the direct or
    session-pooler endpoint; on PgBouncer, `pool_mode=session`.
  - At startup it runs `SELECT pg_backend_pid()` in two separate transactions on one client
    connection. If the pids differ, it is a transaction-mode pooler, and Lesto refuses with one clear
    line (configuration error, before serving).
  - Transaction-mode poolers are documented as unsupported.
  - Active-active or high availability would need its own ADR.

### 4. Migrations: Alembic on every backend (owner decision Q3; replaces the TKT-68 hand-written ledger)

The owner decided: **Lesto uses Alembic for migrations and later management of the database**, on
SQLite and PostgreSQL alike. The `alembic_version` table is the ledger; there is no
`schema_migrations` table of our own.

**Environment**

- The migration scripts ship inside the package (`lesto/storage/migrations/`, with `env.py` and
  `versions/`).
- Lesto drives Alembic **programmatically** (`alembic.command.upgrade(cfg, "head")`) with a `Config`
  built in code. No `alembic.ini` is needed at runtime.
- The same scripts back a management CLI:
  - `lesto db current`, `history`, `upgrade`, and `stamp` (guarded)
  - `lesto db upgrade --sql`, which prints the DDL for operators who must review it before applying it
    to a production Postgres
- The schema's single source is a SQLAlchemy `MetaData` with a **naming convention** for every
  index and constraint (`ix_`, `uq_`, `fk_`, `ck_`, `pk_`). Batch mode on SQLite can't find unnamed
  constraints, and autogenerate needs stable names.
- **Autogenerate** is a developer aid only. Every revision is reviewed by hand and committed.
- **History is linear.** Revision ids are sequential and readable (`0001_baseline`,
  `0002_ticket_labels`, ...). A test fails if there is more than one head.
- Revisions use `op.*` with SQLAlchemy types, so they are dialect-neutral. Where a dialect really
  differs (FTS5 triggers vs. `pg_trgm` indexes), the revision branches on
  `op.get_context().dialect.name`.

**SQLite specifics** (in `env.py`, all tested)

- **Same durability settings.** The migration engine's connect hook sets the same PRAGMAs as the
  server: `journal_mode=WAL`, `synchronous=FULL`, `foreign_keys=ON`. Migrations get the same fsync
  guarantee as normal writes.
- **Transactional DDL.** SQLite's DDL is transactional, but Python's `sqlite3` driver commits around
  DDL by default. `env.py` therefore applies SQLAlchemy's documented pysqlite recipe: the driver's
  implicit transactions are off, and the hook emits `BEGIN IMMEDIATE` itself. A failed revision then
  rolls back completely, with `transaction_per_migration=True`.
- **Batch mode for ALTERs.** `render_as_batch=True`. Changes SQLite can't `ALTER` (adding the FK on
  `projects.workflow_id`, dropping or retyping a column) use `op.batch_alter_table`, which copies the
  table, swaps it in and recreates its indexes. Two consequences:
  - Batch rebuilds need `PRAGMA foreign_keys=OFF`, which SQLite ignores inside a transaction. So
    `env.py` turns it off on the connection **before** `BEGIN`, runs `PRAGMA foreign_key_check` before
    `COMMIT` (any violation rolls back the revision), and turns it on again afterwards.
  - Triggers (FTS5) are dropped by a rebuild. A revision that rebuilds a table with triggers must
    recreate them, and a test checks that triggers exist at head.

**PostgreSQL specifics**

- Transactional DDL, one transaction per revision.
- **Migration lock.** The migration connection takes `pg_advisory_lock(<migration key>)`, a
  *session*-level lock held across the whole `upgrade`, because it spans several transactions. It is
  released in `finally`. The key is distinct from the per-write `pg_advisory_xact_lock`. The instance
  lease (§3) already keeps a second Lesto server out; this lock also covers an operator running
  `lesto db upgrade` while the server starts.
- **Opt-out of automatic migration.** With `LESTO_AUTO_MIGRATE=0`, while revisions are pending the
  server **stays up**:
  - health shows `schema: "pending"`
  - every other API call gets `503 unavailable` + `Retry-After`
  - it re-checks on the backup-loop tick, so a DBA's `lesto db upgrade` or reviewed `--sql` script is
    picked up without a restart

  The default is automatic on both backends.

**Startup order** (extends ADR-0003; the must-preserve items are unchanged; matches ADR-0009 A.4)

1. **Configuration checks**, which exit **before** the bind:
   - the driver is present and the URL is valid
   - the server's dependency environment is usable (TKT-136)
   - SQLite **≥ 3.35** (`sqlite3.sqlite_version`, needed for `RETURNING` and row values)
2. Bind the port.
3. **SQLite:** `flock` on `<data dir>/lesto.lock` (instance lock), *then* the legacy file rename
   (`migrate_legacy_db`), then the integrity check and auto-restore (`recover_if_needed`). Remember
   whether a restore happened.
   **External DB:** connect with backoff (§6), refuse transaction-mode poolers, then take the lease.
4. Read the sidecar (`state.json`, ADR-0009 A.4) for rollback detection.
5. **Baseline detection, verified.**
   - A pre-Alembic database (has `projects`, no `alembic_version`) first gets **today's whole `init_db`
     body**, frozen as `legacy_prepare()` in the 0001 module: `migrate_schema`, every `SCHEMA`
     statement (`CREATE … IF NOT EXISTS`) and `seed_workflows`. That matters because auto-restore and
     `bin/restore` may pick snapshots from before TKT-12, TKT-18 or TKT-35, which lack whole tables
     (`links`, `releases`, `workflows`), not just two columns.
   - Its live schema is then checked by a **structural verifier** against a frozen description of 0001:
     the reflected tables and columns, `foreign_key_list`, the unique sets, then the indexes. This is
     used instead of `compare_metadata` alone, which misreads legacy SQLite types, `NOCASE` and unnamed
     constraints. Missing or different tables or columns: refuse, with `schema: "unknown"`. Extra
     user-added indexes are tolerated, with a warning.
   - Only then `alembic stamp 0001_baseline`.
   - An empty database runs from `0001`.
6. **Compare `current` with `head`.** The head id is a constant in `schema.py`, kept honest by a test
   against `ScriptDirectory`. **Alembic is imported only when they differ**, which saves about
   0.3–0.5 s on every normal start.
   - **Equal:** continue.
   - **Database revision unknown to this code (newer):** stay up with health `schema: "newer"` and
     `503` elsewhere. Never run `downgrade` automatically.
   - **Pending** with `LESTO_AUTO_MIGRATE=0`: stay up with health `schema: "pending"` and `503`.
   - **Pending, automatic:** step 7.
7. **Before upgrading:**
   - SQLite: a `pre-migrate` snapshot, `lesto-premigrate-<from>-<YYYYmmdd-HHMMSS>.db`, taken with the
     backup API like every snapshot. It sits **outside** the tiered prune, under its own cap (the last
     3), so it can't break bounded retention. It is a last-resort recovery candidate after the normal
     snapshots, which is safe because restoring an older schema simply migrates again. If a
     pre-migrate snapshot for the same `<from>` revision already exists (a retry after a failed
     upgrade), no new one is taken, so a crash loop can't fill the disk.
   - External DB: a JSON export (§6), plus a log line telling the operator to snapshot the database.
8. `alembic upgrade head` under the migration lock.
   - **On failure:**
     - the revision rolls back and the error is logged
     - the server **closes the listening socket** (so health checks see it down)
     - it **sleeps `LESTO_FAILURE_BACKOFF_SECONDS` (default 60)**, then exits non-zero. launchd's own
       throttle is only about 10 s, so the sleep provides the real back-off, like the bind-failure
       path.
     - It never auto-restores over the failed upgrade: the data is intact at the previous revision.
9. **Rotate the epoch** if step 3 restored or step 4 detected a rollback (ADR-0009 A.4). The `meta`
   table exists by now, even on a restored older snapshot.
10. Start `backup_loop`, then `serve_forever`.

**Why some states stay up and one exits.** `newer` and `pending` stay up, so the state is observable
and a supervisor doesn't crash-loop. A *failed* migration exits after the back-off, because a retry
after a transient cause (disk full, lock timeout) may succeed, and the snapshot dedupe makes retries
safe.

**MySQL (later).** DDL isn't transactional, so revisions must be written to be re-runnable (guards
with `op.get_bind()` inspection), and a test kills a revision mid-way.

**Downgrades.** Revisions carry a `downgrade()` where it is reasonable, for development. Lesto never
runs one automatically; restore-from-snapshot or export is the supported way back.

### 5. What changes in the code (sizing)

- About 90 SQL call sites move out of handlers into roughly 12 repository modules.
- The handler signature becomes `fn(ctx, tx, q, body, *groups)`. That is the request context
  ADR-0006 and ADR-0009 already need.
- `server.py` becomes a package (TKT-62 does this anyway):
  - `lesto/storage/{store.py, schema.py, engine.py (event hooks), repos/, migrations/}`
  - `lesto/api/{v1.py, legacy.py}`
  - `lesto/server.py`
- This is the same refactor API v1 needs. Doing the storage layer **first** means handlers are
  rewritten once, not twice.

### 6. Durability and recovery: what Lesto guarantees on each backend

| Guarantee | SQLite (default) | External database |
|---|---|---|
| Acknowledged writes are durable | **Lesto's job, unchanged**: WAL + `synchronous=FULL` (ADR-0002) | **The database's job.** At startup Lesto reads the settings and warns in log and health when they weaken durability: Postgres `fsync=off`, `synchronous_commit=off`, `full_page_writes=off`; MySQL `innodb_flush_log_at_trx_commit≠1`, `sync_binlog≠1`. A write is acknowledged only after `COMMIT` returns. |
| Bind the port before touching the DB | yes | yes |
| Startup integrity check + auto-restore | yes, unchanged | **no.** Lesto never restores over, drops or rewrites a database it doesn't own the files of. It checks connectivity and the schema version, and nothing destructive. |
| Snapshots (tiered retention, about 150 files) | yes, unchanged | replaced by a **periodic portable JSON export** (`LESTO_EXPORT_MINUTES`, default 60 when external, off on SQLite), atomic file in `<data dir>/exports/`, same tiered bounded retention |
| Off-machine mirror | snapshots + JSON, unchanged | JSON exports only (`LESTO_MIRROR_DIR`) |
| Point-in-time recovery, replicas, encryption at rest | n/a | the operator's (pg_dump, PITR, provider snapshots); documented in the operator guide |
| Restore | `bin/restore` (file) or import | import a JSON export into an empty database (`lesto db import`, TKT-94) or the operator's own DB restore. A restore writes a new **epoch**, so event cursors get `410` (ADR-0009 §7). |

**Startup when an external database is unreachable**

1. Bind the port.
2. Try to connect with backoff (1 s doubling to 30 s, forever).
3. Meanwhile:
   - `GET /api/v1/health` returns `200 {"ok": false, "database": {"reachable": false, "since": ...}}`.
   - Every other API call returns `503 unavailable` with `Retry-After`.
   - The UI shows a banner.
4. Once connected: check durability settings, take the instance lease, migrate, serve.

**Losing the database while running** gives `503` per request and the pool reconnects; there is no
crash loop. Health has `database.reachable` and `database.latency_ms`.

### 7. Dependencies (amends ADR-0001)

The owner's Alembic decision means the **server is no longer dependency-free**.

- **Core server dependencies**, installed with every install, pinned to a major version:
  - `SQLAlchemy>=2.0,<3` (Alembic requires it)
  - `alembic>=1.13,<2`
  - their transitive dependencies: Mako, MarkupSafe, typing_extensions
  - All are MIT, BSD or PSF licensed, so compatible with Apache-2.0 (ADR-0007); NOTICE where
    required.
  - `pipx install lesto` installs them automatically.
- **Database drivers stay optional extras** (owner decision Q3):
  - `lesto[postgres]` → `psycopg[binary]>=3.1,<4`
  - later, `lesto[mysql]` → PyMySQL
  - SQLite uses the stdlib `sqlite3` module through SQLAlchemy's pysqlite dialect, so it needs no
    extra.
  - Through SQLAlchemy the Postgres URL is `postgresql+psycopg://`. Lesto **normalises** a plain
    `postgresql://` (or `postgres://`) to `+psycopg`, because SQLAlchemy's default for a bare
    `postgresql://` is psycopg2, which we don't ship.
- **A missing driver** is a configuration error that exits non-zero **before** binding the port, with
  one line: "PostgreSQL support needs the driver: pipx inject lesto 'psycopg[binary]'". Missing core
  dependencies (a broken checkout venv) exit the same way.
- **The clients stay stdlib-only.** The CLI (`bin/baton`) and the MCP server are HTTP clients, run
  with the system `python3`, and a test keeps them free of third-party imports.
- **Repository checkouts** run the server from a pinned `.venv`, created once by `bin/setup`.
  `bin/start` and `bin/test` never install anything at start, so a boot after a power outage with no
  network still works. TKT-136 does this and the live cutover; it must land before the first import
  of SQLAlchemy.
- The Docker image (TKT-65) ships with the `postgres` extra.

### 8. Testing

- **One harness, parametrised by dialect:** `LESTO_TEST_DATABASE_URL` selects the backend, SQLite
  when unset.
  - Each test gets a fresh, isolated database:
    - **Templates are rebuilt every run** and are never cached between runs or in CI. A guard test
      fails unless the template's `alembic_version` equals the code's head.
    - **SQLite:** a temp file copied from a **template DB migrated once per run**. A few tests keep
      the real empty-DB path.
    - **Postgres:** **a database per test**, `CREATE DATABASE lesto_test_<rand> TEMPLATE
      lesto_test_tpl`, from a template migrated once per run, dropped on cleanup. That isolates the
      advisory locks and avoids replaying the Alembic chain per test. The per-schema lock keys (§3)
      are a second safety net.
  - **`clean_env` strips `LESTO_*`, `BATON_*`, `TICKETING_*` and every libpq `PG*` variable**
    (`PGHOST`, `PGUSER`, `PGPASSWORD`, `PGSERVICE`, `PGPASSFILE`, `PGSSLMODE`, ...), then passes only the
    test URL.
  - **The harness always sets `LESTO_DATA_DIR` to the test's temp dir.** `assert_safe` checks the
    resolved data dir, mirror dir and exports dir, not only the DB path. A test proves a poisoned
    `LESTO_DATABASE_URL`/`PGHOST` in the parent environment is ignored.
  - The harness refuses any URL whose host isn't local or whose database isn't named `lesto_test*`,
    the counterpart of `assert_safe`.
- **What runs where:**
  - **SQLite always:** every developer run of `bin/test`, plus macOS and Linux CI.
  - **Postgres in CI:** a Linux job with pinned service-container images for **PostgreSQL 15** (the
    minimum, owner decision) **and the newest release**. It runs the whole suite except the SQLite-only durability tests: kill -9 file
    durability, corruption and restore, snapshots and the mirror.
  - **Postgres-only tests:** unreachable at startup, the database restarted while running, pool
    exhaustion, the second-instance lease, the migration lock under concurrency, and the gap-free
    feed under concurrent writers.
- **Shared contract.** API contract tests (TKT-108) run on both dialects, so the v1 contract can't
  depend on the backend.
- **Lint test.** No SQL strings outside `repos/` and `engine.py`. No `json_each`, `NOCASE`,
  `OR IGNORE` or `PRAGMA` outside the SQLite hooks. No string formatting inside `text()`. Handlers
  import nothing from `sqlalchemy`.
- **Durability re-proven (Q7).** The existing SQLite tests run unchanged against the Core-based
  store, and must pass before TKT-118 merges: kill -9 durability, corrupt/missing DB auto-restore,
  restore from the mirror, fd leaks, the duplicate-instance guard, and snapshots. Plus new tests that
  assert, on a live connection, `PRAGMA journal_mode`/`synchronous`/`foreign_keys`, and that
  `store.write()` really issues `BEGIN IMMEDIATE`, by forcing two writers.
- **Migration tests, on both dialects:**
  - `upgrade head` from empty matches the `MetaData` (Alembic `compare_metadata` reports no diff)
  - a pre-Alembic fixture DB (including `ticketing.db` names) upgrades with identical API output
  - there is a single head
  - a deliberately failing revision rolls back completely; the server closes its socket and exits after the back-off (Appendix A.1)
  - the pre-migrate snapshot is taken once per `<from>` revision and capped at 3
  - FTS triggers exist at head
  - SQLite batch rebuilds keep foreign keys valid
  - on Postgres, two concurrent `upgrade`s serialise on the advisory lock
- **Test environment.** The suite is still stdlib `unittest`, but it runs in the `.venv` (TKT-136),
  because the server imports SQLAlchemy.

### 9. Moving a running instance from SQLite to PostgreSQL

`lesto db copy --from sqlite:///…/lesto.db --to postgresql://…`, an offline tool:

1. Stop the server.
2. **Refusals.** The tool refuses if:
   - the target is not empty
   - the source's instance lock or lease is held, meaning a server is running on it
   - the source and target code heads differ, or the source is not at head. It does **not**
     auto-upgrade the source; run `lesto db upgrade --url <source>` first.
3. The tool creates the schema on the empty target with `alembic upgrade head`. `alembic_version`
   ends up equal on both sides.
4. **The copy.** It copies every table through the two engines, in dependency order, in **one** target
   transaction. An interrupted copy leaves the target empty.
   - Included: history, events (with seqs), releases, workflows, links, tokens (hashes),
     `retired_project_keys` and comment ids.
   - Idempotency rows are **dropped explicitly**; they expire within 24 h anyway.
5. It sets **every** identity sequence to `MAX(id) + 1`, not only the one for events.
6. **Verification.** It compares row counts and a per-table checksum over a **dialect-neutral
   canonical row encoding**:
   - rows ordered by primary key
   - timestamps in the fixed whole-second UTC format
   - booleans as `true`/`false`
   - JSON with sorted keys
   - NULL distinct from `""`
7. It rotates the epoch, so pollers get 410 and resync (ADR-0009 §7).
8. Point `LESTO_DATABASE_URL` at the target and start.

The same tool works in reverse, which is the way back. The public JSON export/import (TKT-94) remains
the portable, version-independent path between instances. `db copy` is the full-fidelity path
between backends of the same Lesto version.

### 10. Roles: who does what in the data layer

| Who | Owns |
|---|---|
| **Rafael (software-architect)** | The architecture and this ADR; **approves** every schema, migration, index and query-design change before it is merged, recorded as a comment on the ticket. Anything that changes an ADR goes through an ADR update. |
| **Sven (database-admin)** | Designs and implements the data layer itself: the Core table definitions in `schema.py`, the Alembic revisions (baseline, portable schema, later changes) on SQLite and Postgres, indexes, search (FTS5 trigram / `pg_trgm`), keyset and feed queries, query plans and N+1 fixes, Postgres isolation, lock and connection settings. |
| **Leo (backend-developer)** | Builds on top: the `Store`, engine hooks and request context, the repositories' plumbing and the handlers, the Alembic *runner* and the startup integration, configuration, `lesto db` commands. He writes queries with Sven, who designs them. |
| **Tomas (sre-engineer)** | The server environment (TKT-136), operations on external databases (TKT-122), backups and restore. |
| **Kenji (qa-automation-engineer)** | The dialect harness, Postgres CI and the migration and durability test seams (TKT-123). |

### 11. Data-layer design decisions (DBA review, revision 5)

Sven (database-admin) asked for eight decisions on TKT-117. All eight were **approved** by
software-architect, two with small amendments. Details live in TKT-137, 119, 139, 138, 66 and 114.

| # | Decision | Status |
|---|---|---|
| 1 | **Whole-second timestamps.** The microsecond rewrite is dropped. Today's format is already fixed width, so the mixed-width sort problem can't happen. Postgres uses `precision=0`. Sub-second precision would be one revision later, if ever. | Approved |
| 2 | **`ticket_labels.ordinal` + `project_id`**, primary key `(ticket_id, label_key)`, index `(project_id, label_key, ticket_id)`. | Approved |
| 3 | **`BigInteger().with_variant(Integer, "sqlite")`** for `events.seq` and `history.id`, so SQLite keeps the rowid alias (`AUTOINCREMENT` only on `events`) and Postgres gets 64-bit identities. | Approved |
| 4 | **Events index `(subject_type, subject_key, seq)`** instead of `(subject_key, seq)`. This is an index detail, not part of the API contract; ADR-0009 §7 carries an erratum note. | Approved |
| 5 | **The full legacy pre-step** (`legacy_prepare()` = today's whole `init_db` body) before baseline verification, with "structurally identical" wording and a structural verifier. | Approved, **amended**: a pre-flight refusal stays up as `schema: "blocked"` rather than exiting, matching the other non-transient states (§4). |
| 6 | **Search with `pg_trgm` + `ILIKE` on Postgres, and FTS5 `trigram` on SQLite**: the same substring semantics as today, and shared contract tests. `tsvector` is left for later. | Approved, **amended**: the operator docs (TKT-122) list `CREATE EXTENSION pg_trgm` as an install step for databases where the Lesto role isn't the database owner. |
| 7 | **`tickets.status_since` denormalised**, set in the same transaction as every status change and backfilled in 0002. A test checks it equals the history-derived value on every fixture DB. | Approved |
| 8 | **`Text` for free text**, with no `VARCHAR(n)`; limits stay in `FIELD_LIMITS`. `String(n)` only for keys, enums and hashes. **No `CHECK` constraints on open enums** (type, priority, status); closed sets such as visibility and scope may have one. | Approved |

**Also approved from the same review:**
- **Missing indexes:** on `tickets.parent_id` (partial), `comments(ticket_id, id)`, `history(ticket_id, id)`, `workflow_access(project_id)`, and the `created_at` indexes for the legacy activity endpoint. Drop `idx_links_blocker`, which the unique constraint already covers.
- **Batched page queries** (one page query plus one batched query per derived field) and one grouped count for `/projects`.
- **Cheap polling:** `meta.revision` is bumped in every write transaction. The server holds `(epoch, revision)` in memory, which ADR-0010 Q5 (one server per database) makes safe. So `If-None-Match` → `304` costs no database access. When per-project roles arrive (M2), the ETag must also include the principal's visibility.
- **`tokens.last_used_at`** is kept in memory and flushed at most hourly. Revocation and expiry are still checked on every request (ADR-0009 A.1).
- **The idempotency purge** runs at most once a minute, in batches of 500. The lookup still treats expired rows as absent (ADR-0009 A.3).
- **The UI's unread badge** moves to `/events?after=`.

**Implementation rulings (2026-11-11, TKT-138):**
- **Revision numbering.** `0003_search_pg_trgm` holds the Postgres trigram indexes (a no-op on
  SQLite). TKT-139's v1 revision becomes **`0004_api_v1`**. The SQLite FTS5 trigram revision
  (TKT-66) takes the next free number. One purpose per revision.
- **Dialect seams live only in `repos/_base.py`:** `utc_text`, `json_text`, `code_point_order`
  (`COLLATE "C"` on Postgres, so ordering never depends on the server's locale), `contains` and
  `insert_ignore`. The Postgres transaction statements live in `lesto/storage/pg.py`: `begin_write`
  (READ COMMITTED, then `pg_advisory_xact_lock`), `begin_read` (REPEATABLE READ, READ ONLY),
  `lock_keys` and `durability_warnings`. The engine (TKT-121) wires them in.
- **Accepted differences,** both listed in the API changelog's legacy note:
  - In `q`, `%` and `_` are literal on every dialect (escaping, §3).
  - On Postgres, JSONB may reorder the keys of `statuses` objects. Values and status order are kept.

**Implementation rulings (2026-11-11, TKT-121):**
- **`lock_timeout` = 10 s per Postgres session**, matching SQLite's `busy_timeout`, unless the operator
  sets one in the URL options. A write queued behind an outside holder of the write key then gets
  `503` busy (SQLSTATE 55P03), not an endless wait. `statement_timeout` stays unset, so exports and
  long reads aren't cut off. **Exception:** the migration session sets `lock_timeout = 0`. Its
  session-level `pg_advisory_lock` and its DDL must *wait* for a concurrent `lesto db upgrade`, not
  fail after 10 s.
- **An authentication failure at startup is retried like "unreachable"** (psycopg raises the same
  class). Retrying is right: credentials are often provisioned or rotated after the server starts,
  and a crash loop would be worse. Rules:
  - the backoff stays capped at 30 s
  - health shows `reachable: false` with a `reason`; when SQLSTATE 28P01/28000 or the message shows
    it, the reason is `"authentication failed"`
  - the log says the same, without secrets, at most once per backoff step
- **Lease check:** its own tick, `LESTO_DB_LEASE_CHECK_SECONDS` (default 10), plus an immediate check
  after any pool error or a write refused for a lost lease. This replaces "the backup-loop tick" in
  §3; on Postgres that tick is the 60-minute export interval, far too slow to notice a lost lease.
- **Backups on Postgres:** tiered retention is shared code (`_tiered_doomed`) for snapshots and JSON
  exports. Export files are written atomically and fsync'd, directory included.

## Alternatives considered

- **Hand-written SQL with our own dialect layer and stdlib pool** (revision 1). Dropped by the owner
  (Q7). Once Alembic brought SQLAlchemy in, it would have meant owning paramstyle, upsert, type and
  pool code, plus a second copy of the schema next to Alembic's `MetaData`.
- **The SQLAlchemy ORM.** Rejected. Mapped objects, sessions and lazy loading add a unit-of-work model
  we don't need, and they make the write-lock-first transaction harder to see.
- **Our own migration ledger** (`schema_migrations`, revision 1). Replaced by Alembic per the owner.
  Alembic gives batch mode for SQLite, offline `--sql` for DBAs, and a known tool for contributors.
  The cost is the dependencies above.
- **Generic ODBC / DB-API "bring your own driver".** Every database differs in DDL, upsert, locking
  and search, so "any driver" would be untested promises. Rejected in favour of named, tested
  adapters.
- **A key-value/document storage interface**, to allow NoSQL. That gives up transactions across
  ticket, history, events and idempotency, and the gap-free feed (§2). Rejected.
- **Postgres only for teams, dropping SQLite.** That breaks the zero-setup install, the development
  loop and the power-outage design. Rejected.
- **Keep the in-process lock only.** That is correct only while exactly one process writes; the
  database-side lock makes the feed's guarantee hold by construction. The cost is one lock statement
  per write.

## Consequences

- Every handler is touched once, in the storage refactor, before the API v1 rewrite. The roadmap has
  to sequence that (tickets below).
- SQLite users notice nothing except the one-time portability migrations (labels table, key columns),
  each preceded by a snapshot.
- Writes stay serialised on every backend. At team scale that is fine; TKT-66 measures it on both
  dialects.
- On an external database, Lesto's must-preserve list shrinks to what Lesto controls. CLAUDE.md's
  "Must preserve" must be rewritten by backend (a story below), or contributors will try to fsync
  Postgres.
- CI gets a Postgres job, and the test harness becomes dialect-aware.

## Amendments to earlier ADRs (in effect: this ADR was accepted on 2026-11-10)

- **ADR-0001 (amended):** "zero runtime dependencies" becomes:
  - **The server** depends on SQLAlchemy and Alembic (with their transitive dependencies), pinned to a
    major version.
  - **Database drivers** are optional extras.
  - **The CLI, the MCP server and the web app** stay dependency-free.
  - Any other runtime dependency still needs an ADR.
  - The "no build step for the web app" rule is unchanged. The frontend's TypeScript type-checking
    (TKT-127) is a dev-time check, not a runtime dependency.
  - **The backend stays Python** (owner, 2026-11-10).
- **ADR-0002:** its decisions apply to the **SQLite backend**, which remains the default. External
  databases follow §6 of this ADR.
- **ADR-0003:** unchanged in spirit. "Bind before touching the DB" also covers connecting to an
  external DB. The instance lock extends to a database lease (§3).
- **CLAUDE.md:** "stdlib unittest, no dependencies" becomes "stdlib unittest in the server `.venv`"
  (TKT-136). **"Must preserve"** is split into "all backends" (bind first; every connection closed or
  returned; writes acknowledged only after commit; events and history in the same transaction; no
  destructive startup on an external DB; bounded retention of everything Lesto writes) and "SQLite"
  (today's list).

## Owner decisions (2026-11-10)

| # | Question | Decision |
|---|---|---|
| Q1 | Which databases at launch | **SQLite + PostgreSQL** (managed Postgres included); MySQL/MariaDB later, on demand. As proposed. |
| Q2 | PostgreSQL in M1 or M2 | **M1.** This differs from the proposal. TKT-121, 122, 123 and 124 move to M1. |
| Q3 | Optional driver dependency | **Yes**, `lesto[postgres]`. **Plus: "make sure Lesto uses Alembic for migrations and later management of the database."** So Alembic replaces the hand-written ledger on every backend, and SQLAlchemy, Alembic and Mako become core server dependencies (§4, §7, ADR-0001 amended). This differs from the proposal. |
| Q4 | "Any database" | Any **SQL** database Lesto ships an adapter for; no NoSQL. As proposed. |
| Q5 | Processes per database | **One Lesto server per database**, even on Postgres. As proposed. |
| Q6 | Backups on an external DB | **The operator's job**; Lesto adds the JSON export and never auto-restores. As proposed. |
| Q7 | Query layer | **SQLAlchemy Core, inside the repositories only** (no ORM; handlers never touch SQLAlchemy); one schema definition shared by Alembic and the queries; SQLAlchemy pinned `>=2.0,<3`. As recommended (§3). |
| Q8 | Minimum PostgreSQL version | 14 (decided after review). **Superseded by Q9.** |
| Q9 | Minimum PostgreSQL version, revisited | **15+** (2026-11-10). CI tests 15 and the newest release. PostgreSQL 14 reaches end of life on 12 Nov 2026, before launch. |
| — | Backend language | **The backend stays Python.** Only the frontend gets TypeScript type-checking (TKT-127). |

## Appendix A. Normative rules (revision 4, from the TKT-117 reviews)

### A.1 Migration correctness

- **`0001_baseline`.**
  - SQLite: today's `SCHEMA`, run **one statement at a time** (`exec_driver_sql`; never
    `executescript`, which commits implicitly). A stamped old DB and a fresh DB are then
    **structurally identical**: same columns, constraints and indexes. `sqlite_master` text can differ
    after `ALTER TABLE`.
  - Postgres: **frozen DDL in the revision file**, not `create_all()` from the moving `schema.py`.
  - Committed fixture DBs under `tests/fixtures/`:
    - one before each of today's two ad-hoc columns
    - one from before TKT-12 (no `links`) and one from before TKT-35 (no `workflows`)
    - a `ticketing.db`-named DB
    - a DB with an extra user index (tolerated, with a warning)
  - These fixtures must stamp cleanly. A mismatching DB must be refused with `schema: "unknown"`.
- **`0002_portable`.**
  - **Pre-flight**, before the pre-migrate snapshot. Any failure is a refusal: health shows
    `schema: "blocked"` with a reason, the server stays up with 503s, and the refused rows are named
    in one line. There is never an auto-fix or auto-rename. The checks:
    - free disk ≥ 3× the DB size (WAL plus snapshot)
    - no `sqlite_master` views or triggers that we don't own
    - no case-fold collisions in `name_key` or `upper(key)`
  - **SQLite**, parents rebuilt before children:
    - every table rebuilt in batch mode with `recreate="always"`, which names every constraint
    - the backfills, all in Python with `executemany` and verified row counts:
      - `labels` → `ticket_labels`: `ordinal` keeps the order; per-ticket duplicates collapse to the
        first spelling; exact spellings are kept across tickets
      - malformed or non-array `labels` become `[]`, and the raw text is kept in a `history` row
        (actor `migration`)
      - the key columns, computed with Python `str.lower()`
      - a dangling `projects.workflow_id` is remapped to Default, with a log line, before the FK is
        added
      - `history` `parent_id` values are rewritten from row ids to ticket keys (new writes store
        keys)
      - `tickets.status_since` is filled from history
    - `wal_checkpoint(TRUNCATE)` after commit, with per-table progress logging
    - **no timestamp rewrite** (whole seconds stay) and **no FTS** (a later revision)
  - Postgres: **the same structural changes, with empty backfills** (amended 2026-11-11 on TKT-137).
    Postgres `0001` is today's shape, the portable equivalent, so `frozen_metadata()` is one shape for
    both dialects. No Postgres database ever holds data at 0001, because Postgres support (TKT-138)
    ships after 0002. The startup runner always upgrades a Postgres DB to head before serving.
  - The verifier (and `compare_metadata`, with `compare_type` hooks for the TypeDecorator, FTS objects
    excluded) is clean at head on both dialects.
  - **At 0001 on SQLite, `compare_metadata` may report only constraint-*name* differences** (today's
    DDL has unnamed FKs and UNIQUEs). The 0001 test whitelists exactly those; any other difference
    fails. After 0002 (`recreate="always"` names them), the whitelist is empty.
  - **Timestamp pre-flight:** every stored timestamp must match `YYYY-MM-DDTHH:MM:SSZ`, because the
    `UtcTimestamp` type refuses other shapes on read. A non-conforming value gives `schema: "blocked"`
    with the rows named. It is never silently rewritten.
  - Label edge cases tested: mixed case, duplicates, empty and malformed JSON, labels with commas.
- **Batch mode on SQLite.**
  - `PRAGMA foreign_keys=OFF` and `PRAGMA legacy_alter_table=OFF` are issued on the raw connection in
    autocommit, before `BEGIN`.
  - `PRAGMA foreign_key_check` runs before `COMMIT`.
  - At head, the tests assert `PRAGMA foreign_key_list` for the other tables' `REFERENCES`, that FTS
    triggers exist, and that a fresh connection has `foreign_keys=1`.
- **Seeded upgrade per revision.** For every revision R: upgrade an empty DB to R−1, seed it through a
  frozen copy of R−1's tables, upgrade to R, then check the data.
- **Failing revision.**
  - A test-only seam, `LESTO_TEST_EXTRA_VERSIONS=<dir>`, is honoured only when a test flag is set and
    is never shipped. It adds a revision that fails half-way.
  - Expected: the DB stays at the previous revision, with an identical export. On SQLite, a table that
    the failing revision created is **absent**, which proves the transactional DDL recipe works.
  - Also expected: exactly one pre-migrate snapshot, and none added on the next start; no
    auto-restore; the socket closed; a non-zero exit after `LESTO_FAILURE_BACKOFF_SECONDS` (set to 0
    in tests).
- **States.**
  - Stamp `9999_future` into `alembic_version`: expect health `schema: "newer"`, 503 elsewhere, and no
    writes.
  - `LESTO_AUTO_MIGRATE=0` with a pending revision: expect `schema: "pending"`, then service once
    `lesto db upgrade` runs.
- **Concurrency (Postgres).** Two `lesto db upgrade` runs serialise: both end at head, and the DDL runs
  once. A server starting during `db upgrade` waits on the migration lock.

### A.2 Durability re-proven on SQLite (the Core-based store)

- The existing kill -9, corrupt/missing-DB auto-restore, mirror restore, fd-leak, duplicate-instance
  and snapshot tests run unchanged. `-W error::ResourceWarning` stays on.
- **PRAGMA values** are asserted on a live server connection *and* on the migration engine's
  connection: `journal_mode=wal`, `synchronous=2`, `foreign_keys=1`, `busy_timeout=10000`.
- **`BEGIN IMMEDIATE` proof.** An outside `sqlite3` connection holds `BEGIN IMMEDIATE`. A server write
  blocks until `busy_timeout`, then gets `503`, while a read still succeeds.
- **Restore across versions.** Auto-restore of an older-schema snapshot migrates on the same start and
  rotates the epoch (an old cursor gets 410). Pre-migrate snapshots are chosen only after the normal
  ones.
- **Retention.** The retention test includes pre-migrate snapshots: capped at 3, with no new one when
  retrying from the same `<from>` revision.
- **Instance lock order.** A second server on another port with the same DB fails at the `flock` and
  touches nothing: no quarantine, no restore.
- **Timestamps.** Every stored timestamp has the fixed width `YYYY-MM-DDTHH:MM:SSZ`; a TypeDecorator
  test rejects any other width. Client input with fractions or offsets is normalised through the type.
  Keyset paging on `updated_at` is correct on both dialects (test).

### A.3 Postgres-only tests (no Docker control from inside the tests)

- **Restart:** `pg_terminate_backend()` on Lesto's backends. Expect 503, then recovery, and the pool
  never reuses a dead connection.
- **Lease loss:** terminate only the lease connection. Expect re-acquisition; if it is blocked by an
  outside session holding the lease key, writes get 503 and health shows `lease: "lost"`.
- **Unreachable at startup:** point the URL at a closed local port. Expect health 200 with
  `reachable: false`, 503 with `Retry-After` elsewhere, then service once the target comes up.
- **Pool exhaustion:** `LESTO_DB_POOL_SIZE=1` plus an outside session holding the write lock key.
  Expect 503 after `pool_timeout`, zero checked-out connections afterwards, and a bounded
  `pg_stat_activity` count.
- **Isolation:** two writer processes. The one that waited reads the other's committed
  `next_number`, so there are no duplicate ticket numbers.
- **Gap-free feed:** N writers plus a poller. The seqs the poller sees equal the committed set
  exactly. This test runs on SQLite too.
- **Durability warning:** `LESTO_DB_OPTIONS=options=-c synchronous_commit=off` makes a warning appear
  in the log and in health.
- **Pooler:** a simulated pid change is refused at startup (unit-level, via the check function).
- **Missing driver:** a stub `psycopg` on `PYTHONPATH` that raises `ImportError`. Expect a non-zero
  exit, the one-line message, and the port never bound.
- **Lease after kill -9:** a restarted server gets the lease within a bounded time.

### A.4 Harness, CI and environment

- **Isolation** as in §8: `clean_env` strips `LESTO_*`, `BATON_*`, `TICKETING_*` and `PG*`;
  `LESTO_DATA_DIR` is always a temp dir; `assert_safe` checks data, mirror and exports dirs; one
  Postgres database per test from a template.
- **CI can't go green by skipping.**
  - With `LESTO_TEST_DATABASE_URL` set, a guard test fails unless health reports
    `database.type == "postgresql"`.
  - The set of SQLite-only skips must equal a committed expected list.
  - Service images are pinned. Postgres jobs run on Linux only.
- **Environment (aligned with TKT-136's outcome).**
  - The server runs from a dependency environment built from a **lock file with exact versions and
    hashes**.
  - `bin/test` and `bin/start` fail loudly, with one line before the bind, if it is missing or
    unusable. They never fall back to the system `python3`, and nothing is installed at start.
  - A Python upgrade that breaks the environment must produce that one line, not a traceback loop.
    Whether it's a venv or a pure-Python `--target .deps` directory is TKT-136's call (Leo's point
    14).
  - Suite time is measured in TKT-136/123 against the 30 s budget.
- **Clients stay stdlib-only, proven by running them.** `bin/baton` and `mcp_server.py` are run
  under the *system* interpreter with `-S` against a test server, never with `sys.executable`.

### A.5 Secrets and lint

- **Canary test.**
  - A random `CANARY-<hex>` password is supplied through the URL (including percent-encoded `@`/`:`),
    `LESTO_DB_PASSWORD`, `_FILE` and `config.env`.
  - It must not appear in:
    - any log file
    - `/health`, with or without a token
    - any error body (forced DB error)
    - `/export` and the exports dir
    - `lesto db current|history|upgrade --sql` output
    - the child process's argv
  - Health contains no host, user or database name. The `config.env` mode warning fires.
  - `hide_parameters=True` is on for every engine.
- **Lint is implemented with `ast`, not grep:**
  - no SQL string literals outside `repos/`, the engine hooks and the durability module, and the wizard's
    read-only catalog checks in `lesto/storage/dbrules.py` (TKT-193), which may name no app table
  - no `json_each`, `NOCASE`, `OR IGNORE` or `PRAGMA` outside the SQLite hooks and the durability
    module
  - no f-strings, `%`, `.format(` or `+` concatenation inside `text()`
  - handlers import nothing from `sqlalchemy`

