"""`revoke_tokens` on an admin's password reset (TKT-256; ADR-0017 §8 as amended 2026-12-28).

PATCH /api/v1/users/{username} with `password` and `revoke_tokens: true`, and `lesto user passwd NAME --local
--revoke-tokens`, revoke the user's tokens in the same transaction as the password change and the end of the
sessions. Covered here:
- default false: a reset without it leaves tokens working, as before
- with it: every token of the user stops (also ones an admin made for them), sessions end, the new password works
- service tokens and other users' tokens survive
- atomic: when a later step of the same request is refused, password, sessions and tokens are all as before
- `revoke_tokens` without `password` is 400 validation_failed, whatever its value
- the CLI flag; the log line carries a count, never a token
"""
import hashlib
import unittest

from harness import Server
from test_accounts import FAST, PW, PW2, V1, Client, WithUsers, add_user, error_code, expires_in, logged_in, user_cli

TOKENS = V1 + "/me/tokens"


def works(srv, secret):
    return Client(srv, origin=False).call("GET", V1 + "/me", token=secret).status


class ResetWithTokens(WithUsers):
    def user_with_tokens(self, name, role="member"):
        """A fresh user, signed in, with a token of their own and one an admin made for them."""
        self.new_user(name, role)
        c = logged_in(self.srv, name)
        own = c.call("POST", TOKENS, {"name": "own", "scope": "read", "expires_at": expires_in()})
        given = self.admin.call("POST", V1 + "/tokens", {"name": f"{name}-given", "scope": "read", "user": name})
        self.assertEqual((own.status, given.status), (201, 201), (own.body, given.body))
        return c, [own.body["secret"], given.body["secret"]]

    def test_default_a_reset_leaves_tokens_working(self):
        c, secrets = self.user_with_tokens("rt-default")
        for body in ({"password": PW2}, {"password": PW2 + " again", "revoke_tokens": False}):
            with self.subTest(body=sorted(body)):
                self.assertEqual(self.admin.call("PATCH", V1 + "/users/rt-default", body).status, 200)
                self.assertEqual([works(self.srv, s) for s in secrets], [200, 200])
        self.assertEqual(error_code(c.call("GET", V1 + "/me")), (401, "unauthenticated"), "sessions end as before")

    def test_revoke_tokens_cuts_the_users_tokens_and_nobody_elses(self):
        c, secrets = self.user_with_tokens("rt-leak")
        other, others = self.user_with_tokens("rt-bystander")
        svc = self.admin.call("POST", V1 + "/tokens", {"name": "rt-service", "scope": "write"}).body
        old = self.admin.call("POST", V1 + "/tokens", {"name": "rt-old", "scope": "read", "user": "rt-leak"}).body
        self.assertEqual(self.admin.call("DELETE", f"{V1}/tokens/{old['id']}").status, 204)
        before = {t["id"]: t for t in self.admin.call("GET", V1 + "/tokens?user=rt-leak").body["items"]}
        r = self.admin.call("PATCH", V1 + "/users/RT-Leak", {"password": PW2, "revoke_tokens": True,
                                                             "must_change_password": False})
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual(set(r.body), set(self.admin.call("GET", V1 + "/users").body["items"][0]),
                         "the response is the user, unchanged in shape")
        self.assertNotIn("tokens_revoked", r.body)
        for s in secrets:
            self.assertEqual(error_code(Client(self.srv).call("GET", V1 + "/me", token=s)), (401, "unauthenticated"))
        self.assertEqual(error_code(c.call("GET", V1 + "/me")), (401, "unauthenticated"), "the sessions ended")
        self.assertEqual([works(self.srv, s) for s in others + [svc["secret"]]], [200, 200, 200])
        self.assertEqual(other.call("GET", V1 + "/me").status, 200)
        after = self.admin.call("GET", V1 + "/tokens?user=rt-leak").body["items"]
        self.assertEqual(len(after), 3)
        self.assertTrue(all(t["revoked_at"] for t in after))
        self.assertEqual(next(t for t in after if t["id"] == old["id"])["revoked_at"], before[old["id"]]["revoked_at"],
                         "a token revoked earlier keeps its time")
        again = logged_in(self.srv, "rt-leak", PW2)  # the new password works, and new tokens can be made
        body = {"name": "own", "scope": "read", "expires_at": expires_in()}
        self.assertEqual(again.call("POST", TOKENS, body).status, 201)
        r = self.admin.call("PATCH", V1 + "/users/rt-leak", {"password": PW, "revoke_tokens": True})
        self.assertEqual(r.status, 200, "a second reset revokes the new one")
        self.assertTrue(all(t["revoked_at"] for t in
                            self.admin.call("GET", V1 + "/tokens?user=rt-leak").body["items"]))

    def test_a_user_without_tokens(self):
        self.new_user("rt-none")
        r = self.admin.call("PATCH", V1 + "/users/rt-none", {"password": PW2, "revoke_tokens": True})
        self.assertEqual(r.status, 200, r.body)

    def test_all_or_nothing(self):
        """A later step of the same PATCH is refused (the last active admin can't be disabled): the password,
        the sessions and the tokens are all as they were."""
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "solo", "--admin")
        solo, elsewhere = logged_in(srv, "solo"), logged_in(srv, "solo")
        secret = solo.call("POST", TOKENS, {"name": "own", "scope": "admin"}).body["secret"]
        r = solo.call("PATCH", V1 + "/users/solo", {"password": PW2, "revoke_tokens": True, "disabled": True})
        self.assertEqual(error_code(r), (409, "conflict"), r.body)
        self.assertEqual(works(srv, secret), 200, "the token was not revoked")
        self.assertEqual(elsewhere.call("GET", V1 + "/me").status, 200, "the other session was not ended")
        self.assertEqual(Client(srv).login("solo", PW2).status, 401, "the password was not changed")
        self.assertEqual(Client(srv).login("solo", PW).status, 200)
        tokens = solo.call("GET", V1 + "/tokens").body["items"]
        self.assertEqual([t["revoked_at"] for t in tokens], [None])
        # the same request without the refused step does all three
        r = solo.call("PATCH", V1 + "/users/solo", {"password": PW2, "revoke_tokens": True,
                                                    "must_change_password": False})
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual(works(srv, secret), 401)
        self.assertEqual(elsewhere.call("GET", V1 + "/me").status, 401)
        self.assertEqual(solo.call("GET", V1 + "/me").status, 200, "an admin's own reset keeps the session it used")
        self.assertEqual(Client(srv).login("solo", PW2).status, 200)

    def test_an_admin_token_that_resets_its_own_user_revokes_itself(self):
        c, _ = self.user_with_tokens("rt-self", "admin")
        secret = c.call("POST", TOKENS, {"name": "admin token", "scope": "admin"}).body["secret"]
        api = Client(self.srv, origin=False)
        r = api.call("PATCH", V1 + "/users/rt-self", {"password": PW2, "revoke_tokens": True}, token=secret)
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual(error_code(api.call("GET", V1 + "/me", token=secret)), (401, "unauthenticated"))

    def test_the_flag_without_a_password_is_refused(self):
        c, secrets = self.user_with_tokens("rt-flag")
        for body in ({"revoke_tokens": True}, {"revoke_tokens": False}, {"revoke_tokens": True, "role": "viewer"}):
            with self.subTest(body=body):
                r = self.admin.call("PATCH", V1 + "/users/rt-flag", body)
                self.assertEqual(error_code(r), (400, "validation_failed"), r.body)
                self.assertEqual(r.body["error"]["field"], "revoke_tokens")
                self.assertEqual(r.body["error"]["details"][0]["code"], "invalid_value")
        r = self.admin.call("PATCH", V1 + "/users/rt-flag", {"revoke_tokens": "yes", "password": PW2})
        self.assertEqual(error_code(r), (400, "validation_failed"), "a boolean, by the schema")
        self.assertEqual([works(self.srv, s) for s in secrets], [200, 200])
        self.assertEqual(c.call("GET", V1 + "/me").body["user"]["role"], "member", "nothing was applied")

    def test_only_an_admin(self):
        c, secrets = self.user_with_tokens("rt-member")
        r = c.call("PATCH", V1 + "/users/rt-member", {"password": PW2, "revoke_tokens": True})
        self.assertEqual(error_code(r), (403, "insufficient_scope"))
        self.assertEqual([works(self.srv, s) for s in secrets], [200, 200])


class Cli(unittest.TestCase):
    def test_passwd_revoke_tokens(self):
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        add_user(srv, "bob")
        alice, bob = logged_in(srv, "alice"), logged_in(srv, "bob")
        mine = [bob.call("POST", TOKENS, {"name": f"t{i}", "scope": "write", "expires_at": expires_in()}).body["secret"]
                for i in range(2)]
        hers = alice.call("POST", TOKENS, {"name": "alice's", "scope": "admin"}).body["secret"]
        svc = alice.call("POST", V1 + "/tokens", {"name": "svc", "scope": "read"}).body["secret"]

        r = user_cli(srv, "passwd", "bob", password=PW2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("their tokens still work", r.stderr)
        self.assertEqual([works(srv, s) for s in mine], [200, 200], "without the flag, as before")

        r = user_cli(srv, "passwd", "bob", "--revoke-tokens", password=PW)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("password of 'bob' changed; their sessions ended and 2 token(s) were revoked", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual([works(srv, s) for s in mine], [401, 401])
        self.assertEqual([works(srv, s) for s in (hers, svc)], [200, 200])
        self.assertEqual(Client(srv).login("bob", PW).status, 200)

        r = user_cli(srv, "passwd", "bob", "--revoke-tokens", password=PW2)
        self.assertIn("0 token(s) were revoked", r.stderr)
        r = user_cli(srv, "passwd", "nobody", "--revoke-tokens", password=PW2)
        self.assertEqual((r.returncode, r.stderr.strip()), (1, "error: user 'nobody' not found"))
        for cmd in ("add", "disable"):
            r = user_cli(srv, cmd, "bob", "--revoke-tokens")
            self.assertEqual(r.returncode, 2, "the flag belongs to passwd only")

    def test_the_log_has_a_count_and_no_token(self):
        srv = Server(extra_env=FAST)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        add_user(srv, "bob")
        alice, bob = logged_in(srv, "alice"), logged_in(srv, "bob")
        secret = bob.call("POST", TOKENS, {"name": "leaked", "scope": "write",
                                           "expires_at": expires_in()}).body["secret"]
        self.assertEqual(alice.call("PATCH", V1 + "/users/bob", {"password": PW2, "revoke_tokens": True}).status, 200)
        srv.stop()
        log = srv.log()
        self.assertIn("alice reset the password of user 'bob' and revoked their 1 token(s)", log)
        for text in (secret, hashlib.sha256(secret.encode()).hexdigest(), PW2):
            self.assertNotIn(text, log)


if __name__ == "__main__":
    unittest.main()
