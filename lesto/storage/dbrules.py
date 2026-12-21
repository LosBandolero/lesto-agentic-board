"""The database choice rules of the setup wizard (TKT-193; ADR-0013 §5; ADR-0010 §1, §4, §6). The wizard
(`lesto setup`, TKT-196) calls these functions and prints what they return; it holds no database rule of its own.
Spec and the full message catalogue: docs/operations/wizard-database-rules.md.

What is here, and nothing more:

- check_postgres(params): the connection test. Read-only, in this order: input rules, driver, connect (every
  failure classified into one fixed message), server version >= 15, no transaction-mode pooler, the role's rights
  (CREATE on its schema, superuser warned), UTF8, the database's state (empty, or Lesto's own at a revision this
  code knows, never a foreign one), pg_trgm, durability settings, TLS in use. It never writes: no DDL, no
  CREATE EXTENSION. The tables are made by Alembic at the server's first start (ADR-0010 §4), not here.
- check_sqlite(data_dir, service_user): the SQLite choice. The data dir is writable by the service account, an
  existing database is Lesto's and not newer than this code, enough disk, WAL + synchronous=FULL are the
  server's connect hook's business and are never touched here.
- check_switch(...): choosing PostgreSQL on a machine whose data dir already holds a used SQLite board is
  refused until the operator acknowledges it, and points at docs/runbooks/move-to-postgres.md. Data is never moved.
- build_database_url(), setup_sql(), default_sslmode(), validate_postgres_params(): the pieces the wizard writes
  into config.env and shows when the database or role is missing.

Every check returns a DbCheck: `problems` (blocking, each with a code, a fixed message and a fix line),
`warnings` (strings), `facts` (what the wizard shows or records) and `exit_code` (ADR-0013 §5: 0 ok, 2 refused,
3 the connection test failed). Messages name the host, port, user and database the operator typed, never the
password; the password is scrubbed from any driver text that reaches a message.

Stdlib only at import. psycopg, SQLAlchemy and Alembic are imported inside the functions that need them (the
zip bundles all three; a checkout without psycopg gets the driver-missing message, not a traceback).
"""
import contextlib
import fcntl
import ipaddress
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from . import dbconfig
from .dbconfig import PG_DRIVER_HINT, SSLMODES, WEAK_SSLMODES

MOVE_RUNBOOK = "docs/runbooks/move-to-postgres.md"
MIN_PG_VERSION = 150000          # the same as pgserver.MIN_SERVER_VERSION, kept here so import stays stdlib
POOL_NEED = 13                   # LESTO_DB_POOL_SIZE default 10, plus the lease and two for a migration
MIN_FREE_BYTES = 100 * 1024 * 1024
DEFAULT_PG_PORT = 5432
DEFAULT_PG_NAME = "lesto"
DEFAULT_PG_USER = "lesto"
CONNECT_TIMEOUT = 10
EXTENSION = "pg_trgm"
OPCLASS = "gin_trgm_ops"
APPLICATION_NAME = "lesto-setup"
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")
_HOSTNAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")

REFUSED, FAILED = "refused", "failed"  # Problem.kind: exit code 2 or 3


@dataclass(frozen=True)
class Problem:
    code: str       # stable id, for tests and the wizard's own branching
    message: str    # one line, fixed wording per code (see the doc's catalogue)
    fix: str = ""   # one line: what to do about it
    kind: str = FAILED

    def line(self):
        return self.message + (f" {self.fix}" if self.fix else "")


@dataclass
class DbCheck:
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    steps: list = field(default_factory=list)  # (name, ok, note): the wizard's "ok  connected" lines

    @property
    def ok(self):
        return not self.problems

    @property
    def exit_code(self):
        """ADR-0013 §5: 0 fine, 2 refused (bad input, a foreign or newer database, a running instance), 3 the
        connection test failed."""
        if not self.problems:
            return 0
        return 2 if any(p.kind == REFUSED for p in self.problems) else 3

    def add(self, problem):
        self.problems.append(problem)
        return problem

    def step(self, name, ok, note=""):
        self.steps.append((name, ok, note))


# ---------------------------------------------------------------- PostgreSQL parameters

@dataclass(frozen=True)
class PgParams:
    host: str
    port: int = DEFAULT_PG_PORT
    name: str = DEFAULT_PG_NAME
    user: str = DEFAULT_PG_USER
    password: str = field(default=None, repr=False)
    sslmode: str = None       # None: default_sslmode(host)
    sslrootcert: str = None   # a file, or "system" (libpq 16+); needed for verify-ca and verify-full

    def __post_init__(self):
        if isinstance(self.host, str) and self.host != self.host.strip():
            object.__setattr__(self, "host", self.host.strip())  # one value for validation, the URL and connect()

    @property
    def effective_sslmode(self):
        return self.sslmode or default_sslmode(self.host)

    @property
    def is_socket(self):
        return str(self.host or "").startswith("/")

    @property
    def where(self):
        return f"{self.host}" if self.is_socket else f"{self.host}:{self.port}"


def default_sslmode(host):
    """ADR-0013 §5: `prefer` for a local host (a Unix socket, localhost, loopback), `require` for any other."""
    return "prefer" if dbconfig._is_local(host) else "require"


def validate_postgres_params(p):
    """The input rules: a list of Problems (kind refused, code bad_input), empty when the answers are usable.
    Checked before anything connects. Identifiers are limited to letters, digits, `_` and `-` (a leading letter
    or `_`, up to 63) so that the SQL the wizard prints and the URL it writes never need escaping tricks."""
    out = []

    def bad(message, fix=""):
        out.append(Problem("bad_input", message, fix, REFUSED))

    host = (p.host or "").strip()
    if not host:
        bad("The PostgreSQL host is empty.", "Give a host name, an IP address, or a socket directory such as /var/run/postgresql.")
    elif host.startswith("/"):
        if "\x00" in host or "\n" in host:
            bad("The PostgreSQL socket directory has a control character in it.")
    elif not _valid_host(host):
        bad(f"'{host[:60]}' is not a valid host name or IP address.", "Use letters, digits, '.' and '-', or an IP address.")
    if not isinstance(p.port, int) or isinstance(p.port, bool) or not 0 < p.port < 65536:
        bad("The PostgreSQL port must be a number from 1 to 65535.")
    for what, value in (("database name", p.name), ("user name", p.user)):
        if not _IDENT.match(value or ""):
            bad(f"The PostgreSQL {what} must start with a letter or '_' and use only letters, digits, '_' and '-' "
                "(up to 63 characters).")
    if not p.password:
        bad("The PostgreSQL password is empty.", "Lesto always connects with a password; set one on the role.")
    elif any(c in p.password for c in "\r\n\x00"):
        bad("The PostgreSQL password must be one line (no line break or NUL).")
    mode = p.sslmode
    if mode is not None and mode not in SSLMODES:
        bad(f"sslmode must be one of {', '.join(SSLMODES)}.")
    if p.effective_sslmode in ("verify-ca", "verify-full"):
        root = p.sslrootcert
        if not root:
            bad(f"sslmode={p.effective_sslmode} needs the CA certificate that signed the server's.",
                "Give sslrootcert as a file path (the provider's CA bundle), or 'system' for the operating system's CAs.")
        elif root != "system":
            path = Path(root)
            if not path.is_absolute():
                bad("sslrootcert must be an absolute path (or 'system').")
            elif not path.is_file():
                bad(f"The sslrootcert file {root} does not exist or is not a file.")
            elif not os.access(path, os.R_OK):
                bad(f"The sslrootcert file {root} is not readable.")
    elif p.sslrootcert and p.sslrootcert != "system" and not Path(p.sslrootcert).is_absolute():
        bad("sslrootcert must be an absolute path (or 'system').")
    return out


def _valid_host(host):
    try:
        ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
        return True
    except ValueError:
        return bool(_HOSTNAME.match(host)) and ".." not in host


def build_database_url(p):
    """The LESTO_DATABASE_URL to write into config.env: no password (that goes to the password file, ADR-0013
    §5), sslmode always explicit, sslrootcert when given. It round-trips through dbconfig.resolve()."""
    user = quote(p.user, safe="")
    name = quote(p.name, safe="")
    query = [("sslmode", p.effective_sslmode)]
    if p.sslrootcert:
        query.append(("sslrootcert", p.sslrootcert))
    if p.is_socket:  # libpq: an empty authority and the socket directory as the host option
        query = [("host", p.host)] + query
        return f"postgresql://{user}@/{name}?" + "&".join(f"{k}={quote(v, safe='/')}" for k, v in query)
    host = f"[{p.host.strip('[]')}]" if ":" in p.host else p.host
    return (f"postgresql://{user}@{host}:{p.port}/{name}?"
            + "&".join(f"{k}={quote(v, safe='/')}" for k, v in query))


def quote_ident(name):
    """A PostgreSQL identifier in double quotes, for the SQL the wizard prints (validated names need no more)."""
    return '"' + str(name).replace('"', '""') + '"'


PASSWORD_PLACEHOLDER = "<choose a strong password>"


def setup_sql(user=DEFAULT_PG_USER, database=DEFAULT_PG_NAME, mode="owner"):
    """Copy-paste SQL that makes the role and the database Lesto needs (docs/operations/postgres.md §3). The
    password is a placeholder, never a real one.

    mode "owner":  the role owns a database of its own (the simple, recommended setup; as a superuser or a role
                   with CREATEROLE and CREATEDB).
    mode "schema": the database exists and the role may not own it: Lesto gets a schema of its own (as the
                   database owner)."""
    u, d = quote_ident(user), quote_ident(database)
    if mode == "owner":
        return (f"-- as a superuser, or a role with CREATEROLE and CREATEDB\n"
                f"CREATE ROLE {u} LOGIN PASSWORD '{PASSWORD_PLACEHOLDER}';\n"
                f"CREATE DATABASE {d} OWNER {u} ENCODING 'UTF8' TEMPLATE template0;\n"
                f"-- optional hardening: no other role may connect unless granted\n"
                f"-- REVOKE CONNECT ON DATABASE {d} FROM PUBLIC;\n")
    if mode == "schema":
        return (f"-- as the owner of database {database}, connected to it (\\c {database})\n"
                f"CREATE ROLE {u} LOGIN PASSWORD '{PASSWORD_PLACEHOLDER}';\n"
                f"GRANT CONNECT ON DATABASE {d} TO {u};\n"
                f"CREATE EXTENSION IF NOT EXISTS {EXTENSION};\n"
                f"CREATE SCHEMA {u} AUTHORIZATION {u};\n"
                f"ALTER ROLE {u} IN DATABASE {d} SET search_path = {u}, public;\n")
    raise ValueError("mode is 'owner' or 'schema'")


def trgm_sql(database=DEFAULT_PG_NAME):
    return f"-- as the database owner or a superuser, connected to {database}\nCREATE EXTENSION IF NOT EXISTS {EXTENSION};\n"


# ---------------------------------------------------------------- the messages

def _m(code, message, fix="", kind=FAILED):
    return Problem(code, message, fix, kind)


def driver_missing():
    return _m("driver_missing", PG_DRIVER_HINT,
              "In a Lesto zip the driver is bundled, so this install is damaged: unpack the zip again.")


def classify_connect_error(exc, p, scrub=None):
    """One Problem for an error from the driver's connect() (or, as connection_failed, anything unknown).
    Matches libpq's wording and SQLSTATEs; the driver's own text never reaches the message except, scrubbed and
    cut, in the catch-all."""
    scrub = scrub or dbconfig.scrubber(dbconfig.secret_forms(p.password))
    raw = " ".join(str(exc).split())
    low = raw.lower()
    state = getattr(exc, "sqlstate", None) or getattr(getattr(exc, "diag", None), "sqlstate", None)
    where, who, db = p.where, p.user, p.name
    if any(s in low for s in ("could not translate host name", "failed to resolve host", "name or service not known",
                              "nodename nor servname", "temporary failure in name resolution",
                              "no address associated")):
        return _m("host_unresolved", f"Cannot find a host called '{p.host}': the name does not resolve.",
                  "Check the spelling, or use the IP address.")
    if "root certificate file" in low and ("does not exist" in low or "no such file" in low):
        if p.sslrootcert == "system":  # libpq 16 added sslrootcert=system; an older one looks for a file called that
            return _m("tls_rootcert_missing", "This libpq does not support sslrootcert=system (it is older than 16).",
                      "Give the CA bundle's absolute path instead (/etc/ssl/certs/ca-certificates.crt on Debian and "
                      "Ubuntu, /etc/pki/tls/certs/ca-bundle.crt on RHEL, /etc/ssl/cert.pem on macOS).")
        return _m("tls_rootcert_missing", f"The sslrootcert file {p.sslrootcert or '(default)'} does not exist.",
                  "Give the CA bundle's absolute path, or 'system'.")
    if (state == "28P01" or "password authentication failed" in low or "no password supplied" in low
            or ("scram" in low and "failed" in low) or ("role" in low and "does not exist" in low)):
        return _m("auth_failed", f"The server at {where} rejected the user name or password for user '{who}'.",
                  "Check both; the server does not say which one is wrong.")
    if "no pg_hba.conf entry" in low or "pg_hba.conf rejects" in low or state == "28000":
        return _m("no_hba", f"The server at {where} has no pg_hba.conf rule that lets user '{who}' connect to "
                            f"database '{db}' from this machine with sslmode={p.effective_sslmode}.",
                  "Ask the administrator to add one (hostssl for TLS), then reload PostgreSQL.")
    if state == "3D000" or ("database" in low and "does not exist" in low):
        return _m("database_missing", f"The database '{db}' does not exist on {where}.",
                  "Create it first (the wizard can show the SQL), then retry.")
    if "does not support ssl" in low or "ssl is not enabled" in low or "server does not support ssl" in low:
        return _m("tls_unsupported", f"The server at {where} does not offer TLS, and sslmode={p.effective_sslmode} "
                                     "requires it.",
                  "Enable ssl on the server, or (only on a trusted network) choose sslmode=prefer.")
    if any(s in low for s in ("certificate verify failed", "unable to get local issuer", "self-signed",
                              "self signed", "does not match host name", "certificate has expired",
                              "tlsv1 alert", "ssl error", "ssl syscall", "certificate")):
        return _m("tls_untrusted", f"The server's TLS certificate at {where} was not accepted "
                                   f"(sslmode={p.effective_sslmode}).",
                  "Give sslrootcert the CA that signed it, and a host name that is in the certificate.")
    if state == "53300" or "too many clients" in low or "remaining connection slots" in low:
        return _m("too_many_connections", f"The server at {where} has no free connection slot for '{who}'.",
                  "Raise max_connections or the role's CONNECTION LIMIT (Lesto needs 13 per server).")
    if state == "57P03" or "starting up" in low or "in recovery mode" in low:
        return _m("server_starting", f"The server at {where} is starting up or in recovery.", "Retry in a minute.")
    if state == "42501" or "permission denied for database" in low or "not have connect privilege" in low:
        return _m("no_connect", f"User '{who}' may not connect to database '{db}'.",
                  f"As the owner: GRANT CONNECT ON DATABASE {quote_ident(db)} TO {quote_ident(who)};")
    if p.is_socket and ("no such file" in low or "connection refused" in low):
        return _m("connection_refused", f"There is no PostgreSQL socket in {p.host}.",
                  "Check the directory (often /var/run/postgresql, or /tmp) and that PostgreSQL is running.")
    if "connection refused" in low:
        return _m("connection_refused", f"Nothing accepts connections at {where}: connection refused.",
                  "Check that PostgreSQL is running there and listens on that address (listen_addresses), and the firewall.")
    if any(s in low for s in ("timeout expired", "timed out", "no route to host", "network is unreachable",
                              "host is unreachable")):
        return _m("host_unreachable", f"No answer from {where} within {CONNECT_TIMEOUT} seconds.",
                  "Check the host, the port and the firewall or security group.")
    detail = scrub(raw)[:160] or type(exc).__name__
    return _m("connection_failed", f"Could not connect to {where}: {detail}",
              "Check the settings above; the server log of the database has more.")


def _too_old(num):
    from .pgserver import version_problem
    return version_problem(num)


# ---------------------------------------------------------------- the PostgreSQL connection test

def _psycopg():
    """The psycopg module, or None when it is missing or older than 3.1."""
    try:
        import psycopg
    except ImportError:
        return None
    try:
        dbconfig.check_driver(dbconfig.DatabaseConfig(type="postgresql", source="wizard"))
    except dbconfig.ConfigError:
        return None
    return psycopg


def connect_postgres(p, psycopg_module):
    """An autocommit psycopg connection with the wizard's parameters (keywords, not a string: nothing to escape).
    libpq's PG* variables only fill what is not given here."""
    kwargs = dict(host=p.host, dbname=p.name, user=p.user, password=p.password, sslmode=p.effective_sslmode,
                  connect_timeout=CONNECT_TIMEOUT, application_name=APPLICATION_NAME, autocommit=True)
    if not p.is_socket:
        kwargs["port"] = p.port
    if p.sslrootcert:
        kwargs["sslrootcert"] = p.sslrootcert
    return psycopg_module.connect(**kwargs)


def check_postgres(p, *, connect=None, driver=None):
    """The connection test and every PostgreSQL rule, against the database `p` names. Read-only.

    `connect(p)` and `driver` are test seams: a callable returning a psycopg-like connection, and the module
    whose Error classes mark driver errors. By default the real psycopg is used."""
    result = DbCheck()
    for problem in validate_postgres_params(p):
        result.add(problem)
    if result.problems:
        return result
    if connect is None:
        driver = _psycopg()
        if driver is None:
            result.add(driver_missing())
            result.step("driver", False, "psycopg 3.1+ missing")
            return result
        connect = lambda params: connect_postgres(params, driver)  # noqa: E731
    result.step("driver", True)
    scrub = dbconfig.scrubber(dbconfig.secret_forms(p.password))
    try:
        conn = connect(p)
    except Exception as e:  # noqa: BLE001 -- classified; the driver's text never goes on unscrubbed
        problem = classify_connect_error(e, p, scrub)
        result.add(problem)
        result.step("connect", False, problem.code)
        return result
    try:
        result.step("connect", True, p.where)
        _checks(conn, p, result, scrub)
    finally:
        with contextlib.suppress(Exception):
            conn.close()
    return result


def _one(conn, sql, params=None):
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def _checks(conn, p, result, scrub):
    who, db = quote_ident(p.user), quote_ident(p.name)
    try:
        num = int(_one(conn, "SELECT current_setting('server_version_num')"))
        result.facts["server_version"] = str(_one(conn, "SELECT current_setting('server_version')"))
        problem = _too_old(num)
        if problem:
            result.add(_m("too_old", problem + ".", "Upgrade the server, or use another database."))
            result.step("version", False, result.facts["server_version"])
            return
        result.step("version", True, result.facts["server_version"])

        from .pgserver import pooler_problem
        pids = [_one(conn, "SELECT pg_backend_pid()") for _ in range(2)]
        pooled = pooler_problem(pids)
        if pooled:
            result.add(_m("pooler", "The address goes through a transaction-mode connection pooler (each transaction "
                                    "reached another server session).",
                          "Use the direct or the session-mode address (PgBouncer pool_mode=session; Supabase port 5432, "
                          "not 6543; Neon's direct host, not '-pooler')."))
            result.step("pooler", False)
            return
        result.step("pooler", True)

        encoding = _one(conn, "SELECT pg_encoding_to_char(encoding) FROM pg_database WHERE datname = current_database()")
        result.facts["encoding"] = encoding
        if encoding != "UTF8":
            result.add(_m("encoding", f"Database '{p.name}' uses the {encoding} encoding; Lesto stores Unicode text.",
                          "Create the database with ENCODING 'UTF8' TEMPLATE template0 and use that one."))
        result.step("encoding", encoding == "UTF8", str(encoding))

        _role(conn, p, result)
        schema = _one(conn, "SELECT current_schema()")
        result.facts["schema"] = schema
        if schema is None:
            result.add(_m("no_schema", f"User '{p.user}' has no schema it can use in database '{p.name}' "
                                       "(its search_path names none that exists).",
                          f"As the database owner: CREATE SCHEMA {who} AUTHORIZATION {who}; (see setup_sql(mode='schema'))."))
            result.step("privileges", False)
        else:
            usage = _one(conn, "SELECT has_schema_privilege(current_schema(), 'USAGE')")
            create = _one(conn, "SELECT has_schema_privilege(current_schema(), 'CREATE')")
            if not (usage and create):
                result.add(_m("no_create", f"User '{p.user}' may not create tables in schema '{schema}' of database "
                                           f"'{p.name}'; Lesto's first start needs USAGE and CREATE there.",
                              f"As the database owner: GRANT USAGE, CREATE ON SCHEMA {quote_ident(schema)} TO {who}; "
                              f"or make '{p.user}' the owner of the database (PostgreSQL 15 no longer lets everyone create in public)."))
            result.step("privileges", bool(usage and create), f"schema {schema}")
            _state(conn, p, result, schema)
        _trgm(conn, p, result)
        _durability(conn, result)
        _tls(conn, p, result)
    except Exception as e:  # noqa: BLE001 -- a driver error in a check (a revoked catalog read, a dropped link)
        result.add(_m("check_failed", f"The connection worked but a check failed: {scrub(' '.join(str(e).split()))[:160]}",
                      "Check the role's rights on the system catalogs, then retry."))
        result.step("checks", False)


def _role(conn, p, result):
    row = conn.execute("SELECT rolsuper, rolcreaterole, rolcreatedb, rolconnlimit FROM pg_roles "
                       "WHERE rolname = current_user").fetchone()
    if not row:
        return
    superuser, createrole, createdb, limit = row
    result.facts["superuser"] = bool(superuser)
    if superuser:
        result.warnings.append(f"User '{p.user}' is a PostgreSQL superuser. Lesto needs no more than its own database: "
                               "create a role with setup_sql() and use that one (least privilege).")
    elif createrole or createdb:
        result.warnings.append(f"User '{p.user}' can create roles or databases (CREATEROLE/CREATEDB); Lesto needs neither.")
    if limit is not None and 0 <= limit < POOL_NEED:
        result.add(_m("role_connection_limit", f"User '{p.user}' has CONNECTION LIMIT {limit}; one Lesto server uses up to {POOL_NEED}.",
                      f"ALTER ROLE {quote_ident(p.user)} CONNECTION LIMIT -1; (or at least 20)."))


def _tables(conn, schema):
    """Names of the relations in `schema` that are not an extension's own (so PostGIS's tables don't count)."""
    rows = conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind IN ('r','p','v','m','f') AND NOT EXISTS ("
        "SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e') "
        "ORDER BY c.relname", (schema,)).fetchall()
    return [r[0] for r in rows]


def _state(conn, p, result, schema):
    """empty | lesto (Alembic-managed, a revision this code knows) | refused. Fills facts and first_start."""
    from . import schema as schema_module
    tables = _tables(conn, schema)
    head = schema_module.HEAD_REVISION
    result.facts["tables"] = len(tables)
    if not tables:
        result.facts.update(database_state="empty", first_start="create")
        result.step("database", True, "empty: the first start creates the tables with Alembic")
        return
    if "alembic_version" not in tables or "projects" not in tables:
        shown = ", ".join(tables[:5]) + (f" and {len(tables) - 5} more" if len(tables) > 5 else "")
        result.facts["database_state"] = "foreign"
        result.add(_m("foreign_database", f"Database '{p.name}' (schema '{schema}') already holds tables that are not Lesto's "
                                          f"({shown}); Lesto will not create its tables beside them.",
                      "Use an empty database, or give Lesto a schema of its own (setup_sql(mode='schema')).", REFUSED))
        result.step("database", False, "not empty and not Lesto's")
        return
    # Ownership first: a role with USAGE+CREATE but no grant on someone else's tables cannot even read alembic_version.
    foreign_owner = _one(
        conn,
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind IN ('r','p') AND NOT pg_has_role(c.relowner, 'USAGE') AND NOT EXISTS ("
        "SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')",
        (schema,))
    if foreign_owner:
        return _not_owned(result, p, foreign_owner)
    try:
        revisions = [r[0] for r in conn.execute("SELECT version_num FROM alembic_version").fetchall()]
    except Exception as e:  # noqa: BLE001 -- permission denied here is the same finding as above
        if getattr(e, "sqlstate", None) == "42501" or "permission denied" in str(e).lower():
            return _not_owned(result, p, "Some")
        raise
    if len(revisions) != 1:
        result.facts["database_state"] = "foreign"
        result.add(_m("foreign_database", f"Database '{p.name}' has an alembic_version table with {len(revisions)} rows; "
                                          "Lesto's history has exactly one.", "Do not use this database.", REFUSED))
        result.step("database", False)
        return
    revision = revisions[0]
    result.facts.update(database_state="lesto", revision=revision)
    if revision != head and not _known_revision(revision):
        result.add(_m("newer_schema", f"Database '{p.name}' is at schema revision {revision}, which this Lesto does not know "
                                      f"(it is at {head}); Lesto never downgrades.",
                      "Install the Lesto version that made it, or restore an older copy.", REFUSED))
        result.step("database", False, f"revision {revision}")
        return
    result.facts["first_start"] = "none" if revision == head else "upgrade"
    note = ("Lesto's own database, up to date" if revision == head else
            f"Lesto's own database at {revision}: the first start upgrades it to {head} (Alembic; Lesto writes a JSON "
            "export first, ADR-0010 §4)")
    result.step("database", True, note)


def _not_owned(result, p, count):
    result.facts["database_state"] = "lesto"
    result.add(_m("tables_not_owned", f"{count} of Lesto's tables in '{p.name}' belong to a role '{p.user}' is not a member of; "
                                      "the migrations would fail.",
                  "Connect as the role that owns them, or ALTER TABLE ... OWNER TO it.", REFUSED))
    result.step("database", False, "tables owned by another role")


def _known_revision(revision):
    from .runner import known_revision
    try:
        return known_revision(revision)
    except ImportError:  # no Alembic: the exact head is the only revision we can vouch for
        return False


def _trgm(conn, p, result):
    """Mirrors 0003's pre-flight (preflight_postgres), read-only: the search indexes need pg_trgm."""
    if _one(conn, "SELECT count(*) FROM pg_extension WHERE extname = %s", (EXTENSION,)):
        visible = _one(conn, "SELECT count(*) FROM pg_opclass WHERE opcname = %s AND pg_opclass_is_visible(oid)", (OPCLASS,))
        if not visible:
            result.add(_m("trgm_not_visible", f"{EXTENSION} is installed in a schema that is not on '{p.user}''s search_path.",
                          f"As the database owner: ALTER EXTENSION {EXTENSION} SET SCHEMA public; (or add its schema to the role's search_path)."))
            result.step(EXTENSION, False)
            return
        result.facts["pg_trgm"] = "installed"
        result.step(EXTENSION, True, "installed")
        return
    if not _one(conn, "SELECT count(*) FROM pg_available_extensions WHERE name = %s", (EXTENSION,)):
        result.add(_m("trgm_unavailable", f"This PostgreSQL has no {EXTENSION} extension.",
                      "Install the server's contrib package (postgresql-contrib, or postgresql<N>-contrib), then retry."))
        result.step(EXTENSION, False)
        return
    if not _one(conn, "SELECT has_database_privilege(current_database(), 'CREATE')"):
        result.add(_m("trgm_not_creatable", f"{EXTENSION} is not enabled in '{p.name}' and '{p.user}' may not enable it.",
                      f"As the database owner: CREATE EXTENSION IF NOT EXISTS {EXTENSION};"))
        result.step(EXTENSION, False)
        return
    result.facts["pg_trgm"] = "created at the first start"
    result.step(EXTENSION, True, "available: the first start enables it")


def _durability(conn, result):
    from .pg import DURABLE_SETTINGS
    for name, good in DURABLE_SETTINGS.items():
        value = _one(conn, "SELECT current_setting(%s)", (name,))
        if str(value).lower() not in good:
            result.warnings.append(f"PostgreSQL {name}={value}: acknowledged writes can be lost in a crash "
                                   "(Lesto will warn about it at every start).")


def _tls(conn, p, result):
    try:
        in_use = bool(_one(conn, "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"))
    except Exception:  # noqa: BLE001 -- pg_stat_ssl unreadable: say nothing rather than guess
        return
    result.facts["tls"] = in_use
    result.step("tls", True, "encrypted" if in_use else "not encrypted")
    if not in_use and not dbconfig._is_local(p.host):
        result.warnings.append(f"The connection to {p.where} is not encrypted (sslmode={p.effective_sslmode}): "
                               "anyone on the path can read tickets and the password exchange. Use sslmode=require or verify-full.")


# ---------------------------------------------------------------- SQLite

def can_write_dir(path, uid, gids=()):
    """Whether `uid` (with groups `gids`) may create files in the directory (write + search permission), judged
    from its mode bits. root always may. Does not need to run as that user."""
    if uid == 0:
        return True
    st = os.stat(path)
    if st.st_uid == uid:
        need = 0o300
    elif st.st_gid in gids:
        need = 0o030
    else:
        need = 0o003
    return (st.st_mode & need) == need


def _identity(service_user):
    """(uid, gids, note) of the service account, or of this process when none is named; uid None when the
    named account doesn't exist yet."""
    if not service_user:
        return os.getuid(), tuple(os.getgroups()) + (os.getgid(),), ""
    import pwd
    try:
        entry = pwd.getpwnam(service_user)
    except KeyError:
        return None, (), f"service account '{service_user}' does not exist yet"
    try:
        gids = tuple(os.getgrouplist(entry.pw_name, entry.pw_gid))
    except (OverflowError, OSError):  # macOS: a negative gid such as nobody's; fall back to the group database
        import grp
        gids = (entry.pw_gid & 0xFFFFFFFF,) + tuple(g.gr_gid for g in grp.getgrall() if entry.pw_name in g.gr_mem)
    return entry.pw_uid & 0xFFFFFFFF, gids, ""


def _existing_ancestor(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def instance_lock_held(data_dir):
    """True if a Lesto server holds <data dir>/lesto.lock right now (ADR-0010 §4 step 3). Never creates the file
    and never keeps the lock."""
    lock = Path(data_dir) / "lesto.lock"
    if not lock.exists():
        return False
    try:
        with open(lock, "a") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def check_sqlite(data_dir, service_user=None, db_name="lesto.db"):
    """The SQLite choice (ADR-0013 §3, §5). Read-only: it creates nothing; install.sh makes the data dir and the
    server makes the database. Durability needs no check here: WAL and synchronous=FULL are set by the engine's
    connect hook on every connection (ADR-0002), and nothing in the wizard can change them."""
    from . import durability, runner
    data_dir = Path(data_dir)
    db_path = data_dir / db_name
    result = DbCheck()
    result.facts.update(data_dir=str(data_dir), db_path=str(db_path),
                        durability="WAL + synchronous=FULL, set by the server on every connection")
    if not runner.sqlite_ok():
        import sqlite3
        result.add(_m("sqlite_too_old", f"This Python's SQLite is {sqlite3.sqlite_version}; Lesto needs 3.35 or newer.",
                      "Use the bundled Python of the Lesto zip.", REFUSED))
        return result
    if data_dir.exists() and not data_dir.is_dir():
        result.add(_m("data_dir_not_a_directory", f"{data_dir} exists and is not a directory.",
                      "Move it away, or choose another data directory.", REFUSED))
        return result
    if not data_dir.exists() and os.path.lexists(data_dir):
        result.add(_m("data_dir_broken_link", f"{data_dir} is a symbolic link that leads nowhere (dangling or a loop).",
                      "Remove or repair the link, or choose another data directory.", REFUSED))
        return result
    if instance_lock_held(data_dir):
        result.add(_m("instance_running", f"A Lesto server is running on {data_dir} (it holds lesto.lock).",
                      "Stop the service first (sudo lesto service stop), then run the wizard again.", REFUSED))
        return result
    uid, gids, note = _identity(service_user)
    if not data_dir.exists():
        result.step("data dir", True, f"{data_dir} will be created by the installer")
        probe = _existing_ancestor(data_dir)
        if not probe.is_dir():
            result.add(_m("data_dir_parent", f"{probe} is not a directory, so {data_dir} cannot be created.", "", REFUSED))
            return result
    elif uid is None:
        result.warnings.append(f"The {note}; the writable check is skipped (the installer creates it and owns the directory for it).")
        result.step("data dir", True, str(data_dir))
    elif can_write_dir(data_dir, uid, gids):
        result.step("data dir", True, f"writable by {service_user or 'this user'}")
    else:
        who = f"'{service_user}'" if service_user else "this user"
        result.add(_m("data_dir_not_writable", f"The data directory {data_dir} is not writable by {who}, so the "
                                               "database could not be written.",
                      f"chown {service_user or '<service account>'} {data_dir} && chmod 750 {data_dir}", REFUSED))
        return result
    free = shutil.disk_usage(_existing_ancestor(data_dir)).free
    result.facts["free_bytes"] = free
    if db_path.exists():
        _existing_sqlite(db_path, free, result, runner, durability)
    else:
        result.facts.update(database_state="empty", first_start="create")
        result.step("database", True, "no database yet: the first start creates it with Alembic")
    if free < MIN_FREE_BYTES:
        result.warnings.append(f"Only {free // (1024 * 1024)} MiB are free where the data directory is.")
    return result


def _existing_sqlite(db_path, free, result, runner, durability):
    import sqlite3
    if db_path.is_dir():
        result.add(_m("database_not_a_file", f"{db_path} is a directory, where Lesto's database file should be.",
                      "Move it away, or choose another data directory.", REFUSED))
        return
    try:
        with durability.inspection_copy(db_path) as copy:  # never open the original: -shm/-wal would appear (TKT-213)
            kind, revision = runner.inspect_sqlite(copy)
        size = db_path.stat().st_size
    except (sqlite3.Error, OSError) as e:  # not a database, corrupt, or unreadable: refuse, never a traceback
        why = f"{type(e).__name__}: {e}" if isinstance(e, OSError) and str(e) else type(e).__name__
        result.add(_m("database_unreadable", f"{db_path} cannot be read as a SQLite database ({why}).",
                      "If it is damaged, restore a snapshot (lesto restore) or move it away; otherwise fix its permissions.",
                      REFUSED))
        return
    result.facts.update(database_state=kind, revision=revision, db_bytes=size)
    if kind == "empty":  # a 0-byte file: the server treats it as no database and creates it
        result.facts["first_start"] = "create"
        result.step("database", True, "an empty file: the first start creates the database with Alembic")
        return
    if kind == "foreign":
        result.add(_m("foreign_database", f"{db_path} is a SQLite database that is not Lesto's (it has tables but no projects table).",
                      "Move it away or choose another data directory.", REFUSED))
        result.step("database", False, "not Lesto's")
        return
    if kind == "multiple":
        result.add(_m("foreign_database", f"{db_path} has an alembic_version table with several rows; Lesto's history has one.",
                      "Do not use this file.", REFUSED))
        return
    head = runner.head_revision()
    if kind == "alembic" and revision and revision != head and not runner.known_revision(revision):
        result.add(_m("newer_schema", f"{db_path} is at schema revision {revision}, which this Lesto does not know (it is at {head}); "
                                      "Lesto never downgrades.",
                      "Install the Lesto version that made it, or restore a snapshot.", REFUSED))
        return
    if free < runner.DISK_FACTOR * size:
        result.add(_m("disk_space", f"Only {free // (1024 * 1024)} MiB are free; upgrading a {size // (1024 * 1024)} MiB database "
                                    f"needs {runner.DISK_FACTOR} times its size (the database, its WAL and the pre-migrate snapshot).",
                      "Free some disk space.", REFUSED))
        return
    current = kind == "alembic" and revision == head
    result.facts["first_start"] = "none" if current else "upgrade"
    result.facts["used"] = durability.has_board_rows(db_path)
    if current:
        result.step("database", True, "Lesto's own database, up to date; kept as it is")
    else:
        result.step("database", True,
                    f"Lesto's own database ({revision or 'before Alembic'}); the first start takes a pre-migrate snapshot "
                    f"(backups/lesto-premigrate-<revision>-<time>.db) and upgrades it to {head}")


# ---------------------------------------------------------------- choosing PostgreSQL on a used install

def check_switch(data_dir, chosen, current=None, acknowledged=False, db_name="lesto.db"):
    """Rules for a change of database on an existing install (ADR-0013 §5; the wizard never moves data).

    chosen / current: "sqlite" or "postgresql" (current None on a first install). Returns a DbCheck whose
    problems are refused (exit 2) until `acknowledged` is true for the case that allows it:

    - PostgreSQL chosen while <data dir>/lesto.db holds a used board: refused, existing_sqlite_data, pointing at
      docs/runbooks/move-to-postgres.md. Acknowledging means "I know the tickets stay in SQLite and Lesto will
      start on an empty PostgreSQL database"; the SQLite file is never touched, so it stays the way back.
    - SQLite chosen after PostgreSQL: a warning that the tickets stay in PostgreSQL.
    """
    from . import durability
    result = DbCheck()
    db_path = Path(data_dir) / db_name
    if chosen == "postgresql" and db_path.exists() and instance_lock_held(Path(data_dir)):
        # a copy of a database a server is writing can be torn and show no rows (TKT-213): never judge it
        result.add(_m("instance_running", f"A Lesto server is running on {data_dir} (it holds lesto.lock), so its database "
                                          "cannot be checked for tickets.",
                      "Stop the service first (sudo lesto service stop), then run the wizard again.", REFUSED))
        return result
    if chosen == "postgresql" and db_path.exists() and durability.has_board_rows(db_path):
        result.facts["existing_sqlite_data"] = str(db_path)
        message = (f"{db_path} already holds a board. Choosing PostgreSQL does not move it: Lesto would start on an empty "
                   f"PostgreSQL database and the existing tickets would stay in SQLite.")
        fix = f"To keep them, stop and follow {MOVE_RUNBOOK} (lesto db copy). The SQLite file is never touched."
        if acknowledged:
            result.warnings.append(message + " " + fix)
        else:
            result.add(_m("existing_sqlite_data", message, fix, REFUSED))
    elif chosen == "sqlite" and current == "postgresql":
        result.warnings.append("Switching back to SQLite does not move the tickets: they stay in the PostgreSQL database, "
                               f"and Lesto starts on {db_path}. Copy them first with lesto db copy ({MOVE_RUNBOOK}) if you need them.")
    return result
