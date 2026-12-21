"""The v1 breaking-change rules (ADR-0009 §13, A.6; TKT-108), one breaking and one additive fixture per rule,
plus bin/api-baseline. No server: tests/openapi_diff.py compares two documents.

Each case mutates a small fixture spec (fixture_spec below) and checks how diff_specs classifies the change.
The gate itself, docs/api/openapi-v1.json against its frozen baseline, is in test_api_contract.py.
"""
import copy
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import openapi_diff as od
from harness import PYTHON, ROOT, assert_safe

REF = "#/components/schemas/"


def obj(props, required=(), **extra):
    return {"type": "object", "properties": props, "required": list(required), **extra}


def json_content(ref):
    return {"application/json": {"schema": {"$ref": REF + ref}}}


def fixture_spec():
    """A tiny v1-shaped document using every construct the rules look at."""
    return {
        "openapi": "3.1.0",
        "info": {"title": "Fixture", "version": "1.0", "description": "A fixture."},
        "paths": {
            "/api/v1/things": {
                "get": {
                    "operationId": "listThings", "x-scope": "read", "description": "List.",
                    "parameters": [
                        {"$ref": "#/components/parameters/limit"},
                        {"name": "sort", "in": "query", "required": False,
                         "schema": {"type": "string", "enum": ["name", "-name"], "default": "name"}},
                        {"name": "q", "in": "query", "required": False, "schema": {"type": "string"}},
                    ],
                    "responses": {
                        "200": {"description": "A page.",
                                "headers": {"Request-Id": {"$ref": "#/components/headers/Request-Id"}},
                                "content": json_content("ThingPage")},
                        "400": {"$ref": "#/components/responses/BadRequest"},
                    },
                    "x-error-codes": {"400": ["unknown_parameter", "validation_failed"]},
                },
                "post": {
                    "operationId": "createThing", "x-scope": "write", "x-admin-fields": ["path"],
                    "requestBody": {"required": True, "content": json_content("ThingCreate")},
                    "responses": {
                        "201": {"description": "Created.",
                                "headers": {"Location": {"schema": {"type": "string", "pattern": "^/api/v1/"}}},
                                "content": json_content("Thing")},
                        "400": {"$ref": "#/components/responses/BadRequest"},
                        "409": {"$ref": "#/components/responses/Conflict"},
                    },
                    "x-error-codes": {"400": ["validation_failed"], "409": ["already_exists"]},
                },
            },
            "/api/v1/things/{id}": {
                "delete": {
                    "operationId": "deleteThing", "x-scope": "write",
                    "parameters": [{"name": "id", "in": "path", "required": True,
                                    "schema": {"type": "integer", "minimum": 1}}],
                    "responses": {"204": {"description": "Gone."}},
                },
                "patch": {
                    "operationId": "touchThing", "x-scope": "write",
                    "requestBody": {"required": False, "content": json_content("ThingCreate")},
                    "responses": {"200": {"description": "Ok.", "content": json_content("Thing")}},
                },
            },
            "/api/v1/events": {
                "get": {"operationId": "listEvents", "x-scope": "read",
                        "responses": {"200": {"description": "Events.", "content": json_content("Event")}}},
            },
        },
        "components": {
            "parameters": {"limit": {"name": "limit", "in": "query", "required": False,
                                     "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}}},
            "headers": {"Request-Id": {"schema": {"type": "string"}}},
            "responses": {
                "BadRequest": {"description": "Bad.", "content": json_content("Error"),
                               "x-error-codes": ["unknown_parameter", "validation_failed"]},
                "Conflict": {"description": "Conflict.", "content": json_content("Error"),
                             "x-error-codes": ["already_exists", "conflict"]},
            },
            "schemas": {
                "Thing": obj({
                    "name": {"type": "string", "maxLength": 100},
                    "description": {"type": "string", "description": "A property named description."},
                    "kind": {"type": "string", "enum": ["a", "b"], "x-open-enum": True},
                    "state": {"type": "string", "enum": ["on", "off"]},
                    "owner": {"type": ["string", "null"]},
                    "count": {"type": "integer", "minimum": 0},
                    "code": {"type": "string", "pattern": "^[A-Z]+$"},
                    "tags": {"type": "array", "items": {"type": "string", "maxLength": 64}},
                    "counts": {"type": "object", "properties": {},
                               "additionalProperties": {"type": "integer", "maximum": 1000}},
                    "ui": {**obj({"photo": {"type": "string"}}), "x-unstable": True},
                }, required=("name", "kind", "state", "owner", "count")),
                "ThingCreate": obj({
                    "name": {"type": "string", "maxLength": 100},
                    "note": {"type": "string"},
                    "size": {"type": "integer", "maximum": 10},
                    "color": {"type": "string", "enum": ["red", "blue"], "default": "red"},
                    "path": {"type": "string"},
                }, required=("name",)),
                "ThingPage": obj({"items": {"type": "array", "items": {"$ref": REF + "Thing"}},
                                  "next_cursor": {"type": ["string", "null"]}}, required=("items", "next_cursor")),
                "Error": obj({"error": obj({"code": {"$ref": REF + "ErrorCode"},
                                            "message": {"type": "string"}}, required=("code", "message"))},
                             required=("error",)),
                "ErrorCode": {"type": "string", "enum": ["unknown_parameter", "validation_failed", "already_exists",
                                                         "conflict"], "x-open-enum": True},
                "Event": {**obj({"type": {"$ref": REF + "EventType"}}, required=("type",)),
                          "x-event-types": {"thing.created": {"subject": "thing", "subject_key": "id",
                                                             "data": ["thing"]},
                                            "thing.moved": {"subject": "thing", "subject_key": "id",
                                                           "data": ["thing", "from", "to"]}}},
                "EventType": {"type": "string", "enum": ["thing.created", "thing.moved"], "x-open-enum": True},
            },
        },
    }


def base():
    return fixture_spec()


class DiffRules(unittest.TestCase):
    """assertBreaks / assertAdditive mutate a copy of the fixture (the "new" spec); `before` mutates the
    baseline instead, for rules that need a different starting point."""

    def diff(self, change, before=None):
        old, new = base(), base()
        if before:
            before(old)
            before(new)
        change(new)
        return od.diff_specs(old, new)

    def assertBreaks(self, change, needle, before=None):
        changes = self.diff(change, before)
        hits = [c for c in od.breaking(changes) if needle in f"{c.where}: {c.what}"]
        self.assertTrue(hits, f"expected a breaking change matching {needle!r}, got:\n{od.format_changes(changes)}")

    def assertAdditive(self, change, needle, before=None):
        changes = self.diff(change, before)
        self.assertEqual(od.breaking(changes), [], f"expected no breaking change:\n{od.format_changes(changes)}")
        if needle is not None:
            self.assertTrue([c for c in changes if needle in f"{c.where}: {c.what}"],
                            f"expected an additive change matching {needle!r}, got:\n{od.format_changes(changes)}")

    @staticmethod
    def S(spec, name):
        return spec["components"]["schemas"][name]

    @staticmethod
    def op(spec, method, path="/api/v1/things"):
        return spec["paths"][path][method]

    # --- sanity
    def test_identical_documents_have_no_changes(self):
        self.assertEqual(od.diff_specs(base(), base()), [])

    def test_text_only_edits_are_not_contract(self):
        def edit(s):
            s["info"]["description"] = "Reworded."
            self.op(s, "get")["description"] = "Reworded."
            self.S(s, "Thing")["properties"]["description"]["description"] = "Reworded."
        self.assertEqual(self.diff(edit), [])
        new = base()
        edit(new)
        self.assertEqual(od.normalise(base()), od.normalise(new))
        # a property *named* description is a schema, not text: dropping it still counts
        del new["components"]["schemas"]["Thing"]["properties"]["description"]
        self.assertNotEqual(od.normalise(base()), od.normalise(new))

    # --- operations
    def test_removed_operation(self):
        self.assertBreaks(lambda s: s["paths"]["/api/v1/things/{id}"].pop("delete"), "operation removed")
        self.assertBreaks(lambda s: s["paths"].pop("/api/v1/things/{id}"), "DELETE /api/v1/things/{id}")

    def test_added_operation(self):
        self.assertAdditive(lambda s: s["paths"]["/api/v1/things/{id}"].update(
            get={"operationId": "getThing", "x-scope": "read", "responses": {"200": {"description": "x"}}}),
            "operation added")

    def test_higher_scope(self):
        self.assertBreaks(lambda s: self.op(s, "post").update({"x-scope": "admin"}), "higher scope")
        self.assertAdditive(lambda s: self.op(s, "post").update({"x-scope": "read"}), "lower scope")

    def test_admin_field(self):
        self.assertBreaks(lambda s: self.op(s, "post")["x-admin-fields"].append("note"), "`note` now needs admin")
        self.assertAdditive(lambda s: self.op(s, "post")["x-admin-fields"].clear(), None)

    def test_unstable_operation(self):
        self.assertBreaks(lambda s: self.op(s, "get").update({"x-unstable": True}), "marked x-unstable")
        # an operation that was already unstable may change or go
        mark = lambda s: self.op(s, "delete", "/api/v1/things/{id}").update({"x-unstable": True})  # noqa: E731
        self.assertAdditive(lambda s: s["paths"]["/api/v1/things/{id}"].pop("delete"), None, before=mark)

    # --- parameters
    def test_removed_parameter(self):
        self.assertBreaks(lambda s: self.op(s, "get")["parameters"].pop(1), "parameter `sort`: parameter removed")
        self.assertAdditive(lambda s: self.op(s, "get")["parameters"].append(
            {"name": "label", "in": "query", "required": False, "schema": {"type": "string"}}),
            "optional parameter added")

    def test_parameter_optional_to_required(self):
        self.assertBreaks(lambda s: self.op(s, "get")["parameters"][2].update(required=True), "optional -> required")
        self.assertBreaks(lambda s: self.op(s, "get")["parameters"].append(
            {"name": "must", "in": "query", "required": True, "schema": {"type": "string"}}), "new required parameter")
        self.assertAdditive(lambda s: self.op(s, "get")["parameters"][2].update(required=False), None)

    # --- request bodies
    def test_request_body_optional_to_required(self):
        patch = lambda s: self.op(s, "patch", "/api/v1/things/{id}")["requestBody"]  # noqa: E731
        self.assertBreaks(lambda s: patch(s).update(required=True), "request body: optional -> required")
        self.assertBreaks(lambda s: self.op(s, "patch", "/api/v1/things/{id}").pop("requestBody"),
                          "request body removed")
        self.assertAdditive(lambda s: self.op(s, "delete", "/api/v1/things/{id}").update(
            requestBody={"required": False, "content": json_content("ThingCreate")}), "request body added")

    def test_body_field_optional_to_required(self):
        self.assertBreaks(lambda s: self.S(s, "ThingCreate")["required"].append("note"), ".note: optional -> required")
        self.assertAdditive(lambda s: self.S(s, "ThingCreate")["required"].remove("name"), "required -> optional")

    def test_removed_body_field(self):
        self.assertBreaks(lambda s: self.S(s, "ThingCreate")["properties"].pop("note"), ".note: field removed")
        self.assertAdditive(lambda s: self.S(s, "ThingCreate")["properties"].update(extra={"type": "string"}),
                            ".extra: field added")

    def test_request_type_change(self):
        note = lambda s: self.S(s, "ThingCreate")["properties"]["note"]  # noqa: E731
        self.assertBreaks(lambda s: note(s).update(type="integer"), "no longer accepts string")
        self.assertAdditive(lambda s: note(s).update(type=["string", "null"]), "now also accepts null")
        limit = lambda s: s["components"]["parameters"]["limit"]["schema"]  # noqa: E731
        self.assertAdditive(lambda s: limit(s).update(type="number"), None)  # integer input still accepted
        self.assertBreaks(lambda s: limit(s).update(type="string"), "no longer accepts integer")

    def test_request_enum(self):
        color = lambda s: self.S(s, "ThingCreate")["properties"]["color"]  # noqa: E731
        self.assertBreaks(lambda s: color(s)["enum"].remove("blue"), "enum value 'blue' removed")
        self.assertAdditive(lambda s: color(s)["enum"].append("green"), "added")  # input enums may grow
        self.assertBreaks(lambda s: self.S(s, "ThingCreate")["properties"]["note"].update(enum=["x"]),
                          "restricted to")

    # --- responses
    def test_removed_response_field(self):
        self.assertBreaks(lambda s: self.S(s, "Thing")["properties"].pop("count"), ".count: field removed")
        self.assertAdditive(lambda s: self.S(s, "Thing")["properties"].update(extra={"type": "string"}),
                            "(Thing).extra: field added")

    def test_response_field_no_longer_required(self):
        self.assertBreaks(lambda s: self.S(s, "Thing")["required"].remove("owner"), "no longer required")
        self.assertAdditive(lambda s: self.S(s, "Thing")["required"].append("code"), None)

    def test_response_type_change(self):
        props = lambda s: self.S(s, "Thing")["properties"]  # noqa: E731
        self.assertBreaks(lambda s: props(s)["count"].update(type="string"), "may now be string")
        self.assertBreaks(lambda s: props(s)["name"].update(type=["string", "null"]), "may now be null")
        self.assertBreaks(lambda s: props(s)["count"].update(type="number"), "may now be number")
        self.assertBreaks(lambda s: props(s)["count"].pop("type"), "-> any")
        self.assertAdditive(lambda s: props(s)["owner"].update(type="string"), None)  # narrower output

    def test_response_enum(self):
        props = lambda s: self.S(s, "Thing")["properties"]  # noqa: E731
        self.assertBreaks(lambda s: props(s)["state"]["enum"].remove("off"), "enum value 'off' removed")
        self.assertBreaks(lambda s: props(s)["state"]["enum"].append("dim"), "closed enum gained")
        self.assertBreaks(lambda s: props(s)["state"].update({"x-open-enum": True}), "closed enum made open")
        self.assertAdditive(lambda s: props(s)["kind"]["enum"].append("c"), "enum value(s) ['c'] added")
        # an open enum still may not lose a value: error codes and event types are open (§13)
        self.assertBreaks(lambda s: props(s)["kind"]["enum"].remove("b"), "enum value 'b' removed")
        self.assertBreaks(lambda s: self.S(s, "ErrorCode")["enum"].remove("conflict"), "'conflict' removed")
        self.assertAdditive(lambda s: self.S(s, "ErrorCode")["enum"].append("gone"), "added")

    def test_removed_status(self):
        self.assertBreaks(lambda s: self.op(s, "post")["responses"].pop("409"), "-> 409: response status removed")
        self.assertAdditive(lambda s: self.op(s, "post")["responses"].update(
            {"404": {"$ref": "#/components/responses/BadRequest"}}), "error status added")

    def test_changed_success_status(self):
        def to_200(s):
            r = self.op(s, "post")["responses"]
            r["200"] = r.pop("201")
        self.assertBreaks(to_200, "-> 201: response status removed")
        self.assertBreaks(to_200, "-> 200: new success status (was 201")
        self.assertBreaks(lambda s: self.op(s, "post")["responses"].update(
            {"200": {"description": "Existing.", "content": json_content("Thing")}}), "new success status")

    def test_removed_header(self):
        self.assertBreaks(lambda s: self.op(s, "post")["responses"]["201"]["headers"].pop("Location"),
                          "header Location removed")
        self.assertAdditive(lambda s: self.op(s, "post")["responses"]["201"]["headers"].update(
            {"Request-Id": {"$ref": "#/components/headers/Request-Id"}}), "header Request-Id added")

    def test_error_codes(self):
        self.assertBreaks(lambda s: self.op(s, "post")["x-error-codes"]["409"].remove("already_exists"),
                          "-> 409: error code `already_exists` removed")
        self.assertAdditive(lambda s: self.op(s, "post")["x-error-codes"]["409"].append("conflict"),
                            "error code `conflict` added")

    def test_error_code_moved_to_another_status(self):
        def move(s):
            codes = self.op(s, "post")["x-error-codes"]
            codes["409"].remove("already_exists")
            codes["400"].append("already_exists")
        self.assertBreaks(move, "-> 409: error code `already_exists` removed")

    def test_shared_response_codes(self):
        self.assertBreaks(lambda s: s["components"]["responses"]["Conflict"]["x-error-codes"].remove("conflict"),
                          "components.responses.Conflict: error code `conflict` removed")
        self.assertAdditive(lambda s: s["components"]["responses"]["Conflict"]["x-error-codes"].append("cycle"),
                            "error code `cycle` added")

    # --- limits
    def test_max_length(self):
        name = lambda s: self.S(s, "ThingCreate")["properties"]["name"]  # noqa: E731
        self.assertBreaks(lambda s: name(s).update(maxLength=50), "maxLength tightened: 100 -> 50")
        self.assertAdditive(lambda s: name(s).update(maxLength=200), "maxLength loosened: 100 -> 200")
        self.assertBreaks(lambda s: self.S(s, "ThingCreate")["properties"]["note"].update(maxLength=10),
                          "maxLength tightened: (none) -> 10")
        self.assertAdditive(lambda s: name(s).pop("maxLength"), "maxLength loosened")

    def test_maximum_and_minimum(self):
        limit = lambda s: s["components"]["parameters"]["limit"]["schema"]  # noqa: E731
        self.assertBreaks(lambda s: limit(s).update(maximum=100), "maximum tightened: 200 -> 100")
        self.assertAdditive(lambda s: limit(s).update(maximum=500), "maximum loosened: 200 -> 500")
        self.assertBreaks(lambda s: limit(s).update(minimum=10), "minimum tightened: 1 -> 10")
        self.assertAdditive(lambda s: limit(s).update(minimum=0), "minimum loosened")

    def test_pattern(self):
        code = lambda s: self.S(s, "Thing")["properties"]["code"]  # noqa: E731
        self.assertBreaks(lambda s: code(s).update(pattern="^[A-Z]{2}$"), "pattern")
        self.assertBreaks(lambda s: self.S(s, "ThingCreate")["properties"]["note"].update(pattern="^x"), "pattern")
        self.assertAdditive(lambda s: code(s).pop("pattern"), "pattern '^[A-Z]+$' removed")

    def test_array_items(self):
        tags = lambda s: self.S(s, "Thing")["properties"]["tags"]  # noqa: E731
        self.assertBreaks(lambda s: tags(s)["items"].update(maxLength=10), "tags[]: maxLength tightened")
        self.assertAdditive(lambda s: tags(s)["items"].update(maxLength=100), "tags[]: maxLength loosened")

    def test_map_values(self):
        counts = lambda s: self.S(s, "Thing")["properties"]["counts"]  # noqa: E731
        self.assertBreaks(lambda s: counts(s)["additionalProperties"].update(type="string"), "counts{*}")
        self.assertAdditive(lambda s: counts(s)["additionalProperties"].update(maximum=5000),
                            "counts{*}: maximum loosened")

    # --- defaults
    def test_changed_default(self):
        self.assertBreaks(lambda s: s["components"]["parameters"]["limit"]["schema"].update(default=20),
                          "default changed: 50 -> 20")
        self.assertBreaks(lambda s: self.op(s, "get")["parameters"][1]["schema"].update(default="-name"),
                          "default changed: 'name' -> '-name'")
        self.assertBreaks(lambda s: self.S(s, "ThingCreate")["properties"]["color"].pop("default"),
                          "default changed: 'red' -> '(none)'")
        self.assertAdditive(lambda s: self.op(s, "get")["parameters"][2]["schema"].update(default=""),
                            "default documented")

    # --- x-unstable
    def test_unstable_parts_are_skipped(self):
        ui = lambda s: self.S(s, "Thing")["properties"]["ui"]  # noqa: E731
        self.assertAdditive(lambda s: ui(s)["properties"].pop("photo"), None)
        self.assertAdditive(lambda s: ui(s).update(type="array"), None)
        self.assertAdditive(lambda s: self.S(s, "Thing")["properties"].pop("ui"), None)

    def test_marking_a_stable_part_unstable_is_breaking(self):
        self.assertBreaks(lambda s: self.S(s, "Thing")["properties"]["count"].update({"x-unstable": True}),
                          "marked x-unstable")
        self.assertAdditive(lambda s: self.S(s, "Thing")["properties"].update(
            beta={"type": "string", "x-unstable": True}), "beta: field added")

    # --- events
    def test_event_types(self):
        types = lambda s: self.S(s, "Event")["x-event-types"]  # noqa: E731
        self.assertBreaks(lambda s: types(s).pop("thing.moved"), "`thing.moved`: event type removed")
        self.assertBreaks(lambda s: types(s)["thing.moved"]["data"].remove("from"), "data field `from` removed")
        self.assertBreaks(lambda s: types(s)["thing.moved"].update(subject_key="KEY/id"), "subject_key changed")
        self.assertBreaks(lambda s: self.S(s, "EventType")["enum"].remove("thing.moved"), "'thing.moved' removed")

        def add(s):
            types(s)["thing.deleted"] = {"subject": "thing", "subject_key": "id", "data": ["thing"]}
            self.S(s, "EventType")["enum"].append("thing.deleted")
            types(s)["thing.moved"]["data"].append("reason")
        self.assertAdditive(add, "event type added")

    def test_version_going_backwards(self):
        self.assertBreaks(lambda s: s["info"].update(version="0.9"), "went backwards")
        self.assertAdditive(lambda s: s["info"].update(version="1.1"), None)


class RealSpec(unittest.TestCase):
    """The rules on the real document: it diffs clean against itself and a typical slip is caught."""

    @classmethod
    def setUpClass(cls):
        cls.spec = od.load(od.SPEC_PATH)

    def test_self_diff_is_empty(self):
        self.assertEqual(od.diff_specs(self.spec, copy.deepcopy(self.spec)), [])

    def test_renaming_a_ticket_field_is_caught(self):
        new = copy.deepcopy(self.spec)
        ticket = new["components"]["schemas"]["Ticket"]
        ticket["properties"]["name"] = ticket["properties"].pop("title")
        ticket["required"] = ["name" if r == "title" else r for r in ticket["required"]]
        found = [f"{c.where}: {c.what}" for c in od.breaking(od.diff_specs(self.spec, new))]
        self.assertTrue(any("(Ticket).title: field removed" in f for f in found), found)

    def test_lowering_the_page_size_is_caught(self):
        new = copy.deepcopy(self.spec)
        new["components"]["parameters"]["limit"]["schema"].update(default=25, maximum=100)
        whats = {c.what for c in od.breaking(od.diff_specs(self.spec, new))}
        self.assertIn("default changed: 50 -> 25", whats)
        self.assertIn("maximum tightened: 200 -> 100", whats)

    def test_message_points_to_the_policy(self):
        new = copy.deepcopy(self.spec)
        del new["paths"]["/api/v1/events"]
        msg = od.breaking_message(od.breaking(od.diff_specs(self.spec, new)))
        self.assertIn("GET /api/v1/events: operation removed", msg)
        self.assertIn("docs/api/deprecation-policy.md, section 8", msg)
        self.assertIn("bin/api-baseline --accept-breaking", msg)


class ApiBaselineCommand(unittest.TestCase):
    """bin/api-baseline on temp copies of the spec, baseline and changelog (never the committed files)."""
    SCRIPT = ROOT / "bin" / "api-baseline"

    def setUp(self):
        self.dir = assert_safe(tempfile.mkdtemp(prefix="api-baseline-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.spec, self.baseline, self.changelog = (self.dir / n for n in ("spec.json", "baseline.json", "CHANGELOG.md"))
        self.write(self.spec, base())
        self.write(self.baseline, base())
        shutil.copyfile(od.CHANGELOG_PATH, self.changelog)

    @staticmethod
    def write(path, spec):
        Path(path).write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")

    def run_tool(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LESTO_", "BATON_", "TICKETING_"))}
        return subprocess.run([PYTHON, str(self.SCRIPT), "--spec", str(self.spec), "--baseline", str(self.baseline),
                               "--changelog", str(self.changelog), "--today", "2026-11-12", *args],
                              capture_output=True, text=True, timeout=30, env=env)

    def mutate(self, change):
        spec = base()
        change(spec)
        self.write(self.spec, spec)
        return spec

    def test_up_to_date(self):
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("up to date", r.stdout)
        self.assertEqual(self.run_tool("--check").returncode, 0)

    def test_additive_change_is_recorded(self):
        self.mutate(lambda s: s["components"]["schemas"]["Thing"]["properties"].update(extra={"type": "string"}))
        self.assertEqual(self.run_tool("--check").returncode, 1, "--check reports an out-of-date baseline")
        before = self.changelog.read_text()
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("[additive]", r.stdout)
        self.assertEqual(self.baseline.read_bytes(), self.spec.read_bytes(), "the baseline is a byte copy")
        self.assertEqual(self.changelog.read_text(), before, "additive changes don't write the changelog")
        self.assertIn("info.version is still 1.0", r.stdout)
        self.assertEqual(self.run_tool("--check").returncode, 0)

    def test_text_only_change_is_copied_but_not_required(self):
        self.mutate(lambda s: s["info"].update(description="Reworded."))
        self.assertEqual(self.run_tool("--check").returncode, 0, "text alone doesn't make the baseline stale")
        r = self.run_tool()
        self.assertEqual(r.returncode, 0)
        self.assertIn("only descriptions changed", r.stdout)
        self.assertEqual(self.baseline.read_bytes(), self.spec.read_bytes())

    def test_breaking_change_is_refused(self):
        self.mutate(lambda s: s["components"]["schemas"]["Thing"]["properties"].pop("count"))
        before = self.baseline.read_bytes()
        r = self.run_tool()
        self.assertEqual(r.returncode, 1)
        self.assertIn("[breaking]", r.stdout)
        self.assertIn("refused", r.stderr)
        self.assertIn("deprecation-policy.md", r.stderr)
        self.assertEqual(self.baseline.read_bytes(), before)

    def test_accept_breaking_needs_a_reason(self):
        self.mutate(lambda s: s["components"]["schemas"]["Thing"]["properties"].pop("count"))
        before = self.baseline.read_bytes()
        r = self.run_tool("--accept-breaking", "  ")
        self.assertEqual(r.returncode, 2)
        self.assertIn("needs a reason", r.stderr)
        self.assertEqual(self.baseline.read_bytes(), before)

    def test_accept_breaking_records_the_reason(self):
        self.mutate(lambda s: s["components"]["schemas"]["Thing"]["properties"].pop("count"))
        r = self.run_tool("--accept-breaking", "preview: count was never served (TKT-999)")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.baseline.read_bytes(), self.spec.read_bytes())
        text = self.changelog.read_text()
        unreleased = text[text.index("## Unreleased"):text.index("<!--")]
        self.assertIn("### Breaking (accepted into the contract baseline)\n- 2026-11-12, api_version 1.0: "
                      "preview: count was never served (TKT-999) (bin/api-baseline). Breaks: ", unreleased)
        self.assertIn("(Thing).count: field removed", unreleased)
        # a second accepted break goes under the same heading
        self.mutate(lambda s: s["paths"].pop("/api/v1/events"))
        self.assertEqual(self.run_tool("--accept-breaking", "second").returncode, 0)
        text = self.changelog.read_text()
        self.assertEqual(text.count("### Breaking (accepted into the contract baseline)"), 1)
        self.assertIn("api_version 1.0: second (bin/api-baseline)", text)
        self.assertLess(text.index("api_version 1.0: preview"), text.index("api_version 1.0: second"))
        self.assertLess(text.index("api_version 1.0: second"), text.index("<!--"))

    def test_committed_baseline_is_current(self):
        """The real files: the same check bin/test makes in test_api_contract, through the command."""
        r = subprocess.run([PYTHON, str(self.SCRIPT), "--check"], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
