"""Structural verifier for pre-Alembic SQLite databases (ADR-0010 §4 step 5, §11 decision 5).

Before a legacy database is stamped 0001_baseline, the runner (TKT-68) runs baseline.legacy_prepare() and
then verify_baseline(). The database must be *structurally identical* to what revision 0001 builds: the
same tables, columns (in order, with declared type, NOT NULL, default and primary key), foreign keys,
unique sets (with collation), CHECK clauses, and our named indexes. sqlite_master's SQL text is not
compared, because ALTER TABLE ADD COLUMN changes it without changing the structure.

The expected description isn't written by hand: it is describe() of an in-memory database built from
baseline.SQLITE_STATEMENTS, so it can't drift from what 0001 creates.

Outcome:
- problems (refuse, health shows schema "unknown"): a missing table; a missing, extra or different
  column; a different foreign key, unique set or CHECK; one of our index names with another definition
- warnings (stamp anyway, log them): extra indexes, tables, views or triggers. The 0002 pre-flight is what
  refuses foreign views and triggers (TKT-119).

Works on a stdlib sqlite3 connection (or the raw DB-API connection behind an SQLAlchemy one). Read-only.
"""
import contextlib
import functools
import re
import sqlite3
from dataclasses import dataclass, field

from . import baseline

IGNORED_TABLES = ("alembic_version",)


@dataclass
class Result:
    ok: bool
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def summary(self):
        """One line for the log and for health's schema_reason."""
        if self.ok:
            return "baseline verified" + (f" ({len(self.warnings)} warning(s))" if self.warnings else "")
        return "schema differs from 0001_baseline: " + "; ".join(self.problems)


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def _norm_sql(s):
    return " ".join(s.split()).lower() if s else s


def _check_clauses(create_sql):
    """CHECK(...) bodies in a CREATE TABLE statement, whitespace-normalised and lower case."""
    out, sql = [], create_sql or ""
    for m in re.finditer(r"\bcheck\s*\(", sql, re.I):
        depth, i = 1, m.end()
        while i < len(sql) and depth:
            depth += {"(": 1, ")": -1}.get(sql[i], 0)
            i += 1
        out.append(_norm_sql(sql[m.end():i - 1]))
    return sorted(out)


def _index_columns(conn, name):
    """Key columns of an index: (column name or expression marker, desc, collation)."""
    rows = conn.execute(f"PRAGMA index_xinfo({_quote(name)})").fetchall()
    return tuple((r[2] if r[2] is not None else "<expr>", r[3], (r[4] or "").upper()) for r in rows if r[5])


def describe(conn):
    """The structure of every table, index, view and trigger in the database, as plain comparable data."""
    objects = conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
    tables, extras = {}, {"view": [], "trigger": []}
    for kind, name, _tbl, sql in objects:
        if kind == "table" and name not in IGNORED_TABLES:
            tables[name] = sql
        elif kind in extras:
            extras[kind].append(name)
    out = {"tables": {}, "views": sorted(extras["view"]), "triggers": sorted(extras["trigger"])}
    for name, sql in tables.items():
        q = _quote(name)
        columns = [(r[1], (r[2] or "").upper(), bool(r[3]), r[4], r[5])
                   for r in conn.execute(f"PRAGMA table_xinfo({q})").fetchall() if not r[6]]
        fks = {}
        for r in conn.execute(f"PRAGMA foreign_key_list({q})").fetchall():
            fks.setdefault(r[0], {"table": r[2], "from": [], "to": [], "on_update": r[5], "on_delete": r[6]})
            fks[r[0]]["from"].append(r[3])
            fks[r[0]]["to"].append(r[4])
        foreign_keys = sorted((tuple(f["from"]), f["table"], tuple(t or "" for t in f["to"]),
                               f["on_update"].upper(), f["on_delete"].upper()) for f in fks.values())
        unique, indexes = [], {}
        for r in conn.execute(f"PRAGMA index_list({q})").fetchall():
            iname, is_unique, origin, partial = r[1], bool(r[2]), r[3], bool(r[4])
            cols = _index_columns(conn, iname)
            if origin in ("u", "pk"):
                unique.append(cols)
            else:
                idx_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                                       (iname,)).fetchone()
                where = None
                if partial and idx_sql and idx_sql[0]:
                    m = re.search(r"\bwhere\b(.*)$", idx_sql[0], re.I | re.S)
                    where = _norm_sql(m.group(1)) if m else None
                indexes[iname] = {"unique": is_unique, "columns": cols, "where": where}
        out["tables"][name] = {"columns": columns, "foreign_keys": foreign_keys, "unique": sorted(unique),
                               "checks": _check_clauses(sql), "indexes": indexes}
    return out


@functools.lru_cache(maxsize=1)
def expected():
    """describe() of what revision 0001 builds on SQLite (computed once, on an in-memory database)."""
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        for statement in baseline.SQLITE_STATEMENTS:
            conn.execute(statement)
        return describe(conn)


def _column_diff(table, want, got):
    problems = []
    want_names, got_names = [c[0] for c in want], [c[0] for c in got]
    for name in want_names:
        if name not in got_names:
            problems.append(f"{table}.{name} is missing")
    for name in got_names:
        if name not in want_names:
            problems.append(f"{table}.{name} is not in 0001")
    if not problems and want != got:
        for w, g in zip(want, got):
            if w != g:
                problems.append(f"{table}.{w[0]} differs (expected type={w[1]} notnull={w[2]} default={w[3]} "
                                f"pk={w[4]}, found type={g[1]} notnull={g[2]} default={g[3]} pk={g[4]})"
                                if w[0] == g[0] else f"{table} columns are in a different order")
                break
    return problems


def verify_baseline(conn):
    """Compare a prepared legacy database with revision 0001. Returns a Result; never writes."""
    want, got = expected(), describe(conn)
    result = Result(ok=True)
    for table, w in want["tables"].items():
        g = got["tables"].get(table)
        if g is None:
            result.problems.append(f"table {table} is missing")
            continue
        result.problems += _column_diff(table, w["columns"], g["columns"])
        for key, label in (("foreign_keys", "foreign keys"), ("unique", "unique constraints"),
                           ("checks", "CHECK constraints")):
            if w[key] != g[key]:
                result.problems.append(f"{table} {label} differ (expected {w[key]}, found {g[key]})")
        for iname, idef in w["indexes"].items():
            if iname not in g["indexes"]:
                result.problems.append(f"index {iname} on {table} is missing")
            elif g["indexes"][iname] != idef:
                result.problems.append(f"index {iname} on {table} has another definition "
                                       f"(expected {idef}, found {g['indexes'][iname]})")
        for iname in sorted(set(g["indexes"]) - set(w["indexes"])):
            result.warnings.append(f"extra index {iname} on {table} (kept for now; 0002 rebuilds {table})")
    for table in sorted(set(got["tables"]) - set(want["tables"])):
        result.warnings.append(f"extra table {table} (not part of the schema; left alone)")
    for kind in ("views", "triggers"):
        for name in got[kind]:
            result.warnings.append(f"extra {kind[:-1]} {name} (0002 will refuse to run until it is removed)")
    result.ok = not result.problems
    return result
