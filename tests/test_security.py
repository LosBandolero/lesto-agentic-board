"""Request checks against CSRF and DNS rebinding (TKT-51): Host allow-list, JSON-only writes, Origin.
Security headers on every response (TKT-56)."""
import contextlib
import http.client
import json
import re
import shutil
import socket
import tempfile
import unittest

from harness import ROOT, Server, ServerTestCase, load_server_module


def raw(srv, method, path, body=None, headers=None):
    """Send a request with exactly these headers (http.client only adds Host if we don't). Returns (status, body)."""
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)) as conn:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.read()


class WriteChecks(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.project()

    def tickets(self):
        return self.srv.get("/api/projects/TP/tickets")

    def test_text_plain_write_is_415_and_changes_nothing(self):
        """What a cross-site <form enctype=text/plain> sends: no preflight, so it must be refused."""
        body = json.dumps({"title": "csrf"})
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", None):
            with self.subTest(ctype=ctype):
                headers = {"Content-Type": ctype} if ctype else {}
                status, _ = raw(self.srv, "POST", "/api/projects/TP/tickets", body, headers)
                self.assertEqual(status, 415)
        self.assertEqual(raw(self.srv, "POST", "/api/backup", "", {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(raw(self.srv, "DELETE", "/api/projects/TP")[0], 415)
        self.assertEqual(self.tickets(), [])
        self.assertEqual(self.srv.get("/api/projects/TP")["key"], "TP")

    def test_json_write_works_with_charset_and_same_origin(self):
        headers = {"Content-Type": "application/json; charset=utf-8", "Origin": self.srv.url}
        status, _ = raw(self.srv, "POST", "/api/projects/TP/tickets", json.dumps({"title": "ok"}), headers)
        self.assertEqual(status, 201)
        headers = {"Content-Type": "application/json", "Origin": f"http://localhost:{self.srv.port}",
                   "Host": f"localhost:{self.srv.port}"}
        self.assertEqual(raw(self.srv, "PATCH", "/api/tickets/TP-1", json.dumps({"status": "done"}), headers)[0], 200)
        self.assertEqual([t["status"] for t in self.tickets()], ["done"])

    def test_foreign_origin_is_403(self):
        for origin in ("https://evil.example", "null", f"http://127.0.0.1.evil.example:{self.srv.port}"):
            with self.subTest(origin=origin):
                headers = {"Content-Type": "application/json", "Origin": origin}
                status, _ = raw(self.srv, "POST", "/api/projects/TP/tickets", json.dumps({"title": "x"}), headers)
                self.assertEqual(status, 403)
        self.assertEqual(self.tickets(), [])


class HostChecks(ServerTestCase):
    def test_foreign_host_is_403_everywhere(self):
        """A DNS-rebinding page reaches 127.0.0.1 but still sends its own name as Host."""
        self.project()
        for path in ("/api/export", "/api/projects", "/", "/static/logo.svg"):
            with self.subTest(path=path):
                status, body = raw(self.srv, "GET", path, headers={"Host": f"evil.example:{self.srv.port}"})
                self.assertEqual(status, 403)
                self.assertNotIn(b"TP", body)
        headers = {"Host": "evil.example", "Content-Type": "application/json"}
        self.assertEqual(raw(self.srv, "POST", "/api/projects", json.dumps({"key": "EV", "name": "e"}), headers)[0], 403)
        self.assertEqual([p["key"] for p in self.srv.get("/api/projects")], ["TP"])

    def test_loopback_hosts_work(self):
        for host in ("127.0.0.1", f"127.0.0.1:{self.srv.port}", f"localhost:{self.srv.port}",
                     f"[::1]:{self.srv.port}", "LOCALHOST"):
            with self.subTest(host=host):
                self.assertEqual(raw(self.srv, "GET", "/api/health", headers={"Host": host})[0], 200)
                self.assertEqual(raw(self.srv, "GET", "/", headers={"Host": host})[0], 200)

    def test_tailnet_name_allowed_by_default(self):
        """`tailscale serve` forwards the browser's Host, e.g. laptop.tail1234ab.ts.net."""
        headers = {"Host": "laptop.tail1234ab.ts.net", "Origin": "https://laptop.tail1234ab.ts.net",
                   "Content-Type": "application/json"}
        self.assertEqual(raw(self.srv, "GET", "/", headers={"Host": headers["Host"]})[0], 200)
        self.assertEqual(raw(self.srv, "POST", "/api/projects", json.dumps({"key": "TS", "name": "t"}), headers)[0], 201)
        self.assertEqual(raw(self.srv, "GET", "/", headers={"Host": "evil-ts.net"})[0], 403)


class AllowedHostsSetting(unittest.TestCase):
    def test_setting_adds_hosts_and_replaces_default(self):
        srv = Server(extra_env={"BATON_ALLOWED_HOSTS": "board.example, *.lan"})
        self.addCleanup(srv.cleanup)
        srv.start()
        for host, code in [("board.example", 200), ("BOARD.example:443", 200), ("nas.lan", 200),
                           ("localhost", 200), ("other.example", 403), ("laptop.tail1234ab.ts.net", 403)]:
            with self.subTest(host=host):
                self.assertEqual(raw(srv, "GET", "/api/export", headers={"Host": host})[0], code)
        headers = {"Host": "board.example", "Origin": "https://board.example", "Content-Type": "application/json"}
        self.assertEqual(raw(srv, "POST", "/api/projects", json.dumps({"key": "AH", "name": "a"}), headers)[0], 201)


def response_headers(srv, method, path, body=None, headers=None):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)) as conn:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        r.read()
        return r.status, r.headers


class SecurityHeaders(ServerTestCase):
    """TKT-56: CSP, nosniff, no framing and a same-origin referrer on every response."""

    def test_every_response_carries_them(self):
        cases = [("GET", "/", None, {}, 200), ("GET", "/static/logo.svg", None, {}, 200),
                 ("GET", "/static/fonts/InterTight-latin.woff2", None, {}, 200),
                 ("GET", "/static/faces/greg.jpg", None, {}, 200 if (ROOT / "static/faces/greg.jpg").is_file() else 404),  # TKT-59: optional
                 ("GET", "/manifest.webmanifest", None, {}, 200), ("GET", "/api/health", None, {}, 200),
                 ("GET", "/api/nope", None, {}, 404), ("GET", "/static/nope.js", None, {}, 404),
                 ("GET", "/", None, {"Host": "evil.example"}, 403),
                 ("POST", "/api/projects", "{}", {"Content-Type": "text/plain"}, 415),
                 ("PUT", "/api/projects", None, {}, 501),  # send_error() from http.server itself
                 ("HEAD", "/api/projects", None, {}, 501), ("HEAD", "/", None, {}, 501),  # TKT-319: v1 only
                 ("HEAD", "/api/v1/health", None, {}, 200), ("HEAD", "/api/v1/nope", None, {}, 404)]
        for method, path, body, headers, want in cases:
            with self.subTest(method=method, path=path, status=want):
                status, h = response_headers(self.srv, method, path, body, headers)
                self.assertEqual(status, want)
                self.assertEqual(h["X-Content-Type-Options"], "nosniff")
                self.assertEqual(h["X-Frame-Options"], "DENY")
                self.assertEqual(h["Referrer-Policy"], "same-origin")
                self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])

    def test_policy_allows_only_this_origin(self):
        """TKT-129: the page's CSS and JS are files on this origin, so scripts and style sheets are 'self' only;
        style="" attributes stay allowed."""
        _, h = response_headers(self.srv, "GET", "/")
        policy = h["Content-Security-Policy"]
        csp = dict((d.strip().split(" ", 1) + [""])[:2] for d in policy.split(";"))
        self.assertEqual(csp["default-src"], "'none'")
        self.assertEqual(csp["script-src"], "'self'")
        self.assertEqual(csp["style-src-elem"], "'self'")
        self.assertEqual(csp["style-src-attr"], "'unsafe-inline'")
        self.assertEqual(csp["style-src"], "'self' 'unsafe-inline'")  # fallback for browsers without -elem/-attr
        for d in ("img-src", "font-src", "connect-src", "manifest-src"):
            self.assertTrue(csp[d].startswith("'self'"), d)
        self.assertEqual(csp["base-uri"], "'none'")
        self.assertNotIn("http", policy)  # no third-party origin (fonts are self-hosted)
        self.assertNotIn("unsafe-eval", policy)
        self.assertNotIn("sha256-", policy)

    def test_page_has_no_inline_code(self):
        """The CSP blocks inline <script>/<style> blocks and onclick="..." attributes; the page loads its code from
        its modules and app.css, and handlers are assigned from the script."""
        html = (ROOT / "static" / "index.html").read_text()
        modules = sorted(f"js/{p.name}" for p in (ROOT / "static" / "js").glob("*.js"))  # TKT-131
        for name in ("index.html", "boot.js", *modules):  # the scripts build markup too
            with self.subTest(name):
                text = (ROOT / "static" / name).read_text()
                self.assertEqual(re.findall(r"\son[a-z]+=[\"']", text), [])
                self.assertNotIn("javascript:", text)
        self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html), [])
        self.assertNotIn("<style", html)
        self.assertEqual(re.findall(r'<script[^>]*\bsrc="([^"]+)"', html), ["/static/boot.js", "/static/js/main.js"])  # TKT-165: the load watchdog first
        self.assertIn('<link rel="stylesheet" href="/static/app.css">', html)

    def test_app_files_are_served_with_their_types(self):
        for path, ctype in (("/static/js/main.js", "text/javascript; charset=utf-8"),
                            ("/static/app.css", "text/css; charset=utf-8")):
            with self.subTest(path=path):
                status, h = response_headers(self.srv, "GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(h["Content-Type"], ctype)
                self.assertEqual(h["X-Content-Type-Options"], "nosniff")


class HostMatching(unittest.TestCase):
    def test_host_allowed(self):
        tmp = tempfile.mkdtemp(prefix="baton-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = load_server_module(tmp)
        me = socket.gethostname().split(".")[0]
        for value in ("localhost", "127.0.0.1:7799", "[::1]", "[::1]:80", f"{me}.local", f"{me}:7799",
                      "x.tail1.ts.net.", "a.b.ts.net:443"):
            with self.subTest(value=value):
                self.assertTrue(mod.host_allowed(value))
        for value in (None, "", "evil.example", "localhost.evil.example", "ts.net", "evilts.net", "[::2]:80",
                      "127.0.0.2"):
            with self.subTest(value=value):
                self.assertFalse(mod.host_allowed(value))


if __name__ == "__main__":
    unittest.main()
