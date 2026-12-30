"""`lesto setup --first-admin` (lesto/first_admin.py, TKT-257; ADR-0017 §7): the first administrator of a new install.

Everything runs on temp directories with a Layout of the test's own, a pretend uid and a scripted console, as
tests/test_setup_wizard.py does. The database is a real SQLite file at head, migrated once per class with
`lesto db upgrade` in a throwaway data dir and copied for each test; the account is written by the real
`lesto user add --local`, which the step starts as a child process. No server, no /etc, no data/ and no port.
"""
import ast
import contextlib
import io
import os
import secrets as stdlib_secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from harness import PYTHON, ROOT, assert_safe, clean_env

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto import accounts, first_admin, setup as wizard  # noqa: E402

CANARY = f"CANARY-{stdlib_secrets.token_hex(8)}-pass"   # the password of every test: it must show up nowhere
STEP = ["--first-admin"]


def migrate(data_dir):
    """A database at head in `data_dir`, made the way an operator would (`lesto db upgrade`)."""
    env = clean_env(LESTO_DATA_DIR=data_dir)
    r = subprocess.run([PYTHON, "-I", str(ROOT / "server.py"), "db", "upgrade"], env=env, cwd=data_dir,
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr


class Recorder:
    """subprocess.run, remembering what each child was given."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), dict(kw)))
        return subprocess.run(argv, **kw)


class StepCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = assert_safe(tempfile.mkdtemp(prefix="lesto-first-admin-template-"))
        cls.addClassCleanup(shutil.rmtree, cls.template, True)
        migrate(cls.template)

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-first-admin-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.layout = wizard.Layout(config=self.tmp / "etc" / "lesto" / "config.env",
                                    password=self.tmp / "etc" / "lesto" / "db-password",
                                    data_dir=self.tmp / "var" / "lib" / "lesto",
                                    config_owner=None, log_file=self.tmp / "log" / "server.log")
        self.data = self.layout.data_dir
        self.data.mkdir(parents=True)
        (self.tmp / "log").mkdir()
        shutil.copy2(self.template / "lesto.db", self.data / "lesto.db")
        self.runner = Recorder()
        self.prompts = []

    def step(self, argv=(), stdin="", root=True, secret=None, env=None):
        out, err = io.StringIO(), io.StringIO()
        console = wizard.Console(stdin=io.StringIO(stdin), secret=secret)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wizard.main(STEP + list(argv), layout=self.layout, root=root, console=console,
                               environ=clean_env(**(env or {})), runner=self.runner)
        return code, out.getvalue(), err.getvalue()

    def users(self):
        """(username, role, password hash) of every user, read straight from the file."""
        with contextlib.closing(sqlite3.connect(f"file:{self.data / 'lesto.db'}?mode=ro", uri=True)) as conn:
            return conn.execute("SELECT username, role, password_hash FROM users ORDER BY id").fetchall()

    def user_cli(self, *args, password=None):
        env = clean_env(LESTO_DATA_DIR=self.data, LESTO_CONFIG_FILE=self.layout.config)
        return subprocess.run([PYTHON, "-I", str(ROOT / "server.py"), "user", *args, "--local"], env=env, cwd=self.tmp,
                              input=None if password is None else password + "\n", capture_output=True, text=True,
                              timeout=180)

    def assert_no_secret(self, *texts):
        for text in texts:
            self.assertNotIn(CANARY, text)
        for path in self.tmp.rglob("*"):
            if path.is_file():
                self.assertNotIn(CANARY.encode(), path.read_bytes(), f"the password is in {path}")
        for argv, kw in self.runner.calls:
            self.assertNotIn(CANARY, " ".join(argv), "the password is an argument")
            self.assertNotIn(CANARY, " ".join(f"{k}={v}" for k, v in kw["env"].items()), "the password is in the environment")


class Interactive(StepCase):
    def test_piped_answers_create_an_admin_who_can_log_in_with_that_password(self):
        code, out, err = self.step(stdin=f"ada\n{CANARY}\n{CANARY}\n")
        self.assertEqual(code, 0, out + err)
        (name, role, stored), = self.users()
        self.assertEqual((name, role), ("ada", "admin"))
        self.assertTrue(accounts.verify_password(CANARY, stored))
        self.assertIn("created user 'ada' (admin)", out)
        self.assertIn("First administrator (blank to skip): ", out)
        self.assertTrue((self.data / "users-exist").exists(), "lesto user add leaves the marker (ADR-0017 §6)")
        self.assert_no_secret(out, err)

    def test_the_prompts_say_what_a_first_user_changes_and_come_in_order(self):
        code, out, _ = self.step(stdin=f"ada\n{CANARY}\n{CANARY}\n")
        self.assertEqual(code, 0)
        self.assertIn("Once a user exists the board asks for a login", out)
        order = [out.index(p) for p in ("First administrator (blank to skip)", "Password for ada", "Again: ")]
        self.assertEqual(order, sorted(order))

    def test_a_blank_name_skips_and_names_the_commands(self):
        code, out, err = self.step(stdin="\n")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.users(), [])
        self.assertIn("sudo lesto setup --first-admin", out)
        self.assertIn("sudo lesto user add NAME --admin --local", out)
        self.assertEqual([a[a.index("user") + 1] for a, _ in self.runner.calls], ["list"], "only the question, no write")

    def test_it_is_skipped_without_a_question_when_a_user_exists(self):
        self.assertEqual(self.user_cli("add", "grace", "--password-stdin", password="an earlier password").returncode, 0)
        code, out, err = self.step(stdin="")   # no input at all: any prompt would end the run with exit 3
        self.assertEqual(code, 0, out + err)
        self.assertIn("A user already exists", out)
        self.assertNotIn("First administrator (blank to skip)", out)
        self.assertEqual([u[0] for u in self.users()], ["grace"])

    def test_two_passwords_that_differ_are_asked_again_from_the_name(self):
        code, out, err = self.step(stdin=f"ada\n{CANARY}\n{CANARY}-typo\nada\n{CANARY}\n{CANARY}\n")
        self.assertEqual(code, 0, out + err)
        self.assertIn("the two passwords differ", out)
        self.assertEqual(out.count("First administrator (blank to skip)"), 2)
        (name, _role, stored), = self.users()
        self.assertEqual(name, "ada")
        self.assertTrue(accounts.verify_password(CANARY, stored))
        self.assertFalse(accounts.verify_password(CANARY + "-typo", stored))
        self.assert_no_secret(out, err)

    def test_a_mismatch_can_be_left_with_a_blank_name_and_nothing_is_created(self):
        code, out, _ = self.step(stdin=f"ada\n{CANARY}\nsomething else entirely\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.users(), [])

    def test_a_name_or_password_the_rules_refuse_is_asked_again_in_the_commands_words(self):
        code, out, err = self.step(stdin=f"bad name\n{CANARY}\n{CANARY}\nada\nshort\nshort\nlocal\n{CANARY}\n{CANARY}\n"
                                         f"ada\n{CANARY}\n{CANARY}\n")
        self.assertEqual(code, 0, out + err)
        self.assertIn("username must start with a letter or digit", out)
        self.assertIn("password must be at least 12 characters", out)
        self.assertIn("'local' is a reserved name", out)
        self.assertNotIn("refusing:", out)
        self.assertEqual([u[:2] for u in self.users()], [("ada", "admin")])
        self.assert_no_secret(out, err)

    def test_a_name_that_looks_like_an_option_never_reaches_the_command(self):
        code, out, _ = self.step(stdin="--role\n\n")
        self.assertEqual(code, 0)
        self.assertIn("starts with a letter or a digit", out)
        self.assertEqual([a[a.index("user") + 1] for a, _ in self.runner.calls], ["list"])

    def test_both_passwords_go_through_the_hidden_reader_and_are_never_echoed(self):
        asked = []

        def secret(prompt):
            asked.append(prompt)
            return CANARY

        code, out, err = self.step(stdin="ada\n", secret=secret)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(asked), 2)
        self.assertIn("Password for ada", asked[0])
        self.assertEqual(asked[1], "Again: ")
        self.assert_no_secret(out, err, *asked)

    def test_end_of_input_is_exit_3_and_nothing_is_created(self):
        for stdin in ("", "ada\n", f"ada\n{CANARY}\n"):
            with self.subTest(stdin=stdin.replace(CANARY, "<password>")):
                code, out, err = self.step(stdin=stdin)
                self.assertEqual(code, 3, out + err)
                self.assertIn("no more input", err)
                self.assertEqual(self.users(), [])


class Unattended(StepCase):
    def test_admin_and_password_stdin_create_the_admin_without_a_prompt(self):
        code, out, err = self.step(["--admin", "ada", "--password-stdin"], stdin=CANARY + "\n")
        self.assertEqual(code, 0, out + err)
        (name, role, stored), = self.users()
        self.assertEqual((name, role), ("ada", "admin"))
        self.assertTrue(accounts.verify_password(CANARY, stored))
        self.assertNotIn("blank to skip", out)
        self.assertNotIn("Password", out)
        self.assert_no_secret(out, err)

    def test_the_password_is_the_first_line_as_it_is(self):
        spaced = f"  {CANARY} with spaces  "
        code, out, err = self.step(["--admin", "ada", "--password-stdin", "--unattended"], stdin=spaced + "\r\nmore\n")
        self.assertEqual(code, 0, out + err)
        self.assertTrue(accounts.verify_password(spaced, self.users()[0][2]))

    def test_it_is_skipped_when_a_user_exists_and_the_password_is_not_used(self):
        self.assertEqual(self.user_cli("add", "grace", "--password-stdin", password="an earlier password").returncode, 0)
        code, out, err = self.step(["--admin", "ada", "--password-stdin"], stdin=CANARY + "\n")
        self.assertEqual(code, 0, out + err)
        self.assertIn("A user already exists", out)
        self.assertEqual([u[0] for u in self.users()], ["grace"])
        self.assert_no_secret(out, err)

    def test_unattended_alone_creates_nothing_and_prints_the_one_command(self):
        code, out, err = self.step(["--unattended"], stdin="")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.users(), [])
        self.assertIn("No user exists yet", out)
        self.assertIn("sudo lesto setup --first-admin", out)

    def test_the_note_says_what_is_open_until_then_from_the_installs_own_settings(self):
        """TKT-335: a service install requires accounts unless the operator chose local only, so the note follows
        config.env: closed (the token command for agents), open (and how to close it), or unreadable (neutral)."""
        token = "sudo lesto token create admin --scope admin --local"
        closed = "answers nothing but its login page, and the lesto command and agents on this machine need a token"
        open_ = "works on this machine without a login"
        self.layout.config.parent.mkdir(parents=True)
        for lines, want, absent in ((["LESTO_PORT=7700", "LESTO_AUTH=accounts"], closed, open_),
                                    # duplicate lines: the server takes the FIRST of a key, and so does the note
                                    (["LESTO_AUTH=Accounts", "LESTO_AUTH=none"], closed, open_),
                                    (["LESTO_AUTH=none", "LESTO_AUTH=accounts"], open_, closed),
                                    (["BATON_AUTH=none", "LESTO_AUTH=accounts"], closed, open_),   # newest prefix
                                    (["LESTO_AUTH=none", "BATON_AUTH=accounts"], open_, closed),
                                    (["TICKETING_AUTH=accounts"], closed, open_),
                                    (["LESTO_REQUIRE_TOKEN=0", "LESTO_REQUIRE_TOKEN=1"], open_, closed),
                                    (["BATON_REQUIRE_TOKEN=on"], closed, open_),
                                    (["LESTO_PUBLIC_URL=http://localhost:7700",
                                      "LESTO_PUBLIC_URL=https://lesto.example.com"], open_, closed),
                                    (["LESTO_AUTH=whatever"], closed, open_),
                                    (["LESTO_REQUIRE_TOKEN=1"], closed, open_),
                                    (["LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1"], closed, open_),
                                    (["LESTO_PUBLIC_URL=https://lesto.example.com"], closed, open_),
                                    (["LESTO_PUBLIC_URL=not a url"], closed, open_),
                                    (["LESTO_PORT=7700"], open_, closed),
                                    (["# LESTO_AUTH=accounts", "LESTO_AUTH=none"], open_, closed),
                                    (["LESTO_PUBLIC_URL=https://board.tail0a1b2c.ts.net"], open_, closed)):
            with self.subTest(lines=lines):
                self.layout.config.write_text("\n".join(lines) + "\n")
                for argv, stdin in ((["--unattended"], ""), ([], "\n")):
                    code, out, err = self.step(argv, stdin=stdin)
                    self.assertEqual(code, 0, out + err)
                    self.assertIn("No user exists yet, so nobody can sign in", out)
                    self.assertIn("sudo lesto setup --first-admin", out)
                    self.assertIn(want, out)
                    self.assertNotIn(absent, out)
                    self.assertEqual(token in out, want is closed)
                    if want is open_:
                        self.assertIn(f"{self.layout.config} does not set LESTO_AUTH=accounts", out)
                        self.assertIn("sudo lesto setup", out)
        self.layout.config.unlink()     # no settings file: say both, claim neither
        code, out, err = self.step(["--unattended"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("a server whose settings require accounts", out)
        self.assertEqual(self.users(), [])

    def test_a_refused_name_or_password_is_exit_2_with_the_rule(self):
        for name, password, words in (("bad name", CANARY, "username must start"), ("ada", "short", "at least 12"),
                                      ("local", CANARY, "reserved name")):
            with self.subTest(name=name):
                code, out, err = self.step(["--admin", name, "--password-stdin"], stdin=password + "\n")
                self.assertEqual(code, 2, out + err)
                self.assertIn(words, err)
                self.assertEqual(self.users(), [])
                self.assert_no_secret(out, err)

    def test_no_password_on_stdin_is_exit_3(self):
        code, _out, err = self.step(["--admin", "ada", "--password-stdin"], stdin="")
        self.assertEqual(code, 3)
        self.assertEqual(self.users(), [])

    def test_flags_that_do_not_fit_are_exit_2_before_anything_runs(self):
        for argv, words in ((["--admin", "ada"], "--password-stdin"), (["--password-stdin"], "--admin NAME"),
                            (["--admin", "", "--password-stdin"], "user name"),
                            (["--admin=--role", "--password-stdin"], "user name")):
            with self.subTest(argv=argv):
                code, out, err = self.step(argv, stdin=CANARY + "\n")
                self.assertEqual(code, 2, out + err)
                self.assertIn(words, err)
                self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.users(), [])

    def test_the_password_is_never_a_flag_or_an_answers_key(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wizard.main(STEP + ["--admin", "ada", "--password", CANARY], layout=self.layout, root=True,
                               console=wizard.Console(stdin=io.StringIO("")), environ={}, runner=self.runner)
        self.assertEqual(code, 2)
        self.assertNotIn(CANARY, out.getvalue() + err.getvalue(), "an unknown argument is never quoted back")
        self.assertIn("a password is never an argument", err.getvalue())
        self.assertEqual(self.runner.calls, [])
        self.assertFalse([k for k in wizard.KNOWN_KEYS if "ADMIN" in k], "no LESTO_SETUP_ key carries the admin")
        answers = self.tmp / "answers.env"
        answers.write_text("LESTO_SETUP_DB=sqlite\n")
        code, _out, err = self.step(["--unattended", "--answers-file", str(answers)])
        self.assertEqual(code, 2)
        self.assertIn("--answers-file", err)


class Refusals(StepCase):
    def test_not_root_is_exit_2_and_nothing_runs(self):
        code, out, err = self.step(stdin=f"ada\n{CANARY}\n{CANARY}\n", root=False)
        self.assertEqual(code, 2)
        self.assertIn("must run as root", err)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.users(), [])

    def test_a_database_that_does_not_exist_yet_is_exit_2_and_the_data_dir_stays_empty(self):
        (self.data / "lesto.db").unlink()
        for argv, stdin in (([], f"ada\n{CANARY}\n{CANARY}\n"), (["--unattended"], ""),
                            (["--admin", "ada", "--password-stdin"], CANARY + "\n")):
            with self.subTest(argv=argv):
                code, out, err = self.step(argv, stdin=stdin)
                self.assertEqual(code, 2, out + err)
                self.assertIn("not at the current schema", err)
                self.assertIn("once Lesto has started: sudo lesto setup --first-admin", err)
                self.assertNotIn("blank to skip", out)
                self.assertEqual(list(self.data.iterdir()), [], "nothing is created: the first start makes the database")
                self.assert_no_secret(out, err)

    def test_the_admin_flags_without_first_admin_are_refused_and_the_settings_are_not_written(self):
        for argv in (["--admin", "ada", "--password-stdin"], ["--unattended", "--admin", "ada"],
                     ["--unattended", "--password-stdin"]):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = wizard.main(argv, layout=self.layout, root=True, runner=self.runner,
                                       console=wizard.Console(stdin=io.StringIO(CANARY + "\n")), environ={})
                self.assertEqual(code, 2)
                self.assertIn("belong to --first-admin", err.getvalue())
                self.assertFalse(self.layout.config.exists())
        self.assertEqual(self.runner.calls, [])

    def test_the_step_writes_no_settings(self):
        code, _out, _err = self.step(["--admin", "ada", "--password-stdin"], stdin=CANARY + "\n")
        self.assertEqual(code, 0)
        self.assertFalse(self.layout.config.parent.exists(), "only the configuration run writes /etc/lesto")


class TheChild(StepCase):
    """What the child process is given: the install's paths and nothing of the caller's, the password on stdin only."""

    def test_the_environment_names_this_install_and_drops_the_callers_settings(self):
        elsewhere = self.tmp / "elsewhere"
        code, out, err = self.step(["--admin", "ada", "--password-stdin"], stdin=CANARY + "\n",
                                   env={"LESTO_DATA_DIR": elsewhere, "LESTO_DB": elsewhere / "x.db", "BATON_DB": "y",
                                        "TICKETING_DB": "z", "LESTO_CONFIG_FILE": elsewhere / "c.env"})
        self.assertEqual(code, 0, out + err)
        self.assertFalse(elsewhere.exists())
        self.assertEqual([u[0] for u in self.users()], ["ada"])
        for argv, kw in self.runner.calls:
            env = kw["env"]
            self.assertEqual({k: v for k, v in env.items() if k.startswith(("LESTO_", "BATON_", "TICKETING_"))},
                             {"LESTO_DATA_DIR": str(self.data), "LESTO_CONFIG_FILE": str(self.layout.config),
                              "LESTO_LOG_FILE": str(self.layout.log_file)})
            self.assertEqual(kw["umask"], 0o077)
            self.assertEqual(kw["cwd"], "/")
            self.assertEqual(argv[-1], "--local")
        add_argv, add_kw = self.runner.calls[-1]
        self.assertEqual(add_argv[add_argv.index("user"):], ["user", "add", "ada", "--admin", "--password-stdin", "--local"])
        self.assertEqual(add_kw["input"], CANARY + "\n")
        self.assert_no_secret(out, err)

    def test_nothing_is_logged(self):
        code, out, err = self.step(stdin=f"ada\n{CANARY}\n{CANARY}\n")
        self.assertEqual(code, 0, out + err)
        self.assert_no_secret(out, err)     # walks every file under the temp dir, the log file and the database too
        log = self.layout.log_file
        self.assertNotIn("ada", log.read_text() if log.exists() else "")

    def test_a_failing_command_is_exit_1_and_its_message_never_holds_the_password(self):
        def broken(argv, **kw):
            if "add" in argv:
                return types.SimpleNamespace(returncode=1, stdout="", stderr=f"error: disk on fire near {kw['input'].strip()}\n")
            return subprocess.run(argv, **kw)

        self.runner = broken
        for argv, stdin in ((["--admin", "ada", "--password-stdin"], CANARY + "\n"), ([], f"ada\n{CANARY}\n{CANARY}\n")):
            with self.subTest(argv=argv):
                code, out, err = self.step(argv, stdin=stdin)
                self.assertEqual(code, 1, out + err)
                self.assertIn("disk on fire near [password]", err)
                self.assertNotIn(CANARY, out + err)


class DataOwner(unittest.TestCase):
    """The write runs as the account that owns the data directory (the design's rule; a root-owned lesto.db-wal is
    TKT-214's failure). Root itself is not available to a test, so the switch is checked on what the child is given."""

    def setUp(self):
        self.layout = wizard.Layout(config=Path("/etc/lesto/config.env"), password=Path("/etc/lesto/db-password"),
                                    data_dir=Path("/var/lib/lesto"), service_user="lesto", service_group="lesto",
                                    log_file=Path("/var/log/lesto/server.log"))
        self.account = types.SimpleNamespace(pw_uid=987, pw_gid=986, pw_dir="/var/lib/lesto")

    def lookup(self, name):
        if name != "lesto":
            raise KeyError(name)
        return self.account

    def test_root_becomes_the_service_account_with_its_groups_and_home(self):
        with mock.patch.object(first_admin.os, "getgrouplist", return_value=[986, 44]) as groups:
            got = first_admin.switch_to(self.layout, 0, lookup=self.lookup)
        groups.assert_called_once_with("lesto", 986)
        self.assertEqual(got, {"user": 987, "group": 986, "extra_groups": [986, 44],
                               "env_update": {"HOME": "/var/lib/lesto", "USER": "lesto", "LOGNAME": "lesto"}})

    def test_the_service_account_itself_needs_no_switch(self):
        self.assertEqual(first_admin.switch_to(self.layout, 987, lookup=self.lookup), {})

    def test_anyone_else_is_refused_with_the_command(self):
        with self.assertRaises(first_admin.Refused) as cm:
            first_admin.switch_to(self.layout, 501, lookup=self.lookup)
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("sudo lesto setup --first-admin", str(cm.exception))
        self.assertIn("/var/lib/lesto", str(cm.exception))

    def test_an_unknown_service_account_is_refused(self):
        layout = wizard.Layout(config=self.layout.config, password=self.layout.password, data_dir=self.layout.data_dir,
                               service_user="nobody-here")
        with self.assertRaises(first_admin.Refused) as cm:
            first_admin.switch_to(layout, 0, lookup=self.lookup)
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("run the installer first", str(cm.exception))

    def test_every_command_of_a_run_as_root_is_started_as_the_service_account(self):
        calls = []

        def runner(argv, **kw):
            calls.append((argv, kw))
            return types.SimpleNamespace(returncode=0, stdout="", stderr="created user 'ada' (admin) in x\n")

        args = types.SimpleNamespace(admin="ada", password_stdin=True, unattended=True)
        console = wizard.Console(stdin=io.StringIO(CANARY + "\n"))
        out = io.StringIO()
        with mock.patch.object(first_admin.pwd, "getpwnam", self.lookup), \
                mock.patch.object(first_admin.os, "getgrouplist", return_value=[986]), \
                contextlib.redirect_stdout(out):
            code = first_admin.run(args, self.layout, True, console, {"PATH": "/usr/bin", "LESTO_DB": "/root/x.db"},
                                   euid=0, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual([a[a.index("user") + 1] for a, _ in calls], ["list", "add"])
        for argv, kw in calls:
            self.assertEqual((kw["user"], kw["group"], kw["extra_groups"]), (987, 986, [986]))
            self.assertEqual(kw["env"], {"PATH": "/usr/bin", "LESTO_DATA_DIR": "/var/lib/lesto",
                                         "LESTO_CONFIG_FILE": "/etc/lesto/config.env",
                                         "LESTO_LOG_FILE": "/var/log/lesto/server.log",
                                         "HOME": "/var/lib/lesto", "USER": "lesto", "LOGNAME": "lesto"})
            self.assertNotIn(CANARY, " ".join(argv))
        self.assertEqual(calls[1][1]["input"], CANARY + "\n")

    def test_the_default_layout_names_the_log_file_of_each_platform(self):
        self.assertEqual(str(wizard.default_layout("linux").log_file), "/var/log/lesto/server.log")
        self.assertEqual(str(wizard.default_layout("darwin").log_file), "/Library/Logs/Lesto/server.log")


class Promises(unittest.TestCase):
    SOURCE = ROOT / "lesto" / "first_admin.py"

    def test_stdlib_only_and_no_server_import(self):
        tree = ast.parse(self.SOURCE.read_text())
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(imported, {"os", "pwd", "subprocess", "sys", "pathlib", "lesto"})
        # of this package only configfile and publicurl (TKT-335: what does config.env say, read as the server
        # reads it, and is its address a public one?), both stdlib only
        own = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module == "lesto" for a in n.names}
        self.assertEqual(own, {"configfile", "publicurl"})
        for module, allowed in (("publicurl", {"ipaddress", "re", "urllib"}), ("configfile", set())):
            other = ast.parse((ROOT / "lesto" / f"{module}.py").read_text())
            names = {a.name.split(".")[0] for n in ast.walk(other) if isinstance(n, ast.Import) for a in n.names}
            names |= {(n.module or "").split(".")[0] for n in ast.walk(other) if isinstance(n, ast.ImportFrom)}
            self.assertEqual(names, allowed, module)

    def test_one_place_starts_a_process_and_the_password_is_only_its_input(self):
        tree = ast.parse(self.SOURCE.read_text())
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "runner"]
        self.assertEqual(len(calls), 1)
        self.assertNotIn("shell", {k.arg for k in calls[0].keywords})
        self.assertIn("input", {k.arg for k in calls[0].keywords})
        text = self.SOURCE.read_text()
        for word in ("os.system", "Popen", "getpass", "open(", "write_text", "write_bytes"):
            self.assertNotIn(word, text.split('"""', 2)[2], f"{word}: the step asks through the console and writes no file")

    def test_the_configuration_run_names_the_step_and_starts_no_process(self):
        tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-first-admin-cfg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        import test_setup_wizard
        base = test_setup_wizard.free_range()
        layout = wizard.Layout(config=tmp / "etc" / "config.env", password=tmp / "etc" / "db-password",
                               data_dir=tmp / "data", config_owner=None, port_range=(base, base + 3))

        def never(*a, **kw):
            raise AssertionError("the configuration run started a process")

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wizard.main(["--unattended"], layout=layout, root=True, console=wizard.Console(stdin=io.StringIO("")),
                               environ={}, runner=never)
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("sudo lesto setup --first-admin", out.getvalue())
        self.assertFalse((tmp / "data").exists())

    def test_through_the_command_it_is_exit_2_without_root(self):
        if os.geteuid() == 0:
            self.skipTest("this checks the refusal of a normal user")
        r = subprocess.run([PYTHON, "-m", "lesto", "setup", "--first-admin", "--unattended"], cwd=ROOT, env=clean_env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("must run as root", r.stderr)

    def test_help_shows_both_forms(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(wizard.main(["--help"]), 0)
        self.assertIn("--first-admin [--admin NAME --password-stdin | --unattended]", out.getvalue())


if __name__ == "__main__":
    unittest.main()
