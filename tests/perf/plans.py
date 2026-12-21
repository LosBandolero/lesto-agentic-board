"""Query plans of the API v1 hot paths on a scale fixture (TKT-139): the SQL the repositories really emit.

    .venv/bin/python tests/perf/plans.py <url of a make_scale_db.py database> [--out plans.txt] [--label-form in]

Every scenario calls a repository function (tx.pages, tx.events, ...) in a read transaction, captures the
statements it sends (before_cursor_execute), times it (median of 5 runs, warm), then explains each statement:
SQLite EXPLAIN QUERY PLAN, Postgres EXPLAIN (ANALYZE, BUFFERS). A plan that reads a whole big table (SQLite
"SCAN <table>" without an index, Postgres "Seq Scan on <table>") on a hot path is reported as BAD and makes the exit
status 1. The documented exceptions are marked ALLOWED: /projects' grouped count (a whole-table aggregate by design)
and the unindexed type= filter (bounded by the 10,000-seq window, E4).
"""
import argparse
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, event  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from lesto.storage.repos import pages  # noqa: E402
from lesto.storage.repos.pages import TicketFilters  # noqa: E402
from lesto.storage.store import Store  # noqa: E402

BIG_TABLES = ("tickets", "events", "links", "comments", "ticket_labels", "history", "idempotency_keys", "tokens")


def scenarios(tx):
    """(name, allowed full scan or None, fn) for every hot path; fn takes a tx."""
    big = tx.projects.get_by_key("BIG")["id"]
    mid = tx.projects.get_by_key("P3")["id"]
    st = [s["id"] for s in __import__("json").loads(tx.workflows.for_project(big)["statuses"])]
    deep = {}
    for sort in ("number", "-updated_at", "position"):
        c = None
        for _ in range(40):  # 40 pages in: a deep keyset page costs what the first one does
            c = tx.pages.tickets(big, None, sort, c, 200, decorate=())["next_cursor"]
        deep[sort] = c
    done = None
    for _ in range(20):
        done = tx.pages.tickets(big, TicketFilters(status=("done",)), "position", done, 200, decorate=())["next_cursor"]
    head = tx.events.head()
    epoch = tx.meta.epoch()
    recent = datetime.now(timezone.utc) - timedelta(days=60)
    return [
        ("board BIG (6 columns x 50, decorated)", None, lambda t: t.pages.board(big, st, 50)),
        ("board P3", None, lambda t: t.pages.board(mid, st, 50)),
        ("tickets sort=number, first page (50, decorated)", None, lambda t: t.pages.tickets(big)),
        ("tickets sort=number, page 41", None, lambda t: t.pages.tickets(big, None, "number", deep["number"], 50)),
        ("tickets sort=-updated_at, page 41", None,
         lambda t: t.pages.tickets(big, None, "-updated_at", deep["-updated_at"], 50)),
        ("tickets sort=position, page 41", None, lambda t: t.pages.tickets(big, None, "position", deep["position"], 50)),
        ("tickets status=done&sort=position, page 21 (board column)", None,
         lambda t: t.pages.tickets(big, TicketFilters(status=("done",)), "position", done, 50)),
        ("tickets status=backlog,in_progress (number)", None,
         lambda t: t.pages.tickets(big, TicketFilters(status=("backlog", "in_progress")))),
        ("tickets assignee=leo", None, lambda t: t.pages.tickets(big, TicketFilters(assignee=("leo",)))),
        ("tickets assignee= (unassigned)", None, lambda t: t.pages.tickets(big, TicketFilters(assignee=("",)))),
        ("tickets label=bug (common, ~20%)", None, lambda t: t.pages.tickets(big, TicketFilters(labels=("bug",)))),
        ("tickets label=label-59 (rare)", None, lambda t: t.pages.tickets(big, TicketFilters(labels=("label-59",)))),
        ("tickets label=bug&label=ui", None, lambda t: t.pages.tickets(big, TicketFilters(labels=("bug", "ui")))),
        ("tickets release=v0.7", None, lambda t: t.pages.tickets(big, TicketFilters(release="v0.7"))),
        ("tickets parent=BIG-120", None, lambda t: t.pages.tickets(big, TicketFilters(parent="BIG-120"))),
        ("tickets updated_since (60 days) sort=updated_at", None,
         lambda t: t.pages.tickets(big, TicketFilters(updated_since=recent), "updated_at")),
        ("tickets created_since (number order)", None,
         lambda t: t.pages.tickets(big, TicketFilters(created_since="2026-08-01T00:00:00Z"))),
        ("tickets type=epic (rare, no index: project range)", None,
         lambda t: t.pages.tickets(big, TicketFilters(type=("epic",)))),
        ("tickets q=needle", None, lambda t: t.pages.tickets(big, TicketFilters(q="needle"))),
        ("/projects grouped count", "a whole-table aggregate by design (approved; 304s answer most polls)",
         lambda t: t.pages.project_counts()),
        ("events head", None, lambda t: t.events.head()),
        ("events after=head-1000", None, lambda t: t.events.feed(after=f"{epoch}.{head - 1000}", limit=200)),
        ("events after=0 project=P3", None, lambda t: t.events.feed(after=f"{epoch}.0", project="P3")),
        ("events subject=BIG-77", None, lambda t: t.events.feed(subject=("ticket", "BIG-77"))),
        ("events actor=ci-nightly (principal OR agent)", None, lambda t: t.events.feed(actor="ci-nightly")),
        ("events actor=leo desc", None, lambda t: t.events.feed(order="desc", actor="leo")),
        ("events type=label.renamed (window)", "type has no index: the 10,000-seq window bounds it (E4)",
         lambda t: t.events.feed(after=f"{epoch}.{head // 2}", types=["label.renamed"])),
        ("events order=desc from head", None, lambda t: t.events.feed(order="desc", limit=100)),
        ("idempotency lookup", None, lambda t: t.idempotency.lookup("local", "k-77", datetime.now(timezone.utc))),
        ("token by hash", None, lambda t: t.tokens.by_hash(f"{7:064x}")),
    ]


def explain(conn, statement, params):
    if conn.dialect.name == "postgresql":
        rows = conn.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS) " + statement, params).all()
        return "\n".join(r[0] for r in rows)
    rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, params).all()
    return "\n".join(r[-1] for r in rows)


WIDTH = 240  # plan lines are cut here: a page's IN list of ids would fill pages
SMALL = 1000  # a table this small is read whole by any planner's right choice; its index serves it at scale


def full_scans(plan, postgres, counts):
    out = []
    for table in (t for t in BIG_TABLES if counts.get(t, SMALL) >= SMALL):
        pattern = rf"Seq Scan on {table}\b" if postgres else rf"(?m)SCAN {table}( AS \w+)?\s*$"
        if re.search(pattern, plan):
            out.append(table)
    return out


def purge_plan(engine):
    """The idempotency purge as purge() sends it, run and explained in a transaction that is rolled back."""
    from lesto.storage.repos import Repositories
    captured = []

    def listen(_c, _cur, statement, params, _ctx, many):
        if statement.lstrip().upper().startswith(("DELETE", "SELECT")):
            captured.append((statement, params))
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            event.listen(engine, "before_cursor_execute", listen)
            try:
                Repositories(conn).idempotency.purge(datetime.now(timezone.utc), force=True)
            finally:
                event.remove(engine, "before_cursor_execute", listen)
            return [(sql, explain(conn, sql, params)) for sql, params in captured]
        finally:
            trans.rollback()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--out")
    ap.add_argument("--label-form", choices=("exists", "in"), default=pages.LABEL_FORM)
    a = ap.parse_args(argv)
    pages.LABEL_FORM = a.label_form
    engine = create_engine(a.url, poolclass=NullPool, hide_parameters=True)
    store = Store(engine)
    postgres = engine.dialect.name == "postgresql"
    lines, bad = [], 0
    with engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT version()" if postgres else "SELECT sqlite_version()").scalar()
        counts = {t: conn.exec_driver_sql(f"SELECT COUNT(*) FROM {t}").scalar() for t in BIG_TABLES}  # noqa: S608
    lines.append(f"# {engine.dialect.name} {version}; label filter form: {a.label_form}")
    lines.append("# rows: " + ", ".join(f"{t} {n}" for t, n in counts.items()))
    with store.read() as tx:
        cases = scenarios(tx)
    for name, allowed, fn in cases:
        captured = []

        def listen(_c, _cur, statement, params, _ctx, many):
            if not many:
                captured.append((statement, params))
        times = []
        for i in range(5):
            with store.read() as tx:
                if i == 0:
                    event.listen(engine, "before_cursor_execute", listen)
                t0 = time.perf_counter()
                try:
                    fn(tx)
                finally:
                    if i == 0:
                        event.remove(engine, "before_cursor_execute", listen)
                times.append((time.perf_counter() - t0) * 1000)
        statements = [(s, p) for s, p in captured if s.lstrip().upper().startswith(("SELECT", "WITH"))]
        lines.append("")
        lines.append(f"## {name}: {len(statements)} statement(s), median {statistics.median(times):.1f} ms")
        for s, p in statements:
            with engine.connect() as conn:
                plan = explain(conn, s, p)
            scans = full_scans(plan, postgres, counts)
            verdict = "ok"
            if scans:
                verdict = f"ALLOWED ({allowed}): full scan of {', '.join(scans)}" if allowed else \
                    f"BAD: full scan of {', '.join(scans)}"
                bad += 0 if allowed else 1
            lines.append(f"-- {verdict}")
            lines.append("   " + " ".join(s.split())[:600])
            lines += ["   | " + ln[:WIDTH] for ln in plan.splitlines()]
    lines += ["", "## idempotency purge (500, oldest first; rolled back)"]
    for sql, plan in purge_plan(engine):
        scans = full_scans(plan, postgres, counts)
        lines += [f"-- {'BAD: full scan of ' + ', '.join(scans) if scans else 'ok'}", "   " + " ".join(sql.split())]
        lines += ["   | " + ln[:WIDTH] for ln in plan.splitlines()]
        bad += len(scans)
    engine.dispose()
    text = "\n".join(lines) + f"\n\n# {bad} bad plan(s)\n"
    if a.out:
        Path(a.out).write_text(text)
    print(text)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
