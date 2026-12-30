"""MCP stdio server and the `lesto` CLI (with its `baton` and `tk` aliases) against a throwaway server."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import PYTHON, ROOT, ServerTestCase, clean_env, free_port


class MCPTests(ServerTestCase):
    def mcp(self, *messages, url=None):
        """Send JSON-RPC lines; return responses keyed by id."""
        env = clean_env(LESTO_URL=url or self.srv.url, LESTO_ACTOR="mcp-test")
        stdin = "".join(json.dumps(m) + "\n" for m in messages)
        out = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input=stdin, env=env,
                             capture_output=True, text=True, timeout=30).stdout
        return {r["id"]: r for r in map(json.loads, out.splitlines())}

    def call(self, id_, name, **args):
        return {"jsonrpc": "2.0", "id": id_, "method": "tools/call", "params": {"name": name, "arguments": args}}

    def test_handshake_and_tools(self):
        r = self.mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                     {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                     {"jsonrpc": "2.0", "id": 3, "method": "ping"},
                     {"jsonrpc": "2.0", "id": 4, "method": "bogus"})
        self.assertEqual(sorted(r), [1, 2, 3, 4])  # notification gets no reply
        self.assertEqual(r[1]["result"]["serverInfo"]["name"], "lesto")
        self.assertIn("blocked", r[1]["result"]["instructions"], "TKT-188: other workflows' columns, e.g. blocked")
        names = {t["name"] for t in r[2]["result"]["tools"]}
        self.assertTrue({"create_ticket", "move_ticket", "get_board", "add_comment"} <= names)
        for t in r[2]["result"]["tools"]:
            self.assertEqual(t["inputSchema"]["type"], "object")
        self.assertEqual(r[4]["error"]["code"], -32601)

    def test_ticket_lifecycle(self):
        self.project("MC")
        r = self.mcp(self.call(1, "create_ticket", project="MC", title="from agent", priority="high"),
                     self.call(2, "move_ticket", key="MC-1", status="in_review", comment="ready"),
                     self.call(3, "get_board", project="MC"),
                     self.call(4, "add_comment", key="MC-1", body="note"),
                     self.call(5, "get_ticket", key="MC-1"),
                     self.call(6, "get_ticket", key="MC-99"))
        created = json.loads(r[1]["result"]["content"][0]["text"])
        self.assertEqual(created["key"], "MC-1")
        board = json.loads(r[3]["result"]["content"][0]["text"])
        review = next(c for c in board["columns"] if c["status"] == "in_review")
        self.assertEqual(review["tickets"][0]["key"], "MC-1")
        self.assertNotIn("description", review["tickets"][0])  # compact by default
        full = json.loads(r[5]["result"]["content"][0]["text"])
        self.assertEqual([c["body"] for c in full["comments"]], ["ready", "note"])
        self.assertEqual({h["actor"] for h in full["history"]}, {"mcp-test"})
        self.assertTrue(r[6]["result"]["isError"])
        r = self.mcp(self.call(1, "create_ticket", project="MC", title="dep"),
                     self.call(2, "update_ticket", key="MC-1", blocked_by=["MC-2"]),
                     self.call(3, "list_tickets", project="MC"))
        upd = json.loads(r[2]["result"]["content"][0]["text"])
        self.assertEqual((upd["blocked_by"], upd["blocked"]), (["MC-2"], True))
        self.assertNotIn("blocked_by", json.loads(r[3]["result"]["content"][0]["text"])[1])

    def test_actor_per_call(self):
        """TKT-33: agents share one MCP process; each call can name who made the change."""
        self.project("MA")
        r = self.mcp(self.call(1, "create_ticket", project="MA", title="t", actor="senior-developer-a"),
                     self.call(2, "move_ticket", key="MA-1", status="in_review", comment="ready", actor="senior-developer-a"),
                     self.call(3, "update_ticket", key="MA-1", priority="high", actor="  "),
                     self.call(4, "add_comment", key="MA-1", body="looks fine", actor="qa-engineer"),
                     self.call(5, "move_ticket", key="MA-1", status="done", actor="qa-engineer"),
                     self.call(6, "release", project="MA", actor="sre-engineer"),
                     self.call(7, "get_ticket", key="MA-1"),
                     {"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
        full = json.loads(r[7]["result"]["content"][0]["text"])
        by_field = [(h["field"], h["new"] if "new" in h else h.get("new_value"), h["actor"]) for h in full["history"]]
        actors = {f: a for f, _, a in by_field}
        self.assertEqual(actors["priority"], "mcp-test")  # blank actor falls back to BATON_ACTOR
        self.assertEqual([h["actor"] for h in full["history"] if h["field"] == "status"],
                         ["senior-developer-a", "qa-engineer", "sre-engineer"])
        self.assertEqual([(c["author"], c["body"]) for c in full["comments"]],
                         [("senior-developer-a", "ready"), ("qa-engineer", "looks fine")])
        tools = {t["name"]: t for t in r[8]["result"]["tools"]}
        for name in ("create_ticket", "update_ticket", "move_ticket", "add_comment", "release"):
            self.assertIn("actor", tools[name]["inputSchema"]["properties"], name)

    def test_get_board_summary_filter_limit(self):
        """TKT-13: big boards default to a summary instead of dumping every ticket."""
        self.project("BG")
        for i in range(45):
            self.ticket("BG", title=f"t{i}", status="in_progress" if i < 2 else "done" if i < 10 else "backlog")
        r = self.mcp(self.call(1, "get_board", project="BG"),
                     self.call(2, "get_board", project="BG", status=["done"], limit=3),
                     self.call(3, "get_board", project="BG", summary=False),
                     self.call(4, "get_board", project="BG", status="in_progress,backlog"))
        out = {i: json.loads(r[i]["result"]["content"][0]["text"]) for i in r}
        cols = {c["status"]: c for c in out[1]["columns"]}
        self.assertIn("note", out[1])
        self.assertEqual((cols["backlog"]["count"], cols["done"]["count"]), (35, 8))
        self.assertNotIn("tickets", cols["backlog"])
        self.assertEqual(len(cols["in_progress"]["tickets"]), 2)
        self.assertEqual([c["status"] for c in out[2]["columns"]], ["done"])
        self.assertEqual((len(out[2]["columns"][0]["tickets"]), out[2]["columns"][0]["more"]), (3, 5))
        self.assertEqual(sum(len(c["tickets"]) for c in out[3]["columns"]), 45)
        self.assertEqual([c["status"] for c in out[4]["columns"]], ["backlog", "in_progress"])
        self.assertEqual(len(out[4]["columns"][0]["tickets"]), 35)

    def test_release_tool(self):
        self.project("RL")
        self.ticket("RL", title="a", status="done"); self.ticket("RL", title="b", status="done")
        rel = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "release", "arguments": {
            "project": "RL", "name": "v1", "keys": ["RL-2"], "comment": "out"}}}
        r = self.mcp(rel,
                     self.call(2, "get_ticket", key="RL-2"), self.call(3, "list_tickets", project="RL", status="released"))
        self.assertEqual(json.loads(r[1]["result"]["content"][0]["text"])["tickets"], ["RL-2"])
        full = json.loads(r[2]["result"]["content"][0]["text"])
        self.assertEqual((full["release"], full["comments"][-1]["author"]), ("v1", "mcp-test"))
        self.assertEqual(json.loads(r[3]["result"]["content"][0]["text"])[0]["release"], "v1")

    def test_unreachable_server_is_a_tool_error(self):
        url = f"http://127.0.0.1:{free_port()}"
        r = self.mcp(self.call(1, "list_projects"), url=url)
        self.assertTrue(r[1]["result"]["isError"])
        text = r[1]["result"]["content"][0]["text"]
        self.assertIn(f"not reachable at {url}", text)  # TKT-177: the URL it tried, and the one setting for it
        self.assertIn("set LESTO_URL", text)


class WatchEventsTests(ServerTestCase):
    """TKT-157: the watch_events tool over GET /api/v1/events?after= (TKT-107)."""
    mcp, call = MCPTests.mcp, MCPTests.call

    def watch(self, **args):
        """One watch_events call in its own MCP process (as an agent's calls are, between turns): the result,
        or the error text when the tool failed."""
        res = self.mcp(self.call(1, "watch_events", **args))[1]["result"]
        text = res["content"][0]["text"]
        return text if res.get("isError") else json.loads(text)

    def drain(self, cursor, **filters):
        """Page with the cursor until has_more is false; every event seen, and the last cursor."""
        seen = []
        for _ in range(50):
            out = self.watch(after=cursor, **filters)
            self.assertIsInstance(out, dict, out)
            seen += out["events"]
            cursor = out["next_cursor"]
            if not out["has_more"]:
                return seen, cursor
        self.fail("watch_events never caught up")

    def move(self, key, status, actor="mcp-test", comment=None):
        body = {"status": status, "actor": actor, **({"comment": comment} if comment else {})}
        self.srv.ok("PATCH", f"/api/tickets/{key}", body)

    def test_no_after_returns_the_head_and_no_history(self):
        self.project("WA")
        self.ticket("WA", title="old news")
        head = self.srv.get("/api/v1/events?after=now")["next_cursor"]
        out = self.watch()
        self.assertEqual((out["events"], out["next_cursor"], out["has_more"]), ([], head, False))
        self.assertIn("next_cursor", out["note"])
        self.assertEqual(self.watch(after=head)["events"], [])  # caught up: nothing new yet

    def test_two_calls_return_each_event_exactly_once_with_paging(self):
        self.project("WB")
        start = self.watch()["next_cursor"]
        for i in range(5):
            self.ticket("WB", title=f"t{i}")
        self.move("WB-1", "in_review", actor="backend-developer", comment="PR up")
        first = self.watch(after=start, limit=3)  # a short page: more waiting
        self.assertEqual(len(first["events"]), 3)
        self.assertTrue(first["has_more"])
        self.assertIn("call again", first["note"])
        rest, cursor = self.drain(first["next_cursor"], limit=3)
        events = first["events"] + rest
        ids = [e["id"] for e in events]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual([e["type"] for e in events], ["ticket.created"] * 5 + ["ticket.moved", "comment.created"])
        direct = self.srv.get(f"/api/v1/events?after={start}&limit=200")["items"]
        self.assertEqual(ids, [e["id"] for e in direct])
        moved = events[5]
        self.assertEqual((moved["subject"], moved["actor"]), ("WB-1", "backend-developer"))
        self.assertEqual(moved["summary"], 'WB-1 "t0" moved backlog -> in_review')
        self.assertEqual(events[6]["summary"], 'comment on WB-1 "t0": PR up')
        self.assertEqual(set(events[0]), {"id", "type", "subject", "actor", "at", "summary"})
        # the next call from the kept cursor sees only what happened since
        self.move("WB-2", "in_progress")
        again, _ = self.drain(cursor)
        self.assertEqual([(e["type"], e["subject"]) for e in again], [("ticket.moved", "WB-2")])

    def test_a_filter_change_keeps_the_place(self):
        self.project("WC"); self.project("WD")
        start = self.watch()["next_cursor"]
        self.ticket("WC", title="c1"); self.ticket("WD", title="d1")
        only_c, cursor = self.drain(start, project="WC")
        self.assertEqual([e["subject"] for e in only_c], ["WC-1"])
        self.ticket("WC", title="c2"); self.ticket("WD", title="d2")
        only_d, _ = self.drain(cursor, project="WD")
        # WD-1 happened before the kept cursor, so it isn't replayed when the filter changes
        self.assertEqual([e["subject"] for e in only_d], ["WD-2"])

    def test_filters(self):
        self.project("WE")
        start = self.watch()["next_cursor"]
        self.ticket("WE", title="a"); self.ticket("WE", title="b")
        self.move("WE-1", "in_progress", actor="dev")
        self.srv.ok("POST", "/api/tickets/WE-1/comments", {"body": "x" * 400, "author": "qa"})
        self.move("WE-2", "in_review", actor="qa")
        by_type, _ = self.drain(start, type="ticket.moved")
        self.assertEqual([e["subject"] for e in by_type], ["WE-1", "WE-2"])
        by_types, _ = self.drain(start, type=["ticket.moved", "comment.created"])
        self.assertEqual(len(by_types), 3)
        by_subject, _ = self.drain(start, subject="we-1")  # a bare ticket key, comments included (E8)
        self.assertEqual([e["type"] for e in by_subject], ["ticket.created", "ticket.moved", "comment.created"])
        self.assertTrue(by_subject[2]["summary"].endswith("… (get_ticket for the full comment)"))
        self.assertLess(len(by_subject[2]["summary"]), 400)
        by_project_subject, _ = self.drain(start, subject="WE")
        self.assertEqual(by_project_subject, [])  # project subject: only project.* events, none since start
        by_actor, _ = self.drain(start, actor="qa")
        self.assertEqual([e["type"] for e in by_actor], ["comment.created", "ticket.moved"])
        combined, _ = self.drain(start, project="WE", type="ticket.moved", actor="qa")
        self.assertEqual([e["subject"] for e in combined], ["WE-2"])

    def test_expired_cursor_is_a_clear_tool_error(self):
        self.project("WF")
        head = self.watch()["next_cursor"]
        epoch, seq = head.split(".")
        other_epoch = format((int(epoch, 16) + 1) % 2 ** 32, "08x")
        for stale in (f"{other_epoch}.{seq}", f"{epoch}.{int(seq) + 1000}"):  # restored; past the head
            err = self.watch(after=stale)
            self.assertIsInstance(err, str)
            self.assertIn("cursor_expired", err)
            self.assertIn("without `after`", err)
        err = self.watch(after="yesterday")
        self.assertIn("omit `after`", err)
        self.assertNotIn("cursor_expired", err)

    def test_tool_listed_with_cursor_guidance(self):
        tools = {t["name"]: t for t in self.mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[1]["result"]["tools"]}
        self.assertIn("recent_activity", tools)  # stays for "what happened today"
        self.assertIn("since", tools["recent_activity"]["inputSchema"]["properties"])
        w = tools["watch_events"]
        self.assertEqual(set(w["inputSchema"]["properties"]), {"after", "project", "type", "subject", "actor", "limit"})
        self.assertIn("next_cursor", w["description"])
        self.assertIn("has_more", w["description"])


class AgentChoreToolsTests(ServerTestCase):
    """TKT-158: delete_ticket, list_comments, list_releases, update_project, rename_label over /api/v1."""
    mcp, call = MCPTests.mcp, MCPTests.call

    def tool(self, tool_, **args):
        """(ok, parsed result or the error text) of one tool call (`tool_`: update_project takes a `name`)."""
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_, "arguments": args}}
        res = self.mcp(msg)[1]["result"]
        text = res["content"][0]["text"]
        return (False, text) if res.get("isError") else (True, json.loads(text))

    def events(self, type_):
        return self.srv.get(f"/api/v1/events?type={type_}&limit=200")["items"]

    def test_tools_listed(self):
        tools = {t["name"]: t for t in self.mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[1]["result"]["tools"]}
        for name in ("delete_ticket", "update_project", "rename_label"):
            self.assertIn("actor", tools[name]["inputSchema"]["properties"], name)
        d = tools["delete_ticket"]["description"]
        self.assertIn("PERMANENTLY", d)
        self.assertIn("created by mistake", d)
        self.assertIn("move_ticket", d)
        self.assertEqual(set(tools["update_project"]["inputSchema"]["properties"]),
                         {"key", "name", "description", "archived", "actor"})   # no path: a person sets it
        self.assertIn("REMOVES", tools["rename_label"]["description"])
        self.assertEqual(tools["rename_label"]["inputSchema"]["required"], ["project", "from", "to"])
        self.assertEqual(set(tools["list_comments"]["inputSchema"]["properties"]), {"key", "after", "limit"})

    def test_delete_ticket(self):
        self.project("DT")
        self.ticket("DT", title="keep")
        self.ticket("DT", title="duplicate")
        ok, out = self.tool("delete_ticket", key="dt-2", actor="backend-developer")
        self.assertTrue(ok, out)
        self.assertEqual(out, {"ok": True, "deleted": "DT-2"})
        self.assertEqual(self.srv.request("GET", "/api/v1/tickets/DT-2")[0], 404)
        self.assertEqual(self.srv.request("GET", "/api/v1/tickets/DT-1")[0], 200)
        deleted = self.events("ticket.deleted")
        self.assertEqual([(e["subject"]["key"], e["actor"]["agent"]) for e in deleted], [("DT-2", "backend-developer")])
        ok, err = self.tool("delete_ticket", key="DT-2")
        self.assertFalse(ok)
        self.assertTrue(err.startswith("Error: not_found: "), err)

    def test_list_comments_pages_oldest_first(self):
        self.project("LC")
        self.ticket("LC", title="thread")
        long_body = "word " * 200
        for i, body in enumerate(["one", "two", "three", "four", long_body]):
            self.srv.ok("POST", "/api/tickets/LC-1/comments", {"body": body, "author": f"agent-{i}"})
        bodies, cursor, pages = [], None, 0
        while True:
            ok, out = self.tool("list_comments", key="LC-1", limit=2, **({"after": cursor} if cursor else {}))
            self.assertTrue(ok, out)
            pages += 1
            bodies += [c["body"] for c in out["comments"]]
            cursor = out["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(pages, 3)
        self.assertEqual(bodies, ["one", "two", "three", "four", long_body.strip()])   # full bodies, never clipped
        ok, out = self.tool("list_comments", key="LC-1")
        self.assertEqual((out["comments"][0]["author"], set(out["comments"][0])), ("agent-0", {"id", "author", "at", "body"}))
        ok, err = self.tool("list_comments", key="LC-99")
        self.assertTrue(err.startswith("Error: not_found: "), err)
        ok, err = self.tool("list_comments", key="LC-1", limit=500)
        self.assertTrue(err.startswith("Error: validation_failed: "), err)

    def test_list_releases_newest_first_with_keys(self):
        self.project("LR")
        for title in ("a", "b", "c"):
            self.ticket("LR", title=title, status="done")
        self.srv.ok("POST", "/api/projects/LR/release", {"name": "v1", "keys": ["LR-1", "LR-2"], "actor": "sre"})
        self.srv.ok("POST", "/api/projects/LR/release", {"name": "v2", "actor": "sre"})
        ok, out = self.tool("list_releases", project="LR")
        self.assertTrue(ok, out)
        self.assertEqual([(r["name"], sorted(r["tickets"]), r["ticket_count"]) for r in out["releases"]],
                         [("v2", ["LR-3"], 1), ("v1", ["LR-1", "LR-2"], 2)])
        self.assertEqual(out["releases"][0]["created_by"], "sre")
        self.assertFalse(out["more"])
        ok, out = self.tool("list_releases", project="LR", limit=1)
        self.assertEqual(([r["name"] for r in out["releases"]], out["more"]), (["v2"], True))
        ok, err = self.tool("list_releases", project="NOPE")
        self.assertTrue(err.startswith("Error: not_found: "), err)

    def test_update_project(self):
        self.project("UP", name="Old name")
        ok, out = self.tool("update_project", key="UP", name="New name", description="done and dusted",
                            actor="project-manager")
        self.assertTrue(ok, out)
        self.assertEqual((out["name"], out["description"], out["archived"]), ("New name", "done and dusted", False))
        ok, out = self.tool("update_project", key="UP", archived=True, path="/tmp/elsewhere")
        self.assertTrue(ok, out)
        self.assertTrue(out["archived"])
        p = self.srv.get("/api/v1/projects/UP")
        self.assertEqual((p["name"], p["archived"], p["path"]), ("New name", True, ""))   # path not sent
        self.assertEqual([e["actor"]["agent"] for e in self.events("project.updated")], ["project-manager", "mcp-test"])
        ok, out = self.tool("update_project", key="UP", archived=False)
        self.assertFalse(out["archived"])
        ok, err = self.tool("update_project", key="UP", name="  ")
        self.assertTrue(err.startswith("Error: validation_failed: name can't be empty"), err)

    def test_rename_label(self):
        self.project("RN")
        self.ticket("RN", title="a", labels=["api", "ui"])
        self.ticket("RN", title="b", labels=["api"])
        ok, out = self.tool("rename_label", project="RN", **{"from": "api", "to": "API"}, actor="backend-developer")
        self.assertTrue(ok, out)
        labels = {t["key"]: t["labels"] for t in self.srv.get("/api/v1/projects/RN/tickets")["items"]}
        self.assertEqual(labels, {"RN-1": ["API", "ui"], "RN-2": ["API"]})
        ok, out = self.tool("rename_label", project="RN", **{"from": "ui", "to": ""})
        self.assertTrue(ok, out)
        labels = {t["key"]: t["labels"] for t in self.srv.get("/api/v1/projects/RN/tickets")["items"]}
        self.assertEqual(labels, {"RN-1": ["API"], "RN-2": ["API"]})
        self.assertEqual([e["actor"]["agent"] for e in self.events("label.renamed")], ["backend-developer", "mcp-test"])
        ok, err = self.tool("rename_label", project="RN", **{"from": "", "to": "x"})
        self.assertTrue(err.startswith("Error: validation_failed: "), err)

    def test_delete_release(self):
        """TKT-181: only a release no ticket carries; the 409 tells the agent which tickets to move."""
        tools = {t["name"]: t for t in self.mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[1]["result"]["tools"]}
        d = tools["delete_release"]
        self.assertEqual(d["inputSchema"]["required"], ["project", "name"])
        self.assertIn("actor", d["inputSchema"]["properties"])
        self.assertIn("update_ticket", d["description"])
        self.project("DL")
        self.ticket("DL", title="a")
        self.srv.ok("PATCH", "/api/v1/tickets/DL-1", {"release": "team/old"})
        ok, err = self.tool("delete_release", project="dl", name="team/old")
        self.assertFalse(ok)
        self.assertTrue(err.startswith("Error: in_use: release 'team/old' is used by 1 ticket(s) (DL-1)"), err)
        self.srv.ok("PATCH", "/api/v1/tickets/DL-1", {"release": None})
        ok, out = self.tool("delete_release", project="dl", name="team/old", actor="backend-developer")
        self.assertTrue(ok, out)
        self.assertEqual(out, {"ok": True, "deleted": "team/old", "project": "DL"})
        self.assertEqual(self.srv.get("/api/v1/projects/DL/releases")["items"], [])
        self.assertEqual([(e["subject"]["key"], e["actor"]["agent"]) for e in self.events("release.deleted")],
                         [("DL/team/old", "backend-developer")])
        ok, err = self.tool("delete_release", project="DL", name="team/old")
        self.assertTrue(err.startswith("Error: not_found: "), err)


class MCPGuideTests(unittest.TestCase):
    """TKT-75: docs/mcp.md's tool reference is checked against mcp_server.py's TOOLS, so neither drifts."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("lesto_mcp_for_docs", ROOT / "mcp_server.py")
        cls.mcp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mcp)
        cls.guide = (ROOT / "docs" / "mcp.md").read_text(encoding="utf-8")

    def section(self, heading):
        start = self.guide.index(f"\n## {heading}\n")
        end = self.guide.find("\n## ", start + 1)
        return self.guide[start:end if end != -1 else None]

    def test_every_tool_has_one_row_in_the_reference(self):
        rows = re.findall(r"^\| `([a-z_]+)` \|", self.section("Tool reference"), re.M)
        names = [t["name"] for t in self.mcp.TOOLS]
        self.assertEqual(sorted(rows), sorted(names), "docs/mcp.md's tool table and mcp_server.TOOLS differ")
        self.assertEqual(len(rows), len(set(rows)))

    def test_every_write_tool_is_named_in_the_actor_section(self):
        writes = [t["name"] for t in self.mcp.TOOLS if "actor" in t["inputSchema"]["properties"]
                  and t["name"] not in ("recent_activity", "watch_events")]   # there `actor` is a filter
        actor = self.section("Who did it: `actor`")
        for name in writes:
            self.assertIn(f"`{name}`", actor, name)

    def test_settings_and_clients(self):
        for needle in ("LESTO_URL", "LESTO_ACTOR", "LESTO_TOKEN", "claude mcp add", "claude_desktop_config.json",
                       ".cursor/mcp.json", ".vscode/mcp.json", "lesto mcp", "cursor_expired", "has_more",
                       "next_cursor", "Address already in use", ".claude/agents"):
            self.assertIn(needle, self.guide, needle)
        # an absolute link since TKT-283 (the README is the PyPI page); test_readme_links checks where it goes
        self.assertIn("MCP clients: [docs/mcp.md].", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_no_personal_paths_or_hosts(self):
        from test_depersonalised import hits   # the repo-wide pattern (TKT-60), plus what a guide must not say
        self.assertEqual(hits("docs/mcp.md", self.guide), [])
        for needle in ("/Users/", "/home/", "LosBandolero"):
            self.assertNotIn(needle, self.guide, needle)


class WorkflowDocsTests(unittest.TestCase):
    """TKT-188: project TKT is on the "Lesto" workflow, the default six statuses plus `blocked`. Wherever docs or
    help text list the default columns they must say other workflows differ and name `blocked` as the example, and
    the places that describe TKT itself must name its Blocked column."""

    DEFAULT = "backlog, in_progress, in_review, in_test, done, released"

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("lesto_mcp_for_workflow_docs", ROOT / "mcp_server.py")
        cls.mcp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mcp)

    def test_mcp_status_hint_names_other_workflows(self):
        self.assertIn(self.DEFAULT, self.mcp.STATUS_HINT)
        self.assertIn("blocked", self.mcp.STATUS_HINT)
        self.assertIn("get_board", self.mcp.STATUS_HINT)
        for tool in self.mcp.TOOLS:
            status = tool["inputSchema"]["properties"].get("status")
            if tool["name"] in ("create_ticket", "update_ticket", "move_ticket"):
                self.assertIn(self.mcp.STATUS_HINT, status["description"], tool["name"])

    def test_cli_help_names_other_workflows(self):
        out = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "--help"], env=clean_env(),
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        mv = [line for line in out.stdout.splitlines() if "tk mv" in line][0]
        self.assertIn("backlog in_progress in_review in_test done released", mv)
        self.assertIn("blocked", out.stdout)
        self.assertIn("`tk board KEY`", out.stdout)

    def test_docs_describe_tkt_as_default_plus_blocked(self):
        unwrap = lambda rel: " ".join((ROOT / rel).read_text(encoding="utf-8").split())  # noqa: E731
        for rel in ("README.md", "CONTRIBUTING.md", "docs/mcp.md", "docs/reference.md"):
            text = unwrap(rel)
            self.assertRegex(text, r"[Bb]locked", rel)
            self.assertIn("outside the code", text, rel)
        contributing = unwrap("CONTRIBUTING.md")
        self.assertIn("`TKT` is on the \"Lesto\" workflow", contributing)
        self.assertIn("Only QA moves a ticket to `done`", contributing)

    @unittest.skipUnless((ROOT / ".claude" / "agents").is_dir(), "the team's agent files are owner-local, not in the public tree")
    def test_every_agent_file_lists_blocked(self):
        files = sorted((ROOT / ".claude" / "agents").glob("*.md"))
        self.assertGreater(len(files), 0)
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertIn("plus `blocked` for work waiting on something outside the code", text, path.name)
            self.assertIn("Only QA moves a ticket to `done`", text, path.name)


class EventSummaryTests(unittest.TestCase):
    """The one-line summaries, without a server: every M1 type, backfilled events (E14) and unknown types."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("mcp_server_t157", ROOT / "mcp_server.py")
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)

    def ev(self, type_, key, data, project="P", subject_type="ticket"):
        return self.m.event_summary({"type": type_, "project": project, "data": data,
                                     "subject": {"type": subject_type, "key": key}})

    def test_summaries(self):
        t = {"key": "P-1", "title": "Fix", "status": "backlog"}
        self.assertEqual(self.ev("ticket.created", "P-1", {"ticket": t}), 'P-1 "Fix" created in backlog')
        self.assertEqual(self.ev("ticket.updated", "P-1", {"ticket": t, "changes": {
            "priority": {"old": "low", "new": "high"}, "description": {"changed": True}}}),
            "P-1 \"Fix\" updated: priority 'low' -> 'high', description")
        self.assertEqual(self.ev("ticket.moved", "P-1", {"ticket": t, "from": "done", "to": "released",
                                                        "release": "v1"}),
                         'P-1 "Fix" moved done -> released (release v1)')
        self.assertEqual(self.ev("ticket.deleted", "P-1", {"ticket": t}), 'P-1 "Fix" deleted')
        self.assertEqual(self.ev("release.created", "P/v1", {"name": "v1", "tickets": ["P-1", "P-2"]}, "P",
                                 "release"), "release v1 in P: P-1, P-2")
        self.assertEqual(self.ev("release.deleted", "P/v0", {"name": "v0"}, "P", "release"), "release v0 in P deleted")
        self.assertEqual(self.ev("label.renamed", "P/a", {"from": "a", "to": "b", "tickets": ["P-1"]}, "P", "label"),
                         "label 'a' in P renamed to 'b' on 1 ticket(s)")
        self.assertEqual(self.ev("project.created", "P", {"project": {"key": "P", "name": "Pay"}}, "P", "project"),
                         "project P (Pay) created")
        self.assertEqual(self.ev("project.workflow_changed", "P", {"workflow": {"id": "w", "name": "Kanban"}}, "P",
                                 "project"), "project P switched to workflow 'Kanban'")
        self.assertEqual(self.ev("workflow.deleted", "w1", {"workflow": {"id": "w1", "name": "Old"}}, None,
                                 "workflow"), "workflow 'Old' deleted")
        # backfilled (E14): no ticket snapshot
        self.assertEqual(self.ev("ticket.moved", "P-1", {"backfilled": True, "from": "a", "to": "b"}),
                         "P-1 moved a -> b")
        self.assertEqual(self.ev("ticket.created", "P-1", {"backfilled": True, "status": "backlog"}),
                         "P-1 created in backlog")
        self.assertEqual(self.ev("token.created", "x", {}, None, "token"), "token.created x")  # open enum
        self.assertTrue(self.m.compact_event({"type": "ticket.created", "subject": {"key": "P-1"},
                                              "actor": {"principal": "local", "agent": None, "display": "local", "service": False},
                                              "data": {"backfilled": True}})["backfilled"])

    def test_subject_shorthand(self):
        self.assertEqual([self.m.subject_param(s) for s in ("tkt-12", "tkt", "release:TKT/v1", "", None)],
                         ["ticket:TKT-12", "project:TKT", "release:TKT/v1", None, None])


class CLITests(ServerTestCase):
    def cli(self, *args, check=True):
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), *args], capture_output=True, text=True,
                           env=clean_env(LESTO_URL=self.srv.url, LESTO_ACTOR="cli-test"), timeout=30)
        if check and r.returncode:
            self.fail(f"lesto {' '.join(args)} failed: {r.stderr}")
        return r

    def test_cli_flow(self):
        self.assertIn("created project CL", self.cli("project-add", "CL", "CLI project").stdout)
        self.assertIn("created CL-1", self.cli("add", "CL", "do it", "--type", "bug", "--labels", "a,b").stdout)
        self.assertIn("CL-1 -> In Test", self.cli("mv", "CL-1", "qa", "-m", "testing").stdout)
        self.cli("edit", "CL-1", "--title", "do it well")
        show = self.cli("show", "CL-1").stdout
        self.assertIn("do it well", show)
        self.assertIn("testing", show)
        self.assertIn("IN TEST (1)", self.cli("board", "CL").stdout)
        self.assertIn("cli-test", self.cli("activity", "CL").stdout)
        self.assertIn("comment: testing", self.cli("activity", "CL").stdout)
        self.cli("--as", "backend-developer", "mv", "CL-1", "review")  # TKT-33
        self.assertIn("backend-developer", self.cli("activity", "CL").stdout)
        self.cli("mv", "CL-1", "qa")
        self.assertIn("lesto-", self.cli("backup").stdout)
        self.cli("add", "CL", "dependency")
        self.cli("edit", "CL-1", "--blocked-by", "CL-2")
        self.assertIn("blocked by: CL-2  (BLOCKED)", self.cli("show", "CL-1").stdout)
        self.assertIn("BLOCKED by CL-2", self.cli("board", "CL").stdout)
        self.assertIn("blocks: CL-1", self.cli("show", "CL-2").stdout)
        self.cli("edit", "CL-1", "--blocked-by", "")
        self.assertNotIn("blocked by", self.cli("show", "CL-1").stdout)
        self.cli("mv", "CL-1", "done"); self.cli("mv", "CL-2", "done")
        self.assertIn("released 1 as v9: CL-2", self.cli("release", "CL", "v9", "--only", "CL-2").stdout)
        self.assertIn("release: v9", self.cli("show", "CL-2").stdout)
        self.assertRegex(self.cli("release", "CL").stdout, r"released 1 as \d{4}-\d{2}-\d{2}: CL-1")
        bad = self.cli("mv", "CL-1", "nowhere", check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("invalid status", bad.stderr)

    def test_release_rm(self):
        """TKT-181: `lesto release-rm KEY NAME`; in use or unknown prints the server's message, exits non-zero."""
        self.cli("project-add", "RR", "Release rm")
        self.cli("add", "RR", "one")
        self.srv.ok("PATCH", "/api/v1/tickets/RR-1", {"release": "v 1/rc"})
        bad = self.cli("release-rm", "RR", "v 1/rc", check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("error: release 'v 1/rc' is used by 1 ticket(s) (RR-1)", bad.stderr)
        self.srv.ok("PATCH", "/api/v1/tickets/RR-1", {"release": None})
        self.assertEqual(self.cli("--as", "backend-developer", "release-rm", "rr", "v 1/rc").stdout,
                         "deleted release v 1/rc\n")
        ev = self.srv.get("/api/v1/events?type=release.deleted&project=RR")["items"]
        self.assertEqual([(e["data"]["name"], e["actor"]["agent"]) for e in ev], [("v 1/rc", "backend-developer")])
        gone = self.cli("release-rm", "RR", "v 1/rc", check=False)
        self.assertNotEqual(gone.returncode, 0)
        self.assertIn("not found", gone.stderr)

    def test_person_and_owners(self):
        """TKT-231: `lesto person add|list|rm|test|deliveries` and `lesto owners set|list`. This server has no bot
        token, so `person test` reports that and exits non-zero; the send itself is tested against the fake
        receiver in tests/test_people_api.py."""
        self.cli("project-add", "PE", "People")
        self.cli("project-add", "PF", "People two")
        out = self.cli("person", "add", "Ada Owner", "--chat", "100001", "--alias", "ada-cli", "--alias", "ada",
                       "--project", "pe").stdout
        self.assertEqual(out, "added Ada Owner (projects: PE)\n")
        self.assertIn("none yet: lesto owners set KEY NAME", self.cli("person", "add", "Bob", "--chat", "100002").stdout)
        listing = self.cli("person", "list").stdout
        self.assertRegex(listing, r"Ada Owner\s+chat 100001\s+projects: PE  aliases: ada, ada-cli")
        self.assertRegex(listing, r"Bob\s+chat 100002\s+projects: -")
        self.assertEqual(self.cli("owners", "set", "pf", "Bob,Ada Owner").stdout, "PF owners: Ada Owner, Bob\n")
        self.assertEqual(self.cli("owners", "set", "PF", "bob").stdout, "PF owners: Bob\n")
        self.assertRegex(self.cli("owners", "list", "PF").stdout, r"^Bob\s+chat 100002\s+projects: PF\n$")
        self.assertEqual(self.cli("owners", "set", "PF").stdout, "PF owners: none\n")
        self.assertEqual(self.cli("person", "deliveries", "Ada Owner").stdout, "")
        bad = self.cli("person", "test", "Ada Owner", check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("LESTO_TELEGRAM_TOKEN_FILE", bad.stderr)
        for args, message in ((("person", "add", "ADA OWNER", "--chat", "1"), "exists"),
                              (("person", "add", "Cy", "--chat", "1", "--project", "NOPE"), "no project 'NOPE'"),
                              (("owners", "set", "PF", "Nobody"), "no person 'Nobody'"),
                              (("person", "rm", "Nobody"), "not found")):
            r = self.cli(*args, check=False)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn(message, r.stderr, args)
        self.assertEqual(self.cli("person", "rm", "ada owner").stdout, "removed ada owner\n")
        self.assertNotIn("Ada", self.cli("person", "list").stdout)

    def test_unreachable_server_names_the_url_and_lesto_url(self):
        """TKT-177: a refused connection says which URL was tried and that LESTO_URL sets it."""
        url = f"http://127.0.0.1:{free_port()}"
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "projects"], capture_output=True, text=True,
                           env=clean_env(LESTO_URL=url), timeout=30)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"not reachable at {url}", r.stderr)
        self.assertIn("set LESTO_URL", r.stderr)

    def test_projects_says_one_ticket_not_one_tickets(self):
        """TKT-275: the count's noun follows the number, and the per-status counts stay in one column."""
        for key, n in (("ZERO", 0), ("ONE", 1), ("TWO", 2)):
            self.cli("project-add", key, f"{key.title()} Project")
            for i in range(n):
                self.cli("add", key, f"ticket {i}")
        lines = {l.split()[0]: l for l in self.cli("projects").stdout.splitlines()}
        self.assertRegex(lines["ONE"], r"^ONE\s+One Project\s+1 ticket   backlog:1$")
        self.assertRegex(lines["TWO"], r"^TWO\s+Two Project\s+2 tickets  backlog:2$")
        self.assertRegex(lines["ZERO"], r"^ZERO\s+Zero Project\s+0 tickets$")
        self.assertEqual(lines["ONE"].index("backlog:"), lines["TWO"].index("backlog:"))

    def test_project_add_sends_an_absolute_path(self):
        """TKT-177: --path . means where the user is; the server never resolves a path against its own cwd."""
        here = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, here, True)
        agents = here / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "qa.md").write_text("---\nname: qa-manual-engineer\n---\nYour name is **Ruth** (QA).\n")
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), "project-add", "PA", "Here", "--path", "."],
                           capture_output=True, text=True, cwd=here, timeout=30,
                           env=clean_env(LESTO_URL=self.srv.url, LESTO_ACTOR="cli-test"))
        self.assertEqual(r.returncode, 0, r.stderr)
        project = self.srv.get("/api/projects/PA/board")["project"]
        self.assertEqual(os.path.realpath(project["path"]), os.path.realpath(here))
        self.assertEqual(project["people"], {"qa-manual-engineer": {"name": "Ruth", "alias": "QA"}})


def documented_snippets():
    """{file: (KEY, the ```md block under its `lesto snippet KEY` marker)} in README.md and docs/mcp.md (TKT-73).
    Each doc picks its own example key: the README's quickstart makes DEMO, docs/mcp.md uses ABC."""
    out = {}
    for rel in ("README.md", "docs/mcp.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        m = re.search(r"<!-- lesto snippet ([A-Z][A-Z0-9]*):[^\n]*-->\n```md\n(.*?)```\n", text, re.S)
        out[rel] = (m.group(1), m.group(2)) if m else (None, None)
    return out


class ReadmeQuickstart(unittest.TestCase):
    """The README's quickstart, as a clean-machine walkthrough found it (Ruth, 2026-11-12): what it must say."""

    def setUp(self):
        self.readme = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_another_port_reaches_the_cli_and_the_mcp_server(self):
        """The server reads LESTO_PORT (and data/config.env); bin/lesto and mcp_server.py only read LESTO_URL."""
        self.assertIn("LESTO_PORT=7788 bin/start", self.readme)
        self.assertIn("export LESTO_URL=http://127.0.0.1:7788", self.readme)
        self.assertIn('-e LESTO_URL=http://127.0.0.1:7788 -- python3 "$PWD/mcp_server.py"', self.readme)
        for client in ("bin/lesto", "mcp_server.py"):
            source = (ROOT / client).read_text(encoding="utf-8")
            self.assertIn('env("URL", "http://127.0.0.1:7777")', source, client)
            self.assertNotIn('env("PORT"', source, f"{client} reads the port now; update the README")

    def test_python_and_paths(self):
        self.assertIn("--python) ", (ROOT / "bin" / "setup").read_text(encoding="utf-8"))
        self.assertIn("bin/setup --python /opt/homebrew/bin/python3", self.readme)
        self.assertNotIn("/path/to/lesto/mcp_server.py", self.readme)

    def test_install_service_is_never_suggested_with_other_flags(self):
        flags = set(re.findall(r"bin/install-service(?: (--\w+))?", self.readme))
        self.assertLessEqual(flags, {"", "--print", "--system", "--uninstall"}, "an undocumented flag installs (TKT-176)")
        # TKT-176: it replaces a service only from the same checkout, and refuses unknown arguments
        self.assertIn("only from the checkout that service\nalready runs", self.readme)
        self.assertIn("exits 2 and changes nothing", self.readme)


class SnippetTests(ServerTestCase):
    """TKT-73: `lesto snippet KEY`, built from getProject; the docs show its output for their example key."""
    cli = CLITests.cli

    def test_default_workflow_matches_the_docs(self):
        documented = documented_snippets()
        self.assertEqual(documented["README.md"][0], "DEMO", "the README's quickstart makes DEMO; show its snippet")
        for rel, (key, block) in documented.items():
            self.assertIsNotNone(key, f"{rel} has no `<!-- lesto snippet KEY: ... -->` block")
            self.cli("project-add", key, "My project", check=False)  # the same key in two docs: made once
            self.assertEqual(block, self.cli("snippet", key.lower()).stdout,
                             f"{rel} and `lesto snippet {key}` disagree; paste the generator's output")
        self.cli("project-add", "ABC", "My project", check=False)
        out = self.cli("snippet", "abc").stdout
        self.assertIn("project key `ABC`", out)
        self.assertIn("`backlog` → `in_progress` → `in_review` → `in_test` → `done` → `released`", out)
        self.assertIn("release `done` with the `release` tool", out)
        for needle in ("Pass `actor` with your agent name", "File bugs", "comment on every move", "watch_events"):
            self.assertIn(needle, out.replace("Add a short comment", "comment"))

    def test_custom_workflow(self):
        """The project's own columns and kinds (TKT-35): no release step, two active columns, a finished one."""
        self.project("OPS", name="Ops")
        body = {"name": "Support", "actor": "admin", "statuses": [
            {"label": "New"}, {"label": "Triage", "kind": "active"}, {"label": "Fixing", "kind": "active"},
            {"label": "Fixed", "kind": "finished"}]}
        wf = self.srv.ok("POST", "/api/v1/workflows", body)
        self.srv.ok("PUT", "/api/v1/projects/OPS/workflow", {"workflow": wf["id"], "actor": "admin"})
        out = self.cli("snippet", "OPS").stdout
        self.assertIn("Its workflow (Support) is `new` → `triage` → `fixing` → `fixed`.", out)
        self.assertIn("- New work goes to `new`.", out)
        self.assertIn("move it to `triage`, then `fixing` as it moves on.", out)
        self.assertIn("When the work is accepted, move it to `fixed`.", out)
        self.assertNotIn("`release` tool", out)   # no released step in this workflow
        self.assertNotIn("backlog", out)

    def test_unknown_project(self):
        r = self.cli("snippet", "NOPE", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("error:", r.stderr)


@unittest.skipUnless((ROOT / "bin" / "backfill-releases").exists(), "owner-local script, not in the public tree")
class BackfillTests(ServerTestCase):
    """TKT-34: dated releases for tickets released before releases existed."""

    def run_script(self, *args):
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "backfill-releases"), *args], capture_output=True, text=True,
                           env=clean_env(BATON_URL=self.srv.url), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_dry_run_then_apply(self):
        self.project("BF")
        for i in range(3):
            self.ticket("BF", title=f"t{i}", status="released" if i < 2 else "done")
        self.srv.ok("POST", "/api/projects/BF/release", {"name": "v1"})  # BF-3 already has a real release
        dry = self.run_script("BF")
        self.assertIn("2 tickets", dry)
        self.assertIn("dry run", dry)
        self.assertIsNone(self.srv.get("/api/tickets/BF-1")["release"])  # dry run writes nothing
        self.assertIn("released 2 tickets", self.run_script("--apply", "BF"))
        day = self.srv.get("/api/tickets/BF-1")["created_at"][:10]
        self.assertEqual({self.srv.get(f"/api/tickets/BF-{n}")["release"] for n in (1, 2)}, {day})
        self.assertIn("nothing to backfill", self.run_script("BF"))
        board = self.srv.get("/api/projects/BF/board")
        self.assertEqual(sum(1 for c in board["columns"] if c["status"] == "released" for t in c["tickets"]
                             if not t.get("release")), 0)


if __name__ == "__main__":
    unittest.main()
