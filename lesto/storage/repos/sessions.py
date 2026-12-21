"""Login sessions (TKT-242; revision 0006; ADR-0017 §4). Storage only; the cookie, timeouts and policy are TKT-243.

Only the SHA-256 hex of the cookie's random id is stored (token_hash), the tokens.secret_hash pattern, so a copy of
the database cannot be replayed. by_hash_with_user() is the per-request probe: one join, never cached, so logout, a
password change, disabling a user and a role change apply to the next request; the caller checks expires_at, the
idle timeout (last_seen_at) and disabled_at. last_seen_at is not written per request: LastSeenBuffer collects
(session id -> latest use) in memory and the server flushes it inside a write it is doing anyway (flush_last_seen,
forward only), like tokens' last_used_at.
"""
import threading
import time

from sqlalchemy import bindparam, delete, insert, or_, select, update

from ..schema import TIMESTAMP_FORMAT, sessions, to_utc_second, users
from ._base import Repo, utc_text

FLUSH_INTERVAL_SECONDS = 300


class SessionsRepo(Repo):
    def create(self, token_hash, user_id, now, expires_at):
        """The new session's id (last_seen_at starts at `now`)."""
        return self.scalar(insert(sessions).values(token_hash=token_hash, user_id=user_id, created_at=now,
                                                   last_seen_at=now, expires_at=expires_at).returning(sessions.c.id))

    def by_hash_with_user(self, token_hash):
        """The session and its user, or None: {id, user_id, created_at, last_seen_at, expires_at, username,
        display_name, role, must_change_password, user_disabled_at}, timestamps as stored text."""
        return self.row(
            select(sessions.c.id, sessions.c.user_id, utc_text(sessions.c.created_at).label("created_at"),
                   utc_text(sessions.c.last_seen_at).label("last_seen_at"),
                   utc_text(sessions.c.expires_at).label("expires_at"), users.c.username, users.c.display_name,
                   users.c.role, users.c.must_change_password, utc_text(users.c.disabled_at).label("user_disabled_at"))
            .select_from(sessions.join(users, users.c.id == sessions.c.user_id))
            .where(sessions.c.token_hash == token_hash))

    def delete_by_hash(self, token_hash):
        """Logout. True if the session existed."""
        return self.conn.execute(delete(sessions).where(sessions.c.token_hash == token_hash)).rowcount == 1

    def delete_for_user(self, user_id, except_id=None):
        """End all of a user's sessions (a password change, disabling), optionally keeping one. The count."""
        stmt = delete(sessions).where(sessions.c.user_id == user_id)
        if except_id is not None:
            stmt = stmt.where(sessions.c.id != except_id)
        return self.conn.execute(stmt).rowcount

    def delete_all(self):
        """Every session (wherever the feed's epoch is rotated: restore, db copy; ADR-0017 amendment). The count."""
        return self.conn.execute(delete(sessions)).rowcount

    def prune(self, now, idle_cutoff):
        """Remove sessions past their absolute expiry, or idle since before idle_cutoff. The count."""
        return self.conn.execute(delete(sessions).where(
            or_(sessions.c.expires_at < to_utc_second(now), sessions.c.last_seen_at < to_utc_second(idle_cutoff)))
        ).rowcount

    def flush_last_seen(self, seen):
        """seen: {session id: time of its latest use}. One executemany; never moves last_seen_at backwards."""
        if not seen:
            return
        stmt = (update(sessions).where(sessions.c.id == bindparam("b_id"), sessions.c.last_seen_at < bindparam("b_at"))
                .values(last_seen_at=bindparam("b_at")))
        self.conn.execute(stmt, [{"b_id": i, "b_at": to_utc_second(at)} for i, at in seen.items()])


class LastSeenBuffer:
    """Session uses kept in memory between flushes (thread-safe); same shape as tokens.LastUsedBuffer."""

    def __init__(self, interval=FLUSH_INTERVAL_SECONDS, clock=time.monotonic):
        self.interval, self.clock = interval, clock
        self._seen, self._lock, self._last = {}, threading.Lock(), clock()

    def note(self, session_id, at):
        at = to_utc_second(at)
        with self._lock:
            if session_id not in self._seen or self._seen[session_id] < at:
                self._seen[session_id] = at

    def take_if_due(self, force=False):
        with self._lock:
            if not self._seen or (not force and self.clock() - self._last < self.interval):
                return None
            seen, self._seen, self._last = self._seen, {}, self.clock()
            return seen

    def pending(self):
        with self._lock:
            return {i: at.strftime(TIMESTAMP_FORMAT) for i, at in self._seen.items()}

    def restore(self, seen):
        for session_id, at in seen.items():
            self.note(session_id, at)
