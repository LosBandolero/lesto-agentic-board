"""The migration runner: steps 5 to 8 of the startup order in ADR-0010 §4, and the engine of `lesto db`.

    state = ensure_schema(db_path, auto_migrate=True, snapshot=take_premigrate_snapshot, log=log,
                          lock_path=data_dir / "lesto.migrate.lock")

1. Look at the database without Alembic (a read-only stdlib connection):
   - no tables: empty, built by `upgrade head` (0001 creates today's schema)
   - `projects` but no `alembic_version`: a pre-Alembic database. baseline.legacy_prepare() (today's whole
     init_db body, frozen) runs in one BEGIN IMMEDIATE transaction, then verify.verify_baseline(). A refusal
     rolls the pre-step back and the state is "unknown"; otherwise it commits and 0001_baseline is stamped.
   - `alembic_version`: its revision
2. revision == schema.HEAD_REVISION: "current", and Alembic is never imported (the normal start).
3. Otherwise Alembic decides: a revision this code doesn't know is "newer" (never downgraded); with
   auto_migrate off, "pending".
4. Pre-flight: free disk >= 3x the database, and each pending revision's optional `preflight(conn)` hook
   (a read-only sqlite3 connection on the database as it is now; returns problem lines). Any problem:
   "blocked", nothing written.
5. snapshot(from_revision): the caller's pre-migrate snapshot (not for an empty database).
6. `upgrade head` through Alembic (env.py: same PRAGMAs as the server, BEGIN IMMEDIATE, one transaction per
   revision). A failure raises MigrationFailed; the failed revision has rolled back, so the data is intact
   at the previous revision. The runner never restores anything.

Everything runs under an exclusive flock on lock_path (when given), so `lesto db upgrade` and a starting
server never migrate the same file at once. Every sqlite3 connection is closed (TKT-4).
"""
import contextlib
import fcntl
import io
import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import baseline, schema, verify

SQLITE_MIN = (3, 35, 0)  # RETURNING and row values (ADR-0010 §4 step 1)
STATES = ("current", "pending", "newer", "blocked", "unknown")
DISK_FACTOR = 3  # free space needed: the database, its WAL during a rebuild, and the pre-migrate snapshot


class MigrationFailed(RuntimeError):
    def __init__(self, from_revision, cause):
        super().__init__(f"upgrade from {from_revision or 'an empty database'} failed: "
                         f"{type(cause).__name__}: {cause}")
        self.from_revision = from_revision
        self.cause = cause


@dataclass
class SchemaState:
    state: str              # one of STATES
    revision: str = None    # the database's Alembic revision (None: empty or not stamped)
    head: str = None        # the code's head revision
    reason: str = ""        # one line for the log and for health's schema_reason
    created: bool = False   # this run built the database from empty

    @property
    def serving(self):
        return self.state == "current"

    def health(self):
        out = {"type": "sqlite", "schema": self.state, "schema_revision": self.revision}
        if self.reason and not self.serving:
            out["schema_reason"] = self.reason
        return out


def sqlite_ok(version=None):
    return tuple(int(x) for x in (version or sqlite3.sqlite_version).split(".")[:3]) >= SQLITE_MIN


def sqlite_url(path):
    return f"sqlite:///{Path(path)}"


def _ro(path):
    return contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10))


def inspect_sqlite(path):
    """(kind, revision) without Alembic. kind: empty | legacy | alembic | foreign | multiple."""
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        return "empty", None
    with _ro(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "alembic_version" in tables:
            revs = [r[0] for r in conn.execute("SELECT version_num FROM alembic_version")]
            if len(revs) > 1:
                return "multiple", ",".join(sorted(revs))
            return "alembic", (revs[0] if revs else None)
    if not tables:
        return "empty", None
    return ("legacy" if "projects" in tables else "foreign"), None


# Test seam (ADR-0010 A.1 "failing revision"): extra revision files from another directory, honoured only
# while LESTO_TEST_SEAMS=1 is set too. Never set in production, and never shipped with revisions in it.
EXTRA_VERSIONS_VAR = "LESTO_TEST_EXTRA_VERSIONS"
TEST_SEAMS_VAR = "LESTO_TEST_SEAMS"


def extra_versions():
    """The test-only extra versions directory, or None (the normal case)."""
    path = os.environ.get(EXTRA_VERSIONS_VAR, "").strip()
    return path if path and os.environ.get(TEST_SEAMS_VAR) == "1" else None


def head_revision():
    """schema.HEAD_REVISION, the constant a test keeps equal to the script directory's single head. Only the
    test seam (extra revisions) makes the head something else, and only then is Alembic asked."""
    if not extra_versions():
        return schema.HEAD_REVISION
    return _script_directory().get_current_head()


def _script_directory():
    from .migrations.config import script_directory
    return script_directory()


def _config(path, stdout=None, log=None):
    from .migrations.config import make_config
    cfg = make_config(url=sqlite_url(path), stdout=stdout or io.StringIO())
    if log is not None:
        cfg.attributes["log"] = log  # revisions log their progress per table through it (0002)
    return cfg


@contextlib.contextmanager
def migration_lock(lock_path):
    """Exclusive, blocking flock for the duration of a migration run. None: no lock."""
    if lock_path is None:
        yield
        return
    Path(lock_path).parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def prepare_legacy(path):
    """legacy_prepare + verify_baseline in one BEGIN IMMEDIATE transaction; committed only if verified."""
    # No journal_mode change here: that would rewrite the file of a database we may refuse. FULL makes the commit
    # durable in either journal mode, and the stamp that follows (Alembic's engine) switches to WAL.
    with contextlib.closing(sqlite3.connect(path, timeout=10, isolation_level=None)) as conn:
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            baseline.legacy_prepare(conn.execute)
            result = verify.verify_baseline(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT" if result.ok else "ROLLBACK")
    return result


def stamp(path, revision):
    from alembic import command
    command.stamp(_config(path), revision)


def upgrade(path, target="head", log=None):
    from alembic import command
    command.upgrade(_config(path, log=log), target)


def known_revision(revision):
    from alembic.script.revision import ResolutionError
    from alembic.util import CommandError
    try:
        return _script_directory().get_revision(revision) is not None
    except (ResolutionError, CommandError):
        return False


def pending_scripts(from_revision, head):
    """The revisions an upgrade would run, oldest first."""
    sd = _script_directory()
    return list(reversed(list(sd.iterate_revisions(head, from_revision or "base"))))


def preflight(path, scripts):
    """Problem lines; empty means the upgrade may run. Never writes."""
    path = Path(path)
    problems = []
    size = sum(f.stat().st_size for f in (path, Path(f"{path}-wal")) if f.exists())
    free = shutil.disk_usage(path.parent).free
    if free < DISK_FACTOR * size:
        problems.append(f"free disk {free // 2**20} MB is below {DISK_FACTOR}x the database "
                        f"({size // 2**20} MB)")
    hooks = [(s.revision, getattr(s.module, "preflight", None)) for s in scripts]
    hooks = [(rev, fn) for rev, fn in hooks if fn]
    if hooks:
        with _ro(path) as conn:
            for rev, fn in hooks:
                problems += [f"{rev}: {p}" for p in (fn(conn) or ())]
    return problems


def ensure_schema(path, *, auto_migrate=True, snapshot=None, log=print, lock_path=None):
    """Bring the database to head if allowed and safe; returns a SchemaState. Raises MigrationFailed."""
    with migration_lock(lock_path):
        return _ensure(Path(path), auto_migrate, snapshot, log)


def _ensure(path, auto_migrate, snapshot, log):
    head = head_revision()
    kind, rev = inspect_sqlite(path)
    if kind == "foreign":
        return SchemaState("unknown", None, head, "not a Lesto database (it has tables but no projects table)")
    if kind == "multiple":
        return SchemaState("unknown", rev, head, f"alembic_version has several rows ({rev}); history is linear")
    if kind == "legacy":
        result = prepare_legacy(path)
        for w in result.warnings:
            log(f"baseline: {w}")
        if not result.ok:
            log(f"baseline verification refused the database: {result.summary()}")
            return SchemaState("unknown", None, head, result.summary())
        stamp(path, baseline.REVISION)
        rev = baseline.REVISION
        log(f"pre-Alembic database verified and stamped {rev} ({result.summary()})")
    if rev == head:
        return SchemaState("current", rev, head)
    # From here on Alembic is imported: a start with something to do.
    if rev is not None and not known_revision(rev):
        return SchemaState("newer", rev, head, f"database revision {rev} is newer than this code (head {head});"
                                               " upgrade Lesto, or restore a snapshot")
    if not auto_migrate:
        return SchemaState("pending", rev, head, f"revisions pending from {rev or 'empty'} to {head}; "
                                                 "run `lesto db upgrade` (LESTO_AUTO_MIGRATE=0)")
    if rev is not None:
        scripts = pending_scripts(rev, head)
        problems = preflight(path, scripts)
        if problems:
            reason = "pre-flight refused the upgrade: " + "; ".join(problems)
            log(reason)
            return SchemaState("blocked", rev, head, reason)
        if snapshot:
            snapshot(rev)
        log(f"migrating the database from {rev} to {head}: "
            + ", ".join(s.revision for s in scripts))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
    try:
        upgrade(path, head, log=log)
    except Exception as e:  # noqa: BLE001 -- the failed revision rolled back; the caller decides what's next
        raise MigrationFailed(rev, e) from e
    kind, now = inspect_sqlite(path)
    if now != head:
        raise MigrationFailed(rev, RuntimeError(f"database is at {now} after the upgrade, expected {head}"))
    if rev is not None:
        log(f"database migrated to {head}")
    return SchemaState("current", head, head, created=rev is None)


# ---------------------------------------------------------------- PostgreSQL (TKT-121; ADR-0010 §4, §6)
#
# The same steps on a server database, through the server's engine (its begin hook makes every inspection a
# REPEATABLE READ, READ ONLY transaction) and Alembic's own NullPool engine for the upgrade, which env.py runs
# under the session-level migrate lock (pg.lock_keys(conn)["migrate"]). No file, no flock, no disk pre-flight:
# the database is the operator's. Revision pre-flights are each script's preflight_postgres(conn) (read-only;
# 0003: pg_trgm), run for an empty database too, so a missing extension is "blocked", not a failed upgrade. The
# pre-migrate snapshot is the caller's JSON export (§4 step 7). Nothing is ever restored.

def inspect_postgres(engine):
    """(kind, revision) of a PostgreSQL database: empty | alembic | foreign | multiple, as inspect_sqlite."""
    from sqlalchemy import column, inspect, select, table

    with engine.connect() as conn:
        tables = set(inspect(conn).get_table_names())
        if "alembic_version" in tables:
            revs = [r[0] for r in conn.execute(select(table("alembic_version", column("version_num")).c.version_num))]
            if len(revs) > 1:
                return "multiple", ",".join(sorted(revs))
            return "alembic", (revs[0] if revs else None)
    if not tables:
        return "empty", None
    return "foreign", None


def postgres_preflight(engine, scripts):
    """Problem lines from the pending revisions' preflight_postgres(conn) hooks; read-only."""
    hooks = [(s.revision, getattr(s.module, "preflight_postgres", None)) for s in scripts]
    hooks = [(rev, fn) for rev, fn in hooks if fn]
    problems = []
    if hooks:
        with engine.connect() as conn:
            for rev, fn in hooks:
                problems += [f"{rev}: {p}" for p in (fn(conn) or ())]
    return problems


def upgrade_url(url, target="head", log=None):
    """`alembic upgrade` on a database URL (any dialect; env.py takes Postgres's migrate lock)."""
    from alembic import command

    from .migrations.config import make_config
    cfg = make_config(url=url, stdout=io.StringIO())
    if log is not None:
        cfg.attributes["log"] = log
    command.upgrade(cfg, target)


def ensure_schema_postgres(engine, url, *, auto_migrate=True, snapshot=None, log=print):
    """Bring a PostgreSQL database to head if allowed and safe; returns a SchemaState. Raises MigrationFailed.
    `url` is the SQLAlchemy URL as a string, password included (for Alembic's engine only)."""
    head = head_revision()
    kind, rev = inspect_postgres(engine)
    if kind == "foreign":
        return SchemaState("unknown", None, head, "not a Lesto database (it has tables but no alembic_version)")
    if kind == "multiple":
        return SchemaState("unknown", rev, head, f"alembic_version has several rows ({rev}); history is linear")
    if rev == head:
        return SchemaState("current", rev, head)
    if rev is not None and not known_revision(rev):
        return SchemaState("newer", rev, head, f"database revision {rev} is newer than this code (head {head});"
                                               " upgrade Lesto, or restore the database")
    if not auto_migrate:
        return SchemaState("pending", rev, head, f"revisions pending from {rev or 'empty'} to {head}; "
                                                 "run `lesto db upgrade` (LESTO_AUTO_MIGRATE=0)")
    scripts = pending_scripts(rev, head)
    problems = postgres_preflight(engine, scripts)
    if problems:
        reason = "pre-flight refused the upgrade: " + "; ".join(problems)
        log(reason)
        return SchemaState("blocked", rev, head, reason)
    if rev is not None:
        if snapshot:
            snapshot(rev)
        log(f"migrating the database from {rev} to {head}: " + ", ".join(s.revision for s in scripts))
    try:
        upgrade_url(url, head, log=log)
    except Exception as e:  # noqa: BLE001 -- each revision is its own transaction: the failed one rolled back
        raise MigrationFailed(rev, e) from e
    _kind, now = inspect_postgres(engine)
    if now != head:
        raise MigrationFailed(rev, RuntimeError(f"database is at {now} after the upgrade, expected {head}"))
    log(f"database migrated to {head}" if rev is not None else f"database created at {head}")
    return SchemaState("current", head, head, created=rev is None)
