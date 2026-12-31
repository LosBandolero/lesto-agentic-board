# Changelog

All notable changes to Lesto are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and Lesto uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html). The version lives in the `VERSION` file.

Every release has an **Upgrading** section: what to run, in which order, and what to watch when you move an existing
install to it. Changes to the public HTTP API (`/api/v1`) are also listed, in more detail, in the
[API changelog](docs/api/CHANGELOG.md).

Versions 0.1.0 and 0.2.0 predate the public repository, which has no tags for them: their headings link to this
page.


## [Unreleased]

## [0.7.1] - 2026-12-31

### Fixed
- **A stop request is no longer lost when it arrives while a connection is being accepted** (TKT-348). The server
  turned SIGTERM (what `systemctl stop`, launchd and `bin/restart` send) into an exception raised
  at whichever statement the main thread was at, and Ctrl-C does the same by Python's default. When that was the
  start of a request's thread, Python replaced it with `RuntimeError: release unlocked lock`, the server logged
  "Exception occurred during processing of request" (with `ValueError: Semaphore released too many times` since
  0.6.6's connection cap) and **went on serving**: the service manager had to wait for its kill timeout, and the
  shutdown steps (the last snapshot or export, the token-use flush, the release of the PostgreSQL lease and of the
  mirror) did not run. Rare, since a connection has to arrive in the same instant, but in every release since
  0.1.0 and on every Python version (seen on 3.10, which runs signal handlers at more places; reproduced on 3.10,
  3.13 and 3.15). Now the handler only records the request, the accept loop is woken, returns and runs the
  same shutdown steps in the same order; nothing is raised into running code. Two things follow from that: a
  second SIGTERM or Ctrl-C during the shutdown steps no longer interrupts them half way (they finish; the service
  manager's kill timeout is the limit, as before), and the wait after a failed PostgreSQL start ends at once on
  a stop signal. A SIGINT that the server was started with as ignored (a background job of a script) stays
  ignored.

- **A stop that finished ends with exit status 0, however many signals it got** (TKT-349). The server now ignores
  SIGTERM and Ctrl-C from the first step of its shutdown on, so no further signal reaches it. Before, a second
  one that arrived after the shutdown steps, in the last milliseconds while the process exits, killed it: the exit
  status was a signal death (143 or 130 in a shell) instead of 0, which a script or a monitor that checks the
  status saw as a failed stop (systemd itself counts such a death as a clean exit). The same happened when a
  shutdown step failed; that now ends with the step's own error and status 1. No data was at risk either way.
- **A flood of stop signals cannot break the shutdown** (TKT-349; not in any release: it corrects the fix above).
  The signal handler wrote the byte that wakes the accept loop itself. Signals that arrived during that write ran
  the handler again on top of itself; thousands per second nested it until `RecursionError`, which was raised into
  the shutdown steps (seen on Python 3.10 on Linux: "state.json not updated: RecursionError", exit status 1 or
  an abort). The handler now only stores the request, which is harmless however often it runs; Python's own
  low-level handler, which cannot nest, writes the wake-up byte (`signal.set_wakeup_fd`); and once the first
  shutdown step is done (it sets both signals to ignored) the handler does not run again.

### Upgrading
- **Stop requests (TKT-348).** Nothing to do: restart the server as for any upgrade. One thing behaves
  differently: **a second SIGTERM or Ctrl-C during the shutdown no longer interrupts it**. The server finishes its
  shutdown steps and exits; if it ever hangs there, `kill -9` is safe (the data is on disk, the next start checks
  the database as after a power cut), and a service manager does that by itself after its stop timeout. If you ever saw a stop or
  restart of the service take until the kill timeout (30 s in the systemd unit Lesto installs) with "Exception occurred during
  processing of request" as the last lines of the log, this was the cause.

## [0.7.0] - 2026-12-30

### Added
- **`install.sh` makes the first admin token when the settings require accounts** (TKT-336; Linux). It made one
  only for network `all`. Now also on a loopback bind, when the `config.env` the wizard left has
  `LESTO_AUTH=accounts` (or `LESTO_REQUIRE_TOKEN=1`, or the older `BATON_`/`TICKETING_` spellings): otherwise the
  `lesto` command and the agents on that machine get 401 until someone makes a token by hand. Interactive: printed
  once, stored nowhere. `--unattended`: written to `/etc/lesto/admin-token` (created mode 0600 for root before the
  secret exists; `LESTO_SETUP_TOKEN_FILE` names another file), and only the path is printed. The file is read as
  the server reads it (with `lesto/configfile.py`, the reader the wizard uses): when a key is there twice the first
  line counts. Never a second token: not over an existing token file, and (new, also for network `all`) not while
  the database holds an admin token that is neither revoked nor expired, so `--reconfigure` on a terminal no
  longer prints another one. For that, **`lesto token list --local` takes `--json`**: one array of objects with
  `id`, `name`, `scope`, `state`, `created_at`, `expires_at`, `revoked_at`, `last_used_at`, never a secret or a
  hash. The promise: keys are only added, never renamed or removed; `state` is `live`, `expired` or `revoked`, and
  a new value is a breaking change. It is a local administrator's command, not part of the HTTP API (which is
  unchanged). The table for people now says `expired` for a token past its expiry (it said `live`), by the same
  rule. A public `LESTO_PUBLIC_URL` without a `LESTO_AUTH`
  line counts as accounts too, as in the server. If the service does not come up on a first install, the message
  now gives the two commands to run by hand afterwards (the token and the first administrator): a later
  `install.sh` is a repair and makes neither. Built and tested on macOS with a stand-in for the `lesto` program, then
  **run on Debian 12 and Ubuntu 24.04** (arm64, local virtual machines, real systemd and root): the token file and its
  mode, no second token, repair and `--reconfigure`, and the failed-start message behaved as written. Not run on
  x86_64 or with SELinux enforcing.
- **A deploy guide for a server with your own domain** (TKT-297): `docs/deploy-public-server.md` takes a Linux
  server from a DNS record to Lesto as a system service (pip in a root-owned venv first, the release zip as the
  other route) behind Caddy or nginx with HTTPS, a first admin, users, roles, one token per agent, rate limits and
  the login lock-out, logs, backups and upgrades. **Followed step by step on Debian 12 and Ubuntu 24.04 (arm64, local virtual machines,
  real systemd, Caddy and nginx); not yet run on a real server with a real domain** (TKT-298).
  `docs/operating.md` warns that `basic_auth` in front of Lesto breaks API tokens.
- **Security events in the change feed** (TKT-248). Changes to accounts now leave a record an admin can read:
  `account.user_created`, `account.user_updated` (role, disabled or enabled, with the old and new value),
  `account.password_reset` (with how many sessions ended and how many tokens were revoked),
  `account.password_changed`, `account.token_created`, `account.token_revoked`, `account.sessions_revoked` and
  `account.login_burst` (failed logins reached a limit of the login throttle). Each names who did it; the terminal
  commands (`lesto user ... --local`, `lesto token ... --local`) write them too. No event holds a password, a hash,
  a token secret or a session id. Read them with `GET /api/v1/events?type=account.login_burst` (or any other
  filter) and an **admin** token or login: viewers, members and their tokens get the feed without these events.
  The Telegram notifier and the board's activity panel ignore them. A login burst is written at most once per
  username or address in 15 minutes and 20 times an hour in all, and it stores the client address: see
  "Accounts: what an operator should know" in [operating.md](docs/operating.md).
- **A server from pip** (TKT-310; Linux with systemd). Lesto installed by root into a virtual environment of its
  own can now be the system service, as the release zip is:
  `sudo python3 -m venv /opt/lesto-venv && sudo /opt/lesto-venv/bin/pip install lesto`, then `sudo lesto setup`,
  `sudo lesto service install` and `sudo lesto setup --first-admin`. `lesto setup` and `lesto service install`
  create the `lesto` account and the directories in `/etc`, `/var/lib` and `/var/log` when they are missing. The
  unit runs `<venv>/bin/python3 -I -m lesto serve`. In such a venv, `sudo lesto user|db|snapshot|restore` and
  `sudo lesto token ... --local` run as the `lesto` account, and the client finds the service's port in
  `/etc/lesto/config.env`. Before root does anything from the venv, `lesto` checks that the venv, its Python and
  every directory above them belong to root and are not writable by a group or by others, and refuses otherwise:
  a `pipx`, `uvx`, `pip install --user` or system-Python install cannot be the service, because root would run
  code another user can change. Commands, upgrade and uninstall:
  [operating.md, Server from pip](docs/operating.md#server-from-pip). **Run on Debian 12 and Ubuntu 24.04**
  (arm64, local virtual machines, real systemd; also unit-tested with a pretended machine). Not run on x86_64, with
  SELinux enforcing, or on a real server.
- **`lesto service status` says whether the installed unit is current** (TKT-310): `unit: matches this version`,
  or `unit: differs from this version's (run: sudo lesto service install)`.
- **The installer asks for the first administrator** (TKT-257). On a first install, and with `--reconfigure`,
  `install.sh` now asks for a user name (blank skips) and a password, twice and without showing it, right after
  the health check. The same step by hand: `sudo lesto setup --first-admin`. For scripts:
  `printf '%s\n' "$PW" | sudo lesto setup --first-admin --admin NAME --password-stdin`. Nothing is asked and
  nothing is written when a user already exists. The account is written by the service account, never by root,
  so no database file changes its owner. The password is never an argument, never in an answers file, and never
  printed or logged; an unattended install creates no user and prints the command instead.
- **`lesto user ... --local` finds a packaged install by itself** (TKT-257). On an install made with `install.sh`,
  `sudo lesto user add NAME --admin --local` now runs as the service account, and
  `sudo -u lesto lesto user add NAME --admin --local` no longer needs `LESTO_DATA_DIR` and `LESTO_CONFIG_FILE`
  passed by hand: the `lesto` command sets the service's paths for the service account when they are not set.
  The same holds for `db`, `restore`, `snapshot` and `token --local` run as the service account.
- **Every user can manage their own API tokens** (TKT-295). Until now only an admin could list, create or revoke
  tokens. New in the API: `GET/POST /api/v1/me/tokens` and `DELETE /api/v1/me/tokens/{id}`, open to every role. A
  new token is at most as strong as its user's role (a viewer's is read-only), and only someone signed in to the
  board can create one: a request that comes with a token is refused (`403 session_required`), so a leaked token
  can't be used to make more. A user may have 20 live tokens (`LESTO_MAX_TOKENS_PER_USER`).
- **Sign out everywhere** (TKT-295): `DELETE /api/v1/me/sessions` ends your other login sessions, and an admin ends
  all of a user's sessions with `DELETE /api/v1/users/{username}/sessions`. Tokens are not touched by either.
  Admins can list one user's tokens with `GET /api/v1/tokens?user=NAME`.
- **A password reset can revoke the user's tokens in the same step** (TKT-256). Until now an admin's reset ended
  the user's sessions but left their API tokens working, and the operating guide told you to revoke them
  afterwards. Now: `lesto user passwd NAME --local --revoke-tokens`, or `revoke_tokens: true` next to `password`
  in `PATCH /api/v1/users/{username}`. Password, sessions and tokens change in one transaction. Without the option
  a reset behaves as before. Service tokens are never touched.
  Details: [API changelog](docs/api/CHANGELOG.md), [reference](docs/reference.md#api-tokens-tkt-84).
- **Users and tokens in the web app** (TKT-246). The account menu (your initials) has three new entries. **My
  tokens**, for every signed-in user: list, create and revoke your own API tokens, and sign out your other devices.
  A new token's scope is at most your role's and it expires after 30 days, 90 days or 1 year (the default; "never"
  only for admins). **Users**, for admins: add a user with a one-time password (Generate makes 16 characters that
  can't be mistaken for each other), change a role, disable or enable, reset a password (also revoking the user's
  tokens unless you untick it) and sign a user out everywhere. The only admin's role and Disable are switched off,
  with the reason next to them, and taking your own admin role away asks first. **All tokens**, for admins: every token with its owner, revoke any, create a
  service token for an agent. A new token and a one-time password are shown once and kept nowhere in the browser;
  Escape and a click outside don't close that panel: it asks, in the page, first. On an instance without accounts none of this shows.
- **API rate limits** (TKT-111, ADR-0009 §10). One runaway script or agent can no longer make the board slow for
  everyone. Each token or signed-in user gets 1200 reads and 300 writes a minute (with a burst of a tenth of that
  at once), and each client address 6000 requests a minute. Over a limit the answer is `429` with `Retry-After`
  in whole seconds and code `rate_limited`; nothing was done, and the same request works after the wait. Every
  counted answer carries `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset`. The counters are in
  memory: no table, nothing written, a restart resets them. Not limited: health, the page and its files, and the
  `local` caller of a token-free server on loopback. Settings: `LESTO_RATE_READ`, `LESTO_RATE_WRITE`,
  `LESTO_RATE_ADDR` (a minute; `0` = unlimited) and `LESTO_RATE_LIMIT=off`. The `lesto` CLI and the MCP server
  show the wait and do not retry. Details: [docs/reference.md](docs/reference.md#rate-limits-tkt-111).
- **The public address is answered without `LESTO_ALLOWED_HOSTS`** (TKT-296). The host of `LESTO_PUBLIC_URL` joins
  the Host allow-list by itself. With a public address and no `LESTO_ALLOWED_HOSTS`, the `*.ts.net` default is
  dropped. A `LESTO_ALLOWED_HOSTS` you set is used as written.
- **A startup line that says how the server is reached** (TKT-296): `access: public URL ...; bind ...; auth ...;
  allowed hosts ...; trusted proxies ...` in `server.log`. Three new warnings, in the log and in the board's
  banner (health's new `warnings` list, `read` scope): a public URL that is not `https`, a network bind without
  `LESTO_PUBLIC_URL`, and a `LESTO_TRUSTED_PROXIES` network wider than a /24.
- **`lesto setup` asks for the public web address** (TKT-296) and writes `LESTO_PUBLIC_URL`. Unattended:
  `LESTO_SETUP_PUBLIC_URL` (left out: the address in `config.env` stays; `none` removes it).

### Security
- **SECURITY.md says what Lesto is supported for, and what was checked** (TKT-299). The blanket "do not expose it
  to the open internet" is replaced: a **service install** (the release zip, or pip in a virtual environment made by
  root), with accounts, behind a TLS proxy with `LESTO_PUBLIC_URL` set, is supported on a public address for a
  small team; a checkout, `lesto serve` and a pipx install are not. A new section, "What has been checked", says
  what was run (Debian 12 and Ubuntu 24.04, arm64, local virtual machines) and what was not (x86_64, SELinux
  enforcing, a real domain, exposure to the internet, the macOS service install, Tailscale itself); there is
  no independent audit and no multi-factor sign-in. The known limits of the security review, and the shape of proxy
  that token-free mode cannot see (nginx with `proxy_http_version 1.1`, Caddy with `Host` rewritten and forwarding
  headers removed), are listed. Documentation only: no code changed. The sentences in this changelog and in the
  guides that said "not yet run" now say what ran.
- **A service started without its settings file requires accounts** (TKT-340). **Affected before this change: the
  pip route (root's venv) when `sudo lesto service install` was run without `sudo lesto setup`**, so that
  `/etc/lesto/config.env` did not exist: the service started on port 7777 with no `LESTO_AUTH` line, and while it
  had no user everything that reached the port was the token-free "local admin", a reverse proxy that hides
  itself included (nginx with `proxy_http_version 1.1`: found on Debian 12 and Ubuntu 24.04 with real systemd).
  The same held after a `config.env` was deleted. Not affected: an install made by `install.sh` from the release
  zip (it always runs the wizard first), an install whose `config.env` exists, a checkout, `lesto serve`, pipx.
  Now a server whose environment names a settings file (`LESTO_CONFIG_FILE`, which the service unit and the
  macOS service file set) that does not exist runs as with `LESTO_AUTH=accounts`: only the login page, and `401`
  from the API, with or without users, on the machine and through any proxy. It still starts, so
  `sudo lesto setup --first-admin` and `sudo lesto token create admin --scope admin --local` work, and it says
  ``WARNING: no settings file at /etc/lesto/config.env: accounts are required until `sudo lesto setup` has written one``
  at every start; `lesto service status` repeats it (and shows port 7777, where it used to show 7654 without a
  settings file) and health lists `settings_file_missing` in `warning_codes`.
  `LESTO_AUTH=none` in the service's own environment still wins (your explicit choice). `sudo lesto service
  install` from a venv does not refuse: after "enabled and started" it says that accounts are required and which
  commands to run, or, for a `config.env` that exists and leaves the board open, prints a `WARNING` with
  the steps to close it; it exits 0 either way. **Run on Debian 12 and Ubuntu 24.04** (arm64, local virtual machines, real systemd, nginx and Caddy):
  on the pip route, the board answered `401` on the machine and through nginx (HTTP/1.1, the default HTTP/1.0, and
  with forwarding headers) and through Caddy with `Host` rewritten; on the zip route, with the settings file
  deleted, it answered `401` on the machine (the proxies in front of a zip install were run in the runs of the
  closed default, with `401` as well).
  Not run on macOS: the service file there is covered by the server tests only.
- **A new service install is closed until someone signs in** (TKT-335). **Affected before this change: a service
  install (the release zip, or pip in root's venv) with no user and no public `LESTO_PUBLIC_URL`, behind a reverse
  proxy or tunnel that hides itself** (nginx with `proxy_http_version 1.1`; Caddy with `Host` rewritten and the
  forwarding headers removed): an outside visitor was the token-free "local admin", and the check for proxied
  requests cannot see such a proxy. Not affected: a board with at least one user, with a public
  `LESTO_PUBLIC_URL`, with `LESTO_AUTH=accounts` or with network `all`. Now `lesto setup` writes
  `LESTO_AUTH=accounts` into `/etc/lesto/config.env` by default, so from its first start the board shows only its
  login page and the API answers `401` without a login or a token, whether or not a user exists. Using the board
  without a login is an explicit answer: `yes` to the wizard's new last question, "Open without a login on this
  machine only? Only choose this if nothing, no proxy or tunnel, forwards to this port" (default `no`; with a
  `*.ts.net` public address it names `tailscale serve` and rules out Funnel and every other proxy), or
  `LESTO_SETUP_ACCESS=local-only` unattended (`accounts` is the other value, case ignored; anything else is exit 2
  with nothing written; `local-only` is refused with network `all` or a public web address). The wizard's last lines, the
  first-admin step, the login's `409` and the login page name the commands that work on a service install:
  `sudo lesto setup --first-admin` for the first person, `sudo lesto token create admin --scope admin --local` for
  the `lesto` command and agents on the machine (a service token needs no user). **The server is unchanged**, and
  so are a checkout, `lesto serve` and pipx installs, which never run this wizard: there, set `LESTO_AUTH=accounts`
  yourself before a proxy or a tunnel points at the board.
- **A member's agent can no longer post under a name of its choice** (TKT-320). Every change is stored with two
  names: the signed-in user or the token (checked by the server) and the agent name the client sends in `actor`
  (not checked: any text). Comments, history, the activity feed, `lesto show`, `lesto activity` and the MCP tools
  showed the second one alone, so on a board with accounts a member's agent could post as "alice-the-admin". Now
  a person always comes first: `bob` for what bob did in the browser, `bob via claude` for an agent on a token bob
  made for himself, with bob's face. A **service token** (made by an admin, belonging to no person) still shows
  the agent it names, with that agent's face, and gets a small ring after the name whose tooltip names the
  token; if it names one of your users, or another service token, it shows as `agents via alice`. In `/api/v1`,
  attribution objects gain `display` with this text and `service` (`principal` and `agent` are unchanged); in the
  legacy `/api`, a comment's `author` and a history or activity `actor` carry the text. Nothing stored changes. A
  board without users or tokens shows exactly what it showed before. Still the claimed name alone: Telegram
  messages and a ticket's `created_by` in the legacy `/api`.
- **A member or viewer can no longer create a token that never expires** (TKT-318, low; found by the TKT-249
  acceptance pass). The web app offered "never" to admins only and the deploy guide said so, but the API took a
  member's or viewer's `POST /api/v1/me/tokens` with no `expires_at`, or with one up to ten years ahead. Now a
  member or viewer must set an expiry, at most 366 days ahead (`400 validation_failed` on `expires_at` otherwise:
  "members and viewers must set an expiry, at most 366 days ahead"); the form's 30 days, 90 days and one year pass.
  Admins keep the old rule for their own tokens (no expiry, or at most 3650 days). Not changed: tokens an admin
  creates with `lesto token create` or `POST /api/v1/tokens`, for a service or for a user, and tokens that exist
  already. The **New token** form says under the expiry choices that a member's or viewer's token lasts at most
  one year, goes by the user's role as the server does, and refuses a "never" it did not offer with a sentence
  instead of sending it. Also fixed on the way: an `expires_at` of the right shape that is no date
  (`2027-13-01T00:00:00Z`) answered `500` on both token routes; it is a `400` now. Details in the
  [API changelog](docs/api/CHANGELOG.md).
- **Portrait photos and the list of who has one need a login once the board has accounts** (TKT-327, found by
  the security review of this release). With portrait photos configured (`LESTO_FACES_DIR`), anyone who could
  reach the board, signed in or not, could fetch `/static/faces/<name>.jpg` and read from `/api/v1/meta` (and
  `/api/meta`) which names have a portrait and every workflow's status labels, also on a server whose public
  address requires a login for everything else. Now, wherever a login or a token is required, a portrait needs
  the session cookie or a token (any role, any scope; `401` otherwise, the same for every name, so names can't
  be probed), and `/meta` keeps its shape but returns an empty `ui.photos` and `ui.status_labels` to a caller
  without credentials. A session that still holds a one-time password gets neither. Served portraits are marked
  `Cache-Control: private` with `Vary: Cookie, Authorization`, so a proxy cache can't hand one to the next
  visitor, and `Cross-Origin-Resource-Policy: same-origin`. The version and the build stay public. A board
  without user accounts (token-free mode) is unchanged.
- **Creating and revoking tokens in a loop no longer grows the database** (TKT-326, medium; found by the TKT-249
  review). The limit of 20 tokens per user counted only live tokens, and a revoked or expired token was kept for
  ever. Any signed-in user, a viewer too, could create and revoke tokens as fast as the write rate limit allows
  (about 216,000 rows a day); with 50,000 such rows every token create took 0.4 s while all other writes waited,
  and the token lists slowed down too. Now, when a user creates a token (`POST /api/v1/me/tokens`, **My tokens**
  in the board), that user's revoked and expired tokens beyond the 20 most recent are deleted in the same
  transaction. A user has at most 20 live tokens of their own plus 20 dead ones after a create. Live tokens,
  other users' tokens and service tokens are never deleted, and a refused create deletes nothing. The
  `account.token_created` and `account.token_revoked` events are kept, so an admin can still see who had which
  token and when it was revoked; see "Accounts: what an operator should know" in
  [operating.md](docs/operating.md). Events are not pruned: a signed-in user can still add events at the write
  rate limit, as with comments. No schema change.
- **A board without users no longer lets in everyone a reverse proxy forwards** (TKT-328, found by the security
  review of this release; [ADR-0017](docs/adr/0017-user-accounts-sessions-and-roles.md), amendment of
  2026-12-29). Token-free mode (a loopback bind, no user account yet) treats a request without credentials as the
  admin, because it is meant for programs and people on the machine itself. A reverse proxy on the same machine
  also connects from 127.0.0.1, and when `LESTO_PUBLIC_URL` was forgotten and the proxy rewrote the `Host` header
  (nginx does by default), every visitor from the internet was that admin, with nothing in the log. Now a request
  without credentials that looks proxied is refused: `401`, "this request came through a proxy, so it is not
  treated as this machine's user: set LESTO_PUBLIC_URL to the board's address and make the first admin". It
  looks proxied when it carries `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `X-Forwarded-Port`,
  `X-Forwarded-Server`, `Forwarded`, `X-Real-IP`, `Via`, `CF-Connecting-IP` or `True-Client-IP`, or when its
  request line is not HTTP/1.1 (nginx's plain `proxy_pass` speaks HTTP/1.0). `tailscale serve` keeps working:
  a request whose `Host` is the board's `*.ts.net` name is still let in (only the name in `LESTO_PUBLIC_URL` when
  that is a `*.ts.net` address), but never one that Tailscale Funnel marked as coming from the internet. The
  server log says it once an hour (`WARNING: a request that looks proxied ...`), and health shows a warning with
  the code `proxied_requests_refused`. **This is a safety net, not a guarantee:** a proxy that adds none of these
  headers, speaks HTTP/1.1 and rewrites `Host` to `127.0.0.1` cannot be told from a local program. Set
  `LESTO_PUBLIC_URL` and create users before a proxy goes live.
- **What the server creates is private to its account** (TKT-329). Started under the usual umask 022, a pipx or
  checkout install made its data directory `0755` and the database and its snapshots `0644`, so another user of
  the same machine could read the password, session and token hashes in them. The server, and `lesto snapshot`,
  `lesto restore`, `lesto db` and `lesto user|token ... --local`, now set umask `077` before they create
  anything: a new data directory and its folders are `0700`; a new database, snapshot, export and mirror copy
  `0600`. `LESTO_UMASK` (octal, for example `027`) replaces the default. The installer's service already ran with
  `UMask=0077` and is unchanged. **Existing folders and files are never chmod'ed.** A data directory that was
  there before and lets other users in is reported instead: one line in `server.log` at each start with the
  `chmod` to run, a banner on the board, and `data_dir_open` in `warning_codes` of `GET /api/v1/health`.
- **Service tokens can't take a reserved name** (TKT-330). `POST /api/v1/tokens` and
  `lesto token create NAME --local` accepted `web`, `system` or `anonymous` as the name of a service token, which
  then showed as the principal in history and events as if the board itself had acted; usernames already refused
  those names. They are now refused for a service token too, in any case (`400 validation_failed` on `name`), from
  the same list. Tokens that already have such a name keep working.
- **A server started with `LESTO_TEST_SEAMS=1` says so** (TKT-330). That setting is for the test suite: with
  `LESTO_TEST_FAST_HASH=1` it makes password hashes weak. The server now logs
  `WARNING: LESTO_TEST_SEAMS is set: test-only behaviour is on; never set it on a real instance` at startup, shows
  it in the board's banner, and lists `test_seams` in `warning_codes` of `GET /api/v1/health`.
- **A server with a public address is closed from its first start** (TKT-296). Behind a reverse proxy on the same
  machine every visitor reaches Lesto from 127.0.0.1, so a fresh install with no user account yet treated anyone
  who found the address as the admin. Now, when `LESTO_PUBLIC_URL` names a public address, a login or a token is
  required before the first user exists: every API call answers `401`, and the login page says that the first
  account is made at the terminal (`lesto user add NAME --admin --local`). There is no web page that creates the
  first admin, on purpose. "Public" means any host that is not loopback (`localhost`, `*.localhost`, `127.x`,
  `::1`) and not a Tailscale name (`*.ts.net`); a value that is not an `http(s)://` URL counts as public too.
  `LESTO_AUTH=none` together with such an address stops the server at startup with a message.
- **Three hardenings for a board on a public address** (TKT-258, ADR-0017 amendment of 2026-12-29).
  - *Another port, or plain http, on the board's own name no longer passes as the board.* Where a browser sends
    no `Sec-Fetch-Site` header, a login or a change made with the session cookie needs an `Origin` that matches
    by scheme, host and port: the address in `LESTO_PUBLIC_URL`, or an allowed host with the request's own
    scheme and port. Until now only the host was compared.
  - *A flood of logins can no longer hold the server's threads.* A login that finds every password-hash slot
    busy (`LESTO_HASH_CONCURRENCY`) waited up to 15 seconds; it now waits 2, then gets `503` with
    `Retry-After: 1`, and `server.log` says how many were turned away (the first at once, then a count a minute).
  - *An insecure address is named.* When people reach the board over a network and `LESTO_PUBLIC_URL` is not an
    `https://` address, the session cookie has no `Secure` flag and is not bound to the host. The server already
    warned at startup and on the board (TKT-296); `GET /api/v1/health` now also lists the code
    `insecure_public_url` in a new `warning_codes` field (`read` scope), for monitoring. The warning now also
    covers a network bind whose `LESTO_PUBLIC_URL` is a loopback address or not a URL. Lesto still does not
    trust `X-Forwarded-Proto`, and still starts.
- **A stranger can no longer lock a known username out of the login** (TKT-294, ADR-0017 amendment). Before, five
  wrong passwords for a name, from anywhere, blocked that name for everyone for up to 15 minutes. Now wrong
  passwords block only the address they come from: 5 for one name from one address, or 20 from one address in
  all, within 15 minutes (30 seconds, doubling to 15 minutes, as before). Guessing at one name from many
  addresses is held to no more than about 16 passwords a minute by a per-username slow lane that makes further
  tries wait at most 10 seconds after the latest wrong guess and never locks (TKT-324). A browser that has signed in as the user before skips the slow lane (a new
  `lesto_dev` device cookie, signed with a key in `device.key` in the data dir), and so does an address in the
  new setting `LESTO_LOGIN_ALLOW`; both are also let past the limit of 20 per address (TKT-325). Unknown usernames are counted and answered exactly like known ones. When a
  limit is reached the log gets one `login burst: ...` line. What is left is in
  [SECURITY.md](SECURITY.md) and the [operating guide](docs/operating.md) ("Lock-out recovery").

### Fixed
- **The steps an installer refusal prints can be pasted as they are** (TKT-338; Linux). `install.sh` and
  `uninstall.sh` printed each step of a refusal with a remark in brackets on the same line, so pasting the line
  into a shell was a syntax error, and two steps were words, not commands. Each step is now a command on a line of
  its own, with a `#` line above it that says what it is for (and holds no character a shell acts on). The last
  step is the same script again with the options it was run with (`sudo bash /path/install.sh --unattended --yes`),
  "check" is `ls -l /usr/local/bin/lesto`, and "move it away" is `sudo mv /usr/local/bin/lesto /usr/local/bin/lesto.old`
  (`.old.1`, `.old.2` ... when that name is taken). An answers file is printed by its full path.
  A script that matched the old lines (`  1. sudo ... service uninstall`) must match the new ones.
- **`install.sh` and `uninstall.sh` leave a pip install's service alone** (TKT-333; Linux). On a machine whose
  service was installed from a pip virtual environment (`sudo lesto service install` from `/opt/lesto-venv`, the
  route of TKT-310), the zip's `install.sh` replaced that service file with its own and pointed
  `/usr/local/bin/lesto` at `/opt/lesto`; with the venv's service still running it copied the program, repointed
  the command and only then stopped at the wizard. `uninstall.sh` removed the venv's service file when
  `/opt/lesto` was missing or broken, and `uninstall.sh --purge` deleted `/var/lib/lesto` and `/etc/lesto` under
  the running service. Both read only the words of the marker in the service file's first line, which the two
  routes share. They now read the path in it: on anything but the zip's own line (`/opt/lesto`), and when
  `/usr/local/bin/lesto` is a link to anything but `/opt/lesto/bin/lesto`, `install.sh` refuses with exit 2
  before it stops, copies or links anything, with `--dry-run` too, and says what to run; `uninstall.sh` refuses
  the same way on a venv's service file. A service file that is a symbolic link is never taken for the zip's own,
  whatever its target says. And `uninstall.sh --purge` refuses (exit 2, nothing deleted) while
  `/usr/local/bin/lesto` is a file, or a link to somewhere outside `/opt/lesto`: it may be the command of a pip
  install that uses the same data. A plain `uninstall.sh` leaves that path alone and goes on, as before. Found by the install tests on Debian 12 and Ubuntu 24.04 (TKT-298). Tested on a
  fake root on macOS, and **run on Debian 12 and Ubuntu 24.04** (arm64, local virtual machines, real systemd) with
  `packaging/lima/guest-pip-smoke.sh`.
- **A server from pip: five messages that misled after the first install** (TKT-334; found by the run on Debian 12
  and Ubuntu 24.04).
  - `sudo lesto service install` from a venv said "enabled and started" without looking. It now asks
    `systemctl is-active` twice, 2 seconds apart, and when the service is not up prints
    `enabled; started, but NOT running`, with `journalctl -u lesto.service` and the log's path, and exits 1. The
    unit stays installed; nothing is rolled back. On success it adds one line: systemd has answered, not the
    board yet, so `lesto service status` or the health URL is the proof. The release zip's install is unchanged (`install.sh` waits for
    the health answer itself), and so is macOS.
  - `sudo lesto service uninstall` (Linux) now prints a second line with what it kept: `/var/lib/lesto`,
    `/etc/lesto`, `/var/log/lesto`, the account `lesto` and the program's folder.
  - When the port is taken, a packaged install's log said "Use bin/restart", a file it does not have. The line
    now names `sudo lesto service restart` on an install from the zip or from pip in a venv, `bin/restart` in a
    checkout, and no command elsewhere. The terminal's "already running" hints follow the same rule.
  - `pip install` run from a root shell with `umask 077` left packages the service account could not read, and
    the server blamed the PostgreSQL driver's version ("psycopg (unknown version) is not usable"). `lesto setup`
    and `lesto service install` now refuse when the service account cannot read a file or enter a directory of
    the venv, and print the fix: `sudo chmod -R go+rX /opt/lesto-venv`. No other command asks this. The server's log
    line now ends with the `PermissionError` and the same command.
  - The guides now say: never run `sudo python3 -m lesto` (or any `sudo python`) from a directory others can
    write. Python imports a `lesto/` folder found there, as root, before any check; use `sudo lesto`. The warning
    about a `/usr/local/bin/lesto` link that leads elsewhere says it too.
- **The login's slow lane waits 10 seconds, as it says** (TKT-324). After more than 10 wrong passwords for one
  username in a minute, a sign-in for that name from a new device was refused for about 60 seconds while the
  answer said "Try again in 10 s". The wait is now counted from the latest wrong guess: at most 10 seconds, and
  `Retry-After` is exact. What stays, and the owner accepted (2026-12-29): while someone keeps guessing at a
  name, a new device is still refused almost every time, and is back to normal 10 seconds after the guessing
  stops; one name can take no more than about 16 guesses a minute (it was about 11). Browsers that have signed
  in as the user before, addresses in `LESTO_LOGIN_ALLOW`, open sessions and API tokens were and are not affected.
- **Failed logins from a shared address no longer shut out the people who already use Lesto there** (TKT-325).
  Twenty failed logins from one address block every new sign-in from it for 30 seconds, doubling to 15 minutes.
  That block also stopped browsers that had signed in before, so one person or one script behind an office NAT,
  a guest wifi or a VPN exit could keep the whole team out with 21 requests. Now a browser that has signed in as
  the user before (the device cookie, valid and for that very name) and an address in `LESTO_LOGIN_ALLOW` are let
  past the address block, and their own wrong passwords are not counted towards it. The limit of 5 wrong
  passwords for one name from one address holds for everyone, cookie or not. Password guessing over many names
  from one address is blocked as before: it has no device cookie for the names it tries. **Not solved:** a new
  device behind a blocked shared address still waits; for an office or VPN address you know, set
  `LESTO_LOGIN_ALLOW`.
- **The login page no longer repeats itself when it asks you to wait** (TKT-260). It showed "Too many failed
  attempts. Too many failed attempts; try again in 30 s." The server now sends one message, "Too many sign-in
  attempts. Try again in 30 s.", and the page shows it as it is.
- **`server.log` stays readable by the service's group after a rotation** (TKT-323). On a Linux service install
  the unit runs with `UMask=0077`, so the `server.log` the server created after its first rotation (at 5 MB) was
  mode 0600 instead of the documented 0640, and someone in group `lesto` could no longer read it. The server now
  sets 0640 on every `server.log` it creates, whatever the umask. A file that already exists keeps its mode.
- **`HEAD` requests are answered on `/api/v1`** (TKT-319). The documentation called `HEAD` a counted read, but
  every `HEAD` answered `501`, so a proxy health check or an uptime monitor that probes with `HEAD` (HAProxy's
  `httpchk` does by default) saw the board as down. `HEAD` on `/api/v1/...` now answers like the `GET` of the same
  path, without the body: same status, same headers, same token or login, counted as one read. Use
  `HEAD /api/v1/health` (or `GET`) for a health check: no token, never limited. The legacy `/api` and the board's
  own pages and static files still answer `HEAD` with `501`.

### Upgrading
- **A service without `/etc/lesto/config.env` (TKT-340).** Nothing to do for an install whose
  `/etc/lesto/config.env` exists, whatever it says: it behaves as before, and if it has no `LESTO_AUTH=accounts`
  line it is as open as it was (see the TKT-335 note below for how to close it; `sudo lesto service install`
  from a venv now warns about it). Nothing to do for a checkout, `lesto serve` or pipx either. **If your service
  runs without that file** (pip route, `lesto setup` never run; check with `ls /etc/lesto/config.env` or
  `lesto service status`), the board requires a login after the upgrade and restart, and programs that used it
  without a token get `401`: run `sudo lesto service stop`, `sudo lesto setup` (it writes the file; the service was
  on port 7777, so answer 7777 to keep the address), `sudo lesto service start`, `sudo lesto setup --first-admin`, and
  `sudo lesto token create admin --scope admin --local` for the `lesto` command and agents on the machine. If you
  start a checkout or `lesto serve` from a unit or plist of your own that sets `LESTO_CONFIG_FILE` to a file that
  does not exist, the same applies: create the file (it may be empty) or remove the variable. To keep such a
  board open without a login on purpose, set `LESTO_AUTH=none` in the service's environment.
- **The first admin token (TKT-336).** Nothing to run, and an upgrade or a repair of an existing install makes no
  token, whatever its `config.env` says: the step runs only in a run that runs the wizard (a first install, or
  `--reconfigure`). If you add `LESTO_AUTH=accounts` to an existing install by hand, make the token yourself first:
  `sudo lesto token create admin --scope admin --local`. An unattended install script that expected no
  `/etc/lesto/admin-token` on a loopback install will now find one when the settings require accounts; it is
  root's, mode 0600, and `uninstall.sh --purge` removes it with `/etc/lesto`.
- **Scripts that read the installer's refusal steps (TKT-338).** The numbered lines changed shape: the number is
  now on a `#` line and the command stands alone on the next line. Nothing to do unless you parse them.
- **Zip and pip on one machine (TKT-333).** Nothing to run for an install made by one route only. If
  `install.sh` now refuses with "installed from a pip virtual environment", choose: to stay on pip, upgrade with
  `sudo /opt/lesto-venv/bin/pip install --upgrade lesto` and `sudo lesto service restart`; to move to the zip,
  run `sudo /opt/lesto-venv/bin/lesto service uninstall` (the data stays), `sudo rm /usr/local/bin/lesto`, then
  `install.sh` again. `install.sh` also refuses now when `/usr/local/bin/lesto` is a link you made to somewhere
  else than `/opt/lesto/bin/lesto` (it used to repoint it without a word): remove the link, or keep it and do not
  install the zip. `uninstall.sh --purge` refuses for such a link or file too: remove it (`sudo rm
  /usr/local/bin/lesto`) if nothing uses it, then run it again. **If you ran an older `install.sh` over a pip install**: when it finished, the machine is a
  normal zip install on your data and nothing needs doing (the venv is unused: remove it when you like); when it
  stopped at the wizard ("a Lesto server is running"), the service is still the venv's but `sudo lesto` runs the
  zip's program: put the command back with `sudo ln -sfn /opt/lesto-venv/bin/lesto /usr/local/bin/lesto` and
  remove `/opt/lesto` (`sudo rm -rf /opt/lesto`), or move to the zip as above. (This repair of a half-switched
  machine is written from the report of the bug; it has **not been run**.)
- **A server from pip (TKT-334).** Nothing to run, no schema change. Two things can newly stop a command that
  passed before. `sudo lesto service install` and `sudo lesto setup` refuse, with exit 2 and nothing changed,
  when the `lesto` account cannot read a file of the venv: run the printed
  `sudo chmod -R go+rX /opt/lesto-venv`, and run `pip` with `umask 022` from then on. The data commands
  (`sudo lesto snapshot`, `restore`, `db`, `user`, `token --local`) and `lesto service start`, `restart`, `stop`
  and `uninstall` are unaffected: they never refuse for an unreadable file. And a script that runs
  `sudo lesto service install` from a venv now gets exit 1 when the service is not running 2 seconds after its
  start (the unit is installed and enabled all the same), and the command takes those 2 seconds longer. A script
  that reads the output of `lesto service install` or `uninstall` finds one more line. Installs from the release zip, checkouts
  and macOS: no change, except the wording of the "already running" log line on a zip install.
- **A service install from an earlier release stays as open as it was: close it yourself (TKT-335).** The upgrade
  does not touch `/etc/lesto/config.env` and does not run the wizard, so nothing changes at the upgrade and no
  running board is locked. If that file has no `LESTO_AUTH=accounts` line, no public `LESTO_PUBLIC_URL` and the
  board has no user, it is still open without a login to everything that reaches its port on the machine,
  including a reverse proxy or a tunnel. If agents use it without a token, make their token first
  (`sudo lesto token create NAME --scope write --local`, then `LESTO_TOKEN` or `LESTO_TOKEN_FILE`), then
  set `LESTO_AUTH=accounts` in `/etc/lesto/config.env`: **if the file has a `LESTO_AUTH` line (for example
  `LESTO_AUTH=none`), change that line; a line appended after it is ignored, because the server takes the first
  line of a key.** If it has none, add the line. Then `sudo lesto service restart` and
  `sudo lesto setup --first-admin`. Running `sudo lesto setup` again does the same when you answer `no` to its
  last question; on a file that leaves the board open the wizard warns first and that question has no default
  (Enter asks again: type `yes` to keep it open or `no` to close it). `install.sh --reconfigure --unattended` without `LESTO_SETUP_ACCESS` also keeps it and warns on stderr.
  **A board that has a user, a checkout and a pipx install: nothing to do, nothing changes.** Scripts that install
  unattended and then use the board without a token must now either create one or set
  `LESTO_SETUP_ACCESS=local-only`.
- **Who is shown (TKT-320).** Nothing to run, no schema change, nothing stored is rewritten. **A board without
  users or tokens: nothing changes.** **A board whose agents write through a service token** (for example one
  shared `agents` token): names, faces and portraits stay as they are, in the board, the CLI and the MCP tools;
  the board adds a small ring after such a name, and a service token that names a user or another service token shows as
  `agents via NAME`, for old changes too. **Agents that run on a person's own token** (My tokens) read
  differently after the upgrade, old changes included: "claude" becomes "bob via claude" with bob's face, and
  the feed's "who" filter lists bob.
- **Your own tokens' changes are yours (TKT-320).** What an agent did with a token you made for yourself no
  longer counts as unread for you: no badge on the Activity button and no highlight on the card, as for what you
  do in the browser. Changes made through a service token still count.
- Scripts (TKT-320): the legacy `/api` returns `author` / `actor` as "bob via claude" for agents on a person's
  token, so a comparison with the agent's name alone stops matching there; read `agent` from `/api/v1` instead.
  `/api/v1` clients that validate answers against a strict copy of the old schema need the new OpenAPI document
  (`display` and `service` are new keys on attribution objects).
- Token expiry for members and viewers (TKT-318): nothing to run, no migration. No token is revoked or changed by
  the upgrade: a never-expiring token a member or viewer created before it keeps working, and so does one of a
  former admin. If you want them gone, an admin opens **All tokens** in the account menu, looks for the tokens of
  members and viewers that say "Never expires", revokes each there (or with `lesto token revoke ID`) and asks its
  user to create a new one in **My tokens**. A script that calls `POST /api/v1/me/tokens` as a member
  or viewer must send `expires_at`, at most 366 days ahead.
- **Portraits behind the login (TKT-327). Affected: a board that has user accounts (or otherwise requires a login)
  and uses portrait photos.** After the upgrade someone who is not signed in no longer gets the photos or the
  list of names; they see nothing new, because the board already sends them to the login page. A signed-in
  person sees the portraits as before, and so does every script or agent that sends its token (for example the
  agents' shared token): any valid session or token is enough, whatever its role or scope. A script that fetched
  `/static/faces/...` or read `photos` from `/meta` **without** a token must now send one. Nothing to run. A
  board with no user account is not affected.
- Dead tokens (TKT-326): nothing to run, no migration. Nothing is deleted at the upgrade itself. The first time a
  user creates a token after it, that user's revoked and expired tokens beyond the 20 most recent are deleted, and
  **My tokens**, **All tokens**, `GET /api/v1/tokens` and `lesto token list` stop showing them. If you want a list
  of every token there ever was, save `lesto token list --local` before upgrading; afterwards the record is the
  `account.token_created` and `account.token_revoked` events (written since TKT-248, so tokens revoked before
  that release have no event). A script that tells a revoked token by the text of the `401` should not: a deleted
  token answers `invalid token`.
- **Token-free mode behind a proxy (TKT-328). Affected: a board with no user account that people reach through a
  reverse proxy other than `tailscale serve`** (nginx, Caddy, Apache, a tunnel) while `LESTO_PUBLIC_URL` is unset
  or names a loopback or `*.ts.net` address. It was open to everyone the proxy let in; after the upgrade those
  requests get `401` "this request came through a proxy". To fix it: set `LESTO_PUBLIC_URL` to the address people
  open, restart, and create the first admin with `lesto user add NAME --admin --local` (packaged install:
  `sudo lesto setup --first-admin`); scripts and agents then need a token. Not affected: a board behind
  `tailscale serve` opened by its `*.ts.net` name (if `LESTO_PUBLIC_URL` is set to a `*.ts.net` address it must
  be the name people open), any board that already has a user or requires accounts, and programs on the machine
  itself: the CLI, the MCP server, curl, a browser at `http://127.0.0.1:<port>` or `http://localhost:<port>`.
  Also affected, rarely: a local script without a token that speaks HTTP/1.0 (`curl -0`, ApacheBench `ab`, a
  hand-written `nc` request) or sends `X-Forwarded-*` or `Via` itself, and a client whose `http_proxy` setting
  sends requests for `127.0.0.1` through a local proxy: use HTTP/1.1 without those headers, set
  `no_proxy=127.0.0.1,localhost`, or use a token. `/api/v1/health` and `/api/health` still answer everyone.
- The deploy guide (TKT-297): documentation only, nothing to do.
- File modes (TKT-329), for a checkout, pip or pipx install (the installer's service: nothing changes, nothing to
  do). Nothing that exists is touched: your data directory, `lesto.db`, `config.env` and the snapshots you have
  keep their modes. From this version on, new snapshots, exports and mirror copies are `0600` and new folders
  `0700`. If your data directory is `0755` (the default until now), the board shows a banner and `server.log`
  one line at each start until you run `chmod 700 <data dir>`; no restart is needed after it. If another account
  reads the snapshots or the mirror folder (a backup job under its own user, a shared NAS folder), set
  `LESTO_UMASK=027` (group) or `022` (as before) in `config.env` before the upgrade. A monitor that expects
  `warning_codes` to be empty will see `data_dir_open` until then.
- The log's mode (TKT-323): nothing to do. A `server.log` that is 0600 today stays so until its next rotation;
  to open it to the group at once: `sudo chmod 640 /var/log/lesto/server.log`. Rotated files (`server.log.1`...)
  keep the mode they have. Outside a service install a `server.log` the server creates is now 0640 under every
  umask (it was 0640 under the usual 022 already, and never readable by others).
- Reserved token names and the test-seams warning (TKT-330): nothing to do. A script that creates a service token
  named `web`, `system` or `anonymous` now gets `400`; pick another name. To see whether you have such a token:
  `lesto token list` (admin). It keeps working; replace it when convenient. `LESTO_TEST_SEAMS` should not be
  in any `config.env` or unit: if the new warning appears, remove it and restart.
- `HEAD` on `/api/v1` (TKT-319): nothing to do. If a monitor or proxy check probes `/` or `/api/health` with
  `HEAD`, it still gets `501`: point it at `/api/v1/health`.
- A server from pip (TKT-310): nothing to do on an install made by `install.sh`; its unit is written byte for byte
  as before. Three things changed for everyone else. (1) The refusal of `lesto service install|start|restart`
  outside a server install has new wording. (2) As root, `lesto service stop` and `lesto service uninstall` are
  now refused too from an install that cannot be a service (pipx, a checkout); the message gives the command that
  does it by hand (`sudo systemctl stop lesto.service`; to remove: `sudo systemctl disable --now lesto.service;
  sudo rm /etc/systemd/system/lesto.service; sudo systemctl daemon-reload`). (3) `sudo lesto setup` from such an install
  is refused before it asks anything; it used to fail at the end for want of the service account. A unit written
  by one install (the zip's, or a venv's) is never rewritten by another: uninstall it from its own install first.
  The installed `lesto` and `lesto mcp` (not a checkout's) now use the port in `/etc/lesto/config.env` when that
  file exists and no `LESTO_URL` is set: a pipx user on a machine that also runs the service reaches the service,
  not port 7777. Set `LESTO_URL` (for example `http://127.0.0.1:7777`) to talk to another server.
- **Behind a TLS proxy, set `LESTO_PUBLIC_URL=https://...` if it is not set** (TKT-258). Current browsers are not
  affected either way. An older browser (one that sends no `Sec-Fetch-Site`, such as Safari before 16.4) can
  then no longer sign in or save changes through an https proxy, Tailscale Serve included, unless
  `LESTO_PUBLIC_URL` is the https address people open: Lesto never learns from the proxy that the page was
  https. The same holds for a proxy that rewrites the `Host` header or serves the board on an unusual port.
- **A script that signs in with a password** (not a token) and sends an `Origin` header must send the address it
  connects to, port included, for example `Origin: http://127.0.0.1:7777`. Scripts with a token need no change.
- A client that retries on `503` after a login may see it sooner (after 2 seconds, not 15) and with
  `Retry-After: 1`. No setting changed its name or default.
- **If `LESTO_PUBLIC_URL` is a public address and the instance has no user account**, the board stops being
  token-free at this upgrade: requests without a login or a token get `401`. Create the first admin at the
  terminal (`lesto user add NAME --admin --local`) and give scripts and agents a token
  (`lesto token create NAME --scope write --local`). Nothing changes when the address is a `*.ts.net` or loopback
  name, when `LESTO_PUBLIC_URL` is unset, or when the instance already has a user.
- **If `config.env` has `LESTO_AUTH=none` and a public `LESTO_PUBLIC_URL`**, the server refuses to start. Remove
  the `LESTO_AUTH` line.
- **If `LESTO_PUBLIC_URL` is not an `http://` or `https://` URL** (for example a bare `board.example.com`), it now
  counts as public: write the full `https://...` address.
- With a public `LESTO_PUBLIC_URL` and no `LESTO_ALLOWED_HOSTS`, `*.ts.net` names are no longer answered. If the
  same server is also opened through Tailscale Serve, set `LESTO_ALLOWED_HOSTS=*.ts.net`.
- Security events (TKT-248): nothing to run and no schema change. Account changes made before the upgrade have no
  events; the feed starts recording them with this version. If you run a script or bot on the feed with an
  **admin** token, it now also receives `account.*` events: clients that skip unknown types (as the API asks) need
  no change, and one that should not see them can use a `read` or `write` token. On a server with a public
  address, `account.login_burst` events hold client IP addresses, which are personal data: they stay in the
  database and its snapshots like the rest of the feed.
- The first administrator (TKT-257): nothing to do on an existing install. An upgrade or a repair with `install.sh`
  does not ask for one; `--reconfigure` does, when no user exists. If you create the first user this way on an
  install that worked without a login until now, the board starts asking for a login and scripts need a token
  (`lesto token create ... --local`), exactly as after `lesto user add`. `lesto setup` now refuses arguments it
  does not know without repeating them.
- Own tokens and password resets (TKT-295, TKT-256): nothing to do. No schema change, and existing tokens,
  sessions and routes behave as before. The web app's users and tokens dialogs (TKT-246) need nothing either:
  they are in the account menu after the update, once you are signed in. A password reset
  still leaves the user's tokens alone unless you add `--revoke-tokens` (or `revoke_tokens: true`); if your own
  runbook says "reset, then revoke the tokens", it can now be one command. The new setting
  `LESTO_MAX_TOKENS_PER_USER` is optional (default 20); it limits only tokens users create for themselves.
- Rate limits (TKT-111): nothing to run, and no schema change. The limits are on from the first start of this version on every server
  that asks for a token or a login; a token-free server on loopback is not limited for its local caller.
- **One token shared by many agents has one budget**: 300 writes a minute, 30 at once. If such a token's agents
  see `429 rate limit reached for write requests`, raise `LESTO_RATE_WRITE` (and `LESTO_RATE_READ`) in
  `config.env` and restart, or give the agents tokens of their own.
- **Behind a reverse proxy**, make sure it sends `X-Forwarded-For` and that its address is in
  `LESTO_TRUSTED_PROXIES` (loopback is by default). Otherwise all its clients count as one address and share the
  6000 a minute.
- A script that writes in bulk should wait `Retry-After` seconds on a `429` and send the request again.
- Nothing to run, no schema change. The first successful login after the upgrade creates `device.key` (32 bytes,
  mode 600) in the data dir; the user Lesto runs as must be able to write there, as it already does. It is not part
  of snapshots and does not need a backup.
- Everyone's first login after the upgrade sets the device cookie. Until then a browser counts as a new device,
  which matters only while someone is guessing at that username.
- If people reach Lesto through a reverse proxy on another machine, make sure it is in `LESTO_TRUSTED_PROXIES` and
  sends `X-Forwarded-For`. Otherwise every login counts as coming from the proxy's address, and five wrong
  passwords for a name there block that name for everyone behind it, as before this change.
- Optional: `LESTO_LOGIN_ALLOW=203.0.113.0/24,198.51.100.7` in `config.env` for your office or VPN exit.
- If your team shares one address (an office, a VPN exit), add it to `LESTO_LOGIN_ALLOW` so failed logins from
  it can never block a colleague's first sign-in (TKT-325). **`LESTO_LOGIN_ALLOW` now does more than before:** an
  address on it is never blocked as an address, so from it only the limit of 5 per name bounds password
  guessing. If you set it already, check that it lists only networks you trust. Nothing to run, no schema change.
- The slow lane's shorter wait (TKT-324) needs nothing: no setting, no schema change, and the `429` answer keeps
  its shape. A script that waits `Retry-After` seconds after a `429` from the login now gets in on its next try
  unless the guessing went on meanwhile.
- Scripts that sign in: a login now answers with two `Set-Cookie` headers. The session cookie is the first. The
  text of the `429` message changed; rely on the status, the code `rate_limited` and `Retry-After`.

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

[Unreleased]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.7.1...HEAD
[0.7.1]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.11...v0.7.0
[0.6.11]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.10...v0.6.11
[0.6.10]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.9...v0.6.10
[0.6.9]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.8...v0.6.9
[0.6.8]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.7...v0.6.8
[0.6.7]: https://github.com/LosBandolero/lesto-agentic-board/compare/v0.6.6...v0.6.7
[0.6.6]: https://github.com/LosBandolero/lesto-agentic-board/releases/tag/v0.6.6
[0.2.0]: #020---2026-11-13
[0.1.0]: #010---2026-11-10
