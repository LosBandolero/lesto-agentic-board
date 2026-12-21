"""Which project keys are both live and retired? (TKT-172, read-only)

Before TKT-172 the legacy POST /api/projects (the web UI's route) let a deleted project's key be created again,
so an existing database may hold a live project whose key is also in retired_project_keys. This lists them and
changes nothing: the file is opened read-only (mode=ro), never written, never migrated. Run it on a COPY of a
snapshot, never on a live database:

    cp data/backups/lesto-<newest>.db /tmp/x/check.db && python3 tests/check_retired_keys.py /tmp/x/check.db

A key that turns up is a data decision for database-admin and software-architect (TKT-172), not a fix to make here.
Stdlib only; keys compare in upper case, as the server does (ascii_upper).
"""
import contextlib
import sqlite3
import sys


def live_and_retired(path):
    """[(key, project name, retired_at)] for every live project whose key is also retired, by key."""
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT p.key, p.name, r.retired_at FROM projects AS p "
            "JOIN retired_project_keys AS r ON upper(r.key) = upper(p.key) ORDER BY p.key").fetchall()]


def main(argv):
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    rows = live_and_retired(argv[0])
    for key, name, retired_at in rows:
        print(f"{key}\t{name}\tretired {retired_at}")
    print(f"{len(rows)} key(s) both live and retired", file=sys.stderr)
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
