"""`lesto setup`: the one configuration wizard of every installer (ADR-0013 §5; TKT-196). Stdlib only (the database
rules it calls import SQLAlchemy and psycopg lazily, inside the call), the same code on Linux and macOS.

  sudo lesto setup                                          interactive
  sudo lesto setup --unattended [--answers-file FILE]       no prompts; answers from FILE and LESTO_SETUP_* (env wins)

What it asks, in order (defaults in brackets): the database (sqlite | postgresql); for PostgreSQL the host, port
[5432], database [lesto], user [lesto], password (hidden input) and sslmode; the port (the first free one in
7654..7777, probed on 127.0.0.1 now); the network (loopback | all). The data, config and log paths are fixed by the
ADR and are not asked.

What it writes, through lesto/secrets.py (temp file, mode before content, fsync, replace, directory fsync):
/etc/lesto/config.env (0644, no secret: LESTO_PORT, LESTO_HOST + LESTO_ALLOW_REMOTE when not loopback,
LESTO_DATABASE_URL without a password + LESTO_DB_PASSWORD_FILE) and /etc/lesto/db-password (0600, the service
account's, PostgreSQL only, removed when the database becomes SQLite). The old config is kept as config.env.bak.
It never starts the server, never creates a table, never touches the data dir (the first start does Alembic with the
pre-migrate snapshot) and never makes a token (install.sh does, once the service is up; run by hand it prints the
command).

Exit codes are the whole integration contract: 0 written; 1 an error while writing (the previous config is intact);
2 refused, nothing written (invalid input, not root, a running instance on the chosen port or a held lesto.lock, a
foreign or used database per lesto/storage/dbrules.py); 3 the PostgreSQL connection test failed (unattended) or the
person aborted. Nothing is written on 2 or 3.

Unattended keys (KEY=VALUE answers file, or the environment of the `setup` process): LESTO_SETUP_DB, _PORT (1024-65535
or auto), _BIND (loopback | all), _PG_HOST, _PG_PORT, _PG_NAME, _PG_USER, _PG_SSLMODE, _PG_SSLROOTCERT (for verify-ca and
verify-full), _PG_PASSWORD_FILE or _PG_PASSWORD (never a flag), _SKIP_DB_TEST (1: skip only the connection test),
_ACK_EXISTING_SQLITE (1: choose PostgreSQL although <data dir>/lesto.db holds a board; the file stays untouched),
and _TOKEN_FILE (install.sh's, ignored here).

There is no environment override of any path (TKT-176's lesson): `main(..., layout=...)` is the only way to point the
wizard anywhere else, and only the tests use it.
"""
import argparse
import datetime
import getpass
import os
import socket
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from lesto import secrets as secret_files
from lesto.service import VERSION, is_root
from lesto.storage import dbrules
from lesto.storage.dbrules import PgParams

OK, WRITE_ERROR, REFUSED, FAILED = 0, 1, 2, 3
PREFIX = "LESTO_SETUP_"
PORT_RANGE = (7654, 7777)
MIN_PORT, MAX_PORT = 1024, 65535
ACK_WORD = "empty"            # what a person types to start on an empty PostgreSQL database beside a used SQLite one
HEADER_MARK = "# written by lesto setup"
MANAGED = ("LESTO_PORT", "LESTO_HOST", "LESTO_ALLOW_REMOTE", "LESTO_DATABASE_URL", "LESTO_DB_PASSWORD_FILE")
# Database settings the wizard does not manage; found in config.env they would fight the URL it writes.
CONFLICTS = ("LESTO_DB", "LESTO_DB_TYPE", "LESTO_DB_HOST", "LESTO_DB_PORT", "LESTO_DB_NAME", "LESTO_DB_USER",
             "LESTO_DB_SSLMODE", "LESTO_DB_SSLROOTCERT", "LESTO_DB_OPTIONS", "LESTO_DB_PASSWORD")
KNOWN_KEYS = tuple(PREFIX + k for k in ("DB", "PORT", "BIND", "PG_HOST", "PG_PORT", "PG_NAME", "PG_USER", "PG_SSLMODE",
                                         "PG_SSLROOTCERT", "PG_PASSWORD_FILE", "PG_PASSWORD", "SKIP_DB_TEST",
                                         "ACK_EXISTING_SQLITE", "TOKEN_FILE"))
USAGE = "usage: lesto setup [--unattended [--answers-file FILE]]   (root; answers: LESTO_SETUP_* keys)"
ALL_WARNING = ("Network 'all' (LESTO_HOST=0.0.0.0, LESTO_ALLOW_REMOTE=1) lets every device that can reach this machine "
               "talk to Lesto. The API then requires a login or a token (make the first user with "
               "`lesto user add NAME --admin --local`), and Lesto does not encrypt the connection. Never open it to "
               "the internet. The supported ways to reach the board from other devices are Tailscale Serve or a reverse "
               "proxy with TLS (README, Remote access).")
SKIP_NOTE = ("NOTE: LESTO_SETUP_SKIP_DB_TEST is set: the PostgreSQL connection was NOT tested, so a wrong host, "
             "user or password only shows at Lesto's first start.")


@dataclass(frozen=True)
class Layout:
    """Where the wizard reads and writes (ADR-0013 §3). The defaults are the packaged install's; tests build one on a
    temp directory (owner None: no chown) and pass it to main()."""
    config: Path
    password: Path
    data_dir: Path
    service_user: str = None
    service_group: str = None
    config_owner: str = "root"
    port_range: tuple = PORT_RANGE

    @property
    def backup(self):
        return self.config.with_name(self.config.name + ".bak")


def default_layout(platform=None):
    mac = (platform or sys.platform) == "darwin"
    account = "_lesto" if mac else "lesto"
    return Layout(config=Path("/etc/lesto/config.env"), password=Path("/etc/lesto/db-password"),
                  data_dir=Path("/Library/Application Support/Lesto" if mac else "/var/lib/lesto"),
                  service_user=account, service_group=account)


class Stop(Exception):
    """End the run with `code` after printing `message` (nothing is written on 2 and 3)."""

    def __init__(self, code, message=""):
        super().__init__(message)
        self.code = code


def refuse(message):
    return Stop(REFUSED, message)


# ---------------------------------------------------------------------------------------------------- console

class Console:
    """Prompts and messages. stdout/stderr are looked up per call so a test can redirect them; `secret` is the hidden
    reader (getpass on a terminal; a line of stdin otherwise, which never echoes anyway)."""

    def __init__(self, stdin=None, secret=None):
        self.stdin = stdin
        self.secret = secret

    def say(self, text=""):
        print(text, file=sys.stdout, flush=True)

    def warn(self, text):
        print(text, file=sys.stderr, flush=True)

    def _line(self):
        stream = self.stdin or sys.stdin
        line = stream.readline()
        if line == "":
            raise Stop(FAILED, "no more input: nothing was written")
        return line.rstrip("\r\n")

    def ask(self, prompt, default=None):
        sys.stdout.write(f"{prompt} [{default}]: " if default not in (None, "") else f"{prompt}: ")
        sys.stdout.flush()
        answer = self._line().strip()
        return answer if answer else (default or "")

    def ask_secret(self, prompt):
        if self.secret is not None:
            return self.secret(f"{prompt}: ")
        stream = self.stdin or sys.stdin
        if stream is sys.stdin and stream.isatty():
            try:
                return getpass.getpass(f"{prompt}: ")
            except (EOFError, KeyboardInterrupt):
                raise Stop(FAILED, "aborted: nothing was written") from None
        sys.stdout.write(f"{prompt}: ")
        sys.stdout.flush()
        return self._line()


# ---------------------------------------------------------------------------------------------------- ports

def port_free(port, host="127.0.0.1"):
    """True if nothing uses `port` on `host` right now: it can be bound there, and nothing answers a connection to it
    (on macOS a listener on every interface does not stop a bind to one address, so the connect catches it)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # a port in TIME_WAIT is usable, as for the server
        try:
            s.bind((host, port))
        except OSError:
            return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex((host, port)) != 0


def first_free_port(start=PORT_RANGE[0], end=PORT_RANGE[1], is_free=port_free):
    """The first free port in start..end (inclusive), or None."""
    return next((p for p in range(start, end + 1) if is_free(p)), None)


def parse_port(text, what="the port"):
    try:
        port = int(str(text).strip())
    except ValueError:
        port = 0
    if not MIN_PORT <= port <= MAX_PORT:
        raise ValueError(f"{what} must be a number from {MIN_PORT} to {MAX_PORT}")
    return port


# ---------------------------------------------------------------------------------------------------- current config

@dataclass
class Current:
    """What /etc/lesto/config.env says now (an empty Current when there is no file)."""
    exists: bool = False
    raw: bytes = b""
    kept: list = None         # lines the wizard does not manage, kept as they are
    db: str = None            # "sqlite" | "postgresql" | None (no config yet)
    pg: dict = None           # host, port, name, user, sslmode, sslrootcert
    url_password: str = None
    port: int = None
    bind: str = None          # "loopback" | "all"
    password_file: str = None  # LESTO_DB_PASSWORD_FILE as written


def parse_url(url):
    """(dict of host/port/name/user/sslmode/sslrootcert, password or None) for a PostgreSQL URL, else ValueError."""
    parts = urlsplit(url)
    if parts.scheme.split("+", 1)[0] not in ("postgresql", "postgres"):
        raise ValueError("not a PostgreSQL URL")
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    host = parts.hostname or query.get("host") or ""
    pg = dict(host=host, port=parts.port or dbrules.DEFAULT_PG_PORT, name=unquote(parts.path.lstrip("/")),
              user=unquote(parts.username or ""), sslmode=query.get("sslmode"), sslrootcert=query.get("sslrootcert"))
    return pg, unquote(parts.password) if parts.password else None


def read_current(layout):
    """Parse the existing config.env. Exit 1 when it can't be read; exit 2 when it holds database settings the wizard
    would fight with (named, nothing touched)."""
    cur = Current(kept=[])
    try:
        raw = layout.config.read_bytes()
        text = raw.decode("utf-8")
    except FileNotFoundError:
        return cur
    except (OSError, UnicodeDecodeError) as e:
        raise Stop(WRITE_ERROR, f"cannot read {layout.config}: {e}; nothing was written") from None
    cur.exists, cur.raw = True, raw
    values = {}
    for line in text.splitlines():
        stripped = line.strip()
        key, sep, value = stripped.partition("=")
        key = key.strip()
        if stripped.startswith("#") or not sep:
            if not stripped.startswith(HEADER_MARK):
                cur.kept.append(line)
            continue
        if key in MANAGED:
            values[key] = value.strip().strip("'\"")
        else:
            if key in CONFLICTS:
                raise refuse(f"refusing: {layout.config} sets {key} by hand; the wizard manages LESTO_DATABASE_URL "
                             "and would conflict with it. Remove that line, or edit the file by hand and run "
                             "sudo lesto service restart")
            cur.kept.append(line)
    while cur.kept and not cur.kept[-1].strip():
        cur.kept.pop()
    try:
        if "LESTO_PORT" in values:
            cur.port = int(values["LESTO_PORT"])
    except ValueError:
        cur.port = None
    cur.bind = "all" if values.get("LESTO_HOST") not in (None, "127.0.0.1", "localhost", "::1") else "loopback"
    cur.password_file = values.get("LESTO_DB_PASSWORD_FILE")
    url = values.get("LESTO_DATABASE_URL")
    if url:
        try:
            cur.pg, cur.url_password = parse_url(url)
        except ValueError:
            raise refuse(f"refusing: {layout.config} has a LESTO_DATABASE_URL the wizard does not manage (only "
                         "postgresql:// URLs); edit the file by hand") from None
        cur.db = "postgresql"
    else:
        cur.db = "sqlite"
    return cur


def read_password_file(path):
    """The first line of a password file (never raises), or None."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text[:-1] if text.endswith("\n") else text


def current_password(layout, cur):
    if cur.url_password:
        return cur.url_password
    if cur.db == "postgresql":
        return read_password_file(cur.password_file or layout.password)
    return None


def describe_current(cur, layout):
    lines = [f"Current settings ({layout.config}):"]
    if cur.db == "postgresql":
        pg = cur.pg
        lines.append(f"  database: postgresql, {pg['user']}@{pg['host']}:{pg['port']}/{pg['name']} "
                     f"(sslmode {pg['sslmode'] or 'default'}, password stored separately, never shown)")
    else:
        lines.append("  database: sqlite")
    lines.append(f"  port: {cur.port if cur.port else 'default'}   network: {cur.bind}")
    return lines


# ---------------------------------------------------------------------------------------------------- answers

@dataclass
class Answers:
    db: str = "sqlite"
    pg: PgParams = None
    port: int = None
    bind: str = "loopback"
    ack_sqlite: bool = False


def parse_db(text):
    t = (text or "").strip().lower()
    if t in ("sqlite", "s", "sqlite3"):
        return "sqlite"
    if t in ("postgresql", "postgres", "pg", "p"):
        return "postgresql"
    raise ValueError("must be sqlite or postgresql")


def parse_bind(text):
    t = (text or "").strip().lower()
    if t in ("loopback", "l"):
        return "loopback"
    if t in ("all", "a"):
        return "all"
    raise ValueError("must be loopback or all")


def read_answers_file(path):
    """KEY=VALUE lines of an answers file. A file holding a password must be private; unknown LESTO_SETUP_ keys
    are refused so a typo can't silently fall back to a default."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise refuse(f"refusing: --answers-file {path}: {e}") from None
    answers = {}
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        key = key.strip()
        if not sep or key not in KNOWN_KEYS:
            raise refuse(f"refusing: --answers-file {path} line {n}: {key or stripped[:40]!r} is not a LESTO_SETUP_ key "
                         "this wizard knows")
        answers[key] = value.strip().strip("'\"")
    if PREFIX + "PG_PASSWORD" in answers:
        exposed_file(path, PREFIX + "PG_PASSWORD")
    return answers


def exposed_file(path, key):
    """Refuse (exit 2, naming the key) a file that holds a secret but is readable by group or others."""
    try:
        owner = os.stat(path).st_uid
    except OSError:
        return
    problem = secret_files.private_file_problem(path, uid=owner)
    if problem:
        raise refuse(f"refusing: {key}: {problem}")


def unattended_answers(raw, layout, cur, console):
    """Answers from the merged KEY=VALUE dict. Every problem is exit 2 with one line naming the key."""
    def get(name, default=None):
        value = raw.get(PREFIX + name)
        return default if value is None or value == "" else value

    def bad(name, why):
        return refuse(f"refusing: {PREFIX}{name}: {why}")

    try:
        db = parse_db(get("DB", "sqlite"))
    except ValueError as e:
        raise bad("DB", f"{e}") from None
    try:
        bind = parse_bind(get("BIND", "loopback"))
    except ValueError as e:
        raise bad("BIND", f"{e}") from None
    port_text = get("PORT", "auto")
    port = None
    if port_text != "auto":
        try:
            port = parse_port(port_text, "the port")
        except ValueError as e:
            raise bad("PORT", f"{e}, or auto") from None
    skip = get("SKIP_DB_TEST", "0")
    if skip not in ("0", "1"):
        raise bad("SKIP_DB_TEST", "must be 1 (or left out)")
    ack = get("ACK_EXISTING_SQLITE", "0")
    if ack not in ("0", "1"):
        raise bad("ACK_EXISTING_SQLITE", "must be 1 (or left out)")
    pg = None
    if db == "postgresql":
        host = get("PG_HOST")
        if not host:
            raise bad("PG_HOST", "required for PostgreSQL")
        try:
            pg_port = int(get("PG_PORT", str(dbrules.DEFAULT_PG_PORT)))
        except ValueError:
            pg_port = 0
        if not 0 < pg_port < 65536:
            raise bad("PG_PORT", "must be a number from 1 to 65535")
        password_file, password = get("PG_PASSWORD_FILE"), get("PG_PASSWORD")
        if password_file:
            exposed_file(password_file, PREFIX + "PG_PASSWORD_FILE")
            password = read_password_file(password_file)
            if password is None:
                raise bad("PG_PASSWORD_FILE", f"cannot read {password_file}")
        if not password:
            raise bad("PG_PASSWORD_FILE", "PostgreSQL needs a password: set LESTO_SETUP_PG_PASSWORD_FILE "
                                          "(or LESTO_SETUP_PG_PASSWORD in the environment)")
        pg = PgParams(host=host, port=pg_port, name=get("PG_NAME", dbrules.DEFAULT_PG_NAME),
                      user=get("PG_USER", dbrules.DEFAULT_PG_USER), password=password,
                      sslmode=get("PG_SSLMODE"), sslrootcert=get("PG_SSLROOTCERT"))
        for problem in dbrules.validate_postgres_params(pg):
            raise refuse(f"refusing: {problem.line()}")
    return Answers(db=db, pg=pg, port=port, bind=bind, ack_sqlite=ack == "1"), skip == "1"


# ---------------------------------------------------------------------------------------------------- checks

def run_checks(answers, layout, cur, skip_test, pg_check):
    """The rules of _run_checks, and one housekeeping promise: reading an existing SQLite database (even read-only)
    can leave `lesto.db-wal` and `lesto.db-shm` behind. Made by root here, they would lock the service account out
    of its own database, so the ones this call created are removed again (they did not exist before: they hold
    nothing but our own read)."""
    sidecars = [layout.data_dir / f"lesto.db{suffix}" for suffix in ("-wal", "-shm")]
    existed = [p for p in sidecars if os.path.lexists(p)]
    try:
        return _run_checks(answers, layout, cur, skip_test, pg_check)
    finally:
        for path in sidecars:
            if path not in existed:
                try:
                    path.unlink()
                except OSError:
                    pass


def _run_checks(answers, layout, cur, skip_test, pg_check):
    """Every rule that decides whether the answers may be written: a DbCheck (problems, warnings, steps).
    Order (docs/operations/wizard-database-rules.md §6): input, the switch rules, then the database itself."""
    result = dbrules.DbCheck()

    def merge(check):
        result.problems.extend(check.problems)
        result.warnings.extend(check.warnings)
        result.steps.extend(check.steps)
        result.facts.update(check.facts)
        return not check.problems

    if answers.db == "postgresql":
        if not merge(dbrules.DbCheck(problems=dbrules.validate_postgres_params(answers.pg))):
            return result
        if not merge(dbrules.check_switch(layout.data_dir, "postgresql", cur.db, answers.ack_sqlite)):
            return result
        if skip_test:
            result.warnings.append(SKIP_NOTE)
        else:
            merge(pg_check(answers.pg))
    else:
        merge(dbrules.check_switch(layout.data_dir, "sqlite", cur.db))
        merge(dbrules.check_sqlite(layout.data_dir, layout.service_user))
    return result


def show_check(check, console):
    for name, ok, note in check.steps:
        console.say(f"  {'ok ' if ok else 'FAIL'} {name}" + (f": {note}" if note else ""))
    for warning in check.warnings:
        console.warn(f"warning: {warning}")


def choose_port(answers_port, layout, cur):
    """The port to write: the one asked for (it must be free now), or `auto`: the port already configured when it is
    free, else the first free one of the range. Raises refuse() when there is none."""
    low, high = layout.port_range
    if answers_port is not None:
        if not port_free(answers_port):
            raise refuse(f"refusing: port {answers_port} is in use on 127.0.0.1 (a running instance, or another "
                         "program); stop it or choose another port")
        return answers_port
    if cur.port and port_free(cur.port):
        return cur.port
    found = first_free_port(low, high)
    if found is None:
        raise refuse(f"refusing: no free port in {low}..{high} on 127.0.0.1; free one or give LESTO_SETUP_PORT")
    return found


# ---------------------------------------------------------------------------------------------------- interactive

def ask_choice(console, prompt, parse, default):
    while True:
        try:
            return parse(console.ask(prompt, default))
        except ValueError as e:
            console.say(f"  {e}")


def ask_port(console, prompt, default, minimum, maximum):
    while True:
        text = console.ask(prompt, default)
        try:
            port = int(text)
        except ValueError:
            port = 0
        if minimum <= port <= maximum:
            return port
        console.say(f"  the port must be a number from {minimum} to {maximum}")


def ask_postgres(console, prev, cur_password):
    """The PostgreSQL questions, prefilled from the previous attempt or the current config."""
    host = ""
    while not host:
        host = console.ask("PostgreSQL host (name, address, or a socket directory)", prev.get("host") or None)
    port = ask_port(console, "PostgreSQL port", str(prev.get("port") or dbrules.DEFAULT_PG_PORT), 1, 65535)
    name = console.ask("Database", prev.get("name") or dbrules.DEFAULT_PG_NAME)
    user = console.ask("User", prev.get("user") or dbrules.DEFAULT_PG_USER)
    hint = " (Enter keeps the current one)" if cur_password else ""
    password = console.ask_secret(f"Password{hint}") or cur_password or ""
    default_mode = prev.get("sslmode") if prev.get("host") == host and prev.get("sslmode") else dbrules.default_sslmode(host)
    sslmode = console.ask(f"sslmode ({', '.join(dbrules.SSLMODES)})", default_mode)
    sslrootcert = prev.get("sslrootcert")
    if sslmode in ("verify-ca", "verify-full"):
        sslrootcert = console.ask("CA certificate file (absolute path, or 'system')", sslrootcert)
    elif sslmode not in dbrules.SSLMODES:
        sslrootcert = None
    return PgParams(host=host, port=port, name=name, user=user, password=password, sslmode=sslmode,
                    sslrootcert=sslrootcert or None)


def what_next(console, check, kind):
    """retry | back | abort; abort ends the run with the check's own exit code (2 refused, 3 failed)."""
    while True:
        answer = console.ask(f"[r]etry, [b]ack to the database question, or [a]bort ({kind})", "r").lower()[:1]
        if answer in ("r", "b"):
            return "retry" if answer == "r" else "back"
        if answer == "a":
            raise Stop(check.exit_code or FAILED, "aborted: nothing was written")


def settle(console, db, answers, layout, cur, prev, skip_test, pg_check):
    """Ask the PostgreSQL questions (when chosen) and run the checks until they pass: returns the passing DbCheck, or
    None for "back to the database question". A failed check offers retry, back or abort; abort ends the run with the
    check's own code. A config that failed its test is never let through."""
    reask = True
    while True:
        if db == "postgresql" and reask:
            answers.pg = ask_postgres(console, prev, current_password(layout, cur) if prev else None)
            prev.update(host=answers.pg.host, port=answers.pg.port, name=answers.pg.name, user=answers.pg.user,
                        sslmode=answers.pg.sslmode, sslrootcert=answers.pg.sslrootcert)
            console.say("Skipping the connection test." if skip_test else "Testing the connection (read-only) ...")
        reask = True
        check = run_checks(answers, layout, cur, skip_test, pg_check)
        show_check(check, console)
        if check.ok:
            return check
        for problem in check.problems:
            console.say(f"  {problem.message}")
            if problem.fix:
                console.say(f"    {problem.fix}")
        if any(p.code == "existing_sqlite_data" for p in check.problems):
            word = console.ask(f'Type "{ACK_WORD}" to start on an empty PostgreSQL database anyway (the SQLite file '
                               "stays untouched), or press Enter to go on", "")
            if word.strip().lower() == ACK_WORD:
                answers.ack_sqlite = True
                reask = False
                continue
        if what_next(console, check, "refused" if check.exit_code == REFUSED else "failed") == "back":
            return None


def interactive_answers(console, layout, cur, skip_test, pg_check):
    """The prompts, in the ADR's order. Returns (Answers, the DbCheck that passed)."""
    if cur.exists:
        for line in describe_current(cur, layout):
            console.say(line)
    prev = dict(cur.pg or {})
    while True:
        db = ask_choice(console, "Database (sqlite or postgresql)", parse_db, cur.db or "sqlite")
        answers = Answers(db=db)
        check = settle(console, db, answers, layout, cur, prev, skip_test, pg_check)
        if check is not None:
            break
    low, high = layout.port_range
    default = cur.port if cur.port and port_free(cur.port) else first_free_port(low, high)
    if default is None:
        raise refuse(f"refusing: no free port in {low}..{high} on 127.0.0.1; nothing was written")
    while True:
        port = ask_port(console, "Port", str(default), MIN_PORT, MAX_PORT)
        if port_free(port):
            break
        console.say(f"  port {port} is in use on 127.0.0.1; choose another")
    answers.port = port
    console.say("Network: loopback (this machine only) or all (every interface).")
    answers.bind = ask_choice(console, "Network (loopback or all)", parse_bind, cur.bind or "loopback")
    if answers.bind == "all":
        console.say(ALL_WARNING)
    return answers, check


# ---------------------------------------------------------------------------------------------------- writing

def render(answers, layout, cur):
    """The new config.env text: the header, the managed keys, then every line the wizard does not manage."""
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    lines = [f"{HEADER_MARK} {VERSION} {stamp}; edit and restart with: sudo lesto service restart",
             f"LESTO_PORT={answers.port}"]
    if answers.bind == "all":
        lines += ["LESTO_HOST=0.0.0.0", "LESTO_ALLOW_REMOTE=1"]
    custom = cur.password_file and Path(cur.password_file) != layout.password
    if answers.db == "postgresql":
        lines.append(f"LESTO_DATABASE_URL={dbrules.build_database_url(answers.pg)}")
        lines.append(f"LESTO_DB_PASSWORD_FILE={cur.password_file if custom else layout.password}")
    elif custom:
        lines.append(f"LESTO_DB_PASSWORD_FILE={cur.password_file}")  # managed elsewhere: left alone
    return "\n".join(lines + (cur.kept or [])) + "\n"


def write_all(answers, layout, cur, console):
    """The only place anything is written. Returns the list of what was done. Exit 1 on an OSError with the previous
    config intact (the password file, written first, is put back); exit 2 on an unknown service account, before the
    first byte."""
    text = render(answers, layout, cur)
    custom = bool(cur.password_file) and Path(cur.password_file) != layout.password
    own_password = answers.db == "postgresql" and not custom
    done = []
    old_password = None
    password_written = False
    try:
        secret_files.resolve_owner(layout.service_user, layout.service_group)
        secret_files.resolve_owner(layout.config_owner)
    except LookupError as e:
        raise refuse(f"refusing: {e}; run the installer first so the service account exists") from None
    try:
        layout.config.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        if cur.exists:
            secret_files.write_file(layout.backup, cur.raw, 0o644, layout.config_owner)
            done.append(f"kept the previous settings as {layout.backup}")
        if own_password:
            try:
                old_password = layout.password.read_bytes()
            except OSError:
                old_password = None
            secret_files.write_secret(layout.password, answers.pg.password, layout.service_user, layout.service_group)
            password_written = True
            done.append(f"wrote {layout.password} (0600)")
        secret_files.write_file(layout.config, text, 0o644, layout.config_owner)
        done.insert(0, f"wrote {layout.config}")
    except (OSError, LookupError) as e:
        if password_written:
            try:
                if old_password is None:
                    layout.password.unlink()
                else:
                    secret_files.write_file(layout.password, old_password, 0o600, layout.service_user,
                                            layout.service_group)
            except OSError:
                console.warn(f"warning: could not restore {layout.password}; check it by hand")
        raise Stop(WRITE_ERROR, f"error while writing: {e}; the previous settings are intact") from None
    if answers.db == "sqlite" and not custom and cur.db == "postgresql" and layout.password.exists():
        try:
            layout.password.unlink()
            done.append(f"removed {layout.password}")
        except OSError as e:
            console.warn(f"warning: {layout.config} is written, but {layout.password} could not be removed ({e}); "
                         "remove it by hand, it still holds the old password")
    return done


# ---------------------------------------------------------------------------------------------------- command

def run(args, layout, root, console, environ, pg_check):
    if not (is_root() if root is None else root):
        raise refuse("refusing: lesto setup must run as root (sudo lesto setup); nothing was written")
    cur = read_current(layout)
    if dbrules.instance_lock_held(layout.data_dir):
        raise refuse(f"refusing: a Lesto server is running on {layout.data_dir} (it holds lesto.lock). Stop the service "
                     "first (sudo lesto service stop), then run the wizard again; nothing was written")
    if args.unattended:
        raw = read_answers_file(args.answers_file) if args.answers_file else {}
        raw.update({k: v for k, v in environ.items() if k.startswith(PREFIX)})
        answers, skip = unattended_answers(raw, layout, cur, console)
        check = run_checks(answers, layout, cur, skip, pg_check)
        show_check(check, console)
        if not check.ok:
            for problem in check.problems:
                console.warn(f"{problem.message} {problem.fix}".rstrip())
            raise Stop(check.exit_code, "nothing was written")
        answers.port = choose_port(answers.port, layout, cur)
    else:
        skip = environ.get(PREFIX + "SKIP_DB_TEST") == "1"
        answers, check = interactive_answers(console, layout, cur, skip, pg_check)
    if answers.bind == "all":
        console.warn(ALL_WARNING)
    if answers.db == "postgresql" and cur.password_file and Path(cur.password_file) != layout.password:
        console.warn(f"warning: LESTO_DB_PASSWORD_FILE points at {cur.password_file}, which is managed outside the "
                     "wizard; the password given here was used for the test only and is not saved")
    done = write_all(answers, layout, cur, console)
    for line in done:
        console.say(line)
    console.say(f"port {answers.port}, network {answers.bind}, database {answers.db}. Nothing was started and the "
                "database was not touched: the first start creates and migrates it.")
    if answers.bind == "all":
        console.say("Tokens are required on every interface. Once Lesto is running, create the first admin token with:\n"
                    "  sudo lesto token create admin --scope admin --local")
    console.say("Next: sudo lesto service restart (or, on a fresh install, sudo lesto service install and start).")
    return OK


def main(argv=None, *, layout=None, root=None, console=None, environ=None, pg_check=dbrules.check_postgres):
    """`lesto setup`. The keyword arguments exist for the tests only (a layout on a temp directory, a pretend uid, a
    scripted console, a fake environment, a stub connection test); the CLI passes none of them."""
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="lesto setup", add_help=False, usage=USAGE)
    parser.add_argument("-h", "--help", action="store_true")
    parser.add_argument("--unattended", action="store_true")
    parser.add_argument("--answers-file")
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return REFUSED if e.code else OK
    if args.help:
        print(__doc__.split("\n\n")[0])
        print(USAGE)
        return OK
    if args.answers_file and not args.unattended:
        print("refusing: --answers-file needs --unattended\n" + USAGE, file=sys.stderr)
        return REFUSED
    console = console or Console()
    try:
        return run(args, layout or default_layout(), root, console, os.environ if environ is None else environ, pg_check)
    except Stop as stop:
        if stop.args and stop.args[0]:
            console.warn(str(stop.args[0]))
        return stop.code
    except KeyboardInterrupt:
        console.warn("aborted: nothing was written")
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
