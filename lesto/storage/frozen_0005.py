"""Revision 0005_people_notifications' tables, frozen (ADR-0010 Appendix A.1). DO NOT EDIT after merge.

0005 (TKT-231) adds people, person_aliases, person_projects and notification_log to frozen_0004 (itself frozen), in
plain Core types (no TypeDecorator). It seeds the next revision's upgrade test, 0005's own downgrade test checks
against frozen_0004, and a test keeps schema.metadata equal to it while the head is 0005.
"""
from sqlalchemy import (BigInteger, Boolean, Column, ForeignKey, Identity, Index, Integer, PrimaryKeyConstraint,
                        String, Table, Text, UniqueConstraint, text, true)
from sqlalchemy.dialects import postgresql

from . import frozen_0004

REVISION = "0005_people_notifications"


def frozen_metadata():
    """The 0005 tables on a fresh MetaData each call."""
    ts = Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=0), "postgresql")
    id64 = BigInteger().with_variant(Integer, "sqlite")
    m = frozen_0004.frozen_metadata()
    Table(
        "people", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("name", Text, nullable=False),
        Column("name_key", Text, nullable=False),
        Column("telegram_chat_id", Text, nullable=False),
        Column("enabled", Boolean, nullable=False, server_default=true()),
        Column("cursor_seq", id64),
        Column("created_at", ts, nullable=False),
        UniqueConstraint("name_key"),
    )
    Table(
        "person_aliases", m,
        Column("person_id", Integer, ForeignKey("people.id", ondelete="CASCADE"), nullable=False),
        Column("alias", Text, nullable=False),
        Column("alias_key", Text, nullable=False),
        PrimaryKeyConstraint("person_id", "alias_key"),
    )
    Table(
        "person_projects", m,
        Column("person_id", Integer, ForeignKey("people.id", ondelete="CASCADE"), nullable=False),
        Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        PrimaryKeyConstraint("person_id", "project_id"),
        Index(None, "project_id"),
    )
    Table(
        "notification_log", m,
        Column("id", id64, Identity(), primary_key=True),
        Column("person_id", Integer, ForeignKey("people.id", ondelete="CASCADE"), nullable=False),
        Column("event_seq", id64, nullable=False),
        Column("outcome", String(20), nullable=False),
        Column("detail", Text, nullable=False, server_default=text("''")),
        Column("created_at", ts, nullable=False),
        Index(None, "person_id", "id"),
    )
    return m
