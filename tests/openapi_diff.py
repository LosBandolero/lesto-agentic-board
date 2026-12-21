"""Breaking-change diff between two OpenAPI v1 documents (ADR-0009 §13, A.6; TKT-108). Stdlib only.

    diff_specs(baseline, spec) -> [Change(kind, where, what)], kind "breaking" or "additive"

The rules, from the baseline (old) to the spec (new):

- Operations: a removed path or method is breaking; a new one is additive. A higher `x-scope`, or a new
  `x-admin-fields` entry, is breaking (a token that worked stops working).
- Parameters (by `in` + `name`): removed, optional -> required, or a new required one is breaking.
- Request body: removed, or optional -> required, is breaking.
- Responses: a removed status is breaking; a new 2xx/3xx is breaking too (a client built for 201 now gets
  200); a new 4xx/5xx is additive. A removed header or media type is breaking. A removed code in
  `x-error-codes` is breaking (a code that moved to another status shows up as removed from the old one).
- Schemas, compared by where they are used, so "request" (parameters, bodies) and "response" (bodies,
  headers) can differ:
  - a removed property is breaking in both directions
  - response: a field no longer required, or a new type (`string` -> `string|null`), is breaking
  - request: a newly required field, or a type no longer accepted, is breaking
  - any enum losing a value is breaking (error codes and event types are open enums, and removing them is
    still breaking, §13); a **closed** enum gaining a value in a response is breaking, an `x-open-enum`
    gaining one is additive
  - a tighter `maxLength`, `maximum` or `minimum`, or a new or changed `pattern`, is breaking (a regex can't
    be proven looser, so a loosened pattern needs `bin/api-baseline --accept-breaking` with that reason)
  - a changed or removed `default` (`limit`, `sort`, `per_column`, ...) is breaking
- Event types (`x-event-types` on `Event`): a removed type, data field, or a changed subject is breaking.
- Shared responses (`components.responses`): a removed `x-error-codes` entry is breaking (405 lives only there).
- Anything marked `x-unstable` in the baseline is skipped; marking a stable part `x-unstable` is breaking.

`normalise()` drops the human text (descriptions, summaries, titles, examples), so a typo fix never needs a
new baseline, while every other difference does.
"""
import json
from collections import namedtuple
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC_PATH = ROOT / "docs" / "api" / "openapi-v1.json"
BASELINE_PATH = ROOT / "docs" / "api" / "openapi-v1.baseline.json"
CHANGELOG_PATH = ROOT / "docs" / "api" / "CHANGELOG.md"
POLICY = ("docs/api/deprecation-policy.md, section 8 \"How the promise is enforced\" (the \"For contributors\" "
          "paragraph)")

METHODS = ("get", "put", "post", "delete", "patch")
SCOPE_RANK = {"none": 0, "read": 1, "write": 2, "admin": 3}
ANNOTATIONS = ("description", "summary", "title", "examples", "example")

Change = namedtuple("Change", "kind where what")


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def resolve(spec, ref):
    if not ref.startswith("#/"):
        raise ValueError(f"only local $refs are supported: {ref}")
    node = spec
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


def normalise(node):
    """The document without its human text. An annotation is a string or list value under one of
    ANNOTATIONS; a property *named* `description` or `title` is a dict (a schema), so it stays."""
    if isinstance(node, dict):
        return {k: normalise(v) for k, v in node.items() if not (k in ANNOTATIONS and not isinstance(v, dict))}
    if isinstance(node, list):
        return [normalise(v) for v in node]
    return node


def _types(schema):
    """The set of JSON types a schema allows, or None for any."""
    t = schema.get("type")
    if t is None:
        return None
    return set(t if isinstance(t, list) else [t])


def _covers(types, t):
    """Does a type set allow t? `number` covers `integer`."""
    return types is None or t in types or (t == "integer" and "number" in types)


class _Differ:
    def __init__(self, old, new):
        self.old, self.new = old, new
        self.changes = []
        self.seen = set()

    def add(self, kind, where, what):
        self.changes.append(Change(kind, where, what))

    def breaking(self, where, what):
        self.add("breaking", where, what)

    def additive(self, where, what):
        self.add("additive", where, what)

    # --- the document
    def run(self):
        old_paths, new_paths = self.old.get("paths", {}), self.new.get("paths", {})
        for path, item in old_paths.items():
            for method in METHODS:
                if method not in item:
                    continue
                where = f"{method.upper()} {path}"
                op = item[method]
                if op.get("x-unstable"):
                    continue
                new_op = new_paths.get(path, {}).get(method)
                if new_op is None:
                    self.breaking(where, "operation removed")
                else:
                    self.operation(where, item, op, new_paths[path], new_op)
        for path, item in new_paths.items():
            for method in METHODS:
                if method in item and method not in old_paths.get(path, {}):
                    self.additive(f"{method.upper()} {path}", "operation added")
        self.shared_responses()
        self.version()
        return self.changes

    def version(self):
        def parts(spec):
            try:
                return tuple(int(x) for x in str(spec.get("info", {}).get("version", "")).split("."))
            except ValueError:
                return None
        old, new = parts(self.old), parts(self.new)
        if old and new and new < old:
            self.breaking("info.version", f"api_version went backwards: {self.old['info']['version']} -> "
                                          f"{self.new['info']['version']}")

    def shared_responses(self):
        old = self.old.get("components", {}).get("responses", {})
        new = self.new.get("components", {}).get("responses", {})
        for name, resp in old.items():
            where = f"components.responses.{name}"
            if name not in new:
                continue  # unused shared responses are not contract; the operations that used them are checked
            self.codes(where, resp.get("x-error-codes", []), new[name].get("x-error-codes", []))

    def codes(self, where, old, new):
        for code in old:
            if code not in new:
                self.breaking(where, f"error code `{code}` removed")
        for code in new:
            if code not in old:
                self.additive(where, f"error code `{code}` added")

    # --- one operation
    def operation(self, where, old_item, old, new_item, new):
        if new.get("x-unstable"):
            self.breaking(where, "operation marked x-unstable (taken out of the compatibility promise)")
            return
        o_scope, n_scope = SCOPE_RANK.get(old.get("x-scope"), 0), SCOPE_RANK.get(new.get("x-scope"), 0)
        if n_scope > o_scope:
            self.breaking(where, f"needs a higher scope: {old.get('x-scope')} -> {new.get('x-scope')}")
        elif n_scope < o_scope:
            self.additive(where, f"needs a lower scope: {old.get('x-scope')} -> {new.get('x-scope')}")
        for field in new.get("x-admin-fields", []):
            if field not in old.get("x-admin-fields", []):
                self.breaking(where, f"body field `{field}` now needs admin")
        self.parameters(where, self._params(self.old, old_item, old), self._params(self.new, new_item, new))
        self.request_body(where, old.get("requestBody"), new.get("requestBody"))
        self.responses(where, old, new)

    def _params(self, spec, item, op):
        out = {}
        for p in item.get("parameters", []) + op.get("parameters", []):
            if "$ref" in p:
                p = resolve(spec, p["$ref"])
            out[(p["in"], p["name"])] = p
        return out

    def parameters(self, where, old, new):
        for key, p in old.items():
            at = f"{where} {key[0]} parameter `{key[1]}`"
            if p.get("x-unstable"):
                continue
            if key not in new:
                self.breaking(at, "parameter removed")
                continue
            q = new[key]
            if q.get("required") and not p.get("required"):
                self.breaking(at, "optional -> required")
            self.schema(at, p.get("schema", {}), q.get("schema", {}), "request")
        for key, q in new.items():
            if key not in old:
                at = f"{where} {key[0]} parameter `{key[1]}`"
                if q.get("required"):
                    self.breaking(at, "new required parameter")
                else:
                    self.additive(at, "optional parameter added")

    def request_body(self, where, old, new):
        at = f"{where} request body"
        if old is None:
            if new is not None:
                (self.breaking if new.get("required") else self.additive)(at, "request body added")
            return
        if new is None:
            self.breaking(at, "request body removed")
            return
        if new.get("required") and not old.get("required"):
            self.breaking(at, "optional -> required")
        self.content(at, old.get("content", {}), new.get("content", {}), "request")

    def content(self, where, old, new, direction):
        for media, m in old.items():
            if media not in new:
                self.breaking(where, f"media type {media} removed")
            elif "schema" in m:
                self.schema(f"{where} {media}", m["schema"], new[media].get("schema", {}), direction)

    def responses(self, where, old, new):
        old_r, new_r = old.get("responses", {}), new.get("responses", {})
        for status, resp in old_r.items():
            at = f"{where} -> {status}"
            if status not in new_r:
                self.breaking(at, "response status removed")
                continue
            o = resolve(self.old, resp["$ref"]) if "$ref" in resp else resp
            n = resolve(self.new, new_r[status]["$ref"]) if "$ref" in new_r[status] else new_r[status]
            for name, h in o.get("headers", {}).items():
                if name not in n.get("headers", {}):
                    self.breaking(at, f"header {name} removed")
                else:
                    oh = resolve(self.old, h["$ref"]) if "$ref" in h else h
                    nh = n["headers"][name]
                    nh = resolve(self.new, nh["$ref"]) if "$ref" in nh else nh
                    self.schema(f"{at} header {name}", oh.get("schema", {}), nh.get("schema", {}), "response")
            for name in n.get("headers", {}):
                if name not in o.get("headers", {}):
                    self.additive(at, f"header {name} added")
            self.content(at, o.get("content", {}), n.get("content", {}), "response")
        for status in new_r:
            if status not in old_r:
                at = f"{where} -> {status}"
                if status[:1] in ("2", "3"):
                    self.breaking(at, f"new success status (was {', '.join(s for s in old_r if s[:1] in '23')})")
                else:
                    self.additive(at, "error status added")
        o_codes, n_codes = old.get("x-error-codes", {}), new.get("x-error-codes", {})
        for status, codes in o_codes.items():
            self.codes(f"{where} -> {status}", codes, n_codes.get(status, []))
        for status, codes in n_codes.items():
            if status not in o_codes:
                self.codes(f"{where} -> {status}", [], codes)

    # --- schemas
    def schema(self, where, old, new, direction):
        o_ref, n_ref = old.get("$ref"), new.get("$ref")
        if o_ref or n_ref:
            key = (o_ref, n_ref, direction)
            if key in self.seen:
                return
            self.seen.add(key)
            if o_ref:
                old = resolve(self.old, o_ref)
            if n_ref:
                new = resolve(self.new, n_ref)
            if n_ref:
                where = f"{where} ({n_ref.rsplit('/', 1)[-1]})"
        if old.get("x-unstable"):
            return
        if new.get("x-unstable"):
            self.breaking(where, "marked x-unstable (taken out of the compatibility promise)")
            return
        resp = direction == "response"
        self.types(where, old, new, resp)
        self.enum(where, old, new, resp)
        self.limits(where, old, new)
        if "default" in old and new.get("default", object()) != old["default"]:
            self.breaking(where, f"default changed: {old['default']!r} -> {new.get('default', '(none)')!r}")
        elif "default" in new and "default" not in old:
            self.additive(where, f"default documented: {new['default']!r}")
        self.required(where, set(old.get("required", [])), set(new.get("required", [])), resp)
        o_props, n_props = old.get("properties", {}), new.get("properties", {})
        for name, sub in o_props.items():
            if name not in n_props:
                if not sub.get("x-unstable"):
                    self.breaking(f"{where}.{name}", "field removed")
            else:
                self.schema(f"{where}.{name}", sub, n_props[name], direction)
        for name in n_props:
            if name not in o_props:
                self.additive(f"{where}.{name}", "field added")
        if "items" in old:
            self.schema(f"{where}[]", old["items"], new.get("items", {}), direction)
        self.additional(where, old.get("additionalProperties"), new.get("additionalProperties"), direction)
        if "x-event-types" in old:
            self.event_types(where, old["x-event-types"], new.get("x-event-types", {}))

    def types(self, where, old, new, resp):
        ot, nt = _types(old), _types(new)
        if resp:
            if ot is None:
                return
            if nt is None:
                self.breaking(where, f"type {'|'.join(sorted(ot))} -> any")
                return
            extra = sorted(t for t in nt if not _covers(ot, t))
            if extra:
                self.breaking(where, f"type {'|'.join(sorted(ot))} -> {'|'.join(sorted(nt))}: may now be "
                                     f"{', '.join(extra)}")
        else:
            if ot is None:
                if nt is not None:
                    self.breaking(where, f"input restricted to {'|'.join(sorted(nt))}")
                return
            lost = sorted(t for t in ot if not _covers(nt, t))
            if lost:
                self.breaking(where, f"type {'|'.join(sorted(ot))} -> {'|'.join(sorted(nt or []))}: "
                                     f"no longer accepts {', '.join(lost)}")
            elif nt is not None and nt - ot:
                self.additive(where, f"now also accepts {', '.join(sorted(nt - ot))}")

    def enum(self, where, old, new, resp):
        oe, ne = old.get("enum"), new.get("enum")
        o_open, n_open = bool(old.get("x-open-enum")), bool(new.get("x-open-enum"))
        if oe is None and ne is None:
            return
        if oe is None:
            (self.additive if resp else self.breaking)(where, f"restricted to {ne}")
            return
        if ne is None:
            if resp and not o_open:
                self.breaking(where, "closed enum no longer listed (any value may come back)")
            else:
                self.additive(where, "enum restriction lifted")
            return
        for v in oe:
            if v not in ne:
                self.breaking(where, f"enum value {v!r} removed")
        added = [v for v in ne if v not in oe]
        if added:
            if resp and not o_open:
                self.breaking(where, f"closed enum gained {added} (mark it x-open-enum only in a new major)")
            else:
                self.additive(where, f"enum value(s) {added} added")
        if resp and n_open and not o_open:
            self.breaking(where, "closed enum made open (x-open-enum)")

    def limits(self, where, old, new):
        for key, tighter in (("maxLength", lambda o, n: n < o), ("maximum", lambda o, n: n < o),
                             ("minimum", lambda o, n: n > o)):
            o, n = old.get(key), new.get(key)
            if o == n:
                continue
            if n is not None and (o is None or tighter(o, n)):
                self.breaking(where, f"{key} tightened: {o if o is not None else '(none)'} -> {n}")
            else:
                self.additive(where, f"{key} loosened: {o} -> {n if n is not None else '(none)'}")
        o, n = old.get("pattern"), new.get("pattern")
        if o != n:
            if n is None:
                self.additive(where, f"pattern {o!r} removed")
            else:
                self.breaking(where, f"pattern {o!r} -> {n!r} (a changed pattern can't be proven looser)")

    def required(self, where, old, new, resp):
        if resp:
            for name in sorted(old - new):
                self.breaking(f"{where}.{name}", "response field no longer required (may be missing)")
        else:
            for name in sorted(new - old):
                self.breaking(f"{where}.{name}", "optional -> required")
            for name in sorted(old - new):
                self.additive(f"{where}.{name}", "required -> optional")

    def additional(self, where, old, new, direction):
        resp = direction == "response"
        if isinstance(old, dict) and isinstance(new, dict):
            self.schema(f"{where}{{*}}", old, new, direction)
        elif isinstance(old, dict):
            (self.breaking if resp else self.additive)(f"{where}{{*}}", "map values no longer described")
        elif isinstance(new, dict) and not resp:
            self.breaking(f"{where}{{*}}", "map values newly restricted")
        elif new is False and old is not False and not resp:
            self.breaking(where, "undocumented body fields now refused (additionalProperties: false)")

    def event_types(self, where, old, new):
        for t, info in old.items():
            at = f"{where} event type `{t}`"
            if t not in new:
                self.breaking(at, "event type removed")
                continue
            for field in info.get("data", []):
                if field not in new[t].get("data", []):
                    self.breaking(at, f"data field `{field}` removed")
            for key in ("subject", "subject_key"):
                if info.get(key) != new[t].get(key):
                    self.breaking(at, f"{key} changed: {info.get(key)!r} -> {new[t].get(key)!r}")
        for t in new:
            if t not in old:
                self.additive(f"{where} event type `{t}`", "event type added")


def diff_specs(old, new):
    """Every contract change from `old` (the baseline) to `new` (the spec), breaking first."""
    changes = _Differ(old, new).run()
    return sorted(changes, key=lambda c: c.kind != "breaking")


def breaking(changes):
    return [c for c in changes if c.kind == "breaking"]


def format_changes(changes, limit=None):
    shown = changes if limit is None else changes[:limit]
    lines = [f"  [{c.kind}] {c.where}: {c.what}" for c in shown]
    if limit is not None and len(changes) > limit:
        lines.append(f"  ... and {len(changes) - limit} more")
    return "\n".join(lines)


def breaking_message(changes):
    """The failure text for contributors: what broke, and where the rules are."""
    return (f"{len(changes)} breaking change(s) to the v1 contract, compared with "
            f"{BASELINE_PATH.relative_to(ROOT)}:\n{format_changes(changes, 40)}\n\n"
            f"Read {POLICY}: make the change additive (a new optional field instead of a renamed one, say), or "
            f"deprecate the old behaviour and keep it working. If the break is deliberate (preview period, or a "
            f"security fix), record it with: bin/api-baseline --accept-breaking \"<reason>\"")
