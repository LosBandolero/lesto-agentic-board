"""GET /api/v1/events, the change feed (TKT-107; ADR-0009 §7, §9, E4, E7-E9, E13, E14, A.4).

- Feed: after/before/order, `after=now`, has_more, next_cursor on every page, no gaps and no duplicates across pages
  (also while writers race the poller), the filters (project, subject, type, actor = principal OR agent), the
  cursor errors (400 validation_failed / invalid_cursor, 410 cursor_expired).
- Window: the 10,000-seq bound of a `type` filter, or `actor` with `project` (E4/E13); `actor` alone is unbounded.
- Backfill: an instance upgraded from before v1 serves its old history and comments like any other event (E14).
- Sidecar: state.json (A.4) catches a restore the server can't see and rotates the epoch before serving; the
  known limit (kill -9 plus a hand restore) is pinned down, with its backstop (a cursor above the head is 410).
- Guide: recipe 4 of docs/integration-guide.md (the chat bot) runs as written against a throwaway server.
"""
import contextlib
import json
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

from harness import PYTHON, ROOT, Server, clean_env, legacy_schema, sqlite_only

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lesto.storage import sidecar  # noqa: E402

V1 = "/api/v1"
WINDOW = 10_000


def seq_of(event_id):
    return int(event_id.split(".")[1])


def epoch_of(event_id):
    return event_id.split(".")[0]


class FeedCase(unittest.TestCase):
    """One server per class; each test starts from its own `after=now` cursor and uses its own project keys."""
    srv = None

    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.srv.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.cleanup()

    def call(self, method, path, body=None):
        return self.srv.request(method, V1 + path, body)

    def ok(self, method, path, body=None):
        status, out = self.call(method, path, body)
        self.assertLess(status, 300, f"{method} {path}: {out}")
        return out

    def events(self, **params):
        return self.ok("GET", "/events?" + urlencode(params))

    def error(self, query, status, code):
        st, out = self.call("GET", "/events?" + query)
        self.assertEqual((st, out["error"]["code"]), (status, code), f"{query}: {out}")
        return out["error"]

    def head(self):
        return self.events(after="now")["next_cursor"]

    def walk(self, cursor, **params):
        """Every event after cursor, following next_cursor while has_more; also the pages."""
        items, pages = [], []
        while True:
            page = self.events(after=cursor, **params)
            pages.append(page)
            self.assertIsNotNone(page["next_cursor"])
            items += page["items"]
            if page["items"]:
                self.assertGreaterEqual(seq_of(page["next_cursor"]), seq_of(page["items"][-1]["id"]))
            cursor = page["next_cursor"]
            if not page["has_more"]:
                return items, pages, cursor

    def table_seqs(self, after_seq):
        return [s for (s,) in self.srv.sql("SELECT seq FROM events WHERE seq > ? ORDER BY seq", (after_seq,))]


class Feed(FeedCase):
    def test_after_now_is_the_head_and_the_head_is_a_valid_cursor(self):
        page = self.events(after="now")
        self.assertEqual((page["items"], page["has_more"]), ([], False))
        self.assertRegex(page["next_cursor"], r"^[0-9a-f]{8}\.[0-9]+$")
        again = self.events(after=page["next_cursor"])
        self.assertEqual(again, {"items": [], "next_cursor": page["next_cursor"], "has_more": False},
                         "a poller at the head gets an empty page and keeps its cursor")
        epoch = self.srv.sql("SELECT value FROM meta WHERE key = 'epoch'")[0][0]
        self.assertEqual(epoch_of(page["next_cursor"]), epoch)

    def test_pages_oldest_first_without_gaps_or_duplicates(self):
        start = self.head()
        self.ok("POST", "/projects", {"key": "FA", "name": "Feed A"})
        for n in range(7):
            self.ok("POST", "/projects/FA/tickets", {"title": f"t{n}", "actor": "bot"})
        items, pages, end = self.walk(start, limit=3)
        self.assertEqual([seq_of(e["id"]) for e in items], self.table_seqs(seq_of(start)))
        self.assertEqual(len(items), 8)
        self.assertEqual([len(p["items"]) for p in pages], [3, 3, 2])
        self.assertEqual([p["has_more"] for p in pages], [True, True, False])
        for p in pages[:-1]:
            self.assertEqual(p["next_cursor"], p["items"][-1]["id"])
        self.assertEqual(end, items[-1]["id"])
        self.assertEqual([e["type"] for e in items], ["project.created"] + ["ticket.created"] * 7)
        e = items[1]
        self.assertEqual(set(e), {"id", "type", "occurred_at", "project", "subject", "actor", "request_id", "data"})
        self.assertEqual((e["project"], e["subject"], e["actor"]),
                         ("FA", {"type": "ticket", "key": "FA-1"}, {"principal": "local", "agent": "bot", "display": "bot", "service": False}))
        self.assertRegex(e["occurred_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        # no `after`: the feed starts at the oldest event
        first = self.events(limit=1)
        self.assertEqual(seq_of(first["items"][0]["id"]), self.srv.sql("SELECT MIN(seq) FROM events")[0][0])

    def test_newest_first_with_before(self):
        start = self.head()
        self.ok("POST", "/projects", {"key": "FD", "name": "Feed D"})
        for n in range(4):
            self.ok("POST", "/projects/FD/tickets", {"title": f"t{n}"})
        page = self.events(order="desc", limit=2)
        newest = [seq_of(e["id"]) for e in page["items"]]
        self.assertEqual(newest, sorted(self.table_seqs(seq_of(start)), reverse=True)[:2])
        self.assertTrue(page["has_more"])
        self.assertEqual(page["next_cursor"], page["items"][-1]["id"])
        seen, cursor = newest, page["next_cursor"]
        while True:
            page = self.events(order="desc", before=cursor, limit=50)
            seen += [seq_of(e["id"]) for e in page["items"]]
            cursor = page["next_cursor"]
            self.assertIsNotNone(cursor, "desc keeps a cursor at the oldest event too")
            if not page["has_more"]:
                break
        self.assertEqual(seen, sorted(self.table_seqs(0), reverse=True))
        self.assertEqual(self.events(order="desc", before=cursor),
                         {"items": [], "next_cursor": cursor, "has_more": False})

    def test_filters(self):
        start = self.head()
        self.ok("POST", "/projects", {"key": "FB", "name": "Feed B"})
        self.ok("POST", "/projects", {"key": "FC", "name": "Feed C"})
        self.ok("POST", "/projects/FB/tickets", {"title": "one", "actor": "robo"})
        self.ok("POST", "/projects/FC/tickets", {"title": "two"})
        self.ok("PATCH", "/tickets/FB-1", {"status": "in_progress", "comment": "go", "actor": "local"})
        self.ok("DELETE", "/projects/FC?actor=admin")

        def types(**params):
            return [(e["type"], e["subject"]["key"]) for e in self.walk(start, **params)[0]]
        self.assertEqual(types(project="fb"), [("project.created", "FB"), ("ticket.created", "FB-1"),
                                               ("ticket.moved", "FB-1"), ("comment.created", "FB-1")])
        self.assertEqual(types(project="FC"), [("project.created", "FC"), ("ticket.created", "FC-1"),
                                               ("project.deleted", "FC")], "events outlive the project")
        self.assertEqual(types(subject="ticket:fb-1"), [("ticket.created", "FB-1"), ("ticket.moved", "FB-1"),
                                                        ("comment.created", "FB-1")], "a ticket's comments too")
        self.assertEqual(types(subject="project:FC"), [("project.created", "FC"), ("project.deleted", "FC")])
        self.assertEqual(types(type="comment.created,project.deleted"),
                         [("comment.created", "FB-1"), ("project.deleted", "FC")])
        self.assertEqual(types(actor="robo"), [("ticket.created", "FB-1")], "the agent")
        # the principal: every token-free write is `local`; the agent `local` (FB-1's move) is matched once
        self.assertEqual(len(types(actor="local")), 7)
        self.assertEqual(types(actor="admin", project="FC"), [("project.deleted", "FC")])
        self.assertEqual(types(project="FB", type="ticket.moved"), [("ticket.moved", "FB-1")])
        self.assertEqual(types(project="NOPE"), [], "an unknown key filters, it doesn't 404")
        moved = self.walk(start, type="ticket.moved")[0][0]
        self.assertEqual((moved["data"]["from"], moved["data"]["to"]), ("backlog", "in_progress"))

    def test_ticket_events_carry_created_by(self):
        """TKT-231: data.ticket names the ticket's creator on ticket and comment events (additive)."""
        start = self.head()
        self.ok("POST", "/projects", {"key": "FG", "name": "Feed G"})
        self.ok("POST", "/projects/FG/tickets", {"title": "owned", "actor": "Greg"})
        self.ok("POST", "/tickets/FG-1/comments", {"body": "a question", "actor": "Amy"})
        self.ok("PATCH", "/tickets/FG-1", {"status": "in_progress", "actor": "Amy"})
        self.ok("POST", "/projects/FG/tickets", {"title": "anonymous"})
        events = [e for e in self.walk(start, project="FG")[0] if e["subject"]["type"] == "ticket"]
        self.assertEqual([(e["type"], e["data"]["ticket"]["created_by"]) for e in events],
                         [("ticket.created", "Greg"), ("comment.created", "Greg"), ("ticket.moved", "Greg"),
                          ("ticket.created", None)])

    def test_cursor_errors(self):
        head = self.head()
        epoch, seq = head.split(".")
        foreign = f"{int(epoch, 16) ^ 0xFFFFFFFF:08x}"
        self.error("after=nonsense", 400, "validation_failed")
        self.error("before=3f9a01c2&order=desc", 400, "validation_failed")
        self.error(f"after={epoch}.007", 400, "invalid_cursor")
        self.error(f"after={epoch}.{'9' * 20}", 400, "invalid_cursor")
        self.error(f"after={foreign}.1", 410, "cursor_expired")
        self.error(f"after={foreign}.0", 410, "cursor_expired")
        self.error(f"before={foreign}.1&order=desc", 410, "cursor_expired")
        self.error(f"after={epoch}.{int(seq) + 1}", 410, "cursor_expired")
        self.error(f"after={head}&before={head}", 400, "validation_failed")
        self.error(f"after={head}&order=desc", 400, "validation_failed")
        self.error(f"before={head}", 400, "validation_failed")
        self.error("cursor=x", 400, "unknown_parameter")  # E7: no cursor parameter
        self.error("order=sideways", 400, "validation_failed")
        self.error("subject=FB-1", 400, "validation_failed")
        self.error("limit=0", 400, "validation_failed")

    def test_concurrent_writers_never_make_the_poller_skip_or_repeat(self):
        start = self.head()
        self.ok("POST", "/projects", {"key": "FX", "name": "Feed X"})
        errors = []

        def writer(n):
            try:
                for i in range(12):
                    st, out = self.srv.request("POST", V1 + "/projects/FX/tickets", {"title": f"w{n}-{i}"})
                    if st != 201:
                        errors.append((st, out))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        seen, cursor = [], start

        def poll_once():
            nonlocal cursor
            page = self.events(after=cursor, limit=7)
            seen.extend(seq_of(e["id"]) for e in page["items"])
            cursor = page["next_cursor"]
            return page["has_more"]

        while any(t.is_alive() for t in threads):
            poll_once()
        for t in threads:
            t.join()
        while poll_once():
            pass
        self.assertEqual(errors, [])
        self.assertEqual(len(seen), len(set(seen)), "no duplicates")
        self.assertEqual(seen, sorted(seen), "oldest first")
        self.assertEqual(seen, self.table_seqs(seq_of(start)), "every committed event, none skipped")
        self.assertEqual(len(seen), 1 + 4 * 12)


class Window(FeedCase):
    """E4/E13: a type filter, or actor with project/subject, scans at most 10,000 seqs per request."""

    def filler(self, n):
        if self.srv.dialect == "postgresql":
            self.srv.sql("INSERT INTO events (type, occurred_at, project, subject_type, subject_key, actor_agent, "
                         "request_id, data) SELECT 'test.filler', now(), 'FW', 'project', 'FW', 'filler', 'filler', "
                         f"'{{}}'::jsonb FROM generate_series(1, {int(n)})")
        else:
            self.srv.sql("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?) "
                         "INSERT INTO events (type, occurred_at, project, subject_type, subject_key, actor_agent, "
                         "request_id, data) SELECT 'test.filler', '2026-11-12T00:00:00Z', 'FW', 'project', 'FW', "
                         "'filler', 'filler', '{}' FROM n", (int(n),))

    def test_short_pages_advance_and_has_more_says_ask_again(self):
        self.ok("POST", "/projects", {"key": "FW", "name": "Window"})
        start = self.head()
        self.filler(WINDOW + 50)
        self.ok("POST", "/projects/FW/tickets", {"title": "needle", "actor": "rare"})
        s = seq_of(start)
        first = self.events(after=start, type="ticket.created")
        self.assertEqual((first["items"], first["has_more"]), ([], True), "an empty page that isn't the end")
        self.assertEqual(seq_of(first["next_cursor"]), s + WINDOW, "next_cursor moved past the scanned window")
        second = self.events(after=first["next_cursor"], type="ticket.created")
        self.assertEqual([e["data"]["ticket"]["title"] for e in second["items"]], ["needle"])
        self.assertFalse(second["has_more"])
        # actor with project: windowed too; actor alone: served by its index, no window
        windowed = self.events(after=start, project="FW", actor="rare")
        self.assertEqual((windowed["items"], windowed["has_more"]), ([], True))
        alone = self.events(after=start, actor="rare")
        self.assertEqual([e["subject"]["key"] for e in alone["items"]], ["FW-1"])
        self.assertFalse(alone["has_more"])
        busy = self.events(after=start, actor="filler", limit=5)
        self.assertEqual((len(busy["items"]), busy["has_more"]), (5, True), "stopped at limit, not at a window")
        # desc: the window bounds the scan backwards from the head too
        back = self.events(order="desc", type="project.created")
        self.assertEqual((back["items"], back["has_more"]), ([], True))
        self.assertLess(seq_of(back["next_cursor"]), seq_of(self.head()))


@sqlite_only("builds a pre-Alembic SQLite database with history and comments for revision 0004 to backfill")
class Backfill(unittest.TestCase):
    def test_backfilled_history_is_served_like_any_other_event(self):
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        ts = "2026-10-01T10:00:00Z"
        with contextlib.closing(sqlite3.connect(srv.db)) as c, c:
            c.executescript(legacy_schema())
            c.execute("INSERT INTO projects (id, key, name, next_number, created_at, updated_at) "
                      "VALUES (1, 'OLD', 'Old', 2, ?, ?)", (ts, ts))
            c.execute("INSERT INTO tickets (id, project_id, number, title, created_by, created_at, updated_at) "
                      "VALUES (1, 1, 1, 'Before v1', 'old-bot', ?, ?)", (ts, ts))
            c.execute("INSERT INTO history (id, ticket_id, field, new_value, actor, created_at) "
                      "VALUES (1, 1, 'created', 'backlog', 'old-bot', ?)", (ts,))
            c.execute("INSERT INTO comments (id, ticket_id, author, body, created_at) "
                      "VALUES (1, 1, 'someone', 'an old comment', '2026-10-02T10:00:00Z')")
        srv.start()
        srv.ok("PATCH", V1 + "/tickets/OLD-1", {"status": "in_progress", "actor": "new-bot"})
        page = srv.get(V1 + "/events?project=OLD")
        items = page["items"]
        self.assertEqual([(e["type"], e["request_id"], e["data"].get("backfilled")) for e in items],
                         [("ticket.created", "backfill-h1", True), ("comment.created", "backfill-c1", True),
                          ("ticket.moved", items[2]["request_id"], None)])
        self.assertEqual(items[0]["actor"], {"principal": None, "agent": "old-bot", "display": "old-bot", "service": False})
        self.assertEqual(items[0]["subject"], {"type": "ticket", "key": "OLD-1"})
        self.assertEqual(items[1]["data"]["comment"]["body"], "an old comment")
        self.assertEqual(items[0]["occurred_at"], ts)
        self.assertLess(seq_of(items[1]["id"]), seq_of(items[2]["id"]), "below every live event")
        self.assertEqual(srv.get(V1 + "/events?subject=ticket:OLD-1&type=comment.created")["items"], [items[1]])


# ---------------------------------------------------------------- the state.json sidecar (A.4)

class SidecarUnit(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="lesto-sidecar-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / sidecar.FILE

    def test_write_read_and_verdicts(self):
        self.assertIsNone(sidecar.read(self.path))
        self.assertIsNone(sidecar.rollback(None, "0000abcd", 5))
        sidecar.write(self.path, "0000abcd", 10, "f" * 32)
        state = sidecar.read(self.path)
        self.assertEqual((state["v"], state["epoch"], state["head_seq"], state["instance_id"]),
                         (1, "0000abcd", 10, "f" * 32))
        self.assertEqual([p.name for p in self.dir.iterdir()], [sidecar.FILE], "no temp file left behind")
        self.assertIsNone(sidecar.rollback(state, "0000abcd", 10), "the same head")
        self.assertIsNone(sidecar.rollback(state, "0000abcd", 12), "ahead (a kill -9 after writes)")
        self.assertIsNone(sidecar.rollback(state, "1111abcd", 3), "another epoch: its cursors 410 anyway")
        self.assertIn("went backwards", sidecar.rollback(state, "0000abcd", 9))
        self.path.write_text('{"restored": "bin/restore at 2026-11-12T10:00:00Z"}\n')
        self.assertIn("bin/restore", sidecar.rollback(sidecar.read(self.path), "0000abcd", 99))

    def test_unreadable(self):
        for text in ("not json", "[1]", '{"epoch": "XYZ", "head_seq": 1}', '{"epoch": "0000abcd", "head_seq": -1}',
                     '{"epoch": "0000abcd", "head_seq": true}', '{"epoch": "0000abcd"}'):
            with self.subTest(text=text):
                self.path.write_text(text)
                with self.assertRaises(sidecar.Unreadable):
                    sidecar.read(self.path)

    def test_the_restore_marker(self):
        """`lesto restore` (and bin/restore through it, TKT-174) writes this marker; tests/test_restore.py runs it."""
        sidecar.mark_restored(self.path, "lesto restore of lesto-20261112-100000.db")
        self.assertEqual([p.name for p in self.dir.iterdir()], [sidecar.FILE], "no temp file left behind")
        state = sidecar.read(self.path)
        self.assertTrue(state["restored"].startswith("lesto restore of lesto-20261112-100000.db at "))
        self.assertIn("lesto restore", sidecar.rollback(state, "0000abcd", 0))


class Sidecar(unittest.TestCase):
    def setUp(self):
        self.srv = Server()
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.state_path = self.srv.dir / sidecar.FILE

    def epoch(self):
        return self.srv.sql("SELECT value FROM meta WHERE key = 'epoch'")[0][0]

    def state(self):
        return json.loads(self.state_path.read_text())

    def head(self):
        return self.srv.get(V1 + "/events?after=now")["next_cursor"]

    def status(self, cursor):
        return self.srv.request("GET", V1 + f"/events?after={cursor}")

    def write(self, key="SC"):
        self.srv.ok("POST", V1 + "/projects", {"key": key, "name": key})

    def snapshot_aside(self):
        """POST /backups, copied out of backups/ at once (a snapshot in the same second shares its file name)."""
        snap = self.srv.ok("POST", V1 + "/backups", {})
        aside = self.srv.dir / "aside.db"
        shutil.copy2(self.srv.backups / snap["file"], aside)
        return aside

    def test_written_at_startup_and_shutdown_and_a_restart_keeps_the_epoch(self):
        epoch = self.epoch()
        self.assertEqual((self.state()["epoch"], self.state()["head_seq"]), (epoch, seq_of(self.head())))
        self.write()
        cursor = self.head()
        self.srv.stop()
        self.assertEqual((self.state()["epoch"], self.state()["head_seq"]), (epoch, seq_of(cursor)),
                         "shutdown records the final head")
        self.srv.start()
        self.assertEqual(self.epoch(), epoch)
        self.assertEqual(self.status(cursor)[0], 200, "a plain restart doesn't expire cursors")
        self.assertNotIn("event epoch", self.srv.log())

    def test_a_head_below_the_sidecar_rotates_the_epoch_before_serving(self):
        """A restore behind the server's back, as the sidecar sees it: the same epoch, fewer events. Rewriting the
        sidecar ahead of the database is the same comparison on both dialects (a pg_restore can't be staged)."""
        self.write()
        old = self.head()
        self.srv.stop()
        sidecar.write(self.state_path, epoch_of(old), seq_of(old) + 5)
        self.srv.start()
        self.assertIn("went backwards", self.srv.log())
        self.assertNotEqual(self.epoch(), epoch_of(old))
        st, out = self.status(old)
        self.assertEqual((st, out["error"]["code"]), (410, "cursor_expired"))
        self.assertEqual(self.state()["epoch"], self.epoch(), "the new epoch is recorded at once")
        self.assertEqual(self.srv.get(V1 + "/projects/SC")["key"], "SC", "the data itself is untouched")

    def test_the_restored_marker_rotates_once(self):
        old = self.head()
        self.srv.stop()
        self.state_path.write_text('{"restored": "by hand"}\n')
        self.srv.start()
        self.assertIn("restored by hand (by hand)", self.srv.log())
        rotated = self.epoch()
        self.assertNotEqual(rotated, epoch_of(old))
        self.assertNotIn("restored", self.state())
        self.srv.stop()
        self.srv.start()
        self.assertEqual(self.epoch(), rotated, "the marker is consumed")

    def test_an_unreadable_sidecar_is_logged_and_rewritten(self):
        epoch = self.epoch()
        self.srv.stop()
        self.state_path.write_text("{garbage")
        self.srv.start()
        self.assertIn("state.json is not JSON", self.srv.log())
        self.assertEqual(self.epoch(), epoch)
        self.assertEqual(self.state()["epoch"], epoch)

    def test_snapshots_update_it(self):
        self.write()
        cursor = self.head()
        st, out = self.srv.request("POST", V1 + "/backups", {})
        self.assertEqual(st, 201, out)
        self.assertEqual(self.state()["head_seq"], seq_of(cursor))

    @sqlite_only("copies a SQLite snapshot over the database file by hand")
    def test_a_hand_restore_of_a_snapshot_rotates_the_epoch(self):
        self.write("HA")
        snap_file = self.snapshot_aside()
        self.write("HB")
        cursor = self.head()
        self.srv.stop()
        for suffix in ("-wal", "-shm"):
            Path(f"{self.srv.db}{suffix}").unlink(missing_ok=True)
        shutil.copy2(snap_file, self.srv.db)
        self.srv.start()
        self.assertIn("went backwards", self.srv.log())
        st, out = self.status(cursor)
        self.assertEqual((st, out["error"]["code"]), (410, "cursor_expired"))
        self.assertEqual(self.srv.request("GET", V1 + "/projects/HB")[0], 404, "the snapshot's data")

    @sqlite_only("kill -9, then a SQLite snapshot copied over the database file by hand")
    def test_known_limit_kill_9_then_a_hand_restore(self):
        """A.4's known limit: the sidecar was last written at the snapshot, so a hand restore of that snapshot after
        a kill -9 looks like no rollback, and the epoch stays. The backstop: cursors above the head get 410."""
        self.write("KA")
        snap_file = self.snapshot_aside()
        at_snapshot = self.head()
        self.write("KB")
        later = self.head()
        self.srv.kill()
        for suffix in ("-wal", "-shm"):
            Path(f"{self.srv.db}{suffix}").unlink(missing_ok=True)
        shutil.copy2(snap_file, self.srv.db)
        self.srv.start()
        self.assertEqual(self.epoch(), epoch_of(at_snapshot), "not detected: the known limit")
        self.assertEqual(self.status(at_snapshot)[0], 200)
        st, out = self.status(later)
        self.assertEqual((st, out["error"]["code"]), (410, "cursor_expired"), "the backstop")


# ---------------------------------------------------------------- docs/integration-guide.md, recipe 4

def guide_block(text, heading):
    """The first ```python block after `heading` in the guide."""
    at = text.index(heading)
    m = re.compile(r"```python\n(.*?)```", re.S).search(text, at)
    return m.group(1)


class ChatStub(BaseHTTPRequestHandler):
    """A chat incoming webhook: records each {"text": ...} on its server's `posts`."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.posts.append(json.loads(body)["text"])
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class GuideRecipe(unittest.TestCase):
    """Recipe 4 (a chat bot posting ticket moves) exactly as the guide prints it, with lesto.py from §3, in token-free
    mode against a throwaway server; the chat webhook is a local stub that records what it is sent."""

    def setUp(self):
        self.srv = Server()
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.dir = Path(tempfile.mkdtemp(prefix="lesto-guide-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        guide = (ROOT / "docs" / "integration-guide.md").read_text(encoding="utf-8")
        (self.dir / "lesto.py").write_text(guide_block(guide, "## 3. A small Python helper"))
        (self.dir / "bot.py").write_text(guide_block(guide, "### Recipe 4"))
        self.chat = ThreadingHTTPServer(("127.0.0.1", 0), ChatStub)
        self.chat.posts = []
        threading.Thread(target=self.chat.serve_forever, daemon=True).start()
        self.addCleanup(self.chat.server_close)
        self.addCleanup(self.chat.shutdown)
        self.cursor_file = self.dir / "cursor.txt"
        self.bot = None

    def start_bot(self):
        env = clean_env(LESTO_URL=self.srv.url, CHAT_WEBHOOK_URL=f"http://127.0.0.1:{self.chat.server_port}/hook",
                        CURSOR_FILE=self.cursor_file)
        log = open(self.dir / "bot.log", "a")
        try:
            self.bot = subprocess.Popen([PYTHON, "bot.py"], cwd=self.dir, env=env, stdout=log,
                                        stderr=subprocess.STDOUT)
        finally:
            log.close()
        self.addCleanup(self.stop_bot)

    def stop_bot(self):
        if self.bot and self.bot.poll() is None:
            self.bot.send_signal(signal.SIGKILL)
            self.bot.wait(timeout=10)

    def wait_for(self, predicate, what, timeout=20):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            if self.bot.poll() is not None:
                self.fail(f"the bot exited ({self.bot.returncode}):\n{(self.dir / 'bot.log').read_text()}")
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}; posts: {self.chat.posts}\n{(self.dir / 'bot.log').read_text()}")

    def api(self, method, path, body=None):
        return self.srv.ok(method, V1 + path, body)

    def test_the_bot_posts_moves_and_resyncs_after_410(self):
        self.api("POST", "/projects", {"key": "TKT", "name": "Tickets"})
        self.api("POST", "/projects", {"key": "OTH", "name": "Other"})
        self.start_bot()
        self.wait_for(self.cursor_file.exists, "the bot to store its first cursor")
        self.api("POST", "/projects/TKT/tickets", {"title": "Fix the login", "actor": "ci"})
        self.api("POST", "/projects/OTH/tickets", {"title": "not this project"})
        self.api("PATCH", "/tickets/TKT-1", {"status": "done", "actor": "deploy"})
        self.api("POST", "/projects/TKT/releases", {"name": "v1.0", "actor": "release-bot"})
        expected = ["ci created TKT-1: Fix the login", "deploy moved TKT-1 backlog -> done: Fix the login",
                    "release-bot released v1.0", "release-bot moved TKT-1 done -> released: Fix the login"]
        self.wait_for(lambda: len(self.chat.posts) >= len(expected), "four chat lines")
        self.assertEqual(self.chat.posts, expected)
        self.wait_for(lambda: self.cursor_file.read_text().strip() == self.srv.get(V1 + "/events?after=now")
                      ["next_cursor"], "the stored cursor to reach the head")

        # a restore the bot can't know about: its stored cursor now belongs to another epoch -> 410 -> from now on
        self.stop_bot()
        stale = self.cursor_file.read_text().strip()
        epoch = epoch_of(stale)
        self.cursor_file.write_text(f"{int(epoch, 16) ^ 0xFFFFFFFF:08x}.{seq_of(stale)}")
        self.api("POST", "/projects/TKT/tickets", {"title": "lost in the restore", "actor": "ci"})
        self.start_bot()
        self.wait_for(lambda: epoch_of(self.cursor_file.read_text().strip()) == epoch, "the bot to resync")
        self.api("POST", "/projects/TKT/tickets", {"title": "after the resync", "actor": "ci"})
        self.wait_for(lambda: len(self.chat.posts) > len(expected), "the next chat line")
        self.assertEqual(self.chat.posts[len(expected):], ["ci created TKT-3: after the resync"])


if __name__ == "__main__":
    unittest.main()
