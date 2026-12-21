"""Alembic environment (ADR-0010 §4), loaded by Alembic from make_config()'s script_location.

SQLite (TKT-137, completed by TKT-68):
- the server's PRAGMAs on every connection (WAL, synchronous=FULL, foreign_keys, busy_timeout), so a
  migration is fsync'd exactly like a normal write
- the pysqlite transactional-DDL recipe: the driver's implicit transactions are off and the begin hook emits
  BEGIN IMMEDIATE itself, so a failed revision rolls back completely (transaction_per_migration=True)
- batch rebuilds (render_as_batch=True): foreign_keys=OFF and legacy_alter_table=OFF are set on the raw
  connection in autocommit, right before each BEGIN (SQLite ignores foreign_keys inside a transaction);
  PRAGMA foreign_key_check runs before each revision commits, and any violation rolls that revision back;
  foreign_keys is ON again once the upgrade is over (and on every new connection anyway)
- after a successful run, PRAGMA wal_checkpoint(TRUNCATE): a rebuild leaves a WAL about the database's size

Postgres: one transaction per revision, under a session-level pg_advisory_lock on the migrate key of this
database and schema (pg.lock_keys(conn)["migrate"], the key the server's engine uses too), held across the whole
run and released in `finally`. That session runs with lock_timeout = 0, so it waits for another migration.

Every engine built here uses NullPool and hide_parameters=True. A compare_type hook accepts today's declared
SQLite types (TEXT, INTEGER, REAL) for the logical types in schema.py.
"""
from alembic import context
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from lesto.storage import pg, schema
from lesto.storage.migrations.config import SQLITE_PRAGMAS, compare_type, include_object_for


class ForeignKeyViolation(RuntimeError):
    """A revision left rows that break a foreign key; its transaction is rolled back."""


def sqlite_engine(url):
    engine = create_engine(url, poolclass=NullPool, hide_parameters=True)

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None  # pysqlite recipe: we issue BEGIN ourselves
        for pragma in SQLITE_PRAGMAS:
            dbapi_conn.execute(pragma)

    @event.listens_for(engine, "begin")
    def _on_begin(conn):
        # Still in autocommit here, so these take effect for the transaction that follows (A.1, batch mode).
        conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        conn.exec_driver_sql("PRAGMA legacy_alter_table = OFF")
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def check_foreign_keys(ctx, step, heads, run_args):
    """on_version_apply: runs inside each revision's transaction, after its changes, before COMMIT."""
    if ctx.dialect.name != "sqlite" or ctx.as_sql:
        return
    rows = ctx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
    if rows:
        shown = ", ".join(f"{r[0]} rowid {r[1]} -> {r[2]}" for r in rows[:5])
        raise ForeignKeyViolation(f"revision {step.up_revision_id} leaves {len(rows)} foreign key "
                                  f"violation(s): {shown}")


def _configure(dialect_name, **kw):
    context.configure(target_metadata=schema.metadata, render_as_batch=True, transaction_per_migration=True,
                      compare_type=compare_type, include_object=include_object_for(dialect_name),
                      on_version_apply=check_foreign_keys, **kw)


def _url():
    return context.config.attributes.get("url") or context.config.get_main_option("sqlalchemy.url")


def run_offline():
    _configure(make_url(_url()).get_backend_name(), url=_url(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def _run(conn):
    _configure(conn.dialect.name, connection=conn)
    with context.begin_transaction():
        context.run_migrations()


def _run_sqlite(conn):
    ok = False
    try:
        _run(conn)
        ok = True
    finally:
        if conn.in_transaction():  # a failed revision: make sure nothing is left open before the PRAGMA
            conn.rollback()
        # On the raw connection, in autocommit: through `conn` it would autobegin, and the begin hook would
        # turn foreign_keys off again inside a transaction, where this PRAGMA is ignored.
        raw = conn.connection.dbapi_connection
        raw.execute("PRAGMA foreign_keys = ON")
    if ok:
        # A table rebuild grows the WAL to about the database's size; give that space back now (0002, A.1).
        raw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()


def _run_postgres(conn):
    key = pg.lock_keys(conn)["migrate"]  # the same key the server's engine computes (TKT-121)
    # Session-level, and whatever the URL's options say: the migrate lock and the DDL wait for a concurrent
    # `lesto db upgrade` instead of failing after the servers' 10 s lock_timeout (ADR-0010 §11, TKT-121 rulings).
    conn.exec_driver_sql("SET lock_timeout = 0")
    conn.exec_driver_sql("SELECT pg_advisory_lock(%(k)s)", {"k": key})
    conn.commit()  # the session-level lock outlives this transaction; each revision gets its own
    try:
        _run(conn)
    finally:
        if conn.in_transaction():
            conn.rollback()
        conn.exec_driver_sql("SELECT pg_advisory_unlock(%(k)s)", {"k": key})
        conn.commit()


def run_online():
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    url = _url()
    sqlite = url.startswith("sqlite")
    engine = sqlite_engine(url) if sqlite else create_engine(url, poolclass=NullPool, hide_parameters=True)
    try:
        with engine.connect() as conn:
            if sqlite:
                _run_sqlite(conn)
            elif conn.dialect.name == "postgresql":
                _run_postgres(conn)
            else:
                _run(conn)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
