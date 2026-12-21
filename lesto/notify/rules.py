"""Who gets a message for an event, and what it says (TKT-231). Pure: no database, no network, no clock.

A person (a PeopleRepo dict: name, aliases, projects) is told about an event of a project they own when
1. a ticket is created assigned to them, or reassigned to them: "assigned"
2. someone comments on a ticket they created: "comment"
3. a ticket they created changes status: "moved"
and never about an event they caused. One message per event: when several rules match, the first in that order.

Names match without case, against the person's name and aliases: the ticket's assignee and created_by text, and the
event's actor (principal and agent). An event without an actor still notifies.
"""

KINDS = ("assigned", "comment", "moved")
COMMENT_CHARS = 300
NOBODY = "someone"


def names_of(person):
    """The names a person goes by, lower-cased: the name and the aliases."""
    return {str(n).lower() for n in (person["name"], *(person.get("aliases") or ())) if n}


def _is(value, names):
    return isinstance(value, str) and value.lower() in names


def decide(event, person, *, ticket_created_by=None):
    """'assigned' | 'comment' | 'moved' | None: the message this person gets for this event.

    event is a feed envelope (EventsRepo.feed). ticket_created_by is the creator read from the ticket row, used
    only when the event's data.ticket has no created_by field (events from before TKT-231); None there means the
    creator is unknown and the creator rules (comment, moved) don't apply."""
    project = event.get("project")
    if not project or project.upper() not in {str(k).upper() for k in person.get("projects") or ()}:
        return None
    names = names_of(person)
    actor = event.get("actor") or {}
    if _is(actor.get("principal"), names) or _is(actor.get("agent"), names):
        return None
    data = event.get("data") or {}
    ticket = data.get("ticket")
    if not isinstance(ticket, dict):
        return None
    etype = event.get("type")
    if etype == "ticket.created" and _is(ticket.get("assignee"), names):
        return "assigned"
    if etype == "ticket.updated" and _is(((data.get("changes") or {}).get("assignee") or {}).get("new"), names):
        return "assigned"
    creator = ticket["created_by"] if "created_by" in ticket else ticket_created_by
    if etype == "comment.created" and _is(creator, names):
        return "comment"
    if etype == "ticket.moved" and _is(creator, names):
        return "moved"
    return None


def needs_creator(event):
    """True when decide() can only apply a creator rule to this event with ticket_created_by: a comment or a move
    whose summary predates created_by."""
    ticket = (event.get("data") or {}).get("ticket")
    return (event.get("type") in ("comment.created", "ticket.moved") and isinstance(ticket, dict)
            and "created_by" not in ticket)


def actor_name(event):
    """Who did it, for the message: the agent name, else the principal; the token-free principal `local` and a
    missing actor are "someone"."""
    actor = event.get("actor") or {}
    if actor.get("agent"):
        return str(actor["agent"])
    principal = actor.get("principal")
    return str(principal) if principal and principal != "local" else NOBODY


def _one_line(value):
    """A name or label as one line: runs of white space, line breaks included, become one space."""
    return " ".join(str(value).split()) if value is not None else ""


def _status(status_id, labels):
    """A status for the summary line: its label in the project's workflow, else the id as the event has it."""
    return _one_line((labels or {}).get(status_id)) or _one_line(status_id)


def format_message(kind, event, base_url, *, project_name=None, status_labels=None):
    """The message text (TKT-233): `<project name> · <KEY-N>`, one line saying what happened, the ticket's title,
    for a comment its first COMMENT_CHARS characters in quotes, then the link.

    Plain text, never a parse mode, so a name, a title or a comment can't break formatting. project_name: the
    project's name as it is now; None or blank (the project is gone) leaves the key alone on the first line.
    status_labels: {status id: label} of the project's workflow; a status it doesn't have is shown by its id.
    The link line (base_url/#KEY) is there only when base_url is set. It opens the project's board: the web app's
    hash is a project key and nothing else, so there is no address that opens one ticket."""
    if kind not in KINDS:
        raise ValueError(f"unknown notification kind {kind!r}")
    data = event.get("data") or {}
    ticket = data.get("ticket") or {}
    key, title, who = ticket.get("key") or "", ticket.get("title") or "", actor_name(event)
    name = _one_line(project_name)
    lines = [f"{name} · {key}" if name else key]
    if kind == "assigned":
        lines += [f"Assigned to you by {who}", title]
    elif kind == "comment":
        body = str((data.get("comment") or {}).get("body") or "").strip()
        if len(body) > COMMENT_CHARS:
            body = body[:COMMENT_CHARS] + "…"
        lines += [f"New comment from {who}", title, f'"{body}"']
    else:
        old, new = _status(data.get("from"), status_labels), _status(data.get("to"), status_labels)
        lines += [f"Status changed from {old} to {new} by {who}" if old else f"Status changed to {new} by {who}",
                  title]
    if base_url:
        lines.append(f"{base_url.rstrip('/')}/#{event.get('project') or ''}")
    return "\n".join(lines)
