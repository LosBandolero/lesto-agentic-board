"""`lesto snapshot --reason` (TKT-210, ADR-0013 §6 step 5): the offline SQLite snapshot install.sh takes before an
upgrade. Throwaway servers on temp dirs and random ports, never data/ or 7777.
"""
import io
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from harness import PYTHON, ROOT, Server, assert_safe, load_server_module, sqlite_only

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto.storage import durability, snapshot  # noqa: E402

V1 = "/api/v1"
LESTO = ROOT / "bin" / "lesto"
REASON = "an offline copy of the SQLite database file"


def stamp(t):
    return f"{t:%Y%m%d-%H%M%S}"


@sqlite_only(REASON)
class LestoSnapshotCommand(unittest.TestCase):
    """The command as install.sh and an operator run it, on the instance the server would use (LESTO_DB,
    LESTO_DATA_DIR, the port)."""

    def setUp(self):
        self.srv = Server(dialect="sqlite")
        self.addCleanup(self.srv.cleanup)
        self.srv.start()
        self.srv.ok("POST", V1 + "/projects", {"key": "KEEP", "name": "in the snapshot"})

    def lesto(self, *args):
        return subprocess.run([PYTHON, str(LESTO), *args], env=self.srv.env(), cwd=self.srv.dir,
                              capture_output=True, text=True, timeout=120)

    def files(self, pattern="*"):
        return sorted(f.name for f in self.srv.backups.glob(pattern)) if self.srv.backups.exists() else []

    def test_refused_while_the_server_runs_and_nothing_is_written(self):
        before = self.files()
        r = self.lesto("snapshot", "--reason", "preupgrade-1.0.0")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("lesto.lock", r.stderr)
        self.assertIn("stop the server first", r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.files(), before)

    def test_snapshot_of_the_stopped_instance_is_valid_and_restores(self):
        self.srv.stop()
        r = self.lesto("snapshot", "--reason", "preupgrade-1.0.0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        path = Path(r.stdout.strip().splitlines()[-1])  # the path, alone on the last line (install.sh reads it)
        self.assertEqual(path.parent, self.srv.backups)
        self.assertRegex(path.name, r"^lesto-preupgrade-1\.0\.0-\d{8}-\d{6}\.db$")
        self.assertTrue(path.is_file())
        self.assertTrue(durability.db_is_healthy(str(path)))
        self.assertEqual(self.files(".*"), [], "no temp file left behind")
        # a real snapshot: lesto restore accepts it, and the server serves what was in it
        self.srv.start()
        self.srv.ok("POST", V1 + "/projects", {"key": "LATER", "name": "after the snapshot"})
        self.srv.stop()
        r = self.lesto("restore", str(path))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.srv.start()
        self.assertEqual(sorted(p["key"] for p in self.srv.get("/api/projects")), ["KEEP"])

    def test_default_reason_and_tiers_leave_named_snapshots_alone(self):
        """lesto snapshot without --reason: lesto-manual-<ts>.db; the server's tiered retention and /api/backups
        never count or prune a named snapshot."""
        self.srv.stop()
        r = self.lesto("snapshot")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(Path(r.stdout.strip()).name, r"^lesto-manual-\d{8}-\d{6}\.db$")
        named = self.files("lesto-manual-*.db") + self.files("lesto-preupgrade-*.db")
        self.srv.start()
        listed = [b["file"] for b in self.srv.get("/api/backups")]
        self.assertTrue(listed, "the tiered snapshots are listed")
        self.assertFalse(set(named) & set(listed), "named snapshots are outside the tiers")

    def test_reason_is_sanitised(self):
        self.srv.stop()
        r = self.lesto("snapshot", "--reason", "../pre upgrade/1.0.0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        path = Path(r.stdout.strip())
        self.assertEqual(path.parent, self.srv.backups)
        self.assertRegex(path.name, r"^lesto-pre-upgrade-1\.0\.0-\d{8}-\d{6}\.db$")
        self.assertFalse((self.srv.dir / "pre upgrade").exists())
        r = self.lesto("snapshot", "--reason", "/ /")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("--reason", r.stderr)
        r = self.lesto("snapshot", "--reason", "y" * 300)  # QA defect 2: used to be a traceback, exit 1
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertRegex(Path(r.stdout.strip()).name, r"^lesto-y{64}-\d{8}-\d{6}\.db$")

    def test_no_database_is_a_refusal_not_an_empty_file(self):
        self.srv.stop()
        for f in self.srv.dir.glob("lesto.db*"):
            f.unlink()
        r = self.lesto("snapshot")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("no database", r.stderr)
        self.assertFalse(self.srv.db.exists(), "the open must not create one")


class PreupgradeRetention(unittest.TestCase):
    """The cap of 3 on preupgrade-* snapshots: separate from the pre-migrate cap and the tiered snapshots, applied
    only after a successful new snapshot. In-process on a temp dir."""

    def setUp(self):
        self.dir = assert_safe(Path(tempfile.mkdtemp(prefix="baton-test-")))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.backups = self.dir / "backups"
        self.backups.mkdir()
        self.db = self.dir / "lesto.db"
        import contextlib
        with contextlib.closing(durability.connect(self.db)) as c:
            c.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, key TEXT)")
            c.execute("INSERT INTO projects (key) VALUES ('X')")
            c.commit()
        self.now = datetime(2026, 6, 15, 12, 0, 0)
        self.lock = self.dir / "lesto.lock"
        self.port = 1  # nothing listens there

    def touch(self, name):
        f = self.backups / name
        f.touch()
        return f

    def names(self, pattern="*.db"):
        return sorted(f.name for f in self.backups.glob(pattern))

    def take(self, reason):
        return snapshot.take(self.db, self.backups, self.lock, "127.0.0.1", self.port, reason=reason, log=lambda _: None)

    def test_fourth_preupgrade_snapshot_removes_the_oldest_only(self):
        old = [self.touch(f"lesto-preupgrade-0.{i}.0-{stamp(self.now - timedelta(days=10 - i))}.db") for i in (1, 2, 3)]
        premigrate = [self.touch(f"lesto-premigrate-000{i}-{stamp(self.now - timedelta(days=i))}.db") for i in (1, 2, 3, 4)]
        tiered = [self.touch(f"lesto-{stamp(self.now - timedelta(hours=i))}.db") for i in range(1, 30)]
        dest = self.take("preupgrade-1.0.0")
        kept = self.names("lesto-preupgrade-*.db")
        self.assertEqual(len(kept), 3)
        self.assertIn(dest.name, kept)
        self.assertNotIn(old[0].name, kept, "the oldest went")
        self.assertIn(old[1].name, kept)
        self.assertIn(old[2].name, kept)
        self.assertEqual(self.names("lesto-premigrate-*.db"), sorted(f.name for f in premigrate), "pre-migrate untouched")
        self.assertEqual(len(self.names("lesto-2*.db")), len(tiered), "tiered untouched")

    def test_other_reasons_are_not_capped_and_do_not_count(self):
        for i in (1, 2, 3):
            self.touch(f"lesto-preupgrade-0.{i}.0-{stamp(self.now - timedelta(days=i))}.db")
        for i in (1, 2, 3, 4, 5):
            self.touch(f"lesto-manual-{stamp(self.now - timedelta(days=i))}.db")
        self.take("manual")
        self.assertEqual(len(self.names("lesto-manual-*.db")), 6, "manual snapshots are never pruned")
        self.assertEqual(len(self.names("lesto-preupgrade-*.db")), 3, "and a manual one prunes nothing")

    def test_a_failed_copy_leaves_no_partial_file_and_prunes_nothing(self):
        for i in (1, 2, 3):
            self.touch(f"lesto-preupgrade-0.{i}.0-{stamp(self.now - timedelta(days=i))}.db")
        before = self.names()

        def broken(src, tmp):
            Path(tmp).write_bytes(b"half a snapshot")
            raise OSError("disk full")

        with mock.patch.object(snapshot.durability, "backup", broken):
            with self.assertRaises(snapshot.Failed):
                self.take("preupgrade-1.0.0")
        self.assertEqual(self.names(), before)
        self.assertEqual(sorted(f.name for f in self.backups.iterdir()), before, "no .tmp left")

    def test_a_copy_that_fails_the_integrity_check_is_removed(self):
        def corrupt(src, tmp):
            Path(tmp).write_bytes(b"not a database")

        with mock.patch.object(snapshot.durability, "backup", corrupt):
            with self.assertRaises(snapshot.Failed) as ctx:
                self.take("preupgrade-1.0.0")
        self.assertIn("integrity check", str(ctx.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_refused_while_the_lock_is_held(self):
        held = snapshot.take_lock(self.lock)
        self.addCleanup(held.close)
        with self.assertRaises(snapshot.Refused) as ctx:
            self.take("preupgrade-1.0.0")
        self.assertIn(str(self.lock), str(ctx.exception))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_main_exit_codes(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = snapshot.main(["--reason", "preupgrade-1.0.0"], db_path=self.db, lock_path=self.lock,
                               backup_dir=self.backups, host="127.0.0.1", port=self.port)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(Path(out.getvalue().strip()).parent, self.backups)
        held = snapshot.take_lock(self.lock)
        self.addCleanup(held.close)
        err = io.StringIO()
        with redirect_stderr(err):
            rc = snapshot.main([], db_path=self.db, lock_path=self.lock, backup_dir=self.backups,
                               host="127.0.0.1", port=self.port)
        self.assertEqual(rc, 2)
        self.assertIn("lesto.lock", err.getvalue())

    def test_clean_reason(self):
        self.assertEqual(snapshot.clean_reason("preupgrade-1.0.0"), "preupgrade-1.0.0")
        self.assertEqual(snapshot.clean_reason("../a b/c"), "a-b-c")
        self.assertEqual(snapshot.clean_reason("  before_the_move  "), "before_the_move")
        for bad in ("", "   ", "/", "..", "- -"):
            with self.assertRaises(snapshot.Refused):
                snapshot.clean_reason(bad)

    def test_a_long_reason_is_cut_not_a_traceback(self):
        """QA defect 2: a 300-character reason used to die in the cleanup with 'File name too long'."""
        long = "x" * 300
        self.assertEqual(snapshot.clean_reason(long), "x" * snapshot.REASON_MAX)
        self.assertEqual(snapshot.clean_reason("a" * 63 + "-b"), "a" * 63, "no dangling separator after the cut")
        dest = self.take(long)
        self.assertTrue(dest.is_file())
        self.assertLessEqual(len(dest.name), len("lesto-") + snapshot.REASON_MAX + len("-20260615-120000.db"))

    def test_cleanup_of_a_partial_copy_never_raises(self):
        snapshot._discard(self.db / "under-a-file.tmp")  # NotADirectoryError inside: swallowed
        tmp = self.backups / ".lesto-x.db.tmp"
        tmp.write_bytes(b"x")
        Path(f"{tmp}-journal").write_bytes(b"j")
        snapshot._discard(tmp)
        self.assertEqual(list(self.backups.iterdir()), [], "the copy and its journal are gone")

    def test_a_same_second_suffix_sorts_by_its_timestamp(self):
        """QA defect 1: `...-<ts>-2.db` (two snapshots in one second) must order by the timestamp, then the
        suffix, in the cap and in `lesto restore`'s listing; `stem[-15:]` put it above every newer stamp."""
        from lesto.storage import restore
        t = self.now - timedelta(days=5)
        pair = [self.touch(f"lesto-preupgrade-2.0.0-{stamp(t)}.db"), self.touch(f"lesto-preupgrade-2.0.0-{stamp(t)}-2.db")]
        newer = [self.touch(f"lesto-preupgrade-{v}-{stamp(self.now - timedelta(days=d))}.db") for v, d in (("3.0.0", 2), ("4.0.0", 1))]
        self.assertEqual([f.name for f in snapshot.list_preupgrade(self.backups)],
                         [newer[1].name, newer[0].name, pair[1].name, pair[0].name])
        self.assertEqual([f.name for f in restore.local_snapshots(self.backups)],
                         [newer[1].name, newer[0].name, pair[1].name, pair[0].name])
        dest = self.take("preupgrade-5.0.0")
        kept = self.names("lesto-preupgrade-*.db")
        self.assertEqual(kept, sorted([dest.name, newer[0].name, newer[1].name]), "the two oldest went, -2 among them")
        # the key itself: timestamp first, then the suffix, and a name without a stamp sorts oldest
        k = restore.stamp_key
        self.assertLess(k(Path("lesto-preupgrade-1-20260101-000000-2.db")), k(Path("lesto-preupgrade-1-20260101-000001.db")))
        self.assertLess(k(Path("lesto-preupgrade-1-20260101-000000.db")), k(Path("lesto-preupgrade-1-20260101-000000-2.db")))
        self.assertLess(k(Path("lesto-odd.db")), k(Path("lesto-20200101-000000.db")))

    def test_stale_partial_copies_are_swept_after_a_successful_snapshot(self):
        """A copy killed part-way (SIGKILL, a power cut) leaves .lesto-<name>.db.tmp (+ -journal). A later
        successful snapshot removes those a day or older, and nothing else."""
        import os
        old = time.time() - 2 * 24 * 3600
        stale = [self.touch(".lesto-preupgrade-0.9.0-20260601-120000.db.tmp"),
                 self.touch(".lesto-preupgrade-0.9.0-20260601-120000.db.tmp-journal")]
        fresh = self.touch(".lesto-manual-20260615-115959.db.tmp")  # another run, still writing
        others = [self.touch(".lesto-notes.txt"), self.touch("lesto-preupgrade-0.8.0-20260601-110000.db"),
                  self.touch(f"lesto-{stamp(self.now)}.db")]
        for f in stale + others:
            os.utime(f, (old, old))
        dest = self.take("manual")
        left = sorted(f.name for f in self.backups.iterdir())
        self.assertNotIn(stale[0].name, left)
        self.assertNotIn(stale[1].name, left)
        for f in [fresh, *others]:
            self.assertIn(f.name, left)
        self.assertIn(dest.name, left)


class ServerSideOfNamedSnapshots(unittest.TestCase):
    """server.py's tiered retention and recovery never see a named snapshot (preupgrade-*, manual, ...)."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.mod = load_server_module(self.dir)
        self.mod.BACKUP_DIR.mkdir(parents=True)
        self.now = datetime(2026, 6, 15, 12, 0, 0)

    def touch(self, name):
        (self.mod.BACKUP_DIR / name).touch()

    def test_list_backups_and_prune_skip_named_snapshots(self):
        for i in range(1, 60):
            self.touch(f"lesto-{stamp(self.now - timedelta(hours=i))}.db")
        named = [f"lesto-preupgrade-1.0.0-{stamp(self.now - timedelta(days=400))}.db",
                 f"lesto-manual-{stamp(self.now - timedelta(days=400))}.db",
                 f"lesto-premigrate-0003-{stamp(self.now - timedelta(days=400))}.db"]
        for n in named:
            self.touch(n)
        listed = {f.name for f in self.mod.list_backups()}
        self.assertFalse(set(named) & listed)
        self.assertEqual(len(listed), 59)
        self.mod.prune_backups(self.now)
        for n in named:
            self.assertTrue((self.mod.BACKUP_DIR / n).exists(), n)
        self.assertEqual([f.name for f in self.mod.list_premigrate()], [named[2]])

    def test_snapshot_main_on_a_server_database_takes_nothing_and_exits_0(self):
        """ADR-0010 §6: Lesto never backs up a database it does not own. The module is made to look like a
        PostgreSQL one (the driver is not needed for the refusal line)."""
        pg = types.SimpleNamespace(describe=lambda: "postgresql://lesto@db.internal:5432/lesto")
        with mock.patch.object(self.mod, "EXTERNAL_DB", True), mock.patch.object(self.mod, "DB_CONFIG", pg):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = self.mod.snapshot_main(["--reason", "preupgrade-1.0.0"])
        self.assertEqual(rc, 0)
        self.assertIn("no snapshot taken", err.getvalue())
        self.assertIn("pg_dump", err.getvalue())
        self.assertEqual(list(self.mod.BACKUP_DIR.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
