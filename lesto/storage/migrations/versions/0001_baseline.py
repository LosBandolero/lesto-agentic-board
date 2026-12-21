"""Baseline: the schema as it was before Alembic (TKT-137, ADR-0010 §4 and Appendix A.1).

Revision ID: 0001_baseline
Revises: (none)

SQLite: today's SCHEMA, verbatim, one exec_driver_sql per statement inside the revision's BEGIN IMMEDIATE
(never executescript, which commits implicitly), then the built-in Default workflow, exactly as the
server's init_db does on an empty database. A pre-Alembic database is not upgraded through here: the runner
(TKT-68) runs baseline.legacy_prepare() on it, checks it with verify.verify_baseline() and stamps this
revision, so a stamped old database and a fresh one are structurally identical.

Postgres: the frozen DDL in baseline.POSTGRES_STATEMENTS, then the Default workflow.

Everything this revision runs lives in storage/baseline.py, which is frozen: later revisions change
storage/schema.py, never this file or that one.
"""
from alembic import context, op

from lesto.storage import baseline

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    dialect = context.get_context().dialect.name
    if dialect == "sqlite":
        statements = baseline.SQLITE_STATEMENTS
    elif dialect == "postgresql":
        statements = baseline.POSTGRES_STATEMENTS
    else:
        raise NotImplementedError(f"0001_baseline has no DDL for {dialect}")
    if context.is_offline_mode():  # lesto db upgrade --sql: print the DDL for review
        for statement in statements:
            op.execute(statement)
        op.execute(baseline.seed_sql(dialect))
        return
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)
    if dialect == "sqlite":
        baseline.seed_default_workflow(
            lambda sql, params=None: bind.exec_driver_sql(sql, params) if params else bind.exec_driver_sql(sql))
    else:
        bind.exec_driver_sql(baseline.seed_sql(dialect))


def downgrade():
    """Development only: drops every table, children first. Lesto never downgrades by itself."""
    for table in reversed(baseline.TABLES):
        op.drop_table(table)
