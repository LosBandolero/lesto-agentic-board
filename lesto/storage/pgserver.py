"""The server's side of a PostgreSQL database (TKT-121; ADR-0010 §3, §4 step 3, §6): the startup checks and the
instance lease. Statements are Core expressions; the data layer's own statements live in pg.py (TKT-138).

server_checks(engine): run once connected, after the bind:
- the server version (server_version_num) must be 15 or newer (owner decision Q9)
- a transaction-mode pooler is refused: pg_backend_pid() in two transactions on one client connection must be
  the same backend. The lease, the migration lock and psycopg's prepared statements need a real session.
- pg.durability_warnings(): one line per weakened setting, for the log and health (never a refusal)
A refusal raises Refused with one line; a connection problem raises the driver's error (the caller retries).

Lease: one Lesto server per database (ADR-0010 Q5, extends TKT-113). A session-level
pg_try_advisory_lock(<lease key>) held by a dedicated connection, outside the pool, in autocommit (so it never
sits idle in a transaction). While that connection is alive its session holds the lock. check() runs on the
server's lease tick and after any pool error: a dead lease connection is closed and the lease re-acquired; if
another session holds the key by then, the state is "lost" (writes answer 503, reads go on) until a later
check gets it back.
"""
import contextlib
import threading
import time

from sqlalchemy import create_engine, func, literal, select
from sqlalchemy.pool import NullPool

from . import pg

MIN_SERVER_VERSION = 150000  # PostgreSQL 15 (server_version_num)
LEASE_APPLICATION_NAME = "lesto-lease"


class Refused(RuntimeError):
    """A database Lesto will not run on. One line, no host or password."""


def version_problem(server_version_num):
    """The refusal line for a server older than 15, else None."""
    num = int(server_version_num)
    if num >= MIN_SERVER_VERSION:
        return None
    major = num // 10000 if num >= 100000 else f"{num // 10000}.{num // 100 % 100}"
    return f"PostgreSQL {major} is too old; Lesto needs PostgreSQL 15 or newer"


def pooler_problem(pids):
    """The refusal line if one client connection reached different backends (a transaction-mode pooler)."""
    if len(set(pids)) <= 1:
        return None
    return ("the database URL goes through a transaction-mode connection pooler (each transaction reached another "
            "server session); Lesto needs a direct or session-mode URL (PgBouncer pool_mode=session, or the "
            "provider's direct or session endpoint)")


def server_checks(engine):
    """Version, pooler and durability checks on one pooled connection. Returns the durability warning lines.
    Raises Refused, or the driver's error when the database can't be reached."""
    with engine.connect() as conn:
        with conn.begin():
            num = conn.execute(select(func.current_setting("server_version_num"))).scalar()
        problem = version_problem(num)
        if problem:
            raise Refused(problem)
        pids = []
        for _ in range(2):
            with conn.begin():
                pids.append(conn.execute(select(func.pg_backend_pid())).scalar())
        problem = pooler_problem(pids)
        if problem:
            raise Refused(problem)
        with conn.begin():
            return pg.durability_warnings(conn)


class Lease:
    STATES = ("none", "held", "lost")

    def __init__(self, engine, key, log=print):
        connect_args = {**getattr(engine, "lesto_connect_args", {}), "application_name": LEASE_APPLICATION_NAME}
        self._engine = create_engine(engine.url, poolclass=NullPool, hide_parameters=True,
                                     isolation_level="AUTOCOMMIT", connect_args=connect_args)
        self.key = key
        self.log = log
        self.state = "none"
        self.since = None  # when the state last changed (epoch seconds)
        self._conn = None
        self._lock = threading.Lock()

    def _try(self):
        """One attempt on a new connection: True and keep it, or False and close it. Driver errors propagate."""
        conn = self._engine.connect()
        try:
            got = bool(conn.execute(select(func.pg_try_advisory_lock(self.key))).scalar())
        except BaseException:
            conn.close()
            raise
        if not got:
            conn.close()
            return False
        self._conn = conn
        return True

    def _set(self, state):
        if state != self.state:
            self.state, self.since = state, time.time()

    def acquire(self, wait=0.0, step=1.0):
        """At startup: take the lease, retrying for `wait` seconds while another session holds it (a server killed
        a moment ago may still have its session). True if taken. Driver errors propagate (unreachable)."""
        deadline = time.monotonic() + max(0.0, wait)
        with self._lock:
            while True:
                if self._try():
                    self._set("held")
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(step)

    def _alive(self):
        try:
            self._conn.execute(select(literal(1))).scalar()
            return True
        except Exception:  # noqa: BLE001 -- any failure means the session (and its lock) may be gone
            with contextlib.suppress(Exception):
                self._conn.invalidate()
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None
            return False

    def check(self):
        """The lease tick: alive, or re-acquired, or "lost". Returns the state. Never raises."""
        with self._lock:
            if self.state == "none":
                return self.state
            if self._conn is not None and self._alive():
                return self.state
            try:
                got = self._try()
            except Exception as e:  # noqa: BLE001 -- unreachable: lost until a later tick gets it back
                got, why = False, f"database unreachable ({type(e).__name__})"
            else:
                why = "another session holds the lease key"
            before = self.state
            self._set("held" if got else "lost")
            if got and before == "lost":
                self.log("database lease re-acquired; writes resume")
            elif got:
                self.log("database lease connection was lost; re-acquired it")
            elif before != "lost":
                self.log(f"WARNING: database lease lost ({why}); writes answer 503 until it is back")
            return self.state

    def release(self):
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    self._conn.execute(select(func.pg_advisory_unlock(self.key))).scalar()
                with contextlib.suppress(Exception):
                    self._conn.close()
                self._conn = None
            self._set("none")
            self._engine.dispose()
