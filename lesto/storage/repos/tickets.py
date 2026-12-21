from sqlalchemy import delete, func, insert, or_, select, update

from ..schema import projects, tickets
from . import labels as label_store
from ._base import Repo, chunks, code_point_order, contains, read_columns, utc_text

# The columns the legacy API shows, in their pre-0002 order; `labels` is the label list's stored JSON text, filled
# in from ticket_labels (labels.py). status_since is not among them: the handlers add it where the API shows it.
COLUMNS = ("id", "project_id", "number", "title", "description", "status", "type", "priority", "assignee",
           "labels", "parent_id", "position", "created_by", "created_at", "updated_at", "release_name")


def _select():
    cols = [label_store.column().label("labels") if n == "labels" else read_columns(tickets, (n,))[0]
            for n in COLUMNS]
    return select(*cols)


class TicketsRepo(Repo):
    def _tickets(self, stmt):
        """Ticket rows from _select(), with their labels filled in (one query for the lot)."""
        return self.repos.labels.fill(self.rows(stmt))

    def _ticket(self, stmt):
        rows = self._tickets(stmt.limit(1))
        return rows[0] if rows else None

    def get(self, project_id, number):
        return self._ticket(_select().where(tickets.c.project_id == project_id, tickets.c.number == number))

    def get_by_id(self, ticket_id):
        return self._ticket(_select().where(tickets.c.id == ticket_id))

    def list(self, project_id, statuses=None, type=None, priority=None, assignee=None, labels=(), q=None):
        """A project's tickets by position then number. `labels`: all must match, ignoring case. `q`: a
        substring of the title or description, ignoring case; % and _ in it are literal (_base.contains)."""
        stmt = _select().where(tickets.c.project_id == project_id)
        if statuses is not None:
            stmt = stmt.where(tickets.c.status.in_(statuses))
        for col, value in ((tickets.c.type, type), (tickets.c.priority, priority), (tickets.c.assignee, assignee)):
            if value is not None:
                stmt = stmt.where(col == value)
        if q is not None:
            stmt = stmt.where(or_(contains(self.conn, tickets.c.title, q),
                                  contains(self.conn, tickets.c.description, q)))
        stmt = stmt.where(*label_store.matches_all(tickets.c.id, labels))
        return self._tickets(stmt.order_by(tickets.c.position, tickets.c.number))

    def list_by_number(self, project_id):
        return self._tickets(_select().where(tickets.c.project_id == project_id).order_by(tickets.c.number))

    def in_status(self, project_id, status):
        """Tickets in one status, in board order."""
        return self._tickets(_select().where(tickets.c.project_id == project_id, tickets.c.status == status)
                             .order_by(tickets.c.position, tickets.c.number))

    def status_counts(self, project_id):
        """[(status, count)] for a project, by status in code point order."""
        stmt = (select(tickets.c.status, func.count().label("c")).where(tickets.c.project_id == project_id)
                .group_by(tickets.c.status).order_by(code_point_order(tickets.c.status)))
        return [(r["status"], r["c"]) for r in self.rows(stmt)]

    def end_position(self, project_id, status):
        """The position after the last card of a column."""
        m = self.scalar(select(func.max(tickets.c.position)).where(tickets.c.project_id == project_id,
                                                                   tickets.c.status == status))
        return (m or 0) + 1

    def numbers(self, ids):
        """{ticket id: number}."""
        out = {}
        for part in chunks(set(ids)):
            out.update({r["id"]: r["number"] for r in self.rows(
                select(tickets.c.id, tickets.c.number).where(tickets.c.id.in_(part)))})
        return out

    def keys(self, ids):
        """{ticket id: "KEY-n"}."""
        out = {}
        for part in chunks(set(ids)):
            stmt = (select(tickets.c.id, tickets.c.number, projects.c.key)
                    .join_from(tickets, projects, projects.c.id == tickets.c.project_id).where(tickets.c.id.in_(part)))
            out.update({r["id"]: f"{r['key']}-{r['number']}" for r in self.rows(stmt)})
        return out

    def children_numbers(self, ticket_id):
        return list(self.conn.execute(select(tickets.c.number).where(tickets.c.parent_id == ticket_id)
                                      .order_by(tickets.c.number)).scalars())

    def status_since(self, project_id):
        """{ticket id: when it entered its current status}, as stored: tickets.status_since, set with every status
        change and backfilled from history by revision 0002 (ADR-0010 §11, decision 7)."""
        stmt = select(tickets.c.id, utc_text(tickets.c.status_since).label("at")).where(
            tickets.c.project_id == project_id)
        return {r["id"]: r["at"] for r in self.conn.execute(stmt).mappings()}

    def create(self, project_id, number, title, description, status, type, priority, assignee, labels, parent_id,
               position, created_by, ts, created_by_principal=None):
        """labels: the stored form (labels.encode). Returns the new id. created_by_principal: who, by token
        (ADR-0009 §4); created_by stays the agent text."""
        tid = self.scalar(insert(tickets).values(
            project_id=project_id, number=number, title=title, description=description, status=status, type=type,
            priority=priority, assignee=assignee, parent_id=parent_id, position=position, created_by=created_by,
            created_at=ts, updated_at=ts, status_since=ts, created_by_principal=created_by_principal)
            .returning(tickets.c.id))
        self.repos.labels.replace(tid, labels)
        return tid

    def update(self, ticket_id, fields):
        """fields: any ticket columns; `labels` in the stored form. A status change sets status_since to the
        change's updated_at, in the same statement."""
        fields = dict(fields)
        if "status" in fields:
            fields.setdefault("status_since", fields["updated_at"])
        if "labels" in fields:
            self.repos.labels.replace(ticket_id, fields.pop("labels"))
        if fields:
            self.conn.execute(update(tickets).where(tickets.c.id == ticket_id).values(**fields))

    def touch(self, ticket_id, ts):
        self.update(ticket_id, {"updated_at": ts})

    def delete(self, ticket_id):
        self.conn.execute(delete(tickets).where(tickets.c.id == ticket_id))
