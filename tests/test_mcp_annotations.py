"""TKT-292: every MCP tool carries the four annotation hints, as explicit booleans that match its handler.

A directory check of the public repository reported 18/18 tools without annotations. Hosts use the hints to tell
a read from a write and to warn before a delete, so a wrong hint is worse than none: the tests below derive what
they can from the handlers themselves (the HTTP method each one sends) instead of repeating the table.
"""
import importlib.util
import json
import re
import subprocess
import unittest

from harness import PYTHON, ROOT, clean_env

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

# Arguments that get each handler as far as its first request.
ARGS = {
    "list_projects": {}, "create_project": {"key": "AN", "name": "Annotations"}, "get_board": {"project": "AN"},
    "list_tickets": {"project": "AN"}, "get_ticket": {"key": "AN-1"},
    "create_ticket": {"project": "AN", "title": "t"}, "update_ticket": {"key": "AN-1", "title": "t"},
    "move_ticket": {"key": "AN-1", "status": "done"}, "add_comment": {"key": "AN-1", "body": "b"},
    "release": {"project": "AN"}, "recent_activity": {}, "watch_events": {},
    "delete_ticket": {"key": "AN-1"}, "list_comments": {"key": "AN-1"}, "list_releases": {"project": "AN"},
    "update_project": {"key": "AN", "name": "n"}, "rename_label": {"project": "AN", "from": "a", "to": "b"},
    "delete_release": {"project": "AN", "name": "v1"},
}


class Sent(Exception):
    """Raised by the fake `http` once the handler's first request is recorded."""


def load_mcp(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "mcp_server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ToolAnnotations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mcp = load_mcp("lesto_mcp_for_annotations")
        cls.tools = {t["name"]: t for t in cls.mcp.TOOLS}

    def first_method(self, name):
        """The HTTP method of the first request the tool's handler sends (nothing leaves the process)."""
        sent = []

        def fake_http(method, path, body=None):
            sent.append(method)
            raise Sent

        real, self.mcp.http = self.mcp.http, fake_http
        try:
            with self.assertRaises(Sent):
                self.mcp.call(name, dict(ARGS[name]))
        finally:
            self.mcp.http = real
        return sent[0]

    def test_every_tool_has_the_four_hints_as_booleans(self):
        self.assertGreaterEqual(len(self.tools), 18)
        for name, tool in self.tools.items():
            with self.subTest(tool=name):
                ann = tool.get("annotations")
                self.assertIsInstance(ann, dict, "the hints live in an `annotations` object (MCP spec)")
                self.assertEqual(sorted(ann), sorted(HINTS))
                for hint in HINTS:
                    self.assertIs(type(ann[hint]), bool, f"{hint} must be true or false, not {ann[hint]!r}")
                for hint in HINTS:
                    self.assertNotIn(hint, tool, f"{hint} belongs inside annotations")

    def test_the_v1_tools_and_the_hint_table_cover_exactly_the_tools(self):
        self.assertEqual(sorted(self.mcp.TOOL_HINTS), sorted(self.tools))
        for name in self.mcp.V1_TOOLS:
            self.assertIn(name, self.tools)
        self.assertEqual(sorted(ARGS), sorted(self.tools), "a new tool needs arguments in this test's ARGS")

    def test_a_read_only_tool_is_never_destructive_and_always_idempotent(self):
        for name, tool in self.tools.items():
            ann = tool["annotations"]
            if ann["readOnlyHint"]:
                with self.subTest(tool=name):
                    self.assertFalse(ann["destructiveHint"])
                    self.assertTrue(ann["idempotentHint"])

    def test_read_only_is_exactly_the_tools_whose_handler_sends_get(self):
        for name, tool in self.tools.items():
            with self.subTest(tool=name):
                method = self.first_method(name)
                self.assertEqual(tool["annotations"]["readOnlyHint"], method == "GET",
                                 f"{name} sends {method}")

    def test_a_tool_that_sends_delete_is_destructive(self):
        deleting = [name for name in self.tools if self.first_method(name) == "DELETE"]
        self.assertEqual(sorted(deleting), ["delete_release", "delete_ticket"])
        for name in self.tools:
            if name.startswith("delete_"):
                with self.subTest(tool=name):
                    self.assertTrue(self.tools[name]["annotations"]["destructiveHint"])

    def test_tools_that_add_something_on_every_call_are_not_idempotent(self):
        for name in ("create_ticket", "add_comment", "update_ticket", "move_ticket", "release", "rename_label"):
            with self.subTest(tool=name):
                self.assertFalse(self.tools[name]["annotations"]["idempotentHint"])

    def test_no_tool_reaches_beyond_the_board(self):
        for name, tool in self.tools.items():
            with self.subTest(tool=name):
                self.assertFalse(tool["annotations"]["openWorldHint"])

    def test_a_tool_without_hints_stops_the_server_at_start(self):
        src = (ROOT / "mcp_server.py").read_text(encoding="utf-8")
        self.assertIn('TOOL_HINTS[_tool["name"]]', src, "a missing entry must fail (KeyError), not default")
        self.assertNotIn("TOOL_HINTS.get(", src)


class ToolAnnotationsOnTheWire(unittest.TestCase):
    def test_tools_list_sends_the_annotations(self):
        """What a host sees: no board is needed for tools/list."""
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        out = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")],
                             input="".join(json.dumps(m) + "\n" for m in msgs),
                             env=clean_env(LESTO_URL="http://127.0.0.1:9"), capture_output=True, text=True,
                             timeout=30).stdout
        replies = {r["id"]: r for r in map(json.loads, out.splitlines())}
        tools = replies[2]["result"]["tools"]
        self.assertGreaterEqual(len(tools), 18)
        for tool in tools:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(sorted(tool["annotations"]), sorted(HINTS))
                self.assertTrue(all(type(v) is bool for v in tool["annotations"].values()))
        by_name = {t["name"]: t["annotations"] for t in tools}
        self.assertEqual(by_name["get_board"], {"readOnlyHint": True, "destructiveHint": False,
                                                "idempotentHint": True, "openWorldHint": False})
        self.assertEqual(by_name["delete_ticket"], {"readOnlyHint": False, "destructiveHint": True,
                                                    "idempotentHint": True, "openWorldHint": False})


class ToolAnnotationsInTheGuide(unittest.TestCase):
    def test_the_guide_table_matches_the_code(self):
        mcp = load_mcp("lesto_mcp_for_annotation_docs")
        guide = (ROOT / "docs" / "mcp.md").read_text(encoding="utf-8")
        start = guide.index("\n## Tool annotations\n")
        section = guide[start:guide.index("\n## ", start + 1)]
        rows = re.findall(r"^\| `([a-z_]+)` \| (\S+) \| (\S+) \| (\S+) \|$", section, re.M)
        self.assertEqual(sorted(r[0] for r in rows), sorted(t["name"] for t in mcp.TOOLS))
        for name, *cells in rows:
            with self.subTest(tool=name):
                self.assertEqual(tuple(c.strip("*") == "yes" for c in cells), mcp.TOOL_HINTS[name])
                self.assertTrue(all(c.strip("*") in ("yes", "no") for c in cells))
        for hint in HINTS:
            self.assertIn(f"`{hint}`", section)


if __name__ == "__main__":
    unittest.main()
