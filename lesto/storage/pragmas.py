"""The server's SQLite connection settings, in one stdlib-only place (TKT-145).

engine.py applies them to every SQLAlchemy connection, the migration engine (migrations/env.py) to its own, and
durability.py to its stdlib connections. This module imports nothing, so durability (integrity check, snapshots,
restore) never pulls in SQLAlchemy, even indirectly. With engine.py and durability.py, the lint allows PRAGMA here.
"""

BUSY_TIMEOUT_MS = 10000
SQLITE_PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA synchronous = FULL",  # every committed transaction is fsync'd (ADR-0002)
    "PRAGMA foreign_keys = ON",
    f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}",
)
