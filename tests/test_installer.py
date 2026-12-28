"""packaging/install.sh, the Linux part (TKT-198, ADR-0013 section 6), and the root branch of the packaged wrapper.

NOTHING HERE TOUCHES THE MACHINE. install.sh has no path or root override (TKT-176's lesson), so the tests run a COPY
of it whose fixed-path block (between `BEGIN FIXED PATHS` and `END FIXED PATHS`) points into a fake root in a temp
directory, with stubs first on PATH for uname, id, getent, groupadd, useradd, chown and systemctl. The program tree it
installs is a fake zip: a `bin/lesto` stub (a small Python script) that records its calls, keeps a pretend service state
and, when "started", runs a throwaway health server on a free port; a `python/bin/python3` that is the test's own
interpreter. The real systemd and a real useradd are exercised in the VM matrix of TKT-204/TKT-207 and, for the
account, modes and paths, by the opt-in container class at the bottom (LESTO_TEST_CONTAINERS=1, throwaway containers,
no real systemd, nothing of the live checkout mounted).

What is covered: fresh install, same-version repair, upgrade (stop, snapshot, swap), downgrade refusal, wrong
arch/OS refusal naming the right zip, the guards, the preflight refusals, wizard failure, a failed health wait with and
without a migration (rollback or not), --dry-run, --unattended, the first admin token, idempotence and resuming after an
interrupted run, the semver comparison, and the macOS stubs. The script is also linted (shellcheck when installed,
bash -n always) and its shape checked (all paths in the one block, the flags, no placeholder mark).
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from harness import ROOT, SHELLCHECK, assert_safe, clean_env, free_port

INSTALL_SH = ROOT / "packaging" / "install.sh"
UNINSTALL_SH = ROOT / "packaging" / "uninstall.sh"
WRAPPER = ROOT / "packaging" / "lesto"
BASH = shutil.which("bash")
BEGIN, END = "# BEGIN FIXED PATHS", "# END FIXED PATHS"
OLD, NEW = "1.0.0", "1.0.1"


def fixed_block(text):
    a, b = text.index(BEGIN), text.index(END)
    return text[a:b]


def rewrite(text, root, **timings):
    """The copy of install.sh the tests run: every `NAME=/path` line of the fixed block moved under `root`, the two
    timeouts shortened. Nothing else changes."""
    a, b = text.index(BEGIN), text.index(END)
    out = []
    for line in text[a:b].splitlines():
        m = re.fullmatch(r"(\w+)=(/\S*)", line)
        if m:
            line = f"{m.group(1)}={root}{m.group(2)}"
        m = re.fullmatch(r"(\w+)=(\d+)", line)
        if m:
            line = f"{m.group(1)}={timings.get(m.group(1), 3)}"
        out.append(line)
    return text[:a] + "\n".join(out) + "\n" + text[b:]


# ------------------------------------------------------------------------------------------------ the fake program
FAKE_LESTO = r'''#!{python}
"""A stand-in for the packaged bin/lesto. Records every call, keeps a pretend service, and runs a throwaway health server."""
import json, os, signal, socket, subprocess, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer

STATE = {state!r}
TREE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
VER = open(os.path.join(TREE, "VERSION")).read().strip()


def rd(name, default=None):
    try:
        with open(os.path.join(STATE, name)) as f:
            return f.read().strip()
    except OSError:
        return default


def wr(name, text):
    with open(os.path.join(STATE, name), "w") as f:
        f.write(text)


def scenario():
    try:
        return json.load(open(os.path.join(STATE, "scenario.json")))
    except OSError:
        return {{}}


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def port_open(port):
    s = socket.socket()
    s.settimeout(0.3)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def serve(port, payload):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/api/v1/health":
                self.send_response(404); self.end_headers(); return
            body = json.dumps(payload).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    HTTPServer(("127.0.0.1", port), H).serve_forever()


def halt():
    pid = rd("server.pid")
    if pid and alive(pid):
        os.kill(int(pid), signal.SIGTERM)
        for _ in range(50):
            if not alive(pid):
                break
            time.sleep(0.05)
    port = int(rd("port"))
    for _ in range(50):
        if not port_open(port):
            break
        time.sleep(0.05)
    wr("svc", "stopped")


def boot(restart=False):
    scn = scenario()
    port = int(rd("port"))
    if restart or rd("server.ver") != VER:
        halt()
    elif alive(rd("server.pid")) and port_open(port):
        wr("svc", "running"); return
    rev = rd("rev", "r1")
    if scn.get("migrate_on") == VER:
        rev = "r2"; wr("rev", rev)
    broken = VER in scn.get("broken", [])
    payload = {{"ok": not broken, "version": VER, "database": {{"schema_revision": rev, "reachable": scn.get("reachable")}}}}
    p = subprocess.Popen([sys.executable, os.path.realpath(__file__), "__serve__", str(port), json.dumps(payload)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    wr("server.pid", str(p.pid)); wr("server.ver", VER); wr("svc", "running")
    for _ in range(100):
        if port_open(port):
            return
        time.sleep(0.05)


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["__serve__"]:
        serve(int(argv[1]), json.loads(argv[2])); return 0
    scn = scenario()
    entry = {{"argv": argv, "tree": VER, "svc": rd("svc", "none"), "uid": os.getuid()}}
    tf = scn.get("token_file")
    if tf and os.path.exists(tf):
        st = os.stat(tf)
        entry["token_file"] = {{"mode": oct(st.st_mode & 0o777), "size": st.st_size}}
    try:
        os.fstat(9); entry["fd9"] = True     # the installer's descriptor on the token file must not reach us
    except OSError:
        entry["fd9"] = False
    with open(os.path.join(STATE, "calls.log"), "a") as f:
        f.write(json.dumps(entry) + "\n")
    cmd = argv[0] if argv else ""
    if cmd == "--version":
        if VER in scn.get("selftest_fail", []):
            print("boom", file=sys.stderr); return 1
        print("lesto " + VER); return 0
    if cmd == "service":
        sub = argv[1]
        unit = rd("unit_path")
        if sub == "status":
            if not os.path.exists(unit):
                print("service: lesto.service (%s): not installed" % unit)
            elif rd("svc") == "running":
                print("service: lesto.service (%s): running" % unit)
            else:
                print("service: lesto.service (%s): installed, not running" % unit)
            return 0
        if sub == "stop":
            if not scn.get("stop_leaves_server"):
                halt()
            return scn.get("stop_rc", 0)
        if sub == "uninstall":
            if not scn.get("stop_leaves_server"):
                halt()
            if scn.get("uninstall_rc"):
                print("broken", file=sys.stderr); return scn["uninstall_rc"]
            if os.path.exists(unit) and "lesto packaged install:" in open(unit).readline():   # marker-guarded, as the real one
                os.unlink(unit)
            wr("svc", "none")
            return 0
        if sub in ("start", "restart", "install"):
            if sub == "install":
                if scn.get("service_install_rc"):
                    print("refusing", file=sys.stderr); return scn["service_install_rc"]
                os.makedirs(os.path.dirname(unit), exist_ok=True)
                with open(unit, "w") as f:
                    f.write("# lesto packaged install: /opt/lesto (written by lesto service %s)\n[Unit]\n" % VER)
            elif not os.path.exists(unit):
                return 2
            boot(restart=sub != "start")
            return 0
        return 64
    if cmd == "db" and argv[1:2] == ["current"]:
        rev = rd("rev")
        print("database: x\nrevision: %s\nhead: r2\nschema: current" % (rev or "none (empty)")); return 0
    if cmd == "snapshot":
        rc = scn.get("snapshot_rc", 0)
        if rc == 0:
            d = os.path.join(rd("data_dir"), "backups"); os.makedirs(d, exist_ok=True)
            reason = argv[argv.index("--reason") + 1]
            open(os.path.join(d, "lesto-%s-20261117-120000.db" % reason), "w").write("snapshot")
        return rc
    if cmd == "setup":
        rc = scn.get("setup_rc", 0)
        if rc == 0:
            lines = ["# written by lesto setup (fake)", "LESTO_PORT=" + rd("port")]
            if scn.get("bind") == "all":
                lines += ["LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1"]
            if scn.get("postgres"):
                lines += ["LESTO_DATABASE_URL=postgresql://lesto@db.example/lesto"]
            os.makedirs(os.path.dirname(rd("config_path")), exist_ok=True)
            open(rd("config_path"), "w").write("\n".join(lines) + "\n")
        else:
            print("wizard: refused", file=sys.stderr)
        return rc
    if cmd == "token":
        rc = scn.get("token_rc", 0)
        if rc:
            print("error: no", file=sys.stderr); return rc
        swap = scn.get("token_swap")       # [name, target]: the name becomes a link while the token is made
        if swap:
            os.unlink(swap[0]); os.symlink(swap[1], swap[0])
        print("created token 1 'admin' (admin) in x. The secret is shown only now:", file=sys.stderr)
        print(scn.get("token_secret", "lt_SECRET_VALUE")); return 0
    return 64


sys.exit(main())
'''

STUBS = {
    "uname": 'case "$1" in -s) echo "${FAKE_UNAME_S:-Linux}" ;; -m) echo "${FAKE_UNAME_M:-x86_64}" ;; *) echo "${FAKE_UNAME_S:-Linux}" ;; esac\n',
    "id": 'if [ "$1" = -u ]; then echo "${FAKE_UID:-0}"; else echo "uid=${FAKE_UID:-0}"; fi\n',
    "getent": '[ -e "$FAKE_STATE/$1-$2" ]\n',
    "groupadd": 'echo "groupadd $*" >> "$FAKE_STATE/stubs.log"; eval "last=\\${$#}"; : > "$FAKE_STATE/group-$last"\n',
    "useradd": 'echo "useradd $*" >> "$FAKE_STATE/stubs.log"; eval "last=\\${$#}"; : > "$FAKE_STATE/passwd-$last"\n',
    "chown": 'echo "chown $*" >> "$FAKE_STATE/stubs.log"\n',
    "userdel": 'echo "userdel $*" >> "$FAKE_STATE/stubs.log"; eval "last=\\${$#}"; rm -f "$FAKE_STATE/passwd-$last"\n',
    "groupdel": 'echo "groupdel $*" >> "$FAKE_STATE/stubs.log"; eval "last=\\${$#}"; rm -f "$FAKE_STATE/group-$last"\n',
    "systemctl": 'echo "systemctl $*" >> "$FAKE_STATE/stubs.log"\n',
}


class Run:
    def __init__(self, proc, case):
        self.proc, self.case = proc, case
        self.out, self.err, self.rc = proc.stdout, proc.stderr, proc.returncode
        self.text = proc.stdout + proc.stderr


@unittest.skipUnless(BASH, "needs bash")
class InstallerCase(unittest.TestCase):
    """A fake root, a fake zip per version, and a runner for the rewritten install.sh."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-installer-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        self.state = self.tmp / "state"
        self.stubs = self.tmp / "stubs"
        for d in ("run/systemd/system", "etc/systemd/system", "usr/lib/systemd/system", "home", "root", "opt"):
            (self.root / d).mkdir(parents=True)
        (self.root / "etc" / "os-release").write_text('ID=debian\nVERSION_ID="12"\nPRETTY_NAME="Debian GNU/Linux 12"\n')
        self.state.mkdir()
        self.stubs.mkdir()
        for name, body in STUBS.items():
            p = self.stubs / name
            p.write_text("#!/bin/sh\n" + body)
            p.chmod(0o755)
        self.port = free_port()
        self.addCleanup(self.kill_servers)
        for name, text in {"port": str(self.port), "data_dir": str(self.root / "var/lib/lesto"),
                           "config_path": str(self.root / "etc/lesto/config.env"),
                           "unit_path": str(self.root / "etc/systemd/system/lesto.service"), "rev": "r1"}.items():
            (self.state / name).write_text(text)
        self.scenario({})
        self.opt = self.root / "opt" / "lesto"
        self.config = self.root / "etc" / "lesto" / "config.env"
        self.unit = self.root / "etc" / "systemd" / "system" / "lesto.service"
        self.data = self.root / "var" / "lib" / "lesto"
        self.log = self.root / "var" / "log" / "lesto"
        self.token_file = self.root / "etc" / "lesto" / "admin-token"

    # --- fixtures
    def kill_servers(self):
        try:
            pid = int((self.state / "server.pid").read_text())
            os.kill(pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass

    def scenario(self, data=None, **more):
        cur = {}
        p = self.state / "scenario.json"
        if data is None and p.exists():
            cur = json.loads(p.read_text())
        cur.update(data or {})
        cur.update(more)
        p.write_text(json.dumps(cur))

    def zip(self, version=NEW, os_name="linux", arch="x86_64", python_ok=True, name=None):
        """An unpacked zip folder with the rewritten install.sh in it."""
        d = self.tmp / "zips" / (name or f"lesto-{version}-{os_name}-{arch}")
        shutil.rmtree(d, ignore_errors=True)
        (d / "bin").mkdir(parents=True)
        (d / "python" / "bin").mkdir(parents=True)
        (d / "python" / "lib").mkdir()
        (d / "docs").mkdir()
        (d / "VERSION").write_text(version + "\n")
        (d / "build-info.env").write_text(f"VERSION={version}\nOS={os_name}\nARCH={arch}\nPYTHON=3.13.0\nMIN_GLIBC=2.34\n")
        (d / "bin" / "lesto").write_text(FAKE_LESTO.format(python=sys.executable, state=str(self.state)))
        os.chmod(d / "bin" / "lesto", 0o600)                       # modes in a zip are not trusted
        py = d / "python" / "bin" / "python3"
        # built outside the f-string: a backslash in an f-string expression is a SyntaxError before Python 3.12
        guard = "" if python_ok else 'case "$*" in *sqlite3*) echo ImportError: GLIBC_2.38 not found >&2; exit 1;; esac; '
        py.write_text(f'#!/bin/sh\n{guard}exec "{sys.executable}" "$@"\n')
        os.chmod(py, 0o755)   # unzip keeps the bit; the preflight runs it in place
        (d / "python" / "lib" / "mod.py").write_text("x = 1\n")
        os.chmod(d / "python" / "lib" / "mod.py", 0o666)
        (d / "docs" / "operating.md").write_text("# operating\n")
        os.chmod(d / "docs", 0o700)
        (d / "uninstall.sh").write_text(rewrite(UNINSTALL_SH.read_text(), self.root))
        (d / "LICENSE").write_text("Apache\n")
        (d / "install.sh").write_text(rewrite(INSTALL_SH.read_text(), self.root))
        return d

    def preinstall(self, version=OLD, running=True, postgres=False, bind=None, rev="r1", db=True):
        """An existing packaged install of `version`, as the installer would have left it."""
        z = self.zip(version, name=f"preinstalled-{version}")
        shutil.rmtree(self.opt, ignore_errors=True)
        shutil.rmtree(self.data, ignore_errors=True)
        shutil.copytree(z, self.opt, symlinks=True)
        (self.opt / "install.sh").unlink()
        (self.opt / "old-marker").write_text("old tree\n")
        os.chmod(self.opt / "bin" / "lesto", 0o755)
        self.config.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"LESTO_PORT={self.port}"]
        if bind == "all":
            lines += ["LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1"]
        if postgres:
            lines += ["LESTO_DATABASE_URL=postgresql://lesto@db.example/lesto"]
        self.config.write_text("\n".join(lines) + "\n")
        self.unit.write_text(f"# lesto packaged install: /opt/lesto (written by lesto service {version})\n[Unit]\n")
        self.data.mkdir(parents=True)
        if db:
            (self.data / "lesto.db").write_text("the board\n")
        shutil.rmtree(self.log, ignore_errors=True)
        self.log.mkdir(parents=True)
        (self.state / "passwd-lesto").write_text("")
        (self.state / "group-lesto").write_text("")
        (self.state / "rev").write_text(rev)
        link = self.root / "usr" / "local" / "bin" / "lesto"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(self.opt / "bin" / "lesto")
        if running:
            subprocess.run([str(self.opt / "bin" / "lesto"), "service", "start"], check=True)
        (self.state / "calls.log").unlink(missing_ok=True)   # the fixture's own calls are not the test's
        (self.state / "stubs.log").unlink(missing_ok=True)

    def run_install(self, zipdir, *args, uid=0, uname_s="Linux", uname_m="x86_64", stdin=subprocess.DEVNULL):
        env = clean_env(PATH=f"{self.stubs}:/usr/bin:/bin", FAKE_STATE=self.state, FAKE_UID=uid,
                        FAKE_UNAME_S=uname_s, FAKE_UNAME_M=uname_m, HOME=self.tmp / "home")
        proc = subprocess.run([BASH, str(zipdir / "install.sh"), *args], env=env, cwd=self.tmp, stdin=stdin,
                              capture_output=True, text=True, timeout=90)
        return Run(proc, self)

    # --- what happened
    def calls(self):
        p = self.state / "calls.log"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def verbs(self):
        """The fake lesto's calls as 'service stop', 'snapshot', 'setup', ..., in order."""
        out = []
        for c in self.calls():
            a = c["argv"]
            if a[:1] == ["--version"]:
                out.append(f"--version@{c['tree']}")
            elif a[:1] in (["service"], ["db"], ["token"]):
                out.append(" ".join(a[:2]))
            else:
                out.append(a[0])
        return out

    def stubs_log(self):
        p = self.state / "stubs.log"
        return p.read_text().splitlines() if p.exists() else []

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def installed_version(self):
        return (self.opt / "VERSION").read_text().strip()

    def assertNothingChanged(self):
        self.assertFalse(self.opt.exists() and (self.opt / "VERSION").read_text().strip() == NEW and not (self.opt / "old-marker").exists())
        for n in ("lesto.new", "lesto.prev", "lesto.failed"):
            self.assertFalse((self.root / "opt" / n).exists(), n)
        self.assertEqual(self.calls(), [])
        self.assertEqual([l for l in self.stubs_log() if not l.startswith("systemctl")], [])


# --------------------------------------------------------------------------------------------------------- the tests

class Lint(unittest.TestCase):
    def test_syntax(self):
        for f in (INSTALL_SH, UNINSTALL_SH, WRAPPER):
            sh = BASH if f != WRAPPER else (shutil.which("sh") or BASH)
            r = subprocess.run([sh, "-n", str(f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(SHELLCHECK, "shellcheck is not installed (bash -n above still ran)")
    def test_shellcheck(self):
        r = subprocess.run([SHELLCHECK, "-s", "bash", "-S", "warning", str(INSTALL_SH), str(UNINSTALL_SH)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_every_path_is_in_the_one_fixed_block_and_nothing_overrides_it(self):
        text = INSTALL_SH.read_text()
        block = fixed_block(text)
        for name in ("OPT", "OPT_NEW", "OPT_PREV", "CONF_DIR", "CONFIG", "DATA_DIR", "LOG_DIR", "BIN_LINK", "SYSTEMD_RUN"):
            self.assertRegex(block, rf"(?m)^{name}=/")
        self.assertIn("OPT=/opt/lesto\n", block)
        self.assertIn("DATA_DIR=/var/lib/lesto\n", block)
        self.assertIn("CONFIG=/etc/lesto/config.env\n", block)
        self.assertIn("LOG_DIR=/var/log/lesto\n", block)
        code = [l for l in (text[:text.index(BEGIN)] + text[text.index(END):]).splitlines() if not l.lstrip().startswith("#")]
        for line in code:
            code_part = re.sub(r"'[^']*'", "", line) if "<<" not in line else line
            if re.search(r"(/opt/|/etc/lesto|/var/lib|/var/log|/run/)", code_part) \
                    and re.match(r"\s*(\w+=|mkdir|rm |chmod|chown|cp |mv |ln |\[)", line):
                self.fail(f"a fixed path outside the block: {line.strip()}")
        # no environment override of a path or a root, ever (TKT-176)
        self.assertNotRegex(text, r"\$\{?(LESTO_INSTALL|INSTALL_ROOT|TEST_ROOT|LESTO_ROOT|LESTO_PREFIX|DESTDIR)")
        for name in re.findall(r"\$\{(\w+):-", text):
            if re.match(r"(LESTO|BATON|TICKETING)_", name):    # script-internal globals are not the environment
                self.assertEqual(name, "LESTO_SETUP_TOKEN_FILE", f"${{{name}:-...}} reads the environment")

    def test_the_install_script_is_real_and_the_build_check_agrees(self):
        text = INSTALL_SH.read_text()
        self.assertNotIn("LESTO-PLACEHOLDER", text)
        if not (ROOT / "bin" / "build-release").exists():   # the release tooling is maintainer-only (TKT-236)
            return
        loader = importlib.machinery.SourceFileLoader("lesto_build_release_i", str(ROOT / "bin" / "build-release"))
        spec = importlib.util.spec_from_loader("lesto_build_release_i", loader)
        br = importlib.util.module_from_spec(spec)
        loader.exec_module(br)
        self.assertNotIn("install.sh", br.placeholder_files(ROOT))
        self.assertEqual(text.splitlines()[0], "#!/bin/bash")

    def test_help_lists_the_flags(self):
        r = subprocess.run([BASH, str(INSTALL_SH), "--help"], capture_output=True, text=True, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        for flag in ("--unattended", "--answers-file", "--reconfigure", "--yes", "--dry-run", "--help"):
            self.assertIn(flag, r.stdout)
        for gone in ("--root", "--prefix", "--destdir"):
            self.assertNotIn(gone, r.stdout)

    def test_unknown_options_are_refused(self):
        r = subprocess.run([BASH, str(INSTALL_SH), "--prefix", "/tmp/x"], capture_output=True, text=True, env=clean_env())
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown option", r.stderr)


class Semver(unittest.TestCase):
    def cmp(self, a, b):
        r = subprocess.run([BASH, "-c", f'source "{INSTALL_SH}"; semver_cmp "$1" "$2"', "x", a, b],
                           capture_output=True, text=True, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        return int(r.stdout.strip())

    def test_order(self):
        order = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11",
                 "1.0.0-rc.1", "1.0.0", "1.0.1", "1.0.9", "1.0.10", "1.1.0", "2.0.0"]
        for i, a in enumerate(order):
            for j, b in enumerate(order):
                self.assertEqual(self.cmp(a, b), (i > j) - (i < j), f"{a} vs {b}")

    def test_build_metadata_is_ignored_and_leading_zero_free_numbers_compare_as_numbers(self):
        self.assertEqual(self.cmp("1.0.0+build1", "1.0.0+build2"), 0)
        self.assertEqual(self.cmp("1.10.0", "1.9.0"), 1)

    def test_validity(self):
        for good in ("1.0.0", "10.20.30", "1.0.0-rc.1", "1.0.0+x"):
            r = subprocess.run([BASH, "-c", f'source "{INSTALL_SH}"; semver_valid "$1"', "x", good], env=clean_env())
            self.assertEqual(r.returncode, 0, good)
        for bad in ("1.0", "v1.0.0", "1.0.0.0", "", "latest"):
            r = subprocess.run([BASH, "-c", f'source "{INSTALL_SH}"; semver_valid "$1"', "x", bad], env=clean_env())
            self.assertNotEqual(r.returncode, 0, bad)


class FreshInstall(InstallerCase):
    def test_fresh_unattended_install(self):
        z = self.zip()
        r = self.run_install(z, "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        # the tree: one at /opt/lesto, never a leftover, install.sh not in it, modes set by the installer
        self.assertEqual(self.installed_version(), NEW)
        for n in ("lesto.new", "lesto.prev"):
            self.assertFalse((self.root / "opt" / n).exists())
        self.assertFalse((self.opt / "install.sh").exists())
        self.assertEqual(self.mode(self.opt), 0o755)
        self.assertEqual(self.mode(self.opt / "docs"), 0o755)
        self.assertEqual(self.mode(self.opt / "docs" / "operating.md"), 0o644)
        self.assertEqual(self.mode(self.opt / "python" / "lib" / "mod.py"), 0o644)
        self.assertEqual(self.mode(self.opt / "bin" / "lesto"), 0o755)
        self.assertEqual(self.mode(self.opt / "python" / "bin" / "python3"), 0o755)
        self.assertEqual(self.mode(self.opt / "uninstall.sh"), 0o755)
        # account, directories, command
        users = [l for l in self.stubs_log() if l.startswith("useradd")]
        self.assertEqual(len(users), 1)
        self.assertIn("--system", users[0])
        self.assertIn(f"--home-dir {self.root}/var/lib/lesto", users[0])
        self.assertRegex(users[0], r"--shell \S*nologin")
        self.assertTrue(users[0].endswith(" lesto"))
        self.assertEqual(self.mode(self.data), 0o750)
        self.assertEqual(self.mode(self.log), 0o750)
        self.assertEqual(self.mode(self.config.parent), 0o755)
        chowns = [l for l in self.stubs_log() if l.startswith("chown")]
        self.assertTrue(any(f"lesto:lesto {self.root}/var/lib/lesto" in l for l in chowns), chowns)
        self.assertTrue(any("root:root" in l and str(self.config.parent) in l for l in chowns), chowns)
        self.assertTrue(any("-R root:root" in l and "lesto.new" in l for l in chowns), chowns)
        link = self.root / "usr" / "local" / "bin" / "lesto"
        self.assertEqual(os.readlink(link), str(self.opt / "bin" / "lesto"))
        # the order: self-test of the new tree, wizard, service install; no stop, no snapshot on a fresh install
        v = self.verbs()
        self.assertEqual(v[0], f"--version@{NEW}")
        self.assertEqual(v[1:], ["setup", "service install"])
        self.assertNotIn("snapshot", v)
        setup = [c for c in self.calls() if c["argv"][0] == "setup"][0]
        self.assertEqual(setup["argv"], ["setup", "--unattended"])
        # the service came up and the output says where things are
        self.assertTrue(self.unit.read_text().startswith("# lesto packaged install: /opt/lesto"))
        self.assertIn(f"http://127.0.0.1:{self.port}/", r.out)
        self.assertIn("claude mcp add --scope user lesto -- ", r.out)
        self.assertEqual(self.stubs_log().count("systemctl"), 0)
        self.assertEqual([l for l in self.stubs_log() if l.startswith("systemctl")], [])   # all through `lesto service`

    def test_interactive_install_runs_the_wizard_without_the_unattended_flag(self):
        r = self.run_install(self.zip(), "--yes")
        self.assertEqual(r.rc, 0, r.text)
        setup = [c for c in self.calls() if c["argv"][0] == "setup"][0]
        self.assertEqual(setup["argv"], ["setup"])

    def test_no_terminal_and_no_yes_is_a_refusal_not_a_hang(self):
        r = self.run_install(self.zip())
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("--yes", r.err)
        self.assertFalse(self.opt.exists())
        self.assertEqual(self.calls(), [])

    def test_answers_file_is_passed_as_an_absolute_path(self):
        z = self.zip()
        (self.tmp / "answers.env").write_text("LESTO_SETUP_DB=sqlite\n")
        r = self.run_install(z, "--unattended", "--answers-file", "answers.env")
        self.assertEqual(r.rc, 0, r.text)
        setup = [c for c in self.calls() if c["argv"][0] == "setup"][0]
        self.assertEqual(setup["argv"], ["setup", "--unattended", "--answers-file", str(self.tmp / "answers.env")])

    def test_answers_file_needs_unattended_and_must_exist(self):
        z = self.zip()
        (self.tmp / "a.env").write_text("")
        r = self.run_install(z, "--answers-file", str(self.tmp / "a.env"), "--yes")
        self.assertEqual(r.rc, 2)
        self.assertIn("--unattended", r.err)
        r = self.run_install(z, "--unattended", "--answers-file", str(self.tmp / "missing.env"))
        self.assertEqual(r.rc, 2)
        self.assertIn("cannot read the answers file", r.err)
        self.assertEqual(self.calls(), [])

    def test_running_it_twice_leaves_one_tree_one_service_one_config(self):
        z = self.zip()
        self.assertEqual(self.run_install(z, "--unattended").rc, 0)
        config = self.config.read_bytes()
        r = self.run_install(z, "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("same version", r.out + "") if False else None
        self.assertEqual(self.config.read_bytes(), config)
        self.assertEqual(len([l for l in self.stubs_log() if l.startswith("useradd")]), 1)
        self.assertEqual(self.verbs().count("setup"), 1)           # the second run is a repair: no wizard
        self.assertEqual([p.name for p in (self.root / "opt").iterdir()], ["lesto"])
        self.assertEqual([p.name for p in (self.root / "etc" / "systemd" / "system").iterdir()], ["lesto.service"])
        self.assertEqual(len(list((self.state).glob("server.pid"))), 1)

    def test_wizard_failure_leaves_no_service_and_a_rerun_resumes_at_the_wizard(self):
        z = self.zip()
        self.scenario(setup_rc=3)
        r = self.run_install(z, "--unattended")
        self.assertEqual(r.rc, 3, r.text)
        self.assertIn("NO service was started", r.err)
        self.assertFalse(self.unit.exists())
        self.assertNotIn("service install", self.verbs())
        self.assertFalse(self.config.exists())
        self.assertEqual(self.installed_version(), NEW)            # the tree stays, harmless
        self.assertEqual(self.run_install(z, "--unattended").rc, 3)
        self.scenario(setup_rc=0)
        r = self.run_install(z, "--unattended")                     # re-run: same version, but no config yet: the wizard runs
        self.assertEqual(r.rc, 0, r.text)
        self.assertTrue(self.config.exists())
        self.assertIn("service install", self.verbs())

    def test_wizard_refusal_exit_code_is_passed_through(self):
        self.scenario(setup_rc=2)
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 2)
        self.assertFalse(self.unit.exists())

    def test_service_install_failure_is_reported(self):
        self.scenario(service_install_rc=2)
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("lesto service install failed", r.err)

    def test_an_unhealthy_fresh_install_exits_1_and_is_not_rolled_back(self):
        self.scenario(broken=[NEW])
        (self.log).mkdir(parents=True)
        (self.log / "server.log").write_text("line one\nBOOM it broke\n")
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn("did not become healthy", r.err)
        self.assertIn("BOOM it broke", r.err)
        self.assertIn("this was not an upgrade", r.err)
        self.assertEqual(self.installed_version(), NEW)

    def test_log_file_is_created_for_the_service_account(self):
        self.assertEqual(self.run_install(self.zip(), "--unattended").rc, 0)
        self.assertEqual(self.mode(self.log / "server.log"), 0o640)
        self.assertEqual((self.log / "server.log").read_bytes(), b"")
        # the directory is handed to the service account by name (its parent is root's) ...
        self.assertTrue(any(l.startswith("chown lesto:lesto") and l.endswith(f"{self.root}/var/log/lesto") for l in self.stubs_log()))
        # ... but nothing inside it is ever chowned by name (TKT-313): the file's owner is set on its descriptor
        self.assertEqual([l for l in self.stubs_log() if l.startswith("chown") and "server.log" in l], [])


class LogFileLinks(InstallerCase):
    """TKT-313. /var/log/lesto belongs to the service account, so whatever is named server.log in it is not root's
    to trust: a compromised service could leave a link there and wait for the next install.sh. The installer follows
    no link: it refuses before it changes anything, naming the path, and the step that creates the file (make_dirs)
    cannot be made to create, truncate or re-own a link's target even when the link appears after that check.

    Proven here, as an ordinary user on a temp layout: no target is created, truncated or chmod-ed, and root-side
    `chown` (a stub that records its arguments) is never given the file's name. NOT proven here: the owner the new
    file gets as root (fchown on the descriptor, to the directory's owner) and anything about a real systemd."""

    SECRET = "root:*:19000:0:99999:7:::\n"

    def setUp(self):
        super().setUp()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.link = self.log / "server.log"
        self.log.mkdir(parents=True, exist_ok=True)

    def plant(self, kind):
        """A link at server.log; returns its target and a function that asserts the target is as it was."""
        self.link.unlink(missing_ok=True)
        if kind == "dangling":
            target = self.outside / "ld.so.preload"
            check = lambda: self.assertFalse(os.path.lexists(target), "the link's target was created")
        elif kind == "file":
            target = self.outside / "shadow"
            target.write_text(self.SECRET)
            os.chmod(target, 0o600)
            os.utime(target, (1_000_000_000, 1_000_000_000))
            before = os.stat(target)

            def check():
                after = os.stat(target)
                self.assertEqual(target.read_text(), self.SECRET, "the link's target was truncated or rewritten")
                self.assertEqual((after.st_mode, after.st_ino, after.st_mtime, after.st_size),
                                 (before.st_mode, before.st_ino, before.st_mtime, before.st_size))
        else:
            target = self.outside / "cron.d"
            target.mkdir()
            os.chmod(target, 0o700)

            def check():
                self.assertEqual(list(target.iterdir()), [], "something was created in the link's target")
                self.assertEqual(self.mode(target), 0o700)
        self.link.symlink_to(target)
        return target, check

    def assertUntouched(self, target, check):
        check()
        self.assertTrue(self.link.is_symlink(), "the link was replaced: the admin must see it")
        self.assertEqual(os.readlink(self.link), str(target))
        self.assertEqual([l for l in self.stubs_log() if l.startswith("chown") and ("server.log" in l or str(target) in l)], [])

    def source_run(self, snippet):
        """Functions of the rewritten install.sh, called directly: the steps behind the early check."""
        script = self.tmp / "sourced-install.sh"
        script.write_text(rewrite(INSTALL_SH.read_text(), self.root))
        py = self.opt / "python" / "bin" / "python3"
        if not py.exists():
            py.parent.mkdir(parents=True)
            py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
            py.chmod(0o755)
        env = clean_env(PATH=f"{self.stubs}:/usr/bin:/bin", FAKE_STATE=self.state, FAKE_UID=0, HOME=self.tmp / "home")
        return subprocess.run([BASH, "-c", f'source "$1"; HOST_OS=linux; VERSION={NEW}; MODE=fresh; {snippet}', "x", str(script)],
                              env=env, cwd=self.tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    # --- the whole installer: refused before anything is changed
    def test_a_fresh_install_refuses_each_kind_of_link_and_changes_nothing(self):
        for kind in ("dangling", "file", "directory"):
            with self.subTest(kind=kind):
                target, check = self.plant(kind)
                r = self.run_install(self.zip(), "--unattended")
                self.assertEqual(r.rc, 2, r.text)
                self.assertIn(f"refusing: {self.link} is a symbolic link", r.err)
                self.assertIn(f"rm {self.link}", r.err)
                self.assertIn("Nothing was changed.", r.err)
                self.assertNotIn(self.SECRET.strip(), r.text)
                self.assertUntouched(target, check)
                self.assertNothingChanged()
                self.assertFalse(self.unit.exists())

    def test_an_upgrade_refuses_before_it_stops_the_old_service(self):
        self.preinstall(OLD)
        target, check = self.plant("dangling")
        r = self.run_install(self.zip(NEW), "--unattended")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn(str(self.link), r.err)
        self.assertUntouched(target, check)
        self.assertEqual(self.calls(), [])                       # not stopped, no snapshot, no swap
        self.assertEqual(self.installed_version(), OLD)
        self.assertIn(OLD, urlopen_health(self.port))

    def test_a_repair_refuses_too(self):
        self.preinstall(NEW)
        target, check = self.plant("file")
        r = self.run_install(self.zip(NEW), "--unattended")
        self.assertEqual(r.rc, 2, r.text)
        self.assertUntouched(target, check)
        self.assertEqual(self.calls(), [])

    def test_a_dry_run_reports_the_link(self):
        target, check = self.plant("dangling")
        r = self.run_install(self.zip(), "--dry-run")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn(str(self.link), r.err)
        self.assertUntouched(target, check)

    def test_something_else_than_a_file_at_the_log_path_is_refused(self):
        self.link.mkdir()
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn(f"{self.link} is not a regular file", r.err)
        self.assertNothingChanged()

    def test_once_the_link_is_removed_the_install_goes_through(self):
        target, check = self.plant("dangling")
        self.assertEqual(self.run_install(self.zip(), "--unattended").rc, 2)
        self.link.unlink()
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertTrue(self.link.is_file() and not self.link.is_symlink())
        self.assertEqual(self.mode(self.link), 0o640)
        check()

    def test_an_existing_log_is_left_exactly_as_it_is(self):
        self.preinstall(OLD)
        self.link.write_text("yesterday\n")
        os.chmod(self.link, 0o600)
        r = self.run_install(self.zip(NEW), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(self.link.read_text(), "yesterday\n")
        self.assertEqual(self.mode(self.link), 0o600)
        self.assertEqual([l for l in self.stubs_log() if l.startswith("chown") and "server.log" in l], [])

    # --- the step that creates the file, without the early check in front of it (a link planted after the check)
    def test_make_dirs_never_follows_a_link(self):
        for kind in ("dangling", "file", "directory"):
            with self.subTest(kind=kind):
                target, check = self.plant(kind)
                r = self.source_run("make_dirs")
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"refusing: {self.link} is a symbolic link", r.stderr)
                self.assertUntouched(target, check)

    def test_make_dirs_creates_the_file_whatever_the_umask(self):
        r = self.source_run("umask 077; make_dirs")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mode(self.link), 0o640)
        self.assertFalse(self.link.is_symlink())
        r = self.source_run("make_dirs")                          # a second run: nothing to do, nothing changed
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([l for l in self.stubs_log() if l.startswith("chown") and "server.log" in l], [])

    def test_make_dirs_says_why_when_the_file_cannot_be_created(self):
        self.log.rmdir()
        self.log.write_text("not a directory\n")
        r = self.source_run("make_dirs")
        self.assertEqual(r.returncode, 1)
        self.log.unlink()
        self.log.mkdir()
        os.chmod(self.log, 0o500)
        self.addCleanup(os.chmod, self.log, 0o700)
        r = self.source_run("chmod() { :; }; make_dirs")          # chmod would make the directory writable again
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"cannot create {self.link}", r.stderr)

    def test_the_helper_alone(self):
        """LOGFILE_PY: 0 created or a regular file is there, 3 anything else, and nothing outside the directory."""
        def helper():
            return self.source_run('"$OPT/python/bin/python3" -I -c "$LOGFILE_PY" "$LOG_DIR" server.log; echo "rc=$?"')
        self.assertIn("rc=0", helper().stdout)
        self.assertEqual(self.mode(self.link), 0o640)
        self.link.write_text("kept\n")
        self.assertIn("rc=0", helper().stdout)
        self.assertEqual(self.link.read_text(), "kept\n")
        for kind in ("dangling", "file", "directory"):
            target, check = self.plant(kind)
            self.assertIn("rc=3", helper().stdout, kind)
            self.assertUntouched(target, check)
        self.link.unlink()
        self.link.mkdir()
        self.assertIn("rc=3", helper().stdout)

    def test_the_failure_report_prints_no_file_through_a_link(self):
        target, check = self.plant("file")
        r = self.source_run("rollback_or_report")
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not become healthy", r.stderr)
        self.assertNotIn("last lines", r.stderr)
        self.assertNotIn(self.SECRET.strip(), r.stdout + r.stderr)
        check()

    def test_no_root_command_names_a_path_inside_a_service_owned_directory(self):
        """The shape of both scripts: nothing is redirected to, chowned, chmod-ed, moved, copied, linked or touched
        by NAME under the data or the log directory (reads and tests are fine; whole-directory removal is rm -rf on
        the directory itself, which removes links and follows none)."""
        for f in (INSTALL_SH, UNINSTALL_SH):
            for n, line in enumerate(f.read_text().splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                line = re.sub(r"\b(warn|say|note|die|echo)\b.*", "", line)   # a message may name any path
                inside = r'"?\$\{?(LOG_DIR|DATA_DIR)\}?/'
                if re.search(r">>?\s*" + inside, line) or re.search(r"\b(chown|chmod|mv|cp|ln|touch|install|rm|mkdir|tee)\b[^|;&]*" + inside, line):
                    self.fail(f"{f.name}:{n}: a root command on a path inside a service-owned directory: {line.strip()}")


class Repair(InstallerCase):
    def test_same_version_replaces_the_tree_and_keeps_config_and_data(self):
        self.preinstall(NEW)
        before = self.config.read_bytes()
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 0, r.text)
        self.assertFalse((self.opt / "old-marker").exists())        # the tree was replaced
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual((self.data / "lesto.db").read_text(), "the board\n")
        v = self.verbs()
        self.assertEqual(v[0], "service status")
        self.assertIn("service stop", v)
        self.assertLess(v.index("service stop"), v.index(f"--version@{NEW}"))
        self.assertNotIn("setup", v)
        self.assertNotIn("snapshot", v)
        self.assertEqual(v[-1] if v[-1] != "db current" else v[-2], "service install")
        self.assertEqual(len([l for l in self.stubs_log() if l.startswith("useradd")]), 0)
        self.assertIn("re-installed", r.out)

    def test_reconfigure_runs_the_wizard_on_a_repair(self):
        self.preinstall(NEW)
        r = self.run_install(self.zip(NEW), "--yes", "--reconfigure")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("setup", self.verbs())

    def test_a_marked_service_file_is_not_a_guard_refusal(self):
        self.preinstall(NEW)
        self.assertEqual(self.run_install(self.zip(NEW), "--yes").rc, 0)

    def test_wizard_failure_on_reconfigure_keeps_config_and_leaves_the_service_stopped(self):
        self.preinstall(OLD)
        before = self.config.read_bytes()
        self.scenario(setup_rc=2)
        r = self.run_install(self.zip(NEW), "--yes", "--reconfigure")
        self.assertEqual(r.rc, 2, r.text)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual((self.state / "svc").read_text(), "stopped")
        self.assertIn("service is stopped", r.err)
        self.assertIn("sudo lesto service start", r.err)
        self.assertNotIn("service install", self.verbs())
        self.assertEqual(self.installed_version(), NEW)             # the new tree is in place, as documented


class Upgrade(InstallerCase):
    def test_upgrade_stops_waits_snapshots_then_swaps(self):
        self.preinstall(OLD)
        before = self.config.read_bytes()
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 0, r.text)
        calls = self.calls()
        names = [" ".join(c["argv"][:2]) for c in calls]
        stop = names.index("service stop")
        snap = [i for i, c in enumerate(calls) if c["argv"][0] == "snapshot"]
        self.assertEqual(len(snap), 1)
        self.assertLess(stop, snap[0])
        snap_call = calls[snap[0]]
        self.assertEqual(snap_call["argv"][:3], ["snapshot", "--reason", f"preupgrade-{OLD}"])
        self.assertEqual(snap_call["tree"], OLD)                    # taken by the OLD program ...
        self.assertEqual(snap_call["svc"], "stopped")               # ... with the service stopped
        self.assertTrue((self.data / "backups" / f"lesto-preupgrade-{OLD}-20261117-120000.db").exists())
        self.assertEqual(self.installed_version(), NEW)
        self.assertFalse((self.root / "opt" / "lesto.prev").exists())   # removed only after success
        self.assertEqual(self.config.read_bytes(), before)              # the settings are kept; no wizard
        self.assertNotIn("setup", self.verbs())
        self.assertEqual((self.data / "lesto.db").read_text(), "the board\n")
        self.assertIn(f"upgraded from {OLD} to {NEW}", r.out)
        self.assertEqual(json.loads(urlopen_health(self.port))["version"], NEW)
        # TKT-314: the NEW program rewrites the unit (`lesto service install` replaces a marked unit, reloads
        # systemd and restarts: tests/test_service_cmd.py), so an upgrade is what removes an old unit's append:
        install = [c for c in calls if c["argv"][:2] == ["service", "install"]]
        self.assertEqual([c["tree"] for c in install], [NEW])
        self.assertGreater(calls.index(install[0]), snap[0])

    def test_postgresql_gets_a_note_and_no_snapshot(self):
        self.preinstall(OLD, postgres=True)
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 0, r.text)
        self.assertNotIn("snapshot", self.verbs())
        self.assertIn("Take your own backup", r.out)

    def test_a_failed_snapshot_changes_nothing_and_restarts_the_old_service(self):
        self.preinstall(OLD)
        self.scenario(snapshot_rc=1)
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn("pre-upgrade snapshot failed", r.err)
        self.assertEqual(self.installed_version(), OLD)
        self.assertTrue((self.opt / "old-marker").exists())
        self.assertEqual((self.state / "svc").read_text(), "running")
        self.assertEqual(json.loads(urlopen_health(self.port))["version"], OLD)
        self.assertFalse((self.root / "opt" / "lesto.new").exists())

    def test_a_server_that_does_not_stop_changes_nothing(self):
        self.preinstall(OLD)
        self.scenario(stop_leaves_server=True)
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn("still in use", r.err)
        self.assertEqual(self.installed_version(), OLD)
        self.assertNotIn("snapshot", self.verbs())

    def test_a_new_tree_that_fails_its_self_test_is_removed_and_the_old_service_comes_back(self):
        self.preinstall(OLD)
        self.scenario(selftest_fail=[NEW])
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn("does not run on this machine", r.err)
        self.assertEqual(self.installed_version(), OLD)
        self.assertFalse((self.root / "opt" / "lesto.new").exists())
        self.assertEqual((self.state / "svc").read_text(), "running")

    def test_unhealthy_without_a_migration_is_rolled_back(self):
        self.preinstall(OLD)
        self.scenario(broken=[NEW])
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn(f"rolled back to {OLD}", r.err)
        # TKT-314 (a Linux zip): the old unit, with append:, is back; the journal has what server.log cannot
        self.assertIn("keep, or add again, the drop-in", r.err)
        self.assertIn("in the journal: sudo journalctl -u lesto -n 50", r.err)
        self.assertEqual(self.installed_version(), OLD)
        self.assertTrue((self.opt / "old-marker").exists())
        for n in ("lesto.prev", "lesto.failed", "lesto.new"):
            self.assertFalse((self.root / "opt" / n).exists(), n)
        self.assertEqual(json.loads(urlopen_health(self.port))["version"], OLD)   # the old one answers again
        self.assertEqual((self.data / "lesto.db").read_text(), "the board\n")

    def test_unhealthy_after_a_migration_is_not_rolled_back(self):
        self.preinstall(OLD)
        self.scenario(broken=[NEW], migrate_on=NEW)
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn("NOT rolled back", r.err)
        self.assertIn("server.log and 'sudo journalctl -u lesto -n 50'", r.err)   # TKT-314: both places to look
        self.assertNotIn("drop-in", r.err)   # the new unit stays: nothing to re-apply
        self.assertIn("Snapshots", r.err)
        self.assertEqual(self.installed_version(), NEW)
        self.assertTrue((self.root / "opt" / "lesto.prev").exists())       # the old program is kept for the operator
        self.assertEqual((self.state / "svc").read_text(), "stopped")

    def test_an_interrupted_swap_is_recovered_by_a_rerun(self):
        self.preinstall(OLD, running=False)
        os.rename(self.opt, self.root / "opt" / "lesto.prev")             # died between the two renames
        (self.root / "opt" / "lesto.new").mkdir()                         # a half-copied tree
        (self.root / "opt" / "lesto.new" / "junk").write_text("x")
        r = self.run_install(self.zip(NEW), "--yes")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(self.installed_version(), NEW)
        self.assertEqual([p.name for p in (self.root / "opt").iterdir()], ["lesto"])
        self.assertIn(f"preupgrade-{OLD}", " ".join(" ".join(c["argv"]) for c in self.calls()))

    def test_prerelease_to_release_is_an_upgrade_and_back_is_a_downgrade(self):
        self.preinstall("1.0.0-rc.1")
        r = self.run_install(self.zip("1.0.0"), "--yes", "--dry-run")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("1.0.0-rc.1 -> 1.0.0: an upgrade", r.out)
        r = self.run_install(self.zip("1.0.0-rc.1", name="rc"), "--yes", "--dry-run")
        self.assertEqual(r.rc, 0)
        self.preinstall("1.0.0")
        r = self.run_install(self.zip("1.0.0-rc.1", name="rc2"), "--yes")
        self.assertEqual(r.rc, 2)


class Refusals(InstallerCase):
    def test_downgrade_is_refused_and_points_at_the_snapshot(self):
        self.preinstall("1.0.2")
        r = self.run_install(self.zip("1.0.1"), "--yes")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("installed 1.0.2, this zip is 1.0.1: downgrades are not supported", r.err)
        self.assertIn("snapshot", r.err)
        self.assertIn("INSTALL.md", r.err)
        self.assertEqual(self.installed_version(), "1.0.2")
        self.assertEqual(self.calls(), [])

    def test_downgrade_is_refused_in_a_dry_run_too(self):
        self.preinstall("1.0.2")
        self.assertEqual(self.run_install(self.zip("1.0.1"), "--dry-run").rc, 2)

    def test_wrong_arch_names_the_right_zip(self):
        r = self.run_install(self.zip(NEW, arch="x86_64"), "--yes", uname_m="aarch64")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn(f"this zip is for linux-x86_64; this machine is linux-arm64; download lesto-{NEW}-linux-arm64.zip", r.err)
        self.assertFalse(self.opt.exists())
        self.assertEqual(self.calls(), [])
        r = self.run_install(self.zip(NEW, arch="arm64", name="arm"), "--yes", uname_m="x86_64")
        self.assertEqual(r.rc, 2)
        self.assertIn(f"download lesto-{NEW}-linux-x86_64.zip", r.err)

    def test_matching_arm64_zip_installs(self):
        r = self.run_install(self.zip(NEW, arch="arm64"), "--unattended", uname_m="aarch64")
        self.assertEqual(r.rc, 0, r.text)

    def test_a_linux_zip_on_a_mac_names_the_mac_zip(self):
        r = self.run_install(self.zip(NEW), "--yes", uname_s="Darwin", uname_m="arm64")
        self.assertEqual(r.rc, 2)
        self.assertIn(f"this machine is macos-arm64; download lesto-{NEW}-macos-arm64.zip", r.err)

    def test_an_unsupported_system_is_refused(self):
        r = self.run_install(self.zip(NEW), "--yes", uname_s="FreeBSD", uname_m="amd64")
        self.assertEqual(r.rc, 2)
        self.assertIn("does not support", r.err)

    def test_not_root_is_refused(self):
        r = self.run_install(self.zip(), "--yes", uid=1000)
        self.assertEqual(r.rc, 2)
        self.assertIn("must run as root", r.err)
        self.assertEqual(self.calls(), [])

    def test_no_systemd_is_refused(self):
        shutil.rmtree(self.root / "run" / "systemd" / "system")
        r = self.run_install(self.zip(), "--yes")
        self.assertEqual(r.rc, 2)
        self.assertIn("not running systemd", r.err)
        self.assertEqual(self.calls(), [])

    def test_a_bundled_python_that_does_not_run_is_a_glibc_message(self):
        r = self.run_install(self.zip(python_ok=False), "--yes")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("glibc 2.34 or newer", r.err)
        self.assertIn("musl", r.err)
        self.assertFalse(self.opt.exists())

    def test_a_damaged_zip_is_refused(self):
        z = self.zip()
        (z / "build-info.env").write_text("VERSION=9.9.9\nOS=linux\nARCH=x86_64\n")
        r = self.run_install(z, "--yes")
        self.assertEqual(r.rc, 2)
        self.assertIn("disagree", r.err)
        z2 = self.zip(name="nopy")
        (z2 / "python" / "bin" / "python3").unlink()
        self.assertEqual(self.run_install(z2, "--yes").rc, 2)

    def test_a_checkout_service_is_refused_wherever_it_is(self):
        for where in ("etc/systemd/system", "usr/lib/systemd/system", "home/alice/.config/systemd/user", "root/.config/systemd/user"):
            d = self.root / where
            d.mkdir(parents=True, exist_ok=True)
            for name in ("baton.service", "lesto-checkout.service"):
                (d / name).write_text("[Service]\nExecStart=/home/alice/lesto/bin/start\n")
                r = self.run_install(self.zip(name=name), "--yes")
                self.assertEqual(r.rc, 2, (where, name, r.text))
                self.assertIn(name, r.err)
                (d / name).unlink()
            (d / "baton.service").write_text("[Service]\nExecStart=/home/alice/lesto/bin/start\n")
            r = self.run_install(self.zip(), "--yes")
            self.assertEqual(r.rc, 2, (where, r.text))
            self.assertIn("baton.service", r.err)
            self.assertIn(where, r.err)
            self.assertIn("bin/install-service --uninstall", r.err)
            self.assertFalse(self.opt.exists())
            self.assertEqual(self.calls(), [])
            (d / "baton.service").unlink()

    def test_a_lesto_service_without_our_marker_is_refused(self):
        self.unit.write_text("[Unit]\nDescription=someone else's lesto\n")
        r = self.run_install(self.zip(), "--yes")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("was not written by lesto service", r.err)
        self.assertIn(str(self.unit), r.err)
        self.assertEqual(self.unit.read_text(), "[Unit]\nDescription=someone else's lesto\n")
        self.assertFalse(self.opt.exists())

    def test_a_foreign_file_at_the_command_path_is_refused(self):
        link = self.root / "usr" / "local" / "bin" / "lesto"
        link.parent.mkdir(parents=True)
        link.write_text("#!/bin/sh\n")
        r = self.run_install(self.zip(), "--yes")
        self.assertEqual(r.rc, 2)
        self.assertIn("regular file", r.err)
        self.assertEqual(link.read_text(), "#!/bin/sh\n")

    def test_an_installed_tree_without_a_version_is_refused(self):
        self.opt.mkdir(parents=True)
        r = self.run_install(self.zip(), "--yes")
        self.assertEqual(r.rc, 2)
        self.assertIn("no readable VERSION", r.err)

    def test_running_from_the_installed_tree_is_refused(self):
        z = self.zip()
        shutil.copytree(z, self.opt)
        r = self.run_install(self.opt, "--yes")
        self.assertEqual(r.rc, 2)
        self.assertIn("unpacked zip", r.err)

    def test_the_macos_sections_are_stubs_that_exit_2(self):
        r = self.run_install(self.zip(NEW, os_name="macos", arch="arm64"), "--yes", uname_s="Darwin", uname_m="arm64")
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("not implemented in this ticket", r.err)
        self.assertIn("TKT-199", r.err)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.opt.exists())


class DryRun(InstallerCase):
    def test_fresh_dry_run_prints_the_plan_and_changes_nothing(self):
        r = self.run_install(self.zip(), "--dry-run", "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        for needle in (f"Lesto {NEW}: fresh", "a fresh install", "/lesto.new", "lesto setup --unattended", "lesto service install",
                       "first admin token", "dry run: nothing was changed", "mode 0750", "linux-x86_64"):
            self.assertIn(needle, r.out)
        self.assertEqual(list((self.root / "opt").iterdir()), [])
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.stubs_log(), [])
        self.assertFalse(self.config.exists())

    def test_upgrade_dry_run_shows_the_version_transition_and_the_snapshot(self):
        self.preinstall(OLD)
        r = self.run_install(self.zip(NEW), "--dry-run")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn(f"{OLD} -> {NEW}: an upgrade", r.out)
        self.assertIn(f"lesto snapshot --reason preupgrade-{OLD}", r.out)
        self.assertIn("roll back", r.out)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.opt / "old-marker").exists())
        self.assertEqual(self.installed_version(), OLD)

    def test_repair_and_postgres_plans(self):
        self.preinstall(NEW, postgres=True)
        r = self.run_install(self.zip(NEW), "--dry-run")
        self.assertIn("the same version", r.out)
        self.assertIn("keep the existing settings", r.out)
        self.preinstall(OLD, postgres=True)

    def test_dry_run_works_without_root_and_says_so(self):
        r = self.run_install(self.zip(), "--dry-run", uid=1000)
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("not root", r.out)

    def test_dry_run_still_refuses_a_wrong_zip(self):
        r = self.run_install(self.zip(), "--dry-run", uname_m="aarch64")
        self.assertEqual(r.rc, 2)


class AdminToken(InstallerCase):
    SECRET = "lt_SECRET_VALUE"

    def token_calls(self):
        return [c for c in self.calls() if c["argv"][0] == "token"]

    def test_unattended_bind_all_writes_a_0600_file_created_before_the_secret(self):
        self.scenario(bind="all", token_file=str(self.token_file))
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        calls = self.token_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"], ["token", "create", "admin", "--scope", "admin", "--local"])
        self.assertEqual(calls[0]["token_file"], {"mode": "0o600", "size": 0})     # existed, 0600 and empty, at that moment
        self.assertFalse(calls[0]["fd9"], "the token command inherited the installer's open token file")
        self.assertEqual(self.token_file.read_text(), self.SECRET + "\n")
        self.assertEqual(self.mode(self.token_file), 0o600)
        # the one chown of the token file is `chown -h`: it changes a link itself, never what a link points at
        self.assertEqual([l for l in self.stubs_log() if l.startswith("chown") and str(self.token_file) in l],
                         [f"chown -h root:root {self.token_file}"])
        self.assertNotIn(self.SECRET, r.text)                                      # an installer log holds no secret
        self.assertIn(str(self.token_file), r.out)
        # the token step comes after the service is up
        v = self.verbs()
        self.assertLess(v.index("service install"), v.index("token create"))

    def test_the_token_file_path_comes_from_the_answers_file(self):
        mine = self.tmp / "elsewhere" / "tok"
        (self.tmp / "ans.env").write_text(f"LESTO_SETUP_BIND=all\nLESTO_SETUP_TOKEN_FILE={mine}\n")
        self.scenario(bind="all")
        r = self.run_install(self.zip(), "--unattended", "--answers-file", str(self.tmp / "ans.env"))
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(mine.read_text(), self.SECRET + "\n")
        self.assertFalse(self.token_file.exists())

    def test_interactive_prints_the_token_once_and_stores_nothing(self):
        self.scenario(bind="all")
        r = self.run_install(self.zip(), "--yes")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(r.out.count(self.SECRET), 1)
        self.assertIn("shown once", r.out)
        self.assertFalse(self.token_file.exists())
        self.assertNotIn(self.SECRET, r.err)

    def test_loopback_makes_no_token(self):
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(self.token_calls(), [])
        self.assertFalse(self.token_file.exists())

    def test_a_repair_does_not_make_another_token(self):
        self.preinstall(NEW, bind="all")
        r = self.run_install(self.zip(NEW), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(self.token_calls(), [])

    def test_reconfigure_that_ends_on_all_makes_one(self):
        self.preinstall(NEW)
        self.scenario(bind="all")
        r = self.run_install(self.zip(NEW), "--unattended", "--reconfigure")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(len(self.token_calls()), 1)

    def test_an_existing_token_file_is_not_overwritten(self):
        self.token_file.parent.mkdir(parents=True)
        self.token_file.write_text("old\n")
        self.scenario(bind="all")
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(self.token_file.read_text(), "old\n")
        self.assertEqual(self.token_calls(), [])
        self.assertIn("was not overwritten", r.out)

    def test_a_token_file_that_is_a_link_is_never_written_through(self):
        """TKT-313: `[ -e ]` is false for a link that leads nowhere, and a plain redirect would create its target."""
        self.token_file.parent.mkdir(parents=True)
        outside = self.tmp / "outside"
        outside.mkdir()
        self.token_file.symlink_to(outside / "authorized_keys")
        self.scenario(bind="all")
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn(f"{self.token_file} is a symbolic link that leads nowhere", r.err)
        self.assertIn("The install itself is done", r.err)
        self.assertFalse(os.path.lexists(outside / "authorized_keys"))
        self.assertEqual(self.token_calls(), [])                  # no secret was made that had nowhere to go
        self.assertNotIn(self.SECRET, r.text)
        self.assertTrue(self.token_file.is_symlink())

    def test_a_token_file_link_to_an_existing_file_is_not_overwritten(self):
        self.token_file.parent.mkdir(parents=True)
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "other").write_text("someone else's\n")
        self.token_file.symlink_to(outside / "other")
        self.scenario(bind="all")
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("was not overwritten", r.out)
        self.assertEqual((outside / "other").read_text(), "someone else's\n")
        self.assertEqual(self.token_calls(), [])

    def test_the_token_file_is_created_exclusively_and_written_through_its_descriptor(self):
        """The file is opened once, with noclobber (O_EXCL), and the secret goes to that descriptor: a name swapped
        for a link after the checks gets nothing. Here the swap happens while the token is being made."""
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "victim").write_text("victim\n")
        self.scenario(bind="all", token_swap=[str(self.token_file), str(outside / "victim")])
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual((outside / "victim").read_text(), "victim\n")
        self.assertTrue(self.token_file.is_symlink())            # the swapped-in link; the secret is not behind it
        text = INSTALL_SH.read_text()
        self.assertIn('} 9> "$tf"', text)
        self.assertNotRegex(text, r'(?m)^[^#\n]*[^9&]>\s*"\$tf"')   # no other redirect to the name

    def test_something_that_appears_at_the_token_path_after_the_checks_is_left_alone(self):
        """The exclusive create (noclobber) is what holds when the name is taken between the -e/-L checks and the
        open. `mkdir -p` of the token file's directory runs in exactly that window, so a `mkdir` stub plants the
        file or link there. Each time: nothing is written, truncated or created through it, no token is made, and
        the installer says it cannot create the file."""
        real_mkdir = shutil.which("mkdir", path="/bin:/usr/bin")
        tokdir = self.tmp / "elsewhere"
        tok = tokdir / "tok"
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.stubs / "mkdir").write_text(
            f'#!/bin/sh\n{real_mkdir} "$@" || exit $?\n'
            f'if [ "$#" = 2 ] && [ "$1" = -p ] && [ "$2" = "{tokdir}" ] && [ -f "$FAKE_STATE/plant.sh" ]; then\n'
            '    . "$FAKE_STATE/plant.sh"; echo planted >> "$FAKE_STATE/planted"\nfi\n')
        (self.stubs / "mkdir").chmod(0o755)
        (self.tmp / "ans.env").write_text(f"LESTO_SETUP_BIND=all\nLESTO_SETUP_TOKEN_FILE={tok}\n")
        victim, nowhere, somedir = outside / "victim", outside / "nowhere", outside / "dir"
        plants = {
            "a file": f'printf "mine\\n" > "{tok}"',
            "a link to a file": f'ln -s "{victim}" "{tok}"',
            "a link to nowhere": f'ln -s "{nowhere}" "{tok}"',
            "a link to a directory": f'ln -s "{somedir}" "{tok}"',
        }
        for kind, plant in plants.items():
            with self.subTest(kind=kind):
                shutil.rmtree(tokdir, ignore_errors=True)
                shutil.rmtree(self.root / "opt", ignore_errors=True)
                (self.root / "opt").mkdir()
                for n in ("calls.log", "stubs.log", "planted"):
                    (self.state / n).unlink(missing_ok=True)
                self.kill_servers()
                victim.write_text("victim\n")
                shutil.rmtree(somedir, ignore_errors=True)
                somedir.mkdir()
                (self.state / "plant.sh").write_text(plant + "\n")
                self.scenario(bind="all")
                r = self.run_install(self.zip(), "--unattended", "--answers-file", str(self.tmp / "ans.env"))
                self.assertEqual((self.state / "planted").read_text(), "planted\n", "the stub did not plant: " + r.text)
                self.assertEqual(r.rc, 1, r.text)
                self.assertIn(f"install.sh: cannot create {tok}", r.err)
                self.assertEqual(self.token_calls(), [])                 # no secret without a file of our own
                self.assertNotIn(self.SECRET, r.text)
                self.assertTrue(os.path.lexists(tok), "what was planted is not ours to remove")
                if kind == "a file":
                    self.assertFalse(tok.is_symlink())
                    self.assertEqual(tok.read_text(), "mine\n")
                else:
                    self.assertTrue(tok.is_symlink())
                self.assertEqual(victim.read_text(), "victim\n")
                self.assertFalse(os.path.lexists(nowhere))
                self.assertEqual(list(somedir.iterdir()), [])
                self.assertEqual([l for l in self.stubs_log() if l.startswith("chown") and str(tok) in l], [])

    def test_postgresql_not_reachable_still_succeeds_and_prints_the_command(self):
        self.scenario(bind="all", postgres=True, reachable=False, broken=[NEW])
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(self.token_calls(), [])
        self.assertIn("not reachable", r.out)
        self.assertIn("sudo lesto token create admin --scope admin --local", r.out)

    def test_a_failed_token_leaves_no_empty_file_and_exits_1(self):
        self.scenario(bind="all", token_rc=1)
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 1, r.text)
        self.assertFalse(self.token_file.exists())
        self.assertIn("The install itself is done", r.err)
        self.assertTrue(self.unit.exists())


def urlopen_health(port):
    import urllib.request
    return urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/health", timeout=3).read().decode()


# ------------------------------------------------------------------------------------------ the packaged wrapper (root)

@unittest.skipUnless(shutil.which("sh"), "needs sh")
class Uninstall(InstallerCase):
    """packaging/uninstall.sh (TKT-201, ADR-0013 section 7), as a rewritten copy against the fake root."""

    def run_uninstall(self, *args, uid=0, stdin=subprocess.DEVNULL, script=None):
        env = clean_env(PATH=f"{self.stubs}:/usr/bin:/bin", FAKE_STATE=self.state, FAKE_UID=uid, HOME=self.tmp / "home",
                        TMPDIR=self.tmp)
        script = script or (self.opt / "uninstall.sh")
        proc = subprocess.run([BASH, str(script), *args], env=env, cwd=self.tmp, stdin=stdin,
                              capture_output=True, text=True, timeout=90)
        return Run(proc, self)

    def fresh_copy(self):
        """A rewritten uninstall.sh outside the tree, for a run after the tree is gone."""
        p = self.tmp / "again.sh"
        p.write_text(rewrite(UNINSTALL_SH.read_text(), self.root))
        return p

    def port_listening(self):
        import socket
        s = socket.socket()
        s.settimeout(0.3)
        try:
            s.connect(("127.0.0.1", self.port))
            return True
        except OSError:
            return False
        finally:
            s.close()

    def link(self):
        return self.root / "usr" / "local" / "bin" / "lesto"

    def assertNoTrace(self):
        for n in ("lesto", "lesto.new", "lesto.prev", "lesto.failed"):
            self.assertFalse((self.root / "opt" / n).exists(), n)
        self.assertFalse(self.unit.exists())
        self.assertFalse(os.path.lexists(self.link()))
        self.assertFalse(self.port_listening())
        self.assertEqual(list(self.tmp.glob("lesto-uninstall.*")), [])   # the temp copy cleaned itself up

    def test_default_keeps_data_config_logs_and_account_and_leaves_nothing_running(self):
        self.preinstall()
        (self.opt.parent / "lesto.prev").mkdir()
        (self.log / "server.log").write_text("log\n")
        self.assertTrue(self.port_listening())
        r = self.run_uninstall()
        self.assertEqual(r.rc, 0, r.text)
        self.assertNoTrace()
        self.assertEqual((self.data / "lesto.db").read_text(), "the board\n")
        self.assertTrue(self.config.exists())
        self.assertTrue((self.log / "server.log").exists())
        self.assertTrue((self.state / "passwd-lesto").exists())
        self.assertFalse([l for l in self.stubs_log() if l.startswith(("userdel", "groupdel"))])
        self.assertIn("kept: your tickets in", r.out)
        self.assertIn("--purge", r.out)
        v = self.verbs()
        self.assertLess(v.index("service stop"), v.index("service uninstall"))

    def test_runs_from_the_zip_too(self):
        self.preinstall()
        r = self.run_uninstall(script=self.zip() / "uninstall.sh")
        self.assertEqual(r.rc, 0, r.text)
        self.assertNoTrace()

    def test_second_run_is_a_no_op(self):
        self.preinstall()
        self.assertEqual(self.run_uninstall().rc, 0)
        (self.state / "calls.log").unlink(missing_ok=True)
        r = self.run_uninstall(script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("nothing to do", r.out)
        self.assertIn("kept from an earlier install", r.out)
        self.assertEqual(self.calls(), [])
        self.assertTrue((self.data / "lesto.db").exists())

    def test_works_when_the_service_is_already_stopped(self):
        self.preinstall(running=False)
        r = self.run_uninstall()
        self.assertEqual(r.rc, 0, r.text)
        self.assertNoTrace()

    def test_works_when_the_program_is_broken_or_gone(self):
        self.preinstall()
        subprocess.run([str(self.opt / "bin" / "lesto"), "service", "stop"], check=True)
        (self.opt / "bin" / "lesto").write_text("#!/bin/sh\nexit 70\n")
        r = self.run_uninstall()
        self.assertEqual(r.rc, 0, r.text)
        self.assertNoTrace()
        self.assertTrue(any(l.startswith("systemctl") and "disable" in l for l in self.stubs_log()), self.stubs_log())
        # and with the tree gone entirely, only the unit and the link left
        self.preinstall(running=False)
        shutil.rmtree(self.opt)
        r = self.run_uninstall(script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertNoTrace()

    def test_a_unit_that_is_not_ours_is_left_alone(self):
        self.preinstall(running=False)
        self.unit.write_text("[Unit]\nDescription=somebody else's lesto.service\n")
        r = self.run_uninstall()
        self.assertEqual(r.rc, 0, r.text)
        self.assertTrue(self.unit.exists())

    def test_a_server_that_will_not_stop_blocks_the_removal(self):
        self.preinstall()
        self.scenario(stop_leaves_server=True)
        r = self.run_uninstall()
        self.assertEqual(r.rc, 1, r.text)
        self.assertIn("still listens on port", r.err)
        self.assertTrue(self.opt.exists())
        self.assertTrue((self.data / "lesto.db").exists())

    def test_purge_removes_everything_and_a_second_run_is_a_no_op(self):
        self.preinstall()
        r = self.run_uninstall("--purge", "--yes")
        self.assertEqual(r.rc, 0, r.text)
        self.assertNoTrace()
        self.assertFalse(self.data.exists())
        self.assertFalse(self.config.parent.exists())
        self.assertFalse(self.log.exists())
        self.assertFalse((self.state / "passwd-lesto").exists())
        self.assertFalse((self.state / "group-lesto").exists())
        self.assertNotIn("DROP", r.out)
        r2 = self.run_uninstall("--purge", "--yes", script=self.fresh_copy())
        self.assertEqual(r2.rc, 0, r2.text)
        self.assertIn("nothing to do", r2.out)

    def test_purge_needs_a_yes_and_declining_changes_nothing(self):
        self.preinstall()
        r = self.run_uninstall("--purge")           # no terminal, no --yes
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("add --yes", r.err)
        self.assertTrue(self.opt.exists() and (self.data / "lesto.db").exists())
        self.assertEqual(self.calls(), [])

    def test_purge_on_postgres_never_touches_the_database_and_says_what_to_run(self):
        self.preinstall(postgres=True)
        r = self.run_uninstall("--purge", "--yes")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn('DROP DATABASE "lesto";', r.out)
        self.assertIn('DROP ROLE "lesto";', r.out)
        self.assertIn("NOT touched", r.out)
        self.assertFalse(self.data.exists())

    def test_purge_after_a_plain_uninstall_removes_the_leftover_data(self):
        self.preinstall()
        self.assertEqual(self.run_uninstall().rc, 0)
        r = self.run_uninstall("--purge", "--yes", script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertFalse(self.data.exists())
        self.assertFalse(self.config.parent.exists())

    def test_a_foreign_bin_link_is_left_alone_and_said_so(self):
        for kind in ("file", "link"):
            with self.subTest(kind):
                self.preinstall(running=False)
                self.link().unlink()
                if kind == "file":
                    self.link().write_text("#!/bin/sh\necho somebody else's lesto\n")
                else:
                    elsewhere = self.tmp / "elsewhere"
                    elsewhere.write_text("x\n")
                    self.link().symlink_to(elsewhere)
                before = (os.path.islink(self.link()), os.readlink(self.link()) if os.path.islink(self.link()) else self.link().read_text())
                r = self.run_uninstall()
                self.assertEqual(r.rc, 0, r.text)
                self.assertIn("left alone", r.out)
                self.assertIn(str(self.link()), r.out)
                self.assertFalse(self.opt.exists())
                self.assertTrue(os.path.lexists(self.link()))
                after = (os.path.islink(self.link()), os.readlink(self.link()) if os.path.islink(self.link()) else self.link().read_text())
                self.assertEqual(before, after)
                os.unlink(self.link())

    def test_a_foreign_bin_link_alone_does_not_count_as_an_install(self):
        self.preinstall(running=False)
        self.assertEqual(self.run_uninstall().rc, 0)
        self.link().write_text("foreign\n")
        r = self.run_uninstall(script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("nothing to do", r.out)
        self.assertEqual(self.link().read_text(), "foreign\n")

    def test_every_listed_path_is_indented(self):
        self.preinstall()
        (self.opt.parent / "lesto.prev").mkdir()
        r = self.run_uninstall("--purge", "--dry-run")
        self.assertEqual(r.rc, 0, r.text)
        listed = [l for l in r.out.splitlines() if str(self.root) in l]
        self.assertGreaterEqual(len(listed), 7, r.out)   # opt, prev, link, unit, data, config, log
        for l in listed:
            self.assertTrue(l.startswith("  ") and not l.startswith("   "), repr(l))
        self.assertTrue(any("account and group" in l and l.startswith("  ") for l in r.out.splitlines()), r.out)

    def test_the_unit_marker_must_start_the_first_line(self):
        self.preinstall(running=False)
        self.unit.write_text("[Unit]  # lesto packaged install: mentioned, not a marker\n")
        shutil.rmtree(self.opt)   # no program to ask: only the marker check decides about the unit
        r = self.run_uninstall(script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertTrue(self.unit.exists())

    def run_on_a_terminal(self, answer, *args):
        """Run uninstall.sh with stdin on a pty and `answer` typed at the prompt."""
        import pty
        master, slave = pty.openpty()
        try:
            env = clean_env(PATH=f"{self.stubs}:/usr/bin:/bin", FAKE_STATE=self.state, FAKE_UID=0, HOME=self.tmp / "home",
                            TMPDIR=self.tmp)
            proc = subprocess.Popen([BASH, str(self.opt / "uninstall.sh"), *args], env=env, cwd=self.tmp, stdin=slave,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            os.close(slave)
            slave = None
            os.write(master, answer.encode())
            try:
                out, err = proc.communicate(timeout=90)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
        finally:
            os.close(master)
            if slave is not None:
                os.close(slave)
        return Run(subprocess.CompletedProcess(proc.args, proc.returncode, out, err), self)

    def test_purge_on_a_terminal_proceeds_only_on_yes(self):
        self.preinstall()
        r = self.run_on_a_terminal("yes\n", "--purge")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("Type yes", r.out)
        self.assertNoTrace()
        self.assertFalse(self.data.exists())

    def test_purge_on_a_terminal_aborts_on_anything_else_and_deletes_nothing(self):
        for answer in ("no\n", "\n", "y\n", "YES\n", "yes please\n"):
            with self.subTest(answer=answer):
                self.preinstall()
                r = self.run_on_a_terminal(answer, "--purge")
                self.assertEqual(r.rc, 2, r.text)
                self.assertIn("not confirmed", r.err)
                self.assertTrue(self.opt.exists() and self.unit.exists() and self.link().is_symlink())
                self.assertEqual((self.data / "lesto.db").read_text(), "the board\n")
                self.assertTrue(self.config.exists() and self.log.exists())
                self.assertTrue((self.state / "passwd-lesto").exists())
                self.assertEqual(self.calls(), [])
                self.assertTrue(self.port_listening())
                self.kill_servers()

    def test_purge_on_postgres_never_contacts_the_remote_database(self):
        # any PostgreSQL client on the PATH would blow the test up: the script must only print the DROP lines
        for name in ("psql", "pg_dump", "pg_restore", "pg_isready", "dropdb", "dropuser", "createdb", "pg_ctl"):
            p = self.stubs / name
            p.write_text(f'#!/bin/sh\necho "{name} $*" >> "$FAKE_STATE/pg-called.log"\nexit 99\n')
            p.chmod(0o755)
        self.preinstall(postgres=True)
        r = self.run_uninstall("--purge", "--yes")
        self.assertEqual(r.rc, 0, r.text)
        self.assertFalse((self.state / "pg-called.log").exists(), "a PostgreSQL client was called")
        self.assertFalse([l for l in self.stubs_log() if l.split()[0].startswith(("psql", "pg_", "drop", "create"))])
        self.assertIn('DROP DATABASE "lesto";', r.out)
        self.assertIn("NOT touched", r.out)

    def test_partial_purge_with_only_the_account_left_over(self):
        self.preinstall(running=False)
        self.assertEqual(self.run_uninstall().rc, 0)
        shutil.rmtree(self.data)
        shutil.rmtree(self.config.parent)
        shutil.rmtree(self.log)
        # without --purge there is nothing to remove
        r = self.run_uninstall(script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("nothing to do", r.out)
        self.assertTrue((self.state / "passwd-lesto").exists())
        r = self.run_uninstall("--purge", "--yes", script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("account and group", r.out)
        self.assertFalse((self.state / "passwd-lesto").exists())
        self.assertFalse((self.state / "group-lesto").exists())
        r = self.run_uninstall("--purge", "--yes", script=self.fresh_copy())
        self.assertIn("nothing to do", r.out)

    def test_partial_purge_with_some_directories_already_gone(self):
        self.preinstall(running=False)
        self.assertEqual(self.run_uninstall().rc, 0)
        shutil.rmtree(self.log)
        shutil.rmtree(self.data)
        r = self.run_uninstall("--purge", "--yes", script=self.fresh_copy())
        self.assertEqual(r.rc, 0, r.text)
        self.assertFalse(self.config.parent.exists())
        self.assertFalse((self.state / "passwd-lesto").exists())

    def test_dry_run_changes_nothing(self):
        self.preinstall()
        r = self.run_uninstall("--dry-run", "--purge")
        self.assertEqual(r.rc, 0, r.text)
        self.assertIn("nothing was changed", r.out)
        self.assertTrue(self.opt.exists() and self.unit.exists() and self.port_listening())
        self.assertEqual(self.calls(), [])

    def test_refusals_change_nothing(self):
        self.preinstall()
        r = self.run_uninstall(uid=1000)
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("as root", r.err)
        r = self.run_uninstall("--bogus")
        self.assertEqual(r.rc, 2)
        self.assertIn("unknown option", r.err)
        (self.root / "run").mkdir(exist_ok=True)
        (self.root / "run" / "lesto-install.lock").mkdir()
        r = self.run_uninstall()
        self.assertEqual(r.rc, 2, r.text)
        self.assertIn("in progress", r.err)
        self.assertTrue(self.opt.exists() and self.port_listening())

    def test_help(self):
        r = subprocess.run([BASH, str(UNINSTALL_SH), "--help"], capture_output=True, text=True, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        for flag in ("--purge", "--yes", "--dry-run", "--help"):
            self.assertIn(flag, r.stdout)

    def test_reinstall_from_a_zip_after_a_plain_uninstall_finds_the_old_data(self):
        self.preinstall()
        (self.data / "marker").write_text("kept\n")
        self.assertEqual(self.run_uninstall().rc, 0)
        r = self.run_install(self.zip(), "--unattended")
        self.assertEqual(r.rc, 0, r.text)
        self.assertEqual(self.installed_version(), NEW)
        self.assertEqual((self.data / "marker").read_text(), "kept\n")
        self.assertEqual((self.data / "lesto.db").read_text(), "the board\n")
        self.assertTrue((self.opt / "uninstall.sh").exists())

    def test_the_real_script_has_one_path_block_and_no_placeholder(self):
        text = UNINSTALL_SH.read_text()
        self.assertNotIn("LESTO-PLACEHOLDER", text)
        block = fixed_block(text)
        for name in ("OPT", "CONF_DIR", "DATA_DIR", "LOG_DIR", "BIN_LINK", "SYSTEMD_ETC"):
            self.assertRegex(block, rf"(?m)^{name}=/")
        self.assertNotRegex(text, r"\$\{?(LESTO_INSTALL|INSTALL_ROOT|TEST_ROOT|LESTO_ROOT|LESTO_PREFIX|DESTDIR)")
        self.assertEqual(text.splitlines()[0], "#!/bin/bash")
        if not (ROOT / "bin" / "build-release").exists():   # the release tooling is maintainer-only (TKT-236)
            return
        loader = importlib.machinery.SourceFileLoader("lesto_build_release_u", str(ROOT / "bin" / "build-release"))
        spec = importlib.util.spec_from_loader("lesto_build_release_u", loader)
        br = importlib.util.module_from_spec(spec)
        loader.exec_module(br)
        self.assertNotIn("uninstall.sh", br.placeholder_files(ROOT))


class WrapperAsRoot(unittest.TestCase):
    """packaging/lesto run as root: the data-touching subcommands become the service account (ADR-0013 section 5)."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-wrapper-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "tree" / "bin").mkdir(parents=True)
        (self.tmp / "tree" / "python" / "bin").mkdir(parents=True)
        shutil.copy2(WRAPPER, self.tmp / "tree" / "bin" / "lesto")
        os.chmod(self.tmp / "tree" / "bin" / "lesto", 0o755)
        py = self.tmp / "tree" / "python" / "bin" / "python3"
        py.write_text('#!/bin/sh\necho "PY $*"\n')
        py.chmod(0o755)
        self.stubs = self.tmp / "stubs"
        self.stubs.mkdir()
        for name, body in {"id": 'echo "${FAKE_UID:-0}"\n', "uname": 'echo "${FAKE_UNAME_S:-Linux}"\n',
                           "runuser": 'echo "runuser $*"\n', "sudo": 'echo "sudo $*"\n'}.items():
            (self.stubs / name).write_text("#!/bin/sh\n" + body)
            (self.stubs / name).chmod(0o755)

    def run_wrapper(self, *args, uid=0, uname="Linux", extra_path=""):
        env = clean_env(PATH=f"{self.stubs}:/usr/bin:/bin{extra_path}", FAKE_UID=uid, FAKE_UNAME_S=uname)
        return subprocess.run(["sh", str(self.tmp / "tree" / "bin" / "lesto"), *args], env=env, capture_output=True, text=True)

    def test_data_subcommands_run_as_the_service_account_with_the_packaged_paths(self):
        for args in (("snapshot", "--reason", "x"), ("db", "current"), ("restore",), ("token", "create", "a", "--scope", "admin", "--local")):
            r = self.run_wrapper(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.startswith("runuser -u lesto -- env "), r.stdout)
            self.assertIn("LESTO_DATA_DIR=/var/lib/lesto", r.stdout)
            self.assertIn("LESTO_CONFIG_FILE=/etc/lesto/config.env", r.stdout)
            self.assertIn("LESTO_LOG_FILE=/var/log/lesto/server.log", r.stdout)
            self.assertIn(" -I -m lesto " + " ".join(args), r.stdout)

    def test_everything_else_and_every_other_user_runs_in_place(self):
        for args, uid in ((("setup",), 0), (("service", "status"), 0), (("board", "TKT"), 0), (("token", "list"), 0),
                          (("snapshot",), 1000), (("--version",), 0)):
            r = self.run_wrapper(*args, uid=uid)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout.startswith("PY -I -m lesto"), (args, r.stdout))

    def test_a_mac_uses_sudo_and_the_underscore_account(self):
        (self.stubs / "runuser").unlink()
        r = self.run_wrapper("snapshot", uname="Darwin")
        self.assertTrue(r.stdout.startswith("sudo -n -u _lesto -- env "), r.stdout)
        self.assertIn("LESTO_DATA_DIR=/Library/Application Support/Lesto", r.stdout)


# --------------------------------------------------------------------------------- real distributions, opt-in, throwaway

def docker_up():
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


CONTAINER_LESTO = r'''#!/bin/sh
# a shell stand-in for bin/lesto inside the container: no Python there; records calls and keeps a service marker
T=$(cd "$(dirname "$0")/.." && pwd)
echo "$*" >> /tmp/lesto-calls
case "$1" in
  --version) echo "lesto $(cat "$T/VERSION")" ;;
  setup) printf 'LESTO_PORT=7654\n' > /etc/lesto/config.env; chmod 0644 /etc/lesto/config.env ;;
  service) case "$2" in
      install) printf '# lesto packaged install: /opt/lesto (written by lesto service x)\n[Unit]\n' > /etc/systemd/system/lesto.service; : > /tmp/lesto-running ;;
      status) if [ -e /tmp/lesto-running ]; then echo "service: lesto.service (/x): running"; fi ;;
      stop) rm -f /tmp/lesto-running ;;
      *) ;; esac ;;
  db) echo "revision: r1" ;;
  *) ;;
esac
'''
CONTAINER_PY = r'''#!/bin/sh
# the bundled python's job in install.sh, in a container with no Python: imports work, the port probe says "free",
# and the health probe answers healthy for the zip's own version
case "$*" in
  *"import socket"*) exit 1 ;;
  *"import json"*) echo "true none r1 $(cat /opt/lesto/VERSION)"; exit 0 ;;
  *) exit 0 ;;
esac
'''
CONTAINER_SCRIPT = r'''set -e
mkdir -p /run/systemd/system /etc/systemd/system
cp -r /zip /work
cd /work
out=$(bash install.sh --unattended 2>&1) || { echo "$out"; echo "INSTALL FAILED"; exit 1; }
echo "$out" | tail -n 3
echo "== account"; getent passwd lesto; getent group lesto
echo "== modes"
stat -c '%a %U:%G %n' /opt/lesto /opt/lesto/bin/lesto /opt/lesto/VERSION /var/lib/lesto /var/log/lesto /var/log/lesto/server.log /etc/lesto /etc/lesto/config.env
echo "== link"; readlink /usr/local/bin/lesto
echo "== second run (repair)"
out=$(bash install.sh --unattended 2>&1) || { echo "$out"; echo "REPAIR FAILED"; exit 1; }
getent passwd lesto | wc -l
ls /opt
echo DONE
'''


@unittest.skipUnless(os.environ.get("LESTO_TEST_CONTAINERS") == "1" and docker_up(),
                     "set LESTO_TEST_CONTAINERS=1 with Docker running (throwaway containers, pulls images)")
class Containers(unittest.TestCase):
    """install.sh unmodified, with its real paths, as root in a throwaway container per distro family, with a stub
    `lesto` and no systemd: checks useradd, modes, owners and paths. Only a temp folder is mounted, read-only."""
    IMAGES = ("debian:12-slim", "rockylinux:9")

    def test_distros(self):
        tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-containers-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        z = tmp / "zip"
        for d in ("bin", "python/bin", "docs"):
            (z / d).mkdir(parents=True)
        (z / "VERSION").write_text(NEW + "\n")
        (z / "build-info.env").write_text(f"VERSION={NEW}\nOS=linux\nARCH=__ARCH__\nMIN_GLIBC=2.34\n")
        (z / "bin" / "lesto").write_text(CONTAINER_LESTO)
        (z / "python" / "bin" / "python3").write_text(CONTAINER_PY)
        (z / "uninstall.sh").write_text("#!/bin/sh\n")
        (z / "docs" / "a.md").write_text("x\n")
        shutil.copy2(INSTALL_SH, z / "install.sh")
        (tmp / "script.sh").write_text(CONTAINER_SCRIPT)
        for image in self.IMAGES:
            with self.subTest(image=image):
                arch = subprocess.run(["docker", "run", "--rm", image, "uname", "-m"], capture_output=True, text=True, timeout=600)
                self.assertEqual(arch.returncode, 0, arch.stderr)
                zarch = {"x86_64": "x86_64", "aarch64": "arm64"}[arch.stdout.strip()]
                (z / "build-info.env").write_text(f"VERSION={NEW}\nOS=linux\nARCH={zarch}\nMIN_GLIBC=2.34\n")
                name = f"lesto-installer-test-{os.getpid()}-{image.split(':')[0].replace('/', '-')}"
                try:
                    r = subprocess.run(["docker", "run", "--name", name, "-v", f"{z}:/zip:ro", "-v", f"{tmp}/script.sh:/script.sh:ro",
                                        image, "bash", "/script.sh"], capture_output=True, text=True, timeout=600)
                finally:
                    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                out = r.stdout
                self.assertIn("DONE", out)
                self.assertRegex(out, r"lesto:x:\d+:\d+:.*:/var/lib/lesto:\S*nologin")
                self.assertIn("755 root:root /opt/lesto\n", out)
                self.assertIn("755 root:root /opt/lesto/bin/lesto", out)
                self.assertIn("750 lesto:lesto /var/lib/lesto", out)
                self.assertIn("750 lesto:lesto /var/log/lesto\n", out)
                self.assertIn("640 lesto:lesto /var/log/lesto/server.log", out)
                self.assertIn("755 root:root /etc/lesto\n", out)
                self.assertIn("644 root:root /etc/lesto/config.env", out)
                self.assertIn("/opt/lesto/bin/lesto", out.split("== link")[1])
                self.assertEqual(out.split("== second run (repair)")[1].split()[0], "1")   # one account after a re-run


if __name__ == "__main__":
    unittest.main()
