"""The layout of a server install, and the check that root may run it (TKT-310; ADR-0013, amendment 2026-12-28).

A server install is a contract (ADR-0013 §3): the account `lesto`, /etc/lesto, /var/lib/lesto, /var/log/lesto, the
unit lesto.service, and a program tree that root owns. Two routes meet it:

  zip    install.sh from the release zip: /opt/lesto with a bundled Python and the wrapper packaging/lesto
  venv   a virtual environment that root made and filled with pip (documented: /opt/lesto-venv)

Everything else (pipx, `pip install --user`, uvx, the system Python, a checkout) is refused as a service.

The rule behind the check: root never runs, and never hands to the service account, code that another user can
change. `lesto setup`, `lesto service` and the first-admin step run as root from this interpreter, and the service
runs it for ever, so a tree a user can write is a way to become root. check_root_safe() refuses (Refused, exit 2,
nothing changed) unless:

  1. the interpreter is a virtual environment (sys.prefix != sys.base_prefix) whose path a unit file can carry;
  2. the venv, the interpreter it links to, the base Python, and every directory and symbolic link on the way to
     each from /, belong to root and are not writable by a group or by others (a sticky bit excuses nothing);
  3. every file and directory in the venv is the same, and no link in it leads to a place that is not;
  4. pyvenv.cfg says `include-system-site-packages = false`; every existing entry of sys.path passes the test of 2
     (PYTHONPATH and a user site directory with `sudo -E`); and this package is loaded from inside the venv;
  5. the service account can run it (root's umask 077 makes a venv nobody else can read): it can read every file
     and enter every directory of the venv (TKT-334: a later `pip install` under umask 077 leaves one package
     unreadable, which the import test below does not load), and it can start the Python and import the server's
     packages. The reading part is asked only by the commands that make or reconfigure the service (`lesto setup`,
     `lesto service install`): a restore in an incident, or a restart, is never stopped by a stray unreadable
     file. The import test is asked by all.

What the check is not. It runs in the interpreter it examines, so when root starts a `lesto` that a user owns, that
user's code is already running as root before the first line here: the check keeps an honest operator from making
such an install permanent, it does not contain a hostile one. ACLs and extended attributes are not read (the stdlib
has no portable reader): a root-owned tree with an ACL that lets another account write passes.

prepare() creates the account and the directories with install.sh's names and modes (Linux; idempotent).
reexec_as_service_account() is the wrapper's root-to-service-account switch for the data commands, for a venv.

Stdlib only. Nothing here reads an override from the environment: the paths are fixed, and a test passes its own
Host and Paths (ADR-0013 §6: no test root in an operator's shell).
"""
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

PKG = Path(__file__).resolve().parent
ZIP_ROOT = "/opt/lesto"                     # the zip installer's tree (ADR-0013 §3)
VENV_EXAMPLE = "/opt/lesto-venv"            # the documented place of the pip route
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"   # where the account tools are looked for; never the caller's PATH
MAX_LINKS = 40
OFFENDERS_SHOWN = 5
SAFE_PREFIX = re.compile(r"/[A-Za-z0-9/._+-]*\Z")   # what a unit's ExecStart carries without quoting
MAKE_VENV = f"sudo python3 -m venv {VENV_EXAMPLE} && sudo {VENV_EXAMPLE}/bin/pip install lesto"
DOC_POINTER = 'docs/operating.md, "Server from pip"'
NOTHING = " Nothing was changed."
CHECKOUT_HINT = "run bin/setup, then bin/install-service in it (docs/operating.md)"
DATA_COMMANDS = ("db", "restore", "snapshot", "user")   # and `token ... --local`; packaging/lesto has the same list
IMPORT_TEST = "import lesto, sqlalchemy, alembic"
CACHE_DIR = "__pycache__"   # bytecode: Python falls back to the source when it cannot read it, so it is never asked for
NEVER_SUDO_PYTHON = ("Never run `sudo python3 -m lesto` (or any `sudo python`) from a directory others can write: "
                     "Python imports a lesto/ folder found there, as root, before any check. Use `sudo lesto`.")
RUN_TIMEOUT = 120


class Refused(Exception):
    """Exit 2: nothing was changed."""


class Failed(Exception):
    """Exit 1: a tool or a write failed while acting."""


@dataclass(frozen=True)
class Paths:
    """The fixed places of a server install on Linux (ADR-0013 §3). Only a test passes other ones."""
    conf_dir: str = "/etc/lesto"
    data_dir: str = "/var/lib/lesto"
    log_dir: str = "/var/log/lesto"
    user: str = "lesto"
    group: str = "lesto"
    comment: str = "Lesto ticket tracker"
    conf_mode: int = 0o755      # root's
    data_mode: int = 0o750      # the service account's, like the log directory
    log_mode: int = 0o640       # server.log, created empty; the server opens it itself (TKT-314)
    command_link: str = "/usr/local/bin/lesto"   # the operator's own link; only looked at, never written

    @property
    def config(self):
        return f"{self.conf_dir}/config.env"

    @property
    def log_file(self):
        return f"{self.log_dir}/server.log"


PATHS = Paths()


@dataclass(frozen=True)
class Install:
    """Which kind of install this interpreter is: zip, venv, checkout (the package is a clone's folder) or other
    (the system Python, anything else). `prefix` is /opt/lesto for the zip and the venv's real path for a venv."""
    kind: str
    prefix: str

    @property
    def python(self):
        return f"{self.prefix}/bin/python3"


class Host:
    """What this module reads from, and does to, the interpreter and the OS. The defaults are the real ones; a test
    passes other values by keyword. There is no other way to change them."""

    def __init__(self, **over):
        self.prefix = sys.prefix
        self.base_prefix = sys.base_prefix
        self.executable = sys.executable
        self.path = list(sys.path)
        self.package = str(PKG)
        self.checkout = not (PKG / "server.py").is_file()   # the wheel carries lesto/server.py; a clone does not
        self.platform = sys.platform
        self.environ = os.environ
        self.lstat = os.lstat
        self.readlink = os.readlink
        self.listdir = os.listdir
        self.realpath = os.path.realpath
        self.getcwd = os.getcwd
        self.read_text = lambda path: Path(path).read_text(encoding="utf-8", errors="replace")
        self.geteuid = getattr(os, "geteuid", lambda: -1)
        self.getpwnam = _pwd("getpwnam")
        self.getpwuid = _pwd("getpwuid")
        self.getgrnam = _grp("getgrnam")
        self.getgrouplist = getattr(os, "getgrouplist", None)
        self.which = lambda name: shutil.which(name, path=SYSTEM_PATH)
        self.is_executable = lambda path: os.path.isfile(path) and os.access(path, os.X_OK)
        self.run = subprocess.run
        self.owner_of = lambda fd: (os.fstat(fd).st_uid, os.fstat(fd).st_gid)
        self.fchown = getattr(os, "fchown", None)
        self.setgroups = getattr(os, "setgroups", None)
        self.setgid = getattr(os, "setgid", None)
        self.setuid = getattr(os, "setuid", None)
        self.umask = os.umask
        self.chdir = os.chdir
        self.closerange = os.closerange
        self.execve = os.execve
        self.say = print
        for name, value in over.items():
            if not hasattr(self, name):
                raise TypeError(f"Host has no {name!r}")
            setattr(self, name, value)


def _pwd(name):
    def call(arg):
        import pwd      # POSIX only; a server install is Linux
        return getattr(pwd, name)(arg)
    return call


def _grp(name):
    def call(arg):
        import grp
        return getattr(grp, name)(arg)
    return call


def _under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def detect(host=None):
    """The Install this interpreter is. Decides nothing about safety: a venv still has to pass check_root_safe()."""
    host = host or Host()
    if _under(host.prefix, ZIP_ROOT):
        return Install("zip", ZIP_ROOT)
    if host.checkout:
        return Install("checkout", str(Path(host.package).parent))
    if host.prefix != host.base_prefix:
        return Install("venv", host.realpath(host.prefix))
    return Install("other", host.prefix)


# ------------------------------------------------------------------------------------------------- the check

@dataclass(frozen=True)
class Fault:
    """Why a path is not root's alone: `path` is the entry at fault, which may be a parent of what was asked."""
    path: str
    uid: int
    mode: int
    owner: bool     # True: not owned by root. False: owned by root but writable by a group or others

    @property
    def who(self):
        group, others = self.mode & 0o020, self.mode & 0o002
        return "group and others" if group and others else "group" if group else "others"


def _fault(path, st):
    if st.st_uid != 0:
        return Fault(path, st.st_uid, stat.S_IMODE(st.st_mode), True)
    # a symbolic link's own mode means nothing (always 0777 on Linux); its owner and where it leads are checked
    if not stat.S_ISLNK(st.st_mode) and st.st_mode & 0o022:
        return Fault(path, 0, stat.S_IMODE(st.st_mode), False)
    return None


def resolve(host, path, missing_ok=False):
    """Walk `path` from / one component at a time, as the kernel would, testing every directory and symbolic link
    passed and the final entry. Returns (real path, Fault or None); with a Fault the real path is None. A missing
    entry is FileNotFoundError, or with missing_ok the end of the walk: everything above it was root's alone, so
    only root can create it."""
    if not path.startswith("/"):
        raise ValueError(f"not an absolute path: {path!r}")
    todo = [c for c in path.split("/") if c and c != "."]
    real, links = "/", 0
    fault = _fault("/", host.lstat("/"))
    if fault:
        return None, fault
    while todo:
        name = todo.pop(0)
        if name == "..":
            real = os.path.dirname(real)
            continue
        here = os.path.join(real, name)
        try:
            st = host.lstat(here)
        except FileNotFoundError:
            if missing_ok:
                return os.path.join(here, *todo), None
            raise
        fault = _fault(here, st)
        if fault:
            return None, fault
        if stat.S_ISLNK(st.st_mode):
            links += 1
            if links > MAX_LINKS:
                raise OSError(f"too many symbolic links in {path}")
            target = host.readlink(here)
            if target.startswith("/"):
                real = "/"
            todo = [c for c in target.split("/") if c and c != "."] + todo
            continue
        real = here
    return real, None


def _name(host, uid):
    try:
        return host.getpwuid(uid).pw_name
    except (KeyError, ImportError, OSError):
        return "no such account"


def _describe(host, fault, asked, role):
    """The refusal for one Fault. `asked` is the path that was being checked; `role` says what it is."""
    where = fault.path if fault.path == asked else f"{fault.path} (a parent of {role}, {asked})"
    if fault.owner:
        return (f"refusing: {where} is owned by uid {fault.uid} ({_name(host, fault.uid)}), not root. Code that root "
                "runs, and that the service runs, must not be changeable by another user. Install lesto into a venv "
                f"created with sudo ({DOC_POINTER}). pipx and pip --user installs under a home directory cannot be "
                "a service." + NOTHING)
    return (f"refusing: {where} is writable by {fault.who} (mode {fault.mode:04o}). Fix: sudo chmod go-w "
            f"{fault.path}, then run this again." + NOTHING)


def _can_read(st, reader):
    """Whether the account `reader` (uid, its group ids) can read the file, or list and enter the directory, that
    `st` describes: the kernel's rule, one class only (the owner's bits, else the group's, else the others')."""
    uid, groups = reader
    need = 0o5 if stat.S_ISDIR(st.st_mode) else 0o4
    shift = 6 if st.st_uid == uid else 3 if st.st_gid in groups else 0
    return (st.st_mode >> shift) & need == need


def _tree_offenders(host, prefix, reader=None):
    """One walk of the venv, two answers: (bad, unreadable).

    bad: every entry under `prefix` that is not root's alone, or is a link that leads to such a place.
    unreadable: with `reader` (the service account's uid and group ids), every regular file it cannot read and every
    directory it cannot list and enter (TKT-334). What is under an unreadable directory is not listed again (one
    chmod -R mends it all), and bytecode folders (__pycache__) are not asked for: root's own run under umask 077
    makes them, and Python reads the source instead.

    lstat, listdir and readlink only: nothing is opened, links are never followed into (what is inside the venv is
    walked anyway, what is outside is resolved for its owner), so the walk never leaves `prefix` and ends with the
    tree. The answer for `reader` is trusted only because of `bad`: a caller reads `unreadable` after `bad` came
    back empty, when nobody but root can have made or changed an entry."""
    bad, unreadable, stack = [], [], [(prefix, reader is None)]
    while stack:
        folder, quiet = stack.pop()
        for name in sorted(host.listdir(folder), reverse=True):
            path = os.path.join(folder, name)
            st = host.lstat(path)
            if _fault(path, st):
                bad.append(path)
            elif stat.S_ISLNK(st.st_mode):
                target = host.readlink(path)
                where = target if target.startswith("/") else os.path.join(folder, target)
                _real, fault = resolve(host, where, missing_ok=True)
                if fault and not _under(fault.path, prefix):    # inside the venv it is reported as itself
                    bad.append(path)
            is_dir = stat.S_ISDIR(st.st_mode)
            closed = quiet or (is_dir and name == CACHE_DIR)
            if not closed and (is_dir or stat.S_ISREG(st.st_mode)) and not _can_read(st, reader):
                unreadable.append(path)
                closed = True
            if is_dir:    # a directory at fault is still counted through: lstat only
                stack.append((path, closed))
    return sorted(bad), sorted(unreadable)


def _system_site_packages_off(host, prefix):
    try:
        text = host.read_text(f"{prefix}/pyvenv.cfg")
    except OSError:
        return False
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip().lower() == "include-system-site-packages":
            return value.strip().lower() == "false"
    return False


def check_code(host=None):
    """Checks 1 to 4 of the module's text. Returns the venv's real path; raises Refused. Reads only (lstat,
    readlink, listdir, pyvenv.cfg), so any user can run it: an OSError means it could not look."""
    return _examine(host or Host())[0]


def _examine(host, reader=None):
    """check_code, and from the same walk of the venv what `reader` cannot read (_tree_offenders): (the venv's real
    path, those paths). The second answer exists only once the first four checks have passed."""
    install = detect(host)
    if install.kind == "checkout":
        raise Refused(f"refusing: this lesto runs from a checkout ({install.prefix}), not from an installed package. "
                      f"A server install is the release zip (install.sh) or a venv made by root: {MAKE_VENV}. A "
                      f"checkout has its own service: {CHECKOUT_HINT}." + NOTHING)
    if install.kind != "venv":
        raise Refused(f"refusing: this lesto runs from {host.prefix}, which is not a virtual environment. A server "
                      f"install needs one made by root: {MAKE_VENV}" + NOTHING)
    if not host.prefix.startswith("/") or not host.base_prefix.startswith("/") or not host.executable.startswith("/"):
        raise Refused("refusing: this Python does not say where it runs from (sys.prefix, sys.base_prefix or "
                      "sys.executable is not an absolute path)." + NOTHING)
    prefix, fault = resolve(host, host.prefix)
    if fault:
        raise Refused(_describe(host, fault, host.prefix, "the install"))
    if prefix != install.prefix:
        raise Refused(f"refusing: {host.prefix} resolves to {prefix} one way and to {install.prefix} another; "
                      "something is changing it." + NOTHING)
    if not SAFE_PREFIX.match(prefix):
        raise Refused(f"refusing: the path of this virtual environment ({prefix!r}) has a character a systemd unit "
                      f"cannot carry safely (letters, digits and / . _ + - are fine). Make it at {VENV_EXAMPLE}: "
                      f"{MAKE_VENV}" + NOTHING)
    for asked, role in ((host.executable, "the interpreter"), (f"{prefix}/bin/python3", "the interpreter"),
                        (host.base_prefix, "the Python this venv was made from")):
        try:
            _real, fault = resolve(host, asked)
        except FileNotFoundError:
            raise Refused(f"refusing: there is no {asked}; the virtual environment at {prefix} is incomplete. Make "
                          f"it again: {MAKE_VENV}" + NOTHING) from None
        if fault:
            raise Refused(_describe(host, fault, asked, role))
    bad, unreadable = _tree_offenders(host, prefix, reader)
    if bad:
        shown = ", ".join(bad[:OFFENDERS_SHOWN])
        raise Refused(f"refusing: {len(bad)} file{'s' if len(bad) != 1 else ''} under {prefix} "
                      f"{'are' if len(bad) != 1 else 'is'} not owned by root or {'are' if len(bad) != 1 else 'is'} "
                      f"writable by others, for example {shown}. Was pip run as another user? Fix: sudo chown -R "
                      f"root:root {prefix} && sudo chmod -R go-w {prefix}." + NOTHING)
    if not _system_site_packages_off(host, prefix):
        raise Refused(f"refusing: the virtual environment {prefix} also uses the system's packages "
                      f"({prefix}/pyvenv.cfg does not say include-system-site-packages = false). A server install "
                      f"needs its own packages only: {MAKE_VENV}" + NOTHING)
    for entry in host.path:
        entry = os.fsdecode(entry)
        asked = entry if entry.startswith("/") else os.path.join(host.getcwd(), entry)
        _real, fault = resolve(host, asked, missing_ok=True)
        if fault:
            what = (f"owned by uid {fault.uid} ({_name(host, fault.uid)}), not root" if fault.owner
                    else f"writable by {fault.who} (mode {fault.mode:04o})")
            at = "" if fault.path == asked else f" (through {fault.path})"
            raise Refused(f"refusing: {asked} is on Python's search path, {what}{at}. Root would import code from "
                          "it. Run lesto from a directory of root's, without PYTHONPATH and without sudo -E."
                          + NOTHING)
    package = host.realpath(host.package)
    if not _under(package, prefix):
        raise Refused(f"refusing: this lesto is loaded from {package}, outside the virtual environment {prefix} (an "
                      f"editable install, or a path added to Python). Install the release into it: sudo "
                      f"{prefix}/bin/pip install lesto" + NOTHING)
    return prefix, unreadable


def service_account(host, paths=PATHS):
    """The passwd entry of the service account, or None when the OS has no such account."""
    try:
        return host.getpwnam(paths.user)
    except (KeyError, ImportError):
        return None


def _reader(host, paths, account):
    """The service account as _tree_offenders asks for it: (uid, the ids of its groups). A lookup, nothing more."""
    try:
        groups = host.getgrouplist(paths.user, account.pw_gid)
    except (OSError, TypeError, KeyError):
        groups = [account.pw_gid]
    return account.pw_uid, frozenset(groups)


def check_service_can_run(host, prefix, paths=PATHS, unreadable=None):
    """Check 5: the service account can read the venv, start its Python and import what the server needs. False
    when the account does not exist yet (nothing was looked at or run); Refused when it cannot.

    Only for a `prefix` that check_code has passed in this process: the venv and everything in it are then root's
    alone, so the modes read here are root's own and the service account cannot have arranged them. `unreadable` is
    that check's list (check_root_safe passes it: one walk); without it the venv is walked again, which happens
    once, when the account was created after the check."""
    account = service_account(host, paths)
    if account is None:
        return False
    if unreadable is None:
        try:
            _bad, unreadable = _tree_offenders(host, prefix, _reader(host, paths, account))
        except OSError as e:
            raise Refused(f"refusing: {prefix} could not be examined ({e}).") from None
    if unreadable:
        many = len(unreadable) != 1
        raise Refused(f"refusing: the account '{paths.user}' cannot read {len(unreadable)} "
                      f"file{'s' if many else ''} or director{'ies' if many else 'y'} under {prefix}, for example "
                      f"{', '.join(unreadable[:OFFENDERS_SHOWN])}. The service runs as that account. Was pip run "
                      f"by root with umask 077? Fix: sudo chmod -R go+rX {prefix}.")
    python = f"{prefix}/bin/python3"
    try:
        done = host.run([python, "-I", "-c", IMPORT_TEST], user=account.pw_uid, group=account.pw_gid,
                        extra_groups=host.getgrouplist(paths.user, account.pw_gid), cwd="/",
                        env={"PATH": SYSTEM_PATH, "HOME": account.pw_dir, "LANG": "C"}, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, timeout=RUN_TIMEOUT, umask=0o077)
        lines = [ln.strip() for ln in (done.stderr or "").splitlines() if ln.strip()]
        error = None if done.returncode == 0 else (lines[-1] if lines else f"exit {done.returncode}")
    except (OSError, subprocess.SubprocessError) as e:
        error = str(e)
    if error:
        raise Refused(f"refusing: the account '{paths.user}' cannot run {python} ({error}). Is the venv unreadable "
                      f"by others (root's umask)? Fix: sudo chmod -R go+rX {prefix}.")
    return True


def check_root_safe(host=None, paths=PATHS, readable=True):
    """All five checks, for a root process about to act. Returns (the venv's real path, whether check 5 ran: it is
    skipped while the service account does not exist). Raises Refused; an error while looking is a refusal too.

    `readable=False` leaves out the reading part of check 5 (nothing is collected, nothing refused for it); the
    import test as the service account still runs. For the commands that do not make the service: the data
    commands' switch, `service start|restart|stop|uninstall`, the first-admin step."""
    host = host or Host()
    account = service_account(host, paths) if readable else None
    try:
        prefix, unreadable = _examine(host, None if account is None else _reader(host, paths, account))
    except OSError as e:
        raise Refused(f"refusing: this install could not be examined ({e})." + NOTHING) from None
    try:
        ran = check_service_can_run(host, prefix, paths, unreadable)
    except Refused as e:
        raise Refused(f"{e}{NOTHING}") from None
    return prefix, ran


# ------------------------------------------------------------------------------------------------- prepare

def not_linux(what):
    return (f"refusing: {what} from a pip install is supported on Linux with systemd only (macOS and Windows are "
            "not: use a clone there, bin/setup then bin/install-service)." + NOTHING)


def _linux(host, what):
    if not host.platform.startswith("linux"):
        raise Refused(not_linux(what))


def _tool(host, name, *args):
    program = host.which(name)
    try:
        done = host.run([program, *args], capture_output=True, text=True, timeout=RUN_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise Failed(f"{name} {' '.join(args)}: {e}") from None
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise Failed(f"{name} {' '.join(args)} failed (exit {done.returncode})" + (f": {detail}" if detail else ""))


def _ensure_dir(host, path, mode, uid, gid):
    """Make `path` a directory of uid:gid with `mode`. Returns "made", "set" (it existed with another owner or
    mode) or None. The owner and mode are set through the open directory, never through its name again."""
    made = False
    try:
        os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
        os.mkdir(path, 0o700)
        made = True
    except FileExistsError:
        pass
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        changed = False
        if host.owner_of(fd) != (uid, gid):
            host.fchown(fd, uid, gid)
            changed = True
        if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
            os.fchmod(fd, mode)
            changed = True
    finally:
        os.close(fd)
    return "made" if made else "set" if changed else None


def _ensure_empty_file(host, path, mode, uid, gid):
    """Create `path` empty for uid:gid, only when nothing has that name. Its directory belongs to the service
    account, so root never opens what is there: O_EXCL and O_NOFOLLOW refuse a file or a link, dangling or not."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        return False
    try:
        host.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    return True


OWNED_SUBDIRS = ("backups", "snapshots", "logs", "replaced")   # looked into one level; nothing is followed


def foreign_data(host, paths, uid):
    """Entries of the data and log directories that do not belong to the service account: the top level of each
    (lesto.db, its -wal and -shm, lesto.lock, server.log) and one level into the snapshot and log folders. lstat
    only, nothing followed. A root-owned database file there locks the service out of its own data (TKT-214)."""
    bad = []
    for top in (paths.data_dir, paths.log_dir):
        for name in sorted(host.listdir(top)):
            path = os.path.join(top, name)
            st = host.lstat(path)
            if st.st_uid != uid:
                bad.append(path)
            if name in OWNED_SUBDIRS and stat.S_ISDIR(st.st_mode):
                for inner in sorted(host.listdir(path)):
                    if host.lstat(os.path.join(path, inner)).st_uid != uid:
                        bad.append(os.path.join(path, inner))
    return bad


def check_data_owner(host, paths, account, changed=False):
    """Refuse when something in the data or log directory is not the service account's. Nothing is chowned here:
    the operator decides (the message has the command)."""
    try:
        bad = foreign_data(host, paths, account.pw_uid)
    except OSError as e:
        raise Refused(f"refusing: {paths.data_dir} and {paths.log_dir} could not be examined ({e})."
                      + ("" if changed else NOTHING)) from None
    if bad:
        shown = ", ".join(bad[:OFFENDERS_SHOWN])
        raise Refused(f"refusing: {len(bad)} file{'s' if len(bad) != 1 else ''} in the data or log directory "
                      f"{'do' if len(bad) != 1 else 'does'} not belong to the account '{paths.user}', for example "
                      f"{shown}. The service could not open its own database (was a lesto command run as root with "
                      f"LESTO_DATA_DIR set?). Fix: sudo chown -R {paths.user}:{paths.group} {paths.data_dir} "
                      f"{paths.log_dir}, then run this again."
                      + (" The lines above say what was created or set; nothing else was changed." if changed
                         else NOTHING))


def link_warning(host, prefix, paths=PATHS):
    """A line for the operator when the command link exists but is not this venv's lesto: `sudo lesto` then runs
    something else than what was just checked. None when there is no link or it is ours."""
    try:
        host.lstat(paths.command_link)
    except OSError:
        return None
    target = host.realpath(paths.command_link)
    if target == host.realpath(f"{prefix}/bin/lesto"):
        return None
    return (f"warning: {paths.command_link} leads to {target}, not to {prefix}/bin/lesto: `sudo lesto` runs another "
            f"lesto than this one. To point it here: sudo ln -sfn {prefix}/bin/lesto {paths.command_link}. "
            + NEVER_SUDO_PYTHON)


def prepare(host=None, paths=PATHS):
    """Create what a server install needs besides the program, each only when it is missing: the group and the
    account (install.sh's os_linux_account), the three directories and an empty server.log (its make_dirs). Says
    one line for each thing it made or put right, nothing for what was already so. Never changes a file's content,
    an existing account's shell or home, or anything it was not asked for. Root, Linux. Refused before the first
    change when it cannot work; Failed when a step fails."""
    host = host or Host()
    _linux(host, "creating the service account")
    account = service_account(host, paths)
    try:
        group = host.getgrnam(paths.group)
    except KeyError:
        group = None
    if account is not None and group is None:
        raise Refused(f"refusing: the account '{paths.user}' exists but the group '{paths.group}' does not, so the "
                      "data directory cannot be given to it. Create the group (sudo groupadd --system "
                      f"{paths.group}), then run this again." + NOTHING)
    for name in (["groupadd"] if group is None else []) + (["useradd"] if account is None else []):
        if not host.which(name):
            raise Refused(f"refusing: {name} was not found in {SYSTEM_PATH}; the account '{paths.user}' cannot be "
                          "created." + NOTHING)
    made = []
    if account is None:
        if group is None:
            _tool(host, "groupadd", "--system", paths.group)
            made.append(f"created the group {paths.group}")
        nologin = host.which("nologin") or ("/usr/sbin/nologin" if host.is_executable("/usr/sbin/nologin")
                                            else "/sbin/nologin")
        _tool(host, "useradd", "--system", "--gid", paths.group, "--home-dir", paths.data_dir, "--no-create-home",
              "--shell", nologin, "--comment", paths.comment, paths.user)
        made.append(f"created the account {paths.user} (system, no login, home {paths.data_dir})")
        account = service_account(host, paths)
        if account is None:
            raise Failed(f"useradd ran, but there is still no account '{paths.user}'")
    try:
        gid = host.getgrnam(paths.group).gr_gid
        for path, mode, uid, owner_gid, owner in ((paths.conf_dir, paths.conf_mode, 0, 0, "root:root"),
                                                   (paths.data_dir, paths.data_mode, account.pw_uid, gid, None),
                                                   (paths.log_dir, paths.data_mode, account.pw_uid, gid, None)):
            did = _ensure_dir(host, path, mode, uid, owner_gid)
            if did:
                made.append(f"{'created' if did == 'made' else 'set'} {path} ({mode:04o} "
                            f"{owner or paths.user + ':' + paths.group})")
        if _ensure_empty_file(host, paths.log_file, paths.log_mode, account.pw_uid, gid):
            made.append(f"created {paths.log_file} ({paths.log_mode:04o} {paths.user}:{paths.group})")
    except (OSError, KeyError) as e:
        for line in made:
            host.say(line)
        raise Failed(f"could not prepare the directories: {e}") from None
    for line in made:
        host.say(line)
    check_data_owner(host, paths, account, changed=bool(made))
    return made


def make_ready(host=None, paths=PATHS, create=True, readable=None):
    """What `lesto setup` and `lesto service install` do first, as root, in a venv: the check, then prepare(), then
    check 5 if the account was only just created. Returns the venv's real path. `create=False` is the check alone
    (the first-admin step, and the commands that only stop or remove). `readable` (check_root_safe's) is `create`
    unless given: only what makes the service asks whether the account can read all of the venv."""
    host = host or Host()
    readable = create if readable is None else readable
    if create:
        _linux(host, "a server")
    prefix, ran = check_root_safe(host, paths, readable=readable)
    if create:
        warning = link_warning(host, prefix, paths)
        if warning:
            host.say(warning)
        made = prepare(host, paths)
        if not ran:
            try:
                check_service_can_run(host, prefix, paths, None if readable else [])
            except Refused as e:
                raise Refused(f"{e}" + (" The account and the directories above were created; nothing else was "
                                        "changed." if made else NOTHING)) from None
    return prefix


def guard_root(host=None, paths=PATHS, create=True, readable=None):
    """For a root process that is about to configure or run a server (`lesto setup`): nothing for the zip (its tree
    is install.sh's), make_ready() for anything else, which refuses everything but a venv of root's. `readable` as
    in make_ready: on for `lesto setup`, off for the first-admin step (create=False)."""
    host = host or Host()
    if detect(host).kind == "zip":
        return None
    return make_ready(host, paths, create=create, readable=readable)


# ------------------------------------------------------------------------------------------------- the switch

SETTING_PREFIXES = ("LESTO_", "BATON_", "TICKETING_")


def _max_fd():
    try:
        return max(int(os.sysconf("SC_OPEN_MAX")), 256)
    except (AttributeError, ValueError, OSError):
        return 4096


def is_data_command(argv):
    """The commands that open the data directory: packaging/lesto's list (db, restore, snapshot, user, and token
    with --local). A leading `--as NAME` is skipped, as cli.main does."""
    rest = argv[2:] if argv[:1] == ["--as"] else argv[1:] if argv[:1] and argv[0].startswith("--as=") else argv
    if not rest:
        return False
    return rest[0] in DATA_COMMANDS or (rest[0] == "token" and "--local" in rest[1:])


def service_paths_environment(paths=PATHS):
    return {"LESTO_DATA_DIR": paths.data_dir, "LESTO_CONFIG_FILE": paths.config, "LESTO_LOG_FILE": paths.log_file}


def reexec_as_service_account(argv, host=None, paths=PATHS):
    """What packaging/lesto does for the zip, for a venv (TKT-310; TKT-214's failure is a root-owned database file):
    a data command started by root becomes the service account, with the three packaged paths, and one started by
    the service account gets the paths it has not set. Root's command starts in / (give files by absolute path),
    with no file of root's open and none of root's LESTO_*, BATON_* or TICKETING_* settings. Returns when there is nothing to switch (not a venv, not
    Linux, no server on this machine, an ordinary user: all as before this ticket); does not return when it
    switches (execve); raises Refused when root may not run this venv or cannot switch.

    "A server on this machine" is the service account plus its data directory: a root-owned venv without them (a
    container that runs `lesto serve` as root) is not a server install, and its commands stay as they were."""
    host = host or Host()
    if not is_data_command(argv) or not host.platform.startswith("linux"):
        return
    install = detect(host)
    if install.kind != "venv":
        return      # the zip's wrapper has switched before Python started; a checkout is a developer's
    account = service_account(host, paths)
    if account is None:
        return
    if not os.path.isdir(paths.data_dir):
        return
    euid = host.geteuid()
    if euid != 0:
        if euid == account.pw_uid:
            host.umask(0o077)
            for key, value in service_paths_environment(paths).items():
                if not host.environ.get(key):
                    host.environ[key] = value
        return
    if account.pw_uid == 0:
        raise Refused(f"refusing: the account '{paths.user}' is root (uid 0); the service and its data commands "
                      "never run as root." + NOTHING)
    # readable=False: a restore or a snapshot is never stopped by a file the account cannot read (TKT-334); if it
    # truly cannot start, its own import fails after the switch
    prefix, _ran = check_root_safe(host, paths, readable=False)
    # none of root's Lesto settings reaches the command (a stray LESTO_DB or LESTO_PORT must not steer it), as
    # first_admin.owner_environment; then the three packaged paths
    env = {k: v for k, v in host.environ.items() if not k.startswith(SETTING_PREFIXES)}
    env.update(service_paths_environment(paths))
    env.update(HOME=account.pw_dir, USER=paths.user, LOGNAME=paths.user)
    python = f"{prefix}/bin/python3"
    try:
        host.chdir("/")                     # root's directory may be unreadable to the account; never inherited
        host.closerange(3, _max_fd())       # nor is any file root had open
        host.setgroups(host.getgrouplist(paths.user, account.pw_gid))
        host.setgid(account.pw_gid)
        host.setuid(account.pw_uid)
    except (OSError, TypeError) as e:
        raise Refused(f"lesto: cannot switch to the service account {paths.user} ({e}); run this as that user "
                      f"(sudo -u {paths.user} lesto ...)") from None
    try:
        host.setuid(0)      # belt and braces: the way back must be closed
    except OSError:
        pass
    else:
        raise Refused(f"lesto: the switch to the service account {paths.user} did not give up root (setuid(0) "
                      "still works); nothing was run")
    try:
        host.umask(0o077)
        host.execve(python, [python, "-I", "-m", "lesto", *argv], env)
    except OSError as e:
        raise Refused(f"lesto: cannot switch to the service account {paths.user} ({e}); run this as that user "
                      f"(sudo -u {paths.user} lesto ...)") from None


# ------------------------------------------------------------------------------------------------- the client

def service_url(environ, config_file=None):
    """http://127.0.0.1:<LESTO_PORT of the server's config file> for the client, as packaging/lesto finds it; None
    when the caller chose a URL, or the file or the key is missing. The file is data: read, never executed."""
    if any(environ.get(prefix + "URL") for prefix in ("LESTO_", "BATON_", "TICKETING_")):
        return None
    try:
        text = Path(config_file or environ.get("LESTO_CONFIG_FILE") or PATHS.config).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    ports = re.findall(r"(?m)^LESTO_PORT=([0-9]+)[ \t]*$", text)
    return f"http://127.0.0.1:{ports[-1]}" if ports else None
