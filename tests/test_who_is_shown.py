"""Who is shown as having done something (TKT-320, ADR-0017 "who is shown").

The server stores two names with every change: the principal (who authenticated: a user, a token's name, `local`
without accounts) and the agent (the `actor` text the client sent, which anyone may set to anything). Until TKT-320
the board, the CLI and the MCP tools showed the agent alone, so a member's token could post as "alice-the-admin".

- The rule (server.who_is_shown) against GOLDEN, the table tests/test_ui_logic.py uses for the page too. What is
  shown depends on what the principal is: a person's claim never stands alone ("bob via claude"); a service token
  shows the agent it names, alone, unless that is the name of a user or of another token ("agents via alice").
- Without accounts (every principal is `local`): the legacy /api, the CLI and the MCP tools give what they always
  gave, to the byte; v1 only gains `display` and `service`.
- A board whose agents all write through one service token (the owner's): the legacy /api, the CLI and the MCP
  tools give the same bytes as a board without accounts (LikeTheOwnersBoard).
- With accounts: a person comes first everywhere a name is given, whatever the claim says or contains; nothing
  stored changes (no `display` in a row, an event payload or an export).
"""
import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from harness import PYTHON, ROOT, Server, ServerTestCase, clean_env, load_server_module
from test_accounts import FAST, V1, Client, add_user, logged_in

# The instance of the table: two users and two service tokens (name keys).
# a member's own token must expire (TKT-318)
IN_A_MONTH = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
GOLDEN_USERS, GOLDEN_TOKENS = ["alice", "bob"], ["agents", "ci"]
# (principal, agent) -> (display, service): the architect's table on TKT-320, as revised for service tokens
GOLDEN = [
    (None, "x", "x", False),
    ("local", "software-architect", "software-architect", False),
    ("local", None, "local", False),
    ("bob", None, "bob", False),
    ("bob", "bob", "bob", False),
    ("Bob", "bob", "Bob", False),
    ("bob", "alice-the-admin", "bob via alice-the-admin", False),
    ("bob", "agents", "bob via agents", False),      # a person naming a token is still a person
    ("agents", "qa", "qa", True),                    # a service token's agent: the agent alone
    ("agents", None, "agents", True),
    ("agents", "Agents", "agents", True),
    ("agents", "alice", "agents via alice", True),   # ... unless it names a user
    ("agents", "ALICE", "agents via ALICE", True),
    ("agents", "ci", "agents via ci", True),         # ... or another token
]
MARKUP = '<img src=x onerror=alert(1)>'
RLO, ZWSP = "\u202e", "\u200b"


def run_cli(*args, **env):
    return subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), *args], env=clean_env(**env), capture_output=True,
                          text=True, timeout=60)


def run_mcp(*calls, **env):
    """{id: the tool's result, parsed} of one MCP server process; calls: (id, tool, arguments)."""
    messages = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
                for i, tool, args in calls]
    out = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input="".join(json.dumps(m) + "\n" for m in messages),
                         env=clean_env(**env), capture_output=True, text=True, timeout=60)
    replies = {r["id"]: r["result"] for r in map(json.loads, out.stdout.splitlines())}
    for i, result in replies.items():
        assert not result.get("isError"), (i, result)
    return {i: json.loads(result["content"][0]["text"]) for i, result in replies.items()}


class TheRule(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="lesto-test-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.mod = load_server_module(cls.tmp)
        cls.names = cls.mod.Names(frozenset(GOLDEN_USERS), frozenset(GOLDEN_TOKENS))

    def show(self, principal, agent):
        return self.mod.display_name(principal, agent, self.names)

    def test_the_golden_table(self):
        for principal, agent, display, service in GOLDEN:
            with self.subTest(principal=principal, agent=agent):
                self.assertEqual(self.mod.who_is_shown(principal, agent, self.names), (display, service))
                self.assertEqual(self.mod.shown_attribution(principal, agent, self.names),
                                 {"principal": principal, "agent": agent, "display": display, "service": service})

    def test_nobody_and_empty_text(self):
        self.assertIsNone(self.show(None, None))
        self.assertIsNone(self.show("", ""))
        self.assertEqual(self.show("bob", ""), "bob")
        self.assertEqual(self.mod.shown_attribution("", "", self.names),
                         {"principal": None, "agent": None, "display": None, "service": False})

    def test_a_person_is_always_first_whatever_the_claim_holds(self):
        show = self.show
        self.assertEqual(show("bob", "alice via bob"), "bob via alice via bob")
        self.assertEqual(show("bob", "alice (admin)"), "bob via alice (admin)")
        self.assertEqual(show("bob", MARKUP), f"bob via {MARKUP}", "text, not markup: every client escapes it")
        # a claim cannot start a new line, hide characters or turn the text around
        self.assertEqual(show("bob", "x\n  -- alice @ 2026-01-01"), "bob via x -- alice @ 2026-01-01")
        self.assertEqual(show("bob", f"{RLO}ecila"), "bob via ecila")
        self.assertEqual(show("bob", f"al{ZWSP}ice\t\r\n the \x00admin\x7f"), "bob via alice the admin")
        self.assertEqual(show("bob", f" {ZWSP}\n"), "bob", "a claim of nothing visible is no claim")
        self.assertEqual(show("bob", f"B{ZWSP}OB"), "bob", "nor is the principal's own name, dressed up")

    def test_a_service_token_cannot_show_as_a_person_or_another_token(self):
        show = self.mod.who_is_shown
        for claim in ("alice", "Alice", " alice ", f"al{ZWSP}ice", f"{RLO}alice", "ali\x00ce", "a\u00adlice", "bob", "CI"):
            with self.subTest(claim=claim):
                display, service = show("agents", claim, self.names)
                self.assertTrue(display.startswith("agents via "), display)
                self.assertTrue(service)
        # names that belong to nobody are shown as claimed, cleaned to one visible line
        self.assertEqual(show("agents", "backend-developer", self.names), ("backend-developer", True))
        self.assertEqual(show("agents", "alice-the-admin", self.names), ("alice-the-admin", True))
        self.assertEqual(show("agents", "x\n  -- alice @ now", self.names), ("x -- alice @ now", True))
        self.assertEqual(show("agents", MARKUP, self.names), (MARKUP, True))
        self.assertEqual(show("agents", f" {ZWSP}", self.names), ("agents", True))

    def test_the_service_mark_comes_from_the_principal_alone(self):
        for claim in (None, "agents", "service", "true", "ci", "agents via x", MARKUP):
            with self.subTest(claim=claim):
                self.assertIs(self.mod.who_is_shown("bob", claim, self.names)[1], False, "a user is never a token")
                self.assertIs(self.mod.who_is_shown("agents", claim, self.names)[1], True)
                self.assertIs(self.mod.who_is_shown("local", claim, self.names)[1], False)
                self.assertIs(self.mod.who_is_shown(None, claim, self.names)[1], False)

    def test_without_the_names_the_principal_comes_first(self):
        """Outside a request nobody can say what a principal is: the careful reading, and no service mark."""
        self.assertEqual(self.mod.who_is_shown("agents", "qa"), ("agents via qa", False))
        self.assertEqual(self.mod.who_is_shown("bob", "qa"), ("bob via qa", False))
        self.assertEqual(self.mod.who_is_shown("local", "qa"), ("qa", False))

    def test_local_and_rows_without_a_principal_keep_the_claim_as_it_is(self):
        for principal in (None, "local"):
            for claim in ("alice via bob", "x\ny", MARKUP, " spaced ", "alice"):
                with self.subTest(principal=principal, claim=claim):
                    self.assertEqual(self.show(principal, claim), claim)
                    self.assertEqual(self.mod.legacy_name(principal, claim, self.names), claim)

    def test_the_legacy_text(self):
        def legacy(principal, claim):
            return self.mod.legacy_name(principal, claim, self.names)
        # no principal, or `local`: the stored claim itself, the empty text and None included (byte-identical)
        for principal in (None, "", "local"):
            for claim in ("", None, "web", "software-architect"):
                self.assertIs(legacy(principal, claim), claim)
        self.assertEqual(legacy("bob", "alice-the-admin"), "bob via alice-the-admin")
        self.assertEqual(legacy("bob", ""), "bob")
        # a service token: what this API always gave, the claim (the empty one too); never a person's name alone
        self.assertEqual(legacy("agents", "qa"), "qa")
        self.assertEqual(legacy("agents", ""), "")
        self.assertIsNone(legacy("agents", None))
        self.assertEqual(legacy("agents", "alice"), "agents via alice")
        self.assertEqual(legacy("agents", "x\ny"), "x y")

    def test_the_names_are_read_once_per_request_and_not_at_all_without_a_real_principal(self):
        reads = []
        # alice's own token is named like an agent role; `agents` and `ci` belong to nobody: service tokens
        # one read of the users and one of the tokens, however many users there are: none per user
        rows = SimpleNamespace(
            users=SimpleNamespace(list=lambda: reads.append("users") or [{"id": 7, "username": "Alice"},
                                                                         {"id": 8, "username": "Bob"}]),
            tokens=SimpleNamespace(list=lambda: reads.append("tokens") or [
                {"id": 1, "name": "Agents", "user_id": None}, {"id": 2, "name": "QA", "user_id": 7},
                {"id": 3, "name": "CI", "user_id": None}]))

        opened = []

        class FakeStore:
            open_tx = rows

            def current(self):
                return self.open_tx

            def read(self, ctx):
                import contextlib
                opened.append(ctx)
                return contextlib.nullcontext(rows)

        store = self.mod.STORE = FakeStore()
        self.mod.forget_names()
        for _ in range(3):
            self.assertEqual(self.mod.shown_attribution("local", "qa")["display"], "qa")
            self.assertEqual(self.mod.legacy_name(None, "qa"), "qa")
        self.assertEqual(reads, [], "a board without accounts reads nothing")
        for _ in range(3):
            self.assertEqual(self.mod.shown_attribution("agents", "qa")["display"], "qa")
            self.assertEqual(self.mod.shown_attribution("agents", "ALICE")["display"], "agents via ALICE")
            self.assertEqual(self.mod.legacy_name("alice", "qa"), "alice via qa")
            self.assertEqual(self.mod.with_display({"principal": "agents", "agent": None})["service"], True)
            self.assertEqual(self.mod.shown_attribution("agents", "ci")["display"], "agents via ci")
        self.assertEqual(reads, ONCE := ["users", "tokens"])
        self.assertEqual(opened, [], "read in the request's own transaction: no second connection")
        self.mod.forget_names()  # the next request; this one has no transaction open
        store.open_tx = None
        self.mod.shown_attribution("agents", "qa")
        self.assertEqual(reads, ONCE * 2)
        self.assertEqual(len(opened), 1)

    def test_a_stored_attribution_is_not_changed(self):
        stored = {"principal": "local", "agent": "claude"}
        self.assertEqual(self.mod.with_display(stored),
                         {"principal": "local", "agent": "claude", "display": "claude", "service": False})
        self.assertEqual(stored, {"principal": "local", "agent": "claude"})
        self.assertIsNone(self.mod.with_display(None))

    def test_the_telegram_text_still_names_the_agent(self):
        """Not changed by TKT-320 (the design; a known limit in SECURITY.md): the message says the claimed name."""
        import sys
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from lesto.notify import rules
        self.assertEqual(rules.actor_name({"actor": {"principal": "bob", "agent": "alice-the-admin"}}),
                         "alice-the-admin")
        self.assertEqual(rules.actor_name({"actor": {"principal": "bob", "agent": None}}), "bob")


class WithoutAccounts(ServerTestCase):
    """A token-free instance: what every reader got before TKT-320, to the byte."""

    def setUp(self):
        super().setUp()
        self.project("WS")
        self.srv.ok("POST", "/api/projects/WS/tickets", {"title": "First", "actor": "software-architect"})
        self.srv.ok("PATCH", "/api/tickets/WS-1", {"status": "in_progress", "actor": "alice via bob"})
        self.srv.ok("POST", "/api/tickets/WS-1/comments", {"body": "a note", "author": "alice-the-admin"})
        self.srv.ok("POST", "/api/tickets/WS-1/comments", {"body": "unsigned"})
        self.srv.ok("POST", V1 + "/tickets/WS-1/comments", {"body": "from the board", "actor": "web"})

    def test_the_legacy_ticket_is_what_it_was(self):
        t = self.srv.get("/api/tickets/WS-1")
        when = t["created_at"]
        self.assertEqual(json.dumps(t["comments"]), json.dumps([
            {"id": 1, "author": "alice-the-admin", "body": "a note", "created_at": t["comments"][0]["created_at"]},
            {"id": 2, "author": "", "body": "unsigned", "created_at": t["comments"][1]["created_at"]},
            {"id": 3, "author": "web", "body": "from the board", "created_at": t["comments"][2]["created_at"]}]),
            "the same keys in the same order with the same values: no principal, no display")
        self.assertEqual(json.dumps(t["history"]), json.dumps([
            {"field": "created", "old_value": None, "new_value": "backlog", "actor": "software-architect",
             "created_at": when},
            {"field": "status", "old_value": "backlog", "new_value": "in_progress", "actor": "alice via bob",
             "created_at": t["history"][1]["created_at"]}]))
        self.assertEqual(t["created_by"], "software-architect")

    def test_the_legacy_activity_is_what_it_was(self):
        feed = self.srv.get("/api/activity?project=WS")
        self.assertEqual([list(e) for e in feed], [["ticket", "title", "type", "field", "old", "new", "actor", "at"]] * 5)
        self.assertEqual([(e["field"], e["actor"]) for e in feed],
                         [("comment", "web"), ("comment", ""), ("comment", "alice-the-admin"),
                          ("status", "alice via bob"), ("created", "software-architect")])
        self.assertEqual([e["field"] for e in self.srv.get("/api/activity?actor=alice-the-admin")], ["comment"])

    def test_the_export_is_what_it_was(self):
        legacy = self.srv.get("/api/export")["projects"][0]["tickets"][0]
        self.assertEqual([list(c) for c in legacy["comments"]], [["id", "author", "body", "created_at"]] * 3)
        self.assertEqual([c["author"] for c in legacy["comments"]], ["alice-the-admin", "", "web"])
        self.assertEqual([list(h) for h in legacy["history"]],
                         [["field", "old_value", "new_value", "actor", "created_at"]] * 2)
        export = json.dumps(self.srv.get(V1 + "/export"))
        self.assertNotIn('"display"', export)
        self.assertNotIn('"service"', export)
        self.assertNotIn("principal", json.dumps(self.srv.get("/api/export")))

    def test_v1_adds_display_and_it_is_the_claimed_name(self):
        comments = self.srv.get(V1 + "/tickets/WS-1/comments")["items"]
        self.assertEqual([c["author"] for c in comments],
                         [{"principal": "local", "agent": "alice-the-admin", "display": "alice-the-admin", "service": False},
                          {"principal": "local", "agent": None, "display": "local", "service": False},
                          {"principal": "local", "agent": "web", "display": "web", "service": False}])
        history = self.srv.get(V1 + "/tickets/WS-1/history")["items"]
        self.assertEqual([h["actor"]["display"] for h in history], ["software-architect", "alice via bob"])
        self.assertEqual(self.srv.get(V1 + "/tickets/WS-1")["created_by"],
                         {"principal": "local", "agent": "software-architect", "display": "software-architect",
                          "service": False})
        events = self.srv.get(V1 + "/events?project=WS&type=comment.created")["items"]
        self.assertEqual([(e["actor"]["display"], e["data"]["comment"]["author"]["display"]) for e in events],
                         [("alice-the-admin",) * 2, ("local",) * 2, ("web",) * 2])

    def test_the_cli_prints_what_it_printed(self):
        show = run_cli("show", "WS-1", LESTO_URL=self.srv.url)
        self.assertEqual(show.returncode, 0, show.stderr)
        lines = [ln for ln in show.stdout.splitlines() if ln.startswith("  -- ")]
        self.assertEqual([ln.split(" @ ")[0] for ln in lines], ["  -- alice-the-admin", "  -- anon", "  -- web"])
        activity = run_cli("activity", "WS", LESTO_URL=self.srv.url)
        self.assertEqual(activity.returncode, 0, activity.stderr)
        self.assertEqual([ln.split()[2] for ln in activity.stdout.splitlines()],
                         ["web", "-", "alice-the-admin", "alice", "software-architect"])
        self.assertIn(" alice via bob ", activity.stdout)

    def test_the_mcp_tools_answer_what_they_answered(self):
        r = run_mcp((1, "get_ticket", {"key": "WS-1"}), (2, "list_comments", {"key": "WS-1"}),
                    (3, "recent_activity", {"project": "WS"}), (4, "watch_events", {}),
                    LESTO_URL=self.srv.url, LESTO_ACTOR="mcp-test")
        self.assertEqual([c["author"] for c in r[1]["comments"]], ["alice-the-admin", "", "web"])
        self.assertEqual([h["actor"] for h in r[1]["history"]], ["software-architect", "alice via bob"])
        self.assertEqual([c["author"] for c in r[2]["comments"]], ["alice-the-admin", "local", "web"])
        self.assertEqual([e["actor"] for e in r[3]],
                         ["web", "", "alice-the-admin", "alice via bob", "software-architect"])
        self.srv.ok("PATCH", V1 + "/tickets/WS-1", {"status": "done", "actor": "qa"})
        self.srv.ok("POST", V1 + "/projects/WS/releases", {"name": "v1", "actor": "sre"})
        r = run_mcp((1, "watch_events", {"after": r[4]["next_cursor"]}), (2, "list_releases", {"project": "WS"}),
                    LESTO_URL=self.srv.url, LESTO_ACTOR="mcp-test")
        self.assertEqual([e["actor"] for e in r[1]["events"]][0], "qa")
        self.assertEqual({e["actor"] for e in r[1]["events"]}, {"qa", "sre"})
        self.assertEqual([x["created_by"] for x in r[2]["releases"]], ["sre"])


class WithAccounts(unittest.TestCase):
    """alice (admin), bob (member) with a write token of his own, and the team's service token `agents`."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env=dict(FAST, LESTO_RATE_WRITE="0")).start()
        cls.addClassCleanup(cls.srv.cleanup)
        add_user(cls.srv, "alice", "--admin")
        add_user(cls.srv, "bob")
        cls.alice, cls.bob_page = logged_in(cls.srv, "alice"), logged_in(cls.srv, "bob")
        assert cls.alice.call("POST", V1 + "/projects", {"key": "WS", "name": "Who is shown"}).status == 201
        made = cls.bob_page.call("POST", V1 + "/me/tokens", {"name": "bob's agent", "scope": "write",
                                                             "expires_at": IN_A_MONTH})
        assert made.status == 201, made.body
        cls.bob = made.body["secret"]
        made = cls.alice.call("POST", V1 + "/tokens", {"name": "agents", "scope": "write"})
        assert made.status == 201, made.body
        cls.agents = made.body["secret"]
        cls.api = Client(cls.srv, origin=False)
        cls.n = 0

    def call(self, method, path, body=None, token=None):
        r = self.api.call(method, path, body, token=token or self.bob)
        self.assertLess(r.status, 300, r.body)
        return r.body

    def ticket(self, token=None, **body):
        type(self).n += 1
        return self.call("POST", V1 + "/projects/WS/tickets", {"title": f"t{self.n}", **body}, token)["key"]

    def test_a_members_agent_cannot_post_as_someone_else(self):
        """The ticket's reproduction: bob's token, actor alice-the-admin."""
        key = self.ticket()
        c = self.call("POST", f"{V1}/tickets/{key}/comments", {"body": "spoof", "actor": "alice-the-admin"})
        shown = {"principal": "bob", "agent": "alice-the-admin", "display": "bob via alice-the-admin", "service": False}
        self.assertEqual(c["author"], shown)
        self.assertEqual([x["author"] for x in self.call("GET", f"{V1}/tickets/{key}/comments")["items"]], [shown])
        self.call("PATCH", f"{V1}/tickets/{key}", {"status": "in_progress", "actor": "alice-the-admin"})
        self.assertEqual(self.call("GET", f"{V1}/tickets/{key}/history")["items"][-1]["actor"], shown)
        # the legacy /api, which the CLI and two MCP tools read: the same text
        legacy = self.call("GET", f"/api/tickets/{key}")
        self.assertEqual([c["author"] for c in legacy["comments"]], ["bob via alice-the-admin"])
        self.assertEqual([list(c) for c in legacy["comments"]], [["id", "author", "body", "created_at"]])
        self.assertEqual([(h["field"], h["actor"]) for h in legacy["history"]],
                         [("created", "bob"), ("status", "bob via alice-the-admin")])
        self.assertEqual([list(h) for h in legacy["history"]],
                         [["field", "old_value", "new_value", "actor", "created_at"]] * 2)
        feed = [e for e in self.call("GET", "/api/activity?project=WS&limit=500") if e["ticket"] == key]
        self.assertEqual(sorted((e["field"], e["actor"]) for e in feed),
                         [("comment", "bob via alice-the-admin"), ("created", "bob"),
                          ("status", "bob via alice-the-admin")])
        # the change feed: the envelope's actor and the comment inside the event
        events = self.call("GET", f"{V1}/events?subject=ticket:{key}")["items"]
        self.assertEqual([e["actor"]["display"] for e in events],
                         ["bob", "bob via alice-the-admin", "bob via alice-the-admin"])
        self.assertEqual(events[1]["data"]["comment"]["author"], shown)

    def test_nothing_stored_changes(self):
        key = self.ticket(actor="alice-the-admin")
        self.call("POST", f"{V1}/tickets/{key}/comments", {"body": "stored", "actor": "alice-the-admin"})
        number = int(key.split("-")[1])
        tid = self.srv.sql("SELECT id FROM tickets WHERE number = ?", (number,))[0][0]
        self.assertEqual(self.srv.sql("SELECT author, author_principal FROM comments WHERE ticket_id = ?", (tid,)),
                         [("alice-the-admin", "bob")])
        self.assertEqual(self.srv.sql("SELECT actor, actor_principal FROM history WHERE ticket_id = ?", (tid,)),
                         [("alice-the-admin", "bob")])
        self.assertEqual(self.srv.sql("SELECT created_by, created_by_principal FROM tickets WHERE id = ?", (tid,)),
                         [("alice-the-admin", "bob")])
        payloads = self.srv.sql("SELECT data, actor_principal, actor_agent FROM events WHERE subject_key = ?", (key,))
        self.assertEqual(len(payloads), 2)
        # read from outside the server, so by the driver: sqlite3 returns the JSON column as text, psycopg decoded
        for data, principal, agent in payloads:
            self.assertEqual((principal, agent), ("bob", "alice-the-admin"))
            text = data if isinstance(data, str) else json.dumps(data)
            self.assertNotIn('"display"', text)
            self.assertNotIn('"service"', text)
        stored = payloads[1][0]
        stored_comment = (json.loads(stored) if isinstance(stored, str) else stored)["comment"]["author"]
        self.assertEqual(stored_comment, {"principal": "bob", "agent": "alice-the-admin"})
        # the exports are documents of the data: the stored pair in v1, the stored claim in the legacy one
        export = self.alice.call("GET", V1 + "/export")
        self.assertEqual(export.status, 200, export.body)
        self.assertNotIn('"display"', json.dumps(export.body))
        self.assertNotIn('"service"', json.dumps(export.body))
        mine = next(t for t in export.body["projects"][0]["tickets"] if t["key"] == key)
        self.assertEqual((mine["created_by"], mine["comments"][0]["author"], mine["history"][0]["actor"]),
                         ({"principal": "bob", "agent": "alice-the-admin"},) * 3)
        legacy = self.alice.call("GET", "/api/export")
        self.assertEqual(legacy.status, 200, legacy.body)
        mine = next(t for t in legacy.body["projects"][0]["tickets"] if t["key"] == key)
        self.assertEqual(([c["author"] for c in mine["comments"]], [h["actor"] for h in mine["history"]]),
                         (["alice-the-admin"], ["alice-the-admin"]))
        self.assertEqual(mine["created_by"], "alice-the-admin", "created_by stays the claim (SECURITY.md)")

    def test_a_person_a_matching_name_and_the_service_token(self):
        key = self.ticket()
        post = f"{V1}/tickets/{key}/comments"
        r = self.bob_page.call("POST", post, {"body": "signed in, no agent"})
        self.assertEqual((r.status, r.body["author"]),
                         (201, {"principal": "bob", "agent": None, "display": "bob", "service": False}))
        self.assertEqual(self.call("POST", post, {"body": "own name", "actor": "BOB"})["author"]["display"], "bob")
        # the service token: the agent it names, alone, and marked as a token's
        self.assertEqual(self.call("POST", post, {"body": "role", "actor": "qa"}, self.agents)["author"],
                         {"principal": "agents", "agent": "qa", "display": "qa", "service": True})
        # with no claim: the token's own name
        self.assertEqual(self.call("POST", post, {"body": "no role"}, self.agents)["author"],
                         {"principal": "agents", "agent": None, "display": "agents", "service": True})
        self.assertEqual([c["author"] for c in self.call("GET", f"/api/tickets/{key}")["comments"]],
                         ["bob", "bob", "qa", ""], "the legacy text of a service token is what it always was")

    def test_a_service_token_cannot_show_as_a_user_or_another_token(self):
        key = self.ticket()
        post = f"{V1}/tickets/{key}/comments"
        for claim, display in (("alice", "agents via alice"), ("ALICE", "agents via ALICE"), ("bob", "agents via bob"),
                               (f"al{ZWSP}ice", "agents via alice"), (f"{RLO}alice", "agents via alice"),
                               ("bob's agent", "bob's agent"), ("alice-the-admin", "alice-the-admin")):
            with self.subTest(claim=claim):
                author = self.call("POST", post, {"body": "x", "actor": claim}, self.agents)["author"]
                self.assertEqual(author, {"principal": "agents", "agent": claim, "display": display, "service": True})
        legacy = [c["author"] for c in self.call("GET", f"/api/tickets/{key}")["comments"]]
        self.assertEqual(legacy, ["agents via alice", "agents via ALICE", "agents via bob", "agents via alice",
                                  "agents via alice", "bob's agent", "alice-the-admin"])
        feed = [e["actor"] for e in self.call("GET", "/api/activity?project=WS&limit=500") if e["ticket"] == key]
        self.assertEqual(sorted(feed), sorted(legacy + ["bob"]))
        events = self.call("GET", f"{V1}/events?subject=ticket:{key}&type=comment.created")["items"]
        self.assertEqual([(e["actor"]["display"], e["actor"]["service"], e["data"]["comment"]["author"]["display"])
                          for e in events][0], ("agents via alice", True, "agents via alice"))
        # a user made later is covered from then on, for the old rows too: the rule reads the names when it answers
        self.call("POST", post, {"body": "x", "actor": "dora"}, self.agents)
        last = lambda: self.call("GET", f"{V1}/tickets/{key}/comments")["items"][-1]["author"]["display"]  # noqa: E731
        self.assertEqual(last(), "dora")
        add_user(self.srv, "dora")
        self.assertEqual(last(), "agents via dora")

    def test_a_members_token_named_like_an_agent_role_changes_nothing(self):
        """A personal token's name is a label, not a principal: bob cannot re-label the shared token's agents."""
        key = self.ticket()
        post = f"{V1}/tickets/{key}/comments"
        role = {"principal": "agents", "agent": "backend-developer", "display": "backend-developer", "service": True}
        self.assertEqual(self.call("POST", post, {"body": "before", "actor": "backend-developer"}, self.agents)["author"], role)
        made = self.bob_page.call("POST", V1 + "/me/tokens", {"name": "backend-developer", "scope": "write",
                                                    "expires_at": IN_A_MONTH})
        self.assertEqual(made.status, 201, made.body)
        self.assertEqual(self.call("POST", post, {"body": "after", "actor": "backend-developer"}, self.agents)["author"], role)
        self.assertEqual([c["author"] for c in self.call("GET", post)["items"]], [role, role], "old and new rows")
        self.assertEqual([c["author"] for c in self.call("GET", f"/api/tickets/{key}")["comments"]],
                         ["backend-developer"] * 2)
        # bob's own token of that name still shows bob first
        mine = self.call("POST", post, {"body": "mine", "actor": "backend-developer"}, made.body["secret"])["author"]
        self.assertEqual(mine, {"principal": "bob", "agent": "backend-developer",
                                "display": "bob via backend-developer", "service": False})
        # another SERVICE token's name is still not shown alone
        other = self.alice.call("POST", V1 + "/tokens", {"name": "ci-deploy", "scope": "write"})
        self.assertEqual(other.status, 201, other.body)
        self.assertEqual(self.call("POST", post, {"body": "x", "actor": "ci-deploy"}, self.agents)["author"]["display"],
                         "agents via ci-deploy")

    def test_the_service_mark_cannot_be_claimed(self):
        key = self.ticket()
        post = f"{V1}/tickets/{key}/comments"
        for claim in ("agents", "service", "true", "agents via qa"):
            with self.subTest(claim=claim):
                author = self.call("POST", post, {"body": "x", "actor": claim, "service": True})["author"]
                self.assertEqual((author["principal"], author["service"]), ("bob", False))
                self.assertTrue(author["display"].startswith("bob via "), author)

    def test_a_claim_cannot_forge_the_text(self):
        key = self.ticket()
        post = f"{V1}/tickets/{key}/comments"
        for claim, display in (("alice via bob", "bob via alice via bob"),
                               (MARKUP, f"bob via {MARKUP}"),
                               ("x\n  -- alice @ 2026-01-01T00:00:00Z", "bob via x -- alice @ 2026-01-01T00:00:00Z"),
                               (f"{RLO}ecila", "bob via ecila"),
                               (f"b{ZWSP}ob", "bob")):
            with self.subTest(claim=claim):
                c = self.call("POST", post, {"body": "x", "actor": claim})
                self.assertEqual(c["author"]["display"], display)
                self.assertEqual(c["author"]["agent"], claim, "the claim itself is returned as it was sent")
                self.assertTrue(c["author"]["display"].startswith("bob"))
        legacy = [c["author"] for c in self.call("GET", f"/api/tickets/{key}")["comments"]]
        self.assertEqual(legacy[2], "bob via x -- alice @ 2026-01-01T00:00:00Z", "one line for the CLI")
        self.assertTrue(all(a.startswith("bob") for a in legacy), legacy)

    def test_filters_by_actor(self):
        """v1 `?actor=` matches the principal or the claimed name, as before; the legacy one the claimed name."""
        key = self.ticket(self.agents, actor="filter-role")
        self.call("POST", f"{V1}/tickets/{key}/comments", {"body": "x", "actor": "filter-role"})
        by_claim = self.call("GET", V1 + "/events?actor=filter-role")["items"]
        self.assertEqual([(e["type"], e["actor"]["display"]) for e in by_claim],
                         [("ticket.created", "filter-role"), ("comment.created", "bob via filter-role")])
        by_principal = self.call("GET", f"{V1}/events?actor=agents&subject=ticket:{key}")["items"]
        self.assertEqual([e["type"] for e in by_principal], ["ticket.created"])
        self.assertEqual(self.call("GET", V1 + "/events?actor=bob%20via%20filter-role")["items"], [],
                         "the shown text is not a filter value")
        legacy = self.call("GET", "/api/activity?actor=filter-role")
        self.assertEqual([(e["field"], e["actor"]) for e in legacy],
                         [("comment", "bob via filter-role"), ("created", "filter-role")])
        self.assertEqual(self.call("GET", "/api/activity?actor=agents"), [])

    def test_account_events_show_the_principal(self):
        feed = self.alice.call("GET", V1 + "/events?type=account.token_created")
        self.assertEqual(feed.status, 200, feed.body)
        self.assertEqual([e["actor"] for e in feed.body["items"]][:2],  # setUpClass's two; other tests add more
                         [{"principal": "bob", "agent": None, "display": "bob", "service": False},
                          {"principal": "alice", "agent": None, "display": "alice", "service": False}])
        local = self.alice.call("GET", V1 + "/events?type=account.user_created").body["items"]
        self.assertEqual({e["actor"]["display"] for e in local}, {"lesto user --local"},
                         "the terminal commands are `local`: the claim, as before")

    def test_the_cli_and_the_mcp_tools_show_the_principal_first(self):
        key = self.ticket(actor="alice-the-admin")
        self.call("POST", f"{V1}/tickets/{key}/comments", {"body": "spoof", "actor": "alice-the-admin"})
        self.call("POST", f"{V1}/tickets/{key}/comments", {"body": "line", "actor": "x\n  -- alice @ now"})
        env = {"LESTO_URL": self.srv.url, "LESTO_TOKEN": self.bob}
        show = run_cli("show", key, **env)
        self.assertEqual(show.returncode, 0, show.stderr)
        by = [ln.split(" @ ")[0] for ln in show.stdout.splitlines() if ln.startswith("  -- ")]
        self.assertEqual(by, ["  -- bob via alice-the-admin", "  -- bob via x -- alice"],
                         "two comments, two author lines: a claim cannot add one")
        activity = run_cli("activity", "WS", **env)
        self.assertEqual(activity.returncode, 0, activity.stderr)
        mine = [ln for ln in activity.stdout.splitlines() if f" {key} " in ln]
        self.assertEqual(len(mine), 3)
        self.assertTrue(all(" bob via " in ln for ln in mine), mine)

        r = run_mcp((1, "get_ticket", {"key": key}), (2, "list_comments", {"key": key}),
                    (3, "recent_activity", {"project": "WS", "limit": 500}), (4, "watch_events", {}),
                    LESTO_ACTOR="alice-the-admin", **env)
        self.assertEqual([c["author"] for c in r[1]["comments"]], by_text := ["bob via alice-the-admin",
                                                                              "bob via x -- alice @ now"])
        self.assertEqual({h["actor"] for h in r[1]["history"]}, {"bob via alice-the-admin"})
        self.assertEqual([c["author"] for c in r[2]["comments"]], by_text)
        self.assertEqual({e["actor"] for e in r[3] if e["ticket"] == key},
                         {"bob via alice-the-admin", "bob via x -- alice @ now"})
        self.call("PATCH", f"{V1}/tickets/{key}", {"status": "done", "actor": "sre"}, self.agents)
        self.call("POST", V1 + "/projects/WS/releases", {"name": f"r{self.n}", "tickets": [key], "actor": "sre"},
                  self.agents)
        r = run_mcp((1, "add_comment", {"key": key, "body": "through the MCP server"}),
                    (2, "watch_events", {"after": r[4]["next_cursor"]}), (3, "list_releases", {"project": "WS"}),
                    (4, "list_comments", {"key": key}), LESTO_ACTOR="alice-the-admin", **env)
        self.assertEqual(r[2]["events"][-1]["actor"], "bob via alice-the-admin")
        self.assertIn("sre", [e["actor"] for e in r[2]["events"]])
        self.assertIn("sre", [x["created_by"] for x in r[3]["releases"]])
        self.assertEqual(r[4]["comments"][-1]["author"], "bob via alice-the-admin")


class LikeTheOwnersBoard(unittest.TestCase):
    """The owner's board: one user (so a login or a token is required) and every agent writing through one service
    token, `agents`, under its role name. Readers of the legacy /api, the CLI and the MCP tools must get the same
    bytes as from a board without accounts that had the same changes; v1 says the same names, plus `service`."""
    WRITES = (
        ("POST", "/api/projects/OB/tickets", {"title": "First", "actor": "software-architect", "assignee": "qa"}),
        ("PATCH", "/api/tickets/OB-1", {"status": "in_progress", "actor": "backend-developer", "comment": "on it"}),
        ("POST", "/api/tickets/OB-1/comments", {"body": "Marcus (backend-developer), done", "author": "claude"}),
        ("POST", "/api/tickets/OB-1/comments", {"body": "unsigned"}),
        ("POST", V1 + "/tickets/OB-1/comments", {"body": "reviewed", "actor": "qa-manual-engineer"}),
        ("PATCH", V1 + "/tickets/OB-1", {"status": "done", "actor": "qa-manual-engineer"}),
        ("POST", V1 + "/projects/OB/releases", {"name": "v1", "actor": "sre-engineer"}),
    )

    @classmethod
    def setUpClass(cls):
        cls.free = Server().start()
        cls.addClassCleanup(cls.free.cleanup)
        cls.owned = Server(extra_env=dict(FAST, LESTO_RATE_WRITE="0")).start()
        cls.addClassCleanup(cls.owned.cleanup)
        add_user(cls.owned, "owner", "--admin")
        owner = logged_in(cls.owned, "owner")
        made = owner.call("POST", V1 + "/tokens", {"name": "agents", "scope": "write"})
        assert made.status == 201, made.body
        cls.token = made.body["secret"]
        assert owner.call("POST", V1 + "/projects", {"key": "OB", "name": "Owner's board"}).status == 201
        cls.free.ok("POST", V1 + "/projects", {"key": "OB", "name": "Owner's board"})
        api = Client(cls.owned, origin=False)
        for method, path, body in cls.WRITES:
            cls.free.ok(method, path, body)
            r = api.call(method, path, body, token=cls.token)
            assert r.status < 300, (path, r.body)

    def both(self, path):
        owned = Client(self.owned, origin=False).call("GET", path, token=self.token)
        self.assertEqual(owned.status, 200, owned.body)
        return self.free.get(path), owned.body

    @staticmethod
    def timeless(value):
        """`value` without its timestamps (two servers, two clocks)."""
        if isinstance(value, dict):
            return {k: ("T" if k.endswith("_at") or k in ("at", "status_since") else
                        LikeTheOwnersBoard.timeless(v)) for k, v in value.items()}
        return [LikeTheOwnersBoard.timeless(v) for v in value] if isinstance(value, list) else value

    def test_the_legacy_ticket_and_activity_are_the_same_bytes(self):
        free, owned = self.both("/api/tickets/OB-1")
        self.assertEqual(json.dumps(self.timeless(owned)), json.dumps(self.timeless(free)))
        self.assertEqual([c["author"] for c in owned["comments"]],
                         ["backend-developer", "claude", "", "qa-manual-engineer", "sre-engineer"][:len(owned["comments"])])
        self.assertEqual({h["actor"] for h in owned["history"]},
                         {"software-architect", "backend-developer", "qa-manual-engineer", "sre-engineer"})
        free, owned = self.both("/api/activity?project=OB&limit=100")
        key = lambda e: json.dumps(e, sort_keys=True)  # noqa: E731  (same-second entries may tie differently)
        self.assertEqual(sorted(map(key, self.timeless(owned))), sorted(map(key, self.timeless(free))))

    def test_v1_shows_the_same_names_and_marks_the_token(self):
        for path in (V1 + "/tickets/OB-1/comments", V1 + "/tickets/OB-1/history", V1 + "/events?project=OB",
                     V1 + "/projects/OB/releases"):
            with self.subTest(path=path):
                free, owned = self.both(path)
                who = lambda item: item.get("author") or item.get("actor") or item.get("created_by")  # noqa: E731
                skip = 1 if "events" in path else 0  # project.created: the owner there, `local` here
                self.assertEqual([who(i)["display"] for i in owned["items"]][skip:],
                                 [who(i)["display"] if who(i)["agent"] else "agents" for i in free["items"]][skip:])
                self.assertEqual({who(i)["service"] for i in free["items"]}, {False})
                agents = [who(i) for i in owned["items"] if who(i)["principal"] == "agents"]
                self.assertTrue(agents)
                self.assertEqual({a["service"] for a in agents}, {True})
        free, owned = self.both(V1 + "/tickets/OB-1")
        self.assertEqual(owned["created_by"], {"principal": "agents", "agent": "software-architect",
                                               "display": "software-architect", "service": True})

    def test_the_cli_and_the_mcp_tools_give_the_same_text(self):
        import re
        stamp = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
        envs = ({"LESTO_URL": self.free.url}, {"LESTO_URL": self.owned.url, "LESTO_TOKEN": self.token})
        for args in (("show", "OB-1"), ("activity", "OB")):
            with self.subTest(cli=args):
                out = [run_cli(*args, **env) for env in envs]
                self.assertEqual([r.returncode for r in out], [0, 0], out[1].stderr)
                lines = [sorted(stamp.sub("T", r.stdout).splitlines()) for r in out]
                self.assertEqual(lines[1], lines[0])
        calls = ((1, "get_ticket", {"key": "OB-1"}), (2, "list_comments", {"key": "OB-1"}),
                 (3, "recent_activity", {"project": "OB"}), (4, "list_releases", {"project": "OB"}))
        free, owned = (run_mcp(*calls, LESTO_ACTOR="mcp-test", **env) for env in envs)
        self.assertEqual(json.dumps(self.timeless(owned[1])), json.dumps(self.timeless(free[1])))
        self.assertEqual([c["author"] for c in owned[2]["comments"]],
                         [c["author"] if c["author"] != "local" else "agents" for c in free[2]["comments"]])
        self.assertEqual(sorted(e["actor"] for e in owned[3]), sorted(e["actor"] for e in free[3]))
        self.assertEqual(self.timeless(owned[4]), self.timeless(free[4]))


class McpWithAnOlderServer(unittest.TestCase):
    """A server from before `display`: the MCP tools fall back to the agent, else the principal, as they did."""

    def test_shown_name(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("lesto_mcp_for_tkt320", ROOT / "mcp_server.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.shown_name({"principal": "bob", "agent": "claude", "display": "bob via claude"}),
                         "bob via claude")
        self.assertEqual(mod.shown_name({"principal": "agents", "agent": "qa", "display": "qa", "service": True}), "qa")
        self.assertEqual(mod.shown_name({"principal": "bob", "agent": "claude"}), "claude")
        self.assertEqual(mod.shown_name({"principal": "bob", "agent": None}), "bob")
        self.assertIsNone(mod.shown_name(None))
        self.assertEqual(mod.compact_event({"actor": {"principal": "bob", "agent": "x", "display": "bob via x"}})
                         ["actor"], "bob via x")


if __name__ == "__main__":
    unittest.main()
