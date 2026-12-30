"""The public API v1 at /api/v1 (ADR-0009; TKT-104, TKT-105): one route table, the A.1 request pipeline, the v1
handlers and serialisers. docs/api/openapi-v1.json is the reference this implements; tests/test_api_v1.py checks
the table against it both ways (method, path template, scope, query parameters, admin fields).

The domain logic and the shared write path (events, version bumps, history) are the server's: install(server)
hands this module the running server module, so the frozen legacy /api and v1 run the same writes. Handlers are
fn(ctx, tx, req) and return a dict (the route's status), or Reply for another status or headers. They reach the
database only through `tx` and its repositories.

Seams left for later tickets:
- TKT-84 (tokens): authenticate() is the one place a principal and scope come from, for v1 and the legacy /api
  alike. A presented Bearer token is always checked (A.1 step 6): unknown, revoked, expired or malformed is 401.
  Without one, token-free mode (a loopback bind, LESTO_REQUIRE_TOKEN unset; O2) makes the caller `local` with
  admin scope; when tokens are required the caller is anonymous, which only the scope-"none" routes accept.
- TKT-107 (change feed): every write appends its events (server.emit); GET /events serves TKT-139's feed. Every
  restore path rotates the epoch it hands out, including restores the server can't see (the state.json sidecar,
  lesto/storage/sidecar.py).
- TKT-115 (Idempotency-Key): implemented in the pipeline below (A.3: lookup under the write lock, a 2xx stored in
  the write transaction, replay with Idempotent-Replayed). Not on POST /backups, which runs without a transaction:
  its key is format-checked and otherwise ignored. Nor on POST /tokens (TKT-84): the stored response would hold
  the token's secret, so a retry with the same key makes a second token.
"""
import hashlib
import json
import re
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from .. import accounts, ratelimit
from ..storage.cursor import CursorExpired, InvalidCursor, decode_list, encode_list, event_id, filter_hash
from ..storage.repos.keys import ascii_fold
from ..storage.repos.pages import DECORATIONS, TicketFilters
from ..storage.repos.people import NameTaken, UnknownPerson, UnknownProject
from ..storage.schema import to_utc_second
from . import schema as body_schema
from .errors import ApiError, detail, invalid
from .routing import ACTOR, CURSOR, LIMIT, Param, Route, match, parse_query, parse_rfc3339, scope_allows

API_VERSION = "1.0"  # the minor version: API-Version on every v1 response, api_version in /meta (§1)
SCOPES = ["read", "write", "admin"]
BASE = "/api/v1"
TICKET_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]{1,9}-[1-9][0-9]*")
PROJECT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]{1,9}")
MAX_LABELS = 50
IDEMPOTENCY_KEY = re.compile(r"[!-~]{1,200}")

core = None  # the server module (install)


def install(server_module):
    global core
    core = server_module


def _spec_path():
    here = Path(__file__).resolve().parent
    for p in (here.parent.parent / "docs" / "api" / "openapi-v1.json", here.parent / "openapi-v1.json"):
        if p.is_file():
            return p
    raise FileNotFoundError("docs/api/openapi-v1.json (the v1 reference) is missing")


SPEC_BYTES = _spec_path().read_bytes()
SPEC = json.loads(SPEC_BYTES)


@dataclass
class Request:
    route: Route
    params: dict
    query: dict
    body: dict
    headers: object = None
    peer: str = None               # the connection's address (the login throttle works out the client's from it)
    prepared: dict = field(default_factory=dict)  # what the route's prepare step computed before the transaction


@dataclass(frozen=True)
class Identity:
    """How a request was authenticated (ctx.auth): "session" (a login cookie), "token" (a Bearer token; user_id
    set when it is a user's), "none" (token-free mode: the local admin) or "anonymous"."""
    via: str
    user_id: int = None
    username: str = None
    session_id: int = None
    session_hash: str = None
    must_change: bool = False      # a one-time password: only /me and /me/password answer until it is changed
    proxied: str = None            # anonymous only: the signal that refused it token-free mode (TKT-328)


@dataclass
class Reply:
    status: int
    body: object = None            # a dict, raw bytes (openapi.json), or None (204)
    headers: dict = field(default_factory=dict)


def location(path):
    return {"Location": path}


# ---------------------------------------------------------------- helpers

def now():
    return core.now()


def agent_of(body, query, method):
    value = query.get("actor") if method == "DELETE" else body.get("actor")
    return str(value) if value not in (None, "") else None


class field_errors:
    """Turn a shared rule's plain 400 (no code: a legacy message) into 400 validation_failed naming `name`."""

    def __init__(self, name, code="invalid_value"):
        self.name, self.code = name, code

    def __enter__(self):
        return self

    def __exit__(self, kind, e, tb):
        if isinstance(e, ApiError) and e.status == 400 and e.code is None:
            raise invalid(self.name, self.code, e.message) from None
        return False


def project_or_404(tx, key):
    if not PROJECT_KEY.fullmatch(key or ""):
        raise ApiError(404, f"project '{key}' not found", code="not_found")
    p = tx.projects.get_by_key(key)
    if not p:
        raise ApiError(404, f"project '{key}' not found", code="not_found")
    return p


def ticket_or_404(tx, key):
    """The canonical key (§8: no leading zeros, any case) of an existing ticket, else 404 (A.1 step 13)."""
    if not TICKET_KEY.fullmatch(key or ""):
        raise ApiError(404, f"ticket '{key}' not found", code="not_found")
    pkey, _, n = key.rpartition("-")
    p = tx.projects.get_by_key(pkey)
    row = tx.tickets.get(p["id"], int(n)) if p else None
    if not row:
        raise ApiError(404, f"ticket '{key}' not found", code="not_found")
    return p, row


def workflow_or_404(tx, wid):
    if not re.fullmatch(r"[1-9][0-9]{0,9}", wid or ""):
        raise ApiError(404, f"workflow '{wid}' not found", code="not_found")
    wf = tx.workflows.get_by_id(int(wid))
    if not wf:
        raise ApiError(404, f"workflow '{wid}' not found", code="not_found")
    return wf


def body_ticket(tx, key, name):
    """A ticket named in a body (parent, blocked_by, release tickets): 400 not_found if it doesn't exist."""
    pkey, _, n = key.rpartition("-")
    p = tx.projects.get_by_key(pkey)
    row = tx.tickets.get(p["id"], int(n)) if p else None
    if not row:
        raise invalid(name, "not_found", f"ticket '{key}' not found")
    return p, row


def resolve_workflow(tx, ref, name="workflow"):
    """A workflow by id or name (body field): 400 not_found if there is none."""
    ref = str(ref).strip()
    row = tx.workflows.get_by_id(int(ref)) if re.fullmatch(r"[0-9]{1,9}", ref) else None
    row = row or tx.workflows.get_by_name(ref)
    if not row:
        raise invalid(name, "not_found", f"workflow '{ref}' not found")
    return row


def statuses_of(tx, project):
    return core.project_statuses(tx, project["id"])


# ---------------------------------------------------------------- list cursors (§6)

def page_of(items, keyfn, cursor, limit, list_name, filters):
    """A keyset page of an in-memory list already in the list's order: the items after the cursor's key, limit of
    them, and next_cursor. For the short lists (projects, workflows, labels, releases, tokens, backups); tickets,
    comments, history and events page in the database."""
    fhash = filter_hash(filters)
    names, start = keyfn(None), 0
    if cursor is not None:
        last = decode_list(cursor, list_name, fhash, names)
        position = _sort_position(list_name, last)
        start = next((i for i, it in enumerate(items) if _sort_position(list_name, keyfn(it)) > position), len(items))
    chunk = items[start:start + limit + 1]
    more = len(chunk) > limit
    chunk = chunk[:limit]
    return chunk, (encode_list(list_name, fhash, keyfn(chunk[-1])) if more else None)


def _sort_position(list_name, keys):
    """A list's order as an ascending tuple."""
    if list_name == "labels":  # most used first, then the legacy NOCASE order
        return (-keys[0], ascii_fold(keys[1]), keys[1])
    if list_name in ("releases", "backups", "deliveries"):  # newest first
        return tuple(_Desc(k) for k in keys)
    return tuple(keys)


class _Desc:
    __slots__ = ("v",)

    def __init__(self, v):
        self.v = v

    def __lt__(self, other):
        return self.v > other.v

    def __gt__(self, other):
        return self.v < other.v

    def __eq__(self, other):
        return self.v == other.v


def page_reply(items, next_cursor):
    return {"items": items, "next_cursor": next_cursor}


# ---------------------------------------------------------------- serialisers (explicit allow-lists, §1)

def attribution(principal, agent):
    """Who did something, as every v1 response gives it: {"principal", "agent", "display", "service"}. `display`
    is the server's one rule for the name to show and `service` says the principal is a service token
    (core.who_is_shown, TKT-320); both are added here, when the response is built, and never stored."""
    return core.shown_attribution(principal, agent)


def comment_shown(comment):
    """A comment in the stored shape (core.comment_v1, as its event holds it) for a response."""
    return dict(comment, author=core.with_display(comment["author"]))


def event_shown(event):
    """A feed envelope (the stored attributions) for a response: `display` and `service` on the actor and on the
    author of `data.comment`."""
    out = dict(event, actor=core.with_display(event["actor"]))
    data = event.get("data")
    if isinstance(data, dict) and isinstance(data.get("comment"), dict) and "author" in data["comment"]:
        out["data"] = dict(data, comment=comment_shown(data["comment"]))
    return out


def ticket_v1(row, project_key, statuses):
    st = next((s for s in statuses if s["id"] == row["status"]), None)
    return {
        "key": f"{project_key}-{row['number']}", "project": project_key, "number": row["number"],
        "title": row["title"], "description": row["description"], "status": row["status"],
        "status_label": st["label"] if st else row["status"], "status_kind": st["kind"] if st else None,
        "status_since": row["status_since"], "type": row["type"], "priority": row["priority"],
        "assignee": row["assignee"] or None, "labels": row["labels"], "parent": row["parent"],
        "children": row["children"], "blocked_by": row["blocked_by"], "blocks": row["blocks"],
        "blocked": row["blocked"], "release": row["release_name"] or None, "position": row["position"],
        "comment_count": row["comment_count"], "last_comment_at": row["last_comment_at"],
        "created_by": attribution(row["created_by_principal"], row["created_by"]),
        "created_at": row["created_at"], "updated_at": row["updated_at"], "version": row["version"],
    }


def ticket_by_id(tx, project, ticket_id, statuses=None):
    row = tx.pages.by_ids([ticket_id])[0]
    return ticket_v1(row, project["key"], statuses or statuses_of(tx, project))


class ProjectContext:
    """What a page of projects shares: workflows, counts and versions, each read once."""

    def __init__(self, tx, rows):
        self.workflows = {w["id"]: w for w in tx.workflows.list_by_id()}
        self.counts = tx.pages.project_counts()
        self.versions = tx.versions.of("projects", [r["id"] for r in rows])


def project_v1(tx, p, shared=None):
    shared = shared or ProjectContext(tx, [p])
    wf = shared.workflows[p["workflow_id"]]
    statuses = list(core.parse_statuses(wf["statuses"]))
    have = shared.counts.get(p["id"], {})
    counts = {s["id"]: 0 for s in statuses}
    for status in sorted(have):  # a status outside the workflow still counts, as in the legacy resource
        counts[status] = have[status]
    return {"key": p["key"], "name": p["name"], "description": p["description"], "path": p["path"],
            "archived": bool(p["archived"]), "workflow": {"id": wf["id"], "name": wf["name"]},
            "statuses": statuses, "counts": counts, "total": sum(counts.values()),
            "people": core.agent_names(p["path"]), "created_at": p["created_at"], "updated_at": p["updated_at"],
            "version": shared.versions.get(p["id"], 1)}


def workflow_v1(tx, row, version=None):
    d = core.workflow_dict(tx, row)
    return {"id": d["id"], "name": d["name"], "description": d["description"], "statuses": d["statuses"],
            "visibility": d["visibility"], "builtin": d["builtin"], "used_by": d["used_by"],
            "projects": d["projects"], "usage": d["usage"], "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "version": version if version is not None else tx.versions.get("workflows", row["id"])}


def comment_row_v1(r, ticket_key):
    return comment_shown(core.comment_v1(r["id"], ticket_key, r["author_principal"], r["author"], r["body"],
                                        r["created_at"]))


def history_v1(r):
    field_name, old, new = r["field"], r["old_value"], r["new_value"]
    if field_name == "parent_id":  # keys since revision 0002; an id left over was a ticket already gone (TKT-119)
        field_name = "parent"
        old, new = (v if v and "-" in v else None for v in (old, new))
    return {"id": r["id"], "field": field_name, "old": old, "new": new,
            "actor": attribution(r["actor_principal"], r["actor"]), "created_at": r["created_at"]}


def release_v1(r):
    return {"name": r["name"], "created_at": r["created_at"],
            "created_by": attribution(r["created_by_principal"], r["created_by"]), "ticket_count": r["count"]}


def token_v1(r, user=None):
    """user: the username of the token's owner; None for a service token (ADR-0017 §8)."""
    return {"id": r["id"], "name": r["name"], "scope": r["scope"], "user": user,
            "created_by": attribution(r["principal"], r["agent"]),
            "created_at": r["created_at"], "expires_at": r["expires_at"], "revoked_at": r["revoked_at"],
            "last_used_at": r["last_used_at"]}


def token_owners(tx):
    """{token id: username} for every user's token, from the repositories' existing reads (one per user)."""
    return {t["id"]: u["username"] for u in tx.users.list() for t in tx.tokens.list_for_user(u["id"])}


# ---------------------------------------------------------------- discovery

def get_versions(ctx, tx, req):
    return {"versions": ["v1"]}


def get_openapi(ctx, tx, req):
    return Reply(200, SPEC_BYTES)


def sees_team(ctx):
    """May this caller see what describes the team (TKT-327): who has a portrait, the portraits themselves and the
    workflows' status labels? Anyone with read: a login session, a token, or the `local` caller of token-free
    mode. Not an anonymous caller, and not a session that still holds a one-time password (it is confined to
    /me, ADR-0017 §7)."""
    return scope_allows(ctx.scope, "read") and not (ctx.auth is not None and ctx.auth.must_change)


def team_labels(ctx, tx):
    """Every workflow's status labels by id, for the activity feed; {} for a caller who may not see the team."""
    labels = {}
    if sees_team(ctx):
        for statuses in tx.workflows.all_statuses():
            labels.update({s["id"]: s["label"] for s in core.parse_statuses(statuses)})
    return labels


def get_meta(ctx, tx, req):
    """Open to anyone, so `ui.mcp` carries the checkout's path only with read (TKT-285; as get_health does; ADR-0009 §11, §12),
    and `ui.photos` and `ui.status_labels` are empty for a caller who may not see the team (TKT-327, sees_team):
    the keys stay, so the shape is the same for everyone."""
    labels = team_labels(ctx, tx)
    return {"api_version": API_VERSION, "server_version": core.__version__, "build": core.app_version(),
            "types": list(core.TYPES), "priorities": list(core.PRIORITIES), "status_kinds": list(core.STATUS_KINDS),
            "scopes": list(SCOPES),
            "ui": {"photos": core.face_photos() if sees_team(ctx) else [], "stuck_days": core.STUCK_DAYS, "statuses": core.DEFAULT_STATUSES,
                   "status_labels": labels, "mcp": core.mcp_setup(scope_allows(ctx.scope, "read"))}}


def get_health(ctx, tx, req):
    """ok, version and build for anyone; exposed, backups, database, warnings (TKT-296) and warning_codes
    (TKT-258) with read (ADR-0009 §11; with get_meta, the only handlers allowed to look at the scope, §12)."""
    full = core.health(None, None, {}, {})
    out = {"ok": full["ok"], "version": full["version"], "build": full["build"]}
    if scope_allows(ctx.scope, "read"):
        out.update(exposed=full["exposed"], backups=full["backups"], database=full["database"],
                   warnings=full["warnings"], warning_codes=full["warning_codes"])
    return out


# ---------------------------------------------------------------- projects

def list_projects(ctx, tx, req):
    archived = req.query["archived"] or False
    rows = sorted(tx.projects.list(archived), key=lambda r: (r["name"], r["key"]))
    chunk, nxt = page_of(rows, lambda r: ["name", "key"] if r is None else [r["name"], r["key"]],
                         req.query["cursor"], req.query["limit"], "projects", {"archived": archived})
    shared = ProjectContext(tx, chunk)
    return page_reply([project_v1(tx, p, shared) for p in chunk], nxt)


def create_project(ctx, tx, req):
    b = req.body
    key = b["key"].strip().upper()
    name = b["name"].strip()
    if not name:
        raise invalid("name", "required", "name is required")
    wf = resolve_workflow(tx, b["workflow"]) if b.get("workflow") not in (None, "") else core.builtin_workflow(tx)
    core.check_new_project_key(tx, key)   # retired, then live (A.5, E17; shared with the legacy route)
    core.insert_project(ctx, tx, key, name, b.get("description") or "", b.get("path") or "", wf, ctx.agent)
    return Reply(201, project_v1(tx, tx.projects.get_by_key(key)), location(f"{BASE}/projects/{key}"))


def get_project(ctx, tx, req):
    return project_v1(tx, project_or_404(tx, req.params["key"]))


def update_project(ctx, tx, req):
    b = req.body
    if "name" in b and not b["name"].strip():
        raise invalid("name", "invalid_value", "name can't be empty")
    p = project_or_404(tx, req.params["key"])
    if "path" in b and b["path"] != p["path"]:
        require_admin_field(ctx, "path")
    fields = {f: (b[f].strip() if f == "name" else b[f]) for f in ("name", "description", "path", "archived")
              if f in b}
    core.apply_project_update(ctx, tx, p, fields, ctx.agent or "")
    return project_v1(tx, tx.projects.get_by_id(p["id"]))


def delete_project(ctx, tx, req):
    p = project_or_404(tx, req.params["key"])
    core.remove_project(ctx, tx, p, ctx.agent or "")
    return Reply(204)


def require_admin_field(ctx, name):
    """The field-level rule (A.1): `path` makes the server read its own disk, so setting it needs admin."""
    if not scope_allows(ctx.scope, "admin"):
        raise ApiError(403, f"setting {name} needs the admin scope", code="insufficient_scope", field=name,
                       scope="admin")


def get_board(ctx, tx, req):
    p = project_or_404(tx, req.params["key"])
    statuses = statuses_of(tx, p)
    cols = tx.pages.board(p["id"], [s["id"] for s in statuses], req.query["per_column"], decorate=DECORATIONS)
    return {"project": project_v1(tx, p),
            "columns": [{"status": s["id"], "label": s["label"], "color": s["color"], "kind": s["kind"],
                         "count": cols[s["id"]]["count"],
                         "tickets": [ticket_v1(r, p["key"], statuses) for r in cols[s["id"]]["items"]],
                         "next_cursor": cols[s["id"]]["next_cursor"]} for s in statuses]}


def set_project_workflow(ctx, tx, req):
    b = req.body
    p = project_or_404(tx, req.params["key"])
    wf = resolve_workflow(tx, b["workflow"])
    with field_errors("mapping"):
        core.apply_workflow_switch(ctx, tx, p, wf, b.get("mapping") or {}, ctx.agent or "")
    return project_v1(tx, tx.projects.get_by_id(p["id"]))


# ---------------------------------------------------------------- tickets

def split(value):
    return [v.strip() for v in value.split(",")] if value is not None else []


def list_tickets(ctx, tx, req):
    q = req.query
    p = project_or_404(tx, req.params["key"])
    statuses = statuses_of(tx, p)
    status = []
    for s in split(q["status"]):
        if s:
            with field_errors("status"):
                status.append(core.normalize_status(s, statuses))
    for name, allowed in (("type", core.TYPES), ("priority", core.PRIORITIES)):
        for v in split(q[name]):
            if v and v not in allowed:
                raise invalid(name, "invalid_value", f"{name} must be among {', '.join(allowed)}")
    parent = q["parent"]
    if parent is not None and parent.lower() != "none" and not TICKET_KEY.fullmatch(parent):
        raise invalid("parent", "invalid_format", "parent must be a ticket key or none")
    filters = TicketFilters(
        status=tuple(status), type=tuple(v for v in split(q["type"]) if v),
        priority=tuple(v for v in split(q["priority"]) if v), assignee=tuple(split(q["assignee"])),
        labels=tuple(q["label"]), parent=parent, release=q["release"], q=q["q"],
        updated_since=q["updated_since"], created_since=q["created_since"])
    page = tx.pages.tickets(p["id"], filters, q["sort"], q["cursor"], q["limit"])
    return page_reply([ticket_v1(r, p["key"], statuses) for r in page["items"]], page["next_cursor"])


def clean_labels(raw):
    labels = [s.strip() for s in raw if s.strip()]
    if len(labels) > MAX_LABELS:
        raise invalid("labels", "too_many", f"too many labels ({len(labels)}; at most {MAX_LABELS})")
    return labels


def check_keys(values, name):
    for i, k in enumerate(values):
        if not TICKET_KEY.fullmatch(k.strip()):
            raise invalid(f"{name}[{i}]" if name != "parent" else name, "invalid_format", f"'{k}' is not a ticket key")


def create_ticket(ctx, tx, req):
    b = req.body
    title = b["title"].strip()
    if not title:
        raise invalid("title", "required", "title is required")
    labels = clean_labels(b.get("labels") or [])
    p = project_or_404(tx, req.params["key"])
    statuses = statuses_of(tx, p)
    status = statuses[0]["id"]
    if b.get("status"):
        with field_errors("status"):
            status = core.normalize_status(b["status"], statuses)
    parent_id = None
    if b.get("parent"):
        pp, prow = body_ticket(tx, b["parent"], "parent")
        if pp["id"] != p["id"]:
            raise invalid("parent", "invalid_value", "parent must be in the same project")
        parent_id = prow["id"]
    blocked_by = [k.strip() for k in b.get("blocked_by") or []]
    for k in blocked_by:
        body_ticket(tx, k, "blocked_by")
    row = core.insert_ticket(ctx, tx, p, title, b.get("description") or "", status, b.get("type") or "task",
                             b.get("priority") or "medium", b.get("assignee") or "",
                             core.labels_json(labels, tx, p["id"]), parent_id, blocked_by, ctx.agent or "")
    key = f"{p['key']}-{row['number']}"
    return Reply(201, ticket_by_id(tx, p, row["id"], statuses), location(f"{BASE}/tickets/{key}"))


def get_ticket(ctx, tx, req):
    p, row = ticket_or_404(tx, req.params["key"])
    return ticket_by_id(tx, p, row["id"])


PATCH_FIELDS = ("title", "description", "assignee", "type", "priority", "labels", "parent", "status", "position",
                "release", "blocked_by", "comment")


def update_ticket(ctx, tx, req):
    b = req.body
    if "title" in b and not b["title"].strip():
        raise invalid("title", "invalid_value", "title can't be empty")
    labels = clean_labels(b["labels"]) if "labels" in b else None
    p, row = ticket_or_404(tx, req.params["key"])
    statuses = statuses_of(tx, p)
    patch = {f: b[f] for f in PATCH_FIELDS if f in b}
    if labels is not None:
        patch["labels"] = labels
    if "assignee" in patch:
        patch["assignee"] = patch["assignee"] or ""
    if "release" in patch:
        patch["release"] = patch["release"] or ""
    if "status" in patch:
        with field_errors("status"):
            patch["status"] = core.normalize_status(patch["status"], statuses)
    if patch.get("parent"):
        pp, prow = body_ticket(tx, patch["parent"], "parent")
        if pp["id"] != p["id"]:
            raise invalid("parent", "invalid_value", "parent must be in the same project")
    if "blocked_by" in patch:
        patch["blocked_by"] = [k.strip() for k in patch["blocked_by"]]
        for k in patch["blocked_by"]:
            body_ticket(tx, k, "blocked_by")
    patch["actor"] = ctx.agent or ""
    after = core.apply_ticket_patch(ctx, tx, p, row, patch)
    return ticket_by_id(tx, p, after["id"], statuses)


def delete_ticket(ctx, tx, req):
    p, row = ticket_or_404(tx, req.params["key"])
    core.remove_ticket(ctx, tx, p, row, ctx.agent or "")
    return Reply(204)


def list_comments(ctx, tx, req):
    p, row = ticket_or_404(tx, req.params["key"])
    key = f"{p['key']}-{row['number']}"
    return _id_page(req, "comments", key, lambda after, n: tx.comments.page(row["id"], after, n),
                    lambda r: comment_row_v1(r, key))


def list_history(ctx, tx, req):
    p, row = ticket_or_404(tx, req.params["key"])
    key = f"{p['key']}-{row['number']}"
    return _id_page(req, "history", key, lambda after, n: tx.history.page(row["id"], after, n), history_v1)


def _id_page(req, list_name, ticket_key, fetch, serialise):
    """A page keyed on the row id, in the database (comments and history, oldest first)."""
    fhash = filter_hash({"ticket": ticket_key})
    after = None
    if req.query["cursor"] is not None:
        after = decode_list(req.query["cursor"], list_name, fhash, ("id",))[0]
    limit = req.query["limit"]
    rows = fetch(after, limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    return page_reply([serialise(r) for r in rows],
                      encode_list(list_name, fhash, [rows[-1]["id"]]) if more else None)


def create_comment(ctx, tx, req):
    text = req.body["body"].strip()
    if not text:
        raise invalid("body", "required", "body is required")
    p, row = ticket_or_404(tx, req.params["key"])
    comment = core.add_ticket_comment(ctx, tx, p, row, ctx.agent or "", text, now())
    return Reply(201, comment_shown(comment), location(f"{BASE}/comments/{comment['id']}"))


# ---------------------------------------------------------------- labels and releases

def list_labels(ctx, tx, req):
    p = project_or_404(tx, req.params["key"])
    items = tx.labels.counts(p["id"])
    chunk, nxt = page_of(items, lambda r: ["count", "label"] if r is None else [r["count"], r["label"]],
                         req.query["cursor"], req.query["limit"], "labels", {"project": p["key"]})
    return page_reply(chunk, nxt)


def rename_label(ctx, tx, req):
    old = req.body["from"].strip()
    if not old:
        raise invalid("from", "required", "from is required")
    p = project_or_404(tx, req.params["key"])
    return core.apply_label_rename(ctx, tx, p, old, req.body["to"].strip(), ctx.agent or "")


def released_status(tx, p):
    shipped = core.status_of_kind(statuses_of(tx, p), "released")
    return shipped["id"] if shipped else ""


def list_releases(ctx, tx, req):
    p = project_or_404(tx, req.params["key"])
    rows = tx.releases.list_v1(p["id"], released_status(tx, p))
    chunk, nxt = page_of(rows, lambda r: ["created_at", "id"] if r is None else [r["created_at"], r["id"]],
                         req.query["cursor"], req.query["limit"], "releases", {"project": p["key"]})
    return page_reply([release_v1(r) for r in chunk], nxt)


def create_release(ctx, tx, req):
    b = req.body
    tickets = None
    if "tickets" in b:
        tickets = [k.strip().upper() for k in b["tickets"]]
    name = (b.get("name") or "").strip() or None
    p = project_or_404(tx, req.params["key"])
    name, rows, existed = core.apply_release(ctx, tx, p, tickets, name, b.get("comment") or None, ctx.agent or "")
    release = next(r for r in tx.releases.list_v1(p["id"], released_status(tx, p)) if r["name"] == name)
    out = dict(release_v1(release), tickets=[f"{p['key']}-{r['number']}" for r in rows])
    if existed:
        return Reply(200, out)
    return Reply(201, out, location(f"{BASE}/projects/{p['key']}/releases/{quote(name, safe='')}"))


def release_name_of(segment, project_key):
    """The release name in a path: one segment, percent-decoded once (ADR-0009; `/` arrives as %2F, a space as
    %20), exactly as createRelease's Location quotes it. No trimming or case folding: the stored name must match.
    A segment that isn't UTF-8 names no release: 404."""
    try:
        return unquote(segment, errors="strict")
    except UnicodeDecodeError:
        raise ApiError(404, f"release '{segment}' not found in project {project_key}", code="not_found") from None


def delete_release(ctx, tx, req):
    """TKT-181: remove a release no ticket uses. Check and delete run in this one write transaction (BEGIN
    IMMEDIATE), so no ticket can take the name in between. `in_use` looks at tickets in any status: the list's
    ticket_count only counts the released status, so 0 there doesn't mean unused."""
    p = project_or_404(tx, req.params["key"])
    name = release_name_of(req.params["name"], p["key"])
    if not tx.releases.exists(p["id"], name):
        raise ApiError(404, f"release '{name}' not found in project {p['key']}", code="not_found")
    if tx.releases.in_use(p["id"], name):
        keys = release_ticket_keys(tx, p, name)
        shown = ", ".join(keys[:10]) + (f" and {len(keys) - 10} more" if len(keys) > 10 else "")
        raise ApiError(409, f"release '{name}' is used by {len(keys)} ticket(s) ({shown}); move them to another "
                            "release first", code="in_use")
    tx.releases.delete(p["id"], name)
    core.emit(ctx, tx, "release.deleted", "release", f"{p['key']}/{name}", {"name": name}, now(), p["key"],
              ctx.agent or "")
    return Reply(204)


def release_ticket_keys(tx, p, name):
    """The keys of every ticket of `p` carrying release `name`, any status (the refusal's message only)."""
    keys, cursor = [], None
    while True:
        page = tx.pages.tickets(p["id"], TicketFilters(release=name), "number", cursor, 200, decorate=())
        keys += [f"{p['key']}-{r['number']}" for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return keys


# ---------------------------------------------------------------- workflows

def list_workflows(ctx, tx, req):
    rows = tx.workflows.list_by_id()
    project = req.query["project"]
    if project is not None:
        p = project_or_404(tx, project)
        rows = [w for w in rows if core.workflow_visible(tx, w, p["id"])]
    chunk, nxt = page_of(rows, lambda r: ["id"] if r is None else [r["id"]], req.query["cursor"], req.query["limit"],
                         "workflows", {"project": project.upper() if project else None})
    versions = tx.versions.of("workflows", [w["id"] for w in chunk])
    return page_reply([workflow_v1(tx, w, versions.get(w["id"])) for w in chunk], nxt)


def _check_workflow_body(tx, b, existing=()):
    if "name" in b and not b["name"].strip():
        raise invalid("name", "required", "name is required")
    if "statuses" in b:
        with field_errors("statuses"):
            core.validate_statuses(b["statuses"], existing)
    for i, k in enumerate(b.get("projects") or []):
        if not tx.projects.get_by_key(k):
            raise invalid(f"projects[{i}]", "not_found", f"project '{k}' not found")


def create_workflow(ctx, tx, req):
    b = req.body
    _check_workflow_body(tx, b)
    legacy = {k: b[k] for k in ("name", "description", "statuses", "visibility", "projects") if k in b}
    legacy["actor"] = ctx.agent or ""
    d = core.create_workflow(ctx, tx, {}, legacy)
    return Reply(201, workflow_v1(tx, tx.workflows.get_by_id(d["id"])), location(f"{BASE}/workflows/{d['id']}"))


def get_workflow(ctx, tx, req):
    return workflow_v1(tx, workflow_or_404(tx, req.params["id"]))


def update_workflow(ctx, tx, req):
    b = req.body
    wf = workflow_or_404(tx, req.params["id"])
    wf = core.editable_workflow(tx, wf["id"])
    _check_workflow_body(tx, b, core.parse_statuses(wf["statuses"]))
    legacy = {k: b[k] for k in ("name", "description", "statuses", "visibility", "projects", "mapping") if k in b}
    with field_errors("mapping"):
        core.apply_workflow_update(ctx, tx, wf, legacy, ctx.agent or "")
    return workflow_v1(tx, tx.workflows.get_by_id(wf["id"]))


def delete_workflow(ctx, tx, req):
    wf = workflow_or_404(tx, req.params["id"])
    wf = core.editable_workflow(tx, wf["id"])
    core.remove_workflow(ctx, tx, wf, ctx.agent or "")
    return Reply(204)


# ---------------------------------------------------------------- events (§7; TKT-107's endpoint, on TKT-139's feed)

MAX_EVENTS_PAGE = LIMIT.maximum
HIDDEN_ROUNDS = 3  # feed reads one request makes at most to refill a page whose account events were left out


def _without_account_events(fetch, after, before, order, limit):
    """The feed page for a caller below the admin scope (TKT-248): `account.*` events are left out, here and not
    in the repository, whatever the filters ask for. Event cursors are filter-independent and a page may be short
    or empty while has_more is true (E4), so every cursor stays valid: one an admin got works for a viewer too.
    When a page loses events the next ones are read, at most HIDDEN_ROUNDS reads in all, so `limit=1` still
    answers with the newest visible event when account events sit at the head."""
    items, page = [], None
    for attempt in range(HIDDEN_ROUNDS):
        page = fetch(after, before, limit if attempt == 0 else MAX_EVENTS_PAGE)
        found = page["items"]
        for i, event in enumerate(found):
            if accounts.is_account_event(event["type"]):
                continue
            items.append(event)
            if len(items) == limit:
                if i == len(found) - 1:  # the read's own end: its cursor and has_more hold
                    return dict(page, items=items)
                return {"items": items, "next_cursor": event["id"], "has_more": True}
        if not page["has_more"] or page["next_cursor"] is None:
            break
        after, before = (page["next_cursor"], None) if order == "asc" else (None, page["next_cursor"])
    return dict(page, items=items)


def list_events(ctx, tx, req):
    q = req.query
    order = q["order"] or "asc"
    if q["after"] is not None and q["before"] is not None:
        raise invalid("before", "invalid_value", "after and before can't be combined")
    if q["before"] is not None and order != "desc":
        raise invalid("order", "invalid_value", "before pairs with order=desc")
    if q["after"] is not None and order != "asc":
        raise invalid("order", "invalid_value", "after pairs with order=asc")
    subject = None
    if q["subject"] is not None:
        kind, _, key = q["subject"].partition(":")
        subject = (kind, key.upper() if kind in ("project", "ticket") else key)
    types = tuple(t for t in split(q["type"]) if t)
    epoch = tx.meta.epoch()
    project = q["project"].upper() if q["project"] is not None else None

    def fetch(after, before, limit):
        return tx.events.feed(after=after, before=before, order=order, project=project, types=types,
                              subject=subject, actor=q["actor"], limit=limit, epoch=epoch)

    if scope_allows(ctx.scope, "admin"):
        page = fetch(q["after"], q["before"], q["limit"])
    else:
        page = _without_account_events(fetch, q["after"], q["before"], order, q["limit"])
    if page["next_cursor"] is None:  # desc reached the oldest event: a cursor that keeps answering "nothing more"
        last = page["items"][-1]["id"] if page["items"] else (q["before"] or event_id(epoch, 0))
        page["next_cursor"] = last
    page["items"] = [event_shown(e) for e in page["items"]]
    return page


# ---------------------------------------------------------------- admin: tokens (TKT-84 checks them), backups, export

def _with_pending_use(rows):
    """Token rows with the uses not flushed yet: the lists show them already."""
    pending = core.LAST_USED.pending()
    return [dict(r, last_used_at=max(filter(None, (r["last_used_at"], pending.get(r["id"]))), default=None))
            for r in rows]


def _by_id(r):
    return ["id"] if r is None else [r["id"]]


def list_tokens(ctx, tx, req):
    """Every token, or with `user` (TKT-295) that user's tokens."""
    name = req.query["user"]
    if name is None:
        rows, owners, filters = _with_pending_use(tx.tokens.list()), token_owners(tx), {}
    else:
        try:
            owner = accounts.find_user(tx, name)
        except accounts.AccountError:
            raise invalid("user", "not_found", f"user '{name}' not found") from None
        rows = _with_pending_use(tx.tokens.list_for_user(owner["id"]))
        owners, filters = {r["id"]: owner["username"] for r in rows}, {"user": owner["username"]}
    chunk, nxt = page_of(rows, _by_id, req.query["cursor"], req.query["limit"], "tokens", filters)
    return page_reply([token_v1(r, owners.get(r["id"])) for r in chunk], nxt)


def _expiry(text, at):
    """A token's expires_at as a moment after `at`. The schema's pattern has passed it, but not every text of that
    shape is a date (month 13, 30 February): that is a 400 too, not a crash."""
    try:
        expires = parse_rfc3339(text)
    except ValueError:
        raise invalid("expires_at", "invalid_value", "expires_at is not a date and time") from None
    if expires <= at:
        raise invalid("expires_at", "invalid_value", "expires_at must be in the future")
    return expires


def create_token(ctx, tx, req):
    b = req.body
    name = b["name"].strip()
    if not name:
        raise invalid("name", "required", "name is required")
    if name.lower() == "local":  # the name becomes the principal; `local` is token-free mode's (§4)
        raise invalid("name", "invalid_value", "'local' is reserved for token-free mode; pick another name")
    expires = None
    if b.get("expires_at") is not None:
        expires = _expiry(b["expires_at"], datetime.now(timezone.utc))
    owner = None
    with _account_errors():
        if b.get("user") is not None:  # a user's token: it acts as that user, capped by their role (ADR-0017 §8)
            try:
                owner = accounts.find_user(tx, b["user"])
            except accounts.AccountError:
                raise invalid("user", "not_found", f"user '{b['user']}' not found") from None
        else:  # a service token: its name is its principal, so it can't be a reserved one (TKT-330) or a username
            accounts.check_service_token_name(name)
            accounts.check_token_name_free(tx, name)
    secret = new_secret()
    tid = tx.tokens.create(name, token_hash(secret), b["scope"], ctx.principal, now(), expires, ctx.agent,
                           user_id=owner["id"] if owner else None)
    row = next(r for r in tx.tokens.list() if r["id"] == tid)
    accounts.record_token_created(tx, row, owner["username"] if owner else None, now())
    return Reply(201, dict(token_v1(row, owner["username"] if owner else None), secret=secret),
                 location(f"{BASE}/tokens/{tid}"))


def revoke_token(ctx, tx, req):
    tid = int(req.params["id"]) if re.fullmatch(r"[1-9][0-9]{0,9}", req.params["id"]) else None
    row = next((r for r in tx.tokens.list() if r["id"] == tid), None) if tid else None
    if row is None or not tx.tokens.revoke(tid, now()):
        raise ApiError(404, f"token '{req.params['id']}' not found", code="not_found")
    accounts.record_token_revoked(tx, row, token_owners(tx).get(tid), now())
    return Reply(204)


# ---------------------------------------------------------------- accounts: session, me, users (TKT-243, ADR-0017)
# The rules are lesto/accounts.py's; these are the routes. A password is hashed before any transaction opens (a
# hash takes ~0.3 s and must not hold the write lock), and no route stores, logs or returns one.

class _account_errors:
    """The service layer's refusals as v1 errors."""

    def __enter__(self):
        return self

    def __exit__(self, kind, e, tb):
        if isinstance(e, accounts.AccountError):
            if e.kind == "invalid":
                raise invalid(e.field, e.code, e.message) from None
            if e.kind == "taken":
                raise ApiError(409, e.message, code="already_exists", field=e.field) from None
            if e.kind == "not_found":
                raise ApiError(404, e.message, code="not_found") from None
            raise ApiError(409, e.message, code="conflict") from None
        if isinstance(e, accounts.HashBusy):
            raise ApiError(503, f"unavailable: {e}", code="unavailable",
                           headers={"Retry-After": str(accounts.SHED_RETRY_AFTER)}) from None
        return False


@contextmanager
def _own_write(ctx, sessions_now=False):
    """A write transaction for a route that opens its own (tx "none": it hashes a password first), with what the
    pipeline's has: the lease check, the revision bump, the last-used flush, mark_dirty."""
    if core.EXTERNAL_DB and core.LEASE is not None and core.LEASE.state == "lost":
        core._lease_kick.set()
        raise ApiError(503, "unavailable: this server lost its database lease; writes are paused until it is back",
                       code="unavailable", headers={"Retry-After": "5"})
    with core.STORE.write(ctx, on_commit=core.mark_dirty) as tx:
        yield tx
        tx.meta.bump_revision()
        core.flush_token_uses(tx, sessions_now=sessions_now)


def me_v1(principal, scope, via, user):
    return {"principal": principal, "scope": scope, "auth": via, "user": accounts.public_user(user) if user else None}


@dataclass(frozen=True)
class _Attempt:
    """Who a password check is counted against (the login throttle, ADR-0017 §10 as amended by TKT-294)."""
    name: str      # the username key as submitted: counted the same whether or not such a user exists
    address: str   # the client's address (accounts.client_address)
    exempt: bool   # a valid device cookie for this very name, or LESTO_LOGIN_ALLOW: skips the username's slow
    #                lane and the address block, and is not counted under the address (TKT-325); never the pair


def _attempt(req, username):
    address = accounts.client_address(req.peer, req.headers.get_all("X-Forwarded-For") or [], core.TRUSTED_PROXIES)
    name = accounts.throttle_name(username)
    exempt = accounts.address_in(address, core.LOGIN_ALLOW)
    if not exempt and name:
        marks = accounts.device_cookie_values(req.headers, core.secure_cookies())
        exempt = bool(marks) and accounts.device_known(marks, core.DEVICE_KEY.read(), name)
    return _Attempt(name, address, exempt)


def _throttled(attempt, what="sign-in"):
    """429 while the throttle refuses this attempt. One sentence pair for every key and for a name that exists or
    doesn't, so the answer says nothing about either; the board shows it as it is (TKT-260)."""
    wait = core.LOGIN_THROTTLE.retry_after(attempt.name, attempt.address, attempt.exempt)
    if wait:
        raise ApiError(429, f"Too many {what} attempts. Try again in {wait} s.", code="rate_limited",
                       headers={"Retry-After": str(wait)})


def _failed(attempt, who, user=None):
    """Count a failed password check; a key that crossed its limit with it is reported once: a `login burst:` line
    in the log (core.login_burst) and the `account.login_burst` event (TKT-248; core.LOGIN_BURSTS, which writes
    off this request's path and can only drop the event, never fail the login). `user` is the account's row when
    the attempt aimed at one; a name no account has is kept as a two-character hint only."""
    t = core.LOGIN_THROTTLE
    for burst in t.failed(attempt.name, attempt.address, exempt=attempt.exempt):
        core.login_burst(burst.kind, who, burst.address or "an unknown address", burst.count)
        core.LOGIN_BURSTS.report(burst.kind, burst.address, burst.count,
                                 username=user["username"] if user else None, submitted=attempt.name,
                                 window_seconds=t.SLOW_WINDOW if burst.kind == "username" else t.window)


def _bad_login():
    """One answer for an unknown user, a wrong password and a disabled user."""
    return ApiError(401, "wrong username or password", code="unauthenticated", headers={"WWW-Authenticate": "Bearer"})


def _log_name(username, user):
    """How a failed login names its target in the log: a real account in full, anything else by two characters."""
    if user is not None:
        return f"user '{user['username']}'"
    shown = username[:2] if isinstance(username, str) and accounts.USERNAME.fullmatch(username[:2] or "-") else ""
    return f"an unknown user ('{shown}...')"


def session_cookie(session_id):
    return {"Set-Cookie": accounts.set_cookie(session_id, core.secure_cookies(), core.SESSION_MAX.total_seconds())}


def create_session(ctx, tx, req):
    """Log in: 200 with the caller as GET /me shows it, the session cookie and the device cookie. Throttled per
    (username, client address) and, for a caller without that username's device cookie or an allowed address,
    per client address and per username (the slow lane); an unknown username is counted, and costs the same
    hash, as a known one."""
    username, password = req.body["username"], req.body["password"]
    attempt = _attempt(req, username)
    client = attempt.address
    _throttled(attempt)
    with core.STORE.read(ctx) as rtx:
        user = (rtx.users.by_username_key(accounts.name_key(username)) if accounts.USERNAME.fullmatch(username)
                else None)
        if user is None and rtx.users.count() == 0:
            raise ApiError(409, "this server has no user accounts yet; the first is made at the terminal: "
                                "lesto user add NAME --admin --local (on a service install: "
                                "sudo lesto setup --first-admin)", code="conflict")
    # Login CSRF (ADR-0017 §5 as amended): there is no session yet, but the answer sets one, so another site must
    # not be able to sign a browser in as its own user. The same rule as for a write that rides on a cookie.
    require_same_origin(req.headers, "a login")
    with _account_errors():
        ok = accounts.verify_password(password, user["password_hash"] if user else None)
    if not ok or user["disabled_at"]:
        _failed(attempt, _log_name(username, user), user)
        why = accounts.unusable_hash(user["password_hash"]) if user else None
        core.log(f"login failed for {_log_name(username, user)} from {client or 'an unknown address'}"
                 + (f": {why}" if why else ""))
        raise _bad_login()
    with _account_errors():  # stronger parameters since the hash was made: upgrade it with this login
        upgraded = accounts.hash_password(password) if accounts.needs_upgrade(user["password_hash"]) else None
    session_id, at = accounts.new_session_id(), datetime.now(timezone.utc)
    with _own_write(ctx, sessions_now=True) as wtx:  # sessions_now: last-seen times written, then old ones pruned
        fresh = wtx.users.by_id(user["id"], with_hash=True)
        if fresh is None or fresh["disabled_at"] or fresh["password_hash"] != user["password_hash"]:
            raise _bad_login()  # disabled, or the password changed, since it was checked
        if ctx.auth is not None and ctx.auth.session_hash:  # a login always gets a new id; the old one ends
            wtx.sessions.delete_by_hash(ctx.auth.session_hash)
        wtx.sessions.create(accounts.session_hash(session_id), user["id"], at, at + core.SESSION_MAX)
        if upgraded:
            wtx.users.upgrade_hash(user["id"], upgraded)
        fresh.pop("password_hash")
    core.LOGIN_THROTTLE.succeeded(attempt.name, attempt.address)
    cookies = [session_cookie(session_id)["Set-Cookie"]]  # the session cookie first: what a simple client reads
    device_key = core.DEVICE_KEY.ensure()
    if device_key is not None:
        cookies.append(accounts.set_device_cookie(device_key, fresh["username"], core.secure_cookies()))
    else:
        core.log(f"login: no device cookie for user '{fresh['username']}': {core.DEVICE_KEY.problem}")
    return Reply(200, me_v1(fresh["username"], accounts.role_scope(fresh["role"]), "session", fresh),
                 {"Set-Cookie": cookies})


def delete_session(ctx, tx, req):
    """Log out: the session row goes (its cookie is worthless from the next request) and the cookie is cleared.
    Without a live session there is nothing to end; still 204."""
    if ctx.auth is not None and ctx.auth.session_hash:
        with _own_write(ctx) as wtx:
            wtx.sessions.delete_by_hash(ctx.auth.session_hash)
    return Reply(204, None, {"Set-Cookie": accounts.clear_cookie(core.secure_cookies())})


def get_me(ctx, tx, req):
    user = tx.users.by_id(ctx.auth.user_id) if ctx.auth is not None and ctx.auth.user_id else None
    return me_v1(ctx.principal, ctx.scope, ctx.auth.via if ctx.auth is not None else "none", user)


def change_my_password(ctx, tx, req):
    """The caller's own password, given the current one. Every session of the user ends; a caller with a session
    gets a new one in the same answer."""
    ident, b = ctx.auth, req.body
    if ident is None or ident.user_id is None:
        raise ApiError(409, "this request is not made as a user account, so there is no password to change",
                       code="conflict")
    attempt = _attempt(req, ident.username)
    _throttled(attempt, "password")
    with _account_errors():
        new = accounts.check_password(b["new_password"], "new_password")
    with core.STORE.read(ctx) as rtx:
        user = rtx.users.by_id(ident.user_id, with_hash=True)
    with _account_errors():
        if user is None or not accounts.verify_password(b["current_password"], user["password_hash"]):
            _failed(attempt, f"user '{ident.username}'", user)
            raise invalid("current_password", "invalid_value", "the current password is wrong")
        if new == b["current_password"]:
            raise invalid("new_password", "invalid_value", "the new password must differ from the current one")
        new_hash = accounts.hash_password(new)
    session_id = accounts.new_session_id() if ident.via == "session" else None
    at = datetime.now(timezone.utc)
    with _own_write(ctx) as wtx, _account_errors():
        fresh = wtx.users.by_id(ident.user_id, with_hash=True)
        if fresh is None or fresh["disabled_at"] or fresh["password_hash"] != user["password_hash"]:
            raise ApiError(409, "the account changed meanwhile; try again", code="conflict")
        accounts.set_password(wtx, fresh, new_hash, now(), must_change=False, own=True)
        if session_id:
            wtx.sessions.create(accounts.session_hash(session_id), ident.user_id, at, at + core.SESSION_MAX)
    core.LOGIN_THROTTLE.succeeded(attempt.name, attempt.address)
    return Reply(204, None, session_cookie(session_id) if session_id else {})


def user_path(username):
    return f"{BASE}/users/{quote(username, safe='')}"


def list_users(ctx, tx, req):
    rows = tx.users.list()
    chunk, nxt = page_of(rows, lambda r: ["id"] if r is None else [r["id"]], req.query["cursor"], req.query["limit"],
                         "users", {})
    return page_reply([accounts.public_user(r) for r in chunk], nxt)


def prepare_user(ctx, req):
    """Before the transaction: every check that needs no database, then the hash."""
    b = req.body
    with _account_errors():
        accounts.check_username(b["username"])
        accounts.check_role(b["role"])
        if b.get("display_name") is not None:
            accounts.check_display_name(b["display_name"])
        req.prepared["password_hash"] = accounts.hash_password(accounts.check_password(b["password"]))


def create_user(ctx, tx, req):
    """An admin adds a user and hands over the password; by default it is a one-time password."""
    b = req.body
    must_change = b["must_change_password"] if b.get("must_change_password") is not None else True
    with _account_errors():
        user = accounts.create_user(tx, b["username"], req.prepared["password_hash"], b["role"], now(),
                                    display_name=b.get("display_name") or "", must_change_password=must_change)
    return Reply(201, accounts.public_user(user), location(user_path(user["username"])))


def prepare_user_update(ctx, req):
    b = req.body
    if "username" in b:
        raise invalid("username", "invalid_value", "a username never changes; display_name is the editable name")
    with _account_errors():
        if b.get("role") is not None:
            accounts.check_role(b["role"])
        if b.get("display_name") is not None:
            accounts.check_display_name(b["display_name"])
        if b.get("revoke_tokens") is not None and b.get("password") is None:
            raise invalid("revoke_tokens", "invalid_value", "revoke_tokens goes with a password reset: send "
                                                            "`password` too, or revoke tokens one by one with "
                                                            "DELETE /api/v1/tokens/{id}")
        if b.get("password") is not None:
            req.prepared["password_hash"] = accounts.hash_password(accounts.check_password(b["password"]))


def update_user(ctx, tx, req):
    """Any of display_name, role, disabled, password (a reset: one-time unless must_change_password is false;
    with revoke_tokens the user's tokens are revoked in this same transaction, TKT-256).
    The username never changes, and a user is disabled, never deleted. The last active admin stays one."""
    b = req.body
    with _account_errors():
        user = accounts.find_user(tx, req.params["username"])
        changes = {}  # of role and disabled, for one account.user_updated (TKT-248)
        if b.get("display_name") is not None:
            tx.users.set_display_name(user["id"], accounts.check_display_name(b["display_name"]))
        if b.get("role") is not None:
            changes.update(accounts.set_role(tx, user, b["role"]))
            user = tx.users.by_id(user["id"])
        if "password_hash" in req.prepared:
            own = ctx.auth is not None and ctx.auth.user_id == user["id"]
            must_change = b["must_change_password"] if b.get("must_change_password") is not None else True
            revoked = accounts.set_password(tx, user, req.prepared["password_hash"], now(), must_change=must_change,
                                            keep_session=ctx.auth.session_id if own else None,
                                            revoke_tokens=bool(b.get("revoke_tokens")))
            if b.get("revoke_tokens"):
                core.log(f"{ctx.principal} reset the password of user '{user['username']}' and revoked their "
                         f"{revoked} token(s)")
        if b.get("disabled") is not None:
            changes.update(accounts.set_disabled(tx, user, b["disabled"], now()))
        user = tx.users.by_id(user["id"])
        accounts.record_user_updated(tx, user, changes, now())
        return accounts.public_user(user)


# ---------------------------------------------------------------- own tokens and sessions (TKT-295, ADR-0017 §10)
# Every user manages their own tokens, whatever the role (ADR-0017 §8). These routes act for the caller as a user:
# a service token and token-free mode have no user, 409. Only a login session creates a token, so a stolen token
# can't mint more of them (403 session_required). No route here returns or logs a secret or a hash, except the
# one 201 that shows the new secret once.

MAX_TOKEN_NAME = 100
MAX_TOKEN_DAYS = 3650  # an admin's own token; an admin may also leave the expiry out
# A member's or viewer's own token always expires, at most this far ahead (TKT-318): one year, the longest choice
# of the web form, with a day to spare for a leap year. Tokens made before this rule keep the expiry they have.
MAX_MEMBER_TOKEN_DAYS = 366
MEMBER_EXPIRY_RULE = f"members and viewers must set an expiry, at most {MAX_MEMBER_TOKEN_DAYS} days ahead"
# How many of a user's dead (revoked or expired) tokens are kept and listed; older ones are deleted when that user
# creates a token (TKT-326). Their account.token_created/_revoked events stay: those are the history.
DEAD_TOKEN_TAIL = 20


def _as_user(ctx):
    ident = ctx.auth
    if ident is None or ident.user_id is None:
        raise ApiError(409, "this request is not made as a user (a service token or token-free mode has no user)",
                       code="conflict")
    return ident


def _session_only(ident, what):
    if ident.via != "session":
        raise ApiError(403, f"{what} needs a login session; a token can't do it", code="session_required")


def _live(row, at):
    return not row["revoked_at"] and not (row["expires_at"] and to_utc_second(row["expires_at"]) <= at)


token_live = _live  # `lesto token list --local --json` says live, expired or revoked by the same rule


def list_my_tokens(ctx, tx, req):
    ident = _as_user(ctx)
    rows = _with_pending_use(tx.tokens.list_for_user(ident.user_id))
    chunk, nxt = page_of(rows, _by_id, req.query["cursor"], req.query["limit"], "me/tokens",
                         {"user": ident.username})
    return page_reply([token_v1(r, ident.username) for r in chunk], nxt)


def create_my_token(ctx, tx, req):
    """A token of the caller's own, at most as strong as the caller's role, with the secret in this answer only."""
    ident, b = _as_user(ctx), req.body
    _session_only(ident, "creating a token")
    name = b["name"].strip()
    if not name:
        raise invalid("name", "required", "name is required")
    at = datetime.now(timezone.utc)
    expires = None
    if b.get("expires_at") is not None:
        expires = _expiry(b["expires_at"], at)
    user = tx.users.by_id(ident.user_id)  # the role as it is now, inside this write
    if user is None or user["disabled_at"]:
        raise unauthenticated("this session's user is disabled")
    allowed = accounts.role_scope(user["role"])
    if not scope_allows(allowed, b["scope"]):
        raise invalid("scope", "invalid_value", f"a {user['role']} can create tokens with at most the {allowed} "
                                                f"scope, not {b['scope']}")
    if user["role"] == "admin":
        if expires is not None and expires > at + timedelta(days=MAX_TOKEN_DAYS):
            raise invalid("expires_at", "invalid_value",
                          f"expires_at may be at most {MAX_TOKEN_DAYS} days ahead; leave it out for no expiry")
    elif expires is None:  # only an admin's own token may never expire (TKT-318)
        raise invalid("expires_at", "required", MEMBER_EXPIRY_RULE)
    elif expires > at + timedelta(days=MAX_MEMBER_TOKEN_DAYS):
        raise invalid("expires_at", "invalid_value", MEMBER_EXPIRY_RULE)
    live = [r for r in tx.tokens.list_for_user(ident.user_id) if _live(r, at)]
    if any(r["name"].casefold() == name.casefold() for r in live):
        raise ApiError(409, f"you already have a token named '{name}'; revoke it or pick another name",
                       code="already_exists", field="name")
    if len(live) >= core.MAX_TOKENS_PER_USER:
        raise ApiError(409, f"you have {len(live)} tokens, the most a user may have "
                            f"(LESTO_MAX_TOKENS_PER_USER={core.MAX_TOKENS_PER_USER}); revoke one first",
                       code="conflict")
    tx.tokens.prune_dead(user["id"], at, DEAD_TOKEN_TAIL)  # same transaction: a failed create deletes nothing
    secret = new_secret()
    tid = tx.tokens.create(name, token_hash(secret), b["scope"], user["username"], now(), expires, ctx.agent,
                           user_id=user["id"])
    row = next(r for r in tx.tokens.list_for_user(user["id"]) if r["id"] == tid)
    accounts.record_token_created(tx, row, user["username"], now())
    core.log(f"user '{user['username']}' created their token {tid} (scope {b['scope']})")
    return Reply(201, dict(token_v1(row, user["username"]), secret=secret), location(f"{BASE}/me/tokens/{tid}"))


def revoke_my_token(ctx, tx, req):
    """Revoke one of the caller's own tokens, also the one this request came with. Someone else's id is a 404,
    like an id that doesn't exist."""
    ident, tid = _as_user(ctx), req.params["id"]
    mine = re.fullmatch(r"[1-9][0-9]{0,9}", tid) and next(
        (r for r in tx.tokens.list_for_user(ident.user_id) if r["id"] == int(tid)), None)
    if not mine or not tx.tokens.revoke(int(tid), now()):
        raise ApiError(404, f"token '{tid}' not found", code="not_found")
    accounts.record_token_revoked(tx, mine, ident.username, now())
    core.log(f"user '{ident.username}' revoked their token {tid}")
    return Reply(204)


def end_my_other_sessions(ctx, tx, req):
    """Sign out everywhere else: every session of the caller ends except the one this request came with."""
    ident = _as_user(ctx)
    _session_only(ident, "ending your other sessions")
    ended = tx.sessions.delete_for_user(ident.user_id, except_id=ident.session_id)
    user = tx.users.by_id(ident.user_id)
    if user is not None:
        accounts.record_sessions_revoked(tx, user, ended, now())
    core.log(f"user '{ident.username}' ended their {ended} other session(s)")
    return Reply(204)


def end_user_sessions(ctx, tx, req):
    """An admin signs a user out everywhere: all of that user's sessions end. Tokens are not touched."""
    with _account_errors():
        user = accounts.find_user(tx, req.params["username"])
    ended = tx.sessions.delete_for_user(user["id"])
    accounts.record_sessions_revoked(tx, user, ended, now())
    core.log(f"{ctx.principal} ended the {ended} session(s) of user '{user['username']}'")
    return Reply(204)


# ---------------------------------------------------------------- people and project owners (TKT-231)
# A person is a notification recipient (a project's business owner), not an account. Every route is admin: a
# person carries a Telegram chat id. Nothing here returns the bot token, and no route emits an event.

PERSON_NAME_MAX = 60
MAX_ALIASES = 20
MAX_PERSON_PROJECTS = 100


def person_v1(p):
    return {"name": p["name"], "telegram_chat_id": p["chat_id"], "enabled": p["enabled"], "aliases": p["aliases"],
            "projects": p["projects"], "created_at": p["created_at"]}


def person_path(name):
    return f"{BASE}/people/{quote(name, safe='')}"


def check_person_name(value, field_name="name"):
    """A name that is safe as one path segment: 1-60 characters, no `/`, no control characters, no space at
    either end."""
    if not value or len(value) > PERSON_NAME_MAX or value != value.strip() or "/" in value or any(
            ord(c) < 32 or ord(c) == 127 for c in value):
        raise invalid(field_name, "invalid_format", f"{field_name} must be 1-{PERSON_NAME_MAX} characters, without "
                                                    "'/' or control characters, and not start or end with a space")
    return value


def person_or_404(tx, segment):
    """The person a path names: one segment, percent-decoded once, matched without case."""
    try:
        name = unquote(segment, errors="strict")
    except UnicodeDecodeError:
        name = None
    person = tx.people.get(name) if name else None
    if person is None:
        raise ApiError(404, f"person '{segment}' not found", code="not_found")
    return person


def _aliases(b):
    aliases = b["aliases"]
    if len(aliases) > MAX_ALIASES:
        raise invalid("aliases", "out_of_range", f"at most {MAX_ALIASES} aliases")
    for i, alias in enumerate(aliases):
        if not alias.strip() or alias != alias.strip():
            raise invalid(f"aliases[{i}]", "invalid_format", "an alias can't be empty or start or end with a space")
    return aliases


def _person_projects(b):
    if len(b["projects"]) > MAX_PERSON_PROJECTS:
        raise invalid("projects", "out_of_range", f"at most {MAX_PERSON_PROJECTS} projects")
    return b["projects"]


class _people_errors:
    """The repository's refusals as v1 errors: 409 already_exists, 400 validation_failed on projects / names."""

    def __enter__(self):
        return self

    def __exit__(self, kind, e, tb):
        if isinstance(e, NameTaken):
            raise ApiError(409, f"a person named '{e}' exists", code="already_exists", field="name") from None
        if isinstance(e, UnknownProject):
            raise invalid("projects", "invalid_value", f"there is no project '{e.key}'") from None
        if isinstance(e, UnknownPerson):
            raise invalid("names", "invalid_value", f"there is no person '{e.name}'") from None
        return False


def _people_page(req, rows):
    rows = sorted(rows, key=lambda p: p["id"])
    chunk, nxt = page_of(rows, lambda p: ["id"] if p is None else [p["id"]], req.query["cursor"], req.query["limit"],
                         "people", {})
    return page_reply([person_v1(p) for p in chunk], nxt)


def list_people(ctx, tx, req):
    return _people_page(req, tx.people.list())


def create_person(ctx, tx, req):
    b = req.body
    name = check_person_name(b["name"])
    with _people_errors():
        tx.people.create(name, b["telegram_chat_id"], _aliases(b) if "aliases" in b else [],
                         _person_projects(b) if "projects" in b else [], now())
    return Reply(201, person_v1(tx.people.get(name)), location(person_path(name)))


def update_person(ctx, tx, req):
    b = req.body
    person = person_or_404(tx, req.params["name"])
    changes = {}
    if b.get("name") is not None:
        changes["new_name"] = check_person_name(b["name"])
    if b.get("telegram_chat_id") is not None:
        changes["chat_id"] = b["telegram_chat_id"]
    if b.get("enabled") is not None:
        changes["enabled"] = b["enabled"]
    if b.get("aliases") is not None:
        changes["aliases"] = _aliases(b)
    if b.get("projects") is not None:
        changes["projects"] = _person_projects(b)
    with _people_errors():
        return person_v1(tx.people.update(person["name"], **changes))


def delete_person(ctx, tx, req):
    tx.people.delete(person_or_404(tx, req.params["name"])["name"])
    return Reply(204)


def list_project_owners(ctx, tx, req):
    p = project_or_404(tx, req.params["key"])
    return _people_page(req, tx.people.owners_of(p["key"]))


def set_project_owners(ctx, tx, req):
    p = project_or_404(tx, req.params["key"])
    names = req.body["names"]
    if len(names) > MAX_PERSON_PROJECTS:
        raise invalid("names", "out_of_range", f"at most {MAX_PERSON_PROJECTS} names")
    with _people_errors():
        tx.people.set_project_owners(p["key"], names)
    return page_reply([person_v1(o) for o in sorted(tx.people.owners_of(p["key"]), key=lambda o: o["id"])], None)


def list_person_deliveries(ctx, tx, req):
    """What the notifier did for this person, newest first (the log keeps the newest 500)."""
    person = person_or_404(tx, req.params["name"])
    rows = tx.people.recent_log(person["name"], limit=1000)
    chunk, nxt = page_of(rows, lambda r: ["id"] if r is None else [r["id"]], req.query["cursor"], req.query["limit"],
                         "deliveries", {"person": person["id"]})
    epoch = tx.meta.epoch()
    return page_reply([{"event_id": event_id(epoch, r["event_seq"]), "outcome": r["outcome"], "detail": r["detail"],
                        "created_at": r["created_at"]} for r in chunk], nxt)


def send_person_test(ctx, tx, req):
    """One real message through the sender, also to a disabled person. No transaction is open while it is sent,
    and nothing is written: no log row, no cursor change."""
    with core.STORE.read(ctx) as rtx:
        person = person_or_404(rtx, req.params["name"])
    if core.TELEGRAM_TOKEN is None:
        raise ApiError(409, "no Telegram bot token is configured: set LESTO_TELEGRAM_TOKEN_FILE and restart",
                       code="conflict")
    sent, detail_text = core.send_test_message(person)
    return {"sent": sent, "detail": detail_text}


def _backup_item(f):
    stamp = core._snapshot_time(f) if f.suffix == ".db" else core._export_time(f)
    st = f.stat()
    when = stamp.astimezone(timezone.utc) if stamp else datetime.fromtimestamp(st.st_mtime, timezone.utc)
    return {"file": f.name, "bytes": st.st_size, "created_at": when.strftime("%Y-%m-%dT%H:%M:%SZ")}


def list_backups(ctx, tx, req):
    files = core.list_exports() if core.EXTERNAL_DB else core.list_backups()
    items = []
    for f in files:
        try:
            items.append(_backup_item(f))
        except OSError:  # pruned meanwhile
            continue
    chunk, nxt = page_of(items, lambda r: ["file"] if r is None else [_stamp_key(r["file"])], req.query["cursor"],
                         req.query["limit"], "backups", {})
    return page_reply(chunk, nxt)


def _stamp_key(name):
    """A snapshot's order key: its name without the prefix (YYYYmmdd-HHMMSS sorts as time), as list_backups does."""
    stem = name.rsplit(".", 1)[0]
    return core._strip_prefix(stem) or (stem[len(core.EXPORT_PREFIX):] if stem.startswith(core.EXPORT_PREFIX)
                                        else stem)


def create_backup(ctx, tx, req):
    """Under the write lock with no transaction open (tx "lock"), like the legacy POST /backups."""
    name = core.backup_now(ctx, None, {}, {})["backup"]
    folder = core.EXPORTS_DIR if core.EXTERNAL_DB else core.BACKUP_DIR
    return Reply(201, _backup_item(folder / name))


def _as_stored(resource, field):
    """`resource` with the attribution in `field` as it is stored: {"principal", "agent"}, no `display` or `service`. The
    export is a document of the data, written once and read back later; `display` is how a response shows it."""
    by = resource[field]
    return dict(resource, **{field: {"principal": by["principal"], "agent": by["agent"]}})


def export_all(ctx, tx, req):
    projects = []
    for p in tx.projects.list_by_key():
        shared = ProjectContext(tx, [p])
        d = project_v1(tx, p, shared)
        d = {k: d[k] for k in ("key", "name", "description", "path", "archived", "workflow", "created_at",
                               "updated_at", "version")}
        statuses = statuses_of(tx, p)
        tickets, cursor = [], None
        while True:
            page = tx.pages.tickets(p["id"], None, "number", cursor, 200)
            for r in page["items"]:
                t = _as_stored(ticket_v1(r, p["key"], statuses), "created_by")
                t["comments"] = [_as_stored(comment_row_v1(c, t["key"]), "author")
                                 for c in _all(tx.comments.page, r["id"])]
                t["history"] = [_as_stored(history_v1(h), "actor") for h in _all(tx.history.page, r["id"])]
                tickets.append(t)
            cursor = page["next_cursor"]
            if cursor is None:
                break
        d["tickets"] = tickets
        d["releases"] = [_as_stored(release_v1(r), "created_by")
                         for r in tx.releases.list_v1(p["id"], released_status(tx, p))]
        projects.append(d)
    workflows = tx.workflows.list_by_id()
    versions = tx.versions.of("workflows", [w["id"] for w in workflows])
    return {"exported_at": now(), "api_version": API_VERSION, "projects": projects,
            "workflows": [workflow_v1(tx, w, versions.get(w["id"])) for w in workflows],
            "retired_project_keys": tx.projects.retired_keys()}


def _all(page_fn, ticket_id):
    out, after = [], None
    while True:
        rows = page_fn(ticket_id, after, 1000)
        out += rows
        if len(rows) < 1000:
            return out
        after = rows[-1]["id"]


# ---------------------------------------------------------------- the route table (ADR-0009 §12)

STATUS_FILTERS = (Param("status"), Param("type"), Param("priority"), Param("assignee", max_length=1000),
                  Param("label", repeatable=True, max_length=64), Param("parent"), Param("release", max_length=60),
                  Param("q", max_length=300), Param("updated_since", "timestamp"),
                  Param("created_since", "timestamp"),
                  Param("sort", "enum", values=("number", "-number", "updated_at", "-updated_at", "position",
                                                "-position"), default="number"))
LIST = (LIMIT, CURSOR)

ROUTES = [
    Route("GET", "/api", "none", get_versions),
    Route("GET", f"{BASE}/openapi.json", "none", get_openapi),
    Route("GET", f"{BASE}/meta", "none", get_meta, tx="read"),
    Route("GET", f"{BASE}/health", "none", get_health),
    Route("GET", f"{BASE}/projects", "read", list_projects, (Param("archived", "bool"),) + LIST, tx="read"),
    Route("POST", f"{BASE}/projects", "write", create_project, admin_fields=("path",), status=201),
    Route("GET", f"{BASE}/projects/{{key}}", "read", get_project, tx="read"),
    Route("PATCH", f"{BASE}/projects/{{key}}", "write", update_project, admin_fields=("path",)),
    Route("DELETE", f"{BASE}/projects/{{key}}", "admin", delete_project, (ACTOR,), status=204),
    Route("GET", f"{BASE}/projects/{{key}}/board", "read", get_board,
          (Param("per_column", "int", minimum=1, maximum=200, default=50),), tx="read"),
    Route("PUT", f"{BASE}/projects/{{key}}/workflow", "admin", set_project_workflow),
    Route("GET", f"{BASE}/projects/{{key}}/tickets", "read", list_tickets, STATUS_FILTERS + LIST, tx="read"),
    Route("POST", f"{BASE}/projects/{{key}}/tickets", "write", create_ticket, status=201),
    Route("GET", f"{BASE}/tickets/{{key}}", "read", get_ticket, tx="read"),
    Route("PATCH", f"{BASE}/tickets/{{key}}", "write", update_ticket),
    Route("DELETE", f"{BASE}/tickets/{{key}}", "write", delete_ticket, (ACTOR,), status=204),
    Route("GET", f"{BASE}/tickets/{{key}}/comments", "read", list_comments, LIST, tx="read"),
    Route("POST", f"{BASE}/tickets/{{key}}/comments", "write", create_comment, status=201),
    Route("GET", f"{BASE}/tickets/{{key}}/history", "read", list_history, LIST, tx="read"),
    Route("GET", f"{BASE}/projects/{{key}}/labels", "read", list_labels, LIST, tx="read"),
    Route("POST", f"{BASE}/projects/{{key}}/labels/rename", "write", rename_label),
    Route("GET", f"{BASE}/projects/{{key}}/releases", "read", list_releases, LIST, tx="read"),
    Route("POST", f"{BASE}/projects/{{key}}/releases", "write", create_release, status=201),
    Route("DELETE", f"{BASE}/projects/{{key}}/releases/{{name}}", "write", delete_release, (ACTOR,), status=204),
    Route("GET", f"{BASE}/workflows", "read", list_workflows,
          (Param("project", pattern=r"[A-Za-z][A-Za-z0-9]{1,9}"),) + LIST, tx="read"),
    Route("POST", f"{BASE}/workflows", "admin", create_workflow, status=201),
    Route("GET", f"{BASE}/workflows/{{id}}", "read", get_workflow, tx="read"),
    Route("PATCH", f"{BASE}/workflows/{{id}}", "admin", update_workflow),
    Route("DELETE", f"{BASE}/workflows/{{id}}", "admin", delete_workflow, (ACTOR,), status=204),
    Route("GET", f"{BASE}/tokens", "admin", list_tokens, (Param("user", max_length=60),) + LIST, tx="read"),
    Route("POST", f"{BASE}/tokens", "admin", create_token, status=201, idempotent=False),
    Route("DELETE", f"{BASE}/tokens/{{id}}", "admin", revoke_token, (ACTOR,), status=204),
    # accounts (TKT-243, ADR-0017 §10). session and me/password open their own transactions (tx "none") after
    # the password hash; none of the four that take a password stores an Idempotency-Key.
    Route("POST", f"{BASE}/session", "none", create_session, tx="none", idempotent=False),
    Route("DELETE", f"{BASE}/session", "none", delete_session, tx="none", status=204),
    Route("GET", f"{BASE}/me", "read", get_me, tx="read"),
    Route("POST", f"{BASE}/me/password", "read", change_my_password, tx="none", status=204, idempotent=False),
    # own tokens and sessions (TKT-295): scope read, so every role; the handlers need a user, and a session
    # where the design says so. me/tokens stores no Idempotency-Key: the answer holds the secret.
    Route("GET", f"{BASE}/me/tokens", "read", list_my_tokens, LIST, tx="read"),
    Route("POST", f"{BASE}/me/tokens", "read", create_my_token, status=201, idempotent=False),
    Route("DELETE", f"{BASE}/me/tokens/{{id}}", "read", revoke_my_token, (ACTOR,), status=204),
    Route("DELETE", f"{BASE}/me/sessions", "read", end_my_other_sessions, (ACTOR,), status=204),
    Route("GET", f"{BASE}/users", "admin", list_users, LIST, tx="read"),
    Route("POST", f"{BASE}/users", "admin", create_user, status=201, prepare=prepare_user, idempotent=False),
    Route("PATCH", f"{BASE}/users/{{username}}", "admin", update_user, prepare=prepare_user_update,
          idempotent=False),
    Route("DELETE", f"{BASE}/users/{{username}}/sessions", "admin", end_user_sessions, (ACTOR,), status=204),
    # people and project owners (TKT-231): notification recipients; admin only (chat ids)
    Route("GET", f"{BASE}/people", "admin", list_people, LIST, tx="read"),
    Route("POST", f"{BASE}/people", "admin", create_person, status=201),
    Route("PATCH", f"{BASE}/people/{{name}}", "admin", update_person),
    Route("DELETE", f"{BASE}/people/{{name}}", "admin", delete_person, (ACTOR,), status=204),
    Route("GET", f"{BASE}/people/{{name}}/deliveries", "admin", list_person_deliveries, LIST, tx="read"),
    Route("POST", f"{BASE}/people/{{name}}/test", "admin", send_person_test, tx="none"),
    Route("GET", f"{BASE}/projects/{{key}}/owners", "admin", list_project_owners, LIST, tx="read"),
    Route("PUT", f"{BASE}/projects/{{key}}/owners", "admin", set_project_owners),
    Route("GET", f"{BASE}/backups", "admin", list_backups, LIST),
    Route("POST", f"{BASE}/backups", "admin", create_backup, tx="lock", status=201),
    Route("GET", f"{BASE}/export", "admin", export_all, tx="read"),
    # the change feed (TKT-107), on TKT-139's EventsRepo.feed; every write appends its events (server.emit)
    Route("GET", f"{BASE}/events", "read", list_events,
          (Param("after", "event", allow_now=True), Param("before", "event"),
           Param("order", "enum", values=("asc", "desc")), Param("project", max_length=10), Param("type"),
           Param("subject", pattern=r"[a-z_]+:.+"), Param("actor", max_length=100), LIMIT), tx="read"),
]


# Spec operations whose own ticket routes them. Until then they are unrouted (404), never half-routed, so the
# contract suite (TKT-108) keeps them on its shrink-only pending list. Their routes are ready here: moving one
# into ROUTES is the whole change (the table-vs-spec test then expects it there).
PENDING = {
}
PENDING_TICKETS = {}


def operation(route):
    return SPEC["paths"][route.template][route.method.lower()]


def body_schema_of(route):
    rb = operation(route).get("requestBody")
    return rb["content"]["application/json"]["schema"] if rb else None


BODY_SCHEMAS = {id(r): body_schema_of(r) for r in ROUTES + list(PENDING.values())}


# ---------------------------------------------------------------- the request pipeline (A.1)

# "Bearer <token>": the scheme is case-insensitive (RFC 7235); the token is one run of visible ASCII (no spaces).
_BEARER = re.compile(r"[Bb][Ee][Aa][Rr][Ee][Rr][ \t]+([!-~]{1,512})[ \t]*")


def unauthenticated(message):
    """401 unauthenticated + WWW-Authenticate: Bearer (ADR-0009 §4). The message never quotes the token."""
    return ApiError(401, message, code="unauthenticated", headers={"WWW-Authenticate": "Bearer"})


def new_secret():
    """A token's secret: 32 random bytes, URL-safe. Opaque; the prefix is cosmetic, for secret scanners (§2)."""
    return "lsto_" + secrets.token_urlsafe(32)


def token_hash(secret):
    """What the tokens table stores: the SHA-256 hex of the secret (ADR-0009 §4; a high-entropy secret needs no
    slow hash). Looking the token up by this hash in a unique index is the comparison: the database matches whole
    digests of attacker-unknown preimages, so timing reveals nothing about the secret."""
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


NO_CREDENTIALS = "this server requires a login or a token: Authorization: Bearer <token>"
# What a session with a one-time password may still call (besides the routes that need no scope).
PASSWORD_CHANGE_ROUTES = (get_me, change_my_password)


def no_credentials(ctx):
    """The 401 for a caller without a scope: a login or a token is needed, or (TKT-328) token-free mode would have
    answered but the request came through a proxy, and then the message says what the operator has to set."""
    proxied = ctx.auth is not None and ctx.auth.proxied
    return unauthenticated(accounts.PROXIED_MESSAGE if proxied else NO_CREDENTIALS)


def authenticate(headers, request_id, method="GET", peer=None, request_version=None):
    """A.1 step 6, for v1 and the legacy /api: the principal and scope of this request (ADR-0017 §6).

    1. Any Authorization header is checked, on every route (token-free ones included): one header, the Bearer
       scheme, a token that exists, isn't revoked and hasn't expired, else 401. A presented token is never
       ignored, so a bad one never falls back to a session or to token-free mode. A user's token acts as that
       user with at most the scope of the user's role, read now; a disabled user's token is 401. A token without
       a user is a service token: its principal is its name.
    2. Else a session cookie: the row is read now, never cached, so logout, a password change, disabling and a
       role change apply to this request. A cookie that names no live session is ignored (browsers keep stale
       ones). A request with a session that is not a GET must come from this site (ADR-0017 §5), else 403.
    3. Else token-free mode where it holds (core.auth_required() is false: a loopback bind, no user yet): the
       caller is `local` with admin scope, unless the request looks proxied (TKT-328, accounts.looks_proxied: a
       forwarding header, or a request line that isn't HTTP/1.1, which is `request_version`; None for a caller
       that has none). Then it is anonymous, as in 4, and the 401 says to set LESTO_PUBLIC_URL. `tailscale
       serve` is the exception: its Host is the tailnet name.
    4. Else anonymous (scope None): the pipeline answers 401 on every route that needs a scope.
    Uses are noted in memory; last_used_at and last_seen_at are flushed later."""
    def context(principal, scope, identity):
        return core.RequestContext(principal=principal, agent=None, request_id=request_id, scope=scope,
                                   auth=identity)

    values = headers.get_all("Authorization") or []
    if values:
        if len(values) > 1:
            raise unauthenticated("send one Authorization header")
        m = _BEARER.fullmatch(values[0])
        if not m:
            raise unauthenticated("use Authorization: Bearer <token>")
        row = _token_row(token_hash(m.group(1)))
        if row is None:
            raise unauthenticated("invalid token")
        if row["revoked_at"]:
            raise unauthenticated("this token was revoked")
        if row["expires_at"] and to_utc_second(row["expires_at"]) <= datetime.now(timezone.utc):
            raise unauthenticated("this token has expired")
        if row["user_id"] is None:
            found = context(row["name"], row["scope"], Identity("token"))
        elif row["owner_disabled_at"]:
            raise unauthenticated("this token's user is disabled")
        else:
            found = context(row["owner_username"], accounts.capped_scope(row["scope"], row["owner_role"]),
                            Identity("token", user_id=row["user_id"], username=row["owner_username"]))
        core.LAST_USED.note(row["id"], datetime.now(timezone.utc))
        return found
    session_id = accounts.cookie_value(headers, core.secure_cookies())
    session = _session_row(session_id) if session_id is not None else None
    if session is not None:
        if method not in ("GET", "HEAD", "OPTIONS"):
            require_same_origin(headers)
        core.LAST_SEEN.note(session["id"], datetime.now(timezone.utc))
        return context(session["username"], accounts.role_scope(session["role"]),
                       Identity("session", user_id=session["user_id"], username=session["username"],
                                session_id=session["id"], session_hash=accounts.session_hash(session_id),
                                must_change=bool(session["must_change_password"])))
    if core.auth_required():
        return context(None, None, Identity("anonymous"))
    host = headers.get("Host")
    signal = accounts.looks_proxied(headers, request_version, host, core.PUBLIC_URL_PARTS)
    if signal is not None:
        core.PROXIED_LOG.note(signal, host)
        return context(None, None, Identity("anonymous", proxied=signal))
    return context("local", "admin", Identity("none"))


def _rate_limited(verdict, quota):
    """Note the bucket's numbers for the response headers; 429 rate_limited + Retry-After when it is empty."""
    if verdict is None:
        return
    if not verdict.allowed:
        raise ApiError(429, verdict.message(), code="rate_limited", headers=verdict.headers())
    quota.clear()
    quota.update(verdict.headers())


def limit_address(headers, peer, quota):
    """TKT-111 (ADR-0009 §10), for v1 and the legacy /api, before authenticate(): one request from this client
    address's bucket, a flood guard. Nothing here touches the database, so a flood of bad tokens costs a
    dictionary lookup. The address is the peer, or behind a trusted proxy what X-Forwarded-For says
    (accounts.client_address: a header from anyone else is ignored). Not counted: a request from this machine
    itself that presents no credentials, which in token-free mode is the `local` caller."""
    limiter = core.RATE_LIMITER
    if not limiter.limits("addr"):
        return
    client = accounts.client_address(peer, headers.get_all("X-Forwarded-For") or [], core.TRUSTED_PROXIES)
    if (ratelimit.is_loopback(client) and not headers.get_all("Authorization")
            and accounts.cookie_value(headers, core.secure_cookies()) is None):
        return
    _rate_limited(limiter.check(ratelimit.address_key(client), "addr"), quota)


def limit_principal(ctx, method, quota):
    """After authenticate(): one request from the principal's read or write bucket. A token or a session has one;
    the `local` caller of token-free mode and an anonymous caller have none."""
    if ctx.auth is None or ctx.auth.via not in ("token", "session") or not ctx.principal:
        return
    kind = ratelimit.request_class(method)
    _rate_limited(core.RATE_LIMITER.check(ratelimit.principal_key(ctx.principal, kind), kind), quota)


def require_same_origin(headers, what="a change made with a session cookie"):
    """ADR-0017 §5, CSRF without a token: a cookie is ambient, so a write that rides on one must say it comes
    from this site: `Sec-Fetch-Site: same-origin` where the browser sends it, else an `Origin` that is this site's
    by scheme, host and port (TKT-258: the origin of LESTO_PUBLIC_URL, or an allowed host with the request's own
    scheme and port; the host alone let another port or plain http on the same name pass). (A Bearer token is not
    ambient and needs neither.)"""
    site, origin = headers.get("Sec-Fetch-Site"), headers.get("Origin")
    if site is not None:
        ok = site.strip().lower() == "same-origin"
    else:
        ok = origin is not None and core.origin_is_this_site(origin, headers.get("Host"))
    if not ok:
        raise ApiError(403, f"{what} must come from this site (Origin or Sec-Fetch-Site: same-origin)",
                       code="origin_not_allowed")


def require_password_changed(ctx, route):
    """A session whose user holds a one-time password may only look at itself and change the password
    (ADR-0017 §7). route None: the legacy /api, where nothing is exempt."""
    if ctx.auth is None or not ctx.auth.must_change:
        return
    if route is not None and (route.scope == "none" or route.handler in PASSWORD_CHANGE_ROUTES):
        return
    raise ApiError(403, "change your one-time password first: POST /api/v1/me/password",
                   code="insufficient_scope", scope=route.scope if route is not None else None)


def _lookup(what, read):
    """One credential row, read now (never cached), or a 503 when the database can't be asked: a presented
    credential is never waved through."""
    if (core.EXTERNAL_DB and not core.DB_STATUS["connected"]) or not core.SCHEMA_STATE.serving:
        raise ApiError(503, f"unavailable: the {what} can't be checked now; try again", code="unavailable",
                       headers={"Retry-After": "5"})
    try:
        with core.STORE.read(core.SYSTEM_CTX) as tx:
            return read(tx)
    except (core.StoreBusy, core.StoreUnavailable):
        raise
    except Exception as e:  # a driver's message quotes the bound parameters: the hash must not reach the log
        raise RuntimeError(f"{what} lookup failed ({type(e).__name__})") from None


def _token_row(secret_hash):
    """The token and, for a user's token, its owner's username, role and disabled_at (one query)."""
    return _lookup("token", lambda tx: tx.tokens.by_hash_with_owner(secret_hash))


def _session_row(session_id):
    """The live session this cookie names, with its user, or None: unknown, past its absolute lifetime, idle too
    long (the buffered last use counts), or its user disabled. On an instance that has never seen a user, a cookie
    is not looked up while the database can't be asked (health must answer in every schema state)."""
    serving = core.SCHEMA_STATE.serving and not (core.EXTERNAL_DB and not core.DB_STATUS["connected"])
    if not serving and not core._users_seen:
        return None
    row = _lookup("session", lambda tx: tx.sessions.by_hash_with_user(accounts.session_hash(session_id)))
    if row is None or row["user_disabled_at"]:
        return None
    at = datetime.now(timezone.utc)
    last = max(filter(None, (row["last_seen_at"], core.LAST_SEEN.pending().get(row["id"]))))
    if to_utc_second(row["expires_at"]) <= at or to_utc_second(last) + core.SESSION_IDLE <= at:
        return None
    return row


def request_hash(route, params, body):
    """A.3: sha256 over method, route template, canonical path params (keys upper-cased) and canonical JSON body."""
    canon = {k: (v.upper() if k == "key" else v) for k, v in params.items()}
    text = "\n".join((route.method, route.template, _canonical(canon), _canonical(body)))
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def idempotency_ttl():
    try:
        return int(core.env("IDEMPOTENCY_TTL_SECONDS", "86400"))
    except ValueError:
        return 86400


@dataclass
class Outcome:
    status: int
    body: bytes = b""
    headers: dict = field(default_factory=dict)
    close: bool = False


def encode(payload):
    return payload if isinstance(payload, bytes) else json.dumps(payload, indent=1).encode()


def handle(method, target, headers, rfile, peer=None, request_version=None):
    """One v1 request, start to end (A.1). Returns an Outcome for the transport to send: status, body bytes and
    headers (API-Version and Request-Id are added by the transport). `request_version` is the request line's
    ("HTTP/1.1"), which token-free mode looks at (TKT-328)."""
    request_id = core.new_request_id()
    url = urlparse(target)
    state = {"body_read": False, "quota": {}}
    try:
        out = _pipeline(method, url, headers, rfile, request_id, state, peer, request_version)
    except ApiError as e:
        out = Outcome(e.v1_status or e.status, encode(e.v1_body(request_id)), dict(e.headers))
    except InvalidCursor as e:
        out = Outcome(400, encode(ApiError(400, str(e), code="invalid_cursor", field="cursor").v1_body(request_id)))
    except CursorExpired as e:
        out = Outcome(410, encode(ApiError(410, str(e), code="cursor_expired").v1_body(request_id)))
    except core.StoreBusy:
        core.log(f"database busy on {method} {url.path} (request {request_id})")
        out = _unavailable(request_id, "the database is busy; try again", "5")
    except core.StoreUnavailable as e:
        core.log(f"database unavailable on {method} {url.path} (request {request_id}): {e}")
        out = _unavailable(request_id, "the database is unreachable or busy; try again", "5")
    except Exception:  # noqa: BLE001 -- details go to server.log under the request id, never to the client (TKT-55)
        import traceback
        core.log(f"internal error {request_id} on {method} {url.path}:\n{traceback.format_exc().rstrip()}")
        out = Outcome(500, encode(ApiError(500, "internal error", code="internal_error").v1_body(request_id)))
    if out.status >= 400 and not state["body_read"] and _declared_length(headers):
        out.close = True  # an unread body must not be parsed as the next request
    if out.status != 429 or "RateLimit-Limit" in out.headers:  # not on the login throttle's 429: another counter
        for name, value in state["quota"].items():  # the quota left, on every response a bucket counted (TKT-111)
            out.headers.setdefault(name, value)
    out.headers["Request-Id"] = request_id
    return out


def _unavailable(request_id, message, retry):
    body = ApiError(503, f"unavailable: {message}", code="unavailable").v1_body(request_id)
    return Outcome(503, encode(body), {"Retry-After": retry}, close=True)


def _declared_length(headers):
    raw = headers.get("Content-Length")
    return bool(headers.get("Transfer-Encoding")) or (raw is not None and raw.strip() not in ("", "0"))


def _read_body(method, headers, rfile, state):
    """Step 4: framing. POST/PATCH/PUT need Content-Length, never chunked, at most 1 MB; a DELETE may have none."""
    raw = headers.get("Content-Length")
    if headers.get("Transfer-Encoding") or (raw is None and method in ("POST", "PATCH", "PUT")):
        raise ApiError(411, "Content-Length is required", code="length_required")
    if raw is not None and not raw.strip().isdigit():
        raise ApiError(400, "invalid Content-Length", code="bad_request")
    length = int(raw or 0)
    if length > core.MAX_BODY_BYTES:
        raise ApiError(413, f"request body too large (at most {core.MAX_BODY_BYTES // 1024} KB)",
                       code="payload_too_large")
    return length


def _pipeline(method, url, headers, rfile, request_id, state, peer=None, request_version=None):
    # 1. Host allow-list; Origin on writes (TKT-51)
    if not core.host_allowed(headers.get("Host")):
        raise ApiError(403, "host not allowed; add it to LESTO_ALLOWED_HOSTS", code="host_not_allowed")
    if method != "GET":
        origin = headers.get("Origin")
        if origin is not None and not core.host_allowed(urlparse(origin).netloc):
            raise ApiError(403, "origin not allowed", code="origin_not_allowed")
    # 2-3. route, method
    route, params = match(ROUTES, method, url.path)
    # rate limit, the client address (TKT-111): before anything is read from the request body or the database
    limited = route.handler is not get_health
    if limited:
        limit_address(headers, peer, state["quota"])
    # 4. framing; 5. media type
    length = _read_body(method, headers, rfile, state)
    has_body = method in ("POST", "PATCH", "PUT")
    if has_body:
        ctype = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "writes need Content-Type: application/json", code="unsupported_media_type")
    # 6. authentication; 7. scope
    ctx = authenticate(headers, request_id, method, peer, request_version)
    if limited and route.handler is not create_session:  # rate limit, the principal; a login has its own throttle
        limit_principal(ctx, method, state["quota"])
    if not scope_allows(ctx.scope, route.scope):
        if ctx.scope is None:  # a login or a token is required and neither was sent
            raise no_credentials(ctx)
        raise ApiError(403, f"this needs the {route.scope} scope", code="insufficient_scope", scope=route.scope)
    require_password_changed(ctx, route)
    # 8. query parameters
    query = parse_query(route, url.query)
    # 9. Idempotency-Key (POST and PATCH only; ignored elsewhere, A.3)
    idem_key = headers.get("Idempotency-Key") if method in ("POST", "PATCH") else None
    if idem_key is not None and not IDEMPOTENCY_KEY.fullmatch(idem_key):
        raise invalid("Idempotency-Key", "invalid_format", "Idempotency-Key must be 1-200 printable ASCII characters")
    if not route.idempotent:  # format-checked, never stored: the stored answer would keep a token's secret, and
        idem_key = None       # the stored request hash would be a fast hash of a body that holds a password
    # 10. body parse
    raw = rfile.read(length) if length else b""
    state["body_read"] = True
    body = {}
    if has_body:
        try:
            body = json.loads(raw) if raw.strip() else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "invalid JSON", code="invalid_json") from None
        if not isinstance(body, dict):
            raise ApiError(400, "JSON body must be an object", code="bad_request")
    # 11. body validation against the operation's schema; the field-level admin rule on create (A.1)
    schema = BODY_SCHEMAS[id(route)]
    if schema is not None:
        found = body_schema.problems(SPEC, schema, body)
        if found:
            raise ApiError(400, found[0][2], code="validation_failed", field=found[0][0],
                           details=[detail(f, c, m) for f, c, m in found])
    if method == "POST":
        for name in route.admin_fields:
            if body.get(name):
                require_admin_field(ctx, name)
    ctx = replace(ctx, agent=agent_of(body, query, method))
    req = Request(route, params, query, body, headers, peer)
    if route.tx is None:
        return _reply(route, route.handler(ctx, None, req))
    refused = _not_serving(route, request_id)
    if refused is not None:
        return refused
    if route.prepare is not None:  # before any transaction: a password hash must not hold the write lock
        route.prepare(ctx, req)
    if route.tx == "none":  # a non-GET that opens its own short read and holds no transaction while it works
        return _reply(route, route.handler(ctx, None, req))
    if route.tx == "read":
        with core.STORE.read(ctx) as tx:
            return _reply(route, route.handler(ctx, tx, req))
    if route.tx == "lock":   # the snapshot under the lock, its mirror copy after it (core.run_locked, TKT-64)
        return _reply(route, core.run_locked(lambda: route.handler(ctx, None, req)))
    with core.STORE.write(ctx, on_commit=core.mark_dirty) as tx:
        if idem_key is not None:  # 12. replay lookup, under the write lock (A.3; TKT-115)
            ts = now()
            tx.idempotency.purge(ts, idempotency_ttl())
            h = request_hash(route, params, body)
            stored = tx.idempotency.lookup(ctx.principal, idem_key, ts, idempotency_ttl())
            if stored is not None:
                if stored["request_hash"] != h:
                    raise ApiError(409, "this Idempotency-Key was used for a different request",
                                   code="idempotency_key_reused", field="Idempotency-Key")
                return Outcome(stored["status"], stored["body"].encode(),
                               dict(stored["headers"] or {}, **{"Idempotent-Replayed": "true"}))
        out = _reply(route, route.handler(ctx, tx, req))
        tx.meta.bump_revision()
        core.flush_token_uses(tx)  # last_used_at rides on a write already under way (at most hourly)
        if idem_key is not None and 200 <= out.status < 300:
            replayable = {k: v for k, v in out.headers.items() if k in ("Location", "ETag")}
            tx.idempotency.store(ctx.principal, idem_key, h, out.status, out.body.decode(), replayable, now())
        return out


def _reply(route, result):
    if not isinstance(result, Reply):
        result = Reply(route.status, result)
    if result.status == 204:
        return Outcome(204, b"", dict(result.headers))
    return Outcome(result.status, encode(result.body), dict(result.headers))


def _not_serving(route, request_id):
    """The server can't touch the database now (ADR-0010 §4, §6): 503 unavailable + Retry-After, as legacy."""
    if core.EXTERNAL_DB and not core.DB_STATUS["connected"]:
        return _unavailable(request_id, "the database is unreachable; try again", "5")
    if not core.SCHEMA_STATE.serving:
        if core.EXTERNAL_DB and core.DB_STATUS["starting"]:
            return _unavailable(request_id, "the server is starting (checking or migrating the database schema); try "
                                      "again", "5")
        return _unavailable(request_id, f"the database schema is {core.SCHEMA_STATE.state}", "60")
    if (core.EXTERNAL_DB and core.LEASE is not None and core.LEASE.state == "lost" and route.tx == "write"):
        core._lease_kick.set()
        return _unavailable(request_id, "this server lost its database lease; writes are paused until it is back", "5")
    return None
