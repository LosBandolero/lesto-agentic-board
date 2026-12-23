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


class Lint(unittest.TestCase):
    def test_bash_syntax(self):
        for name in SCRIPTS:
            with self.subTest(name):
                self.assertEqual((ROOT / name).read_text().splitlines()[0], "#!/bin/bash")
                r = subprocess.run([BASH, "-n", str(ROOT / name)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(SHELLCHECK, "shellcheck is not installed (bash -n above still ran)")
    def test_shellcheck(self):
        r = subprocess.run([SHELLCHECK, "-S", "warning", *SCRIPTS], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(SHELLCHECK, "shellcheck is not installed")
    def test_shellcheck_would_catch_what_was_fixed(self):
        """The lint is live: an unused variable in a script of this kind fails it (the guest-run.sh warning)."""
        bad = "#!/bin/bash\nprintf 'a b\\n' | while read -r kind name; do echo \"$name\"; done\n"
        r = subprocess.run([SHELLCHECK, "-S", "warning", "-"], input=bad, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("SC2034", r.stdout)


if __name__ == "__main__":
    unittest.main()
