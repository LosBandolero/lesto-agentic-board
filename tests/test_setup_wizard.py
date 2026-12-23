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

    def run_wizard(self, argv=(), stdin="", env=None, root=True, pg=None, layout=None):
        out, err = io.StringIO(), io.StringIO()
        console = wizard.Console(stdin=io.StringIO(stdin))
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
        code, out, err = self.run_wizard(stdin="\n\n\n")
        self.assertEqual(code, 0, err)
        lines = self.config_lines()
        self.assertRegex(lines[0], r"^# written by lesto setup \S+ \d{4}-\d\d-\d\d; edit and restart with: sudo lesto service restart$")
        self.assertEqual(lines[1:], [f"LESTO_PORT={self.base}"])  # sqlite and loopback need no other key
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
        self.assertFalse(self.password.exists())
        self.assertFalse(self.data.exists(), "the wizard never touches the data dir")
        self.assertIn("Nothing was started", out)
        self.assertNotIn("token create", out, "loopback needs no token command")

    def test_prompts_come_in_the_adrs_order(self):
        code, out, _ = self.run_wizard(stdin="sqlite\n\nloopback\n")
        self.assertEqual(code, 0)
        positions = [out.index(w) for w in ("Database (sqlite or postgresql)", "Port [", "Network (loopback or all)")]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("Data dir", out, "the paths are fixed, not asked")

    def test_the_default_port_is_the_first_free_one_in_the_range(self):
        with listening(self.base):
            code, out, _ = self.run_wizard(stdin="\n\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.config_lines()[1], f"LESTO_PORT={self.base + 1}")
        self.assertIn(f"Port [{self.base + 1}]", out)

    def test_a_typed_port_in_use_is_asked_again_and_a_bad_one_too(self):
        with listening(self.base + 2) as busy:
            taken = busy.getsockname()[1]
            code, out, _ = self.run_wizard(stdin=f"\n{taken}\nabc\n80\n{self.base + 3}\n\n")
        self.assertEqual(code, 0)
        self.assertIn(f"port {taken} is in use", out)
        self.assertEqual(out.count("the port must be a number from 1024 to 65535"), 2)
        self.assertEqual(self.config_lines()[1], f"LESTO_PORT={self.base + 3}")

    def test_network_all_warns_plainly_writes_the_two_keys_and_makes_no_token(self):
        code, out, err = self.run_wizard(stdin="\n\nall\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}", "LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1"])
        for text in (out, err):
            self.assertIn("does not encrypt the connection", text)
        self.assertIn("Tailscale Serve or a reverse proxy", out)
        self.assertIn("sudo lesto token create admin --scope admin --local", out, "the command is printed, not run")
        self.assertFalse((self.data).exists())

    def test_an_invalid_database_or_network_answer_asks_again(self):
        code, out, _ = self.run_wizard(stdin="mysql\n\n\nelsewhere\n\n")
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
        code, out, err = self.run_wizard(stdin=self.answers() + f"{self.base}\nloopback\n", pg=pg)
        self.assertEqual(code, 0, err)
        self.assertEqual((seen[0].host, seen[0].port, seen[0].name, seen[0].user, seen[0].sslmode),
                         ("db.example.net", 5432, "lesto", "lesto", "require"))
        self.assertEqual(self.config_lines()[1:], [
            f"LESTO_PORT={self.base}",
            "LESTO_DATABASE_URL=postgresql://lesto@db.example.net:5432/lesto?sslmode=require",
            f"LESTO_DB_PASSWORD_FILE={self.password}"])
        self.assertEqual(self.password.read_text(), CANARY + "\n")
        self.assertEqual(self.password.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
        self.assertNoCanary(out, err)
        self.assertIn("  ok  driver", out)

    def test_the_sslmode_default_is_prefer_for_localhost_and_require_elsewhere(self):
        _, out, _ = self.run_wizard(stdin=self.answers(host="localhost", ssl="") + f"{self.base}\n\n")
        self.assertIn("(disable, allow, prefer, require, verify-ca, verify-full) [prefer]", out)
        self.assertIn("sslmode=prefer", self.config.read_text())
        shutil.rmtree(self.config.parent)
        _, out, _ = self.run_wizard(stdin=self.answers(host="db.example.net") + f"{self.base}\n\n")
        self.assertIn("[require]", out)

    def test_verify_full_asks_for_the_ca_file(self):
        ca = self.tmp / "ca.pem"
        ca.write_text("-----BEGIN CERTIFICATE-----\n")
        code, out, _ = self.run_wizard(stdin=self.answers(ssl="verify-full") + f"{ca}\n{self.base}\n\n")
        self.assertEqual(code, 0)
        self.assertIn(f"sslmode=verify-full&sslrootcert={ca}", self.config.read_text())

    def test_a_failed_test_offers_retry_and_a_second_try_goes_through(self):
        calls = []

        def pg(p):
            calls.append(p.password)
            return good_pg(version_num="140000", version="14.1")(p) if len(calls) == 1 else good_pg()(p)
        stdin = self.answers() + "r\n" + self.answers()[len("postgresql\n"):] + f"{self.base}\n\n"
        code, out, err = self.run_wizard(stdin=stdin, pg=pg)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 2)
        self.assertIn("PostgreSQL 14 is too old; Lesto needs PostgreSQL 15 or newer.", out)
        self.assertTrue(self.config.exists())
        self.assertNoCanary(out, err)

    def test_back_returns_to_the_database_question_and_sqlite_can_be_chosen(self):
        bad = good_pg(version_num="140000", version="14.1")
        code, out, _ = self.run_wizard(stdin=self.answers() + f"b\nsqlite\n{self.base}\n\n", pg=bad)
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
        console = wizard.Console(stdin=io.StringIO("postgresql\ndb.example.net\n\n\n\n\n\n" + f"{self.base}\n\n"),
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
        code, out, _ = self.run_wizard(stdin=self.answers() + "\nb\nsqlite\n\n\n")
        self.assertEqual(code, 0)
        self.assertIn("already holds a board", out)
        self.assertIn("docs/runbooks/move-to-postgres.md", out)
        self.assertNotIn("LESTO_DATABASE_URL", self.config.read_text())
        shutil.rmtree(self.config.parent)
        code, out, _ = self.run_wizard(stdin=self.answers() + f"{wizard.ACK_WORD}\n{self.base}\n\n")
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
        code, out, err = self.run_wizard(stdin="\n" + "\n" * 4 + "\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertIn("Current settings", out)
        self.assertIn("postgresql, lesto@db.example.net:5432/lesto", out)
        self.assertNoCanary(out, err)

    def test_enter_keeps_every_answer_and_the_password(self):
        self.first_postgres()
        before = self.config_lines()[1:]
        code, _, err = self.run_wizard(stdin="\n\n\n\n\n\n\n\n\n", pg=good_pg())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], before)
        self.assertEqual(self.password.read_text(), CANARY + "\n")

    def test_the_previous_file_is_kept_as_bak_and_other_lines_are_preserved(self):
        self.first_postgres()
        with open(self.config, "a") as fh:
            fh.write("# my note\nLESTO_MIRROR_DIR=/mnt/nas/lesto\n")
        old = self.config.read_bytes()
        code, _, err = self.run_wizard(stdin="sqlite\n\n\n")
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
        code, out, err = self.run_wizard(stdin="sqlite\n\n\n")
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
        code, out, err = self.run_wizard(stdin="\n\n\n\n\n\n\n\n\n")
        self.assertEqual(code, 0, err)
        self.assertIn(f"LESTO_DB_PASSWORD_FILE={elsewhere}", self.config.read_text())
        self.assertFalse(self.password.exists(), "no second password file next to a managed-elsewhere one")
        self.assertEqual(elsewhere.read_text(), "from-the-vault\n")

    def test_the_configured_port_is_kept_when_it_is_still_free(self):
        self.assertEqual(self.unattended({"PORT": self.base + 2})[0], 0)
        code, out, _ = self.run_wizard(stdin="\n\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.config_lines()[1], f"LESTO_PORT={self.base + 2}")

    def test_database_settings_written_by_hand_are_refused_by_name(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("LESTO_DB_HOST=db.example.net\nLESTO_PORT=7700\n")
        before = self.tree()
        code, _, err = self.run_wizard(stdin="\n\n\n")
        self.assertEqual(code, 2)
        self.assertIn("LESTO_DB_HOST", err)
        self.assertNothingWritten(before)

    def test_a_non_postgres_database_url_is_refused(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text("LESTO_DATABASE_URL=mysql://u@h/db\n")
        code, _, err = self.run_wizard(stdin="\n\n\n")
        self.assertEqual(code, 2)
        self.assertIn("LESTO_DATABASE_URL", err)


# ------------------------------------------------------------------------------------------------ unattended

class Unattended(WizardCase):
    def test_no_answers_means_sqlite_loopback_auto_port(self):
        code, out, err = self.unattended()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base}"])
        self.assertNotIn("Database (", out, "no prompts")

    def test_the_answers_file_and_the_environment_with_the_environment_winning(self):
        code, _, err = self.unattended({"PORT": self.base + 1},
                                       file_lines=["# comment", f"LESTO_SETUP_PORT={self.base + 3}", "LESTO_SETUP_BIND=all"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.config_lines()[1:], [f"LESTO_PORT={self.base + 1}", "LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1"])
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
        code, _, err = self.run_wizard(stdin="\n\n\n", root=False)
        self.assertEqual(code, 2)
        self.assertIn("must run as root", err)
        self.assertEqual(self.unattended(root=False)[0], 2)
        self.assertNothingWritten(before)

    def test_2_a_held_instance_lock(self):
        self.data.mkdir(parents=True)
        with open(self.data / "lesto.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = self.tree()
            for run in (lambda: self.run_wizard(stdin="\n\n\n"), self.unattended):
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
            code, out, _ = self.run_wizard(stdin="\n\n\n")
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
        self.assertIn("LESTO_SETUP_BIND" if os.geteuid() == 0 else "must run as root", out.stderr)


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

    def test_a_missing_named_file_is_just_no_settings(self):
        mod = harness.load_server_module(self.tmp, LESTO_CONFIG_FILE=str(self.etc / "nope.env"))
        self.assertEqual(mod.CONFIG_FILE, (self.etc / "nope.env").resolve())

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
