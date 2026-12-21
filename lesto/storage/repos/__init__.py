"""Repositories: every query the server runs, as SQLAlchemy Core on the Tables in schema.py (ADR-0010 §3).

One module per area. Each repository takes the transaction's connection and returns plain dicts, lists and
scalars, never driver rows. Rules:
- Core expressions; text() only for a tuned query, with bound parameters only (the lint test checks)
- no dialect-specific SQL here (json_each, COLLATE NOCASE, INSERT OR IGNORE, PRAGMA): the dialect seams live in
  _base (utc_text, json_text, code_point_order, contains, insert_ignore; TKT-138), labels are handled in Python
  (labels.py), and key matching lives in keys.py
- a repository reads the columns the legacy API returns, in their order (_base.read_columns), so a later
  schema revision that adds columns can't change a response

The portable schema (TKT-119, revision 0002) is contained in two modules:
- labels.py is the only code that reads or writes ticket labels (rows of ticket_labels)
- keys.py is the only code that matches project keys and workflow names case-insensitively

API v1 (revision 0004, TKT-139): pages.py (keyset ticket pages, the board, batched derived fields, /projects
counts), events.py (the change feed), meta.py (epoch, revision), idempotency.py, tokens.py, versions.py. Their
cursors are lesto/storage/cursor.py (stdlib only, so handlers can use it).

People and notifications (revision 0005, TKT-231): people.py (people, aliases, project owners, the per-person feed
cursor, the delivery log).

Accounts (revision 0006, TKT-242, ADR-0017): users.py, sessions.py (storage only), and tokens.py's owner queries.
"""
from .comments import CommentsRepo
from .events import EventsRepo
from .history import HistoryRepo
from .idempotency import IdempotencyRepo
from .labels import LabelsRepo
from .links import LinksRepo
from .meta import MetaRepo
from .pages import PagesRepo
from .people import PeopleRepo
from .projects import ProjectsRepo
from .releases import ReleasesRepo
from .sessions import SessionsRepo
from .tickets import TicketsRepo
from .tokens import TokensRepo
from .users import UsersRepo
from .versions import VersionsRepo
from .workflows import WorkflowsRepo

_REPOS = {"projects": ProjectsRepo, "tickets": TicketsRepo, "comments": CommentsRepo, "links": LinksRepo,
          "labels": LabelsRepo, "releases": ReleasesRepo, "workflows": WorkflowsRepo, "history": HistoryRepo,
          # API v1 (revision 0004, TKT-139)
          "pages": PagesRepo, "events": EventsRepo, "meta": MetaRepo, "idempotency": IdempotencyRepo,
          "tokens": TokensRepo, "versions": VersionsRepo,
          # people and notifications (revision 0005, TKT-231)
          "people": PeopleRepo,
          # accounts (revision 0006, TKT-242)
          "users": UsersRepo, "sessions": SessionsRepo}


class Repositories:
    """The repositories of one transaction, built on first use."""

    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        cls = _REPOS.get(name)
        if cls is None:
            raise AttributeError(name)
        repo = cls(self._connection, self)
        setattr(self, name, repo)
        return repo
