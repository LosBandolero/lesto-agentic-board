"""The v1 contract (ADR-0009 §13, A.6; TKT-108): bin/test fails on any breaking change to /api/v1.

Always (no server):
- BaselineGate: docs/api/openapi-v1.json has no breaking change against the frozen baseline
  docs/api/openapi-v1.baseline.json, and the baseline records every contract change (bin/api-baseline).
  The rules are in tests/openapi_diff.py, their fixtures in test_api_diff.py.
- SuiteTables: this file's request bodies are valid against the spec, and every operation has an entry, so a
  new operation can't slip past the live suite. FIELD_LIMITS (TKT-54) and the spec's maxLength agree.

Against a throwaway server, once it serves /api/v1 (TKT-104/TKT-105). Until then they skip, with the reason,
detected by GET /api/v1/openapi.json -> 404 on one probe server. Any other answer than 404 or the document fails.
- OperationWalk: every operation in the spec, called with its documented success status(es), plus documented
  errors; each response is checked by tests/openapi_validator.py's ResponseChecker in strict mode (status,
  headers, body schema, error envelope, code in x-error-codes, request id). Every event in the feed is checked
  against x-event-types.
- OperationProbes: every operation: unknown query parameter -> 400, wrong method -> 405 + Allow, wrong
  Content-Type -> 415, unknown resource -> 404.
- GoldenBehaviour: what a schema can't show: default sort and page size (50, max 200), board per_column, the
  A.1 order of checks (which status wins), 410 cursor_expired on a foreign epoch or a seq above the head, and
  the legacy /api Deprecation + Link headers.
- Scopes (needs tokens, TKT-84; skips until POST /api/v1/tokens works): the scope matrix, every operation x no
  token / read / write / admin, in token-free mode and with LESTO_REQUIRE_TOKEN=1, and A.1's auth steps.

Operations the server doesn't serve yet are listed in tests/contract/pending-operations.txt, each with its
ticket. The live classes skip exactly those (a skipped subtest naming the ticket) and stay strict for the rest.
The list only shrinks: PendingGuard fails once a listed operation is served, and SuiteTables fails on an entry
that wasn't in the original list.

A failure names what differs and points at the deprecation policy's paragraph for contributors.
"""
import ast
import contextlib
import http.client
import json
import os
import re
import time
import unittest
from collections import namedtuple

import openapi_diff as od
from fake_telegram import FakeTelegram
from harness import ROOT, Server
from openapi_validator import ResponseChecker, Validator

SPEC = od.load(od.SPEC_PATH)
POLICY_HINT = (f"If the spec is what should change, keep the change additive and run bin/api-baseline; see {od.POLICY}.")
V1_PENDING = ("pending: the server does not serve /api/v1 yet (GET /api/v1/openapi.json -> 404); "
              "these contract tests run by themselves once TKT-104/TKT-105 land")
PENDING_PATH = ROOT / "tests" / "contract" / "pending-operations.txt"
# The pending list as first committed (TKT-108). It may only lose entries; nothing new may be parked there.
INITIAL_PENDING = {"listEvents": "TKT-107", "listTokens": "TKT-84", "createToken": "TKT-84", "revokeToken": "TKT-84",
                   "feature:idempotency-key": "TKT-115"}
IDEMPOTENCY = "feature:idempotency-key"


def load_pending(path=PENDING_PATH):
    """{operationId or feature:name: ticket} from the pending list."""
    out = {}
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^\s*(\S+)\s+#\s*(TKT-[0-9]+)\b", line)
        if not m:
            raise ValueError(f"{path.name}:{n}: expected '<operationId>  # TKT-NNN', got {line!r}")
        out[m[1]] = m[2]
    return out


PENDING = load_pending()


def pending_reason(name):
    return f"pending: {name} lands with {PENDING[name]} (tests/contract/pending-operations.txt)"

WRITES = ("post", "patch", "put")
SCOPE_RANK = od.SCOPE_RANK


def operations(spec=SPEC):
    """{operationId: (method, path template, operation)}."""
    return {op["operationId"]: (method, path, op) for path, item in spec["paths"].items()
            for method, op in item.items() if method in od.METHODS}


OPS = operations()

# Request bodies the walk sends first for each operation (it fills in ids it only learns at run time, such as
# a status or a workflow id). SuiteTables checks each one against the operation's request schema.
ACCOUNT_PASSWORD = "contract tests password"
BODIES = {
    "createProject": {"key": "CT", "name": "Contract", "description": "Contract tests", "actor": "kenji"},
    "updateProject": {"name": "Contract tests", "actor": "kenji"},
    "setProjectWorkflow": {"workflow": 1, "actor": "kenji"},
    "createTicket": {"title": "First", "type": "bug", "priority": "high", "assignee": "kenji",
                     "labels": ["ui", "api"], "actor": "kenji"},
    "updateTicket": {"comment": "Moving on", "assignee": None, "actor": "kenji"},
    "createComment": {"body": "A comment", "actor": "kenji"},
    "renameLabel": {"from": "ui", "to": "frontend", "actor": "kenji"},
    "createRelease": {"name": "v1.0", "comment": "Shipped", "actor": "kenji"},
    "createWorkflow": {"name": "Contract flow", "actor": "kenji", "statuses": [
        {"label": "Todo", "kind": "waiting"}, {"label": "Doing", "kind": "active"},
        {"label": "Done", "kind": "ready"}, {"label": "Shipped", "kind": "released"}]},
    "updateWorkflow": {"description": "Changed by the contract tests", "actor": "kenji"},
    "createToken": {"name": "contract-read", "scope": "read", "actor": "kenji"},
    "createBackup": {"actor": "kenji"},
    # people (TKT-231): the chat id is made up; the walk never sends (no bot token on a test server)
    "createPerson": {"name": "Contract Owner", "telegram_chat_id": "100001", "aliases": ["kenji-cli"],
                     "projects": ["CT"]},
    "updatePerson": {"enabled": False, "aliases": []},
    "setProjectOwners": {"names": ["Contract Owner"]},
    # accounts (TKT-243): the walk's last steps, because the first user ends token-free mode
    "createUser": {"username": "contract-admin", "password": ACCOUNT_PASSWORD, "role": "admin",
                   "display_name": "Contract Admin", "actor": "kenji"},
    "createSession": {"username": "contract-admin", "password": ACCOUNT_PASSWORD},
    "changeMyPassword": {"current_password": ACCOUNT_PASSWORD, "new_password": ACCOUNT_PASSWORD + " (changed)"},
    "updateUser": {"display_name": "Changed by the contract tests", "actor": "kenji"},
    "createMyToken": {"name": "contract-own", "scope": "admin", "expires_at": None, "actor": "kenji"},
}

# Valid bodies for the probes, which aim at resources that don't exist (NOPE, NOPE-1, id 999999), so the
# request passes every check before step 13 of A.1 and nothing is changed.
PROBE_BODIES = {
    "createProject": {"key": "PROBE", "name": "Probe"},
    "updateProject": {},
    "setProjectWorkflow": {"workflow": 1},
    "createTicket": {"title": "Probe"},
    "updateTicket": {},
    "createComment": {"body": "Probe"},
    "renameLabel": {"from": "a", "to": "b"},
    "createRelease": {},
    "createWorkflow": {"name": "Probe flow", "statuses": [{"label": "Todo"}]},
    "updateWorkflow": {},
    "createToken": {"name": "probe", "scope": "read"},
    "createBackup": {},
    "createPerson": {"name": "Probe Person", "telegram_chat_id": "100002"},
    "updatePerson": {},
    "setProjectOwners": {"names": []},
    "sendPersonTest": {},
    # accounts (TKT-243). None of these can change anything: no user exists on a probe server, so a login is
    # 409 and there is no password to change; `local` is a reserved username (400), so no user is ever created
    # (the first user would end token-free mode under the probes and the scope matrix).
    "createSession": {"username": "nobody-here", "password": "probe password 123"},
    "changeMyPassword": {"current_password": "probe password 123", "new_password": "probe password 456"},
    "createUser": {"username": "local", "password": "probe password 123", "role": "viewer"},
    "updateUser": {},
    # own tokens (TKT-295): a probe server has no user, so this is 409 and creates nothing
    "createMyToken": {"name": "probe", "scope": "read"},
}
NEEDS_A_USER = {"revokeMyToken"}  # /me/tokens/{id} (TKT-295): 409 for a caller who is not a user, whatever the id
MISSING = {"projects": "NOPE", "tickets": "NOPE-1", "workflows": "999999", "tokens": "999999",
           "releases": "nope%2F0", "people": "Nobody%20Here", "users": "nobody-here"}


def concrete(template, values=None):
    """The template with each {key}/{id}/{name} filled in by the resource it belongs to (default: one that
    doesn't exist)."""
    values = {**MISSING, **(values or {})}
    return re.sub(r"/(projects|tickets|workflows|tokens|releases|people|users)/\{(key|id|name|username)\}",
                  lambda m: f"/{m[1]}/{values[m[1]]}", template)


Resp = namedtuple("Resp", "status headers raw body")


class Client:
    """http.client, so a test controls exactly which headers go out (Content-Length, Content-Type, chunked)."""

    def __init__(self, port):
        self.port = port

    def call(self, method, path, body=None, *, raw=None, content_type="application/json", token=None,
             headers=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        if data is None and method.lower() in WRITES:
            data = b""
        hdrs = {}
        if data is not None and content_type:
            hdrs["Content-Type"] = content_type
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        hdrs.update(headers or {})
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)) as conn:
            conn.request(method.upper(), path, body=data, headers=hdrs)
            return self._read(conn)

    def send_exact(self, method, path, headers, body=b""):
        """Exactly these headers (no automatic Content-Length), then `body`, which may be shorter than declared."""
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)) as conn:
            conn.putrequest(method.upper(), path, skip_accept_encoding=True)
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.endheaders(body or None)
            return self._read(conn)

    @staticmethod
    def _read(conn):
        with conn.getresponse() as r:
            raw = r.read()
            parsed = None
            if (r.headers.get("Content-Type") or "").startswith("application/json"):
                with contextlib.suppress(ValueError):
                    parsed = json.loads(raw)
            return Resp(r.status, r.headers, raw, parsed)


_PROBE = {}


def v1_skip_reason():
    """None once the server serves /api/v1, else why the live tests skip. One probe server per run."""
    if "reason" not in _PROBE:
        srv = Server()
        try:
            srv.start()
            r = Client(srv.port).call("GET", "/api/v1/openapi.json")
        finally:
            srv.cleanup()
        if r.status == 404:
            _PROBE["reason"] = V1_PENDING
        elif r.status == 200 and isinstance(r.body, dict) and "openapi" in r.body:
            _PROBE["reason"] = None
        else:
            raise AssertionError(f"GET /api/v1/openapi.json -> {r.status} {r.raw[:200]!r}: neither 404 (v1 not "
                                 "served yet) nor the OpenAPI document")
    return _PROBE["reason"]


class V1Case(unittest.TestCase):
    """A throwaway server per class, once v1 is served."""
    extra_env = None

    @classmethod
    def setUpClass(cls):
        reason = v1_skip_reason()
        if reason:
            raise unittest.SkipTest(reason)
        cls.srv = Server(extra_env=cls.server_env())
        cls.addClassCleanup(cls.srv.cleanup)
        cls.prepare(cls.srv)
        cls.srv.start()
        cls.api = Client(cls.srv.port)
        cls.checker = ResponseChecker(SPEC)

    @classmethod
    def server_env(cls):
        return cls.extra_env

    @classmethod
    def prepare(cls, srv):
        """Called with the server's temp dir made and the server not started yet."""

    # --- helpers
    def skip_pending(self, name):
        """True, with a skipped subtest naming the ticket, when `name` is on the pending list."""
        if name in PENDING:
            with self.subTest(pending=name):
                self.skipTest(pending_reason(name))
            return True
        return False

    def require(self, name):
        """Skip this whole test while `name` is pending."""
        if name in PENDING:
            self.skipTest(pending_reason(name))

    def problems(self, method, template, r):
        return self.checker.errors(method, template, r.status, r.headers, r.raw)

    def assertMatchesSpec(self, method, template, r, label=None):
        # TKT-244: no answer of the API may be stored by a browser or a proxy, whatever its status
        self.assertEqual(r.headers.get("Cache-Control"), "no-store", f"{label or method.upper() + ' ' + template}")
        out = self.problems(method, template, r)
        if out:
            self.fail(f"{label or method.upper() + ' ' + template} -> {r.status} does not match "
                      f"docs/api/openapi-v1.json:\n  " + "\n  ".join(out[:20]) + f"\n{POLICY_HINT}")

    def assertError(self, r, status, code, label=""):
        self.assertEqual(r.status, status, f"{label}: expected {status} {code}, got {r.status}: {r.raw[:300]!r}")
        err = (r.body or {}).get("error") if isinstance(r.body, dict) else None
        self.assertIsInstance(err, dict, f"{label}: not the v1 error envelope: {r.raw[:300]!r}")
        self.assertEqual(err.get("code"), code, f"{label}: {r.raw[:300]!r}")
        self.assertEqual(err.get("request_id"), r.headers.get("Request-Id"), label)
        return err

    def call_op(self, op_id, path=None, body=None, **kw):
        method, template, _ = OPS[op_id]
        return self.api.call(method, path or template, body, **kw)


class BaselineGate(unittest.TestCase):
    """The spec against its frozen baseline (ADR-0009 A.6). No server."""

    @classmethod
    def setUpClass(cls):
        cls.baseline = od.load(od.BASELINE_PATH)

    def test_baseline_is_a_v1_document(self):
        self.assertTrue(self.baseline["openapi"].startswith("3.1."))
        self.assertRegex(self.baseline["info"]["version"], r"^1\.[0-9]+$")
        self.assertGreater(len(operations(self.baseline)), 30)

    def test_no_breaking_change_against_the_baseline(self):
        breaks = od.breaking(od.diff_specs(self.baseline, SPEC))
        self.assertEqual(breaks, [], "\n" + od.breaking_message(breaks))

    def test_baseline_records_every_contract_change(self):
        """Additive changes pass, and update the baseline in the same commit (TKT-108). Text-only edits don't
        need it."""
        if od.normalise(self.baseline) == od.normalise(SPEC):
            return
        changes = od.diff_specs(self.baseline, SPEC)
        listed = od.format_changes(changes, 40) if changes else "  (no rule classifies it; see bin/api-baseline --full)"
        self.fail(f"docs/api/openapi-v1.json changed the v1 contract since the baseline:\n{listed}\n\n"
                  f"Run bin/api-baseline and commit the baseline with the spec, naming the api_version minor bump "
                  f"in the commit. See {od.POLICY}.")

    def test_failure_message_names_a_real_paragraph(self):
        policy = (ROOT / "docs" / "api" / "deprecation-policy.md").read_text(encoding="utf-8")
        section = policy[policy.index("## 8. How the promise is enforced"):]
        self.assertIn("**For contributors:**", section)
        self.assertIn("bin/api-baseline", section)


class SuiteTables(unittest.TestCase):
    """This file's own tables, checked against the spec without a server."""

    def request_schema(self, op_id):
        return OPS[op_id][2]["requestBody"]["content"]["application/json"]["schema"]

    def test_every_write_has_bodies_that_match_the_spec(self):
        lax = Validator(SPEC, strict=False)
        writes = {op_id for op_id, (method, _, op) in OPS.items() if "requestBody" in op}
        self.assertEqual(set(PROBE_BODIES), writes, "every operation with a body needs a probe body")
        self.assertLessEqual(set(BODIES), writes)
        for table in (BODIES, PROBE_BODIES):
            for op_id, body in table.items():
                with self.subTest(op=op_id, body=body):
                    self.assertEqual(lax.errors(self.request_schema(op_id), body), [])

    def test_every_path_parameter_has_a_missing_value(self):
        for op_id, (_, template, _) in OPS.items():
            with self.subTest(op=op_id):
                self.assertNotIn("{", concrete(template), "add the resource to MISSING")

    def test_field_limits_match_the_spec(self):
        """ADR-0009 A.6: FIELD_LIMITS (TKT-54) and the spec's maxLength come from one source, or a test checks
        that they match. This is that test."""
        limits = server_constants("MAX_TEXT", "MAX_LABEL", "MAX_LABELS", "FIELD_LIMITS")
        fl, schemas = limits["FIELD_LIMITS"], SPEC["components"]["schemas"]
        expected = {("TicketCreate", "title"): fl["title"], ("TicketUpdate", "title"): fl["title"],
                    ("ProjectCreate", "name"): fl["name"], ("ProjectUpdate", "name"): fl["name"],
                    ("TicketCreate", "description"): fl["description"],
                    ("ProjectCreate", "description"): fl["description"],
                    ("CommentCreate", "body"): fl["body"], ("TicketUpdate", "comment"): fl["comment"],
                    ("ReleaseCreate", "comment"): fl["comment"], ("ProjectCreate", "path"): fl["path"],
                    ("TicketCreate", "assignee"): fl["assignee"], ("TicketUpdate", "assignee"): fl["assignee"],
                    ("LabelRename", "to"): fl["to"]}
        for op_id in PROBE_BODIES:  # every request body schema
            name = self.request_schema(op_id)["$ref"].rsplit("/", 1)[-1]
            if "actor" in schemas[name]["properties"]:
                expected[(name, "actor")] = fl["actor"]
        for (schema, field), limit in expected.items():
            with self.subTest(schema=schema, field=field):
                self.assertEqual(schemas[schema]["properties"][field].get("maxLength"), limit)
        for schema in ("TicketCreate", "TicketUpdate"):
            with self.subTest(schema=schema, field="labels[]"):
                self.assertEqual(schemas[schema]["properties"]["labels"]["items"]["maxLength"], limits["MAX_LABEL"])


class PendingList(unittest.TestCase):
    """tests/contract/pending-operations.txt, without a server: it only shrinks, and names real operations."""

    def test_only_original_entries(self):
        for name, ticket in PENDING.items():
            with self.subTest(pending=name):
                self.assertIn(name, INITIAL_PENDING, "the pending list can only shrink: implement the operation "
                                                     "instead of parking it there")
                self.assertEqual(ticket, INITIAL_PENDING[name])
        self.assertLessEqual({n for n in INITIAL_PENDING if not n.startswith("feature:")}, set(OPS))
        self.assertLessEqual({n for n in INITIAL_PENDING if n.startswith("feature:")}, {IDEMPOTENCY})

    def test_every_entry_names_its_ticket(self):
        import tempfile
        from harness import assert_safe
        with tempfile.TemporaryDirectory() as d:
            path = assert_safe(d) / "pending.txt"
            path.write_text("# comment\n\nlistEvents  # TKT-107 the feed\n", encoding="utf-8")
            self.assertEqual(load_pending(path), {"listEvents": "TKT-107"})
            path.write_text("listEvents\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_pending(path)


def server_constants(*names):
    """Module-level constants of server.py, evaluated from its source without importing it."""
    tree = ast.parse((ROOT / "server.py").read_text(encoding="utf-8"))
    env = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in names:
                env[name] = eval(compile(ast.Expression(node.value), "server.py", "eval"),  # noqa: S307
                                 {"__builtins__": {}}, dict(env))
    missing = set(names) - set(env)
    if missing:
        raise AssertionError(f"server.py no longer defines {sorted(missing)} at module level")
    return env


class OperationWalk(V1Case):
    """Every operation, in an order that builds what the next one needs, each response checked strictly."""

    @classmethod
    def server_env(cls):
        """A fake Telegram receiver on 127.0.0.1 and a made-up bot token (TKT-231), so sendPersonTest can answer
        200 without anything leaving this machine."""
        cls.telegram = FakeTelegram().start()
        cls.addClassCleanup(cls.telegram.stop)
        return {"LESTO_TELEGRAM_TOKEN_FILE": "telegram-token", "LESTO_TELEGRAM_API_BASE": cls.telegram.url}

    @classmethod
    def prepare(cls, srv):
        token = srv.dir / "telegram-token"
        token.write_text("123456:TEST-fake-token_not-a-real-one\n")
        os.chmod(token, 0o600)

    def setUp(self):
        self.covered = set()

    def expect(self, op_id, path, status, body=None, **kw):
        method, template, op = OPS[op_id]
        r = self.api.call(method, path, body, **kw)
        label = f"{op_id}: {method.upper()} {path}"
        self.assertEqual(r.status, status, f"{label}: expected {status}, got {r.status}: {r.raw[:400]!r}"
                         + ("\n(404: is the operation routed?)" if r.status == 404 else ""))
        with self.subTest(op=op_id, status=status, path=path):
            self.assertMatchesSpec(method, template, r, label)
        self.covered.add((op_id, str(status)))
        return r

    def test_every_operation_answers_as_documented(self):
        c = self.expect
        c("getVersions", "/api", 200)
        served = c("getOpenApi", "/api/v1/openapi.json", 200).body
        self.assertEqual(served, SPEC, "the server serves docs/api/openapi-v1.json as it is committed")
        meta = c("getMeta", "/api/v1/meta", 200)
        self.assertEqual(meta.body["api_version"], SPEC["info"]["version"])
        self.assertEqual(meta.headers["API-Version"], SPEC["info"]["version"])
        c("getHealth", "/api/v1/health", 200)

        # projects and tickets
        p = c("createProject", "/api/v1/projects", 201, BODIES["createProject"])
        self.assertEqual(p.headers["Location"], "/api/v1/projects/CT")
        kinds = {s["kind"]: s["id"] for s in reversed(p.body["statuses"])}
        self.assertLessEqual({"ready", "active"}, set(kinds), "the built-in workflow has ready and active statuses")
        self.assertError(self.call_op("createProject", body=BODIES["createProject"]), 409, "already_exists",
                         "duplicate project")
        c("listProjects", "/api/v1/projects", 200)
        c("getProject", "/api/v1/projects/ct", 200)
        c("updateProject", "/api/v1/projects/CT", 200, BODIES["updateProject"])
        t1 = c("createTicket", "/api/v1/projects/CT/tickets", 201, BODIES["createTicket"])
        self.assertEqual(t1.headers["Location"], "/api/v1/tickets/CT-1")
        c("createTicket", "/api/v1/projects/CT/tickets", 201,
          {"title": "Second", "parent": "CT-1", "blocked_by": ["CT-1"], "labels": ["ui"]})
        self.assertError(self.call_op("createTicket", "/api/v1/projects/CT/tickets", {}), 400, "validation_failed",
                         "ticket without a title")
        c("getTicket", "/api/v1/tickets/ct-1", 200)
        self.assertError(self.call_op("getTicket", "/api/v1/tickets/CT-999"), 404, "not_found", "missing ticket")
        c("updateTicket", "/api/v1/tickets/CT-2", 200, {**BODIES["updateTicket"], "status": kinds["active"]})
        c("listTickets", "/api/v1/projects/CT/tickets", 200)
        c("getBoard", "/api/v1/projects/CT/board", 200)
        c("createComment", "/api/v1/tickets/CT-1/comments", 201, BODIES["createComment"])
        c("listComments", "/api/v1/tickets/CT-1/comments", 200)
        c("listHistory", "/api/v1/tickets/CT-2/history", 200)
        c("listLabels", "/api/v1/projects/CT/labels", 200)
        c("renameLabel", "/api/v1/projects/CT/labels/rename", 200, BODIES["renameLabel"])

        # releases: a new name is 201 + Location, the same name again adds to it with 200 (E5)
        self.assertError(self.call_op("createRelease", "/api/v1/projects/CT/releases", {}), 409,
                         "nothing_to_release", "release with nothing ready")
        c("updateTicket", "/api/v1/tickets/CT-1", 200, {"status": kinds["ready"]})
        r = c("createRelease", "/api/v1/projects/CT/releases", 201, BODIES["createRelease"])
        self.assertEqual(r.headers["Location"], "/api/v1/projects/CT/releases/v1.0")
        c("updateTicket", "/api/v1/tickets/CT-2", 200, {"status": kinds["ready"]})
        c("createRelease", "/api/v1/projects/CT/releases", 200, {"name": "v1.0"})
        c("listReleases", "/api/v1/projects/CT/releases", 200)
        # deleting a release (TKT-181): refused while a ticket carries it; an unused one (registered by a PATCH,
        # then left) goes, with a '/' in its name sent as %2F
        self.assertError(self.call_op("deleteRelease", "/api/v1/projects/CT/releases/v1.0?actor=kenji"), 409,
                         "in_use", "deleting a release in use")
        c("updateTicket", "/api/v1/tickets/CT-1", 200, {"release": "rc/1"})
        c("updateTicket", "/api/v1/tickets/CT-1", 200, {"release": "v1.0"})
        c("deleteRelease", "/api/v1/projects/CT/releases/rc%2F1?actor=kenji", 204)

        # workflows
        flows = c("listWorkflows", "/api/v1/workflows", 200).body["items"]
        builtin = next(w["id"] for w in flows if w["builtin"])
        self.assertError(self.call_op("updateWorkflow", f"/api/v1/workflows/{builtin}", {"description": "x"}),
                         409, "read_only", "editing the built-in workflow")
        wf = c("createWorkflow", "/api/v1/workflows", 201, BODIES["createWorkflow"]).body["id"]
        c("getWorkflow", f"/api/v1/workflows/{wf}", 200)
        c("updateWorkflow", f"/api/v1/workflows/{wf}", 200, BODIES["updateWorkflow"])
        c("createProject", "/api/v1/projects", 201, {"key": "CU", "name": "Switches workflow"})
        c("setProjectWorkflow", "/api/v1/projects/CU/workflow", 200, {**BODIES["setProjectWorkflow"], "workflow": wf})
        self.assertError(self.call_op("deleteWorkflow", f"/api/v1/workflows/{wf}"), 409, "in_use",
                         "deleting a workflow in use")
        spare = c("createWorkflow", "/api/v1/workflows", 201, {**BODIES["createWorkflow"], "name": "Spare"}).body["id"]
        c("deleteWorkflow", f"/api/v1/workflows/{spare}", 204)

        # tokens, backups, export
        tok = None if self.skip_pending("createToken") else c("createToken", "/api/v1/tokens", 201,
                                                               BODIES["createToken"]).body["id"]
        if not self.skip_pending("listTokens"):
            c("listTokens", "/api/v1/tokens", 200)
        if tok is not None and not self.skip_pending("revokeToken"):
            c("revokeToken", f"/api/v1/tokens/{tok}", 204)
        # people and project owners (TKT-231); no bot token here, so the test send is refused and nothing is sent
        person = c("createPerson", "/api/v1/people", 201, BODIES["createPerson"])
        self.assertEqual(person.headers["Location"], "/api/v1/people/Contract%20Owner")
        self.assertError(self.call_op("createPerson", body={**BODIES["createPerson"], "name": "CONTRACT OWNER"}),
                         409, "already_exists", "the same name in another case")
        self.assertError(self.call_op("createPerson", body={**BODIES["createPerson"], "name": "Other",
                                                            "projects": ["NOPE"]}),
                         400, "validation_failed", "a person for a project that doesn't exist")
        c("listPeople", "/api/v1/people", 200)
        c("updatePerson", "/api/v1/people/contract%20owner", 200, BODIES["updatePerson"])
        c("setProjectOwners", "/api/v1/projects/CT/owners", 200, BODIES["setProjectOwners"])
        c("listProjectOwners", "/api/v1/projects/ct/owners", 200)
        c("listPersonDeliveries", "/api/v1/people/Contract%20Owner/deliveries", 200)
        sent = c("sendPersonTest", "/api/v1/people/Contract%20Owner/test", 200, {})
        self.assertEqual((sent.body["sent"], len(self.telegram.texts("100001"))), (True, 1), "to the fake receiver")
        c("deletePerson", "/api/v1/people/Contract%20Owner?actor=kenji", 204)
        c("createBackup", "/api/v1/backups", 201, BODIES["createBackup"])
        c("listBackups", "/api/v1/backups", 200)
        c("exportAll", "/api/v1/export", 200)

        # deletes
        c("deleteTicket", "/api/v1/tickets/CT-2?actor=kenji", 204)
        c("deleteProject", "/api/v1/projects/CU?actor=kenji", 204)

        # the feed, after all of that
        if not self.skip_pending("listEvents"):
            c("listEvents", "/api/v1/events?after=now", 200)
            c("listEvents", "/api/v1/events?order=desc&limit=5", 200)
            self.check_every_event()

        self.walk_accounts()

        missing = sorted((op_id, s) for op_id, (_, _, op) in OPS.items() for s in op["responses"]
                         if s[0] == "2" and op_id not in PENDING and (op_id, s) not in self.covered)
        self.assertEqual(missing, [], "operations (and success statuses) the walk doesn't reach: add a step for "
                                      "each to test_every_operation_answers_as_documented")

    def walk_accounts(self):
        """Accounts (TKT-243, ADR-0017), last: the first user ends token-free mode, so from createUser on only a
        session (or a token) opens anything."""
        c = self.expect
        me = c("getMe", "/api/v1/me", 200)
        self.assertEqual(me.body, {"principal": "local", "scope": "admin", "auth": "none", "user": None})
        self.assertEqual(c("listUsers", "/api/v1/users", 200).body["items"], [])
        r = self.call_op("createSession", body=BODIES["createSession"])
        self.assertError(r, 409, "conflict", "a login while no user exists")
        self.assertMatchesSpec("post", "/api/v1/session", r)
        r = self.call_op("changeMyPassword", body=BODIES["changeMyPassword"])
        self.assertError(r, 409, "conflict", "a password change by someone who is not a user")
        self.assertMatchesSpec("post", "/api/v1/me/password", r)
        user = c("createUser", "/api/v1/users", 201, BODIES["createUser"])
        self.assertEqual(user.headers["Location"], "/api/v1/users/contract-admin")
        self.assertTrue(user.body["must_change_password"], "a password an admin sets is one-time by default")
        r = self.call_op("listUsers")
        self.assertError(r, 401, "unauthenticated", "no credentials once a user exists")
        self.assertMatchesSpec("get", "/api/v1/users", r)
        origin = f"http://127.0.0.1:{self.srv.port}"
        site = {"Origin": origin}
        r = self.call_op("createSession", body={**BODIES["createSession"], "password": "not the password"},
                         headers=site)
        self.assertError(r, 401, "unauthenticated", "a wrong password")
        self.assertMatchesSpec("post", "/api/v1/session", r)
        r = self.call_op("createSession", body=BODIES["createSession"])
        self.assertError(r, 403, "origin_not_allowed", "a login that doesn't say it comes from this site")
        self.assertMatchesSpec("post", "/api/v1/session", r)

        def session(resp):
            cookie = resp.headers["Set-Cookie"]
            self.assertRegex(cookie, r"; Path=/; Max-Age=[0-9]+; HttpOnly; SameSite=Lax$")
            return {"Cookie": cookie.split(";", 1)[0], "Origin": origin}

        login = c("createSession", "/api/v1/session", 200, BODIES["createSession"], headers=site)
        self.assertEqual((login.body["principal"], login.body["scope"], login.body["auth"]),
                         ("contract-admin", "admin", "session"))
        s = session(login)
        self.assertNotIn(s["Cookie"].split("=", 1)[1], login.raw.decode(), "the session id is only in the cookie")
        c("getMe", "/api/v1/me", 200, headers=s)
        r = self.call_op("listUsers", headers=s)
        self.assertError(r, 403, "insufficient_scope", "a one-time password opens only /me")
        self.assertMatchesSpec("get", "/api/v1/users", r)
        r = self.call_op("createUser", body=BODIES["createUser"], headers={"Cookie": s["Cookie"]})
        self.assertError(r, 403, "origin_not_allowed", "a cookie write without Origin or Sec-Fetch-Site")
        self.assertMatchesSpec("post", "/api/v1/users", r)
        r = self.call_op("changeMyPassword", headers=s,
                         body={**BODIES["changeMyPassword"], "current_password": "not the password"})
        self.assertError(r, 400, "validation_failed", "a wrong current password")
        self.assertMatchesSpec("post", "/api/v1/me/password", r)
        changed = c("changeMyPassword", "/api/v1/me/password", 204, BODIES["changeMyPassword"], headers=s)
        self.assertError(self.call_op("getMe", headers=s), 401, "unauthenticated", "the old session ended")
        s = session(changed)
        self.assertEqual(len(c("listUsers", "/api/v1/users", 200, headers=s).body["items"]), 1)
        r = self.call_op("createUser", body={**BODIES["createUser"], "username": "CONTRACT-ADMIN"}, headers=s)
        self.assertError(r, 409, "already_exists", "the same username in another case")
        self.assertMatchesSpec("post", "/api/v1/users", r)
        c("updateUser", "/api/v1/users/Contract-Admin", 200, BODIES["updateUser"], headers=s)
        r = self.call_op("updateUser", "/api/v1/users/contract-admin", {"disabled": True}, headers=s)
        self.assertError(r, 409, "conflict", "disabling the last active admin")
        self.assertMatchesSpec("patch", "/api/v1/users/{username}", r)
        c("createToken", "/api/v1/tokens", 201, {"name": "walk", "scope": "read", "user": "contract-admin"},
          headers=s)
        c("listTokens", "/api/v1/tokens", 200, headers=s)
        self.walk_own_tokens(s, site)
        out = c("deleteSession", "/api/v1/session", 204, headers=s)
        self.assertIn("Max-Age=0", out.headers["Set-Cookie"])
        self.assertError(self.call_op("getMe", headers=s), 401, "unauthenticated", "signed out")
        c("deleteSession", "/api/v1/session", 204)

    def walk_own_tokens(self, s, site):
        """Own tokens and sessions (TKT-295), as the signed-in contract-admin (session headers `s`)."""
        c = self.expect
        r = self.call_op("createMyToken", body={**BODIES["createMyToken"], "expires_at": "2000-01-01T00:00:00Z"},
                         headers=s)
        self.assertError(r, 400, "validation_failed", "an expiry in the past")
        self.assertMatchesSpec("post", "/api/v1/me/tokens", r)
        own = c("createMyToken", "/api/v1/me/tokens", 201, BODIES["createMyToken"], headers=s)
        self.assertEqual(own.headers["Location"], f"/api/v1/me/tokens/{own.body['id']}")
        self.assertEqual((own.body["user"], own.body["scope"]), ("contract-admin", "admin"))
        r = self.call_op("createMyToken", body=BODIES["createMyToken"], headers=s)
        self.assertError(r, 409, "already_exists", "the same name twice")
        self.assertMatchesSpec("post", "/api/v1/me/tokens", r)
        bearer = {"Authorization": f"Bearer {own.body['secret']}"}
        r = self.call_op("createMyToken", body={**BODIES["createMyToken"], "name": "by a token"}, headers=bearer)
        self.assertError(r, 403, "session_required", "a token can't create a token")
        self.assertMatchesSpec("post", "/api/v1/me/tokens", r)
        r = self.call_op("endMyOtherSessions", headers=bearer)
        self.assertError(r, 403, "session_required", "a token has no session to keep")
        self.assertMatchesSpec("delete", "/api/v1/me/sessions", r)
        mine = c("listMyTokens", "/api/v1/me/tokens", 200, headers=bearer).body["items"]
        self.assertEqual([t["name"] for t in mine], ["walk", "contract-own"])
        self.assertNotIn(own.body["secret"], json.dumps(mine))
        listed = c("listTokens", "/api/v1/tokens?user=Contract-Admin", 200, headers=s).body["items"]
        self.assertEqual(listed, mine)
        r = self.call_op("listTokens", "/api/v1/tokens?user=nobody-here", headers=s)
        self.assertError(r, 400, "validation_failed", "tokens of an unknown user")
        self.assertMatchesSpec("get", "/api/v1/tokens", r)
        other = c("createSession", "/api/v1/session", 200,
                  {**BODIES["createSession"], "password": BODIES["changeMyPassword"]["new_password"]}, headers=site)
        other = {"Cookie": other.headers["Set-Cookie"].split(";", 1)[0]}
        c("getMe", "/api/v1/me", 200, headers=other)
        c("endMyOtherSessions", "/api/v1/me/sessions", 204, headers=s)
        self.assertError(self.call_op("getMe", headers=other), 401, "unauthenticated", "the other session ended")
        c("getMe", "/api/v1/me", 200, headers=s)
        c("revokeMyToken", f"/api/v1/me/tokens/{own.body['id']}", 204, headers=bearer)
        self.assertError(self.call_op("getMe", headers=bearer), 401, "unauthenticated", "revoked by itself")
        r = self.call_op("revokeMyToken", f"/api/v1/me/tokens/{own.body['id']}", headers=s)
        self.assertError(r, 404, "not_found", "already revoked")
        self.assertMatchesSpec("delete", "/api/v1/me/tokens/{id}", r)
        r = self.call_op("endUserSessions", "/api/v1/users/nobody-here/sessions", headers=s)
        self.assertError(r, 404, "not_found", "sessions of an unknown user")
        self.assertMatchesSpec("delete", "/api/v1/users/{username}/sessions", r)
        c("endUserSessions", "/api/v1/users/contract-admin/sessions", 204, headers=s)
        self.assertError(self.call_op("getMe", headers=s), 401, "unauthenticated", "signed out everywhere")
        again = c("createSession", "/api/v1/session", 200,
                  {**BODIES["createSession"], "password": BODIES["changeMyPassword"]["new_password"]}, headers=site)
        s["Cookie"] = again.headers["Set-Cookie"].split(";", 1)[0]

    def check_every_event(self):
        """Each event on the feed against the spec, and its data against x-event-types (TKT-108, Rafael's note:
        feed and webhooks share the model, so it can't drift)."""
        types = SPEC["components"]["schemas"]["Event"]["x-event-types"]
        seen, after = set(), None
        for _ in range(50):
            r = self.expect("listEvents", "/api/v1/events?limit=200" + (f"&after={after}" if after else ""), 200)
            for ev in r.body["items"]:
                seen.add(ev["type"])
                with self.subTest(event=ev["id"], type=ev["type"]):
                    info = types.get(ev["type"])
                    self.assertIsNotNone(info, f"event type {ev['type']} is not in x-event-types")
                    self.assertLessEqual(set(info["data"]), set(ev["data"]), f"{ev['type']} data fields")
                    self.assertEqual(ev["subject"]["type"], info["subject"])
            after = r.body["next_cursor"]
            if not r.body["has_more"]:
                break
        self.assertLessEqual({"project.created", "ticket.created", "ticket.moved", "comment.created",
                              "release.created", "release.deleted", "workflow.created", "label.renamed", "ticket.deleted",
                              "project.deleted", "project.workflow_changed"}, seen)


class OperationProbes(V1Case):
    """The same checks on every operation; the probes aim at resources that don't exist, so nothing changes."""

    def each(self, ops=None):
        for op_id, (method, template, op) in OPS.items():
            if (ops is None or ops(method, template, op)) and not self.skip_pending(op_id):
                yield op_id, method, template, op

    def test_unknown_query_parameter_is_400_everywhere(self):
        """ADR-0009 §5: never a silently unfiltered list. A 404 here means the operation isn't routed."""
        for op_id, method, template, op in self.each():
            path = concrete(template) + "?no_such_parameter=1"
            with self.subTest(op=op_id):
                r = self.api.call(method, path, PROBE_BODIES.get(op_id))
                self.assertError(r, 400, "unknown_parameter", f"{method.upper()} {path}")
                self.assertMatchesSpec(method, template, r)

    def test_wrong_method_is_405_with_allow(self):
        for template, item in SPEC["paths"].items():
            ops = [item[m]["operationId"] for m in item if m in od.METHODS]
            if all(op_id in PENDING for op_id in ops):  # the path isn't routed at all yet
                self.skip_pending(ops[0])
                continue
            documented = {m.upper() for m in item if m in od.METHODS and item[m]["operationId"] not in PENDING}
            wrong = next(m for m in ("patch", "put", "delete", "post", "get") if m not in item)
            with self.subTest(path=template, method=wrong):
                r = self.api.call(wrong, concrete(template), {} if wrong in WRITES else None)
                self.assertError(r, 405, "method_not_allowed", f"{wrong.upper()} {template}")
                self.assertMatchesSpec(wrong, template, r)
                allow = {m.strip().upper() for m in (r.headers.get("Allow") or "").split(",") if m.strip()}
                self.assertLessEqual(documented, allow)
                self.assertNotIn(wrong.upper(), allow)

    def test_wrong_content_type_is_415(self):
        for op_id, method, template, op in self.each(lambda m, t, o: m in WRITES):
            with self.subTest(op=op_id):
                r = self.api.call(method, concrete(template), raw=b"{}", content_type="text/plain")
                self.assertError(r, 415, "unsupported_media_type", op_id)
                self.assertMatchesSpec(method, template, r)

    def test_unknown_resource_is_404(self):
        for op_id, method, template, op in self.each(lambda m, t, o: "{" in t):
            with self.subTest(op=op_id):
                r = self.api.call(method, concrete(template), PROBE_BODIES.get(op_id))
                if op_id in NEEDS_A_USER:  # a probe is the local admin, not a user: refused before any lookup
                    self.assertError(r, 409, "conflict", op_id)
                else:
                    self.assertError(r, 404, "not_found", op_id)
                self.assertMatchesSpec(method, template, r)

    def test_unknown_path_is_404(self):
        for path in ("/api/v1/nope", "/api/v1/projects/NOPE/nope", "/api/v1/tickets/NOPE-1/nope"):
            with self.subTest(path=path):
                r = self.api.call("GET", path)
                self.assertError(r, 404, "not_found", path)
                self.assertEqual(Validator(SPEC).errors({"$ref": "#/components/schemas/Error"}, r.body), [])


class SafeGets(V1Case):
    """ADR-0017 §5: CSRF needs no token because GETs are free of side effects. Every GET of the spec, called with
    a live session cookie the way a cross-site page could send it (SameSite=Lax lets a top-level GET through),
    leaves the database exactly as it was."""

    TABLES = ("projects", "tickets", "comments", "history", "events", "releases", "workflows", "tokens", "users",
              "sessions", "people", "idempotency_keys", "ticket_labels", "links")

    def fingerprint(self):
        counts = {t: self.srv.sql(f"SELECT COUNT(*) FROM {t}")[0][0] for t in self.TABLES}
        counts["meta"] = sorted(tuple(r) for r in self.srv.sql("SELECT key, value FROM meta"))
        counts["seen"] = [str(r[0]) for r in self.srv.sql("SELECT last_seen_at FROM sessions ORDER BY id")]
        counts["used"] = [str(r[0]) for r in self.srv.sql("SELECT last_used_at FROM tokens ORDER BY id")]
        counts["tickets_updated"] = [str(r[0]) for r in self.srv.sql("SELECT updated_at FROM tickets ORDER BY id")]
        return counts

    def test_no_get_changes_anything(self):
        api = self.api
        self.assertEqual(api.call("POST", "/api/v1/projects", {"key": "SG", "name": "Safe"}).status, 201)
        self.assertEqual(api.call("POST", "/api/v1/projects/SG/tickets", {"title": "one"}).status, 201)
        self.assertEqual(api.call("POST", "/api/v1/tickets/SG-1/comments", {"body": "hi"}).status, 201)
        self.assertEqual(api.call("POST", "/api/v1/people", {"name": "Safe Person", "telegram_chat_id": "1"}).status,
                         201)
        tok = api.call("POST", "/api/v1/tokens", {"name": "safe", "scope": "read"}).body["id"]
        self.assertEqual(api.call("POST", "/api/v1/users", {"username": "safe-admin", "password": ACCOUNT_PASSWORD,
                                                            "role": "admin", "must_change_password": False}).status,
                         201)
        login = api.call("POST", "/api/v1/session", {"username": "safe-admin", "password": ACCOUNT_PASSWORD},
                         headers={"Origin": f"http://127.0.0.1:{self.srv.port}"})
        self.assertEqual(login.status, 200, login.raw)
        cross_site = {"Cookie": login.headers["Set-Cookie"].split(";", 1)[0], "Origin": "https://evil.example",
                      "Sec-Fetch-Site": "cross-site"}
        values = {"projects": "SG", "tickets": "SG-1", "workflows": "1", "tokens": str(tok),
                  "people": "Safe%20Person", "users": "safe-admin"}
        before = self.fingerprint()
        called = 0
        for op_id, (method, template, op) in OPS.items():
            if method != "get" or self.skip_pending(op_id) or op_id == "listBackups":
                continue
            with self.subTest(op=op_id):
                r = api.call("GET", concrete(template, values), headers=cross_site)
                self.assertEqual(r.status, 200, f"{op_id}: {r.raw[:200]!r}")
                called += 1
        self.assertGreater(called, 20)
        r = api.call("GET", "/api/v1/backups", headers=cross_site)   # reads files, not the database
        self.assertEqual(r.status, 200)
        for path in ("/api/projects", "/api/export", "/api/activity", "/api/tickets/SG-1", "/"):
            self.assertEqual(api.call("GET", path, headers=cross_site).status, 200, path)
        self.assertEqual(self.fingerprint(), before, "a GET changed the database")
        # the same cookie on a write from that page is refused, and changes nothing either
        r = api.call("POST", "/api/v1/projects", {"key": "EV", "name": "evil"}, headers=cross_site)
        self.assertError(r, 403, "origin_not_allowed")
        self.assertEqual(self.fingerprint(), before)


class PendingGuard(V1Case):
    """Shrink-only: a listed operation that the server serves must leave the pending list, so its ticket can't
    land without the contract tests covering it."""

    def test_pending_operations_are_not_served_yet(self):
        for name, ticket in PENDING.items():
            with self.subTest(pending=name):
                if name == IDEMPOTENCY:  # a served Idempotency-Key refuses a malformed key (A.1 step 9)
                    r = self.api.call("POST", "/api/v1/projects", {"key": "IDG", "name": "Guard"},
                                      headers={"Idempotency-Key": "has space"})
                    err = r.body.get("error") if isinstance(r.body, dict) else None
                    served = r.status == 400 and isinstance(err, dict) and err.get("field") == "Idempotency-Key"
                else:  # a routed operation answers an unknown parameter with 400 (step 8), not 404/405 (2, 3)
                    method, template, _ = OPS[name]
                    r = self.api.call(method, concrete(template) + "?no_such_parameter=1", PROBE_BODIES.get(name))
                    served = r.status not in (404, 405)
                self.assertFalse(served, f"{name} is served now (-> {r.status}): {ticket} must remove it from "
                                         f"tests/contract/pending-operations.txt so the contract tests cover it")


class GoldenBehaviour(V1Case):
    """What the schema can't show (ADR-0009 A.6). Project GB holds 55 tickets, in backlog."""
    N = 55

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        r = cls.api.call("POST", "/api/v1/projects", {"key": "GB", "name": "Golden"})
        assert r.status == 201, r.raw
        for n in range(cls.N):
            r = cls.api.call("POST", "/api/v1/projects/GB/tickets", {"title": f"Ticket {n + 1}"})
            assert r.status == 201, r.raw

    def get(self, path, status=200):
        r = self.api.call("GET", path)
        self.assertEqual(r.status, status, f"GET {path}: {r.raw[:300]!r}")
        return r.body

    def numbers(self, page):
        return [t["number"] for t in page["items"]]

    # --- lists
    def test_default_sort_is_number_and_default_page_is_50(self):
        first = self.get("/api/v1/projects/GB/tickets")
        self.assertEqual(self.numbers(first), list(range(1, 51)), "default sort=number, ascending, limit 50")
        self.assertIsInstance(first["next_cursor"], str)
        rest = self.get(f"/api/v1/projects/GB/tickets?cursor={first['next_cursor']}")
        self.assertEqual(self.numbers(rest), list(range(51, self.N + 1)))
        self.assertIsNone(rest["next_cursor"], "null exactly when nothing is left, never an empty last page")
        self.assertEqual(self.numbers(self.get("/api/v1/projects/GB/tickets?sort=number&limit=200")),
                         list(range(1, self.N + 1)))
        self.assertEqual(self.numbers(self.get("/api/v1/projects/GB/tickets?sort=-number&limit=3")), [55, 54, 53])

    def test_limit_is_1_to_200_never_clamped(self):
        self.assertEqual(len(self.get("/api/v1/projects/GB/tickets?limit=200")["items"]), self.N)
        self.assertEqual(len(self.get("/api/v1/projects/GB/tickets?limit=1")["items"]), 1)
        for bad in ("0", "201", "-1", "x", "1.5"):
            with self.subTest(limit=bad):
                err = self.assertError(self.api.call("GET", f"/api/v1/projects/GB/tickets?limit={bad}"), 400,
                                       "validation_failed", f"limit={bad}")
                if bad in ("0", "201"):
                    self.assertIn("out_of_range", [d["code"] for d in err.get("details", [])])

    def test_other_lists_default_to_50(self):
        self.require("listEvents")
        events = self.get("/api/v1/events")
        self.assertEqual(len(events["items"]), 50, "the feed starts at the oldest event, 50 per page")
        self.assertTrue(events["has_more"])
        seqs = [int(e["id"].split(".")[1]) for e in events["items"]]
        self.assertEqual(seqs, sorted(seqs), "oldest first")
        self.assertEqual(events["next_cursor"], events["items"][-1]["id"])

    def test_board_shows_50_per_column_and_continues_on_tickets(self):
        board = self.get("/api/v1/projects/GB/board")
        col = next(c for c in board["columns"] if c["count"])
        self.assertEqual((col["count"], len(col["tickets"])), (self.N, 50))
        rest = self.get(f"/api/v1/projects/GB/tickets?status={col['status']}&sort=position&cursor={col['next_cursor']}")
        self.assertEqual(len(rest["items"]), self.N - 50)
        self.assertIsNone(rest["next_cursor"])
        wide = self.get("/api/v1/projects/GB/board?per_column=200")["columns"]
        self.assertEqual(len(next(c for c in wide if c["status"] == col["status"])["tickets"]), self.N)
        self.assertError(self.api.call("GET", "/api/v1/projects/GB/board?per_column=201"), 400, "validation_failed")

    def test_duplicate_parameter(self):
        err = self.assertError(self.api.call("GET", "/api/v1/projects/GB/tickets?sort=number&sort=-number"), 400,
                               "validation_failed")
        self.assertIn("duplicate_parameter", [d["code"] for d in err.get("details", [])])

    # --- A.1: which check wins
    def test_check_order_without_tokens(self):
        """Each request fails two checks; the earlier step of ADR-0009 A.1 decides the response."""
        api, big = self.api, str(1024 * 1024 + 1)
        cases = [
            ("2 route before 3 method", lambda: api.call("DELETE", "/api/v1/nope"), 404, "not_found"),
            ("3 method before 5 media type", lambda: api.call("DELETE", "/api/v1/meta", raw=b"x",
                                                              content_type="text/plain"), 405, "method_not_allowed"),
            ("3 method before 8 query", lambda: api.call("PUT", "/api/v1/meta?nope=1", {}), 405, "method_not_allowed"),
            ("4 length before 5 media type", lambda: api.send_exact(
                "POST", "/api/v1/projects", {"Content-Type": "text/plain", "Transfer-Encoding": "chunked"},
                b"0\r\n\r\n"), 411, "length_required"),
            ("4 size before 5 media type", lambda: api.send_exact(
                "POST", "/api/v1/projects", {"Content-Type": "text/plain", "Content-Length": big}), 413,
             "payload_too_large"),
            ("5 media type before 8 query", lambda: api.call("POST", "/api/v1/projects?nope=1", raw=b"{}",
                                                             content_type="text/plain"), 415, "unsupported_media_type"),
            ("8 query before 10 body parse", lambda: api.call("POST", "/api/v1/projects?nope=1", raw=b"{not json"),
             400, "unknown_parameter"),
            ("8 query before 13 existence", lambda: api.call("GET", "/api/v1/projects/NOPE/tickets?limit=500"), 400,
             "validation_failed"),
            ("9 idempotency key before 10 body parse", lambda: api.call(
                "POST", "/api/v1/projects", raw=b"{not json", headers={"Idempotency-Key": "has space"}), 400,
             "validation_failed"),
            ("10 not JSON", lambda: api.call("POST", "/api/v1/projects", raw=b"{not json"), 400, "invalid_json"),
            ("10 JSON but not an object", lambda: api.call("POST", "/api/v1/projects", [1]), 400, "bad_request"),
            ("11 body before 13 existence", lambda: api.call("PATCH", "/api/v1/tickets/NOPE-1", {"title": 5}), 400,
             "validation_failed"),
            ("13 existence before 15 business rule", lambda: api.call("POST", "/api/v1/projects/NOPE/releases", {}),
             404, "not_found"),
            ("15 business rule", lambda: api.call("POST", "/api/v1/projects", {"key": "GB", "name": "again"}), 409,
             "already_exists"),
        ]
        for name, send, status, code in cases:
            if name.startswith("9 ") and self.skip_pending(IDEMPOTENCY):
                continue
            with self.subTest(case=name):
                self.assertError(send(), status, code, name)

    def test_idempotency_key_error_names_the_header(self):
        self.require(IDEMPOTENCY)
        err = self.assertError(self.api.call("POST", "/api/v1/projects", {"key": "IK", "name": "x"},
                                             headers={"Idempotency-Key": "x" * 201}), 400, "validation_failed")
        self.assertEqual(err.get("field"), "Idempotency-Key")
        self.assertEqual(self.api.call("GET", "/api/v1/projects/IK").status, 404, "a rejected request applies nothing")

    def test_empty_body_is_an_empty_object(self):
        err = self.assertError(self.api.send_exact("POST", "/api/v1/projects/GB/tickets",
                                                   {"Content-Type": "application/json", "Content-Length": "0"}),
                               400, "validation_failed")
        self.assertEqual(err.get("field"), "title")

    def test_malformed_keys_in_a_path_are_404_and_in_a_body_400(self):
        for path in ("/api/v1/tickets/GB-012", "/api/v1/tickets/x", "/api/v1/projects/1A", "/api/v1/tickets/GB-0"):
            with self.subTest(path=path):
                self.assertError(self.api.call("GET", path), 404, "not_found", path)
        err = self.assertError(self.api.call("POST", "/api/v1/projects/GB/tickets", {"title": "x", "parent": "GB-01"}),
                               400, "validation_failed")
        self.assertIn("invalid_format", [d["code"] for d in err.get("details", [])])
        self.assertEqual(self.get("/api/v1/tickets/gb-1")["key"], "GB-1", "lookups take any case, answer upper case")

    # --- the change feed (§7, A.4)
    def test_cursor_from_another_epoch_or_beyond_the_head_is_410(self):
        self.require("listEvents")
        head = self.get("/api/v1/events?after=now")
        self.assertEqual(head["items"], [])
        self.assertFalse(head["has_more"])
        epoch, seq = head["next_cursor"].split(".")
        self.assertRegex(epoch, r"^[0-9a-f]{8}$")
        self.assertEqual(self.get(f"/api/v1/events?after={head['next_cursor']}")["items"], [], "the head is valid")
        foreign = f"{int(epoch, 16) ^ 0xFFFFFFFF:08x}"
        cases = {"foreign epoch": f"after={foreign}.1",
                 "foreign epoch, backwards": f"before={foreign}.1&order=desc",
                 "seq above the head": f"after={epoch}.{int(seq) + 1000}"}
        for name, query in cases.items():
            with self.subTest(case=name):
                r = self.api.call("GET", f"/api/v1/events?{query}")
                self.assertError(r, 410, "cursor_expired", name)
                self.assertEqual(self.checker.errors("get", "/api/v1/events", r.status, r.headers, r.raw), [])
        self.assertError(self.api.call("GET", "/api/v1/events?after=nonsense"), 400, "validation_failed")

    def test_event_direction_rules(self):
        self.require("listEvents")
        head = self.get("/api/v1/events?after=now")["next_cursor"]
        for query in (f"after={head}&before={head}", f"before={head}&order=asc", f"after={head}&order=desc"):
            with self.subTest(query=query):
                self.assertError(self.api.call("GET", f"/api/v1/events?{query}"), 400, "validation_failed", query)
        newest = self.get("/api/v1/events?order=desc&limit=3")["items"]
        seqs = [int(e["id"].split(".")[1]) for e in newest]
        self.assertEqual(seqs, sorted(seqs, reverse=True))

    # --- legacy /api until O1 removal
    def test_legacy_routes_are_marked_deprecated(self):
        for path in ("/api/projects", "/api/projects/GB/tickets", "/api/health"):
            with self.subTest(path=path):
                r = self.api.call("GET", path)
                self.assertEqual(r.status, 200)
                self.assertRegex(r.headers.get("Deprecation") or "", r"^@[0-9]+$", "RFC 9745 date form (E1)")
                self.assertIn('rel="successor-version"', r.headers.get("Link") or "")
                self.assertIn("/api/v1/", r.headers.get("Link") or "")
        self.assertIsInstance(self.get("/api/projects"), list, "legacy lists stay bare arrays")
        r = self.api.call("GET", "/api/tickets/GB-999")
        self.assertEqual((r.status, type(r.body["error"])), (404, str), "legacy errors stay {'error': '<text>'}")

    def test_a_retired_key_is_refused_on_both_create_routes(self):
        """A.5 on every write path (E17, TKT-172): a deleted project's key is never reused. Legacy refuses in its
        own shape with the existing 409; v1's answer is unchanged. No project and no project.created appear."""
        r = self.api.call("POST", "/api/v1/projects", {"key": "RET", "name": "Retired soon"})
        self.assertEqual(r.status, 201, r.raw)
        r = self.api.call("DELETE", "/api/v1/projects/RET?actor=golden")
        self.assertEqual(r.status, 204, r.raw)
        message = "project key 'RET' belonged to a deleted project and can't be reused"
        for key in ("RET", "ret", "Ret"):   # the key is normalised to upper case first
            with self.subTest(route="legacy", key=key):
                r = self.api.call("POST", "/api/projects", {"key": key, "name": "Reused"})
                self.assertEqual(r.status, 409, r.raw)
                self.assertEqual(r.body, {"error": message}, "the legacy shape, nothing more")
                self.assertRegex(r.headers.get("Deprecation") or "", r"^@[0-9]+$")
            with self.subTest(route="v1", key=key):
                r = self.api.call("POST", "/api/v1/projects", {"key": key, "name": "Reused"})
                self.assertEqual(r.status, 409, r.raw)
                err = dict(r.body["error"])
                self.assertRegex(err.pop("request_id"), r"^[0-9a-f]{8}$")
                self.assertEqual(err, {"code": "already_exists", "message": message, "field": "key", "details": [
                    {"field": "key", "code": "retired", "message": "the key of a deleted project is retired"}]})
        self.assertEqual(self.api.call("GET", "/api/v1/projects/RET").status, 404)
        self.assertNotIn("RET", [p["key"] for p in self.get("/api/projects")])
        events = self.get("/api/v1/events?subject=project:RET&limit=200")["items"]
        self.assertEqual([e["type"] for e in events], ["project.created", "project.deleted"])
        # a live key still gets the live-key 409, legacy and v1 alike (checked after retired)
        r = self.api.call("POST", "/api/projects", {"key": "gb", "name": "Again"})
        self.assertEqual((r.status, r.body), (409, {"error": "project 'GB' already exists"}))


class Scopes(V1Case):
    """ADR-0009 §4 and A.1 steps 6-7: the scope matrix and the auth checks. Needs tokens (TKT-84)."""
    # The matrix sends every write operation with one token in a few seconds, which passes the default write
    # burst of 30 on a fast machine (TKT-111): the scope answers are tested here, the limits in test_ratelimit.
    extra_env = {"LESTO_RATE_READ": "0", "LESTO_RATE_WRITE": "0"}

    @classmethod
    def setUpClass(cls):
        if "createToken" in PENDING and not v1_skip_reason():
            raise unittest.SkipTest(pending_reason("createToken"))
        super().setUpClass()
        cls.tokens = {}
        for scope in ("read", "write", "admin"):
            r = cls.api.call("POST", "/api/v1/tokens", {"name": f"matrix-{scope}", "scope": scope})
            assert r.status == 201, r.raw
            cls.tokens[scope] = r.body["secret"]

    def matrix(self, token_scope, no_token):
        """Every operation with this token (or none): 403 insufficient_scope below the operation's scope, else
        never 401/403. `no_token` is what a request without Authorization gets ("admin" or 401)."""
        for op_id, (method, template, op) in OPS.items():
            if self.skip_pending(op_id):
                continue
            need = op["x-scope"]
            path = concrete(template) + ("?actor=matrix" if method == "delete" else "")
            body = PROBE_BODIES.get(op_id)
            if op_id == "createProject":
                body = {"key": f"M{token_scope[:2].upper() if token_scope else 'NO'}", "name": "Matrix"}
            r = self.api.call(method, path, body, token=self.tokens.get(token_scope))
            label = f"{op_id} ({need}) with {token_scope or 'no'} token"
            with self.subTest(op=op_id, token=token_scope or "none"):
                if token_scope is None and no_token == 401 and need != "none":
                    self.assertError(r, 401, "unauthenticated", label)
                    self.assertTrue(r.headers.get("WWW-Authenticate", "").lower().startswith("bearer"))
                elif SCOPE_RANK[token_scope or "admin"] < SCOPE_RANK[need]:
                    err = self.assertError(r, 403, "insufficient_scope", label)
                    self.assertEqual(err.get("scope"), need)
                else:
                    self.assertNotIn(r.status, (401, 403), f"{label}: {r.raw[:300]!r}")
                self.assertMatchesSpec(method, template, r, label)

    def test_matrix_token_free(self):
        """Loopback without REQUIRE_TOKEN: no token is the local admin; a presented token is taken at its word."""
        for scope in (None, "read", "write", "admin"):
            self.matrix(scope, no_token="admin")

    def test_admin_field_needs_admin(self):
        body = {"key": "AF", "name": "x", "path": "/tmp/somewhere"}
        err = self.assertError(self.api.call("POST", "/api/v1/projects", body, token=self.tokens["write"]), 403,
                               "insufficient_scope")
        self.assertEqual(err.get("scope"), "admin")
        self.assertEqual(self.api.call("GET", "/api/v1/projects/AF").status, 404, "a rejected request applies nothing")

    def test_auth_check_order(self):
        api, bad, read = self.api, "not-a-real-token", self.tokens["read"]
        cases = [
            ("2 route before 6 auth", lambda: api.call("GET", "/api/v1/nope", token=bad), 404, "not_found"),
            ("3 method before 6 auth", lambda: api.call("DELETE", "/api/v1/meta", token=bad), 405,
             "method_not_allowed"),
            ("5 media type before 6 auth", lambda: api.call("POST", "/api/v1/projects", raw=b"{}",
                                                            content_type="text/plain", token=bad), 415,
             "unsupported_media_type"),
            ("6 auth before 8 query", lambda: api.call("GET", "/api/v1/projects?nope=1", token=bad), 401,
             "unauthenticated"),
            ("6 auth even on token-free routes", lambda: api.call("GET", "/api/v1/meta", token=bad), 401,
             "unauthenticated"),
            ("7 scope before 8 query", lambda: api.call("POST", "/api/v1/projects?nope=1", {}, token=read), 403,
             "insufficient_scope"),
            ("7 scope before 13 existence", lambda: api.call("DELETE", "/api/v1/tickets/NOPE-1", token=read), 403,
             "insufficient_scope"),
            ("Basic is not Bearer", lambda: api.call("GET", "/api/v1/projects",
                                                     headers={"Authorization": "Basic eDp5"}), 401, "unauthenticated"),
            ("Bearer without a value", lambda: api.call("GET", "/api/v1/projects",
                                                        headers={"Authorization": "Bearer"}), 401, "unauthenticated"),
        ]
        for name, send, status, code in cases:
            with self.subTest(case=name):
                r = send()
                self.assertError(r, status, code, name)
                if status == 401:
                    self.assertTrue((r.headers.get("WWW-Authenticate") or "").lower().startswith("bearer"), name)
        r = api.call("GET", "/api/v1/projects", headers={"Authorization": f"bearer {read}"})
        self.assertEqual(r.status, 200, "the scheme is case-insensitive")

    def test_revoked_token_is_401_on_the_next_request(self):
        r = self.api.call("POST", "/api/v1/tokens", {"name": "short-lived", "scope": "read"})
        self.assertEqual(r.status, 201)
        secret, tid = r.body["secret"], r.body["id"]
        self.assertEqual(self.api.call("GET", "/api/v1/projects", token=secret).status, 200)
        self.assertEqual(self.api.call("DELETE", f"/api/v1/tokens/{tid}").status, 204)
        self.assertError(self.api.call("GET", "/api/v1/projects", token=secret), 401, "unauthenticated")

    def test_matrix_with_tokens_required(self):
        """LESTO_REQUIRE_TOKEN=1: no token is 401 everywhere but the token-free routes. Same data, restarted."""
        self.srv.stop()
        self.srv.extra_env = {**(self.srv.extra_env or {}), "LESTO_REQUIRE_TOKEN": "1"}
        self.srv.proc = self.srv.spawn()
        try:
            for _ in range(300):
                with contextlib.suppress(OSError):
                    r = self.api.call("GET", "/api/v1/health")
                    if r.status == 200 and r.body.get("ok"):  # serving: PostgreSQL connects after the bind
                        break
                if self.srv.proc.poll() is not None:
                    self.fail(f"server exited:\n{self.srv.log()}")
                time.sleep(0.05)
            for scope in (None, "read", "write", "admin"):
                self.matrix(scope, no_token=401)
        finally:
            self.srv.stop()
            self.srv.extra_env = {k: v for k, v in self.srv.extra_env.items() if k != "LESTO_REQUIRE_TOKEN"}
            self.srv.start()


if __name__ == "__main__":
    unittest.main()
