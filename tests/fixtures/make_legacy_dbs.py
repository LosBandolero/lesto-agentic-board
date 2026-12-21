#!/usr/bin/env python3
"""Build the committed pre-Alembic fixture databases in tests/fixtures/legacy/ (TKT-137, ADR-0010 A.1).

Each one has a schema shape that real snapshots can have: auto-restore and bin/restore may pick any snapshot
from the last year, and every server version ran CREATE TABLE IF NOT EXISTS on start, so an old snapshot
lacks whole tables, not just columns. The SCHEMA texts below are copied verbatim from git history; the data
is synthetic (no real tickets), small, and includes label edge cases for TKT-119.

    pre_tkt12.db        first schema (ccc80eb): no links, releases or workflows; no release_name/workflow_id
    pre_tkt18.db        TKT-12 schema (64b50c7): links, but no releases and no release_name
    pre_workflow_id.db  created before TKT-18, then opened by TKT-18..34 code: release_name added by ALTER
                        TABLE (so sqlite_master's text differs from a fresh table); no workflows/workflow_id
    pre_tkt35.db        created fresh by TKT-18..34 code (6e50619): release_name inline; no workflows
    ticketing.db        the pre-rename file name (TKT-15), TKT-12-era shape
    extra_index.db      today's schema with the Default workflow, plus a user-added index (stamps, with a
                        warning)

Run from the repo root with the checkout's venv (extra_index.db uses lesto.storage.baseline, which imports
SQLAlchemy): .venv/bin/python tests/fixtures/make_legacy_dbs.py
"""
import contextlib
import json
import sqlite3
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "legacy"

# ccc80eb (2026-11-03): the first schema.
SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL DEFAULT '',
  next_number INTEGER NOT NULL DEFAULT 1,
  archived INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  number INTEGER NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'backlog',
  type TEXT NOT NULL DEFAULT 'task',
  priority TEXT NOT NULL DEFAULT 'medium',
  assignee TEXT NOT NULL DEFAULT '',
  labels TEXT NOT NULL DEFAULT '[]',
  parent_id INTEGER REFERENCES tickets(id) ON DELETE SET NULL,
  position REAL NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(project_id, number)
);
CREATE INDEX IF NOT EXISTS idx_tickets_project_status ON tickets(project_id, status, position);
CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  author TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
  id INTEGER PRIMARY KEY,
  ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  field TEXT NOT NULL,
  old_value TEXT,
  new_value TEXT,
  actor TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
"""

# 64b50c7 (TKT-12): adds links.
SCHEMA_TKT12 = SCHEMA_V1.replace("""CREATE TABLE IF NOT EXISTS history (""", """CREATE TABLE IF NOT EXISTS links (
  id INTEGER PRIMARY KEY,
  blocker_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  blocked_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  UNIQUE(blocker_id, blocked_id),
  CHECK(blocker_id != blocked_id)
);
CREATE INDEX IF NOT EXISTS idx_links_blocked ON links(blocked_id);
CREATE INDEX IF NOT EXISTS idx_links_blocker ON links(blocker_id);
CREATE TABLE IF NOT EXISTS history (""")

# 6e50619 (TKT-18): adds releases and tickets.release_name (inline for new DBs, ALTER for old ones).
SCHEMA_TKT18 = SCHEMA_TKT12.replace("""  updated_at TEXT NOT NULL,
  UNIQUE(project_id, number)""", """  updated_at TEXT NOT NULL,
  release_name TEXT NOT NULL DEFAULT '',
  UNIQUE(project_id, number)""").replace("""CREATE TABLE IF NOT EXISTS history (""", """CREATE TABLE IF NOT EXISTS releases (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(project_id, name)
);
CREATE TABLE IF NOT EXISTS history (""")
TKT18_ALTER = "ALTER TABLE tickets ADD COLUMN release_name TEXT NOT NULL DEFAULT ''"

T0 = "2026-11-03T09:00:00Z"
STATUSES = json.dumps([
    {"id": "todo", "label": "To Do", "color": "#6f6d68", "kind": "waiting"},
    {"id": "doing", "label": "Doing", "color": "#ffb224", "kind": "active"},
    {"id": "shipped", "label": "Shipped", "color": "#6fd08c", "kind": "finished"},
])


def _ts(minute):
    return f"2026-11-03T09:{minute:02d}:00Z"


def _columns(conn, table):
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def seed(conn):
    """Synthetic rows that fit whatever shape the database has."""
    has_release = "release_name" in _columns(conn, "tickets")
    conn.executemany(
        "INSERT INTO projects(id,key,name,description,path,next_number,archived,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        [(1, "DEMO", "Demo project", "Synthetic fixture data.", "/tmp/demo", 6, 0, T0, _ts(30)),
         (2, "OPS", "Operations", "", "", 3, 1, T0, _ts(31))])
    tickets = [  # id, project, number, title, status, labels (raw text), parent, release
        (1, 1, 1, "Set up the board", "done", '["Bug","ui"]', None, "v0.1"),
        (2, 1, 2, "Blocked by the board", "in_progress", '["bug","Bug","blocked:DEMO-1"]', None, ""),
        (3, 1, 3, "Child of DEMO-1", "backlog", "[]", 1, ""),
        (4, 1, 4, "Malformed labels", "backlog", "not json", None, ""),
        (5, 1, 5, "Labels with a comma", "in_review", '["release, notes","Ops"]', None, ""),
        (6, 2, 1, "Archived project ticket", "backlog", '{"a": 1}', None, ""),
        (7, 2, 2, "Unicode title: Ärger", "released", '["ÄRGER","ärger"]', None, ""),
    ]
    for tid, pid, num, title, status, labels, parent, release in tickets:
        cols = ["id", "project_id", "number", "title", "status", "labels", "parent_id", "position",
                "created_by", "created_at", "updated_at"]
        vals = [tid, pid, num, title, status, labels, parent, float(num), "fixture", _ts(tid), _ts(tid + 10)]
        if has_release:
            cols.append("release_name")
            vals.append(release if status in ("done", "released") else "")
        conn.execute(f"INSERT INTO tickets({','.join(cols)}) VALUES({','.join('?' * len(cols))})", vals)
    conn.executemany("INSERT INTO comments(id,ticket_id,author,body,created_at) VALUES(?,?,?,?,?)",
                     [(1, 1, "alice", "First comment.", _ts(20)), (2, 2, "agent-x", "Waiting on DEMO-1.", _ts(21))])
    history = [(t[0], "created", None, t[4], _ts(t[0])) for t in tickets]
    history += [(1, "status", "backlog", "done", _ts(25)), (3, "parent_id", None, "1", _ts(26))]
    conn.executemany("INSERT INTO history(ticket_id,field,old_value,new_value,actor,created_at) "
                     "VALUES(?,?,?,?,'fixture',?)", history)
    if "links" in _tables(conn):
        conn.execute("INSERT INTO links(id,blocker_id,blocked_id,created_at) VALUES(1,1,2,?)", (_ts(27),))
    if "releases" in _tables(conn):
        conn.execute("INSERT INTO releases(id,project_id,name,created_by,created_at) VALUES(1,1,'v0.1','fixture',?)",
                     (_ts(28),))


def build(name, steps):
    path = OUT / name
    path.unlink(missing_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA page_size = 1024")
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            for step in steps:
                step(conn)
        conn.execute("VACUUM")
    return path


def script(sql):
    def run(conn):
        for statement in sql.split(";"):
            if statement.strip():
                conn.execute(statement)
    return run


def today(conn):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from lesto.storage import baseline
    for statement in baseline.SQLITE_STATEMENTS:
        conn.execute(statement)
    baseline.seed_default_workflow(conn.execute)


def custom_workflow(conn):
    conn.execute("INSERT INTO workflows(name,description,statuses,visibility,builtin,created_at,updated_at) "
                 "VALUES('Kanban','Three columns.',?,'selected',0,?,?)", (STATUSES, T0, T0))
    conn.execute("INSERT INTO workflow_access(workflow_id,project_id) VALUES(2,2)")
    conn.execute("UPDATE projects SET workflow_id=2 WHERE id=2")


def main():
    OUT.mkdir(exist_ok=True)
    built = [
        build("pre_tkt12.db", [script(SCHEMA_V1), seed]),
        build("pre_tkt18.db", [script(SCHEMA_TKT12), seed]),
        build("pre_workflow_id.db", [script(SCHEMA_V1), seed, script(SCHEMA_TKT18), lambda c: c.execute(TKT18_ALTER)]),
        build("pre_tkt35.db", [script(SCHEMA_TKT18), seed]),
        build("ticketing.db", [script(SCHEMA_TKT12), seed]),
        build("extra_index.db", [today, seed, custom_workflow,
                                 lambda c: c.execute("CREATE INDEX user_tickets_assignee ON tickets(assignee)")]),
    ]
    for p in built:
        print(f"{p.relative_to(OUT.parent.parent.parent)}  {p.stat().st_size} bytes")


if __name__ == "__main__":
    main()
