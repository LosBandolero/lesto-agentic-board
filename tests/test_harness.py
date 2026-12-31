"""The harness's own guards (TKT-69, TKT-123): on every OS it refuses data/, iCloud Drive and configured mirrors;
it strips LESTO_/BATON_/TICKETING_ and libpq PG* variables and pins LESTO_DATA_DIR; it refuses Postgres URLs
that aren't local lesto_test* databases; and on Postgres each server gets its own database from a template
that is at head. tests/run.py's gate is tested here too, so CI's Postgres job can't pass by skipping, and so
are its parts (bin/test --part K/N, TKT-347): every test file in exactly one, and both gates some part's to answer."""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest import mock

import harness
import run
from harness import PROD_DATA, ROOT, Server, assert_safe, check_test_url, clean_env, postgres_only


def tmpdir(test):
    d = Path(tempfile.mkdtemp(prefix="baton-test-"))
    test.addCleanup(shutil.rmtree, d, True)
    return d


class AssertSafe(unittest.TestCase):
    def refused(self, path):
        with self.assertRaisesRegex(RuntimeError, "refused"):
            assert_safe(path)

    def test_refuses_production_data(self):
        self.refused(ROOT / "data")
        self.refused(ROOT / "data" / "baton.db")
        self.refused(ROOT / "data" / "backups" / "x" / ".." / "baton-1.db")
        self.refused(ROOT / "tests" / ".." / "data")

    def test_refuses_icloud_drive_on_every_os(self):
        """Resolution needs no real folder, so this runs on Linux too; on a Mac it guards the live mirror."""
        if harness.ICLOUD is None:
            self.skipTest("no home directory")
        self.assertIn(harness.ICLOUD, harness.FORBIDDEN)
        self.refused(Path.home() / "Library" / "Mobile Documents")
        self.refused(Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Baton")

    def test_refuses_symlink_into_data(self):
        tmp = tmpdir(self)
        (tmp / "sneaky").symlink_to(PROD_DATA, target_is_directory=True)
        self.refused(tmp / "sneaky" / "baton.db")

    def test_allows_temp_dirs(self):
        tmp = tmpdir(self)
        self.assertEqual(assert_safe(tmp), tmp.resolve())

    def test_configured_mirror_is_found(self):
        tmp = tmpdir(self)
        with mock.patch.dict(os.environ, {"BATON_MIRROR_DIR": str(tmp / "mirror"), "TICKETING_MIRROR_DIR": ""}):
            self.assertIn((tmp / "mirror").resolve(), harness._configured_mirrors())


class TestDatabaseUrl(unittest.TestCase):
    """LESTO_TEST_DATABASE_URL picks the dialect; a Postgres one must be local and named lesto_test*."""

    def test_dialects(self):
        for raw in (None, "", "  ", "sqlite:///tmp/x.db"):
            self.assertEqual(check_test_url(raw), "sqlite", raw)
        for raw in ("postgresql://u:p@127.0.0.1:5432/lesto_test", "postgres://u@localhost/lesto_test_ci",
                    "postgresql+psycopg://u@[::1]:5432/lesto_test?sslmode=disable"):
            self.assertEqual(check_test_url(raw), "postgresql", raw)

    def test_refusals(self):
        for raw, why in (("postgresql://u@db.example.com/lesto_test", "host"),
                         ("postgresql://u@10.0.0.5/lesto_test", "host"),
                         ("postgresql:///lesto_test", "host"),  # libpq would fall back to PGHOST or a socket
                         ("postgresql://u@127.0.0.1/lesto", "database"),
                         ("postgresql://u@127.0.0.1/postgres", "database"),
                         ("postgresql://u@127.0.0.1/", "database"),
                         ("postgresql://u@127.0.0.1/lesto_test_tpl", "harness creates"),
                         ("postgresql://u@127.0.0.1/lesto_test_0123456789ab", "harness creates"),
                         ("postgresql://u@127.0.0.1/lesto_test?host=db.example.com", "query"),
                         ("postgresql://u@127.0.0.1/lesto_test?service=prod", "query"),
                         ("mysql://u@127.0.0.1/lesto_test", "scheme")):
            with self.subTest(raw), self.assertRaisesRegex(RuntimeError, why):
                check_test_url(raw)

    def test_this_runs_dialect(self):
        self.assertEqual(harness.DIALECT, check_test_url(os.environ.get(harness.TEST_URL_VAR)))


class Isolation(unittest.TestCase):
    """ADR-0010 A.4: nothing in the parent environment reaches a test server."""

    POISON = {"LESTO_DATABASE_URL": "postgresql://lesto:secret@203.0.113.7/lesto",
              "BATON_DATABASE_URL": "postgresql://lesto@203.0.113.7/lesto",
              "LESTO_DB_HOST": "203.0.113.7", "LESTO_DB_PASSWORD": "secret",
              "PGHOST": "203.0.113.7", "PGUSER": "prod", "PGPASSWORD": "secret", "PGSERVICE": "prod",
              "PGPASSFILE": "/nonexistent/.pgpass", "PGSSLMODE": "disable", "PGOPTIONS": "-c search_path=evil",
              "TICKETING_PORT": "7777"}

    def test_clean_env_strips_every_generation_and_libpq(self):
        with mock.patch.dict(os.environ, self.POISON):
            env = clean_env(LESTO_PORT=1234)
        self.assertEqual({k for k in env if k.startswith(("LESTO_", "BATON_", "TICKETING_", "PG"))}, {"LESTO_PORT"})
        self.assertIn("PATH", env)

    def test_clean_env_drops_systemd_invocation_id(self):
        """TKT-277: the suite ran under systemd on the public CI runners, the test servers inherited
        INVOCATION_ID, took themselves for services and kept the 60 s back-off the terminal tests rule out."""
        with mock.patch.dict(os.environ, {"INVOCATION_ID": "0123456789abcdef"}):
            self.assertNotIn("INVOCATION_ID", clean_env())
            self.assertNotIn("INVOCATION_ID", Server(dialect="sqlite", workdir=tmpdir(self)).env())
            self.assertEqual(clean_env(INVOCATION_ID="mine")["INVOCATION_ID"], "mine")  # a test may still set it
        with mock.patch.dict(os.environ, {"SYSTEMD_EXEC_PID": "4242"}):  # TKT-280: the server reads this one too
            self.assertNotIn("SYSTEMD_EXEC_PID", clean_env())
            self.assertEqual(clean_env(SYSTEMD_EXEC_PID="7")["SYSTEMD_EXEC_PID"], "7")

    def test_poisoned_parent_env_is_ignored(self):
        """A shell pointing at a real database and data dir: the test server uses only its temp dir."""
        poison_dir = tmpdir(self)
        poison = dict(self.POISON, LESTO_DATA_DIR=str(poison_dir), BATON_DB=str(poison_dir / "baton.db"),
                      LESTO_MIRROR_DIR=str(poison_dir / "mirror"), LESTO_EXPORTS_DIR=str(poison_dir / "exports"))
        with mock.patch.dict(os.environ, poison):
            srv = Server(dialect="sqlite")
            self.addCleanup(srv.cleanup)
            env = srv.env()
            srv.start()
        self.assertEqual(env["LESTO_DATA_DIR"], str(srv.dir))
        self.assertEqual(env["LESTO_DB"], str(srv.db))
        for key in poison:
            if key not in ("LESTO_DATA_DIR",):
                self.assertNotIn(key, env)
        health = srv.get("/api/health")
        self.assertTrue(health["ok"])
        self.assertEqual(health["database"]["type"], "sqlite")
        self.assertNotIn("203.0.113.7", json.dumps(health) + srv.log())
        self.assertTrue(srv.db.is_file())
        self.assertEqual(list(poison_dir.iterdir()), [], "nothing written where the parent env pointed")

    def test_data_dir_is_the_temp_dir_unless_the_test_sets_one(self):
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        self.assertEqual(srv.env()["LESTO_DATA_DIR"], str(srv.dir))
        own = Server(dialect="sqlite", extra_env={"BATON_DATA_DIR": "/tmp/own"})
        self.addCleanup(own.cleanup)
        self.assertNotIn("LESTO_DATA_DIR", own.env())
        self.assertEqual(own.env()["BATON_DATA_DIR"], "/tmp/own")

    def test_in_process_server_has_its_data_dir_checked(self):
        d = tmpdir(self)
        mod = harness.load_server_module(d)
        self.assertEqual(mod.DB_PATH.parent.resolve(), d.resolve())
        forbidden = tmpdir(self).resolve()  # stands in for data/, which a test never points at, even to read
        with mock.patch.object(harness, "FORBIDDEN", harness.FORBIDDEN + (forbidden,)), \
                self.assertRaisesRegex(RuntimeError, "refused"):
            harness.load_server_module(tmpdir(self), LESTO_DATA_DIR=forbidden, LESTO_DB=tmpdir(self) / "x.db")


class StartTimeout(unittest.TestCase):
    """TKT-180: a slow CI agent made start() fail at 15 s with a bare, empty log. The defaults leave headroom and
    the message says how long it waited and whether the server was still running."""

    def test_defaults_leave_headroom_for_a_throttled_agent(self):
        self.assertGreaterEqual(harness.STARTUP_TIMEOUT, 60)
        self.assertGreaterEqual(harness.REQUEST_TIMEOUT, 30)

    def test_a_hung_start_says_how_long_and_that_the_process_still_runs(self):
        import subprocess
        import sys
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        hung = lambda: subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])  # noqa: E731
        with mock.patch.object(srv, "spawn", hung):
            with self.assertRaises(RuntimeError) as cm:
                srv.start(timeout=0.5)
        msg = str(cm.exception)
        self.assertRegex(msg, r"did not become healthy after \d+\.\d s \(pid \d+ still running; ")
        self.assertIn("no answer from /api/health", msg)
        self.assertIn("server log (empty)", msg)


# A stand-in for server.py: /api/health answers each status of argv[2:] in turn, then 200 ok. Its body for a
# 503 is the one a PostgreSQL server gives a request with a token while it still connects (TKT-346).
FAKE_HEALTH = r"""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
todo = [int(a) for a in sys.argv[2:]]
BODY = {200: {"ok": True}, 503: {"error": "unavailable: the token can't be checked now; try again"},
        401: {"error": "invalid token"}}
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        status = todo.pop(0) if todo else 200
        raw = json.dumps(BODY[status]).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
    def log_message(self, *a):
        pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


class StartWhileTheServerCannotCheckTheToken(unittest.TestCase):
    """TKT-346: on PostgreSQL the server answers while it still connects to the database; a health poll that
    carries a token (srv.token) then gets 503 "the token can't be checked now". That is "not ready yet", not a
    failed start: the public CI's postgres (3.10) job failed on it once."""

    def fake(self, *statuses):
        import subprocess
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        srv.token = "lesto_x"
        argv = [sys.executable, "-c", FAKE_HEALTH, str(srv.port), *map(str, statuses)]
        return srv, mock.patch.object(srv, "spawn", lambda: subprocess.Popen(argv))

    def test_a_503_from_health_is_not_ready_yet(self):
        srv, patched = self.fake(503, 503)
        with patched:
            self.assertIs(srv.start(timeout=20), srv)
        self.assertEqual(srv.last_health, (200, {"ok": True}))

    def test_a_server_that_stays_503_says_what_health_answered(self):
        srv, patched = self.fake(*[503] * 1000)
        with patched:
            with self.assertRaises(RuntimeError) as cm:
                srv.start(timeout=1.5)
        self.assertIn("last /api/health -> 503: {'error': \"unavailable: the token can't be checked now; try again\"}",
                      str(cm.exception))

    def test_another_refusal_still_fails_at_once(self):
        srv, patched = self.fake(401)
        with patched:
            with self.assertRaisesRegex(AssertionError, r"GET /api/health -> 401: \{'error': 'invalid token'\}"):
                srv.start(timeout=20)


class Tags(unittest.TestCase):
    def test_sqlite_only_list_is_committed(self):
        """Every @sqlite_only test is in tests/sqlite_only.txt and nothing else is (A.4), on every run."""
        # a fresh loader: unittest.main() puts bin/test -k patterns on the default one
        suite = unittest.TestLoader().discover(str(ROOT / "tests"), top_level_dir=str(ROOT / "tests"))
        found = {t.id() for t in _flatten(suite) if harness.dialect_of(t) == "sqlite"}
        self.assertEqual(found, run.expected_sqlite_only(),
                         "update tests/sqlite_only.txt together with the @sqlite_only tags")

    def test_tags_skip_on_the_other_dialect(self):
        class Both(unittest.TestCase):
            @harness.sqlite_only("a file")
            def test_s(self):
                pass

            @harness.postgres_only("a server")
            def test_p(self):
                pass

            def test_any(self):
                pass

        result = unittest.TestResult()
        unittest.TestLoader().loadTestsFromTestCase(Both).run(result)
        skipped = {t._testMethodName: why for t, why in result.skipped}
        if harness.DIALECT == "sqlite":
            self.assertEqual(skipped, {"test_p": "PostgreSQL-only: a server"})
        else:
            self.assertEqual(skipped, {"test_s": "SQLite-only: a file"})
        self.assertEqual(harness.dialect_of(Both("test_s")), "sqlite")
        self.assertEqual(harness.dialect_of(Both("test_p")), "postgresql")
        self.assertIsNone(harness.dialect_of(Both("test_any")))

    def test_a_server_on_postgres_skips_until_the_server_supports_it(self):
        with mock.patch.object(harness, "SERVER_POSTGRES", False):
            with self.assertRaises(unittest.SkipTest) as cm:
                Server(dialect="postgresql")
        self.assertEqual(str(cm.exception), harness.PENDING_POSTGRES)


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


class Gate(unittest.TestCase):
    """tests/run.py's Postgres gate, on a fake result: CI's Postgres job fails rather than skip."""

    class Fake(unittest.TestCase):
        @harness.postgres_only("x")
        def test_pg(self):
            pass

        @harness.sqlite_only("y")
        def test_lite(self):
            pass

        def test_any(self):
            pass

    def gate(self, skipped, require=True, dialect="postgresql", expected=None, **part):
        tests = {n: self.Fake(n) for n in ("test_pg", "test_lite", "test_any")}
        result = mock.Mock(started=list(tests.values()), skipped=[(tests[n], why) for n, why in skipped.items()])
        lite = {tests["test_lite"].id()} if expected is None else expected
        with mock.patch.object(harness, "DIALECT", dialect), mock.patch.object(run, "expected_sqlite_only",
                                                                                  return_value=lite):
            return run.postgres_gate(result, require, **part)

    def test_a_real_postgres_run_passes(self):
        summary, problems = self.gate({"test_lite": "SQLite-only: y"})
        self.assertEqual(summary, "postgres tests ran: 1, skipped: 0 (pending TKT-121: 0)")
        self.assertEqual(problems, [])

    def test_pending_skips_fail(self):
        summary, problems = self.gate({"test_lite": "SQLite-only: y", "test_any": harness.PENDING_POSTGRES})
        self.assertIn("pending TKT-121: 1", summary)
        self.assertTrue(any("skipped as" in p for p in problems), problems)

    def test_nothing_ran_fails(self):
        _, problems = self.gate({"test_lite": "SQLite-only: y", "test_pg": "PostgreSQL-only: x"})
        self.assertIn("no Postgres test ran", problems)
        self.assertTrue(any("Postgres-only test(s) skipped" in p for p in problems), problems)

    def test_a_part_without_postgres_tests_does_not_fail_for_running_none(self):
        """TKT-347: bin/test --part. Only "no Postgres test ran" depends on what the part holds: a skipped
        Postgres test, a pending skip, a wrong SQLite-only skip and a run that is not on Postgres fail any part."""
        class NoPg(unittest.TestCase):
            def test_any(self):
                pass

        def gate(skipped, dialect="postgresql", **part):
            test = NoPg("test_any")
            result = mock.Mock(started=[test], skipped=[(test, why) for why in skipped])
            with mock.patch.object(harness, "DIALECT", dialect), mock.patch.object(run, "expected_sqlite_only",
                                                                                      return_value=set()):
                return run.postgres_gate(result, True, **part)

        self.assertEqual(gate([], holds_postgres=False),
                         ("postgres tests ran: 0, skipped: 0 (pending TKT-121: 0)", []))
        self.assertEqual(gate([])[1], ["no Postgres test ran"])                       # a whole run: as before
        self.assertEqual(gate([], holds_postgres=True)[1], ["no Postgres test ran"])  # the part that holds them
        self.assertTrue(gate([harness.PENDING_POSTGRES], holds_postgres=False)[1])
        self.assertTrue(gate([], dialect="sqlite", holds_postgres=False)[1])
        _, problems = self.gate({"test_lite": "SQLite-only: y", "test_pg": "PostgreSQL-only: x"}, holds_postgres=False)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("Postgres-only test(s) skipped", problems[0])
        _, problems = self.gate({"test_lite": "SQLite-only: y"}, expected=set(), holds_postgres=False)
        self.assertTrue(any("sqlite_only.txt" in p for p in problems), problems)

    def test_unexpected_sqlite_only_skips_fail(self):
        _, problems = self.gate({"test_lite": "SQLite-only: y"}, expected=set())
        self.assertTrue(any("sqlite_only.txt" in p for p in problems), problems)

    def test_required_but_not_a_postgres_run_fails(self):
        self.assertEqual(self.gate({}, dialect="sqlite"), (None, [
            f"{harness.REQUIRE_POSTGRES_VAR}=1 but {harness.TEST_URL_VAR} is not a postgresql:// URL"]))
        self.assertEqual(self.gate({}, dialect="sqlite", require=False), (None, []))

    def test_without_require_it_only_reports(self):
        summary, problems = self.gate({"test_any": harness.PENDING_POSTGRES}, require=False)
        self.assertIn("pending TKT-121: 1", summary)
        self.assertEqual(problems, [])


class CiOptions(unittest.TestCase):
    """tests/run.py's --require and --junit-xml (TKT-149): a CI stage can't go green because a JS shell or the
    build backend was missing, and CI gets every outcome, including setUpClass skips and failed subtests."""

    class Sample(unittest.TestCase):
        def test_ok(self):
            pass

        def test_fails(self):
            self.assertEqual(1, 2)

        def test_sub(self):
            for i in (1, 2):
                with self.subTest(i=i):
                    self.assertEqual(i, 1)

        @unittest.skip("no engine")
        def test_skipped(self):
            pass

    class ClassSkip(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            raise unittest.SkipTest("no hatchling")

        def test_never(self):
            pass

    def run_sample(self, *classes):
        suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in classes)
        with open(os.devnull, "w") as out:
            return run.Runner(stream=out, verbosity=0).run(suite)

    def test_split_options(self):
        self.assertEqual(run.split_options(["-k", "x", "--require", "a", "--junit-xml", "o.xml", "--require", "b"]),
                         ("o.xml", ["a", "b"], None, ["-k", "x"]))
        self.assertEqual(run.split_options(["--part", "2/4", "-k", "x"]), (None, [], (2, 4), ["-k", "x"]))
        for bad in (["--require"], ["--part"], ["--part", "2/4", "--part", "3/4"]):
            with self.assertRaises(SystemExit):
                run.split_options(bad)

    def test_require_gate(self):
        result = self.run_sample(self.Sample, self.ClassSkip)
        self.assertEqual(run.require_gate(result, ["test_ok", "test_fails"]), [])  # a failure is not a skip
        problems = run.require_gate(result, ["test_skipped", "ClassSkip", "nothing_like_this"])
        self.assertEqual(len(problems), 3, problems)
        self.assertIn("skipped", problems[0])
        self.assertIn("no hatchling", problems[1])
        self.assertIn("no test matching 'nothing_like_this' ran", problems[2])

    def test_find_tool_looks_on_path_then_in_the_fixed_folders(self):
        """TKT-278: a Foreman step's PATH has no Homebrew, and the shellcheck lints must still run there."""
        with tempfile.TemporaryDirectory() as tmp:
            on_path, fixed, empty = (os.path.join(tmp, d) for d in ("on-path", "fixed", "empty"))
            for d in (on_path, fixed, empty):
                os.mkdir(d)
            for d, mode in ((on_path, 0o755), (fixed, 0o755)):
                with open(os.path.join(d, "lint"), "w") as f:
                    f.write("#!/bin/sh\n")
                os.chmod(os.path.join(d, "lint"), mode)
            with open(os.path.join(fixed, "not-executable"), "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(os.path.join(fixed, "not-executable"), 0o644)
            os.mkdir(os.path.join(fixed, "a-folder"))
            self.assertEqual(harness.find_tool("lint", path=on_path, dirs=(fixed,)), os.path.join(on_path, "lint"))
            self.assertEqual(harness.find_tool("lint", path=empty, dirs=(empty, fixed)), os.path.join(fixed, "lint"))
            for missing in ("not-executable", "a-folder", "no-such-tool"):
                self.assertIsNone(harness.find_tool(missing, path=empty, dirs=(fixed,)), missing)
        self.assertEqual(harness.SHELLCHECK, harness.find_tool("shellcheck"))
        self.assertEqual(harness.TOOL_DIRS, ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"))

    def test_junit_xml(self):
        result = self.run_sample(self.Sample, self.ClassSkip)
        root = run.junit_xml(result, 1.5).getroot()
        cases = {c.get("name"): c for c in root.iter("testcase")}
        self.assertIsNone(cases["test_ok"].find("*"))
        self.assertIn("1 != 2", cases["test_fails"].find("failure").text)
        self.assertEqual(cases["test_skipped"].find("skipped").get("message"), "no engine")
        self.assertTrue(any(c.find("failure") is not None and "i=2" in n for n, c in cases.items()), list(cases))
        self.assertTrue(any("ClassSkip" in n and c.find("skipped") is not None for n, c in cases.items()), list(cases))
        self.assertEqual((root.get("tests"), root.get("failures"), root.get("errors"), root.get("skipped")),
                         (str(len(cases)), "2", "0", "2"))
        d = tmpdir(self)
        run.junit_xml(result, 1.5).write(d / "r.xml", encoding="utf-8", xml_declaration=True)
        self.assertTrue((d / "r.xml").read_text().startswith("<?xml"))


class LeakGuard(unittest.TestCase):
    """TKT-287: a socket or file a test leaves open fails that test. Python can only print such a warning
    ("Exception ignored ... ResourceWarning: unclosed socket"), and only when the object happens to be collected,
    so the runner collects after every test and turns what it finds into an error."""

    class Sample(unittest.TestCase):
        def test_clean(self):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))

        def test_leaves_a_socket(self):
            socket.socket().bind(("127.0.0.1", 0))

        def test_leaves_a_socket_in_a_cycle(self):
            # what a server that is never closed looks like: only the collector finds it
            holder = {"sock": socket.socket()}
            holder["self"] = holder

        def test_leaves_a_file(self):
            open(os.devnull)  # noqa: SIM115

    class LeakyClass(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            socket.socket()

        def test_first(self):
            pass

    def run_sample(self, cls):
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(cls)
        with warnings.catch_warnings(), run.LEAKS, open(os.devnull, "w") as out:
            warnings.simplefilter("error", ResourceWarning)  # bin/test's -W error::ResourceWarning
            result = run.Runner(stream=out, verbosity=0).run(suite)
            self.assertEqual(run.LEAKS.take(), [])  # each leak went to a test
            return result

    def test_a_leak_is_an_error_of_the_test_that_left_it(self):
        result = self.run_sample(self.Sample)
        errors = {t.id().rsplit(".", 1)[1]: text for t, text in result.errors}
        self.assertEqual(sorted(errors), ["test_leaves_a_file", "test_leaves_a_socket",
                                          "test_leaves_a_socket_in_a_cycle"], result.errors)
        for name in ("test_leaves_a_socket", "test_leaves_a_socket_in_a_cycle"):
            self.assertIn("RESOURCE LEAK found after this test", errors[name])
            self.assertIn("unclosed <socket.socket", errors[name])
        self.assertIn("unclosed file", errors["test_leaves_a_file"])
        self.assertFalse(result.wasSuccessful())
        self.assertEqual(result.testsRun, 4)

    def test_a_fixture_leak_goes_to_the_next_test(self):
        result = self.run_sample(self.LeakyClass)
        self.assertEqual(len(result.errors), 1, result.errors)
        self.assertIn("before this test started", result.errors[0][1])
        self.assertTrue(result.errors[0][0].id().endswith("test_first"))

    def test_a_leak_reaches_the_junit_report(self):
        root = run.junit_xml(self.run_sample(self.Sample), 1.0).getroot()
        self.assertEqual(root.get("errors"), "3")

    def test_other_unraisable_exceptions_go_to_the_previous_hook(self):
        seen = []
        before = sys.unraisablehook
        sys.unraisablehook = seen.append
        try:
            with run.LEAKS:
                class Loud:
                    def __del__(self):
                        raise ValueError("not a leak")
                Loud()
                self.assertEqual(run.LEAKS.take(), [])
            self.assertEqual(sys.unraisablehook, seen.append)  # put back on the way out
        finally:
            sys.unraisablehook = before
        self.assertEqual([type(u.exc_value) for u in seen], [ValueError])

    def test_bin_test_still_makes_resource_warnings_errors(self):
        self.assertIn("-W error::ResourceWarning", (ROOT / "bin" / "test").read_text())


@postgres_only("the harness's Postgres side: template, per-test databases, libpq isolation")
class PostgresHarness(unittest.TestCase):
    def setUp(self):
        self.pg = harness.postgres()

    def test_template_is_rebuilt_at_head(self):
        if str(ROOT) not in harness.sys.path:
            harness.sys.path.insert(0, str(ROOT))
        from lesto.storage import schema
        self.assertEqual(self.pg.template_revision(), schema.HEAD_REVISION)

    def test_each_server_gets_its_own_database_dropped_on_cleanup(self):
        a, b = Server(pending_ok=True), Server(pending_ok=True)
        self.addCleanup(a.cleanup)
        self.addCleanup(b.cleanup)
        self.assertNotEqual(a.database, b.database)
        for srv in (a, b):
            self.assertRegex(srv.database, harness.CLONE_RE)
            self.assertTrue(self.pg.exists(srv.database))
            self.assertEqual(self.pg.scalar(srv.database, "SELECT version_num FROM alembic_version"),
                             self.pg.template_revision())
            self.assertEqual(self.pg.scalar(srv.database, "SELECT count(*) FROM workflows WHERE builtin"), 1)
            env = srv.env()
            self.assertEqual(env["LESTO_DATABASE_URL"], srv.database_url)
            self.assertNotIn("LESTO_DB", env)
            self.assertEqual(env["LESTO_DATA_DIR"], str(srv.dir))
        with self.pg.connect(a.database) as conn:
            conn.execute("INSERT INTO projects (key, name, created_at, updated_at, workflow_id) "  # NOT NULL since 0002
                         "SELECT 'ISO', 'only in a', now(), now(), id FROM workflows WHERE builtin")
        self.assertEqual(self.pg.scalar(b.database, "SELECT count(*) FROM projects"), 0, "clones are separate")
        self.assertEqual(self.pg.scalar(self.pg.template(), "SELECT count(*) FROM projects"), 0, "template intact")
        name = a.database
        a.cleanup()
        self.assertFalse(self.pg.exists(name))

    def test_advisory_locks_are_per_database(self):
        """Two test servers never share a lease, write or migrate lock: neither the key nor its scope."""
        from lesto.storage.migrations.config import lock_key
        a, b = self.pg.clone(), self.pg.clone()
        self.addCleanup(self.pg.drop, a)
        self.addCleanup(self.pg.drop, b)
        self.assertNotEqual(lock_key(a, "public", "lease"), lock_key(b, "public", "lease"))
        key = lock_key(a, "public", "lease")
        with self.pg.connect(a) as holder, self.pg.connect(b) as other, self.pg.connect(a) as rival:
            self.assertTrue(holder.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0])
            self.assertFalse(rival.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0],
                             "same database: the lock is held")
            self.assertTrue(other.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0],
                            "another database: the same key is free")

    def test_libpq_variables_cannot_steer_the_harness(self):
        with mock.patch.dict(os.environ, {"PGOPTIONS": "-c application_name=poisoned", "PGDATABASE": "postgres",
                                          "PGHOST": "203.0.113.7", "PGCONNECT_TIMEOUT": "1"}):
            with self.pg.connect() as conn:
                db, app = conn.execute("SELECT current_database(), current_setting('application_name')").fetchone()
        self.assertEqual(db, self.pg.admin_db)
        self.assertNotEqual(app, "poisoned")

    def test_only_per_test_databases_are_dropped(self):
        for name in (self.pg.admin_db, harness.TEMPLATE_DB, "postgres", "lesto", "lesto_test_x"):
            with self.subTest(name), self.assertRaisesRegex(RuntimeError, "refused to drop"):
                self.pg.drop(name)


@postgres_only("the guard that the server really runs on PostgreSQL")
class PostgresGuard(unittest.TestCase):
    def test_server_reports_postgresql(self):
        """A.4: with LESTO_TEST_DATABASE_URL set, health must say postgresql. Before TKT-121 the server ignored
        LESTO_DATABASE_URL and served its temp SQLite file; this keeps a regression from passing by skipping."""
        srv = Server(pending_ok=True)
        self.addCleanup(srv.cleanup)
        srv.start()
        self.assertEqual(srv.get("/api/health")["database"]["type"], "postgresql",
                         "the server ignored LESTO_DATABASE_URL: Postgres support is TKT-121/TKT-138")


class Parts(unittest.TestCase):
    """bin/test --part K/N (TKT-347): the public CI runs the suite as N parallel jobs. Every test file is in
    exactly one part, whatever N, and what `--require` and the Postgres gate demand is some part's to answer."""

    FILES = run.test_files()
    NEW = ["test_a_file_added_later.py", "test_zz_another_new_one.py"]  # no line in tests/timings.txt
    DIALECTS = ("sqlite", "postgresql")
    REQUIRED = ("test_ui_logic", "test_shellcheck")   # what .github/workflows/ci.yml passes to --require

    @classmethod
    def setUpClass(cls):
        # a fresh loader, like Tags: every test of the suite, as a run without -k loads them
        cls.loaded = list(_flatten(unittest.TestLoader().discover(str(ROOT / "tests"),
                                                                  top_level_dir=str(ROOT / "tests"))))

    @classmethod
    def tearDownClass(cls):
        del cls.loaded

    def split(self, n, dialect, files=None):
        return run.split_parts(run.weights_for(self.FILES + self.NEW if files is None else files, dialect), n)

    def fake(self, module, name, *methods):
        cls = type(name, (unittest.TestCase,), {m: (lambda self: None) for m in methods})
        cls.__module__ = module
        return [cls(m) for m in methods]

    def part(self, k, n, files=("test_a.py", "test_b.py", "test_c.py")):
        return run.Part(k, n, list(files), {f: 10 for f in files})

    def test_the_file_list_is_what_discovery_loads(self):
        """The parts are cut from run.test_files(): it must be every file unittest loads tests from."""
        self.assertEqual({run.file_of(t) for t in self.loaded}, set(self.FILES))
        self.assertIn("test_harness.py", self.FILES)
        self.assertEqual(self.FILES, sorted(self.FILES))

    def test_every_file_is_in_exactly_one_part_for_any_number_of_parts(self):
        table = run.read_timings()
        for name in self.NEW:
            self.assertNotIn(name, table)
        files = self.FILES + self.NEW
        for dialect in self.DIALECTS:
            for n in range(1, 9):
                with self.subTest(dialect=dialect, n=n):
                    parts = self.split(n, dialect)
                    self.assertEqual(len(parts), n)
                    # equal as lists: nothing missing, nothing twice
                    self.assertEqual(sorted(f for part in parts for f in part), sorted(files))
                    self.assertTrue(all(parts), "a part without files")

    def test_every_loaded_test_runs_in_exactly_one_part(self):
        """The same, counted in tests: the parts' selections add up to the suite, and no test is in two."""
        for dialect in self.DIALECTS:
            for n in (1, 2, 4, 7):
                with self.subTest(dialect=dialect, n=n):
                    weights = run.weights_for(self.FILES, dialect)
                    kept = [run.Part(k, n, self.FILES, weights).select(self.loaded, []) for k in range(1, n + 1)]
                    self.assertEqual(sum(map(len, kept)), len(self.loaded))
                    self.assertEqual({id(t) for part in kept for t in part}, {id(t) for t in self.loaded})

    def test_the_split_is_the_same_everywhere(self):
        """It depends on the names and the weights only: not on the order the files are listed in, and the rule
        is fixed (heaviest first, to the lightest part, the lower number and the earlier name on a tie)."""
        self.assertEqual(run.split_parts({"a": 5, "b": 5, "c": 3, "d": 2, "e": 1}, 2), [["a", "c"], ["b", "d", "e"]])
        self.assertEqual(run.split_parts({"a": 1, "b": 1, "c": 1}, 5), [["a"], ["b"], ["c"], [], []])
        self.assertEqual(run.split_parts({}, 2), [[], []])
        files = self.FILES + self.NEW
        for dialect in self.DIALECTS:
            self.assertEqual(self.split(4, dialect, list(reversed(files))), self.split(4, dialect))
            self.assertEqual(self.split(4, dialect, files[1::2] + files[::2]), self.split(4, dialect))

    def test_a_file_without_a_line_weighs_the_median_of_its_column(self):
        table = {"test_a.py": (10, 400), "test_b.py": (30, 200), "test_c.py": (50, 300), "test_d.py": (70, 100)}
        self.assertEqual(run.weights_for(["test_a.py", "test_new.py"], "sqlite", table),
                         {"test_a.py": 10, "test_new.py": 30})
        self.assertEqual(run.weights_for(["test_a.py", "test_new.py"], "postgresql", table),
                         {"test_a.py": 400, "test_new.py": 200})
        self.assertEqual(run.weights_for(["test_new.py"], "sqlite", {}), {"test_new.py": 1})
        # and the new file changes nothing about where it runs from one call to the next
        for dialect in self.DIALECTS:
            owners = [[k for k, part in enumerate(self.split(4, dialect), 1) if name in part] for name in self.NEW]
            self.assertEqual([len(o) for o in owners], [1, 1])

    def test_the_timings_table(self):
        table = run.read_timings()
        self.assertEqual(sorted(set(table) - set(self.FILES)), [], "tests/timings.txt names files that are gone")
        self.assertGreater(len(table), 50)
        for dialect in self.DIALECTS:
            weights = run.weights_for(self.FILES, dialect)
            self.assertTrue(all(isinstance(w, int) and w >= 0 for w in weights.values()))
            # CI's 4 parts can only be even if no single file is more than a part's share, and they are even
            self.assertLess(max(weights.values()), sum(weights.values()) / 4)
            loads = [sum(weights[f] for f in part) for part in run.split_parts(weights, 4)]
            self.assertLess(max(loads), 1.1 * min(loads), loads)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timings.txt"
            path.write_text("# a comment\n\ntest_a.py 1.5 2\ntest_b.py 0.04 10.26\n")
            self.assertEqual(run.read_timings(path), {"test_a.py": (15, 20), "test_b.py": (0, 103)})
            for bad in ("test_a.py 1 2\ntest_a.py 1 2\n", "test_a.py 1\n", "test_a.py 1 2 3\n", "test_a.py x 2\n"):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    run.read_timings(path)

    def test_parse_part(self):
        self.assertEqual([run.parse_part(t) for t in ("1/1", "2/4", "4/4", "10/12")], [(1, 1), (2, 4), (4, 4), (10, 12)])
        for bad in ("0/4", "5/4", "2", "2/", "/4", "2/0", "a/4", "2/4/1", "-1/4", "1.0/4", " 1/4", "²/4", ""):
            with self.subTest(bad), self.assertRaises(SystemExit):
                run.parse_part(bad)

    def test_a_part_selects_the_tests_of_its_files(self):
        a, b, c = (self.fake(f"test_{x}", "Case", "test_one", "test_two") for x in "abc")
        for k, mine in ((1, a), (2, b), (3, c)):
            part = self.part(k, 3)
            self.assertEqual(part.select(a + b + c, []), mine)
            self.assertEqual((part.require, part.problems), ([], []))
            self.assertIn(f"1 of 3 test files, 2 of 6 tests, weight 1 of 3 s in timings.txt: test_{'abc'[k - 1]}.py",
                          part.notes[0])
        self.assertEqual(self.part(1, 1).select(a + b + c, []), a + b + c)
        # the order in which the tests were loaded is kept, so class and module fixtures run as in a whole run
        self.assertEqual(run.Part(1, 2, ["test_a.py", "test_b.py", "test_c.py"],
                                  {"test_a.py": 9, "test_b.py": 5, "test_c.py": 4}).select(c + a + b, []), a)
        self.assertEqual(run.Part(2, 2, ["test_a.py", "test_b.py", "test_c.py"],
                                  {"test_a.py": 9, "test_b.py": 5, "test_c.py": 4}).select(c + a + b, []), c + b)

    def test_a_file_that_failed_to_import_belongs_to_its_part(self):
        """unittest loads a stand-in test for it, which fails: in the part that owns the file, not nowhere."""
        (broken,) = _flatten(unittest.TestLoader().loadTestsFromName("test_b"))   # no such module here
        self.assertEqual(type(broken).__module__, "unittest.loader")
        self.assertEqual(run.file_of(broken), "test_b.py")
        a = self.fake("test_a", "Case", "test_one")
        self.assertEqual([self.part(k, 3).select(a + [broken], []) for k in (1, 2, 3)], [a, [broken], []])

    def test_a_test_from_a_file_outside_the_list_fails_every_part(self):
        a, stray = self.fake("test_a", "Case", "test_one"), self.fake("helpers", "Case", "test_one")
        for k in (1, 2, 3):
            part = self.part(k, 3)
            part.select(a + stray, [])
            self.assertEqual(len(part.problems), 1)
            self.assertIn("['helpers.py'], which no part runs", part.problems[0])

    def test_a_requirement_is_checked_by_the_parts_that_own_matching_tests(self):
        tests = (self.fake("test_a", "Case", "test_one", "test_lint") + self.fake("test_b", "Wheel", "test_one")
                 + self.fake("test_c", "Case", "test_lint_again"))
        wanted = ["test_b", "test_lint", "Wheel", "test_a.Case.test_one"]
        checked = []
        for k in (1, 2, 3):
            part = self.part(k, 3)
            part.select(tests, wanted)
            self.assertEqual(part.problems, [])
            checked.append(part.require)
        self.assertEqual(checked, [["test_lint", "test_a.Case.test_one"], ["test_b", "Wheel"], ["test_lint"]])
        part = self.part(1, 3)
        part.select(tests, wanted)
        self.assertIn("--require 'test_b': no test of this part matches; checked by part 2 of 3", part.notes)
        self.assertIn("--require 'Wheel': no test of this part matches; checked by part 2 of 3", part.notes)
        part = self.part(2, 3)
        part.select(tests, wanted)
        self.assertIn("--require 'test_lint': no test of this part matches; checked by part 1, 3 of 3", part.notes)

    def test_a_requirement_that_matches_no_test_fails_every_part(self):
        """Otherwise a typo, or a required file that was deleted, would be 'another part's' in every part."""
        tests = self.fake("test_a", "Case", "test_one")
        for k in (1, 2, 3):
            part = self.part(k, 3)
            part.select(tests, ["test_ui_logic"])
            self.assertEqual(part.problems, ["no test matching 'test_ui_logic' was loaded, so no part can run one"])
            self.assertEqual(part.require, [])

    def test_the_owning_part_fails_when_its_required_tests_skip(self):
        """End to end on the runner: the part that owns the tests is the one that goes red for a skip."""
        class Engine(unittest.TestCase):
            @unittest.skip("no engine")
            def test_needs_engine(self):
                pass

        class Other(unittest.TestCase):
            def test_fine(self):
                pass

        Engine.__module__, Other.__module__ = "test_a", "test_b"
        outcome = []
        for k in (1, 2):
            part = self.part(k, 2, ("test_a.py", "test_b.py"))

            class Runner(run.Runner):
                select = staticmethod(lambda tests, part=part: part.select(tests, ["Engine"]))

            suite = unittest.TestSuite([Engine("test_needs_engine"), Other("test_fine")])
            with open(os.devnull, "w") as out:
                result = Runner(stream=out, verbosity=0).run(suite)
            outcome.append((result.testsRun, part.require, len(run.require_gate(result, part.require)), part.problems))
        self.assertEqual(outcome, [(1, ["Engine"], 1, []), (1, [], 0, [])])

    def test_for_every_number_of_parts_what_ci_requires_has_an_owner(self):
        """With the real suite: for N = 1..8 on both databases, each --require text of the workflow is checked
        by at least one part and is no problem in any, and the Postgres-only tests are held by at least one
        part, each exactly once. So neither gate can be met by every part saying 'not mine'."""
        tagged = [t for t in self.loaded if harness.dialect_of(t) == "postgresql"]
        self.assertGreater(len(tagged), 20)
        for text in self.REQUIRED:
            self.assertTrue(any(text in t.id() for t in self.loaded), text)
        for dialect in self.DIALECTS:
            weights = run.weights_for(self.FILES, dialect)
            for n in range(1, 9):
                with self.subTest(dialect=dialect, n=n):
                    parts = [run.Part(k, n, self.FILES, weights) for k in range(1, n + 1)]
                    kept = [part.select(self.loaded, list(self.REQUIRED)) for part in parts]
                    self.assertEqual([part.problems for part in parts], [[]] * n)
                    for text in self.REQUIRED:
                        owners = [part.k for part in parts if text in part.require]
                        self.assertTrue(owners, text)
                        # and every matching test is in a part that checks the requirement
                        for part, tests in zip(parts, kept):
                            if any(text in t.id() for t in tests):
                                self.assertIn(part.k, owners)
                    held = [sum(harness.dialect_of(t) == "postgresql" for t in tests) for tests in kept]
                    self.assertEqual(sum(held), len(tagged))
                    self.assertTrue(any(held))

    def test_the_runner_counts_the_postgres_only_tests_it_was_given(self):
        """main() reads result.postgres_only to tell a part that holds Postgres-only tests from one that does not."""
        for cls, expected in ((Gate.Fake, 1), (CiOptions.Sample, 0)):
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(cls)
            with open(os.devnull, "w") as out:
                self.assertEqual(run.Runner(stream=out, verbosity=0).run(suite).postgres_only, expected)

    def test_the_parts_of_a_real_run_add_up(self):
        """bin/test itself, on this file's Tags and Gate classes: two parts run what one run runs, the part
        without the required tests passes and says who checks them, and a requirement nobody can check fails
        both."""
        def bin_test(*args):
            r = subprocess.run([sys.executable, "-W", "error::ResourceWarning", str(ROOT / "tests" / "run.py"),
                                "-k", "test_harness.Tags", "-k", "test_harness.Gate", *args],
                               env=clean_env(), cwd=str(ROOT), capture_output=True, text=True, timeout=300)
            ran = [int(n) for n in re.findall(r"^Ran (\d+) tests? in", r.stderr, re.M)]
            return r.returncode, ran, r.stderr

        code, whole, err = bin_test("--require", "test_harness.Tags")
        self.assertEqual((code, len(whole)), (0, 1), err)
        self.assertGreater(whole[0], 5)
        owner = run.Part(1, 2, self.FILES, run.weights_for(self.FILES, "sqlite")).owner["test_harness.py"]
        counts = {}
        for k in (1, 2):
            code, ran, err = bin_test("--part", f"{k}/2", "--require", "test_harness.Tags")
            self.assertEqual(code, 0, err)
            self.assertIn(f"part {k}/2: ", err)
            counts[k] = ran[0]
            if k != owner:
                self.assertIn(f"checked by part {owner} of 2", err)
        self.assertEqual(counts, {owner: whole[0], 3 - owner: 0})
        for k in (1, 2):
            code, ran, err = bin_test("--part", f"{k}/2", "--require", "no_test_is_called_this")
            self.assertEqual(code, 1, err)
            self.assertIn("PART FAILED: no test matching 'no_test_is_called_this' was loaded", err)
        self.assertEqual(bin_test("--part", "3/2")[0], 1)

    def test_a_part_that_holds_no_file_is_a_usage_error(self):
        """TKT-349: with more parts than test files a part is empty; it ran no test and was green."""
        n = len(self.FILES) + 1
        parts = run.split_parts(run.weights_for(self.FILES, "sqlite"), n)
        empty = next(k for k, files in enumerate(parts, 1) if not files)
        r = subprocess.run([sys.executable, "-W", "error::ResourceWarning", str(ROOT / "tests" / "run.py"),
                            "--part", f"{empty}/{n}"], env=clean_env(), cwd=str(ROOT), capture_output=True,
                           text=True, timeout=300)
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"bin/test: part {empty}/{n} holds no test file (there are {len(self.FILES)}); use fewer parts",
                      r.stderr)
        self.assertNotIn("Ran ", r.stderr)


class SignalsOfTheRun(unittest.TestCase):
    """tests/run.py's SignalWatch (TKT-349): a test that leaves SIGINT or SIGTERM changed is an error of that
    test, and the handler is put back for the next one."""

    def test_a_changed_handler_is_found_and_put_back(self):
        watch = run.SignalWatch()
        self.assertEqual(watch.take(), [])
        for sig in watch.SIGNALS:
            before = signal.getsignal(sig)
            self.addCleanup(signal.signal, sig, before)
            signal.signal(sig, lambda *a: None)   # not SIG_IGN: a run that is a background job starts with that
            found = watch.take()
            self.assertEqual(len(found), 1, found)
            self.assertIn(f"{sig.name} was left as", found[0])
            self.assertIs(signal.getsignal(sig), before)
            self.assertEqual(watch.take(), [])
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        os.set_blocking(w, False)
        signal.set_wakeup_fd(w)
        self.assertEqual(watch.take(), [f"signal.set_wakeup_fd was left at descriptor {w}"])
        self.assertEqual(signal.set_wakeup_fd(-1), -1)

    def test_the_run_fails_the_test_that_left_a_signal_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "test_leaves_it.py").write_text(
                "import signal, unittest\n"
                "def mine(*a): pass\n"   # not SIG_IGN: this run itself may have started with that
                "class Leaves(unittest.TestCase):\n"
                "    def test_a_changes_sigterm(self):\n"
                "        signal.signal(signal.SIGTERM, mine)\n"
                "    def test_b_finds_it_restored(self):\n"
                "        self.assertIsNot(signal.getsignal(signal.SIGTERM), mine)\n")
            code = ("import sys, unittest; sys.path.insert(0, sys.argv[1]); import run\n"
                    "with run.LEAKS:\n"
                    "    p = unittest.main(module=None, argv=['x', 'discover', '-s', sys.argv[2]], exit=False,\n"
                    "                      testRunner=run.Runner)\n"
                    "print('errors', [str(t) for t, _ in p.result.errors], [e for _, e in p.result.errors])\n")
            r = subprocess.run([sys.executable, "-c", code, str(ROOT / "tests"), tmp], env=clean_env(), cwd=tmp,
                               capture_output=True, text=True, timeout=120)
        self.assertIn("Ran 2 tests", r.stderr, r.stderr)
        self.assertEqual(r.stdout.count("SIGNAL HANDLER CHANGED, found after this test"), 1, r.stdout + r.stderr)
        self.assertIn("test_a_changes_sigterm", r.stdout)
        self.assertIn("SIGTERM was left as", r.stdout)
        self.assertNotIn("test_b_finds_it_restored", r.stdout)


if __name__ == "__main__":
    unittest.main()
