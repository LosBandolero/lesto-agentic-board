"""TKT-327: portraits and the list of who has one are for callers who may see the team.

Where accounts are required (a user exists, LESTO_AUTH=accounts, a public LESTO_PUBLIC_URL): /static/faces/* needs a
login session or a token, and /meta keeps its shape but empties `ui.photos` and `ui.status_labels` for a caller
without credentials. A token-free instance is unchanged.
"""
import http.client
import json
import socket
import unittest

from harness import Server
from test_accounts import FAST, PW, V1, Client, add_user, logged_in

JPEG = b"\xff\xd8\xff\xe0" + b"portrait" * 8


def faces(srv, *names):
    d = srv.dir / "faces"
    d.mkdir(exist_ok=True)
    for name in names:
        (d / f"{name}.jpg").write_bytes(JPEG)
        (d / f"{name}-bust.jpg").write_bytes(JPEG + b"bust")


def fetch(srv, path, *, cookie=None, token=None, headers=(), host=None):
    """A GET as an <img> element makes it: no Origin, no Authorization unless given; the cookie when given."""
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
    try:
        conn.putrequest("GET", path, skip_host=host is not None)
        if host is not None:
            conn.putheader("Host", host)
        if cookie:
            conn.putheader("Cookie", cookie)
        if token:
            conn.putheader("Authorization", f"Bearer {token}")
        for name, value in headers:
            conn.putheader(name, value)
        conn.endheaders()
        r = conn.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        conn.close()


def meta(srv, path=V1 + "/meta", **kw):
    status, _, raw = fetch(srv, path, **kw)
    assert status == 200, (status, raw)
    return json.loads(raw)


class AccountsCase(unittest.TestCase):
    ENV = {}

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env={**FAST, "LESTO_FACES_DIR": "faces", **cls.ENV})
        cls.addClassCleanup(cls.srv.cleanup)
        faces(cls.srv, "jane", "greg")
        cls.srv.start()
        add_user(cls.srv, "alice", "--admin")
        add_user(cls.srv, "vera", "--role", "viewer")
        cls.alice = logged_in(cls.srv, "alice")
        made = cls.alice.call("POST", V1 + "/tokens", {"name": "agents", "scope": "read"})
        assert made.status == 201, made.body
        cls.token = made.body["secret"]
        made = cls.alice.call("POST", V1 + "/projects", {"key": "TP", "name": "Team project"})
        assert made.status == 201, made.body


class PortraitsNeedCredentials(AccountsCase):
    def test_without_credentials_every_name_is_401(self):
        """The caller is checked before the name: a portrait that exists, one that doesn't, a bust, a name that
        can't be one and a traversal all answer the same 401, so nobody learns who has a portrait."""
        answers = set()
        for name in ("jane.jpg", "jane-bust.jpg", "nobody.jpg", "nobody-bust.jpg", "notes.txt", "", "JANE.jpg",
                     "../lesto.db", "%2e%2e/lesto.db", "jane.jpg/", "a/b.jpg"):
            with self.subTest(name=name):
                status, headers, raw = fetch(self.srv, "/static/faces/" + name)
                self.assertEqual(status, 401, raw)
                self.assertEqual(json.loads(raw), {"error": "sign in to see portraits"})
                self.assertEqual(headers["www-authenticate"], "Bearer")
                self.assertEqual(headers["cache-control"], "no-store")
                self.assertNotIn(b"\xff\xd8", raw)
                answers.add((status, raw, headers.get("content-type"), headers.get("content-length")))
        self.assertEqual(len(answers), 1, "one answer for every name")

    def test_a_stale_cookie_and_a_bad_token_are_401(self):
        status, _, raw = fetch(self.srv, "/static/faces/jane.jpg", cookie="lesto_session=not-a-session")
        self.assertEqual((status, json.loads(raw)["error"]), (401, "sign in to see portraits"))
        status, _, raw = fetch(self.srv, "/static/faces/jane.jpg", token="lsto_not-a-token")
        self.assertEqual((status, json.loads(raw)["error"]), (401, "invalid token"))
        status, _, _ = fetch(self.srv, "/static/faces/nobody.jpg", token="lsto_not-a-token")
        self.assertEqual(status, 401)

    def test_a_session_gets_it_as_an_img_request_sends_it(self):
        """<img> and <image href> on the same origin send the cookie and nothing else (no Origin, no token)."""
        for who in (self.alice, logged_in(self.srv, "vera")):
            for name, body in (("jane.jpg", JPEG), ("jane-bust.jpg", JPEG + b"bust"), ("greg.jpg", JPEG)):
                with self.subTest(name=name):
                    status, headers, raw = fetch(self.srv, "/static/faces/" + name, cookie=who.cookie,
                                                 headers=[("Sec-Fetch-Dest", "image"), ("Sec-Fetch-Mode", "no-cors"),
                                                          ("Sec-Fetch-Site", "same-origin")])
                    self.assertEqual((status, raw), (200, body))
                    self.assertEqual(headers["content-type"], "image/jpeg")

    def test_a_token_with_read_scope_gets_it(self):
        status, headers, raw = fetch(self.srv, "/static/faces/jane.jpg", token=self.token)
        self.assertEqual((status, raw, headers["content-type"]), (200, JPEG, "image/jpeg"))

    def test_a_shared_cache_may_not_keep_it(self):
        for kw in ({"cookie": self.alice.cookie}, {"token": self.token}):
            status, headers, _ = fetch(self.srv, "/static/faces/jane.jpg", **kw)
            self.assertEqual(status, 200)
            self.assertEqual(headers["cache-control"], "private, max-age=3600")
            self.assertNotIn("public", headers["cache-control"])
            self.assertEqual({v.strip().lower() for v in headers["vary"].split(",")}, {"cookie", "authorization"})
            self.assertEqual(headers["cross-origin-resource-policy"], "same-origin")
            self.assertEqual(headers["x-content-type-options"], "nosniff")

    def test_with_credentials_names_are_as_before(self):
        for name in ("nobody.jpg", "notes.txt", "", "JANE.jpg", "../lesto.db", "%2e%2e/lesto.db", "jane.jpg/",
                     "a/b.jpg", "..%2f..%2fserver.py", "jane.jpg%00.txt"):
            with self.subTest(name=name):
                status, headers, raw = fetch(self.srv, "/static/faces/" + name, cookie=self.alice.cookie)
                self.assertEqual(status, 404, raw)
                self.assertEqual(headers["cache-control"], "no-store")
                self.assertNotIn(b"SQLite", raw)

    def test_a_one_time_password_session_gets_nothing_until_it_is_changed(self):
        add_user(self.srv, "newbie", "--must-change")
        c = Client(self.srv)
        self.assertEqual(c.login("newbie", PW).status, 200)
        status, _, raw = fetch(self.srv, "/static/faces/jane.jpg", cookie=c.cookie)
        self.assertEqual(status, 403, raw)
        self.assertIn("one-time password", json.loads(raw)["error"])
        self.assertEqual(fetch(self.srv, "/static/faces/nobody.jpg", cookie=c.cookie)[0], 403)
        for path, ui in ((V1 + "/meta", lambda m: m["ui"]), ("/api/meta", lambda m: m)):
            got = ui(meta(self.srv, path, cookie=c.cookie))
            self.assertEqual((got["photos"], got["status_labels"]), ([], {}), path)

    def test_the_rest_of_static_and_the_login_page_need_no_login(self):
        for path in ("/", "/static/login.html", "/static/js/login.js", "/static/app.css", "/static/js/faces.js",
                     "/favicon.ico", "/manifest.webmanifest"):
            with self.subTest(path=path):
                status, _, raw = fetch(self.srv, path)
                self.assertEqual(status, 200)
        for name in ("login.html", "js/login.js"):   # the login page asks for no portrait and no /meta
            text = fetch(self.srv, "/static/" + name)[2].decode()
            self.assertNotIn("faces/", text)
            self.assertNotIn("/meta", text)

    def test_portraits_are_not_rate_limited_or_logged_as_api_calls(self):
        status, headers, _ = fetch(self.srv, "/static/faces/jane.jpg", token=self.token)
        self.assertEqual(status, 200)
        self.assertFalse([h for h in headers if h.startswith("ratelimit")])


class MetaForACallerWithoutCredentials(AccountsCase):
    def test_v1_meta_keeps_its_shape_and_empties_the_team_s_data(self):
        full = meta(self.srv, token=self.token)
        anonymous = meta(self.srv)
        self.assertEqual(full["ui"]["photos"], ["greg", "jane"])
        self.assertIn("backlog", full["ui"]["status_labels"])
        self.assertEqual(anonymous["ui"]["photos"], [])
        self.assertEqual(anonymous["ui"]["status_labels"], {})
        self.assertEqual(set(anonymous), set(full))
        self.assertEqual(set(anonymous["ui"]), set(full["ui"]))
        for key in ("api_version", "server_version", "build", "types", "priorities", "status_kinds", "scopes"):
            self.assertEqual(anonymous[key], full[key], key)
        for key in ("stuck_days", "statuses"):
            self.assertEqual(anonymous["ui"][key], full["ui"][key], key)
        self.assertTrue(anonymous["types"])
        self.assertEqual(meta(self.srv, cookie=self.alice.cookie)["ui"]["photos"], ["greg", "jane"])
        self.assertEqual(meta(self.srv, cookie=logged_in(self.srv, "vera").cookie)["ui"]["photos"], ["greg", "jane"])
        self.assertEqual(meta(self.srv, cookie="lesto_session=stale")["ui"]["photos"], [])

    def test_legacy_meta_the_same(self):
        full = meta(self.srv, "/api/meta", token=self.token)
        anonymous = meta(self.srv, "/api/meta")
        self.assertEqual(full["photos"], ["greg", "jane"])
        self.assertIn("backlog", full["status_labels"])
        self.assertEqual((anonymous["photos"], anonymous["status_labels"]), ([], {}))
        self.assertEqual(set(anonymous), set(full))
        for key in ("version", "build", "statuses", "types", "priorities", "stuck_days"):
            self.assertEqual(anonymous[key], full[key], key)
        self.assertEqual(meta(self.srv, "/api/meta", cookie=self.alice.cookie)["photos"], ["greg", "jane"])

    def test_a_bad_token_on_meta_is_still_401(self):
        self.assertEqual(fetch(self.srv, V1 + "/meta", token="lsto_not-a-token")[0], 401)


class PublicUrlBeforeAnyUser(unittest.TestCase):
    """The ticket's second reproduction: a public LESTO_PUBLIC_URL, no user yet."""

    def test_closed_from_the_first_start(self):
        srv = Server(extra_env={**FAST, "LESTO_FACES_DIR": "faces", "LESTO_PUBLIC_URL": "https://board.example.test"})
        self.addCleanup(srv.cleanup)
        faces(srv, "jane")
        srv.start()
        for host in ("board.example.test", None):
            self.assertEqual(fetch(srv, "/static/faces/jane.jpg", host=host)[0], 401)
            self.assertEqual(fetch(srv, "/static/faces/nobody.jpg", host=host)[0], 401)
            self.assertEqual(meta(srv, host=host)["ui"]["photos"], [])
            self.assertEqual(meta(srv, "/api/meta", host=host)["photos"], [])
            self.assertEqual(meta(srv, host=host)["ui"]["status_labels"], {})

    def test_lesto_auth_accounts_before_any_user(self):
        srv = Server(extra_env={**FAST, "LESTO_FACES_DIR": "faces", "LESTO_AUTH": "accounts"})
        self.addCleanup(srv.cleanup)
        faces(srv, "jane")
        srv.start()
        self.assertEqual(fetch(srv, "/static/faces/jane.jpg")[0], 401)
        self.assertEqual(meta(srv)["ui"]["photos"], [])


class TokenFreeIsUnchanged(unittest.TestCase):
    """A loopback bind with no user: no login exists, and portraits and the list answer as they always did."""

    def test_everything_without_credentials(self):
        srv = Server(extra_env={"LESTO_FACES_DIR": "faces"})
        self.addCleanup(srv.cleanup)
        faces(srv, "jane")
        srv.start()
        srv.ok("POST", "/api/projects", {"key": "TP", "name": "Team project"})
        for host in (None, f"localhost:{srv.port}", "box.tail1234.ts.net"):
            with self.subTest(host=host):
                status, headers, raw = fetch(srv, "/static/faces/jane.jpg", host=host)
                self.assertEqual((status, raw, headers["content-type"]), (200, JPEG, "image/jpeg"))
                self.assertEqual(headers["cache-control"], "no-store", "as before")
                self.assertNotIn("vary", headers)
                self.assertEqual(fetch(srv, "/static/faces/nobody.jpg", host=host)[0], 404)
                self.assertEqual(meta(srv, host=host)["ui"]["photos"], ["jane"])
                self.assertIn("backlog", meta(srv, host=host)["ui"]["status_labels"])
                self.assertEqual(meta(srv, "/api/meta", host=host)["photos"], ["jane"])
                self.assertIn("backlog", meta(srv, "/api/meta", host=host)["status_labels"])
        self.assertEqual(fetch(srv, "/static/faces/jane.jpg", token="lsto_not-a-token")[0], 401,
                         "a presented token is always checked")


class TokenFreeThroughAProxy(unittest.TestCase):
    """TKT-328 meets TKT-327: on a token-free board a request that came through a proxy is not the `local` caller,
    so it gets no portrait and no list either, whatever the signal; tailscale serve and local programs do."""
    TAILNET = "box.tail1234.ts.net"
    SERVE = [("X-Forwarded-For", "100.64.0.7"), ("X-Forwarded-Host", TAILNET), ("X-Forwarded-Proto", "https"),
             ("Tailscale-User-Login", "owner@example.com")]

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env={"LESTO_FACES_DIR": "faces"})
        cls.addClassCleanup(cls.srv.cleanup)
        faces(cls.srv, "jane")
        cls.srv.start()
        cls.srv.ok("POST", "/api/projects", {"key": "TP", "name": "Team project"})
        cls.token = cls.srv.ok("POST", V1 + "/tokens", {"name": "agents", "scope": "read"})["secret"]

    def wire(self, path, headers=(), host=None, version="HTTP/1.1", token=None):
        """One GET written to the socket byte for byte, so the request line's version is the one given."""
        lines = [f"GET {path} {version}", f"Host: {host or f'127.0.0.1:{self.srv.port}'}"]
        lines += [f"{name}: {value}" for name, value in headers]
        if token:
            lines.append(f"Authorization: Bearer {token}")
        with socket.create_connection(("127.0.0.1", self.srv.port), timeout=30) as sock:
            sock.sendall("\r\n".join(lines + ["Connection: close", "", ""]).encode("latin-1"))
            r = http.client.HTTPResponse(sock)
            r.begin()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()

    SHAPES = (("nginx default: HTTP/1.0, no header", {"version": "HTTP/1.0"}),
              ("a forwarding header", {"headers": [("X-Forwarded-For", "198.51.100.23")]}),
              ("Via", {"headers": [("Via", "1.1 proxy")]}),
              ("funnel", {"host": TAILNET, "headers": [*SERVE, ("Tailscale-Funnel-Request", "?1")]}))

    def test_a_proxied_caller_gets_no_portrait_whatever_the_name(self):
        for what, shape in self.SHAPES:
            for name in ("jane.jpg", "jane-bust.jpg", "nobody.jpg", "../lesto.db"):
                with self.subTest(shape=what, name=name):
                    status, headers, raw = self.wire("/static/faces/" + name, **shape)
                    self.assertEqual(status, 401, raw)
                    error = json.loads(raw)["error"]
                    self.assertIn("this request came through a proxy", error)
                    self.assertIn("LESTO_PUBLIC_URL", error)
                    self.assertEqual(headers["www-authenticate"], "Bearer")
                    self.assertEqual(headers["cache-control"], "no-store")
                    self.assertNotIn(b"\xff\xd8", raw)

    def test_a_proxied_caller_gets_meta_without_the_team_s_data(self):
        for what, shape in self.SHAPES:
            with self.subTest(shape=what):
                status, _, raw = self.wire(V1 + "/meta", **shape)
                self.assertEqual(status, 200, raw)
                ui = json.loads(raw)["ui"]
                self.assertEqual((ui["photos"], ui["status_labels"]), ([], {}))
                self.assertTrue(ui["statuses"])
                status, _, raw = self.wire("/api/meta", **shape)
                self.assertEqual(status, 200, raw)
                legacy = json.loads(raw)
                self.assertEqual((legacy["photos"], legacy["status_labels"]), ([], {}))
                self.assertTrue(legacy["types"])

    def test_tailscale_serve_and_a_local_program_get_everything(self):
        for what, shape in (("local HTTP/1.1", {}), ("localhost", {"host": f"localhost:{self.srv.port}"}),
                            ("tailscale serve", {"host": self.TAILNET, "headers": self.SERVE}),
                            ("serve, a tagged device", {"host": self.TAILNET, "headers": self.SERVE[:3]})):
            with self.subTest(shape=what):
                status, headers, raw = self.wire("/static/faces/jane.jpg", **shape)
                self.assertEqual((status, raw, headers["content-type"]), (200, JPEG, "image/jpeg"))
                self.assertEqual(headers["cache-control"], "no-store")
                self.assertEqual(self.wire("/static/faces/jane-bust.jpg", **shape)[0], 200)
                self.assertEqual(self.wire("/static/faces/nobody.jpg", **shape)[0], 404)
                ui = json.loads(self.wire(V1 + "/meta", **shape)[2])["ui"]
                self.assertEqual(ui["photos"], ["jane"])
                self.assertIn("backlog", ui["status_labels"])
                self.assertEqual(json.loads(self.wire("/api/meta", **shape)[2])["photos"], ["jane"])

    def test_a_token_gets_everything_whatever_the_signals(self):
        for what, shape in (*self.SHAPES, ("local HTTP/1.1", {})):
            with self.subTest(shape=what):
                status, headers, raw = self.wire("/static/faces/jane.jpg", token=self.token, **shape)
                self.assertEqual((status, raw), (200, JPEG))
                self.assertEqual(headers["cache-control"], "private, max-age=3600")
                self.assertEqual(json.loads(self.wire(V1 + "/meta", token=self.token, **shape)[2])["ui"]["photos"],
                                 ["jane"])
                self.assertEqual(json.loads(self.wire("/api/meta", token=self.token, **shape)[2])["photos"], ["jane"])
                self.assertEqual(self.wire("/static/faces/jane.jpg", token="lsto_not-a-token", **shape)[0], 401)

    def test_the_rest_of_static_still_answers_a_proxied_caller(self):
        for path in ("/", "/static/login.html", "/static/app.css"):
            self.assertEqual(self.wire(path, version="HTTP/1.0")[0], 200, path)


if __name__ == "__main__":
    unittest.main()
