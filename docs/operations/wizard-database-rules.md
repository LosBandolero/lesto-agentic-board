# Database rules for the setup wizard

What `lesto setup` (TKT-196) must check when the person installing Lesto chooses SQLite or PostgreSQL, and the
exact words it says when a check fails. The rules are code, not prose: they live in
[`lesto/storage/dbrules.py`](../../lesto/storage/dbrules.py) (TKT-193), tested by `tests/test_dbrules.py`. The
wizard calls those functions and prints what they return; it keeps no database rule of its own.

Background: [ADR-0013](../adr/0013-installer-and-service-architecture.md) §5 (the wizard contract),
[ADR-0010](../adr/0010-database-agnostic-storage.md) §1, §4, §6, and [postgres.md](postgres.md) (running on an
external PostgreSQL), [move-to-postgres.md](../runbooks/move-to-postgres.md) (moving data).

**No schema, index or query change is needed or made by this work.** The wizard creates no table and runs no
DDL; Alembic does that at the server's first start, as always.

## 1. How the wizard uses the module

| Function | When | Returns |
|---|---|---|
| `validate_postgres_params(p)` | before anything connects | list of `bad_input` problems |
| `default_sslmode(host)` | to prefill the question | `prefer` for a local host, else `require` |
| `check_postgres(p)` | the connection test, after the answers are in | a `DbCheck` |
| `check_sqlite(data_dir, service_user)` | the SQLite choice | a `DbCheck` |
| `check_switch(data_dir, chosen, current, acknowledged)` | after the choice, before writing | a `DbCheck` |
| `build_database_url(p)` | writing `config.env` | `LESTO_DATABASE_URL` value, **no password**, `sslmode` always explicit |
| `setup_sql(user, database, mode)` | offered when the role or database is missing | copy-paste SQL (`owner` or `schema`), password as a placeholder |
| `trgm_sql(database)` | offered on `trgm_not_creatable` | one `CREATE EXTENSION` |
| `instance_lock_held(data_dir)` | exit 2 "a held `lesto.lock`" | bool; never creates or keeps the lock |

A `DbCheck` has `problems` (blocking: `code`, `message`, `fix`, `kind`), `warnings` (strings, shown, never
block), `facts` (what the wizard shows: `server_version`, `database_state`, `first_start`, `tls`, ...), `steps`
(`name, ok, note` for the "ok connected / ok version" lines) and `exit_code`: **0** fine, **2** refused (a
problem of kind `refused`: bad input, a foreign or newer database, a running instance, existing SQLite data),
**3** the connection test failed (every other problem). That is the table of ADR-0013 §5. On any problem the
wizard offers retry, back or abort and **writes nothing**; unattended mode exits with the code.

`check_postgres` takes a `PgParams(host, port, name, user, password, sslmode, sslrootcert)`. It never writes: it
issues `SELECT` only (a test asserts it). The password is used for the connection and appears in no message,
result or log line (a canary test checks every problem and warning).

## 2. PostgreSQL

### What the server must be

- **PostgreSQL 15 or newer.** Older: `too_old`. CI runs 15 and 18.
- **UTF8 database.** Anything else: `encoding`.
- **A direct or session-mode address**, never a transaction-mode pooler (`pooler`; Supabase port 6543, Neon's
  `-pooler` host, RDS Proxy, PgBouncer `pool_mode=transaction`). The test runs `pg_backend_pid()` twice and
  compares, as the server does at every start (heuristic: see postgres.md §5).
- **`pg_trgm` available** (the contrib package) and either already enabled or creatable by the role. Mirrors
  revision 0003's pre-flight, read-only.
- Durability settings (`fsync`, `synchronous_commit`, `full_page_writes`) weakened: a **warning**, the same
  words the server logs at start.

### What the role needs (least privilege)

| Needed | Why | Not needed |
|---|---|---|
| `LOGIN`, `CONNECT` on the database | every connection | superuser (a **warning** if it is one), `CREATEROLE`, `CREATEDB` (warned) |
| `USAGE` + `CREATE` on its schema (the first one on its `search_path`, `public` by default) | Alembic creates the tables and indexes there | a grant on any other schema or database |
| ownership of its tables (if Lesto's tables already exist) | later migrations `ALTER` them | |
| `CREATE` on the database, only if `pg_trgm` is not yet enabled | `CREATE EXTENSION pg_trgm` is a trusted extension | |
| a `CONNECTION LIMIT` of at least 13 (or none) | pool 10 + lease + migration | |

A superuser is warned, not refused: refusing it would lock out the many installs that start with the `postgres`
user on localhost. The warning says to use a role from the SQL below.

### Creating the role and the database (copy-paste)

`setup_sql("lesto", "lesto")` prints this (the password is a placeholder; the operator chooses it):

```sql
-- as a superuser, or a role with CREATEROLE and CREATEDB
CREATE ROLE "lesto" LOGIN PASSWORD '<choose a strong password>';
CREATE DATABASE "lesto" OWNER "lesto" ENCODING 'UTF8' TEMPLATE template0;
-- optional hardening: no other role may connect unless granted
-- REVOKE CONNECT ON DATABASE "lesto" FROM PUBLIC;
```

The owner of a database may enable `pg_trgm` and create tables in `public` (PostgreSQL 15 removed `CREATE` on
`public` from everyone else), so nothing more is needed. When the role **cannot own** the database (shared
database, locked-down provider), `setup_sql(user, database, mode="schema")` prints, to be run **as the database
owner**:

```sql
CREATE ROLE "lesto" LOGIN PASSWORD '<choose a strong password>';
GRANT CONNECT ON DATABASE "lesto" TO "lesto";
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE SCHEMA "lesto" AUTHORIZATION "lesto";
ALTER ROLE "lesto" IN DATABASE "lesto" SET search_path = "lesto", public;
```

Names are limited to letters, digits, `_` and `-` (first character a letter or `_`, up to 63) so that the SQL and
the URL never need escaping.

### TLS (`sslmode`)

| Host | Default | Notes |
|---|---|---|
| local (Unix socket, `localhost`, loopback) | `prefer` | ADR-0013 §5; the server then uses libpq's own default |
| anything else | `require` | encrypts, does not check the certificate |
| any, recommended off the machine | `verify-full` + `sslrootcert` | `sslrootcert` is the provider's CA bundle (absolute path), or `system` for the OS's CAs. **`verify-ca` and `verify-full` without it are refused** (`bad_input`): libpq would look in the service account's home, which does not exist |

`disable`, `allow` and `prefer` to a non-local host are accepted with the server's own warning at start. The
test reports whether the connection is encrypted (`facts["tls"]`) and **warns** when it is not and the host is
not local. The wizard always writes `sslmode` explicitly.

### What is written

`build_database_url()` gives, for example:

```
LESTO_DATABASE_URL=postgresql://lesto@db.example.net:5432/lesto?sslmode=require
LESTO_DB_PASSWORD_FILE=/etc/lesto/db-password
```

with no password in the URL (it goes to the 0600 password file, ADR-0013 §5, TKT-194). A Unix socket becomes
`postgresql://lesto@/lesto?host=/var/run/postgresql&sslmode=prefer`. Both forms round-trip through
`dbconfig.resolve()` (tested).

### The database's state, and the first start

`check_postgres` looks at the relations in the role's schema (tables, views, materialised views, partitioned and
foreign tables; extension-owned ones such as PostGIS's do not count) and decides:

| State | Rule | `facts` |
|---|---|---|
| **empty** | accepted. The first start runs **Alembic only** (`upgrade head`: no hand-made DDL, no `create_all`); the wizard creates nothing | `database_state=empty`, `first_start=create` |
| **Lesto's own**: `alembic_version` (one row) and `projects`, at a revision this code knows | accepted; at head `first_start=none`, behind `upgrade` (Alembic at the first start; PostgreSQL has no file snapshot, the server writes its JSON export first, ADR-0010 §4) | `database_state=lesto`, `revision` |
| Lesto's own but a revision this code does not know | **refused**, `newer_schema` (Lesto never downgrades) | |
| Lesto's tables owned by a role the user is not a member of | **refused**, `tables_not_owned` (migrations would fail) | |
| **anything else** with tables or views in the schema, or an `alembic_version` with several rows | **refused**, `foreign_database`, exit 2. Lesto never creates its tables beside someone else's | `database_state=foreign` |

This is deliberately stricter than the server (which refuses only tables): a wizard that refuses is a retry, a
server that refuses at boot is a crash loop with the service just installed.

### The connection test, step by step

All on one read-only session, in this order; the first failure of steps 1 to 5 stops the test, the later checks
all run so the operator sees everything at once.

1. Input rules (`bad_input`). 2. Driver (`driver_missing`). 3. Connect (classified below). 4. Server version.
5. Pooler. 6. Encoding, role rights, schema and `CREATE`, database state, `pg_trgm`, durability, TLS.

### Messages

Wording is fixed per code; `<...>` is what the operator typed (never the password). Each problem also carries a
one-line fix (`Problem.fix`), shown after the message.

| Code | Case | Message |
|---|---|---|
| `bad_input` (exit 2) | any invalid answer | one line naming the field, e.g. `The PostgreSQL port must be a number from 1 to 65535.` |
| `driver_missing` | psycopg 3.1+ not importable | `PostgreSQL support needs the driver (psycopg 3.1+): pip install 'lesto[postgres]' (pipx: pipx inject lesto 'psycopg[binary]')` (the server's own line; in a zip it means a damaged install) |
| `host_unresolved` | wrong host name | `Cannot find a host called '<host>': the name does not resolve.` |
| `connection_refused` | wrong port, or PostgreSQL not running | `Nothing accepts connections at <host>:<port>: connection refused.` (socket: `There is no PostgreSQL socket in <dir>.`) |
| `host_unreachable` | timeout, no route, firewall | `No answer from <host>:<port> within 10 seconds.` |
| `auth_failed` | wrong password, or user unknown | `The server at <host>:<port> rejected the user name or password for user '<user>'.` (PostgreSQL does not say which; the message does not either) |
| `no_hba` | `pg_hba.conf` has no rule | `The server at <host>:<port> has no pg_hba.conf rule that lets user '<user>' connect to database '<db>' from this machine with sslmode=<mode>.` |
| `database_missing` | database does not exist | `The database '<db>' does not exist on <host>:<port>.` |
| `no_connect` | no `CONNECT` privilege | `User '<user>' may not connect to database '<db>'.` |
| `tls_unsupported` | server has no TLS, mode requires it | `The server at <host>:<port> does not offer TLS, and sslmode=<mode> requires it.` |
| `tls_untrusted` | certificate not trusted, expired, or host not in it | `The server's TLS certificate at <host>:<port> was not accepted (sslmode=<mode>).` |
| `tls_rootcert_missing` | `sslrootcert` file not found | `The sslrootcert file <path> does not exist.` With `sslrootcert=system` on a libpq older than 16: `This libpq does not support sslrootcert=system (it is older than 16).`, and the fix line names the OS's CA bundle path to give instead |
| `too_many_connections` | server full (53300) | `The server at <host>:<port> has no free connection slot for '<user>'.` |
| `server_starting` | starting up or in recovery | `The server at <host>:<port> is starting up or in recovery.` |
| `connection_failed` | anything else | `Could not connect to <host>:<port>: <first 160 chars of the driver's text, password scrubbed>` |
| `too_old` | version below 15 | `PostgreSQL 14 is too old; Lesto needs PostgreSQL 15 or newer.` (same words as the server) |
| `pooler` | transaction-mode pooler | `The address goes through a transaction-mode connection pooler (each transaction reached another server session).` |
| `encoding` | not UTF8 | `Database '<db>' uses the <encoding> encoding; Lesto stores Unicode text.` |
| `no_schema` | no usable schema on the search path | `User '<user>' has no schema it can use in database '<db>' (its search_path names none that exists).` |
| `no_create` | no `USAGE`/`CREATE` on the schema | `User '<user>' may not create tables in schema '<schema>' of database '<db>'; Lesto's first start needs USAGE and CREATE there.` |
| `role_connection_limit` | role's `CONNECTION LIMIT` below 13 | `User '<user>' has CONNECTION LIMIT <n>; one Lesto server uses up to 13.` |
| `trgm_unavailable` | no contrib package | `This PostgreSQL has no pg_trgm extension.` |
| `trgm_not_creatable` | not enabled and the role may not enable it | `pg_trgm is not enabled in '<db>' and '<user>' may not enable it.` |
| `trgm_not_visible` | installed in a schema off the search path | `pg_trgm is installed in a schema that is not on '<user>''s search_path.` |
| `foreign_database` (exit 2) | see the state table | `Database '<db>' (schema '<schema>') already holds tables that are not Lesto's (<first five>); Lesto will not create its tables beside them.` |
| `newer_schema` (exit 2) | see the state table | `Database '<db>' is at schema revision <rev>, which this Lesto does not know (it is at <head>); Lesto never downgrades.` |
| `tables_not_owned` (exit 2) | see the state table; found before `alembic_version` is read, and a permission error on it means the same (extension-owned tables, such as PostGIS's `spatial_ref_sys`, are not counted) | `<n> of Lesto's tables in '<db>' belong to a role '<user>' is not a member of; the migrations would fail.` |
| `check_failed` | a catalog read failed after connecting | `The connection worked but a check failed: <scrubbed driver text>` |

The SQLite problem codes are in section 3.

## 3. SQLite

`check_sqlite(data_dir, service_user)` is read-only and creates nothing (the installer makes the data dir; the
server makes the database).

| Rule | Code | Exit |
|---|---|---|
| The data dir (default `/var/lib/lesto` or `/Library/Application Support/Lesto`, ADR-0013 §3) is a directory, or does not exist yet (the installer creates it). A dangling symbolic link or a link loop is refused | `data_dir_not_a_directory`, `data_dir_parent`, `data_dir_broken_link` | 2 |
| **Writable by the service account**: judged from the owner, group and mode bits for that account's uid and groups (`pwd`), so the wizard can run as root. An account that does not exist yet is a warning (the installer creates it and owns the dir for it) | `data_dir_not_writable` (fix: `chown <svc> <dir> && chmod 750 <dir>`) | 2 |
| No server is running on it (`lesto.lock` not held) | `instance_running` | 2 |
| SQLite 3.35 or newer | `sqlite_too_old` | 2 |
| An existing `lesto.db` is Lesto's (a `projects` table, one `alembic_version` row at a revision this code knows). A directory in its place, or a file that is not a readable SQLite database (text, corrupt), is a refusal, never a traceback; a 0-byte file counts as no database (`first_start=create`) | `foreign_database`, `newer_schema`, `database_not_a_file`, `database_unreadable` | 2 |
| Free disk at least 3 times an existing database (the database, its WAL, the pre-migrate snapshot: the runner's own rule); less than 100 MiB free is a warning | `disk_space` | 2 |

**Durability is not the wizard's business and it cannot weaken it.** WAL, `synchronous=FULL`, `foreign_keys` and
`busy_timeout` are set by the engine's connect hook on every connection (ADR-0002); `dbrules.py` contains no
PRAGMA and opens no SQLite connection of its own (a test says so), and the data dir mode (0750, `UMask=077` in
the unit) is ADR-0013's.

**First start on an existing database.** `facts["first_start"]` is `create` (no file: Alembic builds it),
`none` (at head: kept as it is) or `upgrade`. For `upgrade` the server takes the **pre-migrate snapshot**
`backups/lesto-premigrate-<revision>-<time>.db` before migrating (capped separately, ADR-0010 §4 step 7); the
wizard says so and does nothing else.

## 4. Switching an existing install

The wizard never moves data. `check_switch(data_dir, chosen, current, acknowledged)`:

- **PostgreSQL chosen while `<data dir>/lesto.db` holds a board** (any row in `projects` or `tickets`; a file it
  cannot read counts as used): refused with `existing_sqlite_data` (exit 2). The fix line is
  `To keep them, stop and follow docs/runbooks/move-to-postgres.md (lesto db copy). The SQLite file is never
  touched.` Only an explicit acknowledgement (interactive: typing the word; unattended: an answers-file key
  TKT-196 defines) turns it into a warning and lets Lesto start on an empty PostgreSQL database. The SQLite file
  is never opened for writing, so it stays the way back.
- **SQLite chosen after PostgreSQL**: a warning that the tickets stay in PostgreSQL.
- A SQLite file with no rows (a database a first start made and nobody used) is no obstacle.

## 5. Testing, and what needs the CI Postgres

`tests/test_dbrules.py`: input, URL, SQL, error classification (a sample of libpq's wording per code), the
PostgreSQL checks on a scripted fake connection (including "nothing it runs writes" and the password canary),
the SQLite checks on temp directories, the switch rules, and the module's promises. The tests tagged
`@postgres_only` (an empty database then built by Alembic alone, Lesto's own, a foreign table, wrong password,
missing database, closed port, a role without `CREATE`) use **throwaway databases and roles on the CI Postgres**
through the harness (`LESTO_TEST_DATABASE_URL`, a local server and a `lesto_test*` database) and are skipped
cleanly on a SQLite run. Nothing here touches the live board, `data/` or iCloud.

## 6. For the implementer of `lesto setup` (TKT-196)

- Call the functions; do not re-implement a rule or reword a message. Print `problem.message` then `problem.fix`.
- Order: input -> `check_switch` -> `check_postgres` or `check_sqlite` -> port -> write. A problem anywhere means
  nothing is written.
- `LESTO_SETUP_SKIP_DB_TEST=1` skips `check_postgres` only; the input rules and `check_switch` still run.
- Show `warnings`; unattended mode prints them to stderr and continues.
- **CA file readability is judged for the service account.** `validate_postgres_params` checks the `sslrootcert`
  file with `os.access`, which says yes to everything when the wizard runs as root, while libpq reads it later as
  the service user. When the service user is known, check the file's mode bits for that account (as
  `can_write_dir` does for the data dir, with the read bit) or warn.
- Write the password with TKT-194's writer; `build_database_url()` never takes it.
- The functions import SQLAlchemy and Alembic (for the head revision and the version check) inside the call, and
  psycopg only in `check_postgres`; the zip bundles all three.
