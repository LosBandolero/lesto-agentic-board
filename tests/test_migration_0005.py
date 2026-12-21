"""Revision 0005_people_notifications (TKT-231): people, person_aliases, person_projects, notification_log.

Runs on the run's dialect (SQLite, or PostgreSQL with LESTO_TEST_DATABASE_URL). Checks the seeded upgrade 0004 ->
0005 (every 0004 row unchanged, the four tables empty), the constraints and cascades, the indexes the notifier's
queries use, and the downgrade back to exactly frozen_0004.
"""
import sys
import unittest

import harness
from harness import ROOT

sys.path.insert(0, str(ROOT))
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from sqlalchemy import delete, exc, insert, inspect, select, text  # noqa: E402

from lesto.storage import engine as engines, frozen_0004, frozen_0005, schema  # noqa: E402
from lesto.storage.migrations.config import compare_type, include_object_for  # noqa: E402
from test_pg_storage import TS, Database  # noqa: E402

PG = harness.DIALECT == "postgresql"
NEW = ("people", "person_aliases", "person_projects", "notification_log")


def drift(conn, metadata):
    ctx = MigrationContext.configure(conn, opts={"compare_type": compare_type,
                                                 "include_object": include_object_for(conn.dialect.name)})
    return compare_metadata(ctx, metadata)


class Revision0005(unittest.TestCase):
    def test_seeded_upgrade_from_0004_and_downgrade(self):
        db = Database(self, target="0004_api_v1")
        t = frozen_0004.frozen_metadata().tables
        engine = db.plain_engine(self)
        with engine.begin() as conn:
            wid = conn.execute(select(t["workflows"].c.id).where(t["workflows"].c.builtin)).scalar()
            conn.execute(insert(t["projects"]), [dict(id=1, key="SU", name="Seed", created_at=TS, updated_at=TS,
                                                      workflow_id=wid)])
            conn.execute(insert(t["tickets"]), [dict(id=1, project_id=1, number=1, title="T", created_at=TS,
                                                     updated_at=TS, status_since=TS)])
            conn.execute(insert(t["events"]), [dict(type="ticket.created", occurred_at=TS, project="SU",
                                                    subject_type="ticket", subject_key="SU-1", request_id="0a1b2c3d",
                                                    data={})])

        def snapshot(meta):
            with engine.connect() as conn:
                return {name: conn.execute(select(*(table.c[c.name] for c in t[name].columns))
                                           .order_by(*table.primary_key.columns)).all()
                        for name, table in meta.tables.items() if name in t}
        before = snapshot(frozen_0004.frozen_metadata())
        db.upgrade("0005_people_notifications")
        self.assertEqual(snapshot(frozen_0005.frozen_metadata()), before, "every 0004 row is unchanged")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT version_num FROM alembic_version")).scalar(),
                             "0005_people_notifications")
            for name in NEW:
                self.assertEqual(conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar(), 0, name)
            insp = inspect(conn)
            self.assertEqual({i["name"] for i in insp.get_indexes("person_projects")}, {"ix_person_projects_project_id"})
            self.assertEqual({i["name"] for i in insp.get_indexes("notification_log")},
                             {"ix_notification_log_person_id_id"})
            self.assertEqual({c["name"] for c in insp.get_unique_constraints("people")}, {"uq_people_name_key"})
            self.assertEqual(drift(conn, frozen_0005.frozen_metadata()), [])

        db.downgrade("0004_api_v1")
        self.assertEqual(snapshot(frozen_0004.frozen_metadata()), before)
        with engine.connect() as conn:
            self.assertEqual(drift(conn, frozen_0004.frozen_metadata()), [])
            self.assertFalse(set(NEW) & set(inspect(conn).get_table_names()))
        db.upgrade("head")

    def test_constraints_and_cascades(self):
        db = Database(self)
        # the app's engine (SQLite foreign keys on); PostgreSQL opens its transactions read-only unless a write is asked for
        engine = db.engine(self).execution_options(**{engines.WRITE_OPTION: True})
        s = schema
        with engine.begin() as conn:
            wid = conn.execute(select(s.workflows.c.id).where(s.workflows.c.builtin)).scalar()
            conn.execute(insert(s.projects), [dict(id=1, key="AA", name="A", created_at=TS, updated_at=TS,
                                                   workflow_id=wid),
                                              dict(id=2, key="BB", name="B", created_at=TS, updated_at=TS,
                                                   workflow_id=wid)])
            pid = conn.execute(insert(s.people).returning(s.people.c.id),
                               dict(name="Maya", name_key=s.name_key("Maya"), telegram_chat_id="1",
                                    created_at=TS)).scalar()
            row = conn.execute(select(s.people)).one()
            self.assertTrue(row.enabled)
            self.assertIsNone(row.cursor_seq)
            conn.execute(insert(s.person_aliases), dict(person_id=pid, alias="M.", alias_key="m."))
            conn.execute(insert(s.person_projects), [dict(person_id=pid, project_id=1),
                                                     dict(person_id=pid, project_id=2)])
            for seq in range(1, 4):
                conn.execute(insert(s.notification_log), dict(person_id=pid, event_seq=seq, outcome="sent",
                                                              created_at=TS))
            self.assertEqual(conn.execute(select(s.notification_log.c.detail)).scalars().first(), "")
        for bad, values in ((s.people, dict(name="MAYA", name_key="maya", telegram_chat_id="2", created_at=TS)),
                            (s.person_aliases, dict(person_id=pid, alias="m.", alias_key="m.")),
                            (s.person_projects, dict(person_id=pid, project_id=1)),
                            (s.person_projects, dict(person_id=999, project_id=1)),
                            (s.notification_log, dict(person_id=999, event_seq=1, outcome="sent", created_at=TS))):
            with self.subTest(table=bad.name), self.assertRaises(exc.IntegrityError), engine.begin() as conn:
                conn.execute(insert(bad), values)
        with engine.begin() as conn:  # deleting a project removes only its owner rows
            conn.execute(delete(s.projects).where(s.projects.c.id == 2))
            self.assertEqual(conn.execute(select(s.person_projects.c.project_id)).scalars().all(), [1])
            conn.execute(delete(s.people).where(s.people.c.id == pid))  # deleting the person removes the rest
            for t in (s.person_aliases, s.person_projects, s.notification_log):
                self.assertEqual(conn.execute(select(text("COUNT(*)")).select_from(t)).scalar(), 0, t.name)
            self.assertEqual(conn.execute(select(text("COUNT(*)")).select_from(s.projects)).scalar(), 1)

    def test_prune_and_owner_queries_use_their_indexes(self):
        db = Database(self)
        engine = db.engine(self)
        s = schema
        with engine.begin() as conn:
            if PG:
                conn.execute(text("SET LOCAL enable_seqscan = off"))
            cut = select(s.notification_log.c.id).where(s.notification_log.c.person_id == 1) \
                .order_by(s.notification_log.c.id.desc()).limit(1).offset(499)
            prune = delete(s.notification_log).where(s.notification_log.c.person_id == 1,
                                                     s.notification_log.c.id < cut.scalar_subquery())
            owners = select(s.person_projects.c.person_id).where(s.person_projects.c.project_id == 1)
            for stmt, index in ((cut, "ix_notification_log_person_id_id"), (prune, "ix_notification_log_person_id_id"),
                                (owners, "ix_person_projects_project_id")):
                sql = str(stmt.compile(conn, compile_kwargs={"literal_binds": True}))
                plan = " ".join(str(r) for r in conn.execute(text(("EXPLAIN " if PG else "EXPLAIN QUERY PLAN ") + sql)))
                self.assertIn(index, plan, sql)


if __name__ == "__main__":
    unittest.main()
