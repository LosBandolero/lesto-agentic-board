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
        stub(self.stubs / "systemctl", f'echo "systemctl $*" >> "{self.calls}"\ncase "$1" in\n'
             f'  is-active) [ "$(cat "{state}" 2>/dev/null)" = active ] && exit 0 || exit 3 ;;\n'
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

    def test_the_marker_must_be_first_and_name_opt_lesto(self):
        unit = service.unit_text()
        self.assertTrue(self.systemd.has_marker(unit))
        self.assertFalse(self.systemd.has_marker("\n" + unit))                       # not on the first line
        self.assertFalse(self.systemd.has_marker(unit.replace("/opt/lesto (", "/usr/local/lesto (", 1)))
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
    """TKT-271: outside the installer's layout (a pipx, uvx or pip install, a checkout) the service file names a
    program and an account that do not exist, and systemd restarts it every 5 s for ever. install, start and
    restart refuse there, before anything is written or run; stop and uninstall still clean up."""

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
                                                      f"refusing: lesto service {command} works only on an install "
                                                      "made by install.sh from the release zip")
                            for want in (problem, "nothing was changed", "bin/install-service", "pipx",
                                         str(service.PKG)):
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
                    self.assert_refused(self.run_cmd(command, backend), "works only on an install made by")
                self.assertEqual(backend.path.read_text(), older)
                self.assertEqual(self.recorded(), [])
                self.assertEqual([x.name for x in backend.service_dir.iterdir()], [backend.file_name])
                stub(self.program, "exit 0\n")

    def test_stop_and_uninstall_remove_a_unit_an_older_version_left_behind(self):
        # what `sudo lesto service install` from pipx wrote before this fix: our file, crash-looping
        for name, backend in self.backends.items():
            with self.subTest(backend=name):
                self.assert_ok(self.run_cmd("install", backend))
                self.recorded()
                self.program.unlink()
                self.account = False
                out = self.assert_ok(self.run_cmd("status", backend, root=False))
                self.assertIn("sudo lesto service uninstall removes the one found", out)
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
                for want in ("note: this lesto", "is not an install made by install.sh", str(self.program),
                             "bin/install-service"):
                    self.assertIn(want, note)
                self.assertNotIn("uninstall removes", note)     # nothing is installed
                self.assertEqual(self.recorded(), [])
                self.assertFalse(backend.service_dir.exists())
                stub(self.program, "exit 0\n")

    def assert_setup_before_install_service(self, text, where):
        """QA on TKT-271: bin/install-service in a clone without bin/setup installs a service that never starts
        (no .venv), so wherever a package user is sent to a clone, bin/setup comes first."""
        self.assertIn("bin/install-service", text, where)
        self.assertRegex(text, r"(?s)bin/setup`?,? then `?bin/install-service|bin/setup\b.*\n.*bin/install-service",
                         where)
        self.assertLess(text.index("bin/setup"), text.index("bin/install-service"), where)

    def test_the_way_out_names_bin_setup_before_bin_install_service(self):
        self.program.unlink()
        for name, backend in self.backends.items():
            for command in service.NEEDS_LAYOUT:
                with self.subTest(backend=name, command=command):
                    err = self.assert_refused(self.run_cmd(command, backend), "clone the repository and run "
                                              "bin/setup, then bin/install-service in the clone")
                    self.assert_setup_before_install_service(err, "refusal")
                    self.assertIn("its own data/, empty at first", err)
            with self.subTest(backend=name, command="status"):
                note = self.assert_ok(self.run_cmd("status", backend, root=False)).splitlines()[6]
                self.assertIn("run bin/setup, then bin/install-service in the clone", note)
                self.assert_setup_before_install_service(note, "status note")
                self.assertIn("its own data/, empty at first", note)

    def test_the_docs_send_a_package_user_to_bin_setup_first_and_say_the_clone_is_empty(self):
        # every place that tells a pipx, uvx or pip user how to get a service
        places = {"README.md": "A package cannot install itself as a\nservice",
                  "docs/reference.md": "- **No service from a pipx, uvx or pip install:**",
                  "docs/operating.md": "works only on an install made by\n`install.sh`",
                  "docs/operating.md#service": "- **`lesto service`** manages the system unit",
                  "docs/operating.md#section": "### From a package to a service in a clone",
                  "lesto/cli.py": "start and restart refuse on any other install"}
        for name, start in places.items():
            with self.subTest(place=name):
                text = (ROOT / name.partition("#")[0]).read_text()
                self.assertIn(start, text)
                passage = text[text.index(start):]
                passage = passage[:passage.index("\n\n") if name != "docs/operating.md#section" else 2500]
                passage = passage.split("\n- **", 2)[0] if start.startswith("- **") else passage
                self.assert_setup_before_install_service(passage, name)
        section = (ROOT / "docs" / "operating.md").read_text()
        section = section[section.index("### From a package to a service in a clone"):]
        section = section[:section.index("\n### ")]
        for want in ("starts empty", "~/.local/share/lesto", "Library/Application Support/lesto",
                     "bin/lesto db copy --from ~/.local/share/lesto/lesto.db --to data/lesto.db",
                     "before\n`bin/install-service`", "stopped", ".venv is missing"):
            self.assertIn(want, section)
        for name in ("README.md", "docs/reference.md"):
            self.assertIn("#from-a-package-to-a-service-in-a-clone", (ROOT / name).read_text())
            self.assertIn("empty at first", (ROOT / name).read_text())

    def test_real_backends_look_at_opt_lesto_and_the_passwd_database(self):
        for cls, user in ((service.Systemd, "lesto"), (service.Launchd, "_lesto")):
            with mock.patch.object(service.shutil, "which", return_value=None):
                b = cls(service_dir=self.tmp / "real")
            self.assertEqual(b.program, Path("/opt/lesto/bin/lesto"))
            self.assertEqual(b.user, user)
            with mock.patch.object(service, "account_exists", return_value=True) as lookup:
                self.assertTrue(b.has_account())
            lookup.assert_called_once_with(user)
        import pwd
        self.assertTrue(service.account_exists(pwd.getpwuid(os.getuid()).pw_name))
        self.assertFalse(service.account_exists("lesto-no-such-account-tkt271"))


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
                self.assertEqual(lines[2], "port: 7654 (default)")
                self.assertEqual(lines[3], "board: http://127.0.0.1:7654/")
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
            packaged = service.backend_for().layout_problem() is None
        except service.Refused:
            self.skipTest("no backend on this OS")
        for command in service.ROOT_ONLY:
            with self.subTest(command=command):
                r = self.run_cli(command)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual(r.stdout, "")
                if command in service.NEEDS_LAYOUT and not packaged:
                    self.assertIn(f"refusing: lesto service {command} works only on an install made by install.sh",
                                  r.stderr)
                    self.assertIn("bin/install-service", r.stderr)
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
