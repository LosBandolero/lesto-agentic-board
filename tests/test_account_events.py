"""Security events in the change feed: `account.*` (TKT-248; ADR-0017 §10 as amended, ADR-0009 §9).

Every change to an account, a token or a user's sessions writes an event in the same transaction, with the acting
principal. Covered here, on the run's database (SQLite, and PostgreSQL when the suite runs there):
- each type, its subject, actor and data, against the OpenAPI document's x-event-types (EachType)
- the terminal commands (`lesto user --local`, `lesto token --local`) write them too
- an event rolls back with its change (the last-admin refusal)
- `account.login_burst`: from the login throttle of TKT-294 (pair, address, the username's slow lane), through the
  reporter's cap (BurstCap: once per key per window,
  20 an hour), never from a single failure; a busy database drops it without touching the login
- no password, hash, token secret, session id or cookie value in any event (NoSecretInAnyEvent)
- visibility: only the admin scope reads them; a viewer, a member and their tokens get the feed without them, with
  every cursor still valid (Visibility)
- the Telegram notifier and the board's activity view ignore them (Ignored)
"""
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import openapi_diff as od
from fake_telegram import FakeTelegram
from harness import ROOT, Server, load_server_module
from test_accounts import FAST, PW, PW2, V1, Client, WithUsers, add_user, error_code, expires_in, logged_in, user_cli
from test_notify_worker import write_token

sys.path.insert(0, str(ROOT))
from lesto import accounts  # noqa: E402
from lesto.notify.rules import decide  # noqa: E402

SPEC = od.load(od.SPEC_PATH)
TYPES = SPEC["components"]["schemas"]["Event"]["x-event-types"]
ACCOUNT_TYPES = {t for t in TYPES if t.startswith("account.")}
EVENTS = V1 + "/events"
PYTHON = sys.executable
# The API rate limit (TKT-111) is not this file's subject and its tests send hundreds of requests as one caller.
ENV = dict(FAST, LESTO_RATE_LIMIT="off")


def feed(client, query="", **kw):
    """Every event this caller gets, oldest first, following the cursors."""
    out, after = [], None
    for _ in range(100):
        r = client.call("GET", f"{EVENTS}?limit=200{query}" + (f"&after={after}" if after else ""), **kw)
        assert r.status == 200, r.body
        out += r.body["items"]
        after = r.body["next_cursor"]
        if not r.body["has_more"]:
            return out
    raise AssertionError("the feed never ended")


def account_events(client, **kw):
    return [e for e in feed(client, **kw) if e["type"].startswith("account.")]


def wait_for(get, what, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        found = get()
        if found or time.monotonic() > deadline:
            assert found, f"timed out waiting for {what}"
            return found
        time.sleep(0.05)


def token_cli(srv, *args):
    return subprocess.run([PYTHON, str(ROOT / "server.py"), "token", *args, "--local"], env=srv.env(), cwd=srv.dir,
                          capture_output=True, text=True, timeout=120)


class EventCase(WithUsers):
    env = ENV

    def since(self, mark, client=None):
        """The account events after `mark` (an event id), as the admin (or `client`) reads them."""
        r = (client or self.admin).call("GET", f"{EVENTS}?limit=200&after={mark}")
        self.assertEqual(r.status, 200, r.body)
        return [e for e in r.body["items"] if e["type"].startswith("account.")]

    def mark(self):
        return self.admin.call("GET", EVENTS + "?after=now").body["next_cursor"]

    def assertEvent(self, event, etype, subject, principal, **data):
        self.assertEqual(event["type"], etype)
        self.assertEqual((event["subject"]["type"], event["subject"]["key"]), subject)
        self.assertEqual(event["actor"]["principal"], principal)
        self.assertIsNone(event["project"])
        self.assertEqual(set(event["data"]), set(TYPES[etype]["data"]), f"{etype}: the documented data fields")
        self.assertEqual(event["subject"]["type"], TYPES[etype]["subject"])
        for field, value in data.items():
            self.assertEqual(event["data"][field], value, field)


class EachType(EventCase):
    def test_the_spec_lists_the_eight_types(self):
        self.assertEqual(ACCOUNT_TYPES, set(accounts.EVENT_TYPES))
        self.assertEqual(len(ACCOUNT_TYPES), 8)
        for t in ACCOUNT_TYPES:
            self.assertLessEqual(len(t), 40, "events.type is String(40)")

    def test_user_created_and_updated(self):
        mark = self.mark()
        self.new_user("ev-new", "viewer")
        r = self.admin.call("PATCH", V1 + "/users/EV-New", {"role": "member", "disabled": True})
        self.assertEqual(r.status, 200, r.body)
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/ev-new", {"display_name": "Eve"}).status, 200)
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/ev-new", {"role": "member"}).status, 200, "no change")
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/ev-new", {"disabled": False}).status, 200)
        created, updated, enabled = self.since(mark)
        self.assertEvent(created, "account.user_created", ("user", "ev-new"), "alice",
                         user={"username": "ev-new", "role": "viewer", "disabled": False}, must_change_password=False)
        self.assertEvent(updated, "account.user_updated", ("user", "ev-new"), "alice",
                         user={"username": "ev-new", "role": "member", "disabled": True},
                         changes={"role": {"old": "viewer", "new": "member"}, "disabled": {"old": False, "new": True}})
        self.assertEvent(enabled, "account.user_updated", ("user", "ev-new"), "alice",
                         user={"username": "ev-new", "role": "member", "disabled": False},
                         changes={"disabled": {"old": True, "new": False}})
        self.assertNotEqual(created["request_id"], updated["request_id"])

    def test_password_reset_counts_the_revoked_tokens(self):
        self.new_user("ev-reset")
        c = logged_in(self.srv, "ev-reset")
        logged_in(self.srv, "ev-reset")
        for name in ("one", "two"):
            self.assertEqual(c.call("POST", V1 + "/me/tokens", {"name": name, "scope": "read",
                                                              "expires_at": expires_in()}).status, 201)
        mark = self.mark()
        self.assertEqual(self.admin.call("PATCH", V1 + "/users/ev-reset", {"password": PW2}).status, 200)
        r = self.admin.call("PATCH", V1 + "/users/ev-reset", {"password": PW, "revoke_tokens": True,
                                                              "must_change_password": False})
        self.assertEqual(r.status, 200, r.body)
        plain, revoking = self.since(mark)
        user = {"username": "ev-reset", "role": "member", "disabled": False}
        self.assertEvent(plain, "account.password_reset", ("user", "ev-reset"), "alice", user=user,
                         must_change_password=True, sessions_revoked=2, tokens_revoked=0)
        self.assertEvent(revoking, "account.password_reset", ("user", "ev-reset"), "alice", user=user,
                         must_change_password=False, sessions_revoked=0, tokens_revoked=2)

    def test_password_changed_by_the_user(self):
        self.new_user("ev-own")
        c = logged_in(self.srv, "ev-own")
        logged_in(self.srv, "ev-own")
        mark = self.mark()
        r = c.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertEqual(r.status, 204, r.body)
        (changed,) = self.since(mark)
        self.assertEvent(changed, "account.password_changed", ("user", "ev-own"), "ev-own",
                         user={"username": "ev-own", "role": "member", "disabled": False}, sessions_revoked=2)

    def test_tokens_created_and_revoked_by_the_admin_and_by_their_user(self):
        self.new_user("ev-tok")
        c = logged_in(self.srv, "ev-tok")
        mark, until = self.mark(), expires_in(300)
        own = c.call("POST", V1 + "/me/tokens", {"name": "mine", "scope": "write", "expires_at": until}).body
        given = self.admin.call("POST", V1 + "/tokens", {"name": "given", "scope": "read", "user": "ev-tok"}).body
        service = self.admin.call("POST", V1 + "/tokens", {"name": "ev-service", "scope": "admin"}).body
        self.assertEqual(c.call("DELETE", f"{V1}/me/tokens/{own['id']}").status, 204)
        self.assertEqual(self.admin.call("DELETE", f"{V1}/tokens/{given['id']}").status, 204)
        self.assertEqual(self.admin.call("DELETE", f"{V1}/tokens/{service['id']}").status, 204)
        self.assertEqual(self.admin.call("DELETE", f"{V1}/tokens/{service['id']}").status, 404, "already revoked")
        self.assertEqual(c.call("DELETE", f"{V1}/me/tokens/{given['id']}").status, 404)
        got = self.since(mark)
        self.assertEqual([e["type"].split(".")[1] for e in got], ["token_created"] * 3 + ["token_revoked"] * 3)
        mine = {"id": own["id"], "name": "mine", "scope": "write", "user": "ev-tok", "expires_at": until}
        theirs = {"id": given["id"], "name": "given", "scope": "read", "user": "ev-tok", "expires_at": None}
        svc = {"id": service["id"], "name": "ev-service", "scope": "admin", "user": None, "expires_at": None}
        self.assertEvent(got[0], "account.token_created", ("token", str(own["id"])), "ev-tok", token=mine)
        self.assertEvent(got[1], "account.token_created", ("token", str(given["id"])), "alice", token=theirs)
        self.assertEvent(got[2], "account.token_created", ("token", str(service["id"])), "alice", token=svc)
        self.assertEvent(got[3], "account.token_revoked", ("token", str(own["id"])), "ev-tok", token=mine)
        self.assertEvent(got[4], "account.token_revoked", ("token", str(given["id"])), "alice", token=theirs)
        self.assertEvent(got[5], "account.token_revoked", ("token", str(service["id"])), "alice", token=svc)

    def test_sessions_revoked_by_the_user_and_by_an_admin(self):
        self.new_user("ev-ses")
        c = logged_in(self.srv, "ev-ses")
        logged_in(self.srv, "ev-ses")
        logged_in(self.srv, "ev-ses")
        mark = self.mark()
        self.assertEqual(c.call("DELETE", V1 + "/me/sessions").status, 204)
        self.assertEqual(c.call("DELETE", V1 + "/me/sessions").status, 204, "nothing left to end: no event")
        self.assertEqual(self.admin.call("DELETE", V1 + "/users/ev-ses/sessions").status, 204)
        self.assertEqual(self.admin.call("DELETE", V1 + "/users/ev-ses/sessions").status, 204)
        own, by_admin = self.since(mark)
        user = {"username": "ev-ses", "role": "member", "disabled": False}
        self.assertEvent(own, "account.sessions_revoked", ("user", "ev-ses"), "ev-ses", user=user, sessions_revoked=2)
        self.assertEvent(by_admin, "account.sessions_revoked", ("user", "ev-ses"), "alice", user=user,
                         sessions_revoked=1)

    def test_an_event_rolls_back_with_its_change(self):
        """One PATCH: the role change is fine, disabling the last active admin is refused, so nothing is written."""
        mark = self.mark()
        r = self.admin.call("PATCH", V1 + "/users/alice", {"password": PW2, "disabled": True})
        self.assertEqual(error_code(r), (409, "conflict"), r.body)
        self.assertEqual(self.since(mark), [])
        self.assertEqual(self.admin.call("GET", V1 + "/me").status, 200)

    def test_subject_filter_and_type_filter(self):
        self.new_user("ev-filter")
        by_subject = feed(self.admin, "&subject=user:ev-filter")
        self.assertEqual([e["type"] for e in by_subject], ["account.user_created"])
        by_type = feed(self.admin, "&type=account.user_created")
        self.assertIn("ev-filter", [e["subject"]["key"] for e in by_type])
        self.assertEqual({e["type"] for e in by_type}, {"account.user_created"})

    def test_the_terminal_commands_write_them_too(self):
        mark = self.mark()
        add_user(self.srv, "ev-cli", "--role", "viewer")
        self.assertEqual(user_cli(self.srv, "passwd", "ev-cli", "--revoke-tokens", password=PW2).returncode, 0)
        self.assertEqual(user_cli(self.srv, "disable", "ev-cli").returncode, 0)
        self.assertEqual(user_cli(self.srv, "disable", "ev-cli").returncode, 0, "already disabled: no event")
        self.assertEqual(user_cli(self.srv, "enable", "ev-cli").returncode, 0)
        made = token_cli(self.srv, "create", "ev-cli-token", "--scope", "read")
        self.assertEqual(made.returncode, 0, made.stderr)
        tid = int(re.search(r"created token (\d+)", made.stderr).group(1))
        self.assertEqual(token_cli(self.srv, "revoke", str(tid)).returncode, 0)
        self.assertNotEqual(token_cli(self.srv, "revoke", str(tid)).returncode, 0)
        got = self.since(mark)
        self.assertEqual([e["type"] for e in got],
                         ["account.user_created", "account.password_reset", "account.user_updated",
                          "account.user_updated", "account.token_created", "account.token_revoked"])
        for e in got[:4]:
            self.assertEqual(e["actor"], {"principal": "local", "agent": "lesto user --local", "display": "lesto user --local", "service": False})
            self.assertEqual(e["subject"], {"type": "user", "key": "ev-cli"})
        self.assertEqual(got[1]["data"]["tokens_revoked"], 0)
        self.assertEqual(got[2]["data"]["changes"], {"disabled": {"old": False, "new": True}})
        for e in got[4:]:
            self.assertEqual(e["actor"], {"principal": "local", "agent": "lesto token --local", "display": "lesto token --local", "service": False})
            self.assertEqual(e["subject"], {"type": "token", "key": str(tid)})
            self.assertEqual(e["data"]["token"]["name"], "ev-cli-token")


class LoginBurst(unittest.TestCase):
    def setUp(self):
        self.srv = Server(extra_env=ENV)
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        add_user(self.srv, "alice", "--admin")
        add_user(self.srv, "bob")
        self.admin = logged_in(self.srv, "alice")

    def bursts(self):
        return [e for e in account_events(self.admin) if e["type"] == "account.login_burst"]

    def test_one_event_when_a_name_from_one_address_crosses_its_limit(self):
        c = Client(self.srv)
        for n in range(4):
            self.assertEqual(c.login("bob", f"wrong password {n}").status, 401)
        time.sleep(0.3)
        self.assertEqual(self.bursts(), [], "four failures are not a burst")
        self.assertEqual(c.login("Bob", "wrong password 4").status, 401)
        (burst,) = wait_for(self.bursts, "the login_burst event")
        self.assertEqual(burst["subject"], {"type": "address", "key": "127.0.0.1"})
        self.assertEqual(burst["actor"], {"principal": None, "agent": None, "display": None, "service": False}, "nobody was signed in")
        self.assertIsNone(burst["project"])
        self.assertEqual(burst["data"], {"limit": "pair", "username": "bob", "username_hint": None,
                                         "address": "127.0.0.1", "failures": 5, "window_seconds": 900})
        self.assertEqual(set(burst["data"]), set(TYPES["account.login_burst"]["data"]))
        for n in range(3):
            self.assertEqual(c.login("bob", PW).status, 429)
        time.sleep(0.3)
        self.assertEqual(len(self.bursts()), 1, "refused attempts add nothing")
        self.assertEqual(self.srv.log().count("login burst: 5 failed logins for user 'bob' from 127.0.0.1"), 1,
                         "the log line of TKT-294 stays next to the event")

    def test_an_address_and_an_unknown_username(self):
        """Twenty failures from one address, the last five for one name nobody has: the pair limit and the address
        limit trip with the same failure. A name no account has is kept as two characters only (people type their
        password into the name field)."""
        c = Client(self.srv)
        there = [("X-Forwarded-For", "203.0.113.7")]
        for n in range(15):
            r = c.call("POST", V1 + "/session", {"username": f"guess{n}", "password": PW}, headers=there)
            self.assertEqual(r.status, 401, n)
        for n in range(5):
            r = c.call("POST", V1 + "/session", {"username": "hunter2secret", "password": PW}, headers=there)
            self.assertEqual(r.status, 401, n)
        got = wait_for(lambda: len(self.bursts()) == 2 and self.bursts(), "two login_burst events")
        by_limit = {e["data"]["limit"]: e for e in got}
        self.assertEqual(by_limit["pair"]["data"],
                         {"limit": "pair", "username": None, "username_hint": "hu...", "address": "203.0.113.7",
                          "failures": 5, "window_seconds": 900})
        self.assertEqual(by_limit["address"]["data"],
                         {"limit": "address", "username": None, "username_hint": None, "address": "203.0.113.7",
                          "failures": 20, "window_seconds": 900})
        for e in got:
            self.assertEqual(e["subject"], {"type": "address", "key": "203.0.113.7"})
        self.assertNotIn("hunter2secret", json.dumps(feed(self.admin)))

    def test_a_known_device_is_not_counted_under_its_address(self):
        """TKT-325: failures of a browser that holds the name's device cookie are not charged to the address, so
        the address event comes with the twentieth COUNTED failure and says 20. The pair event is as it was."""
        bob, there = logged_in(self.srv, "bob"), [("X-Forwarded-For", "203.0.113.7")]
        for n in range(5):
            r = bob.call("POST", V1 + "/session", {"username": "bob", "password": f"mistyped {n}"}, headers=there)
            self.assertEqual(r.status, 401, n)
        (pair,) = wait_for(self.bursts, "the pair's login_burst event")
        self.assertEqual(pair["data"], {"limit": "pair", "username": "bob", "username_hint": None,
                                        "address": "203.0.113.7", "failures": 5, "window_seconds": 900})
        c = Client(self.srv)
        for n in range(19):
            r = c.call("POST", V1 + "/session", {"username": f"guess{n}", "password": PW}, headers=there)
            self.assertEqual(r.status, 401, n)
        time.sleep(0.3)
        self.assertEqual(len(self.bursts()), 1, "24 failures from the address, 19 counted: no address event yet")
        r = c.call("POST", V1 + "/session", {"username": "guess19", "password": PW}, headers=there)
        self.assertEqual(r.status, 401)
        got = wait_for(lambda: len(self.bursts()) == 2 and self.bursts(), "the address's login_burst event")
        (address,) = [e for e in got if e["data"]["limit"] == "address"]
        self.assertEqual(address["data"], {"limit": "address", "username": None, "username_hint": None,
                                           "address": "203.0.113.7", "failures": 20, "window_seconds": 900})
        for n in range(3):
            c.call("POST", V1 + "/session", {"username": f"more{n}", "password": PW}, headers=there)
        time.sleep(0.3)
        self.assertEqual(len(self.bursts()), 2, "once per key")

    def test_the_slow_lane_one_name_from_many_addresses(self):
        """More than 10 failures for one name inside a minute, each from another address: no pair or address limit
        is reached, the username's slow lane is."""
        c = Client(self.srv)
        for n in range(10):
            r = c.call("POST", V1 + "/session", {"username": "bob", "password": "wrong password"},
                       headers=[("X-Forwarded-For", f"203.0.113.{n + 1}")])
            self.assertEqual(r.status, 401, n)
        time.sleep(0.3)
        self.assertEqual(self.bursts(), [])
        r = c.call("POST", V1 + "/session", {"username": "bob", "password": "wrong password"},
                   headers=[("X-Forwarded-For", "203.0.113.99")])
        self.assertEqual(r.status, 401)
        (burst,) = wait_for(self.bursts, "the login_burst event")
        self.assertEqual(burst["data"], {"limit": "username", "username": "bob", "username_hint": None,
                                         "address": "203.0.113.99", "failures": 11, "window_seconds": 60})
        self.assertEqual(burst["subject"], {"type": "address", "key": "203.0.113.99"})

    def test_a_wrong_current_password_counts_too(self):
        c = logged_in(self.srv, "bob")
        for n in range(5):
            r = c.call("POST", V1 + "/me/password", {"current_password": f"wrong password {n}", "new_password": PW2})
            self.assertEqual(r.status, 400)
        (burst,) = wait_for(self.bursts, "the login_burst event")
        self.assertEqual((burst["subject"], burst["data"]["limit"], burst["data"]["username"]),
                         ({"type": "address", "key": "127.0.0.1"}, "pair", "bob"))


class BurstCap(unittest.TestCase):
    """lesto/accounts.py BurstReporter by itself: what keeps a flood of guesses from growing the database."""

    def setUp(self):
        self.at, self.written, self.logged = 0.0, [], []
        self.r = accounts.BurstReporter(self.written.append, self.logged.append, window=900, per_hour=20,
                                        clock=lambda: self.at, threaded=False)

    def test_once_per_key_per_window(self):
        self.assertTrue(self.r.report("pair", "10.0.0.1", 5, username="alice"))
        self.assertFalse(self.r.report("pair", "10.0.0.1", 6, username="Alice"), "the same key, in any case")
        self.assertTrue(self.r.report("pair", "10.0.0.2", 5, username="alice"), "another address is another pair")
        self.assertTrue(self.r.report("username", "10.0.0.1", 11, username="alice"), "another limit")
        self.assertFalse(self.r.report("username", "10.0.0.9", 12, username="alice"),
                         "the username limit is per name, whatever the address")
        self.assertTrue(self.r.report("address", "10.0.0.1", 20, username="alice"))
        self.assertFalse(self.r.report("address", "10.0.0.1", 21, submitted="someone else"))
        self.assertEqual(len(self.written), 4)
        self.at = 899
        self.assertFalse(self.r.report("pair", "10.0.0.1", 5, username="alice"))
        self.at = 901
        self.assertTrue(self.r.report("pair", "10.0.0.1", 5, username="alice"), "a new window")
        self.assertEqual((len(self.written), self.r.dropped), (5, 4))

    def test_twenty_an_hour_overall(self):
        for n in range(500):
            self.r.report("pair", f"10.0.{n // 250}.{n % 250}", 5, submitted=f"name{n}")
            self.at += 1
        self.assertEqual(len(self.written), 20, "a flood from many addresses and names still writes 20")
        self.assertEqual(self.r.dropped, 480)
        self.assertLessEqual(len(self.r._reported), 20, "and remembers no more than it wrote")
        self.at = 3601 + 19
        self.assertTrue(self.r.report("address", "10.9.9.9", 20), "an hour after the first, there is room again")
        self.assertEqual(len(self.written), 21)

    def test_what_is_written(self):
        self.r.report("pair", "10.0.0.1", 5, username="alice", submitted="ALICE")
        self.r.report("username", "10.0.0.1", 11, submitted="correct horse battery staple")
        self.r.report("address", "", 20, username="alice", submitted="alice", window_seconds=60)
        self.assertEqual(self.written, [
            {"limit": "pair", "username": "alice", "username_hint": None, "address": "10.0.0.1", "failures": 5,
             "window_seconds": 900},
            {"limit": "username", "username": None, "username_hint": "co...", "address": "10.0.0.1", "failures": 11,
             "window_seconds": 900},
            {"limit": "address", "username": None, "username_hint": None, "address": None, "failures": 20,
             "window_seconds": 60}])
        with self.assertRaises(ValueError):
            self.r.report("password", "10.0.0.1", 5)
        self.assertEqual(accounts.username_hint("p@ssword!"), "...", "nothing of a name that can't be a username")

    def test_a_failed_write_is_dropped_and_logged_never_raised_or_retried(self):
        calls = []

        def busy(event):
            calls.append(event)
            raise RuntimeError("database is locked: secret detail")

        r = accounts.BurstReporter(busy, self.logged.append, clock=lambda: self.at, threaded=False)
        self.assertTrue(r.report("pair", "10.0.0.1", 5, username="alice"))
        self.assertFalse(r.report("pair", "10.0.0.1", 5, username="alice"), "not retried by the next failure")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.logged, ["account.login_burst event dropped (RuntimeError); the failed logins are in "
                                       "this log"])

    def test_the_threaded_reporter_returns_before_the_write(self):
        gate, done = threading.Event(), threading.Event()

        def slow(event):
            gate.wait(10)
            done.set()

        r = accounts.BurstReporter(slow, self.logged.append)
        started = time.monotonic()
        self.assertTrue(r.report("address", "10.0.0.1", 20))
        self.assertLess(time.monotonic() - started, 2, "the login does not wait for the write")
        self.assertFalse(done.is_set())
        gate.set()
        self.assertTrue(done.wait(10))


class BurstWriter(unittest.TestCase):
    """server.py's side of the seam, in-process: the write, and a database that can't take it."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.mod = load_server_module(self.dir)
        self.addCleanup(self.mod.STORE.engine.dispose)
        self.mod.init_db()

    def events(self):
        with self.mod.STORE.read(self.mod.SYSTEM_CTX) as tx:
            return tx.events.feed(limit=200)["items"]

    def test_the_seam_writes_one_event_with_no_actor(self):
        self.mod.LOGIN_BURSTS.threaded = False
        self.assertTrue(self.mod.LOGIN_BURSTS.report("pair", "198.51.100.4", 5, submitted="nobody"))
        (e,) = self.events()
        self.assertEqual((e["type"], e["subject"], e["actor"], e["project"]),
                         ("account.login_burst", {"type": "address", "key": "198.51.100.4"},
                          {"principal": None, "agent": None}, None))
        self.assertEqual(e["data"]["username_hint"], "no...")

    def test_a_database_that_refuses_drops_the_event_and_says_so(self):
        self.mod.LOGIN_BURSTS.threaded = False

        class Refusing:
            def write(self, ctx, on_commit=None):
                raise self_mod.StoreBusy("database is locked")

        self_mod, real = self.mod, self.mod.STORE
        self.mod.STORE = Refusing()
        try:
            self.assertTrue(self.mod.LOGIN_BURSTS.report("address", "198.51.100.4", 20))
        finally:
            self.mod.STORE = real
        self.assertEqual(self.events(), [])
        self.assertEqual([m for m in self.mod.logs if "login_burst" in m],
                         ["account.login_burst event dropped (StoreBusy); the failed logins are in this log"])


class NoSecretInAnyEvent(unittest.TestCase):
    def test_a_scripted_run_of_every_type(self):
        srv = Server(extra_env=ENV)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        admin = logged_in(srv, "alice")
        secrets_ = [PW, PW2, "wrong password", admin.cookie.split("=", 1)[1]]
        admin.call("POST", V1 + "/users", {"username": "carol", "password": PW, "role": "member",
                                           "must_change_password": False})
        carol = logged_in(srv, "carol")
        other = logged_in(srv, "carol")
        secrets_ += [carol.cookie.split("=", 1)[1], other.cookie.split("=", 1)[1]]
        own = carol.call("POST", V1 + "/me/tokens", {"name": "own", "scope": "write", "expires_at": expires_in()}).body
        given = admin.call("POST", V1 + "/tokens", {"name": "given", "scope": "read", "user": "carol"}).body
        svc = admin.call("POST", V1 + "/tokens", {"name": "svc", "scope": "admin"}).body
        secrets_ += [own["secret"], given["secret"], svc["secret"]]
        self.assertEqual(carol.call("DELETE", V1 + "/me/sessions").status, 204)
        self.assertEqual(carol.call("DELETE", f"{V1}/me/tokens/{own['id']}").status, 204)
        self.assertEqual(admin.call("DELETE", f"{V1}/tokens/{svc['id']}").status, 204)
        r = carol.call("POST", V1 + "/me/password", {"current_password": PW, "new_password": PW2})
        self.assertEqual(r.status, 204, r.body)
        secrets_.append(carol.cookie.split("=", 1)[1])
        self.assertEqual(admin.call("PATCH", V1 + "/users/carol", {"role": "viewer"}).status, 200)
        logged_in(srv, "carol", PW2)
        self.assertEqual(admin.call("DELETE", V1 + "/users/carol/sessions").status, 204)
        r = admin.call("PATCH", V1 + "/users/carol", {"password": PW + " reset", "revoke_tokens": True})
        self.assertEqual(r.status, 200, r.body)
        secrets_.append(PW + " reset")
        self.assertEqual(admin.call("PATCH", V1 + "/users/carol", {"disabled": True}).status, 200)
        for n in range(5):
            Client(srv).login("alicia", "wrong password")
        hashes = [r[0] for r in srv.sql("SELECT password_hash FROM users")]
        hashes += [r[0] for r in srv.sql("SELECT token_hash FROM sessions")]
        hashes += [r[0] for r in srv.sql("SELECT secret_hash FROM tokens")]
        secrets_ += hashes + [h.split("$")[-1] for h in hashes]
        secrets_ += [hashlib.sha256(s.encode()).hexdigest() for s in secrets_[:8]]
        events = wait_for(lambda: (lambda es: len({e["type"] for e in es}) == 8 and es)(account_events(admin)),
                          "all eight account event types")
        self.assertEqual({e["type"] for e in events}, ACCOUNT_TYPES, "the run produced every type")
        stored = [r[0] if isinstance(r[0], str) else json.dumps(r[0])
                  for r in srv.sql("SELECT data FROM events WHERE type LIKE 'account.%'")]
        self.assertEqual(len(stored), len(events))
        text = json.dumps(events) + "\n" + "\n".join(stored)
        for secret in secrets_:
            with self.subTest(secret=secret[:6]):
                self.assertNotIn(secret, text)

        def keys(value):
            if isinstance(value, dict):
                for k, v in value.items():
                    yield k
                    yield from keys(v)
            elif isinstance(value, list):
                for v in value:
                    yield from keys(v)

        for e in events:
            for key in keys(e["data"]):
                with self.subTest(type=e["type"], key=key):
                    self.assertIsNone(re.search(r"hash|secret|cookie|session_id|^password$|^token_hash$", key))
            self.assertLess(len(json.dumps(e["data"])), 600, "small, bounded payloads")


class Visibility(EventCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls.member, cls.viewer = logged_in(cls.srv, "bob"), logged_in(cls.srv, "vera")
            made = {}
            for scope in ("read", "write", "admin"):
                r = cls.admin.call("POST", V1 + "/tokens", {"name": f"svc-{scope}", "scope": scope})
                assert r.status == 201, r.body
                made[scope] = r.body["secret"]
            cls.service = made
            r = cls.member.call("POST", V1 + "/me/tokens", {"name": "bobs", "scope": "write",
                                                            "expires_at": expires_in()})
            assert r.status == 201, r.body
            cls.member_token = r.body["secret"]
            r = cls.admin.call("POST", V1 + "/me/tokens", {"name": "alices-read", "scope": "read"})
            assert r.status == 201, r.body
            cls.admin_read_token = r.body["secret"]
            # ticket events between runs of account events, so the pages have something to leave out and to keep
            for n in range(3):
                r = cls.member.call("POST", V1 + "/projects/AC/tickets", {"title": f"visible {n}"})
                assert r.status == 201, r.body
                for m in range(4):
                    r = cls.admin.call("POST", V1 + "/users", {"username": f"vis-{n}-{m}", "password": PW,
                                                               "role": "viewer"})
                    assert r.status == 201, r.body
        except BaseException:
            cls.srv.cleanup()
            raise

    def callers(self):
        anon = Client(self.srv, origin=False)
        return {"viewer session": (self.viewer, {}), "member session": (self.member, {}),
                "member's token": (anon, {"token": self.member_token}),
                "read service token": (anon, {"token": self.service["read"]}),
                "write service token": (anon, {"token": self.service["write"]}),
                "an admin's read-scope token": (anon, {"token": self.admin_read_token})}

    def test_only_the_admin_scope_reads_account_events(self):
        everything = feed(self.admin)
        hidden = [e for e in everything if e["type"].startswith("account.")]
        visible = [e for e in everything if not e["type"].startswith("account.")]
        self.assertGreaterEqual(len(hidden), 15)
        self.assertGreaterEqual(len(visible), 4)
        self.assertEqual(feed(Client(self.srv, origin=False), token=self.service["admin"]), everything,
                         "an admin-scope service token reads them like the admin")
        for who, (client, kw) in self.callers().items():
            with self.subTest(who=who):
                self.assertEqual(feed(client, **kw), visible)
                newest_first = client.call("GET", EVENTS + "?order=desc&limit=200", **kw).body
                self.assertEqual(newest_first["items"], visible[::-1])

    def test_filters_do_not_bring_them_back(self):
        for who, (client, kw) in self.callers().items():
            for query in ("&type=account.user_created", "&type=account.user_created,ticket.created",
                          "&subject=user:vis-0-0", "&actor=alice", "&subject=token:1"):
                with self.subTest(who=who, query=query):
                    got = feed(client, query, **kw)
                    self.assertEqual([e for e in got if e["type"].startswith("account.")], [])
        self.assertEqual(len(feed(self.viewer, "&type=account.user_created,ticket.created")), 3)

    def test_every_cursor_stays_valid_and_small_pages_fill(self):
        everything = feed(self.admin)
        visible = [e for e in everything if not e["type"].startswith("account.")]
        for who, (client, kw) in list(self.callers().items())[:2]:
            with self.subTest(who=who):
                got, after = [], None
                for _ in range(len(everything) + 5):  # one by one, oldest first
                    r = client.call("GET", f"{EVENTS}?limit=1" + (f"&after={after}" if after else ""), **kw)
                    self.assertEqual(r.status, 200, r.body)
                    got += r.body["items"]
                    after = r.body["next_cursor"]
                    if not r.body["has_more"]:
                        break
                self.assertEqual(got, visible)
                self.assertEqual(after, everything[-1]["id"], "caught up to the real head")
                got, before = [], None
                for _ in range(len(everything) + 5):  # and newest first
                    r = client.call("GET", f"{EVENTS}?order=desc&limit=2" + (f"&before={before}" if before else ""),
                                    **kw)
                    self.assertEqual(r.status, 200, r.body)
                    got += r.body["items"]
                    before = r.body["next_cursor"]
                    if not r.body["has_more"]:
                        break
                self.assertEqual(got, visible[::-1])
                for e in everything:  # a cursor the admin got, an account event's id included, works for everyone
                    r = client.call("GET", f"{EVENTS}?limit=200&after={e['id']}", **kw)
                    self.assertEqual(r.status, 200, (e["type"], r.body))
                    self.assertEqual(r.body["items"], [v for v in visible if _seq(v) > _seq(e)])
        r = self.viewer.call("GET", EVENTS + "?order=desc&limit=1")
        self.assertEqual(r.body["items"], visible[-1:], "limit=1 answers with the newest visible event, though "
                                                        "account events are newer (the board's unread marker)")
        self.assertTrue(everything[-1]["type"].startswith("account."))
        self.assertEqual(self.viewer.call("GET", EVENTS + "?after=now").body["next_cursor"], everything[-1]["id"])

    def test_a_long_run_of_hidden_events_gives_short_pages_not_errors(self):
        """More account events in a row than one request reads on: the page is short or empty, has_more stays true
        and the next request goes on (ADR-0009 E4)."""
        srv = Server(extra_env=ENV)
        self.addCleanup(srv.cleanup)
        srv.start()
        add_user(srv, "alice", "--admin")
        add_user(srv, "vera", "--role", "viewer")
        admin, viewer = logged_in(srv, "alice"), logged_in(srv, "vera")
        self.assertEqual(admin.call("POST", V1 + "/projects", {"key": "LR", "name": "Long run"}).status, 201)
        for n in range(3):
            self.assertEqual(admin.call("POST", V1 + "/projects/LR/tickets", {"title": f"t{n}"}).status, 201)
        token = admin.call("POST", V1 + "/tokens", {"name": "filler", "scope": "admin"}).body["secret"]
        filler = Client(srv, origin=False)
        for n in range(450):
            r = filler.call("POST", V1 + "/tokens", {"name": f"fill-{n}", "scope": "read"}, token=token)
            self.assertEqual(r.status, 201, r.body)
        self.assertEqual(admin.call("POST", V1 + "/projects/LR/tickets", {"title": "last"}).status, 201)
        visible = [e for e in feed(admin) if not e["type"].startswith("account.")]
        self.assertEqual(len(visible), 5)
        r = viewer.call("GET", EVENTS + "?order=desc&limit=2")
        self.assertEqual((r.body["items"], r.body["has_more"]), (visible[-1:], True), "short, and not the end")
        got, after, pages = [], None, 0
        while True:
            r = viewer.call("GET", f"{EVENTS}?limit=4" + (f"&after={after}" if after else ""))
            self.assertEqual(r.status, 200, r.body)
            got, after, pages = got + r.body["items"], r.body["next_cursor"], pages + 1
            if not r.body["has_more"]:
                break
            self.assertLess(pages, 50)
        self.assertEqual(got, visible)


def _seq(event):
    return int(event["id"].split(".")[1])


class Ignored(unittest.TestCase):
    PERSON = {"name": "Alice", "aliases": ["alice"], "projects": ["AC"]}

    def test_the_notifier_decides_nothing_for_any_account_event(self):
        for etype in sorted(ACCOUNT_TYPES):
            for project in (None, "AC"):
                for data in ({"user": {"username": "alice", "role": "admin", "disabled": False}},
                             {"ticket": {"key": "AC-1", "assignee": "alice", "created_by": "alice"}}):
                    event = {"id": "00000000.1", "type": etype, "project": project,
                             "subject": {"type": "user", "key": "alice"}, "actor": {"principal": "bob", "agent": None, "display": "bob", "service": False},
                             "data": data}
                    with self.subTest(type=etype, project=project, data=sorted(data)):
                        self.assertIsNone(decide(event, self.PERSON))

    def test_the_running_notifier_sends_nothing_and_moves_on(self):
        fake = FakeTelegram().start()
        self.addCleanup(fake.stop)
        srv = Server(extra_env={**ENV, "LESTO_TELEGRAM_API_BASE": fake.url, "LESTO_NOTIFY_POLL_SECONDS": "0.1",
                                "LESTO_TELEGRAM_TOKEN_FILE": "telegram-token"})
        self.addCleanup(srv.cleanup)
        write_token(srv.dir)
        srv.start()
        add_user(srv, "alice", "--admin")
        add_user(srv, "bob")
        admin, bob = logged_in(srv, "alice"), logged_in(srv, "bob")
        self.assertEqual(admin.call("POST", V1 + "/projects", {"key": "NT", "name": "Notify"}).status, 201)
        r = admin.call("POST", V1 + "/people", {"name": "alice", "telegram_chat_id": "100", "projects": ["NT"]})
        self.assertEqual(r.status, 201, r.body)
        time.sleep(0.6)  # the notifier starts this person at the head
        self.assertEqual(admin.call("PATCH", V1 + "/users/bob", {"role": "viewer"}).status, 200)
        self.assertEqual(admin.call("PATCH", V1 + "/users/bob", {"password": PW2, "role": "member"}).status, 200)
        self.assertEqual(bob.call("GET", V1 + "/me").status, 401)
        bob = logged_in(srv, "bob", PW2)
        r = bob.call("POST", V1 + "/me/password", {"current_password": PW2, "new_password": PW})
        self.assertEqual(r.status, 204, r.body)
        r = bob.call("POST", V1 + "/projects/NT/tickets", {"title": "for alice", "assignee": "alice"})
        self.assertEqual(r.status, 201, r.body)
        sent = wait_for(fake.texts, "the one message, for the ticket")
        time.sleep(0.6)
        self.assertEqual(len(fake.texts()), 1, fake.texts())
        self.assertIn("for alice", json.dumps(sent))
        deliveries = admin.call("GET", V1 + "/people/alice/deliveries").body["items"]
        self.assertEqual([d["outcome"] for d in deliveries], ["sent"], "account events leave no delivery row")

    def test_the_boards_activity_view_asks_for_ticket_events_only(self):
        js = (ROOT / "static" / "js" / "feed.js").read_text(encoding="utf-8")
        types = re.search(r"const FEED_TYPES = '([^']+)'", js).group(1).split(",")
        self.assertTrue(types)
        self.assertEqual([t for t in types if t.startswith("account.")], [])
        self.assertIn("type: FEED_TYPES", js)

    def test_the_mcp_tools_show_one_as_type_and_subject(self):
        """An admin-scope MCP client gets them from watch_events; the summary line falls back to type + subject
        and shows nothing of the data."""
        spec = importlib.util.spec_from_file_location("mcp_server_for_account_events", ROOT / "mcp_server.py")
        mcp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mcp)
        line = mcp.event_summary({"type": "account.token_created", "subject": {"type": "token", "key": "7"},
                                  "data": {"token": {"id": 7, "name": "ci-token", "scope": "write", "user": None}}})
        self.assertIn("account.token_created", line)
        self.assertIn("7", line)


if __name__ == "__main__":
    unittest.main()
