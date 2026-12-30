#!/usr/bin/env python3
"""MCP (stdio) server exposing Lesto to Claude Code / other MCP clients.

Talks to the running Lesto HTTP server (LESTO_URL, default http://127.0.0.1:7777).
Sends LESTO_TOKEN (else BATON_TOKEN) as `Authorization: Bearer` when set (TKT-84); else the token in the file
LESTO_TOKEN_FILE names (TKT-264: a regular file, yours, mode 600), which keeps the secret out of the client's
configuration: claude mcp add --scope user lesto -e LESTO_TOKEN_FILE=$HOME/.config/lesto/agents-token -- ...
Register once for all projects. Which line depends on how Lesto is installed (TKT-285). From a checkout, which
has no `lesto` command (path = this checkout):
  claude mcp add --scope user lesto -- python3 /path/to/lesto/mcp_server.py
With the package installed (pipx install lesto; TKT-62), and only then:
  claude mcp add --scope user lesto -- lesto mcp
A registration made before the rename under the name `baton` runs this same file and keeps working;
the registration name only sets the tool prefix (mcp__baton__*). BATON_* and TICKETING_* env vars
from before the renames are still accepted (TKT-99).
"""
import errno
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Settings prefixes, newest first: LESTO_ (TKT-99), then the pre-rename BATON_ and TICKETING_.
ENV_PREFIXES = ("LESTO_", "BATON_", "TICKETING_")


def env(name, default=None):
    return next((os.environ[p + name] for p in ENV_PREFIXES if p + name in os.environ), default)


BASE = env("URL", "http://127.0.0.1:7777").rstrip("/")
ACTOR = env("ACTOR", "claude")
HERE = Path(__file__).resolve().parent  # the checkout, or the installed lesto package (TKT-62)
VERSION = (HERE / "VERSION").read_text().strip()  # one source for all of Lesto (TKT-67)
# What to run when the server is down: a checkout restarts its service; an installed package runs `lesto serve`.
START_HINT = str(HERE / "bin" / "restart") if (HERE / "bin" / "restart").is_file() else "is `lesto serve` running?"
# get_board defaults to a summary above this many tickets, so a big board doesn't flood the context (TKT-13)
SUMMARY_OVER = int(env("MCP_SUMMARY_OVER", "40"))
TYPES = ["story", "task", "bug", "epic", "chore"]
PRIORITIES = ["lowest", "low", "medium", "high", "highest"]
# ADR-0009 §9's M1 event types; the list is open (new types are additive), so this only documents, never validates.
EVENT_TYPES = ["ticket.created", "ticket.updated", "ticket.moved", "ticket.deleted", "comment.created",
               "release.created", "release.deleted", "label.renamed", "project.created", "project.updated",
               "project.deleted", "project.workflow_changed", "workflow.created", "workflow.updated",
               "workflow.deleted"]
COMMENT_CHARS = 300  # long comment bodies are cut, as in recent_activity, so a feed page doesn't flood the context


# --- token file (TKT-264) -------------------------------------------------------------------------------------
# This block is the same, byte for byte, in bin/lesto and mcp_server.py: each is a stand-alone stdlib script, so
# they share no module. tests/test_token_file.py fails when the two copies differ; change them together.
TOKEN_FILE_CAP = 4096      # bytes; a token is one short line
TOKEN_FILE_FORBID = 0o077  # no group/other bits at all: mode 600 or 400


class TokenFileError(RuntimeError):
    """LESTO_TOKEN_FILE cannot be used. The message names the path and the reason, never the file's content."""


def read_token_file(name):
    """The token in the file `name`: its first non-empty line, stripped. Checked without following
    or waiting: one open with O_NOFOLLOW (the file itself may not be a symlink) and O_NONBLOCK (a FIFO cannot hang
    us), then fstat and read on that descriptor (no stat-then-read race): a regular file, owned by the current
    user, with no group/other mode bits, at most TOKEN_FILE_CAP bytes. Owner and mode are not checked where
    there is no os.geteuid (Windows: POSIX modes mean nothing there). No message quotes what the file holds."""
    path = os.path.expanduser(name)

    def refused(why):
        return TokenFileError(f"token file {path} (LESTO_TOKEN_FILE) {why}")

    if not hasattr(os, "O_NOFOLLOW") and os.path.islink(path):
        raise refused("is a symlink, not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise refused("does not exist") from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise refused("is a symlink, not a regular file") from None
        raise refused(f"cannot be opened ({errno.errorcode.get(e.errno, e.errno)})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise refused("is not a regular file")
        if hasattr(os, "geteuid"):
            if st.st_uid != os.geteuid():
                raise refused(f"must be owned by the user running this (uid {os.geteuid()}), not uid {st.st_uid}")
            if st.st_mode & TOKEN_FILE_FORBID:
                raise refused(f"is open to group or others (mode {stat.S_IMODE(st.st_mode):03o}); "
                              "it must be mode 600 or 400: chmod 600 it")
        if st.st_size > TOKEN_FILE_CAP:
            raise refused(f"is larger than {TOKEN_FILE_CAP} bytes")
        raw = os.read(fd, TOKEN_FILE_CAP + 1)
    except OSError as e:
        raise refused(f"cannot be read ({errno.errorcode.get(e.errno, e.errno)})") from None
    finally:
        os.close(fd)
    if len(raw) > TOKEN_FILE_CAP:
        raise refused(f"is larger than {TOKEN_FILE_CAP} bytes")
    token = next((ln.strip() for ln in raw.decode("ascii", "replace").splitlines() if ln.strip()), "")
    if not token:
        raise refused("is empty")
    if not all("!" <= ch <= "~" for ch in token):  # one printable ASCII word; anything else cannot be a header
        raise refused("does not hold a token on its first non-empty line (a space or a non-printable character)")
    return token


def api_token():
    """The API token to send, or "" for none: LESTO_TOKEN when it is set and not blank, else the content of the
    file LESTO_TOKEN_FILE names (the older BATON_/TICKETING_ prefixes work for both). The environment wins: with
    both set the file is not even opened. Raises TokenFileError for a file that cannot be used; a broken token
    file never falls back to sending no token."""
    token = (env("TOKEN") or "").strip()
    if token:
        return token
    name = (env("TOKEN_FILE") or "").strip()
    return read_token_file(name) if name else ""
# --- end of the token file block ------------------------------------------------------------------------------


def auth_headers():
    """Authorization: Bearer <token>, when one is configured: $LESTO_TOKEN (else $BATON_TOKEN; TKT-84), else the
    file $LESTO_TOKEN_FILE names (TKT-264). One token per MCP process: every agent behind it shares it, and
    `actor` still names the agent (ADR-0004). Never logged or returned. The file is read again for every request,
    so a rotated token needs no restart of the MCP client; a file that cannot be used raises TokenFileError,
    which the tool call shows as its error (path and reason, never the content)."""
    token = api_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


class ApiError(RuntimeError):
    """An HTTP error from Lesto: the message as the tool shows it, plus the status and (v1 only) the stable code."""

    def __init__(self, msg, status, code=None):
        super().__init__(msg)
        self.status, self.code = status, code


def http(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + "/api" + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", **auth_headers()})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return json.loads(raw) if raw else None  # 204 (v1 deletes) has no body
    except urllib.error.HTTPError as e:
        code = None
        with e:
            try:
                err = json.loads(e.read()).get("error")
            except Exception:  # noqa: BLE001
                err = None
        if isinstance(err, dict):  # the v1 envelope (ADR-0009 §5): {"code", "message", ...}
            code, msg = err.get("code"), err.get("message") or f"HTTP {e.code}"
        else:  # the legacy /api: {"error": "text"}
            msg = err or f"HTTP {e.code}"
        if e.code == 401:
            msg = (f"{msg} (set LESTO_TOKEN, or LESTO_TOKEN_FILE to a file that holds it, in the MCP server's "
                   "environment to a valid token)")
        wait = e.headers.get("Retry-After") if e.code == 429 else None
        if wait and "try again in" not in msg:  # a rate limit (TKT-111): say how long to wait; never retried here
            msg = f"{msg} (rate limited; try again in {wait} s)"
        raise ApiError(msg, e.code, code)
    except urllib.error.URLError as e:
        raise RuntimeError(f"Lesto server not reachable at {BASE} ({e.reason}). If it runs on another port or host, "
                           f"set LESTO_URL in this MCP server's environment to its URL. Check: {START_HINT}")


def q(params):
    params = {k: v for k, v in params.items() if v not in (None, "")}
    return ("?" + urllib.parse.urlencode(params)) if params else ""


def s(desc, **extra):
    return {"type": "string", "description": desc, **extra}


# Each project has its own workflow (TKT-35), so statuses can't be a fixed enum here.
STATUS_HINT = ("Default workflow: backlog, in_progress, in_review, in_test, done, released. Other workflows add, "
               "rename or drop columns (e.g. blocked, for work waiting on something outside the code): "
               "get_board lists a project's own columns; use those ids.")
STATUS_FIELD = s("Workflow status. " + STATUS_HINT)

TICKET_FIELDS = {
    "title": s("Short summary"),
    "description": s("Details, acceptance criteria (markdown ok)"),
    "status": STATUS_FIELD,
    "type": s("Ticket type", enum=TYPES),
    "priority": s("Priority", enum=PRIORITIES),
    "assignee": s("Who works on it (person or agent name)"),
    "labels": {"type": "array", "items": {"type": "string"}, "description": "Labels"},
    "parent": s("Parent ticket key, e.g. an epic like LL-3"),
    "blocked_by": {"type": "array", "items": {"type": "string"},
                   "description": "Keys of tickets that block this one (replaces the whole list; [] clears). "
                                  "The ticket shows as blocked until they are done/released."},
}

# Agents share one MCP process, so LESTO_ACTOR can't tell them apart: each write tool takes `actor` (TKT-33)
ACTOR_FIELD = {"actor": s("Who is making this change: your agent name as in your agent file, e.g. "
                          "senior-developer-a. Shown with your name and face on the board. Defaults to "
                          f"'{ACTOR}' (LESTO_ACTOR).")}

TOOLS = [
    {"name": "list_projects", "description": "List all projects with ticket counts per status.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "create_project", "description": "Create a project (gets its own board).",
     "inputSchema": {"type": "object", "required": ["key", "name"], "properties": {
         "key": s("Ticket prefix, 2-10 uppercase letters/digits, e.g. LL"),
         "name": s("Project name"), "description": s("What the project is"),
         "path": s("Local filesystem path of the project repo")}}},
    {"name": "get_board",
     "description": "Get a project's board: tickets grouped by status column "
                    "(the columns of the project's workflow). Boards with more than "
                    f"{SUMMARY_OVER} tickets default to a summary: per-column counts plus only the in-flight "
                    "tickets (columns of kind 'active'). Use status/limit/summary to get more, or "
                    "list_tickets to search.",
     "inputSchema": {"type": "object", "required": ["project"], "properties": {
         "project": s("Project key"),
         "status": {"type": "array", "items": {"type": "string"},
                    "description": "Only these columns (full ticket lists, no summary)"},
         "limit": {"type": "integer", "description": "Max tickets per column (rest reported as 'more')"},
         "summary": {"type": "boolean",
                     "description": f"Counts + in-flight tickets only (default: true above {SUMMARY_OVER} tickets)"},
         "compact": {"type": "boolean", "description": "Omit descriptions (default true)"}}}},
    {"name": "list_tickets", "description": "Search/filter tickets in a project.",
     "inputSchema": {"type": "object", "required": ["project"], "properties": {
         "project": s("Project key"), "status": s("Comma-separated statuses"),
         "type": s("Type", enum=TYPES), "assignee": s("Assignee"), "label": s("Label"),
         "query": s("Text search in title/description")}}},
    {"name": "get_ticket", "description": "Get full ticket incl. comments and history.",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {"key": s("Ticket key, e.g. LL-12")}}},
    {"name": "create_ticket", "description": "Create a ticket in a project (defaults: backlog, task, medium).",
     "inputSchema": {"type": "object", "required": ["project", "title"],
                     "properties": {"project": s("Project key"), **TICKET_FIELDS, **ACTOR_FIELD}}},
    {"name": "update_ticket",
     "description": "Update ticket fields and/or move it to another status. Optionally attach a comment.",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {
         "key": s("Ticket key"), **TICKET_FIELDS, "comment": s("Comment to add with this change"),
         **ACTOR_FIELD}}},
    {"name": "move_ticket", "description": "Move a ticket to a status column, with an optional comment.",
     "inputSchema": {"type": "object", "required": ["key", "status"], "properties": {
         "key": s("Ticket key"), "status": s("Target status. " + STATUS_HINT), "comment": s("Why / what was done"),
         **ACTOR_FIELD}}},
    {"name": "add_comment", "description": "Add a comment to a ticket.",
     "inputSchema": {"type": "object", "required": ["key", "body"], "properties": {
         "key": s("Ticket key"), "body": s("Comment text"), **ACTOR_FIELD}}},
    {"name": "release",
     "description": "Release a project's Done tickets (its workflow's ready status): moves them to Released under one release name "
                    "(e.g. v0.2; default today's date). Use at the end of a run once the work is live.",
     "inputSchema": {"type": "object", "required": ["project"], "properties": {
         "project": s("Project key"), "name": s("Release name, e.g. v0.2 or 2026-11-06 (default: today)"),
         "keys": {"type": "array", "items": {"type": "string"},
                  "description": "Only these Done tickets (default: all of Done)"},
         "comment": s("Release note added as a comment on each ticket"), **ACTOR_FIELD}}},
    {"name": "recent_activity", "description": "Recent status changes, edits and comments (newest first), "
                                              "optionally for one project, one actor, or since a time.",
     "inputSchema": {"type": "object", "properties": {"project": s("Project key"),
                                                      "actor": s("Only changes made under this agent name (the `actor` "
                                                                 "the writer sent), exactly"),
                                                      "since": s("ISO time, e.g. 2026-11-06T08:00:00Z"),
                                                      "limit": {"type": "integer", "default": 30}}}},
    {"name": "watch_events",
     "description": "What changed since your last call: a cursor-based change feed, oldest first, each change "
                    "exactly once. Start by calling it WITHOUT `after`: you get no events, just `next_cursor` "
                    "(the head, i.e. now). Keep that cursor and pass it as `after` on your next call; every call "
                    "returns a new `next_cursor` to keep, even when `events` is empty. While `has_more` is true, "
                    "call again at once with the new cursor; `has_more: false` means you are caught up (an empty "
                    "page does not). Filters can change between calls without losing your place. If the cursor "
                    "expired (the board was restored from a backup), the call fails: start again without `after`. "
                    "For 'what happened today' use recent_activity instead.",
     "inputSchema": {"type": "object", "properties": {
         "after": s("The next_cursor from your previous call (e.g. 3f9a01c2.4821). Omit to start from now."),
         "project": s("Only this project's events, e.g. TKT"),
         "type": s("Only these event types, comma-separated, e.g. ticket.moved,comment.created. Types: "
                   + ", ".join(EVENT_TYPES)),
         "subject": s("Only events about one thing: a ticket key (TKT-12, includes its comments), a project key "
                      "(TKT), or type:key (release:TKT/v0.2, label:TKT/api, workflow:<id>)"),
         "actor": s("Only changes made by this user or token (the name before \"via\"), or under this "
                    "agent name"),
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50,
                   "description": "Max events per call (1-200)"}}}},
    # TKT-158: thin wrappers over v1 operations for everyday board chores (docs/api-parity.md §4).
    {"name": "delete_ticket",
     "description": "PERMANENTLY delete a ticket, with its comments and history; it can't be undone. Only for "
                    "tickets created by mistake (a duplicate you just made, a test ticket). For real work that is "
                    "finished, abandoned or out of scope, move it (move_ticket) or comment instead, so the history "
                    "stays. Needs write scope.",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {
         "key": s("Key of the ticket to delete, e.g. LL-12"), **ACTOR_FIELD}}},
    {"name": "list_comments",
     "description": "A ticket's comments, oldest first, one page at a time (full bodies). Pass the returned "
                    "next_cursor as `after` for the next page; next_cursor null means that was the last page.",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {
         "key": s("Ticket key, e.g. LL-12"),
         "after": s("The next_cursor from the previous page; omit for the first page"),
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50,
                   "description": "Comments per page (1-200)"}}}},
    {"name": "list_releases",
     "description": "A project's releases, newest first: name, when, by whom, and the keys of the tickets in it.",
     "inputSchema": {"type": "object", "required": ["project"], "properties": {
         "project": s("Project key"),
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 10,
                   "description": "How many of the newest releases (1-200)"}}}},
    {"name": "update_project",
     "description": "Rename a project, change its description, or archive it (archived=true hides it from "
                    "the board's project list; false brings it back). Its local path is set by a person, not here.",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {
         "key": s("Project key"), "name": s("New project name"), "description": s("New description"),
         "archived": {"type": "boolean", "description": "true archives the project, false unarchives it"},
         **ACTOR_FIELD}}},
    {"name": "rename_label",
     "description": "Rename a label on every ticket of a project that has it; renaming onto an existing label "
                    "merges the two. `to: \"\"` REMOVES the label from all those tickets.",
     "inputSchema": {"type": "object", "required": ["project", "from", "to"], "properties": {
         "project": s("Project key"), "from": s("The label as it is now (exact match, so case fixes work)"),
         "to": s("The new label; an empty string removes the label"), **ACTOR_FIELD}}},
    # TKT-181
    {"name": "delete_release",
     "description": "Delete a release that NO ticket of the project uses, in any status (e.g. an empty release left "
                    "after its tickets were moved into another one). It never touches tickets: a release still in "
                    "use is refused (in_use) with the tickets that carry it; move them off it first (update_ticket "
                    "`release`). Needs write scope.",
     "inputSchema": {"type": "object", "required": ["project", "name"], "properties": {
         "project": s("Project key"), "name": s("The release name, exactly as list_releases shows it"),
         **ACTOR_FIELD}}},
]

# TKT-292: the MCP tool annotations, so a host can tell a read from a write and warn before a delete. Per tool:
# (readOnlyHint, destructiveHint, idempotentHint), each as the handler really behaves:
# - read-only: the handler only sends GET (watch_events too: the cursor is kept by the caller, not the board);
# - destructive: it deletes, or overwrites with no copy left on the board. Ticket edits are not: a ticket's history
#   keeps every old value. A project's old description is not kept, and a label merge or removal can't be told
#   apart afterwards;
# - idempotent: the same call again changes nothing more on the board (it may answer with an error: a second
#   delete is not_found, a second create_project a conflict). update_ticket and move_ticket are not, because each
#   call with a `comment` adds that comment again; rename_label is not, because a rename onto the same name
#   writes a history entry and an event every time.
# openWorldHint is false for every tool: they talk to one Lesto board (LESTO_URL) and nothing else.
TOOL_HINTS = {
    "list_projects": (True, False, True),
    "create_project": (False, False, True),
    "get_board": (True, False, True),
    "list_tickets": (True, False, True),
    "get_ticket": (True, False, True),
    "create_ticket": (False, False, False),
    "update_ticket": (False, False, False),
    "move_ticket": (False, False, False),
    "add_comment": (False, False, False),
    "release": (False, False, False),
    "recent_activity": (True, False, True),
    "watch_events": (True, False, True),
    "delete_ticket": (False, True, True),
    "list_comments": (True, False, True),
    "list_releases": (True, False, True),
    "update_project": (False, True, True),
    "rename_label": (False, True, False),
    "delete_release": (False, True, True),
}
for _tool in TOOLS:  # a tool without an entry stops the server at start (KeyError), so none ships unannotated
    _read_only, _destructive, _idempotent = TOOL_HINTS[_tool["name"]]
    _tool["annotations"] = {"readOnlyHint": _read_only, "destructiveHint": _destructive,
                            "idempotentHint": _idempotent, "openWorldHint": False}


def compact_ticket(t):
    c = {k: t[k] for k in ("key", "title", "status", "type", "priority", "assignee", "labels", "parent")}
    if t.get("release"):
        c["release"] = t["release"]
    if t.get("status_since") and t.get("status_kind") == "active":  # lets agents spot stuck work
        c["status_since"] = t["status_since"]
    if t.get("blocked_by"):
        c["blocked_by"], c["blocked"] = t["blocked_by"], t["blocked"]
    return c


def get_board(a):
    b = http("GET", f"/projects/{a['project']}/board")
    statuses = a.get("status")
    if isinstance(statuses, str):
        statuses = [x.strip() for x in statuses.split(",") if x.strip()]
    summary = a.get("summary")
    if summary is None:
        summary = not statuses and b["project"]["total"] > SUMMARY_OVER
    limit = a.get("limit")
    columns = []
    for c in b["columns"]:
        if statuses and c["status"] not in statuses:
            continue
        tickets = c["tickets"]
        col = {"status": c["status"], "label": c["label"], "kind": c["kind"], "count": len(tickets)}
        if summary and c["kind"] != "active":
            columns.append(col)
            continue
        if limit is not None and len(tickets) > limit:
            col["more"] = len(tickets) - limit
            tickets = tickets[:max(limit, 0)]
        col["tickets"] = [compact_ticket(t) for t in tickets] if a.get("compact", True) else tickets
        columns.append(col)
    out = {"project": {k: b["project"][k] for k in ("key", "name", "description", "path", "total")},
           "columns": columns}
    if summary:
        out["note"] = ("Summary: ticket lists shown only for in-flight columns. Pass status=[...] for a column's "
                       "tickets, summary=false for everything, or use list_tickets to search.")
    return out


def clip(text, n=COMMENT_CHARS):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n] + "… (get_ticket for the full comment)"


def event_summary(e):
    """One line saying what happened, from the envelope (ADR-0009 §9). Works for backfilled events (no ticket
    snapshot, E14) and falls back to type + subject for types this client doesn't know (the enum is open)."""
    t, key, d = e.get("type") or "", (e.get("subject") or {}).get("key") or "", e.get("data") or {}
    ticket = d.get("ticket") or {}
    title = f' "{ticket["title"]}"' if ticket.get("title") else ""
    if t == "ticket.created":
        return f"{key}{title} created in {ticket.get('status') or d.get('status') or '?'}"
    if t == "ticket.moved":
        line = f"{key}{title} moved {d.get('from')} -> {d.get('to')}"
        if d.get("release"):
            line += f" (release {d['release']})"
        return line + (" (workflow remap)" if d.get("reason") == "workflow_remap" else "")
    if t == "ticket.updated":
        changes = d.get("changes") or {}
        parts = []
        for field, ch in changes.items():  # long or text-ish fields by name only; the rest old -> new
            if field in ("title", "description") or not isinstance(ch, dict) or "new" not in ch:
                parts.append(field)
            else:
                parts.append(f"{field} {ch.get('old')!r} -> {ch.get('new')!r}")
        return f"{key}{title} updated: {', '.join(parts) or 'fields'}"
    if t == "ticket.deleted":
        return f"{key}{title} deleted"
    if t == "comment.created":
        return f"comment on {key}{title}: {clip((d.get('comment') or {}).get('body'))}"
    if t == "release.created":
        return f"release {d.get('name')} in {e.get('project')}: {', '.join(d.get('tickets') or [])}"
    if t == "release.deleted":
        return f"release {d.get('name')} in {e.get('project')} deleted"
    if t == "label.renamed":
        to = f"renamed to '{d['to']}'" if d.get("to") else "removed"
        return f"label '{d.get('from')}' in {e.get('project')} {to} on {len(d.get('tickets') or [])} ticket(s)"
    if t.startswith("project."):
        name = (d.get("project") or {}).get("name")
        verb = t.split(".", 1)[1].replace("_", " ")
        if t == "project.workflow_changed":
            return f"project {key} switched to workflow '{(d.get('workflow') or {}).get('name')}'"
        return f"project {key}" + (f" ({name})" if name else "") + f" {verb}"
    if t.startswith("workflow."):
        name = (d.get("workflow") or {}).get("name")
        return f"workflow '{name or key}' {t.split('.', 1)[1]}"
    return f"{t} {key}".strip()


def shown_name(by):
    """Who did something, as text, from a v1 attribution: the server's `display` (TKT-320: the authenticated
    user or token first, the name the client claimed after "via"; just the claimed name on a board without
    accounts). A server from before `display` gives the agent, else the principal, as these tools always did."""
    by = by or {}
    return by.get("display") or by.get("agent") or by.get("principal")


def compact_event(e):
    """An event as an agent needs it: what, about what, by whom, when, in one line; get_ticket for more."""
    out = {"id": e.get("id"), "type": e.get("type"), "subject": (e.get("subject") or {}).get("key"),
           "actor": shown_name(e.get("actor")), "at": e.get("occurred_at"),
           "summary": event_summary(e)}
    if (e.get("data") or {}).get("backfilled"):
        out["backfilled"] = True  # history from before the feed existed (E14)
    return out


def subject_param(subject):
    """`TKT-12` -> ticket:TKT-12, `TKT` -> project:TKT; `type:key` passes through."""
    subject = str(subject or "").strip()
    if not subject or ":" in subject:
        return subject or None
    return ("ticket:" if "-" in subject else "project:") + subject.upper()


CURSOR_EXPIRED = ("cursor_expired: your cursor is no longer valid (the board was restored from a backup, or the "
                  "cursor is from another Lesto instance). Events since then can't be replayed. Restart from now: "
                  "call watch_events without `after` and keep the new next_cursor; re-read what you were watching "
                  "(get_board / get_ticket) in case you missed changes.")


def watch_events(a):
    after = str(a.get("after") or "").strip() or "now"
    types = a.get("type")
    if isinstance(types, list):
        types = ",".join(types)
    try:
        page = http("GET", "/v1/events" + q({"after": after, "project": a.get("project"), "type": types,
                                              "subject": subject_param(a.get("subject")), "actor": a.get("actor"),
                                              "limit": a.get("limit")}))
    except ApiError as e:
        if e.status == 410 or e.code == "cursor_expired":
            raise RuntimeError(CURSOR_EXPIRED) from None
        if e.status == 400 and e.code in ("validation_failed", "invalid_cursor") and str(e).startswith("after "):
            raise RuntimeError(f"{e}. Pass the next_cursor from a previous watch_events call as `after`, "
                               "or omit `after` to start from now.") from None
        raise
    out = {"events": [compact_event(ev) for ev in page["items"]], "next_cursor": page["next_cursor"],
           "has_more": page["has_more"]}
    if after == "now":
        out["note"] = ("Started from now: no history. Keep next_cursor and pass it as `after` on your next call "
                       "to get every change made from here on, exactly once.")
    elif page["has_more"]:
        out["note"] = "More events are waiting: call again now with after=next_cursor."
    return out


def actor_of(a):
    return str(a.pop("actor", None) or "").strip()[:60] or ACTOR


def path_key(value):
    """A key in a URL path: quoted, so a stray '/' or '?' can't reach another route."""
    return urllib.parse.quote(str(value or "").strip(), safe="")


def list_releases(a):
    """listReleases (newest first) plus each release's ticket keys from listTickets?release= (as the spec says)."""
    project = path_key(a["project"])
    page = http("GET", f"/v1/projects/{project}/releases" + q({"limit": a.get("limit", 10)}))
    out = []
    for r in page["items"]:
        keys, cursor = [], None
        while True:
            tickets = http("GET", f"/v1/projects/{project}/tickets" + q({"release": r["name"], "limit": 200,
                                                                          "cursor": cursor}))
            keys += [t["key"] for t in tickets["items"]]
            cursor = tickets["next_cursor"]
            if not cursor:
                break
        out.append({"name": r["name"], "created_at": r["created_at"],
                    "created_by": shown_name(r.get("created_by")), "ticket_count": r["ticket_count"],
                    "tickets": keys})
    return {"releases": out, "more": page["next_cursor"] is not None}


def v1_call(name, a):
    """The TKT-158 tools: each one v1 operation (list_releases adds the ticket keys)."""
    if name == "delete_ticket":
        key = str(a["key"]).strip().upper()
        http("DELETE", f"/v1/tickets/{path_key(key)}" + q({"actor": actor_of(a)}))
        return {"ok": True, "deleted": key}
    if name == "list_comments":
        page = http("GET", f"/v1/tickets/{path_key(a['key'])}/comments"
                    + q({"limit": a.get("limit"), "cursor": a.get("after")}))
        return {"comments": [{"id": c["id"], "author": shown_name(c.get("author")), "at": c["created_at"],
                              "body": c["body"]}
                             for c in page["items"]],
                "next_cursor": page["next_cursor"]}
    if name == "list_releases":
        return list_releases(a)
    if name == "update_project":
        body = {f: a[f] for f in ("name", "description", "archived") if a.get(f) is not None}
        body["actor"] = actor_of(a)
        p = http("PATCH", f"/v1/projects/{path_key(a['key'])}", body)
        return {k: p.get(k) for k in ("key", "name", "description", "archived", "updated_at")}
    if name == "rename_label":
        return http("POST", f"/v1/projects/{path_key(a['project'])}/labels/rename",
                    {"from": a["from"], "to": a.get("to") or "", "actor": actor_of(a)})
    if name == "delete_release":  # TKT-181: the exact name, one percent-encoded path segment (a '/' too)
        project, release = str(a["project"]).strip().upper(), str(a["name"])
        http("DELETE", f"/v1/projects/{path_key(project)}/releases/{urllib.parse.quote(release, safe='')}"
             + q({"actor": actor_of(a)}))
        return {"ok": True, "deleted": release, "project": project}
    return None


V1_TOOLS = ("delete_ticket", "list_comments", "list_releases", "update_project", "rename_label", "delete_release")


def call(name, a):
    if name == "list_projects":
        return http("GET", "/projects")
    if name == "create_project":
        return http("POST", "/projects", a)
    if name == "get_board":
        return get_board(a)
    if name == "list_tickets":
        return [compact_ticket(t) for t in http("GET", f"/projects/{a['project']}/tickets" + q({
            "status": a.get("status"), "type": a.get("type"), "assignee": a.get("assignee"),
            "label": a.get("label"), "q": a.get("query")}))]
    if name == "get_ticket":
        return http("GET", f"/tickets/{a['key']}")
    if name == "create_ticket":
        who = actor_of(a)
        body = {k: v for k, v in a.items() if k != "project"}
        body["actor"] = who
        t = http("POST", f"/projects/{a['project']}/tickets", body)
        return compact_ticket(t)
    if name in ("update_ticket", "move_ticket"):
        who = actor_of(a)
        body = {k: v for k, v in a.items() if k != "key"}
        body["actor"] = who
        t = http("PATCH", f"/tickets/{a['key']}", body)
        return compact_ticket(t)
    if name == "add_comment":
        http("POST", f"/tickets/{a['key']}/comments", {"body": a["body"], "author": actor_of(a)})
        return {"ok": True}
    if name == "release":
        who = actor_of(a)
        body = {k: v for k, v in a.items() if k != "project" and v not in (None, "")}
        body["actor"] = who
        return http("POST", f"/projects/{a['project']}/release", body)
    if name == "recent_activity":
        out = http("GET", "/activity" + q({"project": a.get("project"), "limit": a.get("limit", 30),
                                           "since": a.get("since"), "actor": a.get("actor")}))
        for e in out:  # comments are included; keep long ones from flooding the context
            if e["field"] == "comment" and len(e["new"] or "") > 300:
                e["new"] = e["new"][:300] + "… (get_ticket for the full comment)"
        return out
    if name == "watch_events":
        return watch_events(a)
    if name in V1_TOOLS:
        return v1_call(name, a)
    raise RuntimeError(f"unknown tool {name}")


def reply(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    if error:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main():
    try:  # say it once in the client's MCP log; the server still starts, and every tool call repeats the reason
        api_token()
    except TokenFileError as e:
        print(f"lesto mcp: {e}. Every tool call fails until this is fixed.", file=sys.stderr, flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, id_ = msg.get("method"), msg.get("id")
        if id_ is None:
            continue  # notification
        if method == "initialize":
            reply(id_, {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "lesto", "version": VERSION},
                        "instructions": "Lesto (formerly Baton): local Jira-like tracker. Default workflow: backlog -> in_progress -> "
                                        "in_review -> in_test -> done -> released. A project can use another workflow "
                                        "with other columns (e.g. blocked, for work waiting on something outside the "
                                        "code); get_board shows its columns. Ticket keys look like LL-12."})
        elif method == "tools/list":
            reply(id_, {"tools": TOOLS})
        elif method == "tools/call":
            p = msg.get("params", {})
            try:
                out = call(p.get("name"), p.get("arguments") or {})
                reply(id_, {"content": [{"type": "text", "text": json.dumps(out, indent=1)}]})
            except Exception as e:  # noqa: BLE001
                code = f"{e.code}: " if isinstance(e, ApiError) and e.code else ""  # the v1 code, e.g. not_found
                reply(id_, {"content": [{"type": "text", "text": f"Error: {code}{e}"}], "isError": True})
        elif method == "ping":
            reply(id_, {})
        else:
            reply(id_, error={"code": -32601, "message": f"method not found: {method}"})


if __name__ == "__main__":
    main()
