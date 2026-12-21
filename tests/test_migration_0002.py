"""Revision 0002_portable (TKT-119; ADR-0010 §3, §11, Appendix A.1; TKT-142 part 2).

- seeded upgrade (A.1): an empty DB at 0001, seeded through the frozen 0001 tables, upgraded to 0002: counts kept,
  labels in order with every edge case, the irregular values kept in history, parent history as keys,
  status_since equal to the history-derived value, a dangling or NULL workflow_id remapped to Default
- every committed legacy fixture: adopted, stamped and upgraded; structurally equal to a fresh head; the same
  checks on its data; compare_metadata clean (no whitelist); FK list, no triggers, foreign_keys=1
- API output on the fixtures: what the pre-0002 queries returned on the 0001 data equals what the server returns
  at head, apart from the documented normalisation (collapsed duplicates, malformed -> [])
- each pre-flight refusal: schema "blocked" with the rows named, nothing written, no snapshot
- a failure half-way rolls the whole revision back; a second start does nothing
- the server's write path at head: status_since, parent keys in history, name_key uniqueness, the label filter
"""
import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import quote
from unittest import mock

from harness import ROOT, Server, assert_safe, load_server_module

sys.path.insert(0, str(ROOT))
try:
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import create_engine, insert
    from sqlalchemy.pool import NullPool

    from lesto.storage import baseline, runner, schema, verify
    from lesto.storage.migrations.config import compare_type, include_object_for, make_config
    HAVE_SQLALCHEMY = True
except ImportError:
    HAVE_SQLALCHEMY = False

FIXTURES = ROOT / "tests" / "fixtures" / "legacy"
FIXTURE_NAMES = ("pre_tkt12.db", "pre_tkt18.db", "pre_workflow_id.db", "pre_tkt35.db", "ticketing.db",
                 "extra_index.db")
HEAD = "0006_accounts"
NEEDS = unittest.skipUnless(HAVE_SQLALCHEMY, "SQLAlchemy/Alembic not importable: run bin/setup (TKT-136)")
TABLES = ("projects", "workflows", "workflow_access", "tickets", "comments", "links", "releases", "history")
T = "2026-11-0{}T0{}:00:00Z".format


def revision_module():
    """The 0002 revision module, loaded from its file the way Alembic does (its name starts with a digit)."""
    import importlib.util
    path = ROOT / "lesto" / "storage" / "migrations" / "versions" / "0002_portable.py"
    spec = importlib.util.spec_from_file_location("rev_0002_portable", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ro(path):
    return contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True))


def query(path, sql, params=()):
    with ro(path) as conn:
        return conn.execute(sql, params).fetchall()


def run(path, *statements, fk=True):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA foreign_keys = {'ON' if fk else 'OFF'}")
        with conn:
            for s in statements:
                conn.execute(*s) if isinstance(s, tuple) else conn.execute(s)


def describe(path):
    with ro(path) as conn:
        return verify.describe(conn)


def dump(path):
    """Every row of every table, for "nothing changed" checks."""
    with ro(path) as conn:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {n: conn.execute(f'SELECT * FROM "{n}" ORDER BY rowid').fetchall() for n in names}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def legacy_view(path):
    """What the pre-0002 code saw, read with its own queries from a DB at 0001."""
    with ro(path) as conn:
        conn.row_factory = sqlite3.Row
        tickets = {r["id"]: dict(r) for r in conn.execute(
            "SELECT t.*, p.key pkey FROM tickets t JOIN projects p ON p.id = t.project_id")}
        since = {r[0]: r[1] for r in conn.execute(  # today's status_since_map, over every project
            "SELECT h.ticket_id, MAX(h.created_at) FROM history h WHERE h.field IN ('status', 'created') "
            "GROUP BY h.ticket_id")}
        keys = {tid: f"{t['pkey']}-{t['number']}" for tid, t in tickets.items()}
        counts = {n: conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0] for n in TABLES}
        history = [dict(r) for r in conn.execute("SELECT * FROM history ORDER BY id")]
        projects = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM projects")}
        workflows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM workflows")}
    for tid, t in tickets.items():
        t["status_since"] = since.get(tid) or t["created_at"]
    return {"tickets": tickets, "keys": keys, "counts": counts, "history": history, "projects": projects,
            "workflows": workflows}


def old_parent_value(view, v):
    """The activity feed's parent value before 0002: the current holder of a stored row id."""
    if v in (None, "None", ""):
        return None
    return view["keys"].get(int(v))


@NEEDS
class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="m0002-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.rev = revision_module()

    def path(self, name):
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def at_0001(self, name="db/at0001.db"):
        p = self.path(name)
        command.upgrade(make_config(url=f"sqlite:///{p}", stdout=io.StringIO()), "0001_baseline")
        return p

    def fixture_at_0001(self, name, dest):
        """A legacy fixture copy, prepared, verified and stamped (what startup does before upgrading)."""
        p = self.path(dest)
        shutil.copyfile(FIXTURES / name, p)
        result = runner.prepare_legacy(p)
        self.assertTrue(result.ok, result.summary())
        runner.stamp(p, baseline.REVISION)
        return p

    def migrate(self, p, **kw):
        logs, snaps = [], []
        state = runner.ensure_schema(p, log=logs.append, snapshot=snaps.append, **kw)
        return state, logs, snaps

    def fresh_head(self):
        p = self.path("fresh/head.db")
        command.upgrade(make_config(url=f"sqlite:///{p}", stdout=io.StringIO()), "head")
        return p

    def check_data(self, before, p, now_after):
        """The data checks shared by the seeded test and the fixtures."""
        # counts: everything kept; history gains one row per irregular labels value
        irregular = {tid for tid, t in before["tickets"].items() if self.rev.normalise_labels(t["labels"])[1]}
        after_counts = {n: query(p, f"SELECT COUNT(*) FROM {n}")[0][0] for n in TABLES}
        want = dict(before["counts"], history=before["counts"]["history"] + len(irregular))
        self.assertEqual(after_counts, want)
        # labels: order kept, per-ticket duplicates collapse to the first spelling, spellings across tickets kept
        for tid, t in before["tickets"].items():
            expected, _ = self.rev.normalise_labels(t["labels"])
            rows = query(p, "SELECT label, label_key, ordinal, project_id FROM ticket_labels WHERE ticket_id=? "
                            "ORDER BY ordinal", (tid,))
            self.assertEqual([r[0] for r in rows], expected, t["labels"])
            self.assertEqual([r[1] for r in rows], [x.lower() for x in expected])
            self.assertEqual([r[2] for r in rows], list(range(len(expected))))
            self.assertTrue(all(r[3] == t["project_id"] for r in rows))
        # irregular values: the raw text is in a history row by the actor "migration"
        notes = query(p, "SELECT ticket_id, old_value, new_value FROM history WHERE actor='migration' "
                         "AND field='labels' ORDER BY ticket_id")
        self.assertEqual([n[0] for n in notes], sorted(irregular))
        for tid, old, new in notes:
            self.assertEqual(old, before["tickets"][tid]["labels"])
            self.assertEqual(json.loads(new), self.rev.normalise_labels(old)[0])
        # status_since equals the history-derived value (decision 7)
        got = dict(query(p, "SELECT id, status_since FROM tickets"))
        self.assertEqual(got, {tid: t["status_since"] for tid, t in before["tickets"].items()})
        # parent history: digit strings became the key of the ticket holding that id; the rest is unchanged
        after_hist = {r[0]: r[1:] for r in query(p, "SELECT id, old_value, new_value FROM history")}
        for h in before["history"]:
            got = after_hist[h["id"]]
            if h["field"] != "parent_id":
                self.assertEqual(got, (h["old_value"], h["new_value"]))
                continue
            for old, new in zip((h["old_value"], h["new_value"]), got):
                if old is not None and old.isdigit():
                    holder = before["tickets"].get(int(old))  # only a ticket that existed then (rowid reuse)
                    want = before["keys"][int(old)] if holder and holder["created_at"] <= h["created_at"] else old
                    self.assertEqual(new, want)
                else:
                    self.assertEqual(new, old)
        # workflows: name_key, the TKT-142 text; projects: none without a workflow
        for wid, name, key, desc, builtin in query(p, "SELECT id, name, name_key, description, builtin FROM workflows"):
            self.assertEqual(key, name.lower())
            if builtin:
                self.assertEqual(desc, "The standard ticket life.")
            else:
                self.assertEqual(desc, before["workflows"][wid]["description"])
        self.assertEqual(query(p, "SELECT COUNT(*) FROM projects WHERE workflow_id NOT IN "
                                  "(SELECT id FROM workflows)"), [(0,)])
        self.assertEqual(query(p, "PRAGMA foreign_key_check"), [])
        self.assertEqual(query(p, "PRAGMA integrity_check"), [("ok",)])

    def check_structure(self, p):
        self.assertEqual(describe(p), describe(self.fresh_head()))
        self.assertEqual(describe(p)["triggers"], [])
        self.assertEqual(describe(p)["views"], [])
        engine = create_engine(f"sqlite:///{p}", poolclass=NullPool)
        try:
            with engine.connect() as conn:
                ctx = MigrationContext.configure(conn, opts={
                    "compare_type": compare_type, "include_object": include_object_for(conn.dialect.name)})
                self.assertEqual(compare_metadata(ctx, schema.metadata), [], "the whitelist is empty at head")
        finally:
            engine.dispose()


class SeededUpgrade(Case):
    """A.1: upgrade an empty DB to R-1, seed it through a frozen copy of R-1's tables, upgrade to R."""

    LABELS = {  # ticket id: raw labels text
        1: '["Bug","ui"]',
        2: '["bug","Bug","x"]',              # per-ticket duplicate: the first spelling stays
        3: "[]",
        4: "not json",                       # malformed
        5: '{"a": 1}',                       # valid JSON, not an array
        6: '["release, notes","Ops"]',       # a comma inside a label
        7: '[1, true, null, " pad ", "", {"x": 1}]',
        8: '["ÄRGER","ärger","Ärger"]',      # Unicode case folding (Python, not SQLite's ASCII NOCASE)
        9: "",
        10: '["Later"]',
        11: '["later"]',                     # another ticket, another spelling: kept as it is
    }

    def seed(self, p):
        m = baseline.frozen_metadata()
        t = m.tables
        engine = create_engine(f"sqlite:///{p}", poolclass=NullPool)
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql("PRAGMA foreign_keys = OFF")  # the dangling workflow_id is the point
                default = conn.exec_driver_sql("SELECT id FROM workflows WHERE builtin=1").scalar()
                conn.execute(insert(t["workflows"]), [dict(
                    id=50, name="Kanban", description="Three columns.", statuses=[{"id": "todo"}],
                    visibility="selected", builtin=False, created_at=T(1, 1), updated_at=T(1, 1))])
                conn.execute(insert(t["projects"]), [
                    dict(id=1, key="DEMO", name="Demo", created_at=T(1, 1), updated_at=T(1, 2), workflow_id=default),
                    dict(id=2, key="OPS", name="Ops", created_at=T(1, 1), updated_at=T(1, 2), workflow_id=50),
                    dict(id=3, key="GHOST", name="Ghost", created_at=T(1, 1), updated_at=T(1, 2), workflow_id=999),
                    dict(id=4, key="NUL", name="Null", created_at=T(1, 1), updated_at=T(1, 2), workflow_id=None)])
                conn.execute(insert(t["workflow_access"]), [dict(workflow_id=50, project_id=2)])
                rows = []
                for tid, raw in self.LABELS.items():
                    pid = 1 if tid <= 6 or tid >= 10 else (2 if tid == 7 else 3)
                    rows.append(dict(id=tid, project_id=pid, number=tid, title=f"t{tid}", status="backlog",
                                     labels=raw, parent_id=1 if tid == 3 else None, position=float(tid),
                                     created_at=T(2, tid % 10), updated_at=T(2, tid % 10)))
                conn.execute(insert(t["tickets"]), rows)
                h = lambda tid, field, old, new, at: dict(ticket_id=tid, field=field, old_value=old,  # noqa: E731
                                                          new_value=new, actor="a", created_at=at)
                conn.execute(insert(t["history"]), [
                    *[h(r["id"], "created", None, "backlog", r["created_at"]) for r in rows if r["id"] != 9],
                    h(1, "status", "backlog", "done", T(5, 1)),  # 9 has no history at all
                    h(1, "status", "done", "backlog", T(4, 1)),
                    h(2, "title", "a", "b", T(9, 9)),
                    h(3, "parent_id", "None", "1", T(3, 1)),
                    h(3, "parent_id", "1", "777", T(3, 2)),
                    h(3, "parent_id", None, "2", T(3, 3))])
                conn.execute(insert(t["comments"]), [dict(ticket_id=1, author="a", body="hi", created_at=T(3, 1))])
                conn.execute(insert(t["links"]), [dict(blocker_id=1, blocked_id=2, created_at=T(3, 1))])
                conn.execute(insert(t["releases"]), [dict(project_id=1, name="v1", created_at=T(3, 1))])
        finally:
            engine.dispose()

    def test_seeded_upgrade(self):
        p = self.at_0001()
        self.seed(p)
        before = legacy_view(p)
        self.assertEqual(runner.preflight(p, runner.pending_scripts(baseline.REVISION, HEAD)), [])
        state, logs, snaps = self.migrate(p)
        self.assertEqual((state.state, state.revision), ("current", HEAD), logs)
        self.assertEqual(snaps, [baseline.REVISION], "one pre-migrate snapshot, from 0001")
        self.check_data(before, p, None)
        self.check_structure(p)
        # the specific edge cases, spelled out
        labels = lambda tid: [r[0] for r in query(p, "SELECT label FROM ticket_labels WHERE ticket_id=? "  # noqa: E731
                                                    "ORDER BY ordinal", (tid,))]
        self.assertEqual(labels(2), ["bug", "x"])
        self.assertEqual(labels(6), ["release, notes", "Ops"])
        self.assertEqual(labels(7), ["1", "True", "pad"])
        self.assertEqual(labels(8), ["ÄRGER"])
        self.assertEqual((labels(10), labels(11)), (["Later"], ["later"]))
        self.assertEqual([labels(i) for i in (3, 4, 5, 9)], [[], [], [], []])
        self.assertEqual(sorted(r[0] for r in query(p, "SELECT ticket_id FROM history WHERE actor='migration'")),
                         [2, 4, 5, 7, 8, 9])
        self.assertEqual(query(p, "SELECT old_value, new_value FROM history WHERE field='parent_id' ORDER BY id"),
                         [("None", "DEMO-1"), ("DEMO-1", "777"), (None, "DEMO-2")])
        self.assertEqual(dict(query(p, "SELECT key, workflow_id FROM projects")),
                         {"DEMO": 1, "OPS": 50, "GHOST": 1, "NUL": 1})
        self.assertEqual(query(p, "SELECT status_since FROM tickets WHERE id IN (1, 9) ORDER BY id"),
                         [(T(5, 1),), (T(2, 9),)])  # the latest status row (not the last id); no history: created_at
        joined = "\n".join(logs)
        for needle in ("project GHOST pointed at workflow 999", "project NUL had no workflow",
                       "6 ticket(s) had irregular labels", "3 parent change(s) in history now name ticket keys",
                       "0002_portable: history"):
            self.assertIn(needle, joined)
        self.assertEqual(query(p, "PRAGMA wal_checkpoint"), [(0, 0, 0)], "the WAL was truncated after commit")
        # a second start: nothing to do
        state, logs, snaps = self.migrate(p)
        self.assertEqual((state.state, snaps, logs), ("current", [], []))

    def test_failure_half_way_rolls_everything_back(self):
        p = self.at_0001()
        self.seed(p)
        before, before_shape = dump(p), describe(p)
        real, calls = baseline.frozen_metadata, []

        def failing():
            calls.append(1)
            if len(calls) == 4:  # workflows, projects, workflow_access rebuilt and labels copied: now tickets
                raise RuntimeError("injected failure in the middle of 0002")
            return real()
        with mock.patch.object(baseline, "frozen_metadata", failing), \
                self.assertRaises(runner.MigrationFailed) as cm:
            self.migrate(p)
        self.assertIn("injected failure", str(cm.exception))
        self.assertEqual(query(p, "SELECT version_num FROM alembic_version"), [(baseline.REVISION,)])
        self.assertEqual(describe(p), before_shape)
        self.assertEqual(dump(p), before)
        # and it runs cleanly once the cause is gone
        self.assertEqual(self.migrate(p)[0].state, "current")

    def test_reused_rowid_is_not_rewritten_to_the_new_ticket(self):
        """SQLite reuses the highest rowid after a delete: a parent change recorded for the deleted ticket must not
        become the key of the ticket that took its id later (Rafael's review)."""
        p = self.at_0001()
        ins = ("INSERT INTO tickets(id,project_id,number,title,labels,created_at,updated_at) "
               "VALUES(?,1,?,?,'[]',?,?)")
        hist = "INSERT INTO history(ticket_id,field,old_value,new_value,actor,created_at) VALUES(?,?,?,?,'a',?)"
        run(p, ("INSERT INTO projects(id,key,name,created_at,updated_at,workflow_id,next_number) "
                "VALUES(1,'RU','Reuse',?,?,1,4)", (T(1, 1), T(1, 1))),
            (ins, (1, 1, "child", T(1, 1), T(1, 1))), (ins, (2, 2, "first parent", T(1, 2), T(1, 2))),
            (hist, (1, "parent_id", "None", "2", T(1, 3))),       # parent: the first ticket 2
            ("DELETE FROM tickets WHERE id=2",),                     # gone; the highest rowid is free again
            (ins, (2, 3, "second parent", T(1, 5), T(1, 5))),     # RU-3 reuses rowid 2
            (hist, (1, "parent_id", "2", "2", T(1, 6))))          # written after RU-3 existed
        self.assertEqual(query(p, "SELECT number FROM tickets WHERE id=2"), [(3,)])
        self.assertEqual(self.migrate(p)[0].state, "current")
        self.assertEqual(query(p, "SELECT old_value, new_value FROM history WHERE field='parent_id' ORDER BY id"),
                         [("None", "2"), ("RU-3", "RU-3")])
        d = assert_safe(self.path("srv"))
        mod = load_server_module(d, LESTO_DB=p)
        mod.init_db()
        with mod.STORE.read() as tx:
            feed = [e for e in mod.activity(None, tx, {}, {}) if e["field"] == "parent"]
        self.assertEqual([(e["old"], e["new"]) for e in feed], [("RU-3", "RU-3"), (None, None)])

    def test_downgrade_restores_0001_with_labels(self):
        p = self.at_0001()
        self.seed(p)
        self.migrate(p)
        cfg = make_config(url=f"sqlite:///{p}", stdout=io.StringIO())
        command.downgrade(cfg, baseline.REVISION)
        self.assertEqual(query(p, "SELECT labels FROM tickets WHERE id IN (2, 6, 8) ORDER BY id"),
                         [('["bug", "x"]',), ('["release, notes", "Ops"]',), ('["\\u00c4RGER"]',)])
        self.assertNotIn("ticket_labels", describe(p)["tables"])
        command.upgrade(cfg, "head")
        self.check_structure(p)


class LegacyFixtures(Case):
    def test_every_fixture_upgrades_with_its_data(self):
        for name in FIXTURE_NAMES:
            with self.subTest(fixture=name):
                p = self.fixture_at_0001(name, f"fx/{name}")
                before = legacy_view(p)
                state, logs, snaps = self.migrate(p)
                self.assertEqual(state.state, "current", logs)
                self.assertEqual(snaps, [baseline.REVISION])
                self.check_data(before, p, None)
                self.check_structure(p)  # extra_index.db's user index is gone: the rebuild dropped it
                if name == "extra_index.db":
                    self.assertTrue(any("drops the user-added index user_tickets_assignee" in m for m in logs))

    def test_foreign_keys_at_head(self):
        """A.1: foreign_key_list holds the expected REFERENCES; a fresh server connection has foreign_keys=1."""
        p = self.fresh_head()
        want = {
            "projects": {(("workflow_id",), "workflows", "RESTRICT")},
            "workflow_access": {(("workflow_id",), "workflows", "CASCADE"), (("project_id",), "projects", "CASCADE")},
            "tickets": {(("project_id",), "projects", "CASCADE"), (("parent_id",), "tickets", "SET NULL")},
            "ticket_labels": {(("ticket_id",), "tickets", "CASCADE"), (("project_id",), "projects", "CASCADE")},
            "comments": {(("ticket_id",), "tickets", "CASCADE")},
            "links": {(("blocker_id",), "tickets", "CASCADE"), (("blocked_id",), "tickets", "CASCADE")},
            "releases": {(("project_id",), "projects", "CASCADE")},
            "history": {(("ticket_id",), "tickets", "CASCADE")},
            "workflows": set(),
            # 0004's tables have no foreign keys (events outlive what they describe)
            **{t: set() for t in ("events", "meta", "idempotency_keys", "retired_project_keys")},
            # 0005 (TKT-231): people's rows go with the person or the project; event_seq has no foreign key
            "people": set(),
            "person_aliases": {(("person_id",), "people", "CASCADE")},
            "person_projects": {(("person_id",), "people", "CASCADE"), (("project_id",), "projects", "CASCADE")},
            "notification_log": {(("person_id",), "people", "CASCADE")},
            # 0006 (TKT-242): a token's owner is NO ACTION (users are disabled, never deleted); sessions go with the user
            "users": set(),
            "sessions": {(("user_id",), "users", "CASCADE")},
            "tokens": {(("user_id",), "users", "NO ACTION")},
        }
        got = {t: {(fk[0], fk[1], fk[4]) for fk in d["foreign_keys"]} for t, d in describe(p)["tables"].items()}
        self.assertEqual(got, want)
        d = assert_safe(self.path("srv"))
        mod = load_server_module(d, LESTO_DB=p)
        with contextlib.closing(mod.connect()) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_api_output_is_unchanged_on_the_fixtures(self):
        """What the pre-0002 queries returned on the 0001 data equals what the server returns at head, apart from
        the documented normalisation of irregular labels."""
        for name in ("pre_tkt18.db", "extra_index.db"):
            with self.subTest(fixture=name):
                ref = self.fixture_at_0001(name, f"ref/{name}")
                before = legacy_view(ref)
                srv = Server(dialect="sqlite")  # a SQLite fixture file, served on every run
                self.addCleanup(srv.cleanup)
                shutil.copyfile(FIXTURES / name, srv.db)
                srv.start()
                for key in sorted({t["pkey"] for t in before["tickets"].values()}):
                    board = {t["key"]: t for t in srv.get(f"/api/projects/{key}/tickets")}
                    old = {before["keys"][tid]: t for tid, t in before["tickets"].items() if t["pkey"] == key}
                    self.assertEqual(set(board), set(old))
                    for k, t in old.items():
                        b = board[k]
                        self.assertEqual((b["title"], b["status"], b["type"], b["priority"], b["assignee"]),
                                         (t["title"], t["status"], t["type"], t["priority"], t["assignee"]))
                        self.assertEqual(b["parent"], before["keys"].get(t["parent_id"]))
                        self.assertEqual(b["release"], t.get("release_name") or None)
                        self.assertEqual(b["status_since"], t["status_since"])
                        old_labels, irregular = self.rev.normalise_labels(t["labels"])
                        self.assertEqual(b["labels"], old_labels)
                        if not irregular:
                            self.assertEqual(b["labels"], json.loads(t["labels"]))
                        self.assertEqual(srv.get(f"/api/tickets/{k}")["status_since"], t["status_since"])
                    counts = {}
                    for t in old.values():
                        for label in self.rev.normalise_labels(t["labels"])[0]:
                            counts[label] = counts.get(label, 0) + 1
                    ascii_fold = lambda s: "".join(c.lower() if "A" <= c <= "Z" else c for c in s)  # noqa: E731
                    want = [{"label": k, "count": n} for k, n in
                            sorted(counts.items(), key=lambda kv: (-kv[1], ascii_fold(kv[0]), kv[0]))]
                    self.assertEqual(srv.get(f"/api/projects/{key}/labels"), want)
                    for label in counts:
                        hits = {t["key"] for t in srv.get(f"/api/projects/{key}/tickets?label={quote(label.upper())}")}
                        self.assertEqual(hits, {k for k, t in old.items() if label.lower() in
                                                [x.lower() for x in self.rev.normalise_labels(t["labels"])[0]]})
                feed = srv.get("/api/activity?limit=500")
                parents = [e for e in feed if e["field"] == "parent"]
                old_parents = [h for h in before["history"] if h["field"] == "parent_id"]
                self.assertEqual(sorted((e["old"] or "", e["new"] or "") for e in parents),
                                 sorted((old_parent_value(before, h["old_value"]) or "",
                                         old_parent_value(before, h["new_value"]) or "") for h in old_parents))
                migration = [e for e in feed if e["actor"] == "migration"]
                self.assertEqual(len(feed), len(before["history"]) + before["counts"]["comments"] + len(migration))
                self.assertEqual(srv.get("/api/workflows")[0]["description"], "The standard ticket life.")
                srv.stop()


class Preflight(Case):
    """Each refusal: schema "blocked", the rows named, the file untouched, no snapshot, nothing auto-fixed."""

    def blocked(self, p, *needles, fk=True):
        before = digest(p)
        state, logs, snaps = self.migrate(p)
        self.assertEqual(state.state, "blocked", logs)
        self.assertEqual(state.revision, baseline.REVISION)
        self.assertEqual(snaps, [], "the pre-flight runs before the snapshot")
        for needle in needles:
            self.assertIn(needle, state.reason)
        self.assertEqual(digest(p), before, "a refused database is not written")
        return state

    def db(self):
        p = self.at_0001()
        run(p, ("INSERT INTO projects(key,name,created_at,updated_at,workflow_id) VALUES('PF','pf',?,?,1)",
                (T(1, 1), T(1, 1))),
            ("INSERT INTO tickets(project_id,number,title,labels,created_at,updated_at) VALUES(1,1,'t','[]',?,?)",
             (T(1, 1), T(1, 1))))
        return p

    def test_clean_database_passes(self):
        p = self.db()
        with ro(p) as conn:
            self.assertEqual(self.rev.preflight(conn), [])

    def test_view_or_trigger(self):
        p = self.db()
        run(p, "CREATE VIEW open_tickets AS SELECT * FROM tickets",
            "CREATE TRIGGER touch AFTER UPDATE ON tickets BEGIN SELECT 1; END")
        self.blocked(p, "0002_portable: views or triggers", "trigger touch", "view open_tickets")

    def test_workflow_names_that_fold_together(self):
        p = self.db()  # NOCASE let these in (ASCII only); Python's str.lower() folds them
        run(p, *[("INSERT INTO workflows(name,statuses,created_at,updated_at) VALUES(?,'[]',?,?)", (n, T(1, 1), T(1, 1)))
                 for n in ("Ärger", "ärger")])
        self.blocked(p, "workflow names that differ only in case", "'Ärger'", "'ärger'")

    def test_project_key_not_upper_case(self):
        p = self.db()
        run(p, ("INSERT INTO projects(key,name,created_at,updated_at,workflow_id) VALUES('pf','x',?,?,1)",
                (T(1, 1), T(1, 1))))
        self.blocked(p, "project keys that aren't upper case: id 2 'pf'",
                     "project keys that differ only in case: id 1 'PF' / id 2 'pf'")

    def test_timestamps(self):
        p = self.db()
        run(p, "UPDATE tickets SET updated_at='2026-11-03 08:00:00'",
            "INSERT INTO comments(ticket_id,body,created_at) VALUES(1,'x','2026-11-03T08:00:00.123456Z')",
            "INSERT INTO comments(ticket_id,body,created_at) VALUES(1,'y',20261103)")
        self.blocked(p, "tickets.updated_at values that aren't YYYY-MM-DDTHH:MM:SSZ: id 1 '2026-11-03 08:00:00'",
                     "comments.created_at", "'2026-11-03T08:00:00.123456Z'", "20261103")

    def test_many_bad_rows_are_counted(self):
        p = self.db()
        run(p, *[f"INSERT INTO comments(ticket_id,body,created_at) VALUES(1,'x','bad{i}')" for i in range(8)])
        self.blocked(p, "and 3 more")

    def test_closed_sets_and_builtin(self):
        p = self.db()
        run(p, "UPDATE workflows SET visibility='everyone' WHERE builtin=1",
            ("INSERT INTO workflows(name,statuses,builtin,created_at,updated_at) VALUES('Second','oops',1,?,?)",
             (T(1, 1), T(1, 1))))
        self.blocked(p, "workflows.visibility outside all/selected: id 1 'everyone'",
                     "expected exactly one built-in workflow, found 2", "workflows.statuses that isn't a JSON array")

    def test_foreign_key_violation(self):
        p = self.db()
        run(p, ("INSERT INTO comments(ticket_id,body,created_at) VALUES(999,'orphan',?)", (T(1, 1),)), fk=False)
        self.blocked(p, "rows that break a foreign key: comments rowid 1 -> tickets")

    def test_blocked_over_http(self):
        """The server stays up: health says blocked with the reason, everything else answers 503."""
        srv = Server(dialect="sqlite", extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0"})  # a SQLite fixture file
        self.addCleanup(srv.cleanup)
        shutil.copyfile(FIXTURES / "pre_tkt35.db", srv.db)
        run(srv.db, "CREATE VIEW v AS SELECT 1")
        proc = srv.spawn()
        self.addCleanup(lambda: (proc.terminate(), proc.wait(timeout=15)))
        health, deadline = None, time.time() + 30
        while time.time() < deadline and proc.poll() is None:
            try:
                health = srv.request("GET", "/api/health")[1]
            except OSError:
                health = None
            if health and health["database"]["schema"] == "blocked":
                break
            time.sleep(0.1)
        self.assertEqual(health["database"]["schema"], "blocked", srv.log())
        self.assertIn("view v", health["database"]["schema_reason"])
        self.assertEqual(health["database"]["schema_revision"], baseline.REVISION)
        self.assertEqual(srv.request("GET", "/api/projects")[0], 503)
        self.assertEqual(list(srv.dir.glob("backups/lesto-premigrate-*")), [])
        self.assertIsNone(proc.poll(), "it stays up")


@NEEDS
class WritePathAtHead(unittest.TestCase):
    """The server's data access on the 0002 shape (TKT-118 moves it into repositories)."""

    def setUp(self):
        self.srv = Server()
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.srv.ok("POST", "/api/projects", {"key": "WP", "name": "Write path"})

    def test_status_since_and_parent_history(self):
        a = self.srv.ok("POST", "/api/projects/WP/tickets", {"title": "a", "labels": ["One", "two"]})
        b = self.srv.ok("POST", "/api/projects/WP/tickets", {"title": "b", "parent": "WP-1"})
        column = ("to_char(status_since AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')"
                  if self.srv.dialect == "postgresql" else "status_since")  # the stored text, on either dialect
        since = lambda n: self.srv.sql(f"SELECT {column} FROM tickets WHERE number=?", (n,))[0][0]  # noqa: E731
        self.assertEqual((since(1), since(2)), (a["created_at"], b["created_at"]))
        time.sleep(1.1)
        moved = self.srv.ok("PATCH", "/api/tickets/WP-2", {"status": "in_progress", "parent": None, "actor": "x"})
        self.assertGreater(since(2), b["created_at"])
        self.assertEqual(since(2), moved["history"][-1]["created_at"])  # the column, written with the change
        board = {t["key"]: t for t in self.srv.get("/api/projects/WP/tickets")}
        self.assertEqual(board["WP-2"]["status_since"], since(2))
        self.assertEqual(self.srv.get("/api/tickets/WP-2")["status_since"], since(2))  # the history-derived one
        parent = [h for h in moved["history"] if h["field"] == "parent_id"]
        self.assertEqual([(h["old_value"], h["new_value"]) for h in parent], [("WP-1", "None")])
        self.srv.ok("PATCH", "/api/tickets/WP-2", {"parent": "WP-1"})
        feed = [e for e in self.srv.get("/api/activity?project=WP") if e["field"] == "parent"]
        self.assertEqual([(e["old"], e["new"]) for e in feed], [(None, "WP-1"), ("WP-1", None)])
        self.assertEqual(self.srv.get("/api/projects/WP/tickets?label=ONE")[0]["key"], "WP-1")
        self.assertEqual(self.srv.get("/api/tickets/WP-1")["labels"], ["One", "two"])
        self.srv.request("DELETE", "/api/tickets/WP-1")
        self.assertEqual(self.srv.get("/api/projects/WP/labels"), [])  # ON DELETE CASCADE

    def test_workflow_names_fold_with_python_lower(self):
        statuses = [{"label": "To Do", "kind": "waiting"}, {"label": "Done", "kind": "finished"}]
        self.srv.ok("POST", "/api/workflows", {"name": "Ärger", "statuses": statuses})
        status, _ = self.srv.request("POST", "/api/workflows", {"name": "ärger", "statuses": statuses})
        self.assertEqual(status, 409)
        self.assertEqual(self.srv.sql("SELECT name_key FROM workflows ORDER BY id"), [("default",), ("ärger",)])


if __name__ == "__main__":
    unittest.main()
