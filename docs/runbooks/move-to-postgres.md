# Runbook: move an instance from SQLite to PostgreSQL (`lesto db copy`, TKT-124)

**Who:** the owner of the instance, or someone they approved. Agents must not run this against the live board
(`data/`, port 7777) unless the owner asks for that move.

**What it does:** copies a stopped instance's SQLite database into a new, empty PostgreSQL database, with every
id kept (tickets, comments, history, workflows, releases, links), verified table by table, then points the server
at PostgreSQL. The SQLite file is only read, so it stays the way back.

**Takes:** a few minutes of downtime; the copy itself is seconds for a typical board.

`db copy` is the full-fidelity path between backends of the **same** Lesto version. To move data between versions
or instances, use the JSON export/import (TKT-94) instead.

## 0. Preconditions

- PostgreSQL **15 or newer**, reachable from this machine; a direct or session-mode URL (not a transaction-mode
  pooler).
- An **empty** database and a role that owns it (or may create tables in it), for example as a superuser:

  ```sql
  CREATE ROLE lesto LOGIN PASSWORD '...';
  CREATE DATABASE lesto OWNER lesto;
  \c lesto
  CREATE EXTENSION IF NOT EXISTS pg_trgm;  -- if the lesto role may not create it (search, revision 0003)
  ```

- The password in a file only you can read: `install -m 600 /dev/null ~/.lesto-db-password`, then put the password
  in it. Avoid the password in a URL on the command line: `ps` shows it.
- The driver in the server's environment: in a checkout `bin/setup --postgres`; installed, `pipx inject lesto
  'psycopg[binary]'`.
- The SQLite database at this code's head: `bin/lesto db current` says `schema: current` (if not, `bin/lesto db
  upgrade`; the copy refuses a source that isn't at head).

## 1. Stop the server

The copy refuses while a server holds the source (`data/lesto.lock`). Stop the service so launchd doesn't restart
it (`KeepAlive`):

```bash
launchctl bootout gui/$(id -u)/com.baton.server          # MacBook Pro LaunchAgent (new installs: com.lesto.checkout)
# sudo launchctl bootout system/com.baton.server         # old server LaunchDaemon
# systemctl --user stop lesto-checkout.service           # Linux (older installs: baton.service)
curl -sf http://127.0.0.1:7777/api/health || echo stopped
```

Take a last snapshot copy for safety: `cp data/lesto.db ~/lesto-before-postgres.db` (the server is stopped, so the
file is consistent; there is no `-wal` file after a clean stop).

## 2. Copy

```bash
bin/lesto db copy --from data/lesto.db \
  --to 'postgresql://lesto@db.internal:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/root.pem' \
  --to-password-file ~/.lesto-db-password
```

Exit 0 prints one line per table (rows and checksum, all `ok`) and ends with
`verified: N tables, M rows, counts and checksums identical`. Anything else:

| Exit | Meaning | Target |
|---|---|---|
| 2 `refusing: ...` | a server still runs, the source isn't at head, the target isn't empty, same database | untouched |
| 1 `copy failed: ...` | unreachable, a constraint the target enforces (e.g. a key too long for PostgreSQL), or a verification mismatch | left empty; fix the cause and run the same command again |

## 3. Point the server at PostgreSQL

In `data/config.env` (mode 600):

```
LESTO_DATABASE_URL=postgresql://lesto@db.internal:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/root.pem
LESTO_DB_PASSWORD_FILE=/Users/you/.lesto-db-password
```

Remove any `LESTO_DB=` line: naming the database twice is a startup error. Leave `data/lesto.db` where it is.

## 4. Start and verify

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.baton.server.plist
# sudo launchctl bootstrap system /Library/LaunchDaemons/com.baton.server.plist   # old server
# systemctl --user start lesto-checkout.service                                 # Linux (older: baton.service)
curl -s http://127.0.0.1:7777/api/health
```

- health: `"ok": true`, `"database": {"type": "postgresql", "schema": "current", "lease": "held", ...}`, no
  `warnings` about `fsync`/`synchronous_commit`
- the board shows every project; open a few tickets and check comments and history
- `bin/lesto projects` matches what it printed before the move
- the first JSON export appears in `data/exports/` within `LESTO_EXPORT_MINUTES` of the first change
- snapshots of the SQLite file stop (`data/backups/`); on PostgreSQL, backups are the operator's (`pg_dump`, the
  provider's snapshots) plus Lesto's JSON exports

## 5. Rollback

**Before anyone wrote on PostgreSQL:** stop the server (step 1), delete the two lines from `data/config.env`,
start it again. It serves the untouched `data/lesto.db`.

**After writes on PostgreSQL** (keep them): stop the server, copy back into a new file, then swap it in:

```bash
bin/lesto db copy --from 'postgresql://lesto@db.internal:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/root.pem' \
  --from-password-file ~/.lesto-db-password --to data/lesto-from-postgres.db
mv data/lesto.db data/lesto-before-rollback.db
mv data/lesto-from-postgres.db data/lesto.db
```

Then delete the two lines from `data/config.env` and start the server. It takes a startup snapshot as usual.

## Notes

- Idempotency records are not copied (they expire within 24 h); a client retrying a request from before the move
  is treated as new.
- Once the events feed exists (ADR-0009), the copy writes a new epoch on the target, so event pollers get `410`
  and resync. At revision 0003 there are no events yet, and the report says so.
- The copy holds the source's and the target's locks (the SQLite `lesto.lock`, the PostgreSQL lease) until it
  ends, so no server can start on either side meanwhile.
