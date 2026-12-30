"""Own tokens and sessions (TKT-295; ADR-0017 §8, §10 amendment) against throwaway servers.

Every user manages their own tokens, whatever the role: GET/POST /api/v1/me/tokens, DELETE /api/v1/me/tokens/{id}.
The contract suite (tests/test_api_contract.py) walks the operations against the OpenAPI document and runs the scope
matrix (a service token and token-free mode get 409); this file covers the rules:
- the new token's scope is capped by the caller's role; the token then acts as the user
- only a login session creates a token or ends the other sessions (a token gets 403 session_required)
- the limits: name, expiry, one live token per name, LESTO_MAX_TOKENS_PER_USER
- revoking: one's own (also the token in use), never someone else's (404)
- lists: own tokens only, no secret; GET /tokens?user= for admins
- DELETE /me/sessions keeps the current session; DELETE /users/{username}/sessions ends them all, tokens stay
- a one-time-password session reaches none of it; the secret and its hash never reach server.log
- expiry by role (TKT-318): a member's or viewer's own token must expire, at most 366 days ahead; an admin's may
  never expire or last 3650 days; POST /tokens (admins) and tokens made before the rule are untouched
- dead tokens (TKT-326): creating a token deletes the caller's revoked and expired tokens beyond the newest 20, in
  the same transaction; the events stay; nobody else's rows, no service token, no live token goes
"""
import hashlib
import json
import statistics
import time
import unittest
from datetime import datetime, timedelta, timezone

from harness import Server
from test_account_events import feed
from test_accounts import FAST, PW, V1, Client, WithUsers, add_user, error_code, logged_in

TOKENS = V1 + "/me/tokens"


def stamp(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def new(name, scope="read"):
    """The body of a create that any role may send: with an expiry (TKT-318)."""
    return {"name": name, "scope": scope, "expires_at": stamp(30)}


def make(client, name, scope="read", **extra):
    """A token of the caller's own. It expires in 30 days unless the test says otherwise: a member or viewer must
    set an expiry (TKT-318)."""
    extra.setdefault("expires_at", stamp(30))
    r = client.call("POST", TOKENS, {"name": name, "scope": scope, **extra})
    assert r.status == 201, r.body
    return r.body


class OwnTokens(WithUsers):
    def user(self, name, role="member"):
        """A fresh user, signed in."""
        self.new_user(name, role)
        return logged_in(self.srv, name)

    def test_each_role_creates_tokens_within_its_scope_only(self):
        api = Client(self.srv, origin=False)
        for name, role, allowed, refused in (("ot-viewer", "viewer", ["read"], ["write", "admin"]),
                                             ("ot-member", "member", ["read", "write"], ["admin"]),
                                             ("ot-admin", "admin", ["read", "write", "admin"], [])):
            c = self.user(name, role)
            for scope in refused:
                with self.subTest(role=role, refused=scope):
                    r = c.call("POST", TOKENS, {"name": f"too much {scope}", "scope": scope})
                    self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
                    self.assertEqual(r.body["error"]["field"], "scope")
                    self.assertEqual(r.body["error"]["details"][0]["code"], "invalid_value")
            for scope in allowed:
                with self.subTest(role=role, allowed=scope):
                    until = stamp(90)
                    r = c.call("POST", TOKENS, {"name": f"my {scope}", "scope": scope, "actor": "setup-script",
                                                "expires_at": until})
                    self.assertEqual(r.status, 201, r.body)
                    t = r.body
                    self.assertEqual(r.headers["location"], f"{TOKENS}/{t['id']}")
                    self.assertEqual((t["user"], t["scope"], t["name"], t["expires_at"], t["revoked_at"]),
                                     (name, scope, f"my {scope}", until, None))
                    self.assertEqual(t["created_by"], {"principal": name, "agent": "setup-script",
                                                       "display": f"{name} via setup-script", "service": False})
                    self.assertRegex(t["secret"], r"^lsto_[A-Za-z0-9_-]{40,}$")
                    me = api.call("GET", V1 + "/me", token=t["secret"]).body
                    self.assertEqual((me["principal"], me["scope"], me["auth"]), (name, scope, "token"))
            self.assertEqual(len(c.call("GET", TOKENS).body["items"]), len(allowed), "a refusal creates nothing")

    def test_the_cap_is_the_role_as_it_is_now(self):
        c = self.user("ot-demoted", "admin")
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/ot-demoted", {"role": "viewer"}).status, 200)
        self.assertEqual(error_code(c.call("POST", TOKENS, {"name": "w", "scope": "write"})),
                         (400, "validation_failed"))
        self.assertEqual(c.call("POST", TOKENS, new("r")).status, 201)

    def test_only_a_session_creates_a_token_or_ends_sessions(self):
        c = self.user("ot-stolen", "admin")
        secret = make(c, "the stolen one", "admin")["secret"]
        api = Client(self.srv, origin=False)
        r = api.call("POST", TOKENS, {"name": "minted by a token", "scope": "read"}, token=secret)
        self.assertEqual(error_code(r), (403, "session_required"), r.body)
        self.assertNotIn("scope", r.body["error"], "not a scope problem: an admin token is refused too")
        self.assertEqual(error_code(api.call("DELETE", V1 + "/me/sessions", token=secret)), (403, "session_required"))
        listed = api.call("GET", TOKENS, token=secret)
        self.assertEqual((listed.status, [t["name"] for t in listed.body["items"]]), (200, ["the stolen one"]))
        self.assertEqual(c.call("GET", V1 + "/me").status, 200, "the session was not ended")

    def test_a_cookie_write_must_still_come_from_this_site(self):
        c = self.user("ot-csrf")
        r = c.call("POST", TOKENS, {"name": "x", "scope": "read"}, origin=False)
        self.assertEqual(error_code(r), (403, "origin_not_allowed"))
        self.assertEqual(c.call("GET", TOKENS).body["items"], [])

    def test_a_service_token_is_not_a_user(self):
        svc = self.admin.call("POST", V1 + "/tokens", {"name": "ot-service", "scope": "admin"}).body
        api = Client(self.srv, origin=False)
        for method, path, body in (("GET", TOKENS, None), ("POST", TOKENS, {"name": "x", "scope": "read"}),
                                   ("DELETE", f"{TOKENS}/{svc['id']}", None), ("DELETE", V1 + "/me/sessions", None)):
            with self.subTest(method=method, path=path):
                r = api.call(method, path, body, token=svc["secret"])
                self.assertEqual(error_code(r), (409, "conflict"), r.body)
                self.assertIn("not made as a user", r.body["error"]["message"])
        self.assertEqual(api.call("GET", V1 + "/me", token=svc["secret"]).status, 200, "it was not revoked")

    def test_name_and_expiry_rules(self):
        c = self.user("ot-rules")
        for body, field in (({"name": "   ", "scope": "read"}, "name"),
                            ({"name": "n" * 101, "scope": "read"}, "name"),
                            ({"scope": "read"}, "name"),
                            ({"name": "x"}, "scope"),
                            ({"name": "x", "scope": "root"}, "scope"),
                            ({"name": "x", "scope": "read", "expires_at": stamp(-1)}, "expires_at"),
                            ({"name": "x", "scope": "read", "expires_at": stamp(3651)}, "expires_at"),
                            ({"name": "x", "scope": "read", "expires_at": "next year"}, "expires_at")):
            with self.subTest(body=body):
                r = c.call("POST", TOKENS, body)
                self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
                self.assertEqual(r.body["error"]["field"], field)
        self.assertEqual(c.call("GET", TOKENS).body["items"], [])
        t = make(c, "n" * 100, expires_at=stamp(365))
        self.assertIsNotNone(t["expires_at"])
        self.assertEqual(make(c, "  trimmed  ")["name"], "trimmed")

    def test_a_name_is_unique_among_the_users_live_tokens(self):
        c, other = self.user("ot-names"), self.user("ot-names-2")
        first = make(c, "Laptop")
        r = c.call("POST", TOKENS, new("laptop"))
        self.assertEqual(error_code(r), (409, "already_exists"), r.body)
        self.assertEqual(r.body["error"]["field"], "name")
        make(other, "Laptop")  # another user's names are their own
        self.assertEqual(c.call("DELETE", f"{TOKENS}/{first['id']}").status, 204)
        make(c, "laptop")  # a revoked token frees its name

    def test_an_idempotency_key_never_replays_a_secret(self):
        c = self.user("ot-idem")
        key = [("Idempotency-Key", "ot-idem-key-1")]
        first = c.call("POST", TOKENS, new("once"), headers=key)
        again = c.call("POST", TOKENS, new("once"), headers=key)
        self.assertEqual((first.status, error_code(again)), (201, (409, "already_exists")))
        self.assertNotIn("idempotent-replayed", again.headers)

    def test_revoke_own_never_someone_elses(self):
        c, other = self.user("ot-rev"), self.user("ot-rev-2")
        mine, theirs = make(c, "mine", "write"), make(other, "theirs")
        api = Client(self.srv, origin=False)
        for tid in (theirs["id"], 999999999, "abc", "0", "-1"):
            with self.subTest(id=tid):
                self.assertEqual(error_code(c.call("DELETE", f"{TOKENS}/{tid}")), (404, "not_found"))
        self.assertEqual(api.call("GET", V1 + "/me", token=theirs["secret"]).status, 200, "still works")
        self.assertEqual(error_code(c.call("DELETE", f"{TOKENS}/{mine['id']}", origin=False)),
                         (403, "origin_not_allowed"))
        self.assertEqual(c.call("DELETE", f"{TOKENS}/{mine['id']}?actor=cleanup").status, 204)
        self.assertEqual(error_code(api.call("GET", V1 + "/me", token=mine["secret"])), (401, "unauthenticated"))
        self.assertEqual(error_code(c.call("DELETE", f"{TOKENS}/{mine['id']}")), (404, "not_found"), "already revoked")
        shown = c.call("GET", TOKENS).body["items"]
        self.assertEqual([(t["id"], t["revoked_at"] is not None) for t in shown], [(mine["id"], True)])

    def test_a_token_may_revoke_itself_and_its_siblings(self):
        c = self.user("ot-self")
        a, b = make(c, "a"), make(c, "b")
        api = Client(self.srv, origin=False)
        self.assertEqual(api.call("DELETE", f"{TOKENS}/{b['id']}", token=a["secret"]).status, 204)
        self.assertEqual(api.call("DELETE", f"{TOKENS}/{a['id']}", token=a["secret"]).status, 204)
        self.assertEqual(error_code(api.call("GET", TOKENS, token=a["secret"])), (401, "unauthenticated"))

    def test_lists_show_own_tokens_without_secrets_and_admins_filter_by_user(self):
        c, other = self.user("ot-list"), self.user("ot-list-2")
        made = [make(c, f"t{i}", "write" if i else "read", expires_at=stamp(30)) for i in range(3)]
        make(other, "not yours")
        by_admin = self.admin.call("POST", V1 + "/tokens", {"name": "from the admin", "scope": "read",
                                                            "user": "ot-list"}).body
        api = Client(self.srv, origin=False)
        api.call("GET", V1 + "/me", token=made[0]["secret"])
        page = c.call("GET", TOKENS)
        self.assertEqual(page.status, 200, page.body)
        items = page.body["items"]
        self.assertEqual([t["name"] for t in items], ["t0", "t1", "t2", "from the admin"])
        self.assertEqual({t["user"] for t in items}, {"ot-list"})
        self.assertIsNotNone(items[0]["last_used_at"], "a use that is not flushed yet shows already")
        self.assertEqual(items[3]["created_by"]["principal"], "alice")
        self.assertEqual(set(items[0]), set(made[0]) - {"secret"})
        text = json.dumps(page.body)
        for t in made + [by_admin]:
            self.assertNotIn(t["secret"], text)
            self.assertNotIn(hashlib.sha256(t["secret"].encode()).hexdigest(), text)
        # pages
        seen, cursor = [], None
        for _ in range(10):
            r = c.call("GET", TOKENS + "?limit=3" + (f"&cursor={cursor}" if cursor else ""))
            seen += [t["id"] for t in r.body["items"]]
            cursor = r.body["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(seen, [t["id"] for t in items])
        first = c.call("GET", TOKENS + "?limit=1").body["next_cursor"]
        self.assertEqual(error_code(other.call("GET", TOKENS + f"?cursor={first}")), (400, "invalid_cursor"),
                         "a cursor belongs to its user's list")
        # the admin's filter
        r = self.admin.call("GET", V1 + "/tokens?user=OT-List")
        self.assertEqual((r.status, r.body["items"]), (200, items))
        everything = self.admin.call("GET", V1 + "/tokens?limit=200").body["items"]
        self.assertLess(len(items), len(everything))
        self.assertLessEqual({t["id"] for t in items}, {t["id"] for t in everything})
        r = self.admin.call("GET", V1 + "/tokens?user=ot-list&limit=2")
        more = self.admin.call("GET", V1 + f"/tokens?user=ot-list&limit=2&cursor={r.body['next_cursor']}")
        self.assertEqual([t["id"] for t in r.body["items"] + more.body["items"]], [t["id"] for t in items])
        self.assertEqual(error_code(self.admin.call("GET", V1 + f"/tokens?cursor={r.body['next_cursor']}")),
                         (400, "invalid_cursor"), "a cursor belongs to its filter")
        r = self.admin.call("GET", V1 + "/tokens?user=nobody-here")
        self.assertEqual(error_code(r), (400, "validation_failed"))
        self.assertEqual(r.body["error"]["field"], "user")
        self.assertEqual(error_code(c.call("GET", V1 + "/tokens?user=ot-list")), (403, "insufficient_scope"))

    def test_the_owner_row_id_never_leaves_the_server(self):
        """The token list read carries user_id (TKT-320: one read tells a service token from a user's); no answer,
        event or command-line listing does."""
        from test_tokens import lesto
        c = self.user("ot-noleak")
        mine = make(c, "noleak mine")
        service = self.admin.call("POST", V1 + "/tokens", {"name": "noleak-service", "scope": "admin"}).body
        for_user = self.admin.call("POST", V1 + "/tokens", {"name": "noleak given", "scope": "read",
                                                            "user": "ot-noleak"}).body
        keys = {"id", "name", "scope", "user", "created_by", "created_at", "expires_at", "revoked_at", "last_used_at"}
        for made in (mine, service, for_user):
            self.assertEqual(set(made), keys | {"secret"})
        own = c.call("GET", TOKENS).body
        everything = self.admin.call("GET", V1 + "/tokens?limit=200").body
        filtered = self.admin.call("GET", V1 + "/tokens?user=ot-noleak").body
        for page in (own, everything, filtered):
            self.assertTrue(page["items"])
            for item in page["items"]:
                self.assertEqual(set(item), keys)
        self.assertEqual({t["name"]: t["user"] for t in everything["items"] if t["name"].startswith("noleak")},
                         {"noleak mine": "ot-noleak", "noleak-service": None, "noleak given": "ot-noleak"})
        self.assertEqual(c.call("DELETE", f"{TOKENS}/{mine['id']}").status, 204)
        events = [e for e in feed(self.admin, "&type=account.token_created,account.token_revoked")
                  if e["data"]["token"]["name"].startswith("noleak")]
        self.assertEqual(len(events), 4)
        for e in events:
            self.assertEqual(set(e["data"]["token"]), {"id", "name", "scope", "user", "expires_at"})
        over_the_api = lesto(self.srv, "token", "list", token=service["secret"])
        on_the_machine = lesto(self.srv, "token", "list", "--local")
        line = r"(?m)^ +%d  %s +(read|write|admin) +(live|revoked) +created \S+  last used \S+  expires \S+$"
        for listed in (over_the_api, on_the_machine):
            for t in (mine, service, for_user):
                self.assertRegex(listed.stdout, line % (t["id"], t["name"]))
        told = json.dumps([mine, service, for_user, own, everything, filtered, events]) + over_the_api.stdout \
            + over_the_api.stderr + on_the_machine.stdout + on_the_machine.stderr
        self.assertNotIn("user_id", told)

    def test_sign_out_everywhere_else_keeps_this_session(self):
        here = self.user("ot-sess")
        there, elsewhere = logged_in(self.srv, "ot-sess"), logged_in(self.srv, "ot-sess")
        bystander = self.user("ot-sess-2")
        secret = make(here, "survives")["secret"]
        self.assertEqual(error_code(here.call("DELETE", V1 + "/me/sessions", origin=False)),
                         (403, "origin_not_allowed"))
        self.assertEqual(there.call("GET", V1 + "/me").status, 200)
        self.assertEqual(here.call("DELETE", V1 + "/me/sessions").status, 204)
        for gone in (there, elsewhere):
            self.assertEqual(error_code(gone.call("GET", V1 + "/me")), (401, "unauthenticated"))
        for kept in (here, bystander):
            self.assertEqual(kept.call("GET", V1 + "/me").status, 200)
        self.assertEqual(Client(self.srv).call("GET", V1 + "/me", token=secret).status, 200, "tokens are not sessions")
        self.assertEqual(here.call("DELETE", V1 + "/me/sessions").status, 204, "nothing left to end is fine")

    def test_an_admin_signs_a_user_out_everywhere(self):
        a, b = self.user("ot-out"), logged_in(self.srv, "ot-out")
        bystander = self.user("ot-out-2")
        secret = make(a, "survives")["secret"]
        self.assertEqual(error_code(a.call("DELETE", V1 + "/users/ot-out-2/sessions")), (403, "insufficient_scope"))
        self.assertEqual(error_code(self.admin.call("DELETE", V1 + "/users/nobody-here/sessions")),
                         (404, "not_found"))
        self.assertEqual(self.admin.call("DELETE", V1 + "/users/OT-Out/sessions?actor=helpdesk").status, 204)
        for gone in (a, b):
            self.assertEqual(error_code(gone.call("GET", V1 + "/me")), (401, "unauthenticated"))
        self.assertEqual(bystander.call("GET", V1 + "/me").status, 200)
        self.assertEqual(self.admin.call("GET", V1 + "/me").status, 200)
        self.assertEqual(Client(self.srv).call("GET", V1 + "/me", token=secret).status, 200, "tokens stay")
        self.assertEqual(logged_in(self.srv, "ot-out").call("GET", V1 + "/me").status, 200, "can sign in again")
        self.assertEqual(self.admin.call("DELETE", V1 + "/users/ot-out-2/sessions").status, 204)

    def test_a_one_time_password_session_reaches_none_of_it(self):
        r = self.admin.call("POST", V1 + "/users", {"username": "ot-fresh", "password": PW, "role": "admin"})
        self.assertTrue(r.body["must_change_password"])
        c = logged_in(self.srv, "ot-fresh")
        for method, path, body in (("GET", TOKENS, None), ("POST", TOKENS, {"name": "x", "scope": "read"}),
                                   ("DELETE", TOKENS + "/1", None), ("DELETE", V1 + "/me/sessions", None)):
            with self.subTest(method=method, path=path):
                self.assertEqual(error_code(c.call(method, path, body)), (403, "insufficient_scope"))
        self.assertEqual(self.admin.call("GET", V1 + "/tokens?user=ot-fresh").body["items"], [])

    def test_a_disabled_users_own_tokens_stop(self):
        c = self.user("ot-off")
        secret = make(c, "mine", "write")["secret"]
        api = Client(self.srv, origin=False)
        self.assertEqual(api.call("GET", V1 + "/projects", token=secret).status, 200)
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/ot-off", {"disabled": True}).status, 200)
        self.assertEqual(error_code(api.call("GET", V1 + "/projects", token=secret)), (401, "unauthenticated"))
        self.assertEqual(error_code(api.call("GET", TOKENS, token=secret)), (401, "unauthenticated"))


class ExpiryByRole(WithUsers):
    """TKT-318: only an admin's own token may never expire. A member or viewer sets an expiry, at most 366 days
    ahead. The rule is on POST /me/tokens at creation: what an admin creates through POST /tokens, and tokens that
    exist already, are left as they are."""
    RULE = "members and viewers must set an expiry, at most 366 days ahead"

    def user(self, name, role="member"):
        self.new_user(name, role)
        return logged_in(self.srv, name)

    def refused(self, r, code):
        self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
        err = r.body["error"]
        self.assertEqual((err["field"], err["message"]), ("expires_at", self.RULE))
        self.assertEqual(err["details"], [{"field": "expires_at", "code": code, "message": self.RULE}])

    def test_a_member_or_viewer_must_set_an_expiry_of_at_most_366_days(self):
        for role in ("member", "viewer"):
            c = self.user(f"ex-{role}", role)
            with self.subTest(role=role, expires_at="omitted"):
                self.refused(c.call("POST", TOKENS, {"name": "forever", "scope": "read"}), "required")
            with self.subTest(role=role, expires_at=None):
                self.refused(c.call("POST", TOKENS, {"name": "forever", "scope": "read", "expires_at": None}),
                             "required")
            for days in (367, 3650):
                with self.subTest(role=role, days=days):
                    self.refused(c.call("POST", TOKENS, {"name": "long", "scope": "read", "expires_at": stamp(days)}),
                                 "invalid_value")
            self.assertEqual(c.call("GET", TOKENS).body["items"], [], "a refusal creates nothing")
            for days in (30, 90, 365, 366):  # the web form's three choices, and the longest the server takes
                with self.subTest(role=role, days=days):
                    until = stamp(days)
                    self.assertEqual(make(c, f"{days} days", expires_at=until)["expires_at"], until)

    def test_the_limit_is_a_moment_in_utc(self):
        """expires_at is UTC ("Z") only, so the limit can't be read against another timezone's clock: an offset
        is refused as malformed, whichever side of the limit it is on. Fractions of a second are accepted."""
        c = self.user("ex-zones")
        at = datetime.now(timezone.utc).replace(microsecond=0)
        local = lambda moment, hours: ((moment + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
                                       + f"{'+' if hours >= 0 else '-'}{abs(hours):02d}:00")
        inside, outside = at + timedelta(days=366, minutes=-5), at + timedelta(days=366, hours=2)
        for moment in (inside, outside):  # at -08:00 `outside` reads as 365 days and 18 hours ahead
            for hours in (4, -8, 0):
                with self.subTest(moment=moment, offset=hours):
                    r = c.call("POST", TOKENS, {"name": "zoned", "scope": "read", "expires_at": local(moment, hours)})
                    self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
                    self.assertEqual(r.body["error"]["field"], "expires_at")
        self.assertEqual(c.call("GET", TOKENS).body["items"], [])
        t = make(c, "fraction", expires_at=inside.strftime("%Y-%m-%dT%H:%M:%S.250Z"))
        self.assertEqual(t["expires_at"][:19], inside.strftime("%Y-%m-%dT%H:%M:%S"))
        self.refused(c.call("POST", TOKENS, {"name": "outside", "scope": "read",
                                             "expires_at": outside.strftime("%Y-%m-%dT%H:%M:%SZ")}), "invalid_value")
        self.refused(c.call("POST", TOKENS, {"name": "outside", "scope": "read",
                                             "expires_at": outside.strftime("%Y-%m-%dT%H:%M:%S.999Z")}),
                     "invalid_value")

    def test_a_past_or_malformed_expiry_is_refused_for_every_role(self):
        for name, role in (("ex-bad-member", "member"), ("ex-bad-viewer", "viewer"), ("ex-bad-admin", "admin")):
            c = self.user(name, role)
            for value in (stamp(-1), stamp(0), "2027-06-01", "2027-06-01T00:00:00", "next year", "", 1830000000,
                          "2027-13-01T00:00:00Z", "2027-02-30T00:00:00Z", "2027-06-01T25:00:00Z"):  # not dates: 400
                with self.subTest(role=role, expires_at=value):
                    r = c.call("POST", TOKENS, {"name": "bad", "scope": "read", "expires_at": value})
                    self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
                    self.assertEqual(r.body["error"]["field"], "expires_at")
            self.assertEqual(c.call("GET", TOKENS).body["items"], [])
        r = self.admin.call("POST", V1 + "/tokens", {"name": "ex-bad-service", "scope": "read",
                                                     "expires_at": "2027-13-01T00:00:00Z"})
        self.assertEqual((error_code(r), r.body["error"].get("field")), ((400, "validation_failed"), "expires_at"),
                         "POST /tokens answered 500 to a date that is none")

    def test_an_admin_keeps_the_old_rule(self):
        c = self.user("ex-admin", "admin")
        self.assertIsNone(make(c, "omitted", "admin", expires_at=None)["expires_at"])
        r = c.call("POST", TOKENS, {"name": "no field", "scope": "read"})
        self.assertEqual((r.status, r.body.get("expires_at", "?")), (201, None), r.body)
        for days in (366, 367, 3650):
            with self.subTest(days=days):
                until = stamp(days)
                self.assertEqual(make(c, f"{days} days", expires_at=until)["expires_at"], until)
        r = c.call("POST", TOKENS, {"name": "too long", "scope": "read", "expires_at": stamp(3651)})
        self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
        self.assertEqual(r.body["error"]["details"][0]["code"], "invalid_value")
        self.assertIn("at most 3650 days ahead", r.body["error"]["message"])

    def test_the_scope_refusal_comes_first_and_names_the_scope(self):
        c = self.user("ex-both")
        r = c.call("POST", TOKENS, {"name": "both wrong", "scope": "admin"})
        self.assertEqual((error_code(r), r.body["error"]["field"]), ((400, "validation_failed"), "scope"))

    def test_an_admin_creates_a_users_token_without_the_cap(self):
        """POST /tokens is an admin's and stays as it was: a token for a member may have no expiry, or a long one."""
        self.new_user("ex-for")
        api = Client(self.srv, origin=False)
        never = self.admin.call("POST", V1 + "/tokens", {"name": "for bob", "scope": "write", "user": "ex-for"})
        self.assertEqual((never.status, never.body["user"], never.body["expires_at"]), (201, "ex-for", None))
        until = stamp(2000)
        far = self.admin.call("POST", V1 + "/tokens", {"name": "far", "scope": "read", "user": "ex-for",
                                                       "expires_at": until})
        self.assertEqual((far.status, far.body["expires_at"]), (201, until), far.body)
        me = api.call("GET", V1 + "/me", token=never.body["secret"]).body
        self.assertEqual((me["principal"], me["scope"]), ("ex-for", "write"))
        service = self.admin.call("POST", V1 + "/tokens", {"name": "ex-service", "scope": "write"})
        self.assertEqual((service.status, service.body["expires_at"]), (201, None), "a service token too")
        # ... and the member sees it among their own, and may revoke it, but not make another like it
        c = logged_in(self.srv, "ex-for")
        self.assertEqual({t["name"]: t["expires_at"] for t in c.call("GET", TOKENS).body["items"]},
                         {"for bob": None, "far": until})
        self.refused(c.call("POST", TOKENS, {"name": "mine", "scope": "write"}), "required")

    def test_a_demoted_admins_token_without_expiry_keeps_working(self):
        """The rule is checked when a token is created. An existing token keeps its expiry, or none, through a
        change of role (its scope is capped by the role as before); an admin revokes it if it should go."""
        c = self.user("ex-was-admin", "admin")
        old = make(c, "from before", "admin", expires_at=None)
        api = Client(self.srv, origin=False)
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/ex-was-admin", {"role": "member"}).status, 200)
        me = api.call("GET", V1 + "/me", token=old["secret"])
        self.assertEqual((me.status, me.body["principal"], me.body["scope"]), (200, "ex-was-admin", "write"),
                         "it still works, as a member")
        c = logged_in(self.srv, "ex-was-admin")
        self.refused(c.call("POST", TOKENS, {"name": "another", "scope": "write"}), "required")
        listed = self.admin.call("GET", V1 + "/tokens?user=ex-was-admin").body["items"]
        self.assertEqual([(t["name"], t["expires_at"], t["revoked_at"]) for t in listed], [("from before", None, None)],
                         "an admin finds it in the user's list")
        self.assertEqual(self.admin.call("DELETE", f"{V1}/tokens/{old['id']}").status, 204)
        self.assertEqual(error_code(api.call("GET", V1 + "/me", token=old["secret"])), (401, "unauthenticated"))

    def test_the_command_line_creates_tokens_as_an_admin_only(self):
        """`lesto token create` is POST /tokens: a member's token can't run it, and an admin's is not capped, with
        or without --user."""
        from test_tokens import lesto
        self.new_user("ex-cli")
        admin = self.admin.call("POST", V1 + "/tokens", {"name": "ex-cli-admin", "scope": "admin"}).body["secret"]
        member = make(logged_in(self.srv, "ex-cli"), "cli", "write")["secret"]
        r = lesto(self.srv, "token", "create", "more", "--scope", "read", token=member, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("admin", r.stderr)
        self.assertEqual(r.stdout, "")
        r = lesto(self.srv, "token", "create", "for-cli", "--scope", "write", "--user", "ex-cli", token=admin)
        self.assertRegex(r.stdout, r"^lsto_[A-Za-z0-9_-]{40,}\n$")
        until = stamp(400)
        lesto(self.srv, "token", "create", "for-cli-2", "--scope", "read", "--user", "ex-cli", "--expires", until,
              token=admin)
        listed = self.admin.call("GET", V1 + "/tokens?user=ex-cli").body["items"]
        self.assertEqual({t["name"]: t["expires_at"] for t in listed if t["name"] != "cli"},
                         {"for-cli": None, "for-cli-2": until})


class TokenLimit(unittest.TestCase):
    def server(self, **env):
        srv = Server(extra_env={**FAST, **env})
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        add_user(srv, "bob")
        return srv

    def test_the_limit_counts_live_tokens_per_user(self):
        srv = self.server(LESTO_MAX_TOKENS_PER_USER="3")
        admin, bob = logged_in(srv, "alice"), logged_in(srv, "bob")
        by_admin = admin.call("POST", V1 + "/tokens", {"name": "from the admin", "scope": "read", "user": "bob"})
        self.assertEqual(by_admin.status, 201, by_admin.body)
        made = [make(bob, f"t{i}") for i in range(2)]
        r = bob.call("POST", TOKENS, new("one too many"))
        self.assertEqual(error_code(r), (409, "conflict"), r.body)
        self.assertIn("LESTO_MAX_TOKENS_PER_USER=3", r.body["error"]["message"])
        self.assertEqual(len(bob.call("GET", TOKENS).body["items"]), 3)
        make(admin, "alice has her own count")
        self.assertEqual(bob.call("DELETE", f"{TOKENS}/{made[0]['id']}").status, 204)
        make(bob, "room again")
        self.assertEqual(error_code(bob.call("POST", TOKENS, new("again too many"))),
                         (409, "conflict"))
        r = admin.call("POST", V1 + "/tokens", {"name": "an admin may still add one", "scope": "read", "user": "bob"})
        self.assertEqual(r.status, 201, "POST /tokens (admin) is not limited")

    def test_twenty_by_default_and_a_bad_setting_is_the_default(self):
        srv = self.server(LESTO_MAX_TOKENS_PER_USER="none")
        bob = logged_in(srv, "bob")
        for i in range(20):
            make(bob, f"t{i}")
        r = bob.call("POST", TOKENS, new("the 21st"))
        self.assertEqual(error_code(r), (409, "conflict"), r.body)
        self.assertIn("LESTO_MAX_TOKENS_PER_USER=20", r.body["error"]["message"])


class DeadTokens(unittest.TestCase):
    """TKT-326: a user's dead (revoked or expired) tokens beyond the newest 20 are deleted when that user creates
    a token, so create-then-revoke in a loop can't grow the tokens table. The rate limit is off: these tests send
    hundreds of writes as one user, and the limiter is not what they measure."""
    TAIL = 20

    def server(self, **env):
        srv = Server(extra_env={**FAST, "LESTO_RATE_LIMIT": "off", **env})
        self.addCleanup(srv.cleanup)
        srv.start()
        for name, flags in (("alice", ["--admin"]), ("bob", []), ("vera", ["--role", "viewer"])):
            add_user(srv, name, *flags)
        return srv

    @staticmethod
    def rows(srv, username=None):
        """[(id, dead?)] of a user's rows (username None: the service tokens), straight from the table."""
        where = ("user_id = (SELECT id FROM users WHERE username = ?)", (username,)) if username else \
            ("user_id IS NULL", ())
        return [(i, revoked is not None) for i, revoked in
                srv.sql(f"SELECT id, revoked_at FROM tokens WHERE {where[0]} ORDER BY id", where[1])]

    def admin_made_dead(self, admin, username, count):
        """`count` tokens an admin made for a user (or service tokens, username None) and revoked: POST /tokens
        does not prune, so they all stay."""
        made = []
        for i in range(count):
            body = {"name": f"by-admin-{username}-{i}", "scope": "read", **({"user": username} if username else {})}
            r = admin.call("POST", V1 + "/tokens", body)
            self.assertEqual(r.status, 201, r.body)
            self.assertEqual(admin.call("DELETE", f"{V1}/tokens/{r.body['id']}").status, 204)
            made.append(r.body)
        return made

    def test_create_and_revoke_in_a_loop_keeps_twenty_dead_tokens_and_every_event(self):
        srv = self.server()
        admin, api = logged_in(srv, "alice"), Client(srv, origin=False)
        for username in ("vera", "bob"):  # a viewer too: read tokens are every role's
            c, made = logged_in(srv, username), []
            for i in range(self.TAIL + 5):
                r = c.call("POST", TOKENS, new("loop"))  # the same name: the last is dead
                self.assertEqual(r.status, 201, f"create {i}: {r.body}")
                made.append(r.body)
                listed = c.call("GET", TOKENS).body["items"]
                self.assertEqual([t["id"] for t in listed], [i for i, _ in self.rows(srv, username)])
                self.assertLessEqual(sum(1 for t in listed if t["revoked_at"]), self.TAIL)
                self.assertEqual([t["id"] for t in listed if not t["revoked_at"]], [r.body["id"]])
                self.assertEqual(c.call("DELETE", f"{TOKENS}/{r.body['id']}").status, 204)
            ids = [t["id"] for t in made]
            # 25 dead before the last create pruned: 24 were dead then, the oldest 4 went; its own revoke adds one
            self.assertEqual(self.rows(srv, username), [(i, True) for i in ids[4:]])
            with self.subTest(user=username, what="the events are the history"):
                events = [e for e in feed(admin) if e["type"].startswith("account.token_")
                          and e["data"]["token"]["user"] == username]
                for kind in ("account.token_created", "account.token_revoked"):
                    self.assertEqual([e["data"]["token"]["id"] for e in events if e["type"] == kind], ids, kind)
                self.assertEqual({(e["actor"]["principal"], e["data"]["token"]["name"], e["data"]["token"]["scope"])
                                  for e in events}, {(username, "loop", "read")})
            with self.subTest(user=username, what="a deleted token is as dead as a revoked one"):
                for t in (made[0], made[-1]):
                    self.assertEqual(error_code(api.call("GET", V1 + "/me", token=t["secret"])),
                                     (401, "unauthenticated"))
                self.assertEqual(error_code(c.call("DELETE", f"{TOKENS}/{ids[0]}")), (404, "not_found"))
                self.assertEqual(error_code(admin.call("DELETE", f"{V1}/tokens/{ids[0]}")), (404, "not_found"))
                page = admin.call("GET", f"{V1}/tokens?user={username}&limit=200").body["items"]
                self.assertEqual([t["id"] for t in page], ids[4:])
        newest = make(logged_in(srv, "bob"), "after the loop")
        self.assertGreater(newest["id"], max(i for i, _ in self.rows(srv, "vera") + self.rows(srv, "bob")[:-1]),
                           "ids are not given out again")

    def test_only_the_callers_own_dead_tokens_go_and_no_service_token(self):
        srv = self.server()
        admin, bob, vera = logged_in(srv, "alice"), logged_in(srv, "bob"), logged_in(srv, "vera")
        for_bob = self.admin_made_dead(admin, "bob", self.TAIL + 3)
        self.admin_made_dead(admin, "vera", self.TAIL + 2)
        self.admin_made_dead(admin, None, self.TAIL + 4)
        for t in [make(admin, f"alice-{i}") for i in range(self.TAIL)]:  # alice's own: 20 dead, none beyond
            self.assertEqual(admin.call("DELETE", f"{TOKENS}/{t['id']}").status, 204)
        alice_before, service_before = self.rows(srv, "alice"), self.rows(srv)
        vera_before = self.rows(srv, "vera")
        self.assertEqual(len(self.rows(srv, "bob")), self.TAIL + 3, "an admin's POST /tokens deletes nothing")
        self.assertEqual((len(service_before), len(vera_before)), (self.TAIL + 4, self.TAIL + 2))
        live = make(bob, "bob's own", "write")
        # tokens an admin made for bob are bob's: his dead ones beyond the newest 20 went, with his own create
        self.assertEqual(self.rows(srv, "bob"), [(t["id"], True) for t in for_bob[3:]] + [(live["id"], False)])
        self.assertEqual((self.rows(srv, "alice"), self.rows(srv), self.rows(srv, "vera")),
                         (alice_before, service_before, vera_before), "nobody else's rows and no service token")
        self.assertEqual(vera.call("GET", TOKENS).body["items"][0]["id"], vera_before[0][0])
        self.assertEqual(Client(srv, origin=False).call("GET", V1 + "/me", token=live["secret"]).status, 200)

    def test_live_tokens_and_the_live_cap_are_untouched(self):
        srv = self.server(LESTO_MAX_TOKENS_PER_USER="3")
        admin, bob, api = logged_in(srv, "alice"), logged_in(srv, "bob"), Client(srv, origin=False)
        old = [make(bob, f"old-{i}", "write") for i in range(2)]  # the lowest ids, and they stay live
        for i in range(self.TAIL + 6):
            t = make(bob, "churn")
            self.assertEqual(bob.call("DELETE", f"{TOKENS}/{t['id']}").status, 204)
        rows = self.rows(srv, "bob")
        self.assertEqual([r for r in rows if not r[1]], [(t["id"], False) for t in old])
        self.assertEqual(len([r for r in rows if r[1]]), self.TAIL + 1)
        for t in old:
            self.assertEqual(api.call("GET", V1 + "/me", token=t["secret"]).status, 200)
        make(bob, "the third")
        r = bob.call("POST", TOKENS, new("one too many"))
        self.assertEqual(error_code(r), (409, "conflict"), "dead tokens neither count nor make room")
        self.assertIn("you have 3 tokens", r.body["error"]["message"])
        self.assertEqual(admin.call("POST", V1 + "/tokens", {"name": "x", "scope": "read", "user": "bob"}).status, 201)

    def test_expired_tokens_count_as_dead(self):
        srv = self.server()
        bob, api = logged_in(srv, "bob"), Client(srv, origin=False)
        soon = [make(bob, f"soon-{i}", expires_at=stamp(1)) for i in range(self.TAIL - 1)]
        keeps = make(bob, "expires in a year", expires_at=stamp(365))
        r = bob.call("POST", TOKENS, new("the 21st"))
        self.assertEqual(error_code(r), (409, "conflict"), "20 live")
        # the API can't wait for an expiry: set the stored time (TEXT on SQLite, timestamptz on PostgreSQL)
        for n, t in enumerate(soon):
            srv.sql("UPDATE tokens SET expires_at = ? WHERE id = ?", (f"2020-01-01T00:00:{n:02d}Z", t["id"]))
        self.assertEqual(error_code(api.call("GET", V1 + "/me", token=soon[0]["secret"])), (401, "unauthenticated"))
        revoked = [make(bob, f"revoked-{i}") for i in range(3)]
        for t in revoked:
            self.assertEqual(bob.call("DELETE", f"{TOKENS}/{t['id']}").status, 204)
        self.assertEqual(len(self.rows(srv, "bob")), self.TAIL + 3, "19 expired + 3 revoked is 22 dead, 1 live")
        last = make(bob, "one more")  # 22 dead: the 2 oldest go, by id, and those are expired ones (never revoked)
        self.assertEqual([i for i, _ in self.rows(srv, "bob")],
                         [t["id"] for t in soon[2:]] + [keeps["id"]] + [t["id"] for t in revoked] + [last["id"]])
        self.assertEqual(api.call("GET", V1 + "/me", token=keeps["secret"]).status, 200, "not expired: live")

    def test_a_refused_create_deletes_nothing(self):
        srv = self.server(LESTO_MAX_TOKENS_PER_USER="2")
        admin, bob, vera = logged_in(srv, "alice"), logged_in(srv, "bob"), logged_in(srv, "vera")
        make(bob, "taken")
        api, revoked = Client(srv, origin=False), make(bob, "a token is not a session")
        self.assertEqual(bob.call("DELETE", f"{TOKENS}/{revoked['id']}").status, 204)
        token = revoked["secret"]
        self.admin_made_dead(admin, "bob", self.TAIL + 5)  # after bob's creates: POST /tokens prunes nothing
        self.admin_made_dead(admin, "vera", self.TAIL + 5)
        before = self.rows(srv, "bob"), self.rows(srv, "vera")
        self.assertEqual(len(before[0]), self.TAIL + 7)
        for who, body, expected in (
                (bob, new("taken"), (409, "already_exists")),
                (bob, {"name": "too strong", "scope": "admin"}, (400, "validation_failed")),
                (bob, {"name": "past", "scope": "read", "expires_at": stamp(-1)}, (400, "validation_failed")),
                (bob, {"name": " ", "scope": "read"}, (400, "validation_failed")),
                (vera, {"name": "a viewer writes", "scope": "write"}, (400, "validation_failed"))):
            with self.subTest(body=body):
                self.assertEqual(error_code(who.call("POST", TOKENS, body)), expected)
        self.assertEqual(error_code(api.call("POST", TOKENS, {"name": "n", "scope": "read"}, token=token)),
                         (401, "unauthenticated"), "that token was revoked above")
        self.assertEqual(self.rows(srv, "bob"), before[0], "five refusals and a 401: every row is still there")
        make(bob, "second")
        after_one = self.rows(srv, "bob")
        self.assertEqual(len([r for r in after_one if r[1]]), self.TAIL, "a create that succeeds prunes")
        self.assertEqual(error_code(bob.call("POST", TOKENS, new("third"))), (409, "conflict"))
        self.assertEqual((self.rows(srv, "bob"), self.rows(srv, "vera")), (after_one, before[1]),
                         "the cap's refusal deletes nothing, nor does anything of bob's touch vera's")

    def test_a_create_is_as_fast_with_a_long_history_as_without(self):
        """The reported cost: with 50,600 dead rows a create took 0.39 s under the write lock (5 ms without).
        15,000 dead rows are seeded here; the first create deletes them, and from then on a create-and-revoke
        costs what it costs a user with no history. A loose bound: medians, a factor of 4 and 50 ms of slack."""
        srv = self.server()
        bob, vera = logged_in(srv, "bob"), logged_in(srv, "vera")
        (uid,), = srv.sql("SELECT id FROM users WHERE username = ?", ("bob",))
        for start in range(0, 15000, 500):
            values = ", ".join(f"('seed-{n}', '{n:064d}', 'read', 'bob', '2026-01-01T00:00:00Z', "
                               f"'2026-01-02T00:00:00Z', {int(uid)})" for n in range(start, start + 500))
            srv.sql("INSERT INTO tokens (name, secret_hash, scope, principal, created_at, revoked_at, user_id) "
                    f"VALUES {values}")
        self.assertEqual(len(self.rows(srv, "bob")), 15000)

        def cycle(client):
            started = time.monotonic()
            t = make(client, "timed")
            self.assertEqual(client.call("DELETE", f"{TOKENS}/{t['id']}").status, 204)
            return time.monotonic() - started
        cycle(bob)
        self.assertEqual(len(self.rows(srv, "bob")), self.TAIL + 1, "one create deleted the whole backlog")
        cycle(vera)
        with_history = statistics.median(cycle(bob) for _ in range(15))
        without = statistics.median(cycle(vera) for _ in range(15))
        self.assertLess(with_history, without * 4 + 0.05, f"{with_history:.4f}s against {without:.4f}s")
        self.assertEqual(len(self.rows(srv, "bob")), self.TAIL + 1)
        self.assertLess(len(bob.call("GET", TOKENS + "?limit=200").body["items"]), self.TAIL + 2)


class NoSecretInTheLog(unittest.TestCase):
    def test_the_log_names_the_token_by_id_only(self):
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        alice = logged_in(srv, "alice")
        other = logged_in(srv, "alice")
        t = make(alice, "a very recognisable token name", "admin")
        api = Client(srv, origin=False)
        api.call("POST", TOKENS, {"name": "refused", "scope": "read"}, token=t["secret"])
        alice.call("POST", TOKENS, new("a very recognisable token name"))
        alice.call("DELETE", V1 + "/me/sessions")
        alice.call("DELETE", V1 + "/users/alice/sessions")
        api.call("DELETE", f"{TOKENS}/{t['id']}", token=t["secret"])
        self.assertEqual(other.call("GET", V1 + "/me").status, 401)
        srv.stop()
        log = srv.log()
        for secret in (t["secret"], hashlib.sha256(t["secret"].encode()).hexdigest(), t["secret"][5:],
                       alice.cookie.split("=", 1)[1]):
            self.assertNotIn(secret, log)
        self.assertIn(f"user 'alice' created their token {t['id']} (scope admin)", log)
        self.assertIn(f"user 'alice' revoked their token {t['id']}", log)
        self.assertIn("user 'alice' ended their 1 other session(s)", log)
        self.assertIn("alice ended the 1 session(s) of user 'alice'", log)


if __name__ == "__main__":
    unittest.main()
