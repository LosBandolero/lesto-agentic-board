"""`lesto setup`, the configuration wizard (lesto/setup.py, TKT-196, ADR-0013 §5), and LESTO_CONFIG_FILE.

Everything runs on temp directories with a Layout of the test's own (the wizard has no environment override of its
paths, so there is nothing a test could point at /etc by mistake) and a pretend uid; the PostgreSQL connection test
is the real dbrules.check_postgres on a scripted fake connection (tests/test_dbrules.py's FakeServer), so no
database, no /etc, no data/ and no port 7777 is involved. Ports are random free ones.
"""
import ast
import contextlib
import errno
import fcntl
import hashlib
import io
import json
import os
import random
import re
import secrets as stdlib_secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import harness
from harness import (PYTHON, ROOT, Server, assert_safe, bound_socket, clean_env, free_port,
                     time_wait_port)

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto import secrets as secret_files, setup as wizard  # noqa: E402
from lesto.storage import dbrules, durability  # noqa: E402
from test_dbrules import INSERT_PROJECT, FakeServer, run_sql  # noqa: E402

CANARY = f"CANARY-{stdlib_secrets.token_hex(8)}"
SETUP_PY = ROOT / "lesto" / "setup.py"
UNATTENDED = ["--unattended"]


FALLBACK_BASES = (20000, 32000)  # below the ephemeral ranges of Linux (32768..) and macOS (49152..)


def free_range(n=4, port=free_port, is_free=wizard.port_free, rng=random):
    """The first port of n consecutive free ports on 127.0.0.1 (random, never 7777).

    macOS hands out ephemeral ports in sequence up to 65535, so for hundreds of calls in a row `port()` can
    return one with no room for n ports above it; such an attempt draws its base from FALLBACK_BASES instead of
    being thrown away (TKT-219)."""
    for _ in range(200):
        base = port()
        if base + n - 1 > 65535:
            base = rng.randrange(*FALLBACK_BASES)
        ports = range(base, base + n)
        if harness.PROD_PORT not in ports and all(is_free(p) for p in ports):
            return base
    raise RuntimeError("no free port range")


@contextlib.contextmanager
def listening(port):
    """Hold `port` with a listener, bound as port_free() binds (harness.bound_socket, TKT-270)."""
    with contextlib.closing(bound_socket(port)) as s:
        yield s


def all_listening(stack, base, n=4):
    """Listeners on base..base+n-1, closed with `stack` (a contextlib.ExitStack)."""
    return [stack.enter_context(listening(base + i)) for i in range(n)]


def good_pg(**over):
    """The connection test of a healthy, empty PostgreSQL 15 (the real rules on a fake connection)."""
    return lambda p: dbrules.check_postgres(p, connect=lambda _p: FakeServer(**over))


class WizardCase(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-wizard-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = free_range()
        self.layout = wizard.Layout(config=self.tmp / "etc" / "lesto" / "config.env",
                                    password=self.tmp / "etc" / "lesto" / "db-password",
                                    data_dir=self.tmp / "var" / "lib" / "lesto",
                                    config_owner=None, port_range=(self.base, self.base + 3))
        self.config, self.password, self.data = self.layout.config, self.layout.password, self.layout.data_dir

    def run_wizard(self, argv=(), stdin="", env=None, root=True, pg=None, layout=None, access="\n"):
        """`access` answers the wizard's last question (TKT-335: open without a login?), so a test that is not
        about it gives the other answers only and gets Enter there: the default. A run that ends earlier never
        reads it."""
        out, err = io.StringIO(), io.StringIO()
        console = wizard.Console(stdin=io.StringIO(stdin + access))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wizard.main(list(argv), layout=layout or self.layout, root=root, console=console,
                               environ=env or {}, pg_check=pg or good_pg())
        self.last = (out.getvalue(), err.getvalue())
        return code, out.getvalue(), err.getvalue()

    def unattended(self, answers=None, file_lines=(), **kw):
        """Run --unattended with `answers` in the environment (LESTO_SETUP_ prefix added) and `file_lines` in an
        answers file."""
        argv = list(UNATTENDED)
        if file_lines:
            path = self.tmp / "answers.env"
            path.write_text("\n".join(file_lines) + "\n")
            path.chmod(0o600)
            argv += ["--answers-file", str(path)]
        env = {wizard.PREFIX + k: str(v) for k, v in (answers or {}).items()}
        return self.run_wizard(argv, env=env, **kw)

    def pg_answers(self, **over):
        pw = self.tmp / "pw"
        pw.write_text(CANARY + "\n")
        pw.chmod(0o600)
        a = dict(DB="postgresql", PG_HOST="db.example.net", PG_PASSWORD_FILE=pw, PORT=self.base)
        a.update(over)
        return {k: v for k, v in a.items() if v is not None}

    def tree(self):
        """Everything the wizard could have written: under etc/ and var/ (the test's own input files are elsewhere)."""
        return sorted(str(p.relative_to(self.tmp)) for top in ("etc", "var") for p in (self.tmp / top).rglob("*"))

    def config_lines(self):
        return self.config.read_text().splitlines()

    def assertNothingWritten(self, before):
        self.assertEqual(self.tree(), before)

    def assertNoCanary(self, *texts):
        for t in texts:
            self.assertNotIn(CANARY, t)
        if self.config.exists():
            self.assertNotIn(CANARY, self.config.read_text())


# ------------------------------------------------------------------------------------------------ interactive

class InteractiveSqlite(WizardCase):
    def test_defaults_everywhere_writes_the_minimum(self):
        code, out, err = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 0, err)
        lines = self.config_lines()
        self.assertRegex(lines[0], r"^# written by lesto setup \S+ \d{4}-\d\d-\d\d; edit and restart with: sudo lesto service restart$")
        # sqlite and loopback need no other key; a service install requires accounts (TKT-335)
        self.assertEqual(lines[1:], [f"LESTO_PORT={self.base}", "LESTO_AUTH=accounts"])
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
        self.assertFalse(self.password.exists())
        self.assertFalse(self.data.exists(), "the wizard never touches the data dir")
        self.assertIn("Nothing was started", out)
        self.assertIn("sudo lesto token create admin --scope admin --local", out,
                      "with accounts the lesto command and agents need a token: the command is printed, not run")

    def test_the_public_address_is_written_and_says_accounts_are_required(self):
        code, out, err = self.run_wizard(stdin="\n\n\nhttps://Lesto.Example.com/\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}", "LESTO_AUTH=accounts",
                                                   "LESTO_PUBLIC_URL=https://Lesto.Example.com"])
        self.assertIn("Public web address (blank if none): ", out)
        self.assertIn("requires accounts from its first start", out)
        self.assertIn("sudo lesto user add NAME --admin --local", out)
        self.assertNotIn("assword", out + err, "the wizard never asks for a user's password")
        self.assertEqual(err, "")

    def test_a_blank_public_address_writes_no_key(self):
        code, out, err = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertNotIn("LESTO_PUBLIC_URL", self.config.read_text())
        self.assertNotIn("requires accounts from its first start", out)

    def test_a_bare_name_is_asked_again_and_http_is_warned_about(self):
        code, out, err = self.run_wizard(stdin="\n\n\nlesto.example.com\nhttp://lesto.example.com\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("must be a web address that starts with https://"), 1)
        self.assertEqual(self.config_lines()[-1], "LESTO_PUBLIC_URL=http://lesto.example.com")
        self.assertIn("http, not https", err)
        self.assertIn("requires accounts from its first start", out)

    def test_a_tailnet_or_loopback_address_is_written_without_the_accounts_note(self):
        for url in ("https://board.tail0a1b2c.ts.net", "http://localhost:7777"):
            with self.subTest(url=url):
                code, out, err = self.run_wizard(stdin=f"\n\n\n{url}\n")
                self.assertEqual(code, 0, err)
                self.assertEqual(self.config_lines()[-1], f"LESTO_PUBLIC_URL={url}")
                self.assertNotIn("requires accounts from its first start", out)
                self.assertEqual(err, "")

    def test_an_existing_public_address_is_the_default_and_none_removes_it(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text(f"LESTO_PORT={self.base}\nLESTO_PUBLIC_URL=https://lesto.example.com\nLESTO_STUCK_DAYS=5\n")
        code, out, err = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertIn("public web address: https://lesto.example.com", out)
        self.assertIn("Public web address (blank if none) [https://lesto.example.com]: ", out)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}", "LESTO_AUTH=accounts",
                                                   "LESTO_PUBLIC_URL=https://lesto.example.com", "LESTO_STUCK_DAYS=5"])
        code, out, err = self.run_wizard(stdin="\n\n\nnone\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}", "LESTO_AUTH=accounts", "LESTO_STUCK_DAYS=5"],
                         "taking the public address away does not open the board (TKT-335)")

    def test_a_public_address_beside_auth_none_is_warned_about(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("LESTO_AUTH=none\n")
        code, _, err = self.run_wizard(stdin="\n\n\nhttps://lesto.example.com\n")
        self.assertEqual(code, 0, err)
        self.assertIn("sets LESTO_AUTH=none, and Lesto refuses to start", err)
        code, _, err = self.run_wizard(stdin="\n\n\nhttps://board.tail0a1b2c.ts.net\n", access="yes\n")
        self.assertEqual((code, err), (0, ""))

    def test_prompts_come_in_the_adrs_order(self):
        code, out, _ = self.run_wizard(stdin="sqlite\n\nloopback\n\n")
        self.assertEqual(code, 0)
        positions = [out.index(w) for w in ("Database (sqlite or postgresql)", "Port [", "Network (loopback or all)",
                                              "Public web address (blank if none)")]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("Data dir", out, "the paths are fixed, not asked")

    def test_the_default_port_is_the_first_free_one_in_the_range(self):
        with listening(self.base):
            code, out, _ = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.config_lines()[1], f"LESTO_PORT={self.base + 1}")
        self.assertIn(f"Port [{self.base + 1}]", out)

    def test_a_typed_port_in_use_is_asked_again_and_a_bad_one_too(self):
        with listening(self.base + 2) as busy:
            taken = busy.getsockname()[1]
            code, out, _ = self.run_wizard(stdin=f"\n{taken}\nabc\n80\n{self.base + 3}\n\n\n")
        self.assertEqual(code, 0)
        self.assertIn(f"port {taken} is in use", out)
        self.assertEqual(out.count("the port must be a number from 1024 to 65535"), 2)
        self.assertEqual(self.config_lines()[1], f"LESTO_PORT={self.base + 3}")

    def test_network_all_warns_plainly_writes_the_two_keys_and_makes_no_token(self):
        code, out, err = self.run_wizard(stdin="\n\nall\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}", "LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1",
                                                   "LESTO_AUTH=accounts"])
        for text in (out, err):
            self.assertIn("does not encrypt the connection", text)
        self.assertIn("Tailscale Serve or a reverse proxy", out)
        self.assertIn("sudo lesto token create admin --scope admin --local", out, "the command is printed, not run")
        self.assertFalse((self.data).exists())

    def test_an_invalid_database_or_network_answer_asks_again(self):
        code, out, _ = self.run_wizard(stdin="mysql\n\n\nelsewhere\n\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("must be sqlite or postgresql"), 1)
        self.assertEqual(out.count("must be loopback or all"), 1)

    def test_end_of_input_is_an_abort_with_nothing_written(self):
        before = self.tree()
        code, _, err = self.run_wizard(stdin="\n")
        self.assertEqual(code, 3)
        self.assertIn("nothing was written", err)
        self.assertNothingWritten(before)

    def test_sqlite_data_dir_problems_are_shown_and_can_be_aborted(self):
        self.data.parent.mkdir(parents=True)
        self.data.write_text("a file where the data dir should be")
        before = self.tree()
        code, out, _ = self.run_wizard(stdin="\na\n")
        self.assertEqual(code, 2)
        self.assertIn("exists and is not a directory", out)
        self.assertNothingWritten(before)


class InteractivePostgres(WizardCase):
    def answers(self, host="db.example.net", port="", name="", user="", password=CANARY, ssl=""):
        return f"postgresql\n{host}\n{port}\n{name}\n{user}\n{password}\n{ssl}\n"

    def test_the_full_flow_writes_a_url_without_the_password_and_a_0600_password_file(self):
        seen = []

        def pg(p):
            seen.append(p)
            return good_pg()(p)
        code, out, err = self.run_wizard(stdin=self.answers() + f"{self.base}\nloopback\n\n", pg=pg)
        self.assertEqual(code, 0, err)
        self.assertEqual((seen[0].host, seen[0].port, seen[0].name, seen[0].user, seen[0].sslmode),
                         ("db.example.net", 5432, "lesto", "lesto", "require"))
        self.assertEqual(self.config_lines()[1:], [
            f"LESTO_PORT={self.base}",
            "LESTO_AUTH=accounts",
            "LESTO_DATABASE_URL=postgresql://lesto@db.example.net:5432/lesto?sslmode=require",
            f"LESTO_DB_PASSWORD_FILE={self.password}"])
        self.assertEqual(self.password.read_text(), CANARY + "\n")
        self.assertEqual(self.password.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
        self.assertNoCanary(out, err)
        self.assertIn("  ok  driver", out)

    def test_the_sslmode_default_is_prefer_for_localhost_and_require_elsewhere(self):
        _, out, _ = self.run_wizard(stdin=self.answers(host="localhost", ssl="") + f"{self.base}\n\n\n")
        self.assertIn("(disable, allow, prefer, require, verify-ca, verify-full) [prefer]", out)
        self.assertIn("sslmode=prefer", self.config.read_text())
        shutil.rmtree(self.config.parent)
        _, out, _ = self.run_wizard(stdin=self.answers(host="db.example.net") + f"{self.base}\n\n\n")
        self.assertIn("[require]", out)

    def test_verify_full_asks_for_the_ca_file(self):
        ca = self.tmp / "ca.pem"
        ca.write_text("-----BEGIN CERTIFICATE-----\n")
        code, out, _ = self.run_wizard(stdin=self.answers(ssl="verify-full") + f"{ca}\n{self.base}\n\n\n")
        self.assertEqual(code, 0)
        self.assertIn(f"sslmode=verify-full&sslrootcert={ca}", self.config.read_text())

    def test_a_failed_test_offers_retry_and_a_second_try_goes_through(self):
        calls = []

        def pg(p):
            calls.append(p.password)
            return good_pg(version_num="140000", version="14.1")(p) if len(calls) == 1 else good_pg()(p)
        stdin = self.answers() + "r\n" + self.answers()[len("postgresql\n"):] + f"{self.base}\n\n\n"
        code, out, err = self.run_wizard(stdin=stdin, pg=pg)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 2)
        self.assertIn("PostgreSQL 14 is too old; Lesto needs PostgreSQL 15 or newer.", out)
        self.assertTrue(self.config.exists())
        self.assertNoCanary(out, err)

    def test_back_returns_to_the_database_question_and_sqlite_can_be_chosen(self):
        bad = good_pg(version_num="140000", version="14.1")
        code, out, _ = self.run_wizard(stdin=self.answers() + f"b\nsqlite\n{self.base}\n\n\n", pg=bad)
        self.assertEqual(code, 0)
        self.assertNotIn("LESTO_DATABASE_URL", self.config.read_text())
        self.assertFalse(self.password.exists(), "a failed test must leave no password file behind")

    def test_abort_after_a_failed_test_is_exit_3_and_nothing_is_written(self):
        before = self.tree()
        code, out, err = self.run_wizard(stdin=self.answers() + "a\n", pg=good_pg(version_num="140000", version="14.1"))
        self.assertEqual(code, 3)
        self.assertIn("aborted: nothing was written", err)
        self.assertNothingWritten(before)
        self.assertNoCanary(out, err)

    def test_a_refused_database_aborts_with_exit_2(self):
        before = self.tree()
        foreign = good_pg(tables=["customers", "orders"])
        code, out, _ = self.run_wizard(stdin=self.answers() + "a\n", pg=foreign)
        self.assertEqual(code, 2)
        self.assertIn("already holds tables that are not Lesto's", out)
        self.assertNothingWritten(before)

    def test_invalid_input_is_a_retry_not_a_connection_attempt(self):
        called = []
        code, out, _ = self.run_wizard(stdin=self.answers(name="bad name!") + "a\n", pg=lambda p: called.append(p))
        self.assertEqual((code, called), (2, []))
        self.assertIn("The PostgreSQL database name must start with a letter", out)

    def test_the_password_prompt_is_not_echoed_and_goes_through_the_hidden_reader(self):
        asked = []
        console = wizard.Console(stdin=io.StringIO("postgresql\ndb.example.net\n\n\n\n\n\n" + f"{self.base}\n\n\n\n"),
                                 secret=lambda prompt: asked.append(prompt) or CANARY)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wizard.main([], layout=self.layout, root=True, console=console, environ={}, pg_check=good_pg())
        self.assertEqual(code, 0)
        self.assertEqual(asked, ["Password: "])
        self.assertNoCanary(out.getvalue(), err.getvalue())

    def test_a_used_sqlite_board_blocks_postgres_until_the_word_is_typed(self):
        self.data.mkdir(parents=True)
        shutil.copy(self.template(), self.data / "lesto.db")
        run_sql(self.data / "lesto.db", INSERT_PROJECT)
        digest = hashlib.sha256((self.data / "lesto.db").read_bytes()).hexdigest()
        code, out, _ = self.run_wizard(stdin=self.answers() + "\nb\nsqlite\n\n\n\n")
        self.assertEqual(code, 0)
        self.assertIn("already holds a board", out)
        self.assertIn("docs/runbooks/move-to-postgres.md", out)
        self.assertNotIn("LESTO_DATABASE_URL", self.config.read_text())
        shutil.rmtree(self.config.parent)
        code, out, _ = self.run_wizard(stdin=self.answers() + f"{wizard.ACK_WORD}\n{self.base}\n\n\n")
        self.assertEqual(code, 0, out)
        self.assertIn("LESTO_DATABASE_URL=postgresql://", self.config.read_text())
        self.assertEqual(hashlib.sha256((self.data / "lesto.db").read_bytes()).hexdigest(), digest)

    def template(self):
        if not hasattr(InteractivePostgres, "_template"):
            InteractivePostgres._template = Path(tempfile.mkdtemp(prefix="lesto-wizard-tpl-")) / "head.db"
            from lesto.storage import runner
            runner.ensure_schema(self._template, log=lambda *_: None)
            self.addClassCleanup(shutil.rmtree, self._template.parent, True)
        return self._template


class Rerun(WizardCase):
    """Re-running shows the current values (password masked), changes only what is edited, keeps config.env.bak."""

    def first_postgres(self, **over):
        code, _, err = self.unattended(self.pg_answers(**over))
        self.assertEqual(code, 0, err)

    def test_it_shows_the_current_values_and_never_the_password(self):
        self.first_postgres()
        code, out, err = self.run_wizard(stdin="\n" + "\n" * 4 + "\n\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertIn("Current settings", out)
        self.assertIn("postgresql, lesto@db.example.net:5432/lesto", out)
        self.assertNoCanary(out, err)

    def test_enter_keeps_every_answer_and_the_password(self):
        self.first_postgres()
        before = self.config_lines()[1:]
        code, _, err = self.run_wizard(stdin="\n\n\n\n\n\n\n\n\n\n", pg=good_pg())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], before)
        self.assertEqual(self.password.read_text(), CANARY + "\n")

    def test_the_previous_file_is_kept_as_bak_and_other_lines_are_preserved(self):
        self.first_postgres()
        with open(self.config, "a") as fh:
            fh.write("# my note\nLESTO_MIRROR_DIR=/mnt/nas/lesto\n")
        old = self.config.read_bytes()
        code, _, err = self.run_wizard(stdin="sqlite\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.layout.backup.read_bytes(), old)
        self.assertEqual(self.layout.backup.stat().st_mode & 0o777, 0o644)
        text = self.config.read_text()
        self.assertIn("# my note\nLESTO_MIRROR_DIR=/mnt/nas/lesto\n", text)
        self.assertNotIn("LESTO_DATABASE_URL", text)
        self.assertEqual(text.count("# written by lesto setup"), 1)

    def test_switching_to_sqlite_removes_the_password_file_with_a_note_on_the_tickets(self):
        self.first_postgres()
        self.assertTrue(self.password.exists())
        code, out, err = self.run_wizard(stdin="sqlite\n\n\n\n")
        self.assertEqual(code, 0)
        self.assertFalse(self.password.exists())
        self.assertIn("they stay in the PostgreSQL database", err)
        self.assertIn(f"removed {self.password}", out)

    def test_a_managed_elsewhere_password_file_line_is_left_alone(self):
        self.first_postgres()
        elsewhere = self.tmp / "vault" / "pw"
        elsewhere.parent.mkdir()
        elsewhere.write_text("from-the-vault\n")
        elsewhere.chmod(0o600)
        self.config.write_text(self.config.read_text().replace(f"LESTO_DB_PASSWORD_FILE={self.password}",
                                                               f"LESTO_DB_PASSWORD_FILE={elsewhere}"))
        self.password.unlink()
        code, out, err = self.run_wizard(stdin="\n\n\n\n\n\n\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertIn(f"LESTO_DB_PASSWORD_FILE={elsewhere}", self.config.read_text())
        self.assertFalse(self.password.exists(), "no second password file next to a managed-elsewhere one")
        self.assertEqual(elsewhere.read_text(), "from-the-vault\n")

    def test_the_configured_port_is_kept_when_it_is_still_free(self):
        self.assertEqual(self.unattended({"PORT": self.base + 2})[0], 0)
        code, out, _ = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.config_lines()[1], f"LESTO_PORT={self.base + 2}")

    def test_database_settings_written_by_hand_are_refused_by_name(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("LESTO_DB_HOST=db.example.net\nLESTO_PORT=7700\n")
        before = self.tree()
        code, _, err = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 2)
        self.assertIn("LESTO_DB_HOST", err)
        self.assertNothingWritten(before)

    def test_a_non_postgres_database_url_is_refused(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("LESTO_DATABASE_URL=mysql://u@h/db\n")
        code, _, err = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 2)
        self.assertIn("LESTO_DATABASE_URL", err)


# ------------------------------------------------------------------------------------------------ access (TKT-335)

QUESTION = ("Open without a login on this machine only? Only choose this if nothing, no proxy or tunnel, forwards "
            "to this port (yes or no)")
TAILNET_QUESTION = wizard.ACCESS_QUESTION_TAILNET
EXPLICIT = "answer yes (keep it open) or no (require accounts)"
AUTH = "LESTO_AUTH=accounts"
TOKEN_CMD = "sudo lesto token create admin --scope admin --local"
ADMIN_CMD = "sudo lesto setup --first-admin"


class AccessCase(WizardCase):
    def existing(self, *lines):
        """A config.env from before TKT-335 (or edited by hand): the port, then `lines`."""
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text("\n".join(["# written by lesto setup 0.6.8 2026-12-01; edit and restart with: sudo "
                                          "lesto service restart", f"LESTO_PORT={self.base}", *lines]) + "\n")
        self.config.chmod(0o644)

    def body(self):
        return self.config_lines()[1:]


class InteractiveAccess(AccessCase):
    """The wizard's last question: a service install requires accounts unless the operator says otherwise."""

    def test_the_question_its_default_and_what_enter_writes(self):
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\n")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(QUESTION + " [no]: ", out)
        self.assertLess(out.index("Public web address (blank if none)"), out.index(QUESTION), "it is the last question")
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH])
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
        self.assertIn("Access: accounts are required (LESTO_AUTH=accounts)", out)
        self.assertIn(f"Nobody can sign in yet: once Lesto is running, {ADMIN_CMD}", out)
        self.assertIn(TOKEN_CMD, out, "agents on this machine need a token: the command is named")
        self.assertIn("LESTO_TOKEN_FILE", out)
        self.assertFalse(self.data.exists(), "no token and no user is made here: the data dir is untouched")

    def test_every_accepted_answer(self):
        for answer, closed in (("no", True), ("n", True), ("NO", True), ("accounts", True), (" No ", True),
                               ("yes", False), ("y", False), ("Yes", False), ("local-only", False),
                               ("LOCAL-ONLY", False)):
            with self.subTest(answer=answer):
                if self.config.exists():
                    self.config.unlink()
                code, out, err = self.run_wizard(stdin="\n\n\n\n", access=answer + "\n")
                self.assertEqual(code, 0, err)
                self.assertEqual(self.body(), [f"LESTO_PORT={self.base}"] + ([AUTH] if closed else []))

    def test_anything_else_is_asked_again(self):
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="maybe\nlocal\nopen\n1\nyes\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.count("answer yes or no"), 4)
        self.assertEqual(out.count(QUESTION), 5)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}"])

    def test_yes_writes_no_auth_line_and_says_what_that_means(self):
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="yes\n")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}"], "local only is the file of before TKT-335")
        self.assertIn("Access: without a login, on this machine only, while the board has no user", out)
        self.assertIn("put nothing in front of this port", out)
        self.assertIn("answers 401 to a request that shows it came through a proxy", out)
        self.assertNotIn("Nobody can sign in yet", out)
        self.assertNotIn("token create", out, "token-free on loopback: no token command")
        self.assertIn(f"First administrator (the board then asks for a login), once Lesto is running: {ADMIN_CMD}", out)

    def test_end_of_input_at_the_question_writes_nothing(self):
        before = self.tree()
        code, _, err = self.run_wizard(stdin="\n\n\n\n", access="")
        self.assertEqual(code, 3)
        self.assertIn("nothing was written", err)
        self.assertNothingWritten(before)

    def test_it_is_not_asked_with_a_public_address_or_network_all(self):
        for stdin, why, extra in (("\n\n\nhttps://lesto.example.com\n", "a public web address",
                                   ["LESTO_PUBLIC_URL=https://lesto.example.com"]),
                                  ("\n\nall\n\n", "network all", [])):
            with self.subTest(why=why):
                if self.config.exists():
                    self.config.unlink()
                code, out, err = self.run_wizard(stdin=stdin, access="yes\n")  # the "yes" is never read
                self.assertEqual(code, 0, err)
                self.assertNotIn(QUESTION, out)
                self.assertIn(f"Access: accounts are required with {why}", out)
                self.assertIn(AUTH, self.body())
                self.assertEqual(self.body()[-len(extra):] if extra else [], extra)

    def test_a_tailnet_address_asks_in_its_own_words_and_a_loopback_one_in_the_usual_ones(self):
        """`tailscale serve` is a proxy, and the one this answer is for: with a *.ts.net address the question must
        not say "no proxy or tunnel". Funnel and any other proxy are ruled out in the question and in the note."""
        self.assertEqual(TAILNET_QUESTION, "Open without a login for the people on your tailnet, with `tailscale "
                                           "serve`? Never with Tailscale Funnel or another proxy (yes or no)")
        code, out, err = self.run_wizard(stdin="\n\n\nhttps://board.tail0a1b2c.ts.net\n", access="yes\n")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(TAILNET_QUESTION + " [no]: ", out)
        self.assertNotIn(QUESTION, out)
        self.assertNotIn("no proxy or tunnel", out)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_PUBLIC_URL=https://board.tail0a1b2c.ts.net"])
        self.assertIn("every device on your tailnet that reaches it through `tailscale serve`", out)
        self.assertIn("Tailscale Funnel makes the board public: before you turn Funnel on", out)
        self.assertIn("LESTO_AUTH=accounts", out)
        self.assertNotIn("put nothing in front of this port", out)
        self.config.unlink()
        code, out, err = self.run_wizard(stdin="\n\n\nhttps://board.tail0a1b2c.ts.net\n", access="\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH, "LESTO_PUBLIC_URL=https://board.tail0a1b2c.ts.net"],
                         "the default is no here too")
        self.config.unlink()
        code, out, err = self.run_wizard(stdin="\n\n\nhttp://localhost:7777\n", access="yes\n")
        self.assertEqual(code, 0, err)
        self.assertIn(QUESTION + " [no]: ", out)
        self.assertNotIn(TAILNET_QUESTION, out)
        self.assertIn("put nothing in front of this port", out)
        self.assertNotIn("Funnel", out)

    def test_the_tailnet_note_unattended_and_the_tailnet_question_on_an_open_config(self):
        code, out, err = self.unattended({"ACCESS": "local-only", "PUBLIC_URL": "https://board.tail0a1b2c.ts.net"})
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Tailscale Funnel makes the board public", out)
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\nyes\n")   # open, so no default
        self.assertEqual(code, 0, err)
        self.assertIn(TAILNET_QUESTION + ": ", out)
        self.assertNotIn(TAILNET_QUESTION + " [", out)
        self.assertEqual(out.count(TAILNET_QUESTION), 2)

    def test_the_order_of_the_managed_lines(self):
        code, _, err = self.run_wizard(stdin=f"postgresql\ndb.example.net\n\n\n\n{CANARY}\n\n\nall\n"
                                             "https://lesto.example.com\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [
            f"LESTO_PORT={self.base}", "LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1", AUTH,
            "LESTO_DATABASE_URL=postgresql://lesto@db.example.net:5432/lesto?sslmode=require",
            f"LESTO_DB_PASSWORD_FILE={self.password}", "LESTO_PUBLIC_URL=https://lesto.example.com"])

    def test_with_a_database_already_there_it_does_not_claim_nobody_can_sign_in(self):
        self.data.mkdir(parents=True)
        from lesto.storage import runner
        runner.ensure_schema(self.data / "lesto.db", log=lambda *_: None)   # a board that has started once
        code, out, err = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertNotIn("Nobody can sign in yet", out, "the wizard never opens the database: it cannot know")
        self.assertIn(f"If the board has no user yet, nobody can sign in: once Lesto is running, {ADMIN_CMD}", out)


class RerunAccess(AccessCase):
    """Running the wizard again, and the upgrade: a config.env that exists is never closed without an answer."""

    def test_the_current_settings_show_the_access(self):
        self.existing()
        _, out, _ = self.run_wizard(stdin="\n\n\n\n", access="yes\n")
        self.assertIn("  access: without a login on this machine while the board has no user", out)
        self.existing(AUTH)
        _, out, _ = self.run_wizard(stdin="\n\n\n\n")
        self.assertIn("  access: accounts required", out)

    def test_enter_keeps_accounts_and_the_file_is_the_same(self):
        self.assertEqual(self.run_wizard(stdin="\n\n\n\n")[0], 0)
        before = self.body()
        self.assertIn(AUTH, before)
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\n")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(QUESTION + " [no]: ", out)
        self.assertEqual(self.body(), before)
        self.assertEqual(self.body().count(AUTH), 1)

    def test_an_open_config_gets_no_default_enter_asks_again_and_yes_keeps_it(self):
        """Never silently lock a running board out, never silently leave it open: on a file that leaves the board
        open the question has no default, and only a typed yes or no ends it."""
        self.existing("LESTO_STUCK_DAYS=5")
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\n\n  \nyes\n")
        self.assertEqual(code, 0, err)
        self.assertIn(f"warning: {self.config} has no LESTO_AUTH=accounts line", out)
        self.assertIn("The next question has no default", out)
        self.assertLess(out.index("has no LESTO_AUTH=accounts line"), out.index(QUESTION))
        self.assertIn(QUESTION + ": ", out)
        self.assertNotIn(QUESTION + " [", out, "no default is offered")
        self.assertEqual(out.count(QUESTION), 4)
        self.assertEqual(out.count(EXPLICIT), 3)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_STUCK_DAYS=5"])
        self.assertIn("Access: without a login, on this machine only", out)

    def test_enter_alone_on_an_open_config_never_writes(self):
        self.existing("LESTO_STUCK_DAYS=5")
        old = self.config.read_bytes()
        before = self.tree()
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\n\n\n")   # and then the input ends
        self.assertEqual(code, 3)
        self.assertIn("nothing was written", err)
        self.assertNothingWritten(before)
        self.assertEqual(self.config.read_bytes(), old)

    def test_no_on_a_config_from_before_closes_it(self):
        self.existing("LESTO_STUCK_DAYS=5")
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="no\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH, "LESTO_STUCK_DAYS=5"])
        self.assertIn("Access: accounts are required", out)
        self.assertIn(TOKEN_CMD, out)
        self.assertEqual(self.layout.backup.read_text().count("LESTO_AUTH"), 0, "the old file is the .bak")

    def test_yes_removes_an_accounts_line(self):
        self.existing(AUTH, "LESTO_STUCK_DAYS=5")
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="yes\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_STUCK_DAYS=5"])

    def test_a_line_written_by_hand_is_kept_as_written_when_the_answer_agrees(self):
        for line, answer, prompt in (("LESTO_AUTH=none", "yes\n", ": "), ("LESTO_AUTH=Accounts", "\n", " [no]: "),
                                     ("LESTO_AUTH=", "y\n", ": "),
                                     ("LESTO_AUTH=whatever", "\n", " [no]: ")):   # unknown: accounts, as the server
            with self.subTest(line=line):
                self.existing(line)
                code, out, err = self.run_wizard(stdin="\n\n\n\n", access=answer)
                self.assertEqual(code, 0, err)
                self.assertIn(QUESTION + prompt, out)
                self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", line])

    def test_no_replaces_auth_none(self):
        self.existing("LESTO_AUTH=none")
        code, _, err = self.run_wizard(stdin="\n\n\n\n", access="no\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH])

    def test_require_token_counts_as_accounts_and_yes_says_it_is_still_closed(self):
        self.existing("LESTO_REQUIRE_TOKEN=1")
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\n")
        self.assertEqual(code, 0, err)
        self.assertIn(QUESTION + " [no]: ", out)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_REQUIRE_TOKEN=1"])
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="yes\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_REQUIRE_TOKEN=1"])
        self.assertIn("also sets LESTO_REQUIRE_TOKEN", out)

    def test_adding_a_public_address_to_a_config_from_before_writes_accounts(self):
        """Nothing changes for anyone now (the address requires accounts by itself), and taking the address away
        later does not open the board."""
        self.existing()
        code, out, err = self.run_wizard(stdin="\n\n\nhttps://lesto.example.com\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH, "LESTO_PUBLIC_URL=https://lesto.example.com"])

    def test_auth_none_beside_a_public_address_keeps_the_line_and_the_warning(self):
        self.existing("LESTO_AUTH=none")
        code, out, err = self.run_wizard(stdin="\n\n\nhttps://lesto.example.com\n")
        self.assertEqual(code, 0)
        self.assertIn("sets LESTO_AUTH=none, and Lesto refuses to start", err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_AUTH=none",
                                       "LESTO_PUBLIC_URL=https://lesto.example.com"])
        code, out, err = self.unattended({"PUBLIC_URL": "https://lesto.example.com"})
        self.assertEqual(code, 0)
        self.assertIn("sets LESTO_AUTH=none, and Lesto refuses to start", err)
        self.assertIn("LESTO_AUTH=none", self.body())
        code, out, err = self.unattended({"ACCESS": "accounts"})   # the answer is the way out
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH, "LESTO_PUBLIC_URL=https://lesto.example.com"])


def server_reads(text):
    """What server.py makes of a config.env text, by its OWN code: its _load_config_file() run on a pretend
    environment, then its env() lookup under the three prefixes and the two lines that decide the auth mode.
    Returns (LESTO_AUTH as the server takes it, whether accounts are required by AUTH or REQUIRE_TOKEN)."""
    source = (ROOT / "server.py").read_text()
    tree = ast.parse(source)
    wanted = {"_load_config_file", "env"}
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {f.name for f in functions} == wanted
    prefixes = next(n for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "ENV_PREFIXES")
    environ = {}
    fake_os = mock.Mock()
    fake_os.environ = environ
    fake_os.path.expanduser = lambda value: value
    scope = {"os": fake_os}
    exec(compile(ast.Module(body=[prefixes, *functions], type_ignores=[]), "server.py", "exec"), scope)
    fake_path = mock.Mock()
    fake_path.is_file.return_value = True
    fake_path.read_text.return_value = text
    scope["_load_config_file"](fake_path)
    # server.py: AUTH_SETTING, REQUIRE_TOKEN and the part of TOKENS_REQUIRED that the two decide
    assert 'AUTH_SETTING = env("AUTH", "").strip().lower()' in source
    assert 'REQUIRE_TOKEN = env("REQUIRE_TOKEN", "").strip().lower() in ("1", "true", "yes", "on")' in source
    assert 'TOKENS_REQUIRED = EXPOSED or REQUIRE_TOKEN or AUTH_SETTING not in ("", "none") or PUBLIC_NAME' in source
    auth = scope["env"]("AUTH", "").strip().lower()
    require = scope["env"]("REQUIRE_TOKEN", "").strip().lower() in ("1", "true", "yes", "on")
    return auth, require or auth not in ("", "none")


class DuplicateAuthLines(AccessCase):
    """The server takes the FIRST line of a key (os.environ.setdefault), and the newest prefix of a setting. The
    wizard reads the file the same way, keeps every LESTO_AUTH line as written when the answer agrees with the
    file, and leaves no line that could defeat an answer that does not. Each case is judged by what server.py's
    own loader makes of the file before and after."""

    CLOSED_FILES = (["LESTO_AUTH=accounts", "LESTO_AUTH=none"],
                    ["LESTO_AUTH=accounts", "# a note", "LESTO_STUCK_DAYS=5", "LESTO_AUTH=none"],
                    ["BATON_AUTH=none", "LESTO_AUTH=accounts"],
                    ["LESTO_AUTH=accounts", "BATON_AUTH=none", "TICKETING_AUTH=none"],
                    ["TICKETING_AUTH=accounts"],
                    ["LESTO_AUTH=none", "LESTO_REQUIRE_TOKEN=1", "LESTO_REQUIRE_TOKEN=0"],
                    ["LESTO_AUTH=whatever", "LESTO_AUTH=none"])
    OPEN_FILES = (["LESTO_AUTH=none", "LESTO_AUTH=accounts"],
                  ["LESTO_AUTH=", "LESTO_AUTH=accounts"],
                  ["LESTO_AUTH=none", "BATON_AUTH=accounts"],
                  ["BATON_AUTH=none", "TICKETING_AUTH=accounts"],
                  ["LESTO_REQUIRE_TOKEN=0", "LESTO_REQUIRE_TOKEN=1"],
                  ["LESTO_STUCK_DAYS=5"])

    def closed(self):
        return server_reads(self.config.read_text())[1]

    def auth_lines(self):
        return [ln for ln in self.body() if ln.split("=")[0].endswith("_AUTH")]

    def test_the_helper_is_the_servers_reader(self):
        self.assertEqual(server_reads("LESTO_AUTH=accounts\nLESTO_AUTH=none\n"), ("accounts", True))
        self.assertEqual(server_reads("LESTO_AUTH=none\nLESTO_AUTH=accounts\n"), ("none", False))
        self.assertEqual(server_reads("BATON_AUTH=none\nLESTO_AUTH= 'Accounts' \n"), ("accounts", True))
        self.assertEqual(server_reads("# LESTO_AUTH=accounts\nLESTO_PORT=7700\n"), ("", False))
        self.assertEqual(server_reads("LESTO_REQUIRE_TOKEN=yes\n"), ("", True))

    def test_the_wizards_reader_agrees_with_the_servers_on_every_file(self):
        from lesto import configfile
        odd = (["LESTO_AUTH = accounts"], ["  LESTO_AUTH=\"none\"  "], ["LESTO_AUTH"], ["=accounts"], [""],
               ["LESTO_AUTH=none # not a comment"], ["#LESTO_AUTH=accounts", "LESTO_AUTH='none'"])
        for lines in self.CLOSED_FILES + self.OPEN_FILES + odd:
            with self.subTest(lines=lines):
                text = "\n".join(lines) + "\n"
                found = configfile.values(text)
                auth, closed = server_reads(text)
                self.assertEqual((configfile.setting(found, "AUTH", "") or "").strip().lower(), auth)
                self.assertEqual(configfile.auth_closed(found), closed)
                self.existing(*lines)
                cur = wizard.read_current(self.layout)
                self.assertEqual(wizard.current_access(cur), "accounts" if closed else "local-only")

    def test_a_closed_file_stays_closed_and_untouched_without_an_answer(self):
        """QA's case on 4dadadc: accounts then none is a closed board; Enter everywhere left only the `none`."""
        for lines in self.CLOSED_FILES:
            for how in ("enter", "no", "unattended", "unattended accounts"):
                with self.subTest(lines=lines, how=how):
                    self.existing(*lines)
                    self.assertTrue(self.closed())
                    before = self.auth_lines()
                    if how.startswith("unattended"):
                        code, out, err = self.unattended({"ACCESS": "accounts"} if how.endswith("accounts") else {})
                    else:
                        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\n" if how == "enter" else "no\n")
                        self.assertIn(QUESTION + " [no]: ", out)
                    self.assertEqual(code, 0, err)
                    self.assertTrue(self.closed(), self.body())
                    self.assertEqual(self.auth_lines(), before, "every line as written, in the file's order")
                    self.assertEqual(err, "")

    def test_an_open_file_stays_as_it_is_when_the_answer_is_to_keep_it(self):
        for lines in self.OPEN_FILES:
            for how in ("yes", "unattended", "unattended local-only"):
                with self.subTest(lines=lines, how=how):
                    self.existing(*lines)
                    self.assertFalse(self.closed())
                    before = self.auth_lines()
                    if how == "yes":
                        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\nyes\n")   # Enter is asked again
                        self.assertIn(EXPLICIT, out)
                    else:
                        code, out, err = self.unattended({"ACCESS": "local-only"} if how.endswith("only") else {})
                        self.assertEqual("was written without LESTO_AUTH=accounts" in err, how == "unattended")
                    self.assertEqual(code, 0, err)
                    self.assertFalse(self.closed())
                    self.assertEqual(self.auth_lines(), before)

    def test_accounts_closes_every_open_file_and_leaves_no_line_to_defeat_it(self):
        for lines in self.OPEN_FILES:
            for how in ("no", "unattended"):
                with self.subTest(lines=lines, how=how):
                    self.existing(*lines)
                    self.assertFalse(self.closed())
                    if how == "no":
                        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="no\n")
                    else:
                        code, out, err = self.unattended({"ACCESS": "accounts"})
                    self.assertEqual(code, 0, err)
                    self.assertTrue(self.closed(), self.body())
                    self.assertEqual(self.auth_lines(), [AUTH], "one line, under the newest prefix")
                    self.assertEqual(server_reads(self.config.read_text())[0], "accounts")

    def test_local_only_opens_a_closed_file_removes_every_auth_line_and_warns_on_stderr(self):
        for lines in self.CLOSED_FILES:
            for how in ("yes", "unattended"):
                with self.subTest(lines=lines, how=how):
                    self.existing(*lines)
                    self.assertTrue(self.closed())
                    if how == "yes":
                        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="yes\n")
                    else:
                        code, out, err = self.unattended({"ACCESS": "local-only"})
                    self.assertEqual(code, 0, err)
                    self.assertEqual(self.auth_lines(), [])
                    if any("REQUIRE_TOKEN=1" in ln for ln in lines):     # not the wizard's line: still closed, said
                        self.assertTrue(self.closed())
                        self.assertIn("also sets LESTO_REQUIRE_TOKEN", out)
                        self.assertNotIn("no longer does", err)
                    else:
                        self.assertFalse(self.closed(), "the operator asked for it")
                        self.assertIn(f"warning: {self.config} required accounts and no longer does", err)
                        self.assertIn("Access: without a login, on this machine only", out)

    def test_other_managed_keys_are_read_first_wins_too(self):
        self.existing(f"LESTO_PORT={self.base + 2}", "LESTO_PUBLIC_URL=https://lesto.example.com",
                      "LESTO_PUBLIC_URL=http://localhost:7700")
        cur = wizard.read_current(self.layout)
        self.assertEqual((cur.port, cur.public_url), (self.base, "https://lesto.example.com"))

    def test_qas_case_on_a_real_server(self):
        self.existing("LESTO_AUTH=accounts", "LESTO_AUTH=none")
        code, out, err = self.run_wizard(stdin="\n\n\n\n", access="\n")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_AUTH=accounts", "LESTO_AUTH=none"])
        srv = AccessOnARealServer.start(self)
        self.assertEqual(srv.call("GET", "/api/v1/projects")[0], 401, "closed before the wizard, closed after it")


class UnattendedAccess(AccessCase):
    def test_left_out_on_a_first_run_is_accounts(self):
        code, out, err = self.unattended()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH])
        self.assertIn("Access: accounts are required (LESTO_AUTH=accounts)", out)
        self.assertIn(f"Nobody can sign in yet: once Lesto is running, {ADMIN_CMD}", out)
        self.assertIn(TOKEN_CMD, out)
        self.assertNotIn(QUESTION, out)

    def test_the_two_values_from_the_environment_and_the_answers_file(self):
        for kw, closed in (({"answers": {"ACCESS": "accounts"}}, True), ({"answers": {"ACCESS": "local-only"}}, False),
                           ({"answers": {"ACCESS": " Local-Only "}}, False),
                           ({"file_lines": ["LESTO_SETUP_ACCESS=local-only"]}, False),
                           ({"file_lines": ["LESTO_SETUP_ACCESS=accounts"]}, True),
                           ({"answers": {"ACCESS": "accounts"}, "file_lines": ["LESTO_SETUP_ACCESS=local-only"]}, True),
                           ({"answers": {"ACCESS": ""}}, True)):     # empty is "left out", as for every key
            with self.subTest(kw=kw):
                if self.config.exists():
                    self.config.unlink()
                code, out, err = self.unattended(**kw)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.body(), [f"LESTO_PORT={self.base}"] + ([AUTH] if closed else []))
                self.assertEqual("Access: without a login, on this machine only" in out, not closed)
                self.assertEqual(err, "", "an answer that was given is not warned about")

    def test_an_unknown_value_is_exit_2_naming_the_key_and_writes_nothing(self):
        for config in (False, True):
            for value in ("local", "local_only", "localonly", "none", "open", "yes", "no", "1", "token-free"):
                with self.subTest(value=value, config=config):
                    if config:
                        self.existing(AUTH)
                    before = self.tree()
                    old = self.config.read_bytes() if config else None
                    code, out, err = self.unattended({"ACCESS": value})
                    self.assertEqual(code, 2)
                    self.assertEqual(err.strip(), "refusing: LESTO_SETUP_ACCESS: must be accounts or local-only")
                    self.assertNothingWritten(before)
                    if config:
                        self.assertEqual(self.config.read_bytes(), old)

    def test_local_only_is_refused_with_a_public_address_or_network_all(self):
        for answers, why in (({"PUBLIC_URL": "https://lesto.example.com"}, "a public web address"),
                             ({"BIND": "all"}, "network all")):
            with self.subTest(why=why):
                before = self.tree()
                code, _, err = self.unattended({"ACCESS": "local-only", **answers})
                self.assertEqual(code, 2)
                self.assertEqual(err.strip(), f"refusing: LESTO_SETUP_ACCESS: local-only cannot go with {why}: there "
                                              "Lesto requires accounts")
                self.assertNothingWritten(before)
        self.existing("LESTO_PUBLIC_URL=https://lesto.example.com")   # the address that is in the file counts too
        code, _, err = self.unattended({"ACCESS": "local-only"})
        self.assertEqual(code, 2)
        self.assertIn("LESTO_SETUP_ACCESS", err)
        code, _, err = self.unattended({"ACCESS": "local-only", "PUBLIC_URL": "none"})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}"])

    def test_local_only_goes_with_a_tailnet_address(self):
        code, _, err = self.unattended({"ACCESS": "local-only", "PUBLIC_URL": "https://board.tail0a1b2c.ts.net"})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_PUBLIC_URL=https://board.tail0a1b2c.ts.net"])

    def test_an_upgraded_install_is_not_closed_without_an_answer_and_is_told(self):
        """The config.env of a release before TKT-335 has no LESTO_AUTH line. A reconfigure that does not answer
        leaves the board as it runs today, and says on stderr that it is open and how to close it."""
        self.existing("LESTO_STUCK_DAYS=5")
        code, out, err = self.unattended()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_STUCK_DAYS=5"])
        self.assertIn(f"warning: {self.config} was written without LESTO_AUTH=accounts", err)
        self.assertIn("LESTO_SETUP_ACCESS=accounts", err)
        self.assertIn(ADMIN_CMD, err)
        self.assertIn("Access: without a login, on this machine only", out)
        code, out, err = self.unattended({"ACCESS": "accounts"})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH, "LESTO_STUCK_DAYS=5"])
        code, out, err = self.unattended()     # and from then on it stays closed
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH, "LESTO_STUCK_DAYS=5"])

    def test_a_config_from_before_with_network_all_gets_the_line_and_no_warning(self):
        self.existing("LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1")
        code, out, err = self.unattended({"BIND": "all"})
        self.assertEqual(code, 0)
        self.assertNotIn("was written without", err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", "LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1", AUTH])

    def test_the_file_keeps_its_mode_and_the_wizard_changes_no_owner(self):
        """Mode 0644 whatever the umask, and with a layout that names no owner (this test's) no chown at all."""
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with mock.patch.object(os, "chown") as chown, mock.patch.object(os, "fchown", create=True) as fchown:
            for answers in ({}, {"ACCESS": "local-only"}, {"ACCESS": "accounts"}):
                code, _, err = self.unattended(answers)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
                self.assertEqual(self.config.stat().st_uid, os.geteuid())
        chown.assert_not_called()
        fchown.assert_not_called()

    def test_install_sh_hands_the_answer_to_the_wizard_and_decides_nothing_itself(self):
        """install.sh's own call of the wizard: the environment and the answers file go through as they are (the
        file with install.sh's own LESTO_SETUP_TOKEN_FILE beside the access), and the script neither reads the
        access nor writes LESTO_AUTH. Its --dry-run prints the plan and ends before the wizard."""
        script = (ROOT / "packaging" / "install.sh").read_text()
        self.assertIn('"$OPT/bin/lesto" setup --unattended --answers-file "$ANSWERS"', script)
        self.assertIn('"$OPT/bin/lesto" setup --unattended\n', script)
        self.assertNotIn("LESTO_AUTH", script)
        self.assertNotIn("LESTO_SETUP_ACCESS", script)
        self.assertLess(script.index('say "dry run: nothing was changed."'), script.rindex("run_wizard"))
        code, _, err = self.unattended(file_lines=["LESTO_SETUP_TOKEN_FILE=/root/admin-token",
                                                   "LESTO_SETUP_ACCESS=local-only"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}"])

    def test_the_macos_service_layout_gets_the_same_line_and_the_service_files_carry_no_access(self):
        """The wizard is one code path on Linux and macOS: only the data and log paths differ. The launchd plist and
        the systemd unit name the config file and nothing about access, so `lesto service install` needs no change."""
        mac = wizard.default_layout("darwin")
        self.assertEqual((str(mac.config), mac.service_user), ("/etc/lesto/config.env", "_lesto"))
        layout = wizard.Layout(config=self.config, password=self.password, config_owner=None,
                               data_dir=self.tmp / "Library" / "Application Support" / "Lesto",
                               port_range=self.layout.port_range)
        code, _, err = self.unattended(layout=layout)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.body(), [f"LESTO_PORT={self.base}", AUTH])
        # the files themselves: since TKT-340 the module's messages name LESTO_AUTH, the unit and the plist do not
        from lesto import service
        for text in (service.unit_text(), service.plist_text()):
            self.assertIn("LESTO_CONFIG_FILE", text)
            self.assertNotIn("LESTO_AUTH", text)
            self.assertNotIn("_AUTH", text)

    def test_the_key_is_known_to_the_answers_file_and_named_in_the_module_text(self):
        self.assertIn("LESTO_SETUP_ACCESS", wizard.KNOWN_KEYS)
        self.assertIn("LESTO_AUTH", wizard.MANAGED)
        self.assertIn("_ACCESS (accounts |", wizard.__doc__)


class ConfiguredServer(Server):
    """A server whose port, bind and access come from the config.env the wizard wrote (LESTO_CONFIG_FILE, as the
    service unit sets it), not from the harness."""

    def env(self):
        e = super().env()
        e.pop("LESTO_PORT"), e.pop("LESTO_HOST")
        return e

    def call(self, method, path, body=None, headers=None):
        """(status, JSON) with the request's own headers: no token unless the test gives one."""
        request = urllib.request.Request(self.url + path, method=method, headers=headers or {},
                                         data=None if body is None else json.dumps(body).encode())
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30) as r:
                status, raw, ctype = r.status, r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            with e:
                status, raw, ctype = e.code, e.read(), e.headers.get("Content-Type", "")
        return status, (json.loads(raw) if ctype.startswith("application/json") else raw)


class AccessOnARealServer(AccessCase):
    """The server reads what the wizard wrote: no server change in TKT-335, so this is the proof of the default."""

    def start(self):
        port = int(self.body()[0].split("=")[1])
        work = self.tmp / "srv"
        work.mkdir()
        srv = ConfiguredServer(workdir=work, port=port, dialect="sqlite",
                               extra_env={"LESTO_CONFIG_FILE": str(self.config)})
        self.addCleanup(srv.cleanup)
        return srv.start()

    def lesto(self, srv, *args, token=None):
        """The lesto command on the same machine, with the service's paths (what `sudo lesto ...` sets up)."""
        env = clean_env(LESTO_CONFIG_FILE=str(self.config), LESTO_DATA_DIR=str(srv.dir), LESTO_URL=srv.url)
        if token:
            env["LESTO_TOKEN"] = token
        return subprocess.run([PYTHON, "-m", "lesto", *args], cwd=ROOT, env=env, capture_output=True, text=True,
                              timeout=120)

    def test_the_default_config_is_login_only_until_the_first_admin_and_a_token_works(self):
        code, out, err = self.unattended()
        self.assertEqual(code, 0, err)
        srv = self.start()
        self.assertEqual(srv.call("GET", "/api/v1/projects")[0], 401, "no user exists, and nobody is the local admin")
        self.assertEqual(srv.call("POST", "/api/v1/projects", {"key": "AA", "name": "a"})[0], 401)
        self.assertEqual(srv.call("GET", "/api/projects")[0], 401)
        self.assertEqual(srv.call("GET", "/api/v1/me")[0], 401, "what sends the web app to its login page")
        self.assertEqual(srv.call("GET", "/api/v1/health")[0], 200)
        status, page = srv.call("GET", "/login")
        self.assertEqual(status, 200, "the login page is served")
        status, body = srv.call("POST", "/api/v1/session", {"username": "ada", "password": "x" * 14})
        self.assertEqual(status, 409, body)
        message = body["error"]["message"]
        self.assertIn("no user accounts yet", message)
        self.assertIn("sudo lesto setup --first-admin", message, "the command that works on a service install")
        self.assertIn("lesto user add NAME --admin --local", message, "and the one of a checkout")
        self.assertIn("LESTO_AUTH=accounts", srv.log())
        # the lesto command on this machine: refused without a token, and the command the wizard printed makes one
        # although no user exists (a service token belongs to no user)
        denied = self.lesto(srv, "projects")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("requires a login or a token", denied.stdout + denied.stderr)
        made = self.lesto(srv, "token", "create", "admin", "--scope", "admin", "--local")
        self.assertEqual(made.returncode, 0, made.stderr)
        token = made.stdout.strip().splitlines()[-1]
        bearer = {"Authorization": f"Bearer {token}"}
        self.assertEqual(srv.call("GET", "/api/v1/projects", headers=bearer)[0], 200)
        self.assertEqual(srv.call("POST", "/api/v1/projects", {"key": "AA", "name": "a"}, headers=bearer)[0], 201)
        listed = self.lesto(srv, "projects", token=token)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("AA", listed.stdout)
        self.assertEqual(srv.call("GET", "/api/v1/projects")[0], 401, "the token opened nothing for anyone else")
        status, body = srv.call("POST", "/api/v1/session", {"username": "ada", "password": "x" * 14})
        self.assertEqual(status, 409, "a token is not a user: the login still names the first-admin command")
        # the first admin, as `lesto setup --first-admin` makes it (lesto user add ... --local), can sign in
        added = subprocess.run([PYTHON, "-m", "lesto", "user", "add", "ada", "--admin", "--local", "--password-stdin"],
                               cwd=ROOT, input="correct horse battery\n", capture_output=True, text=True, timeout=120,
                               env=clean_env(LESTO_CONFIG_FILE=str(self.config), LESTO_DATA_DIR=str(srv.dir)))
        self.assertEqual(added.returncode, 0, added.stderr)
        status, body = srv.call("POST", "/api/v1/session", {"username": "ada", "password": "correct horse battery"},
                                headers={"Origin": srv.url})
        self.assertEqual(status, 200, body)

    def test_local_only_is_token_free_as_before_and_still_refuses_what_came_through_a_proxy(self):
        code, out, err = self.unattended({"ACCESS": "local-only"})
        self.assertEqual(code, 0, err)
        srv = self.start()
        self.assertEqual(srv.call("GET", "/api/v1/projects")[0], 200, "token-free on this machine while no user exists")
        self.assertEqual(srv.call("POST", "/api/v1/projects", {"key": "AA", "name": "a"})[0], 201)
        self.assertEqual(self.lesto(srv, "projects").returncode, 0, "the lesto command needs no token")
        self.assertIn("token-free mode", srv.log())
        for headers in ({"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-Proto": "https"}, {"Via": "1.1 proxy"}):
            status, body = srv.call("GET", "/api/v1/projects", headers=headers)
            self.assertEqual(status, 401, f"a proxied request is still refused: {headers}")
            self.assertIn("came through a proxy", body["error"]["message"])

    def test_an_upgraded_config_runs_as_it_did(self):
        """The file of a release before TKT-335, untouched by the upgrade (install.sh runs the wizard only on a first
        install or with --reconfigure): the board is as open as it was."""
        self.existing()
        srv = self.start()
        self.assertEqual(srv.call("GET", "/api/v1/projects")[0], 200)


class ACheckoutIsUntouched(unittest.TestCase):
    """TKT-335 is about the service install. A checkout never runs this wizard (the real guard refuses it before a
    byte is read or written), so its data/config.env never gets LESTO_AUTH from here and its board stays as it is."""

    def test_the_wizard_refuses_a_checkout_whatever_the_access_answer(self):
        from lesto import layout as install_layout
        self.assertEqual(install_layout.detect().kind, "checkout", "this test runs from a clone")
        for answers in ({}, {"LESTO_SETUP_ACCESS": "accounts"}, {"LESTO_SETUP_ACCESS": "local-only"}):
            with self.subTest(answers=answers), tempfile.TemporaryDirectory(prefix="lesto-wizard-") as tmp:
                tmp = assert_safe(Path(tmp))
                layout = wizard.Layout(config=tmp / "config.env", password=tmp / "db-password", data_dir=tmp / "data",
                                       config_owner=None)
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = wizard.main(["--unattended"], layout=layout, root=True, environ=answers,
                                       guard_root=install_layout.guard_root)
                self.assertEqual(code, 2)
                # macOS refuses a pip-style server before it looks at the kind of install; both name the clone's way
                self.assertRegex(err.getvalue(), "runs from a checkout|use a clone there")
                self.assertIn("Nothing was changed.", err.getvalue())
                self.assertEqual(list(tmp.iterdir()), [], "nothing was written")

    def test_nothing_in_a_checkout_writes_lesto_auth(self):
        """bin/setup, bin/start and bin/install-service (the checkout's own tools) never call the wizard and never
        write LESTO_AUTH: a checkout's config.env is the operator's."""
        for name in ("setup", "start", "install-service", "restart"):
            path = ROOT / "bin" / name
            if not path.is_file():
                continue
            text = path.read_text(errors="replace")
            self.assertNotIn("LESTO_AUTH", text, name)
            self.assertNotIn("lesto.setup", text, name)
            self.assertNotRegex(text, r"\blesto setup\b(?! --first-admin)", name)

    def test_a_server_without_any_config_is_token_free_as_before(self):
        """`lesto serve` and a checkout's bin/start with no config.env: no server change (TKT-335 writes a line, the
        server reads it as it always did)."""
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        srv.start()
        self.assertEqual(srv.request("GET", "/api/v1/projects")[0], 200)


# ------------------------------------------------------------------------------------------------ unattended

class Unattended(WizardCase):
    def test_no_answers_means_sqlite_loopback_auto_port(self):
        code, out, err = self.unattended()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}", "LESTO_AUTH=accounts"])
        self.assertNotIn("Database (", out, "no prompts")

    def test_the_public_address_key(self):
        code, out, err = self.unattended({"PUBLIC_URL": "https://lesto.example.com/"})
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}", "LESTO_AUTH=accounts",
                                                   "LESTO_PUBLIC_URL=https://lesto.example.com"])
        self.assertIn("requires accounts from its first start", out)
        code, _, err = self.unattended()   # left out: the address stays (dropping it would turn accounts off)
        self.assertEqual(code, 0, err)
        self.assertIn("LESTO_PUBLIC_URL=https://lesto.example.com", self.config_lines())
        code, _, err = self.unattended({"PUBLIC_URL": "none"})
        self.assertEqual(code, 0, err)
        self.assertNotIn("LESTO_PUBLIC_URL", self.config.read_text())
        before = self.tree()
        code, _, err = self.unattended({"PUBLIC_URL": "lesto.example.com"})
        self.assertEqual(code, 2)
        self.assertIn("LESTO_SETUP_PUBLIC_URL", err)
        self.assertNothingWritten(before)

    def test_the_answers_file_and_the_environment_with_the_environment_winning(self):
        code, _, err = self.unattended({"PORT": self.base + 1},
                                       file_lines=["# comment", f"LESTO_SETUP_PORT={self.base + 3}", "LESTO_SETUP_BIND=all"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base + 1}", "LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1",
                                                   "LESTO_AUTH=accounts"])
        self.assertIn("does not encrypt the connection", err)

    def test_postgres_from_a_password_file(self):
        code, out, err = self.unattended(self.pg_answers(PG_NAME="board", PG_USER="svc", PG_PORT=5433, PG_SSLMODE="verify-ca",
                                                         PG_SSLROOTCERT="system"))
        self.assertEqual(code, 0, err)
        self.assertIn("LESTO_DATABASE_URL=postgresql://svc@db.example.net:5433/board?sslmode=verify-ca&sslrootcert=system",
                      self.config.read_text())
        self.assertEqual(self.password.read_text(), CANARY + "\n")
        self.assertNoCanary(out, err)

    def test_postgres_from_the_environment_variable_never_a_flag(self):
        answers = self.pg_answers(PG_PASSWORD=CANARY, PG_PASSWORD_FILE=None)
        code, out, err = self.unattended(answers)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.password.read_text(), CANARY + "\n")
        code, _, err = self.run_wizard(UNATTENDED + ["--pg-password", CANARY])
        self.assertEqual(code, 2, "an unknown flag is refused")

    def test_a_password_in_a_readable_answers_file_is_refused(self):
        path = self.tmp / "loose.env"
        path.write_text(f"LESTO_SETUP_DB=postgresql\nLESTO_SETUP_PG_HOST=h\nLESTO_SETUP_PG_PASSWORD={CANARY}\n")
        path.chmod(0o644)
        before = self.tree()
        code, out, err = self.run_wizard(UNATTENDED + ["--answers-file", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("readable by group or others", err)
        self.assertNoCanary(out, err)
        self.assertNothingWritten(before)

    def test_a_readable_password_file_is_refused(self):
        answers = self.pg_answers()
        Path(answers["PG_PASSWORD_FILE"]).chmod(0o644)
        before = self.tree()
        code, _, err = self.unattended(answers)
        self.assertEqual(code, 2)
        self.assertIn("LESTO_SETUP_PG_PASSWORD_FILE", err)
        self.assertNothingWritten(before)

    def test_every_bad_answer_is_exit_2_with_one_line_naming_the_key(self):
        before = self.tree()
        cases = [({"DB": "mysql"}, "LESTO_SETUP_DB"), ({"BIND": "lan"}, "LESTO_SETUP_BIND"),
                 ({"PORT": "80"}, "LESTO_SETUP_PORT"), ({"PORT": "http"}, "LESTO_SETUP_PORT"),
                 ({"PORT": "70000"}, "LESTO_SETUP_PORT"), ({"SKIP_DB_TEST": "yes"}, "LESTO_SETUP_SKIP_DB_TEST"),
                 ({"ACK_EXISTING_SQLITE": "2"}, "LESTO_SETUP_ACK_EXISTING_SQLITE"),
                 ({"DB": "postgresql"}, "LESTO_SETUP_PG_HOST"),
                 ({"DB": "postgresql", "PG_HOST": "h"}, "LESTO_SETUP_PG_PASSWORD_FILE"),
                 (self.pg_answers(PG_PORT="x"), "LESTO_SETUP_PG_PORT"),
                 (self.pg_answers(PG_PASSWORD_FILE=str(self.tmp / "missing")), "LESTO_SETUP_PG_PASSWORD_FILE")]
        for answers, key in cases:
            code, _, err = self.unattended(answers)
            self.assertEqual(code, 2, answers)
            self.assertEqual(len([line for line in err.splitlines() if line.strip()]), 1, err)
            self.assertIn(key, err)
        for answers, text in [(self.pg_answers(PG_NAME="bad name"), "database name"), (self.pg_answers(PG_HOST="bad host!"), "host"),
                              (self.pg_answers(PG_SSLMODE="verify-full"), "sslrootcert")]:
            code, _, err = self.unattended(answers)
            self.assertEqual(code, 2, answers)
            self.assertIn(text, err)
        self.assertNothingWritten(before)

    def test_an_unknown_key_in_the_answers_file_is_refused_but_install_shs_token_file_is_known(self):
        code, _, err = self.unattended(file_lines=["LESTO_SETUP_PG_HOSTT=x"])
        self.assertEqual(code, 2)
        self.assertIn("LESTO_SETUP_PG_HOSTT", err)
        code, _, err = self.unattended({"TOKEN_FILE": "/etc/lesto/admin-token"})
        self.assertEqual(code, 0, err)
        self.assertNotIn("admin-token", self.config.read_text())

    def test_a_missing_answers_file_is_exit_2(self):
        code, _, err = self.run_wizard(UNATTENDED + ["--answers-file", str(self.tmp / "nope.env")])
        self.assertEqual(code, 2)
        self.assertIn("--answers-file", err)
        code, _, err = self.run_wizard(["--answers-file", str(self.tmp / "x.env")])
        self.assertEqual(code, 2)
        self.assertIn("needs --unattended", err)

    def test_a_failed_connection_test_is_exit_3_and_writes_nothing(self):
        before = self.tree()
        code, out, err = self.unattended(self.pg_answers(), pg=good_pg(version_num="140000", version="14.1"))
        self.assertEqual(code, 3)
        self.assertIn("PostgreSQL 14 is too old", err)
        self.assertNothingWritten(before)
        self.assertNoCanary(out, err)

    def test_a_refused_database_is_exit_2(self):
        before = self.tree()
        code, _, err = self.unattended(self.pg_answers(), pg=good_pg(tables=["customers"]))
        self.assertEqual(code, 2)
        self.assertIn("not Lesto's", err)
        self.assertNothingWritten(before)

    def test_skip_db_test_skips_only_the_connection_test(self):
        def never(_p):
            raise AssertionError("the connection test must not run")
        code, _, err = self.unattended(self.pg_answers(SKIP_DB_TEST=1), pg=never)
        self.assertEqual(code, 0, err)
        self.assertIn("NOT tested", err)
        self.assertTrue(self.config.exists())
        shutil.rmtree(self.config.parent)
        before = self.tree()
        code, _, err = self.unattended(self.pg_answers(SKIP_DB_TEST=1, PG_NAME="bad name"), pg=never)
        self.assertEqual(code, 2, "the input rules still run")
        self.assertNothingWritten(before)

    def test_skip_db_test_does_not_skip_the_switch_rule(self):
        self.data.mkdir(parents=True)
        run_sql_db = self.data / "lesto.db"
        from lesto.storage import runner
        runner.ensure_schema(run_sql_db, log=lambda *_: None)
        run_sql(run_sql_db, INSERT_PROJECT)
        digest = hashlib.sha256(run_sql_db.read_bytes()).hexdigest()
        before = self.tree()
        code, _, err = self.unattended(self.pg_answers(SKIP_DB_TEST=1), pg=lambda p: None)
        self.assertEqual(code, 2)
        self.assertIn("already holds a board", err)
        self.assertNothingWritten(before)
        code, _, err = self.unattended(self.pg_answers(SKIP_DB_TEST=1, ACK_EXISTING_SQLITE=1), pg=lambda p: None)
        self.assertEqual(code, 0, err)
        self.assertIn("never touched", err)
        self.assertEqual(hashlib.sha256(run_sql_db.read_bytes()).hexdigest(), digest)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["lesto.db"], "the data dir is left alone")


# ------------------------------------------------------------------------------------------------ exit codes

class ExitCodes(WizardCase):
    def test_0_written(self):
        self.assertEqual(self.unattended()[0], 0)

    def test_2_not_root_writes_nothing(self):
        before = self.tree()
        code, _, err = self.run_wizard(stdin="\n\n\n\n", root=False)
        self.assertEqual(code, 2)
        self.assertIn("must run as root", err)
        self.assertEqual(self.unattended(root=False)[0], 2)
        self.assertNothingWritten(before)

    def test_2_a_held_instance_lock(self):
        self.data.mkdir(parents=True)
        with open(self.data / "lesto.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = self.tree()
            for run in (lambda: self.run_wizard(stdin="\n\n\n\n"), self.unattended):
                code, _, err = run()
                self.assertEqual(code, 2)
                self.assertIn("holds lesto.lock", err)
            self.assertNothingWritten(before)

    def test_2_a_running_instance_on_the_chosen_port(self):
        before = self.tree()
        with listening(self.base + 1) as s:
            port = s.getsockname()[1]
            code, _, err = self.unattended({"PORT": port})
        self.assertEqual(code, 2)
        self.assertIn(f"port {port} is in use", err)
        self.assertNothingWritten(before)

    def test_2_no_free_port_in_the_range(self):
        with contextlib.ExitStack() as stack:
            all_listening(stack, self.base)
            before = self.tree()
            code, _, err = self.unattended()
            self.assertEqual(code, 2)
            self.assertIn("no free port", err)
            self.assertNothingWritten(before)

    def test_2_an_unknown_service_account_is_refused_before_anything_is_written(self):
        layout = wizard.Layout(**{**self.layout.__dict__, "service_user": "no-such-lesto-account-xyz"})
        before = self.tree()
        code, _, err = self.unattended(self.pg_answers(), layout=layout)
        self.assertEqual(code, 2)
        self.assertIn("no-such-lesto-account-xyz", err)
        self.assertNothingWritten(before)

    def test_1_an_error_while_writing_leaves_the_previous_config_intact(self):
        self.assertEqual(self.unattended(self.pg_answers(PORT=self.base))[0], 0)
        old_config, old_password = self.config.read_bytes(), self.password.read_bytes()
        real = secret_files.write_file

        def fail_on_config(path, *args, **kw):
            if Path(path) == self.config:
                raise OSError(28, "No space left on device")
            return real(path, *args, **kw)
        new_pw = self.tmp / "pw2"
        new_pw.write_text("another-password\n")
        new_pw.chmod(0o600)
        with mock.patch.object(secret_files, "write_file", fail_on_config):
            code, out, err = self.unattended(self.pg_answers(PORT=self.base + 1, PG_PASSWORD_FILE=new_pw))
        self.assertEqual(code, 1)
        self.assertIn("error while writing", err)
        self.assertIn("previous settings are intact", err)
        self.assertEqual(self.config.read_bytes(), old_config)
        self.assertEqual(self.password.read_bytes(), old_password, "the password written first is put back")
        self.assertNotIn("another-password", out + err)
        self.assertEqual([p for p in self.config.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_1_a_first_install_that_fails_leaves_no_password_file(self):
        real = secret_files.write_file

        def fail_on_config(path, *args, **kw):
            if Path(path) == self.config:
                raise OSError(5, "I/O error")
            return real(path, *args, **kw)
        with mock.patch.object(secret_files, "write_file", fail_on_config):
            code, _, _ = self.unattended(self.pg_answers())
        self.assertEqual(code, 1)
        self.assertFalse(self.password.exists())
        self.assertFalse(self.config.exists())

    def test_1_the_config_directory_cannot_be_made(self):
        (self.tmp / "etc").write_text("a file where the directory should be")
        code, _, err = self.unattended()
        self.assertEqual(code, 1)
        self.assertRegex(err, "cannot read|error while writing")

    def test_1_an_unreadable_existing_config(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_bytes(b"\xff\xfe not utf-8")
        code, _, err = self.unattended()
        self.assertEqual(code, 1)
        self.assertIn("cannot read", err)
        self.assertEqual(self.config.read_bytes(), b"\xff\xfe not utf-8")

    def test_3_user_abort_and_failed_test_covered_above_and_here(self):
        before = self.tree()
        code, _, _ = self.run_wizard(stdin="postgresql\n")  # input ends in the middle
        self.assertEqual(code, 3)
        self.assertNothingWritten(before)

    def test_help(self):
        code, out, _ = self.run_wizard(["--help"])
        self.assertEqual((code, "usage: lesto setup" in out), (0, True))


# ------------------------------------------------------------------------------------------------ ports

class FreeRange(unittest.TestCase):
    """This module's own free_range() (TKT-219): it must find a range wherever the ephemeral port counter stands."""

    def assertFreeRange(self, base, n=4):
        self.assertGreaterEqual(base, 1024)
        self.assertLessEqual(base + n - 1, 65535)
        self.assertNotIn(harness.PROD_PORT, range(base, base + n))

    def test_a_free_port_that_is_always_above_65000_still_gives_a_range(self):
        # With room above it the stuck port is the base itself, a fixed port in macOS's ephemeral range that
        # anything on the machine may hold or have in TIME_WAIT: the free check is faked and nothing is bound.
        for stuck in (65001, 64996, 65532):  # 64996 was the first port the old `< 65000` refused
            with self.subTest(free_port=stuck):
                asked = []
                self.assertEqual(free_range(port=lambda: stuck, is_free=lambda p: asked.append(p) or True), stuck)
                self.assertEqual(asked, list(range(stuck, stuck + 4)))
        # Without room the base is a random one below the ephemeral ranges and a taken range only means another
        # draw, so here the check is the real one and the four ports are bound (as port_free does: a port in
        # TIME_WAIT is usable).
        for stuck in (65533, 65535):
            with self.subTest(free_port=stuck):
                base = free_range(port=lambda: stuck)
                self.assertFreeRange(base)
                self.assertLess(base + 3, 32768)
                for p in range(base, base + 4):
                    bound_socket(p, listen=False).close()

    def test_a_port_with_room_above_it_is_used_as_it_is(self):
        self.assertEqual(free_range(port=lambda: 65532, is_free=lambda p: True), 65532)
        self.assertEqual(free_range(port=lambda: 64996, is_free=lambda p: True), 64996)

    def test_a_port_with_no_room_above_it_falls_back_below_the_ephemeral_ranges(self):
        for stuck in (65533, 65534, 65535):
            for seed in range(20):
                base = free_range(port=lambda: stuck, is_free=lambda p: True, rng=random.Random(seed))
                self.assertGreaterEqual(base, FALLBACK_BASES[0])
                self.assertLess(base + 3, 32768)
                self.assertFreeRange(base)

    def test_a_range_that_holds_7777_is_never_returned(self):
        for near in (7774, 7775, 7776, 7777):
            ports = iter([near, 30000])
            self.assertEqual(free_range(port=lambda: next(ports), is_free=lambda p: True), 30000)
        self.assertEqual(free_range(port=lambda: 7773, is_free=lambda p: True), 7773)  # 7773..7776
        self.assertEqual(free_range(port=lambda: 7778, is_free=lambda p: True), 7778)

    def test_a_taken_port_in_the_range_means_another_try(self):
        ports = iter([40000, 41000])
        self.assertEqual(free_range(port=lambda: next(ports), is_free=lambda p: p != 40002), 41000)

    def test_it_gives_up_after_200_tries(self):
        calls = []
        with self.assertRaisesRegex(RuntimeError, "no free port range"):
            free_range(port=lambda: calls.append(1) or 65535, is_free=lambda p: False)
        self.assertEqual(len(calls), 200)


def plain_bind_error(port):
    """The errno of a bind without SO_REUSEADDR, or None when it works."""
    with contextlib.closing(socket.socket()) as s:
        try:
            s.bind(("127.0.0.1", port))
        except OSError as e:
            return e.errno
    return None


class PortsInTimeWait(WizardCase):
    """TKT-270: the wizard (and the server) call a port with an old connection in TIME_WAIT free, so the tests
    must be able to take such a port too. They bound without SO_REUSEADDR and failed at random with "Address
    already in use". Here every port of the range is put in TIME_WAIT first, so it happens every time."""

    def setUp(self):
        super().setUp()
        for p in range(self.base, self.base + 4):
            time_wait_port(p)
        errors = {plain_bind_error(p) for p in range(self.base, self.base + 4)}
        if errors != {errno.EADDRINUSE}:  # not a failure of the code under test: there is nothing to prove here
            self.skipTest(f"could not put the ports in TIME_WAIT (plain bind gave {sorted(map(str, errors))})")

    def test_a_port_in_time_wait_is_free_for_the_wizard_and_the_tests_can_take_it(self):
        for p in range(self.base, self.base + 4):
            self.assertTrue(wizard.port_free(p))
            with listening(p):
                self.assertFalse(wizard.port_free(p))
            self.assertTrue(wizard.port_free(p))
        self.assertEqual(free_range(port=lambda: self.base), self.base)

    def test_the_default_port_is_the_first_free_one_in_the_range(self):
        with listening(self.base):
            code, out, _ = self.run_wizard(stdin="\n\n\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.config_lines()[1], f"LESTO_PORT={self.base + 1}")

    def test_2_a_running_instance_on_the_chosen_port(self):
        with listening(self.base + 1):
            code, _, err = self.unattended({"PORT": self.base + 1})
        self.assertEqual(code, 2)
        self.assertIn(f"port {self.base + 1} is in use", err)

    def test_2_no_free_port_in_the_range(self):
        with contextlib.ExitStack() as stack:
            all_listening(stack, self.base)
            code, _, err = self.unattended()
        self.assertEqual(code, 2)
        self.assertIn("no free port", err)

    def test_first_free_port_skips_taken_ones_and_returns_none_when_full(self):
        base = self.base
        with listening(base), listening(base + 1):
            self.assertEqual(wizard.first_free_port(base, base + 3), base + 2)
            with listening(base + 2), listening(base + 3):
                self.assertIsNone(wizard.first_free_port(base, base + 3))

    def test_a_listener_still_refuses_the_tests_own_bind(self):
        with listening(self.base):
            with self.assertRaises(OSError) as caught:
                bound_socket(self.base)
        self.assertEqual(caught.exception.errno, errno.EADDRINUSE)


class PortProbing(unittest.TestCase):
    def test_a_bound_port_is_not_free_and_a_released_one_is(self):
        port = free_port()
        self.assertTrue(wizard.port_free(port))
        with listening(port):
            self.assertFalse(wizard.port_free(port))
        self.assertTrue(wizard.port_free(port))

    def test_a_listener_on_every_interface_also_counts(self):
        port = free_port()
        s = socket.socket()
        s.bind(("0.0.0.0", port))
        s.listen(1)
        try:
            self.assertFalse(wizard.port_free(port))
        finally:
            s.close()

    def test_first_free_port_skips_taken_ones_and_returns_none_when_full(self):
        base = free_range()
        with listening(base), listening(base + 1):
            self.assertEqual(wizard.first_free_port(base, base + 3), base + 2)
            with listening(base + 2), listening(base + 3):
                self.assertIsNone(wizard.first_free_port(base, base + 3))

    def test_first_free_port_with_every_port_taken_one_after_the_other(self):
        base = free_range()
        with contextlib.ExitStack() as stack:
            for i in range(4):
                self.assertEqual(wizard.first_free_port(base, base + 3), base + i)
                stack.enter_context(listening(base + i))
            self.assertIsNone(wizard.first_free_port(base, base + 3))

    def test_the_default_range_is_7654_to_7777(self):
        self.assertEqual(wizard.PORT_RANGE, (7654, 7777))
        self.assertEqual(wizard.default_layout().port_range, (7654, 7777))
        calls = []
        self.assertEqual(wizard.first_free_port(is_free=lambda p: calls.append(p) or p == 7656), 7656)
        self.assertEqual(calls, [7654, 7655, 7656])

    def test_parse_port(self):
        self.assertEqual(wizard.parse_port("7654"), 7654)
        for bad in ("1023", "65536", "x", "", "-1"):
            with self.assertRaises(ValueError):
                wizard.parse_port(bad)

    def test_the_default_layout_is_the_adrs(self):
        linux, mac = wizard.default_layout("linux"), wizard.default_layout("darwin")
        for lay in (linux, mac):
            self.assertEqual((str(lay.config), str(lay.password)), ("/etc/lesto/config.env", "/etc/lesto/db-password"))
        self.assertEqual((str(linux.data_dir), linux.service_user), ("/var/lib/lesto", "lesto"))
        self.assertEqual((str(mac.data_dir), mac.service_user), ("/Library/Application Support/Lesto", "_lesto"))


# ------------------------------------------------------------------------------------------------ the code itself

class Promises(unittest.TestCase):
    def test_no_subprocess_no_server_import_no_password_in_argv(self):
        tree = ast.parse(SETUP_PY.read_text())
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertEqual(imported & {"subprocess", "server", "sqlalchemy", "sqlite3", "alembic", "psycopg"}, set())
        self.assertNotIn("os.system", SETUP_PY.read_text())

    def test_the_wizard_has_no_environment_override_of_its_paths(self):
        text = SETUP_PY.read_text()
        self.assertNotIn("LESTO_CONFIG_FILE", text.split('"""', 2)[2],
                         "the wizard writes the fixed path; LESTO_CONFIG_FILE is for the readers")

    def test_the_cli_routes_setup_without_loading_the_server(self):
        code = ("import sys, lesto.cli; sys.argv=['lesto']; "
                "r = lesto.cli.main(['setup', '--unattended']); "
                "print('server' in sys.modules, 'sqlalchemy' in sys.modules)")
        env = clean_env(LESTO_SETUP_BIND="elsewhere")  # a bad answer: refused before anything is written, root or not
        out = subprocess.run([PYTHON, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(out.stdout.split()[-2:], ["False", "False"], out.stderr)

    def test_lesto_setup_through_the_command_is_exit_2_for_a_bad_answer(self):
        env = clean_env(LESTO_SETUP_BIND="elsewhere")
        out = subprocess.run([PYTHON, "-m", "lesto", "setup", "--unattended"], cwd=ROOT, env=env,
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 2, out.stderr)
        # as root the install check comes first, and a checkout is no server install (TKT-310)
        self.assertRegex(out.stderr, "runs from a checkout|supported on Linux" if os.geteuid() == 0
                         else "must run as root")


class InstallGuard(WizardCase):
    """TKT-310: as root, before the wizard reads or writes anything, the install is checked (may root run this
    interpreter at all) and, for the configuration run, the account and the directories are created. The check is
    lesto/layout.py's (tests/test_layout.py); here: that it comes first, and what its answers become."""

    def run_guarded(self, guard, argv=UNATTENDED, root=True, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        console = wizard.Console(stdin=io.StringIO(stdin))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wizard.main(list(argv), layout=self.layout, root=root, console=console,
                               environ={wizard.PREFIX + "PORT": str(self.base)}, pg_check=good_pg(),
                               guard_root=guard)
        return code, out.getvalue(), err.getvalue()

    def test_the_guard_runs_first_and_may_create(self):
        seen = []

        def guard(create):
            seen.append((create, self.tree()))

        code, out, err = self.run_guarded(guard)
        self.assertEqual(code, wizard.OK, out + err)
        self.assertEqual(seen, [(True, [])], "once, asked to create, before the first file")
        self.assertTrue(self.config.is_file())

    def test_a_refusal_is_exit_2_before_anything_is_read_or_written(self):
        def guard(create):
            raise wizard.install_layout.Refused("refusing: /home/alice/v is owned by uid 1000 (alice), not root. "
                                                "Nothing was changed.")
        self.config.parent.mkdir(parents=True)
        self.config.write_text("LESTO_DB=/by/hand\n")   # would be its own refusal: the guard's comes first
        before = self.tree()
        code, out, err = self.run_guarded(guard)
        self.assertEqual((code, out), (wizard.REFUSED, ""))
        self.assertEqual(err, "refusing: /home/alice/v is owned by uid 1000 (alice), not root. Nothing was changed.\n")
        self.assertNothingWritten(before)

    def test_a_root_owned_database_file_is_refused_before_config_env_is_written(self):
        """The real guard on a pretended machine (tests/layout_fakes.py): the venv is root's, but root once ran a
        lesto command with LESTO_DATA_DIR set and left a root-owned lesto.db (TKT-214's shape)."""
        from layout_fakes import FakeMachine, layout
        machine = FakeMachine(self.tmp / "machine")
        host, paths = machine.host(), machine.paths
        layout.prepare(host, paths)
        Path(paths.data_dir, "lesto.db").write_text("")
        machine.own(Path(paths.data_dir) / "lesto.db", uid=0)
        code, out, err = self.run_guarded(lambda create: layout.guard_root(host, paths, create=create))
        self.assertEqual((code, out), (wizard.REFUSED, ""))
        self.assertIn("does not belong to the account 'lesto'", err)
        self.assertIn(f"sudo chown -R lesto:lesto {paths.data_dir} {paths.log_dir}", err)
        self.assertFalse(self.config.exists(), "config.env was not written")
        self.assertNothingWritten([])
        machine.own(Path(paths.data_dir) / "lesto.db", uid=machine.accounts["lesto"].pw_uid)
        self.assertEqual(self.run_guarded(lambda create: layout.guard_root(host, paths, create=create))[0], wizard.OK)

    def test_a_failed_step_is_exit_1(self):
        def guard(create):
            raise wizard.install_layout.Failed("useradd --system lesto failed (exit 9)")
        code, out, err = self.run_guarded(guard)
        self.assertEqual((code, out), (wizard.WRITE_ERROR, ""))
        self.assertIn("error: useradd --system lesto failed (exit 9)", err)
        self.assertNothingWritten([])

    def test_without_root_the_guard_is_not_asked(self):
        code, _out, err = self.run_guarded(lambda create: self.fail("not root: nothing is examined"), root=False)
        self.assertEqual(code, wizard.REFUSED)
        self.assertIn("must run as root", err)

    def test_the_first_admin_step_is_checked_but_creates_nothing(self):
        seen = []
        code, _out, err = self.run_guarded(lambda create: seen.append(create), argv=["--first-admin", "--unattended"])
        self.assertEqual(seen, [False], err)

        def guard(create):
            raise wizard.install_layout.Refused("refusing: not root's. Nothing was changed.")
        ran = []
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wizard.main(["--first-admin", "--admin", "ada", "--password-stdin"], layout=self.layout, root=True,
                               console=wizard.Console(stdin=io.StringIO(CANARY + "\n")), environ={},
                               runner=lambda *a, **k: ran.append(a), guard_root=guard)
        self.assertEqual((code, ran), (wizard.REFUSED, []), "refused before any command is started")
        self.assertEqual(err.getvalue(), "refusing: not root's. Nothing was changed.\n")
        self.assertNoCanary(out.getvalue(), err.getvalue())

    def test_a_test_layout_gets_no_guard_and_the_real_paths_get_layouts(self):
        with mock.patch.object(wizard.install_layout, "guard_root") as real:
            self.assertEqual(self.run_wizard(UNATTENDED, env={wizard.PREFIX + "PORT": str(self.base)})[0], wizard.OK)
            real.assert_not_called()
            real.side_effect = wizard.install_layout.Refused("refusing: stand-in. Nothing was changed.")
            for argv, create in ((UNATTENDED, True), (["--first-admin", "--unattended"], False)):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(wizard.main(list(argv), root=True, console=wizard.Console(stdin=io.StringIO()),
                                                 environ={}), wizard.REFUSED)
                self.assertEqual(err.getvalue(), "refusing: stand-in. Nothing was changed.\n")
                real.assert_called_with(create=create)
                real.reset_mock()

    def test_this_checkout_is_refused_by_the_real_guard(self):
        # root (pretended) on the real paths from a checkout: refused by the check, before /etc/lesto is looked at
        for argv, want in ((UNATTENDED, "runs from a checkout|supported on Linux"),
                           (["--first-admin", "--unattended"], "runs from a checkout")):
            err = io.StringIO()
            with mock.patch.object(wizard, "read_current", side_effect=AssertionError("the config was read")), \
                    contextlib.redirect_stderr(err):
                code = wizard.main(list(argv), root=True, console=wizard.Console(stdin=io.StringIO()), environ={})
            self.assertEqual(code, wizard.REFUSED, err.getvalue())
            self.assertRegex(err.getvalue(), want)
            self.assertIn("Nothing was changed.", err.getvalue())


# ------------------------------------------------------------------------------------------------ LESTO_CONFIG_FILE

class ConfigFile(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-cfgfile-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.etc = self.tmp / "etc"
        self.etc.mkdir()

    def test_the_server_reads_the_named_file_and_not_the_one_in_the_data_dir(self):
        mirror_a, mirror_b = self.tmp / "mirror-a", self.tmp / "mirror-b"
        (self.etc / "config.env").write_text(f"LESTO_MIRROR_DIR={mirror_a}\n")
        (self.tmp / "config.env").write_text(f"LESTO_MIRROR_DIR={mirror_b}\n")
        mod = harness.load_server_module(self.tmp, LESTO_CONFIG_FILE=str(self.etc / "config.env"))
        self.assertEqual(mod.CONFIG_FILE, (self.etc / "config.env").resolve())
        self.assertEqual(Path(mod.MIRROR_DIR), mirror_a)

    def test_the_default_is_the_file_in_the_data_dir(self):
        mirror = self.tmp / "mirror-b"
        (self.tmp / "config.env").write_text(f"LESTO_MIRROR_DIR={mirror}\n")
        mod = harness.load_server_module(self.tmp)
        self.assertEqual(mod.CONFIG_FILE, self.tmp.resolve() / "config.env")
        self.assertEqual(Path(mod.MIRROR_DIR), mirror)

    def test_a_line_inside_the_file_cannot_move_it(self):
        other = self.tmp / "other.env"
        other.write_text(f"LESTO_MIRROR_DIR={self.tmp / 'from-other'}\n")
        (self.etc / "config.env").write_text(f"LESTO_CONFIG_FILE={other}\nLESTO_MIRROR_DIR={self.tmp / 'from-etc'}\n")
        mod = harness.load_server_module(self.tmp, LESTO_CONFIG_FILE=str(self.etc / "config.env"))
        self.assertEqual(Path(mod.MIRROR_DIR), self.tmp / "from-etc")
        data_default = harness.load_server_module(self.tmp)
        self.assertEqual(data_default.CONFIG_FILE, self.tmp.resolve() / "config.env")

    def test_the_mode_warning_follows_the_named_file(self):
        cfg = self.etc / "config.env"
        cfg.write_text("LESTO_DB_PASSWORD=hunter2\n")
        cfg.chmod(0o644)
        mod = harness.load_server_module(self.tmp, LESTO_CONFIG_FILE=str(cfg))
        self.assertTrue(any(str(cfg.resolve()) in w or "config.env" in w for w in mod.config_warnings()),
                        mod.config_warnings())

    def test_a_missing_named_file_is_no_settings_and_requires_accounts(self):
        """Nothing is read and the server still loads; since TKT-340 it then requires accounts (the cases are in
        tests/test_public_url.py)."""
        mod = harness.load_server_module(self.tmp, LESTO_CONFIG_FILE=str(self.etc / "nope.env"))
        self.assertEqual(mod.CONFIG_FILE, (self.etc / "nope.env").resolve())
        self.assertEqual((mod.CONFIG_MISSING, mod.TOKENS_REQUIRED, mod.CONFIG_PROBLEM), (True, True, None))

    def test_a_real_server_takes_its_port_from_the_named_file(self):
        port = free_port()
        cfg = self.etc / "config.env"
        cfg.write_text(f"LESTO_PORT={port}\n")

        class FromConfig(Server):
            def env(self):
                e = super().env()
                e.pop("LESTO_PORT"), e.pop("LESTO_HOST")
                return e
        srv = FromConfig(workdir=self.tmp / "data", port=port, extra_env={"LESTO_CONFIG_FILE": str(cfg)})
        (self.tmp / "data").mkdir()
        self.addCleanup(srv.cleanup)
        srv.start()  # returns once /api/health answers on the port the file named
        self.assertTrue(srv.ok("GET", "/api/health"))

    def test_db_restore_snapshot_and_token_local_follow_the_named_file(self):
        """`lesto db current` and the others import the server, which reads the named file: the database they
        open is the one the file names."""
        cfg = self.etc / "config.env"
        db = self.tmp / "named" / "named.db"
        db.parent.mkdir()
        cfg.write_text(f"LESTO_DB={db}\n")
        env = clean_env(LESTO_CONFIG_FILE=str(cfg), LESTO_DATA_DIR=str(self.tmp / "data"))
        (self.tmp / "data").mkdir()
        out = subprocess.run([PYTHON, "-m", "lesto", "db", "upgrade"], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertTrue(db.exists(), "the database named in the config file was created")
        self.assertFalse((self.tmp / "data" / "lesto.db").exists())
        for argv in (["db", "current"], ["snapshot"], ["restore"], ["token", "list", "--local"]):
            out = subprocess.run([PYTHON, "-m", "lesto", *argv], cwd=ROOT, env=env, capture_output=True, text=True)
            self.assertIn(out.returncode, (0, 2), (argv, out.stdout, out.stderr))
            self.assertNotIn(str(self.tmp / "data" / "lesto.db"), out.stdout + out.stderr, argv)


if __name__ == "__main__":
    unittest.main()
