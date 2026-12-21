"""TKT-99: Baton is now Lesto, and every pre-rename name keeps working.

New names: LESTO_* settings, data/lesto.db, lesto-* snapshots, lesto-latest.* in the mirror, the `lesto` CLI
and MCP server name. Old names still accepted: BATON_* and TICKETING_* settings (the newest name wins),
data/baton.db and data/ticketing.db (renamed once), baton-* and ticketing-* snapshots (retention, recovery,
mirror pruning), the mirror's baton-latest.db (recovery), bin/baton and bin/tk, and an MCP registration
named `baton` (it runs the same mcp_server.py).
"""
import contextlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from harness import PYTHON, ROOT, ServerTestCase, clean_env, legacy_schema, load_server_module


def tmpdir(test):
    d = Path(tempfile.mkdtemp(prefix="lesto-test-"))
    test.addCleanup(shutil.rmtree, d, ignore_errors=True)
    return d


def make_db(path, project_key="OLD"):
    """A complete (checkpointed) database holding one project."""
    with contextlib.closing(sqlite3.connect(path)) as c, c:
        c.executescript(load_schema())
        c.execute("INSERT INTO projects(key,name,created_at,updated_at) VALUES(?,?,'2026-11-01T10:00:00Z','2026-11-01T10:00:00Z')", (project_key, project_key))


_schema = None


def load_schema():
    global _schema
    if _schema is None:
        _schema = legacy_schema()  # was server.SCHEMA until TKT-118
    return _schema


def project_keys(path):
    with contextlib.closing(sqlite3.connect(path)) as c:
        return [r[0] for r in c.execute("SELECT key FROM projects ORDER BY key")]


class EnvNames(unittest.TestCase):
    def test_each_generation_is_accepted_and_the_newest_wins(self):
        d = tmpdir(self)
        cases = [  # (env, expected KEEP_RECENT)
            ({"TICKETING_BACKUP_KEEP_RECENT": "3"}, 3),
            ({"BATON_BACKUP_KEEP_RECENT": "4"}, 4),
            ({"LESTO_BACKUP_KEEP_RECENT": "5"}, 5),
            ({"BATON_BACKUP_KEEP_RECENT": "4", "TICKETING_BACKUP_KEEP_RECENT": "3"}, 4),
            ({"LESTO_BACKUP_KEEP_RECENT": "5", "BATON_BACKUP_KEEP_RECENT": "4", "TICKETING_BACKUP_KEEP_RECENT": "3"}, 5),
        ]
        for env, want in cases:
            with self.subTest(env=env):
                self.assertEqual(load_server_module(d, **env).KEEP_RECENT, want)

    def test_an_empty_new_name_still_wins(self):
        """Set means set: LESTO_MIRROR_DIR= turns the mirror off even if BATON_MIRROR_DIR names a folder."""
        d = tmpdir(self)
        srv = load_server_module(d, LESTO_MIRROR_DIR="", BATON_MIRROR_DIR=d / "m")
        self.assertEqual(srv.MIRROR_DIR, "")

    def test_old_db_variable_still_locates_the_db_and_its_config(self):
        """An instance started with BATON_DB (old scripts, old plists) keeps using exactly that file."""
        d = tmpdir(self)
        (d / "config.env").write_text("BATON_STUCK_DAYS=7\n")
        srv = load_server_module(d, BATON_DB=d / "baton.db")
        self.assertEqual(srv.DB_PATH, d / "baton.db")
        self.assertEqual(srv.STUCK_DAYS, 7)


class DatabaseFileNames(unittest.TestCase):
    def server_at_default(self, d, **env):
        srv = load_server_module(d, **env)
        srv.DEFAULT_DB = srv.DB_PATH  # pretend this temp dir is <repo>/data
        self.assertEqual(srv.DB_PATH.name, "lesto.db")
        return srv

    def test_new_install_uses_lesto_db(self):
        d = tmpdir(self)
        srv = self.server_at_default(d)
        srv.init_db()
        self.assertTrue((d / "lesto.db").is_file())
        self.assertEqual(sorted(f.name for f in srv.BACKUP_DIR.iterdir())[0][:6], "lesto-")
        self.assertFalse(any(d.glob("baton.db*")))

    def test_baton_db_with_uncheckpointed_wal_is_renamed_without_losing_writes(self):
        """The live instance: data/baton.db plus a -wal holding the last writes when the old process died."""
        d, live = tmpdir(self), tmpdir(self)
        c = sqlite3.connect(live / "baton.db")
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA wal_autocheckpoint=0")
            c.executescript(load_schema())
            c.execute("INSERT INTO projects(key,name,created_at,updated_at) VALUES('OLD','old','2026-11-01T10:00:00Z','2026-11-01T10:00:00Z')")
            c.commit()
            c.execute("INSERT INTO projects(key,name,created_at,updated_at) VALUES('WAL','only in the wal','2026-11-01T10:00:00Z','2026-11-01T10:00:00Z')")
            c.commit()
            # a crash image: the files as they are on disk while the connection is still open
            for suffix in ("", "-wal", "-shm"):
                if (live / f"baton.db{suffix}").exists():
                    shutil.copy2(live / f"baton.db{suffix}", d / f"baton.db{suffix}")
        finally:
            c.close()
        self.assertGreater((d / "baton.db-wal").stat().st_size, 0)
        srv = self.server_at_default(d)
        srv.init_db()
        self.assertEqual(sorted(f.name for f in d.glob("baton.db*")), [])
        self.assertEqual(project_keys(d / "lesto.db"), ["OLD", "WAL"])
        self.assertIn("renamed legacy database baton.db -> lesto.db", srv.logs)
        self.assertFalse(any("restor" in line for line in srv.logs), srv.logs)  # adopted, not restored over

    def test_ticketing_db_is_renamed_to_lesto_db(self):
        d = tmpdir(self)
        make_db(d / "ticketing.db")
        srv = self.server_at_default(d)
        srv.init_db()
        self.assertFalse((d / "ticketing.db").exists())
        self.assertEqual(project_keys(d / "lesto.db"), ["OLD"])

    def test_newest_old_name_wins_and_existing_lesto_db_is_never_replaced(self):
        d = tmpdir(self)
        make_db(d / "baton.db", "BAT")
        make_db(d / "ticketing.db", "TIC")
        srv = self.server_at_default(d)
        srv.init_db()
        self.assertEqual(project_keys(d / "lesto.db"), ["BAT"])
        self.assertTrue((d / "ticketing.db").exists())  # older leftover: left alone
        make_db(d / "baton.db", "BAT2")  # a lesto.db exists now: nothing is renamed over it
        srv.init_db()
        self.assertEqual(project_keys(d / "lesto.db"), ["BAT"])
        self.assertTrue((d / "baton.db").exists())

    def test_explicit_db_path_is_used_as_given(self):
        """Only the default location is migrated: LESTO_DB=.../baton.db keeps that file."""
        d = tmpdir(self)
        make_db(d / "baton.db")
        srv = load_server_module(d, LESTO_DB=d / "baton.db")
        srv.init_db()
        self.assertEqual(srv.DB_PATH, d / "baton.db")
        self.assertFalse((d / "lesto.db").exists())
        self.assertEqual(project_keys(d / "baton.db"), ["OLD"])


class SnapshotAndMirrorNames(unittest.TestCase):
    def test_upgrade_of_a_live_baton_instance(self):
        """The restart after this change, end to end on a copy of the live layout."""
        d = tmpdir(self)
        m = d / "mirror"
        srv = load_server_module(d, BATON_MIRROR_DIR=m)  # data/config.env still says BATON_MIRROR_DIR
        srv.DEFAULT_DB = srv.DB_PATH
        make_db(d / "baton.db")
        srv.BACKUP_DIR.mkdir()
        old_snap = srv.BACKUP_DIR / f"baton-{datetime.now() - timedelta(hours=1):%Y%m%d-%H%M%S}.db"
        old_ticketing = srv.BACKUP_DIR / f"ticketing-{datetime.now() - timedelta(days=20):%Y%m%d-%H%M%S}.db"
        for f in (old_snap, old_ticketing):
            make_db(f)
        (m / "daily").mkdir(parents=True)
        yesterday = f"{datetime.now() - timedelta(days=1):%Y%m%d}"
        for name in ("baton-latest.db", "baton-latest.json", f"daily/baton-{yesterday}.db", f"daily/baton-{yesterday}.json"):
            (m / name).write_text("old")
        srv.init_db()
        self.assertEqual(project_keys(d / "lesto.db"), ["OLD"])
        snaps = srv.list_backups()
        self.assertTrue(snaps[0].name.startswith("lesto-"))
        self.assertIn(old_snap, snaps)
        self.assertIn(old_ticketing, snaps)
        self.assertTrue((m / "lesto-latest.db").is_file())
        self.assertIn('"OLD"', (m / "lesto-latest.json").read_text())
        # the stale "latest" copies are gone; dated daily copies stay until they age out
        self.assertFalse((m / "baton-latest.db").exists())
        self.assertFalse((m / "baton-latest.json").exists())
        self.assertTrue((m / "daily" / f"baton-{yesterday}.db").exists())

    def test_recovers_from_old_mirror_latest(self):
        """Total local loss with only a pre-rename mirror: baton-latest.db is still a recovery source."""
        d = tmpdir(self)
        m = d / "mirror"
        m.mkdir()
        make_db(m / "baton-latest.db", "MIR")
        srv = load_server_module(d, LESTO_MIRROR_DIR=m)
        srv.init_db()
        self.assertEqual(project_keys(srv.DB_PATH), ["MIR"])
        self.assertTrue(any(str(m / "baton-latest.db") in line for line in srv.logs), srv.logs)

    def test_recovers_from_old_local_snapshot(self):
        d = tmpdir(self)
        srv = load_server_module(d)
        srv.BACKUP_DIR.mkdir()
        make_db(srv.BACKUP_DIR / "baton-20261101-120000.db", "SNAP")
        srv.init_db()
        self.assertEqual(project_keys(srv.DB_PATH), ["SNAP"])

    def test_newer_lesto_snapshot_beats_older_baton_one(self):
        d = tmpdir(self)
        srv = load_server_module(d)
        srv.BACKUP_DIR.mkdir()
        make_db(srv.BACKUP_DIR / "baton-20261110-120000.db", "OLDER")
        make_db(srv.BACKUP_DIR / "lesto-20261111-090000.db", "NEWER")
        srv.init_db()
        self.assertEqual(project_keys(srv.DB_PATH), ["NEWER"])


class DefaultWorkflowDescription(unittest.TestCase):
    def test_new_db_gets_a_name_neutral_description(self):
        """TKT-142. Existing DBs keep the stored text until the schema baseline (TKT-137/68) updates it."""
        d = tmpdir(self)
        srv = load_server_module(d)
        srv.init_db()
        with contextlib.closing(sqlite3.connect(srv.DB_PATH)) as c:
            desc = c.execute("SELECT description FROM workflows WHERE builtin=1").fetchone()[0]
        self.assertEqual(desc, "The standard ticket life.")
        self.assertNotIn("Baton", desc)


class ServerIdentity(ServerTestCase):
    def test_server_header_and_log_say_lesto(self):
        import urllib.request
        with urllib.request.urlopen(self.srv.url + "/api/health", timeout=10) as r:
            self.assertTrue(r.headers["Server"].startswith("Lesto/"), r.headers["Server"])
        self.assertIn("Lesto ", self.srv.log())
        self.assertNotIn("Baton", self.srv.log())


class ClientNames(ServerTestCase):
    """bin/lesto with its aliases, and mcp_server.py, under each generation of settings names."""
    DEAD = "http://127.0.0.1:9"  # nothing listens on the discard port

    def cli(self, name, **env):
        return subprocess.run([PYTHON, str(ROOT / "bin" / name), "projects"], capture_output=True, text=True,
                              env=clean_env(**env), timeout=30)

    def test_cli_aliases_and_legacy_settings(self):
        self.srv.ok("POST", "/api/projects", {"key": "AL", "name": "Aliases"})
        url = self.srv.url
        for name, env in (("lesto", {"LESTO_URL": url}), ("baton", {"BATON_URL": url}), ("tk", {"TICKETING_URL": url}),
                          ("lesto", {"LESTO_URL": url, "BATON_URL": self.DEAD, "TICKETING_URL": self.DEAD}),
                          ("baton", {"BATON_URL": url, "TICKETING_URL": self.DEAD})):
            with self.subTest(name=name, env=sorted(env)):
                r = self.cli(name, **env)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("AL", r.stdout)
        self.assertTrue((ROOT / "bin" / "baton").is_symlink())
        self.assertEqual((ROOT / "bin" / "baton").resolve(), (ROOT / "bin" / "lesto").resolve())

    def test_cli_actor_from_old_name(self):
        self.srv.ok("POST", "/api/projects", {"key": "AC", "name": "Actor"})
        r = subprocess.run([PYTHON, str(ROOT / "bin" / "baton"), "add", "AC", "x"], capture_output=True, text=True,
                           env=clean_env(BATON_URL=self.srv.url, BATON_ACTOR="old-name-actor"), timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.srv.get("/api/tickets/AC-1")["created_by"], "old-name-actor")

    def mcp(self, **env):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_projects", "arguments": {}}}]
        out = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input="".join(json.dumps(m) + "\n" for m in msgs),
                             env=clean_env(**env), capture_output=True, text=True, timeout=30).stdout
        return {r["id"]: r for r in map(json.loads, out.splitlines())}

    def test_mcp_under_old_settings_and_precedence(self):
        """An MCP registration made before the rename (`claude mcp add ... baton -- python3 .../mcp_server.py`,
        maybe with BATON_URL/BATON_ACTOR in its env) runs this same file and must keep working."""
        self.srv.ok("POST", "/api/projects", {"key": "MC", "name": "MCP"})
        url = self.srv.url
        for env in ({"BATON_URL": url}, {"TICKETING_URL": url}, {"LESTO_URL": url, "BATON_URL": self.DEAD}):
            with self.subTest(env=sorted(env)):
                r = self.mcp(**env)
                self.assertEqual(r[1]["result"]["serverInfo"]["name"], "lesto")
                self.assertFalse(r[2]["result"].get("isError"), r[2])
                self.assertIn('"MC"', r[2]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
