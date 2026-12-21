"""Revision 0006_accounts' tables, frozen (ADR-0010 Appendix A.1). DO NOT EDIT after merge.

0006 (TKT-242) adds users and sessions to frozen_0005 (itself frozen) and appends tokens.user_id (a foreign key to
users, NO ACTION, indexed), in plain Core types (no TypeDecorator). It seeds the next revision's upgrade test, 0006's
own downgrade test checks against frozen_0005, and a test keeps schema.metadata equal to it while the head is 0006.
"""
from sqlalchemy import (Boolean, CheckConstraint, Column, ForeignKey, Identity, Index, Integer, String, Table, Text,
                        UniqueConstraint, false, text)
from sqlalchemy.dialects import postgresql

from . import frozen_0005

REVISION = "0006_accounts"


def frozen_metadata():
    """The 0006 tables on a fresh MetaData each call."""
    ts = Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=0), "postgresql")
    m = frozen_0005.frozen_metadata()
    Table(
        "users", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("username", String(100), nullable=False),
        Column("username_key", String(100), nullable=False),
        Column("display_name", Text, nullable=False, server_default=text("''")),
        Column("password_hash", Text, nullable=False),
        Column("role", String(10), nullable=False),
        Column("must_change_password", Boolean, nullable=False, server_default=false()),
        Column("disabled_at", ts),
        Column("created_at", ts, nullable=False),
        Column("password_changed_at", ts, nullable=False),
        UniqueConstraint("username_key"),
        CheckConstraint("role IN ('viewer', 'member', 'admin')", name="role"),
        CheckConstraint("username <> '' AND username_key <> ''", name="username"),
    )
    Table(
        "sessions", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("token_hash", String(64), nullable=False),
        Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        Column("created_at", ts, nullable=False),
        Column("last_seen_at", ts, nullable=False),
        Column("expires_at", ts, nullable=False),
        UniqueConstraint("token_hash"),
        Index(None, "user_id"),
    )
    tokens = m.tables["tokens"]
    tokens.append_column(Column("user_id", Integer, ForeignKey("users.id")))
    Index(None, tokens.c.user_id)
    return m
