"""User accounts, sessions and auth modes (TKT-243; ADR-0017 and its amendments) against throwaway servers.

The contract suite (tests/test_api_contract.py) walks the new operations against the OpenAPI document and runs the
scope matrix; this file covers what a schema can't show:
- lesto/accounts.py by itself: the hash format, the PBKDF2 fallback, upgrade, the semaphore, the username and
  password rules, the throttle and the client address behind a trusted proxy, the cookie
- an instance with no users behaves exactly as before; the modes (LESTO_AUTH, the first user ends token-free mode)
- sessions: the cookie, server-side revocation (logout, password change, disabling, role change apply to the next
  request), expiry and idle timeout, buffered last_seen, CSRF without a token, one-time passwords
- the login throttle (429 + Retry-After, per username and per client address, memory only)
- users: the rules of the service layer, the last admin, one namespace of principals with service tokens
- a user's token is capped by the user's role; service tokens are unchanged
- `lesto user add|passwd|disable|enable|list --local`
- no password, hash or session id in responses, export, events, the mirror's JSON or server.log
- sessions end wherever the event epoch rotates: startup auto-restore, `lesto restore` (db copy: test_dbcopy.py)

Servers run with the fast-hash test seam (LESTO_TEST_SEAMS=1), except where the real parameters are the subject.
"""
import hashlib
import http.client
import json
import re
import shutil
import subprocess
import sys
import threading
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from email.message import Message

from harness import PYTHON, ROOT, Server, sqlite_only

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

V1 = "/api/v1"
FAST = {"LESTO_TEST_SEAMS": "1", "LESTO_TEST_FAST_HASH": "1"}
PW = "correct horse battery staple"
PW2 = "another fine long password"
Resp = namedtuple("Resp", "status headers body")


class Client:
    """A browser-like client: keeps the session cookie and, like a browser, sends Origin on writes."""

    def __init__(self, srv, origin=True):
        self.srv, self.origin, self.cookie = srv, origin, None

    def call(self, method, path, body=None, *, token=None, headers=(), origin=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
        try:
            data = json.dumps(body).encode() if body is not None else (b"" if method in ("POST", "PATCH", "PUT")
                                                                       else None)
            conn.putrequest(method, path)
            if data is not None:
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(len(data)))
            if token is not None:
                conn.putheader("Authorization", f"Bearer {token}")
            cookie = self.cookie if cookie is None else cookie
            if cookie:
                conn.putheader("Cookie", cookie)
            if (self.origin if origin is None else origin) and method != "GET":
                conn.putheader("Origin", f"http://127.0.0.1:{self.srv.port}")
            for name, value in headers:
                conn.putheader(name, value)
            conn.endheaders(data)
            r = conn.getresponse()
            raw = r.read()
            hdrs = {k.lower(): v for k, v in r.getheaders()}
        finally:
            conn.close()
        set_cookie = hdrs.get("set-cookie")
        if set_cookie:
            pair = set_cookie.split(";", 1)[0]
            self.cookie = None if "Max-Age=0" in set_cookie else pair
        parsed = json.loads(raw) if raw and hdrs.get("content-type", "").startswith("application/json") else raw
        return Resp(r.status, hdrs, parsed)

    def login(self, username, password=PW):
        return self.call("POST", V1 + "/session", {"username": username, "password": password})


def user_cli(srv, *args, password=None, env=None):
    """`lesto user ... --local` on this server's database, the password on standard input."""
    cmd = [PYTHON, str(ROOT / "server.py"), "user", *args, "--local"] + (["--password-stdin"] if password is not None
                                                                           else [])
    return subprocess.run(cmd, input=(password + "\n") if password is not None else None, env=env or srv.env(),
                          cwd=srv.dir, capture_output=True, text=True, timeout=120)


def add_user(srv, name, *flags, password=PW):
    r = user_cli(srv, "add", name, *flags, password=password)
    assert r.returncode == 0, r.stdout + r.stderr
    return r


def logged_in(srv, name, password=PW):
    c = Client(srv)
    r = c.login(name, password)
    assert r.status == 200, r.body
    return c


def error_code(r):
    return (r.status, r.body["error"]["code"] if isinstance(r.body, dict) and "error" in r.body else None)


def stored_hash(srv, username):
    return srv.sql("SELECT password_hash FROM users WHERE username_key = ?", (username.lower(),))[0][0]


def session_count(srv, username=None):
    if username is None:
        return srv.sql("SELECT COUNT(*) FROM sessions")[0][0]
    return srv.sql("SELECT COUNT(*) FROM sessions WHERE user_id = (SELECT id FROM users WHERE username_key = ?)",
                   (username.lower(),))[0][0]


# ---------------------------------------------------------------- lesto/accounts.py by itself (no server)

class Hashing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from lesto import accounts
        cls.a = accounts

    def test_scrypt_with_owasp_parameters_in_the_stored_string(self):
        if not self.a.HAVE_SCRYPT:
            self.skipTest("this Python has no hashlib.scrypt (LibreSSL)")
        h = self.a.hash_password(PW)
        algorithm, n, r, p, salt, key = h.split("$")
        self.assertEqual((algorithm, n, r, p), ("scrypt", "131072", "8", "1"))
        self.assertNotIn(PW, h)
        self.assertTrue(self.a.verify_password(PW, h))
        self.assertFalse(self.a.verify_password(PW + "x", h))
        self.assertFalse(self.a.needs_upgrade(h))
        self.assertNotEqual(h, self.a.hash_password(PW), "a fresh salt each time")

    def test_pbkdf2_fallback_and_upgrade_to_scrypt(self):
        """A Python on LibreSSL has no scrypt: PBKDF2-HMAC-SHA256 at OWASP's count, upgraded once scrypt exists."""
        saved = self.a.HAVE_SCRYPT
        self.a.HAVE_SCRYPT = False
        try:
            h = self.a.hash_password(PW)
            self.assertTrue(h.startswith("pbkdf2-sha256$600000$"), h[:30])
            self.assertTrue(self.a.verify_password(PW, h))
            self.assertFalse(self.a.verify_password("not the password!", h))
            self.assertFalse(self.a.needs_upgrade(h))
            scrypt_hash = "scrypt$1024$8$1$c2FsdHNhbHRzYWx0c2FsdA==$" + "A" * 43 + "="
            self.assertFalse(self.a.verify_password(PW, scrypt_hash), "can't be checked without scrypt")
            self.assertIn("no hashlib.scrypt", self.a.unusable_hash(scrypt_hash))
            self.assertFalse(self.a.needs_upgrade(scrypt_hash), "never downgraded to PBKDF2")
        finally:
            self.a.HAVE_SCRYPT = saved
        if saved:
            self.assertTrue(self.a.verify_password(PW, h), "a PBKDF2 hash still verifies where scrypt exists")
            self.assertTrue(self.a.needs_upgrade(h))

    def test_weaker_parameters_need_an_upgrade(self):
        import base64
        salt = b"0123456789abcdef"
        key = hashlib.pbkdf2_hmac("sha256", PW.encode(), salt, 1000, dklen=32)
        weak = f"pbkdf2-sha256$1000${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"
        self.assertTrue(self.a.verify_password(PW, weak))
        self.assertTrue(self.a.needs_upgrade(weak))

    def test_unknown_user_costs_a_hash_and_is_false(self):
        calls = []
        real = self.a._derive
        self.a._derive = lambda *args: calls.append(args[0]) or real(*args)
        try:
            self.assertFalse(self.a.verify_password(PW, None))
            self.assertFalse(self.a.verify_password(PW, "not a hash at all"))
            self.assertFalse(self.a.verify_password(None, None))
        finally:
            self.a._derive = real
        self.assertGreaterEqual(len(calls), 3, "each check derived a key")

    def test_malformed_or_hostile_stored_hashes_are_refused(self):
        for stored in ("", "scrypt$x", "scrypt$1048577$8$1$AAAA$AAAA", "scrypt$4294967296$8$1$AAAA$AAAA",
                       "scrypt$1024$8$1$not base64!$AAAA", "pbkdf2-sha256$99999999999$AAAA$AAAA", "md5$abc"):
            with self.subTest(stored=stored):
                self.assertFalse(self.a.verify_password(PW, stored))
                self.assertIsNotNone(self.a.unusable_hash(stored))

    def test_password_rules(self):
        self.assertEqual(self.a.check_password("a" * 12), "a" * 12)
        self.assertEqual(self.a.check_password("é" * 512), "é" * 512, "1024 bytes of UTF-8")
        for bad, code in (("a" * 11, "invalid_value"), ("é" * 513, "too_long"), ("a" * 1025, "too_long"),
                          (None, "invalid_value")):
            with self.subTest(length=len(bad or "")):
                with self.assertRaises(self.a.AccountError) as cm:
                    self.a.check_password(bad)
                self.assertEqual((cm.exception.kind, cm.exception.code), ("invalid", code))
                self.assertNotIn(bad or "aaaa", cm.exception.message)
        long = "a" * 1025
        self.assertFalse(self.a.verify_password(long, self.a._dummy_hash()))

    def test_username_rules(self):
        for ok in ("alice", "Alice.B", "a", "9lives", "x_y-z", "a" * 60):
            self.assertEqual(self.a.check_username(ok), ok)
        for bad in ("", ".alice", "-a", "al ice", "ali/ce", "älice", "a" * 61, "alice@example", None, 5):
            with self.subTest(username=bad):
                with self.assertRaises(self.a.AccountError):
                    self.a.check_username(bad)
        for reserved in ("local", "Web", "SYSTEM", "anonymous"):
            with self.subTest(reserved=reserved):
                with self.assertRaises(self.a.AccountError) as cm:
                    self.a.check_username(reserved)
                self.assertIn("reserved", cm.exception.message)

    def test_roles_are_the_scopes(self):
        self.assertEqual([self.a.role_scope(r) for r in ("viewer", "member", "admin")], ["read", "write", "admin"])
        self.assertEqual(self.a.capped_scope("admin", "viewer"), "read")
        self.assertEqual(self.a.capped_scope("admin", "member"), "write")
        self.assertEqual(self.a.capped_scope("read", "admin"), "read")
        self.assertEqual(self.a.capped_scope("write", "member"), "write")

    def test_semaphore_caps_concurrent_hashes(self):
        self.a.configure(concurrency=1, wait=0.05)
        try:
            self.a._slots.acquire()
            try:
                with self.assertRaises(self.a.HashBusy):
                    self.a.hash_password(PW)
            finally:
                self.a._slots.release()
            self.a.configure(concurrency=1, wait=60)
            done = []
            threads = [threading.Thread(target=lambda: done.append(self.a.verify_password(PW, None)))
                       for _ in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            self.assertEqual(done, [False] * 3, "the slot is free again, and waiters take their turn")
        finally:
            self.a.configure(concurrency=2, wait=15)


class Throttle(unittest.TestCase):
    def setUp(self):
        from lesto import accounts
        self.a, self.now = accounts, [1000.0]
        self.t = accounts.LoginThrottle(clock=lambda: self.now[0])

    def test_backoff_after_five_failures_per_username(self):
        keys = self.a.throttle_keys("Alice", "10.0.0.1")
        self.assertEqual(keys, [("user", "alice"), ("addr", "10.0.0.1")])
        for _ in range(4):
            self.t.failed(keys)
        self.assertEqual(self.t.retry_after(keys), 0)
        self.t.failed(keys)
        self.assertEqual(self.t.retry_after(keys), 31, "30 s, as whole seconds rounded up")
        self.assertEqual(self.t.retry_after(self.a.throttle_keys("bob", "10.0.0.2")), 0, "others are unaffected")
        self.assertGreater(self.t.retry_after(self.a.throttle_keys("ALICE", "10.9.9.9")), 0, "the username, any case")
        self.now[0] += 31
        self.assertEqual(self.t.retry_after(keys), 0)
        self.t.failed(keys)
        self.assertEqual(self.t.retry_after(keys), 61, "doubles with each further failure")
        for _ in range(20):
            self.now[0] += 1
            self.t.failed(keys)
        self.assertEqual(self.t.retry_after(keys), 901, "capped at 15 minutes")

    def test_success_clears_the_username_and_time_forgets(self):
        keys = self.a.throttle_keys("alice", "10.0.0.1")
        for _ in range(4):
            self.t.failed(keys)
        self.t.succeeded(keys[0])
        self.t.failed(keys)
        self.assertEqual(self.t.retry_after(keys), 0, "the count started again")
        for _ in range(3):
            self.t.failed(keys)
        self.now[0] += 901
        self.t.failed(keys)
        self.assertEqual(self.t.retry_after(keys), 0, "failures older than the window are forgotten")

    def test_an_address_is_blocked_after_twenty(self):
        for n in range(19):
            self.t.failed(self.a.throttle_keys(f"user{n}", "10.0.0.1"))
        self.assertEqual(self.t.retry_after(self.a.throttle_keys("fresh", "10.0.0.1")), 0)
        self.t.failed(self.a.throttle_keys("user19", "10.0.0.1"))
        self.assertGreater(self.t.retry_after(self.a.throttle_keys("fresh", "10.0.0.1")), 0)
        self.assertEqual(self.t.retry_after(self.a.throttle_keys("fresh", "10.0.0.2")), 0)

    def test_memory_is_bounded(self):
        t = self.a.LoginThrottle(clock=lambda: self.now[0], max_entries=100)
        for n in range(1000):
            self.now[0] += 0.01
            t.failed([("user", f"u{n}")])
        self.assertLessEqual(len(t._entries), 100)

    def test_client_address_only_from_a_trusted_proxy(self):
        trusted, bad = self.a.parse_proxies("")
        self.assertEqual(bad, [])
        addr = self.a.client_address
        self.assertEqual(addr("127.0.0.1", ["203.0.113.7"], trusted), "203.0.113.7")
        self.assertEqual(addr("127.0.0.1", ["198.51.100.1, 203.0.113.7"], trusted), "203.0.113.7", "the rightmost")
        self.assertEqual(addr("127.0.0.1", ["203.0.113.7, 127.0.0.1"], trusted), "203.0.113.7")
        self.assertEqual(addr("127.0.0.1", [], trusted), "127.0.0.1")
        self.assertEqual(addr("::1", ["203.0.113.7"], trusted), "203.0.113.7")
        self.assertEqual(addr("192.0.2.5", ["203.0.113.7"], trusted), "192.0.2.5", "an untrusted peer can't pick")
        self.assertEqual(addr("127.0.0.1", ["garbage"], trusted), "127.0.0.1")
        nets, bad = self.a.parse_proxies("10.0.0.0/8, nonsense, 192.0.2.5")
        self.assertEqual((len(nets), bad), (2, ["nonsense"]))
        self.assertEqual(addr("10.1.2.3", ["203.0.113.7"], nets), "203.0.113.7")
        self.assertEqual(addr("127.0.0.1", ["203.0.113.7"], nets), "127.0.0.1", "loopback only by default")


class Cookie(unittest.TestCase):
    def setUp(self):
        from lesto import accounts
        self.a = accounts

    def headers(self, *cookies):
        m = Message()
        for c in cookies:
            m["Cookie"] = c
        return m

    def test_flags(self):
        sid = self.a.new_session_id()
        self.assertGreaterEqual(len(sid), 43, "32 random bytes, URL-safe")
        plain = self.a.set_cookie(sid, False, 7776000)
        self.assertEqual(plain, f"lesto_session={sid}; Path=/; Max-Age=7776000; HttpOnly; SameSite=Lax")
        secure = self.a.set_cookie(sid, True, 60)
        self.assertEqual(secure, f"__Host-lesto_session={sid}; Path=/; Max-Age=60; HttpOnly; SameSite=Lax; Secure")
        self.assertNotIn("Domain", secure)
        self.assertIn("Max-Age=0", self.a.clear_cookie(False))
        self.assertEqual(len(self.a.session_hash(sid)), 64)

    def test_only_this_modes_cookie_counts(self):
        sid = self.a.new_session_id()
        self.assertEqual(self.a.cookie_value(self.headers(f"theme=dark; lesto_session={sid}; x=y"), False), sid)
        self.assertIsNone(self.a.cookie_value(self.headers(f"lesto_session={sid}"), True),
                          "under https only the __Host- cookie counts")
        self.assertEqual(self.a.cookie_value(self.headers(f"__Host-lesto_session={sid}"), True), sid)
        self.assertIsNone(self.a.cookie_value(self.headers("lesto_session=short"), False))
        self.assertIsNone(self.a.cookie_value(self.headers("lesto_session=has spaces and \"quotes\" in it....."), False))
        self.assertIsNone(self.a.cookie_value(self.headers(), False))


# ---------------------------------------------------------------- an instance with no users

class NoUsers(unittest.TestCase):
    """ADR-0017 §6: an existing instance with no users behaves exactly as before."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env=FAST).start()
        cls.c = Client(cls.srv, origin=False)

    @classmethod
    def tearDownClass(cls):
        cls.srv.cleanup()

    def test_no_credentials_is_the_local_admin(self):
        r = self.c.call("GET", V1 + "/me")
        self.assertEqual((r.status, r.body), (200, {"principal": "local", "scope": "admin", "auth": "none",
                                                     "user": None}))
        h = self.c.call("GET", V1 + "/health").body
        self.assertEqual(set(h), {"ok", "version", "build", "exposed", "backups", "database"})
        self.assertEqual(self.c.call("POST", V1 + "/projects", {"key": "NU", "name": "x"}).status, 201)
        t = self.c.call("POST", V1 + "/projects/NU/tickets", {"title": "y"}).body
        self.assertEqual(t["created_by"], {"principal": "local", "agent": None})
        self.assertEqual(self.c.call("GET", "/api/projects").status, 200, "the legacy API too")
        self.assertEqual(self.c.call("POST", "/api/projects/NU/tickets", {"title": "legacy"}).status, 201)
        self.assertIn("auth: token-free mode", self.srv.log())

    def test_a_stale_session_cookie_changes_nothing(self):
        """A browser may still hold a cookie (a restore to before the first user): it is ignored, and writes need
        no Origin, as before."""
        stale = "lesto_session=" + "A" * 43
        r = self.c.call("GET", V1 + "/me", cookie=stale)
        self.assertEqual((r.status, r.body["principal"]), (200, "local"))
        r = self.c.call("POST", V1 + "/projects", {"key": "ST", "name": "x"}, cookie=stale)
        self.assertEqual(r.status, 201, r.body)

    def test_login_is_refused_and_says_how_the_first_admin_is_made(self):
        r = self.c.login("alice")
        self.assertEqual(error_code(r), (409, "conflict"))
        self.assertIn("user add NAME --admin --local", r.body["error"]["message"])
        self.assertNotIn("set-cookie", r.headers)
        self.assertEqual(self.c.call("DELETE", V1 + "/session").status, 204)

    def test_me_password_needs_a_user(self):
        r = self.c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertEqual(error_code(r), (409, "conflict"))

    def test_lists(self):
        self.assertEqual(self.c.call("GET", V1 + "/users").body, {"items": [], "next_cursor": None})
        t = self.c.call("POST", V1 + "/tokens", {"name": "svc-nu", "scope": "read"}).body
        self.assertIsNone(t["user"])
        r = self.c.call("GET", V1 + "/projects", token=t["secret"])
        self.assertEqual(r.status, 200)
        me = self.c.call("GET", V1 + "/me", token=t["secret"]).body
        self.assertEqual(me, {"principal": "svc-nu", "scope": "read", "auth": "token", "user": None})


class Modes(unittest.TestCase):
    def server(self, **env):
        srv = Server(extra_env={**FAST, **env})
        self.addCleanup(srv.cleanup)
        return srv.start()

    def assert_closed(self, srv):
        c = Client(srv)
        for path in (V1 + "/projects", V1 + "/me", V1 + "/users", "/api/projects", "/api/export"):
            with self.subTest(path=path):
                r = c.call("GET", path)
                self.assertEqual(r.status, 401, r.body)
                self.assertEqual(r.headers["www-authenticate"], "Bearer")
        self.assertEqual(error_code(c.call("POST", V1 + "/projects", {"key": "NO", "name": "x"})),
                         (401, "unauthenticated"))
        self.assertEqual(set(c.call("GET", V1 + "/health").body), {"ok", "version", "build"})
        self.assertEqual(c.call("GET", V1 + "/meta").status, 200)
        self.assertEqual(c.call("GET", "/").status, 200, "the page itself is static")

    def test_the_first_user_ends_token_free_mode_while_the_server_runs(self):
        srv = self.server()
        c = Client(srv)
        self.assertEqual(c.call("GET", V1 + "/projects").status, 200)
        svc = c.call("POST", V1 + "/tokens", {"name": "svc", "scope": "write"}).body["secret"]
        add_user(srv, "alice", "--admin")
        self.assert_closed(srv)
        self.assertEqual(c.call("GET", V1 + "/projects", token=svc).status, 200, "a service token still works")
        self.assertIn("auth: a user account exists", srv.log())
        self.assertEqual(logged_in(srv, "alice").call("GET", V1 + "/projects").status, 200)
        srv.stop()
        srv.start()
        # a start on a database that has users says so at once, before any request
        after_restart = srv.log().rsplit("auth: token-free mode", 1)[1]
        self.assertIn("auth: a user account exists", after_restart)
        self.assert_closed(srv)

    def test_auth_accounts_without_users(self):
        srv = self.server(LESTO_AUTH="accounts")
        self.assert_closed(srv)
        self.assertEqual(error_code(Client(srv).login("alice")), (409, "conflict"))
        self.assertIn("auth: a login or a token is required (LESTO_AUTH=accounts)", srv.log())

    def test_auth_none_holds_only_while_no_user_exists(self):
        srv = self.server(LESTO_AUTH="none")
        self.assertEqual(Client(srv).call("GET", V1 + "/me").body["principal"], "local")
        add_user(srv, "alice", "--admin")
        self.assert_closed(srv)

    def test_an_unknown_value_fails_closed_with_a_warning(self):
        srv = self.server(LESTO_AUTH="open-sesame")
        self.assert_closed(srv)
        self.assertIn("WARNING: LESTO_AUTH='open-sesame' is not none or accounts; using accounts", srv.log())


@sqlite_only("the pending-migration seam is a SQLite versions folder; the rule itself is the same on PostgreSQL")
class DatabaseCannotBeAsked(unittest.TestCase):
    """While the database can't be asked whether a user exists (a pending migration here; PostgreSQL down is the
    same branch), an instance that has had a user fails closed. One that never had a user stays token-free."""

    def pending(self, with_user):
        from test_migrations import Spawned, extra_versions
        srv = Server(dialect="sqlite", extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        if with_user:
            add_user(srv, "alice", "--admin")
        srv.stop()
        srv.extra_env = {**FAST, **extra_versions(self, "9000_test_ok"), "LESTO_AUTO_MIGRATE": "0",
                         "LESTO_FAILURE_BACKOFF_SECONDS": "0"}
        p = Spawned(self, srv)
        return srv, p.wait_health()

    def test_fails_closed_once_the_instance_has_had_a_user(self):
        srv, health = self.pending(with_user=True)
        self.assertTrue((srv.dir / "users-exist").is_file(), "lesto user add left the marker")
        self.assertEqual(set(health), {"ok", "version", "build"}, "no details without credentials")
        c = Client(srv)
        for path in (V1 + "/backups", V1 + "/me", "/api/backups"):
            with self.subTest(path=path):
                self.assertEqual(c.call("GET", path).status, 401, path)
        r = c.call("GET", V1 + "/health", token="lsto_" + "x" * 43)
        self.assertEqual(r.status, 503, "a presented token can't be checked: never waved through")
        self.assertEqual(c.call("GET", V1 + "/projects").status, 401)

    def test_the_marker_is_also_left_by_the_running_server(self):
        srv = Server(dialect="sqlite", extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        self.assertFalse((srv.dir / "users-exist").exists())
        add_user(srv, "alice", "--admin")
        (srv.dir / "users-exist").unlink()   # as if the user came with a copied database
        self.assertEqual(Client(srv).call("GET", V1 + "/projects").status, 401)
        self.assertTrue((srv.dir / "users-exist").is_file())

    def test_an_instance_that_never_had_a_user_is_as_before(self):
        srv, health = self.pending(with_user=False)
        self.assertFalse((srv.dir / "users-exist").exists())
        self.assertEqual(health["database"]["schema"], "pending", "health's details, as before accounts")
        self.assertEqual(Client(srv).call("GET", V1 + "/backups").status, 200)
        self.assertEqual(Client(srv).call("GET", V1 + "/projects").status, 503)


# ---------------------------------------------------------------- sessions

class WithUsers(unittest.TestCase):
    """One server with alice (admin), bob (member) and vera (viewer)."""
    env = FAST

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env=cls.env).start()
        try:
            for name, flags in (("alice", ["--admin"]), ("bob", []), ("vera", ["--role", "viewer"])):
                add_user(cls.srv, name, *flags)
            cls.admin = logged_in(cls.srv, "alice")
            r = cls.admin.call("POST", V1 + "/projects", {"key": "AC", "name": "Accounts"})
            assert r.status == 201, r.body
        except BaseException:
            cls.srv.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.srv.cleanup()

    def new_user(self, name, role="member", **extra):
        r = self.admin.call("POST", V1 + "/users", {"username": name, "password": PW, "role": role,
                                                    "must_change_password": False, **extra})
        self.assertEqual(r.status, 201, r.body)
        return r.body


class Sessions(WithUsers):
    def test_login_sets_an_http_only_lax_cookie_and_stores_only_its_hash(self):
        c = Client(self.srv)
        r = c.login("Bob")
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual({k: r.body[k] for k in ("principal", "scope", "auth")},
                         {"principal": "bob", "scope": "write", "auth": "session"})
        self.assertEqual(r.body["user"]["username"], "bob")
        cookie = r.headers["set-cookie"]
        m = re.fullmatch(r"lesto_session=([A-Za-z0-9_-]{43,}); Path=/; Max-Age=7776000; HttpOnly; SameSite=Lax", cookie)
        self.assertTrue(m, cookie)
        sid = m.group(1)
        hashes = [row[0] for row in self.srv.sql("SELECT token_hash FROM sessions")]
        self.assertIn(hashlib.sha256(sid.encode()).hexdigest(), hashes)
        self.assertNotIn(sid, hashes)
        self.assertNotIn(sid, json.dumps(r.body))
        self.assertEqual(c.call("GET", V1 + "/me").body["principal"], "bob")

    def test_the_principal_is_the_user_and_the_agent_is_optional(self):
        c = logged_in(self.srv, "bob")
        t = c.call("POST", V1 + "/projects/AC/tickets", {"title": "by bob"}).body
        self.assertEqual(t["created_by"], {"principal": "bob", "agent": None})
        t2 = c.call("POST", V1 + "/projects/AC/tickets", {"title": "by bob's agent", "actor": "leo"}).body
        self.assertEqual(t2["created_by"], {"principal": "bob", "agent": "leo"})
        r = c.call("POST", f"/api/tickets/{t['key']}/comments", {"body": "legacy", "author": "web"})
        self.assertEqual(r.status, 201, r.body)
        rows = self.srv.sql("SELECT actor_principal FROM events WHERE subject_key = ? ORDER BY seq", (t["key"],))
        self.assertEqual({row[0] for row in rows}, {"bob"})

    def test_roles_are_scopes(self):
        vera, bob = logged_in(self.srv, "vera"), logged_in(self.srv, "bob")
        self.assertEqual(vera.call("GET", V1 + "/projects").status, 200)
        r = vera.call("POST", V1 + "/projects/AC/tickets", {"title": "no"})
        self.assertEqual(error_code(r), (403, "insufficient_scope"))
        self.assertEqual(r.body["error"]["scope"], "write")
        self.assertEqual(vera.call("POST", "/api/projects/AC/tickets", {"title": "no"}).status, 403)
        self.assertEqual(bob.call("POST", V1 + "/projects/AC/tickets", {"title": "yes"}).status, 201)
        for path in ("/users", "/tokens", "/export"):
            with self.subTest(path=path):
                self.assertEqual(error_code(bob.call("GET", V1 + path)), (403, "insufficient_scope"))
        self.assertEqual(self.admin.call("GET", V1 + "/users").status, 200)
        self.assertEqual(set(vera.call("GET", V1 + "/health").body),
                         {"ok", "version", "build", "exposed", "backups", "database"})

    def test_wrong_password_unknown_user_and_disabled_user_look_the_same(self):
        self.new_user("gone")
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/gone", {"disabled": True}).status, 200)
        answers = set()
        for name, password in (("bob", "not the password"), ("nobody-here", PW), ("gone", PW), ("b b", PW)):
            r = Client(self.srv).login(name, password)
            self.assertEqual(error_code(r), (401, "unauthenticated"), name)
            self.assertNotIn("set-cookie", r.headers)
            answers.add(r.body["error"]["message"])
        self.assertEqual(answers, {"wrong username or password"})

    def test_csrf_a_cookie_write_must_come_from_this_site(self):
        c = logged_in(self.srv, "bob")
        body = {"title": "csrf"}
        path = V1 + "/projects/AC/tickets"
        good = f"http://127.0.0.1:{self.srv.port}"
        cases = [
            ("no Origin, no Sec-Fetch-Site", dict(origin=False), 403),
            ("Sec-Fetch-Site: same-origin alone", dict(origin=False, headers=[("Sec-Fetch-Site", "same-origin")]), 201),
            ("an allowed Origin", dict(origin=True), 201),
            ("an allowed Origin, but the browser says cross-site",
             dict(origin=True, headers=[("Sec-Fetch-Site", "cross-site")]), 403),
            ("same-site is not same-origin", dict(origin=True, headers=[("Sec-Fetch-Site", "same-site")]), 403),
            ("a foreign Origin", dict(origin=False, headers=[("Origin", "https://evil.example")]), 403),
        ]
        for name, kw, status in cases:
            with self.subTest(case=name):
                r = c.call("POST", path, body, **kw)
                self.assertEqual(r.status, status, r.body)
                if status == 403:
                    self.assertEqual(r.body["error"]["code"], "origin_not_allowed")
        self.assertEqual(c.call("POST", "/api/projects/AC/tickets", body, origin=False).status, 403, "legacy too")
        self.assertEqual(c.call("DELETE", V1 + "/session", origin=False).status, 403)
        self.assertEqual(c.call("GET", path, origin=False).status, 200, "a GET needs neither")
        token = self.admin.call("POST", V1 + "/tokens", {"name": "csrf-svc", "scope": "write"}).body["secret"]
        r = Client(self.srv, origin=False).call("POST", path, body, token=token)
        self.assertEqual(r.status, 201, "a Bearer token is not ambient: exempt")

    def test_login_csrf_a_login_must_come_from_this_site_too(self):
        """Another site (the default allow-list has *.ts.net) must not sign a browser in as its own user."""
        body = {"username": "bob", "password": PW}
        cases = [("no Origin, no Sec-Fetch-Site", dict(origin=False), 403),
                 ("an allowed Origin, but cross-site", dict(headers=[("Sec-Fetch-Site", "cross-site")]), 403),
                 ("same-site", dict(headers=[("Sec-Fetch-Site", "same-site")]), 403),
                 ("a foreign Origin", dict(origin=False, headers=[("Origin", "https://evil.example")]), 403),
                 ("Sec-Fetch-Site: same-origin", dict(origin=False, headers=[("Sec-Fetch-Site", "same-origin")]), 200),
                 ("an allowed Origin", dict(), 200)]
        before = session_count(self.srv, "bob")
        made = 0
        for name, kw, status in cases:
            with self.subTest(case=name):
                c = Client(self.srv)
                r = c.call("POST", V1 + "/session", body, **kw)
                self.assertEqual(r.status, status, r.body)
                if status == 403:
                    self.assertEqual(r.body["error"]["code"], "origin_not_allowed")
                    self.assertNotIn("set-cookie", r.headers)
                    self.assertIsNone(c.cookie)
                else:
                    made += 1
        self.assertEqual(session_count(self.srv, "bob"), before + made, "a refused login makes no session")
        token = self.admin.call("POST", V1 + "/tokens", {"name": "login-csrf-svc", "scope": "admin"}).body["secret"]
        r = Client(self.srv, origin=False).call("POST", V1 + "/session", body, token=token)
        self.assertEqual(r.status, 403, "a Bearer token doesn't exempt a login: the answer sets a cookie")

    def test_logout_ends_the_session_on_the_server(self):
        c = logged_in(self.srv, "bob")
        cookie = c.cookie
        r = c.call("DELETE", V1 + "/session")
        self.assertEqual(r.status, 204)
        self.assertIn("Max-Age=0", r.headers["set-cookie"])
        self.assertEqual(c.call("GET", V1 + "/me", cookie=cookie).status, 401, "the old cookie is worthless")
        self.assertEqual(Client(self.srv).call("DELETE", V1 + "/session").status, 204, "without a session too")

    def test_a_login_always_gets_a_new_id(self):
        c = logged_in(self.srv, "bob")
        first = c.cookie
        self.assertEqual(c.login("bob").status, 200)
        self.assertNotEqual(c.cookie, first)
        self.assertEqual(c.call("GET", V1 + "/me", cookie=first).status, 401, "the earlier session ended")
        self.assertEqual(c.call("GET", V1 + "/me").status, 200)

    def test_a_presented_token_never_falls_back_to_the_cookie(self):
        c = logged_in(self.srv, "bob")
        r = c.call("GET", V1 + "/projects", token="lsto_not-a-real-token")
        self.assertEqual(error_code(r), (401, "unauthenticated"))
        read = self.admin.call("POST", V1 + "/tokens", {"name": "order-read", "scope": "read"}).body["secret"]
        me = c.call("GET", V1 + "/me", token=read).body
        self.assertEqual((me["principal"], me["scope"], me["auth"]), ("order-read", "read", "token"))

    def test_role_change_disable_and_reset_apply_to_the_next_request(self):
        self.new_user("carol")
        c = logged_in(self.srv, "carol")
        self.assertEqual(c.call("POST", V1 + "/projects/AC/tickets", {"title": "member"}).status, 201)
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/carol", {"role": "viewer"}).status, 200)
        self.assertEqual(c.call("POST", V1 + "/projects/AC/tickets", {"title": "viewer"}).status, 403)
        self.assertEqual(c.call("GET", V1 + "/me").body["scope"], "read")
        other = logged_in(self.srv, "carol")
        r = self.admin.call("PATCH", V1 + "/users/carol", {"password": PW2, "must_change_password": False})
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual(session_count(self.srv, "carol"), 0, "a reset ends every session")
        self.assertEqual(c.call("GET", V1 + "/me").status, 401)
        self.assertEqual(other.call("GET", V1 + "/me").status, 401)
        self.assertEqual(Client(self.srv).login("carol", PW).status, 401)
        c = logged_in(self.srv, "carol", PW2)
        r = self.admin.call("PATCH", V1 + "/users/CAROL", {"disabled": True})
        self.assertEqual((r.status, r.body["disabled"]), (200, True))
        self.assertIsNotNone(r.body["disabled_at"])
        self.assertEqual(c.call("GET", V1 + "/me").status, 401)
        self.assertEqual(session_count(self.srv, "carol"), 0)
        self.assertEqual(Client(self.srv).login("carol", PW2).status, 401)
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/carol", {"disabled": False}).body["disabled"], False)
        self.assertEqual(Client(self.srv).login("carol", PW2).status, 200)

    def test_absolute_lifetime_and_idle_timeout(self):
        self.new_user("timo")
        for column, value, why in (("expires_at", "2020-01-01T00:00:00Z", "past its absolute lifetime"),
                                   ("last_seen_at", "2020-01-01T00:00:00Z", "idle for longer than 14 days")):
            with self.subTest(column=column):
                c = logged_in(self.srv, "timo")
                self.assertEqual(c.call("GET", V1 + "/me").status, 200)
                self.srv.sql(f"UPDATE sessions SET {column} = ? WHERE user_id = (SELECT id FROM users WHERE "
                             "username_key = 'timo')", (value,))
                if column == "last_seen_at":  # the buffered use of the GET above still counts: restart drops it
                    self.assertEqual(c.call("GET", V1 + "/me").status, 200, "a use not flushed yet counts")
                    self.restart(flush=False)
                self.assertEqual(c.call("GET", V1 + "/me").status, 401, why)
        self.assertEqual(Client(self.srv).login("timo").status, 200)
        self.assertEqual(session_count(self.srv, "timo"), 1, "a login prunes the dead ones")

    def restart(self, flush=True):
        if flush:
            self.srv.stop()
        else:
            self.srv.kill()
        self.srv.start()

    def test_last_seen_is_buffered_and_written_at_shutdown(self):
        self.new_user("lena")
        c = logged_in(self.srv, "lena")
        old = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.srv.sql("UPDATE sessions SET last_seen_at = ?, created_at = ? WHERE user_id = (SELECT id FROM users "
                     "WHERE username_key = 'lena')", (old, old))
        revision = self.srv.sql("SELECT value FROM meta WHERE key = 'revision'")[0][0]
        self.assertEqual(c.call("GET", V1 + "/projects").status, 200)
        lena = ("SELECT COUNT(*) FROM sessions WHERE last_seen_at < ? AND user_id = (SELECT id FROM users WHERE "
                "username_key = 'lena')")
        stale = self.srv.sql(lena, (recent,))[0][0]
        self.assertEqual(stale, 1, "a GET stays a read: nothing written yet")
        self.assertEqual(self.srv.sql("SELECT value FROM meta WHERE key = 'revision'")[0][0], revision)
        self.restart()
        self.assertEqual(self.srv.sql(lena, (recent,))[0][0], 0, "written at shutdown")
        self.assertEqual(session_count(self.srv, "lena"), 1)
        self.assertEqual(c.call("GET", V1 + "/me").status, 200, "sessions survive a restart")


class OneTimePassword(WithUsers):
    def test_must_change_password_opens_only_me_until_changed(self):
        r = self.admin.call("POST", V1 + "/users", {"username": "newbie", "password": PW, "role": "member"})
        self.assertEqual((r.status, r.body["must_change_password"]), (201, True), "one-time by default")
        c = Client(self.srv)
        r = c.login("newbie")
        self.assertEqual((r.status, r.body["user"]["must_change_password"]), (200, True))
        self.assertEqual(c.call("GET", V1 + "/me").status, 200)
        self.assertEqual(c.call("GET", V1 + "/meta").status, 200)
        for method, path, body in (("GET", V1 + "/projects", None), ("GET", "/api/projects", None),
                                   ("POST", V1 + "/projects/AC/tickets", {"title": "no"}),
                                   ("POST", "/api/projects/AC/tickets", {"title": "no"})):
            with self.subTest(path=path, method=method):
                r = c.call(method, path, body)
                self.assertEqual(r.status, 403, r.body)
                self.assertIn("change your one-time password", json.dumps(r.body))
        self.assertEqual(error_code(c.call("GET", V1 + "/projects")), (403, "insufficient_scope"))
        old = c.cookie
        bad = [({"current_password": "not the password", "new_password": PW2}, "current_password"),
               ({"current_password": PW, "new_password": "short"}, "new_password"),
               ({"current_password": PW, "new_password": PW}, "new_password")]
        for body, field in bad:
            with self.subTest(field=field, body=sorted(body)):
                r = c.call("POST", V1 + "/me/password", body)
                self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
                self.assertEqual(r.body["error"]["field"], field)
                self.assertNotIn(PW, json.dumps(r.body))
        r = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertEqual(r.status, 204, r.body)
        self.assertNotEqual(c.cookie, old, "a new session id with the new password")
        self.assertEqual(c.call("GET", V1 + "/me", cookie=old).status, 401)
        me = c.call("GET", V1 + "/me").body
        self.assertFalse(me["user"]["must_change_password"])
        self.assertEqual(c.call("GET", V1 + "/projects").status, 200)
        self.assertEqual(Client(self.srv).login("newbie", PW).status, 401)
        self.assertEqual(Client(self.srv).login("newbie", PW2).status, 200)

    def test_a_password_change_ends_the_other_sessions(self):
        self.new_user("multi")
        here, there = logged_in(self.srv, "multi"), logged_in(self.srv, "multi")
        r = here.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertEqual(r.status, 204)
        self.assertEqual(there.call("GET", V1 + "/me").status, 401)
        self.assertEqual(here.call("GET", V1 + "/me").status, 200)
        self.assertEqual(session_count(self.srv, "multi"), 1)

    def test_an_admin_reset_is_one_time_by_default(self):
        self.new_user("reset-me")
        r = self.admin.call("PATCH", V1 + "/users/reset-me", {"password": PW2})
        self.assertEqual((r.status, r.body["must_change_password"]), (200, True))
        c = logged_in(self.srv, "reset-me", PW2)
        self.assertEqual(c.call("GET", V1 + "/projects").status, 403)


class SecureCookie(unittest.TestCase):
    def test_https_public_url_makes_the_cookie_secure_and_host_bound(self):
        srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": "https://board.example"})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        c = Client(srv)
        r = c.login("alice")
        self.assertEqual(r.status, 200, r.body)
        cookie = r.headers["set-cookie"]
        self.assertTrue(cookie.startswith("__Host-lesto_session="), cookie)
        self.assertTrue(cookie.endswith("; Path=/; Max-Age=7776000; HttpOnly; SameSite=Lax; Secure"), cookie)
        self.assertEqual(c.call("GET", V1 + "/me").status, 200)
        plain = c.cookie.replace("__Host-", "")
        self.assertEqual(c.call("GET", V1 + "/me", cookie=plain).status, 401, "the unprefixed name is not accepted")
        r = c.call("DELETE", V1 + "/session", headers=[("Sec-Fetch-Site", "same-origin")], origin=False)
        self.assertTrue(r.headers["set-cookie"].startswith("__Host-lesto_session=;"))
        self.assertTrue(r.headers["set-cookie"].endswith("; Secure"))


class SessionSettings(unittest.TestCase):
    def test_lifetimes_are_settings(self):
        srv = Server(extra_env={**FAST, "LESTO_SESSION_MAX_DAYS": "2", "LESTO_SESSION_IDLE_DAYS": "1"})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        c = Client(srv)
        self.assertIn("Max-Age=172800;", c.login("alice").headers["set-cookie"])
        srv.sql("UPDATE sessions SET last_seen_at = ?, created_at = ?", ("2026-01-01T00:00:00Z",) * 2)
        srv.kill()   # drop the buffered use, so only the stored last_seen_at counts
        srv.start()
        self.assertEqual(c.call("GET", V1 + "/me").status, 401, "idle for more than a day")


# ---------------------------------------------------------------- the login throttle

class LoginThrottle(unittest.TestCase):
    def setUp(self):
        self.srv = Server(extra_env=FAST)
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        add_user(self.srv, "alice", "--admin")
        add_user(self.srv, "bob")

    def test_429_with_retry_after_per_username_and_memory_only(self):
        c = Client(self.srv)
        for n in range(5):
            self.assertEqual(c.login("alice", f"wrong password {n}").status, 401)
        r = c.login("alice", PW)
        self.assertEqual(error_code(r), (429, "rate_limited"), "even the right password waits")
        self.assertRegex(r.headers["retry-after"], r"^[0-9]+$")
        self.assertTrue(25 <= int(r.headers["retry-after"]) <= 31, r.headers["retry-after"])
        self.assertNotIn("set-cookie", r.headers)
        self.assertEqual(c.login("ALICE", PW).status, 429, "the username in any case")
        self.assertEqual(c.login("bob", PW).status, 200, "another user from the same address is not blocked")
        log = self.srv.log()
        self.assertEqual(log.count("login failed for user 'alice' from 127.0.0.1"), 5)
        self.assertNotIn("wrong password", log)
        tables = {r[0] for r in self.srv.sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            if self.srv.dialect == "postgresql" else "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertFalse({t for t in tables if "attempt" in t or "throttle" in t}, "no login-attempt table")
        self.srv.stop()
        self.srv.start()
        self.assertEqual(c.login("alice", PW).status, 200, "the counters are memory only: a restart resets them")

    def test_per_client_address_behind_the_trusted_proxy(self):
        """The peer is loopback (a trusted proxy by default), so X-Forwarded-For names the client."""
        c = Client(self.srv)
        there = [("X-Forwarded-For", "203.0.113.7")]
        for n in range(20):
            r = c.call("POST", V1 + "/session", {"username": f"guess{n}", "password": PW}, headers=there)
            self.assertEqual(r.status, 401, n)
        r = c.call("POST", V1 + "/session", {"username": "bob", "password": PW}, headers=there)
        self.assertEqual(error_code(r), (429, "rate_limited"), "that address is blocked, whatever the username")
        r = c.call("POST", V1 + "/session", {"username": "bob", "password": PW},
                   headers=[("X-Forwarded-For", "203.0.113.8")])
        self.assertEqual(r.status, 200, "another address is not")
        log = self.srv.log()
        self.assertIn("login failed for an unknown user ('gu...') from 203.0.113.7", log)
        self.assertNotIn("guess19", log, "an unknown username is not logged in full")

    def test_wrong_current_password_counts_too(self):
        c = logged_in(self.srv, "bob")
        for n in range(5):
            r = c.call("POST", V1 + "/me/password", {"current_password": f"wrong password {n}", "new_password": PW2})
            self.assertEqual(r.status, 400)
        r = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertEqual(error_code(r), (429, "rate_limited"))
        self.assertIn("retry-after", r.headers)


# ---------------------------------------------------------------- users, the service layer's rules

class Users(WithUsers):
    def test_create_validation(self):
        base = {"username": "valid-name", "password": PW, "role": "member"}
        cases = [({"username": ".dot"}, "username"), ({"username": "has space"}, "username"),
                 ({"username": "a" * 61}, "username"), ({"username": "ünï"}, "username"),
                 ({"username": "local"}, "username"), ({"username": "Anonymous"}, "username"),
                 ({"username": "web"}, "username"), ({"username": "system"}, "username"),
                 ({"password": "too short"}, "password"), ({"password": "a" * 1025}, "password"),
                 ({"role": "owner"}, "role"), ({"display_name": "x" * 101}, "display_name")]
        for change, field in cases:
            with self.subTest(change={k: str(v)[:12] for k, v in change.items()}):
                r = self.admin.call("POST", V1 + "/users", {**base, **change})
                self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
                self.assertEqual(r.body["error"]["field"], field)
                self.assertNotIn(PW, json.dumps(r.body))
        for missing in ("username", "password", "role"):
            body = {k: v for k, v in base.items() if k != missing}
            self.assertEqual(error_code(self.admin.call("POST", V1 + "/users", body)), (400, "validation_failed"))
        self.assertEqual([u["username"] for u in self.admin.call("GET", V1 + "/users").body["items"]
                          if u["username"] == "valid-name"], [], "nothing was created")

    def test_create_and_the_one_namespace_of_principals(self):
        r = self.admin.call("POST", V1 + "/users", {"username": "Dora", "password": PW, "role": "viewer",
                                                    "display_name": "  Dora D.  "})
        self.assertEqual(r.status, 201, r.body)
        self.assertEqual(r.headers["location"], "/api/v1/users/Dora")
        self.assertEqual({k: r.body[k] for k in ("username", "display_name", "role", "disabled", "disabled_at")},
                         {"username": "Dora", "display_name": "Dora D.", "role": "viewer", "disabled": False,
                          "disabled_at": None})
        self.assertEqual(set(r.body), {"username", "display_name", "role", "disabled", "disabled_at",
                                       "must_change_password", "created_at", "password_changed_at"})
        dup = self.admin.call("POST", V1 + "/users", {"username": "dORA", "password": PW, "role": "member"})
        self.assertEqual(error_code(dup), (409, "already_exists"))
        # a service token's name is a principal: a user can't take it, revoked or not, in any case
        tok = self.admin.call("POST", V1 + "/tokens", {"name": "CI-Runner", "scope": "write"}).body
        self.assertEqual(self.admin.call("DELETE", f"{V1}/tokens/{tok['id']}").status, 204)
        clash = self.admin.call("POST", V1 + "/users", {"username": "ci-runner", "password": PW, "role": "member"})
        self.assertEqual(error_code(clash), (409, "already_exists"), clash.body)
        # and a service token can't take a username
        r = self.admin.call("POST", V1 + "/tokens", {"name": "DORA", "scope": "read"})
        self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
        self.assertEqual(r.body["error"]["field"], "name")
        # a user's own token is a label, not a principal: any name, and it doesn't block a later username
        r = self.admin.call("POST", V1 + "/tokens", {"name": "future-user", "scope": "read", "user": "dora"})
        self.assertEqual((r.status, r.body["user"]), (201, "Dora"), r.body)
        r = self.admin.call("POST", V1 + "/users", {"username": "future-user", "password": PW, "role": "viewer"})
        self.assertEqual(r.status, 201, r.body)

    def test_update_and_the_username_never_changes(self):
        self.new_user("erin")
        for body in ({"username": "renamed"}, {"username": "erin"}, {"display_name": "X", "username": "renamed"}):
            r = self.admin.call("PATCH", V1 + "/users/erin", body)
            self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
            self.assertEqual(r.body["error"]["field"], "username")
        r = self.admin.call("PATCH", V1 + "/users/erin", {"display_name": "Erin E.", "role": "admin"})
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual((r.body["username"], r.body["display_name"], r.body["role"]), ("erin", "Erin E.", "admin"))
        self.assertEqual(error_code(self.admin.call("PATCH", V1 + "/users/renamed", {})), (404, "not_found"))
        self.assertEqual(error_code(self.admin.call("PATCH", V1 + "/users/no%20such", {})), (404, "not_found"))
        self.assertEqual(error_code(self.admin.call("PATCH", V1 + "/users/erin", {"role": "root"})),
                         (400, "validation_failed"))
        self.assertEqual(error_code(self.admin.call("PATCH", V1 + "/users/erin", {"password": "short"})),
                         (400, "validation_failed"))
        self.assertEqual(self.admin.call("DELETE", V1 + "/users/erin").status, 405, "users are never deleted")
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/erin", {"role": "member"}).status, 200)

    def test_users_page(self):
        names = [u["username"] for u in self.admin.call("GET", V1 + "/users").body["items"]]
        self.assertEqual(names[:3], ["alice", "bob", "vera"], "in the order they were added")
        page = self.admin.call("GET", V1 + "/users?limit=2").body
        self.assertEqual([u["username"] for u in page["items"]], ["alice", "bob"])
        rest = self.admin.call("GET", V1 + f"/users?limit=200&cursor={page['next_cursor']}").body
        self.assertEqual(rest["items"][0]["username"], "vera")
        self.assertIsNone(rest["next_cursor"])

    def test_an_idempotency_key_is_never_stored_for_a_request_with_a_password(self):
        before = self.srv.sql("SELECT COUNT(*) FROM idempotency_keys")[0][0]
        key = [("Idempotency-Key", "accounts-key-1")]
        r = self.admin.call("POST", V1 + "/users", {"username": "idem", "password": PW, "role": "viewer"}, headers=key)
        self.assertEqual(r.status, 201)
        again = self.admin.call("POST", V1 + "/users", {"username": "idem", "password": PW, "role": "viewer"},
                                headers=key)
        self.assertEqual(error_code(again), (409, "already_exists"), "not replayed: nothing was stored")
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/idem", {"password": PW2}, headers=key).status, 200)
        self.assertEqual(Client(self.srv).call("POST", V1 + "/session", {"username": "idem", "password": PW2},
                                               headers=key).status, 200)
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM idempotency_keys")[0][0], before)
        bad = self.admin.call("POST", V1 + "/users", {"username": "idem2", "password": PW, "role": "viewer"},
                              headers=[("Idempotency-Key", "has space")])
        self.assertEqual(error_code(bad), (400, "validation_failed"), "still format-checked")


class LastAdmin(unittest.TestCase):
    def test_the_last_active_admin_stays_one(self):
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        add_user(srv, "bob")
        admin = logged_in(srv, "alice")
        for change in ({"disabled": True}, {"role": "member"}, {"role": "viewer"}):
            with self.subTest(change=change):
                r = admin.call("PATCH", V1 + "/users/alice", change)
                self.assertEqual(error_code(r), (409, "conflict"), r.body)
                self.assertIn("last active admin", r.body["error"]["message"])
        r = user_cli(srv, "disable", "alice")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("last active admin", r.stderr)
        self.assertEqual(admin.call("GET", V1 + "/users").status, 200, "still the admin")
        self.assertEqual(admin.call("PATCH", V1 + "/users/bob", {"role": "admin"}).status, 200)
        self.assertEqual(admin.call("PATCH", V1 + "/users/alice", {"role": "member"}).status, 200, "now there are two")
        self.assertEqual(error_code(admin.call("GET", V1 + "/users")), (403, "insufficient_scope"))


class UserTokens(WithUsers):
    """ADR-0017 §8: a user's token acts as the user, capped by the role, read on every request."""

    def test_capped_by_the_role_and_stopped_with_the_user(self):
        self.new_user("tom")
        r = self.admin.call("POST", V1 + "/tokens", {"name": "tom's laptop", "scope": "admin", "user": "Tom"})
        self.assertEqual((r.status, r.body["user"], r.body["scope"]), (201, "tom", "admin"), r.body)
        secret = r.body["secret"]
        c = Client(self.srv, origin=False)
        me = c.call("GET", V1 + "/me", token=secret).body
        self.assertEqual((me["principal"], me["scope"], me["auth"], me["user"]["username"]),
                         ("tom", "write", "token", "tom"), "an admin token of a member is a write token")
        t = c.call("POST", V1 + "/projects/AC/tickets", {"title": "by tom's token", "actor": "agent-x"},
                   token=secret)
        self.assertEqual((t.status, t.body["created_by"]), (201, {"principal": "tom", "agent": "agent-x"}))
        self.assertEqual(error_code(c.call("GET", V1 + "/tokens", token=secret)), (403, "insufficient_scope"))
        listed = next(i for i in self.admin.call("GET", V1 + "/tokens").body["items"] if i["id"] == r.body["id"])
        self.assertEqual((listed["user"], listed["name"]), ("tom", "tom's laptop"))
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/tom", {"role": "viewer"}).status, 200)
        self.assertEqual(c.call("POST", V1 + "/projects/AC/tickets", {"title": "no"}, token=secret).status, 403)
        self.assertEqual(c.call("GET", V1 + "/projects", token=secret).status, 200)
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/tom", {"role": "admin"}).status, 200)
        self.assertEqual(c.call("GET", V1 + "/tokens", token=secret).status, 200, "the role is read on each request")
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/tom", {"disabled": True}).status, 200)
        r = c.call("GET", V1 + "/projects", token=secret)
        self.assertEqual(error_code(r), (401, "unauthenticated"), "disabling a user disables their tokens")
        self.assertEqual(c.call("GET", "/api/projects", token=secret).status, 401)

    def test_unknown_owner_and_service_tokens_unchanged(self):
        r = self.admin.call("POST", V1 + "/tokens", {"name": "x", "scope": "read", "user": "nobody-here"})
        self.assertEqual(error_code(r), (400, "validation_failed"))
        self.assertEqual(r.body["error"]["field"], "user")
        svc = self.admin.call("POST", V1 + "/tokens", {"name": "svc-bot", "scope": "admin", "user": None}).body
        self.assertIsNone(svc["user"])
        self.assertEqual(svc["created_by"], {"principal": "alice", "agent": None})
        c = Client(self.srv, origin=False)
        me = c.call("GET", V1 + "/me", token=svc["secret"]).body
        self.assertEqual(me, {"principal": "svc-bot", "scope": "admin", "auth": "token", "user": None})
        t = c.call("POST", V1 + "/projects/AC/tickets", {"title": "by a service"}, token=svc["secret"]).body
        self.assertEqual(t["created_by"], {"principal": "svc-bot", "agent": None})

    def test_token_local_with_user(self):
        cmd = [PYTHON, str(ROOT / "server.py"), "token", "create", "cli-owned", "--scope", "admin", "--user", "vera",
               "--local"]
        r = subprocess.run(cmd, env=self.srv.env(), cwd=self.srv.dir, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        me = Client(self.srv).call("GET", V1 + "/me", token=r.stdout.strip()).body
        self.assertEqual((me["principal"], me["scope"]), ("vera", "read"))
        for args, text in ((["bob", "--scope", "read"], "is a user's name"),
                           (["y", "--scope", "read", "--user", "nobody"], "not found")):
            with self.subTest(args=args):
                r = subprocess.run([PYTHON, str(ROOT / "server.py"), "token", "create", *args, "--local"],
                                   env=self.srv.env(), cwd=self.srv.dir, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(text, r.stderr)
                self.assertEqual(r.stdout, "")


# ---------------------------------------------------------------- the terminal

class UserCli(unittest.TestCase):
    def setUp(self):
        self.srv = Server(extra_env=FAST)
        self.addCleanup(self.srv.cleanup)
        self.srv.start()

    def test_add_passwd_disable_enable_list(self):
        r = add_user(self.srv, "Alice", "--admin", "--display-name", "Alice A.")
        self.assertIn("created user 'Alice' (admin)", r.stderr)
        self.assertNotIn(PW, r.stdout + r.stderr)
        add_user(self.srv, "bob")
        add_user(self.srv, "vera", "--role", "viewer", "--must-change")
        r = user_cli(self.srv, "list")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.splitlines()
        self.assertEqual([ln.split()[:3] for ln in lines], [["Alice", "admin", "active"], ["bob", "member", "active"],
                                                            ["vera", "viewer", "active"]])
        self.assertIn("(must change)", lines[2])
        self.assertNotIn("scrypt", r.stdout)
        self.assertNotIn("pbkdf2", r.stdout)
        alice = logged_in(self.srv, "alice")
        self.assertEqual(alice.call("GET", V1 + "/me").body["user"]["display_name"], "Alice A.")
        self.assertTrue(Client(self.srv).login("vera").body["user"]["must_change_password"])
        # passwd: the old password and the old sessions are gone
        bob = logged_in(self.srv, "bob")
        r = user_cli(self.srv, "passwd", "BOB", password=PW2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("sessions ended", r.stderr)
        self.assertEqual(bob.call("GET", V1 + "/me").status, 401)
        self.assertEqual(Client(self.srv).login("bob", PW).status, 401)
        bob = logged_in(self.srv, "bob", PW2)
        # disable, enable
        self.assertEqual(user_cli(self.srv, "disable", "bob").returncode, 0)
        self.assertEqual(bob.call("GET", V1 + "/me").status, 401)
        self.assertEqual(Client(self.srv).login("bob", PW2).status, 401)
        self.assertIn("disabled", user_cli(self.srv, "list").stdout.splitlines()[1])
        self.assertEqual(user_cli(self.srv, "enable", "bob").returncode, 0)
        self.assertEqual(Client(self.srv).login("bob", PW2).status, 200)

    def test_refusals(self):
        add_user(self.srv, "alice", "--admin")
        cases = [(("add", "ALICE"), PW, 2, "exists"), (("add", "local"), PW, 2, "reserved"),
                 (("add", "bad name"), PW, 2, "ASCII"), (("add", "carl"), "short", 2, "at least 12"),
                 (("passwd", "alice"), "short", 2, "at least 12"), (("passwd", "nobody"), PW, 1, "not found"),
                 (("disable", "nobody"), None, 1, "not found"), (("add", "carl", "--role", "owner"), PW, 2, "")]
        for args, password, code, text in cases:
            with self.subTest(args=args):
                r = user_cli(self.srv, *args, password=password)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertIn(text, r.stderr)
        r = subprocess.run([PYTHON, str(ROOT / "server.py"), "user", "add", "dana", "--local"], env=self.srv.env(),
                           cwd=self.srv.dir, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("--password-stdin", r.stderr)
        r = subprocess.run([PYTHON, str(ROOT / "server.py"), "user", "list"], env=self.srv.env(), cwd=self.srv.dir,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, "--local is required")
        self.assertEqual([ln.split()[0] for ln in user_cli(self.srv, "list").stdout.splitlines()], ["alice"])

    def test_password_stdin_takes_the_first_line_as_it_is(self):
        """--password-stdin: the first line without its line ending (LF or CRLF), spaces kept; never echoed."""
        def run(name, data):
            return subprocess.run([PYTHON, str(ROOT / "server.py"), "user", "add", name, "--local",
                                   "--password-stdin"], input=data, env=self.srv.env(), cwd=self.srv.dir,
                                  capture_output=True, timeout=120)
        spaced = "  spaces around, kept  "
        for name, data, password in (("crlf", (PW + "\r\nsecond line ignored\n").encode(), PW),
                                     ("noeol", PW.encode(), PW), ("spaced", (spaced + "\n").encode(), spaced),
                                     ("unicode", "pässwörd with ünicode\n".encode(), "pässwörd with ünicode")):
            with self.subTest(name=name):
                r = run(name, data)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn(password.encode(), r.stdout + r.stderr)
                self.assertEqual(Client(self.srv).login(name, password).status, 200)
        self.assertEqual(Client(self.srv).login("spaced", spaced.strip()).status, 401)
        self.assertEqual(Client(self.srv).login("crlf", "second line ignored").status, 401)
        for name, data in (("empty", b""), ("blank", b"\n"), ("short", b"too short\nlong enough second line\n")):
            with self.subTest(name=name):
                r = run(name, data)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn(b"at least 12", r.stderr)
        names = [ln.split()[0] for ln in user_cli(self.srv, "list").stdout.splitlines()]
        self.assertEqual(names, ["crlf", "noeol", "spaced", "unicode"])

    def test_through_the_lesto_command(self):
        """bin/lesto and `python -m lesto`, also after the global --as NAME (agents always pass it)."""
        n = 0
        for cmd in ([PYTHON, str(ROOT / "bin" / "lesto")], [PYTHON, "-m", "lesto"]):
            for before in ([], ["--as", "sre-engineer"], ["--as=sre-engineer"]):
                with self.subTest(cmd=cmd[-1], before=before):
                    n += 1
                    name = f"via{n}"
                    env = dict(self.srv.env(), PYTHONPATH=str(ROOT))
                    r = subprocess.run([*cmd, *before, "user", "add", name, "--local", "--password-stdin"],
                                       input=PW + "\n", env=env, cwd=self.srv.dir, capture_output=True, text=True,
                                       timeout=120)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(Client(self.srv).login(name).status, 200)
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "token", "create", "--help"], env=self.srv.env(),
                           capture_output=True, text=True, timeout=60)
        self.assertIn("--user USERNAME", r.stdout)

    def test_token_create_user_over_the_api(self):
        add_user(self.srv, "alice", "--admin")
        add_user(self.srv, "vera", "--role", "viewer")
        r = subprocess.run([PYTHON, str(ROOT / "server.py"), "token", "create", "boot", "--scope", "admin", "--local"],
                           env=self.srv.env(), cwd=self.srv.dir, capture_output=True, text=True, timeout=60)
        env = dict(self.srv.env(), LESTO_URL=f"http://127.0.0.1:{self.srv.port}", LESTO_TOKEN=r.stdout.strip())
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "token", "create", "veras", "--scope", "write",
                            "--user", "vera"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        me = Client(self.srv).call("GET", V1 + "/me", token=r.stdout.strip()).body
        self.assertEqual((me["principal"], me["scope"]), ("vera", "read"))


# ---------------------------------------------------------------- real parameters: fallback and upgrade

class HashUpgrade(unittest.TestCase):
    def test_pbkdf2_server_then_upgrade_to_scrypt_at_login(self):
        """A server on a Python without scrypt (the seam stands in for LibreSSL) stores PBKDF2; the same database
        under a Python with scrypt upgrades the hash at the next successful login, and only then."""
        from lesto import accounts
        srv = Server(extra_env={**FAST, "LESTO_TEST_NO_SCRYPT": "1"})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        self.assertTrue(stored_hash(srv, "alice").startswith("pbkdf2-sha256$1000$"), stored_hash(srv, "alice")[:24])
        self.assertEqual(Client(srv).login("alice").status, 200)
        self.assertTrue(stored_hash(srv, "alice").startswith("pbkdf2-sha256$1000$"), "nothing to upgrade to here")
        srv.stop()
        srv.extra_env = {}   # the real parameters, and scrypt where this Python has it
        srv.start()
        before = stored_hash(srv, "alice")
        self.assertEqual(Client(srv).login("alice", "not the password").status, 401)
        self.assertEqual(stored_hash(srv, "alice"), before, "a failed login upgrades nothing")
        self.assertEqual(Client(srv).login("alice").status, 200)
        after = stored_hash(srv, "alice")
        want = "scrypt$131072$8$1$" if accounts.HAVE_SCRYPT else "pbkdf2-sha256$600000$"
        self.assertTrue(after.startswith(want), after[:30])
        changed = srv.sql("SELECT COUNT(*) FROM users WHERE password_changed_at = created_at")[0][0]
        self.assertEqual(changed, 1, "an upgrade is not a password change")
        self.assertEqual(Client(srv).login("alice").status, 200, "and the password still works")
        self.assertEqual(stored_hash(srv, "alice"), after)


# ---------------------------------------------------------------- nothing secret leaves

class NoSecretsAnywhere(unittest.TestCase):
    def test_no_password_hash_or_session_in_responses_export_events_mirror_or_log(self):
        srv = Server(extra_env=FAST, mirror=True)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        admin = logged_in(srv, "alice")
        sid = admin.cookie.split("=", 1)[1]
        admin.call("POST", V1 + "/projects", {"key": "NS", "name": "x"})
        admin.call("POST", V1 + "/users", {"username": "bob", "password": PW2, "role": "member"})
        admin.call("PATCH", V1 + "/users/bob", {"password": PW + " reset"})
        Client(srv).login("bob", "a wrong password, logged?")
        Client(srv).login("alice", "x" * 2000)
        admin.call("POST", V1 + "/me/password", {"current_password": "nope nope nope", "new_password": PW2})
        admin.call("POST", V1 + "/users", {"username": "bad name", "password": "secret-in-a-400", "role": "member"})
        bodies = [admin.call("GET", path).body for path in
                  (V1 + "/users", V1 + "/me", V1 + "/export", "/api/export", V1 + "/events?limit=200", V1 + "/tokens",
                   V1 + "/health", "/api/activity")]
        for b in bodies:
            self.assertIsInstance(b, (dict, list))
        admin.call("POST", V1 + "/backups", {})
        hashes = [r[0] for r in srv.sql("SELECT password_hash FROM users")]
        session_hashes = [r[0] for r in srv.sql("SELECT token_hash FROM sessions")]
        self.assertEqual((len(hashes), len(session_hashes) >= 1), (2, True))
        srv.stop()   # the shutdown snapshot and its mirror copy
        secrets_ = [PW, PW2, PW + " reset", "a wrong password, logged?", "nope nope nope", "secret-in-a-400", sid,
                    *hashes, *session_hashes] + [h.split("$")[-1] for h in hashes]
        texts = {"responses": json.dumps(bodies), "server.log": srv.log()}
        for f in list(srv.dir.rglob("*.json")) + list(srv.dir.rglob("*.log")):
            texts[str(f.relative_to(srv.dir))] = f.read_text(errors="replace")
        self.assertTrue(any(name.endswith("latest.json") for name in texts), sorted(texts))
        for name, text in texts.items():
            for secret in secrets_:
                with self.subTest(where=name, secret=secret[:8]):
                    self.assertNotIn(secret, text)
        for name, text in texts.items():
            if name.endswith(".json") and ("export" in name or "latest" in name):
                with self.subTest(export=name):
                    self.assertNotIn("password", text)
                    self.assertNotIn('"sessions"', text)
                    self.assertNotIn('"users"', text)
        self.assertIn("login failed for user 'bob'", texts["server.log"])


# ---------------------------------------------------------------- sessions end wherever the epoch rotates

@sqlite_only("auto-restore and `lesto restore` put back a SQLite snapshot file")
class SessionsDoNotSurviveARestore(unittest.TestCase):
    def setUp(self):
        self.srv = Server(dialect="sqlite", extra_env=FAST)
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        add_user(self.srv, "alice", "--admin")
        add_user(self.srv, "bob")
        self.alice, self.bob = logged_in(self.srv, "alice"), logged_in(self.srv, "bob")
        snap = self.alice.call("POST", V1 + "/backups", {})
        assert snap.status == 201, snap.body
        # a copy: the shutdown snapshot of the same second would take the same file name
        self.snapshot = self.srv.dir / "kept-snapshot.db"
        shutil.copy2(self.srv.backups / snap.body["file"], self.snapshot)
        self.epoch = self.srv.sql("SELECT value FROM meta WHERE key = 'epoch'")[0][0]

    def check_everyone_signs_in_again(self):
        self.assertNotEqual(self.srv.sql("SELECT value FROM meta WHERE key = 'epoch'")[0][0], self.epoch)
        self.assertEqual(session_count(self.srv), 0)
        self.assertEqual(self.alice.call("GET", V1 + "/me").status, 401, "the snapshot's session is not accepted")
        self.assertEqual(self.bob.call("GET", V1 + "/me").status, 401)
        self.assertEqual(Client(self.srv).call("GET", V1 + "/projects").status, 401, "still accounts mode")
        self.assertIn("2 login session(s) ended", self.srv.log())
        self.assertEqual(logged_in(self.srv, "alice").call("GET", V1 + "/me").status, 200, "users came back")

    def test_startup_auto_restore(self):
        self.srv.stop()
        for suffix in ("-wal", "-shm"):
            (self.srv.dir / f"lesto.db{suffix}").unlink(missing_ok=True)
        self.srv.db.write_bytes(b"not a database" * 100)
        self.srv.start()
        self.check_everyone_signs_in_again()

    def test_lesto_restore(self):
        # after the snapshot: bob logs out and is disabled. The snapshot must not bring his session back.
        self.assertEqual(self.bob.call("DELETE", V1 + "/session").status, 204)
        self.srv.stop()
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "restore", str(self.snapshot)],
                           env=self.srv.env(), cwd=self.srv.dir, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(session_count(self.srv), 2, "the snapshot file holds them until the server starts")
        self.srv.start()
        self.check_everyone_signs_in_again()


if __name__ == "__main__":
    unittest.main()
