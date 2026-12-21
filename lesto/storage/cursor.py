"""API v1 cursors (ADR-0009 §6, §7): the wire form of a keyset position. Standard library only, so the handlers
may import it (they never import SQLAlchemy).

List cursors (tickets, and the board's per-column next_cursor):
    base64url, unpadded, of the compact JSON {"v": 1, "s": <sort as given, "-updated_at">, "f": <filter hash>,
    "k": [<last row's key values>]}
  - the filter hash is the first 16 hex of sha256 over the canonical filters (TicketFilters.canonical(): sorted,
    de-duplicated, labels by label_key, timestamps as UTC text), so `status=b,a` and `status=a,b` share cursors
  - key values: number an int, position a JSON float (Python's repr round-trips it exactly), updated_at the
    stored text YYYY-MM-DDTHH:MM:SSZ (bound back through UtcTimestamp, never compared as client text)
  - a cursor used with another sort or other filters, or one that doesn't decode, is InvalidCursor (400)

Event cursors are event ids, "<epoch>.<seq>": filter-independent. A malformed one is InvalidCursor (400); a
foreign epoch, or a seq above the head, is CursorExpired (410), decided by the events repository.
"""
import base64
import binascii
import hashlib
import json
import re

VERSION = 1
_EVENT_ID = re.compile(r"([0-9a-f]{8})\.(0|[1-9][0-9]{0,18})")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


class InvalidCursor(ValueError):
    """400 invalid_cursor: not a cursor of this list, sort and filters."""


class CursorExpired(LookupError):
    """410 cursor_expired: an event cursor from another epoch (a restore happened), or past the head."""


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def filter_hash(canonical_filters):
    return hashlib.sha256(canonical_json(canonical_filters).encode()).hexdigest()[:16]


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(token):
    if not isinstance(token, str) or not token or len(token) > 1024 or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise InvalidCursor("malformed cursor")
    try:
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError):
        raise InvalidCursor("malformed cursor") from None


# The key of each sort field, and how a decoded value is checked.
def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


KEY_CHECKS = {
    "number": _is_int,
    "position": lambda v: (isinstance(v, float) or _is_int(v)) and v == v and v not in (float("inf"), float("-inf")),
    "updated_at": lambda v: isinstance(v, str) and _TIMESTAMP.fullmatch(v) is not None,
    # the other v1 lists (TKT-105): projects (name, key), workflows/tokens/comments/history (id), labels (count,
    # label), releases (created_at, id), backups (file)
    "id": _is_int,
    "count": _is_int,
    "name": lambda v: isinstance(v, str),
    "key": lambda v: isinstance(v, str),
    "label": lambda v: isinstance(v, str),
    "file": lambda v: isinstance(v, str),
    "created_at": lambda v: isinstance(v, str) and _TIMESTAMP.fullmatch(v) is not None,
}


def encode_list(sort, fhash, keys):
    return _b64(canonical_json({"v": VERSION, "s": sort, "f": fhash, "k": list(keys)}).encode())


def decode_list(token, sort, fhash, fields):
    """The key values of a list cursor, checked against this request's sort and filter hash. fields: the sort's key
    columns, e.g. ("updated_at", "number")."""
    try:
        body = json.loads(_unb64(token))
    except (UnicodeDecodeError, ValueError):
        raise InvalidCursor("malformed cursor") from None
    if not isinstance(body, dict) or body.get("v") != VERSION:
        raise InvalidCursor("unknown cursor version")
    if body.get("s") != sort or body.get("f") != fhash:
        raise InvalidCursor("the cursor belongs to another sort or other filters")
    keys = body.get("k")
    if not isinstance(keys, list) or len(keys) != len(fields) or not all(
            KEY_CHECKS[f](v) for f, v in zip(fields, keys)):
        raise InvalidCursor("malformed cursor")
    return keys


def event_id(epoch, seq):
    return f"{epoch}.{seq}"


def parse_event_id(token):
    """(epoch, seq) of an event cursor; InvalidCursor if it isn't one."""
    m = _EVENT_ID.fullmatch(token or "") if isinstance(token, str) else None
    if m is None:
        raise InvalidCursor("an event cursor is <8 hex epoch>.<seq>")
    return m.group(1), int(m.group(2))
