"""Public URL mode (TKT-296, ADR-0017 §6 amendment): an instance whose LESTO_PUBLIC_URL names a public address fails
closed from its first start, before any user exists.

- lesto/publicurl.py by itself: which addresses count as loopback, tailnet (*.ts.net), public, unreadable
- a public name and no user: 401 on every API call, the login answers "no accounts yet", health shows no detail
- LESTO_AUTH=none with a public name: the server refuses to start, before the bind
- a *.ts.net name (the owner's live board) and a loopback name keep the token-free mode they had
- the public host joins the Host allow-list by itself; the *.ts.net default is dropped for a public name
- the startup report line and the warnings, in server.log and in health's `warnings`
The wizard's question is in tests/test_setup_wizard.py; the banner line in tests/test_ui_logic.py.
"""
import http.client
import ipaddress
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

from harness import PYTHON, ROOT, Server, assert_safe, free_port, load_server_module
from test_accounts import FAST, PW, V1, Client, add_user, logged_in

sys.path.insert(0, str(ROOT))
from lesto import publicurl  # noqa: E402

PUBLIC = "https://lesto.example.com"
TAILNET = "https://board.tail0a1b2c.ts.net"   # the shape of the live board's own name
NO_ACCOUNTS = "this server has no user accounts yet"


def own(warnings):
    """Health's warnings without the one every server of this file has because it runs with the fast-hash test
    seam (TKT-330: LESTO_TEST_SEAMS is reported, last in the list; tests/test_public_hardening.py tests that)."""
    return [w for w in warnings if not w.startswith("LESTO_TEST_SEAMS is set")]


def own_log_warnings(srv):
    """The log's WARNING lines, without the test seam's (see own)."""
    return [line for line in srv.log().splitlines() if "WARNING" in line and "LESTO_TEST_SEAMS is set" not in line]


def raw(srv, method, path, host=None, origin=None, body=None):
    """(status, parsed body) of a request without credentials, with the Host (and Origin) a proxy would forward."""
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
    try:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if host:
            headers["Host"] = host
        if origin:
            headers["Origin"] = origin
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        r = conn.getresponse()
        data = r.read()
        parsed = json.loads(data) if r.getheader("Content-Type", "").startswith("application/json") else data
        return r.status, parsed
    finally:
        conn.close()


class Kinds(unittest.TestCase):
    def test_which_addresses_are_loopback_tailnet_public_or_unreadable(self):
        cases = {
            "": "none", "   ": "none",
            "http://localhost:7777": "loopback", "http://127.0.0.1:7777/": "loopback", "http://[::1]:7777": "loopback",
            "http://board.localhost": "loopback", "https://127.8.9.1": "loopback",
            TAILNET: "tailnet", "https://BOARD.Tail0A1B2C.TS.NET/": "tailnet", "http://box.ts.net.": "tailnet",
            PUBLIC: "public", "http://lesto.example.com:8080/board": "public", "https://192.168.1.20": "public",
            "https://10.0.0.5:8443": "public", "https://nas.local": "public", "https://lesto.lan": "public",
            "https://ts.net": "public",                      # the bare domain is not a tailnet device
            "https://evil-ts.net": "public", "https://x.ts.net.example.com": "public",
            "https://localhost.example.com": "public",       # only the literal name is loopback, never a lookalike
            "https://[2001:db8::1]": "public",
            "lesto.example.com": "unreadable", "ftp://lesto.example.com": "unreadable", "https://": "unreadable",
            "https://lesto.example.com:port": "unreadable", "HTTPS://lesto.example.com": "unreadable",
            "https://a b.example": "unreadable",
        }
        for value, kind in cases.items():
            with self.subTest(value=value):
                self.assertEqual(publicurl.kind(value), kind)

    def test_a_name_is_never_resolved(self):
        """A server's own public name often resolves to 127.0.0.1 on that server (/etc/hosts): looking it up would
        turn exactly the instance that needs accounts token-free."""
        source = (ROOT / "lesto" / "publicurl.py").read_text()
        for word in ("socket", "getaddrinfo", "gethostby"):
            self.assertNotIn(word, source.split('"""', 2)[2])
        self.assertFalse(publicurl.literal_loopback("localhost.example.com"))

    def test_parse_gives_the_url_scheme_host_and_port(self):
        self.assertEqual(publicurl.parse(" https://Lesto.Example.com:8443/board/ "),
                         ("https://Lesto.Example.com:8443/board", "https", "lesto.example.com", 8443))
        self.assertEqual(publicurl.parse("http://[::1]:7777")[2:], ("::1", 7777))
        self.assertIsNone(publicurl.parse("lesto.example.com"))

    def test_the_wizards_no_user_note_does_not_promise_an_open_board(self):
        """TKT-257's note said "the board and the API work without a login", which is false with a public name."""
        import types
        from pathlib import Path
        from lesto import first_admin
        with tempfile.TemporaryDirectory(prefix="lesto-note-") as tmp:   # TKT-335: the note follows config.env
            config = Path(tmp) / "config.env"
            layout = types.SimpleNamespace(config=config)
            for text, want in (("LESTO_PUBLIC_URL=https://lesto.example.com\n", "answers nothing but its login page"),
                               ("LESTO_AUTH=accounts\n", "answers nothing but its login page"),
                               ("LESTO_PORT=7700\n", "works on this machine without a login"),
                               (None, "a server whose settings require accounts")):
                with self.subTest(text=text):
                    if text is None:
                        config.unlink()      # no settings to read: say both, claim neither
                    else:
                        config.write_text(text)
                    note = first_admin.no_user_note(layout)
                    self.assertNotIn("the board and the API work without a login", note)
                    self.assertIn("No user exists yet", note)
                    self.assertIn(want, note)
                    self.assertIn(first_admin.STEP_COMMAND, note)

    def test_broad_proxies(self):
        nets = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "::1/128", "10.0.0.5/32", "10.1.2.0/24", "10.0.0.0/8",
                                                  "0.0.0.0/0", "192.168.0.0/23", "fd00::/64", "fd00::/48")]
        self.assertEqual(publicurl.broad_proxies(nets), ["10.0.0.0/8", "0.0.0.0/0", "192.168.0.0/23", "fd00::/48"])


class Settings(unittest.TestCase):
    """What the settings make of the instance, read from the server module without starting it. This table is the
    statement of record for "which settings make an instance fail closed"."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-public-url-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def module(self, **env):
        return load_server_module(self.tmp, **env)

    def test_which_settings_require_accounts_before_the_first_user(self):
        cases = [
            # (settings, accounts required by configuration, refuses to start)
            ({}, False, False),
            ({"LESTO_PUBLIC_URL": TAILNET}, False, False),                        # the owner's live board
            ({"LESTO_PUBLIC_URL": TAILNET, "LESTO_AUTH": "none"}, False, False),
            ({"LESTO_PUBLIC_URL": "http://box.tail0a1b2c.ts.net"}, False, False),
            ({"LESTO_PUBLIC_URL": "http://localhost:7777"}, False, False),
            ({"LESTO_PUBLIC_URL": "http://127.0.0.1:7777", "LESTO_AUTH": "none"}, False, False),
            ({"LESTO_PUBLIC_URL": PUBLIC}, True, False),
            ({"LESTO_PUBLIC_URL": "http://lesto.example.com"}, True, False),      # http is no way out
            ({"LESTO_PUBLIC_URL": "https://192.168.1.20"}, True, False),
            ({"LESTO_PUBLIC_URL": "https://nas.local"}, True, False),
            ({"LESTO_PUBLIC_URL": PUBLIC, "LESTO_AUTH": "accounts"}, True, False),
            ({"LESTO_PUBLIC_URL": PUBLIC, "LESTO_AUTH": "none"}, True, True),
            ({"LESTO_PUBLIC_URL": "lesto.example.com"}, True, False),             # unreadable: treated as public
            ({"LESTO_PUBLIC_URL": "lesto.example.com", "LESTO_AUTH": "none"}, True, True),
            ({"LESTO_PUBLIC_URL": TAILNET, "LESTO_AUTH": "accounts"}, True, False),   # as before this ticket
            ({"LESTO_PUBLIC_URL": TAILNET, "LESTO_REQUIRE_TOKEN": "1"}, True, False),  # as before this ticket
        ]
        for env, required, refuses in cases:
            with self.subTest(env=env):
                mod = self.module(**env)
                self.assertEqual(mod.TOKENS_REQUIRED, required)
                self.assertEqual(mod.PUBLIC_NAME_REFUSAL is not None, refuses)

    def test_the_old_baton_name_of_the_setting_counts_too(self):
        self.assertTrue(self.module(BATON_PUBLIC_URL=PUBLIC).TOKENS_REQUIRED)

    def test_allowed_hosts(self):
        mod = self.module(LESTO_PUBLIC_URL="https://Lesto.Example.com:8443/board")
        self.assertIn("lesto.example.com", mod.ALLOWED_HOSTS)
        self.assertNotIn("*.ts.net", mod.ALLOWED_HOSTS, "a public name drops the tailnet default")
        for host, ok in [("lesto.example.com", True), ("LESTO.example.com:8443", True), ("lesto.example.com.", True),
                         ("localhost", True), ("127.0.0.1:7777", True), ("www.lesto.example.com", False),
                         ("example.com", False), ("box.tail0a1b2c.ts.net", False), ("evil.example", False)]:
            with self.subTest(host=host):
                self.assertEqual(mod.host_allowed(host), ok)
        tailnet = self.module(LESTO_PUBLIC_URL=TAILNET)
        self.assertIn("*.ts.net", tailnet.ALLOWED_HOSTS, "a tailnet name keeps the default")
        self.assertTrue(tailnet.host_allowed("board.tail0a1b2c.ts.net"))
        self.assertIn("*.ts.net", self.module().ALLOWED_HOSTS)
        self.assertIn("*.ts.net", self.module(LESTO_PUBLIC_URL="http://localhost:7777").ALLOWED_HOSTS)
        self.assertIn("*.ts.net", self.module(LESTO_PUBLIC_URL="lesto.example.com").ALLOWED_HOSTS,
                      "an unreadable value names no host, so the list is as without it")

    def test_an_explicit_allow_list_is_used_as_written(self):
        mod = self.module(LESTO_PUBLIC_URL=PUBLIC, LESTO_ALLOWED_HOSTS="*.ts.net, other.example")
        for host, ok in [("lesto.example.com", True), ("box.tail0a1b2c.ts.net", True), ("other.example", True),
                         ("evil.example", False)]:
            with self.subTest(host=host):
                self.assertEqual(mod.host_allowed(host), ok)
        strict = self.module(LESTO_PUBLIC_URL=TAILNET, LESTO_ALLOWED_HOSTS="other.example")
        self.assertTrue(strict.host_allowed("board.tail0a1b2c.ts.net"), "the public host itself is always answered")
        self.assertFalse(strict.host_allowed("box.tail0a1b2c.ts.net"))

    def test_warnings(self):
        https = "is not https"
        no_url = "LESTO_PUBLIC_URL is not set"
        broad = "LESTO_TRUSTED_PROXIES trusts"
        cases = [
            ({}, []),
            ({"LESTO_PUBLIC_URL": PUBLIC}, []),
            ({"LESTO_PUBLIC_URL": TAILNET}, []),
            ({"LESTO_PUBLIC_URL": "http://localhost:7777"}, []),
            ({"LESTO_PUBLIC_URL": "http://lesto.example.com"}, [https]),
            ({"LESTO_PUBLIC_URL": "http://box.tail0a1b2c.ts.net"}, [https]),
            ({"LESTO_HOST": "0.0.0.0", "LESTO_ALLOW_REMOTE": "1"}, [no_url]),
            ({"LESTO_HOST": "0.0.0.0", "LESTO_ALLOW_REMOTE": "1", "LESTO_PUBLIC_URL": PUBLIC}, []),
            ({"LESTO_TRUSTED_PROXIES": "127.0.0.1, 10.0.0.5, 10.1.2.0/24"}, []),
            ({"LESTO_TRUSTED_PROXIES": "10.0.0.0/8"}, [broad]),
            ({"LESTO_TRUSTED_PROXIES": "0.0.0.0/0", "LESTO_PUBLIC_URL": "http://lesto.example.com"}, [https, broad]),
        ]
        for env, expected in cases:
            with self.subTest(env=env):
                mod = self.module(**env)
                found = mod.public_warnings()
                self.assertEqual(len(found), len(expected), found)
                for text, part in zip(found, expected):
                    self.assertIn(part, text)
                self.assertEqual(mod.health(None, None, {}, {})["warnings"], found)
                for text in found:
                    self.assertIn(text, mod.config_warnings(), "the startup log gets the same lines")

    def test_an_unreadable_value_says_what_it_does(self):
        mod = self.module(LESTO_PUBLIC_URL="lesto.example.com")
        self.assertTrue(any("not an http(s) URL" in w and "a login or a token is required" in w
                            for w in mod.config_warnings()))
        self.assertIsNone(mod.PUBLIC_URL)

    def test_the_report_line(self):
        line = self.module(LESTO_PUBLIC_URL=PUBLIC, LESTO_TRUSTED_PROXIES="10.0.0.5").access_line()
        for part in ("access: public URL https://lesto.example.com (https, public)", "bind 127.0.0.1:",
                     "auth accounts", "allowed hosts ", "lesto.example.com", "trusted proxies 10.0.0.5/32"):
            self.assertIn(part, line)
        self.assertNotIn("\n", line)
        line = self.module(LESTO_PUBLIC_URL=TAILNET).access_line()
        self.assertIn("(https, tailnet)", line)
        self.assertIn("auth none until the first user exists", line)
        self.assertIn("*.ts.net", line)
        self.assertIn("public URL not set", self.module().access_line())


class PublicNameFailsClosed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": PUBLIC})
        cls.addClassCleanup(cls.srv.cleanup)
        cls.srv.start()

    def test_1_nothing_is_open_before_the_first_user(self):
        """As a proxy on this machine delivers it: from 127.0.0.1, with the public name in Host."""
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM users")[0][0], 0)
        reads = ["/api/projects", "/api/export", "/api/activity", "/api/backups", V1 + "/projects",
                 V1 + "/me", V1 + "/users", V1 + "/tokens", V1 + "/events", V1 + "/export", V1 + "/workflows"]
        for host in (None, "lesto.example.com"):
            for path in reads:
                with self.subTest(path=path, host=host):
                    self.assertEqual(raw(self.srv, "GET", path, host)[0], 401)
            writes = [("POST", "/api/projects", {"key": "PX", "name": "x"}),
                      ("POST", V1 + "/projects", {"key": "PY", "name": "y"}),
                      ("POST", V1 + "/users", {"username": "eve", "password": PW, "role": "admin"}),
                      ("POST", V1 + "/tokens", {"name": "t", "scope": "admin"})]
            for method, path, body in writes:
                with self.subTest(path=path, host=host, method=method):
                    self.assertEqual(raw(self.srv, method, path, host, body=body)[0], 401)
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM projects")[0][0], 0)
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM users")[0][0], 0, "no first admin over the web")
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM tokens")[0][0], 0)

    def test_1b_the_routes_that_never_need_a_login_show_nothing_of_the_board(self):
        """meta, health, versions and the API description are open in accounts mode too (ADR-0009 §11)."""
        for path in ("/api/meta", V1 + "/meta", "/api", V1 + "/openapi.json"):
            with self.subTest(path=path):
                self.assertEqual(raw(self.srv, "GET", path, "lesto.example.com")[0], 200)

    def test_2_the_login_says_there_are_no_accounts_yet_and_health_shows_no_detail(self):
        status, body = raw(self.srv, "POST", V1 + "/session", "lesto.example.com", PUBLIC,
                           {"username": "admin", "password": PW})
        self.assertEqual(status, 409, body)
        self.assertIn(NO_ACCOUNTS, body["error"]["message"])
        self.assertIn("lesto user add NAME --admin --local", body["error"]["message"])
        for path in (V1 + "/health", "/api/health"):
            status, body = raw(self.srv, "GET", path, "lesto.example.com")
            self.assertEqual((status, sorted(body)), (200, ["build", "ok", "version"]), path)

    def test_3_the_board_page_is_only_the_shell(self):
        """The page itself is static and holds no data (as in accounts mode since TKT-245); everything it would show
        comes from the calls above."""
        for path in ("/", "/login"):
            status, body = raw(self.srv, "GET", path, "lesto.example.com")
            self.assertEqual(status, 200)
            self.assertIn(b"<html", body.lower())

    def test_4_the_log_says_why_and_reports_the_access_line(self):
        log = self.srv.log()
        self.assertIn("auth: a login or a token is required (LESTO_PUBLIC_URL is a public address)", log)
        self.assertIn("access: public URL https://lesto.example.com (https, public)", log)
        self.assertNotIn("token-free mode", log)

    def test_5_host_allow_list(self):
        for host, code in [("lesto.example.com", 200), ("lesto.example.com:443", 200), ("other.example.com", 403),
                           ("box.tail0a1b2c.ts.net", 403)]:
            with self.subTest(host=host):
                self.assertEqual(raw(self.srv, "GET", V1 + "/health", host)[0], code)
                self.assertEqual(raw(self.srv, "GET", "/api/health", host)[0], code)
        status, _ = raw(self.srv, "POST", V1 + "/session", "lesto.example.com", "https://evil.example",
                        {"username": "admin", "password": PW})
        self.assertEqual(status, 403, "another site's Origin")

    def test_6_the_first_admin_made_at_the_terminal_can_sign_in(self):
        add_user(self.srv, "alice", "--admin")
        c = logged_in(self.srv, "alice")
        self.assertEqual(c.call("GET", V1 + "/projects").status, 200)
        health = c.call("GET", V1 + "/health").body
        self.assertEqual(own(health["warnings"]), [])
        self.assertEqual(Client(self.srv).call("GET", V1 + "/projects").status, 401)


class RefusesAuthNone(unittest.TestCase):
    def test_auth_none_with_a_public_name_stops_before_the_bind(self):
        for url in (PUBLIC, "lesto.example.com"):
            with self.subTest(url=url):
                srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": url, "LESTO_AUTH": "none",
                                        "LESTO_FAILURE_BACKOFF_SECONDS": "0.2"})
                self.addCleanup(srv.cleanup)
                proc = srv.spawn()
                self.assertEqual(proc.wait(timeout=60), 2, srv.log())
                log = srv.log()
                self.assertIn("refusing to start: LESTO_AUTH=none together with LESTO_PUBLIC_URL=", log)
                self.assertIn("lesto user add NAME --admin --local", log)
                self.assertNotIn("running at", log)
                self.assertFalse(srv.db.exists(), "it stopped before touching the database")
                self.assertFalse((srv.dir / "lesto.lock").exists(), "and before the instance lock")


class TailnetAndLoopbackStayAsTheyWere(unittest.TestCase):
    """The owner's live board has LESTO_PUBLIC_URL=https://<machine>.<tailnet>.ts.net and no LESTO_AUTH."""

    def check_token_free(self, srv, host):
        self.assertIn("auth: token-free mode", srv.log())
        self.assertEqual(raw(srv, "GET", "/", host)[0], 200)
        self.assertEqual(raw(srv, "GET", V1 + "/projects", host)[0], 200)
        scheme = "https" if host.endswith(".ts.net") else "http"
        status, body = raw(srv, "POST", V1 + "/projects", host, f"{scheme}://{host}", {"key": "TS", "name": "t"})
        self.assertEqual(status, 201, body)
        status, body = raw(srv, "POST", "/api/projects/TS/tickets", host, f"{scheme}://{host}", {"title": "works"})
        self.assertEqual(status, 201, body)
        status, health = raw(srv, "GET", V1 + "/health", host)
        self.assertEqual((status, own(health["warnings"]), health["exposed"]), (200, [], False))
        self.assertEqual(raw(srv, "GET", V1 + "/me", host)[1]["principal"], "local")

    def test_a_ts_net_name_is_token_free_until_the_first_user_as_before(self):
        srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": TAILNET})
        self.addCleanup(srv.cleanup)
        srv.start()
        self.check_token_free(srv, "board.tail0a1b2c.ts.net")
        self.assertIn("(https, tailnet)", srv.log())
        self.assertEqual(own_log_warnings(srv), [])
        self.assertEqual(raw(srv, "GET", V1 + "/health", "other.tail0a1b2c.ts.net")[0], 200, "*.ts.net default kept")
        self.assertEqual(raw(srv, "GET", V1 + "/health", "lesto.example.com")[0], 403)
        # and the first user ends it, as before (ADR-0017 §6)
        add_user(srv, "alice", "--admin")
        self.assertEqual(raw(srv, "GET", V1 + "/projects", "board.tail0a1b2c.ts.net")[0], 401)
        c = logged_in(srv, "alice")
        self.assertEqual(c.call("GET", V1 + "/projects").status, 200)

    def test_a_ts_net_name_with_users_restarts_into_accounts_as_before(self):
        srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": TAILNET})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        token = logged_in(srv, "alice").call("POST", V1 + "/tokens", {"name": "agents", "scope": "admin"}).body["secret"]
        srv.stop()
        srv.token = token   # the harness's health poll, like the board's agents, now needs it
        srv.start()
        self.assertEqual(raw(srv, "GET", V1 + "/projects", "board.tail0a1b2c.ts.net")[0], 401)
        self.assertEqual(Client(srv).call("GET", V1 + "/projects", token=token).status, 200)
        self.assertEqual(logged_in(srv, "alice").call("GET", V1 + "/projects").status, 200)

    def test_auth_none_with_a_ts_net_name_still_starts(self):
        srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": TAILNET, "LESTO_AUTH": "none"})
        self.addCleanup(srv.cleanup)
        srv.start()
        self.check_token_free(srv, "board.tail0a1b2c.ts.net")

    def test_a_loopback_name_is_token_free_as_before(self):
        port = free_port()
        srv = Server(port=port, extra_env={**FAST, "LESTO_PUBLIC_URL": f"http://localhost:{port}"})
        self.addCleanup(srv.cleanup)
        srv.start()
        self.check_token_free(srv, f"localhost:{port}")
        self.assertIn("(http, loopback)", srv.log())
        self.assertEqual(own_log_warnings(srv), [])


class WarningsAtStartup(unittest.TestCase):
    def test_plain_http_and_a_broad_proxy_network_are_logged_and_in_health(self):
        srv = Server(extra_env={**FAST, "LESTO_PUBLIC_URL": "http://lesto.example.com",
                                "LESTO_TRUSTED_PROXIES": "127.0.0.1,10.0.0.0/8"})
        self.addCleanup(srv.cleanup)
        srv.start()
        log = srv.log()
        self.assertIn("WARNING: LESTO_PUBLIC_URL (http://lesto.example.com) is not https", log)
        self.assertIn("WARNING: LESTO_TRUSTED_PROXIES trusts 10.0.0.0/8", log)
        self.assertIn("access: public URL http://lesto.example.com (http, public)", log)
        self.assertNotIn("warnings", raw(srv, "GET", V1 + "/health")[1], "not for a visitor without a login")
        add_user(srv, "alice", "--admin")
        c = logged_in(srv, "alice")
        for path in (V1 + "/health", "/api/health"):
            warnings = own(c.call("GET", path).body["warnings"])
            self.assertEqual(len(warnings), 2, warnings)
            self.assertIn("is not https", warnings[0])
            self.assertIn("10.0.0.0/8", warnings[1])

    def test_a_network_bind_without_a_public_url(self):
        srv = Server(extra_env={**FAST, "LESTO_HOST": "0.0.0.0", "LESTO_ALLOW_REMOTE": "1"})
        self.addCleanup(srv.cleanup)
        srv.proc = srv.spawn()
        deadline = time.monotonic() + 30
        while "access: " not in srv.log() and time.monotonic() < deadline:
            time.sleep(0.1)
        log = srv.log()
        srv.kill()
        self.assertIn("reachable from the network, and LESTO_PUBLIC_URL is not set", log)
        self.assertIn("access: public URL not set; bind 0.0.0.0:", log)


# --------------------------------------------------------------------------- a settings file that is missing (TKT-340)

MISSING_LINE = "no settings file at {}: accounts are required until `sudo lesto setup` has written one"
MISSING_CODE = "settings_file_missing"


def with_settings_file(extra=None, text=None, name="config.env"):
    """A throwaway server as a service definition starts it: LESTO_CONFIG_FILE names a file outside the data
    dir. `text` None: the file is not there. Returns (server, the file's path)."""
    srv = Server()
    etc = srv.dir / "etc"
    etc.mkdir()
    config = (etc / name).resolve()
    if text is not None:
        config.write_text(text)
    srv.extra_env = {**FAST, "LESTO_CONFIG_FILE": str(config), **(extra or {})}
    return srv, config


def proxy_1_1(srv, path, host=None):
    """The status of a request as nginx with `proxy_http_version 1.1` and no proxy_set_header delivers it, byte for
    byte: HTTP/1.1 from 127.0.0.1, Host the upstream's own address, no forwarding header. Nothing in it tells a
    proxy from a local program, which is why the server cannot be open here."""
    host = host or f"127.0.0.1:{srv.port}"
    with socket.create_connection(("127.0.0.1", srv.port), timeout=30) as sock:
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        with sock.makefile("rb") as answer:
            return int(answer.readline().split()[1])


class MissingSettingsFileSettings(unittest.TestCase):
    """The rule, read from the server module: accounts are required when the REAL environment names a settings
    file that is not there and says nothing about access. Everything else is as it was."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-missing-config-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.missing = str(self.tmp / "etc" / "config.env")
        (self.tmp / "etc").mkdir()
        self.there = self.tmp / "etc" / "there.env"
        self.there.write_text("LESTO_STUCK_DAYS=5\n")

    def mode(self, **env):
        mod = load_server_module(self.tmp, **env)
        return mod.CONFIG_MISSING, mod.TOKENS_REQUIRED, mod.AUTH_SETTING

    def test_a_named_file_that_is_missing_requires_accounts(self):
        closed = (True, True, "accounts")
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing), closed)
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing, LESTO_AUTH=""), closed, "an empty value is unset")
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing, LESTO_AUTH="accounts"), closed)
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing, LESTO_REQUIRE_TOKEN="1"), closed)
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing, LESTO_PUBLIC_URL=TAILNET), closed)
        # the older names of the variable name a settings file too
        self.assertEqual(self.mode(BATON_CONFIG_FILE=self.missing), closed)
        self.assertEqual(self.mode(TICKETING_CONFIG_FILE=self.missing), closed)
        # not a file (a directory, a dangling link): the loader reads nothing from it either
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=str(self.tmp / "etc")), closed)
        (self.tmp / "etc" / "link.env").symlink_to(self.tmp / "etc" / "gone.env")
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=str(self.tmp / "etc" / "link.env")), closed)

    def test_the_newest_prefix_names_the_file(self):
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=str(self.there), BATON_CONFIG_FILE=self.missing),
                         (False, False, ""))
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing, BATON_CONFIG_FILE=str(self.there)),
                         (True, True, "accounts"))

    def test_auth_none_in_the_environment_is_the_operators_word(self):
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing, LESTO_AUTH="none"), (True, False, "none"))
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=self.missing, BATON_AUTH="none"), (True, False, "none"))
        mod = load_server_module(self.tmp, LESTO_CONFIG_FILE=self.missing, LESTO_AUTH="none")
        self.assertEqual((mod.missing_config_findings(), mod.health_findings()), ([], []))
        # and the refusal of TKT-296 still holds: none with a public name does not start
        mod = load_server_module(self.tmp, LESTO_CONFIG_FILE=self.missing, LESTO_AUTH="none", LESTO_PUBLIC_URL=PUBLIC)
        self.assertIsNotNone(mod.PUBLIC_NAME_REFUSAL)
        self.assertIsNone(load_server_module(self.tmp, LESTO_CONFIG_FILE=self.missing,
                                             LESTO_PUBLIC_URL=PUBLIC).PUBLIC_NAME_REFUSAL)

    def test_a_file_that_exists_is_never_touched_by_the_rule(self):
        """The 0.6.x service install: its config.env exists, with or without an access line. As open as it was."""
        for text, expected in (("", (False, False, "")), ("LESTO_STUCK_DAYS=5\n", (False, False, "")),
                               ("LESTO_AUTH=none\n", (False, False, "none")),
                               ("LESTO_AUTH=\n", (False, False, "")),
                               ("LESTO_AUTH=accounts\n", (False, True, "accounts")),
                               ("LESTO_REQUIRE_TOKEN=1\n", (False, True, ""))):
            with self.subTest(text=text):
                self.there.write_text(text)
                self.assertEqual(self.mode(LESTO_CONFIG_FILE=str(self.there)), expected)

    def test_no_named_file_is_a_checkout_pipx_or_lesto_serve_as_before(self):
        """Without the variable the settings file is <data dir>/config.env and optional, as ever: the owner's live
        board (a checkout whose LaunchAgent sets no LESTO_CONFIG_FILE) and every pipx install."""
        self.assertFalse((self.tmp / "config.env").exists())
        self.assertEqual(self.mode(), (False, False, ""))
        self.assertEqual(self.mode(LESTO_CONFIG_FILE=""), (False, False, ""))
        self.assertEqual(self.mode(LESTO_CONFIG_FILE="   "), (False, False, ""))
        self.assertEqual(self.mode(LESTO_PUBLIC_URL=TAILNET), (False, False, ""))
        # a line inside the default file cannot name another file (config_file()), so it cannot arm the rule
        (self.tmp / "config.env").write_text(f"LESTO_CONFIG_FILE={self.missing}\n")
        self.assertEqual(self.mode(), (False, False, ""))

    def test_the_log_line_the_health_code_and_the_reason(self):
        mod = load_server_module(self.tmp, LESTO_CONFIG_FILE=self.missing)
        config = str((self.tmp / "etc" / "config.env").resolve())
        self.assertEqual(mod.missing_config_findings(), [(
            MISSING_CODE,
            "The settings file this service was started with does not exist: accounts are required until "
            "`sudo lesto setup` has written one (server.log names the file)",
            MISSING_LINE.format(config))])
        self.assertIn((MISSING_CODE, mod.missing_config_findings()[0][1]), mod.health_findings())
        self.assertNotIn(str(self.tmp), mod.missing_config_findings()[0][1], "health names no path (TKT-55)")
        self.assertIn("auth: a login or a token is required (the settings file is missing)", mod.auth_mode_line())
        self.assertIn("auth accounts (a login or a token)", mod.access_line())
        # accounts for another reason, with the file missing: the line is still said (the reason holds)
        mod = load_server_module(self.tmp, LESTO_CONFIG_FILE=self.missing, LESTO_AUTH="accounts")
        self.assertEqual(mod.missing_config_findings(), [])
        self.assertIn("(LESTO_AUTH=accounts)", mod.auth_mode_line())


class MissingSettingsFileFailsClosed(unittest.TestCase):
    """`sudo lesto service install` without `sudo lesto setup` (the unit sets LESTO_CONFIG_FILE, the file is not
    there), on a board with no user: nothing but the login page, locally and through any proxy."""

    @classmethod
    def setUpClass(cls):
        cls.srv, cls.config = with_settings_file()
        cls.addClassCleanup(cls.srv.cleanup)
        cls.srv.start()

    def test_1_the_api_answers_401_and_nothing_is_written(self):
        self.assertFalse(self.config.exists())
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM users")[0][0], 0)
        for path in ("/api/projects", "/api/export", "/api/activity", V1 + "/projects", V1 + "/me", V1 + "/users",
                     V1 + "/tokens", V1 + "/events", V1 + "/export"):
            with self.subTest(path=path):
                self.assertEqual(raw(self.srv, "GET", path)[0], 401)
        for method, path, body in (("POST", "/api/projects", {"key": "PX", "name": "x"}),
                                   ("POST", V1 + "/projects", {"key": "PY", "name": "y"}),
                                   ("POST", V1 + "/users", {"username": "eve", "password": PW, "role": "admin"}),
                                   ("POST", V1 + "/tokens", {"name": "t", "scope": "admin"})):
            with self.subTest(path=path, method=method):
                self.assertEqual(raw(self.srv, method, path, body=body)[0], 401)
        for table in ("projects", "users", "tokens"):
            self.assertEqual(self.srv.sql(f"SELECT COUNT(*) FROM {table}")[0][0], 0, table)

    def test_2_through_nginx_with_http_1_1_and_no_headers_it_is_401_too(self):
        """The shape TKT-328 cannot detect: before this rule it was the local admin."""
        for host in (None, "127.0.0.1", f"localhost:{self.srv.port}"):
            for path in (V1 + "/projects", "/api/projects", V1 + "/me", V1 + "/export"):
                with self.subTest(host=host, path=path):
                    self.assertEqual(proxy_1_1(self.srv, path, host), 401)

    def test_3_the_login_page_is_served_and_says_there_are_no_accounts_yet(self):
        for path in ("/", "/login"):
            status, body = raw(self.srv, "GET", path)
            self.assertEqual(status, 200)
            self.assertIn(b"<html", body.lower())
            self.assertEqual(proxy_1_1(self.srv, path), 200)
        status, body = raw(self.srv, "POST", V1 + "/session", origin=f"http://127.0.0.1:{self.srv.port}",
                           body={"username": "admin", "password": PW})
        self.assertEqual(status, 409, body)
        self.assertIn(NO_ACCOUNTS, body["error"]["message"])
        for path in (V1 + "/health", "/api/health"):
            status, body = raw(self.srv, "GET", path)
            self.assertEqual((status, sorted(body)), (200, ["build", "ok", "version"]), path)

    def test_4_the_log_says_it_once(self):
        log = self.srv.log()
        self.assertEqual(log.count("WARNING: " + MISSING_LINE.format(self.config)), 1, log)
        self.assertIn("auth: a login or a token is required (the settings file is missing)", log)
        self.assertNotIn("token-free mode", log)

    def test_5_the_terminal_still_makes_the_first_admin_and_a_token(self):
        """The server is up, so `setup --first-admin` and `token create --local` have something to work on."""
        add_user(self.srv, "alice", "--admin")
        c = logged_in(self.srv, "alice")
        self.assertEqual(c.call("GET", V1 + "/projects").status, 200)
        health = c.call("GET", V1 + "/health").body
        self.assertEqual(health["warning_codes"], ["test_seams", MISSING_CODE])
        self.assertIn("accounts are required until `sudo lesto setup` has written one", health["warnings"][1])
        self.assertNotIn(str(self.config), json.dumps(health))
        r = subprocess.run([PYTHON, str(ROOT / "server.py"), "token", "create", "admin", "--scope", "admin",
                            "--local"], env=self.srv.env(), cwd=self.srv.dir, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        token = r.stdout.strip()
        self.assertEqual(Client(self.srv).call("GET", V1 + "/projects", token=token).status, 200)
        self.assertEqual(proxy_1_1(self.srv, V1 + "/projects"), 401)

    def test_6_once_the_file_is_written_a_restart_follows_it(self):
        """`sudo lesto setup` writes the file; the rule is then out of the way, whatever the file says."""
        self.config.write_text("LESTO_STUCK_DAYS=5\n")
        self.addCleanup(self.config.unlink)
        srv = Server()
        self.addCleanup(srv.cleanup)
        srv.extra_env = {**FAST, "LESTO_CONFIG_FILE": str(self.config)}
        srv.start()
        self.assertEqual(proxy_1_1(srv, V1 + "/projects"), 200)
        self.assertNotIn("no settings file", srv.log())


class MissingSettingsFileControls(unittest.TestCase):
    """The three instances the rule must not change: each is as open as before, with no new line in its log."""

    def assert_open_as_before(self, srv):
        self.addCleanup(srv.cleanup)
        srv.start()
        self.assertEqual(raw(srv, "GET", V1 + "/projects")[0], 200)
        self.assertEqual(raw(srv, "GET", "/api/projects")[0], 200)
        self.assertEqual(proxy_1_1(srv, V1 + "/projects"), 200)
        self.assertEqual(raw(srv, "GET", V1 + "/me")[1]["principal"], "local")
        status, health = raw(srv, "GET", V1 + "/health")
        self.assertEqual((status, health["warning_codes"]), (200, ["test_seams"]))
        log = srv.log()
        self.assertIn("auth: token-free mode", log)
        self.assertNotIn("no settings file", log)
        self.assertNotIn("the settings file is missing", log)
        self.assertEqual(own_log_warnings(srv), [])

    def test_a_settings_file_that_exists_without_an_access_line(self):
        """The upgrade from 0.6.x: the wizard of that version wrote no LESTO_AUTH line."""
        for text in ("", "# written by lesto setup\nLESTO_STUCK_DAYS=5\n"):
            with self.subTest(text=text):
                srv, config = with_settings_file(text=text)
                config.chmod(0o600)
                self.assert_open_as_before(srv)

    def test_no_settings_file_named(self):
        """A checkout, `lesto serve`, pipx: no LESTO_CONFIG_FILE, and no config.env in the data dir either."""
        srv = Server(extra_env=dict(FAST))
        self.assertNotIn("LESTO_CONFIG_FILE", srv.env())
        self.assertFalse((srv.dir / "config.env").exists())
        self.assert_open_as_before(srv)

    def test_auth_none_in_the_environment_with_a_missing_file(self):
        srv, config = with_settings_file({"LESTO_AUTH": "none"})
        self.assert_open_as_before(srv)
        self.assertFalse(config.exists())


if __name__ == "__main__":
    unittest.main()
