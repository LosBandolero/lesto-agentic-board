"""Database configuration and secrets (TKT-120, ADR-0010 §1, §7, A.5).

- the parsing matrix: LESTO_DATABASE_URL, the LESTO_DB_* keys, LESTO_DB, nothing; conflicts; TLS defaults
- password precedence (file, env, URL) and redaction (redact_dsn, the log scrubber)
- the data-dir split: config.env, logs and snapshots in LESTO_DATA_DIR, the database wherever it is named
- the live board's layout (no settings, data/config.env with the mirror and faces) resolves exactly as before
- before the bind: a refused setting, a missing or unusable PostgreSQL driver exit 2 with one line
- the canary: a random password given every supported way never shows up in logs, health, error bodies, exports,
  snapshots, `lesto db` output or the process's argv
"""
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from harness import PYTHON, ROOT, Server, assert_safe, bound_socket, clean_env, load_server_module

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto.storage import dbconfig  # noqa: E402
from lesto.storage.dbconfig import ConfigError, redact_dsn, resolve  # noqa: E402

DATA = Path("/srv/lesto-data")  # resolve() only computes paths; nothing here is opened


def getter(**settings):
    """A `get` like server.env: LESTO_<key>, then BATON_<key>, then TICKETING_<key>."""
    def get(key):
        for prefix in dbconfig.PREFIXES:
            if f"{prefix}{key}" in settings:
                return settings[f"{prefix}{key}"]
        return None
    return get


def cfg(**settings):
    return resolve(getter(**settings), DATA)


def canary():
    return f"CANARY-{secrets.token_hex(8)}"


class Parsing(unittest.TestCase):
    def test_nothing_set_is_sqlite_in_the_data_dir(self):
        c = cfg()
        self.assertEqual((c.type, c.path, c.source, c.password, c.warnings), ("sqlite", DATA / "lesto.db",
                                                                            "default", None, ()))
        self.assertEqual(c.sqlalchemy_url(), f"sqlite:///{DATA / 'lesto.db'}")

    def test_lesto_db_and_its_old_names(self):
        for name in ("LESTO_DB", "BATON_DB", "TICKETING_DB"):
            with self.subTest(name):
                c = cfg(**{name: "/tmp/x/t.db"})
                self.assertEqual((c.type, c.path, c.source), ("sqlite", Path("/tmp/x/t.db"), "LESTO_DB"))
        self.assertEqual(cfg(LESTO_DB="/a/new.db", BATON_DB="/b/old.db").path, Path("/a/new.db"))
        self.assertEqual(cfg(LESTO_DB="  ").path, DATA / "lesto.db", "blank means unset")

    def test_sqlite_urls(self):
        self.assertEqual(cfg(LESTO_DATABASE_URL="sqlite:////var/db/lesto.db").path, Path("/var/db/lesto.db"))
        self.assertEqual(cfg(LESTO_DATABASE_URL="sqlite:///sub/lesto.db").path, DATA / "sub" / "lesto.db")
        self.assertEqual(cfg(BATON_DATABASE_URL="sqlite+pysqlite:///x.db").path, DATA / "x.db")
        for bad in ("sqlite://", "sqlite:///", "sqlite:///:memory:", "sqlite:///x.db?mode=ro"):
            with self.subTest(bad), self.assertRaises(ConfigError):
                cfg(LESTO_DATABASE_URL=bad)

    def test_postgres_urls_are_normalised_to_psycopg(self):
        for scheme in ("postgresql", "postgres", "postgresql+psycopg"):
            with self.subTest(scheme):
                c = cfg(LESTO_DATABASE_URL=f"{scheme}://lesto@db.internal:5433/tracker?sslmode=verify-full"
                                           "&sslrootcert=/etc/ssl/rds.pem")
                self.assertEqual((c.type, c.host, c.port, c.user, c.name), ("postgresql", "db.internal", 5433,
                                                                              "lesto", "tracker"))
                self.assertEqual(c.options, {"sslmode": "verify-full", "sslrootcert": "/etc/ssl/rds.pem"})
                self.assertTrue(c.sqlalchemy_url().startswith("postgresql+psycopg://lesto@db.internal:5433/"))

    def test_unsupported_and_unbuilt_schemes(self):
        for url, words in (("postgresql+psycopg2://u@h/db", "psycopg 3"), ("mongodb://h/db", "unsupported"),
                           ("oracle://h/db", "unsupported"), ("db.internal:5432", "not a URL")):
            with self.subTest(url), self.assertRaises(ConfigError) as cm:
                cfg(LESTO_DATABASE_URL=url)
            self.assertIn(words, str(cm.exception))
        c = cfg(LESTO_DATABASE_URL="mysql://lesto@db:3306/lesto")  # parsed; the driver check refuses it
        self.assertEqual((c.type, c.port), ("mysql", 3306))
        with self.assertRaises(ConfigError) as cm:
            dbconfig.check_driver(c)
        self.assertIn("not implemented yet", str(cm.exception))

    def test_discrete_keys(self):
        c = cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_HOST="10.0.0.5", LESTO_DB_PORT="6432", LESTO_DB_NAME="lesto",
                LESTO_DB_USER="app", LESTO_DB_SSLMODE="verify-ca", LESTO_DB_SSLROOTCERT="/ca.pem",
                LESTO_DB_OPTIONS="application_name=lesto&connect_timeout=5")
        self.assertEqual((c.type, c.host, c.port, c.user, c.name, c.source),
                         ("postgresql", "10.0.0.5", 6432, "app", "lesto", "LESTO_DB_*"))
        self.assertEqual(c.options, {"application_name": "lesto", "connect_timeout": "5", "sslmode": "verify-ca",
                                     "sslrootcert": "/ca.pem"})
        self.assertEqual(cfg(BATON_DB_TYPE="postgres", BATON_DB_NAME="x").type, "postgresql")
        lite = cfg(LESTO_DB_TYPE="sqlite", LESTO_DB_NAME="board.db")
        self.assertEqual((lite.type, lite.path), ("sqlite", DATA / "board.db"))
        self.assertEqual(cfg(LESTO_DB_TYPE="sqlite").path, DATA / "lesto.db")

    def test_bad_discrete_keys(self):
        for settings, words in (({"LESTO_DB_TYPE": "oracle"}, "LESTO_DB_TYPE"),
                                ({"LESTO_DB_HOST": "db"}, "LESTO_DB_TYPE"),
                                ({"LESTO_DB_TYPE": "postgresql", "LESTO_DB_NAME": "x", "LESTO_DB_PORT": "huge"},
                                 "port"),
                                ({"LESTO_DB_TYPE": "postgresql", "LESTO_DB_NAME": "x", "LESTO_DB_PORT": "70000"},
                                 "port"),
                                ({"LESTO_DB_TYPE": "postgresql", "LESTO_DB_HOST": "db"}, "no database name"),
                                ({"LESTO_DB_TYPE": "postgresql", "LESTO_DB_NAME": "x", "LESTO_DB_SSLMODE": "on"},
                                 "sslmode"),
                                ({"LESTO_DB_TYPE": "postgresql", "LESTO_DB_NAME": "x", "LESTO_DB_OPTIONS": "junk"},
                                 "key=value"),
                                ({"LESTO_DB_TYPE": "sqlite", "LESTO_DB_HOST": "db"}, "does not use")):
            with self.subTest(settings), self.assertRaises(ConfigError) as cm:
                cfg(**settings)
            self.assertIn(words, str(cm.exception))

    def test_naming_the_database_twice_is_an_error(self):
        url = "postgresql://u@db/x"
        for settings in ({"LESTO_DATABASE_URL": url, "LESTO_DB": "/x.db"},
                         {"LESTO_DATABASE_URL": url, "LESTO_DB_HOST": "other"},
                         {"BATON_DATABASE_URL": url, "LESTO_DB_TYPE": "postgresql"},
                         {"LESTO_DB": "/x.db", "LESTO_DB_TYPE": "sqlite"},
                         {"LESTO_DB": "/x.db", "LESTO_DB_OPTIONS": "a=b"}):
            with self.subTest(settings), self.assertRaises(ConfigError) as cm:
                cfg(**settings)
            self.assertIn("both set", str(cm.exception))

    def test_tls_is_required_off_this_machine(self):
        def mode(host, **extra):
            return cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_HOST=host, LESTO_DB_NAME="x", **extra).options.get(
                "sslmode")
        self.assertEqual(mode("db.example.com"), "require")
        self.assertEqual(mode("10.1.2.3"), "require")
        for local in ("localhost", "127.0.0.1", "::1", "/var/run/postgresql"):
            with self.subTest(local):
                self.assertIsNone(mode(local))
        self.assertIsNone(cfg(LESTO_DATABASE_URL="postgresql:///x").options.get("sslmode"), "Unix socket")
        self.assertEqual(mode("db.example.com", LESTO_DB_SSLMODE="verify-full"), "verify-full")
        c = cfg(LESTO_DATABASE_URL="postgresql://u@db.example.com/x?sslmode=disable")
        self.assertEqual(c.options["sslmode"], "disable", "an explicit disable is honoured...")
        self.assertTrue(any("TLS is not enforced" in w for w in c.warnings), "...with a warning")
        self.assertEqual(cfg(LESTO_DATABASE_URL="postgresql://u@localhost/x?sslmode=disable").warnings, ())


class Passwords(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-cfg-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def secret_file(self, text):
        f = self.tmp / "pw"
        f.write_text(text)
        f.chmod(0o600)  # TKT-194: anything wider is refused
        return str(f)

    def test_an_exposed_password_file_is_refused(self):
        """TKT-194 (ADR-0013 §5): a LESTO_DB_PASSWORD_FILE readable by group or others, or owned by someone
        else, is a ConfigError (so: exit 2 before the bind) that names the file and the fix, never the password;
        the scrubber still learns the password from it. Whichever database is named: the file is read for all."""
        f = Path(self.secret_file("hunter22\n"))
        for mode in (0o644, 0o640, 0o604, 0o660):
            f.chmod(mode)
            with self.subTest(mode=oct(mode)), self.assertRaises(ConfigError) as cm:
                cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_NAME="x", LESTO_DB_PASSWORD_FILE=str(f))
            msg = str(cm.exception)
            self.assertTrue(msg.startswith("LESTO_DB_PASSWORD_FILE: "), msg)
            self.assertIn(f"mode {mode:03o}", msg)
            self.assertIn(f"chmod 600 {f}", msg)
            self.assertNotIn("hunter22", msg)
            self.assertIn("hunter22", dbconfig.known_secrets(getter(LESTO_DB_PASSWORD_FILE=str(f))))
        with self.assertRaises(ConfigError):
            cfg(LESTO_DB_PASSWORD_FILE=str(f))  # SQLite ignores the password, but not an exposed file
        f.chmod(0o600)
        self.assertEqual(cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_NAME="x",
                             LESTO_DB_PASSWORD_FILE=str(f)).password, "hunter22")
        with mock.patch("os.geteuid", return_value=os.geteuid() + 1), self.assertRaises(ConfigError) as cm:
            cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_NAME="x", LESTO_DB_PASSWORD_FILE=str(f))
        msg = str(cm.exception)
        self.assertIn("not by the user running Lesto", msg)
        self.assertIn(f"chown ", msg)
        self.assertNotIn("hunter22", msg)

    def test_precedence_file_then_env_then_url(self):
        url = "postgresql://app:" + quote("from@url:x", safe="") + "@db.example.com/x"
        self.assertEqual((cfg(LESTO_DATABASE_URL=url).password, cfg(LESTO_DATABASE_URL=url).password_source),
                         ("from@url:x", "the URL"))
        c = cfg(LESTO_DATABASE_URL=url, LESTO_DB_PASSWORD="from-env")
        self.assertEqual((c.password, c.password_source), ("from-env", "LESTO_DB_PASSWORD"))
        c = cfg(LESTO_DATABASE_URL=url, LESTO_DB_PASSWORD="from-env",
                LESTO_DB_PASSWORD_FILE=self.secret_file("from-file\n"))
        self.assertEqual((c.password, c.password_source), ("from-file", "LESTO_DB_PASSWORD_FILE"))
        c = cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_NAME="x", BATON_DB_PASSWORD="old-name")
        self.assertEqual(c.password, "old-name")

    def test_the_url_carries_the_password_percent_encoded(self):
        c = cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_HOST="h", LESTO_DB_NAME="x", LESTO_DB_USER="app",
                LESTO_DB_PASSWORD="p@ss:w/rd%")
        url = c.sqlalchemy_url()
        self.assertIn("app:" + quote("p@ss:w/rd%", safe="") + "@h/x", url)
        self.assertNotIn("p@ss:w/rd%", url)
        again = cfg(LESTO_DATABASE_URL=url.replace("postgresql+psycopg", "postgresql"))
        self.assertEqual(again.password, "p@ss:w/rd%")

    def test_bad_password_files(self):
        with self.assertRaises(ConfigError) as cm:
            cfg(LESTO_DB_PASSWORD_FILE=str(self.tmp / "missing"))
        self.assertIn("cannot read", str(cm.exception))
        with self.assertRaises(ConfigError):
            cfg(LESTO_DB_PASSWORD_FILE=self.secret_file("\n"))
        self.assertEqual(cfg(LESTO_DB_TYPE="postgresql", LESTO_DB_NAME="x",
                             LESTO_DB_PASSWORD_FILE=self.secret_file("a b \r\n")).password, "a b ")

    def test_a_password_option_is_refused(self):
        with self.assertRaises(ConfigError) as cm:
            cfg(LESTO_DATABASE_URL="postgresql://u@h/x?password=hunter22")
        self.assertNotIn("hunter22", str(cm.exception))

    def test_sqlite_ignores_a_password_with_a_warning(self):
        c = cfg(LESTO_DB_PASSWORD="hunter22")
        self.assertEqual((c.type, len(c.warnings)), ("sqlite", 1))
        self.assertIn("ignored", c.warnings[0])
        self.assertNotIn("hunter22", c.warnings[0])

    def test_errors_never_quote_the_url(self):
        pw = canary()
        for url in (f"postgresql://u:{pw}@h:notaport/x", f"postgresql://u:{pw}@h/x#frag", f"postgresql://u:{pw}@h",
                    f"foo://u:{pw}@h/x", f"postgresql://u:{pw}@[::1/x", f"postgresql://u:{pw}@h/x?a"):
            with self.subTest(url), self.assertRaises(ConfigError) as cm:
                cfg(LESTO_DATABASE_URL=url)
            self.assertNotIn(pw, str(cm.exception))

    def test_repr_and_describe_hide_the_password(self):
        pw = canary()
        c = cfg(LESTO_DATABASE_URL=f"postgresql://app:{pw}@db.example.com/x")
        for text in (repr(c), str(c), c.describe()):
            self.assertNotIn(pw, text)
        self.assertIn("app:***@db.example.com", c.describe())
        self.assertIn(pw, c.sqlalchemy_url(), "only the engine gets it")


class Redaction(unittest.TestCase):
    def test_redact_dsn(self):
        for raw, want in (
                ("postgresql://app:s3cret@db/x", "postgresql://app:***@db/x"),
                ("url=postgresql+psycopg://app:p%40ss@db:5432/x?sslmode=require",
                 "url=postgresql+psycopg://app:***@db:5432/x?sslmode=require"),
                ("two: mysql://a:b@h/x and postgres://c:d@e/y", "two: mysql://a:***@h/x and postgres://c:***@e/y"),
                ("host=db password=hunter22 user=app", "host=db password=*** user=app"),
                ("LESTO_DB_PASSWORD=hunter22", "LESTO_DB_PASSWORD=***"),
                ("postgresql://app@db/x", "postgresql://app@db/x"),
                ("running at http://127.0.0.1:7777  (db: /x/lesto.db)", "running at http://127.0.0.1:7777  (db: /x/lesto.db)"),
                ("", "")):
            with self.subTest(raw):
                self.assertEqual(redact_dsn(raw), want)

    def test_scrubber_masks_every_known_form(self):
        pw = canary() + "@:/"
        url = "postgresql://app:" + quote(pw, safe="") + "@db/x"
        secrets_ = dbconfig.known_secrets(getter(LESTO_DATABASE_URL=url, LESTO_DB_PASSWORD="other-secret"))
        scrub = dbconfig.scrubber(secrets_)
        for text in (pw, quote(pw, safe=""), f"connect failed for {url}", "password other-secret rejected"):
            with self.subTest(text):
                out = scrub(text)
                self.assertNotIn(pw, out)
                self.assertNotIn(quote(pw, safe=""), out)
                self.assertNotIn("other-secret", out)
        self.assertEqual(dbconfig.secret_forms("abc"), (), "too short to scrub safely")

    def test_config_env_warning(self):
        tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-cfg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        f = tmp / "config.env"
        f.write_text("LESTO_MIRROR_DIR=/x\n")
        f.chmod(0o644)
        self.assertIsNone(dbconfig.config_env_warning(f), "no password: nothing to warn about (the live board)")
        for line in ("LESTO_DB_PASSWORD=hunter22", "BATON_DB_PASSWORD='hunter22'",
                     "LESTO_DATABASE_URL=postgresql://app:hunter22@db/x"):
            with self.subTest(line):
                f.write_text(f"# settings\n{line}\n")
                f.chmod(0o644)
                w = dbconfig.config_env_warning(f)
                self.assertIn("chmod 600", w)
                self.assertIn("644", w)
                self.assertNotIn("hunter22", w)
                f.chmod(0o600)
                self.assertIsNone(dbconfig.config_env_warning(f))
        f.write_text("LESTO_DATABASE_URL=postgresql://app@db/x\n# LESTO_DB_PASSWORD=old\n")
        f.chmod(0o640)
        self.assertIsNone(dbconfig.config_env_warning(f))
        self.assertIsNone(dbconfig.config_env_warning(tmp / "missing.env"))


class Engines(unittest.TestCase):
    def test_factory(self):
        from lesto.storage import engine as engines
        from lesto.storage.store import Store
        tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-cfg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        store = Store.from_config(resolve(getter(), tmp))
        self.addCleanup(store.engine.dispose)
        self.assertTrue(store.engine.hide_parameters)
        self.assertEqual(store.engine.url.database, str(tmp / "lesto.db"))
        self.assertEqual(store.ping()["reachable"], True)
        with self.assertRaises(ConfigError) as cm:
            engines.make_engine(cfg(LESTO_DATABASE_URL="mysql://u@db/x"))
        self.assertIn("not implemented yet", str(cm.exception))

    def test_postgres_factory(self):
        """TKT-121: a plain postgresql:// (or postgres://) URL becomes postgresql+psycopg, on a bounded QueuePool
        with pre-ping and recycle; nothing is opened."""
        try:
            import psycopg  # noqa: F401
        except ImportError:
            self.skipTest("the PostgreSQL driver is not installed (bin/setup --postgres)")
        from sqlalchemy.pool import QueuePool

        from lesto.storage import engine as engines
        for url in ("postgresql://u:pw@db.example.com:6543/x?sslmode=verify-full", "postgres://u:pw@db.example.com:6543/x"):
            with self.subTest(url=url):
                config = cfg(LESTO_DATABASE_URL=url, LESTO_DB_POOL_SIZE="3", LESTO_DB_POOL_TIMEOUT="1.5",
                             LESTO_DB_POOL_RECYCLE="60")
                engine = engines.make_engine(config)
                self.addCleanup(engine.dispose)
                self.assertEqual(engine.url.drivername, "postgresql+psycopg")
                self.assertEqual((engine.url.host, engine.url.port, engine.url.database, engine.url.password),
                                 ("db.example.com", 6543, "x", "pw"))
                self.assertIsInstance(engine.pool, QueuePool)
                self.assertEqual((engine.pool.size(), engine.pool._max_overflow, engine.pool._timeout,
                                  engine.pool._recycle, engine.pool._pre_ping), (3, 0, 1.5, 60, True))
                self.assertTrue(engine.hide_parameters)
                self.assertEqual(engine.pool.checkedout(), 0)
                self.assertEqual(engine.lesto_connect_args["application_name"], "lesto")
        self.assertEqual(dict(engine.url.query), {"sslmode": "require"}, "TLS by default for a non-local host")

    def test_pool_settings_are_checked(self):
        for key, value in (("LESTO_DB_POOL_SIZE", "0"), ("LESTO_DB_POOL_SIZE", "ten"),
                           ("LESTO_DB_POOL_TIMEOUT", "-1"), ("LESTO_DB_POOL_RECYCLE", "x")):
            with self.subTest(key=key, value=value), self.assertRaises(ConfigError) as cm:
                cfg(LESTO_DATABASE_URL="postgresql://u@localhost/x", **{key: value})
            self.assertIn(key, str(cm.exception))
        defaults = cfg(LESTO_DATABASE_URL="postgresql://u@localhost/x")
        self.assertEqual((defaults.pool_size, defaults.pool_timeout, defaults.pool_recycle), (10, 5.0, 1800))


class DataDirSplit(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-cfg-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_data_dir_holds_config_logs_and_snapshots_wherever_the_db_is(self):
        data, elsewhere = self.tmp / "data", self.tmp / "dbs"
        data.mkdir()
        (data / "config.env").write_text("LESTO_STUCK_DAYS=9\n")
        (elsewhere).mkdir()
        (elsewhere / "config.env").write_text("LESTO_STUCK_DAYS=1\n")
        mod = load_server_module(self.tmp, LESTO_DATA_DIR=data, LESTO_DB=elsewhere / "board.db")
        self.assertEqual(mod.DATA_DIR, data.resolve())
        self.assertEqual(mod.DB_PATH, elsewhere / "board.db")
        self.assertEqual(mod.STUCK_DAYS, 9.0, "config.env comes from the data dir, not the DB's folder")
        self.assertEqual(mod.BACKUP_DIR, data.resolve() / "backups")
        self.assertEqual(mod.LOG_FILE, data.resolve() / "logs" / "server.log")
        self.assertEqual(mod.CONFIG_PROBLEM, None)

    def test_without_a_data_dir_it_is_the_db_folder(self):
        """TKT-14's rule: an instance with its own LESTO_DB gets its own config.env."""
        d = self.tmp / "own"
        d.mkdir()
        (d / "config.env").write_text("LESTO_STUCK_DAYS=4\n")
        mod = load_server_module(self.tmp, LESTO_DB=d / "t.db", LESTO_DATA_DIR="")
        self.assertEqual((mod.DATA_DIR, mod.STUCK_DAYS, mod.BACKUP_DIR), (d, 4.0, d / "backups"))

    def test_a_database_url_in_config_env_is_used(self):
        data = self.tmp / "data"
        data.mkdir()
        (data / "config.env").write_text("LESTO_DATABASE_URL=sqlite:///nested/board.db\n")
        mod = load_server_module(data, LESTO_DATA_DIR=data, LESTO_DB="")
        self.assertEqual(mod.DB_PATH, data.resolve() / "nested" / "board.db")
        self.assertEqual(mod.BACKUP_DIR, data.resolve() / "backups")

    def test_the_live_board_resolves_as_before(self):
        """The live board sets nothing (no LESTO_DB, no LESTO_DATA_DIR) and keeps data/config.env with
        BATON_MIRROR_DIR and a relative LESTO_FACES_DIR, mode 644, no password. data/ itself is off limits to
        tests, so: the default resolves to ROOT/data/lesto.db and config.env there; and a copy of that layout in
        a temp data dir gives the same DB, backups, logs, mirror and faces paths, and no warning."""
        mod = load_server_module(self.tmp)
        with mock.patch.dict(os.environ, clean_env(), clear=True):
            self.assertEqual(mod.data_dir(), ROOT / "data")
            live = dbconfig.resolve(mod.env, mod.data_dir())
        self.assertEqual((live.type, live.path, live.source, live.warnings),
                         ("sqlite", ROOT / "data" / "lesto.db", "default", ()))
        self.assertEqual(live.describe(), str(ROOT / "data" / "lesto.db"), "the startup log line is unchanged")

        data = self.tmp / "data"
        data.mkdir()
        (data / "config.env").write_text(f"BATON_MIRROR_DIR={self.tmp / 'mirror'}\n\n# portraits\n"
                                         "LESTO_FACES_DIR=faces\n")
        (data / "config.env").chmod(0o644)
        mod = load_server_module(data, LESTO_DATA_DIR=data, LESTO_DB="")
        d = data.resolve()
        self.assertEqual((mod.DB_PATH, mod.BACKUP_DIR, mod.LOG_FILE, mod.INSTANCE_LOCK),
                         (d / "lesto.db", d / "backups", d / "logs" / "server.log", d / "lesto.lock"))
        self.assertEqual((mod.MIRROR_DIR, mod.FACES_DIR), (str(self.tmp / "mirror"), d / "faces"))
        self.assertEqual((mod.CONFIG_PROBLEM, mod.config_warnings()), (None, []))
        self.assertEqual(mod.STORE.engine.url.database, str(d / "lesto.db"))


def stub_driver(directory, importable):
    """A psycopg package on PYTHONPATH: one that imports, or one that raises ImportError (no libpq)."""
    pkg = Path(directory) / "psycopg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("" if importable else "raise ImportError('stub: libpq not found')\n")
    return str(directory)


class BeforeTheBind(unittest.TestCase):
    """A setting the server refuses exits 2 with one line, before the port is bound: the test holds the port, so
    a server that got as far as the bind would log "cannot listen" instead (and wait 60 s)."""

    def refused(self, extra_env, config_env=None):
        # SQLite's LESTO_DB as the base on every run: these are about settings refused before any database
        srv = Server(dialect="sqlite", extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0", **extra_env})
        self.addCleanup(srv.cleanup)
        if config_env:
            (srv.dir / "config.env").write_text(config_env)
        with bound_socket(srv.port):
            proc = srv.spawn()
            proc.wait(timeout=30)
        self.assertEqual(proc.returncode, 2, srv.log())
        log = srv.log()
        self.assertNotIn("cannot listen", log)
        self.assertNotIn("running at", log)
        self.assertFalse(srv.db.exists(), "nothing touched the database")
        lines = [ln for ln in log.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, log)
        return lines[0]

    def test_missing_driver(self):
        stub = tempfile.mkdtemp(prefix="lesto-stub-")
        self.addCleanup(shutil.rmtree, stub, True)
        line = self.refused({"LESTO_DB": "", "LESTO_DATABASE_URL": "postgresql://app@db.example.com/lesto",
                             "PYTHONPATH": stub_driver(stub, importable=False)})
        self.assertIn("pip install 'lesto[postgres]'", line)
        self.assertIn("PostgreSQL support needs the driver", line)

    def test_unusable_driver(self):
        """TKT-121: a psycopg that imports but isn't psycopg 3.1+ (here: no version at all) is refused the same
        way, before the bind, instead of failing later inside SQLAlchemy."""
        stub = tempfile.mkdtemp(prefix="lesto-stub-")
        self.addCleanup(shutil.rmtree, stub, True)
        line = self.refused({"LESTO_DB": "", "LESTO_DATABASE_URL": "postgresql://app@db.example.com/lesto",
                             "PYTHONPATH": stub_driver(stub, importable=True)})
        self.assertIn("PostgreSQL support needs the driver", line)
        self.assertIn("is not usable", line)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything: there is no unreadable file to make")
    def test_unreadable_driver_says_so(self):
        """TKT-334: pip run by root under umask 077 leaves a psycopg the service account cannot read. The line
        named the driver's version; it now carries the PermissionError and the command that mends it."""
        stub = tempfile.mkdtemp(prefix="lesto-stub-")
        self.addCleanup(shutil.rmtree, stub, True)
        init = Path(stub_driver(stub, importable=True)) / "psycopg" / "__init__.py"
        init.chmod(0o000)       # the folder can be entered, the file cannot be read: the import itself fails
        line = self.refused({"LESTO_DB": "", "LESTO_DATABASE_URL": "postgresql://app@db.example.com/lesto",
                             "PYTHONPATH": stub})
        self.assertIn("PostgreSQL support needs the driver", line)
        self.assertIn("the installed psycopg could not be read: PermissionError: [Errno 13] Permission denied", line)
        self.assertIn(str(init), line)
        self.assertIn("(was pip run by root with umask 077?). Fix: sudo chmod -R go+rX ", line)
        self.assertNotIn("Traceback", line)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything: there is no unreadable folder to make")
    def test_a_driver_folder_that_cannot_be_entered_says_so(self):
        """What the Linux test saw: psycopg/ is 0700 root, so Python imports it as an empty namespace package
        without any error, and the driver has "no version". (A real psycopg further down the search path would be
        found instead, so the server is started only where there is none.)"""
        stub = tempfile.mkdtemp(prefix="lesto-stub-")
        self.addCleanup(shutil.rmtree, stub, True)
        pkg = Path(stub_driver(stub, importable=True)) / "psycopg"
        pkg.chmod(0o000)
        self.addCleanup(pkg.chmod, 0o755)
        module = types.ModuleType("psycopg")
        module.__path__ = [str(pkg)]
        with mock.patch.dict(sys.modules, {"psycopg": module}), self.assertRaises(ConfigError) as cm:
            dbconfig.check_driver(dbconfig.DatabaseConfig(type="postgresql", source="test"))
        text = str(cm.exception)
        self.assertIn("the installed psycopg (unknown version) is not usable: PermissionError: [Errno 13] "
                      "Permission denied", text)
        self.assertIn(f"Fix: sudo chmod -R go+rX {sys.prefix}", text)
        self.assertEqual(len(text.splitlines()), 1)
        probe = subprocess.run([PYTHON, "-c", "import psycopg"], env=clean_env(), capture_output=True)
        if probe.returncode == 0:
            return      # this Python has the real driver: the namespace package would lose to it
        line = self.refused({"LESTO_DB": "", "LESTO_DATABASE_URL": "postgresql://app@db.example.com/lesto",
                             "PYTHONPATH": stub})
        self.assertIn("(unknown version) is not usable: PermissionError: [Errno 13] Permission denied", line)
        self.assertIn(str(pkg), line)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything: there is no unreadable folder to make")
    def test_a_missing_part_of_the_driver_is_passed_over_for_the_one_that_explains(self):
        stub = tempfile.mkdtemp(prefix="lesto-stub-")
        self.addCleanup(shutil.rmtree, stub, True)
        pkg = Path(stub_driver(stub, importable=True)) / "psycopg"
        pkg.chmod(0o000)
        self.addCleanup(pkg.chmod, 0o755)
        module = types.ModuleType("psycopg")
        module.__path__ = [os.path.join(stub, "no-such-part"), str(pkg)]
        self.assertIsInstance(dbconfig._why_no_version(module), PermissionError)
        module.__path__ = [os.path.join(stub, "no-such-part")]
        self.assertIsNone(dbconfig._why_no_version(module))

    def test_a_driver_without_a_version_for_another_reason_gets_no_guess(self):
        module = types.ModuleType("psycopg")
        module.__path__ = [tempfile.gettempdir() + "/no-such-lesto-folder"]
        with mock.patch.dict(sys.modules, {"psycopg": module}), self.assertRaises(ConfigError) as cm:
            dbconfig.check_driver(dbconfig.DatabaseConfig(type="postgresql", source="test"))
        self.assertTrue(str(cm.exception).endswith("the installed psycopg (unknown version) is not usable"))
        module.__version__ = "2.9.9"
        with mock.patch.dict(sys.modules, {"psycopg": module}), self.assertRaises(ConfigError) as cm:
            dbconfig.check_driver(dbconfig.DatabaseConfig(type="postgresql", source="test"))
        self.assertTrue(str(cm.exception).endswith("the installed psycopg (2.9.9) is not usable"))

    def test_conflicting_settings(self):
        line = self.refused({"LESTO_DB_HOST": "db.example.com"})
        self.assertIn("LESTO_DB and LESTO_DB_HOST are both set", line)
        line = self.refused({"LESTO_DB": ""}, config_env="LESTO_DATABASE_URL=mongodb://h/x\n")
        self.assertIn("unsupported scheme 'mongodb'", line)

    def test_lesto_db_refuses_too(self):
        env = Server(dialect="sqlite").env()  # refused before any database: no Postgres clone needed
        shutil.rmtree(env["LESTO_DATA_DIR"], ignore_errors=True)
        env.update({"LESTO_DB_TYPE": "mysql"})
        r = subprocess.run([PYTHON, "-m", "lesto", "db", "current"], cwd=ROOT, env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("refusing: database configuration", r.stderr)

    def exposed_secret(self):
        """A password file holding a canary, mode 0644 (what `umask 022` and a plain editor make)."""
        tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-secret-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        f = tmp / "db-password"
        pw = canary()
        f.write_text(pw + "\n")
        f.chmod(0o644)
        return f, pw

    def test_exposed_password_file(self):
        """TKT-194: a group/world-readable LESTO_DB_PASSWORD_FILE is refused before the bind with exit 2 (so
        systemd's RestartPreventExitStatus=2 stops the unit), for a PostgreSQL URL and for the default SQLite
        alike; the one log line names the file and the fix, never the password. `lesto db` refuses the same way,
        and runs once the file is 600: on SQLite (TKT-211: on a Postgres run, `Server()` would carry the run's
        URL, and the canary in the file wins over the URL's password, so the connection would fail)."""
        f, pw = self.exposed_secret()
        for extra in ({"LESTO_DB": "", "LESTO_DATABASE_URL": "postgresql://app@db.example.com/lesto"}, {}):
            with self.subTest(extra or "sqlite"):
                line = self.refused({**extra, "LESTO_DB_PASSWORD_FILE": str(f)})
                self.assertIn("database configuration: LESTO_DB_PASSWORD_FILE: ", line)
                self.assertIn(f"readable by group or others (mode 644); run: chmod 600 {f}", line)
                self.assertNotIn(pw, line)
        env = Server(dialect="sqlite").env()
        shutil.rmtree(env["LESTO_DATA_DIR"], ignore_errors=True)
        env["LESTO_DB_PASSWORD_FILE"] = str(f)
        r = subprocess.run([PYTHON, "-m", "lesto", "db", "current"], cwd=ROOT, env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f"chmod 600 {f}", r.stderr)
        self.assertNotIn(pw, r.stdout + r.stderr)
        f.chmod(0o600)
        r = subprocess.run([PYTHON, "-m", "lesto", "db", "current"], cwd=ROOT, env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(pw, r.stdout + r.stderr)


class Canary(unittest.TestCase):
    """ADR-0010 A.5: a random password, given every supported way, appears nowhere it could leak from."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-canary-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.canaries = []

    def new_canary(self, extra=""):
        c = canary() + extra
        self.canaries.append(c)
        return c

    def assertClean(self, text, where):
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        for c in self.canaries:
            for form in {c, quote(c, safe=""), quote(c)}:
                self.assertNotIn(form, text, f"the password leaked into {where}")

    def secret_file(self):
        f = self.tmp / "secret"  # outside the data dir, like a mounted Docker secret
        f.write_text(self.new_canary() + "\n")
        f.chmod(0o600)  # TKT-194
        return f

    def test_running_server(self):
        """SQLite with a password set three ways at once (file, env, config.env); it is ignored with a warning,
        and must not leak through anything the server writes or answers."""
        srv = Server(workdir=self.tmp / "data", mirror=True, dialect="sqlite",
                     extra_env={"LESTO_DB_PASSWORD_FILE": self.secret_file(),
                                "LESTO_DB_PASSWORD": self.new_canary()})
        self.addCleanup(srv.cleanup)
        srv.dir.mkdir(parents=True, exist_ok=True)
        config = srv.dir / "config.env"
        config.write_text(f"BATON_DB_PASSWORD={self.new_canary()}\n")
        config.chmod(0o644)
        srv.start()
        srv.ok("POST", "/api/projects", {"key": "CAN", "name": "canary"})
        srv.ok("POST", "/api/projects/CAN/tickets", {"title": "t", "description": "d"})

        health = srv.get("/api/health")
        self.assertEqual(health["database"]["type"], "sqlite")
        self.assertTrue(health["database"]["reachable"])
        self.assertEqual(set(health["database"]) - {"schema_reason"},
                         {"type", "reachable", "latency_ms", "schema", "schema_revision"},
                         "no host, user or database name in health")
        self.assertClean(str(health), "/api/health")
        # with a token (TKT-84): a real one sees health's details, a made-up one is 401; neither leaks the password
        import json
        import urllib.error
        import urllib.request
        token = srv.ok("POST", "/api/v1/tokens", {"name": "canary", "scope": "read"})["secret"]
        req = urllib.request.Request(srv.url + "/api/health", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertClean(r.read(), "/api/health with a token")
        req = urllib.request.Request(srv.url + "/api/health", headers={"Authorization": "Bearer lesto_test"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req, timeout=10)
        with caught.exception as e:
            self.assertEqual(e.code, 401)
            self.assertClean(e.read(), "a 401 body")
        self.assertClean(json.dumps(srv.get("/api/export")), "/api/export")
        self.assertClean(json.dumps(srv.ok("POST", "/api/backups")), "POST /api/backups")
        status, body = srv.request("GET", "/api/activity?limit=abc")  # an unexpected error
        self.assertEqual(status, 500)
        self.assertClean(json.dumps(body), "a 500 body")

        argv = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(srv.proc.pid)], capture_output=True,
                              text=True, timeout=30).stdout
        self.assertIn("server.py", argv)
        self.assertClean(argv, "the server's argv")

        for args in (["current"], ["history"], ["upgrade", "--sql"]):
            r = subprocess.run([PYTHON, "-m", "lesto", "db", *args], cwd=ROOT, env=srv.env(), capture_output=True,
                               text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertClean(r.stdout + r.stderr, f"lesto db {' '.join(args)}")

        # A real database error: the file is gone, so the next request's connection makes an empty one.
        for suffix in ("", "-wal", "-shm"):
            Path(f"{srv.db}{suffix}").unlink(missing_ok=True)
        status, body = srv.request("GET", "/api/projects")
        self.assertEqual((status, body["error"]), (500, "internal error"))
        self.assertClean(json.dumps(body), "a database error's body")
        log = srv.log()
        self.assertIn("OperationalError", log)
        srv.stop()

        log = srv.log()
        self.assertIn("SQLite takes none; it is ignored", log)
        self.assertIn("holds a database password and is readable by group or others (mode 644)", log)
        files = [f for f in srv.dir.rglob("*") if f.is_file() and f != config]
        self.assertTrue(any(f.suffix == ".json" for f in files), "the mirror's JSON export was written")
        self.assertTrue(any(f.name.startswith("lesto-") and f.suffix == ".db" for f in files))
        for f in files:
            self.assertClean(f.read_bytes(), f"{f.relative_to(srv.dir)}")

    def test_every_log_line_is_scrubbed(self):
        """server.log() masks the password even where some future line would quote it, e.g. a driver's error."""
        pw = self.new_canary()
        mod = load_server_module(self.tmp, LESTO_DB_PASSWORD=pw)
        line = mod._scrub(f"connection to postgresql://app:{quote(pw, safe='')}@db failed: password {pw} wrong")
        self.assertClean(line, "a log line")
        self.assertIn("postgresql://app:***@db", line)

    def test_refused_postgres_settings(self):
        """The password in the URL (with a percent-encoded @ and :), in LESTO_DB_PASSWORD, in the file and in
        config.env, on a server that refuses to start (no driver, and an unusable one) and on `lesto db`."""
        stubs = {}
        for importable in (False, True):
            stubs[importable] = stub_driver(self.tmp / f"stub-{importable}", importable)
        url_pw = self.new_canary("@:x")
        url = "postgresql://app:" + quote(url_pw, safe="") + "@db.example.com:5432/lesto"
        ways = {"url": ({"LESTO_DATABASE_URL": url}, None),
                "env": ({"LESTO_DATABASE_URL": "postgresql://app@db.example.com/lesto",
                         "LESTO_DB_PASSWORD": self.new_canary()}, None),
                "file": ({"LESTO_DB_TYPE": "postgresql", "LESTO_DB_HOST": "db.example.com", "LESTO_DB_NAME": "x",
                          "LESTO_DB_PASSWORD_FILE": str(self.secret_file())}, None),
                "config.env": ({}, f"LESTO_DATABASE_URL=postgresql://app@db.example.com/lesto\n"
                                   f"LESTO_DB_PASSWORD={self.new_canary()}\n"),
                "bad url": ({"LESTO_DATABASE_URL": f"postgresql://app:{self.new_canary()}@db.example.com:99999/x"},
                            None)}
        for way, (extra, config_env) in ways.items():
            for importable, stub in stubs.items():
                with self.subTest(way=way, driver=importable):
                    srv = Server(workdir=self.tmp / f"{way}-{importable}".replace(" ", "-"),
                                 extra_env={"LESTO_FAILURE_BACKOFF_SECONDS": "0", "LESTO_DB": "",
                                            "PYTHONPATH": stub, **extra})
                    srv.dir.mkdir(parents=True, exist_ok=True)
                    if config_env:
                        (srv.dir / "config.env").write_text(config_env)
                        (srv.dir / "config.env").chmod(0o600)
                    proc = srv.spawn()
                    self.assertEqual(proc.wait(timeout=30), 2, srv.log())
                    self.assertIn("database configuration:", srv.log())
                    self.assertClean(srv.log(), "the refusal in server.log")
                    r = subprocess.run([PYTHON, "-m", "lesto", "db", "current"], cwd=ROOT, env=srv.env(),
                                       capture_output=True, text=True, timeout=60)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertClean(r.stdout + r.stderr, "lesto db current")


if __name__ == "__main__":
    unittest.main()
