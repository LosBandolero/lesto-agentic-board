# Deploy Lesto on a server with your own domain

> **Status: run in local virtual machines, not yet on a real server with a real domain.** The pip route of
> section 4, the release-zip route, Caddy and nginx in front of the server, the closed default of a server install, the first
> administrator and its token, a service started without its settings file, and the login lock-out were run on
> Debian 12 and Ubuntu 24.04 (arm64) in local VMs with real systemd. What that run did **not** cover is listed in
> [the last section](#12-what-was-and-was-not-verified); the notes marked *not yet run on a real server* below refer
> to those parts.

> **Which Lesto version this needs.** The server route in this page (pip in a root-owned venv, `lesto service install`
> from it, `lesto setup --first-admin`), the public-address mode, the rate limits and the users and tokens screens
> are **not in Lesto 0.6.10, and not in 0.6.11 either** (0.6.11 is a security-only release cut from 0.6.10). They need
> **a release newer than 0.6.11**. Before you start, run `lesto --version` (or `pip index versions lesto`) and read
> the [CHANGELOG](../CHANGELOG.md): if the commands below are not in your version, wait for the release that has them.

This is the path for putting Lesto on a Linux server of your own, behind your own domain such as
`lesto.somecompany.com`, with HTTPS from a reverse proxy, real user accounts for people and API tokens for agents.
When you are done, your team opens `https://lesto.somecompany.com`, signs in, and their agents (Claude, Codex,
Gemini and others) reach the same board with tokens of their own.

How it fits together: Lesto runs as a system service and listens on `127.0.0.1` only. The reverse proxy (Caddy
below, nginx as the second choice) is the only thing that listens on the internet; it holds the TLS certificate and
forwards requests to Lesto. Lesto's own login and tokens decide who may do what.

## Contents

1. [Which install is for what](#1-which-install-is-for-what)
2. [What you need](#2-what-you-need)
3. [DNS and server hygiene](#3-dns-and-server-hygiene)
4. [Install Lesto on the server (pip, in a root-owned venv)](#4-install-lesto-on-the-server-pip-in-a-root-owned-venv)
5. [What the public address changes](#5-what-the-public-address-changes)
6. [The reverse proxy](#6-the-reverse-proxy)
7. [Users, roles and tokens](#7-users-roles-and-tokens)
8. [Rate limits and login lock-out](#8-rate-limits-and-login-lock-out)
9. [Day two: logs, health, backups, upgrades](#9-day-two-logs-health-backups-upgrades)
10. [Troubleshooting](#10-troubleshooting)
11. [What is not there yet](#11-what-is-not-there-yet)
12. [What was and was not verified](#12-what-was-and-was-not-verified)

## 1. Which install is for what

| You want | Use | Notes |
|---|---|---|
| Lesto for yourself, on your own laptop or workstation: the board, `lesto serve`, `lesto mcp` for your agents | **`pipx install lesto`** (or `uvx lesto serve`) | Runs in the foreground as you. It cannot be the system service, and `lesto service install` refuses it on purpose. |
| A server for a team, as a system service | **pip in a virtual environment that root owns**, at `/opt/lesto-venv` (this page, section 4) | The route this page leads with. Linux with systemd. |
| A server for a team, from a downloaded installer | **The release zip with `install.sh`** | Same service, same folders. No release zips are published yet. See [operating.md, Packaged install](operating.md#packaged-install-the-installer). |
| macOS, or a service in a checkout | `bin/install-service` in a clone | [operating.md](operating.md#1-installing-and-running-as-a-service). Not covered here. |

A person's machine and the server are different installs of the same program. A pipx `lesto` on a laptop reaches
the server by address and token (section 7); it does not need the server's service.

## 2. What you need

- A Linux server with systemd, a **public IPv4 address** (IPv6 optional), and Python 3.10 or newer with the `venv`
  module (Debian 12 and Ubuntu 24.04 qualify; this page was written for those two, and was run on arm64 only; x86_64 was not run). Lesto runs one
  board for one team: one instance, one database
  ([ADR-0005](adr/0005-one-instance-per-team.md)). The size of server this takes has not been measured; the
  real-server test is where a number will be written down.
- **A domain you control**, where you can add a DNS record.
- **Ports 80 and 443 reachable from the internet.** Port 80 is for the certificate authority's challenge and the
  redirect to HTTPS.
- Root access (`sudo`) on the server.

Replace `lesto.somecompany.com` with your own name throughout.

## 3. DNS and server hygiene

**DNS first.** Make the name point at the server before the proxy starts: the certificate authority looks the name
up.

| Type | Name | Value |
|---|---|---|
| `A` | `lesto.somecompany.com` | the server's IPv4 address |
| `AAAA` | `lesto.somecompany.com` | the server's IPv6 address (only if it has one and ports 80 and 443 work over it) |

```bash
dig +short lesto.somecompany.com        # from another machine: prints the server's address
```

A `CAA` record is optional; if you add one it must allow the authority your proxy uses (Caddy: Let's Encrypt or
ZeroSSL).

**Hygiene, short and not specific to Lesto.** Do these on a new server before anything else:

- A non-root user with `sudo`, ssh keys only (no password login, no root login over ssh). See the
  [Ubuntu](https://documentation.ubuntu.com/server/how-to/security/openssh-server/) and
  [Debian](https://wiki.debian.org/SSH) guides.
- A firewall that allows only 22, 80 and 443. With `ufw` (on Debian `sudo apt install ufw` first):

  ```bash
  sudo ufw default deny incoming
  sudo ufw default allow outgoing
  sudo ufw allow 22/tcp
  sudo ufw allow 80/tcp
  sudo ufw allow 443/tcp
  sudo ufw enable
  ```

  **Keep your current ssh session open** while you do this, and **test a second ssh login from another terminal
  before you close the first**. A firewall that blocks port 22 locks you out of the server.

  Never open Lesto's own port. If your provider has a firewall of its own, allow the same three ports there.
- Automatic security updates: `sudo apt install unattended-upgrades`, then
  `sudo dpkg-reconfigure -plow unattended-upgrades`.

*Run in local VMs; not yet on a real server with a real domain (section 12).*

## 4. Install Lesto on the server (pip, in a root-owned venv)

> **This route was run on Debian 12 and Ubuntu 24.04 (arm64), in local VMs, with a wheel built from the source tree**
> instead of a release from PyPI, and it worked as written below apart from the corrections in this page. It has not
> been run on x86_64 or on a server of a cloud provider; section 12 lists exactly what was and was not covered.

The condition that matters: Lesto must be installed into **a virtual environment that root made and filled**.
`lesto setup` and the service run as root from that Python, so if another user could change a file in it, that user
could become root. Before root does anything, `lesto` checks this and refuses (exit 2, nothing changed, the message
names the path and the fix) when it is not so. That is why a `pipx` or `pip install --user` install cannot be the
service. Details and limits of the check:
[operating.md, Server from pip](operating.md#server-from-pip).

The commands, in order:

```bash
sudo apt-get update && sudo apt-get install -y python3 python3-venv
sudo python3 -m venv /opt/lesto-venv
sudo /opt/lesto-venv/bin/pip install lesto
sudo ln -sfn /opt/lesto-venv/bin/lesto /usr/local/bin/lesto
sudo lesto setup
sudo lesto service install
sudo lesto setup --first-admin
```

What each one does:

1. **The venv and the install.** `python3-venv` is its own package on Debian and Ubuntu. Use the distribution's
   `python3` and `/opt/lesto-venv`: a venv or a Python under `/usr/local` is refused on Debian. For PostgreSQL
   install `lesto[postgres]` instead (see [operations/postgres.md](operations/postgres.md)). The link in
   `/usr/local/bin` lets `sudo lesto` find the command (`-sfn` so that a second run does not fail with "File exists");
   without it type `sudo /opt/lesto-venv/bin/lesto`. Run `pip` as root with the **default umask 022**: under a
   root shell's `umask 077` (common after writing a password file) the installed files are unreadable by the `lesto`
   account, and the service then fails at its next start. **Never run `sudo python3 -m lesto` (or any
   `sudo python`) from a directory that others can write:** Python would import a `lesto/` folder found there, as
   root, before any check. Use `sudo lesto`.
2. **`sudo lesto setup`** creates the account `lesto` and the folders `/etc/lesto`, `/var/lib/lesto` and
   `/var/log/lesto` if they are missing, then asks, in this order: the database (choose `sqlite`), the port (the
   default is the first free one from 7654 up, usually **7654, not 7777**), the network (choose `loopback`: Lesto
   stays on `127.0.0.1`, the proxy is on the same machine) and **the public web address**. Answer it with the
   address people will open:

   ```text
   https://lesto.somecompany.com
   ```

   The prompts, as the wizard prints them (Enter takes the default in brackets; the last line is what you type):

   ```text
   Database (sqlite or postgresql) [sqlite]:
   Port [7654]:
   Network: loopback (this machine only) or all (every interface).
   Network (loopback or all) [loopback]:
   Public web address: the address people open in a browser when a domain and a TLS proxy point at this server, e.g. https://lesto.example.com (blank if none; "none" removes the current one).
   Public web address (blank if none): https://lesto.somecompany.com
   Access: accounts are required with a public web address, so opening the board without a login is not offered.
   ```

   **Accounts are on by default.** On a server install (this pip route and the release zip) the wizard writes
   `LESTO_AUTH=accounts` into `/etc/lesto/config.env`, with or without a public address: from its first start the
   board shows only its login page and lets nobody in without a login or a token, whether or not a user exists
   yet. If you leave the public address blank, the wizard asks one more question, `Open without a login on this
   machine only? Only choose this if nothing, no proxy or tunnel, forwards to this port (yes or no) [no]:`. On a
   server that a proxy will point at, the answer is `no` (or Enter). `yes` is for a board that only programs on
   the same machine use; it cannot be chosen together with a public address or with the network `all`. (With a
   `*.ts.net` address the question names `tailscale serve` and rules out Funnel and every other proxy.)

   **It writes `/etc/lesto/config.env` at once after the last answer; there is no confirmation step** (a "y" typed after
   the address is ignored). Answering `none` to the public-address question removes `LESTO_PUBLIC_URL` immediately.
   The board stays closed all the same, because the `LESTO_AUTH=accounts` line stays; the wizard then asks the
   question above, and only a typed `yes` would open the board to this machine. On a server behind a proxy, never
   answer `none`, and never answer `yes`. A server set up by an older version has no `LESTO_AUTH=accounts` line:
   there `none` makes the board token-free on the next start while no user exists. Set `LESTO_AUTH=accounts` in the file first (change a `LESTO_AUTH` line that is there, because the first line
   of a key counts and a line added after `LESTO_AUTH=none` is ignored; add the line when there is none), then
   `sudo lesto service restart`. The old file is kept as `config.env.bak`, and a re-run offers the current address as the default. **To run
   the wizard again**, stop the service first (`sudo lesto service stop`): while the server runs, `lesto setup`
   refuses (exit 2: "a Lesto server is running ... Stop the service first"). Editing `config.env` by hand and
   `sudo lesto service restart` also works. Write the full address with `https://`: `http://` makes the wizard warn that
   passwords would cross the network unencrypted. Section 5 says what this one answer changes. For a repeatable
   install, answer unattended with `LESTO_SETUP_DB=sqlite`, `LESTO_SETUP_BIND=loopback`, `LESTO_SETUP_PORT=auto`,
   `LESTO_SETUP_PUBLIC_URL=https://lesto.somecompany.com` and `LESTO_SETUP_ACCESS=accounts` (the default on a
   first run; the other value is `local-only`, anything else is refused with exit 2 and nothing is written)
   (`sudo lesto setup --unattended --answers-file FILE`; the file is `KEY=VALUE` lines).
3. **`sudo lesto service install`** writes `/etc/systemd/system/lesto.service`, enables it and starts it. The first
   start creates the database. The unit runs `/opt/lesto-venv/bin/python3 -I -m lesto serve` as the account `lesto`.
   The command asks systemd twice, 2 seconds apart, whether the service is up, and prints
   `enabled; started, but NOT running` and exits 1 when it is not: look at `journalctl -u lesto.service` and
   `/var/log/lesto/server.log`, fix the cause, then `sudo lesto service restart`. It does not wait for the board
   to answer; the check below does.

   **If you ran this without step 2**, there is no `/etc/lesto/config.env`. The service then starts on port 7777,
   requires accounts and shows only its login page (the API answers `401`, also through a proxy), and the command
   ends with "No /etc/lesto/config.env: Lesto requires accounts ..." and the commands to run:
   `sudo lesto service stop`, `sudo lesto setup` (step 2), `sudo lesto service start`, then step 4. The log says
   ``no settings file at /etc/lesto/config.env: accounts are required until `sudo lesto setup` has written one``
   at every start until the file exists. If instead the command ends with a `WARNING` that `config.env` "has no
   LESTO_AUTH=accounts line", your settings file leaves the board open while it has no user (an install set up
   by an older version, or the wizard answered "open on this machine only"): close it with the steps the
   warning prints (set `LESTO_AUTH=accounts` in the file, `sudo lesto service restart`, then step 4) before you
   put a proxy in front.
4. **`sudo lesto setup --first-admin`** asks for a user name and a password (twice, never shown, never an argument)
   and creates the first administrator **as the `lesto` account**, so the database files keep their owner. Do not run
   `lesto user add` from a root shell with `LESTO_DATA_DIR` exported: that can make root-owned database files the
   service cannot open. Without a terminal:
   `printf '%s\n' "$PW" | sudo lesto setup --first-admin --admin NAME --password-stdin`.

   **Which command works where.** `sudo lesto setup --first-admin` needs root and the service of step 3: run as
   anyone else, or before the service account exists, it refuses (exit 2). The command that works without root is
   `lesto user add NAME --admin --local`. The login page and the `409` answer cannot know how Lesto was installed, so
   they print both: that command without `sudo`, and "on a service install: sudo lesto setup --first-admin";
   `--first-admin` only asks for the name and the
   password and then runs it for you, with the same rules. On this server install, type it as
   `sudo lesto user add NAME --admin --local`: it runs as the `lesto` account by itself. **Not root, or not the
   service** (a pipx or checkout install on your own machine, or a team server you start by hand): run
   `lesto user add NAME --admin --local` as the user that runs `lesto serve`, so the database files keep that owner.
   (The `--first-admin` step's own hint prints the same second command.) Either way a user must not exist yet for `--first-admin`; the second command adds users at any time.

   **Programs on the server need a token too.** Until this step nobody can sign in, and because the board is closed,
   the `lesto` command and agents on the server itself are refused as well ("this server requires a login or a
   token"). `sudo lesto token create admin --scope admin --local` makes the first token; it needs no user, and the
   wizard prints the command. Section 7 has the tokens for agents.

Check it, and read the port it uses:

```bash
sudo lesto service status          # running or not, the port, the log path, the version, and whether the unit is current
curl -s http://127.0.0.1:7654/api/v1/health      # a GET; use your port; expect "ok": true
```

The names the install uses:

| What | Where |
|---|---|
| Service account | `lesto` (a system user without a login shell) |
| Service | `lesto.service` |
| Program | `/opt/lesto-venv`, with the command linked at `/usr/local/bin/lesto` |
| Data (database, snapshots) | `/var/lib/lesto` |
| Settings | `/etc/lesto/config.env` |
| Log | `/var/log/lesto/server.log` |

**The release zip** (when one is published) gives the same service, account and folders from
`sudo bash install.sh`, which asks the same questions and also asks for the first administrator; see
[operating.md](operating.md#packaged-install-the-installer). When the settings require accounts it also makes the
first admin token for the programs on the server (the `lesto` command, agents): printed once, or with
`--unattended` written to `/etc/lesto/admin-token`, which only root can read. On the pip route you make it
yourself: `sudo lesto token create admin --scope admin --local` (section 7). Use one install per machine: `lesto service install`
from one refuses to rewrite the unit of the other.

*Run in local VMs; not yet on a real server with a real domain (section 12).*

## 5. What the public address changes

`LESTO_PUBLIC_URL=https://lesto.somecompany.com` in `/etc/lesto/config.env` (written by the wizard above) is the one
setting that tells Lesto it is on the internet. On a server install the wizard has also written
`LESTO_AUTH=accounts` (section 4), which closes the board by itself: the second point below then holds before this
address is set and stays true if it is ever removed. On a checkout, a pipx install, or a server set up by an older
version, the address is what closes the board. It does these things:

- **The name is answered.** The host of the address joins the Host allow-list by itself, so `LESTO_ALLOWED_HOSTS` is
  not needed. (With a public address and no `LESTO_ALLOWED_HOSTS`, the `*.ts.net` default is dropped. A
  `LESTO_ALLOWED_HOSTS` you set yourself is used as written.) Any other name gets `403`. **The machine's own names
  are always answered too:** `localhost`, the loopback addresses, the machine's hostname (`hostname`) and that name
  with `.local` (the `access:` line lists them as "allowed hosts", for example `lesto, lesto.local`).
  `LESTO_ALLOWED_HOSTS` only adds names; it cannot remove those. They do not weaken the login (a request still needs
  a session or a token), and a visitor can reach them only if the proxy forwards a `Host` header of that name, so the
  name that counts is the proxy's public one: the proxy should serve only that name (one `server_name` in nginx, one
  site address in Caddy).
- **The board is closed from the first start, before the first user exists.** "Public" means any host that is not
  loopback (`localhost`, `*.localhost`, `127.x`, `::1`) and not a Tailscale name (`*.ts.net`); a value that is not
  an `http(s)://` URL counts as public too. With a public address every request that needs a scope answers
  **`401`** until a login or a token is used, **the login itself answers `409`** while no account exists, and the
  login page says that the first account is made at the terminal. There is no web page that creates the first
  admin, on purpose: you make it at the terminal (section 4, step 4: `sudo lesto setup --first-admin`, or
  `lesto user add NAME --admin --local`, the command the `409` and the login page print). Behind a proxy on the same machine every visitor reaches Lesto from 127.0.0.1, so without this a fresh
  install would treat whoever found the address as the admin.
- **Portraits are closed too.** If you use portrait photos (`LESTO_FACES_DIR`), the pictures under
  `/static/faces/` answer `401` without a login or a token, and `/api/v1/meta` lists no names with a portrait and
  no workflow labels to a caller without credentials. What stays readable without a login is the app's own files,
  the login page, the version and build, and the OpenAPI document.
- **`LESTO_AUTH=none` is refused.** With a public address and `LESTO_AUTH=none` in `config.env`, the server stops
  at startup with a message, before it binds the port. Replace the line with `LESTO_AUTH=accounts`, which is what
  the wizard writes on a server install, and restart. A public address implies accounts by itself; the line keeps
  the board closed without the address too.
- **The session cookie is `Secure`** (with the `__Host-` prefix) and browsers are told to use HTTPS only for this
  host (`Strict-Transport-Security`) **when the address is `https://`**.
- **It must be the `https://` address people open**, for a second reason: Lesto never learns from the proxy
  that the page was https, because it does not read `X-Forwarded-Proto`. A browser that sends no `Sec-Fetch-Site`
  header (older ones, such as Safari before 16.4) proves a login or a change with its `Origin` header, which must
  match the board's address by scheme, host and port. With `http://` or a different port in `LESTO_PUBLIC_URL`,
  those browsers cannot sign in. Current browsers work either way.
- **The server says what it made of the settings.** At startup `server.log` has one line, for example
  `access: public URL https://lesto.somecompany.com (https, public); bind 127.0.0.1:7654; auth accounts (a login or
  a token); allowed hosts ...; trusted proxies 127.0.0.0/8, ::1/128`.

**Files are private by default.** The server creates its data folder `0700` and the database, its journal files and
the snapshots `0600`, whatever the machine's umask: they hold password and session hashes. `LESTO_UMASK` (octal, for
example `027` to let the group read) replaces the default `077`. It applies to what the server creates from now on;
a folder or file that already exists is never changed. The packaged service install is the exception that is
deliberate: its data folder is `0750` for the `lesto` group, and `server.log` is `0640` (the server sets that mode
when it creates the file, also after each rotation). If the data folder was made earlier, for example by a pipx or
checkout install under the usual umask `022`, the server tells you instead of changing it: see the warning
`data_dir_open` below, and run the `chmod 700` it names.

**Warnings.** These situations make the server log a `WARNING` and add a code to `warning_codes` in
`GET /api/v1/health` (with a `read` token), for a monitor to match on; the board shows each as a red banner. All but
the last are also logged at every start:

| Situation | Code |
|---|---|
| The public address is not `https://`, or the server listens on the network and `LESTO_PUBLIC_URL` is missing, loopback or not a URL | `insecure_public_url` |
| `LESTO_TRUSTED_PROXIES` names a network wider than a /24 (IPv6: a /64) | `broad_trusted_proxies` |
| The data folder lets other users of the machine (or, under a stricter `LESTO_UMASK`, its group) open it: the message names the folder and the `chmod` to run, for example `chmod 700 /path/to/data`. It goes away by itself once the folder is closed, without a restart | `data_dir_open` |
| `LESTO_TEST_SEAMS=1` is set: test-only behaviour (a weak password hash) is on. Never set it on a real server | `test_seams` |
| The service was started without its settings file (`/etc/lesto/config.env` does not exist): accounts are required until `sudo lesto setup` has written it | `settings_file_missing` |
| A request came through a proxy to a board that has no user, no `LESTO_PUBLIC_URL` and no `LESTO_AUTH=accounts` (a server install answered "open on this machine only" or was set up by an older version; a checkout or pipx install), and was refused (section 6). Seen only in health, for an hour | `proxied_requests_refused` |

The server still starts. Fix the setting. A `LESTO_LOGIN_ALLOW` that is unreadable, or covers every address, also
warns in the log and banner.

**Never put `LESTO_HOST` on a network address to skip the proxy**, and do not set `LESTO_ALLOW_REMOTE`. Lesto does
no TLS.

## 6. The reverse proxy

What the proxy must do for Lesto, whichever one you use:

1. **Terminate TLS** with a certificate for your name, and redirect port 80 to 443.
2. **Forward to `127.0.0.1:<port>`** (the port from section 4).
3. **Pass the `Host` header unchanged.** Lesto checks it against the allow-list.
4. **Send the client's real address in `X-Forwarded-For`.** The login throttle and the rate limit per address use
   it. Lesto believes `X-Forwarded-For` only when the connection comes from a trusted proxy, which by default is
   loopback (`LESTO_TRUSTED_PROXIES`), and then takes the rightmost entry that is not itself a trusted proxy. If the
   proxy does not send it, all your users count as one address (five wrong passwords from one person would then
   slow everyone's logins, and the address limit would be shared by the whole team: this was reproduced, five wrong
   passwords from one person made another person's right password answer `429` at another address. The nginx example
   below has the header; only a hand-made nginx file without it is hit).
   There is no per-request access line in `server.log` (the `access:` line is one start-up summary). To see which
   address Lesto counted, read the `login failed for user '...' from <address>` lines (and `login burst:`): with a
   forged `X-Forwarded-For` sent by the client they still show the real address, on Caddy and on nginx. Try a wrong
   password through the proxy once and look.
   A team that really shares one address, an office or a VPN exit, shares that limit too: put the address in
   `LESTO_LOGIN_ALLOW` (section on the login lock-out below).
5. **Leave `Authorization` alone.** Do not put `basic_auth` in front of Lesto: it replaces the header agents use
   (`Authorization: Bearer <token>`) with `Authorization: Basic`, which Lesto answers with `401`, so every API
   token would stop working. Lesto's own login and tokens are the access control.

**`LESTO_TRUSTED_PROXIES`** stays at its default (loopback) when the proxy is on the same machine. Set it only if a
proxy sits on another machine, and then to that machine's address exactly. A network wider than a /24 triggers the
`broad_trusted_proxies` warning, because anyone in that network could then claim any client address, and with it
dodge the throttles. Never list an address you do not control.

**Read this before you start or reload any proxy.**

**Set `LESTO_PUBLIC_URL` before the proxy is started: it is the first step, not a hardening option.** It is
mandatory behind nginx and behind Caddy alike; here is what happens without it. With Caddy's default `reverse_proxy`
(the `Host` kept), a board without it answers `403` `host_not_allowed`; with nginx's default (HTTP/1.0 and
`Host: 127.0.0.1:<port>`), or Caddy with `header_up Host {upstream_hostport}`, it answers the `401` described next.
Both are cured by `LESTO_PUBLIC_URL`. nginx's own defaults are
the dangerous ones: `proxy_pass` alone sends `Host: 127.0.0.1:7654` and no forwarding header, so to Lesto the
request looks addressed to the machine itself.

**Which boards the rest of this warning is about.** A server install made with the current wizard has
`LESTO_AUTH=accounts` in `/etc/lesto/config.env` and is never token-free: without `LESTO_PUBLIC_URL` it still
answers `403` or `401` to the proxy, and nobody becomes the admin. The danger below is for a board **without that
line**: a server install whose wizard was answered "open without a login on this machine only", one set up by an
older version, and a checkout or pipx install. Check with `grep LESTO_AUTH /etc/lesto/config.env`. (A service
with no `/etc/lesto/config.env` at all is not one of them: it requires accounts, section 4 step 3.)

Such a board, with no user account and no `LESTO_PUBLIC_URL`, is in
token-free mode, where a request from this machine is the admin. Lesto refuses that mode to a request it can see
came through a proxy: one that carries `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`,
`X-Forwarded-Port`, `X-Forwarded-Server`, `Forwarded`, `X-Real-IP`, `Via`, `CF-Connecting-IP` or
`True-Client-IP`, or whose request line is HTTP/1.0, which is what nginx speaks unless you set
`proxy_http_version 1.1`. Such a request gets **`401`** with "this request came through a proxy, so it is not
treated as this machine's user: set LESTO_PUBLIC_URL to the board's address and make the first admin", the log
says it once an hour, and `GET /api/v1/health` asked on the server itself lists the warning
`proxied_requests_refused`.

Do not count on that check: it has two known gaps, and both apply to any proxy, Caddy included.

1. A proxy configured with `proxy_http_version 1.1`, a rewritten `Host` and no forwarding header sends nothing Lesto
   could tell from a program on the server.
2. The check lets a proxied request through when its `Host` is a `*.ts.net` name, because that is what `tailscale
   serve` sends. Without `LESTO_PUBLIC_URL` the default allow-list answers every `*.ts.net` name, and a proxy that
   passes the visitor's `Host` along (Caddy does by default, nginx with `proxy_set_header Host $host`) lets anyone
   on the internet send `Host: anything.ts.net` and be treated as this machine's admin. (A request that carries
   Tailscale Funnel's own header is always refused.)

**In both cases, without `LESTO_PUBLIC_URL` and without `LESTO_AUTH=accounts`, on a board with no user, every
visitor is the admin.** This was reproduced in the VMs, on a board whose settings did not require accounts: with nginx's `proxy_http_version 1.1`, or with Caddy rewriting `Host` to the loopback name and
stripping the forwarding headers, a client from outside got `GET /api/v1/me` answered as principal `local` with scope
`admin`, and could create a project. With `LESTO_PUBLIC_URL` set to the public
address (section 5) the board requires a login or a token from the first start, whatever the proxy sends, and the
`*.ts.net` default is dropped. So the order of the guide is not optional: set the public address in `sudo lesto
setup` before the proxy goes live, and make the first admin. The wizard's `LESTO_AUTH=accounts` closes the same
two gaps on a new server install even when the address is forgotten; the two proxy shapes above then get `401`
(checked in the VMs, with nginx and Caddy in front, a new install and no user).

### Caddy

Caddy gets and renews the certificate by itself. Install it from Caddy's own package repository, so it stays current
with `apt upgrade`. These are the commands from Caddy's documentation, page "Install", section "Debian, Ubuntu,
Raspbian" (<https://caddyserver.com/docs/install#debian-ubuntu-raspbian>). If one fails, that page is the authority,
because repository details change:

```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update
sudo apt install -y caddy
```

Then put this in `/etc/caddy/Caddyfile`, with your name and your Lesto port:

```caddyfile
lesto.somecompany.com {
    reverse_proxy 127.0.0.1:7654
}
```

Load it and watch the certificate arrive:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
sudo journalctl -u caddy -n 50 --no-pager      # look for the certificate being obtained
curl -s https://lesto.somecompany.com/api/v1/health     # a GET: expect "ok": true
```

This is the whole file on purpose. Caddy's `reverse_proxy` passes `Host` unchanged and sets `X-Forwarded-For` by
default, redirects HTTP to HTTPS by itself, and Lesto already refuses request bodies over 1 MB, so `request_body`
limits are not needed. `encode zstd gzip` is optional. Checked with Caddy 2.11 from Caddy's repository on both distributions: a client-sent
`X-Forwarded-For` is **replaced** by the real client address, and Caddy sends upstream HTTP/1.1, the `Host` unchanged,
`Via`, `X-Forwarded-For`, `X-Forwarded-Host` and `X-Forwarded-Proto`. It passes a client-sent `X-Real-IP` and
`Forwarded` through unchanged; Lesto ignores both. **Stock Caddy has no request rate limiting.** Lesto's own limits (section 8) are the control;
a Caddy rate-limit plugin is optional and not covered here.

### nginx

If you prefer nginx, with a certificate from certbot or your own authority:

```nginx
server {
    listen 443 ssl;
    server_name lesto.somecompany.com;
    ssl_certificate     /etc/ssl/lesto.somecompany.com/fullchain.pem;
    ssl_certificate_key /etc/ssl/lesto.somecompany.com/privkey.pem;

    client_max_body_size 1m;            # Lesto refuses bodies over 1 MB anyway
    location / {
        proxy_pass http://127.0.0.1:7654;
        proxy_set_header Host $host;                      # the allow-list checks it
        proxy_set_header X-Forwarded-For $remote_addr;    # the real client; a header a client sent is dropped
        proxy_read_timeout 150s;                          # a manual snapshot or export of a big board takes a while
    }
}
server { listen 80; server_name lesto.somecompany.com; return 301 https://$host$request_uri; }
```

nginx has no auth directive here, for the reason in point 5. This file was run (nginx 1.22 on Debian 12, 1.24 on
Ubuntu 24.04, with a self-signed certificate) and works as written. What nginx sends upstream: HTTP/1.0 with
`Connection: close` (its default `proxy_http_version`), the client's `Host`, and `X-Forwarded-For` set to the real
client, replacing the client's own; a client-sent `X-Real-IP`, `X-Forwarded-Proto`, `X-Forwarded-Host` and `Forwarded`
pass through (Lesto ignores them). **When this is the only server block on 443, nginx answers any `Host` and any SNI
from it**, so a request with `Host: 127.0.0.1` reaches Lesto and gets `200` on `/api/v1/health`: the machine's own
names are always answered (section 5). Everything but health, meta, the OpenAPI document and the page still needs a
login, so it is not a hole, but "any other name gets `403`" holds only for names that are not the machine's own. To
refuse unknown names at the proxy, add a catch-all block (not run for this page):
`server { listen 443 ssl default_server; ssl_certificate ...; ssl_certificate_key ...; return 444; }` with the same
certificate files as above.

**`LESTO_PUBLIC_URL` is mandatory behind nginx**, and the paragraph "Set `LESTO_PUBLIC_URL` before the proxy is
started" at the top of this section says why; the details of what nginx's defaults send are there.

*Run in local VMs; not yet on a real server with a real domain (section 12).*

## 7. Users, roles and tokens

**Roles.** `viewer` reads, `member` (the default) reads and writes, `admin` also manages users, tokens and backups.
A role applies to every project; there are no per-project permissions yet. Users are disabled, never deleted.

**In the browser.** Sign in as the first admin. The account menu (your initials, top right) has:

- **My tokens**, for everyone: create, list and revoke your own API tokens, and sign out your other devices. A new
  token is at most as strong as your role and expires after 30 days, 90 days or one year (one year by default;
  "never" only for admins). The server holds members and viewers to that, also when they call the API directly: a
  token of their own must have an expiry, at most 366 days ahead (an admin's own token may last up to 3650 days or have
  none). Each person may hold 20 live tokens (`LESTO_MAX_TOKENS_PER_USER`). When someone creates a token, their dead
  ones (revoked or expired) beyond the newest 20 are deleted, so the list never grows without bound; the
  `account.token_created` and `account.token_revoked` events stay as the history. A token is shown once.
- **Users**, for admins: add a user with a one-time password (the board can generate one), change a role, disable or
  enable, reset a password (also revoking that user's tokens unless you untick it) and sign a user out everywhere.
- **All tokens**, for admins: every token with its owner, revoke any, and create a **service token** for an agent.

**At the terminal** (on the server, with `sudo`; the command runs as the `lesto` account by itself):

```bash
sudo lesto user add bob --role member --must-change --local     # asks for a one-time password
sudo lesto user list --local
sudo lesto user passwd bob --local --revoke-tokens              # reset the password and revoke the user's tokens
sudo lesto user disable bob --local                             # sessions end and tokens stop at once; enable brings the tokens back
sudo lesto user enable bob --local
sudo lesto token create claude-ci --scope write --local         # a service token; the secret is printed once
sudo lesto token list --local
sudo lesto token revoke 3 --local                               # the id from the list
```

`--scope` is how much a token may do: `read` (look only), `write` (also change tickets) or `admin` (also manage users, tokens and backups). A **service token** is a token that belongs to no person (an agent, a script, a CI job): it has its own name and its own rate-limit budget, and a user's password reset does not touch it. Its name must not be a user's name or one of the names the server keeps for itself (`local`, `web`, `system`, `anonymous`, in any capitals); creating one with such a name is refused. After a suspected compromise, reset the password with `--revoke-tokens`, or
disable the user.

**Disable is not revoke.** `disable` ends the user's browser sessions and makes their tokens stop working at the next
request, but it does not revoke them. `enable` later brings every token that had not been revoked or expired back to
life, with the same secret; only the browser sessions are gone, so the person signs in again. Offboarding someone for
good, or any case where you do not want their agents to work again: reset the password with `--revoke-tokens` (or
revoke their tokens in the *All tokens* screen) **before** you disable. A revoked token stays revoked after `enable`.

**One token per agent.** A service token's name is who the server knows is acting; the board shows the name the
agent gives itself, with a small ring after it whose tooltip names the token. A service token cannot show as one of
your users or as another service token: if its agent gives such a name, the board shows `ci-deploy via alice`. An agent that
runs on a person's own token always shows that person first (`bob via claude`), so a member's agent cannot appear
as somebody else: the name before `via` is what the server checked, the name after it is only what the client
said. Each token has its own rate-limit
budget (section 8): one token shared by many agents shares one budget, and nothing but the name they give tells
them apart. Give each agent or each machine its own
service token, at scope `write`, never `admin`. An agent on another machine keeps its token in a file only that user
can read and points the clients at the board:

```bash
mkdir -p -m 700 ~/.config/lesto
( umask 077; cat > ~/.config/lesto/token )      # paste the token, then press Ctrl-D
export LESTO_URL=https://lesto.somecompany.com
export LESTO_TOKEN_FILE=$HOME/.config/lesto/token
lesto projects                                  # works if the token does
```

Three things about the machine the agent runs on:

- **It resolves the name itself.** The agent's machine looks up `lesto.somecompany.com` in its own DNS, not the
  server's. Check with `dig +short lesto.somecompany.com` from there.
- **It must trust the certificate.** With a public authority's certificate (Caddy's default) nothing is needed. If the
  certificate comes from a private or internal authority, or is self-signed, the clients (`lesto`, `lesto mcp`) refuse
  it, because they check the certificate and have no switch to turn that off. Without it the client prints "server not reachable at https://... ([SSL: CERTIFICATE_VERIFY_FAILED] ...). Is it
  running?", which points at the wrong place; this was reproduced through Caddy's internal authority and the fix
  confirmed. Give them the authority's certificate file in PEM form: `export SSL_CERT_FILE=/path/to/ca.pem` (an absolute path) in the same place as `LESTO_URL`, and for
  an agent that starts `lesto mcp` also in that agent's `env`. A revoked token answers "this token was revoked" at once.
- **`LESTO_TOKEN_FILE` is an absolute path.** `~` is expanded, but a relative path is looked up from the folder the
  client was started in, which for an MCP server started by an agent is not the folder you typed it in: the client then
  stops with "token file ... does not exist". Write `/home/you/.config/lesto/token` in full in the agent's setup.

A client refuses a token file that is missing, a symlink, another owner's, readable by others or empty. For the MCP
setup of each agent, see [mcp.md](mcp.md); a setup page per vendor does not exist yet. Reference:
[reference.md, API tokens](reference.md#api-tokens-tkt-84) and
[Token files](reference.md#token-files-tkt-264).

**What admins can see: account events.** Every account change (user created or changed, password reset or changed,
token created or revoked, sign-out everywhere) writes an `account.*` event with who did it, also from the terminal
(the actor is `local`). Admins read them with `GET /api/v1/events?type=account.user_created` and the other types;
viewers, members and their tokens never get them. **`account.login_burst` events hold the client's IP address.** On a
server with a public address that is personal data. It is kept as long as the change feed, which is forever in this
version, in the database and in every snapshot: say so in your own privacy notice if you need one. No event holds a
password, a hash, a token secret or a session id.

## 8. Rate limits and login lock-out

**Rate limits** (so one runaway script cannot slow the board for everyone). The counters are in memory: a restart
resets them.

| Counted for | Setting | Default a minute |
|---|---|---|
| each token or signed-in user, reads (`GET`, and `HEAD` on `/api/v1`) | `LESTO_RATE_READ` | 1200 |
| each token or signed-in user, every other method | `LESTO_RATE_WRITE` | 300 |
| each client address, all requests | `LESTO_RATE_ADDR` | 6000 |

`0` means unlimited for that kind; `LESTO_RATE_LIMIT=off` switches all three off. A `HEAD` request to `/api/v1`
(what a monitor or a load balancer sends) is answered like the `GET` of the same path and counted as a read; `HEAD`
elsewhere (the older `/api`, the page's files) answers `501`.

**The limit is a bucket, so there is a burst.** Each counter holds one tenth of its minute rate, at least 10, and
refills at the minute rate spread over the minute. With the defaults a token may make **30 writes at once, then 5 a
second** (300 a minute), and **120 reads at once, then 20 a second**; an address may make 600 requests at once, then
100 a second. So a script that sends 31 writes with one token in a tight loop gets `429` on the 31st although it is far
below 300 a minute: slow the loop or spread it over several tokens. Over a limit the answer is `429`
with `Retry-After` (whole seconds) and nothing was done; the same request works after the wait, and the response
carries `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset` for the counter that decided it (seen through
both proxies, also for the per-address limit). **`lesto` and
the MCP server do not retry**: they report the wait ("rate limit reached ...; try again in 1 s") and stop, so a script
that wraps them must sleep for `Retry-After` itself. The numbers are
estimates, not measurements (the real-server test measures them): if agents of one shared token see `429`, give each its own
token first, then raise `LESTO_RATE_WRITE`. The health check and the page's files are never limited. Details:
[reference.md, Rate limits](reference.md#rate-limits-tkt-111).

**Login lock-out.** Wrong passwords block the address they come from, never the user name for everyone:

- 5 wrong passwords for one name from one address, or 20 from one address in all, within 15 minutes, make that
  address wait: 30 seconds, doubling with each further failure, at most 15 minutes. Once the wait is over, a right password clears the count for that name from that address; it does not clear the count of 20 for the address, and during a wait even the right password gets `429`.
- Guessing at one name from many addresses is held to no more than about 16 passwords a minute by a slow lane:
  further tries for that name wait until 10 seconds after the latest wrong guess. It never locks, but while the
  guessing goes on a new device is refused almost every time; 10 seconds after it stops nobody waits. A browser that has signed in as that user before
  skips it (it holds a device cookie), and so does an address in **`LESTO_LOGIN_ALLOW`**.
- The limit of 20 per address is shared by everyone behind that address (an office, a VPN exit, a carrier NAT).
  The same two are let past it, and their wrong passwords are not counted in it: a browser that has signed in as
  that user before, and an address in `LESTO_LOGIN_ALLOW`. The limit of 5 for one name from one address holds for
  everyone. **A new device behind a blocked shared address waits**, 30 seconds doubling to 15 minutes while the
  failures go on.
- A person sees "Too many sign-in attempts. Try again in N s." and the answer is `429` with `Retry-After`. **During
  the wait even the right password is refused with `429`**; it works once the wait is over. This `429` comes from the
  login throttle, not from a rate-limit counter, so it has **no `RateLimit-*` headers**; only `Retry-After` tells a
  script how long to wait.
- The answers do not tell a name that exists from one that does not: an unknown name, a known name, a disabled one
  and a malformed one all get the same `401` for a wrong password, and the same `429` text and wait while a block
  applies. That includes the 10-second slow lane above, which is kept per name whether or not the name exists.

**Recovery** when someone is locked out of their own login:

- *N is 30 or more:* the wrong passwords came from their own address (or everyone behind the same proxy address if
  the proxy does not send `X-Forwarded-For`, section 6). Wait, or sign in from another network, or from a browser
  the person has used before. If the address is an office or a VPN exit that many people share, put it in
  `LESTO_LOGIN_ALLOW` (next point): it is then never blocked as an address.
- *N is 10 or less, again and again:* someone is guessing at that name from several addresses; `server.log` has a
  `login burst: ...` line. A browser the person has used before gets in at once. Otherwise add the address they come
  from (an office or a VPN exit, as addresses or CIDR networks) to `config.env` and restart:
  `LESTO_LOGIN_ALLOW=203.0.113.0/24,198.51.100.7`. Open sessions and API tokens are not affected.
- *A forgotten password* is not a lock-out: an admin resets it, or `sudo lesto user passwd NAME --local`.
- Restarting clears every counter (`sudo lesto service restart`). It rarely helps against guessing, which restarts
  them.

Many logins at once: at most `LESTO_HASH_CONCURRENCY` (2) passwords are checked at a time (each check uses about 128 MB of memory, so there are only a few "hash slots"); a login that finds every
slot busy waits up to 2 seconds, then gets `503` with `Retry-After: 1` and the log says so.

*The limits are documented from the code and its tests. The VM run exercised the per-address limit (lowered to 15 for
the test) and the login lock-out; the per-token burst (30 writes, 120 reads) was checked on a macOS test instance only
(the 31st quick write got `429`), not on Linux. None has been measured with real traffic.*

## 9. Day two: logs, health, backups, upgrades

**Logs.** `/var/log/lesto/server.log` is Lesto's own log (mode `0640`, readable by the `lesto` group, also after each
rotation by the server at 5 MB, five old files kept): the
`access:` line, warnings, `login burst` lines. `sudo journalctl -u lesto` is systemd's record of the service
(starts, stops, crashes, restarts). Look in both. The unit sends its console output to the journal, but the server writes its own log to
`server.log` and says so once ("Lesto logs to /var/log/lesto/server.log from here on"): the journal holds systemd's
lines and that one, and everything else is in `server.log`.
Caddy's log: `sudo journalctl -u caddy`. An unexpected error on `/api/v1` answers
`{"error": {"code": "internal_error", "message": "internal error", "request_id": "1a2b3c4d"}}`; search the log for
`internal error 1a2b3c4d` to find the traceback.

**Health.** `curl -s https://lesto.somecompany.com/api/v1/health` answers `"ok": true` and the version without a
token. With a `read` token it adds the last snapshot, the database state and `warning_codes` (section 5). The board
shows a red banner when snapshots are failing, when changes have gone without a snapshot for more than two intervals,
and for the warnings of section 5. Certificates renew by themselves in Caddy; check with
`sudo systemctl status caddy`, and keep ports 80 and 443 open.

**Backups.** Lesto takes a snapshot of the database to `/var/lib/lesto/backups/` at start, at shutdown and every 10
minutes when something changed, with tiered retention. **They are on the same disk as the database: losing the
server loses the board.** Until an off-machine copy is part of this page, copy `/var/lib/lesto/backups/` somewhere
else yourself. A recipe for an encrypted off-machine copy is not written yet. A snapshot holds
password hashes and session hashes: keep it as carefully as the database. Restore, the mirror and what happens
after a restore (everyone signs in again; review users and tokens): [operating.md, Backups and
restore](operating.md#6-backups-and-restore); on this install `sudo lesto service stop`, then `sudo lesto restore`.

**Upgrade (pip).**

```bash
sudo lesto service stop && sudo lesto snapshot       # a snapshot of your own first: pip does not take one for you
sudo /opt/lesto-venv/bin/pip install -U lesto && sudo lesto service restart     # as root with umask 022
sudo lesto service status                            # "unit: matches this version", or the command that rewrites it
```

Read the version's **Upgrading** section in [CHANGELOG.md](../CHANGELOG.md) first. The server takes a pre-migrate
snapshot before any schema change. **Rollback:** `sudo /opt/lesto-venv/bin/pip install lesto==X.Y.Z` and
`sudo lesto service restart` works only back to a release that has this pip route (the first one is the release this
page needs): an older one refuses `lesto service restart` ("works only on an install made by install.sh", exit 2), and
`sudo systemctl restart lesto` then starts it on the same unit and data. It works only when the upgrade did not migrate
the database; when it did, restore the
pre-migrate snapshot with `sudo lesto restore` (every write since the upgrade is lost). Details:
[operating.md, Upgrading](operating.md#8-upgrading) and [Server from pip](operating.md#server-from-pip). The zip's
`install.sh` takes the snapshot and rolls back by itself.

**Tailscale Funnel.** If you publish the board with Tailscale Funnel instead of a domain and a proxy, know that
Funnel (Tailscale's feature that makes a device reachable from the whole internet, not only from your own tailnet) publishes the same `*.ts.net` name to the whole internet, and Lesto does not treat a `*.ts.net` address as
public. A board with no user refuses a request that carries Funnel's own header (`401`, as for any proxied request
in section 6), but do not rely on one header: the board must require accounts before you turn Funnel on. A server
install does already, unless its wizard was answered "open without a login" (with a `*.ts.net` address that
question says "Never with Tailscale Funnel") or it was set up by an older version: check that
`/etc/lesto/config.env` has `LESTO_AUTH=accounts` as its first `LESTO_AUTH` line (change the line, or add it when
there is none), and make the first admin. On a checkout or a pipx
install, set it yourself. This page does not cover Funnel.

**PostgreSQL.** SQLite is the default and the path this page covers. To move: [operations/postgres.md](operations/postgres.md).

*Run in local VMs; not yet on a real server with a real domain (section 12).*

## 10. Troubleshooting

| You see | Likely cause | What to do |
|---|---|---|
| `403` for the name you typed | Lesto does not answer that name: `LESTO_PUBLIC_URL` is not set, is a different name, or the proxy changes the `Host` header | Check `LESTO_PUBLIC_URL` in `/etc/lesto/config.env`, then `sudo lesto service restart`. Behind Caddy's default `reverse_proxy` with no `LESTO_PUBLIC_URL` the code is `host_not_allowed` |
| `401` on every call, and the login page says the first account is made at the terminal | Expected: the board is closed and no user exists yet | `sudo lesto setup --first-admin`, or `lesto user add NAME --admin --local` where that cannot run (section 4, step 4) |
| Login answers `409` | The same: no account exists yet | The same. The answer prints both forms |
| `lesto projects` on the server says "this server requires a login or a token" | Expected: a server install requires accounts, also from programs on the server itself | `sudo lesto token create admin --scope admin --local`, then give it as `LESTO_TOKEN` or in a `LESTO_TOKEN_FILE` (section 7) |
| `401` with "this request came through a proxy" | The board has no `LESTO_AUTH=accounts` line (the wizard was answered "open without a login on this machine only", or an older version set it up), `LESTO_PUBLIC_URL` is not set (or names a `*.ts.net` or loopback address) and no user exists: the board is in its single-machine mode and refuses what arrives through the proxy | Set `LESTO_PUBLIC_URL` to the address people open (section 5) and set `LESTO_AUTH=accounts` in `/etc/lesto/config.env` (change a `LESTO_AUTH` line that is there), `sudo lesto service restart`, then `sudo lesto setup --first-admin` |
| Login works, then you are asked again, or the cookie is not set | `LESTO_PUBLIC_URL` is not the exact `https://` address in the address bar, or the page is opened over `http://` | Fix `LESTO_PUBLIC_URL`, restart, clear the site's cookies |
| An older browser cannot sign in or save (`403 origin_not_allowed`) | `LESTO_PUBLIC_URL` differs from the address by scheme, host or port | Set it to the `https://` address people open (section 5) |
| `429` with `Retry-After` | A login throttle or a rate limit. A script that sent about 30 writes at once hit the burst, not the minute rate | Section 8; wait the `Retry-After` seconds. The login throttle's `429` has no `RateLimit-*` headers |
| An agent on another machine: certificate verify failed, or "token file ... does not exist" | The certificate comes from a private authority, so the client needs `SSL_CERT_FILE`; or `LESTO_TOKEN_FILE` is a relative path | Section 7: set `SSL_CERT_FILE` to the authority's PEM file; write the token file's absolute path |
| `data_dir_open` in health, or a `data folder ... can be opened by` line in the log | The data folder was made earlier with a wider mode than the server would give it | Run the `chmod` the message names (usually `chmod 700` on the data folder); the warning goes away by itself |
| `502` from the proxy | Lesto is down, or the proxy points at the wrong port | `sudo lesto service status`; compare the port with the proxy file |
| The server will not start | `LESTO_AUTH=none` beside a public address, a setting that cannot be read, or files in `/var/lib/lesto` that belong to root | `sudo journalctl -u lesto -n 50` and `/var/log/lesto/server.log`; change the line to `LESTO_AUTH=accounts`; `sudo chown -R lesto:lesto /var/lib/lesto /var/log/lesto` |
| Caddy cannot get a certificate | The DNS record does not point at this server yet, port 80 is closed, or the authority's rate limit was hit | `dig +short your.name`; check ports 80 and 443 from outside; read `sudo journalctl -u caddy` |
| Everyone's logins are slow after one person typed a wrong password | The proxy does not send `X-Forwarded-For` or is not in `LESTO_TRUSTED_PROXIES`, so all users share one address | Section 6, point 4 |

*Each row is written from the code; the VM run triggered most of them on purpose.*

## 11. What is not there yet

This is a first deployment for one team. These do not exist yet, so do not rely on them and do not put on the board
what needs them:

| Not there | Status |
|---|---|
| Multi-factor login and single sign-on | Not built. Passwords and tokens only |
| An independent security audit | Not done. The code has been reviewed by its own team only |
| Email | Not built: no password-reset mail and no invitation mail. An admin sets a one-time password and tells the person |
| Agent accounts (an agent as a user that holds tokens, with its own role) | Planned. Today an agent uses a service token or a user's token |
| Per-project permissions | Not built. A role applies to every project |
| Encrypted and off-machine backups | Not built; a recipe is planned |
| High availability | Not built and not planned: one instance, one database, one server |
| An independent security audit, multi-factor sign-in | Not done. [SECURITY.md](../SECURITY.md) says what is supported on a public address, what was checked and what was not |

Out of scope here: Apache, Docker, Kubernetes, Windows and steps for one cloud provider.

## 12. What was and was not verified

**Verified**, in local virtual machines (Debian 12 and Ubuntu 24.04, arm64, real systemd) with a wheel and a release zip
built from the source tree: the whole pip route of section 4 (venv, `pip install`, `lesto setup`,
`lesto service install`, the first administrator by `lesto setup --first-admin`) and the release-zip route
(install, repair, upgrade, uninstall); that the two routes refuse each other; Caddy from its package repository with its
internal certificate authority, nginx 1.22 and 1.24 with a self-signed certificate, PostgreSQL 15 and 16 as the
database; the `401`, `403` and `409` answers of section 5 and 6; the closed default of a server install (the wizard
writes `LESTO_AUTH=accounts`, its last question and `LESTO_SETUP_ACCESS`), the first admin token the installer makes,
and the two proxy shapes of section 6 (nginx with `proxy_http_version 1.1`; Caddy with `Host` rewritten and the
forwarding headers removed) against a new install with no user, which get `401`, and against a board that was set up
as "open on this machine only", which gets `200` as written above; a service started without its settings file (`401`
on the machine and through nginx with `proxy_http_version 1.1`, the log line, what `lesto service install` and
`lesto service status` print); the login lock-out and the per-address rate-limit answer (limit lowered to 15 for the
test) of section 8; the token-file recipe of section 7 through Caddy (with `SSL_CERT_FILE` for the private authority);
and upgrade and rollback with pip.

**Not verified:**

- A real domain, a certificate from Let's Encrypt, and exposure to the internet: everything above ran on a local
  network, with the name mapped by hand.
- x86_64 (only arm64 was run).
- The per-token burst (30 writes, 120 reads) on Linux: it was checked only on a macOS test instance.
- SELinux (Rocky and Fedora are not covered by this page).
- The `ufw` firewall and ssh hygiene steps of section 3.
- A release installed from PyPI: the VM run installed a wheel, which is also why this page needs a release newer than
  0.6.11.
- The rate-limit and lock-out numbers under real traffic, and the `Retry-After` a client sees across the internet.
- The Chrome board screens over HTTPS (the API calls behind them were).
- The catch-all nginx block of section 6.
- The macOS service install, which this page does not cover.

---

*Verified on: Debian 12 and Ubuntu 24.04, arm64, in local virtual machines, 2026-12-29, with a wheel and a release zip
built from the source tree (not a release from PyPI): the items listed as verified in section 12. Not verified on a real server with
a real domain.*
