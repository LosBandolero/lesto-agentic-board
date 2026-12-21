"""`lesto db copy --from <url|path> --to <url|path>`: move an instance between backends, verified (TKT-124,
ADR-0010 §9). SQLite -> PostgreSQL is the move; PostgreSQL -> SQLite is the way back; SQLite -> SQLite works too.

An offline tool. The order of a copy:

1. Refusals (exit 2), before anything is written:
   - a server holds the source or the target: the SQLite instance lock (flock on <dir>/lesto.lock, which the
     server takes right after its bind) or the PostgreSQL lease (pg_try_advisory_lock on the lease key). The copy
     keeps holding them until it ends, so no server can start on either side meanwhile
   - the source is not at this code's head (a pre-Alembic file, pending revisions, or a newer database): run
     `lesto db upgrade` on it first; the copy never upgrades a source
   - the target is not empty. Empty means: SQLite, no file (or a file without tables); PostgreSQL, no tables in
     the schema, or exactly what a migration to head leaves (the built-in Default workflow and nothing else), so
     a rerun after an interrupted copy is accepted
   - source and target are the same database
2. The target schema is built with Alembic, `upgrade head`, so alembic_version ends up equal on both sides.
   A SQLite target is built in a temporary file next to the target path and renamed into place only after the
   verification, so the target path never holds a half-copied file.
3. The copy: one source read transaction (a consistent snapshot: SQLite deferred BEGIN on a read-only open,
   PostgreSQL REPEATABLE READ READ ONLY) and **one** target write transaction (SQLite BEGIN IMMEDIATE; PostgreSQL
   READ COMMITTED plus the write lock). Inside it: the migration's seed rows are deleted, every table of
   schema.metadata is copied in dependency order with its ids (a self-reference such as tickets.parent_id is
   filled in a second pass), every identity sequence on PostgreSQL is set so the next id is MAX(id)+1, and the
   target is verified (step 4) before COMMIT. Idempotency rows (ADR-0009 A.3) are dropped explicitly.
4. Verification: per table, the row count and a SHA-256 over a dialect-neutral canonical encoding of every row
   (canonical_row): rows in primary-key order (code point order for text keys), timestamps as fixed-width UTC
   microsecond text with a Z, booleans true/false, JSON with sorted keys, NULL distinct from "". The source side
   is hashed from the rows as they are read, the target side by reading the target back. Any difference rolls
   the whole copy back. After COMMIT the target is read once more from a new connection.
5. The epoch (ADR-0009 A.4, revision 0004): rotated on the target inside the copy transaction, after the
   verification and before COMMIT, so an event cursor from the source gets 410 on the target and the poller
   resyncs. meta's other rows (instance_id, revision) are kept: it is the same instance on another backend. The
   events keep their seqs, and the identity continues after MAX(seq) (E3).

Failure leaves the target empty: the data transaction rolls back; a SQLite target's temporary file is removed; a
PostgreSQL target that was empty has the schema this run created dropped again (a hard kill leaves the schema
with no data, which a rerun accepts). Secrets: the engines use hide_parameters, every line printed goes through
dbconfig's scrubber, and a password is best given with --from-password-file / --to-password-file rather than in a
URL on the command line (which `ps` shows).
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import signal
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from sqlalchemy import JSON, Column, Float, Integer, MetaData, String, Table, bindparam, delete, func, insert, \
    inspect, literal, select, true, update

from . import dbconfig, engine as engines, pgserver, runner, schema
from .repos._base import code_point_order
from .store import SYSTEM, Store

# ADR-0010 §9: idempotency rows are dropped, not copied (they expire within 24 h). Named here before ADR-0009's
# table lands, so the rule can't be forgotten when it does.
SKIP_TABLES = frozenset({"idempotency", "idempotency_keys"})
# ADR-0009 A.4: once these exist, a copy must write a new epoch on the target (pollers get 410 and resync).
EPOCH_TABLES = frozenset({"events", "meta"})
EPOCH_ROTATION_WIRED = True  # rotate_epoch() below (TKT-139)
RETIRED_KEYS_TABLE = "retired_project_keys"  # Nora's ADR-0009 acceptance: kept through a copy (ADR-0010 §9)
BATCH = 1000
TIMESTAMP_TEXT = "%Y-%m-%dT%H:%M:%S.%fZ"  # fixed width, microseconds, UTC

# Test seam (like the runner's): LESTO_TEST_COPY_FAULT=<table>:raise|kill|corrupt acts right after that table's rows
# are inserted, inside the copy transaction. Honoured only with LESTO_TEST_SEAMS=1; never set in production.
FAULT_VAR = "LESTO_TEST_COPY_FAULT"

EXIT_OK, EXIT_FAILED, EXIT_REFUSED = 0, 1, 2


class Refused(RuntimeError):
    """The copy will not start (exit 2). Nothing was written."""


class CopyFailed(RuntimeError):
    """The copy started and failed (exit 1). The target was left empty."""


# ---------------------------------------------------------------- canonical encoding and checksums

def _canonical(value, column):
    """One value in the dialect-neutral encoding (ADR-0010 §9 step 6)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError(f"{column.table.name}.{column.name}: a timestamp without a time zone")
        return value.astimezone(timezone.utc).strftime(TIMESTAMP_TEXT)
    if isinstance(column.type, JSON):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if isinstance(value, bool):
        return value
    if isinstance(column.type, Float) or isinstance(value, float):
        return repr(float(value))
    if isinstance(value, (int, Decimal)):
        return int(value)
    return str(value)


def canonical_row(table, row):
    """A row (a mapping) as one line of canonical JSON: its columns in schema order."""
    return json.dumps([_canonical(row[c.name], c) for c in table.columns], ensure_ascii=False,
                      separators=(",", ":")) + "\n"


def _ordered(table):
    """select(table) in primary-key order, text keys in code point order on every dialect."""
    keys = [code_point_order(c) if isinstance(c.type, String) else c for c in table.primary_key.columns]
    return select(table).order_by(*keys)


class Digest:
    def __init__(self):
        self.rows = 0
        self._h = hashlib.sha256()

    def add(self, table, row):
        self.rows += 1
        self._h.update(canonical_row(table, row).encode("utf-8", "surrogatepass"))

    @property
    def hex(self):
        return self._h.hexdigest()


def _stream(conn, stmt):
    for part in conn.execute(stmt.execution_options(yield_per=BATCH)).mappings().partitions(BATCH):
        yield part


def table_digest(conn, table):
    d = Digest()
    for part in _stream(conn, _ordered(table)):
        for row in part:
            d.add(table, row)
    return d


def copied_tables(meta=None):
    """The tables a copy moves, parents before children."""
    return [t for t in (meta or schema.metadata).sorted_tables if t.name not in SKIP_TABLES]


def checksums(conn, meta=None):
    """{table: (rows, sha256)} of every copied table on an open connection (also for tests)."""
    return {t.name: (d.rows, d.hex) for t in copied_tables(meta) for d in [table_digest(conn, t)]}


# ---------------------------------------------------------------- endpoints

@dataclass
class Endpoint:
    role: str                      # "source" or "target"
    config: dbconfig.DatabaseConfig
    engine: object = None
    lock: object = None            # SQLite: the open lesto.lock file; PostgreSQL: the pgserver.Lease
    work_path: Path = None         # SQLite target: the temporary file being built
    created_schema: bool = False   # PostgreSQL target: this run created the tables (drop them on failure)
    notes: list = field(default_factory=list)

    @property
    def is_sqlite(self):
        return self.config.is_sqlite

    @property
    def label(self):
        return f"sqlite:///{self.config.path}" if self.is_sqlite else dbconfig.redact_dsn(self.config.sqlalchemy_url())

    def identity(self):
        if self.is_sqlite:
            return ("sqlite", str(Path(self.config.path).resolve()))
        return ("postgresql", self.config.host, self.config.port, self.config.name, self.config.options.get("host"))


def parse_endpoint(role, raw, password_file=None, cwd=None):
    """A --from/--to value (a URL, or a path to a SQLite file) as a DatabaseConfig. Raises Refused (one line, never
    the URL itself)."""
    raw = (raw or "").strip()
    if not raw:
        raise Refused(f"--{'from' if role == 'source' else 'to'} is empty")
    base = Path(cwd or os.getcwd())
    settings = {"DATABASE_URL": raw} if "://" in raw else {"DB": str((base / Path(raw).expanduser()).resolve())}
    if password_file:
        settings["DB_PASSWORD_FILE"] = password_file
    try:
        config = dbconfig.resolve(settings.get, base)
        dbconfig.check_driver(config)
    except dbconfig.ConfigError as e:
        raise Refused(f"{role}: {e}") from None
    if config.is_sqlite:
        config = dbconfig.DatabaseConfig(type="sqlite", source=config.source, path=Path(config.path).resolve())
    return config


def _flock(path):
    """The SQLite instance lock of the directory holding `path` (server.take_instance_lock's file), non-blocking.
    The open file, or None if a server holds it."""
    lock = Path(path).resolve().parent / "lesto.lock"   # the real folder, as server.LOCK_DIR (TKT-113)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock, "a")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _pg_engine(config):
    engine = engines.postgres_engine(engines.postgres_url(config), pool_size=2, pool_timeout=30,
                                     connect_args=engines.postgres_connect_args(config.query),
                                     lock_timeout_ms=engines.busy_timeout_ms())
    return engine


def _pg_url_string(config):
    return engines.postgres_url(config).render_as_string(hide_password=False)


def _sidecars(path):
    return [Path(f"{path}{s}") for s in ("-wal", "-shm", "-journal")]


def _remove_sqlite(path):
    for p in [Path(path), *_sidecars(path)]:
        with contextlib.suppress(FileNotFoundError):
            p.unlink()


# ---------------------------------------------------------------- the copy

class Copier:
    def __init__(self, source, target, out=print, err=None, data_dir=None):
        self.data_dir = data_dir        # this instance's data dir: where a PostgreSQL target's server will run
        self.users_marker = None        # the line about the users-exist marker, once written (or not)
        self.src = Endpoint("source", source)
        self.dst = Endpoint("target", target)
        self.scrub = dbconfig.scrubber((*source.secrets(), *target.secrets()))
        self._out = out
        self._err = err or out
        self.head = runner.head_revision()
        self.report = []
        self.epochs = None  # (source epoch, target epoch) once rotated

    def say(self, line):
        self._out(self.scrub(line))

    def warn(self, line):
        self._err(self.scrub(line))

    # -- refusals and opening
    def open_source(self):
        s = self.src
        if s.is_sqlite:
            path = s.config.path
            if not path.is_file():
                raise Refused(f"source: {path} does not exist")
            s.lock = _flock(path)
            if s.lock is None:
                raise Refused(f"source: a server is running on {path.parent} (it holds lesto.lock); stop it first")
            kind, rev = runner.inspect_sqlite(path)
            s.engine = engines.sqlite_readonly_engine(path)
        else:
            s.engine = _pg_engine(s.config)
            pgserver.server_checks(s.engine)
            s.lock = pgserver.Lease(s.engine, engines.lock_keys(s.engine)["lease"], log=lambda _m: None)
            if not s.lock.acquire():
                s.lock = None
                raise Refused("source: a server holds the source database's lease (one server per database); "
                              "stop it first")
            kind, rev = runner.inspect_postgres(s.engine)
        upgrade_hint = f"run `lesto db upgrade` on the source first ({s.label})"
        if kind == "legacy":
            raise Refused(f"source: a pre-Alembic database; {upgrade_hint}")
        if kind == "empty":
            raise Refused("source: the database is empty; there is nothing to copy")
        if kind != "alembic" or rev is None:
            raise Refused(f"source: not a Lesto database ({kind})")
        if rev != self.head:
            if runner.known_revision(rev):
                raise Refused(f"source: at {rev}, not at this code's head {self.head}; {upgrade_hint}")
            raise Refused(f"source: at {rev}, newer than this code (head {self.head}); use the Lesto version that "
                          "wrote it")
        self.source_revision = rev

    def open_target(self):
        t = self.dst
        if t.is_sqlite:
            path = t.config.path
            same_dir = (self.src.is_sqlite
                        and Path(self.src.config.path).resolve().parent == Path(path).resolve().parent)
            t.lock = None if same_dir else _flock(path)  # one lesto.lock per directory: the source's covers both
            if t.lock is None and not same_dir:
                raise Refused(f"target: a server is running on {path.parent} (it holds lesto.lock); stop it first")
            kind, _rev = runner.inspect_sqlite(path)
            if kind != "empty":
                raise Refused(f"target: {path} is not empty; a copy only goes into a new database "
                              "(move the file away first)")
            stale = [p.name for p in _sidecars(path) if p.exists() and p.stat().st_size > 0]
            if stale:
                raise Refused(f"target: {', '.join(stale)} exist next to {path.name}; remove them first")
            t.work_path = path.parent / f".{path.name}.copy-{secrets.token_hex(4)}.tmp"
            return
        t.engine = _pg_engine(t.config)
        pgserver.server_checks(t.engine)
        t.lock = pgserver.Lease(t.engine, engines.lock_keys(t.engine)["lease"], log=lambda _m: None)
        if not t.lock.acquire():
            t.lock = None
            raise Refused("target: a server holds the target database's lease; stop it first")
        state = self.pg_target_state()
        if state == "nonempty":
            raise Refused("target: the database is not empty; a copy only goes into an empty database")
        t.created_schema = state == "empty"

    def pg_target_state(self):
        """empty (no tables), pristine (at head, nothing but the migration's seed) or nonempty."""
        with self.dst.engine.connect() as conn:
            tables = set(inspect(conn).get_table_names())
        if not tables:
            return "empty"
        kind, rev = runner.inspect_postgres(self.dst.engine)
        if kind != "alembic" or rev != self.head or not {t.name for t in copied_tables()} <= tables:
            return "nonempty"
        with Store(self.dst.engine).read() as tx:
            conn = tx._connection
            for t in copied_tables():
                n = conn.execute(select(func.count()).select_from(t)).scalar()
                if t.name == "workflows":
                    builtin = conn.execute(select(func.count()).select_from(t).where(t.c.builtin == true())).scalar()
                    if n != builtin or n > 1:
                        return "nonempty"
                elif t.name == "meta":  # 0004's seed: epoch, instance_id and revision "0"; the source's replace them
                    rows = dict(conn.execute(select(t.c.key, t.c.value)).all())
                    if not set(rows) <= {"epoch", "instance_id", "revision"} or rows.get("revision", "0") != "0":
                        return "nonempty"
                elif n:
                    return "nonempty"
        return "pristine"

    def migrate_target(self):
        t = self.dst
        if t.is_sqlite:
            state = runner.ensure_schema(t.work_path, auto_migrate=True, log=lambda _m: None)
            t.engine = engines.sqlite_engine(t.work_path)
        else:
            state = runner.ensure_schema_postgres(t.engine, _pg_url_string(t.config), auto_migrate=True,
                                                  log=lambda _m: None)
        if state.state != "current" or state.revision != self.head:
            raise CopyFailed(f"target: could not build the schema at {self.head}: {state.state} {state.reason}")

    # -- the transaction
    def copy(self):
        tables = copied_tables()
        fault = _fault()
        results = {}
        with Store(self.src.engine).read() as src_tx, Store(self.dst.engine).write(SYSTEM) as dst_tx:
            src, dst = src_tx._connection, dst_tx._connection
            skipped = sorted(SKIP_TABLES & set(inspect(src).get_table_names()))
            for t in reversed(tables):  # the migration's seed (the Default workflow): the source's rows replace it
                dst.execute(delete(t))
            for t in tables:
                expected = src.execute(select(func.count()).select_from(t)).scalar()
                digest = self.copy_table(src, dst, t)
                if digest.rows != expected:
                    raise CopyFailed(f"{t.name}: read {digest.rows} rows from the source, which counts {expected}")
                results[t.name] = digest
                if fault and fault[0] == t.name:
                    _inject(fault[1], dst, t)
            sequences = self.reset_sequences(dst, tables)
            mismatches = self.verify(dst, tables, results)
            if mismatches:
                raise CopyFailed("verification failed, nothing was kept: " + "; ".join(mismatches))
            self.epochs = self.rotate_epoch(src_tx, dst_tx, results)
            self.sessions_ended = self.end_sessions(dst_tx, results)
        self.results, self.sequences, self.skipped = results, sequences, skipped

    def rotate_epoch(self, src_tx, dst_tx, results):
        """A new epoch on the target (ADR-0009 A.4), everything else in meta as the source has it. results["meta"]
        becomes the target's digest, so the check after COMMIT verifies the rotated table. (old, new) or None."""
        meta = schema.metadata.tables.get("meta")
        if meta is None:
            return None
        before = src_tx.meta.all()
        new = dst_tx.meta.rotate_epoch()
        after = dst_tx.meta.all()
        if after != dict(before, epoch=new) or new == before.get("epoch"):
            raise CopyFailed("meta: the target's rows differ from the source's after the epoch rotation")
        results["meta"] = table_digest(dst_tx._connection, meta)
        return before.get("epoch"), new

    def end_sessions(self, dst_tx, results):
        """No login session on the target (ADR-0017 amendment: wherever the epoch is rotated, in the same step):
        a copy may be older than a logout or than disabling a user, so everyone signs in again. The rows were
        copied and verified like every table, then deleted here; results["sessions"] becomes the target's (empty)
        digest for the check after COMMIT. The number of sessions ended, or None before revision 0006."""
        table = schema.metadata.tables.get("sessions")
        if table is None:
            return None
        ended = dst_tx.sessions.delete_all()
        results["sessions"] = table_digest(dst_tx._connection, table)
        return ended

    def copy_table(self, src, dst, table):
        """Stream the source rows (PK order) into the target in batches; returns the source-side Digest."""
        digest = Digest()
        self_refs = [c.name for c in table.columns for fk in c.foreign_keys if fk.column.table is table]
        pk = list(table.primary_key.columns)
        later = []
        for part in _stream(src, _ordered(table)):
            rows = []
            for row in part:
                digest.add(table, row)
                row = dict(row)
                for name in self_refs:  # a parent may come later in id order: fill these in afterwards
                    if row[name] is not None:
                        later.append((name, row[pk[0].name], row[name]))
                        row[name] = None
                rows.append(row)
            if rows:
                dst.execute(insert(table), rows)
        for name in self_refs:
            pairs = [{"b_key": k, "b_value": v} for n, k, v in later if n == name]
            if pairs:
                dst.execute(update(table).where(pk[0] == bindparam("b_key")).values({name: bindparam("b_value")}),
                            pairs)
        return digest

    def reset_sequences(self, dst, tables):
        """PostgreSQL: every identity's next value is MAX(id)+1 (1 for an empty table). SQLite needs nothing: a rowid
        continues after MAX(rowid), and an AUTOINCREMENT table's sqlite_sequence follows explicit ids by itself."""
        out = []
        if dst.dialect.name != "postgresql":
            return out
        for t in tables:
            for c in t.columns:
                if c.identity is None:
                    continue
                top = dst.execute(select(func.max(c))).scalar()
                seq = func.pg_get_serial_sequence(literal(t.name), literal(c.name))
                dst.execute(select(func.setval(seq, literal(top or 1, Integer), literal(top is not None))))
                out.append(f"{t.name}.{c.name} -> {(top or 0) + 1}")
        return out

    def verify(self, dst, tables, results):
        problems = []
        for t in tables:
            got = table_digest(dst, t)
            want = results[t.name]
            if got.rows != want.rows:
                problems.append(f"{t.name}: {want.rows} rows in the source, {got.rows} in the target")
            elif got.hex != want.hex:
                problems.append(f"{t.name}: checksums differ")
        return problems

    def verify_committed(self):
        if self.dst.is_sqlite:
            engine = engines.sqlite_engine(self.dst.work_path)
        else:
            engine = self.dst.engine
        try:
            with Store(engine).read() as tx:
                mismatches = self.verify(tx._connection, copied_tables(), self.results)
        finally:
            if engine is not self.dst.engine:
                engine.dispose()
        if mismatches:
            raise CopyFailed("verification after COMMIT failed: " + "; ".join(mismatches))

    def publish(self):
        """SQLite target: the verified temporary file becomes the target path (fsync'd, directory too)."""
        if not self.dst.is_sqlite:
            return
        self.dst.engine.dispose()
        work, path = self.dst.work_path, self.dst.config.path
        wal = Path(f"{work}-wal")
        if wal.exists() and wal.stat().st_size > 0:
            raise CopyFailed("target: the copy's write-ahead log was not checkpointed; nothing was kept")
        for p in _sidecars(work):
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
        with open(work, "rb") as fh:
            os.fsync(fh.fileno())
        if runner.inspect_sqlite(path)[0] != "empty":
            raise CopyFailed(f"target: {path} appeared while copying; nothing was replaced")
        os.replace(work, path)
        dirfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
        self.dst.work_path = None

    # -- failure and cleanup
    def undo(self):
        """Leave the target empty after a failure (best effort; the data transaction has rolled back already)."""
        t = self.dst
        if t.is_sqlite:
            if t.engine is not None:
                t.engine.dispose()
            if t.work_path is not None:
                _remove_sqlite(t.work_path)
            return
        if t.created_schema and t.engine is not None:
            try:
                with Store(t.engine).write(SYSTEM) as tx:
                    schema.metadata.drop_all(tx._connection, checkfirst=True)
                    _alembic_version_table().drop(tx._connection, checkfirst=True)
            except Exception as e:  # noqa: BLE001 -- reported; a rerun accepts a schema without data
                self.warn(f"target: could not drop the tables this copy created ({type(e).__name__}); they hold "
                          "no data, and a rerun of the copy accepts them")

    def close(self):
        for e in (self.src, self.dst):
            if e.lock is not None:
                with contextlib.suppress(Exception):
                    if isinstance(e.lock, pgserver.Lease):
                        e.lock.release()
                    else:
                        e.lock.close()
                e.lock = None
            if e.engine is not None:
                e.engine.dispose()

    # -- the whole run
    def run(self):
        if self.src.identity() == self.dst.identity():
            raise Refused("source and target are the same database")
        try:
            self.open_source()
            self.open_target()
            try:
                self.migrate_target()
                self.copy()
                self.verify_committed()
                self.publish()
            except BaseException:
                self.undo()
                raise
            self.mark_users()
            self.print_report()
        finally:
            self.close()

    def mark_users(self):
        """ADR-0017 (amendment 2026-12-17): a copied database with users gets the users-exist marker in the data
        dir its server will use, so that server is never token-free while it can't ask the database. That is the
        folder of a SQLite target; for a PostgreSQL target, this instance's data dir (the one `lesto db` was run
        for). The copy is done and verified by now, so a marker that can't be written is a warning, not a failure."""
        from lesto import accounts
        users = self.results.get("users")
        if users is None or not users.rows:
            return
        folder = Path(self.dst.config.path).parent if self.dst.is_sqlite else self.data_dir
        if folder is None:
            self.users_marker = (f"users: the copy has user accounts, but no data dir is known: create an empty file "
                                 f"'{accounts.USERS_MARKER}' in the data dir of the server that will use it")
            return
        try:
            path = accounts.leave_users_marker(folder)
            self.users_marker = (f"users: {users.rows} copied; marked in {path} (the server that uses this data dir "
                                 "is not token-free, also while it can't reach the database)")
        except OSError as e:
            self.users_marker = (f"users: WARNING: {Path(folder) / accounts.USERS_MARKER} could not be written "
                                 f"({type(e).__name__}); create that empty file before starting the server")

    def print_report(self):
        total = sum(d.rows for d in self.results.values())
        self.say(f"lesto db copy: {self.src.label} -> {self.dst.label}")
        self.say(f"schema: {self.head} on both")
        width = max(len(n) for n in self.results)
        for name, d in self.results.items():
            self.say(f"  {name:<{width}}  {d.rows:>8} rows  sha256 {d.hex[:16]}  ok")
        if self.sequences:
            self.say("identity sequences: next id = MAX(id)+1: " + ", ".join(self.sequences))
        else:
            self.say("ids: SQLite continues after MAX(id) by itself")
        self.say("idempotency rows: " + (f"dropped ({', '.join(self.skipped)})" if self.skipped
                                         else f"none (no idempotency table at {self.head})"))
        if RETIRED_KEYS_TABLE not in schema.metadata.tables:
            self.say(f"retired project keys: no {RETIRED_KEYS_TABLE} table at {self.head} (copied like every table "
                     "once ADR-0009's revision adds it)")
        if self.epochs:
            self.say(f"epoch: rotated {self.epochs[0]} -> {self.epochs[1]} on the target; event cursors from the "
                     "source get 410 there and resync (ADR-0009 A.4)")
        elif not EPOCH_TABLES & set(schema.metadata.tables):
            self.say(f"epoch: nothing to rotate, no events at {self.head} (a copy rotates it once events exist, "
                     "ADR-0009 A.4)")
        if getattr(self, "sessions_ended", None) is not None:
            self.say(f"sessions: {self.sessions_ended} ended, none kept on the target; everyone signs in again. "
                     "Users and tokens are as they were in the source (ADR-0017)")
        if self.users_marker:
            self.say(self.users_marker)
        self.say(f"verified: {len(self.results)} tables, {total} rows, counts and checksums identical")


def _alembic_version_table():
    return Table("alembic_version", MetaData(), Column("version_num", String(32), primary_key=True))


def _fault():
    raw = os.environ.get(FAULT_VAR, "").strip()
    if not raw or os.environ.get(runner.TEST_SEAMS_VAR) != "1":
        return None
    table, _, action = raw.partition(":")
    return table, action or "raise"


def _inject(action, dst, table):
    if action == "kill":
        os.kill(os.getpid(), signal.SIGKILL)
    if action == "corrupt":  # a changed value: counts still match, the checksum must not
        col = next(c for c in table.columns if c.name in ("title", "name", "body"))
        dst.execute(update(table).values({col.name: col.concat("~")}))
        return
    raise RuntimeError(f"injected fault after {table.name} ({FAULT_VAR})")


def _first_line(e):
    text = str(e).strip().splitlines()
    return text[0] if text else ""


def main(argv, out=None, err=None, data_dir=None):
    """The `lesto db copy` command. Exit 0: copied and verified; 1: failed (target left empty); 2: refused."""
    out = out or (lambda line: print(line, flush=True))
    err = err or (lambda line: print(line, file=sys.stderr, flush=True))
    p = argparse.ArgumentParser(prog="lesto db copy", description=(
        "Copy a stopped Lesto instance's database into a new, empty one (SQLite <-> PostgreSQL), verified by row "
        "counts and per-table checksums. Stop the server first. docs/runbooks/move-to-postgres.md"))
    p.add_argument("--from", dest="source", required=True, metavar="URL|PATH",
                   help="the source: sqlite:////abs/lesto.db, a path to the file, or postgresql://user@host/db")
    p.add_argument("--to", dest="target", required=True, metavar="URL|PATH",
                   help="the target, empty (a new SQLite path, or an empty PostgreSQL database)")
    p.add_argument("--from-password-file", metavar="FILE", help="the source database's password, from a file")
    p.add_argument("--to-password-file", metavar="FILE", help="the target database's password, from a file")
    a = p.parse_args(argv)
    # Whatever happens below, no line shows a password, even one from a URL that failed to parse.
    raw_secrets = [s for raw in (a.source, a.target)
                   for s in dbconfig.known_secrets({"DATABASE_URL": raw}.get)]
    scrub = dbconfig.scrubber(raw_secrets)
    try:
        source = parse_endpoint("source", a.source, a.from_password_file)
        target = parse_endpoint("target", a.target, a.to_password_file)
        scrub = dbconfig.scrubber((*raw_secrets, *source.secrets(), *target.secrets()))
        copier = Copier(source, target, out=lambda m: out(scrub(m)), err=lambda m: err(scrub(m)),
                        data_dir=data_dir)
    except Refused as e:
        err(scrub(f"refusing: {e}"))
        return EXIT_REFUSED

    previous = signal.getsignal(signal.SIGTERM)

    def on_term(_sig, _frame):
        raise SystemExit(143)  # unwind through the cleanup: the target is left empty
    signal.signal(signal.SIGTERM, on_term)
    try:
        copier.run()
        return EXIT_OK
    except Refused as e:
        err(scrub(f"refusing: {e}"))
        return EXIT_REFUSED
    except pgserver.Refused as e:
        err(scrub(f"refusing: {e}"))
        return EXIT_REFUSED
    except CopyFailed as e:
        err(scrub(f"copy failed: {e}; the target was left empty"))
        return EXIT_FAILED
    except (KeyboardInterrupt, SystemExit):
        err("copy interrupted; the target was left empty")
        return EXIT_FAILED
    except Exception as e:  # noqa: BLE001 -- a driver or I/O error: one line, scrubbed
        err(scrub(f"copy failed: {type(e).__name__}: {_first_line(e)}; the target was left empty"))
        return EXIT_FAILED
    finally:
        signal.signal(signal.SIGTERM, previous)
