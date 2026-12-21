"""Search indexes on PostgreSQL: pg_trgm (TKT-138; ADR-0010 §3 "text search", §11 decision 6).

Revision ID: 0003_search_pg_trgm
Revises: 0002_portable

Postgres: the pg_trgm extension, then GIN trigram indexes (gin_trgm_ops) on tickets.title and
tickets.description. They serve the repositories' ILIKE '%q%' ESCAPE '\\' (repos/_base.contains), so substring
search has the same meaning as SQLite's and is indexed once q has three or more characters.

SQLite: nothing. Its search index (FTS5 with the trigram tokenizer, kept by triggers) is TKT-66's revision; the
version still moves, so both dialects share one revision history.

pg_trgm ships in PostgreSQL's contrib package and is a trusted extension (PostgreSQL 13+): a role with CREATE on
the database may enable it. preflight_postgres(conn) names what is missing, read-only, so the runner can refuse
with schema "blocked" before upgrading (TKT-121); upgrade() runs the same check and fails with that one line.
Operators whose Lesto role can't create it run `CREATE EXTENSION pg_trgm;` as the database owner (TKT-122).

Indexes a DBA pre-created (TKT-153): to avoid 0003's write block on a large table, the indexes may be built with
CREATE INDEX CONCURRENTLY before upgrading (docs/operations/postgres.md §8). Online, 0003 first takes the SHARE lock
on tickets that its own CREATE INDEX takes anyway; that waits for a concurrent build still in progress, so after it
an INVALID index can only be a failed build's leftover (and the upgrade, so Lesto's startup, waits for that build).
Both names are checked before anything is created, in the schema of tickets:
- none: CREATE INDEX, as before;
- an equivalent index (gin on tickets, one key column, gin_trgm_ops, not unique, no expression, predicate or
  storage options) that is valid: adopted;
- an equivalent index that is INVALID: refused with the fix. Not rebuilt here: DROP INDEX takes ACCESS EXCLUSIVE on
  tickets until the revision commits, so reads would wait for the whole GIN build (software-architect, TKT-153);
- anything else with that name: refused, naming what differs.
A refusal rolls the revision back, nothing dropped or built. The name identifies the index (schema.py and
compare_metadata key indexes by name): an equivalent index under another name is not adopted; 0003 builds its own
and logs a warning naming the duplicate. Offline (--sql) stays plain CREATE INDEX: IF NOT EXISTS couldn't refuse a different
index of the same name. SQLite is untouched.

The downgrade drops the indexes, not the extension: something else in the database may use it.
"""
import logging

from alembic import context, op
from sqlalchemy import text

revision = "0003_search_pg_trgm"
down_revision = "0002_portable"
branch_labels = None
depends_on = None

EXTENSION = "pg_trgm"
OPCLASS = "gin_trgm_ops"
INDEXES = (("ix_tickets_title_trgm", "title"), ("ix_tickets_description_trgm", "description"))
TABLE = "tickets"

log = logging.getLogger("alembic.runtime.migration")

# Every relation in the schema of tickets that is called :title or :description (what 0003 adopts or refuses), and
# every index on tickets (an equivalent one under another name gets a warning): the facts differences() compares.
_RELATIONS = text("""
SELECT c.relname, c.relkind, i.indrelid = t.oid AS on_table, am.amname, i.indisunique, i.indnatts,
       i.indexprs IS NULL AS plain, i.indpred IS NULL AS whole, c.reloptions,
       (i.indisvalid AND i.indisready AND i.indislive) AS valid,
       (SELECT a.attname FROM pg_attribute a WHERE a.attrelid = t.oid AND a.attnum = i.indkey[0]) AS col,
       (SELECT o.opcname FROM pg_opclass o WHERE o.oid = i.indclass[0]) AS opclass
FROM pg_class t
JOIN pg_class c ON c.relnamespace = t.relnamespace
    AND (c.relname IN (:title, :description) OR c.oid IN (SELECT indexrelid FROM pg_index WHERE indrelid = t.oid))
LEFT JOIN pg_index i ON i.indexrelid = c.oid
LEFT JOIN pg_am am ON am.oid = c.relam
WHERE t.oid = to_regclass(:table)
""")


def preflight_postgres(conn):
    """Problem lines for pg_trgm on this database; empty means the revision may run. Never writes."""
    def one(sql, **params):
        return conn.execute(text(sql), params).scalar()

    if one("SELECT count(*) FROM pg_extension WHERE extname = :e", e=EXTENSION):
        if not one("SELECT count(*) FROM pg_opclass WHERE opcname = :o AND pg_opclass_is_visible(oid)", o=OPCLASS):
            return [f"{EXTENSION} is installed in a schema outside Lesto's search_path: run ALTER EXTENSION "
                    f"{EXTENSION} SET SCHEMA <Lesto's schema>; as the database owner"]
        return []
    if not one("SELECT count(*) FROM pg_available_extensions WHERE name = :e", e=EXTENSION):
        return [f"PostgreSQL has no {EXTENSION} extension: install the server's contrib package, then run "
                f"CREATE EXTENSION {EXTENSION}; in this database"]
    if not one("SELECT has_database_privilege(current_database(), 'CREATE')"):
        return [f"{EXTENSION} is not enabled in this database and Lesto's role may not enable it: run "
                f"CREATE EXTENSION {EXTENSION}; as the database owner"]
    return []


def _create_index(name, column):
    op.create_index(name, TABLE, [column], postgresql_using="gin", postgresql_ops={column: OPCLASS})


def _create_indexes():
    for name, column in INDEXES:
        _create_index(name, column)


def differences(row, column):
    """What makes an existing relation differ from 0003's index on `column`; empty means equivalent."""
    if row.relkind not in ("i", "I"):
        return [f"it is not an index (relkind {row.relkind})"]
    found = []
    if not row.on_table:
        found.append(f"it is not on {TABLE}")
    if row.amname != "gin":
        found.append(f"it uses {row.amname}, not gin")
    if row.indisunique:
        found.append("it is unique")
    if row.indnatts != 1 or not row.plain or row.col != column:
        found.append(f"its key is not the single column {column}")
    elif row.opclass != OPCLASS:
        found.append(f"its operator class is {row.opclass}, not {OPCLASS}")
    if not row.whole:
        found.append("it is partial (WHERE)")
    if row.reloptions:
        found.append(f"it has storage options {', '.join(row.reloptions)}")
    return found


def ensure_indexes(bind):
    """Online Postgres: adopt each valid equivalent index and create the missing ones; an INVALID one or a different
    relation with the same name is refused before anything is created."""
    bind.exec_driver_sql(f"LOCK TABLE {TABLE} IN SHARE MODE")  # waits out a CREATE INDEX CONCURRENTLY in progress
    (title, _), (description, _) = INDEXES
    rows = bind.execute(_RELATIONS, {"title": title, "description": description, "table": TABLE}).all()
    by_name = {r.relname: r for r in rows}
    missing = []
    for name, column in INDEXES:
        row = by_name.get(name)
        if row is None:
            missing.append((name, column))
            continue
        problems = differences(row, column)
        if problems:
            raise RuntimeError(f"{revision}: {name} exists but is not CREATE INDEX {name} ON {TABLE} USING gin "
                               f"({column} {OPCLASS}) ({'; '.join(problems)}): drop or rename it, then upgrade")
        if not row.valid:
            raise RuntimeError(f"{revision}: {name} exists but is INVALID (a failed CREATE INDEX CONCURRENTLY): run "
                               f"DROP INDEX CONCURRENTLY {name}; then rebuild it with CREATE INDEX CONCURRENTLY, or "
                               f"just upgrade (0003 then builds it, blocking writes on {TABLE} while it does)")
        log.info("%s: adopting the existing index %s", revision, name)
    for name, column in missing:
        for other in rows:
            if other.relname != name and not differences(other, column):
                log.warning("%s: %s on %s(%s) is equivalent to %s; 0003 builds %s, so you may drop yours",
                            revision, other.relname, TABLE, column, name, name)
        _create_index(name, column)


def upgrade():
    if context.get_context().dialect.name != "postgresql":
        return
    if context.is_offline_mode():  # lesto db upgrade --sql
        op.execute(f"CREATE EXTENSION IF NOT EXISTS {EXTENSION}")
        _create_indexes()
        return
    bind = op.get_bind()
    problems = preflight_postgres(bind)
    if problems:
        raise RuntimeError(problems[0])
    bind.exec_driver_sql(f"CREATE EXTENSION IF NOT EXISTS {EXTENSION}")
    ensure_indexes(bind)


def downgrade():
    if context.get_context().dialect.name != "postgresql":
        return
    for name, _column in reversed(INDEXES):
        op.drop_index(name, table_name="tickets")
