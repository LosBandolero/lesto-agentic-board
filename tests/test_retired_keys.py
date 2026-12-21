"""tests/check_retired_keys.py (TKT-172): lists live keys that are also retired, read-only, on a SQLite file."""
import hashlib
import subprocess
import unittest

from harness import PYTHON, ROOT, Server, clean_env, sqlite_only
from check_retired_keys import live_and_retired


@sqlite_only("reads a SQLite file directly")
class RetiredKeyCheck(unittest.TestCase):
    def test_lists_only_keys_that_are_live_and_retired_and_changes_nothing(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        srv.start()
        for key in ("AA", "BB"):
            srv.ok("POST", "/api/projects", {"key": key, "name": f"Project {key}"})
        srv.ok("POST", "/api/v1/projects", {"key": "GONE", "name": "Deleted"})
        self.assertEqual(srv.request("DELETE", "/api/v1/projects/GONE?actor=t")[0], 204)
        srv.stop()
        self.assertEqual(live_and_retired(srv.db), [])   # a deleted key alone is not a problem
        # what the pre-TKT-172 legacy route could leave behind: a live project on a retired key
        srv.sql("INSERT INTO retired_project_keys (key, retired_at) VALUES (?, ?)", ("AA", "2026-11-01T00:00:00Z"))
        before = hashlib.sha256(srv.db.read_bytes()).hexdigest()
        self.assertEqual([r[:2] for r in live_and_retired(srv.db)], [("AA", "Project AA")])
        r = subprocess.run([PYTHON, str(ROOT / "tests" / "check_retired_keys.py"), str(srv.db)], env=clean_env(),
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(r.stdout.startswith("AA\tProject AA\tretired "), r.stdout)
        self.assertIn("1 key(s) both live and retired", r.stderr)
        self.assertEqual(hashlib.sha256(srv.db.read_bytes()).hexdigest(), before, "read-only")


if __name__ == "__main__":
    unittest.main()
