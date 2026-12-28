# Operating Lesto

This guide is for whoever runs a Lesto instance, on a laptop, a small server or a VM. It covers:
- running it as a service (a checkout's `bin/install-service`, or the packaged installer with `lesto setup` and
  `lesto service`)
- where the data lives
- logs and settings
- why writes survive power cuts, and how to restore
- the off-machine mirror
- upgrading
- reaching the board from other devices

It links the detailed runbooks rather than repeating them. Placeholders: `<checkout>` is the folder you cloned
Lesto into, `<data>` is the data directory (below), `<host>.<tailnet>.ts.net` is your machine's Tailscale name, and
`board.example.com` is your own domain.

> **Never expose Lesto to the open internet.** Until you create a user, there is no built-in login: in token-free
> mode, the default on loopback, whoever can reach the port is the admin. Create users before sharing the board
> (section 7), keep Lesto on `127.0.0.1`, and reach it from other devices only through Tailscale or a TLS proxy
> (see [Remote access](#7-remote-access) and [SECURITY.md](../SECURITY.md#threat-model)).

## Contents

1. [Installing and running as a service](#1-installing-and-running-as-a-service)
2. [Where the data lives](#2-where-the-data-lives)
3. [Logs](#3-logs)
4. [Settings (`config.env`)](#4-settings-configenv)
5. [Durability: why writes survive a power cut](#5-durability-why-writes-survive-a-power-cut)
6. [Backups and restore](#6-backups-and-restore)
7. [Remote access](#7-remote-access)
8. [Upgrading](#8-upgrading)
9. [Health and monitoring](#9-health-and-monitoring)
10. [Telegram notifications (optional)](#10-telegram-notifications-optional)

## 1. Installing and running as a service

Lesto is one Python process: `server.py` (or `lesto serve` from the package). It binds `127.0.0.1:7777` by default (the installer
below picks the first free port from 7654 instead).
It needs Python 3.10 or newer. The server's own dependencies (SQLAlchemy, Alembic) come from hash-pinned lock files.

**From a checkout** (the usual way today):

```bash
git clone https://github.com/LosBandolero/lesto-agentic-board.git <checkout> && cd <checkout>
bin/setup                 # .venv from requirements/*.lock (network needed once); --postgres for PostgreSQL
bin/start                 # foreground, to try it: http://127.0.0.1:7777/
```

**As a package** from [PyPI](https://pypi.org/project/lesto/) (`pipx install lesto`, then `lesto serve`; or
`uvx lesto serve`). See
[reference.md, As an installed package](reference.md#as-an-installed-package-pipx--uvx). `pipx` gives you `lesto
serve` only; for a system service from a release zip, use the installer ([below](#packaged-install-the-installer)).

**As a service from a checkout**, so it starts by itself and restarts if it dies. The commands in the rest of this
section (`bin/install-service`, `bin/restart`) are for a checkout. `lesto service` and `lesto setup` exist only in
the packaged `lesto`, not in a checkout's `bin/lesto`, and `lesto service` works only on an install made by
`install.sh`: from a `pipx`, `uvx` or `pip` install, `lesto service install` refuses and changes nothing, so there clone the
repository and run `bin/setup`, then `bin/install-service` in the clone
([From a package to a service in a clone](#from-a-package-to-a-service-in-a-clone)).

| Platform | Command | Starts | Notes |
|---|---|---|---|
| macOS, a personal machine | `bin/install-service` | at login (a LaunchAgent) | no sudo |
| macOS, a machine that must survive outages | `sudo bin/install-service --system` | at boot, before anyone logs in (a LaunchDaemon) | also sets `pmset autorestart 1`, so the Mac powers back on |
| Linux | `bin/install-service` | at login (a systemd user unit) | `sudo loginctl enable-linger $USER` once, or it stops at logout and does not start at boot |

The service is `lesto-checkout.service` on Linux and `com.lesto.checkout` on macOS. A service installed under the
older names (`baton.service`, `com.baton.server`) keeps its name when you upgrade or re-run the installer; nothing
needs to be reinstalled. In the commands below, use the name your install has.

- **After a code or settings change, restart** ([Restarting](#restarting)). Never re-run the installer to restart. On macOS a
  second launcher would crash-loop against the first; the installer refuses to add an agent next to a daemon.
- `bin/install-service --print` shows the plist or unit it would install and changes nothing; use it to preview.
  `bin/install-service --uninstall` removes it. On Linux, `bin/install-service --status` shows the state.
- **The installer replaces an existing Lesto service only from the same checkout.** If the installed agent, daemon
  or unit runs another checkout (say the live one, while you're in a second clone), install and `--uninstall`
  refuse with exit 2 and name both paths. This covers the pre-rename `com.ticketing.server` too. They also refuse
  one whose checkout can't be read from the file. To update the service, run the installer from its own
  checkout. To move it to another checkout, first run `bin/install-service --uninstall` from the checkout that
  owns it, then install from the new one. There is no override flag. A service whose checkout no longer exists
  (no `bin/start` there) is replaced, with a note.
  `-h`/`--help` prints the usage. Any unknown argument exits 2 and changes nothing.
- **Exit code 2** means Lesto refused a setting, for example a non-loopback `LESTO_HOST` without
  `LESTO_ALLOW_REMOTE=1`, or a missing `.venv`. systemd doesn't restart on 2. Fix `config.env`, then
  restart ([Restarting](#restarting)).
- **Run one instance per database.** A second server on the same database stops at the instance lock
  (`<data>/lesto.lock`) and touches nothing. Two *machines* with copies of the same data would split your tickets
  between two databases, so run exactly one. The mirror's single-writer guard (section 6) protects the mirror, not
  your workflow.

### Restarting

How you restart a checkout depends on how you started it:

| Running as | Restart with |
|---|---|
| `bin/start` in a terminal, no service | Ctrl-C in that terminal, then `bin/start` again. **Don't use `bin/restart`:** it stops the server and nothing starts it again |
| a service from `bin/install-service` | `bin/restart` |

`bin/restart` needs no port: it stops the process that holds this instance's lock (`<data>/lesto.lock`) and runs this
checkout's `server.py`, so a port from `config.env`, also one you just changed, works. It never stops another program
or another checkout's server. If none of this checkout's servers is running, it says so and exits 1.
`bin/remote-access` does not read `config.env`: on a port other than 7777 run `LESTO_PORT=7788 bin/remote-access`. In
the foreground, if you chose the port with `LESTO_PORT=7788 bin/start` rather than in `config.env`, start it that way
again.

### From a package to a service in a clone

A `pipx`, `uvx` or `pip` install of `lesto` cannot install a service (`lesto service install` refuses there). For a
service, use a clone, in this order:

```bash
git clone https://github.com/LosBandolero/lesto-agentic-board.git <checkout> && cd <checkout>
bin/setup                 # first: without the clone's .venv the service cannot start
bin/install-service       # then the service; it starts the server on 127.0.0.1:7777
```

`bin/install-service` without `bin/setup` is refused: it prints `.venv is missing; run bin/setup ... first`, exits 1
and installs nothing. The same goes for a `.venv` that is broken or incomplete (for example after a Python upgrade);
a service that is already installed is left as it is and keeps running. Run `bin/setup`, then `bin/install-service`
again.

**The clone starts empty.** It keeps its own `data/` folder, so the tickets you made with the package stay where
they are (`~/Library/Application Support/lesto` on macOS, `$XDG_DATA_HOME/lesto` or `~/.local/share/lesto` on
Linux) and the new board does not show them. To bring them over, copy the database **after `bin/setup` and before
`bin/install-service`**, with the package's `lesto serve` stopped:

```bash
bin/lesto db copy --from ~/.local/share/lesto/lesto.db --to data/lesto.db     # macOS: "$HOME/Library/Application Support/lesto/lesto.db"
```

It copies every project, ticket, comment, user and token, verifies the copy and leaves the package's folder as it
was. It refuses, and writes nothing, while a server still runs on the package's data, and when `data/lesto.db`
already holds a board (the clone was started before: stop it and move `data/lesto.db` away first). The package and
the clone must be the same Lesto version: with a different database schema it refuses and says so. Settings from the package's `config.env`
are not copied: write the ones you need into `data/config.env`. After that, use one of the two, not both: tickets
added through the package afterwards are not in the clone.

### Packaged install (the installer)

No release zips are published yet: install from a checkout. This section describes the installer for when they are.

A release zip carries `install.sh`, `uninstall.sh` and the program. The packaged install runs as a **system
service** under its own account, not from a checkout, so `bin/install-service` and `bin/restart` do not apply to it.
Run the scripts with `bash`, as root, from the unpacked zip:

```bash
sudo bash install.sh [--unattended] [--answers-file FILE] [--reconfigure] [--yes] [--dry-run]
sudo lesto service status           # print | install | uninstall | start | stop | restart | status
sudo lesto setup                    # the configuration wizard (the installer runs it for you)
```

- **`install.sh`** checks the machine, takes its own install lock, copies the program to `/opt/lesto`, creates the
  service account, runs `lesto setup`, installs the service and waits for `/api/v1/health`. The first install always
  runs the wizard; later runs keep your settings unless you add `--reconfigure`. `--unattended` asks nothing: the
  wizard reads `--answers-file` (a `KEY=VALUE` file, mode 600 if it holds a password) and `LESTO_SETUP_*` variables.
  `--dry-run` prints the plan and changes nothing; `--yes` skips the confirmation. Exit codes: 0 done (or nothing to
  do), 1 failed while acting (the message says what state the machine is in), 2 refused before anything changed.
- **Linux only for now.** It needs systemd and a glibc 2.34 or newer system. On macOS `install.sh` is still a stub
  that exits 2 and changes nothing; the macOS installer is TKT-199.
- **The default port is the first free one from 7654 to 7777**, usually 7654, not 7777. The commands in the rest of
  this guide that show `127.0.0.1:7777` mean your `LESTO_PORT`.
- **`lesto setup`** writes `config.env` and, for PostgreSQL, the password file `db-password` (both in
  `/etc/lesto`). It exits 0 written, 1 an error while writing (the old config is intact), 2 refused, 3 the PostgreSQL connection test failed or you aborted; nothing is written on 2 or 3. Exit 2 also covers a running server on the chosen port or a held `lesto.lock`, so when you run it by hand, stop the service first (`sudo lesto service stop`).
- **`lesto service`** manages the system unit (`/etc/systemd/system/lesto.service`; on macOS the LaunchDaemon
  `com.lesto.server`). Run it with `sudo`. `install`, `start` and `restart` first check that `/opt/lesto/bin/lesto`
  and the service account exist, and refuse with exit 2 when they do not (a `pipx`, `uvx` or `pip` install of
  `lesto`): nothing is written or started, and the message points to `bin/setup`, then `bin/install-service` in a clone
  ([From a package to a service in a clone](#from-a-package-to-a-service-in-a-clone)).
- **`uninstall.sh`** (Linux; on macOS it exits 2 and changes nothing, the macOS one is TKT-202): `sudo bash /opt/lesto/uninstall.sh [--purge] [--yes] [--dry-run]`.
  By default it stops the service (the server takes its shutdown snapshot), removes the unit, `/opt/lesto` and the
  `lesto` link (only when `/usr/local/bin/lesto` is a symlink into `/opt/lesto`; any other file there is left alone, with a note) and any leftover `/opt/lesto.new`, `/opt/lesto.prev` and `/opt/lesto.failed` trees, and **keeps** your tickets (`/var/lib/lesto`), settings (`/etc/lesto`), logs and the `lesto`
  account, so a later `install.sh` finds them again. `--purge` also deletes those, after listing them and asking you
  to type `yes`; without a terminal it refuses unless you add `--yes`. `--dry-run` prints what it would do. With
  PostgreSQL it never touches the remote database; with `--purge` it prints the `DROP DATABASE` and `DROP ROLE` commands you may run yourself. A second run says
  "nothing to do". Exit codes as for `install.sh`. It also refuses while an `install.sh` run is in progress.
- **Upgrade** by re-running `install.sh` from the newer zip (section 8).

## 2. Where the data lives

**`<data>` must be on a local filesystem, never NFS, SMB/CIFS, sshfs or another network share**, and not a folder
that a cloud client syncs. SQLite's write-ahead log needs shared memory and real file locks, which network
filesystems don't give: the database can be corrupted. A network folder is fine as the mirror (`LESTO_MIRROR_DIR`,
section 6), which only receives finished copies.

| Install | Data directory `<data>` |
|---|---|
| A checkout | `<checkout>/data/` |
| The package on macOS, `lesto serve` | `~/Library/Application Support/lesto` |
| The package on Linux, `lesto serve` | `$XDG_DATA_HOME/lesto` (default `~/.local/share/lesto`) |
| The installer, Linux | `/var/lib/lesto`; settings `/etc/lesto/config.env`; logs `/var/log/lesto`; account `lesto` |
| The installer, macOS (TKT-199) | `/Library/Application Support/Lesto`; logs `/Library/Logs/Lesto`; account `_lesto` |
| Any install | `LESTO_DATA_DIR` (or `lesto serve --data-dir`) picks another folder |

Inside it:

| Path | What |
|---|---|
| `lesto.db` (+ `-wal`, `-shm`) | the SQLite database. **Never edit it by hand or copy it while the server runs.** Use the API, `bin/lesto backup` and `bin/restore` |
| `config.env` | settings (section 4). It is here unless `LESTO_CONFIG_FILE` moves it (the installer puts it in `/etc/lesto`). Keep database passwords out of it: use `LESTO_DB_PASSWORD_FILE`, a mode 600 file owned by the user Lesto runs as; the server refuses to start if that file has a wider mode (TKT-194) |
| `backups/` | snapshots (section 6), on the same disk |
| `logs/server.log` | the log (section 3) |
| `lesto.lock` | the instance lock |
| `state.json` | the change feed's epoch sidecar, used after restores |
| `users-exist` | written once the instance has a user account. While the database can't be asked, it keeps the server from falling back to token-free mode. Don't delete it (Lesto never does); it holds nothing secret. `lesto db copy` writes it for a copy that has users. A database put in place by hand has none until the server has asked that database once: create the empty file yourself if the server might start while the database is unreachable |
| `corrupt-<ts>/`, `replaced/` | databases set aside by an auto-restore or by `bin/restore` |

With PostgreSQL the tickets live in your database server instead; see
[operations/postgres.md](operations/postgres.md). The data directory still holds `config.env` and the logs.

## 3. Logs

- `<data>/logs/server.log`, rotated by the server itself at 5 MB, keeping `server.log.1` to `.5`
  (`LESTO_LOG_MAX_BYTES`, `LESTO_LOG_KEEP`). The service's stdout and stderr go to the same file. The installer
  puts it at `/var/log/lesto/server.log` (Linux) and `/Library/Logs/Lesto/server.log` (macOS).
- **The installer on Linux (systemd): `sudo journalctl -u lesto` as well.** The server opens `server.log` itself,
  as the `lesto` account; systemd only gets what is written before that, and what the server cannot put in the
  file (TKT-314). So when the service does not start and `server.log` has nothing new, look there:
  `sudo journalctl -u lesto -n 50`, or `sudo lesto service status`. Each start leaves one line,
  `Lesto logs to /var/log/lesto/server.log from here on`; everything after it is in the file, including a refused
  setting or a busy port.
- If the journal says `cannot open the log file /var/log/lesto/server.log`, the server is running and logs to the
  journal instead. It never follows a link at that name and never replaces what is there. Look first:
  `sudo ls -l /var/log/lesto/`. A file owned by `root` (left by an older version's systemd) is harmless: remove it
  with `sudo rm /var/log/lesto/server.log` and `sudo lesto service restart`. A link (`l`, with `->`) was put there
  by something running as `lesto`: note where it points, remove it the same way, and treat the service account as
  compromised.
- **An install up to 0.6.10 that cannot be upgraded yet** (TKT-314): its unit lets systemd, as root, open
  `server.log` by name in a folder the `lesto` account owns, so whoever controls that account can make root
  append to any file at the next restart. Until you upgrade, send the unit's output to the journal with a drop-in:

  ```sh
  sudo mkdir -p /etc/systemd/system/lesto.service.d
  printf '[Service]\nStandardOutput=journal\nStandardError=journal\n' | sudo tee /etc/systemd/system/lesto.service.d/10-journal.conf
  sudo systemctl daemon-reload
  sudo systemctl restart lesto
  systemctl show lesto -p StandardOutput -p StandardError    # both must say journal
  ```

  **After a rollback to 0.6.10 or older, the drop-in is needed again.** A rollback, by hand or the automatic
  one of `install.sh` when the new version does not become healthy, puts the old unit back, and with it the
  `append:` lines. A drop-in that is already there survives it (`lesto service install` replaces only
  `lesto.service`, never the `lesto.service.d` folder): keep it, or add it again with the commands above, until an
  upgrade succeeds.

  From then on that version logs only to the journal (`sudo journalctl -u lesto`); `server.log` stops growing and
  is not rotated. After the upgrade the server writes `server.log` again; remove the drop-in then
  (`sudo rm -r /etc/systemd/system/lesto.service.d && sudo systemctl daemon-reload`), though leaving it is harmless.
- An unexpected error answers `{"error": "internal error", "id": "1a2b3c4d"}`; search the log for
  `internal error 1a2b3c4d` to find the traceback.
- The startup line names the version: `Lesto X.Y.Z running at ...`.

## 4. Settings (`config.env`)

`<data>/config.env` holds one `KEY=VALUE` per line, with `~` expanded. It is read at startup, so restart after a
change ([Restarting](#restarting) for a checkout, `sudo lesto service restart` for the installer). Environment variables work
too. `LESTO_CONFIG_FILE` moves the file elsewhere; it is read from the environment only, never from `config.env`
itself (the installer sets it to `/etc/lesto/config.env`). The full list is in [reference.md, Settings](reference.md#settings)
and [Choosing the database](reference.md#choosing-the-database-tkt-120-adr-0010-1). The ones operators set most:

| Key | Default | What |
|---|---|---|
| `LESTO_PORT` | `7777` | the port (the installer chooses the first free one from 7654) |
| `LESTO_HOST` | `127.0.0.1` | the bind address; anything off-loopback also needs `LESTO_ALLOW_REMOTE=1` and always requires tokens |
| `LESTO_ALLOWED_HOSTS` | `*.ts.net` | Host names the server answers to, besides localhost (section 7) |
| `LESTO_REQUIRE_TOKEN` | off | require API tokens on loopback too (section 7) |
| `LESTO_BACKUP_MINUTES` | `10` | the snapshot interval when something changed |
| `LESTO_MIRROR_DIR` | unset | the off-machine mirror folder (section 6) |
| `LESTO_MIRROR_KEEP_DAYS` | `90` | how long the mirror keeps its daily copies |
| `LESTO_DATABASE_URL` | unset | PostgreSQL instead of SQLite ([operations/postgres.md](operations/postgres.md)) |
| `LESTO_AUTO_MIGRATE` | `1` | `0`: don't migrate at startup; the API answers 503 until `lesto db upgrade` has run |

Pre-rename names (`BATON_*`, `TICKETING_*`) are still read. If more than one is set, `LESTO_*` wins.

## 5. Durability: why writes survive a power cut

Lesto is built for machines that lose power or sleep without warning:

1. **No lost writes.** SQLite runs in WAL mode with `synchronous=FULL`, and every write is one transaction. When an
   API call returns, the change is on disk.
2. **Bind first, then lock, then touch the database.** A duplicate instance exits before it reads anything.
3. **Integrity check and auto-restore at every start.** A missing or corrupt database is moved to
   `corrupt-<ts>/`, and the newest healthy snapshot is restored: the local ones first, then the mirror.
4. **Snapshots** (SQLite's online backup API) are taken at startup, at shutdown, and every 10 minutes when
   something changed. Retention is tiered and bounded at about 150 files:
   - the newest 24
   - then hourly for 48 hours
   - daily for 30 days
   - weekly for a year

   Pre-migrate snapshots are kept separately, at most 3.
5. **The service restarts it.** launchd `KeepAlive` or systemd `Restart=always`. On macOS, `--system` also powers
   the machine back on after an outage.

## 6. Backups and restore

### Snapshots on this disk

```bash
bin/lesto backup            # a snapshot now (the API: POST /api/backups, admin; with users, needs an admin token)
bin/restore                 # list the snapshots, newest first (and the mirror's, if one is set)
curl -s http://127.0.0.1:7777/api/export > lesto-export.json    # projects, tickets, workflows (admin)
# with user accounts, add: -H "Authorization: Bearer $LESTO_TOKEN"   (users and tokens are not in the export)
```

### The off-machine mirror (any folder: an external disk, a NAS)

The snapshots in `<data>/backups/` sit on the same disk as the database, so they don't survive a dead disk or a
stolen laptop. Point `LESTO_MIRROR_DIR` at a folder on another device, for example a mounted external disk
(`/Volumes/<disk>/lesto-mirror`) or a NAS share (`/mnt/<nas>/lesto-mirror`):

```bash
echo 'LESTO_MIRROR_DIR=/Volumes/<disk>/lesto-mirror' >> <data>/config.env      # then restart, see Restarting
```

Every snapshot then also writes:
- `lesto-latest.db`
- `lesto-latest.json`, a human-readable export
- one `.db` and one `.json` per day under `daily/`, kept for `LESTO_MIRROR_KEEP_DAYS` days

**Only one instance writes a given mirror.** `mirror-owner.json` names the owner. Another instance that finds a live
owner there stops mirroring, and `/api/health` warns. A clean shutdown releases the mirror. After a crash, a
replacement takes over after about 30 minutes.

If the mirror folder is missing (the disk isn't mounted), mirroring fails, `/api/health` reports it and the board
shows a red banner. The local snapshots carry on.

### Restore walkthrough

`bin/restore` is for a checkout. It deliberately never touches `lesto.service` or `com.lesto.server`, the units of a
packaged install, so do not run it on an installer-based machine; use `lesto restore` as below.

**A checkout (macOS or Linux):** if you run `bin/start` in a terminal with no service, stop it with Ctrl-C first
and start it again afterwards; `bin/restore` refuses while it runs. It only stops a service that runs this
checkout.

1. **List** what there is: `bin/restore`. Pick a snapshot, local or from the mirror.
2. **Restore** it: `bin/restore <file-or-name>`. The script:
   - checks the snapshot's integrity (with Python's sqlite3; no `sqlite3` command needed)
   - stops the service: the launchd service on macOS, the systemd user unit (`lesto-checkout.service`, older installs `baton.service`) on Linux
   - waits until the server has let go of the instance lock (`<data>/lesto.lock`) and its port. If it hasn't
     within 60 seconds, or no service was running and a server still is, it refuses and changes nothing
   - marks `state.json`, so change-feed clients resync (their old cursors get `410`)
   - keeps the current database with its `-wal` and `-shm` in `replaced/<timestamp>/` next to the database
     (`<data>/replaced/` by default; nothing is deleted), then swaps the snapshot in with one atomic rename. At
     every moment the folder holds a whole database, the old one or the new one
   - starts the service again after a restore (exit 0) or a refusal (exit 2, nothing changed). **Exit 1** means
     the swap stopped part-way (a full disk, a power cut). The service is then left stopped on purpose. Check the
     database and `replaced/<timestamp>/` (the script names both), then start it with the command it prints
3. **Check** that `curl -s http://127.0.0.1:7777/api/health` reports `"ok": true` and the board shows what you
   expect.

**A packaged install:** `lesto restore` does the same on the package's data dir, without the service part, so you
stop and start the service yourself. For the installer's system service:

1. `sudo lesto restore` lists the snapshots (local and the mirror's).
2. `sudo lesto service stop`.
3. `sudo lesto restore <file-or-name>`. It refuses (exit 2, nothing changed) while a server holds the instance lock
   or the port. Run as root, it drops to the service account (`lesto`, or `_lesto` on macOS), so the restored files
   belong to it.
4. `sudo lesto service start`, unless it exited 1: then check the database and `replaced/<timestamp>/` first.

With `pipx` or `uvx` and no installer, stop whatever runs `lesto serve` (Ctrl-C, or your own unit) instead of step 2.

`lesto restore --check <file>` only checks a snapshot. A server database (PostgreSQL) is restored with its own
tools; `lesto restore` refuses it.

**An offline snapshot while the server is stopped** (TKT-210): `lesto snapshot [--reason NAME]` copies the
database through the SQLite backup API into `backups/lesto-<reason>-<timestamp>.db` (default reason `manual`) and
prints the path. As root it also drops to the service account. `--wait SECONDS` waits that long for a stopping
server to let go instead of refusing at once (the installer uses it). It refuses (exit 2, nothing written) while a server holds `lesto.lock` or answers on the port,
and exits 1 with no partial file if the copy fails. The installer runs `lesto snapshot --reason
preupgrade-<old version>` before an upgrade; those are kept to the newest 3. A snapshot with any other reason
sits outside the tiered retention and is never pruned: it is yours to delete. A run killed part-way (a power cut)
leaves `.lesto-<name>.db.tmp` in `backups/`; the next successful snapshot removes such files once they are a day
old. On PostgreSQL nothing is taken (exit 0 with a note).

- **A new machine, after losing the old one:**
  1. Install Lesto.
  2. Put the same `config.env` in place, with `LESTO_MIRROR_DIR` pointing at the mirror.
  3. Start it. With no database, the server restores itself from the mirror.

  Make sure the old machine can never come back up at the same time.

**Accounts: what an operator should know (TKT-243).**

- **Anyone who can reach the login can lock a known username out of it**, for up to 15 minutes at a time: five wrong
  passwords for a name start the wait (30 seconds, doubling), whoever sent them. Tokens are not affected, and the
  counters are in memory only, so a restart clears them. A login behind Tailscale or a proxy with its own access
  control limits who can do this.
- **An admin's password reset does not revoke the user's tokens.** It ends the user's sessions only. After a
  suspected compromise: reset the password, then revoke that user's tokens (`lesto token list`, `lesto token
  revoke ID`), or disable the user, which stops sessions and tokens at once.
- **Never serve accounts over plain HTTP on a network.** Lesto does not do TLS itself. With a `LESTO_HOST` that is
  not loopback and no `https://` `LESTO_PUBLIC_URL`, the server starts but logs a `WARNING` block at every start:
  passwords, session cookies and tokens would cross the network unencrypted. Keep `LESTO_HOST=127.0.0.1` behind
  Tailscale Serve or a TLS proxy (section 7).
- **Set `LESTO_PUBLIC_URL` to the `https://` address** when the board is served over TLS. Browsers are then also
  told to use https only for this host (`Strict-Transport-Security`). Only then is the session
  cookie `Secure` and bound to this host (`__Host-`); without it, another site on a sibling host name could plant
  a session cookie in a browser.

**After any restore, with user accounts (TKT-243):** everyone signs in again. The server deletes every login
session when it starts on restored data (the same step that rotates the change feed's epoch; `lesto db copy` does it
on the target), so a snapshot can't bring back a session that was logged out. Users and tokens do come back as they
were at the snapshot: a user disabled since is enabled again, a revoked token works again, a changed password is the
old one. Review both before letting people back in (`lesto user list --local`, `lesto token list --local`). A
snapshot holds password hashes and session hashes: keep it as carefully as the database itself.

PostgreSQL backups use the database's own tools (`pg_dump`/`pg_restore`); see
[operations/postgres.md](operations/postgres.md).

## 7. Remote access

Lesto does **not do TLS**. The safe pattern is always the same: Lesto stays on `127.0.0.1`, and Tailscale or a
reverse proxy in front of it adds encryption. Lesto's own accounts, or the network, decide who gets in. Never expose
it to the open internet.

### First: create the users

While no user exists, everyone who reaches the board through Tailscale or a proxy on the same machine is the admin.
Create the first admin from the terminal (the server running), then the others:

```bash
bin/lesto user add alice --admin --local                      # installed package: lesto user add ...
bin/lesto user add bob --role member --must-change --local    # viewer, member (default) or admin
bin/lesto user passwd alice --local                           # a locked-out admin's way back in
bin/lesto user disable bob --local                            # users are disabled, never deleted
```

From the first user on, the board asks for a login and every script and agent needs a token
([Token files](#token-files-for-scripts-and-agents)). Set `LESTO_PUBLIC_URL` to the `https://` address people open,
so the session cookie is `Secure`. Details: [reference.md, User accounts](reference.md#user-accounts-and-login-tkt-243).

### Tailscale Serve (recommended for a personal or team tailnet)

```bash
bin/remote-access          # runs: tailscale serve --bg 7777, prints https://<host>.<tailnet>.ts.net/
bin/remote-access --off
```

Only devices signed in to your tailnet can reach it, over HTTPS. The default `LESTO_ALLOWED_HOSTS=*.ts.net` already
accepts the tailnet name.

One-time setup:

1. Install Tailscale and sign in. On macOS, use the Tailscale app with Settings → Launch at login on, so it comes
   back after a restart. Headless alternative, not alongside the app: `brew install tailscale && sudo brew services
   start tailscale && sudo tailscale up`. On Linux, your distribution's `tailscaled` service.
2. Enable Serve/HTTPS for the tailnet. The first `tailscale serve` prints the admin link.
3. Run `bin/remote-access`. Tailscale stores the serve config, so the route comes back after a restart. It can take
   about 40 s with the Mac app, because the CLI waits on the app.
4. Install Tailscale on your phone or laptop and sign in with the same account.

**Who is admin?** Tailscale connects from 127.0.0.1. So while no user exists, every device on your tailnet acts as the
local admin. Create users (above) to require a login, and set `LESTO_PUBLIC_URL=https://<host>.<tailnet>.ts.net`.

### Token files for scripts and agents

Once a user exists (or `LESTO_REQUIRE_TOKEN=1`), every client on the machine needs one: the `lesto` CLI in scripts and agent
shells, and the MCP server behind Claude. Keep each token in a file only you can read, not in a shell profile or in
`~/.claude.json`, and point the clients at the file with `LESTO_TOKEN_FILE`
([reference.md, Token files](reference.md#token-files-tkt-264)). One token per machine or role, not per agent: the
token's name is the principal, and `actor` still names the agent.

```bash
mkdir -p -m 700 ~/.config/lesto
(umask 077; bin/lesto token create agents --scope write --local > ~/.config/lesto/agents-token)
ls -l ~/.config/lesto/agents-token                  # -rw------- and yours; the clients refuse anything wider
LESTO_TOKEN_FILE=~/.config/lesto/agents-token bin/lesto projects        # test it
# the MCP server, once per machine (user scope covers every project); then restart the Claude sessions
# on a port other than 7777, add:  -e LESTO_URL=http://127.0.0.1:7788  (and export LESTO_URL for the CLI)
claude mcp add --scope user lesto -e LESTO_ACTOR=claude \
  -e LESTO_TOKEN_FILE="$HOME/.config/lesto/agents-token" -- python3 "$PWD/mcp_server.py"
```

`--local` writes the token into the database while the server runs and prints only the secret on stdout, so
nothing shows it on screen. `~/.claude.json` then holds the path, not the secret. For shells, `export
LESTO_TOKEN_FILE=$HOME/.config/lesto/agents-token` in the profile does the same for the CLI. A set `LESTO_TOKEN`
still wins over the file, so remove it from the environment when you switch. A file the clients can't use (missing,
a symlink, another owner, readable by group or others, empty) stops them with a message that names the path; they
never fall back to sending no token. To rotate, write a new token to the same file and revoke the old one with
`bin/lesto token revoke ID --local`; running MCP servers read the file on every request.

### A reverse proxy with TLS (Caddy or nginx)

Use one for your own domain or a LAN without Tailscale. Leave `LESTO_HOST` on `127.0.0.1`, create the users, and
tell Lesto its public name, otherwise it answers 403:

```bash
bin/lesto user add alice --admin --local
printf 'LESTO_ALLOWED_HOSTS=board.example.com\nLESTO_PUBLIC_URL=https://board.example.com\n' >> <data>/config.env      # then restart, see Restarting
```

A second login in the proxy (basic auth) is optional. If you add one, **strip the `Authorization` header** before it
reaches Lesto, as below: Lesto accepts only `Bearer` there and answers 401 to a forwarded `Basic` one. Stripping it
also removes API tokens, so scripts and agents then have to run on the server itself or reach it another way.
Without proxy basic auth, delete those lines and tokens work through the proxy.

**Caddy** (it gets and renews the certificate itself). Make the password hash with `caddy hash-password`:

```caddyfile
board.example.com {
    basic_auth {
        alice <bcrypt-hash-from-caddy-hash-password>
    }
    reverse_proxy 127.0.0.1:7777 {
        header_up -Authorization        # only with basic_auth above
    }
}
```

**nginx** (a certificate from your CA or certbot). Make the password file with
`htpasswd -c /etc/nginx/lesto.htpasswd alice`:

```nginx
server {
    listen 443 ssl;
    server_name board.example.com;
    ssl_certificate     /etc/ssl/board.example.com/fullchain.pem;
    ssl_certificate_key /etc/ssl/board.example.com/privkey.pem;

    auth_basic           "Lesto";
    auth_basic_user_file /etc/nginx/lesto.htpasswd;

    client_max_body_size 1m;            # Lesto refuses bodies over 1 MB anyway
    location / {
        proxy_pass http://127.0.0.1:7777;
        proxy_set_header Host $host;    # the allow-list checks it
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;   # the login throttle's client address
        proxy_set_header Authorization "";   # only with auth_basic above
        proxy_read_timeout 150s;        # a manual snapshot or export of a big board can take a while
    }
}
server { listen 80; server_name board.example.com; return 301 https://$host$request_uri; }
```

**Warnings:**
- **While no user exists, everyone the proxy lets in acts as the admin**, because the proxy connects from
  127.0.0.1. Create users first; `LESTO_AUTH=accounts` requires a login even before the first one.
- Never serve the board over plain HTTP on a network, not even "just on the LAN".
- Don't set `LESTO_HOST=0.0.0.0` to skip the proxy. Off-loopback, Lesto requires a login or a token and refuses to
  start without `LESTO_ALLOW_REMOTE=1`, but nothing encrypts the connection.
- Don't put it on the open internet. Restrict the proxy to your network or VPN.

## 8. Upgrading

**Before any upgrade:** read the version's **Upgrading** section in [CHANGELOG.md](../CHANGELOG.md), and take a
snapshot (`bin/lesto backup`; with user accounts it needs an admin token in `LESTO_TOKEN` or `LESTO_TOKEN_FILE`, see
[reference.md, API tokens](reference.md#api-tokens-tkt-84). Without one, the server also snapshots at shutdown and
before every schema migration).

**A checkout:**

```bash
cd <checkout>
git pull --ff-only
bin/setup                 # BEFORE restarting (the server refuses to start on an outdated .venv)
```

Then restart, the way that matches how you run it ([Restarting](#restarting)):

```bash
# with a service (bin/install-service):
bin/restart
# without a service: press Ctrl-C in the terminal that runs bin/start, then
bin/start
```

Check it (use your port):

```bash
curl -s http://127.0.0.1:7777/api/health     # "ok": true, and "version" is the new one
```

On another port, `bin/lesto` also needs `export LESTO_URL=http://127.0.0.1:7788`, for the snapshot too.

**An installer-based install:** unpack the newer zip and re-run `sudo bash install.sh` (add `--dry-run` to see the
plan first). It refuses a downgrade. It stops the service, takes its own snapshot with `lesto snapshot --reason
preupgrade-<old version>` (the newest 3 are kept), swaps the program in, and waits for health. If the new program
does not come up, the installer rolls back to the previous program (kept at `/opt/lesto.prev` during the upgrade;
it is deleted after a successful one) only when no migration ran. If a migration ran, the old program cannot serve
the new schema, so the installer leaves the new program in place with the service stopped, and you restore the
`preupgrade-<old version>` snapshot with `sudo lesto restore`. With PostgreSQL no snapshot is taken: take your own
backup first. Your settings are kept unless you pass `--reconfigure`.

**A package without the installer:** `pipx upgrade lesto` (or `pipx install --force /path/to/lesto`), then restart
the service. With `uvx`, `uvx lesto@X.Y.Z serve` picks the version.

**Schema migrations** run at startup, automatically:
1. A pre-flight: free disk at least 3× the database.
2. A **pre-migrate snapshot**, `<data>/backups/lesto-premigrate-<from>-<ts>.db`.
3. One transaction per revision.

A failed revision rolls back and the server exits for the service to retry. Details:
[reference.md, Schema migrations](reference.md#schema-migrations-alembic-tkt-68).

**Rolling back an upgrade that migrated the database:** the old version can't serve the newer schema. It answers
503 with `schema: "newer"` and never downgrades. To go back:

1. Reinstall the old version: `git checkout vX.Y.Z && bin/setup`, or `pipx install lesto==X.Y.Z`.
2. Restore that version's pre-migrate snapshot (without a service, stop `bin/start` first): `bin/restore <data>/backups/lesto-premigrate-<from>-<ts>.db`.
   **Every write since the upgrade is lost.**
3. Start or restart the server ([Restarting](#restarting)).

If no migration ran (the CHANGELOG says so, or `/api/health` shows the same `schema_revision` as before), going back
is just the old code plus a restart ([Restarting](#restarting)).

Related runbooks:
- [switch-to-venv.md](runbooks/switch-to-venv.md): moving an older checkout onto `.venv`
- [move-to-postgres.md](runbooks/move-to-postgres.md): moving from SQLite to PostgreSQL

## 9. Health and monitoring

`GET /api/health` (or `/api/v1/health`) answers liveness and the version without a token. With `read` scope it adds:
- the last snapshot and mirror copy, and their errors
- the database: `schema` is one of `current`, `pending`, `newer`, `blocked` or `unknown`, plus its revision
- whether the instance is exposed off-loopback

The board shows a red banner when snapshots or the mirror are failing, or when changes have gone without a snapshot
for more than two intervals. A simple external check:

```bash
curl -fsS -m 5 http://127.0.0.1:7777/api/health | grep -q '"ok": *true' || echo "Lesto is down"
```

## 10. Telegram notifications (optional)

Any team can connect its own Telegram bot. Lesto then sends a message to a person when a ticket in a project they
own needs them. A project's owners are the people you list for it; they are notification recipients, not user
accounts.

- a ticket is **assigned to them** (created that way, or reassigned)
- a ticket **they created gets a comment** from someone else
- a ticket **they created changes status**

One message per event, never for something they did themselves. It is off until a bot token file exists.

A message is plain text: the project's name and the ticket key, one line that says what happened, the ticket's
title, for a comment its first 300 characters, then the link (TKT-233):

```
Beehive · BEE-41
Assigned to you by Amy
Fix login on mobile
https://board.example.ts.net/#BEE
```

```
Beehive · BEE-41
New comment from Amy
Fix login on mobile
"Which browser does this happen in?"
https://board.example.ts.net/#BEE
```

```
Beehive · BEE-41
Status changed from In Progress to In Review by Amy
Fix login on mobile
https://board.example.ts.net/#BEE
```

The name and the status names are the ones the project and its workflow have when the message is sent. A status
the workflow no longer has is shown by its id, and a project deleted in the meantime leaves just the ticket key on
the first line. The link opens the project's board, not the ticket: the board has no address for one ticket yet.

**Set up**

1. Create a bot with Telegram's BotFather and put its token, alone, in a file in the data dir that only the
   server's user can read: `chmod 600 <data>/telegram-token`. The token goes nowhere else: not in `config.env`,
   the database, a ticket or the repository.
2. In `<data>/config.env`:
   ```
   LESTO_TELEGRAM_TOKEN_FILE=telegram-token
   LESTO_PUBLIC_URL=https://board.example.ts.net
   ```
   `LESTO_PUBLIC_URL` is the board's address as people open it; it becomes the link to the project's board in
   each message. Without it the messages carry no link.
3. Restart. The log says `telegram notifications on (token file ...)`.
4. Each person opens the bot in Telegram and presses Start (a bot cannot write first). Their chat id is the
   number a bot such as `@userinfobot` tells them.
5. Add the people and what they own (admin scope):
   ```bash
   lesto person add Maya --chat <chat id> --alias maya-cli --project DEMO
   lesto owners set DEMO Maya Noor      # or set a project's owners in one go
   lesto person test Maya               # sends one real message
   ```
   The name is the one tickets are assigned to them under (`assignee`, `created_by`; case is ignored). An alias
   is another name the same person acts under, for example through the CLI or an agent: changes made under the
   name or an alias are their own and send nothing.

**What to expect**

- Delivery starts from the moment a person is added: nothing older is sent, also not when a project is added
  to them later. While the server is down or asleep nothing is lost; it goes on from each person's stored place
  at the next start. An event more than 24 hours old by then is not sent (the log says `skipped_old`).
- A crash between a send and its record can repeat that one message. Nothing else is sent twice.
- `lesto person deliveries NAME` shows what was done per event, newest first: `sent`, `skipped_old` or
  `skipped_failed` with Telegram's reason. The newest 500 rows per person are kept.
- A chat Telegram refuses (400, 403: the person blocked the bot or never pressed Start, a wrong chat id) is
  recorded as `skipped_failed` and skipped, so it holds nobody else up. `lesto person test NAME` shows the
  reason at once.
- A token Telegram rejects (401, 404), a network error or a Telegram outage skips nothing: the messages wait
  and are retried, first after 5 seconds, then less often, up to every 5 minutes. `server.log` says so once.
- Without a token file the server starts and logs `telegram notifications off: no token file`. Nothing is sent
  and nothing is skipped: delivery goes on from the same place once the file exists and the server restarts.
  A token file that others can read, or that doesn't hold a token, stops the server at startup (exit 2), like
  the database password file.
- Events carry the project key as it was written. After a project is re-keyed, its older events are skipped;
  there is no key-history lookup.
- A person switched off (`enabled: false` through `PATCH /api/v1/people/{name}`) gets nothing; switched on
  again, they start from that moment.
- People, chat ids and the delivery log are in the database and its snapshots, not in `GET /api/v1/export`.
  The people routes need admin scope because a chat id is personal data.
