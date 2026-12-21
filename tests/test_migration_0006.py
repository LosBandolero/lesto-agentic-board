"""Revision 0006_accounts (TKT-242, ADR-0017): users, sessions and tokens.user_id.

Runs on the run's dialect (SQLite, or PostgreSQL with LESTO_TEST_DATABASE_URL). Checks the seeded upgrade 0005 ->
0006 (every 0005 row unchanged, existing tokens untouched and still service tokens), that an upgraded and a freshly
built database have the same structure, the constraints and cascades, the downgrade back to exactly frozen_0005,
and the users, sessions and tokens repositories.
"""
import sys
import unittest

import harness
from harness import ROOT

sys.path.insert(0, str(ROOT))
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from sqlalchemy import delete, exc, insert, inspect, select, text  # noqa: E402

from lesto.storage import engine as engines, frozen_0005, frozen_0006, schema  # noqa: E402
from lesto.storage.migrations.config import compare_type, include_object_for  # noqa: E402
from lesto.storage.repos.sessions import LastSeenBuffer  # noqa: E402
from lesto.storage.repos.users import UnknownUser, UsernameTaken  # noqa: E402
from lesto.storage.store import SYSTEM  # noqa: E402
from test_pg_storage import TS, Database  # noqa: E402

PG = harness.DIALECT == "postgresql"
LATER = "2026-12-01T00:00:00Z"
LATEST = "2026-12-02T00:00:00Z"


def drift(conn, metadata):
    ctx = MigrationContext.configure(conn, opts={"compare_type": compare_type,
                                                 "include_object": include_object_for(conn.dialect.name)})
    return compare_metadata(ctx, metadata)


def structure(conn):
    """Everything an upgraded and a fresh database must agree on, by name."""
    insp = inspect(conn)
    out = {}
    for t in sorted(insp.get_table_names()):
        if t == "alembic_version":
            continue
        out[t] = {
            "columns": [(c["name"], str(c["type"]).split("(")[0], c["nullable"], c["primary_key"] if "primary_key" in c else None)
                        for c in insp.get_columns(t)],
            "pk": (insp.get_pk_constraint(t)["name"], insp.get_pk_constraint(t)["constrained_columns"]),
            "fks": sorted((f["name"], tuple(f["constrained_columns"]), f["referred_table"],
                           (f.get("options") or {}).get("ondelete")) for f in insp.get_foreign_keys(t)),
            "uqs": sorted((u["name"], tuple(u["column_names"])) for u in insp.get_unique_constraints(t)),
            "cks": sorted(c["name"] for c in insp.get_check_constraints(t)),
            "ixs": sorted((i["name"], tuple(i["column_names"]), bool(i["unique"])) for i in insp.get_indexes(t)),
        }
    return out


class Revision0006(unittest.TestCase):
    def test_seeded_upgrade_with_existing_tokens_and_downgrade(self):
        db = Database(self, target="0005_people_notifications")
        t = frozen_0005.frozen_metadata().tables
        engine = db.plain_engine(self)
        with engine.begin() as conn:
            wid = conn.execute(select(t["workflows"].c.id).where(t["workflows"].c.builtin)).scalar()
            conn.execute(insert(t["projects"]), [dict(id=1, key="SU", name="Seed", created_at=TS, updated_at=TS,
                                                      workflow_id=wid)])
            conn.execute(insert(t["people"]), [dict(name="Maya", name_key="maya", telegram_chat_id="1",
                                                    created_at=TS)])
            for row in (dict(id=1, name="ci", secret_hash="a" * 64, scope="write", principal="ci", agent="runner",
                             created_at=TS, last_used_at=LATER),
                        dict(id=2, name="old", secret_hash="b" * 64, scope="admin", principal="owner", created_at=TS,
                             expires_at=LATER, revoked_at=LATEST),
                        dict(id=7, name="gap", secret_hash="c" * 64, scope="read", principal="viewer",
                             created_at=TS)):
                conn.execute(insert(t["tokens"]), row)

        if PG:  # explicit ids leave the identity where it was: move it past them, as a real database's would be
            with engine.begin() as conn:
                conn.execute(text("SELECT setval(pg_get_serial_sequence('tokens', 'id'), 7)"))

        def snapshot(meta):
            with engine.connect() as conn:
                return {name: conn.execute(select(*(t[name].c[c.name] for c in t[name].columns))
                                           .order_by(*table.primary_key.columns)).all()
                        for name, table in meta.tables.items() if name in t}
        before = snapshot(frozen_0005.frozen_metadata())
        db.upgrade("0006_accounts")
        self.assertEqual(snapshot(frozen_0006.frozen_metadata()), before,
                         "every 0005 row is unchanged, tokens included: same ids, same values")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT version_num FROM alembic_version")).scalar(),
                             "0006_accounts")
            for name in ("users", "sessions"):
                self.assertEqual(conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar(), 0, name)
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM tokens WHERE user_id IS NOT NULL")).scalar(), 0,
                             "every existing token stays a service token")
            self.assertEqual(drift(conn, schema.metadata), [])
            if not PG:  # nothing references tokens, and nothing is left behind by the rebuild
                refs = [r for name in inspect(conn).get_table_names()
                        for r in inspect(conn).get_foreign_keys(name) if r["referred_table"] == "tokens"]
                self.assertEqual(refs, [])
                self.assertFalse([n for n in inspect(conn).get_table_names() if n.startswith("_alembic_tmp")])
        with engine.begin() as conn:  # the next token id follows the highest existing one
            new = conn.execute(insert(schema.tokens).returning(schema.tokens.c.id),
                               dict(name="n", secret_hash="d" * 64, scope="read", principal="p", created_at=TS)).scalar()
            self.assertGreater(new, 7)

        db.downgrade("0005_people_notifications")
        with engine.connect() as conn:
            self.assertEqual(drift(conn, frozen_0005.frozen_metadata()), [])
            self.assertFalse({"users", "sessions"} & set(inspect(conn).get_table_names()))
            self.assertNotIn("user_id", {c["name"] for c in inspect(conn).get_columns("tokens")})
        db.upgrade("head")
        with engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM tokens")).scalar(), 4)

    def test_upgraded_and_fresh_databases_have_the_same_structure(self):
        upgraded = Database(self, target="0005_people_notifications")
        upgraded.upgrade("head")
        fresh = Database(self)
        with upgraded.plain_engine(self).connect() as a, fresh.plain_engine(self).connect() as b:
            sa, sb = structure(a), structure(b)
            self.assertEqual(sa, sb)
            self.assertEqual(sa["tokens"]["fks"], [("fk_tokens_user_id_users", ("user_id",), "users", None)])
            self.assertEqual(sa["tokens"]["uqs"], [("uq_tokens_secret_hash", ("secret_hash",))])
            self.assertEqual(sa["tokens"]["cks"], ["ck_tokens_scope"])
            self.assertIn(("ix_tokens_user_id", ("user_id",), False), sa["tokens"]["ixs"])
            self.assertEqual(sa["sessions"]["fks"], [("fk_sessions_user_id_users", ("user_id",), "users", "CASCADE")])
            self.assertEqual(sa["users"]["uqs"], [("uq_users_username_key", ("username_key",))])
            self.assertEqual(sa["users"]["cks"], ["ck_users_role", "ck_users_username"])
            # PostgreSQL also lists a UNIQUE constraint's index (uq_sessions_token_hash); SQLite an autoindex
            self.assertEqual({i[0] for i in sa["sessions"]["ixs"] if i[0].startswith("ix_")}, {"ix_sessions_user_id"})
            self.assertEqual(drift(a, schema.metadata), [])
            self.assertEqual(drift(b, schema.metadata), [])

    def test_constraints_and_cascades(self):
        db = Database(self)
        # the app's engine (SQLite foreign keys on); PostgreSQL opens its transactions read-only unless a write is asked for
        engine = db.engine(self).execution_options(**{engines.WRITE_OPTION: True})
        s = schema
        user = dict(username="Alice", username_key="alice", password_hash="scrypt$x", role="member",
                    created_at=TS, password_changed_at=TS)
        with engine.begin() as conn:
            uid = conn.execute(insert(s.users).returning(s.users.c.id), user).scalar()
            row = conn.execute(select(s.users)).one()
            self.assertFalse(row.must_change_password)
            self.assertEqual(row.display_name, "")
            self.assertIsNone(row.disabled_at)
            conn.execute(insert(s.sessions), [dict(token_hash="h" * 64, user_id=uid, created_at=TS, last_seen_at=TS,
                                                   expires_at=LATER)])
            conn.execute(insert(s.tokens), dict(name="mine", secret_hash="t" * 64, scope="read", principal="alice",
                                                created_at=TS, user_id=uid))
        for bad, values in ((s.users, {**user, "username": "ALICE", "username_key": "alice"}),
                            (s.users, {**user, "username": "bob", "username_key": "bob", "role": "root"}),
                            (s.users, {**user, "username": "", "username_key": "x"}),
                            (s.users, {**user, "username": "x", "username_key": ""}),
                            (s.sessions, dict(token_hash="h" * 64, user_id=uid, created_at=TS, last_seen_at=TS,
                                              expires_at=LATER)),
                            (s.sessions, dict(token_hash="i" * 64, user_id=999, created_at=TS, last_seen_at=TS,
                                              expires_at=LATER)),
                            (s.tokens, dict(name="x", secret_hash="u" * 64, scope="read", principal="p",
                                            created_at=TS, user_id=999))):
            with self.subTest(table=bad.name, values=values), self.assertRaises(exc.IntegrityError), engine.begin() as conn:
                conn.execute(insert(bad), values)
        with self.assertRaises(exc.IntegrityError), engine.begin() as conn:  # NO ACTION: a user with a token stays
            conn.execute(delete(s.users).where(s.users.c.id == uid))
        with engine.begin() as conn:
            conn.execute(delete(s.tokens))
            conn.execute(delete(s.users).where(s.users.c.id == uid))  # sessions go with the user
            self.assertEqual(conn.execute(select(text("COUNT(*)")).select_from(s.sessions)).scalar(), 0)

    def test_probes_use_their_indexes(self):
        db = Database(self)
        engine = db.engine(self)
        s = schema
        with engine.begin() as conn:
            if PG:
                conn.execute(text("SET LOCAL enable_seqscan = off"))
            for stmt, index in (
                    (select(s.sessions.c.id).where(s.sessions.c.token_hash == "x" * 64), "uq_sessions_token_hash"),
                    (select(s.sessions.c.id).where(s.sessions.c.user_id == 1), "ix_sessions_user_id"),
                    (select(s.tokens.c.id).where(s.tokens.c.user_id == 1), "ix_tokens_user_id"),
                    (select(s.users.c.id).where(s.users.c.username_key == "a"), "uq_users_username_key")):
                sql = str(stmt.compile(conn, compile_kwargs={"literal_binds": True}))
                plan = " ".join(str(r) for r in conn.execute(text(("EXPLAIN " if PG else "EXPLAIN QUERY PLAN ") + sql)))
                # SQLite names a UNIQUE constraint's autoindex, not the constraint
                self.assertTrue(index in plan or "sqlite_autoindex" in plan, f"{sql}: {plan}")


class AccountRepositories(unittest.TestCase):
    def setUp(self):
        self.store = Database(self).store(self)

    def test_users(self):
        with self.store.write(SYSTEM) as tx:
            u = tx.users
            self.assertEqual((u.count(), u.admin_count_active()), (0, 0))
            alice = u.create("Alice", "scrypt$x", "admin", TS, display_name="Alice A.", must_change_password=True)
            bob = u.create("bob", "pbkdf2_sha256$y", "viewer", TS)
            with self.assertRaises(UsernameTaken):
                u.create("ALICE", "h", "member", TS)
            with self.assertRaises(ValueError):
                u.create("carl", "h", "root", TS)
            self.assertEqual((u.count(), u.admin_count_active()), (2, 1))
            row = u.by_username_key("alice")
            self.assertEqual((row["id"], row["username"], row["password_hash"], row["must_change_password"],
                              row["created_at"], row["password_changed_at"], row["disabled_at"]),
                             (alice, "Alice", "scrypt$x", True, TS, TS, None))
            self.assertIsNone(u.by_username_key("nobody"))
            self.assertNotIn("password_hash", u.by_id(alice))
            self.assertEqual(u.by_id(alice, with_hash=True)["password_hash"], "scrypt$x")
            self.assertEqual([x["username"] for x in u.list()], ["Alice", "bob"])
            self.assertTrue(all("password_hash" not in x for x in u.list()))
            u.set_password(bob, "scrypt$new", LATER, must_change=False)
            self.assertEqual(u.by_id(alice, with_hash=True)["must_change_password"], True)
            b = u.by_id(bob, with_hash=True)
            self.assertEqual((b["password_hash"], b["password_changed_at"], b["created_at"]), ("scrypt$new", LATER, TS))
            u.upgrade_hash(bob, "scrypt$stronger")
            self.assertEqual(u.by_id(bob, with_hash=True)["password_changed_at"], LATER)
            u.set_role(bob, "member")
            u.set_display_name(bob, "Bob")
            u.set_disabled(alice, LATER)
            self.assertEqual(u.by_id(alice)["disabled_at"], LATER)
            self.assertEqual(u.admin_count_active(), 0)
            u.set_disabled(alice, None)
            self.assertEqual((u.by_id(bob)["role"], u.by_id(bob)["display_name"], u.admin_count_active()),
                             ("member", "Bob", 1))
            with self.assertRaises(UnknownUser):
                u.set_role(999, "admin")
            with self.assertRaises(ValueError):
                u.set_role(bob, "root")

    def test_sessions(self):
        with self.store.write(SYSTEM) as tx:
            alice = tx.users.create("alice", "h", "member", TS)
            bob = tx.users.create("bob", "h", "viewer", TS)
            tx.users.set_disabled(bob, LATER)
            s1 = tx.sessions.create("a" * 64, alice, TS, LATER)
            s2 = tx.sessions.create("b" * 64, alice, TS, LATER)
            s3 = tx.sessions.create("c" * 64, bob, TS, "2026-01-02T00:00:00Z")
            got = tx.sessions.by_hash_with_user("a" * 64)
            self.assertEqual(got, dict(id=s1, user_id=alice, created_at=TS, last_seen_at=TS, expires_at=LATER,
                                       username="alice", display_name="", role="member", must_change_password=False,
                                       user_disabled_at=None))
            self.assertEqual(tx.sessions.by_hash_with_user("c" * 64)["user_disabled_at"], LATER)
            self.assertIsNone(tx.sessions.by_hash_with_user("z" * 64))
            tx.sessions.flush_last_seen({s1: LATEST, s2: TS})
            tx.sessions.flush_last_seen({s1: LATER})  # never backwards
            self.assertEqual(tx.sessions.by_hash_with_user("a" * 64)["last_seen_at"], LATEST)
            self.assertEqual(tx.sessions.prune(now="2026-06-01T00:00:00Z", idle_cutoff="2025-01-01T00:00:00Z"), 1)
            self.assertIsNone(tx.sessions.by_hash_with_user("c" * 64))
            self.assertEqual(tx.sessions.prune(now=TS, idle_cutoff=LATEST), 1, "s2 idle since TS")
            s4 = tx.sessions.create("d" * 64, alice, TS, LATER)
            self.assertEqual(tx.sessions.delete_for_user(alice, except_id=s4), 1)
            self.assertTrue(tx.sessions.delete_by_hash("d" * 64))
            self.assertFalse(tx.sessions.delete_by_hash("d" * 64))
            tx.sessions.create("e" * 64, alice, TS, LATER)
            tx.sessions.create("f" * 64, bob, TS, LATER)
            self.assertEqual(tx.sessions.delete_all(), 2)
        self.assertEqual((s2, s3) and True, True)

    def test_last_seen_buffer(self):
        now = [0.0]
        buf = LastSeenBuffer(interval=10, clock=lambda: now[0])
        buf.note(1, TS)
        buf.note(1, LATER)
        buf.note(1, TS)
        self.assertEqual(buf.pending(), {1: LATER})
        self.assertIsNone(buf.take_if_due())
        now[0] = 11
        taken = buf.take_if_due()
        self.assertEqual(len(taken), 1)
        self.assertEqual(buf.pending(), {})
        buf.restore(taken)
        self.assertEqual(buf.pending(), {1: LATER})

    def test_tokens_with_owners(self):
        with self.store.write(SYSTEM) as tx:
            alice = tx.users.create("alice", "h", "member", TS)
            tx.users.set_disabled(alice, LATER)
            mine = tx.tokens.create("mine", "m" * 64, "admin", "alice", TS, user_id=alice)
            svc = tx.tokens.create("ci", "s" * 64, "write", "Build-Bot", TS)
            got = tx.tokens.by_hash_with_owner("m" * 64)
            self.assertEqual((got["id"], got["user_id"], got["owner_username"], got["owner_role"],
                              got["owner_disabled_at"], got["scope"]), (mine, alice, "alice", "member", LATER, "admin"))
            got = tx.tokens.by_hash_with_owner("s" * 64)
            self.assertEqual((got["user_id"], got["owner_username"], got["owner_role"], got["owner_disabled_at"]),
                             (None, None, None, None))
            self.assertIsNone(tx.tokens.by_hash_with_owner("x" * 64))
            self.assertNotIn("user_id", tx.tokens.by_hash("m" * 64), "the legacy shape is unchanged")
            self.assertEqual([r["id"] for r in tx.tokens.list_for_user(alice)], [mine])
            self.assertTrue(tx.tokens.service_principal_exists("build-bot"))
            self.assertFalse(tx.tokens.service_principal_exists("alice"), "a user's token is not a service token")
            self.assertEqual(svc, svc)


if __name__ == "__main__":
    unittest.main()
