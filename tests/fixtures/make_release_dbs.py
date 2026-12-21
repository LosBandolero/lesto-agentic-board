#!/usr/bin/env python3
"""Build the committed upgrade fixtures in tests/fixtures/releases/ (TKT-71), used by tests/test_upgrade.py.

One database per released schema, each made by that version's own code: the server is started on a temp dir,
filled through its API by tests/upgrade_kit.seed (synthetic data: projects, an epic with children, links,
a custom workflow, comments, history, releases), dumped through its API, stopped, and its file folded into one
self-contained SQLite file. manifest.json records, per fixture, the release, the Alembic revision (null before
TKT-68), the file name that release used, the row counts and the API dump the upgrade must reproduce.

    --release vX.Y.Z   that tag's code, from `git archive` into a temp dir (the checkout is never touched);
                       file releases/<tag>.db
    --current          this checkout's server.py; file releases/<head revision>.db, to keep testing the upgrade
                       from today's schema once the next revision (e.g. the ledger) lands

Cutting a release: add its fixture with --release (ReleaseFixtureCoverage fails until it exists). Adding a
schema revision: keep the previous head's fixture and add one for the new head with --current.

Run from the repo root with the checkout's venv: .venv/bin/python tests/fixtures/make_release_dbs.py --release v0.1.0
"""
import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

TESTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TESTS))

import upgrade_kit as kit  # noqa: E402
from harness import ROOT, Server, assert_safe  # noqa: E402


def revision_of(db):
    import contextlib
    import sqlite3
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='alembic_version'").fetchone():
            return None
        return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def build_release(tag, tmp):
    commit = kit.git("rev-parse", f"{tag}^{{commit}}")
    src = kit.export_tree(commit, tmp / "release")
    db = tmp / "data" / "baton.db"  # every release before TKT-99 defaulted to baton.db
    old = kit.OldServer(src, db)
    try:
        old.start()
        kit.seed(old.request)
        dump = kit.dump(old.request)
    finally:
        old.stop()
    return db, dump, {"release": tag, "commit": commit, "db_name": "baton.db"}


def build_current(tmp):
    (tmp / "data").mkdir()
    srv = Server(workdir=tmp / "data", dialect="sqlite")
    try:
        srv.start()
        req = lambda method, path, body=None: srv.ok(method, path, body)  # noqa: E731
        kit.seed(req)
        dump = kit.dump(req)
    finally:
        srv.stop()
    return srv.db, dump, {"release": None, "commit": kit.git("rev-parse", "HEAD"), "db_name": "lesto.db"}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--release", metavar="TAG")
    which.add_argument("--current", action="store_true")
    args = ap.parse_args()

    tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-fixture-"))
    try:
        db, dump, meta = build_current(tmp) if args.current else build_release(args.release, tmp)
        kit.single_file(db)
        revision = revision_of(db)
        name = f"{args.release}.db" if args.release else f"{revision}.db"
        kit.FIXTURES.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(db, kit.FIXTURES / name)
        manifest = json.loads(kit.MANIFEST.read_text()) if kit.MANIFEST.exists() else {"fixtures": []}
        entry = {"file": name, **meta, "revision": revision, "rows": kit.row_counts(kit.FIXTURES / name),
                 "dump": dump}
        manifest["fixtures"] = [f for f in manifest["fixtures"] if f["file"] != name] + [entry]
        manifest["fixtures"].sort(key=lambda f: (f["release"] is None, f["file"]))
        kit.MANIFEST.write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
        print(f"wrote {(kit.FIXTURES / name).relative_to(ROOT)} (revision {revision}, rows {entry['rows']})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
