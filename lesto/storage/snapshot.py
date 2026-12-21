"""`lesto snapshot [--reason NAME]`: an offline copy of the instance's SQLite database (TKT-210, ADR-0013 §6 step 5).
Stdlib only, like restore.py and durability.py, so it works whatever state the third-party packages are in;
server.snapshot_main hands it the instance's paths (the database file, the lock, the snapshot folder, the port)
exactly as the server finds them, and has refused a server database (PostgreSQL) already.

The server must be stopped: install.sh runs this on an upgrade, after `lesto service stop`, before the tree is
swapped, as `lesto snapshot --reason preupgrade-<old version>`. The snapshot:
1. refuses (exit 2, nothing written) while a server holds the instance lock <db folder>/lesto.lock (the one the
   server keeps for its whole life, ADR-0010 §4 step 3), or while something answers on the port, or when there is
   no database file (a missing file would otherwise be *created* by the open). The lock stays held until the copy
   is done, so a server starting meanwhile stops at its own lock check.
2. copies the database through the SQLite backup API (durability.backup, the only sqlite3 use, closed there with
   contextlib.closing) into <backups>/.lesto-<reason>-<ts>.db.tmp, fsync'd, checks the copy (integrity_check and
   a projects table), then renames it to <backups>/lesto-<reason>-<ts>.db and fsyncs the folder. Any failure
   removes the partial file and is exit 1.
3. retention, only after a successful new snapshot: `preupgrade-*` snapshots are capped at PREUPGRADE_KEEP, newest
   kept, like the server's pre-migrate cap and separate from it and from the tiered snapshots (server.list_backups
   never sees a snapshot with a reason in its name: a named snapshot is outside the tiers, kept until someone
   deletes it). Any other reason is not pruned at all. Then the leftovers of a copy that was killed part-way
   (.lesto-*.tmp and their -journal, a day or older) are removed; nothing else is ever touched.

The reason becomes part of the file name, so it is reduced to [A-Za-z0-9._-]: anything else (a path separator,
a space) becomes "-", and it is cut at REASON_MAX characters (file names have a limit). Exit 0 prints the
snapshot's path, alone on the last line of stdout.
"""
import contextlib
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from . import durability
from .restore import port_answers, stamp_key, take_lock

PREFIX = "lesto-"
PREUPGRADE = "preupgrade-"
PREUPGRADE_KEEP = 3
DEFAULT_REASON = "manual"
REASON_MAX = 64
TMP_SUFFIX = ".tmp"
STALE_TMP_SECONDS = 24 * 3600
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


class Refused(Exception):
    """Nothing was written; the message says why. Exit 2."""


class Failed(Exception):
    """The copy failed; the partial file is gone. Exit 1."""


def clean_reason(reason):
    """The reason as it goes into the file name: [A-Za-z0-9._-] only, runs of anything else (a slash, a space)
    become one "-", nothing leading or trailing, at most REASON_MAX characters, never empty."""
    cleaned = _UNSAFE.sub("-", (reason or "").strip()).strip("-.")[:REASON_MAX].rstrip("-.")
    if not cleaned:
        raise Refused(f"--reason must have a letter or digit in it, e.g. {DEFAULT_REASON} or {PREUPGRADE}1.0.0")
    return cleaned


def list_preupgrade(backup_dir):
    """The pre-upgrade snapshots, newest first (by the timestamp at the end of the name, then a -N suffix)."""
    d = Path(backup_dir)
    if not d.is_dir():
        return []
    return sorted(d.glob(f"{PREFIX}{PREUPGRADE}*.db"), key=stamp_key, reverse=True)


def _discard(tmp):
    """Remove a partial copy and the rollback journal SQLite may have left beside it; never raises (the error
    being reported is the copy's, and a name too long to unlink was too long to create)."""
    for p in (Path(tmp), Path(f"{tmp}-journal")):
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)


def sweep_stale_tmp(backup_dir, now_=None):
    """The leftovers of a copy killed part-way (SIGKILL, a power cut): .lesto-*.tmp and .lesto-*.tmp-journal
    in the snapshot folder, a day or older, so a copy still being written by another run is left alone. Only
    those names, nothing else. Returns the files removed."""
    cutoff = (now_ if now_ is not None else time.time()) - STALE_TMP_SECONDS
    gone = []
    for p in Path(backup_dir).glob(f".{PREFIX}*{TMP_SUFFIX}*"):
        if not (p.name.endswith(TMP_SUFFIX) or p.name.endswith(f"{TMP_SUFFIX}-journal")):
            continue
        with contextlib.suppress(OSError):
            if p.is_file() and p.stat().st_mtime <= cutoff:
                p.unlink()
                gone.append(p)
    return gone


def prune_preupgrade(backup_dir, keep=PREUPGRADE_KEEP):
    """Drop the pre-upgrade snapshots beyond the newest `keep`. Returns the files removed."""
    doomed = list_preupgrade(backup_dir)[keep:]
    for f in doomed:
        f.unlink(missing_ok=True)
    if doomed:
        durability.fsync_dir(backup_dir)
    return doomed


def acquire(lock_path, host, port, wait=0.0):
    """The instance lock, held, with the port free; retried for up to `wait` seconds (a service still stopping).
    Raises Refused while a server runs, naming the lock."""
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        fh = take_lock(lock_path)
        busy = None
        if fh is None:
            busy = f"a server holds the instance lock {lock_path}"
        elif port_answers(host, port):
            fh.close()
            busy = f"something answers on port {port}"
        if busy is None:
            return fh
        if time.monotonic() >= deadline:
            raise Refused(f"{busy}: stop the server first, then take the snapshot. Nothing was written.")
        time.sleep(0.5)


def take(db_path, backup_dir, lock_path, host, port, reason=DEFAULT_REASON, wait=0.0, log=print):
    """Steps 1-3 of the module docstring. Returns the snapshot's path. Raises Refused before anything is written,
    Failed after a copy that could not be completed (the partial file removed)."""
    db_path, backup_dir = Path(db_path), Path(backup_dir)
    reason = clean_reason(reason)
    if not db_path.is_file():
        raise Refused(f"no database at {db_path}: nothing to snapshot")
    lock = acquire(lock_path, host, port, wait=wait)
    try:
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise Refused(f"cannot use the snapshot folder {backup_dir}: {e}") from None
        dest = backup_dir / f"{PREFIX}{reason}-{datetime.now():%Y%m%d-%H%M%S}.db"
        n = 1
        while dest.exists():  # two in one second: never overwrite a snapshot
            n += 1
            dest = backup_dir / f"{PREFIX}{reason}-{datetime.now():%Y%m%d-%H%M%S}-{n}.db"
        tmp = backup_dir / f".{dest.name}{TMP_SUFFIX}"
        try:
            durability.backup(db_path, tmp)
            if not durability.db_is_healthy(str(tmp)):
                raise Failed(f"the copy of {db_path} failed the integrity check (SQLite's integrity_check and a "
                             "projects table): is the database itself healthy, or the disk full?")
            os.replace(tmp, dest)
            durability.fsync_dir(backup_dir)
        except Failed:
            _discard(tmp)
            raise
        except Exception as e:  # noqa: BLE001 -- sqlite3.Error stays inside durability; any error here is exit 1
            _discard(tmp)
            raise Failed(f"could not copy {db_path} to {dest}: {type(e).__name__}: {e}") from None
        pruned = prune_preupgrade(backup_dir) if reason.startswith(PREUPGRADE) else []
        stale = sweep_stale_tmp(backup_dir)
        log(f"snapshot ({reason}) -> {dest}" + (f"; pruned {len(pruned)} old pre-upgrade snapshot(s)" if pruned else "")
            + (f"; removed {len(stale)} stale partial copy file(s)" if stale else ""))
        return dest
    finally:
        lock.close()


def main(argv, *, db_path, lock_path, backup_dir, host, port, prog="lesto snapshot"):
    """The command. The caller (server.snapshot_main) has refused a server database already."""
    import argparse
    p = argparse.ArgumentParser(prog=prog, description=(
        "Take an offline snapshot of this instance's SQLite database (the SQLite backup API) into its snapshot "
        f"folder, as lesto-<reason>-<timestamp>.db. The server must be stopped. `{PREUPGRADE}*` snapshots are kept "
        f"to the newest {PREUPGRADE_KEEP} (install.sh takes one before an upgrade); any other reason is never "
        "pruned. Exit 0: done, the path is the last line of stdout; 2: refused, nothing written; 1: the copy "
        "failed, nothing left behind."))
    p.add_argument("--reason", default=DEFAULT_REASON, metavar="NAME",
                   help=f"why: goes into the file name, letters, digits, . _ - only, at most {REASON_MAX} characters "
                        f"(default {DEFAULT_REASON}); e.g. {PREUPGRADE}1.0.0")
    p.add_argument("--wait", type=float, default=0.0, metavar="SECONDS",
                   help="wait this long for a stopping server to release the lock and the port (default 0)")
    a = p.parse_args(argv)
    try:
        dest = take(db_path, backup_dir, lock_path, host, port, reason=a.reason, wait=a.wait,
                    log=lambda line: print(line, file=sys.stderr))
        print(dest)
        return 0
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except Failed as e:
        print(f"snapshot FAILED: {e}", file=sys.stderr)
        return 1
