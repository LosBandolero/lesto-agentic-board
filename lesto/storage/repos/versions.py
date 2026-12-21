"""Resource versions (ADR-0009 §8, A.5; revision 0004): projects, workflows and tickets carry `version`, which goes
up with every change to their v1 representation (A.5 says which writes; position-only drags never do).

bump(..., expected=v) is If-Match (M2): UPDATE ... SET version = version + 1 WHERE id = :id AND version = :v, so the
check and the bump are one statement; False means 412 (or 404, if the row is gone: the caller already looked it up
at A.1 step 13).
"""
from sqlalchemy import select, update

from ..schema import projects, tickets, workflows
from ._base import Repo, chunks

TABLES = {"projects": projects, "workflows": workflows, "tickets": tickets}


class VersionsRepo(Repo):
    def get(self, table, row_id):
        t = TABLES[table]
        return self.scalar(select(t.c.version).where(t.c.id == row_id))

    def of(self, table, row_ids):
        """{id: version} for many rows in one statement per chunk (a page of projects or workflows)."""
        t, out = TABLES[table], {}
        for part in chunks(set(row_ids)):
            out.update({r.id: r.version for r in self.conn.execute(select(t.c.id, t.c.version)
                                                                   .where(t.c.id.in_(part)))})
        return out

    def bump(self, table, row_id, expected=None):
        """version + 1; with `expected`, only if the version is still that. True if a row was bumped."""
        t = TABLES[table]
        stmt = update(t).where(t.c.id == row_id)
        if expected is not None:
            stmt = stmt.where(t.c.version == int(expected))
        return self.conn.execute(stmt.values(version=t.c.version + 1)).rowcount == 1

    def bump_many(self, table, row_ids):
        """The bulk paths (release, label rename, workflow remap): returns the rows bumped."""
        t, n = TABLES[table], 0
        for part in chunks(set(row_ids)):
            n += self.conn.execute(update(t).where(t.c.id.in_(part)).values(version=t.c.version + 1)).rowcount
        return n
