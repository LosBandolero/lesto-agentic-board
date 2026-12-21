"""PeopleRepo (TKT-231, revision 0005): people, aliases, project owners, the per-person cursor and the delivery
log. Runs on the run's dialect (SQLite, or PostgreSQL with LESTO_TEST_DATABASE_URL)."""
import sys

from harness import ROOT

sys.path.insert(0, str(ROOT))
from lesto.storage.repos import people as people_store  # noqa: E402
from test_pg_storage import CTX, TS, StoreCase  # noqa: E402


class People(StoreCase):
    def write(self):
        return self.store.write(CTX)

    def add(self, name="Greg", chat="100", aliases=(), projects=()):
        with self.write() as tx:
            return tx.people.create(name, chat, list(aliases), list(projects), TS)

    def get(self, name):
        with self.store.read() as tx:
            return tx.people.get(name)

    def test_people_roundtrip_case_insensitive_name(self):
        self.project("BEE")
        self.project("LL")
        pid = self.add("Greg", "100", ["greg-cli", "Gregory", "GREG-CLI"], ["ll", "BEE"])
        want = {"id": pid, "name": "Greg", "chat_id": "100", "enabled": True, "aliases": ["greg-cli", "Gregory"],
                "projects": ["BEE", "LL"], "cursor_seq": 0, "created_at": TS}
        for spelling in ("Greg", "greg", "GREG"):
            self.assertEqual(self.get(spelling), want, spelling)
        self.assertIsNone(self.get("Gregory"), "an alias is not a name")
        self.assertIsNone(self.get("nobody"))
        with self.assertRaises(people_store.NameTaken):
            self.add("GREG", "200")
        self.add("Amy", "200")
        with self.store.read() as tx:
            self.assertEqual([p["name"] for p in tx.people.list()], ["Amy", "Greg"])
            self.assertEqual(tx.people.list()[1], want)

    def test_unknown_project_is_refused_and_nothing_is_written(self):
        self.project("BEE")
        with self.assertRaises(people_store.UnknownProject) as cm:
            self.add("Greg", "100", [], ["BEE", "NOPE"])
        self.assertEqual(cm.exception.key, "NOPE")
        self.assertIsNone(self.get("Greg"))

    def test_update_and_delete(self):
        self.project("BEE")
        self.project("LL")
        self.add("Greg", "100", ["g"], ["BEE"])
        with self.write() as tx:
            tx.people.set_cursor(tx.people.get("Greg")["id"], 7)
            out = tx.people.update("greg", chat_id="101", aliases=["x", "X", "y"], projects=["LL"])
        self.assertEqual((out["chat_id"], out["aliases"], out["projects"], out["cursor_seq"], out["enabled"]),
                         ("101", ["x", "y"], ["LL"], 7, True))
        with self.write() as tx:
            self.assertEqual(tx.people.update("Greg", enabled=False)["cursor_seq"], 7)
            for _ in range(9 - tx.events.head()):
                tx.events.append("project.updated", "project", "BEE", {}, "r", TS, project="BEE")
            self.assertEqual(tx.events.head(), 9)
            self.assertEqual(tx.people.update("Greg", chat_id="102")["chat_id"], "102", "untouched fields stay")
            self.assertEqual(self_aliases(tx), ["x", "y"])
            back = tx.people.update("Greg", enabled=True)
        self.assertEqual((back["enabled"], back["cursor_seq"]), (True, 9),
                         "switched back on: starts again from the head, no backlog from the muted time")
        with self.write() as tx:
            self.assertEqual(tx.people.update("Greg", enabled=True)["enabled"], True)
            self.assertIsNone(tx.people.update("nobody", chat_id="1"))
            self.assertTrue(tx.people.delete("GREG"))
            self.assertFalse(tx.people.delete("Greg"))
        self.assertIsNone(self.get("Greg"))

    def test_rename(self):
        self.add("Greg", "100", ["g"])
        self.add("Amy", "200")
        with self.write() as tx:
            with self.assertRaises(people_store.NameTaken):
                tx.people.update("Greg", new_name="AMY")
            self.assertEqual(tx.people.update("greg", new_name="GREG")["name"], "GREG", "its own name, re-spelled")
            out = tx.people.update("Greg", new_name="Gregory", chat_id="101")
        self.assertEqual((out["name"], out["chat_id"], out["aliases"]), ("Gregory", "101", ["g"]))
        self.assertIsNone(self.get("Greg"))
        self.assertEqual(self.get("gregory")["id"], out["id"])

    def test_set_project_owners_replaces(self):
        self.project("BEE")
        self.project("LL")
        self.add("Greg", "100", [], ["LL"])
        self.add("Amy", "200")
        self.add("Maya", "300", [], ["BEE"])
        with self.write() as tx:
            tx.people.set_project_owners("bee", ["amy", "Greg"])
            self.assertEqual([p["name"] for p in tx.people.owners_of("BEE")], ["Amy", "Greg"])
        self.assertEqual(self.get("Greg")["projects"], ["BEE", "LL"], "other projects are untouched")
        self.assertEqual(self.get("Maya")["projects"], [])
        with self.write() as tx:
            with self.assertRaises(people_store.UnknownPerson) as cm:
                tx.people.set_project_owners("BEE", ["Amy", "Nobody"])
            self.assertEqual(cm.exception.name, "Nobody")
        with self.write() as tx:
            with self.assertRaises(people_store.UnknownProject):
                tx.people.set_project_owners("NOPE", ["Amy"])
            tx.people.set_project_owners("BEE", [])
            self.assertEqual(tx.people.owners_of("BEE"), [])
            self.assertEqual(tx.people.owners_of("NOPE"), [])

    def test_deleting_a_project_removes_its_owner_rows(self):
        pid = self.project("BEE")
        self.add("Greg", "100", [], ["BEE"])
        with self.write() as tx:
            tx.projects.delete(pid, TS)
        self.assertEqual(self.get("Greg")["projects"], [])

    def test_log_is_pruned_to_500(self):
        greg, amy = self.add("Greg"), self.add("Amy", "200")
        with self.write() as tx:
            for seq in range(1, 506):
                tx.people.log(greg, seq, "sent", f"m{seq}", TS)
            tx.people.log(amy, 1, "skipped_failed", "Forbidden", TS)
        with self.store.read() as tx:
            rows = tx.people.recent_log("greg", limit=1000)
            self.assertEqual(len(rows), people_store.LOG_KEEP)
            self.assertEqual((rows[0]["event_seq"], rows[-1]["event_seq"]), (505, 6), "newest first; oldest gone")
            self.assertEqual({k: v for k, v in rows[0].items() if k != "id"},
                             {"event_seq": 505, "outcome": "sent", "detail": "m505", "created_at": TS})
            self.assertEqual([r["id"] for r in rows], sorted((r["id"] for r in rows), reverse=True))
            self.assertEqual(len(tx.people.recent_log("Greg")), 50)
            self.assertEqual([r["outcome"] for r in tx.people.recent_log("Amy")], ["skipped_failed"])
            self.assertEqual(tx.people.recent_log("nobody"), [])
        with self.write() as tx:
            with self.assertRaises(ValueError):
                tx.people.log(greg, 1, "exploded", "", TS)

    def test_a_new_person_starts_at_the_feeds_head(self):
        self.assertEqual(self.get_cursor(self.add("Early", "1")), 0, "an empty feed")
        with self.write() as tx:
            for _ in range(3):
                head = tx.events.append("project.updated", "project", "BEE", {}, "r", TS, project="BEE")
        self.add("Greg")
        self.assertEqual(self.get("Greg")["cursor_seq"], head)

    def get_cursor(self, pid):
        with self.store.read() as tx:
            return next(p["cursor_seq"] for p in tx.people.list() if p["id"] == pid)

    def test_cursor_only_moves_forward(self):
        pid = self.add("Greg")
        with self.write() as tx:
            tx.people.set_cursor(pid, 2 ** 40)
            tx.people.set_cursor(pid, 5)
        self.assertEqual(self.get("Greg")["cursor_seq"], 2 ** 40, "64-bit, and never backwards")
        with self.write() as tx:
            tx.people.reset_cursor(pid, 5)
        self.assertEqual(self.get("Greg")["cursor_seq"], 5)
        with self.write() as tx:
            tx.people.reset_cursor(pid, None)
            tx.people.set_cursor(pid, 3)
        self.assertEqual(self.get("Greg")["cursor_seq"], 3, "from NULL (not started)")


def self_aliases(tx):
    return tx.people.get("Greg")["aliases"]
