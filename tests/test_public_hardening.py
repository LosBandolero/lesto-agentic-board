"""TKT-258: accounts hardening for a public URL (ADR-0017, amendment of 2026-12-29).

- C: `insecure_public_url` in health's `warning_codes`, next to the sentences TKT-296 put in `warnings`
- D: where the browser sends no Sec-Fetch-Site, an Origin must be this site's by scheme, host and port
- E: a request waits 2 s for a password-hash slot, then is shed with 503 + Retry-After: 1, and the log says how many
"""
import http.client
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from harness import ROOT, Server, assert_safe, load_server_module
from test_accounts import FAST, PW, V1, Client, add_user

sys.path.insert(0, str(ROOT))
from lesto import accounts, publicurl  # noqa: E402

PUBLIC = "https://lesto.example.com"


class Browser:
    """A browser behind a proxy that forwards its Host: keeps the session cookie, sends the Host and Origin it is
    told to, and never Sec-Fetch-Site (the browsers that send it don't reach the Origin rule)."""

    def __init__(self, srv, host):
        self.srv, self.host, self.cookie = srv, host, None

    def call(self, method, path, body=None, origin=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
        try:
            data = json.dumps(body).encode() if body is not None else (b"" if method != "GET" else None)
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", self.host)
            if data is not None:
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(len(data)))
            if self.cookie:
                conn.putheader("Cookie", self.cookie)
            if origin:
                conn.putheader("Origin", origin)
            conn.endheaders(data)
            r = conn.getresponse()
            raw = r.read()
            for name, value in r.getheaders():
                if name.lower() == "set-cookie" and "lesto_session=" in value and "Max-Age=0" not in value:
                    self.cookie = value.split(";", 1)[0]
            parsed = json.loads(raw) if r.getheader("Content-Type", "").startswith("application/json") else raw
            error = parsed.get("error") if isinstance(parsed, dict) else None
            code = error.get("code") if isinstance(error, dict) else None   # the legacy API's error is a string
            return r.status, code
        finally:
            conn.close()


class OriginParsing(unittest.TestCase):
    def test_split_host(self):
        cases = {"board.example": ("board.example", None), "Board.Example.:8443": ("board.example", 8443),
                 "[::1]:7777": ("::1", 7777), "[::1]": ("::1", None), "::1": ("::1", None),
                 "127.0.0.1:7777": ("127.0.0.1", 7777), "": ("", None), None: ("", None),
                 "host:": ("host", -1), "host:abc": ("host", -1), "host:0": ("host", -1), "host:70000": ("host", -1),
                 "[::1]x": ("::1", -1), "host:٧٧": ("host", -1)}
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(publicurl.split_host(value), expected)

    def test_origin(self):
        cases = {"https://board.example": ("https", "board.example", 443),
                 "http://board.example": ("http", "board.example", 80),
                 "https://Board.Example.:8443/": ("https", "board.example", 8443),
                 "http://[::1]:7777": ("http", "::1", 7777),
                 "https://board.example/lesto": ("https", "board.example", 443),   # a public URL may have a path
                 "null": None, "": None, None: None, "board.example": None, "ftp://board.example": None,
                 "https://user@board.example": None, "https://board.example:x": None, "https://": None}
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(publicurl.origin(value), expected)

    def test_same_origin(self):
        allowed = {"board.example", "localhost", "127.0.0.1", "::1"}.__contains__
        public = publicurl.origin("https://board.example")
        cases = [
            # origin, Host, the request's scheme, the public origin -> this site?
            ("https://board.example", "board.example", "https", public, True),
            ("https://board.example", "127.0.0.1:7777", "http", public, True),   # the proxy rewrote Host
            ("https://board.example:443", "board.example", "https", public, True),
            ("http://board.example", "board.example", "https", public, False),   # plain http on the public name
            ("https://board.example:8443", "board.example", "https", public, False),  # another port, same name
            ("https://board.example:8443", "board.example:8443", "https", public, True),  # the request's own port
            ("http://localhost:7777", "localhost:7777", "http", None, True),
            ("http://localhost:7777", "localhost:7777", "http", public, True),
            ("http://localhost:9999", "localhost:7777", "http", None, False),    # another service on this machine
            ("http://localhost", "localhost:7777", "http", None, False),
            ("http://localhost:7777", "localhost", "http", None, False),
            ("http://localhost", "localhost", "http", None, True),               # both the default port
            ("http://localhost:80", "localhost", "http", None, True),
            ("https://localhost:7777", "localhost:7777", "http", None, False),   # the scheme differs
            ("http://[::1]:7777", "[::1]:7777", "http", None, True),
            ("http://127.0.0.1:7777", "localhost:7777", "http", None, True),     # another allowed name, same port
            ("http://evil.example:7777", "localhost:7777", "http", None, False),
            ("http://localhost:7777", "localhost:x", "http", None, False),
            ("null", "localhost:7777", "http", None, False),
            ("", "localhost:7777", "http", None, False),
            ("http://localhost:7777@evil.example", "localhost:7777", "http", None, False),
        ]
        for origin, host, scheme, pub, expected in cases:
            with self.subTest(origin=origin, host=host, scheme=scheme, public=pub):
                self.assertIs(publicurl.same_origin(origin, host, scheme, pub, allowed), expected)


class InProcess(unittest.TestCase):
    def setUp(self):
        self.dir = assert_safe(Path(tempfile.mkdtemp(prefix="lesto-hardening-")))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.addCleanup(accounts.configure, concurrency=2, wait=accounts.SLOT_WAIT, log=lambda line: None,
                        shed_interval=60)

    def module(self, **env):
        return load_server_module(self.dir, **env)

    def test_origin_is_this_site_by_setting(self):
        port_host = "localhost:7777"
        cases = [
            ({}, "http://localhost:7777", port_host, True),
            ({}, "http://localhost:7778", port_host, False),
            ({}, "https://localhost:7777", port_host, False),
            # behind `tailscale serve` without a public URL nothing says the browser used https
            ({}, "https://box.tail0a1b2c.ts.net", "box.tail0a1b2c.ts.net", False),
            ({"LESTO_PUBLIC_URL": "https://box.tail0a1b2c.ts.net"}, "https://box.tail0a1b2c.ts.net",
             "box.tail0a1b2c.ts.net", True),
            ({"LESTO_PUBLIC_URL": PUBLIC}, PUBLIC, "lesto.example.com", True),
            ({"LESTO_PUBLIC_URL": PUBLIC}, PUBLIC, "127.0.0.1:7777", True),
            ({"LESTO_PUBLIC_URL": PUBLIC}, "http://lesto.example.com", "lesto.example.com", False),
            ({"LESTO_PUBLIC_URL": PUBLIC}, PUBLIC + ":8443", "lesto.example.com", False),
            ({"LESTO_PUBLIC_URL": PUBLIC}, "https://evil.example", "lesto.example.com", False),
            # a script on the server itself, straight at the listener: plain http on a loopback name
            ({"LESTO_PUBLIC_URL": PUBLIC}, "http://127.0.0.1:7777", "127.0.0.1:7777", True),
            ({"LESTO_PUBLIC_URL": PUBLIC}, "http://127.0.0.1:9999", "127.0.0.1:7777", False),
            # a second allowed name behind the same TLS proxy is https too
            ({"LESTO_PUBLIC_URL": PUBLIC, "LESTO_ALLOWED_HOSTS": "alias.example.com"}, "https://alias.example.com",
             "alias.example.com", True),
            ({"LESTO_PUBLIC_URL": PUBLIC, "LESTO_ALLOWED_HOSTS": "alias.example.com"}, "http://alias.example.com",
             "alias.example.com", False),
            ({"LESTO_PUBLIC_URL": "http://nas.lan:7777"}, "http://nas.lan:7777", "nas.lan:7777", True),
            ({"LESTO_PUBLIC_URL": "http://nas.lan:7777"}, "http://nas.lan", "nas.lan:7777", False),
            ({"LESTO_PUBLIC_URL": "http://nas.lan:7777"}, "https://nas.lan:7777", "nas.lan:7777", False),
        ]
        for env, origin, host, expected in cases:
            with self.subTest(env=env, origin=origin, host=host):
                self.assertIs(self.module(**env).origin_is_this_site(origin, host), expected)

    def test_insecure_public_url_code(self):
        remote = {"LESTO_HOST": "0.0.0.0", "LESTO_ALLOW_REMOTE": "1"}
        cases = [
            ({}, []),
            ({"LESTO_PUBLIC_URL": PUBLIC}, []),
            ({"LESTO_PUBLIC_URL": "http://localhost:7777"}, []),
            ({"LESTO_PUBLIC_URL": "http://lesto.example.com"}, ["insecure_public_url"]),
            ({"LESTO_PUBLIC_URL": "http://box.tail0a1b2c.ts.net"}, ["insecure_public_url"]),
            (remote, ["insecure_public_url"]),
            ({**remote, "LESTO_PUBLIC_URL": PUBLIC}, []),
            ({**remote, "LESTO_PUBLIC_URL": "http://lesto.example.com"}, ["insecure_public_url"]),
            ({**remote, "LESTO_PUBLIC_URL": "http://localhost:7777"}, ["insecure_public_url"]),
            ({**remote, "LESTO_PUBLIC_URL": "lesto.example.com"}, ["insecure_public_url"]),
            ({"LESTO_TRUSTED_PROXIES": "10.0.0.0/8"}, ["broad_trusted_proxies"]),
            ({"LESTO_TRUSTED_PROXIES": "10.0.0.0/8, 172.16.0.0/12", "LESTO_PUBLIC_URL": "http://lesto.example.com"},
             ["insecure_public_url", "broad_trusted_proxies"]),
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                mod = self.module(**env)
                health = mod.health(None, None, {}, {})
                self.assertEqual(health["warning_codes"], expected)
                self.assertEqual(len(health["warnings"]), len(expected), "one sentence for each code")
                self.assertEqual(health["warnings"], mod.public_warnings(), "the sentences are TKT-296's, not new ones")
                for text in health["warnings"]:
                    self.assertIn(text, mod.config_warnings(), "and the startup log has them")

    def test_the_network_bind_sentence_says_what_is_wrong_with_the_setting(self):
        remote = {"LESTO_HOST": "0.0.0.0", "LESTO_ALLOW_REMOTE": "1"}
        for value, part in (("", "LESTO_PUBLIC_URL is not set"), ("http://localhost:7777", "names this machine only"),
                            ("lesto.example.com", "is not an http(s) URL")):
            with self.subTest(value=value):
                found = self.module(**remote, LESTO_PUBLIC_URL=value).public_warnings()
                self.assertEqual(len(found), 1, found)
                self.assertIn(part, found[0])
                self.assertIn("Secure", found[0])

    def test_the_server_reports_shed_hashes_to_its_log(self):
        mod = self.module()
        accounts.configure(concurrency=1, wait=0.05, shed_interval=60)
        accounts._slots.acquire()
        try:
            with self.assertRaises(accounts.HashBusy):
                accounts.verify_password(PW, None)
        finally:
            accounts._slots.release()
        shed = [line for line in mod.logs if "shed with 503" in line]
        self.assertEqual(len(shed), 1, mod.logs)
        self.assertTrue(shed[0].startswith("WARNING: "), shed[0])
        self.assertIn("LESTO_HASH_CONCURRENCY", shed[0])


class ShedLog(unittest.TestCase):
    def test_the_wait_and_the_retry_are_the_design_s(self):
        self.assertEqual((accounts.SLOT_WAIT, accounts.SHED_RETRY_AFTER), (2.0, 1))

    def test_first_at_once_then_one_count_a_minute(self):
        lines = []
        log = accounts.ShedLog(lines.append, interval=0.3)
        log.note()
        self.assertEqual(len(lines), 1, "the first is reported at once")
        self.assertIn("was shed with 503", lines[0])
        for _ in range(4):
            log.note()
        self.assertEqual(len(lines), 1, "the others wait for the end of the interval")
        deadline = time.monotonic() + 10
        while len(lines) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("4 more requests", lines[1])
        time.sleep(0.5)
        self.assertEqual(len(lines), 2, "nothing shed, nothing said")
        log.note()
        self.assertEqual(len(lines), 3, "a new burst is reported at once again")
        time.sleep(0.6)
        self.assertEqual(len(lines), 3, "and alone it gets no count line")

    def test_a_failing_log_does_not_break_the_request(self):
        def broken(line):
            raise OSError("disk full")
        accounts.ShedLog(broken, interval=0.05).note()

    def test_one_slot_many_waiters_only_the_late_ones_are_shed(self):
        lines = []
        accounts.configure(concurrency=1, wait=0.2, log=lines.append, shed_interval=60)
        self.addCleanup(accounts.configure, concurrency=2, wait=accounts.SLOT_WAIT, log=lambda line: None,
                        shed_interval=60)
        accounts._slots.acquire()
        results = []

        def attempt():
            try:
                results.append(accounts.verify_password(PW, None))
            except accounts.HashBusy:
                results.append("shed")

        threads = [threading.Thread(target=attempt) for _ in range(3)]
        started = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        waited = time.monotonic() - started
        accounts._slots.release()
        self.assertEqual(results, ["shed"] * 3)
        self.assertLess(waited, 5, "nobody queues behind a busy slot for longer than the wait")
        self.assertEqual(len(lines), 1, "one line now, the count later")
        self.assertIs(accounts.verify_password(PW, None), False, "the slot is free again: the next hash runs")


class OriginOnAServer(unittest.TestCase):
    """The Origin rule end to end, for a browser that sends no Sec-Fetch-Site."""

    def server(self, **env):
        srv = Server(extra_env={**FAST, **env})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        return srv

    def test_a_spoofed_origin_with_another_port_is_refused(self):
        srv = self.server()
        here, body = f"127.0.0.1:{srv.port}", {"username": "alice", "password": PW}
        other = f"http://127.0.0.1:{srv.port + 1}"
        b = Browser(srv, here)
        self.assertEqual(b.call("POST", V1 + "/session", body, origin=other), (403, "origin_not_allowed"),
                         "a login from another port of this host")
        self.assertIsNone(b.cookie)
        self.assertEqual(b.call("POST", V1 + "/session", body, origin=f"https://{here}"), (403, "origin_not_allowed"),
                         "the scheme counts too")
        self.assertEqual(b.call("POST", V1 + "/session", body, origin=f"http://{here}")[0], 200)
        project = {"key": "HD", "name": "Hardening"}
        self.assertEqual(b.call("POST", V1 + "/projects", project, origin=other), (403, "origin_not_allowed"))
        self.assertEqual(b.call("POST", V1 + "/projects", project, origin="http://127.0.0.1"),
                         (403, "origin_not_allowed"), "no port is port 80, not this one")
        self.assertEqual(b.call("POST", "/api/projects", project, origin=other)[0], 403, "the legacy API too")
        self.assertEqual(b.call("POST", V1 + "/projects", project, origin=f"http://localhost:{srv.port}")[0], 201,
                         "another allowed name of this machine on the same port is this listener")
        self.assertEqual(b.call("DELETE", V1 + "/session", origin=other), (403, "origin_not_allowed"))
        self.assertEqual(b.call("GET", V1 + "/projects")[0], 200, "still signed in; a GET needs no Origin")
        token = Client(srv).call  # a Bearer token is not ambient: no Origin rule at all
        login = Client(srv)
        self.assertEqual(login.login("alice").status, 200)
        secret = login.call("POST", V1 + "/tokens", {"name": "svc", "scope": "write"}).body["secret"]
        r = token("POST", V1 + "/projects/HD/tickets", {"title": "t"}, token=secret, origin=False,
                  headers=[("Origin", other)])
        self.assertEqual(r.status, 201, r.body)

    def test_an_https_public_url_refuses_the_http_origin_of_the_same_name(self):
        srv = self.server(LESTO_PUBLIC_URL=PUBLIC)
        body = {"username": "alice", "password": PW}
        b = Browser(srv, "lesto.example.com")
        for origin, why in (("http://lesto.example.com", "plain http on the public name"),
                            (PUBLIC + ":8443", "another port of the public name"),
                            ("http://lesto.example.com:443", "http on the https port"),
                            ("null", "an opaque origin")):
            with self.subTest(origin=origin):
                self.assertEqual(b.call("POST", V1 + "/session", body, origin=origin), (403, "origin_not_allowed"), why)
        self.assertIsNone(b.cookie)
        self.assertEqual(b.call("POST", V1 + "/session", body, origin=PUBLIC)[0], 200)
        self.assertTrue(b.cookie.startswith("__Host-lesto_session="), b.cookie)
        project = {"key": "HD", "name": "Hardening"}
        self.assertEqual(b.call("POST", V1 + "/projects", project, origin="http://lesto.example.com"),
                         (403, "origin_not_allowed"))
        self.assertEqual(b.call("POST", V1 + "/projects", project, origin=PUBLIC)[0], 201)
        rewritten = Browser(srv, f"127.0.0.1:{srv.port}")   # a proxy that does not forward the browser's Host
        rewritten.cookie = b.cookie
        self.assertEqual(rewritten.call("POST", V1 + "/projects/HD/tickets", {"title": "t"}, origin=PUBLIC)[0], 201,
                         "the public origin is this site whatever Host the proxy sends")
        self.assertEqual(rewritten.call("POST", V1 + "/projects/HD/tickets", {"title": "t"},
                                        origin="http://lesto.example.com"), (403, "origin_not_allowed"))

    def test_health_shows_the_code_to_a_reader_only(self):
        srv = self.server(LESTO_PUBLIC_URL="http://lesto.example.com")
        c = Client(srv)
        self.assertEqual(c.call("GET", V1 + "/health").body.keys(), {"ok", "version", "build"})
        self.assertEqual(c.login("alice").status, 200)
        for path in (V1 + "/health", "/api/health"):
            with self.subTest(path=path):
                health = c.call("GET", path).body
                # test_seams: these servers run with the fast-hash seam, which is reported too (TKT-330)
                self.assertEqual(health["warning_codes"], ["insecure_public_url", "test_seams"])
                self.assertEqual(len(health["warnings"]), 2)
        self.assertIn("WARNING: LESTO_PUBLIC_URL (http://lesto.example.com) is not https", srv.log())


class TestSeamsAreReported(unittest.TestCase):
    """TKT-330: LESTO_TEST_SEAMS=1 turns on test-only behaviour in the production code path (with
    LESTO_TEST_FAST_HASH=1, scrypt at N=1024). The server still starts, and says so: one WARNING at startup and
    `test_seams` in health's warning_codes, for readers only."""

    LINE = "LESTO_TEST_SEAMS is set: test-only behaviour is on; never set it on a real instance"

    def server(self, **env):
        srv = Server(extra_env=env)
        self.addCleanup(srv.cleanup)
        return srv.start()

    def test_one_warning_at_startup_and_a_code_in_health(self):
        srv = self.server(LESTO_TEST_SEAMS="1")
        log = srv.log()
        self.assertEqual(log.count("WARNING: " + self.LINE), 1, log)
        self.assertEqual(log.count("LESTO_TEST_SEAMS"), 1, log)
        self.assertLess(log.index(self.LINE), log.index("running at"), "said before it serves")
        for path in (V1 + "/health", "/api/health"):
            with self.subTest(path=path):
                health = srv.get(path)   # token-free on loopback: the local admin
                self.assertTrue(health["ok"])
                self.assertEqual(health["warning_codes"], ["test_seams"])
                self.assertEqual(health["warnings"], [self.LINE])

    def test_the_code_is_for_readers_only(self):
        srv = self.server(**FAST)
        add_user(srv, "alice", "--admin")
        c = Client(srv)
        self.assertEqual(c.call("GET", V1 + "/health").body.keys(), {"ok", "version", "build"})
        self.assertEqual(c.login("alice").status, 200)
        self.assertEqual(c.call("GET", V1 + "/health").body["warning_codes"], ["test_seams"])

    def test_nothing_is_said_when_the_seams_are_off(self):
        """Unset, and any value but 1: the seams are honoured only with LESTO_TEST_SEAMS=1."""
        for env in ({}, {"LESTO_TEST_SEAMS": "0"}, {"LESTO_TEST_SEAMS": ""}, {"LESTO_TEST_FAST_HASH": "1"}):
            with self.subTest(env=env):
                srv = self.server(**env)
                self.assertNotIn("LESTO_TEST_SEAMS", srv.log())
                health = srv.get(V1 + "/health")
                self.assertEqual((health["warning_codes"], health["warnings"]), ([], []))

    def test_it_comes_after_the_other_codes(self):
        mod = load_server_module(assert_safe(tempfile.mkdtemp(prefix="baton-test-")), LESTO_TEST_SEAMS="1",
                                 LESTO_PUBLIC_URL="http://lesto.example.com")
        self.addCleanup(shutil.rmtree, mod.DATA_DIR, ignore_errors=True)
        health = mod.health(None, None, {}, {})
        self.assertEqual(health["warning_codes"], ["insecure_public_url", "test_seams"])
        self.assertEqual(health["warnings"][-1], self.LINE)
        self.assertIn(self.LINE, mod.config_warnings())


class SaturatedHashSlots(unittest.TestCase):
    """E, end to end: one hash slot, and a hash that takes 3 s (a test seam)."""

    def test_a_login_is_shed_after_about_2_seconds_and_the_next_one_works(self):
        srv = Server(extra_env={**FAST, "LESTO_HASH_CONCURRENCY": "1"})
        self.addCleanup(srv.cleanup)
        srv.start()
        for name in ("alice", "bob"):
            add_user(srv, name)
        srv.stop()
        srv.extra_env["LESTO_TEST_HASH_SECONDS"] = "3"
        srv.start()
        deadline = time.monotonic() + 60   # the server's own warm-up hash holds the slot first: wait it out
        while Client(srv).login("alice").status != 200:
            self.assertLess(time.monotonic(), deadline, "no login got a hash slot")
            time.sleep(0.2)
        results = {}

        def login(name):
            started = time.monotonic()
            r = Client(srv).login(name)
            results[name] = (r, time.monotonic() - started)

        threads = [threading.Thread(target=login, args=(name,)) for name in ("alice", "bob")]
        threads[0].start()
        time.sleep(0.3)
        threads[1].start()
        for t in threads:
            t.join(60)
        by_status = {r.status: (r, took) for r, took in results.values()}
        self.assertEqual(set(by_status), {200, 503}, {n: (r.status, r.body, t) for n, (r, t) in results.items()})
        shed, took = by_status[503]
        self.assertEqual(shed.body["error"]["code"], "unavailable")
        self.assertEqual(shed.headers["retry-after"], "1")
        self.assertNotIn("set-cookie", shed.headers)
        self.assertGreater(took, 1.5, "it waited for a slot first")
        self.assertLess(took, 2.9, "and gave up after about 2 s: before the hash that held the slot was done")
        for name in ("alice", "bob"):   # recovery: the slot is free, both sign in; the shed one was not counted
            self.assertEqual(Client(srv).login(name).status, 200, name)
        log = srv.log()
        self.assertIn("WARNING: a request that needs a password hash was shed with 503", log)


if __name__ == "__main__":
    unittest.main()


# --- TKT-328: token-free mode refuses a request that came through a proxy ------------------------------------------
import io  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402

from harness import PYTHON, clean_env  # noqa: E402

TAILNET = "box.tail1234.ts.net"
SERVE = [("X-Forwarded-For", "100.64.0.7"), ("X-Forwarded-Host", TAILNET), ("X-Forwarded-Proto", "https"),
         ("Tailscale-User-Login", "owner@example.com"), ("Tailscale-User-Name", "Owner"),
         ("Tailscale-Headers-Info", "https://tailscale.com/s/serve-headers")]
PROXIED_TEXT = "this request came through a proxy"


class Answer:
    def __init__(self, status, headers, raw):
        self.status, self.headers, self.raw = status, headers, raw
        try:
            self.body = json.loads(raw)
        except ValueError:
            self.body = raw

    @property
    def message(self):
        """The error's text: v1 {"error": {"message"}} or legacy {"error": "text"}."""
        error = self.body.get("error") if isinstance(self.body, dict) else None
        return error.get("message") if isinstance(error, dict) else error


def wire(srv, path, headers=(), host=None, version="HTTP/1.1", method="GET", body=None):
    """One request written to the socket byte for byte: the request line's version, the Host and the headers are
    exactly the ones given (no client library adds or renames anything). `host` None is 127.0.0.1:<port>."""
    lines = [f"{method} {path} {version}" if version else f"{method} {path}",
             f"Host: {host or f'127.0.0.1:{srv.port}'}"]
    data = json.dumps(body).encode() if body is not None else b""
    if body is not None:
        lines += ["Content-Type: application/json", f"Content-Length: {len(data)}"]
    lines += [f"{name}: {value}" for name, value in headers]
    with socket.create_connection(("127.0.0.1", srv.port), timeout=30) as sock:
        sock.sendall("\r\n".join(lines + ["Connection: close", "", ""]).encode("latin-1") + data)
        r = http.client.HTTPResponse(sock)
        r.begin()
        return Answer(r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())


class LooksProxied(unittest.TestCase):
    """accounts.looks_proxied, the pure rule (design A and B)."""

    @staticmethod
    def headers(*pairs):
        return http.client.parse_headers(io.BytesIO("".join(f"{k}: {v}\r\n" for k, v in pairs).encode() + b"\r\n"))

    def look(self, pairs=(), version="HTTP/1.1", host="127.0.0.1:7777", public=None):
        return accounts.looks_proxied(self.headers(*pairs), version, host, publicurl.parse(public))

    def test_the_signals_are_the_design_s_list(self):
        self.assertEqual(accounts.PROXY_HEADERS,
                         ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Port",
                          "X-Forwarded-Server", "Forwarded", "X-Real-IP", "Via", "CF-Connecting-IP",
                          "True-Client-IP"))
        self.assertEqual(accounts.FUNNEL_HEADER, "Tailscale-Funnel-Request")

    def test_a_direct_request_has_no_signal(self):
        self.assertIsNone(self.look())
        self.assertIsNone(self.look(version=None), "a caller without a request line has no version signal")
        self.assertIsNone(self.look([("User-Agent", "Python-urllib/3.12"), ("Accept-Encoding", "identity"),
                                     ("Tailscale-User-Login", "x@example.com")], host="localhost:7777"),
                          "a Tailscale-User header is not a signal: only tailscale serve's own headers are")

    def test_each_header_alone_in_any_case_with_any_value(self):
        for name in accounts.PROXY_HEADERS:
            for spelled in (name, name.lower(), name.upper()):
                for value in ("203.0.113.9", "", "unknown"):
                    with self.subTest(header=spelled, value=value):
                        self.assertEqual(self.look([(spelled, value)]), name)

    def test_the_request_line_version(self):
        self.assertEqual(self.look(version="HTTP/1.0"), "HTTP/1.0")
        self.assertEqual(self.look(version="HTTP/0.9"), "HTTP/0.9")
        self.assertEqual(self.look(version="HTTP/1.2"), "HTTP/1.2", "only HTTP/1.1 is a direct client")
        self.assertEqual(self.look(version="HTTP/1.1\r\nx"), "the HTTP version", "never echoed when it is odd")
        self.assertEqual(self.look([("Via", "1.1 x")], version="HTTP/1.0"), "Via", "a header is named first")

    def test_a_tailnet_host_is_exempt_without_a_public_url(self):
        for host in (TAILNET, TAILNET + ":443", TAILNET.upper(), TAILNET + ".", "other.ts.net"):
            with self.subTest(host=host):
                self.assertIsNone(self.look(SERVE, host=host))
                self.assertIsNone(self.look(version="HTTP/1.0", host=host))
        for host in ("ts.net", "evil-ts.net", "x.ts.net.example.com", "127.0.0.1", "", None, "x.ts.net@evil.example",
                     "x.ts.net/"):
            with self.subTest(host=host):
                self.assertEqual(self.look(SERVE, host=host), "X-Forwarded-For")

    def test_a_tailnet_public_url_narrows_the_exemption_to_its_own_host(self):
        public = f"https://{TAILNET}"
        self.assertIsNone(self.look(SERVE, host=TAILNET, public=public))
        self.assertIsNone(self.look(SERVE, host=TAILNET.upper() + ".:443", public=public))
        self.assertEqual(self.look(SERVE, host="other.ts.net", public=public), "X-Forwarded-For")
        self.assertEqual(self.look(SERVE, host="other.tail1234.ts.net", public=public), "X-Forwarded-For")
        self.assertEqual(self.look(SERVE, host="127.0.0.1:7777", public=public), "X-Forwarded-For")
        self.assertIsNone(self.look(host="other.ts.net", public=public), "no signal: nothing to exempt")

    def test_a_loopback_public_url_leaves_the_any_tailnet_rule(self):
        self.assertIsNone(self.look(SERVE, host="other.ts.net", public="http://localhost:7777"))
        self.assertEqual(self.look(SERVE, host="localhost:7777", public="http://localhost:7777"), "X-Forwarded-For")

    def test_funnel_is_refused_whatever_the_host_and_the_value(self):
        for value in ("?1", "", "?0", "no"):
            for extra in ((), tuple(SERVE)):
                for public in (None, f"https://{TAILNET}"):
                    with self.subTest(value=value, extra=bool(extra), public=public):
                        pairs = [*extra, ("tailscale-funnel-request", value)]
                        self.assertEqual(self.look(pairs, host=TAILNET, public=public), "Tailscale-Funnel-Request")
        self.assertEqual(self.look([("Tailscale-Funnel-Request", "?1")]), "Tailscale-Funnel-Request")


class ProxiedLogLines(unittest.TestCase):
    def test_one_line_an_hour_naming_the_signal_and_the_host_then_a_count(self):
        clock, lines = [1000.0], []
        log = accounts.ProxiedLog(log=lines.append, clock=lambda: clock[0])
        self.assertIsNone(log.recent())
        log.note("X-Forwarded-For", "127.0.0.1:7777")
        for _ in range(5):
            clock[0] += 60
            log.note("HTTP/1.0", "127.0.0.1:7777")
        self.assertEqual(len(lines), 1)
        self.assertIn("(X-Forwarded-For, Host 127.0.0.1)", lines[0])
        self.assertIn("LESTO_PUBLIC_URL", lines[0])
        self.assertEqual(log.recent(), ("HTTP/1.0", "127.0.0.1"))
        clock[0] = 1000.0 + 3600
        log.note("Via", "board.local")
        self.assertEqual(len(lines), 2)
        self.assertIn("(Via, Host board.local)", lines[1])
        self.assertIn("(5 more since the last such line)", lines[1])
        clock[0] += 3599
        self.assertEqual(log.recent(), ("Via", "board.local"))
        clock[0] += 1
        self.assertIsNone(log.recent(), "health stops warning an hour after the last refusal")

    def test_the_host_is_cleaned_and_a_failing_log_is_swallowed(self):
        lines = []
        log = accounts.ProxiedLog(log=lines.append)
        log.note("Via", "evil\x1b[31m name" + "a" * 200)
        self.assertNotIn("\x1b", lines[0])
        self.assertLess(len(lines[0]), 600)

        def broken(line):
            raise OSError("disk full")
        accounts.ProxiedLog(log=broken).note("Via", "x")
        accounts.ProxiedLog().note("Via", None)


class TokenFreeServerCase(unittest.TestCase):
    ENV = {}

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env={**FAST, **cls.ENV})
        cls.addClassCleanup(cls.srv.cleanup)
        cls.srv.start()

    def me(self, **kw):
        return wire(self.srv, f"{V1}/me", **kw)

    def assert_local_admin(self, answer):
        self.assertEqual(answer.status, 200, answer.raw)
        self.assertEqual((answer.body["principal"], answer.body["scope"]), ("local", "admin"))

    def assert_refused(self, answer):
        self.assertEqual(answer.status, 401, answer.raw)
        self.assertIn(PROXIED_TEXT, answer.message)
        self.assertIn("LESTO_PUBLIC_URL", answer.message)
        self.assertIn("first admin", answer.message)
        self.assertEqual(answer.headers.get("www-authenticate"), "Bearer")

    def proxied_lines(self):
        return [line for line in self.srv.log().splitlines() if "looks proxied" in line]


class TokenFreeBehindAProxy(TokenFreeServerCase):
    """No users, no LESTO_PUBLIC_URL, a loopback bind: the forgetful operator's instance."""

    def test_1_direct_requests_are_the_local_admin(self):
        self.assert_local_admin(self.me())
        self.assert_local_admin(self.me(host=f"localhost:{self.srv.port}"))
        self.assert_local_admin(self.me(host=f"[::1]:{self.srv.port}"))
        made = wire(self.srv, f"{V1}/projects", method="POST", body={"key": "DIR", "name": "Direct"})
        self.assertEqual(made.status, 201, made.raw)

    def test_2_the_ticket_s_reproduction_is_refused_on_v1_and_legacy_read_and_write(self):
        proxy = [("X-Forwarded-For", "198.51.100.23"), ("X-Forwarded-Proto", "https")]
        self.assert_refused(self.me(headers=proxy))
        self.assert_refused(wire(self.srv, f"{V1}/projects", headers=proxy))
        self.assert_refused(wire(self.srv, f"{V1}/projects", headers=proxy, method="POST",
                                 body={"key": "PRX", "name": "Proxied"}))
        self.assert_refused(wire(self.srv, "/api/projects", headers=proxy))
        self.assert_refused(wire(self.srv, "/api/projects", headers=proxy, method="POST",
                                 body={"key": "PRY", "name": "Proxied"}))
        keys = [p["key"] for p in self.srv.get("/api/projects")]
        self.assertNotIn("PRX", keys)
        self.assertNotIn("PRY", keys)

    def test_2b_head_is_refused_like_the_get_when_proxied_and_let_in_when_local(self):
        """TKT-319 on top of TKT-328: a HEAD on /api/v1 is the GET of the path, so token-free mode refuses it for
        the same signals (a forwarding header, an HTTP/1.0 request line) with the GET's status and headers and no
        body, and lets it in from this machine and behind `tailscale serve`."""
        def head(path=f"{V1}/me", headers=(), host=None, version="HTTP/1.1"):
            lines = [f"HEAD {path} {version}", f"Host: {host or f'127.0.0.1:{self.srv.port}'}"]
            lines += [f"{name}: {value}" for name, value in headers]
            with socket.create_connection(("127.0.0.1", self.srv.port), timeout=30) as sock:
                sock.sendall("\r\n".join(lines + ["Connection: close", "", ""]).encode("latin-1"))
                data = b""
                while chunk := sock.recv(65536):
                    data += chunk
            top, _, rest = data.partition(b"\r\n\r\n")
            first, *fields = top.decode("latin-1").split("\r\n")
            return int(first.split()[1]), {f.partition(":")[0].lower(): f.partition(":")[2].strip() for f in fields}, rest

        proxy = [("X-Forwarded-For", "198.51.100.23")]
        shapes = (("a forwarding header", {"headers": proxy}), ("HTTP/1.0", {"version": "HTTP/1.0"}),
                  ("both", {"headers": proxy, "version": "HTTP/1.0"}),
                  ("funnel", {"host": TAILNET, "headers": [*SERVE, ("Tailscale-Funnel-Request", "?1")]}))
        for path in (f"{V1}/me", f"{V1}/projects", f"{V1}/events?limit=1", f"{V1}/export"):
            for label, shape in shapes:
                with self.subTest(path=path, shape=label):
                    got = wire(self.srv, path, **shape)
                    self.assert_refused(got)
                    status, headers, body = head(path, **shape)
                    self.assertEqual((status, body), (401, b""))
                    self.assertEqual(int(headers["content-length"]), len(got.raw), "the length of the GET's refusal")
                    self.assertEqual(headers.get("www-authenticate"), "Bearer")
        for label, shape in (("local", {}), ("localhost", {"host": f"localhost:{self.srv.port}"}),
                             ("tailscale serve", {"host": TAILNET, "headers": SERVE})):
            with self.subTest(shape=label):
                got = wire(self.srv, f"{V1}/me", **shape)
                self.assert_local_admin(got)
                status, headers, body = head(**shape)
                self.assertEqual((status, body), (200, b""))
                self.assertEqual(int(headers["content-length"]), len(got.raw))
        # health stays open to a proxied HEAD as to a proxied GET, with the short body's length
        got = wire(self.srv, f"{V1}/health", headers=proxy)
        status, headers, body = head(f"{V1}/health", headers=proxy)
        self.assertEqual((status, got.status, body), (200, 200, b""))
        self.assertEqual(int(headers["content-length"]), len(got.raw))
        # and the legacy API and a portrait answer HEAD with 501 before any check, proxied or not
        for path in ("/api/projects", "/static/faces/greg.jpg", "/"):
            for shape in ({}, {"headers": proxy}, {"version": "HTTP/1.0"}):
                with self.subTest(path=path, shape=shape):
                    self.assertEqual(head(path, **shape)[::2], (501, b""))

    def test_3_nginx_default_http_1_0_with_the_host_rewritten_and_no_header(self):
        # nginx `proxy_pass http://127.0.0.1:PORT;` alone: HTTP/1.0, Host: 127.0.0.1:PORT, Connection: close
        self.assert_refused(self.me(version="HTTP/1.0"))
        self.assert_refused(wire(self.srv, "/api/projects", version="HTTP/1.0"))
        self.assert_refused(wire(self.srv, f"{V1}/projects", version="HTTP/1.0", method="POST",
                                 body={"key": "NGX", "name": "nginx"}))

    def test_4_each_forwarding_header_alone_in_any_case(self):
        for name in accounts.PROXY_HEADERS:
            for spelled in (name, name.lower(), name.upper()):
                with self.subTest(header=spelled):
                    self.assert_refused(self.me(headers=[(spelled, "203.0.113.5")]))

    def test_5_caddy_shape(self):
        """Caddy's reverse_proxy: HTTP/1.1, the client's Host kept, X-Forwarded-For/-Proto/-Host and Via added.
        A public name isn't on the allow-list (403); with the Host rewritten to loopback the headers refuse it."""
        caddy = [("X-Forwarded-For", "198.51.100.23"), ("X-Forwarded-Proto", "https"),
                 ("X-Forwarded-Host", "board.example.test"), ("Via", "2.0 Caddy")]
        kept = self.me(host="board.example.test", headers=caddy)
        self.assertEqual(kept.status, 403, kept.raw)
        self.assert_refused(self.me(headers=caddy))

    def test_6_tailscale_serve_is_still_the_local_admin(self):
        self.assert_local_admin(self.me(host=TAILNET, headers=SERVE))
        made = wire(self.srv, f"{V1}/projects", host=TAILNET, method="POST", body={"key": "TSN", "name": "Serve"},
                    headers=[*SERVE, ("Origin", f"https://{TAILNET}"), ("Sec-Fetch-Site", "same-origin")])
        self.assertEqual(made.status, 201, made.raw)
        legacy = wire(self.srv, "/api/projects", host=TAILNET, headers=SERVE)
        self.assertEqual(legacy.status, 200, legacy.raw)

    def test_7_funnel_is_refused_even_with_the_tailnet_host(self):
        funnel = [h for h in SERVE if not h[0].startswith("Tailscale-User")] + [("Tailscale-Funnel-Request", "?1")]
        self.assert_refused(self.me(host=TAILNET, headers=funnel))
        self.assert_refused(self.me(host=TAILNET, headers=[*SERVE, ("tailscale-funnel-request", "?1")]))
        self.assert_refused(self.me(headers=[("Tailscale-Funnel-Request", "?1")]))

    def test_8_a_forged_tailnet_host_through_another_proxy_is_the_known_gap_here(self):
        """A proxy that passes the visitor's own Host lets the visitor write `Host: x.ts.net`. With no
        LESTO_PUBLIC_URL and the default allow-list (*.ts.net) nothing can tell it from tailscale serve: accepted,
        the residual risk the docs state. What stops it is the setting: a tailnet LESTO_PUBLIC_URL (the class
        below), or a LESTO_ALLOWED_HOSTS without *.ts.net (the allow-list, 403, the class after it)."""
        forged = [("X-Forwarded-For", "198.51.100.23"), ("X-Forwarded-Proto", "https")]
        self.assert_local_admin(self.me(host="x.ts.net", headers=forged))

    def test_9_open_routes_stay_open_and_a_refusal_is_not_a_login_page_loop(self):
        proxy = [("X-Forwarded-For", "198.51.100.23")]
        for path in (f"{V1}/health", "/api/health", f"{V1}/meta", "/api/meta", f"{V1}/openapi.json", "/api"):
            for version in ("HTTP/1.1", "HTTP/1.0"):
                with self.subTest(path=path, version=version):
                    self.assertEqual(wire(self.srv, path, headers=proxy, version=version).status, 200)
        health = wire(self.srv, f"{V1}/health", headers=proxy)
        self.assertEqual(sorted(health.body), ["build", "ok", "version"], "a proxied caller is anonymous")
        self.assertEqual(sorted(wire(self.srv, "/api/health", version="HTTP/1.0").body), ["build", "ok", "version"])
        page = wire(self.srv, "/", headers=proxy, version="HTTP/1.0")
        self.assertEqual(page.status, 200)
        self.assertIn(b"<html", page.raw[:300].lower())

    def test_a_credentials_are_checked_first_whatever_the_signals(self):
        proxy = [("X-Forwarded-For", "198.51.100.23")]
        for headers, version in ((proxy, "HTTP/1.1"), ([], "HTTP/1.0"), ([], "HTTP/1.1")):
            bad = self.me(headers=[*headers, ("Authorization", "Bearer lsto_not-a-token")], version=version)
            self.assertEqual((bad.status, bad.message), (401, "invalid token"))
        # a service token made on the token-free board (what the owner's agents use) works through any proxy
        made = wire(self.srv, f"{V1}/tokens", method="POST", body={"name": "agents", "scope": "write"})
        self.assertEqual(made.status, 201, made.raw)
        secret = made.body["secret"]
        for headers, version, host in ((proxy, "HTTP/1.1", None), ([], "HTTP/1.0", None),
                                       ([("Tailscale-Funnel-Request", "?1")], "HTTP/1.1", TAILNET)):
            with self.subTest(headers=headers, version=version):
                ok = self.me(headers=[*headers, ("Authorization", f"Bearer {secret}")], version=version, host=host)
                self.assertEqual(ok.status, 200, ok.raw)
                self.assertEqual((ok.body["principal"], ok.body["scope"]), ("agents", "write"))

    def test_b_the_log_says_it_once_and_health_warns_the_local_admin(self):
        for _ in range(3):
            self.assert_refused(self.me(headers=[("X-Real-IP", "198.51.100.23: secret-looking-value")]))
        self.assert_refused(self.me(version="HTTP/1.0"))
        lines = self.proxied_lines()
        self.assertEqual(len(lines), 1, lines)   # the whole class shares one server: one line for all its refusals
        self.assertIn("WARNING", lines[0])
        self.assertIn("LESTO_PUBLIC_URL", lines[0])
        self.assertIn("Host 127.0.0.1", lines[0])
        self.assertNotIn("198.51.100.23", self.srv.log(), "header values are never logged")
        self.assertNotIn("secret-looking-value", self.srv.log())
        health = wire(self.srv, f"{V1}/health").body
        self.assertIn("proxied_requests_refused", health["warning_codes"])
        warning = [w for w in health["warnings"] if "through a proxy" in w]
        self.assertEqual(len(warning), 1, health["warnings"])
        self.assertIn("LESTO_PUBLIC_URL", warning[0])
        self.assertNotIn("198.51.100.23", warning[0])
        self.assertIn("proxied_requests_refused", self.srv.get("/api/health")["warning_codes"])

    def test_c_the_startup_line_says_other_proxies_get_401(self):
        line = next(l for l in self.srv.log().splitlines() if "auth: token-free mode" in l)
        self.assertIn("tailscale serve", line)
        self.assertIn("any other reverse proxy gets 401", line)
        self.assertIn("LESTO_PUBLIC_URL", line)


class TokenFreeClientsThatMustKeepWorking(TokenFreeServerCase):
    """The programs that talk to a token-free board on this machine, each run for real or sent byte for byte as
    it sends. None of them may ever meet the proxy rule; the server's log must stay free of its line."""

    def tearDown(self):
        self.assertEqual(self.proxied_lines(), [], "a local client was taken for a proxy")

    def client_env(self, **extra):
        env = clean_env(LESTO_URL=self.srv.url, HOME=str(self.srv.dir), **extra)
        for name in list(env):   # as the harness does: no proxy of the developer's machine between us and the server
            if name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
                del env[name]
        env["no_proxy"] = env["NO_PROXY"] = "127.0.0.1,localhost"
        return env

    def test_the_cli(self):
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "project-add", "CLI", "From the CLI"],
                           env=self.client_env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "--as", "backend-developer", "projects"],
                           env=self.client_env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("CLI", r.stdout)

    def test_the_mcp_server(self):
        calls = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": "create_project", "arguments": {"key": "MCP", "name": "From MCP"}}},
                 {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                  "params": {"name": "list_projects", "arguments": {}}}]
        r = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input="".join(json.dumps(c) + "\n" for c in calls),
                           env=self.client_env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        answers = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
        for answer in answers[1:]:
            self.assertNotIn("error", answer, answer)
            self.assertFalse(answer["result"].get("isError"), answer)
        self.assertIn("MCP", json.dumps(answers[-1]))

    def test_curl_on_loopback(self):
        if not shutil.which("curl"):
            self.skipTest("no curl on this machine")
        for url in (f"{self.srv.url}{V1}/me", f"http://localhost:{self.srv.port}{V1}/me"):
            r = subprocess.run(["curl", "-s", "--noproxy", "*", url], capture_output=True, text=True, timeout=60)
            self.assertEqual(json.loads(r.stdout).get("principal"), "local", r.stdout + r.stderr)
        r = subprocess.run(["curl", "-s", "--noproxy", "*", "-H", "Content-Type: application/json", "-d",
                            '{"key": "CRL", "name": "From curl"}', f"{self.srv.url}{V1}/projects"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(r.stdout).get("key"), "CRL", r.stdout)

    def test_the_web_app_in_a_browser(self):
        """What Chrome and Safari send to http://127.0.0.1:PORT and http://localhost:PORT: HTTP/1.1, no
        forwarding header; Origin and Sec-Fetch-* on the fetches."""
        for n, name in enumerate(("127.0.0.1", "localhost")):
            origin = f"http://{name}:{self.srv.port}"
            browser = [("User-Agent", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"),
                       ("Accept", "*/*"), ("Accept-Language", "en-GB,en;q=0.9"),
                       ("Accept-Encoding", "gzip, deflate"), ("Referer", origin + "/"),
                       ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Mode", "cors"), ("Sec-Fetch-Dest", "empty")]
            host = f"{name}:{self.srv.port}"
            with self.subTest(host=host):
                self.assertEqual(wire(self.srv, "/", host=host, headers=browser[:4]).status, 200)
                self.assert_local_admin(self.me(host=host, headers=browser))
                self.assertEqual(wire(self.srv, "/api/projects", host=host, headers=browser).status, 200)
                made = wire(self.srv, f"{V1}/projects", host=host, headers=[*browser, ("Origin", origin)],
                            method="POST", body={"key": f"WEB{n}", "name": "From the page"})
                self.assertEqual(made.status, 201, made.raw)

    def test_the_test_harness_and_python_s_http_client(self):
        self.assertEqual(self.srv.request("GET", f"{V1}/me")[1]["principal"], "local")
        self.assertEqual(Client(self.srv).call("GET", f"{V1}/me").body["principal"], "local")

    def test_the_health_checks_of_restart_deploy_and_the_installers(self):
        # bin/restart's fetch(), also packaging/install.sh, the lima smoke scripts and ci/publish-smoke: urllib
        script = ("import sys, urllib.request as u\n"
                  "sys.stdout.buffer.write(u.build_opener(u.ProxyHandler({})).open(sys.argv[1], timeout=10).read())")
        for path in (f"{V1}/health", "/api/health"):
            r = subprocess.run([PYTHON, "-I", "-c", script, self.srv.url + path], capture_output=True, text=True,
                               timeout=60)
            health = json.loads(r.stdout)
            self.assertIs(health["ok"], True)
            self.assertIn("backups", health, "token-free: the local caller still sees the details")
        # bin/deploy's Deploy.api(): the same opener, with its own User-Agent and Content-Type
        deploy = wire(self.srv, f"{V1}/health", headers=[("Accept-Encoding", "identity"),
                                                         ("Content-Type", "application/json"),
                                                         ("User-Agent", "lesto-deploy")])
        self.assertIn("backups", deploy.body)
        if shutil.which("curl"):   # bin/remote-access and the runbooks: curl -sf .../api/v1/health
            r = subprocess.run(["curl", "-sf", "--noproxy", "*", f"{self.srv.url}{V1}/health"], capture_output=True,
                               text=True, timeout=60)
            self.assertEqual(r.returncode, 0)
            self.assertIn("backups", json.loads(r.stdout))


class OwnerBoardBehindTailscaleServe(TokenFreeServerCase):
    """The live board's shape: token-free, loopback, LESTO_PUBLIC_URL=https://<name>.ts.net behind tailscale serve."""
    ENV = {"LESTO_PUBLIC_URL": f"https://{TAILNET}"}

    def test_the_board_through_its_tailnet_name(self):
        self.assert_local_admin(self.me(host=TAILNET, headers=SERVE))
        tagged = [h for h in SERVE if not h[0].startswith("Tailscale-")]   # a tagged device: no user headers
        self.assert_local_admin(self.me(host=TAILNET, headers=tagged))
        self.assertEqual(wire(self.srv, "/", host=TAILNET, headers=SERVE).status, 200)
        self.assertEqual(wire(self.srv, "/api/projects", host=TAILNET, headers=SERVE).status, 200)
        made = wire(self.srv, f"{V1}/projects", host=TAILNET, method="POST", body={"key": "OWN", "name": "Owner"},
                    headers=[*SERVE, ("Origin", f"https://{TAILNET}"), ("Sec-Fetch-Site", "same-origin")])
        self.assertEqual(made.status, 201, made.raw)
        self.assertIn("backups", wire(self.srv, f"{V1}/health", host=TAILNET, headers=SERVE).body)
        self.assertEqual(self.proxied_lines(), [])

    def test_local_programs_on_the_same_board(self):
        self.assert_local_admin(self.me())
        self.assert_local_admin(self.me(host=f"localhost:{self.srv.port}"))
        self.assertEqual(self.srv.request("GET", f"{V1}/me")[1]["principal"], "local")

    def test_z_another_tailnet_name_funnel_and_other_proxies_are_refused(self):
        self.assert_refused(self.me(host="other.ts.net", headers=SERVE))
        self.assert_refused(self.me(host="other.tail1234.ts.net", headers=SERVE))
        self.assert_refused(self.me(host=TAILNET, headers=[*SERVE, ("Tailscale-Funnel-Request", "?1")]))
        self.assert_refused(self.me(headers=[("X-Forwarded-For", "198.51.100.23")]))
        self.assert_refused(self.me(version="HTTP/1.0"))
        self.assertEqual(len(self.proxied_lines()), 1)


class ForgedTailnetHostAndTheAllowList(TokenFreeServerCase):
    """LESTO_ALLOWED_HOSTS without *.ts.net: the allow-list is what stops a forged tailnet Host (403)."""
    ENV = {"LESTO_ALLOWED_HOSTS": "board.internal"}

    def test_the_allow_list_answers_403_before_authentication(self):
        forged = self.me(host="x.ts.net", headers=[("X-Forwarded-For", "198.51.100.23")])
        self.assertEqual(forged.status, 403, forged.raw)
        self.assertEqual(wire(self.srv, "/api/projects", host="x.ts.net").status, 403)
        self.assert_refused(self.me(host="board.internal", headers=[("X-Forwarded-For", "198.51.100.23")]))
        self.assert_local_admin(self.me(host="board.internal"))


class AccountsInstancesAreUnchanged(unittest.TestCase):
    """Design case 8: once accounts are required nothing here applies: the ordinary 401, sessions and tokens."""

    def server(self, **env):
        srv = Server(extra_env={**FAST, **env})
        self.addCleanup(srv.cleanup)
        srv.start()
        return srv

    def check(self, srv, host=None):
        proxy = [("X-Forwarded-For", "198.51.100.23"), ("X-Forwarded-Proto", "https")]
        for headers, version in ((proxy, "HTTP/1.1"), ([], "HTTP/1.0"), ([], "HTTP/1.1")):
            with self.subTest(headers=headers, version=version):
                r = wire(srv, f"{V1}/projects", headers=headers, version=version, host=host)
                self.assertEqual(r.status, 401, r.raw)
                self.assertNotIn(PROXIED_TEXT, r.message)
                self.assertIn("requires a login or a token", r.message)
        self.assertNotIn("looks proxied", srv.log())

    def test_with_a_user(self):
        srv = self.server()
        add_user(srv, "alice", "--admin")
        self.check(srv)
        # a session and a user's token are honoured through a proxy, HTTP/1.0 included
        c = Client(srv)
        self.assertEqual(c.login("alice", PW).status, 200)
        proxy = [("X-Forwarded-For", "198.51.100.23"), ("Via", "1.1 proxy")]
        self.assertEqual(c.call("GET", f"{V1}/me", headers=proxy).body["principal"], "alice")
        for version in ("HTTP/1.0", "HTTP/1.1"):
            me = wire(srv, f"{V1}/me", headers=[*proxy, ("Cookie", c.cookie)], version=version)
            self.assertEqual((me.status, me.body.get("principal")), (200, "alice"), me.raw)
        health = wire(srv, f"{V1}/health", headers=[("Cookie", c.cookie)]).body
        self.assertNotIn("proxied_requests_refused", health["warning_codes"])

    def test_with_lesto_auth_accounts(self):
        self.check(self.server(LESTO_AUTH="accounts"))

    def test_with_a_public_url(self):
        self.check(self.server(LESTO_PUBLIC_URL="https://board.example.test"), host="board.example.test")
