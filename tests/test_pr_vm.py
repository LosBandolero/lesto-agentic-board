"""bin/pr-vm, packaging/pr-vm/ and the seeded fixtures (TKT-239). No Lima, no VM: limactl is replaced by a fake runner.

What is enforced, so that an edit cannot quietly break the owner's conditions for running outside code: the Foreman VM
and ~/.lima are refused, a template or instance without the 4 CPU / 8 GiB caps is refused, no host mount or forwarded
port exists in the template, the commit goes in only after the guest proved its network is blocked, the clone is
deleted on every path, a run needs the read-the-diff flag, and what the guest prints is read through a whitelist.
The real VM run is `bin/pr-vm selftest` (docs/runbooks/pr-vm.md), not part of this suite.
"""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import ROOT, clean_env

SPEC = importlib.util.spec_from_file_location("pr_vm", ROOT / "bin" / "pr_vm.py")
pr_vm = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr_vm)

GUEST = ROOT / "packaging" / "pr-vm" / "guest-run.sh"
TEMPLATE = ROOT / "packaging" / "pr-vm" / "base.yaml"
WRAPPER = ROOT / "bin" / "pr-vm"
SEEDED = ROOT / "tests" / "fixtures" / "pr_vm_selftest" / "seeded_failures.py"
LIVE_PORT = "7" + "777"


def code(path):
    return [ln for ln in Path(path).read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def good_template(**changes):
    text = TEMPLATE.read_text()
    for key, value in changes.items():
        if value is None:
            text = re.sub(rf"^{key}:.*\n", "", text, flags=re.M)
        else:
            text = re.sub(rf"^{key}:.*$", f"{key}: {value}", text, flags=re.M)
    return text


class TemplateTests(unittest.TestCase):
    def write(self, text):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        p = Path(d) / "t.yaml"
        p.write_text(text)
        return p

    def test_the_shipped_template_passes_and_has_the_owners_caps(self):
        t = pr_vm.check_template(TEMPLATE)
        self.assertEqual((t["cpus"], t["memory"]), ("4", "8GiB"))
        self.assertLessEqual(float(t["disk"].replace("GiB", "")), 30)

    def test_no_host_mount_no_forward_no_live_port_no_live_path(self):
        text = "\n".join(code(TEMPLATE))
        self.assertIn("mounts: []", text)
        self.assertNotIn("location:", text)
        self.assertNotIn("mountPoint", text)
        self.assertNotIn("_default/mounts", text)
        self.assertIn("ignore: true", text)
        self.assertIn("forwardAgent: false", text)
        self.assertIn("loadDotSSHPubKeys: false", text)
        self.assertNotIn(LIVE_PORT, text)
        for bad in ("Mobile Documents", "iCloud", "/Users/", "data/", "~"):
            self.assertNotIn(bad, text)

    def test_missing_caps_are_refused(self):
        for key in ("cpus", "memory", "disk"):
            with self.subTest(key):
                with self.assertRaisesRegex(pr_vm.Refused, "caps"):
                    pr_vm.check_template(self.write(good_template(**{key: None})))

    def test_caps_above_the_limit_are_refused(self):
        for key, value in (("cpus", "6"), ("memory", "16GiB"), ("disk", "100GiB")):
            with self.subTest(key):
                with self.assertRaises(pr_vm.Refused):
                    pr_vm.check_template(self.write(good_template(**{key: value})))

    def test_a_mount_or_a_missing_empty_mounts_list_is_refused(self):
        with self.assertRaisesRegex(pr_vm.Refused, "mounts"):
            pr_vm.check_template(self.write(good_template(mounts=None)))
        with self.assertRaises(pr_vm.Refused):
            pr_vm.check_template(self.write(good_template() + "\n- location: \"/x\"\n"))
        with self.assertRaisesRegex(pr_vm.Refused, "plain"):
            pr_vm.check_template(self.write(good_template(plain="false")))

    def test_validates_with_limactl_when_installed(self):
        exe = __import__("shutil").which("limactl")
        if not exe:
            self.skipTest("limactl is not installed")
        with tempfile.TemporaryDirectory() as home:   # a throwaway LIMA_HOME: validate reads nothing of the owner's
            r = subprocess.run([exe, "validate", str(TEMPLATE)], env={**clean_env(), "LIMA_HOME": home, "PATH": os.environ["PATH"]},
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)


class GuardTests(unittest.TestCase):
    def test_foreman_vm_and_foreign_names_are_refused(self):
        with self.assertRaisesRegex(pr_vm.Refused, "never touched"):
            pr_vm.check_instance_name("foreman-s0")
        for bad in ("default", "lesto-mx-debian12", "lesto-pr-", "lesto-pr-x y", "../lesto-pr-x"):
            with self.subTest(bad):
                with self.assertRaises(pr_vm.Refused):
                    pr_vm.check_instance_name(bad)
        self.assertEqual(pr_vm.check_instance_name("lesto-pr-base"), "lesto-pr-base")

    def test_delete_refuses_a_name_that_is_not_ours(self):
        lima = pr_vm.Lima("/tmp/x", runner=lambda *a, **k: self.fail("limactl must not run"), which=lambda n: "/bin/true")
        with self.assertRaises(pr_vm.Refused):
            lima.delete("foreman-s0")

    def test_lima_home_refuses_the_default_home_and_the_foreman_vm(self):
        home = os.path.expanduser("~")
        for bad in ("~/.lima", home + "/.lima/sub", "~", home):
            with self.subTest(bad):
                with self.assertRaises(pr_vm.Refused):
                    pr_vm.lima_home({pr_vm.HOME_VAR: bad})
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "foreman-s0").mkdir()
            with self.assertRaisesRegex(pr_vm.Refused, "Foreman"):
                pr_vm.lima_home({pr_vm.HOME_VAR: d})
        with self.assertRaises(pr_vm.Refused):
            pr_vm.lima_home({pr_vm.HOME_VAR: "relative/dir"})
        self.assertTrue(str(pr_vm.lima_home({})).endswith(".lima-lesto-pr"))

    def test_instance_over_the_caps_or_with_mounts_is_refused(self):
        ok = {"name": "lesto-pr-base", "cpus": 4, "memory": 8 * 1024 ** 3, "config": {}}
        pr_vm.check_instance_json(ok)
        for change in ({"cpus": 6}, {"memory": 16 * 1024 ** 3}, {"cpus": None}, {"memory": None},
                       {"config": {"mounts": [{"location": "/mnt/shared"}]}}, {"config": {"networks": [{"lima": "shared"}]}},
                       {"name": "foreman-s0"}):
            with self.subTest(change):
                with self.assertRaises(pr_vm.Refused):
                    pr_vm.check_instance_json({**ok, **change})

    def test_only_a_full_sha_is_accepted(self):
        pr_vm.check_sha("a" * 40)
        for bad in ("", "main", "abc1234", "A" * 40, "a" * 39, "a" * 40 + "\n", "--help"):
            with self.subTest(bad):
                with self.assertRaises(pr_vm.Refused):
                    pr_vm.check_sha(bad)

    def test_host_must_be_an_apple_silicon_mac_and_not_foreman(self):
        pr_vm.check_host("Darwin", "arm64", {})
        for system, machine in (("Linux", "aarch64"), ("Darwin", "x86_64")):
            with self.assertRaises(pr_vm.Refused):
                pr_vm.check_host(system, machine, {})
        with self.assertRaisesRegex(pr_vm.Refused, "Foreman"):
            pr_vm.check_host("Darwin", "arm64", {"FOREMAN_RUN_ID": "1"})

    def test_a_checkout_in_data_or_a_cloud_folder_is_refused(self):
        for bad in ("/x/data", "/x/Library/Mobile Documents/y", "/x/iCloud Drive/y"):
            with self.subTest(bad):
                with self.assertRaises(pr_vm.Refused):
                    pr_vm.check_repo_path(bad)
        pr_vm.check_repo_path(str(ROOT))

    def test_limactl_verbs_are_a_fixed_list(self):
        lima = pr_vm.Lima("/tmp/x", runner=lambda *a, **k: (0, "", ""), which=lambda n: "/bin/true")
        with self.assertRaises(pr_vm.Refused):
            lima.limactl("edit", "x")
        for verb in re.findall(r'limactl\("([a-z]+)"', (ROOT / "bin" / "pr_vm.py").read_text()):
            self.assertIn(verb, pr_vm.LIMACTL_VERBS)

    def test_a_limactl_timeout_is_an_infra_error_not_a_traceback(self):
        with mock.patch.object(pr_vm.subprocess, "run", side_effect=pr_vm.subprocess.TimeoutExpired("x", 1)):
            with self.assertRaises(pr_vm.InfraError):
                pr_vm.Lima._real(["limactl", "shell"], {}, timeout=1)

    def test_limactl_gets_a_clean_environment(self):
        lima = pr_vm.Lima("/tmp/x", runner=lambda *a, **k: (0, "", ""), which=lambda n: "/bin/true")
        with mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/s", "LESTO_TOKEN": "t", "TELEGRAM_BOT_TOKEN": "t", "AWS_SECRET_ACCESS_KEY": "k"}):
            env = lima.env()
        self.assertEqual(env["LIMA_HOME"], "/tmp/x")
        for var in ("SSH_AUTH_SOCK", "LESTO_TOKEN", "TELEGRAM_BOT_TOKEN", "AWS_SECRET_ACCESS_KEY"):
            self.assertNotIn(var, env)

    def test_wrapper_refuses_before_any_vm_work(self):
        env = {**clean_env(), "PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "LESTO_PR_VM_LIMA_HOME": "/nonexistent-pr-vm-home"}
        for argv in (["run", "main", "--i-read-the-diff"], ["run", "a" * 40], []):
            with self.subTest(argv):
                r = subprocess.run([str(WRAPPER), *argv], env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 2, r.stderr)
        self.assertFalse(Path("/nonexistent-pr-vm-home").exists())


# ---------------------------------------------------------------- what the guest prints

GOOD_RUN = """setup noise
RESULT leg sqlite rc=0 ran=1200 failures=0 errors=0 skipped=11 secs=95
RESULT leg postgres rc=0 ran=1200 failures=0 errors=0 skipped=30 secs=140
"""
INFO = "RESULT info os Debian GNU/Linux 12 (bookworm)\nRESULT info arch aarch64\nRESULT info python 3.11.2\nRESULT info node v18.20.4\nRESULT info postgresql 15\n"


class ParseTests(unittest.TestCase):
    def test_a_clean_run_parses_and_passes(self):
        p = pr_vm.parse_guest(INFO + GOOD_RUN)
        p["probes"] = [("ok", "outbound-blocked")]
        text, ok = pr_vm.result_block("a" * 40, p, "macOS 27 arm64", 250)
        self.assertTrue(ok)
        for want in ("sha:         " + "a" * 40, "Debian GNU/Linux 12", "3.11.2", "SQLite:      PASS  ran=1200",
                     "PostgreSQL:  PASS", "4m10s", "result:      PASS", "outbound blocked"):
            self.assertIn(want, text)

    def test_a_failing_leg_and_its_tests_are_shown(self):
        raw = ("RESULT leg sqlite rc=1 ran=10 failures=1 errors=0 skipped=0 secs=5\n"
               "RESULT failed sqlite test_seeded_linux_only_failure (test_zz.SeededLinuxOnly.test_seeded_linux_only_failure)\n"
               "RESULT leg postgres rc=0 ran=10 failures=0 errors=0 skipped=0 secs=5\n")
        p = pr_vm.parse_guest(raw)
        text, ok = pr_vm.result_block("b" * 40, p, "h", 1)
        self.assertFalse(ok)
        self.assertIn("SQLite:      FAIL", text)
        self.assertIn("failed: test_seeded_linux_only_failure", text)
        self.assertIn("result:      FAIL", text)
        self.assertIn("NOT PROVEN", text)   # no probe given

    def test_a_leg_that_ran_nothing_or_failed_setup_is_not_a_pass(self):
        self.assertEqual(pr_vm.leg_verdict({"rc": 0, "ran": 0, "failures": 0, "errors": 0, "skipped": 0, "secs": 1, "note": ""}), "FAIL")
        self.assertEqual(pr_vm.leg_verdict({"rc": 0, "ran": 5, "failures": 0, "errors": 0, "skipped": 0, "secs": 1, "note": "setup-failed"}), "FAIL")
        self.assertEqual(pr_vm.leg_verdict({"rc": 1, "ran": 5, "failures": 0, "errors": 0, "skipped": 0, "secs": 1, "note": ""}), "FAIL")
        self.assertEqual(pr_vm.leg_verdict(None), "NOT RUN")
        p = pr_vm.parse_guest("RESULT leg sqlite rc=0 ran=5 failures=0 errors=0 skipped=0 secs=1\n")
        _, ok = pr_vm.result_block("c" * 40, p, "h", 1)
        self.assertFalse(ok, "the PostgreSQL leg never ran")

    def test_only_exact_lines_are_taken(self):
        raw = ("  RESULT leg sqlite rc=0 ran=1 failures=0 errors=0 skipped=0 secs=1\n"          # indented
               "RESULT leg sqlite rc=0 ran=1 failures=0 errors=0 skipped=0 secs=1; rm -rf /\n"  # trailing junk
               "RESULT leg mysql rc=0 ran=1 failures=0 errors=0 skipped=0 secs=1\n"             # unknown leg
               "RESULT leg postgres rc=0 ran=99999999999 failures=0 errors=0 skipped=0 secs=1\n"  # absurd
               "RESULT info python " + "x" * 500 + "\n"
               "RESULT probe ok $(whoami)\n"
               "RESULT whatever\n")
        p = pr_vm.parse_guest(raw)
        self.assertEqual(p["legs"], {})
        self.assertEqual(p["probes"], [])
        self.assertEqual(p["info"], {})   # the 500-character value does not match

    def test_info_values_are_sanitised(self):
        p = pr_vm.parse_guest("RESULT info os evil\x1b[31m$(x)`y`\n")
        self.assertNotIn("\x1b", p["info"]["os"])
        self.assertNotIn("$", p["info"]["os"])
        self.assertNotIn("`", p["info"]["os"])

    def test_seeded_failures_expectation(self):
        good = pr_vm.parse_guest(
            "RESULT leg sqlite rc=1 ran=9 failures=1 errors=0 skipped=1 secs=1\n"
            "RESULT failed sqlite test_seeded_linux_only_failure (a.B.test_seeded_linux_only_failure)\n"
            "RESULT leg postgres rc=1 ran=9 failures=2 errors=0 skipped=0 secs=1\n"
            "RESULT failed postgres test_seeded_linux_only_failure (a.B.test_seeded_linux_only_failure)\n"
            "RESULT failed postgres test_seeded_postgres_only_failure (a.C.test_seeded_postgres_only_failure)\n")
        self.assertTrue(pr_vm.seeded_failures_ok(good))
        # an extra, real failure, or a seeded failure that did not fail, is not a passing selftest
        extra = pr_vm.parse_guest(
            "RESULT leg sqlite rc=1 ran=9 failures=2 errors=0 skipped=1 secs=1\n"
            "RESULT failed sqlite test_seeded_linux_only_failure (a)\nRESULT failed sqlite test_other (b)\n"
            "RESULT leg postgres rc=1 ran=9 failures=2 errors=0 skipped=0 secs=1\n"
            "RESULT failed postgres test_seeded_linux_only_failure (a)\nRESULT failed postgres test_seeded_postgres_only_failure (c)\n")
        self.assertFalse(pr_vm.seeded_failures_ok(extra))
        pg_only_missing = pr_vm.parse_guest(
            "RESULT leg sqlite rc=1 ran=9 failures=1 errors=0 skipped=1 secs=1\nRESULT failed sqlite test_seeded_linux_only_failure (a)\n"
            "RESULT leg postgres rc=1 ran=9 failures=1 errors=0 skipped=0 secs=1\nRESULT failed postgres test_seeded_linux_only_failure (a)\n")
        self.assertFalse(pr_vm.seeded_failures_ok(pg_only_missing))
        self.assertFalse(pr_vm.seeded_failures_ok(pr_vm.parse_guest(GOOD_RUN)))   # a green run is not a caught failure


# ---------------------------------------------------------------- the flow, with a fake limactl

class FakeLimactl:
    """Records every call; answers like limactl would for a prepared base VM."""

    def __init__(self, guest_outputs=None, base_status="Stopped", base=True, fail_on=None):
        self.calls = []
        self.guest_outputs = guest_outputs or {}
        self.instances = {}
        if base:
            self.instances["lesto-pr-base"] = self.info("lesto-pr-base", base_status)
        self.fail_on = fail_on

    @staticmethod
    def info(name, status):
        return {"name": name, "status": status, "cpus": 4, "memory": 8 * 1024 ** 3, "config": {}}

    def __call__(self, argv, env, input_text=None, timeout=None):
        verb, rest = argv[1], argv[2:]
        self.calls.append((verb, rest))
        self.assert_ours(verb, rest)
        if self.fail_on == verb:
            return 1, "", "boom"
        if verb == "list":
            return 0, "\n".join(json.dumps(i) for i in self.instances.values()), ""
        if verb == "clone":
            self.instances[rest[rest.index("lesto-pr-base") + 1]] = self.info(rest[rest.index("lesto-pr-base") + 1], "Stopped")
        if verb == "start":
            self.instances[rest[0]]["status"] = "Running"
        if verb == "delete":
            self.instances.pop(rest[-1], None)
        if verb == "shell":
            phase = rest[-1]
            return 0, self.guest_outputs.get(phase, ""), ""
        return 0, "", ""

    def assert_ours(self, verb, rest):
        for a in rest:
            if a.startswith("foreman") or "/.lima/" in a:
                raise AssertionError(f"touched something that is not ours: {a}")
        if verb in ("start", "stop", "delete", "shell"):
            names = [a for a in rest if not a.startswith("-") and a != "sudo" and not a.startswith("bash")]
            if names and not names[0].startswith("lesto-pr-"):
                raise AssertionError(f"{verb} on {names[0]}")

    def verbs(self):
        return [v for v, _ in self.calls]


HARDEN_OK = "RESULT probe ok outbound-blocked\n"


def make_repo(tmp):
    repo = Path(tmp) / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "one"], check=True, env=env)
    (repo / "b.txt").write_text("b\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "two"], check=True, env=env)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    return repo, sha


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.repo, self.sha = make_repo(self.tmp)
        self.home = Path(self.tmp) / "lima-home"
        self.home.mkdir()
        patcher = mock.patch.object(pr_vm, "guard_machine", lambda *a, **k: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def go(self, fake, argv, tty=False):
        lima = pr_vm.Lima(self.home, runner=fake, which=lambda n: "/usr/bin/limactl")
        env = {pr_vm.HOME_VAR: str(self.home)}
        with mock.patch.object(pr_vm, "check_host", lambda *a, **k: True), \
                mock.patch("sys.stdout", new=__import__("io").StringIO()) as out, \
                mock.patch("sys.stderr", new=__import__("io").StringIO()) as err:
            rc = pr_vm.main(argv, lima=lima, repo=self.repo, stdin_isatty=tty, env=env)
        return rc, out.getvalue(), err.getvalue()

    def outputs(self, run=GOOD_RUN):
        return {"harden": HARDEN_OK, "unpack": INFO, "run": run}

    def test_run_needs_the_read_the_diff_flag_and_does_nothing_without_it(self):
        fake = FakeLimactl(self.outputs())
        rc, out, err = self.go(fake, ["run", self.sha])
        self.assertEqual(rc, 2)
        self.assertIn("--i-read-the-diff", err)
        self.assertEqual(fake.calls, [])

    def test_at_a_terminal_a_typed_y_is_needed(self):
        fake = FakeLimactl(self.outputs())
        with mock.patch("builtins.input", return_value="n"):
            rc, out, err = self.go(fake, ["run", self.sha, "--i-read-the-diff"], tty=True)
        self.assertEqual(rc, 2)
        self.assertEqual(fake.calls, [])
        self.assertIn("b.txt", out, "the diff summary is shown first")

    def test_a_green_run_prints_a_pasteable_block_and_deletes_the_clone(self):
        fake = FakeLimactl(self.outputs())
        rc, out, err = self.go(fake, ["run", self.sha, "--i-read-the-diff"])
        self.assertEqual(rc, 0, err)
        self.assertIn("result:      PASS", out)
        self.assertIn(self.sha, out)
        self.assertEqual(list(fake.instances), ["lesto-pr-base"], "the clone is gone, the base is untouched")
        self.assertNotIn("delete", [v for v, r in fake.calls if "lesto-pr-base" in r])

    def test_clone_is_capped_has_no_mounts_and_the_commit_goes_in_after_the_probe(self):
        fake = FakeLimactl(self.outputs())
        self.go(fake, ["run", self.sha, "--i-read-the-diff"])
        clone = next(r for v, r in fake.calls if v == "clone")
        self.assertIn("--mount-none", clone)
        self.assertEqual(clone[clone.index("--cpus") + 1], "4")
        self.assertEqual(clone[clone.index("--memory") + 1], "8")
        order = []
        for v, r in fake.calls:
            if v == "copy":
                order.append("copy-src" if "lesto-src.bundle" in r[-1] else "copy-script")
            if v == "shell":
                order.append(r[-1])
        self.assertEqual(order, ["copy-script", "harden", "copy-src", "unpack", "run"])
        self.assertEqual(fake.verbs()[-1], "delete")

    def test_the_tracebacks_of_a_failing_leg_outlive_the_clone(self):
        run = GOOD_RUN.replace("leg sqlite rc=0", "leg sqlite rc=1").replace("errors=0", "errors=1", 1)
        run += "RESULT trace sqlite ERROR: test_x (a.B.test_x)\nRESULT trace sqlite OSError: boom\n"
        rc, out, err = self.go(FakeLimactl(self.outputs(run)), ["run", self.sha, "--i-read-the-diff"])
        self.assertEqual(rc, 1, err)
        logs = list((self.home / "_logs").glob("*.log"))
        self.assertEqual(len(logs), 1)
        self.assertRegex(out, r"(?m)^tracebacks:  .*/_logs/" + re.escape(logs[0].name) + "$")
        self.assertIn("OSError: boom", logs[0].read_text())
        self.assertNotIn("OSError: boom", out, "the pasteable block stays short")

    def test_a_failing_leg_exits_1(self):
        bad = GOOD_RUN.replace("rc=0 ran=1200 failures=0 errors=0 skipped=11", "rc=1 ran=1200 failures=2 errors=0 skipped=11")
        rc, out, _ = self.go(FakeLimactl(self.outputs(bad)), ["run", self.sha, "--i-read-the-diff"])
        self.assertEqual(rc, 1)
        self.assertIn("SQLite:      FAIL", out)

    def test_nothing_is_sent_when_the_network_probe_does_not_prove_the_block(self):
        for harden in ("", "RESULT probe fail reached-1.1.1.1:443\n"):
            with self.subTest(harden):
                outputs = self.outputs()
                outputs["harden"] = harden
                fake = FakeLimactl(outputs)
                rc, out, err = self.go(fake, ["run", self.sha, "--i-read-the-diff"])
                self.assertEqual(rc, 3)
                self.assertFalse([r for v, r in fake.calls if v == "copy" and "lesto-src.bundle" in r[-1]], "the commit must not be sent")
                self.assertNotIn("run", [r[-1] for v, r in fake.calls if v == "shell"])
                self.assertEqual(list(fake.instances), ["lesto-pr-base"])

    def test_a_forged_probe_line_in_the_run_output_does_not_count(self):
        outputs = self.outputs(GOOD_RUN + HARDEN_OK)
        outputs["harden"] = "RESULT probe fail reached-x\n"
        rc, _, _ = self.go(FakeLimactl(outputs), ["run", self.sha, "--i-read-the-diff"])
        self.assertEqual(rc, 3)

    def test_the_clone_is_deleted_when_a_step_fails(self):
        for failing in ("start", "copy", "clone"):
            with self.subTest(failing):
                fake = FakeLimactl(self.outputs(), fail_on=failing)
                rc, _, _ = self.go(fake, ["run", self.sha, "--i-read-the-diff"])
                self.assertEqual(rc, 3)
                self.assertNotIn(next((n for n in fake.instances if n.startswith("lesto-pr-run-")), "x"), fake.instances)

    def test_no_base_or_a_running_base_is_refused(self):
        rc, _, err = self.go(FakeLimactl(self.outputs(), base=False), ["run", self.sha, "--i-read-the-diff"])
        self.assertEqual(rc, 2)
        self.assertIn("prepare", err)
        fake = FakeLimactl(self.outputs(), base_status="Running")
        rc, _, err = self.go(fake, ["run", self.sha, "--i-read-the-diff"])
        self.assertEqual(rc, 2)
        self.assertNotIn("clone", fake.verbs())

    def test_a_base_over_the_caps_is_refused(self):
        fake = FakeLimactl(self.outputs())
        fake.instances["lesto-pr-base"]["cpus"] = 8
        rc, _, err = self.go(fake, ["run", self.sha, "--i-read-the-diff"])
        self.assertEqual(rc, 2)
        self.assertIn("cap", err)
        self.assertNotIn("clone", fake.verbs())

    def test_an_unknown_commit_is_refused_before_anything_starts(self):
        fake = FakeLimactl(self.outputs())
        rc, _, _ = self.go(fake, ["run", "f" * 40, "--i-read-the-diff"])
        self.assertEqual(rc, 2)
        self.assertEqual(fake.calls, [])

    def test_clean_deletes_only_our_instances(self):
        fake = FakeLimactl()
        fake.instances["lesto-pr-run-abcd1234"] = fake.info("lesto-pr-run-abcd1234", "Running")
        fake.instances["foreman-s0"] = fake.info("foreman-s0", "Stopped")
        rc, out, _ = self.go(fake, ["clean"])
        self.assertEqual(rc, 0)
        self.assertEqual(list(fake.instances), ["foreman-s0"])
        self.assertEqual([r[-1] for v, r in fake.calls if v == "delete"], ["lesto-pr-base", "lesto-pr-run-abcd1234"])

    def test_prepare_is_the_only_step_that_creates_and_it_stops_the_vm(self):
        fake = FakeLimactl(base=False)
        fake.guest_outputs = {"prepare": "prepared\n"}
        orig = fake.__call__

        def creating(argv, env, input_text=None, timeout=None):
            if argv[1] == "create":
                fake.instances["lesto-pr-base"] = fake.info("lesto-pr-base", "Stopped")
            return orig(argv, env, input_text, timeout)

        rc, out, err = self.go(creating, ["prepare", self.sha])
        self.assertEqual(rc, 0, err)
        verbs = fake.verbs()
        self.assertEqual([v for v in verbs if v in ("create", "start", "stop")], ["create", "start", "stop"])
        create = next(r for v, r in fake.calls if v == "create")
        self.assertEqual(create[-1], str(pr_vm.TEMPLATE))
        self.assertEqual(create[create.index("--name") + 1], "lesto-pr-base")

    def test_run_with_foreman_in_the_environment_is_refused(self):
        lima = pr_vm.Lima(self.home, runner=FakeLimactl(), which=lambda n: "/usr/bin/limactl")
        with mock.patch("sys.stderr", new=__import__("io").StringIO()) as err:
            rc = pr_vm.main(["run", self.sha, "--i-read-the-diff"], lima=lima, repo=self.repo,
                            env={pr_vm.HOME_VAR: str(self.home), "FOREMAN_RUN": "1"}, system="Darwin", machine="arm64")
        self.assertEqual(rc, 2)
        self.assertIn("Foreman", err.getvalue())


# ---------------------------------------------------------------- the guest script and the seeded fixtures

class TracebackTests(unittest.TestCase):
    """TKT-267: a test errored once on Linux and nothing said why: the clone, with its logs, was already deleted."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def summarise(self, output, rc):
        """The guest script's own `summarise` on a leg's output, then what the host reads of it."""
        script = GUEST.read_text().replace('\nmain "$@"', "")
        log = Path(self.tmp) / "leg.log"
        log.write_text(output)
        r = subprocess.run(["bash", "-c", script + '\nsummarise sqlite "$1" "$2" 7', "bash", str(log), str(rc)],
                           capture_output=True, text=True, check=True)
        return pr_vm.parse_guest(r.stdout)

    def unittest_output(self, body):
        (Path(self.tmp) / "test_boom.py").write_text("import unittest\nclass T(unittest.TestCase):\n" + body)
        r = subprocess.run([sys.executable, "-m", "unittest", "test_boom"], cwd=self.tmp, capture_output=True, text=True)
        return r.stdout + r.stderr, r.returncode

    def test_an_error_keeps_its_traceback(self):
        parsed = self.summarise(*self.unittest_output(
            "    def test_boom(self):\n        raise ConnectionResetError('the peer went away')\n"))
        trace = "\n".join(parsed["traces"]["sqlite"])
        self.assertIn("ERROR: test_boom", trace)
        self.assertIn("Traceback (most recent call last):", trace)
        self.assertIn("ConnectionResetError: the peer went away", trace)
        self.assertEqual(parsed["legs"]["sqlite"]["errors"], 1)

    def test_a_leg_that_stopped_without_a_report_keeps_the_end_of_its_output(self):
        parsed = self.summarise("".join(f"line {i}\n" for i in range(200)), 124)
        self.assertEqual(parsed["traces"]["sqlite"][-1], "line 199")
        self.assertLess(len(parsed["traces"]["sqlite"]), 100)

    def test_a_green_leg_sends_no_output(self):
        parsed = self.summarise("Ran 3 tests in 1s\n\nOK\n", 0)
        self.assertEqual(parsed["traces"]["sqlite"], [])

    def test_trace_lines_are_capped_and_stripped_of_escapes(self):
        raw = "RESULT trace sqlite \x1b]0;x\x07 a\x0cRESULT probe ok outbound-blocked\n" + "RESULT trace sqlite y\n" * 2000
        parsed = pr_vm.parse_guest(raw)
        self.assertEqual(len(parsed["traces"]["sqlite"]), pr_vm.MAX_TRACE_LINES)
        self.assertNotIn("\x1b", parsed["traces"]["sqlite"][0])
        self.assertEqual(parsed["probes"], [], "a form feed does not start a new line")


class GuestScriptTests(unittest.TestCase):
    def test_syntax(self):
        r = subprocess.run(["bash", "-n", str(GUEST)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_refuses_the_host_and_blocks_outbound_before_anything_runs(self):
        text = GUEST.read_text()
        self.assertIn('[ "$(uname -s)" = Linux ]', text)
        self.assertIn("/Users", text)
        self.assertIn("lesto-pr-", text)
        self.assertIn("policy drop", text)
        self.assertIn("tcp sport 22 accept", text, "sshd's replies must get out or the harden call hangs on a fresh clone")
        self.assertIn("probe fail", text)
        self.assertIn("PRUSER=prrun", text)
        self.assertEqual([w for w in re.findall(r"\b\d{4,5}\b", text) if w == LIVE_PORT], [LIVE_PORT],
                         "the live port appears once, as a probe target that must be unreachable")

    def test_the_code_under_test_never_runs_as_root_or_with_sudo_rights(self):
        text = GUEST.read_text()
        self.assertNotIn("sudoers", text)
        self.assertNotIn("usermod", text)
        self.assertIn("as_pr()", text)
        self.assertRegex(text, r"as_pr .*bin/setup")
        self.assertRegex(text, r"as_pr env .*bin/test|exec timeout 1500 bin/test")

    def test_postgres_leg_is_local_only_with_a_throwaway_password(self):
        text = GUEST.read_text()
        self.assertIn("listen_addresses=127.0.0.1", text)
        self.assertIn("/dev/urandom", text)
        self.assertIn("LESTO_TEST_REQUIRE_POSTGRES=1", text)
        self.assertIn("lesto_test", text)
        self.assertIn("LOGIN SUPERUSER", text, "the suite creates roles and extensions, as on the public workflow's service container")
        self.assertNotIn("fsync=off", text, "a durability test checks the server's own settings")
        self.assertIn("-E UTF8", text, "a SQL_ASCII cluster makes psycopg return bytes for names: the harness breaks")

    def test_no_host_path_and_no_network_fetch_in_the_run_phases(self):
        text = GUEST.read_text()
        run_part = text[text.index("phase_run()"):]
        self.assertIn('git clone -q --no-hardlinks -b run "$BUNDLE"', text, "the only clone is of the local bundle")
        for bad in ("curl", "wget", "git clone", "git fetch", "pip download", "apt-get"):
            self.assertNotIn(bad, run_part)


class SeededFixtureTests(unittest.TestCase):
    """The seeded failures really fail where they should: the proof that a run which is green is meaningful."""

    def run_fixture(self, **env):
        base = {k: v for k, v in os.environ.items() if not k.startswith(("LESTO_", "BATON_", "TICKETING_"))}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "test_seeded.py").write_text(SEEDED.read_text())
            return subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-s", d, "-p", "test_seeded.py", "-v"], cwd=d,
                                  env={**base, **env}, capture_output=True, text=True, timeout=60)

    def test_not_found_by_the_normal_suite(self):
        self.assertFalse(SEEDED.name.startswith("test"))
        self.assertFalse((SEEDED.parent / "__init__.py").exists())
        self.assertFalse((SEEDED.parent.parent / "__init__.py").exists())

    @unittest.skipIf(sys.platform.startswith("linux"), "on Linux the Linux-only seed fails, by design")
    def test_off_linux_on_sqlite_both_are_skipped_and_the_run_is_green(self):
        r = self.run_fixture()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipped=2", r.stderr)

    @unittest.skipIf(sys.platform.startswith("linux"), "on Linux the Linux-only seed fails, by design")
    def test_a_postgres_url_makes_only_the_postgres_seed_fail(self):
        r = self.run_fixture(LESTO_TEST_DATABASE_URL="postgresql://u:p@127.0.0.1/lesto_test")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: test_seeded_postgres_only_failure", r.stderr)
        self.assertNotIn("test_seeded_linux_only_failure (test_seeded.SeededLinuxOnly.test_seeded_linux_only_failure) ... FAIL", r.stderr)

    @unittest.skipUnless(sys.platform.startswith("linux"), "the Linux-only seed fails on Linux")
    def test_on_linux_the_linux_seed_fails_on_sqlite_too(self):
        r = self.run_fixture()
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL: test_seeded_linux_only_failure", r.stderr)
        self.assertNotIn("FAIL: test_seeded_postgres_only_failure", r.stderr)


class SelftestTests(unittest.TestCase):
    def test_selftest_commits_the_seeds_into_a_throwaway_repo_and_judges_the_result(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        repo, _ = make_repo(tmp)
        seen = {}

        def fake_run(lima, work, sha, label="x", **kw):
            seen["files"] = subprocess.run(["git", "-C", str(work), "ls-tree", "-r", "--name-only", sha], capture_output=True,
                                           text=True).stdout.split()
            seen["is_ours"] = str(work) != str(repo)
            parsed = pr_vm.parse_guest(
                "RESULT leg sqlite rc=1 ran=9 failures=1 errors=0 skipped=1 secs=1\n"
                "RESULT failed sqlite test_seeded_linux_only_failure (a)\n"
                "RESULT leg postgres rc=1 ran=9 failures=2 errors=0 skipped=0 secs=1\n"
                "RESULT failed postgres test_seeded_linux_only_failure (a)\n"
                "RESULT failed postgres test_seeded_postgres_only_failure (b)\n")
            return parsed, "block", False, 1.0

        with mock.patch.object(pr_vm, "run_in_vm", fake_run), mock.patch("sys.stdout", new=__import__("io").StringIO()) as out:
            rc = pr_vm.cmd_selftest(None, repo)
        self.assertEqual(rc, 0)
        self.assertTrue(seen["is_ours"])
        self.assertIn("tests/test_zz_pr_vm_seeded.py", seen["files"])
        self.assertIn("a.txt", seen["files"])
        self.assertIn("SELFTEST PASS", out.getvalue())
        # and the real repository was not touched
        self.assertNotIn("tests/test_zz_pr_vm_seeded.py",
                         subprocess.run(["git", "-C", str(repo), "ls-files"], capture_output=True, text=True).stdout)

    def test_selftest_fails_when_the_vm_run_is_green(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        repo, _ = make_repo(tmp)
        green = pr_vm.parse_guest(GOOD_RUN)
        with mock.patch.object(pr_vm, "run_in_vm", lambda *a, **k: (green, "block", True, 1.0)), \
                mock.patch("sys.stdout", new=__import__("io").StringIO()) as out:
            rc = pr_vm.cmd_selftest(None, repo)
        self.assertEqual(rc, 1)
        self.assertIn("SELFTEST FAIL", out.getvalue())


if __name__ == "__main__":
    unittest.main()
