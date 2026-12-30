"""bin/lima-matrix, packaging/lima/*.yaml and guest-smoke.sh (TKT-191, TKT-204, TKT-207). STATIC CHECKS ONLY.

No VM is created or started here, and limactl is never asked to do anything but `validate` (when installed, with a
throwaway LIMA_HOME). What is enforced is the isolation promise of the VM matrix, so that an edit cannot quietly
break it: the templates mount nothing from the host, forward no port, name no live path and no live port, are arm64
and native, and have CPU, memory and disk caps; the script only deletes VMs it named itself, only reaches a VM over
`limactl copy` and `limactl shell`, and has the four sub-commands.
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import ROOT, SHELLCHECK, clean_env

SCRIPT = ROOT / "bin" / "lima-matrix"
GUEST = ROOT / "packaging" / "lima" / "guest-smoke.sh"
TEMPLATE_DIR = ROOT / "packaging" / "lima"
TEMPLATES = sorted(TEMPLATE_DIR.glob("*.yaml"))
BASH = shutil.which("bash")
LIVE_PORT = "7" + "777"   # not spelled out, so that this file passes its own check
FORBIDDEN_PATHS = ("Mobile Documents", "iCloud", "/Users/", "data/", "~")


def code_lines(path):
    """The lines that are not comments."""
    return [ln for ln in path.read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def top_level(path, key):
    """The value after `key:` on a top-level line of a template, or None."""
    for ln in code_lines(path):
        m = re.match(rf"^{re.escape(key)}:\s*(.*)$", ln)
        if m:
            return m.group(1).strip()
    return None


class TemplateIsolation(unittest.TestCase):
    def test_the_four_distros_are_there(self):
        self.assertEqual([p.name for p in TEMPLATES], ["debian-12.yaml", "fedora.yaml", "rocky-9.yaml", "ubuntu-24.04.yaml"])

    def test_no_host_mount(self):
        for p in TEMPLATES:
            with self.subTest(p.name):
                text = "\n".join(code_lines(p))
                self.assertEqual(top_level(p, "mounts"), "[]", "mounts must be an explicit empty list")
                self.assertNotIn("location:", text, "a mount location")
                self.assertNotIn("_default/mounts", text, "the default mounts template mounts the home folder")
                self.assertNotIn("mountPoint", text)
                self.assertNotIn("mountType", text)
                self.assertEqual(top_level(p, "plain"), "true")

    def test_no_port_forwarding_and_no_live_port(self):
        for p in TEMPLATES:
            with self.subTest(p.name):
                text = "\n".join(code_lines(p))
                self.assertNotIn(LIVE_PORT, p.read_text())
                self.assertNotIn("hostPort", text)
                self.assertNotIn("hostSocket", text)
                self.assertNotIn("guestSocket", text)
                self.assertIn("guestPortRange: [1, 65535]", text)
                self.assertRegex(text, r"guestPortRange: \[1, 65535\]\n\s+ignore: true")

    def test_no_live_paths(self):
        for p in TEMPLATES:
            with self.subTest(p.name):
                text = "\n".join(code_lines(p))
                for bad in FORBIDDEN_PATHS:
                    self.assertNotIn(bad, text)

    def test_native_arm64_with_caps(self):
        for p in TEMPLATES:
            with self.subTest(p.name):
                self.assertEqual(top_level(p, "arch"), "aarch64")
                self.assertEqual(top_level(p, "vmType"), "vz")
                self.assertLessEqual(int(top_level(p, "cpus")), 2)
                mem = re.fullmatch(r"(\d+)GiB", top_level(p, "memory"))
                self.assertTrue(mem and int(mem.group(1)) <= 2, "memory cap")
                disk = re.fullmatch(r"(\d+)GiB", top_level(p, "disk"))
                self.assertTrue(disk and int(disk.group(1)) <= 12, "disk cap")

    def test_images_come_from_limas_pinned_list(self):
        for p in TEMPLATES:
            with self.subTest(p.name):
                bases = re.findall(r"^- (template:\S+)$", "\n".join(code_lines(p)), re.M)
                self.assertEqual(len(bases), 1)
                self.assertRegex(bases[0], r"^template:_images/[a-z0-9.-]+$")

    def test_no_ssh_agent_or_host_keys(self):
        for p in TEMPLATES:
            with self.subTest(p.name):
                text = "\n".join(code_lines(p))
                self.assertIn("forwardAgent: false", text)
                self.assertIn("loadDotSSHPubKeys: false", text)

    @unittest.skipUnless(shutil.which("limactl"), "limactl is not installed")
    def test_limactl_validates_them(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(clean_env(), LIMA_HOME=home, HOME=os.environ.get("HOME", home), PATH=os.environ["PATH"])
            r = subprocess.run(["limactl", "validate"] + [str(p) for p in TEMPLATES], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class ScriptShape(unittest.TestCase):
    def test_bash_syntax(self):
        for p in (SCRIPT, GUEST):
            with self.subTest(p.name):
                r = subprocess.run([BASH, "-n", str(p)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(SHELLCHECK, "shellcheck is not installed")
    def test_shellcheck(self):
        r = subprocess.run([SHELLCHECK, "-S", "warning", "-e", "SC2086,SC2154,SC2162,SC2012", str(SCRIPT), str(GUEST)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_executable_with_a_shebang(self):
        for p in (SCRIPT, GUEST):
            self.assertTrue(os.access(p, os.X_OK), p.name)
            self.assertEqual(p.read_text().splitlines()[0], "#!/bin/bash")

    def test_never_names_the_live_port_or_paths(self):
        for p in (SCRIPT, GUEST):
            text = "\n".join(code_lines(p))
            self.assertNotIn(LIVE_PORT, p.read_text(), p.name)
            for bad in ("Mobile Documents", "iCloud", "/data/", "data/lesto"):
                self.assertNotIn(bad, text, f"{p.name}: {bad}")

    def test_only_the_safe_limactl_verbs_and_no_mounts_or_forwards(self):
        text = "\n".join(code_lines(SCRIPT))
        said = "\n".join(ln for ln in code_lines(SCRIPT) if not re.search(r"\b(die|warn|say)\b", ln))
        verbs = set(re.findall(r"\blimactl (\w+)", said))
        self.assertEqual(verbs - {"validate", "create", "start", "stop", "delete", "list", "copy", "shell"}, set(),
                         "an unexpected limactl verb")
        for bad in ("--mount", "--set", "port-forward", "ssh -L", "ssh -R", "sudo rm", "rm -rf"):
            self.assertNotIn(bad, text)
        self.assertIn("limactl copy", text)
        self.assertIn("--tty=false", text)

    def test_delete_is_fenced_to_its_own_instances(self):
        text = SCRIPT.read_text()
        self.assertIn("PREFIX=lesto-mx-", text)
        self.assertRegex(text, r'case \$n in "\$PREFIX"\*\) ;; \*\) die 2 "refusing to delete')
        self.assertIn('LIMA_HOME=${LESTO_MATRIX_LIMA_HOME:-$HOME/.lima-lesto-matrix}', text)

    def test_the_four_subcommands_and_distros(self):
        text = SCRIPT.read_text()
        for word in ("create)", "list)", "smoke)", "destroy)", "debian12", "ubuntu2404", "rocky9", "fedora"):
            self.assertIn(word, text)

    def test_the_smoke_covers_every_step(self):
        guest = GUEST.read_text()
        for step in ("install", "status", "port", "health", "admin", "repair", "uninstall", "purge"):
            self.assertRegex(guest, rf'(ok|fail)\s+"?[^\n]*{step}', step)
        self.assertIn("--purge --yes", guest)
        self.assertIn("LESTO_PORT", guest)       # the port comes from the config
        self.assertIn("/api/v1/health", guest)

    def test_the_admin_step_creates_the_first_administrator_as_root_and_checks_the_owner(self):
        """TKT-257: the password goes in on standard input, is never an argument, and no file in the data dir may
        end up owned by anyone but the service account."""
        guest = GUEST.read_text()
        self.assertIn("setup --first-admin --admin smoke-admin --password-stdin", guest)
        self.assertIn("printf '%s\\n' \"$pw\" | ", guest)
        self.assertNotRegex(guest, r"--password[ =][^-s]")
        self.assertIn('find "$DATA_DIR" ! -user lesto', guest)
        self.assertIn('check)     phase_check ""; phase_admin ;;', guest)


class ScriptRuns(unittest.TestCase):
    """Only the paths that cannot reach limactl: help and refusals."""

    def run_script(self, *args, path=None):
        env = dict(clean_env(), HOME=tempfile.gettempdir())
        if path is not None:
            env["PATH"] = path
        return subprocess.run([BASH, str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=30)

    def test_help_exits_0(self):
        r = self.run_script("help")
        self.assertEqual(r.returncode, 0)
        for word in ("create", "list", "smoke", "destroy"):
            self.assertIn(word, r.stdout)

    def test_unknown_command_exits_2(self):
        self.assertEqual(self.run_script("frobnicate").returncode, 2)

    def test_unknown_distro_exits_2_before_anything(self):
        with tempfile.TemporaryDirectory() as bindir:
            fake = Path(bindir) / "limactl"
            fake.write_text("#!/bin/sh\necho limactl was called >&2\nexit 9\n")
            fake.chmod(0o755)
            r = self.run_script("destroy", "slackware", path=f"{bindir}:/usr/bin:/bin")
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertNotIn("limactl was called", r.stderr)

    def test_without_limactl_it_refuses(self):
        r = self.run_script("list", path="/usr/bin:/bin")
        self.assertIn(r.returncode, (2, 127))

    def test_guest_script_refuses_to_run_as_non_root_or_on_a_mac(self):
        r = subprocess.run([BASH, str(GUEST), "purge"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)


def script_functions():
    """bin/lima-matrix without its final `main "$@"`, so a test can source it and call one function."""
    lines = SCRIPT.read_text().splitlines()
    assert lines[-1] == 'main "$@"'
    return "\n".join(lines[:-1])


class NoStrayDeletes(unittest.TestCase):
    def test_no_rm_in_the_script_only_the_empty_folder_rmdir(self):
        for p in (SCRIPT, GUEST):
            for ln in code_lines(p):
                code = ln.split(" #")[0]
                if p is GUEST and "rm -rf \"$WORK/zip\" \"$WORK/dir\"" in code:
                    continue   # the guest's own scratch folder under /root/lesto-matrix
                with self.subTest(f"{p.name}: {ln.strip()}"):
                    self.assertNotRegex(code, r"(^|[;&|({]|\s)(sudo\s+)?(rm|unlink|shred|find\b.*-delete)(\s|$)")
        rmdirs = [ln for ln in code_lines(SCRIPT) if re.search(r"\brmdir\b", ln)]
        self.assertEqual([ln.strip() for ln in rmdirs], ['rmdir "$LIMA_HOME" 2>/dev/null'])


class DestroyBehaviour(unittest.TestCase):
    """destroy with a fake limactl on PATH that records every call; no real VM is involved."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.calls = root / "calls.txt"
        self.bindir = root / "bin"
        self.bindir.mkdir()
        fake = self.bindir / "limactl"
        fake.write_text(
            "#!/bin/sh\n"
            'echo "$@" >> "$CALLS"\n'
            'if [ "$1" = list ]; then echo Running; fi\n'
            "exit 0\n")
        fake.chmod(0o755)

    def destroy(self, *names):
        env = dict(clean_env(), HOME=self.tmp.name, CALLS=str(self.calls), LESTO_MATRIX_LIMA_HOME=str(Path(self.tmp.name) / "lh"),
                   PATH=f"{self.bindir}:/usr/bin:/bin")
        r = subprocess.run([BASH, str(SCRIPT), "destroy", *names], capture_output=True, text=True, env=env, timeout=30)
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return r, calls

    def deletes(self, calls):
        return [c for c in calls if c.startswith("delete")]

    def test_one_distro_deletes_exactly_its_own_instance(self):
        r, calls = self.destroy("fedora")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.deletes(calls), ["delete --force lesto-mx-fedora"])

    def test_all_distros_only_ever_reach_lesto_mx_names(self):
        r, calls = self.destroy()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(self.deletes(calls)), sorted(
            f"delete --force lesto-mx-{d}" for d in ("debian12", "ubuntu2404", "rocky9", "fedora")))
        for c in calls:
            for token in c.split():
                if token.startswith(("lesto", "default")) or token.endswith(("fedora", "rocky9")):
                    self.assertTrue(token.startswith("lesto-mx-"), c)

    def test_unknown_or_foreign_names_are_refused_before_any_call(self):
        for names in (("default",), ("lesto-mx-fedora",), ("fedora", "default"), ("fedora", "../x"), ("--all",), ("fedora;rm",)):
            with self.subTest(names=names):
                r, calls = self.destroy(*names)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual(self.deletes(calls), [])
                self.assertEqual(calls, [], "limactl must not be touched when a name is refused")
                if self.calls.exists():
                    self.calls.unlink()


class ResultParser(unittest.TestCase):
    """The host never evaluates guest text: only known steps and PASS|FAIL|SKIP are taken."""

    def parse(self, guest_output, marker):
        prog = script_functions() + f"""
RES_x_install=SKIP
parse_results debian12 <<'EOF'
{guest_output}
EOF
for s in $STEPS; do echo "$s=$(result_of debian12 $s)"; done
"""
        return subprocess.run([BASH, "-c", prog], capture_output=True, text=True, env=dict(clean_env(), PATH="/usr/bin:/bin"), timeout=30)

    def test_crafted_lines_execute_nothing_and_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "pwn"
            evil = "\n".join([
                f"RESULT x;touch {marker} PASS",
                f"RESULT install;touch {marker} PASS",
                f"RESULT install PASS;touch {marker}",
                f"RESULT $(touch {marker}) PASS",
                f"RESULT port `touch {marker}`",
                "RESULT bogus PASS",
                "RESULT status MAYBE",
                "NOTRESULT health FAIL",
                "RESULT RES_debian12_install PASS",
            ])
            r = self.parse(evil, marker)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(marker.exists(), "guest text was executed")
            self.assertEqual(r.stdout.split(), [f"{s}=SKIP" for s in "install status port health admin repair uninstall purge".split()])

    def test_hostile_step_names_set_no_variable_and_run_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "pwn"
            evil = "\n".join([
                f"RESULT x[$(touch {marker})] PASS",
                f"RESULT x[`touch {marker}`] PASS",
                f"RESULT x[0$(touch {marker})] FAIL",
                "RESULT a b PASS",
                "RESULT PATH PASS",
                "RESULT IFS PASS",
                "RESULT debian12_install PASS",
                "RESULT install[0] PASS",
            ])
            prog = script_functions() + f"""
PATH_BEFORE=$PATH; IFS_BEFORE=$IFS
parse_results debian12 <<'EOF'
{evil}
EOF
[ "$PATH" = "$PATH_BEFORE" ] && [ "$IFS" = "$IFS_BEFORE" ] || echo CHANGED-ENV
compgen -A variable | grep -E '^RES_' || true
"""
            r = subprocess.run([BASH, "-c", prog], capture_output=True, text=True,
                               env=dict(clean_env(), PATH="/usr/bin:/bin"), timeout=30)
            self.assertFalse(marker.exists(), "guest text was executed")
            self.assertEqual(r.stdout.strip(), "", "a variable was set or the environment changed: " + r.stdout + r.stderr)

    def test_good_lines_are_taken_and_the_last_one_wins(self):
        r = self.parse("noise\nRESULT install PASS exit 0\nRESULT health FAIL no 200\nRESULT health PASS later\nRESULT repair SKIP", None)
        got = dict(x.split("=") for x in r.stdout.split())
        self.assertEqual((got["install"], got["health"], got["repair"], got["purge"]), ("PASS", "PASS", "SKIP", "SKIP"))

    def test_no_eval_is_left_in_the_script(self):
        self.assertNotRegex("\n".join(code_lines(SCRIPT)), r"\beval\b")


class SmokeKeepsResults(unittest.TestCase):
    """TKT-281: smoke_one must see what parse_results recorded. With a pipe into the function the RES_ variables
    were set in a subshell and lost, so the table was all SKIP and nothing after `install` ran. limactl is a shell
    function here that plays the guest; no VM and no real limactl is involved."""

    PHASES = "unpack install check repair uninstall purge".split()

    def smoke(self, guest_cases):
        with tempfile.TemporaryDirectory() as d:
            prog = script_functions() + f"""
OUT={d}; CALLS={d}/calls.txt; : > "$CALLS"
limactl() {{
    case $1 in
        list) echo Running ;;
        copy|start|stop) ;;
        shell)   # limactl shell <inst> -- sudo bash <script> <phase>
            echo "${{@: -1}}" >> "$CALLS"
            case ${{@: -1}} in
{guest_cases}
            esac ;;
        *) echo "unexpected limactl $*" >&2; return 9 ;;
    esac
}}
smoke_one ubuntu2404 /nonexistent/lesto-0-linux-arm64.zip
print_table ubuntu2404; echo "table_rc=$?"
"""
            r = subprocess.run(["/bin/bash" if os.access("/bin/bash", os.X_OK) else BASH, "-c", prog], capture_output=True,
                               text=True, env=dict(clean_env(), PATH="/usr/bin:/bin", HOME=d), timeout=30)
            calls = (Path(d) / "calls.txt").read_text().split()
            log = (Path(d) / "ubuntu2404.log").read_text()
        row = [ln.split() for ln in r.stdout.splitlines() if ln.startswith("ubuntu2404")]
        self.assertEqual(len(row), 1, r.stdout + r.stderr)
        return r, row[0][1:], calls, log

    def test_a_healthy_guest_gives_an_all_pass_row_and_every_phase_runs(self):
        r, row, calls, log = self.smoke("""
                unpack) echo unpacked ;;
                install) echo "some installer noise"; echo "RESULT install PASS exit 0" ;;
                check) echo "RESULT status PASS"; echo "RESULT port PASS 7801"; echo "RESULT health PASS 200"; echo "RESULT admin PASS" ;;
                repair) echo "RESULT repair PASS" ;;
                uninstall) echo "RESULT uninstall PASS" ;;
                purge) echo "RESULT purge PASS" ;;""")
        self.assertEqual(r.stderr, "")
        self.assertEqual(row, ["PASS"] * 8, r.stdout)
        self.assertEqual(calls, self.PHASES, "every phase must run once, in order")
        self.assertIn("table_rc=0", r.stdout)
        self.assertIn("RESULT install PASS", log)

    def test_a_failed_install_shows_fail_and_goes_straight_to_the_clean_up(self):
        r, row, calls, _ = self.smoke("""
                unpack) echo unpacked ;;
                install) echo "RESULT install FAIL exit 1"; return 1 ;;
                uninstall) echo "RESULT uninstall PASS" ;;
                purge) echo "RESULT purge PASS" ;;
                *) echo "RESULT status PASS" ;;""")
        self.assertEqual(row, ["FAIL"] + ["SKIP"] * 7, r.stdout)
        self.assertEqual(calls, ["unpack", "install", "uninstall", "purge"])
        self.assertIn("table_rc=1", r.stdout)

    def test_a_mixed_run_reports_each_step_as_the_guest_said(self):
        r, row, calls, _ = self.smoke("""
                unpack) : ;;
                install) echo "RESULT install PASS" ;;
                check) echo "RESULT status PASS"; echo "RESULT port PASS"; echo "RESULT health FAIL no 200" ;;
                repair) echo "RESULT repair SKIP" ;;
                uninstall) echo "RESULT uninstall PASS" ;;
                purge) echo "RESULT purge PASS" ;;""")
        self.assertEqual(row, ["PASS", "PASS", "PASS", "FAIL", "SKIP", "SKIP", "PASS", "PASS"], r.stdout)
        self.assertEqual(calls, self.PHASES)
        self.assertIn("table_rc=1", r.stdout)

    def test_no_function_that_sets_results_is_fed_by_a_pipe(self):
        for ln in code_lines(SCRIPT):
            self.assertNotRegex(ln.split(" #")[0], r"\|\s*(parse_results|record)\b", "a pipe runs it in a subshell: " + ln.strip())


class GuestUnpack(unittest.TestCase):
    def test_unpack_uses_unzip_and_verifies_both_scripts(self):
        text = "\n".join(code_lines(GUEST))
        self.assertNotIn("python3 -m zipfile", text)
        self.assertRegex(text, r"unzip -q \"\$ZIP\"")
        self.assertIn("apt-get install -y unzip", text)
        self.assertIn("dnf install -y unzip", text)
        body = text[text.index("unpack() {"):text.index("dir() {")]
        self.assertIn('-f "$DIR/install.sh"', body)
        self.assertIn('-f "$DIR/uninstall.sh"', body)
        self.assertIn('-x "$DIR/install.sh"', body)

    def test_host_stops_when_the_unpack_fails(self):
        text = SCRIPT.read_text()
        self.assertRegex(text, r'\[ "\$phase" = unpack \] && \[ "\$rc" != 0 \]')

    def test_zip_extraction_keeps_modes_and_symlinks(self):
        """Why unzip: python's zipfile drops them (checked on a zip written the way bin/build-release writes one)."""
        unzip = shutil.which("unzip")
        if not unzip:
            self.skipTest("unzip is not installed")
        import stat
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            zp = Path(d) / "t.zip"
            with zipfile.ZipFile(zp, "w") as zf:
                zi = zipfile.ZipInfo("top/bin/tool"); zi.create_system = 3; zi.external_attr = (stat.S_IFREG | 0o755) << 16
                zf.writestr(zi, "#!/bin/sh\n")
                zi = zipfile.ZipInfo("top/bin/link"); zi.create_system = 3; zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(zi, "tool")
            out = Path(d) / "out"
            subprocess.run([unzip, "-q", str(zp), "-d", str(out)], check=True)
            self.assertTrue(os.access(out / "top/bin/tool", os.X_OK))
            self.assertTrue((out / "top/bin/link").is_symlink())


if __name__ == "__main__":
    unittest.main()
