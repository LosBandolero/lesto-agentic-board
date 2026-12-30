"""API tokens (ADR-0009 §4, A.1; TKT-84; revision 0004).

Only a SHA-256 hex of the secret is stored (secret_hash, unique); by_hash() is that index's probe and runs on every
authenticated request, so revocation and expiry are checked against the row just read, never a cache. list()
never returns the hash.

last_used_at is not written per request: LastUsedBuffer collects (token id -> latest use) in memory, and the server
flushes it at most hourly (ADR-0010 §11) with flush_last_used(), inside a write transaction it is doing anyway.
The UPDATE only ever moves a value forwards.
"""
import threading
import time

from sqlalchemy import bindparam, delete, insert, or_, select, update

from ..schema import TIMESTAMP_FORMAT, name_key, tokens, to_utc_second, users
from ._base import Repo, read_columns, utc_text

PUBLIC = ("id", "name", "scope", "principal", "agent", "created_at", "expires_at", "revoked_at", "last_used_at")
FLUSH_INTERVAL_SECONDS = 3600


class TokensRepo(Repo):
    def create(self, name, secret_hash, scope, principal, created_at, expires_at=None, agent=None, user_id=None):
        """user_id: the owning user (revision 0006, ADR-0017 §8); None = a service token."""
        return self.scalar(insert(tokens).values(name=name, secret_hash=secret_hash, scope=scope, principal=principal,
                                                 agent=agent, created_at=created_at, expires_at=expires_at,
                                                 user_id=user_id)
                           .returning(tokens.c.id))

    def by_hash_with_owner(self, secret_hash):
        """by_hash() plus user_id and the owner's username, role and disabled_at (all None for a service token),
        in the same one query (LEFT JOIN users on its primary key). Read on every request, never cached."""
        return self.row(select(*read_columns(tokens, PUBLIC), tokens.c.user_id, users.c.username.label("owner_username"),
                               users.c.role.label("owner_role"),
                               utc_text(users.c.disabled_at).label("owner_disabled_at"))
                        .select_from(tokens.outerjoin(users, users.c.id == tokens.c.user_id))
                        .where(tokens.c.secret_hash == secret_hash))

    def list_for_user(self, user_id):
        """A user's tokens (public columns plus user_id), by id."""
        return self.rows(select(*read_columns(tokens, PUBLIC), tokens.c.user_id).where(tokens.c.user_id == user_id)
                         .order_by(tokens.c.id))

    def prune_dead(self, user_id, at, keep):
        """Delete this user's dead tokens (revoked, or expired at `at`) except the newest `keep` of them by id;
        returns how many went (TKT-326). Run in the write transaction that creates a token, so a user's rows stay
        bounded by the live cap plus `keep`. A service token (user_id None) is never deleted.

        Two statements on the user_id index, no id list: the id of the (keep+1)th newest dead row, then a DELETE
        of the dead rows up to it. The first stops after keep+1 dead rows; the second visits the rows it deletes
        and the user's live ones that are older. With keep >= 1 a deleted row always has a newer one, so the
        table's highest id is never freed (SQLite would give it out again) and the id in an old event stays that
        token's alone."""
        if user_id is None:
            return 0
        dead = (tokens.c.user_id == user_id,
                or_(tokens.c.revoked_at.is_not(None), tokens.c.expires_at <= to_utc_second(at)))
        cutoff = self.scalar(select(tokens.c.id).where(*dead).order_by(tokens.c.id.desc()).limit(1).offset(keep))
        if cutoff is None:
            return 0
        return self.conn.execute(delete(tokens).where(*dead, tokens.c.id <= cutoff)).rowcount

    def service_principal_exists(self, principal_key):
        """True if a service token (no user) has this principal, compared with name_key() on both sides: the
        username check of ADR-0017's amendment. Run inside the same write transaction as the user insert."""
        return any(name_key(p) == principal_key for p in
                   self.conn.execute(select(tokens.c.principal).where(tokens.c.user_id.is_(None)).distinct()).scalars())

    def by_hash(self, secret_hash):
        """The token with this secret hash (timestamps as stored text), or None. The caller checks revoked_at and
        expires_at."""
        return self.row(select(*read_columns(tokens, PUBLIC)).where(tokens.c.secret_hash == secret_hash))

    def list(self):
        """Every token by id: the public columns plus user_id (None = a service token), which callers keep out of
        what they return (TKT-320)."""
        return self.rows(select(*read_columns(tokens, PUBLIC), tokens.c.user_id).order_by(tokens.c.id))

    def revoke(self, token_id, at):
        """True if the token existed and was live."""
        return self.conn.execute(update(tokens).where(tokens.c.id == token_id, tokens.c.revoked_at.is_(None))
                                 .values(revoked_at=at)).rowcount == 1

    def flush_last_used(self, seen):
        """seen: {token id: time of its latest use}. One executemany; never moves last_used_at backwards."""
        if not seen:
            return
        stmt = (update(tokens).where(tokens.c.id == bindparam("b_id"),
                                     or_(tokens.c.last_used_at.is_(None), tokens.c.last_used_at < bindparam("b_at")))
                .values(last_used_at=bindparam("b_at")))
        self.conn.execute(stmt, [{"b_id": i, "b_at": to_utc_second(at)} for i, at in seen.items()])


class LastUsedBuffer:
    """Token uses kept in memory between flushes (thread-safe)."""

    def __init__(self, interval=FLUSH_INTERVAL_SECONDS, clock=time.monotonic):
        self.interval, self.clock = interval, clock
        self._seen, self._lock, self._last = {}, threading.Lock(), clock()

    def note(self, token_id, at):
        at = to_utc_second(at)
        with self._lock:
            if token_id not in self._seen or self._seen[token_id] < at:
                self._seen[token_id] = at

    def take_if_due(self, force=False):
        """The pending uses, cleared, if a flush is due (or forced); else None. Put them back with restore() if the
        write that was to flush them fails."""
        with self._lock:
            if not self._seen or (not force and self.clock() - self._last < self.interval):
                return None
            seen, self._seen, self._last = self._seen, {}, self.clock()
            return seen

    def pending(self):
        """{token id: latest unflushed use} as stored text (YYYY-MM-DDTHH:MM:SSZ), without clearing anything: so
        GET /tokens can show a use the hourly flush hasn't written yet."""
        with self._lock:
            return {i: at.strftime(TIMESTAMP_FORMAT) for i, at in self._seen.items()}

    def restore(self, seen):
        for token_id, at in seen.items():
            self.note(token_id, at)
