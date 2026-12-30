"""People, project owners and Telegram notifications through a running server (TKT-231).

- the people and owners routes of /api/v1: admin only, validation, paging, the delivery log, the test send
- end to end: a ticket write on a throwaway server reaches tests/fake_telegram.py on 127.0.0.1, once; a restart
  repeats nothing; a hanging Telegram doesn't slow a write; without a token file nothing is sent and nothing is
  lost. No test calls the real Telegram API, and the bot token is a made-up one in the server's temp dir.
"""
import json
import os
import subprocess
import time
import unittest

from fake_telegram import FakeTelegram
from harness import PYTHON, ROOT, Server, clean_env
from test_api_v1 import V1, V1Case, call

TOKEN = "123456:TEST-fake-token_not-a-real-one"


def wait_for(check, timeout=15.0, what="the condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out after {timeout:g}s waiting for {what}")


class TelegramCase(V1Case):
    """A server with a (fake) bot token whose sender points at a fake Telegram on 127.0.0.1."""
    token = True
    delay = 0.0
    extra_env = {}

    @classmethod
    def setUpClass(cls):
        cls.fake = FakeTelegram(delay=cls.delay).start()
        cls.addClassCleanup(cls.fake.stop)
        cls.srv = Server(extra_env={"LESTO_TELEGRAM_TOKEN_FILE": "telegram-token",
                                    "LESTO_TELEGRAM_API_BASE": cls.fake.url, "LESTO_NOTIFY_POLL_SECONDS": "0.1",
                                    "LESTO_PUBLIC_URL": "https://board.tail0a1b2c.ts.net", **cls.extra_env})
        if cls.token:
            cls.write_token()
        cls.srv.start()

    @classmethod
    def write_token(cls):
        path = cls.srv.dir / "telegram-token"
        path.write_text(TOKEN + "\n")
        os.chmod(path, 0o600)

    def person(self, name, chat, **extra):
        return self.ok("POST", "/people", {"name": name, "telegram_chat_id": chat, **extra})

    def cursor_of(self, name):
        return self.srv.sql("SELECT cursor_seq FROM people WHERE name = ?", (name,))[0][0]


class PeopleApi(TelegramCase):
    def test_people_crud_needs_admin(self):
        self.project("PA")
        tokens = {scope: self.ok("POST", "/tokens", {"name": f"people-{scope}", "scope": scope})["secret"]
                  for scope in ("read", "write")}
        routes = [("GET", "/people", None), ("POST", "/people", {"name": "X", "telegram_chat_id": "1"}),
                  ("PATCH", "/people/X", {}), ("DELETE", "/people/X", None), ("GET", "/people/X/deliveries", None),
                  ("POST", "/people/X/test", {}), ("GET", "/projects/PA/owners", None),
                  ("PUT", "/projects/PA/owners", {"names": []})]
        sends = len(self.fake.requests)
        for scope, secret in tokens.items():
            for method, path, body in routes:
                with self.subTest(scope=scope, route=f"{method} {path}"):
                    e, _ = self.err(method, path, body, status=403, code="insufficient_scope",
                                    headers={"Authorization": f"Bearer {secret}"})
                    self.assertEqual(e["scope"], "admin")
        self.assertEqual(len(self.fake.requests), sends, "a refused request sends nothing")
        # the local admin: create, read, change, remove
        st, h, made = self.v1("POST", "/people", {"name": "Ada Owner", "telegram_chat_id": "-100200300",
                                                  "aliases": ["ada-cli", "ADA-CLI", "ada"], "projects": ["pa"]},
                              expect=201)
        self.assertEqual(h["location"], "/api/v1/people/Ada%20Owner")
        self.assertEqual({k: v for k, v in made.items() if k != "created_at"},
                         {"name": "Ada Owner", "telegram_chat_id": "-100200300", "enabled": True,
                          "aliases": ["ada", "ada-cli"], "projects": ["PA"]})
        self.assertRegex(made["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn(made, self.ok("GET", "/people")["items"])
        self.err("POST", "/people", {"name": "ada owner", "telegram_chat_id": "5"}, status=409, code="already_exists")
        changed = self.ok("PATCH", "/people/ada%20owner", {"telegram_chat_id": "@ada_channel", "enabled": False,
                                                           "aliases": [], "projects": []})
        self.assertEqual((changed["telegram_chat_id"], changed["enabled"], changed["aliases"], changed["projects"]),
                         ("@ada_channel", False, [], []))
        self.assertEqual(self.ok("PATCH", "/people/Ada%20Owner", {})["name"], "Ada Owner", "an empty patch")
        renamed = self.ok("PATCH", "/people/Ada%20Owner", {"name": "Ada"})
        self.assertEqual(renamed["name"], "Ada")
        self.err("GET", "/people/Ada%20Owner/deliveries", status=404, code="not_found")
        self.person("Bob", "7")
        self.err("PATCH", "/people/Bob", {"name": "ADA"}, status=409, code="already_exists")
        self.v1("DELETE", "/people/ada?actor=ops", expect=204)
        self.err("DELETE", "/people/ada", status=404, code="not_found")
        self.err("PATCH", "/people/ada", {}, status=404, code="not_found")
        self.err("PATCH", "/people/%FF", {}, status=404, code="not_found")
        self.assertNotIn("Ada", [p["name"] for p in self.ok("GET", "/people")["items"]])

    def test_person_unknown_project_is_refused(self):
        """Not 422: v1 answers every validation error with 400 validation_failed (ADR-0009 §5)."""
        self.project("PB")
        body = {"name": "Cy", "telegram_chat_id": "9", "projects": ["PB", "NOPE"]}
        e, _ = self.err("POST", "/people", body, status=400, code="validation_failed", field="projects",
                        detail="invalid_value")
        self.assertIn("NOPE", e["message"])
        self.assertNotIn("Cy", [p["name"] for p in self.ok("GET", "/people")["items"]], "nothing was written")
        self.person("Cy", "9")
        self.err("PATCH", "/people/Cy", {"projects": ["NOPE"]}, status=400, code="validation_failed",
                 field="projects")
        self.err("PATCH", "/people/Cy", {"projects": ["not a key"]}, status=400, code="validation_failed")

    def test_validation(self):
        bad = [({"telegram_chat_id": "1"}, "name", "required"), ({"name": "D"}, "telegram_chat_id", "required"),
               ({"name": "", "telegram_chat_id": "1"}, "name", "invalid_format"),
               ({"name": "a/b", "telegram_chat_id": "1"}, "name", "invalid_format"),
               ({"name": " D", "telegram_chat_id": "1"}, "name", "invalid_format"),
               ({"name": "D\n", "telegram_chat_id": "1"}, "name", "invalid_format"),
               ({"name": "x" * 61, "telegram_chat_id": "1"}, "name", "too_long"),
               ({"name": "D", "telegram_chat_id": "not a chat"}, "telegram_chat_id", "invalid_format"),
               ({"name": "D", "telegram_chat_id": 12345}, "telegram_chat_id", "invalid_type"),
               ({"name": "D", "telegram_chat_id": "1", "aliases": "d"}, "aliases", "invalid_type"),
               ({"name": "D", "telegram_chat_id": "1", "aliases": [" "]}, "aliases[0]", "invalid_format"),
               ({"name": "D", "telegram_chat_id": "1", "aliases": [f"a{i}" for i in range(21)]}, "aliases",
                "out_of_range")]
        for body, field, code in bad:
            with self.subTest(body=body):
                self.err("POST", "/people", body, status=400, code="validation_failed", field=field, detail=code)
        self.assertNotIn("D", [p["name"] for p in self.ok("GET", "/people")["items"]])
        self.err("GET", "/people?nope=1", status=400, code="unknown_parameter")

    def test_people_page(self):
        names = [f"Pager {i}" for i in range(5)]
        for i, name in enumerate(names):
            self.person(name, str(500 + i))
        seen, cursor = [], None
        while True:
            page = self.ok("GET", "/people?limit=2" + (f"&cursor={cursor}" if cursor else ""))
            seen += [p["name"] for p in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual([n for n in seen if n.startswith("Pager")], names, "in the order added, each once")
        self.err("GET", "/people?cursor=garbage", status=400, code="invalid_cursor")

    def test_owners_put_replaces(self):
        self.project("PO")
        self.project("PQ")
        self.person("Eve", "11", projects=["PQ"])
        self.person("Fay", "12", projects=["PO"])
        self.person("Gil", "13")
        out = self.ok("PUT", "/projects/po/owners", {"names": ["gil", "Eve"]})
        self.assertEqual(([p["name"] for p in out["items"]], out["next_cursor"]), (["Eve", "Gil"], None))
        self.assertEqual([p["name"] for p in self.ok("GET", "/projects/PO/owners")["items"]], ["Eve", "Gil"])
        people = {p["name"]: p["projects"] for p in self.ok("GET", "/people")["items"]}
        self.assertEqual((people["Eve"], people["Fay"], people["Gil"]), (["PO", "PQ"], [], ["PO"]))
        e, _ = self.err("PUT", "/projects/PO/owners", {"names": ["Eve", "Nobody"]}, status=400,
                        code="validation_failed", field="names", detail="invalid_value")
        self.assertEqual([p["name"] for p in self.ok("GET", "/projects/PO/owners")["items"]], ["Eve", "Gil"],
                         "a refused list changes nothing")
        self.err("PUT", "/projects/NOPE/owners", {"names": []}, status=404, code="not_found")
        self.err("GET", "/projects/NOPE/owners", status=404, code="not_found")
        self.err("PUT", "/projects/PO/owners", {}, status=400, code="validation_failed", field="names")
        self.assertEqual(self.ok("PUT", "/projects/PO/owners", {"names": []})["items"], [])
        # the same result as PATCH projects, and deleting the project takes its owner rows along
        self.ok("PATCH", "/people/Fay", {"projects": ["PO"]})
        self.assertEqual([p["name"] for p in self.ok("GET", "/projects/PO/owners")["items"]], ["Fay"])
        self.v1("DELETE", "/projects/PO", expect=204)
        self.assertEqual({p["name"]: p["projects"] for p in self.ok("GET", "/people")["items"]}["Fay"], [])

    def test_test_send_uses_fake_telegram(self):
        self.person("Hal", "2100", )
        self.ok("PATCH", "/people/Hal", {"enabled": False})
        before = self.cursor_of("Hal")
        out = self.ok("POST", "/people/hal/test", {})
        self.assertEqual(out, {"sent": True, "detail": "sent"})
        (text,) = self.fake.texts("2100")
        self.assertIn("test message for Hal", text)
        self.assertIn("https://board.tail0a1b2c.ts.net/", text)
        self.assertEqual(self.fake.requests[-1]["token"], TOKEN, "through the real sender, with the server's token")
        self.assertEqual(self.ok("GET", "/people/Hal/deliveries"), {"items": [], "next_cursor": None},
                         "a test send stores nothing")
        self.assertEqual(self.cursor_of("Hal"), before)
        self.fake.script("2100", 403)
        out = self.ok("POST", "/people/Hal/test", {})
        self.assertEqual(out, {"sent": False, "detail": "Forbidden: bot was blocked by the user"})
        self.err("POST", "/people/Nobody/test", {}, status=404, code="not_found")
        self.assertNotIn(TOKEN, json.dumps(out))

    def test_cli_person_test_and_deliveries(self):
        def cli(*args):
            return subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), *args], capture_output=True, text=True,
                                  env=clean_env(LESTO_URL=self.srv.url, LESTO_ACTOR="cli-test"), timeout=30)
        self.project("PC")
        self.person("Cli Owner", "2500", projects=["PC"])
        r = cli("person", "test", "Cli Owner")
        self.assertEqual((r.returncode, r.stdout), (0, "sent a test message to Cli Owner\n"), r.stderr)
        self.assertEqual(len(self.fake.texts("2500")), 1)
        self.fake.script("2500", 400)
        r = cli("person", "test", "Cli Owner")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Telegram did not take the message: Bad Request: chat not found", r.stderr)
        self.ticket("PC", title="For the CLI", assignee="Cli Owner", actor="Amy")
        wait_for(lambda: len(self.fake.texts("2500")) == 2, what="the assignment message")
        wait_for(lambda: cli("person", "deliveries", "Cli Owner").stdout, what="the delivery row")
        self.assertRegex(cli("person", "deliveries", "Cli Owner").stdout,
                         r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ  sent\s+[0-9a-f]{8}\.\d+\s+assigned\n$")
        for r in (cli("person", "list"), cli("owners", "list", "PC")):
            self.assertNotIn(TOKEN, r.stdout + r.stderr)

    def test_no_response_or_log_line_holds_the_token(self):
        self.project("PT")
        self.person("Ivy", "2200", projects=["PT"])
        self.ok("POST", "/people/Ivy/test", {})
        blobs = [json.dumps(self.ok("GET", path)) for path in ("/people", "/people/Ivy/deliveries", "/meta",
                                                               "/health", "/export", "/projects/PT/owners")]
        blobs.append(self.srv.log())
        for blob in blobs:
            self.assertNotIn(TOKEN, blob)
            self.assertNotIn("TEST-fake", blob)
        self.assertNotIn("2200", json.dumps(self.ok("GET", "/export")), "people are not in the export")
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM events WHERE subject_type = 'person'"), [(0,)])


class NoToken(TelegramCase):
    token = False

    def test_missing_token_file_starts_server_without_sending(self):
        """No token: nothing is sent and no cursor moves. Once the token exists (a restart), delivery goes on from
        the same place."""
        self.project("NT", name="Night Train")
        self.person("Kim", "2400", projects=["NT"])
        start = self.cursor_of("Kim")
        self.ticket("NT", title="While there was no token", assignee="Kim", actor="Amy")
        time.sleep(0.5)  # several polls' worth, had a worker been running
        self.assertEqual((self.fake.requests, self.cursor_of("Kim")), ([], start))
        e, _ = self.err("POST", "/people/Kim/test", {}, status=409, code="conflict")
        self.assertIn("LESTO_TELEGRAM_TOKEN_FILE", e["message"], "a test send says what is missing")
        self.assertEqual(self.fake.requests, [])
        self.assertIn("telegram notifications off: no token file", self.srv.log())
        self.srv.stop()
        self.write_token()
        self.srv.start()
        wait_for(lambda: self.fake.texts("2400"), what="the message that waited for the token")
        self.assertEqual(self.fake.texts("2400"),
                         ["Night Train · NT-1\nAssigned to you by Amy\nWhile there was no token\n"
                          "https://board.tail0a1b2c.ts.net/#NT"])


class EndToEnd(TelegramCase):
    def deliveries(self, name):
        return [(d["outcome"], d["detail"]) for d in self.ok("GET", f"/people/{name}/deliveries")["items"]]

    def test_assigned_ticket_sends_one_message(self):
        self.project("EA", name="East Annex")
        self.ticket("EA", title="Before the owner existed", assignee="Lou", actor="Amy")
        self.person("Lou", "3100", aliases=["lou-cli"], projects=["EA"])
        self.ticket("EA", title="Fix login on mobile", assignee="lou", actor="Amy")
        wait_for(lambda: self.fake.texts("3100"), what="the assignment message")
        self.ticket("EA", title="Their own", assignee="Lou", actor="lou-cli")                    # their own action
        self.ok("POST", "/tickets/EA-3/comments", {"body": "Which browser?", "actor": "Amy"})   # their ticket
        self.ok("PATCH", "/tickets/EA-3", {"status": "in_progress", "actor": "Amy"})            # their ticket
        self.ok("POST", "/tickets/EA-2/comments", {"body": "not theirs", "actor": "Amy"})       # Amy's ticket
        self.ok("PATCH", "/tickets/EA-2", {"assignee": "Zed", "actor": "Amy"})                  # taken away
        wait_for(lambda: len(self.fake.texts("3100")) >= 3, what="the comment and the move")
        time.sleep(0.5)
        self.assertEqual(self.fake.texts("3100"), [
            "East Annex · EA-2\nAssigned to you by Amy\nFix login on mobile\nhttps://board.tail0a1b2c.ts.net/#EA",
            'East Annex · EA-3\nNew comment from Amy\nTheir own\n"Which browser?"\nhttps://board.tail0a1b2c.ts.net/#EA',
            "East Annex · EA-3\nStatus changed from Backlog to In Progress by Amy\nTheir own\n"
            "https://board.tail0a1b2c.ts.net/#EA"])
        self.assertEqual(self.deliveries("Lou"), [("sent", "moved"), ("sent", "comment"), ("sent", "assigned")])
        first = self.ok("GET", "/people/Lou/deliveries?limit=1")
        self.assertIsNotNone(first["next_cursor"])
        rest = self.ok("GET", f"/people/Lou/deliveries?limit=5&cursor={first['next_cursor']}")
        self.assertEqual(len(rest["items"]), 2)
        events = {e["id"] for e in self.ok("GET", "/events?project=EA&limit=200")["items"]}
        self.assertLessEqual({d["event_id"] for d in first["items"] + rest["items"]}, events,
                             "event_id is the feed's id")

    def test_restart_does_not_duplicate(self):
        self.project("EB")
        self.person("Mia", "3200", projects=["EB"])
        self.ticket("EB", title="Once", assignee="Mia", actor="Amy")
        wait_for(lambda: self.fake.texts("3200"), what="the message")
        wait_for(lambda: self.deliveries("Mia"), what="its log row")
        self.srv.stop()
        self.srv.start()
        self.ticket("EB", title="Twice", assignee="Mia", actor="Amy")
        wait_for(lambda: len(self.fake.texts("3200")) >= 2, what="the message after the restart")
        time.sleep(0.5)
        self.assertEqual([t.split("\n")[2] for t in self.fake.texts("3200")], ["Once", "Twice"])

    def test_403_for_one_person_does_not_block_the_other(self):
        self.project("EC")
        self.person("Ned", "3300", projects=["EC"])
        self.person("Oli", "3301", projects=["EC"])
        self.fake.script("3300", 403)
        self.ticket("EC", title="For Ned", assignee="Ned", actor="Amy")
        self.ticket("EC", title="For Oli", assignee="Oli", actor="Amy")
        wait_for(lambda: self.fake.texts("3301"), what="Oli's message")
        wait_for(lambda: self.deliveries("Ned"), what="Ned's log row")
        self.assertEqual(self.deliveries("Ned"), [("skipped_failed",
                                                   "assigned: Forbidden: bot was blocked by the user")])
        self.assertEqual(self.fake.texts("3300"), [])


class HangingTelegram(TelegramCase):
    delay = 8.0

    def test_write_path_unaffected_while_telegram_hangs(self):
        self.project("EH")
        self.person("Pat", "3400", projects=["EH"])
        self.ticket("EH", title="Stuck in Telegram", assignee="Pat", actor="Amy")
        wait_for(lambda: self.fake_busy(), what="the send to be in flight")
        times = []
        for i in range(5):
            t0 = time.monotonic()
            self.ticket("EH", title=f"While it hangs {i}", assignee="Pat", actor="Amy")
            self.ok("POST", "/people", {"name": f"Hang {i}", "telegram_chat_id": str(3410 + i)})
            times.append(time.monotonic() - t0)
        self.assertEqual(self.fake.texts("3400"), [], "the first send is still hanging")
        self.assertLess(max(times), 2.0, f"writes waited for Telegram: {times}")

    def fake_busy(self):
        # the request is recorded only when it is answered, so look at the server instead: the ticket's event is
        # past Pat's cursor while the send hangs
        head = self.srv.sql("SELECT MAX(seq) FROM events")[0][0]
        return self.cursor_of("Pat") < head


if __name__ == "__main__":
    unittest.main()
