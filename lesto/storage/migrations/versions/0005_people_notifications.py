"""People and notifications: who is told, which projects they own, and what was sent (TKT-231).

Revision ID: 0005_people_notifications
Revises: 0004_api_v1

What changes (both dialects, the same operations): four new tables, nothing existing is touched, no data is moved.
- people: id, name, name_key (name lower-cased in Python, UNIQUE), telegram_chat_id, enabled (default true),
  cursor_seq (the last events.seq handled; NULL = not started), created_at
- person_aliases: (person_id, alias_key) primary key; person_id -> people ON DELETE CASCADE
- person_projects: (person_id, project_id) primary key + an index on project_id; both ON DELETE CASCADE (a deleted
  project or person removes the rows by itself)
- notification_log: id (64-bit), person_id -> people ON DELETE CASCADE, event_seq (no FK: events outlive what they
  describe), outcome (open enum), detail, created_at; index (person_id, id) for "newest 500 of a person" and the prune

SQLite: CREATE TABLE and CREATE INDEX only, inside env.py's BEGIN IMMEDIATE; no rebuild, instant. Postgres: the same
DDL in one transaction; nothing locks existing tables (the foreign keys take a brief lock on people and projects,
which are tiny/idle at upgrade time).
"""
from alembic import op
from sqlalchemy import (BigInteger, Boolean, Column, ForeignKeyConstraint, Identity, Integer, PrimaryKeyConstraint,
                        String, Text, UniqueConstraint, text, true)
from sqlalchemy.dialects import postgresql

revision = "0005_people_notifications"
down_revision = "0004_api_v1"
branch_labels = None
depends_on = None



def _timestamp():
    return Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=0), "postgresql")


def _id64():
    return BigInteger().with_variant(Integer, "sqlite")


def _fk(column, target, name):
    return ForeignKeyConstraint([column], [f"{target}.id"], name=name, ondelete="CASCADE")


def upgrade():
    op.create_table(
        "people",
        Column("id", Integer, Identity(), nullable=False),
        Column("name", Text, nullable=False),
        Column("name_key", Text, nullable=False),
        Column("telegram_chat_id", Text, nullable=False),
        Column("enabled", Boolean, nullable=False, server_default=true()),
        Column("cursor_seq", _id64()),
        Column("created_at", _timestamp(), nullable=False),
        PrimaryKeyConstraint("id", name="pk_people"),
        UniqueConstraint("name_key", name="uq_people_name_key"),
    )
    op.create_table(
        "person_aliases",
        Column("person_id", Integer, nullable=False),
        Column("alias", Text, nullable=False),
        Column("alias_key", Text, nullable=False),
        PrimaryKeyConstraint("person_id", "alias_key", name="pk_person_aliases"),
        _fk("person_id", "people", "fk_person_aliases_person_id_people"),
    )
    op.create_table(
        "person_projects",
        Column("person_id", Integer, nullable=False),
        Column("project_id", Integer, nullable=False),
        PrimaryKeyConstraint("person_id", "project_id", name="pk_person_projects"),
        _fk("person_id", "people", "fk_person_projects_person_id_people"),
        _fk("project_id", "projects", "fk_person_projects_project_id_projects"),
    )
    op.create_index("ix_person_projects_project_id", "person_projects", ["project_id"])
    op.create_table(
        "notification_log",
        Column("id", _id64(), Identity(), nullable=False),
        Column("person_id", Integer, nullable=False),
        Column("event_seq", _id64(), nullable=False),
        Column("outcome", String(20), nullable=False),
        Column("detail", Text, nullable=False, server_default=text("''")),
        Column("created_at", _timestamp(), nullable=False),
        PrimaryKeyConstraint("id", name="pk_notification_log"),
        _fk("person_id", "people", "fk_notification_log_person_id_people"),
    )
    op.create_index("ix_notification_log_person_id_id", "notification_log", ["person_id", "id"])


def downgrade():
    """Development only: back to the 0004 shape. The four tables and their rows are dropped."""
    op.drop_index("ix_notification_log_person_id_id", table_name="notification_log")
    op.drop_table("notification_log")
    op.drop_index("ix_person_projects_project_id", table_name="person_projects")
    op.drop_table("person_projects")
    op.drop_table("person_aliases")
    op.drop_table("people")
