"""/static/ must never serve a file outside static/ (TKT-69): raw paths, dot segments, encoded variants. And a
missing page module (TKT-165)."""
import contextlib
import http.client
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import PYTHON, ROOT, Server, ServerTestCase

SERVER_SRC = (ROOT / "server.py").read_bytes()


def raw_get(srv, path):
    """GET exactly this path (http.client sends it as-is, no normalising). Returns (status, body)."""
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)) as conn:
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.read()


class StaticTraversal(ServerTestCase):
    ATTEMPTS = [
        "/static/../server.py",
        "/static/./../server.py",
        "/static/faces/../../server.py",
        "/static/../../../../../../etc/passwd",
        "/static//etc/passwd",                 # STATIC / "/etc/passwd" would be absolute
        "/static/%2e%2e/server.py",
        "/static/%2E%2E/server.py",
        "/static/%2e%2e%2fserver.py",
        "/static/..%2fserver.py",
        "/static/..%2Fserver.py",
        "/static/..%5cserver.py",
        "/static/%252e%252e/server.py",        # double-encoded
        "/static/..",
        "/static/",
        "/static/faces/",
    ]

    def test_static_files_are_served(self):
        """Guard against a vacuous pass: a real static file still comes back."""
        status, body = raw_get(self.srv, "/static/favicon.svg")
        self.assertEqual(status, 200)
        self.assertEqual(body, (ROOT / "static" / "favicon.svg").read_bytes())

    def test_traversal_is_refused(self):
        marker = b"def do_GET"
        self.assertIn(marker, SERVER_SRC)
        for path in self.ATTEMPTS:
            with self.subTest(path=path):
                status, body = raw_get(self.srv, path)
                self.assertIn(status, (403, 404))
                self.assertNotIn(marker, body)
                self.assertNotIn(b"root:", body)


class MissingModule(unittest.TestCase):
    """TKT-165: a deploy can leave one of the page's modules missing for a moment. A copy of the app with
    static/js/cards.js gone, on a throwaway server: the page still loads its watchdog (static/boot.js), the module
    is a 404, the watchdog's cache-busting retry URL serves the page, and once the file is back it is served and
    the build stamp changes. What the watchdog does in the browser is tested in test_ui_logic.BootTests."""

    def setUp(self):
        self.app = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.app, True)
        for name in ("server.py", "VERSION"):
            shutil.copy2(ROOT / name, self.app / name)
        (self.app / "bin").mkdir()
        shutil.copy2(ROOT / "bin" / "start", self.app / "bin" / "start")  # a checkout: lesto/ is imported from here
        for name in ("lesto", "docs"):
            (self.app / name).symlink_to(ROOT / name)
        shutil.copytree(ROOT / "static", self.app / "static")
        self.module = self.app / "static" / "js" / "cards.js"
        self.saved = self.module.read_bytes()
        self.module.unlink()
        app = self.app

        class CopyServer(Server):
            def spawn(self):
                log = open(self.log_path, "a")
                try:
                    return subprocess.Popen([PYTHON, "-u", str(app / "server.py")], cwd=self.dir, env=self.env(),
                                            stdout=log, stderr=subprocess.STDOUT)
                finally:
                    log.close()

        self.srv = CopyServer(dialect="sqlite")
        self.addCleanup(self.srv.cleanup)
        self.srv.start()

    def test_missing_module_then_recovery(self):
        status, page = raw_get(self.srv, "/")
        self.assertEqual(status, 200)
        self.assertIn(b'<script src="/static/boot.js"></script>\n<script type="module" src="/static/js/main.js">', page)
        self.assertEqual(raw_get(self.srv, "/static/boot.js"), (200, (ROOT / "static" / "boot.js").read_bytes()))
        self.assertEqual(raw_get(self.srv, "/static/js/cards.js")[0], 404)
        self.assertEqual(raw_get(self.srv, "/?lesto-retry=1&lesto-retry-t=1731370000000"), (200, page))
        build = self.srv.get("/api/meta")["build"]

        self.module.write_bytes(self.saved)  # the deploy finishes
        self.assertEqual(raw_get(self.srv, "/static/js/cards.js"), (200, self.saved))
        self.assertNotEqual(self.srv.get("/api/meta")["build"], build, "open tabs see a new build and reload")
