"""Request size limits (TKT-54): a 1 MB body cap checked before reading, and per-field length caps."""
import contextlib
import http.client
import json
import shutil
import tempfile
import unittest

from harness import ServerTestCase, load_server_module

JSON = {"Content-Type": "application/json"}


def send(srv, method, path, headers, body=b""):
    """Send exactly these headers, then `body` (which may be shorter than the declared length). Returns (status, json)."""
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)) as conn:
        conn.putrequest(method, path)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders(body or None)
        r = conn.getresponse()
        return r.status, json.loads(r.read() or b"null")


class BodySize(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.project()

    def test_oversized_body_is_413_before_it_is_read(self):
        """Only the headers are sent: the server must answer without waiting for 2 MB that never comes."""
        headers = {**JSON, "Content-Length": str(2 * 1024 * 1024)}
        status, out = send(self.srv, "POST", "/api/projects/TP/tickets", headers)
        self.assertEqual(status, 413)
        self.assertIn("too large", out["error"])
        self.assertEqual(self.srv.get("/api/projects/TP/tickets"), [])

    def test_one_byte_over_is_413(self):
        headers = {**JSON, "Content-Length": str(1024 * 1024 + 1)}
        self.assertEqual(send(self.srv, "POST", "/api/projects/TP/tickets", headers)[0], 413)

    def test_missing_or_invalid_content_length(self):
        status, out = send(self.srv, "POST", "/api/projects/TP/tickets", JSON)
        self.assertEqual((status, out["error"]), (411, "Content-Length is required"))
        status, _ = send(self.srv, "PATCH", "/api/projects/TP", {**JSON, "Transfer-Encoding": "chunked"}, b"0\r\n\r\n")
        self.assertEqual(status, 411)
        for bad in ("abc", "-5", "1e3"):
            with self.subTest(bad=bad):
                status, out = send(self.srv, "POST", "/api/projects/TP/tickets", {**JSON, "Content-Length": bad})
                self.assertEqual((status, out["error"]), (400, "invalid Content-Length"))
        self.assertEqual(self.srv.get("/api/projects/TP/tickets"), [])

    def test_empty_bodies_still_work(self):
        """POST with Content-Length: 0 (what urllib and fetch send) and a DELETE without any body."""
        self.assertEqual(send(self.srv, "POST", "/api/backups", {**JSON, "Content-Length": "0"})[0], 201)
        self.ticket()
        self.assertEqual(send(self.srv, "DELETE", "/api/tickets/TP-1", JSON)[0], 200)


class FieldLengths(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.project()
        self.key = self.ticket()["key"]

    def assert400(self, method, path, body, words):
        status, out = self.srv.request(method, path, body)
        self.assertEqual(status, 400, out)
        self.assertIn(words, out["error"])

    def test_oversized_fields_are_400_with_a_clear_message(self):
        self.assert400("POST", "/api/projects/TP/tickets", {"title": "t" * 301}, "title is too long")
        self.assert400("POST", "/api/projects/TP/tickets", {"title": "ok", "description": "d" * 65537},
                       "description is too long (65537 characters; at most 65536)")
        self.assert400("PATCH", f"/api/tickets/{self.key}", {"comment": "c" * 65537}, "comment is too long")
        self.assert400("POST", f"/api/tickets/{self.key}/comments", {"body": "c" * 65537}, "body is too long")
        self.assert400("PATCH", f"/api/tickets/{self.key}", {"labels": ["ok", "l" * 65]}, "is too long (at most 64")
        self.assert400("PATCH", f"/api/tickets/{self.key}", {"labels": "a," + "l" * 65}, "is too long")
        self.assert400("PATCH", f"/api/tickets/{self.key}", {"labels": [str(i) for i in range(51)]}, "too many labels")
        self.assert400("PATCH", f"/api/tickets/{self.key}", {"assignee": "a" * 101}, "assignee is too long")
        self.assert400("POST", "/api/projects", {"key": "XX", "name": "n" * 201}, "name is too long")
        self.assert400("POST", "/api/projects/TP/labels/rename", {"from": "a", "to": "l" * 65}, "to is too long")
        t = self.srv.get(f"/api/tickets/{self.key}")
        self.assertEqual((t["title"], t["labels"], t["comments"]), ("A ticket", [], []))

    def test_normal_large_description_is_ok(self):
        desc = "A long, real description. " * 2400  # ~62 KB
        out = self.ticket(title="t" * 300, description=desc, labels=["l" * 64])
        self.assertEqual(len(out["description"]), len(desc))
        self.srv.ok("POST", f"/api/tickets/{out['key']}/comments", {"body": "c" * 65536})


class LimitConstants(unittest.TestCase):
    def test_limits(self):
        tmp = tempfile.mkdtemp(prefix="baton-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = load_server_module(tmp)
        self.assertEqual(mod.MAX_BODY_BYTES, 1024 * 1024)
        self.assertEqual((mod.FIELD_LIMITS["title"], mod.MAX_LABEL, mod.MAX_TEXT), (300, 64, 65536))
        mod.check_field_lengths({"title": None, "labels": None, "position": 3})  # absent or non-text: fine


if __name__ == "__main__":
    unittest.main()
