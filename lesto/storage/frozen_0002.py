"""Revision 0002_portable's tables, frozen (ADR-0010 Appendix A.1). DO NOT EDIT after merge.

schema.py moves with every revision; this doesn't. It is what 0002 leaves behind, as plain Core types (no
TypeDecorator), so that:
- 0002's downgrade rebuilds from an exact source shape (batch copy_from), without reflection;
- revision 0003's seeded upgrade test can seed through 0002's tables (A.1: "a frozen copy of R-1's tables");
- a test keeps schema.metadata equal to this while the head is 0002 (and fails loudly once it moves).
"""
from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, Column, Float, ForeignKey, Identity, Index,
                        Integer, MetaData, PrimaryKeyConstraint, SmallInteger, String, Table, Text,
                        UniqueConstraint, false, text)
from sqlalchemy.dialects import postgresql

REVISION = "0002_portable"


def frozen_metadata():
    """The 0002 tables on a fresh MetaData each call. Timestamps are TEXT on SQLite and TIMESTAMP(0) WITH TIME
    ZONE on Postgres, as schema.UtcTimestamp renders them."""
    ts = Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=0), "postgresql")
    empty = text("''")
    m = MetaData(naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    })
    Table(
        "projects", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("key", String(10), nullable=False),  # stored upper case; ASCII letters and digits
        Column("name", Text, nullable=False),
        Column("description", Text, nullable=False, server_default=empty),
        Column("path", Text, nullable=False, server_default=empty),
        Column("next_number", Integer, nullable=False, server_default=text("1")),
        Column("archived", Boolean, nullable=False, server_default=false()),
        Column("created_at", ts, nullable=False),
        Column("updated_at", ts, nullable=False),
        Column("workflow_id", Integer, ForeignKey("workflows.id", ondelete="RESTRICT"), nullable=False),
        UniqueConstraint("key"),
        CheckConstraint("key = upper(key)", name="key_upper"),
    )

    Table(
        "workflows", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("name", Text, nullable=False),
        Column("description", Text, nullable=False, server_default=empty),
        Column("statuses", JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        Column("visibility", String(10), nullable=False, server_default=text("'all'")),
        Column("builtin", Boolean, nullable=False, server_default=false()),
        Column("created_at", ts, nullable=False),
        Column("updated_at", ts, nullable=False),
        Column("name_key", Text, nullable=False),  # name_key(name)
        UniqueConstraint("name_key"),
        CheckConstraint("visibility IN ('all', 'selected')", name="visibility"),
        Index("ux_workflows_builtin", "builtin", unique=True, sqlite_where=text("builtin"),
              postgresql_where=text("builtin")),  # one built-in Default, ever
    )

    Table(
        "workflow_access", m,
        Column("workflow_id", Integer, ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False),
        Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        PrimaryKeyConstraint("workflow_id", "project_id"),
        Index(None, "project_id"),
    )

    Table(
        "tickets", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        Column("number", Integer, nullable=False),
        Column("title", Text, nullable=False),
        Column("description", Text, nullable=False, server_default=empty),
        Column("status", String(64), nullable=False, server_default=text("'backlog'")),
        Column("type", String(32), nullable=False, server_default=text("'task'")),
        Column("priority", String(32), nullable=False, server_default=text("'medium'")),
        Column("assignee", Text, nullable=False, server_default=empty),
        Column("parent_id", Integer, ForeignKey("tickets.id", ondelete="SET NULL")),
        Column("position", Float(53), nullable=False, server_default=text("0")),
        Column("created_by", Text, nullable=False, server_default=empty),
        Column("created_at", ts, nullable=False),
        Column("updated_at", ts, nullable=False),
        Column("release_name", Text, nullable=False, server_default=empty),
        Column("status_since", ts, nullable=False),  # set with every status change (§11 decision 7)
        UniqueConstraint("project_id", "number"),
        Index("idx_tickets_project_status", "project_id", "status", "position"),
        Index(None, "parent_id", sqlite_where=text("parent_id IS NOT NULL"),
              postgresql_where=text("parent_id IS NOT NULL")),
    )

    # A ticket's labels in order (§11 decision 2). label keeps the exact spelling; label_key = name_key(label), so
    # the primary key is TKT-21's per-ticket case-insensitive dedupe. project_id is denormalised (tickets never
    # change project) for the per-project label list and filter.
    Table(
        "ticket_labels", m,
        Column("ticket_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
        Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        Column("label", Text, nullable=False),
        Column("label_key", Text, nullable=False),
        Column("ordinal", SmallInteger, nullable=False),
        PrimaryKeyConstraint("ticket_id", "label_key"),
        Index(None, "project_id", "label_key", "ticket_id"),
    )

    Table(
        "comments", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("ticket_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
        Column("author", Text, nullable=False, server_default=empty),
        Column("body", Text, nullable=False),
        Column("created_at", ts, nullable=False),
        Index(None, "ticket_id", "id"),
        Index(None, "created_at"),
    )

    Table(
        "links", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("blocker_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
        Column("blocked_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
        Column("created_at", ts, nullable=False),
        UniqueConstraint("blocker_id", "blocked_id"),  # also serves lookups by blocker_id
        CheckConstraint("blocker_id != blocked_id", name="not_self"),
        Index("idx_links_blocked", "blocked_id"),
    )

    Table(
        "releases", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        Column("name", Text, nullable=False),
        Column("created_by", Text, nullable=False, server_default=empty),
        Column("created_at", ts, nullable=False),
        UniqueConstraint("project_id", "name"),
    )

    # history.old_value/new_value for field 'parent_id' hold ticket keys (PROJ-12) since 0002, never row ids.
    Table(
        "history", m,
        Column("id", BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True),
        Column("ticket_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
        Column("field", Text, nullable=False),
        Column("old_value", Text),
        Column("new_value", Text),
        Column("actor", Text, nullable=False, server_default=empty),
        Column("created_at", ts, nullable=False),
        Index(None, "ticket_id", "id"),
        Index(None, "created_at"),
    )
    return m
