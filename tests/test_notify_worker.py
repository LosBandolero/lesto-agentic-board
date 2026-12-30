"""Telegram notifications (TKT-231): the sender and the token file, then the delivery worker.

Nothing here calls the real Telegram API: every send goes to tests/fake_telegram.py on 127.0.0.1, and the token is
an obviously fake one written to a temp dir.
"""
import contextlib
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from fake_telegram import FakeTelegram
from harness import ROOT, Server

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lesto.notify import telegram, worker  # noqa: E402
from lesto.notify.worker import Notifier  # noqa: E402
from test_pg_storage import CTX, StoreCase  # noqa: E402

TOKEN = "123456:TEST-fake-token_not-a-real-one"


def closed_port():
    with contextlib.closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Sender(unittest.TestCase):
    def fake(self, responses=None, **kw):
        fake = FakeTelegram(responses, **kw).start()
        self.addCleanup(fake.stop)
        return fake

    def test_send_ok_posts_chat_and_text(self):
        fake = self.fake()
        text = "BEE-41 assigned to you\n*not bold* <b>x</b> — ünïcode"
        r = telegram.send(TOKEN, "100", text, api_base=fake.url)
        self.assertEqual((r.ok, r.permanent, r.retry_after), (True, False, None))
        self.assertEqual(fake.messages, [("100", text)])
        req = fake.requests[0]
        self.assertEqual(req["path"], f"/bot{TOKEN}/sendMessage")
        self.assertEqual(req["body"], {"chat_id": "100", "text": text}, "no parse_mode: plain text")
        self.assertTrue(req["content_type"].startswith("application/json"))

    def test_403_is_permanent(self):
        fake = self.fake({"100": [403, 400]})
        for want in ("Forbidden: bot was blocked by the user", "Bad Request: chat not found"):
            r = telegram.send(TOKEN, "100", "x", api_base=fake.url)
            self.assertEqual((r.ok, r.permanent, r.retry_after, r.detail), (False, True, None, want))

    def test_a_rejected_token_is_not_the_chats_fault(self):
        """401 and 404 are Telegram refusing the token: nothing is skipped for it, the event is retried."""
        fake = self.fake({"100": [401, 404]})
        for _ in range(2):
            r = telegram.send(TOKEN, "100", "x", api_base=fake.url)
            self.assertEqual((r.ok, r.permanent), (False, False))
            self.assertTrue(r.token_rejected)

    def test_429_carries_retry_after(self):
        fake = self.fake({"100": [(429, 7)]})
        r = telegram.send(TOKEN, "100", "x", api_base=fake.url)
        self.assertEqual((r.ok, r.permanent, r.retry_after), (False, False, 7.0))
        self.assertEqual(r.detail, "Too Many Requests: retry after 7")

    def test_5xx_and_refused_are_retryable(self):
        fake = self.fake({"100": [500, 502]})
        for _ in range(2):
            r = telegram.send(TOKEN, "100", "x", api_base=fake.url)
            self.assertEqual((r.ok, r.permanent, r.retry_after), (False, False, None))
        r = telegram.send(TOKEN, "100", "x", api_base=f"http://127.0.0.1:{closed_port()}")
        self.assertEqual((r.ok, r.permanent, r.retry_after), (False, False, None))
        slow = self.fake(delay=5)
        r = telegram.send(TOKEN, "100", "x", api_base=slow.url, timeout=0.2)
        self.assertEqual((r.ok, r.permanent, r.retry_after), (False, False, None), "a timeout")

    def test_detail_never_contains_token(self):
        fake = self.fake({"100": [403, 500, (429, 1), 401]})
        results = [telegram.send(TOKEN, "100", "x", api_base=fake.url) for _ in range(4)]
        results.append(telegram.send(TOKEN, "100", "x", api_base=f"http://127.0.0.1:{closed_port()}"))
        for r in results:
            self.assertNotIn(TOKEN, r.detail)
            self.assertNotIn(TOKEN, repr(r))
            self.assertNotIn("/bot", r.detail, "no request URL either")
        echo = telegram._result(403, {"description": f"bad token {TOKEN} in https://x/bot{TOKEN}/sendMessage"},
                                None, TOKEN)
        self.assertNotIn(TOKEN, echo.detail, "even if Telegram echoed it")

    def test_load_token_missing_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(telegram.load_token(Path(d) / "telegram-token"))

    def test_load_token_reads_a_private_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "telegram-token"
            path.write_text(TOKEN + "\n")
            os.chmod(path, 0o600)
            self.assertEqual(telegram.load_token(path), TOKEN)

    def test_load_token_wide_mode_raises(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "telegram-token"
            path.write_text(TOKEN + "\n")
            for mode in (0o644, 0o640, 0o604):
                os.chmod(path, mode)
                with self.assertRaises(telegram.TokenFileError) as cm:
                    telegram.load_token(path)
                self.assertIn("chmod 600", str(cm.exception))
                self.assertNotIn(TOKEN, str(cm.exception))

    def test_load_token_refuses_a_file_that_holds_no_token(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "telegram-token"
            for content in ("", "\n", "not a token\n", f"{TOKEN}\nsecond line\n", f"https://x/bot{TOKEN}\n"):
                path.write_text(content)
                os.chmod(path, 0o600)
                with self.assertRaises(telegram.TokenFileError, msg=repr(content)) as cm:
                    telegram.load_token(path)
                self.assertNotIn("TEST-fake", str(cm.exception), "the message never quotes the content")

    def test_api_base_override_refused_for_non_loopback(self):
        ok = "http://127.0.0.1:8081"
        self.assertEqual(telegram.resolve_api_base(ok), ok)
        self.assertEqual(telegram.resolve_api_base(ok + "/"), ok)
        for unset in (None, "", "  "):
            self.assertEqual(telegram.resolve_api_base(unset), telegram.API_BASE)
        for bad in ("https://api.telegram.org.evil.example", "http://evil.example:80", "http://127.0.0.1",
                    "https://127.0.0.1:8081", "http://127.0.0.1:8081@evil.example", "http://127.0.0.1:8081/x",
                    "http://user@127.0.0.1:8081", "http://localhost:8081", "http://127.0.0.1:8081?x=1",
                    "http://127.0.0.1.evil.example:8081", "http://127.0.0.1:port"):
            with self.assertRaises(ValueError, msg=bad):
                telegram.resolve_api_base(bad)
            r = telegram.send(TOKEN, "100", "x", api_base=bad)
            self.assertEqual((r.ok, r.permanent), (False, False), f"send() itself refuses {bad}")
        self.assertEqual(telegram.API_BASE, "https://api.telegram.org")


# ---------------------------------------------------------------- the worker, in-process on a temp store

class Clock:
    """The worker's clock: sleeping moves it, nothing waits."""

    def __init__(self, start=1_800_000_000.0):
        self.t, self.slept = start, []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds

    def stamp(self, ago=0):
        return worker._stamp(self.t - ago)


class WorkerCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.logged = []
        self.bee = self.project("BEE", "Beehive")
        self.project("LL", "Lemon Lab")

    def fake(self, responses=None, **kw):
        fake = FakeTelegram(responses, **kw).start()
        self.addCleanup(fake.stop)
        return fake

    def notifier(self, fake, **kw):
        return Notifier(self.store, TOKEN, api_base=fake.url, now=self.clock.now, sleep=self.clock.sleep,
                        log=self.logged.append, **kw)

    def person(self, name="Greg", chat="100", aliases=(), projects=("BEE",)):
        with self.store.write(CTX) as tx:
            return tx.people.create(name, chat, list(aliases), list(projects), self.clock.stamp())

    def get(self, name="Greg"):
        with self.store.read() as tx:
            return tx.people.get(name)

    def log_of(self, name="Greg"):
        with self.store.read() as tx:
            return [(r["event_seq"], r["outcome"], r["detail"]) for r in tx.people.recent_log(name)]

    def emit(self, etype, key="BEE-1", actor="Amy", ago=0, project="BEE", title="Fix login", **data):
        ticket = {"key": key, "title": title, "status": "backlog", "type": "task", "priority": "medium",
                  "assignee": None, "created_by": "Amy"}
        ticket.update(data.pop("ticket", {}))
        for gone in data.pop("without", ()):
            del ticket[gone]
        with self.store.write(CTX) as tx:
            return tx.events.append(etype, "ticket", key, {"ticket": ticket, **data}, "req", self.clock.stamp(ago),
                                    project=project, actor_principal="local", actor_agent=actor)

    def assigned(self, to="Greg", **kw):
        return self.emit("ticket.created", ticket={"assignee": to}, **kw)

    def head(self):
        with self.store.read() as tx:
            return tx.events.head()


class Worker(WorkerCase):
    def test_new_person_does_not_replay_history(self):
        fake = self.fake()
        for _ in range(3):
            old = self.assigned()
        self.person()
        self.assertEqual(self.get()["cursor_seq"], old)
        n = self.notifier(fake)
        self.assertEqual(n.tick(), 0)
        self.assertEqual(fake.requests, [])
        new = self.assigned(key="BEE-9")
        self.assertEqual(n.tick(), 1)
        self.assertEqual([c for c, _ in fake.messages], ["100"])
        self.assertEqual(self.get()["cursor_seq"], new)

    def test_a_null_cursor_starts_at_the_head(self):
        """Defensive: create() sets the cursor, but a NULL one (not started) must never replay either."""
        fake = self.fake()
        pid = self.person()
        old = self.assigned()
        with self.store.write(CTX) as tx:
            tx.people.reset_cursor(pid, None)
        n = self.notifier(fake)
        self.assertEqual((n.tick(), fake.requests, self.get()["cursor_seq"]), (0, [], old))
        self.assigned()
        self.assertEqual(n.tick(), 1)

    def test_owner_mapping_added_later_sends_nothing_old(self):
        """The cursor moves over every event read, also of projects the person doesn't own (yet)."""
        fake = self.fake()
        self.person(projects=())
        n = self.notifier(fake)
        last = [self.assigned(project="LL", key="LL-1"), self.assigned(project="LL", key="LL-2")][-1]
        self.assertEqual(n.tick(), 0)
        self.assertEqual(self.get()["cursor_seq"], last, "passed, though not theirs")
        with self.store.write(CTX) as tx:
            tx.people.set_project_owners("LL", ["Greg"])
        self.assertEqual((n.tick(), fake.requests), (0, []), "nothing old after the mapping")
        self.assigned(project="LL", key="LL-3")
        self.assertEqual(n.tick(), 1)
        self.assertTrue(fake.texts()[0].startswith("Lemon Lab · LL-3\nAssigned to you by Amy\n"))

    def test_assigned_ticket_sends_one_message(self):
        fake = self.fake()
        self.person()
        n = self.notifier(fake, base_url="https://board.example")
        seq = self.assigned(key="BEE-41", title="Fix login on mobile")
        self.assertEqual(n.tick(), 1)
        self.assertEqual(fake.messages, [("100", "Beehive · BEE-41\nAssigned to you by Amy\nFix login on mobile\n"
                                                 "https://board.example/#BEE")])
        self.assertNotIn("parse_mode", fake.requests[0]["body"], "plain text")
        self.assertEqual(self.log_of(), [(seq, "sent", "assigned")])
        self.assertEqual(self.get()["cursor_seq"], seq)
        self.assertEqual(n.tick(), 0)
        self.assertEqual(len(fake.requests), 1, "one message per event, once")

    def test_comment_and_move_on_own_ticket(self):
        fake = self.fake()
        self.person(aliases=["greg-cli"])
        n = self.notifier(fake)
        mine = {"created_by": "greg-cli"}
        self.emit("comment.created", ticket=mine, comment={"id": 1, "body": "Which browser?"})
        self.emit("ticket.moved", ticket=mine, **{"from": "backlog", "to": "in_progress"})
        self.emit("ticket.moved", ticket={"created_by": "Stranger"}, **{"from": "backlog", "to": "in_progress"})
        self.assertEqual(n.tick(), 2)
        self.assertEqual(fake.texts(), ['Beehive · BEE-1\nNew comment from Amy\nFix login\n"Which browser?"',
                                        "Beehive · BEE-1\nStatus changed from Backlog to In Progress by Amy\n"
                                        "Fix login"])
        self.assertEqual(self.clock.slept, [1.0], "sends to one chat are spaced a second apart")

    def test_own_action_sends_nothing(self):
        fake = self.fake()
        self.person(aliases=["greg-cli"])
        n = self.notifier(fake)
        self.assigned(actor="Greg")
        last = self.emit("comment.created", actor="GREG-CLI", ticket={"created_by": "Greg"}, comment={"body": "x"})
        self.assertEqual((n.tick(), fake.requests), (0, []))
        self.assertEqual(self.get()["cursor_seq"], last, "the cursor still moves")
        self.assertEqual(self.log_of(), [], "not logged one by one")

    def test_restart_does_not_duplicate(self):
        fake = self.fake()
        self.person()
        self.assigned()
        self.assertEqual(self.notifier(fake).tick(), 1)
        again = self.notifier(fake)  # a new process: only the stored cursor is left
        self.assertEqual((again.tick(), len(fake.requests)), (0, 1))
        self.assigned(key="BEE-2")
        self.assertEqual((again.tick(), len(fake.requests)), (1, 2))

    def test_403_for_one_person_does_not_block_the_other(self):
        fake = self.fake({"100": [403]})
        self.person("Greg", "100")
        self.person("Amy", "200")
        n = self.notifier(fake)
        first = self.assigned("Greg", actor="Maya")
        self.assigned("Amy", actor="Maya", key="BEE-2")
        self.assertEqual(n.tick(), 1)
        self.assertEqual(fake.texts("200"), ["Beehive · BEE-2\nAssigned to you by Maya\nFix login"])
        self.assertEqual(self.log_of("Greg"), [(first, "skipped_failed",
                                                "assigned: Forbidden: bot was blocked by the user")])
        self.assertEqual(self.get("Greg")["cursor_seq"], self.head(), "skipped: the cursor moved on")
        self.assigned("Greg", actor="Maya", key="BEE-3")
        self.assertEqual(n.tick(), 1, "and the next event reaches them")
        self.assertEqual(fake.texts("100"), ["Beehive · BEE-3\nAssigned to you by Maya\nFix login"])
        self.assertEqual(n.tick(), 0)

    def test_429_waits_then_retries(self):
        fake = self.fake({"100": [(429, 30)]})
        self.person("Greg", "100")
        self.person("Amy", "200")
        n = self.notifier(fake)
        seq = self.assigned("Greg", actor="Maya")
        before = self.get()["cursor_seq"]
        self.assertEqual(n.tick(), 0)
        self.assertEqual((self.get()["cursor_seq"], self.log_of()), (before, []), "the cursor stays")
        self.assigned("Amy", actor="Maya", key="BEE-2")
        self.assertEqual(n.tick(), 1, "the other person is not held up")
        self.assertEqual(len([r for r in fake.requests if r["chat_id"] == "100"]), 1, "no request while waiting")
        self.clock.t += 29
        self.assertEqual(n.tick(), 0)
        self.clock.t += 2
        self.assertEqual(n.tick(), 1)
        self.assertEqual(len(fake.texts("100")), 1, "exactly one message")
        self.assertEqual(self.log_of(), [(seq, "sent", "assigned")])
        self.assertTrue(any("asked to wait 30s" in line for line in self.logged), self.logged)

    def test_5xx_keeps_cursor_and_retries(self):
        fake = self.fake({"100": [500, 502]})
        self.person()
        n = self.notifier(fake)
        before = self.get()["cursor_seq"]
        seq = self.assigned()
        self.assigned(key="BEE-2")
        self.assertEqual(n.tick(), 0)
        self.assertEqual((self.get()["cursor_seq"], self.log_of(), len(fake.requests)), (before, [], 1))
        self.assertEqual((n.tick(), len(fake.requests)), (0, 1), "backing off: no request yet")
        self.clock.t += worker.BACKOFF_FIRST_SECONDS + 0.1
        self.assertEqual((n.tick(), len(fake.requests)), (0, 2), "the second failure")
        self.clock.t += worker.BACKOFF_FIRST_SECONDS + 0.1
        self.assertEqual((n.tick(), len(fake.requests)), (0, 2), "the back-off doubled")
        self.clock.t += worker.BACKOFF_FIRST_SECONDS
        self.assertEqual(n.tick(), 2, "both events, in order, once")
        self.assertEqual([t.split("\n")[0] for t in fake.texts()], ["Beehive · BEE-1", "Beehive · BEE-2"])
        self.assertEqual(self.log_of()[-1], (seq, "sent", "assigned"))
        failures = [line for line in self.logged if "send failed" in line]
        self.assertEqual(len(failures), 1, "an outage is logged once, not per retry")
        self.assertTrue(any("works again" in line for line in self.logged))

    def test_a_rejected_token_skips_nothing(self):
        fake = self.fake({"100": [401]})
        self.person()
        n = self.notifier(fake)
        before = self.get()["cursor_seq"]
        self.assigned()
        self.assertEqual((n.tick(), self.get()["cursor_seq"], self.log_of()), (0, before, []))
        self.assertTrue(any("rejected the bot token" in line for line in self.logged))
        self.clock.t += 60
        self.assertEqual(n.tick(), 1, "sent once the token works")

    def test_events_older_than_24h_are_skipped_and_logged(self):
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        old = self.assigned(key="BEE-1", ago=3 * 86400)
        self.assigned(key="BEE-2", ago=3 * 86400, to="Maya")  # not theirs: passed without a log row
        edge = self.assigned(key="BEE-3", ago=86400 + 60)
        fresh = self.assigned(key="BEE-4", ago=23 * 3600)
        self.assertEqual(n.tick(), 1)
        self.assertEqual([t.split("\n")[0] for t in fake.texts()], ["Beehive · BEE-4"])
        note = "assigned: older than 24 h when it could be sent"
        self.assertEqual(self.log_of(), [(fresh, "sent", "assigned"), (edge, "skipped_old", note),
                                         (old, "skipped_old", note)])
        self.assertEqual((self.notifier(fake).tick(), len(fake.requests)), (0, 1), "nothing again after a restart")

    def test_deleted_ticket_is_skipped(self):
        """An event from before created_by was in the summary: the creator is read from the ticket row; a ticket
        that is gone gives no message and no crash."""
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        with self.store.write(CTX) as tx:
            tx.tickets.create(self.bee, 7, "Still here", "", "backlog", "task", "medium", "", "[]", None, 1.0,
                              "Greg", self.clock.stamp())
            tx.tickets.create(self.bee, 8, "Not theirs", "", "backlog", "task", "medium", "", "[]", None, 2.0,
                              "Maya", self.clock.stamp())
        moved = {"from": "backlog", "to": "done"}
        self.emit("ticket.moved", key="BEE-99", without=("created_by",), **moved)       # the ticket is gone
        self.emit("ticket.moved", key="GONE-1", project="BEE", without=("created_by",), **moved)
        self.emit("ticket.moved", key="nonsense", without=("created_by",), **moved)
        self.emit("comment.created", key="BEE-8", without=("created_by",), comment={"body": "x"})
        kept = self.emit("ticket.moved", key="BEE-7", title="Still here", without=("created_by",), **moved)
        self.assertEqual(n.tick(), 1)
        self.assertEqual(fake.texts(), ["Beehive · BEE-7\nStatus changed from Backlog to Done by Amy\nStill here"])
        self.assertEqual((self.get()["cursor_seq"], self.log_of()), (kept, [(kept, "sent", "moved")]))

    def test_the_log_never_holds_the_token(self):
        """A receiver that quotes the request URL in its errors: the delivery log and the server log stay clean."""
        fake = self.fake({"100": [403, 500]}, echo_path=True)
        self.person()
        n = self.notifier(fake)
        self.assigned()
        self.assigned(key="BEE-2")
        self.assertEqual(n.tick(), 0)
        details = [d for _, _, d in self.log_of()]
        self.assertEqual(len(details), 1)
        self.assertIn("Forbidden", details[0])
        for text in details + self.logged:
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("TEST-fake", text)
        self.assertTrue(any("send failed" in line for line in self.logged))

    def test_disabled_person_gets_nothing_and_no_backlog(self):
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        with self.store.write(CTX) as tx:
            tx.people.update("Greg", enabled=False)
        self.assigned()
        self.assertEqual((n.tick(), fake.requests), (0, []))
        with self.store.write(CTX) as tx:
            tx.people.update("Greg", enabled=True)
        self.assertEqual((n.tick(), fake.requests), (0, []), "the muted time is not sent afterwards")
        self.assigned(key="BEE-2")
        self.assertEqual(n.tick(), 1)

    def test_many_events_are_paged_and_an_idle_tick_writes_nothing(self):
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        for i in range(worker.PAGE + 20):
            last = self.assigned(to="Maya", key=f"BEE-{i + 1}")
        self.assertEqual(n.tick(), 0)
        self.assertEqual(self.get()["cursor_seq"], last)
        writes = []
        real = self.store.write

        def counting(*a, **kw):
            writes.append(1)
            return real(*a, **kw)
        self.store.write = counting
        self.assertEqual((n.tick(), writes), (0, []), "nothing new: no write transaction at all")

    def test_inactive_database_does_nothing(self):
        fake = self.fake()
        self.person()
        self.assigned()
        state = {"on": False}
        n = self.notifier(fake, active=lambda: state["on"])
        self.assertEqual((n.tick(), fake.requests), (0, []))
        state["on"] = True
        self.assertEqual(n.tick(), 1)

    def test_no_transaction_is_open_during_the_send(self):
        """The network call happens outside every Store transaction, and the write lock is free during it."""
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        self.assigned()
        seen = []
        real_send = telegram.send

        def send(*a, **kw):
            seen.append(self.store.write_lock.acquire(blocking=False))
            if seen[-1]:
                self.store.write_lock.release()
            return real_send(*a, **kw)
        telegram.send = send
        self.addCleanup(setattr, telegram, "send", real_send)
        self.assertEqual((n.tick(), seen), (1, [True]))

    def test_no_read_is_open_during_the_send(self):
        """TKT-233: the project name and the status labels are read in a transaction that is closed before the
        network call, one read per message."""
        fake = self.fake()
        self.person()
        store, opened, during = self.store, [], []

        class Watched:
            write_lock = store.write_lock

            @contextlib.contextmanager
            def read(self, *a, **kw):
                with store.read(*a, **kw) as tx:
                    opened.append("read")
                    try:
                        yield tx
                    finally:
                        opened.pop()

            @contextlib.contextmanager
            def write(self, *a, **kw):
                with store.write(*a, **kw) as tx:
                    opened.append("write")
                    try:
                        yield tx
                    finally:
                        opened.pop()

        n = Notifier(Watched(), TOKEN, api_base=fake.url, now=self.clock.now, sleep=self.clock.sleep)
        self.assigned()
        self.emit("ticket.moved", ticket={"created_by": "Greg"}, **{"from": "backlog", "to": "done"})
        real_send = telegram.send

        def send(*a, **kw):
            during.append(list(opened))
            return real_send(*a, **kw)
        telegram.send = send
        self.addCleanup(setattr, telegram, "send", real_send)
        self.assertEqual((n.tick(), during), (2, [[], []]))
        self.assertEqual([t.split("\n")[0] for t in fake.texts()], ["Beehive · BEE-1"] * 2, "and the name was read")

    def test_project_name_with_odd_characters(self):
        fake = self.fake()
        odd = "*Bée* _hive_ <b>&</b> [x](y) · 蜂の巣 🐝"
        self.project("ODD", odd)
        self.project("NL", "  Two\nlines\t Ltd ")
        self.person(projects=("ODD", "NL"))
        n = self.notifier(fake)
        self.assigned(project="ODD", key="ODD-1")
        self.assigned(project="NL", key="NL-1")
        self.assertEqual(n.tick(), 2)
        self.assertEqual(fake.texts(), [f"{odd} · ODD-1\nAssigned to you by Amy\nFix login",
                                        "Two lines Ltd · NL-1\nAssigned to you by Amy\nFix login"])
        self.assertEqual(fake.requests[0]["body"], {"chat_id": "100", "text": fake.texts()[0]}, "no parse_mode")

    def test_the_project_name_is_the_one_it_has_now(self):
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        self.assigned()
        with self.store.write(CTX) as tx:
            tx.projects.update(self.bee, {"name": "Beehive Ltd"})
        self.assertEqual(n.tick(), 1)
        self.assertEqual(fake.texts()[0].split("\n")[0], "Beehive Ltd · BEE-1")
        self.assigned(project="bee", key="BEE-2")
        self.assertEqual(n.tick(), 1)
        self.assertEqual(fake.texts()[1].split("\n")[0], "Beehive Ltd · BEE-2", "found whatever the key's case")

    def test_missing_project_sends_the_key_alone(self):
        """A project deleted between the pass's read of the people and the send: the message still goes, without
        a name, with the status ids, and nothing crashes."""
        fake = self.fake()
        gone = self.project("GONE", "Gone soon")
        self.person(projects=("BEE", "GONE"))
        n = self.notifier(fake, base_url="https://board.example")
        seq = self.emit("ticket.moved", key="GONE-4", project="GONE", ticket={"created_by": "Greg"},
                        **{"from": "backlog", "to": "in_progress"})
        decide = n._decide

        def decide_then_delete(event, person):
            kind = decide(event, person)
            with self.store.write(CTX) as tx:
                tx.projects.delete(gone)
            return kind
        n._decide = decide_then_delete
        self.assertEqual(n.tick(), 1)
        self.assertEqual(fake.texts(), ["GONE-4\nStatus changed from backlog to in_progress by Amy\nFix login\n"
                                        "https://board.example/#GONE"])
        self.assertEqual(self.log_of(), [(seq, "sent", "moved")])

    def test_status_label_falls_back_to_the_id(self):
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        mine = {"created_by": "Greg"}
        self.emit("ticket.moved", ticket=mine, **{"from": "in_review", "to": "qa_hold"})  # not in the workflow
        self.emit("ticket.moved", ticket=mine, **{"from": "qa_hold", "to": "in_test"})
        self.assertEqual(n.tick(), 2)
        self.assertEqual([t.split("\n")[1] for t in fake.texts()],
                         ["Status changed from In Review to qa_hold by Amy",
                          "Status changed from qa_hold to In Test by Amy"])
        for broken in (None, "", "not json", "{}", '[1, {"id": "a"}, {"id": "b", "label": 2}]'):
            self.assertEqual(worker._status_labels(broken), {}, broken)
        self.assertEqual(worker._status_labels('[{"id": "a", "label": "A", "kind": "active"}]'), {"a": "A"})

    def test_long_comment_is_cut_at_300(self):
        fake = self.fake()
        self.person()
        n = self.notifier(fake, base_url="https://board.example")
        body = "Line one\nline two *x* " + "y" * 400
        self.emit("comment.created", ticket={"created_by": "Greg"}, comment={"id": 1, "body": body})
        self.assertEqual(n.tick(), 1)
        self.assertEqual(fake.texts(), ['Beehive · BEE-1\nNew comment from Amy\nFix login\n"' + body[:300] + '…"\n'
                                        "https://board.example/#BEE"])

    def test_run_survives_a_failing_pass_and_stops(self):
        import threading
        fake = self.fake()
        self.person()
        n = self.notifier(fake)
        stop, calls = threading.Event(), []

        def tick():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError(f"boom {TOKEN}")
            stop.set()
            return 0
        n.tick = tick
        real, worker.POLL_SECONDS = worker.POLL_SECONDS, 0.01
        self.addCleanup(setattr, worker, "POLL_SECONDS", real)
        t = threading.Thread(target=n.run, args=(stop,))
        t.start()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("a pass failed (RuntimeError)" in line for line in self.logged), self.logged)
        self.assertFalse(any(TOKEN in line for line in self.logged), "only the error's type is logged")


# ---------------------------------------------------------------- the server and the token file

def write_token(directory, mode=0o600, name="telegram-token"):
    path = Path(directory) / name
    path.write_text(TOKEN + "\n")
    os.chmod(path, mode)
    return path


class ServerTokenFile(unittest.TestCase):
    def server(self, **env):
        srv = Server(extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0", "LESTO_NOTIFY_POLL_SECONDS": "0.1", **env})
        self.addCleanup(srv.cleanup)
        return srv

    def test_no_setting_no_thread_no_line(self):
        srv = self.server().start()
        self.assertNotIn("telegram", srv.log().lower())

    def test_missing_token_file_starts_server_without_sending(self):
        fake = FakeTelegram().start()
        self.addCleanup(fake.stop)
        srv = self.server(LESTO_TELEGRAM_TOKEN_FILE="telegram-token", LESTO_TELEGRAM_API_BASE=fake.url).start()
        self.assertIn(f"telegram notifications off: no token file ({srv.dir / 'telegram-token'})", srv.log())
        self.assertTrue(srv.get("/api/health")["ok"])
        self.assertEqual(fake.requests, [])

    def test_wide_token_file_refuses_to_start(self):
        srv = self.server(LESTO_TELEGRAM_TOKEN_FILE="telegram-token")
        write_token(srv.dir, 0o644)
        proc = srv.spawn()
        self.assertEqual(proc.wait(timeout=30), 2, srv.log())
        self.assertIn("is readable by group or others (mode 644); run: chmod 600", srv.log())
        self.assertNotIn(TOKEN, srv.log())
        self.assertFalse(srv.db.exists(), "refused before the bind: the database was never touched")

    def test_a_file_that_holds_no_token_refuses_to_start(self):
        srv = self.server(LESTO_TELEGRAM_TOKEN_FILE="telegram-token")
        (srv.dir / "telegram-token").write_text("hunter2-not-a-token\n")
        os.chmod(srv.dir / "telegram-token", 0o600)
        proc = srv.spawn()
        self.assertEqual(proc.wait(timeout=30), 2, srv.log())
        self.assertIn("doesn't hold a Telegram bot token", srv.log())
        self.assertNotIn("hunter2", srv.log())

    def test_api_base_override_must_be_loopback(self):
        srv = self.server(LESTO_TELEGRAM_API_BASE="https://evil.example")
        proc = srv.spawn()
        self.assertEqual(proc.wait(timeout=30), 2, srv.log())
        self.assertIn("LESTO_TELEGRAM_API_BASE", srv.log())

    def test_token_file_starts_the_worker_and_the_token_is_never_logged(self):
        fake = FakeTelegram().start()
        self.addCleanup(fake.stop)
        srv = self.server(LESTO_TELEGRAM_TOKEN_FILE="telegram-token", LESTO_TELEGRAM_API_BASE=fake.url,
                          LESTO_PUBLIC_URL="https://board.tail0a1b2c.ts.net/")
        path = write_token(srv.dir)
        srv.start()
        self.assertIn(f"telegram notifications on (token file {path}, board link https://board.tail0a1b2c.ts.net, "
                      f"TEST receiver {fake.url})", srv.log())
        srv.stop()
        self.assertNotIn(TOKEN, srv.log())
        self.assertNotIn("TEST-fake", srv.log())
        srv.start()  # the shutdown left nothing that stops a restart


if __name__ == "__main__":
    unittest.main()
