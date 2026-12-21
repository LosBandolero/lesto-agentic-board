from datetime import datetime, timezone

from sqlalchemy import delete, insert, select, update

from ..schema import projects, retired_project_keys
from ._base import Repo, code_point_order, insert_ignore, read_columns
from .keys import ascii_upper, project_key_matches

# The columns the legacy API shows (next_number is dropped by the serializer), in today's order.
COLUMNS = ("id", "key", "name", "description", "path", "next_number", "archived", "created_at", "updated_at",
           "workflow_id")


def _select():
    return select(*read_columns(projects, COLUMNS))


class ProjectsRepo(Repo):
    def get_by_key(self, key):
        """A project by key, ignoring case; None if there is none."""
        return self.row(_select().where(project_key_matches(projects.c.key, key)))

    def key_exists(self, key):
        """Is this exact key taken (keys are stored upper case)?"""
        return self.scalar(select(projects.c.id).where(projects.c.key == key)) is not None

    def get_by_id(self, project_id):
        return self.row(_select().where(projects.c.id == project_id))

    def list(self, include_archived=False):
        stmt = _select()
        if not include_archived:
            stmt = stmt.where(projects.c.archived == False)  # noqa: E712 -- a SQL comparison
        return self.rows(stmt.order_by(code_point_order(projects.c.name)))

    def list_by_key(self):
        return self.rows(_select().order_by(code_point_order(projects.c.key)))

    def using_workflow(self, workflow_id):
        return self.rows(_select().where(projects.c.workflow_id == workflow_id))

    def keys_using_workflow(self, workflow_id):
        """Keys of the projects on this workflow, archived ones included."""
        return list(self.conn.execute(select(projects.c.key).where(projects.c.workflow_id == workflow_id)
                                      .order_by(code_point_order(projects.c.key))).scalars())

    def create(self, key, name, description, path, ts, workflow_id):
        return self.scalar(insert(projects).values(key=key, name=name, description=description, path=path,
                                                   created_at=ts, updated_at=ts, workflow_id=workflow_id)
                           .returning(projects.c.id))

    def update(self, project_id, fields):
        """fields: name, description, path, archived (bool), workflow_id, updated_at."""
        self.conn.execute(update(projects).where(projects.c.id == project_id).values(**fields))

    def touch(self, project_id, ts):
        self.update(project_id, {"updated_at": ts})

    def take_number(self, project_id, ts):
        """Hand out the next ticket number (the caller read it from the project row, under the write lock)."""
        self.conn.execute(update(projects).where(projects.c.id == project_id)
                          .values(next_number=projects.c.next_number + 1, updated_at=ts))

    def delete(self, project_id, ts=None):
        """Delete the project (its tickets cascade) and retire its key in the same transaction: a deleted key is
        never reused (ADR-0009 A.5), so ticket keys and the events' project values stay unambiguous."""
        key = self.scalar(select(projects.c.key).where(projects.c.id == project_id))
        if key is not None:
            insert_ignore(self.conn, retired_project_keys,
                          [{"key": key, "retired_at": ts or datetime.now(timezone.utc)}])
        self.conn.execute(delete(projects).where(projects.c.id == project_id))

    def retired_keys(self):
        """Every retired key, in code point order (the v1 export, TKT-104)."""
        return list(self.conn.execute(select(retired_project_keys.c.key)
                                      .order_by(code_point_order(retired_project_keys.c.key))).scalars())

    def is_retired(self, key):
        """Was this key (any case) a deleted project's? The v1 create answers 409 already_exists, detail retired."""
        return self.scalar(select(retired_project_keys.c.key).where(
            retired_project_keys.c.key == ascii_upper(key))) is not None
