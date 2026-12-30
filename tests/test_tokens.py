"""Personal access tokens (TKT-84; ADR-0006, ADR-0009 §4 and A.1 step 6) against throwaway servers.

The contract suite (tests/test_api_contract.py, Scopes) runs the full v1 scope matrix; this file covers the rest:
- token-free mode: no token is the local admin, a presented token is taken at its word (legacy /api too), the
  token's name is the principal on what it writes, `local` is a reserved name, revocation and expiry are 401
- LESTO_REQUIRE_TOKEN=1: 401 without a token on v1 and legacy, health and meta stay open with health's details
  hidden, the --local bootstrap (create, list, revoke) and its refusals
- last_used_at: shown by GET /tokens before the hourly flush, written on a write and at shutdown
- the CLI (`lesto token ...` and LESTO_TOKEN / BATON_TOKEN) and the MCP server send Bearer and never print it
- the secret and its hash appear nowhere: list, export, events, health, errors, server.log, snapshots
"""
import hashlib
import http.client
import json
import subprocess
import unittest
from pathlib import Path

from harness import PYTHON, ROOT, Server, clean_env


def call(srv, method, path, body=None, token=None, headers=None):
    """(status, headers {lower: value}, parsed JSON or raw bytes), with full control of the headers sent."""
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=15)
    try:
        data = json.dumps(body).encode() if body is not None else (b"" if method in ("POST", "PATCH") else None)
        conn.putrequest(method, path)
        if data is not None:
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(data)))
        if token is not None:
            conn.putheader("Authorization", f"Bearer {token}")
        for name, value in headers or ():
            conn.putheader(name, value)
        conn.endheaders(data)
        r = conn.getresponse()
        raw = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
    finally:
        conn.close()
    return r.status, hdrs, (json.loads(raw) if raw and hdrs.get("content-type", "").startswith("application/json")
                            else raw)


def make_token(srv, name, scope, token=None, **extra):
    status, _, out = call(srv, "POST", "/api/v1/tokens", {"name": name, "scope": scope, **extra}, token=token)
    assert status == 201, out
    return out


class TokenFreeMode(unittest.TestCase):
    """A loopback bind without LESTO_REQUIRE_TOKEN (O2)."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server().start()
        cls.secrets = []

    @classmethod
    def tearDownClass(cls):
        cls.srv.cleanup()

    def token(self, name, scope, **extra):
        t = make_token(self.srv, name, scope, **extra)
        self.secrets.append(t["secret"])
        return t

    def test_token_less_health_has_all_details(self):
        """ADR-0009 E16: a token-less call on a token-free instance is admin, so health shows exposed, backups
        and database (all three together; the token-required side is test_token_free_routes_stay_open_...)."""
        status, _, h = call(self.srv, "GET", "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(set(h), {"ok", "version", "build", "exposed", "backups", "database", "warnings", "warning_codes"})
        self.assertIsInstance(h["database"], dict)

    def test_create_list_revoke(self):
        t = self.token("ci-nightly", "write")
        self.assertTrue(t["secret"].startswith("lsto_"))
        self.assertGreaterEqual(len(t["secret"]), 5 + 43, "32 random bytes, URL-safe")
        self.assertEqual(t["created_by"], {"principal": "local", "agent": None, "display": "local", "service": False})
        status, headers, page = call(self.srv, "GET", "/api/v1/tokens")
        self.assertEqual(status, 200)
        row = next(i for i in page["items"] if i["id"] == t["id"])
        self.assertNotIn("secret", row)
        self.assertNotIn(t["secret"], json.dumps(page))
        self.assertNotIn(hashlib.sha256(t["secret"].encode()).hexdigest(), json.dumps(page))
        self.assertEqual(call(self.srv, "GET", "/api/v1/projects", token=t["secret"])[0], 200)
        self.assertEqual(call(self.srv, "DELETE", f"/api/v1/tokens/{t['id']}?actor=me")[0], 204)
        status, headers, out = call(self.srv, "GET", "/api/v1/projects", token=t["secret"])
        self.assertEqual((status, out["error"]["code"]), (401, "unauthenticated"))
        self.assertEqual(headers["www-authenticate"], "Bearer")
        self.assertEqual(call(self.srv, "DELETE", f"/api/v1/tokens/{t['id']}")[0], 404, "already revoked")
        status, _, out = call(self.srv, "GET", "/api/legacy-nope", token=t["secret"])
        self.assertEqual(status, 404, "an unknown legacy path is 404 before auth, as in v1")

    def test_name_is_the_principal(self):
        t = self.token("bot-one", "write")
        status, _, p = call(self.srv, "POST", "/api/v1/projects", {"key": "PRN", "name": "P", "actor": "agent-a"},
                            token=t["secret"])
        self.assertEqual(status, 201, p)
        status, _, tk = call(self.srv, "POST", "/api/v1/projects/PRN/tickets", {"title": "x", "actor": "agent-b"},
                             token=t["secret"])
        self.assertEqual(tk["created_by"], {"principal": "bot-one", "agent": "agent-b", "display": "agent-b", "service": True})
        # legacy writes record the principal as well, and keep their bodies
        status, _, c = call(self.srv, "POST", "/api/tickets/PRN-1/comments", {"body": "hi", "author": "agent-c"},
                            token=t["secret"])
        self.assertEqual(status, 201, c)
        rows = self.srv.sql("SELECT actor_principal, actor_agent FROM events WHERE type = 'comment.created' "
                            "AND subject_key = 'PRN-1'")
        self.assertEqual([tuple(r) for r in rows], [("bot-one", "agent-c")])
        status, _, page = call(self.srv, "GET", "/api/v1/tickets/PRN-1/comments")
        self.assertEqual(page["items"][0]["author"], {"principal": "bot-one", "agent": "agent-c", "display": "agent-c", "service": True})
        # with no token, it's `local`
        status, _, tk = call(self.srv, "POST", "/api/v1/projects/PRN/tickets", {"title": "y"})
        self.assertEqual(tk["created_by"], {"principal": "local", "agent": None, "display": "local", "service": False})

    def test_presented_token_is_taken_at_its_word_on_legacy(self):
        read = self.token("reader", "read")["secret"]
        status, _, out = call(self.srv, "GET", "/api/projects", token=read)
        self.assertEqual(status, 200)
        self.assertIsInstance(out, list, "legacy bodies don't change")
        status, headers, out = call(self.srv, "POST", "/api/projects", {"key": "RDX", "name": "x"}, token=read)
        self.assertEqual((status, out), (403, {"error": "this needs the write scope"}))
        status, headers, out = call(self.srv, "GET", "/api/projects", token="lsto_not-a-real-token")
        self.assertEqual(status, 401)
        self.assertIsInstance(out["error"], str, "the legacy error shape")
        self.assertEqual(headers["www-authenticate"], "Bearer")
        status, _, out = call(self.srv, "GET", "/api/export", token=read)
        self.assertEqual(status, 403, "export needs admin")
        write = self.token("writer", "write")["secret"]
        status, _, out = call(self.srv, "POST", "/api/projects", {"key": "WRP", "name": "x", "path": "/tmp"},
                              token=write)
        self.assertEqual(status, 403, "setting path needs admin on legacy too")
        self.assertEqual(call(self.srv, "GET", "/api/projects/WRP")[0], 404, "a refused request applies nothing")
        self.assertEqual(call(self.srv, "POST", "/api/projects", {"key": "WRP", "name": "x"}, token=write)[0], 201)
        status, _, _ = call(self.srv, "PATCH", "/api/projects/WRP", {"path": "/tmp"}, token=write)
        self.assertEqual(status, 403)
        self.assertEqual(call(self.srv, "PATCH", "/api/projects/WRP", {"path": ""}, token=write)[0], 200,
                         "the stored value again is no change")
        status, _, h = call(self.srv, "GET", "/api/health", token=read)
        self.assertIn("backups", h, "health's details need read, which a read token has")

    def test_malformed_authorization(self):
        for value in ("Basic eDp5", "Bearer", "Bearer two words", "Token abc"):
            with self.subTest(value=value):
                status, headers, out = call(self.srv, "GET", "/api/v1/meta", headers=[("Authorization", value)])
                self.assertEqual((status, out["error"]["code"]), (401, "unauthenticated"))
        t = self.token("dup", "admin")["secret"]
        status, _, out = call(self.srv, "GET", "/api/v1/projects",
                              headers=[("Authorization", f"Bearer {t}"), ("Authorization", f"Bearer {t}")])
        self.assertEqual(status, 401, "two Authorization headers")
        self.assertEqual(call(self.srv, "GET", "/api/v1/projects", headers=[("Authorization", f"BEARER  {t} ")])[0],
                         200, "the scheme is case-insensitive; spaces around the token are fine")

    def test_reserved_name_and_expiry(self):
        status, _, out = call(self.srv, "POST", "/api/v1/tokens", {"name": "Local", "scope": "read"})
        self.assertEqual((status, out["error"]["field"]), (400, "name"))
        status, _, out = call(self.srv, "POST", "/api/v1/tokens",
                              {"name": "past", "scope": "read", "expires_at": "2020-01-01T00:00:00Z"})
        self.assertEqual((status, out["error"]["field"]), (400, "expires_at"))
        t = self.token("soon", "read", expires_at="2099-01-01T00:00:00Z")
        self.assertEqual(t["expires_at"], "2099-01-01T00:00:00Z")
        self.assertEqual(call(self.srv, "GET", "/api/v1/projects", token=t["secret"])[0], 200)
        self.srv.sql("UPDATE tokens SET expires_at = ? WHERE id = ?", ("2020-01-01T00:00:00Z", t["id"]))
        status, _, out = call(self.srv, "GET", "/api/v1/projects", token=t["secret"])
        self.assertEqual((status, out["error"]["message"]), (401, "this token has expired"))

    def test_a_service_token_cannot_take_a_reserved_name(self):
        """TKT-330: the name of a service token is its principal in history and events, so the principals that are
        not accounts are refused for it, as they are for a username (one list: accounts.RESERVED_NAMES)."""
        for name in ("web", "system", "anonymous", "local", "Web", "SYSTEM", " anonymous "):
            with self.subTest(name=name):
                status, _, out = call(self.srv, "POST", "/api/v1/tokens", {"name": name, "scope": "read"})
                self.assertEqual(status, 400, out)
                self.assertEqual(out["error"]["code"], "validation_failed")
                self.assertEqual((out["error"]["field"], out["error"]["details"][0]["code"]), ("name", "invalid_value"))
                self.assertIn("reserved", out["error"]["message"])
        _, _, page = call(self.srv, "GET", "/api/v1/tokens")
        self.assertFalse({"web", "system", "anonymous", "local"} & {t["name"].strip().lower() for t in page["items"]})
        for name in ("agents", "webhook", "system-backup", "anonymous2"):   # not reserved: only the exact names are
            with self.subTest(name=name):
                self.assertEqual(self.token(name, "read")["name"], name)

    def test_an_existing_token_with_a_reserved_name_keeps_working(self):
        """No migration: a token made before this rule is listed, authenticates and writes as before."""
        t = self.token("made-before-the-rule", "write")
        self.srv.sql("UPDATE tokens SET name = ? WHERE id = ?", ("web", t["id"]))
        status, _, me = call(self.srv, "GET", "/api/v1/me", token=t["secret"])
        self.assertEqual((status, me["principal"], me["scope"]), (200, "web", "write"))
        status, _, out = call(self.srv, "POST", "/api/v1/projects", {"key": "RSV", "name": "x"}, token=t["secret"])
        self.assertEqual(status, 201, out)
        _, _, page = call(self.srv, "GET", "/api/v1/tokens")
        row = next(i for i in page["items"] if i["id"] == t["id"])
        self.assertEqual((row["name"], row["revoked_at"]), ("web", None))
        self.assertEqual(call(self.srv, "DELETE", f"/api/v1/tokens/{t['id']}")[0], 204)
        self.assertEqual(call(self.srv, "GET", "/api/v1/me", token=t["secret"])[0], 401)

    def test_last_used_shows_before_the_flush(self):
        t = self.token("used", "read")
        self.assertIsNone(t["last_used_at"])
        call(self.srv, "GET", "/api/v1/projects", token=t["secret"])
        _, _, page = call(self.srv, "GET", "/api/v1/tokens")
        row = next(i for i in page["items"] if i["id"] == t["id"])
        self.assertIsNotNone(row["last_used_at"], "the unflushed use is shown")
        stored = self.srv.sql("SELECT last_used_at FROM tokens WHERE id = ?", (t["id"],))[0][0]
        self.assertIsNone(stored, "a read doesn't write (the flush is at most hourly)")


class LastUsedFlush(unittest.TestCase):
    def test_flush_on_write_and_at_shutdown(self):
        srv = Server(extra_env={"LESTO_TOKEN_FLUSH_SECONDS": "0"})
        self.addCleanup(srv.cleanup)
        srv.start()
        a, b = make_token(srv, "a", "read"), make_token(srv, "b", "read")
        call(srv, "GET", "/api/v1/projects", token=a["secret"])
        call(srv, "POST", "/api/v1/projects", {"key": "FL", "name": "x"})  # a write carries the flush
        self.assertIsNotNone(srv.sql("SELECT last_used_at FROM tokens WHERE id = ?", (a["id"],))[0][0])
        srv.stop()
        srv.extra_env = {}  # hourly again: only the shutdown can write b's use
        srv.start()
        call(srv, "GET", "/api/projects", token=b["secret"])
        self.assertIsNone(srv.sql("SELECT last_used_at FROM tokens WHERE id = ?", (b["id"],))[0][0])
        srv.stop()
        self.assertIsNotNone(srv.sql("SELECT last_used_at FROM tokens WHERE id = ?", (b["id"],))[0][0],
                             "written at shutdown")


class UserTokensMayUseAReservedName(unittest.TestCase):
    """TKT-330, the other half (TKT-331): only a SERVICE token's name is its principal. A token with `user` acts as
    that user, so `web`, `system` and `anonymous` are fine as its name; `local` stays refused for every token."""

    @classmethod
    def setUpClass(cls):
        from test_accounts import FAST, add_user
        cls.srv = Server(extra_env=dict(FAST))
        cls.addClassCleanup(cls.srv.cleanup)
        cls.srv.start()
        add_user(cls.srv, "alice", "--admin")
        r = subprocess.run([PYTHON, str(ROOT / "server.py"), "token", "create", "boss", "--scope", "admin", "--local"],
                           env=cls.srv.env(), cwd=cls.srv.dir, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        cls.admin = r.stdout.strip()

    def test_over_the_api(self):
        for name in ("web", "System", "anonymous"):
            with self.subTest(name=name):
                status, _, out = call(self.srv, "POST", "/api/v1/tokens",
                                      {"name": name, "scope": "read", "user": "alice"}, token=self.admin)
                self.assertEqual(status, 201, out)
                self.assertEqual((out["name"], out["user"]), (name, "alice"))
                status, _, me = call(self.srv, "GET", "/api/v1/me", token=out["secret"])
                self.assertEqual((status, me["principal"]), (200, "alice"), "it acts as the user, not as its name")
                # and the same name without `user` is still refused
                status, _, out = call(self.srv, "POST", "/api/v1/tokens", {"name": name, "scope": "read"},
                                      token=self.admin)
                self.assertEqual((status, out["error"]["field"]), (400, "name"))
        status, _, out = call(self.srv, "POST", "/api/v1/tokens", {"name": "local", "scope": "read", "user": "alice"},
                              token=self.admin)
        self.assertEqual((status, out["error"]["field"]), (400, "name"), "`local` is refused with a user too")

    def test_from_the_terminal(self):
        def create(*args):
            return subprocess.run([PYTHON, str(ROOT / "server.py"), "token", "create", *args, "--local"],
                                  env=self.srv.env(), cwd=self.srv.dir, capture_output=True, text=True, timeout=120)
        r = create("web", "--scope", "read", "--user", "alice")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        status, _, me = call(self.srv, "GET", "/api/v1/me", token=r.stdout.strip())
        self.assertEqual((status, me["principal"]), (200, "alice"))
        r = create("web", "--scope", "read")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("reserved", r.stderr)


def lesto(srv, *args, token=None, legacy_env=False, check=True):
    env = clean_env(**srv.isolation_env(), LESTO_URL=srv.url, LESTO_ACTOR="cli-test")
    if srv.extra_env:
        env.update({k: str(v) for k, v in srv.extra_env.items()})
    if token is not None:
        env["BATON_TOKEN" if legacy_env else "LESTO_TOKEN"] = token
    r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), *args], env=env, capture_output=True, text=True,
                       timeout=60)
    if check and r.returncode != 0:
        raise AssertionError(f"lesto {' '.join(args)} -> {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


class TokensRequired(unittest.TestCase):
    """LESTO_REQUIRE_TOKEN=1 on loopback (O2's way out): the same as a non-loopback bind."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env={"LESTO_REQUIRE_TOKEN": "1"}).start()
        r = lesto(cls.srv, "token", "create", "bootstrap", "--scope", "admin", "--local")
        cls.admin = r.stdout.strip()
        cls.bootstrap_stderr = r.stderr

    @classmethod
    def tearDownClass(cls):
        cls.srv.cleanup()

    def test_no_token_is_401(self):
        status, headers, out = call(self.srv, "GET", "/api/v1/projects")
        self.assertEqual((status, out["error"]["code"]), (401, "unauthenticated"))
        self.assertEqual(headers["www-authenticate"], "Bearer")
        status, headers, out = call(self.srv, "POST", "/api/projects", {"key": "NOT", "name": "x"})
        self.assertEqual(status, 401)
        self.assertIsInstance(out["error"], str)
        self.assertEqual(headers["www-authenticate"], "Bearer")
        self.assertEqual(call(self.srv, "GET", "/api/projects/NOT", token=self.admin)[0], 404)

    def test_token_free_routes_stay_open_with_details_hidden(self):
        for path in ("/api/v1/health", "/api/health"):
            with self.subTest(path=path):
                status, _, h = call(self.srv, "GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(set(h), {"ok", "version", "build"})
                status, _, h = call(self.srv, "GET", path, token=self.admin)
                self.assertIn("backups", h)
        self.assertEqual(call(self.srv, "GET", "/api/v1/meta")[0], 200)
        # TKT-285: the checkout's path (it names the machine's user) only for a caller that may read the board
        self.assertEqual(call(self.srv, "GET", "/api/v1/meta")[2]["ui"]["mcp"], {"install": "checkout"})
        read = make_token(self.srv, "meta-read", "read", token=self.admin)["secret"]
        self.assertEqual(call(self.srv, "GET", "/api/v1/meta", token=read)[2]["ui"]["mcp"],
                         {"install": "checkout", "command": ["python3", str(ROOT / "mcp_server.py")]})
        self.assertEqual(call(self.srv, "GET", "/api/meta")[0], 200)
        self.assertEqual(call(self.srv, "GET", "/api/v1/openapi.json")[0], 200)
        self.assertEqual(call(self.srv, "GET", "/")[0], 200, "the page itself is static")

    def test_bootstrap_local(self):
        self.assertRegex(self.admin, r"^lsto_[A-Za-z0-9_-]{43}$")
        self.assertNotIn(self.admin, self.bootstrap_stderr)
        self.assertIn("shown only now", self.bootstrap_stderr)
        status, _, page = call(self.srv, "GET", "/api/v1/tokens", token=self.admin)
        self.assertEqual(status, 200)
        boot = next(t for t in page["items"] if t["name"] == "bootstrap")
        self.assertEqual((boot["scope"], boot["created_by"]),
                         ("admin", {"principal": "local", "agent": "lesto token --local", "display": "lesto token --local", "service": False}))
        listed = lesto(self.srv, "token", "list", "--local")
        self.assertIn("bootstrap", listed.stdout)
        self.assertNotIn(self.admin, listed.stdout + listed.stderr)
        # the package's entry point (python -m lesto, as `lesto` from pipx) routes --local the same way
        r = subprocess.run([PYTHON, "-m", "lesto", "token", "list", "--local"], cwd=ROOT, capture_output=True,
                           text=True, timeout=60, env=clean_env(**self.srv.isolation_env()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("bootstrap", r.stdout)
        # a second one, revoked from the command line: the way back in when no admin token is left
        r = lesto(self.srv, "token", "create", "spare", "--scope", "read", "--local", "--as", "ops")
        spare = r.stdout.strip()
        self.assertEqual(call(self.srv, "GET", "/api/v1/projects", token=spare)[0], 200)
        tid = next(t["id"] for t in call(self.srv, "GET", "/api/v1/tokens", token=self.admin)[2]["items"]
                   if t["name"] == "spare")
        lesto(self.srv, "token", "revoke", str(tid), "--local")
        self.assertEqual(call(self.srv, "GET", "/api/v1/projects", token=spare)[0], 401)
        r = lesto(self.srv, "token", "revoke", str(tid), "--local", check=False)
        self.assertEqual(r.returncode, 1)

    def test_bootstrap_refusals(self):
        for args, why in ((["create", "local", "--scope", "admin"], "reserved"),
                          (["create", "web", "--scope", "admin"], "reserved"),       # TKT-330: the same list as
                          (["create", "System", "--scope", "read"], "reserved"),     # POST /api/v1/tokens
                          (["create", "anonymous", "--scope", "read"], "reserved"),
                          (["create", "x", "--scope", "admin", "--expires", "2020-01-01T00:00:00Z"], "future"),
                          (["create", "x", "--scope", "admin", "--expires", "tomorrow"], "RFC 3339")):
            with self.subTest(args=args):
                r = lesto(self.srv, "token", *args, "--local", check=False)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn(why, r.stderr)
        r = lesto(self.srv, "token", "create", "x", "--scope", "root", "--local", check=False)
        self.assertEqual(r.returncode, 2, "argparse refuses an unknown scope")

    def test_cli_over_the_api(self):
        r = lesto(self.srv, "projects", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("LESTO_TOKEN", r.stderr)
        r = lesto(self.srv, "token", "create", "ci", "--scope", "write", token=self.admin)
        ci = r.stdout.strip()
        self.assertTrue(ci.startswith("lsto_"))
        self.assertNotIn(ci, r.stderr)
        r = lesto(self.srv, "project-add", "CLI", "From the CLI", token=ci, legacy_env=True)  # BATON_TOKEN works
        self.assertIn("created project CLI", r.stdout)
        r = lesto(self.srv, "token", "list", token=self.admin)
        self.assertIn("ci", r.stdout)
        for secret in (ci, self.admin):
            self.assertNotIn(secret, r.stdout + r.stderr)
        r = lesto(self.srv, "token", "create", "nope", "--scope", "read", token=ci, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("admin scope", r.stderr)
        self.assertNotIn(ci, r.stdout + r.stderr)
        r = lesto(self.srv, "projects", token="lsto_wrong", check=False)
        self.assertIn("invalid token", r.stderr)
        self.assertNotIn("lsto_wrong", r.stdout + r.stderr)
        tid = next(t["id"] for t in call(self.srv, "GET", "/api/v1/tokens", token=self.admin)[2]["items"]
                   if t["name"] == "ci")
        lesto(self.srv, "token", "revoke", str(tid), token=self.admin)
        self.assertEqual(call(self.srv, "GET", "/api/v1/projects", token=ci)[0], 401)

    def test_mcp_sends_the_token(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}}

        def run(**env):
            out = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input=json.dumps(msg) + "\n",
                                 env=clean_env(LESTO_URL=self.srv.url, **env), capture_output=True, text=True,
                                 timeout=30)
            return json.loads(out.stdout.splitlines()[0])["result"], out.stderr

        result, err = run()
        self.assertTrue(result["isError"])
        self.assertIn("LESTO_TOKEN", result["content"][0]["text"])
        for name in ("LESTO_TOKEN", "BATON_TOKEN"):
            with self.subTest(env=name):
                result, err = run(**{name: self.admin})
                self.assertFalse(result.get("isError"), result)
                self.assertNotIn(self.admin, json.dumps(result) + err)
        result, err = run(LESTO_TOKEN="lsto_wrong")
        self.assertTrue(result["isError"])
        self.assertNotIn("lsto_wrong", json.dumps(result) + err)

    def test_secrets_appear_nowhere(self):
        """The canary (ADR-0009 A.1 "Secrets"): a token's secret and its hash, after it was used for writes, a
        refused request and a server error, are in no response, log line, snapshot or export."""
        t = make_token(self.srv, "canary", "admin", token=self.admin)
        secret = t["secret"]
        forms = {secret, hashlib.sha256(secret.encode()).hexdigest(), self.admin,
                 hashlib.sha256(self.admin.encode()).hexdigest()}
        seen = []
        for method, path, body in (("POST", "/api/v1/projects", {"key": "CAN", "name": "c"}),
                                   ("POST", "/api/projects/CAN/tickets", {"title": "t"}),
                                   ("GET", "/api/v1/export", None), ("GET", "/api/export", None),
                                   ("GET", "/api/v1/tokens", None), ("GET", "/api/v1/health", None),
                                   ("GET", "/api/health", None), ("POST", "/api/v1/backups", None),
                                   ("GET", "/api/v1/projects?bad=1", None), ("GET", "/api/activity?limit=abc", None)):
            status, headers, out = call(self.srv, method, path, body, token=secret)
            seen.append(json.dumps(out) if not isinstance(out, bytes) else out.decode("utf-8", "replace"))
            seen.append(json.dumps(headers))
        status, _, out = call(self.srv, "GET", "/api/v1/projects", token=secret + "x")
        seen.append(json.dumps(out))
        # an Idempotency-Key on POST /tokens is never stored: the stored answer would keep the secret
        once = [call(self.srv, "POST", "/api/v1/tokens", {"name": "idem", "scope": "read"}, token=self.admin,
                     headers=[("Idempotency-Key", "tok-1")])[2] for _ in range(2)]
        self.assertNotEqual(once[0]["id"], once[1]["id"], "no replay: a retry makes a second token")
        forms |= {t["secret"] for t in once}
        seen.append(json.dumps([[str(c) for c in r] for r in self.srv.sql("SELECT * FROM idempotency_keys")]))
        events = self.srv.sql("SELECT data, actor_principal, actor_agent, request_id FROM events")
        seen.append(json.dumps([[str(c) for c in r] for r in events]))
        self.srv.stop()
        try:
            seen.append(self.srv.log())
            for f in self.srv.dir.rglob("*"):
                if f.is_file() and f.suffix in (".json", ".log"):
                    seen.append(f.read_text(errors="replace"))
        finally:
            self.srv.start()
        text = "\n".join(seen)
        for form in forms:
            self.assertNotIn(form, text)


class LegacyScopes(unittest.TestCase):
    """Each legacy route needs the scope of its v1 successor (ADR-0009 §4), so a token means the same on both."""

    def test_legacy_scopes_match_v1(self):
        import shutil
        import tempfile
        from harness import load_server_module
        tmp = tempfile.mkdtemp(prefix="baton-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        server = load_server_module(Path(tmp))
        v1_method = {("POST", "/api/projects/X/workflow"): "PUT"}
        checked = 0
        for method, rx, fn in server.ROUTES:
            sample = rx.pattern.rstrip("$").replace("/?", "").replace(r"(\d+)", "7").replace("([^/]+)", "X")
            need = server.legacy_scope(fn, method)
            successor = server.legacy_successor(sample)
            with self.subTest(route=f"{method} {sample}"):
                if method != "GET":
                    self.assertIn(fn, server.LEGACY_SCOPES, "every legacy write names its scope")
                if successor is None:
                    continue
                want = v1_method.get((method, sample), method)
                routes = [r for r in server.api_v1.ROUTES + list(server.api_v1.PENDING.values())
                          if r.method == want and r.regex.match(successor)]
                if not routes:  # e.g. POST /release -> POST /releases is the same op; GET /activity -> /events
                    continue
                self.assertEqual(need, routes[0].scope, f"{method} {sample} vs {want} {successor}")
                checked += 1
        self.assertGreaterEqual(checked, 20)
        self.assertEqual(server.legacy_scope(object(), "POST"), "admin", "an unlisted write fails closed")


class SqliteBootstrapRefusesAnEmptyDatabase(unittest.TestCase):
    def test_no_schema_no_token(self):
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        srv.dir.mkdir(parents=True, exist_ok=True)
        r = lesto(srv, "token", "create", "x", "--scope", "admin", "--local", check=False)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("not at the current schema", r.stderr)
        self.assertFalse(srv.db.exists(), "the bootstrap never creates or migrates a database")


if __name__ == "__main__":
    unittest.main()
