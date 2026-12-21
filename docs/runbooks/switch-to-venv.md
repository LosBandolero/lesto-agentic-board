# Runbook: move a running install onto the pinned `.venv`

**Who:** whoever runs the install. The same steps work for a launchd service on macOS (a LaunchAgent or a
system LaunchDaemon) and a systemd user unit on Linux. Never run this against an instance you are not responsible for.

**When:** before you update a running install to a commit that needs packages the system `python3` does not have
(`requirements/server-imports.txt` lists the modules the server imports). `bin/setup` first, then `bin/restart`.

**Takes:** about 5 minutes, with one restart (a few seconds of downtime). Needs the network once, for `bin/setup`.

## Why the order matters

`bin/start` (which launchd and systemd run) picks `.venv/bin/python` when it runs, and otherwise `python3`.
Before starting the server it reads `requirements/server-imports.txt`:

| `server-imports.txt` | `.venv` | What `bin/start` does |
|---|---|---|
| empty | any state | starts the server. With no venv or a broken one it uses `python3` and logs a warning |
| lists modules | complete | starts the server on `.venv/bin/python` |
| lists modules | missing, broken, wrong Python minor version, or a module missing | logs one `lesto: cannot start: ... run bin/setup ...` line to `data/logs/server.log`, waits 60 s, exits 2. The port is never bound, so the board is **down** |

So the rule is **`bin/setup` before `bin/restart`**, and `bin/setup` before pulling any commit that changes
`requirements/`.

## 0. Preconditions (read-only)

```bash
cd /path/to/lesto               # the checkout the service runs
git status --short              # clean
python3 --version               # 3.10 or newer
ls bin/setup bin/runtime_env.py requirements/runtime.lock
```

Check that the service runs `bin/start`, so it picks up `.venv` **without being reinstalled**:

```bash
# macOS (LaunchAgent, or LaunchDaemon with /Library/LaunchDaemons/...):
plutil -p ~/Library/LaunchAgents/com.baton.server.plist | grep -A2 ProgramArguments   # new installs: com.lesto.checkout
# Linux:
grep ExecStart ~/.config/systemd/user/{lesto-checkout,baton}.service 2>/dev/null
```

Expected: `/path/to/lesto/bin/start`. If it shows anything else (e.g. `python3 server.py`), stop and reinstall the
launcher (`bin/install-service`, or `sudo bin/install-service --system` for a daemon). This is the one case
where re-running the installer is right. If the checkout is already at a commit whose `server-imports.txt` lists
modules, the installer refuses until `.venv` is complete: do step 2 (`bin/setup`) first, then reinstall the launcher,
which also restarts the server.

## 1. Backup check

```bash
curl -s http://127.0.0.1:7777/api/health | python3 -m json.tool
```

(Use your instance's port.) Expect `"ok": true`, `backups.last_snapshot` from the last few minutes (or
`unsaved_since` null) and `backups.warnings` empty. Do not continue while snapshots are failing: a restart is the
moment you want a fresh one.

```bash
ls -lt data/backups | head -3   # the newest snapshot
```

## 2. Build the venv

```bash
bin/setup
```

Expected output ends with `done: .../.venv (python 3.x.y, runtime, N locked requirement line(s))`. Running it a
second time prints `... is up to date ...: nothing to do`. Then check the venv without touching the server:

```bash
.venv/bin/python -I bin/runtime_env.py check     # exit 0
.venv/bin/python -c "import sqlalchemy, alembic; print(sqlalchemy.__version__, alembic.__version__)"
```

If `bin/setup` fails (no network, package index down, hash mismatch), **stop here**. The running server is not
affected. Fix the cause and run `bin/setup` again; it rebuilds or finishes the venv. Run it as the user that owns the
checkout, never with `sudo`, so `.venv` belongs to the user the service runs as.

## 3. Restart onto the venv

```bash
bin/restart                     # "restarted (pid A -> B)"
```

## 4. Health check

```bash
curl -s http://127.0.0.1:7777/api/health | python3 -m json.tool        # "ok": true, same "version"
ps -o command= -p "$(lsof -tiTCP:7777 -sTCP:LISTEN | head -1)"          # .../.venv/bin/python -u server.py
tail -n 20 data/logs/server.log                                         # a normal startup, no "cannot start"
```

Open the board, check that tickets load, and move a card and back. `bin/lesto board <KEY> | head` checks the CLI,
which stays on the system `python3`.

## Rollback

**While `server-imports.txt` is empty**, take the venv out of the way:

```bash
mv .venv .venv.disabled && bin/restart       # back on the system python3
```

**Once it lists modules** the server cannot run without the venv, so rolling back means repairing it:
`bin/setup && bin/restart`. If that is impossible (no network), check out the last commit before the dependency
arrived (`git log -- requirements/server-imports.txt`) and `bin/restart`. After a release that runs schema
migrations, read its upgrade notes first: downgrades are not supported.

## Afterwards: Python upgrades

The venv's interpreter belongs to one Python install. A Homebrew Python upgrade can break it: a minor-version
upgrade always does, and on macOS even a patch upgrade followed by `brew cleanup` can, because the venv's `python`
links to the old version's framework. `bin/start` notices this (the venv's python does not run, or reports a
different minor version than `.venv/pyvenv.cfg`):

- While the server needs no packages, `bin/start` logs a warning and runs on `python3`.
- Once it does, `bin/start` refuses with `run bin/setup`, retrying once a minute.

After every `brew upgrade` that touches Python on a machine running Lesto, run:

```bash
bin/setup && bin/restart
```

`bin/setup` detects the broken or mismatched venv, deletes it and rebuilds it (needs the network). To avoid
surprises, `brew pin python@3.x` the version the venv was built with (see `.venv/pyvenv.cfg`).

## Linux

The same steps. `bin/restart` runs `systemctl --user restart` on the checkout's unit. If `bin/start` refused (exit 2),
systemd leaves the unit stopped (`RestartPreventExitStatus=2`); after `bin/setup`, `bin/restart` starts it again.
