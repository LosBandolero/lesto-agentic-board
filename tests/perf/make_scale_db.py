"""Build a scale fixture for the API v1 query plans (TKT-139): one script, SQLAlchemy Core, both dialects.

    .venv/bin/python tests/perf/make_scale_db.py sqlite:////tmp/x/scale.db
    .venv/bin/python tests/perf/make_scale_db.py postgresql+psycopg://lesto:pw@127.0.0.1:5433/lesto_perf

The target must be empty (a new SQLite file, or an empty Postgres database whose name starts lesto_perf or
lesto_test). It is migrated to head with Alembic, then filled with deterministic data (--seed):
- --tickets (100,000) over --projects (10): BIG holds half, Done/Released-heavy (70%); the others share the rest
- labels: 0-4 per ticket from 60 labels, Zipf-distributed (one at about 30% of tickets, the tail at 0.1% or less)
- parents (5%), links (--links 30,000), comments (--comments 100,000, Zipf over tickets),
  history (--history 300,000), events (--events 500,000: mostly ticket.updated/moved; label.renamed and
  release.created rare; actor ci-nightly 2%), idempotency_keys (20,000 over two days), tokens (20)
Postgres gets ANALYZE at the end; SQLite doesn't, because the server never runs it (its planner works without
sqlite_stat1, and the plans should show what production gets).

Never point this at the live instance: it refuses data/, iCloud Drive and port 7777.
"""
import argparse
import io

import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from alembic import command  # noqa: E402
from sqlalchemy import create_engine, insert, select  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from lesto.storage import schema  # noqa: E402
from lesto.storage.migrations.config import make_config  # noqa: E402

BATCH = 5000
AGENTS = ["leo", "mila", "sven", "rafael", "kenji", "ruth", "tomas", "nora", "iris", "oscar", "frida", "claude"]
STATUSES = ["backlog", "in_progress", "in_review", "in_test", "done", "released"]
BIG_WEIGHTS = [10, 5, 5, 5, 25, 50]
OTHER_WEIGHTS = [35, 15, 10, 10, 20, 10]
TYPES, TYPE_WEIGHTS = ["task", "bug", "story", "epic", "chore"], [50, 25, 18, 1, 6]
PRIORITIES = ["low", "medium", "high", "urgent"]
START = datetime(2025, 11, 11, tzinfo=timezone.utc)


def refuse_live(url):
    u = make_url(url)
    if u.get_backend_name() == "sqlite":
        p = Path(u.database).resolve()
        for bad in (ROOT / "data", Path.home() / "Library" / "Mobile Documents"):
            if p == bad or bad in p.parents:
                raise SystemExit(f"refused: {p} is live data")
        if p.exists() and p.stat().st_size:
            raise SystemExit(f"refused: {p} exists; give a new path")
    else:
        if u.port == 7777 or not (u.database or "").startswith(("lesto_perf", "lesto_test")):
            raise SystemExit("refused: the Postgres database must be named lesto_perf* or lesto_test*")


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def zipf_weights(n, s=1.1):
    return [1 / (i + 1) ** s for i in range(n)]


def put(conn, table, rows):
    for i in range(0, len(rows), BATCH):
        conn.execute(insert(table), rows[i:i + BATCH])


def build(url, n_tickets, n_projects, n_links, n_comments, n_history, n_events, seed, log=print):
    rnd = random.Random(seed)
    t0 = time.monotonic()
    command.upgrade(make_config(url=url, stdout=io.StringIO()), "head")
    engine = create_engine(url, poolclass=NullPool)
    sqlite = engine.dialect.name == "sqlite"
    try:
        with engine.begin() as conn:
            if sqlite:
                conn.exec_driver_sql("PRAGMA synchronous = OFF")  # a throwaway fixture
            wid = conn.execute(select(schema.workflows.c.id).where(schema.workflows.c.builtin)).scalar_one()
            keys = ["BIG"] + [f"P{i}" for i in range(1, n_projects)]
            put(conn, schema.projects, [dict(id=i + 1, key=k, name=f"Project {k}", created_at=START, updated_at=START,
                                             workflow_id=wid) for i, k in enumerate(keys)])
            big = n_tickets // 2
            sizes = [big] + [(n_tickets - big) // (n_projects - 1)] * (n_projects - 1)
            sizes[-1] += n_tickets - sum(sizes)

            tickets, by_project, tid = [], {}, 0
            for p, size in enumerate(sizes, 1):
                weights = BIG_WEIGHTS if p == 1 else OTHER_WEIGHTS
                for number in range(1, size + 1):
                    tid += 1
                    created = START + timedelta(seconds=int(rnd.random() * 300 * 86400 * number / size))
                    updated = created + timedelta(seconds=rnd.randint(0, 60 * 86400))
                    status = rnd.choices(STATUSES, weights)[0]
                    release = f"v0.{rnd.randint(1, 30)}" if status in ("done", "released") and rnd.random() < 0.4 else ""
                    tickets.append(dict(
                        id=tid, project_id=p, number=number, title=f"{keys[p - 1]} ticket {number} about thing {tid % 997}",
                        description=("Some words about the work. " * rnd.randint(0, 6)) + (
                            "needle in the haystack" if tid % 5000 == 0 else ""),
                        status=status, type=rnd.choices(TYPES, TYPE_WEIGHTS)[0], priority=rnd.choice(PRIORITIES),
                        assignee="" if rnd.random() < 0.3 else rnd.choice(AGENTS),
                        parent_id=None, position=float(rnd.randint(0, 100000)) + rnd.random(),
                        created_by=rnd.choice(AGENTS), created_at=created, updated_at=updated,
                        release_name=release, status_since=updated))
                    by_project.setdefault(p, []).append(tid)
            for t in tickets:  # 5% have an earlier ticket of their project as parent
                if t["number"] > 10 and rnd.random() < 0.05:
                    t["parent_id"] = t["id"] - rnd.randint(1, t["number"] - 1)
            put(conn, schema.tickets, tickets)
            log(f"tickets: {len(tickets)} ({time.monotonic() - t0:.0f}s)")

            label_names = [f"label-{i:02d}" for i in range(60)]
            label_names[0], label_names[1] = "bug", "ui"
            lw = zipf_weights(len(label_names))
            labels = []
            for t in tickets:
                chosen = []
                for _ in range(rnd.choices([0, 1, 2, 3, 4], [20, 30, 25, 15, 10])[0]):
                    name = rnd.choices(label_names, lw)[0]
                    if name not in chosen:
                        chosen.append(name)
                labels += [dict(ticket_id=t["id"], project_id=t["project_id"], label=name, label_key=name,
                                ordinal=i) for i, name in enumerate(chosen)]
            put(conn, schema.ticket_labels, labels)
            log(f"ticket_labels: {len(labels)}")

            links, seen = [], set()
            while len(links) < n_links:
                p = rnd.choices(range(1, n_projects + 1), sizes)[0]
                a, b = rnd.choice(by_project[p]), rnd.choice(by_project[p])
                if a != b and (a, b) not in seen:
                    seen.add((a, b))
                    links.append(dict(blocker_id=a, blocked_id=b, created_at=START))
            put(conn, schema.links, links)

            tw = zipf_weights(len(tickets), 0.8)
            targets = rnd.choices(range(1, len(tickets) + 1), tw, k=n_comments)
            put(conn, schema.comments, [dict(ticket_id=t, author=rnd.choice(AGENTS), body="A comment. " * 3,
                                             created_at=tickets[t - 1]["updated_at"]) for t in targets])
            hist = [dict(ticket_id=t, field="status", old_value="backlog", new_value="in_progress",
                         actor=rnd.choice(AGENTS), created_at=tickets[t - 1]["created_at"] + timedelta(seconds=60))
                    for t in rnd.choices(range(1, len(tickets) + 1), k=n_history)]
            hist.sort(key=lambda h: h["created_at"])
            put(conn, schema.history, hist)
            log(f"links/comments/history: {len(links)}/{n_comments}/{n_history} ({time.monotonic() - t0:.0f}s)")

            etypes = ["ticket.updated", "ticket.moved", "comment.created", "ticket.created", "release.created",
                      "label.renamed", "project.updated"]
            ew = [50, 30, 12, 7.8, 0.1, 0.05, 0.05]
            events = []
            for i in range(n_events):
                t = tickets[rnd.randrange(len(tickets))]
                key = f"{keys[t['project_id'] - 1]}-{t['number']}"
                events.append(dict(type=rnd.choices(etypes, ew)[0], occurred_at=START + timedelta(seconds=i * 50),
                                   project=keys[t["project_id"] - 1], subject_type="ticket", subject_key=key,
                                   actor_principal="ci-nightly" if rnd.random() < 0.02 else "local",
                                   actor_agent=rnd.choice(AGENTS), request_id=f"{i:08x}",
                                   data={"ticket": {"key": key, "status": t["status"]}}))
            put(conn, schema.events, events)
            log(f"events: {len(events)} ({time.monotonic() - t0:.0f}s)")

            now = datetime.now(timezone.utc).replace(microsecond=0)
            put(conn, schema.idempotency_keys, [dict(
                principal="local", key=f"k-{i}", request_hash="ab" * 32, status=201, body='{"ok": true}',
                headers={"Location": f"/api/v1/tickets/BIG-{i}"}, created_at=now - timedelta(seconds=i * 8))
                for i in range(20000)])
            put(conn, schema.tokens, [dict(name=f"token-{i}", secret_hash=f"{i:064x}", scope="write",
                                           principal=f"token-{i}", created_at=START) for i in range(20)])
        if not sqlite:
            with engine.connect() as conn:
                conn.execution_options(isolation_level="AUTOCOMMIT").exec_driver_sql("VACUUM ANALYZE")
    finally:
        engine.dispose()
    log(f"done in {time.monotonic() - t0:.0f}s")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("--tickets", type=int, default=100_000)
    ap.add_argument("--projects", type=int, default=10)
    ap.add_argument("--links", type=int, default=30_000)
    ap.add_argument("--comments", type=int, default=100_000)
    ap.add_argument("--history", type=int, default=300_000)
    ap.add_argument("--events", type=int, default=500_000)
    ap.add_argument("--seed", type=int, default=139)
    a = ap.parse_args(argv)
    refuse_live(a.url)
    build(a.url, a.tickets, a.projects, a.links, a.comments, a.history, a.events, a.seed)


if __name__ == "__main__":
    main()
