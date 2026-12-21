"""Validate JSON values against the OpenAPI v1 schema subset (ADR-0009 A.6; TKT-108). Stdlib only.

The subset: `type` (a name or a list, `"null"` included), `properties`, `required`, `items`, `enum`,
`maxLength`, `maximum`, `minimum`, `pattern`, `$ref` (local) and `additionalProperties`. Annotations
(`description`, `default`, ...) and `x-*` extensions are ignored, except:

- `x-unstable: true`: the value is not checked at all (`meta.ui`; it follows the web UI).
- `x-open-enum: true`: in lax mode an unknown value passes (what a client must do). Strict mode, which the
  contract tests use, fails it: the server we test must document every value it sends.

Strict mode also fails every **undocumented field**: an object schema that leaves `additionalProperties`
unset allows only its `properties`. That catches serialiser leaks (a new DB column, an internal id).
`additionalProperties: true` or a schema (maps) opts out. Any other keyword raises SchemaError, so the spec
can't quietly use something this module doesn't check.
"""
import json
import re

SUBSET = {"type", "properties", "required", "items", "enum", "maxLength", "maximum", "minimum", "pattern", "$ref",
          "additionalProperties"}
ANNOTATIONS = {"description", "default", "deprecated", "title", "examples"}
TYPES = {"string", "integer", "number", "boolean", "object", "array", "null"}


class SchemaError(Exception):
    """The schema itself is outside the subset."""


def json_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def is_type(value, t):
    actual = json_type(value)
    if t == "number":
        return actual in ("integer", "number")
    if t == "integer":
        return actual == "integer" or (actual == "number" and value.is_integer())
    return actual == t


class Validator:
    def __init__(self, spec, strict=True):
        self.spec = spec
        self.strict = strict
        self._patterns = {}

    def resolve(self, ref):
        if not ref.startswith("#/"):
            raise SchemaError(f"only local $refs are supported: {ref}")
        node = self.spec
        try:
            for part in ref[2:].split("/"):
                node = node[part.replace("~1", "/").replace("~0", "~")]
        except (KeyError, TypeError):
            raise SchemaError(f"unresolvable $ref {ref}") from None
        return node

    def errors(self, schema, value, where="$"):
        """Every problem, as 'path: message' strings (empty when the value is valid)."""
        out = []
        self._check(schema, value, where, out)
        return out

    def validate(self, schema, value, where="$"):
        """Raise AssertionError listing every problem."""
        out = self.errors(schema, value, where)
        if out:
            raise AssertionError("does not match the spec:\n  " + "\n  ".join(out[:30]))

    def _check(self, schema, value, at, out):
        if not isinstance(schema, dict):
            raise SchemaError(f"{at}: a schema must be an object, got {schema!r}")
        if "$ref" in schema:
            return self._check(self.resolve(schema["$ref"]), value, at, out)
        unknown = {k for k in schema if not k.startswith("x-")} - SUBSET - ANNOTATIONS
        if unknown:
            raise SchemaError(f"{at}: keyword(s) outside the A.6 subset: {sorted(unknown)}")
        if schema.get("x-unstable"):
            return
        types = schema.get("type")
        if types is not None:
            names = types if isinstance(types, list) else [types]
            bad = set(names) - TYPES
            if bad:
                raise SchemaError(f"{at}: unknown type(s) {sorted(bad)}")
            if not any(is_type(value, t) for t in names):
                out.append(f"{at}: expected {'|'.join(names)}, got {json_type(value)} {_short(value)}")
                return
        if "enum" in schema and value not in schema["enum"] and (self.strict or not schema.get("x-open-enum")):
            open_note = " (x-open-enum: add the value to the spec)" if schema.get("x-open-enum") else ""
            out.append(f"{at}: {_short(value)} is not one of {schema['enum']}{open_note}")
        if isinstance(value, str):
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                out.append(f"{at}: {len(value)} characters, more than maxLength {schema['maxLength']}")
            if "pattern" in schema and not self._pattern(schema["pattern"]).search(value):
                out.append(f"{at}: {_short(value)} does not match {schema['pattern']}")
        if json_type(value) in ("integer", "number"):
            if "maximum" in schema and value > schema["maximum"]:
                out.append(f"{at}: {value} is above maximum {schema['maximum']}")
            if "minimum" in schema and value < schema["minimum"]:
                out.append(f"{at}: {value} is below minimum {schema['minimum']}")
        if isinstance(value, list) and "items" in schema:
            for n, item in enumerate(value):
                self._check(schema["items"], item, f"{at}[{n}]", out)
        if isinstance(value, dict):
            self._object(schema, value, at, out)

    def _object(self, schema, value, at, out):
        props = schema.get("properties", {})
        for name in schema.get("required", []):
            if name not in value:
                out.append(f"{at}: required field `{name}` is missing")
        extra_schema = schema.get("additionalProperties")
        for name, item in value.items():
            where = f"{at}.{name}"
            if name in props:
                self._check(props[name], item, where, out)
            elif isinstance(extra_schema, dict):
                self._check(extra_schema, item, where, out)
            elif extra_schema is False or (extra_schema is None and self.strict):
                out.append(f"{where}: undocumented field (strict mode: add it to the spec, or stop sending it)")

    def _pattern(self, pattern):
        if pattern not in self._patterns:
            self._patterns[pattern] = re.compile(pattern)
        return self._patterns[pattern]


class ResponseChecker:
    """One HTTP response against its operation in the spec: status, headers, body, error envelope and code.

        checker.errors("get", "/api/v1/tickets/{key}", 200, headers, raw_body) -> [problems]

    - The status must be documented for the operation; 405 may come from any path (MethodNotAllowed).
    - `API-Version` and `Request-Id` are on every response; `Location`, `WWW-Authenticate`, `Allow` and
      `Retry-After` must be there whenever the response documents them. Documented headers that are present
      must match their schema; other headers (Date, Server, Content-Type, ...) are not contract.
    - A documented JSON body must be JSON (Content-Type application/json) and validate in strict mode; a
      response without content (204) must have an empty body.
    - Errors: `error.code` is one of the operation's `x-error-codes` for that status, and `error.request_id`
      equals the `Request-Id` header.
    - A deprecated operation sends `Deprecation`.
    """
    ALWAYS = ("API-Version", "Request-Id")
    WHEN_DOCUMENTED = ("Location", "WWW-Authenticate", "Allow", "Retry-After")

    def __init__(self, spec, strict=True):
        self.spec = spec
        self.validator = Validator(spec, strict=strict)

    def _deref(self, node):
        return self.validator.resolve(node["$ref"]) if "$ref" in node else node

    def errors(self, method, template, status, headers, raw):
        """headers: any mapping with a case-insensitive .get (http.client's HTTPMessage); raw: body bytes.
        A method the path doesn't have is fine with status 405 (checked against the shared response)."""
        if template not in self.spec["paths"]:
            raise KeyError(f"{template} is not a path in the spec")
        status = str(status)
        op = self.spec["paths"][template].get(method.lower())
        if op is None:
            if status != "405":
                return [f"{method.upper()} {template} is not in the spec, so only 405 fits; got {status}"]
            op = {"responses": {}}
        if status in op["responses"]:
            resp, codes = self._deref(op["responses"][status]), op.get("x-error-codes", {}).get(status)
        elif status == "405":
            resp = self.spec["components"]["responses"]["MethodNotAllowed"]
            codes = resp.get("x-error-codes")
        else:
            return [f"status {status} is not documented for {method.upper()} {template} "
                    f"(documented: {', '.join(op['responses'])})"]
        out = []
        documented = {name: self._deref(h) for name, h in resp.get("headers", {}).items()}
        for name in self.ALWAYS + tuple(n for n in self.WHEN_DOCUMENTED if n in documented):
            if headers.get(name) is None:
                out.append(f"header {name} is missing")
        for name, h in documented.items():
            value = headers.get(name)
            if value is not None and "schema" in h:
                out += [f"header {e}" for e in self.validator.errors(h["schema"], value, name)]
        if op.get("deprecated") and headers.get("Deprecation") is None:
            out.append("deprecated operation without a Deprecation header")
        media = resp.get("content", {}).get("application/json")
        if media is None:
            if raw:
                out.append(f"expected no body, got {_short(raw)}")
            return out
        ctype = headers.get("Content-Type") or ""
        if not ctype.startswith("application/json"):
            out.append(f"Content-Type is {ctype!r}, not application/json")
        try:
            body = json.loads(raw)
        except ValueError:
            return out + [f"body is not JSON: {_short(raw)}"]
        out += self.validator.errors(media.get("schema", {}), body)
        if status[0] in "45" and isinstance(body, dict) and isinstance(body.get("error"), dict):
            err = body["error"]
            if codes is not None and err.get("code") not in codes:
                out.append(f"error code {err.get('code')!r} is not in x-error-codes[{status}] = {codes}")
            if err.get("request_id") != headers.get("Request-Id"):
                out.append(f"error.request_id {err.get('request_id')!r} != Request-Id header "
                           f"{headers.get('Request-Id')!r}")
        return out


def _short(value):
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."
