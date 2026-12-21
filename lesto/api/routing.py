"""The v1 route table's machinery (ADR-0009 §12, A.1 steps 2, 3, 8).

A Route is one row of the table: method, path template (`/api/v1/projects/{key}`, compiled to a regex and emitted
as-is into OpenAPI), scope, allowed query parameters (and which may repeat), admin_fields, the handler, how it
reaches the database (tx) and its success status. The same table drives routing, 405 + Allow, the scope check,
strict query parsing, and the test that compares it with docs/api/openapi-v1.json both ways.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl

from .errors import ApiError, invalid, unknown_parameter

SCOPES = ("read", "write", "admin")  # ordered: read < write < admin


def scope_allows(have, need):
    """True if a principal with scope `have` may call a route that needs `need` ("none" needs nothing)."""
    if need == "none":
        return True
    return have in SCOPES and SCOPES.index(have) >= SCOPES.index(need)


@dataclass(frozen=True)
class Param:
    """A query parameter. kind: int (minimum/maximum), bool (true|false only, E11), enum (values), string
    (max_length, pattern), timestamp (RFC 3339, any offset), cursor (a list cursor; checked by the list), event
    (an event id, or `now` when allow_now)."""
    name: str
    kind: str = "string"
    repeatable: bool = False
    minimum: int = None
    maximum: int = None
    values: tuple = ()
    max_length: int = None
    pattern: str = None
    allow_now: bool = False
    default: object = None


LIMIT = Param("limit", "int", minimum=1, maximum=200, default=50)
CURSOR = Param("cursor", "string", max_length=1024)
ACTOR = Param("actor", "string", max_length=100)


@dataclass
class Route:
    method: str
    template: str
    scope: str
    handler: object
    query: tuple = ()
    admin_fields: tuple = ()
    tx: str = None          # "read", "write", "lock" (the write lock, no transaction), None (no database), or
    #                         "none" for a non-GET that must not get the default write transaction
    status: int = 200
    prepare: object = None  # fn(ctx, req), after validation and before any transaction: slow work (a password hash)
    idempotent: bool = True  # False: an Idempotency-Key is format-checked and otherwise ignored (the body or the
    #                          answer holds a secret, which must not be stored, not even as a hash of the request)
    regex: object = field(default=None, repr=False)
    names: tuple = ()

    def __post_init__(self):
        self.names = tuple(re.findall(r"\{(\w+)\}", self.template))
        parts = re.split(r"\{\w+\}", self.template)
        self.regex = re.compile("^" + "([^/]+)".join(re.escape(p) for p in parts) + "$")
        if self.tx is None and self.method != "GET":
            self.tx = "write"

    @property
    def params(self):
        return {p.name: p for p in self.query}


def match(routes, method, path):
    """(route, path params) for this method and path. 404 not_found if no template matches (A.1 step 2), 405
    method_not_allowed + Allow if one does with other methods (step 3)."""
    allowed = []
    for r in routes:
        m = r.regex.match(path)
        if m:
            if r.method == method:
                return r, dict(zip(r.names, m.groups()))
            allowed.append(r.method)
    if not allowed:
        raise ApiError(404, "not found", code="not_found")
    allow = ", ".join(sorted(set(allowed)))
    raise ApiError(405, f"{method} is not allowed here; allowed: {allow}", code="method_not_allowed",
                   headers={"Allow": allow})


_RFC3339 = re.compile(r"(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(\.\d+)?([Zz]|[+-]\d{2}:\d{2})")


def parse_rfc3339(text):
    """An aware UTC datetime for an RFC 3339 timestamp with any offset; ValueError otherwise."""
    m = _RFC3339.fullmatch(text or "")
    if not m:
        raise ValueError(text)
    y, mo, d, h, mi, s = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7)
    dt = datetime(y, mo, d, h, mi, s, int(round(float(frac) * 1_000_000)) if frac else 0, tzinfo=timezone.utc)
    off = m.group(8)
    if off not in ("Z", "z"):
        sign = 1 if off[0] == "+" else -1
        dt -= sign * timedelta(hours=int(off[1:3]), minutes=int(off[4:6]))
    return dt


_EVENT_ID = re.compile(r"[0-9a-f]{8}\.[0-9]+")  # the spec's pattern for after/before
_ISSUED_EVENT_ID = re.compile(r"[0-9a-f]{8}\.(0|[1-9][0-9]{0,18})")  # what the server hands out (cursor.py)


def parse_query(route, raw):
    """The query string, strictly (A.1 step 8): unknown -> 400 unknown_parameter; a non-repeatable one given twice
    -> 400 validation_failed (duplicate_parameter); a bad value -> 400 validation_failed or invalid_cursor.
    Returns {name: value} with every declared parameter (its default when absent); repeatable ones are lists."""
    params = route.params
    seen = {}
    for name, value in parse_qsl(raw or "", keep_blank_values=True):
        if name not in params:
            raise unknown_parameter(name)
        seen.setdefault(name, []).append(value)
    out = {}
    for name, p in params.items():
        values = seen.get(name)
        if values is None:
            out[name] = [] if p.repeatable else p.default
            continue
        if not p.repeatable and len(values) > 1:
            raise invalid(name, "duplicate_parameter", f"'{name}' may be given only once")
        checked = [_value(p, v) for v in values]
        out[name] = checked if p.repeatable else checked[0]
    return out


def _value(p, v):
    name = p.name
    if p.kind == "int":
        if not re.fullmatch(r"-?[0-9]{1,9}", v):
            raise invalid(name, "invalid_type", f"{name} must be an integer")
        n = int(v)
        if (p.minimum is not None and n < p.minimum) or (p.maximum is not None and n > p.maximum):
            raise invalid(name, "out_of_range", f"{name} must be {p.minimum}-{p.maximum}")
        return n
    if p.kind == "bool":
        if v not in ("true", "false"):
            raise invalid(name, "invalid_value", f"{name} must be true or false")
        return v == "true"
    if p.kind == "enum":
        if v not in p.values:
            raise invalid(name, "invalid_value", f"{name} must be one of {', '.join(p.values)}")
        return v
    if p.kind == "timestamp":
        try:
            return parse_rfc3339(v)
        except ValueError:
            raise invalid(name, "invalid_format", f"{name} must be an RFC 3339 timestamp, e.g. "
                                                  "2026-11-10T19:02:11Z") from None
    if p.kind == "event":
        # Not shaped like an event id at all: the parameter's spec pattern fails (validation_failed). Shaped like
        # one but never issued by a server (a leading zero, a seq past 64 bits): not a cursor (invalid_cursor).
        if p.allow_now and v == "now":
            return v
        if not _EVENT_ID.fullmatch(v):
            raise invalid(name, "invalid_format", f"{name} must be an event id (<epoch>.<seq>)"
                                                  + (" or now" if p.allow_now else ""))
        if not _ISSUED_EVENT_ID.fullmatch(v):
            raise ApiError(400, f"{name} is not an event cursor", code="invalid_cursor", field=name)
        return v
    if p.max_length is not None and len(v) > p.max_length:
        if name == "cursor":
            raise ApiError(400, "malformed cursor", code="invalid_cursor", field=name)
        raise invalid(name, "too_long", f"{name} is too long (at most {p.max_length} characters)")
    if p.pattern is not None and not re.fullmatch(p.pattern, v):
        raise invalid(name, "invalid_format", f"{name} has the wrong format")
    return v
