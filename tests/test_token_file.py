"""LESTO_TOKEN_FILE (TKT-264): the CLI and the MCP server read the API token from a file when LESTO_TOKEN is unset.

- the reader, in both copies (bin/lesto and mcp_server.py, which must stay the same text): what it accepts, and
  every refusal: missing, unreadable, a symlink, a directory, a FIFO, another owner, group/other mode bits, empty,
  too large, not one printable word. Each refusal names the path and never quotes the file
- precedence: LESTO_TOKEN wins and the file is then not even opened; a blank LESTO_TOKEN falls through to the
  file; neither set sends nothing; the pre-rename BATON_TOKEN_FILE works
- the CLI ends with `error: token file ...` (status 1, no traceback, no secret) before it sends anything
- end to end against a throwaway server that has a user (so tokens are required): the user and the token are made
  with `lesto user add --local` and `lesto token create --local`, the MCP server and the CLI work from the file,
  a rotated file is picked up by a running MCP server, and the secret is in no output and not in the server's log
"""
import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import PYTHON, ROOT, Server, clean_env, free_port

SECRET = "lsto_" + "s3cr3tCanary" * 4          # never a real token; what must not show up anywhere
OTHER = "lsto_" + "0therCanary0" * 4
SOURCES = {"bin/lesto": ROOT / "bin" / "lesto", "mcp_server.py": ROOT / "mcp_server.py"}
START, END = "# --- token file (TKT-264)", "# --- end of the token file block"
FAST = {"LESTO_TEST_SEAMS": "1", "LESTO_TEST_FAST_HASH": "1"}
PW = "correct horse battery staple"
ENV_NAMES = [p + n for p in ("LESTO_", "BATON_", "TICKETING_") for n in ("TOKEN", "TOKEN_FILE")]


def load(name):
    """One of the two clients as a module (neither runs anything at import)."""
    path = SOURCES[name]
    loader = importlib.machinery.SourceFileLoader("token_file_under_test_" + path.stem, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def write(path, content, mode=0o600):
    """A token file with exactly this mode (whatever the umask), content as bytes or text."""
    data = content if isinstance(content, bytes) else content.encode()
    if os.path.lexists(str(path)):
        os.unlink(str(path))  # an earlier mode 400 or 000 would refuse the write
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(str(path), mode)
    return path


class Dir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="lesto-tokenfile-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def refusals(self):
        """{what: (path, expected reason)}: one file per way a token file can be unusable. Where the kind allows
        content, the file holds SECRET, so a message that quoted the file would show it."""
        d = self.dir
        cases = {"missing": (d / "missing", "does not exist")}
        target = write(d / "real", SECRET + "\n")
        (d / "link").symlink_to(target)
        cases["symlink"] = (d / "link", "is a symlink, not a regular file")
        (d / "dangling").symlink_to(d / "nowhere")
        cases["dangling symlink"] = (d / "dangling", "is a symlink, not a regular file")
        (d / "folder").mkdir()
        cases["directory"] = (d / "folder", "is not a regular file")
        os.mkfifo(d / "fifo", 0o600)
        cases["fifo"] = (d / "fifo", "is not a regular file")
        for mode in (0o640, 0o604, 0o620, 0o602, 0o610, 0o601, 0o644, 0o666):
            cases[f"mode {mode:03o}"] = (write(d / f"mode{mode:03o}", SECRET + "\n", mode),
                                         f"is open to group or others (mode {mode:03o})")
        cases["empty"] = (write(d / "empty", ""), "is empty")
        cases["blank lines only"] = (write(d / "blank", "\n  \n\t\n"), "is empty")
        cases["too large"] = (write(d / "large", SECRET + "\n" + "x" * 5000), "is larger than 4096 bytes")
        cases["two words"] = (write(d / "words", f"Bearer {SECRET}\n"), "does not hold a token")
        cases["control character"] = (write(d / "control", SECRET[:9] + "\x07" + SECRET[9:] + "\n"),
                                      "does not hold a token")
        cases["not ascii"] = (write(d / "latin", (SECRET + "é\n").encode("utf-8")), "does not hold a token")
        cases["binary"] = (write(d / "binary", b"\xff\xfe" + SECRET.encode() + b"\x00\n"), "does not hold a token")
        if os.geteuid() != 0:  # root opens anything
            cases["unreadable"] = (write(d / "locked", SECRET + "\n", 0o000), "cannot be opened (EACCES)")
        return cases


class Reader(Dir):
    """read_token_file() and api_token() of both clients, in process."""

    @classmethod
    def setUpClass(cls):
        cls.modules = {name: load(name) for name in SOURCES}

    def each(self):
        for name, module in self.modules.items():
            with self.subTest(client=name):
                yield module

    def test_the_two_copies_are_the_same_text(self):
        blocks = {}
        for name, path in SOURCES.items():
            text = path.read_text()
            self.assertEqual((text.count(START), text.count(END)), (1, 1), name)
            blocks[name] = text[text.index(START):text.index(END)]
        self.assertEqual(blocks["bin/lesto"], blocks["mcp_server.py"])
        self.assertIn("def read_token_file(name):", blocks["bin/lesto"])
        self.assertIn("def api_token():", blocks["bin/lesto"])

    def test_reads_the_first_non_empty_line(self):
        for content in (SECRET, SECRET + "\n", f"\n\n  {SECRET}  \n", SECRET + "\r\n", f"\t{SECRET}\n{OTHER}\n",
                        f"{SECRET}\n# a note on a later line is ignored\n"):
            for module in self.each():
                with self.subTest(content=content.replace(SECRET, "<secret>")):
                    self.assertEqual(module.read_token_file(str(write(self.dir / "t", content))), SECRET)

    def test_mode_600_and_400_are_accepted(self):
        for mode in (0o600, 0o400):
            for module in self.each():
                self.assertEqual(module.read_token_file(str(write(self.dir / f"m{mode:o}", SECRET, mode))), SECRET)

    def test_a_symlinked_folder_above_the_file_is_fine(self):
        (self.dir / "realdir").mkdir(mode=0o700)
        write(self.dir / "realdir" / "token", SECRET + "\n")
        (self.dir / "linkdir").symlink_to(self.dir / "realdir")
        for module in self.each():
            self.assertEqual(module.read_token_file(str(self.dir / "linkdir" / "token")), SECRET)

    def test_a_leading_tilde_is_expanded(self):
        (self.dir / ".config" / "lesto").mkdir(parents=True)
        write(self.dir / ".config" / "lesto" / "agents-token", SECRET + "\n")
        for module in self.each():
            with mock.patch.dict(os.environ, {"HOME": str(self.dir)}):
                self.assertEqual(module.read_token_file("~/.config/lesto/agents-token"), SECRET)

    def test_every_refusal_names_the_path_and_never_the_content(self):
        cases = self.refusals()
        for module in self.each():
            for what, (path, reason) in cases.items():
                with self.subTest(what=what):
                    with self.assertRaises(module.TokenFileError) as caught:
                        module.read_token_file(str(path))
                    text = str(caught.exception)
                    self.assertIn(f"token file {path} (LESTO_TOKEN_FILE) {reason}", text)
                    for leak in (SECRET, SECRET[:9], SECRET[9:], OTHER):
                        self.assertNotIn(leak, text + repr(caught.exception))
                    self.assertIsNone(caught.exception.__cause__)
                    self.assertTrue(caught.exception.__suppress_context__ or caught.exception.__context__ is None,
                                    "no chained OSError in a traceback")

    def test_another_owner_is_refused(self):
        path = write(self.dir / "theirs", SECRET + "\n")
        me = os.geteuid()
        for module in self.each():
            with mock.patch.object(os, "geteuid", return_value=me + 1):
                with self.assertRaises(module.TokenFileError) as caught:
                    module.read_token_file(str(path))
            self.assertIn(f"token file {path} (LESTO_TOKEN_FILE) must be owned by the user running this "
                          f"(uid {me + 1}), not uid {me}", str(caught.exception))
            self.assertNotIn(SECRET, str(caught.exception))

    def test_a_fifo_does_not_hang_and_nothing_is_left_open(self):
        os.mkfifo(self.dir / "pipe", 0o600)
        (self.dir / "folder").mkdir()
        for module in self.each():
            before = len(os.listdir("/dev/fd"))
            for name in ("pipe", "folder"):
                with self.assertRaises(module.TokenFileError):
                    module.read_token_file(str(self.dir / name))
            self.assertEqual(len(os.listdir("/dev/fd")), before, "the descriptor is closed on a refusal")

    def env(self, **values):
        """os.environ for the block: none of the token settings but these."""
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ENV_NAMES:
            if name not in values:
                os.environ.pop(name, None)

    def test_neither_set_sends_nothing(self):
        self.env()
        for module in self.each():
            self.assertEqual(module.api_token(), "")
            self.assertEqual(module.auth_headers(), {})

    def test_the_file_is_used_when_the_environment_has_no_token(self):
        path = write(self.dir / "t", SECRET + "\n")
        for extra in ({}, {"LESTO_TOKEN": ""}, {"LESTO_TOKEN": "   "}):
            self.env(LESTO_TOKEN_FILE=str(path), **extra)
            for module in self.each():
                with self.subTest(extra=extra):
                    self.assertEqual(module.auth_headers(), {"Authorization": f"Bearer {SECRET}"})

    def test_the_environment_wins_and_the_file_is_not_opened(self):
        good = write(self.dir / "t", SECRET + "\n")
        for path in (good, self.dir / "missing", write(self.dir / "wide", SECRET, 0o644)):
            self.env(LESTO_TOKEN=OTHER, LESTO_TOKEN_FILE=str(path))
            for module in self.each():
                with self.subTest(file=path.name), mock.patch.object(module.os, "open",
                                                                     side_effect=AssertionError("opened")):
                    self.assertEqual(module.auth_headers(), {"Authorization": f"Bearer {OTHER}"})

    def test_the_older_token_variable_also_wins_over_a_file(self):
        self.env(BATON_TOKEN=OTHER, LESTO_TOKEN_FILE=str(self.dir / "missing"))
        for module in self.each():
            self.assertEqual(module.api_token(), OTHER)

    def test_the_pre_rename_name_of_the_setting_works(self):
        path = write(self.dir / "t", SECRET + "\n")
        self.env(BATON_TOKEN_FILE=str(path))
        for module in self.each():
            self.assertEqual(module.api_token(), SECRET)
        self.env(BATON_TOKEN_FILE=str(self.dir / "missing"), LESTO_TOKEN_FILE=str(path))  # the newest prefix wins
        for module in self.each():
            self.assertEqual(module.api_token(), SECRET)

    def test_a_blank_setting_is_no_setting(self):
        self.env(LESTO_TOKEN_FILE="  ")
        for module in self.each():
            self.assertEqual(module.api_token(), "")

    def test_a_broken_file_never_means_no_token(self):
        self.env(LESTO_TOKEN_FILE=str(self.dir / "missing"))
        mcp, cli = self.modules["mcp_server.py"], self.modules["bin/lesto"]
        with self.assertRaises(mcp.TokenFileError):
            mcp.auth_headers()
        with self.assertRaises(SystemExit) as caught:  # the CLI ends, as for its other errors
            cli.auth_headers()
        self.assertEqual(str(caught.exception.code),
                         f"error: token file {self.dir / 'missing'} (LESTO_TOKEN_FILE) does not exist")


def run_cli(*args, cmd=None, **env):
    return subprocess.run([*(cmd or [PYTHON, str(ROOT / "bin" / "lesto")]), *args], env=clean_env(**env),
                          capture_output=True, text=True, timeout=60)


def tool_call(id_, tool, /, **arguments):
    return {"jsonrpc": "2.0", "id": id_, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


def run_mcp(*messages, **env):
    """(responses by id, stderr) of one MCP server process fed these messages."""
    out = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input="".join(json.dumps(m) + "\n" for m in messages),
                         env=clean_env(**env), capture_output=True, text=True, timeout=60)
    return {r["id"]: r for r in map(json.loads, out.stdout.splitlines())}, out.stdout + out.stderr


class ClientsRefuse(Dir):
    """The two programs with a token file they cannot use. Nothing listens at LESTO_URL: the refusal comes before
    any request, so a reachable server is not needed and `server not reachable` would mean the file was skipped."""

    def setUp(self):
        super().setUp()
        self.url = f"http://127.0.0.1:{free_port()}"

    def test_the_cli_ends_with_the_reason_and_no_secret(self):
        for what, (path, reason) in self.refusals().items():
            with self.subTest(what=what):
                r = run_cli("projects", LESTO_URL=self.url, LESTO_TOKEN_FILE=str(path))
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertTrue(r.stderr.startswith(f"error: token file {path} (LESTO_TOKEN_FILE) {reason}"), r.stderr)
                self.assertEqual(len(r.stderr.splitlines()), 1, r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                for leak in (SECRET, SECRET[:9], SECRET[9:]):
                    self.assertNotIn(leak, r.stderr)

    def test_the_installed_command_refuses_the_same_way(self):
        path = write(self.dir / "wide", SECRET + "\n", 0o644)
        r = run_cli("--as", "backend-developer", "board", "TKT", cmd=[PYTHON, "-m", "lesto"], LESTO_URL=self.url,
                    LESTO_TOKEN_FILE=str(path), PYTHONPATH=str(ROOT))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"error: token file {path} (LESTO_TOKEN_FILE) is open to group or others (mode 644)", r.stderr)
        self.assertIn("chmod 600", r.stderr)
        self.assertNotIn(SECRET, r.stdout + r.stderr)

    def test_the_cli_reaches_for_the_server_when_the_environment_has_a_token(self):
        """LESTO_TOKEN wins: the unusable file is not looked at, so the command gets as far as the network."""
        r = run_cli("projects", LESTO_URL=self.url, LESTO_TOKEN=OTHER, LESTO_TOKEN_FILE=str(self.dir / "missing"))
        self.assertIn("server not reachable", r.stderr)
        self.assertNotIn("token file", r.stderr)
        self.assertNotIn(OTHER, r.stdout + r.stderr)

    def test_commands_that_open_the_database_never_read_the_file(self):
        """`lesto token create --local > FILE` must work with LESTO_TOKEN_FILE=FILE already set: the file does not
        exist yet, or is the empty one the shell just made."""
        empty = write(self.dir / "new-token", "")
        r = run_cli("token", "list", "--local", LESTO_URL=self.url, LESTO_TOKEN_FILE=str(empty),
                    LESTO_DB=str(self.dir / "no-such.db"), LESTO_DATA_DIR=str(self.dir))
        self.assertNotIn("token file", r.stdout + r.stderr)

    def test_help_says_which_one_wins(self):
        r = run_cli("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("LESTO_TOKEN_FILE names a file that holds the token", r.stdout)
        self.assertIn("If both are set, LESTO_TOKEN wins", r.stdout)
        r = run_cli("mcp", "--help", cmd=[PYTHON, "-m", "lesto"], PYTHONPATH=str(ROOT))
        self.assertIn("LESTO_TOKEN or LESTO_TOKEN_FILE", r.stderr)
        self.assertIn("LESTO_TOKEN wins when both are set", r.stderr)

    def test_the_mcp_server_starts_and_every_tool_call_says_why(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        for what, (path, reason) in self.refusals().items():
            with self.subTest(what=what):
                replies, output = run_mcp(init, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                                          tool_call(3, "list_projects"), tool_call(4, "get_ticket", key="TKT-1"),
                                          LESTO_URL=self.url, LESTO_TOKEN_FILE=str(path))
                self.assertEqual(replies[1]["result"]["serverInfo"]["name"], "lesto")
                self.assertTrue(replies[2]["result"]["tools"])
                for id_ in (3, 4):
                    result = replies[id_]["result"]
                    self.assertTrue(result["isError"])
                    self.assertEqual(result["content"][0]["text"].split(" (LESTO_TOKEN_FILE) ")[0],
                                     f"Error: token file {path}")
                    self.assertIn(reason, result["content"][0]["text"])
                self.assertIn(f"lesto mcp: token file {path} (LESTO_TOKEN_FILE) {reason}", output, "said at startup")
                self.assertNotIn("Traceback", output)
                self.assertNotIn("not reachable", output, "nothing was sent")
                for leak in (SECRET, SECRET[:9], SECRET[9:]):
                    self.assertNotIn(leak, output)


class Session:
    """One MCP server process spoken to one message at a time, as a client does over a long session."""

    def __init__(self, **env):
        self.proc = subprocess.Popen([PYTHON, str(ROOT / "mcp_server.py")], env=clean_env(**env), text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.seen, self.n = "", 0

    def call(self, tool, /, **arguments):
        self.n += 1
        self.proc.stdin.write(json.dumps(tool_call(self.n, tool, **arguments)) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        self.seen += line
        return json.loads(line)["result"]

    def close(self):
        """Everything the process wrote, on both streams."""
        out, err = self.proc.communicate(timeout=30)  # closes stdin, which ends the server
        self.seen += out + err
        return self.seen

    def abandon(self):
        """For a test that failed half-way: nothing of ours stays running or open."""
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.communicate()


class WithAUser(unittest.TestCase):
    """A board with a user account answers 401 without a token (ADR-0017). The clients get theirs from a file."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server(extra_env=FAST)
        cls.addClassCleanup(cls.srv.cleanup)
        cls.srv.start()
        cls.local("user", "add", "owner", "--admin", "--local", "--password-stdin", stdin=PW + "\n")
        cls.config = cls.srv.dir / "home" / ".config" / "lesto"
        cls.config.mkdir(parents=True, mode=0o700)
        cls.file = cls.config / "agents-token"
        cls.secret = cls.new_token("agents", "write")
        write(cls.file, cls.secret + "\n")
        cls.secrets = {cls.secret}

    @classmethod
    def local(cls, *args, stdin=None):
        """`bin/lesto ... --local` on the throwaway server's own database; its standard output."""
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "lesto"), *args], input=stdin, env=cls.srv.env(),
                           cwd=cls.srv.dir, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, f"lesto {' '.join(args)} -> {r.returncode}\n{r.stderr}"
        return r.stdout

    @classmethod
    def new_token(cls, name, scope):
        secret = cls.local("token", "create", name, "--scope", scope, "--local").strip()
        assert secret.startswith("lsto_") and "\n" not in secret, "the secret alone on standard output"
        return secret

    def setUp(self):
        write(self.file, self.secret + "\n")

    def assert_no_secret(self, *texts):
        for text in texts:
            for secret in self.secrets:
                self.assertNotIn(secret, text)

    def cli(self, *args, **env):
        return run_cli(*args, LESTO_URL=self.srv.url, LESTO_ACTOR="cli-test", **env)

    def mcp(self, *messages, **env):
        return run_mcp(*messages, LESTO_URL=self.srv.url, LESTO_ACTOR="mcp-test", **env)

    def test_without_a_token_the_board_answers_401(self):
        r = self.cli("projects")
        self.assertEqual(r.returncode, 1)
        self.assertIn("LESTO_TOKEN_FILE", r.stderr, "the hint names the file setting too")
        replies, _ = self.mcp(tool_call(1, "list_projects"))
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertIn("LESTO_TOKEN_FILE", replies[1]["result"]["content"][0]["text"])

    def test_the_mcp_server_works_from_the_file(self):
        replies, output = self.mcp(
            tool_call(1, "create_project", key="TF", name="Token file"),
            tool_call(2, "create_ticket", project="TF", title="made through the MCP server", actor="backend-developer"),
            tool_call(3, "move_ticket", key="TF-1", status="in_progress", actor="backend-developer"),
            tool_call(4, "add_comment", key="TF-1", body="from a token file", actor="qa-manual-engineer"),
            tool_call(5, "get_ticket", key="TF-1"), tool_call(6, "list_projects"),
            LESTO_TOKEN_FILE=str(self.file))
        for id_, reply in replies.items():
            self.assertFalse(reply["result"].get("isError"), (id_, reply))
        ticket = json.loads(replies[5]["result"]["content"][0]["text"])
        self.assertEqual((ticket["key"], ticket["status"]), ("TF-1", "in_progress"))
        self.assertEqual([c["author"] for c in ticket["comments"]], ["qa-manual-engineer"],
                         "TKT-320: a service token's agent keeps its name")
        self.assert_no_secret(output, self.srv.log())
        # the service token's name is the principal; `actor` still names the agent
        r = self.srv_get("/api/v1/events?project=TF")
        actors = [e["actor"] for e in r["items"]]
        self.assertIn({"principal": "agents", "agent": "backend-developer", "display": "backend-developer", "service": True}, actors)
        self.assertIn({"principal": "agents", "agent": "qa-manual-engineer", "display": "qa-manual-engineer", "service": True}, actors)

    def srv_get(self, path):
        import urllib.request
        req = urllib.request.Request(self.srv.url + path, headers={"Authorization": f"Bearer {self.secret}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())

    def test_the_cli_works_from_the_file(self):
        r = self.cli("project-add", "TC", "From the CLI", LESTO_TOKEN_FILE=str(self.file))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "created project TC"), r.stderr)
        r = self.cli("--as", "backend-developer", "add", "TC", "a ticket", LESTO_TOKEN_FILE=str(self.file))
        self.assertIn("created TC-1", r.stdout)
        r = run_cli("projects", cmd=[PYTHON, "-m", "lesto"], LESTO_URL=self.srv.url, PYTHONPATH=str(ROOT),
                    BATON_TOKEN_FILE=str(self.file))
        self.assertIn("From the CLI", r.stdout)
        self.assert_no_secret(r.stdout + r.stderr, self.srv.log())

    def test_a_tilde_path_as_claude_mcp_add_would_pass_it(self):
        """`-e LESTO_TOKEN_FILE=~/.config/lesto/agents-token` reaches the server unexpanded: no shell saw it."""
        replies, output = self.mcp(tool_call(1, "list_projects"), HOME=str(self.srv.dir / "home"),
                                   LESTO_TOKEN_FILE="~/.config/lesto/agents-token")
        self.assertFalse(replies[1]["result"].get("isError"), replies[1])
        self.assert_no_secret(output)

    def test_the_environment_wins_over_the_file(self):
        wrong = "lsto_" + "wr0ng" * 8
        self.secrets.add(wrong)
        r = self.cli("projects", LESTO_TOKEN=wrong, LESTO_TOKEN_FILE=str(self.file))
        self.assertEqual(r.returncode, 1, "the valid file is not used when LESTO_TOKEN is set")
        self.assertIn("invalid token", r.stderr)
        self.assert_no_secret(r.stdout + r.stderr)
        replies, output = self.mcp(tool_call(1, "list_projects"), LESTO_TOKEN=wrong, LESTO_TOKEN_FILE=str(self.file))
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertIn("invalid token", replies[1]["result"]["content"][0]["text"])
        self.assert_no_secret(output)
        missing = str(self.config / "missing")
        r = self.cli("projects", LESTO_TOKEN=self.secret, LESTO_TOKEN_FILE=missing)
        self.assertEqual(r.returncode, 0, r.stderr)
        replies, output = self.mcp(tool_call(1, "list_projects"), LESTO_TOKEN=self.secret, LESTO_TOKEN_FILE=missing)
        self.assertFalse(replies[1]["result"].get("isError"), replies[1])
        self.assert_no_secret(r.stdout + r.stderr, output)

    def test_a_wrong_token_in_the_file_is_401_and_not_shown(self):
        wrong = "lsto_" + "n0tavalidtoken" * 3
        self.secrets.add(wrong)
        write(self.file, wrong + "\n")
        r = self.cli("projects", LESTO_TOKEN_FILE=str(self.file))
        self.assertEqual(r.returncode, 1)
        self.assertIn("invalid token", r.stderr)
        replies, output = self.mcp(tool_call(1, "list_projects"), LESTO_TOKEN_FILE=str(self.file))
        self.assertIn("invalid token", replies[1]["result"]["content"][0]["text"])
        self.assert_no_secret(r.stdout + r.stderr, output, self.srv.log())

    def test_a_scope_too_small_is_403_and_the_token_stays_hidden(self):
        reader = self.new_token("reader", "read")
        self.secrets.add(reader)
        path = write(self.config / "reader-token", reader + "\n", 0o400)
        replies, output = self.mcp(tool_call(1, "list_projects"), tool_call(2, "create_project", key="NO", name="no"),
                                   LESTO_TOKEN_FILE=str(path))
        self.assertFalse(replies[1]["result"].get("isError"), replies[1])
        self.assertTrue(replies[2]["result"]["isError"])
        self.assertIn("write scope", replies[2]["result"]["content"][0]["text"])
        self.assert_no_secret(output)

    def test_a_running_mcp_server_follows_the_file(self):
        """Rotation and repair without restarting the client: the file is read for every request."""
        session = Session(LESTO_URL=self.srv.url, LESTO_TOKEN_FILE=str(self.file))
        self.addCleanup(session.abandon)
        self.assertFalse(session.call("list_projects").get("isError"))
        os.chmod(self.file, 0o644)                                   # someone widened it
        text = session.call("list_projects")["content"][0]["text"]
        self.assertIn(f"Error: token file {self.file} (LESTO_TOKEN_FILE) is open to group or others (mode 644)", text)
        os.chmod(self.file, 0o600)
        self.assertFalse(session.call("list_projects").get("isError"))
        rotated = self.new_token("agents-2", "write")                # rotation: a new token in the same file
        self.secrets.add(rotated)
        write(self.file, rotated + "\n")
        self.assertFalse(session.call("create_project", key="ROT", name="after rotation").get("isError"))
        self.assertEqual({e["actor"]["principal"] for e in self.srv_get("/api/v1/events?project=ROT")["items"]},
                         {"agents-2"})
        os.unlink(self.file)
        text = session.call("list_projects")["content"][0]["text"]
        self.assertEqual(text, f"Error: token file {self.file} (LESTO_TOKEN_FILE) does not exist")
        write(self.file, self.secret + "\n")
        self.assertFalse(session.call("list_projects").get("isError"))
        self.assert_no_secret(session.close(), self.srv.log())

    def test_the_file_as_the_documented_commands_make_it(self):
        """docs/operating.md: mkdir -m 700, then (umask 077; lesto token create ... --local > FILE)."""
        folder = self.srv.dir / "documented" / "lesto"
        script = ('mkdir -p -m 700 "$1" && (umask 077; "$2" "$3" token create documented --scope read --local '
                  '> "$1/agents-token")')
        r = subprocess.run(["sh", "-c", script, "sh", str(folder), PYTHON, str(ROOT / "bin" / "lesto")],
                           env=self.srv.env(), cwd=self.srv.dir, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        made = folder / "agents-token"
        self.secrets.add(made.read_text().strip())
        self.assertEqual((stat.S_IMODE(folder.stat().st_mode), stat.S_IMODE(made.stat().st_mode)), (0o700, 0o600))
        self.assert_no_secret(r.stdout + r.stderr)
        r = self.cli("projects", LESTO_TOKEN_FILE=str(made))
        self.assertEqual(r.returncode, 0, r.stderr)


class Documented(unittest.TestCase):
    def test_the_docs_describe_the_setting(self):
        reference = (ROOT / "docs" / "reference.md").read_text()
        operating = (ROOT / "docs" / "operating.md").read_text()
        mcp = (ROOT / "docs" / "mcp.md").read_text()
        for needle in ("### Token files (TKT-264)", "**`LESTO_TOKEN` wins.**", "mode `600` or `400`",
                       "first non-empty line", "mkdir -p -m 700 ~/.config/lesto",
                       "error: token file <path> (LESTO_TOKEN_FILE) <reason>"):
            self.assertIn(needle, reference)
        for needle in ("### Token files for scripts and agents", "mkdir -p -m 700 ~/.config/lesto", "umask 077",
                       '-e LESTO_TOKEN_FILE="$HOME/.config/lesto/agents-token" --', "`~/.claude.json`",
                       "A set `LESTO_TOKEN`\nstill wins over the file"):
            self.assertIn(needle, operating)
        for needle in ("| `LESTO_TOKEN_FILE` |", 'claude mcp add --scope user lesto -e LESTO_TOKEN_FILE="$HOME/',
                       "If `LESTO_TOKEN` is also set, it wins"):
            self.assertIn(needle, mcp)
        for doc in (reference, operating, mcp):  # no example hands the secret to `claude mcp add` any more
            self.assertNotIn("-e LESTO_TOKEN=lsto_... --", doc)


if __name__ == "__main__":
    unittest.main()
