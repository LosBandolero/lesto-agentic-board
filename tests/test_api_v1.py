"""The public API v1 at /api/v1 (TKT-104, TKT-105; ADR-0009, docs/api/openapi-v1.json).

- RouteTable: the route table and the spec agree both ways (method, path template, scope, query parameters and
  which repeat, admin fields, success status), plus the pure parts (strict query parsing, the body validator).
- Every route's happy path and its error codes, in A.1's order; the error envelope and Request-Id.
- Pagination on every list (keyset, exactly once with sort=number while tickets are added, cursors bound to their
  filters), the ticket filters, the board's per-column cursor.
- Events per write (A.5 fan-out and order, legacy writes included), version bumps, idempotency, the feed.
- Legacy /api: Deprecation (RFC 9745 date) and Link on every route, Sunset once dated; bodies are covered by the
  existing suites and the old-vs-new comparison of TKT-104.
"""
import http.client
import json
import sys
import unittest

from harness import ROOT, Server, load_server_module, sqlite_only

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

V1 = "/api/v1"
SPEC = json.loads((ROOT / "docs" / "api" / "openapi-v1.json").read_text(encoding="utf-8"))


def call(srv, method, path, body=None, headers=None, raw=None, content_type="application/json"):
    """(status, headers {lower name: value}, parsed JSON or raw bytes). Full control of the headers sent."""
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=15)
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    h = {}
    if content_type:
        h["Content-Type"] = content_type
    if data is None and method in ("POST", "PATCH", "PUT"):
        data = b""
    h.update(headers or {})
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    payload = r.read()
    hdrs = {k.lower(): v for k, v in r.getheaders()}
    conn.close()
    if payload and hdrs.get("content-type", "").startswith("application/json"):
        payload = json.loads(payload)
    return r.status, hdrs, payload


class V1Case(unittest.TestCase):
    """One server per test class; tests create their own projects (unique keys) so they don't interfere."""
    srv = None

    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.srv.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.cleanup()

    def v1(self, method, path, body=None, expect=None, **kw):
        status, headers, out = call(self.srv, method, V1 + path, body, **kw)
        if expect is not None:
            self.assertEqual(status, expect, f"{method} {path}: {out}")
        return status, headers, out

    def ok(self, method, path, body=None, **kw):
        status, _, out = self.v1(method, path, body, **kw)
        self.assertLess(status, 300, f"{method} {path}: {out}")
        return out

    def err(self, method, path, body=None, status=400, code=None, field=None, detail=None, **kw):
        st, headers, out = self.v1(method, path, body, **kw)
        self.assertEqual(st, status, f"{method} {path}: {out}")
        e = out["error"]
        self.assertEqual(e["request_id"], headers["request-id"])
        if code:
            self.assertEqual(e["code"], code, out)
        if field:
            self.assertEqual(e.get("field"), field, out)
        if detail:
            self.assertIn(detail, [d["code"] for d in e.get("details", [])], out)
        return e, headers

    def project(self, key, **extra):
        return self.ok("POST", "/projects", {"key": key, "name": f"Project {key}", **extra})

    def ticket(self, key, **fields):
        fields.setdefault("title", "A ticket")
        return self.ok("POST", f"/projects/{key}/tickets", fields)

    # Emission tests read the events table itself (with seqs); GET /events is tested in tests/test_events_feed.py.
    def head(self):
        return self.srv.sql("SELECT COALESCE(MAX(seq), 0) FROM events")[0][0]

    def since(self, seq, **match):
        """The events after seq, oldest first, as envelopes (seq instead of the public id); match filters them."""
        rows = self.srv.sql("SELECT seq, type, project, subject_type, subject_key, actor_principal, actor_agent, "
                            "request_id, data FROM events WHERE seq > ? ORDER BY seq", (seq,))
        out = []
        for seq_, etype, project, stype, skey, principal, agent, rid, data in rows:
            e = {"seq": seq_, "type": etype, "project": project, "subject": {"type": stype, "key": skey},
                 "actor": {"principal": principal, "agent": agent}, "request_id": rid,
                 "data": json.loads(data) if isinstance(data, str) else data}
            if all(e.get(k) == v for k, v in match.items()):
                out.append(e)
        return out


# ---------------------------------------------------------------- the route table and the spec, without a server

class RouteTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from lesto.api import v1
        cls.v1 = v1

    def spec_ops(self):
        return {(m.upper(), path): op for path, item in SPEC["paths"].items() for m, op in item.items()
                if m in ("get", "put", "post", "delete", "patch")}

    def query_params(self, op):
        out = {}
        for p in op.get("parameters", []):
            if "$ref" in p:
                p = SPEC["components"]["parameters"][p["$ref"].rsplit("/", 1)[1]]
            if p["in"] == "query":
                out[p["name"]] = p["schema"].get("type") == "array"
        return out

    def test_routes_match_the_spec_both_ways(self):
        ops = self.spec_ops()
        table = {(r.method, r.template): r for r in self.v1.ROUTES}
        self.assertEqual(len(table), len(self.v1.ROUTES), "a route is in the table twice")
        # every spec operation is routed, or pending on its own ticket (unrouted until then), never both
        self.assertEqual(set(table) & set(self.v1.PENDING), set())
        self.assertEqual(set(self.v1.PENDING), set(self.v1.PENDING_TICKETS))
        self.assertEqual(set(table) | set(self.v1.PENDING), set(ops))
        table.update(self.v1.PENDING)
        for key, r in table.items():
            op = ops[key]
            with self.subTest(route=key):
                self.assertEqual(r.scope, op["x-scope"])
                self.assertEqual(set(r.admin_fields), set(op.get("x-admin-fields", ())))
                self.assertEqual({p.name: p.repeatable for p in r.query}, self.query_params(op))
                self.assertIn(str(r.status), op["responses"])

    def test_query_parameter_constraints_follow_the_spec(self):
        ops = self.spec_ops()
        for r in self.v1.ROUTES + list(self.v1.PENDING.values()):
            op = ops[(r.method, r.template)]
            for p in op.get("parameters", []):
                if "$ref" in p:
                    p = SPEC["components"]["parameters"][p["$ref"].rsplit("/", 1)[1]]
                if p["in"] != "query":
                    continue
                mine, schema = r.params[p["name"]], p["schema"]
                with self.subTest(route=(r.method, r.template), param=p["name"]):
                    if "enum" in schema:
                        self.assertEqual(set(mine.values), set(schema["enum"]))
                    if "maximum" in schema:
                        self.assertEqual((mine.minimum, mine.maximum), (schema["minimum"], schema["maximum"]))
                    if "default" in schema and schema.get("type") != "boolean" and p["name"] != "order":
                        self.assertEqual(mine.default, schema["default"])
                    if "maxLength" in schema:
                        self.assertEqual(mine.max_length, schema["maxLength"])

    def test_api_version_is_the_spec_version(self):
        self.assertEqual(self.v1.API_VERSION, SPEC["info"]["version"])

    def test_writes_have_a_body_schema_and_reads_none(self):
        for r in self.v1.ROUTES + list(self.v1.PENDING.values()):
            with self.subTest(route=(r.method, r.template)):
                has = self.v1.BODY_SCHEMAS[id(r)] is not None
                self.assertEqual(has, r.method in ("POST", "PATCH", "PUT"))

    def test_strict_query_parsing(self):
        from lesto.api.errors import ApiError
        from lesto.api.routing import parse_query
        route = next(r for r in self.v1.ROUTES if r.template.endswith("/tickets") and r.method == "GET")
        q = parse_query(route, "label=a&label=b,c&assignee=&limit=7&updated_since=2026-11-10T20:00:00%2B01:00")
        self.assertEqual(q["label"], ["a", "b,c"])  # repeatable, never split on commas
        self.assertEqual(q["assignee"], "")         # an empty value is kept: unassigned
        self.assertEqual(q["limit"], 7)
        self.assertEqual(q["updated_since"].isoformat(), "2026-11-10T19:00:00+00:00")
        self.assertEqual((q["sort"], q["cursor"]), ("number", None))
        cases = [("nope=1", "unknown_parameter", None), ("limit=0", "validation_failed", "out_of_range"),
                 ("limit=201", "validation_failed", "out_of_range"), ("limit=x", "validation_failed", "invalid_type"),
                 ("q=a&q=b", "validation_failed", "duplicate_parameter"),
                 ("updated_since=yesterday", "validation_failed", "invalid_format"),
                 ("sort=priority", "validation_failed", "invalid_value")]
        for raw, code, detail in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ApiError) as cm:
                    parse_query(route, raw)
                self.assertEqual(cm.exception.code, code)
                if detail:
                    self.assertEqual(cm.exception.details[0]["code"], detail)

    def test_body_validator_details(self):
        from lesto.api.schema import problems
        schema = SPEC["components"]["schemas"]["TicketCreate"]
        found = problems(SPEC, schema, {"labels": "a,b", "blocked_by": ["TKT-012"], "type": "saga",
                                         "title": "x" * 301, "assignee": None})
        self.assertEqual({(f, c) for f, c, _ in found},
                         {("title", "too_long"), ("type", "invalid_value"), ("labels", "invalid_type"),
                          ("blocked_by[0]", "invalid_format")})
        self.assertEqual(problems(SPEC, schema, {}), [("title", "required", "title is required")])
        self.assertEqual(problems(SPEC, schema, {"title": "ok", "unknown": 1}), [])  # unknown fields are ignored

    def test_field_limits_match_the_spec(self):
        """One source for limits (A.6): FIELD_LIMITS and the spec's maxLength agree where both name a field."""
        import tempfile
        from harness import assert_safe
        mod = load_server_module(assert_safe(tempfile.mkdtemp(prefix="lesto-v1-limits-")))
        schemas = SPEC["components"]["schemas"]
        for name in ("TicketCreate", "TicketUpdate", "CommentCreate", "ProjectCreate", "ProjectUpdate"):
            for field, sub in schemas[name]["properties"].items():
                if field in mod.FIELD_LIMITS and "maxLength" in sub:
                    with self.subTest(schema=name, field=field):
                        self.assertEqual(sub["maxLength"], mod.FIELD_LIMITS[field])


# ---------------------------------------------------------------- discovery, envelope, A.1 order

class Discovery(V1Case):
    def test_versions_openapi_meta_health(self):
        st, h, out = call(self.srv, "GET", "/api")
        self.assertEqual((st, out), (200, {"versions": ["v1"]}))
        self.assertEqual(h["api-version"], "1.0")
        st, h, out = call(self.srv, "GET", V1 + "/openapi.json")
        self.assertEqual(out, SPEC)
        meta = self.ok("GET", "/meta")
        self.assertEqual(meta["api_version"], "1.0")
        self.assertEqual(meta["scopes"], ["read", "write", "admin"])
        self.assertEqual(set(meta["ui"]), {"photos", "stuck_days", "statuses", "status_labels", "mcp"})
        self.assertNotIn("version", meta)
        health = self.ok("GET", "/health")
        self.assertTrue(health["ok"])
        self.assertEqual(set(health), {"ok", "version", "build", "exposed", "backups", "database", "warnings", "warning_codes"})  # local: admin

    def test_head_is_the_get_without_the_body(self):
        """TKT-319: on /api and /api/v1 a HEAD has the status, the headers and the Content-Length of the GET of the
        same path, errors included, and no body. (Limits and credentials: tests/test_ratelimit.py.)"""
        self.ok("POST", "/projects", {"key": "HEADS", "name": "for HEAD"})
        self.ok("POST", "/projects/HEADS/tickets", {"title": "one"})
        for path in ("/api", V1 + "/openapi.json", V1 + "/meta", V1 + "/health", V1 + "/projects",
                     V1 + "/projects/HEADS", V1 + "/tickets/HEADS-1", V1 + "/tickets?project=HEADS&limit=1",
                     V1 + "/events?limit=1", V1 + "/tickets/HEADS-99", V1 + "/nope", V1 + "/projects?x=1",
                     V1 + "/projects/HEADS/workflow"):
            with self.subTest(path=path):
                conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=15)
                try:
                    answers = []
                    for method in ("GET", "HEAD"):   # both on one connection: a stray body would break the second
                        conn.request(method, path)
                        r = conn.getresponse()
                        answers.append((r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()))
                    conn.request("GET", path)
                    after = conn.getresponse()
                    self.assertEqual((after.status, len(after.read())), (answers[0][0], len(answers[0][2])),
                                     "the connection is in step after the HEAD")
                finally:
                    conn.close()
                (get_status, get_headers, get_body), (status, headers, body) = answers
                self.assertEqual((status, body), (get_status, b""))
                self.assertEqual(int(headers["content-length"]), len(get_body))
                volatile = {"date", "request-id"}
                self.assertEqual({k: v for k, v in headers.items() if k not in volatile},
                                 {k: v for k, v in get_headers.items() if k not in volatile})
                self.assertNotEqual(headers["request-id"], get_headers["request-id"])

    def test_head_on_a_path_without_a_get_is_405_and_changes_nothing(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=15)
        self.addCleanup(conn.close)
        before = self.ok("GET", "/projects")
        for path in (V1 + "/session", V1 + "/tokens/1", V1 + "/me/tokens/1"):   # POST/DELETE, DELETE, DELETE
            with self.subTest(path=path):
                conn.request("HEAD", path)
                r = conn.getresponse()
                self.assertEqual((r.status, r.read()), (405, b""))
                self.assertTrue(r.getheader("Allow"))
        self.assertEqual(self.ok("GET", "/projects"), before)

    def test_every_response_carries_api_version_and_request_id(self):
        ids = set()
        for method, path in (("GET", "/meta"), ("GET", "/nope"), ("DELETE", "/meta"), ("GET", "/projects?x=1")):
            st, h, out = self.v1(method, path)
            self.assertEqual(h["api-version"], "1.0")
            self.assertRegex(h["request-id"], r"^[0-9a-f]{8}$")
            ids.add(h["request-id"])
            if st >= 400:
                self.assertEqual(out["error"]["request_id"], h["request-id"])
        self.assertEqual(len(ids), 4)

    def test_404_405_and_unknown_paths(self):
        self.err("GET", "/nope", status=404, code="not_found")
        self.err("GET", "/projects/AB/nope", status=404, code="not_found")
        _, h = self.err("PUT", "/projects", {}, status=405, code="method_not_allowed")
        self.assertEqual(h["allow"], "GET, POST")
        _, h = self.err("POST", "/tickets/AB-1", {}, status=405)
        self.assertEqual(h["allow"], "DELETE, GET, PATCH")
        self.err("GET", "", status=404)  # /api/v1 itself

    def test_check_order_of_appendix_a1(self):
        # 1 host before everything, even a 404
        self.err("GET", "/nope", status=403, code="host_not_allowed", headers={"Host": "evil.example"})
        self.err("POST", "/projects", {}, status=403, code="origin_not_allowed",
                 headers={"Origin": "http://evil.example"})
        # 2 route before 3 method before 4 framing before 5 media type
        self.err("PUT", "/nope", {}, status=404)
        self.err("DELETE", "/projects", status=405, content_type="text/plain")
        self.err("POST", "/projects", status=415, code="unsupported_media_type", content_type="text/plain", raw=b"{}")
        # 6 a presented token is checked (TKT-84 plugs in the check; token-free mode never ignores it)
        e, h = self.err("GET", "/projects", status=401, code="unauthenticated", headers={"Authorization": "Bearer x"})
        self.assertEqual(h["www-authenticate"], "Bearer")
        self.err("GET", "/meta", status=401, headers={"Authorization": "Basic eDp4"})
        # 8 query before 10 body parse before 11 validation before 13 existence before 15 business rules
        self.err("POST", "/projects?x=1", raw=b"{nope", code="unknown_parameter")
        self.err("POST", "/projects", raw=b"{nope", code="invalid_json")
        self.err("DELETE", "/projects/NOPE", status=404, content_type=None)  # no media type check on DELETE (step 5)
        self.err("POST", "/projects", raw=b"[1]", code="bad_request")
        self.err("POST", "/projects/NOPE/tickets", {}, code="validation_failed", field="title", detail="required")
        self.err("POST", "/projects/NOPE/tickets", {"title": "x"}, status=404, code="not_found")
        self.err("PATCH", "/tickets/NOPE-1", {"labels": "a,b"}, code="validation_failed", detail="invalid_type")
        # 9 Idempotency-Key format
        self.err("POST", "/projects", {"key": "IK", "name": "x"}, code="validation_failed", field="Idempotency-Key",
                 headers={"Idempotency-Key": "two words"})

    def test_body_framing(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
        conn.putrequest("POST", V1 + "/projects")
        conn.putheader("Content-Type", "application/json")
        conn.endheaders()
        r = conn.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["error"]["code"]), (411, "length_required"))
        conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=10)
        conn.putrequest("POST", V1 + "/projects")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(2 * 1024 * 1024))
        conn.endheaders()
        r = conn.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["error"]["code"]), (413, "payload_too_large"))
        conn.close()
        # an empty body is {} and then validated
        self.err("POST", "/projects", raw=b"", field="key", detail="required")

    def test_strict_parameters(self):
        self.project("SP")
        self.err("GET", "/projects?archived=1", code="validation_failed", field="archived", detail="invalid_value")
        self.assertEqual(self.ok("GET", "/projects?archived=true")["next_cursor"], None)
        self.err("GET", "/projects?limit=500", detail="out_of_range")
        self.err("GET", "/projects/SP/tickets?status=a&status=b", detail="duplicate_parameter")
        self.err("GET", "/projects/SP/tickets?status=nope", field="status", detail="invalid_value")
        self.err("GET", "/projects/SP/tickets?type=saga", field="type", detail="invalid_value")
        self.err("GET", "/projects/SP/tickets?parent=SP-01", field="parent", detail="invalid_format")
        self.err("GET", "/projects/SP/tickets?cursor=bm9wZQ", code="invalid_cursor")
        self.err("GET", "/projects/SP/tickets?sort=priority", detail="invalid_value")  # M2
        self.err("GET", "/projects/SP/tickets?blocked=true", code="unknown_parameter")  # M2
        self.err("GET", "/projects/SP/board?per_column=0", detail="out_of_range")
        self.err("POST", "/projects/SP/tickets", {"title": "x", "labels": "a,b"}, field="labels", detail="invalid_type")
        self.err("POST", "/projects/SP/tickets", {"title": "x", "blocked_by": "SP-1"}, detail="invalid_type")
        self.err("DELETE", "/tickets/SP-1?force=1", code="unknown_parameter")

    def test_malformed_path_keys_are_404(self):
        self.project("MK")
        self.ticket("MK")
        for path in ("/tickets/MK-01", "/tickets/x", "/tickets/MK-0", "/projects/1A", "/projects/A",
                     "/workflows/abc", "/workflows/0", "/tickets/MK-1/comments/../x"):
            with self.subTest(path=path):
                self.assertEqual(self.v1("GET", path)[0], 404)
        self.assertEqual(self.ok("GET", "/tickets/mk-1")["key"], "MK-1")  # any case


# ---------------------------------------------------------------- resources

class Projects(V1Case):
    def test_create_get_list_update_delete(self):
        st, h, p = self.v1("POST", "/projects", {"key": "pa", "name": " Alpha ", "description": "d", "actor": "leo"},
                           expect=201)
        self.assertEqual(h["location"], "/api/v1/projects/PA")
        self.assertEqual((p["key"], p["name"], p["version"], p["total"]), ("PA", "Alpha", 1, 0))
        self.assertEqual(p["workflow"], {"id": 1, "name": "Default"})
        for leak in ("id", "next_number", "workflow_id"):
            self.assertNotIn(leak, p)
        self.assertEqual(self.ok("GET", "/projects/pa"), p)
        self.ticket("PA")
        self.assertEqual(self.ok("GET", "/projects/PA")["counts"]["backlog"], 1)

        head = self.head()
        before = self.ok("GET", "/projects/PA")   # creating the ticket above bumped updated_at; p may be a second behind
        same = self.ok("PATCH", "/projects/PA", {"name": "Alpha"})  # no-op: nothing written
        self.assertEqual((same["version"], same["updated_at"]), (1, before["updated_at"]))
        self.assertEqual(self.since(head), [])
        q = self.ok("PATCH", "/projects/PA", {"name": "Alpha 2", "archived": True, "description": "x", "actor": "a"})
        self.assertEqual((q["name"], q["archived"], q["version"]), ("Alpha 2", True, 2))
        (ev,) = self.since(head)
        self.assertEqual(ev["type"], "project.updated")
        self.assertEqual(ev["data"]["changes"], {"name": {"old": "Alpha", "new": "Alpha 2"},
                                                 "archived": {"old": False, "new": True},
                                                 "description": {"changed": True}})
        self.assertNotIn("PA", [x["key"] for x in self.ok("GET", "/projects")["items"]])
        self.assertIn("PA", [x["key"] for x in self.ok("GET", "/projects?archived=true")["items"]])

        st, h, body = self.v1("DELETE", "/projects/PA?actor=leo", expect=204)
        self.assertEqual(body, b"")
        self.err("GET", "/projects/PA", status=404, code="not_found")
        self.err("DELETE", "/projects/PA", status=404)
        last = self.since(0, project="PA")[-1]
        self.assertEqual((last["type"], last["data"]["ticket_count"], last["actor"]["agent"]),
                         ("project.deleted", 1, "leo"))
        e, _ = self.err("POST", "/projects", {"key": "PA", "name": "again"}, status=409, code="already_exists",
                        detail="retired")
        self.project("PB")
        e, _ = self.err("POST", "/projects", {"key": "PB", "name": "dup"}, status=409, code="already_exists")
        self.assertNotIn("details", e)  # taken, not retired

    def test_validation(self):
        for body, field, detail in (({"name": "x"}, "key", "required"), ({"key": "1A", "name": "x"}, "key",
                                    "invalid_format"), ({"key": "VA", "name": "  "}, "name", "required"),
                                    ({"key": "VA", "name": "x", "workflow": "nope"}, "workflow", "not_found"),
                                    ({"key": "VA", "name": 5}, "name", "invalid_type")):
            with self.subTest(body=body):
                self.err("POST", "/projects", body, field=field, detail=detail)
        self.project("VA")
        self.err("PATCH", "/projects/VA", {"archived": "yes"}, field="archived", detail="invalid_type")
        self.err("PATCH", "/projects/NOPE", {"name": "x"}, status=404)

    def test_list_order_and_pages(self):
        for key, name in (("LB", "Same"), ("LA", "Same"), ("LC", "Alpha")):
            self.project(key, name=name)
        keys = []
        cursor = None
        while True:
            page = self.ok("GET", "/projects?limit=1" + (f"&cursor={cursor}" if cursor else ""))
            keys += [p["key"] for p in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        ours = [k for k in keys if k in ("LA", "LB", "LC")]
        self.assertEqual(ours, ["LC", "LA", "LB"])  # by name, then key
        self.assertEqual(len(keys), len(set(keys)))
        first = self.ok("GET", "/projects?limit=1")
        self.err("GET", f"/projects?limit=1&archived=true&cursor={first['next_cursor']}", code="invalid_cursor")

    def test_board_columns_and_cursor(self):
        self.project("BD")
        for i in range(5):
            self.ticket("BD", title=f"t{i}")
        self.ticket("BD", title="done", status="done")
        board = self.ok("GET", "/projects/BD/board?per_column=2")
        cols = {c["status"]: c for c in board["columns"]}
        self.assertEqual([c["status"] for c in board["columns"]][:2], ["backlog", "in_progress"])
        self.assertEqual((cols["backlog"]["count"], len(cols["backlog"]["tickets"])), (5, 2))
        self.assertEqual((cols["done"]["count"], cols["done"]["next_cursor"]), (1, None))
        self.assertNotIn("releases", board)
        rest = self.ok("GET", f"/projects/BD/tickets?status=backlog&sort=position&cursor={cols['backlog']['next_cursor']}")
        self.assertEqual([t["title"] for t in rest["items"]], ["t2", "t3", "t4"])
        self.assertEqual(set(board["columns"][0]["tickets"][0]), set(SPEC["components"]["schemas"]["Ticket"]["required"]))


class Tickets(V1Case):
    def test_create_get_patch_delete(self):
        self.project("TA")
        parent = self.ticket("TA", title="parent")
        st, h, t = self.v1("POST", "/projects/TA/tickets",
                           {"title": " child ", "description": "d", "status": "In Progress", "type": "bug",
                            "priority": "high", "assignee": "mila", "labels": ["UI", " api ", ""], "parent": "ta-1",
                            "blocked_by": ["TA-1"], "actor": "leo"}, expect=201)
        self.assertEqual(h["location"], "/api/v1/tickets/TA-2")
        self.assertEqual((t["title"], t["status"], t["status_kind"], t["parent"], t["blocked_by"], t["blocked"]),
                         ("child", "in_progress", "active", "TA-1", ["TA-1"], True))
        self.assertEqual(t["labels"], ["UI", "api"])
        self.assertEqual(t["created_by"], {"principal": "local", "agent": "leo", "display": "leo", "service": False})
        for leak in ("id", "project_id", "parent_id", "release_name", "comments", "history"):
            self.assertNotIn(leak, t)
        self.assertEqual(set(t), set(SPEC["components"]["schemas"]["Ticket"]["required"]))
        self.assertEqual(self.ok("GET", "/tickets/TA-1")["children"], ["TA-2"])
        self.assertEqual(self.ok("GET", "/tickets/TA-1")["blocks"], ["TA-2"])
        self.assertIsNone(parent["assignee"])

        u = self.ok("PATCH", "/tickets/TA-2", {"assignee": None, "labels": [], "parent": None, "release": "r1",
                                                "blocked_by": [], "comment": "note", "actor": "leo"})
        self.assertEqual((u["assignee"], u["labels"], u["parent"], u["release"], u["blocked_by"], u["comment_count"]),
                         (None, [], None, "r1", [], 1))
        self.assertEqual(u["version"], 2)
        self.err("PATCH", "/tickets/TA-2", {"title": ""}, field="title")
        self.err("PATCH", "/tickets/TA-2", {"status": "nope"}, field="status", detail="invalid_value")
        self.err("PATCH", "/tickets/TA-2", {"parent": "TA-99"}, field="parent", detail="not_found")
        self.err("PATCH", "/tickets/TA-2", {"blocked_by": ["TA-99"]}, field="blocked_by", detail="not_found")
        self.err("PATCH", "/tickets/TA-2", {"blocked_by": ["TA-2"]}, status=409, code="cycle")
        self.ok("PATCH", "/tickets/TA-1", {"blocked_by": ["TA-2"]})
        self.err("PATCH", "/tickets/TA-2", {"blocked_by": ["TA-1"]}, status=409, code="cycle")
        self.err("PATCH", "/tickets/TA-2", {"labels": [str(i) for i in range(51)]}, detail="too_many")
        self.v1("DELETE", "/tickets/TA-2?actor=leo", expect=204)
        self.err("DELETE", "/tickets/TA-2", status=404, code="not_found")
        self.err("GET", "/tickets/TA-2", status=404)

    def test_patch_noop_and_position_only_write_nothing(self):
        self.project("TN")
        t = self.ticket("TN", title="x")
        self.ticket("TN", title="y")
        head = self.head()
        same = self.ok("PATCH", "/tickets/TN-1", {"title": "x", "status": "backlog", "labels": []})
        self.assertEqual((same["version"], same["updated_at"]), (1, t["updated_at"]))
        drag = self.ok("PATCH", "/tickets/TN-1", {"position": 9.5})
        self.assertEqual((drag["position"], drag["version"], drag["updated_at"]), (9.5, 1, t["updated_at"]))
        self.assertEqual(self.since(head), [])
        moved = self.ok("PATCH", "/tickets/TN-1", {"status": "done", "position": 0.5})
        self.assertEqual((moved["status"], moved["position"], moved["version"]), ("done", 0.5, 2))
        self.assertEqual([e["type"] for e in self.since(head)], ["ticket.moved"])

    def test_comments_and_history_pages(self):
        self.project("TC")
        self.ticket("TC")
        for i in range(5):
            st, h, c = self.v1("POST", "/tickets/TC-1/comments", {"body": f" c{i} ", "actor": "ann"}, expect=201)
            self.assertRegex(h["location"], r"^/api/v1/comments/\d+$")
        self.assertEqual((c["body"], c["ticket"], c["author"]), ("c4", "TC-1", {"principal": "local", "agent": "ann", "display": "ann", "service": False}))
        self.err("POST", "/tickets/TC-1/comments", {"body": "  "}, field="body")
        self.err("POST", "/tickets/TC-1/comments", {"author": "legacy name"}, field="body", detail="required")
        bodies, cursor = [], None
        while True:
            page = self.ok("GET", "/tickets/TC-1/comments?limit=2" + (f"&cursor={cursor}" if cursor else ""))
            bodies += [x["body"] for x in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(bodies, [f"c{i}" for i in range(5)])
        self.ok("PATCH", "/tickets/TC-1", {"status": "in_review", "parent": None, "assignee": "x", "actor": "b"})
        hist = self.ok("GET", "/tickets/TC-1/history")["items"]
        self.assertEqual([h["field"] for h in hist], ["created", "assignee", "status"])
        self.assertEqual(hist[-1]["actor"], {"principal": "local", "agent": "b", "display": "b", "service": False})
        page = self.ok("GET", "/tickets/TC-1/history?limit=1")
        self.err("GET", f"/tickets/TC-2/history?limit=1&cursor={page['next_cursor']}", status=404)
        self.ticket("TC")
        self.err("GET", f"/tickets/TC-2/history?cursor={page['next_cursor']}", code="invalid_cursor")


class Pagination(V1Case):
    def test_every_ticket_exactly_once_while_tickets_are_added(self):
        self.project("PG")
        for i in range(7):
            self.ticket("PG", title=f"t{i}")
        seen, cursor = [], None
        while True:
            page = self.ok("GET", "/projects/PG/tickets?limit=3" + (f"&cursor={cursor}" if cursor else ""))
            seen += [t["number"] for t in page["items"]]
            self.ticket("PG", title="added mid-scan")  # numbers only grow: new ones land after the cursor
            cursor = page["next_cursor"]
            if not cursor:
                break
            self.assertTrue(page["items"])  # never an empty page before the end
        self.assertEqual(seen[:7], list(range(1, 8)))
        self.assertEqual(len(seen), len(set(seen)))

    def test_descending_sorts_and_limit_changes(self):
        self.project("PD")
        for i in range(5):
            self.ticket("PD")
        page = self.ok("GET", "/projects/PD/tickets?sort=-number&limit=2")
        self.assertEqual([t["number"] for t in page["items"]], [5, 4])
        rest = self.ok("GET", f"/projects/PD/tickets?sort=-number&limit=10&cursor={page['next_cursor']}")
        self.assertEqual(([t["number"] for t in rest["items"]], rest["next_cursor"]), ([3, 2, 1], None))
        self.err("GET", f"/projects/PD/tickets?sort=number&cursor={page['next_cursor']}", code="invalid_cursor")
        self.err("GET", f"/projects/PD/tickets?sort=-number&type=bug&cursor={page['next_cursor']}",
                 code="invalid_cursor")
        same = self.ok("GET", "/projects/PD/tickets?limit=5")
        self.assertIsNone(same["next_cursor"])  # exactly limit left: no empty last page

    def test_short_lists_page_alike(self):
        self.project("PL")
        for i in range(3):
            self.ticket("PL", labels=[f"l{i}", "common"])
            self.ok("PATCH", f"/tickets/PL-{i + 1}", {"status": "done"})
            self.ok("POST", "/projects/PL/releases", {"name": f"r{i}"})
        for path, field, expected in (("/projects/PL/labels", "label", ["common", "l0", "l1", "l2"]),
                                      ("/projects/PL/releases", "name", ["r2", "r1", "r0"])):
            got, cursor = [], None
            while True:
                page = self.ok("GET", f"{path}?limit=1" + (f"&cursor={cursor}" if cursor else ""))
                got += [x[field] for x in page["items"]]
                cursor = page["next_cursor"]
                if not cursor:
                    break
            with self.subTest(path=path):
                self.assertEqual(got, expected)
        ids, cursor = [], None
        while True:
            page = self.ok("GET", "/workflows?limit=1" + (f"&cursor={cursor}" if cursor else ""))
            ids += [w["id"] for w in page["items"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(ids, sorted(ids))


class Filters(V1Case):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        srv = cls.srv
        call(srv, "POST", V1 + "/projects", {"key": "FL", "name": "Filters"})
        for t in ({"title": "alpha 50%", "labels": ["UI", "api"], "assignee": "leo", "type": "bug"},
                  {"title": "beta", "labels": ["ui"], "priority": "high", "status": "in_progress"},
                  {"title": "gamma_x", "description": "has 50% off", "parent": "FL-1", "assignee": "mila"},
                  {"title": "delta", "status": "Done", "type": "story"}):
            call(srv, "POST", V1 + "/projects/FL/tickets", t)
        call(srv, "PATCH", V1 + "/tickets/FL-4", {"release": "v1"})

    def keys(self, query):
        return [t["key"] for t in self.ok("GET", "/projects/FL/tickets?" + query)["items"]]

    def test_filters(self):
        cases = {"status=backlog,in%20progress": ["FL-1", "FL-2", "FL-3"], "status=done": ["FL-4"],
                 "type=bug,story": ["FL-1", "FL-4"], "priority=high": ["FL-2"],
                 "assignee=leo,mila": ["FL-1", "FL-3"], "assignee=": ["FL-2", "FL-4"], "assignee=leo,": ["FL-1", "FL-2",
                                                                                                        "FL-4"],
                 "label=ui": ["FL-1", "FL-2"], "label=UI&label=API": ["FL-1"], "parent=FL-1": ["FL-3"],
                 "parent=none": ["FL-1", "FL-2", "FL-4"], "release=v1": ["FL-4"], "q=50%25": ["FL-1", "FL-3"],
                 "q=_": ["FL-3"], "q=ALPHA": ["FL-1"], "created_since=2000-01-01T00:00:00%2B05:00": ["FL-1", "FL-2",
                                                                                                    "FL-3", "FL-4"],
                 "updated_since=2999-01-01T00:00:00Z": [], "status=backlog&label=ui": ["FL-1"]}
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(self.keys(query), expected)

    def test_sorts(self):
        self.assertEqual(self.keys("sort=-number"), ["FL-4", "FL-3", "FL-2", "FL-1"])
        self.assertEqual(self.keys("sort=position&status=backlog"), ["FL-1", "FL-3"])
        self.assertEqual(sorted(self.keys("sort=-updated_at")), ["FL-1", "FL-2", "FL-3", "FL-4"])


class Releases(V1Case):
    def test_release_new_existing_and_errors(self):
        self.project("RA")
        for i in range(3):
            self.ticket("RA")
        self.err("POST", "/projects/RA/releases", {}, status=409, code="nothing_to_release")
        self.ok("PATCH", "/tickets/RA-1", {"status": "done"})
        self.ok("PATCH", "/tickets/RA-2", {"status": "done"})
        self.err("POST", "/projects/RA/releases", {"tickets": ["RA-3"]}, field="tickets", detail="invalid_value")
        self.err("POST", "/projects/RA/releases", {"tickets": ["RA-03"]}, field="tickets[0]", detail="invalid_format")
        self.err("POST", "/projects/RA/releases", {"tickets": []}, status=409, code="nothing_to_release")
        self.err("POST", "/projects/RA/releases", {"keys": ["RA-1"], "tickets": "RA-1"}, detail="invalid_type")
        head = self.head()
        st, h, r = self.v1("POST", "/projects/RA/releases", {"name": "v 1", "tickets": ["ra-1"], "comment": "shipped",
                                                             "actor": "rel"}, expect=201)
        self.assertEqual(h["location"], "/api/v1/projects/RA/releases/v%201")
        self.assertEqual((r["name"], r["tickets"], r["ticket_count"], r["created_by"]["agent"]),
                         ("v 1", ["RA-1"], 1, "rel"))
        evs = self.since(head)
        self.assertEqual([e["type"] for e in evs], ["release.created", "ticket.moved", "comment.created"])
        self.assertEqual(evs[0]["subject"], {"type": "release", "key": "RA/v 1"})
        self.assertEqual((evs[1]["data"]["release"], evs[1]["data"]["from"], evs[1]["data"]["to"]),
                         ("v 1", "done", "released"))
        self.assertEqual(len({e["request_id"] for e in evs}), 1)
        st, h, again = self.v1("POST", "/projects/RA/releases", {"name": "v 1"}, expect=200)  # E5: added to it
        self.assertNotIn("location", h)
        self.assertEqual((again["tickets"], again["ticket_count"], again["created_at"]),
                         (["RA-2"], 2, r["created_at"]))
        self.assertEqual(self.ok("GET", "/tickets/RA-1")["version"], 3)  # done, then released
        listed = self.ok("GET", "/projects/RA/releases")["items"]
        self.assertEqual([(x["name"], x["ticket_count"]) for x in listed], [("v 1", 2)])

    def test_no_release_step(self):
        st, _, wf = self.v1("POST", "/workflows", {"name": "No release", "statuses": [
            {"label": "Todo"}, {"label": "Done", "kind": "finished"}]}, expect=201)
        self.project("RB", workflow=wf["id"])
        self.err("POST", "/projects/RB/releases", {}, status=409, code="no_release_step")


class DeleteRelease(V1Case):
    """TKT-181: DELETE /api/v1/projects/{key}/releases/{name} removes a release no ticket uses."""

    def names(self, key):
        return [r["name"] for r in self.ok("GET", f"/projects/{key}/releases")["items"]]

    def register(self, ticket, name):
        """A release row made by PATCH release (it registers the name), then the ticket moved off it: unused."""
        self.ok("PATCH", f"/tickets/{ticket}", {"release": name})
        self.ok("PATCH", f"/tickets/{ticket}", {"release": None})

    def test_delete_an_unused_release(self):
        self.project("DRA")
        self.ticket("DRA", status="done")
        self.ok("POST", "/projects/DRA/releases", {"name": "2026-11-12"})
        self.ticket("DRA", status="done")
        self.ok("POST", "/projects/DRA/releases", {"name": "v0.2.0"})
        self.ok("PATCH", "/tickets/DRA-1", {"release": "v0.2.0"})   # the 2026-11-13 move: 2026-11-12 is left empty
        head = self.head()
        st, h, out = self.v1("DELETE", "/projects/DRA/releases/2026-11-12?actor=backend-developer", expect=204)
        self.assertEqual(out, b"")
        self.assertEqual(self.names("DRA"), ["v0.2.0"])
        evs = self.since(head)
        self.assertEqual([(e["type"], e["project"], e["subject"], e["data"], e["actor"]["agent"]) for e in evs],
                         [("release.deleted", "DRA", {"type": "release", "key": "DRA/2026-11-12"},
                           {"name": "2026-11-12"}, "backend-developer")])
        self.assertEqual(evs[0]["request_id"], h["request-id"])
        # a repeat is 404 (treat it as done), and changes nothing
        self.err("DELETE", "/projects/DRA/releases/2026-11-12", status=404, code="not_found")
        self.assertEqual(self.since(head), evs)

    def test_unknown_project_or_name_is_404(self):
        self.project("DRB")
        self.ticket("DRB")
        self.register("DRB-1", "v1")
        self.err("DELETE", "/projects/NOPE/releases/v1", status=404, code="not_found")
        self.err("DELETE", "/projects/DRB/releases/v2", status=404, code="not_found")
        self.err("DELETE", "/projects/DRB/releases/V1", status=404, code="not_found")     # exact, case-sensitive
        self.err("DELETE", "/projects/DRB/releases/%20v1", status=404, code="not_found")  # no trimming
        self.err("DELETE", "/projects/DRB/releases/%FF", status=404, code="not_found")    # not UTF-8
        self.assertEqual(self.names("DRB"), ["v1"])
        self.v1("DELETE", "/projects/drb/releases/v1", expect=204)                       # the key in any case

    def test_in_use_in_any_status_is_409(self):
        self.project("DRC")
        for _ in range(3):
            self.ticket("DRC")
        self.ok("PATCH", "/tickets/DRC-1", {"status": "done"})
        self.ok("POST", "/projects/DRC/releases", {"name": "shipped"})                   # DRC-1 released
        self.ok("PATCH", "/tickets/DRC-2", {"release": "planned"})                       # DRC-2 in backlog
        self.ok("PATCH", "/tickets/DRC-3", {"release": "planned"})
        counts = {r["name"]: r["ticket_count"] for r in self.ok("GET", "/projects/DRC/releases")["items"]}
        self.assertEqual(counts, {"shipped": 1, "planned": 0})   # the count-0 trap: 0 released, 2 carry it
        head = self.head()
        e, _ = self.err("DELETE", "/projects/DRC/releases/planned", status=409, code="in_use")
        self.assertIn("2 ticket(s) (DRC-2, DRC-3)", e["message"])
        self.assertNotIn("details", e)
        e, _ = self.err("DELETE", "/projects/DRC/releases/shipped", status=409, code="in_use")
        self.assertIn("1 ticket(s) (DRC-1)", e["message"])
        self.assertEqual(sorted(self.names("DRC")), ["planned", "shipped"])
        self.assertEqual(self.since(head), [])
        self.assertEqual(self.ok("GET", "/tickets/DRC-2")["release"], "planned")         # tickets untouched
        self.ok("PATCH", "/tickets/DRC-2", {"release": None})
        self.ok("PATCH", "/tickets/DRC-3", {"release": "shipped"})
        self.v1("DELETE", "/projects/DRC/releases/planned", expect=204)

    def test_names_round_trip_percent_encoded(self):
        self.project("DRD")
        self.ticket("DRD", status="done")
        names = ["team/a v1", "v 2", "Größe 1.0 ✓", "50%", "a+b", "x?y#z"]
        for name in names:
            self.register("DRD-1", name)
        # the Location createRelease hands out is the path DELETE takes
        st, h, _ = self.v1("POST", "/projects/DRD/releases", {"name": "rel/one"}, expect=201)
        self.assertEqual(h["location"], "/api/v1/projects/DRD/releases/rel%2Fone")
        self.ok("PATCH", "/tickets/DRD-1", {"release": None})
        from urllib.parse import quote
        head = self.head()
        for name in names:
            with self.subTest(name=name):
                self.v1("DELETE", f"/projects/DRD/releases/{quote(name, safe='')}", expect=204)
        self.v1("DELETE", h["location"][len(V1):], expect=204)
        self.assertEqual(self.names("DRD"), [])
        self.assertEqual([e["data"]["name"] for e in self.since(head)], names + ["rel/one"])
        self.assertEqual(self.since(head)[0]["subject"]["key"], "DRD/team/a v1")
        # an unencoded '/' is another path: no route
        self.err("DELETE", "/projects/DRD/releases/team/a", status=404, code="not_found")

    def test_reusing_the_name_registers_a_new_release(self):
        self.project("DRE")
        self.ticket("DRE")
        self.ok("PATCH", "/tickets/DRE-1", {"release": "again", "actor": "first"})
        self.ok("PATCH", "/tickets/DRE-1", {"release": None})
        self.v1("DELETE", "/projects/DRE/releases/again?actor=cleaner", expect=204)
        self.assertEqual(self.srv.sql("SELECT COUNT(*) FROM releases r JOIN projects p ON p.id = r.project_id "
                                      "WHERE p.key = ?", ("DRE",)), [(0,)])
        self.ok("PATCH", "/tickets/DRE-1", {"release": "again", "actor": "second"})
        # a new row: its author is the second user (insert-ignore would have kept "first" had the row survived)
        listed = self.ok("GET", "/projects/DRE/releases")["items"]
        self.assertEqual([(r["name"], r["created_by"]["agent"]) for r in listed], [("again", "second")])

    def test_needs_write_scope_and_takes_only_actor(self):
        self.project("DRF")
        self.ticket("DRF")
        self.register("DRF-1", "v1")
        secret = self.ok("POST", "/tokens", {"name": "drf-read", "scope": "read"})["secret"]
        e, _ = self.err("DELETE", "/projects/DRF/releases/v1", status=403, code="insufficient_scope",
                        headers={"Authorization": f"Bearer {secret}"})
        self.assertEqual(e["scope"], "write")
        self.err("DELETE", "/projects/DRF/releases/v1?force=1", status=400, code="unknown_parameter")
        e, h = self.err("GET", "/projects/DRF/releases/v1", status=405, code="method_not_allowed")  # show is M2
        self.assertEqual(h["allow"], "DELETE")
        self.assertEqual(self.names("DRF"), ["v1"])
        write = self.ok("POST", "/tokens", {"name": "drf-write", "scope": "write"})["secret"]
        self.v1("DELETE", "/projects/DRF/releases/v1?actor=bot", expect=204,
                headers={"Authorization": f"Bearer {write}"})
        ev = self.since(0, type="release.deleted", project="DRF")
        self.assertEqual([e["actor"] for e in ev], [{"principal": "drf-write", "agent": "bot"}])


class Labels(V1Case):
    def test_list_and_rename(self):
        self.project("LL")
        self.ticket("LL", labels=["ui", "api"])
        self.ticket("LL", labels=["UI"])
        self.assertEqual(self.ok("GET", "/projects/LL/labels")["items"], [{"label": "ui", "count": 2},
                                                                          {"label": "api", "count": 1}])
        head = self.head()
        res = self.ok("POST", "/projects/LL/labels/rename", {"from": "ui", "to": "front", "actor": "x"})
        self.assertEqual(res, {"from": "ui", "to": "front", "tickets": ["LL-1", "LL-2"]})
        (ev,) = self.since(head)
        self.assertEqual((ev["type"], ev["subject"], ev["data"]), ("label.renamed", {"type": "label", "key": "LL/ui"},
                                                                   res))
        self.assertEqual(self.ok("GET", "/tickets/LL-1")["version"], 2)
        self.assertEqual(self.ok("POST", "/projects/LL/labels/rename", {"from": "api", "to": ""})["to"], None)
        self.err("POST", "/projects/LL/labels/rename", {"from": "nope", "to": "x"}, status=404, code="not_found")
        self.err("POST", "/projects/LL/labels/rename", {"from": "x"}, field="to", detail="required")


class Workflows(V1Case):
    def test_crud_switch_and_errors(self):
        self.project("WA")
        self.ticket("WA", status="in_review")
        body = {"name": "Kanban", "statuses": [{"label": "Todo"}, {"label": "Doing", "kind": "active"},
                                               {"label": "Done", "kind": "finished"}]}
        st, h, wf = self.v1("POST", "/workflows", dict(body, actor="admin"), expect=201)
        self.assertEqual(h["location"], f"/api/v1/workflows/{wf['id']}")
        self.assertEqual((wf["version"], wf["builtin"], [s["id"] for s in wf["statuses"]]),
                         (1, False, ["todo", "doing", "done"]))
        self.assertEqual(self.ok("GET", f"/workflows/{wf['id']}"), wf)
        self.err("POST", "/workflows", body, status=409, code="already_exists")
        self.err("POST", "/workflows", {"name": "Bad", "statuses": [{"label": "A"}]}, field="statuses")
        self.err("POST", "/workflows", {"name": "Bad", "statuses": [{"label": "A"}, {"label": "B", "kind": "done"}]},
                 detail="invalid_value")
        self.err("POST", "/workflows", dict(body, name="Vis", visibility="selected", projects=["NOPE"]),
                 field="projects[0]", detail="not_found")
        self.err("PATCH", "/workflows/1", {"name": "x"}, status=409, code="read_only")
        self.err("DELETE", "/workflows/1", status=409, code="read_only")
        self.err("PATCH", "/workflows/999", {"name": "x"}, status=404)

        self.err("PUT", "/projects/WA/workflow", {"workflow": "Kanban"}, status=409, code="conflict")
        self.err("PUT", "/projects/WA/workflow", {"workflow": "Nope"}, field="workflow", detail="not_found")
        self.err("PUT", "/projects/WA/workflow", {"workflow": "Kanban", "mapping": {"in_review": "nope"}},
                 field="mapping")
        head = self.head()
        p = self.ok("PUT", "/projects/WA/workflow", {"workflow": wf["id"], "mapping": {"in_review": "doing"},
                                                     "actor": "admin"})
        self.assertEqual((p["workflow"]["name"], p["version"], p["counts"]), ("Kanban", 2, {"todo": 0, "doing": 1,
                                                                                           "done": 0}))
        evs = self.since(head)
        self.assertEqual([e["type"] for e in evs], ["project.workflow_changed", "ticket.moved"])
        self.assertEqual(evs[0]["data"]["previous_workflow"], {"id": 1, "name": "Default"})
        self.assertEqual((evs[1]["data"]["reason"], evs[1]["data"]["to"]), ("workflow_remap", "doing"))
        self.assertEqual(self.ok("GET", "/tickets/WA-1")["version"], 2)
        self.err("DELETE", f"/workflows/{wf['id']}", status=409, code="in_use")

        head = self.head()
        u = self.ok("PATCH", f"/workflows/{wf['id']}", {
            "name": "Kanban 2", "statuses": [{"id": "todo", "label": "Todo"}, {"label": "Fin", "kind": "finished"}],
            "mapping": {"doing": "fin", "done": "fin"}})
        self.assertEqual((u["name"], u["version"]), ("Kanban 2", 2))
        evs = self.since(head)
        self.assertEqual([e["type"] for e in evs], ["workflow.updated", "ticket.moved"])
        self.assertEqual(evs[0]["data"]["changes"]["name"], {"old": "Kanban", "new": "Kanban 2"})
        self.assertEqual(evs[0]["data"]["changes"]["statuses"], {"changed": True})
        self.err("PATCH", f"/workflows/{wf['id']}", {"visibility": "selected", "projects": []}, status=409,
                 code="conflict")
        self.ok("PUT", "/projects/WA/workflow", {"workflow": 1, "mapping": {"fin": "done"}})
        self.v1("DELETE", f"/workflows/{wf['id']}?actor=admin", expect=204)
        self.assertEqual(self.since(0, subject={"type": "workflow", "key": str(wf["id"])})[-1]["type"],
                         "workflow.deleted")

    def test_visibility(self):
        self.project("WV")
        self.project("WW")
        st, _, wf = self.v1("POST", "/workflows", {"name": "Hidden", "visibility": "selected", "projects": ["WV"],
                                                   "statuses": [{"label": "A"}, {"label": "B", "kind": "finished"}]},
                            expect=201)
        names = [w["name"] for w in self.ok("GET", "/workflows?project=ww")["items"]]
        self.assertNotIn("Hidden", names)
        self.assertIn("Hidden", [w["name"] for w in self.ok("GET", "/workflows?project=WV")["items"]])
        self.err("GET", "/workflows?project=NOPE", status=404)
        self.err("GET", "/workflows?project=1", detail="invalid_format")
        self.err("PUT", "/projects/WW/workflow", {"workflow": wf["id"]}, status=409, code="workflow_not_available")


class Events(V1Case):
    def test_fan_out_of_a_patch_and_shared_request_id(self):
        self.project("EA")
        self.ticket("EA")
        self.ticket("EA", title="blocker")
        head = self.head()
        st, h, _ = self.v1("PATCH", "/tickets/EA-1", {"title": "renamed", "description": "secret text",
                                                      "status": "in_review", "blocked_by": ["EA-2"],
                                                      "comment": "why", "actor": "leo"}, expect=200)
        evs = self.since(head)
        self.assertEqual([e["type"] for e in evs], ["ticket.updated", "ticket.moved", "comment.created"])
        self.assertEqual({e["request_id"] for e in evs}, {h["request-id"]})
        seqs = [e["seq"] for e in evs]
        self.assertEqual(seqs, list(range(seqs[0], seqs[0] + 3)))  # consecutive within one request
        changes = evs[0]["data"]["changes"]
        self.assertEqual(changes, {"title": {"old": "A ticket", "new": "renamed"}, "description": {"changed": True},
                                   "blocked_by": {"old": [], "new": ["EA-2"]}})
        self.assertNotIn("secret text", json.dumps(evs))
        self.assertEqual((evs[1]["data"]["from"], evs[1]["data"]["to"]), ("backlog", "in_review"))
        self.assertEqual(evs[2]["subject"], {"type": "ticket", "key": "EA-1"})
        self.assertEqual(evs[2]["data"]["comment"]["body"], "why")
        self.assertEqual(evs[0]["actor"], {"principal": "local", "agent": "leo"})
        self.assertEqual(self.ok("GET", "/tickets/EA-1")["version"], 2)
        self.assertEqual(self.ok("GET", "/tickets/EA-2")["version"], 1)  # the blocker is not bumped
        head = self.head()
        self.v1("DELETE", "/tickets/EA-1", expect=204)
        (ev,) = self.since(head)
        self.assertEqual((ev["type"], ev["data"]["ticket"]["title"]), ("ticket.deleted", "renamed"))

    def test_legacy_writes_reach_the_feed(self):
        head = self.head()
        call(self.srv, "POST", "/api/projects", {"key": "EL", "name": "Legacy"})
        call(self.srv, "POST", "/api/projects/EL/tickets", {"title": "t", "actor": "cli"})
        call(self.srv, "PATCH", "/api/tickets/EL-1", {"status": "done", "actor": "web"})
        call(self.srv, "POST", "/api/tickets/EL-1/comments", {"body": "hi", "author": "mcp"})
        call(self.srv, "POST", "/api/projects/EL/release", {"name": "r", "actor": "web"})
        evs = self.since(head)
        self.assertEqual([(e["type"], e["actor"]["agent"]) for e in evs],
                         [("project.created", None), ("ticket.created", "cli"), ("ticket.moved", "web"),
                          ("comment.created", "mcp"), ("release.created", "web"), ("ticket.moved", "web")])
        self.assertEqual(self.ok("GET", "/tickets/EL-1")["version"], 3)

    def test_nothing_is_pending(self):
        """TKT-84 (tokens) and TKT-107 (the feed) both shipped: every spec operation is routed."""
        from lesto.api import v1
        self.assertEqual(v1.PENDING_TICKETS, {})
        self.assertEqual(v1.PENDING, {})

    def test_attribution_and_subjects(self):
        self.project("EF")
        self.ticket("EF", actor="bot")
        self.ok("PATCH", "/tickets/EF-1", {"status": "done"})
        evs = self.since(0, project="EF")
        self.assertEqual([(e["type"], e["subject"]["type"], e["subject"]["key"]) for e in evs],
                         [("project.created", "project", "EF"), ("ticket.created", "ticket", "EF-1"),
                          ("ticket.moved", "ticket", "EF-1")])
        self.assertEqual([e["actor"] for e in evs][1:], [{"principal": "local", "agent": "bot"},
                                                         {"principal": "local", "agent": None}])
        self.assertEqual(evs[1]["data"], {"ticket": {"key": "EF-1", "title": "A ticket", "status": "backlog",
                                                     "type": "task", "priority": "medium", "assignee": None,
                                                    "created_by": "bot"}})


class Idempotency(V1Case):
    def test_replay_conflict_and_ignored_methods(self):
        self.project("IA")
        key = {"Idempotency-Key": "4f1c-retry-1"}
        st, h1, a = self.v1("POST", "/projects/IA/tickets", {"title": "once"}, expect=201, headers=key)
        head = self.head()
        st, h2, b = self.v1("POST", "/projects/IA/tickets", {"title": "once"}, expect=201, headers=key)
        self.assertEqual(b, a)
        self.assertEqual((h2["idempotent-replayed"], h2["location"]), ("true", h1["location"]))
        self.assertNotEqual(h2["request-id"], h1["request-id"])
        self.assertEqual(self.since(head), [])  # a replay emits nothing
        self.assertEqual(len(self.ok("GET", "/projects/IA/tickets")["items"]), 1)
        self.err("POST", "/projects/IA/tickets", {"title": "other"}, status=409, code="idempotency_key_reused",
                 headers=key)
        self.err("POST", "/projects/IB/tickets", {"title": "once"}, status=409, code="idempotency_key_reused",
                 headers=key)  # another path
        patch = {"Idempotency-Key": "patch-1"}
        self.ok("PATCH", "/tickets/IA-1", {"comment": "only once"}, headers=patch)
        self.ok("PATCH", "/tickets/IA-1", {"comment": "only once"}, headers=patch)
        self.assertEqual(self.ok("GET", "/tickets/IA-1")["comment_count"], 1)
        # an error is not stored: the retry runs again
        self.err("POST", "/projects/IA/releases", {}, status=409, headers={"Idempotency-Key": "rel"})
        self.ok("PATCH", "/tickets/IA-1", {"status": "done"})
        self.v1("POST", "/projects/IA/releases", {}, expect=201, headers={"Idempotency-Key": "rel"})
        # ignored on DELETE (naturally idempotent): a bad key doesn't even matter
        self.v1("DELETE", "/tickets/IA-1", expect=204, headers={"Idempotency-Key": "bad key"})


class Admin(V1Case):
    def test_backups_and_export(self):
        st, h, b = self.v1("POST", "/backups", {"actor": "ops"}, expect=201)
        self.assertNotIn("location", h)  # E12
        self.assertEqual(set(b), {"file", "bytes", "created_at"})
        files = [x["file"] for x in self.ok("GET", "/backups")["items"]]
        self.assertIn(b["file"], files)
        self.project("XA")
        self.ticket("XA", labels=["x"])
        self.ok("POST", "/tickets/XA-1/comments", {"body": "c"})
        self.project("XB")
        self.v1("DELETE", "/projects/XB", expect=204)
        out = self.ok("GET", "/export")
        self.assertEqual(out["api_version"], "1.0")
        self.assertIn("XB", out["retired_project_keys"])
        (p,) = [x for x in out["projects"] if x["key"] == "XA"]
        self.assertEqual(set(p), set(SPEC["components"]["schemas"]["ExportProject"]["required"]))
        t = p["tickets"][0]
        self.assertEqual(set(t), set(SPEC["components"]["schemas"]["ExportTicket"]["required"]))
        self.assertEqual(([c["body"] for c in t["comments"]], t["history"][0]["field"]), (["c"], "created"))
        self.assertNotIn("events", out)


# ---------------------------------------------------------------- legacy /api: frozen and deprecated

class LegacyHeaders(V1Case):
    def test_every_legacy_route_is_deprecated_with_a_successor(self):
        src = (ROOT / "server.py").read_text(encoding="utf-8")
        table = src[src.index("\nROUTES = ["):src.index("\nROUTES = [(m")]
        import re
        routes = re.findall(r'\("([A-Z]+)", r"(/api[^"]*)"', table)
        self.assertEqual(len(routes), 26)
        call(self.srv, "POST", "/api/projects", {"key": "LG", "name": "Legacy"})
        call(self.srv, "POST", "/api/projects/LG/tickets", {"title": "t"})
        successors = {"/api/activity": "/api/v1/events", "/api/projects/LG/release": "/api/v1/projects/LG/releases"}
        for method, rx in routes:
            path = rx.replace(r"([^/]+)/", "LG/").replace(r"([^/]+)", "LG-1" if "tickets" in rx else "LG")
            path = path.replace(r"(\d+)", "999")
            if method == "DELETE" and "projects" in path:
                path = "/api/projects/NOPE"
            with self.subTest(route=f"{method} {rx}"):
                st, h, _ = call(self.srv, method, path, {} if method != "GET" else None)
                self.assertEqual(h["deprecation"], "@1794441600")
                successor = successors.get(path, path.replace("/api/", "/api/v1/", 1))
                self.assertEqual(h["link"], f'<{successor}>; rel="successor-version"')
                self.assertNotIn("api-version", h)
                self.assertNotIn("sunset", h)  # not dated yet (LEGACY_SUNSET)

    def test_legacy_errors_and_unknown_paths_are_deprecated_too(self):
        for method, path, ctype in (("GET", "/api/nope", "application/json"), ("POST", "/api/projects", "text/plain"),
                                    ("PUT", "/api/projects", "application/json")):
            with self.subTest(path=path):
                st, h, _ = call(self.srv, method, path, {}, content_type=ctype)
                self.assertGreaterEqual(st, 400)
                self.assertEqual(h["deprecation"], "@1794441600")
        st, h, body = call(self.srv, "GET", "/")
        self.assertNotIn("deprecation", h)  # the page and static files are not the API

    def test_sunset_once_dated(self):
        import tempfile
        from harness import assert_safe
        mod = load_server_module(assert_safe(tempfile.mkdtemp(prefix="lesto-v1-sunset-")))
        self.assertNotIn("Sunset", mod.legacy_headers("/api/projects"))
        mod.LEGACY_SUNSET = "Mon, 01 Mar 2027 00:00:00 GMT"
        self.assertEqual(mod.legacy_headers("/api/projects/TP/release"),
                         {"Deprecation": "@1794441600", "Sunset": "Mon, 01 Mar 2027 00:00:00 GMT",
                          "Link": '</api/v1/projects/TP/releases>; rel="successor-version"'})
        self.assertNotIn("Link", mod.legacy_headers("/api/nope"))


@sqlite_only("restores a corrupt SQLite file from a snapshot at startup")
class EpochOnRestore(unittest.TestCase):
    def test_a_startup_restore_rotates_the_epoch(self):
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        srv.start()
        call(srv, "POST", V1 + "/projects", {"key": "ER", "name": "x"})
        epoch = srv.sql("SELECT value FROM meta WHERE key = 'epoch'")[0][0]
        call(srv, "POST", V1 + "/backups", {})
        srv.stop()
        for suffix in ("-wal", "-shm"):
            (srv.dir / f"lesto.db{suffix}").unlink(missing_ok=True)
        srv.db.write_bytes(b"not a database" * 100)
        srv.start()
        self.assertIn("event epoch", srv.log())
        self.assertNotEqual(srv.sql("SELECT value FROM meta WHERE key = 'epoch'")[0][0], epoch)
        self.assertEqual(call(srv, "GET", V1 + "/projects/ER")[0], 200)  # the snapshot had it


if __name__ == "__main__":
    unittest.main()
