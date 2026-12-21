"""ci/find-python: the fixed install locations first, then python3.N from PATH (what ci/wheel relies on)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import ROOT

SCRIPT = ROOT / "ci" / "find-python"


def run(version, path_dir=None):
    env = {"PATH": f"{path_dir}:/usr/bin:/bin" if path_dir else "/usr/bin:/bin"}
    return subprocess.run(["/bin/sh", str(SCRIPT), version], capture_output=True, text=True, env=env, timeout=30)


class FindPython(unittest.TestCase):
    def stub(self, tmp, name, code):
        p = Path(tmp) / name
        p.write_text(f"#!/bin/sh\nexit {code}\n")
        p.chmod(0o755)
        return p

    def test_usage_errors(self):
        for bad in ("", "3", "python3", "3.x", "4.1"):
            r = run(bad)
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("usage", r.stderr)

    def test_a_python_on_path_is_found_when_no_fixed_location_has_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = self.stub(tmp, "python3.77", 0)
            r = run("3.77", tmp)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, str(p)), r.stderr)

    def test_a_python_on_path_of_another_version_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.stub(tmp, "python3.77", 1)       # the stub says it is not 3.77
            r = run("3.77", tmp)
            self.assertEqual(r.returncode, 1)
            self.assertIn("no Python 3.77", r.stderr)

    def test_nothing_found(self):
        r = run("3.77")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
