"""Shared pieces of the upgrade test (TKT-71): run a released Lesto/Baton, seed it, dump what its API returns.

Used by tests/test_upgrade.py and by tests/fixtures/make_release_dbs.py, which builds the committed fixtures in
tests/fixtures/releases/. Everything here goes through the legacy /api routes that every release since v0.1.0
serves, so the same seed and the same dump run on the old code and on today's.

The previous release's code comes from git (`git archive <tag>` into a temp dir, never the live checkout). It is
started with a minimal environment: every LESTO_/BATON_/TICKETING_ and PG* variable stripped (harness.clean_env),
then the database, port and host set under all three prefixes, so a release that reads any generation of
names stays inside the temp dir and off port 7777.
"""
import contextlib
import json
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from harness import ENV_PREFIXES, PROD_PORT, PYTHON, ROOT, STARTUP_TIMEOUT, assert_safe, clean_env, free_port

FIXTURES = ROOT / "tests" / "fixtures" / "releases"
MANIFEST = FIXTURES / "manifest.json"
RELEASE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
# The release this was written against, by commit: used when the clone has no tags (a CI checkout can come
# without them) so the live upgrade still runs from v0.1.0 instead of skipping.
PINNED_PREVIOUS = ("v0.1.0", "fcd51b90e46652d180d3b3dfbd144e0ad50c974e")
ACTOR = "upgrade-test"


# --------------------------------------------------------------------------------------------- git
def git(*args, cwd=ROOT, binary=False):
    p = subprocess.run(["git", *args], cwd=str(cwd), env=clean_env(GIT_TERMINAL_PROMPT="0"),
                       capture_output=True, timeout=120)
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.decode(errors='replace')}")
    return p.stdout if binary else p.stdout.decode().strip()


def in_git_checkout():
    try:
        return git("rev-parse", "--is-inside-work-tree") == "true"
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def has_commit(ref):
    try:
        git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        return True
    except RuntimeError:
        return False


def release_tags():
    """Release tags (vX.Y.Z) reachable from HEAD, oldest first."""
    tags = git("tag", "--merged", "HEAD", "--list", "v*").split()
    return sorted((t for t in tags if RELEASE_TAG.match(t)), key=lambda t: tuple(map(int, RELEASE_TAG.match(t).groups())))


def previous_release():
    """(name, commit) of the newest release before HEAD: the newest reachable vX.Y.Z tag that is not HEAD itself,
    else the pinned v0.1.0 commit if the clone has it, else None."""
    head = git("rev-parse", "HEAD")
    for tag in reversed(release_tags()):
        commit = git("rev-parse", f"{tag}^{{commit}}")
        if commit != head:
            return tag, commit
    name, commit = PINNED_PREVIOUS
    return (name, commit) if has_commit(commit) and commit != head else None


def export_tree(commit, dest):
    """The release's files at `commit`, unpacked into dest (git archive; the checkout is never touched)."""
    dest = assert_safe(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile() as tar:
        tar.write(git("archive", "--format=tar", commit, binary=True))
        tar.seek(0)
        with tarfile.open(fileobj=tar) as t:
            for m in t.getmembers():  # our own repo, but never write outside dest
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    raise RuntimeError(f"unsafe path in archive: {m.name}")
            safe = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}  # 3.10.12+/3.11.4+
            t.extractall(dest, **safe)  # noqa: S202 -- checked above
    return dest


# ------------------------------------------------------------------------------------------ server
class OldServer:
    """server.py from an unpacked release, on its own DB file and a random port."""

    def __init__(self, src, db):
        self.src, self.db = Path(src), assert_safe(db)
        self.port = free_port()
        self.proc = None
        self.log_path = self.db.parent / "old-server.log"

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def env(self):
        settings = {"DB": self.db, "PORT": self.port, "HOST": "127.0.0.1", "DATA_DIR": self.db.parent}
        return clean_env(**{p + k: v for p in ENV_PREFIXES for k, v in settings.items()})

    def start(self, timeout=STARTUP_TIMEOUT):
        assert self.port != PROD_PORT
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a") as log:
            self.proc = subprocess.Popen([PYTHON, "-u", str(self.src / "server.py")], cwd=self.db.parent,
                                         env=self.env(), stdout=log, stderr=subprocess.STDOUT)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"old server exited with {self.proc.returncode}:\n{self.log()}")
            with contextlib.suppress(OSError, ValueError):
                if call(self.url, "GET", "/api/health").get("ok"):
                    return self
            time.sleep(0.05)
        raise RuntimeError(f"old server did not become healthy:\n{self.log()}")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=15)
        self.proc = None

    def log(self):
        return self.log_path.read_text() if self.log_path.exists() else ""

    def request(self, method, path, body=None):
        return call(self.url, method, path, body)


def call(base, method, path, body=None):
    """One JSON request; raises AssertionError on 4xx/5xx."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        with e:
            raise AssertionError(f"{method} {path} -> {e.code}: {e.read()[:500]!r}") from None


# -------------------------------------------------------------------------------------------- seed
CUSTOM_WORKFLOW = {
    "name": "Ship it", "description": "four steps, its own release column",
    "statuses": [{"label": "Queued", "kind": "waiting", "color": "#6f6d68"},
                 {"label": "Building", "kind": "active", "color": "#ffb224"},
                 {"label": "Ready to ship", "kind": "ready", "color": "#30a46c"},
                 {"label": "Shipped", "kind": "released", "color": "#0091ff"}],
}


def seed(req):
    """Representative data through the API: two projects (one on a custom workflow, one archived later), an epic
    with children, blocker links across projects, comments (unicode, markdown, multi-line), status moves,
    field edits, a label rename, a deleted ticket (a gap in the numbers) and releases. req(method, path, body)."""
    a = ACTOR
    req("POST", "/api/workflows", dict(CUSTOM_WORKFLOW, visibility="all"))
    req("POST", "/api/projects", {"key": "UP", "name": "Upgrade path", "description": "default workflow"})
    req("POST", "/api/projects", {"key": "SHP", "name": "Shipping", "description": "custom workflow"})
    req("POST", "/api/projects", {"key": "OLD", "name": "Old project"})
    req("POST", "/api/projects/SHP/workflow", {"workflow": "Ship it", "actor": a})

    req("POST", "/api/projects/UP/tickets", {"title": "Epic: survive upgrades", "type": "epic", "priority": "high",
                                             "actor": a, "labels": ["M1", "quality"]})
    req("POST", "/api/projects/UP/tickets", {"title": "Story with a parent", "type": "story", "parent": "UP-1",
                                             "description": "## Steps\n- one\n- two\n\n`code` and **bold**",
                                             "assignee": "kenji", "labels": ["Quality"], "actor": a})
    req("POST", "/api/projects/UP/tickets", {"title": "Bug blocked by the story", "type": "bug", "parent": "UP-1",
                                             "blocked_by": ["UP-2"], "priority": "highest", "actor": a})
    req("POST", "/api/projects/UP/tickets", {"title": "Chore to delete", "type": "chore", "actor": a})
    req("POST", "/api/projects/UP/tickets", {"title": "Task: ünïcödé ✓ 日本語", "actor": a, "labels": ["i18n"]})
    req("DELETE", "/api/tickets/UP-4")

    req("POST", "/api/projects/SHP/tickets", {"title": "Build the box", "actor": a})
    req("POST", "/api/projects/SHP/tickets", {"title": "Blocked across projects", "blocked_by": "UP-3, SHP-1",
                                              "actor": a})
    req("POST", "/api/projects/OLD/tickets", {"title": "Leftover", "actor": a})

    for key, body in (("UP-2", "First comment"),
                      ("UP-2", "Multi-line\ncomment with a [link](https://example.com) and émoji 🚀"),
                      ("UP-3", "Repro: `curl -X POST /api` -> 500"),
                      ("SHP-2", "Waiting on UP-3")):
        req("POST", f"/api/tickets/{key}/comments", {"author": a, "body": body})

    req("PATCH", "/api/tickets/UP-2", {"status": "in_progress", "actor": a, "comment": "picked up"})
    req("PATCH", "/api/tickets/UP-2", {"priority": "low", "assignee": "ruth", "description": "edited", "actor": a})
    req("PATCH", "/api/tickets/UP-2", {"status": "done", "actor": a})
    req("PATCH", "/api/tickets/UP-5", {"status": "done", "actor": a})
    req("POST", "/api/projects/UP/release", {"name": "v1.0", "keys": ["UP-2", "UP-5"], "actor": a,
                                             "comment": "shipped in v1.0"})
    req("PATCH", "/api/tickets/UP-3", {"status": "in_review", "labels": ["quality", "regression"], "actor": a})
    req("POST", "/api/projects/UP/labels/rename", {"from": "quality", "to": "qa", "actor": a})

    req("PATCH", "/api/tickets/SHP-1", {"status": "building", "actor": a})
    req("PATCH", "/api/tickets/SHP-1", {"status": "ready_to_ship", "actor": a})
    req("POST", "/api/projects/SHP/release", {"name": "2026.11", "actor": a})

    req("PATCH", "/api/projects/OLD", {"archived": True})


# -------------------------------------------------------------------------------------------- dump
TICKET_FIELDS = ("key", "project", "title", "description", "status", "type", "priority", "assignee", "labels",
                 "parent", "blocked_by", "release", "created_by", "created_at")


def instant(ts):
    """A timestamp as a UTC ISO string to the second, whatever text form the schema stores it in."""
    if ts is None:
        return None
    # fractions dropped before parsing: Python 3.10's fromisoformat takes only 3 or 6 digits
    d = datetime.fromisoformat(re.sub(r"\.\d+", "", str(ts)).replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def dump(req):
    """What the API returns for everything seed() made (and anything else in the DB), in a form that compares
    across releases: only the fields every release serves, timestamps as instants, lists in a fixed order."""
    out = {"workflows": {}, "projects": {}, "tickets": {}}
    for wf in req("GET", "/api/workflows", None):
        out["workflows"][wf["name"]] = [(s["id"], s["label"], s["kind"]) for s in wf["statuses"]]
    for key in sorted(p["key"] for p in req("GET", "/api/projects?archived=1", None)):
        p = req("GET", f"/api/projects/{key}", None)
        board = req("GET", f"/api/projects/{key}/board", None)
        out["projects"][key] = {
            "name": p["name"], "description": p["description"], "archived": bool(p["archived"]),
            "workflow": p["workflow"],
            "releases": sorted((r["name"], r["count"], r.get("created_by") or "") for r in board["releases"]),
        }
        for t in req("GET", f"/api/projects/{key}/tickets", None):
            full = req("GET", f"/api/tickets/{t['key']}", None)
            d = {f: full.get(f) for f in TICKET_FIELDS}
            d["created_at"] = instant(d["created_at"])
            d["blocks"] = sorted(full.get("blocks") or [])
            d["children"] = sorted(full.get("children") or [])
            d["comments"] = [(c["author"], c["body"], instant(c["created_at"])) for c in full["comments"]]
            d["history"] = [(h["field"], h["old_value"], h["new_value"], h["actor"], instant(h["created_at"]))
                            for h in full["history"]]
            out["tickets"][t["key"]] = d
    return json.loads(json.dumps(out))  # tuples -> lists, as they come back from the manifest


def row_counts(db):
    """Rows per table that holds user data, read straight from a SQLite file."""
    with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: S608 -- fixed names
                for t in ("projects", "tickets", "comments", "history", "links", "releases", "workflows")
                if t in names}


def single_file(db):
    """Fold a stopped server's -wal into the main file and switch the file to rollback journal, so it can be
    committed as one self-contained file."""
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("VACUUM")
    for suffix in ("-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)


def copy_db(src, dest):
    dest = assert_safe(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    return dest
