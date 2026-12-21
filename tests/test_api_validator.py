"""The strict response validator (ADR-0009 A.6; TKT-108) against hand-made responses. No server.

tests/openapi_validator.py is what test_api_contract.py runs every live response through, so these tests pin
what it accepts and what it refuses: each keyword of the subset, strict vs lax, x-open-enum, x-unstable, and
the HTTP-level ResponseChecker (status, headers, error envelope, x-error-codes, request id).
"""
import copy
import email.message
import json
import unittest

import openapi_diff as od
from openapi_validator import ResponseChecker, SchemaError, Validator

REF = "#/components/schemas/"


def spec_with(**schemas):
    return {"components": {"schemas": schemas}}


def errors(schema, value, strict=True, **schemas):
    return Validator(spec_with(**schemas), strict=strict).errors(schema, value)


class Keywords(unittest.TestCase):
    def test_types(self):
        cases = [("string", "x", True), ("string", 1, False), ("integer", 3, True), ("integer", 3.0, True),
                 ("integer", 3.5, False), ("integer", True, False), ("number", 2, True), ("number", 2.5, True),
                 ("number", False, False), ("boolean", False, True), ("boolean", 0, False), ("null", None, True),
                 ("null", "", False), ("array", [], True), ("array", {}, False), ("object", {}, True),
                 ("object", [], False), (["string", "null"], None, True), (["string", "null"], 0, False)]
        for t, value, ok in cases:
            with self.subTest(type=t, value=value):
                self.assertEqual(errors({"type": t}, value) == [], ok)

    def test_enum(self):
        self.assertEqual(errors({"type": "string", "enum": ["a", "b"]}, "a"), [])
        self.assertIn("is not one of", errors({"type": "string", "enum": ["a", "b"]}, "c")[0])
        self.assertIn("is not one of", errors({"type": "string", "enum": ["a"]}, "c", strict=False)[0])

    def test_open_enum_is_strict_in_tests_and_lax_for_clients(self):
        schema = {"type": "string", "enum": ["a"], "x-open-enum": True}
        self.assertIn("x-open-enum: add the value to the spec", errors(schema, "new")[0])
        self.assertEqual(errors(schema, "new", strict=False), [])

    def test_string_limits(self):
        self.assertEqual(errors({"type": "string", "maxLength": 3}, "abc"), [])
        self.assertIn("maxLength 3", errors({"type": "string", "maxLength": 3}, "abcd")[0])
        self.assertEqual(errors({"type": "string", "maxLength": 1}, "é"), [], "characters, not bytes")
        self.assertEqual(errors({"type": "string", "pattern": "^[A-Z]+-[1-9][0-9]*$"}, "TKT-12"), [])
        self.assertIn("does not match", errors({"type": "string", "pattern": "^[A-Z]+-[1-9][0-9]*$"}, "TKT-012")[0])
        self.assertEqual(errors({"type": "string", "pattern": "b"}, "abc"), [], "unanchored, like JSON Schema")

    def test_number_limits(self):
        self.assertEqual(errors({"type": "integer", "minimum": 1, "maximum": 200}, 200), [])
        self.assertIn("above maximum", errors({"type": "integer", "maximum": 200}, 201)[0])
        self.assertIn("below minimum", errors({"type": "integer", "minimum": 1}, 0)[0])

    def test_null_skips_the_string_checks(self):
        schema = {"type": ["string", "null"], "maxLength": 3, "pattern": "^x"}
        self.assertEqual(errors(schema, None), [])

    def test_required_and_nested_paths(self):
        schema = {"type": "object", "properties": {"a": {"type": "object", "properties": {
            "b": {"type": "array", "items": {"type": "integer"}}}, "required": ["b"]}}, "required": ["a"]}
        self.assertEqual(errors(schema, {"a": {"b": [1, 2]}}), [])
        self.assertEqual(errors(schema, {}), ["$: required field `a` is missing"])
        self.assertEqual(errors(schema, {"a": {"b": [1, "x"]}}), ["$.a.b[1]: expected integer, got string 'x'"])

    def test_refs(self):
        self.assertEqual(errors({"$ref": REF + "Key"}, "AB", Key={"type": "string", "pattern": "^[A-Z]+$"}), [])
        self.assertEqual(len(errors({"$ref": REF + "Key"}, "ab", Key={"type": "string", "pattern": "^[A-Z]+$"})), 1)
        with self.assertRaises(SchemaError):
            errors({"$ref": REF + "Missing"}, "x")

    def test_keywords_outside_the_subset_are_refused(self):
        for bad in ({"oneOf": [{"type": "string"}]}, {"type": "string", "format": "date-time"},
                    {"type": "string", "minLength": 1}, {"type": "timestamp"}):
            with self.subTest(schema=bad), self.assertRaises(SchemaError):
                errors(bad, "x")
        self.assertEqual(errors({"type": "string", "description": "d", "default": "x", "x-anything": 1}, "y"), [])


class StrictObjects(unittest.TestCase):
    schema = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}

    def test_undocumented_field_fails_in_strict_mode(self):
        out = errors(self.schema, {"key": "TKT-1", "project_id": 3})
        self.assertEqual(out, ["$.project_id: undocumented field (strict mode: add it to the spec, or stop sending it)"])

    def test_undocumented_field_passes_in_lax_mode(self):
        self.assertEqual(errors(self.schema, {"key": "TKT-1", "project_id": 3}, strict=False), [])

    def test_additional_properties(self):
        closed = {**self.schema, "additionalProperties": False}
        self.assertEqual(len(errors(closed, {"key": "x", "y": 1}, strict=False)), 1, "false fails even in lax mode")
        opened = {**self.schema, "additionalProperties": True}
        self.assertEqual(errors(opened, {"key": "x", "y": 1}), [])
        typed_map = {"type": "object", "properties": {}, "additionalProperties": {"type": "integer", "minimum": 0}}
        self.assertEqual(errors(typed_map, {"backlog": 3, "done": 0}), [])
        self.assertEqual(errors(typed_map, {"backlog": -1}), ["$.backlog: -1 is below minimum 0"])

    def test_unstable_subtree_is_not_checked(self):
        schema = {"type": "object", "properties": {"ui": {"type": "object", "properties": {}, "x-unstable": True}}}
        self.assertEqual(errors(schema, {"ui": {"anything": [1, 2], "goes": None}}), [])
        self.assertEqual(errors(schema, {"ui": "not even an object"}), [])


class AgainstTheSpec(unittest.TestCase):
    """Hand-made responses against the real v1 schemas."""

    @classmethod
    def setUpClass(cls):
        cls.spec = od.load(od.SPEC_PATH)
        cls.v = Validator(cls.spec)

    def schema(self, name):
        return {"$ref": REF + name}

    def ticket(self):
        who = {"principal": "local", "agent": "kenji"}
        return {"key": "TKT-12", "project": "TKT", "number": 12, "title": "Contract tests", "description": "",
                "status": "in_progress", "status_label": "In progress", "status_kind": "active",
                "status_since": "2026-11-12T10:00:00Z", "type": "story", "priority": "high", "assignee": None,
                "labels": ["api"], "parent": None, "children": [], "blocked_by": ["TKT-77"], "blocks": [],
                "blocked": False, "release": None, "position": 1.5, "comment_count": 0, "last_comment_at": None,
                "created_by": who, "created_at": "2026-11-10T18:56:59Z", "updated_at": "2026-11-12T10:00:00.250Z",
                "version": 3}

    def test_a_good_ticket(self):
        self.assertEqual(self.v.errors(self.schema("Ticket"), self.ticket()), [])
        page = {"items": [self.ticket()], "next_cursor": None}
        self.assertEqual(self.v.errors(self.schema("TicketPage"), page), [])

    def test_leaked_internal_ids_fail(self):
        t = self.ticket()
        t.update(id=455, project_id=3, parent_id=None)
        out = self.v.errors(self.schema("Ticket"), t)
        self.assertEqual(sorted(e.split(":")[0] for e in out), ["$.id", "$.parent_id", "$.project_id"])

    def test_wrong_shapes_fail(self):
        t = self.ticket()
        t["created_by"] = "kenji"  # the legacy flat actor string
        t["labels"] = "api,ui"  # the legacy comma string
        t["created_at"] = "2026-11-10 18:56:59"  # not RFC 3339 with Z
        del t["version"]
        out = self.v.errors(self.schema("Ticket"), t)
        self.assertEqual(len(out), 4, out)

    def test_attribution_is_closed(self):
        self.assertEqual(len(self.v.errors(self.schema("Attribution"), {"principal": None, "agent": None, "x": 1},
                                           )), 1)

    def test_meta_ui_is_free(self):
        meta = {"api_version": "1.0", "server_version": "0.3.0", "build": "abc", "types": ["story"],
                "priorities": ["high"], "status_kinds": ["active"], "scopes": ["read", "write", "admin"],
                "ui": {"photos": "whatever the UI needs", "new_thing": True}}
        self.assertEqual(self.v.errors(self.schema("Meta"), meta), [])
        meta["scopes"].append("owner")  # a closed enum
        self.assertEqual(len(self.v.errors(self.schema("Meta"), meta)), 1)

    def test_event_envelope(self):
        event = {"id": "3f9a01c2.48213", "type": "ticket.moved", "occurred_at": "2026-11-10T19:02:11Z",
                 "project": "TKT", "subject": {"type": "ticket", "key": "TKT-12"},
                 "actor": {"principal": "ci-nightly", "agent": "backend-developer"}, "request_id": "8f3a1c2e",
                 "data": {"from": "in_progress", "to": "in_review",
                          "ticket": {"key": "TKT-12", "title": "...", "status": "in_review", "type": "story",
                                     "priority": "high", "assignee": "backend-developer"}}}
        self.assertEqual(self.v.errors(self.schema("Event"), event), [])
        event["data"]["sneaky"] = 1
        event["id"] = "48213"
        self.assertEqual(len(self.v.errors(self.schema("Event"), event)), 2)


class Headers(email.message.Message):
    """Case-insensitive headers, like http.client's HTTPMessage."""

    def __init__(self, **values):
        super().__init__()
        for k, v in values.items():
            self[k.replace("_", "-")] = v


class Responses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.spec = od.load(od.SPEC_PATH)
        cls.check = ResponseChecker(cls.spec)

    def error(self, code, request_id="r1", **extra):
        return json.dumps({"error": {"code": code, "message": "m", "request_id": request_id, **extra}}).encode()

    def h(self, **extra):
        return Headers(**{"API-Version": "1.0", "Request-Id": "r1", "Content-Type": "application/json", **extra})

    def test_good_versions(self):
        body = json.dumps({"versions": ["v1"]}).encode()
        self.assertEqual(self.check.errors("GET", "/api", 200, self.h(), body), [])

    def test_missing_always_headers(self):
        body = json.dumps({"versions": ["v1"]}).encode()
        out = self.check.errors("GET", "/api", 200, Headers(Content_Type="application/json"), body)
        self.assertEqual(out, ["header API-Version is missing", "header Request-Id is missing"])

    def test_bad_header_value(self):
        body = json.dumps({"versions": ["v1"]}).encode()
        out = self.check.errors("GET", "/api", 200, self.h(**{"API-Version": "v1"}), body)
        self.assertEqual(len(out), 1)
        self.assertIn("API-Version", out[0])

    def test_undocumented_status(self):
        out = self.check.errors("GET", "/api/v1/meta", 404, self.h(), self.error("not_found"))
        self.assertIn("status 404 is not documented", out[0])

    def test_created_needs_location(self):
        tpl = "/api/v1/workflows"
        wf = {"id": 2, "name": "W", "description": "", "statuses": [], "visibility": "all", "builtin": False,
              "used_by": [], "projects": [], "usage": {}, "created_at": "2026-11-12T10:00:00Z",
              "updated_at": "2026-11-12T10:00:00Z", "version": 1}
        raw = json.dumps(wf).encode()
        self.assertEqual(self.check.errors("POST", tpl, 201, self.h(), raw), ["header Location is missing"])
        self.assertEqual(self.check.errors("POST", tpl, 201, self.h(Location="/api/v1/workflows/2"), raw), [])
        self.assertEqual(len(self.check.errors("POST", tpl, 201, self.h(Location="/workflows/2"), raw)), 1)

    def test_no_content(self):
        tpl = "/api/v1/tickets/{key}"
        self.assertEqual(self.check.errors("DELETE", tpl, 204, self.h(), b""), [])
        self.assertIn("expected no body", self.check.errors("DELETE", tpl, 204, self.h(), b"{}")[0])

    def test_error_envelope_and_codes(self):
        tpl = "/api/v1/tickets/{key}"
        self.assertEqual(self.check.errors("GET", tpl, 404, self.h(), self.error("not_found")), [])
        out = self.check.errors("GET", tpl, 404, self.h(), self.error("missing"))
        self.assertTrue(any("x-error-codes[404]" in e for e in out), out)
        out = self.check.errors("GET", tpl, 404, self.h(), self.error("not_found", request_id="other"))
        self.assertEqual(out, ["error.request_id 'other' != Request-Id header 'r1'"])
        legacy = json.dumps({"error": "ticket not found"}).encode()  # the legacy envelope
        self.assertTrue(self.check.errors("GET", tpl, 404, self.h(), legacy))
        out = self.check.errors("GET", tpl, 404, self.h(), self.error("not_found", debug="trace"))
        self.assertIn("undocumented field", out[0])

    def test_unauthenticated_needs_www_authenticate(self):
        tpl = "/api/v1/projects"
        out = self.check.errors("GET", tpl, 401, self.h(), self.error("unauthenticated"))
        self.assertEqual(out, ["header WWW-Authenticate is missing"])
        self.assertEqual(self.check.errors("GET", tpl, 401, self.h(**{"WWW-Authenticate": "Bearer"}),
                                           self.error("unauthenticated")), [])

    def test_method_not_allowed_on_any_path(self):
        tpl = "/api/v1/meta"
        good = self.h(Allow="GET")
        self.assertEqual(self.check.errors("DELETE", tpl, 405, good, self.error("method_not_allowed")), [])
        self.assertEqual(self.check.errors("DELETE", tpl, 405, self.h(), self.error("method_not_allowed")),
                         ["header Allow is missing"])
        self.assertIn("only 405 fits", self.check.errors("DELETE", tpl, 200, good, b"{}")[0])

    def test_not_json(self):
        out = self.check.errors("GET", "/api", 200, self.h(**{"Content-Type": "text/html"}), b"<html>")
        self.assertEqual(len(out), 2, out)

    def test_deprecated_operation_needs_the_header(self):
        spec = copy.deepcopy(self.spec)
        spec["paths"]["/api"]["get"]["deprecated"] = True
        body = json.dumps({"versions": ["v1"]}).encode()
        check = ResponseChecker(spec)
        self.assertEqual(check.errors("GET", "/api", 200, self.h(), body),
                         ["deprecated operation without a Deprecation header"])
        self.assertEqual(check.errors("GET", "/api", 200, self.h(Deprecation="@1767225600"), body), [])


if __name__ == "__main__":
    unittest.main()
