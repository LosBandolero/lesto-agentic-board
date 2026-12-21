"""The Alembic Config, built in code (ADR-0010 §4): no alembic.ini is read or shipped.

    from lesto.storage.migrations.config import make_config
    from alembic import command
    command.upgrade(make_config(url="sqlite:////path/to/db"), "head")

Pass either a URL (env.py then builds an engine with the server's PRAGMAs and transactional DDL) or an open
SQLAlchemy Connection (the caller owns it). The URL goes into Config.attributes, never into the ini-style
main options, so a password with '%' in it needs no escaping and is never echoed by Alembic.
"""
import os
import sys
from pathlib import Path

from alembic.config import Config

from ..pg import lock_key  # noqa: F401 -- the advisory lock keys live with the other Postgres statements
from ..runner import extra_versions

HERE = Path(__file__).resolve().parent

# The server's connection settings, applied to the migration engine too (ADR-0010 §4, A.2). One source: pragmas.py.
from ..pragmas import SQLITE_PRAGMAS  # noqa: E402,F401

# What 0001's verbatim SQLite DDL declares for each logical type in schema.py.
_SQLITE_LEGACY_TYPES = {"VARCHAR": "TEXT", "TEXT": "TEXT", "JSON": "TEXT", "BOOLEAN": "INTEGER",
                        "INTEGER": "INTEGER", "BIGINT": "INTEGER", "FLOAT": "REAL", "REAL": "REAL"}


def _type_name(type_, dialect):
    return type_.compile(dialect=dialect).split("(")[0].split(" ")[0].upper()


def compare_type(ctx, inspected_column, metadata_column, inspected_type, metadata_type):
    """Alembic's compare_type hook. On SQLite, accepts the declared types of 0001's verbatim DDL (TEXT,
    INTEGER, REAL) for the logical types in schema.py (String, JSON, UtcTimestamp, Boolean, Float), as well as
    their own compiled names (what 0002's rebuild declares). True if
    the types differ, False if not, None to use Alembic's own comparison (other dialects)."""
    dialect = ctx.dialect
    if dialect.name != "sqlite":
        return None
    want = _type_name(metadata_type.dialect_impl(dialect), dialect)
    got = _type_name(inspected_type, dialect)
    # 0002 rebuilt every table from Core types (VARCHAR, BOOLEAN, JSON, FLOAT); a table still in 0001's verbatim
    # DDL declares TEXT, INTEGER, REAL. Either spelling is the same column.
    return got not in (want, _SQLITE_LEGACY_TYPES.get(want, want))


def include_object_for(dialect_name):
    """Alembic's include_object hook for one dialect: an object schema.py declares for other dialects only
    (Index(...).ddl_if(dialect=...), such as 0003's pg_trgm indexes) is neither expected nor compared here."""
    def include_object(obj, _name, _type, reflected, _compare_to):
        only = getattr(getattr(obj, "_ddl_if", None), "dialect", None)
        if reflected or only is None:
            return True
        return dialect_name == only if isinstance(only, str) else dialect_name in only
    return include_object


def make_config(url=None, connection=None, stdout=None):
    """stdout receives Alembic's messages and, in offline mode (upgrade --sql), the SQL script."""
    out = stdout or sys.stdout
    cfg = Config(stdout=out, output_buffer=out)
    cfg.set_main_option("script_location", str(HERE))
    locations = [str(HERE / "versions")]
    if extra_versions():
        locations.append(str(Path(extra_versions()).resolve()))
    cfg.set_main_option("version_locations", os.pathsep.join(locations))
    cfg.set_main_option("path_separator", "os")
    if url is not None:
        cfg.attributes["url"] = str(url)
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def script_directory():
    from alembic.script import ScriptDirectory
    return ScriptDirectory.from_config(make_config())
