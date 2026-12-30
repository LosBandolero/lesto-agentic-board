# Lesto reference

The details behind the [README](../README.md): every setting, the database options, tokens, the request checks,
the board's features, the CLI and the legacy HTTP API. For running an instance day to day (service, backups,
restore, upgrades, remote access), start with [operating.md](operating.md); for AI agents, [mcp.md](mcp.md); for
scripts and integrations, [integration-guide.md](integration-guide.md).

Contents: [Settings](#settings) · [What's in a checkout](#whats-in-a-checkout) · [Version](#version) ·
[Python environment](#python-environment) · [As an installed package](#as-an-installed-package-pipx--uvx) ·
[Logs](#logs) · [Durability in detail](#durability-in-detail) ·
[Schema migrations](#schema-migrations-alembic-tkt-68) · [Choosing the database](#choosing-the-database-tkt-120-adr-0010-1) ·
[Moving between SQLite and PostgreSQL](#moving-between-sqlite-and-postgresql-lesto-db-copy-tkt-124) ·
[API tokens](#api-tokens-tkt-84) · [Listening off-loopback](#listening-off-loopback-tkt-57) ·
[Request checks](#request-checks) · [Request limits](#request-limits) · [The board](#the-board) ·
[Workflows](#workflows) · [CLI](#cli) · [Legacy HTTP API](#legacy-http-api) · [Renamed from Baton](#renamed-from-baton)

## Settings

Settings go in env vars or in `config.env` in the data dir (`data/config.env` in a checkout; `KEY=VALUE` per line,
`~` expanded, read at startup; [restart](operating.md#restarting) after a change):

| Key | Default | What |
|---|---|---|
| `LESTO_PORT` | `7777` | the port |
| `LESTO_HOST` | `127.0.0.1` | the bind address; off-loopback needs `LESTO_ALLOW_REMOTE=1` ([below](#listening-off-loopback-tkt-57)) |
| `LESTO_DATA_DIR` | the folder of `LESTO_DB`, else `data/` (a checkout) or the platform data dir (a package) | config.env, logs, snapshots, exports |
| `LESTO_DB` | `<data dir>/lesto.db` | the SQLite file ([Choosing the database](#choosing-the-database-tkt-120-adr-0010-1)) |
| `LESTO_BACKUP_DIR` | `<data dir>/backups` | where snapshots go |
| `LESTO_BACKUP_MINUTES` | `10` | the snapshot interval when something changed |
| `LESTO_BACKUP_KEEP_RECENT` | `24` | the newest snapshots always kept |
| `LESTO_MIRROR_DIR` | unset | an optional off-machine copy: any folder ([Durability in detail](#durability-in-detail)) |
| `LESTO_MIRROR_KEEP_DAYS` | `90` | how long the mirror keeps its daily copies |
| `LESTO_STUCK_DAYS` | `3` | cards in progress/review/test longer than this turn amber on the board, red after twice as long |
| `LESTO_ALLOWED_HOSTS` | `*.ts.net`; nothing when `LESTO_PUBLIC_URL` is a public address | Host names answered besides localhost and the host of `LESTO_PUBLIC_URL` ([Request checks](#request-checks)) |
| `LESTO_ALLOW_REMOTE` | off | needed for a non-loopback `LESTO_HOST` |
| `LESTO_REQUIRE_TOKEN` | off | on a loopback bind, require [API tokens](#api-tokens-tkt-84); always on off-loopback |
| `LESTO_TOKEN_FLUSH_SECONDS` | `3600` | how often tokens' `last_used_at` is written |
| `LESTO_AUTH` | unset | `none` or `accounts` ([User accounts and login](#user-accounts-and-login-tkt-243)). Unset: `none` on a loopback bind while no user exists, `accounts` from the first user on, and `accounts` from the first start when `LESTO_PUBLIC_URL` is a public address. `none` is ignored off-loopback and once a user exists; with a public `LESTO_PUBLIC_URL` it stops the server at startup. Unset in a server whose environment names a settings file that does not exist (`LESTO_CONFIG_FILE`, below; a service installed without `lesto setup`): `accounts`; only `LESTO_AUTH=none` in that environment keeps it token-free. On a service install (the release zip, pip in root's venv) `lesto setup` writes `accounts` unless the answer is "local only" (`LESTO_SETUP_ACCESS`, [below](#the-setup-wizards-answers)) |
| `LESTO_SESSION_IDLE_DAYS`, `LESTO_SESSION_MAX_DAYS` | `14`, `90` | a login session ends after this many days without a request, and after this many days in all |
| `LESTO_SESSION_FLUSH_SECONDS` | `3600` | how often sessions' `last_seen_at` is written |
| `LESTO_MAX_TOKENS_PER_USER` | `20` | how many live (not revoked, not expired) tokens a user may create for themselves; tokens an admin creates for a user are not limited |
| `LESTO_TRUSTED_PROXIES` | loopback | addresses or CIDR networks, comma-separated, whose `X-Forwarded-For` names the client for the login throttle and the rate limit per address |
| `LESTO_LOGIN_ALLOW` | none | addresses or CIDR networks, comma-separated (an office, a VPN exit), whose logins skip the per-username slow lane and the per-address limit of the [login throttle](#user-accounts-and-login-tkt-243); the per-name-and-address limit stays. List only networks you trust: from them only that last limit bounds password guessing |
| `LESTO_HASH_CONCURRENCY` | `2` | password hashes computed at once (each scrypt takes about 128 MB); a login past that waits up to 2 s for a free slot, then gets `503` with `Retry-After: 1` (TKT-258) |
| `LESTO_REQUEST_TIMEOUT_SECONDS` | `30` | a connection that sends nothing, or takes nothing, for this long is closed ([Request limits](#request-limits)) |
| `LESTO_MAX_CONNECTIONS` | `100` | connections served at once; further ones get `503` with `Retry-After: 1` at once |
| `LESTO_RATE_READ`, `LESTO_RATE_WRITE` | `1200`, `300` | API requests a minute for each token or signed-in user, reads and writes counted apart; `0` = unlimited ([Rate limits](#rate-limits-tkt-111)) |
| `LESTO_RATE_ADDR` | `6000` | API requests a minute from one client address, whoever sends them; `0` = unlimited |
| `LESTO_RATE_LIMIT` | on | `off` switches the three rate limits off |
| `LESTO_AUTO_MIGRATE` | `1` | `0`: don't migrate at startup ([Schema migrations](#schema-migrations-alembic-tkt-68)) |
| `LESTO_FAILURE_BACKOFF_SECONDS` | `60` | the wait before exiting after a failed migration |
| `LESTO_LOG_MAX_BYTES`, `LESTO_LOG_KEEP` | 5 MB, 5 | log rotation ([Logs](#logs)) |
| `LESTO_UMASK` | `077` | the umask (octal) for everything the server and its terminal commands create: data dir `0700`, database and snapshots `0600`. `027` lets the group read. Existing folders and files are never changed ([Where the data lives](operating.md#2-where-the-data-lives)) |
| `LESTO_FACES_DIR` | `static/faces/` | portrait photos, or `off` ([The board](#the-board)) |
| `LESTO_TELEGRAM_TOKEN_FILE` | unset | the file with the Telegram bot token, relative to the data dir; turns on [Telegram notifications](operating.md#10-telegram-notifications-optional) |
| `LESTO_PUBLIC_URL` | unset | the board's address as people open it (`https://...`); the link in each notification. Without it messages carry no link. An `https://` value also makes the session cookie `Secure` with the `__Host-` prefix. Its host is always on the Host allow-list. A public address (a host that is not loopback and not `*.ts.net`, or a value that is not an `http(s)://` URL) requires a login or a token from the first start (TKT-296) |
| `LESTO_NOTIFY_POLL_SECONDS` | `5` | how often the notifier looks for new events |

The database keys (`LESTO_DATABASE_URL`, `LESTO_DB_*`, the PostgreSQL pool settings) are under
[Choosing the database](#choosing-the-database-tkt-120-adr-0010-1). The clients (`lesto` CLI, `lesto mcp`) read
`LESTO_URL` (default `http://127.0.0.1:7777`), `LESTO_ACTOR`, and `LESTO_TOKEN` or `LESTO_TOKEN_FILE`
([Token files](#token-files-tkt-264)).

Each key also works with its pre-rename `BATON_` or `TICKETING_` prefix; when more than one is set, `LESTO_` wins,
then `BATON_`.

## Files outside the data folder

Everything an instance owns is in its data folder: `lesto.db`, `config.env`, `lesto.lock`, `logs/`, `backups/`,
exports. This is every other path the code reads or writes, and when (TKT-293). Nothing here is read unless the
line says so; a path that is missing is skipped, never created by a read.

**Any install** (a clone, pipx, uvx, the release zip):

| Path | Read or written | By, and when |
|---|---|---|
| the file `LESTO_CONFIG_FILE` names | read | the server and the local commands (`lesto db`, `restore`, `snapshot`, `token --local`), in place of `<data dir>/config.env`. Environment only: a line in a `config.env` cannot set it. When the variable is set and the file does not exist, the server starts without settings and requires accounts, as with `LESTO_AUTH=accounts` ([operating.md](operating.md#a-service-without-its-settings-file-requires-accounts)); a `<data dir>/config.env` that is not there changes nothing |
| the file `LESTO_DB_PASSWORD_FILE` names | read | the same programs, only when that key is set. Must be a regular file of the running user with mode 600, else exit 2 |
| a PostgreSQL CA bundle (`sslrootcert`) | read | the PostgreSQL driver, when the database settings name one |
| `LESTO_DB`, `LESTO_BACKUP_DIR`, `LESTO_LOG_FILE` | read, written | the server, when set to a place outside the data folder |
| `LESTO_MIRROR_DIR` | written; read to restore | the server, when set: the off-machine copy of the snapshots |
| `LESTO_FACES_DIR` | read | the server, when set: portrait photos |
| the system temp folder | written, then removed | `lesto-inspect-*` (mode 0700): a copy of the SQLite file while the installer, the wizard or a local command looks at it without changing its folder |
| the file `LESTO_TELEGRAM_TOKEN_FILE` names | read | the server, when set to an absolute path (a relative one is inside the data folder) |
| the file `LESTO_TOKEN_FILE` names | read | the `lesto` CLI and `lesto mcp` ([Token files](#token-files-tkt-264)) |
| `~/Library/LaunchAgents/`, `/Library/LaunchDaemons/` (macOS), `~/.config/systemd/user/` (Linux) | read, written | `bin/install-service` in a clone, when you run it |
| `/etc/lesto/config.env`, or the file `LESTO_CONFIG_FILE` names | read | the `lesto` client and `lesto mcp` of an installed package (not a clone's), when no `LESTO_URL` is set: the `LESTO_PORT` line only, to find a service on this machine (TKT-310; the zip's `lesto` has always done this) |

**An install made by `install.sh` from the release zip** (Linux with systemd; [ADR-0013](adr/0013-installer-and-service-architecture.md)):

| Path | Read or written | By, and when |
|---|---|---|
| `/etc/lesto/config.env` | read, written | the settings: mode 0644, root's. Written by `sudo lesto setup` (the old one is kept as `config.env.bak`). Read by the service (its unit sets `LESTO_CONFIG_FILE=/etc/lesto/config.env`), by `lesto service status` (the port and the bind address, for any user), and by `lesto setup`, `install.sh` and `uninstall.sh` |
| `/etc/lesto/db-password` | read, written | the PostgreSQL password: mode 0600, the service account's. Written by `lesto setup` only when the database is PostgreSQL, read by the service because `config.env` then sets `LESTO_DB_PASSWORD_FILE`, and by `lesto setup` to offer the current password again. With SQLite the file does not exist and is never opened |
| `/etc/lesto/admin-token` | written | `install.sh --unattended`, once, in a run that ran the wizard, when the settings then require accounts (`LESTO_AUTH=accounts`, `LESTO_REQUIRE_TOKEN=1`) or the network is `all`, and no admin token exists yet: the first admin token (0600, root). `LESTO_SETUP_TOKEN_FILE` names another file. `uninstall.sh --purge` deletes it with `/etc/lesto` |
| `/var/lib/lesto` | read, written | the data folder (`/Library/Application Support/Lesto` on macOS) |
| `/var/log/lesto` | written | the log (`/Library/Logs/Lesto` on macOS) |
| `/opt/lesto` | written | the program files; `/opt/lesto.new`, `/opt/lesto.prev` and `/opt/lesto.failed` during and after an upgrade |
| `/usr/local/bin/lesto` | written | a link to `/opt/lesto/bin/lesto` |
| `/etc/systemd/system/lesto.service` | read, written | `lesto service install` and `uninstall` (`/Library/LaunchDaemons/com.lesto.server.plist` on macOS) |
| `/etc/os-release`, `/run/systemd/system` | read | `install.sh`: which Linux this is, and whether systemd runs |
| `/usr/lib/systemd/system`, `/root`, `/home` | read | `install.sh`: looks for a unit of another Lesto install (`~/.config/systemd/user/`) before it adds one |
| `/run/lesto-install.lock` | written, then removed | `install.sh` and `uninstall.sh`: one run at a time |

**A server from pip** (Linux with systemd; a virtual environment that root made,
[operating.md, Server from pip](operating.md#server-from-pip); TKT-310). The same paths as the table above, except
that there is no `/opt/lesto` and no `install.sh`:

| Path | Read or written | By, and when |
|---|---|---|
| `/opt/lesto-venv` (wherever root made the venv) | read | the program. `lesto` never writes there; pip does. Before root acts, `lesto setup`, `lesto service` and the data commands read the owner and mode (`lstat`, no content) of every file in it, of the Python it links to and of every directory above them up to `/`, and of each entry of Python's search path |
| `/etc/lesto`, `/var/lib/lesto`, `/var/log/lesto`, `/var/log/lesto/server.log` | written | `sudo lesto setup` and `sudo lesto service install` create them when they are missing (0755 root; 0750 and 0640, the service account's), and put a wrong owner or mode of the three directories right |
| `/etc/passwd`, `/etc/group` (through `useradd`, `groupadd`) | written | the same two commands, once: the system account and group `lesto`, when they do not exist. The tools are looked for in `/usr/sbin`, `/usr/bin`, `/sbin` and `/bin` only |
| `/usr/local/bin/lesto` | (yours) | the link you make yourself; `lesto` does not write it |

`/etc/lesto/config.env` holds no secret when the wizard wrote it: `LESTO_PORT`, `LESTO_HOST` (with
`LESTO_ALLOW_REMOTE` off loopback), `LESTO_AUTH=accounts` (unless the answer was "local only"), `LESTO_PUBLIC_URL` when
an address was given, and for PostgreSQL `LESTO_DATABASE_URL` without a password plus
`LESTO_DB_PASSWORD_FILE`. That is why it is world-readable, and why `lesto service status` works without `sudo`.
If you add `LESTO_DB_PASSWORD` to it by hand, the server warns at startup until you `chmod 600` it. A server
started by hand (`lesto serve`, `bin/start`) never opens `/etc/lesto/config.env` unless you export
`LESTO_CONFIG_FILE=/etc/lesto/config.env` yourself.

**When the file is missing.** The service's unit names the file, so a service started without it (`sudo lesto
service install` from a venv before `sudo lesto setup`, or a deleted file) has no settings: it listens on
127.0.0.1:7777 and requires accounts, whether or not a user exists. It logs
``WARNING: no settings file at /etc/lesto/config.env: accounts are required until `sudo lesto setup` has written one``
at every start, `lesto service status` shows the same line (and port 7777 with the board's address on it), and
health's `warning_codes` has `settings_file_missing`. `lesto service install` from a venv ends with that statement and the commands to run, or,
for a file that exists and leaves the board open, with a `WARNING`; it exits 0 in both cases and writes no
settings file itself.

### The setup wizard's answers

`sudo lesto setup --unattended [--answers-file FILE]` (and `install.sh --unattended`) reads its answers from
`LESTO_SETUP_*` variables and from the `KEY=VALUE` lines of the answers file; the environment wins. A key it does
not know in the file, and a value it cannot use, are exit 2 with one line that names the key; nothing is written.
These are answers for one run, not settings of the server.

| Key | Values | Left out |
|---|---|---|
| `LESTO_SETUP_DB` | `sqlite`, `postgresql` | `sqlite` |
| `LESTO_SETUP_PORT` | 1024 to 65535, or `auto` | `auto`: the configured port when it is free, else the first free one from 7654 to 7777 |
| `LESTO_SETUP_BIND` | `loopback`, `all` | `loopback` |
| `LESTO_SETUP_PUBLIC_URL` | an `http(s)://` address, or `none` to remove the current one | the address in `config.env` stays |
| `LESTO_SETUP_ACCESS` | Upper or lower case, nothing else (`yes` and `no` are refused). `accounts`: write `LESTO_AUTH=accounts`, the board answers nothing but its login page until someone signs in. `local-only`: no `LESTO_AUTH` line, token-free on this machine while no user exists; refused (exit 2) with `LESTO_SETUP_BIND=all` or a public web address | a first run: `accounts`. A `config.env` that exists: what it says stays (with a warning on stderr when that is "open"), except that a file without a `LESTO_AUTH` line gets `LESTO_AUTH=accounts` when the bind or the public address requires accounts anyway |
| `LESTO_SETUP_PG_HOST`, `_PG_PORT`, `_PG_NAME`, `_PG_USER`, `_PG_SSLMODE`, `_PG_SSLROOTCERT` | the PostgreSQL connection | host: required; 5432, `lesto`, `lesto` |
| `LESTO_SETUP_PG_PASSWORD_FILE`, `LESTO_SETUP_PG_PASSWORD` | a file of mode 600 with the password, or the password in the environment (never a flag) | required for PostgreSQL |
| `LESTO_SETUP_SKIP_DB_TEST`, `LESTO_SETUP_ACK_EXISTING_SQLITE` | `1` | off |
| `LESTO_SETUP_TOKEN_FILE` | where `install.sh --unattended` writes the first admin token (network `all`) | `/etc/lesto/admin-token` |

Interactively the access is the wizard's last question, "Open without a login on this machine only?", default
`no`; it accepts `yes`, `y`, `local-only`, `no`, `n` and `accounts`. On a `config.env` that leaves the board open
it has no default and Enter asks again; with a `*.ts.net` public address its words name `tailscale serve`
([operating.md](operating.md#access-a-service-install-requires-accounts)).

## What's in a checkout

| Piece | What it's for |
|---|---|
| `server.py` | HTTP server: REST API (`/api/...`) + web board UI (`/`) |
| `static/index.html`, `app.css`, `boot.js`, `js/*.js` | Board UI (markup, styles, script) |
| `static/login.html`, `js/login.js` | the login page ([Signing in to the board](#signing-in-to-the-board-tkt-245)) |
| `mcp_server.py` | MCP server so AI agents (Claude Code and other MCP clients) can read, create and move tickets |
| `bin/lesto` | CLI client (`bin/tk` is a short alias; `bin/baton` is the pre-rename one) |
| `bin/install-service` | service install, launchd on macOS or a systemd user unit on Linux (auto-start + auto-restart) |
| `bin/restore` | restore from a snapshot: stops this checkout's service (launchd or the systemd user unit), runs `bin/lesto restore`, starts it again |
| `bin/restart` | restart this checkout's server (no sudo); services only. It finds it by the instance lock, so a port set in `config.env` needs no extra argument ([Restarting](operating.md#restarting)) |
| `bin/setup` | create/update `.venv` from the hash-pinned `requirements/*.lock` (`--postgres` adds the driver) |
| `bin/lock` | regenerate `requirements/*.lock` from `requirements/*.in` (developers; needs the network) |
| `bin/test` | test suite; must pass before every push |
| `bin/remote-access` | serve the board to your own devices over Tailscale |
| `VERSION` | the release version, e.g. `0.1.0` (see [Version](#version)) |
| `pyproject.toml`, `lesto/` | the installable package and its `lesto serve` / `lesto mcp` command |

## Version

`VERSION` is the one place the release version is set (semantic versioning; TKT-67). The server (`__version__`,
`version` in `/api/health` and `/api/meta`, the startup log line), `lesto --version`, the MCP server's
`serverInfo`, the board (under the sidebar) and the package metadata (`pyproject.toml`) all read it. It is separate
from `build`, the hash of the web app's files that open pages reload on.

What changed in each version, and how to upgrade, is in [CHANGELOG.md](../CHANGELOG.md).

## Python environment

The server depends on SQLAlchemy and Alembic (ADR-0010 §7; schema migrations since TKT-68). A checkout runs
the server from `.venv` (gitignored), and `bin/start` refuses to start without it:

- `bin/setup` creates `.venv` with `python3` from your PATH (or `--python PATH`, 3.10+) and installs
  `requirements/runtime.lock` with `pip install --require-hashes`. It needs the network only when it installs;
  run again with nothing changed, it does nothing. It rebuilds a venv whose interpreter is gone or has another
  minor version (a Homebrew or system Python upgrade). `--postgres` adds `requirements/postgres.lock`, and
  later runs keep it.
- `bin/start` (and so launchd and systemd) and `bin/test` use `.venv/bin/python` when it runs, otherwise
  `python3`. They never install anything, so a boot with no network still works.
- `requirements/server-imports.txt` lists the third-party modules the server imports (`sqlalchemy`,
  `alembic`). `bin/start` checks them before the port is bound. If `.venv` is missing, broken or incomplete, it
  logs one `cannot start: ... run bin/setup` line, waits 60 s (so launchd retries once a minute, not every 5 s) and
  exits 2 (systemd doesn't restart on 2). A test fails if the server imports a third-party module that isn't
  listed.
- Pins: edit `requirements/*.in` (exact versions inside the ADR's ranges), run `bin/lock`, then `bin/setup`
  and `bin/test`. A test fails if a `.in` changed without `bin/lock`.
- After a Python upgrade (e.g. `brew upgrade python`) on a machine running Lesto: `bin/setup`, then [restart](operating.md#restarting).
  Moving a running install onto `.venv`: [runbooks/switch-to-venv.md](runbooks/switch-to-venv.md).

## As an installed package (pipx / uvx)

`pyproject.toml` builds the `lesto` package (TKT-62), which is on [PyPI](https://pypi.org/project/lesto/) since
0.6.6 (TKT-282). It needs Python 3.10 or newer; on Debian or Ubuntu, `sudo apt install pipx` is enough (it brings `python3-venv`).

```bash
pipx install lesto                         # from PyPI; with the PostgreSQL driver: pipx install 'lesto[postgres]'
uvx lesto serve                            # or run it without installing; uvx lesto@X.Y.Z serve picks a version
# pipx install /path/to/lesto            # instead of the line above: a checkout's code, or a built wheel: pipx install dist/lesto-X.Y.Z-py3-none-any.whl
lesto serve                                # foreground on 127.0.0.1:7777; --host, --port, --data-dir
lesto mcp                                  # stdio MCP server: claude mcp add --scope user lesto -- lesto mcp (a clone: -- python3 /path/to/lesto/mcp_server.py)
lesto board DEMO                           # every CLI command, as bin/lesto
.venv/bin/python -m pip wheel --no-deps -w dist .   # just the wheel, from a checkout after bin/setup (fetches hatchling)
```

With neither pipx nor uv, a virtual environment does the same and installs nothing outside its folder:
`python3 -m venv ~/lesto-venv && ~/lesto-venv/bin/pip install lesto`, then `~/lesto-venv/bin/lesto serve` (on
Debian or Ubuntu, `sudo apt install python3-venv` first; upgrade with `~/lesto-venv/bin/pip install --upgrade lesto`).

What PyPI installs is the `lesto` command only: no `bin/` scripts, no installer and no service (below).

- **Data:** an install keeps its DB, `config.env`, snapshots and logs in the platform data dir
  (`~/Library/Application Support/lesto`, or `$XDG_DATA_HOME/lesto`, default `~/.local/share/lesto`), never
  inside the package. `LESTO_DATA_DIR` (or `lesto serve --data-dir`) picks another folder; `LESTO_DB` still
  names a DB file directly. A checkout keeps `data/`.
- **A service from pip:** on Linux, a virtual environment that root made and filled
  (`sudo python3 -m venv /opt/lesto-venv && sudo /opt/lesto-venv/bin/pip install lesto`) can be the system service:
  `sudo lesto setup`, `sudo lesto service install`, `sudo lesto setup --first-admin`
  ([operating.md, Server from pip](operating.md#server-from-pip)). Before root does anything from it, `lesto` checks
  that the venv, the Python it links to and every directory above them belong to root and are not writable by a
  group or by others (lesto/layout.py).
- **No service from pipx, uvx, `pip install --user` or the system Python:** there `lesto service install`, `start`
  and `restart` refuse with exit 2 and change nothing, and so do `sudo lesto setup` and, as root, `stop` and
  `uninstall` (the message has the two commands that remove a unit by hand): root and the service would run code
  another user can change. `print` and `status` still answer. For a service in your own account, or on macOS,
  clone the repository and run `bin/setup`, then `bin/install-service` in
  the clone (it keeps its own `data/`, empty at first:
  [bringing your tickets over](operating.md#from-a-package-to-a-service-in-a-clone)), or run `lesto serve` under
  your own launchd plist or systemd unit. `lesto restore` works in the package (stop your
  service first); `bin/restore` in a checkout also stops and starts the service.
- **Layout:** the checkout is unchanged: `server.py`, `mcp_server.py`, `bin/lesto` and `static/` stay where
  `bin/start`, launchd and existing MCP registrations expect them. The wheel maps them into the `lesto` package
  (`lesto/server.py`, `lesto/mcp_server.py`, `lesto/client.py`, `lesto/static/`, `lesto/VERSION`) next to the
  package's own modules in `lesto/`. In a checkout, `python3 -m lesto serve` runs the checkout's files.
- **Dependencies:** `pyproject.toml` declares the ranges (SQLAlchemy `>=2.0,<3`, alembic `>=1.13,<2`; the
  `postgres` extra adds psycopg); `requirements/*.lock` pins exact versions inside them for checkouts, and a test
  keeps the two in step. The CLI and `lesto mcp` import none of them.

## Logs

`<data dir>/logs/server.log`, rotated by the server at 5 MB (`server.log.1`..`.5`; `LESTO_LOG_MAX_BYTES`,
`LESTO_LOG_KEEP`). An unexpected server error answers only `{"error": "internal error", "id": "1a2b3c4d"}`; the
traceback is in `server.log` under `internal error 1a2b3c4d` (TKT-55). Validation errors (4xx) still say what is
wrong.

## Durability in detail

1. **No lost writes**: SQLite runs in WAL mode with `synchronous=FULL`: once an API call returns, the change is
   fsync'd to disk.
2. **Snapshots**: consistent online backups (SQLite backup API) in `<data dir>/backups/` at startup, at shutdown,
   and every 10 min when something changed. Retention is tiered and bounded at about 150 files: the newest 24,
   then one per hour for 48 h, one per day for 30 days, and one per week for a year. A burst of snapshots can't
   push out history.
3. **Self-healing startup**: on every start the server binds the port first, so a duplicate instance exits without
   touching anything. It then integrity-checks the DB. If the DB is missing or corrupt, it moves it to
   `<data dir>/corrupt-<ts>/` and restores the newest healthy snapshot, trying local snapshots first and then the
   mirror.
4. **Auto-start**: launchd `RunAtLoad` + `KeepAlive`, or systemd `Restart=always`. On macOS `--system` also runs
   `pmset autorestart 1`, so the Mac powers back on when electricity returns, and the service starts before anyone
   logs in.
5. **Off-machine mirror (optional, any folder)**: Lesto runs fully without one. To keep a copy off the machine, set
   `LESTO_MIRROR_DIR` in `config.env` to any folder: an external disk, a NAS mount, or a folder a sync client
   copies elsewhere (TKT-64). Every snapshot then also writes `lesto-latest.db` plus `lesto-latest.json` (a
   human-readable export), and one `.db` and one `.json` per day under `daily/` (kept 90 days). The copy runs after
   the snapshot, outside the write lock, so a slow folder never holds up a write. If the server's disk dies, set up
   Lesto on another machine with the same `config.env` and start it. The server restores itself from the mirror.
   The database itself stays on a local disk: the server refuses to start with the database inside
   `LESTO_MIRROR_DIR`, and warns if it sits in a synced folder (a sync client copying a live WAL database can
   corrupt it, ADR-0002).
   **One writer per mirror (TKT-113):** the folder's `mirror-owner.json` names who writes it (the database's
   instance id, a hash of host and database path, the last write). Another instance that finds a live owner there
   (one that wrote within 3 backup intervals and didn't stop cleanly) never overwrites it: it stops mirroring and
   `/api/health` warns. That includes a second machine running a copy restored from the same mirror. A clean
   shutdown releases the mirror, so a replacement machine takes over at once; after a crash it waits ~30 minutes.
6. **Monitoring**: `/api/health` reports the last snapshot and mirror copy plus any errors, without filesystem
   paths (error messages keep only the last part of a path; TKT-55). The board shows a red banner when snapshots
   or the mirror are failing, or changes have gone unsnapshotted for over 2 intervals.

Manual: `bin/lesto backup`, `bin/restore` (lists snapshots), `bin/restore <file>` (stops the service, runs
`lesto restore <file>`, starts it again; a package has `lesto restore` with the service stopped). Full JSON dump:
`curl localhost:7777/api/export`.

**Restores and the change feed** (ADR-0009 A.4, TKT-107). A restore rolls events back, so pollers of
`GET /api/v1/events` must not keep their cursors: every restore gives the instance a new event *epoch*, and an
old cursor then gets `410 cursor_expired` (the poller resyncs from `after=now`). The auto-restore and `bin/restore`
do this themselves. For a restore the server can't see (a snapshot copied over `lesto.db` by hand, a
`pg_restore`), the data dir keeps `state.json` (`{epoch, head_seq}`, written at startup, after every snapshot or
export, and at shutdown); a start that finds the database's event head below it rotates the epoch before serving.
Known limit: after a `kill -9` (or a power cut), a hand restore of a snapshot taken after the last sidecar write
goes unnoticed, as does one with `state.json` deleted. Then only cursors past the restored head get `410`. Prefer
`bin/restore` or `lesto restore`; after a hand restore, write `{"restored": "by hand"}` to `<data dir>/state.json` before starting.

## Schema migrations (Alembic, TKT-68)

The schema is versioned with Alembic (ADR-0010 §4); the revisions live in `lesto/storage/migrations/versions/`.
On every start, after the bind, a per-data-dir lock (`lesto.lock` in the database's real folder, symlinks
resolved; a second server on another port with the same DB, by any path or symlink, stops there and touches
nothing; the OS drops the lock on a crash, so it is never stale) and the integrity check, the server:

1. adopts a database from before Alembic: it brings it to today's shape exactly as the old startup did, checks it
   structurally against revision `0001_baseline`, and stamps it. Nothing else changes.
2. compares the database's revision with the code's head. Equal: it serves (Alembic is not even imported).
3. otherwise, before upgrading: a pre-flight (free disk at least 3x the DB, plus per-revision checks), then a
   **pre-migrate snapshot** `<data dir>/backups/lesto-premigrate-<from>-<ts>.db`. These sit outside the tiered
   retention, at most 3 are kept, and only one is taken per starting revision. They are the last candidates for
   auto-restore. Then `upgrade head`, one transaction per revision, with the same WAL + `synchronous=FULL`.

| `/api/health` `database.schema` | Meaning | Server |
|---|---|---|
| `current` | at head | serves |
| `pending` | revisions to run and `LESTO_AUTO_MIGRATE=0` | up, 503 + `Retry-After` on the API; serves once `lesto db upgrade` has run (checked every backup interval) |
| `newer` | the DB was migrated by a newer Lesto | up, 503; never downgrades. Upgrade Lesto or restore a snapshot |
| `blocked` | a pre-flight refused (`schema_reason` says why) | up, 503; nothing written |
| `unknown` | a pre-Alembic DB that doesn't match 0001 | up, 503; nothing written |

A **failed** revision rolls back (the data stays at the previous revision), the server closes its socket, waits
`LESTO_FAILURE_BACKOFF_SECONDS` (60) and exits non-zero for the service manager to retry. It never auto-restores
over it.

`lesto db current` / `history` / `upgrade` / `upgrade --sql [--url URL]` (print the DDL, run nothing) /
`stamp REV --force` (refused while the server runs) work on the same database the server uses (`LESTO_DB`,
`config.env`). In a checkout `bin/lesto db ...` runs them with `.venv`. `lesto db copy --from ... --to ...` takes
its two databases from its arguments instead ([below](#moving-between-sqlite-and-postgresql-lesto-db-copy-tkt-124)).

## Choosing the database (TKT-120, ADR-0010 §1)

With nothing set, the database is SQLite at `<data dir>/lesto.db`. To name another one, use **one** of:

- `LESTO_DATABASE_URL`: `sqlite:////abs/path/lesto.db`, `sqlite:///rel/lesto.db` (relative to the data dir), or
  `postgresql://lesto@db.internal:5432/lesto?sslmode=verify-full&sslrootcert=/etc/ssl/rds.pem`
  (`postgres://` works too; Lesto rewrites it to `postgresql+psycopg://`, the driver it ships)
- the discrete keys `LESTO_DB_TYPE` (`sqlite|postgresql|mysql`), `LESTO_DB_HOST`, `_PORT`, `_NAME`, `_USER`,
  `_SSLMODE`, `_SSLROOTCERT`, `_OPTIONS` (`k=v&k=v`); for SQLite `LESTO_DB_NAME` is the file
- `LESTO_DB=<path>` for a SQLite file

Setting more than one of these is a startup error (exit 2, one line in the log, before the port is bound).
The **password** comes from `LESTO_DB_PASSWORD_FILE` (preferred: Docker/Kubernetes secrets, or
`/etc/lesto/db-password` in a packaged install), else `LESTO_DB_PASSWORD`, else the URL; these may go with any of
the three. It is masked in every log line and never appears in `/api/health` (which shows only the database type,
`reachable`, `latency_ms` and the schema), error bodies or exports. The password file must be **private**: a
regular file owned by the user Lesto runs as, mode 600 (no group or other bits). Otherwise the server refuses to
start (exit 2, one line naming the file and the `chmod 600` / `chown` to run, before the port is bound), and
`lesto db`, `lesto restore`, `lesto token --local` and `lesto db copy --*-password-file` refuse the same way
(TKT-194). If `config.env` holds a password and is readable by others, the server only warns at startup
(`chmod 600 config.env`; `bin/install-service` creates a new one with mode 600). For a non-local host TLS is
required by default (`sslmode=require`); turning it off takes an explicit `sslmode=disable`.

PostgreSQL needs the driver: in a checkout `bin/setup --postgres`; for a package installed with pipx,
`pipx inject lesto 'psycopg[binary]'`, or install with the `postgres` extra (`pipx install 'lesto[postgres]'`;
with uv, `uvx --from 'lesto[postgres]' lesto serve`, which needs a Python 3.10 or newer on the PATH, or add `--python 3.13`). Without it the server exits
before the bind with that hint. MySQL/MariaDB are parsed and refused.

**On PostgreSQL** (15 or newer; TKT-121, ADR-0010 §3 and §6) the server binds its port first, then connects,
retrying with backoff (1 s doubling to 30 s) while the database is unreachable: health answers
`{"ok": false, "database": {"reachable": false, ...}}` and every other call `503` with `Retry-After`. Once
connected it refuses a server older than 15 and a transaction-mode pooler (use a direct or session-mode URL;
PgBouncer `pool_mode=session`), warns in the log and health when `fsync`, `synchronous_commit` or
`full_page_writes` weaken durability, takes the database's **lease** (one Lesto server per database: a second
one exits like a port clash) and migrates. It never restores or rewrites the database; instead of snapshots
it writes a JSON export to `<data dir>/exports/` every `LESTO_EXPORT_MINUTES` (default 60, `0` = off) when
something changed, with the snapshots' tiered retention, and the mirror gets the JSON only. Settings:

| Setting | Default | |
|---|---|---|
| `LESTO_DB_POOL_SIZE` | 10 | connections in the pool (no overflow) |
| `LESTO_DB_POOL_TIMEOUT` | 5 | seconds to wait for a free connection, then `503` |
| `LESTO_DB_POOL_RECYCLE` | 1800 | seconds before a connection is replaced |
| `LESTO_DB_LEASE_CHECK_SECONDS` | 10 | how often the lease is checked (also after any pool error) |
| `LESTO_DB_LEASE_WAIT_SECONDS` | 15 | how long a starting server waits for a lease still held by another session |

Health adds `lease` (`held`, or `lost`: writes answer `503` until it is re-acquired), `pool_size`,
`pool_checked_out`, `warnings`, and `starting: true` until startup has connected and settled the schema; never a
host, port, user or database name. The board shows a banner for each of these states. At startup the log gets one
`PostgreSQL settings: ...` line with the values in effect.

**Operators:** [operations/postgres.md](operations/postgres.md) covers the prerequisites (`pg_trgm`, the role's
privileges), managed providers and poolers, running it as a service, backups (yours: `pg_dump`/PITR; Lesto never
restores an external database), DBA-applied migrations and revision 0003's index build, every health state,
monitoring and troubleshooting.

## Moving between SQLite and PostgreSQL (`lesto db copy`, TKT-124)

```bash
bin/lesto db copy --from data/lesto.db \
                  --to postgresql://lesto@db.internal:5432/lesto --to-password-file ~/.lesto-db-password
```

An offline copy of a **stopped** instance into a **new, empty** database, with every id kept (tickets, comments,
history, workflows, releases, links). The way back is the same command the other way round
(`--from postgresql://... --to /path/new.db`). It:

- **refuses** (exit 2, nothing written) while a server holds the source or the target (the SQLite `lesto.lock`,
  the PostgreSQL lease), when the source is not at this code's head (run `lesto db upgrade` on it first), when
  the target holds data, and when source and target are the same database
- builds the target's schema with `alembic upgrade head`, then copies every table in dependency order in **one**
  transaction, drops idempotency rows, and sets every PostgreSQL identity so the next id is `MAX(id)+1`
- **verifies** before it commits: per table, the row count and a SHA-256 over a dialect-neutral encoding of every
  row (primary-key order, UTC timestamps, `true`/`false`, JSON with sorted keys, NULL distinct from `""`), and
  prints them. Any difference rolls everything back (exit 1)
- leaves the target **empty** on any failure or interruption: a SQLite target is built in a temporary file next to
  the target path and renamed into place only once verified; a PostgreSQL target that was empty gets the tables
  it created dropped again (after a `kill -9` only the empty schema is left, which a rerun accepts)

Passwords: prefer `--from-password-file` / `--to-password-file`, since a URL on the command line shows in `ps`. A
password is never printed. `db copy` is the **full-fidelity** path between backends of the **same** Lesto version;
the JSON export (and an import that is not built yet) is the portable path between versions and instances. Step by
step, with a rollback: [runbooks/move-to-postgres.md](runbooks/move-to-postgres.md).

## API tokens (TKT-84)

Personal access tokens, sent as `Authorization: Bearer <token>` to `/api/v1` and the legacy `/api` alike
([ADR-0006](adr/0006-tokens-in-m1-accounts-in-m2.md), [ADR-0009 §4](adr/0009-public-api-v1.md)).

- **Scopes** are ordered, `read` ⊂ `write` ⊂ `admin`. Reads need `read`; ticket, comment, label, release and project
  create/update writes need `write`; export, backups, tokens, workflows, deleting a project and setting a project's
  `path` need `admin`. `/api/v1/health` (liveness and version), `/api/v1/meta`, `/api/v1/openapi.json`, `/api/meta`
  and `/api/health` need none; health's details (backups, database, exposed, warnings, warning_codes) need `read`.
- **Token-free mode** (the default on a loopback bind, while no [user account](#user-accounts-and-login-tkt-243)
  exists): a request **without** `Authorization` acts as the principal
  `local` with `admin` scope, exactly as before tokens existed. That includes every program on the machine and
  every device behind `tailscale serve` (see [operating.md, Remote access](operating.md#7-remote-access)). A
  request **with** a token is always checked, even here: a bad, revoked or expired token is `401`, never treated as
  token-free, and a read token can't write (`403`).
  - **Not through another reverse proxy** (TKT-328). A request without credentials that looks proxied is not
    `local`: it is anonymous and gets `401` with a message that says to set `LESTO_PUBLIC_URL` and make the
    first admin. "Looks proxied" means it carries any of `X-Forwarded-For`, `X-Forwarded-Host`,
    `X-Forwarded-Proto`, `X-Forwarded-Port`, `X-Forwarded-Server`, `Forwarded`, `X-Real-IP`, `Via`,
    `CF-Connecting-IP`, `True-Client-IP` (any value), or its request line is not `HTTP/1.1` (nginx's plain
    `proxy_pass` speaks HTTP/1.0). The page, health, meta and the OpenAPI document still answer.
  - **`tailscale serve` is the exception**: a proxied request whose `Host` is the tailnet name stays `local`.
    That is exactly the host of `LESTO_PUBLIC_URL` when it is a `*.ts.net` address, else any `*.ts.net` name. A
    request with `Tailscale-Funnel-Request` (Tailscale Funnel: the internet) is always refused.
  - The server log gets one `WARNING` an hour (the signal and the Host's name, never a header's value), and for
    an hour after the last refusal health lists a warning with the code `proxied_requests_refused`.
  - **What this can't catch:** a proxy that adds no such header, speaks HTTP/1.1 and rewrites `Host` to
    `127.0.0.1` or `localhost` looks exactly like a program on this machine. Setting `LESTO_PUBLIC_URL` to the
    address people open (or creating a user) is the defence; don't rely on this check.
  - A local client that sends one of those headers itself, speaks HTTP/1.0 (`curl -0`, ApacheBench `ab`), or
    reaches `127.0.0.1` through an `http_proxy` gets the same `401`: use HTTP/1.1 without them, set
    `no_proxy=127.0.0.1,localhost`, or use a token.
- **Tokens required**: `LESTO_REQUIRE_TOKEN=1`, `LESTO_AUTH=accounts`, any non-loopback bind, a public
  `LESTO_PUBLIC_URL` (TKT-296), or a user account in the database. Without a token or a login session every route but the scope-free ones answers `401` with
  `WWW-Authenticate: Bearer`. People sign in to the board with a user account
  ([User accounts and login](#user-accounts-and-login-tkt-243)); scripts, CI and agents use tokens.
- **401 vs 403**: `401 unauthenticated` for a missing (when required), malformed, unknown, revoked or expired token;
  `403 insufficient_scope` (it names the scope) for a valid token that may not do this. The legacy `/api` answers the
  same statuses in its own `{"error": "<text>"}` shape.
- **Who did it**: a service token's name is the principal on everything it does (`{"principal": "ci-nightly",
  "agent": "backend-developer", "display": "backend-developer", "service": true}`); `actor` still names the agent.
  One token per person or machine, not per agent: all agents behind one MCP server share its token.
- **Who is shown** (TKT-320): the principal is the identity, the `actor` text is a label that rides along (any
  client can send any text). Wherever a name is shown (the board's comments, history and activity feed, `lesto
  show`, `lesto activity`, the MCP tools, `display` in `/api/v1`, `author` and `actor` in the legacy `/api`) it is:

  | Stored principal | Agent sent | Shown |
  |---|---|---|
  | none (rows from before tokens) | `claude` | `claude` |
  | `local` (no users, no token: nobody to impersonate) | `software-architect` | `software-architect` |
  | `local` | none | `local` |
  | `bob` (a user, or a user's own token) | none, or `bob` | `bob` |
  | `bob` | `claude` | `bob via claude` |
  | `agents` (a service token) | `backend-developer` | `backend-developer`, with the token mark |
  | `agents` | none | `agents`, with the token mark (the legacy `/api` gives the empty text, as before) |
  | `agents` | `alice`, a user's name, or another token's | `agents via alice`, with the token mark |

  A **person's** agent can never show under a name of its choice. A **service token** is made by an admin for
  agents and scripts, so its agents keep their names, faces and portraits as on a board without accounts; the
  board adds a small ring after the name (the tooltip names the token) and `/api/v1` says `service: true`. What a
  service token can still do is name another agent's role; it cannot show as a user or as another service token.
  (The name a user gives a token of their own is only a label and plays no part.) The
  rule reads the stored values and the current users and tokens each time it answers, and nothing stored
  changes: history from before accounts keeps its names, and a user created later turns older rows that claimed
  that name into "agents via NAME". For a person, and for a service token not showing an agent, the board draws
  the face of the principal and reads no agent from the first words of a comment. Not covered: a ticket's
  creator in the legacy `/api` (`created_by`, the sent name), Telegram messages (the sent name) and the JSON
  export (the stored values).
- **A user's token** (`lesto token create NAME --scope S --user USERNAME --local`, or `user` in `POST /tokens`) acts
  as that user: the principal is the username, and on every request its scope is cut down to what the user's role
  allows, so demoting the user weakens the token and disabling the user stops it (`401`). A token without a user
  is a **service token**, as before; its name can't be a username, and a username can't be a service token's name.
  Nor can it be one of the reserved names `local`, `web`, `system` and `anonymous`, in any case (TKT-330: the
  name is the principal in history and events; `400 validation_failed` on `name`, and `lesto token create ...
  --local` refuses it). A token that already has such a name keeps working; revoke it and make one with another
  name when convenient.
- **Your own tokens** (TKT-295): every user, whatever the role, lists, creates and revokes their own tokens with
  `GET/POST /api/v1/me/tokens` and `DELETE /api/v1/me/tokens/{id}`. A new token's scope is at most the scope of the
  user's role (a viewer: `read`; a member: `write`). **Only a login session creates one**: a request that comes
  with a token gets `403 session_required`, so a leaked token can't be used to make more tokens. A token can list
  its user's tokens and revoke them, itself included. A user has at most `LESTO_MAX_TOKENS_PER_USER` (20) live
  tokens, each with its own name. **Expiry goes by the role** (TKT-318): a member or viewer must send `expires_at`,
  at most 366 days ahead (`400 validation_failed` on `expires_at` without it or past that; the web form offers 30
  days, 90 days and one year); an admin may send one at most 3650 days ahead, or none for a token that never
  expires. The rule is checked when the token is created, with the role the user has then: a token that exists
  keeps its expiry, or none, through a change of role, and what an admin creates with `POST /api/v1/tokens` (a
  service token, or a token for a user with `user`) is not limited. Admins see one user's tokens with
  `GET /api/v1/tokens?user=NAME` and revoke any token with `DELETE /api/v1/tokens/{id}`.
- **Revoked and expired tokens: the 20 most recent are kept and listed** (TKT-326). When a user creates a token
  with `POST /api/v1/me/tokens`, that user's revoked and expired tokens beyond the newest 20 (by id) are deleted in
  the same transaction, so creating and revoking in a loop can't grow the table: a user has at most 20 live tokens
  of their own making plus, right after a create, 20 dead ones. Until the user's next create, tokens revoked or
  expired since then stay listed too. This counts tokens an admin made for that user; it never touches another
  user's tokens, a live token or a service token. A refused create
  deletes nothing, and revoked or expired tokens never cause a refusal. A deleted token is gone from `GET
  /me/tokens`, `GET /tokens` and `lesto token list`, with its `last_used_at`; its secret answers `401` as before
  (the message is then `invalid token`, not `this token was revoked`), and revoking its id is `404`. The record of
  it is the change feed, which is never pruned: `account.token_created` and `account.token_revoked` keep the id,
  name, scope, user, expiry, who did it and when (admin scope). A token id is never given to another token.
- **Storage**: a token is `lsto_` plus 32 random bytes. Only its SHA-256 is stored; the secret is shown once, in the
  answer to `create`. Neither appears in lists, exports, events, health, errors or logs. Revocation and expiry take
  effect on the next request. `last_used_at` is kept in memory and written at most hourly (and at shutdown).

```bash
lesto token create ci-nightly --scope write [--expires 2027-01-31T00:00:00Z]   # prints the secret once
lesto token list
lesto token revoke 3
export LESTO_TOKEN=lsto_...      # the CLI and the MCP server send it as Authorization: Bearer (BATON_TOKEN works too)
```

To keep the secret out of shell profiles and out of `~/.claude.json`, put it in a file and name the file with
`LESTO_TOKEN_FILE` instead ([Token files](#token-files-tkt-264)).

`lesto token` talks to the API at `LESTO_URL`, so it needs an admin token, or token-free mode.

**The first token** (bootstrap): when tokens are required, no API call can make the first one. `--local` writes it
straight into this instance's database instead, the one `lesto db` uses (`LESTO_DB` / `LESTO_DATABASE_URL`, the data
dir, `config.env`), and prints the secret once on stdout:

```bash
bin/lesto token create admin --scope admin --local     # installed package: lesto token create ... --local
bin/lesto token list --local
bin/lesto token list --local --json                     # for a program: see below
bin/lesto token revoke 3 --local                       # the way back in when the last admin token is lost
```

It needs no token because it needs more than one: opening the database takes the database file or its credentials,
which is already full control of the board. It never goes over the network, works while the server runs (one short
transaction), and refuses a database that isn't at the current schema rather than creating or migrating one. Tokens
it makes are credited to `{"principal": "local", "agent": "lesto token --local"}` (`--as NAME` to change the agent).

`lesto token list --local` prints a table for people: id, name, scope, state (`live`, `expired` or `revoked`) and
the times. **`--json`** prints the same list for a program, as one JSON array of objects with `id`, `name`, `scope`,
`state`, `created_at`, `expires_at`, `revoked_at` and `last_used_at` (the times as the server stores them, or
`null`); never a secret or a hash. What a program may rely on: keys are only added, never renamed or removed, and
`state` is one of `live`, `expired`, `revoked` (a new value would be a breaking change, announced in the
CHANGELOG). A token's name can hold any text, so a program reads `--json`, never the table. This is the local
administrator's command (`--local`: root or the service account), not part of the HTTP API. `install.sh` uses it
to see whether an admin token already exists.

### Token files (TKT-264)

`LESTO_TOKEN=lsto_...` in a shell profile, or `-e LESTO_TOKEN=lsto_...` in `claude mcp add`, stores the secret in
clear text in that profile or in `~/.claude.json`. `LESTO_TOKEN_FILE` names a file that holds it instead:

```bash
mkdir -p -m 700 ~/.config/lesto
(umask 077; lesto token create agents --scope write --local > ~/.config/lesto/agents-token)
export LESTO_TOKEN_FILE=~/.config/lesto/agents-token          # the CLI
claude mcp add --scope user lesto -e LESTO_TOKEN_FILE="$HOME/.config/lesto/agents-token" -- lesto mcp
# from a clone of the repository, end that line with:  -- python3 /path/to/lesto/mcp_server.py
# on a port other than 7777, add:  -e LESTO_URL=http://127.0.0.1:7788
```

The CLI (`lesto`, `bin/lesto`) and the MCP server read it the same way:

- **`LESTO_TOKEN` wins.** When it is set and not blank the file is not opened, whatever state it is in. Otherwise
  `LESTO_TOKEN_FILE` is used. With neither set (or both blank) nothing is sent, as before (token-free mode).
  `BATON_TOKEN_FILE` works like the other pre-rename names.
- **The file** must be a regular file (not a symlink, a directory or a FIFO; a symlinked folder above it is fine),
  owned by the user running the client, with no group or other permission bits (mode `600` or `400`), and at most
  4096 bytes. The token is its first non-empty line, with surrounding whitespace removed; later lines are ignored.
  A leading `~` in the setting is expanded; give an absolute path otherwise, since `-e` values pass no shell.
- **A file that can't be used is an error, never "no token".** Missing, unreadable, a symlink, the wrong owner or
  mode, empty, or not one printable word: the CLI ends with `error: token file <path> (LESTO_TOKEN_FILE) <reason>`
  (exit status 1) before it sends anything; the MCP server starts, writes the same line to its log (stderr), and
  answers every tool call with it until the file is fixed. The message names the path and the reason, never
  anything the file holds, and the token itself is never printed or logged.
- **Rotation**: write the new token to the file (`(umask 077; lesto token create agents-2 --scope write --local >
  FILE)`), then revoke the old one. The MCP server reads the file for every request, so a running Claude session
  picks the new token up without a restart.
- The commands that open the database themselves (`token ... --local`, `user`, `db`, `restore`, `snapshot`) send
  nothing and never read the file, so the first command above works with `LESTO_TOKEN_FILE` already exported.

## User accounts and login (TKT-243)

Built-in local accounts with server-side sessions ([ADR-0017](adr/0017-user-accounts-sessions-and-roles.md)): the
API, the modes and the terminal command, then [signing in to the board](#signing-in-to-the-board-tkt-245).

**An instance with no users behaves exactly as before, unless `LESTO_AUTH=accounts` is set**, which is what
`lesto setup` writes on a service install (TKT-335). Elsewhere accounts start with the first user.

- **Roles** are instance-wide and equal the token scopes: `viewer` reads (`read`), `member` works on tickets,
  comments, labels, releases and projects (`write`), `admin` also manages users, tokens, workflows, backups and export
  (`admin`). There are no per-project roles. Agents never get accounts: `actor` stays a free-text agent name.
- **Modes**, one setting `LESTO_AUTH`:
  - `none`: token-free mode, as before (a request without credentials is `local` with `admin`). Only on a loopback
    bind and only while no user exists. It is the server's default until the first user; a service install does
    not rely on the default: its wizard writes `LESTO_AUTH=accounts` unless told "local only" (TKT-335).
  - `accounts`: every route that needs a scope needs a login session or a token. The default from the first user on
    (the server notices `lesto user add` while it runs), forced on any non-loopback bind, and what
    `LESTO_REQUIRE_TOKEN=1` means. A value other than `none` or `accounts` is treated as `accounts`, with a warning.
  - **A public address closes the instance from its first start** (TKT-296). When `LESTO_PUBLIC_URL` is set and its
    host is not loopback (`localhost`, `*.localhost`, `127.x`, `::1`, as written; names are never looked up) and
    not a Tailscale name (`*.ts.net`), the default is `accounts` even before a user exists: behind a proxy on the
    same machine every visitor arrives from 127.0.0.1. A value that is not an `http(s)://` URL counts as public.
    Until the first admin is made at the terminal, every route that needs a scope answers `401` and the login
    answers `409`. `LESTO_AUTH=none` with such an address stops the server before it binds the port. A `*.ts.net`
    address keeps the default `none` (only your tailnet arrives through Tailscale Serve; with Tailscale Funnel set
    `LESTO_AUTH=accounts`).
  - While the database can't be asked whether a user exists (PostgreSQL unreachable, a pending or failed
    migration), an instance that has ever had a user stays closed: the server and `lesto user add` leave the file
    `users-exist` in the data dir for that. Only an instance that never had a user is token-free then.
- **The first admin comes from the terminal**, never from a web page (whoever reached a new instance first would own
  it), and there is no self-registration:

  ```bash
  bin/lesto user add alice --admin --local      # asks for the password twice; installed package: lesto user add ...
  bin/lesto user add bob --local                # --role viewer|member|admin (default member), --display-name "Bob B."
  bin/lesto user add carol --must-change --local   # a one-time password, to be changed at the first login
  bin/lesto user passwd alice --local           # a locked-out admin's way back in; ends that user's sessions
  bin/lesto user passwd bob --local --revoke-tokens   # after a suspected leak: also revokes bob's API tokens
  bin/lesto user disable bob --local            # and: enable bob, list
  printf '%s\n' "$PW" | bin/lesto user add dave --password-stdin --local   # for scripts; never an argument
  ```

  `--local` writes straight into this instance's database (the one `lesto db` uses), like `lesto token --local` and
  with the same trust: it needs the database file or its credentials. It works while the server runs and refuses a
  database that isn't at the current schema. Over HTTP, admins use `GET/POST /api/v1/users` and
  `PATCH /api/v1/users/{username}`; a password an admin sets there is a one-time password unless
  `must_change_password` is false. A reset ends the user's sessions; with `revoke_tokens: true` (or
  `lesto user passwd NAME --local --revoke-tokens`) it also revokes the user's tokens in the same transaction
  (TKT-256).
- **Usernames** are ASCII letters, digits, `.`, `_` and `-`, starting with a letter or digit, at most 60 characters,
  unique without regard to case, and **never change** (the username is the principal stored with every change;
  `display_name` is the editable one). `local`, `web`, `system` and `anonymous` are reserved, for usernames and
  for the names of service tokens. **Users are never
  deleted, only disabled**: a disabled user can't sign in, their sessions end and their tokens answer `401`. The last
  active admin can't be disabled or demoted.
- **Passwords**: at least 12 characters, at most 1024 bytes, no composition rules. Stored as `hashlib.scrypt`
  (N=2^17, r=8, p=1), or PBKDF2-HMAC-SHA256 with 600,000 iterations on a Python without scrypt (one linked against
  LibreSSL). The stored string names the algorithm and its parameters (`scrypt$131072$8$1$<salt>$<hash>`), and a hash
  made with weaker ones is replaced at the next successful login. An unknown username costs the same time as a known
  one. There is no email and no self-service reset: an admin resets a password, or `lesto user passwd --local`.
  A scrypt hash can't be checked by a Python without scrypt; such a login fails and `server.log` says why.
- **Sessions**: `POST /api/v1/session` with `{username, password}` sets a cookie, `HttpOnly; SameSite=Lax; Path=/`,
  plus `Secure` and the `__Host-` name prefix when `LESTO_PUBLIC_URL` is `https://`. The cookie holds 32 random bytes;
  the database stores only their SHA-256. The session row is read on every request and never cached, so logout
  (`DELETE /api/v1/session`), a password change, disabling the user and a role change apply to the next request. A
  session ends after 14 idle days or 90 days in all. `last_seen_at` is kept in memory and written at most hourly, so a
  GET stays a read. A login always gets a new session id, and `POST /api/v1/me/password` ends every session of the
  user and gives the caller a new one.
- **One-time passwords**: while `must_change_password` is set, a session may only call `GET /api/v1/me` and
  `POST /api/v1/me/password` (and the routes that need no scope); everything else is `403`.
- **Order of checks**: an `Authorization` header is checked first and never falls back; else the session cookie; else
  token-free mode where it holds; else the request is anonymous (`401`). `GET /api/v1/me` says which it was.
- **CSRF**: a request that is authenticated by the cookie and is not a GET must carry `Sec-Fetch-Site: same-origin`
  (browsers send it) or, where that header is absent, an `Origin` that is this site's by scheme, host and port
  (TKT-258): the origin of `LESTO_PUBLIC_URL`, or a host on the [Host allow-list](#request-checks) with the
  request's own scheme and port. The port is the one in the `Host` header. The scheme is `http`; under an
  `https://` `LESTO_PUBLIC_URL` it is `https`, except for a request sent straight to a loopback name. Else
  `403 origin_not_allowed`. Requests with a Bearer token are exempt: a token is not sent by the browser on its own.
  The login itself (`POST /api/v1/session`) follows the same rule, token or not, so another site can't sign a
  browser in as its own user; a script that signs in sends `Origin: http://127.0.0.1:7777` (its server's address).
- **Login throttle** (TKT-294): failed logins (and wrong current passwords) are counted in memory only, so a restart
  resets them, under three keys. A name is counted as it was submitted, whether or not such a user exists, and the
  answer is the same: `429`, code `rate_limited`, `Retry-After`, and one message
  (`Too many sign-in attempts. Try again in 30 s.`).
  - **A username from one client address**: after 5 failures within 15 minutes that address waits 30 seconds
    before it may try that name again, doubling with each further failure, at most 15 minutes. The right password
    from that address clears it. Failures from one address never block the name from another address.
  - **A client address**: the same wait after 20 failures within 15 minutes, whatever the usernames. People who
    share an address (an office, a VPN exit, a carrier NAT) share this limit. A browser that has signed in as
    the user before (the **device cookie**, for that very name) and an address in `LESTO_LOGIN_ALLOW` are let
    past it, and their failures are not counted in it. A new device behind a blocked shared address waits (30
    seconds, doubling to 15 minutes while the failures go on), or the admin puts the office's address in
    `LESTO_LOGIN_ALLOW`.
  - **A username, from all addresses together (the slow lane)**: while more than 10 failures for one name lie
    within the last 60 seconds, a further try for it waits until 10 seconds after the latest of them, and
    `Retry-After` says how long that is (at most 10). This never doubles and never locks the name; it holds
    guessing at one name to no more than about 16 passwords a minute. While someone keeps the guessing up, a
    try from a new device is refused almost every time; 10 seconds after the last wrong guess nobody waits. The
    same two kinds of caller skip it: a browser that has signed in as that user before, and an address in
    `LESTO_LOGIN_ALLOW`. Nobody skips the first key.
  - **The device cookie** (`lesto_dev`; `__Host-lesto_dev` and `Secure` under an https `LESTO_PUBLIC_URL`) is set
    at every successful login and kept for 400 days, also across a logout. It holds the username, a time and an
    HMAC made with the key in `device.key` in the data dir (32 random bytes, mode 600, made at the first login,
    not part of any snapshot). It is not a login: its only effect is skipping the slow lane and the address
    limit, for the username it was issued to and no other. A cookie that is not valid (forged, older than 400
    days, another name's) counts as none, and the answer is the same as without one. Delete `device.key` and
    every device cookie stops counting; the next login makes a new key.
  - The client address is the connection's, or the rightmost `X-Forwarded-For` entry that is not a trusted proxy
    when the connection comes from one (`LESTO_TRUSTED_PROXIES`, default loopback: Tailscale Serve and a reverse
    proxy on the same machine). A header from anyone else is ignored.
  - A failed login is logged with the username of a real account, or the first two characters of an unknown one;
    never with a password. When a key reaches its limit the log gets one `login burst: ...` line (at most one per
    key per 15 minutes and 20 an hour in all).
- **What is stored where**: password hashes and session hashes are in the database, so **a snapshot (and the
  mirror's database copy) is as sensitive as the database**. They are in no API response, not in `GET /export`, not
  in the mirror's JSON export, not in events and not in `server.log`.
- **Security events (TKT-248)**: account changes are in the change feed as `account.*` events, for the admin
  scope only: `account.user_created`, `account.user_updated`, `account.password_reset`, `account.password_changed`,
  `account.token_created`, `account.token_revoked`, `account.sessions_revoked` and `account.login_burst`. Each has
  the acting principal (`local` for the `--local` terminal commands; none for a login burst) and a `user`, `token`
  or `address` subject, e.g. `GET /api/v1/events?subject=user:alice`. A token is named by id, name and scope, a
  session by a count. A login burst is written when failed logins reach a throttle limit, at most once per
  username or address in 15 minutes and 20 an hour, and holds the client address.
- **After a restore, everyone signs in again.** Wherever the event epoch is rotated (the startup auto-restore,
  `lesto restore`, `lesto db copy`, a rollback the server detects), every session is deleted in the same step,
  before the first request: a snapshot must not bring back a session that was logged out, or keep one for a user
  disabled since. Users and tokens do come back as they were when the snapshot was taken: review both after a
  restore (`lesto user list --local`, `lesto token list --local`).

### Signing in to the board (TKT-245)

Once a user exists, the board asks for a login. On an instance without users nothing below shows: the board is as
it was, and its changes are still recorded with the agent `web`.

- **The login page** is `static/login.html` (script: `static/js/login.js`), a static file under the same CSP as the
  board, served without a session. The board's first request is `GET /api/v1/me`; on `401` (no session, an ended one,
  a disabled user, at any later request too) it goes to the login page and comes back to the project that was open.
  Only a project key travels in the address (`/static/login.html#KEY`), never a URL.
- **Wrong name, wrong password and a disabled account** read the same. After repeated failures the page shows the
  server's wait (the [login throttle](#user-accounts-and-login-tkt-243)). There is no sign-up and no reset by email:
  an admin resets a password, or `lesto user passwd NAME --local`.
- **A one-time password** (a new user, or after a reset) must be replaced before anything else: the login page asks
  for a new one right after the sign-in, and a board opened with such a session goes back there.
- **The account menu** (the initials in the board's header and at the foot of the sidebar) shows the name, the
  username and the role, and has **Change password** (the other devices of that user are signed out; this one
  stays) and **Sign out**.
- **A signed-in person's change has no agent**: it is stored as `principal` = the username, `agent` = null, and the
  activity feed shows the username. Their own changes never count as unread for them, and neither does what
  their own tokens did, whatever agent name it carries ("bob via claude"): the feed's filter and its unread
  count go by the principal ([Who is shown](#api-tokens-tkt-84)).
- **The page offers what the role may do** (the server refuses the rest in any case):

  | Role | The board |
  |---|---|
  | `viewer` | reads everything: no Create, no drag, no release; tickets and project settings open read-only |
  | `member` | tickets, comments, labels, releases, archiving, new projects; not a project's path or workflow, not deleting it, not the Workflows editor |
  | `admin` | everything |

  A role or name changed by an admin reaches an open page within 30 seconds.
- **Nothing is cached**: the login page, the scripts and every API answer are `Cache-Control: no-store`, and the web
  app registers no service worker.

Adding users, changing roles and resetting passwords from the board is TKT-246; until then it is the terminal
command above or the API.

## Listening off-loopback (TKT-57)

A `LESTO_HOST` that is not a loopback address (`0.0.0.0`, `::`, a LAN IP, a name that resolves off-loopback) puts
the API on your network. There it always requires [API tokens](#api-tokens-tkt-84) and the web board a
[login](#signing-in-to-the-board-tkt-245), and nothing encrypts the connection, so the server refuses to start
unless you also set `LESTO_ALLOW_REMOTE=1`. With the flag it starts, prints a
multi-line `WARNING` block to stdout (`server.log` under a service), and `/api/health` (with a token: its details
need `read`) reports `"exposed": true`. The [Host allow-list](#request-checks) still applies: on `0.0.0.0` add the
names or IPs people will type to `LESTO_ALLOWED_HOSTS`. Tailscale Serve and a reverse proxy need neither: they
connect to 127.0.0.1 ([operating.md, Remote access](operating.md#7-remote-access)).

## Request checks

These keep other web pages in your browser out, with or without user accounts (TKT-51):

- **Host allow-list** on every request, pages and API alike, so a DNS-rebinding site can't read the board. Always
  allowed: `localhost`, `127.0.0.1`, `[::1]`, this machine's hostname (with and without `.local`), `LESTO_HOST` and
  the host of `LESTO_PUBLIC_URL` (TKT-296).
  Add more with `LESTO_ALLOWED_HOSTS` (comma-separated; `*.example.com` matches subdomains). Setting it replaces the
  default `*.ts.net`, which covers the `tailscale serve` URL because Tailscale forwards the tailnet name as the Host.
  With a public `LESTO_PUBLIC_URL` the default is empty instead: such a server answers its own name only.
  To narrow it to one machine: `LESTO_ALLOWED_HOSTS=<live-host>.<tailnet>.ts.net`. Anything else gets 403.
- **Writes** (POST/PATCH/DELETE) need `Content-Type: application/json` (else 415), so a cross-site form can't post.
  If the browser sends an `Origin`, its host must pass the same allow-list (else 403). The web UI, the CLI and the
  MCP server already send JSON; curl needs `-H 'Content-Type: application/json'`.
- **Security headers** on every response (TKT-56): a Content-Security-Policy that allows only this origin (scripts
  and style sheets are `'self'` only: the page loads `static/boot.js`, the modules under `static/js/` and
  `static/app.css`, TKT-129, TKT-133; `style=""` attributes stay allowed), `frame-ancestors 'none'` plus
  `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: same-origin`. So the page uses no
  inline `onclick=""` handlers, and its fonts are self-hosted in `static/fonts/` (TKT-58). Every answer, of the API
  and of the page, also carries `Cache-Control: no-store`, so no browser or proxy keeps a board's data. With an
  `https://` `LESTO_PUBLIC_URL` every answer carries `Strict-Transport-Security: max-age=31536000` (this host only,
  no `includeSubDomains`; TKT-244).

## Request limits

So one request can't fill memory or the disk, and bloat doesn't reach every snapshot and the mirror (TKT-54;
constants `MAX_BODY_BYTES`, `FIELD_LIMITS`, `MAX_LABEL` and `MAX_LABELS` in `server.py`):

- **Body**: at most 1 MB, checked from `Content-Length` before anything is read; larger → 413.
  POST and PATCH must send `Content-Length` (every normal client does, `0` for an empty body) and chunked bodies
  aren't accepted → 411; a malformed length → 400.
- **Fields** (characters, else 400 naming the field): `title` 300; `description`, comment `body` and `comment` 64 KB
  (65,536); `name` 200; `path` 1024; `assignee`, `actor`, `author`, `created_by` 100; each label 64, at most 50 labels
  per ticket (also the `to` of a label rename). Existing tickets with longer values are untouched until edited.
- **Slow clients** (TKT-244): the server has one thread per connection. A connection that sends nothing for
  `LESTO_REQUEST_TIMEOUT_SECONDS` (30), whether before its request, in the middle of its headers or in the middle of
  its body, is closed without an answer, and so is one that stops taking the answer. Nothing is written for half a
  body.
- **Connections**: at most `LESTO_MAX_CONNECTIONS` (100) are served at once. Past that a connection gets
  `503` with `Retry-After: 1` straight away and `server.log` says so. Up to 128 connections that arrive faster than
  the server takes them wait in the listen queue (fewer where the operating system's own limit is lower) instead of
  being reset (TKT-266). These two limits keep a stalled or careless
  client from using up the server; they are not protection against a deliberate flood. An instance that faces the
  internet belongs behind a reverse proxy.

### Rate limits (TKT-111)

One runaway script or agent must not make the board slow for everyone, so the API counts requests
([ADR-0009 §10](adr/0009-public-api-v1.md#10-rate-limits-m2-reserved-now)). The counters are in memory only: nothing is written,
no table exists for them, and a restart resets them.

| Counted for | Setting | Default a minute | At once (burst) |
|---|---|---|---|
| each token or signed-in user, `GET` and `HEAD` | `LESTO_RATE_READ` | 1200 | 120 |
| each token or signed-in user, every other method | `LESTO_RATE_WRITE` | 300 | 30 |
| each client address, all requests | `LESTO_RATE_ADDR` | 6000 | 600 |

- **`HEAD`** (TKT-319) is answered on `/api/v1` only: the status and headers of the `GET` of the same path,
  `Content-Length` included, without the body, and counted as one read like that `GET` (so it needs the same token
  or login). A monitor or a proxy health check may use `HEAD /api/v1/health`, which needs no token and is never
  limited. The legacy `/api` and the static files (the board's pages) do not answer `HEAD`: `501`.
- **How it counts**: each counter is a bucket that holds a burst of one tenth of the minute number (at least 10)
  and refills steadily, 1200 a minute being 20 a second. A client may send the burst at once and then the steady
  rate. All tokens and sessions of one user share that user's two buckets; a service token has its own, under its
  name. `/api/v1` and the legacy `/api` count into the same buckets.
- **Over the limit**: `429` with `Retry-After` (whole seconds, at least 1) and nothing done. On `/api/v1` the body
  is the error envelope with code `rate_limited` and a message such as `rate limit reached for write requests (300
  a minute); try again in 2 s`; on the legacy `/api` it is `{"error": "<the same message>"}`. A refused request
  costs nothing, so waiting `Retry-After` seconds is always enough. A `429` is never stored under an
  `Idempotency-Key`: the same key works after the wait.
- **Headers**: every answer to a counted request carries `RateLimit-Limit` (the minute number),
  `RateLimit-Remaining` (requests the bucket takes right now) and `RateLimit-Reset` (seconds until it is full),
  all whole numbers. They describe the caller's read or write bucket, or the address bucket when the request had
  no valid token or session.
- **The client address** is the connection's, or behind a trusted proxy (`LESTO_TRUSTED_PROXIES`, default
  loopback) the address the proxy reports in `X-Forwarded-For`; a header from anyone else is ignored, exactly as
  for the login throttle. The address is counted before the token is looked up, so a flood of wrong tokens stops
  at a `429` without reaching the database. The default is high on purpose: a whole office can sit behind one
  address. A reverse proxy must pass `X-Forwarded-For`, or all its clients count as one address.
- **Never limited**: `GET /api/v1/health` and `/api/health`; the page and its static files; and, in token-free mode
  on loopback, the `local` caller (a request from this machine that presents no token and no session cookie is not
  counted by address either). The board's own polling, about 3 to 15 reads every 5 seconds a tab, stays far below
  the read limit.
- **A login** (`POST /api/v1/session`) counts against the address only; failed logins have their own
  [throttle](#user-accounts-and-login-tkt-243), whose `429` carries `Retry-After` but no `RateLimit-*` headers.
- **Settings**: a whole number a minute, `0` for no limit of that kind, `LESTO_RATE_LIMIT=off` for none at all.
  A value that can't be read keeps the default and `server.log` warns at startup. There are no limits per token
  yet: a shared token that serves many agents has the one write budget, so raise `LESTO_RATE_WRITE` if its agents
  see `429`.
- **Clients**: `lesto` and the MCP server don't retry a `429`; they show the message with the wait.

## The board

**Releases**: `release` moves a project's Done tickets to Released under one name (default: today's date,
e.g. `2026-11-06`; a second release that day becomes `2026-11-06.2`). Each ticket records its `release`, and the
board's Released column is grouped by release, newest first. On the board use **Release…** in the Done column header.

**Blocked by**: tickets take `blocked_by: [keys]`; a ticket is *blocked* while any blocker isn't done/released
(CLI: `lesto edit DEMO-5 --blocked-by DEMO-2,DEMO-3`).

**Labels** match regardless of case: a new label takes the spelling already used in the project. On the board the
label filter is searchable and multi-select (all ticked must match); **Manage…** (or ⚙ → Labels…) renames, merges
and removes.

**Look ("Night Shift")**: one dark theme. Amber marks only live work, meaning an agent is on it now (In Progress, In
Review or In Test): the card gets an amber edge, and the face gets a dot. The crew bar under the title lists the
project's named agents and what each is on. Click one to show only their tickets, and click again to show everyone.

**Activity**: the clock button on the board opens a feed of changes and comments (this project or all), grouped
per ticket; a badge counts changes by others since you last opened it, and changed cards get a dot.

**Faces**: each assignee gets a drawn portrait of an imaginary person, generated from the name. The role comes from
the name too (`qa-automation-engineer`, `backend-developer`, `senior-uiux-designer`, `claude`...) and shows as shirt
colour plus a corner badge from 30px; teammates with the same role never share a look. ⚙ → "Show initials instead of
faces" switches back (per browser). With a mouse, hovering a face shows a 56px portrait with role and open work.
Agents' own names are read from the project's Claude Code agent files (`<path>/.claude/agents/*.md`,
"Your name is **Jennifer**" or a description starting "Jennifer — ..."), so cards show Jennifer while the assignee
stays `senior-developer-a`. Search matches agent names and role names too; `@jen` matches only the assignee. Comments
and the activity feed credit the agent a comment opens with ("Marcus (backend-developer), ...", "**Dev A review ...")
when it was stored under a generic author such as `claude`. That holds for a board without accounts and for agents
that write through a service token; a change made with a login or a person's own token shows that user's name
first and face ([Who is shown](#api-tokens-tkt-84)). Faces match the name: masculine for Viktor, feminine for
Priya, neutral for names that could be either (Quinn) and for real people; set `look: masculine`, `feminine` or
`neutral` in an agent file's frontmatter to choose. An assignee can carry a personal name, alone (`Maya`) or with a
role (`Maya (qa-manual-engineer)`); cards then show the name next to the face. Plain role slugs such as
`senior-developer-a` stay face-only.

**Portrait photos** (optional): a name with `<name>.jpg` (192px) and `<name>-bust.jpg` (384px) in the faces folder
shows the photo instead of the drawn face. The folder is `static/faces/` (create it; Lesto ships without one) unless `LESTO_FACES_DIR` names another one
(relative to the data dir, e.g. `faces` in `config.env`). Set it to `off` for no photos. Without photos every face
is the drawn one. No photos are bundled with Lesto (TKT-59).

**Portraits need a login once the instance has accounts** (TKT-327). Where a login or a token is required (a user
exists, `LESTO_AUTH=accounts`, `LESTO_REQUIRE_TOKEN=1`, a non-loopback bind or a public `LESTO_PUBLIC_URL`):
- `GET /static/faces/<name>.jpg` needs the session cookie (the browser sends it for the board's own images) or
  `Authorization: Bearer <token>`; any role and any token scope will do. Without either it answers `401`
  `{"error": "sign in to see portraits"}` for every name, with or without a portrait, so the names can't be
  probed. A session that still holds a one-time password gets `403`. With credentials an unknown name is `404`,
  as before. A served portrait carries `Cache-Control: private, max-age=3600`, `Vary: Cookie, Authorization` and
  `Cross-Origin-Resource-Policy: same-origin`: a browser may keep it for an hour, a shared cache may not, and
  another site's page can't embed it.
- `GET /api/v1/meta` and `GET /api/meta` still answer everyone, with the same keys, but for a caller without
  credentials (and for a one-time-password session) the list of names with a portrait (`ui.photos`; legacy
  `photos`) and the workflows' status labels (`ui.status_labels`; legacy `status_labels`) are empty. The version,
  the build and the built-in enums stay public.
- The login page uses neither. The rest of `/static/` (the app itself) needs no login, as before.

In token-free mode (no user account, a loopback bind) nothing changes: portraits and both lists answer without
credentials, with `Cache-Control: no-store`.

**As an app**: Lesto is an installable web app (`/manifest.webmanifest`). On iPhone: open it in Safari, Share → Add
to Home Screen. In Chrome or Edge on a laptop: the install icon in the address bar. It opens in its own window
without browser bars. It updates itself: the server stamps the app's files (`build` in `/api/meta` and
`/api/health`); an open page checks it every 30 s and whenever the app comes back to the foreground, and reloads
when it changes. If you are in the middle of something (a ticket open, typing, a search, dragging) it waits and
shows "Lesto has been updated · Reload" instead, then reloads by itself once you're done. The home-screen *icon* is
copied by iOS when you add the app, so a new logo only shows after removing and re-adding it.

## Workflows

A workflow is a project's ticket life: its statuses, their order, colors and kinds. Open **Workflows** in the
sidebar to create, edit, duplicate or delete them. A project picks its workflow when it is created or later in
Project settings; "create new" there steps out to the editor and comes back with what you typed.

- **Default** is built in: `Backlog → In Progress → In Review → In Test → Done → Released`. It can't be edited or
  deleted, every project can see it, and it can be duplicated.
- **Kinds:** waiting, being worked on (amber, time in status), finished (complete, unblocks others). One "ready to
  release" plus one "released" status switch on the Release button; without them a workflow has no release step.
  A `Blocked` column (kind waiting) for work that waits on something outside the code is a typical addition: the
  Lesto project's own workflow is the default plus `Blocked`.
- **Moves are free:** a ticket can go between any two statuses. New tickets start in the first one.
- **Visibility:** all projects, or only chosen ones. A project only lists and can only attach workflows it may see.
  A project created on a restricted workflow gets access to it. A workflow can't be hidden from a project using it.
- **Renaming a status never touches tickets.** Removing a status that holds tickets, or moving a project to a
  workflow without one, asks where those tickets go; each move is in the ticket's history.

Without user accounts anyone who can open Lesto can administer workflows; with them, only an admin (the Workflows
button and a project's workflow switch are the admins'). Agents get no MCP tools for it, and projects created through
MCP or the CLI start on Default.

## CLI

`lesto` (installed package) and `bin/lesto` (checkout) are the same client; `lesto --help` lists every command.
From a checkout you can link it onto your PATH: `ln -s /path/to/lesto/bin/lesto /usr/local/bin/lesto`.

```bash
lesto projects
lesto project-add DEMO "Demo project"
lesto board DEMO
lesto add DEMO "Fix invoice PDF" --type bug --priority high --labels orders
lesto mv DEMO-12 in_review -m "PR #45"
lesto show DEMO-12
lesto release DEMO v0.2 -m "deployed"   # Done -> Released as release v0.2 (--only DEMO-3,DEMO-7 for a subset)
lesto release-rm DEMO v0.1-rc           # delete a release no ticket uses any more
lesto activity DEMO
lesto snippet DEMO                      # a CLAUDE.md block for the project's agents
lesto --as backend-developer mv DEMO-12 in_test   # credit the change to an agent
lesto person add Maya --chat <chat id> --alias maya-cli --project DEMO   # Telegram notifications (admin)
lesto person list | lesto person rm Maya | lesto person deliveries Maya
lesto person test Maya                  # one real Telegram message, to check the chat id
lesto owners set DEMO Maya Noor         # who owns DEMO (replaces the list); lesto owners list DEMO
lesto user add alice --admin --local    # user accounts, straight into the database (the first admin; TKT-243)
```

Settings: `LESTO_URL` (default `http://127.0.0.1:7777`), `LESTO_ACTOR`, and `LESTO_TOKEN` or `LESTO_TOKEN_FILE`
(a file that holds the token; `LESTO_TOKEN` wins when both are set: [Token files](#token-files-tkt-264)).

## Legacy HTTP API

**`/api/v1`** is the versioned API (TKT-104, TKT-105): one error envelope with stable codes, cursor pagination on
every list, strict parameters, `{principal, agent}` attribution, `version` on resources and a change event for every
write. The reference is [`api/openapi-v1.json`](api/openapi-v1.json) (also served at `GET /api/v1/openapi.json`);
the overview is [api-v1.md](api-v1.md), the design [ADR-0009](adr/0009-public-api-v1.md); what may change and how
much notice you get is the [compatibility and deprecation policy](api/deprecation-policy.md), and every change is in
the [API changelog](api/CHANGELOG.md). Recipes: [integration-guide.md](integration-guide.md).

The unversioned `/api/...` routes below are **frozen and deprecated**: same shapes as always, plus `Deprecation`,
`Link: </api/v1/...>; rel="successor-version"` and, once dated, `Sunset` headers. They are removed in the first minor
release after the public launch; move scripts to `/api/v1`.

| Method | Path | |
|---|---|---|
| GET | `/api/projects` | list (with per-status counts) |
| POST | `/api/projects` | `{key, name, description?, path?, workflow?}` |
| GET/PATCH/DELETE | `/api/projects/{KEY}` | |
| GET | `/api/projects/{KEY}/board` | tickets grouped by status, plus `releases` (newest first) |
| GET/POST | `/api/workflows` | `?project=KEY` lists what that project may see; POST `{name, statuses, description?, visibility?, projects?}` |
| PATCH/DELETE | `/api/workflows/{id}` | PATCH also takes `mapping {old status: new status}`; `actor` |
| POST | `/api/projects/{KEY}/workflow` | `{workflow, mapping?, actor?}`: switch a project's workflow |
| POST | `/api/projects/{KEY}/release` | `{name?, keys?, comment?, actor?}`: Done → Released as one release |
| GET | `/api/projects/{KEY}/tickets` | filters: `status`, `type`, `priority`, `assignee`, `label` (repeatable, AND, any case), `q` |
| GET | `/api/projects/{KEY}/labels` | labels with counts |
| POST | `/api/projects/{KEY}/labels/rename` | `{from, to, actor?}`: rename on every ticket; onto an existing label = merge; `to: ""` removes |
| POST | `/api/projects/{KEY}/tickets` | `{title, description?, status?, type?, priority?, assignee?, labels?, parent?, actor?}` |
| GET/PATCH/DELETE | `/api/tickets/{KEY-N}` | PATCH accepts any ticket field + `comment` + `actor` |
| POST | `/api/tickets/{KEY-N}/comments` | `{body, author?}` |
| GET | `/api/activity` | changes + comments, newest first: `?project=KEY&actor=a&since=ISO&limit=50` (max 500) |
| GET/POST | `/api/backups` | list / take snapshot |
| GET | `/api/export` | full JSON dump |
| GET | `/api/health` | |

Both APIs take `Authorization: Bearer <token>` ([API tokens](#api-tokens-tkt-84)); `/api/v1/tokens` (GET, POST,
DELETE `/{id}`) manages them with the `admin` scope, and `/api/v1/me/tokens` is every user's own.

Types: story, task, bug, epic, chore. Priorities: lowest, low, medium, high, highest.
Status aliases accepted: `todo`, `wip`, `review`, `qa`/`testing`, `shipped`.

```bash
curl -s localhost:7777/api/projects/DEMO/board
curl -s -XPOST localhost:7777/api/projects/DEMO/tickets -H 'Content-Type: application/json' -d '{"title":"New thing","type":"story"}'
curl -s -XPATCH localhost:7777/api/tickets/DEMO-12 -H 'Content-Type: application/json' -d '{"status":"in_test","comment":"deployed to staging","actor":"ci"}'
```

## Renamed from Baton

Lesto was called Baton, and before that "Ticketing". Old names keep working (TKT-99, TKT-15,
[ADR-0008](adr/0008-rename-to-lesto.md)): the `baton` and `tk` commands, `BATON_*` and `TICKETING_*` settings (a
`LESTO_*` one wins when both are set), an MCP registration named `baton`, `data/baton.db` and `data/ticketing.db`
(renamed to `data/lesto.db` on the first start), `baton-*` and `ticketing-*` snapshots, and the mirror's
`baton-latest.db` as a recovery source. An existing install keeps running after `bin/restart`, with nothing to do by
hand. On the first start of the new code:

- `data/baton.db` (with its `-wal` and `-shm`) is renamed to `data/lesto.db` before the integrity check, so the
  live DB is adopted, not restored over. Only the default location: an explicit `LESTO_DB`/`BATON_DB` is used as is.
- New snapshots are `backups/lesto-*.db`. Old `baton-*` and `ticketing-*` snapshots stay in the same tiered
  retention (sorted by their timestamp, not their name) and remain recovery sources.
- The mirror gets `lesto-latest.{db,json}` and `daily/lesto-*.{db,json}`. The old `baton-latest.{db,json}` are
  deleted once the new ones are written, so a stale "latest" can't be picked by hand; the old daily copies stay
  until they are 90 days old. Recovery still accepts `baton-latest.db` and old daily copies.
- `config.env` keeps working unchanged (`BATON_MIRROR_DIR` is still read).
- The board's per-browser settings move from `baton.*` to `lesto.*` localStorage keys on first read.
- An MCP registration named `baton` keeps working: same server, tools `mcp__baton__*`. To switch, once:
  `claude mcp remove --scope user baton`, register `lesto` ([mcp.md](mcp.md)), and update any `mcp__baton__`
  references in agent files.
- Service names: a new checkout install is `com.lesto.checkout` / `lesto-checkout.service`; one installed before keeps
  `com.baton.server` / `baton.service`. `.venv/.baton-setup.json` keeps its name too.
