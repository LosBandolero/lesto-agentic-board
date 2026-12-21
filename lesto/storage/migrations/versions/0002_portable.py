"""Portable schema (TKT-119; ADR-0010 §3, §4, §11 and Appendix A.1; TKT-142 part 2).

Revision ID: 0002_portable
Revises: 0001_baseline

What changes (both dialects):
- projects: workflow_id NOT NULL with fk_projects_workflow_id_workflows ON DELETE RESTRICT (a dangling or NULL
  workflow_id is first remapped to the built-in Default); ck_projects_key_upper
- workflows: name_key (Python str.lower()) with uq_workflows_name_key instead of the NOCASE uq on name;
  ck_workflows_visibility; ux_workflows_builtin (one built-in workflow); the Default's description becomes
  "The standard ticket life." (TKT-142) while it still has the old text
- tickets: labels move to the new ticket_labels table (ordinal keeps the order, per-ticket duplicates collapse to
  the first spelling); status_since, filled from history; ix_tickets_parent_id (partial)
- history: parent_id values are ticket keys from now on; the digit strings stored so far are rewritten to the
  key of the ticket holding that id
- new indexes: workflow_access(project_id), comments(ticket_id, id), comments(created_at), history(ticket_id, id),
  history(created_at); dropped: idx_links_blocker (the unique constraint leads on blocker_id)
- every constraint is named by the naming convention, so compare_metadata is clean at head

SQLite: every table is rebuilt (batch mode, recreate="always", copy_from = the frozen 0001 table, so nothing
depends on reflection), parents before children, inside env.py's single BEGIN IMMEDIATE with foreign_keys=OFF,
then PRAGMA foreign_key_check before COMMIT. Postgres: the same operations as plain ALTERs; at 0001 a Postgres
database holds only the Default workflow (A.1), so the backfills have nothing else to do there.

No timestamp rewrite (whole seconds stay, §11 decision 1) and no FTS (a later revision), so no triggers.

preflight(conn) is called by the runner (TKT-68) on a read-only sqlite3 connection before the pre-migrate
snapshot. Any line it returns blocks the upgrade (health: schema "blocked"); nothing is ever auto-fixed.
"""
import json
import re
from datetime import datetime, timezone

from alembic import context, op
from sqlalchemy import (Column, ForeignKeyConstraint, Integer, PrimaryKeyConstraint, SmallInteger, Text,
                        text)
from sqlalchemy.dialects import postgresql

from lesto.storage import baseline, frozen_0002

revision = "0002_portable"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None

OLD_DESCRIPTION = "Baton's standard ticket life."
NEW_DESCRIPTION = "The standard ticket life."
MIGRATION_ACTOR = "migration"
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
# Every timestamp column at 0001; UtcTimestamp refuses any other shape on read (TKT-137 follow-up 1).
TIMESTAMP_COLUMNS = {
    "projects": ("created_at", "updated_at"), "workflows": ("created_at", "updated_at"),
    "tickets": ("created_at", "updated_at"), "comments": ("created_at",), "links": ("created_at",),
    "releases": ("created_at",), "history": ("created_at",),
}
TIMESTAMP_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z"
SHOWN = 5  # rows named per pre-flight problem


# ---------------------------------------------------------------- pure helpers (also used by the tests)

def normalise_labels(raw):
    """(labels, irregular) from a tickets.labels value as stored at 0001.

    Mirrors the app's labels_json: elements are stripped, empty ones dropped, per-ticket duplicates (by
    str.lower()) collapse to the first spelling. Numbers and booleans keep their text; null, objects and
    arrays are dropped. Malformed JSON or a non-array gives []. irregular is True whenever the result differs
    from the parsed value, so the raw text is kept in a history row."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return [], True
    if not isinstance(value, list):
        return [], True
    out, seen = [], set()
    for element in value:
        if isinstance(element, (str, int, float)):  # bool is an int
            label = str(element).strip()
        else:
            continue
        if not label or label.lower() in seen:
            continue
        seen.add(label.lower())
        out.append(label)
    return out, out != value


def _log(message):
    fn = context.config.attributes.get("log") if context.config is not None else None
    if fn:
        fn(f"0002_portable: {message}")


def _sample(rows, fmt):
    shown = ", ".join(fmt(r) for r in rows[:SHOWN])
    return shown + (f" and {len(rows) - SHOWN} more" if len(rows) > SHOWN else "")


# ---------------------------------------------------------------- pre-flight (read-only, SQLite)

def preflight(conn):
    """Problem lines for a database at 0001; empty means 0002 may run. Never writes."""
    problems = []
    q = lambda sql, params=(): conn.execute(sql, params).fetchall()  # noqa: E731

    objects = q("SELECT type, name FROM sqlite_master WHERE type IN ('view', 'trigger') ORDER BY type, name")
    if objects:
        problems.append("views or triggers that Lesto doesn't own (drop them first): "
                        + _sample(objects, lambda r: f"{r[0]} {r[1]}"))

    folded = {}
    for wid, name in q("SELECT id, name FROM workflows ORDER BY id"):
        folded.setdefault(str(name).lower(), []).append((wid, name))
    clashes = [rows for rows in folded.values() if len(rows) > 1]
    if clashes:
        problems.append("workflow names that differ only in case (rename one of each): " + _sample(
            clashes, lambda rows: " / ".join(f"id {i} {n!r}" for i, n in rows)))

    keys = q("SELECT id, key FROM projects ORDER BY id")
    lower = [r for r in keys if r[1] != str(r[1]).upper()]
    if lower:
        problems.append("project keys that aren't upper case: " + _sample(lower, lambda r: f"id {r[0]} {r[1]!r}"))
    folded = {}
    for pid, key in keys:
        folded.setdefault(str(key).upper(), []).append((pid, key))
    clashes = [rows for rows in folded.values() if len(rows) > 1]
    if clashes:
        problems.append("project keys that differ only in case: " + _sample(
            clashes, lambda rows: " / ".join(f"id {i} {k!r}" for i, k in rows)))

    for table, columns in TIMESTAMP_COLUMNS.items():
        for col in columns:
            bad = q(f"SELECT rowid, {col} FROM {table} WHERE typeof({col}) != 'text' "  # noqa: S608 -- constants
                    f"OR {col} NOT GLOB '{TIMESTAMP_GLOB}' ORDER BY rowid")
            if bad:
                problems.append(f"{table}.{col} values that aren't YYYY-MM-DDTHH:MM:SSZ: "
                                + _sample(bad, lambda r: f"id {r[0]} {r[1]!r}"))

    bad = q("SELECT id, visibility FROM workflows WHERE visibility NOT IN ('all', 'selected') ORDER BY id")
    if bad:
        problems.append("workflows.visibility outside all/selected: " + _sample(bad, lambda r: f"id {r[0]} {r[1]!r}"))
    builtin = q("SELECT id FROM workflows WHERE builtin = 1 ORDER BY id")
    if len(builtin) != 1:
        problems.append(f"expected exactly one built-in workflow, found {len(builtin)}"
                        + (": " + _sample(builtin, lambda r: f"id {r[0]}") if builtin else ""))
    bad = []
    for wid, statuses in q("SELECT id, statuses FROM workflows ORDER BY id"):
        try:
            if not isinstance(json.loads(statuses), list):
                bad.append((wid,))
        except (TypeError, ValueError):
            bad.append((wid,))
    if bad:
        problems.append("workflows.statuses that isn't a JSON array: " + _sample(bad, lambda r: f"id {r[0]}"))

    violations = q("PRAGMA foreign_key_check")
    if violations:
        problems.append("rows that break a foreign key: "
                        + _sample(violations, lambda r: f"{r[0]} rowid {r[1]} -> {r[2]}"))
    return problems


# ---------------------------------------------------------------- the revision

def _source(name, *extra_columns):
    """The frozen 0001 table (plus columns this revision added with a plain ALTER first), for copy_from."""
    table = baseline.frozen_metadata().tables[name]
    for column in extra_columns:
        table.append_column(column)
    return table


def _batch(name, source=None, **kw):
    sqlite = context.get_context().dialect.name == "sqlite"
    return op.batch_alter_table(name, recreate="always" if sqlite else "auto",
                                copy_from=source if source is not None else _source(name),
                                naming_convention=NAMING_CONVENTION, **kw)


def _timestamp():
    return Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=0), "postgresql")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _drop_extra_indexes(bind, table, keep):
    """A rebuild drops user-added indexes; name each in the log (they were tolerated at 0001 with a warning)."""
    if context.get_context().dialect.name != "sqlite":
        return
    for (name,) in bind.execute(text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=:t "
                                     "AND sql IS NOT NULL ORDER BY name"), {"t": table}):
        if name not in keep:
            _log(f"the rebuild of {table} drops the user-added index {name}")


def upgrade():
    ctx = context.get_context()
    dialect, offline = ctx.dialect.name, context.is_offline_mode()
    sqlite = dialect == "sqlite"
    bind = None if offline else op.get_bind()
    now = _now()

    # 1. workflows: name_key, the TKT-142 description, constraints.
    _log("workflows")
    op.add_column("workflows", Column("name_key", Text))
    if offline:
        # `lesto db upgrade --sql` is for reviewing DDL on an empty 0001 database (Postgres, A.1): its only
        # workflow is the Default, whose name lower-cases the same in SQL and in Python.
        op.execute("UPDATE workflows SET name_key = lower(name)")
    else:
        rows = bind.execute(text("SELECT id, name FROM workflows")).fetchall()
        if rows:
            bind.execute(text("UPDATE workflows SET name_key = :k WHERE id = :id"),
                         [{"k": name.lower(), "id": wid} for wid, name in rows])
    op.execute(text("UPDATE workflows SET description = :new WHERE builtin = :t AND description = :old")
               .bindparams(new=NEW_DESCRIPTION, old=OLD_DESCRIPTION, t=True))
    if not offline:
        _drop_extra_indexes(bind, "workflows", ())
    with _batch("workflows", _source("workflows", Column("name_key", Text))) as b:
        if sqlite:
            b.alter_column("name", type_=Text(), existing_nullable=False)  # drops COLLATE NOCASE
        b.alter_column("name_key", existing_type=Text(), nullable=False)
        b.drop_constraint("uq_workflows_name", type_="unique")
        b.create_unique_constraint("uq_workflows_name_key", ["name_key"])
        b.create_check_constraint("visibility", "visibility IN ('all', 'selected')")
        b.create_index("ux_workflows_builtin", ["builtin"], unique=True, sqlite_where=text("builtin"),
                       postgresql_where=text("builtin"))

    # 2. projects: dangling workflow_id -> Default, then the FK, NOT NULL and the upper-case CHECK.
    _log("projects")
    if not offline:
        default = bind.execute(text("SELECT id FROM workflows WHERE builtin = :t"), {"t": True}).scalar_one()
        dangling = bind.execute(text(
            "SELECT id, key, workflow_id FROM projects WHERE workflow_id IS NULL "
            "OR workflow_id NOT IN (SELECT id FROM workflows) ORDER BY id")).fetchall()
        for pid, key, wid in dangling:
            was = "had no workflow" if wid is None else f"pointed at workflow {wid}, which doesn't exist"
            _log(f"project {key} {was}; it uses Default (id {default}) now")
        if dangling:
            bind.execute(text("UPDATE projects SET workflow_id = :w WHERE id = :id"),
                         [{"w": default, "id": pid} for pid, _k, _w in dangling])
        _drop_extra_indexes(bind, "projects", ())
    with _batch("projects") as b:
        b.alter_column("workflow_id", existing_type=Integer(), nullable=False)
        b.create_foreign_key("fk_projects_workflow_id_workflows", "workflows", ["workflow_id"], ["id"],
                             ondelete="RESTRICT")
        b.create_check_constraint("key_upper", "key = upper(key)")

    # 3. workflow_access
    _log("workflow_access")
    if not offline:
        _drop_extra_indexes(bind, "workflow_access", ())
    with _batch("workflow_access") as b:
        b.create_index("ix_workflow_access_project_id", ["project_id"])

    # 4. ticket_labels, filled from tickets.labels.
    _log("ticket_labels")
    op.create_table(
        "ticket_labels",
        Column("ticket_id", Integer, nullable=False),
        Column("project_id", Integer, nullable=False),
        Column("label", Text, nullable=False),
        Column("label_key", Text, nullable=False),
        Column("ordinal", SmallInteger, nullable=False),
        PrimaryKeyConstraint("ticket_id", "label_key", name="pk_ticket_labels"),
        ForeignKeyConstraint(
            ["ticket_id"], ["tickets.id"], name="fk_ticket_labels_ticket_id_tickets", ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["project_id"], ["projects.id"], name="fk_ticket_labels_project_id_projects", ondelete="CASCADE"),
    )
    op.create_index("ix_ticket_labels_project_id_label_key_ticket_id", "ticket_labels",
                    ["project_id", "label_key", "ticket_id"])
    if not offline:
        _backfill_labels(bind, now)

    # 5. tickets: status_since from history; drop labels; the parent index.
    _log("tickets")
    op.add_column("tickets", Column("status_since", _timestamp()))
    # One pass over history (UPDATE ... FROM: SQLite >= 3.33, Postgres): a correlated subquery per ticket would
    # scan history once per ticket, since history.ticket_id has no index before this revision.
    op.execute("UPDATE tickets SET status_since = created_at")
    op.execute("UPDATE tickets SET status_since = s.at FROM (SELECT ticket_id, MAX(created_at) AS at FROM history "
               "WHERE field IN ('status', 'created') GROUP BY ticket_id) AS s WHERE s.ticket_id = tickets.id")
    if not offline:
        _drop_extra_indexes(bind, "tickets", ("idx_tickets_project_status",))
    with _batch("tickets", _source("tickets", Column("status_since", _timestamp()))) as b:
        b.alter_column("status_since", existing_type=_timestamp(), nullable=False)
        b.drop_column("labels")
        b.create_index("ix_tickets_parent_id", ["parent_id"], sqlite_where=text("parent_id IS NOT NULL"),
                       postgresql_where=text("parent_id IS NOT NULL"))

    # 6. comments, links, releases
    _log("comments")
    if not offline:
        _drop_extra_indexes(bind, "comments", ())
    with _batch("comments") as b:
        b.create_index("ix_comments_ticket_id_id", ["ticket_id", "id"])
        b.create_index("ix_comments_created_at", ["created_at"])
    _log("links")
    if not offline:
        _drop_extra_indexes(bind, "links", ("idx_links_blocked", "idx_links_blocker"))
    with _batch("links") as b:
        b.drop_index("idx_links_blocker")
    _log("releases")
    if not offline:
        _drop_extra_indexes(bind, "releases", ())
    with _batch("releases"):
        pass

    # 7. history: parent_id ids -> keys, then the indexes.
    _log("history")
    if not offline:
        _rewrite_parent_history(bind)
        _drop_extra_indexes(bind, "history", ())
    with _batch("history") as b:
        b.create_index("ix_history_ticket_id_id", ["ticket_id", "id"])
        b.create_index("ix_history_created_at", ["created_at"])
    _log("done")


def _backfill_labels(bind, now):
    rows = bind.execute(text("SELECT id, project_id, labels FROM tickets ORDER BY id")).fetchall()
    labels, notes = [], []
    for tid, pid, raw in rows:
        values, irregular = normalise_labels(raw)
        labels += [{"t": tid, "p": pid, "l": v, "k": v.lower(), "o": i} for i, v in enumerate(values)]
        if irregular:
            notes.append({"t": tid, "old": raw, "new": json.dumps(values), "a": MIGRATION_ACTOR, "at": now})
    if labels:
        bind.execute(text("INSERT INTO ticket_labels (ticket_id, project_id, label, label_key, ordinal) "
                          "VALUES (:t, :p, :l, :k, :o)"), labels)
    if notes:
        bind.execute(text("INSERT INTO history (ticket_id, field, old_value, new_value, actor, created_at) "
                          "VALUES (:t, 'labels', :old, :new, :a, :at)"), notes)
        _log(f"{len(notes)} ticket(s) had irregular labels; the raw values are kept in their history "
             f"(tickets {', '.join(str(n['t']) for n in notes[:SHOWN])}{' ...' if len(notes) > SHOWN else ''})")
    stored = bind.execute(text("SELECT COUNT(*) FROM ticket_labels")).scalar_one()
    if stored != len(labels):
        raise RuntimeError(f"ticket_labels has {stored} rows, expected {len(labels)}")
    _log(f"{len(labels)} label(s) on {len({x['t'] for x in labels})} ticket(s) moved to ticket_labels")


def _rewrite_parent_history(bind):
    """Row ids -> ticket keys. SQLite reuses the highest rowid after a delete (tickets has no AUTOINCREMENT), so
    an id maps to the ticket holding it now only if that ticket already existed when the history row was
    written (created_at at or before it); otherwise the digits stay, and the feed shows them as null."""
    tickets = {tid: (f"{key}-{number}", created) for tid, key, number, created in bind.execute(text(
        "SELECT t.id, p.key, t.number, t.created_at FROM tickets t JOIN projects p ON p.id = t.project_id"))}

    def key_for(value, at):
        if value is None or not re.fullmatch(r"\d+", value):
            return value
        hit = tickets.get(int(value))
        return hit[0] if hit is not None and hit[1] <= at else value

    updates = []
    for hid, old, new, at in bind.execute(text(
            "SELECT id, old_value, new_value, created_at FROM history WHERE field = 'parent_id' ORDER BY id")):
        o, n = key_for(old, at), key_for(new, at)
        if (o, n) != (old, new):
            updates.append({"id": hid, "o": o, "n": n})
    if updates:
        bind.execute(text("UPDATE history SET old_value = :o, new_value = :n WHERE id = :id"), updates)
    _log(f"{len(updates)} parent change(s) in history now name ticket keys")


def _target(name, *extra_columns):
    """The frozen 0002 table (plus columns the downgrade added with a plain ALTER first), for copy_from."""
    table = frozen_0002.frozen_metadata().tables[name]
    for column in extra_columns:
        table.append_column(column)
    return table


def downgrade():
    """Development only: back to the 0001 shape. Labels fold back into tickets.labels in ordinal order; history
    parent values stay keys, and constraints keep their names. Lesto never downgrades by itself."""
    offline = context.is_offline_mode()
    sqlite = context.get_context().dialect.name == "sqlite"
    with _batch("history", _target("history")) as b:
        b.drop_index("ix_history_ticket_id_id")
        b.drop_index("ix_history_created_at")
    with _batch("releases", _target("releases")):
        pass
    with _batch("links", _target("links")) as b:
        b.create_index("idx_links_blocker", ["blocker_id"])
    with _batch("comments", _target("comments")) as b:
        b.drop_index("ix_comments_ticket_id_id")
        b.drop_index("ix_comments_created_at")
    op.add_column("tickets", Column("labels", Text, nullable=False, server_default=text("'[]'")))
    if not offline:
        bind = op.get_bind()
        labels = {}
        for tid, label in bind.execute(text("SELECT ticket_id, label FROM ticket_labels ORDER BY ticket_id, ordinal")):
            labels.setdefault(tid, []).append(label)
        if labels:
            bind.execute(text("UPDATE tickets SET labels = :l WHERE id = :id"),
                         [{"l": json.dumps(v), "id": tid} for tid, v in labels.items()])
    labels_column = Column("labels", Text, nullable=False, server_default=text("'[]'"))
    with _batch("tickets", _target("tickets", labels_column),
                partial_reordering=[("assignee", "labels", "parent_id")]) as b:
        b.drop_index("ix_tickets_parent_id")
        b.drop_column("status_since")
    op.drop_table("ticket_labels")
    with _batch("workflow_access", _target("workflow_access")) as b:
        b.drop_index("ix_workflow_access_project_id")
    with _batch("projects", _target("projects")) as b:
        b.drop_constraint(op.f("ck_projects_key_upper"), type_="check")
        b.drop_constraint("fk_projects_workflow_id_workflows", type_="foreignkey")
        b.alter_column("workflow_id", existing_type=Integer(), nullable=True)
    with _batch("workflows", _target("workflows"),
                partial_reordering=[("name", "description")]) as b:
        b.drop_index("ux_workflows_builtin")
        b.drop_constraint(op.f("ck_workflows_visibility"), type_="check")
        b.drop_constraint("uq_workflows_name_key", type_="unique")
        b.drop_column("name_key")
        if sqlite:
            b.alter_column("name", type_=Text(collation="NOCASE"), existing_nullable=False)
        b.create_unique_constraint("uq_workflows_name", ["name"])
