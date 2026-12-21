"""The SQLite durability primitives that stay on the stdlib `sqlite3` module, outside SQLAlchemy (ADR-0010 §3):
the startup integrity check, snapshots through the backup API, and read-only opens of snapshot files.

Every connection opened here is closed with contextlib.closing (TKT-4), except open_readonly's, which is handed
to a NullPool engine that closes it. The policy around these (retention, recovery order, the mirror) stays in
server.py. With engine.py and pragmas.py, this is the only module where the lint allows PRAGMA.

Stdlib only (TKT-145): nothing here may import SQLAlchemy, even indirectly, so the integrity check, snapshots and
restore work whatever state the third-party packages are in. The PRAGMAs come from the stdlib pragmas.py.
"""
import contextlib
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .pragmas import SQLITE_PRAGMAS


def connect(path):
    """A stdlib connection with the server's PRAGMAs: the source side of a snapshot, and a direct look for tests.
    The caller closes it."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    for pragma in SQLITE_PRAGMAS:
        conn.execute(pragma)
    return conn


def open_readonly(path):
    """A read-only stdlib connection on a file (never creates or changes it)."""
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False)


def db_is_healthy(path):
    """PRAGMA integrity_check passes and the file has a projects table."""
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as c:
            ok = c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            c.execute("SELECT COUNT(*) FROM projects").fetchone()
            return ok
    except sqlite3.Error:
        return False


INSPECT_MARGIN = 16 * 1024 * 1024  # room for the temp copy's own -shm and recovery, on top of db + wal


@contextlib.contextmanager
def inspection_copy(path):
    """A private copy of a SQLite file (and its -wal, if one is beside it) in a 0700 temp directory, yielded as a
    path and removed after. For looks at a database that must leave its directory exactly as it was (TKT-213):
    even a `mode=ro` open of a WAL-mode file creates `<db>-shm` and `<db>-wal` when none exist, and recovers
    through a crash-left -wal, which rewrites the -shm; run as root (the installer, the wizard) those files would
    be root-owned and lock the service account out of its own database. `immutable=1` is no way around it: it
    ignores the -wal, so rows that only the WAL holds would be missed. The -shm is never copied (SQLite rebuilds
    it). Callers hold the instance lock or know the server is stopped; the copy is not a consistent backup of a
    running database (that is `backup`). Needs free space for the copy in the temp directory (OSError naming TMPDIR
    when short), and a temp directory that is inside the data directory is refused the same way. A wizard run copies twice (has_board_rows, then the check); fine for a board's size."""
    path = Path(path)
    wal = Path(f"{path}-wal")
    need = path.stat().st_size + (wal.stat().st_size if wal.exists() else 0) + INSPECT_MARGIN
    tmp_root = tempfile.gettempdir()
    data_dir = path.resolve().parent
    tmp_real = Path(tmp_root).resolve()
    if tmp_real == data_dir or data_dir in tmp_real.parents:  # the copy must never appear beside the real files
        raise OSError(f"the temporary directory {tmp_root} is inside the data directory {data_dir}; "
                      "set TMPDIR to a directory outside it")
    if shutil.disk_usage(tmp_root).free < need:  # /tmp may be a small tmpfs; the data dir's own space is checked elsewhere
        raise OSError(f"not enough space in {tmp_root} to inspect the database ({need // (1024 * 1024)} MiB needed); "
                      "set TMPDIR to a directory with more room")
    with tempfile.TemporaryDirectory(prefix="lesto-inspect-") as tmp:
        copy = Path(tmp) / "db.sqlite"
        shutil.copyfile(path, copy)
        if wal.exists():
            shutil.copyfile(wal, Path(f"{copy}-wal"))
        yield copy


def has_board_rows(path):
    """True if the SQLite file holds any row in `projects` or `tickets` (the installer wizard's "this is a used
    board" test, TKT-193). Reads a private copy (inspection_copy), so nothing next to the file is created or
    changed (TKT-213); closed after. A file that can't be read counts as used: err on keeping."""
    try:
        with inspection_copy(path) as copy, contextlib.closing(sqlite3.connect(f"file:{copy}?mode=ro", uri=True, timeout=10)) as c:
            for table in ("projects", "tickets"):
                try:
                    if c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():  # fixed names, no input
                        return True
                except sqlite3.OperationalError as e:
                    if "no such table" not in str(e):
                        return True
        return False
    except (sqlite3.Error, OSError):
        return True


def backup(src_path, tmp):
    """Copy the live DB to tmp with the backup API (a consistent online copy), as a rollback-journal file, then
    fsync it. The caller renames it into place. Also the offline copy of `lesto snapshot` (TKT-210): the
    backup API reads through the WAL either way, so a stopped database with a -wal beside it copies whole."""
    with contextlib.closing(connect(src_path)) as src, contextlib.closing(sqlite3.connect(tmp)) as dst:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")
    with open(tmp, "rb") as fh:
        os.fsync(fh.fileno())


def fsync_dir(d):
    """fsync a directory, so a rename or unlink in it is on disk (not just the file's bytes)."""
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
