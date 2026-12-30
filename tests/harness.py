"""Throwaway Lesto instances for tests.

Every instance gets a fresh temp dir (DB, backups, logs, optional mirror) and a free
port, with all LESTO_* / BATON_* / TICKETING_* and libpq PG* variables stripped from the environment and
LESTO_DATA_DIR pinned to the temp dir, so a test can never touch the production DB, port 7777, the live
iCloud mirror or a database a developer's shell points at (ADR-0010 §8, A.4).

The dialect (TKT-123): LESTO_TEST_DATABASE_URL selects it, SQLite when unset (every developer run).
With a postgresql:// URL (local host, database named lesto_test*), the harness drops and rebuilds the
template database lesto_test_tpl once per run, migrates it to head with Alembic and checks it is at head;
each test server then gets its own database, CREATE DATABASE lesto_test_<hex> TEMPLATE lesto_test_tpl,
dropped on cleanup. A database per test also gives each server its own advisory locks (Postgres scopes them
to the database, and config.lock_key folds the database name in as well).

Tags: @sqlite_only(reason) and @postgres_only(reason) skip on the other dialect; tests/sqlite_only.txt is
the committed list of every SQLite-only test. Until the server speaks Postgres (TKT-121/TKT-138,
SERVER_POSTGRES below), a Server on Postgres skips with PENDING_POSTGRES; tests/run.py counts those skips,
and with LESTO_TEST_REQUIRE_POSTGRES=1 (CI) any of them fails the run.
"""
import atexit
import contextlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable


def other_case(path):
    """`path` spelled in the other letter case, or None where that is not the same folder (a case-sensitive disk).
    macOS disks usually ignore case, and a path typed in another case then reaches the same checkout (TKT-269)."""
    swapped = Path(str(path).swapcase())
    try:
        return swapped if str(swapped) != str(path) and os.path.samefile(swapped, path) else None
    except OSError:
        return None
PROD_PORT = 7777
PROD_DATA = (ROOT / "data").resolve()
ENV_PREFIXES = ("LESTO_", "BATON_", "TICKETING_")  # the server's settings prefixes, newest first (TKT-99)
STRIPPED_PREFIXES = ENV_PREFIXES + ("PG",)  # plus libpq's PGHOST, PGUSER, PGPASSWORD, PGSERVICE, ... (A.4)
# Set by systemd for everything a unit starts, and so inherited by a suite that runs under one (a GitHub Actions
# runner is a systemd service). The server reads them to tell a service from a person at a terminal
# (started_from_terminal), so a test server must not inherit them; a test that wants them passes them itself
# (TKT-277, TKT-280).
STRIPPED_NAMES = ("INVOCATION_ID", "SYSTEMD_EXEC_PID")
MIRROR_KEYS = tuple(p + "MIRROR_DIR" for p in ENV_PREFIXES)
# How long Server.start() waits for /api/health, and Server.request() for an answer (TKT-180). A healthy start
# takes ~0.3 s here, but a CI agent at background QoS (E-cores only, throttled I/O) took over 15 s at times,
# with an empty log. A server that exits is still reported at once (start() polls the process); only a hung
# one waits this long, so the headroom costs nothing on a passing run.
STARTUP_TIMEOUT = 60
REQUEST_TIMEOUT = 30

# --- Dialect selection (TKT-123, ADR-0010 §8)
TEST_URL_VAR = "LESTO_TEST_DATABASE_URL"
REQUIRE_POSTGRES_VAR = "LESTO_TEST_REQUIRE_POSTGRES"  # CI's Postgres job: tests/run.py fails on any PG skip
# True since TKT-121: server.py serves from LESTO_DATABASE_URL. Before that a Server on Postgres would have
# silently run on SQLite (the server ignored the URL), so it skipped instead, and CI's Postgres job said so.
SERVER_POSTGRES = True
PENDING_POSTGRES = "pending: the server on PostgreSQL lands in TKT-121/TKT-138"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
TEMPLATE_DB = "lesto_test_tpl"
CLONE_RE = re.compile(r"^lesto_test_[0-9a-f]{12}$")


def check_test_url(raw):
    """The dialect a test URL selects: "sqlite" (unset or sqlite:) or "postgresql". The counterpart of
    assert_safe: a Postgres URL must name a local host explicitly and a database called lesto_test*."""
    raw = (raw or "").strip()
    if not raw or raw.startswith("sqlite:"):
        return "sqlite"
    scheme = raw.split(":", 1)[0].lower()
    if scheme.split("+", 1)[0] not in ("postgresql", "postgres"):
        raise RuntimeError(f"{TEST_URL_VAR}: unsupported scheme {scheme!r} (sqlite or postgresql)")
    parts = urlsplit(raw)
    if (parts.hostname or "") not in LOCAL_HOSTS:
        raise RuntimeError(f"{TEST_URL_VAR}: refused host {parts.hostname or '(none)'!r}; tests only use a local "
                           f"server named explicitly ({', '.join(LOCAL_HOSTS)})")
    database = parts.path.lstrip("/")
    if not database.startswith("lesto_test"):
        raise RuntimeError(f"{TEST_URL_VAR}: refused database {database or '(none)'!r}; it must be named lesto_test*")
    if database == TEMPLATE_DB or CLONE_RE.match(database):
        raise RuntimeError(f"{TEST_URL_VAR}: refused database {database!r}; the harness creates and drops that name")
    if {"host", "hostaddr", "service"} & {k.lower() for k in parse_qs(parts.query)}:
        raise RuntimeError(f"{TEST_URL_VAR}: host, hostaddr and service query parameters are refused; "
                           "put the host in the URL")
    return "postgresql"


DIALECT = check_test_url(os.environ.get(TEST_URL_VAR))  # a bad URL stops the run here, never a silent skip


def _tag(dialect, reason):
    def deco(obj):
        obj.__lesto_dialect__ = dialect
        obj.__lesto_dialect_reason__ = reason
        label = "SQLite" if dialect == "sqlite" else "PostgreSQL"
        return unittest.skipIf(DIALECT != dialect, f"{label}-only: {reason}")(obj)
    return deco


def sqlite_only(reason):
    """For tests whose subject exists only on SQLite: the file, its kill -9 durability, snapshots, the mirror,
    pre-Alembic files, the flock. Each one is listed in tests/sqlite_only.txt."""
    return _tag("sqlite", reason)


def postgres_only(reason):
    return _tag("postgresql", reason)


def pending_server_postgres(obj):
    """A Postgres test that needs server.py on Postgres: skipped until SERVER_POSTGRES (TKT-121)."""
    return unittest.skipUnless(SERVER_POSTGRES, PENDING_POSTGRES)(obj)


def dialect_of(test):
    """The dialect tag of a TestCase instance ("sqlite", "postgresql" or None for both)."""
    method = getattr(test, getattr(test, "_testMethodName", ""), None)
    return getattr(method, "__lesto_dialect__", None) or getattr(type(test), "__lesto_dialect__", None)


def _home_path(rel):
    """~/rel resolved, or None when there is no home directory (some CI containers)."""
    try:
        return (Path.home() / rel).resolve()
    except (RuntimeError, KeyError):
        return None


def _configured_mirrors():
    """Mirror dirs the live setup may use: LESTO_MIRROR_DIR (or a pre-rename name) in the shell and in data/config.env."""
    found = [os.environ.get(k, "") for k in MIRROR_KEYS]
    with contextlib.suppress(OSError):
        for line in (PROD_DATA / "config.env").read_text().splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.strip() in MIRROR_KEYS:
                found.append(value.strip().strip("'\""))
    return [Path(m).expanduser().resolve() for m in found if m.strip()]


# iCloud Drive is macOS-only; on Linux the path simply never exists, so the check costs nothing there
# but is never skipped on a Mac (TKT-69).
ICLOUD = _home_path("Library/Mobile Documents")
FORBIDDEN = tuple(p for p in (PROD_DATA, ICLOUD, *_configured_mirrors()) if p is not None)


# Where a linter may be when PATH has no package manager's bin, as in a Foreman step (the list of ci/find-python).
TOOL_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")


def find_tool(name, path=None, dirs=TOOL_DIRS):
    """The absolute path of an executable `name`: from PATH (or `path`), else from the fixed install
    locations in `dirs`; None when it is in neither."""
    found = shutil.which(name, path=path)
    if found:
        return found
    for d in dirs:
        candidate = os.path.join(d, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


SHELLCHECK = find_tool("shellcheck")  # CI requires its tests: bin/test --require test_shellcheck (TKT-278)


def clean_env(**extra):
    """os.environ without any LESTO_/BATON_/TICKETING_ setting, libpq PG* variable or systemd's INVOCATION_ID and
    SYSTEMD_EXEC_PID, plus `extra`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(STRIPPED_PREFIXES) and k not in STRIPPED_NAMES}
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _sets(env, suffix):
    """True if `env` sets <prefix><suffix> under any generation's prefix (LESTO_DB, BATON_DB, ...)."""
    return any(f"{p}{suffix}" in env for p in ENV_PREFIXES)


class Postgres:
    """The run's Postgres side: one admin connection URL, the template, and the per-test databases.

    The template is rebuilt on first use in every run (never cached between runs or in CI) and checked to be
    at the code's head revision. Every connection the harness opens is closed; libpq's PG* variables are
    hidden from it while it connects, so only the URL decides where it goes."""

    def __init__(self, raw_url):
        check_test_url(raw_url)
        self._raw = raw_url
        self._lock = threading.Lock()
        self._template_ready = False
        self._databases = set()
        self.admin_db = self.url_for(None).database
        atexit.register(self.close)

    # -- connections
    def url_for(self, database):
        """The SQLAlchemy URL (postgresql+psycopg) of `database` on the test server, password included."""
        from sqlalchemy.engine import make_url
        url = make_url(self._raw).set(drivername="postgresql+psycopg")
        return url if database is None else url.set(database=database)

    def dsn(self, database):
        """A libpq URL for `database`, for the server's LESTO_DATABASE_URL and psycopg.connect()."""
        return self.url_for(database).set(drivername="postgresql").render_as_string(hide_password=False)

    @contextlib.contextmanager
    def connect(self, database=None, autocommit=True):
        """A psycopg connection (closed on exit). Default: the admin database from the test URL."""
        import psycopg
        with _no_libpq_env():
            conn = psycopg.connect(self.dsn(database or self.admin_db), autocommit=autocommit,
                                   connect_timeout=10)
        try:
            yield conn
        finally:
            conn.close()

    def scalar(self, database, sql, params=None):
        with self.connect(database) as conn:
            row = conn.execute(sql, params).fetchone()
        return row[0] if row else None

    # -- the template
    def template(self):
        """lesto_test_tpl, rebuilt and migrated to head on first use in this run."""
        with self._lock:
            if not self._template_ready:
                self._build_template()
                self._template_ready = True
        return TEMPLATE_DB

    def _build_template(self):
        import io
        from alembic import command
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from lesto.storage import schema
        from lesto.storage.migrations.config import make_config
        with self.connect() as admin:
            # leftovers of a killed run: earlier clones and the old template (rebuilt every run, A.4)
            for (name,) in admin.execute("SELECT datname FROM pg_database WHERE datname LIKE 'lesto\\_test\\_%'"):
                if CLONE_RE.match(name) or name == TEMPLATE_DB:
                    admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            admin.execute(f'CREATE DATABASE "{TEMPLATE_DB}"')
        with _no_libpq_env():
            command.upgrade(make_config(url=self.url_for(TEMPLATE_DB).render_as_string(hide_password=False),
                                        stdout=io.StringIO()), "head")
        revision = self.scalar(TEMPLATE_DB, "SELECT version_num FROM alembic_version")
        if revision != schema.HEAD_REVISION:
            raise RuntimeError(f"template {TEMPLATE_DB} is at {revision}, not head {schema.HEAD_REVISION}")

    def template_revision(self):
        return self.scalar(self.template(), "SELECT version_num FROM alembic_version")

    # -- per-test databases
    def clone(self):
        """A new database copied from the template (schema at head, seed rows included)."""
        return self._create(f'TEMPLATE "{self.template()}"')

    def empty(self):
        """A new database with no Lesto tables, for the from-empty migration path."""
        return self._create("TEMPLATE template0")

    def _create(self, clause):
        name = f"lesto_test_{secrets.token_hex(6)}"
        with self.connect() as admin:
            admin.execute(f'CREATE DATABASE "{name}" {clause}')
        self._databases.add(name)
        return name

    def drop(self, name):
        if not CLONE_RE.match(name or ""):
            raise RuntimeError(f"refused to drop {name!r}: not a per-test database")
        with self.connect() as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        self._databases.discard(name)

    def exists(self, name):
        return bool(self.scalar(None, "SELECT 1 FROM pg_database WHERE datname = %s", (name,)))

    def close(self):
        """At exit: drop what a test left behind, and the template, so nothing outlives the run."""
        with contextlib.suppress(Exception):
            for name in list(self._databases):
                self.drop(name)
            if self._template_ready:
                with self.connect() as admin:
                    admin.execute(f'DROP DATABASE IF EXISTS "{TEMPLATE_DB}" WITH (FORCE)')
                self._template_ready = False


@contextlib.contextmanager
def _no_libpq_env():
    """Hide PG* variables from libpq while the harness itself connects (they would fill gaps in the URL)."""
    saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("PG")}
    try:
        yield
    finally:
        os.environ.update(saved)


_POSTGRES = None


def postgres():
    """The run's Postgres helper; only with a postgresql:// LESTO_TEST_DATABASE_URL."""
    global _POSTGRES
    if DIALECT != "postgresql":
        raise RuntimeError(f"no Postgres in this run: set {TEST_URL_VAR}")
    if _POSTGRES is None:
        _POSTGRES = Postgres(os.environ[TEST_URL_VAR])
    return _POSTGRES


def assert_safe(path):
    """Refuse anything that resolves into production data or iCloud Drive (DB, data, mirror, exports, logs)."""
    p = Path(path).resolve()
    for forbidden in FORBIDDEN:
        if p == forbidden or forbidden in p.parents:
            raise RuntimeError(f"test refused to use production path {p}")
    return p


def free_port():
    with contextlib.closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port != PROD_PORT
    return port


def bound_socket(port, host="127.0.0.1", listen=True):
    """A socket a test holds `port` with, bound the way the server and the wizard's port_free() bind
    (SO_REUSEADDR). A plain bind is refused while an old connection on the port is in TIME_WAIT (and on macOS
    while any connection uses it as its local port), which those two call free, so a test that asked "is it
    free?" and then bound plainly failed at random with "Address already in use" (TKT-270). A listener on the
    port still refuses this bind, on Linux and macOS alike. The caller closes it."""
    assert port != PROD_PORT
    s = socket.socket()
    try:
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        if listen:
            s.listen(1)
    except BaseException:
        s.close()
        raise
    return s


def time_wait_port(port=None):
    """Leave 127.0.0.1:`port` (a fresh one unless given) with a closed connection in TIME_WAIT and nothing
    listening, and return the port: what a stopped server leaves behind for 30 s (macOS) to 60 s (Linux). The
    accepted side closes first, so the TIME_WAIT is on the listener's port; the listener sets SO_REUSEADDR, as the
    server does, which is what lets Linux bind the port again with SO_REUSEADDR."""
    with contextlib.closing(bound_socket(port or 0)) as listener:
        port = listener.getsockname()[1]
        with contextlib.closing(socket.create_connection(("127.0.0.1", port), timeout=10)) as client:
            listener.settimeout(10)
            accepted, _ = listener.accept()
            accepted.close()  # the active close: this end goes to TIME_WAIT once the client has closed too
            assert client.recv(1) == b""
    return port


class Server:
    """A server.py subprocess on a temp DB. Reusable: stop() then start() keeps the data.

    dialect: the run's (DIALECT) unless given; "sqlite" pins a test to SQLite on any run. On Postgres the
    server gets its own database cloned from the template (or `database`, another Server's, shared and
    not dropped here). Until SERVER_POSTGRES, constructing one on Postgres skips the test (PENDING_POSTGRES);
    pending_ok=True builds it anyway, for the guard that proves the server isn't on Postgres yet."""

    def __init__(self, workdir=None, mirror=False, port=None, extra_env=None, dialect=None, database=None,
                 pending_ok=False):
        self.dialect = dialect or DIALECT
        if self.dialect not in ("sqlite", "postgresql"):
            raise ValueError(f"unknown dialect {self.dialect!r}")
        if self.dialect == "postgresql" and not SERVER_POSTGRES and not pending_ok:
            raise unittest.SkipTest(PENDING_POSTGRES)
        self.database, self._owns_database = None, False
        if self.dialect == "postgresql":
            self.database = database or postgres().clone()
            self._owns_database = database is None
        self.dir = assert_safe(workdir or tempfile.mkdtemp(prefix="baton-test-"))
        self.db = self.dir / "lesto.db"
        self.backups = self.dir / "backups"
        self.mirror = assert_safe(self.dir / "mirror") if mirror else None
        self.port = port or free_port()
        self.extra_env = extra_env or {}
        self.proc = None
        self.log_path = self.dir / "server.log"

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def database_url(self):
        """The libpq URL the server is given on Postgres (None on SQLite)."""
        return postgres().dsn(self.database) if self.database else None

    def isolation_env(self):
        """Where the instance keeps its data: LESTO_DATA_DIR is always the temp dir (unless the test sets a
        *_DATA_DIR itself), and the database is the temp file or this test's own Postgres database."""
        e = {} if _sets(self.extra_env, "DATA_DIR") else {"LESTO_DATA_DIR": str(self.dir)}
        if self.dialect == "postgresql":
            e["LESTO_DATABASE_URL"] = self.database_url
        else:
            e["LESTO_DB"] = str(self.db)
        return e

    def env(self):
        e = clean_env(LESTO_HOST="127.0.0.1", LESTO_PORT=self.port, **self.isolation_env())
        e.update({k: str(v) for k, v in self.extra_env.items()})
        if self.mirror:
            e["LESTO_MIRROR_DIR"] = str(self.mirror)
        return e

    def spawn(self):
        """Start a process without waiting for it to become healthy."""
        log = open(self.log_path, "a")
        try:
            return subprocess.Popen([PYTHON, "-u", str(ROOT / "server.py")], cwd=self.dir, env=self.env(),
                                    stdout=log, stderr=subprocess.STDOUT)
        finally:
            log.close()

    def start(self, timeout=STARTUP_TIMEOUT):
        """Start and wait until /api/health says ok. "Not ready yet" is: no connection, 200 with ok false, and
        503. The 503 matters on PostgreSQL with self.token set (TKT-346): that server answers requests while its
        startup thread still connects and migrates, and until then a presented token can't be checked, so health
        answers 503 with Retry-After (a presented token is never waved through, ADR-0017 §6). On SQLite the
        database is ready before the first request is answered, so the window doesn't exist. Any other refusal
        (401: the token is wrong; 403; 500) can't get better by waiting and fails at once."""
        self.proc = self.spawn()
        self.last_health = None  # the last answer of the poll, for unhealthy_message
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited with {self.proc.returncode}:\n{self.log()}")
            try:
                status, out = self.last_health = self.request("GET", "/api/health")
            except OSError:
                pass
            else:
                if status >= 400 and status != 503:
                    raise AssertionError(f"GET /api/health -> {status}: {out}")
                if status < 400 and out["ok"]:
                    return self
            time.sleep(0.05)
        raise RuntimeError(self.unhealthy_message(time.monotonic() - t0))

    def unhealthy_message(self, waited):
        """Says how long we waited, whether the process is still running and what health last answered, so an
        empty log reads as "slow or hung before its first line" rather than as a mystery (TKT-180), and a server
        that kept answering 503 shows its reason (TKT-346)."""
        alive = self.proc is not None and self.proc.poll() is None
        state = f"pid {self.proc.pid} still running" if alive else "process gone"
        last = getattr(self, "last_health", None)
        health = "no answer from /api/health" if last is None else f"last /api/health -> {last[0]}: {last[1]}"
        log = self.log()
        return (f"server did not become healthy after {waited:.1f} s ({state}; {health}); "
                f"server log {'(empty)' if not log else 'follows'}:\n{log}")

    def stop(self, sig=signal.SIGTERM):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(sig)
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                # never leave it running, and say what it logged: the temp dir is all there is (TKT-267)
                self.proc.kill()
                self.proc.wait()
                self.proc = None
                raise RuntimeError(f"server did not stop within 15 s of signal {int(sig)} and was killed; "
                                   f"server log follows:\n{self.log()}") from None
        self.proc = None

    def kill(self):
        self.stop(signal.SIGKILL)

    def cleanup(self):
        self.stop()
        if self._owns_database:
            postgres().drop(self.database)
            self._owns_database = False
        shutil.rmtree(self.dir, ignore_errors=True)

    def log(self):
        return self.log_path.read_text() if self.log_path.exists() else ""

    def snapshots(self):
        return sorted(self.backups.glob("lesto-*.db")) if self.backups.exists() else []

    def sql(self, statement, params=()):
        """One statement on this server's own database, from outside the server (a test seeding rows the API
        can't make, or reading a column back). `?` placeholders on both dialects. Returns the rows, if any."""
        if self.dialect == "postgresql":
            with postgres().connect(self.database) as conn:
                cur = conn.execute(statement.replace("?", "%s"), tuple(params) or None)
                return [tuple(r) for r in cur.fetchall()] if cur.description else []
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            with conn:
                return conn.execute(statement, tuple(params)).fetchall()

    def lock_key(self, purpose):
        """Postgres only: the advisory lock key the server uses for `purpose` (write, lease, migrate)."""
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from lesto.storage.pg import lock_key
        return lock_key(self.database, "public", purpose)

    # --- HTTP
    def request(self, method, path, body=None):
        """Returns (status, parsed JSON or raw bytes)."""
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if getattr(self, "token", None):   # a test that needs one sets srv.token (accounts mode, TKT-243)
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as r:
                status, raw, ctype = r.status, r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            with e:
                status, raw, ctype = e.code, e.read(), e.headers.get("Content-Type", "")
        return status, (json.loads(raw) if ctype.startswith("application/json") else raw)

    def ok(self, method, path, body=None):
        status, out = self.request(method, path, body)
        if status >= 400:
            raise AssertionError(f"{method} {path} -> {status}: {out}")
        return out

    def get(self, path):
        return self.ok("GET", path)


class ServerTestCase(unittest.TestCase):
    """One fresh server per test."""
    mirror = False

    def setUp(self):
        self.srv = Server(mirror=self.mirror)
        self.addCleanup(self.srv.cleanup)
        self.srv.start()

    def project(self, key="TP", name="Test project"):
        return self.srv.ok("POST", "/api/projects", {"key": key, "name": name})

    def ticket(self, project="TP", **fields):
        fields.setdefault("title", "A ticket")
        return self.srv.ok("POST", f"/api/projects/{project}/tickets", fields)


def legacy_schema():
    """Today's pre-Alembic schema as one script, for building old databases. server.py's SCHEMA string went
    with TKT-118; this is the frozen copy revision 0001 runs (lesto/storage/baseline.py)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from lesto.storage import baseline
    return "".join(f"{s};\n" for s in baseline.SQLITE_STATEMENTS)


def load_server_module(workdir, **env):
    """Import server.py in-process against a temp DB (fresh module object each call)."""
    workdir = assert_safe(workdir)
    saved = dict(os.environ)
    os.environ.clear()
    db = {} if any(k.endswith("_DB") for k in env) else {"LESTO_DB": workdir / "lesto.db"}  # or the test's own *_DB
    data = {} if _sets(env, "DATA_DIR") else {"LESTO_DATA_DIR": workdir}  # never ./data (ADR-0010 A.4)
    os.environ.update(clean_env(LESTO_PORT=free_port(), **db, **data, **env))
    try:
        spec = importlib.util.spec_from_file_location(f"baton_server_{id(workdir)}_{time.time_ns()}",
                                                      ROOT / "server.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    mod.logs = []
    mod.log = mod.logs.append  # keep test output quiet; tests can inspect mod.logs
    # DATA_DIR is the effective data dir (TKT-120: LESTO_DATA_DIR, else the DB's folder), resolved at import
    for path in (mod.DB_PATH, mod.BACKUP_DIR, mod.DATA_DIR, mod.LOG_FILE, getattr(mod, "EXPORTS_DIR", None),
                 mod.MIRROR_DIR or None):
        if path:
            assert_safe(path)
    return mod
