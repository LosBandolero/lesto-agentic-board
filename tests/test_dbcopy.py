"""`lesto db copy` (TKT-124, ADR-0010 §9): an instance moved between backends with nothing lost, verified.

On every run (SQLite): SQLite -> SQLite round trip (identical /api/export and per-table checksums, ids continue
after the copy), each refusal (a non-empty target, a running source or target, a source not at head, the same
database), an interrupted copy (fault injected inside the copy transaction: an exception, a kill -9, a changed
value the checksum must catch) leaves the target path empty, the six legacy fixtures (migrated to head) as
sources, the canary password never printed, and the canonical row encoding.

On a Postgres run (LESTO_TEST_DATABASE_URL): SQLite -> PostgreSQL -> SQLite round trip with identical exports and
checksums, identity sequences continuing after MAX(id), the lease refusals, a non-empty PostgreSQL target, an
interrupted copy leaving the database without data, the legacy fixtures through PostgreSQL, and the canary
with a real role.

Events, tokens and retired_project_keys arrived with revision 0004 (TKT-139): every table of schema.metadata is
copied and checksummed generically. seed() puts a row in each (directly, until their handlers land), and meta is
compared apart, because a copy rotates the epoch (ADR-0009 A.4) and keeps the rest of it.
"""
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import harness
from harness import PYTHON, ROOT, Server, assert_safe, clean_env, postgres_only

if str(ROOT) not in harness.sys.path:
    harness.sys.path.insert(0, str(ROOT))

from lesto.storage import dbcopy, runner, schema  # noqa: E402

LEGACY = ROOT / "tests" / "fixtures" / "legacy"


def tempdir(case, prefix="lesto-copy-"):
    d = assert_safe(tempfile.mkdtemp(prefix=prefix))
    case.addCleanup(shutil.rmtree, d, True)
    return d


def run_copy(source, target, *extra, env=None, data_dir=None):
    """`python -m lesto db copy` in a clean environment (no LESTO_*/PG*; the data dir a temp dir)."""
    data = data_dir or assert_safe(tempfile.mkdtemp(prefix="lesto-copy-data-"))
    try:
        e = clean_env(LESTO_DATA_DIR=data, **(env or {}))
        return subprocess.run([PYTHON, "-m", "lesto", "db", "copy", "--from", str(source), "--to", str(target),
                               *extra], cwd=ROOT, env=e, capture_output=True, text=True, timeout=180)
    finally:
        if data_dir is None:
            shutil.rmtree(data, ignore_errors=True)


ADMIN_TOKEN = "lsto_" + "c0py" * 11


def seed(srv):
    """Data in every table: a custom workflow with selected access, an archived project, labels (case, Unicode,
    commas), a parent created after its child, links, comments, releases and history."""
    ok = srv.ok
    ok("POST", "/api/projects", {"key": "AB", "name": "Alpha Beta", "description": "dé\nscription"})
    ok("POST", "/api/projects", {"key": "ZZ", "name": "Zed"})
    wf = ok("POST", "/api/workflows", {"name": "Kanban ✓", "description": "", "visibility": "selected",
                                       "projects": ["ZZ"], "statuses": [
                                           {"id": "todo", "label": "To do", "color": "#111111", "kind": "waiting"},
                                           {"id": "doing", "label": "Doing", "color": "#222222", "kind": "active"},
                                           {"id": "done", "label": "Done", "color": "#333333", "kind": "finished"}]})
    ok("POST", "/api/projects/ZZ/workflow", {"workflow": wf["id"], "actor": "seed"})
    child = ok("POST", "/api/projects/AB/tickets", {"title": "child first", "labels": "Bug,ÄRGER,release, notes",
                                                     "assignee": "leo", "priority": "high"})
    parent = ok("POST", "/api/projects/AB/tickets", {"title": "parent later", "type": "epic", "description": ""})
    ok("PATCH", f"/api/tickets/{child['key']}", {"parent": parent["key"], "actor": "seed"})
    third = ok("POST", "/api/projects/AB/tickets", {"title": "blocked one", "labels": "bug"})
    ok("PATCH", f"/api/tickets/{third['key']}", {"blocked_by": child["key"], "actor": "seed"})
    ok("POST", f"/api/tickets/{child['key']}/comments", {"body": "first ✓", "author": "kenji"})
    ok("POST", f"/api/tickets/{parent['key']}/comments", {"body": "second\n\nwith lines", "author": "nora"})
    ok("PATCH", f"/api/tickets/{parent['key']}", {"status": "done", "actor": "seed"})
    ok("POST", "/api/projects/AB/release", {"name": "v1", "actor": "seed"})
    ok("POST", "/api/projects/ZZ/tickets", {"title": "zed ticket", "status": "doing"})
    ok("DELETE", f"/api/tickets/{third['key']}?actor=seed")
    last = ok("POST", "/api/projects/AB/tickets", {"title": "after a delete"})
    ok("PATCH", f"/api/tickets/{last['key']}", {"blocked_by": f"{child['key']},{parent['key']}", "actor": "seed"})
    ok("PATCH", "/api/projects/ZZ", {"archived": True})
    # Rows of 0004's tables that no handler writes yet (TKT-107, TKT-84, TKT-115 wire them): one of each, so they
    # are copied and checksummed with data in them; idempotency_keys must be dropped.
    event = ("INSERT INTO events (type, occurred_at, project, subject_type, subject_key, actor_principal, actor_agent, "
             "request_id, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)")
    srv.sql(event, ("ticket.created", "2026-11-11T10:00:00Z", "AB", "ticket", "AB-1", "local", "seed", "0a1b2c3d",
                    '{"ticket": {"key": "AB-1", "title": "child first ✓"}}'))
    srv.sql(event, ("label.renamed", "2026-11-11T10:00:01Z", None, "label", "bug", None, None, "0a1b2c3e", "{}"))
    srv.sql("INSERT INTO tokens (name, secret_hash, scope, principal, created_at) VALUES (?, ?, ?, ?, ?)",
            ("ci-nightly", "ab" * 32, "write", "ci-nightly", "2026-11-11T10:00:00Z"))
    srv.sql("INSERT INTO retired_project_keys (key, retired_at) VALUES (?, ?)", ("OLD", "2026-11-11T10:00:00Z"))
    # 0005's tables (TKT-231): a person with a cursor, an alias, an owned project and a log row. They are copied.
    srv.sql("INSERT INTO people (name, name_key, telegram_chat_id, enabled, cursor_seq, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", ("Maya", "maya", "100001", True, 2, "2026-11-11T10:00:00Z"))
    srv.sql("INSERT INTO person_aliases (person_id, alias, alias_key) SELECT id, ?, ? FROM people", ("M. K.", "m. k."))
    srv.sql("INSERT INTO person_projects (person_id, project_id) SELECT people.id, projects.id FROM people, projects "
            "WHERE projects.key = 'AB'")
    srv.sql("INSERT INTO notification_log (person_id, event_seq, outcome, detail, created_at) "
            "SELECT id, ?, ?, ?, ? FROM people", (1, "skipped_old", "older than 24 h", "2026-11-11T10:00:00Z"))
    # 0006's tables (TKT-242): a user, a token it owns and a session. They are copied too.
    srv.sql("INSERT INTO users (username, username_key, password_hash, role, created_at, password_changed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", ("Alice", "alice", "scrypt$x", "member", "2026-11-11T10:00:00Z",
                                           "2026-11-11T10:00:00Z"))
    srv.sql("UPDATE tokens SET user_id = (SELECT id FROM users)")
    # The first user ends token-free mode (TKT-243), so from here on the tests need a token: an admin service token.
    srv.sql("INSERT INTO tokens (name, secret_hash, scope, principal, created_at) VALUES (?, ?, ?, ?, ?)",
            ("copy-admin", hashlib.sha256(ADMIN_TOKEN.encode()).hexdigest(), "admin", "copy-admin",
             "2026-11-11T10:00:00Z"))
    srv.token = ADMIN_TOKEN
    srv.sql("INSERT INTO sessions (token_hash, user_id, created_at, last_seen_at, expires_at) "
            "SELECT ?, id, ?, ?, ? FROM users", ("ef" * 32, "2026-11-11T10:00:00Z", "2026-11-11T10:00:00Z",
                                                  "2026-12-11T10:00:00Z"))
    srv.sql("INSERT INTO idempotency_keys (principal, key, request_hash, status, body, headers, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)", ("local", "k1", "cd" * 32, 201, "{}", "{}", "2026-11-11T10:00:00Z"))


def export(srv):
    out = srv.get("/api/export")
    out.pop("exported_at")
    return out


def max_ids(srv):
    return {t: srv.sql(f"SELECT MAX(id) FROM {t}")[0][0] for t in ("tickets", "comments", "history")}


def without_meta(sums):
    """Checksums of every table but meta, whose epoch a copy rotates (sqlite_meta compares the rest), and sessions,
    which a copy ends on the target (TKT-243; the round-trip tests count them on both sides)."""
    return {t: v for t, v in sums.items() if t not in ("meta", "sessions")}


def sqlite_checksums(path):
    from lesto.storage import engine as engines
    from lesto.storage.store import Store
    engine = engines.sqlite_readonly_engine(path)
    try:
        with Store(engine).read() as tx:
            return without_meta(dbcopy.checksums(tx._connection))
    finally:
        engine.dispose()


def sqlite_meta(path):
    import sqlite3
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        return dict(conn.execute("SELECT key, value FROM meta"))


def migrated_fixture(case, name):
    """A copy of a legacy fixture, adopted and migrated to head (the source of a copy must be at head)."""
    d = tempdir(case, "lesto-copy-fixture-")
    path = d / "lesto.db"
    shutil.copyfile(LEGACY / name, path)
    state = runner.ensure_schema(path, log=lambda _m: None)
    case.assertEqual(state.state, "current", f"{name}: {state.reason}")
    return path


def fixtures():
    return sorted(p.name for p in LEGACY.glob("*.db"))


class CopyCase(unittest.TestCase):
    def server(self, **kw):
        srv = Server(**kw)
        self.addCleanup(srv.cleanup)
        return srv

    def seeded_sqlite(self):
        srv = self.server(dialect="sqlite")
        srv.start()
        seed(srv)
        before = export(srv)
        srv.stop()
        return srv, before

    def assert_copied(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("verified:", r.stdout)
        self.assertIn("counts and checksums identical", r.stdout)


class CopyOnSqlite(CopyCase):
    def test_round_trip_keeps_export_checksums_and_ids_continue(self):
        src, before = self.seeded_sqlite()
        dst = self.server(dialect="sqlite")
        r = run_copy(src.db, dst.db)
        self.assert_copied(r)
        for table in ("workflows", "projects", "tickets", "ticket_labels", "comments", "history", "links",
                      "releases", "workflow_access"):
            self.assertIn(f"  {table}", r.stdout)
        self.assertIn(f"schema: {schema.HEAD_REVISION} on both", r.stdout)
        sums = sqlite_checksums(src.db)
        self.assertEqual({t for t, (rows, _) in sums.items() if not rows}, set(), "the seed fills every table")
        self.assertEqual(sqlite_checksums(dst.db), sums)
        self.assertEqual(src.sql("SELECT * FROM comments ORDER BY id"), dst.sql("SELECT * FROM comments ORDER BY id"))
        # ADR-0009 A.4: a new epoch on the target, the same instance; idempotency rows dropped; events keep seqs
        src_meta, dst_meta = sqlite_meta(src.db), sqlite_meta(dst.db)
        self.assertNotEqual(dst_meta.pop("epoch"), src_meta.pop("epoch"))
        self.assertEqual(dst_meta, src_meta)
        self.assertIn("epoch: rotated", r.stdout)
        self.assertEqual(dst.sql("SELECT COUNT(*) FROM idempotency_keys"), [(0,)])
        self.assertIn("idempotency rows: dropped (idempotency_keys)", r.stdout)
        self.assertNotIn("ab" * 32, r.stdout + r.stderr, "a token hash is never printed")
        self.assertEqual([p for p in dst.dir.rglob("*.json")], [], "db copy writes no JSON")
        self.assertEqual(dst.sql("SELECT seq FROM events ORDER BY seq"), src.sql("SELECT seq FROM events ORDER BY seq"))
        # TKT-243 (ADR-0017 amendment): sessions end with the epoch; users and tokens are copied
        self.assertEqual(src.sql("SELECT COUNT(*) FROM sessions"), [(1,)])
        self.assertEqual(dst.sql("SELECT COUNT(*) FROM sessions"), [(0,)])
        self.assertIn("sessions: 1 ended", r.stdout)
        self.assertEqual(dst.sql("SELECT username FROM users"), [("Alice",)])
        # the copy has users: marked in the target's data dir, so its server fails closed when it can't ask
        self.assertTrue((dst.dir / "users-exist").is_file())
        self.assertIn(f"users: 1 copied; marked in {dst.dir / 'users-exist'}", r.stdout)
        self.assertNotIn("users-exist", [p.name for p in src.dir.iterdir()], "seeded by SQL: the source has none")
        dst.start()
        self.assertEqual(dst.request("GET", "/api/projects")[0], 401, "the copy has a user: still accounts mode")
        dst.token = ADMIN_TOKEN
        self.assertEqual(dst.request("GET", "/api/projects")[0], 200)
        self.assertEqual(export(dst), before)
        top = max_ids(dst)
        t = dst.ok("POST", "/api/projects/AB/tickets", {"title": "after the copy"})
        dst.ok("POST", f"/api/tickets/{t['key']}/comments", {"body": "new"})
        self.assertEqual(t["key"], "AB-5", "next_number continues")
        self.assertEqual(dst.sql("SELECT MAX(id) FROM tickets")[0][0], top["tickets"] + 1)
        self.assertEqual(dst.sql("SELECT MAX(id) FROM comments")[0][0], top["comments"] + 1)
        self.assertGreater(dst.sql("SELECT MAX(id) FROM history")[0][0], top["history"])
        self.assertEqual([p.name for p in dst.dir.glob(".lesto.db.copy-*")], [], "no temporary file left")

    def test_refuses_a_non_empty_target(self):
        src, _ = self.seeded_sqlite()
        dst = self.server(dialect="sqlite")
        dst.start()
        dst.ok("POST", "/api/projects", {"key": "KEEP", "name": "mine"})
        dst.stop()
        before = sqlite_checksums(dst.db)
        r = run_copy(src.db, dst.db)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("not empty", r.stderr)
        self.assertEqual(sqlite_checksums(dst.db), before, "the target is untouched")

    def test_refuses_while_a_server_runs_on_the_source_or_the_target(self):
        src, _ = self.seeded_sqlite()
        src.start()
        target = tempdir(self) / "lesto.db"
        r = run_copy(src.db, target)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("source: a server is running", r.stderr)
        self.assertFalse(target.exists())
        src.stop()
        busy = self.server(dialect="sqlite")
        busy.start()  # a server on the target's directory (its lesto.lock), still with no data of ours
        r = run_copy(src.db, busy.dir / "other.db")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("target: a server is running", r.stderr)
        self.assertFalse((busy.dir / "other.db").exists())

    def test_refuses_a_running_source_named_through_a_symlinked_folder(self):
        """TKT-113: the lock is the real folder's, so an alias of the source's folder doesn't miss it."""
        src, _ = self.seeded_sqlite()
        src.start()
        alias = tempdir(self) / "alias"
        alias.symlink_to(src.dir, target_is_directory=True)
        target_dir = tempdir(self)
        r = run_copy(alias / "lesto.db", target_dir / "lesto.db")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("source: a server is running", r.stderr)
        self.assertFalse((target_dir / "lesto.db").exists())
        self.assertFalse((alias / "lesto.lock").is_symlink())
        # and a target named through an alias of a busy folder is refused the same way
        src.stop()
        busy = self.server(dialect="sqlite")
        busy.start()
        busy_alias = tempdir(self) / "busy-alias"
        busy_alias.symlink_to(busy.dir, target_is_directory=True)
        r = run_copy(src.db, busy_alias / "other.db")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("target: a server is running", r.stderr)
        self.assertFalse((busy.dir / "other.db").exists())

    def test_refuses_a_source_not_at_head_and_the_same_database(self):
        d = tempdir(self)
        legacy = d / "old.db"
        shutil.copyfile(LEGACY / "pre_tkt35.db", legacy)
        r = run_copy(legacy, d / "new.db")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("lesto db upgrade", r.stderr)
        self.assertFalse((d / "new.db").exists())
        src, _ = self.seeded_sqlite()
        r = run_copy(src.db, f"sqlite:///{src.db}")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("same database", r.stderr)
        r = run_copy(d / "missing.db", d / "new.db")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_an_interrupted_copy_leaves_the_target_empty(self):
        src, before = self.seeded_sqlite()
        seams = {"LESTO_TEST_SEAMS": "1"}
        for action in ("raise", "kill", "corrupt"):
            with self.subTest(action=action):
                d = tempdir(self)
                target = d / "lesto.db"
                r = run_copy(src.db, target, env={**seams, dbcopy.FAULT_VAR: f"tickets:{action}"})
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertFalse(target.exists(), "the target path never holds a partial copy")
                self.assertNotIn("verified:", r.stdout)
                if action == "corrupt":
                    self.assertIn("tickets: checksums differ", r.stderr)
                if action != "kill":  # a kill -9 can't clean up; its temporary file is never the target path
                    self.assertEqual(list(d.glob(".lesto.db.copy-*")), [])
                # the seam is off without LESTO_TEST_SEAMS=1, and a rerun into the same path works
                self.assert_copied(run_copy(src.db, target, env={dbcopy.FAULT_VAR: f"tickets:{action}"}))
                self.assertEqual(sqlite_checksums(target), sqlite_checksums(src.db))
        srv = self.server(dialect="sqlite", workdir=d)
        srv.start()
        srv.token = ADMIN_TOKEN
        self.assertEqual(export(srv), before)

    def test_every_legacy_fixture_copies_after_migration(self):
        names = fixtures()
        self.assertEqual(len(names), 6)
        for name in names:
            with self.subTest(fixture=name):
                path = migrated_fixture(self, name)
                target = tempdir(self) / "lesto.db"
                r = run_copy(path, target)
                self.assert_copied(r)
                self.assertEqual(sqlite_checksums(target), sqlite_checksums(path))
                self.assertFalse((target.parent / "users-exist").exists(), "no users, no marker")
                self.assertNotIn("users:", r.stdout)

    def test_canary_password_is_never_printed(self):
        """A target URL with a password (also percent-encoded @ and :), or one from --to-password-file, at a
        closed local port: the copy fails, and no output line holds the password."""
        src, _ = self.seeded_sqlite()
        port = harness.free_port()
        pw = f"CANARY-{secrets.token_hex(8)}@:x"
        from urllib.parse import quote
        secret = tempdir(self) / "pw"
        secret.write_text(pw + "\n")
        secret.chmod(0o600)
        runs = [run_copy(src.db, f"postgresql://lesto:{quote(pw, safe='')}@127.0.0.1:{port}/lesto_x"),
                run_copy(src.db, f"postgresql://lesto@127.0.0.1:{port}/lesto_x", "--to-password-file", str(secret)),
                run_copy(f"postgresql://lesto:{quote(pw, safe='')}@127.0.0.1:{port}/lesto_x", src.dir / "b.db"),
                run_copy(src.db, f"postgresql://lesto:{quote(pw, safe='')}@127.0.0.1:{port}/lesto_x#frag")]
        secret.chmod(0o644)  # TKT-194: an exposed password file is refused (exit 2) before anything is read
        runs.append(run_copy(src.db, f"postgresql://lesto@127.0.0.1:{port}/lesto_x", "--to-password-file",
                             str(secret)))
        self.assertEqual(runs[-1].returncode, 2, runs[-1].stdout + runs[-1].stderr)
        self.assertIn(f"chmod 600 {secret}", runs[-1].stderr)
        for r in runs:
            self.assertIn(r.returncode, (1, 2), r.stdout + r.stderr)
            for form in (pw, quote(pw, safe=""), pw.split("@")[0]):
                self.assertNotIn(form, r.stdout + r.stderr)

    def test_retired_project_keys_are_copied_once_the_table_exists(self):
        if dbcopy.RETIRED_KEYS_TABLE not in schema.metadata.tables:
            self.skipTest("retired_project_keys arrives with ADR-0009's revision (TKT-139); every metadata table "
                          "is copied and checksummed, so it is covered then")
        src, _ = self.seeded_sqlite()
        src.start()
        src.ok("DELETE", "/api/projects/ZZ?actor=seed")
        src.stop()
        retired = src.sql(f"SELECT * FROM {dbcopy.RETIRED_KEYS_TABLE}")
        self.assertTrue(retired)
        dst = self.server(dialect="sqlite")
        self.assert_copied(run_copy(src.db, dst.db))
        self.assertEqual(dst.sql(f"SELECT * FROM {dbcopy.RETIRED_KEYS_TABLE}"), retired)


class Encoding(unittest.TestCase):
    """The dialect-neutral row encoding (ADR-0010 §9 step 6)."""

    def test_canonical_values(self):
        from sqlalchemy import Boolean, Column, Float, Integer, MetaData, Table, Text, JSON
        t = Table("t", MetaData(), Column("id", Integer, primary_key=True), Column("s", Text),
                  Column("b", Boolean), Column("j", JSON), Column("f", Float), Column("at", schema.UtcTimestamp))
        utc = datetime(2026, 11, 11, 9, 30, 5, tzinfo=timezone.utc)
        plus2 = utc.astimezone(timezone(timedelta(hours=2)))
        a = dbcopy.canonical_row(t, {"id": 1, "s": None, "b": True, "j": {"b": 1, "a": [2, 1]}, "f": 0, "at": utc})
        b = dbcopy.canonical_row(t, {"id": 1, "s": None, "b": True, "j": {"a": [2, 1], "b": 1}, "f": 0.0, "at": plus2})
        self.assertEqual(a, b, "key order, int/float spelling and the zone of the same instant don't matter")
        self.assertEqual(json.loads(a), [1, None, True, '{"a":[2,1],"b":1}', "0.0", "2026-11-11T09:30:05.000000Z"])
        empty = dbcopy.canonical_row(t, {"id": 1, "s": "", "b": False, "j": [], "f": 1.5, "at": None})
        self.assertNotEqual(empty, a)
        self.assertEqual(json.loads(empty)[1:3], ["", False], "NULL is not the empty string; false is false")
        with self.assertRaises(ValueError):
            dbcopy.canonical_row(t, {"id": 1, "s": "", "b": False, "j": [], "f": 1.5, "at": datetime(2026, 1, 1)})

    def test_copied_tables_skip_idempotency_and_follow_dependencies(self):
        names = [t.name for t in dbcopy.copied_tables()]
        self.assertEqual(set(names), set(schema.metadata.tables) - dbcopy.SKIP_TABLES)
        self.assertLess(names.index("workflows"), names.index("projects"))
        self.assertLess(names.index("projects"), names.index("tickets"))
        self.assertLess(names.index("tickets"), names.index("comments"))

    def test_epoch_rotation_is_wired_before_events_land(self):
        """ADR-0009 A.4 / ADR-0010 §9 step 7: a copy writes a new epoch once events exist. Until it is wired, the copy
        refuses such a schema (Copier.copy), and this guard names the work."""
        has_events = bool(dbcopy.EPOCH_TABLES & set(schema.metadata.tables))
        self.assertTrue(dbcopy.EPOCH_ROTATION_WIRED or not has_events,
                        "events exist: wire the epoch rotation in lesto/storage/dbcopy.py (TKT-124 follow-up)")


# ---------------------------------------------------------------- PostgreSQL

def pg_checksums(pg, database):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    engine = create_engine(pg.url_for(database), poolclass=NullPool, hide_parameters=True)
    try:
        with engine.connect() as conn:
            return without_meta(dbcopy.checksums(conn))
    finally:
        engine.dispose()


@postgres_only("db copy into and out of PostgreSQL")
class CopyOnPostgres(CopyCase):
    def setUp(self):
        self.pg = harness.postgres()

    def empty_db(self):
        name = self.pg.empty()
        self.addCleanup(self.pg.drop, name)
        return name

    def tables(self, database):
        return self.pg.scalar(database, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")

    def test_sqlite_to_postgres_to_sqlite_round_trip(self):
        src, before = self.seeded_sqlite()
        sums = sqlite_checksums(src.db)
        database = self.empty_db()
        url = self.pg.dsn(database)
        data = tempdir(self)   # the data dir of the instance that moves to PostgreSQL
        r = run_copy(src.db, url, data_dir=data)
        self.assert_copied(r)
        self.assertTrue((data / "users-exist").is_file(), "a PostgreSQL target: marked in this instance's data dir")
        self.assertIn("users: 1 copied; marked in", r.stdout)
        self.assertIn("identity sequences: next id = MAX(id)+1", r.stdout)
        self.assertEqual(pg_checksums(self.pg, database), sums)

        self.assertEqual(self.pg.scalar(database, "SELECT count(*) FROM sessions"), 0, "sessions end with the epoch")
        self.assertEqual(self.pg.scalar(database, "SELECT count(*) FROM users"), 1)
        on_pg = self.server(dialect="postgresql", database=database)
        on_pg.start()   # the token after the start: while the database connects, a presented token is a 503
        on_pg.token = ADMIN_TOKEN
        self.assertEqual(export(on_pg), before)
        busy = run_copy(url, tempdir(self) / "lesto.db")  # the running server holds the lease
        self.assertEqual(busy.returncode, 2, busy.stdout + busy.stderr)
        self.assertIn("lease", busy.stderr)
        on_pg.stop()

        back = self.server(dialect="sqlite")
        self.assert_copied(run_copy(url, back.db))
        # the server on PostgreSQL was used with the admin token, so that token's last_used_at moved on
        got = sqlite_checksums(back.db)
        self.assertEqual({t: v for t, v in got.items() if t != "tokens"},
                         {t: v for t, v in sums.items() if t != "tokens"})
        columns = "id, name, secret_hash, scope, principal, user_id, created_at, revoked_at"
        self.assertEqual(back.sql(f"SELECT {columns} FROM tokens ORDER BY id"),
                         src.sql(f"SELECT {columns} FROM tokens ORDER BY id"))
        self.assertEqual(src.sql("SELECT * FROM history ORDER BY id"), back.sql("SELECT * FROM history ORDER BY id"))
        back.start()
        back.token = ADMIN_TOKEN
        self.assertEqual(export(back), before)

        for srv in (on_pg, back):  # the next ids continue after the copy on both backends
            if srv.proc is None:
                srv.token = None
                srv.start()
                srv.token = ADMIN_TOKEN
            top = max_ids(srv)
            t = srv.ok("POST", "/api/projects/AB/tickets", {"title": "next"})
            srv.ok("POST", f"/api/tickets/{t['key']}/comments", {"body": "next"})
            self.assertEqual(srv.sql("SELECT MAX(id) FROM tickets")[0][0], top["tickets"] + 1, srv.dialect)
            self.assertEqual(srv.sql("SELECT MAX(id) FROM comments")[0][0], top["comments"] + 1, srv.dialect)
            self.assertEqual(srv.sql("SELECT MIN(id) FROM history WHERE id > ?", (top["history"],))[0][0],
                             top["history"] + 1, srv.dialect)
            top_wf, top_p = srv.sql("SELECT MAX(id) FROM workflows")[0][0], srv.sql("SELECT MAX(id) FROM projects")[0][0]
            wf = srv.ok("POST", "/api/workflows", {"name": f"after {srv.dialect}", "statuses": [
                {"id": "a", "label": "A", "color": "#111111", "kind": "waiting"},
                {"id": "b", "label": "B", "color": "#222222", "kind": "finished"}]})
            self.assertEqual(wf["id"], top_wf + 1, srv.dialect)
            srv.ok("POST", "/api/projects", {"key": "NEW", "name": "new"})
            self.assertEqual(srv.sql("SELECT id FROM projects WHERE key = 'NEW'")[0][0], top_p + 1, srv.dialect)
            srv.stop()

    def test_refuses_a_non_empty_target_and_accepts_a_freshly_migrated_one(self):
        src, _ = self.seeded_sqlite()
        used = self.server(dialect="postgresql")
        used.start()
        used.ok("POST", "/api/projects", {"key": "KEEP", "name": "mine"})
        r = run_copy(src.db, used.database_url)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("lease", r.stderr, "a running server on the target is refused first")
        used.stop()
        r = run_copy(src.db, used.database_url)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("not empty", r.stderr)
        self.assertEqual(self.pg.scalar(used.database, "SELECT count(*) FROM projects"), 1)
        fresh = self.pg.clone()  # at head with only the migration's seed: accepted
        self.addCleanup(self.pg.drop, fresh)
        self.assert_copied(run_copy(src.db, self.pg.dsn(fresh)))
        self.assertEqual(pg_checksums(self.pg, fresh), sqlite_checksums(src.db))

    def test_an_interrupted_copy_leaves_the_target_without_data(self):
        src, _ = self.seeded_sqlite()
        seams = {"LESTO_TEST_SEAMS": "1"}
        for action in ("raise", "corrupt", "kill"):
            with self.subTest(action=action):
                database = self.empty_db()
                r = run_copy(src.db, self.pg.dsn(database), env={**seams, dbcopy.FAULT_VAR: f"tickets:{action}"})
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                if action == "kill":  # no cleanup ran: the schema from the migration stays, without any data
                    for t in ("projects", "tickets", "comments", "history"):
                        self.assertEqual(self.pg.scalar(database, f"SELECT count(*) FROM {t}"), 0, t)
                else:
                    self.assertEqual(self.tables(database), 0, "the tables this copy created were dropped")
                if action == "corrupt":
                    self.assertIn("tickets: checksums differ", r.stderr)
                self.assert_copied(run_copy(src.db, self.pg.dsn(database)))
                self.assertEqual(pg_checksums(self.pg, database), sqlite_checksums(src.db))

    def test_every_legacy_fixture_through_postgres_and_back(self):
        for name in fixtures():
            with self.subTest(fixture=name):
                path = migrated_fixture(self, name)
                database = self.empty_db()
                self.assert_copied(run_copy(path, self.pg.dsn(database)))
                back = tempdir(self) / "lesto.db"
                self.assert_copied(run_copy(self.pg.dsn(database), back))
                self.assertEqual(sqlite_checksums(back), sqlite_checksums(path))
                self.assertEqual(pg_checksums(self.pg, database), sqlite_checksums(path))

    def test_canary_password_of_a_real_role_is_never_printed(self):
        password = f"CANARY-{secrets.token_hex(8)}@:x"
        role = f"lesto_test_role_{secrets.token_hex(4)}"
        with self.pg.connect() as admin:
            admin.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{password}'")

        def drop_role():
            with self.pg.connect() as admin:
                admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        self.addCleanup(drop_role)
        databases = [self.empty_db(), self.empty_db()]
        with self.pg.connect() as admin:
            for database in databases:
                admin.execute(f'ALTER DATABASE "{database}" OWNER TO "{role}"')
        src, _ = self.seeded_sqlite()

        def url(database, pw=None):
            return self.pg.url_for(database).set(drivername="postgresql", username=role, password=pw) \
                .render_as_string(hide_password=False)
        secret = tempdir(self) / "pw"
        secret.write_text(password + "\n")
        secret.chmod(0o600)  # TKT-194: a wider mode is refused
        wrong = tempdir(self) / "wrong"
        wrong.write_text("not-" + password + "\n")
        wrong.chmod(0o600)
        runs = [run_copy(src.db, url(databases[0], password)),
                run_copy(src.db, url(databases[1]), "--to-password-file", str(secret)),
                run_copy(url(databases[1]), tempdir(self) / "back.db", "--from-password-file", str(secret)),
                run_copy(src.db, url(databases[0]), "--to-password-file", str(wrong))]
        for r in runs[:3]:
            self.assert_copied(r)
        self.assertEqual(runs[3].returncode, 1, runs[3].stdout + runs[3].stderr)
        self.assertIn("copy failed", runs[3].stderr)
        from urllib.parse import quote
        for r in runs:
            for form in (password, quote(password, safe=""), password.split("@")[0]):
                self.assertNotIn(form, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
