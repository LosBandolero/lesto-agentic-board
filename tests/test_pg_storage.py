"""The data layer on PostgreSQL (TKT-138; ADR-0010 §3, §6, §11, A.3): the repositories on both dialects, the
Postgres transaction statements (lesto/storage/pg.py) and revision 0003's pg_trgm search indexes.

RepositoryParity runs on the run's dialect (SQLite, or Postgres with LESTO_TEST_DATABASE_URL) and asserts the
same values on both, so the legacy API can't tell them apart: timestamp text, statuses, ordering, search,
insert-ignore, identities, labels. Where the dialects differ by design, the test names the difference.

The Postgres Store here is built by store_for() with a test engine (NullPool) whose begin hook calls
pg.begin_write()/pg.begin_read(): the interface TKT-121's engine wires the same way (RealEngine checks that engine
itself: engine.make_engine with its QueuePool and hooks).
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import harness
from harness import ROOT, postgres_only

sys.path.insert(0, str(ROOT))
from alembic import command  # noqa: E402
from sqlalchemy import create_engine, event, insert, inspect, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from lesto.storage import baseline, frozen_0002, pg, schema  # noqa: E402
from lesto.storage import engine as engines  # noqa: E402
from lesto.storage.migrations.config import make_config  # noqa: E402
from lesto.storage.repos import labels as label_store  # noqa: E402
from lesto.storage.repos._base import like_pattern  # noqa: E402
from lesto.storage.store import RequestContext, Store  # noqa: E402

TS = "2026-11-11T10:00:00Z"
CTX = RequestContext(agent="tester")


def postgres_engine(url, **kw):
    """A test engine with the TKT-138 transaction statements in its begin hook (TKT-121 builds the real one)."""
    engine = create_engine(url, poolclass=NullPool, hide_parameters=True, **kw)
    with engine.connect() as conn:
        keys = pg.lock_keys(conn)

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        if conn.get_execution_options().get(engines.WRITE_OPTION):
            pg.begin_write(conn, keys["write"])
        else:
            pg.begin_read(conn)

    engine.lesto_lock_keys = keys
    return engine


class Database:
    """A database at a revision on the run's dialect: a temp SQLite file, or a Postgres database of its own."""

    def __init__(self, case, target="head", empty=False):
        self.dialect = harness.DIALECT
        if self.dialect == "postgresql":
            self.pg = harness.postgres()
            self.name = self.pg.empty() if empty or target != "head" else self.pg.clone()
            case.addCleanup(self.pg.drop, self.name)
            self.url = self.pg.url_for(self.name).render_as_string(hide_password=False)
        else:
            d = Path(tempfile.mkdtemp(prefix="lesto-test-"))
            case.addCleanup(shutil.rmtree, d, True)
            self.path = harness.assert_safe(d / "lesto.db")
            self.url = f"sqlite:///{self.path}"
        if self.dialect == "sqlite" or empty or target != "head":
            if not empty:
                self.upgrade(target)

    def upgrade(self, target="head"):
        command.upgrade(make_config(url=self.url, stdout=io.StringIO()), target)

    def downgrade(self, target):
        command.downgrade(make_config(url=self.url, stdout=io.StringIO()), target)

    def engine(self, case, **kw):
        engine = postgres_engine(self.url, **kw) if self.dialect == "postgresql" else engines.sqlite_engine(self.path)
        case.addCleanup(engine.dispose)
        return engine

    def store(self, case, **kw):
        return Store(self.engine(case, **kw))

    def plain_engine(self, case):
        engine = create_engine(self.url, poolclass=NullPool)
        case.addCleanup(engine.dispose)
        return engine


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.db = Database(self)
        self.store = self.db.store(self)

    def project(self, key="TP", name="Test", ts=TS):
        with self.store.write(CTX) as tx:
            return tx.projects.create(key, name, "", "", ts, tx.workflows.builtin()["id"])

    def ticket(self, pid, number, title=None, labels="[]", status="backlog", description="", ts=TS):
        with self.store.write(CTX) as tx:
            return tx.tickets.create(pid, number, title or f"t{number}", description, status, "task", "medium", "",
                                     labels, None, float(number), "tester", ts)


class RepositoryParity(StoreCase):
    def test_timestamps_read_as_the_legacy_text(self):
        pid = self.project(ts="2026-11-11T12:00:00.750+02:00")  # bound through UtcTimestamp: UTC, whole seconds
        tid = self.ticket(pid, 1, ts="2026-11-11T10:00:01Z")
        with self.store.write(CTX) as tx:
            tx.tickets.update(tid, {"status": "done", "updated_at": "2026-11-11T10:00:02Z"})
            tx.comments.add(tid, "a", "hi", "2026-11-11T10:00:03Z")
            tx.comments.add(tid, "a", "again", "2026-11-11T10:00:04Z")
            tx.releases.register(pid, "v1", "a", "2026-11-11T10:00:05Z")
            tx.history.add(tid, "status", "backlog", "done", "a", "2026-11-11T10:00:02Z")
        with self.store.read() as tx:
            p, t = tx.projects.get_by_id(pid), tx.tickets.get_by_id(tid)
            self.assertEqual((p["created_at"], p["updated_at"]), ("2026-11-11T10:00:00Z",) * 2)
            self.assertEqual((t["created_at"], t["updated_at"]), ("2026-11-11T10:00:01Z", "2026-11-11T10:00:02Z"))
            self.assertEqual(tx.tickets.status_since(pid), {tid: "2026-11-11T10:00:02Z"})
            self.assertEqual(tx.comments.stats(pid), {tid: (2, "2026-11-11T10:00:04Z")})
            self.assertEqual([c["created_at"] for c in tx.comments.list(tid)],
                             ["2026-11-11T10:00:03Z", "2026-11-11T10:00:04Z"])
            self.assertEqual([r["created_at"] for r in tx.releases.list(pid, "released")], ["2026-11-11T10:00:05Z"])
            self.assertEqual([h["created_at"] for h in tx.history.list(tid)], ["2026-11-11T10:00:02Z"])
            for value in (p["created_at"], t["created_at"]):
                self.assertIs(type(value), str)

    def test_since_binds_timestamps_and_compares_other_text_as_the_legacy_text(self):
        pid = self.project()
        tid = self.ticket(pid, 1)
        with self.store.write(CTX) as tx:
            tx.history.add(tid, "status", "a", "b", "x", "2026-11-11T10:00:05Z")
        with self.store.read() as tx:
            def n(since, legacy=False):
                return len(tx.history.recent(since=since, legacy_since=legacy))
            self.assertEqual(n("2026-11-11T10:00:04Z"), 1)
            self.assertEqual(n("2026-11-11T12:00:04+02:00"), 1)
            self.assertEqual(n("2026-11-11T10:00:05.900Z"), 0)
            # TKT-145: only the legacy /api/activity compares other text, as the stored text (utc_text)
            self.assertEqual(n("2026-11-11", True), 1, "a date is not a timestamp: text order, as the legacy API had")
            self.assertEqual(n("2026-11-12", True), 0)
            self.assertEqual(n("garbage", True), 0, "never a 500")
            self.assertEqual(len(tx.comments.recent(since="2026-11-11", legacy_since=True)), 0)
        for since in ("2026-11-11", "garbage"):
            with self.assertRaises(ValueError), self.store.read() as tx:
                tx.history.recent(since=since)

    def test_statuses_and_booleans(self):
        with self.store.read() as tx:
            wf = tx.workflows.get_by_name("default")
            self.assertIs(type(wf["statuses"]), str)
            self.assertEqual(json.loads(wf["statuses"]), baseline.DEFAULT_STATUSES)  # values; JSONB may reorder keys
            self.assertIs(wf["builtin"], True)
        pid = self.project()
        with self.store.read() as tx:
            self.assertIs(tx.projects.get_by_id(pid)["archived"], False)

    def test_rows_are_plain_dicts_in_legacy_column_order(self):
        from lesto.storage.repos.projects import COLUMNS as PROJECT_COLUMNS
        from lesto.storage.repos.tickets import COLUMNS
        pid = self.project()
        tid = self.ticket(pid, 1, labels='["a", "B"]')
        with self.store.read() as tx:
            p, t = tx.projects.get_by_id(pid), tx.tickets.get_by_id(tid)
        self.assertEqual((type(p), type(t)), (dict, dict))
        self.assertEqual(list(p), list(PROJECT_COLUMNS))
        self.assertEqual(list(t), list(COLUMNS))
        self.assertEqual(t["labels"], '["a", "B"]')

    def test_text_orders_by_code_point_whatever_the_locale(self):
        for i, name in enumerate(("beta", "Zeta", "Émile", "alpha", "_x", "Alpha")):
            self.project(f"P{i}", name)
        with self.store.read() as tx:
            names = [p["name"] for p in tx.projects.list()]
            keys = [p["key"] for p in tx.projects.list_by_key()]
        self.assertEqual(names, sorted(names))  # Python's str order is code point order, like SQLite BINARY
        self.assertEqual(names, ["Alpha", "Zeta", "_x", "alpha", "beta", "Émile"])
        self.assertEqual(keys, sorted(keys))

    def test_status_counts_are_ordered(self):
        pid = self.project()
        for n, status in enumerate(("in_progress", "backlog", "done", "backlog", "Zz"), 1):
            self.ticket(pid, n, status=status)
        with self.store.read() as tx:
            self.assertEqual(tx.tickets.status_counts(pid), [("Zz", 1), ("backlog", 2), ("done", 1),
                                                             ("in_progress", 1)])

    def test_search_is_an_escaped_case_insensitive_substring(self):
        pid = self.project()
        titles = ["Login page", "the LOGIN flow", "100% done", "snake_case name", "back\\slash", "plain",
                  "Ärger im Büro", "1000 done"]
        for n, title in enumerate(titles, 1):
            self.ticket(pid, n, title=title, description="needle in a haystack" if n == 6 else "")
        with self.store.read() as tx:
            def q(term):
                return [t["title"] for t in tx.tickets.list(pid, q=term)]
            self.assertEqual(q("login"), ["Login page", "the LOGIN flow"])
            self.assertEqual(q("%"), ["100% done"], "% is literal")
            self.assertEqual(q("0% d"), ["100% done"])
            self.assertEqual(q("_"), ["snake_case name"], "_ is literal")
            self.assertEqual(q("e_c"), ["snake_case name"])
            self.assertEqual(q("\\"), ["back\\slash"], "the escape character is literal too")
            self.assertEqual(q("NEEDLE"), ["plain"], "the description is searched")
            self.assertEqual(q("büro"), ["Ärger im Büro"])  # same case: both
            # Documented difference (ADR-0010 §3): SQLite's LIKE folds ASCII only, Postgres ILIKE folds Unicode.
            self.assertEqual(q("ärger"), ["Ärger im Büro"] if harness.DIALECT == "postgresql" else [])
            self.assertEqual(q("nothing"), [])
        self.assertEqual(like_pattern("a%b_c\\d"), "%a\\%b\\_c\\\\d%")

    def test_insert_ignore_keeps_the_first_row(self):
        pid = self.project()
        with self.store.write(CTX) as tx:
            tx.releases.register(pid, "v1", "a", "2026-01-01T00:00:00Z")
            tx.releases.register(pid, "v1", "b", "2026-02-01T00:00:00Z")
            wid = tx.workflows.create("Flow", "", [{"id": "x", "label": "X", "kind": "waiting"}], TS)
            tx.workflows.grant(wid, [pid])
            tx.workflows.grant(wid, [pid])
        with self.store.read() as tx:
            self.assertEqual(tx.releases.list(pid, "released"),
                             [{"name": "v1", "created_at": "2026-01-01T00:00:00Z", "created_by": "a", "count": 0}])
            self.assertTrue(tx.workflows.has_access(wid, pid))
            self.assertEqual(tx.workflows.access_keys(wid), ["TP"])

    def test_new_ids_come_from_returning_and_follow_the_seeded_rows(self):
        with self.store.read() as tx:
            default = tx.workflows.builtin()["id"]
        with self.store.write(CTX) as tx:
            wid = tx.workflows.create("Second", "", [{"id": "x", "label": "X", "kind": "waiting"}], TS)
        self.assertGreater(wid, default, "the identity is past the seeded Default workflow")
        pids = [self.project(f"K{i}") for i in range(3)]
        tids = [self.ticket(pids[0], n) for n in (1, 2, 3)]
        self.assertEqual(pids, sorted(pids))
        self.assertEqual(len(set(tids)), 3)
        with self.store.write(CTX) as tx:
            tx.tickets.delete(tids[-1])
        self.assertGreater(self.ticket(pids[0], 4), tids[-1] if harness.DIALECT == "postgresql" else 0)

    def test_labels_count_spell_and_filter_the_same(self):
        pid = self.project()
        lists = [["Bug", "ui"], ["bug", "x"], [], ["ZED", "x"], ["zed"], ["Zed"], ["ÄRGER"]]
        ids = [self.ticket(pid, n, labels=label_store.encode(v)) for n, v in enumerate(lists, 1)]
        with self.store.read() as tx:
            self.assertEqual(tx.labels.counts(pid), [
                {"label": "x", "count": 2}, {"label": "Bug", "count": 1}, {"label": "bug", "count": 1},
                {"label": "ui", "count": 1}, {"label": "ZED", "count": 1}, {"label": "Zed", "count": 1},
                {"label": "zed", "count": 1}, {"label": "ÄRGER", "count": 1}])
            self.assertEqual(tx.labels.spellings(pid)["zed"], "ZED")
            self.assertEqual([r["id"] for r in tx.tickets.list(pid, labels=["ZeD", "X"])], [ids[3]])
            self.assertEqual([r["id"] for r in tx.tickets.list(pid, labels=["ärger"])], [ids[6]])
            self.assertEqual([r["number"] for r in tx.labels.tickets_with(pid, "zed")], [5])
            self.assertEqual({r["id"]: r["labels"] for r in tx.tickets.list_by_number(pid)},
                             {tid: label_store.encode(v) for tid, v in zip(ids, lists)})

    def test_blockers_order_by_key(self):
        a, b = self.project("AB"), self.project("A1")
        t = [self.ticket(a, 1), self.ticket(b, 1), self.ticket(a, 2)]
        with self.store.write(CTX) as tx:
            tx.links.replace_blockers(t[2], [t[0], t[1]], TS)
        with self.store.read() as tx:
            self.assertEqual([(x["pk"], x["n"]) for x in tx.links.blockers(t[2])], [("A1", 1), ("AB", 1)])
            self.assertEqual(tx.links.blocks(t[0]), ["AB-2"])


class SeededUpgrade0003(unittest.TestCase):
    """A.1, for revision 0003: seed a 0002 database through frozen_0002's tables, upgrade to 0003, and nothing
    changes but the indexes (Postgres) and the revision."""

    def test_seeded_upgrade_from_0002(self):
        db = Database(self, target="0002_portable")
        t = frozen_0002.frozen_metadata().tables
        engine = db.plain_engine(self)
        with engine.begin() as conn:
            wid = conn.execute(select(t["workflows"].c.id).where(t["workflows"].c.builtin)).scalar()
            conn.execute(insert(t["projects"]), [dict(id=1, key="SU", name="Seed", created_at=TS, updated_at=TS,
                                                      workflow_id=wid)])
            conn.execute(insert(t["tickets"]), [dict(id=n, project_id=1, number=n, title=f"Title {n}",
                                                     description="desc", created_at=TS, updated_at=TS,
                                                     status_since=TS) for n in (1, 2)])
            conn.execute(insert(t["ticket_labels"]), [dict(ticket_id=1, project_id=1, label="Bug", label_key="bug",
                                                           ordinal=0)])

        def snapshot():
            with engine.connect() as conn:
                return {name: conn.execute(select(table).order_by(*table.primary_key.columns)).all()
                        for name, table in t.items()}
        before = snapshot()
        db.upgrade("0003_search_pg_trgm")
        self.assertEqual(snapshot(), before)
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT version_num FROM alembic_version")).scalar(),
                             "0003_search_pg_trgm")
            names = {i["name"] for i in inspect(conn).get_indexes("tickets")}
        trgm = {"ix_tickets_title_trgm", "ix_tickets_description_trgm"}
        self.assertEqual(names & trgm, trgm if harness.DIALECT == "postgresql" else set())
        db.downgrade("0002_portable")
        with engine.connect() as conn:
            self.assertEqual({i["name"] for i in inspect(conn).get_indexes("tickets")} & trgm, set())
        self.assertEqual(snapshot(), before)


@postgres_only("PostgreSQL transactions: READ COMMITTED writes behind the advisory lock, read-only snapshots")
class PostgresTransactions(StoreCase):
    def take_number(self, store, pid, title, hold=0.0, started=None):
        with store.write(CTX) as tx:
            if started is not None:
                started.set()
            n = tx.projects.get_by_id(pid)["next_number"]
            tx.projects.take_number(pid, TS)
            time.sleep(hold)
            return tx.tickets.create(pid, n, title, "", "backlog", "task", "medium", "", "[]", None, 0.0, "t", TS)

    def test_the_writer_that_waited_sees_the_committed_next_number(self):
        """A.3 isolation: two stores (two in-process locks, like two processes) on one database. The second
        writer queues on pg_advisory_xact_lock and then reads the first one's committed next_number."""
        pid = self.project()
        other = self.db.store(self)
        started, results, errors = threading.Event(), {}, []

        def first():
            try:
                results["first"] = self.take_number(self.store, pid, "first", hold=1.0, started=started)
            except Exception as e:  # noqa: BLE001 -- reported below
                errors.append(e)
        thread = threading.Thread(target=first)
        thread.start()
        self.assertTrue(started.wait(10))
        t0 = time.monotonic()
        results["second"] = self.take_number(other, pid, "second")
        waited = time.monotonic() - t0
        thread.join(30)
        self.assertEqual(errors, [])
        self.assertGreater(waited, 0.5, "the second writer waited for the first one's lock")
        with self.store.read() as tx:
            numbers = {t["title"]: t["number"] for t in tx.tickets.list_by_number(pid)}
            self.assertEqual(numbers, {"first": 1, "second": 2})
            self.assertEqual(tx.projects.get_by_id(pid)["next_number"], 3)

    def test_the_lock_is_the_first_statement_and_has_this_databases_key(self):
        seen = []
        event.listen(self.store.engine, "before_cursor_execute",
                     lambda conn, cursor, statement, *a: seen.append(statement))
        pid = self.project()
        self.assertTrue(pid)
        self.assertEqual(seen[0], "SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        self.assertIn("pg_advisory_xact_lock", seen[1])
        keys = self.store.engine.lesto_lock_keys
        self.assertEqual(keys, {p: pg.lock_key(self.db.name, "public", p) for p in ("write", "lease", "migrate")})
        self.assertEqual(len(set(keys.values())), 3)
        with self.store.write(CTX) as tx, self.db.pg.connect(self.db.name) as other:
            tx.projects.touch(pid, TS)
            free = other.execute("SELECT pg_try_advisory_lock(%s)", (keys["write"],)).fetchone()[0]
        self.assertFalse(free, "an open write transaction holds this database's write key")

    def test_reads_are_one_read_only_snapshot(self):
        pid = self.project()
        with self.store.read() as tx:
            before = tx.projects.get_by_id(pid)["name"]
            with self.store.write(CTX) as w:
                w.projects.update(pid, {"name": "renamed", "updated_at": TS})
            self.assertEqual(tx.projects.get_by_id(pid)["name"], before, "REPEATABLE READ: one snapshot")
        with self.assertRaises(DBAPIError) as cm, self.store.read() as tx:
            tx.releases.register(pid, "v1", "a", TS)
        self.assertIn("read-only transaction", str(cm.exception))


@postgres_only("PostgreSQL durability settings and lock keys (ADR-0010 §3, §6)")
class PostgresSettings(unittest.TestCase):
    def setUp(self):
        self.db = Database(self)

    def test_durability_warnings(self):
        with self.db.plain_engine(self).connect() as conn:
            self.assertEqual(pg.durability_warnings(conn), [])
            conn.exec_driver_sql("SET synchronous_commit = off")
            self.assertEqual(pg.durability_warnings(conn), [
                "PostgreSQL synchronous_commit=off: acknowledged writes can be lost in a crash"])
            conn.exec_driver_sql("SET synchronous_commit = local")
            self.assertEqual(pg.durability_warnings(conn), [])

    def test_lock_keys_follow_the_schema(self):
        with self.db.plain_engine(self).connect() as conn:
            public = pg.lock_keys(conn)
            conn.exec_driver_sql("CREATE SCHEMA other")
            conn.exec_driver_sql("SET search_path = other")
            self.assertEqual(pg.session_identity(conn), (self.db.name, "other"))
            self.assertTrue(set(pg.lock_keys(conn).values()).isdisjoint(public.values()))
            conn.rollback()


@postgres_only("the server's PostgreSQL engine (TKT-121): QueuePool, connect and begin hooks")
class RealEngine(unittest.TestCase):
    """engine.make_engine as the server builds it, from a config: the TKT-138 statements in its begin hook, the
    lock keys from its first connection, lock_timeout, and connections returned to a bounded pool."""

    def setUp(self):
        from lesto.storage import dbconfig
        self.db = Database(self)
        url = harness.postgres().dsn(self.db.name)  # a plain postgresql:// URL, as an operator writes it
        config = dbconfig.resolve(lambda k: {"DATABASE_URL": url, "DB_POOL_SIZE": "2"}.get(k), "/nonexistent")
        self.engine = engines.make_engine(config)
        self.addCleanup(self.engine.dispose)
        self.store = Store(self.engine)

    def one(self, tx, sql):
        return tx._connection.exec_driver_sql(sql).scalar()

    def test_hooks_isolation_lock_keys_and_pool(self):
        self.assertEqual(self.engine.url.drivername, "postgresql+psycopg")
        keys = engines.lock_keys(self.engine)
        with self.db.plain_engine(self).connect() as conn:
            self.assertEqual(keys, pg.lock_keys(conn))
        ctx = RequestContext(agent="t")
        with self.store.write(ctx) as tx:
            self.assertEqual(self.one(tx, "SHOW transaction_isolation"), "read committed")
            self.assertEqual(self.one(tx, "SHOW lock_timeout"), "10s")
            held = self.one(tx, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted AND "
                                "pid = pg_backend_pid() AND ((classid::bigint << 32) | objid::bigint) = "
                                f"{keys['write']}")
            self.assertEqual(held, 1, "the write key is held, as the transaction's first statement")
            self.assertEqual(self.engine.pool.checkedout(), 1)
        with self.store.read() as tx:
            self.assertEqual(self.one(tx, "SHOW transaction_isolation"), "repeatable read")
            self.assertEqual(self.one(tx, "SHOW transaction_read_only"), "on")
        self.assertEqual(self.engine.pool.checkedout(), 0)
        self.assertEqual(self.one_app_name(), "lesto")

    def one_app_name(self):
        with self.store.read() as tx:
            return self.one(tx, "SHOW application_name")

    def test_an_exhausted_pool_and_a_lost_connection_are_unavailable(self):
        from lesto.storage.store import StoreUnavailable
        engine = engines.postgres_engine(self.engine.url, pool_size=1, pool_timeout=0.2)
        self.addCleanup(engine.dispose)
        store = Store(engine)
        kicks = []
        store.on_unavailable = lambda: kicks.append(1)
        with store.read() as tx:
            with self.assertRaises(StoreUnavailable), store.read():
                pass
            pid = self.one(tx, "SELECT pg_backend_pid()")
        self.assertEqual(engine.pool.checkedout(), 0)
        with self.db.plain_engine(self).connect() as conn:
            conn.exec_driver_sql(f"SELECT pg_terminate_backend({int(pid)})")
        time.sleep(0.2)
        with store.read() as tx:  # pre-ping: the dead pooled connection is replaced, never handed out
            self.assertNotEqual(self.one(tx, "SELECT pg_backend_pid()"), pid)
        self.assertEqual(kicks, [1])


@postgres_only("revision 0003: pg_trgm and its GIN indexes on PostgreSQL")
class PostgresTrigramSearch(unittest.TestCase):
    def setUp(self):
        self.db = Database(self)
        self.engine = self.db.plain_engine(self)

    def revision(self):
        import importlib.util
        path = ROOT / "lesto" / "storage" / "migrations" / "versions" / "0003_search_pg_trgm.py"
        spec = importlib.util.spec_from_file_location("rev_0003", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_indexes_are_gin_trigram(self):
        with self.engine.connect() as conn:
            defs = dict(conn.execute(text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'tickets' "
                                          "AND indexname LIKE '%trgm'")).all())
            self.assertEqual(conn.execute(text("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'"))
                             .scalar(), 1)
        self.assertEqual(set(defs), {"ix_tickets_title_trgm", "ix_tickets_description_trgm"})
        for name, column in (("ix_tickets_title_trgm", "title"), ("ix_tickets_description_trgm", "description")):
            self.assertIn(f"USING gin ({column} gin_trgm_ops)", defs[name])

    def test_ilike_uses_the_trigram_index(self):
        store = self.db.store(self)
        with store.write(CTX) as tx:
            pid = tx.projects.create("BIG", "Big", "", "", TS, tx.workflows.builtin()["id"])
        with self.engine.begin() as conn:
            conn.execute(text("INSERT INTO tickets (project_id, number, title, description, created_at, updated_at, "
                              "status_since) SELECT :p, n, 'ticket ' || md5(n::text), md5((n * 7)::text), now(), "
                              "now(), now() FROM generate_series(1, 20000) AS n"), {"p": pid})
            # A bulk insert lands in the GIN pending list (fastupdate) until autovacuum merges it; merge it now,
            # as a running server's autovacuum would, so the planner costs the real index.
            for name in ("ix_tickets_title_trgm", "ix_tickets_description_trgm"):
                conn.execute(text("SELECT gin_clean_pending_list(CAST(:i AS regclass))"), {"i": name})
            conn.execute(text("ANALYZE tickets"))
        with self.engine.connect() as conn:
            plan = "\n".join(r[0] for r in conn.execute(text(
                "EXPLAIN SELECT id FROM tickets WHERE project_id = :p AND (title ILIKE :q ESCAPE '\\' "
                "OR description ILIKE :q ESCAPE '\\')"), {"p": pid, "q": like_pattern("abc12")}))
        self.assertIn("ix_tickets_title_trgm", plan)
        self.assertIn("ix_tickets_description_trgm", plan)
        self.assertNotIn("Seq Scan", plan)
        with store.read() as tx:  # and the repository's own query finds the same rows as a plain scan
            needle = tx.tickets.get(pid, 4321)["title"][9:15]
            got = sorted(t["number"] for t in tx.tickets.list(pid, q=needle.upper()))
        with self.engine.connect() as conn:
            want = sorted(conn.execute(text("SELECT number FROM tickets WHERE strpos(lower(title), :n) > 0 "
                                            "OR strpos(lower(description), :n) > 0"), {"n": needle.lower()}).scalars())
        self.assertIn(4321, got)
        self.assertEqual(got, want)

    def test_preflight_names_what_is_missing(self):
        rev = self.revision()
        with self.engine.connect() as conn:
            self.assertEqual(rev.preflight_postgres(conn), [])
        self.db.downgrade("0002_portable")
        with self.engine.begin() as conn:
            conn.exec_driver_sql("DROP EXTENSION pg_trgm")
        with self.engine.connect() as conn:
            self.assertEqual(rev.preflight_postgres(conn), [], "available, and this role may create it")
        role = f"lesto_test_noext_{self.db.name[-6:]}"
        with self.db.pg.connect() as admin:
            admin.execute(f'CREATE ROLE "{role}" LOGIN PASSWORD \'x\'')
        self.addCleanup(self._drop_role, role)
        url = self.db.pg.url_for(self.db.name).set(username=role, password="x")
        weak = create_engine(url, poolclass=NullPool)
        self.addCleanup(weak.dispose)
        with weak.connect() as conn:
            self.assertEqual(rev.preflight_postgres(conn), [
                "pg_trgm is not enabled in this database and Lesto's role may not enable it: run "
                "CREATE EXTENSION pg_trgm; as the database owner"])
        self.db.upgrade("head")  # the owner's upgrade enables it again
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT count(*) FROM pg_indexes WHERE indexname LIKE '%trgm'"))
                             .scalar(), 2)

    def test_extension_outside_the_search_path_is_named(self):
        rev = self.revision()
        self.db.downgrade("0002_portable")
        with self.engine.begin() as conn:
            conn.exec_driver_sql("DROP EXTENSION pg_trgm")
            conn.exec_driver_sql("CREATE SCHEMA ext")
            conn.exec_driver_sql("CREATE EXTENSION pg_trgm SCHEMA ext")
        with self.engine.connect() as conn:
            lines = rev.preflight_postgres(conn)
        self.assertEqual(len(lines), 1)
        self.assertIn("outside Lesto's search_path", lines[0])
        with self.assertRaisesRegex(RuntimeError, "outside Lesto's search_path"):
            self.db.upgrade("head")

    def _drop_role(self, role):
        with contextlib.suppress(Exception), self.db.pg.connect() as admin:
            admin.execute(f'DROP ROLE IF EXISTS "{role}"')


@postgres_only("revision 0003 on PostgreSQL: trigram indexes a DBA pre-created CONCURRENTLY (TKT-153)")
class PreCreatedTrigramIndexes(unittest.TestCase):
    """docs/operations/postgres.md §8: build the indexes CONCURRENTLY at 0002, then just upgrade. 0003 adopts a
    valid equivalent index, rebuilds an INVALID one (a failed concurrent build) and refuses a different index of
    the same name; with none it builds them as before. compare_metadata is clean at head in every accepted case."""
    NAMES = ("ix_tickets_title_trgm", "ix_tickets_description_trgm")
    COLUMNS = ("title", "description")

    def setUp(self):
        self.db = Database(self, target="0002_portable")
        self.engine = self.db.plain_engine(self)
        with self.engine.begin() as conn:
            conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    def concurrently(self, name, column, ddl=None):
        """CREATE INDEX CONCURRENTLY, as the runbook does it: outside a transaction (autocommit)."""
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql(ddl or f"CREATE INDEX CONCURRENTLY {name} ON tickets USING gin ({column} gin_trgm_ops)")

    def indexes(self):
        """{name: (oid, valid, indexdef)} of the trigram indexes on tickets."""
        with self.engine.connect() as conn:
            return {r[0]: (r[1], r[2], r[3]) for r in conn.execute(text(
                "SELECT c.relname, c.oid, i.indisvalid AND i.indisready, pg_get_indexdef(c.oid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = 'tickets'::regclass "
                "AND c.relname LIKE '%trgm'"))}

    def revision_now(self):
        with self.engine.connect() as conn:
            return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()

    def assert_at_head_and_clean(self):
        from alembic.migration import MigrationContext
        from alembic.autogenerate import compare_metadata
        from lesto.storage.migrations.config import compare_type, include_object_for
        self.db.upgrade("head")
        self.assertEqual(self.revision_now(), schema.HEAD_REVISION)
        got = self.indexes()
        self.assertEqual(set(got), set(self.NAMES))
        for name, column in zip(self.NAMES, self.COLUMNS):
            self.assertTrue(got[name][1], f"{name} is valid")
            self.assertIn(f"USING gin ({column} gin_trgm_ops)", got[name][2])
        with self.engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"compare_type": compare_type,
                                                         "include_object": include_object_for(conn.dialect.name)})
            self.assertEqual(compare_metadata(ctx, schema.metadata), [])
        return got

    def test_none_pre_created_builds_both(self):
        self.assertEqual(self.indexes(), {})
        self.db.upgrade("0003_search_pg_trgm")
        self.assertEqual(set(self.indexes()), set(self.NAMES))
        self.assert_at_head_and_clean()

    def test_valid_pre_created_indexes_are_adopted_not_rebuilt(self):
        for name, column in zip(self.NAMES, self.COLUMNS):
            self.concurrently(name, column)
        before = self.indexes()
        self.assertTrue(all(valid for _oid, valid, _d in before.values()))
        after = self.assert_at_head_and_clean()
        self.assertEqual({n: v[0] for n, v in after.items()}, {n: v[0] for n, v in before.items()},
                         "same OIDs: adopted, not dropped and rebuilt")
        self.db.downgrade("0002_portable")  # once 0003 ran they are Lesto's: the downgrade drops them
        self.assertEqual(self.indexes(), {})

    def test_an_invalid_pre_created_index_is_refused_and_nothing_changes(self):
        """Not rebuilt in 0003's transaction: DROP INDEX would hold ACCESS EXCLUSIVE on tickets (reads too) through
        the whole GIN build (software-architect, TKT-153). The message carries the fix."""
        title, description = self.NAMES
        self.concurrently(title, "title")  # checked first and valid: still untouched by the refusal
        self.concurrently(description, "description")
        # What a failed CREATE INDEX CONCURRENTLY leaves behind: the index exists with indisvalid = false. A
        # build failure can't be provoked reliably on a GIN trigram index, so mark it as one (the test URL's
        # role is the sidecar's superuser).
        with self.db.pg.connect(self.db.name) as admin:
            admin.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass", (description,))
        before = self.indexes()
        self.assertFalse(before[description][1])
        with self.assertRaises(RuntimeError) as caught:
            self.db.upgrade("0003_search_pg_trgm")
        self.assertEqual(str(caught.exception),
                         "0003_search_pg_trgm: ix_tickets_description_trgm exists but is INVALID (a failed CREATE "
                         "INDEX CONCURRENTLY): run DROP INDEX CONCURRENTLY ix_tickets_description_trgm; then rebuild "
                         "it with CREATE INDEX CONCURRENTLY, or just upgrade (0003 then builds it, blocking writes on "
                         "tickets while it does)")
        self.assertEqual(self.revision_now(), "0002_portable")
        self.assertEqual(self.indexes(), before, "nothing dropped, built or validated")
        # The fix from the message, then the upgrade adopts both.
        self.concurrently(None, None, f"DROP INDEX CONCURRENTLY {description}")
        self.concurrently(description, "description")
        after = self.assert_at_head_and_clean()
        self.assertEqual(after[title][0], before[title][0], "the valid sibling was adopted")

    def test_an_equivalent_index_under_another_name_is_named_in_a_warning(self):
        self.concurrently("my_title_trgm", "title")
        with self.assertLogs("alembic.runtime.migration", "WARNING") as logs:
            self.db.upgrade("0003_search_pg_trgm")
        self.assertEqual([r.getMessage() for r in logs.records if r.levelname == "WARNING"], [
            "0003_search_pg_trgm: my_title_trgm on tickets(title) is equivalent to ix_tickets_title_trgm; 0003 "
            "builds ix_tickets_title_trgm, so you may drop yours"])
        self.assertEqual(set(self.indexes()), set(self.NAMES) | {"my_title_trgm"}, "built, not adopted")
        self.concurrently(None, None, "DROP INDEX CONCURRENTLY my_title_trgm")
        self.assert_at_head_and_clean()

    def test_a_different_index_with_the_same_name_is_refused(self):
        cases = (
            ("btree", "CREATE INDEX CONCURRENTLY ix_tickets_title_trgm ON tickets (title)", "it uses btree, not gin"),
            ("other column", "CREATE INDEX CONCURRENTLY ix_tickets_title_trgm ON tickets USING gin "
                             "(description gin_trgm_ops)", "its key is not the single column title"),
            ("partial", "CREATE INDEX CONCURRENTLY ix_tickets_title_trgm ON tickets USING gin (title gin_trgm_ops) "
                        "WHERE title <> ''", "it is partial"),
            ("options", "CREATE INDEX CONCURRENTLY ix_tickets_title_trgm ON tickets USING gin (title gin_trgm_ops) "
                        "WITH (fastupdate = off)", "storage options fastupdate=off"),
            ("not an index", "CREATE TABLE ix_tickets_title_trgm (x int)", "it is not an index"),
        )
        for label, ddl, reason in cases:
            with self.subTest(label):
                self.concurrently(None, None, ddl)
                with self.assertRaises(RuntimeError) as caught:
                    self.db.upgrade("0003_search_pg_trgm")
                self.assertIn("ix_tickets_title_trgm exists but is not CREATE INDEX ix_tickets_title_trgm ON "
                              "tickets USING gin (title gin_trgm_ops)", str(caught.exception))
                self.assertIn(reason, str(caught.exception))
                self.assertEqual(self.revision_now(), "0002_portable", "rolled back")
                self.assertNotIn("ix_tickets_description_trgm", self.indexes())
                with self.engine.begin() as conn:
                    kind = conn.execute(text("SELECT relkind FROM pg_class WHERE relname = 'ix_tickets_title_trgm'"))
                    conn.exec_driver_sql(f"DROP {'TABLE' if kind.scalar() == 'r' else 'INDEX'} ix_tickets_title_trgm")
        self.assert_at_head_and_clean()


if __name__ == "__main__":
    unittest.main()
