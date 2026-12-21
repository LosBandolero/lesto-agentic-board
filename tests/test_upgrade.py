"""Upgrades from a released version to this code with no manual steps (TKT-71; M1 exit criterion, PO MSP item 6).

Two ways in, both through the real startup path (rename of a legacy file name, integrity check, adoption of a
pre-Alembic file, pre-migrate snapshot, Alembic upgrade):

- FixtureUpgradeTests: the committed databases in tests/fixtures/releases/ (one per released schema; see
  manifest.json and make_release_dbs.py), each with the API dump its own release served. Today's server starts
  on a copy and must serve the same data, at the head revision, with a clean integrity check, no row lost, and a
  pre-migrate snapshot whenever it had to migrate. These need no git, so they run on every CI agent.
- LiveUpgradeTests: the previous release's code itself (`git archive` of the newest vX.Y.Z tag before HEAD, or the
  pinned v0.1.0 commit in a clone without tags) is started on a temp dir, seeded through its API and stopped;
  then today's server starts on the same directory. Skipped without git or without that commit.

ReleaseFixtureCoverage keeps the first list complete: every reachable release tag needs a fixture.

SQLite only: no released version ran on PostgreSQL, so there is no N-1 on Postgres to upgrade from yet.
"""
import contextlib
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest

import upgrade_kit as kit
from harness import ROOT, Server, assert_safe, sqlite_only

HAVE_GIT = bool(shutil.which("git")) and kit.in_git_checkout()
NO_GIT = "needs git and a checkout with history (the slim Linux CI images have no git)"
MANIFEST = json.loads(kit.MANIFEST.read_text())
SQLITE_REASON = "no released version ran on PostgreSQL: there is no N-1 on Postgres to upgrade from"


def head_revision():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from lesto.storage import schema
    return schema.HEAD_REVISION


def alembic_revision(db):
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "alembic_version" not in names:
            return None
        return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def integrity(db):
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        return ([r[0] for r in conn.execute("PRAGMA integrity_check")],
                conn.execute("PRAGMA foreign_key_check").fetchall())


class DataDirServer(Server):
    """Today's server given only LESTO_DATA_DIR, as on the live board: the database is <dir>/lesto.db, and a
    baton.db or ticketing.db left there by an older release is renamed to it on start."""

    def isolation_env(self):
        return {"LESTO_DATA_DIR": str(self.dir)}


class UpgradeChecks:
    """The checks shared by both ways in. `srv` is today's server, started and healthy on the upgraded file."""

    def assert_upgraded(self, srv, before_counts, from_revision, expected_dump):
        head = head_revision()
        health = srv.get("/api/health")
        self.assertEqual(health["database"]["schema"], "current", srv.log())
        self.assertEqual(health["database"]["schema_revision"], head)
        self.assertEqual(alembic_revision(srv.db), head)

        # the API serves exactly what the release served
        got = kit.dump(lambda method, path, body=None: srv.ok(method, path, body))
        self.assertEqual(sorted(got["tickets"]), sorted(expected_dump["tickets"]))
        for key, want in expected_dump["tickets"].items():
            self.assertEqual(got["tickets"][key], want, f"{key} after the upgrade")
        self.assertEqual(got["projects"], expected_dump["projects"])
        self.assertEqual(got["workflows"], expected_dump["workflows"])

        # and no row is gone: the same counts after the upgrade, checked on the stopped file
        srv.stop()
        self.assertEqual(integrity(srv.db), (["ok"], []))
        after = kit.row_counts(srv.db)
        for table, n in before_counts.items():
            self.assertEqual(after.get(table), n, f"{table} rows after the upgrade")

        # a pre-migrate snapshot of the database as it was, whenever there was something to migrate
        snaps = sorted((srv.dir / "backups").glob("lesto-premigrate-*.db"))
        if from_revision == head:
            self.assertEqual(snaps, [], "already at head: nothing to migrate, no snapshot")
            return
        self.assertEqual(len(snaps), 1, [s.name for s in snaps])
        stamped_from = from_revision or "0001_baseline"  # a pre-Alembic file is stamped 0001 first (TKT-119)
        self.assertIn(f"lesto-premigrate-{stamped_from}-", snaps[0].name)
        self.assertEqual(integrity(snaps[0]), (["ok"], []))
        self.assertEqual(kit.row_counts(snaps[0]), before_counts, "the snapshot holds every row from before")
        self.assertEqual(alembic_revision(snaps[0]), stamped_from)


class FixtureManifestTests(unittest.TestCase):

    def test_manifest_lists_every_fixture_file(self):
        files = {p.name for p in kit.FIXTURES.glob("*.db")}
        self.assertEqual(files, {f["file"] for f in MANIFEST["fixtures"]})
        self.assertTrue(any(f["release"] for f in MANIFEST["fixtures"]), "at least one released version")
        self.assertTrue(any(f["revision"] == head_revision() for f in MANIFEST["fixtures"]),
                        "a fixture of today's head schema, so the next revision is tested from it "
                        "(make_release_dbs.py --current)")


@sqlite_only(SQLITE_REASON)
class FixtureUpgradeTests(UpgradeChecks, unittest.TestCase):

    def test_every_fixture_upgrades_to_head(self):
        for fx in MANIFEST["fixtures"]:
            with self.subTest(fixture=fx["file"]):
                src = kit.FIXTURES / fx["file"]
                self.assertEqual(alembic_revision(src), fx["revision"], "manifest revision")
                self.assertEqual(integrity(src), (["ok"], []))
                counts = kit.row_counts(src)
                self.assertEqual(counts, fx["rows"], "manifest row counts")
                self.assertGreater(counts["history"], counts["tickets"], "fixture has history beyond 'created'")
                # copied under the name its release used, so a baton.db goes through the rename (TKT-99)
                srv = DataDirServer(dialect="sqlite")
                self.addCleanup(srv.cleanup)
                kit.copy_db(src, srv.dir / fx["db_name"])
                srv.start()
                if fx["db_name"] != "lesto.db":
                    self.assertFalse((srv.dir / fx["db_name"]).exists(), "renamed to lesto.db")
                self.assert_upgraded(srv, counts, fx["revision"], fx["dump"])


@sqlite_only(SQLITE_REASON)
@unittest.skipUnless(HAVE_GIT, NO_GIT)
class LiveUpgradeTests(UpgradeChecks, unittest.TestCase):

    def test_previous_release_upgrades_with_no_manual_steps(self):
        prev = kit.previous_release()
        if prev is None:
            self.skipTest("no previous release in this clone (no vX.Y.Z tag and not the pinned v0.1.0 commit)")
        _name, commit = prev
        tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-upgrade-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        src = kit.export_tree(commit, tmp / "release")

        data = tmp / "data"
        old = kit.OldServer(src, data / "baton.db")  # the default file name of every release before TKT-99
        self.addCleanup(old.stop)
        old.start()
        kit.seed(old.request)
        expected = kit.dump(old.request)
        old.stop()
        self.assertTrue((data / "baton.db").exists(), old.log())
        self.assertGreater(len(expected["tickets"]), 5)
        before = kit.row_counts(data / "baton.db")  # read-only: the -wal of a clean stop is folded in
        from_revision = alembic_revision(data / "baton.db")

        srv = DataDirServer(workdir=data, dialect="sqlite")
        self.addCleanup(srv.cleanup)
        srv.start()
        self.assertIn("renamed legacy database baton.db -> lesto.db", srv.log())
        self.assertFalse((data / "baton.db").exists())
        self.assert_upgraded(srv, before, from_revision, expected)


@unittest.skipUnless(HAVE_GIT, NO_GIT)
class ReleaseFixtureCoverage(unittest.TestCase):
    """Every release reachable from HEAD has a committed fixture, so the upgrade from it keeps being tested after
    the next release moves the live test on. Cutting a release: run tests/fixtures/make_release_dbs.py."""

    def test_every_release_tag_has_a_fixture(self):
        have = {f["release"] for f in MANIFEST["fixtures"] if f["release"]}
        missing = [t for t in kit.release_tags() if t not in have]
        self.assertEqual(missing, [], "add them with: .venv/bin/python tests/fixtures/make_release_dbs.py --release TAG")


if __name__ == "__main__":
    unittest.main()
