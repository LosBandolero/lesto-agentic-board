from sqlalchemy import delete, func, literal_column, select

from ..schema import releases, tickets
from ._base import Repo, insert_ignore, read_columns

# ix_tickets_project_id_release_name's predicate, release_name <> '', for a WHERE to repeat literally (neither
# planner infers it from release_name = :name). The '' is SQL text, never a bound value: Postgres plans a statement
# psycopg has prepared (from its 6th run on a connection) generically, and a generic plan can't prove that a
# parameter is '' (TKT-181, TKT-182). PagesRepo's ?release= filter uses it too.
HAS_RELEASE = tickets.c.release_name != literal_column("''")


class ReleasesRepo(Repo):
    def register(self, project_id, name, created_by, created_at, principal=None):
        """Register a release name the first time it is used; an existing one keeps its time and author."""
        insert_ignore(self.conn, releases, [{"project_id": project_id, "name": name, "created_by": created_by,
                                             "created_at": created_at, "created_by_principal": principal}])

    def exists(self, project_id, name):
        return self.scalar(select(releases.c.id).where(releases.c.project_id == project_id,
                                                       releases.c.name == name)) is not None

    def in_use(self, project_id, name):
        """True when any ticket of the project carries this release, in ANY status (TKT-181: unlike list()'s
        count, which only counts the released status). Exact, case-sensitive match. One probe of the partial index
        ix_tickets_project_id_release_name, whose predicate (release_name <> '') is repeated literally: neither
        planner infers it from a bound value. The '' is SQL text, not a parameter, so Postgres can prove the index
        applies in a generic plan too (psycopg prepares a statement after 5 runs). It also makes in_use(pid, "")
        False, as "" means "no release".
        SELECT 1, not *, so SQLite reads the index alone (COVERING INDEX), never the table row."""
        probe = (select(literal_column("1")).select_from(tickets)
                 .where(tickets.c.project_id == project_id, tickets.c.release_name == name, HAS_RELEASE)
                 .exists())
        return bool(self.scalar(select(probe)))

    def delete(self, project_id, name):
        """Delete the release row of this exact (case-sensitive) name; the number of rows deleted (0 or 1, by the
        unique (project_id, name)). It does not check in_use(): the caller does both in one Store.write, so no
        ticket can take the name between the check and the delete (BEGIN IMMEDIATE / the write advisory lock)."""
        return self.conn.execute(delete(releases).where(releases.c.project_id == project_id,
                                                        releases.c.name == name)).rowcount

    def list(self, project_id, released_status):
        """[{"name", "created_at", "created_by", "count"}], newest first; count = tickets of that release that are
        in `released_status`."""
        count = (select(func.count()).select_from(tickets)
                 .where(tickets.c.project_id == releases.c.project_id, tickets.c.release_name == releases.c.name,
                        tickets.c.status == released_status)
                 .scalar_subquery().label("count"))
        name, created_at, created_by = read_columns(releases, ("name", "created_at", "created_by"))
        stmt = (select(name, created_at, created_by, count).where(releases.c.project_id == project_id)
                .order_by(releases.c.created_at.desc(), releases.c.id.desc()))
        return self.rows(stmt)

    def list_v1(self, project_id, released_status):
        """list() plus the id (the newest-first tiebreak of the v1 cursor) and the principal (TKT-105)."""
        count = (select(func.count()).select_from(tickets)
                 .where(tickets.c.project_id == releases.c.project_id, tickets.c.release_name == releases.c.name,
                        tickets.c.status == released_status)
                 .scalar_subquery().label("count"))
        cols = read_columns(releases, ("id", "name", "created_at", "created_by", "created_by_principal"))
        stmt = (select(*cols, count).where(releases.c.project_id == project_id)
                .order_by(releases.c.created_at.desc(), releases.c.id.desc()))
        return self.rows(stmt)
