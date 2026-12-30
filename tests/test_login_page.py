"""The web app's login (TKT-245, ADR-0017): the login page as the server serves it, and the server answers the
page's code is written against. What the page's own logic does is in tests/test_ui_logic.py (SessionTests,
RoleUiTests, LoginPageTests); accounts and sessions themselves are tests/test_accounts.py.

- static/login.html is a static file under the same CSP as the board: no inline script, style or handler; its code
  is static/boot.js and static/js/login.js. It is served without a session, and never cached.
- No service worker: nothing of the login or the signed-in API is kept by the browser (every answer is `no-store`).
- Accessibility of the markup: one h1, each form named by its heading, every field labelled, the password
  manager hints, errors announced.
- The contract: 401 on /me without a session (and the board's shell still loads, so its script can go to the
  login page), the login needs the page's own origin, a browser change without `actor` is `principal = user,
  agent = null`, a one-time password leaves exactly what the login page needs, logout ends it.
- An instance with no user answers as before: /me says `auth: none`, nothing asks for a login.
"""
import contextlib
import http.client
import re
import unittest
from html.parser import HTMLParser

from harness import ROOT, Server, ServerTestCase
from test_accounts import FAST, PW, PW2, V1, Client, add_user, error_code

STATIC = ROOT / "static"
LOGIN_HTML = STATIC / "login.html"


def get(srv, path, headers=None):
    """(status, headers, body) of a plain GET: no cookie, no token."""
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)) as conn:
        conn.request("GET", path, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.headers, r.read()


class Markup(HTMLParser):
    """The tags of a page, in order: [(tag, {attribute: value})]."""

    def __init__(self, text):
        super().__init__()
        self.tags = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def all(self, tag):
        return [a for t, a in self.tags if t == tag]


class LoginPageFile(unittest.TestCase):
    """static/login.html and its script, as files."""

    @classmethod
    def setUpClass(cls):
        cls.html = LOGIN_HTML.read_text()
        cls.page = Markup(cls.html)

    def test_no_inline_code(self):
        """The CSP (script-src 'self', style-src-elem 'self') would block it; the page must not need it."""
        self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", self.html), [])
        self.assertNotIn("<style", self.html)
        self.assertEqual(re.findall(r"\son[a-z]+=[\"']", self.html), [])
        self.assertNotIn("javascript:", self.html)
        self.assertNotIn(" style=", self.html, "the login page needs no style attributes either")
        self.assertEqual([s.get("src") for s in self.page.all("script")], ["/static/boot.js", "/static/js/login.js"])
        self.assertEqual(self.page.all("script")[1].get("type"), "module")
        self.assertIn('<link rel="stylesheet" href="/static/app.css">', self.html)
        for name in ("js/login.js", "js/session.js"):
            with self.subTest(name):
                text = (STATIC / name).read_text()
                self.assertEqual(re.findall(r"\son[a-z]+=[\"']", text), [])
                self.assertNotIn("javascript:", text)

    def test_everything_it_loads_is_on_this_origin(self):
        urls = [a.get("src") or a.get("href") for t, a in self.page.tags if t in ("script", "link", "img")]
        self.assertTrue(urls)
        for url in urls:
            with self.subTest(url):
                self.assertRegex(url, r"^/(static/|manifest\.webmanifest$)")
                self.assertTrue((STATIC / url.removeprefix("/static/").removeprefix("/")).is_file(), "the file exists")
        self.assertNotRegex(self.html, r"https?://")

    def test_forms_never_put_a_password_in_the_address(self):
        """If the script failed to load, submitting must not GET the page with the password in the query string, and
        there is no `action` that would post the fields anywhere."""
        forms = self.page.all("form")
        self.assertEqual([f.get("id") for f in forms], ["signInForm", "changeForm"])
        for f in forms:
            with self.subTest(f["id"]):
                self.assertEqual(f.get("method"), "post")
                self.assertNotIn("action", f)
                self.assertIn("hidden", f, "shown by the script once it knows who is asking")

    def test_fields_are_labelled_and_hinted(self):
        """Screen readers and password managers: each visible field has a <label for>, the right autocomplete, and
        the username is not capitalised or spell-checked by a phone keyboard."""
        inputs = {i["id"]: i for i in self.page.all("input")}
        labels = {a.get("for") for a in self.page.all("label")}
        self.assertEqual(set(inputs), {"username", "password", "changeUser", "pwCurrent", "pwNew", "pwAgain"})
        for name, field in inputs.items():
            with self.subTest(name):
                if "hidden" not in field:
                    self.assertIn(name, labels)
        want = {"username": "username", "password": "current-password", "changeUser": "username",
                "pwCurrent": "current-password", "pwNew": "new-password", "pwAgain": "new-password"}
        self.assertEqual({k: v.get("autocomplete") for k, v in inputs.items()}, want)
        self.assertEqual({k for k, v in inputs.items() if v.get("type") == "password"}, {"password", "pwCurrent", "pwNew", "pwAgain"})
        self.assertEqual((inputs["username"].get("autocapitalize"), inputs["username"].get("spellcheck")), ("none", "false"))
        self.assertEqual(inputs["pwNew"].get("minlength"), "12")
        self.assertEqual(inputs["pwNew"].get("aria-describedby"), "pwHint")
        self.assertIn('id="pwHint"', self.html)

    def test_structure_for_assistive_technology(self):
        self.assertIn('<html lang="en">', self.html)
        self.assertEqual(len(self.page.all("h1")), 1)
        self.assertEqual(len(self.page.all("main")), 1)
        ids = {a["id"] for _, a in self.page.tags if "id" in a}
        for f in self.page.all("form"):
            self.assertIn(f.get("aria-labelledby"), ids)
        alerts = [a for _, a in self.page.tags if a.get("role") == "alert"]
        self.assertEqual({a["id"] for a in alerts}, {"signInErr", "changeErr"}, "errors are announced")
        self.assertIn('role="status"', self.html)
        self.assertIn("<noscript>", self.html)
        self.assertIn('name="viewport" content="width=device-width, initial-scale=1"', self.html)
        logo = self.page.all("img")[0]
        self.assertEqual(logo.get("alt"), "", "the logo is decoration beside the word Lesto")

    def test_thumb_sized_controls(self):
        """Phone width: the fields and buttons of the login page are at least 44 px tall, and 16 px text keeps iOS
        from zooming the page on focus."""
        css = (STATIC / "app.css").read_text()
        self.assertRegex(css, r"\.login input \{ min-height: 46px; font-size: 16px;")
        self.assertRegex(css, r"\.login button\.primary \{ min-height: 48px;")
        self.assertRegex(css, r"\.login button\.ghost \{ min-height: 44px;")

    def test_there_is_no_service_worker(self):
        """Nothing registers one, so no login page and no signed-in API answer can be served from a worker's cache.
        If one is ever added, it must leave /static/login.html and /api/ alone (and this test says where to look)."""
        for path in [*STATIC.glob("*.js"), *STATIC.glob("*.html"), *STATIC.glob("js/*.js"), STATIC / "manifest.webmanifest"]:
            with self.subTest(path.name):
                text = path.read_text()
                self.assertNotIn("serviceWorker", text)
                self.assertNotRegex(text, r"\bcaches\.(open|match)\b")
        self.assertEqual([p.name for p in STATIC.glob("*sw*.js")] + [p.name for p in STATIC.glob("*worker*.js")], [])


class LoginPageServed(unittest.TestCase):
    """The page and the answers its script reads, on a server that has users."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env=FAST).start()
        cls.addClassCleanup(cls.srv.cleanup)
        cls.srv.ok("POST", "/api/projects", {"key": "TP", "name": "Test project"})  # still token-free: no user yet
        add_user(cls.srv, "alice", "--admin")
        add_user(cls.srv, "bob")
        add_user(cls.srv, "vera", "--role", "viewer")

    def csp(self, headers):
        return dict((d.strip().split(" ", 1) + [""])[:2] for d in headers["Content-Security-Policy"].split(";"))

    def test_served_without_a_session_under_the_csp_and_never_cached(self):
        for path in ("/static/login.html", "/static/js/login.js", "/static/js/session.js", "/static/boot.js", "/static/app.css"):
            with self.subTest(path):
                status, h, body = get(self.srv, path)
                self.assertEqual(status, 200)
                self.assertEqual(body, (STATIC / path.removeprefix("/static/")).read_bytes())
                self.assertEqual(h["Cache-Control"], "no-store")
                csp = self.csp(h)
                self.assertEqual((csp["default-src"], csp["script-src"], csp["style-src-elem"]), ("'none'", "'self'", "'self'"))
                self.assertEqual((csp["connect-src"], csp["form-action"], csp["frame-ancestors"]), ("'self'", "'self'", "'none'"))
                self.assertEqual(h["X-Frame-Options"], "DENY")
        status, h, _ = get(self.srv, "/static/login.html")
        self.assertEqual(h["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(get(self.srv, "/static/js/login.js")[1]["Content-Type"], "text/javascript; charset=utf-8")

    def test_the_board_shell_loads_and_its_first_question_is_refused(self):
        """Without a session the board's page still comes (it holds no data), and GET /me says 401: that is what
        sends js/api.js to the login page. The login page's own questions (/meta is not one) get the same 401."""
        status, h, body = get(self.srv, "/")
        self.assertEqual((status, body), (200, (STATIC / "index.html").read_bytes()))
        self.assertEqual(h["Cache-Control"], "no-store")
        for path in ("/me", "/projects", "/projects/TP/board", "/events?order=desc&limit=1"):
            with self.subTest(path):
                status, h, _ = get(self.srv, V1 + path)
                self.assertEqual(status, 401)
                self.assertEqual(h["Cache-Control"], "no-store")
        self.assertEqual(get(self.srv, V1 + "/health")[0], 200, "the banner's poll needs no login")

    def test_sign_in_needs_the_pages_own_origin_and_sets_an_httponly_cookie(self):
        c = Client(self.srv, origin=False)
        same = (("Sec-Fetch-Site", "same-origin"),)  # what a browser sends for the login page's own fetch
        body = {"username": "alice", "password": PW}
        self.assertEqual(error_code(c.call("POST", V1 + "/session", body, headers=(("Sec-Fetch-Site", "cross-site"),))),
                         (403, "origin_not_allowed"))
        self.assertEqual(error_code(c.call("POST", V1 + "/session", body)), (403, "origin_not_allowed"))
        self.assertEqual(error_code(c.call("POST", V1 + "/session", {**body, "password": PW + "x"}, headers=same)),
                         (401, "unauthenticated"))
        r = c.call("POST", V1 + "/session", body, headers=same)
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual((r.body["principal"], r.body["scope"], r.body["auth"]), ("alice", "admin", "session"))
        self.assertEqual((r.body["user"]["role"], r.body["user"]["must_change_password"]), ("admin", False))
        cookie = r.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie, "the page's script can't read the session id")
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Path=/", cookie)
        me = c.call("GET", V1 + "/me")
        self.assertEqual((me.status, me.body["auth"], me.headers["cache-control"]), (200, "session", "no-store"))

    def test_a_browser_change_without_actor_is_the_users_own(self):
        """ADR-0017 §8: the page sends no `actor` when signed in. The change is stored as principal = username,
        agent = null, for a ticket, a comment and the history."""
        c = Client(self.srv, origin=False)
        same = (("Sec-Fetch-Site", "same-origin"),)
        self.assertEqual(c.call("POST", V1 + "/session", {"username": "bob", "password": PW}, headers=same).status, 200)
        t = c.call("POST", V1 + "/projects/TP/tickets", {"title": "From the board"}, headers=same)
        self.assertEqual(t.status, 201, t.body)
        self.assertEqual(t.body["created_by"], {"principal": "bob", "agent": None, "display": "bob", "service": False})
        key = t.body["key"]
        self.assertEqual(c.call("PATCH", f"{V1}/tickets/{key}", {"status": "in_progress", "comment": "on it"}, headers=same).status, 200)
        comment = c.call("GET", f"{V1}/tickets/{key}/comments").body["items"][0]
        self.assertEqual(comment["author"], {"principal": "bob", "agent": None, "display": "bob", "service": False})
        history = c.call("GET", f"{V1}/tickets/{key}/history").body["items"]
        self.assertEqual({(h["actor"]["principal"], h["actor"]["agent"]) for h in history}, {("bob", None)})
        self.assertEqual(c.call("DELETE", f"{V1}/tickets/{key}?", headers=same).status, 204,
                         "the page's delete with no actor ends in a bare '?'")
        self.assertEqual(error_code(c.call("POST", V1 + "/projects/TP/tickets", {"title": "x"},
                                           headers=(("Sec-Fetch-Site", "cross-site"),))), (403, "origin_not_allowed"))

    def test_roles_as_the_page_hides_them(self):
        """What js/session.js can() assumes: a viewer reads and can't write; a member writes, but not what is the
        admins' (workflows, deleting a project, a project's path and workflow)."""
        same = (("Sec-Fetch-Site", "same-origin"),)

        def client(name):
            c = Client(self.srv, origin=False)
            self.assertEqual(c.call("POST", V1 + "/session", {"username": name, "password": PW}, headers=same).status, 200)
            return c

        vera, bob, alice = client("vera"), client("bob"), client("alice")
        self.assertEqual(vera.call("GET", V1 + "/me").body["scope"], "read")
        self.assertEqual(vera.call("GET", V1 + "/projects/TP/board").status, 200)
        self.assertEqual(vera.call("GET", V1 + "/workflows").status, 200)
        refused = (403, "insufficient_scope")
        self.assertEqual(error_code(vera.call("POST", V1 + "/projects/TP/tickets", {"title": "x"}, headers=same)), refused)
        self.assertEqual(error_code(vera.call("PATCH", V1 + "/projects/TP", {"archived": True}, headers=same)), refused)
        self.assertEqual(error_code(vera.call("POST", V1 + "/projects/TP/labels/rename", {"from": "a", "to": "b"}, headers=same)), refused)
        self.assertEqual(bob.call("GET", V1 + "/me").body["scope"], "write")
        self.assertEqual(bob.call("PATCH", V1 + "/projects/TP", {"description": "by bob"}, headers=same).status, 200)
        self.assertEqual(error_code(bob.call("PATCH", V1 + "/projects/TP", {"path": "/tmp/somewhere"}, headers=same)), refused)
        self.assertEqual(error_code(bob.call("PUT", V1 + "/projects/TP/workflow", {"workflow": 1}, headers=same)), refused)
        self.assertEqual(error_code(bob.call("DELETE", V1 + "/projects/TP?", headers=same)), refused)
        self.assertEqual(error_code(bob.call("GET", V1 + "/users")), refused)
        self.assertEqual(error_code(bob.call("POST", V1 + "/workflows", {"name": "x", "statuses": []}, headers=same)), refused)
        self.assertEqual(alice.call("GET", V1 + "/me").body["scope"], "admin")
        self.assertEqual(alice.call("PATCH", V1 + "/projects/TP", {"path": ""}, headers=same).status, 200)


class OneTimePasswordAndLogout(unittest.TestCase):
    """The forced change, as the login page does it, then logout."""

    def setUp(self):
        self.srv = Server(extra_env=FAST).start()
        self.addCleanup(self.srv.cleanup)
        self.srv.ok("POST", "/api/projects", {"key": "TP", "name": "Test project"})
        add_user(self.srv, "alice", "--admin")
        add_user(self.srv, "carol", "--must-change")

    def test_only_me_and_the_password_change_answer_then_everything(self):
        same = (("Sec-Fetch-Site", "same-origin"),)
        c = Client(self.srv, origin=False)
        r = c.call("POST", V1 + "/session", {"username": "carol", "password": PW}, headers=same)
        self.assertEqual((r.status, r.body["user"]["must_change_password"]), (200, True), "the page shows the password form")
        self.assertEqual(c.call("GET", V1 + "/me").body["user"]["must_change_password"], True)
        for path in ("/projects", "/projects/TP/board", "/events?order=desc&limit=1"):
            self.assertEqual(error_code(c.call("GET", V1 + path)), (403, "insufficient_scope"), path)
        self.assertEqual(c.call("GET", V1 + "/meta").status, 200)
        wrong = c.call("POST", V1 + "/me/password", {"current_password": PW + "x", "new_password": PW2}, headers=same)
        self.assertEqual(wrong.status, 400)
        self.assertIn("current", wrong.body["error"]["message"], "the page shows the one-time password field again")
        short = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": "short"}, headers=same)
        self.assertEqual(short.status, 400)
        old = c.cookie
        done = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2}, headers=same)
        self.assertEqual(done.status, 204)
        self.assertNotEqual(c.cookie, old, "the answer carries a new session; the page goes on to the board with it")
        me = c.call("GET", V1 + "/me").body
        self.assertEqual((me["user"]["must_change_password"], me["scope"]), (False, "write"))
        self.assertEqual(c.call("GET", V1 + "/projects/TP/board").status, 200)
        # sign out: the session is gone on the server, and the page's next question is a 401 again
        out = c.call("DELETE", V1 + "/session", headers=same)
        self.assertEqual(out.status, 204)
        self.assertIn("Max-Age=0", out.headers["set-cookie"])
        self.assertEqual(c.call("GET", V1 + "/me", cookie=old).status, 401)
        self.assertEqual(c.call("GET", V1 + "/me").status, 401)

    def test_an_admin_reset_sends_the_user_back_to_the_login_page(self):
        """An admin resets a password (the API; the screen for it is TKT-246): the user's sessions end, so their
        open board gets 401 and goes to the login page, and the new password is a one-time one."""
        same = (("Sec-Fetch-Site", "same-origin"),)
        admin, carol = Client(self.srv, origin=False), Client(self.srv, origin=False)
        self.assertEqual(admin.call("POST", V1 + "/session", {"username": "alice", "password": PW}, headers=same).status, 200)
        self.assertEqual(carol.call("POST", V1 + "/session", {"username": "carol", "password": PW}, headers=same).status, 200)
        r = admin.call("PATCH", V1 + "/users/carol", {"password": "abcd-efgh-jkmn-pqrs"}, headers=same)
        self.assertEqual((r.status, r.body["must_change_password"]), (200, True))
        self.assertEqual(carol.call("GET", V1 + "/me").status, 401)
        again = Client(self.srv, origin=False)
        r = again.call("POST", V1 + "/session", {"username": "carol", "password": "abcd-efgh-jkmn-pqrs"}, headers=same)
        self.assertEqual((r.status, r.body["user"]["must_change_password"]), (200, True))


class NoUsersIsAsBefore(ServerTestCase):
    """An instance with no users and no LESTO_AUTH: token-free on loopback, and the page is told so."""

    def test_me_says_none_and_nothing_asks_for_a_login(self):
        status, h, body = get(self.srv, V1 + "/me")
        self.assertEqual(status, 200)
        me = self.srv.get(V1 + "/me")
        self.assertEqual(me, {"principal": "local", "scope": "admin", "auth": "none", "user": None},
                         "the page shows no account button and hides nothing")
        self.project()
        self.assertEqual(get(self.srv, V1 + "/projects/TP/board")[0], 200)
        t = self.srv.ok("POST", V1 + "/projects/TP/tickets", {"title": "As always", "actor": "web"})
        self.assertEqual(t["created_by"], {"principal": "local", "agent": "web", "display": "web", "service": False}, "the board still names itself")
        c = Client(self.srv, origin=False)
        r = c.call("POST", V1 + "/session", {"username": "alice", "password": PW}, headers=(("Sec-Fetch-Site", "same-origin"),))
        self.assertEqual(error_code(r), (409, "conflict"), "the login page says the first user is made at the terminal")
        self.assertEqual(get(self.srv, "/static/login.html")[0], 200)


if __name__ == "__main__":
    unittest.main()
