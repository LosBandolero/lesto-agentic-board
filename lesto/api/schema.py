"""Request bodies checked against the OpenAPI document itself (ADR-0009 A.1 step 11, A.6).

The served document (docs/api/openapi-v1.json) is the contract, so v1 validates each request body against the
operation's own requestBody schema instead of a second, hand-kept copy of the rules. Only the subset A.6 allows
exists in the document: type (with "null"), properties, required, items, enum, maxLength, maximum, minimum,
pattern, $ref, additionalProperties. Unknown body fields are ignored (§5).

Each problem becomes an A.2 detail: required, invalid_type, invalid_format (pattern), invalid_value (enum),
too_long (maxLength), out_of_range (minimum/maximum). The first one names the error's `field`.
"""
import re

_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def resolve(spec, schema):
    while "$ref" in schema:
        node = spec
        for part in schema["$ref"].lstrip("#/").split("/"):
            node = node[part]
        schema = node
    return schema


def _name(path):
    out = ""
    for p in path:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else p)
    return out


def problems(spec, schema, value, path=()):
    """[(field, code, message)] for `value` against `schema`, in document order."""
    schema = resolve(spec, schema)
    field = _name(path) or None
    types = schema.get("type")
    if types is not None:
        types = [types] if isinstance(types, str) else types
        if not any(_TYPES[t](value) for t in types):
            want = " or ".join(t for t in types if t != "null") or "null"
            return [(field, "invalid_type", f"{field or 'the body'} must be {_a(want)}"
                     + (" or null" if "null" in types and want != "null" else ""))]
    if value is None:
        return []
    if "enum" in schema and value not in schema["enum"]:
        return [(field, "invalid_value", f"{field} must be one of {', '.join(map(str, schema['enum']))}")]
    out = []
    if isinstance(value, str):
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            out.append((field, "too_long", f"{field} is too long ({len(value)} characters; at most "
                                           f"{schema['maxLength']})"))
        elif "pattern" in schema and not re.search(schema["pattern"], value):
            out.append((field, "invalid_format", f"{field} has the wrong format"))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            out.append((field, "out_of_range", f"{field} must be at least {schema['minimum']}"))
        elif "maximum" in schema and value > schema["maximum"]:
            out.append((field, "out_of_range", f"{field} must be at most {schema['maximum']}"))
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            out += problems(spec, schema["items"], item, path + (i,))
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for name in schema.get("required", ()):
            if name not in value:
                out.append((_name(path + (name,)), "required", f"{_name(path + (name,))} is required"))
        for name, sub in props.items():
            if name in value:
                out += problems(spec, sub, value[name], path + (name,))
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            for name, v in value.items():
                if name not in props:
                    out += problems(spec, extra, v, path + (name,))
    return out


def _a(word):
    return ("an " if word[:1] in "aeiou" else "a ") + word
