"""TKT-279: shell scripts that no other test lints stay free of shellcheck warnings.

bin/install-service, bin/restore and packaging/pr-vm/guest-run.sh had warnings nobody saw, because only the
installer (tests/test_installer.py) and the Lima matrix (tests/test_lima_matrix.py) were linted. No code is
excluded here: a new warning is fixed in the script, or silenced there with a `# shellcheck disable=` line that
says why. CI runs this with --require test_shellcheck, so it cannot skip there (TKT-278).
"""
import shutil
import subprocess
import unittest

from harness import ROOT, SHELLCHECK

BASH = shutil.which("bash") or "/bin/bash"
SCRIPTS = ("bin/install-service", "bin/restore", "packaging/pr-vm/guest-run.sh")
# TKT-286: the CI scripts, all POSIX sh. A comment in ci/test-macos that began "# shellcheck on PATH ..." was read
# by shellcheck as a directive (SC1073/SC1072) and no test saw it.
SH_SCRIPTS = ("ci/dco", "ci/find-python", "ci/publish-check", "ci/publish-smoke", "ci/test-macos", "ci/wheel")
# TKT-291: ci/test-macos is private-only (foreman.yml's test step; bin/export-public.manifest removes it), so the public
# tree has no such file. A private-only script is linted where it exists; in the private tree, which has the export
# manifest, every declared script must exist, so a deleted or renamed one cannot drop out of the lint unnoticed.
PRIVATE_ONLY = ("ci/test-macos",)
IS_PRIVATE_TREE = (ROOT / "bin" / "export-public.manifest").exists()
SH_SCRIPTS = tuple(n for n in SH_SCRIPTS if n not in PRIVATE_ONLY or (ROOT / n).exists())


class Lint(unittest.TestCase):
    @unittest.skipUnless(IS_PRIVATE_TREE, "the public tree has no private-only scripts")
    def test_private_only_scripts_exist_in_the_private_tree(self):
        for name in PRIVATE_ONLY:
            with self.subTest(name):
                self.assertTrue((ROOT / name).is_file(), f"{name} is gone: drop it from PRIVATE_ONLY and the manifest")

    def test_bash_syntax(self):
        for name in SCRIPTS:
            with self.subTest(name):
                self.assertEqual((ROOT / name).read_text().splitlines()[0], "#!/bin/bash")
                r = subprocess.run([BASH, "-n", str(ROOT / name)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_sh_syntax(self):
        for name in SH_SCRIPTS:
            with self.subTest(name):
                self.assertEqual((ROOT / name).read_text().splitlines()[0], "#!/bin/sh")
                r = subprocess.run(["/bin/sh", "-n", str(ROOT / name)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_every_ci_script_is_linted(self):
        """A script added to ci/ joins SH_SCRIPTS (or SCRIPTS); ci/dco-baseline is a commit id, not a script."""
        found = sorted(f"ci/{p.name}" for p in (ROOT / "ci").iterdir()
                       if p.is_file() and p.read_bytes().startswith(b"#!"))
        self.assertEqual(found, sorted(n for n in SCRIPTS + SH_SCRIPTS if n.startswith("ci/")))

    @unittest.skipUnless(SHELLCHECK, "shellcheck is not installed (bash -n and sh -n above still ran)")
    def test_shellcheck(self):
        r = subprocess.run([SHELLCHECK, "-S", "warning", *SCRIPTS, *SH_SCRIPTS], cwd=ROOT, capture_output=True,
                           text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(SHELLCHECK, "shellcheck is not installed")
    def test_shellcheck_would_catch_a_comment_read_as_a_directive(self):
        """TKT-286: the comment ci/test-macos had fails the lint, so it cannot come back unnoticed."""
        bad = "#!/bin/sh\n# the lints must run (the harness finds\n# shellcheck on PATH), so this fails\nexit 0\n"
        r = subprocess.run([SHELLCHECK, "-S", "warning", "-"], input=bad, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("SC1073", r.stdout)

    @unittest.skipUnless(SHELLCHECK, "shellcheck is not installed")
    def test_shellcheck_would_catch_what_was_fixed(self):
        """The lint is live: an unused variable in a script of this kind fails it (the guest-run.sh warning)."""
        bad = "#!/bin/bash\nprintf 'a b\\n' | while read -r kind name; do echo \"$name\"; done\n"
        r = subprocess.run([SHELLCHECK, "-S", "warning", "-"], input=bad, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("SC2034", r.stdout)


if __name__ == "__main__":
    unittest.main()
