"""No internals in responses (TKT-55): generic 500s with an id that leads to server.log, no paths in /api/health."""
import json
import re
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from harness import Server, ServerTestCase, free_port, load_server_module, sqlite_only


class InternalErrors(unittest.TestCase):
    def test_forced_exception_gives_generic_body_and_logs_the_traceback(self):
        tmp = tempfile.mkdtemp(prefix="baton-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = load_server_module(tmp)
        mod.init_db()  # the schema check: until it has run, every route but health answers 503 (TKT-68)

        def boom(ctx, tx, q, body):
            raise RuntimeError(f"secret detail at {mod.DB_PATH}")

        mod.ROUTES.insert(0, ("GET", re.compile(r"/api/boom/?$"), boom))
        httpd = ThreadingHTTPServer(("127.0.0.1", free_port()), mod.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/api/boom", timeout=10)
        with cm.exception as e:
            status, raw = e.code, e.read()
        self.assertEqual(status, 500)
        out = json.loads(raw)
        self.assertEqual(set(out), {"error", "id"})
        self.assertEqual(out["error"], "internal error")
        self.assertRegex(out["id"], r"^[0-9a-f]{8}$")
        self.assertNotIn(b"secret", raw)
        self.assertNotIn(tmp.encode(), raw)
        entry = next(m for m in mod.logs if out["id"] in m)
        self.assertIn("GET /api/boom", entry)
        self.assertIn("Traceback", entry)
        self.assertIn("RuntimeError: secret detail", entry)


class ServerLog(ServerTestCase):
    def test_500_id_is_in_server_log(self):
        """Any unexpected exception (here a non-numeric limit) is logged with the id the client got."""
        status, out = self.srv.request("GET", "/api/activity?limit=abc")
        self.assertEqual((status, out["error"]), (500, "internal error"))
        self.assertNotIn("ValueError", json.dumps(out))
        log = self.srv.log()
        self.assertIn(f"internal error {out['id']} on GET /api/activity", log)
        self.assertIn("ValueError", log)

    def test_validation_messages_stay_helpful(self):
        self.project()
        status, out = self.srv.request("POST", "/api/projects/TP/tickets", {"title": "x", "type": "nope"})
        self.assertEqual((status, out), (400, {"error": "invalid type 'nope'. Valid: story, task, bug, epic, chore"}))
        status, out = self.srv.request("GET", "/api/tickets/TP-99")
        self.assertEqual((status, out), (404, {"error": "ticket 'TP-99' not found"}))


class HealthHasNoPaths(unittest.TestCase):
    @sqlite_only("the mirror of SQLite snapshots")
    def test_no_paths_even_with_a_mirror(self):
        srv = Server(mirror=True)
        self.addCleanup(srv.cleanup)
        srv.start()
        h = srv.get("/api/health")
        text = json.dumps(h)
        self.assertNotIn("db", h)
        self.assertNotIn(str(srv.dir), text)
        self.assertNotIn(str(srv.dir.resolve()), text)
        self.assertNotRegex(text, r'"/(Users|home|private|tmp|var)/')
        self.assertIs(h["backups"]["mirror"], True)
        self.assertTrue(h["backups"]["last_snapshot_file"].startswith("lesto-"))

    def test_error_messages_in_health_lose_their_directories(self):
        tmp = tempfile.mkdtemp(prefix="baton-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = load_server_module(tmp, BATON_MIRROR_DIR=f"{tmp}/mirror")
        mod._set_status(mirror_error={"at": 9e9, "message":
                        "PermissionError: [Errno 13] Permission denied: '/Users/me/Library/Mobile Documents/x/daily'"},
                        backup_error={"at": 9e9, "message": "OSError: disk I/O error writing /Users/me/data/backups/b.tmp"})
        h = mod.backup_health()
        self.assertEqual(h["mirror_error"]["message"], "PermissionError: [Errno 13] Permission denied: '.../daily'")
        self.assertEqual(h["backup_error"]["message"], "OSError: disk I/O error writing .../b.tmp")
        self.assertNotIn("/Users/me", json.dumps(h))
        self.assertIn(".../b.tmp", h["warnings"][0])

    def test_hide_paths_leaves_other_text_alone(self):
        tmp = tempfile.mkdtemp(prefix="baton-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = load_server_module(tmp)
        for text in (None, "", "N/A", "1/2 done", "database is locked", "no such table: x"):
            with self.subTest(text=text):
                self.assertEqual(mod.hide_paths(text), text)
        self.assertEqual(mod.hide_paths("see ~/lesto/data/x.db now"), "see .../x.db now")
        self.assertEqual(mod.hide_paths('"/a b/c d/e"'), '".../e"')


if __name__ == "__main__":
    unittest.main()
