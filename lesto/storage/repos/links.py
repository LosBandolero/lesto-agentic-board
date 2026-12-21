from sqlalchemy import delete, insert, select

from ..schema import links, projects, tickets, workflows
from ._base import Repo, chunks, code_point_order, read_columns


class LinksRepo(Repo):
    """Blocked-by links between tickets, in any projects (TKT-12)."""

    def _blockers_stmt(self):
        return (select(links.c.blocked_id, projects.c.key.label("pk"), tickets.c.number.label("n"),
                       tickets.c.status.label("st"), *read_columns(workflows, ("statuses",)))
                .join_from(links, tickets, tickets.c.id == links.c.blocker_id)
                .join(projects, projects.c.id == tickets.c.project_id)
                .join(workflows, workflows.c.id == projects.c.workflow_id)
                .order_by(code_point_order(projects.c.key), tickets.c.number))

    def blockers(self, ticket_id):
        """The tickets blocking this one: [{"pk", "n", "st", "statuses"}] by key, with their workflow's
        statuses text so the caller can tell whether each is finished."""
        return [self._shape(r) for r in self.rows(self._blockers_stmt().where(links.c.blocked_id == ticket_id))]

    def blockers_of(self, ticket_ids):
        """blockers() for many tickets in one query per chunk (a board page): {ticket id: [...]}."""
        out = {}
        for part in chunks(ticket_ids):
            for r in self.rows(self._blockers_stmt().where(links.c.blocked_id.in_(part))):
                out.setdefault(r["blocked_id"], []).append(self._shape(r))
        return out

    @staticmethod
    def _shape(r):
        return {"pk": r["pk"], "n": r["n"], "st": r["st"], "statuses": r["statuses"]}

    def blocks(self, ticket_id):
        """Keys of the tickets this one blocks, by key."""
        stmt = (select(projects.c.key, tickets.c.number).join_from(links, tickets, tickets.c.id == links.c.blocked_id)
                .join(projects, projects.c.id == tickets.c.project_id).where(links.c.blocker_id == ticket_id)
                .order_by(code_point_order(projects.c.key), tickets.c.number))
        return [f"{r['key']}-{r['number']}" for r in self.rows(stmt)]

    def blocker_ids(self, ticket_id):
        return list(self.conn.execute(select(links.c.blocker_id).where(links.c.blocked_id == ticket_id)).scalars())

    def blocker_keys(self, ticket_id):
        """{blocker id: "KEY-n"} for this ticket's current blockers."""
        stmt = (select(links.c.blocker_id, projects.c.key, tickets.c.number)
                .join_from(links, tickets, tickets.c.id == links.c.blocker_id)
                .join(projects, projects.c.id == tickets.c.project_id).where(links.c.blocked_id == ticket_id))
        return {r["blocker_id"]: f"{r['key']}-{r['number']}" for r in self.rows(stmt)}

    def replace_blockers(self, ticket_id, blocker_ids, ts):
        self.conn.execute(delete(links).where(links.c.blocked_id == ticket_id))
        if blocker_ids:
            self.conn.execute(insert(links), [{"blocker_id": b, "blocked_id": ticket_id, "created_at": ts}
                                              for b in blocker_ids])
