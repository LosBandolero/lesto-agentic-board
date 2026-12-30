"""Which database the server uses, and its password (ADR-0010 §1, TKT-120). Stdlib only: it runs before the port
is bound and before any driver is imported, and `lesto db` uses it too.

One of these names the database; setting more than one kind is a startup error, never a silent merge:

- LESTO_DATABASE_URL   sqlite:////abs/lesto.db, sqlite:///rel/lesto.db (relative to the data dir),
                       postgresql://user@host:5432/name?sslmode=verify-full (postgres:// and postgresql+psycopg://
                       too; plain postgresql:// is rewritten to postgresql+psycopg://, the driver Lesto ships),
                       mysql:// / mariadb:// (parsed, refused: not implemented yet)
- LESTO_DB_TYPE (sqlite|postgresql|mysql) with LESTO_DB_HOST, _PORT, _NAME, _USER, _SSLMODE, _SSLROOTCERT and
  _OPTIONS (extra driver options, k=v&k=v). For sqlite, LESTO_DB_NAME is the file (relative to the data dir).
- LESTO_DB=<path>      shorthand for a SQLite file (tests, the live instance)
- nothing              SQLite at <data dir>/lesto.db, as always

Every name also takes its BATON_* and TICKETING_* spelling (the caller's `get` does that lookup).

The password, first found wins: LESTO_DB_PASSWORD_FILE (Docker/Kubernetes secrets; one trailing newline is
dropped), then LESTO_DB_PASSWORD, then the URL's user:password@. The two password keys may go with the URL (they
are how you keep the password out of it); config.env values count as env vars, and real env vars win over them.
SQLite takes no password: one that is set is ignored, with a warning.

The password file must be private (TKT-194, ADR-0013 §5): a regular file owned by the user running Lesto with no
group or other bits (mode 0600). Anything else is a ConfigError, so the server exits 2 before the bind (systemd's
RestartPreventExitStatus=2 then stops instead of looping) and `lesto db`, `lesto restore`, `lesto token --local`
and `db copy` refuse the same way. config.env, which holds no secret in a packaged install, keeps its warning
(config_env_warning): a restart loop must never lock a checkout's owner out over a mode.

Secrets never leave this module in a message: a ConfigError never quotes the URL, `redact_dsn()` masks passwords
in any text (every server log line goes through it), and `secrets()` lists the strings a log scrubber must hide.
For a host that is not local, TLS is required unless asked otherwise: sslmode defaults to `require`.
"""
import ipaddress
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit

from lesto.secrets import private_file_problem  # stdlib: the 0600 rule for the password file (TKT-194)

TYPES = ("sqlite", "postgresql", "mysql")
SCHEMES = {
    "sqlite": "sqlite", "sqlite+pysqlite": "sqlite",
    "postgresql": "postgresql", "postgres": "postgresql", "postgresql+psycopg": "postgresql",
    "mysql": "mysql", "mysql+pymysql": "mysql", "mariadb": "mysql", "mariadb+pymysql": "mysql",
}
# The discrete keys that conflict with LESTO_DATABASE_URL and LESTO_DB (the password keys don't: see above).
DISCRETE_KEYS = ("DB_TYPE", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_SSLMODE", "DB_SSLROOTCERT",
                 "DB_OPTIONS")
PASSWORD_KEYS = ("DB_PASSWORD", "DB_PASSWORD_FILE")
SSLMODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")
WEAK_SSLMODES = ("disable", "allow", "prefer")  # may talk to a non-local host in the clear
PREFIXES = ("LESTO_", "BATON_", "TICKETING_")
REDACTED = "***"
MIN_SCRUB_LEN = 4  # shorter "secrets" would mangle every log line they occur in by chance

PG_DRIVER_HINT = ("PostgreSQL support needs the driver (psycopg 3.1+): pip install 'lesto[postgres]' "
                  "(pipx: pipx inject lesto 'psycopg[binary]')")
PG_DRIVER_MIN = (3, 1)
NOT_YET = {"mysql": "MySQL/MariaDB support is not implemented yet (ADR-0010 §2); use SQLite or PostgreSQL"}

# The connection pool of a server database (ADR-0010 §3 "Connections"): LESTO_DB_POOL_SIZE connections at most
# (no overflow, so the bound is real), LESTO_DB_POOL_TIMEOUT seconds to wait for one (then 503 unavailable), and
# LESTO_DB_POOL_RECYCLE seconds before a connection is replaced. Ignored on SQLite (NullPool).
POOL_DEFAULTS = {"DB_POOL_SIZE": 10, "DB_POOL_TIMEOUT": 5.0, "DB_POOL_RECYCLE": 1800}


class ConfigError(ValueError):
    """A database setting Lesto refuses to start with. The message is one line and never holds a password."""


@dataclass(frozen=True)
class DatabaseConfig:
    type: str                    # sqlite | postgresql | mysql
    source: str                  # what named it: default, LESTO_DB, LESTO_DATABASE_URL or LESTO_DB_*
    path: Path = None            # sqlite: the file
    host: str = None
    port: int = None
    name: str = None
    user: str = None
    password: str = field(default=None, repr=False)
    password_source: str = None  # LESTO_DB_PASSWORD_FILE, LESTO_DB_PASSWORD or the URL
    query: tuple = ()            # driver options as sorted (key, value) pairs, sslmode included
    warnings: tuple = ()         # one line each, logged at startup
    pool_size: int = POOL_DEFAULTS["DB_POOL_SIZE"]          # server databases only (QueuePool, TKT-121)
    pool_timeout: float = POOL_DEFAULTS["DB_POOL_TIMEOUT"]
    pool_recycle: int = POOL_DEFAULTS["DB_POOL_RECYCLE"]

    @property
    def is_sqlite(self):
        return self.type == "sqlite"

    @property
    def options(self):
        return dict(self.query)

    def sqlalchemy_url(self):
        """The URL for create_engine, password included: hand it to SQLAlchemy only, never to a message."""
        if self.is_sqlite:
            return f"sqlite:///{self.path}"
        driver = {"postgresql": "postgresql+psycopg", "mysql": "mysql+pymysql"}[self.type]
        auth = ""
        if self.user:
            auth = quote(self.user, safe="")
            if self.password is not None:
                auth += ":" + quote(self.password, safe="")
            auth += "@"
        host = f"[{self.host}]" if self.host and ":" in self.host else (self.host or "")
        port = f":{self.port}" if self.port else ""
        query = "&".join(f"{quote_plus(k)}={quote_plus(v)}" for k, v in self.query)
        return f"{driver}://{auth}{host}{port}/{quote(self.name or '', safe='')}" + (f"?{query}" if query else "")

    def describe(self):
        """For server.log: the SQLite path as before, else the URL with its password masked."""
        return str(self.path) if self.is_sqlite else redact_dsn(self.sqlalchemy_url())

    def secrets(self):
        return secret_forms(self.password)

    def __str__(self):
        return self.describe()


def secret_forms(password):
    """The password as it can appear in text: raw and percent-encoded (quote and quote_plus)."""
    if not password or len(password) < MIN_SCRUB_LEN:
        return ()
    return tuple(dict.fromkeys((password, quote(password, safe=""), quote_plus(password))))


_URL_AUTH = re.compile(r"(\b[a-zA-Z][\w+.-]*://[^\s/@:]*:)\S*@")
_PASSWORD_OPTION = re.compile(r"(?i)((?<![a-z0-9])password\s*=\s*)('[^']*'|\"[^\"]*\"|[^\s&;,'\"]+)")


def redact_dsn(text):
    """Mask the password of every URL in `text` (scheme://user:secret@host -> scheme://user:***@host) and every
    password=... option or setting. Safe on any text, URL or not, and errs towards masking too much; every server
    log line goes through it."""
    if not text:
        return text
    text = _URL_AUTH.sub(lambda m: m.group(1) + REDACTED + "@", text)
    return _PASSWORD_OPTION.sub(lambda m: m.group(1) + REDACTED, text)


def _value(get, key):
    v = get(key)
    return v if v is not None and v.strip() else None


def _env_name(key):
    return f"LESTO_{key}"


def _is_local(host):
    """No TLS needed: a Unix socket (no host, or a socket directory), localhost or a loopback address."""
    h = (host or "").strip().strip("[]").lower().rstrip(".")
    if not h or h.startswith("/") or h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _password(get, check=True):
    """(password, where it came from) from the password keys, or (None, None). Never says what it read. With
    `check`, a password file that is not private (mode, owner) is a ConfigError before it is read; known_secrets()
    reads without the check, so the scrubber knows the password even when the server refuses to start."""
    path = _value(get, "DB_PASSWORD_FILE")
    if path:
        p = Path(path).expanduser()
        problem = private_file_problem(p) if check else None
        if problem:
            raise ConfigError(f"LESTO_DB_PASSWORD_FILE: {problem}")
        try:
            secret = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise ConfigError(f"LESTO_DB_PASSWORD_FILE: cannot read {p} ({type(e).__name__})") from None
        secret = secret[:-1] if secret.endswith("\n") else secret
        secret = secret[:-1] if secret.endswith("\r") else secret
        if not secret:
            raise ConfigError(f"LESTO_DB_PASSWORD_FILE: {p} is empty")
        return secret, "LESTO_DB_PASSWORD_FILE"
    secret = get("DB_PASSWORD")
    if secret:
        return secret, "LESTO_DB_PASSWORD"
    return None, None


def _query(pairs, origin):
    out = {}
    for k, v in pairs:
        if k.lower() == "password":
            raise ConfigError(f"{origin}: a password option is not accepted there; use LESTO_DB_PASSWORD_FILE")
        out[k] = v
    return out


def _port(raw, origin):
    if raw is None or raw == "":
        return None
    if not str(raw).isdigit() or not 0 < int(raw) < 65536:
        raise ConfigError(f"{origin}: the port must be a number from 1 to 65535")
    return int(raw)


def _pool(get):
    """{pool_size, pool_timeout, pool_recycle} from LESTO_DB_POOL_*; raises ConfigError on a bad value."""
    out = {}
    for key, default in POOL_DEFAULTS.items():
        raw = (_value(get, key) or "").strip()
        try:
            value = type(default)(raw) if raw else default
        except ValueError:
            value = 0
        if value <= 0:
            kind = "a whole number above 0" if isinstance(default, int) else "a number of seconds above 0"
            raise ConfigError(f"LESTO_{key} must be {kind}")
        out[key[3:].lower()] = value
    return out


def _sqlite_path(raw, data_dir):
    p = Path(raw).expanduser()
    return p if p.is_absolute() else Path(data_dir) / p


def _from_url(url, data_dir):
    origin = "LESTO_DATABASE_URL"
    scheme, sep, rest = url.strip().partition("://")
    if not sep:
        raise ConfigError(f"{origin} is not a URL (expected sqlite:///..., postgresql://...)")
    kind = SCHEMES.get(scheme.lower())
    if kind is None:
        hint = (" (Lesto ships the psycopg 3 driver: use postgresql:// or postgresql+psycopg://)"
                if scheme.lower().startswith("postgres") else "")
        raise ConfigError(f"{origin}: unsupported scheme '{scheme[:40]}'{hint}; "
                          "use sqlite:///, postgresql:// or mysql://")
    if kind == "sqlite":
        path, _, query = rest.partition("?")
        if query:
            raise ConfigError(f"{origin}: a sqlite URL takes no options")
        if not path.startswith("/") or path in ("/", "/:memory:"):
            raise ConfigError(f"{origin}: a sqlite URL names a file: sqlite:////absolute/lesto.db or "
                              "sqlite:///relative/lesto.db (relative to the data dir); in-memory is not supported")
        return {"type": "sqlite", "path": _sqlite_path(unquote(path[1:]), data_dir), "source": origin}, None
    try:
        parts = urlsplit(url.strip())
        host, port_raw = parts.hostname, parts.port
        user = unquote(parts.username) if parts.username else None
        password = unquote(parts.password) if parts.password is not None else None
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=bool(parts.query))
    except ValueError:  # urllib's messages can quote the URL; never pass them on
        raise ConfigError(f"{origin} could not be parsed (check the host, port and percent-encoding)") from None
    if parts.fragment:
        raise ConfigError(f"{origin}: a database URL has no #fragment (percent-encode '#' in a password as %23)")
    name = unquote(parts.path.lstrip("/")) or None
    return {"type": kind, "host": host, "port": _port(port_raw, origin), "user": user, "name": name,
            "query": _query(pairs, origin), "source": origin}, (password or None)


def _from_keys(get, data_dir):
    origin = "LESTO_DB_*"
    kind = (_value(get, "DB_TYPE") or "").strip().lower()
    kind = {"postgres": "postgresql", "mariadb": "mysql"}.get(kind, kind)
    if kind not in TYPES:
        raise ConfigError("LESTO_DB_TYPE must be one of sqlite, postgresql, mysql"
                          + ("" if kind else " when other LESTO_DB_* keys are set"))
    if kind == "sqlite":
        extra = [_env_name(k) for k in ("DB_HOST", "DB_PORT", "DB_USER", "DB_SSLMODE", "DB_SSLROOTCERT",
                                        "DB_OPTIONS") if _value(get, k)]
        if extra:
            raise ConfigError(f"LESTO_DB_TYPE=sqlite does not use {', '.join(extra)}")
        return {"type": "sqlite", "path": _sqlite_path(_value(get, "DB_NAME") or "lesto.db", data_dir),
                "source": origin}
    options = _value(get, "DB_OPTIONS")
    try:
        pairs = parse_qsl(options, keep_blank_values=True, strict_parsing=True) if options else []
    except ValueError:
        raise ConfigError("LESTO_DB_OPTIONS must look like key=value&key=value") from None
    query = _query(pairs, "LESTO_DB_OPTIONS")
    for key, opt in (("DB_SSLMODE", "sslmode"), ("DB_SSLROOTCERT", "sslrootcert")):
        if _value(get, key):
            query[opt] = _value(get, key).strip()
    return {"type": kind, "host": (_value(get, "DB_HOST") or "").strip() or None,
            "port": _port((_value(get, "DB_PORT") or "").strip(), "LESTO_DB_PORT"),
            "user": _value(get, "DB_USER"), "name": _value(get, "DB_NAME"), "query": query, "source": origin}


def resolve(get, data_dir):
    """The DatabaseConfig from settings. `get(key)` returns LESTO_<key> (or a pre-rename spelling) or None.
    Raises ConfigError. Checks only what can be checked without a driver; check_driver() comes next."""
    url, db = _value(get, "DATABASE_URL"), _value(get, "DB")
    keys = [k for k in DISCRETE_KEYS if _value(get, k)]
    if url and db:
        raise ConfigError("LESTO_DATABASE_URL and LESTO_DB are both set; set one of them")
    if (url or db) and keys:
        raise ConfigError(f"{'LESTO_DATABASE_URL' if url else 'LESTO_DB'} and {', '.join(map(_env_name, keys))} "
                          "are both set; name the database one way only (the password keys may go with either)")
    password, password_source = _password(get)
    url_password = None
    if url:
        fields, url_password = _from_url(url, data_dir)
    elif keys:
        fields = _from_keys(get, data_dir)
    elif db:
        fields = {"type": "sqlite", "path": Path(db).expanduser(), "source": "LESTO_DB"}
    else:
        fields = {"type": "sqlite", "path": Path(data_dir) / "lesto.db", "source": "default"}
    if password is None and url_password is not None:
        password, password_source = url_password, "the URL"
    warnings = []
    if fields["type"] == "sqlite":
        if password is not None:
            warnings.append(f"a database password is set ({password_source}) but SQLite takes none; it is ignored")
        return DatabaseConfig(warnings=tuple(warnings), **fields)
    if not fields.get("name"):
        raise ConfigError(f"{fields['source']}: no database name (postgresql://user@host/<name>, or LESTO_DB_NAME)")
    query = dict(fields.pop("query"))
    sslmode = query.get("sslmode")
    if sslmode is not None and sslmode not in SSLMODES:
        raise ConfigError(f"sslmode must be one of {', '.join(SSLMODES)}")
    host = query.get("host") or fields.get("host")
    if not _is_local(host):
        if sslmode is None:
            query["sslmode"] = "require"  # TLS by default off this machine (ADR-0010 §1)
        elif sslmode in WEAK_SSLMODES:
            warnings.append(f"TLS is not enforced for the non-local database host (sslmode={sslmode}); "
                            "anyone on the path can read the traffic")
    return DatabaseConfig(password=password, password_source=password_source, query=tuple(sorted(query.items())),
                          warnings=tuple(warnings), **_pool(get), **fields)


def check_driver(config):
    """Import the configured database's driver (lazily: only when that database is configured). Raises
    ConfigError with the one-line install hint if it is missing. SQLite needs none (the stdlib sqlite3)."""
    if config.type == "postgresql":
        try:
            import psycopg  # optional extra: lesto[postgres]
        except ImportError:
            raise ConfigError(PG_DRIVER_HINT) from None
        except OSError as e:    # found, but a file of it cannot be read (TKT-334)
            raise ConfigError(f"{PG_DRIVER_HINT}; the installed psycopg could not be read: {_unreadable(e)}") from None
        version = str(getattr(psycopg, "__version__", "") or "")
        numbers = tuple(int(x) for x in re.findall(r"\d+", version)[:2])
        if len(numbers) < 2 or numbers < PG_DRIVER_MIN:
            why = None if version else _why_no_version(psycopg)
            raise ConfigError(f"{PG_DRIVER_HINT}; the installed psycopg ({version or 'unknown version'}) "
                              "is not usable" + (f": {_unreadable(why)}" if why else ""))
    elif config.type == "mysql":
        raise ConfigError(NOT_YET["mysql"])


def _why_no_version(module):
    """The OSError that explains a driver package without a version, or None. A package folder this account cannot
    enter is imported as an empty namespace package, without any error: that is what pip leaves for the service
    account when root ran it under umask 077 (TKT-334). Looks at the package's own folder only, opens nothing but
    its __init__.py for reading."""
    for folder in list(getattr(module, "__path__", None) or [])[:8]:
        try:
            with open(os.path.join(folder, "__init__.py"), "rb"):
                pass
        except FileNotFoundError:
            continue
        except OSError as e:
            return e
    return None


def _unreadable(error):
    """One line for the log: the error itself, and for a permission error what usually made it and the fix."""
    text = f"{type(error).__name__}: {error}"
    if isinstance(error, PermissionError):
        text += (f". The packages are not readable by this account (was pip run by root with umask 077?). Fix: "
                 f"sudo chmod -R go+rX {sys.prefix}")
    return text


def known_secrets(get):
    """Every password the settings hold, however they name the database, even when resolve() fails: what a log
    scrubber must never print. Reads LESTO_DB_PASSWORD_FILE if it can; never raises."""
    found = []
    try:
        found.append(_password(get, check=False)[0])
    except ConfigError:
        pass
    found.append(get("DB_PASSWORD"))
    url = _value(get, "DATABASE_URL")
    if url and "://" in url:
        try:
            pw = urlsplit(url.strip()).password
            if pw:
                found += [pw, unquote(pw)]
        except ValueError:
            pass
    return tuple(dict.fromkeys(f for s in found for f in secret_forms(s)))


def scrubber(secrets):
    """A function that masks `secrets` (exact strings) and any URL password in a line of text."""
    ordered = sorted(set(secrets), key=len, reverse=True)

    def scrub(text):
        text = str(text)
        for s in ordered:
            text = text.replace(s, REDACTED)
        return redact_dsn(text)
    return scrub


def _holds_password(path):
    """True if a config.env sets a database password, directly or inside a database URL."""
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    for raw in lines:
        key, sep, value = raw.strip().partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if not sep or key.startswith("#") or not value:
            continue
        name = next((key[len(p):] for p in PREFIXES if key.startswith(p)), None)
        if name == "DB_PASSWORD":
            return True
        if name == "DATABASE_URL" and redact_dsn(value) != value:
            return True
    return False


def config_env_warning(path):
    """The startup warning for a config.env that holds a password and is readable by group or others (ADR-0010
    §1: warn, never refuse, so a restart loop can't lock the owner out). None if there is nothing to say."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return None
    if not mode & 0o077 or not _holds_password(path):
        return None
    return (f"{path} holds a database password and is readable by group or others (mode {mode:03o}); "
            f"run: chmod 600 {path}")
