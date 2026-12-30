"""The Store: the handlers' only way to the database (ADR-0010 §3, ADR-0009 §12).

    with store.read(ctx) as tx:      one consistent read transaction (deferred BEGIN)
        tx.tickets.get(project_id, 12)
    with store.write(ctx) as tx:     the global write lock, then BEGIN IMMEDIATE; commit, or roll back
        tx.history.add(...)           on any exception. The caller answers only after the block exits.

`tx.<repo>` are the repositories (lesto/storage/repos/). They take and return plain Python values, so handlers
never see SQLAlchemy or driver objects. A connection is opened per transaction (NullPool on SQLite) and closed
when the block exits, on every path; one that raised a driver error is invalidated, never reused. On PostgreSQL
the connection comes from the engine's QueuePool and goes back to it; a lost database or an exhausted pool is
StoreUnavailable (503), never a 500 (TKT-121).

The request context travels with every request: who (principal: "local" until tokens, ADR-0006), on behalf of
which agent (the client's `actor`), the request id (the one id in the log and in a 500 body) and the scope.
"""
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field

from sqlalchemy.exc import DBAPIError

from . import engine as engines
from .repos import Repositories


class StoreBusy(RuntimeError):
    """The database stayed locked by someone else past busy_timeout (SQLITE_BUSY). The API answers 503."""


class StoreUnavailable(RuntimeError):
    """A server database (PostgreSQL) can't serve this transaction now: unreachable, the connection was lost, or
    no pooled connection came free within pool_timeout (ADR-0010 §3, §6). The API answers 503. The message is
    the error's type only: a driver's text can name the host."""


def new_request_id():
    return os.urandom(4).hex()


@dataclass(frozen=True)
class RequestContext:
    principal: str = "local"     # the authenticated principal; "local" in token-free mode (ADR-0009 §4)
    agent: str = None            # the acting agent as the client names it (`actor`); None when not given
    request_id: str = field(default_factory=new_request_id)
    scope: str = "admin"         # token-free mode: the local principal may do everything
    auth: object = None          # how the request was authenticated (lesto/api/v1.py Identity); None: not by a request

    @property
    def actor(self):
        """The actor shape of ADR-0009 §4: {"principal": ..., "agent": ...}."""
        return {"principal": self.principal, "agent": self.agent}


SYSTEM = RequestContext(principal="local", agent=None, request_id="startup")


class Tx:
    """One open transaction and its repositories."""

    def __init__(self, connection, ctx):
        self._connection = connection  # for the storage layer and its tests; handlers use the repositories
        self.ctx = ctx
        self.repos = Repositories(connection)

    def __getattr__(self, name):  # tx.tickets, tx.projects, ...
        repos = self.__dict__.get("repos")
        if repos is None:
            raise AttributeError(name)
        return getattr(repos, name)


class Store:
    def __init__(self, engine, write_lock=None):
        self.engine = engine
        self.write_lock = write_lock if write_lock is not None else threading.Lock()
        # A server database (TKT-121): its connection and pool errors become StoreUnavailable, and on_unavailable()
        # (the server's lease check) is called for each. SQLite keeps exactly its own mapping (StoreBusy).
        self.server_db = engine.dialect.name != "sqlite"
        self.on_unavailable = None
        self._open = threading.local()  # .stack: the transactions this thread has open, innermost last (current)

    @classmethod
    def sqlite(cls, path, write_lock=None):
        return cls(engines.sqlite_engine(path), write_lock)

    @classmethod
    def from_config(cls, config, write_lock=None):
        """The store for a resolved database config (dbconfig.resolve). Opens nothing; raises ConfigError for a
        backend Lesto doesn't build (MySQL) or a missing PostgreSQL driver."""
        return cls(engines.make_engine(config), write_lock)

    def ping(self):
        return engines.ping(self.engine)

    @classmethod
    def sqlite_readonly(cls, path):
        """A store over a snapshot file; only read() makes sense on it."""
        return cls(engines.sqlite_readonly_engine(path))

    @contextmanager
    def read(self, ctx=None):
        with self._transaction(write=False) as conn:
            with self._current(Tx(conn, ctx or SYSTEM)) as tx:
                yield tx

    @contextmanager
    def write(self, ctx, on_commit=None):
        """Writes are serialised twice: threads queue on the in-process lock (so none holds a connection while it
        waits), and BEGIN IMMEDIATE takes SQLite's write lock as the transaction's first statement.
        on_commit() runs after a successful COMMIT, still under the lock (the server marks the DB dirty there)."""
        with self.write_lock:
            with self._transaction(write=True) as conn:
                with self._current(Tx(conn, ctx)) as tx:
                    yield tx
            if on_commit is not None:
                on_commit()

    @contextmanager
    def _current(self, tx):
        stack = self._open.__dict__.setdefault("stack", [])
        stack.append(tx)
        try:
            yield tx
        finally:
            stack.pop()

    def current(self):
        """The transaction this thread has open through read() or write() (the innermost one), or None. For code
        that answers inside a request's transaction but is not handed it (TKT-320: who is shown): it reads in that
        transaction instead of taking a second connection."""
        stack = getattr(self._open, "stack", None)
        return stack[-1] if stack else None

    @contextmanager
    def locked(self):
        """Only the write lock, no transaction: snapshots, which must not interleave with a write."""
        with self.write_lock:
            yield

    def _unavailable(self, error):
        """StoreBusy (lock_timeout) or StoreUnavailable for a server database's "not now" error, else None."""
        if self.server_db and engines.is_pg_busy(error):  # lock_timeout on the write lock: busy, as on SQLite
            return StoreBusy(type(getattr(error, "orig", None) or error).__name__)
        if not (self.server_db and engines.is_unavailable(error)):
            return None
        if self.on_unavailable is not None:
            self.on_unavailable()
        return StoreUnavailable(type(getattr(error, "orig", None) or error).__name__)

    @contextmanager
    def _transaction(self, write):
        if self.server_db:
            with self._server_transaction(write) as conn:
                yield conn
            return
        try:
            conn = self.engine.connect()
        except DBAPIError as e:
            raise (StoreBusy(str(e.orig)) if engines.is_busy(e) else e) from e
        with conn:  # closes the connection (NullPool: the file handle too) on every path
            if write:
                conn.execution_options(**{engines.WRITE_OPTION: True})
            try:
                trans = conn.begin()  # the begin hook emits BEGIN IMMEDIATE / BEGIN here
                try:
                    yield conn
                except BaseException:
                    trans.rollback()
                    raise
                if write:
                    trans.commit()  # synchronous=FULL: durable once this returns
                else:
                    trans.rollback()  # a read never changes anything, even by mistake
            except DBAPIError as e:
                conn.invalidate()  # never reuse a connection that raised a driver error
                if engines.is_busy(e):
                    raise StoreBusy(str(e.orig)) from e
                raise

    @contextmanager
    def _server_transaction(self, write):
        """The same transaction on a pooled server database: the connection goes back to the pool on exit, or is
        invalidated (closed, never handed out again) after a driver error. The engine's begin hook runs the
        write lock or the read isolation first (engine.postgres_engine)."""
        try:
            conn = self.engine.connect()
        except Exception as e:  # noqa: BLE001 -- mapped below, or re-raised as it is
            mapped = self._unavailable(e)
            if mapped is None:
                raise
            raise mapped from e
        with conn:
            if write:
                conn.execution_options(**{engines.WRITE_OPTION: True})
            try:
                trans = conn.begin()
                try:
                    yield conn
                except BaseException:
                    if trans.is_active:
                        trans.rollback()
                    raise
                if write:
                    trans.commit()  # acknowledged only after COMMIT returns
                else:
                    trans.rollback()
            except DBAPIError as e:
                conn.invalidate()
                mapped = self._unavailable(e)
                if mapped is None:
                    raise
                raise mapped from e
