from sqlalchemy import delete, func, insert, select, true, update

from ..schema import projects, tickets, workflow_access, workflows
from ._base import Repo, code_point_order, insert_ignore, read_columns
from .keys import name_key, workflow_name_matches, workflow_name_sort_key

# `statuses` comes back as its stored JSON text; the server parses it once per distinct text (parse_statuses).
COLUMNS = ("id", "name", "description", "statuses", "visibility", "builtin", "created_at", "updated_at")


def _select():
    return select(*read_columns(workflows, COLUMNS))


class WorkflowsRepo(Repo):
    def builtin(self):
        return self.row(_select().where(workflows.c.builtin == true()))

    def get_by_id(self, workflow_id):
        return self.row(_select().where(workflows.c.id == workflow_id))

    def get_by_name(self, name):
        return self.row(_select().where(workflow_name_matches(workflows, name)))

    def name_taken(self, name, own_id=None):
        stmt = select(workflows.c.id).where(workflow_name_matches(workflows, name))
        if own_id is not None:
            stmt = stmt.where(workflows.c.id != own_id)
        return self.scalar(stmt) is not None

    def for_project(self, project_id):
        """The workflow a project uses."""
        return self.row(_select().join_from(workflows, projects, projects.c.workflow_id == workflows.c.id)
                        .where(projects.c.id == project_id))

    def list(self):
        """Built-in first, then by name ignoring case (keys.py)."""
        rows = self.rows(_select())
        return sorted(rows, key=lambda r: (not r["builtin"], workflow_name_sort_key(r["name"])))

    def list_by_id(self):
        return self.rows(_select().order_by(workflows.c.id))

    def all_statuses(self):
        """Every workflow's statuses text, the built-in one first (later ones win on a shared id)."""
        return [r["statuses"] for r in self.rows(select(*read_columns(workflows, ("statuses",)))
                                                 .order_by(workflows.c.builtin))]

    def create(self, name, description, statuses, ts):
        """statuses: the validated list; stored as JSON."""
        return self.scalar(insert(workflows).values(name=name, name_key=name_key(name), description=description,
                                                    statuses=statuses, created_at=ts, updated_at=ts)
                           .returning(workflows.c.id))

    def update(self, workflow_id, fields):
        """fields: name, description, statuses (a list), visibility, updated_at."""
        if "name" in fields:
            fields = dict(fields, name_key=name_key(fields["name"]))
        self.conn.execute(update(workflows).where(workflows.c.id == workflow_id).values(**fields))

    def delete(self, workflow_id):
        self.conn.execute(delete(workflows).where(workflows.c.id == workflow_id))

    def usage(self, workflow_id):
        """{status id: ticket count} over the projects on this workflow."""
        stmt = (select(tickets.c.status, func.count().label("c"))
                .join_from(tickets, projects, projects.c.id == tickets.c.project_id)
                .where(projects.c.workflow_id == workflow_id).group_by(tickets.c.status))
        return {r["status"]: r["c"] for r in self.rows(stmt)}

    def access_keys(self, workflow_id):
        """Keys of the projects a 'selected' workflow is shown to."""
        stmt = (select(projects.c.key).join_from(workflow_access, projects, projects.c.id == workflow_access.c.project_id)
                .where(workflow_access.c.workflow_id == workflow_id).order_by(code_point_order(projects.c.key)))
        return list(self.conn.execute(stmt).scalars())

    def has_access(self, workflow_id, project_id):
        return self.scalar(select(workflow_access.c.workflow_id).where(
            workflow_access.c.workflow_id == workflow_id, workflow_access.c.project_id == project_id)) is not None

    def grant(self, workflow_id, project_ids):
        insert_ignore(self.conn, workflow_access, [{"workflow_id": workflow_id, "project_id": p} for p in project_ids])

    def revoke_all(self, workflow_id):
        self.conn.execute(delete(workflow_access).where(workflow_access.c.workflow_id == workflow_id))
