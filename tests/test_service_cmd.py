"""`lesto service` (lesto/service.py, TKT-209, ADR-0013 §4): the systemd and launchd backends of a packaged install.

Nothing here talks to a real service manager or a real system path: every backend under test is built on a
temp directory with a stub `systemctl` / `launchctl` that only records how it was called and keeps a pretend
state, and the pretend uid is passed in. The module has no environment override for any of that (TKT-176's
lesson): `main(argv, backend=..., root=...)` is the only way in, and only tests use it. The live board's
`com.baton.server` (bin/install-service) is a different service with a different name and is never read.
"""
import contextlib
import io
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import PYTHON, ROOT, assert_safe, clean_env

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto import service  # noqa: E402
from layout_fakes import FakeMachine, layout  # noqa: E402

ADR = ROOT / "docs" / "adr" / "0013-installer-and-service-architecture.md"
RESTORE = ROOT / "bin" / "restore"
UNIT, PLIST = "lesto.service", "com.lesto.server.plist"


def adr_block(heading, fence):
    """The fenced block of §4 after `heading`, with the ADR's example version replaced by the running one."""
    text = ADR.read_text()
    start = text.index(heading)
    block = text[text.index(f"```{fence}\n", start) + len(fence) + 4:]
    block = block[:block.index("```")]
    return block.replace("lesto service 1.0.0", f"lesto service {service.VERSION}")


def stub(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


class ServiceCase(unittest.TestCase):
    """Both backends on a temp dir, with stub tools that keep a pretend service state."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-service-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stubs, self.calls = self.tmp / "stubs", self.tmp / "calls"
        self.stubs.mkdir()
        self.config = self.tmp / "etc" / "config.env"
        state = self.tmp / "state"
        # `is-active` answers with the pretend state, or (TKT-334) with the next line of `answers` while it has one:
        # what a unit that dies after its start says, look by look. It prints the state unless --quiet, as systemd.
        self.answers = self.tmp / "answers"
        stub(self.stubs / "systemctl", f'echo "systemctl $*" >> "{self.calls}"\ncase "$1" in\n'
             f'  is-active) if [ -s "{self.answers}" ]; then s=$(head -n 1 "{self.answers}"); '
             f'tail -n +2 "{self.answers}" > "{self.answers}.rest"; mv "{self.answers}.rest" "{self.answers}"; '
             f'else s=$(cat "{state}" 2>/dev/null); fi\n'
             '    [ "$2" = --quiet ] || echo "${s:-inactive}"\n'
             '    [ "$s" = active ] && exit 0 || exit 3 ;;\n'
             f'  start|restart) echo active > "{state}" ;;\n'
             f'  stop) echo inactive > "{state}" ;;\n'
             '  daemon-reload|enable|disable) ;;\n'
             '  *) echo "unexpected systemctl $*" >&2; exit 9 ;;\nesac\n')
        stub(self.stubs / "launchctl", f'echo "launchctl $*" >> "{self.calls}"\ncase "$1" in\n'
             f'  print) if [ "$(cat "{state}" 2>/dev/null)" = loaded ]; then echo "state = running"; exit 0; '
             'else exit 113; fi ;;\n'
             f'  bootstrap) echo loaded > "{state}" ;;\n'
             f'  bootout) echo unloaded > "{state}" ;;\n'
             '  kickstart|enable|disable) ;;\n'
             '  *) echo "unexpected launchctl $*" >&2; exit 9 ;;\nesac\n')
        # the installer's layout, pretended: the program the service file runs, and its account (TKT-271)
        self.program = self.tmp / "opt" / "bin" / "lesto"
        self.program.parent.mkdir(parents=True)
        stub(self.program, "exit 0\n")
        self.account = True
        self.layout = {"program": self.program, "has_account": lambda: self.account}
        self.systemd = service.Systemd(service_dir=self.tmp / "systemd", tool=self.stubs / "systemctl",
                                       config_file=self.config, **self.layout)
        self.launchd = service.Launchd(service_dir=self.tmp / "daemons", tool=self.stubs / "launchctl",
                                       config_file=self.config, **self.layout)
        for b in (self.systemd, self.launchd):   # never the real tool, never a real path
            self.assertIn(self.tmp, Path(b.tool).parents)
            self.assertIn(self.tmp, b.service_dir.parents)
        self.backends = {"systemd": self.systemd, "launchd": self.launchd}
        self.slept = []
        for b in (self.systemd, self.launchd):
            b.sleep = self.slept.append     # no test waits

    def run_cmd(self, command, backend, root=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = service.main([command], backend=backend, root=root)
        return rc, out.getvalue(), err.getvalue()

    def recorded(self, reset=True):
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        if reset:
            self.calls.unlink(missing_ok=True)
        return calls

    def assert_ok(self, result, contains=None):
        rc, out, err = result
        self.assertEqual((rc, err), (0, ""), out + err)
        if contains:
            self.assertIn(contains, out)
        return out

    def assert_refused(self, result, contains):
        rc, out, err = result
        self.assertEqual(rc, 2, out + err)
        self.assertEqual(out, "")
        self.assertIn(contains, err)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        return err


class Print(ServiceCase):
    """`print` is exactly the ADR-0013 §4 unit and LaunchDaemon, and changes nothing."""

    def test_unit_is_the_adr_text(self):
        out = self.assert_ok(self.run_cmd("print", self.systemd, root=False))
        self.assertEqual(out, adr_block("**The unit (Linux):**", "ini"))
        self.assertEqual(self.recorded(), [])
        self.assertFalse(self.systemd.service_dir.exists())

    def test_plist_is_the_adr_text(self):
        out = self.assert_ok(self.run_cmd("print", self.launchd, root=False))
        self.assertEqual(out, adr_block("**The LaunchDaemon (macOS), label `com.lesto.server`:**", "xml"))
        self.assertEqual(self.recorded(), [])
        self.assertFalse(self.launchd.service_dir.exists())

    def test_unit_contents(self):
        unit = service.unit_text()
        self.assertTrue(unit.startswith(f"# lesto packaged install: /opt/lesto (written by lesto service "
                                        f"{service.VERSION})"))
        for line in ("[Unit]", "[Service]", "[Install]", "User=lesto", "Group=lesto", "UMask=0077",
                     "ExecStart=/opt/lesto/bin/lesto serve", "Restart=always", "RestartSec=5",
                     "RestartPreventExitStatus=2", "TimeoutStopSec=30", "ProtectSystem=strict",
                     "ReadWritePaths=/var/lib/lesto /var/log/lesto", "NoNewPrivileges=yes",
                     "StandardOutput=journal", "StandardError=journal", "WantedBy=multi-user.target"):
            with self.subTest(line=line):
                self.assertIn("\n" + line + "\n", unit)
        # TKT-314: systemd (root) opens no file by name; the server opens its own log as the service account
        self.assertEqual(re.findall(r"(?m)^Standard\w+=.*$", unit), ["StandardOutput=journal", "StandardError=journal"])
        for word in ("append:", "file:", "truncate:"):
            self.assertNotIn(word, unit.split("\n", 1)[1].replace("Documentation=file://", ""))
        self.assertIn("\nEnvironment=LESTO_LOG_FILE=/var/log/lesto/server.log\n", unit)   # what the server opens
        # only the three paths and PYTHONUNBUFFERED: no port, host, database or mirror (they are config.env's)
        env = re.findall(r"(?m)^Environment=(\w+)=", unit)
        self.assertEqual(env, ["LESTO_DATA_DIR", "LESTO_CONFIG_FILE", "LESTO_LOG_FILE", "PYTHONUNBUFFERED"])
        for word in ("PORT", "HOST", "DATABASE", "MIRROR", "PASSWORD"):
            self.assertNotIn(word, unit)

    def test_plist_contents(self):
        text = service.plist_text()
        self.assertTrue(text.startswith(f"<!-- lesto packaged install: /opt/lesto (written by lesto service "
                                        f"{service.VERSION})"))
        for piece in ("<key>Label</key><string>com.lesto.server</string>",
                      "<string>/opt/lesto/bin/lesto</string><string>serve</string>",
                      "<key>UserName</key><string>_lesto</string>", "<key>GroupName</key><string>_lesto</string>",
                      "<key>Umask</key><integer>63</integer>", "<key>RunAtLoad</key><true/>",
                      "<key>KeepAlive</key><true/>", "<key>ThrottleInterval</key><integer>5</integer>",
                      "<key>LESTO_DATA_DIR</key><string>/Library/Application Support/Lesto</string>",
                      "<key>LESTO_CONFIG_FILE</key><string>/etc/lesto/config.env</string>",
                      "<key>LESTO_LOG_FILE</key><string>/Library/Logs/Lesto/server.log</string>",
                      "<key>PYTHONUNBUFFERED</key><string>1</string>"):
            with self.subTest(piece=piece):
                self.assertIn(piece, text)
        self.assertEqual(text.count("<key>"), 15)   # the ADR's keys, nothing more (no port, host, database)
        for word in ("PORT", "HOST", "DATABASE", "MIRROR", "PASSWORD"):
            self.assertNotIn(word, text)

    @unittest.skipUnless(platform.system() == "Darwin" and shutil.which("plutil"), "plutil is macOS only")
    def test_plist_parses_with_plutil(self):
        """The ADR's plist starts with a comment and has no XML declaration; launchd's parser (CoreFoundation,
        what plutil uses) must accept it as it is."""
        p = self.tmp / PLIST
        p.write_text(service.plist_text())
        r = subprocess.run(["plutil", "-lint", str(p)], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class Install(ServiceCase):
    """`install` writes the file, reloads, enables and starts; it is idempotent; `uninstall` undoes it."""

    def test_systemd_install_twice_then_uninstall_twice(self):
        path = self.systemd.path
        out = self.assert_ok(self.run_cmd("install", self.systemd), f"wrote {path}")
        self.assertIn("enabled and started", out)
        self.assertEqual(path.read_text(), service.unit_text())
        self.assertEqual(oct(path.stat().st_mode & 0o777), oct(0o644))
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [UNIT])   # no tmp file left
        self.assertEqual(self.recorded(), ["systemctl daemon-reload", f"systemctl enable {UNIT}",
                                           f"systemctl start {UNIT}"])
        # the same file again: not rewritten, not restarted (a running board stays up)
        before = path.stat()
        self.assert_ok(self.run_cmd("install", self.systemd), f"{path}: unchanged")
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.recorded(), ["systemctl daemon-reload", f"systemctl enable {UNIT}",
                                           f"systemctl start {UNIT}"])
        self.assert_ok(self.run_cmd("uninstall", self.systemd), f"removed {path}")
        self.assertFalse(path.exists())
        self.assertEqual(self.recorded(), [f"systemctl stop {UNIT}", f"systemctl disable {UNIT}",
                                           "systemctl daemon-reload"])
        self.assert_ok(self.run_cmd("uninstall", self.systemd), "nothing to do")
        self.assertEqual(self.recorded(), [])

    def test_launchd_install_twice_then_uninstall_twice(self):
        path, target = self.launchd.path, "system/com.lesto.server"
        self.assert_ok(self.run_cmd("install", self.launchd), f"wrote {path}")
        self.assertEqual(path.read_text(), service.plist_text())
        self.assertEqual(oct(path.stat().st_mode & 0o777), oct(0o644))
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [PLIST])
        self.assertEqual(self.recorded(), [f"launchctl enable {target}", f"launchctl print {target}",
                                           f"launchctl bootstrap system {path}"])
        self.assert_ok(self.run_cmd("install", self.launchd), f"{path}: unchanged")
        self.assertEqual(self.recorded(), [f"launchctl enable {target}", f"launchctl print {target}",
                                           f"launchctl kickstart {target}"])   # loaded: not bootstrapped again
        self.assert_ok(self.run_cmd("uninstall", self.launchd), f"removed {path}")
        self.assertFalse(path.exists())
        self.assertEqual(self.recorded(), [f"launchctl print {target}", f"launchctl bootout {target}",
                                           f"launchctl disable {target}"])
        self.assert_ok(self.run_cmd("uninstall", self.launchd), "nothing to do")
        self.assertEqual(self.recorded(), [])

    def test_a_file_with_the_marker_from_an_older_version_is_replaced_in_place(self):
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                old = backend.render().replace(f"lesto service {service.VERSION}", "lesto service 0.0.1")
                backend.service_dir.mkdir(parents=True, exist_ok=True)
                backend.path.write_text(old)
                self.assertTrue(backend.has_marker(old))
                self.assert_ok(self.run_cmd("install", backend), f"replaced {backend.path}")
                self.assertEqual(backend.path.read_text(), backend.render())
                calls = self.recorded()
                if name == "systemd":
                    self.assertEqual(calls, ["systemctl daemon-reload", f"systemctl enable {UNIT}",
                                             f"systemctl restart {UNIT}"])   # a changed unit is restarted
                else:
                    self.assertEqual(calls[-1], f"launchctl bootstrap system {backend.path}")

    def test_an_upgrade_replaces_a_unit_that_still_appends_to_the_log_and_reloads_systemd(self):
        """TKT-314: an install up to 0.6.10 has the marked unit with StandardOutput=append:. `lesto service
        install`, which install.sh runs on every upgrade, rewrites it, reloads systemd and restarts."""
        b = self.systemd
        old = (b.render().replace(f"lesto service {service.VERSION}", "lesto service 0.6.10")
               .replace("StandardOutput=journal", "StandardOutput=append:/var/log/lesto/server.log")
               .replace("StandardError=journal", "StandardError=append:/var/log/lesto/server.log"))
        self.assertEqual(old.count("append:"), 2)
        b.service_dir.mkdir(parents=True, exist_ok=True)
        b.path.write_text(old)
        self.assert_ok(self.run_cmd("install", b), f"replaced {b.path}")
        self.assertEqual(b.path.read_text(), service.unit_text())
        self.assertNotIn("append:", b.path.read_text())
        self.assertEqual(self.recorded(), ["systemctl daemon-reload", f"systemctl enable {UNIT}",
                                           f"systemctl restart {UNIT}"])
        # the same version written again by a build that still had append: (a pre-release) is replaced as well
        b.path.write_text(old.replace("lesto service 0.6.10", f"lesto service {service.VERSION}"))
        self.assert_ok(self.run_cmd("install", b), f"replaced {b.path}")
        self.assertNotIn("append:", b.path.read_text())
        self.assertEqual(self.recorded()[0], "systemctl daemon-reload")

    def test_a_failing_tool_is_exit_1_after_the_file_is_written(self):
        stub(self.stubs / "systemctl", f'echo "systemctl $*" >> "{self.calls}"\n'
             'case "$1" in enable) echo "Failed to enable unit: Access denied" >&2; exit 1 ;; esac\n')
        rc, out, err = self.run_cmd("install", self.systemd)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("systemctl enable lesto.service failed (exit 1): Failed to enable unit", err)
        self.assertTrue(self.systemd.path.is_file())
        self.assertEqual(self.recorded(), ["systemctl daemon-reload", f"systemctl enable {UNIT}"])

    def test_an_unwritable_service_dir_is_exit_1_and_nothing_runs(self):
        if os.geteuid() == 0:
            self.skipTest("root can write anywhere")
        self.systemd.service_dir.mkdir(parents=True)
        self.systemd.service_dir.chmod(0o500)
        self.addCleanup(self.systemd.service_dir.chmod, 0o700)
        rc, out, err = self.run_cmd("install", self.systemd)
        self.assertEqual(rc, 1, out + err)
        self.assertIn(f"cannot write {self.systemd.path}", err)
        self.assertEqual(self.recorded(), [])
        self.assertEqual(list(self.systemd.service_dir.iterdir()), [])


class MarkerGuard(ServiceCase):
    """A lesto.service / com.lesto.server.plist without our marker is refused (exit 2), named, and never replaced
    or removed, by install and uninstall alike (ADR-0013 §4; TKT-176's lesson)."""

    FOREIGN = {
        "systemd": "[Unit]\nDescription=someone else's lesto\n[Service]\nExecStart=/usr/bin/true\n",
        "launchd": '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
                   "<key>Label</key><string>com.lesto.server</string></dict></plist>\n",
    }

    def write_foreign(self, backend, text=None):
        backend.service_dir.mkdir(parents=True, exist_ok=True)
        text = text or self.FOREIGN[next(k for k, b in self.backends.items() if b is backend)]
        backend.path.write_text(text)
        return text

    def test_foreign_file_is_refused_by_install_and_uninstall(self):
        for name, backend in self.backends.items():
            text = self.write_foreign(backend)
            for command in ("install", "uninstall"):
                with self.subTest(backend=name, command=command):
                    err = self.assert_refused(self.run_cmd(command, backend), "refusing")
                    self.assertIn(str(backend.path), err)
                    self.assertIn("not written by lesto service", err)
                    self.assertEqual(backend.path.read_text(), text, "left exactly as it was")
                    self.assertEqual(self.recorded(), [], "nothing stopped, started or reloaded")

    def test_the_marker_must_be_first_and_name_an_install(self):
        unit = service.unit_text()
        self.assertTrue(self.systemd.has_marker(unit))
        self.assertEqual(self.systemd.unit_prefix(unit), "/opt/lesto")
        self.assertFalse(self.systemd.has_marker("\n" + unit))                       # not on the first line
        # another install's unit is ours to recognise (and to refuse to rewrite: VenvService); no path is not
        other = unit.replace("/opt/lesto (", "/opt/lesto-venv (", 1)
        self.assertTrue(self.systemd.has_marker(other))
        self.assertEqual(self.systemd.unit_prefix(other), "/opt/lesto-venv")
        self.assertFalse(self.systemd.has_marker(unit.replace("/opt/lesto (", "(", 1)))
        self.assertFalse(self.systemd.has_marker(unit.replace("/opt/lesto (", "opt/lesto (", 1)))
        self.assertEqual(self.launchd.unit_prefix(service.plist_text()), "/opt/lesto")
        self.assertFalse(self.systemd.has_marker(unit.replace("# lesto packaged", "; lesto packaged", 1)))
        plist = service.plist_text()
        self.assertTrue(self.launchd.has_marker(plist))
        self.assertFalse(self.launchd.has_marker(plist.replace("<!-- lesto packaged", "<!-- a lesto packaged", 1)))
        # a marker file's version does not matter: it is ours
        self.assertTrue(self.systemd.has_marker(unit.replace(service.VERSION, "9.9.9")))

    def test_a_checkout_style_unit_is_foreign(self):
        """bin/install-service's own header is not the marker: a checkout service is never a packaged one."""
        text = self.write_foreign(self.systemd, "# Lesto, written by bin/install-service. Settings belong in "
                                                "/x/data/config.env, not here.\n[Unit]\n")
        self.assert_refused(self.run_cmd("uninstall", self.systemd), "refusing")
        self.assertEqual(self.systemd.path.read_text(), text)

    def test_status_names_a_foreign_file_without_refusing(self):
        self.write_foreign(self.launchd)
        out = self.assert_ok(self.run_cmd("status", self.launchd, root=False))
        self.assertIn("not by lesto service", out)
        self.assertEqual(self.recorded(), [])


class LayoutGuard(ServiceCase):
    """TKT-271, for the zip: when its program or its account is missing the service file names things that do not
    exist, and systemd restarts it every 5 s for ever. install, start and restart refuse there, before anything is
    written or run; stop and uninstall still clean up. (Every other install is VenvService's, below.)"""

    def break_layout(self, how):
        if how == "no program":
            self.program.unlink()
            return f"there is no {self.program}"
        if how == "program not executable":
            self.program.chmod(0o644)
            return f"there is no {self.program}"
        self.account = False
        return "there is no '"

    def test_install_start_and_restart_are_refused_and_change_nothing(self):
        for how in ("no program", "program not executable", "no account"):
            for name in self.backends:
                self.setUp()    # a fresh layout and fresh backends for each combination
                backend = self.backends[name]
                problem = self.break_layout(how)
                for command in service.NEEDS_LAYOUT:
                    for root in (True, False):      # the same answer with and without sudo, never "must run as root"
                        with self.subTest(how=how, backend=name, command=command, root=root):
                            err = self.assert_refused(self.run_cmd(command, backend, root=root),
                                                      "refusing: the install at /opt/lesto is incomplete: ")
                            for want in (problem, "Nothing was changed.", "Run install.sh from the release zip again"):
                                self.assertIn(want, err)
                            self.assertNotIn("must run as root", err)
                            self.assertEqual(self.recorded(), [], "no tool call")
                            self.assertFalse(backend.service_dir.exists(), "nothing written")

    def test_the_account_named_in_the_refusal_is_the_one_in_the_service_file(self):
        self.account = False
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                err = self.assert_refused(self.run_cmd("install", backend), f"there is no '{backend.user}' account")
                self.assertIn({"systemd": "User=lesto\n", "launchd": "<string>_lesto</string>"}[name],
                              backend.render())
                self.assertIn(backend.user, ("lesto", "_lesto"))
                self.assertIn("account", err)

    def test_an_installed_unit_is_not_replaced_or_restarted(self):
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                self.assert_ok(self.run_cmd("install", backend))
                self.assert_ok(self.run_cmd("stop", backend))
                before = backend.path.read_text()
                backend.path.write_text(before.replace(service.VERSION, "0.0.1"))   # ours, from an older version
                older = backend.path.read_text()
                self.recorded()
                self.program.unlink()
                for command in service.NEEDS_LAYOUT:
                    self.assert_refused(self.run_cmd(command, backend), "is incomplete")
                self.assertEqual(backend.path.read_text(), older)
                self.assertEqual(self.recorded(), [])
                self.assertEqual([x.name for x in backend.service_dir.iterdir()], [backend.file_name])
                stub(self.program, "exit 0\n")

    def test_stop_and_uninstall_of_a_broken_zip_install_still_work(self):
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                self.assert_ok(self.run_cmd("install", backend))
                self.recorded()
                self.program.unlink()
                self.account = False
                self.assert_ok(self.run_cmd("stop", backend), "stopped")
                self.assert_ok(self.run_cmd("uninstall", backend), f"removed {backend.path}")
                self.assertFalse(backend.path.exists())
                self.assert_ok(self.run_cmd("uninstall", backend), "not installed, nothing to do")
                self.assert_ok(self.run_cmd("stop", backend), "not installed, nothing to do")
                stub(self.program, "exit 0\n")
                self.account = True

    def test_print_and_status_answer_and_status_says_what_it_is(self):
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                clean = self.assert_ok(self.run_cmd("status", backend, root=False))
                self.assertNotIn("note:", clean)
                self.assertEqual(len(clean.splitlines()), 6)
                self.program.unlink()
                self.assertEqual(self.assert_ok(self.run_cmd("print", backend, root=False)), backend.render())
                out = self.assert_ok(self.run_cmd("status", backend, root=False))
                self.assertEqual(out.splitlines()[:6], clean.splitlines())
                note = out.splitlines()[6]
                for want in ("note: this lesto", "cannot be the service", str(self.program), "install.sh"):
                    self.assertIn(want, note)
                self.assertNotIn("refusing", note)
                self.assertNotIn("Nothing was changed", note)
                self.assertEqual(self.recorded(), [])
                self.assertFalse(backend.service_dir.exists())
                stub(self.program, "exit 0\n")

    def test_real_backends_look_at_opt_lesto_and_the_passwd_database(self):
        for cls, user in ((service.Systemd, "lesto"), (service.Launchd, "_lesto")):
            with mock.patch.object(service.shutil, "which", return_value=None):
                b = cls(service_dir=self.tmp / "real")
            self.assertEqual(b.program, Path("/opt/lesto/bin/lesto"))
            self.assertEqual(b.install_kind.kind, "checkout", "this test run")
            self.assertEqual(b.user, user)
            with mock.patch.object(service, "account_exists", return_value=True) as lookup:
                self.assertTrue(b.has_account())
            lookup.assert_called_once_with(user)
        import pwd
        self.assertTrue(service.account_exists(pwd.getpwuid(os.getuid()).pw_name))
        self.assertFalse(service.account_exists("lesto-no-such-account-tkt271"))


class VenvCase(ServiceCase):
    """A venv that root made, on tests/layout_fakes.FakeMachine: a tree in the temp dir that a fake lstat presents
    as root's, with recorded account tools. `machine.calls` and the stub systemctl's log together are every action
    taken."""

    def setUp(self):
        super().setUp()
        self.machine = FakeMachine(self.tmp / "machine")
        self.prefix = str(self.machine.prefix)
        self.venv = self.backend()

    def backend(self, cls=service.Systemd, **host):
        h = self.machine.host(**host)
        tool = self.stubs / cls.tool_name
        b = cls(service_dir=self.tmp / "venv-units", tool=tool, config_file=self.config, host=h,
                paths=self.machine.paths, install=layout.detect(h))
        b.sleep = self.slept.append     # no test waits
        return b

    def actions(self):
        return [c[1][0] if c[0] == "run" else c[0] for c in self.machine.calls]


class VenvService(VenvCase):
    """TKT-310: a virtual environment that root made is the second install that can be a service (Linux)."""

    def test_the_unit_is_the_zips_but_for_three_lines(self):
        zip_lines = service.unit_text().splitlines()
        venv_lines = self.venv.render().splitlines()
        self.assertEqual(self.assert_ok(self.run_cmd("print", self.venv, root=False)), self.venv.render())
        only_zip = [l for l in zip_lines if l not in venv_lines]
        only_venv = [l for l in venv_lines if l not in zip_lines]
        self.assertEqual(only_zip, [
            f"# lesto packaged install: /opt/lesto (written by lesto service {service.VERSION}). Settings: "
            "/etc/lesto/config.env",
            "Documentation=file:///opt/lesto/docs/operating.md",
            "ExecStart=/opt/lesto/bin/lesto serve"])
        self.assertEqual(only_venv, [
            f"# lesto packaged install: {self.prefix} (written by lesto service {service.VERSION}). Settings: "
            "/etc/lesto/config.env",
            f"ExecStart={self.prefix}/bin/python3 -I -m lesto serve"])
        self.assertEqual(len(venv_lines), len(zip_lines) - 1)
        # same order: dropping the three lines from each leaves the same text
        self.assertEqual([l for l in zip_lines if l not in only_zip], [l for l in venv_lines if l not in only_venv])
        for line in ("User=lesto", "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
                     "ReadWritePaths=/var/lib/lesto /var/log/lesto", "Environment=LESTO_DATA_DIR=/var/lib/lesto"):
            self.assertIn(line, venv_lines)

    def test_the_zips_unit_is_what_it_was(self):
        self.assertEqual(service.unit_text(), adr_block("**The unit (Linux):**", "ini"))
        self.assertEqual(service.unit_text(install=layout.Install("zip", "/opt/lesto")), service.unit_text())
        self.assertEqual(self.systemd.render(), service.unit_text())

    def test_install_on_a_fresh_machine_checks_prepares_then_writes(self):
        out = self.assert_ok(self.run_cmd("install", self.venv), f"wrote {self.venv.path}")
        p = self.machine.paths
        self.assertEqual(self.actions(), ["groupadd", "useradd", "fchown", "fchown", "fchown", "python3"])
        self.assertEqual(self.recorded(), ["systemctl daemon-reload", f"systemctl enable {UNIT}",
                                           f"systemctl start {UNIT}", f"systemctl is-active {UNIT}",
                                           f"systemctl is-active {UNIT}"])
        self.assertEqual(self.slept, [service.SETTLE])
        self.assertEqual(self.venv.path.read_text(), self.venv.render())
        for want in ("created the account lesto", f"created {p.data_dir} (0750 lesto:lesto)", "enabled and started"):
            self.assertIn(want, out + "\n".join(self.machine.said))
        self.assertTrue(os.path.isdir(p.data_dir))
        # again: the account is tried by the check, nothing is created, the unit is unchanged
        del self.machine.calls[:], self.machine.said[:]
        self.assert_ok(self.run_cmd("install", self.backend()), "unchanged")
        self.assertEqual((self.actions(), self.machine.said), (["python3"], []))
        self.recorded()
        for command in ("restart", "stop", "start"):
            self.assert_ok(self.run_cmd(command, self.backend()), service.DONE[command])
        self.assert_ok(self.run_cmd("uninstall", self.backend()), f"removed {self.venv.path}")
        self.assertTrue(os.path.isdir(p.data_dir), "uninstall leaves the data and the account")

    def test_every_refusal_of_the_check_changes_nothing(self):
        def another_users(m):
            m.own(m.prefix, recursive=True)

        def writable_parent(m):
            (m.tmp / "opt").chmod(0o775)

        def writable_file(m):
            (m.site / "lesto" / "cli.py").chmod(0o666)

        def system_packages(m):
            (m.prefix / "pyvenv.cfg").write_text("include-system-site-packages = true\n")

        def unreadable(m):
            m.add_account()
            m.import_result = (1, "PermissionError: denied")

        cases = {"is owned by uid 1000 (alice), not root": another_users,
                 "is writable by group (mode 0775)": writable_parent,
                 "not owned by root or is writable by others": writable_file,
                 "also uses the system's packages": system_packages,
                 "the account 'lesto' cannot run": unreadable}
        for want, damage in cases.items():
            for command in service.ROOT_ONLY:
                with self.subTest(want=want, command=command):
                    self.setUp()
                    damage(self.machine)
                    err = self.assert_refused(self.run_cmd(command, self.venv), "refusing: ")
                    self.assertIn(want, err)
                    self.assertIn("Nothing was changed.", err)
                    self.assertEqual(self.recorded(), [], "no systemctl call")
                    self.assertEqual([a for a in self.actions() if a != "python3"], [], "no account, no chown")
                    self.assertFalse(self.venv.service_dir.exists(), "no unit written")
                    self.assertFalse(os.path.exists(self.machine.paths.conf_dir))
                    # stop gets the stop command, uninstall the removal; nobody who asked to stop is told to remove
                    removal = (f"To remove a unit without this lesto: sudo systemctl disable --now lesto.service; "
                               f"sudo rm {self.venv.path}; sudo systemctl daemon-reload")
                    stop = "To stop the service without this lesto: sudo systemctl stop lesto.service"
                    self.assertEqual(removal in err, command == "uninstall")
                    self.assertEqual(err.strip().endswith(stop), command == "stop")
                    self.assertEqual("without this lesto" in err, command in ("stop", "uninstall"))

    def test_a_pipx_user_hears_it_without_sudo_and_a_good_venv_is_sent_to_sudo(self):
        for command in service.NEEDS_LAYOUT:
            with self.subTest(command=command):
                self.assert_refused(self.run_cmd(command, self.venv, root=False),
                                    f"must run as root (sudo lesto service {command})")
        self.machine.own(self.machine.prefix, recursive=True)
        for command in service.NEEDS_LAYOUT:
            with self.subTest(command=command, owner="alice"):
                err = self.assert_refused(self.run_cmd(command, self.venv, root=False), "is owned by uid 1000")
                self.assertIn("pipx and pip --user installs under a home directory cannot be a service", err)
                self.assertNotIn("must run as root", err)
        for command in ("stop", "uninstall"):
            self.assert_refused(self.run_cmd(command, self.venv, root=False), "must run as root")
        self.assertEqual((self.machine.calls, self.recorded()), ([], []))

    def test_other_installs_are_refused(self):
        cases = {"the system Python": (dict(prefix="/usr", base_prefix="/usr"), "which is not a virtual environment"),
                 "a checkout": (dict(checkout=True), "runs from a checkout")}
        for name, (over, want) in cases.items():
            for command in service.ROOT_ONLY:
                for root in (True, False):
                    if command in ("stop", "uninstall") and not root:
                        continue
                    with self.subTest(name, command=command, root=root):
                        self.assert_refused(self.run_cmd(command, self.backend(**over), root=root), want)
                        self.assertEqual((self.machine.calls, self.recorded()), ([], []))
        err = self.assert_refused(self.run_cmd("install", self.backend(checkout=True)), "runs from a checkout")
        self.assertIn("bin/setup, then bin/install-service", err)
        self.assertLess(err.index("bin/setup"), err.index("bin/install-service"))

    def test_a_root_owned_database_file_stops_install_before_the_unit(self):
        p = self.machine.paths
        self.assert_ok(self.run_cmd("install", self.venv))
        self.assert_ok(self.run_cmd("uninstall", self.backend()))
        self.recorded()
        Path(p.data_dir, "lesto.db").write_text("")
        self.machine.own(Path(p.data_dir) / "lesto.db", uid=0)
        err = self.assert_refused(self.run_cmd("install", self.backend()), "does not belong to the account 'lesto'")
        self.assertIn(f"sudo chown -R lesto:lesto {p.data_dir} {p.log_dir}", err)
        self.assertEqual(self.recorded(), [], "no systemctl call")
        self.assertFalse(self.venv.path.exists(), "no unit written")

    def test_a_venv_is_no_service_on_macos(self):
        mac = self.backend(service.Launchd)
        for command in service.NEEDS_LAYOUT:
            self.assert_refused(self.run_cmd(command, mac), "supported on Linux with systemd only")
        err = self.assert_refused(self.run_cmd("stop", mac), "supported on Linux")
        self.assertTrue(err.strip().endswith("To stop the service without this lesto: sudo launchctl bootout "
                                             "system/com.lesto.server"), err)
        err = self.assert_refused(self.run_cmd("uninstall", mac), "supported on Linux")
        self.assertIn(f"To remove a unit without this lesto: sudo launchctl bootout system/com.lesto.server; sudo rm "
                      f"{mac.path}", err)
        self.assertEqual(self.assert_ok(self.run_cmd("print", mac, root=False)), service.plist_text())
        self.assertEqual((self.machine.calls, self.recorded()), ([], []))

    def test_a_missing_account_tool_is_refused_before_the_unit_is_written(self):
        self.machine.tools.pop("useradd")
        self.assert_refused(self.run_cmd("install", self.venv), "useradd was not found")
        self.assertEqual((self.machine.calls, self.recorded()), ([], []))
        self.assertFalse(self.venv.service_dir.exists())

    def test_a_venv_the_new_account_cannot_read_gets_no_unit(self):
        self.machine.import_result = (1, "PermissionError: denied")
        rc, out, err = self.run_cmd("install", self.venv)
        self.assertEqual(rc, 2, out + err)
        self.assertIn("the account 'lesto' cannot run", err)
        self.assertIn("The account and the directories above were created; no service was installed.", err)
        self.assertEqual(self.recorded(), [])
        self.assertFalse(self.venv.path.exists())

    def test_a_failing_useradd_is_exit_1_and_no_unit(self):
        self.machine.tool_exit["useradd"] = 9
        rc, out, err = self.run_cmd("install", self.venv)
        self.assertEqual(rc, 1, out + err)
        self.assertIn("useradd", err)
        self.assertEqual(self.recorded(), [])
        self.assertFalse(self.venv.path.exists())

    def test_one_route_never_rewrites_the_others_unit(self):
        self.venv.service_dir.mkdir(parents=True)
        zip_unit = service.unit_text()
        self.venv.path.write_text(zip_unit)
        err = self.assert_refused(self.run_cmd("install", self.venv),
                                  f"refusing: {self.venv.path} belongs to the install at /opt/lesto (zip); run "
                                  "`sudo lesto service uninstall` from it first. Data in "
                                  f"{self.machine.paths.data_dir} is kept and the new install reuses it.")
        self.assertNotIn("\n", err.strip())
        self.assertEqual(self.venv.path.read_text(), zip_unit)
        self.assertEqual((self.actions(), self.recorded()), ([], []), "no account, no chown, no systemctl")
        # and the zip's lesto, finding a venv's unit
        as_zip = service.Systemd(service_dir=self.venv.service_dir, tool=self.stubs / "systemctl",
                                 config_file=self.config, **self.layout)
        self.venv.path.write_text(self.venv.render())
        self.assert_refused(self.run_cmd("install", as_zip), f"belongs to the install at {self.prefix} (pip)")
        self.assertEqual(self.venv.path.read_text(), self.venv.render())
        # a venv at another path is another install too
        self.venv.path.write_text(self.venv.render().replace(self.prefix, "/srv/other-venv", 1))
        self.assert_refused(self.run_cmd("install", self.venv), "belongs to the install at /srv/other-venv (pip)")
        self.assertEqual(self.recorded(), [])

    def test_uninstall_removes_a_marked_unit_whatever_install_it_names(self):
        self.venv.service_dir.mkdir(parents=True)
        self.venv.path.write_text(service.unit_text())      # the zip's, e.g. after /opt/lesto was removed
        self.assert_ok(self.run_cmd("uninstall", self.venv), f"removed {self.venv.path}")
        self.assertFalse(self.venv.path.exists())

    def test_a_foreign_file_is_still_refused(self):
        self.venv.service_dir.mkdir(parents=True)
        self.venv.path.write_text("[Unit]\nDescription=someone else's\n")
        for command in ("install", "uninstall"):
            self.assert_refused(self.run_cmd(command, self.venv), "not written by lesto service")
        self.assertEqual((self.actions(), self.recorded()), ([], []))

    def test_status_says_whether_the_unit_is_this_versions(self):
        out = self.assert_ok(self.run_cmd("status", self.venv, root=False))
        self.assertNotIn("unit:", out)
        self.assertNotIn("note:", out)
        self.assert_ok(self.run_cmd("install", self.venv))
        self.assertEqual(self.assert_ok(self.run_cmd("status", self.venv, root=False)).splitlines()[6],
                         "unit: matches this version")
        self.venv.path.write_text(self.venv.render().replace(service.VERSION, "0.0.1"))
        self.assertEqual(self.assert_ok(self.run_cmd("status", self.venv, root=False)).splitlines()[6],
                         "unit: differs from this version's (run: sudo lesto service install)")
        self.venv.path.write_text(service.unit_text())
        self.assertEqual(self.assert_ok(self.run_cmd("status", self.venv, root=False)).splitlines()[6],
                         "unit: belongs to the install at /opt/lesto, not to this lesto")

    def test_status_of_an_install_that_cannot_be_a_service_says_why(self):
        self.machine.own(self.machine.prefix, recursive=True)
        before = len(self.machine.calls)
        note = self.assert_ok(self.run_cmd("status", self.venv, root=False)).splitlines()[-1]
        for want in ("note: this lesto", "cannot be the service", "is owned by uid 1000 (alice), not root"):
            self.assertIn(want, note)
        self.assertNotIn("refusing", note)
        self.assertEqual(len(self.machine.calls), before, "status looks, it runs nothing")

    def test_the_docs_say_which_installs_can_be_a_service(self):
        places = {"README.md": "can also be the server of a team", "docs/reference.md": "- **A service from pip:**",
                  "docs/operating.md": "### Server from pip", "packaging/INSTALL.md": "Server from pip",
                  "lesto/cli.py": "a virtual environment made by"}
        for name, want in places.items():
            with self.subTest(place=name):
                text = (ROOT / name).read_text()
                self.assertIn(want, text)
                self.assertNotIn("works only on an install made by", text)
        section = (ROOT / "docs" / "operating.md").read_text()
        section = section[section.index("### Server from pip"):]
        section = section[:section.index("\n### ")]
        for want in ("sudo python3 -m venv /opt/lesto-venv", "sudo /opt/lesto-venv/bin/pip install lesto",
                     "sudo ln -s /opt/lesto-venv/bin/lesto /usr/local/bin/lesto", "sudo lesto setup\n",
                     "sudo lesto service install", "sudo lesto setup --first-admin", "python3-venv",
                     "sudo /opt/lesto-venv/bin/pip install -U lesto && sudo lesto service restart",
                     "sudo lesto service uninstall", "sudo rm -rf /opt/lesto-venv /usr/local/bin/lesto",
                     "pipx", "ACL", "lesto snapshot", "lesto=="):
            self.assertIn(want, section)
        # the order an operator types them in
        order = ["sudo python3 -m venv", "bin/pip install lesto", "sudo ln -s", "sudo lesto setup\n",
                 "sudo lesto service install", "sudo lesto setup --first-admin"]
        self.assertEqual(sorted(order, key=section.index), order)


class InstallLooksWhetherItStaysUp(VenvCase):
    """TKT-334: `lesto service install` from a venv said "enabled and started" while the unit crash-looped (a venv
    without lesto/__main__.py). It now asks `systemctl is-active` twice, 2 s apart, and says so with exit 1 when
    the unit is not up. Nothing is undone and nothing is tried again: the pip route has no rollback."""

    PROOF = ("It answered systemd, not the board yet: `lesto service status`, or the board's health URL, tells you "
             "it serves (a port already in use shows up after up to 60 s).")

    def install(self, *answers):
        self.answers.write_text("".join(a + "\n" for a in answers))
        result = self.run_cmd("install", self.venv)
        calls = self.recorded()
        self.assertEqual(calls[:3], ["systemctl daemon-reload", f"systemctl enable {UNIT}",
                                     f"systemctl start {UNIT}"])
        return result, calls[3:]

    def assert_not_running(self, result, when, state):
        rc, out, err = result
        self.assertEqual(rc, 1, out + err)
        self.assertNotIn("enabled and started", out + err)
        self.assertNotIn("not the board yet", out + err)
        self.assertIn(f"wrote {self.venv.path}", out)
        self.assertEqual(err.strip(), f"lesto service install: {UNIT}: enabled; started, but NOT running {when} "
                                      f"(systemd says: {state}): see `journalctl -u {UNIT}` and "
                                      f"{self.machine.paths.log_file}")
        # no rollback: the unit stays written (and enabled), for the operator to look at
        self.assertEqual(self.venv.path.read_text(), self.venv.render())

    def test_the_real_command_really_waits(self):
        """Every test here passes its own sleep; the one an operator gets is time.sleep, for 2 seconds."""
        real = service.Systemd(service_dir=self.tmp / "real-units", tool=self.stubs / "systemctl",
                               config_file=self.config, **self.layout)
        self.assertIs(real.sleep, service.time.sleep)
        self.assertIs(service.time.sleep, __import__("time").sleep)
        self.assertEqual(service.SETTLE, 2)

    def test_active_both_times_is_started(self):
        result, looks = self.install("active", "active")
        out = self.assert_ok(result)
        # then what the settings file means for who gets in (TKT-340, AccessAfterInstall): here there is none
        self.assertEqual(out.strip().splitlines()[-6:-4], [f"{UNIT}: enabled and started", self.PROOF])
        self.assertEqual(out.strip().splitlines()[-4], service.NO_SETTINGS_BLOCK.format(
            config=self.config, port=7777).splitlines()[0])
        self.assertEqual(looks, [f"systemctl is-active {UNIT}"] * 2)
        self.assertEqual(self.slept, [2])

    def test_a_unit_that_dies_after_its_start(self):
        for state in ("activating", "failed", "inactive"):
            with self.subTest(second=state):
                del self.slept[:]
                result, looks = self.install("active", state)
                self.assert_not_running(result, "2 s later", state)
                self.assertEqual(looks, [f"systemctl is-active {UNIT}"] * 2, "two looks, no retry, no stop")
                self.assertEqual(self.slept, [2])
                self.venv.path.unlink()

    def test_a_unit_that_is_not_up_at_the_first_look(self):
        for state in ("activating", "failed", "inactive"):
            with self.subTest(first=state):
                result, looks = self.install(state, "active")
                self.assert_not_running(result, "right after the start", state)
                self.assertEqual(looks, [f"systemctl is-active {UNIT}"])
                self.assertEqual(self.slept, [], "nothing to wait for")
                self.venv.path.unlink()
                self.answers.unlink()

    def test_activating_then_failed(self):
        """A crash loop as systemd shows it: restarting, then given up."""
        result, _looks = self.install("active", "activating", "failed")
        self.assert_not_running(result, "2 s later", "activating")
        self.assertEqual(self.answers.read_text(), "failed\n", "the third answer was never asked for")

    def test_an_unchanged_unit_and_a_replaced_one_are_looked_at_too(self):
        self.assert_ok(self.install("active", "active")[0])
        result, looks = self.install("active", "failed")                # unchanged: start, then the two looks
        self.assertEqual(result[0], 1, result)
        self.assertIn("NOT running 2 s later", result[2])
        self.venv.path.write_text(self.venv.render().replace("RestartSec=5", "RestartSec=6"))
        self.answers.write_text("active\nfailed\n")
        rc, out, err = self.run_cmd("install", self.backend())
        self.assertEqual((rc, self.recorded()[2:]), (1, [f"systemctl restart {UNIT}"]
                                                     + [f"systemctl is-active {UNIT}"] * 2), out + err)

    def test_the_zip_and_macos_are_as_before(self):
        """install.sh waits for the health answer and rolls back itself, and needs exit 0 from here to get there;
        the ruling leaves macOS (zip only) unchanged."""
        self.answers.write_text("failed\nfailed\n")
        out = self.assert_ok(self.run_cmd("install", self.systemd), "enabled and started")
        self.assertEqual(self.recorded(), ["systemctl daemon-reload", f"systemctl enable {UNIT}",
                                           f"systemctl start {UNIT}"])
        self.assertNotIn("not the board yet", out)
        out = self.assert_ok(self.run_cmd("install", self.launchd), "enabled and started")
        self.assertNotIn("NOT running", out)
        self.assertNotIn("not the board yet", out)
        self.assertEqual(self.slept, [])


class AccessAfterInstall(VenvCase):
    """TKT-340: `sudo lesto service install` from a venv with no /etc/lesto/config.env started an open board. The
    server now requires accounts when its settings file is missing (tests/test_public_url.py), and `install` says
    what the file means for who gets in, after "enabled and started": never a refusal, exit 0."""

    NO_FILE = ("No {config}: Lesto requires accounts and shows only its login page, on port 7777.\n"
               "To choose the port and database: `sudo lesto service stop`, `sudo lesto setup`, "
               "`sudo lesto service start`\n"
               "(the wizard does not run beside a running server). Then `sudo lesto setup --first-admin`;\n"
               "programs on this machine need `sudo lesto token create admin --scope admin --local`.\n")
    OPEN = ("WARNING: {config} has no LESTO_AUTH=accounts line: while the board has no user it is open\n"
            "without a login to everything that reaches its port, a proxy included.\n"
            "To require accounts: set LESTO_AUTH=accounts in it (change a LESTO_AUTH line that is there: the first\n"
            "one counts), `sudo lesto service restart`, then `sudo lesto setup --first-admin`.\n")

    def install(self, text=None, backend=None):
        if text is not None:
            self.config.parent.mkdir(parents=True, exist_ok=True)
            self.config.write_text(text)
        out = self.assert_ok(self.run_cmd("install", backend or self.backend()), "enabled and started")
        self.assertIn("lesto.service: enabled and started\nIt answered systemd, not the board yet", out)
        return out.split("(a port already in use shows up after up to 60 s).\n", 1)[1]

    def test_no_settings_file(self):
        self.assertFalse(self.config.exists())
        self.assertEqual(self.install(), self.NO_FILE.format(config=self.config))
        self.assertEqual(self.install(), self.NO_FILE.format(config=self.config), "an unchanged unit says it again")
        self.assertFalse(self.config.exists(), "install writes no settings file")
        self.config.parent.mkdir(parents=True)
        self.config.mkdir()     # not a file: the server loads nothing from it either
        self.assertEqual(self.install(), self.NO_FILE.format(config=self.config))

    def test_the_port_named_is_the_servers_own_default(self):
        source = (ROOT / "server.py").read_text()
        self.assertIn(f'PORT = int(env("PORT", "{service.NO_FILE_PORT}"))', source)

    def test_the_wizard_is_named_with_the_stop_it_needs(self):
        """`lesto setup` refuses while the server holds its lock, and the service was just started."""
        wizard = (ROOT / "lesto" / "setup.py").read_text()
        self.assertIn("Stop the service \"\n", wizard)
        self.assertIn("first (sudo lesto service stop), then run the wizard again", wizard)
        block = service.NO_SETTINGS_BLOCK
        order = ["sudo lesto service stop", "sudo lesto setup`", "sudo lesto service start",
                 "sudo lesto setup --first-admin", "sudo lesto token create admin --scope admin --local"]
        self.assertEqual(sorted(order, key=block.index), order)

    def test_a_settings_file_that_leaves_the_board_open(self):
        for text in ("", "LESTO_PORT=7654\n", "# LESTO_AUTH=accounts\nLESTO_PORT=7654\n", "LESTO_AUTH=none\n",
                     "LESTO_AUTH=\nLESTO_AUTH=accounts\n",                 # the first line of a key wins
                     "LESTO_AUTH=none\nBATON_AUTH=accounts\n",             # the newest prefix wins
                     "LESTO_REQUIRE_TOKEN=0\n", "LESTO_HOST=127.0.0.1\n", "LESTO_HOST=localhost\n",
                     "LESTO_HOST=127.0.0.1\nLESTO_HOST=0.0.0.0\n",         # the first line is the bind
                     "LESTO_PUBLIC_URL=https://box.tail0a1b2c.ts.net\n", "LESTO_PUBLIC_URL=http://localhost:7654\n"):
            with self.subTest(text=text):
                self.assertEqual(self.install(text), self.OPEN.format(config=self.config))
        self.assertEqual(self.config.read_text(), "LESTO_PUBLIC_URL=http://localhost:7654\n", "never rewritten")

    def test_the_warning_is_true_of_the_server(self):
        """Each kind of file, given to server.py itself as the unit gives it: open where `install` warns, closed
        where it says nothing."""
        import harness
        for text, opens in (("LESTO_STUCK_DAYS=5\n", True), ("LESTO_AUTH=\nLESTO_AUTH=accounts\n", True),
                            ("LESTO_AUTH=none\nBATON_AUTH=accounts\n", True),
                            ("LESTO_AUTH=accounts\nLESTO_AUTH=none\n", False), ("LESTO_REQUIRE_TOKEN=1\n", False),
                            ("LESTO_PUBLIC_URL=lesto.example.com\n", False)):
            with self.subTest(text=text):
                warned = self.install(text) != ""
                work = self.tmp / "server"
                work.mkdir(exist_ok=True)
                mod = harness.load_server_module(work, LESTO_CONFIG_FILE=str(self.config))
                self.assertEqual((warned, not mod.TOKENS_REQUIRED), (opens, opens))

    def test_a_settings_file_that_requires_accounts_says_neither(self):
        for text in ("LESTO_AUTH=accounts\n", "LESTO_AUTH=accounts\nLESTO_AUTH=none\n", "BATON_AUTH=accounts\n",
                     "TICKETING_AUTH=accounts\n", "LESTO_AUTH=whatever\n", "LESTO_REQUIRE_TOKEN=1\n",
                     "LESTO_AUTH=none\nLESTO_REQUIRE_TOKEN=yes\n", "LESTO_PUBLIC_URL=https://lesto.example.com\n",
                     "LESTO_PUBLIC_URL=lesto.example.com\n",               # unreadable: treated as public
                     "LESTO_HOST=0.0.0.0\nLESTO_ALLOW_REMOTE=1\n",         # a network bind requires accounts
                     "LESTO_HOST=0.0.0.0\nLESTO_HOST=127.0.0.1\nLESTO_ALLOW_REMOTE=1\n"):
            with self.subTest(text=text):
                self.assertEqual(self.install(text), "")

    def test_a_settings_file_that_cannot_be_read_says_neither(self):
        self.assertEqual(self.install("LESTO_PORT=7654\n"), self.OPEN.format(config=self.config))
        self.config.write_bytes(b"LESTO_PORT=7654\n\xff\xfe\n")
        self.assertEqual(self.install(), "")

    def test_the_wording_is_one_text_with_the_server(self):
        """`status` repeats the line the server logs; both name `sudo lesto setup`."""
        source = (ROOT / "server.py").read_text()
        self.assertIn('f"no settings file at {CONFIG_FILE}: accounts are required until `sudo lesto setup` has '
                      'written one")', source)
        self.assertEqual(service.NO_SETTINGS.format(config="/etc/lesto/config.env"),
                         "no settings file at /etc/lesto/config.env: accounts are required until `sudo lesto setup` "
                         "has written one")

    def test_a_failed_start_says_nothing_about_access(self):
        self.answers.write_text("active\nfailed\n")
        rc, out, err = self.run_cmd("install", self.venv)
        self.assertEqual(rc, 1, out + err)
        self.assertNotIn("requires accounts", out + err)

    def test_the_zip_and_macos_say_nothing_new(self):
        """install.sh runs the wizard before it installs the service and says these things itself; its output and
        tests/test_installer.py are unchanged."""
        for backend in (self.systemd, self.launchd):
            for text in (None, "LESTO_PORT=7654\n"):
                with self.subTest(backend=backend.name, text=text):
                    if text is not None:
                        self.config.parent.mkdir(parents=True, exist_ok=True)
                        self.config.write_text(text)
                    out = self.assert_ok(self.run_cmd("install", backend), "enabled and started")
                    self.assertEqual(out.strip().splitlines()[-1], f"{backend.name}: enabled and started")
            self.config.unlink()

    def test_start_and_restart_say_nothing_new(self):
        self.install()
        for command in ("restart", "stop", "start"):
            out = self.assert_ok(self.run_cmd(command, self.backend()))
            self.assertEqual(out, f"{UNIT}: {service.DONE[command]}\n")

    def test_status_repeats_the_servers_line_while_the_file_is_missing(self):
        line = f"access: no settings file at {self.config}: accounts are required until `sudo lesto setup` has written one"
        self.assertNotIn("access:", self.assert_ok(self.run_cmd("status", self.backend(), root=False)),
                         "nothing is installed: there is no service to speak of")
        self.install()
        lines = self.assert_ok(self.run_cmd("status", self.backend(), root=False)).splitlines()
        self.assertEqual(lines[-2:], ["unit: matches this version", line])
        self.assertEqual(lines[2:4], ["port: 7777 (the server's default: no settings file)",
                                      "board: http://127.0.0.1:7777/"], "the status agrees with its own access line")
        self.install("LESTO_PORT=7654\n")
        self.assertNotIn("access:", self.assert_ok(self.run_cmd("status", self.backend(), root=False)))
        # the zip's service and the macOS one run the same server: status says it for them too
        self.config.unlink()
        for backend in (self.systemd, self.launchd):
            with self.subTest(backend=backend.name):
                self.assert_ok(self.run_cmd("install", backend))
                self.assertEqual(self.assert_ok(self.run_cmd("status", backend, root=False)).splitlines()[-1], line)


class UnreadablePackages(VenvCase):
    """TKT-334: pip run by root under umask 077 leaves files the service account cannot read; `install` refuses
    before the unit is written, with the command that mends it (the check itself: tests/test_layout.py)."""

    def setUp(self):
        super().setUp()
        self.closed = self.machine.site / "psycopg"
        self.closed.mkdir()
        self.closed.chmod(0o755)    # explicit modes: this process's umask may be 077 by now
        (self.closed / "__init__.py").write_text("")
        (self.closed / "__init__.py").chmod(0o644)

    def assert_no_unit(self, result, *wants):
        rc, out, err = result
        self.assertEqual(rc, 2, out + err)
        for want in wants:
            self.assertIn(want, err)
        self.assertEqual(self.recorded(), [], "no systemctl")
        self.assertFalse(self.venv.path.exists())

    def test_an_unreadable_file_on_an_installed_server(self):
        self.assert_ok(self.run_cmd("install", self.venv))
        self.assert_ok(self.run_cmd("uninstall", self.backend()))
        self.recorded()
        del self.machine.calls[:]
        (self.closed / "__init__.py").chmod(0o600)
        self.venv = self.backend()
        self.assert_no_unit(self.run_cmd("install", self.venv),
                            f"refusing: the account 'lesto' cannot read 1 file or directory under "
                            f"{self.prefix}, for example {self.closed / '__init__.py'}.",
                            f"Fix: sudo chmod -R go+rX {self.prefix}. Nothing was changed.")
        self.assertEqual(self.machine.calls, [], "nothing ran: no import test, no account tool")

    def test_only_install_asks_it_a_running_service_is_restarted_stopped_and_removed_all_the_same(self):
        """The architect's review: a stray unreadable file must not stand between an operator and a restart."""
        self.assert_ok(self.run_cmd("install", self.venv))
        self.recorded()
        (self.closed / "__init__.py").chmod(0o600)
        for command in ("restart", "stop", "start"):
            with self.subTest(command=command):
                del self.machine.calls[:]
                self.assert_ok(self.run_cmd(command, self.backend()), service.DONE[command])
                self.assertEqual(self.recorded(), [f"systemctl {command} {UNIT}"])
                self.assertEqual(self.actions(), ["python3"], "the import test as the account still runs")
        self.assert_ok(self.run_cmd("uninstall", self.backend()), f"removed {self.venv.path}")
        # the import test still refuses a real failure
        self.venv.service_dir.mkdir(exist_ok=True)
        self.venv.path.write_text(self.venv.render())
        self.machine.import_result = (1, "PermissionError: denied")
        rc, _out, err = self.run_cmd("restart", self.backend())
        self.assertEqual(rc, 2, err)
        self.assertIn("the account 'lesto' cannot run", err)
        self.assertNotIn("cannot read", err)

    def test_an_unreadable_directory_on_a_fresh_machine(self):
        self.closed.chmod(0o700)
        self.addCleanup(self.closed.chmod, 0o755)
        self.assert_no_unit(self.run_cmd("install", self.venv),
                            f"cannot read 1 file or directory under {self.prefix}, for example {self.closed}.",
                            "The account and the directories above were created; no service was installed.")
        self.assertEqual(self.actions(), ["groupadd", "useradd", "fchown", "fchown", "fchown"])


class UninstallSaysWhatStays(VenvCase):
    """TKT-334: `uninstall` removes the unit only, and said nothing about the rest."""

    def kept_line(self, out):
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertTrue(lines[0].startswith(f"removed {self.venv.path}; {UNIT} stopped and disabled"), out)
        return lines[1]

    def test_a_venvs_uninstall_names_every_path_the_account_and_the_program(self):
        self.assert_ok(self.run_cmd("install", self.venv))
        p = self.machine.paths
        line = self.kept_line(self.assert_ok(self.run_cmd("uninstall", self.backend())))
        self.assertEqual(line, f"Kept: {p.data_dir} (data), {p.conf_dir} (settings), {p.log_dir}, the account "
                               f"'lesto', and {self.prefix} (the program). To go back to a server: sudo lesto "
                               "service install (a venv) or install.sh from the release zip.")
        for kept in (p.data_dir, p.conf_dir, p.log_dir):
            self.assertTrue(os.path.isdir(kept), kept)
        self.assertIn("lesto", self.machine.accounts)
        # nothing to remove: nothing is claimed
        out = self.assert_ok(self.run_cmd("uninstall", self.backend()), "nothing to do")
        self.assertNotIn("Kept", out)

    def test_the_program_named_is_the_units_not_the_callers(self):
        self.venv.service_dir.mkdir(parents=True)
        self.venv.path.write_text(service.unit_text())      # the zip's unit, removed by a venv's lesto
        line = self.kept_line(self.assert_ok(self.run_cmd("uninstall", self.venv)))
        self.assertIn("and /opt/lesto (the program)", line)
        self.assertNotIn(self.prefix, line)

    def test_a_prefix_that_is_not_a_plain_path_is_not_printed(self):
        """The prefix comes from the unit file. Only the characters a unit's ExecStart carries reach the terminal."""
        self.venv.service_dir.mkdir(parents=True)
        for odd in ("/opt/x\x1b[31mred", "/opt/with;semi", "/opt/q\"uote", "/opt/tab\there"):
            with self.subTest(prefix=odd):
                self.venv.path.write_text(self.venv.render().replace(self.prefix, odd, 1))
                line = self.kept_line(self.assert_ok(self.run_cmd("uninstall", self.venv)))
                self.assertIn("the account 'lesto', and the program's folder. To go back", line)
                self.assertNotIn(odd, line)
                self.assertNotIn("\x1b", line)

    def test_the_zips_uninstall_on_linux_has_the_real_paths(self):
        self.assert_ok(self.run_cmd("install", self.systemd))
        out = self.assert_ok(self.run_cmd("uninstall", self.systemd))
        for want in ("Kept: /var/lib/lesto (data), /etc/lesto (settings), /var/log/lesto, the account 'lesto', and "
                     "/opt/lesto (the program)",):
            self.assertIn(want, out)
        self.assertEqual((layout.PATHS.data_dir, layout.PATHS.conf_dir, layout.PATHS.log_dir, layout.PATHS.user),
                         ("/var/lib/lesto", "/etc/lesto", "/var/log/lesto", "lesto"))

    def test_macos_is_as_before(self):
        self.assert_ok(self.run_cmd("install", self.launchd))
        out = self.assert_ok(self.run_cmd("uninstall", self.launchd))
        self.assertEqual(out.strip().splitlines(), [f"removed {self.launchd.path}; com.lesto.server stopped and "
                                                    "disabled"])


class RootOnly(ServiceCase):
    def test_non_root_is_refused_with_one_line_before_anything_runs(self):
        for name, backend in self.backends.items():
            for command in service.ROOT_ONLY:
                with self.subTest(backend=name, command=command):
                    err = self.assert_refused(self.run_cmd(command, backend, root=False), "must run as root")
                    self.assertIn(f"sudo lesto service {command}", err)
                    self.assertEqual(self.recorded(), [])
                    self.assertFalse(backend.service_dir.exists())

    def test_print_and_status_work_for_any_user(self):
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                self.assert_ok(self.run_cmd("print", backend, root=False))
                self.assert_ok(self.run_cmd("status", backend, root=False), "not installed")


class StartStopRestart(ServiceCase):
    def test_systemd_verbs(self):
        self.assert_ok(self.run_cmd("install", self.systemd))
        self.recorded()
        for command, calls in (("stop", [f"systemctl stop {UNIT}"]), ("start", [f"systemctl start {UNIT}"]),
                               ("restart", [f"systemctl restart {UNIT}"])):
            with self.subTest(command=command):
                self.assert_ok(self.run_cmd(command, self.systemd), f"{UNIT}: {service.DONE[command]}")
                self.assertEqual(self.recorded(), calls)

    def test_launchd_verbs(self):
        target, path = "system/com.lesto.server", self.launchd.path
        self.assert_ok(self.run_cmd("install", self.launchd))
        self.recorded()
        self.assert_ok(self.run_cmd("stop", self.launchd), "stopped")
        self.assertEqual(self.recorded(), [f"launchctl print {target}", f"launchctl bootout {target}"])
        self.assert_ok(self.run_cmd("stop", self.launchd), "stopped")      # already unloaded: no bootout
        self.assertEqual(self.recorded(), [f"launchctl print {target}"])
        self.assert_ok(self.run_cmd("start", self.launchd), "started")
        self.assertEqual(self.recorded(), [f"launchctl print {target}", f"launchctl bootstrap system {path}"])
        self.assert_ok(self.run_cmd("restart", self.launchd), "restarted")
        self.assertEqual(self.recorded(), [f"launchctl print {target}", f"launchctl bootout {target}",
                                           f"launchctl bootstrap system {path}"])

    def test_without_a_service_file(self):
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                self.assert_refused(self.run_cmd("start", backend), "is not installed")
                for command in ("stop", "restart"):
                    self.assert_ok(self.run_cmd(command, backend), "not installed, nothing to do")
                self.assertEqual(self.recorded(), [])


class Status(ServiceCase):
    def test_status_lines(self):
        for name, backend in self.backends.items():
            with self.subTest(backend=name, state="not installed"):
                out = self.assert_ok(self.run_cmd("status", backend, root=False))
                lines = out.splitlines()
                self.assertEqual(lines[0], f"lesto {service.VERSION}")
                self.assertEqual(lines[1], f"service: {backend.name} ({backend.path}): not installed")
                # no settings file: the server's own default port, never the wizard's 7654 (TKT-340)
                self.assertEqual(lines[2], "port: 7777 (the server's default: no settings file)")
                self.assertEqual(lines[3], "board: http://127.0.0.1:7777/")
                self.assertEqual(lines[4], f"log: {backend.log_file}")
                self.assertEqual(self.recorded(), [], "no tool call for a missing file")
            self.assert_ok(self.run_cmd("install", backend))
            self.recorded()
            with self.subTest(backend=name, state="running"):
                out = self.assert_ok(self.run_cmd("status", backend, root=False))
                self.assertIn(f"service: {backend.name} ({backend.path}): running\n", out)
                self.assertEqual(self.recorded(), [f"systemctl is-active --quiet {UNIT}" if name == "systemd"
                                                   else f"launchctl print system/{backend.name}"])
            self.assert_ok(self.run_cmd("stop", backend))
            self.recorded()
            with self.subTest(backend=name, state="stopped"):
                out = self.assert_ok(self.run_cmd("status", backend, root=False))
                self.assertIn(f"({backend.path}): installed, not running\n", out)
                self.recorded()

    def test_port_and_host_come_from_the_config_file(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("# written by lesto setup\nLESTO_PORT = '7660'\nLESTO_HOST=0.0.0.0\n"
                               "LESTO_ALLOW_REMOTE=1\nBATON_PORT=7000\n")   # the newest prefix wins
        out = self.assert_ok(self.run_cmd("status", self.systemd, root=False))
        self.assertIn(f"port: 7660 (from {self.config})\n", out)
        self.assertIn("board: http://127.0.0.1:7660/\n", out)   # 0.0.0.0 is not a URL
        self.assertIn(f"settings: {self.config}\n", out)
        self.config.write_text("BATON_PORT=7000\n")
        self.assertIn("port: 7000 (from", self.assert_ok(self.run_cmd("status", self.systemd, root=False)))
        self.config.write_text("LESTO_HOST=127.0.0.1\n")     # a file without a port: the packaged default
        out = self.assert_ok(self.run_cmd("status", self.systemd, root=False))
        self.assertIn("port: 7654 (default)\nboard: http://127.0.0.1:7654/\n", out)
        self.config.write_text("BATON_PORT=7000\n")
        self.assertEqual(service.read_setting(self.config, "HOST"), None)
        self.assertEqual(service.read_setting(self.tmp / "missing", "PORT", "x"), "x")


class BackendChoice(ServiceCase):
    def test_backend_by_os(self):
        self.assertIsInstance(service.backend_for("linux"), service.Systemd)
        self.assertIsInstance(service.backend_for("darwin"), service.Launchd)
        self.assertEqual((service.Systemd.default_dir, service.Launchd.default_dir),
                         ("/etc/systemd/system", "/Library/LaunchDaemons"))
        for platform_name in ("win32", "cygwin", "freebsd14"):
            with self.subTest(platform=platform_name):
                with self.assertRaises(service.Refused) as cm:
                    service.backend_for(platform_name)
                self.assertIn("no backend", str(cm.exception))

    def test_unsupported_os_is_exit_2_for_every_command(self):
        with mock.patch.object(sys, "platform", "win32"):
            for command in service.COMMANDS:
                with self.subTest(command=command):
                    # root=True so the OS check is what refuses the root-only commands
                    self.assert_refused(self.run_cmd(command, None, root=True), "no backend for 'win32'")

    def test_linux_without_systemd_is_refused_except_print(self):
        # tool=None falls back to shutil.which: on a Linux host with systemd that finds the real systemctl, so the
        # lookup is pinned to "not found" (found by the Linux VM run, TKT-239; it passed on macOS only by accident)
        with mock.patch.object(service.shutil, "which", return_value=None):
            no_systemd = service.Systemd(service_dir=self.tmp / "systemd", tool=None, config_file=self.config,
                                         **self.layout)
        self.assertIsNone(no_systemd.tool)
        self.assert_ok(self.run_cmd("print", no_systemd, root=False))
        for command in ("install", "uninstall", "start", "stop", "restart", "status"):
            with self.subTest(command=command):
                self.assert_refused(self.run_cmd(command, no_systemd), "systemctl not found")
        self.assertFalse(no_systemd.service_dir.exists())

    def test_usage(self):
        for argv, rc in ((["--help"], 0), (["-h"], 0), ([], 2), (["bogus"], 2), (["install", "now"], 2),
                         (["--print"], 2)):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(service.main(argv, backend=self.systemd, root=True), rc)
                self.assertIn("usage: lesto service", (out if rc == 0 else err).getvalue())
                self.assertEqual(self.recorded(), [])


class CliWiring(unittest.TestCase):
    """`python -m lesto service ...` reaches the module. Only `print`, the usage and the non-root refusal are run
    for real: they never call the service manager (the root check comes before the backend)."""

    def run_cli(self, *args):
        return subprocess.run([PYTHON, "-m", "lesto", "service", *args], cwd=ROOT, env=clean_env(PYTHONPATH=ROOT),
                              capture_output=True, text=True, timeout=60)

    def test_print_is_this_os_file(self):
        expected = {"Darwin": service.plist_text, "Linux": service.unit_text}.get(platform.system())
        r = self.run_cli("print")
        if expected is None:
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("no backend", r.stderr)
            return
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stdout + r.stderr)
        self.assertEqual(r.stdout, expected())

    @unittest.skipIf(os.geteuid() == 0, "the refusal under test is the non-root one")
    def test_root_only_commands_are_refused_without_root(self):
        # A checkout's `python -m lesto` is not the installer's layout either, so on a machine without a packaged
        # install the commands that would start the unit get the layout refusal instead (TKT-271); both are
        # exit 2 before the service manager is touched.
        try:
            packaged = service.backend_for().unserviceable(root=False) is None
        except service.Refused:
            self.skipTest("no backend on this OS")
        for command in service.ROOT_ONLY:
            with self.subTest(command=command):
                r = self.run_cli(command)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual(r.stdout, "")
                if command in service.NEEDS_LAYOUT and not packaged:
                    self.assertIn("refusing: this lesto runs from a checkout", r.stderr)
                    self.assertIn("bin/setup, then bin/install-service", r.stderr)
                    self.assertIn("Nothing was changed.", r.stderr)
                else:
                    self.assertIn(f"must run as root (sudo lesto service {command})", r.stderr)

    def test_help_and_unknown(self):
        r = self.run_cli("--help")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("usage: lesto service", r.stdout)
        r = self.run_cli("bogus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage: lesto service", r.stderr)


class CheckoutToolsNeverStopAPackagedInstall(unittest.TestCase):
    """ADR-0013 §4, change #6: com.lesto.server belongs to the packaged install. bin/restore no longer lists it
    among the labels a checkout stops (the behaviour is in tests/test_restore.py); this is the lint."""

    def test_bin_restore_acts_on_no_lesto_label(self):
        code = [l for l in RESTORE.read_text().splitlines() if not l.lstrip().startswith("#")]
        self.assertFalse([l for l in code if "com.lesto.server" in l], "bin/restore stops com.lesto.server")
        self.assertTrue(any("com.baton.server com.ticketing.server" in l for l in code), "the checkout labels stay")

    def test_checkout_service_names_never_collide_with_the_packaged_ones(self):
        lib = (ROOT / "bin" / "service-lib.sh").read_text()
        for line in ("UNIT_NEW=lesto-checkout.service", "UNIT_OLD=baton.service",
                     "LABEL_NEW=com.lesto.checkout", "LABEL_OLD=com.baton.server"):
            self.assertIn(line + "\n", lib)
        for path in ("install-service", "service-lib.sh"):
            code = [l for l in (ROOT / "bin" / path).read_text().splitlines() if not l.lstrip().startswith("#")]
            self.assertFalse([l for l in code if "com.lesto.server" in l or re.search(r"\blesto\.service\b", l)], path)

    def test_service_module_reads_no_override_from_the_environment(self):
        """No LESTO_SERVICE_* test root or platform override (TKT-176's lesson): the backend, its directory and
        its tool are fixed by the OS, and only main(backend=...) can inject others."""
        text = (ROOT / "lesto" / "service.py").read_text()
        self.assertNotIn("os.environ", text)
        self.assertNotIn("getenv", text)


if __name__ == "__main__":
    unittest.main()
