# Changelog

All notable changes to Lesto are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and Lesto uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html). The version lives in the `VERSION` file.

Every release has an **Upgrading** section: what to run, in which order, and what to watch when you move an existing
install to it. Changes to the public HTTP API (`/api/v1`) are also listed, in more detail, in the
[API changelog](docs/api/CHANGELOG.md).

Versions 0.1.0 and 0.2.0 predate the public repository, which has no tags for them: their headings link to this
page.


## [Unreleased]

## [0.6.11] - 2026-12-29

### Security
- **The systemd service no longer lets root open the log file by name** (TKT-314). **Affected: every install made
  with `install.sh` on Linux (a systemd service), up to and including 0.6.10.** Not affected: checkouts and
  pipx/pip installs (no root process involved), and macOS as far as launchd's published source shows (it opens
  the log as the service account; not verified on a current macOS). The unit had `StandardOutput=append:/var/log/lesto/server.log`. systemd opens that path as
  root, following symbolic links and creating a missing file, and `/var/log/lesto` belongs to the service account
  `lesto` (the server rotates its own log). **What an attacker needs:** control of the `lesto` account, for
  example through a flaw in the server; no action by an admin. They put a link at `server.log`, end the process,
  and at the automatic restart five seconds later root appends the service's output to the file the link names
  (or creates it): a root-owned append, of the service's output, to a file of the attacker's choice, which is a
  path to root. **Now** the unit sends stdout and stderr to the
  journal, and the server opens `server.log` itself, as `lesto`, refusing links (`O_NOFOLLOW`) and anything that
  is not a regular file; its log rotation does the same. If it cannot open the file it says so in the journal,
  logs there and starts all the same. Not yet run under a real systemd (no Linux VM, TKT-298); the tests cover
  the unit text and the server's side.
- **`install.sh` no longer follows a symbolic link in the log directory** (TKT-313). `/var/log/lesto` belongs to
  the service account, and until now the installer, running as root, created `server.log` there by name and gave
  it to the service account. A link named `server.log` that led nowhere was followed: root created the file it
  pointed at, anywhere on the machine, and handed it to the service account. **Affected:** every Linux install
  made or upgraded with `install.sh` up to and including 0.6.10. **What an attacker needs:** control of the
  service account `lesto` first (a compromised server process, for example), and then an administrator running
  `install.sh` (every upgrade and repair does); with both, the service account could become root. A local user
  without the service account cannot use it (the directory is `0750 lesto`), and nothing is exploitable over
  the network by itself. **Now:** `install.sh` refuses, before it changes anything, when `server.log` is a link
  or anything else than a regular file, and names the path; it creates the file without following links and sets
  its owner on the open file, never by name; an existing log is left as it is. A link is refused and not
  replaced, so that you see it: Lesto never puts one there. Also hardened: the admin token file of an unattended
  install is created exclusively and written through its open descriptor (a `LESTO_SETUP_TOKEN_FILE` that is a
  link leading nowhere is no longer written through), and the "last lines of the log" of a failed install are
  not read through a link.

### Upgrading
- **Security fix for the systemd service (TKT-314): upgrading with the new zip is the fix.** `install.sh` rewrites
  `/etc/systemd/system/lesto.service`, reloads systemd and restarts the service, as on every upgrade. Check
  afterwards: `systemctl show lesto -p StandardOutput -p StandardError` says `journal` twice, and
  `sudo journalctl -u lesto -n 5` ends with `Lesto logs to /var/log/lesto/server.log from here on`. You keep
  reading `/var/log/lesto/server.log`; `sudo journalctl -u lesto` now also shows why a service did not start
  when the file has nothing new. If the journal says `cannot open the log file`, see
  [operating.md, section 3](docs/operating.md#3-logs) (usually a `server.log` owned by root: `sudo rm` it and
  restart). A unit you edited by hand keeps the marker in its first line and is replaced too; put your changes
  in a drop-in (`sudo systemctl edit lesto`) instead.
- **If you cannot upgrade yet** (TKT-314), close the hole on the installed version with a drop-in, then restart:
  `sudo mkdir -p /etc/systemd/system/lesto.service.d`, then
  `printf '[Service]\nStandardOutput=journal\nStandardError=journal\n' | sudo tee /etc/systemd/system/lesto.service.d/10-journal.conf`,
  then `sudo systemctl daemon-reload && sudo systemctl restart lesto`. That version then logs only to the journal
  (`sudo journalctl -u lesto`) until you upgrade.
- **After a rollback to 0.6.10 or older the hole is open again** (TKT-314): a rollback, by hand or the automatic
  one of `install.sh` when the new version does not become healthy, restores the old unit with its `append:`
  lines. The drop-in above survives a rollback; keep it, or apply it again, until an upgrade succeeds.
  `install.sh` says so when it rolls back.
- **Security fix for `install.sh` (TKT-313): upgrading with the new zip is the fix.** Run the `install.sh` of
  this version, as for every upgrade; nothing else changes, no schema change. Check an existing install first,
  or at any time: `sudo ls -l /var/log/lesto/server.log` must show a regular file (the line starts with `-`,
  owner `lesto`), not a link (`l`, with `->`). If it is a link, something that runs as `lesto` put it there:
  look at where it points and whether that file exists and since when, remove the link
  (`sudo rm /var/log/lesto/server.log`) and treat the service account as compromised. The new `install.sh`
  stops with exit 2 and this path in its message if it finds one, before it stops the running service.

## [0.6.10] - 2026-12-26

### Added
- **MCP tools say what they do before they are called** (TKT-292). Each of the 18 tools in `tools/list` now carries
  an `annotations` object with the four MCP hints as explicit booleans: `readOnlyHint`, `destructiveHint`,
  `idempotentHint` and `openWorldHint`. A host can show a read as a read and warn before `delete_ticket`,
  `delete_release`, `rename_label` or `update_project`. `openWorldHint` is `false` everywhere: the tools talk to
  your Lesto board only. The table is in [docs/mcp.md](docs/mcp.md#tool-annotations). The hints describe the
  tools; they don't change what a token may do.

### Changed
- **The docs say which files Lesto touches outside its data folder, and why** (TKT-293). A code scanner flagged
  the read of `/etc/lesto/config.env` as a "sensitive path". It is the settings file of an install made by
  `install.sh` (mode 0644, no secret; a PostgreSQL password is in `/etc/lesto/db-password`, mode 0600, and is read
  only when `LESTO_DB_PASSWORD_FILE` names it). The server reads it only when `LESTO_CONFIG_FILE` names it, as
  the installed service does; `lesto service status` reads the port and the bind address from it. README has a
  short list under **Contributing and security**, and `docs/reference.md` has every path under
  **Files outside the data folder**. No code changed. The README also shows the M8ven Verified badge under the logo.

### Upgrading
- Nothing to do. An MCP client picks the hints up the next time it starts the server; the rest is docs.

## [0.6.9] - 2026-12-23

### Added
- **Issue forms in the public repository** (TKT-289): `.github/ISSUE_TEMPLATE/` has a form for a bug, a feature
  request and an install that fails. They ask for the version (`lesto --version`), how Lesto is installed, the OS and
  how the server was started, and warn to remove tokens and personal data from pasted logs. The chooser sends
  questions to Discussions (Q&A) and vulnerabilities to private reporting; blank issues are off.
- **README: an install route that needs neither pipx nor uv** (TKT-289):
  `python3 -m venv ~/lesto-venv && ~/lesto-venv/bin/pip install lesto && ~/lesto-venv/bin/lesto serve`, next to the
  pipx and uvx lines (also in `docs/reference.md`). On Debian or Ubuntu it needs `python3-venv`.

### Fixed
- **README, Status:** "published packages" is no longer listed as not built; the package is on PyPI since 0.6.6
  (TKT-289).

### Changed
- **ADR-0012 (CI/CD on a local Jenkins) is no longer in the public repository** (TKT-288). It recorded the
  maintainer's retired CI machine and was superseded by ADR-0014; the ADR index keeps its number, title and status
  without a link. Two docs lost a line about the maintainer's own setup. **Upgrading:** nothing to do.
- **The provenance note in `static/faces/` is no longer in the public repository** (TKT-290). It was the
  maintainer's record of portrait photos that were removed long ago; Lesto ships no photos and draws every face.
  The reference no longer points at the file. **Upgrading:** nothing to do.

### Upgrading
- Nothing to do: docs, issue forms and test-runner changes only.

## [0.6.8] - 2026-12-23

### Fixed
- **The Claude Code setup command fits how Lesto is installed** (TKT-285, user feedback). The board's
  **Help › Connect an agent** told everyone to run `claude mcp add ... -- lesto mcp`, which fails for a clone of the
  repository: it has no `lesto` command. The server now reports how it is installed (`ui.mcp` in `GET /api/v1/meta`),
  and the guide shows `-- python3` with the full path of the clone's `mcp_server.py` for a clone and `-- lesto mcp` for a package or the
  release installer. A board that can't tell (an older server) shows both, each with a line saying when it applies.
  README and `docs/mcp.md` show both commands side by side, for Claude Code and for the JSON clients (Claude
  Desktop, Cursor, VS Code). **Upgrading:** if `claude mcp list` shows `Failed to connect` for `lesto` on a clone,
  run `claude mcp remove --scope user lesto` and register the line the board shows.
- **`bin/restart` works when the checkout path is typed in another letter case** (TKT-269, macOS). On a disk that
  ignores case, `LESTO/bin/restart` for a checkout in `lesto` said "no server of this checkout is running" and
  stopped nothing, although the server was this checkout's. `bin/restart`, `bin/restore` and `bin/install-service` now ask whether
  two paths are the same folder instead of comparing their text, so a path in another letter case is this
  checkout, and a server or service of another checkout is still left alone. **Upgrading:** nothing to do.
- **`bin/start` in a Linux desktop terminal answers a busy port at once** (TKT-280). A terminal that a systemd user
  unit started (GNOME Terminal, a tmux from a user service) passes systemd's `INVOCATION_ID` on to everything in it,
  and the server read that as "I am a service": a second `bin/start` or `lesto serve` there waited 60 s before saying
  the port was busy or the data dir was in use. The terminal now decides first. Only a systemd unit's own
  process (`SYSTEMD_EXEC_PID`), or a start with no terminal, keeps the 60 s back-off. **Upgrading:** nothing to do.

### Upgrading
- **Checkout installs:** `git pull --ff-only`, then restart. If `claude mcp list` shows `Failed to connect` for `lesto`, see
  the note under Fixed. Package installs: `pipx upgrade lesto`.

## [0.6.7] - 2026-12-22

### Changed
- **Docs: install from PyPI** (TKT-282). Lesto 0.6.6 is the first release on [PyPI](https://pypi.org/project/lesto/).
  README, `docs/operating.md`, `docs/reference.md`, `docs/mcp.md` and `docs/architecture.md` no longer say "not on
  PyPI yet" and give the commands: `pipx install lesto`, `pipx install 'lesto[postgres]'` and `uvx lesto serve`.
  The package is the `lesto` command only (`lesto serve` in the foreground, `lesto mcp`, the CLI); a service still
  needs a clone (`bin/install-service`) or the release zip's installer. **Upgrading:** nothing to do.

### Fixed
- **The PyPI project page no longer says Lesto is not on PyPI.** The page of 0.6.6 still shows the README as it was
  at that release ("Lesto is not on PyPI yet, so `pipx install lesto` doesn't work today"), and a published version's
  page cannot be edited. This release carries the corrected README, so the page of the newest version is right.
  The code is the same as 0.6.6.

### Upgrading
- Nothing to do. From 0.6.6: `pipx upgrade lesto`; from a checkout: `git pull --ff-only`.

## [0.6.6] - 2026-12-22

### Changed
- **New checkout installs use lesto names** (TKT-240): `bin/install-service` writes `lesto-checkout.service` (Linux)
  or `com.lesto.checkout` (macOS). A service that is already installed as `baton.service` / `com.baton.server` keeps
  its name; `bin/restart` and `bin/restore` handle both. **Upgrading:** nothing to do.

### Fixed
- **README links and images work on the PyPI project page** (TKT-283). The README is the package's long description,
  and its relative links and images led nowhere there. They are now absolute links to the public repository's `main`
  branch. **Upgrading:** nothing to do.
- **`lesto projects` says `1 ticket`** (TKT-275), not `1 tickets`, for a project with one ticket.
- **Docs: what `claude mcp list` shows after registering the MCP server** (TKT-273). In a folder where Claude Code
  has not been used yet it prints "Not checked (folder not trusted)" and not "Connected"; README and
  [docs/mcp.md](docs/mcp.md) now say so and how to check the registration.
- **`bin/install-service` refuses when the server could not start** (TKT-274). In a clone without `bin/setup` it
  printed "installed" and exited 0, and the service failed a minute later. It now runs the check `bin/start` runs
  and, when `.venv` is missing, broken or incomplete, exits 1 with "run bin/setup first" before it writes, stops or
  starts anything. `--print`, `--status` and `--uninstall` are unchanged. **Upgrading:** nothing to do; a service
  that is already installed is not touched by a refused install.
- **Project links point at the public repository** (TKT-241): the Help menu's docs and Feedback links, the
  package's Homepage and Issues, and this page's links went to a repository that is not public.
- **`bin/setup` recovers from a `.venv` that has no pip** (TKT-276). On Debian or Ubuntu without `python3-venv`
  the first `bin/setup` left a `.venv` with a Python and no pip, and every later run failed with "No module named
  pip" until the folder was deleted by hand. The first run now stops before it creates anything and names the
  package to install; a `.venv` already left without pip is completed in place by the next run. A `.venv` that
  needs rebuilding (its Python is gone) is kept while the package is still missing.
- **A snapshot no longer overwrites another from the same second** (TKT-240). The shutdown snapshot taken while
  `bin/restore` stopped the service could replace the snapshot being restored, so the restore reported success and
  brought back the current data. A name that is taken now moves to the next free second.
- **`bin/restart` no longer needs `curl`** (TKT-240): on a Linux without it (a clean Debian) it restarted the service
  and then reported that it did not come back.
- **Install instructions on Debian and Ubuntu** (TKT-240): the wheel command uses `.venv/bin/python` (their own
  `python3` has no pip), `pipx ensurepath` is mentioned, and the data directory must be on a local filesystem.
- **`bin/restart` and `bin/restore` only stop this checkout's own server** (TKT-265). `bin/restart` took the port
  from the environment only and stopped whatever listened on it (7777 by default), so with `LESTO_PORT` in
  `config.env` the old code kept running. It now stops the process that holds this instance's lock and runs this
  checkout's `server.py`, whatever port it is on. Both scripts leave a service of another checkout alone.

### Added
- **A workflow that publishes the package** (TKT-282): `.github/workflows/publish.yml` builds the sdist and the
  wheel the way the CI's wheel job does and uploads them with PyPI's trusted publishing, so there is no API token or
  secret anywhere. Publishing a GitHub release uploads to PyPI; a manual run uploads to TestPyPI. Before any
  upload, `ci/publish-check` refuses unless the version is `MAJOR.MINOR.PATCH`, the files are exactly that
  version's and the release tag is `v<VERSION>`, and `ci/publish-smoke` installs the wheel into a fresh venv and
  starts `lesto serve`. `id-token: write` is on the two upload jobs only, every action is pinned to a commit, and
  every job is guarded by the public repository's name. **It has not run yet, and Lesto is not on PyPI yet.**
- **User accounts, sessions and roles** (TKT-243, TKT-244, ADR-0017): `viewer`, `member` and `admin` users, created
  with `lesto user add NAME --local`; a session cookie for the board and `/api/v1`; tokens that belong to a user; a
  login throttle, a connection cap and a request timeout. New settings: `LESTO_AUTH`, `LESTO_SESSION_IDLE_DAYS`,
  `LESTO_SESSION_MAX_DAYS`, `LESTO_TRUSTED_PROXIES`, `LESTO_REQUEST_TIMEOUT_SECONDS`, `LESTO_MAX_CONNECTIONS`.
  See [reference.md](docs/reference.md#user-accounts-and-login-tkt-243).
- **`LESTO_TOKEN_FILE`: the CLI and the MCP server read the API token from a file** (TKT-264). `LESTO_TOKEN` still
  works and wins when both are set; otherwise the token is the first non-empty line of the file `LESTO_TOKEN_FILE`
  names, so the secret no longer has to sit in a shell profile or in `~/.claude.json` (`claude mcp add lesto -e
  LESTO_TOKEN_FILE=$HOME/.config/lesto/agents-token -- lesto mcp`). The file must be a regular file (no symlink),
  owned by you, mode `600` or `400`; a file that can't be used stops the client with a message that names the path
  and never its content, instead of sending no token. The MCP server reads it for every request, so a rotated token
  needs no restart ([reference.md, Token files](docs/reference.md#token-files-tkt-264)).
- **Public CI on GitHub Actions, on pushes to `main` only** (TKT-238, ADR-0018): `.github/workflows/ci.yml` runs the
  suite on Linux (Python 3.10 and 3.13, each on SQLite and on PostgreSQL 18), the DCO check, the type check and the
  wheel build. **CI runs only on `main`: run the tests locally before merging.** No pull request, branch, schedule
  or manual run; a read-only token, no secrets, actions pinned to a commit. Every job is guarded by the public
  repository's name, so the workflow is skipped anywhere else. It has not run yet: its first run is the first
  push to the public repository's `main`.
- **Login in the web app** (TKT-245, ADR-0017): once a user account exists the board asks for a login. A login page
  (`static/login.html`), the signed-in user with Change password and Sign out in the board's header and sidebar, a
  one-time password that must be replaced at the first sign-in, and a board that offers only what the role may do
  (a viewer reads, a member works on tickets and projects, an admin also has workflows and deleting projects). A
  signed-in person's change is recorded under their username, no longer as `web`. **An instance without user
  accounts looks and works as before.** See `docs/reference.md`, "Signing in to the board".

- **Schema for user accounts** (TKT-242, ADR-0017): revision `0006_accounts` adds the `users` and `sessions` tables
  and a nullable `tokens.user_id`, plus storage-only repositories. An instance without users
  behaves as before; existing tokens stay service tokens. Applied at startup after the
  pre-migrate snapshot (the `tokens` table is rebuilt on SQLite, its rows unchanged). From now on a snapshot or
  mirror copy holds password and session hashes once accounts exist: treat it as sensitive as the database.
- **Telegram notifications for business owners** (TKT-231): a person gets a Telegram message when a ticket in a
  project they own is assigned to them, or when a ticket they created gets a comment or changes status. Never
  for their own changes; nothing is lost while the server is down (events older than 24 hours are skipped).
  People and owners are managed with `lesto person add|list|rm|test|deliveries`, `lesto owners set|list` and
  `/api/v1/people`, `/api/v1/projects/{key}/owners` (admin scope). New settings: `LESTO_TELEGRAM_TOKEN_FILE`
  (off when unset), `LESTO_PUBLIC_URL`, `LESTO_NOTIFY_POLL_SECONDS`. Events' `data.ticket` gains `created_by`.
  Schema revision `0005_people_notifications` (four new tables; applied at startup after a pre-migrate
  snapshot). Setup: `docs/operating.md`, section 10.
  A message starts with the project's name and the ticket key, then one line that says what happened
  ("Assigned to you by …", "Status changed from In Progress to In Review by …", "New comment from …"), the
  ticket's title and the link to the project's board (TKT-233).
- **`lesto setup`** (TKT-196, ADR-0013 §5): the configuration wizard of the packaged installers. Interactive or
  `--unattended` (`--answers-file`, `LESTO_SETUP_*`), it asks the database (SQLite or PostgreSQL with the connection
  test of TKT-193), the port (first free in 7654..7777) and the network, and writes `/etc/lesto/config.env` (0644) and
  `/etc/lesto/db-password` (0600). It never starts the server or touches the data dir. Exit codes: 0 written, 1 write
  error, 2 refused, 3 failed or aborted.
- **`LESTO_CONFIG_FILE`** (TKT-196): environment only; the file the server, `lesto db`, `restore`, `snapshot` and
  `token --local` read their settings from (default `<data dir>/config.env`, so checkouts notice nothing).
- **Delete an empty release** (TKT-181): `DELETE /api/v1/projects/{key}/releases/{name}` (new event type
  `release.deleted`), `lesto release-rm KEY NAME` and the MCP tool `delete_release`. A release that any ticket
  still carries, in any status, is refused with `409 in_use`.
- **`lesto snapshot [--reason NAME]`** (TKT-210, ADR-0013 §6): an offline copy of the stopped instance's SQLite
  database through the SQLite backup API, into `<data dir>/backups/lesto-<reason>-<timestamp>.db` (default
  reason `manual`). Refused (exit 2, nothing written) while a server holds `lesto.lock` or answers on the port;
  exit 1 with no partial file if the copy fails. `preupgrade-*` snapshots (the installer takes one before an
  upgrade) are kept to the newest 3, apart from the pre-migrate cap and the tiered snapshots; a snapshot with a
  reason in its name is never pruned by the tiers. The reason is reduced to `[A-Za-z0-9._-]` and at most 64
  characters. A successful snapshot also removes the partial copies (`.lesto-*.tmp`) a killed run left a day or
  more ago. On PostgreSQL nothing is taken (exit 0 with a note).

### Fixed
- **A stop request is no longer lost when it arrives just after a request** (TKT-267). `SIGTERM` (`bin/restart`,
  `systemctl stop`) could be logged as `ValueError: Semaphore released too many times` while the server went on
  serving, until it was killed without its shutdown snapshot.

### Security
- **Text written by users can't add markup to the board** (TKT-247). A workflow's status name was put unescaped into
  the status bar's tooltip and the ticket dialog's status list, so it could turn the board into a link to another
  site (the Content-Security-Policy stopped scripts from running). An assignee, author or label called like a member
  of every JavaScript object (`__proto__`, `constructor`) could leave the board blank or the labels dialog closed.
  A drag from another page onto a column is now ignored, and code inside a link's text draws as code.

### Upgrading
- **Checkout installs:** take a snapshot (`bin/lesto backup`), `git pull --ff-only`, `bin/setup`, then restart: with a
  service `bin/restart`; without one, Ctrl-C and `bin/start`.
  See [Restarting](docs/operating.md#restarting).
  Schema revisions `0005` and `0006` are applied at startup, after a pre-migrate snapshot. Older code can't serve the
  migrated schema.
- **Nothing forces accounts on an existing instance:** it stays token-free until you add the first user. From then
  on the board asks for a login, and the CLI, the MCP server and scripts need a token.

## [0.2.0] - 2026-11-13

### Added
- **REST API v1** (`/api/v1`), with an OpenAPI spec, cursor pagination, uniform errors, `Idempotency-Key` on
  writes, and a change feed (`GET /api/v1/events`). The API is checked by contract tests against a baseline
  (TKT-77, TKT-104 to TKT-110, TKT-115, TKT-139).
- **Personal access tokens** (Bearer) for REST, the CLI and MCP, with `read` / `write` / `admin` scopes (TKT-84).
- **PostgreSQL 15+ as a storage backend** next to SQLite, on SQLAlchemy Core with Alembic migrations
  (ADR-0010; TKT-117 to TKT-124, TKT-137, TKT-138). `lesto db copy` moves data between SQLite and PostgreSQL and
  verifies the copy (TKT-124).
- **Installable package:** `pip install` gives `lesto serve` and `lesto mcp` (TKT-62).
- **MCP:** `watch_events`, a cursor-based change feed for agents (TKT-157). Also `delete_ticket`, `list_comments`,
  `list_releases`, `update_project` and `rename_label` (TKT-158). The MCP guide is `docs/mcp.md` (TKT-75).
- **Web app:** when the page can't load, it now says "Lesto couldn't load. Retrying..." instead of staying
  blank (TKT-165).
- LICENSE (Apache-2.0), SECURITY.md, and CONTRIBUTING with a DCO sign-off (TKT-61).
- **Integration guide** (`docs/integration-guide.md`): scripts, CI and bots on the REST API, with tested
  recipes (TKT-109).

### Changed
- **Renamed Baton to Lesto** (TKT-99, TKT-141). The new names are `bin/lesto`, `LESTO_*` settings,
  `data/lesto.db`, `lesto-*` snapshots and the MCP server name `lesto`. The old names (`bin/baton`, `bin/tk`,
  `BATON_*`, `TICKETING_*`, `baton-*` snapshots) are still accepted.
- **Checkouts run on a pinned virtual environment.** `bin/setup` builds `.venv` from hash-pinned lock files, and
  `bin/start` refuses to start without it (TKT-136).
- **Web app:** the inline CSS and JavaScript moved into ES modules, so the Content Security Policy is now
  `'self'` only. The modules are type-checked with TypeScript (ADR-0011; TKT-128 to TKT-131).
- **Web app:** it now uses only the public `/api/v1`, so anything the board does, a script can do too. Long
  columns load in full, and creating a ticket or project, or releasing, is safe to double-click (TKT-106).
- **CI moved from GitHub Actions to a local Jenkins** (ADR-0012; TKT-146 to TKT-155).
- Portraits aren't in the repository any more. They're optional, kept in `data/faces` (TKT-59).

### Fixed
- **A burst of connections is no longer reset** (TKT-266). The server listened with Python's default backlog of 5,
  so on macOS a client that opened more than a handful of connections faster than the server took them got
  `Connection reset by peer` (on Linux they stalled for a second or more). The backlog is now 128.
- Legacy `POST /api/projects` now refuses a deleted project's key (409), as v1 does (TKT-172).
- `bin/restore` works on Linux: it stops and starts the systemd user unit, checks snapshots with Python's sqlite3
  instead of `/usr/bin/sqlite3`, and refuses while a server still holds the instance lock or the port. The
  restore itself is the new `lesto restore [SNAPSHOT]`, which also works in a pip/pipx install (TKT-174).
- `bin/install-service` on macOS no longer installs on an unknown argument such as `--help`: it prints the
  usage and exits 2. On both platforms it refuses (exit 2) to replace or uninstall a service that runs another
  checkout, and names both paths. To move a service, run `--uninstall` from the checkout that owns it first
  (TKT-176).
- **First run:** `bin/start` in a terminal exits at once on a busy port or a held instance lock, and says how to
  run a second instance (`LESTO_PORT`, `LESTO_DATA_DIR`, `LESTO_URL`); services keep the 60 s back-off. The CLI
  and MCP server name the URL they tried when the server can't be reached. A project without a path no longer
  shows Lesto's own agent crew (TKT-177).

### Upgrading
- **Checkout installs:** run `bin/setup` **before** `bin/restart`. The server now needs `.venv`
  (`docs/runbooks/switch-to-venv.md`).
- **On first start**, the server renames `data/baton.db` (with its `-wal` and `-shm` files) to `data/lesto.db`.
  It then runs the Alembic migrations, after a pre-migrate snapshot in `data/backups/`. Older code can't serve
  the migrated schema, so to go back, restore that snapshot together with the old code.
- Rename `BATON_*` settings to `LESTO_*` when convenient. Both are read; the newer prefix wins.
- Clients of the unversioned `/api/...` should move to `/api/v1` (see the API changelog for the deprecation
  timeline).

## [0.1.0] - 2026-11-10

The first tagged version, released as Baton. It covers everything from the first commit (2026-11-03) to the
tag `v0.1.0`.

### Added
- A local Jira-like tracker: a board web app, a REST API, a CLI (`bin/baton`) and an MCP server for agents.
- **Durable storage on SQLite:**
  - WAL with `synchronous=FULL`
  - an integrity check and automatic restore at startup
  - tiered snapshot retention
  - an optional off-machine snapshot mirror
- `/api/health` reports the state of the backups, and the board shows a warning banner when they're stale
  (TKT-9). The server rotates its own log (TKT-10).
- An automated test suite, `bin/test` (stdlib unittest). The UI logic tests run in JavaScriptCore (TKT-7, TKT-19).
- **Board features:**
  - **Tickets:** blocked-by links (TKT-12), story points and comment counts on cards (TKT-29), and time in status (TKT-25).
  - **Filters and search:** label and blocked filters (TKT-11, TKT-21), and search that finds people (TKT-31).
  - **Layout:** an epics strip (TKT-23), Backlog sorting and grouping (TKT-32), collapsible columns, and the
    Night Shift dark design.
  - **Activity and releases:** an activity feed (TKT-24) and one-click releases, Done → Released (TKT-18).
  - **Agents:** agent names and faces (TKT-26, TKT-33).
  - **Workflows:** custom ticket workflows per project (TKT-35).
- Responsive layout and touch drag-and-drop for phones and tablets (TKT-16, TKT-17). An installable web app
  that updates itself.
- **Running it:**
  - remote access over Tailscale (`bin/remote-access`, TKT-8)
  - a launchd LaunchDaemon or LaunchAgent (TKT-36)
  - a systemd user unit on Linux (TKT-63)
- A semantic version from one `VERSION` file, reported by the server, the CLI, MCP and the UI (TKT-67).

### Security
- Cross-site writes and DNS-rebinding reads are refused (TKT-51).
- Request bodies are capped at 1 MB, and field lengths are capped too (TKT-54).
- Errors are generic 500s with a log id, and no paths appear in `/api/health` (TKT-55).
- Security headers: CSP, `nosniff`, `frame-ancestors` and `Referrer-Policy` (TKT-56).
- The server binds to loopback by default. Any other bind needs `BATON_ALLOW_REMOTE=1` (TKT-57).
- Web fonts are self-hosted; there's no Google Fonts request any more (TKT-58).

### Upgrading
- A first install: no upgrade steps.
- **Installs from before the rename to Baton (2026-11-04, "Ticketing"):** the old `TICKETING_*` settings,
  `data/ticketing.db` and `ticketing-*` snapshots are still accepted.

[Unreleased]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.11...HEAD
[0.6.11]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.10...v0.6.11
[0.6.10]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.9...v0.6.10
[0.6.9]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.8...v0.6.9
[0.6.8]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.7...v0.6.8
[0.6.7]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.6...v0.6.7
[0.6.6]: https://github.com/LosBandolero/lesto-agentic-board/releases/tag/v0.6.6
[0.2.0]: #020---2026-11-13
[0.1.0]: #010---2026-11-10
