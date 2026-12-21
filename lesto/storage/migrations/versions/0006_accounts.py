"""User accounts: users, sessions and token owners (TKT-242; ADR-0017 §1, §4, §8, §11; ADR-0010 §10).

Revision ID: 0006_accounts
Revises: 0005_people_notifications

What changes:
- users: id, username (as typed), username_key (name_key(username), UNIQUE), display_name, password_hash (one
  self-describing string: algorithm and parameters are inside it), role (CHECK viewer/member/admin),
  must_change_password (default false), disabled_at (NULL = active), created_at, password_changed_at
- sessions: id, token_hash (SHA-256 hex of the cookie's id, UNIQUE), user_id -> users ON DELETE CASCADE (+ index),
  created_at, last_seen_at, expires_at. Only a hash is stored: a copy of the database cannot be replayed.
- tokens.user_id: nullable, -> users NO ACTION (users are disabled, never deleted; SET NULL would turn a user's
  token into a service token), + ix_tokens_user_id. Every existing token keeps NULL = a service token.
No row is inserted, updated or deleted; people is untouched (its optional link to users is TKT-252).

SQLite: users and sessions are CREATE TABLE/INDEX. The tokens column and its named foreign key are added with a
batch rebuild (ADR-0010 §4: a fresh and an upgraded database must have the same structure, including the name
fk_tokens_user_id_users, which ADD COLUMN ... REFERENCES does not guarantee). The rebuild copies every token
row with its id, keeps uq_tokens_secret_hash, ck_tokens_scope and the identity high-water mark, and env.py runs
PRAGMA foreign_key_check before COMMIT. Nothing references tokens. PostgreSQL: plain CREATE TABLE, ADD COLUMN
(nullable: no rewrite), ADD CONSTRAINT and CREATE INDEX in the one transaction; tokens is tiny, so no CONCURRENTLY.
The runner takes its pre-migrate snapshot (from 0005) before this runs; a failure rolls the revision back.
"""
from alembic import context, op
from sqlalchemy import (Boolean, CheckConstraint, Column, ForeignKey, ForeignKeyConstraint, Identity, Index, Integer,
                        MetaData, PrimaryKeyConstraint, String, Table, Text, UniqueConstraint, false, text)
from sqlalchemy.dialects import postgresql

revision = "0006_accounts"
down_revision = "0005_people_notifications"
branch_labels = None
depends_on = None

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def _timestamp():
    return Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=0), "postgresql")


def _sqlite():
    return context.get_context().dialect.name == "sqlite"


def _tokens(with_user):
    """tokens as 0005 had it, or as 0006 has it: the batch rebuild's source (a revision carries its own DDL)."""
    m = MetaData(naming_convention=NAMING_CONVENTION)
    users = Table("users", m, Column("id", Integer, primary_key=True))
    table = Table(
        "tokens", m,
        Column("id", Integer, Identity(), primary_key=True),
        Column("name", Text, nullable=False),
        Column("secret_hash", String(64), nullable=False),
        Column("scope", String(10), nullable=False),
        Column("principal", String(100), nullable=False),
        Column("agent", Text),
        Column("created_at", _timestamp(), nullable=False),
        Column("expires_at", _timestamp()),
        Column("revoked_at", _timestamp()),
        Column("last_used_at", _timestamp()),
        UniqueConstraint("secret_hash"),
        CheckConstraint("scope IN ('read', 'write', 'admin')", name="scope"),
    )
    if with_user:
        table.append_column(Column("user_id", Integer, ForeignKey(users.c.id)))
        Index(None, table.c.user_id)
    return table


def _batch_tokens(with_user):
    return op.batch_alter_table("tokens", recreate="always", copy_from=_tokens(with_user),
                                naming_convention=NAMING_CONVENTION)


def upgrade():
    op.create_table(
        "users",
        Column("id", Integer, Identity(), nullable=False),
        Column("username", String(100), nullable=False),
        Column("username_key", String(100), nullable=False),
        Column("display_name", Text, nullable=False, server_default=text("''")),
        Column("password_hash", Text, nullable=False),
        Column("role", String(10), nullable=False),
        Column("must_change_password", Boolean(), nullable=False, server_default=false()),
        Column("disabled_at", _timestamp()),
        Column("created_at", _timestamp(), nullable=False),
        Column("password_changed_at", _timestamp(), nullable=False),
        PrimaryKeyConstraint("id", name="pk_users"),
        UniqueConstraint("username_key", name="uq_users_username_key"),
        CheckConstraint("role IN ('viewer', 'member', 'admin')", name="role"),
        CheckConstraint("username <> '' AND username_key <> ''", name="username"),
    )
    op.create_table(
        "sessions",
        Column("id", Integer, Identity(), nullable=False),
        Column("token_hash", String(64), nullable=False),
        Column("user_id", Integer, nullable=False),
        Column("created_at", _timestamp(), nullable=False),
        Column("last_seen_at", _timestamp(), nullable=False),
        Column("expires_at", _timestamp(), nullable=False),
        PrimaryKeyConstraint("id", name="pk_sessions"),
        UniqueConstraint("token_hash", name="uq_sessions_token_hash"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_sessions_user_id_users", ondelete="CASCADE"),
    )
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"])
    if _sqlite():
        with _batch_tokens(False) as batch:
            batch.add_column(Column("user_id", Integer))
            batch.create_foreign_key("fk_tokens_user_id_users", "users", ["user_id"], ["id"])
            batch.create_index("ix_tokens_user_id", ["user_id"])
    else:
        op.add_column("tokens", Column("user_id", Integer))
        op.create_foreign_key("fk_tokens_user_id_users", "tokens", "users", ["user_id"], ["id"])
        op.create_index("ix_tokens_user_id", "tokens", ["user_id"])


def downgrade():
    """Development only: back to the 0005 shape. Accounts, sessions and the token links are dropped."""
    if _sqlite():
        with _batch_tokens(True) as batch:
            batch.drop_index("ix_tokens_user_id")
            batch.drop_constraint("fk_tokens_user_id_users", type_="foreignkey")
            batch.drop_column("user_id")
    else:
        op.drop_index("ix_tokens_user_id", table_name="tokens")
        op.drop_constraint("fk_tokens_user_id_users", "tokens", type_="foreignkey")
        op.drop_column("tokens", "user_id")
    op.drop_index("ix_sessions_user_id", table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("users")
