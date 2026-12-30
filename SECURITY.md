# Security policy

## Reporting a vulnerability

Please report security problems privately. Do not open a public issue, pull request or discussion for them.

- **Preferred:** GitHub's private vulnerability reporting. In
  [LosBandolero/lesto-agentic-board](https://github.com/LosBandolero/lesto-agentic-board), open the **Security**
  tab, then **Report a vulnerability**. Only the maintainer sees the report.
- **If you can't use GitHub:** write to GrigAvag@gmail.com.

Helpful to include: the Lesto version (`VERSION`, or `GET /api/health`), how Lesto is run (loopback only,
Tailscale, a reverse proxy, something else), whether it has user accounts, steps to reproduce, and what an attacker
gains.

## What to expect

Lesto is maintained by one person in about five hours a week. There is no SLA, but security reports come
before everything else:

- We aim to acknowledge a report within a few days.
- We confirm or reject it, agree a fix and a disclosure date with you, and credit you in the release notes
  unless you prefer not to be named.
- A fix ships as a new version of the latest release, followed by a public advisory.

## Supported versions

Lesto is pre-1.0. Only the **latest release** gets security fixes. Upgrade to it before reporting, if you can.
Releases are not signed, and no signed checksums are published: get the code from the repository above, over HTTPS.

| Version          | Supported |
| ---------------- | --------- |
| latest 0.x       | yes       |
| older releases   | no        |

## Threat model

**Lesto is for a small team that trusts each other, on one machine. It is supported on a public address for a small
team when it runs as a service install (the release zip, or pip in a virtual environment made by root), with
accounts, behind a TLS proxy, with `LESTO_PUBLIC_URL` set to its https address. It is also fine over loopback or a
private network such as Tailscale. It has had no independent security audit and has no multi-factor sign-in yet.**
Do not expose a checkout, `lesto serve` or a pipx install to the internet: those are for one person on one machine.

### What has been checked

The service install, with accounts, a first administrator and a TLS proxy, was run on Debian 12 and Ubuntu 24.04
(arm64) in local virtual machines: installation, upgrade, refusal of the two install routes mixing, the login, and a
request through nginx and Caddy proxies with no user. It has not been run on x86_64, on a machine with SELinux
enforcing (RHEL, Rocky, Alma, Fedora), behind a real domain, or exposed to the internet. Treat those as untried. The
code was reviewed by its maintainers and tested by a QA pass per change; nobody outside the project has audited it.

Also not part of these runs: the macOS service install (the LaunchDaemon), Tailscale (Serve and Funnel) and Caddy or
nginx on a real domain. All of this applies to releases after 0.6.11: 0.6.11 and earlier do not have the service
install described here. The steps for a public address are in
[docs/deploy-public-server.md](docs/deploy-public-server.md).

### What protects an instance

- **Loopback by default.** The server binds to `127.0.0.1`. Any other bind is refused without
  `LESTO_ALLOW_REMOTE=1`, and then always requires a login or a token.
- **A service install requires accounts from its first start.** `lesto setup` writes `LESTO_AUTH=accounts` unless
  the operator answers that the board is used on one machine only; until the first administrator is made at the
  terminal (`sudo lesto setup --first-admin`), the board serves only its login page: until someone signs in,
  every request for the board's data is refused with `401`; health, metadata, the OpenAPI document and the login
  request itself answer without a login (the page and the web app's files are served too: see the last bullet), and
  programs on the machine need a token
  (`sudo lesto token create admin --scope admin --local`). With a public address in `LESTO_PUBLIC_URL`, or a network
  bind other than loopback, accounts are required: `LESTO_AUTH=none` with a public address stops the server at
  start-up, and with a network bind it is ignored with a warning. A service whose settings file is missing requires
  accounts. `LESTO_AUTH=none` in the service's own environment overrides that, as the operator's explicit choice. An
  upgrade does not close an existing service install: add `LESTO_AUTH=accounts` to `/etc/lesto/config.env` and
  restart (see the CHANGELOG, Upgrading).
- **Token-free mode, where accounts are not required.** This is the default of a checkout, `lesto serve`, a pipx
  install, and of a service install whose operator chose "this machine only" or which was set up before this
  release. On a loopback bind with no user account and no public `LESTO_PUBLIC_URL`, a request without credentials
  is the local admin: every process on the machine, and every device that reaches Lesto through `tailscale serve`. A
  request that visibly came through another reverse proxy (a forwarding header such as `X-Forwarded-For` or `Via`,
  or an HTTP/1.0 request line) or through Tailscale Funnel is refused with `401`. That is a safety net, not a
  boundary: a proxy that sends no such header, speaks HTTP/1.1 and presents a loopback `Host` (nginx with
  `proxy_http_version 1.1`, or Caddy with `Host` rewritten and forwarding headers removed) cannot be told from a
  local program, and its visitors are the admin. While `LESTO_PUBLIC_URL` is unset, a proxy that passes a visitor's
  own `Host: x.ts.net` is taken for `tailscale serve`. Never put a proxy or a tunnel in front of a token-free board;
  set `LESTO_PUBLIC_URL` and make the first administrator first (`sudo lesto setup --first-admin`, or
  `bin/lesto user add NAME --admin --local` on a checkout), or set `LESTO_AUTH=accounts`.
- **Accounts and roles** ([ADR-0017](docs/adr/0017-user-accounts-sessions-and-roles.md)): local users with the
  instance-wide roles `viewer` (read), `member` (read and write) and `admin`. Passwords are stored with scrypt (or
  PBKDF2-HMAC-SHA256 where Python has no scrypt), sessions are server-side behind an `HttpOnly; SameSite=Lax`
  cookie, cookie writes are checked for same origin, and failed logins are throttled.
- **API tokens** with `read`, `write` and `admin` scopes for scripts and agents. Only their hashes are stored. Every
  user manages their own tokens, which are at most as strong as their role, can be made only from a signed-in
  browser session (a user's own token cannot make tokens; an admin-scope token can make service tokens, see the
  limits below), and for a member or a viewer expire within 366 days. An admin makes service tokens for agents.
- **Rate limits.** Each token or signed-in user gets 1200 reads and 300 writes a minute, and each client address
  6000 requests a minute; over a limit the answer is `429` with `Retry-After` and nothing was done
  ([docs/reference.md](docs/reference.md#rate-limits-tkt-111)).
- **Login throttle.** Wrong passwords are counted per username and address and per address, and block the address
  they came from, never the username: five wrong passwords for one name block that name from that address only, and
  twenty block every new sign-in from the address. A browser that has signed in as a user before carries a signed
  device cookie, and an address in `LESTO_LOGIN_ALLOW` is trusted; both are let past the address block and the slow
  lane below. Unknown and known usernames are answered alike.
- **Security events.** Changes to accounts (users made or changed, passwords reset or changed, tokens made or
  revoked, sessions ended, a login burst) are recorded, and only an admin can read them.
- **Browser protections:** a Host allow-list (DNS rebinding), JSON-only writes with Origin checks (CSRF), request
  size and field limits, a connection cap and a read timeout, and strict security headers (CSP,
  `frame-ancestors 'none'`; HSTS under an `https://` `LESTO_PUBLIC_URL`). See
  [docs/reference.md](docs/reference.md#request-checks).

### What it does not do

- **No TLS.** Put Tailscale Serve or a TLS proxy in front ([docs/operating.md](docs/operating.md#7-remote-access))
  and set `LESTO_PUBLIC_URL=https://...`, so the session cookie is `Secure`. Never send passwords or tokens over
  plain HTTP on a network.
- **No MFA, no single sign-on, no self-registration, no password reset by email, no independent audit.** One shared
  token for several agents is allowed but attributes their actions to the token, not to a person; give each agent
  its own.
- **Limits, known and accepted:**
  - The roles are instance-wide: no per-project permissions. Every user can read every project, and `member` can
    change any ticket.
  - An `admin` token or session is full control by design: it can create admins and mint service tokens, and set
    any user's password, its own included, without the current one, so stolen admin credentials can create a way
    back in. After one is lost: disable the account, reset the password with the tokens revoked, then review the
    Users and All tokens screens. The rule that a login is needed for a token applies to `member` and `viewer`.
  - Sessions are not capped per user, and successful logins are not limited per user (only wrong passwords are
    counted per username and address, as written below). A successful login is limited only by the per-address and
    per-token limits: a valid
    account can open many sessions and slow other sign-ins, because every login costs one password hash. Idle and
    expired sessions are pruned.
  - Lesto does not rate limit health, the page or the web app's static files (API metadata and the OpenAPI document
    count against the per-address limit, and against the caller's read limit when signed in), and does not cap the size of the database: every signed-in user can
    write up to the write limit (300 requests a minute, each with an event), and events are kept for ever. Put a
    limit on health and the static files at the proxy and watch the disk.
  - Version and build are shown without a login (health and metadata), so a stranger can see which release runs.
  - A user with a shell on the machine can send `X-Forwarded-For` (loopback is a trusted proxy by default) and
    choose the address the login throttle counts; the per-username limit still holds, and a local user is outside
    the threat model anyway.
  - Under an https `LESTO_PUBLIC_URL`, the same-origin check for browser writes still accepts this machine's own
    names (`localhost`, the host name) when the browser sends no `Sec-Fetch-Site` header. Current browsers send it,
    and `SameSite=Lax` cookies are not sent on such a cross-site request, so this has no known path.
  - `pip` and `pipx` installs take dependencies within the ranges in `pyproject.toml` at install time; the
    hash-pinned `requirements/*.lock` apply to `bin/setup` (the checkout and venv path).
- **Guessing at a username can slow that person's login from a new device.** Wrong passwords block the address
  they come from, never the username. But while someone keeps up more than 10 wrong passwords a minute for one
  username from several addresses, a login for it from a browser that has never signed in as that user is refused
  with a wait of at most 10 seconds after the latest wrong guess, and while the guessing goes on it is refused almost
  every time. It is back to normal 10 seconds after the guessing stops. Browsers that have signed in before,
  addresses in `LESTO_LOGIN_ALLOW`, open sessions and API tokens are not affected
  ([lock-out recovery](docs/operating.md#6-backups-and-restore)).
- **People who share an address share its block.** Twenty wrong passwords from one address block every new sign-in
  from that address for 30 seconds, doubling to 15 minutes while it goes on. A browser that has signed in as that
  user before, and any address in `LESTO_LOGIN_ALLOW`, are let through; a new device is not. For an office or VPN
  address you know, list it in `LESTO_LOGIN_ALLOW`.
- **No defence against the machine itself.** Whoever can read or write the data directory, or run commands as the
  server's user, has full control. Database snapshots and mirror copies hold password and session hashes: protect
  them like the database.
- **A running install is only as safe as root's habits.** The service install refuses a virtual environment, a link
  or a search-path entry that a non-root user can write, but root still runs whatever it is told to start: never
  run `sudo python3 -m lesto` (or any `sudo python`) from a directory others can write, never `sudo -E` with
  `PYTHONPATH` set. Use `sudo lesto`.
- **`actor` is not authenticated.** It is a self-declared label: the name an agent gives itself. The authenticated
  identity is the user or the token. For a person (a login, or a token the person made) the board, the CLI, the
  MCP tools and the API's `display` always show the user first and the claim after "via" (`bob via claude`). A
  **service token** shows the name its agent claims, marked as a token's (`service: true`), and cannot show as a
  user or as another service token (`agents via alice`); among themselves, agents that share one service token can still
  claim each other's role names. Two places carry the claim alone for everyone: a ticket's `created_by` in the
  legacy `/api` and inside event payloads (`data.ticket.created_by`), and the text of Telegram notifications.
- Health (`ok`, version, build), API metadata without the team's portraits and workflow labels, the OpenAPI document
  and the web app's static files are served without a login. Portrait photos are served without a login only while
  the instance is token-free; once accounts are required they need a session or a token.

### Scope of reports

In scope: authentication bypass, a role or token scope doing more than it may, session theft or fixation, stored or
reflected script injection, bypasses of the browser protections, ways for a web page or a remote host to read or
change data, secrets leaking into responses, exports or logs, crashes or data loss caused by crafted requests, and
anything that escapes the data directory.

Out of scope: what an unauthenticated caller can do on an instance in token-free mode through the normal API (the
documented design), what a person can do within their role, attacks that need access to the machine or its data
directory, denial of service by flooding an instance you exposed to the internet, and the slowed and blocked sign-ins above.
