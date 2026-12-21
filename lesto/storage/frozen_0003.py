"""Revision 0003_search_pg_trgm's tables, frozen (ADR-0010 Appendix A.1). DO NOT EDIT after merge.

0003 adds two Postgres-only GIN trigram indexes to 0002's tables and changes nothing else, so this is
frozen_0002 (itself frozen) plus those indexes. It seeds the next revision's upgrade test, and a test keeps
schema.metadata equal to it while the head is 0003.
"""
from sqlalchemy import Index

from . import frozen_0002

REVISION = "0003_search_pg_trgm"


def frozen_metadata():
    """The 0003 tables on a fresh MetaData each call."""
    m = frozen_0002.frozen_metadata()
    tickets = m.tables["tickets"]
    for column in ("title", "description"):
        Index(f"ix_tickets_{column}_trgm", tickets.c[column], postgresql_using="gin",
              postgresql_ops={column: "gin_trgm_ops"}).ddl_if(dialect="postgresql")
    return m
