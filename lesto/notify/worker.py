"""The delivery worker (TKT-231): reads the change feed after each person's cursor and sends what the rules pick.

The `events` table is the outbox (ADR-0009 §7): writes append to it in their own transaction and know nothing of
this module. One thread calls Notifier.run(); each tick is one pass over the enabled people:

- a person's cursor starts at the feed's head (PeopleRepo.create; a NULL one is started here the same way), and
  moves over every event read, whatever its project: adding a person or an owner mapping never replays history
- events after the cursor are read oldest first, a page at a time. For each: rules.decide(); nothing to say (other
  projects, their own action, no rule) just moves the cursor; an event older than MAX_AGE_SECONDS that would have
  been sent is logged `skipped_old` instead, so an outage doesn't end in a burst of stale messages
- a send that Telegram accepts is logged `sent` and the cursor moves to it in the same transaction; a chat Telegram
  refuses (400, 403) is logged `skipped_failed` and the cursor moves on, so one bad chat blocks nobody; 429 stops
  this person's pass until retry_after has passed; any other failure (network, 5xx, a rejected token) stops the
  pass with a growing back-off. The cursor stays, so the event is sent later: at least once, and a crash between
  a send and its write repeats at most that one message
- sends to one chat are spaced SPACING_SECONDS apart

A message names its project and, for a move, the statuses by their labels (TKT-233): both are read as they are
now, in one short read just before the send. A project that is gone leaves the key; a status the workflow doesn't
have stays an id.

Database access is short Store transactions only (read: people, a page of events, a message's project name and
status labels; write: the cursor and the log rows), and no transaction is ever open during a network call. The
write lock is taken only by those cursor writes, never held while sending.
"""
import json
import threading
import time
from datetime import datetime, timezone

from ..storage.cursor import CursorExpired, event_id, parse_event_id
from ..storage.store import RequestContext
from . import rules, telegram

POLL_SECONDS = 5
PAGE = 100
MAX_PAGES_PER_PASS = 20          # then the next tick goes on: a stop request is never far away
MAX_AGE_SECONDS = 24 * 3600
SPACING_SECONDS = 1.0
BACKOFF_FIRST_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 300.0
DETAIL_MAX = 300


def _epoch_seconds(stored):
    """A stored timestamp (YYYY-MM-DDTHH:MM:SSZ) as epoch seconds; None if it isn't one."""
    try:
        return datetime.strptime(stored, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _status_labels(statuses):
    """{status id: label} from a workflow's stored statuses (JSON text); {} when it can't be read as that."""
    try:
        return {s["id"]: s["label"] for s in json.loads(statuses)
                if isinstance(s, dict) and isinstance(s.get("id"), str) and isinstance(s.get("label"), str)}
    except (TypeError, ValueError):
        return {}


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Notifier:
    def __init__(self, store, token, *, api_base=telegram.API_BASE, base_url=None, now=time.time,
                 sleep=threading.Event().wait, log=None, active=None, on_commit=None):
        """store: the Store. token: the bot token (never logged, never stored). base_url: the board's public URL
        for the link line, or None. now/sleep: the clock, for tests. log(line): the server's log. active(): False
        while the database isn't serving or writable (then a tick does nothing). on_commit: the server's
        mark_dirty, called after a write that recorded a delivery."""
        self.store, self._token = store, token
        self.api_base, self.base_url = api_base, (base_url or None)
        self.now, self.sleep = now, sleep
        self._log = log or (lambda line: None)
        self._active = active or (lambda: True)
        self._on_commit = on_commit
        self.ctx = RequestContext(principal="local", agent="notifier", request_id="notify")
        self._not_before = {}    # person id -> the time before which nothing is sent to them (429, back-off)
        self._backoff = {}       # person id -> the last back-off, doubled on the next failure
        self._last_send = {}     # chat id -> when the last message went out
        self._stop = None

    # ------------------------------------------------------------ the loop

    def run(self, stop):
        """tick, then wait POLL_SECONDS or until stop is set. An error in a tick is logged by its type (a driver's
        text can name a host) and the loop goes on."""
        self._stop = stop
        failing = None
        while not stop.is_set():
            try:
                self.tick()
                if failing:
                    self._log("telegram notifications: working again")
                failing = None
            except Exception as e:  # noqa: BLE001 -- a busy or lost database, or a bug: never kill the thread
                if failing != type(e).__name__:
                    failing = type(e).__name__
                    self._log(f"telegram notifications: a pass failed ({failing}); trying again every "
                              f"{POLL_SECONDS}s")
            stop.wait(POLL_SECONDS)

    def tick(self):
        """One pass over all enabled people; returns the number of messages sent."""
        if not self._active():
            return 0
        with self.store.read() as tx:
            people = [p for p in tx.people.list() if p["enabled"]]
            epoch = tx.meta.epoch() if people else None
        sent = 0
        for person in people:
            if self._stopping():
                break
            sent += self._deliver(person, epoch)
        return sent

    def _stopping(self):
        return self._stop is not None and self._stop.is_set()

    # ------------------------------------------------------------ one person

    def _deliver(self, person, epoch):
        pid = person["id"]
        if self.now() < self._not_before.get(pid, 0):
            return 0
        cursor = person["cursor_seq"]
        if cursor is None:  # defensive (create() sets it): begin at the head, never replay
            with self.store.write(self.ctx) as tx:
                tx.people.set_cursor(pid, tx.events.head())
            return 0
        sent, saved = 0, cursor

        def save(rows):
            nonlocal saved
            if rows or cursor != saved:
                self._save(pid, cursor, rows)
                saved = cursor

        for _ in range(MAX_PAGES_PER_PASS):
            try:
                with self.store.read() as tx:
                    page = tx.events.feed(after=event_id(epoch, cursor), limit=PAGE, epoch=epoch)
            except CursorExpired:  # the cursor is past the head (a hand-edited or half-copied database)
                with self.store.write(self.ctx) as tx:
                    tx.people.reset_cursor(pid, tx.events.head())
                self._log(f"telegram notifications: {person['name']}'s cursor was past the newest event; "
                          "starting again from now")
                return sent
            pending = []  # log rows of events passed without a send, written with the cursor
            for event in page["items"]:
                seq = parse_event_id(event["id"])[1]
                kind = self._decide(event, person)
                if kind is None:
                    cursor = seq
                    continue
                occurred = _epoch_seconds(event.get("occurred_at"))
                if occurred is not None and self.now() - occurred > MAX_AGE_SECONDS:
                    pending.append((seq, "skipped_old", f"{kind}: older than 24 h when it could be sent"))
                    cursor = seq
                    continue
                result = self._send(person, self._text(kind, event))
                if result.ok:
                    pending.append((seq, "sent", kind))
                    sent += 1
                elif result.permanent:
                    pending.append((seq, "skipped_failed", f"{kind}: {result.detail}"))
                else:
                    save(pending)
                    self._hold(person, result)
                    return sent
                cursor = seq
                save(pending)
                pending = []
                self._recovered(person)
                if self._stopping():
                    return sent
            save(pending)
            if not page["has_more"] or self._stopping():
                break
        return sent

    def _decide(self, event, person):
        """rules.decide, reading the ticket's creator from its row only for an event whose summary lacks it and
        only when that could matter."""
        if not rules.needs_creator(event):
            return rules.decide(event, person)
        if rules.decide(event, person, ticket_created_by=person["name"]) is None:
            return None  # not theirs whoever created it: another project, their own action
        return rules.decide(event, person, ticket_created_by=self._creator_of(event))

    def _creator_of(self, event):
        """created_by of the event's ticket as it is now; None when the ticket or its project is gone."""
        key = ((event.get("data") or {}).get("ticket") or {}).get("key") or ""
        project_key, _, number = key.rpartition("-")
        if not project_key or not number.isdigit():
            return None
        with self.store.read() as tx:
            project = tx.projects.get_by_key(project_key)
            row = tx.tickets.get(project["id"], int(number)) if project else None
        return (row or {}).get("created_by") or None

    def _text(self, kind, event):
        """The message for this event. The project's name and, for a move, its workflow's status labels are read
        here in one short read that is closed before the send. The project is found by the event's key, as
        people's projects are; one that is gone (deleted, re-keyed) gives no name and no labels."""
        name, labels = None, None
        key = event.get("project")
        if key:
            with self.store.read() as tx:
                project = tx.projects.get_by_key(key)
                workflow = tx.workflows.for_project(project["id"]) if project and kind == "moved" else None
            name = project["name"] if project else None
            labels = _status_labels(workflow["statuses"]) if workflow else None
        return rules.format_message(kind, event, self.base_url, project_name=name, status_labels=labels)

    def _send(self, person, text):
        chat = person["chat_id"]
        wait = self._last_send.get(chat, float("-inf")) + SPACING_SECONDS - self.now()
        if wait > 0:
            (self._stop.wait if self._stop is not None else self.sleep)(wait)
        result = telegram.send(self._token, chat, text, api_base=self.api_base)
        self._last_send[chat] = self.now()
        return result

    def _save(self, person_id, cursor, log_rows):
        """The cursor and the log rows of the events up to it, in one short write transaction."""
        stamp = _stamp(self.now())
        with self.store.write(self.ctx, on_commit=self._on_commit if log_rows else None) as tx:
            for seq, outcome, detail in log_rows:
                tx.people.log(person_id, seq, outcome, detail[:DETAIL_MAX], stamp)
            tx.people.set_cursor(person_id, cursor)

    def _hold(self, person, result):
        """Nothing more to this person until Telegram's retry_after, or a back-off that doubles up to the cap."""
        pid = person["id"]
        if result.retry_after is not None:
            delay, why = result.retry_after, f"Telegram asked to wait {result.retry_after:g}s"
        else:
            delay = min(BACKOFF_MAX_SECONDS, self._backoff.get(pid, BACKOFF_FIRST_SECONDS / 2) * 2)
            first = pid not in self._backoff
            self._backoff[pid] = delay
            why = ("Telegram rejected the bot token (check the token file)" if result.token_rejected
                   else f"send failed ({result.detail})")
            if not first:
                why = None  # logged once per outage, not every retry
        self._not_before[pid] = self.now() + delay
        if why:
            self._log(f"telegram notifications: {why}; {person['name']}'s messages wait and are retried")

    def _recovered(self, person):
        if self._backoff.pop(person["id"], None) is not None:
            self._log(f"telegram notifications: sending to {person['name']} works again")
        self._not_before.pop(person["id"], None)
