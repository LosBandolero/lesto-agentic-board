"""`lesto service`: the system service of a packaged install (ADR-0013 §4, TKT-209).

  lesto service print       write the unit (Linux) or plist (macOS) that install would write; changes nothing
  lesto service install     write it, reload, enable and start the service            (root)
                            a venv's (Linux): then look twice, 2 s apart, whether it is up; exit 1 if not
                            and say who gets in: no settings file (the server then requires accounts,
                            TKT-340), or a WARNING for one that leaves the board open; exit 0 either way
  lesto service uninstall   stop, disable and remove it; systemd: say what is kept   (root)
  lesto service start|stop|restart                                                    (root)
  lesto service status      running or not, the port from the config file, the log path, the version;
                            an installed service without its settings file: that accounts are required

Backends: systemd (`/etc/systemd/system/lesto.service`, `systemctl`) on Linux and launchd
(`/Library/LaunchDaemons/com.lesto.server.plist`, `launchctl`) on macOS; the Windows backend is v1.1.0 (TKT-197).
The service file carries only the three path variables of ADR-0013 §3; every setting (port, host, database,
mirror) lives in /etc/lesto/config.env, so the file is rewritten identically by every install.

The marker guard: `install` and `uninstall` touch only a file that carries our marker (the unit's first line
`# lesto packaged install: <prefix> ...`, the plist's `<!-- lesto packaged install: /opt/lesto ... -->`). One
without it, whoever wrote it, is refused with exit 2 and named, never replaced or removed (TKT-176's lesson).
The marker names the install the file belongs to: `install` never rewrites the unit of another install (the zip's
at /opt/lesto, a venv's at its own path) and says where to uninstall it; `uninstall` removes a marked file
whatever install it names.
`bin/install-service` and a checkout's `com.lesto.checkout` / `lesto-checkout.service` (older: `com.baton.server` /
`baton.service`) are a different thing and stay untouched: a checkout service and a packaged install never share a machine (ADR-0013 §6 step 2).

The layout guard (TKT-271, TKT-310; lesto/layout.py has the rule and the check). Two installs can be a service:
the zip's (/opt/lesto, made by install.sh; the unit runs `/opt/lesto/bin/lesto serve`) and, on Linux, a virtual
environment that root made and filled with pip (the unit runs `<venv>/bin/python3 -I -m lesto serve`; `install`
creates the account and the directories when they are missing). Anything else (pipx, `pip install --user`, uvx,
the system Python, a checkout) is refused with exit 2 before anything is written or run: root and the service would
run code another user can change. `install`, `start` and `restart` say so to any user, without a detour through
sudo; as root `stop` and `uninstall` are refused there too, with the two commands that remove the unit by hand.
`print` and `status` still answer (status adds a line saying why this lesto cannot be a service).

Exit codes: 0 ok, 1 an error while acting (a tool failed, the file could not be written), 2 refused (not root,
a foreign service file or another install's, an unsupported OS, no systemd, an install that cannot be a
service); nothing is changed on 2.

Stdlib only (the package's clients stay stdlib-only, ADR-0010 §7). Nothing here reads an override from the
environment: the service directory and the tools are fixed, and a test injects its own paths and stub tools
through `main(argv, backend=...)` only (ADR-0013 §6: no test root in an operator's shell).
"""
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from lesto import configaccess, configfile, layout
from lesto.layout import Failed, Refused   # exit 1 and exit 2, the same pair in both modules

PKG = Path(__file__).resolve().parent
# One version for all of Lesto (TKT-67): lesto/VERSION in the wheel, <checkout>/VERSION in a checkout.
VERSION = next(p for p in (PKG / "VERSION", PKG.parent / "VERSION") if p.is_file()).read_text().strip()

ROOT = "/opt/lesto"                     # the program tree of a packaged install (ADR-0013 §3), both OSes
CONFIG_FILE = "/etc/lesto/config.env"   # settings, written by `lesto setup`; the only file status reads
MARKER_BASE = "lesto packaged install: "     # then the install's prefix; install.sh greps for the same words
MARKER = MARKER_BASE + ROOT                  # the zip's
DEFAULT_PORT = 7654                     # the packaged default (TKT-191); checkouts keep 7777
NO_FILE_PORT = 7777                     # server.py's own default: where a service without a settings file listens
ENV_PREFIXES = ("LESTO_", "BATON_", "TICKETING_")  # config.env keys, newest prefix first, as the server reads them

COMMANDS = ("print", "install", "uninstall", "start", "stop", "restart", "status")
ROOT_ONLY = ("install", "uninstall", "start", "stop", "restart")
NEEDS_LAYOUT = ("install", "start", "restart")   # they start the unit; stop and uninstall only take it away
# TKT-340: what a service without its settings file does (server.py: CONFIG_MISSING), in the server's own words;
# `status` repeats the server's log line. And what `install` from a venv says after "enabled and started".
NO_SETTINGS = "no settings file at {config}: accounts are required until `sudo lesto setup` has written one"
NO_SETTINGS_BLOCK = (
    "No {config}: Lesto requires accounts and shows only its login page, on port {port}.\n"
    "To choose the port and database: `sudo lesto service stop`, `sudo lesto setup`, `sudo lesto service start`\n"
    "(the wizard does not run beside a running server). Then `sudo lesto setup --first-admin`;\n"
    "programs on this machine need `sudo lesto token create admin --scope admin --local`.")
OPEN_BLOCK = (
    "WARNING: {config} has no LESTO_AUTH=accounts line: while the board has no user it is open\n"
    "without a login to everything that reaches its port, a proxy included.\n"
    "To require accounts: set LESTO_AUTH=accounts in it (change a LESTO_AUTH line that is there: the first\n"
    "one counts), `sudo lesto service restart`, then `sudo lesto setup --first-admin`.")
SETTLE = 2    # seconds between the two looks at a unit that `install` has just started (TKT-334)
USAGE = ("usage: lesto service print|install|uninstall|start|stop|restart|status   (root, except print and status; "
         "for an install made by install.sh from the release zip, or a virtual environment made by root: "
         f"{layout.DOC_POINTER})")


# --- the files, exactly as ADR-0013 §4 writes them

def unit_text(version=VERSION, install=None):
    """The unit. The zip's is ADR-0013 §4 to the byte. A venv's (`install.kind == "venv"`, TKT-310) differs in three
    lines: the prefix in the first, no Documentation (a venv has no docs tree), and an ExecStart that runs the
    venv's Python with -I, as packaging/lesto runs the bundled one: PYTHONPATH and a user site never reach the
    service."""
    venv = install is not None and install.kind == "venv"
    prefix = install.prefix if venv else ROOT
    documentation = "" if venv else f"Documentation=file://{ROOT}/docs/operating.md\n"
    program = f"{prefix}/bin/python3 -I -m lesto" if venv else f"{ROOT}/bin/lesto"
    return f"""# {MARKER_BASE}{prefix} (written by lesto service {version}). Settings: {CONFIG_FILE}
[Unit]
Description=Lesto ticket tracker
{documentation}After=network.target

[Service]
Type=simple
User=lesto
Group=lesto
UMask=0077
Environment=LESTO_DATA_DIR=/var/lib/lesto
Environment=LESTO_CONFIG_FILE={CONFIG_FILE}
Environment=LESTO_LOG_FILE=/var/log/lesto/server.log
Environment=PYTHONUNBUFFERED=1
ExecStart={program} serve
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
    venv_service = False  # whether a venv made by root can be a service here (Linux only, TKT-310)
    manual_removal = ""  # how to take a unit away without `lesto service` (shown when uninstall is refused)
    manual_stop = ""     # how to stop it without `lesto service` (shown when stop is refused)
    reinstall = ""       # how to make the service again after `uninstall` (its last line)
    looked = ""          # after a successful `install` that looked at the unit: what that look does not prove

    def __init__(self, service_dir=None, tool=None, config_file=None, program=None, has_account=None,
                 install=None, host=None, paths=None):
        # The defaults are the real system paths and this interpreter. Only tests pass arguments: a temp dir and
        # stub tools; `program` and `has_account` for a pretended zip install; `install`, `host` and `paths` for a
        # pretended venv (lesto/layout.py).
        self.service_dir = Path(service_dir) if service_dir else Path(self.default_dir)
        self.tool = tool or shutil.which(self.tool_name)
        self.config_file = Path(config_file) if config_file else Path(CONFIG_FILE)
        self.host = host or layout.Host()
        self.paths = paths or layout.PATHS
        self.install_kind = install or (layout.Install("zip", ROOT) if program else layout.detect(self.host))
        venv = self.install_kind.kind == "venv"
        self.prefix = self.install_kind.prefix if venv else ROOT   # the install a file written here belongs to
        # what the service file runs
        self.program = Path(program) if program else Path(self.install_kind.python if venv else f"{ROOT}/bin/lesto")
        self.has_account = has_account or (lambda: account_exists(self.user))
        self.account_checked = False    # layout's check 5 ran (it is skipped while the account does not exist)
        self.sleep = time.sleep         # a test passes its own: no test waits

    def layout_problem(self):
        """For the zip: why the service file could not run on this machine, or None when it can. It runs `program`
        as `user`, and install.sh makes both (TKT-271)."""
        if not (self.program.is_file() and os.access(self.program, os.X_OK)):
            return f"there is no {self.program}"
        if not self.has_account():
            return f"there is no '{self.user}' account"
        return None

    def unserviceable(self, root, readable=False):
        """Why this install cannot be a service here, as the refusal's text, or None. The zip: its program and
        account are there. Anything else: layout's check, all of it for root, the part any user can run otherwise
        (None when a non-root user cannot look: root's own run will). `readable`: also ask whether the service
        account can read all of the venv, which only `install` does (TKT-334: `restart` and the rest are never
        stopped by a stray unreadable file)."""
        if self.install_kind.kind == "zip":
            problem = self.layout_problem()
            return (f"refusing: the install at {ROOT} is incomplete: {problem}. Run install.sh from the release zip "
                    "again; it repairs it." + layout.NOTHING) if problem else None
        if self.install_kind.kind == "venv" and not self.venv_service:
            return layout.not_linux("a service")
        try:
            if root:
                _prefix, self.account_checked = layout.check_root_safe(self.host, self.paths, readable=readable)
            else:
                layout.check_code(self.host)
        except Refused as e:
            return str(e)
        except OSError:
            return None
        return None

    def guard(self, command, root):
        """The layout guard. The zip's commands that start the unit need its program and account. Any other
        install must pass layout's check: for the commands that start the unit, whoever asks (a pipx user is not
        sent to sudo for nothing); for stop and uninstall, when root is about to act."""
        if self.install_kind.kind == "zip" and command not in NEEDS_LAYOUT:
            return
        problem = self.unserviceable(root, readable=command == "install")
        if problem:
            if command == "stop":
                problem += f" To stop the service without this lesto: {self.manual_stop}"
            elif command == "uninstall":
                problem += f" To remove a unit without this lesto: {self.manual_removal.format(path=self.path)}"
            raise Refused(problem)

    @property
    def path(self):
        return self.service_dir / self.file_name

    def render(self):
        raise NotImplementedError

    def has_marker(self, text):
        """Written by lesto service: the first line starts with the marker and names an install's absolute path."""
        return text.startswith(self.marker_prefix + MARKER_BASE + "/")

    def unit_prefix(self, text):
        """The install a marked file belongs to: /opt/lesto (the zip) or a venv's path."""
        return text[len(self.marker_prefix + MARKER_BASE):].split("\n", 1)[0].split(" ", 1)[0]

    def check_marker(self, own=False):
        """The guard: the file is ours, or absent. A foreign file is refused (exit 2) and named. With `own` (before
        writing) a file of another install is refused too: one route never rewrites the other's unit."""
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return False
        except OSError as e:
            raise Refused(f"refusing: cannot read {self.path}: {e}")
        if not self.has_marker(text):
            raise Refused(f"refusing: {self.path} exists but was not written by lesto service (no "
                          f"'{MARKER_BASE.strip()}' marker); it is left as it is. Look at it, and remove it yourself "
                          "if it should go (a checkout's service is removed with bin/install-service --uninstall "
                          "from its checkout).")
        other = self.unit_prefix(text)
        if own and other != self.prefix:
            raise Refused(f"refusing: {self.path} belongs to the install at {other} "
                          f"({'zip' if other == ROOT else 'pip'}); run `sudo lesto service uninstall` from it first. "
                          f"Data in {self.paths.data_dir} is kept and the new install reuses it.")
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

    def not_running(self):
        """After `install` started the unit: None when it stayed up, or the words for why it did not. Only where
        nothing else looks (a venv on Linux, TKT-334): the zip's install.sh waits for the health answer itself and
        rolls back, and must hear exit 0 from here to do it."""
        return None

    def kept(self, unit_prefix):
        """What `uninstall` leaves, as its second line (TKT-334), or None."""
        return None

    def settings_missing(self):
        """True when the settings file is not there (not a file: what the server takes as nothing to load), False
        when it is, None when this user cannot tell."""
        try:
            return not stat.S_ISREG(os.stat(self.config_file).st_mode)
        except FileNotFoundError:
            return True
        except OSError:
            return None

    def access_note(self):
        """TKT-340, after a venv's `install` (the zip's install.sh always runs the wizard first and says these
        things itself): what the settings file means for who gets in, or None when it requires accounts. No file:
        the server requires accounts by itself, so say where the login page is and the commands. A file that
        leaves the board open (lesto/configaccess.py and lesto/configfile.py, the reader that matches the server; a
        bind that is not loopback requires accounts too): a warning, never a refusal, since an upgrade stays as
        open as it was. A file that cannot be read as text gets no word: nothing is known about it."""
        if self.install_kind.kind != "venv":
            return None
        missing = self.settings_missing()
        if missing:
            return NO_SETTINGS_BLOCK.format(config=self.config_file, port=NO_FILE_PORT)
        if missing is None:
            return None
        try:
            bind = configfile.setting(configfile.values(self.config_file.read_text()), "HOST", "127.0.0.1")
            closed = configaccess.requires_accounts(self.config_file) or bind not in configfile.LOOPBACK_HOSTS
        except (OSError, UnicodeError):
            return None
        return None if closed else OPEN_BLOCK.format(config=self.config_file)

    def install(self):
        # every refusal comes before the first change: the tool, the marker, then (a venv) the account's tools
        self.check_tool()
        existed = self.check_marker(own=True)
        if self.install_kind.kind == "venv":
            made = layout.prepare(self.host, self.paths)
            if not self.account_checked:    # the account did not exist when the guard ran
                try:
                    layout.check_service_can_run(self.host, self.prefix, self.paths)
                except Refused as e:
                    raise Refused(f"{e}" + (" The account and the directories above were created; no service was "
                                            "installed." if made else layout.NOTHING)) from None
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
        problem = self.not_running()
        if problem:
            raise Failed(problem)
        print(f"{self.name}: enabled and started")
        if self.looked:
            print(self.looked)
        note = self.access_note()
        if note:
            print(note)

    def uninstall(self):
        self.check_tool()
        if not self.check_marker():
            print(f"{self.path}: not installed, nothing to do")
            return
        unit_prefix = self.unit_prefix(self.path.read_text())
        self.stop()
        self.disable()
        try:
            self.path.unlink()
        except OSError as e:
            raise Failed(f"cannot remove {self.path}: {e}")
        self.reload()
        print(f"removed {self.path}; {self.name} stopped and disabled")
        kept = self.kept(unit_prefix)
        if kept:
            print(kept)


class Systemd(Backend):
    name = "lesto.service"
    file_name = "lesto.service"
    default_dir = "/etc/systemd/system"
    tool_name = "systemctl"
    manager = "systemd"
    log_file = "/var/log/lesto/server.log"
    marker_prefix = "# "
    user = "lesto"
    venv_service = True
    manual_removal = ("sudo systemctl disable --now lesto.service; sudo rm {path}; sudo systemctl daemon-reload")
    manual_stop = "sudo systemctl stop lesto.service"
    reinstall = "sudo lesto service install (a venv) or install.sh from the release zip."

    def render(self):
        return unit_text(install=self.install_kind)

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

    def not_running(self):
        """`systemctl is-active` twice, SETTLE seconds apart: a unit whose process dies at once is `active` for a
        moment after `start`, then `activating` (waiting for its restart) or `failed`. No health request, no retry
        and no rollback here (ADR-0013: those are install.sh's, for the zip)."""
        if self.install_kind.kind != "venv":
            return None
        self.looked = ("It answered systemd, not the board yet: `lesto service status`, or the board's health URL, "
                       "tells you it serves (a port already in use shows up after up to 60 s).")
        states = []
        for last in (False, True):
            r = self.run("is-active", self.name, check=False)
            states.append((r.stdout or "").strip().splitlines()[-1:] or [f"exit {r.returncode}"])
            if r.returncode != 0:
                break
            if not last:
                self.sleep(SETTLE)
        else:
            return None
        when = f"{SETTLE} s later" if len(states) == 2 else "right after the start"
        return (f"{self.name}: enabled; started, but NOT running {when} (systemd says: {states[-1][0]}): see "
                f"`journalctl -u {self.name}` and {self.paths.log_file}")

    def kept(self, unit_prefix):
        # the prefix is read from the unit file: printed only when it is a plain path (layout.SAFE_PREFIX, the
        # characters a unit's ExecStart carries), never a control character or an escape to the operator's terminal
        p = self.paths
        program = f"{unit_prefix} (the program)" if layout.SAFE_PREFIX.match(unit_prefix) else "the program's folder"
        return (f"Kept: {p.data_dir} (data), {p.conf_dir} (settings), {p.log_dir}, the account '{p.user}', and "
                f"{program}. To go back to a server: {self.reinstall}")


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
    manual_removal = "sudo launchctl bootout system/com.lesto.server; sudo rm {path}"
    manual_stop = "sudo launchctl bootout system/com.lesto.server"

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
    # no settings file: the server's own default, where such a service listens (TKT-340), not the wizard's
    no_file = backend.settings_missing() is True
    port = str(NO_FILE_PORT) if no_file else read_setting(backend.config_file, "PORT", str(DEFAULT_PORT))
    host = read_setting(backend.config_file, "HOST", "127.0.0.1")
    installed = backend.path.is_file()
    if not installed:
        state = "not installed"
    elif not backend.has_marker(backend.path.read_text()):
        state = "installed, but not by lesto service (no marker; install and uninstall will refuse it)"
    else:
        state = "running" if backend.running() else "installed, not running"
    where = ("the server's default: no settings file" if no_file else
             "default" if read_setting(backend.config_file, "PORT") is None else f"from {backend.config_file}")
    lines = [f"lesto {VERSION}",
             f"service: {backend.name} ({backend.path}): {state}",
             f"port: {port} ({where})",
             f"board: http://{'127.0.0.1' if host in ('0.0.0.0', '::') else host}:{port}/",
             f"log: {backend.log_file}",
             f"settings: {backend.config_file}"]
    if installed and backend.has_marker(backend.path.read_text()):
        text = backend.path.read_text()
        other = backend.unit_prefix(text)
        if other != backend.prefix:
            lines.append(f"unit: belongs to the install at {other}, not to this lesto")
        elif text == backend.render():
            lines.append("unit: matches this version")
        else:
            lines.append("unit: differs from this version's (run: sudo lesto service install)")
        if backend.settings_missing():    # TKT-340: the server's own log line, for whoever looks here first
            lines.append("access: " + NO_SETTINGS.format(config=backend.config_file))
    problem = backend.unserviceable(root=False)
    if problem:     # pipx, uvx, pip --user, a checkout: the lines above describe a service this lesto cannot be
        why = problem.removeprefix("refusing: ").removesuffix(layout.NOTHING)
        lines.append(f"note: this lesto ({PKG}) cannot be the service, so the lines above are not about it. {why}")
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
    root = is_root() if root is None else root
    try:
        b = None
        if command in NEEDS_LAYOUT:     # before the root check: a pipx user is not sent to sudo for nothing
            b = backend or backend_for()
            b.guard(command, root)
        if command in ROOT_ONLY and not root:
            raise Refused(f"refusing: lesto service {command} must run as root (sudo lesto service {command})")
        b = b or backend or backend_for()
        if command in ROOT_ONLY and command not in NEEDS_LAYOUT:
            b.guard(command, root)      # root is about to act from this interpreter: only if it is root's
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
