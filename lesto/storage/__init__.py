"""The data layer (ADR-0010 §3, §4): schema definitions, the Alembic migrations and the baseline verifier.

- schema.py      the moving schema: Core Tables on one MetaData, shared by Alembic and every query
- baseline.py    the frozen description of revision 0001 and the legacy pre-step (never edited)
- frozen_0002.py the frozen tables of revision 0002 (never edited; seeds the next revision's upgrade test)
- frozen_0003.py the same for revision 0003 (0002's tables plus the Postgres pg_trgm indexes)
- verify.py      the structural verifier for pre-Alembic SQLite databases
- migrations/    the Alembic environment (configured in code, no alembic.ini) and the revisions
- runner.py      the migration runner: startup steps 5-8 of ADR-0010 §4 and the engine of `lesto db` (TKT-68)
- store.py       the Store (store.read() / store.write(ctx)) and the request context: the handlers' only way in
- engine.py      the SQLAlchemy engines and their hooks: SQLite (PRAGMAs, BEGIN IMMEDIATE, NullPool) and
                 PostgreSQL (postgresql+psycopg, QueuePool, lock keys, the pg.py begin statements; TKT-121)
- pgserver.py    the server's side of PostgreSQL: version and pooler checks, the instance lease (TKT-121)
- repos/         the repositories: every query the server runs, as SQLAlchemy Core (TKT-118); their dialect
                 seams are in repos/_base.py (TKT-138)
- pg.py          PostgreSQL session statements: write/read transaction start, lock keys, durability warnings
                 (TKT-138; engine.postgres_engine wires them, TKT-121)
- durability.py  integrity check and snapshots on the stdlib sqlite3 module, outside the engine
- pragmas.py     the SQLite connection PRAGMAs, shared by engine.py, migrations/ and durability.py; stdlib only
- dbcopy.py      `lesto db copy`: an instance moved between backends, verified by per-table checksums (TKT-124)
- dbconfig.py    which database (LESTO_DATABASE_URL, LESTO_DB_*, LESTO_DB), its password, redaction (TKT-120);
                 stdlib only
- dbrules.py     the setup wizard's database rules: SQLite and PostgreSQL checks, the connection test with its fixed
                 messages, the role SQL, the config URL (TKT-193; docs/operations/wizard-database-rules.md)

The server imports runner at startup (TKT-68). Lives in lesto/storage/ (moved from storage/ with TKT-68, after
TKT-62's packaging), so it ships in the wheel as it is. Unlike the rest of the lesto package, it imports
SQLAlchemy: only the server loads it, never the CLI or `lesto mcp`.
"""
