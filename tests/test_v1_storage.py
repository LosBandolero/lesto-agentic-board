"""Revision 0004_api_v1 and the API v1 query layer (TKT-139; ADR-0009 §6-8, E2-E4, A.3-A.5; ADR-0010 §11).

Every test runs on the run's dialect: SQLite, or PostgreSQL with LESTO_TEST_DATABASE_URL (CI tests 15 and the
newest release). They check:
- the seeded upgrade 0003 -> 0004 (A.1): every 0003 row unchanged, version 1, principals NULL, meta seeded; the
  downgrade back to exactly frozen_0003; constraint and index names; compare_metadata clean at head
- keyset pages against a Python reference, for every sort in both directions, with ties (E2), every filter, cursor
  checks, and the board's per-column cursor being the tickets cursor
- a constant number of statements per board and list page, whatever the page size (no N+1)
- the change feed: seqs only from the database (E3), the outbox rolls back with its write, after/before/now, the
  window and has_more (E4), 410 on another epoch or past the head
- idempotency (TTL boundary, upsert, batched and throttled purge), tokens, versions, meta, /projects counts,
  retired keys
- plans: the hot statements, captured from the repository functions, use an index on both dialects (Postgres with
  enable_seqscan off, which proves an index can serve them; tests/perf/plans.py shows the planner's choice at 100k)
"""
import ast
import inspect as pyinspect
import json
import random
import re
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import harness
from harness import ROOT

sys.path.insert(0, str(ROOT))
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from sqlalchemy import event, insert, inspect, select, text  # noqa: E402

from lesto.storage import cursor as cursors, frozen_0003, frozen_0004, schema  # noqa: E402
from lesto.storage.migrations.config import compare_type, include_object_for  # noqa: E402
from lesto.storage.repos import events as event_store, idempotency as idem, pages  # noqa: E402
from lesto.storage.repos.pages import TicketFilters  # noqa: E402
from lesto.storage.repos.tokens import LastUsedBuffer  # noqa: E402
from test_pg_storage import CTX, TS, Database, StoreCase  # noqa: E402

PG = harness.DIALECT == "postgresql"


def at(seconds):
    return (datetime(2026, 11, 11, 10, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def statements(store):
    """The SQL statements a block runs (after its transaction has begun)."""
    seen = []

    def listen(_conn, _cursor, statement, _params, _context, _many):
        seen.append(statement)
    event.listen(store.engine, "before_cursor_execute", listen)
    try:
        yield seen
    finally:
        event.remove(store.engine, "before_cursor_execute", listen)


# ---------------------------------------------------------------- the revision

class Revision0004(unittest.TestCase):
    def test_seeded_upgrade_from_0003_and_downgrade(self):
        db = Database(self, target="0003_search_pg_trgm")
        t = frozen_0003.frozen_metadata().tables
        engine = db.plain_engine(self)
        with engine.begin() as conn:
            wid = conn.execute(select(t["workflows"].c.id).where(t["workflows"].c.builtin)).scalar()
            conn.execute(insert(t["projects"]), [dict(id=1, key="SU", name="Seed", created_at=TS, updated_at=TS,
                                                      workflow_id=wid)])
            conn.execute(insert(t["tickets"]), [dict(id=n, project_id=1, number=n, title=f"Title {n}",
                                                     created_at=TS, updated_at=TS, status_since=TS,
                                                     release_name="v1" if n == 2 else "") for n in (1, 2, 3)])
            conn.execute(insert(t["links"]), [dict(id=1, blocker_id=1, blocked_id=2, created_at=TS)])
            conn.execute(insert(t["comments"]), [dict(id=1, ticket_id=1, author="a", body="b", created_at=TS)])
            conn.execute(insert(t["history"]), [dict(id=1, ticket_id=1, field="created", new_value="backlog",
                                                     actor="a", created_at=TS)])
            conn.execute(insert(t["releases"]), [dict(id=1, project_id=1, name="v1", created_at=TS)])

        def snapshot(meta):
            with engine.connect() as conn:
                return {name: conn.execute(select(*(table.c[c.name] for c in t[name].columns))
                                           .order_by(*table.primary_key.columns)).all()
                        for name, table in meta.tables.items() if name in t}
        before = snapshot(frozen_0003.frozen_metadata())
        db.upgrade("0004_api_v1")
        self.assertEqual(snapshot(frozen_0004.frozen_metadata()), before, "every 0003 column keeps its values")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT version_num FROM alembic_version")).scalar(), "0004_api_v1")
            for name in ("projects", "workflows", "tickets"):
                self.assertEqual({v for (v,) in conn.execute(text(f"SELECT version FROM {name}"))}, {1}, name)
            for name, col in (("tickets", "created_by_principal"), ("releases", "created_by_principal"),
                              ("comments", "author_principal"), ("history", "actor_principal")):
                self.assertEqual({v for (v,) in conn.execute(text(f"SELECT {col} FROM {name}"))}, {None}, name)
            meta = dict(conn.execute(text("SELECT key, value FROM meta")).all())
            self.assertRegex(meta.pop("epoch"), r"^[0-9a-f]{8}$")
            self.assertRegex(meta.pop("instance_id"), r"^[0-9a-f]{32}$")
            self.assertEqual(meta, {"revision": "0"})
            for name in ("idempotency_keys", "tokens", "retired_project_keys"):
                self.assertEqual(conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar(), 0)
            # TKT-106 G1: history and comments backfilled into the feed, oldest first, history first in a second
            backfilled = conn.execute(select(schema.events.c.seq, schema.events.c.type, schema.events.c.subject_key,
                                             schema.events.c.actor_principal, schema.events.c.actor_agent,
                                             schema.events.c.request_id, schema.events.c.data)
                                      .order_by(schema.events.c.seq)).all()
            self.assertEqual([tuple(r[1:6]) for r in backfilled],
                             [("ticket.created", "SU-1", None, "a", "backfill-h1"),
                              ("comment.created", "SU-1", None, "a", "backfill-c1")])
            self.assertEqual(backfilled[1][6], {"backfilled": True, "comment": {"id": 1, "body": "b"}})
            insp = inspect(conn)
            self.assertEqual({c["name"] for c in insp.get_check_constraints("tokens")}, {"ck_tokens_scope"})
            self.assertEqual({c["name"] for c in insp.get_unique_constraints("tokens")}, {"uq_tokens_secret_hash"})
            names = {i["name"] for i in insp.get_indexes("tickets")}
            self.assertLessEqual({"ix_tickets_project_id_status_position_number", "ix_tickets_project_id_position_number",
                                  "ix_tickets_project_id_updated_at_number", "ix_tickets_project_id_assignee_number",
                                  "ix_tickets_project_id_release_name", "ix_tickets_parent_id"}, names)
            self.assertNotIn("idx_tickets_project_status", names)
            links_ix = {i["name"] for i in insp.get_indexes("links")} - {"uq_links_blocker_id_blocked_id"}  # PG
            self.assertEqual(links_ix, {"ix_links_blocked_id_blocker_id"})
            self.assertEqual({i["name"] for i in insp.get_indexes("events")},
                             {"ix_events_project_seq", "ix_events_subject_type_subject_key_seq",
                              "ix_events_actor_principal_seq", "ix_events_actor_agent_seq"})
            if not PG:
                ddl = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'events'")).scalar()
                self.assertIn("PRIMARY KEY AUTOINCREMENT", ddl)
            else:
                self.assertEqual(conn.execute(text(
                    "SELECT is_identity, identity_generation, data_type FROM information_schema.columns "
                    "WHERE table_name = 'events' AND column_name = 'seq'")).one(), ("YES", "BY DEFAULT", "bigint"))
            ctx = MigrationContext.configure(conn, opts={"compare_type": compare_type,
                                                         "include_object": include_object_for(conn.dialect.name)})
            self.assertEqual(compare_metadata(ctx, frozen_0004.frozen_metadata()), [])  # not schema: the head moved on

        db.downgrade("0003_search_pg_trgm")
        self.assertEqual(snapshot(frozen_0003.frozen_metadata()), before)
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"compare_type": compare_type,
                                                         "include_object": include_object_for(conn.dialect.name)})
            self.assertEqual(compare_metadata(ctx, frozen_0003.frozen_metadata()), [])
            self.assertNotIn("events", inspect(conn).get_table_names())
        db.upgrade("head")

    def test_backfill_mapping(self):
        import importlib.util
        path = ROOT / "lesto" / "storage" / "migrations" / "versions" / "0004_api_v1.py"
        spec = importlib.util.spec_from_file_location("rev0004", path)
        rev = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rev)

        def ev(*row):
            e = rev.backfill_event(*row)
            return e["type"], e["data"], e["actor_agent"]
        self.assertEqual(ev(0, 7, TS, "status", "backlog", "done", "leo", "AB", 3),
                         ("ticket.moved", {"backfilled": True, "from": "backlog", "to": "done"}, "leo"))
        self.assertEqual(ev(0, 8, TS, "description", "old", "new", "", "AB", 3)[1]["changes"],
                         {"description": {"changed": True}})
        self.assertEqual(ev(0, 9, TS, "assignee", "", "mila", "x", "AB", 3)[:2],
                         ("ticket.updated", {"backfilled": True,
                                             "changes": {"assignee": {"old": "", "new": "mila"}}}))
        self.assertIsNone(ev(0, 9, TS, "assignee", "", "mila", "", "AB", 3)[2], "no actor text: agent null")


# ---------------------------------------------------------------- keyset pages

class PageData(StoreCase):
    """60 tickets with ties on position and updated_at, labels, a parent, blockers and comments."""
    STATUSES = ("backlog", "in_progress", "in_review", "done")

    def setUp(self):
        super().setUp()
        self.pid = self.project("PG")
        self.other = self.project("OT")
        rnd = random.Random(139)
        self.ids = {}
        with self.store.write(CTX) as tx:
            for n in range(1, 61):
                tid = tx.tickets.create(
                    self.pid, n, f"Ticket {n}" + (" needle_%" if n % 13 == 0 else ""), "", rnd.choice(self.STATUSES),
                    rnd.choice(("task", "bug", "story")), rnd.choice(("low", "medium", "high")),
                    rnd.choice(("", "", "leo", "mila")), json.dumps(rnd.sample(["Bug", "ui", "API", "x"], rnd.randint(0, 2))),
                    None, float(rnd.randint(0, 5)), "tester", at(rnd.randint(0, 8)))  # ties on position, created_at
                self.ids[n] = tid
            for n in range(1, 61, 7):
                tx.tickets.update(self.ids[n], {"updated_at": at(100 + n % 3), "release_name": "v1" if n < 30 else ""})
            tx.tickets.update(self.ids[5], {"parent_id": self.ids[1]})
            tx.tickets.update(self.ids[6], {"parent_id": self.ids[1]})
            tx.tickets.create(self.other, 1, "elsewhere", "", "backlog", "task", "medium", "", "[]", None, 0.0, "t", TS)
            tx.links.replace_blockers(self.ids[2], [self.ids[3], self.ids[4]], TS)
            tx.comments.add(self.ids[2], "a", "one", at(1))
            tx.comments.add(self.ids[2], "a", "two", at(9))
        with self.store.read() as tx:
            self.all = tx.pages.tickets(self.pid, limit=200, decorate=())["items"]
        self.assertEqual(len(self.all), 60)

    def walk(self, filters=None, sort="number", limit=7):
        out, cursor, pages_seen = [], None, 0
        while True:
            with self.store.read() as tx:
                page = tx.pages.tickets(self.pid, filters, sort, cursor, limit, decorate=())
            out += [r["number"] for r in page["items"]]
            pages_seen += 1
            self.assertLessEqual(len(page["items"]), limit)
            cursor = page["next_cursor"]
            if cursor is None:
                return out
            self.assertEqual(len(page["items"]), limit, "only the last page may be short")
            self.assertLess(pages_seen, 100)

    def reference(self, keep, sort):
        field, desc = pages.PagesRepo.parse_sort(sort)
        rows = [r for r in self.all if keep(r)]
        rows.sort(key=lambda r: tuple(r[k] for k in pages.SORTS[field]), reverse=desc)
        return [r["number"] for r in rows]


class Pages(PageData):
    def test_every_sort_both_directions_with_ties(self):
        for sort in ("number", "-number", "updated_at", "-updated_at", "position", "-position"):
            for limit in (1, 7, 60):
                with self.subTest(sort=sort, limit=limit):
                    self.assertEqual(self.walk(sort=sort, limit=limit), self.reference(lambda r: True, sort))

    def test_filters(self):
        with self.store.read() as tx:
            labels = tx.labels.of(list(self.ids.values()))
        by_id = {tid: n for n, tid in self.ids.items()}
        lab = {by_id[t]: {v.lower() for v in vs} for t, vs in labels.items()}
        cases = [
            (TicketFilters(status=("done", "backlog")), lambda r: r["status"] in ("done", "backlog")),
            (TicketFilters(type=("bug",), priority=("high", "low")),
             lambda r: r["type"] == "bug" and r["priority"] in ("high", "low")),
            (TicketFilters(assignee=("",)), lambda r: r["assignee"] == ""),
            (TicketFilters(assignee=("leo", "")), lambda r: r["assignee"] in ("leo", "")),
            (TicketFilters(labels=("bug", "UI")), lambda r: {"bug", "ui"} <= lab[r["number"]]),
            (TicketFilters(parent=f"pg-1"), lambda r: r["number"] in (5, 6)),
            (TicketFilters(parent="none"), lambda r: r["number"] not in (5, 6)),
            (TicketFilters(parent="PG-999"), lambda r: False),
            (TicketFilters(release="v1"), lambda r: r["release_name"] == "v1"),
            (TicketFilters(release=""), lambda r: r["release_name"] == ""),
            (TicketFilters(q="NEEDLE_%"), lambda r: "needle_%" in r["title"]),
            (TicketFilters(q="e_%x"), lambda r: False),
            (TicketFilters(updated_since="2026-11-11T12:01:41+02:00"), lambda r: r["updated_at"] >= at(101)),
            (TicketFilters(created_since=at(4)), lambda r: r["created_at"] >= at(4)),
            (TicketFilters(status=("done",), assignee=("mila",)), lambda r: r["status"] == "done"
             and r["assignee"] == "mila"),
        ]
        for f, keep in cases:
            for sort in ("number", "-updated_at", "position"):
                with self.subTest(filters=f, sort=sort):
                    self.assertEqual(self.walk(f, sort, limit=4), self.reference(keep, sort))

    def test_cursor_checks(self):
        f = TicketFilters(status=("backlog", "done"))
        with self.store.read() as tx:
            c = tx.pages.tickets(self.pid, f, "-updated_at", None, 3)["next_cursor"]
            same = TicketFilters(status=("done", "backlog", "done"))  # the canonical form: the same cursor works
            self.assertEqual(len(tx.pages.tickets(self.pid, same, "-updated_at", c, 3)["items"]), 3)
            for other_f, other_sort in ((f, "updated_at"), (f, "-position"), (TicketFilters(status=("done",)),
                                                                             "-updated_at"), (None, "-updated_at")):
                with self.assertRaises(cursors.InvalidCursor):
                    tx.pages.tickets(self.pid, other_f, other_sort, c, 3)
            for bad in ("", "!!", "e30", c[:-3], cursors.encode_list("-updated_at", f.hash(), [1, 2]),
                        cursors.encode_list("-updated_at", f.hash(), ["2026-11-11 10:00:00", 2])):
                with self.assertRaises(cursors.InvalidCursor):
                    tx.pages.tickets(self.pid, f, "-updated_at", bad, 3)
            for bad_sort in ("priority", "--number", ""):
                with self.assertRaises(ValueError):
                    tx.pages.tickets(self.pid, None, bad_sort or "x", None, 3)
            for bad_limit in (0, 201, "5", True):
                with self.assertRaises(ValueError):
                    tx.pages.tickets(self.pid, None, "number", None, bad_limit)
            with self.assertRaises(ValueError):
                tx.pages.tickets(self.pid, TicketFilters(updated_since="yesterday"))

    def test_board_columns_and_their_cursors(self):
        with self.store.read() as tx:
            board = tx.pages.board(self.pid, self.STATUSES + ("empty",), per_column=3)
            self.assertEqual(list(board), list(self.STATUSES) + ["empty"])
            self.assertEqual(sum(c["count"] for c in board.values()), 60)
            self.assertEqual(board["empty"], {"count": 0, "items": [], "next_cursor": None})
            for status in self.STATUSES:
                col = board[status]
                want = self.reference(lambda r, s=status: r["status"] == s, "position")
                self.assertEqual(col["count"], len(want))
                self.assertEqual([r["number"] for r in col["items"]], want[:3])
                listed = tx.pages.tickets(self.pid, TicketFilters(status=(status,)), "position", None, 3)
                self.assertEqual(col["next_cursor"], listed["next_cursor"], "the board's cursor IS the list's")
                rest = tx.pages.tickets(self.pid, TicketFilters(status=(status,)), "position", col["next_cursor"],
                                        200)["items"]
                self.assertEqual([r["number"] for r in rest], want[3:])

    def test_decorated_fields(self):
        with self.store.read() as tx:
            items = {r["number"]: r for r in tx.pages.tickets(self.pid, limit=200)["items"]}
            self.assertEqual(items[2]["blocked_by"], ["PG-3", "PG-4"])
            self.assertEqual(items[2]["blocked"], any(items[n]["status"] != "done" for n in (3, 4)))
            self.assertEqual((items[3]["blocks"], items[4]["blocks"]), (["PG-2"], ["PG-2"]))
            self.assertEqual(items[1]["children"], ["PG-5", "PG-6"])
            self.assertEqual((items[5]["parent"], items[1]["parent"]), ("PG-1", None))
            self.assertEqual((items[2]["comment_count"], items[2]["last_comment_at"]), (2, at(9)))
            self.assertEqual((items[3]["comment_count"], items[3]["last_comment_at"]), (0, None))
            legacy = {r["number"]: json.loads(r["labels"]) for r in tx.tickets.list_by_number(self.pid)}
            self.assertEqual({n: r["labels"] for n, r in items.items()}, legacy)
            self.assertEqual(items[1]["version"], 1)

    def test_no_n_plus_one(self):
        """A board and a list page cost the same number of statements for 1 card or 60."""
        counts = {}
        for per in (1, 50):
            with self.store.read() as tx, statements(self.store) as seen:
                tx.pages.board(self.pid, self.STATUSES, per_column=per)
            counts[("board", per)] = len(seen)
            with self.store.read() as tx, statements(self.store) as seen:
                tx.pages.tickets(self.pid, TicketFilters(parent="PG-1") if per == 1 else None, "position", None,
                                 per if per > 1 else 2)
            counts[("list", per)] = len(seen)
        self.assertEqual(counts[("board", 1)], counts[("board", 50)])
        self.assertEqual(counts[("board", 50)], 6, "counts, the page, labels, blockers, parents, comments")
        self.assertEqual(counts[("list", 50)], 7, "the page and six derived fields")
        self.assertEqual(counts[("list", 1)], 8, "plus one probe to resolve parent=")

    def test_project_counts(self):
        with self.store.read() as tx:
            counts = tx.pages.project_counts()
        want = {}
        for r in self.all:
            want[r["status"]] = want.get(r["status"], 0) + 1
        self.assertEqual(counts, {self.pid: want, self.other: {"backlog": 1}})

    def test_finished_kinds_match_the_server(self):
        tree = ast.parse((ROOT / "server.py").read_text())
        found = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "FINISHED_KINDS" for t in n.targets)]
        self.assertEqual(found, [pages.FINISHED_KINDS])


# ---------------------------------------------------------------- the change feed

class Feed(StoreCase):
    def append(self, n=1, **kw):
        with self.store.write(CTX) as tx:
            return [tx.events.append(kw.get("type", "ticket.updated"), "ticket", kw.get("key", f"AA-{i}"),
                                     {"i": i}, "req1", TS, project=kw.get("project", "AA"),
                                     actor_principal=kw.get("principal", "local"), actor_agent=kw.get("agent"))
                    for i in range(n)]

    def feed(self, **kw):
        with self.store.read() as tx:
            return tx.events.feed(**kw)

    def epoch(self):
        with self.store.read() as tx:
            return tx.meta.epoch()

    def test_seqs_come_from_the_database_only(self):
        params = pyinspect.signature(event_store.EventsRepo.append).parameters
        self.assertNotIn("seq", params, "application code never supplies a seq (E3)")
        seqs = self.append(3)
        self.assertEqual(seqs, list(range(seqs[0], seqs[0] + 3)), "consecutive within one request")
        with self.assertRaises(RuntimeError), self.store.write(CTX) as tx:
            tx.events.append("ticket.created", "ticket", "AA-9", {}, "req2", TS)
            raise RuntimeError("the write fails")
        with self.store.read() as tx:
            self.assertEqual(tx.events.head(), seqs[-1], "the outbox row rolled back with its write")
        later = self.append(1)[0]
        self.assertGreater(later, seqs[-1])
        if not PG:
            with self.store.write(CTX) as tx:  # AUTOINCREMENT: a deleted top seq is never handed out again
                tx._connection.execute(text("DELETE FROM events WHERE seq = :s"), {"s": later})
            self.assertGreater(self.append(1)[0], later)

    def test_after_before_now_and_the_envelope(self):
        epoch = self.epoch()
        empty = self.feed(after="now")
        self.assertEqual(empty, {"items": [], "next_cursor": f"{epoch}.0", "has_more": False})
        self.assertEqual(self.feed(after=f"{epoch}.0"), empty, "a cursor equal to the head is valid (A.4)")
        seqs = self.append(5, agent="leo")
        page = self.feed(limit=2)
        self.assertEqual([e["id"] for e in page["items"]], [f"{epoch}.{s}" for s in seqs[:2]])
        self.assertTrue(page["has_more"])
        self.assertEqual(page["items"][0], {
            "id": f"{epoch}.{seqs[0]}", "type": "ticket.updated", "occurred_at": TS, "project": "AA",
            "subject": {"type": "ticket", "key": "AA-0"}, "actor": {"principal": "local", "agent": "leo"},
            "request_id": "req1", "data": {"i": 0}})
        rest = self.feed(after=page["next_cursor"], limit=10)
        self.assertEqual([e["id"] for e in rest["items"]], [f"{epoch}.{s}" for s in seqs[2:]])
        self.assertEqual((rest["next_cursor"], rest["has_more"]), (f"{epoch}.{seqs[-1]}", False))
        self.assertEqual(self.feed(after="now")["next_cursor"], f"{epoch}.{seqs[-1]}")
        desc = self.feed(order="desc", limit=3)
        self.assertEqual([e["id"] for e in desc["items"]], [f"{epoch}.{s}" for s in reversed(seqs[2:])])
        older = self.feed(order="desc", before=desc["next_cursor"], limit=3)
        self.assertEqual([e["id"] for e in older["items"]], [f"{epoch}.{s}" for s in reversed(seqs[:2])])
        self.assertEqual((older["next_cursor"], older["has_more"]), (None, False))

    def test_filters(self):
        self.append(2, project="AA", key="AA-1")
        self.append(2, project="BB", key="BB-1", type="ticket.moved", principal="ci")
        self.append(1, project=None, key="bug", type="label.renamed")
        self.assertEqual(len(self.feed(project="BB")["items"]), 2)
        self.assertEqual(len(self.feed(subject=("ticket", "AA-1"))["items"]), 2)
        self.assertEqual(len(self.feed(types=["ticket.moved", "label.renamed"])["items"]), 3)
        self.assertEqual(len(self.feed(actor="ci")["items"]), 2)
        # actor= is the principal OR the agent, exactly (Rafael, TKT-77): indexed, no window, merged in seq order
        self.append(2, project="CC", key="CC-1", principal="local", agent="ci")
        self.append(1, project="CC", key="CC-2", principal="ci", agent="ci")
        hits = self.feed(actor="ci", limit=3)
        self.assertEqual(([e["subject"]["key"] for e in hits["items"]], hits["has_more"]), (["BB-1", "BB-1", "CC-1"],
                                                                                            True))
        rest = self.feed(actor="ci", after=hits["next_cursor"])
        self.assertEqual([e["subject"]["key"] for e in rest["items"]], ["CC-1", "CC-2"], "matched twice, listed once")
        self.assertEqual([e["subject"]["key"] for e in self.feed(actor="ci", order="desc", limit=2)["items"]],
                         ["CC-2", "CC-1"])
        self.assertEqual(len(self.feed(actor="Ci")["items"]), 0, "exact")
        self.assertEqual(len(self.feed(actor="ci", project="CC")["items"]), 3)
        self.assertEqual(len(self.feed(project="BB", types=["ticket.updated"])["items"]), 0)

    def test_unindexed_filters_scan_a_bounded_window(self):
        self.addCleanup(setattr, event_store, "WINDOW", event_store.WINDOW)
        event_store.WINDOW = 10
        first = self.append(1, type="ticket.created")[0]
        self.append(25)
        last = self.append(1, type="ticket.created")[0]
        epoch, polls, found, cursor = self.epoch(), 0, [], None
        while True:
            page = self.feed(after=cursor, types=["ticket.created"], limit=5)
            polls += 1
            found += [e["id"] for e in page["items"]]
            cursor = page["next_cursor"]
            self.assertIsNotNone(cursor)
            if not page["has_more"]:
                break
        self.assertEqual(found, [f"{epoch}.{first}", f"{epoch}.{last}"])
        self.assertEqual(polls, 3, "27 seqs in windows of 10: has_more until the head")
        self.assertEqual(cursor, f"{epoch}.{last}")
        page = self.feed(after=f"{epoch}.{first}", types=["ticket.created"])
        self.assertEqual((page["items"], page["next_cursor"], page["has_more"]), ([], f"{epoch}.{first + 10}", True),
                         "an empty page is not 'caught up'")
        page = self.feed(order="desc", types=["ticket.created"], limit=5)
        self.assertEqual(([e["id"] for e in page["items"]], page["has_more"]), ([f"{epoch}.{last}"], True))
        self.assertEqual(len(self.feed(project="AA")["items"]), 27, "indexed filters have no window")

    def test_410_and_400(self):
        seqs = self.append(2)
        epoch = self.epoch()
        other = "0" * 8 if epoch != "0" * 8 else "1" * 8
        for kw in ({"after": f"{other}.1"}, {"after": f"{epoch}.{seqs[-1] + 1}"},
                   {"order": "desc", "before": f"{epoch}.{seqs[-1] + 5}"}):
            with self.assertRaises(cursors.CursorExpired):
                self.feed(**kw)
        for bad in ("now1", f"{epoch}", f"{epoch}.01", "ABCDEF12.1", f"{epoch}.-1", "x" * 8 + ".1"):
            with self.assertRaises(cursors.InvalidCursor, msg=bad):
                self.feed(after=bad)
        with self.store.write(CTX) as tx:
            new = tx.meta.rotate_epoch()
        self.assertNotEqual(new, epoch)
        with self.assertRaises(cursors.CursorExpired):
            self.feed(after=f"{epoch}.{seqs[0]}")
        self.assertEqual(len(self.feed(after=f"{new}.0")["items"]), 2)


# ---------------------------------------------------------------- writes and housekeeping

class Housekeeping(StoreCase):
    NOW = datetime(2026, 11, 11, 12, 0, 0, tzinfo=timezone.utc)

    def test_idempotency_ttl_upsert_and_purge(self):
        ttl = 100
        with self.store.write(CTX) as tx:
            tx.idempotency.store("local", "k", "h1", 201, '{"a":1}', {"Location": "/x"}, self.NOW)
        with self.store.read() as tx:
            hit = tx.idempotency.lookup("local", "k", self.NOW + timedelta(seconds=ttl - 1), ttl)
            self.assertEqual(hit, {"request_hash": "h1", "status": 201, "body": '{"a":1}',
                                   "headers": {"Location": "/x"}})
            self.assertIsNone(tx.idempotency.lookup("local", "k", self.NOW + timedelta(seconds=ttl), ttl),
                              "age >= TTL is absent (A.3)")
            self.assertIsNone(tx.idempotency.lookup("ci", "k", self.NOW, ttl), "keys are per principal")
        later = self.NOW + timedelta(seconds=ttl)
        with self.store.write(CTX) as tx:
            tx.idempotency.store("local", "k", "h2", 200, "{}", {}, later)
        with self.store.read() as tx:
            self.assertEqual(tx.idempotency.lookup("local", "k", later, ttl)["request_hash"], "h2")

        rows = [{"principal": "p", "key": f"k{i}", "request_hash": "h", "status": 200, "body": "{}", "headers": {},
                 "created_at": self.NOW - timedelta(seconds=i)} for i in range(idem.PURGE_BATCH + 20)]
        with self.store.write(CTX) as tx:
            tx._connection.execute(insert(schema.idempotency_keys), rows)
        clock = [1000.0]
        purge_at = self.NOW + timedelta(seconds=ttl)
        with self.store.write(CTX) as tx:
            self.assertEqual(tx.idempotency.purge(purge_at, ttl, clock=lambda: clock[0]), idem.PURGE_BATCH)
        with self.store.write(CTX) as tx:  # a full batch: the next write may purge again at once
            self.assertEqual(tx.idempotency.purge(purge_at, ttl, clock=lambda: clock[0]), 20)
        with self.store.write(CTX) as tx:
            self.assertIsNone(tx.idempotency.purge(purge_at, ttl, clock=lambda: clock[0] + 59), "once a minute")
        clock[0] += 61
        with self.store.write(CTX) as tx:
            self.assertEqual(tx.idempotency.purge(purge_at, ttl, clock=lambda: clock[0]), 0)
        with self.store.read() as tx:
            left = tx._connection.execute(select(schema.idempotency_keys.c.key)).scalars().all()
        self.assertEqual(left, ["k"], "the live record stays")

    def test_tokens(self):
        with self.store.write(CTX) as tx:
            tid = tx.tokens.create("ci", "ab" * 32, "write", "ci", TS, expires_at="2027-01-01T00:00:00Z")
            with self.assertRaises(Exception):
                with tx._connection.begin_nested():
                    tx.tokens.create("bad", "cd" * 32, "root", "x", TS)
        with self.store.read() as tx:
            t = tx.tokens.by_hash("ab" * 32)
            self.assertEqual((t["id"], t["scope"], t["principal"], t["expires_at"], t["revoked_at"]),
                             (tid, "write", "ci", "2027-01-01T00:00:00Z", None))
            listed = tx.tokens.list()[0]
            self.assertNotIn("secret_hash", listed)
            self.assertIsNone(listed["user_id"], "a service token; the list carries the owner's row id (TKT-320)")
            self.assertIsNone(tx.tokens.by_hash("ef" * 32))
        buf = LastUsedBuffer(interval=3600, clock=lambda: 0)
        buf.note(tid, at(50))
        buf.note(tid, at(10))
        self.assertIsNone(buf.take_if_due())
        seen = buf.take_if_due(force=True)
        with self.store.write(CTX) as tx:
            tx.tokens.flush_last_used(seen)
            tx.tokens.flush_last_used({tid: at(5)})  # never backwards
        with self.store.write(CTX) as tx:
            self.assertEqual(tx.tokens.by_hash("ab" * 32)["last_used_at"], at(50))
            self.assertTrue(tx.tokens.revoke(tid, at(60)))
            self.assertFalse(tx.tokens.revoke(tid, at(61)))

    def _dead_token_rows(self):
        """Two users and a service token. ann: ids in order L(ive) R(evoked) E(xpired) R L(expires later) R E R;
        ben: two revoked; one revoked service token. Returns (ann, ben, {name: id})."""
        ids = {}
        with self.store.write(CTX) as tx:
            ann, ben = (tx.users.create(n, "x", "member", TS) for n in ("ann", "ben"))
            for i, (name, uid, expires, revoked) in enumerate((
                    ("a-live", ann, None, None), ("a-rev1", ann, None, at(5)), ("a-exp1", ann, at(50), None),
                    ("a-rev2", ann, at(900), at(6)), ("a-later", ann, at(101), None), ("a-rev3", ann, None, at(7)),
                    ("a-exp2", ann, at(100), None), ("a-rev4", ann, None, at(8)),
                    ("b-rev1", ben, None, at(5)), ("b-rev2", ben, None, at(5)), ("svc-rev", None, None, at(5)))):
                ids[name] = tx.tokens.create(name, f"{i:064x}", "read", name, TS, expires_at=expires, user_id=uid)
                if revoked:
                    self.assertTrue(tx.tokens.revoke(ids[name], revoked))
        return ann, ben, ids

    def _token_names(self):
        with self.store.read() as tx:
            return [t["name"] for t in tx.tokens.list()]

    def test_prune_dead_tokens_keeps_the_newest_dead_of_that_user_only(self):
        """TKT-326: TokensRepo.prune_dead(). Dead = revoked, or expired at `at` (expires_at <= at, as the API's
        _live() has it). Runs on the run's dialect."""
        ann, ben, ids = self._dead_token_rows()
        everything = self._token_names()
        with self.store.write(CTX) as tx:
            self.assertEqual(tx.tokens.prune_dead(ann, at(100), 6), 0, "ann has 6 dead rows: nothing beyond 6")
            self.assertEqual(tx.tokens.prune_dead(None, at(100), 0), 0, "a service token is never pruned")
            self.assertEqual(tx.tokens.prune_dead(ann + ben + 100, at(100), 0), 0, "no such user")
        self.assertEqual(self._token_names(), everything)
        with self.store.write(CTX) as tx:  # the oldest 4 dead go: a-rev1, a-exp1, a-rev2, a-rev3
            self.assertEqual(tx.tokens.prune_dead(ann, at(100), 2), 4)
        self.assertEqual(self._token_names(), ["a-live", "a-later", "a-exp2", "a-rev4", "b-rev1", "b-rev2", "svc-rev"])
        with self.store.write(CTX) as tx:  # one second earlier a-exp2 (expires at 100) is still live
            self.assertEqual(tx.tokens.prune_dead(ann, at(99), 0), 1)
            self.assertEqual(tx.tokens.prune_dead(ann, at(99), 0), 0, "a second call finds nothing")
        self.assertEqual(self._token_names(), ["a-live", "a-later", "a-exp2", "b-rev1", "b-rev2", "svc-rev"])
        with self.store.write(CTX) as tx:  # a-later expired at 101; a token never expiring stays for ever
            self.assertEqual(tx.tokens.prune_dead(ann, at(5000), 0), 2)
            new = tx.tokens.create("a-new", "f" * 64, "read", "ann", TS, user_id=ann)
        self.assertGreater(new, max(ids.values()), "no id of a deleted row is given out again")
        self.assertEqual(self._token_names(), ["a-live", "b-rev1", "b-rev2", "svc-rev", "a-new"])

    def test_prune_dead_tokens_rolls_back_with_its_transaction(self):
        ann, _ben, _ids = self._dead_token_rows()
        everything = self._token_names()
        with self.assertRaisesRegex(RuntimeError, "the create failed"):
            with self.store.write(CTX) as tx:
                self.assertEqual(tx.tokens.prune_dead(ann, at(100), 0), 6)
                raise RuntimeError("the create failed")
        self.assertEqual(self._token_names(), everything, "a failed write deletes nothing")

    def test_prune_dead_tokens_statements_use_the_user_id_index(self):
        """Both statements go through ix_tokens_user_id (revision 0006): the lookup of the cut-off id and the
        DELETE. SQLite: no plain SCAN of tokens. Postgres: no Seq Scan left with enable_seqscan off."""
        ann, _ben, _ids = self._dead_token_rows()
        seen = []

        def listen(_conn, _cursor, statement, params, _context, _many):
            seen.append((statement, params))
        with self.store.write(CTX) as tx:
            event.listen(self.store.engine, "before_cursor_execute", listen)
            try:
                self.assertEqual(tx.tokens.prune_dead(ann, at(100), 2), 4)
            finally:
                event.remove(self.store.engine, "before_cursor_execute", listen)
            self.assertEqual([s.lstrip().split()[0].upper() for s, _ in seen], ["SELECT", "DELETE"])
            for statement, params in seen:
                if PG:
                    tx._connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
                    plan = "\n".join(r[0] for r in tx._connection.exec_driver_sql("EXPLAIN " + statement, params))
                    self.assertNotRegex(plan, r"Seq Scan on tokens\b", f"{statement}\n{plan}")
                else:
                    plan = "\n".join(r[-1] for r in tx._connection.exec_driver_sql(
                        "EXPLAIN QUERY PLAN " + statement, params))
                    self.assertRegex(plan, r"SEARCH tokens USING (COVERING )?INDEX ix_tokens_user_id \(user_id=\?",
                                     f"{statement}\n{plan}")
                    self.assertNotRegex(plan, r"(?m)SCAN tokens( AS \w+)?$", f"{statement}\n{plan}")
                    self.assertNotIn("TEMP B-TREE", plan, f"no sort: the index gives the ids in order\n{plan}")

    def test_versions_meta_and_retired_keys(self):
        pid = self.project("VV")
        tid = self.ticket(pid, 1)
        with self.store.write(CTX) as tx:
            self.assertTrue(tx.versions.bump("tickets", tid))
            self.assertFalse(tx.versions.bump("tickets", tid, expected=1), "If-Match on a stale version: 412")
            self.assertTrue(tx.versions.bump("tickets", tid, expected=2))
            self.assertEqual(tx.versions.bump_many("projects", [pid, pid]), 1)
            self.assertEqual(tx.meta.bump_revision(), 1)
            tx.meta.set_revision(41)
        with self.store.read() as tx:
            self.assertEqual((tx.versions.get("tickets", tid), tx.versions.get("projects", pid)), (3, 2))
            self.assertEqual(tx.meta.revision(), 41)
            self.assertRegex(tx.meta.instance_id(), r"^[0-9a-f]{32}$")
        with self.store.write(CTX) as tx:
            tx.projects.delete(pid, TS)
        with self.store.read() as tx:
            self.assertTrue(tx.projects.is_retired("vv"))
            self.assertFalse(tx.projects.is_retired("TP"))

    def test_principal_columns(self):
        pid = self.project("PR")
        with self.store.write(CTX) as tx:
            tid = tx.tickets.create(pid, 1, "t", "", "backlog", "task", "medium", "", "[]", None, 0.0, "leo", TS,
                                    created_by_principal="ci")
            cid = tx.comments.add(tid, "leo", "hi", TS, principal="ci")
            tx.history.add(tid, "created", None, "backlog", "leo", TS, principal="ci")
            tx.releases.register(pid, "v1", "leo", TS, principal="ci")
        with self.store.read() as tx:
            c = tx._connection
            self.assertEqual(c.execute(text("SELECT created_by_principal FROM tickets")).scalar(), "ci")
            self.assertEqual(c.execute(text("SELECT author_principal FROM comments WHERE id = :i"), {"i": cid}).scalar(),
                             "ci")
            self.assertEqual(c.execute(text("SELECT actor_principal FROM history")).scalar(), "ci")
            self.assertEqual(c.execute(text("SELECT created_by_principal FROM releases")).scalar(), "ci")


# ---------------------------------------------------------------- exports

class ExportsExcludeV1Tables(unittest.TestCase):
    """ADR-0009 §7, A.1 "Secrets": events, idempotency records and tokens are never in GET /api/export, the
    exports dir or the mirror's JSON (all three are export_all), and a token's hash never leaves the database.
    Rows carry canaries; every JSON file the server writes is searched for them (Rafael, TKT-139 approval)."""

    CANARIES = ("c0ffee11" * 8, "EVENTCANARY", "IDEMCANARY", "IDEMKEYCANARY", "TOKENNAMECANARY")

    def test_no_events_idempotency_or_tokens_in_any_export(self):
        import time
        srv = harness.Server(mirror=True)
        self.addCleanup(srv.cleanup)
        srv.start()
        srv.ok("POST", "/api/projects", {"key": "EX", "name": "Export"})
        srv.ok("POST", "/api/projects/EX/tickets", {"title": "t"})
        srv.sql("INSERT INTO events (type, occurred_at, project, subject_type, subject_key, request_id, data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", ("ticket.created", TS, "EX", "ticket", "EX-1", "r1",
                                                 '{"note": "EVENTCANARY"}'))
        srv.sql("INSERT INTO idempotency_keys (principal, key, request_hash, status, body, headers, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)", ("local", "IDEMKEYCANARY", "ab" * 32, 201, '{"x": "IDEMCANARY"}',
                                                 "{}", TS))
        srv.sql("INSERT INTO tokens (name, secret_hash, scope, principal, created_at) VALUES (?, ?, ?, ?, ?)",
                ("TOKENNAMECANARY", "c0ffee11" * 8, "admin", "TOKENNAMECANARY", TS))
        export = srv.get("/api/export")
        self.assertEqual(set(export), {"exported_at", "projects", "workflows"})
        text_ = json.dumps(export)
        for canary in self.CANARIES:
            self.assertNotIn(canary, text_)
        started = time.time()
        srv.ok("POST", "/api/backups", {})  # SQLite: snapshot + the mirror's JSON; Postgres: the JSON export
        def with_data():  # the JSON written since the rows went in (the startup export may land late, empty)
            return [p for p in srv.dir.rglob("*.json") if p.stat().st_mtime >= started - 1
                    and p.parent.name in ("mirror", "exports") and '"EX"' in p.read_text()]
        deadline = time.time() + 10
        while not with_data() and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(with_data(), "the backup wrote the mirror's or the exports dir's JSON")
        for path in srv.dir.rglob("*.json"):  # every JSON the server wrote, whenever
            body = path.read_text()
            for canary in self.CANARIES:
                self.assertNotIn(canary, body, path)


# ---------------------------------------------------------------- plans

class Plans(PageData):
    """The hot statements, as the repositories emit them, are served by an index. SQLite: no plain SCAN of a big
    table. Postgres: with enable_seqscan off no Seq Scan remains, so an index can serve each (the 100k plans in
    tests/perf show the planner choosing it)."""

    def captured(self, fn):
        out = []

        def listen(_conn, _cursor, statement, params, _context, many):
            if not many and statement.lstrip().upper().startswith(("SELECT", "DELETE", "UPDATE")):
                out.append((statement, params))
        with self.store.read() as tx:
            event.listen(self.store.engine, "before_cursor_execute", listen)
            try:
                fn(tx)
            finally:
                event.remove(self.store.engine, "before_cursor_execute", listen)
        return out

    def plan(self, statement, params):
        with self.store.engine.connect() as conn:
            if PG:
                conn.exec_driver_sql("SET enable_seqscan = off")
                rows = conn.exec_driver_sql("EXPLAIN " + statement, params).all()
                return "\n".join(r[0] for r in rows)
            rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params).all()
            return "\n".join(r[-1] for r in rows)

    def assert_indexed(self, fn):
        big = ("tickets", "events", "links", "comments", "ticket_labels", "history", "idempotency_keys")
        captured = self.captured(fn)
        self.assertTrue(captured)
        for statement, params in captured:
            plan = self.plan(statement, params)
            for table in big:
                if PG:
                    self.assertNotRegex(plan, rf"Seq Scan on {table}\b", f"{statement}\n{plan}")
                else:
                    self.assertNotRegex(plan, rf"(?m)SCAN {table}( AS \w+)?$", f"{statement}\n{plan}")

    def test_hot_paths_use_indexes(self):
        epoch_cursor = []

        def feed(tx):
            seq = tx.events.head()
            epoch_cursor.append(f"{tx.meta.epoch()}.{seq}")
            tx.events.feed(after=epoch_cursor[0], project="PG")
            tx.events.feed(after=epoch_cursor[0], subject=("ticket", "PG-1"))
            tx.events.feed(order="desc", project="PG")
            tx.events.feed(after=epoch_cursor[0], types=["ticket.moved"])
            tx.events.feed(after=epoch_cursor[0], actor="leo")
            tx.events.feed(order="desc", actor="leo")
        c = {}
        with self.store.read() as tx:
            for sort in ("number", "-updated_at", "position"):
                c[sort] = tx.pages.tickets(self.pid, None, sort, None, 2, decorate=())["next_cursor"]
        self.assert_indexed(lambda tx: tx.pages.board(self.pid, self.STATUSES, per_column=5))
        for sort, cur in c.items():
            self.assert_indexed(lambda tx, s=sort, cc=cur: tx.pages.tickets(self.pid, None, s, cc, 5))
        for f in (TicketFilters(status=("done",)), TicketFilters(assignee=("leo",)), TicketFilters(release="v1"),
                  TicketFilters(labels=("bug",)), TicketFilters(parent="PG-1"),
                  TicketFilters(updated_since=at(100))):
            self.assert_indexed(lambda tx, ff=f: tx.pages.tickets(self.pid, ff, "number", None, 5))
        self.assert_indexed(lambda tx: tx.pages.tickets(self.pid, TicketFilters(status=("done",)), "position",
                                                        None, 5))
        self.assert_indexed(lambda tx: tx.pages.tickets(self.pid, TicketFilters(updated_since=at(100)), "updated_at",
                                                        None, 5))
        self.assert_indexed(feed)
        self.assert_indexed(lambda tx: tx.idempotency.lookup("local", "k", Housekeeping.NOW))
        self.assert_indexed(lambda tx: tx.tokens.by_hash("ab" * 32))


# ---------------------------------------------------------------- deleting a release (TKT-181)

class ReleaseDelete(PageData):
    """ReleasesRepo.in_use()/delete(), which DELETE /api/v1/projects/{key}/releases/{name} runs in one Store.write.
    PageData's tickets 1, 8, 15, 22 and 29 carry release "v1" in random statuses."""
    INDEX = "ix_tickets_project_id_release_name"

    def setUp(self):
        super().setUp()
        with self.store.write(CTX) as tx:
            for pid in (self.pid, self.other):
                for name in ("v1", "V1", "empty", "a/b c", "\u00e9t\u00e9"):
                    tx.releases.register(pid, name, "tester", TS)

    def names(self, pid):
        with self.store.read() as tx:
            return sorted(r["name"] for r in tx.releases.list(pid, "done"))

    def test_in_use_counts_any_status_and_matches_exactly(self):
        with self.store.write(CTX) as tx:  # the count-0 trap: in use while no ticket of it is in the released status
            for n in (1, 8, 15, 22, 29):
                tx.tickets.update(self.ids[n], {"status": "backlog", "updated_at": TS})
        with self.store.read() as tx:
            self.assertEqual(tx.releases.list(self.pid, "done")[0]["count"], 0)
            self.assertTrue(tx.releases.in_use(self.pid, "v1"))
            for name in ("V1", "v1 ", "v", "empty", "", "nope"):  # case-sensitive, untrimmed, no prefix match
                self.assertFalse(tx.releases.in_use(self.pid, name), name)
            self.assertFalse(tx.releases.in_use(self.other, "v1"), "scoped to the project")
        with self.store.write(CTX) as tx:
            tx.tickets.update(self.ids[2], {"release_name": "\u00e9t\u00e9", "status": "done", "updated_at": TS})
            tx.tickets.update(self.ids[3], {"release_name": "a/b c"})
        with self.store.read() as tx:
            self.assertTrue(tx.releases.in_use(self.pid, "\u00e9t\u00e9"))
            self.assertTrue(tx.releases.in_use(self.pid, "a/b c"))
        with self.store.write(CTX) as tx:  # moving every ticket off a release frees it
            for n in (1, 8, 15, 22, 29):
                tx.tickets.update(self.ids[n], {"release_name": "v2"})
            self.assertFalse(tx.releases.in_use(self.pid, "v1"))

    def test_delete_removes_one_exact_row_of_one_project(self):
        before = self.names(self.pid)
        with self.store.write(CTX) as tx:
            self.assertFalse(tx.releases.in_use(self.pid, "empty"))
            self.assertEqual(tx.releases.delete(self.pid, "empty"), 1)
            self.assertEqual(tx.releases.delete(self.pid, "empty"), 0, "a repeat deletes nothing")
            self.assertEqual(tx.releases.delete(self.pid, "EMPTY"), 0)
            self.assertEqual(tx.releases.delete(self.pid, "nope"), 0)
            self.assertEqual(tx.releases.delete(self.pid, "a/b c"), 1)
            self.assertEqual(tx.releases.delete(self.pid, "\u00e9t\u00e9"), 1)
            self.assertFalse(tx.releases.exists(self.pid, "empty"))
        self.assertEqual(self.names(self.pid), sorted(set(before) - {"empty", "a/b c", "\u00e9t\u00e9"}))
        self.assertEqual(self.names(self.other), before, "the other project keeps its releases")
        with self.store.write(CTX) as tx:  # using the name again registers a fresh row
            tx.releases.register(self.pid, "empty", "leo", "2026-11-13T12:00:00Z")
        with self.store.read() as tx:
            row = [r for r in tx.releases.list(self.pid, "done") if r["name"] == "empty"][0]
            self.assertEqual((row["created_by"], row["created_at"]), ("leo", "2026-11-13T12:00:00Z"))

    def test_a_rolled_back_write_keeps_the_release(self):
        with self.assertRaises(RuntimeError):
            with self.store.write(CTX) as tx:
                self.assertEqual(tx.releases.delete(self.pid, "empty"), 1)
                raise RuntimeError("the route failed after the delete")
        self.assertIn("empty", self.names(self.pid))

    def capture_write(self, fn):
        """The statements fn(tx) runs in a Store.write, which is then rolled back."""
        out = []

        def listen(_conn, _cursor, statement, params, _context, many):
            if not many and statement.lstrip().upper().startswith(("SELECT", "DELETE")):
                out.append((statement, params))
        event.listen(self.store.engine, "before_cursor_execute", listen)
        try:
            with self.assertRaises(RuntimeError):
                with self.store.write(CTX) as tx:
                    fn(tx)
                    raise RuntimeError("roll back")
        finally:
            event.remove(self.store.engine, "before_cursor_execute", listen)
        return out

    def test_in_use_probes_the_partial_index_and_delete_the_unique_key(self):
        stmts = self.capture_write(lambda tx: (tx.releases.in_use(self.pid, "v1"), tx.releases.delete(self.pid, "v1")))
        probe = [s for s in stmts if "EXISTS" in s[0].upper()]
        dele = [s for s in stmts if s[0].lstrip().upper().startswith("DELETE")]
        self.assertEqual((len(probe), len(dele)), (1, 1), stmts)
        plan = Plans.plan(self, *probe[0])
        self.assertIn(self.INDEX, plan, plan)
        plan_delete = Plans.plan(self, *dele[0])
        if PG:
            self.assertNotRegex(plan, r"Seq Scan on tickets\b", plan)
            self.assertNotRegex(plan_delete, r"Seq Scan on releases\b", plan_delete)
        else:
            self.assertRegex(plan, rf"SEARCH tickets USING COVERING INDEX {self.INDEX} "
                                   r"\(project_id=\? AND release_name=\?\)", plan)
            self.assertRegex(plan_delete, r"SEARCH releases USING (COVERING )?INDEX \S+ "
                                          r"\(project_id=\? AND name=\?\)", plan_delete)
            # why the predicate is repeated: without it SQLite cannot prove that the partial index applies
            statement, params = probe[0]
            bare = statement.replace(" AND tickets.release_name != ''", "")
            self.assertNotEqual(bare, statement)
            self.assertNotIn(self.INDEX, Plans.plan(self, bare, params))


# ---------------------------------------------------------------- the release filter's plan (TKT-182)

class ReleaseFilterPlan(PageData):
    """?release=NAME repeats ix_tickets_project_id_release_name's predicate, release_name <> '', with the '' as SQL
    text: a bound '' is invisible to Postgres's generic plan, which psycopg's prepared statement (from the 6th run
    of a statement on a connection) gets, and the partial index is then lost. SQLite never sees a generic plan."""
    INDEX = "ix_tickets_project_id_release_name"
    BULK = 3000  # tickets without a release, so that a planner with statistics prefers the partial index

    def setUp(self):
        super().setUp()
        rows = [dict(project_id=self.pid, number=n, title=f"bulk {n}", description="", status="backlog", type="task",
                     priority="medium", assignee="", position=float(n), created_by="tester", created_at=TS,
                     updated_at=TS, status_since=TS) for n in range(61, 61 + self.BULK)]
        with self.store.write(CTX) as tx:
            tx.tickets.conn.execute(insert(schema.tickets), rows)
        with self.store.engine.begin() as conn:
            conn.exec_driver_sql("ANALYZE tickets" if PG else "ANALYZE")

    def release_page(self):
        """The (statement, params) of a ?release=v1 page, as PagesRepo emits it."""
        out = []

        def listen(_conn, _cursor, statement, params, _context, many):
            if not many and "release_name" in statement and statement.lstrip().upper().startswith("SELECT"):
                out.append((statement, params))
        event.listen(self.store.engine, "before_cursor_execute", listen)
        try:
            with self.store.read() as tx:
                page = tx.pages.tickets(self.pid, TicketFilters(release="v1"), "number", None, 50, decorate=())
        finally:
            event.remove(self.store.engine, "before_cursor_execute", listen)
        self.assertEqual([r["number"] for r in page["items"]], [1, 8, 15, 22, 29])
        self.assertEqual(len(out), 1, out)
        return out[0]

    def test_the_predicate_is_sql_text_not_a_bound_value(self):
        statement, params = self.release_page()
        self.assertIn("tickets.release_name != ''", statement)
        self.assertNotIn("", [v for v in (params.values() if isinstance(params, dict) else params)
                              if isinstance(v, str)])
        if not PG:
            plan = Plans.plan(self, statement, params)
            self.assertRegex(plan, rf"SEARCH tickets USING INDEX {self.INDEX} \(project_id=\? AND release_name=\?\)",
                             plan)

    @harness.postgres_only("psycopg's prepared statements and Postgres's generic plans (TKT-182)")
    def test_the_prepared_statement_keeps_the_partial_index(self):
        """Run the page's statement 8 times on one connection, as the pooled server does: psycopg prepares it after
        5 runs. force_generic_plan makes the server plan it once for any parameters (what plan_cache_mode=auto
        settles on after 5 custom plans when the generic one costs no more), so the plan can use the partial index
        only if the predicate in the statement proves it applies whatever the parameters are."""
        statement, params = self.release_page()
        names = list(dict.fromkeys(re.findall(r"%\((\w+)\)s", statement)))
        converted = re.sub(r"%\((\w+)\)s", lambda m: f"${names.index(m.group(1)) + 1}", statement).replace("%%", "%")

        def literal(v):
            return str(v) if isinstance(v, int) else "'" + str(v).replace("'", "''") + "'"
        with self.store.engine.connect() as conn:
            for setting in ("plan_cache_mode = force_generic_plan", "enable_seqscan = off"):
                conn.exec_driver_sql(f"SET {setting}")
            for _ in range(8):
                self.assertEqual(len(conn.exec_driver_sql(statement, params).all()), 5)
            prepared = conn.exec_driver_sql(
                "SELECT name, generic_plans FROM pg_prepared_statements WHERE NOT from_sql AND statement = %(s)s",
                {"s": converted}).all()
            self.assertEqual(len(prepared), 1, f"psycopg did not prepare it:\n{converted}")
            name, generic = prepared[0]
            self.assertGreaterEqual(generic, 1)
            args = ", ".join(literal(params[n]) for n in names)
            plan = "\n".join(r[0] for r in conn.exec_driver_sql(f"EXPLAIN EXECUTE {name}({args})").all())
            conn.rollback()
        self.assertIn(self.INDEX, plan, plan)
        self.assertNotRegex(plan, r"Seq Scan on tickets\b", plan)


del StoreCase  # imported as a base class; its own module runs it
