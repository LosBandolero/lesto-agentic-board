"""Shared plumbing for the repositories, and their dialect seams (TKT-138, ADR-0010 §3 and §11).

The repositories never name a dialect. Every difference between SQLite and PostgreSQL that a query meets is one
of these, and each renders the SQLite form exactly as before:
- utc_text(): a timestamp's stored text form, YYYY-MM-DDTHH:MM:SSZ (Postgres keeps TIMESTAMP(0) WITH TIME ZONE)
- json_text(): a JSON column's text (Postgres JSONB: same values, object keys in JSONB's order)
- code_point_order(): ORDER BY in code point order (SQLite BINARY; Postgres COLLATE "C", never the locale)
- contains(): a case-insensitive substring match with LIKE escaping (SQLite LIKE, Postgres ILIKE)
- insert_ignore(): insert, skipping rows that would break a unique key
- upsert(): insert, or update the row with the same key (idempotency records, TKT-139)
"""
from sqlalchemy import Text, cast, insert
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import FunctionElement

from ..schema import UtcTimestamp

# Larger id lists are split, so an IN (...) never nears a driver's bound-parameter limit.
IN_CHUNK = 500

# The escape character of contains()'s patterns.
LIKE_ESCAPE = "\\"


class Repo:
    def __init__(self, connection, repos):
        self.conn = connection
        self.repos = repos  # the sibling repositories of the same transaction

    def rows(self, stmt):
        return [dict(r._mapping) for r in self.conn.execute(stmt)]

    def row(self, stmt):
        r = self.conn.execute(stmt).first()
        return dict(r._mapping) if r is not None else None

    def scalar(self, stmt):
        return self.conn.execute(stmt).scalar()


# ---------------------------------------------------------------- timestamps as stored text

class utc_text(FunctionElement):  # noqa: N801 -- reads like the SQL function it stands for
    """A timestamp expression as its stored text, YYYY-MM-DDTHH:MM:SSZ, which the legacy API has always
    returned. SQLite stores exactly that text, so it is the expression itself (and a malformed legacy value comes
    back as it is, rather than refused by UtcTimestamp). Postgres formats its TIMESTAMP(0) WITH TIME ZONE in UTC,
    whatever the session's TimeZone. Fixed width on both, so text order is time order."""
    type = Text()
    name = "utc_text"
    inherit_cache = True


@compiles(utc_text)
def _utc_text_default(element, compiler, **kw):
    return compiler.process(element.clauses, **kw)


@compiles(utc_text, "postgresql")
def _utc_text_postgresql(element, compiler, **kw):
    return (f"to_char(({compiler.process(element.clauses, **kw)}) AT TIME ZONE 'UTC', "
            "'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')")


def json_text(column):
    """A JSON column as text. SQLite stores the text; Postgres renders JSONB, which keeps every value and the
    order of arrays but normalises spacing and object key order (a documented difference, TKT-138)."""
    return cast(column, Text)


def stored(column):
    """A column read as it is stored: timestamps and JSON as their text (JSON is parsed by the caller, which
    caches it), everything else as itself."""
    if isinstance(column.type, UtcTimestamp):
        return utc_text(column).label(column.name)
    if column.name == "statuses":
        return json_text(column).label(column.name)
    return column


def read_columns(table, names):
    """The named columns of a table, in that order, as stored."""
    return [stored(table.c[n]) for n in names]


# ---------------------------------------------------------------- ordering

class code_point_order(FunctionElement):  # noqa: N801
    """ORDER BY a text column in code point order, the order SQLite's BINARY collation gives for UTF-8. On
    Postgres the default collation follows the database's locale (en_US puts 'alpha' before 'Zeta', BINARY doesn't),
    so it is COLLATE "C", byte order, which for UTF-8 is code point order too."""
    name = "code_point_order"
    inherit_cache = True

    def __init__(self, column):
        super().__init__(column)
        self.type = column.type


@compiles(code_point_order)
def _code_point_order_default(element, compiler, **kw):
    return compiler.process(element.clauses, **kw)


@compiles(code_point_order, "postgresql")
def _code_point_order_postgresql(element, compiler, **kw):
    return f'{compiler.process(element.clauses, **kw)} COLLATE "C"'


# ---------------------------------------------------------------- search

def like_pattern(q):
    """%q% with q's own %, _ and the escape character taken literally."""
    escaped = (str(q).replace(LIKE_ESCAPE, LIKE_ESCAPE * 2).replace("%", LIKE_ESCAPE + "%")
               .replace("_", LIKE_ESCAPE + "_"))
    return f"%{escaped}%"


def contains(conn, column, q):
    """column contains q, ignoring case (ADR-0010 §3, §11 decision 6). SQLite: LIKE, which folds ASCII only, as
    the legacy API always did. Postgres: ILIKE, which folds Unicode too (documented), and can use the pg_trgm GIN
    indexes of revision 0003. Both escape q, so % and _ match themselves."""
    pattern = like_pattern(q)
    if conn.dialect.name == "postgresql":
        return column.ilike(pattern, escape=LIKE_ESCAPE)
    return column.like(pattern, escape=LIKE_ESCAPE)


# ---------------------------------------------------------------- writes

def chunks(values):
    values = list(values)
    for i in range(0, len(values), IN_CHUNK):
        yield values[i:i + IN_CHUNK]


def insert_ignore(conn, table, rows):
    """Insert rows, skipping any that would violate a unique key."""
    if not rows:
        return
    name = conn.dialect.name
    if name == "sqlite":
        stmt = sqlite.insert(table).on_conflict_do_nothing()
    elif name == "postgresql":
        stmt = postgresql.insert(table).on_conflict_do_nothing()
    else:  # MySQL later (ADR-0010 §3)
        stmt = insert(table).prefix_with("IGNORE")
    conn.execute(stmt, rows)


def upsert(conn, table, row, keys):
    """Insert row, or overwrite the non-key columns of the row with the same `keys` (ON CONFLICT DO UPDATE)."""
    name = conn.dialect.name
    if name not in ("sqlite", "postgresql"):  # MySQL later: on_duplicate_key_update
        raise NotImplementedError(f"upsert on {name}")
    stmt = (sqlite if name == "sqlite" else postgresql).insert(table).values(**row)
    conn.execute(stmt.on_conflict_do_update(index_elements=[table.c[k] for k in keys],
                                            set_={c: stmt.excluded[c] for c in row if c not in keys}))
