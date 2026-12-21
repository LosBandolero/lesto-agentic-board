"""PostgreSQL session statements of the data layer (TKT-138; ADR-0010 §3, §6, §11). Designed here, wired by the
engine (TKT-121): this module opens nothing and holds no state.

Transactions (ADR-0010 §3):
- begin_write(conn, write_key): READ COMMITTED, then pg_advisory_xact_lock(write key) as the first statement
  that takes a snapshot. Under REPEATABLE READ the snapshot would date from before the wait, so a writer that
  queued behind another would read stale rows (next_number, cycle checks); READ COMMITTED takes a fresh one per
  statement, after the lock is granted. The lock is released by COMMIT or ROLLBACK, so commit order is lock order.
- begin_read(conn): REPEATABLE READ, READ ONLY: one snapshot for a multi-query read, and no write by mistake.
Both must run first in the transaction (SET TRANSACTION is refused after a query), so the engine's `begin` hook
calls them.

lock_keys(conn): the write, lease and migrate advisory lock keys of this database and schema, computed once
per engine at the first connect. lock_key() is the signed BLAKE2b-64 of lesto:<database>:<schema>:<purpose>,
computed in Python so it doesn't depend on the server's version (migrations.config re-exports it).

durability_warnings(conn): one line per setting that weakens acknowledged writes (ADR-0010 §6), for the log
and health. Empty when fsync, synchronous_commit and full_page_writes are as PostgreSQL ships them.
"""
import hashlib

from sqlalchemy import func, select

# The settings ADR-0010 §6 checks, with the values that keep a committed write durable.
DURABLE_SETTINGS = {
    "fsync": ("on",),
    # local: durable on this server (only a synchronous replica may lag); off is the one that loses commits
    "synchronous_commit": ("on", "local", "remote_write", "remote_apply"),
    "full_page_writes": ("on",),
}
LOCK_PURPOSES = ("write", "lease", "migrate")


def begin_write(conn, write_key):
    """The first statements of a write transaction."""
    conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    conn.execute(select(func.pg_advisory_xact_lock(write_key))).all()


def begin_read(conn):
    """The first statement of a read transaction."""
    conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")


def session_identity(conn):
    """(current_database(), current_schema()) of a connection."""
    database, schema = conn.execute(select(func.current_database(), func.current_schema())).one()
    return database, schema


def lock_key(database, schema_name, purpose):
    """A 64-bit advisory lock key per database and schema (ADR-0010 §3)."""
    digest = hashlib.blake2b(f"lesto:{database}:{schema_name}:{purpose}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def lock_keys(conn):
    """{"write", "lease", "migrate"}: the advisory lock keys of this connection's database and schema."""
    database, schema = session_identity(conn)
    return {purpose: lock_key(database, schema, purpose) for purpose in LOCK_PURPOSES}


def durability_warnings(conn):
    """A line per setting that weakens durability; [] when every acknowledged write is durable on this server."""
    names = list(DURABLE_SETTINGS)
    values = conn.execute(select(*(func.current_setting(n) for n in names))).one()
    out = []
    for name, value in zip(names, values):
        if str(value).lower() not in DURABLE_SETTINGS[name]:
            out.append(f"PostgreSQL {name}={value}: acknowledged writes can be lost in a crash")
    return out
