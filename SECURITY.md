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

**Lesto is for a small team that trusts each other, on one machine, reached over loopback, a private network or a
TLS proxy. Do not expose it to the open internet.** It has had no independent security audit.

### What protects an instance

- **Loopback by default.** The server binds to `127.0.0.1`. Any other bind is refused without
  `LESTO_ALLOW_REMOTE=1`, and then always requires a login or a token.
- **Token-free until the first user.** On a loopback bind with no user account, a request without credentials is the
  local admin. That includes every process on the machine, and every device that reaches Lesto through
  `tailscale serve` or a proxy on the same machine. Before sharing an instance, create a user
  (`bin/lesto user add NAME --admin --local`) or set `LESTO_AUTH=accounts`.
- **Accounts and roles** ([ADR-0017](docs/adr/0017-user-accounts-sessions-and-roles.md)): local users with the
  instance-wide roles `viewer` (read), `member` (read and write) and `admin`. Passwords are stored with scrypt (or
  PBKDF2-HMAC-SHA256 where Python has no scrypt), sessions are server-side behind an `HttpOnly; SameSite=Lax`
  cookie, cookie writes are checked for same origin, and failed logins are throttled.
- **API tokens** with `read`, `write` and `admin` scopes for scripts and agents. Only their hashes are stored.
- **Browser protections:** a Host allow-list (DNS rebinding), JSON-only writes with Origin checks (CSRF), request
  size and field limits, a connection cap and a read timeout, and strict security headers (CSP,
  `frame-ancestors 'none'`; HSTS under an `https://` `LESTO_PUBLIC_URL`). See
  [docs/reference.md](docs/reference.md#request-checks).

### What it does not do

- **No TLS.** Put Tailscale Serve or a TLS proxy in front ([docs/operating.md](docs/operating.md#7-remote-access))
  and set `LESTO_PUBLIC_URL=https://...`, so the session cookie is `Secure`. Never send passwords or tokens over
  plain HTTP on a network.
- **No per-project permissions.** Every user can read every project. `member` can change any ticket.
- **No MFA, single sign-on, self-registration or password reset by email.**
- **No rate limiting of the API.** Only logins are throttled, and anyone who reaches the login page can lock a known
  username out for up to 15 minutes at a time.
- **No defence against the machine itself.** Whoever can read or write the data directory, or run commands as the
  server's user, has full control. Database snapshots and mirror copies hold password and session hashes: protect
  them like the database.
- **`actor` is not authenticated.** It is the name an agent gives itself; the authenticated identity is the user or
  the token.
- Health (`ok`, version), API metadata, the OpenAPI document, the web app's static files and portrait photos are
  served without a login.

### Scope of reports

In scope: authentication bypass, a role or token scope doing more than it may, session theft or fixation, stored or
reflected script injection, bypasses of the browser protections, ways for a web page or a remote host to read or
change data, secrets leaking into responses, exports or logs, crashes or data loss caused by crafted requests, and
anything that escapes the data directory.

Out of scope: what an unauthenticated caller can do on an instance in token-free mode through the normal API (the
documented design), what a person can do within their role, attacks that need access to the machine or its data
directory, denial of service by flooding an instance you exposed to the internet, and the login lock-out above.
