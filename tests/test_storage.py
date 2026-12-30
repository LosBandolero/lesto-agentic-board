"""The storage layer on SQLAlchemy Core (TKT-118, ADR-0010 §3, A.2, A.5): the Store, the SQLite engine hooks,
the request context, the repositories and the lint that keeps SQL out of the handlers.

The durability proofs here are new; the existing kill -9, restore, mirror, fd-leak, duplicate-instance and
snapshot tests (test_durability, test_retention, test_rename, test_migrations) run unchanged on top of it.
"""
import ast
import contextlib
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from harness import ROOT, Server, load_server_module

sys.path.insert(0, str(ROOT))
from sqlalchemy import event  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from lesto.storage import engine as engines  # noqa: E402
from lesto.storage.repos import labels as label_store  # noqa: E402
from lesto.storage.store import RequestContext, Store, StoreBusy  # noqa: E402


class StoreCase(unittest.TestCase):
    """A server module in-process on a temp DB at head, and its STORE."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="lesto-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.mod = load_server_module(self.dir)
        self.mod.init_db()
        self.store = self.mod.STORE
        self.ctx = RequestContext(agent="tester")

    def statements(self, store=None):
        """Record every SQL statement the store's connections run (sqlite3's trace callback)."""
        seen = []
        event.listen((store or self.store).engine, "connect",
                     lambda dbapi_conn, _rec: dbapi_conn.set_trace_callback(seen.append))
        return seen

    def raw(self, sql, args=()):
        with contextlib.closing(sqlite3.connect(self.mod.DB_PATH)) as c:
            return c.execute(sql, args).fetchall()

    def project(self, key="TP"):
        with self.store.write(self.ctx) as tx:
            wf = tx.workflows.builtin()
            return tx.projects.create(key, "Test", "", "", "2026-11-11T10:00:00Z", wf["id"])

    def ticket(self, pid, number, labels="[]", status="backlog"):
        with self.store.write(self.ctx) as tx:
            return tx.tickets.create(pid, number, f"t{number}", "", status, "task", "medium", "", labels, None,
                                     float(number), "tester", "2026-11-11T10:00:00Z")


class EngineHooks(StoreCase):
    def test_pragmas_on_live_read_and_write_connections(self):
        """A.2: journal_mode=wal, synchronous=FULL (2), foreign_keys=1, busy_timeout=10000, on both kinds."""
        want = {"journal_mode": "wal", "synchronous": 2, "foreign_keys": 1, "busy_timeout": 10000}
        with self.store.read() as tx:
            self.assertEqual(engines.sqlite_pragmas(tx._connection), want)
        with self.store.write(self.ctx) as tx:
            self.assertEqual(engines.sqlite_pragmas(tx._connection), want)

    def test_engine_is_nullpool_and_hides_parameters(self):
        self.assertIsInstance(self.store.engine.pool, NullPool)
        self.assertTrue(self.store.engine.hide_parameters)
        ro = Store.sqlite_readonly(self.mod.DB_PATH).engine
        self.assertIsInstance(ro.pool, NullPool)
        self.assertTrue(ro.hide_parameters)

    def test_write_begins_immediate_and_read_begins_deferred(self):
        seen = self.statements()
        with self.store.write(self.ctx) as tx:
            tx.projects.list()
        self.assertIn("BEGIN IMMEDIATE", seen)
        self.assertEqual(seen[-1], "COMMIT")
        seen.clear()
        with self.store.read() as tx:
            tx.projects.list()
        self.assertIn("BEGIN", seen)
        self.assertNotIn("BEGIN IMMEDIATE", seen)
        self.assertEqual(seen[-1], "ROLLBACK")  # a read never commits anything

    def test_every_connection_is_closed_after_its_block(self):
        """TKT-4 with NullPool: the driver connection is closed when the block exits, on success and on error."""
        with self.store.read() as tx:
            dbapi = tx._connection.connection.dbapi_connection
        with self.assertRaises(sqlite3.ProgrammingError):
            dbapi.execute("SELECT 1")
        with self.assertRaises(KeyError):
            with self.store.write(self.ctx) as tx:
                dbapi = tx._connection.connection.dbapi_connection
                raise KeyError("boom")
        with self.assertRaises(sqlite3.ProgrammingError):
            dbapi.execute("SELECT 1")

    def test_a_failed_write_rolls_back(self):
        pid = self.project()
        with self.assertRaises(RuntimeError):
            with self.store.write(self.ctx) as tx:
                tx.projects.update(pid, {"name": "changed"})
                raise RuntimeError("handler failed")
        self.assertEqual(self.raw("SELECT name FROM projects WHERE id=?", (pid,)), [("Test",)])

    def test_a_read_cannot_change_anything(self):
        pid = self.project()
        with self.store.read() as tx:
            tx.projects.update(pid, {"name": "sneaky"})
        self.assertEqual(self.raw("SELECT name FROM projects WHERE id=?", (pid,)), [("Test",)])

    def test_the_write_lock_comes_before_the_connection(self):
        """Lock order: a write waiting for the in-process lock holds no connection and no SQLite lock yet."""
        seen = self.statements()
        done = threading.Event()

        def writer():
            with self.store.write(self.ctx) as tx:
                tx.projects.list()
            done.set()

        with self.store.write_lock:
            t = threading.Thread(target=writer)
            t.start()
            time.sleep(0.2)
            self.assertEqual(seen, [])  # not even connected
            self.assertFalse(done.is_set())
        t.join(10)
        self.assertTrue(done.is_set())
        self.assertIn("BEGIN IMMEDIATE", seen)

    def test_two_writers_serialise_in_the_database(self):
        """BEGIN IMMEDIATE, not only the Python lock: two stores with separate locks on one file (as two
        processes would be) still run their write transactions one after the other."""
        other = Store.sqlite(self.mod.DB_PATH)  # its own lock
        pid = self.project()
        order, first_in = [], threading.Event()

        def first():
            with self.store.write(self.ctx) as tx:
                first_in.set()
                time.sleep(0.4)
                tx.projects.update(pid, {"name": "first"})
                order.append("first commits")

        def second():
            first_in.wait(5)
            with other.write(self.ctx) as tx:
                order.append("second begins")
                self.assertEqual(tx.projects.get_by_id(pid)["name"], "first")  # sees the committed write
                tx.projects.update(pid, {"name": "second"})

        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        self.assertEqual(order, ["first commits", "second begins"])
        self.assertEqual(self.raw("SELECT name FROM projects WHERE id=?", (pid,)), [("second",)])

    def test_busy_database_raises_storebusy_and_reads_still_work(self):
        with mock_seam(busy_ms=200):
            store = Store.sqlite(self.mod.DB_PATH)
        with contextlib.closing(sqlite3.connect(self.mod.DB_PATH, isolation_level=None)) as outside:
            outside.execute("BEGIN IMMEDIATE")
            with self.assertRaises(StoreBusy):
                with store.write(self.ctx) as tx:
                    tx.projects.list()
            with store.read() as tx:
                self.assertEqual(tx.projects.list(), [])
            outside.execute("ROLLBACK")
        with store.write(self.ctx) as tx:
            tx.projects.list()

    def test_on_commit_runs_after_commit_under_the_lock(self):
        held = []
        with self.store.write(self.ctx, on_commit=lambda: held.append(self.store.write_lock.locked())) as tx:
            tx.projects.list()
        self.assertEqual(held, [True])
        with self.assertRaises(ValueError):
            with self.store.write(self.ctx, on_commit=lambda: held.append("no")) as tx:
                raise ValueError
        self.assertEqual(held, [True])


@contextlib.contextmanager
def mock_seam(busy_ms):
    from unittest import mock
    with mock.patch.dict("os.environ", {"LESTO_TEST_SEAMS": "1", engines.BUSY_TIMEOUT_SEAM: str(busy_ms)}):
        yield


@contextlib.contextmanager
def outside_write_lock(srv):
    """Another session holding the server's write lock: BEGIN IMMEDIATE on the SQLite file, or the write key's
    advisory lock on Postgres (TKT-121: the server's lock_timeout plays busy_timeout there)."""
    if srv.dialect == "postgresql":
        import harness
        with harness.postgres().connect(srv.database) as outside:
            outside.execute("SELECT pg_advisory_lock(%s)", (srv.lock_key("write"),))
            yield
            outside.execute("SELECT pg_advisory_unlock(%s)", (srv.lock_key("write"),))
        return
    with contextlib.closing(sqlite3.connect(srv.db, isolation_level=None)) as outside:
        outside.execute("BEGIN IMMEDIATE")
        yield
        outside.execute("ROLLBACK")


class BeginImmediateOverHttp(unittest.TestCase):
    """A.2: an outside connection holds BEGIN IMMEDIATE (Postgres: the write key). A server write waits
    busy_timeout (lock_timeout), then gets 503 with Retry-After; a read still succeeds; once the lock is gone,
    writes work again."""

    def test_outside_write_lock_gives_503_on_writes_only(self):
        srv = Server(extra_env={"LESTO_TEST_SEAMS": "1", engines.BUSY_TIMEOUT_SEAM: "300"})
        self.addCleanup(srv.cleanup)
        srv.start()
        srv.ok("POST", "/api/projects", {"key": "TP", "name": "Test"})
        with outside_write_lock(srv):
            status, out = srv.request("POST", "/api/projects/TP/tickets", {"title": "blocked"})
            self.assertEqual(status, 503)
            self.assertEqual(out, {"error": "unavailable: the database is busy; try again"})
            self.assertEqual(srv.get("/api/projects/TP")["total"], 0)
        self.assertEqual(srv.ok("POST", "/api/projects/TP/tickets", {"title": "fine"})["key"], "TP-1")
        self.assertIn("database busy on POST /api/projects/TP/tickets", srv.log())

    def test_retry_after_header(self):
        import urllib.error
        import urllib.request
        srv = Server(extra_env={"LESTO_TEST_SEAMS": "1", engines.BUSY_TIMEOUT_SEAM: "100"})
        self.addCleanup(srv.cleanup)
        srv.start()
        with outside_write_lock(srv):
            req = urllib.request.Request(srv.url + "/api/projects", data=b'{"key":"AB","name":"x"}', method="POST",
                                         headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            with cm.exception as e:
                self.assertEqual(e.code, 503)
                self.assertEqual(e.headers["Retry-After"], "5")

    def test_seam_is_ignored_without_the_test_flag(self):
        from unittest import mock
        with mock.patch.dict("os.environ", {engines.BUSY_TIMEOUT_SEAM: "5"}):
            self.assertEqual(engines._pragmas(), engines.SQLITE_PRAGMAS)


class CurrentTransaction(StoreCase):
    """TKT-320: Store.current() is the transaction this thread has open, for code that is not handed it."""

    def test_the_innermost_open_transaction_of_this_thread(self):
        import threading
        self.assertIsNone(self.store.current())
        with self.store.read(RequestContext()) as outer:
            self.assertIs(self.store.current(), outer)
            with self.store.read(RequestContext()) as inner:
                self.assertIs(self.store.current(), inner)
            self.assertIs(self.store.current(), outer)
            seen = []
            t = threading.Thread(target=lambda: seen.append(self.store.current()))
            t.start()
            t.join()
            self.assertEqual(seen, [None], "another thread has none open")
        self.assertIsNone(self.store.current())
        with self.store.write(RequestContext()) as tx:
            self.assertIs(self.store.current(), tx)
        self.assertIsNone(self.store.current())

    def test_a_failed_transaction_is_not_left_as_current(self):
        with self.assertRaises(RuntimeError):
            with self.store.write(RequestContext()):
                raise RuntimeError("boom")
        self.assertIsNone(self.store.current())


class RequestContextTests(StoreCase):
    def test_context_shape(self):
        ctx = RequestContext(agent="backend-developer")
        self.assertEqual(ctx.principal, "local")
        self.assertEqual(ctx.actor, {"principal": "local", "agent": "backend-developer"})
        self.assertRegex(ctx.request_id, r"^[0-9a-f]{8}$")
        self.assertNotEqual(ctx.request_id, RequestContext().request_id)

    def test_agent_comes_from_actor(self):
        agent = self.mod.request_agent
        self.assertEqual(agent("POST", {}, {"actor": "qa"}), "qa")
        self.assertIsNone(agent("PATCH", {}, {"actor": ""}))
        self.assertIsNone(agent("POST", {"actor": ["x"]}, {}))
        self.assertEqual(agent("DELETE", {"actor": ["pm"]}, {}), "pm")

    def test_handlers_take_ctx_and_tx(self):
        for _, _, fn in self.mod.ROUTES:
            self.assertEqual(fn.__code__.co_varnames[:4], ("ctx", "tx", "q", "body"), fn.__name__)

    def test_tx_modes(self):
        m = self.mod
        self.assertIsNone(m.tx_mode(m.health, "GET"))
        self.assertEqual(m.tx_mode(m.backup_now, "POST"), "lock")
        self.assertEqual(m.tx_mode(m.board, "GET"), "read")
        self.assertEqual(m.tx_mode(m.create_ticket, "POST"), "write")
        self.assertEqual(m.tx_mode(m.delete_ticket, "DELETE"), "write")


class Repositories(StoreCase):
    def test_rows_are_plain_dicts_in_legacy_column_order(self):
        pid = self.project()
        tid = self.ticket(pid, 1, '["a"]')
        with self.store.read() as tx:
            p, t = tx.projects.get_by_id(pid), tx.tickets.get_by_id(tid)
        self.assertIs(type(p), dict)
        from lesto.storage.repos.projects import COLUMNS as PROJECT_COLUMNS
        self.assertEqual(list(p), list(PROJECT_COLUMNS))  # the legacy order; 0004 appended `version`
        self.assertEqual(list(PROJECT_COLUMNS), [r[1] for r in self.raw("PRAGMA table_info(projects)")][:10])
        from lesto.storage.repos.tickets import COLUMNS
        self.assertEqual(list(t), list(COLUMNS))  # the legacy order, whatever the table holds since 0002
        self.assertEqual(t["created_at"], "2026-11-11T10:00:00Z")  # stored text, as the legacy API returns it
        self.assertEqual(t["labels"], '["a"]')

    def test_legacy_timestamps_read_as_stored(self):
        """A pre-0002 database may hold any text in a timestamp column; reads return it rather than refuse it."""
        pid = self.project()
        with contextlib.closing(sqlite3.connect(self.mod.DB_PATH)) as c, c:
            c.execute("UPDATE projects SET updated_at='t' WHERE id=?", (pid,))
        with self.store.read() as tx:
            self.assertEqual(tx.projects.get_by_id(pid)["updated_at"], "t")

    def test_project_key_lookup_ignores_case(self):
        pid = self.project("AB")
        with self.store.read() as tx:
            self.assertEqual(tx.projects.get_by_key("ab")["id"], pid)
            self.assertIsNone(tx.projects.get_by_key("AC"))
            self.assertTrue(tx.projects.key_exists("AB"))

    def test_workflow_name_lookup_ignores_case(self):
        with self.store.read() as tx:
            self.assertEqual(tx.workflows.get_by_name("dEfAuLt")["builtin"], True)
            self.assertTrue(tx.workflows.name_taken("DEFAULT"))
            self.assertFalse(tx.workflows.name_taken("DEFAULT", own_id=tx.workflows.builtin()["id"]))

    def test_insert_ignore_skips_existing_release(self):
        pid = self.project()
        with self.store.write(self.ctx) as tx:
            tx.releases.register(pid, "v1", "a", "2026-01-01T00:00:00Z")
            tx.releases.register(pid, "v1", "b", "2026-02-01T00:00:00Z")
        self.assertEqual(self.raw("SELECT created_by, created_at FROM releases"), [("a", "2026-01-01T00:00:00Z")])

    def test_batched_blockers_equal_per_ticket_blockers(self):
        pid = self.project()
        ids = [self.ticket(pid, n) for n in range(1, 6)]
        with self.store.write(self.ctx) as tx:
            tx.links.replace_blockers(ids[0], [ids[3], ids[1]], "2026-11-11T10:00:00Z")
            tx.links.replace_blockers(ids[2], [ids[4]], "2026-11-11T10:00:00Z")
        with self.store.read() as tx:
            batched = tx.links.blockers_of(ids)
            for tid in ids:
                self.assertEqual(batched.get(tid, []), tx.links.blockers(tid))
            self.assertEqual([b["n"] for b in tx.links.blockers(ids[0])], [2, 4])
            self.assertEqual(tx.tickets.numbers(ids), {tid: n for n, tid in enumerate(ids, 1)})

    def test_a_board_page_costs_a_fixed_number_of_queries(self):
        """The N+1 fix for list/board: parents and blockers come in one query each, not one per ticket."""
        pid = self.project()
        def count(n_tickets):
            for n in range(self.next, self.next + n_tickets):
                self.ticket(pid, n)
            self.next += n_tickets
            seen = self.statements()
            with self.store.read(self.ctx) as tx:
                self.mod.list_tickets(self.ctx, tx, {}, {}, "TP")
            return len([s for s in seen if s.lstrip().upper().startswith("SELECT")])
        self.next = 1
        self.assertEqual(count(2), count(20))

    def test_since_is_bound_through_the_timestamp_type(self):
        pid = self.project()
        tid = self.ticket(pid, 1)
        with self.store.write(self.ctx) as tx:
            tx.history.add(tid, "status", "a", "b", "x", "2026-11-11T10:00:05Z")
        with self.store.read() as tx:
            def n(since):
                return len(tx.history.recent(since=since))
            self.assertEqual(n("2026-11-11T10:00:04Z"), 1)
            self.assertEqual(n("2026-11-11T12:00:04+02:00"), 1)  # normalised to UTC
            self.assertEqual(n("2026-11-11T10:00:05.900Z"), 0)  # fractions truncate: not after 10:00:05

    def test_unparseable_since_is_refused_unless_legacy_since(self):
        """TKT-145: the text comparison for a `since` that isn't a timestamp is opt-in. The repositories' default
        (what v1 handlers get) raises ValueError, for v1's 400 validation_failed (TKT-105); only
        legacy_since=True, which the frozen /api/activity passes, compares as text."""
        pid = self.project()
        tid = self.ticket(pid, 1)
        with self.store.write(self.ctx) as tx:
            tx.history.add(tid, "status", "a", "b", "x", "2026-11-11T10:00:05Z")
            tx.comments.add(tid, "x", "hello", "2026-11-11T10:00:05Z")
        with self.store.read() as tx:
            for repo in (tx.history, tx.comments):
                for bad in ("garbage", "2026-11-11T10:00:04"):  # not a time; a time without a zone
                    with self.assertRaises(ValueError):
                        repo.recent(since=bad)
                    with self.assertRaises(ValueError):
                        repo.recent(since=bad, legacy_since=False)
                self.assertEqual(len(repo.recent(since="garbage", legacy_since=True)), 0)  # "2026..." < "garbage"
                self.assertEqual(len(repo.recent(since="1", legacy_since=True)), 1)  # text: "2026..." > "1"
                self.assertEqual(len(repo.recent(since="2026-11-11T10:00:04Z", legacy_since=True)), 1)

    def test_legacy_activity_keeps_the_text_comparison(self):
        """The frozen /api/activity still answers an unparseable `since` as before (text comparison, no 4xx/5xx)."""
        pid = self.project()
        tid = self.ticket(pid, 1)
        with self.store.write(self.ctx) as tx:
            tx.history.add(tid, "status", "a", "b", "x", "2026-11-11T10:00:05Z")
        with self.store.read() as tx:
            self.assertEqual(self.mod.activity(self.ctx, tx, {"since": ["garbage"]}, {}), [])
            self.assertEqual(len(self.mod.activity(self.ctx, tx, {"since": ["1"]}, {})), 1)


class DurabilityIsStdlibOnly(unittest.TestCase):
    """TKT-145: durability.py (integrity check, snapshots, restore) never imports SQLAlchemy, even indirectly, so
    recovery works whatever state the third-party packages are in. Run in a fresh interpreter with SQLAlchemy and
    Alembic poisoned: any import of them raises."""

    PROBE = r"""
import importlib.abc, sys, tempfile, contextlib, os, shutil
BLOCKED = ("sqlalchemy", "alembic")
class Poison(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ImportError(f"blocked by the test: {name}")
sys.meta_path.insert(0, Poison())
for m in BLOCKED:
    sys.modules[m] = None  # and the sys.modules poison, in case a finder ran first
sys.path.insert(0, sys.argv[1])
from lesto.storage import durability
from lesto.storage import restore  # `lesto restore` (TKT-174) is stdlib only too
from lesto.storage import snapshot  # and `lesto snapshot` (TKT-210)
d = tempfile.mkdtemp()
src, dst = os.path.join(d, "a.db"), os.path.join(d, "b.db")
with contextlib.closing(durability.connect(src)) as c:
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    c.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY)")
    c.commit()
durability.backup(src, dst)
assert durability.db_is_healthy(dst)
with contextlib.closing(durability.open_readonly(dst)) as c:
    c.execute("SELECT COUNT(*) FROM projects").fetchone()
loaded = sorted(m for m in sys.modules if m.split(".")[0] in BLOCKED and sys.modules[m] is not None)
assert not loaded, loaded
shutil.rmtree(d)
print("ok")
"""

    def test_durability_imports_and_works_with_sqlalchemy_blocked(self):
        import subprocess
        out = subprocess.run([sys.executable, "-I", "-c", self.PROBE, str(ROOT)], capture_output=True, text=True,
                             timeout=60)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, "ok"), out.stderr)

    def test_the_poison_really_blocks_sqlalchemy(self):
        """The probe's guard works: the same poison makes engine.py (which needs SQLAlchemy) fail to import."""
        import subprocess
        probe = self.PROBE.split("from lesto.storage import durability")[0] + "from lesto.storage import engine\n"
        out = subprocess.run([sys.executable, "-I", "-c", probe, str(ROOT)], capture_output=True, text=True,
                             timeout=60)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("import of sqlalchemy halted", out.stderr)

    def test_engine_and_migrations_share_the_one_pragma_tuple(self):
        from lesto.storage import durability, pragmas
        from lesto.storage.migrations import config
        self.assertIs(engines.SQLITE_PRAGMAS, pragmas.SQLITE_PRAGMAS)
        self.assertIs(durability.SQLITE_PRAGMAS, pragmas.SQLITE_PRAGMAS)
        self.assertIs(config.SQLITE_PRAGMAS, pragmas.SQLITE_PRAGMAS)
        self.assertIn("PRAGMA synchronous = FULL", pragmas.SQLITE_PRAGMAS)
        self.assertIn("PRAGMA journal_mode = WAL", pragmas.SQLITE_PRAGMAS)


class LegacySinceIsLegacyOnly(unittest.TestCase):
    """TKT-145: legacy_since is never a default, and only the frozen legacy /api/activity turns it on, so no
    v1 code path can reach the text comparison."""

    def calls(self):
        """(file, enclosing function, value) for every call passing legacy_since, outside pure pass-throughs."""
        found = []
        for p in python_files():
            tree = ast.parse(p.read_text())
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for n in ast.walk(fn):
                    if isinstance(n, ast.Call):
                        for k in n.keywords:
                            if k.arg == "legacy_since" and not (isinstance(k.value, ast.Name)
                                                                and k.value.id == "legacy_since"):
                                found.append((p.name, fn.name, ast.unparse(k.value)))
        return sorted(set(found))

    def test_only_the_legacy_activity_handler_sets_it(self):
        self.assertEqual(self.calls(), [("server.py", "activity", "True")])

    def test_it_defaults_to_false_everywhere(self):
        defaults = []
        for p in python_files():
            for fn in ast.walk(ast.parse(p.read_text())):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    args = fn.args.args + fn.args.kwonlyargs
                    values = [None] * (len(fn.args.args) - len(fn.args.defaults)) + fn.args.defaults + fn.args.kw_defaults
                    defaults += [(p.name, fn.name, ast.unparse(v) if v is not None else None)
                                 for a, v in zip(args, values) if a.arg == "legacy_since"]
        self.assertTrue(defaults)
        self.assertEqual({d[2] for d in defaults}, {"False"}, defaults)

    def test_the_legacy_activity_route_is_the_only_one_on_its_handler(self):
        """The handler that sets it is served at /api/activity only (never under a v1 prefix)."""
        src = (ROOT / "server.py").read_text()
        routes = [line for line in src.splitlines() if re.search(r"[(,]\s*activity\s*[),]", line)]
        self.assertEqual([r.strip() for r in routes], ['("GET", r"/api/activity", activity),'])


class LabelsMatchSQLite(StoreCase):
    """labels.py on ticket_labels (revision 0002) gives what the legacy json_each SQL gave on the same lists: the
    counts and their order (NOCASE ties, then exact), the canonical spellings, exact matches and the filter."""
    LISTS = [["Bug", "ui"], ["bug", "blocked:DEMO-1"], [], ["release, notes", "Ops"], ["ÄRGER"], ["b", "a"],
             ["Zed"], ["zed"], ["ZED", "x"], ["é", "E"], ["e"]]

    def legacy(self, sql, args):
        """The pre-0002 query, on a 0001-shaped scratch table holding the same lists as JSON."""
        with contextlib.closing(sqlite3.connect(":memory:")) as c:
            c.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY, project_id INTEGER, number INTEGER, "
                      "position REAL, labels TEXT)")
            c.executemany("INSERT INTO tickets VALUES (?, ?, ?, ?, ?)",
                          [(tid, self.pid, n, float(n), label_store.encode(v))
                           for n, (tid, v) in enumerate(zip(self.ids, self.LISTS), 1)])
            return c.execute(sql, args).fetchall()

    def test_counts_spellings_and_filters_match_the_legacy_sql(self):
        self.pid = pid = self.project()
        self.ids = ids = [self.ticket(pid, n, label_store.encode(v)) for n, v in enumerate(self.LISTS, 1)]
        with self.store.read() as tx:
            counts = tx.labels.counts(pid)
            spellings = tx.labels.spellings(pid)
            spellings_but_2 = tx.labels.spellings(pid, ids[1])
            filtered = {w: [r["id"] for r in tx.tickets.list(pid, labels=[w])] for w in ("BUG", "zed", "e", "x")}
            both = [r["id"] for r in tx.tickets.list(pid, labels=["zed", "X"])]
            exact = {w: [r["number"] for r in tx.labels.tickets_with(pid, w)] for w in ("Bug", "zed", "1")}
            stored = {r["id"]: r["labels"] for r in tx.tickets.list_by_number(pid)}
        self.assertEqual(stored, {tid: label_store.encode(v) for tid, v in zip(ids, self.LISTS)})
        legacy_counts = self.legacy(
            """SELECT j.value v, COUNT(*) c FROM tickets t, json_each(t.labels) j WHERE t.project_id=?
               GROUP BY j.value ORDER BY c DESC, j.value COLLATE NOCASE, j.value""", (pid,))
        self.assertEqual([(c["label"], c["count"]) for c in counts], legacy_counts)

        def legacy_canon(ticket_id):
            canon = {}
            for v, _ in self.legacy("""SELECT j.value v, COUNT(*) c FROM tickets t, json_each(t.labels) j
                                       WHERE t.project_id=? AND t.id IS NOT ? GROUP BY j.value ORDER BY c DESC, j.value""",
                                    (pid, ticket_id)):
                canon.setdefault(str(v).lower(), v)
            return canon
        self.assertEqual(spellings, legacy_canon(None))
        self.assertEqual(spellings_but_2, legacy_canon(ids[1]))
        for w, got in filtered.items():  # ASCII case variants: NOCASE and str.lower() agree
            want = [r[0] for r in self.legacy(
                """SELECT id FROM tickets WHERE project_id=? AND EXISTS (SELECT 1 FROM json_each(tickets.labels)
                   WHERE value=? COLLATE NOCASE) ORDER BY position, number""", (pid, w))]
            self.assertEqual(got, want, w)
        self.assertEqual(both, [ids[8]])
        for w, got in exact.items():
            want = [r[0] for r in self.legacy(
                """SELECT t.number FROM tickets t WHERE t.project_id=? AND EXISTS
                   (SELECT 1 FROM json_each(t.labels) WHERE value=?) ORDER BY t.number""", (pid, w))]
            self.assertEqual(got, want, w)

    def test_label_keys_fold_with_python_lower(self):
        """ADR-0010 §3: keys are str.lower(), so non-ASCII case variants match too (NOCASE didn't)."""
        pid = self.project()
        tid = self.ticket(pid, 1, label_store.encode(["ÄRGER"]))
        with self.store.read() as tx:
            self.assertEqual([r["id"] for r in tx.tickets.list(pid, labels=["ärger"])], [tid])
        self.assertEqual(self.raw("SELECT label, label_key, ordinal FROM ticket_labels"), [("ÄRGER", "ärger", 0)])


# ---------------------------------------------------------------- lint (ADR-0010 §8, A.5), with ast

SQL = re.compile(r"\b(SELECT\b.+\bFROM|INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|"
                 r"CREATE\s+(TABLE|INDEX|UNIQUE)|DROP\s+(TABLE|INDEX)|ALTER\s+TABLE|BEGIN\s+IMMEDIATE|PRAGMA\s+\w)",
                 re.S)
DIALECT = re.compile(r"json_each|NOCASE|OR IGNORE|PRAGMA", re.I)
STORAGE = ROOT / "lesto" / "storage"
# The migration machinery (TKT-68/137: Alembic env, the frozen 0001 DDL, the baseline verifier and the runner's
# read-only inspection) works on raw SQLite DDL by design and is reviewed with every revision.
MIGRATIONS = [STORAGE / "baseline.py", STORAGE / "verify.py", STORAGE / "runner.py",
              *sorted((STORAGE / "migrations").rglob("*.py"))]
# the SQLite hooks, the durability module and their shared stdlib PRAGMAs (TKT-145)
HOOKS = [STORAGE / "engine.py", STORAGE / "durability.py", STORAGE / "pragmas.py"]
REPOS = sorted((STORAGE / "repos").rglob("*.py"))
# The setup wizard's read-only catalog queries for the connection test (TKT-193): SELECTs on pg_catalog only,
# never DDL or a write (tests/test_dbrules.py checks that), never imported by the server.
WIZARD = [STORAGE / "dbrules.py"]


def python_files():
    return [ROOT / "server.py", ROOT / "mcp_server.py", *sorted((ROOT / "lesto").rglob("*.py"))]


def strings(path):
    """String constants that are not docstrings or bare string statements: (line, text)."""
    tree = ast.parse(path.read_text())
    bare = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    return [(n.lineno, n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in bare]


class Lint(unittest.TestCase):
    def test_no_sql_outside_the_repositories_and_hooks(self):
        allowed = set(REPOS) | set(HOOKS) | set(MIGRATIONS) | set(WIZARD)
        found = [f"{p.relative_to(ROOT)}:{line}: {s[:60]!r}" for p in python_files() if p not in allowed
                 for line, s in strings(p) if SQL.search(s)]
        self.assertEqual(found, [])

    def test_no_sqlite_dialect_sql_outside_the_hooks(self):
        allowed = set(HOOKS) | set(MIGRATIONS)  # schema.py's NOCASE collation went with 0002 (TKT-119)
        found = [f"{p.relative_to(ROOT)}:{line}: {s[:60]!r}" for p in python_files() if p not in allowed
                 for line, s in strings(p) if DIALECT.search(s)]
        self.assertEqual(found, [])

    def test_no_string_building_inside_text(self):
        def formatted(node):
            return (isinstance(node, ast.JoinedStr)
                    or isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add))
                    or isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format")
        found = []
        for p in python_files():
            for n in ast.walk(ast.parse(p.read_text())):
                if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == "text":
                    if any(formatted(sub) for arg in [*n.args, *(k.value for k in n.keywords)] for sub in ast.walk(arg)):
                        found.append(f"{p.relative_to(ROOT)}:{n.lineno}")
        self.assertEqual(found, [])

    def test_the_lint_catches_what_it_should(self):
        self.assertTrue(SQL.search("SELECT * FROM tickets WHERE id=?"))
        self.assertTrue(SQL.search("INSERT OR IGNORE INTO releases(name) VALUES(?)"))
        self.assertTrue(SQL.search("UPDATE tickets SET x=1"))
        self.assertFalse(SQL.search("select a status for the ticket"))
        self.assertTrue(DIALECT.search("x COLLATE NOCASE"))

    def test_nothing_the_server_imports_pulls_in_the_wizards_database_rules(self):
        """dbrules.py may hold catalog SQL (WIZARD above) only because only the setup entry points import it."""
        entry_points = {STORAGE.parent / "cli.py", STORAGE.parent / "setup.py"}
        found = []
        for path in python_files():
            if path in WIZARD or path in entry_points:
                continue
            for n in ast.walk(ast.parse(path.read_text())):
                names = []
                if isinstance(n, ast.Import):
                    names = [a.name for a in n.names]
                elif isinstance(n, ast.ImportFrom):
                    names = [n.module or ""] + [f"{n.module or ''}.{a.name}" for a in n.names]
                if any(name.split(".")[-1] == "dbrules" for name in names):
                    found.append(f"{path.relative_to(ROOT)}:{n.lineno}")
        self.assertEqual(found, [])

    def test_the_wizard_import_lint_catches_an_import(self):
        for src in ("from lesto.storage import dbrules", "import lesto.storage.dbrules", "from .dbrules import x",
                    "from . import dbrules"):
            n = ast.parse(src).body[0]
            names = ([a.name for a in n.names] if isinstance(n, ast.Import)
                     else [n.module or ""] + [f"{n.module or ''}.{a.name}" for a in n.names])
            self.assertTrue(any(name.split(".")[-1] == "dbrules" for name in names), src)

    def test_handlers_import_nothing_from_sqlalchemy(self):
        for path in (ROOT / "server.py", STORAGE / "store.py"):
            tree = ast.parse(path.read_text())
            names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
            names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
            bad = [m for m in names if m.split(".")[0] == "sqlalchemy"]
            if path.name == "store.py":  # the Store maps driver errors; it may import sqlalchemy.exc only
                bad = [m for m in bad if m != "sqlalchemy.exc"]
            self.assertEqual(bad, [], path.name)


if __name__ == "__main__":
    unittest.main()
