"""The OpenAPI v1 document (TKT-77) and the API parity inventory (TKT-106), checked without a server.

- docs/api/openapi-v1.json is valid JSON, OpenAPI 3.1, and every $ref resolves.
- Its operations are exactly the built routes of docs/api-v1.md (method, path, scope), both ways. Rows marked later are
  absent unless marked x-unstable.
- It stays inside ADR-0009 A.6's schema subset (no oneOf/anyOf/allOf), names no product (ADR-0009 §2), and
  carries every error code of §5, every details code of A.2 and every event type of §9.
- docs/api-parity.md mentions every legacy route in server.py, every MCP tool and every CLI command.
- The web UI calls only operations of the spec, under /api/v1 (TKT-106: no private endpoints).

The contract tests against a running server (TKT-108) build on this file; this one only reads documents.
"""
import json
import re
import unittest

from harness import ROOT

SPEC_PATH = ROOT / "docs" / "api" / "openapi-v1.json"
ROUTES_MD = ROOT / "docs" / "api-v1.md"
ADR = ROOT / "docs" / "adr" / "0009-public-api-v1.md"
PARITY = ROOT / "docs" / "api-parity.md"

METHODS = ("get", "put", "post", "delete", "patch")
SCOPES = ("none", "read", "write", "admin")
# ADR-0009 A.6: the only validation keywords a schema may use...
SUBSET = {"type", "properties", "required", "items", "enum", "maxLength", "maximum", "minimum", "pattern", "$ref",
          "additionalProperties"}
# ...plus annotations, which never change what validates.
ANNOTATIONS = {"description", "default", "deprecated", "title", "examples"}
FORBIDDEN_NAMES = ("lesto", "baton", "ticketing")


def load_spec():
    return json.loads(SPEC_PATH.read_text(encoding="utf-8"))


def route_rows():
    """[(methods, path, scope word, notes)] from api-v1.md's route table."""
    rows = []
    for line in ROUTES_MD.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\| ([A-Z /]+) \| `(/api[^`]*)` \| ([^|]+) \|[^|]*\|(.*)\|\s*$", line)
        if m:
            methods = [x.strip().lower() for x in m.group(1).split("/")]
            rows.append((methods, m.group(2), m.group(3).strip().split()[0], m.group(4)))
    return rows


def spec_operations(spec):
    return {(method, path): op for path, item in spec["paths"].items() for method, op in item.items()
            if method in METHODS}


def walk(node, path=()):
    """Yield (path, dict) for every dict in the document."""
    if isinstance(node, dict):
        yield path, node
        for k, v in node.items():
            yield from walk(v, path + (k,))
    elif isinstance(node, list):
        for n, v in enumerate(node):
            yield from walk(v, path + (n,))


def schemas(spec):
    """Every JSON Schema in the document, as (where, schema): components, parameters, headers, media types."""
    found = []

    def add(where, sch):
        found.append((where, sch))
        for k in ("properties",):
            for name, sub in (sch.get(k) or {}).items():
                add(f"{where}.{name}", sub)
        if isinstance(sch.get("items"), dict):
            add(f"{where}[]", sch["items"])
        if isinstance(sch.get("additionalProperties"), dict):
            add(f"{where}{{}}", sch["additionalProperties"])

    for name, sch in spec["components"]["schemas"].items():
        add(name, sch)
    for where, node in walk(spec):
        if "schema" in node and isinstance(node["schema"], dict) and where[:2] != ("components", "schemas"):
            add("/".join(map(str, where)), node["schema"])
    return found


def resolve(spec, ref):
    assert ref.startswith("#/"), ref
    node = spec
    for part in ref[2:].split("/"):
        node = node[part.replace("~1", "/").replace("~0", "~")]
    return node


class SpecDocument(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = load_spec()
        cls.ops = spec_operations(cls.spec)

    def test_openapi_31_with_title_and_version(self):
        self.assertTrue(self.spec["openapi"].startswith("3.1."))
        self.assertTrue(self.spec["info"]["title"])
        self.assertRegex(self.spec["info"]["version"], r"^1\.[0-9]+$")

    def test_every_ref_resolves(self):
        for where, node in walk(self.spec):
            if "$ref" in node:
                with self.subTest(at="/".join(map(str, where))):
                    resolve(self.spec, node["$ref"])

    def test_operation_ids_unique_and_scoped(self):
        ids = [op["operationId"] for op in self.ops.values()]
        self.assertEqual(len(ids), len(set(ids)))
        for (method, path), op in self.ops.items():
            with self.subTest(op=f"{method.upper()} {path}"):
                scope = op["x-scope"]
                self.assertIn(scope, SCOPES)
                if scope == "none":
                    self.assertEqual(op["security"], [])
                else:
                    self.assertEqual(op["security"], [{"bearer": [scope]}])

    def test_routes_match_the_route_table_both_ways(self):
        """api-v1.md is what the spec is built from: every built row is an operation with the same scope, every
        operation is a built row, and rows marked **later** stay out (or are marked x-unstable)."""
        table, m2 = {}, set()
        for methods, path, scope, notes in route_rows():
            for method in methods:
                if "**later**" in notes:
                    m2.add((method, path))
                else:
                    table[(method, path)] = scope
        self.assertGreater(len(table), 30, "the route table parser found too few rows")
        self.assertEqual(sorted(set(table) - set(self.ops)), [], "routes in api-v1.md missing from the spec")
        self.assertEqual(sorted(set(self.ops) - set(table) - m2), [], "operations in the spec missing from api-v1.md")
        for key, scope in table.items():
            with self.subTest(route=key):
                self.assertEqual(self.ops[key]["x-scope"], scope)
        for key in m2 & set(self.ops):
            with self.subTest(m2=key):
                self.assertTrue(self.ops[key].get("x-unstable"), f"{key} is marked later: leave it out or mark it x-unstable")

    def test_name_neutral(self):
        """ADR-0009 §2: no product name in paths, parameters, headers, fields, codes or descriptions. Only
        info.title may carry it (TKT-77)."""
        doc = json.loads(json.dumps(self.spec))
        doc["info"].pop("title")
        text = json.dumps(doc).lower()
        for name in FORBIDDEN_NAMES:
            self.assertNotIn(name, text)

    def test_schema_subset(self):
        """ADR-0009 A.6: the validator stays a small stdlib module."""
        text = json.dumps(self.spec)
        for banned in ("oneOf", "anyOf", "allOf", "nullable"):
            self.assertNotIn(f'"{banned}"', text)
        for where, sch in schemas(self.spec):
            with self.subTest(schema=where):
                extra = {k for k in sch if not k.startswith("x-")} - SUBSET - ANNOTATIONS
                self.assertEqual(extra, set())
                types = sch.get("type", [])
                for t in (types if isinstance(types, list) else [types]):
                    self.assertIn(t, ("string", "integer", "number", "boolean", "object", "array", "null"))
                if "$ref" in sch:
                    self.assertEqual(set(sch) - {"$ref", "description"}, set(), "keep $ref schemas bare")

    def test_error_codes_match_the_adr(self):
        adr = ADR.read_text(encoding="utf-8")
        section5 = adr[adr.index("## 5. Errors"):adr.index("## 6. Lists")]
        codes = set()
        for status, cell in re.findall(r"^\s*\| (\d{3}) \| (.+?) \|\s*$", section5, re.M):
            codes |= set(re.findall(r"`([a-z_]+)`", cell))
        e10 = adr[adr.index("- **E10."):adr.index("- **E11.")]  # specific 409 codes, added to §5's open list
        codes |= set(re.findall(r"^\s*- `([a-z_]+)`:", e10, re.M))
        self.assertLessEqual({"workflow_not_available", "no_release_step"}, codes)
        details = set(re.findall(r"^\| `([a-z_]+)`(?: / `([a-z_]+)`)? \|", adr[adr.index("### A.2"):adr.index("### A.3")],
                                 re.M))
        details = {c for pair in details for c in pair if c}
        schemas_ = self.spec["components"]["schemas"]
        self.assertEqual(set(schemas_["ErrorCode"]["enum"]), codes)
        self.assertTrue(schemas_["ErrorCode"]["x-open-enum"])
        self.assertEqual(set(schemas_["ErrorDetail"]["properties"]["code"]["enum"]), details)
        listed = set()
        for resp in self.spec["components"]["responses"].values():
            listed |= set(resp["x-error-codes"])
        self.assertEqual(listed, codes, "every error code has a shared response")
        for (method, path), op in self.ops.items():
            for status, op_codes in op["x-error-codes"].items():
                with self.subTest(op=f"{method.upper()} {path}", status=status):
                    self.assertIn(status, op["responses"])
                    shared = resolve(self.spec, op["responses"][status]["$ref"])["x-error-codes"]
                    self.assertLessEqual(set(op_codes), set(shared))

    def test_event_types_match_the_adr(self):
        adr = ADR.read_text(encoding="utf-8")
        section9 = adr[adr.index("## 9. Event model"):adr.index("M2 adds")]
        types = set(re.findall(r"`([a-z_]+\.[a-z_]+)`", section9))
        event = self.spec["components"]["schemas"]["Event"]
        self.assertEqual(set(self.spec["components"]["schemas"]["EventType"]["enum"]), types)
        self.assertEqual(set(event["x-event-types"]), types)
        data = set(self.spec["components"]["schemas"]["EventData"]["properties"])
        for t, info in event["x-event-types"].items():
            with self.subTest(type=t):
                self.assertLessEqual(set(info["data"]), data)

    def test_lists_paginate_alike(self):
        """Every list is {items, next_cursor}, takes limit 1-200 (default 50), and the change feed adds has_more."""
        limit = self.spec["components"]["parameters"]["limit"]["schema"]
        self.assertEqual((limit["minimum"], limit["maximum"], limit["default"]), (1, 200, 50))
        lists = 0
        for (method, path), op in self.ops.items():
            if method != "get":  # a PUT that answers with the list it just set is not a list to page through
                continue         # (setProjectOwners, TKT-231: next_cursor is always null there)
            ok = op["responses"].get("200", {}).get("content", {}).get("application/json", {}).get("schema", {})
            target = resolve(self.spec, ok["$ref"]) if "$ref" in ok else ok
            if set(target.get("properties", {})) >= {"items", "next_cursor"}:
                lists += 1
                with self.subTest(op=f"{method.upper()} {path}"):
                    params = [p.get("$ref", "") for p in op.get("parameters", [])]
                    self.assertIn("#/components/parameters/limit", params)
                    if path.endswith("/events"):
                        self.assertIn("has_more", target["required"])
                    else:
                        self.assertIn("#/components/parameters/cursor", params)
        self.assertGreaterEqual(lists, 10)

    def test_writes_take_an_idempotency_key(self):
        """ADR-0009 A.3: honoured on every v1 POST and PATCH; PUT and DELETE are naturally idempotent."""
        key = "#/components/parameters/IdempotencyKey"
        for (method, path), op in self.ops.items():
            params = [p.get("$ref") for p in op.get("parameters", [])]
            with self.subTest(op=f"{method.upper()} {path}"):
                self.assertEqual(key in params, method in ("post", "patch"))

    def test_deprecation_header_is_the_rfc_9745_date_form(self):
        """ADR-0009 E1: `Deprecation: @<unix seconds>`, never `true`."""
        pattern = self.spec["components"]["headers"]["Deprecation"]["schema"]["pattern"]
        self.assertRegex("@1767225600", pattern)
        self.assertIsNone(re.search(pattern, "true"))

    def op(self, method, path):
        return self.ops[(method, "/api/v1" + path)]

    def test_subject_keys_are_unique_per_type(self):
        """ADR-0009 E8: release and label subjects carry their project (`KEY/name`, `KEY/label`); comments are
        about their ticket."""
        types = self.spec["components"]["schemas"]["Event"]["x-event-types"]
        self.assertEqual({t: (v["subject"], v["subject_key"]) for t, v in types.items()
                          if t in ("release.created", "label.renamed", "comment.created", "ticket.moved")},
                         {"release.created": ("release", "KEY/name"), "label.renamed": ("label", "KEY/label"),
                          "comment.created": ("ticket", "KEY-N"), "ticket.moved": ("ticket", "KEY-N")})
        key_doc = self.spec["components"]["schemas"]["EventSubject"]["properties"]["key"]["description"]
        self.assertIn("`KEY/name`", key_doc)
        self.assertIn("`KEY/label`", key_doc)

    def test_specific_409_codes(self):
        """ADR-0009 E10: the two business-rule 409s get their own codes; `conflict` stays for the rest."""
        switch = self.op("put", "/projects/{key}/workflow")["x-error-codes"]["409"]
        release = self.op("post", "/projects/{key}/releases")["x-error-codes"]["409"]
        self.assertIn("workflow_not_available", switch)
        self.assertIn("no_release_step", release)
        self.assertNotIn("conflict", release)
        self.assertIn("conflict", self.spec["components"]["schemas"]["ErrorCode"]["enum"])
        self.assertIn("conflict", switch)  # unmapped tickets on a switch

    def test_events_take_after_and_before_only(self):
        """ADR-0009 E7, E9: no `cursor` alias; `actor` matches the principal or the agent."""
        params = self.op("get", "/events")["parameters"]
        names = {p.get("name") or p["$ref"].rsplit("/", 1)[-1] for p in params}
        self.assertNotIn("cursor", names)
        self.assertLessEqual({"after", "before", "order", "actor"}, names)
        actor = next(p for p in params if p.get("name") == "actor")
        self.assertIn("principal OR agent", actor["description"])

    def test_representation_details(self):
        """ADR-0009 E11: assignee null out, null or "" in; labels/blocked_by arrays only; archived a boolean."""
        sch = self.spec["components"]["schemas"]
        self.assertEqual(sch["Ticket"]["properties"]["assignee"]["type"], ["string", "null"])
        for body in ("TicketCreate", "TicketUpdate"):
            props = sch[body]["properties"]
            with self.subTest(body=body):
                self.assertEqual(props["assignee"]["type"], ["string", "null"])
                self.assertEqual(props["labels"]["type"], "array")
                self.assertEqual(props["blocked_by"]["type"], "array")
        self.assertEqual(sch["Project"]["properties"]["workflow"], {"$ref": "#/components/schemas/WorkflowRef"})
        archived = next(p for p in self.op("get", "/projects")["parameters"] if p.get("name") == "archived")
        self.assertEqual(archived["schema"]["type"], "boolean")

    def test_backup_create_has_no_location(self):
        """ADR-0009 E12: the documented exception to create -> Location."""
        op = self.op("post", "/backups")
        self.assertNotIn("Location", op["responses"]["201"]["headers"])
        self.assertIn("E12", op["description"])

    def test_meta_ui_is_unstable(self):
        self.assertTrue(self.spec["components"]["schemas"]["MetaUi"]["x-unstable"])

    def test_creates_return_201(self):
        for (method, path), op in self.ops.items():
            if method == "delete":
                with self.subTest(op=f"DELETE {path}"):
                    self.assertIn("204", op["responses"])
            if method == "post" and "201" in op["responses"] and path not in ("/api/v1/backups",):
                with self.subTest(op=f"POST {path}"):
                    self.assertIn("Location", op["responses"]["201"]["headers"])


class ParityInventory(unittest.TestCase):
    """TKT-106: the inventory names every legacy route, MCP tool and CLI command, so a new one can't be added
    without deciding its v1 home."""

    @classmethod
    def setUpClass(cls):
        cls.doc = PARITY.read_text(encoding="utf-8")

    def test_every_legacy_route_is_mapped(self):
        src = (ROOT / "server.py").read_text(encoding="utf-8")
        table = src[src.index("\nROUTES = ["):src.index("\nROUTES = [(m")]
        routes = re.findall(r'\("([A-Z]+)", r"(/api[^"]*)"', table)
        self.assertGreater(len(routes), 20)
        for method, rx in routes:
            path = re.sub(r"\(\\d\+\)", "{id}", re.sub(r"\(\[\^/\]\+\)", "{key}", rx))
            with self.subTest(route=f"{method} {path}"):
                self.assertIn(f"`{method} {path}`", self.doc)

    def test_every_mcp_tool_is_mapped(self):
        src = (ROOT / "mcp_server.py").read_text(encoding="utf-8")
        block = src[src.index("\nTOOLS = ["):]
        tools = re.findall(r'\{"name": "([a-z_]+)",', block[:block.index("\n]\n")])
        self.assertGreater(len(tools), 10)
        for tool in tools:
            with self.subTest(tool=tool):
                self.assertIn(f"`{tool}`", self.doc)

    def test_every_cli_command_is_mapped(self):
        src = (ROOT / "bin" / "lesto").read_text(encoding="utf-8")
        commands = set(re.findall(r'add_parser\("([a-z-]+)"', src))
        loop = re.search(r"for name in \(([^)]*)\):\s*\n\s*x = sub\.add_parser\(name\)", src)
        commands |= set(re.findall(r'"([a-z-]+)"', loop.group(1)))
        self.assertGreater(len(commands), 10)
        for cmd in commands:
            with self.subTest(command=cmd):
                self.assertIn(f"`{cmd}`", self.doc)


# ---------------------------------------------------------------- the web UI calls only the public spec (TKT-106)

UI_SCRIPTS = (ROOT / "static" / "js", ROOT / "static" / "boot.js")
# apiAll's own page request: it appends limit and cursor to whatever path its caller gave, and every apiAll(...)
# call site is checked on its own (as a GET of a list that takes cursor and limit). Exempt in api.js only, as this
# exact text.
APIALL_PAGE = "api('GET', `${path}${sep}${pq({ limit: PAGE, cursor })}`)"
# What a path variable may be (Rafael's review): a name, a property access, or encodeURIComponent of one. Nothing
# that can carry its own '/', '?' or '..' text (a string literal, an operator, a call to anything else).
NAME = r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*"
PATH_VAR = re.compile(rf"\s*(?:{NAME}|encodeURIComponent\(\s*\(?\s*{NAME}\s*\)?\s*\))\s*")
NETWORK = ("XMLHttpRequest", "EventSource", "WebSocket", "sendBeacon")
REGEX_BEFORE = set("(,=:[!&|?{};+-*%<>~^")


def ui_sources():
    """{relative path: text} of the page's scripts: static/js/*.js (all of the app since TKT-133) and boot.js."""
    files = sorted(UI_SCRIPTS[0].glob("*.js")) + [UI_SCRIPTS[1]]
    return {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8") for p in files}


def scan_js(src):
    """(code, masked): `code` is the source with comments blanked; `masked` also blanks the inside of every string,
    template text and regex literal (the ${...} code of a template stays). Both keep every offset and line break,
    so a match in `masked` is code, never text, and points at the same place in `code`."""
    code, masked = list(src), list(src)

    def blank(buf, a, b):
        for k in range(a, b):
            if buf[k] != "\n":
                buf[k] = " "

    i, n, prev = 0, len(src), ""
    holes = []  # brace depth of each open ${...}
    while i < n:
        c = src[i]
        if src.startswith("//", i) or src.startswith("/*", i):
            j = src.find("\n", i) if src[i + 1] == "/" else src.index("*/", i + 2) + 2
            j = n if j == -1 else j
            blank(code, i, j); blank(masked, i, j); i = j; continue
        if c in "'\"":
            j = i + 1
            while src[j] != c:
                j += 2 if src[j] == "\\" else 1
            blank(masked, i + 1, j); i, prev = j + 1, "a"; continue
        if c == "`" or (c == "}" and holes and holes[-1] == 0):
            if c == "}":
                holes.pop()
            j = i + 1
            while True:
                if src[j] == "\\":
                    j += 2; continue
                if src[j] == "`":
                    blank(masked, i + 1, j); i = j + 1; break
                if src.startswith("${", j):
                    blank(masked, i + 1, j); holes.append(0); i = j + 2; break
                j += 1
            prev = "a"; continue
        if c == "/" and (prev in REGEX_BEFORE or prev == "" or re.search(r"\b(return|typeof)\s*$", src[:i])):
            j, in_class = i + 1, False
            while src[j] != "/" or in_class:
                if src[j] == "\\":
                    j += 1
                elif src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                j += 1
            blank(masked, i + 1, j); i, prev = j + 1, "a"; continue
        if holes and c == "{":
            holes[-1] += 1
        elif holes and c == "}":
            holes[-1] -= 1
        if not c.isspace():
            prev = c if not (c.isalnum() or c in "_$") else "a"
        i += 1
    return "".join(code), "".join(masked)


def read_string(src, i):
    """The JS string literal starting at src[i] ('...', "..." or `...` with ${...}): (text with each ${...} as
    "{x}", [the interpolated expressions], index after it). None when src[i] starts no literal."""
    quote = src[i] if i < len(src) else ""
    if not quote or quote not in "'\"`":
        return None
    out, exprs, j = [], [], i + 1
    while j < len(src):
        c = src[j]
        if c == "\\":
            out.append(src[j + 1]); j += 2; continue
        if c == quote:
            return "".join(out), exprs, j + 1
        if quote == "`" and src.startswith("${", j):
            depth, k = 1, j + 2
            while depth:
                depth += {"{": 1, "}": -1}.get(src[k], 0)
                k += 1
            exprs.append(src[j + 2:k - 1]); out.append("{x}"); j = k; continue
        out.append(c); j += 1
    raise ValueError(f"unterminated string at {i}")


def pq_keys(expr):
    """The query names of a pq({ a: 1, b }) expression (util.js pq: each key is a parameter, each value encoded);
    None unless every key is a plain name (no computed key, no spread)."""
    m = re.fullmatch(r"\s*pq\(\{(.*)\}\)\s*", expr, re.S)
    if not m:
        return None
    keys = []
    for part in (p for p in m.group(1).split(",") if p.strip()):
        k = re.match(r"\s*([A-Za-z_$][\w$]*)\s*(?::|$)", part)
        if not k:
            return None
        keys.append(k.group(1))
    return keys


def spans(masked, pattern):
    return [m.span() for m in re.finditer(pattern, masked)]


def ui_calls(sources):
    """Every request the page makes: [(where, method, path, query names, paged)] for each api('METHOD', path) and
    apiAll(path) call, path variables as {x}. Anything that can't be checked comes back with method None and the
    reason as its path: a use of api/apiAll that isn't a call (an alias), a method or path that isn't a literal,
    text after the path, a path variable that isn't a name, a query that isn't literal names or pq({...})."""
    calls = []

    def bad(where, why):
        calls.append((where, None, why, [], False))

    for name, src in sources.items():
        code, masked = scan_js(src)
        imports = spans(masked, r"\bimport\s*\{[^}]*\}\s*from\b")
        exports = spans(masked, r"\bexport\s*\{[^}]*\}")
        # a namespace or dynamic import of api.js reaches api as A.api / m.api, which the name scan can't follow
        for m in re.finditer(r"\bimport\s*(\*\s*as\s+[\w$]+\s+from\s*|\()", masked):
            source = read_string(code, m.end() + len(re.match(r"\s*", code[m.end():]).group(0)))
            if source and source[0].endswith("api.js"):
                bad(f"{name}:{code.count(chr(10), 0, m.start()) + 1}",
                    "api.js must be imported by name (import { api }), not as a namespace or dynamically")
        for m in re.finditer(r"(?<![\w$.])(api|apiAll)(?![\w$])", masked):
            where = f"{name}:{code.count(chr(10), 0, m.start()) + 1}"
            if re.search(r"\bfunction\s*$", masked[:m.start()]):
                continue  # the definition
            if any(a <= m.start() < b for a, b in imports + exports):
                if re.match(r"\s+as\b", masked[m.end():]):  # import { api as call }, export { api as call }
                    bad(where, f"{m.group(1)} is renamed with `as` (the new name's calls would go unchecked)")
                continue
            call = re.match(r"\s*\(\s*", masked[m.end():])
            if not call:
                bad(where, f"{m.group(1)} is used other than as a call (an alias hides the calls it makes)"); continue
            i = m.end() + call.end()
            method = "GET"
            if m.group(1) == "api":
                mm = re.match(r"'([A-Z]+)'\s*,\s*", code[i:])
                if not mm:
                    bad(where, "the method is not a literal"); continue
                method, i = mm.group(1), i + mm.end()
            if name == "static/js/api.js" and code.startswith(APIALL_PAGE[len("api('GET', "):], i):
                continue
            lit = read_string(code, i)
            if lit is None:
                bad(where, "the path is not a string literal"); continue
            text, exprs, end = lit
            if not re.match(r"\s*[,)]", code[end:]):
                bad(where, "text after the path literal"); continue
            path, _, query = text.partition("?")
            n_path = path.count("{x}")
            if not path.startswith("/") or any(s in (".", "..") for s in path.split("/")):
                bad(where, f"the path {path!r} is not a plain absolute path"); continue
            wrong = [e for e in exprs[:n_path] if not PATH_VAR.fullmatch(e)]
            if wrong:
                bad(where, f"path variable ${{{wrong[0].strip()}}} is not a name or encodeURIComponent(name)"); continue
            names, k, ok = [], n_path, True
            for part in filter(None, query.split("&")):
                if part == "{x}":
                    keys = pq_keys(exprs[k])
                    if keys is None:
                        bad(where, f"query ${{{exprs[k].strip()}}} is not pq({{...}}) with plain keys"); ok = False
                    names += keys or []
                else:
                    key, _, value = part.partition("=")
                    if "{x}" in key or ("{x}" in value and not all(PATH_VAR.fullmatch(e) for e in
                                                                   exprs[k:k + value.count("{x}")])):
                        bad(where, f"query part {part!r} is not name=value"); ok = False
                    names.append(key)
                k += part.count("{x}")
            if ok:
                calls.append((where, method, path, names, m.group(1) == "apiAll"))
    return calls


def network_uses(sources):
    """[(where, word)] for every fetch( and every other way to make a request, in code (not text or comments)."""
    out = []
    for name, src in sources.items():
        code, masked = scan_js(src)
        for m in re.finditer(r"(?<![\w$])(fetch|" + "|".join(NETWORK) + r")(?![\w$])", masked):
            out.append((f"{name}:{code.count(chr(10), 0, m.start()) + 1}", m.group(1), code[m.start():m.start() + 30]))
    return out


def spec_param_names(spec, op):
    out = set()
    for p in op.get("parameters", []):
        p = resolve(spec, p["$ref"]) if "$ref" in p else p
        if p["in"] == "query":
            out.add(p["name"])
    return out


def segment_matches(spec_segment, segment):
    """A spec path parameter ({key}) takes one whole interpolated segment ({x}) or literal text; a literal spec
    segment only itself. A parameter glued to text ("x-{x}") matches nothing."""
    if spec_segment.startswith("{"):
        return segment == "{x}" or (segment != "" and "{x}" not in segment)
    return spec_segment == segment


def call_problems(spec, calls, base="/api/v1"):
    """Why each call is not an operation of the public spec ([] when every one is)."""
    ops = spec_operations(spec)
    out = []
    for where, method, path, names, paged in calls:
        if method is None:
            out.append(f"{where}: {path}"); continue
        mine = (base + path).rstrip("/").split("/")
        found = None
        for (m, spec_path), op in ops.items():
            theirs = spec_path.split("/")
            if m == method.lower() and len(theirs) == len(mine) and all(map(segment_matches, theirs, mine)):
                found = (spec_path, op)
        if found is None:
            out.append(f"{where}: {method} {base}{path} is not in docs/api/openapi-v1.json"); continue
        allowed = spec_param_names(spec, found[1])
        for q in names + (["limit", "cursor"] if paged else []):
            if q not in allowed:
                out.append(f"{where}: {method} {found[0]} takes no query parameter {q!r}")
    return out


def request_problems(sources):
    """The one door (TKT-132, Oscar's note on this ticket): fetch( exactly once, in api.js, as fetch(BASE + path,
    and no other way to make a request anywhere in the page."""
    uses = network_uses(sources)
    out = [f"{w}: {word} is not allowed in the page" for w, word, _ in uses if word != "fetch"]
    fetches = [(w, text) for w, word, text in uses if word == "fetch"]
    if len(fetches) != 1 or not fetches[0][0].startswith("static/js/api.js:") \
            or not fetches[0][1].startswith("fetch(BASE + path,"):
        out.append(f"fetch must appear once, in api.js, as fetch(BASE + path, ...): found {fetches}")
    return out


class WebUiUsesThePublicApi(unittest.TestCase):
    """TKT-106: no private endpoints. Every request the web UI makes is an operation of docs/api/openapi-v1.json
    (method, path and query names), and it goes to /api/v1 through api.js's one fetch.

    A guard against mistakes, not a proof. It reads the source, so it can't see what only exists at run time.
    Known limits, accepted in review (Rafael, TKT-106):
    - a request API reached by a computed name, e.g. window['fe' + 'tch'] or globalThis[x];
    - a request made as a side effect of the DOM, e.g. new Image().src = url, a <link>, <script> or <form>;
    - a path variable whose value holds '/../' at run time (it is a plain name here; encodeURIComponent, which every
      key variable goes through, keeps the slashes out).
    Review still applies to anything this test can't read."""

    @classmethod
    def setUpClass(cls):
        cls.spec = load_spec()
        cls.sources = ui_sources()

    def test_every_ui_call_is_in_the_spec(self):
        calls = ui_calls(self.sources)
        self.assertGreater(len(calls), 25, "the scan finds the page's requests")
        self.assertEqual(call_problems(self.spec, calls), [])

    def test_requests_go_through_one_fetch_to_v1(self):
        self.assertEqual(request_problems(self.sources), [])
        self.assertIn("const BASE = '/api/v1';", self.sources["static/js/api.js"])
        for name, src in self.sources.items():
            with self.subTest(name):  # no other server path is spelled out in code (the legacy /api is gone)
                code, _ = scan_js(src)
                literals = re.findall(r"""['"`]/api\b[^'"`\n]*['"`]""", code)
                self.assertEqual([x for x in literals if x != "'/api/v1'"], [])

    def test_the_scanner_reads_code_not_text(self):
        code, masked = scan_js("const a = 'api(x)'; // api(y)\nconst r = /api\\(/g; t = `api(${api('GET', '/meta')})`;")
        self.assertEqual(len(code), len(masked))
        self.assertEqual([m.start() for m in re.finditer(r"\bapi\(", masked)], [code.index("api('GET'")])

    def test_the_check_catches_a_private_endpoint(self):
        """The scan is not vacuous (Rafael's probes, TKT-106 review): each line below must be reported."""
        src = {"static/js/x.js": "\n".join([
            "api('POST', `/projects/${k}/release`, {});",                      # 1 legacy name (v1: /releases)
            "api('GET', `/activity?${pq({ project: p })}`);",                   # 2 legacy route
            "api('GET', `/projects?archived=1&bogus=2`);",                      # 3 unknown query name
            "api('PUT', `/tickets/${encodeURIComponent(/** @type {string} */ (k))}`, {});",  # 4 no PUT there
            "api('GET', somePath);",                                            # 5 not a literal
            "apiAll(`/projects/${k}/board`);",                                  # 6 the board is no cursor list
            "api('DELETE', `/projects/${k}` + '/secret');",                     # 7 text after the path
            "api('GET', '/meta' + q);",                                         # 8 text after the path
            "api('GET', `/tickets/${k + '/../../../api/activity'}`);",          # 9 a path variable with a path in it
            "api('GET', `/tickets/${k.split('/')[0]}`);",                       # 10 a call is not a name
            "const call = api; call('GET', '/activity');",                      # 11 an alias
            "const { x } = { x: apiAll };",                                     # 12 an alias
            "api('GET', `/events?${pq({ ...q })}`);",                           # 13 pq with a spread
            "api('GET', `/projects/../activity`);",                             # 14 dot segments
            "import { api as call } from './api.js'; call('GET', '/activity');",  # 15 renamed import
            "export { api as call };",                                          # 16 renamed export
            "import * as A from './api.js'; A.api('GET', '/activity');",        # 17 namespace import
            "import('./api.js').then(m => m.api('GET', '/activity'));",         # 18 dynamic import
            "import { api, apiAll } from './api.js';",                          # fine
            "export { api, apiAll };",                                          # fine
            "api('GET', `/events?${pq({ order: 'desc', before })}`);",          # fine
            "api('GET', `/projects/${encodeURIComponent(p.key)}/board?per_column=${PAGE}`);",  # fine
        ])}
        found = call_problems(self.spec, ui_calls(src))
        lines = sorted({int(f.split(":")[1]) for f in found})
        self.assertEqual(lines, list(range(1, 19)), found)
        self.assertIn("static/js/x.js:15: api is renamed with `as` (the new name's calls would go unchecked)", found)
        self.assertIn("static/js/x.js:16: api is renamed with `as` (the new name's calls would go unchecked)", found)
        self.assertIn("static/js/x.js:17: api.js must be imported by name (import { api }), not as a namespace or "
                      "dynamically", found)
        self.assertIn("static/js/x.js:7: text after the path literal", found)
        self.assertIn("static/js/x.js:11: api is used other than as a call (an alias hides the calls it makes)", found)
        self.assertIn("static/js/x.js:9: path variable ${k + '/../../../api/activity'} is not a name or "
                      "encodeURIComponent(name)", found)
        self.assertIn("static/js/x.js:6: GET /api/v1/projects/{key}/board takes no query parameter 'cursor'", found)

    def test_the_check_catches_another_door(self):
        """A fetch in another module, a second fetch, a fetch of another base, and the other request APIs."""
        ok = self.sources["static/js/api.js"]
        cases = {
            "fetch elsewhere": {"static/js/api.js": ok, "static/js/x.js": "fetch('/api2/activity');"},
            "second fetch": {"static/js/api.js": ok + "\nconst f = fetch;"},
            "other base": {"static/js/api.js": ok.replace("fetch(BASE + path,", "fetch('/api' + path,")},
            "xhr": {"static/js/api.js": ok, "static/js/x.js": "new XMLHttpRequest();"},
            "event source": {"static/js/api.js": ok, "static/boot.js": "new EventSource('/x');"},
            "socket": {"static/js/api.js": ok, "static/js/x.js": "new WebSocket(u);"},
            "beacon": {"static/js/api.js": ok, "static/js/x.js": "navigator.sendBeacon('/x', d);"},
        }
        self.assertEqual(request_problems({"static/js/api.js": ok}), [])
        for what, sources in cases.items():
            with self.subTest(what):
                self.assertNotEqual(request_problems(sources), [])


if __name__ == "__main__":
    unittest.main()
