"""People, their aliases, the projects they own, their feed cursor and the delivery log (TKT-231; revision 0005).

A person is a notification recipient (a business owner), not an account. Rules:
- names match without case through people.name_key, aliases through person_aliases.alias_key; both keys are
  schema.name_key() (Python's str.lower()), computed here and never in SQL. The spelling given is what is stored.
- a person's projects are rows of person_projects (project_id, CASCADE both ways); callers give and get project
  keys. An unknown key is UnknownProject, before anything is written.
- cursor_seq is the last events.seq the notifier handled for the person. create() sets it to the feed's head in
  the insert's transaction, so nothing older is ever sent; switching a person back on (enabled false -> true)
  moves it to the head again, so the muted time is not sent as a backlog (a disabled person's cursor stands still).
  NULL means "not started" and is only defensive: the notifier then starts at the head too. set_cursor() never
  moves a cursor backwards; reset_cursor() is for a cursor found past the head.
- log() keeps the newest LOG_KEEP rows per person, pruning in the insert's transaction. detail is free text from
  the notifier; it never holds the bot token (lesto/notify/telegram.py cuts it out).

Every person dict is {id, name, chat_id, enabled, aliases: [str], projects: [KEY], cursor_seq, created_at}, with
aliases in alias_key order and projects in key order.
"""
from sqlalchemy import delete, insert, or_, select, update

from ..schema import name_key, notification_log, people, person_aliases, person_projects, projects
from ._base import Repo, chunks, utc_text
from .keys import ascii_fold, ascii_upper

LOG_KEEP = 500
OUTCOMES = ("sent", "skipped_old", "skipped_failed", "skipped_own")

_COLUMNS = (people.c.id, people.c.name, people.c.telegram_chat_id.label("chat_id"), people.c.enabled,
            people.c.cursor_seq, utc_text(people.c.created_at).label("created_at"))


class NameTaken(ValueError):
    """A person with this name (ignoring case) exists."""


class UnknownProject(LookupError):
    def __init__(self, key):
        super().__init__(f"no project {key}")
        self.key = key


class UnknownPerson(LookupError):
    def __init__(self, name):
        super().__init__(f"no person {name}")
        self.name = name


def _dedupe(values):
    """The values with distinct name_key, first spelling kept."""
    seen = {}
    for v in values or ():
        seen.setdefault(name_key(str(v)), str(v))
    return seen


class PeopleRepo(Repo):
    # ------------------------------------------------------------ reads

    def _fill(self, rows):
        """Person rows as person dicts: aliases and project keys added (two queries for the lot)."""
        by_id = {r["id"]: r for r in rows}
        for r in rows:
            r["enabled"] = bool(r["enabled"])
            r["aliases"], r["projects"] = [], []
        for part in chunks(by_id):
            stmt = (select(person_aliases.c.person_id, person_aliases.c.alias, person_aliases.c.alias_key)
                    .where(person_aliases.c.person_id.in_(part)))
            for pid, alias, _ in sorted(self.conn.execute(stmt).all(), key=lambda a: (a[0], a[2])):
                by_id[pid]["aliases"].append(alias)
            stmt = (select(person_projects.c.person_id, projects.c.key)
                    .join(projects, projects.c.id == person_projects.c.project_id)
                    .where(person_projects.c.person_id.in_(part)))
            for pid, key in sorted(tuple(r) for r in self.conn.execute(stmt).all()):
                by_id[pid]["projects"].append(key)
        return [{"id": r["id"], "name": r["name"], "chat_id": r["chat_id"], "enabled": r["enabled"],
                 "aliases": r["aliases"], "projects": r["projects"], "cursor_seq": r["cursor_seq"],
                 "created_at": r["created_at"]} for r in rows]

    def get(self, name):
        """The person with this name, ignoring case; None if there is none."""
        rows = self._fill(self.rows(select(*_COLUMNS).where(people.c.name_key == name_key(str(name)))))
        return rows[0] if rows else None

    def list(self):
        """Everyone, by name ignoring case."""
        rows = self._fill(self.rows(select(*_COLUMNS)))
        return sorted(rows, key=lambda p: (ascii_fold(p["name"]), p["name"]))

    def owners_of(self, project_key):
        """The people who own this project, by name; [] for an unknown key."""
        stmt = (select(*_COLUMNS).join(person_projects, person_projects.c.person_id == people.c.id)
                .join(projects, projects.c.id == person_projects.c.project_id)
                .where(projects.c.key == ascii_upper(project_key)))
        return sorted(self._fill(self.rows(stmt)), key=lambda p: (ascii_fold(p["name"]), p["name"]))

    def recent_log(self, name, limit=50):
        """The person's newest delivery log rows, newest first: [{id, event_seq, outcome, detail, created_at}]."""
        stmt = (select(notification_log.c.id, notification_log.c.event_seq, notification_log.c.outcome, notification_log.c.detail,
                       utc_text(notification_log.c.created_at).label("created_at"))
                .join(people, people.c.id == notification_log.c.person_id)
                .where(people.c.name_key == name_key(str(name)))
                .order_by(notification_log.c.id.desc()).limit(limit))
        return self.rows(stmt)

    # ------------------------------------------------------------ writes

    def _project_ids(self, keys):
        """{KEY: project id} for these keys; UnknownProject for the first that doesn't exist."""
        out = {}
        for key in keys or ():
            upper = ascii_upper(str(key))
            pid = self.scalar(select(projects.c.id).where(projects.c.key == upper))
            if pid is None:
                raise UnknownProject(str(key))
            out[upper] = pid
        return out

    def _set_aliases(self, person_id, aliases):
        self.conn.execute(delete(person_aliases).where(person_aliases.c.person_id == person_id))
        rows = [{"person_id": person_id, "alias": alias, "alias_key": key} for key, alias in _dedupe(aliases).items()]
        if rows:
            self.conn.execute(insert(person_aliases), rows)

    def _set_projects(self, person_id, project_ids):
        self.conn.execute(delete(person_projects).where(person_projects.c.person_id == person_id))
        rows = [{"person_id": person_id, "project_id": pid} for pid in sorted(set(project_ids))]
        if rows:
            self.conn.execute(insert(person_projects), rows)

    def create(self, name, chat_id, aliases, project_keys, created_at):
        """A new person; returns the id. NameTaken, or UnknownProject, before anything is written."""
        name = str(name)
        key = name_key(name)
        if self.scalar(select(people.c.id).where(people.c.name_key == key)) is not None:
            raise NameTaken(name)
        project_ids = self._project_ids(project_keys)
        pid = self.scalar(insert(people).values(name=name, name_key=key, telegram_chat_id=str(chat_id),
                                                cursor_seq=self.repos.events.head(), created_at=created_at)
                          .returning(people.c.id))
        self._set_aliases(pid, aliases)
        self._set_projects(pid, project_ids.values())
        return pid

    def update(self, name, *, new_name=None, chat_id=None, enabled=None, aliases=None, projects=None):
        """Change what is given (None: leave it); returns the person, or None if there is no such person.
        NameTaken when new_name is another person's; UnknownProject for a key that doesn't exist."""
        person = self.get(name)
        if person is None:
            return None
        project_ids = self._project_ids(projects) if projects is not None else None  # projects: keys
        values = {}
        if new_name is not None and str(new_name) != person["name"]:
            key = name_key(str(new_name))
            taken = self.scalar(select(people.c.id).where(people.c.name_key == key))
            if taken is not None and taken != person["id"]:
                raise NameTaken(str(new_name))
            values.update(name=str(new_name), name_key=key)
        if chat_id is not None:
            values["telegram_chat_id"] = str(chat_id)
        if enabled is not None and bool(enabled) != person["enabled"]:
            values["enabled"] = bool(enabled)
            if enabled:
                values["cursor_seq"] = self.repos.events.head()  # back on: from now, never the muted backlog
        if values:
            self.conn.execute(update(people).where(people.c.id == person["id"]).values(**values))
        if aliases is not None:
            self._set_aliases(person["id"], aliases)
        if project_ids is not None:
            self._set_projects(person["id"], project_ids.values())
        return self.get(values.get("name", name))

    def delete(self, name):
        """True if the person existed. Their aliases, owner rows and log go with them (CASCADE)."""
        return self.conn.execute(delete(people).where(people.c.name_key == name_key(str(name)))).rowcount == 1

    def set_project_owners(self, project_key, names):
        """Replace who owns this project. UnknownProject / UnknownPerson before anything is written."""
        project_id = self._project_ids([project_key])[ascii_upper(str(project_key))]
        ids = []
        for name in _dedupe(names).values():
            pid = self.scalar(select(people.c.id).where(people.c.name_key == name_key(name)))
            if pid is None:
                raise UnknownPerson(name)
            ids.append(pid)
        self.conn.execute(delete(person_projects).where(person_projects.c.project_id == project_id))
        if ids:
            self.conn.execute(insert(person_projects),
                              [{"person_id": pid, "project_id": project_id} for pid in sorted(set(ids))])

    def set_cursor(self, person_id, seq):
        """Move the person's cursor forward to seq; a cursor already at or past it stays."""
        self.conn.execute(update(people).where(people.c.id == person_id,
                                               or_(people.c.cursor_seq.is_(None), people.c.cursor_seq < seq))
                          .values(cursor_seq=seq))

    def reset_cursor(self, person_id, seq):
        """Set the cursor whatever it was: for one found past the feed's head."""
        self.conn.execute(update(people).where(people.c.id == person_id).values(cursor_seq=seq))

    def log(self, person_id, event_seq, outcome, detail, created_at):
        """One delivery log row, then the prune to the newest LOG_KEEP of this person (by id: whole-second
        timestamps tie). Both statements are one range of ix_notification_log_person_id_id."""
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}")
        self.conn.execute(insert(notification_log).values(person_id=person_id, event_seq=event_seq, outcome=outcome,
                                                          detail=detail or "", created_at=created_at))
        cut = self.scalar(select(notification_log.c.id).where(notification_log.c.person_id == person_id)
                          .order_by(notification_log.c.id.desc()).limit(1).offset(LOG_KEEP - 1))
        if cut is not None:
            self.conn.execute(delete(notification_log).where(notification_log.c.person_id == person_id,
                                                             notification_log.c.id < cut))
