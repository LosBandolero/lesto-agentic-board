from sqlalchemy import Text, insert, literal, select

from ..schema import history, projects, tickets, to_utc_second
from ._base import Repo, read_columns, utc_text
from .keys import project_key_matches


def _after(column, since, legacy_since=False):
    """column > since. A timestamp is bound through the column's type (normalised to whole-second UTC, ADR-0010
    §3); anything else raises ValueError (TypeError for a non-string), which the v1 API reports as
    400 validation_failed (TKT-105). Only with legacy_since=True, which the frozen legacy /api/activity alone
    passes (TKT-145), is text that isn't a timestamp compared as text, as the legacy /api always did: with the
    stored text form (utc_text), so it means the same on Postgres (TKT-138)."""
    try:
        to_utc_second(since)
    except (ValueError, TypeError):
        if not legacy_since:
            raise
        return utc_text(column) > literal(str(since), Text)
    return column > since


class HistoryRepo(Repo):
    def list(self, ticket_id):
        """[{"field", "old_value", "new_value", "actor", "actor_principal", "created_at"}], oldest first."""
        cols = read_columns(history, ("field", "old_value", "new_value", "actor", "actor_principal", "created_at"))
        return self.rows(select(*cols).where(history.c.ticket_id == ticket_id).order_by(history.c.id))

    def page(self, ticket_id, after_id=None, limit=51):
        """API v1 (TKT-105): up to `limit` history rows of a ticket after row `after_id`, oldest first, with the
        principal. A keyset range of ix_history_ticket_id_id."""
        cols = read_columns(history, ("id", "field", "old_value", "new_value", "actor", "actor_principal",
                                      "created_at"))
        stmt = select(*cols).where(history.c.ticket_id == ticket_id)
        if after_id is not None:
            stmt = stmt.where(history.c.id > after_id)
        return self.rows(stmt.order_by(history.c.id).limit(limit))

    def add(self, ticket_id, field, old, new, actor, ts, principal=None):
        self.add_many([(ticket_id, field, old, new, actor, ts)], principal)

    def add_many(self, entries, principal=None):
        """entries: (ticket_id, field, old_value, new_value, actor, created_at) tuples, in order. principal: who,
        by token, for all of them (ADR-0009 §4); actor stays the agent text."""
        if entries:
            keys = ("ticket_id", "field", "old_value", "new_value", "actor", "created_at")
            self.conn.execute(insert(history), [dict(zip(keys, e), actor_principal=principal) for e in entries])

    def recent(self, legacy_since=False, **filters):
        """The newest history rows across tickets (the activity feed, TKT-24), with ticket number, title, type
        and project key. Filters: project (key), since (time), actor, limit. legacy_since: see _after."""
        cols = read_columns(history, ("id", "field", "old_value", "new_value", "actor", "actor_principal",
                                      "created_at"))
        return self.rows(recent_stmt(history, cols, history.c.actor, legacy_since=legacy_since, **filters))


def recent_stmt(table, cols, author, project=None, since=None, actor=None, limit=50, legacy_since=False):
    """Newest rows of history or comments, joined to their ticket and project (the activity feed)."""
    stmt = (select(*cols, tickets.c.number, tickets.c.title, tickets.c.type, projects.c.key.label("pkey"))
            .join_from(table, tickets, tickets.c.id == table.c.ticket_id)
            .join(projects, projects.c.id == tickets.c.project_id))
    if project is not None:
        stmt = stmt.where(project_key_matches(projects.c.key, project))
    if since is not None:
        stmt = stmt.where(_after(table.c.created_at, since, legacy_since))
    if actor is not None:
        stmt = stmt.where(author == actor)
    return stmt.order_by(table.c.id.desc()).limit(limit)
