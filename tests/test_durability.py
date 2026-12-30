"""Crash safety and self-recovery: a live server goes down in power outages and laptop sleeps."""
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import ROOT, Server, ServerTestCase, assert_safe, free_port, load_server_module, sqlite_only


def next_second():
    """Snapshot names have 1s resolution; a second snapshot in the same second replaces the first."""
    time.sleep(1.05 - time.time() % 1)


def open_fds(pid):
    proc = Path(f"/proc/{pid}/fd")
    if proc.is_dir():  # Linux: no lsof needed (slim CI images lack it); only deltas are compared
        return len(list(proc.iterdir()))
    out = subprocess.run(["lsof", "-p", str(pid)], capture_output=True, text=True).stdout
    return len(out.splitlines())


@sqlite_only("kill -9 durability, snapshots and auto-restore of the SQLite file")
class DurabilityTests(unittest.TestCase):
    mirror = False

    def setUp(self):
        self.srv = Server(mirror=self.mirror)
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.srv.ok("POST", "/api/projects", {"key": "DU", "name": "Durable"})
        self.srv.ok("POST", "/api/projects/DU/tickets", {"title": "survives"})

    def titles(self):
        return [t["title"] for t in self.srv.get("/api/projects/DU/tickets")]

    def test_survives_kill_9(self):
        """Power-cut stand-in: no shutdown hook runs, committed writes must still be there."""
        self.srv.ok("PATCH", "/api/tickets/DU-1", {"status": "done"})
        self.srv.kill()
        self.srv.start()
        self.assertEqual(self.srv.get("/api/tickets/DU-1")["status"], "done")

    def test_snapshots_on_startup_and_shutdown(self):
        self.assertEqual(len(self.srv.snapshots()), 1)  # startup
        next_second()
        self.srv.stop()  # dirty -> shutdown snapshot
        self.assertEqual(len(self.srv.snapshots()), 2)
        next_second()
        self.srv.start()
        self.srv.stop()  # clean -> none taken at shutdown
        self.assertEqual(len(self.srv.snapshots()), 3)  # only the new startup one

    def test_manual_backup_endpoint(self):
        name = self.srv.ok("POST", "/api/backups")["backup"]
        self.assertIn(name, [b["file"] for b in self.srv.get("/api/backups")])

    def corrupt_db(self):
        self.srv.stop()
        for suffix in ("-wal", "-shm"):
            (self.srv.dir / f"lesto.db{suffix}").unlink(missing_ok=True)
        with open(self.srv.db, "r+b") as f:
            f.write(b"\x00garbage" * 512)

    def test_corrupt_db_is_quarantined_and_restored(self):
        self.corrupt_db()
        self.srv.start()
        self.assertEqual(self.titles(), ["survives"])
        quarantined = list(self.srv.dir.glob("corrupt-*/lesto.db"))
        self.assertEqual(len(quarantined), 1, self.srv.log())

    def test_restore_skips_corrupt_snapshots(self):
        next_second()
        self.srv.stop()  # shutdown snapshot holds "survives"
        next_second()
        self.srv.start()  # startup snapshot holds it too
        self.srv.stop()
        snaps = self.srv.snapshots()
        newest = snaps[-1]
        newest.write_bytes(b"not a database")
        self.corrupt_db()
        self.srv.start()
        self.assertEqual(self.titles(), ["survives"])
        self.assertIn(f"restored database from {snaps[-2]}", self.srv.log())

    def test_missing_db_is_restored(self):
        self.srv.stop()
        for f in self.srv.dir.glob("lesto.db*"):
            f.unlink()
        self.srv.start()
        self.assertEqual(self.titles(), ["survives"])

    def test_no_fd_leak(self):
        """TKT-4: every request used to leak a connection until the server hit EMFILE."""
        pid = self.srv.proc.pid
        for _ in range(20):
            self.srv.get("/api/projects/DU/board")
        before = open_fds(pid)
        for i in range(150):
            self.srv.get("/api/projects/DU/board")
            self.srv.ok("PATCH", "/api/tickets/DU-1", {"title": f"t{i}"})
        self.assertLess(open_fds(pid) - before, 15)


class RestartHintByInstall(unittest.TestCase):
    """TKT-334: the "already running" lines named bin/restart on a packaged install, which has no such file. The
    sentence follows lesto.layout.detect(): bin/restart in a checkout, `sudo lesto service restart` for the zip and
    for pip in a venv, and no command at all for anything else."""

    BUSY = OSError(48, "Address already in use")

    def setUp(self):
        d = Path(tempfile.mkdtemp(prefix="lesto-hint-"))
        self.addCleanup(shutil.rmtree, d, True)
        self.m = load_server_module(d)

    def lines(self, kind):
        detect = (mock.Mock(side_effect=OSError("cannot look")) if kind is None
                  else mock.Mock(return_value=self.m.layout.Install(kind, "/somewhere")))
        with mock.patch.object(self.m.layout, "detect", detect):
            return self.m.busy_port_service_line(self.BUSY), self.m.busy_port_hint(self.BUSY), \
                self.m.instance_lock_hint()

    def test_this_run_is_a_checkout_and_its_words_are_the_old_ones(self):
        self.assertEqual(self.m.install_kind(), "checkout")
        service, terminal, lock = self.lines("checkout")
        self.assertEqual(service, f"cannot listen on {self.m.HOST}:{self.m.PORT} (Address already in use); another "
                                  "Lesto instance is probably running. Use bin/restart, not install-service, to "
                                  "restart. Exiting in 60s.")
        self.assertIn(f"already running at http://127.0.0.1:{self.m.PORT} (bin/restart restarts it). To run", terminal)
        self.assertIn("LESTO_DATA_DIR=/some/other/dir bin/start, then export", terminal)
        self.assertIn("is already running (bin/restart restarts it). To run", lock)

    def test_a_packaged_install_is_told_lesto_service_restart(self):
        for kind in ("zip", "venv"):
            with self.subTest(kind=kind):
                service, terminal, lock = self.lines(kind)
                self.assertEqual(service, f"cannot listen on {self.m.HOST}:{self.m.PORT} (Address already in use); "
                                          "another Lesto instance is probably running. Use `sudo lesto service "
                                          "restart` to restart the service. Exiting in 60s.")
                self.assertIn(f"already running at http://127.0.0.1:{self.m.PORT} (sudo lesto service restart "
                              "restarts the service). To run", terminal)
                self.assertIn("LESTO_DATA_DIR=/some/other/dir lesto serve, then export", terminal)
                self.assertIn("is already running (sudo lesto service restart restarts the service). To run", lock)
                for line in (service, terminal, lock):
                    self.assertNotIn("bin/", line)
                    self.assertNotIn("install-service", line)

    def test_an_install_that_is_neither_names_no_command(self):
        for kind in ("other", None):        # None: detect() itself failed; a hint never stops the start
            with self.subTest(kind=kind):
                service, terminal, lock = self.lines(kind)
                self.assertEqual(service, f"cannot listen on {self.m.HOST}:{self.m.PORT} (Address already in use); "
                                          "another Lesto instance is probably running. Stop the other process "
                                          "first. Exiting in 60s.")
                self.assertIn(f"already running at http://127.0.0.1:{self.m.PORT}. To run", terminal)
                self.assertIn("is already running. To run", lock)
                for line in (service, terminal, lock):
                    self.assertNotIn("restart", line)
                    self.assertNotIn("bin/", line)


@sqlite_only("the duplicate-instance guard on the SQLite file (Postgres: the lease, TKT-121)")
class BindFirstTests(ServerTestCase):
    def test_duplicate_instance_does_not_snapshot(self):
        """TKT-5: a second instance crash-looped and its startup snapshots evicted all history."""
        before = self.srv.snapshots()
        next_second()  # else a dup snapshot would just overwrite the same-second startup one
        dup = Server(workdir=self.srv.dir, port=self.srv.port)
        dup.log_path = self.srv.dir / "dup.log"
        proc = dup.spawn()
        try:
            deadline = time.time() + 10
            while "cannot listen" not in dup.log() and time.time() < deadline:
                time.sleep(0.1)
            self.assertIn("cannot listen", dup.log())
            self.assertIsNone(proc.poll(), "should back off (sleep) instead of exiting immediately")
            self.assertEqual(self.srv.snapshots(), before)
            self.assertTrue(self.srv.get("/api/health")["ok"])
        finally:
            proc.kill()
            proc.wait()

    def spawn_on_tty(self, dup, argv=None, **extra):
        """Start a duplicate with a pseudo-terminal as stdin, as when a person runs bin/start in a terminal."""
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        env = dup.env()
        env.update(extra)
        with open(dup.log_path, "a") as log:
            try:
                proc = subprocess.Popen(argv or [sys.executable, "-u", str(ROOT / "server.py")], cwd=dup.dir,
                                        env=env, stdin=slave, stdout=log, stderr=subprocess.STDOUT)
            finally:
                os.close(slave)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait()))
        return proc

    def assert_exits_at_once_with_hint(self, dup, proc):
        started = time.time()
        rc = proc.wait(timeout=20)
        self.assertLess(time.time() - started, 20)
        self.assertEqual(rc, 1, dup.log())
        log = dup.log()
        self.assertIn(f"cannot listen on 127.0.0.1:{self.srv.port}", log)
        self.assertIn(f"already running at http://127.0.0.1:{self.srv.port} (bin/restart", log)
        self.assertIn("LESTO_PORT=7788 LESTO_DATA_DIR=", log)  # both: the same data dir would hit the lock
        self.assertIn("export LESTO_URL=http://127.0.0.1:7788", log)
        self.assertIn("Exiting now", log)
        self.assertNotIn("Exiting in 60s", log)

    def test_busy_port_on_a_terminal_exits_at_once_with_a_hint(self):
        """TKT-177: run by hand, a busy port is answered now (with the fix), not after the launchd back-off."""
        before = self.srv.snapshots()
        next_second()
        dup = Server(workdir=self.srv.dir, port=self.srv.port)
        dup.log_path = self.srv.dir / "dup.log"
        self.assert_exits_at_once_with_hint(dup, self.spawn_on_tty(dup))
        self.assertEqual(self.srv.snapshots(), before)  # still bind-first: the DB was never touched
        self.assertTrue(self.srv.get("/api/health")["ok"])

    def assert_backs_off(self, dup, proc, marker="cannot listen"):
        deadline = time.time() + 10
        while marker not in dup.log() and time.time() < deadline:
            time.sleep(0.1)
        self.assertIn("Exiting in 60s", dup.log())
        self.assertNotIn("Exiting now", dup.log())
        self.assertIsNone(proc.poll(), "a service must back off instead of exiting at once")

    def dup_on_busy_port(self):
        dup = Server(workdir=self.srv.dir, port=self.srv.port)
        dup.log_path = self.srv.dir / "dup.log"
        return dup

    def test_busy_port_in_a_terminal_under_a_systemd_unit_exits_at_once(self):
        """TKT-280: a desktop terminal is started by a systemd user unit, so the shell in it inherits
        INVOCATION_ID (and SYSTEMD_EXEC_PID, the terminal emulator's pid). That is a person, not a service."""
        before = self.srv.snapshots()
        next_second()
        for name, extra in (("old systemd, no SYSTEMD_EXEC_PID", {}),
                            ("systemd 248+, the emulator's pid", {"SYSTEMD_EXEC_PID": "1"}),
                            ("an empty SYSTEMD_EXEC_PID", {"SYSTEMD_EXEC_PID": ""})):
            with self.subTest(name):
                dup = self.dup_on_busy_port()
                dup.log_path.unlink(missing_ok=True)
                proc = self.spawn_on_tty(dup, INVOCATION_ID="0123456789abcdef", **extra)
                self.assert_exits_at_once_with_hint(dup, proc)
        self.assertEqual(self.srv.snapshots(), before)  # still bind-first: the DB was never touched
        self.assertTrue(self.srv.get("/api/health")["ok"])

    def test_busy_port_under_systemd_keeps_the_back_off(self):
        """TKT-5 stays for systemd: stdin is not a TTY (the units we install), whatever the variables say."""
        for name, extra in (("INVOCATION_ID", {"INVOCATION_ID": "0123456789abcdef"}),
                            ("nohup, cron: neither", {})):
            with self.subTest(name):
                dup = self.dup_on_busy_port()
                dup.log_path.unlink(missing_ok=True)
                env = dup.env()
                env.update(extra)
                with open(dup.log_path, "a") as log:
                    proc = subprocess.Popen([sys.executable, "-u", str(ROOT / "server.py")], cwd=dup.dir, env=env,
                                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                self.addCleanup(lambda proc=proc: (proc.poll() is None and proc.kill(), proc.wait()))
                self.assert_backs_off(dup, proc)
                proc.kill()
                proc.wait()

    def test_busy_port_in_a_systemd_unit_with_a_tty_keeps_the_back_off(self):
        """TKT-5 stays even if a unit gives the server a TTY (StandardInput=tty): systemd names the process it
        started in SYSTEMD_EXEC_PID, and that is the server (bin/start execs it) or its parent (a wrapper that
        doesn't)."""
        server = f'"{sys.executable}" -u "{ROOT / "server.py"}"'
        for name, script in (("the unit's own process", f"SYSTEMD_EXEC_PID=$$ exec {server}"),
                             ("its child", f"export SYSTEMD_EXEC_PID=$$; {server}; exit $?")):
            with self.subTest(name):
                dup = self.dup_on_busy_port()
                dup.log_path.unlink(missing_ok=True)
                proc = self.spawn_on_tty(dup, argv=["/bin/sh", "-c", script], INVOCATION_ID="0123456789abcdef")
                self.assert_backs_off(dup, proc)
                subprocess.run(["pkill", "-P", str(proc.pid)], check=False)  # the wrapper's server, if any
                proc.kill()
                proc.wait()

    def test_instance_lock_in_a_terminal_under_a_systemd_unit_exits_at_once(self):
        """TKT-280: the instance-lock refusal answers a person at once too, INVOCATION_ID or not."""
        dup = Server(workdir=self.srv.dir, port=free_port())
        dup.log_path = self.srv.dir / "dup.log"
        proc = self.spawn_on_tty(dup, INVOCATION_ID="0123456789abcdef", SYSTEMD_EXEC_PID="1")
        self.assertEqual(proc.wait(timeout=20), 1, dup.log())
        self.assertIn("lesto.lock is locked", dup.log())
        self.assertIn("Exiting now", dup.log())
        self.assertNotIn("Exiting in", dup.log())

    def test_instance_lock_on_a_terminal_exits_at_once(self):
        """TKT-177: the same data dir on another port hits the instance lock; in a terminal that answers now too."""
        before = self.srv.snapshots()
        next_second()
        dup = Server(workdir=self.srv.dir, port=free_port())
        dup.log_path = self.srv.dir / "dup.log"
        proc = self.spawn_on_tty(dup)
        self.assertEqual(proc.wait(timeout=20), 1, dup.log())
        log = dup.log()
        self.assertIn("lesto.lock is locked", log)
        self.assertIn("is already running", log)
        self.assertIn("LESTO_DATA_DIR", log)
        self.assertIn("Exiting now", log)
        self.assertNotIn("Exiting in", log)
        self.assertEqual(self.srv.snapshots(), before)
        self.assertTrue(self.srv.get("/api/health")["ok"])

    def test_instance_lock_off_a_terminal_keeps_the_back_off(self):
        """TKT-5/TKT-68: under launchd (stdin /dev/null) the lock refusal still waits before exiting."""
        dup = Server(workdir=self.srv.dir, port=free_port())
        dup.log_path = self.srv.dir / "dup.log"
        proc = dup.spawn()
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait()))
        deadline = time.time() + 10
        while "is locked" not in dup.log() and time.time() < deadline:
            time.sleep(0.1)
        self.assertIn("Exiting in 60s", dup.log())
        self.assertIsNone(proc.poll(), "a service must back off instead of exiting at once")

    def test_bin_start_on_a_terminal_exits_at_once(self):
        """TKT-177 end to end: bin/start (exec, so the terminal reaches server.py) on a busy port, in a copy of
        the checkout with a throwaway HOME."""
        venv = ROOT / ".venv" / "bin" / "python"
        if not venv.exists():
            self.skipTest("needs this checkout's .venv (bin/setup)")
        tmp = assert_safe(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        repo, home = tmp / "checkout", tmp / "home"
        (repo / "bin").mkdir(parents=True)
        home.mkdir()
        for name in ("start", "runtime_env.py"):
            shutil.copy2(ROOT / "bin" / name, repo / "bin" / name)
        for name in ("server.py", "VERSION"):
            shutil.copy2(ROOT / name, repo / name)
        for name in ("lesto", "static", "docs", "requirements"):
            (repo / name).symlink_to(ROOT / name)
        (repo / ".venv").symlink_to((ROOT / ".venv").resolve())
        dup = Server(workdir=self.srv.dir, port=self.srv.port)
        dup.log_path = self.srv.dir / "dup.log"
        proc = self.spawn_on_tty(dup, argv=[str(repo / "bin" / "start")], HOME=str(home))
        self.assert_exits_at_once_with_hint(dup, proc)
        self.assertTrue(self.srv.get("/api/health")["ok"])


class ClientSettingTests(unittest.TestCase):
    """TKT-177 (architect's ruling): LESTO_URL is the clients' only setting; the server says what to set."""

    def test_startup_line_names_the_client_url(self):
        srv = Server(dialect="sqlite")
        self.addCleanup(srv.cleanup)
        srv.start()  # a random port, never 7777
        self.assertIn(f"clients: export LESTO_URL=http://127.0.0.1:{srv.port}", srv.log())

    def test_line_only_off_the_default(self):
        d = assert_safe(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, d, True)
        mod = load_server_module(d)
        line = mod.client_setting_line
        self.assertIsNone(line("127.0.0.1", 7777))
        self.assertIsNone(line("localhost", 7777))
        self.assertEqual(line("127.0.0.1", 7788), "clients: export LESTO_URL=http://127.0.0.1:7788")
        self.assertEqual(line("0.0.0.0", 7777), "clients: export LESTO_URL=http://127.0.0.1:7777")
        self.assertEqual(line("192.168.1.5", 7777), "clients: export LESTO_URL=http://192.168.1.5:7777")
        self.assertEqual(line("::1", 7788), "clients: export LESTO_URL=http://[::1]:7788")


class MirrorTests(DurabilityTests):
    mirror = True

    def test_mirror_contents(self):
        self.srv.stop()
        m = self.srv.mirror
        self.assertTrue((m / "lesto-latest.db").is_file())
        self.assertIn('"survives"', (m / "lesto-latest.json").read_text())
        self.assertEqual(len(list((m / "daily").glob("lesto-*.db"))), 1)
        self.assertEqual(len(list((m / "daily").glob("lesto-*.json"))), 1)
        self.assertEqual(list(m.rglob(".*.tmp")), [])

    def test_recovers_from_mirror_after_total_local_loss(self):
        self.srv.stop()
        for f in self.srv.dir.glob("lesto.db*"):
            f.unlink()
        shutil.rmtree(self.srv.backups)
        self.srv.start()
        self.assertEqual(self.titles(), ["survives"])
        self.assertIn("lesto-latest.db", self.srv.log())

    def test_broken_mirror_does_not_break_local_backups(self):
        shutil.rmtree(self.srv.mirror)
        self.srv.mirror.write_text("a file where the folder should be")
        name = self.srv.ok("POST", "/api/backups")["backup"]
        self.assertTrue((self.srv.backups / name).is_file())
        self.assertIn("mirror copy failed", self.srv.log())


@sqlite_only("snapshot and mirror freshness of the SQLite file")
class BackupMonitoringTests(unittest.TestCase):
    """TKT-9: /api/health reports snapshot/mirror freshness and warns when they fail."""

    def health(self, srv):
        return srv.get("/api/health")["backups"]

    def wait_for(self, srv, pred, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            h = self.health(srv)
            if pred(h):
                return h
            time.sleep(0.2)
        self.fail(f"condition not met; last health: {h}")

    def test_healthy_reports_times_and_no_warnings(self):
        srv = Server(mirror=True)
        self.addCleanup(srv.cleanup)
        srv.start()
        h = self.health(srv)
        self.assertTrue(h["last_snapshot"] and h["last_mirror"])
        self.assertEqual(h["warnings"], [])

    def test_mirror_failure_warns_and_clears(self):
        srv = Server(mirror=True)
        self.addCleanup(srv.cleanup)
        srv.start()
        shutil.rmtree(srv.mirror)
        srv.mirror.write_text("a file where the folder should be")
        srv.ok("POST", "/api/backups")
        h = self.health(srv)
        self.assertEqual(len(h["warnings"]), 1)
        self.assertIn("mirror", h["warnings"][0])
        srv.mirror.unlink()
        next_second()
        srv.ok("POST", "/api/backups")
        self.assertEqual(self.health(srv)["warnings"], [])

    def test_failing_snapshots_warn(self):
        srv = Server(extra_env={"BATON_BACKUP_SECONDS": 1})
        self.addCleanup(srv.cleanup)
        srv.start()
        shutil.rmtree(srv.backups)
        srv.backups.write_text("blocks the backup folder")
        srv.ok("POST", "/api/projects", {"key": "BK", "name": "x"})  # dirty -> loop tries a snapshot
        h = self.wait_for(srv, lambda h: h["warnings"])
        self.assertIn("Snapshots are failing", h["warnings"][0])
        self.assertTrue(h["unsaved_since"])
        srv.backups.unlink()
        h = self.wait_for(srv, lambda h: not h["warnings"])
        self.assertIsNone(h["unsaved_since"])

    def test_unsaved_changes_overdue_warning(self):
        d = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        mod = load_server_module(d)
        mod.mark_dirty()
        self.assertEqual(mod.backup_health()["warnings"], [])
        later = time.time() + 2 * mod.BACKUP_INTERVAL + 120
        self.assertIn("not in any snapshot", mod.backup_health(later)["warnings"][0])


class LogRotationTests(unittest.TestCase):
    """TKT-10: launchd owns stdout, so the server rotates its own log file."""

    def test_log_rotates_and_keeps_n_files(self):
        srv = Server()
        srv.extra_env = {"BATON_LOG_FILE": srv.log_path, "BATON_LOG_MAX_BYTES": 1500, "BATON_LOG_KEEP": 2}
        self.addCleanup(srv.cleanup)
        srv.start()
        for _ in range(60):
            srv.ok("POST", "/api/backups")  # each logs one line
        srv.ok("POST", "/api/backups")
        rotated = sorted(p.name for p in srv.dir.glob("server.log.*"))
        self.assertEqual(rotated, ["server.log.1", "server.log.2"])
        self.assertLess(srv.log_path.stat().st_size, 1500 + 200)
        # new file is the live one (on Postgres the manual "backup" is the JSON export, ADR-0010 §6)
        self.assertIn("export (manual)" if srv.dialect == "postgresql" else "backup (manual)", srv.log())
        self.assertTrue(srv.get("/api/health")["ok"])

    def test_no_rotation_when_stdout_is_not_the_log_file(self):
        srv = Server(extra_env={"BATON_LOG_MAX_BYTES": 100})  # LOG_FILE defaults to <db dir>/logs/
        self.addCleanup(srv.cleanup)
        srv.start()
        for _ in range(10):
            srv.ok("POST", "/api/backups")
        self.assertEqual(list(srv.dir.rglob("server.log.*")), [])
        self.assertGreater(srv.log_path.stat().st_size, 100)


class ConfigFileTests(unittest.TestCase):
    def test_config_env_is_read_next_to_the_db(self):
        """TKT-14: settings come from <db dir>/config.env, never from production data/."""
        srv = Server()
        self.addCleanup(srv.cleanup)
        (srv.dir / "config.env").write_text(f"# test\nLESTO_MIRROR_DIR={srv.dir / 'cfg-mirror'}\n")
        srv.start()
        self.assertTrue(wait_for_file(srv.dir / "cfg-mirror" / latest_mirror_file(srv)))

    def test_pre_rename_config_env_still_works(self):
        """TKT-99: the live data/config.env says BATON_MIRROR_DIR; it must keep feeding the mirror."""
        srv = Server()
        self.addCleanup(srv.cleanup)
        (srv.dir / "config.env").write_text(f"BATON_MIRROR_DIR={srv.dir / 'old-mirror'}\n"
                                            f"TICKETING_BACKUP_KEEP_RECENT=3\n")
        srv.start()
        self.assertTrue(wait_for_file(srv.dir / "old-mirror" / latest_mirror_file(srv)))


def latest_mirror_file(srv):
    """What the mirror's newest copy is called: the snapshot on SQLite, the JSON export on Postgres (ADR-0010 §6)."""
    return "lesto-latest.json" if srv.dialect == "postgresql" else "lesto-latest.db"


def wait_for_file(path, timeout=10):
    """The startup snapshot is written before health turns ok; the startup export right after, in the
    startup thread, so it may land a moment later."""
    deadline = time.time() + timeout
    while not path.is_file() and time.time() < deadline:
        time.sleep(0.05)
    return path.is_file()


if __name__ == "__main__":
    unittest.main()
