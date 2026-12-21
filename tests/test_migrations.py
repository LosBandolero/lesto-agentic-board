"""The Alembic runner and its startup wiring (TKT-68; ADR-0010 §4, Appendix A.1 and A.2).

- legacy (pre-Alembic) databases are verified and stamped 0001_baseline at startup; a mismatch stays up as
  schema "unknown" with 503s and leaves the file untouched
- a database newer than the code, and pending revisions with LESTO_AUTO_MIGRATE=0, stay up with 503s; pending
  is picked up after `lesto db upgrade` without a restart
- a failing revision (test seam LESTO_TEST_EXTRA_VERSIONS) rolls back, closes the socket, exits non-zero after
  the back-off, never restores, and takes exactly one pre-migrate snapshot across retries
- a pre-flight refusal is schema "blocked"; a revision that breaks a foreign key is rolled back
- pre-migrate snapshots: outside the tiered prune, capped at 3, last among the recovery candidates
- the startup order: bind, then the instance lock, then the database
- `lesto db current|history|upgrade [--sql]|stamp`
"""
import contextlib
import hashlib
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from harness import (PYTHON, ROOT, Server, assert_safe, clean_env, free_port, load_server_module,
                     sqlite_only)

FIXTURES = ROOT / "tests" / "fixtures" / "legacy"
LEGACY = ("pre_tkt12.db", "pre_tkt18.db", "pre_workflow_id.db", "pre_tkt35.db", "ticketing.db", "extra_index.db")
HEAD = "0006_accounts"  # schema.HEAD_REVISION (test_schema_baseline checks the constant itself)

REVISION = '''\
"""Test-only revision for tests/test_migrations.py (never shipped)."""
from alembic import op

revision = {rev!r}
down_revision = "0006_accounts"
branch_labels = None
depends_on = None
{extra}

def upgrade():
{body}


def downgrade():
    pass
'''

REVISIONS = {
    # creates a table and a row; a clean upgrade
    "9000_test_ok": ("", """\
    op.execute("CREATE TABLE test_extra (id INTEGER PRIMARY KEY, note TEXT)")
    op.execute("INSERT INTO test_extra(note) VALUES ('migrated')")"""),
    # fails half-way: the table it created must be gone afterwards (transactional DDL)
    "9001_test_fail": ("", """\
    op.execute("CREATE TABLE half_done (id INTEGER PRIMARY KEY)")
    op.execute("INSERT INTO half_done(id) VALUES (1)")
    op.execute("UPDATE tickets SET title = 'clobbered'")
    raise RuntimeError("injected failure half-way through 9001_test_fail")"""),
    # its pre-flight refuses
    "9002_test_blocked": ('''
def preflight(conn):
    n = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    return [f"{n} ticket rows need a hand fix first"] if n else []
''', """\
    raise AssertionError("must never run: the pre-flight refused")"""),
    # records the PRAGMAs of the migration connection
    "9003_test_pragmas": ("", """\
    bind = op.get_bind()
    bind.exec_driver_sql("CREATE TABLE pragma_log (name TEXT, value TEXT)")
    for name in ("journal_mode", "synchronous", "foreign_keys", "busy_timeout", "legacy_alter_table"):
        value = bind.exec_driver_sql(f"PRAGMA {name}").scalar()
        bind.exec_driver_sql("INSERT INTO pragma_log VALUES (?, ?)", (name, str(value)))"""),
    # leaves a foreign key violation (foreign_keys is OFF during a revision, as for batch rebuilds)
    "9004_test_fk": ("", """\
    op.execute("INSERT INTO tickets(project_id, number, title, created_at, updated_at, status_since) "
               "VALUES (999, 1, 'orphan', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")"""),
}


def tmpdir(test):
    d = assert_safe(tempfile.mkdtemp(prefix="baton-test-"))
    test.addCleanup(shutil.rmtree, d, True)
    return d


def extra_versions(test, rev):
    """A versions dir holding one test-only revision, and the env that turns the seam on."""
    d = tmpdir(test) / "extra_versions"
    d.mkdir()
    extra, body = REVISIONS[rev]
    (d / f"{rev}.py").write_text(REVISION.format(rev=rev, extra=extra, body=body))
    return {"LESTO_TEST_SEAMS": "1", "LESTO_TEST_EXTRA_VERSIONS": str(d)}


def query(path, sql, params=()):
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as c:
        return c.execute(sql, params).fetchall()


def revision(path):
    return query(path, "SELECT version_num FROM alembic_version")


def tables(path):
    return {r[0] for r in query(path, "SELECT name FROM sqlite_master WHERE type='table'")}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def premigrate(d):
    return sorted((Path(d) / "backups").glob("lesto-premigrate-*.db"))


def tiered(d):
    return sorted(f for f in (Path(d) / "backups").glob("lesto-*.db") if "premigrate" not in f.name)


def wait_for(cond, timeout=10, step=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(step)
    return cond()


def port_open(port):
    with contextlib.closing(socket.socket()) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


class Spawned:
    """A server process that may never become healthy (the harness's start() needs ok=true)."""

    def __init__(self, test, srv):
        self.srv = srv
        self.proc = srv.spawn()
        test.addCleanup(self.close)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=15)

    def health(self):
        try:
            return self.srv.get("/api/health")
        except OSError:
            return None

    def wait_health(self, timeout=15):
        if not wait_for(lambda: self.health() is not None or self.proc.poll() is not None, timeout):
            raise AssertionError("no health answer:\n" + self.srv.log())
        h = self.health()
        if h is None:
            raise AssertionError(f"server exited with {self.proc.returncode}:\n{self.srv.log()}")
        return h


def db_cli(srv, *args, env=None):
    """`lesto db ...` the way bin/lesto runs it in a checkout: server.py db ... with this instance's settings."""
    e = srv.env()
    e.update(env or {})
    return subprocess.run([PYTHON, "-u", str(ROOT / "server.py"), "db", *args], cwd=srv.dir, env=e,
                          capture_output=True, text=True, timeout=60)


def seeded_server(test, **extra_env):
    """A server at head with one project and ticket, stopped; returns the Server (restart with other env)."""
    srv = Server()
    test.addCleanup(srv.cleanup)
    srv.start()
    srv.ok("POST", "/api/projects", {"key": "MG", "name": "Migrations"})
    srv.ok("POST", "/api/projects/MG/tickets", {"title": "keep me"})
    srv.stop()
    srv.extra_env = {"LESTO_FAILURE_BACKOFF_SECONDS": "0", **extra_env}
    return srv


@sqlite_only("pre-Alembic SQLite files")
class LegacyAdoption(unittest.TestCase):
    def test_every_legacy_fixture_is_stamped_at_startup(self):
        for name in LEGACY:
            with self.subTest(fixture=name):
                d = tmpdir(self)
                mod = load_server_module(d)
                shutil.copyfile(FIXTURES / name, mod.DB_PATH)
                before = query(mod.DB_PATH, "SELECT id, title, status FROM tickets ORDER BY id")
                state = mod.init_db()
                self.assertEqual((state.state, state.revision), ("current", HEAD), mod.logs)
                self.assertEqual(revision(mod.DB_PATH), [(HEAD,)])
                self.assertEqual(query(mod.DB_PATH, "SELECT id, title, status FROM tickets ORDER BY id"), before)
                self.assertEqual(query(mod.DB_PATH, "SELECT COUNT(*) FROM projects WHERE workflow_id IS NULL"), [(0,)])
                self.assertEqual(query(mod.DB_PATH, "PRAGMA journal_mode"), [("wal",)])
                self.assertTrue(any("stamped 0001_baseline" in m for m in mod.logs), mod.logs)
                # stamping takes no snapshot; the upgrade from the stamped 0001 to head takes one (TKT-119)
                self.assertEqual([f.name.split("-")[2] for f in premigrate(d)], ["0001_baseline"])
                self.assertEqual(len(tiered(d)), 1)  # the usual startup snapshot
                if name == "extra_index.db":
                    self.assertTrue(any("extra index" in m for m in mod.logs), mod.logs)
                    self.assertTrue(any("drops the user-added index user_tickets_assignee" in m for m in mod.logs),
                                    mod.logs)

    def test_legacy_db_served_over_http(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        shutil.copyfile(FIXTURES / "pre_tkt35.db", srv.db)
        srv.start()
        health = srv.get("/api/health")
        self.assertGreaterEqual(health["database"].pop("latency_ms"), 0)  # TKT-120
        self.assertEqual(health["database"], {"type": "sqlite", "schema": "current", "schema_revision": HEAD,
                                              "reachable": True})
        self.assertTrue(health["ok"])
        self.assertEqual(srv.get("/api/projects/DEMO")["workflow"], "Default")
        self.assertEqual(srv.get("/api/tickets/DEMO-4")["labels"], [], "malformed labels: [] since 0002")
        srv.ok("POST", "/api/projects", {"key": "NEW", "name": "after the stamp"})
        self.assertIn("stamped 0001_baseline", srv.log())

    def test_mismatching_legacy_db_is_unknown_and_untouched(self):
        srv = Server(extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0"})
        self.addCleanup(srv.cleanup)
        shutil.copyfile(FIXTURES / "pre_tkt35.db", srv.db)
        with contextlib.closing(sqlite3.connect(srv.db)) as c, c:
            c.execute("ALTER TABLE tickets ADD COLUMN estimate INTEGER")
        before = digest(srv.db)
        p = Spawned(self, srv)
        h = p.wait_health()
        self.assertFalse(h["ok"])
        self.assertEqual(h["database"]["schema"], "unknown")
        self.assertIn("tickets.estimate", h["database"]["schema_reason"])
        status, body = srv.request("GET", "/api/projects")
        self.assertEqual((status, body["schema"]), (503, "unknown"))
        status, _ = srv.request("POST", "/api/projects", {"key": "NO", "name": "no"})
        self.assertEqual(status, 503)
        p.close()
        self.assertEqual(digest(srv.db), before, "a refused database must not be written")
        self.assertFalse((srv.dir / "lesto.db-wal").exists() and (srv.dir / "lesto.db-wal").stat().st_size)
        self.assertEqual(srv.snapshots(), [], "no snapshot of a database we refused")
        self.assertNotIn("alembic_version", tables(srv.db))

    def test_restore_of_a_pre_alembic_snapshot_is_stamped_on_the_same_start(self):
        """A.2: auto-restore may pick an older-schema snapshot; it is adopted before serving."""
        srv = seeded_server(self)
        backups = srv.dir / "backups"
        for f in backups.glob("lesto-*.db"):
            f.unlink()
        shutil.copyfile(FIXTURES / "pre_tkt18.db", backups / "lesto-20260101-000000.db")
        with open(srv.db, "r+b") as f:
            f.write(b"\x00garbage" * 512)
        for suffix in ("-wal", "-shm"):
            (srv.dir / f"lesto.db{suffix}").unlink(missing_ok=True)
        srv.extra_env = {}
        srv.start()
        log = srv.log()
        self.assertIn("restored database from", log)
        self.assertIn("stamped 0001_baseline", log)
        self.assertEqual(srv.get("/api/health")["database"]["schema"], "current")
        self.assertEqual(query(srv.db, "SELECT key FROM projects ORDER BY key"), [("DEMO",), ("OPS",)])


@sqlite_only("reads or edits the SQLite file directly; a Postgres variant comes with TKT-121")
class States(unittest.TestCase):
    def test_database_newer_than_the_code(self):
        srv = seeded_server(self)
        with contextlib.closing(sqlite3.connect(srv.db)) as c, c:
            c.execute("UPDATE alembic_version SET version_num='9999_future'")
        before, snaps = digest(srv.db), srv.snapshots()
        p = Spawned(self, srv)
        h = p.wait_health()
        self.assertFalse(h["ok"])
        self.assertEqual(h["database"]["schema"], "newer")
        self.assertEqual(h["database"]["schema_revision"], "9999_future")
        for method, path, body in (("GET", "/api/projects", None), ("GET", "/api/meta", None),
                                   ("POST", "/api/projects/MG/tickets", {"title": "x"})):
            with self.subTest(path=path):
                status, out = srv.request(method, path, body)
                self.assertEqual(status, 503)
                self.assertEqual(out["schema"], "newer")
        req = urllib.request.Request(srv.url + "/api/projects")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        with cm.exception as e:
            self.assertEqual(e.headers.get("Retry-After"), "60")
        self.assertEqual(srv.request("GET", "/")[0], 200, "the board page itself still loads")
        p.close()
        self.assertEqual(digest(srv.db), before, "never downgraded, never written")
        self.assertEqual(srv.snapshots(), snaps)

    def test_auto_migrate_off_stays_pending_until_lesto_db_upgrade(self):
        seam = extra_versions(self, "9000_test_ok")
        srv = seeded_server(self, LESTO_AUTO_MIGRATE="0", LESTO_BACKUP_SECONDS="1", **seam)
        p = Spawned(self, srv)
        h = p.wait_health()
        self.assertEqual((h["ok"], h["database"]["schema"], h["database"]["schema_revision"]),
                         (False, "pending", HEAD))
        self.assertEqual(srv.request("GET", "/api/projects")[0], 503)
        self.assertEqual(premigrate(srv.dir), [], "pending: nothing taken, nothing run")
        self.assertNotIn("test_extra", tables(srv.db))

        r = db_cli(srv, "upgrade")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("schema: current 9000_test_ok", r.stdout)
        self.assertEqual(len(premigrate(srv.dir)), 1)
        self.assertIn(f"lesto-premigrate-{HEAD}-", premigrate(srv.dir)[0].name)
        self.assertTrue(wait_for(lambda: p.health()["database"]["schema"] == "current", timeout=10), srv.log())
        self.assertTrue(p.health()["ok"])
        self.assertEqual([t["title"] for t in srv.get("/api/projects/MG/tickets")], ["keep me"])
        self.assertEqual(query(srv.db, "SELECT note FROM test_extra"), [("migrated",)])

    def test_automatic_upgrade_takes_one_premigrate_snapshot(self):
        seam = extra_versions(self, "9000_test_ok")
        srv = seeded_server(self, **seam)
        srv.start()
        self.assertEqual(srv.get("/api/health")["database"]["schema_revision"], "9000_test_ok")
        snaps = premigrate(srv.dir)
        self.assertEqual(len(snaps), 1)
        self.assertEqual(revision(snaps[0]), [(HEAD,)], "the snapshot is the database before the upgrade")
        self.assertEqual(query(snaps[0], "SELECT title FROM tickets"), [("keep me",)])
        self.assertIn(f"migrating the database from {HEAD} to 9000_test_ok", srv.log())

    def test_failing_revision_rolls_back_and_exits_after_the_backoff(self):
        seam = extra_versions(self, "9001_test_fail")
        srv = seeded_server(self, **seam)
        tiered_before = tiered(srv.dir)
        rows_before = query(srv.db, "SELECT id, title, status FROM tickets ORDER BY id")
        srv.extra_env["LESTO_FAILURE_BACKOFF_SECONDS"] = "3"
        p = Spawned(self, srv)
        self.assertTrue(wait_for(lambda: "Exiting in 3s" in srv.log(), timeout=15), srv.log())
        self.assertIsNone(p.proc.poll(), "it backs off before exiting")
        self.assertFalse(port_open(srv.port), "the listening socket is closed during the back-off")
        self.assertEqual(p.proc.wait(timeout=15), 1)
        log = srv.log()
        self.assertIn("database migration failed", log)
        self.assertIn("injected failure", log)
        self.assertNotIn("restored database", log)
        self.assertEqual(list(srv.dir.glob("corrupt-*")), [])
        self.assertEqual(revision(srv.db), [(HEAD,)], "still at the previous revision")
        self.assertNotIn("half_done", tables(srv.db), "the failed revision's DDL rolled back")
        self.assertEqual(query(srv.db, "SELECT id, title, status FROM tickets ORDER BY id"), rows_before)
        self.assertEqual(len(premigrate(srv.dir)), 1)
        self.assertEqual(tiered(srv.dir), tiered_before, "no startup snapshot on a failed start")

        srv.extra_env["LESTO_FAILURE_BACKOFF_SECONDS"] = "0"  # launchd's retry
        again = srv.spawn()
        self.assertEqual(again.wait(timeout=30), 1)
        self.assertEqual(len(premigrate(srv.dir)), 1, "a retry from the same revision takes no new snapshot")
        self.assertIn(f"already exists for {HEAD}", srv.log())
        self.assertEqual(revision(srv.db), [(HEAD,)])

    def test_preflight_refusal_is_blocked(self):
        seam = extra_versions(self, "9002_test_blocked")
        srv = seeded_server(self, **seam)
        p = Spawned(self, srv)
        h = p.wait_health()
        self.assertEqual(h["database"]["schema"], "blocked")
        self.assertIn("9002_test_blocked: 1 ticket rows need a hand fix first", h["database"]["schema_reason"])
        self.assertEqual(srv.request("GET", "/api/projects")[0], 503)
        self.assertEqual(premigrate(srv.dir), [], "the pre-flight runs before the snapshot")
        self.assertIsNone(p.proc.poll())

    def test_fresh_database_runs_from_0001(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        srv.start()
        h = srv.get("/api/health")
        self.assertGreaterEqual(h["database"].pop("latency_ms"), 0)  # TKT-120
        self.assertEqual(h["database"], {"type": "sqlite", "schema": "current", "schema_revision": HEAD,
                                         "reachable": True})
        self.assertEqual(revision(srv.db), [(HEAD,)])
        self.assertEqual(premigrate(srv.dir), [])
        self.assertEqual(srv.get("/api/workflows")[0]["description"], "The standard ticket life.")


class RunnerUnit(unittest.TestCase):
    def setUp(self):
        self.d = tmpdir(self)

    def mod(self, **env):
        return load_server_module(self.d, LESTO_FAILURE_BACKOFF_SECONDS="0", **env)

    def test_pragmas_on_the_migration_connection(self):
        """A.2: the migration engine is as durable as the server; foreign_keys is off only inside a revision."""
        seam = extra_versions(self, "9003_test_pragmas")
        m = self.mod()
        m.init_db()
        with mock.patch.dict(os.environ, seam):
            state = m.ensure_schema()
        self.assertEqual(state.state, "current")
        got = dict(query(m.DB_PATH, "SELECT name, value FROM pragma_log"))
        self.assertEqual(got, {"journal_mode": "wal", "synchronous": "2", "foreign_keys": "0",
                               "busy_timeout": "10000", "legacy_alter_table": "0"})
        with contextlib.closing(m.connect()) as c:
            self.assertEqual(c.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(c.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_foreign_key_violation_rolls_the_revision_back(self):
        seam = extra_versions(self, "9004_test_fk")
        m = self.mod()
        m.init_db()
        with mock.patch.dict(os.environ, seam), self.assertRaises(m.migrations.MigrationFailed) as cm:
            m.ensure_schema()
        self.assertIn("foreign key violation", str(cm.exception))
        self.assertEqual(revision(m.DB_PATH), [(HEAD,)])
        self.assertEqual(query(m.DB_PATH, "SELECT COUNT(*) FROM tickets WHERE title='orphan'"), [(0,)])

    def test_premigrate_retention(self):
        m = self.mod(LESTO_BACKUP_KEEP_RECENT="0")
        m.init_db()
        m.BACKUP_DIR.mkdir(exist_ok=True)
        old = [m.BACKUP_DIR / f"lesto-premigrate-000{i}_old-2025010{i}-000000.db" for i in range(1, 4)]
        for f in old:
            shutil.copyfile(m.DB_PATH, f)
        new = m.premigrate_snapshot(HEAD)
        self.assertEqual([f.name for f in m.list_premigrate()], [new.name, old[2].name, old[1].name])
        self.assertFalse(old[0].exists(), "capped at 3")
        self.assertEqual(m.premigrate_snapshot(HEAD), new, "one per <from> revision: the same file back")
        self.assertEqual(len(m.list_premigrate()), 3)
        # outside the tiered prune: not listed, not pruned even with KEEP_RECENT=0 and a year-old timestamp
        self.assertTrue(all("premigrate" not in f.name for f in m.list_backups()))
        m.prune_backups()
        self.assertEqual(len(m.list_premigrate()), 3)
        # last-resort recovery candidates, after every normal snapshot
        cands = m.recovery_candidates()
        self.assertEqual(cands[-3:], m.list_premigrate())
        self.assertTrue(all("premigrate" not in f.name for f in cands[:-3]))

    def test_lock_keys_are_per_database_schema_and_purpose(self):
        from lesto.storage.migrations.config import lock_key
        k = lock_key("lesto", "public", "migrate")
        self.assertEqual(k, lock_key("lesto", "public", "migrate"))
        self.assertTrue(-2**63 <= k < 2**63)
        self.assertEqual(len({k, lock_key("lesto", "other", "migrate"), lock_key("lesto", "public", "write"),
                              lock_key("other", "public", "migrate")}), 4)

    def test_head_is_known_without_alembic(self):
        """The normal start (current == head) never imports Alembic (ADR-0010 §4 step 6)."""
        m = self.mod()
        m.init_db()
        code = ("import importlib.util, sys; spec = importlib.util.spec_from_file_location('srv', 'server.py'); "
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); m.init_db(); "
                "print('alembic' in sys.modules, m.SCHEMA_STATE.state)")
        r = subprocess.run([PYTHON, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60,
                           env=clean_env(LESTO_DB=m.DB_PATH, LESTO_PORT=free_port()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.strip().endswith("False current"), r.stdout)


@sqlite_only("the SQLite flock, SQLite version and file fixtures")
class StartupOrder(unittest.TestCase):
    def test_port_is_bound_before_the_database_is_touched(self):
        """A second server on a busy port exits before it adopts, stamps, locks or snapshots anything."""
        first = Server()
        self.addCleanup(first.cleanup)
        first.start()
        dup = Server(port=first.port)
        self.addCleanup(dup.cleanup)
        shutil.copyfile(FIXTURES / "pre_tkt18.db", dup.db)
        before = digest(dup.db)
        proc = dup.spawn()
        try:
            self.assertTrue(wait_for(lambda: "cannot listen" in dup.log()), dup.log())
        finally:
            proc.kill()
            proc.wait()
        self.assertEqual(digest(dup.db), before)
        self.assertEqual(sorted(p.name for p in dup.dir.iterdir()), ["lesto.db", "server.log"])

    def test_instance_lock_stops_a_second_server_on_another_port(self):
        """A.2: same DB, other port: it fails at the flock and touches nothing (no quarantine, no restore)."""
        first = Server()
        self.addCleanup(first.cleanup)
        first.start()
        snaps = first.snapshots()
        second = Server(workdir=first.dir, extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0"})
        second.log_path = first.dir / "second.log"
        proc = second.spawn()
        self.assertEqual(proc.wait(timeout=30), 1)
        self.assertIn("lesto.lock is locked", second.log())
        self.assertFalse(port_open(second.port))
        self.assertEqual(first.snapshots(), snaps)
        self.assertEqual(list(first.dir.glob("corrupt-*")), [])
        self.assertTrue(first.get("/api/health")["ok"])

    def test_old_sqlite_is_refused_before_the_bind(self):
        d = tmpdir(self)
        m = load_server_module(d, LESTO_FAILURE_BACKOFF_SECONDS="0")
        port = m.PORT
        with mock.patch.object(m.migrations, "sqlite_ok", return_value=False):
            self.assertEqual(m.main(), 2)
        self.assertTrue(any("too old" in line for line in m.logs), m.logs)
        self.assertFalse(m.DB_PATH.exists())
        with contextlib.closing(socket.socket()) as s:
            s.bind(("127.0.0.1", port))  # free: it never bound

    def test_sqlite_version_rule(self):
        from lesto.storage import runner
        self.assertTrue(runner.sqlite_ok("3.35.0"))
        self.assertTrue(runner.sqlite_ok("3.54.1"))
        self.assertFalse(runner.sqlite_ok("3.34.1"))


@sqlite_only("reads or edits the SQLite file directly; a Postgres variant comes with TKT-121")
class DbCommand(unittest.TestCase):
    def setUp(self):
        self.srv = seeded_server(self)

    def test_current_and_history(self):
        r = db_cli(self.srv, "current")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"revision: {HEAD}", r.stdout)
        self.assertIn("schema:   current", r.stdout)
        r = db_cli(self.srv, "history")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("0001_baseline", r.stdout)

    def test_current_reports_newer_and_legacy(self):
        with contextlib.closing(sqlite3.connect(self.srv.db)) as c, c:
            c.execute("UPDATE alembic_version SET version_num='9999_future'")
        self.assertIn("schema:   newer", db_cli(self.srv, "current").stdout)
        shutil.copyfile(FIXTURES / "pre_tkt12.db", self.srv.db)
        for suffix in ("-wal", "-shm"):
            (self.srv.dir / f"lesto.db{suffix}").unlink(missing_ok=True)
        self.assertIn("schema:   pending (pre-Alembic", db_cli(self.srv, "current").stdout)

    def test_upgrade_sql(self):
        r = db_cli(self.srv, "upgrade", "--sql")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing to do", r.stdout)
        r = db_cli(self.srv, "upgrade", "--sql", "--url", "postgresql://lesto:CANARY-pw@db.example/lesto")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("CREATE TABLE projects", r.stdout)
        self.assertIn("alembic_version", r.stdout)
        self.assertNotIn("CANARY", r.stdout + r.stderr)
        seam = extra_versions(self, "9000_test_ok")
        r = db_cli(self.srv, "upgrade", "--sql", env=seam)
        self.assertIn("CREATE TABLE test_extra", r.stdout)
        self.assertNotIn("CREATE TABLE IF NOT EXISTS projects", r.stdout, "only what is pending")
        self.assertEqual(revision(self.srv.db), [(HEAD,)], "--sql never touches the database")

    def test_upgrade_adopts_a_legacy_database(self):
        shutil.copyfile(FIXTURES / "pre_workflow_id.db", self.srv.db)
        for suffix in ("-wal", "-shm"):
            (self.srv.dir / f"lesto.db{suffix}").unlink(missing_ok=True)
        r = db_cli(self.srv, "upgrade")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"schema: current {HEAD}", r.stdout)
        self.assertEqual(revision(self.srv.db), [(HEAD,)])

    def test_stamp_is_guarded(self):
        r = db_cli(self.srv, "stamp", HEAD)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--force", r.stderr)
        r = db_cli(self.srv, "stamp", "9999_future", "--force")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not a revision this code knows", r.stderr)
        self.srv.extra_env = {}
        self.srv.start()
        r = db_cli(self.srv, "stamp", HEAD, "--force")
        self.assertEqual(r.returncode, 2)
        self.assertIn("server is running", r.stderr)
        self.srv.stop()
        with contextlib.closing(sqlite3.connect(self.srv.db)) as c, c:
            c.execute("DELETE FROM alembic_version")
        r = db_cli(self.srv, "stamp", HEAD, "--force")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(revision(self.srv.db), [(HEAD,)])

    def test_bin_lesto_and_python_m_lesto_route_db(self):
        """In a checkout bin/lesto (stdlib, maybe the system python) hands `db` to server.py in .venv; the
        package's `lesto db` (python -m lesto) loads the server itself."""
        e = self.srv.env()
        r = subprocess.run([str(ROOT / "bin" / "lesto"), "db", "current"], env=e, capture_output=True, text=True,
                           timeout=60, cwd=self.srv.dir)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("schema:   current", r.stdout)
        r = subprocess.run([PYTHON, "-m", "lesto", "db", "current"], env=e, capture_output=True, text=True,
                           timeout=60, cwd=ROOT)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("schema:   current", r.stdout)


if __name__ == "__main__":
    unittest.main()
