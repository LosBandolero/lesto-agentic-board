"""`lesto restore`: put a SQLite snapshot back as the instance's database (TKT-174). Stdlib only, like durability.py,
so it works whatever state the third-party packages are in; server.restore_main hands it the instance's paths (the
data dir, the database file, the snapshot and mirror folders, the port) exactly as the server finds them.

The server must be stopped. A restore:
1. checks the snapshot: PRAGMA integrity_check and a projects table (durability.db_is_healthy, the only sqlite3
   use, closed there with contextlib.closing). A corrupt or foreign file is refused before anything changes.
2. takes the instance lock <db folder>/lesto.lock, the one the server holds for its whole life (ADR-0010 §4 step
   3). Held: a server runs on this database, refused. It also refuses while something answers on the port. The
   lock stays held until the restore is done, so a server starting meanwhile stops at its own lock check before it
   touches the database.
3. copies the snapshot next to the database, fsyncs it and checks the copy again,
4. makes <db folder>/replaced/<timestamp>/ (next to the database, like the auto-restore's corrupt-<ts>/),
5. writes the restore marker {"restored": ...} to <data dir>/state.json (ADR-0009 A.4) before anything moves, so
   even an interrupted swap rotates the event epoch on the next start (one harmless resync if nothing changed).
   A failure up to here is a refusal (exit 2): the instance's files are untouched.
6. the swap, in an order that always leaves a coherent database in the folder, old or new, and never a WAL beside
   a database it doesn't belong to (Rafael's review): the -wal and -shm (also those of the pre-rename baton.db /
   ticketing.db) move into replaced/<ts>/ first, then the main file gets a hard link there (it stays in place),
   and replaced/<ts>/ is fsync'd,
7. os.replace puts the copy over the database in one atomic step, and the folder is fsync'd,
8. a pre-rename main file left in the folder is unlinked (its link is in replaced/<ts>/), folder fsync'd again.
   A failure in 6-8 is exit 1: a person should look before the server starts.

It never starts or stops a service: bin/restore does that around it in a checkout (launchd or systemd), and starts
it again only after exit 0 or 2.
Exit codes: 0 done (or the listing), 2 refused (nothing of the instance changed), 1 the swap stopped part-way.
"""
import fcntl
import os
import re
import shutil
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

from . import durability, sidecar

DB_NAMES = ("lesto.db", "baton.db", "ticketing.db")   # the current name, then the pre-rename ones (TKT-99, TKT-15)
SNAP_PREFIXES = ("lesto-", "baton-", "ticketing-")
REPLACED = "replaced"


class Refused(Exception):
    """Nothing was changed; the message says why and what to do. Exit 2."""


class SwapFailed(Exception):
    """The swap started and stopped part-way: a person should look before the server starts. Exit 1."""

    def __init__(self, message, db_path, dest):
        super().__init__(message)
        self.db_path, self.dest = db_path, dest


_STAMP_AT_END = re.compile(r"(\d{8}-\d{6})(?:-(\d+))?$")


def stamp_key(path):
    """Sort key for a snapshot name ending in <YYYYmmdd-HHMMSS>, optionally followed by -N (a same-second
    collision suffix, TKT-210): the timestamp, then N, then the name. A name without a timestamp sorts oldest.
    Parsed, not sliced: `stem[-15:]` of a `-2` name ends in `-2` and would compare as newer than every stamp."""
    m = _STAMP_AT_END.search(Path(path).stem)
    return (m.group(1), int(m.group(2) or 0), Path(path).name) if m else ("", 0, Path(path).name)


def local_snapshots(backup_dir):
    """The snapshots in the backup folder, newest first (by the timestamp at the end of the name)."""
    d = Path(backup_dir)
    if not d.is_dir():
        return []
    files = [f for f in d.glob("*.db") if f.name.startswith(SNAP_PREFIXES)]
    return sorted(files, key=stamp_key, reverse=True)


def mirror_snapshots(mirror_dir):
    """The mirror's copies: *latest.db, then daily/*.db newest first. [] when there is no mirror or it's missing."""
    if not mirror_dir:
        return []
    d = Path(mirror_dir)
    if not d.is_dir():
        return []
    return sorted(d.glob("*latest.db")) + sorted((d / "daily").glob("*.db"), reverse=True)


def listing(backup_dir, mirror_dir, limit=30):
    lines = [f"local snapshots in {backup_dir} (newest first):"]
    local = local_snapshots(backup_dir)
    lines += [f"  {f.name}" for f in local[:limit]] or ["  (none)"]
    if len(local) > limit:
        lines.append(f"  ... and {len(local) - limit} older")
    if mirror_dir:
        mirror = mirror_snapshots(mirror_dir)
        lines.append(f"mirror ({mirror_dir}):" if Path(mirror_dir).is_dir() else f"mirror ({mirror_dir}): not found")
        lines += [f"  {f.relative_to(mirror_dir)}" for f in mirror]
    lines.append("usage: lesto restore <snapshot>   (a path, or a file name from the local list; the server must be "
                 "stopped)")
    return "\n".join(lines)


def resolve(arg, backup_dir):
    """The snapshot file: a path, else the one local snapshot whose name contains arg."""
    p = Path(arg).expanduser()
    if p.is_file():
        return p.resolve()
    matches = [f for f in local_snapshots(backup_dir) if arg in f.name] if arg and "/" not in arg else []
    if len(matches) == 1:
        return matches[0].resolve()
    if matches:
        raise Refused(f"'{arg}' matches {len(matches)} snapshots ({', '.join(f.name for f in matches[:5])}"
                      f"{', ...' if len(matches) > 5 else ''}); give more of the name or the full path")
    raise Refused(f"not found: {arg} (neither a file nor a snapshot name in {backup_dir}; `lesto restore` lists them)")


def check_snapshot(path):
    if not durability.db_is_healthy(str(path)):
        raise Refused(f"{path} failed the integrity check (SQLite's integrity_check and a projects table): "
                      "not restoring it")


def port_answers(host, port, timeout=1.0):
    """True when something accepts a connection on the server's port (a wildcard bind is probed on loopback)."""
    h = (host or "").strip().strip("[]")
    h = "127.0.0.1" if h in ("", "0.0.0.0") else ("::1" if h == "::" else h)
    try:
        with socket.create_connection((h, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def take_lock(lock_path):
    """The instance lock, held (the open file), or None when a server holds it."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def acquire(lock_path, host, port, wait=0.0, stop_hint=""):
    """Take the instance lock with the port free, retrying for up to `wait` seconds (a service that is stopping).
    Returns the held lock; raises Refused if a server still runs."""
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        busy = None
        fh = take_lock(lock_path)
        if fh is None:
            busy = f"a server holds the instance lock {lock_path}"
        elif port_answers(host, port):
            fh.close()
            busy = f"something answers on port {port}"
        if busy is None:
            return fh
        if time.monotonic() >= deadline:
            raise Refused(f"{busy}: stop the server first{stop_hint}, then run the restore again. Nothing was changed.")
        time.sleep(0.5)


_fsync_dir = durability.fsync_dir


def _install(tmp, db_path):
    """Step 7: the one atomic step from the old database to the new one (a seam for the interruption test)."""
    os.replace(tmp, db_path)


def _keep(src, dest):
    """A second name for the old main file in replaced/ (it stays in place until the atomic swap). A hard link;
    a copy, fsync'd, where the file system has none."""
    try:
        os.link(src, dest)
    except OSError:
        shutil.copyfile(src, dest)
        with open(dest, "rb") as fh:
            os.fsync(fh.fileno())


def restore(snapshot, db_path, data_dir, lock_path, host, port, wait=0.0, stop_hint="", log=print):
    """Steps 1-8 of the module docstring. Returns the folder the old database went to (None if there was none).
    Raises Refused (nothing changed) before the first file moves, SwapFailed after."""
    snapshot, db_path, data_dir = Path(snapshot).resolve(), Path(db_path), Path(data_dir)
    check_snapshot(snapshot)
    lock = acquire(lock_path, host, port, wait=wait, stop_hint=stop_hint)
    try:
        folder = db_path.parent
        tmp = folder / f".{db_path.name}.restore-tmp"
        # the default lesto.db also takes its pre-rename names along; a custom file name only itself
        names = list(DB_NAMES) if db_path.name == DB_NAMES[0] else [db_path.name]
        mains = [folder / n for n in names if (folder / n).exists()]
        sidecars = [folder / f"{n}{s}" for n in names for s in ("-wal", "-shm") if (folder / f"{n}{s}").exists()]
        dest = None
        try:   # 3-5: nothing of the instance changes here, so any failure is a refusal
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(snapshot, tmp)
            with open(tmp, "rb") as fh:
                os.fsync(fh.fileno())
            if not durability.db_is_healthy(str(tmp)):
                raise Refused(f"the copy of {snapshot} in {folder} failed the integrity check (disk full or "
                              "failing?); nothing was changed")
            if mains or sidecars:
                stamp, n = datetime.now().strftime("%Y%m%d-%H%M%S"), 1
                dest = folder / REPLACED / stamp
                while dest.exists():
                    n += 1
                    dest = folder / REPLACED / f"{stamp}-{n}"
                dest.mkdir(parents=True)
            sidecar.mark_restored(data_dir / sidecar.FILE, f"lesto restore of {snapshot.name}")
        except Refused:
            tmp.unlink(missing_ok=True)
            raise
        except OSError as e:
            tmp.unlink(missing_ok=True)
            raise Refused(f"could not prepare the restore in {folder}: {e}. Nothing was moved.") from None
        try:   # 6-8: the swap. From here a failure needs a person (exit 1), never an automatic restart.
            if dest is not None:
                for p in sidecars:
                    os.replace(p, dest / p.name)       # first, so no WAL is left beside a database it doesn't match
                for p in mains:
                    _keep(p, dest / p.name)
                _fsync_dir(dest)
            _install(tmp, db_path)
            _fsync_dir(folder)
            stale = [p for p in mains if p != db_path]  # a pre-rename baton.db / ticketing.db, kept in replaced/
            for p in stale:
                p.unlink()
            if stale:
                _fsync_dir(folder)
        except OSError as e:
            raise SwapFailed(f"the swap stopped part-way: {e}", db_path=db_path, dest=dest) from None
        log(f"restored {db_path} from {snapshot}" +
            (f"; the previous database is in {dest}" if dest else " (there was no database before)"))
        log("state.json marks the restore: the next start rotates the event epoch, so change-feed clients resync")
        return dest
    finally:
        lock.close()


def main(argv, *, db_path, data_dir, lock_path, backup_dir, mirror_dir, host, port, prog="lesto restore"):
    """The command. The caller (server.restore_main) has refused an external database already."""
    import argparse
    p = argparse.ArgumentParser(prog=prog, description=(
        "Restore this instance's SQLite database from a snapshot. Without SNAPSHOT: list the local snapshots and "
        "the mirror's. The server must be stopped (bin/restore in a checkout stops and starts the service itself). "
        "The current database is kept in replaced/<timestamp>/ next to it, never deleted. Exit 0: done; 2: refused, "
        "nothing changed; 1: the swap stopped part-way, check before starting the server."))
    p.add_argument("snapshot", nargs="?", help="a snapshot file, or a name (or part of one) from the local list")
    p.add_argument("--check", action="store_true",
                   help="only check the snapshot and print its path; changes nothing (bin/restore runs this first)")
    p.add_argument("--wait", type=float, default=0.0, metavar="SECONDS",
                   help="wait this long for a stopping server to release the lock and the port (default 0)")
    a = p.parse_args(argv)
    if not a.snapshot:
        print(listing(backup_dir, mirror_dir))
        return 0
    try:
        snap = resolve(a.snapshot, backup_dir)
        if a.check:
            check_snapshot(snap)
            print(snap)   # the last line of stdout: bin/restore takes it with tail -1
            return 0
        hint = (" (bin/restore stops the service; or `systemctl --user stop lesto-checkout.service`, or "
                "`launchctl bootout gui/$(id -u)/com.lesto.checkout`; older installs: baton.service, com.baton.server)")
        restore(snap, db_path, data_dir, lock_path, host, port,
                wait=a.wait, stop_hint=hint)
        return 0
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    except SwapFailed as e:
        print(f"restore FAILED: {e}\n"
              f"  the database:     {e.db_path} (the old one, or the snapshot if the rename happened)\n"
              f"  the previous set: {e.dest or '(none)'}\n"
              "Check both before starting the server: put the full set from the previous folder back (main file, "
              "-wal and -shm together), or run the restore again.", file=sys.stderr)
        return 1
