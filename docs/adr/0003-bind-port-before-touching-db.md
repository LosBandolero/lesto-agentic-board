# 0003. Bind the port before touching the database

- Status: Accepted (recorded 2026-11-10)
- Deciders: the owner
- Tickets: TKT-5 (crash loop from a second launcher)

## Context

launchd restarts Baton whenever it exits (`KeepAlive`). TKT-5 showed what happens when two launchers
exist (a LaunchAgent and a LaunchDaemon): the second process started, ran its startup integrity check,
took a startup snapshot and could even "restore" the DB while the first one was serving it. Startup
does work that is only safe when this process is the only one using the DB.

## Decision

`main()` creates the listening socket first. If the bind fails, the process logs a clear message
("use bin/restart, not install-service"), sleeps 60 seconds so launchd does not respawn it every
5 seconds, and exits non-zero, **without opening the database, migrating, restoring or snapshotting**.
Only after a successful bind does it run `init_db()` (legacy rename, integrity check, auto-restore,
schema, startup snapshot) and start the backup thread.

The port is the instance lock. Restarts go through `bin/restart` (kill the port owner, let launchd
start a fresh one), never through `bin/install-service`.

## Alternatives considered

- **A lock file (`fcntl.flock`) next to the DB.** Works across ports, but stale locks after a crash
  need handling, and it still needs the port free. Could be added later for the case below.
- **Check the port, then bind later.** Racy.

## Consequences

- Two instances on the same port and DB cannot both start. Clear, tested
  (duplicate-instance test), and cheap.
- **Gap:** two instances on *different* ports with the same `BATON_DB` are not prevented; nor are two
  machines writing the same iCloud mirror (CLAUDE.md "never run Baton on both"). Packaging (TKT-62) and
  Docker (TKT-65) make other ports and hosts more likely, so a DB-adjacent `flock` and an instance id
  in the mirror are worth adding (see TKT-113).
- Any new startup step that touches the DB, migrations included (TKT-68), must come after the bind.
- While the 60 s back-off runs, the duplicate process is idle and harmless.
