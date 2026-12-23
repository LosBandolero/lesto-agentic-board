"""`lesto restore` and bin/restore (TKT-174) on throwaway servers: temp dirs, random ports, never data/ or 7777.

bin/restore's service handling runs against stub `systemctl`, `launchctl` and `sudo` commands first on PATH, with
HOME pointed at a temp dir, so it can never stop or start a real service. The stubs record their arguments and
"stop" the throwaway server by signalling its pid.
"""
import contextlib
import io
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from harness import PYTHON, ROOT, Server, assert_safe, clean_env, other_case, sqlite_only

V1 = "/api/v1"
LESTO = ROOT / "bin" / "lesto"
RESTORE = ROOT / "bin" / "restore"
REASON = "a SQLite snapshot restored over the database file"


def stub(path, body):
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@sqlite_only(REASON)
class LestoRestore(unittest.TestCase):
    """The command itself, on the instance the server would use (LESTO_DB, LESTO_DATA_DIR, the port)."""

    def setUp(self):
        self.srv = Server(dialect="sqlite", mirror=True)
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.srv.ok("POST", V1 + "/projects", {"key": "OLD", "name": "in the snapshot"})
        snap = self.srv.ok("POST", V1 + "/backups", {})
        self.snapshot = self.srv.dir / "aside.db"
        shutil.copy2(self.srv.backups / snap["file"], self.snapshot)
        self.snapshot_name = snap["file"]
        self.srv.ok("POST", V1 + "/projects", {"key": "NEW", "name": "after the snapshot"})

    def lesto(self, *args, env=None):
        return subprocess.run([PYTHON, str(LESTO), "restore", *args], env=env or self.srv.env(), cwd=self.srv.dir,
                              capture_output=True, text=True, timeout=120)

    def keys(self):
        return sorted(p["key"] for p in self.srv.get("/api/projects"))

    def epoch(self):
        return self.srv.sql("SELECT value FROM meta WHERE key = 'epoch'")[0][0]

    def test_lists_local_and_mirror_snapshots(self):
        r = self.lesto()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(self.snapshot_name, r.stdout)
        self.assertIn(f"mirror ({self.srv.mirror})", r.stdout)
        self.assertIn("lesto-latest.db", r.stdout)

    def test_refused_while_the_server_runs(self):
        r = self.lesto(str(self.snapshot))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("instance lock", r.stderr)
        self.assertIn("stop the server first", r.stderr)
        self.assertFalse((self.srv.dir / "replaced").exists())
        self.assertEqual(self.keys(), ["NEW", "OLD"], "nothing changed")

    def test_refused_while_something_answers_on_the_port(self):
        self.srv.stop()
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", self.srv.port))
            s.listen()
            r = self.lesto(str(self.snapshot))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"answers on port {self.srv.port}", r.stderr)
        self.assertFalse((self.srv.dir / "replaced").exists())

    def test_restore_while_stopped_rotates_the_epoch(self):
        epoch = self.epoch()
        cursor = self.srv.get(V1 + "/events?after=now")["next_cursor"]
        self.srv.stop()
        # by a name from the list, not a path (an old stamp: the shutdown snapshot may reuse this second's name)
        shutil.copy2(self.snapshot, self.srv.backups / "lesto-20000101-000000.db")
        r = self.lesto("20000101")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        replaced = list((self.srv.dir / "replaced").iterdir())
        self.assertEqual(len(replaced), 1)
        self.assertIn("lesto.db", [p.name for p in replaced[0].iterdir()], "the old database is kept, not deleted")
        self.assertIn("restored", json.loads((self.srv.dir / "state.json").read_text()))
        self.assertEqual(sorted(p.name for p in self.srv.dir.glob(".*restore-tmp")), [], "no temp copy left")
        self.srv.start()
        self.assertEqual(self.keys(), ["OLD"])
        self.assertNotEqual(self.epoch(), epoch, "the restore marker rotates the event epoch")
        self.assertEqual(self.srv.request("GET", V1 + f"/events?after={cursor}")[0], 410)

    def test_a_corrupt_snapshot_is_refused(self):
        self.srv.stop()
        bad = self.srv.dir / "corrupt.db"
        data = bytearray(self.snapshot.read_bytes())
        data[4096:8192] = b"\xff" * 4096
        bad.write_bytes(bytes(data))
        junk = self.srv.dir / "junk.db"
        junk.write_bytes(b"not a database at all" * 100)
        for f in (bad, junk):
            with self.subTest(f=f.name):
                r = self.lesto(str(f))
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("failed the integrity check", r.stderr)
                r = self.lesto("--check", str(f))
                self.assertEqual(r.returncode, 2)
        self.assertFalse((self.srv.dir / "replaced").exists())
        self.assertFalse((self.srv.dir / "state.json").read_text().count("restored"))
        self.srv.start()
        self.assertEqual(self.keys(), ["NEW", "OLD"])

    def restore_module(self):
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from lesto.storage import restore
        return restore

    def test_an_interrupted_swap_leaves_the_old_database_whole(self):
        """Rafael's review: a failure between moving the sidecars and the atomic rename (a power cut, an OSError)
        leaves the old database in place, its full set in replaced/<ts>/, the marker written, and exit 1."""
        restore = self.restore_module()
        self.srv.stop()
        err = io.StringIO()
        with mock.patch.object(restore, "_install", side_effect=OSError("simulated power cut")), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = restore.main([str(self.snapshot)], db_path=self.srv.db, data_dir=self.srv.dir,
                              lock_path=self.srv.dir / "lesto.lock", backup_dir=self.srv.backups, mirror_dir=None,
                              host="127.0.0.1", port=self.srv.port)
        self.assertEqual(rc, 1, err.getvalue())
        self.assertIn("restore FAILED", err.getvalue())
        self.assertIn("simulated power cut", err.getvalue())
        [dest] = list((self.srv.dir / "replaced").iterdir())
        self.assertIn(str(dest), err.getvalue())
        self.assertTrue((dest / "lesto.db").is_file(), "the old main file has its second name in replaced/")
        self.assertTrue(self.srv.db.is_file(), "the database never went missing")
        self.assertFalse((self.srv.dir / "lesto.db-wal").exists())
        self.assertIn("restored", json.loads((self.srv.dir / "state.json").read_text()), "marker before the swap")
        self.srv.start()
        self.assertEqual(self.keys(), ["NEW", "OLD"], "the old database, whole")

    def test_a_non_empty_wal_goes_to_replaced_with_its_database(self):
        self.srv.kill()
        # The server closes every connection (NullPool), so it rarely leaves a WAL behind; a writer that dies
        # with its connection open does (a crash mid-write). Its frames are committed but not checkpointed.
        writer = ("import os, sqlite3, sys\nc = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
                  "c.execute('PRAGMA journal_mode=WAL'); c.execute('PRAGMA wal_autocheckpoint=0')\n"
                  "c.execute('CREATE TABLE wal_probe (x)'); c.execute(\"INSERT INTO wal_probe VALUES ('in the WAL')\")\n"
                  "os._exit(0)\n")
        subprocess.run([PYTHON, "-I", "-c", writer, str(self.srv.db)], check=True, timeout=30)
        wal = self.srv.dir / "lesto.db-wal"
        self.assertGreater(wal.stat().st_size, 0)
        r = self.lesto(str(self.snapshot))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(wal.exists(), "no old WAL beside the new database")
        [dest] = list((self.srv.dir / "replaced").iterdir())
        self.assertGreater((dest / "lesto.db-wal").stat().st_size, 0)
        # the kept set reopens as it was, WAL frames included
        aside = Path(tempfile.mkdtemp(prefix="lesto-replaced-"))
        self.addCleanup(shutil.rmtree, aside, ignore_errors=True)
        for p in dest.iterdir():
            shutil.copy2(p, aside / p.name)
        with contextlib.closing(sqlite3.connect(aside / "lesto.db")) as c:
            keys = sorted(r[0] for r in c.execute("SELECT key FROM projects"))
            probe = c.execute("SELECT x FROM wal_probe").fetchall()
        self.assertEqual((keys, probe), (["NEW", "OLD"], [("in the WAL",)]))
        self.srv.start()
        self.assertEqual(self.keys(), ["OLD"])

    def test_check_and_unknown_names(self):
        r = self.lesto("--check", str(self.snapshot))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, str(self.snapshot.resolve())))
        r = self.lesto("no-such-snapshot")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not found", r.stderr)


@sqlite_only(REASON)
class SnapshotNames(unittest.TestCase):
    """TKT-240: two snapshots in one second shared a name and the second overwrote the first. On a real Linux
    install the shutdown snapshot replaced the manual one that bin/restore was about to restore."""

    def setUp(self):
        self.srv = Server(dialect="sqlite")
        self.addCleanup(self.srv.cleanup)
        self.srv.start()

    def test_a_snapshot_never_overwrites_one_from_the_same_second(self):
        now = datetime.now()
        taken = [self.srv.backups / f"lesto-{now + timedelta(seconds=i):%Y%m%d-%H%M%S}.db" for i in range(30)]
        self.srv.backups.mkdir(exist_ok=True)
        for f in taken:
            if not f.exists():
                f.write_bytes(b"earlier snapshot")
        before = {f.name: f.read_bytes() for f in taken}
        name = self.srv.ok("POST", V1 + "/backups", {})["file"]
        self.assertNotIn(name, before)
        self.assertGreater(name, max(before), "the newest snapshot must still sort newest")
        for f in taken:
            if f.exists():   # tiered retention may thin them; none may be rewritten
                self.assertEqual(f.read_bytes(), before[f.name], f.name)


@sqlite_only(REASON)
class BinRestoreService(unittest.TestCase):
    """bin/restore stops the service, restores and starts it again: systemd on Linux, launchd on macOS (stubbed)."""

    def setUp(self):
        self.srv = Server(dialect="sqlite")
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.srv.ok("POST", V1 + "/projects", {"key": "OLD", "name": "in the snapshot"})
        snap = self.srv.ok("POST", V1 + "/backups", {})
        self.snapshot = self.srv.dir / "aside.db"
        shutil.copy2(self.srv.backups / snap["file"], self.snapshot)
        self.srv.ok("POST", V1 + "/projects", {"key": "NEW", "name": "after the snapshot"})
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-restore-stubs-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.stubs, self.home, self.calls = self.tmp / "stubs", self.tmp / "home", self.tmp / "calls.log"
        self.stubs.mkdir()
        self.home.mkdir()
        self.calls.touch()

    def unit(self, checkout=ROOT, name="baton.service"):
        """The systemd user unit bin/install-service would have written for `checkout`."""
        units = self.home / ".config" / "systemd" / "user"
        units.mkdir(parents=True, exist_ok=True)
        (units / name).write_text(f"[Service]\nWorkingDirectory={checkout}\n")

    def agent(self, checkout=ROOT, label="com.baton.server"):
        agents = self.home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True, exist_ok=True)
        (agents / f"{label}.plist").write_text(
            f"<plist><dict>\n  <key>WorkingDirectory</key><string>{checkout}</string>\n</dict></plist>\n")
        return agents

    def run_restore(self, platform, active=True, unit="baton.service"):
        log = f'echo "$(basename "$0") $*" >> "{self.calls}"\n'
        stop = f'kill -TERM {self.srv.proc.pid}\n'
        other = "lesto-checkout.service" if unit == "baton.service" else "baton.service"
        stub(self.stubs / "systemctl", log + 'case "$*" in\n'
             f'  "--user is-active --quiet {unit}") exit {0 if active else 3} ;;\n'
             f'  "--user is-active --quiet {other}") exit 3 ;;\n'
             f'  "--user stop {unit}") {stop} ;;\n'
             f'  "--user start {unit}") ;;\n'
             '  *) echo "unexpected systemctl $*" >&2; exit 9 ;;\nesac\n')
        stub(self.stubs / "launchctl", log + 'case "$1" in\n'
             f'  bootout) {stop} ;;\n  bootstrap) ;;\n  *) exit 9 ;;\nesac\n')
        stub(self.stubs / "sudo", log + 'echo "sudo must not run in this test" >&2; exit 9\n')
        env = self.srv.env()
        env.update(PATH=f"{self.stubs}:{env['PATH']}", HOME=str(self.home), LESTO_SERVICE_PLATFORM=platform,
                   LESTO_RESTORE_WAIT="30", XDG_CONFIG_HOME="")
        for tool in ("systemctl", "launchctl", "sudo"):   # never a real service manager
            self.assertEqual(shutil.which(tool, path=env["PATH"]), str(self.stubs / tool))
        r = subprocess.run(["/bin/bash", str(RESTORE), str(self.snapshot)], env=env, cwd=self.srv.dir,
                           capture_output=True, text=True, timeout=120)
        if self.srv.proc and self.srv.proc.poll() is None and r.returncode == 0:
            self.fail("bin/restore succeeded while the server still ran")
        return r, self.calls.read_text().splitlines()

    def restarted_keys(self):
        self.srv.stop()   # reaps the process the stub signalled
        self.srv.start()
        return sorted(p["key"] for p in self.srv.get("/api/projects"))

    def test_linux_stops_and_starts_the_systemd_user_unit(self):
        self.unit()
        r, calls = self.run_restore("linux")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, ["systemctl --user is-active --quiet lesto-checkout.service",
                                 "systemctl --user is-active --quiet baton.service",
                                 "systemctl --user stop baton.service",
                                 "systemctl --user start baton.service"])
        self.assertEqual(self.restarted_keys(), ["OLD"])

    def test_linux_stops_and_starts_the_unit_of_a_new_install(self):
        self.unit(name="lesto-checkout.service")
        r, calls = self.run_restore("linux", unit="lesto-checkout.service")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(calls, ["systemctl --user is-active --quiet lesto-checkout.service",
                                 "systemctl --user stop lesto-checkout.service",
                                 "systemctl --user start lesto-checkout.service"])
        self.assertEqual(self.restarted_keys(), ["OLD"])

    def test_macos_stops_and_starts_the_agent_of_a_new_install(self):
        agents = self.agent(label="com.lesto.checkout")
        r, calls = self.run_restore("darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        uid = os.getuid()
        self.assertEqual(calls, [f"launchctl bootout gui/{uid}/com.lesto.checkout",
                                 f"launchctl bootstrap gui/{uid} {agents}/com.lesto.checkout.plist"])
        self.assertEqual(self.restarted_keys(), ["OLD"])

    @unittest.skipUnless(other_case(ROOT), "needs a disk that ignores letter case (macOS)")
    def test_linux_stops_and_starts_a_unit_whose_path_is_in_another_letter_case(self):
        """TKT-269: the same folder spelled in another case is this checkout's service."""
        self.unit(other_case(ROOT))
        r, calls = self.run_restore("linux")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("systemctl --user stop baton.service", calls)
        self.assertEqual(self.restarted_keys(), ["OLD"])

    def test_linux_leaves_another_checkouts_unit_alone(self):
        self.unit(self.tmp / "elsewhere")
        r, calls = self.run_restore("linux")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("is not this checkout's service", r.stdout)
        self.assertEqual(calls, ["systemctl --user is-active --quiet lesto-checkout.service", 
                                 "systemctl --user is-active --quiet baton.service"])
        self.assertEqual(self.restarted_keys(), ["NEW", "OLD"])

    @unittest.skipIf(any(Path(f"/Library/LaunchDaemons/{label}.plist").exists()
                         for label in ("com.baton.server", "com.ticketing.server")),
                     "this machine has a system LaunchDaemon, which bin/restore would read too")
    def test_macos_leaves_another_checkouts_agent_alone(self):
        (self.tmp / "elsewhere").mkdir()
        self.agent(self.tmp / "elsewhere")
        agents = self.agent(label="com.ticketing.server")
        (agents / "com.ticketing.server.plist").write_text("<plist/>")   # checkout unreadable: not ours either
        r, calls = self.run_restore("darwin")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("is not this checkout's service", r.stdout)
        self.assertEqual(calls, [])
        self.assertEqual(self.restarted_keys(), ["NEW", "OLD"])

    def test_linux_without_a_running_unit_refuses_a_running_server(self):
        r, calls = self.run_restore("linux", active=False)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("instance lock", r.stderr)
        self.assertEqual(calls, ["systemctl --user is-active --quiet lesto-checkout.service", 
                                 "systemctl --user is-active --quiet baton.service"])
        self.assertEqual(self.restarted_keys(), ["NEW", "OLD"])

    def test_a_corrupt_snapshot_is_refused_before_the_service_stops(self):
        self.snapshot.write_bytes(b"garbage" * 1000)
        r, calls = self.run_restore("linux")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("integrity check", r.stderr)
        self.assertEqual(calls, [])
        self.assertIsNone(self.srv.proc.poll(), "the server kept running")

    @unittest.skipIf(any(Path(f"/Library/LaunchDaemons/{label}.plist").exists()
                         for label in ("com.baton.server", "com.ticketing.server")),
                     "this machine has a system LaunchDaemon, which bin/restore would pick first")
    def test_macos_stops_and_starts_the_launch_agent(self):
        """The checkout's agent (com.baton.server) is stopped and started; a packaged install's com.lesto.server
        next to it is never touched by a checkout tool (ADR-0013 §4, TKT-209)."""
        agents = self.agent()
        (agents / "com.lesto.server.plist").write_text("<plist/>")   # listed first in the old bin/restore
        r, calls = self.run_restore("darwin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        uid = os.getuid()
        self.assertEqual(calls, [f"launchctl bootout gui/{uid}/com.baton.server",
                                 f"launchctl bootstrap gui/{uid} {agents}/com.baton.server.plist"])
        self.assertNotIn("com.lesto.server", r.stdout + r.stderr)
        self.assertEqual(self.restarted_keys(), ["OLD"])


class BinRestoreExitCodes(unittest.TestCase):
    """bin/restore starts the service again after exit 0 or 2 only; after 1 it prints the start command instead.
    The script runs from a fake checkout whose bin/lesto is a stub, with stub systemctl/launchctl/sudo."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-restore-rc-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "co" / "bin").mkdir(parents=True)
        self.stubs, self.home, self.calls = self.tmp / "stubs", self.tmp / "home", self.tmp / "calls.log"
        self.stubs.mkdir()
        self.home.mkdir()
        self.calls.touch()
        for name in ("restore", "service-lib.sh"):
            shutil.copy2(ROOT / "bin" / name, self.tmp / "co" / "bin" / name)
        units = self.home / ".config" / "systemd" / "user"
        units.mkdir(parents=True)
        (units / "baton.service").write_text(f"[Service]\nWorkingDirectory={os.path.realpath(self.tmp / 'co')}\n")
        log = f'echo "$(basename "$0") $*" >> "{self.calls}"\n'
        # --check prints a log line before the path, as server.py may: the wrapper must take the last line
        stub(self.tmp / "co" / "bin" / "lesto", 'case "$*" in *--check*) echo "a log line"; echo /x/snap.db; exit 0 ;; esac\n'
             + log + 'exit "$FAKE_RC"\n')
        stub(self.stubs / "systemctl", log + '[ "$2" = is-active ] && exit 0; exit 0\n')
        for tool in ("launchctl", "sudo"):
            stub(self.stubs / tool, log + "exit 9\n")

    def run_wrapper(self, rc):
        self.calls.write_text("")
        env = clean_env(PATH=f"{self.stubs}:{os.environ['PATH']}", HOME=str(self.home),
                        LESTO_SERVICE_PLATFORM="linux", FAKE_RC=str(rc), XDG_CONFIG_HOME="")
        for tool in ("systemctl", "launchctl", "sudo"):
            self.assertEqual(shutil.which(tool, path=env["PATH"]), str(self.stubs / tool))
        r = subprocess.run(["/bin/bash", str(self.tmp / "co" / "bin" / "restore"), "snap"], env=env,
                           capture_output=True, text=True, timeout=60)
        return r, self.calls.read_text().splitlines()

    def test_restarts_only_after_0_or_2(self):
        before = ["systemctl --user is-active --quiet lesto-checkout.service",
                  "systemctl --user is-active --quiet baton.service", "systemctl --user stop baton.service",
                  "lesto restore --wait 60 /x/snap.db"]
        for rc in (0, 2):
            with self.subTest(rc=rc):
                r, calls = self.run_wrapper(rc)
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertEqual(calls, before + ["systemctl --user start baton.service"])
        r, calls = self.run_wrapper(1)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(calls, before, "no start after a swap that stopped part-way")
        self.assertIn("NOT started again", r.stderr)
        self.assertIn("systemctl --user start baton.service", r.stderr)


if __name__ == "__main__":
    unittest.main()
