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

> **Where Lesto may run.** On one machine over loopback, on a private network such as Tailscale, or, as a service
> install with accounts behind a TLS proxy, on a public address for a small team
> ([deploy guide](deploy-public-server.md); what that rests on, and what was not checked, is in
> [SECURITY.md](../SECURITY.md#threat-model)). **Do not expose a checkout, `lesto serve` or a pipx install to the
> open internet.** Until you create a user, there is no built-in login in a checkout or a pipx install: in token-free mode,
> the default on loopback, whoever can reach the port is the admin. Create users before sharing the board
> (section 7), keep Lesto on `127.0.0.1`, and reach it from other devices only through Tailscale or a TLS proxy
> (see [Remote access](#7-remote-access)).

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
serve` only. For a system service on Linux, install the package into a virtual environment that root owns
([Server from pip](#server-from-pip)), or use the installer of a release zip
([below](#packaged-install-the-installer)).

**As a service from a checkout**, so it starts by itself and restarts if it dies. The commands in the rest of this
section (`bin/install-service`, `bin/restart`) are for a checkout. `lesto service` and `lesto setup` exist only in
the packaged `lesto`, not in a checkout's `bin/lesto`, and they accept two installs only: the one `install.sh`
makes, and on Linux a virtual environment that root made ([Server from pip](#server-from-pip)). From a `pipx`,
`uvx` or `pip install --user` install, `lesto service install` refuses and changes nothing; there, and on macOS,
clone the repository and run `bin/setup`, then `bin/install-service` in the clone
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

**Stopping takes a moment, and a second Ctrl-C does not hurry it.** On a stop (Ctrl-C, `bin/restart`, the service
manager) the server finishes its shutdown steps: the last snapshot or export, then the release of the mirror and
of the PostgreSQL lease. After the first stop request a further Ctrl-C or SIGTERM changes nothing (the
first shutdown step sets both to ignored), during those steps and while the process exits: the steps are never cut half way, however many signals arrive,
and the exit status of a finished stop is 0. If the server ever does not exit (a step hangs, for example on a disk that stopped answering), end it with
`kill -9 <pid>`; a service manager does the same by itself after its stop timeout. That is safe: every change an
API call had answered is on disk (section 5), a PostgreSQL lease ends with the connection, and the next start
checks the database as it does after a power cut. Only the shutdown snapshot is missing; the next start takes
one.

A packaged install (the zip, or pip in a venv of root's) has no `bin/restart`: there it is
`sudo lesto service restart`. The server's own "already running" messages name the command that fits the install
they run from.

`bin/restart` needs no port: it stops the process that holds this instance's lock (`<data>/lesto.lock`) and runs this
checkout's `server.py`, so a port from `config.env`, also one you just changed, works. It never stops another program
or another checkout's server. If none of this checkout's servers is running, it says so and exits 1.
`bin/remote-access` does not read `config.env`: on a port other than 7777 run `LESTO_PORT=7788 bin/remote-access`. In
the foreground, if you chose the port with `LESTO_PORT=7788 bin/start` rather than in `config.env`, start it that way
again.

### From a package to a service in a clone

A `pipx`, `uvx` or `pip install --user` install of `lesto` cannot install a service (`lesto service install`
refuses there; on Linux a venv made by root can, see [Server from pip](#server-from-pip)). For a service in your
own account, or on macOS, use a clone, in this order:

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

### Server from pip

**Run on Debian 12 and Ubuntu 24.04** (arm64, local virtual machines, real systemd), and covered by unit tests with
a pretended machine. Not run on x86_64, with SELinux enforcing, or on a real server with a real domain.

On Linux with systemd, the package from PyPI can be the server of a team: a system service under its own account,
the same as the release zip gives. The one condition is where it is installed: **a virtual environment that root
created and filled**, here `/opt/lesto-venv`.

```bash
sudo apt-get update && sudo apt-get install -y python3 python3-venv    # Debian, Ubuntu: python3-venv is its own package
sudo python3 -m venv /opt/lesto-venv
sudo /opt/lesto-venv/bin/pip install lesto                             # or 'lesto[postgres]'
sudo ln -s /opt/lesto-venv/bin/lesto /usr/local/bin/lesto              # so `sudo lesto` finds it
sudo lesto setup
sudo lesto service install
sudo lesto setup --first-admin
```

- **`sudo lesto setup`** checks the install (below), creates the account `lesto` and the directories `/etc/lesto`,
  `/var/lib/lesto` and `/var/log/lesto` when they are missing, then asks the same questions as on any install (the
  database, the port, the network, the public web address, the access) and writes `/etc/lesto/config.env`. **It
  writes `LESTO_AUTH=accounts` unless you answer otherwise**: the board shows only its login page from its first
  start ([Access](#access-a-service-install-requires-accounts)). If the link in `/usr/local/bin` is missing,
  type `sudo /opt/lesto-venv/bin/lesto setup`.
- **`sudo lesto service install`** checks again, writes `/etc/systemd/system/lesto.service`, enables and starts it.
  The first start creates the database. The unit is the zip's, except that it runs
  `/opt/lesto-venv/bin/python3 -I -m lesto serve`. It then asks systemd twice, 2 seconds apart, whether the
  service is up. If it is not, it prints `enabled; started, but NOT running` with where to look
  (`journalctl -u lesto.service` and `/var/log/lesto/server.log`) and exits 1. The unit stays installed and
  enabled: fix the cause, then `sudo lesto service restart`. It does not wait for the board to answer: a server
  that stops later than those 2 seconds (a port already in use, for one) still reads as started, so check with
  `sudo lesto service status` and the health address; on success the command prints a line saying so.
  Its last lines say who gets in when that is not "accounts": with no `/etc/lesto/config.env` (you skipped
  `sudo lesto setup`) that the service requires accounts and where its login page is, with the commands to run
  next; with a `config.env` that leaves the board open, a `WARNING` and how to close it. It exits 0 in both cases
  ([A service without its settings file](#a-service-without-its-settings-file-requires-accounts)).
- **`sudo lesto setup --first-admin`** asks for a name and the password twice and creates the first administrator,
  as the `lesto` account. Until then nobody can sign in. The `lesto` command and agents on the server need a token:
  `sudo lesto token create admin --scope admin --local` makes the first one (it needs no user).
- Afterwards `sudo lesto user ...`, `sudo lesto db ...`, `sudo lesto snapshot`, `sudo lesto restore` and
  `sudo lesto token ... --local` run as the `lesto` account by themselves, on the service's data. Such a command
  starts in `/` and takes none of root's `LESTO_*` settings with it: name files by their full path
  (`sudo lesto restore /var/lib/lesto/backups/...`). `lesto ls` and the other client commands find the service's
  port in `/etc/lesto/config.env`.
- **Do not export `LESTO_DATA_DIR=/var/lib/lesto` in a root shell.** Before the `lesto` account exists, a `lesto`
  command run that way creates the database as root, and the service cannot open it later. `lesto setup` and
  `lesto service install` look for this: when a file in `/var/lib/lesto` or `/var/log/lesto` does not belong to
  `lesto` they refuse and print the fix (`sudo chown -R lesto:lesto /var/lib/lesto /var/log/lesto`); they never
  change the owner of your files themselves.
- **Local users on the same machine.** A `lesto` installed with pipx by a user of the server machine, with no
  `LESTO_URL` set, now talks to the service's port from `/etc/lesto/config.env`, not to 7777. To reach a board of
  your own on that machine, set `LESTO_URL=http://127.0.0.1:7777` (or its port).

**Why a venv of root's, and what is refused.** `lesto setup` and `lesto service` run as root from that Python, and
the service runs it for as long as the machine is up. If another user could change a file in it, that user could
become root. So before root does anything, `lesto` refuses (exit 2, nothing changed, the message names the path
and the fix) unless the venv, the Python it links to, the Python it was made from and every directory above them
belong to root and are not writable by a group or by others; every file in the venv is the same; the venv does not
use the system's packages; and nothing on Python's search path fails the same test. It then checks that the `lesto`
account can run it: it must be able to read every file and enter every directory of the venv, start its Python
and import the server's packages. Run `pip` with `umask 022`. A root shell with `umask 077` (set, for example,
before writing a password file) makes a venv, or the packages of a later `pip install`, that nobody but root can
read; `lesto setup` and `lesto service install` then refuse, name up to five of the files, and print the fix:
`sudo chmod -R go+rX /opt/lesto-venv`. Only these two ask it: `lesto service restart`, `sudo lesto restore` and
the other commands are never stopped by an unreadable file. Bytecode folders (`__pycache__`) are not looked at;
Python reads the source when it cannot read them. That is why these are refused as a server:

- `pipx install lesto` and `pip install --user lesto`: the code is in your home directory, which you can write.
- `uvx` and `uv tool install`: the same.
- `sudo pip install lesto` into the system Python: not a virtual environment (Debian and Ubuntu block it anyway).

The check has limits:

- It runs inside the Python it checks. Whatever comes before its first line has already run as root: a
  `sitecustomize` on `PYTHONPATH` with `sudo -E`, a `/usr/local/bin/lesto` link that a user owns or changed, a root
  shell started from a user's venv. So it keeps you from making an unsafe install permanent; it does not protect
  you from a `lesto` that someone else wrote. Do not run with `sudo` a `lesto` you did not install with `sudo`.
  `lesto setup` and `lesto service install` print a warning when `/usr/local/bin/lesto` leads somewhere else than
  this venv.
- **Never run `sudo python3 -m lesto ...` (or any `sudo python`) from a directory that others can write.** With
  `-m`, Python puts the current directory first on its search path, so a `lesto/` folder that someone left there
  is imported as root in place of the installed one, before any check can run. Use `sudo lesto ...`: the command
  in `/usr/local/bin` starts from the venv's own `bin` directory, which root owns. The service is not affected
  (its unit runs `python3 -I -m lesto`, and `-I` leaves the current directory out).
- It does not read ACLs or extended attributes: a root-owned venv with an ACL that lets another account write
  passes.
- Of the Python the venv was made from, the directories are tested, not every file of its standard library. The
  distribution owns those; a Python built by pyenv or uv, owned by root but with writable files inside, passes.
- On Debian, `/usr/local` and the directories in it belong to `root:staff` with mode 2775. A venv, or a Python
  the venv was made from, under `/usr/local` is refused for that reason. Use `/opt/lesto-venv` and the
  distribution's `python3`.
- A client command run as root (`sudo lesto ls`) is not checked.
- `sudo pipx` with `PIPX_HOME` under `/opt` makes a root-owned venv that should pass; it is not tested.

**Upgrade.** Take a snapshot first when you want one besides the server's own pre-migrate snapshot (the installer
of the zip does this for you, pip does not): `sudo lesto service stop && sudo lesto snapshot`. Then:

```bash
umask 022                          # in a root shell: with umask 077 the service account cannot read what pip installs
sudo /opt/lesto-venv/bin/pip install -U lesto && sudo lesto service restart
sudo lesto service status          # "unit: matches this version", or the command that rewrites it
```

The same holds for anything you add to the venv later (`pip install 'lesto[postgres]'`). `lesto service restart`
does not look at this; `sudo lesto service install` does, and it is safe to run again after an upgrade (an
unchanged unit is not rewritten and the service is not restarted). A server that cannot read its PostgreSQL driver
says so in its log: the line about the PostgreSQL driver ends with the `PermissionError` and the
same command.

There is no rollback tree. To go back: `sudo /opt/lesto-venv/bin/pip install lesto==X.Y.Z`, then
`sudo lesto service restart`. That works only when the upgrade did not migrate the database; when it did, restore
the pre-migrate snapshot as in [section 8](#8-upgrading).

**Uninstall.** `sudo lesto service uninstall` stops and removes the unit and prints what it kept (the data, the
settings, the logs, the account and the program, each with its path), then
`sudo rm -rf /opt/lesto-venv /usr/local/bin/lesto` removes the program. Your tickets (`/var/lib/lesto`), settings
(`/etc/lesto`), logs and the `lesto` account stay. To remove those too:
`sudo rm -rf /var/lib/lesto /var/log/lesto /etc/lesto` and `sudo userdel lesto`.

**With the zip on the same machine.** One machine has one `lesto.service`. `lesto service install` from the venv
refuses to rewrite the unit of an install at `/opt/lesto`, and the zip's `lesto` refuses a venv's: run
`sudo lesto service uninstall` from the install that owns it first. The data in `/var/lib/lesto` is kept and the
other install uses it.

macOS and Windows are not supported this way; use a clone there.

### Access: a service install requires accounts

This holds for both service installs: the release zip and pip in root's venv (TKT-335).
`lesto setup` writes `LESTO_AUTH=accounts` into `config.env`, so from its first start the board shows only its
login page and the API answers `401` without a login or a token, whether or not a user exists yet. Nobody is the
token-free "local admin", so a reverse proxy or a tunnel that you put in front later cannot let a stranger in as
one. The wizard's last question is the way out:

```text
Open without a login on this machine only? Only choose this if nothing, no proxy or tunnel, forwards to this port (yes or no) [no]:
```

`yes` (or `y`, `local-only`) writes no `LESTO_AUTH` line: token-free mode on this machine while no user exists,
as on a checkout (section 7); a request that shows it came through a proxy is still answered `401`. `no` (or
`n`, `accounts`, or Enter) requires accounts; anything else is asked again. Unattended:
`LESTO_SETUP_ACCESS=accounts` or `local-only` (upper or lower case); another value, `yes` and `no` included, is
exit 2 and nothing is written. The question is
not asked with network `all` or a public web address, where Lesto requires accounts anyway, and `local-only`
with either is exit 2. With accounts, two things are needed before anyone can work:
`sudo lesto setup --first-admin` for the first person, and for the `lesto` command, scripts and agents on the
server a token: `sudo lesto token create admin --scope admin --local` (run with `sudo` it is written as the
service account; it needs no user; the secret is printed once: keep it as `LESTO_TOKEN`, or in a file of mode
600 that `LESTO_TOKEN_FILE` names, [Token files](#token-files-for-scripts-and-agents)). The wizard prints both
commands. With a `*.ts.net` public web address the question reads "Open without a login for the people on your
tailnet, with `tailscale serve`? Never with Tailscale Funnel or another proxy (yes or no)": `tailscale serve` is
the one proxy that answer is for, and Funnel makes the board public, so set `LESTO_AUTH=accounts` before you turn
Funnel on. **A `config.env` that exists already is never closed, and never left open, without your answer**: on a
later run, a file that requires accounts keeps the default `no`; a file that leaves the board open gets a warning
and the question without a default (Enter asks again; `yes` keeps it open, `no` closes it). An unattended run
without `LESTO_SETUP_ACCESS` keeps what the file says and warns on stderr when that is "open"; an explicit "open" answer
over a file that required accounts is also warned about on stderr. The wizard reads the file as the server does
(the first line of a key counts, `LESTO_` before the older `BATON_` and `TICKETING_` prefixes): when your answer
agrees with the file, its `LESTO_AUTH` lines stay exactly as written; when it does not, they are all replaced by
the one line `LESTO_AUTH=accounts`, or by none. A checkout (`bin/setup`, `bin/install-service`) and
`lesto serve` never run this wizard and are not changed.

### Packaged install (the installer)

No release zips are published yet: install from a checkout. This section describes the installer for when they are.

A release zip carries `install.sh`, `uninstall.sh` and the program. The packaged install runs as a **system
service** under its own account, not from a checkout, so `bin/install-service` and `bin/restart` do not apply to it.
Run the scripts with `bash`, as root, from the unpacked zip:

```bash
sudo bash install.sh [--unattended] [--answers-file FILE] [--reconfigure] [--yes] [--dry-run]
sudo lesto service status           # print | install | uninstall | start | stop | restart | status
sudo lesto setup                    # the configuration wizard (the installer runs it for you)
sudo lesto setup --first-admin      # the first administrator, once Lesto runs (the installer asks for it too)
```

- **`install.sh`** checks the machine, takes its own install lock, copies the program to `/opt/lesto`, creates the
  service account, runs `lesto setup`, installs the service and waits for `/api/v1/health`. The first install always
  runs the wizard; later runs keep your settings unless you add `--reconfigure`. `--unattended` asks nothing: the
  wizard reads `--answers-file` (a `KEY=VALUE` file, mode 600 if it holds a password) and `LESTO_SETUP_*` variables.
  `--dry-run` prints the plan and changes nothing; `--yes` skips the confirmation. Exit codes: 0 done (or nothing to
  do), 1 failed while acting (the message says what state the machine is in), 2 refused before anything changed.
- **The first admin token.** Programs on the machine (the `lesto` command, agents through `lesto mcp`) need a token
  as soon as the settings require accounts: `LESTO_AUTH=accounts` or `LESTO_REQUIRE_TOKEN=1` in
  `/etc/lesto/config.env`, or network `all`. In a run that runs the wizard (the first install, or `--reconfigure`),
  `install.sh` then makes the first one after the health check, with
  `lesto token create admin --scope admin --local`: a service token, which needs no user. It prints the token once
  on the terminal and stores it nowhere; with `--unattended` it writes it to `/etc/lesto/admin-token` (created mode
  0600 for root before the secret exists; the installer's token-file answer, in the environment or the answers
  file, names another file: see the files table in [reference.md](reference.md)) and prints the path, never the token, so an install log holds no secret. Give it to the programs as
  `LESTO_TOKEN` (`export LESTO_TOKEN="$(sudo cat /etc/lesto/admin-token)"`) or copy it into a file of the user who
  runs them and set `LESTO_TOKEN_FILE`; for agents, make a token of their own at scope `write` instead
  (`sudo lesto token create NAME --scope write --local`). No token is made when the board is open on this machine
  only (no such line in `config.env`), on an upgrade or a repair without `--reconfigure`, over an existing token
  file, or while the database already holds a live admin token: the installer then says so and prints the command.
  `install.sh` reads `config.env` as the server does: when a key is there twice, the first line counts, and a
  public `LESTO_PUBLIC_URL` alone (no `LESTO_AUTH` line) requires accounts too. A `LESTO_AUTH` set outside the file
  (a systemd drop-in) is not seen. If the service did not come up on the first install, a second `install.sh` is a
  repair and makes no token and asks for no administrator: once the service runs, use
  `sudo lesto token create admin --scope admin --local` and `sudo lesto setup --first-admin`.
  `uninstall.sh --purge` deletes `/etc/lesto`, and the token file with it; a token file you put elsewhere is yours
  to remove.
- **Linux only for now.** It needs systemd and a glibc 2.34 or newer system. On macOS `install.sh` is still a stub
  that exits 2 and changes nothing; the macOS installer is TKT-199.
- **The default port is the first free one from 7654 to 7777**, usually 7654, not 7777. The commands in the rest of
  this guide that show `127.0.0.1:7777` mean your `LESTO_PORT`.
- **`lesto setup`** writes `config.env` and, for PostgreSQL, the password file `db-password` (both in
  `/etc/lesto`). It exits 0 written, 1 an error while writing (the old config is intact), 2 refused, 3 the PostgreSQL connection test failed or you aborted; nothing is written on 2 or 3. Exit 2 also covers a running server on the chosen port or a held `lesto.lock`, so when you run it by hand, stop the service first (`sudo lesto service stop`).
- **`lesto setup --first-admin`** creates the first administrator of a new install. It asks for a user name (blank
  skips) and the password twice, without showing it, and does nothing when a user already exists. It is a step of
  its own because the wizard writes the settings before the database exists: run it once Lesto has started.
  `install.sh` runs it for you right after the health check, on a first install and with `--reconfigure`; with
  `--unattended` it asks nothing, creates nothing and prints the command when no user exists. For scripts:
  `printf '%s\n' "$PW" | sudo lesto setup --first-admin --admin NAME --password-stdin` (the password is the first
  line of standard input; it is never an argument, never in an answers file, never printed or logged). The account
  is written by the service account, not by root, so the database files keep their owner. On an install that
  answered "local only", remember what the first user changes: from then on the board asks for a login and the API
  for a login or a token. When no user exists it says what holds until then, from `config.env`: nothing but the
  login page (and the token command for agents), or a board that is open on this machine. Exit 0 created or
  nothing to do, 1 failed, 2 refused (not root, the database is not there yet, a name or password the rules
  refuse), 3 no more input.
- **`sudo lesto user ...` and `sudo -u lesto lesto user ...`** both work on a packaged install without any extra
  variable: the `lesto` command runs the `user` subcommands as the service account and points them at the
  service's data directory and `/etc/lesto/config.env` (as it already did for `db`, `restore`, `snapshot` and
  `token --local`).
- **`lesto service`** manages the system unit (`/etc/systemd/system/lesto.service`; on macOS the LaunchDaemon
  `com.lesto.server`). Run it with `sudo`. `install`, `start` and `restart` first check that `/opt/lesto/bin/lesto`
  and the service account exist, and refuse with exit 2 when they do not: nothing is written or started. From any
  install that is neither the zip's nor a venv of root's ([Server from pip](#server-from-pip)) it refuses as well;
  for a service there, `bin/setup`, then `bin/install-service` in a clone
  ([From a package to a service in a clone](#from-a-package-to-a-service-in-a-clone)). `status` also says whether
  the installed unit is the one this version writes.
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
| `device.key` | the key that signs the login's device cookies (32 random bytes, mode 600), made at the first login. Not in the database, the snapshots or the mirror, and not needed after a restore: without it, browsers lose only their pass through the login's slow lane and past a blocked address until they sign in again. Delete it to make every device cookie worthless |
| `corrupt-<ts>/`, `replaced/` | databases set aside by an auto-restore or by `bin/restore` |

With PostgreSQL the tickets live in your database server instead; see
[operations/postgres.md](operations/postgres.md). The data directory still holds `config.env` and the logs.

**Who can read it (TKT-329).** The database and its snapshots hold password hashes, session hashes and token
hashes, so everything Lesto creates is private to the account that runs it, whatever umask it was started with:
the data directory and the folders in it `0700`, `lesto.db` (with `-wal` and `-shm`), snapshots, exports,
`state.json`, the lock file and the mirror's copies `0600`. The server sets umask `077` for itself before it
creates anything, and so do `lesto snapshot`, `lesto restore`, `lesto db` and `lesto user|token ... --local`.
`server.log` is the one exception: `0640` (section 3). To let a group read new files, put `LESTO_UMASK=027` (an
octal umask) in `config.env` or the environment; the installer's service already runs with `UMask=0077` and
keeps its `0750` data directory.

**Lesto never changes the mode of a folder or file that already exists**: they are yours. An install from before
this change keeps its `0755` data directory and its `0644` database and old snapshots (SQLite gives `-wal` and
`-shm` the mode of the database they belong to); only files created from now on are private. When the data
directory lets other users in, the server says so once in `server.log` at each start, with the command, and the
board shows a banner; `GET /api/v1/health` lists `data_dir_open` in `warning_codes`. Close it yourself, once, and
the warning goes without a restart:

```bash
chmod 700 <data>                       # nobody but you gets in, whatever the files inside say
chmod 600 <data>/lesto.db <data>/backups/*.db    # optional once the folder is closed
```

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
itself (the installer sets it to `/etc/lesto/config.env`). A file named this way that does not exist makes the
server [require accounts](#a-service-without-its-settings-file-requires-accounts). The full list is in [reference.md, Settings](reference.md#settings)
and [Choosing the database](reference.md#choosing-the-database-tkt-120-adr-0010-1). The ones operators set most:

| Key | Default | What |
|---|---|---|
| `LESTO_PORT` | `7777` | the port (the installer chooses the first free one from 7654) |
| `LESTO_HOST` | `127.0.0.1` | the bind address; anything off-loopback also needs `LESTO_ALLOW_REMOTE=1` and always requires tokens |
| `LESTO_ALLOWED_HOSTS` | `*.ts.net`; nothing with a public `LESTO_PUBLIC_URL` | Host names the server answers to, besides localhost and the host of `LESTO_PUBLIC_URL` (section 7) |
| `LESTO_PUBLIC_URL` | unset | the address people open (`https://...`). A public one (not loopback, not `*.ts.net`) makes a login or a token required from the first start (section 7) |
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

A server from pip ([Server from pip](#server-from-pip)) is restored the same way: `sudo lesto service stop`,
`sudo lesto restore`, `sudo lesto service start`. With `pipx` or `uvx` and no service, stop whatever runs
`lesto serve` (Ctrl-C, or your own unit) instead of step 2.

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

- **Wrong passwords block the address they come from, not the username** (TKT-294). Five wrong passwords for a
  name from one address make that address wait before it may try that name again (30 seconds, doubling, at most
  15 minutes); twenty from one address, whatever the names, make the address wait. Someone else's failures at
  another address never lock a person out for minutes. People who share an address (an office, a VPN exit, a
  carrier NAT) share its limit of twenty: a browser that has signed in as the user before is let past that block
  (TKT-325) and its own mistypes do not count towards it, but a new device behind a blocked shared address waits.
  The counters are in memory only, so a restart clears them.
- **Lock-out recovery.** What a person sees is "Too many sign-in attempts. Try again in N s."
  - *N is 30 or more:* the wrong passwords came from their own address (their own typing, or someone on the same
    network or behind the same proxy). They wait, or sign in from another network, or from a browser they have
    used before, which is stopped only by five wrong passwords for their own name from that address.
    `server.log` has a `login burst: 20 failed logins from <address> ...` line when it is the whole address. For
    an office or a VPN exit that many people share, put its address in `LESTO_LOGIN_ALLOW` in `config.env` and
    restart: it is then never blocked as an address (five wrong passwords for one name from it still make that
    name wait there). If every user shares one address without meaning to, check that the proxy sends
    `X-Forwarded-For` and is in `LESTO_TRUSTED_PROXIES`; otherwise all logins count as the proxy's.
  - *N is 10 or less, again and again:* someone is guessing at that username from several addresses (more than 10
    wrong passwords a minute), and this browser has never signed in as that user. `server.log` has a
    `login burst: more than 10 failed logins for user '...'` line. The person gets in at once from a browser they
    have used before (it holds the device cookie). Or add the address they come from to `LESTO_LOGIN_ALLOW` in
    `config.env` (their office or VPN exit, as addresses or CIDR networks) and restart Lesto. Sessions that are
    already open and API tokens are not affected. While the guessing goes on, a new device is refused almost
    every time; 10 seconds after the last wrong guess, nobody waits.
  - *A forgotten password* is not a lock-out: an admin resets it, or `lesto user passwd NAME --local`.
  - Restarting Lesto clears all counters. It is rarely needed, and the guessing starts them again.
- **Account changes and attacks are in the change feed, for admins (TKT-248).** Every user created, role change,
  disable or enable, password reset or change, token created or revoked and sign-out everywhere writes an
  `account.*` event with who did it, also when it was done at the terminal (`--local`; the actor is then `local`).
  When failed logins reach a limit of the throttle, one `account.login_burst` is written: at most one per username
  or address in 15 minutes and 20 an hour in all, so guessing can't fill the database; if the database is busy at
  that moment the event is dropped and only `server.log` has the failed logins. Read them with an admin token:
  `curl -H "Authorization: Bearer $LESTO_TOKEN" "$LESTO_URL/api/v1/events?type=account.login_burst&order=desc"`.
  Viewers, members and their tokens never get these events, and the Telegram notifier does not send them.
  **A login burst stores the client's IP address** (and, for a name no account has, its first two characters
  only): on a server with a public address that is personal data. It is kept as long as the feed is, which is
  forever in this version, in the database and in every snapshot; say so in your own privacy notice if you need
  one. No event holds a password, a hash, a token secret or a session id.
- **A member's or viewer's own token always expires, within a year (TKT-318).** Only an admin can create a token
  of their own that never expires; a member or viewer picks 30 days, 90 days or one year in **My tokens**, and
  `POST /api/v1/me/tokens` refuses theirs without `expires_at` or with one more than 366 days ahead. Three kinds of
  token are outside that rule, and are yours to watch: a token a member created themselves before the upgrade to
  this version, the token of someone who was an admin when they created it, and a token you created for a user
  (`lesto token create NAME --scope write --user USERNAME`, or `POST /api/v1/tokens` with `user`), which may have
  any expiry or none. They keep working. To find them, open **All tokens** in the account menu: each token has its
  user's name and "Never expires" (`lesto token list` prints `expires never` too, but not whose token it is;
  `GET /api/v1/tokens?user=NAME` lists one user's). Revoke one there, or with `lesto token revoke ID`, and let its
  user create a new one. Service tokens never expire unless you pass `--expires`.
- **Old revoked tokens leave the token lists; the events keep the record (TKT-326).** Each time a user creates a
  token of their own, that user's revoked and expired tokens beyond the 20 most recent are deleted, so nobody can
  fill the database by creating and revoking tokens. **All tokens**, `GET /api/v1/tokens` and `lesto token list`
  therefore show a user's live tokens and their recent dead ones, not every token the user ever had. To audit who
  held what and when, read the feed with an admin token:
  `curl -H "Authorization: Bearer $LESTO_TOKEN" "$LESTO_URL/api/v1/events?type=account.token_created,account.token_revoked"`.
  Each event has the token's id, name, scope, user and expiry, who did it and when; it is kept as long as the feed
  is. What goes with the row is the time of last use. Two cases have no `account.token_revoked`: a token that
  expired (the expiry time is in its `account.token_created`) and tokens revoked by a password reset (the
  `account.password_reset` event has their number, not their ids). Service tokens, and the tokens of a user who
  never creates one themselves, are never deleted. The events are not pruned: a signed-in user can add them only
  as fast as the write rate limit allows (`LESTO_RATE_WRITE`).
- **A password reset ends the user's sessions; it revokes their tokens only when asked.** After a suspected
  compromise, reset with the tokens: `lesto user passwd NAME --local --revoke-tokens` at the server, or
  `revoke_tokens: true` next to `password` in `PATCH /api/v1/users/NAME`. Password, sessions and tokens change in
  one step, or none of them does. Disabling the user also stops sessions and tokens at once. Service tokens
  (tokens without a user) are never touched by a reset: revoke those with `lesto token revoke ID`.
- **Never serve accounts over plain HTTP on a network.** Lesto does not do TLS itself. With a `LESTO_HOST` that is
  not loopback and no `https://` `LESTO_PUBLIC_URL`, the server starts but logs a `WARNING` block at every start:
  passwords, session cookies and tokens would cross the network unencrypted. Keep `LESTO_HOST=127.0.0.1` behind
  Tailscale Serve or a TLS proxy (section 7).
- **Set `LESTO_PUBLIC_URL` to the `https://` address** when the board is served over TLS. Browsers are then also
  told to use https only for this host (`Strict-Transport-Security`). Only then is the session
  cookie `Secure` and bound to this host (`__Host-`); without it, another site on a sibling host name could plant
  a session cookie in a browser.
  The server says so while it is the case: a `WARNING` at every start, a red banner on the board, and
  `insecure_public_url` in health's `warning_codes`.
- **Many logins at once.** At most `LESTO_HASH_CONCURRENCY` (2) passwords are checked at a time, because each check
  takes about 128 MB. A login that finds every slot busy waits up to 2 seconds, then gets `503` with
  `Retry-After: 1`; the login page can simply be submitted again. `server.log` has
  `a request that needs a password hash was shed with 503` for the first one and a count a minute after that. If
  you see it with real users only, raise `LESTO_HASH_CONCURRENCY` (and check the memory); if you see it with
  `login burst` lines, someone is guessing passwords, and the throttle above is already slowing them.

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
reverse proxy in front of it adds encryption. Lesto's own accounts, or the network, decide who gets in. A checkout,
`lesto serve` or a pipx install never goes on a public address; a service install with accounts can, as the deploy
guide below describes.

### A service without its settings file requires accounts

The service unit (and the macOS service file) names its settings file: `LESTO_CONFIG_FILE=/etc/lesto/config.env`.
When the server is started with that variable and **the file is not there**, it runs as if `LESTO_AUTH=accounts`
were set: the board shows only its login page and the API answers `401`, with or without users, on the machine
itself and through any proxy. This is the case of `sudo lesto service install` without `sudo lesto setup` on the
pip route, and of a `config.env` that was deleted. The server still starts, on its default port 7777 (the port
you chose was in the file), and says so at every start in `server.log` and the journal:

```text
WARNING: no settings file at /etc/lesto/config.env: accounts are required until `sudo lesto setup` has written one
```

`lesto service status` repeats the line and shows port 7777, and health lists `settings_file_missing` in `warning_codes`. To get a
working board: `sudo lesto service stop` (the wizard does not run beside a running server), `sudo lesto setup`
(the port, the database, the access), `sudo lesto service start`, then `sudo lesto setup --first-admin`; programs
on the machine need `sudo lesto token create admin --scope admin --local`.

What this rule does not touch:

- **A `config.env` that exists**, whatever it says. A service install from before accounts became the default has
  a file without a `LESTO_AUTH` line and stays as open as it was
  ([Upgrading](#8-upgrading)); `lesto service install` from a venv prints a `WARNING` about it.
- **A checkout, `lesto serve`, pipx**: nothing sets `LESTO_CONFIG_FILE` there, and `<data>/config.env` is optional
  as before. If you set `LESTO_CONFIG_FILE` yourself (in a unit or a plist of your own) and the file is missing,
  the rule applies to you too: create the file, even empty, or remove the variable.
- **`LESTO_AUTH=none` in the service's environment** (a systemd drop-in, not `config.env`): it is your explicit
  choice and it stays, missing file or not.

### First: create the users

A service install (the release zip, or pip in root's venv) requires accounts from its first start: `lesto setup`
writes `LESTO_AUTH=accounts` unless you chose "local only"
([Access](#access-a-service-install-requires-accounts)). The rest of this paragraph is about a checkout,
`lesto serve`, and a service install set to "local only".

While no user exists, every program on the machine and everyone who reaches the board through `tailscale serve` is
the admin. Through any other reverse proxy the board answers `401` until `LESTO_PUBLIC_URL` is set and the first
admin exists (below, "A reverse proxy with TLS").
Create the first admin from the terminal (the server running), then the others. On a packaged install,
`sudo lesto setup --first-admin` asks for the name and the password, and the installer runs it for you
([Packaged install](#packaged-install-the-installer)):

```bash
bin/lesto user add alice --admin --local                      # installed package: lesto user add ...
bin/lesto user add bob --role member --must-change --local    # viewer, member (default) or admin
bin/lesto user passwd alice --local                           # a locked-out admin's way back in
bin/lesto user disable bob --local                            # users are disabled, never deleted
```

Once an admin is signed in, the rest can be done in the board: the account menu (your initials) has **Users**
(add, role, disable, reset a password, sign out everywhere) and **All tokens** for admins, and **My tokens** for
everyone. The terminal commands stay the way back in when no admin can sign in.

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
A `*.ts.net` address does not by itself require a login (unlike a public address, below), because only your
tailnet reaches it. That is not true of **Tailscale Funnel**, which publishes the same name to the internet: with
Funnel, set `LESTO_AUTH=accounts` before you turn it on. (Funnel marks its requests with a
`Tailscale-Funnel-Request` header, and a board without users answers those `401`, but make the accounts first:
a board that only says no is of no use to the people you publish it for.)

**What Serve sends, and why the board keeps working without users.** `tailscale serve` connects from 127.0.0.1 over
HTTP/1.1, keeps the `Host` you typed (`<host>.<tailnet>.ts.net`) and adds `X-Forwarded-For`, `X-Forwarded-Host`,
`X-Forwarded-Proto` and, for a person's device, `Tailscale-User-Login`, `-Name` and `-Profile-Pic`. A board without
users refuses requests that carry such proxy headers, **except** when the `Host` is the tailnet name: the host of
`LESTO_PUBLIC_URL` when you set it to your `*.ts.net` address (then only that name), else any `*.ts.net` name. So
through Serve everything works as before; if the board answers `401` "this request came through a proxy" on the
tailnet name, `LESTO_PUBLIC_URL` names a different `*.ts.net` host than the one you opened.

### Token files for scripts and agents

Once a user exists (or `LESTO_REQUIRE_TOKEN=1`), every client on the machine needs one: the `lesto` CLI in scripts and agent
shells, and the MCP server behind Claude. Keep each token in a file only you can read, not in a shell profile or in
`~/.claude.json`, and point the clients at the file with `LESTO_TOKEN_FILE`
([reference.md, Token files](reference.md#token-files-tkt-264)). One token per machine or role, not per agent: the
token's name is the principal, and `actor` still names the agent. Agents that write through a **service token**
(one that belongs to no user, such as a shared `agents` token) show under the name they give, with their faces,
as on a board without accounts; the board adds a small ring after the name whose tooltip names the token. If such
an agent gives the name of a user or of another service token, the board shows `agents via alice` instead. An agent that
runs on a **person's own token** always shows as `bob via claude`, and what bob did in the browser as plain
`bob`: the name after "via" is whatever the client sent, a label, not proof of who acted.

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

Use one for your own domain or a LAN without Tailscale. Leave `LESTO_HOST` on `127.0.0.1` and tell Lesto its
public address (`lesto setup` asks for it on a packaged install); without it Lesto answers 403 to that name:

```bash
printf 'LESTO_PUBLIC_URL=https://board.example.com\n' >> <data>/config.env      # then restart, see Restarting
bin/lesto user add alice --admin --local
```

That one line does three things. The name is answered (no `LESTO_ALLOWED_HOSTS` needed; the `*.ts.net` default is
dropped unless you set `LESTO_ALLOWED_HOSTS` yourself). The session cookie is `Secure`. And **the board is closed
from the first start**: with a public address (any host that is not loopback and not `*.ts.net`) every request
needs a login or a token even before the first user exists, and the login page says that the first account is
made at the terminal. There is no web page that creates the first admin. `LESTO_AUTH=none` together with a public
address stops the server at startup. The log's `access:` line shows what the server made of the settings:

```text
access: public URL https://board.example.com (https, public); bind 127.0.0.1:7777; auth accounts (a login or a token); allowed hosts ...; trusted proxies 127.0.0.0/8, ::1/128
```

For a server on the internet with its own domain, follow the step-by-step
[Deploy Lesto on a server with your own domain](deploy-public-server.md) (followed in local virtual machines, not yet
run on a real server) instead of the snippets below. **Do not put `basic_auth` in front of Lesto if agents reach it through the proxy:**
the proxy's login sends `Authorization: Basic`, Lesto accepts only `Bearer` there, so API tokens stop working.
Lesto's own login and tokens are enough.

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
- **Set `LESTO_PUBLIC_URL` before the proxy goes live.** With a public address Lesto requires a login from the
  first start; `LESTO_AUTH=accounts` does the same without one. Without it (or with a `*.ts.net` or loopback
  address) and while no user exists, the board is in token-free mode, which is meant for this machine. It then
  answers `401` "this request came through a proxy" to what the proxy sends, when it can see the proxy: a
  forwarding header (`X-Forwarded-For`, `-Host`, `-Proto`, `-Port`, `-Server`, `Forwarded`, `X-Real-IP`, `Via`,
  `CF-Connecting-IP`, `True-Client-IP`) or an HTTP/1.0 request line (nginx's plain `proxy_pass`). The log says so
  once an hour and health warns (`proxied_requests_refused`). **Don't rely on it:** a proxy that adds none of
  those headers, speaks HTTP/1.1 and rewrites `Host` to `127.0.0.1` looks like a program on this machine, and
  then everyone it lets in is the admin. The setting is the defence. A service install has it from the wizard
  (`LESTO_AUTH=accounts`, [Access](#access-a-service-install-requires-accounts)); on a checkout, and on a service
  install that answered "local only" or was set up before that default existed, you set it.
- The server warns at startup and in the board's banner when the public address is `http://`, when it listens on
  the network without `LESTO_PUBLIC_URL`, and when `LESTO_TRUSTED_PROXIES` names a network wider than a /24.
  For monitoring, `GET /api/v1/health` (with a token) lists a code for each in `warning_codes`:
  `insecure_public_url` for the first two, `broad_trusted_proxies` for the third. (A fourth code,
  `data_dir_open`, is about the data directory's mode: section 2; a fifth, `settings_file_missing`, is
  [a service without its settings file](#a-service-without-its-settings-file-requires-accounts).)
- Lesto never reads `X-Forwarded-Proto`: only `LESTO_PUBLIC_URL=https://...` tells it that people use https. If the
  proxy rewrites the `Host` header or listens on an unusual port, that setting is also what lets an older browser
  (one that sends no `Sec-Fetch-Site`) sign in: its `Origin` must equal the public address, scheme and port
  included.
- Never serve the board over plain HTTP on a network, not even "just on the LAN".
- Don't set `LESTO_HOST=0.0.0.0` to skip the proxy. Off-loopback, Lesto requires a login or a token and refuses to
  start without `LESTO_ALLOW_REMOTE=1`, but nothing encrypts the connection.
- Don't put a checkout, `lesto serve` or a pipx install on a public address; restrict their proxy to your network or
  VPN. A service install with accounts on a public address follows the deploy guide.

## 8. Upgrading

**Before any upgrade:** read the version's **Upgrading** section in [CHANGELOG.md](../CHANGELOG.md), and take a
snapshot (`bin/lesto backup`; with user accounts it needs an admin token in `LESTO_TOKEN` or `LESTO_TOKEN_FILE`, see
[reference.md, API tokens](reference.md#api-tokens-tkt-84). Without one, the server also snapshots at shutdown and
before every schema migration).

**A public address without users (TKT-296).** If `LESTO_PUBLIC_URL` names a public address (not loopback, not
`*.ts.net`) and the instance has no user account yet, the first start after the upgrade requires a login or a
token: create the admin with `lesto user add NAME --admin --local`. `LESTO_AUTH=none` beside such an address stops
the server; remove that line. Tailscale (`*.ts.net`) and loopback addresses behave as before.

**A service install set up before accounts became the default (TKT-335).** The upgrade does not touch
`/etc/lesto/config.env` and does not run the wizard, so the board runs as it did. If the file has no
`LESTO_AUTH=accounts` line and the board has no user, it is still open without a login to everything that reaches
its port on the machine, a reverse proxy or a tunnel included. To close it, set `LESTO_AUTH=accounts`
in `/etc/lesto/config.env` and restart. **Look for a `LESTO_AUTH` line first**: the server takes the first line of
a key, so a line appended after `LESTO_AUTH=none` does nothing. Change the line that is there, or add one when
there is none:

```bash
grep -n '_AUTH=' /etc/lesto/config.env                      # a line shown here: edit it to LESTO_AUTH=accounts
echo 'LESTO_AUTH=accounts' | sudo tee -a /etc/lesto/config.env   # only when grep showed nothing
sudo lesto service restart
sudo lesto setup --first-admin                              # the first person who can sign in
sudo lesto token create admin --scope admin --local         # for the lesto command and agents on the server
```

(Or stop the service and run `sudo lesto setup`: Enter keeps every other answer, and `no` to the last question
writes the line. An unattended run takes `LESTO_SETUP_ACCESS=accounts` together with the answers you installed
with; it is not a way to change one setting, because an answer you leave out goes back to its default.) A board
that already has a user is closed already and needs nothing. Before you close a board that agents use without a
token, make their token first, or they stop with `401`. `install.sh --reconfigure` without the answer keeps the
file's access and says so on stderr.

**A board without users behind a proxy that is not `tailscale serve` (TKT-328).** It was open to everyone the
proxy let in; after the upgrade it answers `401` "this request came through a proxy" (reference.md, Token-free
mode, has the exact rule). Set `LESTO_PUBLIC_URL` to the address people open, restart, and create the first admin
with `lesto user add NAME --admin --local`. Boards behind `tailscale serve`, and programs on the machine itself
(the CLI, the MCP server, curl, the browser at `http://127.0.0.1:<port>`), are not affected. A local script that
speaks HTTP/1.0 or sends `X-Forwarded-*` or `Via` itself is: see the same section.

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

**A server from pip** ([Server from pip](#server-from-pip)):
`sudo /opt/lesto-venv/bin/pip install -U lesto && sudo lesto service restart`. No snapshot is taken for you before
it and there is no rollback tree; the server's pre-migrate snapshot still runs at the start.

**A package without a service:** `pipx upgrade lesto` (or `pipx install --force /path/to/lesto`), then restart
whatever runs `lesto serve`. With `uvx`, `uvx lesto@X.Y.Z serve` picks the version.

**Schema migrations** run at startup, automatically:
1. A pre-flight: free disk at least 3× the database.
2. A **pre-migrate snapshot**, `<data>/backups/lesto-premigrate-<from>-<ts>.db`.
3. One transaction per revision.

A failed revision rolls back and the server exits for the service to retry. Details:
[reference.md, Schema migrations](reference.md#schema-migrations-alembic-tkt-68).

**Rolling back an upgrade that migrated the database:** the old version can't serve the newer schema. It answers
503 with `schema: "newer"` and never downgrades. To go back:

1. Reinstall the old version: `git checkout vX.Y.Z && bin/setup`, or `pipx install lesto==X.Y.Z`, or on a server
   from pip `sudo /opt/lesto-venv/bin/pip install lesto==X.Y.Z`.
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
