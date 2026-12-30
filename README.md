# Lesto

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/LosBandolero/lesto-agentic-board/main/static/logo.svg">
  <img src="https://raw.githubusercontent.com/LosBandolero/lesto-agentic-board/main/design/lesto-logo/pocket/mark.svg" width="72" alt="Lesto logo">
</picture>

[![M8ven Verified](https://m8ven.ai/badge/mcp/losbandolero-lesto-agentic-board-dxv87a?variant=verified&v=e488acd3d94a3e68ea9488c2049cc0df)](https://m8ven.ai/mcp/losbandolero-lesto-agentic-board-dxv87a?s=readme)

**A task board for your AI agent team.** Lesto (Italian for "quick, nimble") is a small, local, Jira-like tracker
that you and your AI coding agents share. Agents read the board, pick up tickets, move them and comment through an
MCP server; you watch and steer from a web board. It runs on your own machine, keeps its data in one SQLite file,
and is built to survive power cuts.

![The Lesto board: a demo project with tickets in Backlog, In Progress, In Review, In Test, Done and Released, each
card showing the agent working on it][docs/images/board.png]

```bash
git clone https://github.com/LosBandolero/lesto-agentic-board.git lesto && cd lesto && bin/setup && bin/start     # then open http://127.0.0.1:7777
```

Or without a clone, from [PyPI](https://pypi.org/project/lesto/): `pipx install lesto && lesto serve`, or
`uvx lesto serve`, or with neither pipx nor uv
`python3 -m venv ~/lesto-venv && ~/lesto-venv/bin/pip install lesto && ~/lesto-venv/bin/lesto serve`
([below](#or-as-a-package)). The package runs in the foreground; a service that starts by itself needs the clone
or the release zip.

## Quickstart (macOS or Linux, about 10 minutes)

You need **Python 3.10 or newer** and **git**. Check with `python3 --version`. macOS's built-in `python3` (3.9)
is too old: `brew install python` first. Apple's `/usr/bin/python3` can still come first on your `PATH` afterwards,
so check `python3 --version` again; if it still says 3.9, point step 1 at Homebrew's Python with
`bin/setup --python /opt/homebrew/bin/python3` (`/usr/local/bin/python3` on an Intel Mac). On Debian or Ubuntu,
also `sudo apt update && sudo apt install python3-venv`.

**1. Install.** Clone the repository and build its Python environment (`.venv`, from hash-pinned lock files; it
needs the network this once):

```bash
git clone https://github.com/LosBandolero/lesto-agentic-board.git lesto
cd lesto
bin/setup                  # or: bin/setup --python /opt/homebrew/bin/python3
```

`bin/setup` may print lines such as `Ignoring greenlet: markers ... don't match your environment`, and the first
start logs a dozen database migration lines. Both are normal.

**2. Serve.** Start the server in the foreground. It listens on `127.0.0.1:7777` only, and keeps its data in
`data/` inside the checkout:

```bash
bin/start
```

Leave it running and use a second terminal for the next steps. To check it from there:
`curl -s http://127.0.0.1:7777/api/v1/health` answers `"ok": true` (no `curl`? open that address in a browser).

**If port 7777 is taken** (by another program or another Lesto), `bin/start` logs `cannot listen on
127.0.0.1:7777 ... Exiting in 60s.` and waits a minute before it exits. Press Ctrl-C and pick another port:

```bash
LESTO_PORT=7788 bin/start
```

The CLI and the MCP server don't learn that port from the server: they talk to `LESTO_URL`, which defaults to
`http://127.0.0.1:7777`. So in every other terminal you use, run `export LESTO_URL=http://127.0.0.1:7788` before
the steps below, open the board at `http://127.0.0.1:7788/`, and give the MCP server the same `LESTO_URL` in
step 4. To keep the port for good, put `LESTO_PORT=7788` in `data/config.env`
([Running it for real](#running-it-for-real)).

**3. Open the board** at **http://127.0.0.1:7777/**. It is empty until you make a project (next steps, or the **+**
in the sidebar).

**4. Connect an agent.** Register Lesto's MCP server with your agent once. For Claude Code, at user scope, so every
project on this machine sees it. Run this in the checkout (`$PWD` puts its full path into the registration):

```bash
claude mcp add --scope user lesto -e LESTO_ACTOR=claude -- python3 "$PWD/mcp_server.py"
```

On another port than 7777, give it the server's address too:

```bash
claude mcp add --scope user lesto -e LESTO_ACTOR=claude -e LESTO_URL=http://127.0.0.1:7788 -- python3 "$PWD/mcp_server.py"
```

What comes after the `--` depends on how Lesto is installed:

| You run Lesto from | After the `--` | Whole command |
|---|---|---|
| a clone of the repository (this quickstart) | `python3` and the full path of the clone's `mcp_server.py` | `claude mcp add --scope user lesto -e LESTO_ACTOR=claude -- python3 "$PWD/mcp_server.py"` |
| a package ([pipx, pip](#or-as-a-package)) or the release installer | `lesto mcp` | `claude mcp add --scope user lesto -e LESTO_ACTOR=claude -- lesto mcp` |

A clone has no `lesto` command, so `-- lesto mcp` does not work there: `claude mcp list` then shows
`Failed to connect` for `lesto`. Remove it with `claude mcp remove --scope user lesto` and register the first line.
The board shows the line for its own install under **Help › Connect an agent**.

To check it, run `claude mcp list` in a folder where you have already used Claude Code: it shows
`lesto: ... ✔ Connected`. In any other folder it shows ``Not checked (folder not trusted; run `claude` here)``. The
registration is fine either way: start `claude` in that folder once and accept the trust prompt, or type `/mcp`
inside a session. Claude Desktop, Cursor, VS Code and other MCP clients: [docs/mcp.md].

**5. Make your first project and ticket.** Use the CLI that comes with the checkout (or ask your agent: "create a
Lesto project DEMO and a ticket in it"). On another port than 7777, run `export LESTO_URL=http://127.0.0.1:7788`
in this terminal first:

```bash
bin/lesto project-add DEMO "Demo project"
bin/lesto add DEMO "Write the README" --type task --priority high     # created DEMO-1
bin/lesto mv DEMO-1 in_progress -m "starting"
bin/lesto board DEMO
```

The ticket appears on the board within a few seconds. To have your agents track their own work, paste the block
from `bin/lesto snippet DEMO` into the `CLAUDE.md` (or agent instructions) of the project they work in. It tells them
the workflow, to comment on every move, and to pass `actor` so the board shows who did what. For the default
workflow it reads:

<!-- lesto snippet DEMO: generated by `lesto snippet`; tests/test_clients.py checks this copy -->
```md
## Status tracking
This project is tracked in Lesto (MCP server `lesto`, project key `DEMO`). Its workflow (Default) is `backlog` → `in_progress` → `in_review` → `in_test` → `done` → `released`.

- New work goes to `backlog`. File bugs with `create_ticket`, `type: "bug"`, the steps to reproduce and what you expected in the description.
- When you start a ticket, move it to `in_progress`, then `in_review` and `in_test` as it moves on.
- When the work is accepted, move it to `done`.
- When the work is live, release `done` with the `release` tool (name it, e.g. `v0.2`) instead of moving tickets to `released` one by one.
- Add a short comment on every move (`move_ticket` with `comment`).
- Pass `actor` with your agent name (e.g. `actor: "backend-developer"`) on every create, move, update, comment and release, so the board credits you.
- To react to the team's moves, call `watch_events` once without `after` and keep its `next_cursor`; on each later call pass it as `after`, keep the new `next_cursor`, and repeat while `has_more` is true. If it reports `cursor_expired`, start again without `after`.
```

Next: keep it running as a service ([Running it for real](#running-it-for-real)).

### Add logins (for a team)

Out of the box there is no login: on this machine, whoever reaches the port is the admin. Before anyone else uses
the board, create the first user from the terminal, in the checkout (with the server running):

```bash
bin/lesto user add alice --admin --local       # asks for a password of at least 12 characters
bin/lesto user add bob --role member --must-change --local    # viewer, member or admin; a one-time password
```

From the first user on, the board asks for a login, and the CLI and the MCP server need an API token:

```bash
mkdir -p -m 700 ~/.config/lesto
(umask 077; bin/lesto token create agents --scope write --local > ~/.config/lesto/agents-token)
export LESTO_TOKEN_FILE=~/.config/lesto/agents-token       # for the CLI
claude mcp remove --scope user lesto                       # register the MCP server again, with the token file
# on a port other than 7777, add to the next command:  -e LESTO_URL=http://127.0.0.1:7788
claude mcp add --scope user lesto -e LESTO_ACTOR=claude -e LESTO_TOKEN_FILE="$HOME/.config/lesto/agents-token" \
  -- python3 "$PWD/mcp_server.py"
```

Roles, passwords and sessions: [docs/reference.md][docs/reference.md#user-accounts-and-login-tkt-243]. Users are
managed from the terminal or the REST API; the board has no user administration screen yet.

### Or as a package

The same code is the `lesto` package on [PyPI](https://pypi.org/project/lesto/) (since 0.6.6), with one command
for everything. It needs Python 3.10 or newer and no clone. Install it with [pipx](https://pipx.pypa.io/)
(`brew install pipx` or `sudo apt install pipx`):

```bash
pipx install lesto                # from PyPI; with the PostgreSQL driver: pipx install 'lesto[postgres]'
pipx ensurepath                   # once, if `lesto` is then "command not found"; open a new terminal
lesto serve                       # the server, foreground, 127.0.0.1:7777 (--host, --port, --data-dir)
lesto mcp                         # the MCP server: claude mcp add --scope user lesto -e LESTO_ACTOR=claude -- lesto mcp
lesto project-add DEMO "Demo project"   # and every other CLI command
```

Or run it without installing, with [uv](https://docs.astral.sh/uv/): `uvx lesto serve` (`uvx lesto@0.6.6 serve`
picks a version).

Or with neither pipx nor uv, in a virtual environment of the Python you already have. Nothing is installed
outside the `~/lesto-venv` folder:

```bash
python3 -m venv ~/lesto-venv                # needs Python 3.10 or newer: check with python3 --version
~/lesto-venv/bin/pip install lesto          # with the PostgreSQL driver: ~/lesto-venv/bin/pip install 'lesto[postgres]'
~/lesto-venv/bin/lesto serve                # the server, as above; every command is ~/lesto-venv/bin/lesto ...
```

On Debian or Ubuntu the first line needs the `venv` module, which is a separate package there:
`sudo apt install python3-venv`. macOS's built-in `python3` (3.9) is too old for the second line; use a newer
Python if you have one (`python3.13 -m venv ~/lesto-venv`). The MCP line for this install is
`claude mcp add --scope user lesto -e LESTO_ACTOR=claude -- ~/lesto-venv/bin/lesto mcp`. To upgrade:
`~/lesto-venv/bin/pip install --upgrade lesto`; to remove it, delete the folder (your data is not in it).

To install your clone's code instead of the published release: `pipx install "$PWD"` in the clone. To build a
wheel, use the Python that `bin/setup` made (Debian's and Ubuntu's own `python3` has no pip):
`.venv/bin/python -m pip wheel --no-deps -w dist . && pipx install dist/lesto-*.whl`.

`-- lesto mcp` is the package's way to start the MCP server. From a clone there is no `lesto` command, and the
line ends in `-- python3 "$PWD/mcp_server.py"` instead, run in the clone (step 4 of the [quickstart](#quickstart-macos-or-linux-about-10-minutes)
has both side by side).

With `lesto serve --port 7788`, the other commands need `LESTO_URL=http://127.0.0.1:7788` too, as in the
quickstart (`claude mcp add --scope user lesto -e LESTO_URL=http://127.0.0.1:7788 -- lesto mcp`).

A package keeps its data in `~/Library/Application Support/lesto` (macOS) or `~/.local/share/lesto` (Linux), not
in the checkout. `lesto restore` lists and restores its snapshots. What PyPI installs is the `lesto` command only:
`lesto serve` in the foreground, `lesto mcp` and the CLI.

The package can also be the server of a team, on Linux: installed by root into a virtual environment of its own
(`sudo python3 -m venv /opt/lesto-venv`), `sudo lesto setup`, `sudo lesto service install` and
`sudo lesto setup --first-admin` give it a service account, a systemd unit and the first administrator
([operating.md, Server from pip][docs/operating.md#server-from-pip]). A `pipx`, `uvx` or `pip install --user`
install cannot be that server: `lesto service install` refuses there and changes nothing, because root and the
service would run code that your own user can change. On macOS, or to keep the service in your own account, clone
the repository and run `bin/setup`, then `bin/install-service` in the clone. The clone keeps its own `data/`, empty
at first; your tickets stay in the package's folder until you copy them
([operating.md][docs/operating.md#from-a-package-to-a-service-in-a-clone]).

## What Lesto is, and is not

**It is** a board for one person or a small team plus their AI agents, on one machine you control: one server
process, one SQLite file (or a PostgreSQL database), a web board, a CLI, a REST API and an MCP server. Agents are
first-class: every change records which agent made it, and the board shows their names and faces.

**It is not:**

- **A Jira replacement for big teams.** No sprints, estimates, dashboards, custom fields, permissions per project,
  email notifications or integrations marketplace.
- **For the open internet at large.** There are user accounts and roles, but no TLS, no single sign-on or MFA, no
  per-project permissions and no independent audit. Keep a checkout, `lesto serve` or a pipx install on `127.0.0.1`
  and reach it from other devices through Tailscale or a TLS proxy ([Remote access](#remote-access)). A service
  install with accounts behind a TLS proxy is supported on a public address for a small team
  ([SECURITY.md][SECURITY.md#threat-model], [docs/deploy-public-server.md]).
- **A hosted service.** There is no cloud version; you run it.
- **Highly available.** Exactly one server per database. It restarts itself and restores itself from snapshots, but
  it is down while its machine is (a laptop that sleeps takes the board with it).
- **Windows software.** It runs on macOS and Linux; Windows is untested.

## Features

- **Board**: drag and drop, ticket details with markdown, comments and history, labels, blocked-by links,
  epics and parents, search, filters by type, person and label, collapsible columns, a feed of recent activity,
  and cards that turn amber, then red, when work is stuck.
- **Workflows**: the default `Backlog → In Progress → In Review → In Test → Done → Released`, or your own statuses
  per project (Lesto's own project adds a `Blocked` column for work waiting on something outside the code).
- **Accounts and roles**: optional logins for a team (`viewer`, `member`, `admin`), created from the terminal.
- **Telegram notifications** (optional): with your own bot, tell a project's owners when a ticket needs them
  ([setup][docs/operating.md#10-telegram-notifications-optional]).
- **Releases**: move everything in Done to Released under one name (`v0.2`), and see the Released column grouped by
  release.
- **Built for agents**: an MCP server with 18 tools (board, tickets, comments, releases, a cursor-based change feed),
  per-call `actor` attribution, a generated `CLAUDE.md` block, and a crew bar showing which agent is on what.
- **CLI**: `lesto board`, `add`, `mv`, `comment`, `release`, `activity`, `snippet`, ...
- **REST API**: a versioned `/api/v1` with an [OpenAPI reference][docs/api/openapi-v1.json], cursor pagination,
  idempotent retries, a change feed, and API tokens with `read`, `write` and `admin` scopes.
- **An installable web app** (PWA) on phones and laptops, which updates itself.
- **SQLite by default, PostgreSQL 15+ optional.**

## Durability in brief

Lesto is built for machines that lose power or sleep without warning:

- **No lost writes.** SQLite runs in WAL mode with `synchronous=FULL`, and every write is one transaction: once an
  API call returns, the change is on disk.
- **Snapshots** at startup, at shutdown and every 10 minutes when something changed, with bounded tiered
  retention (about 150 files covering a year).
- **Self-healing start.** Every start checks the database's integrity and restores the newest healthy snapshot if
  it is missing or corrupt. A second server on the same database stops before touching it.
- **Optional off-machine copy.** Set `LESTO_MIRROR_DIR` to any folder on another device (an external disk, a NAS)
  and every snapshot is copied there too; a new machine restores itself from it.
- **Health**: `/api/health` reports snapshot and mirror state, and the board shows a red banner when backups fail.

Details: [docs/operating.md] (backups, restore, upgrades) and
[docs/reference.md][docs/reference.md#durability-in-detail].

## Running it for real

From a checkout, install it as a service so it starts by itself and restarts if it dies. Stop the quickstart's
`bin/start` first (Ctrl-C): the service uses the same port and data.

```bash
bin/install-service --print       # preview the plist or unit it would install; changes nothing
bin/install-service               # macOS: a LaunchAgent; Linux: a systemd user unit. Starts at login, restarts if it dies
sudo bin/install-service --system # macOS only: a LaunchDaemon, starts at boot without a login, powers back on after an outage
bin/install-service --uninstall
bin/restart                       # services only: after a code or settings change (no sudo); never re-run the installer
```

`bin/restart` works only with a service: without one, press Ctrl-C and run `bin/start` again. It finds this
checkout's server whatever port it is on ([Restarting][docs/operating.md#restarting]).

Preview with `--print` first. The installer replaces an existing Lesto service only from the checkout that service
already runs. If the installed one runs another checkout, it refuses and names both paths. To move the service,
run `--uninstall` from the checkout that owns it, then install from the new one. `--help` prints the usage;
anything it doesn't know (a typo) exits 2 and changes nothing.

On Linux the service is a systemd **user** unit (`lesto-checkout.service`), so it stops when you log out and does
not start at boot until lingering is on. Once: `sudo loginctl enable-linger $USER`. Settings go in
`data/config.env` (`KEY=VALUE` per line, e.g. `LESTO_PORT=7788`), read by the server at startup; every key is in
[docs/reference.md][docs/reference.md#settings]. The CLI, the MCP server and `bin/remote-access` don't read that
file: after changing the port, set `LESTO_URL=http://127.0.0.1:7788` for the CLI and the MCP server (quickstart
steps 4 and 5) and run `LESTO_PORT=7788 bin/remote-access`. Logs: `data/logs/server.log`.

**Keep `data/` on a local disk**, never on NFS, SMB or another network share: SQLite needs shared memory and real
file locks. A network folder is fine for the off-machine copy (`LESTO_MIRROR_DIR`).

Backups, restore, upgrading, monitoring and moving to another machine: **[docs/operating.md]**.

## Remote access

Lesto does not do TLS, so it listens on `127.0.0.1` only. To reach the board from your phone or another laptop,
create a user first ([Add logins](#add-logins-for-a-team)), then put something in front of it that encrypts:

- **Tailscale Serve** (private to your tailnet): `bin/remote-access` runs `tailscale serve --bg 7777` (or `$LESTO_PORT`) and prints the
  board's `https://<live-host>.<tailnet>.ts.net/` address; `bin/remote-access --off` stops it.
- **A reverse proxy with TLS** (Caddy, nginx) for your own domain.

Both connect from 127.0.0.1, so **while no user exists everyone they let in acts as the admin** (a service install is not token-free: see
[SECURITY.md][SECURITY.md#threat-model]). Set
`LESTO_PUBLIC_URL` to the `https://` address so the session cookie is `Secure`. Setting `LESTO_HOST` to a
non-loopback address (`0.0.0.0`, a LAN IP) is refused unless you also set `LESTO_ALLOW_REMOTE=1`; then a login or a
token is always required and nothing is encrypted. Do not expose a checkout, `lesto serve` or a pipx install to the open internet. Setup and configs:
[docs/operating.md, Remote access][docs/operating.md#7-remote-access] and
[docs/reference.md, Listening off-loopback][docs/reference.md#listening-off-loopback-tkt-57].

## Documentation

| Guide | For |
|---|---|
| [docs/operating.md] | running an instance: service, data, logs, backups and restore, the mirror, remote access, upgrades, health |
| [docs/mcp.md] | connecting AI agents: Claude Code, Claude Desktop, Cursor, VS Code; tokens, `actor`, every tool, the change feed |
| [docs/reference.md] | every setting, the database options, API tokens, request checks and limits, board features, workflows, the CLI |
| [docs/integration-guide.md] | scripts, CI and bots on the REST API, with recipes |
| [docs/api-v1.md], [docs/api/openapi-v1.json] | the `/api/v1` reference (also served at `/api/v1/openapi.json`) |
| [docs/deploy-public-server.md] | putting Lesto on a fresh Linux server with Caddy, HTTPS and your own domain (run in local virtual machines, not yet on a real server) |
| [docs/operations/postgres.md] | running on PostgreSQL |
| [docs/operations/wizard-database-rules.md] | what the setup wizard checks for SQLite and PostgreSQL |
| [docs/architecture.md], [docs/adr/][docs/adr/README.md] | how it is built and why |
| [CHANGELOG.md] | what changed in each version, and how to upgrade |

Lesto was called Baton before; old commands, settings and file names keep working
([Renamed from Baton][docs/reference.md#renamed-from-baton]).

## Status

Early (`0.x`): expect changes between versions, and read the **Upgrading** notes in [CHANGELOG.md]
before you update. The version is in the [`VERSION`][VERSION] file, `lesto --version` and the board's sidebar. The
`/api/v1` API follows a [compatibility and deprecation policy][docs/api/deprecation-policy.md]; the unversioned
`/api/...` routes are deprecated.

What exists: the board, agents over MCP, the REST API and CLI, API tokens, user accounts with three roles and web
login, SQLite or PostgreSQL. Not built yet: per-project roles, single sign-on, multi-factor sign-in, a Docker
image. No dates are promised.

Security: supported on a public address for a small team as a service install with accounts behind a TLS proxy. It was
run on Debian 12 and Ubuntu 24.04 (arm64) in local virtual machines, not on x86_64, with SELinux enforcing, behind a
real domain or exposed to the internet, and nobody outside the project has audited it
([SECURITY.md][SECURITY.md#threat-model]).

## Contributing and security

Bugs, ideas and trouble installing go to [GitHub issues](https://github.com/LosBandolero/lesto-agentic-board/issues/new/choose)
(there is a form for each), questions to [Discussions](https://github.com/LosBandolero/lesto-agentic-board/discussions/categories/q-a). See
[CONTRIBUTING.md] (setting up, running the tests with `bin/test`, DCO sign-off, no CLA, CI) and
[SECURITY.md] (reporting vulnerabilities privately, supported versions, threat model). The `TKT-123`
numbers in the docs and history are tickets on the maintainer's own Lesto board, which is not public; its workflow
is the default columns plus `blocked` (work waiting on something outside the code).

### What Lesto reads and writes outside its data folder

Lesto keeps its tickets, settings (`config.env`), logs and snapshots in one data folder (`data/` in a clone, the
platform's per-user data folder for a package). It goes outside that folder only for these:

- **`/etc/lesto/config.env`**, the settings file of an install made by the release zip's `install.sh`. A code
  scanner may flag it as a "sensitive path" because it is under `/etc`. It is a plain `KEY=VALUE` file, mode 0644,
  written by `sudo lesto setup`, and holds the port, the bind address and, for PostgreSQL, the database address
  without its password. The server reads it only when the environment variable `LESTO_CONFIG_FILE` names it, which
  the installed service's unit file does; `lesto serve` from a clone, pipx or uvx reads `config.env` in its data
  folder instead. `lesto service status` reads the port and the bind address from it to print the board's address,
  and `lesto setup`, `install.sh` and `uninstall.sh` (all run by you, as root) read it too. A missing file is not
  an error.
- **`/etc/lesto/db-password`** (mode 0600, the service account's), only when you chose PostgreSQL in the wizard. The
  server reads a password file only when `LESTO_DB_PASSWORD_FILE` names one, and refuses one that others can read.
- **The folders and files you name in settings:** `LESTO_MIRROR_DIR`, `LESTO_BACKUP_DIR`, `LESTO_LOG_FILE`,
  `LESTO_FACES_DIR`, `LESTO_DB`, `LESTO_TELEGRAM_TOKEN_FILE`, a PostgreSQL CA bundle, and `LESTO_TOKEN_FILE` for the
  CLI and the MCP server.
- **Service files**, written only when you run an installer: a LaunchAgent, LaunchDaemon or systemd unit, and for
  the release zip `/opt/lesto`, `/usr/local/bin/lesto`, `/var/lib/lesto` and `/var/log/lesto`.

The full list, path by path: [docs/reference.md, Files outside the data folder][docs/reference.md#files-outside-the-data-folder].

## License

Lesto is licensed under the [Apache License 2.0][LICENSE]. Copyright 2026 the Lesto authors; see [NOTICE]
for the bundled third-party fonts (SIL Open Font License 1.1). The optional PostgreSQL driver (psycopg,
installed by `bin/setup --postgres`) is LGPL-3.0 and is not included in this repository.

<!-- Links to files of this repository are absolute, because this README is also the project page on PyPI, where a
     relative link leads nowhere. Each label is the path in the repository; tests/test_readme_links.py checks them. -->

[CHANGELOG.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/CHANGELOG.md
[CONTRIBUTING.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/CONTRIBUTING.md
[LICENSE]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/LICENSE
[NOTICE]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/NOTICE
[SECURITY.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/SECURITY.md
[SECURITY.md#threat-model]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/SECURITY.md#threat-model
[VERSION]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/VERSION
[docs/adr/README.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/adr/README.md
[docs/api-v1.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/api-v1.md
[docs/api/deprecation-policy.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/api/deprecation-policy.md
[docs/api/openapi-v1.json]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/api/openapi-v1.json
[docs/architecture.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/architecture.md
[docs/deploy-public-server.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/deploy-public-server.md
[docs/images/board.png]: https://raw.githubusercontent.com/LosBandolero/lesto-agentic-board/main/docs/images/board.png
[docs/integration-guide.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/integration-guide.md
[docs/mcp.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/mcp.md
[docs/operating.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operating.md
[docs/operating.md#10-telegram-notifications-optional]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operating.md#10-telegram-notifications-optional
[docs/operating.md#7-remote-access]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operating.md#7-remote-access
[docs/operating.md#server-from-pip]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operating.md#server-from-pip
[docs/operating.md#from-a-package-to-a-service-in-a-clone]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operating.md#from-a-package-to-a-service-in-a-clone
[docs/operating.md#restarting]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operating.md#restarting
[docs/operations/postgres.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operations/postgres.md
[docs/operations/wizard-database-rules.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/operations/wizard-database-rules.md
[docs/reference.md]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/reference.md
[docs/reference.md#durability-in-detail]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/reference.md#durability-in-detail
[docs/reference.md#files-outside-the-data-folder]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/reference.md#files-outside-the-data-folder
[docs/reference.md#listening-off-loopback-tkt-57]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/reference.md#listening-off-loopback-tkt-57
[docs/reference.md#renamed-from-baton]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/reference.md#renamed-from-baton
[docs/reference.md#settings]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/reference.md#settings
[docs/reference.md#user-accounts-and-login-tkt-243]: https://github.com/LosBandolero/lesto-agentic-board/blob/main/docs/reference.md#user-accounts-and-login-tkt-243
