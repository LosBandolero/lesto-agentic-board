"""The change feed (ADR-0009 §7, §9, E3, E4; revision 0004).

append() writes an event in the caller's write transaction (the transactional outbox): it commits or rolls back with
the change, and every write takes the database-wide write lock first, so seqs become visible in commit order and a
poller never skips one. The seq always comes from the database (AUTOINCREMENT / identity); append() has no way to
pass one.

feed() serves GET /events:
- order=asc with `after` (a cursor, "now", or None for the oldest event); order=desc with `before` (None: the head)
- filters: project (ix_events_project_seq), subject (ix_events_subject_type_subject_key_seq), actor (the principal
  OR the agent, exactly: ix_events_actor_principal_seq and ix_events_actor_agent_seq, one LIMITed ordered range
  each, merged in Python), types (no index)
- the window (E4): when `types` is given, or `actor` together with project/subject (the index serves only one of
  them), one request scans at most WINDOW seqs past the cursor, so a poll for a rare type costs a bounded range,
  not the whole table. The page may then be short or
  empty while next_cursor still moves on: event cursors are filter-independent, so skipping non-matching events is
  legal, and has_more says whether the client should ask again now.
- has_more: true when the page stopped at `limit`, or at the window's bound before the head (asc) or before the
  oldest event (desc); false when the head (asc) or the start (desc) was reached
- a cursor from another epoch, or with a seq above the head, is CursorExpired (410); a malformed one InvalidCursor
"""
import logging
import threading

from sqlalchemy import func, insert, or_, select

from ..cursor import CursorExpired, event_id, parse_event_id
from ..schema import events
from ._base import Repo, utc_text

WINDOW = 10_000  # seqs scanned per request when an unindexed filter (type, actor) is given (E4)
WINDOW_LOG_EVERY = 100  # log a line every this many window-bounded pages (Rafael: "log when it is hit often")

log = logging.getLogger("lesto.storage.events")
_window_hits = 0
_window_lock = threading.Lock()


def window_hits():
    return _window_hits


def _note_window_hit():
    global _window_hits
    with _window_lock:
        _window_hits += 1
        hits = _window_hits
    if hits % WINDOW_LOG_EVERY == 0:
        log.warning("events: %d feed pages stopped at the %d-seq window of an unindexed filter (type/actor)",
                    hits, WINDOW)


COLUMNS = (events.c.seq, events.c.type, utc_text(events.c.occurred_at).label("occurred_at"), events.c.project,
           events.c.subject_type, events.c.subject_key, events.c.actor_principal, events.c.actor_agent,
           events.c.request_id, events.c.data)


def _envelope(epoch, r):
    """The ADR-0009 §9 envelope."""
    return {"id": event_id(epoch, r["seq"]), "type": r["type"], "occurred_at": r["occurred_at"],
            "project": r["project"], "subject": {"type": r["subject_type"], "key": r["subject_key"]},
            "actor": {"principal": r["actor_principal"], "agent": r["actor_agent"]},
            "request_id": r["request_id"], "data": r["data"]}


class EventsRepo(Repo):
    def append(self, type, subject_type, subject_key, data, request_id, occurred_at, project=None,
               actor_principal=None, actor_agent=None):
        """Add one event in this write transaction; returns its seq. Events of one request get consecutive seqs."""
        return self.scalar(insert(events).values(
            type=type, occurred_at=occurred_at, project=project, subject_type=subject_type, subject_key=subject_key,
            actor_principal=actor_principal, actor_agent=actor_agent, request_id=request_id, data=data)
            .returning(events.c.seq))

    def head(self):
        """The newest seq, 0 for an empty feed (the PK's last entry on both dialects)."""
        return self.scalar(select(func.max(events.c.seq))) or 0

    def head_cursor(self, epoch=None):
        return event_id(epoch or self.repos.meta.epoch(), self.head())

    def _checked(self, token, epoch, head):
        cursor_epoch, seq = parse_event_id(token)
        if cursor_epoch != epoch or seq > head:
            raise CursorExpired("the cursor is from before a restore, or past the head; resync from after=now")
        return seq

    def feed(self, after=None, before=None, order="asc", project=None, types=(), subject=None, actor=None,
             limit=50, epoch=None):
        """{"items": [envelopes], "next_cursor": id or None, "has_more": bool}. subject: (type, key). actor matches
        the principal OR the agent, exactly. The handler validates the order/after/before combination (§7)."""
        epoch = epoch or self.repos.meta.epoch()
        head = self.head()
        if order == "asc" and after == "now":
            return {"items": [], "next_cursor": event_id(epoch, head), "has_more": False}
        types = sorted(set(types or ()))
        indexed = [events.c.project == project] if project is not None else []
        if subject is not None:
            indexed += [events.c.subject_type == subject[0], events.c.subject_key == subject[1]]
        # The window bounds a filter no index serves: types always; actor when project or subject already picked
        # the index. actor alone is served by its two indexes, one ordered range each, merged (no window).
        windowed = bool(types) or (actor is not None and bool(indexed))
        residual = []
        if types:
            residual.append(events.c.type == types[0] if len(types) == 1 else events.c.type.in_(types))
        if actor is not None and windowed:
            residual.append(or_(events.c.actor_principal == actor, events.c.actor_agent == actor))
        arms = ([[events.c.actor_principal == actor], [events.c.actor_agent == actor]]
                if actor is not None and not windowed else [[]])

        if order == "asc":
            start = 0 if after is None else self._checked(after, epoch, head)
            upper = min(head, start + WINDOW) if windowed else head
            rows = self._merged(arms, indexed + residual + [events.c.seq > start, events.c.seq <= upper],
                                False, limit + 1)
            if len(rows) > limit:
                rows = rows[:limit]
                return self._page(epoch, rows, rows[-1]["seq"], True)
            if windowed and upper < head:
                _note_window_hit()
            return self._page(epoch, rows, upper, upper < head)

        end = head + 1 if before is None else self._checked(before, epoch, head)
        lower = max(0, end - 1 - WINDOW) if windowed else 0
        rows = self._merged(arms, indexed + residual + [events.c.seq < end, events.c.seq > lower], True, limit + 1)
        if len(rows) > limit:
            rows = rows[:limit]
            return self._page(epoch, rows, rows[-1]["seq"], True)
        if lower > 0:
            _note_window_hit()
            return self._page(epoch, rows, lower + 1, True)
        return self._page(epoch, rows, None, False)

    def _merged(self, arms, where, descending, n):
        """The first n rows in seq order of the union of the arms (each an extra WHERE), one LIMITed index range per
        arm; an event matching two arms (principal and agent both equal to actor) appears once."""
        order = events.c.seq.desc() if descending else events.c.seq
        found = {}
        for arm in arms:
            for r in self.rows(select(*COLUMNS).where(*where, *arm).order_by(order).limit(n)):
                found[r["seq"]] = r
        return [found[k] for k in sorted(found, reverse=descending)][:n]

    @staticmethod
    def _page(epoch, rows, next_seq, has_more):
        return {"items": [_envelope(epoch, r) for r in rows],
                "next_cursor": None if next_seq is None else event_id(epoch, next_seq), "has_more": has_more}
