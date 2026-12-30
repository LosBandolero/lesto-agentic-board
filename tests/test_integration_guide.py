"""docs/integration-guide.md runs as written (TKT-109; the guide's examples are contract tests, TKT-108).

Each `sh`, `python` and `yaml` (CI) block of the guide is taken from the file, not copied here, and run against a
throwaway server (token-free mode, so the token step works as the guide says; every recipe then runs with a real
token of the scope it names, which is always checked). The Python recipes import `lesto.py`, the guide's §3 helper.
The shell blocks run under /bin/sh -e with curl (and jq where they use it); without those tools they skip.
The CI snippets run as their runner would: GitHub's `${{ ... }}` expressions are substituted, GitLab's script runs
with its CI_* variables set.

- Coverage: every runnable block in the guide is listed in BLOCKS with the test that runs it, so a new example
  without a test (or a test whose block is gone) fails the suite. Recipe 4 runs in tests/test_events_feed.py.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from harness import PYTHON, ROOT, Server, clean_env

GUIDE = ROOT / "docs" / "integration-guide.md"
V1 = "/api/v1"
RUNNABLE = ("sh", "python", "yaml")
FENCE = re.compile(r"^```(\w*)\n(.*?)^```", re.S | re.M)

# block id -> where it runs. A block id is "<heading up to its first colon>/<lang><n>", n counting that heading's
# blocks of that language from 0.
BLOCKS = {
    "### Versions/sh0": "Basics.test_meta",
    "### Tokens/sh0": "Basics.test_token_create_prints_the_secret_alone",
    "## 3. A small Python helper/python0": "every Python recipe imports it",
    "## 5. Lists and pagination/sh0": "Basics.test_pagination",
    "## 5. Lists and pagination/python0": "Basics.test_pagination",
    "## 7. The change feed/sh0": "Basics.test_change_feed_curl",
    "### Recipe 1/sh0": "Recipe1",
    "### Recipe 1/python0": "Recipe1",
    "### Recipe 2/sh0": "Recipe2",
    "### Recipe 2/python0": "Recipe2",
    "### Recipe 2/sh1": "Recipe2.test_gate",
    "### Recipe 3/sh0": "Recipe3",
    "### Recipe 3/python0": "Recipe3",
    "### Recipe 4/python0": "tests/test_events_feed.py GuideRecipe",
    "### Recipe 5/sh0": "Recipe5",
    "### Recipe 5/python0": "Recipe5",
    "### Recipe 6/sh0": "Recipe6",
    "### Recipe 6/python0": "Recipe6",
    "## 9. CI snippets/yaml0": "CiSnippets.test_github_actions_report_failure",
    "## 9. CI snippets/yaml1": "CiSnippets.test_gitlab_release_on_a_tag",
}


def guide_blocks(text=None):
    """{block id: code} for every fenced block in the guide (any language)."""
    text = GUIDE.read_text(encoding="utf-8") if text is None else text
    headings = [(m.start(), m.group(1).split(":")[0].strip())
                for m in re.finditer(r"^(#{2,3} .+)$", text, re.M)]
    out, seen = {}, {}
    for m in FENCE.finditer(text):
        heading = next((h for at, h in reversed(headings) if at < m.start()), "")
        lang = m.group(1) or "text"
        n = seen.get((heading, lang), 0)
        seen[(heading, lang)] = n + 1
        out[f"{heading}/{lang}{n}"] = m.group(2)
    return out


def json_values(text):
    """The JSON documents printed one after another (curl prints each response as it comes)."""
    out, at, dec = [], 0, json.JSONDecoder()
    while text[at:].strip():
        at += len(text[at:]) - len(text[at:].lstrip())
        value, at = dec.raw_decode(text, at)
        out.append(value)
    return out


def block(block_id):
    return guide_blocks()[block_id]


class Coverage(unittest.TestCase):
    def test_every_runnable_block_has_a_test(self):
        runnable = {b for b in guide_blocks() if b.rsplit("/", 1)[1].rstrip("0123456789") in RUNNABLE}
        self.assertEqual(sorted(runnable - set(BLOCKS)), [],
                         "examples in docs/integration-guide.md that no test runs: add each to BLOCKS and a test")
        self.assertEqual(sorted(set(BLOCKS) - runnable), [], "BLOCKS lists examples the guide no longer has")

    def test_the_block_finder(self):
        text = "## 1. A: b\n```sh\none\n```\n### Recipe 9: x\n```python\ntwo\n```\n```python\nthree\n```\n"
        self.assertEqual(guide_blocks(text), {"## 1. A/sh0": "one\n", "### Recipe 9/python0": "two\n",
                                              "### Recipe 9/python1": "three\n"})

    def test_recipe_4_is_still_run_by_the_feed_tests(self):
        feed = (ROOT / "tests" / "test_events_feed.py").read_text(encoding="utf-8")
        self.assertIn('guide_block(guide, "### Recipe 4")', feed)
        self.assertIn('guide_block(guide, "## 3. A small Python helper")', feed)


class GuideCase(unittest.TestCase):
    """A fresh throwaway server with project TKT, a temp dir holding lesto.py (§3), and runners for the blocks."""

    def setUp(self):
        self.srv = Server()
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.dir = Path(tempfile.mkdtemp(prefix="lesto-guide-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "lesto.py").write_text(block("## 3. A small Python helper/python0"))
        self.api("POST", "/projects", {"key": "TKT", "name": "Tickets"})
        self.token = None

    # --- the server, directly
    def api(self, method, path, body=None):
        return self.srv.ok(method, V1 + path, body)

    def ticket(self, key):
        return self.api("GET", f"/tickets/{key}")

    def tickets(self, project="TKT"):
        return self.api("GET", f"/projects/{project}/tickets?limit=200")["items"]

    def make_token(self, name, scope):
        return self.srv.ok("POST", V1 + "/tokens", {"name": name, "scope": scope})["secret"]

    def events(self, **params):
        q = "&".join(f"{k}={v}" for k, v in params.items())
        return self.api("GET", f"/events?{q}")["items"]

    # --- running the guide's blocks
    def env(self, **extra):
        base = {"LESTO_URL": self.srv.url, "PATH": f"{ROOT / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"}
        if self.token:
            base["LESTO_TOKEN"] = self.token
        base.update(extra)
        return clean_env(**base)

    def need(self, *tools):
        for tool in tools:
            if not shutil.which(tool):
                self.skipTest(f"{tool} is not installed; the guide's shell examples need it")

    def run_sh(self, code, ok=True, **env):
        self.need("curl", *(t for t in ("jq", "uuidgen") if re.search(rf"\b{t}\b", code)))
        r = subprocess.run(["/bin/sh", "-e", "-c", code], cwd=self.dir, env=self.env(**env), capture_output=True,
                           text=True, timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, f"sh failed:\n{code}\nstdout: {r.stdout}\nstderr: {r.stderr}")
        return r

    def run_py(self, code, ok=True, **env):
        script = self.dir / "recipe.py"
        script.write_text(code)
        r = subprocess.run([PYTHON, str(script)], cwd=self.dir, env=self.env(**env), capture_output=True, text=True,
                           timeout=60)
        if ok:
            self.assertEqual(r.returncode, 0, f"python failed:\n{code}\nstdout: {r.stdout}\nstderr: {r.stderr}")
        return r


class Basics(GuideCase):
    def test_meta(self):
        out = json.loads(self.run_sh(block("### Versions/sh0")).stdout)
        self.assertRegex(out["api_version"], r"^1\.\d+$")

    def test_token_create_prints_the_secret_alone(self):
        r = self.run_sh(block("### Tokens/sh0"))
        secret = r.stdout.strip()
        self.assertRegex(secret, r"^lsto_\S+$", "stdout is the secret alone")
        self.assertNotIn(secret, r.stderr)
        tokens = self.api("GET", "/tokens")["items"]
        self.assertEqual([(t["name"], t["scope"]) for t in tokens], [("ci-nightly", "write")])
        # the secret works, and as the guide says, a write token can write
        self.token = secret
        r = self.run_py("from lesto import call\nprint(call('POST', '/projects/TKT/tickets', {'title': 'x'})"
                        "['created_by']['principal'])\n")
        self.assertEqual(r.stdout.strip(), "ci-nightly")

    def test_pagination(self):
        self.token = self.make_token("reader", "read")
        for i in range(3):
            self.api("POST", "/projects/TKT/tickets", {"title": f"bug {i}", "type": "bug"})
        self.api("POST", "/projects/TKT/tickets", {"title": "a story", "type": "story"})
        page = json.loads(self.run_sh(block("## 5. Lists and pagination/sh0")).stdout)
        self.assertEqual([t["key"] for t in page["items"]], ["TKT-1", "TKT-2", "TKT-3"])
        self.assertIsNone(page["next_cursor"])
        out = self.run_py(block("## 5. Lists and pagination/python0")).stdout.splitlines()
        self.assertEqual(out, [f"TKT-{i + 1} backlog bug {i}" for i in range(3)])

    def test_change_feed_curl(self):
        self.token = self.make_token("reader", "read")
        cursor = self.api("GET", "/events?after=now")["next_cursor"]
        self.api("POST", "/projects/TKT/tickets", {"title": "new"})
        first, second = json_values(self.run_sh(block("## 7. The change feed/sh0"), CURSOR=cursor).stdout)
        self.assertEqual(first["items"], [])
        self.assertEqual([e["type"] for e in second["items"]], ["ticket.created"])

    def test_the_feed_takes_after_not_cursor(self):
        st, out = self.srv.request("GET", V1 + "/events?cursor=x")
        self.assertEqual((st, out["error"]["code"]), (400, "unknown_parameter"))


class Recipe1(GuideCase):
    """CI creates a ticket when a build fails; a retry (in either language) reports once."""

    def setUp(self):
        super().setUp()
        self.token = self.make_token("ci-nightly", "write")
        self.vars = {"PIPELINE_ID": "4711", "BUILD_URL": "https://ci.example.com/builds/4711"}

    def test_curl_then_python_retry_is_one_ticket(self):
        r = self.run_sh(block("### Recipe 1/sh0"), **self.vars)
        made = json.loads(r.stdout)
        self.assertEqual(made["key"], "TKT-1")
        self.run_sh(block("### Recipe 1/sh0"), **self.vars)  # the retried job
        r = self.run_py(block("### Recipe 1/python0"), **self.vars)  # the same request, from Python
        self.assertEqual(r.stdout.strip(), "created TKT-1")
        self.assertEqual([t["key"] for t in self.tickets()], ["TKT-1"])
        t = self.ticket("TKT-1")
        self.assertEqual((t["title"], t["type"], t["priority"], t["labels"], t["description"]),
                         ("Nightly build failed (4711)", "bug", "high", ["ci"],
                          "Build log: https://ci.example.com/builds/4711"))
        self.assertIsNone(t["assignee"], "unassigned is null")
        self.assertEqual(t["created_by"], {"principal": "ci-nightly", "agent": "ci-nightly", "display": "ci-nightly", "service": True})

    def test_python_alone(self):
        r = self.run_py(block("### Recipe 1/python0"), PIPELINE_ID="99", BUILD_URL="https://ci.example.com/99")
        self.assertEqual(r.stdout.strip(), "created TKT-1")
        self.assertEqual(self.ticket("TKT-1")["title"], "Nightly build failed (99)")


class Recipe2(GuideCase):
    """A deploy moves a ticket and comments with the link; the gate reads status_kind."""

    def setUp(self):
        super().setUp()
        self.token = self.make_token("deployer", "write")
        self.api("POST", "/projects/TKT/tickets", {"title": "Login page"})
        self.api("POST", "/projects/TKT/tickets", {"title": "Search"})

    def deploy(self, key, run_id="88"):
        return {"TICKET": key, "RUN_ID": run_id, "DEPLOY_URL": "https://staging.example.com/r/" + run_id}

    def test_curl_moves_and_comments(self):
        cursor = self.api("GET", "/events?after=now")["next_cursor"]
        self.run_sh(block("### Recipe 2/sh0"), **self.deploy("TKT-1"))
        self.run_sh(block("### Recipe 2/sh0"), **self.deploy("TKT-1"))  # a retried deploy step: replayed
        self.assertEqual(self.ticket("TKT-1")["status"], "in_test")
        comments = self.api("GET", "/tickets/TKT-1/comments")["items"]
        self.assertEqual([c["body"] for c in comments], ["Deployed to staging: https://staging.example.com/r/88"])
        feed = self.events(after=cursor, subject="ticket:TKT-1")
        self.assertEqual([e["type"] for e in feed], ["ticket.moved", "comment.created"])
        self.assertEqual(feed[0]["actor"], {"principal": "deployer", "agent": "deploy", "display": "deploy", "service": True})

    def test_python_moves_warns_and_refuses(self):
        r = self.run_py(block("### Recipe 2/python0"), **self.deploy("TKT-2"))
        self.assertEqual(r.stdout.strip(), "TKT-2 is now in_test")
        r = self.run_py(block("### Recipe 2/python0"), **self.deploy("TKT-99"))
        self.assertIn("warning: no ticket TKT-99; deploy continues", r.stderr)
        # a project whose workflow has no in_test
        wf = self.api("POST", "/workflows", {"name": "Short", "statuses": [
            {"id": "todo", "label": "To do", "kind": "waiting"}, {"id": "closed", "label": "Closed", "kind": "finished"}]})
        self.api("POST", "/projects", {"key": "SHO", "name": "Short", "workflow": wf["id"]})
        self.api("POST", "/projects/SHO/tickets", {"title": "x"})
        r = self.run_py(block("### Recipe 2/python0"), ok=False, **self.deploy("SHO-1"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("status 'in_test' is not in this project's workflow", r.stderr)

    def test_gate(self):
        r = self.run_sh(block("### Recipe 2/sh1"), ok=False, TICKET="TKT-1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("TKT-1 is not done (waiting)", r.stdout)
        self.api("PATCH", "/tickets/TKT-1", {"status": "in_test"})
        self.assertEqual(self.run_sh(block("### Recipe 2/sh1"), ok=False, TICKET="TKT-1").returncode, 1)
        self.api("PATCH", "/tickets/TKT-1", {"status": "done"})
        self.assertEqual(self.run_sh(block("### Recipe 2/sh1"), TICKET="TKT-1").stdout.strip(), "TKT-1 is done (ready)")
        self.api("POST", "/projects/TKT/releases", {"name": "v0.1"})
        self.assertEqual(self.run_sh(block("### Recipe 2/sh1"), TICKET="TKT-1").stdout.strip(),
                         "TKT-1 is done (released)")
        # a workflow without a release step: its done status is `finished`
        wf = self.api("POST", "/workflows", {"name": "Short", "statuses": [
            {"id": "todo", "label": "To do", "kind": "waiting"}, {"id": "closed", "label": "Closed", "kind": "finished"}]})
        self.api("POST", "/projects", {"key": "SHO", "name": "Short", "workflow": wf["id"]})
        self.api("POST", "/projects/SHO/tickets", {"title": "x", "status": "closed"})
        self.assertEqual(self.run_sh(block("### Recipe 2/sh1"), TICKET="SHO-1").stdout.strip(), "SHO-1 is done (finished)")


class Recipe3(GuideCase):
    """Release on a git tag: 201 for a new name, 200 for an existing one, 409 nothing_to_release is no failure."""

    def setUp(self):
        super().setUp()
        self.token = self.make_token("releaser", "write")
        for title in ("one", "two", "three"):
            self.api("POST", "/projects/TKT/tickets", {"title": title})
        for key in ("TKT-1", "TKT-2"):
            self.api("PATCH", f"/tickets/{key}", {"status": "done"})

    def releases(self):
        return {r["name"]: r["ticket_count"] for r in self.api("GET", "/projects/TKT/releases")["items"]}

    def test_curl(self):
        r = self.run_sh(block("### Recipe 3/sh0"), TAG="v1.0")
        self.assertEqual(json.loads(r.stdout)["tickets"], ["TKT-1", "TKT-2"])
        self.assertEqual(self.ticket("TKT-1")["release"], "v1.0")
        r = self.run_sh(block("### Recipe 3/sh0"), TAG="v1.0")  # a retry: replayed, still fine
        self.assertEqual(json.loads(r.stdout)["tickets"], ["TKT-1", "TKT-2"])
        r = self.run_sh(block("### Recipe 3/sh0"), TAG="v1.1")
        self.assertEqual(r.stdout.strip(), "nothing to release for v1.1")
        self.assertEqual(self.releases(), {"v1.0": 2})

    def test_python(self):
        r = self.run_py(block("### Recipe 3/python0"), TAG="v1.0")
        self.assertEqual(r.stdout.strip(), "released TKT-1, TKT-2 as v1.0")
        r = self.run_py(block("### Recipe 3/python0"), TAG="v1.1")
        self.assertEqual(r.stdout.strip(), "nothing to release for v1.1")
        # an existing name (its key expired, or made by hand): 200, the new tickets are added
        self.api("PATCH", "/tickets/TKT-3", {"status": "done"})
        st, out = self.srv.request("POST", V1 + "/projects/TKT/releases", {"name": "v1.0"})
        self.assertEqual((st, out["tickets"], out["ticket_count"]), (200, ["TKT-3"], 3))

    def test_existing_name_from_python(self):
        self.api("POST", "/projects/TKT/releases", {"name": "v2.0", "tickets": ["TKT-1"]})
        r = self.run_py(block("### Recipe 3/python0"), TAG="v2.0")
        self.assertEqual(r.stdout.strip(), "released TKT-2 as v2.0")
        self.assertEqual(self.releases(), {"v2.0": 2})

    def test_no_release_step_is_an_error(self):
        wf = self.api("POST", "/workflows", {"name": "No release", "statuses": [
            {"id": "todo", "label": "To do", "kind": "waiting"}, {"id": "closed", "label": "Closed", "kind": "finished"}]})
        self.api("POST", "/projects", {"key": "NRS", "name": "No release step", "workflow": wf["id"]})
        code = block("### Recipe 3/python0").replace("/projects/TKT/", "/projects/NRS/")
        r = self.run_py(code, ok=False, TAG="v1")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no_release_step", r.stderr)


class Recipe5(GuideCase):
    """A dashboard of counts per status, with a read token."""

    def setUp(self):
        super().setUp()
        self.token = self.make_token("dashboard", "read")
        self.api("POST", "/projects", {"key": "OPS", "name": "Operations"})
        for title in ("a", "b", "c"):
            self.api("POST", "/projects/TKT/tickets", {"title": title})
        self.api("PATCH", "/tickets/TKT-3", {"status": "in_progress"})
        self.api("POST", "/projects/OPS/tickets", {"title": "d"})

    def test_curl(self):
        counts = json.loads(self.run_sh(block("### Recipe 5/sh0")).stdout)
        self.assertEqual((counts["backlog"], counts["in_progress"], counts["done"]), (2, 1, 0))

    def test_python(self):
        lines = self.run_py(block("### Recipe 5/python0")).stdout.splitlines()
        self.assertEqual(sorted(line.split()[0] for line in lines), ["OPS", "TKT"])
        tkt = next(line for line in lines if line.startswith("TKT"))
        self.assertIn("Backlog: 2, In Progress: 1", tkt)


class Recipe6(GuideCase):
    """An agent on another machine, with its own token: picks its next backlog ticket and starts it."""

    def setUp(self):
        super().setUp()
        self.token = self.make_token("agent-remote-1", "write")
        self.api("POST", "/projects/TKT/tickets", {"title": "someone else's", "assignee": "frontend-developer"})
        self.api("POST", "/projects/TKT/tickets", {"title": "mine, second", "assignee": "backend-developer"})
        self.api("POST", "/projects/TKT/tickets", {"title": "mine, first", "assignee": "backend-developer"})
        self.api("PATCH", "/tickets/TKT-3", {"position": 0})

    def started(self, key):
        t = self.ticket(key)
        comments = self.api("GET", f"/tickets/{key}/comments")["items"]
        return t["status"], [(c["body"], c["author"]) for c in comments]

    def test_curl(self):
        cursor = self.api("GET", "/events?after=now")["next_cursor"]
        self.run_sh(block("### Recipe 6/sh0"))
        status, comments = self.started("TKT-3")
        self.assertEqual(status, "in_progress")
        self.assertEqual(len(comments), 1)
        self.assertEqual(self.ticket("TKT-2")["status"], "backlog")
        self.assertEqual(self.ticket("TKT-1")["status"], "backlog")
        moved = [e for e in self.events(after=cursor) if e["type"] == "ticket.moved"]
        self.assertEqual([(e["subject"]["key"], e["actor"]) for e in moved],
                         [("TKT-3", {"principal": "agent-remote-1", "agent": "backend-developer", "display": "backend-developer", "service": True})])
        self.run_sh(block("### Recipe 6/sh0"))
        self.assertEqual(self.ticket("TKT-2")["status"], "in_progress")
        r = self.run_sh(block("### Recipe 6/sh0"))
        self.assertEqual(r.stdout.strip(), "nothing in my backlog")

    def test_python(self):
        r = self.run_py(block("### Recipe 6/python0"))
        self.assertEqual(r.stdout.strip(), "picked TKT-3, 1 comments so far")
        self.assertEqual(self.started("TKT-3")[0], "in_progress")
        self.run_py(block("### Recipe 6/python0"))
        r = self.run_py(block("### Recipe 6/python0"))
        self.assertEqual(r.stdout.strip(), "")


def github_run(yaml_text, expressions):
    """The `run: |` script of a GitHub Actions step, with ${{ ... }} substituted as the runner would."""
    lines = yaml_text.splitlines()
    at = next(i for i, line in enumerate(lines) if line.strip() == "run: |")
    indent = len(lines[at]) - len(lines[at].lstrip()) + 2
    body = []
    for line in lines[at + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    script = "\n".join(body) + "\n"

    def sub(m):
        return expressions[m.group(1).strip()]
    return re.sub(r"\$\{\{(.*?)\}\}", sub, script)


def gitlab_script(yaml_text):
    """The `- |` item of a GitLab job's script, as the runner's shell gets it."""
    lines = yaml_text.splitlines()
    at = next(i for i, line in enumerate(lines) if line.strip() == "- |")
    indent = len(lines[at]) - len(lines[at].lstrip()) + 2
    body = []
    for line in lines[at + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line[indent:])
    return "\n".join(body) + "\n"


class CiSnippets(GuideCase):
    def test_github_actions_report_failure(self):
        self.token = self.make_token("ci-github", "write")
        yaml_text = block("## 9. CI snippets/yaml0")
        self.assertIn("LESTO_TOKEN: ${{ secrets.LESTO_TOKEN }}", yaml_text)
        script = github_run(yaml_text, {"github.run_id": "123456", "github.ref_name": "main"})
        run_url = "https://github.example.com/acme/app/actions/runs/123456"
        self.run_sh(script, RUN_URL=run_url)
        self.run_sh(script, RUN_URL=run_url)  # re-run of the same workflow run: one ticket
        self.assertEqual([t["key"] for t in self.tickets()], ["TKT-1"])
        t = self.ticket("TKT-1")
        self.assertEqual((t["title"], t["type"], t["description"]), ("Build failed on main", "bug", run_url))
        self.assertEqual(t["created_by"], {"principal": "ci-github", "agent": "github-actions", "display": "github-actions", "service": True})

    def test_gitlab_release_on_a_tag(self):
        self.token = self.make_token("ci-gitlab", "write")
        yaml_text = block("## 9. CI snippets/yaml1")
        self.assertIn("if: $CI_COMMIT_TAG", yaml_text)
        script = gitlab_script(yaml_text)
        self.api("POST", "/projects/TKT/tickets", {"title": "ship me"})
        self.api("PATCH", "/tickets/TKT-1", {"status": "done"})
        pipeline = {"CI_PIPELINE_URL": "https://gitlab.example.com/acme/app/-/pipelines/77"}
        r = self.run_sh(script, CI_COMMIT_TAG="v3.0", **pipeline)
        self.assertEqual(json.loads(r.stdout)["tickets"], ["TKT-1"])
        self.assertEqual(self.ticket("TKT-1")["release"], "v3.0")
        comments = self.api("GET", "/tickets/TKT-1/comments")["items"]
        self.assertEqual(comments[-1]["body"], "Released in v3.0 (https://gitlab.example.com/acme/app/-/pipelines/77)")
        r = self.run_sh(script, CI_COMMIT_TAG="v3.1", **pipeline)
        self.assertEqual(r.stdout.strip(), "nothing to release for v3.1")
        # a real error still fails the job
        r = self.run_sh(script.replace("/projects/TKT/", "/projects/NOPE/"), ok=False, CI_COMMIT_TAG="v3.2", **pipeline)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not_found", r.stderr)


if __name__ == "__main__":
    unittest.main()
