"""Tiered snapshot retention and legacy-name handling (in-process, temp dirs only)."""
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from harness import legacy_schema, load_server_module


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.srv = load_server_module(self.dir)
        self.srv.BACKUP_DIR.mkdir(parents=True)
        self.now = datetime(2026, 6, 15, 12, 0, 0)

    def touch(self, t, prefix="baton-"):
        f = self.srv.BACKUP_DIR / f"{prefix}{t:%Y%m%d-%H%M%S}.db"
        f.touch()
        return f

    def remaining(self):
        return sorted((self.srv._snapshot_time(f) for f in self.srv.list_backups()), reverse=True)

    def test_year_of_snapshots_is_bounded_and_spread(self):
        t = self.now
        while t > self.now - timedelta(days=400):
            self.touch(t)
            t -= timedelta(minutes=30)
        self.srv.prune_backups(self.now)
        kept = self.remaining()
        self.assertLess(len(kept), 160)
        self.assertEqual(kept[0], self.now)  # newest always kept
        self.assertGreater(self.now - kept[-1], timedelta(days=350))  # history reaches back ~a year
        self.assertLessEqual(self.now - kept[-1], timedelta(days=366))
        hours = {k.strftime("%Y%m%d%H") for k in kept if self.now - k <= timedelta(hours=47)}
        self.assertEqual(len(hours), 48)
        days = {k.date() for k in kept if self.now - k <= timedelta(days=29)}
        self.assertEqual(len(days), 30)

    def test_flood_does_not_evict_history(self):
        """TKT-5: thousands of crash-loop startup snapshots once wiped every older snapshot."""
        old = [self.touch(self.now - timedelta(days=d)) for d in (2, 5, 20, 60, 200)]
        for s in range(3000):
            self.touch(self.now - timedelta(seconds=s))
        self.srv.prune_backups(self.now)
        kept = set(self.srv.list_backups())
        self.assertTrue(all(f in kept for f in old))
        self.assertLess(len(kept), 40)

    def test_legacy_prefix_snapshots_count(self):
        legacy = self.touch(self.now - timedelta(days=3), prefix="ticketing-")
        newer = self.touch(self.now - timedelta(days=1))
        self.assertEqual(self.srv.list_backups(), [newer, legacy])  # sorted by time, not name
        self.srv.prune_backups(self.now)
        self.assertTrue(legacy.exists())

    def test_unrelated_files_untouched(self):
        stray = self.srv.BACKUP_DIR / "baton-notes.db"
        stray.touch()
        for s in range(100):
            self.touch(self.now - timedelta(minutes=s))
        self.srv.prune_backups(self.now)
        self.assertTrue(stray.exists())


class ExportRetentionTests(unittest.TestCase):
    """TKT-121, ADR-0010 §6: a server database's JSON exports get the snapshots' tiered, bounded retention."""

    def test_a_year_of_exports_is_bounded_and_spread(self):
        d = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        srv = load_server_module(d)
        srv.EXPORTS_DIR.mkdir(parents=True)
        now = datetime(2026, 6, 15, 12, 0, 0)
        t = now
        while t > now - timedelta(days=400):
            (srv.EXPORTS_DIR / f"{srv.EXPORT_PREFIX}{t:%Y%m%d-%H%M%S}.json").touch()
            t -= timedelta(minutes=30)
        (srv.EXPORTS_DIR / "notes.json").touch()  # not an export: never touched
        srv.prune_exports(now)
        kept = [srv._export_time(f) for f in srv.list_exports()]
        self.assertLess(len(kept), 160)
        self.assertEqual(kept[0], now)
        self.assertGreater(now - kept[-1], timedelta(days=350))
        self.assertLessEqual(now - kept[-1], timedelta(days=366))
        self.assertTrue((srv.EXPORTS_DIR / "notes.json").exists())


class MirrorPruneTests(unittest.TestCase):
    def test_daily_mirror_keeps_n_days(self):
        d = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        srv = load_server_module(d, BATON_MIRROR_DIR=d / "mirror", BATON_MIRROR_KEEP_DAYS=10)
        daily = d / "mirror" / "daily"
        daily.mkdir(parents=True)
        today = datetime.now()
        for days in (1, 9, 11, 40):
            for ext in ("db", "json"):
                (daily / f"baton-{today - timedelta(days=days):%Y%m%d}.{ext}").touch()
        (daily / f"ticketing-{today - timedelta(days=50):%Y%m%d}.db").touch()
        srv.init_db()  # startup snapshot -> mirror -> prune
        left = sorted(f.name for f in daily.iterdir())
        self.assertEqual(len(left), 6, left)  # today + 1 + 9 days, .db and .json each
        self.assertFalse(any(f.startswith("ticketing-") for f in left))


class LegacyMigrationTests(unittest.TestCase):
    def test_ticketing_db_is_adopted_not_replaced(self):
        """TKT-15: a pre-rename data/ticketing.db must be renamed, not 'restored' over."""
        d = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        srv = load_server_module(d)
        srv.DEFAULT_DB = srv.DB_PATH  # pretend this temp dir is the default location
        with sqlite3.connect(d / "ticketing.db") as c:
            c.executescript(legacy_schema())
            c.execute("INSERT INTO projects(key,name,created_at,updated_at) VALUES('OLD','old','2026-11-01T10:00:00Z','2026-11-01T10:00:00Z')")
        c.close()
        srv.init_db()
        self.assertFalse((d / "ticketing.db").exists())
        with sqlite3.connect(srv.DB_PATH) as c:
            self.assertEqual(c.execute("SELECT key FROM projects").fetchall(), [("OLD",)])
        c.close()

    def test_legacy_env_names_accepted(self):
        d = Path(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        srv = load_server_module(d, TICKETING_MIRROR_DIR=d / "m", TICKETING_BACKUP_KEEP_RECENT=5)
        self.assertEqual((srv.MIRROR_DIR, srv.KEEP_RECENT), (str(d / "m"), 5))


if __name__ == "__main__":
    unittest.main()
