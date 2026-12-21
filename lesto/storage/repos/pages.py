"""API v1 reads: keyset ticket pages, the board, batched derived fields, /projects counts (TKT-139; ADR-0009 §6,
E2; ADR-0010 §11). Handlers serialise what these return; they add no queries per ticket.

Ticket pages, tickets(project_id, filters, sort, cursor, limit):
- sort: number (default), updated_at or position, "-" for descending. The ORDER BY is the sort's key ending in
  number, in the sort's direction for every column (E2: sort=-updated_at is updated_at DESC, number DESC), so the
  position after a cursor is ONE row-value comparison, (updated_at, number) < (:u, :n), which both planners turn into
  a single range of ix_tickets_project_id_<key>_number read forwards or backwards. limit + 1 rows are fetched, so
  next_cursor is None exactly when nothing is left.
- filters (TicketFilters), all ANDed: status/type/priority/assignee are IN lists ('' in assignee = unassigned);
  labels AND, one EXISTS probe of pk_ticket_labels per label (by label_key); parent a key or "none"; release repeats
  the partial index's predicate (release_name <> '', the '' as SQL text so that a prepared statement's generic
  plan on Postgres can prove it too, TKT-182), which no planner infers from release_name = :name; q the escaped
  substring of _base.contains; updated_since/created_since inclusive, bound through UtcTimestamp.
- the board's per-column next_cursor IS the cursor of tickets(filters=TicketFilters(status=(s,)), sort="position"):
  one function builds both.

The board, board(project_id, statuses, per_column): grouped counts (covered by
ix_tickets_project_id_status_position_number), then ONE UNION ALL page with an arm per non-empty status, each an
index range with its own LIMIT (a Done column with 50k tickets costs per_column + 1 rows), then decorate().

decorate(rows, fields): one query per derived field for the whole page: labels, blocked_by (with each blocker's
finished-ness), parent, children, blocks, comment_count/last_comment_at. A board is 7 queries and a list page at most
8, whatever the page size (the handler's project + workflow read included).
"""
import json
from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import and_, exists, func, literal, or_, select, tuple_, union_all

from ..cursor import decode_list, encode_list, filter_hash
from ..schema import comments, links, projects, ticket_labels, tickets, to_utc_second, workflows
from ._base import Repo, contains, read_columns, utc_text
from .keys import ascii_upper, label_key
from .releases import HAS_RELEASE

# The v1 ticket row: the stored columns a serialiser needs (timestamps as stored text, like the legacy repos).
COLUMNS = ("id", "project_id", "number", "title", "description", "status", "type", "priority", "assignee",
           "parent_id", "position", "created_by", "created_by_principal", "created_at", "updated_at", "release_name",
           "status_since", "version")
SORTS = {"number": ("number",), "updated_at": ("updated_at", "number"), "position": ("position", "number")}
MAX_LIMIT = 200
DECORATIONS = ("labels", "blocked_by", "parent", "children", "blocks", "comments")
BOARD_DECORATIONS = ("labels", "blocked_by", "parent", "comments")
# server.FINISHED_KINDS: a blocker in one of these kinds no longer blocks (TKT-12). A test keeps them equal.
FINISHED_KINDS = ("finished", "ready", "released")
# The label filter's form (TKT-139, decided from the 100k plans): "exists" probes pk_ticket_labels once per row
# of the sort's index range; "in" drives from ix_ticket_labels_project_id_label_key_ticket_id instead.
LABEL_FORM = "exists"
_ID_BATCH = 5000  # ids per IN list: a whole board (12 columns x 200) in one statement, far below driver limits


def _select():
    return select(*read_columns(tickets, COLUMNS))


def _one_or_in(column, values):
    """= for one value (every planner treats it as an equality), IN for more."""
    return column == values[0] if len(values) == 1 else column.in_(values)


def _ts_text(value):
    return to_utc_second(value).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class TicketFilters:
    """GET /projects/{key}/tickets filters, as the handler parsed them (status ids already resolved)."""
    status: tuple = ()
    type: tuple = ()
    priority: tuple = ()
    assignee: tuple = ()
    labels: tuple = ()
    parent: str = None          # "KEY-n" or "none"
    release: str = None
    q: str = None
    updated_since: object = None  # RFC 3339 text or an aware datetime; ValueError if neither
    created_since: object = None

    def canonical(self):
        """The filters as sorted, de-duplicated JSON values: the input of the cursor's filter hash."""
        out = {}
        for name in ("status", "type", "priority", "assignee"):
            values = getattr(self, name)
            if values:
                out[name] = sorted({str(v) for v in values})
        if self.labels:
            out["labels"] = sorted({label_key(v) for v in self.labels})
        if self.parent is not None:
            out["parent"] = "none" if str(self.parent).lower() == "none" else ascii_upper(self.parent)
        if self.release is not None:
            out["release"] = self.release
        if self.q is not None:
            out["q"] = self.q
        for name in ("updated_since", "created_since"):
            if getattr(self, name) is not None:
                out[name] = _ts_text(getattr(self, name))
        return out

    def hash(self):
        return filter_hash(self.canonical())


@lru_cache(maxsize=512)
def _finished(statuses_text):
    return frozenset(s["id"] for s in json.loads(statuses_text) if s.get("kind") in FINISHED_KINDS)


class PagesRepo(Repo):
    # ------------------------------------------------------------ filters and keysets

    def _parent_id(self, key):
        """The id of ticket KEY-n, or 0 (matches nothing) if there is none: one unique-index probe."""
        project_key, _, number = str(key).rpartition("-")
        if not project_key or not number.isdigit():
            return 0
        found = self.scalar(select(tickets.c.id).join_from(tickets, projects, projects.c.id == tickets.c.project_id)
                            .where(projects.c.key == ascii_upper(project_key), tickets.c.number == int(number)))
        return found or 0

    def where(self, project_id, f):
        """The WHERE clauses of a ticket list."""
        out = [tickets.c.project_id == project_id]
        for name in ("status", "type", "priority", "assignee"):
            values = sorted({str(v) for v in getattr(f, name)})
            if values:
                out.append(_one_or_in(tickets.c[name], values))
        for k in sorted({label_key(v) for v in f.labels}):
            if LABEL_FORM == "in":
                out.append(tickets.c.id.in_(select(ticket_labels.c.ticket_id).where(
                    ticket_labels.c.project_id == project_id, ticket_labels.c.label_key == k)))
            else:
                # project_id is redundant for the result but lets a planner that turns the EXISTS into a semi-join
                # (Postgres, for a rare label) drive it from ix_ticket_labels_project_id_label_key_ticket_id
                out.append(exists().where(and_(ticket_labels.c.ticket_id == tickets.c.id,
                                               ticket_labels.c.project_id == project_id,
                                               ticket_labels.c.label_key == k)))
        if f.parent is not None:
            out.append(tickets.c.parent_id.is_(None) if str(f.parent).lower() == "none"
                       else tickets.c.parent_id == self._parent_id(f.parent))
        if f.release is not None:
            out.append(tickets.c.release_name == f.release)
            if f.release != "":
                out.append(HAS_RELEASE)  # the partial index's predicate, '' as SQL text (TKT-182)
        if f.q is not None:
            out.append(or_(contains(self.conn, tickets.c.title, f.q), contains(self.conn, tickets.c.description, f.q)))
        if f.updated_since is not None:
            out.append(tickets.c.updated_at >= to_utc_second(f.updated_since))
        if f.created_since is not None:
            out.append(tickets.c.created_at >= to_utc_second(f.created_since))
        return out

    @staticmethod
    def _order(field, descending):
        cols = [tickets.c[n] for n in SORTS[field]]
        return [c.desc() for c in cols] if descending else cols

    @staticmethod
    def _after(field, descending, keys):
        cols = [tickets.c[n] for n in SORTS[field]]
        vals = [literal(v, type_=c.type) for c, v in zip(cols, keys)]
        if len(cols) == 1:
            return cols[0] < vals[0] if descending else cols[0] > vals[0]
        left, right = tuple_(*cols), tuple_(*vals)
        return left < right if descending else left > right

    @staticmethod
    def parse_sort(sort):
        """(field, descending); ValueError for a sort v1 doesn't have (400 validation_failed)."""
        field = str(sort or "number")
        descending = field.startswith("-")
        field = field[1:] if descending else field
        if field not in SORTS:
            raise ValueError(f"sort must be one of {', '.join(SORTS)}, optionally with '-'")
        return field, descending

    # ------------------------------------------------------------ ticket pages

    def tickets(self, project_id, filters=None, sort="number", cursor=None, limit=50, decorate=DECORATIONS):
        """{"items": [ticket rows (+ derived fields)], "next_cursor": str | None}. Raises InvalidCursor (400) for a
        cursor of another sort or filters, ValueError (400) for a bad sort, limit or timestamp."""
        f = filters or TicketFilters()
        field, descending = self.parse_sort(sort)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
            raise ValueError(f"limit must be 1-{MAX_LIMIT}")
        sort = ("-" if descending else "") + field
        fhash = f.hash()
        stmt = _select().where(*self.where(project_id, f))
        if cursor is not None:
            stmt = stmt.where(self._after(field, descending, decode_list(cursor, sort, fhash, SORTS[field])))
        rows = self.rows(stmt.order_by(*self._order(field, descending)).limit(limit + 1))
        more = len(rows) > limit
        rows = rows[:limit]
        if decorate:
            self.decorate(rows, decorate)
        last = rows[-1] if more else None
        return {"items": rows,
                "next_cursor": encode_list(sort, fhash, [last[k] for k in SORTS[field]]) if more else None}

    def by_ids(self, ids, decorate=DECORATIONS):
        """v1 ticket rows (+ derived fields) of these ids, by id: a single ticket, a write's response (TKT-104)."""
        rows = []
        ids = sorted(set(ids))
        for i in range(0, len(ids), _ID_BATCH):
            rows += self.rows(_select().where(tickets.c.id.in_(ids[i:i + _ID_BATCH])).order_by(tickets.c.id))
        if decorate:
            self.decorate(rows, decorate)
        return rows

    # ------------------------------------------------------------ the board

    def status_counts(self, project_id):
        """{status: ticket count} of one project: an index-only GROUP BY."""
        stmt = (select(tickets.c.status, func.count().label("n")).where(tickets.c.project_id == project_id)
                .group_by(tickets.c.status))
        return {r["status"]: r["n"] for r in self.rows(stmt)}

    def board(self, project_id, statuses, per_column=50, decorate=BOARD_DECORATIONS):
        """{status: {"count", "items", "next_cursor"}} for the workflow's statuses, in board order (position, number).
        next_cursor continues with tickets(filters=TicketFilters(status=(status,)), sort="position")."""
        if not isinstance(per_column, int) or isinstance(per_column, bool) or not 1 <= per_column <= MAX_LIMIT:
            raise ValueError(f"per_column must be 1-{MAX_LIMIT}")
        counts = self.status_counts(project_id)
        wanted = [s for s in dict.fromkeys(statuses) if counts.get(s)]
        rows = []
        if wanted:
            arms = [_select().where(tickets.c.project_id == project_id, tickets.c.status == s)
                    .order_by(tickets.c.position, tickets.c.number).limit(per_column + 1).subquery()
                    for s in wanted]
            stmt = arms[0].select() if len(arms) == 1 else union_all(*(a.select() for a in arms))
            rows = self.rows(stmt)
        by_status = {s: [] for s in statuses}
        for r in rows:
            by_status[r["status"]].append(r)
        page = []
        out = {}
        for s in by_status:
            items = sorted(by_status[s], key=lambda r: (r["position"], r["number"]))
            more = len(items) > per_column
            items = items[:per_column]
            page += items
            cursor = None
            if more:
                last = items[-1]
                cursor = encode_list("position", TicketFilters(status=(s,)).hash(), [last["position"], last["number"]])
            out[s] = {"count": counts.get(s, 0), "items": items, "next_cursor": cursor}
        if decorate:
            self.decorate(page, decorate)
        return out

    # ------------------------------------------------------------ derived fields, batched

    def decorate(self, rows, fields=DECORATIONS):
        """Add the derived fields to ticket rows in place, one query per field for the whole page:
        labels [..]; blocked_by [keys] and blocked (bool); parent (key | None); children [keys]; blocks [keys];
        comment_count and last_comment_at."""
        ids = [r["id"] for r in rows]
        if not ids:
            return rows
        fields = set(fields)
        if "labels" in fields:
            labels = self._grouped(select(ticket_labels.c.ticket_id, ticket_labels.c.label)
                                   .order_by(ticket_labels.c.ticket_id, ticket_labels.c.ordinal),
                                   ticket_labels.c.ticket_id, ids)
            for r in rows:
                r["labels"] = [x["label"] for x in labels.get(r["id"], ())]
        if "blocked_by" in fields:
            blocker = tickets.alias("blocker")
            stmt = (select(links.c.blocked_id, projects.c.key, blocker.c.number, blocker.c.status,
                           *read_columns(workflows, ("statuses",)))
                    .join_from(links, blocker, blocker.c.id == links.c.blocker_id)
                    .join(projects, projects.c.id == blocker.c.project_id)
                    .join(workflows, workflows.c.id == projects.c.workflow_id))
            found = self._grouped(stmt, links.c.blocked_id, ids)
            for r in rows:
                bl = sorted(found.get(r["id"], ()), key=lambda b: (b["key"], b["number"]))
                r["blocked_by"] = [f"{b['key']}-{b['number']}" for b in bl]
                r["blocked"] = any(b["status"] not in _finished(b["statuses"]) for b in bl)
        if "parent" in fields:
            parent_ids = sorted({r["parent_id"] for r in rows if r["parent_id"] is not None})
            keys = {}
            if parent_ids:
                keys = {k: v[0] for k, v in self._keys_of(tickets.c.id, parent_ids).items()}
            for r in rows:
                r["parent"] = keys.get(r["parent_id"])
        if "children" in fields:
            children = self._keys_of(tickets.c.parent_id, ids)
            for r in rows:
                r["children"] = children.get(r["id"], [])
        if "blocks" in fields:
            blocked = tickets.alias("blocked")
            stmt = (select(links.c.blocker_id, projects.c.key, blocked.c.number)
                    .join_from(links, blocked, blocked.c.id == links.c.blocked_id)
                    .join(projects, projects.c.id == blocked.c.project_id))
            found = self._grouped(stmt, links.c.blocker_id, ids)
            for r in rows:
                r["blocks"] = [f"{b['key']}-{b['number']}" for b in
                               sorted(found.get(r["id"], ()), key=lambda b: (b["key"], b["number"]))]
        if "comments" in fields:
            stmt = (select(comments.c.ticket_id, func.count().label("n"),
                           utc_text(func.max(comments.c.created_at)).label("last"))
                    .group_by(comments.c.ticket_id))
            found = self._grouped(stmt, comments.c.ticket_id, ids)
            for r in rows:
                hit = found.get(r["id"])
                r["comment_count"], r["last_comment_at"] = (hit[0]["n"], hit[0]["last"]) if hit else (0, None)
        return rows

    def _grouped(self, stmt, column, ids):
        """{id: [rows]} of stmt restricted to column IN ids (one statement per _ID_BATCH ids)."""
        out = {}
        ids = list(dict.fromkeys(ids))
        for i in range(0, len(ids), _ID_BATCH):
            for r in self.rows(stmt.where(column.in_(ids[i:i + _ID_BATCH]))):
                out.setdefault(r[column.name], []).append(r)
        return out

    def _keys_of(self, column, ids):
        """{column value: ["KEY-n", ...] by number} for tickets whose `column` is in ids (id or parent_id)."""
        stmt = (select(column.label("_by"), projects.c.key, tickets.c.number)
                .join_from(tickets, projects, projects.c.id == tickets.c.project_id).order_by(tickets.c.number))
        out = {}
        ids = list(dict.fromkeys(ids))
        for i in range(0, len(ids), _ID_BATCH):
            for r in self.rows(stmt.where(column.in_(ids[i:i + _ID_BATCH]))):
                out.setdefault(r["_by"], []).append(f"{r['key']}-{r['number']}")
        return out

    # ------------------------------------------------------------ /projects

    def project_counts(self):
        """{project id: {status: count}} for every project with tickets: ONE grouped scan of the covering
        (project_id, status, ...) index. Approved over maintained counters while uncached p95 stays under 50 ms at
        100k tickets (Rafael, TKT-139); most polls are 304s that never get here."""
        stmt = select(tickets.c.project_id, tickets.c.status, func.count().label("n")).group_by(
            tickets.c.project_id, tickets.c.status)
        out = {}
        for r in self.rows(stmt):
            out.setdefault(r["project_id"], {})[r["status"]] = r["n"]
        return out
