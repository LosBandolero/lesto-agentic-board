"""The instance's meta rows (revision 0004; ADR-0009 A.4, ADR-0010 §11): epoch, instance_id, revision.

- epoch: 8 hex. Part of every event id; rotate_epoch() is called by every path that can roll data back
  (auto-restore, bin/restore, db copy, import), in the transaction that follows the restore, before serving.
- instance_id: 32 hex, set once by 0004; kept by db copy (the same instance on another backend).
- revision: a counter bumped by every write transaction, position-only drags included. With the epoch it is the
  ETag of cheap polls: the server keeps (epoch, revision) in memory, so an If-None-Match needs no query.
  The new value is computed in Python under the write lock (never SQL arithmetic on a text column).
"""
import secrets

from sqlalchemy import select, update

from ..schema import meta
from ._base import Repo


class MetaRepo(Repo):
    def _get(self, key):
        return self.scalar(select(meta.c.value).where(meta.c.key == key))

    def _set(self, key, value):
        if self.conn.execute(update(meta).where(meta.c.key == key).values(value=str(value))).rowcount != 1:
            raise RuntimeError(f"meta row {key!r} is missing")

    def all(self):
        return dict(self.conn.execute(select(meta.c.key, meta.c.value)).all())

    def epoch(self):
        return self._get("epoch")

    def instance_id(self):
        return self._get("instance_id")

    def revision(self):
        return int(self._get("revision"))

    def set_revision(self, value):
        self._set("revision", int(value))

    def bump_revision(self):
        """revision + 1, for a write transaction that doesn't track it in memory. Returns the new value."""
        value = self.revision() + 1
        self.set_revision(value)
        return value

    def rotate_epoch(self):
        """A new epoch, never the current one. Returns it."""
        old = self.epoch()
        new = old
        while new == old:
            new = secrets.token_hex(4)
        self._set("epoch", new)
        return new
