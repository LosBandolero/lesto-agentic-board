"""Idempotency-Key records (ADR-0009 §8, A.3; ADR-0010 §11; revision 0004).

All three run inside the write transaction, under the write lock:
- lookup(): a primary-key probe. A row whose age is >= the TTL is absent, whether or not purge() has removed it yet.
- store(): written after the response body is built, before COMMIT; it replaces an expired row with the same key
  (ON CONFLICT DO UPDATE), which only an expired row can be, since lookup() ran first under the same lock.
- purge(): at most once a minute per database (in-process clock), about PURGE_BATCH rows, oldest first. Two
  statements, both ranges of ix_idempotency_keys_created_at: the created_at of the PURGE_BATCH-th oldest expired row,
  then DELETE ... WHERE created_at <= that bound (a literal, so every planner sees a small range; rows sharing the
  bound's second go too, so a batch can be a little larger). A row-value IN (SELECT ... LIMIT 500) form was measured
  first and rejected: Postgres hash-joined it against a full scan of the table (TKT-139 plans). A full batch lets the
  next write purge again at once, so a backlog drains instead of waiting a minute per 500 rows.
"""
import threading
import time
from datetime import timedelta

from sqlalchemy import delete, select

from ..schema import idempotency_keys as ik, to_utc_second
from ._base import Repo, upsert

DEFAULT_TTL_SECONDS = 86400  # IDEMPOTENCY_TTL_SECONDS (A.3)
PURGE_BATCH = 500
PURGE_INTERVAL_SECONDS = 60

_last_purge = {}  # database url -> monotonic time of the last purge that left nothing behind
_purge_lock = threading.Lock()


def _cutoff(now, ttl):
    return to_utc_second(now) - timedelta(seconds=int(ttl))


class IdempotencyRepo(Repo):
    def lookup(self, principal, key, now, ttl=DEFAULT_TTL_SECONDS):
        """{"request_hash", "status", "body", "headers"} of a live record, else None."""
        return self.row(select(ik.c.request_hash, ik.c.status, ik.c.body, ik.c.headers)
                        .where(ik.c.principal == principal, ik.c.key == key, ik.c.created_at > _cutoff(now, ttl)))

    def store(self, principal, key, request_hash, status, body, headers, now):
        """headers: the replayable ones only ({"Location": ..., "ETag": ...})."""
        upsert(self.conn, ik, {"principal": principal, "key": key, "request_hash": request_hash, "status": status,
                               "body": body, "headers": headers, "created_at": now}, ("principal", "key"))

    def purge(self, now, ttl=DEFAULT_TTL_SECONDS, force=False, clock=time.monotonic):
        """Delete up to PURGE_BATCH expired rows; returns how many, or None when it isn't time yet."""
        db = str(self.conn.engine.url)
        with _purge_lock:
            last = _last_purge.get(db)
            if not force and last is not None and clock() - last < PURGE_INTERVAL_SECONDS:
                return None
        cutoff = _cutoff(now, ttl)
        bound = self.scalar(select(ik.c.created_at).where(ik.c.created_at <= cutoff).order_by(ik.c.created_at)
                            .offset(PURGE_BATCH - 1).limit(1))
        deleted = self.conn.execute(delete(ik).where(ik.c.created_at <= (cutoff if bound is None else bound))).rowcount
        with _purge_lock:
            if deleted >= PURGE_BATCH:
                _last_purge.pop(db, None)  # more may be waiting: the next write may purge again
            else:
                _last_purge[db] = clock()
        return deleted
