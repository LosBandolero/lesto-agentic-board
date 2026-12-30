# 0013. Installer and service architecture: one zip per OS and architecture, `install.sh`, a system service

- Status: **Proposed** (needs the owner's acceptance on TKT-192; the open questions are at the end). Where a
  choice needed the owner, the recommendation is written as the decision so that nothing waits on it.
- Date: 2026-11-17
- Note (2026-12-04): Jenkins is gone ([ADR-0014](0014-ci-through-foreman.md)). Where this ADR names Jenkins, its
  stages or the CI users (TKT-204), that part needs a new design; no CI runs installer tests today.
- Amended 2026-12-28 (TKT-310): the layout of §3 is a contract, and a virtual environment made by root is a second
  way to meet it. See "Amendment 2026-12-28" at the end.
- Deciders: the owner (decisions on TKT-191 and the zip plan of 2026-11-17), software-architect (design)
- Tickets: epic TKT-190; this design TKT-192. It unblocks TKT-193 (database rules for the wizard, Sven), TKT-194
  (credentials, Leo), TKT-195 (`releases/` layout and `bin/build-release`, Tomas), TKT-196 (the `lesto setup`
  wizard, Leo), TKT-198 (Linux zip + systemd), TKT-199 (macOS zip + launchd), TKT-201/202 (uninstall), TKT-204
  (CI), TKT-205/206 (docs and the installer guide), TKT-207 (manual QA), TKT-208 (the v1.0.0 release).
- Builds on: ADR-0003 (bind before the DB), ADR-0008 (the Lesto names), ADR-0010 (storage, configuration,
  startup order, dependencies), ADR-0012 (CI on the local Jenkins), TKT-62 (the wheel, `lesto serve`), TKT-63 and
  TKT-176 (`bin/install-service` for checkouts), TKT-120 (database settings and secret redaction), TKT-136
  (hash-pinned locks), TKT-174 (`lesto restore`).

## Context

Today Lesto runs from a git checkout (`bin/setup`, `bin/start`, `bin/install-service`) or as a pip package
(`pipx install`, `lesto serve`, no service installer). Both need a Python 3.10+ on the machine, a terminal and
some reading. The owner wants end users to **download one file, run one command, and have Lesto running as a
service that survives reboots**, with a wizard that chooses SQLite or PostgreSQL, and a clean uninstall.

**Owner decisions already made** (TKT-191, 2026-11-17, and the zip plan of the same day):

| Decision | Value |
|---|---|
| Format, v1.0.0 | one zip per OS and architecture: `linux-x86_64`, `linux-arm64`, `macos-arm64`, `macos-x86_64`, in `releases/<version>/`; Windows is v1.1.0 (MSI), native `.deb`/`.rpm`/`.pkg` are v1.2 |
| Python | bundled in the zip, with the psycopg driver |
| Minimum OS | the latest releases only: Debian 12, Ubuntu 24.04, RHEL/Rocky/Alma 9, current Fedora, current macOS |
| Service | a system service that starts at boot, as a dedicated service account |
| Port | 7654 on 127.0.0.1; if taken, the next free port up to 7777; the instance records the port it ended up on; network exposure is a wizard choice |
| Paths | Linux `/var/lib/lesto` + `/etc/lesto`; macOS `/Library/Application Support/Lesto` |
| Secrets | the database password in a file with mode 0600 owned by the service account; no keychain |
| Upgrade | in place, keeps the data, with a snapshot and the Alembic migration; no downgrade (restore the snapshot) |
| Uninstall | keeps the data unless the user explicitly purges |
| Distribution | binaries in `releases/<version>/` are gitignored; only checksums and a manifest are committed; nothing is published |
| Signing | no Apple Developer ID, no notarization, no Linux package signing for v1.0.0; a GPG signature of the checksums file is optional |

**Facts that shape the design:**

- The server is `server.py` plus `lesto/` on SQLAlchemy and Alembic, hash-pinned in `requirements/runtime.lock`
  (`postgres.lock` adds psycopg). The wheel (`lesto-<ver>-py3-none-any.whl`, TKT-62) packs the whole app: server,
  MCP server, CLI, static files, the OpenAPI spec, `VERSION`. `python -m lesto <cmd>` runs everything.
- The clients (`lesto` CLI, `lesto mcp`, the web app) are stdlib-only and stay so (ADR-0010 §7).
- Startup is bind → instance lock → integrity check and auto-restore → schema (pre-migrate snapshot, Alembic) →
  serve. Refusals exit 2 (systemd's `RestartPreventExitStatus=2`), transient failures exit 1 after a back-off.
- `bin/install-service` (TKT-63, TKT-176) knows one shape: a service that runs **a checkout** (`bin/start`,
  `WorkingDirectory=<checkout>`) as the checkout's owner, with the pre-rename names `com.baton.server` and
  `baton.service`. The live board on `<live-host>` is exactly that, and must keep working untouched.
- CI (ADR-0012 §8) is a Jenkins on the live laptop `<ci-host>`, an Apple Silicon Mac, with a `ci` user, Colima
  (Docker) capped at 4 CPUs / 8 GB, and strict isolation from the live board. There is no Linux hardware and no
  second Mac today (TKT-191 still asks for them).
- CLAUDE.md's "Must preserve" (fsync'd writes, one transaction per write, integrity check + auto-restore, bind
  and lock before the DB, bounded snapshot retention, every connection closed) is about the server's code. The
  installer changes none of it; it must only not get in its way (file permissions, sandboxing, log paths).

## Decision

### 1. What a zip is: naming, layout, manifest

**Artifact names:** `lesto-<version>-<os>-<arch>.zip` with `os` ∈ {`linux`, `macos`} and `arch` ∈ {`x86_64`,
`arm64`}. `arm64` is the name on both OSes (Linux's `uname -m` says `aarch64`; `install.sh` maps it).

**Every zip has one top-level folder, `lesto-<version>-<os>-<arch>/`, with:**

```
lesto-1.0.0-linux-arm64/
  INSTALL.md                  the installer guide (docs/install-guide.md, TKT-206): read this first
  install.sh                  sudo bash install.sh [--unattended ...]         (§6)
  uninstall.sh                sudo bash uninstall.sh [--purge] [--yes]        (§7)
  VERSION                     1.0.0
  build-info.env              KEY=VALUE: VERSION, OS, ARCH, PYTHON, PYTHON_BUILD, COMMIT, BUILT_AT, MIN_OS
  LICENSE  NOTICE             Apache-2.0, and the notice for what is bundled (§2, LGPL)
  THIRD-PARTY-LICENSES/       one file per bundled component (CPython and its static libraries, SQLAlchemy,
                              alembic, Mako, MarkupSafe, typing-extensions, greenlet, psycopg + psycopg-binary
                              with libpq and OpenSSL)
  bin/lesto                   a small POSIX sh wrapper around "$ROOT/python/bin/python3" -I -m lesto "$@"
                              (it also finds the port and switches to the service account: §5)
  python/                     CPython from python-build-standalone (§2), relocatable, with Lesto and its
                              dependencies installed into its site-packages; no pip
  docs/                       the docs tree of the release (operating.md, reference.md, mcp.md, operations/, ...)
```

Points that matter:

- **The app lives inside the bundled interpreter** (`python/lib/python3.X/site-packages/lesto/`), installed from
  the wheel. There is no venv (venvs are not relocatable: `pyvenv.cfg` holds an absolute `home`) and no
  `PYTHONPATH`. `bin/lesto` runs `python3 -I -m lesto`; `-I` ignores the user's `PYTHON*` variables and user
  site-packages, so a user's own Python installs can't leak into the service.
- **No console-script entry points are used** (`python/bin/lesto` from the wheel has an absolute shebang from
  the build machine; it is deleted at build time). The wrapper is the only entry point, on both OSes.
- **All four zips contain the same wheel.** `lesto-<ver>-py3-none-any.whl` is built once per release (hatchling
  from `requirements/build.lock`, as the Jenkins Wheel stage does) and installed into each bundled Python. Only
  `python/` differs between zips, so the app code in every zip is byte-identical and its sha256 is in the manifest.
- **`build-info.env` is flat `KEY=VALUE`**, not JSON, because `install.sh` reads it in bash without tools.
- **The installer guide is at the top** as `INSTALL.md`, so someone who unzips and looks sees it first.
- The zip never contains `install-service`, `bin/start`, `bin/setup` or the tests: it is not a checkout.

**Why zip, not tar:** the owner's decision, and the one archive format that Finder, Explorer (v1.1.0) and every
Linux desktop open without a terminal. Permissions inside a zip are unreliable, so `install.sh` sets every mode
itself when it copies the tree (§6); it never relies on the zip's modes, and the only thing a user must run from
the unpacked folder is `bash install.sh`.

### 2. The bundled Python, the wheels and psycopg

**Source: [python-build-standalone](https://github.com/astral-sh/python-build-standalone) (PBS)**, the
`install_only_stripped` archives, for the four targets `aarch64-apple-darwin`, `x86_64-apple-darwin`,
`x86_64-unknown-linux-gnu`, `aarch64-unknown-linux-gnu`. It is relocatable, built for old baselines (glibc 2.17
on Linux, which covers every distribution we support with a wide margin), ships pip and the licence texts of what
it links statically (OpenSSL, libffi, SQLite, ...), and is what `uv` installs for millions of users. We do **not**
build Python ourselves: that needs a build farm, a signing story and someone to own it.

**Python line: CPython 3.13.x.** It is the newest line in the CI matrix (`jenkins/macos-py3.13`,
`jenkins/linux-py3.13`, the Postgres stages and the Wheel stage all run on 3.13), psycopg-binary ships wheels for
it on all four targets, and `requirements/*.lock` already carry the hashes of those wheels. Moving the bundle to
3.14 or later is a one-line change in the lock below, done when the CI matrix moves.

**Pinning and verification.** A new committed file, **`packaging/python.lock`**:

```
# python-build-standalone, release <tag>, CPython 3.13.<n>. Edit, then bin/build-release --check-lock.
release = <PBS release tag, e.g. 20YYMMDD>
python  = 3.13.<n>
[aarch64-apple-darwin]       cpython-3.13.<n>+<tag>-aarch64-apple-darwin-install_only_stripped.tar.gz        sha256=...
[x86_64-apple-darwin]        cpython-3.13.<n>+<tag>-x86_64-apple-darwin-install_only_stripped.tar.gz         sha256=...
[x86_64-unknown-linux-gnu]   cpython-3.13.<n>+<tag>-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz   sha256=...
[aarch64-unknown-linux-gnu]  cpython-3.13.<n>+<tag>-aarch64-unknown-linux-gnu-install_only_stripped.tar.gz  sha256=...
```

- `bin/build-release` (TKT-195) downloads each archive from the PBS GitHub release into a per-user cache
  (`~/.cache/lesto-build/`, never the checkout), checks the sha256 **before** extracting, and refuses on a mismatch.
  The sha256 values are taken from the PBS release's published checksums when the lock is written, and a
  `--check-lock` mode re-verifies them against the release so a typo can't survive.
- The wheels go in with the bundled interpreter's own pip, from the existing locks, with hashes, in two steps:
  first `python/bin/python3 -m pip install --require-hashes --no-deps -r requirements/runtime.lock -r
  requirements/postgres.lock`, then the Lesto wheel on its own, `pip install --no-deps --no-index
  dist/lesto-<ver>-py3-none-any.whl`, after the build script has checked the wheel's sha256 against the value it
  recorded when it built it (the same value goes into `MANIFEST.json`). The two steps exist because
  `--require-hashes` rejects a bare local path (QA, TKT-192); the discipline is the same as `bin/setup`'s: nothing
  in a zip comes from an unpinned or unverified source. `greenlet` has a platform marker in the lock, so pip
  picks it per target itself.
- After the install the build **removes pip** (`python -m pip uninstall pip`, plus `ensurepip`'s wheels), compiles
  every `.py` to `.pyc` (`compileall`, `--invalidation-mode checked-hash`, so a root-owned tree that the service
  account cannot write to still starts fast), deletes `python/bin/lesto` and any other console script, and runs a
  self-test: `python3 -I -c "import lesto, sqlalchemy, alembic, psycopg, sqlite3, ssl"` and `python3 -I -m lesto
  --version` must print `VERSION`. Removing pip is deliberate: the tree is replaced whole on every upgrade (§6), so
  anything installed into it by hand would vanish; without pip that is not a surprise anyone can have.

**psycopg (LGPL-3.0).** The `postgres` extra (`psycopg[binary]`, i.e. `psycopg` + `psycopg-binary` with libpq
and OpenSSL inside the wheel) is installed in every zip, so the wizard can test a PostgreSQL connection and the
service can use one without a network at install time. The LGPL is satisfied the way it is for any dynamically
imported library: the zip's `NOTICE` names psycopg and psycopg-binary, their version, licence and source location,
`THIRD-PARTY-LICENSES/` carries the LGPL-3.0 text and the licences of libpq and OpenSSL (TKT-195 must verify
that the PBS `install_only_stripped` archive really ships CPython's and its static libraries' licence texts; if it
doesn't, the build takes them from the `full` archive of the same pinned release, and fails when it finds none),
and `INSTALL.md` says how to replace it (install another psycopg wheel into `python/` with an external pip, which is a documented,
unsupported operation). Lesto itself links nothing statically against psycopg. The repository is unchanged: it
still does not contain psycopg, only the hash of its wheel.

**Updates and security patches.** We own the runtime we ship. The rule: **a Lesto patch release (1.0.x) rebundles
within 14 days of a CPython security release on the bundled line, or of a PBS release that updates OpenSSL or
SQLite.** The same goes for a psycopg or SQLAlchemy security fix (edit `requirements/*.in`, `bin/lock`). The
exposure is small (the server has no TLS, the only TLS client is psycopg's own libpq to PostgreSQL) but the
promise is simple, and `MANIFEST.json` records the exact Python, PBS release, psycopg and SQLAlchemy versions of
every artifact so an operator can tell what they run.

### 3. Where things go on the machine

| | Linux | macOS |
|---|---|---|
| Program tree (`$ROOT`, read-only to the service) | `/opt/lesto` | `/opt/lesto` |
| Data dir (`LESTO_DATA_DIR`: `lesto.db`, `backups/`, `exports/`, `faces/`, `state.json`, `lesto.lock`) | `/var/lib/lesto` | `/Library/Application Support/Lesto` |
| Config (`LESTO_CONFIG_FILE`) | `/etc/lesto/config.env` | `/etc/lesto/config.env` |
| Database password, PostgreSQL only (`LESTO_DB_PASSWORD_FILE`) | `/etc/lesto/db-password` | `/etc/lesto/db-password` |
| Logs (`LESTO_LOG_FILE`, rotated by the server, TKT-10) | `/var/log/lesto/server.log` | `/Library/Logs/Lesto/server.log` |
| Service account | user and group `lesto` (system account, no login shell, home `/var/lib/lesto`) | user and group `_lesto` (hidden, uid/gid the first free in 300–499, shell `/usr/bin/false`, home `/var/empty`) |
| Service | `/etc/systemd/system/lesto.service` | `/Library/LaunchDaemons/com.lesto.server.plist` |
| CLI on `PATH` | `/usr/local/bin/lesto` → `/opt/lesto/bin/lesto` | the same |

**Modes and owners:**

- `/opt/lesto`: `root:root` (`root:wheel`), directories 0755, files 0644, executables 0755. **The service account
  cannot write its own program**, so a bug or a compromise in the server can't modify the code it runs next time.
- `/etc/lesto` 0755 `root`; `config.env` **0644 `root`** (it holds no secret, §5, so anyone on the machine can read
  the port, which the wrapper needs); `db-password` **0600 `lesto:lesto`** (`_lesto` on macOS), created with the
  mode set before the secret is written (TKT-194).
- The data dir 0750 `lesto:lesto`, and the service runs with **umask 077**, so `lesto.db`, its WAL, snapshots and
  exports are 0600. The log dir 0750 `lesto:lesto`.
- `/opt/lesto` on macOS, not `/usr/local/lesto` or `/Library/Lesto`: one program path on both OSes means one code
  path in `install.sh`, `uninstall.sh`, `lesto service` and the docs; `/opt` is where self-contained third-party
  software already lives on a Mac (`/opt/homebrew`, `/opt/local`), it is outside SIP, and it is not Homebrew's
  `/usr/local` on Intel Macs. The data stays where Apple expects it, as the owner decided. (Owner question Q1.)
- `/etc/lesto` on macOS too, for the same reason, and because the config must be readable by every user while
  the data dir is not. The alternative, `config.env` next to the database as checkouts do, is one line less of
  plist and is listed as question Q2.

**One rule for settings:** the service file (unit or plist) carries only the **paths** (`LESTO_DATA_DIR`,
`LESTO_CONFIG_FILE`, `LESTO_LOG_FILE`) and nothing else; **every choice** (port, bind address, database, mirror)
is in `config.env`, written by the wizard and editable by hand, read at startup as today. The service file is
never edited by users and is rewritten identically by every install.

**New setting, `LESTO_CONFIG_FILE`** (code change, TKT-196 or TKT-194): the server reads `config.env` from this
path when it is set in the real environment, else from `<data dir>/config.env` as today. It is honoured only from
the environment (it names the file that would otherwise be read, so it can't come from that file). The mode
warning of TKT-120 (`config_env_warning`) follows it. Checkouts and pip installs notice nothing.

### 4. The service, and what it reuses from TKT-63

**`bin/install-service` is not reused; it is superseded for packaged installs.** It is a checkout tool: it runs
`bin/start` in a checkout as the checkout's owner, writes *user* units and agents, carries the pre-rename labels,
and its guard (TKT-176) reads a checkout path out of a plist. None of that applies to `/opt/lesto` running as a
service account. It stays as it is for checkouts, including the live board, and TKT-63 keeps its own scope
(systemd user unit for checkouts, still to be run end to end on Linux). **TKT-63 is not a dependency of TKT-198
or TKT-199.** What carries over is the experience: one launcher per machine (TKT-5), never replace a service you
don't own (TKT-176), `RestartPreventExitStatus=2`, the server's own log rotation, and no secrets in service files.

**The logic lives in Python, not in bash.** A new stdlib-only module, **`lesto/service.py`**, exposed as
`lesto service install|uninstall|start|stop|restart|status|print` (root only, except `status` and `print`):

- `print` writes the unit or plist it would install and changes nothing (the `--print` of TKT-63), which is what
  the unit tests check with stubbed `systemctl`/`launchctl`, as `tests/test_service.py` does today.
- `install` writes the file, reloads, enables and starts; `uninstall` stops, disables and removes it. Both touch
  **only** a service file that carries our marker: the unit's first line
  `# lesto packaged install: /opt/lesto (written by lesto service <version>)`, and in the plist an XML comment
  `<!-- lesto packaged install: /opt/lesto -->`. A `lesto.service` or `com.lesto.server.plist` without the marker is
  refused with exit 2 and named, never replaced.
- `install.sh` and `uninstall.sh` are thin: everything that can run after the bundled Python is on disk calls
  `lesto service` and `lesto setup`. The same two commands serve the Windows MSI (v1.1.0: `lesto service` gains a
  Windows backend) and the native packages (v1.2: their `postinst` calls them). This is what makes v1.0.0's work
  reusable rather than a dead end.

**The unit (Linux):**

(Its `StandardOutput` and `StandardError` lines were changed by TKT-314; see the addendum at the end of this
section.)

```ini
# lesto packaged install: /opt/lesto (written by lesto service 1.0.0). Settings: /etc/lesto/config.env
[Unit]
Description=Lesto ticket tracker
Documentation=file:///opt/lesto/docs/operating.md
After=network.target

[Service]
Type=simple
User=lesto
Group=lesto
UMask=0077
Environment=LESTO_DATA_DIR=/var/lib/lesto
Environment=LESTO_CONFIG_FILE=/etc/lesto/config.env
Environment=LESTO_LOG_FILE=/var/log/lesto/server.log
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/lesto/bin/lesto serve
Restart=always
RestartSec=5
RestartPreventExitStatus=2
TimeoutStopSec=30
StandardOutput=journal
StandardError=journal
# Hardening. Writes go only to the data and log dirs (fsync'd SQLite, snapshots, the lock, log rotation).
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/lesto /var/log/lesto
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictSUIDSGID=yes
LockPersonality=yes

[Install]
WantedBy=multi-user.target
```

- `Restart=always` with `RestartPreventExitStatus=2`, as the tested checkout unit: a refused setting stops, a
  crash or a bind clash (exit 1 after the back-off) retries. `TimeoutStopSec=30` leaves the shutdown snapshot time.
- The log goes to the file the server rotates itself, exactly as under launchd and in checkouts; journald gets
  systemd's own start/stop lines only. One log path on every platform beats a second mechanism.
- `ProtectSystem=strict` + `ReadWritePaths` is why the mirror is not a wizard question in v1.0.0: a
  `LESTO_MIRROR_DIR` on Linux needs a drop-in (`systemctl edit lesto` → `ReadWritePaths=/mnt/nas/lesto-mirror`),
  which `INSTALL.md` documents under "An off-machine copy". The server reports a failing mirror in health and the
  board shows the banner, so a forgotten drop-in is visible, not silent.
- `AF_UNIX` stays allowed for a PostgreSQL on a local socket.

**The LaunchDaemon (macOS), label `com.lesto.server`:**

```xml
<!-- lesto packaged install: /opt/lesto (written by lesto service 1.0.0). Settings: /etc/lesto/config.env -->
<plist version="1.0"><dict>
  <key>Label</key><string>com.lesto.server</string>
  <key>ProgramArguments</key><array><string>/opt/lesto/bin/lesto</string><string>serve</string></array>
  <key>UserName</key><string>_lesto</string>
  <key>GroupName</key><string>_lesto</string>
  <key>Umask</key><integer>63</integer>
  <key>EnvironmentVariables</key><dict>
    <key>LESTO_DATA_DIR</key><string>/Library/Application Support/Lesto</string>
    <key>LESTO_CONFIG_FILE</key><string>/etc/lesto/config.env</string>
    <key>LESTO_LOG_FILE</key><string>/Library/Logs/Lesto/server.log</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>/Library/Logs/Lesto/server.log</string>
  <key>StandardErrorPath</key><string>/Library/Logs/Lesto/server.log</string>
</dict></plist>
```

(`Umask` is decimal in a plist: 63 is 077.) `KeepAlive` restarts it after a crash; the 60 s sleeps in the server
(bind clash, refused config) keep the retry rate at about once a minute, as on the live board. `pmset autorestart 1`
is **not** set by the installer (it is a machine-wide power policy); `INSTALL.md` mentions it as the one-liner for a
Mac that must come back after an outage.

**Names, and the collision rule.** `com.lesto.server` and `lesto.service` are the product's canonical names,
which ADR-0008 reserved for Lesto. They belong to the **packaged** install from now on. The checkout service keeps
`com.baton.server`/`baton.service` as today; when it is renamed (ADR-0008's deferred step) it must take names that
can't collide with a packaged install on the same machine, such as `com.lesto.checkout` / `lesto-checkout.service`.
`bin/restore` currently lists `com.lesto.server` among the labels it stops in a checkout; that line goes (code
change, §9), so a checkout tool never stops a packaged daemon.

#### Addendum (2026-12-29, TKT-314, software-architect's design on the ticket): the unit logs to the journal

The unit above was first written with `StandardOutput=append:/var/log/lesto/server.log` and the same for
`StandardError`. Those two lines are now `StandardOutput=journal` and `StandardError=journal`; nothing else in the
unit changed, and the LaunchDaemon is unchanged.

**Why.** systemd (PID 1, root) opens an `append:` path itself, before it applies the mount namespace and before it
switches to `User=`, with a plain `open()` that follows symbolic links and creates a missing file (read in the
v252 and v255 sources). `/var/log/lesto` belongs to the service account, because the server rotates its own log
(rename and re-create, TKT-10). So whoever controls the service account could put a link at `server.log`, let the
process exit, and have root append the service's output to any file at the next restart, with no action by an
admin. TKT-313 closed the same door in `install.sh`; this was the larger half.

**The design.**
- The unit sends stdout and stderr to the journal. What is written before the server has its own file (a missing
  interpreter, an import error, a failure in the wrapper) is in `journalctl -u lesto`.
- The server opens `LESTO_LOG_FILE` itself, as the service account: `O_WRONLY|O_CREAT|O_APPEND|O_NOFOLLOW`, mode
  0640 less the umask (0600 under the unit's `UMask=0077`), regular files only, and puts it on fds 1 and 2
  (`open_own_log` in `server.py`). It does so only when `LESTO_LOG_FILE` is set and stdout is not already that
  file, so launchd installs and checkouts, whose service manager hands the server the file, are untouched. This is
  step 0 of the start: before the configuration checks, the bind and the instance lock, whose order (ADR-0010 §4)
  is unchanged; it touches nothing but the log, and it leaves one line in the journal naming the file.
- The rotation of TKT-10 uses the same open, so a link planted at the name between the rename and the re-create is
  not followed either.
- If the file cannot be opened (a link, a FIFO, a file that root left there with mode 0600) the server says so in
  one line on stderr, which is the journal, and keeps logging there. A log is never a reason not to start. The
  admin removes what is at the name and restarts.
- Everything in the log folder is now done by the service account, so a link planted there leads nowhere that
  account could not already write.

**Upgrade.** `install.sh` runs `lesto service install` on every install and upgrade; it replaces a unit that
carries the marker, runs `systemctl daemon-reload` and restarts. The new server appends to the existing
`server.log`. Nothing to migrate. `install.sh` still creates `server.log` for the service account and still refuses
a link there (TKT-313): no longer needed by systemd, kept as a cheap check.

**Rejected.** A root-owned log directory with a pre-created file (breaks the server's own rotation, needs
logrotate with copytruncate and a second owner of the file); `LogsDirectory=` (it only creates and chowns the
directory, systemd would still open the file as root); the journal only (drops `server.log`, the rotation of
TKT-10, and every doc and in-product hint that names the file). The "journald for the logs" alternative rejected
below stays rejected as the *only* log; the journal is now the unit's stdout, not the server's log.

**macOS.** The LaunchDaemon keeps `StandardOutPath`/`StandardErrorPath`. Apple's published launchd source
(842.92.1, `job_setup_attributes`) switches to the job's user before it opens those paths, so the file is opened
as `_lesto`, not as root. That source is old and today's launchd is closed, so this is not verified on a current
macOS; if a test on TKT-199's VM shows root opening it, the plist gets the same change (drop the two keys; the
server already opens the file whenever stdout is not it).

**Update 2026-12-29.** The start under a real systemd, and that a dangling link planted as `lesto` is not created at
the next restart, were run in TKT-298 on Debian 12 and Ubuntu 24.04 (arm64, local virtual machines). The macOS
LaunchDaemon part above is still not verified.

### 5. The wizard and the credentials contract (what TKT-193, TKT-194 and TKT-196 implement)

**`lesto setup`**, stdlib-only, in the package, run as root by `install.sh` and by hand for later changes
(`sudo lesto setup`). One wizard for every installer, now and later.

**What it asks**, in order, with the default in brackets:

1. Database: `sqlite` [default] or `postgresql`.
2. For PostgreSQL: host, port [5432], database [lesto], user [lesto], password (hidden input, never echoed),
   `sslmode` [`require` for non-local hosts, `prefer` for localhost, per ADR-0010 §1]. The connection is tested
   before anything is written, with the checks and exact messages of TKT-193 (version ≥ 15, privileges, `pg_trgm`,
   not a transaction-mode pooler, an empty or Lesto-owned database). On failure: retry, go back, or abort; it never
   writes a config that failed its test.
3. Port [the first free port in 7654..7777, probed on 127.0.0.1 at that moment]. A port the user types is checked
   the same way.
4. Network: `loopback` [default] or `all` (every interface). `all` sets `LESTO_HOST=0.0.0.0` and
   `LESTO_ALLOW_REMOTE=1`, and the wizard says plainly what that means today: the whole API then requires tokens,
   the web board has no login before M2, and the supported way to reach the board from other devices is Tailscale
   Serve or a reverse proxy with a login (README "Remote access"). The wizard only records the choice; **the first
   admin token is not made here** (there is no database yet on a fresh install, and `lesto token --local` needs
   the schema at head): `install.sh` makes it after the service is up (§6 step 10). Run by hand (`sudo lesto
   setup`), the wizard ends by printing that command instead.
5. Nothing else. The data dir, config and log paths are fixed by this ADR, not asked. The mirror is a
   `config.env` edit (§4).

**What it writes**, through TKT-194's writer (temp file in the same directory, mode set before content, fsync,
`os.replace`, directory fsync):

- `/etc/lesto/config.env`, 0644 root, with a header line (`# written by lesto setup <version> <date>; edit and
  restart with: sudo lesto service restart`) and only the chosen keys: `LESTO_PORT`, `LESTO_HOST` and
  `LESTO_ALLOW_REMOTE` (when not loopback), `LESTO_DATABASE_URL` without any password plus
  `LESTO_DB_PASSWORD_FILE=/etc/lesto/db-password` (PostgreSQL). SQLite needs no key: the default is
  `<data dir>/lesto.db`. Re-running shows the current values (password masked), changes only what the user edits,
  and keeps the previous file as `config.env.bak` (it holds no secret).
- `/etc/lesto/db-password`, 0600 `lesto`, one line, PostgreSQL only. Removed when the database is switched to
  SQLite. This is the existing `LESTO_DB_PASSWORD_FILE` mechanism (TKT-120): no new key, the server already
  reads it, redacts it, and the canary tests of ADR-0010 A.5 already cover it.
- Nothing in the data dir. It does not start the server, does not create tables, does not migrate: the first
  start does Alembic with the pre-migrate snapshot, as always (ADR-0010 §4).

**Credential rules** (TKT-194, security review by Tomas):

- The password never appears in argv, in the environment of the service, in `config.env`, in logs, in `/api/*`,
  in error messages or in the installer's output. In unattended mode it comes from a file
  (`LESTO_SETUP_PG_PASSWORD_FILE`) or, second best, an environment variable of the `setup` process
  (`LESTO_SETUP_PG_PASSWORD`), never a flag.
- The server refuses to start, before the bind, when `db-password` is group- or world-readable or not owned by the
  service account (today it warns for `config.env`; a packaged install has no restart-loop lock-out problem
  because `lesto service` writes the file right, and a refusal is exit 2, so systemd stops rather than loops).
  Checkouts keep the warning.
- Managed setups may point `LESTO_DB_PASSWORD_FILE` elsewhere in `config.env`; the wizard leaves such a line
  alone when it finds one.

**Unattended mode**, the contract `install.sh` uses: `lesto setup --unattended` reads answers from
`--answers-file <path>` (KEY=VALUE, the same keys as below, mode 0600 recommended) and from the environment
(`LESTO_SETUP_*`, which win over the file):

| Key | Values | Default |
|---|---|---|
| `LESTO_SETUP_DB` | `sqlite` \| `postgresql` | `sqlite` |
| `LESTO_SETUP_PORT` | 1024–65535, or `auto` | `auto` (first free in 7654..7777) |
| `LESTO_SETUP_BIND` | `loopback` \| `all` | `loopback` |
| `LESTO_SETUP_PG_HOST`, `_PG_PORT`, `_PG_NAME`, `_PG_USER`, `_PG_SSLMODE` | as interactive | `5432`, `lesto`, `lesto`, per host |
| `LESTO_SETUP_PG_PASSWORD_FILE` or `LESTO_SETUP_PG_PASSWORD` | the password | required for PostgreSQL |
| `LESTO_SETUP_PUBLIC_URL` | an `http(s)://` address, or `none` | left out: the `LESTO_PUBLIC_URL` already in `config.env` stays; `none` removes it (TKT-296: a public address makes Lesto require accounts from its first start) |
| `LESTO_SETUP_SKIP_DB_TEST` | `1` | off; only for a database that is not reachable at install time, with a loud note |
| `LESTO_SETUP_TOKEN_FILE` | a path | `/etc/lesto/admin-token`; where `install.sh` writes the first admin token: when the settings the wizard left require accounts, or `BIND=all` (TKT-336; read by install.sh, not by the wizard) |

No prompts in unattended mode; a missing or invalid answer is exit 2 with one line naming the key.

**Exit codes**, the whole integration contract (there are no JSON status lines; `install.sh` is the only caller,
and after exit 0 it reads `LESTO_PORT` back from `config.env` like the wrapper does):

| Exit | Meaning |
|---|---|
| 0 | written |
| 1 | an error while writing (disk, permissions); the previous config is intact |
| 2 | refused and nothing written: invalid input, not root, a running instance on the chosen port or a held `lesto.lock`, a non-empty foreign database (TKT-193) |
| 3 | the database connection test failed (unattended) or the user aborted (interactive); nothing written |

**The `bin/lesto` wrapper** reads `LESTO_PORT` and `LESTO_HOST` from `/etc/lesto/config.env` (a `grep`, not a
`source`) and exports `LESTO_URL` when the caller hasn't set one, so `lesto board DEMO` and
`claude mcp add --scope user lesto -- /usr/local/bin/lesto mcp` work on whatever port the install landed on,
with no extra setting. The checkout's CLI is unchanged (it reads nothing, TKT-177). When run as root, the
wrapper runs the data-touching subcommands (`db`, `restore`, `snapshot`, `token --local`) as the service account
(`sudo -u lesto`), because the data dir is 0750; `setup` and `service` stay root. Any other user gets the HTTP
client, as today.

### 6. `install.sh`: behaviour, upgrade, refusals

One `install.sh` in the repository (`packaging/install.sh`), the same file in every zip, with `case "$(uname -s)"`
for the few OS-specific commands (service account creation, quarantine, the `lesto service` backend is picked by
`lesto service` itself). POSIX sh with bash where needed (`bash` is on every supported system). Run as
**`sudo bash install.sh`** from the unpacked folder; `--help` prints the usage and `--dry-run` prints the plan
(paths, user, version comparison, every action) and changes nothing, which is what the unit tests check.

**Flags:** `--unattended` (no prompts; the wizard reads `--answers-file` / `LESTO_SETUP_*`), `--answers-file
<path>`, `--reconfigure` (run the wizard on an upgrade or re-install too), `--yes` (skip the confirmation of the
plan), `--dry-run`, `--help`. Nothing that overrides paths: there is no `LESTO_INSTALL_ROOT` or test root
(TKT-176's lesson: an exported test override is a loaded gun in an operator's shell). Tests run in VMs (§8).

**Steps, in order** (these are `install.sh`'s; a server from pip has no `install.sh`, and `lesto setup` and
`lesto service install` do the account, the directories and the unit there: see the amendment of 2026-12-28):

1. **Preflight, before anything is written.** Root; `uname -s` equals `OS` and `uname -m` maps to `ARCH` in
   `build-info.env`, else exit 2 *"this zip is for linux-x86_64; this machine is linux-arm64; download
   lesto-1.0.0-linux-arm64.zip"*; Linux: `/run/systemd/system` exists (else exit 2: Lesto's installer needs
   systemd); macOS: version ≥ `MIN_OS` from `build-info.env` (else exit 2); a short note if the OS release is
   outside the tested list, with no refusal. **Linux only:** `python/bin/python3 -I -c 'import sqlite3, ssl'` from
   the unpacked tree must run; it is what tells a too-old glibc or a musl system apart (exit 2 with the glibc
   baseline in the message), and on Linux there is no quarantine. **On macOS nothing from the unpacked folder is
   executed, ever:** the download may be quarantined (§9), so the first execution of bundled code is the self-test
   on the clean, root-owned copy in step 6, after the quarantine strip and the signature check; a Mac that can't
   run the bundle fails there, before the swap, with the tree removed again. `unzip`/`zip` are not needed: the
   user already unpacked.
2. **Guards.** A checkout-run Lesto on this machine is refused, exit 2, with the file named: on macOS a loaded or
   present `com.baton.server` or `com.ticketing.server` in `/Library/LaunchDaemons` or any
   `/Users/*/Library/LaunchAgents`; on Linux a `baton.service` in `/etc/systemd/system`, `/usr/lib/systemd/system`
   or any `/home/*/.config/systemd/user`, `/root/.config/systemd/user`. The message says that a packaged install
   and a checkout service must not share a machine, and how to remove the checkout service
   (`bin/install-service --uninstall` from its checkout). A `lesto.service`/`com.lesto.server` **without our
   marker** is refused the same way. The guard is the installer's, and `lesto service install` checks the marker
   again.
3. **Version comparison** against `/opt/lesto/VERSION` (semver, pre-release aware):
   - none: **fresh install**
   - older than the zip: **upgrade**
   - equal: **re-install** (idempotent repair: the tree is replaced, config and data untouched, no wizard unless
     `--reconfigure`)
   - newer than the zip: **refused**, exit 2: *"installed 1.0.2, this zip is 1.0.1: downgrades are not
     supported. To go back to 1.0.1, reinstall 1.0.1 only after restoring the snapshot taken before the 1.0.2
     migration (see INSTALL.md, Going back)"*. The owner decided no downgrade (Q10); the server itself also refuses
     a newer schema (`schema: "newer"`, ADR-0010 §4), so a forced downgrade could never serve anyway.
4. **Plan and confirmation**: the actions, paths and the version transition are printed; `--yes` or Enter.
5. **Upgrade only: stop and snapshot.** `lesto service stop`, wait until `lesto.lock` and the port are free (60 s,
   else exit 1 with nothing changed). Then, **SQLite:** `lesto snapshot --reason preupgrade-<old>` as the service
   account, an offline copy through the SQLite backup API into `backups/lesto-preupgrade-<old>-<ts>.db`, under its
   own cap of 3 like the pre-migrate snapshots (code change, §9; the pre-migrate snapshot of a schema change is
   still taken by the server at first start, as always). **PostgreSQL:** no snapshot; one line tells the operator
   to take theirs (ADR-0010 §6: Lesto never restores a database it doesn't own).
6. **The tree.** Copy the unpacked folder to `/opt/lesto.new` with the modes of §3, **then** on macOS
   `xattr -dr com.apple.quarantine /opt/lesto.new` and `codesign --verify` every Mach-O (re-sign ad hoc with
   `codesign -s -` only if a file fails), then the self-test (`/opt/lesto.new/bin/lesto --version` equals
   `VERSION`). Then `mv /opt/lesto /opt/lesto.prev` and `mv /opt/lesto.new /opt/lesto`: two renames on one
   filesystem, so the tree is never half-copied at its final path. `uninstall.sh` is kept in the tree;
   `install.sh` is not (it must be run from a zip of the version being installed).
7. **Account and directories.** Create `lesto`/`_lesto` if missing (`useradd --system --home-dir /var/lib/lesto
   --shell $(command -v nologin) lesto`; macOS `dscl` with the first free uid in 300–499, `IsHidden 1`); create the
   data, config and log dirs with the owners and modes of §3; `ln -sfn /opt/lesto/bin/lesto /usr/local/bin/lesto`.
8. **Fresh install (or `--reconfigure`): the wizard**, `lesto setup` from `/opt/lesto` (never from the unpacked,
   quarantined folder), interactive when stdin is a TTY and `--unattended` is absent. Exit 2 or 3 from the wizard
   ends the install with the same code and the config untouched (the wizard writes nothing on 2 or 3). On a
   fresh install `/opt/lesto` stays in place, harmless, with no service, and re-running `install.sh` resumes at
   this step. On an upgrade with `--reconfigure` the new tree is already in place and **the service stays stopped**
   (step 5 stopped it; the install never starts a service on a config the wizard didn't finish): the message says
   so and gives the two ways on: re-run `install.sh` (it resumes here) or `sudo lesto service start` to run the
   new version on the previous config. On an upgrade without `--reconfigure` the existing config is kept as it is
   and this step is skipped.
9. **Service:** `lesto service install` (writes the file with the marker, `daemon-reload`/`bootstrap`, enable,
   start), then wait up to 60 s for `GET /api/v1/health` on the configured port to answer 200. With PostgreSQL
   unreachable, health is 200 with `reachable: false`; that counts as started and is reported as such.
10. **The first admin token, when the settings require accounts or the bind is `all`** (as the wizard left
    them, step 8; fresh install or `--reconfigure`; until TKT-336 only for `all`). Only now does a database exist at head, so `install.sh` runs, as the
    service account and with the three path variables of §3 exported,
    `lesto token create --local admin --scope admin` (TKT-84; it writes into the running server's database, which
    is what `--local` is for). Interactive: the token is printed **once** on the terminal and stored nowhere.
    Unattended: it is written to `LESTO_SETUP_TOKEN_FILE` (default `/etc/lesto/admin-token`), created 0600
    `root:root` before the secret is written, and the output names the path, never the token, so an installer log
    holds no secret. With PostgreSQL unreachable at this point the token can't be made: the install still
    succeeds, says so, and prints the command to run later. A loopback install makes no token (token-free mode on
    loopback, as today). *Amended 2026-12-29 (TKT-336):* the step also runs on a loopback bind when the settings
    the wizard left require accounts (`LESTO_AUTH`, `LESTO_REQUIRE_TOKEN` or a public `LESTO_PUBLIC_URL`).
    `install.sh` does not read or name them: it asks `lesto/configaccess.py` (`main(["access", FILE])`:
    `accounts` or `open`), which reads `config.env` as the server does (the first line of a key wins), because a service install now requires accounts by default
    (TKT-335) and the `lesto` command and agents on the machine would otherwise get 401. It never makes a second
    token: not over an existing token file, and not while `lesto token list --local --json` (added for this: a
    token's name can hold anything, so the table for people is not parsed) lists an admin token that is neither
    revoked nor expired.
11. **Verify and finish.** Print the board URL, the log path, the MCP registration line, the CLI hint, and where
    the data is. On an upgrade, remove `/opt/lesto.prev` only now.
12. **Upgrade failed to start** (no healthy answer within 60 s): if health's `schema_revision` is unchanged from
    before the stop (install.sh records it in step 5, or the log says no migration ran), swap `/opt/lesto.prev`
    back, restart, and report *"rolled back to <old>"*, exit 1. If a migration ran, do **not** roll back (the old
    code can't serve the new schema); leave the new tree running or stopped as it is, point at the log and the
    pre-upgrade and pre-migrate snapshots, exit 1. This is `bin/deploy`'s rule (ADR-0012 §5) applied to the
    packaged install.

**Idempotence.** Every step checks before it acts (account exists, dir exists, symlink points right, service
file identical). Running the same zip twice leaves one service, one tree, one config. A crash half-way leaves
either the old tree or the new one at `/opt/lesto`, never a mix, and the service either stopped (upgrade) or not
yet installed (fresh); re-running completes it.

**Port fallback and where the port is recorded.** The fallback is **chosen at setup time, then fixed**: the
wizard probes 7654 upward to 7777, writes the first free one as `LESTO_PORT` into `config.env`, and from then on
the server binds that port or fails loudly as today (TKT-5's back-off, TKT-177's message). The record of "the
port it ended up on" is `config.env` (readable by all), the startup line in the log (`running at
http://127.0.0.1:7655`), `/api/health`, `lesto service status`, and the wrapper, which reads it for every client on
the machine. A fallback *at every start* was considered and rejected: the port is the address every client,
bookmark and `tailscale serve` mapping uses, and a port that quietly moves because something else grabbed 7654
at boot is a board that silently disappears for every agent. If the owner wants the runtime fallback anyway,
the server would write `<data dir>/instance.json` after a successful bind and the wrapper would read it; that is
question Q3.

### 7. `uninstall.sh`

Run as `sudo bash /opt/lesto/uninstall.sh` (the copy in the tree) or from the zip; both are the same file. The
script first copies itself to a temp file and re-executes from there, so removing `/opt/lesto` can't pull the
running script from under itself.

- **Default:** `lesto service stop` (the server takes its shutdown snapshot and releases the lock), `lesto service
  uninstall` (only a service file with our marker), remove `/opt/lesto`, `/opt/lesto.prev`, `/usr/local/bin/lesto`.
  **Keep** the data dir, `/etc/lesto`, the logs and the service account, and say so: *"kept: your tickets in
  /var/lib/lesto, the settings in /etc/lesto, the logs in /var/log/lesto. A later install.sh finds them again. To
  remove everything: sudo bash uninstall.sh --purge"*. The account is kept with the data so the data's owner still
  exists.
- **`--purge`:** prints the summary of what will be deleted and asks for `yes` (or `--yes`); then also removes
  the data dir, `/etc/lesto` (with `db-password`), the log dir, and the service account and group. With
  PostgreSQL it **never** drops or touches the remote database; it says so and prints the `DROP DATABASE`/`DROP
  ROLE` the operator may run.
- **Idempotent and tolerant:** a stopped or broken service, a missing tree, a half-done earlier uninstall: each
  step is skipped when there is nothing to do, and a second run says *"nothing to do"* with exit 0. Leaves no
  process, no listening port, no service file; the test checks all three.
- `--dry-run` and `--help` as in `install.sh`. It never reads or writes anything outside the paths of §3.

### 8. Build hosts, the two Linux architectures, the glibc baseline

**Where zips are built** (`bin/build-release <version>`, TKT-195, run by the Jenkins installer stages, TKT-204):

| Zip | Built | How |
|---|---|---|
| `macos-arm64` | on the CI Mac (`ci` user), natively | download PBS, install the wheels with the bundled pip, sign ad hoc, zip |
| `macos-x86_64` | on the CI Mac, under Rosetta 2 | the same; the x86_64 PBS interpreter runs under Rosetta, so pip and the self-test are real runs, not cross-builds |
| `linux-arm64` | in a Docker container via Colima, natively (the Mac is arm64) | a pinned `debian:12-slim` image with `curl`, `tar`, `zip`; the same build script |
| `linux-x86_64` | in a `--platform linux/amd64` container via Colima with Rosetta (`colima start --vz-rosetta`) | the same; Rosetta runs the x86_64 user space at near-native speed, qemu is the fallback and is only slower |

The build is the same Python script (`bin/build-release`, stdlib, run with the host `python3`) on every host; it
takes the target as an argument, builds every target it can on the host it runs on and **lists the ones it
skipped and why** (no Colima, no Rosetta), never silently. A build never needs a compiler: it downloads a verified
interpreter and installs pre-built wheels (`psycopg-binary` ships manylinux2014 `x86_64` and `aarch64` wheels and
macOS `x86_64` and `arm64` wheels for 3.13; everything else is pure Python). So building under emulation is
cheap: a few minutes per zip, most of it downloads, which the cache keeps.

**Signing on macOS** happens at build time: every Mach-O in `python/` (`bin/python3.13`, `lib/*.dylib`,
`lib/python3.13/lib-dynload/*.so`, psycopg's bundled libpq and OpenSSL) gets an ad-hoc signature (`codesign
--force -s -`), which Apple Silicon requires to run native code at all. PBS does not promise signed macOS
binaries, so we sign, idempotently. The build verifies every signature afterwards (`codesign --verify
--deep`), and `install.sh` verifies again on the user's machine. Ad-hoc signatures carry no identity and satisfy
no Gatekeeper policy; they are the floor that makes the code executable. Gatekeeper itself is §9.

**glibc baseline: 2.34** (RHEL/Rocky/Alma 9), the oldest glibc among the supported distributions (Debian 12 has
2.36, Ubuntu 24.04 2.39, Fedora newer). PBS targets 2.17 and manylinux2014 wheels need 2.17, so the zips would
run on far older systems; 2.34 is what we **promise and test**, and what `install.sh` names when the bundled
interpreter fails to run. The build asserts the promise: a scan of every ELF in the Linux zips for versioned
`GLIBC_x.y` symbol requirements must find nothing above 2.34 (it finds about 2.17 today); the build fails
otherwise. musl systems (Alpine) are unsupported: the glibc interpreter won't run there and `install.sh` says so.

**Testing the two Linux architectures** (TKT-204):

- **arm64 Linux: the full matrix, natively.** Lima VMs (Colima's own engine, already installed) with the real
  distributions and real systemd: Debian 12, Ubuntu 24.04, Rocky 9 (standing in for RHEL/Alma) and current
  Fedora, each from the distribution's arm64 cloud image pinned by checksum. Per distribution: `install.sh
  --unattended` with SQLite, then with the CI PostgreSQL (throwaway database, TKT-191 item 4), health on the
  chosen port, a kill and the restart, an upgrade from the previous zip that keeps the data, `uninstall.sh` keeps
  the data, `--purge` removes it, no process or port left, the permission and canary checks. Containers are not
  enough: systemd needs a VM, which is why TKT-63 never got its Linux run.
- **x86_64 Linux: one full run under emulation, the rest by construction.** The same scripts and the same wheel
  go into both Linux zips; only the interpreter's architecture differs. So the x86_64 zip gets the complete
  install/upgrade/uninstall run in **one** qemu-emulated Lima VM (Debian 12, x86_64; slow but real systemd), plus
  the build-time self-test. If the owner provides x86_64 Linux hardware or a VM host (question Q4), the full
  matrix runs there instead and the qemu run is dropped.
- **macOS arm64: a macOS VM on the CI Mac.** The live board's launchd domain and `data/` are never touched by a
  test (CLAUDE.md, ADR-0012 §8), so installer tests on the CI Mac run inside a **macOS virtual machine**
  (Virtualization.framework via Tart, under the `ci` user, with the same `taskpolicy`/`nice` caps as Colima;
  about 40 GB of disk per base image). The zip under test is given the quarantine attribute (`xattr -w
  com.apple.quarantine`) before `install.sh`, so the Gatekeeper path of §9 is what is tested. Alternative: the
  clean Mac that TKT-191 asks for, as a Jenkins agent. Question Q5.
- **macOS x86_64: smoke only.** Apple Silicon can't run an x86_64 macOS VM. The x86_64 zip is built and
  self-tested under Rosetta (the server starts and answers health from the unpacked tree, on a random port and a
  temp data dir), and `MANIFEST.json` marks it `tested: smoke`. An Intel Mac (question Q4) would make it `e2e`.

**The manifest tells the truth.** `releases/<version>/MANIFEST.json` has, per artifact: file, os, arch, size,
sha256, the sha256 of the wheel inside, Python version and PBS release, psycopg and SQLAlchemy versions, the
source commit, the build host kind (`macos-native`, `linux-native`, `linux-rosetta`, `macos-rosetta`), and
**`tested`: `e2e` | `smoke`** with the distributions it ran on. The release notes repeat the `smoke` ones. Nothing
is marked tested that CI didn't run.

**When the installer stages run.** They are heavy (VMs), so Jenkins runs them on `main`, on `release/*`
branches and on any branch whose diff touches `packaging/`, `bin/build-release`, `lesto/service.py`,
`lesto/setup.py`, `requirements/`, `pyproject.toml` or `VERSION`; other branches get a skipped status, never a
green one (Kenji decides the mechanism in TKT-204). At most one VM runs at a time, under the existing
resource caps of ADR-0012 §8.

### 9. macOS Gatekeeper and quarantine: both, in this order

A zip downloaded in a browser carries `com.apple.quarantine`; Archive Utility propagates it to everything it
extracts (the `unzip` command and `curl` do not). On the current macOS, a quarantined script or binary run from
a terminal is blocked (*"zsh: operation not permitted"* for a script; *"cannot be opened because the developer
cannot be verified"* / *"Apple could not verify"* for a binary), and since macOS 15 the only way past the dialog is
System Settings → Privacy & Security. On Apple Silicon, unsigned native code is killed outright. Without a
Developer ID and notarization (not in v1.0.0, owner decision), the design has to avoid the dialog rather than
survive it:

1. **The scripts are run through the interpreter, not executed:** `sudo bash install.sh`. bash reads a file; it
   does not `exec` a quarantined one, so there is no block and no dialog. `INSTALL.md` gives exactly that command
   and never `./install.sh`.
2. **`install.sh` strips the quarantine from its own copy**, `xattr -dr com.apple.quarantine /opt/lesto.new`,
   **before** anything in it runs (step 6 of §6). It touches only the tree it installed, never the user's download
   or anything else. The first execution of bundled code is the self-test on the clean, root-owned copy; the
   wizard and the daemon run from there too.
3. **Every Mach-O is ad-hoc signed at build time** (§8) and verified at install time, so the arm64 kernel
   accepts it and nothing was corrupted in transit.

**The user-visible steps**, as `INSTALL.md` will print them: download the zip, double-click it (or `unzip`), open
Terminal, `cd` into the folder, `sudo bash install.sh`, type the admin password, answer the wizard. No dialog
appears, because on macOS `install.sh` executes nothing from the unpacked folder: not the preflight self-test
(Linux only, §6 step 1), not the wizard, not the daemon. The first bundled code to run is the self-test on the
installed copy, after step 2 above. The one warning a user *can* see is Finder's, if they double-click `install.sh` or `bin/lesto` instead
of using Terminal: the guide says to use Terminal, and what the dialog means if they didn't. CI tests the exact
path: a zip with the quarantine attribute set, unpacked with Archive Utility's behaviour (`ditto` sets the
attribute like Archive Utility), `sudo bash install.sh` in a macOS VM, and the service running afterwards.

When a Developer ID exists (a later release), the build signs with it and notarizes the zip; steps 1–2 stay
harmless and `xattr` becomes a no-op for a notarized tree. Nothing in this design has to be undone.

### 10. Durability, unchanged

The packaged server is the same `server.py`; every must-preserve rule holds by construction: bind, then the
`lesto.lock` flock, then integrity check and auto-restore, then Alembic with its pre-migrate snapshot (capped at
3), WAL + `synchronous=FULL` from the engine's connect hook, every write one `BEGIN IMMEDIATE` transaction,
bounded tiered snapshot retention in `<data dir>/backups`, every connection closed by its context manager. The
installer adds the **pre-upgrade snapshot** (§6 step 5, its own cap of 3) and otherwise only has to keep out of
the way: the data and log dirs are writable by the service account and nothing else is; `ProtectSystem=strict`
lists exactly those two paths; `UMask=077` makes the database files 0600; `TimeoutStopSec`/launchd's SIGTERM give
the shutdown snapshot its 30 s; the log file is the one the server rotates. The Windows items of TKT-192's
original brief (the `fcntl` instance lock, NTFS and WAL behaviour) are v1.1.0's (TKT-197) and are not decided
here.

### 11. `releases/<version>/` and what is committed

```
releases/1.0.0/
  lesto-1.0.0-linux-x86_64.zip      gitignored
  lesto-1.0.0-linux-arm64.zip       gitignored
  lesto-1.0.0-macos-arm64.zip       gitignored
  lesto-1.0.0-macos-x86_64.zip      gitignored
  lesto-1.0.0-py3-none-any.whl      gitignored (the wheel every zip contains)
  lesto-1.0.0.tar.gz                gitignored (the sdist)
  SHA256SUMS                        committed; `sha256sum -c` / `shasum -a 256 -c` format
  SHA256SUMS.asc                    optional detached GPG signature of SHA256SUMS only (question Q6)
  MANIFEST.json                     committed (§8)
  RELEASE-NOTES.md                  committed; the version's CHANGELOG section plus the `tested` table
```

`.gitignore` gets `/releases/*/*.zip`, `/releases/*/*.whl`, `/releases/*/*.tar.gz`. `bin/build-release` refuses a
dirty tree, a version that differs from `VERSION`, a commit that is not green on CI (the same status check as
`bin/release tag`), and an existing `releases/<version>/`; it never pushes, uploads or publishes (owner rule;
`docs/runbooks/release.md`). Where the zips are handed to users (a shared drive, an email, a GitHub release later)
is the owner's step and outside this ADR.

## Alternatives considered

- **System Python** (TKT-191 Q1 option B). Rejected by the owner: the four supported distributions ship four
  different Pythons, macOS ships none that is new enough, and the installer would need the network and a
  package manager. (For the zip. A venv that root makes from the distribution's Python and fills with pip became a
  second supported route on Linux in the amendment of 2026-12-28, TKT-310.)
- **A venv inside the zip, or `pip install --target` with `PYTHONPATH`.** A venv is not relocatable; a target dir
  needs `PYTHONPATH`, which `-I` rightly ignores and which users override by accident. Installing into the bundled
  interpreter's own site-packages is the shape PBS is made for.
- **PyInstaller / Nuitka / a single binary.** Hides the interpreter, which makes `lesto db`, `lesto restore`
  and the MCP server harder to reason about and debug, and still needs the same per-target build and signing.
  No gain for a tool whose users are developers.
- **Building Python ourselves.** A build farm, a toolchain per target and an owner for it. PBS is maintained,
  verified by hash and used at scale.
- **Reusing `bin/install-service` by adding a "packaged" mode.** It would grow a second shape (service account,
  system paths, markers) next to its checkout shape and the TKT-176 guards, in bash, and the Windows MSI could
  not reuse any of it. `lesto service` in Python serves all three installer generations.
- **Keeping `config.env` next to the database** (no `LESTO_CONFIG_FILE`). It keeps the server's code untouched,
  but puts the readable config inside the 0750 data dir, and the owner decided `/etc/lesto` on Linux. Offered
  for macOS as question Q2.
- **A separate `secrets.env`** for the password. The existing `LESTO_DB_PASSWORD_FILE` already is that file,
  with its redaction and canary tests; a new key would be a second mechanism for the same secret.
- **Runtime port fallback at every start.** Rejected in §6: a moving port breaks every client. The owner's
  "records the port" is met by `config.env` and the wrapper; question Q3 if the owner meant the runtime kind.
- **Native systemd containers in Docker** for the Linux tests (`--privileged`, cgroup mounts). Fragile under
  Rosetta and not a real boot; Lima VMs cost little more and test what users run.
- **Installer tests on the CI Mac's own launchd with a guarded root.** A test root override is exactly what
  TKT-176 warned about, and a mistake would touch the live board's domain. A VM, or the clean Mac of TKT-191.
- **`Restart=on-failure`** (TKT-198's text). `always` plus `RestartPreventExitStatus=2` is what the checkout unit
  and launchd's `KeepAlive` do, is tested, and differs only for a voluntary exit 0, which the server never does.
- **journald for the logs.** A second log mechanism on one platform; the server's own rotation is tested on both.

## Consequences

- **Four artifacts per release, with a runtime we own.** Patch releases are cheaper than they sound (a lock
  edit and a build), but they are now part of the security cadence (§2): someone has to watch CPython, PBS and
  psycopg advisories. Tomas owns that watch.
- **The installer has honest coverage, not full coverage, on the CI Mac.** arm64 Linux and arm64 macOS are tested
  end to end in VMs; x86_64 Linux in one emulated VM; x86_64 macOS only by a smoke test. The manifest says which
  is which until the owner adds hardware (Q4, Q5).
- **Three new pieces of product code**, small and stdlib-only: `lesto setup` (TKT-196), `lesto service` and
  `lesto snapshot`, plus `LESTO_CONFIG_FILE` and the password-file permission refusal. They are listed below for
  the follow-up tickets.
- **Two service generations on one machine are refused**, so the owner's own laptop (the live checkout) can't
  get a packaged install, which is right: the live board moves to a packaged install only by a deliberate,
  separate migration (data copied, checkout service removed first), not by `install.sh`.
- **The checkout and pip installs are unchanged**: `bin/install-service`, `bin/restart`, `bin/restore`,
  `LESTO_DATA_DIR`, the platform data dirs. Only the one `com.lesto.server` line in `bin/restore` goes.
- **ADR-0008's deferred rename** of the checkout service must pick non-colliding names (§4).
- `docs/architecture.md` §9 gains the packaged shape once TKT-198/199 land; `docs/operating.md` and
  `docs/reference.md` get the paths table (TKT-205); `INSTALL.md` is TKT-206.

## Required code changes (follow-up tickets, for the project manager)

| # | Change | Where | Ticket |
|---|---|---|---|
| 1 | `LESTO_CONFIG_FILE` (environment only; default `<data dir>/config.env`), honoured by the server, `lesto db`, `lesto restore`, `lesto token --local`, and by `config_env_warning` | `server.py`, `lesto/storage/dbconfig.py` | TKT-196 (or TKT-194) |
| 2 | Refuse to start (exit 2, before the bind) when `LESTO_DB_PASSWORD_FILE` is group/world-readable or not owned by the running user; the atomic permission-safe writer | `dbconfig.py`, new `lesto/secrets.py` | TKT-194 |
| 3 | `lesto setup`: the wizard, interactive and unattended, the contract of §5 | new `lesto/setup.py`, `lesto/cli.py` | TKT-196 |
| 4 | `lesto service install\|uninstall\|start\|stop\|restart\|status\|print`: systemd and launchd backends, the marker guard, the files of §4 | new `lesto/service.py`, `lesto/cli.py`, `tests/test_service_cmd.py` (stubbed `systemctl`/`launchctl`, like `tests/test_service.py`) | TKT-209 (before TKT-198/199, which call it) |
| 5 | `lesto snapshot [--reason NAME]`: an offline snapshot through the SQLite backup API, refused while `lesto.lock` is held; `preupgrade-*` capped at 3 like `premigrate-*` | `lesto/storage/durability.py`, `lesto/storage/restore.py` or a sibling, retention | TKT-210 (small; before TKT-198) |
| 6 | `bin/restore`: drop `com.lesto.server` from the labels a checkout stops | `bin/restore` | TKT-209 |
| 7 | `packaging/install.sh` (including the first-admin-token step of §6 step 10), `packaging/uninstall.sh`, `packaging/lesto` (the wrapper), `packaging/python.lock`, `bin/build-release` (the two-step pip install and the licence-text check of §2), `.gitignore`, `tests/test_installer.py` (`--dry-run` plans, arch/OS/version refusals, with stubs) | new | TKT-195, TKT-198, TKT-199, TKT-201, TKT-202 |
| 8 | `docs/install-guide.md` → `INSTALL.md` in the zip; `MIN_OS`, the tested table, the Gatekeeper steps of §9 | docs | TKT-206 |
| 9 | Jenkins stages `jenkins/installer-linux`, `jenkins/installer-macos`; Lima VM images pinned by checksum; Tart (or the clean Mac); the path filter | `Jenkinsfile.build`, the CI host's ops repo | TKT-204 |

No schema, index or query change is needed by this ADR. If one appears during TKT-193, it goes through
database-admin and an architect comment, as ADR-0010 §10 requires.

## Questions for the owner (recommendations are the decisions above until answered)

1. **Program directory on macOS: `/opt/lesto`** (recommended, one path on both OSes) or `/Library/Lesto`?
2. **Config on macOS: `/etc/lesto/config.env`** (recommended, readable config outside the 0750 data dir, one
   path on both OSes) or next to the database in `/Library/Application Support/Lesto`?
3. **Port fallback: at setup time, then fixed** (recommended; `config.env` records it) or at every start (the
   port may change between boots; the server would write `instance.json`)?
4. **Hardware for the x86_64 targets:** is an x86_64 Linux machine or VM host and/or an Intel Mac available for
   end-to-end runs? If not, v1.0.0 ships `linux-x86_64` tested in one emulated VM and `macos-x86_64` with a smoke
   test only, marked so in the manifest and the release notes.
5. **macOS test environment:** a macOS VM (Tart) on the CI Mac under the `ci` user, about 40 GB of disk and the
   existing CPU/memory caps (recommended, no new hardware), or the clean Mac from TKT-191 as a Jenkins agent?
6. **GPG signature of `SHA256SUMS`:** skip for v1.0.0 (recommended: nothing is published, and a key would need
   a home and a rotation story) or sign with a key you provide?
7. **Supported macOS versions:** refuse below the previous major release (recommended: "latest releases only"
   means the current and the previous major, so 1.0.0 refuses below macOS 26 and warns when not on 27), or a
   lower floor?
8. **Confirmation** that installer tests may use the CI host's PostgreSQL 15/18 with throwaway databases
   (TKT-191 item 4), and that the live checkout's machine never gets a packaged install (the guard of §6 step 2
   makes it impossible by accident).

## Amendment 2026-12-28 (TKT-310): the layout is a contract, /opt/lesto is one way to meet it

Design by software-architect in the ticket; the owner's direction of 2026-12-28 is that anyone installs Lesto from
pip and serves it on their own domain.

Section 3's paths are a contract between the installer, `lesto service`, `lesto setup` and `first_admin`: account
`lesto`, `/etc/lesto`, `/var/lib/lesto`, `/var/log/lesto`, `lesto.service`, and a program tree that root owns. The
zip installer meets it with `/opt/lesto` and a bundled Python. A second route meets it with a virtual environment
created and filled by root (`/opt/lesto-venv` documented), installed by pip. `lesto service`, `lesto setup` and
`lesto setup --first-admin` accept either route and refuse any other, after a check that no part of the program a
root process runs, or a parent directory of it, is owned by another user or writable by a group or others (docs:
TKT-310 design, lesto/layout.py). The venv's unit differs from the zip's in its first-line path, no Documentation
line and `ExecStart=<prefix>/bin/python3 -I -m lesto serve`. The marker of ADR section 4 becomes
`lesto packaged install: <prefix>`; a unit of one route is never rewritten by the other. `lesto service install`
and `lesto setup` create the account and directories when missing, with install.sh's modes. pipx, `pip --user`,
uvx and the system Python are refused because root and the service would run code a non-root user can change.
Rollback tree, pre-upgrade snapshot and the automatic health-wait of install.sh are the zip route's only; the pip
route has `pip install lesto==X`, `lesto snapshot` and `lesto restore`.

What the implementation adds to that text, each a narrowing of the same rule:

- The check walks every path one component at a time and tests each directory and each symbolic link it passes, not
  only the resolved path and its parents: a link in a user's directory that points at a root-owned Python is
  refused, because its owner can point it elsewhere.
- A link inside the venv that leads outside it is tested the same way; the package must be loaded from inside the
  venv (an editable install is refused); and the venv's path must be one a unit's `ExecStart` carries without
  quoting.
- The switch of the data commands to the service account (`db`, `restore`, `snapshot`, `user`, `token --local`; in
  shell for the zip, in `lesto/layout.py` for a venv) happens only on a machine that has the service account and
  its data directory. A root-owned venv without them, such as a container that runs `lesto serve` as root, is not a
  server install and keeps its behaviour.
- Linux only. On macOS a venv is not a service (`lesto service install` refuses); the launchd route stays the zip's.
- `install.sh` and `uninstall.sh` read the unit's prefix, not just the marker words (TKT-333). The zip's scripts
  accept `lesto.service` only when its whole first line is `# lesto packaged install: /opt/lesto` (then the end of
  the line or a space); a marker with any other path is another route's unit, and `/usr/local/bin/lesto` as a link
  to anything but `/opt/lesto/bin/lesto` (the link's text, not what it resolves to) is another install's command.
  `install.sh` refuses both in its guards (exit 2, also with `--dry-run`): before the plan, the lock, the stop, the
  snapshot, the tree and the wizard, so the other route's running service is never stopped. `uninstall.sh` refuses
  on such a unit, `--purge` included, and `--purge` also refuses while `/usr/local/bin/lesto` is a file or a link
  out of `/opt/lesto` (the last trace of a venv install whose data `lesto service uninstall` kept). A unit that is
  a symbolic link is foreign whatever its target holds: the target may be a file someone other than root writes. Only the unit directory and `/usr/local/bin` are read, both root's: nothing
  the service account owns decides, and since everything but the exact zip line refuses, a forged line can only
  cause a refusal. A path from the unit or the link is printed only when it is made of the `SAFE_PREFIX` characters.
- (TKT-334, architect's rulings on the ticket, after the run on real Linux.) Check 5 also reads modes: the walk
  that tests owners and write bits lists every regular file the service account cannot read and every directory
  it cannot list and enter (`__pycache__` excepted), and `lesto setup` and `lesto service install`
  refuse with `sudo chmod -R go+rX <venv>`. It is read only after the owner test passed, so the modes are root's
  own; links are not followed. ACLs are not read here either: a file whose mode lets the account read but whose
  ACL denies it passes, and the reverse is refused. Only the commands that make or reconfigure the service ask
  this (`lesto setup`, `lesto service install`): the data commands' switch (`sudo lesto restore|snapshot|db|user`,
  `token --local`), `service start|restart|stop|uninstall` and the first-admin step do not, so a restore during an
  incident is never stopped by a stray unreadable file; the import test as the service account runs for all. A later `pip install` under root's umask 077 is the case: the import test of check
  5 does not load an optional package (psycopg), and the server then blamed the driver's version; its log line now
  carries the `PermissionError`.
- (TKT-334.) `lesto service install` from a venv no longer says "enabled and started" unseen: `systemctl is-active`
  twice, 2 s apart; not active is "enabled; started, but NOT running" and exit 1. No health request, no retry, no
  rollback: those stay install.sh's. The zip's `lesto service install` is unchanged, because install.sh needs its
  exit 0 to reach the health wait and the rollback; so is macOS. `lesto service uninstall` (systemd) prints a
  second line naming what it kept: the data, settings and log directories, the account and the program (its
  path is printed only when it has the characters a unit's `ExecStart` carries). A successful venv install adds
  one line: it answered systemd, not the board yet; `lesto service status` or the health URL is the proof, and a
  port already in use shows up after up to 60 s.

- `prepare` puts the owner and mode of the three directories right but never of what is in them: it looks one
  level into `/var/lib/lesto` and `/var/log/lesto` and refuses, with the `chown -R` command, when an entry is not
  the service account's (a root-run command with `LESTO_DATA_DIR` set leaves a root-owned `lesto.db`: TKT-214).
- The switch leaves root's directory (`chdir /`), closes every file above 2, drops every `LESTO_*`, `BATON_*` and
  `TICKETING_*` variable before it adds the three paths, and after `setuid` proves that `setuid(0)` fails.
- As root, `stop` and `uninstall` are refused from an install that fails the check (TKT-271 allowed them); the
  refusal of `stop` gives the command that stops the service, that of `uninstall` the commands that remove the unit.

Known limits, accepted (architect's review, 2026-12-28):

- `install.sh` decides whether to make the first admin token from `/etc/lesto/config.env` alone (TKT-336). A
  `LESTO_AUTH` or `LESTO_REQUIRE_TOKEN` given to the service another way (a systemd drop-in with `Environment=`)
  wins in the server and is not seen by the installer; the unit has no drop-ins by design.
- The check runs in the interpreter it examines. Whatever the invoker puts first runs as root before its first
  line: a `sitecustomize` on `PYTHONPATH` with `sudo -E`, a user-owned `/usr/local/bin/lesto` link, a root shell
  started from a user-owned venv. It stops an operator from making an unsafe install permanent; it cannot contain
  a `lesto` that a hostile user wrote and root was talked into starting. `lesto setup` and `lesto service install`
  warn when `/usr/local/bin/lesto` does not lead to this venv.
- `sudo python3 -m lesto ...` from a directory another user can write imports that directory's `lesto/` as root
  (TKT-334, seen on Debian 12 and Ubuntu 24.04: with `-m`, `sys.path[0]` is the current directory, so the planted
  `lesto/__init__.py` runs before `layout.check_code`, which lives in the package it would have to protect). The
  same class as `PYTHONPATH`, and the same answer: no code defence is possible, the entry point is the defence.
  The documented command is `sudo lesto` (the `/usr/local/bin` link to `<venv>/bin/lesto`, whose `sys.path[0]` is
  the root-owned `bin` directory), and the unit runs `python3 -I -m lesto`. Never run `sudo python3 -m lesto` (or
  any `sudo python`) from a directory others can write; the guides and the link warning say so.
- ACLs and extended attributes are not read.
- The contents of the base Python's standard library are not walked, only its directories: the OS owns them, and a
  pyenv or uv base owned by root but with writable files passes.
- On Debian `/usr/local` is `root:staff` 2775, so a base Python or a venv there is refused. That is correct.
- A root-run client command (`sudo lesto ls`) is not checked.
- The installed client reads `LESTO_PORT` from `/etc/lesto/config.env` when no `LESTO_URL` is set, so a pipx user
  on a server machine is pointed at the service's port, not 7777; `LESTO_URL` restores it.
- Nothing of this route had run as root, on Linux, with a real account, systemd or pip when this was written. The
  pip route was not to be called supported before TKT-298's list passed on Debian 12 and Ubuntu 24.04. **Update
  2026-12-29:** it passed there (arm64, local virtual machines, real systemd, PostgreSQL 15 and 16); x86_64, SELinux
  enforcing and a real server were not run, and SECURITY.md says so.

## Amendment 2026-12-29 (TKT-335): the wizard closes a service install by default

§5 gains one question and one managed key. After the public web address the wizard asks for the access
(`accounts`, the default, or `local-only`; unattended `LESTO_SETUP_ACCESS`), and `LESTO_AUTH` joins the keys it
manages in `/etc/lesto/config.env`: it writes `LESTO_AUTH=accounts` unless the answer is `local-only`, which writes
no such line. The question is not asked, and `local-only` is exit 2, with network `all` or a public web address.
A `config.env` that exists keeps its access when no answer is given. The exit codes, the files, their modes and
owners, and "the wizard never starts the server, never opens the database, never makes a token or a user" are
unchanged: its last lines name `sudo lesto setup --first-admin` and, because agents on the machine now need a
token from the first start, `sudo lesto token create admin --scope admin --local`. `install.sh` is unchanged: it
passes `LESTO_SETUP_ACCESS` through like every other answer, and still makes the first admin token by itself
only for network `all`. The decision and its reasons are in
[ADR-0017](0017-user-accounts-sessions-and-roles.md), amendment of 2026-12-29 (TKT-335).

## Amendment 2026-12-29 (TKT-340): a service without its settings file, and what `service install` says

§4: the unit and the plist are unchanged, and their `LESTO_CONFIG_FILE=/etc/lesto/config.env` line gains a
meaning: a server started with it while the file does not exist requires accounts
([ADR-0017](0017-user-accounts-sessions-and-roles.md), amendment of 2026-12-29, TKT-340). So the order "wizard,
then service" of §6 is no longer what keeps a venv install closed; the zip's `install.sh` always ran the wizard
first and exits before any service is installed when the wizard fails, and is unchanged.

`lesto service install` from a venv (§4 as amended 2026-12-28) never refuses for the lack of a settings file and
never writes one. After "enabled and started" and the line about what its look proves, it prints one of two
blocks, or nothing, and exits 0:

- no `/etc/lesto/config.env`: "No /etc/lesto/config.env: Lesto requires accounts and shows only its login page, on
  port 7777", then the commands: `sudo lesto service stop`, `sudo lesto setup`, `sudo lesto service start` (§5:
  the wizard refuses beside a running server, and this service was just started), `sudo lesto setup
  --first-admin` and `sudo lesto token create admin --scope admin --local` (7777 is the server's own default: the
  port the wizard would choose is in the file that is not there);
- a file that leaves the board open, read with the reader that matches the server (`lesto/configaccess.py`;
  a bind that is not loopback requires accounts too): a `WARNING` that the board is open without a login to
  everything that reaches its port while it has no user, and the steps to close it. A warning only: an upgrade
  stays as open as it was, and the choice is the operator's;
- a file that requires accounts, or one that cannot be read: nothing.

The zip's `install` (run by `install.sh`) and the macOS one print neither, and `start` and `restart` print nothing
new: the server's own log line covers the missing file. `lesto service status` adds the line
``access: no settings file at /etc/lesto/config.env: accounts are required until `sudo lesto setup` has written one``
for an installed service of either route whose file is missing, and without the file its `port:` and `board:`
lines give the server's default 7777 (review of 7d9866f, software-architect: they said 7654, the wizard's
default, which contradicted the line below them).
