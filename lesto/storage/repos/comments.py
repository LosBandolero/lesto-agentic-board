from sqlalchemy import func, insert, select

from ..schema import comments, tickets
from ._base import Repo, read_columns, utc_text
from .history import recent_stmt


class CommentsRepo(Repo):
    def list(self, ticket_id):
        """[{"id", "author", "author_principal", "body", "created_at"}], oldest first."""
        return self.rows(select(*read_columns(comments, ("id", "author", "author_principal", "body", "created_at")))
                         .where(comments.c.ticket_id == ticket_id).order_by(comments.c.id))

    def page(self, ticket_id, after_id=None, limit=51):
        """API v1 (TKT-105): up to `limit` comments of a ticket after comment `after_id`, oldest first, with the
        principal. A keyset range of ix_comments_ticket_id_id."""
        stmt = select(*read_columns(comments, ("id", "author", "author_principal", "body", "created_at"))).where(
            comments.c.ticket_id == ticket_id)
        if after_id is not None:
            stmt = stmt.where(comments.c.id > after_id)
        return self.rows(stmt.order_by(comments.c.id).limit(limit))

    def add(self, ticket_id, author, body, ts, principal=None):
        """Returns the new comment's id. principal: who, by token (ADR-0009 §4); author stays the agent text."""
        return self.scalar(insert(comments).values(ticket_id=ticket_id, author=author, body=body, created_at=ts,
                                                   author_principal=principal).returning(comments.c.id))

    def stats(self, project_id):
        """{ticket id: (comment count, latest comment time)} for a project's tickets (TKT-29)."""
        stmt = (select(comments.c.ticket_id, func.count().label("n"),
                       utc_text(func.max(comments.c.created_at)).label("last"))
                .join_from(comments, tickets, tickets.c.id == comments.c.ticket_id)
                .where(tickets.c.project_id == project_id).group_by(comments.c.ticket_id))
        return {r["ticket_id"]: (r["n"], r["last"]) for r in self.rows(stmt)}

    def recent(self, legacy_since=False, **filters):
        """The newest comments across tickets, for the activity feed (see HistoryRepo.recent)."""
        cols = read_columns(comments, ("id", "body", "author", "author_principal", "created_at"))
        return self.rows(recent_stmt(comments, cols, comments.c.author, legacy_since=legacy_since, **filters))
