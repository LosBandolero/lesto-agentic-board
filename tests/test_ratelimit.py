"""API rate limits (TKT-111; ADR-0009 §10 as amended 2026-12-28).

- lesto/ratelimit.py by itself, on a fake clock: rate, burst, refill, Retry-After, the quota numbers, the bound on
  the number of buckets and what is forgotten first, the settings (0, off, junk), and a five-minute run of two
  board tabs' polling against the default limits.
- A running server (the run's dialect; the limits live in memory, so nothing here differs between SQLite and
  PostgreSQL, and the tests check that no table is involved): 429 in the v1 envelope and in the legacy shape with
  Retry-After and RateLimit-*, reads and writes counted apart, principals independent, a user's session and token
  in one bucket, the `local` caller of token-free mode never limited, the client address taken from
  X-Forwarded-For only behind a trusted proxy, health never limited, a login counted by address only, a 429 never
  stored under an Idempotency-Key, and what the CLI and the MCP server say.
- In process: the address bucket answers before any credential is looked up (a flood of bad tokens reads nothing).

The server tests use limits of 1 or 2 a minute: the burst is then 10 requests and the refill one request in 30 or
60 seconds, so a slow machine can't refill a bucket in the middle of a test.
"""
import io
import http.client
import json
import math
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from email.message import Message
from pathlib import Path

from harness import PYTHON, ROOT, Server, clean_env, load_server_module
from test_accounts import FAST, PW, V1, Client, add_user, error_code, logged_in

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lesto import ratelimit  # noqa: E402

QUOTA = ("ratelimit-limit", "ratelimit-remaining", "ratelimit-reset")


def local_token(srv, name, scope="admin", user=None):
    """A token made with `lesto token create --local`: no API request, so no bucket is touched."""
    cmd = [PYTHON, str(ROOT / "server.py"), "token", "create", name, "--scope", scope, "--local"]
    r = subprocess.run(cmd + (["--user", user] if user else []), env=srv.env(), cwd=srv.dir, capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


def quota(r):
    return tuple(int(r.headers[name]) for name in QUOTA)


def raw_request(srv, method, path, token=None, body=None):
    """(status, headers {lower: value}, every byte after the headers) of one request on its own connection, read to
    the end of the stream: unlike http.client, which never reads the body of a HEAD, this sees a body that should
    not be there (TKT-319)."""
    lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{srv.port}", "Connection: close"]
    if token:
        lines.append(f"Authorization: Bearer {token}")
    if body is not None:
        lines += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
    with socket.create_connection(("127.0.0.1", srv.port), timeout=30) as sock:
        sock.sendall("\r\n".join(lines).encode() + b"\r\n\r\n" + (body or b""))
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    first, *fields = head.decode("latin-1").split("\r\n")
    headers = {}
    for field in fields:
        name, _, value = field.partition(":")
        headers.setdefault(name.strip().lower(), value.strip())
    return int(first.split()[1]), headers, rest


# ---------------------------------------------------------------- lesto/ratelimit.py by itself (no server)

class Buckets(unittest.TestCase):
    def setUp(self):
        self.now = [5000.0]
        self.rl = ratelimit.RateLimiter({"read": 600, "write": 60, "addr": 6000}, clock=lambda: self.now[0])

    def take(self, principal="bot", kind="read"):
        return self.rl.check(ratelimit.principal_key(principal, kind), kind)

    def test_burst_is_a_tenth_of_the_minute_rate_and_at_least_ten(self):
        self.assertEqual([ratelimit.burst_of(n) for n in (1, 60, 100, 109, 300, 1200, 6000)],
                         [10, 10, 10, 10, 30, 120, 600])

    def test_burst_then_refused_with_the_wait_in_whole_seconds(self):
        for n in range(60):
            v = self.take()
            self.assertTrue(v.allowed, n)
            self.assertEqual((v.limit, v.remaining), (600, 59 - n))
        v = self.take()
        self.assertFalse(v.allowed)
        self.assertEqual((v.kind, v.limit, v.remaining, v.retry_after), ("read", 600, 0, 1))
        self.assertEqual(v.reset, 6, "60 requests at 10 a second")
        self.assertEqual(v.headers(), {"RateLimit-Limit": "600", "RateLimit-Remaining": "0", "RateLimit-Reset": "6",
                                       "Retry-After": "1"})
        self.assertEqual(v.message(), "rate limit reached for read requests (600 a minute); try again in 1 s")

    def test_a_refused_request_takes_nothing(self):
        for _ in range(60):
            self.take()
        for _ in range(500):
            self.assertFalse(self.take().allowed)
        self.now[0] += 0.1  # one request's worth
        self.assertTrue(self.take().allowed, "the refusals did not push the wait out")
        self.assertFalse(self.take().allowed)

    def test_refill_at_the_minute_rate_up_to_the_burst(self):
        for _ in range(10):
            self.assertTrue(self.take(kind="write").allowed)
        v = self.take(kind="write")  # 60 a minute: one a second
        self.assertEqual((v.allowed, v.retry_after, v.reset), (False, 1, 10))
        self.now[0] += 0.5
        self.assertEqual(self.take(kind="write").retry_after, 1, "half a second left, rounded up")
        self.now[0] += 0.5
        self.assertTrue(self.take(kind="write").allowed)
        self.now[0] += 3
        self.assertEqual([self.take(kind="write").allowed for _ in range(4)], [True, True, True, False])
        self.now[0] += 3600
        v = self.take(kind="write")
        self.assertEqual((v.allowed, v.remaining, v.reset), (True, 9, 1), "never more than the burst")

    def test_a_steady_client_at_the_rate_is_never_refused(self):
        for n in range(3000):  # 10 a second for five minutes
            self.assertTrue(self.take().allowed, n)
            self.now[0] += 0.1

    def test_the_wait_of_a_slow_bucket(self):
        rl = ratelimit.RateLimiter({"write": 2}, clock=lambda: self.now[0])
        key = ratelimit.principal_key("bot", "write")
        for _ in range(10):
            self.assertTrue(rl.check(key, "write").allowed)
        v = rl.check(key, "write")
        self.assertEqual((v.retry_after, v.reset), (30, 300))
        self.now[0] += 29.5
        self.assertEqual(rl.check(key, "write").retry_after, 1, "at least one second")

    def test_reads_writes_principals_and_addresses_are_counted_apart(self):
        for _ in range(10):
            self.take(kind="write")
        self.assertFalse(self.take(kind="write").allowed)
        self.assertTrue(self.take(kind="read").allowed, "the same principal's reads")
        self.assertTrue(self.take("other", "write").allowed, "another principal's writes")
        a = self.rl.check(ratelimit.address_key("203.0.113.7"), "addr")
        self.assertEqual((a.kind, a.limit, a.remaining), ("addr", 6000, 599))
        self.assertEqual(a.message()[:54], "rate limit reached for requests from this address (600")
        self.assertNotEqual(ratelimit.address_key("bot"), ratelimit.principal_key("bot", "read"))

    def test_zero_is_unlimited_and_off_is_off(self):
        rl = ratelimit.RateLimiter({"read": 0, "write": 60}, clock=lambda: self.now[0])
        self.assertFalse(rl.limits("read"))
        self.assertTrue(rl.limits("write") and rl.limits("addr"))
        for _ in range(1000):
            self.assertIsNone(rl.check(ratelimit.principal_key("bot", "read"), "read"))
        self.assertEqual(len(rl), 0, "an unlimited kind keeps no bucket")
        off = ratelimit.RateLimiter({"write": 1}, enabled=False)
        self.assertFalse(off.limits("read") or off.limits("write") or off.limits("addr"))
        for _ in range(1000):
            self.assertIsNone(off.check(ratelimit.principal_key("bot", "write"), "write"))

    def test_request_classes(self):
        self.assertEqual([ratelimit.request_class(m) for m in ("GET", "HEAD", "POST", "PATCH", "PUT", "DELETE")],
                         ["read", "read", "write", "write", "write", "write"])

    def test_header_values_are_whole_numbers(self):
        self.now[0] += 0.123
        for _ in range(7):
            v = self.take()
            self.now[0] += 0.037
        for name, value in v.headers().items():
            self.assertRegex(value, r"^[0-9]+$", name)
        self.assertNotIn("Retry-After", v.headers(), "only on a refusal")

    def test_loopback_addresses(self):
        self.assertTrue(all(ratelimit.is_loopback(a) for a in ("127.0.0.1", "127.8.9.1", "::1")))
        self.assertFalse(any(ratelimit.is_loopback(a) for a in ("203.0.113.7", "10.0.0.1", "", "localhost", "x")))


class Bound(unittest.TestCase):
    def setUp(self):
        self.now = [100.0]
        self.rl = ratelimit.RateLimiter({"read": 60, "write": 60, "addr": 60}, clock=lambda: self.now[0],
                                        max_buckets=8)

    def addr(self, n):
        return self.rl.check(ratelimit.address_key(f"198.51.100.{n}"), "addr")

    def test_never_more_than_the_bound(self):
        for n in range(200):
            self.addr(n)
            self.now[0] += 0.01
            self.assertLessEqual(len(self.rl), 8)

    def test_idle_buckets_go_first(self):
        for n in range(4):
            self.addr(n)  # each one request used: full again after a second
        self.now[0] += 5
        for n in range(4, 8):
            for _ in range(11):
                self.addr(n)  # emptied, and refused once
        self.assertEqual(len(self.rl), 8)
        self.addr(99)  # the table is full: the four idle ones are forgotten, nothing else
        self.assertEqual(len(self.rl), 5)
        for n in range(4, 8):
            self.assertFalse(self.addr(n).allowed, f"the busy bucket {n} was kept")
        self.assertEqual(self.addr(0).remaining, 9, "a forgotten idle bucket comes back full, as it was")

    def test_then_the_least_recently_used_half(self):
        for n in range(8):
            for _ in range(11):
                self.addr(n)
            self.now[0] += 0.001
        self.addr(99)  # nothing is idle: the four used longest ago go
        self.assertEqual(len(self.rl), 5)
        for n in range(4, 8):
            self.assertFalse(self.addr(n).allowed, f"the recently used bucket {n} was kept")
        self.assertLessEqual(len(self.rl), 8)

    def test_principal_buckets_are_bounded_with_the_rest(self):
        for n in range(50):
            for kind in ("read", "write"):
                self.rl.check(ratelimit.principal_key(f"user{n}", kind), kind)
            self.addr(n)
            self.assertLessEqual(len(self.rl), 8)

    def test_the_default_bound(self):
        self.assertEqual(ratelimit.RateLimiter().max_buckets, 20000)


class Settings(unittest.TestCase):
    def parse(self, **values):
        return ratelimit.parse_settings(values.get)

    def test_defaults(self):
        self.assertEqual(self.parse(), (True, {"read": 1200, "write": 300, "addr": 6000}, []))
        self.assertEqual(ratelimit.RateLimiter().rates, {"read": 1200, "write": 300, "addr": 6000})

    def test_numbers_and_zero(self):
        on, rates, problems = self.parse(RATE_READ="50", RATE_WRITE=" 0 ", RATE_ADDR="")
        self.assertEqual((on, rates, problems), (True, {"read": 50, "write": 0, "addr": 6000}, []))

    def test_off_and_on(self):
        for word in ("off", "OFF", " Off ", "0", "false", "no"):
            self.assertEqual(self.parse(RATE_LIMIT=word)[::2], (False, []), word)
        for word in ("on", "1", "true", "yes", "", "  "):
            self.assertEqual(self.parse(RATE_LIMIT=word)[::2], (True, []), word)

    def test_junk_keeps_the_default_and_is_reported(self):
        for junk in ("lots", "-5", "1.5", "1e3", "12 000", "٣٠", "99999999999"):
            on, rates, problems = self.parse(RATE_WRITE=junk)
            self.assertEqual((on, rates["write"]), (True, 300), junk)
            self.assertEqual(len(problems), 1, junk)
            self.assertIn("LESTO_RATE_WRITE=", problems[0])
            self.assertIn("the default 300 is used", problems[0])
        on, _, problems = self.parse(RATE_LIMIT="maybe")
        self.assertTrue(on, "a typo must not switch the limits off")
        self.assertIn("LESTO_RATE_LIMIT='maybe'", problems[0])


class BoardPolling(unittest.TestCase):
    """The web board's own traffic against the default limits. static/js/main.js: every 5 s a tab loads the
    projects, the board (board, releases, and at most a page of tickets for each column that has more) and the
    unread count or the feed; every 30 s the session. Counted generously here as 14 reads a tick."""
    READS_PER_TICK = 14

    def test_the_intervals_are_still_the_ones_simulated(self):
        main = (ROOT / "static" / "js" / "main.js").read_text(encoding="utf-8")
        self.assertEqual(main.count("}, 5000);"), 1, "the live refresh")
        self.assertEqual(main.count("}, 30000);"), 1, "health and the session")

    def test_two_tabs_for_five_minutes_never_reach_a_limit(self):
        now = [0.0]
        rl = ratelimit.RateLimiter(clock=lambda: now[0])
        read, write = ratelimit.principal_key("alice", "read"), ratelimit.principal_key("alice", "write")
        addr = ratelimit.address_key("203.0.113.7")
        lowest = {"read": math.inf, "write": math.inf, "addr": math.inf}

        def request(key, kind):
            for k, c in ((addr, "addr"), (key, kind)):
                v = rl.check(k, c)
                self.assertTrue(v.allowed, f"{c} refused at {now[0]:.1f} s")
                lowest[c] = min(lowest[c], v.remaining)

        for _ in range(2 * 12):  # both tabs open at once: meta, me, projects, board, releases, feed, ...
            request(read, "read")
        for tick in range(1, 61):  # 5 minutes
            now[0] = tick * 5.0
            for tab in range(2):
                for _ in range(self.READS_PER_TICK):
                    request(read, "read")
                if tick % 6 == 0:
                    request(read, "read")  # GET /me
            if tick % 2 == 0:  # and somebody working: a move or a comment every 10 s
                request(write, "write")
        self.assertGreater(lowest["read"], 60, "at least half of the read burst was always left")
        self.assertGreater(lowest["write"], 25)
        self.assertGreater(lowest["addr"], 500)


# ---------------------------------------------------------------- a running server

class Limited(unittest.TestCase):
    """Tokens required, 1 read and 2 writes a minute (a burst of 10 each), the default address limit."""
    env = {"LESTO_REQUIRE_TOKEN": "1", "LESTO_RATE_READ": "1", "LESTO_RATE_WRITE": "2"}

    def setUp(self):
        self.srv = Server(extra_env=dict(FAST, **self.env))
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.c = Client(self.srv)

    def drain(self, token, method="GET", path=V1 + "/projects", body=None, expect=200):
        """The burst of 10, each answered normally with the quota counting down."""
        for n in range(10):
            r = self.c.call(method, path, body(n) if body else None, token=token)
            self.assertEqual(r.status, expect, r.body)
            self.assertEqual(quota(r)[:2], (1 if method in ("GET", "HEAD") else 2, 9 - n))

    def test_v1_429_envelope_retry_after_and_quota_headers(self):
        bot = local_token(self.srv, "bot")
        self.drain(bot)
        r = self.c.call("GET", V1 + "/projects", token=bot)
        self.assertEqual(error_code(r), (429, "rate_limited"))
        err = r.body["error"]
        self.assertEqual(set(err), {"code", "message", "request_id"})
        self.assertRegex(err["message"], r"^rate limit reached for read requests \(1 a minute\); try again in \d+ s$")
        self.assertEqual(err["request_id"], r.headers["request-id"])
        self.assertEqual(r.headers["api-version"], "1.0")
        self.assertRegex(r.headers["retry-after"], r"^[0-9]+$")
        wait = int(r.headers["retry-after"])
        self.assertTrue(1 <= wait <= 60, wait)
        self.assertIn(f"try again in {wait} s", err["message"])
        limit, remaining, reset = quota(r)
        self.assertEqual((limit, remaining), (1, 0))
        self.assertTrue(540 <= reset <= 600, reset)
        for name in QUOTA:
            self.assertRegex(r.headers[name], r"^[0-9]+$")
        self.assertEqual(self.c.call("GET", V1 + "/tickets/NO-1", token=bot).status, 429, "every read, found or not")
        self.assertEqual(self.c.call("GET", V1 + "/me", token=bot).status, 429)

    def test_reads_and_writes_are_counted_apart(self):
        bot = local_token(self.srv, "bot")
        self.drain(bot)
        self.assertEqual(self.c.call("GET", V1 + "/projects", token=bot).status, 429)
        self.drain(bot, "POST", V1 + "/projects", lambda n: {"key": f"PR{n}", "name": "p"}, expect=201)
        r = self.c.call("POST", V1 + "/projects", {"key": "PRX", "name": "p"}, token=bot)
        self.assertEqual(error_code(r), (429, "rate_limited"))
        self.assertIn("for write requests (2 a minute)", r.body["error"]["message"])
        self.assertTrue(1 <= int(r.headers["retry-after"]) <= 30, r.headers["retry-after"])
        for method, path in (("PATCH", V1 + "/projects/PR1"), ("DELETE", V1 + "/tickets/PR1-1")):
            self.assertEqual(self.c.call(method, path, {} if method == "PATCH" else None, token=bot).status, 429)
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM projects")[0][0], 10, "the refused write did nothing")

    def test_two_principals_are_independent(self):
        one, two = local_token(self.srv, "one"), local_token(self.srv, "two", "read")
        self.drain(one)
        self.assertEqual(self.c.call("GET", V1 + "/projects", token=one).status, 429)
        r = self.c.call("GET", V1 + "/projects", token=two)
        self.assertEqual((r.status, quota(r)[:2]), (200, (1, 9)))

    def test_every_answer_of_a_counted_request_carries_the_quota(self):
        bot = local_token(self.srv, "bot", "read")
        r = self.c.call("GET", V1 + "/tickets/NO-1", token=bot)
        self.assertEqual((r.status, quota(r)[:2]), (404, (1, 9)), "an error after the count")
        r = self.c.call("POST", V1 + "/projects", {"key": "PR", "name": "p"}, token=bot)
        self.assertEqual((r.status, quota(r)[:2]), (403, (2, 9)), "a refused scope is a counted write")
        r = self.c.call("GET", V1 + "/projects?nope=1", token=bot)
        self.assertEqual((r.status, quota(r)[:2]), (400, (1, 8)))
        r = self.c.call("GET", V1 + "/nowhere", token=bot)
        self.assertEqual(r.status, 404)
        self.assertFalse(set(QUOTA) & set(r.headers), "no route, nothing counted")

    def test_the_legacy_api_shares_the_buckets_and_answers_in_its_own_shape(self):
        bot = local_token(self.srv, "bot")
        for n in range(5):
            r = self.c.call("GET", "/api/projects", token=bot)
            self.assertEqual((r.status, quota(r)[:2]), (200, (1, 9 - n)))
            self.assertIn("deprecation", r.headers)
        for n in range(5):
            r = self.c.call("GET", V1 + "/projects", token=bot)
            self.assertEqual((r.status, quota(r)[:2]), (200, (1, 4 - n)), "one bucket for both APIs")
        r = self.c.call("GET", "/api/projects", token=bot)
        self.assertEqual(r.status, 429)
        self.assertEqual(set(r.body), {"error"})
        self.assertRegex(r.body["error"], r"^rate limit reached for read requests \(1 a minute\); try again in \d+ s$")
        self.assertTrue(1 <= int(r.headers["retry-after"]) <= 60)
        self.assertEqual(quota(r)[:2], (1, 0))
        self.assertIn("deprecation", r.headers, "still a legacy response")
        self.assertEqual(len([k for k in r.headers if k.startswith("ratelimit-")]), 3)
        r = self.c.call("POST", "/api/projects", {"key": "LG", "name": "p"}, token=bot)
        self.assertEqual((r.status, quota(r)[:2]), (201, (2, 9)), "legacy writes: the write bucket")
        for n in range(9):
            self.assertEqual(self.c.call("POST", "/api/projects", {"key": f"LG{n}", "name": "p"}, token=bot).status, 201)
        r = self.c.call("POST", "/api/projects", {"key": "LGX", "name": "p"}, token=bot)
        self.assertEqual(r.status, 429)
        self.assertIn("for write requests", r.body["error"])
        r = self.c.call("GET", "/api/projects", token=bot)  # the connection of a refused write was closed cleanly
        self.assertEqual(r.status, 429)

    # ------------------------------------------------------------ HEAD (TKT-319)

    def test_head_on_v1_is_a_get_without_the_body_and_a_counted_read(self):
        bot = local_token(self.srv, "bot", "read")
        got = self.c.call("GET", V1 + "/projects", token=bot)
        self.assertEqual((got.status, quota(got)[:2]), (200, (1, 9)))
        status, headers, body = raw_request(self.srv, "HEAD", V1 + "/projects", token=bot)
        self.assertEqual((status, body), (200, b""), "the GET's status, and not one byte after the headers")
        self.assertEqual(int(headers["content-length"]), int(got.headers["content-length"]))
        self.assertGreater(int(headers["content-length"]), 0)
        self.assertEqual(headers["content-type"], got.headers["content-type"])
        self.assertEqual(headers["api-version"], got.headers["api-version"])
        self.assertIn("request-id", headers)
        self.assertEqual(tuple(int(headers[name]) for name in QUOTA)[:2], (1, 8), "one read taken, exactly one")
        again = self.c.call("GET", V1 + "/projects", token=bot)
        self.assertEqual(quota(again)[:2], (1, 7), "GET and HEAD count into the same bucket")
        self.assertEqual(set(headers) - {"date", "request-id"}, set(got.headers) - {"date", "request-id"},
                         "the same headers as the GET")

    def test_a_flood_of_head_meets_the_same_429_as_get(self):
        bot = local_token(self.srv, "bot", "read")
        self.drain(bot, method="HEAD")
        r = self.c.call("HEAD", V1 + "/projects", token=bot)
        self.assertEqual((r.status, r.body), (429, b""))
        self.assertEqual((r.headers["retry-after"], quota(r)[:2]), ("60", (1, 0)))
        self.assertGreater(int(r.headers["content-length"]), 0, "the length of the envelope a GET would get")
        r = self.c.call("GET", V1 + "/projects", token=bot)
        self.assertEqual(error_code(r), (429, "rate_limited"), "the GET is over the same limit")
        # writes are another bucket, and a HEAD took nothing from it
        r = self.c.call("POST", V1 + "/projects", {"key": "HD", "name": "p"}, token=bot)
        self.assertEqual((r.status, quota(r)[:2]), (403, (2, 9)))

    def test_head_needs_what_the_get_needs(self):
        status, headers, body = raw_request(self.srv, "HEAD", V1 + "/projects")
        self.assertEqual((status, body), (401, b""), "no token on an instance that requires one")
        self.assertGreater(int(headers["content-length"]), 0)
        self.assertEqual(self.c.call("HEAD", V1 + "/projects", token="lsto_" + "0" * 43).status, 401)
        bot = local_token(self.srv, "bot", "read")
        self.assertEqual(self.c.call("HEAD", V1 + "/users", token=bot).status, 403, "the scope of the GET")
        self.assertEqual(self.c.call("HEAD", V1 + "/tickets/NO-1", token=bot).status, 404)
        self.assertEqual(self.c.call("HEAD", V1 + "/projects?nope=1", token=bot).status, 400)
        r = self.c.call("HEAD", V1 + "/nowhere", token=bot)
        self.assertEqual(r.status, 404)
        self.assertFalse(set(QUOTA) & set(r.headers), "no route, nothing counted")

    def test_head_on_health_is_open_and_never_limited(self):
        got = self.c.call("GET", V1 + "/health")
        for _ in range(15):
            status, headers, body = raw_request(self.srv, "HEAD", V1 + "/health")
            self.assertEqual((status, body), (200, b""))
            self.assertEqual(int(headers["content-length"]), int(got.headers["content-length"]))
            self.assertFalse(set(QUOTA) & set(headers))

    def test_head_never_writes(self):
        """It is the GET of the path, so a body it carries creates nothing and a write-only path is 405."""
        admin = local_token(self.srv, "boss")
        r = self.c.call("HEAD", V1 + "/projects", token=admin,
                        headers=[("Content-Type", "application/json"), ("Content-Length", "0")])
        self.assertEqual(r.status, 200)
        status, headers, body = raw_request(self.srv, "HEAD", V1 + "/projects", token=admin,
                                            body=json.dumps({"key": "HEADED", "name": "never made"}).encode())
        self.assertEqual((status, body), (200, b""))
        status, headers, body = raw_request(self.srv, "HEAD", V1 + "/session")
        self.assertEqual((status, body), (405, b""), "POST and DELETE only")
        self.assertNotIn("GET", headers["allow"])
        listed = self.c.call("GET", V1 + "/projects", token=admin)
        self.assertEqual(listed.body["items"], [])
        r = self.c.call("GET", V1 + "/me", token=admin)
        self.assertEqual(r.status, 200)

    def test_the_connection_stays_usable_after_a_head(self):
        """No body bytes are left on the wire: the next request on the same connection is answered in step."""
        import http.client
        bot = local_token(self.srv, "bot", "read")
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
        self.addCleanup(conn.close)
        auth = {"Authorization": f"Bearer {bot}"}
        for method in ("HEAD", "GET", "HEAD", "GET"):
            conn.request(method, V1 + "/projects", headers=auth)
            r = conn.getresponse()
            data = r.read()
            self.assertEqual(r.status, 200)
            if method == "GET":
                self.assertEqual(json.loads(data)["items"], [])
            else:
                self.assertEqual(data, b"")

    def test_head_on_the_legacy_api_and_static_files_is_still_501(self):
        bot = local_token(self.srv, "bot", "read")
        for path in ("/api/projects", "/api/health", "/static/app.css", "/static/x", "/", "/index.html"):
            with self.subTest(path=path):
                status, headers, body = raw_request(self.srv, "HEAD", path, token=bot)
                self.assertEqual((status, body), (501, b""))
                self.assertFalse(set(QUOTA) & set(headers), "refused before any work: nothing counted")
        r = self.c.call("GET", V1 + "/projects", token=bot)
        self.assertEqual(quota(r)[:2], (1, 9), "and nothing was taken from the read bucket")

    def test_options_and_unknown_methods_are_still_501_everywhere(self):
        bot = local_token(self.srv, "bot", "read")
        for method in ("OPTIONS", "TRACE", "PROPFIND"):
            for path in (V1 + "/projects", "/api/projects", "/"):
                with self.subTest(method=method, path=path):
                    status, headers, _ = raw_request(self.srv, method, path, token=bot)
                    self.assertEqual(status, 501)
                    self.assertFalse(set(QUOTA) & set(headers))

    def test_health_is_never_limited(self):
        bot = local_token(self.srv, "bot")
        self.drain(bot)
        for path in (V1 + "/health", "/api/health"):
            for _ in range(15):
                r = self.c.call("GET", path, token=bot)
                self.assertEqual(r.status, 200)
                self.assertTrue(r.body["ok"])
                self.assertFalse(set(QUOTA) & set(r.headers), path)
        self.assertEqual(self.c.call("GET", V1 + "/projects", token=bot).status, 429, "and it gave nothing back")

    def test_a_users_session_and_tokens_share_the_users_buckets(self):
        add_user(self.srv, "alice", "--admin")
        add_user(self.srv, "bob")
        token = local_token(self.srv, "alice-laptop", "read", user="alice")
        alice, bob = logged_in(self.srv, "alice"), logged_in(self.srv, "bob")
        for n in range(5):
            self.assertEqual(quota(alice.call("GET", V1 + "/me"))[:2], (1, 9 - 2 * n))
            self.assertEqual(quota(self.c.call("GET", V1 + "/me", token=token))[:2], (1, 8 - 2 * n))
        self.assertEqual(error_code(alice.call("GET", V1 + "/projects")), (429, "rate_limited"))
        self.assertEqual(self.c.call("GET", V1 + "/projects", token=token).status, 429)
        r = bob.call("GET", V1 + "/projects")
        self.assertEqual((r.status, quota(r)[:2]), (200, (1, 9)), "another user")
        r = alice.call("POST", V1 + "/projects", {"key": "AL", "name": "p"})
        self.assertEqual((r.status, quota(r)[:2]), (201, (2, 9)), "her writes are counted apart")

    def test_a_login_is_counted_by_address_only(self):
        add_user(self.srv, "alice")
        there = [("X-Forwarded-For", "203.0.113.7")]
        login = {"username": "alice", "password": PW}
        for n in range(14):  # more than the write burst
            r = Client(self.srv).call("POST", V1 + "/session", login, headers=there)
            self.assertEqual(r.status, 200, r.body)
            self.assertEqual(quota(r)[0], 6000, "the address bucket's numbers")
        r = Client(self.srv).call("GET", V1 + "/projects", headers=there)
        self.assertEqual(error_code(r), (401, "unauthenticated"))
        self.assertEqual(quota(r)[0], 6000, "an anonymous request has no principal")
        token = local_token(self.srv, "alice-laptop", "write", user="alice")
        for n in range(12):  # a login that also presents a token is still not a write of that principal
            r = Client(self.srv).call("POST", V1 + "/session", login, token=token, headers=there)
            self.assertEqual((r.status, quota(r)[0]), (200, 6000), r.body)

    def test_the_login_throttle_keeps_its_own_429(self):
        add_user(self.srv, "alice")
        c = Client(self.srv)
        for n in range(5):
            self.assertEqual(c.login("alice", f"wrong password {n}").status, 401)
        r = c.login("alice")
        self.assertEqual(error_code(r), (429, "rate_limited"))
        self.assertIn("Too many sign-in attempts", r.body["error"]["message"])
        self.assertIn("retry-after", r.headers)
        self.assertFalse(set(QUOTA) & set(r.headers), "not a rate limit: no quota numbers that would say 599 left")

    def test_nothing_is_stored(self):
        bot = local_token(self.srv, "bot")
        self.drain(bot)
        self.assertEqual(self.c.call("GET", V1 + "/projects", token=bot).status, 429)
        tables = {r[0] for r in self.srv.sql(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            if self.srv.dialect == "postgresql" else "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertFalse({t for t in tables if "rate" in t or "limit" in t or "bucket" in t}, "no table: memory only")
        self.srv.stop()
        self.srv.start()
        r = self.c.call("GET", V1 + "/projects", token=bot)
        self.assertEqual((r.status, quota(r)[:2]), (200, (1, 9)), "a restart resets the buckets")

    def test_the_cli_and_the_mcp_server_say_how_long_to_wait(self):
        bot = local_token(self.srv, "bot")
        self.drain(bot)
        env = clean_env(LESTO_URL=self.srv.url, LESTO_TOKEN=bot)
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "projects"], env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr.strip(), r"^error: rate limit reached for read requests \(1 a minute\); "
                                           r"try again in \d+ s$")
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}}
        r = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input=json.dumps(call) + "\n", env=env,
                           capture_output=True, text=True, timeout=60)
        answer = json.loads(r.stdout.splitlines()[0])
        text = json.dumps(answer)
        self.assertRegex(text, r"rate limit reached for read requests \(1 a minute\); try again in \d+ s")
        self.assertTrue(answer["result"]["isError"], answer)
        log = self.srv.log()
        self.assertNotIn("Traceback", log)


class ClientsBehindAnotherLimiter(unittest.TestCase):
    """A 429 that is not Lesto's (a proxy's, without a JSON body): both clients still name the wait."""

    def test_retry_after_reaches_the_error_text(self):
        import http.server
        import threading

        class Busy(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(429)
                self.send_header("Retry-After", "17")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Busy)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        env = clean_env(LESTO_URL=f"http://127.0.0.1:{httpd.server_address[1]}")
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "projects"], env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual((r.returncode, r.stderr.strip()), (1, "error: HTTP 429 (rate limited; try again in 17 s)"))
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}}
        r = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input=json.dumps(call) + "\n", env=env,
                           capture_output=True, text=True, timeout=60)
        self.assertIn("HTTP 429 (rate limited; try again in 17 s)", r.stdout)


class Idempotency(unittest.TestCase):
    def test_a_429_is_not_stored_under_the_key(self):
        srv = Server(extra_env={"LESTO_REQUIRE_TOKEN": "1", "LESTO_RATE_WRITE": "60"})  # a burst of 10, then 1 a second
        self.addCleanup(srv.cleanup)
        srv.start()
        bot, c = local_token(srv, "bot"), Client(srv)
        refused = None
        for n in range(40):
            r = c.call("POST", V1 + "/projects", {"key": f"ID{n}", "name": "p"}, token=bot,
                       headers=[("Idempotency-Key", f"key-{n}")])
            if r.status == 429:
                refused = n
                break
            self.assertEqual(r.status, 201, r.body)
        self.assertIsNotNone(refused, "40 writes at once never reached a limit of 10 + 1 a second")
        self.assertNotIn("idempotent-replayed", r.headers)
        time.sleep(int(r.headers["retry-after"]) + 2.5)  # room for the two requests below
        again = c.call("POST", V1 + "/projects", {"key": f"ID{refused}", "name": "p"}, token=bot,
                       headers=[("Idempotency-Key", f"key-{refused}")])
        self.assertEqual(again.status, 201, "the same key after the wait: the request runs, the 429 is not replayed")
        self.assertNotIn("idempotent-replayed", again.headers)
        replay = c.call("POST", V1 + "/projects", {"key": f"ID{refused}", "name": "p"}, token=bot,
                        headers=[("Idempotency-Key", f"key-{refused}")])
        self.assertEqual((replay.status, replay.headers.get("idempotent-replayed")), (201, "true"))
        self.assertEqual(srv.sql("SELECT COUNT(*) FROM projects")[0][0], refused + 1)


class LocalCaller(unittest.TestCase):
    """Token-free mode on loopback: the `local` caller is never limited, whatever the numbers say."""

    def setUp(self):
        self.srv = Server(extra_env={"LESTO_RATE_READ": "1", "LESTO_RATE_WRITE": "1", "LESTO_RATE_ADDR": "1"})
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.c = Client(self.srv)

    def test_local_is_unlimited_on_both_apis(self):
        for n in range(25):
            for path in (V1 + "/projects", "/api/projects", V1 + "/me"):
                r = self.c.call("GET", path)
                self.assertEqual(r.status, 200, r.body)
                self.assertFalse(set(QUOTA) & set(r.headers), "not counted at all")
            r = self.c.call("POST", V1 + "/projects", {"key": f"LC{n}", "name": "p"})
            self.assertEqual(r.status, 201, r.body)
        self.assertEqual(self.c.call("GET", V1 + "/me").body["principal"], "local")

    def test_a_token_there_is_a_principal_like_any_other(self):
        secret = self.c.call("POST", V1 + "/tokens", {"name": "bot", "scope": "read"}).body["secret"]
        seen = [self.c.call("GET", V1 + "/projects", token=secret).status for _ in range(12)]
        self.assertEqual(seen[:10], [200] * 10)
        self.assertEqual(seen[10], 429)
        self.assertEqual(self.c.call("GET", V1 + "/projects").status, 200, "the local caller goes on")

    def test_a_caller_from_elsewhere_through_the_proxy_is_counted_by_address(self):
        """TKT-328: through a proxy that is not tailscale serve such a caller is no longer `local` (401), and the
        address it came from is still counted, before the refusal."""
        there = [("X-Forwarded-For", "203.0.113.7")]
        seen = [self.c.call("GET", V1 + "/projects", headers=there) for _ in range(11)]
        self.assertEqual([error_code(r) for r in seen[:10]], [(401, "unauthenticated")] * 10)
        self.assertIn("came through a proxy", seen[0].body["error"]["message"])
        self.assertEqual(quota(seen[0])[:2], (1, 9))
        self.assertEqual(error_code(seen[10]), (429, "rate_limited"))
        self.assertIn("for requests from this address (1 a minute)", seen[10].body["error"]["message"])
        self.assertEqual(self.c.call("GET", V1 + "/projects").status, 200, "the machine itself is not")

    def test_a_tailnet_device_through_tailscale_serve_is_local_and_counted_by_address(self):
        """What tailscale serve sends: the tailnet name as Host, the device's address in X-Forwarded-For."""
        def get():
            conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=30)
            try:
                conn.putrequest("GET", V1 + "/projects", skip_host=True)
                for name, value in (("Host", "box.tail1234.ts.net"), ("X-Forwarded-For", "100.64.0.7"),
                                    ("X-Forwarded-Host", "box.tail1234.ts.net"), ("X-Forwarded-Proto", "https")):
                    conn.putheader(name, value)
                conn.endheaders()
                r = conn.getresponse()
                r.read()
                return r.status
            finally:
                conn.close()
        seen = [get() for _ in range(11)]
        self.assertEqual(seen, [200] * 10 + [429])


class ClientAddress(unittest.TestCase):
    """LESTO_RATE_ADDR=1 (a burst of 10); the principal limits out of the way."""
    env = {"LESTO_REQUIRE_TOKEN": "1", "LESTO_RATE_ADDR": "1", "LESTO_RATE_READ": "0", "LESTO_RATE_WRITE": "0"}

    def server(self, **extra):
        srv = Server(extra_env=dict(self.env, **extra))
        self.addCleanup(srv.cleanup)
        srv.start()
        return srv, Client(srv)

    def test_behind_the_trusted_proxy_the_forwarded_address_is_counted(self):
        srv, c = self.server()
        there = [("X-Forwarded-For", "203.0.113.7")]
        for n in range(10):
            r = c.call("GET", V1 + "/projects", token=f"wrong-{n}", headers=there)
            self.assertEqual(error_code(r), (401, "unauthenticated"))
            self.assertEqual(quota(r)[:2], (1, 9 - n))
        r = c.call("GET", V1 + "/projects", token="wrong", headers=there)
        self.assertEqual(error_code(r), (429, "rate_limited"))
        self.assertRegex(r.body["error"]["message"],
                         r"^rate limit reached for requests from this address \(1 a minute\); try again in \d+ s$")
        self.assertTrue(1 <= int(r.headers["retry-after"]) <= 60)
        r = c.call("GET", "/api/projects", token="wrong", headers=there)
        self.assertEqual((r.status, set(r.body)), (429, {"error"}), "the legacy API, the same bucket")
        self.assertIn("from this address", r.body["error"])
        r = c.call("GET", V1 + "/projects", token="wrong", headers=[("X-Forwarded-For", "203.0.113.8")])
        self.assertEqual(r.status, 401, "another address is not affected")
        # a client can't get a fresh bucket by sending entries of its own: the proxy appends what it saw
        r = c.call("GET", V1 + "/projects", token="wrong", headers=[("X-Forwarded-For", "198.51.100.1, 203.0.113.7")])
        self.assertEqual(r.status, 429)
        good = local_token(srv, "bot")
        self.assertEqual(c.call("GET", V1 + "/projects", token=good, headers=there).status, 429,
                         "the address is refused before anyone looks at the token")
        r = c.call("GET", V1 + "/projects", token=good, headers=[("X-Forwarded-For", "203.0.113.9")])
        self.assertEqual(r.status, 200)
        self.assertEqual(quota(r)[:2], (1, 9), "no principal limit here: the address bucket's numbers")

    def test_a_forwarded_address_from_an_untrusted_peer_is_ignored(self):
        """The spoof: with the proxy list naming another machine, this peer (127.0.0.1) is an ordinary client and
        can't choose the address it is counted against."""
        srv, c = self.server(LESTO_TRUSTED_PROXIES="192.0.2.10")
        seen = [c.call("GET", V1 + "/projects", token="wrong", headers=[("X-Forwarded-For", f"203.0.113.{n}")]).status
                for n in range(12)]
        self.assertEqual(seen, [401] * 10 + [429] * 2, "twelve claimed addresses, one bucket: the peer's")

    def test_this_machine_without_credentials_is_not_counted(self):
        srv, c = self.server()
        for _ in range(15):
            r = c.call("GET", V1 + "/projects")
            self.assertEqual(error_code(r), (401, "unauthenticated"))
            self.assertFalse(set(QUOTA) & set(r.headers))
        seen = [c.call("GET", V1 + "/projects", token="wrong").status for _ in range(12)]
        self.assertEqual(seen, [401] * 10 + [429] * 2, "with a credential it is: a local flood of bad tokens too")


class Configuration(unittest.TestCase):
    def test_off_switches_every_limit_off(self):
        srv = Server(extra_env={"LESTO_REQUIRE_TOKEN": "1", "LESTO_RATE_LIMIT": "off", "LESTO_RATE_READ": "1",
                                "LESTO_RATE_ADDR": "1"})
        self.addCleanup(srv.cleanup)
        srv.start()
        bot, c = local_token(srv, "bot"), Client(srv)
        for _ in range(25):
            r = c.call("GET", V1 + "/projects", token=bot, headers=[("X-Forwarded-For", "203.0.113.7")])
            self.assertEqual(r.status, 200)
            self.assertFalse(set(QUOTA) & set(r.headers))

    def test_defaults_zero_and_a_typo(self):
        srv = Server(extra_env={"LESTO_REQUIRE_TOKEN": "1", "LESTO_RATE_READ": "plenty", "LESTO_RATE_WRITE": "0",
                                "LESTO_RATE_LIMIT": "maybe"})
        self.addCleanup(srv.cleanup)
        srv.start()
        bot, c = local_token(srv, "bot"), Client(srv)
        r = c.call("GET", V1 + "/projects", token=bot)
        self.assertEqual(quota(r), (1200, 119, 1), "the default read limit, and still on")
        for n in range(35):  # past the default write burst of 30
            r = c.call("POST", V1 + "/projects", {"key": f"CF{n}", "name": "p"}, token=bot)
            self.assertEqual(r.status, 201)
            self.assertEqual(quota(r)[0], 6000, "writes unlimited: only the address bucket counted them")
        log = srv.log()
        self.assertIn("WARNING: LESTO_RATE_READ='plenty' is not a whole number of requests a minute", log)
        self.assertIn("WARNING: LESTO_RATE_LIMIT='maybe' is neither on nor off; the rate limits stay on", log)

    def test_the_default_write_limit(self):
        srv = Server(extra_env={"LESTO_REQUIRE_TOKEN": "1"})
        self.addCleanup(srv.cleanup)
        srv.start()
        r = Client(srv).call("POST", V1 + "/projects", {"key": "DF", "name": "p"}, token=local_token(srv, "bot"))
        self.assertEqual((r.status, quota(r)), (201, (300, 29, 1)))


# ---------------------------------------------------------------- in process: what a refused flood costs

class BadTokenFlood(unittest.TestCase):
    """The address bucket answers before authenticate(): once it is empty, a bad token is not looked up."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.mod = load_server_module(Path(self.tmp.name), LESTO_REQUIRE_TOKEN="1", LESTO_RATE_ADDR="1")
        self.api = self.mod.api_v1
        self.assertIs(self.api.core.RATE_LIMITER, self.mod.RATE_LIMITER, "this module is the one installed")
        self.lookups = []
        original = self.api._lookup
        self.api._lookup = lambda what, read: self.lookups.append(what)  # every credential read goes through here
        self.addCleanup(setattr, self.api, "_lookup", original)

    def headers(self, token):
        h = Message()
        h["Host"] = f"127.0.0.1:{self.mod.PORT}"
        h["Authorization"] = f"Bearer {token}"
        return h

    def test_v1_reads_nothing_once_the_address_is_over_its_limit(self):
        seen = [self.api.handle("GET", "/api/v1/projects", self.headers(f"lesto_bad{n}"), io.BytesIO(), "203.0.113.7")
                for n in range(60)]
        self.assertEqual([o.status for o in seen], [401] * 10 + [429] * 50)
        self.assertEqual(self.lookups, ["token"] * 10, "fifty refused requests, not one database read")
        refused = seen[-1]
        self.assertEqual(json.loads(refused.body)["error"]["code"], "rate_limited")
        self.assertRegex(refused.headers["Retry-After"], r"^[0-9]+$")
        self.assertEqual(refused.headers["RateLimit-Remaining"], "0")
        other = self.api.handle("GET", "/api/v1/projects", self.headers("lesto_bad"), io.BytesIO(), "203.0.113.8")
        self.assertEqual((other.status, len(self.lookups)), (401, 11), "another address is looked up as before")

    def test_the_limiter_itself_has_no_database_and_no_files(self):
        source = (ROOT / "lesto" / "ratelimit.py").read_text(encoding="utf-8")
        imports = {line.split()[1].split(".")[0] for line in source.splitlines()
                   if line.startswith(("import ", "from "))}
        self.assertEqual(imports, {"ipaddress", "math", "threading", "time", "dataclasses"})
        self.assertNotIn("open(", source)


if __name__ == "__main__":
    unittest.main()
