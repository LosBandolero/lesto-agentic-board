"""The state.json sidecar (ADR-0009 A.4; TKT-107): rollback detection for restores the server can't see.

Every restore path Lesto runs itself (the startup auto-restore, `lesto db copy`) rotates the event epoch, so cursors
handed out before it get 410 cursor_expired. A snapshot copied over the database by hand, or a pg_restore, happens
behind the server's back. The data dir therefore keeps `state.json`:

    {"v": 1, "epoch": "3f9a01c2", "head_seq": 48213, "instance_id": "...", "written_at": "...Z"}

written (fsync'd, atomically) at startup, after every snapshot or export, and at shutdown. At startup, before the
first request, the server compares it with the database:
- same epoch, and the database's head seq is below the sidecar's: the data went backwards; rotate the epoch
- `restored` set (`lesto restore`, and bin/restore through it, writes {"restored": ...} with mark_restored after it
  copies a snapshot in): rotate the epoch
- anything else (no sidecar, another epoch, a head at or above it): nothing to do

Known limits (A.4): a hand restore when state.json is lost too, and a kill -9 followed by a hand restore of a
snapshot whose head is still at or above the stale sidecar value (the sidecar is written only at snapshots,
exports, startup and shutdown). The backstop for both: a cursor whose seq is above the head gets 410.

Standard library only.
"""
import json
import os
import re
from datetime import datetime, timezone

FILE = "state.json"
VERSION = 1
_EPOCH = re.compile(r"[0-9a-f]{8}")


class Unreadable(ValueError):
    """state.json exists but isn't a sidecar this code wrote."""


def read(path):
    """The sidecar's dict, or None when there is none. Unreadable when it can't be parsed or checked."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Unreadable(f"{path.name}: {e.strerror or e}") from None
    try:
        state = json.loads(raw)
    except ValueError:
        raise Unreadable(f"{path.name} is not JSON") from None
    if not isinstance(state, dict):
        raise Unreadable(f"{path.name} is not a JSON object")
    if "restored" in state:
        return state
    epoch, head = state.get("epoch"), state.get("head_seq")
    if not (isinstance(epoch, str) and _EPOCH.fullmatch(epoch)
            and isinstance(head, int) and not isinstance(head, bool) and head >= 0):
        raise Unreadable(f"{path.name} has no valid epoch and head_seq")
    return state


def rollback(state, epoch, head_seq):
    """Why the database must get a new epoch (a sentence for server.log), or None."""
    if not state:
        return None
    if "restored" in state:
        return f"restored by hand ({state['restored']})"
    if state["epoch"] == epoch and head_seq < state["head_seq"]:
        return (f"the database went backwards (event head {head_seq}, below the {state['head_seq']} recorded in "
                f"{FILE}): it was restored behind the server's back")
    return None


def write(path, epoch, head_seq, instance_id=None):
    """Record (epoch, head_seq), fsync'd and renamed into place, then the directory fsync'd."""
    state = {"v": VERSION, "epoch": epoch, "head_seq": int(head_seq), "instance_id": instance_id,
             "written_at": _now()}
    return _write_state(path, state)


def mark_restored(path, note):
    """The restore marker {"restored": note}: the next start rotates the event epoch (`lesto restore`, TKT-174)."""
    return _write_state(path, {"restored": f"{note} at {_now()}"})


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(state, indent=1) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
    return state
