"""REST API: projects, tickets, status workflow, history, comments, static files."""
import json
import os
import subprocess
import sys
import unittest

from pathlib import Path

from harness import ROOT, Server, ServerTestCase, clean_env, legacy_schema, sqlite_only


class ProjectTests(ServerTestCase):
    def test_create_list_update_archive_delete(self):
        p = self.project("ab", "Alpha")
        self.assertEqual(p["key"], "AB")  # upper-cased
        self.assertEqual(p["total"], 0)
        self.assertEqual([x["key"] for x in self.srv.get("/api/projects")], ["AB"])

        self.srv.ok("PATCH", "/api/projects/AB", {"name": "Alpha 2", "archived": True})
        self.assertEqual(self.srv.get("/api/projects"), [])
        self.assertEqual(self.srv.get("/api/projects?archived=1")[0]["name"], "Alpha 2")
        self.assertEqual(self.srv.get("/api/projects/ab")["key"], "AB")  # case-insensitive lookup

        self.srv.ok("DELETE", "/api/projects/AB")
        self.assertEqual(self.srv.request("GET", "/api/projects/AB")[0], 404)

    def test_validation(self):
        self.project("AB")
        cases = [({"key": "AB", "name": "dup"}, 409), ({"key": "1X", "name": "x"}, 400),
                 ({"key": "A", "name": "x"}, 400), ({"key": "OK"}, 400)]
        for body, code in cases:
            with self.subTest(body=body):
                self.assertEqual(self.srv.request("POST", "/api/projects", body)[0], code)

    def test_delete_cascades_to_tickets(self):
        self.project()
        self.ticket(title="t")
        self.srv.ok("DELETE", "/api/projects/TP")
        self.assertEqual(self.srv.request("GET", "/api/tickets/TP-1")[0], 404)
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM tickets")[0][0], 0, "the tickets went with the project")
        # the key is retired, so it can't come back to show stale tickets (A.5, E17; TKT-172)
        status, out = self.srv.request("POST", "/api/projects", {"key": "TP", "name": "Again"})
        self.assertEqual((status, out), (409, {"error": "project key 'TP' belonged to a deleted project and can't be "
                                                         "reused"}))


class TicketTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.project()

    def test_create_defaults_and_numbering(self):
        a = self.ticket(title="first", actor="alice")
        b = self.ticket(title="second", type="bug", priority="high", labels="x, y ,")
        self.assertEqual((a["key"], b["key"]), ("TP-1", "TP-2"))
        self.assertEqual((a["status"], a["type"], a["priority"]), ("backlog", "task", "medium"))
        self.assertEqual(b["labels"], ["x", "y"])
        self.assertEqual(a["history"][0]["field"], "created")
        self.assertEqual(a["history"][0]["actor"], "alice")
        # numbers are never reused, even after deletion
        self.srv.ok("DELETE", "/api/tickets/TP-2")
        self.assertEqual(self.ticket()["key"], "TP-3")

    def test_status_workflow_and_aliases(self):
        self.ticket()
        for given, expected in [("in progress", "in_progress"), ("review", "in_review"), ("qa", "in_test"),
                                ("Done", "done"), ("shipped", "released"), ("todo", "backlog")]:
            with self.subTest(given=given):
                t = self.srv.ok("PATCH", "/api/tickets/TP-1", {"status": given, "actor": "bot"})
                self.assertEqual(t["status"], expected)
        hist = [(h["field"], h["old_value"], h["new_value"]) for h in t["history"]]
        self.assertIn(("status", "backlog", "in_progress"), hist)
        self.assertIn(("status", "in_test", "done"), hist)
        self.assertEqual(self.srv.request("PATCH", "/api/tickets/TP-1", {"status": "nope"})[0], 400)

    def test_board_has_all_columns_in_order(self):
        self.ticket(title="a")
        self.ticket(title="b", status="in_test")
        cols = self.srv.get("/api/projects/TP/board")["columns"]
        self.assertEqual([c["status"] for c in cols],
                         ["backlog", "in_progress", "in_review", "in_test", "done", "released"])
        self.assertEqual([t["title"] for t in cols[3]["tickets"]], ["b"])
        counts = self.srv.get("/api/projects/TP")["counts"]
        self.assertEqual((counts["backlog"], counts["in_test"]), (1, 1))

    def test_partial_update_keeps_other_fields(self):
        # TKT-6: a PATCH touching one field must not clobber concurrent edits to others.
        self.ticket(title="orig", description="d")
        self.srv.ok("PATCH", "/api/tickets/TP-1", {"status": "in_review", "assignee": "agent"})
        t = self.srv.ok("PATCH", "/api/tickets/TP-1", {"title": "renamed"})
        self.assertEqual((t["title"], t["status"], t["assignee"], t["description"]),
                         ("renamed", "in_review", "agent", "d"))

    def test_noop_patch_records_no_history(self):
        self.ticket(title="same")
        t = self.srv.ok("PATCH", "/api/tickets/TP-1", {"title": "same", "status": "backlog"})
        self.assertEqual(len(t["history"]), 1)

    def test_comments(self):
        self.ticket()
        self.srv.ok("POST", "/api/tickets/TP-1/comments", {"body": "hello", "author": "me"})
        t = self.srv.ok("PATCH", "/api/tickets/TP-1", {"status": "done", "comment": "finished", "actor": "x"})
        self.assertEqual([(c["author"], c["body"]) for c in t["comments"]], [("me", "hello"), ("x", "finished")])
        self.assertEqual(self.srv.request("POST", "/api/tickets/TP-1/comments", {"body": "  "})[0], 400)

    def test_parent_child(self):
        self.ticket(title="epic", type="epic")
        self.ticket(title="child", parent="TP-1")
        self.assertEqual(self.srv.get("/api/tickets/TP-1")["children"], ["TP-2"])
        self.assertEqual(self.srv.get("/api/tickets/TP-2")["parent"], "TP-1")
        self.project("OT")
        self.assertEqual(self.srv.request("POST", "/api/projects/OT/tickets",
                                          {"title": "x", "parent": "TP-1"})[0], 400)
        # deleting the parent detaches, not deletes, the child
        self.srv.ok("DELETE", "/api/tickets/TP-1")
        self.assertIsNone(self.srv.get("/api/tickets/TP-2")["parent"])

    def test_filters(self):
        self.ticket(title="login bug", type="bug", labels=["auth"], assignee="ann")
        self.ticket(title="docs", status="done")
        get = lambda q: [t["key"] for t in self.srv.get(f"/api/projects/TP/tickets?{q}")]  # noqa: E731
        self.assertEqual(get("status=done"), ["TP-2"])
        self.assertEqual(get("status=backlog,done"), ["TP-1", "TP-2"])
        self.assertEqual(get("type=bug"), ["TP-1"])
        self.assertEqual(get("label=auth"), ["TP-1"])
        self.assertEqual(get("assignee=ann"), ["TP-1"])
        self.assertEqual(get("q=login"), ["TP-1"])

    def test_activity_and_export(self):
        self.ticket(actor="a")
        self.srv.ok("PATCH", "/api/tickets/TP-1", {"status": "done", "actor": "b"})
        act = self.srv.get("/api/activity?project=TP")
        self.assertEqual([(e["field"], e["actor"]) for e in act], [("status", "b"), ("created", "a")])
        export = self.srv.get("/api/export")
        self.assertEqual(export["projects"][0]["tickets"][0]["key"], "TP-1")

    def test_activity_feed(self):
        """TKT-24: comments are in the feed; since/actor filters; parent shown as a key, not a row id."""
        import time
        self.ticket(title="epic", type="epic", actor="pm")
        self.ticket(title="child", actor="dev")
        first = self.srv.get("/api/activity?project=TP")[0]["at"]
        time.sleep(1.1)  # timestamps have 1s resolution; `since` is strictly after
        self.srv.ok("PATCH", "/api/tickets/TP-2", {"status": "in_progress", "parent": "TP-1", "comment": "on it",
                                                    "actor": "dev"})
        self.srv.ok("POST", "/api/tickets/TP-1/comments", {"body": "looks good", "author": "pm"})
        act = self.srv.get("/api/activity?project=TP")
        self.assertEqual([(e["ticket"], e["field"], e["actor"]) for e in act],
                         [("TP-1", "comment", "pm"), ("TP-2", "comment", "dev"), ("TP-2", "status", "dev"),
                          ("TP-2", "parent", "dev"), ("TP-2", "created", "dev"), ("TP-1", "created", "pm")])
        self.assertEqual(act[0]["new"], "looks good")
        self.assertEqual((act[3]["old"], act[3]["new"]), (None, "TP-1"))  # was a row id before
        self.assertEqual(act[2]["type"], "task")
        since = self.srv.get(f"/api/activity?project=TP&since={first}")
        self.assertEqual(len(since), 4)
        self.assertEqual({e["actor"] for e in self.srv.get("/api/activity?project=TP&actor=pm")}, {"pm"})
        self.assertEqual(len(self.srv.get("/api/activity?project=TP&limit=2")), 2)

    def test_errors(self):
        for method, path, body, code in [("GET", "/api/tickets/TP-99", None, 404),
                                         ("GET", "/api/tickets/garbage", None, 400),
                                         ("GET", "/api/nope", None, 404),
                                         ("POST", "/api/projects/TP/tickets", {"title": ""}, 400),
                                         ("POST", "/api/projects/TP/tickets", {"title": "x", "type": "?"}, 400),
                                         ("POST", "/api/projects/TP/tickets", [1], 400)]:
            with self.subTest(path=path, body=body):
                self.assertEqual(self.srv.request(method, path, body)[0], code)
        # malformed JSON
        r = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-X", "POST",
                            "-H", "Content-Type: application/json", "-d", "{bad", f"{self.srv.url}/api/projects"],
                           capture_output=True, text=True)
        self.assertEqual(r.stdout, "400")


class BlockedByTests(ServerTestCase):
    """TKT-12: first-class blocks / is-blocked-by links."""

    def setUp(self):
        super().setUp()
        self.project()
        for i in range(4):
            self.ticket(title=f"t{i + 1}")

    def test_links_and_blocked_flag(self):
        t = self.srv.ok("PATCH", "/api/tickets/TP-1", {"blocked_by": ["TP-2", "tp-3"], "actor": "a"})
        self.assertEqual((t["blocked_by"], t["blocked"]), (["TP-2", "TP-3"], True))
        self.assertEqual(self.srv.get("/api/tickets/TP-2")["blocks"], ["TP-1"])
        self.assertIn(("blocked_by", None, "TP-2, TP-3"),
                      [(h["field"], h["old_value"], h["new_value"]) for h in t["history"]])
        self.srv.ok("PATCH", "/api/tickets/TP-2", {"status": "done"})
        self.assertTrue(self.srv.get("/api/tickets/TP-1")["blocked"])  # TP-3 still open
        self.srv.ok("PATCH", "/api/tickets/TP-3", {"status": "released"})
        board = self.srv.get("/api/projects/TP/board")["columns"][0]["tickets"]
        self.assertFalse(next(x for x in board if x["key"] == "TP-1")["blocked"])
        t = self.srv.ok("PATCH", "/api/tickets/TP-1", {"blocked_by": ""})
        self.assertEqual(t["blocked_by"], [])

    def test_create_with_blockers_and_cross_project(self):
        self.project("OT")
        t = self.ticket("OT", title="x", blocked_by="TP-4")
        self.assertEqual((t["blocked_by"], t["blocked"]), (["TP-4"], True))
        self.assertEqual(self.srv.get("/api/tickets/TP-4")["blocks"], ["OT-1"])

    def test_rejects_self_cycles_and_unknown(self):
        self.srv.ok("PATCH", "/api/tickets/TP-2", {"blocked_by": ["TP-1"]})
        self.srv.ok("PATCH", "/api/tickets/TP-3", {"blocked_by": ["TP-2"]})
        for key, blockers, code in [("TP-1", ["TP-1"], 400), ("TP-1", ["TP-3"], 400), ("TP-1", ["TP-2"], 400),
                                    ("TP-1", ["TP-99"], 404), ("TP-1", 5, 400)]:
            with self.subTest(key=key, blockers=blockers):
                self.assertEqual(self.srv.request("PATCH", f"/api/tickets/{key}", {"blocked_by": blockers})[0], code)
        self.assertEqual(self.srv.get("/api/tickets/TP-1")["blocked_by"], [])

    def test_deleting_blocker_removes_link(self):
        self.srv.ok("PATCH", "/api/tickets/TP-1", {"blocked_by": ["TP-2"]})
        self.srv.ok("DELETE", "/api/tickets/TP-2")
        self.assertEqual(self.srv.get("/api/tickets/TP-1")["blocked_by"], [])

    def test_unchanged_blockers_record_no_history(self):
        self.srv.ok("PATCH", "/api/tickets/TP-1", {"blocked_by": ["TP-2"]})
        t = self.srv.ok("PATCH", "/api/tickets/TP-1", {"blocked_by": "TP-2"})
        self.assertEqual(sum(h["field"] == "blocked_by" for h in t["history"]), 1)

    @unittest.skipUnless((ROOT / "bin" / "migrate-blocked-labels").exists(), "owner-local script, not in the public tree")
    def test_migrate_blocked_labels(self):
        self.srv.ok("PATCH", "/api/tickets/TP-4", {"labels": ["D-04", "decision"]})
        self.srv.ok("PATCH", "/api/tickets/TP-1", {"labels": ["M3", "blocked:D-04"]})
        self.srv.ok("PATCH", "/api/tickets/TP-2", {"labels": ["blocked:TP-3", "blocked:nothing", "blocked"]})
        run = lambda *a: subprocess.run([sys.executable, str(ROOT / "bin" / "migrate-blocked-labels"), *a],  # noqa: E731
                                        env=clean_env(BATON_URL=self.srv.url), capture_output=True, text=True)
        self.assertIn("dry run", run().stdout)
        self.assertEqual(self.srv.get("/api/tickets/TP-1")["blocked_by"], [])
        run("--apply", "TP")
        t1, t2 = self.srv.get("/api/tickets/TP-1"), self.srv.get("/api/tickets/TP-2")
        self.assertEqual((t1["blocked_by"], t1["labels"]), (["TP-4"], ["M3"]))
        self.assertEqual((t2["blocked_by"], t2["labels"]), (["TP-3"], ["blocked:nothing", "blocked"]))
        self.assertEqual(t1["history"][-1]["actor"], "migration")


class StatusSinceTests(ServerTestCase):
    """TKT-25: when a ticket entered its current status."""

    def test_status_since(self):
        import time
        self.project()
        created = self.ticket(title="a")["created_at"]
        board = lambda: {t["key"]: t for c in self.srv.get("/api/projects/TP/board")["columns"] for t in c["tickets"]}
        self.assertEqual(board()["TP-1"]["status_since"], created)
        time.sleep(1.1)
        self.srv.ok("PATCH", "/api/tickets/TP-1", {"title": "renamed"})  # not a status change
        self.assertEqual(board()["TP-1"]["status_since"], created)
        moved = self.srv.ok("PATCH", "/api/tickets/TP-1", {"status": "in_review"})["updated_at"]
        self.assertEqual(board()["TP-1"]["status_since"], moved)
        self.assertEqual(self.srv.get("/api/tickets/TP-1")["status_since"], moved)
        self.assertEqual(self.srv.get("/api/projects/TP/tickets")[0]["status_since"], moved)
        self.assertEqual(self.srv.get("/api/meta")["stuck_days"], 3)


class LabelTests(ServerTestCase):
    """TKT-21: case-insensitive labels, multi-label filter, rename/merge/remove across a project."""

    def setUp(self):
        super().setUp()
        self.project()
        self.ticket(title="a", labels=["Later", "qa"])
        self.ticket(title="b", labels=["Later"])

    def test_new_labels_take_existing_spelling(self):
        t = self.ticket(title="c", labels=["later", "LATER", "New"])
        self.assertEqual(t["labels"], ["Later", "New"])  # existing spelling, per-ticket dupes collapse
        t = self.srv.ok("PATCH", "/api/tickets/TP-3", {"labels": "QA, new"})
        self.assertEqual(t["labels"], ["qa", "new"])  # TP-3 is the only user of New, so it may change its case

    def test_filter_and_list(self):
        keys = lambda qs: [t["key"] for t in self.srv.get(f"/api/projects/TP/tickets?{qs}")]
        self.assertEqual(keys("label=later"), ["TP-1", "TP-2"])  # case-insensitive
        self.assertEqual(keys("label=later&label=QA"), ["TP-1"])  # AND
        self.assertEqual(self.srv.get("/api/projects/TP/labels"), [{"label": "Later", "count": 2}, {"label": "qa", "count": 1}])

    def test_rename_merge_remove(self):
        # legacy data can hold case duplicates (saved before TKT-21); merging fixes them
        self.srv.ok("PATCH", "/api/tickets/TP-2", {"labels": ["x"]})
        # labels live in ticket_labels since 0002 (TKT-119): make TP-2's labels ["later", "x"]
        self.srv.sql("UPDATE ticket_labels SET ordinal=1 WHERE ticket_id=(SELECT id FROM tickets WHERE number=2)")
        self.srv.sql("INSERT INTO ticket_labels(ticket_id,project_id,label,label_key,ordinal) "
                     "SELECT id, project_id, 'later', 'later', 0 FROM tickets WHERE number=2")
        self.assertEqual([l["label"] for l in self.srv.get("/api/projects/TP/labels")], ["Later", "later", "qa", "x"])
        r = self.srv.ok("POST", "/api/projects/TP/labels/rename", {"from": "later", "to": "Later", "actor": "pm"})
        self.assertEqual(r["tickets"], ["TP-2"])
        self.assertEqual(self.srv.get("/api/tickets/TP-2")["labels"], ["Later", "x"])
        self.assertEqual(self.srv.get("/api/tickets/TP-2")["history"][-1]["actor"], "pm")
        self.srv.ok("POST", "/api/projects/TP/labels/rename", {"from": "x", "to": "qa"})  # merge into existing
        self.assertEqual(self.srv.get("/api/projects/TP/labels"), [{"label": "Later", "count": 2}, {"label": "qa", "count": 2}])
        self.srv.ok("POST", "/api/projects/TP/labels/rename", {"from": "Later", "to": ""})  # remove everywhere
        self.assertEqual(self.srv.get("/api/projects/TP/labels"), [{"label": "qa", "count": 2}])
        self.assertEqual(self.srv.request("POST", "/api/projects/TP/labels/rename", {"from": "nope", "to": "x"})[0], 404)
        self.assertEqual(self.srv.request("POST", "/api/projects/TP/labels/rename", {"to": "x"})[0], 400)


class ReleaseTests(ServerTestCase):
    """TKT-18: Done -> Released as one named release."""

    def test_backdated_release(self):
        """TKT-34: a backfilled release keeps the date its tickets shipped and sorts by it."""
        self.srv.ok("PATCH", "/api/tickets/TP-1", {"status": "released", "release": "old", "release_at": "2026-10-01T10:00:00Z"})
        self.srv.ok("PATCH", "/api/tickets/TP-2", {"status": "released", "release": "older", "release_at": "2026-09-01T10:00:00Z"})
        self.srv.ok("POST", "/api/projects/TP/release", {"name": "new"})
        rel = self.srv.get("/api/projects/TP/board")["releases"]
        self.assertEqual([(r["name"], r["created_at"][:10]) for r in rel],
                         [("new", rel[0]["created_at"][:10]), ("old", "2026-10-01"), ("older", "2026-09-01")])
        for bad in ("2026-10-01", "2999-01-01T00:00:00Z", "yesterday"):
            status, out = self.srv.request("PATCH", "/api/tickets/TP-4", {"release": "x" + bad, "release_at": bad})
            self.assertEqual(status, 400, bad)
            self.assertIn("release_at", out["error"])

    def setUp(self):
        super().setUp()
        self.project()
        for i in range(4):
            self.ticket(title=f"t{i + 1}", status="done" if i < 3 else "in_test")

    def test_release_all_done_with_default_name(self):
        r = self.srv.ok("POST", "/api/projects/TP/release", {"actor": "pm", "comment": "shipped"})
        self.assertRegex(r["release"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(r["tickets"], ["TP-1", "TP-2", "TP-3"])
        t = self.srv.get("/api/tickets/TP-2")
        self.assertEqual((t["status"], t["release"]), ("released", r["release"]))
        self.assertEqual(t["comments"][-1]["body"], "shipped")
        self.assertEqual({(h["field"], h["new_value"], h["actor"]) for h in t["history"][-2:]},
                         {("status", "released", "pm"), ("release", r["release"], "pm")})
        self.assertEqual(self.srv.get("/api/tickets/TP-4")["status"], "in_test")  # not in Done: untouched
        board = self.srv.get("/api/projects/TP/board")
        self.assertEqual([(x["name"], x["count"]) for x in board["releases"]], [(r["release"], 3)])
        # second release the same day gets a distinct default name
        self.srv.ok("PATCH", "/api/tickets/TP-4", {"status": "done"})
        r2 = self.srv.ok("POST", "/api/projects/TP/release", {})
        self.assertEqual(r2["release"], r["release"] + ".2")
        self.assertEqual([x["name"] for x in self.srv.get("/api/projects/TP/board")["releases"]],
                         [r2["release"], r["release"]])  # newest first

    def test_named_subset_and_errors(self):
        r = self.srv.ok("POST", "/api/projects/TP/release", {"name": "v0.2", "keys": ["tp-1", "TP-3"]})
        self.assertEqual((r["release"], r["tickets"]), ("v0.2", ["TP-1", "TP-3"]))
        self.assertEqual(self.srv.get("/api/tickets/TP-2")["status"], "done")
        status, err = self.srv.request("POST", "/api/projects/TP/release", {"keys": ["TP-4"]})
        self.assertEqual(status, 400)
        self.assertIn("not in Done", err["error"])
        self.srv.ok("POST", "/api/projects/TP/release", {"name": "v0.2"})  # appends to an existing release
        self.assertEqual(self.srv.get("/api/projects/TP/board")["releases"][0]["count"], 3)
        status, err = self.srv.request("POST", "/api/projects/TP/release", {})
        self.assertEqual(status, 400)
        self.assertIn("nothing in Done", err["error"])
        self.assertEqual(self.srv.request("POST", "/api/projects/NOPE/release", {})[0], 404)

    def test_release_field_editable(self):
        t = self.srv.ok("PATCH", "/api/tickets/TP-4", {"status": "released", "release": "v0.1", "actor": "a"})
        self.assertEqual(t["release"], "v0.1")
        self.assertIn(("release", "v0.1"), [(h["field"], h["new_value"]) for h in t["history"]])
        self.assertEqual(self.srv.get("/api/projects/TP/board")["releases"][0]["name"], "v0.1")
        self.assertIsNone(self.srv.ok("PATCH", "/api/tickets/TP-4", {"release": ""})["release"])


@sqlite_only("builds a pre-Alembic SQLite file")
class ReleaseMigrationTests(unittest.TestCase):
    def test_existing_db_gains_release_column(self):
        """A DB created before TKT-18 (no release_name column) is migrated on startup, data intact."""
        import sqlite3
        srv = Server()
        self.addCleanup(srv.cleanup)
        old_schema = legacy_schema()
        old_schema = old_schema.replace("  release_name TEXT NOT NULL DEFAULT '',\n", "")
        old_schema = old_schema.split("CREATE TABLE IF NOT EXISTS releases")[0] + \
            "CREATE TABLE IF NOT EXISTS history" + old_schema.split("CREATE TABLE IF NOT EXISTS history", 1)[1]
        self.assertNotIn("release", old_schema)
        with sqlite3.connect(srv.db) as c:
            c.executescript(old_schema)
            ts = "2026-11-01T10:00:00Z"  # a real timestamp: 0002's pre-flight refuses other shapes (TKT-119)
            c.execute("INSERT INTO projects(key,name,created_at,updated_at) VALUES('OLD','Old',?,?)", (ts, ts))
            c.execute("INSERT INTO tickets(project_id,number,title,status,created_at,updated_at) "
                      "VALUES(1,1,'x','done',?,?)", (ts, ts))
            c.execute("UPDATE projects SET next_number=2")
        c.close()
        srv.start()
        self.assertIsNone(srv.get("/api/tickets/OLD-1")["release"])
        self.assertEqual(srv.ok("POST", "/api/projects/OLD/release", {"name": "v1"})["tickets"], ["OLD-1"])
        self.assertEqual(srv.get("/api/tickets/OLD-1")["release"], "v1")


SIMPLE = [{"label": "To Do", "kind": "waiting", "color": "#111111"}, {"label": "Doing", "kind": "active", "color": "#222222"},
          {"label": "Closed", "kind": "finished", "color": "#333333"}]
SHIPPING = [{"label": "Idea", "kind": "waiting"}, {"label": "Packed", "kind": "ready"}, {"label": "Shipped", "kind": "released"}]


class WorkflowTests(ServerTestCase):
    def wf(self, name="Simple", statuses=SIMPLE, **kw):
        return self.srv.ok("POST", "/api/workflows", {"name": name, "statuses": statuses, **kw})

    def err(self, want, method, path, body=None):
        status, out = self.srv.request(method, path, body)
        self.assertEqual(status, want, out)
        return out["error"]

    def test_default_workflow_is_built_in_and_used_by_default(self):
        self.project()
        p = self.srv.get("/api/projects/TP")
        self.assertEqual(p["workflow"], "Default")
        self.assertEqual([s["id"] for s in p["statuses"]], ["backlog", "in_progress", "in_review", "in_test", "done", "released"])
        wid = self.srv.get("/api/workflows")[0]["id"]
        self.err(403, "PATCH", f"/api/workflows/{wid}", {"name": "Mine"})
        self.err(403, "DELETE", f"/api/workflows/{wid}")

    def test_custom_workflow_drives_the_board_and_tickets(self):
        w = self.wf()
        self.assertEqual([s["id"] for s in w["statuses"]], ["to_do", "doing", "closed"])
        self.srv.ok("POST", "/api/projects", {"key": "TP", "name": "T", "workflow": w["id"]})
        t = self.ticket()
        self.assertEqual((t["status"], t["status_label"], t["status_kind"]), ("to_do", "To Do", "waiting"))
        board = self.srv.get("/api/projects/TP/board")
        self.assertEqual([(c["status"], c["kind"], c["color"]) for c in board["columns"]],
                         [("to_do", "waiting", "#111111"), ("doing", "active", "#222222"), ("closed", "finished", "#333333")])
        self.assertEqual(self.srv.ok("PATCH", f"/api/tickets/{t['key']}", {"status": "Doing"})["status"], "doing")
        self.assertIn("to_do, doing, closed", self.err(400, "PATCH", f"/api/tickets/{t['key']}", {"status": "in_review"}))
        self.assertEqual(self.srv.get("/api/projects/TP/tickets?status=doing")[0]["key"], t["key"])

    def test_free_movement_between_any_statuses(self):
        self.srv.ok("POST", "/api/projects", {"key": "TP", "name": "T", "workflow": self.wf()["id"]})
        t = self.ticket(status="closed")
        self.assertEqual(self.srv.ok("PATCH", f"/api/tickets/{t['key']}", {"status": "to_do"})["status"], "to_do")

    def test_bad_workflows_are_refused(self):
        for bad in ([], SIMPLE[:1], [SIMPLE[0], SIMPLE[1]],  # too few, no finished status
                    [SIMPLE[2], SIMPLE[0]],  # starts finished
                    [SIMPLE[0], SIMPLE[0], SIMPLE[2]],  # duplicate label
                    [SIMPLE[0], {"label": "Packed", "kind": "ready"}],  # ready without released
                    [SIMPLE[0], {"label": "Out", "kind": "released"}, {"label": "Packed", "kind": "ready"}],  # wrong order
                    [SIMPLE[0], {"label": "Bad", "kind": "finished", "color": "red;x"}]):
            self.err(400, "POST", "/api/workflows", {"name": "X", "statuses": bad})
        self.wf()
        self.err(409, "POST", "/api/workflows", {"name": "simple", "statuses": SIMPLE})

    def test_visibility_per_project(self):
        self.project("LL", "Shop"); self.project("DEMO", "Demo")
        w = self.wf("A", visibility="selected", projects=["DEMO"])
        names = lambda k: [x["name"] for x in self.srv.get(f"/api/workflows?project={k}")]
        self.assertEqual(names("DEMO"), ["Default", "A"])
        self.assertEqual(names("LL"), ["Default"])
        self.assertIn("not available", self.err(403, "POST", "/api/projects/LL/workflow", {"workflow": w["id"]}))
        self.assertEqual(self.srv.ok("POST", "/api/projects/DEMO/workflow", {"workflow": "a"})["workflow"], "A")
        self.assertEqual(self.srv.get("/api/projects/LL")["workflow"], "Default")
        # the admin changes their mind: LL may see it, then may not again
        self.srv.ok("PATCH", f"/api/workflows/{w['id']}", {"projects": ["DEMO", "LL"]})
        self.assertEqual(names("LL"), ["Default", "A"])
        self.srv.ok("PATCH", f"/api/workflows/{w['id']}", {"projects": ["DEMO"]})
        self.assertEqual(names("LL"), ["Default"])
        self.assertIn("DEMO", self.err(409, "PATCH", f"/api/workflows/{w['id']}", {"projects": ["LL"]}))
        self.srv.ok("PATCH", f"/api/workflows/{w['id']}", {"visibility": "all"})
        self.assertEqual(names("LL"), ["Default", "A"])

    def test_creating_a_project_on_a_restricted_workflow_grants_access(self):
        w = self.wf("A", visibility="selected", projects=[])
        self.assertEqual(self.srv.ok("POST", "/api/projects", {"key": "NEW", "name": "N", "workflow": w["id"]})["workflow"], "A")
        self.assertEqual(self.srv.get("/api/workflows")[1]["projects"], ["NEW"])

    def test_switching_needs_a_map_for_stranded_tickets_and_records_it(self):
        self.project()
        w = self.wf()
        a, b = self.ticket(status="in_review"), self.ticket(status="done")
        msg = self.err(409, "POST", "/api/projects/TP/workflow", {"workflow": w["id"], "mapping": {"in_review": "doing"}})
        self.assertIn("Done (1)", msg)
        self.assertEqual(self.srv.get("/api/projects/TP")["workflow"], "Default")  # nothing changed
        self.assertEqual(self.srv.get(f"/api/tickets/{a['key']}")["status"], "in_review")
        self.err(400, "POST", "/api/projects/TP/workflow", {"workflow": w["id"], "mapping": {"in_review": "nope", "done": "closed"}})
        self.srv.ok("POST", "/api/projects/TP/workflow", {"workflow": w["id"], "actor": "web", "mapping": {"in_review": "doing", "done": "Closed"}})
        after = self.srv.get(f"/api/tickets/{b['key']}")
        self.assertEqual(after["status"], "closed")
        self.assertEqual([(h["old_value"], h["new_value"], h["actor"]) for h in after["history"] if h["field"] == "status"],
                         [("done", "closed", "web")])
        self.assertEqual(self.srv.get("/api/projects/TP")["counts"], {"to_do": 0, "doing": 1, "closed": 1})

    def test_editing_keeps_tickets_on_rename_and_maps_on_remove(self):
        w = self.wf()
        self.srv.ok("POST", "/api/projects", {"key": "TP", "name": "T", "workflow": w["id"]})
        t = self.ticket(status="doing")
        sts = w["statuses"]
        renamed = [sts[0], {**sts[1], "label": "Building"}, sts[2]]
        self.assertEqual(self.srv.ok("PATCH", f"/api/workflows/{w['id']}", {"statuses": renamed})["statuses"][1]["id"], "doing")
        self.assertEqual(self.srv.get(f"/api/tickets/{t['key']}")["status_label"], "Building")
        without = [sts[0], {"label": "Brand new", "kind": "active"}, sts[2]]
        self.assertIn("Building (1)", self.err(409, "PATCH", f"/api/workflows/{w['id']}", {"statuses": without}))
        self.assertEqual(len(self.srv.get("/api/workflows")[1]["statuses"]), 3)
        self.srv.ok("PATCH", f"/api/workflows/{w['id']}", {"statuses": without, "mapping": {"doing": "Brand new"}})
        self.assertEqual(self.srv.get(f"/api/tickets/{t['key']}")["status"], "brand_new")

    def test_delete_only_when_unused(self):
        w = self.wf()
        self.srv.ok("POST", "/api/projects", {"key": "TP", "name": "T", "workflow": w["id"]})
        self.err(409, "DELETE", f"/api/workflows/{w['id']}")
        self.srv.ok("POST", "/api/projects/TP/workflow", {"workflow": "Default"})
        self.srv.ok("DELETE", f"/api/workflows/{w['id']}")
        self.assertEqual(len(self.srv.get("/api/workflows")), 1)

    def test_release_step_is_optional(self):
        self.srv.ok("POST", "/api/projects", {"key": "NO", "name": "N", "workflow": self.wf()["id"]})
        self.assertIn("no release step", self.err(400, "POST", "/api/projects/NO/release", {"name": "v1"}))
        self.srv.ok("POST", "/api/projects", {"key": "YES", "name": "Y", "workflow": self.wf("Ship", SHIPPING)["id"]})
        t = self.ticket("YES", status="packed")
        self.assertEqual(self.srv.ok("POST", "/api/projects/YES/release", {"name": "v1"})["tickets"], [t["key"]])
        after = self.srv.get(f"/api/tickets/{t['key']}")
        self.assertEqual((after["status"], after["release"]), ("shipped", "v1"))
        self.assertEqual(self.srv.get("/api/projects/YES/board")["releases"][0]["count"], 1)

    def test_blocker_finished_is_judged_by_its_own_workflow(self):
        self.project()
        self.srv.ok("POST", "/api/projects", {"key": "XP", "name": "X", "workflow": self.wf()["id"]})
        blocker = self.ticket("XP", status="doing")
        blocked = self.ticket("TP", blocked_by=[blocker["key"]])
        self.assertTrue(self.srv.get(f"/api/tickets/{blocked['key']}")["blocked"])
        self.srv.ok("PATCH", f"/api/tickets/{blocker['key']}", {"status": "closed"})
        self.assertFalse(self.srv.get(f"/api/tickets/{blocked['key']}")["blocked"])

    def test_export_includes_workflows(self):
        self.wf()
        self.assertEqual([w["name"] for w in self.srv.get("/api/export")["workflows"]], ["Default", "Simple"])

    def test_meta_knows_labels_of_every_workflow(self):
        self.wf()
        self.assertEqual(self.srv.get("/api/meta")["status_labels"]["doing"], "Doing")


@sqlite_only("builds a pre-Alembic SQLite file")
class WorkflowMigrationTests(unittest.TestCase):
    def test_existing_db_moves_to_default_with_data_intact(self):
        """A DB from before TKT-35 has no workflow tables or column: its projects end up on Default, tickets untouched."""
        import sqlite3
        srv = Server()
        self.addCleanup(srv.cleanup)
        schema = legacy_schema()
        old = schema.replace(",\n  workflow_id INTEGER\n", "\n")
        old = old.split("CREATE TABLE IF NOT EXISTS workflows")[0] + "CREATE TABLE IF NOT EXISTS tickets" + old.split("CREATE TABLE IF NOT EXISTS tickets", 1)[1]
        self.assertNotIn("workflow", old)
        with sqlite3.connect(srv.db) as c:
            c.executescript(old)
            c.execute("INSERT INTO projects(key,name,created_at,updated_at,next_number) VALUES('OLD','Old','2026-11-01T10:00:00Z','2026-11-01T10:00:00Z',2)")
            c.execute("INSERT INTO tickets(project_id,number,title,status,created_at,updated_at) VALUES(1,1,'x','in_test','2026-11-01T10:00:00Z','2026-11-01T10:00:00Z')")
        c.close()
        srv.start()
        self.assertEqual(srv.get("/api/projects/OLD")["workflow"], "Default")
        self.assertEqual(srv.get("/api/tickets/OLD-1")["status_label"], "In Test")
        self.assertEqual(srv.get("/api/workflows")[0]["used_by"], ["OLD"])


class StaticTests(ServerTestCase):
    def test_ui_and_icons(self):
        for path, ctype in [("/", "text/html"), ("/static/logo.svg", "image/svg+xml"),
                            ("/favicon.ico", "image/svg+xml"), ("/apple-touch-icon.png", "image/png"),
                            ("/manifest.webmanifest", "application/manifest+json"),
                            ("/static/icon-192.png", "image/png"), ("/static/icon-512.png", "image/png")]:
            with self.subTest(path=path):
                status, body = self.srv.request("GET", path)
                self.assertEqual(status, 200)
                self.assertTrue(body)

    def test_web_app_manifest(self):
        _, body = self.srv.request("GET", "/manifest.webmanifest")
        m = json.loads(body)
        self.assertEqual((m["name"], m["display"], m["start_url"]), ("Lesto", "standalone", "/"))
        for icon in m["icons"]:
            status, _ = self.srv.request("GET", icon["src"])
            self.assertEqual(status, 200, icon["src"])

    @unittest.skipUnless((ROOT / "static/faces/greg.jpg").is_file(), "built without portrait photos (TKT-59)")
    def test_face_photos(self):
        """Portraits in static/faces are listed by name (bust versions excluded) and served as JPEG."""
        photos = self.srv.get("/api/meta")["photos"]
        self.assertIn("greg", photos)
        self.assertFalse([p for p in photos if p.endswith("-bust")])
        status, body = self.srv.request("GET", "/static/faces/greg.jpg")
        self.assertEqual(status, 200)
        self.assertEqual(body[:3], b"\xff\xd8\xff")

    def test_app_version_stamp(self):
        """The page reloads itself when this stamp changes; it must be stable and follow the static files."""
        v1 = self.srv.get("/api/meta")["build"]  # "version" is the release version since TKT-67
        self.assertEqual(self.srv.get("/api/health")["build"], v1)
        self.assertEqual(self.srv.get("/api/meta")["build"], v1)

    def test_app_version_follows_app_js_and_app_css(self):
        """TKT-129, TKT-133: the page's code is in static/js/*.js and app.css; editing either must change the stamp, so open
        tabs and the installed web app reload."""
        import shutil
        import tempfile
        from harness import load_server_module
        tmp = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = load_server_module(str(tmp))
        mod.STATIC = tmp / "static"
        mod.STATIC.mkdir()
        (mod.STATIC / "js").mkdir()
        for name in ("index.html", "js/main.js", "app.css"):
            (mod.STATIC / name).write_text("x")
        seen = {mod.app_version()}
        for name in ("js/main.js", "app.css"):
            with self.subTest(name):
                (mod.STATIC / name).write_text("changed " + name)
                seen.add(mod.app_version())
                self.assertEqual(len(seen), 1 + ("js/main.js", "app.css").index(name) + 1)

    def test_mobile_layout_hooks(self):
        """TKT-16: on phones the project list must stay reachable and inputs must not trigger iOS zoom."""
        html = ""
        scripts = sorted("/" + str(f.relative_to(ROOT)) for f in (ROOT / "static").rglob("*.js"))  # TKT-133: modules
        for path in ("/", "/static/app.css", *scripts):  # the page and its CSS and JS (TKT-129)
            status, body = self.srv.request("GET", path)
            self.assertEqual(status, 200, path)
            html += body.decode() if isinstance(body, bytes) else body
        self.assertIn('name="viewport" content="width=device-width', html)
        self.assertNotRegex(html, r"aside\s*\{\s*display:\s*none")  # the old phone layout hid projects
        for hook in ('id="menuBtn"', 'id="scrim"', "@media (max-width: 900px)", "@media (max-width: 700px)",
                     "input, select, textarea { font-size: 16px; }", 'class="tabs"', "scroll-snap-type",
                     ".update-note[hidden] { display: none; }",  # its display:flex must not beat [hidden]
                     "addEventListener('touchstart'", "addEventListener('touchmove'", "{ passive: false }"):  # TKT-17
            self.assertIn(hook, html)

    def test_no_path_traversal(self):
        r = subprocess.run(["curl", "-s", "--path-as-is", "-o", "/dev/null", "-w", "%{http_code}",
                            f"{self.srv.url}/static/../server.py"], capture_output=True, text=True)
        self.assertEqual(r.stdout, "404")

    def test_fonts_are_self_hosted(self):
        """TKT-58: no third-party origin (Google Fonts); every @font-face file is served here as woff2, with its OFL."""
        import re
        import urllib.request
        names = ["index.html", "app.css", "boot.js", *(f"js/{p.name}" for p in sorted((ROOT / "static" / "js").glob("*.js")))]
        html = "".join((ROOT / "static" / name).read_text() for name in names)  # TKT-129, TKT-131
        self.assertNotIn("fonts.googleapis.com", html)
        self.assertNotIn("fonts.gstatic.com", html)
        # The only absolute URLs left are XML namespace names and the project's own GitHub page (TKT-72: Help's
        # docs and Feedback links, opened by a click), none of which the page fetches.
        urls = {u for u in re.findall(r"https?://[^\s'\"<>)]+", html) if not (u + "/").startswith("https://github.com/LosBandolero/lesto-agentic-board/")}
        self.assertEqual(urls - {"http://www.w3.org/2000/svg"}, set())
        urls = re.findall(r"url\((/static/fonts/[^)]+\.woff2)\)", html)
        self.assertEqual(len(urls), 8)
        for url in urls:
            with self.subTest(url=url), urllib.request.urlopen(self.srv.url + url) as r:
                self.assertEqual(r.headers["Content-Type"], "font/woff2")
                self.assertEqual(r.read(4), b"wOF2")
        for family in ("InstrumentSerif", "InterTight", "JetBrainsMono"):
            with self.subTest(family=family), urllib.request.urlopen(f"{self.srv.url}/static/fonts/{family}-OFL.txt") as r:
                self.assertIn(b"SIL Open Font License", r.read())


if __name__ == "__main__":
    unittest.main()


class OptionalPortraitTests(unittest.TestCase):
    """TKT-59: portrait photos are optional. A build without them (empty folder, LESTO_FACES_DIR=off) lists none and
    serves none, and LESTO_FACES_DIR can point at a folder outside the repo (relative to the DB's folder)."""

    def test_empty_or_off_means_no_photos(self):
        for faces in ("nofaces", "missing", "off", ""):  # "missing": a folder that isn't there, like static/faces in a public checkout (TKT-290)
            with self.subTest(faces=faces):
                srv = Server(extra_env={"LESTO_FACES_DIR": faces})
                self.addCleanup(srv.cleanup)
                (srv.dir / "nofaces").mkdir()  # an empty folder next to the throwaway DB
                srv.start()
                self.assertEqual(srv.get("/api/meta")["photos"], [])
                status, _ = srv.request("GET", "/static/faces/greg.jpg")
                self.assertEqual(status, 404)
                self.assertEqual(srv.request("GET", "/")[0], 200)

    def test_own_folder_from_config_env(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        own = srv.dir / "portraits"
        own.mkdir()
        jpg = b"\xff\xd8\xff\xe0test"
        for name in ("ann-lee.jpg", "ann-lee-bust.jpg", "solo.jpg", "Upper.jpg", "Upper-bust.jpg", "notes.txt"):
            (own / name).write_bytes(jpg)
        (srv.dir / "config.env").write_text("LESTO_FACES_DIR=portraits\n")
        srv.start()
        self.assertEqual(srv.get("/api/meta")["photos"], ["ann-lee"])  # a face without its bust is skipped
        status, body = srv.request("GET", "/static/faces/ann-lee-bust.jpg")
        self.assertEqual((status, body), (200, jpg))
        for path in ("/static/faces/greg.jpg", "/static/faces/notes.txt", "/static/faces/../baton.db",
                     "/static/faces/%2e%2e/baton.db"):
            with self.subTest(path=path):
                self.assertEqual(srv.request("GET", path)[0], 404)


class AgentNameTests(ServerTestCase):
    """TKT-26: the board carries agents' own names from <project path>/.claude/agents/*.md."""

    def test_names_from_agent_files(self):
        import tempfile
        root = Path(tempfile.mkdtemp())
        agents = root / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "qa.md").write_text("---\nname: qa-manual-engineer\ndescription: Manual QA\nlook: Feminine\n---\nYour name is **Maya** (Manual QA).\n")
        (agents / "dev.md").write_text("---\nname: senior-developer-a\ndescription: Jennifer — Senior Developer A.\n---\nBody.\n")
        (agents / "anon.md").write_text("---\nname: business-owner\ndescription: The owner.\n---\nNo name here.\n")
        self.srv.ok("POST", "/api/projects", {"key": "TP", "name": "T", "path": str(root)})
        people = self.srv.get("/api/projects/TP/board")["project"]["people"]
        self.assertEqual(people, {"qa-manual-engineer": {"name": "Maya", "alias": "Manual QA", "look": "feminine"},
                                  "senior-developer-a": {"name": "Jennifer"}})
        self.assertEqual(self.srv.get("/api/projects")[0]["people"], people)  # the feed needs every project's agents
        (agents / "anon.md").write_text("---\nname: business-owner\n---\nYour name is **Greg**.\n")
        os.utime(agents / "anon.md", ns=(1, 10 ** 18))  # mtime changes: the cache must refresh
        self.assertEqual(self.srv.get("/api/projects/TP/board")["project"]["people"]["business-owner"], {"name": "Greg"})

    def test_no_path_no_names(self):
        self.project()
        self.assertEqual(self.srv.get("/api/projects/TP/board")["project"]["people"], {})

    def test_no_path_never_shows_the_servers_own_crew(self):
        """TKT-177: Path("") is the server's working directory; a project with no path showed its agents."""
        agents = self.srv.dir / ".claude" / "agents"  # the server runs with cwd = its temp dir
        agents.mkdir(parents=True)
        (agents / "dev.md").write_text("---\nname: backend-developer\n---\nYour name is **Leo** (Dev BE).\n")
        self.project()
        self.assertEqual(self.srv.get("/api/projects/TP/board")["project"]["people"], {})
        for path in ("   ", ".", "relative/dir"):
            with self.subTest(path=path):
                self.srv.ok("PATCH", "/api/projects/TP", {"path": path})
                self.assertEqual(self.srv.get("/api/projects/TP/board")["project"]["people"], {})
        self.srv.ok("PATCH", "/api/projects/TP", {"path": str(self.srv.dir)})  # the same folder, named: shown
        self.assertEqual(self.srv.get("/api/projects/TP/board")["project"]["people"],
                         {"backend-developer": {"name": "Leo", "alias": "Dev BE"}})


class CommentCountTests(ServerTestCase):
    """TKT-29: cards carry how many comments a ticket has and when the last one came."""

    def test_count_on_list_and_board(self):
        self.project()
        self.ticket(title="a"); self.ticket(title="b")
        for body in ("one", "two"):
            self.srv.ok("POST", "/api/tickets/TP-1/comments", {"body": body, "author": "qa"})
        t1, t2 = self.srv.get("/api/projects/TP/tickets")
        self.assertEqual((t1["comment_count"], t2["comment_count"]), (2, 0))
        self.assertTrue(t1["last_comment_at"]); self.assertIsNone(t2["last_comment_at"])
        board = self.srv.get("/api/projects/TP/board")
        self.assertEqual(board["columns"][0]["tickets"][0]["comment_count"], 2)
