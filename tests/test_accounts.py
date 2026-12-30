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
import hmac
import http.client
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

from harness import PYTHON, ROOT, Server, sqlite_only

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

V1 = "/api/v1"
FAST = {"LESTO_TEST_SEAMS": "1", "LESTO_TEST_FAST_HASH": "1"}
PW = "correct horse battery staple"
PW2 = "another fine long password"
Resp = namedtuple("Resp", "status headers body")


class Client:
    """A browser-like client: keeps the session cookie and the device cookie (TKT-294) and, like a browser,
    sends Origin on writes. `headers["set-cookie"]` of an answer is its first one: the session cookie."""

    def __init__(self, srv, origin=True):
        self.srv, self.origin, self.cookie, self.device = srv, origin, None, None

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
            cookie = "; ".join(c for c in (self.cookie, self.device) if c) if cookie is None else cookie
            if cookie:
                conn.putheader("Cookie", cookie)
            if (self.origin if origin is None else origin) and method != "GET":
                conn.putheader("Origin", f"http://127.0.0.1:{self.srv.port}")
            for name, value in headers:
                conn.putheader(name, value)
            conn.endheaders(data)
            r = conn.getresponse()
            raw = r.read()
            hdrs, set_cookies = {}, []
            for k, v in r.getheaders():
                hdrs.setdefault(k.lower(), v)
                if k.lower() == "set-cookie":
                    set_cookies.append(v)
        finally:
            conn.close()
        hdrs["set-cookie*"] = set_cookies  # all of them, for the tests that look at the device cookie
        if not set_cookies:
            del hdrs["set-cookie*"]
        for set_cookie in set_cookies:
            pair = set_cookie.split(";", 1)[0]
            if pair.split("=", 1)[0].endswith("lesto_dev"):
                self.device = pair
            else:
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


def expires_in(days=30):
    """An `expires_at` that far ahead. A member or viewer must set one on a token of their own (TKT-318)."""
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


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
            self.a.configure(concurrency=2, wait=self.a.SLOT_WAIT)


class Throttle(unittest.TestCase):
    """TKT-294: the pair, the address and the username's slow lane, on a fake clock."""

    def setUp(self):
        from lesto import accounts
        self.a, self.now = accounts, [1000.0]
        self.t = accounts.LoginThrottle(clock=lambda: self.now[0])

    def fail(self, name, address, times=1, step=0.0, t=None):
        out = []
        for _ in range(times):
            out += (t or self.t).failed(name, address)
            self.now[0] += step
        return out

    def test_the_name_is_counted_as_submitted(self):
        self.assertEqual(self.a.throttle_name("Alice"), "alice")
        self.assertEqual(self.a.throttle_name("No Such User!"), "no such user!", "existing or not")
        self.assertEqual(len(self.a.throttle_name("x" * 5000)), 64, "a long one is cut, so memory is bounded")
        self.assertIsNone(self.a.throttle_name(""))
        self.assertIsNone(self.a.throttle_name(None))

    def test_a_pair_is_blocked_after_five_and_only_that_pair(self):
        self.fail("alice", "10.0.0.1", 4)
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 0)
        self.fail("alice", "10.0.0.1")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 30)
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1", exempt=True), 30, "a device cookie doesn't lift it")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.2"), 0, "the same name from another address is free")
        self.assertEqual(self.t.retry_after("bob", "10.0.0.1"), 0, "another name from that address too")
        self.now[0] += 29.5
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 1, "whole seconds, rounded up")
        self.now[0] += 0.5
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 0)
        self.fail("alice", "10.0.0.1")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 60, "doubles with each further failure")
        self.fail("alice", "10.0.0.1", 12, step=1)
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 899, "capped at 15 minutes")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.2", exempt=True), 0)

    def test_a_stranger_cannot_lock_a_name_out(self):
        """The old global username key: 5 failures anywhere blocked the name everywhere for up to 15 minutes."""
        for n in range(50):
            self.fail("admin", f"198.51.100.{n}", 4, step=5)  # 200 failures over 1000 s, from 50 addresses
        self.assertLessEqual(self.t.retry_after("admin", "10.0.0.1"), 10, "a new device: the slow lane, never more")
        self.assertEqual(self.t.retry_after("admin", "10.0.0.1", exempt=True), 0, "a known device: nothing")
        self.now[0] += 5.01  # the last guess was 5 s before the loop ended
        self.assertEqual(self.t.retry_after("admin", "10.0.0.1"), 0, "10 s after the last guess, nobody waits")

    def test_success_clears_the_pair_only_and_time_forgets(self):
        self.fail("alice", "10.0.0.1", 4)
        self.fail("alice", "10.0.0.2", 4)
        self.t.succeeded("alice", "10.0.0.1")
        self.fail("alice", "10.0.0.1")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 0, "the count started again")
        self.fail("alice", "10.0.0.2")
        self.assertGreater(self.t.retry_after("alice", "10.0.0.2"), 0, "someone else's count for that name stays")
        self.now[0] += 61
        self.fail("alice", "10.0.0.1", 3)
        self.now[0] += 901
        self.fail("alice", "10.0.0.1")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 0, "failures older than the window are forgotten")

    def test_an_address_is_blocked_after_twenty_unknown_names_included(self):
        for n in range(19):
            self.fail(f"no-such-user-{n}", "10.0.0.1")
        self.assertEqual(self.t.retry_after("fresh", "10.0.0.1"), 0)
        self.fail("no-such-user-19", "10.0.0.1")
        self.assertEqual(self.t.retry_after("fresh", "10.0.0.1"), 30)
        self.assertEqual(self.t.retry_after("fresh", "10.0.0.1", exempt=True), 0,
                         "TKT-325: a device cookie for that name, an allowed address")
        self.assertEqual(self.t.retry_after("fresh", "10.0.0.2"), 0)
        self.t.succeeded("fresh", "10.0.0.1")
        self.assertEqual(self.t.retry_after("fresh", "10.0.0.1"), 30, "a success doesn't clear the address")

    def test_an_exempt_caller_passes_a_blocked_address(self):
        """TKT-325: twenty failures from an address everyone in the office shares blocked every login from it,
        also from browsers that had signed in before."""
        for n in range(21):
            self.fail(f"guest{n}", "198.51.100.10")
        self.assertEqual(self.t.retry_after("alice", "198.51.100.10"), 60, "a new device behind it waits")
        self.assertEqual(self.t.retry_after("alice", "198.51.100.10", exempt=True), 0, "alice's known browser")
        self.assertEqual(self.t.retry_after("bob", "198.51.100.10"), 60, "exempt is per request, not per address")
        self.assertEqual(self.t.retry_after("alice", "203.0.113.99"), 0)

    def test_exempt_failures_are_not_charged_to_the_address(self):
        got = []
        for n in range(30):  # e.g. six people in one office who each mistype five times in their own browsers
            got += self.t.failed(f"user{n // 5}", "198.51.100.10", exempt=True)
        self.assertEqual(self.t.retry_after("someone-else", "198.51.100.10"), 0, "the address is not blocked")
        self.assertNotIn(("addr", "198.51.100.10"), self.t._entries, "nor counted")
        self.assertEqual([b.kind for b in got], ["pair"] * 6, "no address burst; the pairs are reported as ever")
        for n in range(19):
            self.fail(f"guest{n}", "198.51.100.10")
        self.assertEqual(self.t.retry_after("someone-else", "198.51.100.10"), 0, "nineteen counted, not forty-nine")
        self.assertEqual([b.kind for b in self.fail("guest19", "198.51.100.10")], ["address"])
        self.assertEqual(self.t.retry_after("someone-else", "198.51.100.10"), 30)

    def test_the_pair_holds_for_an_exempt_caller(self):
        for n in range(21):
            self.fail(f"guest{n}", "198.51.100.10")
        self.assertEqual(self.t.retry_after("alice", "198.51.100.10", exempt=True), 0)
        for n in range(4):
            self.assertEqual(self.t.failed("alice", "198.51.100.10", exempt=True), [])
        self.assertEqual(self.t.retry_after("alice", "198.51.100.10", exempt=True), 0)
        self.assertEqual(self.t.failed("alice", "198.51.100.10", exempt=True),
                         [self.a.Burst("pair", "alice", "198.51.100.10", 5)])
        self.assertEqual(self.t.retry_after("alice", "198.51.100.10", exempt=True), 30,
                         "a stolen cookie buys five guesses per address, then the doubling wait")
        self.assertEqual(self.t.failed("alice", "198.51.100.10", exempt=True), [])
        self.assertEqual(self.t.retry_after("alice", "198.51.100.10", exempt=True), 60)

    def test_an_exempt_failure_still_counts_in_the_slow_lane(self):
        got = []
        for n in range(11):
            got += self.t.failed("alice", f"198.51.100.{n}", exempt=True)
        self.assertEqual([(b.kind, b.count) for b in got], [("username", 11)])
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 10, "it is still a guess at the name")
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50", exempt=True), 0)

    def test_password_stuffing_from_one_address_is_blocked_as_before(self):
        """Many names, no device cookie for any of them: nothing is exempt, so the address key works as it did."""
        checked = 0
        for n in range(500):
            if not self.t.retry_after(f"name{n}", "198.51.100.10"):
                self.fail(f"name{n}", "198.51.100.10")
                checked += 1
            self.now[0] += 1
        self.assertEqual(checked, 24, "20 at once, then one each time the doubling wait ends (30, 60, 120, 240 s)")
        self.assertGreater(self.t.retry_after("name-next", "198.51.100.10"), 400)

    def test_the_slow_lane_engages_above_ten_a_minute_and_releases(self):
        for n in range(10):
            self.fail("alice", f"10.0.1.{n}", step=1)
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 0, "ten in a minute are let through")
        self.fail("alice", "10.0.1.10")  # the eleventh, 10 s after the first
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 10, "at most 10 s at a time")
        self.assertEqual(self.t.retry_after("ALICE".lower(), "10.0.9.9"), 10, "from any address")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1", exempt=True), 0, "a device cookie, an allowed address")
        self.assertEqual(self.t.retry_after("bob", "10.0.0.1"), 0, "one name's lane is not another's")
        self.now[0] += 5
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 5, "counted from the newest failure")
        self.now[0] += 5.1
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 0, "released 10 s after it, not a minute")
        self.fail("alice", "10.0.2.1")
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 10, "one more guess closes it for 10 s again")
        self.now[0] += 61
        self.assertEqual(self.t.retry_after("alice", "10.0.0.1"), 0)
        self.assertNotIn(("name", "alice"), self.t._entries, "and the lane is forgotten")

    def test_the_slow_lane_waits_ten_seconds_from_the_newest_failure(self):
        """TKT-324: the wait was measured from the OLDEST of the last 11 failures, so a new device was refused for
        about a minute while Retry-After said 10."""
        start = self.now[0]
        self.fail("alice", "198.51.100.1", 11)  # all at once
        for after, wait in ((1, 9), (9.5, 1), (10.01, 0), (40, 0), (59, 0)):
            self.now[0] = start + after
            self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), wait, f"{after} s after the eleventh")
        self.now[0] = start + 10.5
        self.fail("alice", "198.51.100.2")  # a twelfth re-arms it
        self.now[0] = start + 11
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 10, "ceil(9.5): 10 s from the twelfth")
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50", exempt=True), 0, "an exempt caller never waits")
        self.now[0] = start + 20.51
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 0)

    def test_the_slow_lane_wait_follows_failures_that_are_spread_out(self):
        for n in range(11):
            self.now[0] += 5
            self.fail("alice", f"198.51.100.{n}")  # the eleventh 50 s after the first
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 10)
        self.now[0] += 4
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 6, "from the last one, not the first")
        self.now[0] += 6.01
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 0)

    def test_retry_after_is_the_truth(self):
        """Whatever the slow lane answers, waiting that long is enough if no further guess comes."""
        import random
        rnd = random.Random(324)
        for _ in range(200):
            t = self.a.LoginThrottle(clock=lambda: self.now[0])
            for n in range(rnd.randrange(8, 16)):
                self.now[0] += rnd.choice((0, 0.3, 2, 7))
                if not t.retry_after("alice", f"198.51.100.{n}"):
                    t.failed("alice", f"198.51.100.{n}")
            self.now[0] += rnd.random() * 12
            wait = t.retry_after("alice", "192.0.2.50")
            self.assertLessEqual(wait, 10)
            if wait > 1:
                self.now[0] += wait - 1
                self.assertGreater(t.retry_after("alice", "192.0.2.50"), 0, "and not a second sooner")
                self.now[0] += 1
            else:
                self.now[0] += wait
            self.assertEqual(t.retry_after("alice", "192.0.2.50"), 0)
            self.now[0] += 100

    def guesser(self, seconds, step=0.25, name="alice"):
        """Someone with any number of addresses who guesses at `name` the moment the throttle lets them, for
        `seconds`. Returns when each guess got a password check, and what share of a new device's tries (one
        every `step`, between the guesser's) was refused once the lane was on."""
        checked, tries, refused, start = [], 0, 0, self.now[0]
        while self.now[0] - start < seconds:
            while not self.t.retry_after(name, f"198.51.{len(checked) % 250}.{len(checked) // 250}"):
                self.t.failed(name, f"198.51.{len(checked) % 250}.{len(checked) // 250}")
                checked.append(self.now[0])
            self.now[0] += step / 2
            wait = self.t.retry_after(name, "192.0.2.50")
            self.assertLessEqual(wait, 10, "never more than 10 s")
            tries, refused = tries + 1, refused + (wait > 0)
            self.now[0] += step / 2
        return checked, refused / tries

    def test_guess_ceiling_and_recovery_under_a_sustained_flood(self):
        """TKT-324, the residual the owner accepted (2026-12-29), measured: during a sustained flood one name takes
        at most 16 guesses in any minute (11 at once, then one every 10 s; 11 a minute if kept up) and a new device
        is refused almost every time; 10 s after the last guess it signs in."""
        checked, refused = self.guesser(1800)
        in_a_minute = max(sum(1 for t in checked[i:] if t < first + 60) for i, first in enumerate(checked))
        self.assertEqual(in_a_minute, 16, "the ceiling: 11 that turn the lane on, then 5 more")
        self.assertEqual(sum(1 for t in checked if t < checked[0] + 60), 16, "reached in the first minute")
        self.assertLessEqual(len(checked), 16 + 29 * 11, "kept up, it is 11 a minute: 6 spaced 10 s, 5 as old ones age out")
        self.assertGreater(len(checked), 29 * 10)
        self.assertGreater(refused, 0.95, "a new device is refused almost every time while it lasts: it gets in only "
                                          "in the quarter second the guesser takes to notice an old failure aged out")
        last = checked[-1]
        self.now[0] = last + 0.01
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 10, "right after the last guess")
        self.now[0] = last + 10.01
        self.assertEqual(self.t.retry_after("alice", "192.0.2.50"), 0, "10 s after the flood stops, nobody waits")

    def test_no_schedule_of_guesses_beats_the_ceiling(self):
        """Random guessers, patient or greedy: never more than 16 password checks for one name in any minute."""
        import random
        rnd = random.Random(16)
        for _ in range(60):
            t, checked = self.a.LoginThrottle(clock=lambda: self.now[0]), []
            pause = rnd.choice((0.0, 0.1, 1.0, 3.0, 9.99, 10.0, 12.0))
            for n in range(400):
                self.now[0] += rnd.choice((0.0, pause, rnd.random() * pause, rnd.random() * 70 if n % 37 == 0 else 0.0))
                if not t.retry_after("alice", f"198.51.{n % 250}.1"):
                    t.failed("alice", f"198.51.{n % 250}.1")
                    checked.append(self.now[0])
            most = max(sum(1 for at in checked[i:] if at < first + 60) for i, first in enumerate(checked))
            self.assertLessEqual(most, 16, pause)
            self.now[0] += 1000

    def test_the_slow_lane_never_grows_into_a_lock(self):
        """A flood for an hour: a caller without a cookie never waits more than 10 s, and about 11 guesses a
        minute get a password check (never more than 16 in one)."""
        checked = 0
        for tick in range(3600):
            if not self.t.retry_after("alice", f"10.{tick % 200}.0.1"):
                self.fail("alice", f"10.{tick % 200}.0.1")
                checked += 1
            self.assertLessEqual(self.t.retry_after("alice", "192.0.2.1"), 10)
            self.now[0] += 1
        self.assertLessEqual(checked, 16 + 59 * 11, "about eleven a minute, however many addresses")
        self.assertGreater(checked, 500)

    def test_bursts_are_reported_once_per_key_and_capped(self):
        Burst = self.a.Burst
        self.assertEqual(self.fail("alice", "10.0.0.1", 4), [])
        self.assertEqual(self.fail("alice", "10.0.0.1"), [Burst("pair", "alice", "10.0.0.1", 5)])
        self.assertEqual(self.fail("alice", "10.0.0.1", 5), [], "once per key")
        got = []
        for n in range(11):
            got += self.fail("bob", f"10.0.1.{n}")
        self.assertEqual(got, [Burst("username", "bob", "10.0.1.10", 11)])
        self.assertEqual(self.fail("bob", "10.0.1.11", 3), [], "the lane stays engaged: no second signal")
        self.now[0] += 61
        self.assertEqual([b.kind for b in self.fail("bob", "10.0.3.1", 11)], ["pair"],
                         "engaged again inside 15 minutes: still the one signal for the name")
        self.now[0] += 901
        again = []
        for n in range(11):
            again += self.fail("bob", f"10.0.1.{n}")
        self.assertEqual([b.kind for b in again], ["username"], "a new window, a new signal")
        t = self.a.LoginThrottle(clock=lambda: self.now[0])
        got = self.fail("x", "10.0.0.9", 20, t=t)
        self.assertEqual([(b.kind, b.name, b.count) for b in got], [("pair", "x", 5), ("username", "x", 11),
                                                                    ("address", None, 20)])
        t = self.a.LoginThrottle(clock=lambda: self.now[0])
        total = sum(len(self.fail(f"u{n}", f"10.1.{n // 250}.{n % 250}", 5, t=t)) for n in range(100))
        self.assertEqual(total, 20, "at most 20 an hour in all, so a flood can't flood the log or the events")
        self.now[0] += 3601
        self.assertEqual(len(self.fail("late", "10.9.9.9", 5, t=t)), 1)

    def test_memory_is_bounded(self):
        t = self.a.LoginThrottle(clock=lambda: self.now[0], max_entries=100)
        for n in range(1000):
            self.now[0] += 0.01
            t.failed(f"u{n}", f"10.0.{n % 7}.1")
        self.assertLessEqual(len(t._entries), 102)

    def test_memory_is_bounded_under_100k_random_usernames(self):
        import random
        rnd = random.Random(294)
        for n in range(100_000):
            self.now[0] += 0.001
            self.t.failed(f"{rnd.getrandbits(64):x}", f"10.{rnd.randrange(256)}.{rnd.randrange(256)}.{n % 250}")
            if n % 10_000 == 0:
                self.assertLessEqual(len(self.t._entries), self.t.max_entries + 2)
        self.assertLessEqual(len(self.t._entries), self.t.max_entries + 2)
        self.assertLessEqual(len(self.t._signalled), self.t.BURSTS_PER_HOUR)
        self.assertLessEqual(len(self.t._signals), self.t.BURSTS_PER_HOUR)

    def test_a_blocked_key_outlives_the_eviction_of_newer_ones(self):
        t = self.a.LoginThrottle(clock=lambda: self.now[0], max_entries=100)
        self.fail("alice", "10.0.0.1", 5, t=t)
        for n in range(500):
            self.now[0] += 0.01
            t.failed(f"u{n}", f"10.7.{n // 250}.{n % 250}")
        self.assertGreater(t.retry_after("alice", "10.0.0.1"), 0, "a flood of other names doesn't unblock it")

    def test_allowed_networks(self):
        nets, bad = self.a.parse_networks("")
        self.assertEqual((nets, bad), ([], []), "LESTO_LOGIN_ALLOW: nobody by default")
        nets, bad = self.a.parse_networks("203.0.113.7, 10.8.0.0/16, office, 2001:db8::/32")
        self.assertEqual((len(nets), bad), (3, ["office"]))
        for address, allowed in (("203.0.113.7", True), ("203.0.113.8", False), ("10.8.200.1", True),
                                 ("10.9.0.1", False), ("2001:db8::5", True), ("::ffff:10.8.0.1", True),
                                 ("", False), ("garbage", False)):
            self.assertEqual(self.a.address_in(address, nets), allowed, address)
        self.assertFalse(self.a.address_in("203.0.113.7", []))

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


class DeviceCookie(unittest.TestCase):
    """TKT-294: the mark of a browser a user has signed in from. Its only effect is the slow-lane exemption."""

    def setUp(self):
        from lesto import accounts
        self.a = accounts
        self.dir = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.key = accounts.DeviceKey(self.dir / "device.key")

    def headers(self, *cookies):
        m = Message()
        for c in cookies:
            m["Cookie"] = c
        return m

    def test_the_key_file(self):
        self.assertIsNone(self.key.read(), "no key before the first login, and reading makes none")
        self.assertFalse(self.key.path.exists())
        key = self.key.ensure()
        self.assertEqual(len(key), 32)
        self.assertEqual(self.key.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.key.ensure(), key, "made once")
        self.assertEqual(self.a.DeviceKey(self.key.path).read(), key)
        self.key.path.unlink()
        self.assertIsNone(self.key.read())
        self.assertNotEqual(self.key.ensure(), key, "deleted: the next login makes a new one")

    def test_a_file_that_is_not_a_key_is_never_used_or_overwritten(self):
        for junk in (b"", b"short", b"x" * 33):
            self.key.path.write_bytes(junk)
            self.assertIsNone(self.key.read())
            self.assertIsNone(self.key.ensure())
            self.assertIn("not a 32-byte key", self.key.problem)
            self.assertEqual(self.key.path.read_bytes(), junk)
        missing = self.a.DeviceKey(self.dir / "no such folder" / "device.key")
        self.assertIsNone(missing.ensure())
        self.assertIn("can't be made", missing.problem)

    def leftovers(self):
        return sorted(f.name for f in self.dir.iterdir() if f.name != "device.key")

    def test_a_failure_while_the_key_is_made_never_leaves_a_short_file(self):
        """The architect's review of TKT-294: a crash or a power cut between creating device.key and writing it
        left a 0-byte file, and then no login got a device cookie until someone deleted it. The file now appears
        whole or not at all."""
        from unittest import mock
        boom = OSError(28, "No space left on device")
        for step in ("write", "fsync", "link"):
            with self.subTest(step), mock.patch.object(self.a.os, step, side_effect=boom):
                self.assertIsNone(self.key.ensure())
                self.assertIn("can't be written (No space left on device)", self.key.problem)
                self.assertFalse(self.key.path.exists(), "no device.key, rather than a short one")
                self.assertEqual(self.leftovers(), [], "and no temporary file")
        with mock.patch.object(self.a.os, "write", return_value=5):
            self.assertIsNone(self.key.ensure(), "a short write")
            self.assertFalse(self.key.path.exists())
        for step in ("write", "fsync", "link"):  # the process dies at that step: nothing after it runs
            with self.subTest(died_at=step), mock.patch.object(self.a.os, step, side_effect=KeyboardInterrupt), \
                    mock.patch.object(self.a.os, "unlink", side_effect=boom):
                with self.assertRaises(KeyboardInterrupt):
                    self.key.ensure()
                self.assertFalse(self.key.path.exists(), "the name is linked only to a complete, synced file")
        self.assertEqual(len(self.leftovers()), 3, "a crash can leave its temporary file")
        key = self.key.ensure()
        self.assertEqual((len(key), self.key.path.stat().st_size, self.key.path.stat().st_mode & 0o777),
                         (32, 32, 0o600), "which never matters: the next login makes the key")
        self.assertIsNone(self.key.problem)
        self.assertEqual(self.key.path.stat().st_nlink, 1, "its own temporary file is gone")

    def test_the_directory_is_synced_and_a_failure_of_that_is_not_fatal(self):
        from unittest import mock
        real, synced = os.fsync, []

        def fsync(fd):
            synced.append(os.fstat(fd).st_mode)
            if stat.S_ISDIR(synced[-1]):
                raise OSError(22, "Invalid argument")  # some filesystems refuse to sync a directory
            real(fd)
        with mock.patch.object(self.a.os, "fsync", side_effect=fsync):
            key = self.key.ensure()
        self.assertEqual([stat.S_ISDIR(m) for m in synced], [False, True], "the file, then its directory")
        self.assertEqual(self.key.read(), key)

    def test_one_key_for_logins_that_start_together(self):
        seen, done = set(), threading.Event()

        def watch():  # whenever the name exists, it is a whole key
            while not done.is_set():
                try:
                    seen.add(self.key.path.stat().st_size)
                except FileNotFoundError:
                    pass
        watcher = threading.Thread(target=watch)
        watcher.start()
        self.addCleanup(watcher.join, 30)
        self.addCleanup(done.set)
        keys, start = [], threading.Barrier(8)

        def go():
            start.wait()
            keys.append(self.a.DeviceKey(self.key.path).ensure())
        threads = [threading.Thread(target=go) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        done.set()
        self.assertEqual(len(keys), 8)
        self.assertEqual(set(keys), {self.key.read()})
        self.assertLessEqual(seen, {32}, "device.key was never seen empty or short")
        self.assertEqual(self.leftovers(), [], "the losers' temporary files are gone")

    def test_flags_and_value(self):
        key = self.key.ensure()
        plain = self.a.set_device_cookie(key, "Alice", False, at=1_800_000_000)
        mac = hmac.new(key, b"v1.alice.1800000000", hashlib.sha256).hexdigest()
        self.assertEqual(plain, f"lesto_dev=v1.alice.1800000000.{mac}; Path=/; Max-Age=34560000; HttpOnly; "
                                "SameSite=Lax")
        secure = self.a.set_device_cookie(key, "alice", True, at=1_800_000_000)
        self.assertTrue(secure.startswith("__Host-lesto_dev=v1.alice.1800000000."))
        self.assertTrue(secure.endswith("; HttpOnly; SameSite=Lax; Secure"))
        self.assertNotIn(key.hex(), plain)

    def test_known_only_with_this_servers_mac_for_this_name(self):
        key, at = self.key.ensure(), 1_800_000_000
        value = self.a.device_value(key, "alice", at)
        known = lambda v, name="alice", k=key, now=at + 60: self.a.device_known([v], k, name, at=now)  # noqa: E731
        self.assertTrue(known(value))
        self.assertTrue(known(self.a.device_value(key, "a.b-c_d.9", at), "a.b-c_d.9"), "dots in a username")
        self.assertFalse(known(value, "bob"), "another username's cookie")
        self.assertFalse(known(value.replace("v1.alice.", "v1.bob."), "bob"), "renamed: the MAC covers the name")
        self.assertFalse(known(value.replace(str(at), str(at + 1))), "a changed issue time")
        self.assertFalse(known(value[:-1] + ("0" if value[-1] != "0" else "1")), "a forged MAC")
        self.assertFalse(known(self.a.device_value(b"k" * 32, "alice", at)), "signed with another key")
        self.assertFalse(known(value.upper()))
        self.assertFalse(known("v2" + value[2:]))
        for junk in ("", "v1.alice", "v1.alice.x." + "0" * 64, "v1.alice.1." + "0" * 63, "v1..1." + "0" * 64,
                     "v1.alice.1800000000." + "g" * 64, "a" * 5000):
            self.assertFalse(known(junk), junk[:30])
        self.assertFalse(known(value, k=None), "no key file: every cookie counts as no cookie")
        self.assertFalse(known(value, k=self.a.DeviceKey(self.dir / "gone.key").read()))
        self.assertFalse(known(value, name=None))
        self.assertTrue(known(value, now=at + 400 * 86400))
        self.assertFalse(known(value, now=at + 400 * 86400 + 1), "older than 400 days")
        self.assertFalse(known(value, now=at - 301), "issued in the future")
        self.assertTrue(self.a.device_known(["junk", value], key, "alice", at=at), "any of the values")

    def test_the_mac_is_compared_in_constant_time(self):
        """TKT-325 hangs more on this cookie (the address block too), so: every well-formed value for the name is
        judged by hmac.compare_digest over the whole value, never by `==`, and its age only after that."""
        from unittest import mock
        key, at = self.key.ensure(), 1_800_000_000
        value = self.a.device_value(key, "alice", at)
        forged = value[:-1] + ("0" if value[-1] != "0" else "1")
        with mock.patch.object(self.a.hmac, "compare_digest", wraps=hmac.compare_digest) as compare:
            self.assertFalse(self.a.device_known([forged], key, "alice", at=at))
            compare.assert_called_once_with(value, forged)
            compare.reset_mock()
            self.assertFalse(self.a.device_known([value], key, "alice", at=at + 401 * 86400), "expired")
            compare.assert_called_once_with(value, value)
            compare.reset_mock()
            self.assertTrue(self.a.device_known([value], key, "alice", at=at))
            compare.assert_called_once_with(value, value)
        with mock.patch.object(self.a.hmac, "compare_digest", return_value=False):
            self.assertFalse(self.a.device_known([value], key, "alice", at=at), "nothing else can say yes")

    def test_only_the_cookie_of_this_servers_mode_is_read(self):
        h = self.headers("lesto_dev=v1.a.1.x; __Host-lesto_dev=v1.b.1.y; lesto_session=" + "s" * 43, "lesto_dev=two")
        self.assertEqual(self.a.device_cookie_values(h, False), ["v1.a.1.x", "two"])
        self.assertEqual(self.a.device_cookie_values(h, True), ["v1.b.1.y"])
        self.assertEqual(self.a.device_cookie_values(self.headers(), False), [])
        many = self.headers("; ".join(f"lesto_dev={n}" for n in range(50)))
        self.assertEqual(len(self.a.device_cookie_values(many, False)), 4, "a request can't make the server check many")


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
        self.assertEqual(set(h), {"ok", "version", "build", "exposed", "backups", "database", "warnings", "warning_codes"})
        self.assertEqual(self.c.call("POST", V1 + "/projects", {"key": "NU", "name": "x"}).status, 201)
        t = self.c.call("POST", V1 + "/projects/NU/tickets", {"title": "y"}).body
        self.assertEqual(t["created_by"], {"principal": "local", "agent": None, "display": "local", "service": False})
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
    # alice's one session does every admin write of a whole class on this server: more than the default 30 writes
    # at once of one principal (TKT-111). The limits themselves are tested in tests/test_ratelimit.py.
    env = dict(FAST, LESTO_RATE_WRITE="0")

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
        self.assertEqual(t["created_by"], {"principal": "bob", "agent": None, "display": "bob", "service": False})
        t2 = c.call("POST", V1 + "/projects/AC/tickets", {"title": "by bob's agent", "actor": "leo"}).body
        self.assertEqual(t2["created_by"], {"principal": "bob", "agent": "leo", "display": "bob via leo", "service": False})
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
                         {"ok", "version", "build", "exposed", "backups", "database", "warnings", "warning_codes"})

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

def without_id(r):
    """An error body without what differs between two requests: its id and the seconds left."""
    error = {k: v for k, v in r.body["error"].items() if k != "request_id"}
    error["message"] = re.sub(r"[0-9]+ s", "N s", error["message"])
    return error


class ThrottledServer(unittest.TestCase):
    """A server with alice (admin) and bob, and clients that come from an address of their choosing."""
    ENV = {}

    def setUp(self):
        self.srv = Server(extra_env={**FAST, **self.ENV})
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        add_user(self.srv, "alice", "--admin")
        add_user(self.srv, "bob")

    def login_from(self, address, username, password=PW, client=None):
        return (client or Client(self.srv)).call("POST", V1 + "/session", {"username": username, "password": password},
                                                 headers=[("X-Forwarded-For", address)])

    def flood(self, username):
        """Eleven wrong passwords for one name from four addresses, at most three each: no pair or address
        reaches its limit, the name's slow lane does (more than ten in a minute)."""
        for n in range(11):
            r = self.login_from(f"198.51.100.{n % 4 + 1}", username, f"guess number {n}")
            self.assertEqual(r.status, 401, (n, r.body))
        r = self.login_from("198.51.100.1", username, "guess number 11")
        self.assertEqual(error_code(r), (429, "rate_limited"), "the twelfth guess gets no password check")


class LoginThrottle(ThrottledServer):
    """TKT-294 (ADR-0017 §10 as amended): the pair, the address and the username's slow lane, over HTTP. The
    throttle is in memory, so these run the same on SQLite and PostgreSQL."""

    def test_429_per_username_and_address_and_memory_only(self):
        c = Client(self.srv)
        for n in range(5):
            self.assertEqual(c.login("alice", f"wrong password {n}").status, 401)
        r = c.login("alice", PW)
        self.assertEqual(error_code(r), (429, "rate_limited"), "even the right password waits, from that address")
        self.assertRegex(r.headers["retry-after"], r"^[0-9]+$")
        self.assertTrue(25 <= int(r.headers["retry-after"]) <= 30, r.headers["retry-after"])
        self.assertEqual(r.body["error"]["message"],
                         f"Too many sign-in attempts. Try again in {r.headers['retry-after']} s.")
        self.assertNotIn("set-cookie", r.headers)
        self.assertEqual(c.login("ALICE", PW).status, 429, "the username in any case")
        self.assertEqual(c.login("bob", PW).status, 200, "another user from the same address is not blocked")
        r = self.login_from("203.0.113.8", "alice")
        self.assertEqual(r.status, 200, "TKT-294: alice herself, from her own address, is not locked out")
        self.assertEqual(c.login("alice", PW).status, 429, "and her success there doesn't free the guesser's address")
        log = self.srv.log()
        self.assertEqual(log.count("login failed for user 'alice' from 127.0.0.1"), 5)
        self.assertEqual(log.count("login burst: 5 failed logins for user 'alice' from 127.0.0.1 within 15 min"), 1)
        self.assertEqual(log.count("login burst:"), 1)
        self.assertNotIn("wrong password", log)
        tables = {r[0] for r in self.srv.sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            if self.srv.dialect == "postgresql" else "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertFalse({t for t in tables if "attempt" in t or "throttle" in t or "device" in t},
                         "no login-attempt table, and the device key is not in the database")
        self.srv.stop()
        self.srv.start()
        self.assertEqual(c.login("alice", PW).status, 200, "the counters are memory only: a restart resets them")

    def test_per_client_address_behind_the_trusted_proxy(self):
        """The peer is loopback (a trusted proxy by default), so X-Forwarded-For names the client."""
        for n in range(20):
            self.assertEqual(self.login_from("203.0.113.7", f"guess{n}").status, 401, n)
        r = self.login_from("203.0.113.7", "bob")
        self.assertEqual(error_code(r), (429, "rate_limited"), "that address is blocked, whatever the username")
        unknown = self.login_from("203.0.113.7", "nobody-here")
        self.assertEqual(without_id(unknown), without_id(r), "a name that exists and one that doesn't: one answer")
        self.assertEqual(self.login_from("203.0.113.8", "bob").status, 200, "another address is not")
        log = self.srv.log()
        self.assertIn("login failed for an unknown user ('gu...') from 203.0.113.7", log)
        self.assertIn("login burst: 20 failed logins from 203.0.113.7 within 15 min, whatever the username", log)
        self.assertNotIn("guess19", log, "an unknown username is not logged in full")

    def test_unknown_and_known_usernames_answer_alike(self):
        answers = {}
        for name in ("alice", "no-such-user"):
            for n in range(5):
                r = self.login_from("203.0.113.20", name, f"wrong password {n}")
                self.assertEqual(error_code(r), (401, "unauthenticated"), (name, n))
            r = self.login_from("203.0.113.20", name)
            self.assertEqual(r.status, 429, name)
            answers[name] = (without_id(r), sorted(k for k in r.headers if k not in ("date", "request-id")),
                             int(r.headers["retry-after"]) >= 29)
        self.assertEqual(answers["alice"], answers["no-such-user"])
        log = self.srv.log()
        self.assertIn("login burst: 5 failed logins for an unknown user ('no...') from 203.0.113.20", log)
        self.assertNotIn("no-such-user", log)

    def test_a_flood_from_elsewhere_does_not_stop_a_known_device(self):
        """The ticket's case: a stranger guesses at `alice` from several addresses. Alice signs in at once from the
        browser she has used before; a browser that never signed in as her waits a few seconds, never minutes."""
        known = logged_in(self.srv, "alice")
        self.assertTrue(known.device.startswith("lesto_dev=v1.alice."), known.device)
        self.assertEqual(known.call("DELETE", V1 + "/session").status, 204)
        self.assertIsNotNone(known.device, "signing out keeps the device cookie")
        self.flood("alice")
        new = self.login_from("203.0.113.50", "alice")
        self.assertEqual(error_code(new), (429, "rate_limited"), "a new device: the slow lane")
        self.assertTrue(1 <= int(new.headers["retry-after"]) <= 10, new.headers["retry-after"])
        r = known.login("alice")
        self.assertEqual(r.status, 200, "the device cookie skips the slow lane")
        self.assertEqual(known.login("alice", "not her password").status, 401,
                         "and is no password: the check is made as ever")
        self.assertEqual(self.login_from("203.0.113.51", "bob").status, 200, "nobody else is slowed")
        ghost = "ghost-user"
        self.flood(ghost)
        unknown = self.login_from("203.0.113.50", ghost)
        self.assertEqual(without_id(unknown), without_id(new), "the slow lane says nothing about who exists")
        self.assertLessEqual(int(unknown.headers["retry-after"]), 10)
        log = self.srv.log()
        self.assertEqual(log.count("login burst: more than 10 failed logins for user 'alice' within 60 s"), 1)
        self.assertEqual(log.count("login burst: more than 10 failed logins for an unknown user ('gh...')"), 1)
        self.assertNotIn(ghost, log)

    def test_a_new_device_signs_in_when_retry_after_has_passed(self):
        """TKT-324 over HTTP, in real time (the server's throttle has no clock seam): eleven wrong passwords for
        alice, then her right password from a browser that never signed in as her. It is refused with a
        Retry-After of at most 10, and let in once that has passed. Before the fix the answer stayed `10` for
        about a minute."""
        self.flood("alice")
        engaged = time.monotonic()
        r = self.login_from("192.0.2.50", "alice")
        self.assertEqual(error_code(r), (429, "rate_limited"))
        wait = int(r.headers["retry-after"])
        self.assertTrue(1 <= wait <= 10, wait)
        self.assertEqual(r.body["error"]["message"], f"Too many sign-in attempts. Try again in {wait} s.")
        time.sleep(wait + 0.3)
        r = self.login_from("192.0.2.50", "alice")
        self.assertEqual(r.status, 200, f"{time.monotonic() - engaged:.1f} s after the last guess: {r.body}")
        self.assertLess(time.monotonic() - engaged, 20)

    def test_only_this_servers_cookie_for_this_name_skips_the_slow_lane(self):
        alice, bob = logged_in(self.srv, "alice"), logged_in(self.srv, "bob")
        key_file = self.srv.dir / "device.key"
        self.assertEqual((key_file.stat().st_size, key_file.stat().st_mode & 0o777), (32, 0o600))
        self.flood("alice")

        def with_device(value, name="alice"):
            return Client(self.srv).call("POST", V1 + "/session", {"username": name, "password": PW},
                                         headers=[("X-Forwarded-For", "203.0.113.60")], cookie=value).status
        real = alice.device
        self.assertEqual(with_device(real), 200)
        self.assertEqual(with_device(bob.device), 429, "bob's cookie is not alice's")
        self.assertEqual(with_device(bob.device.replace("v1.bob.", "v1.alice.")), 429, "renamed")
        self.assertEqual(with_device(real[:-1] + ("0" if real[-1] != "0" else "1")), 429, "a forged MAC")
        issued = real.split(".")[-2]
        self.assertEqual(with_device(real.replace(f".{issued}.", f".{int(issued) + 1}.")), 429, "a changed time")
        self.assertEqual(with_device("__Host-" + real), 429, "the other mode's name")
        self.assertEqual(with_device("lesto_dev=junk; " + real), 200, "any of the values the request carries")
        key_file.unlink()
        self.assertEqual(with_device(real), 429, "without the key file every device cookie counts as none")
        self.assertFalse(key_file.exists(), "checking a cookie makes no key")
        fresh = logged_in(self.srv, "bob")
        self.assertTrue(key_file.exists(), "the next login makes a new one")
        self.assertNotEqual(fresh.device, bob.device)
        self.assertNotIn(key_file.read_bytes().hex(), self.srv.log())

    OFFICE = "198.51.100.10"

    def block_the_office(self):
        """Twenty wrong logins from the office's address for names nobody has; the next try from it is refused."""
        for n in range(20):
            self.assertEqual(self.login_from(self.OFFICE, f"guest{n}", "guess-guess-guess").status, 401, n)
        r = self.login_from(self.OFFICE, "guest20", "guess-guess-guess")
        self.assertEqual(error_code(r), (429, "rate_limited"))
        return r

    def from_office(self, name, password=PW, cookie=None):
        return Client(self.srv).call("POST", V1 + "/session", {"username": name, "password": password},
                                     headers=[("X-Forwarded-For", self.OFFICE)], cookie=cookie)

    def test_a_known_device_signs_in_from_a_blocked_shared_address(self):
        """TKT-325, QA's nat.py: alice has signed in from the office before. Someone on the same address fails 21
        logins. Alice's browser still gets in; a browser that never signed in as the name it tries waits."""
        alice = Client(self.srv)
        self.assertEqual(self.login_from(self.OFFICE, "alice", client=alice).status, 200)
        refused = self.block_the_office()
        r = self.login_from(self.OFFICE, "alice", client=alice)
        self.assertEqual(r.status, 200, f"her password and her device cookie, from the blocked address: {r.body}")
        bob = self.from_office("bob")
        self.assertEqual(error_code(bob), (429, "rate_limited"), "a new device behind the blocked address waits")
        self.assertTrue(28 <= int(bob.headers["retry-after"]) <= 30, bob.headers["retry-after"])
        self.assertEqual(bob.body["error"]["message"],
                         f"Too many sign-in attempts. Try again in {bob.headers['retry-after']} s.")
        self.assertEqual(without_id(bob), without_id(refused), "the answer of the block is what it was")
        self.assertEqual(self.login_from("203.0.113.99", "alice").status, 200, "and alice from home, as ever")
        self.assertEqual(self.from_office("guest21", "guess-guess-guess").status, 429, "the guessing stays blocked")

    def test_only_a_valid_cookie_for_the_submitted_name_passes_a_blocked_address(self):
        import time as clock
        from lesto import accounts
        alice, bob = logged_in(self.srv, "alice"), logged_in(self.srv, "bob")
        key = (self.srv.dir / "device.key").read_bytes()
        refused = self.block_the_office()
        real = alice.device
        self.assertEqual(self.from_office("alice", cookie=real).status, 200)
        self.assertEqual(self.from_office("ALICE", cookie=real).status, 200, "the name in any case")
        self.assertEqual(self.from_office("alice", cookie="lesto_dev=junk; " + real).status, 200)
        self.assertEqual(self.from_office("bob", cookie=real).status, 429, "alice's cookie does not pass a try at bob")
        self.assertEqual(self.from_office("no-such-user", cookie=real).status, 429)
        both = self.from_office("bob", cookie=f"{real}; {bob.device}")
        self.assertEqual(both.status, 200, "bob's own, next to someone else's")
        forged = real[:-1] + ("0" if real[-1] != "0" else "1")
        renamed = bob.device.replace("v1.bob.", "v1.alice.")
        expired = "lesto_dev=" + accounts.device_value(key, "alice", clock.time() - accounts.DEVICE_MAX_AGE - 3600)
        other_key = "lesto_dev=" + accounts.device_value(b"k" * 32, "alice", clock.time())
        answers = {}
        for what, cookie in (("a forged MAC", forged), ("bob's, renamed", renamed), ("an expired one", expired),
                             ("another server's", other_key), ("the other mode's name", "__Host-" + real),
                             ("none", "")):
            for name in ("alice", "no-such-user"):
                r = self.from_office(name, cookie=cookie)
                self.assertEqual(r.status, 429, (what, name))
                answers[what, name] = (without_id(r), sorted(k for k in r.headers if k not in ("date", "request-id")),
                                       int(r.headers["retry-after"]) >= 25)
        self.assertEqual(len({json.dumps(a, sort_keys=True) for a in answers.values()}), 1,
                         "one answer, whether the name exists and whatever cookie came with it")
        self.assertEqual(next(iter(answers.values()))[0], without_id(refused))
        # What a valid cookie buys is the password check, and its answers are the ordinary ones.
        wrong = self.from_office("alice", "not her password", cookie=real)
        ordinary = self.login_from("203.0.113.70", "alice", "not her password")
        self.assertEqual(error_code(wrong), (401, "unauthenticated"))
        self.assertEqual(without_id(wrong), without_id(ordinary))
        self.assertEqual(sorted(wrong.headers), sorted(ordinary.headers))
        (self.srv.dir / "device.key").unlink()
        self.assertEqual(self.from_office("alice", cookie=real).status, 429, "no key file: no cookie counts")

    def test_the_pair_limit_holds_for_a_known_device(self):
        alice = logged_in(self.srv, "alice")
        self.block_the_office()
        for n in range(5):
            r = self.from_office("alice", f"wrong password {n}", cookie=alice.device)
            self.assertEqual(r.status, 401, n)
        r = self.from_office("alice", cookie=alice.device)
        self.assertEqual(error_code(r), (429, "rate_limited"), "five wrong for her name from there: the cookie waits too")
        self.assertTrue(25 <= int(r.headers["retry-after"]) <= 30, r.headers["retry-after"])
        self.assertEqual(self.login_from("203.0.113.71", "alice", client=alice).status, 200, "from elsewhere she is in")

    def test_known_devices_do_not_push_their_address_towards_the_block(self):
        """Four mistypes each by alice and bob in browsers they have used, then twelve by a stranger: twenty failures
        from the address, twelve counted. A forged or an expired cookie buys nothing: its failure is counted."""
        import time as clock
        from lesto import accounts
        alice, bob = logged_in(self.srv, "alice"), logged_in(self.srv, "bob")
        key = (self.srv.dir / "device.key").read_bytes()
        for n in range(4):
            self.assertEqual(self.from_office("alice", f"mistyped {n} times", cookie=alice.device).status, 401)
            self.assertEqual(self.from_office("bob", f"mistyped {n} times", cookie=bob.device).status, 401)
        for n in range(12):
            self.assertEqual(self.from_office(f"guest{n}", "guess-guess-guess").status, 401, n)
        self.assertEqual(self.from_office("newcomer", "guess-guess-guess").status, 401, "the 13th counted: no block")
        old = clock.time() - accounts.DEVICE_MAX_AGE - 3600
        for n in range(7):
            cookie = "lesto_dev=" + (accounts.device_value(key, f"stranger{n}", old) if n % 2 else
                                     accounts.device_value(b"k" * 32, f"stranger{n}", clock.time()))
            self.assertEqual(self.from_office(f"stranger{n}", "guess-guess-guess", cookie=cookie).status, 401, n)
        r = self.from_office("newcomer")
        self.assertEqual(error_code(r), (429, "rate_limited"), "twenty counted failures: the address is blocked")
        log = self.srv.log()
        self.assertEqual(log.count(f"login burst: 20 failed logins from {self.OFFICE} within 15 min"), 1)
        self.assertEqual(log.count("login burst:"), 1, "no pair reached five")

    def test_a_wrong_current_password_from_a_blocked_address(self):
        """POST /me/password goes through the same check: a signed-in user's browser holds the device cookie."""
        bob = Client(self.srv)
        self.assertEqual(self.login_from(self.OFFICE, "bob", client=bob).status, 200)
        self.block_the_office()
        there = [("X-Forwarded-For", self.OFFICE)]
        r = bob.call("POST", V1 + "/me/password", {"current_password": "not his password", "new_password": PW2},
                     headers=there)
        self.assertEqual(r.status, 400, r.body)
        r = bob.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2}, headers=there)
        self.assertEqual(r.status, 204, r.body)

    def test_wrong_current_password_counts_too(self):
        c = logged_in(self.srv, "bob")
        for n in range(5):
            r = c.call("POST", V1 + "/me/password", {"current_password": f"wrong password {n}", "new_password": PW2})
            self.assertEqual(r.status, 400)
        r = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertEqual(error_code(r), (429, "rate_limited"))
        self.assertEqual(r.body["error"]["message"],
                         f"Too many password attempts. Try again in {r.headers['retry-after']} s.")
        self.assertEqual(c.login("bob").status, 429, "the same count as a login from this address")
        r = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2},
                   headers=[("X-Forwarded-For", "203.0.113.9")])
        self.assertEqual(r.status, 204, "bob's own session at another address is not blocked by it")


class LoginCookies(unittest.TestCase):
    def test_a_login_sets_the_session_cookie_then_the_device_cookie(self):
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "Alice.B", "--admin")
        self.assertFalse((srv.dir / "device.key").exists(), "no key before the first login")
        c = Client(srv)
        r = c.login("alice.b", "not the password")
        self.assertEqual((r.status, "set-cookie" in r.headers), (401, False))
        self.assertFalse((srv.dir / "device.key").exists(), "a failed login makes no key")
        r = c.login("ALICE.B")
        self.assertEqual(r.status, 200, r.body)
        session, device = r.headers["set-cookie*"]
        self.assertTrue(session.startswith("lesto_session="), "the session cookie first: what a simple client reads")
        self.assertRegex(device, r"^lesto_dev=v1\.alice\.b\.[0-9]{10}\.[0-9a-f]{64}; Path=/; Max-Age=34560000; "
                                 r"HttpOnly; SameSite=Lax$")
        self.assertNotIn(device.split(";")[0].split("=")[1], json.dumps(r.body))
        self.assertEqual(c.call("GET", V1 + "/me", cookie=c.device).status, 401, "the device cookie signs nobody in")
        r = c.call("DELETE", V1 + "/session")
        self.assertEqual(len(r.headers["set-cookie*"]), 1, "logout clears the session cookie only")
        r = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertNotEqual(r.status, 204)

    def test_under_https_the_device_cookie_is_secure_and_host_bound(self):
        srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": "https://board.example"})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        c = Client(srv)
        r = c.login("alice")
        self.assertEqual(r.status, 200, r.body)
        device = r.headers["set-cookie*"][1]
        self.assertTrue(device.startswith("__Host-lesto_dev=v1.alice."), device)
        self.assertTrue(device.endswith("; Path=/; Max-Age=34560000; HttpOnly; SameSite=Lax; Secure"), device)
        self.assertEqual(c.login("alice").status, 200, "and the client sends both back")

    def test_a_key_file_that_cannot_be_used_costs_only_the_device_cookie(self):
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        (srv.dir / "device.key").write_bytes(b"not a key")
        r = Client(srv).login("alice")
        self.assertEqual(r.status, 200, "the login itself works")
        self.assertEqual(len(r.headers["set-cookie*"]), 1)
        self.assertIn("login: no device cookie for user 'alice'", srv.log())
        self.assertIn("is not a 32-byte key", srv.log())
        self.assertEqual((srv.dir / "device.key").read_bytes(), b"not a key")


class LoginAllow(ThrottledServer):
    """LESTO_LOGIN_ALLOW: an office or a VPN exit skips the username's slow lane and (TKT-325) the block of its
    own address. The limit per name and address holds."""
    ENV = {"LESTO_LOGIN_ALLOW": "203.0.113.0/24, the-office, 2001:db8::1"}

    def test_an_allowed_address_is_never_blocked_as_an_address(self):
        """Thirty wrong logins from the office for thirty names: no block, for a browser that never signed in."""
        for n in range(30):
            self.assertEqual(self.login_from("203.0.113.10", f"guest{n}", "guess-guess-guess").status, 401, n)
        self.assertEqual(self.login_from("203.0.113.10", "bob").status, 200)
        self.assertNotIn("login burst:", self.srv.log())
        for n in range(20):
            self.assertEqual(self.login_from("198.51.100.77", f"guest{n}", "guess-guess-guess").status, 401, n)
        self.assertEqual(self.login_from("198.51.100.77", "bob").status, 429, "an address not on the list is")
        self.assertEqual(self.login_from("2001:db8::1", "bob").status, 200)

    def test_an_allowed_address_skips_the_slow_lane_but_not_the_pair(self):
        self.assertIn("LESTO_LOGIN_ALLOW: not an address or a network, ignored: the-office", self.srv.log())
        self.flood("alice")
        r = self.login_from("198.51.100.77", "alice")
        self.assertEqual(r.status, 429, "not on the list: the slow lane")
        self.assertLessEqual(int(r.headers["retry-after"]), 10)
        self.assertEqual(self.login_from("203.0.113.9", "alice").status, 200, "on the list")
        for n in range(5):
            self.assertEqual(self.login_from("203.0.113.10", "alice", f"wrong password {n}").status, 401)
        r = self.login_from("203.0.113.10", "alice")
        self.assertEqual(r.status, 429, "the pair limit holds for an allowed address too")
        self.assertGreater(int(r.headers["retry-after"]), 10)


class UntrustedForwardedFor(unittest.TestCase):
    def test_x_forwarded_for_from_an_untrusted_peer_is_ignored(self):
        """Loopback is no trusted proxy here, so a client can't spread its failures over invented addresses, nor
        claim an allowed one."""
        srv = Server(extra_env={**FAST, "LESTO_TRUSTED_PROXIES": "192.0.2.1", "LESTO_LOGIN_ALLOW": "203.0.113.0/24"})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")

        def login(address, password=PW):
            return Client(srv).call("POST", V1 + "/session", {"username": "alice", "password": password},
                                    headers=[("X-Forwarded-For", address)])
        for n in range(5):
            self.assertEqual(login(f"198.51.100.{n + 1}", f"wrong password {n}").status, 401)
        r = login("203.0.113.9")
        self.assertEqual(error_code(r), (429, "rate_limited"), "all five came from the peer, whatever they claimed")
        self.assertGreater(int(r.headers["retry-after"]), 10)
        log = srv.log()
        self.assertEqual(log.count("login failed for user 'alice' from 127.0.0.1"), 5)
        self.assertNotIn("198.51.100.", log)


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
        self.assertEqual((t.status, t.body["created_by"]), (201, {"principal": "tom", "agent": "agent-x", "display": "tom via agent-x", "service": False}))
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
        self.assertEqual(svc["created_by"], {"principal": "alice", "agent": None, "display": "alice", "service": False})
        c = Client(self.srv, origin=False)
        me = c.call("GET", V1 + "/me", token=svc["secret"]).body
        self.assertEqual(me, {"principal": "svc-bot", "scope": "admin", "auth": "token", "user": None})
        t = c.call("POST", V1 + "/projects/AC/tickets", {"title": "by a service"}, token=svc["secret"]).body
        self.assertEqual(t["created_by"], {"principal": "svc-bot", "agent": None, "display": "svc-bot", "service": True})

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
