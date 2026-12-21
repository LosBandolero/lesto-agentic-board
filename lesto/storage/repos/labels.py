"""Ticket labels: the only code that reads or writes them (TKT-21).

Since revision 0002 (TKT-119) a ticket's labels are rows of ticket_labels(ticket_id, project_id, label, label_key,
ordinal): `label` is the exact spelling, `label_key` its str.lower() (keys.label_key), `ordinal` the position on
the ticket. The primary key (ticket_id, label_key) is TKT-21's per-ticket case-insensitive dedupe.

The rest of the server still sees a ticket's labels in their legacy stored form, the JSON text of a list
(encode/decode): tickets.py selects a placeholder through column() and fill() puts the text in, so the legacy
API's ticket dicts keep their keys in the same order. Counting and ordering keep the legacy semantics exactly:
grouping by the exact spelling, ties ordered by NOCASE's ASCII folding and then by code point (SQLite's binary
order for UTF-8), done in Python so no dialect collation is needed.
"""
import json
from collections import Counter

from sqlalchemy import and_, delete, exists, insert, null, select

from ..schema import ticket_labels, tickets
from ._base import Repo, chunks
from .keys import ascii_fold, label_key


def encode(labels):
    """The legacy stored form of a label list (history rows keep this text too)."""
    return json.dumps(labels)


def decode(stored):
    """A label list from its stored form."""
    return json.loads(stored or "[]")


def column():
    """What tickets.py selects in the legacy `labels` position: a placeholder that fill() replaces."""
    return null()


def matches_all(ticket_id_column, wanted):
    """WHERE clauses: the ticket carries every one of `wanted`, ignoring case (label_key)."""
    return [exists().where(and_(ticket_labels.c.ticket_id == ticket_id_column,
                                ticket_labels.c.label_key == label_key(w))) for w in wanted]


class LabelsRepo(Repo):
    def of(self, ticket_ids):
        """{ticket id: [labels in order]} for these tickets (one query per 500 ids)."""
        out = {tid: [] for tid in ticket_ids}
        for part in chunks(set(ticket_ids)):
            stmt = (select(ticket_labels.c.ticket_id, ticket_labels.c.label).where(ticket_labels.c.ticket_id.in_(part))
                    .order_by(ticket_labels.c.ticket_id, ticket_labels.c.ordinal))
            for tid, label in self.conn.execute(stmt):
                out[tid].append(label)
        return out

    def fill(self, rows):
        """Put each ticket row's labels, in the stored form, into its `labels` key."""
        labels = self.of([r["id"] for r in rows])
        for r in rows:
            r["labels"] = encode(labels[r["id"]])
        return rows

    def _counts(self, project_id, exclude_ticket_id=None):
        stmt = select(ticket_labels.c.label).where(ticket_labels.c.project_id == project_id)
        if exclude_ticket_id is not None:
            stmt = stmt.where(ticket_labels.c.ticket_id != exclude_ticket_id)
        return Counter(self.conn.execute(stmt).scalars())

    def spellings(self, project_id, exclude_ticket_id=None):
        """{lower-case label: the spelling the project uses most} over the project's other tickets (ties: the
        smallest spelling in code point order)."""
        canon = {}
        for value, _ in sorted(self._counts(project_id, exclude_ticket_id).items(), key=lambda kv: (-kv[1], kv[0])):
            canon.setdefault(value.lower(), value)
        return canon

    def counts(self, project_id):
        """[{"label", "count"}], most used first, then by name ignoring case (NOCASE), then exactly."""
        items = sorted(self._counts(project_id).items(), key=lambda kv: (-kv[1], ascii_fold(kv[0]), kv[0]))
        return [{"label": v, "count": c} for v, c in items]

    def tickets_with(self, project_id, label):
        """Ids, numbers and stored labels of the project's tickets that carry exactly this label, by number."""
        stmt = (select(tickets.c.id, tickets.c.number).where(
            tickets.c.project_id == project_id,
            exists().where(ticket_labels.c.ticket_id == tickets.c.id, ticket_labels.c.label == label))
            .order_by(tickets.c.number))
        return self.fill(self.rows(stmt))

    def replace(self, ticket_id, stored):
        """Set a ticket's labels (stored form, from encode(): a list already deduped by label_key)."""
        labels = decode(stored)
        project_id = self.scalar(select(tickets.c.project_id).where(tickets.c.id == ticket_id))
        self.conn.execute(delete(ticket_labels).where(ticket_labels.c.ticket_id == ticket_id))
        if labels:
            self.conn.execute(insert(ticket_labels), [
                {"ticket_id": ticket_id, "project_id": project_id, "label": label, "label_key": label_key(label),
                 "ordinal": i} for i, label in enumerate(labels)])
