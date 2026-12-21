"""Revision 0004_api_v1's tables, frozen (ADR-0010 Appendix A.1). DO NOT EDIT after merge.

0004 (TKT-139) adds the API v1 tables, appends the `version` and `*_principal` columns, swaps two indexes for
their keyset forms and adds the keyset indexes. This is frozen_0003 (itself frozen) plus exactly that, in plain
Core types (no TypeDecorator). It seeds the next revision's upgrade test, 0004's own downgrade test checks against
frozen_0003, and a test keeps schema.metadata equal to it while the head is 0004.
"""
from sqlalchemy import (JSON, BigInteger, CheckConstraint, Column, Identity, Index, Integer, PrimaryKeyConstraint,
                        SmallInteger, String, Table, Text, UniqueConstraint, text)
from sqlalchemy.dialects import postgresql

from . import frozen_0003

REVISION = "0004_api_v1"


def frozen_metadata():
    """The 0004 tables on a fresh MetaData each call."""
    ts = Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=0), "postgresql")
    json_type = JSON().with_variant(postgresql.JSONB(), "postgresql")
    m = frozen_0003.frozen_metadata()
    t = m.tables

    for name in ("projects", "workflows", "tickets"):
        t[name].append_column(Column("version", Integer, nullable=False, server_default=text("1")))
    t["tickets"].append_column(Column("created_by_principal", String(100)))
    t["releases"].append_column(Column("created_by_principal", String(100)))
    t["comments"].append_column(Column("author_principal", String(100)))
    t["history"].append_column(Column("actor_principal", String(100)))

    tickets, links = t["tickets"], t["links"]
    for table, old in ((tickets, "idx_tickets_project_status"), (links, "idx_links_blocked")):
        table.indexes.discard(next(i for i in table.indexes if i.name == old))
    Index(None, tickets.c.project_id, tickets.c.status, tickets.c.position, tickets.c.number)
    Index(None, tickets.c.project_id, tickets.c.position, tickets.c.number)
    Index(None, tickets.c.project_id, tickets.c.updated_at, tickets.c.number)
    Index(None, tickets.c.project_id, tickets.c.assignee, tickets.c.number)
    Index(None, tickets.c.project_id, tickets.c.release_name, sqlite_where=text("release_name <> ''"),
          postgresql_where=text("release_name <> ''"))
    Index(None, links.c.blocked_id, links.c.blocker_id)

    Table(
        "events", m,
        Column("seq", BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True),
        Column("type", String(40), nullable=False),
        Column("occurred_at", ts, nullable=False),
        Column("project", String(10)),
        Column("subject_type", String(20), nullable=False),
        Column("subject_key", Text, nullable=False),
        Column("actor_principal", String(100)),
        Column("actor_agent", Text),
        Column("request_id", String(32), nullable=False),
        Column("data", json_type, nullable=False),
        Index(None, "project", "seq"),
        Index(None, "subject_type", "subject_key", "seq"),
        Index(None, "actor_principal", "seq"),
        Index(None, "actor_agent", "seq"),
        sqlite_autoincrement=True,
    )
    Table(
        "meta", m,
        Column("key", String(40), primary_key=True),
        Column("value", Text, nullable=False),
    )
    Table(
        "idempotency_keys", m,
        Column("principal", String(100), nullable=False),
        Column("key", String(200), nullable=False),
        Column("request_hash", String(64), nullable=False),
        Column("status", SmallInteger, nullable=False),
        Column("body", Text, nullable=False),
        Column("headers", json_type, nullable=False),
        Column("created_at", ts, nullable=False),
        PrimaryKeyConstraint("principal", "key"),
        Index(None, "created_at"),
    )
    Table(
        "tokens", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("name", Text, nullable=False),
        Column("secret_hash", String(64), nullable=False),
        Column("scope", String(10), nullable=False),
        Column("principal", String(100), nullable=False),
        Column("agent", Text),
        Column("created_at", ts, nullable=False),
        Column("expires_at", ts),
        Column("revoked_at", ts),
        Column("last_used_at", ts),
        UniqueConstraint("secret_hash"),
        CheckConstraint("scope IN ('read', 'write', 'admin')", name="scope"),
    )
    Table(
        "retired_project_keys", m,
        Column("key", String(10), primary_key=True),
        Column("retired_at", ts, nullable=False),
    )
    return m
