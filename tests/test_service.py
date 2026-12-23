"""bin/install-service (TKT-63): the systemd user unit on Linux and the unchanged launchd plist on macOS.

Nothing here talks to a real service manager: the script is copied into a throwaway "checkout" and run with
fake systemctl/loginctl/launchctl/sudo/pmset on PATH that only record how they were called.
"""
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import ROOT, assert_safe, clean_env, other_case

FAKES = ("systemctl", "loginctl", "launchctl", "sudo", "pmset", "lsof")

PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.lesto.checkout</string>
  <key>ProgramArguments</key><array><string>{d}/bin/start</string></array>
  <key>WorkingDirectory</key><string>{d}</string>
{blank}
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>{d}/data/logs/server.log</string>
  <key>StandardErrorPath</key><string>{d}/data/logs/server.log</string>
</dict></plist>
"""


class InstallServiceCase(unittest.TestCase):
    checkout_name = "baton"

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / self.checkout_name
        (self.repo / "bin").mkdir(parents=True)
        for name in ("install-service", "service-lib.sh"):
            shutil.copy2(ROOT / "bin" / name, self.repo / "bin" / name)
        self.repo = Path(os.path.realpath(self.repo))  # the script resolves its own path with pwd -P
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.root = self.tmp / "root"
        # under the test root: install-service refuses LESTO_SERVICE_TEST_ROOT unless every service command is a
        # stub inside it (TKT-176)
        self.fakes = self.root / "fakebin"
        self.fakes.mkdir(parents=True)
        self.calls = self.tmp / "calls"
        for name in FAKES:
            f = self.fakes / name
            out = 'echo no' if name == "loginctl" else ':'
            f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n{out}\n')
            f.chmod(0o755)

    def run_script(self, *args, platform_name="linux"):
        # LESTO_SERVICE_TEST_ROOT: /Library/LaunchDaemons and /Users/<owner> live under a temp dir (TKT-176)
        env = clean_env(HOME=self.home, PATH=f"{self.fakes}:{os.environ['PATH']}",
                        BATON_SERVICE_PLATFORM=platform_name, LESTO_SERVICE_TEST_ROOT=self.root)
        env.pop("XDG_CONFIG_HOME", None)
        return subprocess.run([str(self.repo / "bin" / "install-service"), *args], env=env,
                              capture_output=True, text=True, timeout=30)

    def recorded(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    @property
    def unit_path(self):
        return self.home / ".config" / "systemd" / "user" / "lesto-checkout.service"

    @property
    def old_unit_path(self):
        return self.unit_path.with_name("baton.service")


class SystemdUnit(InstallServiceCase):
    def test_print_emits_the_unit_and_changes_nothing(self):
        r = self.run_script("--print")
        self.assertEqual(r.returncode, 0, r.stderr)
        unit = r.stdout
        d = self.repo
        for line in ("[Unit]", "[Service]", "[Install]", "Type=simple", f"WorkingDirectory={d}",
                     f'ExecStart="{d}/bin/start"', "Restart=always", "RestartSec=5", "RestartPreventExitStatus=2",
                     f"StandardOutput=append:{d}/data/logs/server.log",
                     f"StandardError=append:{d}/data/logs/server.log", "WantedBy=default.target"):
            with self.subTest(line=line):
                self.assertIn(line + "\n", unit)
        self.assertEqual(self.recorded(), [])
        self.assertFalse((self.repo / "data").exists())
        self.assertFalse(self.unit_path.exists())

    def test_install_twice_leaves_one_enabled_unit_then_uninstall_removes_it(self):
        expected = self.run_script("--print").stdout
        for _ in range(2):
            r = self.run_script()
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.unit_path.read_text(), expected)
        self.assertEqual(sorted(p.name for p in self.unit_path.parent.iterdir()), ["lesto-checkout.service"])
        self.assertTrue((self.repo / "data" / "logs").is_dir())
        self.assertIn("loginctl enable-linger", r.stdout)
        calls = [c for c in self.recorded() if not c.startswith("loginctl")]
        once = ["systemctl --user daemon-reload", "systemctl --user enable lesto-checkout.service",
                "systemctl --user restart lesto-checkout.service"]
        self.assertEqual(calls, once * 2)
        self.assertFalse(any(c.startswith(("launchctl", "pmset", "sudo", "lsof")) for c in self.recorded()))

        self.calls.unlink()
        r = self.run_script("--uninstall")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.unit_path.exists())
        self.assertEqual(self.recorded(), ["systemctl --user disable --now lesto-checkout.service",
                                           "systemctl --user daemon-reload"])

    def test_status_and_unknown_flags(self):
        self.assertEqual(self.run_script("--status").returncode, 0)
        self.assertEqual(self.recorded(), ["systemctl --user status lesto-checkout.service --no-pager"])
        self.calls.unlink()
        for flag in ("--system", "--bogus"):
            with self.subTest(flag=flag):
                r = self.run_script(flag)
                self.assertEqual(r.returncode, 2)
                self.assertIn("usage", r.stdout)
        self.assertEqual(self.recorded(), [])
        self.assertFalse(self.unit_path.exists())


class ConfigEnvMode(InstallServiceCase):
    """TKT-120: config.env may hold a database password, so install-service creates it with mode 600, and leaves
    an existing one (the live board's, mode 644, no password) exactly as it is."""

    @property
    def config(self):
        return self.repo / "data" / "config.env"

    def mode(self):
        return stat.S_IMODE(self.config.stat().st_mode)

    def test_linux_install_creates_a_private_config_env(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual((self.mode(), self.config.read_text()), (0o600, ""))

    def test_an_existing_config_env_is_left_alone(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("BATON_MIRROR_DIR=/x\n")
        self.config.chmod(0o644)
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual((self.mode(), self.config.read_text()), (0o644, "BATON_MIRROR_DIR=/x\n"))

    def test_postgres_hints_warn_about_readable_secrets_and_change_nothing(self):
        """TKT-122: install-service says the service waits for a PostgreSQL database and warns about a password
        that others can read (config.env or the password file). It never edits the file or the unit."""
        pw = self.tmp / "pgpass"
        pw.write_text("secret\n")
        pw.chmod(0o644)
        self.config.parent.mkdir(parents=True)
        text = (f"LESTO_DATABASE_URL='postgresql://lesto:hunter22@db.internal/lesto'\n"
                f"LESTO_DB_PASSWORD_FILE={pw}\n")
        self.config.write_text(text)
        self.config.chmod(0o644)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("names a PostgreSQL database", r.stdout)
        self.assertIn(f"chmod 600 {self.config}", r.stdout)
        self.assertIn(f"chmod 600 {pw}", r.stdout)
        self.assertNotIn("hunter22", r.stdout + r.stderr)
        self.assertEqual((self.mode(), self.config.read_text()), (0o644, text))
        self.assertNotIn("hunter22", self.unit_path.read_text())

        self.config.chmod(0o600)
        pw.chmod(0o600)
        r = self.run_script()
        self.assertNotIn("warning", r.stdout)
        self.config.write_text(f"LESTO_DB_TYPE=postgresql\nLESTO_DB_PASSWORD_FILE={self.tmp}/missing\n")
        r = self.run_script()
        self.assertIn("names a PostgreSQL database", r.stdout)
        self.assertIn("is not readable here", r.stdout)

    def test_no_hints_for_sqlite(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("BATON_MIRROR_DIR=/x\n")
        self.config.chmod(0o644)
        r = self.run_script()
        self.assertNotIn("PostgreSQL", r.stdout)
        self.assertNotIn("warning", r.stdout)

    def test_print_and_uninstall_create_nothing(self):
        self.run_script("--print")
        self.run_script("--uninstall")
        self.assertFalse(self.config.exists())

    def test_launch_agent_install_creates_it_too(self):
        (self.fakes / "lsof").write_text("#!/bin/sh\nexit 1\n")  # the port is free: no 10 s wait
        r = self.run_script(platform_name="Darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.mode(), 0o600)
        self.run_script("--uninstall", platform_name="Darwin")
        self.assertEqual(self.mode(), 0o600)


class SystemdUnitEscaping(InstallServiceCase):
    checkout_name = "my 100% baton"

    def test_percent_and_spaces(self):
        unit = self.run_script("--print").stdout
        d = str(self.repo).replace("%", "%%")
        self.assertIn(f'ExecStart="{d}/bin/start"\n', unit)
        self.assertIn(f"WorkingDirectory={d}\n", unit)
        self.assertNotIn("100% ", unit)


class LaunchdPlist(InstallServiceCase):
    def test_print_emits_todays_launch_agent_and_changes_nothing(self):
        r = self.run_script("--print", platform_name="Darwin")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, PLIST.format(d=self.repo, blank="  "))  # the agent's empty UserName slot
        self.assertEqual(self.recorded(), [])
        self.assertFalse((self.repo / "data").exists())


class UnknownArguments(InstallServiceCase):
    """TKT-176: `bin/install-service --help` on macOS fell through to install and replaced the live LaunchAgent."""

    def assert_untouched(self):
        self.assertEqual(self.recorded(), [])
        self.assertFalse((self.repo / "data").exists())
        self.assertFalse((self.home / "Library").exists())
        self.assertFalse(self.unit_path.exists())

    def test_help_and_unknown_arguments_change_nothing(self):
        for platform_name in ("Darwin", "linux"):
            for args, rc in ((["--help"], 0), (["-h"], 0), (["--bogus"], 2), (["--hepl"], 2), (["install"], 2),
                             ([""], 2), (["--print", "--uninstall"], 2), (["--force"], 2)):  # --force: dropped
                with self.subTest(platform=platform_name, args=args):
                    r = self.run_script(*args, platform_name=platform_name)
                    self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                    self.assertIn("usage: bin/install-service", r.stdout)
                    self.assert_untouched()


class TestRootIsForTestsOnly(InstallServiceCase):
    """Rafael's review of TKT-176: LESTO_SERVICE_TEST_ROOT only redirects files, so a stray value with a real
    launchctl would bypass the guards and stop the real service. Unless every service command is a stub under the
    root, it refuses (exit 2) before doing anything."""

    def test_a_launchctl_outside_the_root_is_refused_and_never_called(self):
        outside = self.tmp / "outside-bin"
        outside.mkdir()
        outside_calls = self.tmp / "outside-calls"
        (outside / "launchctl").write_text(f'#!/bin/sh\necho "launchctl $*" >> "{outside_calls}"\n')
        (outside / "launchctl").chmod(0o755)
        (self.fakes / "launchctl").unlink()   # the only launchctl on PATH is now the one outside the root
        env = clean_env(HOME=self.home, PATH=f"{self.fakes}:{outside}:{os.environ['PATH']}",
                        BATON_SERVICE_PLATFORM="Darwin", LESTO_SERVICE_TEST_ROOT=self.root)
        self.assertEqual(shutil.which("launchctl", path=env["PATH"]), str(outside / "launchctl"))
        for args in ([], ["--system"], ["--uninstall"], ["--print"]):
            with self.subTest(args=args):
                r = subprocess.run([str(self.repo / "bin" / "install-service"), *args], env=env,
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("LESTO_SERVICE_TEST_ROOT is for tests only; refusing", r.stdout)
                self.assertIn(f"launchctl is '{outside / 'launchctl'}'", r.stdout)
        self.assertFalse(outside_calls.exists(), "the launchctl outside the root was never called")
        self.assertEqual(self.recorded(), [])
        self.assertFalse((self.repo / "data").exists())
        self.assertFalse((self.home / "Library").exists())

    def test_a_root_that_is_not_a_folder_is_refused(self):
        env = clean_env(HOME=self.home, PATH=f"{self.fakes}:{os.environ['PATH']}",
                        BATON_SERVICE_PLATFORM="linux", LESTO_SERVICE_TEST_ROOT=self.tmp / "no-such-root")
        r = subprocess.run([str(self.repo / "bin" / "install-service")], env=env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.recorded(), [])
        self.assertFalse(self.unit_path.exists())


class OtherCheckoutGuard(InstallServiceCase):
    """TKT-176: a service is replaced or removed only from the checkout it runs (owner: no --force). Exit 2 on a
    refusal; one whose checkout is gone is replaced with a note. The daemon dir and the owner's home are under
    LESTO_SERVICE_TEST_ROOT, so --system's guard runs without root."""

    def setUp(self):
        super().setUp()
        self.other = Path(os.path.realpath(assert_safe(tempfile.mkdtemp(prefix="baton-test-live-"))))
        self.addCleanup(shutil.rmtree, self.other, True)
        (self.other / "bin").mkdir()
        (self.other / "bin" / "start").write_text("#!/bin/sh\n")   # a live checkout
        (self.fakes / "lsof").write_text(f'#!/bin/sh\necho "lsof $*" >> "{self.calls}"\nexit 1\n')  # port free

    @property
    def agent(self):
        return self.home / "Library" / "LaunchAgents" / "com.lesto.checkout.plist"

    def other_unit(self, checkout=None):
        self.unit_path.parent.mkdir(parents=True, exist_ok=True)
        text = self.run_script("--print").stdout.replace(str(self.repo), str(checkout or self.other))
        self.unit_path.write_text(text)
        return text

    def write_plist(self, path, checkout, working_dir=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        text = PLIST.format(d=checkout, blank="  ")
        if not working_dir:   # an older or hand-made plist: the checkout only in ProgramArguments
            text = "\n".join(l for l in text.splitlines() if "WorkingDirectory" not in l) + "\n"
        path.write_text(text)
        return text

    def assert_refused(self, r, path, text, theirs=None):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing", r.stdout)
        if theirs:
            self.assertIn(f"installed: {theirs}", r.stdout)
        self.assertIn(f"this one:  {self.repo}", r.stdout)
        self.assertNotIn("--force", r.stdout + r.stderr)
        self.assertEqual(path.read_text(), text)
        self.assertEqual(self.recorded(), [], "nothing booted out, stopped or started")
        self.assertFalse((self.repo / "data").exists())

    def test_linux_another_checkouts_unit_is_refused(self):
        text = self.other_unit()
        for args in ([], ["--uninstall"]):
            with self.subTest(args=args):
                self.assert_refused(self.run_script(*args), self.unit_path, text, self.other)
        # no WorkingDirectory: ExecStart="<checkout>/bin/start" names it
        text = "".join(l for l in text.splitlines(True) if not l.startswith("WorkingDirectory="))
        self.unit_path.write_text(text)
        self.assert_refused(self.run_script(), self.unit_path, text, self.other)

    def test_linux_unit_of_a_missing_checkout_is_replaced_with_a_note(self):
        gone = self.tmp / "deleted-clone"
        self.other_unit(gone)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"runs {gone}, which no longer exists (no bin/start there); replacing it", r.stdout)
        self.assertEqual(self.unit_path.read_text(), self.run_script("--print").stdout)
        self.other_unit(gone)
        r = self.run_script("--uninstall")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"runs {gone}, which no longer exists (no bin/start there); removing it", r.stdout)
        self.assertFalse(self.unit_path.exists())

    def test_macos_another_checkouts_agent_is_refused(self):
        for label in ("com.lesto.checkout", "com.baton.server", "com.ticketing.server"):
            for working_dir in (True, False):                         # ProgramArguments is the fallback
                path = self.home / "Library" / "LaunchAgents" / f"{label}.plist"
                text = self.write_plist(path, self.other, working_dir)
                for args in ([], ["--uninstall"]):
                    with self.subTest(label=label, working_dir=working_dir, args=args):
                        self.assert_refused(self.run_script(*args, platform_name="Darwin"), path, text, self.other)
                path.unlink()

    def test_macos_a_plist_without_a_readable_checkout_is_refused(self):
        self.agent.parent.mkdir(parents=True)
        text = '<?xml version="1.0"?>\n<plist version="1.0"><dict><key>Label</key><string>x</string></dict></plist>\n'
        self.agent.write_text(text)
        r = self.run_script(platform_name="Darwin")
        self.assert_refused(r, self.agent, text)
        self.assertIn("can't be read", r.stdout)

    def test_macos_agent_of_a_missing_checkout_is_replaced_with_a_note(self):
        gone = self.tmp / "deleted-clone"
        self.write_plist(self.agent, gone)
        r = self.run_script(platform_name="Darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"runs {gone}, which no longer exists", r.stdout)
        self.assertEqual(self.agent.read_text(), self.run_script("--print", platform_name="Darwin").stdout)

    def test_macos_system_guards_the_daemons_and_the_owners_agents(self):
        owner = pwd.getpwuid(self.repo.stat().st_uid).pw_name
        daemons = self.root / "Library" / "LaunchDaemons"
        owner_agents = self.root / "Users" / owner / "Library" / "LaunchAgents"
        for path in (daemons / "com.baton.server.plist", daemons / "com.ticketing.server.plist",
                     owner_agents / "com.baton.server.plist", owner_agents / "com.ticketing.server.plist"):
            text = self.write_plist(path, self.other)
            with self.subTest(path=path):
                self.assert_refused(self.run_script("--system", platform_name="Darwin"), path, text, self.other)
            if path.parent == daemons:   # a daemon also blocks `--uninstall` from here
                with self.subTest(path=path, action="--uninstall"):
                    self.assert_refused(self.run_script("--uninstall", platform_name="Darwin"), path, text,
                                        self.other)
            path.unlink()
        # nothing of another checkout's: the guard passes, and --system stops at the root check (not root here)
        self.write_plist(daemons / "com.baton.server.plist", self.repo)
        r = self.run_script("--system", platform_name="Darwin")
        self.assertEqual((r.returncode, r.stdout.strip()), (1, "run with sudo"), r.stderr)
        self.assertEqual(self.recorded(), [])
        self.assertFalse((self.repo / "data").exists())

    @unittest.skipUnless(other_case(ROOT), "needs a disk that ignores letter case (macOS)")
    def test_macos_same_checkout_in_another_letter_case_is_not_another_checkout(self):
        """TKT-269: the installed plist names this folder in another letter case; it is replaced, not refused."""
        (self.repo / "bin" / "start").write_text("#!/bin/sh\n")   # a live checkout, as in the refusals above
        self.write_plist(self.agent, other_case(self.repo))
        r = self.run_script(platform_name="Darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("no longer exists", r.stdout)
        self.assertEqual(self.agent.read_text(), self.run_script("--print", platform_name="Darwin").stdout)

    def test_macos_same_checkout_reinstalls_in_place(self):
        expected = self.run_script("--print", platform_name="Darwin").stdout
        uid = os.getuid()
        for _ in range(2):
            r = self.run_script(platform_name="Darwin")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.agent.read_text(), expected)
        self.assertEqual(sorted(p.name for p in self.agent.parent.iterdir()), ["com.lesto.checkout.plist"])
        launch = [c for c in self.recorded() if c.startswith("launchctl") and "com.ticketing" not in c]
        once = [f"launchctl bootout gui/{uid}/com.lesto.checkout", f"launchctl bootstrap gui/{uid} {self.agent}"]
        self.assertEqual(launch, once * 2)


class ServiceNames(InstallServiceCase):
    """TKT-240: a new install gets lesto names; an existing one keeps its names (the live board is
    com.baton.server), and there is only ever one launcher (TKT-5)."""

    def setUp(self):
        super().setUp()
        (self.fakes / "lsof").write_text(f'#!/bin/sh\necho "lsof $*" >> "{self.calls}"\nexit 1\n')

    def agents(self):
        return self.home / "Library" / "LaunchAgents"

    def test_new_installs_use_lesto_names(self):
        self.assertEqual(self.run_script().returncode, 0)
        self.assertEqual([p.name for p in self.unit_path.parent.iterdir()], ["lesto-checkout.service"])
        plist = self.run_script("--print", platform_name="Darwin").stdout
        self.assertIn("<string>com.lesto.checkout</string>", plist)
        self.assertNotIn("com.baton", plist)

    def test_an_existing_systemd_install_keeps_baton_service(self):
        self.old_unit_path.parent.mkdir(parents=True)
        self.old_unit_path.write_text(self.run_script("--print").stdout)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p.name for p in self.unit_path.parent.iterdir()], ["baton.service"])
        self.assertIn("systemctl --user restart baton.service", self.recorded())
        self.assertNotIn("lesto-checkout.service", self.calls.read_text())
        self.calls.unlink()
        self.assertEqual(self.run_script("--status").returncode, 0)
        self.assertEqual(self.recorded(), ["systemctl --user status baton.service --no-pager"])
        self.assertEqual(self.run_script("--uninstall").returncode, 0)
        self.assertFalse(self.old_unit_path.exists())

    def test_both_units_present_leaves_only_the_new_one(self):
        text = self.run_script("--print").stdout
        self.old_unit_path.parent.mkdir(parents=True)
        self.old_unit_path.write_text(text)
        self.unit_path.write_text(text)
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p.name for p in self.unit_path.parent.iterdir()], ["lesto-checkout.service"])
        self.assertIn("systemctl --user disable --now baton.service", self.recorded())

    def test_another_checkouts_old_unit_is_refused_even_next_to_ours(self):
        other = self.tmp / "other"
        (other / "bin").mkdir(parents=True)
        (other / "bin" / "start").write_text("#!/bin/sh\n")
        ours = self.run_script("--print").stdout
        self.old_unit_path.parent.mkdir(parents=True)
        theirs = ours.replace(str(self.repo), str(other))
        self.unit_path.write_text(ours)
        self.old_unit_path.write_text(theirs)
        for args in ([], ["--uninstall"]):
            with self.subTest(args=args):
                r = self.run_script(*args)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual(self.old_unit_path.read_text(), theirs)
                self.assertEqual(self.recorded(), [])

    def test_an_existing_launch_agent_keeps_com_baton_server(self):
        self.agents().mkdir(parents=True)
        old = self.agents() / "com.baton.server.plist"
        old.write_text(PLIST.format(d=self.repo, blank="  "))
        printed = self.run_script("--print", platform_name="Darwin").stdout
        self.assertIn("<string>com.baton.server</string>", printed)
        r = self.run_script(platform_name="Darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p.name for p in self.agents().iterdir()], ["com.baton.server.plist"])
        uid = os.getuid()
        self.assertIn(f"launchctl bootstrap gui/{uid} {old}", self.recorded())
        self.assertNotIn("com.lesto", self.calls.read_text())


if __name__ == "__main__":
    unittest.main()


class NeedsTheVenvFirst(InstallServiceCase):
    """TKT-274: in a clone without a usable .venv the script said "installed", exited 0, and the unit failed a
    minute later. It now asks what bin/start asks (bin/runtime_env.py check) before it writes, stops or starts
    anything. Whatever bin/start would start still installs."""
    DEP = "lesto_tkt274_fake_dep"

    def setUp(self):
        super().setUp()
        shutil.copy2(ROOT / "bin" / "runtime_env.py", self.repo / "bin" / "runtime_env.py")
        (self.repo / "requirements").mkdir()
        self.imports(self.DEP)
        (self.fakes / "lsof").write_text("#!/bin/sh\nexit 1\n")  # the port is free: no 10 s wait

    def imports(self, *names):
        (self.repo / "requirements" / "server-imports.txt").write_text("# test\n" + "\n".join(names) + "\n")

    def make_venv(self, with_dep=True):
        venv = self.repo / ".venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
        if with_dep:
            purelib = subprocess.run([str(venv / "bin" / "python"), "-c",
                                      "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                                     capture_output=True, text=True, check=True).stdout.strip()
            Path(purelib, self.DEP + ".py").write_text("OK = True\n")
        return venv

    @property
    def agent(self):
        return self.home / "Library" / "LaunchAgents" / "com.lesto.checkout.plist"

    def assert_refused(self, r, why):
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 1, out)
        self.assertIn(why, out)
        self.assertIn("refusing: nothing was installed or changed", out)
        self.assertIn("bin/setup", out)
        self.assertIn("then bin/install-service again", out)
        self.assertNotIn("bin/restart", out)   # there is no service to restart yet
        self.assertNotIn("installed user", out)
        self.assertEqual(self.recorded(), [], "no service command may run")
        self.assertFalse((self.repo / "data").exists(), "no data folder, no config.env")

    def test_no_venv_is_refused_before_anything_is_written(self):
        for platform_name, written in (("linux", self.unit_path), ("Darwin", self.agent)):
            with self.subTest(platform=platform_name):
                r = self.run_script(platform_name=platform_name)
                self.assert_refused(r, f"needs {self.DEP} but .venv is missing")
                self.assertFalse(written.exists())
                self.assertFalse(written.parent.exists())

    def test_a_venv_that_cannot_start_the_server_is_refused(self):
        venv = self.make_venv(with_dep=False)
        for platform_name in ("linux", "Darwin"):
            with self.subTest("a module is missing", platform=platform_name):
                self.assert_refused(self.run_script(platform_name=platform_name), ".venv is incomplete")
        python = venv / "bin" / "python"
        python.unlink()
        python.symlink_to(self.tmp / "no-such-python")   # the interpreter it was built with is gone
        for platform_name in ("linux", "Darwin"):
            with self.subTest("its python is gone", platform=platform_name):
                self.assert_refused(self.run_script(platform_name=platform_name), ".venv is not usable")

    def test_an_installed_service_is_left_running_when_the_venv_is_broken(self):
        # an upgrade or a re-install: the unit on disk and the old-name unit next to it stay exactly as they
        # were, and nothing is stopped or restarted
        units = self.unit_path.parent
        units.mkdir(parents=True)
        ours = f'[Service]\nExecStart="{self.repo}/bin/start"\n'
        self.unit_path.write_text(ours)
        self.old_unit_path.write_text(ours)
        r = self.run_script()
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 1, out)
        self.assertIn("refusing: nothing was installed or changed", out)
        self.assertEqual(self.recorded(), [])
        self.assertEqual(self.unit_path.read_text(), ours)
        self.assertEqual(self.old_unit_path.read_text(), ours)
        self.assertEqual(sorted(p.name for p in units.iterdir()), ["baton.service", "lesto-checkout.service"])

        self.agent.parent.mkdir(parents=True)
        plist = PLIST.format(d=self.repo, blank="  ")
        self.agent.write_text(plist)
        r = self.run_script(platform_name="Darwin")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.recorded(), [])
        self.assertEqual(self.agent.read_text(), plist)

    def test_a_complete_venv_installs(self):
        self.make_venv()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("installed user unit", r.stdout)
        self.assertTrue(self.unit_path.exists())
        self.assertIn("systemctl --user restart lesto-checkout.service", self.recorded())
        r = self.run_script(platform_name="Darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.agent.exists())
        self.assertFalse(list((self.repo / ".venv").rglob("*.pyc")), "the check leaves no bytecode behind")

    def test_what_bin_start_starts_still_installs(self):
        # bin/start starts the server in each of these, so the installer must not refuse them
        cases = {
            "a stdlib-only server needs no venv": lambda: self.imports(),
            "no list of imports": lambda: (self.repo / "requirements" / "server-imports.txt").unlink(),
            "a check that crashes": lambda: (self.repo / "bin" / "runtime_env.py").write_text("raise SystemExit(1)\n"),
            "no check in this checkout (an older one)": lambda: (self.repo / "bin" / "runtime_env.py").unlink(),
        }
        for name, arrange in cases.items():
            with self.subTest(name):
                arrange()
                for platform_name, written in (("linux", self.unit_path), ("Darwin", self.agent)):
                    r = self.run_script(platform_name=platform_name)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertTrue(written.exists())
                    written.unlink()

    def test_print_status_and_uninstall_do_not_need_the_venv(self):
        for platform_name in ("linux", "Darwin"):
            for flag in ("--print", "--uninstall") + (("--status",) if platform_name == "linux" else ()):
                with self.subTest(platform=platform_name, flag=flag):
                    r = self.run_script(flag, platform_name=platform_name)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertNotIn("refusing", r.stdout + r.stderr)
