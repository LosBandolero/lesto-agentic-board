"""TKT-64: the mirror is any folder, optional, and nothing in the product assumes iCloud.

- the mirror copy and pruning run outside the write lock (Rafael): a write made while mirroring stays dirty for the
  next snapshot, and a manual POST /backups mirrors after releasing the lock
- the database inside LESTO_MIRROR_DIR is refused before the bind; a database in a synced folder warns
- a plain temp folder (an "external disk") is a mirror like any other, also when named by the pre-rename
  BATON_MIRROR_DIR, and the code and user-facing docs carry no iCloud default, path or wording (the guard)

Temp dirs only. Nothing here reads, writes or even stats anything under ~/Library/Mobile Documents.
"""
import re
import shutil
import tempfile
import threading
import unittest

from harness import ROOT, Server, assert_safe, load_server_module, sqlite_only


def tmpdir(test):
    d = assert_safe(tempfile.mkdtemp(prefix="baton-test-mirror-"))
    test.addCleanup(shutil.rmtree, d, True)
    return d


@sqlite_only("the SQLite snapshot and its mirror copy, in-process")
class MirrorOutsideTheWriteLock(unittest.TestCase):
    def module(self):
        d = tmpdir(self)
        self.mirror = assert_safe(d / "external-disk")
        m = load_server_module(d, LESTO_MIRROR_DIR=str(self.mirror))
        m.init_db()
        self.assertTrue((self.mirror / "lesto-latest.db").is_file(), "the startup snapshot reached the mirror")
        return m

    def watch_mirroring(self, m, write_meanwhile=False):
        """Wrap mirror_snapshot: record whether the write lock was free while it ran, optionally 'write'."""
        seen, real = {}, m.mirror_snapshot

        def mirroring(snapshot):
            free = m._write_lock.acquire(blocking=False)
            if free:
                m._write_lock.release()
            seen["lock_free"] = free
            if write_meanwhile:
                m.mark_dirty()   # what a committed write does (on_commit)
            return real(snapshot)
        m.mirror_snapshot = mirroring
        return seen

    def test_a_write_during_mirroring_stays_dirty(self):
        m = self.module()
        m.mark_dirty()
        seen = self.watch_mirroring(m, write_meanwhile=True)
        m.backup_tick()
        self.assertTrue(seen["lock_free"], "the mirror copy ran under the write lock")
        self.assertTrue(m._dirty.is_set(), "a write made while mirroring must stay dirty")
        self.assertIsNotNone(m.BACKUP_STATUS["dirty_since"])
        self.assertIsNotNone(m.BACKUP_STATUS["last_mirror"])

    def test_a_clean_tick_clears_dirty(self):
        m = self.module()
        m.mark_dirty()
        seen = self.watch_mirroring(m)
        m.backup_tick()
        self.assertTrue(seen["lock_free"])
        self.assertFalse(m._dirty.is_set())
        self.assertIsNone(m.BACKUP_STATUS["dirty_since"])

    def test_manual_backup_mirrors_after_releasing_the_lock(self):
        m = self.module()
        seen = self.watch_mirroring(m)
        out = m.run_locked(lambda: m.backup_now(m.SYSTEM_CTX, None, {}, {}))
        self.assertTrue(seen["lock_free"], "POST /backups mirrored under the write lock")
        self.assertTrue((m.BACKUP_DIR / out["backup"]).is_file())
        self.assertIsNone(m.deferred(), "no job list left behind")

    def test_a_retention_failure_says_what_it_is(self):
        """Rafael's nit: the snapshot succeeded, pruning failed: health says retention, not 'Snapshots are failing'."""
        m = self.module()
        real = m.prune_backups

        def broken(now_=None):
            raise OSError("disk full")
        m.prune_backups = broken
        m.mark_dirty()
        m.backup_tick()
        warnings = m.backup_health()["warnings"]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertTrue(warnings[0].startswith("Retention failed after the snapshot: OSError: disk full"), warnings)
        self.assertNotIn("Snapshots are failing", warnings[0])
        self.assertIsNone(m.BACKUP_STATUS["backup_error"])
        m.prune_backups = real   # the next successful prune clears it
        m.mark_dirty()
        m.backup_tick()
        self.assertEqual(m.backup_health()["warnings"], [])

    def test_a_slow_mirror_does_not_hold_up_writes(self):
        m = self.module()
        m.mark_dirty()
        release, started, real = threading.Event(), threading.Event(), m.mirror_snapshot

        def slow(snapshot):
            started.set()
            release.wait(10)
            return real(snapshot)
        m.mirror_snapshot = slow
        t = threading.Thread(target=m.backup_tick)
        t.start()
        try:
            self.assertTrue(started.wait(10))
            got = m._write_lock.acquire(timeout=2)   # a write would take the lock now
            self.assertTrue(got, "a write waited for the mirror copy")
            m._write_lock.release()
        finally:
            release.set()
            t.join(10)


class DatabaseLocation(unittest.TestCase):
    def test_database_inside_the_mirror_is_refused_before_the_bind(self):
        d = tmpdir(self)
        mirror = d / "mirror"
        m = load_server_module(d, LESTO_DB=str(mirror / "lesto.db"), LESTO_MIRROR_DIR=str(mirror),
                               LESTO_FAILURE_BACKOFF_SECONDS="0")
        self.assertEqual(m.main(), 2)
        self.assertTrue(any("inside LESTO_MIRROR_DIR" in line for line in m.logs), m.logs)
        self.assertFalse((mirror / "lesto.db").exists(), "nothing was created")

    def test_database_next_to_the_mirror_is_fine(self):
        d = tmpdir(self)
        m = load_server_module(d, LESTO_MIRROR_DIR=str(d / "mirror"))
        self.assertIsNone(m.db_in_mirror_problem())
        self.assertEqual([w for w in m.config_warnings() if "synced folder" in w], [])

    def test_database_in_a_synced_folder_warns(self):
        d = tmpdir(self)
        synced = d / "Sync"
        (synced / "lesto").mkdir(parents=True)
        (synced / ".stfolder").mkdir()   # Syncthing marks the folder it syncs
        m = load_server_module(synced / "lesto", LESTO_DB=str(synced / "lesto" / "lesto.db"))
        warnings = [w for w in m.config_warnings() if "synced folder" in w]
        self.assertEqual(len(warnings), 1, m.config_warnings())
        self.assertIn("Keep the database on a local disk", warnings[0])

    def test_marker_kinds(self):
        """Rafael: Syncthing's .stfolder is a directory, a Dropbox root holds a .dropbox *file*; the Dropbox client's
        ~/.dropbox settings *directory* must not make every database under home 'synced'."""
        d = tmpdir(self)
        m = load_server_module(d)
        home = d / "home"
        (home / ".dropbox").mkdir(parents=True)          # the client's settings dir, as in a real home
        (home / "lesto").mkdir()
        self.assertIsNone(m.synced_folder_of(home / "lesto" / "lesto.db"))
        box = home / "Box"
        (box / "lesto").mkdir(parents=True)
        (box / ".dropbox").write_text("{}")               # a synced Dropbox root
        self.assertEqual(m.synced_folder_of(box / "lesto" / "lesto.db"), "Box")
        st = d / "st"
        (st / "lesto").mkdir(parents=True)
        (st / ".stfolder").write_text("")                 # a file named .stfolder is not Syncthing's marker
        self.assertIsNone(m.synced_folder_of(st / "lesto" / "lesto.db"))
        (st / ".stfolder").unlink()
        (st / ".stfolder").mkdir()
        self.assertEqual(m.synced_folder_of(st / "lesto" / "lesto.db"), "st")


@sqlite_only("the SQLite snapshot mirror on a running server")
class PlainFolderMirror(unittest.TestCase):
    def test_pre_rename_setting_names_a_plain_folder(self):
        """Old config (BATON_MIRROR_DIR) is just a folder: no special casing, freshness reported as usual."""
        d = tmpdir(self)
        folder = assert_safe(d / "nas" / "lesto-copy")
        srv = Server(extra_env={"BATON_MIRROR_DIR": str(folder)})
        self.addCleanup(srv.cleanup)
        srv.start()
        srv.ok("POST", "/api/projects", {"key": "MI", "name": "Mirrored"})
        srv.ok("POST", "/api/backups")
        self.assertIn('"MI"', (folder / "lesto-latest.json").read_text())
        h = srv.get("/api/health")["backups"]
        self.assertTrue(h["mirror"] and h["last_mirror"])
        self.assertEqual(h["warnings"], [])

    def test_no_mirror_is_a_full_setup(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        srv.start()
        srv.ok("POST", "/api/backups")
        h = srv.get("/api/health")["backups"]
        self.assertEqual((h["mirror"], h["last_mirror"], h["warnings"]), (False, None, []))


# The guard: code and user-facing docs, not ADR history or the safety guards that keep tests and CI out of it.
ICLOUD = re.compile(r"icloud|mobile documents|clouddocs|com~apple", re.I)
GUARDED = ["server.py", "mcp_server.py", "README.md", "CONTRIBUTING.md", "docs/architecture.md", "docs/mcp.md",
           "docs/integration-guide.md", "pyproject.toml"]
GUARDED_DIRS = ["lesto", "bin"]
ALLOWED = {
    ("server.py", 'SYNCED_FOLDER_HINTS = ("Library/Mobile Documents", "Library/CloudStorage", "Dropbox", '
                  '"OneDrive", "Google Drive")'): "the synced-folder warning lists every client alike (TKT-64)",
}


class NoICloudInTheProduct(unittest.TestCase):
    def files(self):
        out = list(GUARDED)
        for d in GUARDED_DIRS:
            out += [str(p.relative_to(ROOT)) for p in sorted((ROOT / d).rglob("*"))
                    if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc",)]
        return out

    def test_no_icloud_default_path_or_wording(self):
        found = []
        for rel in self.files():
            try:
                text = (ROOT / rel).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if ICLOUD.search(line) and (rel, line.strip()) not in ALLOWED:
                    found.append(f"{rel}:{n}: {line.strip()[:120]}")
        self.assertEqual(found, [], "iCloud in the product (TKT-64): the mirror is any folder")

    def test_the_mirror_has_no_default(self):
        self.assertRegex((ROOT / "server.py").read_text(), r'\nMIRROR_DIR = env\("MIRROR_DIR", ""\)\n')

    def test_allowances_still_exist(self):
        for rel, line in ALLOWED:
            self.assertIn(line, [l.strip() for l in (ROOT / rel).read_text().splitlines()], rel)


if __name__ == "__main__":
    unittest.main()
