"""Request hardening for cookie sessions (TKT-244; the release plan's §3 items 5, 8 and 13) on throwaway servers.

Already covered where they were built (TKT-243): a cross-site write with a valid cookie, login CSRF and the login
throttle with LESTO_TRUSTED_PROXIES (tests/test_accounts.py), and "no GET changes anything"
(tests/test_api_contract.py, SafeGets). Here:
- a socket read timeout: a client that sends nothing, half a request or half a body loses its connection
- a cap on connections served at once: past it a 503 at once, and the slots of silent clients come back
- Strict-Transport-Security only under an https LESTO_PUBLIC_URL
- Cache-Control: no-store on every API answer, authenticated or not, errors included
- the loud log warning for accounts over plain HTTP off-loopback
"""
import http.client
import json
import os
import shutil
import signal
import socket
import socketserver
import tempfile
import time
import unittest
from unittest import mock

from harness import Server, load_server_module
from test_accounts import FAST, PW, V1, Client, add_user, logged_in
from test_exposure import lan_ip


def raw(srv, data=b"", timeout=10):
    s = socket.create_connection(("127.0.0.1", srv.port), timeout=timeout)
    if data:
        s.sendall(data)
    return s


def closed_within(sock, seconds):
    """Seconds until the server closed the connection (EOF or reset), or None if it is still open."""
    start = time.monotonic()
    sock.settimeout(seconds)
    try:
        while True:
            if not sock.recv(65536):
                return time.monotonic() - start
    except ConnectionError:
        return time.monotonic() - start
    except TimeoutError:
        return None


class SlowClients(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env={**FAST, "LESTO_REQUEST_TIMEOUT_SECONDS": "1"}).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.cleanup()

    def test_a_silent_or_half_sent_request_is_dropped(self):
        body = json.dumps({"key": "SL", "name": "slow"}).encode()
        head = (f"POST {V1}/projects HTTP/1.1\r\nHost: 127.0.0.1:{self.srv.port}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n\r\n").encode()
        cases = {"nothing sent": b"", "half a request line": b"GET /api/v1/hea",
                 "headers never finished": f"GET {V1}/health HTTP/1.1\r\nHost: 127.0.0.1:{self.srv.port}\r\n".encode(),
                 "half a v1 body": head + body[:5],
                 "half a legacy body": head.replace(V1.encode(), b"/api") + body[:5]}
        socks = {name: raw(self.srv, data) for name, data in cases.items()}
        try:
            for name, s in socks.items():
                with self.subTest(case=name):
                    took = closed_within(s, 6)
                    self.assertIsNotNone(took, "the server still holds the connection")
        finally:
            for s in socks.values():
                s.close()
        self.assertNotIn("SL", [p["key"] for p in self.srv.get("/api/projects")], "half a body created nothing")
        self.assertNotIn("Traceback", self.srv.log())
        self.assertNotIn("internal error", self.srv.log())
        self.assertTrue(self.srv.get("/api/health")["ok"], "and the server serves on")

    def test_a_request_within_the_timeout_is_served(self):
        body = json.dumps({"key": "OK", "name": "in time"}).encode()
        s = raw(self.srv, (f"POST {V1}/projects HTTP/1.1\r\nHost: 127.0.0.1:{self.srv.port}\r\n"
                           f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode()
                + body[:5])
        try:
            time.sleep(0.4)
            s.sendall(body[5:])
            s.settimeout(10)
            answer = b""
            while chunk := s.recv(65536):
                answer += chunk
        finally:
            s.close()
        self.assertTrue(answer.startswith(b"HTTP/1.0 201") or answer.startswith(b"HTTP/1.1 201"), answer[:80])


class ConnectionCap(unittest.TestCase):
    def test_past_the_cap_a_503_and_silent_clients_give_their_slots_back(self):
        srv = Server(extra_env={**FAST, "LESTO_MAX_CONNECTIONS": "3", "LESTO_REQUEST_TIMEOUT_SECONDS": "2"})
        self.addCleanup(srv.cleanup)
        srv.start()
        idle = [raw(srv) for _ in range(3)]   # three clients that say nothing: every slot is taken
        try:
            time.sleep(0.3)
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
            conn.request("GET", "/api/health")
            r = conn.getresponse()
            body = r.read()
            self.assertEqual((r.status, r.getheader("Retry-After")), (503, "1"))
            self.assertEqual(json.loads(body), {"error": "unavailable: too many connections"})
            conn.close()
            self.assertIn("too many connections: 3 are being served (LESTO_MAX_CONNECTIONS)", srv.log())
            for s in idle:
                self.assertIsNotNone(closed_within(s, 6), "a silent client is dropped after the timeout")
        finally:
            for s in idle:
                s.close()
        deadline = time.monotonic() + 5
        while True:   # the slots are free again
            status = srv.request("GET", "/api/health")[0]
            if status == 200 or time.monotonic() > deadline:
                break
            time.sleep(0.1)
        self.assertEqual(status, 200)
        for _ in range(20):   # sequential requests never pile up: each gives its slot back
            self.assertEqual(srv.request("GET", "/api/health")[0], 200)

    def test_the_default_cap_is_not_in_the_way(self):
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        socks = [raw(srv) for _ in range(40)]
        try:
            self.assertEqual(srv.request("GET", "/api/health")[0], 200)
        finally:
            for s in socks:
                s.close()

    def test_a_burst_waits_in_the_listen_queue_while_the_accept_loop_is_busy(self):
        """TKT-266: with the stdlib's listen backlog of 5, macOS reset every connection past the first few that
        arrived faster than the accept loop took them (Linux left them waiting for a retransmit). The loop is
        frozen here, so nothing depends on how fast it is: all 40 must connect, then be answered."""
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        pid = srv.proc.pid
        os.kill(pid, signal.SIGSTOP)
        self.addCleanup(os.kill, pid, signal.SIGCONT)   # runs before srv.cleanup: a stopped server ignores SIGTERM
        get = f"GET /api/health HTTP/1.0\r\nHost: 127.0.0.1:{srv.port}\r\n\r\n".encode()
        socks = []
        try:
            for _ in range(40):
                socks.append(raw(srv, get, timeout=5))
            os.kill(pid, signal.SIGCONT)
            for s in socks:
                s.settimeout(10)
                self.assertEqual(s.recv(12), b"HTTP/1.0 200")
        finally:
            for s in socks:
                s.close()


class StopWhileAccepting(unittest.TestCase):
    """TKT-267: SIGTERM raises KeyboardInterrupt wherever the accept loop is, often inside Thread.start() right after a
    request. The cap's `except` then gave back a slot the request's thread had already returned, the ValueError took the
    interrupt's place, socketserver logged it and the server went on serving: the stop was lost."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.mod = load_server_module(tmp)
        self.httpd = self.mod.BoundedServer(("127.0.0.1", 0), self.mod.Handler)
        self.addCleanup(self.httpd.server_close)

    def accept_one(self, start):
        """Serve one connection with `start` as what ThreadingHTTPServer does to start its thread."""
        with mock.patch.object(socketserver.ThreadingMixIn, "process_request", start), \
                socket.create_connection(self.httpd.server_address, timeout=10) as client:
            client.shutdown(socket.SHUT_WR)   # an empty request: its thread has nothing to wait for
            self.httpd.handle_request()

    def test_an_interrupt_after_the_thread_finished_still_stops_the_server(self):
        def start(server, request, client_address):
            server.process_request_thread(request, client_address)   # the thread has run and freed its slot
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.accept_one(start)

    def test_a_thread_that_cannot_start_gives_its_slot_back(self):
        def start(server, request, client_address):
            raise RuntimeError("can't start new thread")

        with mock.patch.object(self.httpd, "handle_error"):
            for _ in range(self.mod.MAX_CONNECTIONS + 1):
                self.accept_one(start)
        self.assertEqual(self.httpd.refused, 0)


class Headers(unittest.TestCase):
    def server(self, **env):
        srv = Server(extra_env={**FAST, **env})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        return srv

    PATHS = (V1 + "/me", V1 + "/projects", V1 + "/users", V1 + "/health", V1 + "/no-such-route", "/api/projects",
             "/api/export", "/api/health", "/")

    def test_hsts_only_under_an_https_public_url(self):
        plain = self.server()
        c = logged_in(plain, "alice")
        for path in self.PATHS:
            with self.subTest(path=path, https=False):
                self.assertNotIn("strict-transport-security", c.call("GET", path).headers)
        secure = self.server(LESTO_PUBLIC_URL="https://board.example")
        c = logged_in(secure, "alice")
        for client in (c, Client(secure)):   # with a session and without: errors and 401s too
            for path in self.PATHS:
                with self.subTest(path=path, https=True, session=client is c):
                    r = client.call("GET", path)
                    self.assertEqual(r.headers.get("strict-transport-security"), "max-age=31536000")
        r = c.call("POST", V1 + "/projects", {"key": "HS", "name": "x"})
        self.assertEqual((r.status, r.headers.get("strict-transport-security")), (201, "max-age=31536000"))

    def test_no_store_on_every_api_answer(self):
        srv = self.server()
        admin = logged_in(srv, "alice")
        token = admin.call("POST", V1 + "/tokens", {"name": "hdr", "scope": "admin"}).body["secret"]
        anonymous = Client(srv)
        calls = [(admin, "GET", p, None, {}) for p in self.PATHS]
        calls += [(anonymous, "GET", p, None, {"token": token}) for p in self.PATHS]
        calls += [(anonymous, "GET", p, None, {}) for p in self.PATHS]   # 401s must not be cached either
        calls += [(admin, "POST", V1 + "/projects", {"key": "NS", "name": "x"}, {}),
                  (admin, "POST", "/api/projects", {"key": "NT", "name": "x"}, {}),
                  (admin, "PATCH", V1 + "/users/nobody", {}, {}),
                  (anonymous, "POST", V1 + "/session", {"username": "alice", "password": PW}, {}),
                  (anonymous, "POST", V1 + "/session", {"username": "alice", "password": "wrong password"}, {}),
                  (admin, "DELETE", V1 + "/session", None, {})]
        for client, method, path, body, kw in calls:
            with self.subTest(method=method, path=path, token=bool(kw), session=client is admin):
                r = client.call(method, path, body, **kw)
                self.assertEqual(r.headers.get("cache-control"), "no-store", r.status)
                self.assertEqual(r.headers.get("x-content-type-options"), "nosniff")


class PlainHttpWarning(unittest.TestCase):
    def test_loud_off_loopback_without_https_and_quiet_otherwise(self):
        marker = "reachable from your network over plain HTTP"
        ip = lan_ip()
        if ip is None:
            self.skipTest("this machine has no non-loopback IPv4 address")
        cases = [({"LESTO_HOST": ip, "LESTO_ALLOW_REMOTE": "1", "LESTO_ALLOWED_HOSTS": ip}, True),
                 ({"LESTO_HOST": ip, "LESTO_ALLOW_REMOTE": "1", "LESTO_ALLOWED_HOSTS": ip,
                   "LESTO_PUBLIC_URL": "https://board.example"}, False),
                 ({"LESTO_AUTH": "accounts"}, False)]   # loopback: a TLS proxy or the tailnet is in front
        for env, loud in cases:
            with self.subTest(env=sorted(env)):
                srv = Server(extra_env={**FAST, **env})
                self.addCleanup(srv.cleanup)
                srv.proc = srv.spawn()
                deadline = time.monotonic() + 15
                while "auth: " not in srv.log() and time.monotonic() < deadline:
                    time.sleep(0.1)
                log = srv.log()
                self.assertEqual(marker in log, loud, log)
                if loud:
                    block = [ln for ln in log.splitlines() if "WARNING: " + "!" * 72 in ln]
                    self.assertEqual(len(block), 2, "a block that is hard to miss")
                    self.assertIn("LESTO_PUBLIC_URL=https://", log)
                srv.kill()


if __name__ == "__main__":
    unittest.main()
