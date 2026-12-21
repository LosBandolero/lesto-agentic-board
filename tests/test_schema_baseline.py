"""Schema definitions and the Alembic baseline 0001 (TKT-137; ADR-0010 §4, §11 and Appendix A.1).

- 0001 on an empty SQLite DB is structurally what today's init_db builds, Default workflow included
- every committed pre-Alembic fixture (tests/fixtures/legacy/) passes the structural verifier after the
  frozen legacy pre-step and after today's real startup routine, equals a fresh 0001, and stamps at head
- databases that differ from 0001 are refused with a line naming the table and column; extras only warn
- upgrade/downgrade, atomic DDL on SQLite, a single head equal to schema.HEAD_REVISION
- the frozen Postgres DDL and the offline (--sql) rendering; an online Postgres run when
  LESTO_TEST_DATABASE_URL points at a local lesto_test* database

Fixtures are always copied to a temp dir first; the committed files are never opened in place.
"""
import ast
import contextlib
import io
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness
from harness import ROOT, assert_safe, load_server_module, postgres_only

sys.path.insert(0, str(ROOT))
try:
    import sqlalchemy  # noqa: F401
    from alembic import command
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import create_engine, inspect, insert, select
    from sqlalchemy.dialects import postgresql, sqlite
    from sqlalchemy.pool import NullPool
    from sqlalchemy.schema import CreateIndex, CreateTable

    from lesto.storage import baseline, schema, verify
    from lesto.storage.migrations.config import compare_type, include_object_for, make_config, script_directory
    HAVE_SQLALCHEMY = True
except ImportError:  # a checkout without bin/setup: the server itself doesn't need SQLAlchemy yet
    HAVE_SQLALCHEMY = False

FIXTURES = ROOT / "tests" / "fixtures" / "legacy"
FIXTURE_NAMES = ("pre_tkt12.db", "pre_tkt18.db", "pre_workflow_id.db", "pre_tkt35.db", "ticketing.db",
                 "extra_index.db")
NEEDS = unittest.skipUnless(HAVE_SQLALCHEMY, "SQLAlchemy/Alembic not importable: run bin/setup (TKT-136)")


def norm(sql):
    return " ".join(sql.split())


def db_url(path):
    return f"sqlite:///{path}"


def describe(path):
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        return verify.describe(conn)


def verify_db(path):
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        return verify.verify_baseline(conn)


def prepare(path):
    """The runner's pre-step (TKT-68 wires it): legacy_prepare in one BEGIN IMMEDIATE transaction."""
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            baseline.legacy_prepare(conn.execute)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def query(path, sql, params=()):
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        return conn.execute(sql, params).fetchall()


def run(path, *statements):
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        for s in statements:
            conn.execute(s)


def builtin_workflow(path):
    """The Default workflow's content, without its creation time."""
    return query(path, "SELECT name, statuses, visibility, builtin FROM workflows WHERE builtin=1")


@NEEDS
class BaselineTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="schema-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def path(self, name):
        p = self.tmp / name
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def fixture(self, name, dest=None):
        dest = self.path(dest or name)
        shutil.copyfile(FIXTURES / name, dest)
        return dest

    def fresh(self, name="fresh/fresh.db", target="0001_baseline"):
        """An empty DB upgraded to `target`: 0001 by default, since these tests are about the baseline (the
        head, 0002, is tested in test_migration_0002.py)."""
        p = self.path(name)
        command.upgrade(make_config(url=db_url(p), stdout=io.StringIO()), target)
        return p

    def stamp(self, path):
        command.stamp(make_config(url=db_url(path), stdout=io.StringIO()), baseline.REVISION)

    def todays_init_db(self, workdir, fixture=None):
        """Today's real startup routine (server.init_db) on a temp DB; returns the DB path."""
        workdir = assert_safe(self.path(workdir))
        workdir.mkdir(parents=True, exist_ok=True)
        mod = load_server_module(workdir)
        if fixture:
            shutil.copyfile(FIXTURES / fixture, mod.DB_PATH)
        mod.init_db()
        return Path(mod.DB_PATH)


class FreshDatabaseTests(BaselineTestCase):
    def test_statements_are_todays_schema_verbatim(self):
        """SQLITE_STATEMENTS is server.py's SCHEMA split per statement (read with ast, server not imported).
        Once TKT-118 removes SCHEMA from server.py the frozen copy is the only one left."""
        tree = ast.parse((ROOT / "server.py").read_text())
        found = [n.value.value for n in tree.body if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "SCHEMA" for t in n.targets)]
        if not found:
            self.skipTest("server.py no longer has SCHEMA (TKT-118)")
        parts = tuple(p.strip() for p in found[0].split(";") if p.strip())
        self.assertEqual(parts, baseline.SQLITE_STATEMENTS)

    def test_0001_on_empty_db_equals_todays_init_db(self):
        """0001 builds what the pre-Alembic init_db built (the verifier's expectation comes from the same frozen
        statements); the server's init_db now runs on to head, which an Alembic upgrade from empty equals."""
        fresh = self.fresh()
        self.assertTrue(verify_db(fresh).ok)
        self.assertEqual(verify.expected(), describe(fresh))
        self.assertEqual(len(builtin_workflow(fresh)), 1)
        self.assertEqual(query(fresh, "SELECT version_num FROM alembic_version"), [(baseline.REVISION,)])
        head = self.fresh("fresh/head.db", target="head")
        today = self.todays_init_db("today")
        self.assertEqual(describe(head), describe(today))
        self.assertEqual(builtin_workflow(head), builtin_workflow(today))
        self.assertEqual(query(today, "SELECT version_num FROM alembic_version"), [(schema.HEAD_REVISION,)])

    def test_migration_engine_uses_wal(self):
        fresh = self.fresh()
        self.assertEqual(query(fresh, "PRAGMA journal_mode"), [("wal",)])

    def test_config_is_built_in_code(self):
        cfg = make_config(url="sqlite:///x.db")
        self.assertIsNone(cfg.config_file_name)
        self.assertFalse(list((ROOT / "lesto" / "storage").rglob("alembic.ini")))
        self.assertIsNone(cfg.get_main_option("sqlalchemy.url"), "the URL stays out of the ini-style options")

    def test_upgrade_downgrade_upgrade(self):
        p = self.fresh(target="head")
        want = describe(p)
        cfg = make_config(url=db_url(p), stdout=io.StringIO())
        command.downgrade(cfg, "base")
        self.assertEqual(query(p, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"),
                         [("alembic_version",)])  # sqlite_sequence (0004's AUTOINCREMENT) is SQLite's own
        self.assertEqual(query(p, "SELECT * FROM alembic_version"), [])
        command.upgrade(cfg, "0001_baseline")
        self.assertTrue(verify_db(p).ok)
        command.upgrade(cfg, "head")
        self.assertEqual(describe(p), want)

    def test_0001_is_atomic_on_sqlite(self):
        """The pysqlite recipe in env.py: a revision that fails half-way leaves nothing behind."""
        p = self.path("atomic/a.db")
        broken = baseline.SQLITE_STATEMENTS + ("CREATE TABLE broken (",)
        with mock.patch.object(baseline, "SQLITE_STATEMENTS", broken), self.assertRaises(Exception):
            command.upgrade(make_config(url=db_url(p), stdout=io.StringIO()), "head")
        tables = {r[0] for r in query(p, "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("projects", tables)
        if "alembic_version" in tables:
            self.assertEqual(query(p, "SELECT * FROM alembic_version"), [])

    def test_single_head_is_the_schema_constant(self):
        heads = script_directory().get_heads()
        self.assertEqual(heads, [schema.HEAD_REVISION])

    def test_revision_files_follow_the_naming_rule(self):
        for rev in script_directory().walk_revisions():
            self.assertRegex(rev.revision, r"^\d{4}_[a-z0-9_]+$")
            self.assertTrue(Path(rev.path).name.startswith(rev.revision))

    def test_compare_metadata_clean_at_head(self):
        """A.1: at 0001 SQLite's FKs and UNIQUEs were anonymous, and the 0001 test whitelisted exactly those
        name-only differences. 0002's rebuild names them, so at head the whitelist is empty: no difference at
        all. (SQLAlchemy doesn't reflect ON DELETE on SQLite; describe() checks the actions.)"""
        p = self.fresh(target="head")
        engine = create_engine(db_url(p), poolclass=NullPool)
        try:
            with engine.connect() as conn:
                ctx = MigrationContext.configure(conn, opts={
                    "compare_type": compare_type, "include_object": include_object_for(conn.dialect.name)})
                diffs = compare_metadata(ctx, schema.metadata)
        finally:
            engine.dispose()
        self.assertEqual(diffs, [])


class LegacyFixtureTests(BaselineTestCase):
    def test_fixtures_are_small_and_committed(self):
        for name in FIXTURE_NAMES:
            f = FIXTURES / name
            self.assertTrue(f.is_file(), name)
            self.assertLess(f.stat().st_size, 64 * 1024, name)

    def test_fixture_shapes_are_what_they_claim(self):
        def shape(name):
            p = self.fixture(name, f"shape/{name}")
            tables = {r[0] for r in query(p, "SELECT name FROM sqlite_master WHERE type='table'")}
            tcols = {r[1] for r in query(p, "PRAGMA table_info(tickets)")}
            pcols = {r[1] for r in query(p, "PRAGMA table_info(projects)")}
            return tables, "release_name" in tcols, "workflow_id" in pcols
        tables, rel, wf = shape("pre_tkt12.db")
        self.assertFalse({"links", "releases", "workflows"} & tables)
        self.assertEqual((rel, wf), (False, False))
        tables, rel, wf = shape("pre_tkt18.db")
        self.assertIn("links", tables)
        self.assertEqual((rel, wf, "releases" in tables), (False, False, False))
        tables, rel, wf = shape("pre_workflow_id.db")
        self.assertEqual((rel, wf, "workflows" in tables), (True, False, False))
        p = self.fixture("pre_workflow_id.db", "shape/alter.db")
        sql = query(p, "SELECT sql FROM sqlite_master WHERE name='tickets'")[0][0]
        self.assertRegex(sql, r"updated_at TEXT NOT NULL, release_name TEXT", "added by ALTER TABLE")
        tables, rel, wf = shape("pre_tkt35.db")
        self.assertEqual((rel, wf, "workflows" in tables), (True, False, False))
        tables, rel, wf = shape("extra_index.db")
        self.assertEqual((rel, wf, "workflows" in tables), (True, True, True))

    def test_every_fixture_verifies_after_legacy_prepare_and_stamps(self):
        want = describe(self.fresh())
        for name in FIXTURE_NAMES:
            with self.subTest(fixture=name):
                p = self.fixture(name, f"prep/{name}")
                tickets_before = query(p, "SELECT id, title, labels FROM tickets ORDER BY id")
                prepare(p)
                result = verify_db(p)
                self.assertTrue(result.ok, result.summary())
                if name == "extra_index.db":
                    self.assertEqual(len(result.warnings), 1)
                    self.assertIn("user_tickets_assignee", result.warnings[0])
                    self.assertEqual(set(describe(p)["tables"]["tickets"]["indexes"]) - {"user_tickets_assignee"},
                                     set(want["tables"]["tickets"]["indexes"]))
                else:
                    self.assertEqual(result.warnings, [])
                    self.assertEqual(describe(p), want)
                self.assertEqual(query(p, "SELECT id, title, labels FROM tickets ORDER BY id"), tickets_before)
                self.assertEqual(query(p, "SELECT COUNT(*) FROM projects WHERE workflow_id IS NULL"), [(0,)])
                self.assertEqual(len(builtin_workflow(p)), 1)
                self.stamp(p)
                self.assertEqual(query(p, "SELECT version_num FROM alembic_version"), [(baseline.REVISION,)])
                command.upgrade(make_config(url=db_url(p), stdout=io.StringIO()), baseline.REVISION)  # nothing to do
                self.assertEqual(query(p, "SELECT version_num FROM alembic_version"), [(baseline.REVISION,)])

    def test_legacy_prepare_equals_todays_startup_routine(self):
        """The server's full init_db (rename, integrity check, legacy pre-step, verify, stamp, upgrade to head)
        on every fixture equals the frozen legacy_prepare + stamp + upgrade on a copy."""
        for name in FIXTURE_NAMES:
            with self.subTest(fixture=name):
                ours = self.fixture(name, f"ours/{name}")
                prepare(ours)
                self.assertTrue(verify_db(ours).ok)
                self.stamp(ours)
                command.upgrade(make_config(url=db_url(ours), stdout=io.StringIO()), "head")
                theirs = self.todays_init_db(f"theirs-{name}", fixture=name)
                self.assertEqual(describe(theirs), describe(ours))
                self.assertEqual(builtin_workflow(theirs), builtin_workflow(ours))
                self.assertEqual(query(theirs, "SELECT id, workflow_id FROM projects ORDER BY id"),
                                 query(ours, "SELECT id, workflow_id FROM projects ORDER BY id"))

    def test_unprepared_old_snapshot_is_refused(self):
        """Without the pre-step, a pre-TKT-12 snapshot lacks whole tables: the reason the pre-step exists."""
        p = self.fixture("pre_tkt12.db", "raw/pre_tkt12.db")
        result = verify_db(p)
        self.assertFalse(result.ok)
        joined = "\n".join(result.problems)
        for missing in ("table links is missing", "table releases is missing", "table workflows is missing",
                        "tickets.release_name is missing", "projects.workflow_id is missing"):
            self.assertIn(missing, joined)


class RefusalTests(BaselineTestCase):
    """Databases that are not structurally 0001 are refused, even after the pre-step."""

    def built_from(self, name, replace=None, extra=()):
        statements = list(baseline.SQLITE_STATEMENTS)
        if replace:
            old, new = replace
            hits = [i for i, s in enumerate(statements) if old in s]
            self.assertEqual(len(hits), 1, old)
            statements[hits[0]] = statements[hits[0]].replace(old, new)
        p = self.path(f"refuse/{name}.db")
        run(p, *statements, *extra)
        prepare(p)
        return verify_db(p)

    def assertRefused(self, result, *needles):
        self.assertFalse(result.ok, "should have been refused")
        joined = "\n".join(result.problems)
        for needle in needles:
            self.assertIn(needle, joined)
        self.assertIn("schema differs from 0001_baseline", result.summary())

    def test_extra_column(self):
        self.assertRefused(self.built_from("extra_col", extra=("ALTER TABLE tickets ADD COLUMN estimate INTEGER",)),
                           "tickets.estimate is not in 0001")

    def test_changed_type(self):
        self.assertRefused(self.built_from("type", ("  body TEXT NOT NULL,", "  body BLOB NOT NULL,")),
                           "comments.body differs")

    def test_changed_default(self):
        self.assertRefused(self.built_from("default", ("status TEXT NOT NULL DEFAULT 'backlog'",
                                                       "status TEXT NOT NULL DEFAULT 'todo'")),
                           "tickets.status differs")

    def test_lost_nocase(self):
        self.assertRefused(self.built_from("nocase", ("UNIQUE COLLATE NOCASE", "UNIQUE")),
                           "workflows unique constraints differ")

    def test_changed_foreign_key_action(self):
        self.assertRefused(self.built_from("fk", ("REFERENCES tickets(id) ON DELETE SET NULL",
                                                  "REFERENCES tickets(id) ON DELETE CASCADE")),
                           "tickets foreign keys differ")

    def test_lost_check(self):
        self.assertRefused(self.built_from("check", (",\n  CHECK(blocker_id != blocked_id)", "")),
                           "links CHECK constraints differ")

    def test_redefined_index(self):
        self.assertRefused(self.built_from("index", ("ON links(blocked_id)", "ON links(blocked_id, blocker_id)")),
                           "index idx_links_blocked on links has another definition")

    def test_reordered_columns(self):
        self.assertRefused(self.built_from("order", ("  title TEXT NOT NULL,\n  description TEXT NOT NULL DEFAULT '',",
                                                     "  description TEXT NOT NULL DEFAULT '',\n  title TEXT NOT NULL,")),
                           "tickets columns are in a different order")

    def test_extra_objects_only_warn(self):
        p = self.fresh()
        run(p, "CREATE TABLE notes (id INTEGER PRIMARY KEY)",
            "CREATE VIEW open_tickets AS SELECT * FROM tickets WHERE status != 'done'",
            "CREATE TRIGGER touch AFTER UPDATE ON tickets BEGIN SELECT 1; END",
            "CREATE INDEX mine ON comments(author)")
        result = verify_db(p)
        self.assertTrue(result.ok, result.summary())
        joined = "\n".join(result.warnings)
        for needle in ("extra table notes", "extra view open_tickets", "extra trigger touch", "extra index mine"):
            self.assertIn(needle, joined)


class SchemaDefinitionTests(BaselineTestCase):
    def ddl(self, metadata, dialect):
        out = []
        for t in metadata.sorted_tables:
            out.append(norm(str(CreateTable(t).compile(dialect=dialect))))
            out += sorted(norm(str(CreateIndex(i).compile(dialect=dialect))) for i in t.indexes)
        return out

    def test_schema_equals_frozen_0006_while_head_is_0006(self):
        """Fails on purpose once the head moves: the next revision replaces it with its own frozen tables."""
        from lesto.storage import frozen_0006
        self.assertEqual(schema.HEAD_REVISION, frozen_0006.REVISION)
        frozen = frozen_0006.frozen_metadata()
        for dialect in (sqlite.dialect(), postgresql.dialect()):
            self.assertEqual(self.ddl(schema.metadata, dialect), self.ddl(frozen, dialect), dialect.name)

    def test_frozen_postgres_ddl_matches_frozen_metadata(self):
        compiled = baseline.compile_postgres_ddl(baseline.frozen_metadata())
        self.assertEqual([norm(s) for s in compiled], [norm(s) for s in baseline.POSTGRES_STATEMENTS])

    def test_naming_convention_names_every_constraint(self):
        """Batch mode and autogenerate need stable names (ADR-0010 §4): no constraint is left anonymous."""
        for t in schema.metadata.sorted_tables:
            ddl = str(CreateTable(t).compile(dialect=postgresql.dialect()))
            body = [line.strip() for line in ddl.splitlines()]
            for line in body:
                if line.startswith(("PRIMARY KEY", "UNIQUE", "FOREIGN KEY", "CHECK")):
                    self.fail(f"anonymous constraint in {t.name}: {line}")
        ddl = norm(" ".join(baseline.POSTGRES_STATEMENTS))
        for name in ("pk_workflow_access", "uq_tickets_project_id_number", "ck_links_not_self",
                     "fk_tickets_parent_id_tickets", "uq_workflows_name"):
            self.assertIn(f"CONSTRAINT {name} ", ddl)

    def test_offline_sql_for_postgres(self):
        out = io.StringIO()
        command.upgrade(make_config(url="postgresql+psycopg://lesto@localhost/lesto_test", stdout=out),
                        "head", sql=True)
        sql = norm(out.getvalue())
        for s in baseline.POSTGRES_STATEMENTS:
            self.assertIn(norm(s), sql)
        self.assertIn("INSERT INTO workflows", sql)
        self.assertIn("'0001_baseline'", sql)
        # 0002 on Postgres: the same structural changes as plain ALTERs (A.1 as amended), no table rebuilds
        for ddl in ("CREATE TABLE ticket_labels", "ALTER TABLE tickets DROP COLUMN labels",
                    "ALTER TABLE workflows ADD CONSTRAINT uq_workflows_name_key UNIQUE (name_key)",
                    "ALTER TABLE workflows DROP CONSTRAINT uq_workflows_name",
                    "FOREIGN KEY(workflow_id) REFERENCES workflows (id) ON DELETE RESTRICT",
                    "status_since TIMESTAMP(0) WITH TIME ZONE", "DROP INDEX idx_links_blocker",
                    "SET description = 'The standard ticket life.'", "SET version_num='0002_portable'",
                    # 0003: pg_trgm and the GIN trigram indexes (TKT-138)
                    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
                    "CREATE INDEX ix_tickets_title_trgm ON tickets USING gin (title gin_trgm_ops)",
                    "CREATE INDEX ix_tickets_description_trgm ON tickets USING gin (description gin_trgm_ops)",
                    "SET version_num='0003_search_pg_trgm'",
                    # 0004: the v1 tables, columns and keyset indexes (TKT-139)
                    "seq BIGINT GENERATED BY DEFAULT AS IDENTITY",
                    "CREATE TABLE idempotency_keys", "CREATE TABLE tokens", "CREATE TABLE retired_project_keys",
                    "ALTER TABLE tickets ADD COLUMN version INTEGER DEFAULT 1 NOT NULL",
                    "CREATE INDEX ix_tickets_project_id_updated_at_number ON tickets (project_id, updated_at, number)",
                    "CREATE INDEX ix_tickets_project_id_release_name ON tickets (project_id, release_name) "
                    "WHERE release_name <> ''",
                    "DROP INDEX idx_tickets_project_status", "DROP INDEX idx_links_blocked",
                    "SET version_num='0004_api_v1'",
                    # 0005: people, aliases, owners and the notification log (TKT-231)
                    "CREATE TABLE people", "CREATE TABLE person_aliases", "CREATE TABLE person_projects",
                    "CREATE TABLE notification_log",
                    "CREATE INDEX ix_person_projects_project_id ON person_projects (project_id)",
                    "CREATE INDEX ix_notification_log_person_id_id ON notification_log (person_id, id)",
                    "FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE",
                    "SET version_num='0005_people_notifications'",
                    # 0006: accounts (TKT-242); plain ALTERs on tokens, no rebuild
                    "CREATE TABLE users", "CREATE TABLE sessions",
                    "CREATE INDEX ix_sessions_user_id ON sessions (user_id)",
                    "ALTER TABLE tokens ADD COLUMN user_id INTEGER",
                    "ALTER TABLE tokens ADD CONSTRAINT fk_tokens_user_id_users FOREIGN KEY(user_id) REFERENCES users (id)",
                    "CREATE INDEX ix_tokens_user_id ON tokens (user_id)",
                    "SET version_num='0006_accounts'"):
            self.assertIn(ddl, sql)
        self.assertNotIn("_alembic_tmp", sql)
        self.assertTrue(sql.startswith("BEGIN;") and sql.endswith("COMMIT;"))

    def test_offline_sql_for_sqlite(self):
        out = io.StringIO()
        command.upgrade(make_config(url="sqlite:///offline.db", stdout=out), "head", sql=True)
        self.assertFalse((Path.cwd() / "offline.db").exists())
        p = self.path("offline/o.db")
        with contextlib.closing(sqlite3.connect(p)) as conn:
            conn.executescript(out.getvalue())  # test only: replays the printed script on a scratch DB
        self.assertEqual(describe(p), describe(self.fresh(target="head")))
        self.assertEqual(len(builtin_workflow(p)), 1)

    def test_utc_timestamp_type(self):
        from datetime import datetime, timedelta, timezone
        t = schema.UtcTimestamp()
        lite, pg = sqlite.dialect(), postgresql.dialect()
        self.assertEqual(t.process_bind_param("2026-11-03T10:00:00.987+02:00", lite), "2026-11-03T08:00:00Z")
        self.assertEqual(t.process_bind_param("2026-11-03T08:00:00Z", lite), "2026-11-03T08:00:00Z")
        aware = datetime(2026, 11, 3, 8, 0, 0, 500000, tzinfo=timezone(timedelta(hours=-5)))
        self.assertEqual(t.process_bind_param(aware, pg), datetime(2026, 11, 3, 13, 0, 0, tzinfo=timezone.utc))
        for bad in ("2026-11-03T08:00:00", datetime(2026, 11, 3), "yesterday"):
            with self.assertRaises(ValueError):
                t.process_bind_param(bad, lite)
        self.assertEqual(t.process_result_value("2026-11-03T08:00:00Z", lite),
                         datetime(2026, 11, 3, 8, tzinfo=timezone.utc))
        for bad in ("2026-11-03T08:00:00.000000Z", "2026-11-03 08:00:00", "2026-11-03T08:00:00+00:00"):
            with self.assertRaises(ValueError):
                t.process_result_value(bad, lite)
        self.assertIsNone(t.process_bind_param(None, lite))
        self.assertEqual(t.load_dialect_impl(pg).__class__.__name__, "TIMESTAMP")

    def test_core_tables_round_trip_on_a_head_database(self):
        """The Core Tables read and write a database at head (bools, JSON, timestamps)."""
        from datetime import datetime, timezone
        p = self.fresh(target="head")
        engine = create_engine(db_url(p), poolclass=NullPool)
        try:
            with engine.begin() as conn:
                wf = conn.execute(select(schema.workflows).where(schema.workflows.c.builtin.is_(True))).mappings().one()
                pid = conn.execute(insert(schema.projects).values(
                    key="RT", name="Round trip", created_at="2026-11-03T08:00:00.9Z", workflow_id=wf["id"],
                    updated_at=datetime(2026, 11, 3, 8, tzinfo=timezone.utc)).returning(schema.projects.c.id)).scalar()
                row = conn.execute(select(schema.projects).where(schema.projects.c.id == pid)).mappings().one()
        finally:
            engine.dispose()
        self.assertIs(row["archived"], False)
        self.assertEqual(row["created_at"], datetime(2026, 11, 3, 8, tzinfo=timezone.utc))
        self.assertEqual(query(p, "SELECT created_at, archived FROM projects WHERE key='RT'"),
                         [("2026-11-03T08:00:00Z", 0)])
        self.assertEqual([s["id"] for s in wf["statuses"]][0], "backlog")


@postgres_only("Alembic's chain on a real PostgreSQL server")
@NEEDS
class PostgresBaselineTests(unittest.TestCase):
    def test_upgrade_and_downgrade_on_postgres(self):
        """From an empty database of its own (the harness's template is not touched): up, check, down."""
        pg = harness.postgres()
        name = pg.empty()
        self.addCleanup(pg.drop, name)
        url = pg.url_for(name)
        cfg = make_config(url=url.render_as_string(hide_password=False), stdout=io.StringIO())
        command.upgrade(cfg, "head")
        engine = create_engine(url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                self.assertEqual(set(inspect(conn).get_table_names()) - {"alembic_version"},
                                 set(baseline.TABLES) | {"ticket_labels", "events", "meta", "idempotency_keys",
                                                         "tokens", "retired_project_keys", "people", "person_aliases",
                                                         "person_projects", "notification_log", "users", "sessions"})
                self.assertEqual(conn.exec_driver_sql("SELECT count(*) FROM workflows WHERE builtin").scalar(), 1)
                self.assertEqual(conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar(),
                                 schema.HEAD_REVISION)
            command.downgrade(cfg, "base")
            with engine.connect() as conn:
                self.assertEqual(set(inspect(conn).get_table_names()) - {"alembic_version"}, set())
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
