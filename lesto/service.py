"""`lesto service`: the system service of a packaged install (ADR-0013 §4, TKT-209).

  lesto service print       write the unit (Linux) or plist (macOS) that install would write; changes nothing
  lesto service install     write it, reload, enable and start the service            (root)
  lesto service uninstall   stop, disable and remove it                              (root)
  lesto service start|stop|restart                                                    (root)
  lesto service status      running or not, the port from the config file, the log path, the version

Backends: systemd (`/etc/systemd/system/lesto.service`, `systemctl`) on Linux and launchd
(`/Library/LaunchDaemons/com.lesto.server.plist`, `launchctl`) on macOS; the Windows backend is v1.1.0 (TKT-197).
The service file carries only the three path variables of ADR-0013 §3; every setting (port, host, database,
mirror) lives in /etc/lesto/config.env, so the file is rewritten identically by every install.

The marker guard: `install` and `uninstall` touch only a file that carries our marker (the unit's first line
`# lesto packaged install: /opt/lesto ...`, the plist's `<!-- lesto packaged install: /opt/lesto ... -->`). One
without it, whoever wrote it, is refused with exit 2 and named, never replaced or removed (TKT-176's lesson).
`bin/install-service` and a checkout's `com.lesto.checkout` / `lesto-checkout.service` (older: `com.baton.server` /
`baton.service`) are a different thing and stay untouched: a checkout service and a packaged install never share a machine (ADR-0013 §6 step 2).

The layout guard (TKT-271): the unit runs `/opt/lesto/bin/lesto serve` as the service account, and only
install.sh from the release zip makes those two. The `lesto` of a pipx, uvx or pip install (or a checkout's
`python3 -m lesto`) has neither, so there `install`, `start` and `restart` are refused with exit 2 before
anything is written or run, with a pointer to `bin/setup`, then `bin/install-service` in a clone (without
`bin/setup` the clone's service has no .venv and fails): the unit would crash-loop.
`print` and `status` still answer (status adds a line saying so), and `stop` and `uninstall` still work, so a
unit left behind by an older version can be removed.

Exit codes: 0 ok, 1 an error while acting (a tool failed, the file could not be written), 2 refused (not root,
a foreign service file, an unsupported OS, no systemd, not the installer's layout); nothing is changed on 2.

Stdlib only (the package's clients stay stdlib-only, ADR-0010 §7). Nothing here reads an override from the
environment: the service directory and the tools are fixed, and a test injects its own paths and stub tools
through `main(argv, backend=...)` only (ADR-0013 §6: no test root in an operator's shell).
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent
# One version for all of Lesto (TKT-67): lesto/VERSION in the wheel, <checkout>/VERSION in a checkout.
VERSION = next(p for p in (PKG / "VERSION", PKG.parent / "VERSION") if p.is_file()).read_text().strip()

ROOT = "/opt/lesto"                     # the program tree of a packaged install (ADR-0013 §3), both OSes
CONFIG_FILE = "/etc/lesto/config.env"   # settings, written by `lesto setup`; the only file status reads
MARKER = f"lesto packaged install: {ROOT}"
DEFAULT_PORT = 7654                     # the packaged default (TKT-191); checkouts keep 7777
ENV_PREFIXES = ("LESTO_", "BATON_", "TICKETING_")  # config.env keys, newest prefix first, as the server reads them

COMMANDS = ("print", "install", "uninstall", "start", "stop", "restart", "status")
ROOT_ONLY = ("install", "uninstall", "start", "stop", "restart")
NEEDS_LAYOUT = ("install", "start", "restart")   # they start the unit; stop and uninstall only take it away
# Where a pipx, uvx or pip user is sent for a service. bin/setup first: bin/install-service without the clone's
# .venv installs a service that cannot start (QA on TKT-271). The clone has its own data/, empty at first.
CLONE_HINT = ("clone the repository and run bin/setup, then bin/install-service in the clone (it keeps its own "
              "data/, empty at first; docs/operating.md says how to bring your tickets over)")
USAGE = ("usage: lesto service print|install|uninstall|start|stop|restart|status   (root, except print and status; "
         "for an install made by install.sh from the release zip)")


class Refused(Exception):
    """Exit 2: nothing was changed."""


class Failed(Exception):
    """Exit 1: a tool or a write failed while acting."""


# --- the files, exactly as ADR-0013 §4 writes them

def unit_text(version=VERSION):
    return f"""# {MARKER} (written by lesto service {version}). Settings: {CONFIG_FILE}
[Unit]
Description=Lesto ticket tracker
Documentation=file://{ROOT}/docs/operating.md
After=network.target

[Service]
Type=simple
User=lesto
Group=lesto
UMask=0077
Environment=LESTO_DATA_DIR=/var/lib/lesto
Environment=LESTO_CONFIG_FILE={CONFIG_FILE}
Environment=LESTO_LOG_FILE=/var/log/lesto/server.log
Environment=PYTHONUNBUFFERED=1
ExecStart={ROOT}/bin/lesto serve
Restart=always
RestartSec=5
RestartPreventExitStatus=2
TimeoutStopSec=30
StandardOutput=append:/var/log/lesto/server.log
StandardError=append:/var/log/lesto/server.log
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
"""


def plist_text(version=VERSION):
    # Umask is decimal in a plist: 63 is 077. A leading comment without an XML declaration is what ADR-0013
    # specifies; launchd (CoreFoundation) and `plutil -lint` accept it.
    return f"""<!-- {MARKER} (written by lesto service {version}). Settings: {CONFIG_FILE} -->
<plist version="1.0"><dict>
  <key>Label</key><string>com.lesto.server</string>
  <key>ProgramArguments</key><array><string>{ROOT}/bin/lesto</string><string>serve</string></array>
  <key>UserName</key><string>_lesto</string>
  <key>GroupName</key><string>_lesto</string>
  <key>Umask</key><integer>63</integer>
  <key>EnvironmentVariables</key><dict>
    <key>LESTO_DATA_DIR</key><string>/Library/Application Support/Lesto</string>
    <key>LESTO_CONFIG_FILE</key><string>{CONFIG_FILE}</string>
    <key>LESTO_LOG_FILE</key><string>/Library/Logs/Lesto/server.log</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>/Library/Logs/Lesto/server.log</string>
  <key>StandardErrorPath</key><string>/Library/Logs/Lesto/server.log</string>
</dict></plist>
"""


# --- the backends

class Backend:
    """What `lesto service` needs from a service manager. Subclasses fill in the tool calls; this class holds
    the file handling and the marker guard, which are the same on both OSes."""

    name = ""            # the service's name for people: lesto.service / com.lesto.server
    tool_name = ""       # systemctl / launchctl
    log_file = ""
    marker_prefix = ""   # how the marker starts in this file type
    user = ""            # the account the service file names: lesto / _lesto

    def __init__(self, service_dir=None, tool=None, config_file=None, program=None, has_account=None):
        # The defaults are the real system paths. Only tests pass arguments (a temp dir and stub tools).
        self.service_dir = Path(service_dir) if service_dir else Path(self.default_dir)
        self.tool = tool or shutil.which(self.tool_name)
        self.config_file = Path(config_file) if config_file else Path(CONFIG_FILE)
        self.program = Path(program) if program else Path(ROOT) / "bin" / "lesto"   # what the service file runs
        self.has_account = has_account or (lambda: account_exists(self.user))

    def layout_problem(self):
        """Why the service file could not run on this machine, or None when it can: it runs `program` as `user`,
        and only install.sh from the release zip makes them (TKT-271: a pipx install has neither)."""
        if not (self.program.is_file() and os.access(self.program, os.X_OK)):
            return f"there is no {self.program}"
        if not self.has_account():
            return f"there is no '{self.user}' account"
        return None

    def check_layout(self, command):
        problem = self.layout_problem()
        if problem:
            raise Refused(f"refusing: lesto service {command} works only on an install made by install.sh from "
                          f"the release zip, and {problem}; nothing was changed. This lesto runs from {PKG}. "
                          f"For a service with a pipx, uvx or pip install, {CLONE_HINT}.")

    @property
    def path(self):
        return self.service_dir / self.file_name

    def render(self):
        raise NotImplementedError

    def has_marker(self, text):
        return text.startswith(self.marker_prefix + MARKER)

    def check_marker(self):
        """The guard: the file is ours, or absent. A foreign file is refused (exit 2) and named."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return False
        except OSError as e:
            raise Refused(f"refusing: cannot read {self.path}: {e}")
        if not self.has_marker(text):
            raise Refused(f"refusing: {self.path} exists but was not written by lesto service (no "
                          f"'{MARKER}' marker); it is left as it is. Look at it, and remove it yourself if it "
                          "should go (a checkout's service is removed with bin/install-service --uninstall from "
                          "its checkout).")
        return True

    def write(self, text):
        """Atomic, 0644, in the service directory; the tmp file never outlives a failure."""
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.service_dir.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", opener=lambda p, f: os.open(p, f, 0o644)) as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            raise Failed(f"cannot write {self.path}: {e}")

    def run(self, *args, check=True):
        """Run the service manager's tool; a failure of a required call is exit 1 with its message."""
        if not self.tool:
            raise Refused(f"refusing: {self.tool_name} not found; lesto service needs {self.manager}")
        try:
            r = subprocess.run([self.tool, *args], capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Failed(f"{self.tool_name} {' '.join(args)}: {e}")
        if check and r.returncode != 0:
            detail = (r.stderr or r.stdout).strip()
            raise Failed(f"{self.tool_name} {' '.join(args)} failed (exit {r.returncode})"
                         + (f": {detail}" if detail else ""))
        return r

    def check_tool(self):
        if not self.tool:
            raise Refused(f"refusing: {self.tool_name} not found; lesto service needs {self.manager}")

    # The verbs a subclass implements. install() and uninstall() are shared below.
    def reload(self): ...
    def enable(self): ...
    def disable(self): ...
    def start(self): ...
    def stop(self): ...
    def restart(self): ...
    def running(self): ...

    def install(self):
        self.check_tool()
        existed = self.check_marker()
        text = self.render()
        if existed and self.path.read_text() == text:
            print(f"{self.path}: unchanged")
            changed = False
        else:
            self.write(text)
            print(f"{'replaced' if existed else 'wrote'} {self.path}")
            changed = True
        self.reload()
        self.enable()
        if changed and existed:
            self.restart()      # picks up the new file
        else:
            self.start()
        print(f"{self.name}: enabled and started")

    def uninstall(self):
        self.check_tool()
        if not self.check_marker():
            print(f"{self.path}: not installed, nothing to do")
            return
        self.stop()
        self.disable()
        try:
            self.path.unlink()
        except OSError as e:
            raise Failed(f"cannot remove {self.path}: {e}")
        self.reload()
        print(f"removed {self.path}; {self.name} stopped and disabled")


class Systemd(Backend):
    name = "lesto.service"
    file_name = "lesto.service"
    default_dir = "/etc/systemd/system"
    tool_name = "systemctl"
    manager = "systemd"
    log_file = "/var/log/lesto/server.log"
    marker_prefix = "# "
    user = "lesto"

    def render(self):
        return unit_text()

    def reload(self):
        self.run("daemon-reload")

    def enable(self):
        self.run("enable", self.name)

    def disable(self):
        self.run("disable", self.name)

    def start(self):
        self.run("start", self.name)

    def stop(self):
        self.run("stop", self.name)

    def restart(self):
        self.run("restart", self.name)

    def running(self):
        # `is-active` exits 0 for active, 3 for inactive/failed, 4 for an unknown unit.
        return self.run("is-active", "--quiet", self.name, check=False).returncode == 0


class Launchd(Backend):
    name = "com.lesto.server"
    file_name = "com.lesto.server.plist"
    default_dir = "/Library/LaunchDaemons"
    tool_name = "launchctl"
    manager = "launchd"
    log_file = "/Library/Logs/Lesto/server.log"
    marker_prefix = "<!-- "
    user = "_lesto"
    domain = "system"

    def render(self):
        return plist_text()

    @property
    def target(self):
        return f"{self.domain}/{self.name}"

    def loaded(self):
        return self.run("print", self.target, check=False).returncode == 0

    def reload(self):
        pass    # launchd reads the file at bootstrap; start/restart (re)bootstrap it

    def enable(self):
        self.run("enable", self.target)

    def disable(self):
        self.run("disable", self.target)

    def start(self):
        # bootstrap loads the plist and, with RunAtLoad, starts it; a loaded one is just (re)started if needed
        if self.loaded():
            self.run("kickstart", self.target)
        else:
            self.run("bootstrap", self.domain, str(self.path))

    def stop(self):
        # bootout, not `launchctl stop`: KeepAlive would start it again at once (as bin/restore does)
        if self.loaded():
            self.run("bootout", self.target)

    def restart(self):
        if self.loaded():
            self.run("bootout", self.target)
        self.run("bootstrap", self.domain, str(self.path))

    def running(self):
        r = self.run("print", self.target, check=False)
        return r.returncode == 0 and "state = running" in r.stdout


def account_exists(name):
    """Whether the OS knows the account (the passwd database: /etc/passwd, Directory Services on macOS)."""
    try:
        import pwd      # POSIX only; the OSes with a backend have it
        pwd.getpwnam(name)
    except (ImportError, KeyError):
        return False
    return True


def backend_for(platform=None):
    """The backend of this OS, or a Refused for one without a backend (Windows is v1.1.0, TKT-197)."""
    platform = platform or sys.platform
    if platform.startswith("linux"):
        return Systemd()
    if platform == "darwin":
        return Launchd()
    raise Refused(f"refusing: lesto service has no backend for {platform!r} (Linux with systemd and macOS only; "
                  "Windows is planned for v1.1.0)")


# --- status

def read_setting(config_file, suffix, default=None):
    """<prefix><suffix> from a KEY=VALUE config.env (the server's rules: three prefixes, newest wins, quotes
    stripped), or `default` when the file or the key is missing."""
    found = {}
    try:
        lines = Path(config_file).read_text().splitlines()
    except OSError:
        return default
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key.endswith(suffix) and key[:-len(suffix)] in ENV_PREFIXES:
            found[key[:-len(suffix)]] = value.strip().strip("'\"")
    for prefix in ENV_PREFIXES:
        if prefix in found:
            return found[prefix]
    return default


def status_lines(backend):
    """What `status` prints (any user): the version, the service and its state, the port, the board, the log."""
    port = read_setting(backend.config_file, "PORT", str(DEFAULT_PORT))
    host = read_setting(backend.config_file, "HOST", "127.0.0.1")
    installed = backend.path.is_file()
    if not installed:
        state = "not installed"
    elif not backend.has_marker(backend.path.read_text()):
        state = "installed, but not by lesto service (no marker; install and uninstall will refuse it)"
    else:
        state = "running" if backend.running() else "installed, not running"
    where = "default" if read_setting(backend.config_file, "PORT") is None else f"from {backend.config_file}"
    lines = [f"lesto {VERSION}",
             f"service: {backend.name} ({backend.path}): {state}",
             f"port: {port} ({where})",
             f"board: http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/",
             f"log: {backend.log_file}",
             f"settings: {backend.config_file}"]
    problem = backend.layout_problem()
    if problem:     # a pipx, uvx or pip install: the lines above describe a service this lesto cannot run
        lines.append(f"note: this lesto ({PKG}) is not an install made by install.sh from the release zip "
                     f"({problem}), so the lines above are not about it: lesto service cannot install or start a "
                     "service here"
                     + (" (sudo lesto service uninstall removes the one found)" if installed else "")
                     + f". For a service, {CLONE_HINT}.")
    return lines


# --- the command

def is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


DONE = {"start": "started", "stop": "stopped", "restart": "restarted"}


def main(argv=None, *, backend=None, root=None):
    """`lesto service <command>`. `backend` and `root` exist for the tests only: a backend on a temp directory
    with stub tools, and a pretend uid. The CLI passes neither. Messages go to stdout, refusals and errors to
    stderr; the return value is the exit code."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    if len(argv) != 1 or argv[0] not in COMMANDS:
        print(USAGE, file=sys.stderr)
        return 2
    command = argv[0]
    try:
        b = None
        if command in NEEDS_LAYOUT:     # before the root check: a pipx user is not sent to sudo for nothing
            b = backend or backend_for()
            b.check_layout(command)
        if command in ROOT_ONLY and not (is_root() if root is None else root):
            raise Refused(f"refusing: lesto service {command} must run as root (sudo lesto service {command})")
        b = b or backend or backend_for()
        if command == "print":
            sys.stdout.write(b.render())
            sys.stdout.flush()
        elif command == "status":
            b.check_tool()
            for line in status_lines(b):
                print(line)
        elif command in ("install", "uninstall"):
            getattr(b, command)()
        else:
            b.check_tool()
            if not b.path.is_file():
                if command == "start":
                    raise Refused(f"refusing: {b.path} is not installed (sudo lesto service install)")
                print(f"{b.name}: not installed, nothing to do")
                return 0
            getattr(b, command)()
            print(f"{b.name}: {DONE[command]}")
    except Refused as e:
        print(e, file=sys.stderr)
        return 2
    except Failed as e:
        print(f"lesto service {command}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
