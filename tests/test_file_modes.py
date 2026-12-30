"""TKT-329: what the server creates is private to its account, whatever umask it was started under.

Under the usual umask 022 a pipx or checkout install made its data dir 0755 and lesto.db and the snapshots 0644, so
another user of the machine could read the password and session hashes. Now main() and the terminal commands set
umask 077 first (LESTO_UMASK replaces it). A folder or file that already exists is never chmod'ed: an existing data
folder that lets others in is reported instead, as `data_dir_open` in health and one line in the log.

Every server here is started with the test process's umask set to 022 (or wider), which the child inherits.
"""
import contextlib
import os
import stat
import subprocess
import sys
import unittest

from harness import PYTHON, ROOT, Server, sqlite_only

sys.path.insert(0, str(ROOT))
import server as core  # noqa: E402 -- only for parse_umask; importing the module opens nothing

LESTO = ROOT / "bin" / "lesto"
CODE = "data_dir_open"
V1 = "/api/v1"


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@contextlib.contextmanager
def umask(value):
    old = os.umask(value)
    try:
        yield
    finally:
        os.umask(old)


class ModesCase(unittest.TestCase):
    def server(self, data=None, start_umask=0o022, **env):
        """A server whose data dir is `data` inside the harness's temp dir (so the test decides whether it exists
        and with which mode); its log (stdout) stays in the temp dir itself."""
        srv = Server()
        self.addCleanup(srv.cleanup)
        if data:
            srv.db = srv.dir / data / "lesto.db"
            srv.backups = srv.dir / data / "backups"
            env = {"LESTO_DATA_DIR": srv.dir / data, **env}
        srv.extra_env = env
        with umask(start_umask):
            srv.start()
        return srv

    def existing(self, srv_dir_mode, **env):
        srv = Server()
        self.addCleanup(srv.cleanup)
        data = srv.dir / "data"
        data.mkdir()
        data.chmod(srv_dir_mode)
        srv.db, srv.backups = data / "lesto.db", data / "backups"
        srv.extra_env = {"LESTO_DATA_DIR": data, **env}
        with umask(0o022):
            srv.start()
        return srv, data

    def warnings(self, srv):
        legacy, v1 = srv.get("/api/health"), srv.get(V1 + "/health")
        self.assertEqual(legacy["warning_codes"], v1["warning_codes"])
        self.assertEqual(legacy["warnings"], v1["warnings"])
        return v1["warning_codes"], v1["warnings"]


@sqlite_only("the file modes of the SQLite database and its snapshots")
class FreshDataDir(ModesCase):
    def test_everything_created_under_umask_022_is_private(self):
        srv = self.server(data="fresh")
        data = srv.dir / "fresh"
        srv.ok("POST", "/api/projects", {"key": "MODE", "name": "x"})
        srv.ok("POST", "/api/backups", {})
        self.assertEqual(mode(data), 0o700)
        self.assertEqual(mode(data / "lesto.db"), 0o600)
        self.assertEqual(mode(data / "backups"), 0o700)
        snapshots = srv.snapshots()
        self.assertTrue(snapshots)
        for path in data.rglob("*"):
            self.assertEqual(mode(path) & 0o077, 0, f"{path} {mode(path):04o}")
        self.assertEqual({mode(p) for p in snapshots}, {0o600})
        for name in ("lesto.lock", "state.json"):
            self.assertEqual(mode(data / name), 0o600, name)
        self.assertEqual(self.warnings(srv), ([], []))
        self.assertNotIn("can be opened by", srv.log())

    def test_wal_and_shm_are_private_while_the_server_runs(self):
        srv = self.server(data="fresh")
        srv.ok("POST", "/api/projects", {"key": "WAL", "name": "x"})
        side = [p for p in (srv.dir / "fresh").iterdir() if p.name.endswith(("-wal", "-shm"))]
        for path in side:   # SQLite may have checkpointed them away; whatever is there is private
            self.assertEqual(mode(path), 0o600, path)

    def test_a_wide_open_umask_changes_nothing(self):
        srv = self.server(data="fresh", start_umask=0)
        self.assertEqual(mode(srv.dir / "fresh"), 0o700)
        self.assertEqual(mode(srv.dir / "fresh" / "lesto.db"), 0o600)

    def test_the_mirror_copies_are_private_too(self):
        srv = Server(mirror=True)
        self.addCleanup(srv.cleanup)
        with umask(0o022):
            srv.start()
        srv.ok("POST", "/api/backups", {})
        copies = [p for p in srv.mirror.rglob("*") if p.is_file()]
        self.assertTrue(copies)
        self.assertEqual(mode(srv.mirror), 0o700)
        for path in copies:
            self.assertEqual(mode(path) & 0o077, 0, f"{path} {mode(path):04o}")


@sqlite_only("the file modes of the SQLite database and its snapshots")
class ExistingDataDir(ModesCase):
    """The folder is the operator's: never chmod'ed, only reported."""

    def test_a_0755_folder_is_left_alone_and_reported(self):
        srv, data = self.existing(0o755)
        self.assertEqual(mode(data), 0o755)
        codes, sentences = self.warnings(srv)
        self.assertEqual(codes, [CODE])
        self.assertEqual(len(sentences), 1)
        self.assertIn("chmod 700", sentences[0])
        self.assertIn("mode 0755", sentences[0])
        self.assertNotIn(str(data), sentences[0])        # health names no folder (TKT-55)
        self.assertNotIn(str(srv.dir), sentences[0])
        lines = [line for line in srv.log().splitlines() if "can be opened by" in line]
        self.assertEqual(len(lines), 1, srv.log())      # one line, at the start
        self.assertIn("WARNING: the data folder", lines[0])
        self.assertIn(f"chmod 700 {data}", lines[0])
        # what the server makes inside it is private all the same
        self.assertEqual(mode(data / "lesto.db"), 0o600)
        self.assertEqual(mode(data / "backups"), 0o700)

    def test_the_warning_goes_when_the_folder_is_closed_without_a_restart(self):
        srv, data = self.existing(0o755)
        self.assertEqual(self.warnings(srv)[0], [CODE])
        data.chmod(0o700)
        self.assertEqual(self.warnings(srv), ([], []))

    def test_group_bits_alone_are_reported(self):
        srv, data = self.existing(0o750)
        codes, sentences = self.warnings(srv)
        self.assertEqual(codes, [CODE])
        self.assertIn("its group", sentences[0])
        self.assertIn("chmod 700", sentences[0])
        self.assertEqual(mode(data), 0o750)

    def test_a_private_folder_is_not_reported(self):
        srv, data = self.existing(0o700)
        self.assertEqual(self.warnings(srv), ([], []))
        self.assertNotIn("can be opened by", srv.log())

    def test_existing_files_keep_their_modes_across_an_upgrade(self):
        """An install from before this change: database, an old snapshot and config.env 0644 in a 0755 folder.
        Nothing that exists is changed; the next snapshot is 0600."""
        srv, data = self.existing(0o755)
        srv.ok("POST", "/api/backups", {})
        srv.stop()
        old = srv.snapshots()
        config = data / "config.env"
        config.write_text("# nothing\n")
        for path in [data / "lesto.db", data / "backups", data / "lesto.lock", config, *old]:
            path.chmod(0o755 if path.is_dir() else 0o644)
        with umask(0o022):
            srv.start()
        srv.ok("POST", "/api/projects", {"key": "UPG", "name": "x"})
        srv.ok("POST", "/api/backups", {})
        self.assertEqual(mode(data), 0o755)
        self.assertEqual(mode(data / "backups"), 0o755)
        for path in [data / "lesto.db", data / "lesto.lock", config, *old]:
            self.assertEqual(mode(path), 0o644, path)
        new = [p for p in srv.snapshots() if p not in old]
        self.assertTrue(new)
        self.assertEqual({mode(p) for p in new}, {0o600})
        # SQLite gives -wal and -shm the mode of the database they belong to: an existing 0644 database keeps 0644
        for path in data.iterdir():
            if path.name.endswith(("-wal", "-shm")):
                self.assertEqual(mode(path), 0o644, path)

    def test_a_packaged_install_keeps_its_0750_data_dir_without_a_warning(self):
        """The service install: settings in /etc/lesto (LESTO_CONFIG_FILE, outside the data dir) and a data dir
        that is 0750 for the service's own group by design (lesto/layout.py). Only 'others' count there."""
        srv = Server()
        self.addCleanup(srv.cleanup)
        etc = srv.dir / "etc"
        etc.mkdir()
        (etc / "config.env").write_text("")
        (etc / "config.env").chmod(0o644)
        data = srv.dir / "var-lib"
        data.mkdir()
        data.chmod(0o750)
        srv.db, srv.backups = data / "lesto.db", data / "backups"
        srv.extra_env = {"LESTO_DATA_DIR": data, "LESTO_CONFIG_FILE": etc / "config.env"}
        with umask(0o077):   # the unit's UMask=0077
            srv.start()
        self.assertEqual(self.warnings(srv), ([], []))
        self.assertEqual(mode(data), 0o750)
        self.assertEqual(mode(data / "lesto.db"), 0o600)
        data.chmod(0o755)
        codes, sentences = self.warnings(srv)
        self.assertEqual(codes, [CODE])
        self.assertIn("chmod 750", sentences[0])


@sqlite_only("the file modes of the SQLite database and its snapshots")
class UmaskSetting(ModesCase):
    def test_lesto_umask_027_is_honoured(self):
        srv = self.server(data="fresh", LESTO_UMASK="027")
        data = srv.dir / "fresh"
        srv.ok("POST", "/api/backups", {})
        self.assertEqual(mode(data), 0o750)
        self.assertEqual(mode(data / "lesto.db"), 0o640)
        self.assertEqual({mode(p) for p in srv.snapshots()}, {0o640})
        self.assertEqual(self.warnings(srv), ([], []))   # 0750 is what the operator asked for

    def test_with_027_only_the_bits_for_others_are_reported(self):
        srv, data = self.existing(0o755, LESTO_UMASK="027")
        codes, sentences = self.warnings(srv)
        self.assertEqual(codes, [CODE])
        self.assertIn("chmod 750", sentences[0])

    def test_the_setting_is_read_from_config_env(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        (srv.dir / "config.env").write_text("LESTO_UMASK=022\n")
        (srv.dir / "config.env").chmod(0o600)
        with umask(0o077):
            srv.start()
        self.assertEqual(mode(srv.db), 0o644)

    def test_an_unreadable_value_means_077_and_a_warning(self):
        for value in ("rwx------", "0888", "1777", "-1"):
            with self.subTest(value=value):
                srv = self.server(data="fresh", LESTO_UMASK=value)
                self.assertEqual(mode(srv.dir / "fresh"), 0o700)
                self.assertEqual(mode(srv.dir / "fresh" / "lesto.db"), 0o600)
                self.assertIn("WARNING: LESTO_UMASK is not an octal mode mask", srv.log())

    def test_parse_umask(self):
        for text, want in (("077", 0o077), ("27", 0o027), ("0027", 0o027), ("0", 0), (" 022 ", 0o022),
                           ("777", 0o777)):
            self.assertEqual(core.parse_umask(text), (want, None), text)
        for text in (None, "", "  "):
            self.assertEqual(core.parse_umask(text), (0o077, None))
        for text in ("0o77", "8", "07777", "u=rwx", "1000"):
            mask, problem = core.parse_umask(text)
            self.assertEqual(mask, 0o077, text)
            self.assertIn("LESTO_UMASK", problem)


@sqlite_only("lesto snapshot and lesto restore are SQLite's")
class TerminalCommands(ModesCase):
    """`lesto snapshot`, `lesto restore` and `lesto db upgrade` create files too, with the same umask."""

    def lesto(self, srv, *args, stdin=None):
        with umask(0o022):
            return subprocess.run([PYTHON, str(LESTO), *args], env=srv.env(), cwd=srv.dir, capture_output=True,
                                  text=True, timeout=120, input=stdin)

    def test_user_and_token_local_leave_only_private_files(self):
        """TKT-331: `lesto user add --local` and `lesto token create --local` on a data dir made from the terminal
        under umask 022: whatever they leave (users-exist, lock files, -wal and -shm) is the account's alone."""
        srv = Server()
        self.addCleanup(srv.cleanup)
        data = srv.dir / "fresh"
        srv.db = data / "lesto.db"
        srv.extra_env = {"LESTO_DATA_DIR": data, "LESTO_TEST_SEAMS": "1", "LESTO_TEST_FAST_HASH": "1"}
        self.assertEqual(self.lesto(srv, "db", "upgrade").returncode, 0)
        for path in data.iterdir():   # only the database stays: the commands below make their own side files
            if path.name != "lesto.db":
                path.unlink()
        r = self.lesto(srv, "user", "add", "alice", "--admin", "--local", "--password-stdin",
                       stdin="correct horse battery staple\n")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(mode(data / "users-exist"), 0o600)
        r = self.lesto(srv, "token", "create", "bot", "--scope", "read", "--local")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(mode(data), 0o700)
        for path in data.rglob("*"):
            self.assertEqual(mode(path) & 0o077, 0, f"{path} {mode(path):04o}")

    def test_every_terminal_command_sets_the_umask_before_anything_else(self):
        """TKT-331: the five commands that can create files each start with set_umask(). Called in this process
        on an instance without a database (each refuses or fails after that first line), under umask 022: the
        process umask is the private one when the command returns. `instance` only reads and sets none."""
        import io
        from harness import load_server_module
        srv = Server()   # for its temp dir and cleanup only
        self.addCleanup(srv.cleanup)
        mod = load_server_module(srv.dir)
        commands = (("user_main", ["list", "--local"]), ("token_main", ["list", "--local"]),
                    ("db_main", ["current"]), ("snapshot_main", []), ("restore_main", ["--check"]))
        for name, argv in commands:
            with self.subTest(command=name):
                os.umask(0o022)
                try:
                    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                        try:
                            getattr(mod, name)(argv)
                        except SystemExit:
                            pass
                    after = os.umask(0o022)
                finally:
                    os.umask(0o022)
                self.assertEqual(after, 0o077, name)

    def test_a_snapshot_and_a_restored_database_are_private(self):
        srv = self.server(data="fresh")
        srv.ok("POST", "/api/projects", {"key": "SNAP", "name": "x"})
        srv.stop()
        data = srv.dir / "fresh"
        before = set(data.rglob("*"))
        r = self.lesto(srv, "snapshot", "--reason", "preupgrade-9.9.9")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        named = [p for p in srv.backups.iterdir() if "preupgrade-9.9.9" in p.name]
        self.assertEqual(len(named), 1)
        self.assertEqual(mode(named[0]), 0o600)
        r = self.lesto(srv, "restore", named[0].name)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(mode(data / "lesto.db"), 0o600)
        for path in set(data.rglob("*")) - before:
            self.assertEqual(mode(path) & 0o077, 0, f"{path} {mode(path):04o}")

    def test_a_first_database_made_from_the_terminal_is_private(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        data = srv.dir / "fresh"
        srv.db = data / "lesto.db"
        srv.extra_env = {"LESTO_DATA_DIR": data}
        r = self.lesto(srv, "db", "upgrade")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(mode(data), 0o700)
        self.assertEqual(mode(data / "lesto.db"), 0o600)
        for path in data.rglob("*"):
            self.assertEqual(mode(path) & 0o077, 0, f"{path} {mode(path):04o}")


if __name__ == "__main__":
    unittest.main()
