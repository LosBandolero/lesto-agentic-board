"""The wizard's database rules (TKT-193; lesto/storage/dbrules.py, docs/operations/wizard-database-rules.md).

- input rules, the sslmode default, the URL the wizard writes (round-trips through dbconfig, no password in it),
  the SQL it prints
- every connection error maps to one fixed message, and no message ever holds the password (a canary)
- the PostgreSQL checks against a scripted fake connection: version, pooler, privileges, encoding, empty or
  Lesto's own or foreign database, pg_trgm, durability, TLS, exit codes; and that no statement it runs writes
- the SQLite checks on temp directories: writable by the service account, an existing database (at head, behind,
  newer, not Lesto's), a running instance, disk space, and that nothing is created
- check_switch: a used SQLite board is never silently left behind
- the same rules against a real throwaway PostgreSQL, only on the CI Postgres run (@postgres_only; skipped
  elsewhere): empty database, Lesto's own, a foreign one, wrong password, missing database, a role without
  CREATE, and that Alembic alone builds the schema afterwards
- the doc lists every code and the module keeps its promises (no PRAGMA, no sqlite3, no DDL)
"""
import ast
import contextlib
import fcntl
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness
from harness import ROOT, postgres_only

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto.storage import dbconfig, dbrules, durability, runner, schema  # noqa: E402
from lesto.storage.dbrules import PgParams  # noqa: E402

DOC = ROOT / "docs" / "operations" / "wizard-database-rules.md"
CANARY = f"CANARY-{secrets.token_hex(8)}"


def params(**kw):
    base = dict(host="db.example.net", port=5432, name="lesto", user="lesto", password=CANARY)
    base.update(kw)
    return PgParams(**base)


def run_sql(path, statement, *args):
    """One write on a SQLite file, committed and closed."""
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute(statement, args)
        c.commit()


INSERT_PROJECT = ("INSERT INTO projects (key, name, next_number, workflow_id, created_at, updated_at) "
                  "VALUES ('X', 'x', 1, (SELECT min(id) FROM workflows), '2026-01-01', '2026-01-01')")


DBRULES = ROOT / "lesto" / "storage" / "dbrules.py"


def literals(path):
    """String constants of a module that are not docstrings: (line, text)."""
    tree = ast.parse(Path(path).read_text())
    bare = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    return [(n.lineno, n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in bare]


def codes(check):
    return [p.code for p in check.problems]


# ---------------------------------------------------------------- input, URL, SQL

class InputRules(unittest.TestCase):
    def test_a_good_answer_set_has_no_problem(self):
        self.assertEqual(dbrules.validate_postgres_params(params()), [])
        self.assertEqual(dbrules.validate_postgres_params(params(host="127.0.0.1", name="lesto-prod")), [])
        self.assertEqual(dbrules.validate_postgres_params(params(host="::1")), [])
        self.assertEqual(dbrules.validate_postgres_params(params(host="/var/run/postgresql")), [])

    def test_bad_answers_are_refused_with_bad_input(self):
        for bad in (params(host=""), params(host="a b"), params(host="x..y"), params(port=0), params(port=70000),
                    params(name=""), params(name="1lesto"), params(name='lesto"; DROP'), params(user="a b"),
                    params(user="x" * 64), params(password=""), params(password="a\nb"),
                    params(sslmode="sometimes")):
            problems = dbrules.validate_postgres_params(bad)
            self.assertTrue(problems, bad)
            self.assertTrue(all(p.code == "bad_input" and p.kind == dbrules.REFUSED for p in problems), bad)

    def test_a_host_with_surrounding_whitespace_is_one_value_everywhere(self):
        p = params(host="  db.example.net \n")
        self.assertEqual(p.host, "db.example.net")
        self.assertEqual(dbrules.validate_postgres_params(p), [])
        self.assertIn("@db.example.net:5432/", dbrules.build_database_url(p))

    def test_verify_modes_need_a_readable_ca_file_or_system(self):
        self.assertIn("bad_input", [p.code for p in dbrules.validate_postgres_params(params(sslmode="verify-full"))])
        self.assertEqual(dbrules.validate_postgres_params(params(sslmode="verify-full", sslrootcert="system")), [])
        missing = dbrules.validate_postgres_params(params(sslmode="verify-ca", sslrootcert="/nonexistent/ca.pem"))
        self.assertIn("does not exist", missing[0].message)
        self.assertIn("absolute", dbrules.validate_postgres_params(
            params(sslmode="verify-full", sslrootcert="ca.pem"))[0].message)
        with tempfile.NamedTemporaryFile() as ca:
            self.assertEqual(dbrules.validate_postgres_params(params(sslmode="verify-full", sslrootcert=ca.name)), [])

    def test_the_default_sslmode_is_prefer_when_local_and_require_otherwise(self):
        for host in ("localhost", "127.0.0.1", "::1", "/var/run/postgresql"):
            self.assertEqual(dbrules.default_sslmode(host), "prefer", host)
        for host in ("db.example.net", "10.1.2.3", "2001:db8::1"):
            self.assertEqual(dbrules.default_sslmode(host), "require", host)
        self.assertEqual(params(host="localhost").effective_sslmode, "prefer")
        self.assertEqual(params(sslmode="verify-full", sslrootcert="system").effective_sslmode, "verify-full")


class UrlAndSql(unittest.TestCase):
    def resolve(self, url):
        return dbconfig.resolve(lambda key: {"DATABASE_URL": url}.get(key), Path("/srv/lesto-data"))

    def test_the_url_round_trips_through_dbconfig_without_the_password(self):
        cases = (params(), params(host="localhost"), params(host="2001:db8::1", port=6432),
                 params(sslmode="verify-full", sslrootcert="/etc/ssl/db-ca.pem"),
                 params(user="lesto@corp", name="lesto-prod"))
        for p in cases:
            url = dbrules.build_database_url(p)
            self.assertNotIn(CANARY, url)
            self.assertNotIn(":" + CANARY, url)
            cfg = self.resolve(url)
            self.assertEqual((cfg.type, cfg.host, cfg.port, cfg.name, cfg.user, cfg.password),
                             ("postgresql", p.host.strip("[]"), p.port, p.name, p.user, None), url)
            self.assertEqual(cfg.options["sslmode"], p.effective_sslmode)
            if p.sslrootcert:
                self.assertEqual(cfg.options["sslrootcert"], p.sslrootcert)

    def test_a_socket_directory_goes_in_the_host_option(self):
        url = dbrules.build_database_url(params(host="/var/run/postgresql"))
        cfg = self.resolve(url)
        self.assertEqual(cfg.options["host"], "/var/run/postgresql")
        self.assertEqual((cfg.user, cfg.name), ("lesto", "lesto"))
        self.assertEqual(cfg.warnings, ())

    def test_a_non_local_url_has_no_tls_warning_with_the_default(self):
        self.assertEqual(self.resolve(dbrules.build_database_url(params())).warnings, ())

    def test_setup_sql_has_a_placeholder_never_a_password(self):
        owner = dbrules.setup_sql("lesto", "lesto")
        self.assertIn('CREATE ROLE "lesto" LOGIN PASSWORD', owner)
        self.assertIn("OWNER \"lesto\" ENCODING 'UTF8' TEMPLATE template0", owner)
        self.assertIn(dbrules.PASSWORD_PLACEHOLDER, owner)
        schema_mode = dbrules.setup_sql("svc", "board", mode="schema")
        for needle in ("GRANT CONNECT ON DATABASE \"board\" TO \"svc\"", "CREATE EXTENSION IF NOT EXISTS pg_trgm",
                       'CREATE SCHEMA "svc" AUTHORIZATION "svc"', 'SET search_path = "svc", public'):
            self.assertIn(needle, schema_mode)
        with self.assertRaises(ValueError):
            dbrules.setup_sql(mode="other")
        self.assertEqual(dbrules.quote_ident('a"b'), '"a""b"')


# ---------------------------------------------------------------- error classification

class Err(Exception):
    def __init__(self, text, sqlstate=None):
        super().__init__(text)
        self.sqlstate = sqlstate


# libpq's wording (psycopg 3 puts it into the exception text), one sample per case
CONNECT_ERRORS = (
    ("host_unresolved", Err('connection failed: could not translate host name "db.example.net" to address: '
                            'Name or service not known')),
    ("host_unresolved", Err("failed to resolve host 'db.example.net': [Errno -2] Name or service not known")),
    ("connection_refused", Err('connection failed: connection to server at "10.0.0.5", port 5432 failed: '
                               'Connection refused\n\tIs the server running on that host and accepting TCP/IP connections?')),
    ("host_unreachable", Err("connection failed: connection to server at \"10.0.0.5\", port 5432 failed: timeout expired")),
    ("host_unreachable", Err('connection to server failed: No route to host')),
    ("auth_failed", Err('connection failed: connection to server at "10.0.0.5", port 5432 failed: FATAL:  '
                        'password authentication failed for user "lesto"', "28P01")),
    ("auth_failed", Err('FATAL:  role "lesto" does not exist', "28000")),
    ("no_hba", Err('connection failed: FATAL:  no pg_hba.conf entry for host "10.0.0.9", user "lesto", '
                   'database "lesto", SSL encryption', "28000")),
    ("database_missing", Err('connection failed: FATAL:  database "lesto" does not exist', "3D000")),
    ("tls_unsupported", Err("connection failed: server does not support SSL, but SSL was required")),
    ("tls_untrusted", Err("connection failed: SSL error: certificate verify failed")),
    ("tls_untrusted", Err('server certificate for "a.example.com" does not match host name "b.example.com"')),
    ("tls_rootcert_missing", Err('connection failed: could not read root certificate file "/x/ca.pem": '
                                 'No such file or directory')),
    ("too_many_connections", Err("FATAL:  sorry, too many clients already", "53300")),
    ("server_starting", Err("FATAL:  the database system is starting up", "57P03")),
    ("no_connect", Err('FATAL:  permission denied for database "lesto"\nDETAIL:  User does not have CONNECT privilege.', "42501")),
    ("connection_failed", Err(f"something new and strange with {CANARY} in it")),
)


class Classification(unittest.TestCase):
    def test_every_error_maps_to_its_message(self):
        for code, exc in CONNECT_ERRORS:
            problem = dbrules.classify_connect_error(exc, params())
            self.assertEqual(problem.code, code, str(exc))
            self.assertEqual(problem.kind, dbrules.FAILED)
            self.assertTrue(problem.message.endswith((".", ")")) or code == "connection_failed", problem.message)

    def test_a_socket_that_is_missing_is_not_a_refused_port(self):
        p = dbrules.classify_connect_error(Err('connection to server on socket "/x/.s.PGSQL.5432" failed: '
                                               'No such file or directory'), params(host="/x"))
        self.assertEqual(p.code, "connection_refused")
        self.assertIn("socket", p.message)

    def test_no_message_ever_holds_the_password(self):
        for _code, exc in CONNECT_ERRORS:
            problem = dbrules.classify_connect_error(exc, params())
            self.assertNotIn(CANARY, problem.line())
            self.assertNotIn(dbconfig.REDACTED + dbconfig.REDACTED, problem.line())

    def test_the_messages_name_what_was_typed(self):
        p = dbrules.classify_connect_error(CONNECT_ERRORS[5][1], params(host="10.0.0.5", port=6000, user="bob"))
        self.assertIn("10.0.0.5:6000", p.message)
        self.assertIn("'bob'", p.message)

    def test_errors_without_a_sqlstate_are_classified_by_their_text(self):
        reject = Err('connection failed: connection to server at "10.0.0.9", port 5432 failed: FATAL:  pg_hba.conf '
                     'rejects connection for host "10.0.0.7", user "lesto", database "lesto", no encryption')
        self.assertIsNone(reject.sqlstate)
        self.assertEqual(dbrules.classify_connect_error(reject, params()).code, "no_hba")
        diag = Err("boom")
        diag.diag = mock.Mock(sqlstate="28P01")
        self.assertEqual(dbrules.classify_connect_error(diag, params()).code, "auth_failed")

    def test_sslrootcert_system_on_an_old_libpq_gets_its_own_fix_line(self):
        exc = Err('connection failed: could not read root certificate file "system": No such file or directory')
        old = dbrules.classify_connect_error(exc, params(sslmode="verify-full", sslrootcert="system"))
        self.assertEqual(old.code, "tls_rootcert_missing")
        self.assertIn("older than 16", old.message)
        self.assertIn("ca-certificates.crt", old.fix)
        path = dbrules.classify_connect_error(exc, params(sslmode="verify-full", sslrootcert="/x/ca.pem"))
        self.assertIn("/x/ca.pem does not exist", path.message)
        self.assertNotIn("older than 16", path.line())

    def test_the_driver_missing_message_is_the_servers(self):
        p = dbrules.driver_missing()
        self.assertEqual(p.message, dbconfig.PG_DRIVER_HINT)
        with mock.patch.object(dbrules, "_psycopg", return_value=None):
            check = dbrules.check_postgres(params())
        self.assertEqual(codes(check), ["driver_missing"])
        self.assertEqual(check.exit_code, 3)


# ---------------------------------------------------------------- PostgreSQL checks on a scripted fake

class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeServer:
    """A psycopg-like connection that answers the queries dbrules asks, from a dict of facts. Records every
    statement so a test can prove nothing wrote."""
    def __init__(self, **over):
        self.s = dict(version_num="150004", version="15.4", pids=[11, 11], encoding="UTF8",
                      role=(False, False, False, -1), schema="public", usage=True, create=True, tables=[],
                      revisions=[], tableowner_bad=0, trgm_installed=1, trgm_visible=1, trgm_available=1,
                      db_create=True, settings={"fsync": "on", "synchronous_commit": "on", "full_page_writes": "on"},
                      ssl=True)
        self.s.update(over)
        self.statements = []
        self.closed = False
        self._pids = list(self.s["pids"])

    def execute(self, sql, params=None):
        self.statements.append(sql)
        s, q = self.s, " ".join(sql.split())
        one = lambda v: FakeResult([(v,)])  # noqa: E731
        if "server_version_num" in q:
            return one(s["version_num"])
        if "current_setting('server_version')" in q:
            return one(s["version"])
        if "pg_backend_pid()" in q and "pg_stat_ssl" not in q:
            return one(self._pids.pop(0) if self._pids else 1)
        if "pg_encoding_to_char" in q:
            return one(s["encoding"])
        if "FROM pg_roles" in q:
            return FakeResult([s["role"]])
        if "SELECT current_schema()" in q:
            return one(s["schema"])
        if "has_schema_privilege(current_schema(), 'USAGE')" in q:
            return one(s["usage"])
        if "has_schema_privilege(current_schema(), 'CREATE')" in q:
            return one(s["create"])
        if "pg_has_role(c.relowner" in q:
            return one(s["tableowner_bad"])
        if "FROM pg_class" in q:
            return FakeResult([(t,) for t in s["tables"]])
        if "FROM alembic_version" in q:
            return FakeResult([(r,) for r in s["revisions"]])
        if "FROM pg_extension" in q:
            return one(s["trgm_installed"])
        if "FROM pg_opclass" in q:
            return one(s["trgm_visible"])
        if "FROM pg_available_extensions" in q:
            return one(s["trgm_available"])
        if "has_database_privilege" in q:
            return one(s["db_create"])
        if "current_setting(%s)" in q:
            return one(s["settings"][params[0]])
        if "FROM pg_stat_ssl" in q:
            return one(s["ssl"])
        raise AssertionError(f"unexpected query: {q}")

    def close(self):
        self.closed = True

    def check(self, **p):
        return dbrules.check_postgres(params(**p), connect=lambda _p: self)


LESTO_TABLES = ["alembic_version", "projects", "tickets"]


class PostgresChecksOnAFake(unittest.TestCase):
    def test_an_empty_database_passes_and_the_first_start_creates_the_schema(self):
        srv = FakeServer()
        check = srv.check()
        self.assertTrue(check.ok, [p.line() for p in check.problems])
        self.assertEqual(check.exit_code, 0)
        self.assertEqual(check.facts["database_state"], "empty")
        self.assertEqual(check.facts["first_start"], "create")
        self.assertEqual(check.facts["server_version"], "15.4")
        self.assertTrue(srv.closed)
        self.assertEqual([n for n, ok, _ in check.steps if not ok], [])

    def test_nothing_it_runs_writes(self):
        for tables, revisions in (([], []), (LESTO_TABLES, [schema.HEAD_REVISION])):
            srv = FakeServer(tables=tables, revisions=revisions)
            srv.check()
            for sql in srv.statements:
                self.assertRegex(sql.lstrip().upper(), r"^SELECT\b", sql)

    def test_too_old_stops_the_checks(self):
        srv = FakeServer(version_num="140009", version="14.9")
        check = srv.check()
        self.assertEqual(codes(check), ["too_old"])
        self.assertEqual(check.problems[0].message, "PostgreSQL 14 is too old; Lesto needs PostgreSQL 15 or newer.")
        self.assertEqual(check.exit_code, 3)

    def test_a_transaction_mode_pooler_is_refused(self):
        check = FakeServer(pids=[11, 12]).check()
        self.assertEqual(codes(check), ["pooler"])
        self.assertIn("transaction-mode connection pooler", check.problems[0].message)

    def test_missing_create_rights(self):
        check = FakeServer(create=False).check()
        self.assertEqual(codes(check), ["no_create"])
        self.assertIn('GRANT USAGE, CREATE ON SCHEMA "public" TO "lesto"', check.problems[0].fix)
        self.assertEqual(check.exit_code, 3)

    def test_no_usable_schema(self):
        check = FakeServer(schema=None).check()
        self.assertEqual(codes(check), ["no_schema"])

    def test_a_superuser_is_a_warning_not_a_refusal(self):
        check = FakeServer(role=(True, False, False, -1)).check()
        self.assertTrue(check.ok)
        self.assertTrue(any("superuser" in w for w in check.warnings))
        self.assertTrue(check.facts["superuser"])
        warned = FakeServer(role=(False, True, True, -1)).check()
        self.assertTrue(any("CREATEROLE" in w for w in warned.warnings))

    def test_a_connection_limit_below_what_a_server_uses(self):
        self.assertEqual(codes(FakeServer(role=(False, False, False, 5)).check()), ["role_connection_limit"])
        self.assertTrue(FakeServer(role=(False, False, False, 20)).check().ok)

    def test_a_database_that_is_not_utf8(self):
        self.assertEqual(codes(FakeServer(encoding="SQL_ASCII").check()), ["encoding"])

    def test_a_foreign_database_is_refused_with_exit_2(self):
        for tables in (["customers", "orders"], ["projects", "tickets"], ["alembic_version"]):
            check = FakeServer(tables=tables).check()
            self.assertEqual(codes(check), ["foreign_database"], tables)
            self.assertEqual(check.exit_code, 2)
            self.assertEqual(check.facts["database_state"], "foreign")
        many = FakeServer(tables=[f"t{i}" for i in range(9)]).check()
        self.assertIn("and 4 more", many.problems[0].message)

    def test_lesto_own_database_at_head_passes_and_behind_is_upgraded_at_first_start(self):
        at_head = FakeServer(tables=LESTO_TABLES, revisions=[schema.HEAD_REVISION]).check()
        self.assertTrue(at_head.ok)
        self.assertEqual(at_head.facts["first_start"], "none")
        behind = FakeServer(tables=LESTO_TABLES, revisions=["0001_baseline"]).check()
        self.assertTrue(behind.ok, [p.line() for p in behind.problems])
        self.assertEqual(behind.facts["first_start"], "upgrade")

    def test_a_newer_schema_or_several_revisions_or_foreign_owners_are_refused(self):
        newer = FakeServer(tables=LESTO_TABLES, revisions=["9999_from_the_future"]).check()
        self.assertEqual((codes(newer), newer.exit_code), (["newer_schema"], 2))
        multi = FakeServer(tables=LESTO_TABLES, revisions=["a", "b"]).check()
        self.assertEqual((codes(multi), multi.exit_code), (["foreign_database"], 2))
        owned = FakeServer(tables=LESTO_TABLES, revisions=[schema.HEAD_REVISION], tableowner_bad=3).check()
        self.assertEqual((codes(owned), owned.exit_code), (["tables_not_owned"], 2))

    def test_extension_owned_relations_do_not_count_as_foreign_or_as_not_owned(self):
        srv = FakeServer(tables=LESTO_TABLES, revisions=[schema.HEAD_REVISION])
        srv.check()
        for needle in ("FROM pg_class c JOIN pg_namespace n", "pg_has_role(c.relowner"):
            queries = [q for q in srv.statements if needle in q]
            self.assertTrue(queries, needle)
            for q in queries:
                self.assertIn("d.deptype = 'e'", q, "extension-owned relations (PostGIS) must be excluded")

    def test_tables_of_another_owner_are_found_before_alembic_version_is_read(self):
        class Denied(FakeServer):
            def execute(self, sql, params=None):
                if "FROM alembic_version" in sql:
                    raise Err('permission denied for table alembic_version', "42501")
                return super().execute(sql, params)
        srv = Denied(tables=LESTO_TABLES, revisions=[schema.HEAD_REVISION], tableowner_bad=3)
        check = srv.check()
        self.assertEqual((codes(check), check.exit_code), (["tables_not_owned"], 2))
        self.assertFalse(any("alembic_version" in q for q in srv.statements), "the ownership query comes first")

    def test_a_permission_error_on_alembic_version_is_the_same_finding(self):
        class Denied(FakeServer):
            def execute(self, sql, params=None):
                if "FROM alembic_version" in sql:
                    raise Err('permission denied for table alembic_version', "42501")
                return super().execute(sql, params)
        check = Denied(tables=LESTO_TABLES, revisions=[schema.HEAD_REVISION]).check()
        self.assertEqual((codes(check), check.exit_code), (["tables_not_owned"], 2))

    def test_pg_trgm_cases(self):
        self.assertEqual(codes(FakeServer(trgm_installed=1, trgm_visible=0).check()), ["trgm_not_visible"])
        self.assertEqual(codes(FakeServer(trgm_installed=0, trgm_available=0).check()), ["trgm_unavailable"])
        self.assertEqual(codes(FakeServer(trgm_installed=0, db_create=False).check()), ["trgm_not_creatable"])
        creatable = FakeServer(trgm_installed=0).check()
        self.assertTrue(creatable.ok)
        self.assertEqual(creatable.facts["pg_trgm"], "created at the first start")

    def test_weakened_durability_is_a_warning(self):
        weak = dict(fsync="on", synchronous_commit="off", full_page_writes="on")
        check = FakeServer(settings=weak).check()
        self.assertTrue(check.ok)
        self.assertEqual(len(check.warnings), 1)
        self.assertIn("synchronous_commit=off", check.warnings[0])

    def test_tls_is_reported_and_an_unencrypted_remote_link_warned(self):
        self.assertTrue(FakeServer(ssl=True).check().facts["tls"])
        remote = FakeServer(ssl=False).check(sslmode="prefer")
        self.assertFalse(remote.facts["tls"])
        self.assertTrue(any("not encrypted" in w for w in remote.warnings))
        local = FakeServer(ssl=False).check(host="localhost")
        self.assertFalse(any("not encrypted" in w for w in local.warnings))

    def test_a_failing_check_is_reported_not_raised(self):
        class Boom(FakeServer):
            def execute(self, sql, params=None):
                if "pg_encoding_to_char" in sql:
                    raise Err(f"permission denied for table pg_database; password={CANARY}")
                return super().execute(sql, params)
        check = Boom().check()
        self.assertEqual(codes(check), ["check_failed"])
        self.assertNotIn(CANARY, check.problems[0].line())

    def test_connect_errors_come_back_as_problems_and_stop(self):
        def refuse(_p):
            raise Err("connection to server at \"x\", port 5432 failed: Connection refused")
        check = dbrules.check_postgres(params(), connect=refuse)
        self.assertEqual((codes(check), check.exit_code), (["connection_refused"], 3))

    def test_bad_input_never_connects(self):
        called = []
        check = dbrules.check_postgres(params(port=0), connect=lambda _p: called.append(1))
        self.assertEqual((codes(check), check.exit_code, called), (["bad_input"], 2, []))

    def test_the_whole_result_never_holds_the_password(self):
        for srv in (FakeServer(), FakeServer(create=False), FakeServer(tables=["x"]), FakeServer(version_num="140000")):
            check = srv.check()
            blob = " ".join([p.line() for p in check.problems] + check.warnings + [str(s) for s in check.steps])
            self.assertNotIn(CANARY, blob)
            self.assertNotIn(CANARY, repr(params()))


# ---------------------------------------------------------------- SQLite

class SqliteBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="lesto-dbrules-"))
        harness.assert_safe(cls.tmp)
        cls.template = cls.tmp / "head.db"
        state = runner.ensure_schema(cls.template, log=lambda *_: None)
        assert state.state == "current", state

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=self.tmp))
        harness.assert_safe(self.dir)

    def with_db(self, revision=None):
        shutil.copy(self.template, self.dir / "lesto.db")
        if revision:
            run_sql(self.dir / "lesto.db", "UPDATE alembic_version SET version_num = ?", revision)


class SqliteChecks(SqliteBase):
    def test_a_writable_empty_dir_passes_and_creates_nothing(self):
        before = sorted(os.listdir(self.dir))
        check = dbrules.check_sqlite(self.dir)
        self.assertTrue(check.ok, [p.line() for p in check.problems])
        self.assertEqual((check.facts["database_state"], check.facts["first_start"]), ("empty", "create"))
        self.assertIn("WAL + synchronous=FULL", check.facts["durability"])
        self.assertEqual(sorted(os.listdir(self.dir)), before)

    def test_a_missing_data_dir_is_fine_and_stays_missing(self):
        target = self.dir / "var" / "lib" / "lesto"
        check = dbrules.check_sqlite(target)
        self.assertTrue(check.ok)
        self.assertFalse(target.exists())

    def test_a_file_where_the_data_dir_should_be(self):
        (self.dir / "f").write_text("x")
        check = dbrules.check_sqlite(self.dir / "f")
        self.assertEqual((codes(check), check.exit_code), (["data_dir_not_a_directory"], 2))

    @unittest.skipIf(os.getuid() == 0, "root can write anywhere")
    def test_a_dir_the_service_account_cannot_write(self):
        os.chmod(self.dir, 0o500)
        self.addCleanup(os.chmod, self.dir, 0o700)
        check = dbrules.check_sqlite(self.dir)
        self.assertEqual((codes(check), check.exit_code), (["data_dir_not_writable"], 2))
        self.assertIn("chmod 750", check.problems[0].fix)

    def test_can_write_dir_judges_the_mode_bits_for_any_uid(self):
        st = self.dir.stat()
        os.chmod(self.dir, 0o750)
        self.assertTrue(dbrules.can_write_dir(self.dir, st.st_uid))
        self.assertFalse(dbrules.can_write_dir(self.dir, st.st_uid + 1000))             # other: no bits
        self.assertFalse(dbrules.can_write_dir(self.dir, st.st_uid + 1000, (st.st_gid,)))  # group: r-x only
        os.chmod(self.dir, 0o770)
        self.assertTrue(dbrules.can_write_dir(self.dir, st.st_uid + 1000, (st.st_gid,)))
        self.assertTrue(dbrules.can_write_dir(self.dir, 0))

    def test_an_unknown_service_account_warns_instead_of_failing(self):
        check = dbrules.check_sqlite(self.dir, service_user="no-such-user-" + secrets.token_hex(4))
        self.assertTrue(check.ok)
        self.assertTrue(any("does not exist yet" in w for w in check.warnings))

    def test_an_existing_database_at_head_is_kept(self):
        self.with_db()
        check = dbrules.check_sqlite(self.dir)
        self.assertTrue(check.ok, [p.line() for p in check.problems])
        self.assertEqual((check.facts["database_state"], check.facts["first_start"]), ("alembic", "none"))
        self.assertFalse(check.facts["used"])

    def test_an_older_revision_is_upgraded_at_first_start_with_a_snapshot_note(self):
        self.with_db(revision="0001_baseline")
        check = dbrules.check_sqlite(self.dir)
        self.assertTrue(check.ok)
        self.assertEqual(check.facts["first_start"], "upgrade")
        self.assertIn("pre-migrate snapshot", " ".join(n for _s, _o, n in check.steps))

    def test_a_newer_database_is_refused(self):
        self.with_db(revision="9999_from_the_future")
        check = dbrules.check_sqlite(self.dir)
        self.assertEqual((codes(check), check.exit_code), (["newer_schema"], 2))

    def test_a_database_that_is_not_lestos_is_refused(self):
        run_sql(self.dir / "lesto.db", "CREATE TABLE customers (id INTEGER)")
        check = dbrules.check_sqlite(self.dir)
        self.assertEqual((codes(check), check.exit_code), (["foreign_database"], 2))

    def test_a_directory_named_like_the_database_is_refused_not_a_traceback(self):
        (self.dir / "lesto.db").mkdir()
        check = dbrules.check_sqlite(self.dir)
        self.assertEqual((codes(check), check.exit_code), (["database_not_a_file"], 2))

    def test_junk_and_corrupt_files_are_refused_not_a_traceback(self):
        for content in (b"this is not a database at all, just text " * 20, os.urandom(4096)):
            (self.dir / "lesto.db").write_bytes(content)
            check = dbrules.check_sqlite(self.dir)
            self.assertEqual((codes(check), check.exit_code), (["database_unreadable"], 2), content[:10])
            self.assertIn("lesto restore", check.problems[0].fix)

    def test_a_zero_byte_database_is_created_not_upgraded(self):
        (self.dir / "lesto.db").write_bytes(b"")
        check = dbrules.check_sqlite(self.dir)
        self.assertTrue(check.ok)
        self.assertEqual((check.facts["database_state"], check.facts["first_start"]), ("empty", "create"))
        self.assertNotIn("pre-migrate", " ".join(n for _s, _o, n in check.steps))

    def test_a_dangling_symlink_or_a_loop_as_data_dir_is_refused(self):
        dangling, loop = self.dir / "dangling", self.dir / "loop"
        dangling.symlink_to(self.dir / "nowhere")
        loop.symlink_to(loop)
        for link in (dangling, loop):
            check = dbrules.check_sqlite(link)
            self.assertEqual((codes(check), check.exit_code), (["data_dir_broken_link"], 2), link.name)

    def test_a_service_account_whose_group_list_overflows_is_still_checked(self):
        import pwd
        with mock.patch.object(os, "getgrouplist", side_effect=OverflowError("int too big")):
            uid, gids, note = dbrules._identity(pwd.getpwuid(os.getuid()).pw_name)
        self.assertEqual((uid, note), (os.getuid(), ""))
        self.assertTrue(gids)
        self.assertTrue(dbrules.check_sqlite(self.dir, service_user=pwd.getpwuid(os.getuid()).pw_name).ok)

    def test_a_running_instance_is_refused(self):
        lock = self.dir / "lesto.lock"
        with open(lock, "w") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(dbrules.instance_lock_held(self.dir))
            check = dbrules.check_sqlite(self.dir)
            self.assertEqual((codes(check), check.exit_code), (["instance_running"], 2))
        self.assertFalse(dbrules.instance_lock_held(self.dir))
        self.assertFalse(dbrules.instance_lock_held(self.dir / "nowhere"))

    def test_not_enough_disk_to_upgrade_is_refused(self):
        self.with_db(revision="0001_baseline")
        size = (self.dir / "lesto.db").stat().st_size
        usage = shutil._ntuple_diskusage(10 * size, 9 * size, size)  # free = size, below 3x
        real = shutil.disk_usage  # only the data directory is short; the temp directory (inspection copy) has room
        fake = lambda path: usage if str(path).startswith(str(self.dir)) else real(path)
        with mock.patch.object(shutil, "disk_usage", side_effect=fake):
            check = dbrules.check_sqlite(self.dir)
        self.assertEqual((codes(check), check.exit_code), (["disk_space"], 2))

    def test_low_free_space_without_a_database_only_warns(self):
        usage = shutil._ntuple_diskusage(10**9, 10**9 - 1000, 1000)
        with mock.patch.object(shutil, "disk_usage", return_value=usage):
            check = dbrules.check_sqlite(self.dir)
        self.assertTrue(check.ok)
        self.assertTrue(any("MiB are free" in w for w in check.warnings))

    def test_has_board_rows(self):
        self.with_db()
        self.assertFalse(durability.has_board_rows(self.dir / "lesto.db"))
        run_sql(self.dir / "lesto.db", INSERT_PROJECT)
        self.assertTrue(durability.has_board_rows(self.dir / "lesto.db"))
        (self.dir / "junk.db").write_text("not a database at all, not a database at all")
        self.assertTrue(durability.has_board_rows(self.dir / "junk.db"), "unreadable counts as used")


class ReadsLeaveTheDirectoryAlone(SqliteBase):
    """TKT-213: the wizard's reads of an existing lesto.db must not create or change -wal / -shm beside it (run as
    root they would be root-owned and lock the service account out)."""

    def wal_db(self, crash):
        """A WAL-mode lesto.db with one project in self.dir. crash=True: the row is still only in the -wal (the
        three files copied while the writer was open: the state a power cut leaves)."""
        src = self.dir / "src"
        src.mkdir()
        shutil.copy(self.template, src / "lesto.db")
        conn = sqlite3.connect(src / "lesto.db")
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA wal_autocheckpoint = 0")
            conn.execute(INSERT_PROJECT)
            conn.commit()
            if crash:
                for suffix in ("", "-wal", "-shm"):
                    shutil.copy(f"{src / 'lesto.db'}{suffix}", f"{self.dir / 'lesto.db'}{suffix}")
        finally:
            conn.close()  # a clean close checkpoints and removes the -wal and -shm
        if not crash:
            shutil.copy(src / "lesto.db", self.dir / "lesto.db")
        shutil.rmtree(src)
        return self.dir / "lesto.db"

    def snapshot(self):
        return {f.name: (f.stat().st_size, f.stat().st_mtime_ns, f.stat().st_mode, f.read_bytes())
                for f in sorted(self.dir.glob("lesto.db*"))}

    def test_no_wal_or_shm_appears_or_changes_after_the_checks(self):
        for crash in (False, True):
            with self.subTest(crash=crash):
                for f in self.dir.glob("lesto.db*"):
                    f.unlink()
                db = self.wal_db(crash)
                before = self.snapshot()
                self.assertEqual(set(before), {"lesto.db", "lesto.db-wal", "lesto.db-shm"} if crash else {"lesto.db"})
                self.assertTrue(durability.has_board_rows(db))
                check = dbrules.check_sqlite(self.dir)
                self.assertTrue(check.ok, [p.line() for p in check.problems])
                dbrules.check_switch(self.dir, "postgresql", acknowledged=True)
                self.assertEqual(self.snapshot(), before)

    def test_a_row_that_only_the_wal_holds_still_counts(self):
        db = self.wal_db(crash=True)
        self.assertGreater(Path(f"{db}-wal").stat().st_size, 0)
        self.assertTrue(durability.has_board_rows(db))
        self.assertTrue(dbrules.check_sqlite(self.dir).facts["used"])
        self.assertEqual(dbrules.check_switch(self.dir, "postgresql").exit_code, 2)

    def test_a_clean_wal_mode_database_is_judged_as_before(self):
        self.wal_db(crash=False)
        check = dbrules.check_sqlite(self.dir)
        self.assertEqual((check.facts["database_state"], check.facts["first_start"]), ("alembic", "none"))
        self.assertTrue(check.facts["used"])

    def test_the_inspection_copy_is_private_and_removed(self):
        db = self.wal_db(crash=True)
        with durability.inspection_copy(db) as copy:
            self.assertEqual(copy.parent.stat().st_mode & 0o777, 0o700)
            self.assertTrue(Path(f"{copy}-wal").exists())
            self.assertFalse(Path(f"{copy}-shm").exists())
            kept = copy.parent
        self.assertFalse(kept.exists())

    def test_check_switch_refuses_while_a_server_holds_the_lock(self):
        self.wal_db(crash=False)
        with open(self.dir / "lesto.lock", "w") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(durability, "has_board_rows", side_effect=AssertionError("must not read")):
                check = dbrules.check_switch(self.dir, "postgresql", acknowledged=True)
            self.assertEqual((codes(check), check.exit_code), (["instance_running"], 2))
            self.assertEqual(dbrules.check_switch(self.dir, "sqlite", current="postgresql").problems, [])
        self.assertEqual(codes(dbrules.check_switch(self.dir, "postgresql")), ["existing_sqlite_data"])

    def short_tmp_space(self, free):
        real = shutil.disk_usage
        tmp_root = tempfile.gettempdir()

        def fake(path):
            if str(path) == tmp_root:
                return shutil._ntuple_diskusage(free * 2, free * 2 - free, free)
            return real(path)
        return mock.patch.object(shutil, "disk_usage", side_effect=fake)

    def test_too_little_temp_space_is_refused_with_the_reason_and_counts_as_used(self):
        db = self.wal_db(crash=True)
        with self.short_tmp_space(1024):
            with self.assertRaises(OSError) as ctx, durability.inspection_copy(db):
                pass
            self.assertIn("TMPDIR", str(ctx.exception))
            self.assertIn(tempfile.gettempdir(), str(ctx.exception))
            self.assertTrue(durability.has_board_rows(db), "cannot look: err on keeping")
            check = dbrules.check_sqlite(self.dir)
        self.assertEqual((codes(check), check.exit_code), (["database_unreadable"], 2))
        self.assertIn("TMPDIR", check.problems[0].message)
        self.assertIn("OSError", check.problems[0].message)

    def test_enough_temp_space_is_no_obstacle(self):
        db = self.wal_db(crash=True)
        need = db.stat().st_size + Path(f"{db}-wal").stat().st_size + durability.INSPECT_MARGIN
        with self.short_tmp_space(need):
            self.assertTrue(dbrules.check_sqlite(self.dir).ok)

    def test_a_tmpdir_inside_the_data_dir_is_refused(self):
        db = self.wal_db(crash=False)
        for inside in (self.dir, self.dir / "sub" / "deeper"):
            with self.subTest(tmpdir=inside.name):
                inside.mkdir(parents=True, exist_ok=True)
                before = sorted(p.name for p in self.dir.rglob("*"))
                with mock.patch.object(tempfile, "tempdir", str(inside)):
                    with self.assertRaises(OSError) as ctx, durability.inspection_copy(db):
                        pass
                    self.assertIn("TMPDIR", str(ctx.exception))
                    self.assertTrue(durability.has_board_rows(db))
                    check = dbrules.check_sqlite(self.dir)
                self.assertEqual((codes(check), check.exit_code), (["database_unreadable"], 2))
                self.assertIn("TMPDIR", check.problems[0].message)
                self.assertEqual(sorted(p.name for p in self.dir.rglob("*")), before, "nothing was created")

    def test_a_tmpdir_that_is_a_symlink_into_the_data_dir_is_refused(self):
        db = self.wal_db(crash=False)
        link = self.tmp / ("link-" + secrets.token_hex(3))
        os.symlink(self.dir, link)
        with mock.patch.object(tempfile, "tempdir", str(link)):
            with self.assertRaises(OSError) as ctx, durability.inspection_copy(db):
                pass
        self.assertIn("inside the data directory", str(ctx.exception))

    def test_a_tmpdir_beside_the_data_dir_is_fine(self):
        self.wal_db(crash=False)
        outside = Path(tempfile.mkdtemp(dir=self.tmp))
        with mock.patch.object(tempfile, "tempdir", str(outside)):
            self.assertTrue(dbrules.check_sqlite(self.dir).ok)

    def test_a_missing_file_still_counts_as_used(self):
        self.assertTrue(durability.has_board_rows(self.dir / "nope.db"))


class SwitchRules(SqliteBase):
    def used_board(self):
        self.with_db()
        run_sql(self.dir / "lesto.db", INSERT_PROJECT)

    def test_postgres_on_a_used_sqlite_board_is_refused_and_points_at_the_runbook(self):
        self.used_board()
        check = dbrules.check_switch(self.dir, "postgresql", current="sqlite")
        self.assertEqual((codes(check), check.exit_code), (["existing_sqlite_data"], 2))
        self.assertIn("docs/runbooks/move-to-postgres.md", check.problems[0].fix)
        self.assertTrue((self.dir / "lesto.db").exists())

    def test_acknowledging_turns_it_into_a_warning_and_the_file_is_untouched(self):
        self.used_board()
        before = (self.dir / "lesto.db").read_bytes()
        check = dbrules.check_switch(self.dir, "postgresql", acknowledged=True)
        self.assertTrue(check.ok)
        self.assertTrue(any("never touched" in w for w in check.warnings))
        self.assertEqual((self.dir / "lesto.db").read_bytes(), before)

    def test_an_unused_or_missing_database_is_no_obstacle(self):
        self.assertTrue(dbrules.check_switch(self.dir, "postgresql").ok)
        self.with_db()
        check = dbrules.check_switch(self.dir, "postgresql")
        self.assertTrue(check.ok)
        self.assertEqual(check.warnings, [])

    def test_going_back_to_sqlite_warns_that_the_tickets_stay(self):
        check = dbrules.check_switch(self.dir, "sqlite", current="postgresql")
        self.assertTrue(check.ok)
        self.assertTrue(any("stay in the PostgreSQL database" in w for w in check.warnings))
        self.assertEqual(dbrules.check_switch(self.dir, "sqlite", current="sqlite").warnings, [])


# ---------------------------------------------------------------- the module's promises, and the doc

class Promises(unittest.TestCase):
    src = (ROOT / "lesto" / "storage" / "dbrules.py").read_text()

    def test_the_durability_pragmas_and_raw_sqlite_are_not_in_this_module(self):
        code = re.sub(r'""".*?"""', "", self.src, flags=re.S)
        self.assertNotIn("PRAGMA", code)
        self.assertNotIn("import sqlite3\n    import", code)
        self.assertNotRegex(code, r"(?m)^import sqlite3")
        self.assertNotRegex(code, r"sqlite3\.connect")

    def test_every_sql_literal_reads_only_catalog_tables_or_alembic_version(self):
        allowed = {"pg_roles", "pg_class", "pg_namespace", "pg_depend", "pg_database", "pg_extension", "pg_opclass",
                   "pg_available_extensions", "pg_tables", "pg_stat_ssl", "alembic_version"}
        found = set()
        for _line, text in literals(DBRULES):
            if re.match(r"\s*SELECT\b", text):
                found.update(re.findall(r"\b(?:FROM|JOIN)\s+([A-Za-z_][\w.]*)", text))
        self.assertTrue(found, "no SQL literal found: the lint would pass on nothing")
        self.assertEqual(found - allowed, set(), "dbrules.py may read only the catalog and alembic_version")
        self.assertIn("alembic_version", found)
        self.assertIn("pg_class", found)

    def test_the_trgm_check_is_the_same_as_revision_0003s_preflight(self):
        """Not a shared helper (migration files are history): a drift in either copy fails here."""
        rev = ROOT / "lesto" / "storage" / "migrations" / "versions" / "0003_search_pg_trgm.py"
        tree = ast.parse(rev.read_text())
        consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant)
                  for t in n.targets if isinstance(t, ast.Name)}
        self.assertEqual((dbrules.EXTENSION, dbrules.OPCLASS), (consts["EXTENSION"], consts["OPCLASS"]),
                         f"{DBRULES.name} and {rev.name} disagree on the extension or its operator class")
        func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "preflight_postgres")
        marks = ("FROM pg_extension", "FROM pg_opclass", "FROM pg_available_extensions")

        def pick(strings):
            norm = lambda t: re.sub(r"(:e|:o|%s)\b", "?", " ".join(t.split()))  # noqa: E731
            return {m: norm(t) for _l, t in strings for m in marks if m in t}
        theirs = pick((n.lineno, n.value) for n in ast.walk(func) if isinstance(n, ast.Constant)
                      and isinstance(n.value, str))
        ours = pick(literals(DBRULES))
        self.assertEqual(sorted(theirs), sorted(marks))
        self.assertEqual(ours, theirs, f"{DBRULES.name} and {rev.name} must run the same three catalog SELECTs")

    def test_pool_need_follows_the_pool_default(self):
        self.assertEqual(dbrules.POOL_NEED, dbconfig.POOL_DEFAULTS["DB_POOL_SIZE"] + 3)

    def test_it_runs_no_ddl_or_writes(self):
        code = re.sub(r'""".*?"""', "", self.src, flags=re.S)
        sql = " ".join(re.findall(r'"((?:SELECT|CREATE|ALTER|DROP|INSERT|UPDATE|DELETE)[^"]*)"', code))
        self.assertIn("SELECT", sql)
        self.assertNotRegex(sql, r"(?<![A-Z])(INSERT INTO|UPDATE |DELETE FROM|DROP TABLE|ALTER TABLE|CREATE TABLE)")

    def test_importing_it_needs_no_third_party_module(self):
        import subprocess
        out = subprocess.run([harness.PYTHON, "-I", "-c",
                              "import sys; sys.path.insert(0, %r); import lesto.storage.dbrules; "
                              "bad = [m for m in ('sqlalchemy','alembic','psycopg') if m in sys.modules]; "
                              "sys.exit(1 if bad else 0)" % str(ROOT)],
                             capture_output=True, text=True, cwd=tempfile.gettempdir())
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_the_doc_lists_every_problem_code_and_the_runbook(self):
        doc = DOC.read_text()
        found = set(re.findall(r'_m\(\s*"([a-z_]+)"', self.src)) | {"bad_input"}
        self.assertGreater(len(found), 20)
        for code in sorted(found):
            self.assertIn(f"`{code}`", doc, f"{code} is not in the catalogue of {DOC.name}")
        for needle in ("docs/runbooks/move-to-postgres.md", "pg_trgm", "sslmode", "LESTO_DB_PASSWORD_FILE",
                       "premigrate", "synchronous=FULL", "Alembic"):
            self.assertIn(needle, doc)

    def test_the_runbook_it_points_at_exists(self):
        self.assertTrue((ROOT / dbrules.MOVE_RUNBOOK).is_file())


# ---------------------------------------------------------------- a real throwaway PostgreSQL (CI only)

@postgres_only("the connection test against a real server")
class RealPostgres(unittest.TestCase):
    def setUp(self):
        self.pg = harness.postgres()

    def p(self, database, user=None, password=None, **kw):
        url = self.pg.url_for(database)
        return PgParams(host=url.host, port=url.port or 5432, name=database, user=user or url.username,
                        password=password or url.password or "x", sslmode=kw.pop("sslmode", "prefer"), **kw)

    def test_an_empty_database_passes_then_alembic_alone_builds_it(self):
        db = self.pg.empty()
        check = dbrules.check_postgres(self.p(db))
        self.assertTrue(check.ok, [p.line() for p in check.problems])
        self.assertEqual((check.facts["database_state"], check.facts["first_start"]), ("empty", "create"))
        self.assertGreaterEqual(int(check.facts["server_version"].split(".")[0]), 15)
        self.assertEqual(self.pg.scalar(db, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"), 0,
                         "the check wrote nothing")
        self.assertEqual(self.pg.scalar(db, "SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'"), 0)
        # the first start: Alembic only
        runner.upgrade_url(self.pg.url_for(db).render_as_string(hide_password=False))
        again = dbrules.check_postgres(self.p(db))
        self.assertTrue(again.ok, [p.line() for p in again.problems])
        self.assertEqual((again.facts["database_state"], again.facts["first_start"]), ("lesto", "none"))

    def test_a_cloned_lesto_database_is_recognised(self):
        check = dbrules.check_postgres(self.p(self.pg.clone()))
        self.assertTrue(check.ok, [p.line() for p in check.problems])
        self.assertEqual(check.facts["revision"], schema.HEAD_REVISION)

    def test_a_foreign_database_is_refused(self):
        db = self.pg.empty()
        with self.pg.connect(db) as c:
            c.execute("CREATE TABLE customers (id int)")
        check = dbrules.check_postgres(self.p(db))
        self.assertEqual((codes(check), check.exit_code), (["foreign_database"], 2))

    def test_wrong_password_and_missing_database(self):
        db = self.pg.empty()
        url = self.pg.url_for(db)
        if url.password:  # trust authentication accepts anything: only meaningful with a password
            bad = dbrules.check_postgres(self.p(db, password="not-the-password"))
            self.assertEqual(codes(bad), ["auth_failed"])
        missing = dbrules.check_postgres(self.p("lesto_test_" + secrets.token_hex(6)))
        self.assertEqual(codes(missing), ["database_missing"])

    def test_a_closed_port_is_connection_refused(self):
        port = harness.free_port()
        check = dbrules.check_postgres(PgParams(host="127.0.0.1", port=port, name="lesto", user="lesto", password="x",
                                                sslmode="prefer"))
        self.assertEqual(codes(check), ["connection_refused"])

    def test_a_role_with_create_but_no_grant_on_lestos_tables_is_tables_not_owned(self):
        db = self.pg.clone()
        role = f"lesto_test_role_{secrets.token_hex(4)}"
        password = secrets.token_hex(8)
        with self.pg.connect() as admin:
            admin.execute(f'CREATE ROLE "{role}" LOGIN PASSWORD \'{password}\'')
        with self.pg.connect(db) as owner:
            owner.execute(f'GRANT USAGE, CREATE ON SCHEMA public TO "{role}"')

        def drop_role():
            with self.pg.connect(db) as owner:
                owner.execute(f'REVOKE ALL ON SCHEMA public FROM "{role}"')
            with self.pg.connect() as admin:
                admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        self.addCleanup(drop_role)
        check = dbrules.check_postgres(self.p(db, user=role, password=password))
        self.assertEqual((codes(check), check.exit_code), (["tables_not_owned"], 2), [p.line() for p in check.problems])

    def test_a_role_without_create_is_refused_with_the_grant_to_run(self):
        db = self.pg.clone()
        role = f"lesto_test_role_{secrets.token_hex(4)}"
        password = secrets.token_hex(8)
        with self.pg.connect() as admin:
            admin.execute(f'CREATE ROLE "{role}" LOGIN PASSWORD \'{password}\'')

        def drop_role():
            with self.pg.connect() as admin:
                admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        self.addCleanup(drop_role)
        check = dbrules.check_postgres(self.p(db, user=role, password=password))
        self.assertIn("no_create", codes(check), [p.line() for p in check.problems])
        self.assertNotIn(password, " ".join(p.line() for p in check.problems))


if __name__ == "__main__":
    unittest.main()
