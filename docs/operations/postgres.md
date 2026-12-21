# Operating Lesto on an external PostgreSQL

This guide is for whoever runs Lesto against a PostgreSQL database they (or their provider) operate. It covers
what Lesto needs from the database, how to connect it, how to run it as a service, what Lesto does and does not do
for durability, how schema migrations behave, how to read `/api/health`, what to alert on, and what to do when
something goes wrong.

Design background: [ADR-0010](../adr/0010-database-agnostic-storage.md) §1 (configuration), §3 (pool, lease,
poolers), §4 (migrations), §6 (durability) and §11 (rulings). Tickets: TKT-120 (configuration), TKT-121 (engine,
lease, startup), TKT-122 (operations, this guide), TKT-138 (data layer and search).

The checks the installer's setup wizard runs against a PostgreSQL database, with their exact messages, are in
[wizard-database-rules.md](wizard-database-rules.md) (TKT-193).

SQLite remains the default and needs none of this. Lesto's own board runs on SQLite.

## Contents

1. [What Lesto guarantees on each backend](#1-what-lesto-guarantees-on-each-backend)
2. [Prerequisites](#2-prerequisites)
3. [Creating the database and role](#3-creating-the-database-and-role)
4. [Connection settings](#4-connection-settings)
5. [Managed PostgreSQL and connection poolers](#5-managed-postgresql-and-connection-poolers)
6. [Running Lesto as a service](#6-running-lesto-as-a-service)
7. [Durability and backups](#7-durability-and-backups)
8. [Schema migrations](#8-schema-migrations)
9. [Health reference](#health-reference)
10. [Monitoring](#10-monitoring)
11. [Troubleshooting](#11-troubleshooting)

## 1. What Lesto guarantees on each backend

On SQLite, Lesto owns the database file, so it handles durability, snapshots and recovery itself. On PostgreSQL it
does not own the files, so those jobs move to you. The table is ADR-0010 §6.

| Guarantee | SQLite (default) | External PostgreSQL |
|---|---|---|
| An acknowledged write is durable | Lesto's job: WAL + `synchronous=FULL` | **The database's job.** Lesto replies only after `COMMIT` returns. At startup it warns, in the log and in health, if `fsync`, `synchronous_commit` or `full_page_writes` weaken that |
| Bind the port before touching the database | yes | yes: the port answers while Lesto connects |
| Integrity check and auto-restore at startup | yes | **no, never.** Lesto checks connectivity and the schema version and does nothing destructive |
| Snapshots | `data/backups/`, tiered retention | replaced by **periodic JSON exports** in `<data dir>/exports/`, with the same tiered retention |
| Off-machine mirror (`LESTO_MIRROR_DIR`) | `.db` snapshots + JSON | JSON exports only |
| Point-in-time recovery, replicas, encryption at rest | n/a | **yours**: `pg_dump`, WAL archiving/PITR, provider snapshots |
| One server per database | `flock` on `<data dir>/lesto.lock` | a database **lease** (a session advisory lock), plus the same `flock` on the data dir |

## 2. Prerequisites

- **PostgreSQL 15 or newer.** Lesto refuses an older server at startup with
  `PostgreSQL 14 is too old; Lesto needs PostgreSQL 15 or newer`. CI tests 15 and the newest release (18).
- **The `pg_trgm` extension.** Revision `0003_search_pg_trgm` uses it for the ticket search indexes. It ships in
  PostgreSQL's contrib package (on Debian/Ubuntu, part of `postgresql-<n>`; on RHEL, `postgresql<n>-contrib`;
  every major managed service has it). It is a *trusted* extension, so a role with `CREATE` on the database (for
  example the database owner) may enable it without being a superuser.
  - If Lesto's role owns the database, Lesto creates the extension itself during the migration.
  - **If Lesto's role does not own the database** and has no `CREATE` privilege on it, run this once, as the
    database owner or a superuser, before the first start:

    ```sql
    \c lesto
    CREATE EXTENSION IF NOT EXISTS pg_trgm;
    ```

    Without it, startup stops at `schema: "blocked"` with a `schema_reason` such as
    `0003_search_pg_trgm: pg_trgm is not enabled in this database and Lesto's role may not enable it: run CREATE
    EXTENSION pg_trgm; as the database owner`. Nothing is written in that state. Fix it, and restart Lesto.
  - If the extension lives in a schema that isn't on Lesto's `search_path` (Supabase puts extensions in
    `extensions`, which is on its default `search_path`), keep that schema on the path or move the extension with
    `ALTER EXTENSION pg_trgm SET SCHEMA public;`.
- **The driver.** The server needs psycopg 3.1+: `pip install 'lesto[postgres]'`, `pipx inject lesto
  'psycopg[binary]'`, or `bin/setup --postgres` in a checkout. Without it the server exits before binding the port,
  with that hint in the log.
- **Encoding: UTF-8.** Create the database with `ENCODING 'UTF8'`. Ticket text is Unicode.
- **Locale: anything; ordering is handled by Lesto.** Wherever order must not depend on the server's locale (keys,
  labels, names), Lesto sorts with `COLLATE "C"` (code point order), so results are the same on every server and
  the same as on SQLite. The one locale-dependent behaviour is case folding in search: `ILIKE` follows the
  database's `LC_CTYPE`. With a UTF-8 `LC_CTYPE` (such as `en_US.UTF-8` or `C.UTF-8`) search ignores case for all
  letters; with `LC_CTYPE=C` it folds ASCII only, like SQLite.
- **Time zone: anything.** Timestamps are stored as `timestamptz(0)` and always rendered in UTC.

## 3. Creating the database and role

The simplest setup: a dedicated role that owns a dedicated database. Lesto then creates its tables, the
extension and the indexes itself.

```sql
-- as a superuser or a role with CREATEROLE + CREATEDB
CREATE ROLE lesto LOGIN PASSWORD '...';
CREATE DATABASE lesto OWNER lesto ENCODING 'UTF8' TEMPLATE template0;
```

On PostgreSQL 15 and later, `public` no longer grants `CREATE` to everyone, but the database owner keeps it, so
the owner role needs nothing more.

**If Lesto's role cannot own the database** (a shared database, a locked-down provider):

```sql
-- as the database owner
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE SCHEMA lesto AUTHORIZATION lesto;           -- or GRANT USAGE, CREATE ON SCHEMA public TO lesto;
ALTER ROLE lesto IN DATABASE lesto SET search_path = lesto, public;
GRANT CONNECT ON DATABASE lesto TO lesto;
```

What the role needs, and why:

| Privilege | Why |
|---|---|
| `CONNECT` on the database | every connection |
| `USAGE` + `CREATE` on its schema | migrations create and alter tables, indexes and sequences there |
| ownership of Lesto's tables | later migrations `ALTER` them. Lesto owns what it creates; if a DBA applies DDL by hand, do it as the Lesto role (`SET ROLE lesto;`) so ownership stays the same |
| `CREATE` on the database | only to enable `pg_trgm` itself. Not needed if the extension already exists |
| nothing else | advisory locks, `current_setting()` and `pg_backend_pid()` need no grants. Lesto never needs superuser |

Two Lesto installs may share one database if each uses its own schema (set `search_path` per role): the lock keys
are derived from the database **and** schema names, so they never collide.

## 4. Connection settings

Settings come from environment variables or from `config.env` in the data dir (one `KEY=VALUE` per line, read at
startup; real environment variables win). Every name also accepts the older `BATON_` prefix.

### Naming the database: a URL or discrete keys

Use **one** of these. Setting both is a startup error (`exit 2`, before the port is bound), never a silent merge.

```sh
# A URL
LESTO_DATABASE_URL=postgresql://lesto@db.internal:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.pem

# Or discrete keys
LESTO_DB_TYPE=postgresql
LESTO_DB_HOST=db.internal
LESTO_DB_PORT=5432
LESTO_DB_NAME=lesto
LESTO_DB_USER=lesto
LESTO_DB_SSLMODE=verify-full
LESTO_DB_SSLROOTCERT=/etc/ssl/db-ca.pem
LESTO_DB_OPTIONS=options=-c%20lock_timeout%3D5s   # extra libpq options, k=v&k=v, percent-encoded
```

`postgres://` and `postgresql+psycopg://` work too; Lesto always uses the psycopg 3 driver.

### The password

First found wins:

1. **`LESTO_DB_PASSWORD_FILE`** (preferred): a file holding only the password; one trailing newline is dropped.
   This is how Docker and Kubernetes secrets are mounted, and it keeps the secret out of `config.env`.
2. `LESTO_DB_PASSWORD`.
3. The URL's `user:password@` part (percent-encode `@`, `:`, `/`, `#` and `%` in it).

The password is never written to the log (every log line is scrubbed, whatever the source), never shown in
`/api/health` or error bodies, and never in exports. A `password=` option in `LESTO_DB_OPTIONS` or the URL query is
refused: use the password file.

Keep the secret files private: `chmod 600 data/config.env` and the password file, owned by the user the service
runs as. The server logs a warning at startup if `config.env` holds a password and is readable by group or others,
and `bin/install-service` prints the same warning (§6). The password is read **at startup only**: after rotating
it, update the file and restart Lesto (`bin/restart`). Connections already open keep working until they are
recycled; new ones fail with `authentication failed` until the restart.

### TLS

- For a host that is **not local** (anything but a Unix socket, `localhost` or a loopback address), Lesto sets
  `sslmode=require` unless you say otherwise. `require` encrypts but does not check the certificate.
- **Recommended:** `sslmode=verify-full` with `sslrootcert=` pointing at your provider's CA bundle (examples in §5).
- `disable`, `allow` or `prefer` for a non-local host start with a warning in the log: the traffic may be readable
  on the path.
- For a local host libpq's own default (`prefer`) applies.

### Pool, lease and lock settings

| Setting | Default | What it does |
|---|---|---|
| `LESTO_DB_POOL_SIZE` | `10` | connections in the pool; there is no overflow, so this is a hard bound. Lesto also holds **one more** connection for the lease, and a migration briefly opens one or two of its own. Budget `pool size + 3` per server against `max_connections` |
| `LESTO_DB_POOL_TIMEOUT` | `5` (s) | how long a request waits for a free pooled connection; then `503` "unreachable or busy" |
| `LESTO_DB_POOL_RECYCLE` | `1800` (s) | a connection older than this is replaced. Keep it below any idle timeout on a firewall, NAT or proxy in between |
| `LESTO_DB_LEASE_CHECK_SECONDS` | `10` | how often the lease connection is checked; also checked at once after any pool error |
| `LESTO_DB_LEASE_WAIT_SECONDS` | `15` | how long a starting server waits for a lease that another session still holds (a server killed a moment ago) |
| `lock_timeout` | `10 s` per session | a write queued behind an outside holder of Lesto's write lock gives up with `503` "busy" after 10 s, like SQLite's `busy_timeout`. Set your own in `LESTO_DB_OPTIONS` (`options=-c lock_timeout=5s`) and Lesto leaves it alone. `statement_timeout` is not set, so exports and long reads are not cut off |
| `lock_timeout` for migrations | `0` (wait) | the migration session always waits for locks, so two `lesto db upgrade` runs, or an upgrade and a starting server, queue rather than fail (§8) |
| `LESTO_EXPORT_MINUTES` | `60` | the JSON export interval (§7); `0` turns exports off |
| `LESTO_AUTO_MIGRATE` | `1` | `0` leaves pending migrations to `lesto db upgrade` (§8) |
| `LESTO_FAILURE_BACKOFF_SECONDS` | `60` | how long Lesto waits before exiting after a refusal or a failed migration, so a supervisor doesn't restart it in a tight loop |
| connection defaults | | `application_name=lesto` (the lease connection is `lesto-lease`), `connect_timeout=10`, TCP keepalives (idle 30 s, interval 10 s, count 3). Any of them set in the URL's options wins |

At startup Lesto logs one line with the settings in effect, without host, user, database name or password:

```
PostgreSQL settings: sslmode=verify-full, pool 10 (wait 5s, recycle 1800s), lock_timeout 10s, lease check every
10s, JSON export every 60 min to /srv/lesto/data/exports, mirror off, auto-migrate on, password from
LESTO_DB_PASSWORD_FILE
```

## 5. Managed PostgreSQL and connection poolers

### The rule: a direct or session-mode URL, never a transaction pooler

Lesto keeps state in the database **session**: the instance lease is a session-level advisory lock, migrations
hold a session-level lock across several transactions, and psycopg uses prepared statements. A **transaction-mode**
pooler hands each transaction to whatever server session is free, which breaks all three. So:

- **Direct** connection to the server: supported.
- **Session-mode** pooler (PgBouncer `pool_mode = session`, Supabase's session pooler, Cloud SQL Auth Proxy, an
  SSH tunnel or a plain TCP proxy): supported. One client connection stays on one server session.
- **Transaction-mode** pooler (PgBouncer `pool_mode = transaction` or `statement`, Supabase's transaction pooler on
  port 6543, Neon's `-pooler` hostnames, RDS Proxy, other "serverless" poolers): **not supported.**

**How to spot one:** a port of `6543`, a hostname containing `pooler` (Neon) or `proxy` (RDS Proxy), or PgBouncer
in front with `pool_mode = transaction`. If in doubt, ask for the provider's "direct connection" string.

**What Lesto does:** at startup it runs `SELECT pg_backend_pid()` in two transactions on one client connection. If
the two answers differ, it refuses, logs

```
database refused: the database URL goes through a transaction-mode connection pooler (each transaction reached
another server session); Lesto needs a direct or session-mode URL (PgBouncer pool_mode=session, or the provider's
direct or session endpoint). Exiting in 60s.
```

and exits with code 2 (systemd does not restart it; launchd retries after the 60 s backoff). The check is a
heuristic: on an idle pooler both transactions can land on the same session and slip through, after which the lease
and migrations misbehave. Don't rely on it; use the right URL.

### Provider notes

| Provider | Use | TLS | Notes |
|---|---|---|---|
| **Amazon RDS / Aurora** | the instance endpoint, or Aurora's **cluster (writer)** endpoint, port 5432. **Not** RDS Proxy | `sslmode=verify-full&sslrootcert=/etc/ssl/rds-global-bundle.pem` (the [RDS CA bundle](https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem)) | `pg_trgm` is available; the master user or the database owner can create it. After a Multi-AZ or Aurora failover the endpoint moves; Lesto answers `503` briefly, reconnects and takes the lease again on the new primary |
| **Google Cloud SQL** | the instance's private or public IP with TLS, or the **Cloud SQL Auth Proxy** on `127.0.0.1` (session-preserving). Not Managed Connection Pooling in transaction mode | direct: `sslmode=verify-full&sslrootcert=/etc/ssl/cloudsql-server-ca.pem` (verify-full needs the instance's DNS name in the certificate; otherwise `verify-ca`). Through the Auth Proxy: plain `127.0.0.1`, the proxy encrypts | `pg_trgm` is supported; `cloudsqlsuperuser` members can create it |
| **Azure Database for PostgreSQL (Flexible Server)** | the server's hostname, port 5432; not the built-in PgBouncer on 6432 unless it is set to session mode | `sslmode=verify-full&sslrootcert=/etc/ssl/azure-ca.pem` (the DigiCert/Microsoft roots Azure documents) | allow-list `pg_trgm` in the `azure.extensions` server parameter first, then `CREATE EXTENSION` |
| **Supabase** | the **direct** connection `db.<project>.supabase.co:5432`, or the **session pooler** (the `*.pooler.supabase.com` host shown in the dashboard, port **5432**, user `postgres.<project>`). Never port **6543** (transaction pooler) | `sslmode=verify-full&sslrootcert=/etc/ssl/supabase-ca.crt` (download it from the project's database settings) | the direct host may be IPv6-only; use the session pooler from IPv4-only networks. Enable `pg_trgm` in Database > Extensions or with `CREATE EXTENSION` (it goes into the `extensions` schema, which is on the default `search_path`) |
| **Neon** | the **direct** endpoint `ep-<name>.<region>.aws.neon.tech`. Never the `ep-<name>-pooler...` hostname (PgBouncer in transaction mode) | Neon requires TLS and its certificates chain to public roots: `sslmode=verify-full&sslrootcert=/etc/ssl/cert.pem` (macOS) or `/etc/ssl/certs/ca-certificates.crt` (Debian/Ubuntu) | Lesto keeps its lease connection open, so the compute never scales to zero while Lesto runs. A cold compute can take a few seconds for the first connect; `connect_timeout` is 10 s and startup retries anyway |
| **Crunchy Bridge, Aiven, DigitalOcean, self-hosted** | the primary's direct host and port | `verify-full` with the provider's CA file | if PgBouncer is in front, it must use `pool_mode = session` |

An example `config.env` for RDS with a password file:

```sh
LESTO_DATABASE_URL=postgresql://lesto@lesto.abc123.eu-west-1.rds.amazonaws.com:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/rds-global-bundle.pem
LESTO_DB_PASSWORD_FILE=/etc/lesto/db-password
```

## 6. Running Lesto as a service

The service files never contain settings or secrets. The launchd plist and the systemd unit that
`bin/install-service` writes only run `bin/start` in the checkout; everything else comes from `data/config.env`
and the password file.

1. Install the driver: `bin/setup --postgres` (a checkout) or `pipx inject lesto 'psycopg[binary]'`.
2. Prepare the database (§3), including `pg_trgm` if the role doesn't own the database.
3. Put the password in a file readable only by the service user:

   ```sh
   install -m 600 /dev/null /etc/lesto/db-password     # or ~/.config/lesto/db-password
   printf '%s\n' 'the-password' > /etc/lesto/db-password
   ```

4. Put the settings in `data/config.env` (created with mode 600 by `bin/install-service`; keep it 600):

   ```sh
   LESTO_DATABASE_URL=postgresql://lesto@db.internal:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.pem
   LESTO_DB_PASSWORD_FILE=/etc/lesto/db-password
   # optional: LESTO_MIRROR_DIR=... for an off-machine copy of the JSON exports
   ```

5. Check the schema state before the first start (this connects but changes nothing):
   `bin/lesto db current`.
6. Install the service: `bin/install-service` (systemd user unit on Linux, LaunchAgent on macOS) or
   `sudo bin/install-service --system` (macOS LaunchDaemon, starts at boot). To restart later, use `bin/restart` (services only; see [Restarting](../operating.md#restarting)),
   never `install-service`.

`bin/install-service` reads `data/config.env` and **prints hints, changing nothing**: that the service waits for a
PostgreSQL database, and a warning with the `chmod 600` command if `config.env` (with a password in it) or the
`LESTO_DB_PASSWORD_FILE` is readable by others, or if the password file can't be read.

How the supervisors behave with an external database:

- **The port is bound before the database is touched.** If the database is down at boot, Lesto still starts,
  answers `/api/health` with `{"ok": false, "database": {"reachable": false, ...}}` and `503` + `Retry-After` on
  everything else, and keeps retrying (1 s doubling to 30 s, forever). No ordering against the network or the
  database is needed in the unit, and there is no crash loop.
- **Refusals exit with code 2** after `LESTO_FAILURE_BACKOFF_SECONDS`: a configuration error, a server older than
  15, a transaction-mode pooler. The systemd unit has `RestartPreventExitStatus=2`, so it stops and
  `systemctl --user status baton` shows the failure. launchd (`KeepAlive`) restarts it after the backoff; the log
  gets one line per attempt.
- **Exit code 1** after the backoff: another Lesto server holds the database's lease, or a migration failed. Both
  supervisors retry.
- **One server per database.** Never point two Lesto servers (two machines, or a test instance) at the same
  database and schema: the second one waits `LESTO_DB_LEASE_WAIT_SECONDS`, then exits with
  `another Lesto server holds this database's lease (one server per database); touching nothing`. For
  experiments, use your own database or schema.
- **After a crash or power loss of the Lesto machine**, its old database session (and the lease with it) lives on
  until the database server notices the dead client. A clean exit or `kill -9` closes the socket, so that is
  immediate; a machine that lost power sends nothing, and PostgreSQL's default TCP keepalive can take up to two
  hours on Linux. Meanwhile the restarted Lesto exits with "holds this database's lease" and the supervisor retries
  every minute. Set server-side keepalives so dead clients are dropped within minutes (self-hosted:
  `tcp_keepalives_idle = 60`, `tcp_keepalives_interval = 10`, `tcp_keepalives_count = 6`; on a managed service, check
  its values), or end the stale session by hand once you are sure the old machine is down:
  `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = 'lesto-lease';`. Don't set an
  `idle_session_timeout` shorter than a minute for the Lesto role: the lease connection is idle between its 10 s
  checks.
- **Logs** are `data/logs/server.log` as on SQLite, rotated by the server at 5 MB.

## 7. Durability and backups

### What the database must do

Lesto acknowledges a write only after `COMMIT` returns, so durability is exactly the server's setting. At startup
Lesto reads three settings and, if any is weakened, logs `WARNING: PostgreSQL <name>=<value>: acknowledged writes
can be lost in a crash` and lists it in `database.warnings` in health (it still runs):

| Setting | Needs | Why |
|---|---|---|
| `fsync` | `on` | `off` can corrupt the whole cluster on a crash |
| `synchronous_commit` | `on`, `local`, `remote_write` or `remote_apply` | `off` acknowledges commits before they reach disk; a crash loses the last moments of writes |
| `full_page_writes` | `on` | `off` risks torn pages after a crash |

Every managed provider ships with these on. They can also be weakened per role or database
(`ALTER ROLE lesto SET synchronous_commit = off`), and Lesto sees that too, because it reads the values its own
session gets.

### Your backups

Backups of an external database are **your job** (ADR-0010 owner decision Q6). At least one of:

- **Provider backups with point-in-time recovery** (RDS/Aurora automated backups, Cloud SQL PITR, Azure, Supabase
  PITR add-on, Neon history). Check the retention window.
- **WAL archiving with PITR** on a self-hosted server (pgBackRest, Barman, WAL-G).
- **`pg_dump`** on a schedule, at minimum:

  ```sh
  pg_dump --format=custom --no-owner --file=lesto-$(date +%Y%m%d-%H%M).dump "postgresql://lesto@db.internal/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.pem"
  # restore into an empty database
  pg_restore --no-owner --role=lesto --dbname=lesto lesto-20261111-0300.dump
  ```

  `pg_dump` takes a consistent snapshot without blocking Lesto. Include the `pg_trgm` extension (it is in the
  dump) and restore as, or `--role=`, the Lesto role so it owns its tables.

Test a restore. Then point Lesto at the restored database and start it; it migrates the schema if the restored
copy is older.

### Lesto's JSON exports

Instead of SQLite snapshots, Lesto writes a **portable JSON export** (the same document as `GET /api/export`:
every project with its tickets, and the workflows):

- **Where:** `<data dir>/exports/lesto-export-YYYYmmdd-HHMMSS.json`, written to a temp file, fsync'd, renamed into
  place and the directory fsync'd. A crash never leaves a half file.
- **When:** every `LESTO_EXPORT_MINUTES` (60) **if something changed** since the last one, at startup and at
  shutdown, before every migration (with a log line telling you to snapshot the database), and on demand
  (`POST /api/backups`, or `bin/lesto backup`).
- **Retention:** the snapshots' tiered rule, bounded at about 150 files: the newest `LESTO_BACKUP_KEEP_RECENT`
  (24), then one per hour for 48 hours, one per day for 30 days, one per week for a year.
- **Mirror:** with `LESTO_MIRROR_DIR` set, each export is also copied to `lesto-latest.json` and
  `daily/lesto-YYYYMMDD.json` there (kept `LESTO_MIRROR_KEEP_DAYS`, 90). There are no `.db` files in the mirror on
  PostgreSQL.
- **Size:** about the size of your ticket text; an export reads everything in one `REPEATABLE READ` transaction.
- **They hold your data in clear text.** Protect the data dir and the mirror like the database.
- **They are not a substitute for database backups.** They are a human-readable, version-independent record and a
  last resort. Import into an empty database (`lesto db import`, TKT-94) and the full-fidelity `lesto db copy`
  (TKT-124) are separate work; until they ship, restore from your database backups.

`GET /api/backups` lists the export files; health shows the last one (§9: `backups.last_snapshot_file`).

### Why Lesto never restores an external database

On SQLite, Lesto owns the file and can prove it is corrupt (`integrity_check`), so restoring the newest healthy
snapshot is safe. On PostgreSQL, Lesto can't tell a broken database from a replica that is still catching up, a
failover in progress, a restore you are doing yourself, or a permission problem. Restoring, dropping or rewriting
would risk destroying data that is fine, or racing your own recovery. So on an external database Lesto only waits,
reports (health, log) and refuses; every destructive step is yours.

## 8. Schema migrations

### Automatic (default)

On every start, once connected and holding the lease, Lesto compares the database's Alembic revision with its own
head. If revisions are pending it:

1. runs each pending revision's read-only **pre-flight** (for `0003`: is `pg_trgm` available and may Lesto enable
   it?). A refusal is `schema: "blocked"` with the reason; nothing is written;
2. writes a **pre-migrate JSON export** and logs `upgrading the database from <rev>: take a database snapshot first
   if you need a way back (pg_dump or your provider's snapshot); Lesto never restores a server database`;
3. runs `alembic upgrade head` under a session advisory lock, **one transaction per revision**, with
   `lock_timeout = 0` (it waits for locks; it never gives up after 10 s);
4. serves. Until then health shows `starting: true` and the API answers `503` "Lesto is starting".

A **failed** revision rolls back completely (PostgreSQL DDL is transactional), so the database stays at the
previous revision. Lesto logs the error, closes its port, waits `LESTO_FAILURE_BACKOFF_SECONDS` and exits 1; the
supervisor retries. It never restores anything.

**Before upgrading Lesto**, take a database snapshot (provider snapshot or `pg_dump`). Migrations only go forward;
the way back is that snapshot plus the previous Lesto version.

### DBA-applied (`LESTO_AUTO_MIGRATE=0`)

When schema changes must be reviewed or applied by a DBA:

1. Set `LESTO_AUTO_MIGRATE=0`. A new Lesto version then starts, finds revisions pending and **stays up** with
   `schema: "pending"`, answering `503` on the API.
2. Print the DDL: `bin/lesto db upgrade --sql > upgrade.sql` (from the database's current revision to head; it
   connects only to read the revision). `--sql --url postgresql://...` renders for another database without
   connecting.
3. Review and apply it **as the Lesto role** (`SET ROLE lesto;`) so ownership doesn't change. The script ends with
   the `UPDATE alembic_version ...` that records the new revision.
4. Or let Lesto apply it: `bin/lesto db upgrade` (takes the migration lock, writes the pre-migrate export, runs the
   revisions). It can run while the server is up and pending.
5. The waiting server re-checks every `LESTO_DB_LEASE_CHECK_SECONDS` and starts serving once the database is at
   head; no restart needed.

`bin/lesto db current` prints the revision, the head and the state at any time. `bin/lesto db stamp <rev> --force`
records a revision without running it (refused while a server holds the lease); use it only after applying that
revision's DDL yourself.

### Revision 0003: the search indexes block writes while they build

`0003_search_pg_trgm` enables `pg_trgm` and builds two GIN trigram indexes on `tickets.title` and
`tickets.description`. A plain `CREATE INDEX` holds a `SHARE` lock on `tickets` for the whole build: reads go on,
writes to `tickets` wait. Lesto itself answers `503` while it migrates, so for Lesto's users the board is
unavailable for the duration. On an empty or new database this takes milliseconds. On an **existing database with
many tickets** it takes a while.

What to expect (measured on PostgreSQL 15 and 18 in Docker on a laptop, about 1 KB of description per ticket,
default `maintenance_work_mem`):

| Tickets | Ticket text | Both indexes |
|---|---|---|
| 10,000 | 13 MB | under 1 s |
| 100,000 | 130 MB | 7 to 13 s (5 s with `maintenance_work_mem = 512MB`) |
| 1,000,000 | 1.3 GB | roughly 1 to 2 minutes, by extrapolation |

The time scales with the amount of text, mostly the descriptions. Small cloud instances (2 vCPU, burstable) can be
several times slower. To speed it up, give the Lesto role more sort memory for the migration and reset it after:
`ALTER ROLE lesto SET maintenance_work_mem = '512MB';` ... `ALTER ROLE lesto RESET maintenance_work_mem;`.

**To avoid the write block entirely, pre-create the indexes concurrently** while the previous Lesto version is
still serving, then upgrade as usual. 0003 finds them and adopts them instead of building them (TKT-153):

```sql
-- 1. as the database owner, with the old Lesto still running (database at 0002_portable)
CREATE EXTENSION IF NOT EXISTS pg_trgm;
SET ROLE lesto;   -- an index needs its table's owner
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tickets_title_trgm ON tickets USING gin (title gin_trgm_ops);
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_tickets_description_trgm ON tickets USING gin (description gin_trgm_ops);
```

```sh
# 2. stop the old Lesto, install the new one, then upgrade (or just start Lesto with auto-migrate on)
bin/lesto db upgrade
bin/lesto db current          # schema: current
```

**Let the concurrent builds finish before you upgrade.** 0003 starts with `LOCK TABLE tickets IN SHARE MODE`,
which waits for any `CREATE INDEX CONCURRENTLY` still running on `tickets`. So the upgrade, and Lesto's startup
with auto-migrate, waits for that build (health shows `starting: true`). Don't start Lesto while a build is in
progress.

0003 checks both names first, in the schema of `tickets`. It either refuses before it creates anything or goes
ahead:

- **The same definition, valid:** adopted as it is. Nothing is built and writes aren't blocked.
- **The same definition, `INVALID`** (a `CREATE INDEX CONCURRENTLY` that failed or was cancelled): refused. 0003
  doesn't rebuild it, because dropping it in the migration's transaction would block reads of `tickets` too, for
  the whole build. Run `DROP INDEX CONCURRENTLY <name>;`, then either build it again with `CREATE INDEX
  CONCURRENTLY` (above), or just upgrade, and 0003 then builds it, blocking writes on `tickets` while it does.
- **Anything else with that name** (another column, access method or operator class, a unique or partial index,
  storage options such as `fastupdate`, another table, or not an index): refused with
  `ix_tickets_title_trgm exists but is not CREATE INDEX ... (what differs): drop or rename it, then upgrade`.

A refusal rolls the revision back: nothing is dropped or built, nothing is lost, and Lesto exits. Fix the index
as the message says, then upgrade again.

The names must be exactly these. An equivalent index under another name isn't adopted: 0003 builds its own next to
it (blocking writes) and logs a warning naming yours, which you can then drop. `lesto db upgrade --sql` prints the
definitions.

### Long or stuck migrations

The migration session uses `lock_timeout = 0`, so it waits behind anything that holds a conflicting lock: a
long-running transaction on `tickets`, an `idle in transaction` session, a concurrent `lesto db upgrade`. Health
shows `starting: true` for as long as it waits. Find the blocker with:

```sql
SELECT pid, application_name, state, now() - xact_start AS in_tx, wait_event_type, left(query, 80)
FROM pg_stat_activity WHERE datname = current_database() ORDER BY xact_start;
SELECT pid, pg_blocking_pids(pid) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0;
```

## Health reference

`GET /api/health` (`/api/v1/health` once API v1 ships) always answers `200` while the process runs, in every state. The
database part never contains a host, port, user, database name or password.

```json
{
  "ok": true,
  "version": "0.2.0", "build": "…", "exposed": false,
  "database": {
    "type": "postgresql", "schema": "current", "schema_revision": "0003_search_pg_trgm",
    "reachable": true, "latency_ms": 1.4,
    "lease": "held", "pool_size": 10, "pool_checked_out": 1, "warnings": []
  },
  "backups": {
    "last_snapshot": "2026-11-11T09:00:02Z", "last_snapshot_file": "lesto-export-20261111-130002.json",
    "mirror": false, "last_mirror": null, "backup_error": null, "mirror_error": null,
    "unsaved_since": null, "interval_seconds": 3600, "warnings": []
  }
}
```

| Field | Meaning |
|---|---|
| `ok` | `true` only when the schema is current **and** the database answered this health check. The one field to probe |
| `database.type` | `postgresql` |
| `database.starting` | present (`true`) until startup has connected, taken the lease and settled the schema; absent afterwards |
| `database.reachable` | `false` while startup can't connect, or when the health check's own query fails; `true` with `latency_ms` while serving. Absent once connected if the schema isn't current (Lesto doesn't query a database it refuses) |
| `database.since`, `database.reason` | while startup can't connect: since when (UTC), and `unreachable` or `authentication failed` |
| `database.pool_exhausted` | `true` if the health check got no pooled connection within `LESTO_DB_POOL_TIMEOUT` |
| `database.latency_ms` | one `SELECT 1` round trip including checkout from the pool, in ms |
| `database.schema` | `current`, `pending`, `newer`, `blocked` or `unknown` (below) |
| `database.schema_revision`, `schema_reason` | the database's Alembic revision; why it isn't current |
| `database.lease` | `held`; `lost` (writes answer 503, reads work); `none` before startup took it |
| `database.pool_size`, `pool_checked_out` | the pool bound and the connections in use right now |
| `database.warnings` | durability warnings from startup (§7) |
| `backups.last_snapshot`, `last_snapshot_file` | the last JSON export (time, file name). On PostgreSQL "snapshot" means export |
| `backups.backup_error`, `mirror_error` | the last export or mirror failure (`at`, `message`) |
| `backups.unsaved_since` | the oldest change not yet in an export |
| `backups.interval_seconds` | `LESTO_EXPORT_MINUTES` in seconds; `0` when exports are off |
| `backups.warnings` | exports failing, the mirror failing, or changes older than two intervals not exported |

### States

| State (what health shows) | What it means | Lesto | What to do |
|---|---|---|---|
| **connecting**: `starting: true`, `reachable: false`, no `since` | the first connection attempt is under way | port up; API `503` | nothing; it takes a second |
| **unreachable**: `reachable: false`, `reason: "unreachable"`, `since` | startup can't reach the server: DNS, network, firewall, TLS, the database is down or starting | retries, 1 s doubling to 30 s, forever; one log line per attempt | check the host, port and `sslmode`/`sslrootcert` against the log line (it has the driver's message); check the database is up |
| **authentication failed**: `reachable: false`, `reason: "authentication failed"` | the server rejected the role or password (SQLSTATE 28P01/28000, or `pg_hba.conf`) | retries like unreachable (credentials are often provisioned after the server starts) | check the password file, the role, `pg_hba.conf` and the provider's allowed IPs; then wait or `bin/restart` |
| **starting**: `starting: true`, no `reachable` | connected; checking the server, taking the lease, migrating | API `503` "Lesto is starting" | a long time here means a long migration (0003 on a large table) or a lock wait (§8) |
| **serving**: `ok: true`, `schema: "current"`, `lease: "held"` | normal | serves | |
| **lost while running**: `ok: false`, `reachable: false` (no `reason`) | the database stopped answering after startup | per-request `503`; the pool replaces dead connections; no exit | as unreachable; it recovers by itself |
| **busy**: `pool_exhausted: true`, or `503` "busy" | every pooled connection is in use, or a write waited 10 s on an outside lock | per-request `503` | look for slow queries or an outside session holding locks; raise `LESTO_DB_POOL_SIZE` if load is real |
| **lease lost**: `lease: "lost"` (`ok` can still be `true`) | the lease connection died and another session holds the lease key: maybe a second Lesto on this database | writes `503`, reads work; re-checks every 10 s and resumes once it gets the lease | find the other holder: `SELECT pid, application_name, client_addr FROM pg_stat_activity WHERE application_name = 'lesto-lease';` and stop the second server |
| **pending**: `schema: "pending"` | revisions are pending and `LESTO_AUTO_MIGRATE=0` | up, API `503`; re-checks every 10 s | apply them: `bin/lesto db upgrade`, or the reviewed `--sql` script (§8) |
| **blocked**: `schema: "blocked"`, `schema_reason` | a revision's pre-flight refused, e.g. `pg_trgm` missing or not creatable | up, API `503`; nothing written | do what the reason says (usually `CREATE EXTENSION pg_trgm;` as the owner, §2), then `bin/restart` |
| **newer**: `schema: "newer"` | the database was migrated by a newer Lesto than this one | up, API `503`; never downgrades | run the newer Lesto, or restore the database from before that upgrade |
| **unknown**: `schema: "unknown"`, `schema_reason` (and no `starting`) | the database has tables but isn't a Lesto database, or `alembic_version` is inconsistent | up, API `503`; nothing written | check the URL and `search_path`: Lesto may be looking at the wrong database or schema |

Exits (the port closes; the supervisor restarts it after `LESTO_FAILURE_BACKOFF_SECONDS`):

| Log line | Exit | Cause |
|---|---|---|
| `database configuration: ...` | 2, before the bind | a setting Lesto refuses, or the driver is missing |
| `database refused: PostgreSQL 14 is too old ...` | 2 | server older than 15 |
| `database refused: ... transaction-mode connection pooler ...` | 2 | §5 |
| `another Lesto server holds this database's lease ...` | 1 | a second server on the same database |
| `not serving; the database is unchanged at <rev>` | 1 | a migration failed and rolled back (the error is in the line before) |

## 10. Monitoring

Probe `GET /api/health` from the machine itself or through your reverse proxy (`LESTO_ALLOWED_HOSTS` must allow the
`Host` you use). Suggested alerts:

| Alert | Condition | Severity |
|---|---|---|
| Lesto down | no HTTP answer for 2 minutes | page |
| Lesto not serving | `ok == false` for 5 minutes (covers unreachable, authentication failed, every schema state, a failing health query) | page |
| Lease lost | `database.lease == "lost"` for 1 minute (`ok` may still be `true`; writes are failing) | page |
| Stuck starting | `database.starting == true` for 15 minutes | warn (a long migration or a lock wait) |
| Weakened durability | `database.warnings` not empty | warn |
| Exports failing or overdue | `backups.warnings` not empty, or `backups.backup_error` set | warn |
| Mirror failing | `backups.mirror_error.at` newer than `backups.last_mirror` | warn |
| Pool saturated | `database.pool_exhausted`, or `pool_checked_out == pool_size` in most samples over 10 minutes | warn |
| Slow database | `database.latency_ms` above 50 ms in most samples over 10 minutes (tune to your network) | warn |

Don't alert on `backups.last_snapshot` age alone: exports run only when something changed, so a quiet board has an
old one. `backups.warnings` already covers changes left unexported for more than two intervals.

A minimal check (exit 0 = fine, 1 = warn, 2 = critical), for cron or a Nagios-style runner:

```sh
#!/bin/sh
# check-lesto: exit 0 ok, 1 warn, 2 critical
h=$(curl -fsS --max-time 10 http://127.0.0.1:7777/api/health) || { echo "Lesto down"; exit 2; }
printf '%s' "$h" | python3 -c '
import json, sys
h = json.load(sys.stdin); d = h["database"]; b = h["backups"]
why = d.get("reason") or d.get("schema_reason") or ""
crit = [] if h["ok"] else ["not ok: schema=%s reachable=%s %s" % (d.get("schema"), d.get("reachable"), why)]
crit += ["lease lost"] if d.get("lease") == "lost" else []
warn = d.get("warnings", []) + b.get("warnings", []) + (["pool exhausted"] if d.get("pool_exhausted") else [])
print("; ".join(crit + warn) or "ok")
sys.exit(2 if crit else 1 if warn else 0)'
```

Database-side, also watch what you would for any application: connections per role (`pg_stat_activity`, expect
`pool size + 1` from Lesto plus short-lived migration connections), replication lag if you have replicas, disk,
and your backup jobs.

## 11. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Exits at once, log: `database configuration: PostgreSQL support needs the driver ...` | psycopg not installed in the server's environment | `bin/setup --postgres`, or `pipx inject lesto 'psycopg[binary]'`; then restart |
| `database configuration: LESTO_DATABASE_URL and LESTO_DB_HOST are both set ...` | the database named two ways (often a leftover in `config.env` and an env var) | keep one: the URL or the discrete keys. The password keys may go with either |
| `database configuration: LESTO_DB_PASSWORD_FILE: cannot read ...` | wrong path, or the service user can't read it | fix the path or the owner/mode (the service runs as the checkout's owner) |
| Health `reachable: false`, `reason: "unreachable"`, log `connection refused` / `timeout` / `could not translate host name` | network, DNS, firewall, security group, or the database is down | check from the same machine: `psql "<url>"`; open the port; for Supabase's IPv6-only direct host use the session pooler |
| Log `... SSL ...`, `certificate verify failed`, `server does not support SSL` | TLS mismatch | use the provider's CA file in `sslrootcert`; `verify-full` needs the hostname in the certificate (use the provider's hostname, not an IP); a local server without TLS needs `sslmode=disable` or a local host |
| Health `reason: "authentication failed"` | wrong password, wrong role, `pg_hba.conf`, or the provider's IP allow-list | fix the password file or role; Lesto keeps retrying, or `bin/restart` to pick up a new password at once |
| Exits with `transaction-mode connection pooler` | the URL goes through a transaction pooler | use the direct or session-mode URL (§5) |
| Exits with `PostgreSQL 14 is too old` | server older than 15 | upgrade PostgreSQL |
| Exits with `another Lesto server holds this database's lease` | a second Lesto on this database, or a killed one whose session hasn't ended yet | stop the other one. After a power loss of the old machine its session can linger until the database's TCP keepalive drops it (§6); end it with `pg_terminate_backend` once you are sure the old server is down |
| `schema: "blocked"`, `pg_trgm ... may not enable it` | Lesto's role can't create the extension | `CREATE EXTENSION pg_trgm;` as the database owner, then `bin/restart` |
| `schema: "blocked"`, `PostgreSQL has no pg_trgm extension` | contrib package missing on a self-hosted server | install the server's contrib package, `CREATE EXTENSION pg_trgm;`, restart |
| `schema: "blocked"`, `pg_trgm is installed in a schema outside Lesto's search_path` | the extension is in another schema | `ALTER EXTENSION pg_trgm SET SCHEMA <Lesto's schema>;` or add that schema to the role's `search_path` |
| `schema: "pending"` | `LESTO_AUTO_MIGRATE=0` and a new version | `bin/lesto db upgrade`, or apply `--sql` (§8) |
| `schema: "newer"` | an older Lesto on a database a newer Lesto migrated | run the newer version |
| `schema: "unknown"`, `not a Lesto database` | wrong database or `search_path` | check the URL's database name and the role's `search_path` |
| `starting: true` for a long time | 0003 building indexes on a large table, or the migration waiting on a lock | §8: expected times; find blockers in `pg_stat_activity` |
| Migration fails: `ix_tickets_title_trgm exists but is not CREATE INDEX ...` | an index or table with 0003's name but another definition | drop or rename it, then start again (§8) |
| Migration fails: `ix_tickets_..._trgm exists but is INVALID` | a `CREATE INDEX CONCURRENTLY` that failed or was cancelled | `DROP INDEX CONCURRENTLY <name>;`, then `CREATE INDEX CONCURRENTLY` it again (§8), or just start, and 0003 builds it, blocking writes on `tickets` (§8) |
| `starting: true` while a `CREATE INDEX CONCURRENTLY` runs | 0003 waits for that build to finish | expected: let it finish (§8) |
| `lease: "lost"` | the lease connection dropped and another session took the key | find the other `lesto-lease` session; stop the second server |
| Sporadic `503` "unreachable or busy" under load | pool exhausted (`LESTO_DB_POOL_TIMEOUT`), or connections cut by a proxy or firewall idle timeout | raise `LESTO_DB_POOL_SIZE`; lower `LESTO_DB_POOL_RECYCLE` below the idle timeout |
| `503` "busy" on writes | another session holds Lesto's write advisory lock (a second Lesto, or a manual `pg_advisory_lock`) longer than `lock_timeout` | find it in `pg_locks` (`locktype = 'advisory'`) |
| `WARNING: PostgreSQL synchronous_commit=off ...` | durability weakened on the server, database or role | `ALTER ROLE lesto RESET synchronous_commit;` / fix the server setting; restart Lesto to clear the warning |
| `backups.warnings`: exports failing | the data dir is full or not writable, or the database failed during the export | check `data/logs/server.log` (`export failed: ...`) and free space |
| Neon or another serverless database never scales to zero | Lesto keeps its lease connection open | expected while Lesto runs |
