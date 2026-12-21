"""The schema: SQLAlchemy Core Tables on one MetaData, shared by Alembic and every query (ADR-0010 §3).

This file moves with every revision: it always describes the head revision, HEAD_REVISION. Revisions never
import it (each carries its own frozen DDL), and nothing here imports Alembic, so the startup check
"current == head" stays cheap (ADR-0010 §4 step 6).

Type rules (ADR-0010 §11):
- free text is Text; lengths live in the server's FIELD_LIMITS, not in VARCHAR(n)
- String(n) only for keys, enums and hashes; no CHECK on open enums (type, priority, status)
- timestamps are UtcTimestamp: whole-second UTC, fixed-width text on SQLite, TIMESTAMP(0) WITH TIME ZONE on
  Postgres
- integer primary keys; Identity() on Postgres, the rowid alias on SQLite. history.id is 64-bit on Postgres
- an index for one dialect only (pg_trgm) is Index(...).ddl_if(dialect=...)
- columns a later revision adds with ADD COLUMN come last in their table, where ALTER puts them (0004)

Revision 0004_api_v1 (TKT-139, ADR-0009 §6-8 and A.3-A.5, ADR-0010 §11) added the v1 tables (events, meta,
idempotency_keys, tokens, retired_project_keys), the `version` and `*_principal` columns, and the keyset indexes.
Revision 0005_people_notifications (TKT-231) added people, person_aliases, person_projects and notification_log.
Revision 0006_accounts (TKT-242, ADR-0017) added users, sessions and tokens.user_id.
"""
import re
from datetime import datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey,
                        Identity, Index, Integer, MetaData, PrimaryKeyConstraint, SmallInteger, String, Table,
                        Text, UniqueConstraint, false, text, true)
from sqlalchemy.dialects import postgresql
from sqlalchemy.types import TypeDecorator

# The Alembic revision this file describes. TKT-68's startup compares the database's alembic_version with it
# and imports Alembic only when they differ; a test keeps it equal to ScriptDirectory's single head.
HEAD_REVISION = "0006_accounts"

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_STORED = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
_FRACTION = re.compile(r"([T ]\d{2}:\d{2}:\d{2})[.,]\d+")


def to_utc_second(value):
    """A datetime or ISO 8601 string as an aware UTC datetime, truncated to the second. Naive values are
    refused: a timestamp without a zone is ambiguous, and every stored one is UTC."""
    if isinstance(value, str):
        s = value.strip()
        if s[-1:] in ("Z", "z"):
            s = s[:-1] + "+00:00"
        # Drop any fraction first (it's truncated to the second anyway): Python 3.10's fromisoformat only
        # accepts 3- or 6-digit fractions, so "…:00.9Z" was refused on our minimum supported version.
        s = _FRACTION.sub(r"\1", s)
        try:
            value = datetime.fromisoformat(s)
        except ValueError:
            raise ValueError(f"not an ISO 8601 timestamp: {value!r}") from None
    if not isinstance(value, datetime):
        raise TypeError(f"expected a datetime or ISO 8601 string, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"timestamp without a time zone: {value!r}")
    return value.astimezone(timezone.utc).replace(microsecond=0)


class UtcTimestamp(TypeDecorator):
    """Whole-second UTC timestamps (ADR-0010 §11, decision 1).

    SQLite: TEXT in today's fixed-width YYYY-MM-DDTHH:MM:SSZ, so text order is time order and existing rows
    need no rewrite. Postgres: TIMESTAMP(0) WITH TIME ZONE. Values bound through the type are normalised
    (offsets to UTC, fractions truncated); values read back are aware UTC datetimes, and a stored value of
    any other shape is an error rather than a silently wrong sort key.
    """
    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(Text())
        if dialect.name == "postgresql":
            return dialect.type_descriptor(postgresql.TIMESTAMP(timezone=True, precision=0))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        value = to_utc_second(value)
        return value.strftime(TIMESTAMP_FORMAT) if dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str):
            if not _STORED.fullmatch(value):
                raise ValueError(f"stored timestamp is not YYYY-MM-DDTHH:MM:SSZ: {value!r}")
            return datetime.strptime(value, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
        return to_utc_second(value)


_ID64 = BigInteger().with_variant(Integer, "sqlite")  # SQLite: only INTEGER PRIMARY KEY is the rowid
_JSON = JSON().with_variant(postgresql.JSONB(), "postgresql")
_EMPTY = text("''")


def name_key(value):
    """The case-insensitive key of a workflow name or a label (ADR-0010 §3, §11 decision 2): Python's
    str.lower(), in the write path and in backfills, never SQL lower() (its folding differs by dialect)."""
    return value.lower()


metadata = MetaData(naming_convention=NAMING_CONVENTION)

projects = Table(
    "projects", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("key", String(10), nullable=False),  # stored upper case; ASCII letters and digits
    Column("name", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=_EMPTY),
    Column("path", Text, nullable=False, server_default=_EMPTY),
    Column("next_number", Integer, nullable=False, server_default=text("1")),
    Column("archived", Boolean, nullable=False, server_default=false()),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("updated_at", UtcTimestamp, nullable=False),
    Column("workflow_id", Integer, ForeignKey("workflows.id", ondelete="RESTRICT"), nullable=False),
    Column("version", Integer, nullable=False, server_default=text("1")),  # ADR-0009 §8, A.5
    UniqueConstraint("key"),
    CheckConstraint("key = upper(key)", name="key_upper"),
)

workflows = Table(
    "workflows", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("name", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=_EMPTY),
    Column("statuses", _JSON, nullable=False),
    Column("visibility", String(10), nullable=False, server_default=text("'all'")),
    Column("builtin", Boolean, nullable=False, server_default=false()),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("updated_at", UtcTimestamp, nullable=False),
    Column("name_key", Text, nullable=False),  # name_key(name)
    Column("version", Integer, nullable=False, server_default=text("1")),
    UniqueConstraint("name_key"),
    CheckConstraint("visibility IN ('all', 'selected')", name="visibility"),
    Index("ux_workflows_builtin", "builtin", unique=True, sqlite_where=text("builtin"),
          postgresql_where=text("builtin")),  # one built-in Default, ever
)

workflow_access = Table(
    "workflow_access", metadata,
    Column("workflow_id", Integer, ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False),
    Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
    PrimaryKeyConstraint("workflow_id", "project_id"),
    Index(None, "project_id"),
)

tickets = Table(
    "tickets", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
    Column("number", Integer, nullable=False),
    Column("title", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=_EMPTY),
    Column("status", String(64), nullable=False, server_default=text("'backlog'")),
    Column("type", String(32), nullable=False, server_default=text("'task'")),
    Column("priority", String(32), nullable=False, server_default=text("'medium'")),
    Column("assignee", Text, nullable=False, server_default=_EMPTY),
    Column("parent_id", Integer, ForeignKey("tickets.id", ondelete="SET NULL")),
    Column("position", Float(53), nullable=False, server_default=text("0")),
    Column("created_by", Text, nullable=False, server_default=_EMPTY),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("updated_at", UtcTimestamp, nullable=False),
    Column("release_name", Text, nullable=False, server_default=_EMPTY),
    Column("status_since", UtcTimestamp, nullable=False),  # set with every status change (§11 decision 7)
    Column("version", Integer, nullable=False, server_default=text("1")),
    Column("created_by_principal", String(100)),  # ADR-0009 §4: who, by token; created_by stays the agent text
    UniqueConstraint("project_id", "number"),  # also sort=number pages
    Index(None, "parent_id", sqlite_where=text("parent_id IS NOT NULL"),
          postgresql_where=text("parent_id IS NOT NULL")),
    # Keyset pages and filters (0004, TKT-139). Every index ends in number: the tie-break of every v1 sort, so one
    # row-value comparison is one index range, read forwards or backwards (ADR-0009 §6, E2).
    Index(None, "project_id", "status", "position", "number"),  # board columns, status=&sort=position, counts
    Index(None, "project_id", "position", "number"),
    Index(None, "project_id", "updated_at", "number"),
    Index(None, "project_id", "assignee", "number"),
    # release=: only released tickets are indexed; a query repeats the predicate to use it
    Index(None, "project_id", "release_name", sqlite_where=text("release_name <> ''"),
          postgresql_where=text("release_name <> ''")),
    # Substring search on Postgres (revision 0003, §11 decision 6): ILIKE '%q%' uses these. SQLite gets FTS5.
    *(Index(f"ix_tickets_{c}_trgm", c, postgresql_using="gin", postgresql_ops={c: "gin_trgm_ops"})
      .ddl_if(dialect="postgresql") for c in ("title", "description")),
)

# A ticket's labels in order (§11 decision 2). label keeps the exact spelling; label_key = name_key(label), so
# the primary key is TKT-21's per-ticket case-insensitive dedupe. project_id is denormalised (tickets never
# change project) for the per-project label list and filter.
ticket_labels = Table(
    "ticket_labels", metadata,
    Column("ticket_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
    Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
    Column("label", Text, nullable=False),
    Column("label_key", Text, nullable=False),
    Column("ordinal", SmallInteger, nullable=False),
    PrimaryKeyConstraint("ticket_id", "label_key"),
    Index(None, "project_id", "label_key", "ticket_id"),
)

comments = Table(
    "comments", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("ticket_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
    Column("author", Text, nullable=False, server_default=_EMPTY),
    Column("body", Text, nullable=False),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("author_principal", String(100)),
    Index(None, "ticket_id", "id"),
    Index(None, "created_at"),
)

links = Table(
    "links", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("blocker_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
    Column("blocked_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
    Column("created_at", UtcTimestamp, nullable=False),
    UniqueConstraint("blocker_id", "blocked_id"),  # also serves lookups by blocker_id
    CheckConstraint("blocker_id != blocked_id", name="not_self"),
    Index(None, "blocked_id", "blocker_id"),  # a page's blockers, covering (0004)
)

releases = Table(
    "releases", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
    Column("name", Text, nullable=False),
    Column("created_by", Text, nullable=False, server_default=_EMPTY),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("created_by_principal", String(100)),
    UniqueConstraint("project_id", "name"),
)

# history.old_value/new_value for field 'parent_id' hold ticket keys (PROJ-12) since 0002, never row ids.
history = Table(
    "history", metadata,
    Column("id", _ID64, Identity(), primary_key=True),
    Column("ticket_id", Integer, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
    Column("field", Text, nullable=False),
    Column("old_value", Text),
    Column("new_value", Text),
    Column("actor", Text, nullable=False, server_default=_EMPTY),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("actor_principal", String(100)),
    Index(None, "ticket_id", "id"),
    Index(None, "created_at"),
)

# ---------------------------------------------------------------- API v1 (revision 0004, TKT-139)

# The change feed (ADR-0009 §7, §9): append-only, no foreign keys (events outlive what they describe), written in
# the same transaction as the change. seq is AUTOINCREMENT on SQLite (never reused, even after a delete) and
# BIGINT GENERATED BY DEFAULT AS IDENTITY on Postgres (E3: db copy inserts the existing seqs). Application code
# never supplies a seq. The public id is <meta.epoch>.<seq>.
events = Table(
    "events", metadata,
    Column("seq", _ID64, Identity(), primary_key=True),
    Column("type", String(40), nullable=False),
    Column("occurred_at", UtcTimestamp, nullable=False),
    Column("project", String(10)),  # the key as it was; kept after the project is deleted (keys are retired)
    Column("subject_type", String(20), nullable=False),
    Column("subject_key", Text, nullable=False),
    Column("actor_principal", String(100)),
    Column("actor_agent", Text),
    Column("request_id", String(32), nullable=False),
    Column("data", _JSON, nullable=False),
    Index(None, "project", "seq"),
    Index(None, "subject_type", "subject_key", "seq"),  # ADR-0010 §11 decision 4
    # actor= matches the principal OR the agent (ADR-0009 E7-E12): one ordered range per column, merged
    Index(None, "actor_principal", "seq"),
    Index(None, "actor_agent", "seq"),
    sqlite_autoincrement=True,
)

# Instance-wide values: epoch (8 hex, rotated by every restore path, ADR-0009 A.4), instance_id (32 hex, kept by
# db copy) and revision (decimal text, bumped by every write for the 304s, ADR-0010 §11).
meta = Table(
    "meta", metadata,
    Column("key", String(40), primary_key=True),
    Column("value", Text, nullable=False),
)

# Idempotency-Key (ADR-0009 A.3): stored only for 2xx, in the write transaction, kept IDEMPOTENCY_TTL_SECONDS.
# Not copied by db copy (ADR-0010 §9).
idempotency_keys = Table(
    "idempotency_keys", metadata,
    Column("principal", String(100), nullable=False),
    Column("key", String(200), nullable=False),
    Column("request_hash", String(64), nullable=False),
    Column("status", SmallInteger, nullable=False),
    Column("body", Text, nullable=False),
    Column("headers", _JSON, nullable=False),  # the replayable ones: Location, ETag
    Column("created_at", UtcTimestamp, nullable=False),
    PrimaryKeyConstraint("principal", "key"),
    Index(None, "created_at"),  # the batched purge
)

# API tokens (ADR-0009 §4, TKT-84): only a SHA-256 of the secret is stored. principal is who the token acts as
# (its name in M1); last_used_at is flushed from memory at most hourly (ADR-0010 §11).
tokens = Table(
    "tokens", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("name", Text, nullable=False),
    Column("secret_hash", String(64), nullable=False),
    Column("scope", String(10), nullable=False),
    Column("principal", String(100), nullable=False),
    Column("agent", Text),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("expires_at", UtcTimestamp),
    Column("revoked_at", UtcTimestamp),
    Column("last_used_at", UtcTimestamp),
    # The owner (revision 0006, ADR-0017 §8). NULL = a service token, as every token was before accounts. NO ACTION:
    # users are disabled, never deleted (SET NULL would silently make a user's token a service token).
    Column("user_id", Integer, ForeignKey("users.id")),
    UniqueConstraint("secret_hash"),
    CheckConstraint("scope IN ('read', 'write', 'admin')", name="scope"),
    Index(None, "user_id"),
)

# Keys of deleted projects, never reused (ADR-0009 A.5), so ticket keys and events' project values stay unambiguous.
retired_project_keys = Table(
    "retired_project_keys", metadata,
    Column("key", String(10), primary_key=True),
    Column("retired_at", UtcTimestamp, nullable=False),
)


# ---------------------------------------------------------------- People and notifications (revision 0005, TKT-231)

# A person is a notification recipient (a business owner), not an account. name_key = name_key(name), computed in
# Python by the repository (never SQL lower()). cursor_seq is the last events.seq the notifier handled for this
# person; NULL = not started yet (the notifier starts it at the feed's head). No FK to events (events outlive
# what they describe, and db copy keeps seqs, so the cursor stays valid through a copy).
people = Table(
    "people", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("name", Text, nullable=False),
    Column("name_key", Text, nullable=False),
    Column("telegram_chat_id", Text, nullable=False),
    Column("enabled", Boolean, nullable=False, server_default=true()),
    Column("cursor_seq", _ID64),
    Column("created_at", UtcTimestamp, nullable=False),
    UniqueConstraint("name_key"),
)

# The other names a person acts under (matched against an event's actor text). alias keeps the spelling given;
# alias_key = name_key(alias), so the primary key is the per-person case-insensitive dedupe.
person_aliases = Table(
    "person_aliases", metadata,
    Column("person_id", Integer, ForeignKey("people.id", ondelete="CASCADE"), nullable=False),
    Column("alias", Text, nullable=False),
    Column("alias_key", Text, nullable=False),
    PrimaryKeyConstraint("person_id", "alias_key"),
)

# The projects a person is business owner of. A foreign key, not the key text: deleting a project (or a person)
# removes the rows by itself, with no code in the delete paths. A worker matches an event's `project` key text
# through projects.key (unique, stored upper case). The primary key serves "projects of a person"; the index
# serves owners_of(project).
person_projects = Table(
    "person_projects", metadata,
    Column("person_id", Integer, ForeignKey("people.id", ondelete="CASCADE"), nullable=False),
    Column("project_id", Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
    PrimaryKeyConstraint("person_id", "project_id"),
    Index(None, "project_id"),
)

# What the notifier did with each event for a person. outcome is an open enum (sent | skipped_old |
# skipped_failed | skipped_own; no CHECK, §11). detail never holds a token. event_seq has no FK (events outlive
# what they describe). The repository keeps the newest 500 rows per person, pruning in the insert's write:
#   SELECT id FROM notification_log WHERE person_id = :p ORDER BY id DESC LIMIT 1 OFFSET 499   -> :cut
#   DELETE FROM notification_log WHERE person_id = :p AND id < :cut
# (id order, not created_at: whole-second timestamps tie). Both are one range on (person_id, id).
notification_log = Table(
    "notification_log", metadata,
    Column("id", _ID64, Identity(), primary_key=True),
    Column("person_id", Integer, ForeignKey("people.id", ondelete="CASCADE"), nullable=False),
    Column("event_seq", _ID64, nullable=False),
    Column("outcome", String(20), nullable=False),
    Column("detail", Text, nullable=False, server_default=_EMPTY),
    Column("created_at", UtcTimestamp, nullable=False),
    Index(None, "person_id", "id"),
)


# ---------------------------------------------------------------- Accounts (revision 0006, TKT-242, ADR-0017)

# A login. username keeps the spelling given; username_key = name_key(username), computed in Python by the repository
# (never SQL lower(): identical on both dialects). password_hash is one self-describing string ("scrypt$..." or
# "pbkdf2_sha256$..."), so the algorithm and parameters can be raised without a migration. A user is disabled
# (disabled_at), never deleted: history keeps the username as text. Not the same thing as `people` (notifications).
users = Table(
    "users", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("username", String(100), nullable=False),
    Column("username_key", String(100), nullable=False),
    Column("display_name", Text, nullable=False, server_default=_EMPTY),
    Column("password_hash", Text, nullable=False),
    Column("role", String(10), nullable=False),
    Column("must_change_password", Boolean, nullable=False, server_default=false()),
    Column("disabled_at", UtcTimestamp),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("password_changed_at", UtcTimestamp, nullable=False),
    UniqueConstraint("username_key"),
    CheckConstraint("role IN ('viewer', 'member', 'admin')", name="role"),
    CheckConstraint("username <> '' AND username_key <> ''", name="username"),
)

# Server-side login sessions. Only the SHA-256 hex of the cookie's random id is stored (token_hash). expires_at is
# the absolute lifetime; the idle timeout is last_seen_at + the setting. The probe is the unique token_hash; the
# user_id index serves "end all of a user's sessions" and the cascade. No index on the times: the prune scans a
# table of a few hundred rows.
sessions = Table(
    "sessions", metadata,
    Column("id", Integer, Identity(), primary_key=True),
    Column("token_hash", String(64), nullable=False),
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("created_at", UtcTimestamp, nullable=False),
    Column("last_seen_at", UtcTimestamp, nullable=False),
    Column("expires_at", UtcTimestamp, nullable=False),
    UniqueConstraint("token_hash"),
    Index(None, "user_id"),
)
