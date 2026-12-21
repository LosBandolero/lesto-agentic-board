"""SQLAlchemy engines and their durability hooks (ADR-0010 §3, A.2). The only place, with durability.py, where
SQLite PRAGMAs and transaction-start statements are written.

SQLite engine (the live database):
- NullPool: one connection per request, opened and closed exactly as before the storage layer (TKT-4), so the
  fd-leak test still means what it says
- `connect` hook: driver-managed transactions off (`isolation_level = None`, the pysqlite recipe), then WAL,
  synchronous=FULL (every commit fsync'd, ADR-0002), foreign_keys=ON and busy_timeout
- `begin` hook: `BEGIN IMMEDIATE` on a connection marked for writing (store.write), a deferred `BEGIN`
  otherwise (store.read), so a read sees one snapshot and a write holds SQLite's write lock from its first
  statement
- hide_parameters=True: bound values (comment bodies, later token hashes) never reach logs or messages

Read-only engine (a snapshot file, for the mirror's JSON export): the same NullPool and BEGIN hooks over a
stdlib `mode=ro` connection from durability.open_readonly; no PRAGMA that would write to the file.

PostgreSQL engine (TKT-121; ADR-0010 §3, §7, §11), `postgresql+psycopg` whatever the configured URL said:
- QueuePool: pool_size = LESTO_DB_POOL_SIZE with no overflow (a real bound), pool_timeout = LESTO_DB_POOL_TIMEOUT
  (then StoreUnavailable, 503), pool_pre_ping (a dead pooled connection is replaced, never handed out; the ping
  runs in autocommit, outside any transaction) and pool_recycle = LESTO_DB_POOL_RECYCLE
- `connect` hook: on the engine's first connection, the advisory lock keys of this database and schema
  (write, lease, migrate; pg.lock_key), computed once per engine (lock_keys(engine))
- `begin` hook: pg.begin_write (READ COMMITTED, then pg_advisory_xact_lock(write key)) for store.write(),
  pg.begin_read (REPEATABLE READ, READ ONLY) otherwise, before any other statement of the transaction
- psycopg's automatic prepared statements stay on: they need a real session, and a transaction-mode pooler is
  refused at startup (pgserver.server_checks), so every connection is one
- application_name "lesto", a 10 s connect_timeout and TCP keepalives, unless the URL's options set them
- hide_parameters=True, as everywhere

make_engine(config) is the factory for a configured database (dbconfig.DatabaseConfig, TKT-120). It opens
nothing: the first connection is made after the bind. A missing or unusable driver is a ConfigError.
"""
import os
import time

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

# The server's connection settings live in the stdlib-only pragmas.py (TKT-145), so durability.py can use them
# without SQLAlchemy; the migration engine (migrations/env.py) applies the same ones.
from .pragmas import BUSY_TIMEOUT_MS, SQLITE_PRAGMAS  # noqa: F401 -- re-exported

# Execution option that marks a connection as store.write()'s: its transaction starts with BEGIN IMMEDIATE.
WRITE_OPTION = "lesto_write"

# Test seam: a shorter busy_timeout, so the BEGIN IMMEDIATE proof (A.2) doesn't wait 10 s. Honoured only with
# LESTO_TEST_SEAMS=1, like the runner's other seam; never set in production.
BUSY_TIMEOUT_SEAM = "LESTO_TEST_BUSY_TIMEOUT_MS"


def _pragmas():
    seam = os.environ.get(BUSY_TIMEOUT_SEAM, "").strip()
    if seam.isdigit() and os.environ.get("LESTO_TEST_SEAMS") == "1":
        return SQLITE_PRAGMAS[:-1] + (f"PRAGMA busy_timeout = {int(seam)}",)
    return SQLITE_PRAGMAS


def _on_begin(conn):
    conn.exec_driver_sql("BEGIN IMMEDIATE" if conn.get_execution_options().get(WRITE_OPTION) else "BEGIN")


def sqlite_engine(path):
    """The live database's engine."""
    pragmas = _pragmas()
    engine = create_engine(URL.create("sqlite", database=str(path)), poolclass=NullPool, hide_parameters=True)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None  # first: we issue BEGIN ourselves, and journal_mode needs autocommit
        for pragma in pragmas:
            dbapi_conn.execute(pragma)

    event.listen(engine, "begin", _on_begin)
    return engine


# Connection options Lesto sets on a PostgreSQL connection unless the configured URL's options name them.
PG_CONNECT_DEFAULTS = {"application_name": "lesto", "connect_timeout": 10, "keepalives": 1, "keepalives_idle": 30,
                       "keepalives_interval": 10, "keepalives_count": 3}


def postgres_url(config):
    """The SQLAlchemy URL of a PostgreSQL config: always the psycopg 3 driver (a plain postgresql:// would mean
    psycopg2 to SQLAlchemy), password included. Hand it to SQLAlchemy only, never to a message."""
    return URL.create("postgresql+psycopg", username=config.user, password=config.password, host=config.host,
                      port=config.port, database=config.name, query=config.options)


def postgres_connect_args(options=()):
    """PG_CONNECT_DEFAULTS minus what the URL's options already set."""
    given = {k.lower() for k in dict(options)}
    return {k: v for k, v in PG_CONNECT_DEFAULTS.items() if k not in given}


def busy_timeout_ms():
    """BUSY_TIMEOUT_MS, or the test seam's value (LESTO_TEST_SEAMS=1 only)."""
    seam = os.environ.get(BUSY_TIMEOUT_SEAM, "").strip()
    if seam.isdigit() and os.environ.get("LESTO_TEST_SEAMS") == "1":
        return int(seam)
    return BUSY_TIMEOUT_MS


def postgres_engine(url, *, pool_size=10, pool_timeout=5.0, pool_recycle=1800, connect_args=None,
                    lock_timeout_ms=None):
    """The server's PostgreSQL engine (see the module docstring). Opens nothing. lock_timeout_ms: the session's
    lock_timeout (None: the server's own), so a write queued behind an outside holder of the write lock gets
    StoreBusy (503) after the same 10 s as SQLite's busy_timeout."""
    from sqlalchemy.pool import QueuePool

    from . import pg

    engine = create_engine(url, poolclass=QueuePool, pool_size=pool_size, max_overflow=0, pool_timeout=pool_timeout,
                           pool_pre_ping=True, pool_recycle=pool_recycle, hide_parameters=True,
                           connect_args=dict(connect_args or {}))
    state = {"keys": None}
    lock_timeout = lock_timeout_ms

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        try:
            if lock_timeout is not None:  # session-level: a write queued on the write lock gives up like busy_timeout
                cursor.execute("SELECT set_config('lock_timeout', %s, false)", (f"{int(lock_timeout)}ms",))
            if state["keys"] is None:
                cursor.execute("SELECT current_database(), current_schema()")
                database, schema = cursor.fetchone()
                state["keys"] = {purpose: pg.lock_key(database, schema, purpose) for purpose in pg.LOCK_PURPOSES}
        finally:
            cursor.close()
        dbapi_conn.commit()  # keep the setting, and leave the new connection idle, outside any transaction

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        if conn.get_execution_options().get(WRITE_OPTION):
            pg.begin_write(conn, state["keys"]["write"])
        else:
            pg.begin_read(conn)

    engine.lesto_lock_state = state
    engine.lesto_connect_args = dict(connect_args or {})
    return engine


def lock_keys(engine):
    """{"write", "lease", "migrate"} of a PostgreSQL engine, connecting once if no connection was made yet."""
    state = engine.lesto_lock_state
    if state["keys"] is None:
        with engine.connect():
            pass
    return dict(state["keys"])


def make_engine(config):
    """The engine for a resolved database config. Raises dbconfig.ConfigError for a backend Lesto doesn't build,
    or a PostgreSQL driver that is missing or unusable (before the bind, ADR-0010 §7)."""
    from .dbconfig import NOT_YET, PG_DRIVER_HINT, ConfigError, check_driver

    if config.is_sqlite:
        return sqlite_engine(config.path)
    if config.type == "postgresql":
        check_driver(config)
        own_lock_timeout = "lock_timeout" in config.options.get("options", "")  # the operator's -c lock_timeout=
        try:
            return postgres_engine(postgres_url(config), pool_size=config.pool_size, pool_timeout=config.pool_timeout,
                                   pool_recycle=config.pool_recycle,
                                   connect_args=postgres_connect_args(config.query),
                                   lock_timeout_ms=None if own_lock_timeout else busy_timeout_ms())
        except (ImportError, AttributeError) as e:  # a psycopg that SQLAlchemy can't load
            raise ConfigError(f"{PG_DRIVER_HINT}; the installed psycopg could not be loaded "
                              f"({type(e).__name__})") from None
    raise ConfigError(NOT_YET.get(config.type, f"database type {config.type} is not supported"))


def ping(engine):
    """{"reachable", "latency_ms"} for health: one round trip on a fresh connection, closed again. Never raises,
    and never says why it failed (the reason could name the host). On a pooled engine, no free connection within
    pool_timeout reports {"reachable": False, "pool_exhausted": True}."""
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    started = time.monotonic()
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1").scalar()
    except PoolTimeout:
        return {"reachable": False, "pool_exhausted": True}
    except Exception:  # noqa: BLE001 -- health reports, it doesn't fail
        return {"reachable": False}
    return {"reachable": True, "latency_ms": round((time.monotonic() - started) * 1000, 1)}


def pool_status(engine):
    """{"pool_size", "pool_checked_out"} of a pooled engine, for health."""
    return {"pool_size": engine.pool.size(), "pool_checked_out": engine.pool.checkedout()}


def is_pg_busy(error):
    """True if a PostgreSQL error is lock_timeout running out (lock_not_available, 55P03): busy, as SQLITE_BUSY."""
    orig = getattr(error, "orig", error)
    return getattr(orig, "sqlstate", None) == "55P03"


def is_unavailable(error):
    """True if an error from a server database means "not now" rather than a bug: no pooled connection came free
    in time, the connection was lost or refused, or the server cancelled or aborted the statement (the
    OperationalError family: admin shutdown, lock or statement timeout, serialization failure). Answered 503."""
    from sqlalchemy import exc

    if isinstance(error, exc.TimeoutError):
        return True
    if isinstance(error, exc.DBAPIError):
        return bool(error.connection_invalidated) or isinstance(error, (exc.OperationalError, exc.InterfaceError))
    return False


def sqlite_readonly_engine(path):
    """A read-only engine on a SQLite file (a snapshot), built on the durability module's stdlib open."""
    from . import durability

    engine = create_engine("sqlite://", creator=lambda: durability.open_readonly(path), poolclass=NullPool,
                           hide_parameters=True)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None

    event.listen(engine, "begin", _on_begin)
    return engine


def sqlite_pragmas(connection):
    """The durability PRAGMAs as a live connection sees them (for health checks and the A.2 tests)."""
    def one(name):
        return connection.exec_driver_sql(f"PRAGMA {name}").scalar()  # names are the fixed set below
    return {name: one(name) for name in ("journal_mode", "synchronous", "foreign_keys", "busy_timeout")}


def is_busy(error):
    """True if a driver error is SQLite's 'database is locked' after busy_timeout (SQLITE_BUSY)."""
    orig = getattr(error, "orig", error)
    name = getattr(orig, "sqlite_errorname", "") or ""
    return name.startswith("SQLITE_BUSY") or "database is locked" in str(orig)
