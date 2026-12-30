"""TKT-314: under systemd the unit's stdout is the journal and the server opens its own log file.

The unit used to say StandardOutput=append:/var/log/lesto/server.log. systemd opens that as root and follows a
link, in a folder the service account owns. Now the server opens LESTO_LOG_FILE itself, as whoever runs it, with
O_NOFOLLOW, and only when the setting is there and stdout is not already that file.

In these tests the harness's own log (Server.log_path, the process's stdout and stderr) stands for the journal,
and LESTO_LOG_FILE names another file in the same temp dir. Nothing here needs root or a real systemd.
"""
import os
import stat
import subprocess
import textwrap
import unittest

from harness import PYTHON, ROOT, Server, assert_safe, clean_env, free_port

OPENED = "logs to {} from here on"
REFUSED = "cannot open the log file {}"


class OwnLogCase(unittest.TestCase):
    def server(self, **env):
        srv = Server()
        self.addCleanup(srv.cleanup)
        self.logdir = srv.dir / "var-log"
        self.logdir.mkdir()
        self.own = self.logdir / "server.log"
        srv.extra_env = {"LESTO_LOG_FILE": self.own, **env}
        return srv

    def journal_only(self, srv):
        """The server started, said once why it has no file, and logs to the journal."""
        self.assertTrue(srv.get("/api/health")["ok"])
        journal = srv.log()
        self.assertEqual(journal.count(REFUSED.format(self.own)), 1, journal)
        self.assertIn("journalctl -u lesto", journal)
        self.assertIn("running at", journal)
        self.assertNotIn("from here on", journal)


class ServiceMode(OwnLogCase):
    def test_a_start_writes_its_own_log_and_leaves_one_line_in_the_journal(self):
        srv = self.server()
        old = os.umask(0o077)   # the unit's UMask=0077
        try:
            srv.start()
        finally:
            os.umask(old)
        journal, own = srv.log(), self.own.read_text()
        self.assertEqual(journal.count(OPENED.format(self.own)), 1, journal)
        self.assertEqual(len(journal.strip().splitlines()), 1, journal)   # everything else is in the file
        self.assertIn("running at", own)
        self.assertEqual(stat.S_IMODE(self.own.stat().st_mode), 0o640)   # fchmod, not the umask (TKT-323)
        self.assertTrue(stat.S_ISREG(self.own.lstat().st_mode))
        # later lines go to the file, and the journal stays as it was
        size = srv.log_path.stat().st_size
        srv.ok("POST", "/api/backups")
        self.assertIn("(manual)", self.own.read_text())
        self.assertEqual(srv.log_path.stat().st_size, size)

    def test_the_mode_is_0640_under_the_usual_umask_too(self):
        srv = self.server()
        old = os.umask(0o022)
        try:
            srv.start()
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(self.own.stat().st_mode), 0o640)

    def test_an_existing_log_is_appended_to(self):
        srv = self.server()
        self.own.write_text("an older line\n")
        srv.start()
        own = self.own.read_text()
        self.assertTrue(own.startswith("an older line\n"))
        self.assertIn("running at", own)

    def test_an_existing_log_keeps_its_mode(self):
        """TKT-323: only a file the server creates is given 0640; one that is there may be the operator's choice."""
        for mode in (0o600, 0o644):
            with self.subTest(mode=oct(mode)):
                srv = self.server()
                self.own.write_text("an older line\n")
                self.own.chmod(mode)
                srv.start()
                self.assertIn("running at", self.own.read_text())
                self.assertEqual(stat.S_IMODE(self.own.stat().st_mode), mode)

    def test_a_refused_setting_is_in_the_file_too(self):
        """The redirect is the first step of the start, so a refusal (exit 2) is where the docs say to look."""
        srv = self.server(LESTO_HOST="0.0.0.0")   # exposed without LESTO_ALLOW_REMOTE: refused before the bind
        proc = srv.spawn()
        self.addCleanup(proc.kill)
        self.assertEqual(proc.wait(timeout=60), 2)
        self.assertIn("LESTO_ALLOW_REMOTE", self.own.read_text())
        self.assertEqual(srv.log().count(OPENED.format(self.own)), 1)

    def test_its_rotation_works_and_does_not_write_through_a_planted_link(self):
        srv = self.server(LESTO_LOG_MAX_BYTES=1500, LESTO_LOG_KEEP=2)
        victim = srv.dir / "victim"
        victim.write_text("untouched\n")
        (self.logdir / "server.log.1").symlink_to(victim)   # planted where the rotation renames to
        srv.start()
        for _ in range(60):
            srv.ok("POST", "/api/backups")   # each logs one line
        self.assertEqual(sorted(p.name for p in self.logdir.iterdir()), ["server.log", "server.log.1", "server.log.2"])
        self.assertEqual(victim.read_text(), "untouched\n")
        for p in self.logdir.iterdir():
            if not p.is_symlink():   # the planted link itself may have been moved to .2, never written through
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o640, p)
        self.assertFalse(self.own.is_symlink())
        self.assertLess(self.own.stat().st_size, 1500 + 200)
        self.assertTrue(srv.get("/api/health")["ok"])

    def test_a_rotation_leaves_server_log_0640_under_any_umask(self):
        """TKT-323: the unit's UMask=0077 made the re-created server.log 0600. The file that was there before the
        start keeps its mode when it becomes server.log.1 (install.sh makes it 0640; here 0600, to tell them
        apart), and nothing in the folder is readable by others."""
        for umask in (0o077, 0o022):
            with self.subTest(umask=oct(umask)):
                srv = self.server(LESTO_LOG_MAX_BYTES=1500, LESTO_LOG_KEEP=5)
                self.own.write_text("made before the start\n")
                self.own.chmod(0o600)
                old = os.umask(umask)
                try:
                    srv.start()
                finally:
                    os.umask(old)
                for _ in range(200):
                    srv.ok("POST", "/api/backups")   # each logs one line
                    if (self.logdir / "server.log.1").exists():
                        break
                self.assertEqual(sorted(p.name for p in self.logdir.iterdir()), ["server.log", "server.log.1"])
                first = self.logdir / "server.log.1"
                self.assertTrue(first.read_text().startswith("made before the start\n"))
                self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(self.own.stat().st_mode), 0o640)
                for p in self.logdir.iterdir():
                    self.assertEqual(stat.S_IMODE(p.stat().st_mode) & 0o007, 0, p)
                srv.ok("POST", "/api/backups")
                self.assertIn("(manual)", self.own.read_text())   # and the new file is the one written to


class NeverThroughALink(OwnLogCase):
    """A link at the log's name is not followed, whatever it points at: the server says so and logs to stderr."""

    def test_a_dangling_link_is_not_followed_and_its_target_is_not_created(self):
        srv = self.server()
        target = srv.dir / "elsewhere" / "created-by-nobody"
        target.parent.mkdir()
        self.own.symlink_to(target)
        srv.start()
        self.journal_only(srv)
        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.iterdir()), [])
        self.assertTrue(self.own.is_symlink())   # left as evidence, never replaced

    def test_a_link_to_a_file_is_not_followed_and_the_file_is_untouched(self):
        srv = self.server()
        target = srv.dir / "victim"
        target.write_text("untouched\n")
        target.chmod(0o644)
        before = target.stat()
        self.own.symlink_to(target)
        srv.start()
        srv.ok("POST", "/api/backups")
        self.journal_only(srv)
        after = target.stat()
        self.assertEqual(target.read_text(), "untouched\n")
        self.assertEqual((after.st_size, after.st_mtime_ns, after.st_mode), (before.st_size, before.st_mtime_ns,
                                                                             before.st_mode))
        self.assertTrue(self.own.is_symlink())

    def test_a_link_to_a_directory_is_not_followed(self):
        srv = self.server()
        target = srv.dir / "a-directory"
        target.mkdir()
        self.own.symlink_to(target, target_is_directory=True)
        srv.start()
        self.journal_only(srv)
        self.assertEqual(list(target.iterdir()), [])
        self.assertTrue(self.own.is_symlink())

    def test_a_directory_or_a_fifo_at_the_name_does_not_stop_or_hang_the_start(self):
        for kind in ("directory", "fifo"):
            with self.subTest(kind=kind):
                srv = self.server()
                self.own.mkdir() if kind == "directory" else os.mkfifo(self.own)
                srv.start()   # a FIFO opened for writing without O_NONBLOCK would wait for a reader forever
                self.journal_only(srv)

    @unittest.skipIf(os.geteuid() == 0, "root can open any file")
    def test_a_file_the_account_cannot_write_means_the_journal(self):
        """What an older version's systemd leaves when it created the file itself: root's, mode 0600."""
        srv = self.server()
        self.own.write_text("root's\n")
        self.own.chmod(0)
        srv.start()
        self.journal_only(srv)
        self.own.chmod(0o600)
        self.assertEqual(self.own.read_text(), "root's\n")

    def test_a_missing_folder_means_the_journal(self):
        srv = self.server()
        srv.extra_env["LESTO_LOG_FILE"] = self.own = self.logdir / "missing" / "server.log"
        srv.start()
        self.journal_only(srv)
        self.assertFalse(self.own.parent.exists())   # the server makes no folder for its log


class NoOp(unittest.TestCase):
    """launchd, a checkout's service and the tests hand the server its log as stdout: nothing changes for them."""

    def start(self, **env):
        srv = Server(extra_env=env)
        self.addCleanup(srv.cleanup)
        return srv

    def test_nothing_is_opened_when_the_setting_is_absent(self):
        srv = self.start().start()
        log = srv.log()
        self.assertIn("running at", log)
        self.assertNotIn("from here on", log)
        self.assertNotIn("cannot open the log file", log)
        self.assertFalse((srv.dir / "logs").exists())   # the default LOG_FILE was never created

    def test_nothing_is_opened_when_stdout_already_is_the_file(self):
        srv = self.start()
        srv.extra_env = {"LESTO_LOG_FILE": srv.log_path}
        srv.log_path.touch()
        before = srv.log_path.stat()
        srv.start()
        log = srv.log()
        self.assertIn("running at", log)
        self.assertNotIn("from here on", log)
        self.assertNotIn("cannot open the log file", log)
        after = srv.log_path.stat()
        self.assertEqual((after.st_ino, stat.S_IMODE(after.st_mode)), (before.st_ino, stat.S_IMODE(before.st_mode)))

    def test_nothing_is_opened_when_stdout_is_the_file_reached_through_a_link(self):
        """The live board's shape if its log folder is ever a link: the name leads to stdout's file, so leave it."""
        srv = self.start()
        srv.log_path.touch()
        alias = srv.dir / "alias.log"
        alias.symlink_to(srv.log_path)
        srv.extra_env = {"LESTO_LOG_FILE": alias}
        srv.start()
        log = srv.log()
        self.assertIn("running at", log)
        self.assertNotIn("from here on", log)
        self.assertNotIn("cannot open the log file", log)


class RotationRace(unittest.TestCase):
    """Rotation renames server.log and creates a new one. A link put at the name in between is not followed."""

    SCRIPT = textwrap.dedent("""
        import importlib.util, os, sys
        spec = importlib.util.spec_from_file_location("server_under_test", sys.argv[1])
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        real = os.replace
        def replace_then_plant(src, dst):
            real(src, dst)
            if str(src) == str(mod.LOG_FILE):
                os.symlink(sys.argv[2], mod.LOG_FILE)
        mod.os.replace = replace_then_plant
        mod.log("the line that triggers the rotation")
        mod.log("the line after it")
        sys.exit(0 if not mod.stdout_is_log_file() else 3)
    """)

    def run_case(self, existing_target):
        srv = Server()   # only for its temp dir and cleanup: no server is started
        self.addCleanup(srv.cleanup)
        work = assert_safe(srv.dir)
        log, target = work / "server.log", work / "target"
        if existing_target:
            target.write_text("untouched\n")
        log.write_text("x" * 2000 + "\n")
        env = clean_env(LESTO_PORT=free_port(), LESTO_DB=work / "lesto.db", LESTO_DATA_DIR=work,
                        LESTO_LOG_FILE=log, LESTO_LOG_MAX_BYTES=1000, LESTO_LOG_KEEP=3)
        with open(log, "a") as out:
            r = subprocess.run([PYTHON, "-c", self.SCRIPT, str(ROOT / "server.py"), str(target)], env=env, cwd=work,
                               stdout=out, stderr=subprocess.STDOUT, timeout=120)
        rotated = (work / "server.log.1").read_text()
        self.assertEqual(r.returncode, 0, rotated)
        self.assertTrue(log.is_symlink())
        # logging went on in the renamed file, and said why
        self.assertIn("log rotation failed", rotated)
        self.assertIn("the line that triggers the rotation", rotated)
        self.assertIn("the line after it", rotated)
        self.assertFalse((work / "server.log.2").exists())   # and it did not rotate again through the link
        return target

    def test_a_dangling_link_planted_during_rotation_creates_nothing(self):
        self.assertFalse(self.run_case(existing_target=False).exists())

    def test_a_link_to_a_file_planted_during_rotation_leaves_the_file_alone(self):
        self.assertEqual(self.run_case(existing_target=True).read_text(), "untouched\n")


if __name__ == "__main__":
    unittest.main()
