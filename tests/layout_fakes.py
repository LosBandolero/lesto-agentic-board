"""A pretended server machine for the tests of lesto/layout.py (TKT-310). Not a test module.

FakeMachine builds a real directory tree in a temp dir that looks like a Linux box with a venv at
<tmp>/opt/lesto-venv, and a layout.Host whose answers make it root's: lstat reports every file of the tree as uid 0
(the test user made them) unless the test says otherwise, and every directory above the temp dir as a root-owned
0755 one. Accounts, the account tools, chown and the process switch are recorded, never done: no test here needs,
or uses, root, a real account or a real system path. The module under test reads no override from the environment,
so a Host and a Paths passed by keyword are the only way in (ADR-0013 §6).
"""
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from harness import ROOT, assert_safe

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto import layout  # noqa: E402

USER_UID = 1000     # "alice", an ordinary user of the pretended machine
SERVICE_UID, SERVICE_GID = 998, 997


class FakeMachine:
    def __init__(self, tmp):
        # A venv as pip makes it under umask 022, whatever umask this process has by now: a server module loaded
        # in-process by an earlier test leaves 077, and the check reads the modes (TKT-334).
        old = os.umask(0o022)
        try:
            self.build(tmp)
        finally:
            os.umask(old)

    def build(self, tmp):
        self.tmp = Path(os.path.realpath(assert_safe(tmp)))
        self.prefix = self.tmp / "opt" / "lesto-venv"
        self.base = self.tmp / "usr"
        self.site = self.prefix / "lib" / "python3.11" / "site-packages"
        self.stdlib = self.base / "lib" / "python3.11"
        self.home = self.tmp / "home" / "alice"
        for folder in (self.prefix / "bin", self.site / "lesto", self.site / "sqlalchemy", self.base / "bin",
                       self.stdlib, self.home, self.tmp / "etc", self.tmp / "var" / "lib", self.tmp / "var" / "log"):
            folder.mkdir(parents=True)
        (self.base / "bin" / "python3.11").write_text("#!/bin/sh\n")
        (self.base / "bin" / "python3.11").chmod(0o755)
        (self.prefix / "bin" / "python3").symlink_to(self.base / "bin" / "python3.11")
        (self.prefix / "bin" / "python").symlink_to("python3")
        (self.prefix / "lib64").symlink_to("lib")
        (self.prefix / "bin" / "lesto").write_text(f"#!{self.prefix}/bin/python3\n")
        (self.prefix / "pyvenv.cfg").write_text(f"home = {self.base}/bin\ninclude-system-site-packages = false\n"
                                                "version = 3.11.2\n")
        for name in ("__init__.py", "server.py", "cli.py"):
            (self.site / "lesto" / name).write_text("")
        (self.site / "sqlalchemy" / "__init__.py").write_text("")
        self.paths = layout.Paths(conf_dir=str(self.tmp / "etc" / "lesto"), data_dir=str(self.tmp / "var" / "lib" / "lesto"),
                                  log_dir=str(self.tmp / "var" / "log" / "lesto"),
                                  command_link=str(self.tmp / "usr" / "local" / "bin" / "lesto"))
        self.owners = {}                # path -> uid, for what is not root's
        self.group_of = {}              # path -> gid, for what is not of root's group
        self.accounts = {}              # name -> passwd entry
        self.groups = {}                # name -> group entry
        self.tools = {"groupadd": "/usr/sbin/groupadd", "useradd": "/usr/sbin/useradd",
                      "nologin": "/usr/sbin/nologin"}
        self.calls = []                 # every tool run, chown and process switch, in order
        self.said = []
        self.euid = 0
        self.environ = {}
        self.import_result = (0, "")    # (exit code, stderr) of the "can the service account run it" test
        self.tool_exit = {}             # tool name -> exit code, for a failing useradd
        self.pretend_owner = {}         # inode -> (uid, gid), what fchown "did"
        self.lstat_error = None
        self.dropped = False
        self.keeps_root = False

    # ---- what the tests change
    def own(self, path, uid=USER_UID, recursive=False):
        """Give `path` (and with recursive everything under it) to another user."""
        self.owners[str(path)] = uid
        if recursive:
            for folder, dirs, files in os.walk(path):
                for name in dirs + files:
                    self.owners[os.path.join(folder, name)] = uid

    def add_account(self, uid=SERVICE_UID, gid=SERVICE_GID, name="lesto"):
        self.groups[name] = SimpleNamespace(gr_name=name, gr_gid=gid)
        self.accounts[name] = SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid, pw_dir=self.paths.data_dir,
                                              pw_shell="/usr/sbin/nologin")

    # ---- the Host
    def lstat(self, path):
        path = str(path)
        if self.lstat_error:
            raise self.lstat_error
        if path != str(self.tmp) and not path.startswith(str(self.tmp) + "/"):
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0, st_gid=0)   # /, /private, ...: root's
        st = os.lstat(path)
        # what is inside the data and log directories was written by the service, unless a test says otherwise
        inside = any(path.startswith(d + "/") for d in (self.paths.data_dir, self.paths.log_dir))
        default = self.accounts["lesto"].pw_uid if inside and "lesto" in self.accounts else 0
        return SimpleNamespace(st_mode=st.st_mode, st_uid=self.owners.get(path, default),
                               st_gid=self.group_of.get(path, 0))

    def getpwnam(self, name):
        return self.accounts[name]      # KeyError, as pwd

    def getpwuid(self, uid):
        for entry in self.accounts.values():
            if entry.pw_uid == uid:
                return entry
        if uid == USER_UID:
            return SimpleNamespace(pw_name="alice", pw_uid=uid)
        raise KeyError(uid)

    def getgrnam(self, name):
        return self.groups[name]

    def run(self, argv, **kwargs):
        name = os.path.basename(argv[0])
        self.calls.append(("run", [name, *argv[1:]], {k: kwargs[k] for k in ("user", "group") if k in kwargs}))
        if name == "groupadd":
            code = self.tool_exit.get(name, 0)
            if code == 0:
                self.groups[argv[-1]] = SimpleNamespace(gr_name=argv[-1], gr_gid=SERVICE_GID)
            return subprocess.CompletedProcess(argv, code, "", "groupadd: failed" if code else "")
        if name == "useradd":
            code = self.tool_exit.get(name, 0)
            if code == 0:
                self.add_account(name=argv[-1])
            return subprocess.CompletedProcess(argv, code, "", "useradd: failed" if code else "")
        code, err = self.import_result
        return subprocess.CompletedProcess(argv, code, "", err)

    def owner_of(self, fd):
        return self.pretend_owner.get(os.fstat(fd).st_ino, (0, 0))      # root made it

    def fchown(self, fd, uid, gid):
        self.calls.append(("fchown", uid, gid))
        self.pretend_owner[os.fstat(fd).st_ino] = (uid, gid)

    def switch(self, name):
        return lambda *args: self.calls.append((name, *args))

    def setuid(self, uid):
        """As the kernel: once root is given up, setuid(0) is refused. `keeps_root` is a broken drop."""
        self.calls.append(("setuid", uid))
        if uid == 0 and self.dropped and not self.keeps_root:
            raise PermissionError(1, "Operation not permitted")
        self.dropped = self.dropped or uid != 0

    def host(self, **over):
        values = dict(
            prefix=str(self.prefix), base_prefix=str(self.base), executable=str(self.prefix / "bin" / "python3"),
            path=[str(self.prefix / "bin"), str(self.stdlib), str(self.stdlib / "lib-dynload"), str(self.site)],
            package=str(self.site / "lesto"), checkout=False, platform="linux", environ=self.environ,
            lstat=self.lstat, getcwd=lambda: str(self.tmp / "root"), geteuid=lambda: self.euid,
            getpwnam=self.getpwnam, getpwuid=self.getpwuid, getgrnam=self.getgrnam,
            getgrouplist=lambda name, gid: [gid], which=self.tools.get,
            is_executable=lambda path: path == "/usr/sbin/nologin", run=self.run, owner_of=self.owner_of,
            fchown=self.fchown, setgroups=self.switch("setgroups"), setgid=self.switch("setgid"),
            setuid=self.setuid, umask=self.switch("umask"), execve=self.switch("execve"),
            chdir=self.switch("chdir"), closerange=lambda low, high: self.calls.append(("closerange", low)),
            say=self.said.append)
        values.update(over)
        return layout.Host(**values)
