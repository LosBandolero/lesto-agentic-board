"""One writer per database and per mirror (TKT-113, ADR-0003, ADR-0010 rev. 4).

- The instance lock (<real dir of the DB>/lesto.lock, a flock right after the bind): a second server on another
  port is refused whichever path names the database (the plain one, a symlinked folder, a symlink to the file),
  touches nothing, and a crash leaves no stale lock.
- The mirror's owner record (mirror-owner.json: the database's meta.instance_id, hostname, last write): a second
  live instance sharing the folder warns in health and never overwrites; a silent owner is taken over; a machine
  that restored the database from the mirror is the same instance and carries on mirroring.

Everything runs on throwaway servers in temp dirs (never data/, port 7777 or iCloud).
"""
import hashlib
import json
import shutil
import tempfile
import time
import unittest

from harness import Server, assert_safe, load_server_module, sqlite_only


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tmpdir(test):
    d = assert_safe(tempfile.mkdtemp(prefix="baton-test-lock-"))
    test.addCleanup(shutil.rmtree, d, True)
    return d


def wait_for(cond, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def instance_id(srv):
    return srv.sql("SELECT value FROM meta WHERE key = 'instance_id'")[0][0]


@sqlite_only("the SQLite flock (Postgres: the database lease, TKT-121)")
class InstanceLockTests(unittest.TestCase):
    def first(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        srv.start()
        srv.ok("POST", "/api/projects", {"key": "LK", "name": "Locked"})
        return srv

    def assertRefused(self, first, db_alias):
        """A second server, its own data dir and port, naming first's database through `db_alias`."""
        before = sorted(p.name for p in first.dir.iterdir())
        snaps = first.snapshots()
        second = Server(extra_env={"LESTO_DB": str(db_alias), "LESTO_FAILURE_BACKOFF_SECONDS": "0"})
        self.addCleanup(second.cleanup)
        proc = second.spawn()
        self.assertEqual(proc.wait(timeout=30), 1, second.log())
        self.assertIn("lesto.lock is locked", second.log())
        self.assertIn(str(first.dir.resolve()), second.log())   # names the real directory
        self.assertEqual(sorted(p.name for p in first.dir.iterdir()), before, "the second server touched it")
        self.assertEqual(first.snapshots(), snaps)
        self.assertTrue(first.get("/api/health")["ok"])
        self.assertEqual([p["key"] for p in first.get("/api/projects")], ["LK"])

    def test_same_db_other_port_is_refused(self):
        first = self.first()
        self.assertRefused(first, first.db)

    def test_same_db_through_a_symlinked_folder_is_refused(self):
        first = self.first()
        link = tmpdir(self) / "alias"
        link.symlink_to(first.dir, target_is_directory=True)
        self.assertRefused(first, link / "lesto.db")

    def test_same_db_through_a_symlink_to_the_file_is_refused(self):
        first = self.first()
        link = tmpdir(self) / "other-name.db"
        link.symlink_to(first.db)
        self.assertRefused(first, link)

    def test_lock_dir_is_the_real_directory(self):
        d = tmpdir(self)
        (d / "real").mkdir()
        (d / "alias").symlink_to(d / "real", target_is_directory=True)
        m = load_server_module(d / "alias", LESTO_DB=str(d / "alias" / "lesto.db"))
        self.assertEqual(m.INSTANCE_LOCK, (d / "real").resolve() / "lesto.lock")
        self.assertEqual(m.MIGRATE_LOCK.parent, m.INSTANCE_LOCK.parent)

    def test_no_stale_lock_after_a_crash(self):
        """kill -9 (a power cut) leaves lesto.lock on disk, but the OS dropped the flock: the next start serves."""
        first = self.first()
        first.kill()
        self.assertTrue((first.dir / "lesto.lock").exists())
        again = Server(workdir=first.dir)   # another port, same data dir and DB
        again.start()
        try:
            self.assertEqual([p["key"] for p in again.get("/api/projects")], ["LK"])
        finally:
            again.stop()


@sqlite_only("the SQLite snapshot mirror (Postgres mirrors the JSON export through the same owner check)")
class MirrorOwnerTests(unittest.TestCase):
    def server(self, mirror_dir=None, **kw):
        srv = Server(mirror=mirror_dir is None, extra_env={"LESTO_MIRROR_DIR": str(mirror_dir)} if mirror_dir else None,
                     **kw)
        self.addCleanup(srv.cleanup)
        return srv

    def owner(self, mirror):
        return json.loads((mirror / "mirror-owner.json").read_text())

    def warnings(self, srv):
        return srv.get("/api/health")["backups"]["warnings"]

    def test_owner_record_is_the_database_instance_id(self):
        a = self.server().start()
        o = self.owner(a.mirror)
        self.assertEqual(o["instance_id"], instance_id(a))
        self.assertRegex(o["instance_id"], r"^[0-9a-f]{32}$")
        self.assertTrue(o["hostname"])
        self.assertRegex(o["last_write"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(self.warnings(a), [])

    def test_second_instance_on_the_same_mirror_warns_and_does_not_overwrite(self):
        a = self.server().start()
        a.ok("POST", "/api/projects", {"key": "AA", "name": "First"})
        a.ok("POST", "/api/backups")
        latest = a.mirror / "lesto-latest.db"
        before = (digest(latest), (a.mirror / "lesto-latest.json").read_text(), self.owner(a.mirror))
        dailies = sorted(p.name for p in (a.mirror / "daily").iterdir())

        b = self.server()   # its own database (made without the mirror, so it isn't restored from it) ...
        b.mirror = None
        b.start()
        b.ok("POST", "/api/projects", {"key": "BB", "name": "Second"})
        b.stop()
        b.extra_env = {"LESTO_MIRROR_DIR": str(a.mirror)}   # ... then pointed at A's mirror
        b.start()
        self.assertNotEqual(instance_id(b), instance_id(a))
        b_snapshot = b.ok("POST", "/api/backups")["backup"]
        self.assertEqual((digest(latest), (a.mirror / "lesto-latest.json").read_text(), self.owner(a.mirror)),
                         before, "the second instance overwrote the mirror")
        self.assertEqual(sorted(p.name for p in (a.mirror / "daily").iterdir()), dailies)
        self.assertNotIn('"BB"', (a.mirror / "lesto-latest.json").read_text())
        warnings = self.warnings(b)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("belongs to another running Lesto instance", warnings[0])
        self.assertIn("doesn't overwrite", warnings[0])
        self.assertNotIn(str(a.mirror), json.dumps(warnings))   # no paths in health (TKT-55)
        self.assertIsNone(b.get("/api/health")["backups"]["last_mirror"])
        self.assertIn("belongs to another live", b.log())
        self.assertTrue((b.backups / b_snapshot).is_file(), "local snapshots go on as usual")
        self.assertIn(b.backups / b_snapshot, b.snapshots(), "data/backups gained the snapshot while mirroring is blocked")
        self.assertEqual(self.warnings(a), [])   # the owner carries on, untroubled
        a.ok("POST", "/api/backups")
        self.assertIn('"AA"', (a.mirror / "lesto-latest.json").read_text())

    def test_a_silent_owner_is_taken_over(self):
        mirror = assert_safe(tmpdir(self) / "mirror")
        mirror.mkdir()
        old = time.time() - 4 * 3600   # 3 backup intervals (10 min) ago and more: gone
        (mirror / "mirror-owner.json").write_text(json.dumps({
            "instance_id": "0" * 32, "hostname": "old-box", "last_write": "2026-01-01T00:00:00Z", "at": old}))
        b = self.server(mirror_dir=mirror).start()
        self.assertTrue(wait_for(lambda: self.owner(mirror)["instance_id"] == instance_id(b)), self.owner(mirror))
        self.assertTrue((mirror / "lesto-latest.db").is_file())
        self.assertEqual(self.warnings(b), [])
        self.assertIn("taking over from instance on host 'old-box'", b.log())

    def test_unreadable_owner_record_counts_as_none(self):
        mirror = assert_safe(tmpdir(self) / "mirror")
        mirror.mkdir()
        (mirror / "mirror-owner.json").write_text("{not json")
        b = self.server(mirror_dir=mirror).start()
        self.assertTrue(wait_for(lambda: (mirror / "lesto-latest.db").is_file()))
        self.assertEqual(self.owner(mirror)["instance_id"], instance_id(b))

    def test_a_copy_restored_while_the_owner_runs_does_not_overwrite(self):
        """A second machine adopting the mirror while the first still runs: the restore works (same instance id),
        but it is another writer of a copy, so it doesn't write the mirror and health says to run only one."""
        a = self.server().start()
        a.ok("POST", "/api/projects", {"key": "CP", "name": "Copied"})
        a.ok("POST", "/api/backups")
        before = (digest(a.mirror / "lesto-latest.db"), self.owner(a.mirror))
        clone = self.server(mirror_dir=a.mirror).start()
        self.assertIn("restored database from", clone.log())
        self.assertEqual(instance_id(clone), instance_id(a))
        clone.ok("POST", "/api/projects", {"key": "C2", "name": "Only in the copy"})
        clone.ok("POST", "/api/backups")
        self.assertEqual((digest(a.mirror / "lesto-latest.db"), self.owner(a.mirror)), before)
        warnings = self.warnings(clone)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("runs a copy of this database: run only one of them", warnings[0])
        self.assertIn("running a copy of this database", clone.log())

    def test_a_clean_stop_releases_the_mirror(self):
        a = self.server().start()
        a.stop()
        self.assertTrue(self.owner(a.mirror)["released"])
        a.start()   # the same writer takes it back
        self.assertTrue(wait_for(lambda: a.ok("POST", "/api/backups") and not self.owner(a.mirror)["released"]))
        self.assertEqual(self.warnings(a), [])

    def test_restore_from_the_mirror_on_a_fresh_machine_keeps_mirroring(self):
        """Disaster recovery: a new data dir with no database adopts the mirror. The restored database carries the
        same instance id; the old owner stopped cleanly (released), so the new one mirrors at once, no warning."""
        a = self.server().start()
        a.ok("POST", "/api/projects", {"key": "DR", "name": "Recovered"})
        a_id = instance_id(a)
        a.stop()   # dirty: the shutdown snapshot reaches the mirror, then the mirror is released
        fresh = self.server(mirror_dir=a.mirror).start()
        self.assertIn("restored database from", fresh.log())
        self.assertIn("lesto-latest.db", fresh.log())
        self.assertEqual([p["key"] for p in fresh.get("/api/projects")], ["DR"])
        self.assertEqual(instance_id(fresh), a_id)
        fresh.ok("POST", "/api/projects", {"key": "D2", "name": "After"})
        fresh.ok("POST", "/api/backups")
        self.assertEqual(self.warnings(fresh), [])
        self.assertIn('"D2"', (a.mirror / "lesto-latest.json").read_text())
        self.assertEqual(self.owner(a.mirror)["instance_id"], a_id)


class MirrorIdentityUnitTests(unittest.TestCase):
    """Rafael's TKT-113 review: the identity is read once and cached, a missing id is never silent, and an idle
    server-database owner heartbeats on each export tick. server.py in-process, no database needed."""

    def module(self):
        d = tmpdir(self)
        self.mirror = assert_safe(d / "mirror")
        self.mirror.mkdir()
        m = load_server_module(d, LESTO_MIRROR_DIR=str(self.mirror))
        m.SCHEMA_STATE = m.migrations.SchemaState("current", "x", "x")
        return m

    def owner(self):
        return json.loads((self.mirror / "mirror-owner.json").read_text())

    def test_idle_export_tick_refreshes_the_owner_record(self):
        m = self.module()
        m.EXPORT_INTERVAL = 3600   # a server database's export tick (SQLite has none)
        m._instance_id = "a" * 32
        m.claim_mirror(self.mirror)
        m.write_mirror_owner(self.mirror, now_=time.time() - 1000)
        old = self.owner()["at"]
        m._dirty.clear()
        m.export_tick()
        self.assertGreater(self.owner()["at"], old + 900, "an idle owner must say it is alive")
        self.assertEqual(self.owner()["instance_id"], "a" * 32)
        m.write_mirror_owner(self.mirror, now_=time.time() - 1000)
        old = self.owner()["at"]
        exported = []
        m._export_if_dirty = lambda reason="scheduled": exported.append(reason)
        m._dirty.set()   # dirty: the export does it (and writes the record itself), not the heartbeat
        m.export_tick()
        self.assertEqual((exported, self.owner()["at"]), (["scheduled"], old))
        m.EXPORT_INTERVAL = 0   # exports off: no mirror, nothing written
        m._dirty.clear()
        m.export_tick()
        self.assertEqual(self.owner()["at"], old)

    def test_a_missing_instance_id_is_a_health_warning_not_silence(self):
        m = self.module()
        m._instance_id = None
        self.assertFalse(m.claim_mirror(self.mirror))
        self.assertFalse((self.mirror / "mirror-owner.json").exists())
        warnings = m.backup_health()["warnings"]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("instance id unavailable; not mirroring", warnings[0])

    def test_identity_is_cached(self):
        m = self.module()
        writer = m.mirror_writer()
        real = m.socket.gethostname
        m.socket.gethostname = lambda: "renamed-by-dhcp"
        try:
            self.assertEqual(m.mirror_writer(), writer)
        finally:
            m.socket.gethostname = real
        m._instance_id = "b" * 32
        reads = []
        m.STORE.read = lambda ctx: reads.append(ctx)   # would fail if called: load_identity reads only once
        self.assertEqual(m.load_identity(), "b" * 32)
        self.assertEqual(reads, [])


if __name__ == "__main__":
    unittest.main()
