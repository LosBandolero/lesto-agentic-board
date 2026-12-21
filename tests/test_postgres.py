"""Postgres-only behaviour (ADR-0010 §6, Appendix A.3), with no Docker control from inside the tests.

- restart: pg_terminate_backend() on Lesto's backends stands in for a database restart
- unreachable at startup: the URL names a closed local port; a stdlib TCP forwarder opened on it later
  plays the database coming up
- pool exhaustion: LESTO_DB_POOL_SIZE=1 plus an outside session holding the write lock key
- missing driver: a stub psycopg package on PYTHONPATH that raises ImportError

- lease loss: pg_terminate_backend() on the lease connection (application_name lesto-lease); an outside
  session queued on the lease key takes it first, so the server's re-acquire fails deterministically
- a weakened setting: options=-c synchronous_commit=off in the URL
- a role without CREATE on the database: 0003's pg_trgm pre-flight refuses ("blocked")
- the canary: a role of our own whose password is a random CANARY-<hex>

Every server-level test needs server.py on PostgreSQL (TKT-121, harness.SERVER_POSTGRES). On a SQLite run they
are skipped as PostgreSQL-only, except the unit checks of pgserver's refusal rules, which need no database.
"""
import contextlib
import json
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import harness
from harness import PYTHON, ROOT, Server, free_port, pending_server_postgres, postgres_only

if str(ROOT) not in harness.sys.path:
    harness.sys.path.insert(0, str(ROOT))


def wait_for(cond, timeout=15, step=0.1):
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


def backends(pg, database):
    """Lesto's connections to its database (not ours)."""
    return pg.scalar(None, "SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid() "
                           "AND application_name NOT LIKE 'psql%%'", (database,))


class Forwarder:
    """A TCP forwarder from a local port to the test database server: 'the database comes up'."""

    def __init__(self, port, target):
        self.target = target
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(16)
        self.conns = []
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            upstream = socket.create_connection(self.target)
            self.conns += [client, upstream]
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pipe, args=(a, b), daemon=True).start()

    @staticmethod
    def _pipe(src, dst):
        with contextlib.suppress(OSError):
            while data := src.recv(65536):
                dst.sendall(data)
        with contextlib.suppress(OSError):
            dst.shutdown(socket.SHUT_WR)

    def close(self):
        self.sock.close()
        for c in self.conns:
            with contextlib.suppress(OSError):
                c.close()


class PostgresServerCase(unittest.TestCase):
    def setUp(self):
        self.pg = harness.postgres()

    def server(self, **kw):
        srv = Server(**kw)
        self.addCleanup(srv.cleanup)
        return srv


@postgres_only("a restart of the PostgreSQL server")
@pending_server_postgres
class DatabaseRestart(PostgresServerCase):
    def test_terminated_backends_give_503_then_recover_without_reusing_dead_connections(self):
        srv = self.server().start()
        srv.ok("POST", "/api/projects", {"key": "RS", "name": "Restart"})
        srv.ok("POST", "/api/projects/RS/tickets", {"title": "before"})
        killed = self.pg.scalar(None, "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                                      "WHERE datname = %s AND pid <> pg_backend_pid()", (srv.database,))
        self.assertGreater(killed, 0, "the server held no connection to terminate")
        statuses = []
        for _ in range(20):  # pool_pre_ping: a dead pooled connection is replaced, never handed out
            status, _ = srv.request("GET", "/api/projects/RS/board")
            statuses.append(status)
            if status == 200:
                break
            time.sleep(0.25)
        self.assertEqual(statuses[-1], 200, statuses)
        self.assertTrue(set(statuses) <= {200, 503}, f"only 503 while it reconnects, never a 500: {statuses}")
        srv.ok("POST", "/api/projects/RS/tickets", {"title": "after"})
        self.assertEqual([t["title"] for t in srv.get("/api/projects/RS/tickets")], ["before", "after"])
        self.assertTrue(srv.get("/api/health")["database"]["reachable"])
        self.assertNotIn("Traceback", srv.log())


@postgres_only("an unreachable PostgreSQL server at startup")
@pending_server_postgres
class UnreachableAtStartup(PostgresServerCase):
    def test_closed_port_stays_up_with_503_then_serves_once_the_database_comes_up(self):
        port = free_port()  # nothing listens here yet
        srv = self.server()
        real = self.pg.url_for(srv.database)
        srv.extra_env = {"LESTO_DATABASE_URL": real.set(drivername="postgresql", host="127.0.0.1", port=port)
                         .render_as_string(hide_password=False)}
        proc = srv.spawn()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=15)))
        self.assertTrue(wait_for(lambda: port_open(srv.port)), srv.log())
        status, health = srv.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertFalse(health["ok"])
        self.assertFalse(health["database"]["reachable"])
        self.assertTrue(health["database"]["starting"], "TKT-122: health says startup has not finished")
        self.assertNotIn(str(port), str(health), "health names no host or port (TKT-55)")
        req_status, body = srv.request("GET", "/api/projects")
        self.assertEqual(req_status, 503, body)
        self.assertIsNone(proc.poll(), "unreachable is not a crash: no exit, no launchd loop")
        fwd = Forwarder(port, (real.host, real.port or 5432))
        self.addCleanup(fwd.close)
        self.assertTrue(wait_for(lambda: srv.request("GET", "/api/health")[1]["ok"], timeout=60), srv.log())
        self.assertTrue(srv.get("/api/health")["database"]["reachable"])
        self.assertNotIn("starting", srv.get("/api/health")["database"])
        srv.ok("POST", "/api/projects", {"key": "UP", "name": "came up"})

    def test_retry_after_on_503(self):
        import urllib.error
        import urllib.request
        srv = self.server()
        srv.extra_env = {"LESTO_DATABASE_URL": f"postgresql://lesto@127.0.0.1:{free_port()}/lesto_test_closed"}
        proc = srv.spawn()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=15)))
        self.assertTrue(wait_for(lambda: port_open(srv.port)), srv.log())
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(srv.url + "/api/projects", timeout=10)
        with cm.exception as e:
            self.assertEqual(e.code, 503)
            self.assertTrue((e.headers.get("Retry-After") or "").isdigit(), dict(e.headers))


@postgres_only("the connection pool of the PostgreSQL engine")
@pending_server_postgres
class PoolExhaustion(PostgresServerCase):
    def test_pool_of_one_behind_a_held_write_lock_gives_503_and_leaks_nothing(self):
        from lesto.storage.migrations.config import lock_key
        srv = self.server(extra_env={"LESTO_DB_POOL_SIZE": "1", "LESTO_DB_POOL_TIMEOUT": "1"}).start()
        srv.ok("POST", "/api/projects", {"key": "PL", "name": "Pool"})
        key = lock_key(srv.database, "public", "write")
        results = {}
        with self.pg.connect(srv.database) as holder:
            holder.execute("SELECT pg_advisory_lock(%s)", (key,))  # every write now queues on the lock
            writer = threading.Thread(target=lambda: results.setdefault(
                "write", srv.request("POST", "/api/projects/PL/tickets", {"title": "queued"})[0]))
            writer.start()
            time.sleep(0.5)  # the writer holds the only pooled connection, waiting for the lock
            started = time.time()
            status, body = srv.request("GET", "/api/projects/PL/board")
            waited = time.time() - started
            self.assertEqual(status, 503, body)
            self.assertLess(waited, 5, "503 after pool_timeout (1 s), not a hang")
            holder.execute("SELECT pg_advisory_unlock(%s)", (key,))
        writer.join(30)
        self.assertIn(results.get("write"), (201, 200, 503), results)
        for _ in range(30):
            srv.get("/api/projects/PL/board")
        self.assertTrue(wait_for(lambda: backends(self.pg, srv.database) <= 3), "pool (1) + lease + overflow")
        self.assertEqual(srv.get("/api/health")["database"].get("pool_checked_out", 0), 0)


@postgres_only("the PostgreSQL driver (psycopg) being absent")
@pending_server_postgres
class MissingDriver(PostgresServerCase):
    def test_stub_psycopg_exits_before_the_bind_with_one_line(self):
        stub = Path(tempfile.mkdtemp(prefix="baton-test-stub-"))
        self.addCleanup(shutil.rmtree, stub, True)
        (stub / "psycopg").mkdir()
        (stub / "psycopg" / "__init__.py").write_text('raise ImportError("No module named psycopg (test stub)")\n')
        srv = self.server(extra_env={"PYTHONPATH": str(stub), "LESTO_FAILURE_BACKOFF_SECONDS": "0"})
        proc = srv.spawn()
        bound = False
        deadline = time.time() + 30
        while proc.poll() is None and time.time() < deadline:
            bound = bound or port_open(srv.port)
            time.sleep(0.05)
        self.assertIsNotNone(proc.poll(), "it must exit")
        proc.wait(timeout=15)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(bound, "the port is never bound")
        log = srv.log()
        self.assertIn("PostgreSQL support needs the driver", log)
        self.assertNotIn("Traceback", log)


# ---------------------------------------------------------------- TKT-121: the lease, startup checks, health, exports

def wait_health(srv, cond, timeout=20):
    """The health body once cond(health) holds (or the last one seen)."""
    last = None

    def check():
        nonlocal last
        try:
            last = srv.request("GET", "/api/health")[1]
        except OSError:
            return False
        return isinstance(last, dict) and cond(last)
    wait_for(check, timeout)
    return last


def lesto_db(srv, *args):
    return subprocess.run([PYTHON, "-m", "lesto", "db", *args], cwd=ROOT, env=srv.env(), capture_output=True,
                          text=True, timeout=120)


class RoleCase(PostgresServerCase):
    def role(self, password):
        """A login role of our own (not a superuser), dropped after everything else in the test."""
        name = f"lesto_test_role_{secrets.token_hex(4)}"
        with self.pg.connect() as admin:
            admin.execute(f'CREATE ROLE "{name}" LOGIN PASSWORD \'{password}\'')

        def drop():
            with self.pg.connect() as admin:
                admin.execute(f'DROP ROLE IF EXISTS "{name}"')
        self.addCleanup(drop)
        return name

    def url_as(self, database, role, password=None):
        url = self.pg.url_for(database).set(drivername="postgresql", username=role, password=password)
        return url.render_as_string(hide_password=False)


@postgres_only("the instance lease (one server per database)")
class InstanceLease(PostgresServerCase):
    def lease_pid(self, srv):
        return self.pg.scalar(None, "SELECT pid FROM pg_stat_activity WHERE datname = %s "
                                    "AND application_name = 'lesto-lease'", (srv.database,))

    def test_a_second_server_on_the_same_database_exits_and_touches_nothing(self):
        first = self.server().start()
        first.ok("POST", "/api/projects", {"key": "LS", "name": "Lease"})
        second = self.server(database=first.database, extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0",
                                                                 "LESTO_DB_LEASE_WAIT_SECONDS": "0"})
        proc = second.spawn()
        self.assertEqual(proc.wait(timeout=60), 1, second.log())
        log = second.log()
        self.assertIn("holds this database's lease", log)
        self.assertNotIn("running at", log)
        self.assertNotIn("Traceback", log)
        self.assertFalse((second.dir / "exports").exists(), "no export, no migration: nothing touched")
        first.ok("POST", "/api/projects/LS/tickets", {"title": "still mine"})
        self.assertEqual(first.get("/api/health")["database"]["lease"], "held")

    def test_lease_loss_is_reacquired_or_pauses_writes_until_it_is_back(self):
        srv = self.server(extra_env={"LESTO_DB_LEASE_CHECK_SECONDS": "0.2"}).start()
        srv.ok("POST", "/api/projects", {"key": "LL", "name": "Lease loss"})
        # 1. the lease connection dies (a network blip): the next tick takes the lease again
        old = self.lease_pid(srv)
        self.assertIsNotNone(old)
        self.pg.scalar(None, "SELECT pg_terminate_backend(%s)", (old,))
        self.assertTrue(wait_for(lambda: self.lease_pid(srv) not in (None, old)), srv.log())
        self.assertEqual(srv.get("/api/health")["database"]["lease"], "held")
        srv.ok("POST", "/api/projects/LL/tickets", {"title": "after a blip"})
        # 2. someone else gets the key first: writes answer 503, reads go on, health says lost
        key = srv.lock_key("lease")
        with self.pg.connect(srv.database) as holder:
            queued = threading.Thread(target=lambda: holder.execute("SELECT pg_advisory_lock(%s)", (key,)))
            queued.start()  # waits behind the server's session lock, so it is granted the moment that ends
            self.assertTrue(wait_for(lambda: self.pg.scalar(None, "SELECT count(*) FROM pg_locks WHERE NOT granted "
                                                                  "AND locktype = 'advisory'") > 0))
            self.pg.scalar(None, "SELECT pg_terminate_backend(%s)", (self.lease_pid(srv),))
            queued.join(15)
            health = wait_health(srv, lambda h: h["database"]["lease"] == "lost")
            self.assertEqual(health["database"]["lease"], "lost", srv.log())
            status, body = srv.request("POST", "/api/projects/LL/tickets", {"title": "refused"})
            self.assertEqual((status, body.get("lease")), (503, "lost"), body)
            self.assertEqual(len(srv.get("/api/projects/LL/tickets")), 1, "reads are served")
            holder.execute("SELECT pg_advisory_unlock(%s)", (key,))
        # 3. the key is free again: the lease comes back and so do writes
        health = wait_health(srv, lambda h: h["database"]["lease"] == "held")
        self.assertEqual(health["database"]["lease"], "held", srv.log())
        srv.ok("POST", "/api/projects/LL/tickets", {"title": "back"})
        log = srv.log()
        self.assertIn("database lease lost", log)
        self.assertIn("database lease re-acquired", log)
        self.assertNotIn("Traceback", log)

    def test_a_server_restarted_after_kill_9_gets_the_lease(self):
        srv = self.server().start()
        srv.ok("POST", "/api/projects", {"key": "K9", "name": "kill -9"})
        srv.kill()
        started = time.time()
        srv.start(timeout=60)
        self.assertLess(time.time() - started, 30, "bounded: the dead session ends and the lease is free")
        self.assertEqual(srv.get("/api/health")["database"]["lease"], "held")
        self.assertEqual(srv.get("/api/projects/K9")["key"], "K9")


@postgres_only("PostgreSQL's durability settings and health fields")
class StartupChecksAndHealth(RoleCase):
    def test_weakened_durability_warns_in_the_log_and_health(self):
        srv = self.server()
        srv.extra_env = {"LESTO_DATABASE_URL": srv.database_url + "?options=-c%20synchronous_commit%3Doff"}
        srv.start()
        warnings = srv.get("/api/health")["database"]["warnings"]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("synchronous_commit=off", warnings[0])
        self.assertIn("WARNING: PostgreSQL synchronous_commit=off", srv.log())

    def test_health_has_pool_and_lease_but_no_host_port_user_or_database(self):
        srv = self.server().start()
        health = srv.get("/api/health")
        self.assertTrue(health["ok"])
        db = health["database"]
        self.assertEqual(set(db), {"type", "reachable", "latency_ms", "schema", "schema_revision", "lease",
                                   "pool_size", "pool_checked_out", "warnings"})
        self.assertEqual((db["type"], db["schema"], db["lease"], db["pool_size"], db["warnings"]),
                         ("postgresql", "current", "held", 10, []))
        url = self.pg.url_for(srv.database)
        text = json.dumps(health)
        for secret in (srv.database, url.host, str(url.port or 5432), url.username):
            self.assertNotIn(f'"{secret}"', text)
            self.assertNotIn(f"{secret}", json.dumps(db), "health names no host, port, user or database (TKT-55)")

    def test_startup_logs_one_settings_line_without_secrets(self):
        """TKT-122: one server.log line with the operating settings in effect (docs/operations/postgres.md), naming
        where the password came from but no host, port, user, database or password."""
        password = f"CANARY-{secrets.token_hex(8)}"
        role = self.role(password)
        database = self.pg.clone()
        self.addCleanup(self.pg.drop, database)
        with self.pg.connect(database) as owner:
            for grant in ("ALL ON SCHEMA public", "ALL ON ALL TABLES IN SCHEMA public",
                          "ALL ON ALL SEQUENCES IN SCHEMA public"):
                owner.execute(f'GRANT {grant} TO "{role}"')
        srv = self.server(database=database)
        srv.extra_env = {"LESTO_DATABASE_URL": self.url_as(database, role), "LESTO_DB_PASSWORD": password,
                         "LESTO_DB_POOL_SIZE": "4", "LESTO_EXPORT_MINUTES": "0", "LESTO_AUTO_MIGRATE": "0"}
        srv.start()
        lines = [line for line in srv.log().splitlines() if "PostgreSQL settings:" in line]
        self.assertEqual(len(lines), 1, srv.log())
        line = lines[0]
        for part in ("pool 4 (wait 5s, recycle 1800s)", "lock_timeout 10s", "lease check every 10s",
                     "JSON export off (LESTO_EXPORT_MINUTES=0)", "mirror off", "auto-migrate off",
                     "password from LESTO_DB_PASSWORD", "sslmode=prefer"):
            self.assertIn(part, line)
        url = self.pg.url_for(database)
        for secret in (password, database, role, str(url.port or 5432)):
            self.assertNotIn(secret, line)

    def test_missing_pg_trgm_privilege_is_blocked_not_a_crash(self):
        """0003's pre-flight on an empty database whose role may not CREATE EXTENSION: schema "blocked" with the
        reason, 503 elsewhere, and the server stays up (ADR-0010 §11 decision 5's amendment)."""
        password = secrets.token_hex(8)
        role = self.role(password)
        database = self.pg.empty()
        self.addCleanup(self.pg.drop, database)
        with self.pg.connect(database) as owner:
            owner.execute(f'GRANT USAGE, CREATE ON SCHEMA public TO "{role}"')
        srv = self.server(database=database, extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0"})
        srv.extra_env["LESTO_DATABASE_URL"] = self.url_as(database, role, password)
        proc = srv.spawn()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=15)))
        health = wait_health(srv, lambda h: h["database"]["schema"] == "blocked", timeout=30)
        self.assertEqual(health["database"]["schema"], "blocked", srv.log())
        self.assertIn("pg_trgm", health["database"]["schema_reason"])
        self.assertFalse(health["ok"])
        self.assertEqual(srv.request("GET", "/api/projects")[0], 503)
        self.assertIsNone(proc.poll(), "blocked stays up")
        self.assertEqual(self.pg.scalar(database, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"), 0,
                         "nothing was created")

    def test_canary_password_never_leaks(self):
        """ADR-0010 A.5 on a running Postgres server: the password (from LESTO_DB_PASSWORD_FILE) is in no log
        line, health, error body, export, exports file or `lesto db` output."""
        password = f"CANARY-{secrets.token_hex(8)}"
        role = self.role(password)
        database = self.pg.clone()
        self.addCleanup(self.pg.drop, database)
        with self.pg.connect(database) as owner:
            for grant in ("ALL ON SCHEMA public", "ALL ON ALL TABLES IN SCHEMA public",
                          "ALL ON ALL SEQUENCES IN SCHEMA public"):
                owner.execute(f'GRANT {grant} TO "{role}"')
        secret = Path(tempfile.mkdtemp(prefix="baton-test-secret-")) / "pw"
        self.addCleanup(shutil.rmtree, secret.parent, True)
        secret.write_text(password + "\n")
        secret.chmod(0o600)  # TKT-194: the server refuses a wider mode
        srv = self.server(database=database, mirror=True)
        srv.extra_env = {"LESTO_DATABASE_URL": self.url_as(database, role), "LESTO_DB_PASSWORD_FILE": str(secret)}
        srv.start()
        srv.ok("POST", "/api/projects", {"key": "CAN", "name": "canary"})
        srv.ok("POST", "/api/projects/CAN/tickets", {"title": "t", "description": "d"})
        seen = [json.dumps(srv.get("/api/health")), json.dumps(srv.get("/api/export")),
                json.dumps(srv.ok("POST", "/api/backups")), json.dumps(srv.request("GET", "/api/activity?limit=abc")[1])]
        seen += [lesto_db(srv, "current").stdout, lesto_db(srv, "upgrade", "--sql").stdout]
        srv.stop()
        seen.append(srv.log())
        seen += [f.read_text() for f in srv.dir.rglob("*") if f.is_file() and f != secret]
        self.assertTrue(list((srv.dir / "exports").glob("*.json")))
        for text in seen:
            self.assertNotIn(password, text)


class RefusalRules(unittest.TestCase):
    """pgserver's refusal lines, unit-level (A.3 "Pooler: a simulated pid change"); no database needed."""

    def test_version_rule(self):
        from lesto.storage import pgserver
        self.assertIsNone(pgserver.version_problem(150000))
        self.assertIsNone(pgserver.version_problem("180006"))
        self.assertEqual(pgserver.version_problem(140012), "PostgreSQL 14 is too old; Lesto needs PostgreSQL 15 or newer")
        self.assertIn("PostgreSQL 9.6 is too old", pgserver.version_problem(90624))

    def test_pooler_rule(self):
        from lesto.storage import pgserver
        self.assertIsNone(pgserver.pooler_problem([4711, 4711]))
        line = pgserver.pooler_problem([4711, 4712])
        self.assertIn("transaction-mode connection pooler", line)
        self.assertIn("session", line)
        self.assertNotIn("\n", line)

    def test_server_checks_refuse_a_changing_backend(self):
        """server_checks on a fake engine whose backend pid differs per transaction: Refused, one line."""
        from unittest import mock

        from lesto.storage import pgserver
        values = iter(["150019", 101, 202])
        conn = mock.MagicMock()
        conn.execute.side_effect = lambda *_a, **_k: mock.Mock(scalar=lambda: next(values))
        engine = mock.MagicMock()
        engine.connect.return_value.__enter__.return_value = conn
        with self.assertRaises(pgserver.Refused) as cm:
            pgserver.server_checks(engine)
        self.assertIn("transaction-mode connection pooler", str(cm.exception))


class StartupRetryRules(unittest.TestCase):
    """ADR-0010 §11, TKT-121 rulings: the backoff is capped at 30 s, and a refused login is named as such."""

    def setUp(self):
        d = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, d, True)
        self.mod = harness.load_server_module(d)

    def test_backoff_doubles_to_a_30_second_cap(self):
        delays, d = [], 1.0
        for _ in range(8):
            delays.append(d)
            d = self.mod.next_backoff(d)
        self.assertEqual(delays, [1, 2, 4, 8, 16, 30, 30, 30])

    def test_reason_names_a_refused_login_and_nothing_else(self):
        from unittest import mock
        reason = self.mod.unreachable_reason
        self.assertEqual(reason(mock.Mock(orig=mock.Mock(sqlstate="28P01"))), "authentication failed")
        self.assertEqual(reason(mock.Mock(orig=mock.Mock(sqlstate="28000"))), "authentication failed")
        self.assertEqual(reason(RuntimeError('connection to server at "db" failed: FATAL:  password '
                                             'authentication failed for user "app"')), "authentication failed")
        self.assertEqual(reason(RuntimeError('connection to server at "db", port 5432 failed: Connection refused')),
                         "unreachable")


@postgres_only("startup against a database that refuses the login, or is busy migrating")
class StartupWaits(PostgresServerCase):
    def test_a_refused_login_is_retried_with_a_reason_and_one_line_per_step(self):
        srv = self.server()
        wrong = f"WRONG-{secrets.token_hex(6)}"
        srv.extra_env = {"LESTO_DATABASE_URL": self.pg.url_for(srv.database).set(
            drivername="postgresql", password=wrong).render_as_string(hide_password=False)}
        proc = srv.spawn()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=15)))
        health = wait_health(srv, lambda h: h["database"].get("reason") == "authentication failed")
        self.assertEqual((health["ok"], health["database"]["reachable"], health["database"].get("reason")),
                         (False, False, "authentication failed"), srv.log())
        self.assertEqual(srv.request("GET", "/api/projects")[0], 503)
        time.sleep(7.5)  # attempts at about 0, 1, 3 and 7 s
        lines = [ln for ln in srv.log().splitlines() if "database unreachable" in ln]
        self.assertTrue(all("(authentication failed)" in ln for ln in lines), lines)
        self.assertTrue(3 <= len(lines) <= 5, lines)
        waits = [float(ln.rsplit("retrying in ", 1)[1].rstrip("s")) for ln in lines]
        self.assertEqual(waits, [min(2 ** i, 30) for i in range(len(waits))])
        self.assertNotIn(wrong, srv.log())
        self.assertNotIn(self.pg.url_for(srv.database).username, " ".join(lines), "the driver's text names the user")
        self.assertIsNone(proc.poll(), "retried, not a crash loop")

    def test_a_starting_server_waits_for_a_concurrent_migration(self):
        """The migration session runs with lock_timeout = 0 even when the URL's options set one: a server that
        starts while someone else holds the migrate lock (`lesto db upgrade`) waits, then migrates."""
        database = self.pg.empty()
        self.addCleanup(self.pg.drop, database)
        srv = self.server(database=database)
        srv.extra_env["LESTO_DATABASE_URL"] = srv.database_url + "?options=-c%20lock_timeout%3D2000"
        key = srv.lock_key("migrate")
        with self.pg.connect(database) as holder:
            holder.execute("SELECT pg_advisory_lock(%s)", (key,))
            proc = srv.spawn()
            self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=15)))
            time.sleep(12)
            status, health = srv.request("GET", "/api/health")
            self.assertEqual(status, 200)
            self.assertFalse(health["ok"], srv.log())
            self.assertIsNone(proc.poll(), f"it waits rather than giving up:\n{srv.log()}")
            self.assertEqual(self.pg.scalar(database, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"),
                             0, "nothing migrated while the lock is held")
            holder.execute("SELECT pg_advisory_unlock(%s)", (key,))
        self.assertTrue(wait_health(srv, lambda h: h["ok"], timeout=60)["ok"], srv.log())
        self.assertNotIn("migration failed", srv.log())
        srv.ok("POST", "/api/projects", {"key": "MW", "name": "waited"})


@postgres_only("lesto db and the schema states on PostgreSQL")
class SchemaStatesOnPostgres(PostgresServerCase):
    def test_lesto_db_upgrade_current_and_a_guarded_stamp(self):
        database = self.pg.empty()
        self.addCleanup(self.pg.drop, database)
        srv = self.server(database=database)
        r = lesto_db(srv, "current")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("revision: none (empty)", r.stdout)
        self.assertIn("schema:   pending", r.stdout)
        r = lesto_db(srv, "upgrade")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("schema: current", r.stdout)
        self.assertIn("schema:   current", lesto_db(srv, "current").stdout)
        srv.start()
        r = lesto_db(srv, "stamp", "0002_portable", "--force")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("holds this database's lease", r.stderr)
        self.assertIn("nothing to do", lesto_db(srv, "upgrade", "--sql").stdout)

    def test_auto_migrate_off_stays_pending_until_lesto_db_upgrade(self):
        database = self.pg.empty()
        self.addCleanup(self.pg.drop, database)
        srv = self.server(database=database, extra_env={"LESTO_AUTO_MIGRATE": "0",
                                                        "LESTO_DB_LEASE_CHECK_SECONDS": "0.2"})
        proc = srv.spawn()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=15)))
        health = wait_health(srv, lambda h: h["database"]["schema"] == "pending")
        self.assertEqual(health["database"]["schema"], "pending", srv.log())
        self.assertEqual(srv.request("GET", "/api/projects")[0], 503)
        r = lesto_db(srv, "upgrade")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(wait_health(srv, lambda h: h["ok"])["ok"], srv.log())
        srv.ok("POST", "/api/projects", {"key": "PD", "name": "was pending"})

    def test_a_newer_database_stays_up_and_refuses(self):
        srv = self.server()
        self.pg.scalar(srv.database, "UPDATE alembic_version SET version_num = '9999_future' RETURNING 1")
        proc = srv.spawn()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait(timeout=15)))
        health = wait_health(srv, lambda h: h["database"]["schema"] == "newer")
        self.assertEqual(health["database"]["schema"], "newer", srv.log())
        self.assertEqual(srv.request("POST", "/api/projects", {"key": "NO", "name": "x"})[0], 503)
        self.assertEqual(self.pg.scalar(srv.database, "SELECT version_num FROM alembic_version"), "9999_future")


@postgres_only("the JSON export that replaces snapshots on PostgreSQL")
class ExportsOnPostgres(PostgresServerCase):
    def test_exports_replace_snapshots_and_the_mirror_gets_json_only(self):
        srv = self.server(mirror=True).start()
        srv.ok("POST", "/api/projects", {"key": "EX", "name": "Export"})
        srv.ok("POST", "/api/projects/EX/tickets", {"title": "in the export"})
        name = srv.ok("POST", "/api/backups")["backup"]
        exported = json.loads((srv.dir / "exports" / name).read_text())
        self.assertEqual([p["key"] for p in exported["projects"]], ["EX"])
        self.assertEqual([t["title"] for t in exported["projects"][0]["tickets"]], ["in the export"])
        self.assertIn(name, [b["file"] for b in srv.get("/api/backups")])
        self.assertEqual(srv.get("/api/health")["backups"]["last_snapshot_file"], name)
        self.assertEqual(json.loads((srv.mirror / "lesto-latest.json").read_text())["projects"][0]["key"], "EX")
        self.assertEqual([p for p in srv.dir.rglob("*") if p.suffix in (".db", ".tmp")], [],
                         "no SQLite file, snapshot or leftover temp file on PostgreSQL")
        srv.ok("POST", "/api/projects/EX/tickets", {"title": "after"})
        srv.stop()  # a change since the last export: one more at shutdown
        self.assertIn("export (shutdown)", srv.log())


if __name__ == "__main__":
    unittest.main()
